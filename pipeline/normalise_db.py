"""
Ingest step after the build_* scripts: fill the display-ready
("normalised") columns, so consumers -- the website, the MCP server,
anyone with SQLite -- read cleaned data instead of re-deriving it.
derive_db.py then builds the question-answering tables from them.

The build_* scripts store each value as the source document gives it, in
*_raw columns (portfolio_raw, agency_raw) and amount_thousands ($'000, the
unit PBS/PAES workbooks publish in). This step fills, alongside them:

  portfolio   canon_portfolio(portfolio_raw): one spelling per real
              portfolio ("PM&C", "Prime Minister & Cabinet" ->
              "Prime Minister and Cabinet"). Different eras' names stay
              distinct ("Health" vs "Health and Aged Care").
  agency      the agency's full name as that edition published it, from
              its own workbook's Table 1.1 title ("SERVICES", "SA",
              "SAUS" -> "Services Australia"). For measure rows,
              agency_match says how the raw string was resolved.
  amount_m    amount_thousands / 1000 -- $m, the unit to show people.

and builds source_documents: one row per ingested document -- bare
filename, original (official download) filename, document type, edition,
portfolio, agency.

It also resolves measure_programs.program_name/outcome_number (a measure
row only carries a program number, which is reused across years) and
removes measure_impacts rows that, once agency names are normalised, are
another workbook restating an agency's own figures (see
dedupe_measure_impacts.py for the raw-name pass this extends).

Run after build_db.py, build_measures_db.py, build_bp2_db.py,
build_agency_aliases.py and dedupe_measure_impacts.py, then run
derive_db.py. Idempotent; rerun both after any scoped rebuild of an
earlier step.
"""
import difflib
import os
import re
import sqlite3
from collections import Counter, defaultdict

from build_db import ROOT, DB_PATH, iter_files, clean_agency, budget_year
from build_bp2_db import EDITIONS as BP2_EDITIONS
from build_bp1_db import AGENCY as BP1_AGENCY, BP1_DIR, PORTFOLIO as BP1_PORTFOLIO, SOURCES as BP1_SOURCES
from portfolio_aliases import PORTFOLIO_ALIASES, canon_portfolio
from rename_source_files import original_name

# Agencies whose workbooks have no parseable Table 1.1 title, so
# agency_aliases has no formal name for them (Defence's bespoke layout,
# a few parliamentary departments). Keyed by clean_agency() short name.
# Also the fallback for agencies that only ever publish an acronym -- in
# their filename, their own Table 1.1 title and every other agency's
# Table 1.2 -- so no full name can be found in the data itself.
AGENCY_FULL_NAMES = {
    "Defence": "Department of Defence",
    "ASD": "Australian Signals Directorate",
    "DHA": "Defence Housing Australia",
    "DHOR": "Department of the House of Representatives",
    "DHoR": "Department of the House of Representatives",
    "DHR": "Department of the House of Representatives",
    "House of Reps": "Department of the House of Representatives",
    "DPS": "Department of Parliamentary Services",
    "PBO": "Parliamentary Budget Office",
    "Senate": "Department of the Senate",
    "DoS": "Department of the Senate",
    "DoSenate": "Department of the Senate",
    "the Senate": "Department of the Senate",
    "ABC": "Australian Broadcasting Corporation",
    "ACARA": "Australian Curriculum, Assessment and Reporting Authority",
    "ACIC": "Australian Criminal Intelligence Commission",
    "ACSQHC": "Australian Commission on Safety and Quality in Health Care",
    "AFP": "Australian Federal Police",
    "AG's": "Attorney-General's Department",
    "AGD": "Attorney-General's Department",
    "AHL": "Aboriginal Hostels Limited",
    "AIATSIS": "Australian Institute of Aboriginal and Torres Strait Islander Studies",
    "AITSL": "Australian Institute for Teaching and School Leadership",
    "AMSA": "Australian Maritime Safety Authority",
    "ANMM": "Australian National Maritime Museum",
    "CASA": "Civil Aviation Safety Authority",
    "NCA": "National Capital Authority",
    "ANNPSR": "Australian Naval Nuclear Power Safety Regulator",
    "ANSTO": "Australian Nuclear Science and Technology Organisation",
    "ASA": "Australian Submarine Agency",
    "ASIO": "Australian Security Intelligence Organisation",
    "AUSTRAC": "Australian Transaction Reports and Analysis Centre",
    "AUSTRADE": "Australian Trade and Investment Commission",
    "Austrade": "Australian Trade and Investment Commission",
    "CDC": "Australian Centre for Disease Control",
    "CSIRO": "Commonwealth Scientific and Industrial Research Organisation",
    "DIBP": "Department of Immigration and Border Protection",
    "DVSC": "Domestic, Family and Sexual Violence Commission",
    "Federal Court": "Federal Court of Australia",
    "ILC": "Indigenous Land Corporation",
    "NDNQFRRA": "National Drought and North Queensland Flood Response and Recovery Agency",
    "NEMA": "National Emergency Management Agency",
    "NHFB": "National Health Funding Body",
    "NOPSEMA": "National Offshore Petroleum Safety and Environmental Management Authority",
    "NPGA": "National Portrait Gallery of Australia",
    "NQLIRA": "North Queensland Livestock Industry Recovery Agency",
    "NQWIA": "North Queensland Water Infrastructure Authority",
    "NRF": "National Reconstruction Fund Corporation",
    "NRFC": "National Reconstruction Fund Corporation",
    "NEPA": "National Environmental Protection Agency",
    "National EPA": "National Environmental Protection Agency",
    "OCO": "Office of the Commonwealth Ombudsman",
    "ONA": "Office of National Assessments",
    "ONI": "Office of National Intelligence",
    "OOSGG": "Office of the Official Secretary to the Governor-General",
    "OPH": "Old Parliament House",
    "PM&C": "Department of the Prime Minister and Cabinet",
    "PMC": "Department of the Prime Minister and Cabinet",
    "SBS": "Special Broadcasting Service Corporation",
    "Veteran's": "Department of Veterans' Affairs",
}

