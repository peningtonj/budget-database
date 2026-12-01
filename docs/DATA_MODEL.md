# Data model

How `programs.db` is built from the published budget documents, what each
table holds, and every inference the pipeline makes to clean up or connect
the data. Read this alongside `KNOWN_GAPS.md` (what the source documents
don't cover) and the `schema_guide` table inside the database (the same
column guidance, machine-readable, which the MCP server serves to LLMs).

Counts below are from the build of 2026-11-30.

## 1. Layers

```mermaid
flowchart LR
    src["Source documents<br/>PBS / PAES workbooks<br/>Budget Paper No. 2 / MYEFO PDFs"]
    raw["As published<br/>program_expenses, measure_impacts,<br/>measure_programs, measure_text*,<br/>agency_aliases"]
    norm["Normalised columns<br/>portfolio, agency, amount_m,<br/>source_documents"]
    der["Derived<br/>programs, program_units, program_links,<br/>program_estimates, program_expense_series,<br/>measure_summary, measure_relations, editions"]
    web["Website API<br/>(reads *_raw)"]
    mcp["MCP server<br/>(reads display columns<br/>and derived tables)"]
    src -->|build_* steps| raw -->|normalise_db.py| norm -->|derive_db.py| der
    raw --> web
    norm --> mcp
    der --> mcp
```

Three rules hold throughout:

1. **Nothing published is overwritten.** Each value is kept as the source
   printed it, in a `*_raw` column (`portfolio_raw`, `agency_raw`) or in
   `amount_thousands` ($'000, the workbooks' unit). Cleaned values sit
   beside it.
2. **Display columns have the plain names.** `portfolio`, `agency` and
   `amount_m` are what to show people. `schema_guide` marks every column
   as `show`, `raw`, `key` or `internal`.
3. **Every inference records how it was made.** Measure rows carry
   `agency_match`. Program links carry a type, a confidence and their
   evidence in words. Measure citations carry `resolved_by`.

## 2. Source documents

| Source | Where | Gives |
|---|---|---|
| Portfolio Budget Statements (PBS), one workbook per agency per Budget | `data/pbs/Budget/<edition>/<portfolio>/` | Program expenses by outcome and program (Table 2.x "Budgeted expenses for Outcome N"), measures by agency (Table 1.2), the agency's formal name (Table 1.1 title) |
| Portfolio Additional Estimates Statements (PAES), published with MYEFO | `data/pbs/MYEFO/<edition>/<portfolio>/` | The same tables, mid-year: a prior-year actual, a revised current-year estimate, forward estimates |
| Budget Paper No. 1, "Expenses and Net Capital Investment" (Statement 6; 5 in some years) | `data/papers/BP1/` (downloaded by `build_bp1_db.py --download`) | The Contingency Reserve, row "Contingency reserve" in "Summary of expenses – other purposes" |
| Budget Paper No. 2 / MYEFO Appendix A | `data/papers/{Budget,MYEFO}/` | Every measure's write-up, headline financial table ($m) and citations of earlier measures |

Editions run from 2014-15 (Budget Papers) or 2017-18 (PBS/PAES) to the
2026-27 Budget: 25 in all. 2022-23 has a March and an October Budget. The
"2022-23 MYEFO" is only the February 2023 PAES, because there was no
MYEFO that year.

### File naming

Every table stores a source as a **bare filename** (`source_file`), which
joins to `source_documents`. A filename alone must therefore say which
document it is. `pipeline/rename_source_files.py` renames any downloaded
file that doesn't, adding the budget year and `PBS`/`PAES` (and
`March`/`October` for 2022-23). For example, `ACARA.xlsx` in the 2017-18
Budget becomes `2017-18 PBS ACARA.xlsx`. Budget Paper PDFs become
`<edition> Paper No. 2.pdf`.

- Only words that the agency-name derivation already strips are added, so
  a renamed file yields the same derived agency name. The script checks
  this for every file before renaming anything.
- Renames are recorded in `pipeline/source_file_renames.csv` (436
  files). `source_documents.original_filename` keeps the official name,
  and agency-name overrides and the exclusion list are keyed by it.

## 3. Pipeline

Run from the repo root, in order (see the README). With the sheet cache
warm, a full rebuild takes about 6 minutes.

| Step | Reads | Writes |
|---|---|---|
| `warm_sheet_cache.py` | every workbook | `.cache/sheets/`: each workbook's cell values, opened once in parallel (`parse_pbs.load_sheets`) |
| `build_db.py` | outcome tables | `program_expenses`, `program_expense_lines` |
| `build_bp1_db.py` | Budget Paper No. 1 | the Contingency Reserve program in `program_expenses` |
| `build_measures_db.py` | Table 1.2 | `measure_impacts`, `measure_programs` |
| `build_bp2_db.py` | Budget Paper PDFs | `measure_text`, `measure_text_component`, `measure_text_related`, `measure_text_headline_financial` |
| `build_agency_aliases.py` | Table 1.1 titles | `agency_aliases` |
| `dedupe_measure_impacts.py` | the above | removes restated `measure_impacts` rows (pass 1) |
| `normalise_db.py` | the above | display columns, `source_documents`, measure → program names, dedupe pass 2 |
| (`derive_db.py` runs `transfers.py`) | expense lines, Table 1.1 resource statements | `expense_transfers`, `service_receipts`, transfer columns on lines |
| `derive_db.py` | the above | `editions`, `deflators`, `program_units`, `program_links`, `programs`, `program_estimates`, `program_expense_series`, `measure_relations`, `measure_summary`, `schema_guide` |
| `build_measure_embeddings.py` | `measure_text` | `chroma_measures/` (topic search) |

