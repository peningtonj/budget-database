"""
Derived tables for answering questions, built from the normalised tables
(run after normalise_db.py). Everything here is deterministic and rebuilt
from scratch each run.

  editions                 every edition in publication order (edition
                           strings don't sort chronologically: "2022-23
                           MYEFO" < "2022-23 March Budget").
  deflators                GDP deflator index per fiscal year, for real-
                           terms figures (moved here from the website's
                           inflation.svelte.js -- keep the two in sync).
  programs                 one row per real program. Program names drift
                           (case, punctuation, "&"/"and") and programs move
                           portfolio in machinery-of-government changes;
                           each such family gets one program_id, written
                           back to program_expenses.program_id and
                           measure_programs.program_id.
  program_units            each program stream exactly as published
                           (name, portfolio, agency) and its edition range.
  program_links            how units relate, with confidence and evidence:
                           name variants, moves and renames (merged into
                           one program by default); same-named programs run
                           side by side, curated and candidate successors
                           (linked, not merged -- combine on purpose).
  program_estimates        each edition's own figures for each program and
                           fiscal year -- "what did each round say".
  program_expense_series   one figure per program and fiscal year, the most
                           authoritative available (series.stitch_series).
  measure_relations        a measure's write-up citing an earlier measure
                           ("builds on the 2023-24 MYEFO measure titled X"),
                           resolved to that measure.
  measure_summary          one row per measure per edition (see
                           build_measure_summary), with its kind
                           (extension, additional funding, saving...) and
                           lineage -- the chain of measures it belongs to.
  schema_guide             which column to show, which is raw.
"""
import hashlib
import re
import sqlite3
from collections import Counter, defaultdict

from build_db import DB_PATH, budget_year
from deflators import CURRENT_FY, DEFLATOR_INDEX
from related_programs import RELATED_PROGRAM_GROUPS
from series import LATEST_BUDGET_EDITION, stitch_series
from transfers import build as build_transfers

# ---------------------------------------------------------------------------
# editions


def edition_order(edition):
    """Publication order: within a budget year the Budget (May; 2022-23's
    March then October) comes before MYEFO (December) / PAES (February)."""
    by = budget_year(edition)
    sub = 2 if edition.endswith("MYEFO") else 1 if "October" in edition else 0
    return (int(by[:4]), sub)


def published(edition):
    """Approximate publication month. Budgets are in May (2022-23: March and
    October); MYEFO in December, except 2022-23's, which is only the
    February 2023 PAES."""
    y = int(edition[:4])
    if edition == "2022-23 MYEFO":
        return "2023-02"
    if edition.endswith("MYEFO"):
        return f"{y}-12"
    if "March" in edition:
        return f"{y}-03"
    if "October" in edition:
        return f"{y}-10"
    return f"{y}-05"


def build_editions(con):
    con.executescript("""
    DROP TABLE IF EXISTS editions;
    CREATE TABLE editions (
        edition          TEXT PRIMARY KEY,  -- '2026-27 Budget', '2025-26 MYEFO', '2022-23 October Budget'
        budget_year      TEXT NOT NULL,
        kind             TEXT NOT NULL,     -- Budget | MYEFO
        seq              INTEGER NOT NULL,  -- publication order, 1 = earliest; ORDER BY this, not edition
        published        TEXT NOT NULL,     -- approximate publication month, YYYY-MM
        is_latest        INTEGER NOT NULL,  -- 1 = the most recent round (Budget or MYEFO) ingested
        is_latest_budget INTEGER NOT NULL,
        has_program_expenses INTEGER NOT NULL,  -- PBS/PAES program tables ingested
        has_measure_figures  INTEGER NOT NULL,  -- PBS/PAES Table 1.2 (measure_impacts) ingested
        has_measure_text     INTEGER NOT NULL   -- Budget Paper No. 2 / MYEFO Appendix A ingested
    );
    """)
    sets = {t: {e for (e,) in con.execute(f"SELECT DISTINCT edition FROM {t}")}
            for t in ("program_expenses", "measure_impacts", "measure_text")}
    eds = sorted(set().union(*sets.values()), key=edition_order)
    con.executemany("INSERT INTO editions VALUES (?,?,?,?,?,?,?,?,?,?)", [
        (e, budget_year(e), "MYEFO" if e.endswith("MYEFO") else "Budget", i + 1, published(e),
         int(i == len(eds) - 1), int(e == LATEST_BUDGET_EDITION), int(e in sets["program_expenses"]),
         int(e in sets["measure_impacts"]), int(e in sets["measure_text"]))
        for i, e in enumerate(eds)])
    return {e: i + 1 for i, e in enumerate(eds)}


def build_deflators(con):
    con.executescript("""
    DROP TABLE IF EXISTS deflators;
    CREATE TABLE deflators (
        fiscal_year  TEXT PRIMARY KEY,
        gdp_deflator REAL NOT NULL,   -- index; real $ in base year = nominal * base / this
        is_base_year INTEGER NOT NULL -- 1 for the year real-terms figures are expressed in
    );
    """)
    con.executemany("INSERT INTO deflators VALUES (?,?,?)",
                    [(fy, v, int(fy == CURRENT_FY)) for fy, v in DEFLATOR_INDEX.items()])


# ---------------------------------------------------------------------------
# program identity
#
# A "unit" is one program stream exactly as published: a (program name,
# portfolio, agency) triple, across every edition that reports it. Units
# are linked when the evidence says they're the same program -- a name
# variant, a move between portfolios or departments, a rename -- and a
# program is a set of units joined by high-confidence links. Everything
# else (two agencies each running a same-named program, a hand-checked
# successor, a possible successor) is recorded as a link but not merged,
# so a reader -- or an LLM -- can see the evidence and combine on purpose.

# Labels several agencies each use for their own, unrelated programs.
_GENERIC_RE = re.compile(r"^(program support|other administered|departmental|administered|"
                         r"cross[- ]outcome|corporate|enabling services)", re.I)
_NAME_STOP = {"and", "the", "of", "for", "to", "in", "a", "an", "on", "with", "program", "programs"}


def fold(name):
    """Name key that ignores case, punctuation, '&' vs 'and', 'programme'."""
    s = name.lower().replace("’", "'").replace("&", " and ")
    s = re.sub(r"\bprogramme\b", "program", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _stems(name):
    return {w[:5] for w in fold(name).split() if w not in _NAME_STOP}


def name_similarity(a, b):
    """Word overlap on crude stems: 'Reducing ... emissions' ~ 'Reduce ... emissions'."""
    sa, sb = _stems(a), _stems(b)
    return len(sa & sb) / len(sa | sb) if sa and sb else 0.0


def _pid(*parts):
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:8]


def _overlap_kind(a, b):
    """How two units' edition sets relate: 'concurrent' when both still
    forecast non-zero amounts (budget year or forward years) in two or
    more of the same editions -- side by side, not a handover; else
    'sequential' -- one ends where the other begins, overlapping only
    where the old portfolio restates past figures (sometimes for several
    editions, e.g. Transport Security after the December 2017 move to Home
    Affairs) -- or 'gap' when one starts well after the other ends."""
    ea, eb = a["eds"], b["eds"]
    shared = ea & eb
    both_forecast = {e for e in shared if e in a["forecasts"] and e in b["forecasts"]}
    if len(both_forecast) >= 2:
        return "concurrent", shared
    if shared:
        first, second = sorted((a, b), key=lambda u: (min(u["eds"]), max(u["eds"])))
        inner = len(first["eds"]) <= 2 or len(second["eds"]) <= 2
        if max(first["eds"]) <= max(second["eds"]) or inner:
            return "sequential", shared
        return "concurrent", shared
    gap = max(min(ea), min(eb)) - min(max(ea), max(eb)) - 1
    return ("sequential" if gap <= 2 else "gap"), shared


