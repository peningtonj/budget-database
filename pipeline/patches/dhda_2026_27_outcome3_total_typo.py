"""
Patch: 2026-27 Budget -- Department of Health, Disability and Ageing's PBS
workbook (Table 2.3.1, Outcome 3).

The printed "Total expenses for Outcome 3" for 2027-28 is 464,303,678
($'000) -- about $464bn, ten times the outcome's size. It's the correct
figure with a stray digit: 46,430,368 with an extra "7" before the last
digit (4643036[7]8). The correct figure is the table's own components:
its programs for 2027-28 (3.1 + 3.2 + 3.3 = 46,251,546) plus the
departmental lines in its outcome summary (Departmental appropriation +
Expenses not requiring appropriation = 178,822), which is how every other
year of the same row adds up exactly.

Program records are unaffected: the parser builds them from the program
rows and the summary's own departmental lines, and only uses the printed
total as a check (with an implausibility guard that skips this year). This
patch corrects the printed total for check_totals.py, which reports it as
'corrected' rather than as a source error.
"""

TARGET_FILE = "2026-27 Budget/HD&A/2026-27 PBS DHDA (w. Corrigendum).xlsx"

# {(outcome_number, fiscal_year): (printed $'000, corrected $'000)}
OUTCOME_TOTAL_CORRECTIONS = {
    (3, "2027-28"): (464_303_678, 46_430_368),
}


def apply(records):
    return records
