"""
The 2018-19 Budget's Defence workbook is the only Defence-portfolio PBS
that bundles three agencies into one file: Defence's own tables, then an
"ASD ->" divider sheet followed by ASD's tables (T-68 to T-75), then a
"DHA ->" divider followed by DHA's (T-76 to T-82). Every other edition
publishes ASD and DHA as separate workbooks.

Without this patch, ASD's "Program 1.1 Foreign Signals Intelligence ..."
and DHA's "Program 1.1 Other Departmental - DHA" are both filed under
agency "Defence" (clean_agency() only sees the filename), and collide with
Defence's own Program 1.1 on build_db.py's (outcome, program, year, type)
de-dup key -- dropping one of the three. Attributing each record to the
agency whose section its sheet sits in keeps all three.
"""

TARGET_FILE = "2018-19 Budget/Defence/2018-19 PBS - Defence - cleaned.xls"

_ASD_SHEETS = {f"T-{n}" for n in range(68, 76)}
_DHA_SHEETS = {f"T-{n}" for n in range(76, 83)}


def apply(records):
    out = []
    for r in records:
        r = dict(r)
        sheet = (r.get("sheet_name") or "").strip()
        if sheet in _ASD_SHEETS:
            r["agency"] = "ASD"
        elif sheet in _DHA_SHEETS:
            r["agency"] = "DHA"
        out.append(r)
    return out