def build_programs(con, seq):
    con.executescript("""
    DROP TABLE IF EXISTS program_units;
    CREATE TABLE program_units (
        unit_id         TEXT PRIMARY KEY,  -- one stream as published: (program_name, portfolio, agency)
        program_id      TEXT NOT NULL,     -- the program it's part of (programs.program_id)
        program_name    TEXT NOT NULL,     -- exactly as published
        portfolio       TEXT NOT NULL,
        agency          TEXT,
        first_edition   TEXT NOT NULL,
        last_edition    TEXT NOT NULL,
        n_editions      INTEGER NOT NULL,
        first_fiscal_year TEXT,
        last_fiscal_year  TEXT
    );
    DROP TABLE IF EXISTS program_links;
    CREATE TABLE program_links (
        unit_id          TEXT NOT NULL,
        other_unit_id    TEXT NOT NULL,
        program_id       TEXT NOT NULL,
        other_program_id TEXT NOT NULL,
        link_type        TEXT NOT NULL,  -- name_variant | moved | renamed (merged when high confidence);
                                         -- concurrent_same_name | curated_successor | candidate_successor
        merged           INTEGER NOT NULL, -- 1 = combined into one program by default
        confidence       TEXT NOT NULL,  -- high | medium | low
        evidence         TEXT NOT NULL   -- why, in words
    );
    DROP TABLE IF EXISTS program_relations;
    """)
    for t in ("program_expenses", "measure_programs"):
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({t})")}
        if "program_id" not in cols:
            con.execute(f"ALTER TABLE {t} ADD COLUMN program_id TEXT")
            con.execute(f"CREATE INDEX idx_{t}_program_id ON {t}(program_id)")

    rows = con.execute("""SELECT program_name, portfolio, agency, edition, outcome_number, program_number,
                                 min(fiscal_year), max(fiscal_year)
                          FROM program_expenses WHERE program_name IS NOT NULL AND portfolio IS NOT NULL
                          GROUP BY 1, 2, 3, 4""").fetchall()
    units = {}
    for name, port, agency, ed, onum, pnum, fy_lo, fy_hi in rows:
        key = (name, port, agency)
        u = units.setdefault(key, {"key": key, "uid": _pid(name, port, agency or ""), "eds": set(),
                                   "by_ed": {}, "fy_lo": fy_lo, "fy_hi": fy_hi})
        u["eds"].add(seq[ed])
        u.setdefault("forecasts", set())
        u["by_ed"][seq[ed]] = (onum, pnum)
        u["fy_lo"], u["fy_hi"] = min(u["fy_lo"], fy_lo), max(u["fy_hi"], fy_hi)
    ed_name = {v: k for k, v in seq.items()}
    # $m by (unit, edition, fiscal year), for amount continuity between a
    # program that ends and one that begins.
    amounts = defaultdict(dict)   # (unit key, edition seq) -> {fiscal year: $m}
    for name, port, agency, ed, fy, amt in con.execute(
            "SELECT program_name, portfolio, agency, edition, fiscal_year, sum(amount_m) FROM program_expenses "
            "WHERE program_name IS NOT NULL AND portfolio IS NOT NULL GROUP BY 1, 2, 3, 4, 5"):
        amounts[((name, port, agency), seq[ed])][fy] = amt
    for name, port, agency, ed in con.execute(
            "SELECT DISTINCT program_name, portfolio, agency, edition FROM program_expenses "
            "WHERE program_name IS NOT NULL AND portfolio IS NOT NULL "
            "AND estimate_type IN ('budget', 'forward_estimate') AND amount_thousands != 0"):
        units[(name, port, agency)]["forecasts"].add(seq[ed])

    links = []   # (unit a, unit b, type, merged, confidence, evidence)
    agency_eds = defaultdict(set)    # agency -> editions it reports anything in
    for u in units.values():
        agency_eds[u["key"][2]] |= u["eds"]

    def continuity(a, b):
        """How alike a's last edition's figures and b's first edition's are,
        over the fiscal years both cover: (0..1, n years), or (None, 0)."""
        fa = amounts.get((a["key"], max(a["eds"])), {})
        fb = amounts.get((b["key"], min(b["eds"])), {})
        pairs = [(fa[fy], fb[fy]) for fy in fa if fy in fb]
        if not pairs:
            return None, 0
        sa_, sb_ = sum(abs(x) for x, _ in pairs), sum(abs(y) for _, y in pairs)
        return (1 - abs(sa_ - sb_) / max(sa_, sb_) if max(sa_, sb_) else 1.0), len(pairs)

    def span(u):
        lo, hi = ed_name[min(u["eds"])], ed_name[max(u["eds"])]
        return lo if lo == hi else f"{lo} to {hi}"

    def describe(a, b):
        (na, pa, aa), (nb, pb, ab) = a["key"], b["key"]
        bits = []
        if pa != pb:
            bits.append(f"portfolio {pa} -> {pb}")
        if aa != ab:
            bits.append(f"agency {aa} -> {ab}")
        if na != nb:
            bits.append(f"name '{na}' -> '{nb}'")
        return "; ".join(bits)

    # Same name (after folding): one program unless reported side by side.
    by_fold = defaultdict(list)
    for u in units.values():
        by_fold[fold(u["key"][0])].append(u)
    for k, us in by_fold.items():
        generic = bool(_GENERIC_RE.match(k))
        us.sort(key=lambda u: (min(u["eds"]), max(u["eds"])))
        for i, a in enumerate(us):
            for b in us[i + 1:]:
                same_place = a["key"][1:] == b["key"][1:]
                if generic and not same_place:
                    continue           # every agency's own "Program Support" -- unrelated
                kind, shared = _overlap_kind(a, b)
                first, second = sorted((a, b), key=lambda u: min(u["eds"]))
                if kind == "concurrent":
                    links.append((a, b, "concurrent_same_name", 0, "high",
                                  f"{describe(first, second)}: both forecast spending in the same editions "
                                  f"({ed_name[min(shared)]} to {ed_name[max(shared)]}) -- separate programs "
                                  f"that share a name; sum them for the combined total"))
                elif kind == "sequential":
                    t = "name_variant" if same_place else "moved"
                    at = (f", both reported in {', '.join(ed_name[e] for e in sorted(shared))} (handover)"
                          if shared else "")
                    ev = f"{describe(first, second)}: reported {span(first)}, then {span(second)}{at}"
                    # A different agency picking up the same name while the
                    # old agency carries on reporting other programs could be
                    # a second agency's own share starting as another's ends
                    # (the submarine program) -- then the amounts must carry
                    # on. An agency that was renamed or abolished stops
                    # reporting, which is evidence enough of a move.
                    old_agency = first["key"][2]
                    if (t == "moved" and old_agency != second["key"][2]
                            and max(agency_eds.get(old_agency, {0})) > max(first["eds"]) + 1):
                        close, n = continuity(first, second)
                        ev += f"; amounts {close:.0%} alike over {n} shared years" if n else "; no shared years"
                        if close is None or close < 0.5:
                            links.append((first, second, "candidate_successor", 0, "medium", ev))
                            continue
                    links.append((first, second, t, 1, "high", ev))
                else:
                    links.append((first, second, "candidate_successor", 0, "medium",
                                  f"same name, {describe(first, second)}, but reported again only after a gap "
                                  f"({ed_name[max(first['eds'])]} -> {ed_name[min(second['eds'])]})"))

    # Different names: a program that ends, and one that starts in the same
    # agency or portfolio from just after the old one's first edition up to
    # two editions after its last -- the new name can appear before the old
    # one's last appearance (DCCEEW's Budget workbooks said "Reduce
    # Australia's greenhouse gas emissions" from 2023-24 while its PAES
    # still said "Reducing ..."). Strong evidence (same agency, outcome and
    # program number, similar name, not forecasting side by side) -> a
    # rename, merged; weaker -> a candidate successor for a reader to judge.
    first_seq = min(seq.values())
    last_seq = max(seq.values())
    starts = defaultdict(list)
    for u in units.values():
        if min(u["eds"]) > first_seq:
            starts[min(u["eds"])].append(u)
    # Units already carried on by a merged link to a unit that runs later.
    continues = {x["uid"] if max(x["eds"]) < max(y["eds"]) else y["uid"]
                 for x, y, t, m, *_ in links if m and max(x["eds"]) != max(y["eds"])}
    for a in units.values():
        end = max(a["eds"])
        if end >= last_seq or a["uid"] in continues:
            continue
        cands = []
        for s0 in range(min(a["eds"]) + 1, end + 3):
            for b in starts.get(s0, []):
                if b is a or fold(b["key"][0]) == fold(a["key"][0]) or max(b["eds"]) <= end:
                    continue
                if _overlap_kind(a, b)[0] == "concurrent":
                    continue
                if b["key"][2] != a["key"][2] and b["key"][1] != a["key"][1]:
                    continue
                sim = name_similarity(a["key"][0], b["key"][0])
                oa, na_ = a["by_ed"][end]
                ob, nb_ = b["by_ed"][min(b["eds"])]
                same_outcome, same_number = oa == ob, na_ == nb_
                same_agency = a["key"][2] == b["key"][2]
                # amount continuity: what a's last edition forecast vs what b first reported, same years
                close, n_pairs = continuity(a, b)
                close = close or 0.0
                score = 0.45 * sim + 0.2 * same_outcome + 0.15 * same_number + 0.2 * close
                ev = (f"{describe(a, b)}: reported {span(a)}, then {span(b)}; name similarity "
                      f"{sim:.2f}; outcome {'same' if same_outcome else 'different'}; program number "
                      f"{'same' if same_number else 'different'}"
                      + (f"; amounts {close:.0%} alike over {n_pairs} shared years" if n_pairs else ""))
                # A dissimilar new name is still a rename when everything else
                # carries straight on: next round, same number, and the same
                # money ("Commonwealth Grant Scheme" -> "Core Commonwealth
                # Funding for Teaching and Learning in Higher Education", 2.1,
                # 2024-25: $8,033m then $8,039m).
                # Not for a catch-all ("Other Administered"), whose number a
                # specific program can take over by coincidence.
                straight_on = (s0 == end + 1 and n_pairs >= 2 and close >= 0.9
                               and not any(re.match(r"(other|miscellaneous)\b", x["key"][0], re.I) for x in (a, b)))
                if same_agency and same_outcome and same_number and (sim >= 0.5 or straight_on):
                    cands.append((2, score, (a, b, "renamed", 1, "high", ev)))
                elif score >= 0.45 and sim >= 0.25:
                    cands.append((1, score, (a, b, "candidate_successor", 0,
                                             "medium" if score >= 0.6 else "low", ev)))
        cands.sort(key=lambda c: (c[0], c[1]), reverse=True)
        if cands and cands[0][0] == 2:
            links.append(cands[0][2])
            cands = cands[1:]
        links += [c[2] for c in cands[:3] if c[0] == 1]

    # Programs: units joined by merged links.
    parent = {u["uid"]: u["uid"] for u in units.values()}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    # Join in order of confidence, never putting two units that forecast
    # side by side into one program -- a chain of moves and renames could
    # otherwise connect separate programs (the submarine program's
    # agencies) indirectly.
    comp = {u["uid"]: [u] for u in units.values()}
    order = {"name_variant": 0, "moved": 1, "renamed": 2}
    for i, (a, b, t, merged, conf, ev) in sorted(enumerate(links), key=lambda x: order.get(x[1][2], 9)):
        if not merged:
            continue
        ra, rb = find(a["uid"]), find(b["uid"])
        if ra == rb:
            continue
        if any(_overlap_kind(x, y)[0] == "concurrent" for x in comp[ra] for y in comp[rb]):
            links[i] = (a, b, t, 0, "medium", ev + " -- not merged: it would join programs reported side by side")
            continue
        parent[ra] = rb
        comp[rb] += comp.pop(ra)
    members = defaultdict(list)
    for u in units.values():
        members[find(u["uid"])].append(u)
    pid_of_unit = {}
    for ms in members.values():
        earliest = min(ms, key=lambda u: (min(u["eds"]), u["uid"]))
        n, p, a = earliest["key"]
        pid = _pid(fold(n), p, a or "")
        for u in ms:
            pid_of_unit[u["uid"]] = pid

    # Curated successors (related_programs.py), linked not merged.
    by_name_port = defaultdict(list)
    for u in units.values():
        by_name_port[(u["key"][0], u["key"][1])].append(u)
    for g in RELATED_PROGRAM_GROUPS:
        group = [us[0] for m in g["programs"] for us in [by_name_port.get((m["program_name"], m["portfolio"]))] if us]
        group.sort(key=lambda u: min(u["eds"]))
        for a, b in zip(group, group[1:]):
            if pid_of_unit[a["uid"]] != pid_of_unit[b["uid"]]:
                links.append((a, b, "curated_successor", 0, "high", g["note"]))

    # A non-merged link inside one program says nothing new.
    links = [lk for lk in links if lk[3] or pid_of_unit[lk[0]["uid"]] != pid_of_unit[lk[1]["uid"]]]
    con.executemany("INSERT INTO program_units VALUES (?,?,?,?,?,?,?,?,?,?)", [
        (u["uid"], pid_of_unit[u["uid"]], *u["key"], ed_name[min(u["eds"])], ed_name[max(u["eds"])],
         len(u["eds"]), u["fy_lo"], u["fy_hi"]) for u in units.values()])
    con.executemany("INSERT INTO program_links VALUES (?,?,?,?,?,?,?,?)", [
        (a["uid"], b["uid"], pid_of_unit[a["uid"]], pid_of_unit[b["uid"]], t, m, c, ev)
        for a, b, t, m, c, ev in links])
    con.executemany("UPDATE program_expenses SET program_id = ? "
                    "WHERE program_name = ? AND portfolio = ? AND agency IS ?",
                    [(pid_of_unit[u["uid"]], *u["key"]) for u in units.values()])
    # measure_programs: the unit with the same name/portfolio/agency; else
    # the one program that name/portfolio belongs to.
    by_np = defaultdict(set)
    for u in units.values():
        by_np[u["key"][:2]].add(pid_of_unit[u["uid"]])
    updates = []
    for n, p, a in con.execute("SELECT DISTINCT program_name, portfolio, agency FROM measure_programs "
                               "WHERE program_name IS NOT NULL").fetchall():
        u = units.get((n, p, a))
        pid = pid_of_unit[u["uid"]] if u else (next(iter(by_np[(n, p)])) if len(by_np.get((n, p), ())) == 1
                                                else None)
        if pid:
            updates.append((pid, n, p, a))
    con.executemany("UPDATE measure_programs SET program_id = ? "
                    "WHERE program_name = ? AND portfolio = ? AND agency IS ?", updates)

    con.executescript("""
    DROP TABLE IF EXISTS programs;
    CREATE TABLE programs (
        program_id      TEXT PRIMARY KEY,  -- stable across rebuilds (hash of its earliest unit)
        program_name    TEXT NOT NULL,     -- most recent name -- show this
        portfolio       TEXT NOT NULL,     -- most recent portfolio
        agency          TEXT,              -- most recent agency
        outcome_number  INTEGER,           -- most recent outcome
        outcome_description TEXT,
        first_fiscal_year TEXT,
        last_fiscal_year  TEXT,
        last_edition    TEXT,              -- latest edition that reports the program
        n_units         INTEGER NOT NULL,  -- published streams combined (program_units)
        name_variants   TEXT,              -- every name it was published under, newest first
        portfolios      TEXT,              -- every portfolio it sat in, oldest first
        combined_from   TEXT NOT NULL      -- single, or the merged link types: name_variant / moved / renamed
    );
    """)
    merged_types = defaultdict(set)
    for a, b, t, m, *_ in links:
        if m:
            merged_types[pid_of_unit[a["uid"]]].add(t)
    out = []
    for ms in members.values():
        pid = pid_of_unit[ms[0]["uid"]]
        ms.sort(key=lambda u: (max(u["eds"]), min(u["eds"])))
        last = ms[-1]
        last_ed = max(last["eds"])
        onum = last["by_ed"][last_ed][0]
        names = list(dict.fromkeys(u["key"][0] for u in reversed(ms)))
        ports = list(dict.fromkeys(u["key"][1] for u in sorted(ms, key=lambda u: min(u["eds"]))))
        out.append((pid, last["key"][0], last["key"][1], last["key"][2], onum, None,
                    min(u["fy_lo"] for u in ms), max(u["fy_hi"] for u in ms), ed_name[last_ed], len(ms),
                    " | ".join(names), " | ".join(ports),
                    " + ".join(sorted(merged_types[pid])) or "single"))
    con.executemany(f"INSERT INTO programs VALUES ({','.join('?' * 13)})", out)
    # Outcome description: the latest one published for the program's
    # current outcome (some 2026-27 Budget workbooks don't yield one).
    con.execute("""UPDATE programs SET outcome_description = (
                       SELECT e.outcome_description FROM program_expenses e JOIN editions d USING (edition)
                       WHERE e.program_id = programs.program_id AND e.outcome_number = programs.outcome_number
                         AND e.outcome_description IS NOT NULL ORDER BY d.seq DESC LIMIT 1)""")
    return Counter(t for _, _, t, *_ in links), Counter(r[12] for r in out)


