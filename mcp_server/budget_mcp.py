"""MCP server over budget-database.

Reads the tables pipeline/normalise_db.py and pipeline/derive_db.py build:
display-ready portfolio/agency names, $m amounts, one program_id per real
program (name variants and portfolio moves combined), each budget round's
estimates, the best available figure per year, measure lineages and
source citations -- plus the website API's semantic search, and a guarded
read-only SQL escape hatch.

Every amount is $m (optionally in real terms). Every result says where its
figures come from: the source workbook/PDF filename and, for Budget Paper
text, the page.

Run:  python mcp_server/budget_mcp.py            (stdio, for Claude Code / Desktop)
      python mcp_server/budget_mcp.py http       (streamable HTTP on :8765/mcp;
                                                  MCP_PUBLIC=1 behind a tunnel)
"""
import difflib
import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

REPO = Path(os.environ.get("BUDGET_REPO", Path(__file__).resolve().parent.parent))
DB_PATH = REPO / "programs.db"
SITE_URL = os.environ.get("BUDGET_SITE_URL", "https://budget-frontend-5qqf.onrender.com").rstrip("/")
sys.path.insert(0, str(REPO / "backend"))
sys.path.insert(0, str(REPO / "pipeline"))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.test import RequestFactory  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

from deflators import CURRENT_FY, DEFLATOR_INDEX  # noqa: E402
from measures import views  # noqa: E402
from series import LATEST_BUDGET_EDITION, stitch_series  # noqa: E402

RO = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
_rf = RequestFactory()

# Hard ceiling on any single tool result, as a backstop to the per-tool
# shaping below (~10k tokens).
MAX_CHARS = 40_000
LATEST_BUDGET_YEAR = LATEST_BUDGET_EDITION.split()[0]

SQL_TIMEOUT_S = 5.0
SQL_MAX_ROWS = 500
# Only tables holding budget data are readable; django_*/auth_* are not.
SQL_TABLES = {
    "editions", "source_documents", "programs", "program_units", "program_links", "program_estimates",
    "program_expense_series", "program_expenses", "measure_summary", "measure_relations",
    "measure_impacts", "measure_programs", "measure_text", "measure_text_component",
    "measure_text_headline_financial", "measure_text_related", "deflators", "schema_guide",
    "agency_aliases", "program_expense_lines", "expense_transfers", "service_receipts",
}
_FY_RE = re.compile(r"^\d{4}-\d{2}$")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _ro_conn():
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, check_same_thread=False)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _q(sql, args=()):
    with _ro_conn() as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute(sql, args)]


def _m(x):
    """$m for display: 1 decimal place, more for amounts under $10m."""
    if x is None:
        return None
    return round(x, 1) if abs(x) >= 10 else round(x, 3)


def _real(amount_m, fy, real_terms):
    """Nominal $m -> CURRENT_FY dollars when real_terms; None outside the deflator table."""
    if not real_terms or amount_m is None:
        return amount_m
    idx = DEFLATOR_INDEX.get(fy)
    return amount_m * DEFLATOR_INDEX[CURRENT_FY] / idx if idx else None


def _units(real_terms):
    return (f"$m in {CURRENT_FY} dollars (GDP deflator)" if real_terms else "$m, nominal")


def _check_size(data, hint="use a smaller limit or page with offset"):
    s = json.dumps(data, default=str)
    if len(s) > MAX_CHARS:
        raise ToolError(f"Result too large ({len(s):,} chars, max {MAX_CHARS:,}). Narrow the request: {hint}.")
    return data


@lru_cache(maxsize=None)
def _distinct(table, column):
    return [r[column] for r in _q(f"SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL")]


def _did_you_mean(value, table, column):
    vals = _distinct(table, column)
    close = difflib.get_close_matches(value, vals, n=5, cutoff=0.5)
    if not close:
        close = [v for v in vals if value.lower() in v.lower()][:5]
    return f" Did you mean: {', '.join(repr(c) for c in close)}?" if close else ""


def _check(value, table, column, what):
    if value is not None and value not in _distinct(table, column):
        raise ToolError(f"No {what} named {value!r}.{_did_you_mean(value, table, column)}")


def _check_edition(e):
    if e:
        _check(e, "editions", "edition", "edition")


def _fiscal_years(spec):
    """'2025-26' | '2020-21:2026-27' | ['2024-25', '2025-26'] -> sorted list."""
    if spec is None:
        return [LATEST_BUDGET_YEAR]
    if isinstance(spec, str):
        if ":" in spec:
            lo, hi = (s.strip() for s in spec.split(":", 1))
            if not (_FY_RE.match(lo) and _FY_RE.match(hi)):
                raise ToolError("fiscal_years range looks like '2020-21:2026-27'")
            return [f"{y}-{str(y + 1)[2:]}" for y in range(int(lo[:4]), int(hi[:4]) + 1)]
        spec = [spec]
    for fy in spec:
        if not _FY_RE.match(fy):
            raise ToolError(f"fiscal year {fy!r} should look like '2025-26'")
    return sorted(set(spec))


@lru_cache(maxsize=None)
def _doc_types():
    return {r["source_file"]: r["document_type"] for r in _q("SELECT source_file, document_type FROM source_documents")}


def _sources(files, pages=None):
    """Citations: [{source_file, document_type[, page]}] for a set of filenames."""
    out = []
    for f in sorted({f for fs in files for f in (fs or "").split(" | ") if f}):
        c = {"source_file": f, "document_type": _doc_types().get(f)}
        if pages and f in pages:
            c["page"] = pages[f]
        out.append(c)
    return out


def _measure_brief(r):
    out = {
        "measure_id": r["measure_id"], "measure_name": r["measure_name"], "edition": r["edition"],
        "kind": r["measure_kind"], "portfolios": r["portfolios"],
    }
    if r["has_pbs_figures"]:
        out.update({
            "payments_net_m": _m(r["payments_net_m"]),
            "payments_spend_m": _m(r["payments_spend_m"]),
            "payments_saving_m": _m(r["payments_saving_m"]),
            "receipts_net_m": _m(r["receipts_net_m"]),
            "spending_agencies": r["spending_agencies"],
            "saving_agencies": r["saving_agencies"],
            "fiscal_years": f"{r['first_fiscal_year']} to {r['last_fiscal_year']}",
        })
    bp2 = {k: _m(r[f"bp2_{k}_m"]) for k in ("payments", "receipts", "capital") if r[f"bp2_{k}_m"] is not None}
    if bp2:
        out["bp2_headline_m"] = bp2
        if r["bp2_has_nfp"]:
            out["bp2_headline_note"] = "some amounts not for publication (nfp) -- totals are understated"
    if r.get("portfolio_payments_m") is not None:
        out["portfolio_payments_m"] = _m(r["portfolio_payments_m"])
    if r["lineage_id"]:
        out["lineage_id"] = r["lineage_id"]
    out["url"] = f"{SITE_URL}/?m={r['measure_id']}"
    return out


def _program(program):
    """program_id, or a name (current or past) that identifies one program."""
    rows = _q("SELECT * FROM programs WHERE program_id = ?", [program])
    if rows:
        return rows[0]
    rows = _q("SELECT * FROM programs WHERE program_name = ? COLLATE NOCASE "
              "OR (' | ' || name_variants || ' | ') LIKE ?", [program, f"% | {program} | %"])
    if len(rows) == 1:
        return rows[0]
    if len(rows) > 1:
        raise ToolError(f"{program!r} names {len(rows)} programs: " + "; ".join(
            f"{r['program_id']} ({r['program_name']}, {r['portfolio']}, {r['agency']})" for r in rows[:8])
            + ". Pass the program_id.")
    raise ToolError(f"No program {program!r}.{_did_you_mean(program, 'programs', 'program_name')} "
                    "Use find_programs.")


def _latest_rounds():
    """'2026-27 Budget (published 2026-05)' etc., for the instructions --
    the model's own sense of "now" comes from its training data."""
    try:
        rows = {r["k"]: r for r in _q(
            "SELECT 'latest' AS k, edition, published FROM editions WHERE is_latest = 1 "
            "UNION ALL SELECT 'budget', edition, published FROM editions WHERE is_latest_budget = 1 "
            "UNION ALL SELECT * FROM (SELECT 'myefo', edition, published FROM editions "
            "WHERE kind = 'MYEFO' ORDER BY seq DESC LIMIT 1)")}
    except sqlite3.Error:
        return ""
    fmt = lambda k: f"{rows[k]['edition']} (published {rows[k]['published']})" if k in rows else "?"  # noqa: E731
    return (f"Most recent round in this data: {fmt('latest')}. Latest Budget: {fmt('budget')}; latest MYEFO: "
            f"{fmt('myefo')}. 'Current estimates' means the most recent round's figures; the current budget "
            f"year is {LATEST_BUDGET_YEAR}. Later rounds may exist but aren't loaded yet.\n\n")


# --------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------

