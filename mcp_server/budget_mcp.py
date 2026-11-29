"""Prototype MCP server over budget-database.

Reuses the Django API views in-process (via RequestFactory) so all the
stitching / alias / canonicalisation logic stays in one place, reshapes
their frontend-sized JSON into compact, paged results, and adds a guarded
read-only SQL escape hatch for ad-hoc questions the endpoints don't cover.

Run:  python mcp_server/budget_mcp.py            (stdio, for Claude Code / Desktop)
      python mcp_server/budget_mcp.py http       (streamable HTTP on :8765/mcp)
"""
import difflib
import json
import os
import sqlite3
import sys
import time
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

REPO = Path(os.environ.get("BUDGET_REPO", Path(__file__).resolve().parent.parent))
DB_PATH = REPO / "programs.db"
sys.path.insert(0, str(REPO / "backend"))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.test import RequestFactory  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

from measures import views  # noqa: E402

RO = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
_rf = RequestFactory()

# Hard ceiling on any single tool result, as a backstop to the per-tool
# shaping below (~10k tokens).
MAX_CHARS = 40_000
LATEST_BUDGET_YEAR = views.LATEST_BUDGET_EDITION.split()[0]

SQL_TIMEOUT_S = 5.0
SQL_MAX_ROWS = 500
# Only tables holding budget data are readable; django_*/auth_* are not.
SQL_TABLES = {
    "program_expenses", "measure_impacts", "measure_programs", "measure_text",
    "measure_text_component", "measure_text_headline_financial",
    "measure_text_related", "agency_aliases",
}


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _call(view, **params):
    """Call a DRF view in-process; raise ToolError on a 4xx/5xx so the model
    sees the view's own message instead of a silently-embedded error dict."""
    params = {k: v for k, v in params.items() if v is not None}
    resp = view(_rf.get("/", params))
    if resp.status_code >= 400:
        detail = resp.data.get("detail", resp.data) if isinstance(resp.data, dict) else resp.data
        raise ToolError(str(detail))
    return resp.data


def _check_size(data, hint="use a smaller limit or page with offset"):
    s = json.dumps(data, default=str)
    if len(s) > MAX_CHARS:
        raise ToolError(f"Result too large ({len(s):,} chars, max {MAX_CHARS:,}). Narrow the request: {hint}.")
    return data


@lru_cache(maxsize=None)
def _distinct(column):
    with _ro_conn() as c:
        return [r[0] for r in c.execute(f"SELECT DISTINCT {column} FROM program_expenses") if r[0]]


def _did_you_mean(value, column):
    close = difflib.get_close_matches(value, _distinct(column), n=5, cutoff=0.5)
    if not close:
        close = [v for v in _distinct(column) if value.lower() in v.lower()][:5]
    return f" Did you mean: {', '.join(repr(c) for c in close)}?" if close else ""


def _not_found(what, value, column, extra=""):
    raise ToolError(f"No {what} named {value!r}.{_did_you_mean(value, column)}{extra}")


def _compact_series(series):
    """[{fiscal_year, estimate_type, edition, amount_thousands}] ->
    {fiscal_year: {amount_thousands, estimate_type, edition}}"""
    return {
        r["fiscal_year"]: {
            "amount_thousands": r["amount_thousands"],
            "estimate_type": r["estimate_type"],
            "edition": r["edition"],
        }
        for r in series
    }


def _pivot_impacts(impacts):
    """Long-format impact rows -> {"<agency> (<direction>)": {fy: $'000}}."""
    out = defaultdict(dict)
    for i in impacts:
        key = f"{i['agency']} ({i['direction']})"
        out[key][i["fiscal_year"]] = out[key].get(i["fiscal_year"], 0) + i["amount_thousands"]
    return dict(out)


def _program_line(p):
    name = "Departmental" if p["is_departmental"] else (p.get("program_name") or "?")
    return f"{p['agency']} {p['program_number']} {name} [{p['direction']}]"