# Raw measure-row "agency" strings that are really a row label the
# Table 1.2 parser picked up (a measure-name continuation, a payment-type
# heading, a footnote). Rows carrying one belong to the workbook's own
# agency.
_NOT_AN_AGENCY_RE = re.compile(
    r"receipt|payment|measure|reducing spending|supplementary funding|savings|expenses|revenues|"
    r"<insert|"
    r"\(\w\)\s*$|^total\b|\d{4}", re.I)


def _key(name):
    """Comparison key for agency names: case, apostrophes, dashes,
    numbering ("1. TSY"), "the", footnote markers and spacing ignored."""
    s = (name or "").replace("’", "'").replace("–", "-").replace("—", "-").lower()
    s = re.sub(r"^\(?\d+[.)]\s*", "", s.strip())
    s = re.sub(r"\(\w\)\s*$", "", s)
    s = re.sub(r"[-,/]", " ", s)
    s = re.sub(r"\bthe\b|'s\b|'", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _tidy(name):
    s = (name or "").replace("’", "'").replace("\xad", "").strip()
    s = re.sub(r"\s+", " ", s)
    return s.rstrip(" -–,;:")


# Table 1.1 titles that name no agency ("Table 1.1: The Bureau's resource
# statement", "...: Departmental resource statement") or name a sector.
_JUNK_FORMAL_RE = re.compile(
    r"^(department|departmental|office|entity|agency|bureau|library|grain|cotton|quality agency|veteran|"
    r"administered|total)$", re.I)
# Filename noise in front of / behind the agency code: "Infra 17 NPGA",
# "Communications 3 ABC", "PMC ONI", "FAT DFAT", "x DCCEEW", "ONI Data",
# "Austrade FINAL", "IPA for data.gov.au", "Home Home Affairs".
_SHORT_PREFIX_RE = re.compile(
    r"^(?:\(?\d+\)?\s+|x\s+|attorney[- ]general'?s\s*-?\s+(?!department\b)|(?:communications|infra|department of infra|home affairs|home|pmc|pm&c|dept of|fat|"
    r"agriculture|education, skills and employment|agriculture, water and the environment(?: portfolio)?)"
    r"\s+(?:\d+\s+)?)+", re.I)
_SHORT_SUFFIX_RE = re.compile(r"\s+(?:data|final|for data\.gov\.au)$", re.I)
# 2019-20 Infrastructure PAES filenames: "2019-20 4. 1920 PAES - CASA - all
# Tables CLEARED.xlsx" -> "4. 1920 CASA all CLEARED".
_SHORT_NOISE_RE = re.compile(r"^\d+\.\s*|\b(?:19|20)\d{2}\b|\ball\b|\bcleared\b", re.I)


def _core_short(short):
    s = _SHORT_NOISE_RE.sub(" ", (short or "").strip())
    s = re.sub(r"\s+", " ", s).strip()
    s = _SHORT_SUFFIX_RE.sub("", s)
    core = _SHORT_PREFIX_RE.sub("", s).strip()
    return core or s


def _clean_formal(formal, portfolio_keys):
    """A Table 1.1 formal name fit to show, or None."""
    if not formal:
        return None
    t = _tidy(formal)
    t = re.sub(r"^table\s+\d+(\.\d+)*:?\s*", "", t, flags=re.I)
    t = re.sub(r"^the\s+", "", t, flags=re.I)
    # 2021-22 Budget Attorney-General's files: "Attorney General's Comcare"
    t = re.sub(r"^attorney[- ]general'?s\s*-?\s+(?!department\b)", "", t, flags=re.I)
    t = re.sub(r"'s$", "", t).strip()
    if not t or _JUNK_FORMAL_RE.match(t) or _key(t) in portfolio_keys:
        return None
    return t


def _is_abbrev(name):
    """'NDIA', 'PM&C', 'SAus' -- not a name to show on its own."""
    words = name.split()
    return len(words) <= 1 and not re.search(r"[a-z]{4,}", name) or not re.search(r"[a-z]", name)


# ---------------------------------------------------------------------------
# source documents + agency names


def _portfolio_keys(con):
    """Keys of every portfolio name, raw or canonical -- never an agency name."""
    keys = set()
    for t in ("program_expenses", "measure_impacts", "measure_text"):
        for raw, canon in con.execute(f"SELECT DISTINCT portfolio_raw, portfolio FROM {t}"):
            keys |= {_key(raw or ""), _key(canon or canon_portfolio(raw or "") or "")}
    keys |= {_key(v) for v in PORTFOLIO_ALIASES.values()}
    keys.discard("")
    return keys


def build_source_documents(con):
    """One row per workbook/PDF actually ingested. agency is the display
    name every table uses for rows filed in that workbook."""
    con.executescript("""
    DROP TABLE IF EXISTS source_documents;
    CREATE TABLE source_documents (
        source_file        TEXT PRIMARY KEY,  -- bare filename, unique across every ingested document
        original_filename  TEXT NOT NULL,     -- name in the official download (before rename_source_files.py)
        document_type      TEXT NOT NULL,     -- 'PBS' | 'PAES' | 'Budget Paper No. 1' | 'Budget Paper No. 2' | 'MYEFO Appendix A'
        edition            TEXT NOT NULL,
        budget_year        TEXT NOT NULL,
        portfolio          TEXT,              -- canonical portfolio (NULL for whole-of-government papers)
        portfolio_raw      TEXT,              -- folder the file was filed under
        agency             TEXT,              -- full agency name (NULL for papers)
        agency_raw         TEXT               -- short name derived from the filename
    );
    """)
    portfolio_keys = _portfolio_keys(con)
    formal_by_file = {
        os.path.basename(src): _clean_formal(formal, portfolio_keys)
        for src, formal in con.execute("SELECT source_file, formal_name FROM agency_aliases")
    }
    alias_rows = con.execute(
        "SELECT budget_year, portfolio, formal_name, short_name FROM agency_aliases").fetchall()

    # Full names reachable from a short name or abbreviated formal name,
    # per canonical portfolio, with the year they were published in.
    full_names = defaultdict(list)       # (canon portfolio, key) -> [(budget_year, full name)]
    for by, port, formal, short in alias_rows:
        formal = _clean_formal(formal, portfolio_keys)
        if not formal or _is_abbrev(formal):
            continue
        for k in {_key(formal), _key(short), _key(_core_short(short))}:
            full_names[(canon_portfolio(port), k)].append((by, formal))
            full_names[(None, k)].append((by, formal))

    def fuller(name, short, port, by):
        """Nearest-year full name for an abbreviated/missing one."""
        for scope in (canon_portfolio(port), None):
            for k in (_key(name or ""), _key(short)):
                cands = full_names.get((scope, k))
                # Outside the portfolio a short name can belong to an
                # unrelated agency -- only use it when it's unambiguous.
                if cands and (scope is not None or len({n for _, n in cands}) == 1):
                    return min(cands, key=lambda c: (abs(int(c[0][:4]) - int(by[:4])), -int(c[0][:4])))[1]
        return None

    rows = []
    for edition, portfolio_raw, path, _rel in iter_files():
        name = os.path.basename(path)
        by = budget_year(edition)
        short = clean_agency(path)
        core = _core_short(short)
        agency = formal_by_file.get(name)
        if not agency or _is_abbrev(agency):
            agency = (fuller(agency, core, portfolio_raw, by)
                      or AGENCY_FULL_NAMES.get(agency or "") or AGENCY_FULL_NAMES.get(core)
                      or agency or core)
        rows.append((name, original_name(path), "PAES" if edition.endswith("MYEFO") else "PBS",
                     edition, by, canon_portfolio(portfolio_raw) or None, portfolio_raw or None,
                     agency, short))
    for edition, _url, name in BP1_SOURCES:
        path = os.path.join(BP1_DIR, name)
        rows.append((name, original_name(path), "Budget Paper No. 1", edition, budget_year(edition),
                     BP1_PORTFOLIO, BP1_PORTFOLIO, BP1_AGENCY, BP1_AGENCY))
    for pdf, edition in BP2_EDITIONS:
        rows.append((os.path.basename(pdf), original_name(pdf),
                     "MYEFO Appendix A" if edition.endswith("MYEFO") else "Budget Paper No. 2",
                     edition, budget_year(edition), None, None, None, None))
    dup = [n for n, c in Counter(r[0] for r in rows).items() if c > 1]
    if dup:
        raise SystemExit(f"source filenames not unique (run rename_source_files.py): {dup[:5]}")
    con.executemany("INSERT INTO source_documents VALUES (?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


# A bare folder name ("Health", "Industry") is ambiguous across eras, so
# canon_portfolio leaves it alone -- but within one edition it isn't: it's
# the portfolio as named at the time. {bare name: [(first edition, full
# name), ...]} in publication order; editions before the first entry keep
# the bare name.
PORTFOLIO_ERAS = {
    "Health": [("2022-23 October Budget", "Health and Aged Care"),
               ("2025-26 MYEFO", "Health, Disability and Ageing")],
    "Industry": [("2017-18 Budget", "Industry, Innovation and Science"),
                 ("2020-21 Budget", "Industry, Science, Energy and Resources"),
                 ("2022-23 October Budget", "Industry, Science and Resources")],
    "Employment": [("2022-23 October Budget", "Employment and Workplace Relations")],
    "Agriculture": [("2022-23 October Budget", "Agriculture, Fisheries and Forestry")],
}


def _edition_key(edition):
    """Publication order: March Budget, Budget, October Budget, then MYEFO."""
    by = budget_year(edition)
    rank = 0 if "March" in edition else 2 if "October" in edition else 3 if "MYEFO" in edition else 1
    return int(by[:4]), rank


def portfolio_in_force(portfolio, edition):
    era = None
    for first, name in PORTFOLIO_ERAS.get(portfolio, ()):
        if _edition_key(edition) >= _edition_key(first):
            era = name
    return era or portfolio


def normalise_portfolios(con):
    for table in ("program_expenses", "measure_impacts", "measure_programs", "measure_text"):
        raws = [r for (r,) in con.execute(f"SELECT DISTINCT portfolio_raw FROM {table}")]
        con.executemany(f"UPDATE {table} SET portfolio = ? WHERE portfolio_raw IS ?",
                        [(canon_portfolio(r) if r else None, r) for r in raws])
        cols = {c[1] for c in con.execute(f"PRAGMA table_info({table})")}
        if "edition" in cols:
            pairs = con.execute(f"SELECT DISTINCT portfolio, edition FROM {table} WHERE portfolio IN "
                                f"({','.join('?' * len(PORTFOLIO_ERAS))})", list(PORTFOLIO_ERAS)).fetchall()
            con.executemany(f"UPDATE {table} SET portfolio = ? WHERE portfolio = ? AND edition = ?",
                            [(portfolio_in_force(p, ed), p, ed) for p, ed in pairs])


_STOP = {"and", "of", "for", "on", "in", "to", "the"}


def _abbreviates(short, full):
    """True when `short` is `full` with runs of words written as their
    initials: "ARPANSA" / "Australian Radiation Protection and Nuclear
    Safety Agency", "NDIS Quality and Safeguards Commission" / "National
    Disability Insurance Scheme Quality and Safeguards Commission",
    "ACSQHC" / "Australian Commission on Safety and Quality in Health Care"
    (initials with or without the small words)."""
    d, u = _key(short).split(), _key(full).split()
    if not d or len(d) >= len(u):
        return False

    def match(i, j):
        if i == len(d):
            return j == len(u)
        if j == len(u):
            return False
        if d[i] == u[j] and match(i + 1, j + 1):
            return True
        for k in range(j + 2, len(u) + 1):
            words = u[j:k]
            if d[i] in ("".join(w[0] for w in words), "".join(w[0] for w in words if w not in _STOP)) \
                    and match(i + 1, k):
                return True
        return False

    return match(0, 0)


_AGENCY_WORD_RE = re.compile(
    r"\b(department|agency|authority|commission|commissioner|office|bureau|council|corporation|tribunal|"
    r"court|institute|centre|center|board|service|services|ombudsman|inspector|library|museum|gallery|"
    r"archives|trust|regulator|registrar|police|organisation|directorate|foundation|limited|ltd|"
    r"secretariat|parliament|senate|house of representatives|australia|treasury|comcare|csiro)\b", re.I)


# A string that reads as an agency's own name (ends in an agency noun, or
# is a Department), not a measure title that mentions one.
_AGENCY_NAME_RE = re.compile(
    r"^(?!(?:finalisation|supporting|additional|sustain|digital|motor|improving|strengthening|establish"
    r"|enhanc|funding|implement|continu|extend|reform|modernis|deliver|building|investing|boosting|securing"
    r"|expand|a |an )\w*)"
    r"(?:department of .+|.+\b(?:agency|authority|commission|commissioner|office|bureau|council|corporation"
    r"|tribunal|court|institute|centre|board|service|ombudsman|library|museum|gallery|archives|trust"
    r"|regulator|police|organisation|directorate|foundation|limited|ltd|secretariat))$", re.I)


def _name_like(raw):
    return bool(raw) and not _NOT_AN_AGENCY_RE.search(raw) and not _is_abbrev(_tidy(raw))


def normalise_agencies(con):
    """program_expenses: the workbook's own agency. Measure tables: the
    raw string resolved to a workbook's agency -- returns
    {agency_match: rows} counts plus the unresolved raw strings."""
    docs = {r[0]: list(r) for r in con.execute(
        "SELECT source_file, edition, budget_year, portfolio, agency, agency_raw FROM source_documents "
        "WHERE agency IS NOT NULL")}

    # Full names published anywhere in a portfolio -- other agencies' Table
    # 1.2 lines often spell out a name an agency's own file abbreviates.
    portfolio_keys = _portfolio_keys(con)
    pool = defaultdict(Counter)       # canon portfolio -> {full name: n}
    for src, formal in con.execute("SELECT source_file, formal_name FROM agency_aliases"):
        d = docs.get(os.path.basename(src))
        formal = _clean_formal(formal, portfolio_keys)
        if d and formal and _name_like(formal):
            pool[d[3]][formal] += 1
    for d in docs.values():
        short = _core_short(d[5])
        if _name_like(short) and _AGENCY_WORD_RE.search(short) and _key(short) not in portfolio_keys:
            pool[d[3]][short] += 1
    for table in ("measure_impacts", "measure_programs"):
        for raw, src, n in con.execute(f"SELECT agency_raw, source_file, count(*) FROM {table} GROUP BY 1, 2"):
            d = docs.get(src)
            raw = _core_short(raw)
            if d and _name_like(raw) and _AGENCY_WORD_RE.search(raw) and _key(raw) not in portfolio_keys:
                pool[d[3]][_tidy(raw)] += n
    # An agency whose own file only gives an abbreviation (or a truncated
    # "Quality Agency") gets the full name, most commonly published spelling
    # first so a one-off typo doesn't win.
    upgraded = 0
    for d in docs.values():
        short = _core_short(d[5])
        truncated = len(d[4].split()) <= 2 and not _is_abbrev(d[4])
        known = AGENCY_FULL_NAMES.get(d[4]) or AGENCY_FULL_NAMES.get(short)
        if known and (_is_abbrev(d[4]) or truncated or d[4] in AGENCY_FULL_NAMES):
            d[4] = known
            upgraded += 1
        elif _is_abbrev(d[4]) or truncated:
            full = [n for n, _ in pool[d[3]].most_common()
                    if _abbreviates(d[4], n) or _abbreviates(short, n)
                    or (truncated and _key(n).endswith(" " + _key(d[4])))]
            if full:
                d[4] = full[0]
                upgraded += 1
            elif _is_abbrev(d[4]) and AGENCY_FULL_NAMES.get(d[4]):
                d[4] = AGENCY_FULL_NAMES[d[4]]
                upgraded += 1
    # One spelling per agency: within a portfolio, names that abbreviate
    # each other or differ by a typo ("NDIS Quality and Safeguards
    # Commission" / "National Disability Insurance Scheme Quality and
    # Safeguards Commission"; "...Financial Managment") take the most
    # commonly published one. A real rename ("Department of Health" ->
    # "...and Aged Care") isn't equivalent and stays distinct.
    unified = 0
    by_port_names = defaultdict(Counter)
    for d in docs.values():
        by_port_names[d[3]][d[4]] += 1
    # Full names (3+ words) are specific enough to unify across portfolios
    # too -- an agency that moved portfolio keeps one spelling.
    by_port_names["*"] = Counter({n: c for p_, ns in by_port_names.items() for n, c in ns.items()
                                  if len(n.split()) >= 3})
    for port, names in by_port_names.items():
        parent = {n: n for n in names}

        def find(n):
            while parent[n] != n:
                n = parent[n]
            return n

        ns = list(names)
        for i, x in enumerate(ns):
            for y in ns[i + 1:]:
                kx, ky = _key(x), _key(y)
                if (kx == ky or _abbreviates(x, y) or _abbreviates(y, x)
                        or (min(len(kx), len(ky)) > 15 and difflib.SequenceMatcher(None, kx, ky).ratio() >= 0.95)):
                    parent[find(x)] = find(y)
        groups = defaultdict(list)
        for n in ns:
            groups[find(n)].append(n)
        for members in groups.values():
            best = max(members, key=lambda n: (not _is_abbrev(n), names[n], n))
            for d in docs.values():
                if (port == "*" or d[3] == port) and d[4] in members and d[4] != best:
                    d[4] = best
                    unified += 1
    con.executemany("UPDATE source_documents SET agency = ? WHERE source_file = ?",
                    [(d[4], src) for src, d in docs.items()])

    con.execute("""UPDATE program_expenses SET agency =
                   (SELECT agency FROM source_documents d WHERE d.source_file = program_expenses.source_file)""")
    # A patch can file some of a workbook's rows under another agency
    # (patches/defence_2018_19_budget_asd_dha.py) -- those keep their own.
    for raw, src in con.execute("""SELECT DISTINCT p.agency_raw, p.source_file FROM program_expenses p
                                   JOIN source_documents d ON d.source_file = p.source_file
                                   WHERE p.agency_raw != d.agency_raw""").fetchall():
        con.execute("UPDATE program_expenses SET agency = ? WHERE agency_raw = ? AND source_file = ?",
                    (AGENCY_FULL_NAMES.get(raw, raw), raw, src))

    # name key -> {edition: agency}, from every workbook's own short name
    # and Table 1.1 formal name.
    by_edition = defaultdict(dict)
    for src, formal in con.execute("SELECT source_file, formal_name FROM agency_aliases"):
        d = docs.get(os.path.basename(src))
        if d:
            by_edition[_key(formal)][d[1]] = d[4]
    by_port = defaultdict(list)       # canon portfolio -> [(edition, display, short)]
    for src, ed, by, port, agency, short in docs.values():
        by_edition[_key(short)].setdefault(ed, agency)
        by_edition[_key(agency)].setdefault(ed, agency)
        by_port[port].append((ed, agency, short))

    def year_of(ed):
        return int(ed[:4])

    def nearest(cands, edition):
        """cands: [(edition, agency)] -> the agency from the nearest edition."""
        return min(cands, key=lambda c: (abs(year_of(c[0]) - year_of(edition)), -year_of(c[0])))[1]

    def lookup(raw, port, edition):
        k = _key(raw)
        hits = by_edition.get(k)
        if hits and edition in hits:
            return hits[edition], "alias"
        same_port = by_port.get(port, [])
        same_ed = [a for e, a, sh in same_port if e == edition
                   and (_abbreviates(sh, raw) or _abbreviates(a, raw) or _abbreviates(raw, a))]
        if same_ed:
            return same_ed[0], "abbreviation"
        if hits:
            return nearest(list(hits.items()), edition), "alias_other_year"
        abbr = [(e, a) for e, a, sh in same_port
                if _abbreviates(sh, raw) or _abbreviates(a, raw) or _abbreviates(raw, a)]
        if abbr:
            return nearest(abbr, edition), "abbreviation"
        close = [(e, a) for e, a, sh in same_port
                 if difflib.SequenceMatcher(None, k, _key(a)).ratio() >= 0.93]
        if close:
            return nearest(close, edition), "close_spelling"
        return None, None

    def resolve(raw, src, edition):
        own = docs.get(src)
        port = own[3] if own else None
        k = _key(raw)
        if own and k in {_key(own[5]), _key(own[4])}:
            return own[4], "source_file"
        agency, how = lookup(raw, port, edition)
        if agency:
            return agency, how
        # "Australian Prudential Regulation Authority - supporting an
        # efficient financial system": a measure-name row; the agency leads.
        head = re.split(r"\s+[-–—]\s+", raw.strip())[0]
        if head != raw.strip():
            agency, how = lookup(head, port, edition)
            if agency:
                return agency, "name_prefix"
        if own and (_NOT_AN_AGENCY_RE.search(raw) or re.search(r"\s[-–—]\s", raw) or not k):
            return own[4], "source_file_fallback"
        if _name_like(raw) and _AGENCY_NAME_RE.search(_tidy(raw)):
            return _tidy(raw), "as_published"
        if own:
            return own[4], "source_file_fallback"
        return _tidy(raw), "unresolved"

    counts, unresolved = Counter(), Counter()
    for table in ("measure_impacts", "measure_programs"):
        updates = []
        for raw, src, ed in con.execute(f"SELECT DISTINCT agency_raw, source_file, edition FROM {table}").fetchall():
            agency, how = resolve(raw, src, ed)
            updates.append((agency, how, raw, src, ed))
            if how == "unresolved":
                unresolved[raw] += 1
        con.executemany(f"UPDATE {table} SET agency = ?, agency_match = ? "
                        "WHERE agency_raw = ? AND source_file = ? AND edition = ?", updates)
        for how, n in con.execute(f"SELECT agency_match, count(*) FROM {table} GROUP BY 1"):
            counts[(table, how)] = n
    counts[("source_documents", "upgraded_to_full_name")] = upgraded
    counts[("source_documents", "spelling_unified")] = unified
    return counts, unresolved


# ---------------------------------------------------------------------------
# measure_impacts dedupe on normalised agency names


def dedupe_impacts(con):
    """Same two rules as dedupe_measure_impacts.py, keyed on normalised
    agency names, which also catches the restatements raw-name matching
    misses (e.g. "NDIS Quality and Safeguards Commission" in DSS's file
    vs "National Disability Insurance Scheme Quality and Safeguards
    Commission" in the Commission's own)."""
    home = defaultdict(set)   # (edition, agency) -> its own workbooks
    for src, ed, agency in con.execute(
            "SELECT source_file, edition, agency FROM source_documents WHERE agency IS NOT NULL"):
        home[(ed, agency)].add(src)
    rows = con.execute("SELECT id, measure_id, edition, agency, direction, source_file, fiscal_year, "
                       "amount_thousands FROM measure_impacts").fetchall()

    reported = defaultdict(set)    # (mid, ed, dir, agency) -> {source files}
    for rid, mid, ed, ag, dr, src, fy, amt in rows:
        reported[(mid, ed, dr, ag)].add(src)
    drop = set()
    # Rule 1: the agency's own workbook reports it -> other workbooks' copies go.
    for rid, mid, ed, ag, dr, src, fy, amt in rows:
        own = home.get((ed, ag), set())
        if src not in own and own & reported[(mid, ed, dr, ag)]:
            drop.add(rid)
    # Rule 2: otherwise identical profiles in several workbooks -> keep one,
    # from the workbook naming the fewest agencies for that measure.
    profiles = defaultdict(lambda: defaultdict(dict))
    ids = defaultdict(list)
    agencies_in = defaultdict(set)
    for rid, mid, ed, ag, dr, src, fy, amt in rows:
        agencies_in[(mid, ed, src)].add(ag)
        if rid in drop:
            continue
        profiles[(mid, ed, dr, ag)][src][fy] = profiles[(mid, ed, dr, ag)][src].get(fy, 0) + amt
        ids[(mid, ed, dr, ag, src)].append(rid)
    for key, by_src in profiles.items():
        groups = defaultdict(list)
        for src, prof in by_src.items():
            if any(prof.values()):
                groups[tuple(sorted(prof.items()))].append(src)
        for srcs in groups.values():
            if len(srcs) > 1:
                keep = min(srcs, key=lambda s: (len(agencies_in[(key[0], key[1], s)]), s))
                for s in srcs:
                    if s != keep:
                        drop.update(ids[key + (s,)])
    drop = sorted(drop)
    removed = 0
    for i in range(0, len(drop), 500):
        chunk = drop[i:i + 500]
        q = ",".join("?" * len(chunk))
        removed += con.execute(f"SELECT coalesce(sum(abs(amount_thousands)),0) FROM measure_impacts "
                               f"WHERE id IN ({q})", chunk).fetchone()[0]
        con.execute(f"DELETE FROM measure_impacts WHERE id IN ({q})", chunk)
    return len(drop), removed


# ---------------------------------------------------------------------------
# measure_programs -> program names


def resolve_measure_programs(con):
    """A measure row names a program only by number, and numbers get
    reused for different programs across years, so match on the same
    budget year and (normalised) agency. "X.0" departmental rows mean
    the outcome's departmental funding as a whole."""
    lookup = {}
    for ed, by, agency, num, name, outcome in con.execute(
            "SELECT edition, budget_year, agency, program_number, program_name, outcome_number "
            "FROM program_expenses WHERE program_name IS NOT NULL ORDER BY edition"):
        lookup.setdefault((ed, agency, num), (name, outcome))
        lookup.setdefault((by, agency, num), (name, outcome))
    updates = []
    resolved = 0
    for rid, ed, agency, num, is_dept in con.execute(
            "SELECT id, edition, agency, program_number, is_departmental FROM measure_programs").fetchall():
        hit = lookup.get((ed, agency, num)) or lookup.get((budget_year(ed), agency, num))
        if hit:
            updates.append((hit[0], hit[1], rid))
            resolved += 1
        elif is_dept and num.endswith(".0"):
            o = num.split(".")[0]
            updates.append((f"Departmental (Outcome {o})", int(o) if o.isdigit() else None, rid))
            resolved += 1
        else:
            updates.append((None, None, rid))
    con.executemany("UPDATE measure_programs SET program_name = ?, outcome_number = ? WHERE id = ?", updates)
    return resolved, len(updates)


def fill_outcome_descriptions(con):
    """Most workbooks don't print the outcome statement -- it's in the PDF
    PBS -- so many outcomes have none in a given edition. Take it from the
    same agency's same-numbered outcome in the nearest edition that prints
    one, only where the two share a program (by name), so a renumbered
    outcome structure isn't given another outcome's statement. Marked
    outcome_description_source = 'other_edition', with the edition."""
    con.execute("UPDATE program_expenses SET outcome_description_source = 'published', "
                "outcome_description_edition = edition WHERE outcome_description IS NOT NULL")
    progs = defaultdict(set)
    desc = {}
    for ed, by, agency, o, name, d in con.execute(
            "SELECT DISTINCT edition, budget_year, agency, outcome_number, lower(program_name), outcome_description "
            "FROM program_expenses WHERE agency IS NOT NULL"):
        if name and not re.match(r"(departmental|payments to corporate entities|administered, not allocated)", name):
            progs[(ed, agency, o)].add(name)
        if d:
            desc[(ed, agency, o)] = (by, d)
    missing = {(ed, agency, o): by for ed, by, agency, o in con.execute(
        "SELECT DISTINCT edition, budget_year, agency, outcome_number FROM program_expenses "
        "WHERE outcome_description IS NULL AND agency IS NOT NULL")}
    updates = []
    for (ed, agency, o), by in missing.items():
        cands = [(abs(int(by[:4]) - int(dby[:4])), "MYEFO" in ed2, -int(dby[:4]), ed2, d)
                 for (ed2, ag2, o2), (dby, d) in desc.items()
                 if ag2 == agency and o2 == o and progs[(ed, agency, o)] & progs[(ed2, agency, o)]]
        if cands:
            _, _, _, ed2, d = min(cands)
            updates.append((d, ed2, ed, agency, o))
    con.executemany("UPDATE program_expenses SET outcome_description = ?, outcome_description_source = 'other_edition', "
                    "outcome_description_edition = ? WHERE edition = ? AND agency = ? AND outcome_number = ? "
                    "AND outcome_description IS NULL", updates)
    return len(updates), len(missing)


def main():
    con = sqlite3.connect(DB_PATH)
    n_docs = build_source_documents(con)
    normalise_portfolios(con)
    counts, unresolved = normalise_agencies(con)
    for table in ("program_expenses", "measure_impacts", "program_expense_lines"):
        con.execute(f"UPDATE {table} SET amount_m = amount_thousands / 1000.0")
    n_dropped, dropped_abs = dedupe_impacts(con)
    resolved, n_progs = resolve_measure_programs(con)
    n_filled, n_missing = fill_outcome_descriptions(con)
    con.commit()
    con.execute("VACUUM")
    con.close()

    print(f"source_documents        : {n_docs}")
    for (table, how), n in sorted(counts.items()):
        print(f"{table:24s}: agency_match={how} {n:,}")
    if unresolved:
        print("Unresolved agency strings:", ", ".join(f"{a!r}" for a, _ in unresolved.most_common(25)))
    print(f"measure_impacts dedupe  : {n_dropped:,} rows (${dropped_abs / 1e6:,.1f}bn gross)")
    print(f"measure_programs named  : {resolved:,} / {n_progs:,}")
    print(f"outcome descriptions    : {n_filled:,} of {n_missing:,} missing filled from another edition")


if __name__ == "__main__":
    main()