mcp = MCPServer(
    name="australian-budget",
    instructions=(
        "Australian federal budget data, 2014-15 to 2026-27: program expenses from Portfolio "
        "Budget Statements (PBS) and Portfolio Additional Estimates Statements (PAES), and "
        "policy measures from Budget Paper No. 2 and MYEFO Appendix A.\n\n"
        + _latest_rounds() +
        "Showing results to people:\n"
        "- All amounts are $m. Quote them as $m or $bn, never $'000. Pass real_terms=true for "
        f"{CURRENT_FY} dollars when comparing across many years, and say so.\n"
        "- Say whether a figure is an actual or a forecast, and which edition it comes from.\n"
        "- Cite sources: results carry source_file (a workbook or PDF filename) and, for "
        "Budget Paper text, a page. Measures carry a url to the website's page for them.\n"
        "- Show display columns (portfolio, agency, amount_m); *_raw columns are the source's own "
        "spelling, for auditing only. schema_guide marks every column 'show' or 'raw'.\n\n"
        "Tools:\n"
        "- Programs: find_programs -> get_program (historic actuals, then the most recent round's "
        "estimates, plus funding history from measures) and get_program_estimate_history (each "
        "budget round's figures vs the actuals). A program_id already combines a program's renames, name "
        "variants and moves between portfolios or departments where the evidence is strong; weaker "
        "relationships (possible successors, same-named programs run side by side) are listed with their "
        "evidence in get_program's related_programs. Judge those yourself and pass combine_with to fold "
        "them in -- and tell the user when you do.\n"
        "- Transfers between Commonwealth entities (Treasury -> Health via the Medicare Guarantee Fund, "
        "Health -> NDIA, Infrastructure -> ABC...) are tagged at ingest with method, confidence and evidence. "
        "summarise_expenses excludes them by default (transfers='include' for the plain sum) and reports what "
        "it excluded; get_program and list_transfers show the tagged lines. Choose the treatment for the question "
        "and say which you used.\n"
        "- The Contingency Reserve (Budget Paper No. 1) is a program in portfolio 'Whole of Government': "
        "provisions for decisions not yet announced and the conservative bias allowance, which the Budget's "
        "total expenses include but no agency reports. It grows in the forward years.\n"
        "- Totals: summarise_expenses by outcome, agency, portfolio or whole of government, "
        "for any fiscal years: best-available figures (actuals, else latest estimates), the most "
        "recent round's view (basis='latest'), or any one edition's.\n"
        "- 'What has changed since Budget X' (for a portfolio, agency or the whole budget): "
        "compare_budget_rounds(since_edition=X, portfolio=...) gives every Budget's estimates, the outcome and "
        "the programs that moved most in one call; then list_measures(since_edition=..., portfolio=...) for "
        "the decisions. Prefer these to run_sql.\n"
        "- Measures: list_measures (filter/rank by size, spend vs saving, kind such as extension, "
        "edition, portfolio, agency), search_measures (by topic), get_measure (write-up, agency "
        "breakdown, programs, related measures), get_measure_lineage (the chain of measures that "
        "extended or topped up a program).\n"
        "- run_sql for anything else (call describe_schema first).\n\n"
        "Coverage notes:\n"
        "- Measure dollars come from two places. PBS Table 1.2 (agency figures: measure_impacts, "
        "payments_*) covers 2017-18 onward and only agencies whose tables were published as data, "
        "de-duplicated so each agency's money counts once. Budget Paper headline totals (bp2_*) "
        "cover every measure from 2014-15 and exclude 'not for publication' amounts. Defence's "
        "measures table is absent from its Excel files for 2024-25 Budget, 2025-26 Budget and "
        "2023-24 to 2025-26 MYEFO, so use Budget Paper figures for Defence there.\n"
        "- Program totals are program expenses (operating), not general government total "
        "expenses. Defence's are operating expenses only; most capability acquisition is capital.\n"
        "- '2022-23 MYEFO' is only the February 2023 PAES: there was no MYEFO that year "
        "(October 2022 Budget), so no Budget Paper text, and the PAES covered only 27 agencies.\n"
        "- Portfolios were renamed, split and merged in 2022 and 2025. By default totals use the "
        "portfolio in force that year; pass portfolio_as='today' (compare_budget_rounds does by default) to "
        "follow today's portfolio back like for like -- e.g. 'Education' without the skills and employment "
        "work the former DESE held."
    ),
)


# --------------------------------------------------------------------------
# Programs
# --------------------------------------------------------------------------

def _related(pid):
    """Links from this program to programs it was NOT combined with."""
    rows = _q("""SELECT l.link_type, l.confidence, l.evidence,
                        CASE WHEN l.program_id = ? THEN l.other_program_id ELSE l.program_id END AS other
                 FROM program_links l
                 WHERE l.merged = 0 AND (l.program_id = ? OR l.other_program_id = ?)
                   AND l.program_id != l.other_program_id""", [pid, pid, pid])
    names = {r["program_id"]: r for r in _q(
        f"SELECT program_id, program_name, portfolio, agency, first_fiscal_year, last_fiscal_year FROM programs "
        f"WHERE program_id IN ({','.join('?' * len(rows))})", [r["other"] for r in rows])} if rows else {}
    out, seen = [], set()
    for r in sorted(rows, key=lambda r: {"high": 0, "medium": 1, "low": 2}[r["confidence"]]):
        if (r["other"], r["link_type"]) in seen or r["other"] not in names:
            continue
        seen.add((r["other"], r["link_type"]))
        o = names[r["other"]]
        out.append({"program_id": r["other"], "program_name": o["program_name"], "agency": o["agency"],
                    "fiscal_years": f"{o['first_fiscal_year']} to {o['last_fiscal_year']}",
                    "relation": r["link_type"], "confidence": r["confidence"], "evidence": r["evidence"]})
    return out


def _combined_estimates(pids, how):
    """Each edition's figures for one program, or several combined.

    how='auto': programs that forecast side by side (both with non-zero
    budget/forward figures in 2+ of the same editions -- e.g. agencies'
    shares of one initiative) are summed; programs that follow one another
    (a successor) take the larger figure where both report the same year,
    since that's the old one restating the new one's. 'sum' / 'successor'
    force one rule. Returns (rows, method)."""
    rows = _q(f"""SELECT e.*, d.published, d.is_latest FROM program_estimates e JOIN editions d USING (edition)
                  WHERE e.program_id IN ({','.join('?' * len(pids))}) ORDER BY e.edition_seq, e.fiscal_year""", pids)
    if len(pids) == 1:
        return rows, None
    forecasts = defaultdict(set)
    for r in rows:
        if r["estimate_type"] in ("budget", "forward_estimate") and r["amount_m"]:
            forecasts[r["program_id"]].add(r["edition_seq"])
    side_by_side = {frozenset((a, b)) for i, a in enumerate(pids) for b in pids[i + 1:]
                    if len(forecasts[a] & forecasts[b]) >= 2}
    by_key = defaultdict(dict)
    for r in rows:
        by_key[(r["edition_seq"], r["fiscal_year"], r["estimate_type"])][r["program_id"]] = r
    out, used = [], set()
    for key, per in sorted(by_key.items()):
        present = list(per)
        if how == "sum":
            groups = [present]
        elif how == "successor":
            groups = [[p_] for p_ in present]
        else:   # clusters of side-by-side programs are summed; across clusters, the larger wins
            groups = []
            for p_ in present:
                g = next((g for g in groups if any(frozenset((p_, q)) in side_by_side for q in g)), None)
                g.append(p_) if g else groups.append([p_])
        totals = [(sum(per[p_]["amount_m"] for p_ in g), g) for g in groups]
        amt, g = max(totals, key=lambda t: abs(t[0]))
        trans = sum(per[p_]["transfers_m"] for p_ in g)
        if len(g) > 1:
            used.add("summed")
        if len(groups) > 1:
            used.add("larger of overlapping reports")
        base = dict(per[g[0]])
        base.update(amount_m=amt, transfers_m=trans,
                    agency=" | ".join(sorted({per[p_]["agency"] or "" for p_ in g})) or None,
                    source_file=" | ".join(sorted({per[p_]["source_file"] for p_ in g})))
        out.append(base)
    method = {"how": how, "pairs_reported_side_by_side": len(side_by_side),
              "applied": sorted(used) or ["no overlapping reports"],
              "rule": "side-by-side programs summed; where a successor overlaps its predecessor, the larger "
                      "figure is kept" if how == "auto" else how}
    return out, method


def _resolve_programs(program, combine_with):
    p = _program(program)
    pids = [p["program_id"]]
    for other in combine_with or []:
        o = _program(other)["program_id"]
        if o not in pids:
            pids.append(o)
    return p, pids