def build_portfolio_now(con, seq):
    """programs.portfolio_now: the portfolio each program's work sits in
    today, so a portfolio can be followed back across machinery-of-
    government changes (DESE's Outcome 1 and 2 running costs belong to
    today's Education, its Outcome 3 and 4 to Employment and Workplace
    Relations). A program still reported in the latest round keeps its
    portfolio. A ceased one takes, in order, the dominant current
    portfolio of the other programs in its agency and outcome when it was
    last reported (>= 80% of their money), its successor's, its agency's
    today (else the dominant one of its agency's other programs then),
    its own if that portfolio still exists, or where most of its old
    portfolio's programs went (>= 80%); otherwise none."""
    latest = max(seq, key=seq.get)
    progs = {r[0]: {"portfolio": r[1], "last": r[2]} for r in
             con.execute("SELECT program_id, portfolio, last_edition FROM programs")}
    rows = con.execute("""SELECT program_id, agency, outcome_number, sum(abs(amount_m)) FROM program_estimates
                          WHERE edition = (SELECT last_edition FROM programs p WHERE p.program_id =
                                           program_estimates.program_id)
                          GROUP BY program_id, agency, outcome_number""").fetchall()
    where = {}
    for pid, ag, onum, m in rows:
        if pid not in where or m > where[pid][2]:
            where[pid] = (ag, onum, m)
    # Who sat beside a ceased program when it was last reported.
    beside = defaultdict(lambda: defaultdict(float))   # (edition, agency, outcome|None) -> pid -> $m
    for pid, ed, ag, onum, m in con.execute(
            """SELECT program_id, edition, agency, outcome_number, sum(abs(amount_m)) FROM program_estimates
               WHERE edition IN (SELECT DISTINCT last_edition FROM programs) GROUP BY 1, 2, 3, 4"""):
        beside[(ed, ag, onum)][pid] += m
        beside[(ed, ag, None)][pid] += m
    successors = defaultdict(list)
    for a, b in con.execute("""SELECT program_id, other_program_id FROM program_links WHERE merged = 0
                               AND link_type IN ('curated_successor', 'candidate_successor', 'moved')"""):
        if a != b:
            successors[a].append(b)
    live = {p for (p,) in con.execute("SELECT DISTINCT portfolio FROM program_estimates WHERE edition = ?",
                                      (latest,))}
    now = {pid: (p["portfolio"], "current") for pid, p in progs.items() if p["last"] == latest}
    agency_now = dict(con.execute("""SELECT agency, portfolio FROM program_estimates WHERE edition = ?
                                     GROUP BY agency, portfolio ORDER BY sum(abs(amount_m))""",
                                  (latest,)).fetchall())

    def dominant(pid, key):
        tally = defaultdict(float)
        for other, m in beside.get(key, {}).items():
            if other != pid and other in now:
                tally[now[other][0]] += m
        total = sum(tally.values())
        if total:
            port, m = max(tally.items(), key=lambda kv: kv[1])
            if m >= 0.8 * total:
                return port
        return None

    for _ in range(5):   # a successor or neighbour may itself be resolved in an earlier pass
        changed = False
        for pid, p in progs.items():
            if pid in now or pid not in where:
                continue
            ag, onum, _m = where[pid]
            port = dominant(pid, (p["last"], ag, onum))
            basis = "outcome"
            if not port:
                port = next((now[s][0] for s in successors[pid] if s in now), None)
                basis = "successor"
            if not port:
                port = agency_now.get(ag) or dominant(pid, (p["last"], ag, None))
                basis = "agency"
            if not port and p["portfolio"] in live:
                port, basis = p["portfolio"], "unchanged"
            if not port:
                tally = Counter(now[o][0] for o, q in progs.items() if o in now and q["portfolio"] == p["portfolio"])
                if tally and tally.most_common(1)[0][1] >= 0.8 * sum(tally.values()):
                    port, basis = tally.most_common(1)[0][0], "portfolio"
            if port:
                now[pid] = (port, basis)
                changed = True
        if not changed:
            break
    cols = {c[1] for c in con.execute("PRAGMA table_info(programs)")}
    for c in ("portfolio_now", "portfolio_now_basis"):
        if c not in cols:
            con.execute(f"ALTER TABLE programs ADD COLUMN {c} TEXT")
    con.executemany("UPDATE programs SET portfolio_now = ?, portfolio_now_basis = ? WHERE program_id = ?",
                    [(port, basis, pid) for pid, (port, basis) in now.items()])
    return Counter(b for _, b in now.values()), len(progs) - len(now)


