"""
Parse Australian Portfolio Budget Statement (PBS) Excel workbooks into
program-level expense records.

Gold source: the "Budgeted expenses for Outcome N" tables inside each agency
workbook. Each lists every `Program N.M: <name>` and a `Total ... for program
N.M` row. Columns are: prior-year Estimated actual, Budget year, and forward
estimates -- identified by their header text, not by position.

The parser keys off *table content* rather than sheet names, because sheet
names, row labels, and column offsets all drift between budget years.
"""
import hashlib
import itertools
import os
import pickle
import re
import math
import pandas as pd
from collections import defaultdict


# ---- low-level loading -------------------------------------------------------

# Opening a workbook is most of the pipeline's run time -- openpyxl parses
# every one of a workbook's (thousands of) named cell styles before reading
# a single value -- and build_db.py, build_measures_db.py and
# build_agency_aliases.py all read the same ~2,150 workbooks. load_sheets()
# therefore caches each workbook's cell values on disk: the first step to
# need a workbook opens it, every later step (and every later rebuild)
# reads the cached values. warm_sheet_cache.py fills the cache for every
# workbook in parallel up front.
#
# Keyed by path, size and modification time, so a replaced or edited
# source file is re-read. Bump _CACHE_VERSION whenever _read_sheets()
# changes what it returns. SHEET_CACHE=0 bypasses the cache; deleting
# .cache/sheets/ clears it.
_CACHE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".cache", "sheets")
_CACHE_VERSION = 1


def _cache_path(path):
    st = os.stat(path)
    key = f"{_CACHE_VERSION}|{os.path.abspath(path)}|{st.st_size}|{st.st_mtime_ns}"
    return os.path.join(_CACHE_DIR, hashlib.sha1(key.encode()).hexdigest() + ".pkl")


