"""
IBA's 2017-18 Budget workbook mislabels the column headers of its "Table
2.1.1 CE" outcome table: "2016-17 Budget", "2017-18 Forward estimate",
"2018-19 Forward estimate", ... A 2017-18 PBS covers 2016-17 (estimated
actual) to 2020-21, so the years are right but the first two estimate
types are each one step off: the first column is 2016-17's estimated
actual and the second is the 2017-18 budget.

This table has no estimated-actual header at all, so it parses through
find_column_map()'s no-actual-column fallback, which reads the labels
as written. Relabel those two columns here.
"""

TARGET_FILE = "2017-18 Budget/Prime Minister and Cabinet/2017-18 PBS - IBA tables.xlsx"

_SHEET = "Table 2.1.1 CE"
_RELABEL = {
    ("2016-17", "budget"): "estimated_actual",
    ("2017-18", "forward_estimate"): "budget",
}


def apply(records):
    out = []
    for r in records:
        if (r.get("sheet_name") or "").strip() == _SHEET:
            new_type = _RELABEL.get((r["fiscal_year"], r["estimate_type"]))
            if new_type:
                r = dict(r, estimate_type=new_type)
        out.append(r)
    return out
