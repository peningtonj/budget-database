# budget-database

A searchable database and web app for Australian federal budget data, built
from the **Portfolio Budget Statements (PBS/PAES)** and **Budget Paper No. 2
(BP2)** across every Budget and MYEFO edition from 2014-15 to 2026-27.

An instance of the site is hosted at https://budget-frontend-5qqf.onrender.com/

It answers questions the published documents make hard to ask:

- **Program spending over time** — Portfolio → Agency → Outcome → Program,
  with the mid-year *estimated actual* series pulled out as a first-class
  filter (`program_expenses`).
- **What a policy measure did** — its combined financial profile per agency
  and the specific programs it touched, reconstructed by taking the union of
  every agency's own Table 1.2 slice (`measure_impacts`, `measure_programs`).
- **The narrative behind a measure** — BP2's full write-up text, bullet
  components, headline financials and cross-references (`measure_text*`).
- **Topic / semantic search** over measure text, so "child care" finds a
  measure that only ever says "Early Childhood Education and Care"
  (`chroma_measures/`, a local Chroma embedding index).

## Repository layout

```
pipeline/                The data ingestion pipeline (run from the repo root)
  parse_pbs.py             PBS Outcome-table parser        -> used by build_db
  parse_measures.py        Table 1.2 measures parser       -> used by build_measures_db
  parse_bp2.py             Budget Paper No. 2 PDF parser   -> used by build_bp2_db
  build_db.py              -> program_expenses
  build_bp1_db.py          -> the Contingency Reserve (Budget Paper No. 1) as a program
  build_measures_db.py     -> measure_impacts, measure_programs
  build_bp2_db.py          -> measure_text (+ components, financials, related)
  build_agency_aliases.py  -> agency_aliases (formal <-> short agency names)
  dedupe_measure_impacts.py  drops measure rows restating another agency's figures
  normalise_db.py          -> display-ready portfolio/agency/amount_m columns, source_documents
  derive_db.py             -> programs, program_estimates, program_expense_series,
                              measure_summary, measure_relations, editions, schema_guide
  rename_source_files.py   Gives raw source files unique, descriptive names (run once per download)
  warm_sheet_cache.py      Opens every workbook once, in parallel, into the shared sheet cache
  series.py                Which figure to show per fiscal year (also used by the backend)
  build_measure_embeddings.py  -> chroma_measures/ vector index
  measure_id.py            Stable shareable id for a (measure_name, edition) pair
  portfolio_aliases.py     Portfolio-name canonicalisation (also used by the backend)
  export_program_audit.py  Ad-hoc Excel export for manual data-quality review
  patches/                 Per-source-file data-quality fixes applied by build_db

mcp_server/              MCP server over programs.db (for Claude and other MCP clients)

backend/                 Django + DRF read-only JSON API over programs.db
frontend/                Svelte + Vite single-page app that consumes the API
tests/                   pytest suite (test_measures.pdf is a fixture)
docs/                    DATA_MODEL.md (schema, derivation, every inference), KNOWN_GAPS.md (coverage limits), TODO.md

data/                    Raw source PDFs/XLSX (~833 MB, git-ignored, local only)
programs.db              SQLite build artifact (git-ignored)
chroma_measures/         Vector-search index build artifact (git-ignored)

render.yaml / Dockerfile     Deployment (Render Blueprint / container)
package_release_data.sh      Packages the data bundle for a GitHub Release
```

`programs.db`, `chroma_measures/` and `data/` are deliberately **not**
committed — see the comments in `.gitignore`. Deploys fetch a packaged copy
of the two build artifacts from a GitHub Release rather than versioning a
large binary in git history. The backend reads both from the repo root.

## Running locally

You need the two build artifacts present at the repo root first: either run
the pipeline below, or download `programs.db` + `chroma_measures.tar.gz` from
the `data-latest` GitHub Release and unpack the tarball here.

### Backend (Django API)

```sh
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python manage.py runserver
```

Serves on `http://127.0.0.1:8000`. It reads `../programs.db` and
`../chroma_measures/` directly and needs **no environment variables** for
local dev (`settings.py` falls back to dev defaults for everything). API
routes live under `/api/measures/` — see `backend/measures/urls.py`.

### Frontend (Svelte SPA)

```sh
cd frontend
npm install
npm run dev
```

Serves on `http://127.0.0.1:5173` and calls the backend at
`http://127.0.0.1:8000/api` in dev (CORS for `:5173` is allowed by default).

## Rebuilding the data

Run from the **repo root** with `data/` populated. Order matters — later
steps read tables the earlier ones create:

```sh
python3 pipeline/warm_sheet_cache.py       # open every workbook once, in parallel (cached in .cache/sheets)
python3 pipeline/build_db.py               # program_expenses
python3 pipeline/build_bp1_db.py --download # Contingency Reserve from Budget Paper No. 1 (a program)
python3 pipeline/build_measures_db.py      # measure_impacts, measure_programs
python3 pipeline/build_bp2_db.py           # measure_text*
python3 pipeline/build_agency_aliases.py   # agency_aliases
python3 pipeline/dedupe_measure_impacts.py # drop measure_impacts rows that restate another agency's own figures
python3 pipeline/normalise_db.py           # display-ready columns, source_documents
python3 pipeline/derive_db.py              # programs, estimates by round, best-figure series, measure lineages
python3 pipeline/check_totals.py           # check programs against each PBS's printed outcome and entity totals
backend/.venv/bin/python pipeline/build_measure_embeddings.py   # chroma_measures/
```

Each workbook is opened once: `parse_pbs.load_sheets()` caches its cell
values in `.cache/sheets/` (keyed by path, size and modification time), so
the three steps that read workbooks -- and later rebuilds -- reuse them.
`warm_sheet_cache.py` fills the cache in parallel; it's optional, but
makes a first rebuild several times faster. `SHEET_CACHE=0` bypasses it.

`build_measure_embeddings.py` uses the backend virtualenv because the API
reads the index with the same `chromadb` version. The embedding model
(`all-MiniLM-L6-v2`, via onnxruntime) downloads once and caches under
`~/.cache/chroma` — no API key.

See `docs/KNOWN_GAPS.md` for what the built data does and doesn't cover
(Defence's core programs are missing, agency names drift across years, etc.).

### Schema: raw vs display columns

Full reference: [`docs/DATA_MODEL.md`](docs/DATA_MODEL.md) -- every table, how it is
derived from the source documents, and every normalisation and linking rule.

Each build step stores values exactly as the source printed them, in
`*_raw` columns (`portfolio_raw`, `agency_raw`) and `amount_thousands`
($'000, the unit the workbooks use). `normalise_db.py` fills the display
columns beside them: `portfolio` (one spelling per real portfolio),
`agency` (the agency's full name, from its own Table 1.1 title) and
`amount_m` ($m). `derive_db.py` builds the tables most questions need --
see the `schema_guide` table, which marks every column `show` or `raw`.

Programs are built from `program_units` -- each stream exactly as
published (name, portfolio, agency) -- joined by `program_links` that
carry their evidence. Name variants, moves between portfolios or
departments, and renames (same agency, outcome and program number,
similar name) are merged into one `program_id` by default; same-named
programs run side by side and possible successors are recorded but not
merged, so a reader (or the MCP's `combine_with`) can combine them
deliberately.

`source_file` is a bare filename everywhere, joining to `source_documents`.
Raw files are renamed once after downloading so every name is unique and
says what it is (year, PBS/PAES, agency):

```sh
python3 pipeline/rename_source_files.py --apply   # idempotent; manifest in pipeline/source_file_renames.csv
```

## MCP server

`mcp_server/budget_mcp.py` exposes the data to Claude (or any MCP client):
programs over time, each budget round's estimates, totals by outcome /
agency / portfolio / whole of government, measures and their lineages, all
in $m with source citations. It runs on the backend virtualenv plus
`mcp[cli]` (`mcp_server/requirements.txt`):

```sh
backend/.venv/bin/pip install -r mcp_server/requirements.txt
claude mcp add australian-budget -- "$PWD/backend/.venv/bin/python" "$PWD/mcp_server/budget_mcp.py"
# or over HTTP, e.g. behind a tunnel for claude.ai:
MCP_PUBLIC=1 backend/.venv/bin/python mcp_server/budget_mcp.py http   # :8765/mcp
```

## Tests

```sh
python3 -m pytest tests/     # parse_bp2 extraction, against tests/test_measures.pdf
```

## Deployment

Two supported paths, both fetching the data bundle from a GitHub Release at
build time:

- **Render** — `render.yaml` is a Blueprint that deploys the API and the
  static frontend together. See its header comment for the one-time env-var
  setup.
- **Docker** — `Dockerfile` builds the API image (`frontend/`, `tests/`,
  `docs/` excluded via `.dockerignore`).

When `programs.db` or `chroma_measures/` change, run
`./package_release_data.sh` and follow its printed instructions to upload the
new bundle **before** pushing the code change that depends on it.