# ---------------------------------------------------------------------------
# program figures


def _combine_reports(per_unit):
    """Several units of one program reporting the same year, estimate type
    and edition. Units are only merged when they don't run side by side,
    so this is a handover: the old portfolio or department restating the
    new one's figures. Take the larger, never the sum. Returns
    (amount_thousands, metadata of the unit used)."""
    unit, (amt, meta) = max(per_unit.items(), key=lambda kv: abs(kv[1][0]))
    return amt, [meta]


def build_program_figures(con, seq):
    con.executescript("""
    DROP TABLE IF EXISTS program_estimates;
    CREATE TABLE program_estimates (
        program_id     TEXT NOT NULL,
        edition        TEXT NOT NULL,
        edition_seq    INTEGER NOT NULL,  -- editions.seq; ORDER BY this
        fiscal_year    TEXT NOT NULL,
        estimate_type  TEXT NOT NULL,     -- estimated_actual | revised_estimate | budget | forward_estimate
        amount_m       REAL NOT NULL,     -- $m as that edition reported it
        transfers_m    REAL NOT NULL,     -- part of amount_m paid to another Commonwealth entity that reports
                                          -- the spending itself (expense_transfers, excluded = 1)
        program_name   TEXT,              -- as that edition named it
        portfolio      TEXT,
        agency         TEXT,
        outcome_number INTEGER,
        outcome_description TEXT,
        source_file    TEXT,              -- ' | '-separated when several workbooks report it
        PRIMARY KEY (program_id, edition, fiscal_year, estimate_type)
    );
    DROP TABLE IF EXISTS program_expense_series;
    CREATE TABLE program_expense_series (
        program_id     TEXT NOT NULL,
        fiscal_year    TEXT NOT NULL,
        amount_m       REAL NOT NULL,     -- $m, the figure to show for this year
        transfers_m    REAL NOT NULL,     -- part of amount_m that is a transfer counted where it's spent
        estimate_type  TEXT NOT NULL,
        is_actual      INTEGER NOT NULL,  -- 1 = reported outcome (estimated_actual), 0 = forecast
        edition        TEXT NOT NULL,     -- edition the figure comes from
        program_name   TEXT,              -- as named in that edition
        portfolio      TEXT,              -- portfolio/agency/outcome in that edition: use these to
        agency         TEXT,              -- total by portfolio, agency or outcome for a fiscal year
        outcome_number INTEGER,
        outcome_description TEXT,
        source_file    TEXT,
        PRIMARY KEY (program_id, fiscal_year)
    );
    """)
    transfer_of = defaultdict(int)  # program_expenses row -> excluded transfers, $'000
    for src, o, pn, fy, et, amt in con.execute(
            "SELECT source_file, outcome_number, program_number, fiscal_year, estimate_type, sum(amount_thousands) "
            "FROM program_expense_lines WHERE is_primary = 1 AND transfer_excluded = 1 GROUP BY 1, 2, 3, 4, 5"):
        transfer_of[(src, o, pn, fy, et)] = amt
    reports = defaultdict(dict)   # (pid, edition, fy, etype) -> {unit (name, port, agency): [amt, meta, transfers]}
    for pid, ed, fy, et, amt, name, port, agency, onum, odesc, src, pn in con.execute(
            "SELECT program_id, edition, fiscal_year, estimate_type, amount_thousands, program_name, portfolio, "
            "agency, outcome_number, outcome_description, source_file, program_number FROM program_expenses "
            "WHERE program_id IS NOT NULL"):
        unit = reports[(pid, ed, fy, et)].setdefault((name, port, agency), [0, None, 0])
        unit[0] += amt
        unit[2] += transfer_of.get((src, onum, pn, fy, et), 0)
        unit[1] = (name, port, agency, onum, odesc, src) if unit[1] is None else \
            unit[1][:5] + (" | ".join(sorted(set(unit[1][5].split(" | ")) | {src})),)

    est_rows = []
    by_pid = defaultdict(list)
    for (pid, ed, fy, et), per_unit in reports.items():
        # Some PAES (Defence's) print the Budget's figure next to the revised
        # estimate for the current year. The Budget figure is the Budget
        # edition's; keeping it here would count that year twice whenever an
        # edition's rows are summed.
        if et == "budget" and "MYEFO" in ed and (pid, ed, fy, "revised_estimate") in reports:
            continue
        amt, metas = _combine_reports({k: (v[0], v[1]) for k, v in per_unit.items()})
        m = metas[0]
        trans = next(v[2] for v in per_unit.values() if v[1] is m)
        agencies = " | ".join(sorted({x[2] for x in metas if x[2]})) or None
        files = " | ".join(sorted({f for x in metas for f in x[5].split(" | ")}))
        est_rows.append((pid, ed, seq[ed], fy, et, amt / 1000, trans / 1000, m[0], m[1], agencies, m[3], m[4], files))
        by_pid[pid].append({"edition": ed, "fiscal_year": fy, "estimate_type": et, "amount_thousands": amt,
                            "transfers": trans, "meta": (m[0], m[1], agencies, m[3], m[4], files)})
    con.executemany(f"INSERT INTO program_estimates VALUES ({','.join('?' * 13)})", est_rows)

    series_rows = []
    for pid, rows in by_pid.items():
        rows.sort(key=lambda r: seq[r["edition"]])
        meta = {(r["edition"], r["fiscal_year"], r["estimate_type"]): r for r in rows}
        for p in stitch_series(rows):
            r = meta[(p["edition"], p["fiscal_year"], p["estimate_type"])]
            series_rows.append((pid, p["fiscal_year"], p["amount_thousands"] / 1000, r["transfers"] / 1000,
                                p["estimate_type"], int(p["estimate_type"] == "estimated_actual"), p["edition"],
                                *r["meta"]))
    con.executemany(f"INSERT INTO program_expense_series VALUES ({','.join('?' * 13)})", series_rows)
    for t in ("program_estimates", "program_expense_series"):
        for col in ("fiscal_year", "portfolio", "agency"):
            con.execute(f"CREATE INDEX idx_{t}_{col} ON {t}({col})")
    return len(est_rows), len(series_rows)