def _impact_totals(impacts):
    """Total size (sum of |amounts|, how the site ranks measures) and net by direction."""
    by_dir = defaultdict(int)
    for i in impacts:
        by_dir[i["direction"]] += i["amount_thousands"]
    return {
        "total_abs_thousands": sum(abs(i["amount_thousands"]) for i in impacts),
        "net_thousands": dict(by_dir),
        "fiscal_years": f"{min(i['fiscal_year'] for i in impacts)} to {max(i['fiscal_year'] for i in impacts)}"
        if impacts else None,
    }


# --------------------------------------------------------------------------
# Server + tools
# --------------------------------------------------------------------------

mcp = MCPServer(
    name="australian-budget",
    instructions=(
        "Australian federal budget data, 2014-15 to 2026-27: program expenses from "
        "Portfolio Budget Statements (PBS/PAES) and policy measures from Budget Paper 2. "
        "All *_thousands amounts are $'000 (nominal). Find a measure with "
        "search_measures, then get_measure. Find a program with find_programs, then "
        "get_program. Use run_sql for anything else (call describe_schema first).\n\n"
        "Coverage notes:\n"
        "- Measure dollars come from two places. measure_impacts ($'000) is each agency's "
        "PBS Table 1.2, de-duplicated so each agency's money counts once. BP2 headline "
        "financials (get_measure's bp2_headline_financials_million, $m) cover every measure "
        "in the Budget Paper, including ones with no measure_impacts rows. Defence's "
        "measures table is absent from its Excel files for 2024-25 Budget, 2025-26 Budget "
        "and 2023-24 to 2025-26 MYEFO, so use BP2 headline financials for Defence there.\n"
        "- Defence program expenses are operating expenses only; most capability "
        "acquisition is capital and appears gradually as depreciation.\n"
        "- '2022-23 MYEFO' is only the February 2023 PAES: there was no MYEFO that year "
        "(October 2022 Budget), so no BP2 measure text, and the PAES covered only 27 "
        "agencies with additional estimates. Treat it as sparse, not as a full edition.\n"
        "- Portfolios were renamed/merged in 2022 and 2025 (e.g. NDIS: Social Services -> "
        "Health -> HD&A; DESE split into Education and Employment). Programs keep their "
        "names, so compare programs, and pass every portfolio a program has lived in "
        "(find_programs lists them) to get_program for a continuous series. Agency and "
        "portfolio totals are not comparable across those boundaries."
    ),
)


@mcp.tool(annotations=RO)
def search_measures(query: str, mode: str = "topic", limit: int = 10) -> list:
    """Search budget measures. mode='topic' is semantic (finds 'Early Childhood
    Education and Care' for 'child care'); mode='text' is exact substring over
    BP2 write-ups. Returns measure_name + edition to pass to get_measure."""
    if mode not in ("topic", "text"):
        raise ToolError("mode must be 'topic' or 'text'")
    limit = max(1, min(limit, 50))
    view = views.measure_topic_search if mode == "topic" else views.measure_text_search
    res = _call(view, q=query, n=limit)[:limit]
    keep = ("measure_id", "measure_name", "edition", "portfolios", "has_financial_data", "score", "snippet")
    out = [{k: r[k] for k in keep if k in r} for r in res]
    for r in out:
        if isinstance(r.get("score"), float):
            r["score"] = round(r["score"], 3)
        if r.get("snippet"):
            r["snippet"] = r["snippet"][:240]
    return _check_size(out)


