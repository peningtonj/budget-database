"""
Ingest the Contingency Reserve from Budget Paper No. 1 as a program.

The Budget's total expenses include the Contingency Reserve -- provisions
for decisions taken but not yet announced, the conservative bias
allowance, expected under-spends and the like -- which no agency reports in
its Portfolio Budget Statements. Without it, program expenses fall short of
the Budget's total by a growing amount in the forward years ($22.4bn in
2029-30 in the 2026-27 Budget).

Source: Budget Paper No. 1, "Expenses and Net Capital Investment"
(Statement 6; Statement 5 in 2019-20, 2022-23 March and 2025-26), table
"Summary of expenses -- other purposes", row "Contingency reserve" ($m).
That table covers the year before the budget year, the budget year and
three forward years. SOURCES lists each Budget's document and where it was
downloaded from (some years are only published as the whole paper).

Each Budget's figures become program_expenses rows for the program
"Contingency Reserve" in portfolio "Whole of Government", agency
"Contingency Reserve": the year before the budget year as estimated_actual,
the budget year as budget, later years as forward_estimate. MYEFO editions
aren't covered: the PAES have no equivalent and MYEFO's own table isn't
ingested, so MYEFO-based figures for these years carry no reserve.

    python3 pipeline/build_bp1_db.py             # run after build_db.py
    python3 pipeline/build_bp1_db.py --download  # fetch any missing source PDFs first
"""
import argparse
import os
import re
import sqlite3
import subprocess

import pdfplumber

from build_db import DB_PATH, ROOT, budget_year

BP1_DIR = os.path.join(ROOT, "data", "papers", "BP1")
# (edition, source URL, local filename)
SOURCES = [
    ("2017-18 Budget", "https://archive.budget.gov.au/2017-18/bp1/bp1.pdf",
     "2017-18 Budget Paper No. 1.pdf"),
    ("2018-19 Budget", "https://archive.budget.gov.au/2018-19/bp1/bp1.pdf",
     "2018-19 Budget Paper No. 1.pdf"),
    ("2019-20 Budget", "https://archive.budget.gov.au/2019-20/bp1/download/bp1_bs5.pdf",
     "2019-20 Budget Paper No. 1 Statement 5.pdf"),
    ("2020-21 Budget", "https://archive.budget.gov.au/2020-21/bp1/download/bp1_bs6.pdf",
     "2020-21 Budget Paper No. 1 Statement 6.pdf"),
    ("2021-22 Budget", "https://archive.budget.gov.au/2021-22/bp1/download/bp1_bs6.pdf",
     "2021-22 Budget Paper No. 1 Statement 6.pdf"),
    ("2022-23 March Budget", "https://archive.budget.gov.au/2022-23/bp1/download/bp1_bs5.pdf",
     "2022-23 March Budget Paper No. 1 Statement 5.pdf"),
    ("2022-23 October Budget", "https://archive.budget.gov.au/2022-23-october/bp1/download/bp1_bs-6.pdf",
     "2022-23 October Budget Paper No. 1 Statement 6.pdf"),
    ("2023-24 Budget", "https://archive.budget.gov.au/2023-24/bp1/download/bp1_2023-24.pdf",
     "2023-24 Budget Paper No. 1.pdf"),
    ("2024-25 Budget", "https://archive.budget.gov.au/2024-25/bp1/download/bp1_bs-6.pdf",
     "2024-25 Budget Paper No. 1 Statement 6.pdf"),
    ("2025-26 Budget", "https://archive.budget.gov.au/2025-26/bp1/download/bp1_bs-5.pdf",
     "2025-26 Budget Paper No. 1 Statement 5.pdf"),
    ("2026-27 Budget", "https://budget.gov.au/content/bp1/download/bp1_bs-6.pdf",
     "2026-27 Budget Paper No. 1 Statement 6.pdf"),
]

PORTFOLIO = "Whole of Government"
AGENCY = "Contingency Reserve"
PROGRAM = "Contingency Reserve"
OUTCOME_DESCRIPTION = ("Provisions in the Contingency Reserve (Budget Paper No. 1, 'Other purposes'): decisions "
                       "taken but not yet announced, the conservative bias allowance and other provisions not "
                       "allocated to agencies")

_FY = re.compile(r"(20\d\d)\s*[–-]\s*(\d\d)")
_ROW = re.compile(r"^\s*Contingency reserve\s+((?:\(?-?[\d,.]+\)?\s*)+)$", re.I)
_TABLE = re.compile(r"^Table [\dA.]+:.*", re.I)


