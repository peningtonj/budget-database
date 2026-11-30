"""
Give every source document a filename that identifies it on its own.

The database records a source document by bare filename (no directory),
so the filename alone has to say which document it is. Most PBS/PAES
workbooks already carry the budget year and document type ("2024-25 PBS
ACMA.xlsx"), but the official zips also ship names like "ACARA.xlsx" or
"ASD Financial Tables.xlsx" -- one of them used by two different years.

A workbook name counts as descriptive when it contains its own edition's
budget year and a document-type token (PBS / PAES / "PB Statement" /
"Portfolio Budget Statements" / "Portfolio Additional Estimates").
Anything missing is added:

    "ACARA.xlsx"                (2017-18 Budget) -> "2017-18 PBS ACARA.xlsx"
    "2021-22 Budget ANSTO.xlsx" (2021-22 Budget) -> "2021-22 PBS Budget ANSTO.xlsx"
    "ASIC PAES 2017-18.xlsx"    (2017-18 MYEFO)  -> unchanged

Only tokens that clean_agency() (build_db.py) already strips are ever
added, so the agency name derived from a renamed file never changes --
checked for every file before anything is renamed. 2022-23 had two
Budgets, so their workbooks also need "March" or "October" ("Oct").

Budget Paper PDFs are named by edition only ("2026-27 Budget.pdf"); a
Budget's is renamed to "<edition> Paper No. 2.pdf" since a Budget has
several papers. MYEFO PDFs are already unique per edition.

Every rename is recorded in pipeline/source_file_renames.csv (directory,
original name, new name), which is committed: rerunning this on a fresh
download of the official zips reproduces the same names, and build_db.py
uses it to map a renamed file back to its original name (agency-name
overrides are keyed by original name, and the source_files table reports
both).

    python3 pipeline/rename_source_files.py            # dry run: show renames
    python3 pipeline/rename_source_files.py --apply    # rename + write manifest
"""
import argparse
import csv
import glob
import os
import re
import sys
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
MANIFEST = os.path.join(ROOT, "pipeline", "source_file_renames.csv")

_YEAR_RE = re.compile(r"(\d{4})\s*[-–]\s*(\d{2})")
_DOC_RE = re.compile(
    r"\b(pbs|paes|pase|pb\s+statements?|pb\s+satements?|portfolio\s+budget\s+statements?"
    r"|portfolio\s+additional\s+estimates)\b", re.I)
_EXTS = (".xlsx", ".xls", ".xlsm", ".xlsb")


def load_manifest():
    """{(directory relative to data/, new name): original name}."""
    if not os.path.exists(MANIFEST):
        return {}
    with open(MANIFEST, newline="") as f:
        return {(r["directory"], r["new_name"]): r["original_name"] for r in csv.DictReader(f)}


_ORIGINAL_BY_PATH = None


def original_name(path):
    """The name a source file had in the official download, before this
    script renamed it -- its current name if it was never renamed."""
    global _ORIGINAL_BY_PATH
    if _ORIGINAL_BY_PATH is None:
        _ORIGINAL_BY_PATH = load_manifest()
    d, name = os.path.split(os.path.relpath(path, DATA))
    return _ORIGINAL_BY_PATH.get((d, name), name)


def _workbooks():
    """(edition, path) for every workbook under data/pbs/{Budget,MYEFO}."""
    for kind in ("Budget", "MYEFO"):
        kdir = os.path.join(DATA, "pbs", kind)
        for edition in sorted(os.listdir(kdir)):
            edir = os.path.join(kdir, edition)
            if not os.path.isdir(edir):
                continue
            for path in sorted(glob.glob(os.path.join(edir, "**", "*"), recursive=True)):
                name = os.path.basename(path)
                if (os.path.isfile(path) and name.lower().endswith(_EXTS)
                        and not name.startswith(("~$", "."))):
                    yield edition, path


def _year_of(edition):
    return _YEAR_RE.search(edition).group(0)


def _workbook_name(edition, name):
    stem, ext = os.path.splitext(name)
    year = _year_of(edition)
    doc = "PAES" if edition.endswith("MYEFO") else "PBS"
    # Underscores are word characters, so "2019-20_PBS_Excel" needs them as
    # spaces for \b to see "PBS" -- for detection only; the name keeps them.
    probe = stem.replace("_", " ")
    m = _YEAR_RE.search(probe)
    has_year = bool(m) and f"{m.group(1)}-{m.group(2)}" == year
    has_doc = bool(_DOC_RE.search(probe))
    label = _edition_label(edition)
    has_label = not label or bool(re.search(rf"\b({label}|{label[:3]})\b", probe, re.I))
    if not has_year:
        stem = f"{year} {label + ' ' if label else ''}{doc} {stem.strip()}" if not has_doc \
            else f"{year} {label + ' ' if label else ''}{stem.strip()}"
    else:
        for word, missing in ((doc, not has_doc), (label, not has_label)):
            if missing:
                stem = _insert_after_year(stem, m, word)
    return stem + ext


