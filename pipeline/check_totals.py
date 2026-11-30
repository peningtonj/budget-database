"""
Hard check of program figures against each PBS/PAES's own published totals.

Two levels, both on the same (accounting standards) basis as program_expenses:

  outcome   the sum of an outcome's programs vs the table's printed "Total
            expenses for Outcome N", every year it prints.
  entity    the sum of an entity's programs vs its reported total expenses:
            departmental (income statement) + administered (schedule of
            income and expenses administered on behalf of Government).

Portfolios have no published expense total (Table 1 "Portfolio Resources"
is resourcing), and whole of government is on a different basis (Budget
Paper No. 1, GFS), so neither is checked here.

Each check gets a status, so a build separates our parsing gaps from
differences inside the published documents:

  match               within rounding
  parse_short /       our programs fall short of / exceed the document's own
  parse_over          figure -- something to fix in the parser
  documents_differ    our programs equal the printed outcome totals, but those
                      don't add up to the entity's reported total -- the PBS's
                      own tables disagree (EXPLAINED records known reasons)
  source_error        a printed total that can't be right and has no patch yet
  corrected           a printed total a patch corrects (patches/*.py,
                      OUTCOME_TOTAL_CORRECTIONS) and our programs match -- e.g.
                      DHDA's 2026-27 PBS prints 2027-28 Outcome 3 as $464bn
  no_outcome_totals   the entity prints no outcome totals to compare against
  no_reported_total   no income statement / administered schedule found

Writes entity_reported_totals and total_checks; prints a summary per edition
and the issues for the latest. Run after derive_db.py.
"""
import os
import re
import sqlite3
import warnings
from collections import defaultdict

from build_db import DB_PATH, budget_year, iter_files
from parse_pbs import OUTCOME_TOTAL_RE, find_column_map, load_sheets, norm
from patches import outcome_total_corrections, patch_name
from series import LATEST_BUDGET_EDITION

warnings.simplefilter("ignore")

# Known reasons a document's printed figures differ from its reported total.
EXPLAINED = {
    "Department of Defence": (
        "Defence's program cost summaries net write-down reversals off departmental expenses (the income "
        "statement shows them as a gain) and its administered programs are net of administered revenue "
        "(military superannuation contributions); the reported total is gross"),
}


def _clean(s):
    return " ".join(str(s).replace("_x000D_", " ").split())


def _entity_totals(sheets, edition):
    """{fiscal_year: (departmental, administered)} $'000 from the financial statements."""
    by = budget_year(edition)
    y0 = int(by[:4])
    default_years = [f"{y0 + i}-{str(y0 + i + 1)[2:]}" for i in range(-1, 4)]
    found = {"dept": None, "adm": None}
    for name, rows in sheets.items():
        title = _clean(" ".join(str(c) for r in rows[:4] for c in r if isinstance(c, str)))
        if not re.search(r"income statement|income and expenses", title, re.I):
            continue
        is_adm = bool(re.search(r"administered", title, re.I))
        _, cmap = find_column_map(rows, allow_fallback=False)
        for r in rows:
            label = _clean(next((c for c in r if isinstance(c, str)), ""))
            key = ("adm" if re.match(r"total expenses administered on behalf", label, re.I) or
                   (is_adm and re.fullmatch(r"total expenses", label, re.I)) else
                   "dept" if not is_adm and re.fullmatch(r"total expenses", label, re.I) else None)
            if not key or found[key] is not None:
                continue
            if cmap:
                vals = {fy: r[j] for j, (fy, _et) in cmap.items() if j < len(r) and isinstance(r[j], (int, float))}
            else:
                nums = [v for v in r if isinstance(v, (int, float))]
                vals = dict(zip(default_years, nums))
            if vals:
                found[key] = vals
    years = set(found["dept"] or {}) | set(found["adm"] or {})
    return {fy: ((found["dept"] or {}).get(fy), (found["adm"] or {}).get(fy)) for fy in years}