@mcp.tool(annotations=RO)
def find_programs(query: str, portfolio: str | None = None, agency: str | None = None, limit: int = 25) -> list:
    """Find programs by (partial) name -- current or any past name. Returns
    program_id for get_program / get_program_estimate_history, with the
    names, portfolios and years it covers and its latest-year figure.

    A program's renames, name variants and moves between portfolios or
    departments are already combined into one row when the evidence is
    strong. related_programs counts links that were NOT combined
    (same-named programs run side by side, successors) -- get_program shows
    them with their evidence."""
    _check(portfolio, "program_expense_series", "portfolio", "portfolio")
    args = [f"%{query}%", f"%{query}%"]
    where = "(p.program_name LIKE ? OR p.name_variants LIKE ?)"
    if portfolio:
        where += " AND (' | ' || p.portfolios || ' | ') LIKE ?"
        args.append(f"% | {portfolio} | %")
    if agency:
        where += " AND EXISTS (SELECT 1 FROM program_units u WHERE u.program_id = p.program_id " \
                 "AND u.agency LIKE ?)"
        args.append(f"%{agency}%")
    rows = _q(f"""SELECT p.*, (SELECT amount_m FROM program_expense_series s
                               WHERE s.program_id = p.program_id AND s.fiscal_year = ?) AS latest_m,
                         (SELECT group_concat(DISTINCT link_type) FROM program_links l WHERE l.merged = 0
                            AND l.program_id != l.other_program_id
                            AND (l.program_id = p.program_id OR l.other_program_id = p.program_id)) AS related
                  FROM programs p WHERE {where}
                  ORDER BY p.last_fiscal_year DESC, p.program_name LIMIT ?""",
              [LATEST_BUDGET_YEAR] + args + [max(1, min(limit, 100))])
    if not rows:
        raise ToolError(f"No program name contains {query!r}. Try a shorter or different keyword.")
    out = []
    for r in rows:
        e = {"program_id": r["program_id"], "program_name": r["program_name"], "portfolio": r["portfolio"],
             "agency": r["agency"], "fiscal_years": f"{r['first_fiscal_year']} to {r['last_fiscal_year']}",
             f"{LATEST_BUDGET_YEAR}_m": _m(r["latest_m"])}
        if r["combined_from"] != "single":
            e["combined_from"] = r["combined_from"]
            e["name_variants"] = r["name_variants"]
            e["portfolios"] = r["portfolios"]
        if r["related"]:
            e["related_programs"] = r["related"]
        out.append(e)
    return _check_size(out)


@mcp.tool(annotations=RO)
def get_program(
    program: str,
    combine_with: list[str] | None = None,
    combine_how: str = "auto",
    real_terms: bool = False,
    include_measures: bool = True,
    measures_limit: int = 20,
) -> dict:
    """One program (program_id from find_programs, or its name):

    - actuals: each past year's reported outcome, and the edition that
      reported it.
    - latest_estimates: the most recent round's figures for the years
      after the last actual -- the current year and forward estimates.
    - years_without_actual_or_latest_estimate: years only an older round
      covered (e.g. a program that has ended).
    - combined: the published streams already joined into this program
      (renames, name variants, moves) and the evidence for each join.
    - related_programs: programs it was NOT combined with -- same-named
      programs run side by side, hand-checked successors, possible
      successors -- each with confidence and evidence. Judge them; to
      combine, pass their program_ids as combine_with.
    - funding_history: policy measures that touched the program,
      chronological, grouped into lineages (a measure plus the extensions
      and top-ups that cite it).

    combine_with: other program_ids to fold into this one for the answer.
    combine_how: 'auto' (sum programs reported side by side, take the larger
    figure where a successor overlaps its predecessor), 'sum', or
    'successor'. Say to the user that you combined them, and why."""
    if combine_how not in ("auto", "sum", "successor"):
        raise ToolError("combine_how must be 'auto', 'sum' or 'successor'")
    p, pids = _resolve_programs(program, combine_with)
    pid = p["program_id"]
    est, method = _combined_estimates(pids, combine_how)
    if not est:
        raise ToolError(f"No figures for {program!r}.")
    series = stitch_series([dict(r, amount_thousands=r["amount_m"] * 1000) for r in est])
    meta = {(r["edition"], r["fiscal_year"], r["estimate_type"]): r for r in est}
    last_seq = max(r["edition_seq"] for r in est)
    latest = [r for r in est if r["edition_seq"] == last_seq]

    out = {
        "program_id": pid if len(pids) == 1 else pids, "program_name": p["program_name"],
        "portfolio": p["portfolio"], "agency": p["agency"],
        "outcome": f"{p['outcome_number']}: {p['outcome_description']}", "units": _units(real_terms),
    }
    if method:
        others = _q(f"SELECT program_id, program_name, agency FROM programs WHERE program_id IN "
                    f"({','.join('?' * (len(pids) - 1))})", pids[1:])
        out["combined_on_request"] = {"with": others, **method}
    if p["n_units"] > 1:
        why = _q("SELECT DISTINCT link_type, evidence FROM program_links WHERE merged = 1 AND program_id = ? "
                 "AND other_program_id = ?", [pid, pid])
        out["combined"] = {"why": p["combined_from"], "name_variants": p["name_variants"],
                           "portfolios": p["portfolios"],
                           "evidence": [f"{w['link_type']}: {w['evidence']}" for w in why[:8]]}
    actuals = [r for r in series if r["estimate_type"] == "estimated_actual"]
    out["actuals"] = {
        r["fiscal_year"]: {"amount_m": _m(_real(r["amount_thousands"] / 1000, r["fiscal_year"], real_terms)),
                           "reported_in": r["edition"]}
        for r in actuals}
    last_actual = max((r["fiscal_year"] for r in actuals), default="")
    forward = [r for r in latest if r["fiscal_year"] > last_actual
               and r["estimate_type"] in ("revised_estimate", "budget", "forward_estimate")]
    out["latest_estimates"] = {
        "edition": latest[0]["edition"], "published": latest[0]["published"],
        "is_most_recent_round": bool(latest[0]["is_latest"]),
        "amount_m_by_fiscal_year": {r["fiscal_year"]: _m(_real(r["amount_m"], r["fiscal_year"], real_terms))
                                    for r in forward},
    }
    if not latest[0]["is_latest"]:
        out["latest_estimates"]["note"] = ("not in the most recent round -- it may have ended, or continue under "
                                           "another name (see related_programs)")
    covered = {r["fiscal_year"] for r in actuals} | {r["fiscal_year"] for r in forward}
    gaps = {r["fiscal_year"]: {"amount_m": _m(_real(r["amount_thousands"] / 1000, r["fiscal_year"], real_terms)),
                               "basis": r["estimate_type"], "edition": r["edition"]}
            for r in series if r["fiscal_year"] not in covered}
    if gaps:
        out["years_without_actual_or_latest_estimate"] = gaps
    rel = [r for x in pids for r in _related(x) if r["program_id"] not in pids]
    if rel:
        out["related_programs"] = rel[:12]

    # Expense lines and transfers, as the latest edition reporting the program publishes them.
    ed = latest[0]["edition"]
    line_rows = _q(f"""SELECT l.*, t.method, t.confidence, t.evidence
                       FROM program_expense_lines l
                       JOIN (SELECT DISTINCT source_file, outcome_number, program_number FROM program_expenses
                             WHERE edition = ? AND program_id IN ({','.join('?' * len(pids))})) pe
                         ON pe.source_file = l.source_file AND pe.outcome_number = l.outcome_number
                        AND pe.program_number = l.program_number
                       LEFT JOIN expense_transfers t ON t.edition = l.edition AND t.source_file = l.source_file
                        AND t.sheet_name = l.sheet_name AND t.outcome_number = l.outcome_number
                        AND t.program_number = l.program_number AND t.line_no = l.line_no
                       WHERE l.edition = ? AND l.is_primary = 1 ORDER BY l.line_no, l.fiscal_year""",
                   [ed] + pids + [ed])
    lines = {}
    for r in line_rows:
        k = (r["source_file"], r["sheet_name"], r["outcome_number"], r["program_number"], r["line_no"])
        ln = lines.setdefault(k, {"line": r["line_label"], "appropriation_type": r["appropriation_type"],
                                  "side": r["side"], "amount_m_by_fiscal_year": {}})
        ln["amount_m_by_fiscal_year"][r["fiscal_year"]] = _m(_real(r["amount_m"], r["fiscal_year"], real_terms))
        if r["footnote"]:
            ln["footnote"] = r["footnote"]
        if r["transfer_type"]:
            ln["transfer"] = {"type": r["transfer_type"], "receiver": r["transfer_receiver"],
                              "excluded_from_totals": bool(r["transfer_excluded"]), "method": r["method"],
                              "confidence": r["confidence"], "evidence": r["evidence"]}
    if lines:
        out["expense_lines"] = {"edition": ed, "lines": list(lines.values())[:25],
                                "note": "how the program is funded line by line, as published; appropriation_type "
                                        "can change between years for the same activity (see footnotes)"}
    trans = {r["fiscal_year"]: r["transfers_m"] for r in est if r["edition"] == ed and r["transfers_m"]}
    if trans:
        out["transfers"] = {
            "edition": ed,
            "transfers_m_by_fiscal_year": {fy: _m(_real(v, fy, real_terms)) for fy, v in sorted(trans.items())},
            "lines": [ln["line"] + " -> " + str(ln["transfer"]["receiver"]) for ln in lines.values()
                      if ln.get("transfer", {}).get("excluded_from_totals")],
            "treatment": "this much of the program's figures is money passed to another Commonwealth entity that "
                         "reports the spending itself; summarise_expenses leaves it out of totals by default. "
                         + _TRANSFER_TREATMENT,
        }

    if include_measures:
        direct = _q(f"""SELECT s.*, group_concat(DISTINCT m.agency) AS via
                        FROM measure_programs m JOIN measure_summary s
                          ON s.measure_id = m.measure_id AND s.edition = m.edition
                        WHERE m.program_id IN ({','.join('?' * len(pids))})
                        GROUP BY s.measure_id, s.edition""", pids)
        lineages = {d["lineage_id"] for d in direct if d["lineage_id"]}
        linked = _q(f"""SELECT * FROM measure_summary WHERE lineage_id IN ({','.join('?' * len(lineages))})""",
                    sorted(lineages)) if lineages else []
        direct_keys = {(d["measure_id"], d["edition"]) for d in direct}
        allm = {(r["measure_id"], r["edition"]): r for r in linked}
        allm.update({(d["measure_id"], d["edition"]): d for d in direct})
        groups = defaultdict(list)
        for k, r in allm.items():
            groups[r["lineage_id"] or f"single:{k[0]}@{k[1]}"].append(r)
        ordered = sorted(groups.values(), key=lambda g: min(r["edition_seq"] for r in g))
        limit = max(1, min(measures_limit, 60))
        history, shown = [], 0
        for g in ordered:
            g.sort(key=lambda r: r["edition_seq"])
            entries = []
            for r in g:
                b = _measure_brief(r)
                b["touches_this_program"] = (r["measure_id"], r["edition"]) in direct_keys
                entries.append(b)
            history.append(entries if len(entries) > 1 else entries[0])
            shown += len(entries)
            if shown >= limit:
                break
        out["funding_history"] = history
        out["funding_history_note"] = (
            f"{len(allm)} measures in {len(groups)} groups"
            + (f"; showing the first {shown} -- raise measures_limit for more" if shown < len(allm) else "")
            + ". A list is one lineage (each cites the one before); touches_this_program=false means an "
              "earlier/later step of the lineage without agency-level program data. Totals are for the whole "
              "measure, all agencies.")
    used = {(r["edition"], r["fiscal_year"], r["estimate_type"]) for r in series} | \
           {(r["edition"], r["fiscal_year"], r["estimate_type"]) for r in forward}
    out["sources"] = _sources(meta[k]["source_file"] for k in used if k in meta)
    return _check_size(out, "set include_measures=false or a smaller measures_limit")