def _insert_after_year(stem, m, word):
    """'2021-22 Budget ANSTO' + PBS -> '2021-22 PBS Budget ANSTO'; when the
    year runs straight into an underscore ('2022-23_Infra_PBS_15_NGA') the
    word goes in front instead ('October 2022-23_Infra_PBS_15_NGA')."""
    rest = stem[m.end():]
    if rest and not rest[0].isspace():
        return f"{word} {stem}"
    return f"{stem[:m.end()]} {word}{rest}"


def _edition_label(edition):
    """'March' / 'October' for the two 2022-23 Budgets, else ''."""
    parts = edition.split()
    return parts[1] if len(parts) == 3 else ""


def _paper_name(edition, name):
    stem, ext = os.path.splitext(name)
    stem = stem.strip()
    if edition.endswith("Budget") and "paper" not in stem.lower():
        stem = f"{stem} Paper No. 2"
    return stem + ext


def plan():
    """[(path, new_name)] for every file whose name changes."""
    from build_db import clean_agency  # noqa: E402 -- pipeline/ is on sys.path when run as a script

    renames = []
    for edition, path in _workbooks():
        new = _workbook_name(edition, os.path.basename(path))
        if new != os.path.basename(path):
            renames.append([edition, path, new])

    for paper in sorted(glob.glob(os.path.join(DATA, "papers", "*", "*.pdf"))):
        edition = os.path.splitext(os.path.basename(paper))[0].strip()
        new = _paper_name(edition, os.path.basename(paper))
        if new != os.path.basename(paper):
            renames.append([edition, paper, new])

    problems = []
    for edition, path, new in renames:
        if path.lower().endswith(_EXTS):
            old_agency = clean_agency(path)
            new_agency = clean_agency(os.path.join(os.path.dirname(path), new))
            if old_agency != new_agency and old_agency != clean_agency_override(path):
                problems.append(f"agency would change {old_agency!r} -> {new_agency!r}: {path}")
    return [(p, n) for _, p, n in renames], problems


def clean_agency_override(path):
    from build_db import AGENCY_NAME_OVERRIDES
    return AGENCY_NAME_OVERRIDES.get(os.path.basename(path))


def check_unique():
    """Bare names that still identify more than one ingested file."""
    from build_db import is_excluded_source

    seen = defaultdict(list)
    for _edition, path in _workbooks():
        if not is_excluded_source(path):
            seen[os.path.basename(path).lower()].append(path)
    for paper in glob.glob(os.path.join(DATA, "papers", "*", "*.pdf")):
        seen[os.path.basename(paper).lower()].append(paper)
    return {k: v for k, v in seen.items() if len(v) > 1}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    renames, problems = plan()
    for path, new in renames:
        print(f"{os.path.relpath(path, DATA)}  ->  {new}")
    print(f"\n{len(renames)} files to rename")
    if problems:
        print("\nRefusing -- these renames would change a derived agency name:")
        print("\n".join(problems))
        sys.exit(1)
    if not args.apply:
        return

    existing = load_manifest()
    rows = [{"directory": d, "new_name": n, "original_name": o} for (d, n), o in existing.items()]
    for path, new in renames:
        d, old = os.path.split(os.path.relpath(path, DATA))
        target = os.path.join(os.path.dirname(path), new)
        if os.path.exists(target):
            sys.exit(f"target exists, not overwriting: {target}")
        os.rename(path, target)
        rows.append({"directory": d, "new_name": new, "original_name": existing.get((d, old), old)})
    rows = [r for r in rows if r["new_name"] != r["original_name"]]
    rows.sort(key=lambda r: (r["directory"], r["new_name"]))
    with open(MANIFEST, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["directory", "original_name", "new_name"], lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    print(f"Renamed {len(renames)}; manifest: {os.path.relpath(MANIFEST, ROOT)} ({len(rows)} rows)")

    dups = check_unique()
    if dups:
        print("\nStill not unique:")
        for k, v in dups.items():
            print(" ", k, [os.path.relpath(p, DATA) for p in v])
        sys.exit(1)


if __name__ == "__main__":
    main()