# ---------------------------------------------------------------------------
# measures


def _canon(s):
    return (s.replace("–", "-").replace("—", "-").replace("‑", "-").replace("─", "-").replace("‐", "-")
            .replace("’", "'").replace("‘", "'").strip())


# "the 2023–24 MYEFO measure titled", "2022–23 October Budget measures titled",
# "the 2019 Pre-election Economic and Fiscal Outlook measure titled".
_CITED_EDITION_RE = re.compile(
    r"(\d{4})\s*[-–]\s*(\d{2})\s+(March\s+|October\s+)?(Budget|MYEFO|Mid[- ]Year Economic and Fiscal Outlook)"
    r"\s+measures?\s+titled", re.I)


def build_measure_relations(con, seq):
    """Each related-measure phrase in a write-up (measure_text_related),
    resolved to a measure. The text usually names the edition right
    before the title ("builds on the 2023-24 MYEFO measure titled X");
    otherwise the latest earlier measure with that name is taken."""
    con.executescript("""
    DROP TABLE IF EXISTS measure_relations;
    CREATE TABLE measure_relations (
        measure_id          TEXT NOT NULL,
        edition             TEXT NOT NULL,
        related_measure_id  TEXT NOT NULL,
        related_edition     TEXT NOT NULL,
        related_measure_name TEXT NOT NULL,
        relation            TEXT NOT NULL,  -- builds_on (cites an earlier measure) | built_on_by (cited by a later one)
        resolved_by         TEXT NOT NULL   -- cited_edition | latest_earlier_name_match
    );
    """)
    lookup = defaultdict(list)    # canon lower name -> [(edition, measure_id, name)]
    for name, ed, mid in con.execute("SELECT measure_name, edition, measure_id FROM measure_text "
                                     "UNION SELECT measure_name, edition, measure_id FROM measure_impacts"):
        lookup[_canon(name).lower()].append((ed, mid, name))

    rows = set()
    for mid, ed, text, phrase in con.execute(
            "SELECT t.measure_id, t.edition, t.full_measure_text, r.phrase FROM measure_text t "
            "JOIN measure_text_related r ON r.measure_text_id = t.id"):
        # The phrase is cut from the sentence and can carry its punctuation
        # ("...measure titled Inclusion Support Program – supplementary funding.").
        phrase = phrase.strip().rstrip(".,;:").strip()
        cands = [c for c in lookup.get(_canon(phrase).lower(), []) if c[1] != mid or c[0] != ed]
        if not cands:
            continue
        cited = None
        pos = _canon(text).lower().find(_canon(phrase).lower())
        if pos > 0:
            ms = list(_CITED_EDITION_RE.finditer(text[max(0, pos - 400):pos]))
            if ms:
                m = ms[-1]
                kind = "MYEFO" if m.group(4).lower().startswith(("myefo", "mid")) else "Budget"
                month = (m.group(3) or "").strip().capitalize()
                cited = f"{m.group(1)}-{m.group(2)} {month + ' ' if month else ''}{kind}"
        hit = next((c for c in cands if c[0] == cited), None)
        how = "cited_edition"
        if not hit:
            earlier = [c for c in cands if seq.get(c[0], 0) < seq[ed]]
            if not earlier:
                continue
            hit = max(earlier, key=lambda c: seq.get(c[0], 0))
            how = "latest_earlier_name_match"
        rows.add((mid, ed, hit[1], hit[0], hit[2], "builds_on", how))
    names = {(mid, ed): n for mid, ed, n in con.execute(
        "SELECT measure_id, edition, measure_name FROM measure_text "
        "UNION SELECT measure_id, edition, measure_name FROM measure_impacts")}
    back = {(r[2], r[3], r[0], r[1], names[(r[0], r[1])], "built_on_by", r[6]) for r in rows}
    con.executemany("INSERT INTO measure_relations VALUES (?,?,?,?,?,?,?)", sorted(rows | back))
    return len(rows)


