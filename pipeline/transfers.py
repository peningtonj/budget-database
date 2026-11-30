"""
Tag expenses that are transfers between Commonwealth entities.

Summing program expenses across entities counts some money twice: once
when one entity pays it to another, and again when the receiver spends
it. The Budget's own total expenses are consolidated and count it once;
the source documents don't mark these lines consistently, so this module
identifies them, records how, and lets totals exclude them.

Three kinds (transfer_type):

  special_account_transfer    an entity credits a special account another
                              entity spends from (Treasury's Medicare
                              Guarantee Fund line -> Health's MBS/PBS).
  payment_to_corporate_entity a department funds a corporate Commonwealth
                              entity, which reports the spending itself
                              (Health -> NDIA; Infrastructure -> ABC, SBS...).
  purchase_of_services        an entity buys services from another (DVA,
                              NDIA... -> Services Australia). Recorded on the
                              receiver, from its resource statement, because
                              the buyer's cost sits inside its departmental
                              supplier expenses, not on a line of its own.

How a line is identified (method), strongest first:

  matched      the receiver's resource statement (Table 1.1) reports an
               amount received from other entities -- non-appropriation
               receipts, amounts from the portfolio department / related
               entities, funds from government -- equal to the payer's line
               in both the budget year and the year before (exact, within
               0.1% where the receipt says it's from a related entity, or as
               the dominant component of a receipt that also holds a constant
               other amount), AND independent evidence: the line names the
               receiver, is a payment to a corporate entity or a special
               account/fund, or both entities are in one portfolio.
  rule         a recurring transfer the matching misses in some editions'
               layouts (TRANSFER_RULES), or a "payments to corporate
               entities" line that names an entity in the data.
  propagated   the same line (same agency, program and label) was matched in
               another edition.

A tagged line is excluded from totals (excluded = 1) only when the receiver
is identified and reports its own expenses in the same edition -- that's
where the money is counted. Otherwise it stays in totals, tagged, so a
reader can judge. Every tag carries its evidence in words.

Run by derive_db.py (needs the normalised tables and the sheet cache).
"""
import os
import re
from collections import defaultdict

from build_db import budget_year, iter_files
from normalise_db import _abbreviates, _key
from parse_pbs import load_sheets

RESOURCE_SHEET_RE = re.compile(r"^\s*(t(able)?[\s_]*)?1\.1(?![\d.])|resource", re.I)
RECEIPT_RE = re.compile(
    r"non.appropriation receipt|amounts? (received )?from (related entit|portfolio department)"
    r"|funds from government|payments? from related entit|^total (departmental )?annual appropriations", re.I)
FROM_RELATED_RE = re.compile(r"related entit|portfolio department", re.I)
# Receiver's own record of selling services to other Commonwealth entities.
SERVICES_RECEIVED_RE = re.compile(
    r"^(total )?(revenue|receipts) received from (related|other) entities for the provision of services", re.I)
CORPORATE_PREFIX_RE = re.compile(
    r"^(payments? to corporate entit\w*|corporate commonwealth entity)\s*[-–—:]?\s*|\(\w\)|^-\s*", re.I)

# Recurring transfers that don't always show up in the receiver's
# resource statement in a matchable form. (payer agency regex, line or
# program regex, receiver agency regex, transfer_type, why)
TRANSFER_RULES = [
    (r"^Department of the Treasury$", r"medicare guarantee fund", "line",
     r"^Department of Health", "special_account_transfer",
     "Treasury credits the Medicare Guarantee Fund special account; Health pays medical and pharmaceutical "
     "benefits from it (Health's 'Medicare Guarantee Fund - medical/pharmaceutical benefits' lines)."),
    (r"^Department of (Social Services|Health)", r"^national disability insurance scheme$", "program",
     r"^National Disability Insurance Agency$", "payment_to_corporate_entity",
     "The department's NDIS program funds the National Disability Insurance Agency, which reports the "
     "participant support it pays as its own program expenses."),
]
RULE_LINE_TYPES = {"ordinary_annual_services", "payment_to_corporate_entities", "special_account", None}