def load_sheets(path):
    """Return {sheet_name: [ [cell, ...], ... ]} for any Excel format.

    Empty cells come back as None. Uses the right engine per extension so xlsx,
    xls and xlsb all flow through one interface. Cached on disk -- see above.
    """
    if os.environ.get("SHEET_CACHE") == "0":
        return _read_sheets(path)
    cache = _cache_path(path)
    try:
        with open(cache, "rb") as f:
            return pickle.load(f)
    except (OSError, EOFError, pickle.UnpicklingError):
        pass
    sheets = _read_sheets(path)
    os.makedirs(_CACHE_DIR, exist_ok=True)
    tmp = f"{cache}.{os.getpid()}.tmp"     # parallel warm-up: write, then rename into place
    with open(tmp, "wb") as f:
        pickle.dump(sheets, f, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(tmp, cache)
    return sheets


def _read_sheets(path):
    ext = os.path.splitext(path)[1].lower()
    engine = {".xlsx": "openpyxl", ".xlsm": "openpyxl",
              ".xls": "xlrd", ".xlsb": "pyxlsb"}.get(ext, "openpyxl")
    dfs = pd.read_excel(path, sheet_name=None, header=None, engine=engine,
                        dtype=object)
    sheets = {}
    for name, df in dfs.items():
        rows = []
        for row in df.itertuples(index=False, name=None):
            rows.append([None if (v is None or (isinstance(v, float) and math.isnan(v)))
                         else v for v in row])
        sheets[name] = rows
    return sheets


# ---- text helpers ------------------------------------------------------------

def norm(s):
    """Collapse all whitespace (incl. newlines, soft hyphens, nbsp) to spaces."""
    if s is None:
        return ""
    s = str(s).replace("\xad", " ").replace("\xa0", " ").replace("_x000D_", " ")
    return re.sub(r"\s+", " ", s).strip()


OUTCOME_TITLE_RE = re.compile(
    r"budgeted expenses(?:\s+and\s+resources)?\s+for\s+outcome\s*(\d+)", re.I)
OUTCOME_DESC_RE = re.compile(r"^outcome\s*(\d+)\s*[:\-]\s*(.+)", re.I)
# Sheet-name fallback when the title text itself doesn't say "Budgeted
# expenses for Outcome N" (e.g. a sheet literally, and *only*, named
# '2.1.1'). Must fullmatch -- other eras reuse the same "Table 2.1.1" name
# for a single-*program* detail sheet, which would collide otherwise.
SHEET_NAME_OUTCOME_RE = re.compile(r"2\.(\d+)\.1")
# Program number: "1.1" normally, but some agencies (e.g. CSIRO) use a bare
# "1" with no sub-number.
PROG_NUM = r"(\d+(?:\.\w+)?)"
# "Program 1.1: Name"  OR  "Program expenses 1.1 Name"  OR  "Program1.1: Name"
# OR "Program 1.1 – Name" (en/em dash separator) -- without the dashes in
# the separator class, a lone space before the required separator gets
# consumed as if IT were the separator (since \s is also in the class),
# leaving the dash itself attached to the start of the captured name.
PROGRAM_HDR_RE = re.compile(
    rf"^program(?:\s+expenses)?\s*{PROG_NUM}\s*[:\-–—\s]\s*(.+)$", re.I)
# "Total expenses for program 1.1" / "Total for Program 1.1" / "Total expenses Program 1.1"
PROGRAM_TOTAL_RE = re.compile(
    rf"^total\s+(?:expenses\s+)?(?:for\s+)?program\s+{PROG_NUM}\b", re.I)
# "Total Program expenses" (no program number -- falls back to current program)
PROGRAM_TOTAL_NO_NUM_RE = re.compile(r"^total\s+program\s+expenses\b", re.I)
# Used only as a fallback for single-program outcomes that have no explicit
# per-program total row (their one program's total equals the outcome total).
OUTCOME_TOTAL_RE = re.compile(r"^total\s+expenses\s+for\s+outcome\s+(\d+)\b", re.I)
# Marks the start of an outcome-wide reconciliation/summary section. Rows
# after this are aggregates or unrelated sub-tables (e.g. "Movement of
# administered funds"), not per-program expense rows -- text that merely
# resembles a program header here must not be treated as one.
OUTCOME_SUMMARY_MARKER_RE = re.compile(r"^outcome\s*\d*\s*totals?\s+by\b", re.I)
YEAR_RE = re.compile(r"(20\d{2})\D+(\d{2})")


def fiscal_year(text):
    """Extract 'YYYY-YY' from a header cell like '2024-25 Estimated actual'."""
    m = YEAR_RE.search(norm(text))
    return f"{m.group(1)}-{m.group(2)}" if m else None


_PROGRAM_NAME_PLACEHOLDER_RE = re.compile(r"^insert program name$", re.I)

# Known one-off misspellings/wording drift in a source workbook's own
# program-name header, each individually confirmed against smooth dollar-
# figure continuity across the edition boundary where the text changes
# (never a genuine rename or a different real program that merely reads
# similarly -- e.g. "ABC"/"SBS General Operational Activities" and
# "Program Support for Outcome 1"/"...Outcome 2" were both considered and
# rejected: different broadcasters, different outcomes). Where an edition
# also carries its own agency-name prefix ("ANSTO - ...", "DEWR - ...",
# "AFP-..."), stripped alongside the misspelling since it's the same class
# of accidental drift -- the agency is already its own column on every
# row, so repeating it inside program_name only fragments the series
# without adding information.
#
# Picking a winner between two otherwise-equally-valid spellings/wordings
# (not a strict typo either way -- "monies"/"money", "Statement"/
# "Statements", British/American spelling, etc.) follows the same "prefer
# the latest edition" rule chosen for pure-case duplicates, except where
# that would enshrine an actual error (e.g. keeping "ABC General
# Operation Activities" just because it's more recent) or where a real-
# world authoritative name is unambiguous (ACARA/ACNC/APRA/AFTRS's own
# actual names, "Aboriginal and Torres Strait Islander" as the standard
# capitalization) -- those override recency instead.
#
# A dict, not a generic rule: each is a specific known text a specific
# document got wrong or reworded, not a repeating pattern across the
# corpus (see clean_agency's AGENCY_STRIP vs patches/ for the same
# generic-vs-specific distinction already applied to agency names).
_KNOWN_PROGRAM_NAME_TYPOS = {
    "ABC General Operation Activities": "ABC General Operational Activities",
    # ATO's own Program 1.3 (Treasury) -- confirmed via smooth dollar
    # continuity across every boundary: not a one-way rename (unlike
    # Administrative Appeals Tribunal -> Administrative Review Tribunal,
    # see related_programs.py), it flips back and forth between these two
    # names edition to edition (even reverting in 2024-25 after already
    # switching in 2022-23 October), so it reads as ATO's own inconsistent
    # terminology for one continuous line item rather than two genuinely
    # different successive programs.
    "Australian Business Register": "Australian Business Registry Services",
    "Operation of a National Register of Security Intersets in Personal Property":
        "Operation of a National Register of Security Interests in Personal Property",
    # AUKUS Nuclear-Powered Submarine Program -- reported by several
    # different agencies, each under its own portfolio (correctly kept
    # separate); only ANSTO's and DEWR's own series fragment across
    # editions, plus AFP's one-off row for consistency with the rest.
    "AFP-Nuclear Powered Submarine Program": "Nuclear-Powered Submarine Program",
    "ANSTO - Nuclear-Powered Submarine Program": "Nuclear-Powered Submarine Program",
    "DEWR - Nuclear Powered Submarine Program": "DEWR - Nuclear-powered Submarine Program",
    "Support for National Diasability Insurance Scheme providers in relation to registration":
        "Support for National Disability Insurance Scheme providers in relation to registration",
    "Regulatory oversight of Safety Cases, Well Operations Management Plans and Environment Plans coupled with effective monitoring, investigation and enforcement":
        "Regulatory oversight of Safety Cases, Wells Operations Management Plans and Environment Plans coupled with effective monitoring, investigation and enforcement",
    "Regulatory oversight of Safety Cases, Well Operations Management Plans and Environment Plans coupled with effecive monitoring, investigation and enforcement":
        "Regulatory oversight of Safety Cases, Wells Operations Management Plans and Environment Plans coupled with effective monitoring, investigation and enforcement",
    "Independent Parliamentary Expense Authority - Travel Oversight and Reporting":
        "Independent Parliamentary Expenses Authority - Travel Oversight and Reporting",
    "Collect, preserve and share the national audio visual collection":
        "Collect, preserve and share the national audiovisual collection",
    "Refugee, Humanitarian, Settlement and Migrant Services":
        "Refugee, Humanitarian Settlement and Migrant Services",
    "Support for the Governor-General and Offical Activities":
        "Support for the Governor-General and Official Activities",
    "Support of the Governor-General and Official Activities":
        "Support for the Governor-General and Official Activities",
    "Communications, regulation, planning and licensing":
        "Communications regulation, planning and licensing",
    "Community inclusion and capacity developments grants":
        "Community inclusion and capacity development grants",
    "Australian Charities and Not-for-profit Commission":
        "Australian Charities and Not-for-profits Commission",
    "Australian Charities and Not-for-profit": "Australian Charities and Not-for-profits",
    "Personal Insolvency and Trustees Services": "Personal Insolvency and Trustee Services",
    # NDIA's own Program 1.1 -- reported as "Support" (singular) in every
    # edition except the 2022-23 October Budget and 2025-26 Budget, which
    # both say "Supports" instead; confirmed the same program throughout
    # via smooth dollar continuity and an unchanged program number/agency
    # across every boundary. Two entries, not one: the 2022-23 October
    # Budget workbook's own header text is lowercase ("Program 1.1 -
    # Reasonable and necessary supports for participants") where 2025-26
    # Budget's is Title Case -- this dict is an exact-match lookup, so
    # each distinct raw casing needs its own key or it silently falls
    # through uncorrected (confirmed the hard way: the first version of
    # this fix only had the Title Case key, and normalize_program_name_
    # casing() had been masking the 2022-23 October row's real casing by
    # recasing it to match 2025-26 Budget's -- once 2025-26 Budget's own
    # row stopped sharing its case-folded name, that masking stopped and
    # the lowercase original was exposed, uncorrected).
    "Reasonable and Necessary Supports for Participants":
        "Reasonable and Necessary Support for Participants",
    "Reasonable and necessary supports for participants":
        "Reasonable and Necessary Support for Participants",
    "Programmes to promote Australia's exports and other international economic interests":
        "Programs to promote Australia's exports and other international economic interests",
    "Australians have access to independent human rights complaint handling and public inquiry processes and benefit from human rights education, promotion and monitoring and compliance activities":
        "Australians have access to independent human rights complaint handling and public inquiries processes and benefit from human rights education, promotion and monitoring, and compliance activities",
    "Commonwealth CourtsRegistry Services": "Commonwealth Courts Registry Services",
    "Multicutural Affairs and Citizenship": "Multicultural Affairs and Citizenship",
    "Financial Statements Audit Services": "Financial Statement Audit Services",
    "Performance Statements Audit Services": "Performance Statement Audit Services",
    "Office of the eSafety Commisioner": "Office of the eSafety Commissioner",
    "Office of the Inspector General of Intelligence and Security":
        "Office of the Inspector-General of Intelligence and Security",
    "National Capital Functions": "National Capital Function",
    "Other Departmental DHOR": "Other Departmental DHR",
    "Assessment and Reports": "Assessments and Reports",
    "Fuel Tax Credits Scheme": "Fuel Tax Credit Scheme",
    "Regional Coperation": "Regional Cooperation",
    "Aborignal and Torres strait islander Economic Participation and Wealth Creation":
        "Aboriginal and Torres Strait Islander Economic Participation and Wealth Creation",
    "Aborignal and Torres Strait Islander Economic Participation and Wealth Creation":
        "Aboriginal and Torres Strait Islander Economic Participation and Wealth Creation",
    "Border-Revenue Collection": "Border Revenue Collection",
    "Banking Act 1959, Life Insurance Act 1995, unclaimed money and special accounts":
        "Banking Act 1959, Life Insurance Act 1995, Unclaimed monies and special accounts",
    "Other Department - DHA": "Other Departmental - DHA",
    "IMA Offshore Management": "UMA Offshore Management",
    "War Graves1": "War Graves",
    "The Digital Transformation Agency": "Digital Transformation Agency",
    "Jobs, Land and Economy": "Jobs, Land and the Economy",
    "Science and Industrial Research and Infrastructure":
        "Scientific and Industrial Research and Infrastructure",
    "Program Support for the NDIS Quality and Safeguards Commission":
        "Program support for NDIS Quality and Safeguards Commission",
    "Australia Prudential Regulation Authority": "Australian Prudential Regulation Authority",
    "Australia Film Television and Radio School": "Australian Film, Television and Radio School",
    # Fair Work Ombudsman's own "Education Services..." program -- three
    # cosmetic variants (dash presence/spacing, "organisation" vs
    # "organisations") of the one real program, confirmed distinct from
    # ABCC's own similarly-worded but genuinely different program (a
    # different agency's own Program 1.1 in the same portfolio/edition).
    "Education Services and Compliance Activities-To educate employers, employees, organisations and contractors about the workplace relations system and to ensure compliance with workplace laws":
        "Education Services and Compliance Activities - To educate employers, employees, organisations and contractors about the workplace relations system and to ensure compliance with workplace laws",
    "Education Services and Compliance Activities To educate employers, employees, organisations and contractors about the workplace relations system and to ensure compliance with workplace laws":
        "Education Services and Compliance Activities - To educate employers, employees, organisations and contractors about the workplace relations system and to ensure compliance with workplace laws",
    "Education Services and Compliance Activities - To educate employers, employees, organisation and contractors about the workplace relations system and to ensure compliance with workplace laws":
        "Education Services and Compliance Activities - To educate employers, employees, organisations and contractors about the workplace relations system and to ensure compliance with workplace laws",
}


def clean_program_name(name):
    name = norm(name)
    # drop trailing footnote markers like " (a)", " (a)(b)"
    name = re.sub(r"(\s*\([a-z]\))+\s*$", "", name)
    # A trailing full stop is never part of a real program name (these are
    # short titles, not sentences) -- some editions' headers end with one
    # anyway, fragmenting an otherwise-identical name across editions.
    name = re.sub(r"\.\s*$", "", name)
    # Curly quotes/apostrophe and en/em-dash vs plain ASCII: the same
    # cosmetic drift _canon_measure_name (parse_bp2.py) already normalizes
    # for measure names, never applied here for program names -- e.g.
    # "Veterans' Counselling..." vs "Veterans' Counselling..." (curly '),
    # "Murray-Darling Basin Authority" vs "Murray-Darling..." (en-dash).
    name = name.replace("’", "'").replace("‘", "'")
    # Dash used as a clause separator (adjacent to whitespace on at least
    # one side, however irregularly spaced -- e.g. a run of Attorney-
    # General's Department program names that appear both as "Expenses -
    # X", "Expenses- X" and "Expenses-X" across editions) normalizes to a
    # consistent " - ". A dash with *no* surrounding whitespace at all
    # (e.g. "Murray-Darling") only has its character swapped to a plain
    # hyphen, not respaced -- that shape is genuinely ambiguous with the
    # rare all-unspaced separator case above, and it's safer to leave a
    # handful of those unmerged than risk inserting a stray space into a
    # real compound name.
    name = re.sub(r"\s+[–—‑]\s*", " - ", name)
    name = re.sub(r"\s*[–—‑]\s+", " - ", name)
    name = name.replace("–", "-").replace("—", "-").replace("‑", "-")
    # "&" always means "and" in this dataset (confirmed: no R&D-style
    # abbreviation or brand-name usage in any ingested program name) --
    # e.g. "Research & Development Tax Incentive" vs "...and...".
    name = re.sub(r"\s*&\s*", " and ", name)
    # Some workbooks wrap the *entire* program name in parentheses for no
    # discernible reason (confirmed: "(ABC General Operational
    # Activities)", "(Australian Institute of Family Studies)", etc. --
    # each also appears without the parens in other editions, fragmenting
    # an otherwise-continuous program's history). Strip one fully-wrapping
    # pair.
    m = re.match(r"^\((.+)\)$", name.strip())
    if m:
        name = m.group(1)
    name = name.strip()
    # An unfilled template placeholder some workbooks left behind ("(Insert
    # program name)", parens already stripped above) -- not a real name at
    # all, so this program's rows should end up unnamed (see the existing
    # null-program_name rows from other missing-header cases) rather than
    # carry a misleading literal string that isn't this program's actual
    # identity.
    if _PROGRAM_NAME_PLACEHOLDER_RE.match(name):
        return None
    return _KNOWN_PROGRAM_NAME_TYPOS.get(name, name)


def col_types(header_row):
    """Map column index -> (fiscal_year, estimate_type) from a header row."""
    out = {}
    for j, cell in enumerate(header_row):
        t = norm(cell).lower()
        if not t or len(t) > 60:
            # A genuine header cell is a short label ("2023-24 Budget
            # $'000"). Longer text is a merged title/outcome-description
            # blob picked up by the header-block scan -- and since titles
            # always contain "Budgeted expenses", it would otherwise be
            # misread as a real "budget" column, occasionally paired with a
            # bogus year if the description prose happens to mention one.
            continue
        fy = fiscal_year(cell)
        if "estimated actual" in t or re.search(r"\bactual\b", t):
            etype = "estimated_actual"
        elif "revised" in t and ("estimate" in t or "budget" in t):
            # PAES/MYEFO's own mid-year update to the current financial
            # year's Budget-time forecast -- "Revised estimate(d)(s)
            # expense(s)" in most agencies' own Table 2.x, "Revised Budget"
            # in ARPANSA's (the one agency that words this column
            # differently; confirmed via its own Table 2.1.1: this sits in
            # the same current-year column position as every other
            # agency's "Revised estimate" column, not a genuine Budget-time
            # figure for a different year). More accurate than that same
            # year's original "budget" column (see EXCLUDED_ACTUAL_EDITIONS-
            # adjacent tiering in backend/measures/views.py's _stitch_series),
            # but not yet a settled "estimated_actual" -- that only exists
            # once the following year's Budget restates this year as closed.
            etype = "revised_estimate"
        elif "budget" in t:
            etype = "budget"
        elif "forward" in t or "estimate" in t:
            etype = "forward_estimate"
        else:
            continue
        if fy:
            out[j] = (fy, etype)
    return out


def normalize_fiscal_years(cmap):
    """Recompute each column's fiscal year as a positional offset from the
    budget-year column.

    Source documents occasionally typo a column's year (e.g. a header
    literally reading "2023-23" instead of "2023-24"). The budget-year
    column is reliably correct, and PBS tables always present columns in a
    fixed left-to-right order -- prior-year actual, budget year, then
    forward estimates -- immediately adjacent with no gaps. So the correct
    year for every column can be derived purely from its position relative
    to the budget column, regardless of what its own header cell says.

    A `revised_estimate` column is excluded from that positional sequence
    (position is tracked by rank among the remaining columns, not raw
    column index, so excluding it doesn't shift anything after it) and
    keeps whatever year its own header text already states. It's the one
    column that deliberately repeats an adjacent column's own year rather
    than advancing to a new one -- a PAES/MYEFO mid-year update sitting
    right next to that same year's original Budget-time figure (seen on a
    handful of agencies' own "Total Budgeted Resources Available for
    Outcome N" reconciliation tables, alongside the normal per-program
    one). Applying the usual position-from-budget-column offset to it
    would misdate it to the *next* column's year instead.
    """
    def fy_str(y):
        return f"{y}-{(y + 1) % 100:02d}"

    if not any(etype == "budget" for fy, etype in cmap.values()):
        # PAES layout -- actual, revised estimate, forward estimates -- has no
        # budget column; the one revised-estimate column (the current year)
        # anchors instead. Only when the header years are inconsistent (DVA's
        # 2021-22 PAES labels four columns "2021-22"); a consistent header is
        # left alone.
        cols = sorted((j, fy, etype) for j, (fy, etype) in cmap.items())
        revised = [rank for rank, (j, fy, etype) in enumerate(cols) if etype == "revised_estimate"]
        years = [int(fy.split("-")[0]) for _, fy, _ in cols]
        if len(revised) != 1 or years == list(range(years[0], years[0] + len(years))):
            return cmap
        start_year = years[revised[0]]
        return {j: (fy_str(start_year + rank - revised[0]), etype) for rank, (j, fy, etype) in enumerate(cols)}

    sequenced = sorted((j, fy, etype) for j, (fy, etype) in cmap.items()
                        if etype != "revised_estimate")
    budget_ranks = [rank for rank, (j, fy, etype) in enumerate(sequenced) if etype == "budget"]
    budget_rank = budget_ranks[0]
    start_year = int(sequenced[budget_rank][1].split("-")[0])

    out = dict(cmap)
    for rank, (j, fy, etype) in enumerate(sequenced):
        out[j] = (fy_str(start_year + (rank - budget_rank)), etype)
    return out


def find_column_map(rows, max_window=5, allow_fallback=True):
    """Locate the header block. Returns (actual_row_index, {col_index: (fiscal_year, estimate_type)}).

    Some years split the header across multiple rows -- e.g. row1 has the
    fiscal years, row2 has 'Estimated'/'Budget'/'Forward', row3 has
    'actual'/'estimate'. We scan for the first window of up to `max_window`
    rows whose vertically-merged text yields a recognisable column map,
    stopping a window early once it hits a program header/total row or a row
    with actual numeric data (i.e. the data section has started).

    The returned index is the specific row within the block that carries the
    'actual'/'estimated' text (not just the window's start row) -- callers
    use it to tell "header precedes this program row" from "this program
    title happens to sit a couple of rows above the real header".

    Fallback: a few PAES workbooks have no prior-year actual column at all
    -- Defence's 2017-18 and 2018-19 MYEFO have just "Budget Estimate",
    "Revised Estimate", "Variation" and forward estimates, and a brand-new
    agency's first PAES (ANNPSR's 2025-26) has only the budget year and
    forward estimates. Only when no window anywhere yields an
    estimated-actual column, the first window with a budget column plus a
    revised_estimate column (preferred) or plus forward estimates is used
    instead. A "Variation" column has no fiscal year, so col_types()
    already drops it.
    """
    fallback = {}   # preference rank -> (row index, cmap)
    for i in range(len(rows)):
        block = []
        for k in range(max_window):
            if i + k >= len(rows):
                break
            r = rows[i + k]
            if k > 0:
                texts = [norm(c) for c in r if c is not None]
                if any(PROGRAM_HDR_RE.match(t) or PROGRAM_TOTAL_RE.match(t)
                       or PROGRAM_TOTAL_NO_NUM_RE.match(t) for t in texts):
                    break
                if any(isinstance(c, (int, float)) for c in r):
                    break
            block.append(r)
        ncols = max((len(r) for r in block), default=0)
        merged = []
        for j in range(ncols):
            parts = [str(r[j]) for r in block if j < len(r) and r[j] is not None]
            merged.append(" ".join(parts))
        cand = col_types(merged)
        n_actual = sum(1 for _, t in cand.values() if t == "estimated_actual")
        # Exactly one column should ever be "estimated actual". More than
        # one means this window is ambiguous (e.g. a stray "Revised Budget"
        # column collides with a genuine "Estimated actual" one) -- keep
        # scanning rather than risk mislabeling a budget-year column.
        if n_actual == 1:
            actual_idx = i
            for offset, r in enumerate(block):
                row_text = " ".join(str(c) for c in r if c is not None).lower()
                if "actual" in row_text or "estimated" in row_text:
                    actual_idx = i + offset
            return actual_idx, normalize_fiscal_years(cand)
        types = [t for _, t in cand.values()]
        if n_actual == 0 and "budget" in types:
            if "revised_estimate" in types:
                rank = 0
            elif types.count("forward_estimate") >= 2:
                rank = 1
            else:
                rank = None
            if rank is not None and rank not in fallback:
                header_idx = i
                for offset, r in enumerate(block):
                    row_text = " ".join(str(c) for c in r if c is not None).lower()
                    if "budget" in row_text:
                        header_idx = i + offset
                fallback[rank] = (header_idx, normalize_fiscal_years(cand))
    if fallback and allow_fallback:
        return fallback[min(fallback)]
    return None, {}


def to_amount(v):
    """Coerce a cell to an integer $'000 value, or None."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return None if (isinstance(v, float) and math.isnan(v)) else int(round(v))
    s = norm(v).replace(",", "")
    s = s.replace("(", "-").replace(")", "")  # accounting negatives
    if re.fullmatch(r"-?\d+(\.\d+)?", s):
        return int(round(float(s)))
    return None


# ---- sheet parsing -----------------------------------------------------------

def extract_outcome_names(sheets):
    """Scan every sheet in a workbook for short 'Outcome N: Name' lines and
    return {outcome_number: name}.

    Some agencies' own "Budgeted expenses for Outcome N" table never states
    an outcome description at all (Health is the clearest example), but a
    short "Outcome N: <name>" line reliably appears elsewhere in the same
    workbook -- typically the Table 1.1 resource statement (its exact sheet
    name varies by edition: "1.1 Resource Statement", "Table 1.1 Resources
    (PGPA)", "1.1 Health Resources", ...). Scanning by content rather than
    sheet name sidesteps that drift. The length cap keeps this to genuinely
    short names ("Ageing and Aged Care") rather than picking up the long
    prose descriptions OUTCOME_DESC_RE already handles on the primary
    sheet, and the missing-colon check (e.g. DITRDC's "Outcome 1 (b)", a
    footnote marker with no real name) means agencies without an actual
    name here simply don't contribute one -- this is purely additive.
    """
    names = {}
    for rows in sheets.values():
        for r in rows:
            for c in r:
                nc = norm(c)
                if len(nc) > 80:
                    continue
                m = OUTCOME_DESC_RE.match(nc)
                if m:
                    names.setdefault(int(m.group(1)), m.group(2).strip())
    return names


def find_workbook_column_map(sheets):
    """Return the column map (see find_column_map) shared by this workbook's
    outcome sheets, for sheets whose own header row is missing entirely.

    Every sheet in one PBS workbook edition reports the exact same 5-year
    window in the exact same column positions -- so if e.g. a workbook has
    "Table 2.1.1", "Table 2.2.1" and "Table 2.3.1" and the last one is
    missing its header row (a real content omission seen in DVA's 2025-26
    workbook: the other two outcome sheets have it, that one jumps straight
    from the outcome description to the first program with no header row
    at all), the column layout can be safely borrowed from a sibling sheet
    that does have one, rather than losing that sheet's data entirely.
    """
    # Prefer a sibling with a genuine estimated-actual header over one that
    # only matched find_column_map's no-actual-column fallback (which an
    # appropriation-bill table's "Budget / Revised" columns can satisfy).
    for allow_fallback in (False, True):
        for rows in sheets.values():
            _, cmap = find_column_map(rows, allow_fallback=allow_fallback)
            if cmap:
                return cmap
    return {}


# ---- expense lines and appropriation types --------------------------------------
#
# Inside a program block, each row above the program's total row is an
# expense line: "Ordinary annual services (Appropriation Bill (No. 1))",
# "Medicare Guarantee Fund Special Account", "Australian Broadcasting
# Corporation" under a "Payments to corporate entities" heading, and so on.
# The appropriation type comes from the line's own label or, failing that,
# the heading it sits under. It describes how the line is funded in that
# year -- the same activity can change type between years (the ECEC Worker
# Retention Payment moved from a special appropriation to a special account).

APPROPRIATION_TYPES = [
    ("payment_to_corporate_entities", re.compile(r"payments?\s+to\s+corporate|corporate\s+commonwealth\s+entit", re.I)),
    ("special_account", re.compile(r"special\s+accounts?\b|\bspecial\s+account\s+act\b", re.I)),
    ("special_appropriation", re.compile(r"special\s+appropriations?|\bact\s+(19|20)\d\d\b", re.I)),
    ("ordinary_annual_services", re.compile(r"ordinary\s+annual\s+services|appropriation\s+(bill|act)|supply\s+(bill|act)"
                                            r"|annual\s+appropriation|departmental\s+appropriation", re.I)),
    ("expenses_not_requiring_appropriation", re.compile(r"not\s+requiring\s+appropriation|depreciation|amortisation", re.I)),
    ("own_source_revenue", re.compile(r"\bs\s*74\b|external\s+revenue|retained\s+revenue|own.source", re.I)),
]
_SIDE_RE = re.compile(r"^(administered|departmental)\b", re.I)
_LINE_TOTAL_RE = re.compile(r"^(total\b|sub-?total\b|administered\s+total|departmental\s+total)|\btotal\s*$", re.I)
_FOOTNOTE_ROW_RE = re.compile(r"^\(([a-z]{1,2})\)\s*(.+)$", re.I)
_FOOTNOTE_MARK_RE = re.compile(r"\(([a-z]{1,2})\)")


def appropriation_type(text):
    for name, pat in APPROPRIATION_TYPES:
        if pat.search(text or ""):
            return name
    return None


def _outcome_summary(rows, cmap):
    """Departmental and corporate-payment amounts from an outcome's summary
    block(s) -- the rows between its last program and its outcome total.
    Some tables have several blocks (DVA: requiring / not requiring an
    appropriation / total); the last block's figures are taken. Returns
    {"departmental": {col: $'000}, "corporate": {col: $'000}}."""
    dept_total, dept_lines, corp, admin_total = None, defaultdict(int), defaultdict(int), None
    side = None
    for r in rows:
        label = next((norm(c) for c in r if c is not None and norm(c)), "")
        if not label or _FOOTNOTE_ROW_RE.match(label):
            continue
        vals = {k: to_amount(r[j]) for j, k in cmap.items() if j < len(r)}
        has = any(v is not None for v in vals.values())
        if not has:
            if re.match(r"^departmental\b", label, re.I):
                side, dept_total, dept_lines = "departmental", None, defaultdict(int)
            elif re.match(r"^administered\b", label, re.I):
                side, corp, admin_total = "administered", defaultdict(int), None
            continue
        if re.match(r"^administered\s+total\b", label, re.I):
            admin_total = {k: v for k, v in vals.items() if v is not None}
            continue
        if re.match(r"^departmental\s+total\b", label, re.I):
            dept_total = {k: v for k, v in vals.items() if v is not None}
        elif side == "departmental" and not _LINE_TOTAL_RE.search(label):
            for k, v in vals.items():
                dept_lines[k] += v or 0
        elif (side == "administered" and appropriation_type(label) == "payment_to_corporate_entities"
              and not re.match(r"less\b", label, re.I)):
            for k, v in vals.items():
                corp[k] += v or 0
    return {"departmental": dept_total if dept_total is not None else dict(dept_lines), "corporate": dict(corp),
            "administered_total": admin_total or {}}


_SPLIT_TOTAL_RE = re.compile(r"^total\s+(?:expenses\s+)?for$", re.I)
_BARE_PROGRAM_RE = re.compile(rf"^program\s*{PROG_NUM}$", re.I)


def _join_split_total_labels(rows):
    """A program total whose label wraps onto two rows -- "Total expenses
    for" with no amounts, then "Program 2.1" with them (Immigration's
    2017-18 PBS) -- becomes one "Total expenses for Program 2.1" row."""
    out = list(rows)
    for i in range(len(out) - 1):
        a, b = out[i], out[i + 1]
        la = next((norm(c) for c in a if c is not None and norm(c)), "")
        lb_idx = next((j for j, c in enumerate(b) if c is not None and norm(c)), None)
        if (_SPLIT_TOTAL_RE.match(la) and not any(to_amount(c) is not None for c in a)
                and lb_idx is not None and _BARE_PROGRAM_RE.match(norm(b[lb_idx]))):
            out[i] = [None] * len(a)
            b = list(b)
            b[lb_idx] = f"Total expenses for {norm(b[lb_idx])}"
            out[i + 1] = b
    return out


def parse_outcome_sheet(rows, sheet_name=None, outcome_names=None, fallback_cmap=None, lines_out=None,
                        prior=None):
    """Yield program records from one 'Budgeted expenses for Outcome N' sheet.

    Returns (outcome_number, outcome_description, records) or None if this is
    not an outcome-expense sheet. Each record:
        {program_number, program_name, fiscal_year, estimate_type, amount}

    lines_out, if given, receives the expense lines inside each program
    block (see APPROPRIATION_TYPES): {program_number, line_no, line_label,
    appropriation_type, side, section_label, footnote, fiscal_year,
    estimate_type, amount_thousands}.

    prior, if given, is {outcome_number: (records, lines)} already parsed
    from earlier sheets of the same workbook -- an outcome table split
    across sheets (DVA) has its programs on one sheet and its summary and
    printed total on another, and steps 5b and 6 must count both.
    """
    rows = _join_split_total_labels(rows)
    # 1. Confirm it's an outcome-expense sheet and get the outcome number.
    header_idx, cmap = find_column_map(rows)
    if not cmap and fallback_cmap:
        # This sheet's own header row is missing entirely -- borrow the
        # layout from a sibling sheet (see find_workbook_column_map).
        # header_idx stays None: it's only used to gate the outcome-number
        # fallbacks below, which shouldn't fire off a borrowed header that
        # doesn't actually appear in this sheet.
        cmap = fallback_cmap
    title_outcome_no = None
    for r in rows[:6]:
        for c in r:
            m = OUTCOME_TITLE_RE.search(norm(c))
            if m:
                title_outcome_no = int(m.group(1))
                break
        if title_outcome_no is not None:
            break
    # The outcome description line ("Outcome N: <text>") independently
    # names the outcome number too -- collected here (not gated on matching
    # title_outcome_no yet) so it can cross-check the title below.
    desc_outcome_no, outcome_desc_text = None, None
    for r in rows[:8]:
        for c in r:
            m = OUTCOME_DESC_RE.match(norm(c))
            if m:
                desc_outcome_no, outcome_desc_text = int(m.group(1)), m.group(2).strip()
                break
        if desc_outcome_no is not None:
            break
    first_program_idx, first_program_num = None, None
    for idx, r in enumerate(rows):
        hm = next((PROGRAM_HDR_RE.match(norm(c)) for c in r if c is not None
                    and PROGRAM_HDR_RE.match(norm(c))), None)
        if hm:
            first_program_idx, first_program_num = idx, hm.group(1)
            break
    prog_outcome_no = None
    if first_program_num:
        outer = first_program_num.split(".")[0]
        if outer.isdigit():
            prog_outcome_no = int(outer)
    # Both fallbacks below apply only when the header block precedes the
    # first program row -- other eras reuse the same sheet-name pattern
    # (e.g. "Table 2.1.1") for a single-*program* detail sheet where the
    # program header is the very first row, which would otherwise collide.
    header_precedes_program = (
        first_program_idx is not None and header_idx is not None
        and header_idx <= first_program_idx)

    outcome_no = title_outcome_no
    if (outcome_no is not None and desc_outcome_no is not None
            and prog_outcome_no is not None and desc_outcome_no == prog_outcome_no
            and desc_outcome_no != outcome_no):
        # Two independent content signals (the outcome description and the
        # program numbering) agree with each other but not with the title --
        # e.g. a workbook where every outcome sheet's title was copy-pasted
        # without updating "Outcome 1". Trust the two that agree.
        outcome_no = desc_outcome_no
    if outcome_no is not None and prog_outcome_no is not None and prog_outcome_no != outcome_no:
        # Same, with the table's own number ("Table 2.2.1") in place of the
        # description: AGD's 2020-21 PAES titles Table 2.2.1 "Budgeted
        # expenses for Outcome 1" over programs 2.1-2.3.
        table_no = next((int(m.group(1)) for r in rows[:6] for c in r if isinstance(c, str)
                         for m in [re.search(r"table\s+2\.(\d+)\.1\b", norm(c), re.I)] if m), None)
        if table_no is None and sheet_name:
            m = SHEET_NAME_OUTCOME_RE.search(sheet_name)
            table_no = int(m.group(1)) if m else None
        if table_no == prog_outcome_no and desc_outcome_no in (None, prog_outcome_no):
            outcome_no = prog_outcome_no
    if outcome_no is None and sheet_name and header_precedes_program:
        # Some agencies (e.g. DVA, AIHW, Services Australia) name the sheet
        # '2.1.1' / '2.1.1 Prog Exp' / 'Table 2.1.1 NCCE' with no title text
        # saying "Budgeted expenses for Outcome N" anywhere in it.
        m = SHEET_NAME_OUTCOME_RE.search(sheet_name.strip())
        if m:
            outcome_no = int(m.group(1))
    if outcome_no is None and header_precedes_program and prog_outcome_no is not None:
        # Last resort: a program's own number always encodes its outcome
        # ("Program 1.1" belongs to Outcome 1), used by agencies whose title
        # just says "Budgeted Expenses for <Agency>" with no outcome number
        # or usable sheet name at all (e.g. ADHA, NHFB).
        outcome_no = prog_outcome_no
    if outcome_no is None and prior and header_idx is not None and first_program_idx is None:
        # A continuation sheet holding only an outcome's summary and total
        # (DVA's PAES: programs on one sheet, "Outcome 3 Totals by
        # appropriation type" on the next, with no title) -- its total row
        # names an outcome whose programs earlier sheets already gave.
        for r in rows:
            m = next((OUTCOME_TOTAL_RE.match(norm(c)) for c in r if isinstance(c, str)
                      and OUTCOME_TOTAL_RE.match(norm(c))), None)
            if m and int(m.group(1)) in prior:
                outcome_no = int(m.group(1))
                break
    if outcome_no is None:
        return None

    # 2. Optional outcome description. Falls back to a short name pulled
    # from elsewhere in the workbook (e.g. Table 1.1's resource statement)
    # when this sheet doesn't state one at all -- see extract_outcome_names.
    outcome_desc = outcome_desc_text if desc_outcome_no == outcome_no else None
    if not outcome_desc and outcome_names:
        outcome_desc = outcome_names.get(outcome_no)

    # 4. Walk rows: track current program, emit on total rows.
    records = []
    programs = {}   # number -> name (from headers)
    explicit_pnums = set()
    outcome_total_row = None
    cur = None
    if first_program_idx is None and header_idx is not None and outcome_no not in (prior or {}):
        # No program headings at all (Department of the Senate): the outcome
        # is its one program -- named as earlier editions of these PBS did.
        cur = f"{outcome_no}.1"
        programs[cur] = f"Budgeted expenses for Outcome {outcome_no}"
    past_summary_marker = False
    section, side = None, None
    lines, footnotes = [], {}
    last_program_total_idx = outcome_total_idx = None
    for i, r in enumerate(rows):
        label = next((norm(c) for c in r if c is not None and norm(c)), "")
        fm = _FOOTNOTE_ROW_RE.match(label)
        if fm and not any(to_amount(c) is not None for c in r[1:]):
            footnotes.setdefault(fm.group(1).lower(), fm.group(2).strip())
        for c in r:
            nc = norm(c)
            if OUTCOME_SUMMARY_MARKER_RE.match(nc):
                past_summary_marker = True
                break
            om = OUTCOME_TOTAL_RE.match(nc)
            if om and int(om.group(1)) == outcome_no:
                outcome_total_row = r
                outcome_total_idx = i
                break
            if past_summary_marker:
                continue
            hm = PROGRAM_HDR_RE.match(nc)
            if hm:
                cur = hm.group(1)
                if cur in explicit_pnums:
                    # The same number again: a program restructured within the
                    # year range (CSIRO's 2021-22 PBS: old "Program 1" for the
                    # estimated actual, the new one for later years). Its
                    # figures are added to the first block's (below); the
                    # current name is the later one.
                    programs[cur] = clean_program_name(hm.group(2))
                else:
                    programs.setdefault(cur, clean_program_name(hm.group(2)))
                section, side = None, None
                break
            tm = PROGRAM_TOTAL_RE.match(nc)
            tm_nonum = None if tm else (PROGRAM_TOTAL_NO_NUM_RE.match(nc) if cur is not None else None)
            if (tm or tm_nonum) and cmap:
                # Trust the tracked current program over the number embedded
                # in the total-row text: source spreadsheets occasionally
                # mislabel a total row (e.g. a stray "for program 2.5" total
                # row appearing right after a "Program 2.6:" header).
                pnum = cur if cur is not None else (tm.group(1) if tm else None)
                if pnum is None:
                    break
                repeat = pnum in explicit_pnums
                explicit_pnums.add(pnum)
                last_program_total_idx = i
                name = programs.get(pnum, programs.get(cur, None))
                for j, (fy, etype) in cmap.items():
                    amt = to_amount(r[j]) if j < len(r) else None
                    if amt is None:
                        continue
                    if repeat:
                        prev = next((rec for rec in records if rec["program_number"] == pnum
                                     and rec["fiscal_year"] == fy and rec["estimate_type"] == etype), None)
                        if prev is not None:
                            prev["amount_thousands"] += amt
                            prev["program_name"] = name
                            continue
                    records.append({
                        "program_number": pnum,
                        "program_name": name,
                        "fiscal_year": fy,
                        "estimate_type": etype,
                        "amount_thousands": amt,
                    })
                break
        else:
            # No marker, header or total in this row: inside a program block
            # it's an expense line (has amounts) or a heading (has none).
            if (cur is None or not cmap or past_summary_marker or not label or cur in explicit_pnums
                    or outcome_total_idx is not None):
                continue
            amounts = {(fy, et): to_amount(r[j]) for j, (fy, et) in cmap.items() if j < len(r)}
            if not any(v is not None for v in amounts.values()):
                if not _FOOTNOTE_ROW_RE.match(label):
                    sm = _SIDE_RE.match(label)
                    if sm:
                        side = sm.group(1).lower()
                    section = label[:120]
            elif not _LINE_TOTAL_RE.search(label):
                sm = _SIDE_RE.match(label)
                lines.append({
                    "program_number": cur, "line_no": len(lines) + 1, "line_label": label[:200],
                    "appropriation_type": appropriation_type(label) or appropriation_type(section),
                    "side": (sm.group(1).lower() if sm else side), "section_label": section,
                    "amounts": amounts,
                })

    # 5. Fallback: a single-program outcome with no explicit per-program
    # total row -- that one program's total equals the outcome total.
    if (len(programs) == 1 and cmap and outcome_total_row is not None
            and not (set(programs) & explicit_pnums)):
        pnum = next(iter(programs))
        for j, (fy, etype) in cmap.items():
            amt = to_amount(outcome_total_row[j]) if j < len(outcome_total_row) else None
            if amt is None:
                continue
            records.append({
                "program_number": pnum,
                "program_name": programs[pnum],
                "fiscal_year": fy,
                "estimate_type": etype,
                "amount_thousands": amt,
            })

    # Programs of this outcome parsed from earlier sheets (not repeated here).
    here = {rec["program_number"] for rec in records}
    prior_recs, prior_lines = (prior or {}).get(outcome_no, ([], []))
    prior_sum, prior_in = defaultdict(int), {"departmental": defaultdict(int), "corporate": defaultdict(int)}
    for rec in prior_recs:
        if rec["program_number"] not in here:
            prior_sum[(rec["fiscal_year"], rec["estimate_type"])] += rec["amount_thousands"]
    for ln in prior_lines:
        if ln["program_number"] in here:
            continue
        k = (ln["fiscal_year"], ln["estimate_type"])
        if ln["side"] == "departmental":
            prior_in["departmental"][k] += ln["amount_thousands"]
        if ln["appropriation_type"] == "payment_to_corporate_entities" and not re.match(r"less\b", ln["line_label"], re.I):
            prior_in["corporate"][k] += ln["amount_thousands"]

    # 5b. Programs whose blocks end in "Administered total" / "Departmental
    # total" rather than a program total row (NDIS Quality and Safeguards
    # Commission): each takes the sum of its lines, provided that makes the
    # programs add up to the printed outcome total in every year.
    untotalled = [pn for pn in programs if pn not in explicit_pnums]
    if cmap and outcome_total_row is not None and untotalled and len(programs) > 1:
        line_sum = defaultdict(lambda: defaultdict(int))
        for ln in lines:
            if ln["program_number"] in untotalled:
                for k, v in ln["amounts"].items():
                    line_sum[ln["program_number"]][k] += v or 0
        prog_sum = defaultdict(int, prior_sum)
        for rec in records:
            prog_sum[(rec["fiscal_year"], rec["estimate_type"])] += rec["amount_thousands"]
        ok = []
        for j, k in cmap.items():
            tot = to_amount(outcome_total_row[j]) if j < len(outcome_total_row) else None
            if tot is not None:
                ok.append(abs(tot - prog_sum[k] - sum(ls.get(k, 0) for ls in line_sum.values())) <= 2 * max(1, len(lines)))
        if ok and all(ok):
            for pn, sums in line_sum.items():
                for (fy, et), v in sums.items():
                    records.append({"program_number": pn, "program_name": programs[pn], "fiscal_year": fy,
                                    "estimate_type": et, "amount_thousands": v})
                explicit_pnums.add(pn)

    # 6. Expenses reported only at outcome level. Some agencies allocate
    # administered expenses to programs but give their own running costs
    # (DEWR, DAFF, DHDA, DVA...) or their payments to corporate entities
    # (DISR: CSIRO, ANSTO...) only in the outcome's summary block(s) below
    # the programs. Read from the last summary block: the departmental total
    # (or its departmental lines), less departmental lines already inside
    # programs; and payments to corporate entities, less those already
    # inside programs. When those explain the gap between the printed
    # outcome total and the programs -- in every year whose printed total
    # is plausible (DHDA's 2026-27 PBS prints 2027-28 Outcome 3 as $464bn,
    # a duplicated digit) -- they're recorded as "Departmental (Outcome N)"
    # (N.0, the name the measure tables use) and "Payments to corporate
    # entities (Outcome N)" (N.CE), using the summary's own amounts.
    if cmap and (records or prior_sum) and outcome_total_row is not None and outcome_total_idx is not None:
        summary = _outcome_summary(rows[(last_program_total_idx or 0) + 1:outcome_total_idx], cmap)
        in_programs = {name: defaultdict(int, vals) for name, vals in prior_in.items()}
        for ln in lines:
            for k, v in ln["amounts"].items():
                if v is None:
                    continue
                if ln["side"] == "departmental":
                    in_programs["departmental"][k] += v
                if ln["appropriation_type"] == "payment_to_corporate_entities" and not re.match(r"less\b", ln["line_label"], re.I):
                    in_programs["corporate"][k] += v
        admin_total = summary.pop("administered_total")
        parts = {name: {k: v - in_programs[name].get(k, 0) for k, v in vals.items()}
                 for name, vals in summary.items() if vals}
        prog_sum = defaultdict(int, prior_sum)
        for rec in records:
            prog_sum[(rec["fiscal_year"], rec["estimate_type"])] += rec["amount_thousands"]
        if admin_total:
            # Administered expenses the summary counts but no program total
            # includes (DVA Outcome 3: a second, untotalled block of program
            # 3.1's expenses not requiring appropriation).
            other = {k: v - (prog_sum.get(k, 0) - in_programs["departmental"].get(k, 0))
                     - parts.get("corporate", {}).get(k, 0) for k, v in admin_total.items()}
            if any(abs(v) > 2 for v in other.values()):
                parts["administered"] = other
        # A component is an amount the summary adds on top of the programs, so
        # never negative -- a negative one is a balancing artefact: the summary
        # belongs to a different table (DAFF's October 2022-23 PBS keeps the
        # former department's zeroed tables under the same outcome numbers;
        # DESE's PAES carries ARC's), or it cancels another component (DISR's
        # 2025-26 PAES programs already hold their departmental costs, so the
        # residual administered part is minus the departmental part). Take the
        # smallest set of non-negative components that explains the gap.
        parts = {name: vals for name, vals in parts.items()
                 if all(v >= -2 for v in vals.values()) and any(abs(v) > 2 for v in vals.values())}

        # A summary that leaves out one of the programs' lines (Health's
        # 2024-25 PAES: "Aged Care Act 2024" is in program 3.2's total but not
        # Outcome 3's) still confirms the components, with that line's amount
        # allowed for; check_totals reports the outcome as documents_differ.
        # Candidates are administered program lines only: a departmental or
        # corporate-payment line could stand in for the very component being
        # confirmed and let it be counted twice.
        by_label = defaultdict(lambda: defaultdict(int))
        for ln in lines:
            if ln["side"] == "departmental" or ln["appropriation_type"] == "payment_to_corporate_entities":
                continue
            for k, v in ln["amounts"].items():
                by_label[ln["line_label"]][k] += v or 0

        def explains(names):
            residual = {}
            for j, k in cmap.items():
                tot = to_amount(outcome_total_row[j]) if j < len(outcome_total_row) else None
                if tot is None or k not in prog_sum:
                    continue
                expl = sum(parts[n].get(k, 0) for n in names)
                if 0 <= tot <= 3 * max(1, abs(prog_sum[k]) + abs(expl)):
                    residual[k] = (prog_sum[k] + expl - tot, tot)
            # Rounding across lines, or the PBS's own small inconsistencies
            # (DVA's 2029-30 Outcome 1 total is $1.8m off its own lines;
            # Health's 2024-25 PAES programs exceed its administered summary
            # by $11-13m a year).
            # One year may be off by up to 1% when every other year agrees
            # (DVA's 2025-26 PAES: programs exceed the administered summary
            # by $31m in 2025-26 only).
            def ok(omitted):
                off = [abs(r - omitted.get(k, 0)) > max(2 * max(1, len(lines)), 0.0025 * abs(tot))
                       for k, (r, tot) in residual.items()]
                worst = max(abs(r - omitted.get(k, 0)) / max(1, abs(tot)) for k, (r, tot) in residual.items())
                return not any(off) or (len(off) >= 4 and sum(off) == 1 and worst <= 0.01)
            return len(residual) >= 2 and (ok({}) or any(
                any(abs(v) > 2 for v in amts.values()) and ok(amts)
                and not any(all(abs(amts.get(k, 0) - parts[n].get(k, 0)) <= 2 for k in residual) for n in names)
                for amts in by_label.values()))

        chosen = next((c for n in range(1, len(parts) + 1) for c in itertools.combinations(parts, n) if explains(c)),
                      None)
        if chosen:
            parts = {n: parts[n] for n in chosen}
            labels = {"departmental": (f"{outcome_no}.0", f"Departmental (Outcome {outcome_no})", "departmental",
                                       "departmental", f"Departmental expenses (Outcome {outcome_no} summary)"),
                      "corporate": (f"{outcome_no}.CE", f"Payments to corporate entities (Outcome {outcome_no})",
                                    "payment_to_corporate_entities", "administered",
                                    f"Payments to corporate entities (Outcome {outcome_no} summary)"),
                      "administered": (f"{outcome_no}.A", f"Administered, not allocated to programs (Outcome {outcome_no})",
                                       None, "administered",
                                       f"Administered expenses not in any program total (Outcome {outcome_no} summary)")}
            for name, vals in parts.items():
                if not any(abs(v) > 2 for v in vals.values()):
                    continue
                pnum, pname, atype, side_, line_label = labels[name]
                for (fy, et), v in vals.items():
                    records.append({"program_number": pnum, "program_name": pname, "fiscal_year": fy,
                                    "estimate_type": et, "amount_thousands": v, "outcome_level_departmental": True})
                lines.append({"program_number": pnum, "line_no": len(lines) + 1, "line_label": line_label,
                              "appropriation_type": atype, "side": side_,
                              "section_label": "Outcome totals by appropriation type", "amounts": dict(vals)})

    if lines_out is not None:
        for ln in lines:
            notes = [footnotes[m.lower()] for m in _FOOTNOTE_MARK_RE.findall(ln["line_label"])
                     if m.lower() in footnotes]
            for (fy, et), amt in ln["amounts"].items():
                if amt is None:
                    continue
                lines_out.append({k: v for k, v in ln.items() if k != "amounts"} | {
                    "footnote": " | ".join(notes) or None, "fiscal_year": fy, "estimate_type": et,
                    "amount_thousands": amt})
    return outcome_no, outcome_desc, records


# ---- Defence-style per-program cost summaries ---------------------------------
#
# Defence (and, inheriting its template, ASA and ANNPSR) never publish the
# standard "Budgeted expenses for Outcome N" table with a "Total expenses for
# Program N.M" row per program. Instead each program gets its own block:
#
#   Table 13: Cost Summary for Program 1.1 - Operations Contributing to ...
#     <header: Estimated actual / Budget / Forward estimates>
#     Employees, Suppliers, ... Depreciation ...
#     Total operating expenses          <- 2020-21 onward
#     Total expenses                    <- 2017-18 to 2019-20 (same meaning)
#     Capital expenditure ... / Income ...
#
# ASA/ANNPSR put the same block under a "Budgeted Expenses for Outcome N"
# title, introduced by a plain "Program 1.1 - <name>" line. The block's
# "Total (operating) expenses" row is the program's accrual expenses -- the
# same basis as every other agency's program total. (Since 2020-21 Defence
# nets write-down reversals into it, so these sum ~1-3% below the
# department's income statement "Total expenses", which reports reversals
# as a separate gain.) Capital purchases are deliberately not included.

COST_SUMMARY_RE = re.compile(
    r"cost\s+summary\s+for\s+(?:administered\s+)?program\s+(\d+\.\d+)\s*[-–:]?\s*(.*)", re.I | re.S)
COST_SUMMARY_PROGRAM_LINE_RE = re.compile(r"^program\s+(\d+\.\d+)\s*[-–:]\s*(.+)$", re.I)
COST_SUMMARY_TOTAL_RE = re.compile(r"^total\s+(?:operating\s+)?expenses$", re.I)
BUDGETED_EXPENSES_TITLE_RE = re.compile(r"budgeted\s+expenses\s+for\s+outcome", re.I)
# One table covering two programs ("Cost Summary for Program 2.20 Defence
# Force Superannuation Benefits and Cost Summary for Administered Program
# 2.21 ...") -- recorded under the first program, as the standard parser
# already does for the same pair.
SECOND_PROGRAM_RE = re.compile(
    r"\s+and\s+(?:cost\s+summary\s+for\s+)?(?:administered\s+)?program\s+\d+\.\d+.*$", re.I | re.S)
FOOTNOTE_SUFFIX_RE = re.compile(r"(\s*\[\w+\])+\s*$")


def _row_label(row):
    return next((norm(c) for c in row if isinstance(c, str) and norm(c)), "")


def _cost_summary_start(row, allow_program_line):
    for c in row:
        if not isinstance(c, str):
            continue
        t = norm(c)
        m = COST_SUMMARY_RE.search(t)
        if m:
            return m.group(1), m.group(2)
        if allow_program_line:
            m = COST_SUMMARY_PROGRAM_LINE_RE.match(t)
            if m:
                return m.group(1), m.group(2)
    return None


def parse_cost_summary_sheet(rows):
    """Records for every 'Cost Summary for Program N.M' block in one sheet
    (see the section comment above). A block only yields records if it has
    both a recognisable column header and a Total (operating) expenses row,
    so an unrelated table that happens to mention a program does nothing."""
    head = " ".join(norm(c) for r in rows[:4] for c in r if isinstance(c, str))
    allow_program_line = bool(BUDGETED_EXPENSES_TITLE_RE.search(head))
    starts = [(i, *s) for i, r in enumerate(rows)
              if (s := _cost_summary_start(r, allow_program_line))]
    records = []
    prev_cmap = None
    for k, (i, pnum, pname) in enumerate(starts):
        end = starts[k + 1][0] if k + 1 < len(starts) else len(rows)
        # The header sits just below the block title (Defence) or just
        # above the program line at the top of the sheet (ASA/ANNPSR).
        _, cmap = find_column_map(rows[max(0, i - 3):min(end, i + 8)])
        cmap = cmap or prev_cmap
        prev_cmap = cmap
        if not cmap:
            continue
        total = next((r for r in rows[i:end] if COST_SUMMARY_TOTAL_RE.match(_row_label(r))), None)
        if total is None:
            continue
        name = SECOND_PROGRAM_RE.sub("", norm(pname))
        name = clean_program_name(FOOTNOTE_SUFFIX_RE.sub("", name).strip(" -–:"))
        for j, (fy, etype) in cmap.items():
            amt = to_amount(total[j]) if j < len(total) else None
            if amt is None:
                continue
            records.append({
                "program_number": pnum,
                "program_name": name,
                "fiscal_year": fy,
                "estimate_type": etype,
                "amount_thousands": amt,
            })
    return records


def _split_outcome_tables(rows):
    """Split a sheet holding several outcomes' tables (FCA: Tables 2.1, 2.4,
    2.6, 2.8 on one sheet) at each title naming a new outcome number. A
    sheet with one outcome (or a repeated title for the same outcome) is
    returned whole."""
    starts, last = [], None
    for idx, r in enumerate(rows):
        m = next((OUTCOME_TITLE_RE.search(norm(c)) for c in r if isinstance(c, str)
                  and OUTCOME_TITLE_RE.search(norm(c))), None)
        if m and int(m.group(1)) != last:
            last = int(m.group(1))
            starts.append(idx)
    if len(starts) < 2:
        return [rows]
    starts[0] = 0
    return [rows[a:b] for a, b in zip(starts, starts[1:] + [len(rows)])]


def parse_workbook(path, lines_out=None):
    """Return list of records for every outcome/program in a workbook.
    lines_out, if given, receives every program's expense lines (see
    parse_outcome_sheet), tagged with outcome_number and sheet_name."""
    sheets = load_sheets(path)
    outcome_names = extract_outcome_names(sheets)
    fallback_cmap = find_workbook_column_map(sheets)
    out = []
    prior = defaultdict(lambda: ([], []))
    for name, sheet_rows in sheets.items():
      for rows in _split_outcome_tables(sheet_rows):
        sheet_lines = []
        parsed = parse_outcome_sheet(rows, sheet_name=name, outcome_names=outcome_names,
                                      fallback_cmap=fallback_cmap, lines_out=sheet_lines, prior=prior)
        if not parsed:
            continue
        outcome_no, outcome_desc, recs = parsed
        prior[outcome_no][0].extend(recs)
        prior[outcome_no][1].extend(sheet_lines)
        if lines_out is not None:
            lines_out += [ln | {"outcome_number": outcome_no, "sheet_name": name} for ln in sheet_lines]
        for rec in recs:
            rec = dict(rec)
            rec["outcome_number"] = outcome_no
            rec["outcome_description"] = outcome_desc
            rec["sheet_name"] = name
            out.append(rec)

    # Cost-summary records come after every standard one and are flagged
    # supplementary: they only fill in programs the standard outcome tables
    # didn't produce (for Defence, every departmental program -- its
    # administered ones also sit in a standard-style table). build_db.py
    # drops a supplementary record whose key is already taken, AFTER patches
    # have run -- a patch may move records to another agency first (see
    # patches/defence_2018_19_budget_asd_dha.py), changing what collides.
    desc_by_outcome = {r["outcome_number"]: r["outcome_description"] for r in out
                       if r.get("outcome_description")}
    for name, rows in sheets.items():
        for rec in parse_cost_summary_sheet(rows):
            outcome_no = int(rec["program_number"].split(".")[0])
            rec["outcome_number"] = outcome_no
            rec["outcome_description"] = (desc_by_outcome.get(outcome_no)
                                          or outcome_names.get(outcome_no))
            rec["sheet_name"] = name
            rec["supplementary"] = True
            out.append(rec)
    return out


if __name__ == "__main__":
    import sys
    for rec in parse_workbook(sys.argv[1]):
        print(rec)