# Measure kind from its name (and opening sentence): how a measure relates
# to existing funding. First match wins, in this order.
_KINDS = [
    ("reversal", r"\b(revers|not proceed|will not proceed|cessation|ceas|abolish|repeal)"),
    ("deferral", r"\b(defer|delay|re-?profil|rephas)"),
    ("saving", r"\b(saving|efficienc|reprioriti[sz]|reduc\w* (spending|funding)|offset|redirect|"
               r"rationalis|streamlin\w* .*funding)"),
    ("extension", r"\b(extend|extension|continu|ongoing|renew|maintain\w*|sustain\w*|next phase|"
                  r"further \d+ years?|for a further)"),
    ("additional_funding", r"\b(additional|supplementary|further funding|boost|increase\w* funding|"
                           r"top[- ]up|expan|enhanc)"),
]


def measure_kind(name, first_sentence):
    for text in (name, first_sentence or ""):
        for kind, pat in _KINDS:
            if re.search(pat, text, re.I):
                return kind
    return "new_or_other"


_LINEAGE_STOP = {"and", "the", "of", "for", "to", "in", "a", "an", "on", "with", "further", "additional",
                 "funding", "support", "supporting", "program", "measures", "measure", "new", "continued",
                 "continuing", "extension", "improving", "strengthening", "investment", "investing", "package"}


def _same_thread(a, b):
    """Two measure names plausibly continue the same thing: the same title
    before " - " ("Child Care Subsidy Reform - additional ..."), or enough
    distinctive words in common."""
    ha, hb = (re.split(r"\s+[-–—]\s+", _canon(x).lower())[0] for x in (a, b))
    if ha == hb:
        return True
    wa, wb = ({w for w in re.findall(r"[a-z0-9]+", x.lower()) if w not in _LINEAGE_STOP and len(w) > 2}
              for x in (a, b))
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= 0.34


def _lineages(con, keys):
    """Connected components over the citations that continue one thread ->
    {(mid, ed): lineage_id}. Broad umbrella measures ("Strengthening
    Medicare") are cited by dozens of unrelated measures; following every
    citation would chain those into one meaningless blob. A citation joins
    a lineage when the two names are related (_same_thread), or when it is
    specific -- the citing measure cites at most two measures and the cited
    one is cited by at most three -- and not to another measure of the same
    edition (an offset or sister measure, not a continuation)."""
    parent = {k: k for k in keys}

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    links = con.execute("""SELECT r.measure_id, r.edition, r.related_measure_id, r.related_edition,
                                  s1.measure_name, r.related_measure_name
                           FROM measure_relations r JOIN measure_summary_names s1
                             ON s1.measure_id = r.measure_id AND s1.edition = r.edition
                           WHERE r.relation = 'builds_on'""").fetchall()
    cites = Counter((a, ae) for a, ae, *_ in links)
    cited = Counter((b, be) for _, _, b, be, *_ in links)
    for a, ae, b, be, na, nb in links:
        # A citation within the same edition is a funding offset or a sister
        # measure ("Attorney-General's - reprioritisation" offsetting four
        # others), not a continuation; it would chain unrelated threads.
        if ae == be and not _same_thread(na, nb):
            continue
        if not (_same_thread(na, nb) or (cites[(a, ae)] <= 2 and cited[(b, be)] <= 3)):
            continue
        if (a, ae) in parent and (b, be) in parent:
            ra, rb = find((a, ae)), find((b, be))
            if ra != rb:
                parent[ra] = rb
    groups = defaultdict(list)
    for k in keys:
        groups[find(k)].append(k)
    out = {}
    for members in groups.values():
        lid = _pid(*sorted(f"{m}@{e}" for m, e in members)) if len(members) > 1 else None
        for k in members:
            out[k] = lid
    return out


def build_measure_summary(con, seq):
    con.executescript("""
    DROP TABLE IF EXISTS measure_summary;
    CREATE TABLE measure_summary (
        measure_id         TEXT NOT NULL,
        edition            TEXT NOT NULL,
        edition_seq        INTEGER NOT NULL,-- editions.seq; ORDER BY this for chronology
        measure_name       TEXT NOT NULL,
        measure_kind       TEXT NOT NULL,   -- extension | additional_funding | saving | deferral | reversal |
                                            -- new_or_other (keyword-based on name and first sentence)
        lineage_id         TEXT,            -- measures linked by "builds on" citations share this; NULL if none
        portfolios         TEXT,            -- canonical portfolios, ' | '-separated
        has_pbs_figures    INTEGER NOT NULL,-- 1 when agency-level figures exist (measure_impacts)
        payments_net_m     REAL,            -- PBS: net change in payments, all agencies and years
        payments_spend_m   REAL,            -- PBS: sum over agencies whose net payment change is positive
        payments_saving_m  REAL,            -- PBS: sum over agencies whose net payment change is negative (<= 0)
        receipts_net_m     REAL,            -- PBS: net change in receipts
        spending_agencies  TEXT,            -- agencies with a net payment increase, largest first
        saving_agencies    TEXT,            -- agencies with a net payment decrease, largest first
        first_fiscal_year  TEXT,
        last_fiscal_year   TEXT,
        bp2_payments_m     REAL,            -- BP2 headline table: all payment rows incl. a receipt measure's
                                            -- "related payments" ($m as published; excludes nfp)
        bp2_receipts_m     REAL,            -- BP2 headline table: all receipt rows (incl. related receipts)
        bp2_capital_m      REAL,
        bp2_has_nfp        INTEGER,         -- 1 if some BP2 amounts are 'not for publication'
        bp2_source_file    TEXT,            -- BP2/MYEFO PDF with the write-up
        bp2_source_page    INTEGER,
        PRIMARY KEY (measure_id, edition)
    );
    """)
    by_agency = defaultdict(lambda: defaultdict(float))   # (mid, ed) -> agency -> net payment $m
    receipts = defaultdict(float)
    years = defaultdict(set)
    ports = defaultdict(set)
    names = {}
    for mid, ed, name, port, ag, dr, fy, amt in con.execute(
            "SELECT measure_id, edition, measure_name, portfolio, agency, direction, fiscal_year, amount_m "
            "FROM measure_impacts"):
        k = (mid, ed)
        names[k] = name
        if port:
            ports[k].add(port)
        years[k].add(fy)
        if dr == "payment":
            by_agency[k][ag] += amt
        else:
            receipts[k] += amt
    bp2, first_sentence = {}, {}
    for mid, ed, name, port, src, page, text, typ, total, nfp in con.execute("""
            SELECT t.measure_id, t.edition, t.measure_name, t.portfolio, t.source_file, t.source_page,
                   t.full_measure_text, f.impact_type,
                   sum(CASE WHEN f.value_kind = 'numeric' THEN f.value_numeric_million END),
                   max(f.value_raw = 'nfp')
            FROM measure_text t LEFT JOIN measure_text_headline_financial f ON f.measure_text_id = t.id
            GROUP BY t.id, f.impact_type"""):
        k = (mid, ed)
        names.setdefault(k, name)
        if port:
            ports[k].add(port)
        e = bp2.setdefault(k, {"src": src, "page": page, "nfp": 0})
        e["nfp"] = max(e["nfp"], nfp or 0)
        if typ:
            e[typ.lower()] = total
        first_sentence[k] = re.split(r"(?<=\.)\s", (text or "").strip(), maxsplit=1)[0][:300]
    con.execute("DROP TABLE IF EXISTS temp.measure_summary_names")
    con.execute("CREATE TEMP TABLE measure_summary_names (measure_id TEXT, edition TEXT, measure_name TEXT)")
    con.executemany("INSERT INTO temp.measure_summary_names VALUES (?,?,?)",
                    [(m, e, n) for (m, e), n in names.items()])
    lineage = _lineages(con, list(names))
    rows = []
    for k in names:
        ag = by_agency.get(k, {})
        spend = sorted(((a, v) for a, v in ag.items() if v > 0), key=lambda x: -x[1])
        save = sorted(((a, v) for a, v in ag.items() if v < 0), key=lambda x: x[1])
        has = k in years
        b = bp2.get(k, {})
        fmt = lambda xs: " | ".join(f"{a} ({v:+,.1f})" for a, v in xs) or None  # noqa: E731
        rows.append((
            k[0], k[1], seq[k[1]], names[k], measure_kind(names[k], first_sentence.get(k)), lineage.get(k),
            " | ".join(sorted(ports[k])) or None, int(has),
            round(sum(ag.values()), 3) if has else None,
            round(sum(v for _, v in spend), 3) if has else None,
            round(sum(v for _, v in save), 3) if has else None,
            round(receipts.get(k, 0.0), 3) if has else None,
            fmt(spend), fmt(save),
            min(years[k]) if has else None, max(years[k]) if has else None,
            b.get("payment"), b.get("receipt"), b.get("capital"), b.get("nfp") if b else None,
            b.get("src"), b.get("page")))
    con.executemany(f"INSERT INTO measure_summary VALUES ({','.join('?' * 22)})", rows)
    con.execute("CREATE INDEX idx_ms_lineage ON measure_summary(lineage_id)")
    return Counter(r[4] for r in rows), sum(1 for r in rows if r[5])


