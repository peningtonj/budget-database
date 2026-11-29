"""
Remove measure_impacts rows that restate another agency's own Table 1.2
figures, so a measure's $ profile counts each agency's money once.

measure_impacts is the union of every workbook's own Table 1.2, and two
publishing conventions put the same money in more than one workbook:

  1. Cross-portfolio lines. A portfolio's Table 1.2 includes a line for an
     agency in ANOTHER portfolio that delivers part of the measure -- most
     often "Department of the Treasury", which makes the payments to the
     states for Health's hospital and health measures. Treasury's own PBS
     reports the same money again. (2026-27 Budget's "National Health
     Reform Agreement - hospital funding ..." measure: $18.06bn under
     both HD&A/"Department of the Treasury" and Treasury/"Treasury".)
  2. Portfolio-wide tables. A department's Table 1.2 lists every agency in
     its portfolio, and each of those agencies' own workbooks lists itself
     again (e.g. NDIA in 2026-27: $20bn in both DHDA's file and NDIA's).

Rule 1 -- an agency's own workbook is authoritative for that agency. A row
naming agency X is dropped when it comes from some other workbook AND X's
own workbook reports that same (measure, edition, direction) for X. An
agency's "own workbook" comes from agency_aliases (its Table 1.1 formal
name and its filename-derived short name, per edition), so this must run
after build_agency_aliases.py.

Rule 2 -- for rows whose agency name doesn't resolve through
agency_aliases: when the exact same agency name reports an identical $
profile (every fiscal year) for the same (measure, edition, direction) in
two workbooks, keep the copy from the workbook naming the fewest agencies
for that measure (an agency's own file usually names only itself) and
drop the rest.

measure_programs is left alone: it holds no $ amounts, and its
cross-portfolio rows are what keeps e.g. a Health measure paid through
Treasury listed under Health.

Run after build_measures_db.py and build_agency_aliases.py. Idempotent.
A scoped build_measures_db.py --edition/--file run reinserts that
edition's/file's duplicates, so rerun this afterwards.
"""
import os
import re
import sqlite3
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "programs.db")


def _norm(name):
    s = name.strip().replace("’", "'")
    s = re.sub(r"^\(?\d+[.)]\s*", "", s)   # "1. TSY", "(01) Attorney..."
    return re.sub(r"\s+", " ", s).lower()


def _rel(path):
    # measure_impacts.source_file is repo-root-relative ("data/pbs/...");
    # agency_aliases.source_file is the same. Normalise defensively.
    return os.path.normpath(path)


def _home_files(con):
    """(edition, normalized agency name) -> {that agency's own source_file}.

    A name resolves through any edition's alias rows, not just its own:
    DHDA's 2026-27 Table 1.2 calls NDIA "National Disability Insurance
    Agency", but NDIA's own 2026-27 Table 1.1 title just says "NDIA" --
    earlier editions' rows pair the two."""
    aliases = con.execute(
        "SELECT edition, formal_name, short_name, source_file FROM agency_aliases").fetchall()
    shorts_for = defaultdict(set)      # normalized name -> {normalized short names}
    files_for = defaultdict(set)       # (edition, normalized short name) -> {source_file}
    for ed, formal, short, src in aliases:
        shorts_for[_norm(formal)].add(_norm(short))
        shorts_for[_norm(short)].add(_norm(short))
        files_for[(ed, _norm(short))].add(_rel(src))
    home = defaultdict(set)
    editions = {ed for ed, *_ in aliases}
    for name, shorts in shorts_for.items():
        for ed in editions:
            for short in shorts:
                home[(ed, name)] |= files_for.get((ed, short), set())
    return {k: v for k, v in home.items() if v}


def find_duplicates(con):
    home = _home_files(con)

    rows = con.execute(
        "SELECT id, measure_id, edition, agency, direction, source_file, fiscal_year, amount_thousands "
        "FROM measure_impacts").fetchall()

    # Rule 1
    reported = defaultdict(set)   # (measure, edition, direction, home file) -> {source files}
    row_home = {}
    for rid, mid, ed, ag, dr, src, fy, amt in rows:
        homes = home.get((ed, _norm(ag)))
        if homes:
            row_home[rid] = homes
            for h in homes:
                reported[(mid, ed, dr, h)].add(_rel(src))
    drop = set()
    for rid, mid, ed, ag, dr, src, fy, amt in rows:
        homes = row_home.get(rid)
        if not homes or _rel(src) in homes:
            continue
        if any(h in reported[(mid, ed, dr, h)] for h in homes):
            drop.add(rid)

    # Rule 2
    profiles = defaultdict(lambda: defaultdict(dict))  # (mid, ed, dr, name) -> src -> {fy: amt}
    ids = defaultdict(list)                             # (mid, ed, dr, name, src) -> [ids]
    agencies_in_file = defaultdict(set)                 # (mid, ed, src) -> {names}
    for rid, mid, ed, ag, dr, src, fy, amt in rows:
        agencies_in_file[(mid, ed, src)].add(_norm(ag))
        if rid in drop or rid in row_home:
            continue
        key = (mid, ed, dr, _norm(ag))
        profiles[key][src][fy] = profiles[key][src].get(fy, 0) + amt
        ids[key + (src,)].append(rid)
    for key, by_src in profiles.items():
        if len(by_src) < 2:
            continue
        groups = defaultdict(list)
        for src, prof in by_src.items():
            if any(prof.values()):
                groups[tuple(sorted(prof.items()))].append(src)
        for srcs in groups.values():
            if len(srcs) < 2:
                continue
            mid, ed = key[0], key[1]
            keep = min(srcs, key=lambda s: (len(agencies_in_file[(mid, ed, s)]), s))
            for s in srcs:
                if s != keep:
                    drop.update(ids[key + (s,)])
    return sorted(drop)


def main():
    con = sqlite3.connect(DB_PATH)
    if not con.execute("SELECT count(*) FROM sqlite_master WHERE name='agency_aliases'").fetchone()[0]:
        raise SystemExit("agency_aliases missing -- run build_agency_aliases.py first")
    drop = find_duplicates(con)
    removed_abs = 0
    for i in range(0, len(drop), 500):
        chunk = drop[i:i + 500]
        q = ",".join("?" * len(chunk))
        removed_abs += con.execute(
            f"SELECT coalesce(sum(abs(amount_thousands)), 0) FROM measure_impacts WHERE id IN ({q})", chunk
        ).fetchone()[0]
        con.execute(f"DELETE FROM measure_impacts WHERE id IN ({q})", chunk)
    con.commit()
    print(f"Duplicate measure_impacts rows removed: {len(drop):,} (${removed_abs / 1e6:,.1f}bn gross)")
    con.close()


if __name__ == "__main__":
    main()