@mcp.tool(annotations=RO)
def get_program_estimate_history(
    program: str,
    combine_with: list[str] | None = None,
    combine_how: str = "auto",
    from_budget_year: str | None = None,
    fiscal_years: str | None = None,
    include_myefo: bool = True,
    real_terms: bool = False,
) -> dict:
    """How a program's estimates moved round by round: for each edition
    (Budget and MYEFO), what it said for each fiscal year, next to the
    actual once reported. Use it for "how have the estimates changed" and
    "how accurate were the forecasts". from_budget_year (e.g. '2021-22')
    and fiscal_years ('2023-24:2029-30') trim the table. combine_with /
    combine_how work as in get_program."""
    if combine_how not in ("auto", "sum", "successor"):
        raise ToolError("combine_how must be 'auto', 'sum' or 'successor'")
    p, pids = _resolve_programs(program, combine_with)
    est, method = _combined_estimates(pids, combine_how)
    fys = set(_fiscal_years(fiscal_years)) if fiscal_years else None
    kinds = {r["edition"]: r["kind"] for r in _q("SELECT edition, kind FROM editions")}
    by = {r["edition"]: r["budget_year"] for r in _q("SELECT edition, budget_year FROM editions")}
    rows = [r for r in est if by[r["edition"]] >= (from_budget_year or "0000")
            and (include_myefo or kinds[r["edition"]] == "Budget")]
    if not rows:
        raise ToolError("No estimates in that range.")
    rounds = defaultdict(dict)
    for r in rows:
        if fys and r["fiscal_year"] not in fys:
            continue
        label = {"estimated_actual": "actual", "revised_estimate": "revised"}.get(r["estimate_type"], "")
        v = _m(_real(r["amount_m"], r["fiscal_year"], real_terms))
        rounds[r["edition"]][r["fiscal_year"]] = f"{v} ({label})" if label else v
    series = stitch_series([dict(r, amount_thousands=r["amount_m"] * 1000) for r in est])
    out = {
        "program_id": p["program_id"] if len(pids) == 1 else pids, "program_name": p["program_name"],
        "units": _units(real_terms),
        "estimates_by_round": dict(rounds),
        "actuals": {a["fiscal_year"]: {"amount_m": _m(_real(a["amount_thousands"] / 1000, a["fiscal_year"],
                                                            real_terms)), "edition": a["edition"]}
                    for a in series if a["estimate_type"] == "estimated_actual"
                    and (not fys or a["fiscal_year"] in fys)},
        "note": "each round lists the years it reported; '(actual)' = that round's reported outcome for a "
                "finished year, '(revised)' = a mid-year revised estimate, plain numbers are budget/forward "
                "estimates. Rounds appear in publication order.",
        "sources": _sources(r["source_file"] for r in rows),
    }
    if method:
        out["combined_on_request"] = method
    return _check_size(out, "pass from_budget_year or fiscal_years, or include_myefo=false")


_TRANSFER_TREATMENT = (
    "Transfers between Commonwealth entities are counted where the money is spent, not where it's passed on: "
    "special_account_transfer (e.g. Treasury's Medicare Guarantee Fund credit, spent by Health on MBS/PBS), "
    "payment_to_corporate_entity (e.g. Health -> NDIA, Infrastructure -> ABC), purchase_of_services (one "
    "entity buying services from another, taken off the seller). Excluding them is right for 'how much does "
    "government spend' and for whole-of-government or portfolio totals; including them is right for 'what does "
    "this agency administer' or when reproducing an agency's own published totals. Each tag has a confidence "
    "and evidence (list_transfers) -- say which treatment you used. tagged_but_kept_m is tagged lines left in "
    "totals because the receiver couldn't be identified; payments to corporate entities among them (Industry's "
    "summary-level payments to CSIRO, ANSTO, NRFC...; Health's program 1.1 payments) are likely double counted "
    "against the receivers' own expenses -- mention it when it matters to the answer.")


_PORTFOLIO_NOW_NOTE = (
    "portfolio = where each program's work sits today (programs.portfolio_now): ceased programs follow "
    "the rest of their outcome, their successor or their agency. Purchase-of-services and tagged transfers, "
    "known only per agency, follow the agency's main portfolio today.")


@lru_cache(maxsize=None)
def _table_columns(table):
    return [r["name"] for r in _q(f"PRAGMA table_info({table})")]


def _with_portfolio_now(table):
    """`table` as a subquery whose portfolio column is programs.portfolio_now."""
    cols = ", ".join("coalesce(p.portfolio_now, t.portfolio) AS portfolio" if c == "portfolio" else f"t.{c}"
                     for c in _table_columns(table))
    return f"(SELECT {cols} FROM {table} t LEFT JOIN programs p USING (program_id))"


@lru_cache(maxsize=None)
def _agency_portfolio_now():
    """agency -> the portfolio today of most of its money (for per-agency items)."""
    best = {}
    for r in _q("""SELECT e.agency, p.portfolio_now AS pn, sum(abs(e.amount_m)) AS m FROM program_estimates e
                   JOIN programs p USING (program_id) WHERE p.portfolio_now IS NOT NULL
                   GROUP BY e.agency, p.portfolio_now"""):
        if r["agency"] not in best or r["m"] > best[r["agency"]][1]:
            best[r["agency"]] = (r["pn"], r["m"])
    return {a: pn for a, (pn, _) in best.items()}


def _latest_edition():
    return _q("SELECT edition FROM editions WHERE is_latest = 1")[0]["edition"]