def main():
    con = sqlite3.connect(DB_PATH)
    con.executescript("""
    DROP TABLE IF EXISTS entity_reported_totals;
    CREATE TABLE entity_reported_totals (
        edition         TEXT NOT NULL,
        source_file     TEXT NOT NULL,
        agency          TEXT,
        fiscal_year     TEXT NOT NULL,
        departmental_m  REAL,           -- income statement "Total expenses"
        administered_m  REAL,           -- administered schedule total expenses
        total_m         REAL            -- the entity's reported total expenses (accounting standards basis)
    );
    DROP TABLE IF EXISTS total_checks;
    CREATE TABLE total_checks (
        edition         TEXT NOT NULL,
        source_file     TEXT NOT NULL,
        agency          TEXT,
        level           TEXT NOT NULL,  -- outcome | entity
        outcome_number  INTEGER,
        fiscal_year     TEXT NOT NULL,
        ours_m          REAL,           -- sum of our program figures
        printed_m       REAL,           -- printed outcome total(s)
        reported_m      REAL,           -- entity's reported total expenses (entity level)
        status          TEXT NOT NULL,  -- match | corrected | parse_short | parse_over | documents_differ | source_error |
                                        -- no_outcome_totals | no_reported_total
        note            TEXT
    );
    """)
    agency = {r[0]: r[1] for r in con.execute("SELECT source_file, agency FROM source_documents")}
    ours_out = defaultdict(int)
    ours_ent = defaultdict(int)
    for src, ed, o, fy, amt in con.execute(
            "SELECT source_file, edition, outcome_number, fiscal_year, sum(amount_thousands) FROM program_expenses "
            "GROUP BY 1, 2, 3, 4"):
        ours_out[(src, o, fy)] = amt
        ours_ent[(src, fy)] += amt

    rep_rows, checks = [], []
    for edition, _port, path, rel in iter_files():
        src = os.path.basename(path)
        if src not in agency:
            continue
        try:
            sheets = load_sheets(path)
        except Exception:  # noqa: BLE001 -- reported by build_db
            continue
        ag = agency[src]
        printed = defaultdict(dict)     # outcome -> {fy: $'000}
        for name, rows in sheets.items():
            _, cmap = find_column_map(rows)
            if not cmap:
                continue
            for r in rows:
                label = norm(next((c for c in r if isinstance(c, str)), ""))
                m = OUTCOME_TOTAL_RE.match(label)
                if not m:
                    continue
                o = int(m.group(1))
                for j, (fy, _et) in cmap.items():
                    if j < len(r) and isinstance(r[j], (int, float)) and fy not in printed[o]:
                        printed[o][fy] = r[j]
        corrections = outcome_total_corrections(rel)
        for (o, fy), (was, now) in corrections.items():
            if printed.get(o, {}).get(fy) == was:
                printed[o][fy] = now
        for o, vals in printed.items():
            for fy, v in vals.items():
                ours = ours_out.get((src, o, fy))
                if ours is None:
                    continue
                corrected = (o, fy) in corrections and printed[o][fy] == corrections[(o, fy)][1]
                status = ("corrected" if corrected and abs(ours - v) <= 2 * 50 else
                          "match" if abs(ours - v) <= 2 * 50 else
                          "source_error" if v > 3 * max(1, abs(ours)) else
                          "parse_short" if ours < v else "parse_over")
                note = (f"printed {corrections[(o, fy)][0]:,} corrected to {corrections[(o, fy)][1]:,} by patch "
                        f"{patch_name(rel)}" if corrected else
                        "printed total implausible against the programs and the other years -- add a patch"
                        if status == "source_error" else None)
                checks.append((edition, src, ag, "outcome", o, fy, ours / 1000, v / 1000, None, status, note))
        reported = _entity_totals(sheets, edition)
        for fy, (dep, adm) in sorted(reported.items()):
            total = (dep or 0) + (adm or 0)
            rep_rows.append((edition, src, ag, fy, dep / 1000 if dep is not None else None,
                             adm / 1000 if adm is not None else None, total / 1000))
        fys = {fy for (s, fy) in ours_ent if s == src}
        for fy in sorted(fys):
            ours = ours_ent[(src, fy)]
            pr = sum(v[fy] for v in printed.values() if fy in v) if printed else None
            if fy not in reported:
                checks.append((edition, src, ag, "entity", None, fy, ours / 1000, pr and pr / 1000, None,
                               "no_reported_total", None))
                continue
            rep = sum(x or 0 for x in reported[fy])
            tol = max(100, 0.0005 * abs(rep))
            note = None
            if abs(ours - rep) <= tol:
                status = "match"
            elif pr is None:
                status, note = "no_outcome_totals", EXPLAINED.get(ag)
            elif abs(pr - rep) <= tol and abs(ours - pr) > tol:
                status = "parse_short"
            elif abs(ours - pr) <= tol:
                status, note = "documents_differ", EXPLAINED.get(ag)
            else:
                status, note = "parse_short", "programs differ from both the printed outcome totals and the reported total"
            checks.append((edition, src, ag, "entity", None, fy, ours / 1000, pr and pr / 1000, rep / 1000, status, note))

    con.executemany("INSERT INTO entity_reported_totals VALUES (?,?,?,?,?,?,?)", rep_rows)
    con.executemany("INSERT INTO total_checks VALUES (?,?,?,?,?,?,?,?,?,?,?)", checks)
    con.commit()

    print("edition                  outcome checks (match/all)   entity checks, budget year (match / parse_short / "
          "documents_differ / other)")
    for ed, in con.execute("SELECT DISTINCT edition FROM total_checks ORDER BY edition"):
        by = budget_year(ed)
        o = con.execute("SELECT sum(status='match'), count(*) FROM total_checks WHERE edition=? AND level='outcome'",
                        (ed,)).fetchone()
        e = con.execute("""SELECT sum(status='match'), sum(status='parse_short'), sum(status='documents_differ'),
                                  sum(status NOT IN ('match','parse_short','documents_differ')), count(*)
                           FROM total_checks WHERE edition=? AND level='entity' AND fiscal_year=?""", (ed, by)).fetchone()
        print(f"{ed:24s} {o[0] or 0:5d} / {o[1]:<5d}                  {e[0] or 0:4d} / {e[1] or 0:3d} / {e[2] or 0:3d} / "
              f"{e[3] or 0:3d}   (of {e[4]})")
    ed = LATEST_BUDGET_EDITION
    print(f"\nIssues, {ed}, budget year:")
    for row in con.execute("""SELECT agency, level, outcome_number, ours_m, printed_m, reported_m, status, note
                              FROM total_checks WHERE edition=? AND fiscal_year=? AND status != 'match'
                              ORDER BY abs(coalesce(reported_m, printed_m) - ours_m) DESC""", (ed, budget_year(ed))):
        ag, lvl, o, ours, pr, rep, st, note = row
        ref = rep if lvl == "entity" else pr
        print(f"  {st:18s} {lvl:7s} {(ag or '')[:44]:44s} {'' if o is None else f'O{o}':4s} ours {ours:>10,.1f}m "
              f"vs {ref if ref is not None else float('nan'):>10,.1f}m {('-- ' + note[:80]) if note else ''}")
    con.close()


if __name__ == "__main__":
    main()