# ---------------------------------------------------------------------------
# schema guide

SHOW, RAW, KEY, INTERNAL = "show", "raw", "key", "internal"
GUIDE = {
    "editions": ("Every edition in publication order. Edition strings don't sort chronologically -- "
                 "ORDER BY seq.", {}),
    "source_documents": ("Every ingested PBS/PAES workbook and Budget Paper PDF. Cite a figure by its "
                         "source_file (and source_page for Budget Paper text).", {
        "source_file": (KEY, "Bare filename; unique. Every table's source_file joins here."),
        "original_filename": (RAW, "Name in the official download, before renaming for uniqueness."),
        "document_type": (SHOW, "PBS (Portfolio Budget Statements), PAES (Portfolio Additional Estimates "
                                "Statements, published with MYEFO), Budget Paper No. 2, MYEFO Appendix A."),
        "portfolio": (SHOW, "Canonical portfolio name."),
        "portfolio_raw": (RAW, "Folder name the file was filed under."),
        "agency": (SHOW, "Full agency name."),
        "agency_raw": (RAW, "Short name derived from the filename."),
    }),
    "programs": ("One row per program: one or more published units joined by high-confidence links (name "
                 "variants, moves between portfolios or departments, renames). Start program questions here; "
                 "program_links has the evidence and the links that were not merged.", {
        "program_id": (KEY, "Use with program_expense_series / program_estimates / measure_programs."),
        "program_name": (SHOW, "Most recent name."),
        "name_variants": (SHOW, "Every name it was published under."),
        "combined_from": (SHOW, "Why several published programs were combined into this one."),
        "portfolio_now": (SHOW, "The portfolio this program's work sits in today -- group or filter by it to "
                                "follow a portfolio back across machinery-of-government changes (e.g. today's "
                                "Education, without the skills and employment work it held until 2022)."),
        "portfolio_now_basis": (SHOW, "current (still reported), outcome (ceased; the rest of its outcome "
                                      "now sits there), successor, agency, unchanged (its portfolio "
                                      "still exists) or portfolio (where most of its old portfolio went). "
                                      "NULL = not placed."),
    }),
    "program_units": ("Each program stream exactly as published -- (program_name, portfolio, agency) -- with "
                      "the editions that report it. A program is one or more units.", {}),
    "program_links": ("How units relate, with the evidence. merged=1 links (name_variant, moved, renamed; high "
                      "confidence) are combined into one program by default. merged=0 links are for judgement: "
                      "concurrent_same_name (separate programs sharing a name -- sum them for a combined total), "
                      "curated_successor (hand-checked: a new program doing the old one's job), "
                      "candidate_successor (possible successor, scored on name, outcome, program number and "
                      "amount continuity -- check before combining).", {
        "evidence": (SHOW, "Why the link exists, in words; quote it when you combine or decline to."),
    }),
    "program_expense_series": ("One figure per program per fiscal year: the most authoritative available "
                               "(PAES actual > Budget estimated actual > revised estimate > latest Budget "
                               "forecast). Use for spending over time and for totals by outcome, agency, "
                               "portfolio or whole of government (group by the row's own portfolio/agency/"
                               "outcome, which are as of that year).", {
        "amount_m": (SHOW, "$m."),
        "is_actual": (SHOW, "1 = a reported outcome; 0 = a forecast. Say which when you show it."),
        "transfers_m": (SHOW, "$m of amount_m paid to another Commonwealth entity that reports the spending; "
                              "amount_m - transfers_m is the program's own spending."),
        "edition": (SHOW, "Edition the figure comes from -- cite with source_file."),
    }),
    "program_estimates": ("What each edition said about each program and fiscal year -- 'the estimates at "
                          "each round'. One edition's rows are that round's budget picture; compare "
                          "editions for how forecasts moved. Never SUM across editions.", {
        "amount_m": (SHOW, "$m."),
        "edition_seq": (KEY, "editions.seq; ORDER BY this."),
    }),
    "program_expenses": ("Raw program expense rows exactly as each PBS/PAES reported them. Prefer "
                         "program_estimates / program_expense_series, which combine renamed and moved "
                         "programs.", {
        "portfolio": (SHOW, "Canonical portfolio name."),
        "portfolio_raw": (RAW, "Portfolio as filed (folder name; corrected to the PAES portfolio when a "
                               "program moved mid-year)."),
        "agency": (SHOW, "Full agency name as published that edition."),
        "agency_raw": (RAW, "Short name derived from the workbook filename."),
        "program_id": (KEY, "programs.program_id."),
        "program_number": (RAW, "Number within the agency's outcome structure; reused across years -- "
                                "not an identifier."),
        "estimate_type": (SHOW, "estimated_actual (outcome for a finished/closing year), revised_estimate "
                                "(PAES mid-year update), budget (the edition's budget year), "
                                "forward_estimate (later years)."),
        "amount_m": (SHOW, "$m. Show this."),
        "amount_thousands": (RAW, "$'000 as published in the workbook."),
        "source_file": (KEY, "Workbook (source_documents.source_file)."),
        "outcome_description": (SHOW, "The outcome statement. Most workbooks don't print it; then it is "
                                      "taken from the same agency's outcome in the nearest edition that "
                                      "does (see outcome_description_source)."),
        "outcome_description_source": (SHOW, "published (in this workbook) or other_edition (from "
                                             "outcome_description_edition -- the wording may differ slightly "
                                             "from this edition's)."),
    }),
    "program_expense_lines": ("Each program's expense lines as published: how it is funded (appropriation_type: "
                              "ordinary annual services, special appropriation, special account, payment to "
                              "corporate entities...), with footnotes. Appropriation type describes that year -- the "
                              "same activity can move between types. is_primary marks the breakdown to use when a "
                              "program is published on two sheets.", {
        "appropriation_type": (SHOW, "How the line is funded that year."),
        "footnote": (SHOW, "The table's footnote for the line -- often explains a change of funding."),
        "transfer_type": (SHOW, "Set when the line is a transfer to another Commonwealth entity "
                                "(expense_transfers has the evidence)."),
        "transfer_excluded": (KEY, "1 = left out of totals (the receiver reports the spending)."),
        "is_primary": (KEY, "Use is_primary = 1 rows only, or a program published twice is counted twice."),
        "amount_m": (SHOW, "$m."),
        "amount_thousands": (RAW, "$'000 as published."),
    }),
    "expense_transfers": ("Expense lines that are transfers between Commonwealth entities -- one entity pays "
                          "another, which reports the spending itself -- so summing both would count the money "
                          "twice. One row per line (all its years). Use the evidence to judge a tag; say which "
                          "treatment you used.", {
        "transfer_type": (SHOW, "special_account_transfer | payment_to_corporate_entity."),
        "method": (SHOW, "matched (to the receiver's resource statement) | rule | propagated (same line matched in "
                         "another edition)."),
        "confidence": (SHOW, "high | medium | low."),
        "excluded": (SHOW, "1 = left out of totals; 0 = tagged but kept (receiver unknown or not in the data)."),
        "evidence": (SHOW, "Why, in words -- quote it when explaining a treatment."),
    }),
    "service_receipts": ("purchase_of_services: what an entity reports receiving from other Commonwealth entities "
                         "for services it provides (its resource statement). Taken off the seller in agency, "
                         "portfolio and whole-of-government totals; not attributable to programs.", {}),
    "measure_summary": ("One row per measure per edition: kind (extension, additional funding, saving...), "
                        "lineage, who spends, who saves, net effect, Budget Paper headline totals and where "
                        "the write-up is. Start here for questions about measures.", {
        "measure_kind": (SHOW, "Keyword-based on the name and first sentence; a guide, not an official "
                               "classification."),
        "lineage_id": (KEY, "Measures connected by 'builds on' citations; ORDER BY edition_seq for the "
                            "funding history."),
        "payments_spend_m": (SHOW, "$m; agencies with a net payment increase."),
        "payments_saving_m": (SHOW, "$m (negative); agencies with a net payment decrease."),
        "bp2_payments_m": (SHOW, "$m from the Budget Paper's own table. Covers measures without PBS figures. "
                                 "Excludes 'nfp' (not for publication) amounts -- see bp2_has_nfp."),
    }),
    "measure_relations": ("Measure-to-measure citations from Budget Paper write-ups ('builds on the "
                          "2023-24 MYEFO measure titled X'), both directions.", {}),
    "measure_impacts": ("Each agency's financial impact of a policy measure by fiscal year, from PBS/PAES "
                        "Table 1.2, de-duplicated so each agency's money counts once. 2017-18 onward and not "
                        "every edition; Budget Paper totals (measure_summary.bp2_*) cover all measures. Sign: "
                        "payments +ve = more spending, -ve = a saving; receipts +ve = more revenue.", {
        "portfolio": (SHOW, "Canonical portfolio of the workbook that reported it."),
        "portfolio_raw": (RAW, "Folder the workbook was filed under."),
        "agency": (SHOW, "Full agency name."),
        "agency_raw": (RAW, "Agency string as typed in Table 1.2 (often a filename-derived code)."),
        "agency_match": (INTERNAL, "How agency was resolved from agency_raw: source_file (the workbook's own "
                                   "agency), alias (same-edition Table 1.1 name), alias_other_year, "
                                   "source_file_fallback (raw was a row label, not an agency), unresolved."),
        "direction": (SHOW, "payment | receipt."),
        "amount_m": (SHOW, "$m."),
        "amount_thousands": (RAW, "$'000 as published."),
        "source_file": (KEY, "Workbook the row came from."),
    }),
    "measure_programs": ("Programs a measure touched, per agency. No amounts.", {
        "agency": (SHOW, "Full agency name."),
        "agency_raw": (RAW, "As typed in Table 1.2."),
        "agency_match": (INTERNAL, "See measure_impacts.agency_match."),
        "portfolio": (SHOW, "Canonical portfolio."),
        "portfolio_raw": (RAW, "Folder the workbook was filed under."),
        "program_id": (KEY, "programs.program_id; NULL when the program number didn't resolve."),
        "program_name": (SHOW, "Resolved from program_number for that budget year; NULL if unresolved."),
        "program_number": (RAW, "As published; reused across years."),
        "is_departmental": (SHOW, "1 = the agency's own running costs for the measure."),
    }),
    "measure_text": ("Budget Paper No. 2 / MYEFO Appendix A write-up of each measure.", {
        "portfolio": (SHOW, "Canonical portfolio."),
        "portfolio_raw": (RAW, "Portfolio heading as printed."),
        "source_file": (KEY, "PDF (source_documents.source_file)."),
        "source_page": (SHOW, "Page in that PDF -- cite with source_file."),
    }),
    "measure_text_headline_financial": ("The Budget Paper's own financial table for each measure, $m as "
                                        "published.", {
        "value_numeric_million": (SHOW, "$m."),
        "value_raw": (RAW, "Cell text as printed ('nfp' = not for publication, '-' = nil, '..' = under "
                           "$50,000)."),
    }),
    "deflators": ("GDP deflator index; real $ (base year) = nominal $ * base index / year index.", {}),
    "agency_aliases": ("Pipeline lookup: each workbook's Table 1.1 formal agency name vs its filename-"
                       "derived short name. Use the agency columns elsewhere instead.", {}),
}


