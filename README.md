# AI Investment Tracker

Tracks what 15 insurance and health-insurance companies disclose about AI, from SEC filings and earnings call transcripts, and scores each company's AI adoption.

## Layout

```
.
├── src/agentic_ai/
│   ├── data_pipeline/     # SEC EDGAR filings + earnings call transcripts (run.py is the CLI)
│   ├── ingestion/         # Worker: chunks and embeds new files, then runs both analysis workflows
│   ├── analysis/          # Disclosure flow (extract, judge, link, timeline) and KPI evidence (assess, check, measure)
│   ├── kpis/              # KPI definitions and calculation (Base Score, Time Efficiency Gain)
│   ├── database/          # PostgreSQL + pgvector access and migrations
│   ├── api/               # FastAPI app and JSON API
│   ├── evals/             # Retrieval and LLM-answer evals
│   ├── prompts/           # LLM prompts (.md)
│   ├── pipeline.py        # One command: download, ingest, analyse
│   └── config.py          # Loads .env, configs/*.yaml, prompts
├── configs/               # Pipeline, ingestion, extraction and KPI settings
├── frontend/              # Web app templates and static files
├── data/{raw,processed}/  # Source and derived data (not committed)
├── evals/                 # Answer set and hard cases; scorecards in evals/results/ (not committed)
├── scripts/               # Start script and database backup
├── tests/                 # pytest (no API calls needed)
├── logs/                  # Run logs (not committed)
└── pyproject.toml
```

## Setup

### What you need

- **Python 3.12** (3.10 or later works; Python 3.14 can be blocked by Windows Application Control).
- **PostgreSQL 18 with the pgvector extension.**
- **An OpenRouter API key** for the LLM stages, **an Alpha Vantage API key** for transcripts, and a name and email address for the SEC's user-agent rule.
- **About 5 GB of disk**: roughly 2 GB of downloaded documents, 2 GB of database and 210 MB of embedding model for the 15 companies.

### 1. Install PostgreSQL and pgvector