`normalise_db.py` and `derive_db.py` are idempotent and take seconds.
Rerun both after any scoped rebuild of an earlier step.

Parsing is content-based: tables are recognised by their titles and
header text, not by sheet names or positions, which drift between years.
Defects confined to one document are fixed by a patch in
`pipeline/patches/` that names its target file. `KNOWN_GAPS.md`
documents the parsing coverage.

## 4. Tables

### Reference

| Table | Grain | Notes |
|---|---|---|
| `editions` (25) | edition | `seq` is publication order. **Order by `seq`, never by the edition string**: "2022-23 MYEFO" sorts before "2022-23 March Budget". Also has `published` (approximate month), `is_latest` (the most recent round), `is_latest_budget`, and which data kinds exist for it. |
| `source_documents` (2,207) | file | `source_file` (key), `original_filename`, `document_type` (PBS / PAES / Budget Paper No. 2 / MYEFO Appendix A), edition, portfolio, agency, plus the raw folder and filename-derived name. |
| `deflators` (14) | fiscal year | GDP deflator index; real $ = nominal × base ÷ year index, base 2026-27. The same series is in the website's `inflation.svelte.js`. |
| `schema_guide` (72) | table, column | Role (`show`/`raw`/`key`/`internal`) and meaning of every column. |

### Programs

| Table | Grain | Use |
|---|---|---|
| `program_expenses` (32,611) | edition × agency × program × fiscal year × estimate type | **As published.** Every figure every edition printed. The same fiscal year appears in many editions, so **never sum across editions**. |
| `program_units` (1,289) | (program name, portfolio, agency) | Each program stream exactly as published, with its first and last edition. |
| `program_links` (1,040) | unit pair | How units relate: type, `merged`, confidence, evidence. See §5.7. |
| `programs` (585) | program | One row per program: one or more units joined by merged links. Shows its latest name, portfolio, agency and outcome, every name variant and portfolio, and `combined_from`. |
| `program_estimates` (32,190) | program × edition × fiscal year × estimate type | What each round said about each program, with units combined (§5.7). Use it for "the estimates at each round". `transfers_m` is the part that's a transfer (§5.14). |
| `program_expense_lines` | program × sheet × line × fiscal year | Each program's expense lines as published, with appropriation type, footnote and transfer tag (§5.13–5.14). `is_primary` marks the breakdown to use. |
| `expense_transfers` | line | Lines that are transfers between Commonwealth entities: type, receiver, method, confidence, `excluded`, evidence (§5.14). |
| `service_receipts` | agency × edition × fiscal year | Purchases of services between entities, recorded on the seller (§5.14). |
| `program_expense_series` (5,596) | program × fiscal year | One figure per year, the most authoritative available (§5.6). Use it for spending over time and for totals by outcome, agency, portfolio or whole of government. Each row carries the portfolio, agency and outcome in force that year. |

`estimate_type` values:

- `estimated_actual`: the outcome for a finished or closing year (a Budget's "Estimated actual", or a PAES's "Actual").
- `revised_estimate`: a PAES's mid-year update of the current year.
- `budget`: the edition's budget year.
- `forward_estimate`: later years.

### Measures

| Table | Grain | Use |
|---|---|---|
| `measure_impacts` (32,707) | measure × edition × agency × direction × fiscal year | **As published.** Each agency's Table 1.2 figures, de-duplicated (§5.4). Sign: payments + = more spending, − = a saving; receipts + = more revenue. |
| `measure_programs` (12,677) | measure × agency × program | Programs a measure touched. `program_name`, `outcome_number` and `program_id` are resolved (§5.5); `program_number` is as printed. |
| `measure_text` (4,554) + `_component`, `_related`, `_headline_financial` | measure × edition | Budget Paper write-up, bullet points, cited phrases, and the headline table ($m as printed; `value_raw` keeps "nfp", "-", ".."). `source_page` gives the citation. |
| `measure_summary` (5,766) | measure × edition | Start here for measures: kind, lineage, spend vs saving by agency, receipts, Budget Paper totals, and where the write-up is. |
| `measure_relations` (2,532) | measure pair | "Builds on the 2023-24 MYEFO measure titled X", resolved, in both directions. |
| `agency_aliases` (1,875) | workbook | Pipeline lookup: Table 1.1 formal name ↔ filename-derived short name. Use the `agency` columns elsewhere instead. |

`measure_id` is a stable 8-digit id per (measure name, edition), shared by
every measure table and used in website links (`?m=<id>`).

## 5. Inferences and decisions

Each subsection gives the rule, the evidence it relies on, and where it
lives in the code.