@mcp.tool(annotations=RO)
def summarise_expenses(
    group_by: str = "portfolio",
    fiscal_years: str | list[str] | None = None,
    portfolio: str | None = None,
    agency: str | None = None,
    outcome_number: int | None = None,
    basis: str = "best",
    transfers: str = "exclude",
    real_terms: bool = False,
    limit: int = 40,
    portfolio_as: str = "year",
) -> dict:
    """Total program expenses ($m) grouped by 'whole_of_government',
    'portfolio', 'agency', 'outcome' or 'program', for one or more fiscal
    years ('2025-26', '2020-21:2026-27', or a list; default the latest
    budget year). Filter with portfolio / agency (substring) /
    outcome_number to drill down: portfolio -> its agencies -> an agency's
    outcomes -> an outcome's programs.

    basis='best' uses each program's best available figure per year
    (actual where reported, else the latest estimate). basis='latest' uses
    the most recent round's own figures; basis='<edition>' (e.g. '2025-26
    MYEFO') any one round's -- that round's picture of the budget and
    forward years. Groups use the portfolio, agency and outcome in force
    for each year.

    portfolio_as='today' groups and filters every year by the portfolio
    each program's work sits in now, following machinery-of-government
    changes back (portfolio='Education' then covers today's Education
    programs and the former DESE's school and higher education running
    costs, not its skills and employment work). Use it whenever a
    comparison crosses a portfolio rename or split (2022, 2025).

    transfers='exclude' (default) leaves out money one Commonwealth entity
    pays another that reports the spending itself, so totals are close to
    the Budget's total expenses; 'include' gives the plain sum of what each
    agency reports. The result says what was excluded, the largest items,
    and how confident each tag is."""
    levels = {"whole_of_government": None, "portfolio": "portfolio", "agency": "agency",
              "outcome": "outcome_number", "program": "program_id"}
    if group_by not in levels:
        raise ToolError(f"group_by must be one of {', '.join(levels)}")
    if transfers not in ("exclude", "include"):
        raise ToolError("transfers must be 'exclude' or 'include'")
    if portfolio_as not in ("year", "today"):
        raise ToolError("portfolio_as must be 'year' or 'today'")
    exclude = transfers == "exclude"
    fys = _fiscal_years(fiscal_years)
    if basis == "latest":
        basis = _latest_edition()
    if basis == "best":
        table, where, args = "program_expense_series", [], []
    else:
        _check_edition(basis)
        table, where, args = "program_estimates", ["edition = ?"], [basis]
    today = portfolio_as == "today"
    _check(portfolio, "programs" if today else table, "portfolio_now" if today else "portfolio", "portfolio")
    if today:
        table = _with_portfolio_now(table)
    filt, fargs = [], []
    if portfolio:
        filt.append("portfolio = ?")
        fargs.append(portfolio)
    if agency:
        filt.append("agency LIKE ?")
        fargs.append(f"%{agency}%")
    where.append(f"fiscal_year IN ({','.join('?' * len(fys))})")
    args += fys
    if outcome_number is not None:
        where.append("outcome_number = ?")
        args.append(outcome_number)
    where += filt
    args += fargs
    key = levels[group_by]
    sel = {"portfolio": "portfolio", "agency": "agency, portfolio",
           "outcome_number": "agency, outcome_number, max(outcome_description) AS outcome_description",
           "program_id": "program_id, max(program_name) AS program_name, agency"}.get(key, "'all' AS g")
    grp = {"portfolio": "portfolio", "agency": "agency, portfolio", "outcome_number": "agency, outcome_number",
           "program_id": "program_id, agency"}.get(key, "g")
    actual_col = "sum(is_actual)" if basis == "best" else "sum(estimate_type = 'estimated_actual')"
    rows = _q(f"""SELECT {sel}, fiscal_year, sum(amount_m) AS m, sum(transfers_m) AS t, {actual_col} AS n_actual,
                         count(*) AS n, group_concat(DISTINCT source_file) AS files
                  FROM {table} WHERE {' AND '.join(where)} GROUP BY {grp}, fiscal_year""", args)
    if not rows:
        raise ToolError("Nothing matches. Check the filters (portfolio names change over time -- try "
                        "group_by='portfolio' for that year) and the fiscal years.")

    # purchase_of_services: taken off the selling agency, so only where groups are agencies or wider.
    services = defaultdict(float)     # (agency, portfolio, fy) -> $m
    if exclude and key in (None, "portfolio", "agency") and outcome_number is None:
        sv_where, sv_args = [f"fiscal_year IN ({','.join('?' * len(fys))})"] + filt, fys + fargs
        if basis != "best":
            sv_where.append("edition = ?")
            sv_args.append(basis)
        if today:
            amap = _agency_portfolio_now()
            sv_where = [w.replace("portfolio = ?", "agency IN (SELECT value FROM json_each(?))") for w in sv_where]
            sv_args = [json.dumps([a for a, pn in amap.items() if pn == portfolio]) if a == portfolio
                       and portfolio else a for a in sv_args]
        for r in _q(f"""SELECT s.agency, s.portfolio, s.fiscal_year, s.amount_m, d.seq FROM service_receipts s
                        JOIN editions d USING (edition) WHERE {' AND '.join(sv_where)}""", sv_args):
            if today:
                r["portfolio"] = amap.get(r["agency"], r["portfolio"])
            k = (r["agency"], r["portfolio"], r["fiscal_year"])
            if basis != "best" or r["seq"] >= services.get(k + ("seq",), 0):   # best: latest edition's figure
                services[k] = r["amount_m"]
                services[k + ("seq",)] = r["seq"]
        services = {k: v for k, v in services.items() if len(k) == 3}

    groups = defaultdict(dict)
    basis_by_fy = defaultdict(lambda: [0, 0])
    gross = defaultdict(float)
    excluded_t = defaultdict(float)
    excluded_s = defaultdict(float)
    for r in rows:
        if key == "portfolio":
            label = r["portfolio"]
        elif key == "agency":
            label = f"{r['agency']} ({r['portfolio']})"
        elif key == "outcome_number":
            label = f"{r['agency']} -- Outcome {r['outcome_number']}: {r['outcome_description']}"
        elif key == "program_id":
            label = f"{r['program_name']} [{r['program_id']}] ({r['agency']})"
        else:
            label = "Whole of government (program expenses)"
        fy = r["fiscal_year"]
        sv = 0.0
        if services:
            sv = sum(v for (ag, port, y), v in services.items() if y == fy and (
                key is None or (key == "portfolio" and port == r["portfolio"])
                or (key == "agency" and ag == r["agency"] and port == r["portfolio"])))
        value = r["m"] - (r["t"] + sv if exclude else 0)
        groups[label][fy] = (groups[label].get(fy) or 0) + value
        gross[fy] += r["m"]
        excluded_t[fy] += r["t"] if exclude else 0
        excluded_s[fy] += sv
        basis_by_fy[fy][0] += r["n_actual"]
        basis_by_fy[fy][1] += r["n"]
    for g in groups.values():
        for fy in g:
            g[fy] = _m(_real(g[fy], fy, real_terms))
    order = sorted(groups, key=lambda g: -abs(groups[g].get(fys[-1]) or 0))
    limit = max(1, min(limit, 100))
    out = {
        "group_by": group_by, "basis": basis, "units": _units(real_terms), "transfers": transfers,
        "portfolio_as": portfolio_as,
        "totals_m": {fy: (_m(sum(g.get(fy) or 0 for g in groups.values()))
                          if any(fy in g for g in groups.values()) else None) for fy in fys},
        "groups": {g: groups[g] for g in order[:limit]},
        "basis_by_fiscal_year": {fy: ("actual" if a == n else "estimate" if a == 0 else f"{a}/{n} programs actual")
                                 for fy, (a, n) in sorted(basis_by_fy.items())},
    }
    if len(order) > limit:
        out["note"] = f"showing the largest {limit} of {len(order)} groups; totals include all"
    if today:
        out["portfolio_as_note"] = _PORTFOLIO_NOW_NOTE
    # What the transfer treatment did, and the largest items, so the caller can judge it.
    tag_edition = basis if basis != "best" else _latest_edition()
    t_where, t_args = ["l.edition = ?", "l.fiscal_year = ?", "l.is_primary = 1", "l.transfer_type IS NOT NULL"], \
        [tag_edition, fys[-1]]
    if portfolio and today:
        t_where.append("d.agency IN (SELECT value FROM json_each(?))")
        t_args.append(json.dumps([a for a, pn in _agency_portfolio_now().items() if pn == portfolio]))
    elif portfolio:
        t_where.append("d.portfolio = ?")
        t_args.append(portfolio)
    if agency:
        t_where.append("(d.agency LIKE ? OR l.transfer_receiver LIKE ?)")
        t_args += [f"%{agency}%", f"%{agency}%"]
    tagged = _q(f"""SELECT d.agency AS payer, l.line_label, l.transfer_type, l.transfer_receiver AS receiver,
                           l.transfer_excluded AS excluded, t.confidence, max(l.amount_m) AS amount_m
                    FROM program_expense_lines l JOIN source_documents d ON d.source_file = l.source_file
                    LEFT JOIN expense_transfers t ON t.edition = l.edition AND t.source_file = l.source_file
                      AND t.sheet_name = l.sheet_name AND t.outcome_number = l.outcome_number
                      AND t.program_number = l.program_number AND t.line_no = l.line_no
                    WHERE {' AND '.join(t_where)}
                    GROUP BY l.source_file, l.sheet_name, l.outcome_number, l.program_number, l.line_no
                    ORDER BY abs(max(l.amount_m)) DESC""", t_args)
    out["transfer_treatment"] = {
        "gross_totals_m": {fy: _m(_real(gross[fy], fy, real_terms)) for fy in fys if fy in gross},
        "transfers_excluded_m": {fy: _m(_real(excluded_t[fy], fy, real_terms)) for fy in fys if fy in gross},
        **({"purchase_of_services_excluded_m": {fy: _m(_real(excluded_s[fy], fy, real_terms)) for fy in fys
                                               if fy in gross}} if services else {}),
        f"largest_tagged_lines_{fys[-1]}_{tag_edition.replace(' ', '_')}": [
            {"payer": t["payer"], "line": t["line_label"], "type": t["transfer_type"], "receiver": t["receiver"],
             "amount_m": _m(t["amount_m"]), "confidence": t["confidence"],
             "excluded": bool(t["excluded"])} for t in tagged[:6]],
        "tagged_but_kept_m": _m(sum(t["amount_m"] for t in tagged if not t["excluded"])),
        "how_to_read": _TRANSFER_TREATMENT + (
            " purchase_of_services is only known per agency (not per program or outcome), and only for the two "
            "years each resource statement covers." if key not in (None, "portfolio", "agency") or outcome_number
            else ""),
    }
    if group_by in ("whole_of_government", "portfolio"):
        out["caution"] = ("totals include the Contingency Reserve (portfolio 'Whole of Government', from Budget "
                          "Paper No. 1) -- provisions the Budget counts but no agency reports. Net of transfers, they "
                          "run about $15-17bn (~2%) a year above the Budget's total expenses, mostly items agencies "
                          "expense under accounting standards that the Budget treats as other economic flows "
                          "(DVA's compensation-liability revaluations, the ATO's bad and doubtful debts)")
    out["sources_count"] = len({f for r in rows for f in (r["files"] or "").split(",")})
    out["sources_note"] = "drill down (filters) or use get_program for workbook-level citations"
    return _check_size(out, "fewer fiscal years, a filter, or a smaller limit")