@mcp.tool(annotations=RO)
def get_measure(measure_name: str, edition: str, include_programs: bool = True) -> dict:
    """One measure in full: the BP2 write-up (text, bullet components, related
    measures, headline financials in $m) and the PBS Table 1.2 financial impact
    by agency and fiscal year ($'000), plus the programs it touched."""
    out = {"measure_name": measure_name, "edition": edition}
    found = False

    try:
        t = _call(views.measure_text, name=measure_name, edition=edition)
        found = True
        out["measure_id"] = t.get("measure_id")
        out["portfolio"] = t.get("portfolio")
        out["source"] = f"{edition} BP2, p.{t.get('source_page')} ({t.get('document_section')})"
        out["text"] = t.get("full_measure_text")
        out["components"] = [
            ("  - " if c["level"] == 2 else "• ") + c["text"] for c in t.get("components") or []
        ]
        out["related_measures"] = t.get("related_measures") or []
        out["bp2_headline_financials_million"] = t.get("headline_financials") or []
    except ToolError:
        out["text"] = None  # PBS-only measure; no BP2 write-up

    try:
        d = _call(views.measure_detail, name=measure_name, edition=edition)
        found = True
        out["measure_id"] = d.get("measure_id") or out.get("measure_id")
        out["impact_summary"] = _impact_totals(d["impacts"])
        out["impacts_thousands"] = _pivot_impacts(d["impacts"])
        if include_programs:
            lines = list(dict.fromkeys(_program_line(p) for p in d["programs"]))
            out["programs_touched"] = lines[:60]
            if len(lines) > 60:
                out["programs_touched_note"] = f"showing 60 of {len(lines)}"
    except ToolError:
        out["impacts_thousands"] = None  # BP2-only edition; no PBS Table 1.2 data

    if not found:
        raise ToolError(
            f"No measure {measure_name!r} in edition {edition!r}. Names and editions must "
            "match exactly (e.g. '2025-26 Budget', '2024-25 MYEFO'); use search_measures to find them."
        )
    return _check_size(out)


@mcp.tool(annotations=RO)
def find_programs(query: str, portfolio: str | None = None, limit: int = 25) -> list:
    """Find programs by (partial) name. Returns program_name + portfolio to pass
    to get_program, with each portfolio's agency and first/last budget year.
    A program listed under several portfolios usually moved (machinery-of-
    government change, e.g. NDIS: Social Services -> Health -> HD&A); pass all
    of them to get_program to get one continuous series."""
    sql = (
        "SELECT program_name, portfolio, group_concat(DISTINCT agency), MIN(budget_year), MAX(budget_year) "
        "FROM program_expenses WHERE program_name LIKE ? "
        + ("AND portfolio = ? " if portfolio else "")
        + "GROUP BY program_name, portfolio ORDER BY program_name, MIN(budget_year) LIMIT ?"
    )
    args = [f"%{query}%"] + ([portfolio] if portfolio else []) + [max(1, min(limit, 100))]
    with _ro_conn() as c:
        rows = c.execute(sql, args).fetchall()
    if not rows and portfolio and portfolio not in _distinct("portfolio"):
        _not_found("portfolio", portfolio, "portfolio")
    if not rows:
        raise ToolError(f"No program name contains {query!r}. Try a shorter or different keyword.")
    return [
        {"program_name": n, "portfolio": p, "agencies": a, "budget_years": f"{lo} to {hi}"}
        for n, p, a, lo, hi in rows
    ]


def _multi_portfolio_series(program_name, portfolios):
    """One stitched series for a program that moved between portfolios.

    Around a move both portfolios can report the same year in the same
    edition (2025-26 MYEFO: DSS's PAES restates NDIS's 2024-25 actual and
    shows zeros after; Health's restates 2024-25 and carries the forward
    years), so per (fiscal year, estimate type, edition) this keeps the
    portfolio with the larger figure instead of summing them."""
    from measures.models import ProgramExpense

    raw = set()
    for p in portfolios:
        raw |= views._portfolio_history(p)
    by_key = defaultdict(lambda: defaultdict(int))
    for r in ProgramExpense.objects.filter(program_name=program_name, portfolio__in=raw).values(
            "portfolio", "fiscal_year", "estimate_type", "edition", "amount_thousands"):
        key = (r["fiscal_year"], r["estimate_type"], r["edition"])
        by_key[key][views._canon_portfolio(r["portfolio"])] += r["amount_thousands"]
    rows = [
        {"fiscal_year": fy, "estimate_type": et, "edition": ed,
         "amount_thousands": max(per_p.values(), key=abs)}
        for (fy, et, ed), per_p in sorted(by_key.items(), key=lambda kv: kv[0][2])
    ]
    contributing = sorted({p for per_p in by_key.values() for p in per_p})
    return views._stitch_series(rows), contributing