def _resource_rows(path):
    """(label, section, py, by) for every row with amounts in the workbook's
    resource statement sheets."""
    out = []
    try:
        sheets = load_sheets(path)
    except Exception:  # noqa: BLE001 -- unreadable workbooks are reported by build_db
        return out
    for name, rows in sheets.items():
        if not RESOURCE_SHEET_RE.search(name):
            continue
        section = None
        for r in rows:
            label = next((" ".join(str(c).split()) for c in r if isinstance(c, str) and c.strip()), None)
            nums = [v for v in r if isinstance(v, (int, float)) and not isinstance(v, bool)]
            if not label:
                continue
            if not nums:
                section = label[:100]
                continue
            if len(nums) >= 2:
                out.append((label[:120], section, nums[0], nums[1]))
    return out


def _close(a, b, tol):
    return abs(a - b) <= max(2, tol * max(abs(a), abs(b)))


def build(con):
    con.executescript("""
    DROP TABLE IF EXISTS expense_transfers;
    CREATE TABLE expense_transfers (
        edition          TEXT NOT NULL,
        source_file      TEXT NOT NULL,   -- payer's workbook
        sheet_name       TEXT NOT NULL,
        outcome_number   INTEGER NOT NULL,
        program_number   TEXT NOT NULL,
        line_no          INTEGER NOT NULL,-- program_expense_lines line (all its fiscal years)
        payer_agency     TEXT NOT NULL,
        line_label       TEXT NOT NULL,
        transfer_type    TEXT NOT NULL,   -- special_account_transfer | payment_to_corporate_entity
        receiver_agency  TEXT,            -- NULL when the line doesn't say who receives it
        method           TEXT NOT NULL,   -- matched | rule | propagated
        confidence       TEXT NOT NULL,   -- high | medium | low
        excluded         INTEGER NOT NULL,-- 1 = left out of totals (receiver reports the spending)
        evidence         TEXT NOT NULL
    );
    DROP TABLE IF EXISTS service_receipts;
    CREATE TABLE service_receipts (
        edition          TEXT NOT NULL,
        agency           TEXT NOT NULL,   -- the entity selling services to other Commonwealth entities
        portfolio        TEXT,
        fiscal_year      TEXT NOT NULL,
        amount_m         REAL NOT NULL,   -- purchase_of_services: excluded from agency/portfolio/WoG totals
        source_file      TEXT NOT NULL,
        evidence         TEXT NOT NULL    -- the resource statement row, and who pays where it says
    );
    """)
    path_of = {os.path.basename(p): p for _, _, p, _ in iter_files()}
    docs = {r[0]: r for r in con.execute(
        "SELECT source_file, edition, agency, portfolio FROM source_documents WHERE agency IS NOT NULL")}
    reports = defaultdict(set)   # edition -> agencies with program expenses
    for ed, ag in con.execute("SELECT DISTINCT edition, agency FROM program_expenses"):
        reports[ed].add(ag)

    # Lines, with their program and payer, by edition.
    lines = defaultdict(list)
    entity_lists = {}   # source_file -> [(agency, py, by)] corporate entities the payer lists paying
    prog_names = {(s, o, p): n for s, o, p, n in con.execute(
        "SELECT DISTINCT source_file, outcome_number, program_number, program_name FROM program_expenses")}
    amounts = defaultdict(dict)   # line key -> {(fy, etype): $'000}
    for ed, src, sh, o, pn, ln, label, atype, fy, et, amt in con.execute(
            "SELECT edition, source_file, sheet_name, outcome_number, program_number, line_no, line_label, "
            "appropriation_type, fiscal_year, estimate_type, amount_thousands FROM program_expense_lines "
            "WHERE is_primary = 1"):
        key = (ed, src, sh, o, pn, ln)
        if key not in amounts and src in docs:
            lines[ed].append({"key": key, "label": label, "type": atype, "agency": docs[src][2],
                              "portfolio": docs[src][3], "program": prog_names.get((src, o, pn)), "file": src})
        amounts[key][(fy, et)] = amt

    def find_agency(text, edition):
        """An agency in this edition that a line label names."""
        t = CORPORATE_PREFIX_RE.sub("", text or "").strip(" -–")
        k = _key(t)
        if len(k) < 3:
            return None
        for ag in sorted(reports[edition]):
            if _key(ag) == k or _abbreviates(t, ag) or (len(k) > 12 and _key(ag).startswith(k)):
                return ag
        return None

    def is_subtotal(ln, edition_lines):
        """A generic 'payments to corporate entities' line that just totals
        the named corporate lines after it in the same program."""
        ed, src, sh, o, pn, no = ln["key"]
        named = [x for x in edition_lines if x["key"][:5] == (ed, src, sh, o, pn) and x["key"][5] > no
                 and x["type"] == "payment_to_corporate_entities" and find_agency(x["label"], ed)]
        if not named:
            return False
        return all(abs(sum(amounts[x["key"]].get(k, 0) for x in named) - v) <= 2
                   for k, v in amounts[ln["key"]].items())

    def split_generic(ln, ents):
        """The payer's own listed corporate entities whose payments sum to
        this line. Resource statements are on an appropriations basis and
        expense tables on an accrual basis, so the budget year must match
        (allowing $1k of rounding per entity); among the combinations that
        do, the one that also matches the year before is taken. Returns
        (entities, both_years), or None when nothing fits or the fit is
        ambiguous."""
        ed = ln["key"][0]
        by = budget_year(ed)
        prev = f"{int(by[:4]) - 1}-{by[2:4]}"
        a = amounts[ln["key"]]
        lb = a.get((by, "budget"), a.get((by, "revised_estimate")))
        lp = a.get((prev, "estimated_actual"))
        if lb is None or not ents or len(ents) > 30:
            return None
        ents = sorted({e[0]: e for e in ents}.values(), key=lambda e: -abs(e[2]))
        fits = []

        def search(i, rem, chosen):
            if len(fits) > 50:
                return
            if chosen and abs(rem) <= len(chosen):
                fits.append(list(chosen))
            for j in range(i, len(ents)):
                if ents[j][2] <= rem + len(chosen) + 1:
                    search(j + 1, rem - ents[j][2], chosen + [ents[j]])
        search(0, lb, [])
        both = [f for f in fits if lp is not None and abs(sum(e[1] for e in f) - lp) <= len(f)]
        if len(both) == 1:
            return both[0], True
        if not both and len(fits) == 1:
            return fits[0], False
        return None

    tags = {}   # line key -> tag dict (strongest method wins)
    rank = {"matched": 0, "rule": 1, "propagated": 2}

    def tag(line, ttype, receiver, method, conf, ev):
        old = tags.get(line["key"])
        if old and rank[old["method"]] <= rank[method]:
            return
        tags[line["key"]] = dict(line=line, type=ttype, receiver=receiver, method=method, confidence=conf,
                                 excluded=int(bool(receiver) and receiver in reports[line["key"][0]]),
                                 evidence=ev)

    service_rows = []
    for edition in sorted(lines):
        by = budget_year(edition)
        prev = f"{int(by[:4]) - 1}-{by[2:4]}"
        receipts = []
        for src, d in docs.items():
            if d[1] != edition or src not in path_of:
                continue
            ents = entity_lists.setdefault(src, [])
            for label, section, py, bv in _resource_rows(path_of[src]):
                if section and re.search(r"corporate entit", section, re.I) and not re.match(r"total|less", label, re.I):
                    ag = find_agency(label, edition)
                    if ag:
                        ents.append((ag, py, bv))
                if SERVICES_RECEIVED_RE.search(label):
                    service_rows.append((edition, d[2], d[3], label, section, py, bv, src, by, prev))
                elif RECEIPT_RE.search(label) and abs(bv) >= 1000:
                    receipts.append({"agency": d[2], "portfolio": d[3], "label": label, "py": py, "by": bv, "file": src})

        # matched -- Budget editions only: their resource statements are the
        # estimated actual and the budget year, which line up with the lines.
        if not edition.endswith("MYEFO"):
            for ln in lines[edition]:
                a = amounts[ln["key"]]
                lb, lp = a.get((by, "budget")), a.get((prev, "estimated_actual"))
                if lb is None or lp is None or abs(lb) < 1000:
                    continue
                for rc in receipts:
                    if rc["agency"] == ln["agency"]:
                        continue
                    tol = 0.001 if FROM_RELATED_RE.search(rc["label"]) else 0
                    how = None
                    if _close(lb, rc["by"], tol) and _close(lp, rc["py"], tol):
                        how = ("exact" if _close(lb, rc["by"], 0) and _close(lp, rc["py"], 0) else "within 0.1%")
                    elif ("non-appropriation" in rc["label"].lower() and 0.98 * rc["by"] <= lb < rc["by"]
                          and abs((rc["by"] - lb) - (rc["py"] - lp)) <= 2):
                        how = f"dominant component (receipt = line + ${(rc['by'] - lb) / 1000:,.1f}m in both years)"
                    if not how:
                        continue
                    text = f"{ln['label']} {ln['type'] or ''}".lower()
                    ev = []
                    named = find_agency(ln["label"], edition)
                    if named == rc["agency"]:
                        ev.append("the line names the receiver")
                    if ln["type"] == "payment_to_corporate_entities" or "corporate entit" in text:
                        ev.append("it is a payment to a corporate entity")
                    if ((ln["type"] == "special_account" or re.search(r"\bfund\b", text))
                            and "non-appropriation" in rc["label"].lower()
                            and (abs(lb) >= 1_000_000 or named == rc["agency"])):
                        # Small special-account amounts coincide across agencies too
                        # often to count without the receiver being named.
                        ev.append("a special account/fund line against non-appropriation receipts")
                    same_port = ln["portfolio"] == rc["portfolio"]
                    if FROM_RELATED_RE.search(rc["label"]) and same_port:
                        ev.append("the receipt is from the portfolio department / related entities, same portfolio")
                    if how.startswith("dominant") and not (same_port or abs(lb) >= 1_000_000 or named == rc["agency"]):
                        ev = []
                    if not ev:
                        continue
                    ttype = ("special_account_transfer" if "non-appropriation" in rc["label"].lower()
                             else "payment_to_corporate_entity")
                    tag(ln, ttype, rc["agency"], "matched", "high",
                        f"{rc['agency']}'s resource statement ({rc['file']}) reports '{rc['label']}' of "
                        f"${rc['by'] / 1000:,.1f}m ({by}) and ${rc['py'] / 1000:,.1f}m ({prev}); this line is "
                        f"{how}. Also: {'; '.join(ev)}.")

        # rule -- recurring transfers, and corporate payments that name an entity
        for ln in lines[edition]:
            for payer_re, what_re, where, recv_re, ttype, why in TRANSFER_RULES:
                subject = ln["label"] if where == "line" else (ln["program"] or "")
                if (re.search(payer_re, ln["agency"]) and re.search(what_re, subject, re.I)
                        and (where == "line" or ln["type"] in RULE_LINE_TYPES)):
                    receiver = next((ag for ag in sorted(reports[edition]) if re.search(recv_re, ag)), None)
                    tag(ln, ttype, receiver, "rule", "high", why)
            if ln["type"] == "payment_to_corporate_entities" and not re.match(r"less\b", ln["label"], re.I):
                receiver = find_agency(ln["label"], edition)
                if not receiver and is_subtotal(ln, lines[edition]):
                    continue
                if not receiver:
                    split = split_generic(ln, entity_lists.get(ln["file"], []))
                    if split:
                        split, both = split
                        names = [ag for ag, _, _ in split]
                        t_ok = all(n in reports[edition] for n in names)
                        tags[ln["key"]] = dict(
                            line=ln, type="payment_to_corporate_entity", receiver="; ".join(names), method="rule",
                            confidence="high" if both else "medium", excluded=int(t_ok),
                            evidence=(f"a 'payments to corporate entities' line equal to the sum of the payer's own "
                                      f"listed payments to {', '.join(names)} (its resource statement) in the budget "
                                      f"year{' and the year before' if both else ' (the only combination that fits; the year before differs, as resource statements are on an appropriations basis)'}"
                                      + ("" if t_ok else "; not all of them report expenses in this edition, so "
                                                         "it's kept in totals")))
                        continue
                ents = entity_lists.get(ln["file"], [])
                if not receiver and ents and all(e[0] in reports[edition] for e in ents):
                    lb = max((v for (fy, et), v in amounts[ln["key"]].items() if fy == budget_year(edition)), default=0)
                    if 0 < lb <= sum(e[2] for e in ents) + 2:
                        names = sorted({e[0] for e in ents})
                        tags[ln["key"]] = dict(
                            line=ln, type="payment_to_corporate_entity", receiver="one or more of: " + "; ".join(names),
                            method="rule", confidence="medium", excluded=1,
                            evidence=("a 'payments to corporate entities' line that doesn't name the entity and doesn't "
                                      "equal any combination of the payer's listed corporate payments (they're on an "
                                      "appropriations basis), but every corporate entity the payer lists reports its own "
                                      "expenses in this edition, so the money is counted where it's spent"))
                        continue
                if receiver and receiver != ln["agency"]:
                    tag(ln, "payment_to_corporate_entity", receiver, "rule", "high",
                        f"a 'payments to corporate entities' line naming {receiver}, which reports its own "
                        f"expenses in this edition")
                elif ln["key"] not in tags:
                    tag(ln, "payment_to_corporate_entity", None, "rule", "low",
                        "a 'payments to corporate entities' line that doesn't name the entity; kept in totals "
                        "because the receiver (and so whether its spending is counted elsewhere) is unknown")

    # propagated -- the same line in other editions
    best = {}
    for k, t in tags.items():
        if t["method"] == "matched":
            ln = t["line"]
            best.setdefault((ln["agency"], ln["program"], ln["label"]), t)
    for edition, lns in lines.items():
        for ln in lns:
            t = best.get((ln["agency"], ln["program"], ln["label"]))
            if t and ln["key"] not in tags:
                receiver = t["receiver"] if t["receiver"] in reports[edition] else None
                tag(ln, t["type"], receiver, "propagated", "medium",
                    f"the same line ({ln['agency']}, {ln['program']}, '{ln['label']}') was matched in "
                    f"{t['line']['key'][0]}: {t['evidence']}")

    con.executemany("INSERT INTO expense_transfers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
        (*k, t["line"]["agency"], t["line"]["label"], t["type"], t["receiver"], t["method"], t["confidence"],
         t["excluded"], t["evidence"]) for k, t in tags.items()])

    rows = []
    for edition, ag, port, label, section, py, bv, src, by, prev in service_rows:
        ev = f"{ag}'s resource statement ({src}): '{label}'"
        for fy, v in ((prev, py), (by, bv)):
            if v:
                rows.append((edition, ag, port, fy, v / 1000, src, ev))
    con.executemany("INSERT INTO service_receipts VALUES (?,?,?,?,?,?,?)", rows)

    # Lines carry their tag for every fiscal year.
    for col in ("transfer_type", "transfer_receiver", "transfer_excluded"):
        if col not in {r[1] for r in con.execute("PRAGMA table_info(program_expense_lines)")}:
            con.execute(f"ALTER TABLE program_expense_lines ADD COLUMN {col} {'INTEGER' if col.endswith('excluded') else 'TEXT'}")
    con.execute("UPDATE program_expense_lines SET transfer_type = NULL, transfer_receiver = NULL, transfer_excluded = NULL")
    con.executemany("""UPDATE program_expense_lines SET transfer_type = ?, transfer_receiver = ?, transfer_excluded = ?
                       WHERE edition = ? AND source_file = ? AND sheet_name = ? AND outcome_number = ?
                         AND program_number = ? AND line_no = ?""",
                    [(t["type"], t["receiver"], t["excluded"], *k) for k, t in tags.items()])
    by_method = defaultdict(int)
    for t in tags.values():
        by_method[(t["type"], t["method"], t["excluded"])] += 1
    return dict(by_method), len(rows)