def _regroup(groups):
    """Program groups are keyed 'name [id] (agency)'; join one program's rows across agency and name changes
    under its latest name."""
    out, names = {}, {}
    for label, years in groups.items():
        m = re.search(r"\[([0-9a-f]{8})\]", label)
        key = m.group(1) if m else label
        for fy, v in years.items():
            out.setdefault(key, {})[fy] = _m((out.get(key, {}).get(fy) or 0) + (v or 0))
        names.setdefault(key, label)
    return {names[k] if not re.fullmatch(r"[0-9a-f]{8}", k) else k: v for k, v in out.items()}


@mcp.tool(annotations=RO)
def compare_budget_rounds(
    since_edition: str,
    portfolio: str | None = None,
    agency: str | None = None,
    outcome_number: int | None = None,
    group_by: str = "program",
    fiscal_years: str | None = None,
    include_myefo: bool = False,
    portfolio_as: str = "today",
    transfers: str = "exclude",
    real_terms: bool = False,
    limit: int = 25,
) -> dict:
    """"What has changed since Budget X" in one call: what each Budget from
    since_edition (e.g. '2022-23 March Budget') to the latest said for each
    fiscal year, next to the outcome (actuals, else the latest estimated
    actual), for a portfolio / agency / outcome or the whole government.

    Returns the rounds' totals by year; plan_vs_outcome, the first round's
    plan against the outcome over the years it planned that have
    finished or nearly so; and the groups (group_by: 'program' (default),
    'agency', 'outcome', 'portfolio' or 'whole_of_government') ranked by
    how far they moved from that plan, with the latest round's forward
    years. portfolio_as='today' (default) follows today's portfolio back
    across renames and splits, so the comparison is like for like.

    MYEFO rounds are left out unless include_myefo: their PAES cover only
    the agencies with changes, so their totals are partial. Then use
    list_measures(since_edition=...) for the decisions behind the change,
    and get_program_estimate_history for one program's rounds."""
    _check_edition(since_edition)
    eds = _q("SELECT edition, seq, kind, budget_year FROM editions ORDER BY seq")
    start = next(e for e in eds if e["edition"] == since_edition)
    rounds = [e for e in eds if e["seq"] >= start["seq"] and (include_myefo or e["kind"] == "Budget")]
    if start not in rounds:
        rounds.insert(0, start)
    by0 = int(start["budget_year"][:4])
    fys = _fiscal_years(fiscal_years or f"{by0 - 1}-{str(by0)[2:]}:{by0 + 7}-{str(by0 + 8)[2:]}")
    common = dict(fiscal_years=fys, portfolio=portfolio, agency=agency, outcome_number=outcome_number,
                  transfers=transfers, real_terms=real_terms, limit=100, portfolio_as=portfolio_as)

    def run(basis, gb):
        try:
            return summarise_expenses(group_by=gb, basis=basis, **common)
        except ToolError:
            return None

    by_round = {}
    for e in rounds:
        r = run(e["edition"], "whole_of_government")
        if r:
            by_round[e["edition"]] = {fy: v for fy, v in r["totals_m"].items() if v is not None}
    best = run("best", "whole_of_government")
    if not best or not by_round:
        raise ToolError("Nothing matches. Check the portfolio/agency name (see summarise_expenses) and years.")
    outcome = {fy: v for fy, v in best["totals_m"].items() if v is not None}
    kind = best["basis_by_fiscal_year"]
    latest = rounds[-1]["edition"]
    # The first round's own planned years: from its budget year until the outcome is no longer an actual
    # or the latest round's estimated actual.
    first = by_round.get(since_edition, {})
    latest_by = int(rounds[-1]["budget_year"][:4])
    done = [fy for fy in fys if fy >= start["budget_year"] and fy in first and fy in outcome
            and int(fy[:4]) < latest_by]
    out = {
        "scope": {k: v for k, v in dict(portfolio=portfolio, agency=agency, outcome_number=outcome_number).items()
                  if v is not None} or "whole of government",
        "units": _units(real_terms), "portfolio_as": portfolio_as, "transfers": transfers,
        "rounds": by_round,
        "outcome": {fy: {"amount_m": v, "basis": (f"estimated actual ({latest})" if int(fy[:4]) == latest_by - 1
                                                   and rounds[-1]["kind"] == "Budget" else kind.get(fy))}
                    for fy, v in outcome.items() if int(fy[:4]) < latest_by},
    }
    if done:
        plan, got = sum(first[fy] for fy in done), sum(outcome[fy] for fy in done)
        out["plan_vs_outcome"] = {
            "years": f"{done[0]} to {done[-1]}", "plan_m": _m(plan), "outcome_m": _m(got),
            "change_m": _m(got - plan), "change_pct": round(100 * (got - plan) / plan, 1) if plan else None,
            "by_year": {fy: {"plan_m": first[fy], "outcome_m": outcome[fy], "change_m": _m(outcome[fy] - first[fy])}
                        for fy in done},
        }
    if group_by != "whole_of_government":
        g0, gb, gl = run(since_edition, group_by), run("best", group_by), run(latest, group_by)
        g0, gb, gl = (_regroup(x["groups"]) if x else {} for x in (g0, gb, gl))
        fwd = [fy for fy in fys if int(fy[:4]) >= latest_by]
        if group_by == "program":
            names = {r["program_id"]: (r["program_name"], r["agency"]) for r in _q(
                f"SELECT program_id, program_name, agency FROM programs WHERE program_id IN "
                f"({','.join('?' * len(set(g0) | set(gb) | set(gl)))})", list(set(g0) | set(gb) | set(gl)))}
        rows = []
        for g in set(g0) | set(gb) | set(gl):
            plan = sum((g0.get(g) or {}).get(fy) or 0 for fy in done)
            got = sum((gb.get(g) or {}).get(fy) or 0 for fy in done)
            label = f"{names[g][0]} [{g}] ({names[g][1]})" if group_by == "program" and g in names else g
            rows.append({"group": label, "plan_m": _m(plan), "outcome_m": _m(got), "change_m": _m(got - plan),
                         f"latest_{fwd[0]}_to_{fwd[-1]}_m" if fwd else "latest_m":
                             {fy: (gl.get(g) or {}).get(fy) for fy in fwd if (gl.get(g) or {}).get(fy) is not None}})
        rows.sort(key=lambda r: -abs(r["change_m"] or 0))
        limit = max(1, min(limit, 60))
        out["groups"] = rows[:limit]
        if len(rows) > limit:
            out["groups_note"] = f"largest {limit} of {len(rows)} groups by change; the totals include all"
        out["groups_note_names"] = ("a group absent from one side is new or ceased (or renamed into a weaker "
                                    "link -- see get_program's related_programs)")
    out["how_to_read"] = (
        f"rounds: each Budget's figures by year -- its first year is that round's estimated actual for the year "
        f"then ending. outcome: actuals where reported, else the {latest}'s estimated actual. plan_vs_outcome "
        f"sums {since_edition}'s plan over the years since finished. Nominal unless real_terms. One-off "
        f"accounting items (e.g. a loan write-down) show as a jump in one program and year; mention them.")
    if portfolio_as == "today":
        out["portfolio_as_note"] = _PORTFOLIO_NOW_NOTE
    return _check_size(out, "group_by='agency' or a smaller limit, or narrower fiscal_years")