- **Windows:** install PostgreSQL 18 with the EDB installer (https://www.postgresql.org/download/windows/), then build or install pgvector following its Windows instructions (https://github.com/pgvector/pgvector#windows). `scripts\start.ps1` expects the service name `postgresql-x64-18`.
- **macOS:** `brew install postgresql@18 pgvector`
- **Ubuntu/Debian:** `sudo apt install postgresql-18 postgresql-18-pgvector` (from the PostgreSQL apt repository).

### 2. Create the database

```powershell
psql -U postgres -c "CREATE DATABASE ai_investment;"
```

The first migration runs `CREATE EXTENSION vector`, which needs a superuser (the `postgres` user is fine). The evals create `ai_investment_eval` and the tests create throwaway databases, so the user in `DATABASE_URL` also needs the `CREATEDB` privilege.

### 3. Install the project

```powershell
git clone https://github.com/PranoyRathore/ai-investment-tracker.git
cd ai-investment-tracker
uv venv --seed --python 3.12 .venv     # or: python -m venv .venv
.venv\Scripts\activate                 # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
```

### 4. Configure

```powershell
copy .env.example .env                 # macOS/Linux: cp .env.example .env
```

Fill in `DATABASE_URL`, `OPENROUTER_API_KEY`, `SEC_USER_AGENT` and `ALPHAVANTAGE_API_KEY`. Company list, models and prompts live in `configs/`.

### 5. Create the tables and check the install

```powershell
python -m agentic_ai.database.connection   # applies the migrations in src/agentic_ai/database/migrations/
pytest                                     # no API calls; database tests use throwaway databases
```

### 6. First run

The documents aren't in the repository, so a new install starts empty. One command does everything, from downloading to analysis:

```powershell
python -m agentic_ai.pipeline
```

| Step | What it does | Time |
|---|---|---|
| 1. download | SEC filings and earnings call transcripts into `data/raw/` | SEC filings come down in one run (throttled to the SEC's rate limit). Transcripts are limited to about 25 a day on a free Alpha Vantage key, so re-run daily until the backfill finishes. |
| 2. ingest | Chunks and embeds every new file | About 7.5 hours for all 15 companies on a local model (the weights download into `models/` on first use). |
| 3. analyse | KPI flow, then disclosures for earnings calls, 10-Ks, 10-Qs and 8-Ks | Several hours; uses OpenRouter credit. |

- Every step skips work already done and every LLM answer is cached, so if a run stops (a network error, credits used up), the same command continues where it left off.
- `--estimate` counts the extraction calls analysis would make without making them; `--tickers TRV UNH` limits the run to some companies; `--skip download` or `--only analyse` runs part of it.
- Logs: `logs/pipeline_run.log`.

Then open the web app with `uvicorn agentic_ai.api.main:app` at http://localhost:8000.

After that, `scripts\start.ps1` starts the worker and the web app together. The worker picks up new files in `data/raw/` and puts documents first seen on or after `analysis.documents_since` (in `configs/ingestion.yaml`) through both analysis workflows automatically.

## Data pipeline (SEC filings + earnings call transcripts)

Downloads 10-K (with any EX-13 annual report), 10-Q and earnings 8-K (Item 2.02, with EX-99 press releases) filings from SEC EDGAR, plus earnings call transcripts from Alpha Vantage, for the tickers in `configs/pipeline.yaml`.

```powershell
# in .env: SEC_USER_AGENT="Your Name your@email.com" and ALPHAVANTAGE_API_KEY=...
python -m agentic_ai.data_pipeline.run                    # all companies in the config
python -m agentic_ai.data_pipeline.run --tickers PGR      # override the list
python -m agentic_ai.data_pipeline.run --only sec         # or --only transcripts
python -m agentic_ai.data_pipeline.run --only reprocess   # rebuild filing text from data/raw, no downloads
python -m agentic_ai.data_pipeline.run --only exhibits    # download configured exhibits missing from collected filings
```

- Raw downloads go to `data/raw/{sec,transcripts}/<TICKER>/`, clean text to `data/processed/{sec,transcripts}/<TICKER>/`, with a `.sections.json` file beside each filing that lists its sections as character ranges of the text, and every document is listed in `data/processed/index.csv`.
- Re-running is safe because finished documents are skipped. The free Alpha Vantage key allows about 25 requests a day, so run it daily until the transcript backfill is complete. Newest quarters are fetched first.
- Alpha Vantage quarters are **fiscal** quarters (e.g. Apple's 2025Q1 is the Oct–Dec 2024 call).
- Logs: `logs/pipeline.log`.
- Transcript checklist: `logs/transcripts_status.md`, a company × quarter grid rewritten after every run. To refresh it without downloading anything, run `--only status`.

## AI investment tracking system

The data pipeline above collects the documents; this part reads them. It has four pieces that share one PostgreSQL 18 + pgvector database (`DATABASE_URL` in `.env`):

| Piece | Command | What it does |
|---|---|---|
| Ingestion worker | `python -m agentic_ai.ingestion.watch` | Watches `data/raw/`, chunks every new file into passages and embeds them with a local model (`BAAI/bge-base-en-v1.5` through `fastembed`; the weights download once into `models/`). `--once` processes everything and exits; `--no-embed` chunks only. |
| Analysis pipeline | `python -m agentic_ai.analysis.run` | Disclosure flow (`extract`, `link`, `timeline`, `learn`) and KPI flow (`assess`, `measure`, `calculate`). `--stage find` estimates LLM calls without making any. |
| Web app | `uvicorn agentic_ai.api.main:app` | Overview, Company, Initiative, KPI Explorer, Evidence Search and Review Queue pages at http://localhost:8000, and the JSON API with docs at `/docs`. |
| Evals | `python -m agentic_ai.evals.run` | Retrieval and LLM-answer quality against the answer set (evals/answer_set.yaml), hard cases, consistency, free-text grading and reviewer agreement; writes a scorecard to evals/results/. |

```powershell
pip install -e ".[dev]"
python -m agentic_ai.database.connection                      # apply migrations
python -m agentic_ai.ingestion.watch --once --tickers TRV UNH # chunk and embed
python -m agentic_ai.analysis.run --flow disclosures --tickers TRV UNH
python -m agentic_ai.analysis.run --flow kpis --tickers TRV UNH --years 2025
powershell -ExecutionPolicy Bypass -File scripts\start.ps1     # worker + web app
```

- **Configuration, not code:** companies in `configs/pipeline.yaml`, ingestion and the embedding model in `configs/ingestion.yaml`, search terms in `configs/ai_lexicon.yaml`, models and prompt versions per stage in `configs/extraction.yaml`, and one YAML file per KPI in `configs/kpis/`.
- **Every LLM answer is cached** by its input, model and prompt version, so re-running a stage makes no new calls. Changing a prompt means bumping its `prompt_version`.
- **Every quote is checked in code** against its passage (and every TEG number against its quote). Rows that fail are kept for auditing but never shown or used.
- **Tests:** `pytest` makes no API calls. Database tests create and drop a throwaway database, and are skipped when `DATABASE_URL` isn't set.
- Logs: `logs/ingestion.log` and `logs/analysis.log`; document status, failed files and token use per run are at `/api/ingestion/status`.
- **Backups:** `python scripts/backup_db.py` writes a compressed `pg_dump` to `backups/` (ignored by git); `--restore FILE --into NEWDB` restores one into a new database. Back up after large embedding or analysis runs.

## Common tasks

- **Switch a stage's model:** change its `model` in `configs/extraction.yaml` (`<provider>:<model-id>`) and bump its `prompt_version` if the prompt changes.
- **Trace runs:** set `LANGSMITH_TRACING=true` and `LANGSMITH_API_KEY` in `.env`.