### 5.1 Portfolio names (`portfolio_aliases.py`)

`portfolio = canon_portfolio(portfolio_raw)`:

- Strips edition prefixes from folder names ("2021-22 PBS Health").
- Maps spelling, case, typo and abbreviation variants through a reviewed
  dictionary ("PM&C", "Prime Minister & Cabinet" → "Prime Minister and
  Cabinet"; the 2026-27 folders "HD&A", "FAT", "HA", "IS&R", "Parl").

Genuinely different portfolio names from different eras stay distinct
("Health" / "Health and Aged Care" / "Health, Disability and Ageing").
A bare folder name ("Health", "Industry", "Employment", "Agriculture") is
ambiguous across eras but not within an edition, so `normalise_db` gives it
the portfolio's full name in force for that edition (`PORTFOLIO_ERAS`:
"Health" in the 2023-24 Budget is "Health and Aged Care"; in the 2025-26
MYEFO, after the post-election changes, "Health, Disability and Ageing"). A program's continuity across portfolio eras is handled by
program identity (§5.7), not by merging portfolios.

`build_db.py` also corrects one case at ingest: when a Budget and the same
year's PAES file the same program under different portfolios (a move
between May and December), the Budget rows take the PAES portfolio. This
is recorded in `portfolio_raw`.

### 5.2 Agency names (`normalise_db.py`)

Raw agency strings are mostly filename codes ("SERVICES", "FAT DFAT",
"Infra 17 NPGA") or Table 1.2 text. The display name is built per
workbook, then applied to every row from that workbook:

1. **Formal name** from the workbook's own Table 1.1 title ("Table 1.1:
   Services Australia resource statement"). Junk titles are rejected
   ("The Bureau", "Departmental", a portfolio name), and "Table 1.1:"
   and "The" prefixes are stripped.
2. If that is missing or only an acronym, a **fuller name** for the same
   short name from the nearest year's Table 1.1, within the portfolio
   (outside it only if unambiguous).