@mcp.tool(annotations=RO)
def list_transfers(
    edition: str | None = None,
    agency: str | None = None,
    transfer_type: str | None = None,
    min_amount_m: float = 0,
    limit: int = 25,
) -> dict:
    """Expense lines tagged as transfers between Commonwealth entities, with
    who pays, who receives, how the tag was made (matched to the receiver's
    resource statement / rule / propagated from another edition), its
    confidence, whether it's excluded from totals, and the evidence in
    words. Also the purchase_of_services receipts taken off selling
    agencies. Use it to check or explain a transfer treatment.
    transfer_type: special_account_transfer | payment_to_corporate_entity |
    purchase_of_services. agency matches payer or receiver (substring).
    Amounts are the budget year of the edition (default: latest)."""
    edition = edition or _latest_edition()
    _check_edition(edition)
    fy = _q("SELECT budget_year FROM editions WHERE edition = ?", [edition])[0]["budget_year"]
    out = {"edition": edition, "fiscal_year": fy, "how_to_read": _TRANSFER_TREATMENT}
    if transfer_type != "purchase_of_services":
        where, args = ["l.edition = ?", "l.fiscal_year = ?", "l.is_primary = 1"], [edition, fy]
        if transfer_type:
            where.append("t.transfer_type = ?")
            args.append(transfer_type)
        if agency:
            where.append("(t.payer_agency LIKE ? OR t.receiver_agency LIKE ?)")
            args += [f"%{agency}%", f"%{agency}%"]
        rows = _q(f"""SELECT t.*, pe.program_name, max(l.amount_m) AS amount_m
                      FROM expense_transfers t JOIN program_expense_lines l
                        ON t.edition = l.edition AND t.source_file = l.source_file AND t.sheet_name = l.sheet_name
                       AND t.outcome_number = l.outcome_number AND t.program_number = l.program_number
                       AND t.line_no = l.line_no
                      LEFT JOIN (SELECT DISTINCT source_file, outcome_number, program_number, program_name
                                 FROM program_expenses) pe
                        ON pe.source_file = t.source_file AND pe.outcome_number = t.outcome_number
                       AND pe.program_number = t.program_number
                      WHERE {' AND '.join(where)}
                      GROUP BY t.source_file, t.sheet_name, t.outcome_number, t.program_number, t.line_no
                      HAVING abs(max(l.amount_m)) >= ? ORDER BY abs(max(l.amount_m)) DESC LIMIT ?""",
                  args + [min_amount_m, max(1, min(limit, 100))])
        out["transfer_lines"] = [{
            "payer": r["payer_agency"], "program": r["program_name"], "line": r["line_label"],
            "type": r["transfer_type"], "receiver": r["receiver_agency"], "amount_m": _m(r["amount_m"]),
            "excluded_from_totals": bool(r["excluded"]), "method": r["method"], "confidence": r["confidence"],
            "evidence": r["evidence"], "source_file": r["source_file"]} for r in rows]
    if transfer_type in (None, "purchase_of_services"):
        where, args = ["edition = ?", "fiscal_year = ?"], [edition, fy]
        if agency:
            where.append("agency LIKE ?")
            args.append(f"%{agency}%")
        out["purchase_of_services"] = [{
            "seller": r["agency"], "amount_m": _m(r["amount_m"]), "evidence": r["evidence"],
            "source_file": r["source_file"]} for r in _q(
            f"SELECT * FROM service_receipts WHERE {' AND '.join(where)} ORDER BY amount_m DESC LIMIT ?",
            args + [max(1, min(limit, 100))])]
    return _check_size(out)


# --------------------------------------------------------------------------
# Measures
# --------------------------------------------------------------------------

_KINDS = ("extension", "additional_funding", "saving", "deferral", "reversal", "new_or_other")


@mcp.tool(annotations=RO)
def list_measures(
    edition: str | None = None,
    portfolio: str | None = None,
    agency: str | None = None,
    program: str | None = None,
    kind: str = "any",
    measure_kind: str | None = None,
    min_size_m: float = 0,
    sort: str = "size",
    limit: int = 20,
    offset: int = 0,
    since_edition: str | None = None,
) -> dict:
    """Filter and rank measures using their agency-level figures ($m, PBS
    Table 1.2), or Budget Paper headline totals for measures without those.

    kind (by money): 'any'; 'spend' (net payments up); 'saving' (net
    payments down); 'mixed' (some agencies' payments go up and others' go
    down -- funding something partly by saving elsewhere); 'receipt'
    (changes revenue).
    measure_kind (by wording): extension | additional_funding | saving |
    deferral | reversal | new_or_other.
    program: a program_id or name -- measures that touched it.
    sort: 'size' (largest gross effect), 'spend', 'saving', 'net',
    'receipts', 'newest'. min_size_m applies to the side kind selects.
    since_edition: measures from that round on (e.g. '2022-23 October
    Budget'); edition: one round only."""
    kinds = {
        "any": "1", "spend": "payments_net_m > 0", "saving": "payments_net_m < 0",
        "mixed": "payments_spend_m > 0 AND payments_saving_m < 0", "receipt": "receipts_net_m != 0",
    }
    size = ("max(abs(coalesce(payments_spend_m,0)) + abs(coalesce(payments_saving_m,0)) "
            "+ abs(coalesce(receipts_net_m,0)), abs(coalesce(bp2_payments_m,0)) + abs(coalesce(bp2_receipts_m,0)))")
    sorts = {
        "size": size, "spend": "coalesce(payments_spend_m, 0)", "saving": "-coalesce(payments_saving_m, 0)",
        "net": "abs(coalesce(payments_net_m, bp2_payments_m, 0))",
        "receipts": "abs(coalesce(receipts_net_m, bp2_receipts_m, 0))", "newest": "edition_seq",
    }
    if kind not in kinds:
        raise ToolError(f"kind must be one of {', '.join(kinds)}")
    if measure_kind and measure_kind not in _KINDS:
        raise ToolError(f"measure_kind must be one of {', '.join(_KINDS)}")
    if sort not in sorts:
        raise ToolError(f"sort must be one of {', '.join(sorts)}")
    _check_edition(edition)
    where, args = [kinds[kind]], []
    if kind not in ("any", "receipt"):
        where.append("has_pbs_figures = 1")
    if measure_kind:
        where.append("measure_kind = ?")
        args.append(measure_kind)
    if edition:
        where.append("edition = ?")
        args.append(edition)
    if since_edition:
        _check_edition(since_edition)
        where.append("edition_seq >= (SELECT seq FROM editions WHERE edition = ?)")
        args.append(since_edition)
    if portfolio:
        where.append("(' | ' || portfolios || ' | ') LIKE ?")
        args.append(f"% | {portfolio} | %")
    if agency:
        where.append("EXISTS (SELECT 1 FROM measure_impacts i WHERE i.measure_id = s.measure_id "
                     "AND i.edition = s.edition AND i.agency LIKE ?)")
        args.append(f"%{agency}%")
    if program:
        where.append("EXISTS (SELECT 1 FROM measure_programs m WHERE m.measure_id = s.measure_id "
                     "AND m.edition = s.edition AND m.program_id = ?)")
        args.append(_program(program)["program_id"])
    if min_size_m:
        where.append({
            "spend": "payments_spend_m >= ?", "saving": "-payments_saving_m >= ?",
            "mixed": "min(payments_spend_m, -payments_saving_m) >= ?", "receipt": "abs(receipts_net_m) >= ?",
        }.get(kind, f"{size} >= ?"))
        args.append(min_size_m)
    limit = max(1, min(limit, 50))
    share, sargs, order = "", [], sorts[sort]
    if portfolio:
        # The portfolio's own share, and rank by it: a cross-portfolio measure (NDIS savings) shouldn't top
        # a portfolio's list on other portfolios' money.
        share = (", (SELECT sum(i.amount_m) FROM measure_impacts i WHERE i.measure_id = s.measure_id AND "
                 "i.edition = s.edition AND i.direction = 'payment' AND i.portfolio = ?) AS portfolio_payments_m")
        sargs = [portfolio]
        if sort in ("size", "net"):
            order = f"coalesce(abs(portfolio_payments_m), -1) DESC, {order}"
        elif sort in ("spend", "saving"):
            order = f"{'' if sort == 'spend' else '-'}coalesce(portfolio_payments_m, 0) DESC, {order}"
    rows = _q(f"SELECT s.*{share} FROM measure_summary s WHERE {' AND '.join(where)} "
              f"ORDER BY {order} DESC, edition_seq DESC LIMIT ? OFFSET ?", sargs + args + [limit + 1, offset])
    more = len(rows) > limit
    rows = rows[:limit]
    if not rows and offset == 0:
        raise ToolError("No measures match. Loosen the filters (min_size_m, kind, agency spelling).")
    return _check_size({
        "measures": [_measure_brief(r) for r in rows],
        "next_offset": offset + limit if more else None,
        "note": "payments_* are agency-level PBS figures summed over the measure's years (all portfolios; "
                "portfolio_payments_m is the filtered portfolio's own share, and ranks the list); "
                "bp2_headline_m is the Budget Paper's own table. kind is keyword-based. get_measure has the breakdown and sources.",
    })