@mcp.tool(annotations=RO)
def get_program(
    program_name: str,
    portfolio: str | list[str],
    include_measures: bool = True,
    measures_offset: int = 0,
    measures_limit: int = 15,
) -> dict:
    """A program's expenses by fiscal year ($'000; actuals where available,
    else the latest estimate) and the policy measures that touched it, largest
    first. Measures are paged: pass measures_offset to see more.

    portfolio may be a list when the program moved portfolios (see
    find_programs): e.g. ["Social Services", "Health", "HD&A"] for NDIS gives
    one continuous series instead of one that stops at the move."""
    portfolios = [portfolio] if isinstance(portfolio, str) else list(dict.fromkeys(portfolio))
    if not portfolios:
        raise ToolError("portfolio is required (a name, or a list of names)")
    for p in portfolios:
        if not (views._portfolio_history(p) & set(_distinct("portfolio"))):
            _not_found("portfolio", p, "portfolio")

    if len(portfolios) == 1:
        try:
            prof = _call(views.program_profile, program_name=program_name, portfolio=portfolios[0])
        except ToolError:
            _not_found("program", program_name, "program_name", " Use find_programs to look it up.")
        series, contributing = prof["series"], portfolios
        outcome = f"{prof.get('outcome_number')}: {prof.get('outcome_description')}"
    else:
        series, contributing = _multi_portfolio_series(program_name, portfolios)
        if not series:
            _not_found("program", program_name, "program_name", " Use find_programs to look it up.")
        outcome = None

    out = {
        "program_name": program_name,
        "portfolio": contributing[0] if len(contributing) == 1 else contributing,
        "expenses_by_fiscal_year_thousands": _compact_series(series),
    }
    if outcome:
        out["outcome"] = outcome

    if include_measures:
        ms, seen_ids = [], set()
        for p in portfolios:
            try:
                for m in _call(views.measures_by_program, program_name=program_name, portfolio=p)["measures"]:
                    if (m["measure_id"], m["edition"]) not in seen_ids:
                        seen_ids.add((m["measure_id"], m["edition"]))
                        ms.append(m)
            except ToolError:
                pass
        summarised = [
            {
                "measure_name": m["measure_name"],
                "edition": m["edition"],
                "measure_id": m["measure_id"],
                **_impact_totals(m["impacts"]),
            }
            for m in ms
        ]
        summarised.sort(key=lambda m: m["total_abs_thousands"], reverse=True)
        limit = max(1, min(measures_limit, 50))
        page = summarised[measures_offset:measures_offset + limit]
        out["measures"] = page
        out["measures_page"] = {
            "offset": measures_offset,
            "returned": len(page),
            "total": len(summarised),
            "next_offset": measures_offset + limit if measures_offset + limit < len(summarised) else None,
            "note": "impact totals are across ALL agencies a measure touched; use get_measure for the breakdown",
        }
    return _check_size(out)


@mcp.tool(annotations=RO)
def get_portfolio(portfolio: str, budget_year: str = LATEST_BUDGET_YEAR) -> dict:
    """Each agency in a portfolio (membership as of budget_year, e.g. '2025-26')
    with its total expenses by fiscal year ($'000)."""
    try:
        p = _call(views.portfolio_profile, portfolio=portfolio, budget_year=budget_year)
    except ToolError:
        if portfolio not in _distinct("portfolio"):
            _not_found("portfolio", portfolio, "portfolio")
        years = sorted({y for y in _distinct("budget_year")})
        raise ToolError(
            f"No data for portfolio {portfolio!r} in budget_year {budget_year!r}. "
            f"Available budget years: {', '.join(years)}."
        )
    return _check_size({
        "portfolio": p["portfolio"],
        "budget_year": p["budget_year"],
        "agencies": {
            a["agency"]: {r["fiscal_year"]: r["amount_thousands"] for r in a["series"]}
            for a in p["agencies"]
        },
        "note": "values are actuals where available, else the latest estimate; use run_sql for estimate_type detail",
    })