3. Else an **acronym match** within the portfolio against full names
   published anywhere (other agencies' Table 1.2 lines, filenames).
   Runs of words may be abbreviated: "ARPANSA" ↔ "Australian Radiation
   Protection and Nuclear Safety Agency"; "NDIS Quality and Safeguards
   Commission" ↔ "National Disability Insurance Scheme Quality and
   Safeguards Commission".
4. Else a **curated name** (`AGENCY_FULL_NAMES`), for agencies that only
   ever publish an acronym (ASIO, CSIRO, ONI…).
5. **One spelling per agency.** Names that abbreviate each other or
   differ only by a typo (≥ 95% similar) are unified to the most commonly
   published spelling: first within a portfolio, then across portfolios
   for full names of three or more words. A real rename ("Department of
   Health" → "…and Aged Care") isn't equivalent and stays distinct.

Measure rows (`measure_impacts`, `measure_programs`) resolve their raw
agency string. `agency_match` records how, with row counts for
`measure_impacts`:

| `agency_match` | Rows | Rule |
|---|---|---|
| `source_file` | 31,097 | the raw string is the workbook's own agency |
| `alias` | 669 | matches a same-edition Table 1.1 name or short name |
| `abbreviation` | 28 | acronym match within the portfolio (rule 3) |
| `alias_other_year` | 54 | matches the nearest other edition's alias |
| `name_prefix` | 46 | a measure-title row whose text starts with an agency ("APRA - supporting …") |
| `source_file_fallback` | 767 | the raw string is a row label, not an agency ("Administered receipt/payment", a footnote, a measure title), so the row is attributed to the workbook's agency |
| `as_published` | 46 | reads as an agency name (ends in Agency/Commission/Office…, or is a Department) but matches nothing, so it is kept as printed |

### 5.3 Units and signs

- `amount_m = amount_thousands / 1000`. Budget Paper headline figures are
  already $m.
- Measures: payments + = more spending, − = saving; receipts + = more
  revenue. PBS Table 1.2 and the Budget Paper tables use the same sign.
- `bp2_*` totals include a receipt measure's "related payments" table,
  and exclude "nfp" (not for publication) amounts; `bp2_has_nfp` flags
  that case.

### 5.4 De-duplicating measure figures

Table 1.2 is published per workbook, and two conventions print the same
money twice: a portfolio's table includes another portfolio's agency
(Treasury paying the states for a Health measure), and a department's
table lists every agency in its portfolio, each of which lists itself
again. Two passes remove the copies:

- **Pass 1, raw names** (`dedupe_measure_impacts.py`): 1,256 rows,
  $69.0bn gross.
  - Rule 1: an agency's own workbook is authoritative for that agency. A
    row naming agency X from another workbook is dropped when X's own
    workbook reports the same (measure, edition, direction).
  - Rule 2: where names don't resolve, identical year-by-year profiles
    for the same agency in several workbooks keep only the copy from the
    workbook naming the fewest agencies.
- **Pass 2, normalised names** (`normalise_db.dedupe_impacts`): 363 rows,
  $0.9bn gross. The same two rules, keyed on the cleaned agency names.
  This catches copies whose raw spellings differed (the NDIS Commission's
  $209m listed under two names).

`measure_programs` holds no amounts and is not de-duplicated.

### 5.5 Measure → program

A measure row names a program only by number, and numbers get reused for
different programs over time. `program_name`/`outcome_number` are
resolved from `program_expenses` rows with:

- the same edition (else the same budget year);
- the same normalised agency;
- the same program number.

An "X.0" departmental row means the outcome's departmental funding as a
whole: "Departmental (Outcome X)". Resolved: 12,171 of 12,677.
`program_id` follows from the resolved name, portfolio and agency.

### 5.6 The figure for each year (`series.py`)

`program_expense_series` takes, per program and fiscal year, the first of:

1. a PAES "Actual" (`estimated_actual` from a MYEFO edition);
2. a Budget "Estimated actual";
3. that year's PAES `revised_estimate`;
4. the latest Budget's `budget`/`forward_estimate`.

Exceptions:

- The 2022-23 October Budget's and 2022-23 MYEFO's estimated actuals are
  never used. They are restatements made during the 2022 changes of
  government and portfolios, and later figures supersede them.
- A zero actual never beats a non-zero one. A PAES sometimes restates a
  restructured program's prior year as 0: NDIS 2020-21 in the 2021-22
  PAES, against $14.1bn in the 2021-22 Budget.

The same function serves the website (`views.py` imports it) and the MCP.

`program_estimates` (each edition's own figures) drops a PAES's `budget`
figure for a year when the same PAES gives a `revised_estimate` for it.
Defence's PAES print the Budget's figure beside the revised one, which
doubled Defence (+$60bn in 2025-26) whenever a MYEFO edition's rows were
summed. The Budget figure remains in its own Budget edition.

### 5.7 Program identity (`derive_db.build_programs`)

Programs drift: names change case or punctuation, programs move between
portfolios and departments, and some are renamed. The model keeps each
published stream as a **unit** and records **links** between units. A
program is a set of units joined by merged links.

**Name key.** Names are compared after `fold()`: case, punctuation,
"&"/"and" and "programme"/"program" are ignored. Renames are compared on
word stems (the first five letters of each significant word).

**Do two units overlap or follow each other?** (`_overlap_kind`)

- **Concurrent:** both still forecast non-zero amounts (budget year or
  forward years) in two or more of the same editions.
- **Sequential:** one ends where the other begins. They may share
  editions only where the old portfolio restates past figures (a
  handover), or be separated by a gap of at most two editions.
- **Gap:** one starts more than two editions after the other ends.

**Link types**

| Type | Merged | Rule | Count |
|---|---|---|---|
| `name_variant` | yes | same folded name, same portfolio and agency, sequential | 18 |
| `moved` | yes | same folded name, different portfolio or agency, sequential | 877 |
| `moved` (not merged) | no | as above, but the old agency keeps reporting other programs afterwards (so a different agency may have picked up the name) and the amounts don't carry on (< 50% alike over the shared years) | 10 |
| `renamed` | yes | different name; same agency, outcome number and program number; the new name starts between just after the old one's first edition and two editions after its last; not concurrent; and either name similarity ≥ 0.5, or the new name starts in the very next edition with amounts ≥ 90% alike over at least two shared years ("Commonwealth Grant Scheme" → "Core Commonwealth Funding for Teaching and Learning in Higher Education", program 2.1, 2024-25: $8,033m then $8,039m) and neither is a catch-all ("Other Administered") | 63 |
| `concurrent_same_name` | no | same folded name, concurrent: separate programs sharing a name (agencies' shares of the submarine program). Sum them for a combined total. | 10 |
| `curated_successor` | no | hand-checked in `related_programs.py` (Administrative Appeals Tribunal → Administrative Review Tribunal) | 1 |
| `candidate_successor` | no | a program ends and another starts nearby in the same agency or portfolio. Scored 0.45 × name similarity + 0.2 × same outcome + 0.15 × same program number + 0.2 × amount continuity; kept if ≥ 0.45 with name similarity ≥ 0.25 (top 3). Also: same name reappearing after a gap. | 109 |

**Constraints**

- Generic labels ("Program Support for Outcome 1", "Other Administered",
  "Departmental…") are never linked across agencies.
- Merges are applied in confidence order, and a merge that would put two
  concurrent units into one program is refused. This stops a chain of
  moves from indirectly joining separate programs.
- A unit already continued by a merged link isn't searched for
  successors.

**Combining figures.** Within a program, units never run side by side.
So when two units report the same (edition, year, estimate type), it's a
handover restatement, and the larger figure is kept, never the sum. The
MCP's `combine_with` applies the same rule to programs combined on
request, but sums programs that forecast side by side.

**Result:** 585 programs, of which 300 are a single unit; 229 combined by
moves, 19 by renames, 4 by name variants, and 33 by several kinds.
`program_id` is a hash of the earliest unit, so it's stable while history
doesn't change.

Worked example: "Reducing Australia's greenhouse gas emissions".

- It moved from Environment and Energy, via Agriculture, Water and the
  Environment and Industry, Science, Energy and Resources (February
  2020), to Climate Change, Energy, the Environment and Water (July
  2022).
- It was then renamed "Reduce Australia's greenhouse gas emissions".
  DCCEEW's Budget workbooks used the new name from 2023-24, while its PAES
  still used the old one.
- Seven units join into one program with one figure per year from
  2016-17 to 2029-30.

#### Portfolio today (`derive_db.build_portfolio_now`)

`programs.portfolio_now` is the portfolio each program's work sits in
today. It lets a portfolio be followed back across machinery-of-government
changes. In March 2022, Education, Skills and Employment held schools,
higher education, skills and employment. Today's Education holds only the
first two.

A program still reported in the latest round keeps its portfolio. A
ceased program takes the first of these that applies
(`portfolio_now_basis`):

1. `outcome`: the current portfolio of at least 80% of the money in the
   other programs of its agency and outcome when it was last reported.
   For example, DESE's Departmental (Outcome 1) and (Outcome 2) map to
   Education, and Outcomes 3 and 4 to Employment and Workplace Relations.
2. `successor`: its successor's (curated, candidate or unmerged move).
3. `agency`: its agency's portfolio today, or else the dominant portfolio
   of the agency's other programs at the time.
4. `unchanged`: its own, if that portfolio still exists.
5. `portfolio`: where at least 80% of its old portfolio's programs went.

The MCP's `summarise_expenses(portfolio_as='today')` and
`compare_budget_rounds` group by it. Per-agency items, purchase of
services and tagged transfers follow the agency's main portfolio today.

### 5.8 Measure lineages (`derive_db.build_measure_relations`, `_lineages`)

Each phrase italicised in a write-up (`measure_text_related`) is resolved
to a measure, after stripping punctuation carried over from the sentence
("…titled Inclusion Support Program – supplementary funding."; 13% of
phrases):

- If the text names the edition just before the title ("the 2023-24 MYEFO
  measure titled X"), that edition is used: `cited_edition`, 1,313.
- Otherwise the latest earlier measure with that name is used:
  `latest_earlier_name_match`, 337.
- Phrases that match no measure (often program names) are dropped.

A **lineage** groups measures connected by citations that continue one
thread. A citation counts when:

- the names share the same title before " - ", or ≥ 34% of their
  distinctive words; or
- the citation is specific: the citing measure cites at most two
  measures, and the cited one is cited by at most three;

and it isn't to a differently named measure of the same edition (a
funding offset or sister measure: "Attorney-General's – reprioritisation"
offsetting four others chained the submarine program to the Central
Australia plan).

Umbrella measures ("Strengthening Medicare") are cited by dozens of
unrelated measures; following every citation produced a 211-measure
blob. All citations remain in `measure_relations` either way. 1,673
measures are in a lineage, the largest the 47-measure state-by-state
Infrastructure Investment Program.

### 5.9 Measure kind

`measure_summary.measure_kind` is keyword-based, applied to the measure
name first and then its first sentence. The first match wins: reversal →
deferral → saving → extension → additional_funding → new_or_other. It is
a guide, not an official classification.

### 5.10 Spend vs saving (`measure_summary`)

Payments are netted per agency over all years. Agencies with a positive
net payment make up `payments_spend_m`; those with a negative one make up
`payments_saving_m`. A measure with both is "mixed": it funds something
partly by saving elsewhere.

### 5.11 Latest round

`editions.is_latest` marks the most recent edition ingested; the MCP
names it in its instructions so "current" doesn't depend on a model's
training date. A program's "latest estimates" are the budget-year and
forward figures from the latest edition that reports it. If that isn't
the latest round, the program may have ended, or continue under another
name (see its `candidate_successor` links).

### 5.12 Expenses reported only at outcome level (`parse_pbs.parse_outcome_sheet`, step 6)

Some agencies allocate administered expenses to programs but report other expenses only in the outcome's summary block(s) below the programs:

- their own running costs (Employment, Agriculture, Health, DVA…);
- payments to corporate entities (Industry: CSIRO, ANSTO…, shown as "Less payments to corporate entities" inside programs and added back in the summary);
- administered expenses in an untotalled block (DVA Outcome 3).

From the last summary block before the outcome total, the parser takes three components:

| Component | Amount | Recorded as |
|---|---|---|
| departmental | the "Departmental total" row (or the sum of its departmental lines), less departmental lines already inside programs | "Departmental (Outcome N)", `N.0` (the name the measure tables use) |
| corporate payments | summary payments to corporate entities, less those already inside programs | "Payments to corporate entities (Outcome N)", `N.CE`; tagged as transfers (§5.14) |
| other administered | the summary's "Administered total", less administered program amounts and the corporate component | "Administered, not allocated to programs (Outcome N)", `N.A` |

A component is never negative. A negative one is a balancing artefact, so it's dropped:

- a summary that belongs to another table (DAFF's October 2022-23 PBS keeps the former department's zeroed tables under the same outcome numbers; DESE's 2021-22 PAES carries ARC's);
- one that cancels another component (Industry's 2025-26 PAES programs already hold their departmental costs).

The parser then takes the **smallest set** of the remaining components that explains the gap between the printed outcome total and the programs, and adds them at the summary's own amounts:

- in every year whose printed total is plausible (the DHDA 2026-27 PBS prints 2027-28 Outcome 3 as $464bn, a duplicated digit);
- within the larger of the rounding allowance and 0.25% of the outcome total (DVA's 2029-30 Outcome 1 total is $1.8m off its own lines; Health's 2024-25 PAES programs exceed its administered summary by $11–13m a year);
- except that, with four or more years, one year may be off by up to 1% (DVA's 2025-26 PAES: $31m in 2025-26 only);
- allowing for **one program line the summary leaves out**, when that line's amount explains the residual in every year (Health's 2024-25 PAES: "Aged Care Act 2024" is in program 3.2's total but not Outcome 3's). The line must be administered and not equal to a component, so a component can't be confirmed by a line standing in for itself. The check then reports the outcome as `documents_differ` (§5.16).

**Other layouts handled in the parser**

| Layout | Example | Handling |
|---|---|---|
| One outcome's table across several sheets | DVA: programs on two sheets, summary and total on a third | Programs from earlier sheets count towards the gap; a title-less summary sheet is recognised by its "Total expenses for Outcome N" |
| Several outcomes' tables on one sheet | FCA 2018-19: Tables 2.1, 2.4, 2.6, 2.8 | The sheet is split at each title naming a new outcome |
| Programs ending in "Administered total" / "Departmental total" rather than a program total | NDIS Quality and Safeguards Commission | Each takes the sum of its lines, when that makes the outcome add up |
| No program headings at all | Department of the Senate | One program, "Budgeted expenses for Outcome N", as earlier editions named it |
| A total label wrapped over two rows ("Total expenses for" / "Program 2.1") | Immigration 2017-18 | Joined into one total row |
| The same program number twice in a table | CSIRO 2021-22: old Program 1 for the estimated actual, new Program 1 for later years | The blocks' figures are added; the later name is kept |
| A title naming the wrong outcome | AGD 2020-21 PAES: Table 2.2.1 titled "Outcome 1" over programs 2.1–2.3 | The program numbers and table number outvote the title |
| PAES column years mislabelled | DVA 2021-22 PAES: four columns headed "2021-22" | Years are recomputed from position, anchored on the revised-estimate column (the Budget column is used where there is one) |

### 5.13 Expense lines and appropriation types (`parse_pbs.parse_outcome_sheet`)

Every row above a program's total row is stored in `program_expense_lines`, with:

- the **appropriation type**, from the line's label or the heading it sits under: ordinary annual services, special appropriation, special account, payment to corporate entities, expenses not requiring appropriation, own-source revenue, departmental;
- the **side** (administered or departmental);
- the **footnote** the label points to.

The appropriation type describes how a line is funded *that year*. The same activity can change type: the ECEC Worker Retention Payment was paid under a special appropriation in 2024-25 (inside the *A New Tax System (Family Assistance)* line) and from the *Wage Justice for ECEC Workers (Special Account) Act 2024* account from 2025-26, as the Education PBS footnote says. So appropriation type is never used on its own to decide anything.

Some agencies publish a program twice, in the outcome table and a more detailed "program components" table on another sheet. Each is a full breakdown of the same money. `is_primary` marks one per program: a sheet whose lines sum to the program total in every year (preferring more lines), else the sheet with most lines. Always filter on `is_primary = 1`.

`reconciles` says whether a sheet's lines sum to the program's total. About 96% of programs reconcile in every edition.

### 5.14 Transfers between Commonwealth entities (`transfers.py`)

Summing program expenses across entities counts money twice when one entity pays another that reports the spending itself. The Budget's total expenses are consolidated and count it once. The source documents don't mark these lines consistently, so they're identified at ingest. Each tag records how it was identified, its confidence and its evidence in words.

**Types**

| `transfer_type` | Example | Where it's recorded |
|---|---|---|
| `special_account_transfer` | Treasury credits the Medicare Guarantee Fund ($59.5bn in 2026-27); Health pays MBS and PBS benefits from it | on the payer's line |
| `payment_to_corporate_entity` | Health → NDIA ($42.3bn); Infrastructure → ABC, SBS, CASA…; Climate Change → ARENA, CEFC… | on the payer's line |
| `purchase_of_services` | DVA, NDIA… buy services from Services Australia; agencies pay the DTA, ATO… for services | on the seller (`service_receipts`): the buyer's cost sits inside its departmental supplier expenses, not on a line of its own |

**The receipts-side signal.** A receiving entity's resource statement (Table 1.1) shows money from other entities, but not from where or for which program:

- non-appropriation receipts (special accounts);
- "amounts from portfolio department" or "related entities";
- "total funds from government" (corporate entities);
- for services, "Receipts received from other entities for the provision of services", or "Total revenue received from related entities for the provision of services".

**How a line is tagged** (`method`, strongest first):

1. **`matched`** (Budget editions). A payer's expense line equals a receipt on another entity's resource statement, in both the budget year and the estimated-actual year:
   - exactly; or
   - within 0.1% when the receipt says it's from a related entity / the portfolio department (Health's NDIS line is $0.8m off the NDIA's receipt); or
   - as the dominant component of a non-appropriation receipt that also holds a constant other amount. Health's receipts are the Medicare Guarantee Fund line plus exactly $650m from the Medical Research Future Fund in both years.

   Amounts alone are not enough; at least one piece of evidence is needed too:
   - the line names the receiver;
   - it's a payment-to-corporate-entities line;
   - both entities are in one portfolio and the receipt says it's from the portfolio department or related entities;
   - for special-account and component matches, the line must name the receiver or be at least $1bn. Small special-account amounts coincided across unrelated agencies during testing.
2. **`rule`.**
   - **Recurring transfers** that some editions' layouts hide from matching (`TRANSFER_RULES`): Treasury's Medicare Guarantee Fund line, and the Social Services/Health NDIS program's funding of the NDIA.
   - **Payment-to-corporate-entities lines that name an entity in the data.** A line that names no entity is resolved from the payer's own resource statement, which lists its payments per corporate entity. The rule finds the combination of listed entities that adds up to the line in the budget year, allowing $1k of rounding per entity, and when several fit takes the one that also matches the year before. Resource statements are on an appropriations basis and expense tables on an accrual basis, so a budget-year-only fit is accepted only when it's the only one, at medium confidence. If no combination fits, but every corporate entity the payer lists reports its own expenses, the line is still excluded (medium confidence, receiver "one or more of: …"), because wherever the money went it is counted there. Lines that merely subtotal named lines below them are skipped.
3. **`propagated`.** The same line (agency, program, label) was matched in another edition. This covers PAES editions, whose resource statements aren't laid out for matching.

**Exclusion policy.** `excluded = 1` only when the receiver is identified and reports its own expenses in the same edition. Otherwise the line stays in totals, tagged, with confidence `low`. In 2026-27 that's $0.4bn: Health's and PM&C's unnamed corporate payments, whose workbooks don't list their entities in a readable form.

**Result (2026-27 Budget, 2026-27):**

| | $m |
|---|---|
| program expenses | 952,401 |
| transfers excluded | −106,326 |
| purchases of services | −1,269 |
| **net** | **844,806** |
| Budget Paper No. 1 total expenses | 833,300 |

The remaining 1.4% gap is accounting adjustments in program tables, and transfers not identified. Before tagging, the gap was 14%. Earlier Budgets: $45–96bn of transfers each.

**How it reaches users.**

- `program_estimates.transfers_m` and `program_expense_series.transfers_m` carry the excluded amount per program and year.
- The MCP's `summarise_expenses` excludes transfers by default (`transfers='include'` for the plain sum) and reports gross totals, what was excluded, and the largest tagged lines with their confidence.
- `get_program` shows a program's expense lines and transfer tags with their evidence.
- `list_transfers` lists the tags.

The instructions ask the model to pick the treatment for the question and say which it used:

- **excluding transfers** answers "how much does government spend" and whole-of-government or portfolio totals;
- **including them** answers "what does this agency administer", or reproduces an agency's own published totals.

**Known gaps**

- Matching only uses Budget editions; PAES rely on rules and propagation.
- Purchases of services are only known per agency (not program) and only for the two years a resource statement covers.
- Some large receipts with no identified payer are listed for review rather than tagged: Finance's non-appropriation receipts ($68bn), the National Blood Authority's ($2.4bn, partly from states), the NIAA's ($1bn).
- **Payments to corporate entities with no identified receiver are counted twice in totals.** They're tagged as transfers, but stay in totals because the receiver can't be shown to report the same money:
  - Industry's "Payments to corporate entities (Outcome 1 summary)", added by §5.12 from the outcome summary: $1,542.5m in 2026-27, to CSIRO, ANSTO, the National Reconstruction Fund Corporation and others. Those entities report their own expenses, so the amount is double counted in whole-of-government and portfolio totals.
  - Health's "Payments to corporate entities" in program 1.1: $410.8m in 2026-27.
  - The likely fix is to read each department's list of corporate payments from its resource statement (Table 1.1), where the receivers are named, and match them like other transfers. Until then, `summarise_expenses` lists them among the tagged lines left in totals.

### 5.15 The Contingency Reserve (`build_bp1_db.py`)

The Budget's total expenses include the Contingency Reserve: provisions for decisions taken but not yet announced, the conservative bias allowance and other amounts not yet allocated to agencies. No agency reports it, so it's ingested from Budget Paper No. 1, "Expenses and Net Capital Investment", table "Summary of expenses – other purposes", row "Contingency reserve" ($m). It's a program "Contingency Reserve" (program number `CR`) in portfolio and agency "Whole of Government" / "Contingency Reserve". Each Budget gives the year before the budget year (estimated actual), the budget year, and three forward years. `SOURCES` in the script lists each Budget's document, page and download URL:

- Statement 6 in most years; Statement 5 in 2019-20, the 2022-23 March Budget and 2025-26.
- The whole paper for 2017-18, 2018-19 and 2023-24, which are only published that way.

MYEFO editions aren't covered, so MYEFO-based figures carry no reserve.

With it, program expenses net of transfers run a steady $15–17bn (about 2%) a year above the Budget's total expenses in the 2026-27 Budget, for 2025-26 to 2029-30. Without it, the gap drifted from +$19bn to −$6bn as the reserve grows. The steady remainder matches items agencies expense under accounting standards that the Budget treats as "other economic flows": DVA's revaluations of its compensation liabilities and the ATO's bad and doubtful debts and remissions ($13–22bn a year). That attribution is inferred from the program names and the reconciliation, not stated in the Budget Papers.

### 5.16 Checking against published totals (`check_totals.py`)

Each PBS/PAES publishes totals on the same basis as our program figures, so the build checks against them (`total_checks`, `entity_reported_totals`):

- **outcome:** the sum of an outcome's programs vs the table's printed "Total expenses for Outcome N", in every year printed;
- **entity:** the sum of an entity's programs vs its reported total expenses, i.e. departmental (income statement "Total expenses") plus administered (schedule of income and expenses administered on behalf of Government).

Portfolios have no published expense total: Table 1 "Portfolio Resources" is resourcing. Whole of government is on a different basis (§5.15). So neither is checked.

**Statuses**

| Status | Meaning |
|---|---|
| `match` | within rounding |
| `parse_short` / `parse_over` | our programs fall short of / exceed the document's own figure: something to fix |
| `documents_differ` | the PBS's own tables disagree: our programs equal the printed outcome totals but those don't add up to the entity's reported total; or a printed outcome total leaves out an expense line its programs include (named in the note); or a hand-checked case in `KNOWN_OUTCOME_DIFFERENCES` |
| `source_error` | a printed total that can't be right, with no patch yet (including a printed zero against material programs, e.g. DSS's 2021-22 estimated-actual totals) |
| `source_incomplete` | the published workbook doesn't hold all the entity's programs (`SOURCE_INCOMPLETE`: Treasury's 2018-19 PAES lacks programs 1.5–1.10, ~$105bn) |
| `corrected` | a printed total corrected by a patch (`OUTCOME_TOTAL_CORRECTIONS` in `pipeline/patches/`), which our programs match |
| `no_outcome_totals` / `no_reported_total` | nothing to compare against |

**How the checks are made**

- A printed outcome total is read from the outcome's own sheets, then from sheets with no programs (a summary-only continuation). It's never read from another outcome's sheet: Federal Court 2023-24's Table 2.4.1 ends in "Total expenses for Outcome 1", and AWE's 2020-21 PAES has a mislabelled subtotal.
- An entity's status follows from its outcomes:
  - any outcome with a parse failure → `parse_short` / `parse_over`;
  - every outcome verified → `documents_differ`;
  - otherwise → `no_outcome_totals`, naming the outcomes with no printed total.

`EXPLAINED` records known reasons. Defence's program cost summaries net write-down reversals off departmental expenses (a gain in its income statement, $1.03bn in 2026-27). Its administered programs are net of administered revenue (military superannuation contributions, $1.13bn). Its reported total is gross.

**Results, all editions**

| | Before the parser fixes | Now |
|---|---|---|
| Outcome-years where our programs differ from the printed total (`parse_short` / `parse_over`) | 279 | 70 |
| Entity-years (budget year) where our programs differ from the reported total because of our parse | 31 | 4 |

Of the 11,456 outcome-years checked, 11,298 match and 1 is `corrected`. 48 are `documents_differ` and 19 are `source_error`.

The remaining 70 are mostly a few $m in one or two years, which look like the documents' own inconsistencies but haven't been checked by hand. The largest:

- DAFF October 2022-23 O1: one year, $413m;
- DVA 2019-20 PAES O1: one year, $337m;
- Infrastructure October 2022-23 O3;
- AGD 2021-22 PAES O2: one year;
- NIAA 2021-22 PAES O1: programs exceed the summary by $66–179m;
- AFSA 2019-20: $41m a year.

**2026-27 Budget results**

- 744 of 748 outcome checks match, and one is `corrected`: Health's printed 2027-28 Outcome 3 total of 464,303,678 has a stray digit. Patch `dhda_2026_27_outcome3_total_typo` corrects it to 46,430,368, the table's own programs plus departmental lines. The remaining exceptions are CASA's Outcome 1, $1–14m over in three years.
- Entity level: no `parse_short`.
- Agencies that report a total report $958.2bn; our programs for the same agencies sum to $954.5bn. The difference is the `documents_differ` / `no_outcome_totals` cases: Defence $2.15bn, the Future Fund Management Agency $0.78bn, ARENA $0.31bn, Industry $0.23bn, Climate Change $0.23bn…

## 6. Checking a change

- `python3 -m pytest tests/` covers the parsers and the pure functions
  here: file renaming, agency-name keys, acronym matching, figure
  selection, and how units overlap.
- For pipeline changes, rebuild and diff the tables against the previous
  database (`ATTACH` and `EXCEPT`). Then replay a fixed sample of website
  API calls and compare responses; the website reads the `*_raw` columns
  and should only change where a fix is intended.
- `normalise_db.py` prints the `agency_match` counts and any unresolved
  strings; `derive_db.py` prints link and program counts. Large swings in
  either are worth a look.