@mcp.tool(annotations=RO)
def search_measures(query: str, mode: str = "topic", edition: str | None = None, limit: int = 10) -> list:
    """Search budget measures. mode='topic' is semantic (finds 'Early Childhood
    Education and Care' for 'child care'); mode='text' is exact substring over
    the Budget Paper write-ups. Returns measure_id for get_measure, with each
    measure's $m totals."""
    if mode not in ("topic", "text"):
        raise ToolError("mode must be 'topic' or 'text'")
    _check_edition(edition)
    limit = max(1, min(limit, 50))
    view = views.measure_topic_search if mode == "topic" else views.measure_text_search
    resp = view(_rf.get("/", {"q": query, "n": 100 if edition else limit}))
    if resp.status_code >= 400:
        raise ToolError(str(resp.data.get("detail", resp.data)))
    hits = [r for r in resp.data if not edition or r["edition"] == edition][:limit]
    summary = {(r["measure_id"], r["edition"]): r for r in _q(
        f"SELECT * FROM measure_summary WHERE measure_id IN ({','.join('?' * len(hits))})",
        [h["measure_id"] for h in hits])} if hits else {}
    out = []
    for h in hits:
        s = summary.get((h["measure_id"], h["edition"]))
        r = _measure_brief(s) if s else {k: h[k] for k in ("measure_id", "measure_name", "edition")}
        if isinstance(h.get("score"), float):
            r["score"] = round(h["score"], 3)
        if h.get("snippet"):
            r["snippet"] = h["snippet"][:240]
        out.append(r)
    return _check_size(out)


def _summary_row(measure_id, edition):
    rows = _q("SELECT * FROM measure_summary WHERE measure_id = ?" + (" AND edition = ?" if edition else ""),
              [measure_id] + ([edition] if edition else []))
    if not rows:
        raise ToolError(f"No measure with measure_id {measure_id!r}"
                        + (f" in {edition!r}" if edition else "") + ". Use list_measures or search_measures.")
    if len(rows) > 1:
        raise ToolError(f"measure_id {measure_id!r} appears in several editions "
                        f"({', '.join(r['edition'] for r in rows)}); pass edition.")
    return rows[0]


@mcp.tool(annotations=RO)
def get_measure(measure_id: str, edition: str | None = None, include_programs: bool = True) -> dict:
    """One measure in full: the Budget Paper write-up (text, bullet points,
    headline table in $m, page), each agency's payments/receipts by fiscal
    year ($m, PBS Table 1.2), the programs it touched (with program_id),
    the measures it builds on / that build on it, and the source documents
    for every figure."""
    s = _summary_row(measure_id, edition)
    out = _measure_brief(s)
    pages = {}

    text = _q("SELECT * FROM measure_text WHERE measure_id = ? AND edition = ?", [measure_id, s["edition"]])
    if text:
        t = text[0]
        pages[t["source_file"]] = t["source_page"]
        out["text"] = t["full_measure_text"].replace("|||", "\n")
        out["components"] = [("  - " if c["level"] == 2 else "• ") + c["text"] for c in _q(
            "SELECT level, text FROM measure_text_component WHERE measure_text_id = ? ORDER BY ordinal", [t["id"]])]
        fin = defaultdict(dict)
        for f in _q("SELECT impact_type, is_related, department_name, year_index, value_raw, "
                    "value_numeric_million FROM measure_text_headline_financial WHERE measure_text_id = ? "
                    "ORDER BY impact_type, is_related, department_name, year_index", [t["id"]]):
            key = f"{f['impact_type']}{' (related)' if f['is_related'] else ''}: {f['department_name']}"
            fin[key][f"year_{f['year_index']}"] = (_m(f["value_numeric_million"])
                                                   if f["value_numeric_million"] is not None else f["value_raw"])
        out["bp2_headline_table_m"] = dict(fin)
        out["bp2_headline_table_note"] = (f"year_0 is the year before the budget year ({s['edition']}); "
                                          "'nfp' = not for publication, '..' = under $50,000")
    else:
        out["text"] = None

    rel = _q("""SELECT r.relation, r.related_measure_id AS measure_id, r.related_edition AS edition,
                       r.related_measure_name AS measure_name, s.measure_kind AS kind
                FROM measure_relations r LEFT JOIN measure_summary s
                  ON s.measure_id = r.related_measure_id AND s.edition = r.related_edition
                WHERE r.measure_id = ? AND r.edition = ? ORDER BY s.edition_seq""", [measure_id, s["edition"]])
    if rel:
        out["related_measures"] = rel

    impacts = _q("SELECT agency, direction, fiscal_year, amount_m, source_file FROM measure_impacts "
                 "WHERE measure_id = ? AND edition = ? ORDER BY agency, direction, fiscal_year",
                 [measure_id, s["edition"]])
    by_agency = defaultdict(dict)
    for i in impacts:
        key = f"{i['agency']} ({i['direction']})"
        by_agency[key][i["fiscal_year"]] = _m(by_agency[key].get(i["fiscal_year"], 0) + i["amount_m"])
    if by_agency:
        out["impacts_m"] = dict(by_agency)

    progs = []
    if include_programs:
        progs = _q("SELECT DISTINCT agency, direction, program_number, program_name, program_id, is_departmental, "
                   "source_file FROM measure_programs WHERE measure_id = ? AND edition = ? "
                   "ORDER BY agency, program_number", [measure_id, s["edition"]])
        lines = list(dict.fromkeys(
            f"{p['agency']}: {p['program_name'] or 'program ' + p['program_number']}"
            f"{' [' + p['program_id'] + ']' if p['program_id'] else ''}"
            f"{' (departmental)' if p['is_departmental'] else ''} ({p['direction']})" for p in progs))
        if lines:
            out["programs_touched"] = lines[:60]
            if len(lines) > 60:
                out["programs_touched_note"] = f"showing 60 of {len(lines)}"

    out["sources"] = _sources([i["source_file"] for i in impacts] + [p["source_file"] for p in progs]
                              + list(pages), pages)
    return _check_size(out)


@mcp.tool(annotations=RO)
def get_measure_lineage(measure_id: str, edition: str | None = None) -> dict:
    """The chain a measure belongs to, oldest first: the measures it builds
    on (cited in its Budget Paper write-up -- "builds on the 2023-24 MYEFO
    measure titled ..."), the measures that build on it, and so on
    transitively. This is how a program's extensions, top-ups and
    continuations show up across budgets. Each step has its kind and $m."""
    s = _summary_row(measure_id, edition)
    if not s["lineage_id"]:
        return {"measure": _measure_brief(s), "lineage": [],
                "note": "No other measure cites this one or is cited by it. Try list_measures with program= "
                        "or search_measures for related measures without explicit citations."}
    rows = _q("SELECT * FROM measure_summary WHERE lineage_id = ? ORDER BY edition_seq", [s["lineage_id"]])
    links = _q(f"""SELECT measure_id, edition, related_measure_id, related_edition FROM measure_relations
                   WHERE relation = 'builds_on' AND measure_id IN ({','.join('?' * len(rows))})""",
               [r["measure_id"] for r in rows])
    cites = defaultdict(list)
    for li in links:
        cites[(li["measure_id"], li["edition"])].append(f"{li['related_measure_id']} ({li['related_edition']})")
    steps = []
    for r in rows:
        b = _measure_brief(r)
        if cites.get((r["measure_id"], r["edition"])):
            b["builds_on"] = cites[(r["measure_id"], r["edition"])]
        steps.append(b)
    return _check_size({"lineage_id": s["lineage_id"], "steps": steps,
                        "note": "oldest first; payments_* exist from 2017-18 (agency data), bp2_headline_m for "
                                "every step with a Budget Paper write-up"})


# --------------------------------------------------------------------------
# Read-only SQL
# --------------------------------------------------------------------------

def _authorizer(action, arg1, arg2, db_name, trigger):
    if action == sqlite3.SQLITE_READ:
        # arg1 is the table; sqlite_master/temp lookups are internal to planning.
        return sqlite3.SQLITE_OK if (arg1 in SQL_TABLES or arg1.startswith("sqlite_")) else sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@mcp.tool(annotations=RO)
def describe_schema() -> str:
    """The queryable tables: what each is for, then its columns with role
    (show = display to people, raw = as the source printed it, key, internal)
    and meaning. Call before run_sql."""
    guide = defaultdict(list)
    for r in _q("SELECT * FROM schema_guide"):
        guide[r["table_name"]].append(r)
    with _ro_conn() as c:
        ddl = dict(c.execute(
            f"SELECT name, sql FROM sqlite_master WHERE type='table' AND name IN ({','.join('?' * len(SQL_TABLES))})",
            sorted(SQL_TABLES)).fetchall())
    order = ["programs", "program_expense_series", "program_estimates", "program_expense_lines", "expense_transfers",
             "service_receipts", "measure_summary", "measure_relations",
             "editions", "source_documents", "measure_impacts", "measure_programs", "measure_text",
             "measure_text_headline_financial", "program_links", "program_units", "deflators", "program_expenses"]
    parts = []
    for t in order + sorted(set(ddl) - set(order)):
        if t not in ddl:
            continue
        g = guide.get(t, [])
        desc = next((r["description"] for r in g if r["role"] == "table"), "")
        cols = "\n".join(f"  {r['column_name']} [{r['role']}]: {r['description']}" for r in g if r["column_name"])
        parts.append(f"## {t}\n{desc}\n{cols}\n{ddl[t]}".rstrip())
    return "\n\n".join(parts) + (
        "\n\n-- Conventions: amount_m is $m; amount_thousands is $'000 as published (raw). edition is like "
        "'2026-27 Budget' / '2025-26 MYEFO' -- ORDER BY editions.seq (or edition_seq), not the string. "
        "fiscal_year is like '2025-26'. Join source_file to source_documents for citations.")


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