def build_schema_guide(con):
    con.executescript("""
    DROP TABLE IF EXISTS schema_guide;
    CREATE TABLE schema_guide (
        table_name   TEXT NOT NULL,
        column_name  TEXT NOT NULL,   -- '' = the table itself
        role         TEXT NOT NULL,   -- show | raw | key | internal | table
        description  TEXT NOT NULL
    );
    """)
    rows = []
    for table, (desc, cols) in GUIDE.items():
        rows.append((table, "", "table", desc))
        rows += [(table, c, role, d) for c, (role, d) in cols.items()]
    con.executemany("INSERT INTO schema_guide VALUES (?,?,?,?)", rows)


def main():
    con = sqlite3.connect(DB_PATH)
    seq = build_editions(con)
    transfer_stats, n_service = build_transfers(con)
    build_deflators(con)
    link_types, combined = build_programs(con, seq)
    n_est, n_series = build_program_figures(con, seq)
    now_basis, n_unplaced = build_portfolio_now(con, seq)
    n_links = build_measure_relations(con, seq)
    kinds, n_in_lineage = build_measure_summary(con, seq)
    build_schema_guide(con)
    con.commit()
    con.execute("VACUUM")

    print(f"editions               : {len(seq)}")
    print(f"expense_transfers      : {sum(transfer_stats.values()):,} lines tagged; service_receipts {n_service:,} rows")
    print(f"  by (type, method, excluded): {transfer_stats}")
    print(f"programs               : {sum(combined.values()):,} ({dict(combined)})")
    print(f"program_links          : {dict(link_types)}")
    print(f"portfolio_now          : {dict(now_basis)}; {n_unplaced} not placed")
    print(f"program_estimates      : {n_est:,} rows")
    print(f"program_expense_series : {n_series:,} rows")
    unassigned = con.execute("SELECT count(*) FROM measure_programs WHERE program_name IS NOT NULL "
                             "AND program_id IS NULL").fetchone()[0]
    print(f"measure_programs w/o program_id : {unassigned:,}")
    print(f"measure_relations      : {n_links:,} citations resolved")
    print(f"measure_summary        : {sum(kinds.values()):,} ({dict(kinds)}); {n_in_lineage:,} in a lineage")
    con.close()


if __name__ == "__main__":
    main()
