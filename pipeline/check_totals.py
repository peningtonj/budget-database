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
  documents_differ    the PBS's own tables disagree: our programs equal the
                      printed outcome totals but those don't add up to the
                      entity's reported total (EXPLAINED records known
                      reasons), or a printed outcome total leaves out an
                      expense line its programs include
  source_error        a printed total that can't be right and has no patch yet
  corrected           a printed total a patch corrects (patches/*.py,
                      OUTCOME_TOTAL_CORRECTIONS) and our programs match -- e.g.
                      DHDA's 2026-27 PBS prints 2027-28 Outcome 3 as $464bn
  source_incomplete   the published workbook doesn't hold all the entity's
                      programs (SOURCE_INCOMPLETE)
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


# Workbooks that don't contain all of the entity's programs (the published
# file itself is incomplete). Their checks are reported as source_incomplete.
SOURCE_INCOMPLETE = {
    "TSY PAES 2018-19.xlsx": (
        "the workbook holds programs 1.1-1.4 only; programs 1.5-1.10 (GST and other payments to the "
        "States, ~$105bn) and most of the outcome summary are missing from the published file"),
}


# Outcomes whose printed total disagrees with the table's own lines, checked
# by hand: {(source_file, outcome_number): note}. Reported as documents_differ.
KNOWN_OUTCOME_DIFFERENCES = {
    ("2017-18 PBS tables - ATO.xlsx", 1): (
        "the summary's Departmental total omits the 'Expenses not requiring appropriation' line it lists "
        "($202m in 2017-18) and its Administered total omits program 1.18 ($7m); ours is the programs' sum"),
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
                                        -- source_incomplete |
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

    # Sheets each outcome's programs came from: a printed total is read from
    # these first (AWE's 2020-21 PAES mislabels a subtotal on its Outcome 1
    # sheet "Total expenses for Outcome 3"), then from sheets with no programs.
    outcome_sheets, sheet_outcomes = defaultdict(set), defaultdict(set)
    for src, o, sheet in con.execute("SELECT DISTINCT source_file, outcome_number, sheet_name FROM program_expenses"):
        outcome_sheets[(src, o)].add(sheet)
        sheet_outcomes[(src, sheet)].add(o)

    # Each outcome's expense lines by label, to recognise a printed total
    # that leaves one out (Health's 2017-18 PBS: the Medical Research Future
    # Fund is in program 1.1's total but not the outcome's).
    line_sums = defaultdict(lambda: defaultdict(int))
    for src, o, fy, label, amt in con.execute(
            "SELECT source_file, outcome_number, fiscal_year, line_label, sum(amount_thousands) "
            "FROM program_expense_lines WHERE is_primary = 1 "
            "AND coalesce(section_label, '') != 'Outcome totals by appropriation type' GROUP BY 1, 2, 3, 4"):
        line_sums[(src, o, fy)][label] += amt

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
        found = defaultdict(dict)       # (outcome, from one of its own sheets) -> {fy: $'000}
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
                # 0 = one of this outcome's own sheets, 1 = a sheet with no
                # programs (a summary-only continuation, DVA), 2 = another
                # outcome's sheet -- never used: the Federal Court's 2023-24
                # Table 2.4.1 ends in "Total expenses for Outcome 1".
                tier = (0 if name in outcome_sheets.get((src, o), ()) else
                        1 if not sheet_outcomes.get((src, name)) else 2)
                if tier == 2:
                    continue
                for j, (fy, _et) in cmap.items():
                    if j < len(r) and isinstance(r[j], (int, float)) and fy not in found[(o, tier)]:
                        found[(o, tier)][fy] = r[j]
        printed = defaultdict(dict)     # outcome -> {fy: $'000}
        for (o, tier), vals in sorted(found.items(), key=lambda kv: kv[0][1]):
            for fy, v in vals.items():
                printed[o].setdefault(fy, v)
        outcome_status = {}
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
                corrected_note = None
                status = ("corrected" if corrected and abs(ours - v) <= 2 * 50 else
                          "match" if abs(ours - v) <= 2 * 50 else
                          "source_error" if v > 3 * max(1, abs(ours)) or (v == 0 and abs(ours) > 1000) else
                          "parse_short" if ours < v else "parse_over")
                if status == "parse_over":
                    left_out = next((lab for lab, amt in line_sums[(src, o, fy)].items()
                                     if amt and abs(ours - v - amt) <= 2 * 50), None)
                    if left_out:
                        status = "documents_differ"
                        corrected_note = (f"the printed outcome total leaves out '{left_out}', which the program "
                                          f"totals include")
                if status in ("parse_short", "parse_over") and (src, o) in KNOWN_OUTCOME_DIFFERENCES:
                    status, corrected_note = "documents_differ", KNOWN_OUTCOME_DIFFERENCES[(src, o)]
                if src in SOURCE_INCOMPLETE and status in ("parse_short", "parse_over"):
                    status = "source_incomplete"
                note = (corrected_note if status == "documents_differ" else
                        SOURCE_INCOMPLETE[src] if status == "source_incomplete" else
                        f"printed {corrections[(o, fy)][0]:,} corrected to {corrections[(o, fy)][1]:,} by patch "
                        f"{patch_name(rel)}" if corrected else
                        "printed total is zero though the programs aren't (a blank in the source)"
                        if status == "source_error" and v == 0 else
                        "printed total implausible against the programs and the other years -- add a patch"
                        if status == "source_error" else None)
                checks.append((edition, src, ag, "outcome", o, fy, ours / 1000, v / 1000, None, status, note))
                outcome_status[(o, fy)] = status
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
            ours_outcomes = sorted({o for (s_, o, y) in ours_out if s_ == src and y == fy})
            st = {o: outcome_status.get((o, fy)) for o in ours_outcomes}
            failed = [o for o, x in st.items() if x in ("parse_short", "parse_over", "source_incomplete")]
            unchecked = [o for o, x in st.items() if x is None]
            if abs(ours - rep) <= tol:
                status = "match"
            elif src in SOURCE_INCOMPLETE:
                status, note = "source_incomplete", SOURCE_INCOMPLETE[src]
            elif failed:
                status = "parse_short" if ours < rep else "parse_over"
                note = f"outcome(s) {', '.join(map(str, failed))} differ from their printed totals"
            elif unchecked:
                status = "no_outcome_totals"
                note = EXPLAINED.get(ag) or (f"outcome(s) {', '.join(map(str, unchecked))} print no total to check "
                                             f"against" + ("; the others match" if len(unchecked) < len(st) else ""))
            else:
                status, note = "documents_differ", EXPLAINED.get(ag)
            checks.append((edition, src, ag, "entity", None, fy, ours / 1000, pr and pr / 1000, rep / 1000, status, note))

    con.executemany("INSERT INTO entity_reported_totals VALUES (?,?,?,?,?,?,?)", rep_rows)
    con.executemany("INSERT INTO total_checks VALUES (?,?,?,?,?,?,?,?,?,?,?)", checks)
    con.commit()

    print("edition                  outcome checks (match/all)   entity checks, budget year (match / parse short or "
          "over / documents_differ / other)")
    for ed, in con.execute("SELECT DISTINCT edition FROM total_checks ORDER BY edition"):
        by = budget_year(ed)
        o = con.execute("SELECT sum(status IN ('match','corrected')), count(*) FROM total_checks "
                        "WHERE edition=? AND level='outcome'", (ed,)).fetchone()
        e = con.execute("""SELECT sum(status='match'), sum(status IN ('parse_short','parse_over')),
                                  sum(status='documents_differ'),
                                  sum(status NOT IN ('match','parse_short','parse_over','documents_differ')), count(*)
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