def _num(s):
    s = s.replace(",", "")
    neg = s.startswith("(") or s.startswith("-")
    v = float(s.strip("()-"))
    return -v if neg else v


def extract(path):
    """{fiscal_year: $m} and where it was found, from the 'Summary of
    expenses -- other purposes' table (else the first Contingency reserve
    row with a year header)."""
    found = []
    with pdfplumber.open(path) as pdf:
        for i, page in enumerate(pdf.pages):
            text = page.extract_text() or ""
            if "ontingency reserve" not in text:
                continue
            lines = text.splitlines()
            for j, line in enumerate(lines):
                m = _ROW.match(line)
                if not m:
                    continue
                values = [_num(x) for x in m.group(1).split()]
                header = next((lines[k] for k in range(j - 1, max(-1, j - 45), -1)
                               if len(_FY.findall(lines[k])) >= 3), None)
                title = next((lines[k] for k in range(j - 1, max(-1, j - 45), -1) if _TABLE.match(lines[k])), "")
                if not header:
                    continue
                years = [f"{a}-{b}" for a, b in _FY.findall(header)]
                years = years[-len(values):]          # values are right-aligned to the year columns
                if len(years) != len(values):
                    continue
                found.append((bool(re.search(r"summary of expenses", title, re.I)), i + 1, title.strip(),
                              dict(zip(years, values))))
    if not found:
        return None
    found.sort(key=lambda f: (not f[0], f[1]))          # the summary table first
    _, page, title, values = found[0]
    return values, page, title


def download():
    os.makedirs(BP1_DIR, exist_ok=True)
    for edition, url, name in SOURCES:
        target = os.path.join(BP1_DIR, name)
        if not os.path.exists(target):
            subprocess.run(["curl", "-sfL", "-o", target, url], check=True)
            print("downloaded", name)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--download", action="store_true", help="fetch missing source PDFs first")
    args = ap.parse_args()
    if args.download:
        download()

    con = sqlite3.connect(DB_PATH)
    names = [name for _, _, name in SOURCES]
    con.execute(f"DELETE FROM program_expenses WHERE source_file IN ({','.join('?' * len(names))})", names)
    con.execute(f"DELETE FROM program_expense_lines WHERE source_file IN ({','.join('?' * len(names))})", names)
    for edition, url, name in SOURCES:
        path = os.path.join(BP1_DIR, name)
        if not os.path.exists(path):
            print(f"missing {name} -- run with --download")
            continue
        got = extract(path)
        if not got:
            print(f"no Contingency reserve row found in {name}")
            continue
        values, page, title = got
        by = budget_year(edition)
        prev = f"{int(by[:4]) - 1}-{by[2:4]}"
        rows = []
        for fy, v in sorted(values.items()):
            etype = ("budget" if fy == by else "forward_estimate" if fy > by
                     else "estimated_actual" if fy == prev else None)
            if etype:
                rows.append((fy, etype, int(round(v * 1000))))
        sheet = f"p.{page} {title[:80]}"
        con.executemany(
            """INSERT INTO program_expenses
               (edition, budget_year, portfolio_raw, agency_raw, outcome_number, outcome_description,
                program_number, program_name, fiscal_year, estimate_type, amount_thousands, source_file, sheet_name)
               VALUES (?,?,?,?,1,?,'CR',?,?,?,?,?,?)""",
            [(edition, by, PORTFOLIO, AGENCY, OUTCOME_DESCRIPTION, PROGRAM, fy, et, amt, name, sheet)
             for fy, et, amt in rows])
        con.executemany(
            """INSERT INTO program_expense_lines
               (edition, source_file, sheet_name, outcome_number, program_number, line_no, line_label,
                appropriation_type, side, section_label, footnote, fiscal_year, estimate_type, amount_thousands,
                is_primary, reconciles)
               VALUES (?,?,?,1,'CR',1,'Contingency reserve',NULL,NULL,'Other purposes',NULL,?,?,?,1,1)""",
            [(edition, name, sheet, fy, et, amt) for fy, et, amt in rows])
        print(f"{edition:24s} {name:46s} {sheet[:40]:40s} " +
              " ".join(f"{fy}={amt / 1000:,.0f}" for fy, _, amt in rows))
    con.commit()
    con.close()


if __name__ == "__main__":
    main()