# --------------------------------------------------------------------------
# Read-only SQL
# --------------------------------------------------------------------------

def _ro_conn():
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, check_same_thread=False)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _authorizer(action, arg1, arg2, db_name, trigger):
    if action == sqlite3.SQLITE_READ:
        # arg1 is the table; sqlite_master/temp lookups are internal to planning.
        return sqlite3.SQLITE_OK if (arg1 in SQL_TABLES or arg1.startswith("sqlite_")) else sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@mcp.tool(annotations=RO)
def describe_schema() -> str:
    """CREATE TABLE statements (with column comments) for the queryable tables,
    plus value conventions. Call before run_sql."""
    with _ro_conn() as c:
        rows = c.execute(
            f"SELECT sql FROM sqlite_master WHERE type='table' AND name IN ({','.join('?' * len(SQL_TABLES))})",
            sorted(SQL_TABLES),
        ).fetchall()
    return "\n\n".join(r[0] for r in rows) + (
        "\n\n-- Conventions: amount_thousands is $'000. edition is like '2025-26 Budget' / "
        "'2024-25 MYEFO'. program_expenses has one row per (edition, agency, program, fiscal_year, "
        "estimate_type), so the same fiscal year appears in many editions -- filter on edition or "
        "estimate_type before SUMming. measure_text_headline_financial values are $m."
    )


@mcp.tool(annotations=RO)
def run_sql(sql: str, max_rows: int = 200) -> dict:
    """Run one read-only SELECT against programs.db (SQLite dialect). Max 500
    rows and 5 seconds; aggregate in SQL rather than pulling raw rows."""
    max_rows = max(1, min(max_rows, SQL_MAX_ROWS))
    conn = _ro_conn()
    conn.set_authorizer(_authorizer)
    deadline = time.monotonic() + SQL_TIMEOUT_S
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
    try:
        cur = conn.execute(sql)
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchmany(max_rows + 1)
    except sqlite3.Error as e:
        msg = str(e)
        if msg == "interrupted":
            msg = (f"query exceeded the {SQL_TIMEOUT_S:.0f}s limit. Add WHERE filters, "
                   "avoid unindexed self-joins, or aggregate over fewer rows.")
        elif "not authorized" in msg or "prohibited" in msg:
            msg += (". Only SELECT on these tables is allowed: " + ", ".join(sorted(SQL_TABLES)))
        elif "no such column" in msg or "no such table" in msg:
            msg += ". Call describe_schema for the exact column and table names."
        raise ToolError(f"SQL error: {msg}")
    except sqlite3.Warning as e:  # e.g. "You can only execute one statement at a time."
        raise ToolError(f"SQL error: {e}")
    finally:
        conn.close()
    result = {"columns": cols, "rows": rows[:max_rows], "row_count": min(len(rows), max_rows)}
    if len(rows) > max_rows:
        result["truncated"] = f"more than {max_rows} rows; add LIMIT/aggregation or raise max_rows (max {SQL_MAX_ROWS})"
    return _check_size(result, "select fewer columns (e.g. omit full_measure_text), add WHERE filters, or aggregate")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "http":
        import uvicorn
        from mcp.server.transport_security import TransportSecuritySettings

        # Behind a tunnel/reverse proxy (MCP_PUBLIC=1) requests arrive with the
        # public hostname, which the SDK's localhost-only DNS-rebinding check
        # would reject. That check guards local servers against browsers; a
        # deliberately public server has nothing for it to protect.
        security = (
            TransportSecuritySettings(enable_dns_rebinding_protection=False)
            if os.environ.get("MCP_PUBLIC") == "1"
            else None
        )
        uvicorn.run(
            mcp.streamable_http_app(stateless_http=True, transport_security=security),
            host="127.0.0.1",
            port=int(os.environ.get("MCP_PORT", 8765)),
        )
    else:
        mcp.run()
