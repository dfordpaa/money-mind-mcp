# local-data-mcp: documentation

A read-only [MCP](https://modelcontextprotocol.io) server over a local Postgres database of public market data,
plus the pipeline that fills and updates that database. The database is meant to be the **core data layer**:
other work (features, models, dashboards) reads from it and writes only into its own schema.

This is a short training project, not a commercial product. See [Data policy](#13-data-policy-and-limits).

Contents: [1 Overview](#1-overview) · [2 Architecture](#2-architecture) · [3 Data model](#3-data-model) ·
[4 Point-in-time rules](#4-point-in-time-rules) · [5 Tools](#5-tools) · [6 Connect: Docker](#6-connect-docker-setup-default) ·
[7 Connect: your own Postgres](#7-connect-your-own-postgres-install) · [8 Ingestion and update pipeline](#8-ingestion-and-update-pipeline) ·
[9 Scheduling](#9-scheduling) · [10 Building on top of the core](#10-building-on-top-of-the-core-database) ·
[10.1 News, filings, risk](#101-news-filings-and-the-downside-risk-measures) · [11 Tests](#11-tests) · [12 Troubleshooting](#12-troubleshooting) · [13 Data policy and limits](#13-data-policy-and-limits) ·
[14 File map](#14-file-map)

---

## 1. Overview

| Question | Answer |
|---|---|
| What is it? | An MCP server (stdio) with about 49 read-only tools, a Postgres database behind it, collectors that download public files, and a loader that builds the tables. |
| What data? | India: NSE daily prices (history), delivery, indices, futures and options, delisted names, Nifty index lists. US: Nasdaq listings, SEC filings and facts. Both: Yahoo daily bars with splits and dividends (unofficial). Funds: AMFI NAVs, mfapi.in history. News: Google News RSS and Yahoo Finance search-news headlines (from the first sweep onward). Filings: SEC filing records (form, 8-K items, acceptance time). |
| What does a tool return? | Values exactly as stored, the saved file each came from (with hash and fetch time), and a caveat. Ratios and indicators are computed by code in the server, never by a model. |
| What can it not do? | Write, run free SQL, or fetch anything at query time. If a date or company is not saved, the tool says what is saved. |
| Why a database, not just files? | One place that answers "what could we have known on date X" for every source, with insert-only history and a pipeline log. |

## 2. Architecture

```mermaid
flowchart LR
    subgraph Internet
        NSE[NSE archives] --- SEC[SEC EDGAR] --- YH[Yahoo chart] --- AM[AMFI, mfapi]
    end
    COL[collect.py<br/>resumable, polite] -->|files + manifest.tsv| RAW[(data/raw<br/>never committed)]
    NSE --> COL
    SEC --> COL
    YH --> COL
    AM --> COL
    RAW --> LD[loader.py + pit.sql<br/>owner role]
    LD --> PG[(Postgres<br/>explore, pit, registry, ops, build)]
    PG -->|SELECT only, read-only txn| SRV[server.py<br/>MCP over stdio]
    SRV --> CL[Claude Code]
    PG -->|read all, write schema build| BLD[Your features, models, reports]
```

- **Collectors** need the internet. **The database and the server do not**: in the Docker setup they sit on an
  `--internal` network with no route out and no published port.
- **The loader runs as the database owner** and rebuilds `explore`, `pit` and `registry` from the files every time
  (idempotent). `ops` (the run log) and `build` (your tables) are never truncated.
- **The server logs in as `mm_reader`**: SELECT only, read-only transactions, fixed parameterised queries.
- Passwords live in `.env` (git-ignored, generated on first run) and reach containers by variable name.

## 3. Data model

Five schemas. The first four are rebuilt or fixed by the pipeline; `build` is yours.

| Schema | Purpose | Written by |
|---|---|---|
| `explore` | Scratch tables, one per saved dataset, loaded exactly as the files give them. Every row carries its `file`. Also `source_file` (hash, fetch time, HTTP code, URL) and `source_licence`. | loader |
| `pit` | The point-in-time layer: issuers, instruments, tickers, observations with two clocks, corporate actions, universes, index membership, final returns, admission results. Insert-only by trigger. | loader (`pit.sql`) |
| `registry` | Registered horizons (1, 3, 6, 12 months, proposed) and rule versions (empty until registered). | loader |
| `ops` | `pipeline_run`: one row per pipeline step, kept across rebuilds. | pipeline |
| `build` | Work on top of the core. Owned by role `mm_builder`; readable by `mm_reader`. | you |

### 3.1 `explore` tables

| Table | Source | Notes |
|---|---|---|
| `nse_bhav` | NSE daily price files (udiff and legacy formats) | raw prices, series EQ and others; PK date, symbol, series |
| `nse_delivery` | NSE delivery file | delivery quantity and percent, saved days only |
| `nse_index` | NSE index closes | PE, PB, dividend yield per index per saved day |
| `nse_listing`, `nse_etf` | NSE listings, ETF list | current names only |
| `nse_delisted` | NSE delisted list | symbol, company, delisting date, type |
| `index_constituent` | Nifty index lists | current constituents at fetch time |
| `nse_fo` | NSE futures and options price file | saved days only |
| `us_listing`, `sec_ticker` | Nasdaq Trader, SEC ticker file | current names only |
| `sec_filing`, `sec_fact`, `sec_frame` | SEC submissions, company facts, frames | companies collected only; `accepted_at` is the SEC acceptance time (UTC) |
| `yahoo_bar`, `yahoo_event` | Yahoo chart API | bars, splits (num new per den old) and dividends |
| `amfi_nav`, `mf_scheme`, `mf_nav_hist` | AMFI NAV file, mfapi.in | funds are outside the original project scope |
| `source_file`, `source_licence` | provenance | one row per file; one licence record per source family |

### 3.2 `pit` tables

| Table | Key columns | Meaning |
|---|---|---|
| `source_document` | `content_hash`, `file`, `retrieved_at` | One row per saved file |
| `issuer`, `issuer_identifier` | `issuer_id`; `scheme` (ISIN, CIK), `value` | The company and its identifiers |
| `instrument`, `instrument_ticker` | `instrument_id`; `ticker`, `valid_from`, `valid_to` | A tradable line. NSE: one per ISIN. US: one per listed symbol. Ticker spans are observed spans, not exchange-declared. `in_current_listing = false` and `delisted_on` flag dead names. |
| `observation` | `instrument_id`, `field`, `value_num`, `unit`, `event_at`, `knowable_at`, `knowable_basis`, `bias_flag`, `supersedes_id` | One value with its two clocks. Fields: `close`, `volume` (NSE), `yahoo_close`, and every SEC concept as `us-gaap:Assets` etc. |
| `corporate_action` | `kind`, `ex_date`, `ratio_num`, `ratio_den`, `amount`, `knowable_at` | Splits and dividends (Yahoo, collected symbols), delistings (NSE list). Split price factor = `ratio_den / ratio_num`. |
| `final_return` | `last_bar`, `last_close`, `last_day_return` | Last saved bar of names that are gone. Not net of any delisting payout. |
| `universe_member` | `universe`, `as_of`, `instrument_id` | Names that traded on each saved day, dead ones included |
| `index_membership` | `index_name`, `valid_from`, `basis` | Current lists only, valid from the fetch date |
| `admission_result` | `test`, `dataset`, `status`, `detail` | Pass, partial, fail or not demonstrated, with the reason |
| `document` | `kind` (`filing` or `news`), `source`, `title`, `url`, `published_at`, `knowable_at`, `instrument_id`, `link_basis`, `form`, `items` | A filing or headline, knowable at its own publication time (SEC acceptance time, feed `pubDate`). `link_basis` says how it was tied to a ticker (`cik`, or `search_query:<key>`: the headline matched a search, which is not proof it is about that company). Insert-only. |
| `document_flag` | `document_id`, `flag`, `severity` | Deterministic flags a document triggered. Insert-only. |
| `registry.flag_rule` | `flag`, `scope` (`sec_item` or `title`), `pattern`, `severity`, `note` | The fixed rules. Negative severity is adverse, positive favourable. Examples: 8-K items 1.03 (bankruptcy), 4.02 (non-reliance), 3.01 (delisting notice); headlines with probe, penalty, downgrade, profit warning, fraud, default. Change a rule by editing it in `pit.sql`; it is a new version of the policy, so treat results before and after as different. |

`explore.news_item` holds every parsed headline from every sweep (a link can appear in many sweeps; the first sweep
that saw it is kept as `first_seen_at` in `pit.document`).

## 4. Point-in-time rules

These are the reason the `pit` layer exists. Follow them when you read or build.

1. **Two clocks.** `event_at` is when the thing happened. `knowable_at` is when a reader could have known it.
2. **Read through `pit.obs_as_of(t)`**, never straight from `pit.observation`. It returns only rows with
   `knowable_at <= t`. Every `pit_*` tool does this.
3. **How `knowable_at` is set:**
   - SEC facts: the SEC acceptance time of the filing that reported them (basis `sec_accepted_at`), else the filed date plus one day.
   - NSE prices: the next IST midnight after the close (basis `assumed_next_day_start_ist`). **This is an assumption**: the files carry no publication time.
   - Yahoo: next local midnight (basis `assumed_next_day_start_local`).
4. **Date-only `as_of`** means the end of that UTC day. A full timestamp is used as given.
5. **Never overwrite.** A restated value is a new observation whose `supersedes_id` points at the one it replaced. Triggers refuse UPDATE and DELETE on `pit` tables. (The loader rebuilds by dropping the schema; that is the only way rows disappear.)
6. **Raw prices.** Nothing is adjusted in storage. `pit_adjusted_series` applies splits known at `as_of`, by code.
7. **Flags travel with the data.** `bias_flag` on an observation says what is unverified (for example `raw_price_no_corp_actions`).

## 5. Tools

Every tool is read-only. Dates are `YYYY-MM-DD`.

| Group | Tools |
|---|---|
| Provenance and health | `list_sources`, `licence_status`, `data_coverage`, `admission_report`, `pipeline_status` |
| NSE equities | `nse_quote`, `nse_history`, `nse_find`, `nse_delivery`, `nse_range`, `nse_movers`, `nse_screen`, `nse_sgb`, `nse_etfs`, `nse_index`, `nse_index_rank` |
| NSE derivatives | `fo_expiries`, `fo_futures`, `fo_chain`, `fo_pcr`, `fo_max_pain` |
| Technicals | `ta_indicators`, `ta_levels`, `ta_candles` (source `nse` or `yahoo`) |
| US and SEC | `us_find`, `sec_company`, `sec_filings`, `sec_facts`, `sec_financials`, `sec_frame`, `yahoo_bars` |
| Mutual funds | `mf_search`, `mf_nav`, `mf_history`, `mf_saved`, `mf_compare`, `mf_categories` |
| Point in time | `pit_resolve`, `pit_quote`, `pit_fact`, `pit_universe`, `pit_adjusted_series`, `ca_list`, `pit_leak_check` |
| News, filings, downside risk | `news_search`, `filings_list`, `risk_snapshot`, `risk_rank`, `risk_backtest` |

Which tool for which question:

| Question | Tool |
|---|---|
| What is saved, how thin is it? | `data_coverage`, `list_sources` |
| Is the data safe to train on? | `admission_report`, `licence_status` |
| What did the close look like, knowing only what was public at time T? | `pit_quote` |
| What did Apple's reported assets look like on a past date, including restatements? | `pit_fact` |
| Who was in the market on a past day, dead names included? | `pit_universe` |
| What is this ticker or ISIN, and was it ever renamed? | `pit_resolve` |
| Price history adjusted for splits known then? | `pit_adjusted_series` |
| Did the pipeline run, and how fresh is the data? | `pipeline_status` |
| What has been said about a company, and what did it file? | `news_search`, `filings_list` |
| How risky does this stock look on date T (volatility, drawdown, tail loss, adverse news)? | `risk_snapshot` |
| Which Nifty names look riskiest on date T? | `risk_rank` |
| Does the price-only score line up with later falls? (diagnostic only) | `risk_backtest` |

The older tools (`nse_*`, `ta_*`, `sec_*`, `mf_*`, `fo_*`) read the `explore` tables directly. They are fine for
exploration but they are **not** as-of safe: use the `pit_*` tools when time matters.

## 6. Connect: Docker setup (default)

Needs Docker, bash (WSL on Windows), `openssl`.

```bash
bash run.sh up        # start Postgres, build the image, load data/raw
bash run.sh test      # smoke test over stdio
bash run.sh serve     # the MCP server on stdio (what Claude launches)
bash run.sh down      # stop Postgres, data kept        |  bash run.sh wipe  removes everything
```

Register with Claude Code in `.mcp.json` (on Windows, launch through WSL):

```json
{ "mcpServers": { "local-data": {
    "command": "wsl.exe",
    "args": ["-e", "bash", "/mnt/c/path/to/local-data-mcp/run.sh", "serve"] } } }
```

On Linux or macOS use `"command": "bash", "args": ["/abs/path/run.sh", "serve"]`.

The container `mm-postgres` keeps its data in the volume `mm-local-pgdata`. To make it start by itself after a
reboot: `docker update --restart unless-stopped mm-postgres`.

`run.sh` can be pointed elsewhere: `RAW_DIR` (data folder), `ENV_FILE` (secrets file), `IMG` (image tag).

## 7. Connect: your own Postgres install

The code reads standard libpq variables. It is tested on Postgres 17; other recent versions should work but are untested.

| Variable | Used by | Meaning |
|---|---|---|
| `PGHOST`, `PGPORT`, `PGDATABASE` | loader, server | where the database is |
| `PGUSER`, `MM_PG_ADMIN_PASSWORD` | loader | an owner or superuser (the loader creates roles and schemas) |
| `MM_PG_READER_PASSWORD` | loader, server | password for role `mm_reader` |
| `MM_PG_BUILDER_PASSWORD` | loader | password for role `mm_builder` (optional) |
| `DATA_DIR` | loader | folder of saved files (default `/data`) |

```powershell
pip install "mcp>=1.7.1,<2" "psycopg[binary]>=3.2,<4"
$env:PGHOST="localhost"; $env:PGPORT="5432"; $env:PGDATABASE="mm_local"; $env:PGUSER="postgres"
$env:MM_PG_ADMIN_PASSWORD="<owner password>"; $env:MM_PG_READER_PASSWORD="<choose>"; $env:MM_PG_BUILDER_PASSWORD="<choose>"
$env:DATA_DIR="C:\path\to\data\raw"
python loader.py      # creates explore, pit, registry, ops, build and the two roles
```

```json
{ "mcpServers": { "local-data": { "command": "python", "args": ["C:/path/to/local-data-mcp/server.py"],
  "env": { "PGHOST": "localhost", "PGPORT": "5432", "PGDATABASE": "mm_local", "MM_PG_READER_PASSWORD": "<same>" } } } }
```

Create the empty database first (`createdb mm_local`). Do not commit passwords.

## 8. Ingestion and update pipeline

```mermaid
flowchart LR
    A[collect daily] --> B[load: rebuild explore, pit, registry] --> C[test-pit: 25+ checks]
    A -. each step .-> L[(ops.pipeline_run)]
    B -.-> L
    C -.-> L
```

| Command | What it does |
|---|---|
| `bash run.sh collect nse-bhav --from 2018-01-01` | Download NSE daily price files (udiff for recent dates, legacy before). Resumable. |
| `bash run.sh collect nse-lists` | NSE delisted list and the Nifty 50/100/200/500/Next 50/Midcap 100/Smallcap 100 lists |
| `bash run.sh collect yahoo --nifty500 --us` | Yahoo history with splits and dividends for Nifty 500 and 60 US large caps |
| `bash run.sh collect sec --us` | SEC company facts and submissions for those 60 US companies |
| `bash run.sh collect news` | One sweep of Google News RSS and Yahoo search-news for the 60 US tickers and the Nifty 50. Saved as timestamped files under `news/`, never overwritten. |
| `python collect.py live [--news-every 900 --sec-every 900]` | Loop (run inside the collector container) that repeats the news sweep, refreshes SEC filing lists and fetches the newest NSE files. Stop the container to end it. Run `bash run.sh load` afterwards to see the new rows. |
| `bash run.sh update` | **Daily job**: `collect daily` (last 7 days of NSE files, lists) → `collect news` → `load` → `test-pit`. Stops on the first failure. Logged in `ops.pipeline_run`. |
| `bash run.sh refresh` | **Weekly job**: re-fetch Yahoo and SEC for tracked symbols, plus the last 14 NSE days → `load` → `test-pit` |
| `bash run.sh load` | Rebuild the tables from `data/raw` only |

Properties:

- **Idempotent and resumable.** A file already on disk is skipped. A 404 (holiday, not published) is recorded in
  `manifest.tsv` and skipped next time. Every request, success or not, is a line in `manifest.tsv`
  (time, folder, file, HTTP code, bytes, hash, type, URL); the loader copies it into `explore.source_file`.
- **Polite.** One request at a time with a 0.3 s delay (`DELAY` env var), retries with back-off on 429, 403 and 5xx.
- **The load is a full rebuild.** It is deterministic: the same files give the same tables. That is simpler and
  safer than patching; the cost is time (`ops.pipeline_run` shows how long a load takes on your machine).
- **Raw files are the source of truth.** Delete the database and `bash run.sh load` rebuilds it.
- **Adding a source:** write a fetch function in `collect/collect.py`, a parser `p_<name>` in `loader.py`
  (returns table, columns, rows), a table in `schema.sql`, add the file pattern to `PLAN`, then map it into
  `pit.sql` if it should be point-in-time. Add a check to `tests/test_pit.py`.
- **Failure handling.** `update` prints the last lines of the failing step and logs `failed`. Fix and rerun; nothing
  is half-applied because a load runs in one transaction.

Check health any time with the `pipeline_status` tool, or:

```bash
bash run.sh psql    # then: SELECT * FROM ops.pipeline_run ORDER BY run_id DESC LIMIT 10;
```

## 9. Scheduling

NSE publishes the day's file after the close (evening IST). Run the daily job once, late evening or next morning.

**Windows Task Scheduler** (PowerShell, adjust the path; run once to register):

```powershell
$a = New-ScheduledTaskAction -Execute "wsl.exe" -Argument "-e bash /mnt/c/path/to/local-data-mcp/run.sh update"
$t = New-ScheduledTaskTrigger -Daily -At 7:30am
Register-ScheduledTask -TaskName "local-data-mcp daily" -Action $a -Trigger $t
```

Weekly refresh: the same with `refresh` and `-Weekly -DaysOfWeek Sunday -At 9am`.

**cron** (Linux, WSL with cron running):

```cron
30 7 * * 2-6  cd /path/to/local-data-mcp && bash run.sh update   >> update.log 2>&1
0 9 * * 0     cd /path/to/local-data-mcp && bash run.sh refresh  >> update.log 2>&1
```

Docker must be running when the job fires, and `mm-postgres` must be up (`docker start mm-postgres`, or set a restart policy).

## 10. Building on top of the core database

Treat `explore`, `pit`, `registry` and `ops` as **read-only inputs**. Write your own tables in schema `build`.

| Role | Can read | Can write |
|---|---|---|
| `mm_reader` (the MCP server) | everything, including `build` | nothing |
| `mm_builder` | `explore`, `pit`, `registry`, `ops` | schema `build` only |
| owner (`postgres`) | everything | everything (used by the loader and pipeline log) |

Connect as the builder (Docker setup: the container has no published port, so use `docker exec` or join the
`mm-local` network; with your own Postgres use the normal host and port):

```bash
docker exec -it -e PGPASSWORD="$MM_PG_BUILDER_PASSWORD" mm-postgres psql -U mm_builder -d mm_local
```

Rules for anything built on the core:

1. **Read observations through `pit.obs_as_of(t)`** with `t` being the decision time of each row you build. A feature
   built from `pit.observation` directly can leak the future.
2. **Keep `event_at` and `knowable_at` on your derived rows**, and set `knowable_at` to the latest `knowable_at` of
   its inputs. Then your tables stay point-in-time too.
3. **Label with matured horizons only.** A label over a horizon is knowable only once the horizon has passed, and
   the registered horizons are in `registry.horizon`.
4. **Split by time, never at random**, with a gap of at least one horizon between training and validation.
5. **Respect the flags.** Filter on `bias_flag`, check `admission_report`, and do not treat a `partial` or `fail` test as
   a pass. Rows from sources whose `licence_status` is unknown are exploration data.
6. **A rebuild does not touch `build`**, but your tables reference `pit.instrument_id`, which is regenerated each load
   in the same order for the same files. If the file set changes, ids can shift: join on `instrument_key`
   (ISIN or symbol) and `venue` when you need a stable key across loads.
7. **Do not write to the core schemas.** Add a new collector and parser instead (see section 8).

Example: a point-in-time daily return table for one decision date.

```sql
-- build.returns_1m: for each instrument, the close known at t and the close 1 month later (label knowable one month on)
CREATE TABLE build.returns_1m AS
SELECT i.instrument_id, i.instrument_key,
       p0.value_num AS close_t, p1.value_num AS close_t_plus_1m,
       p1.value_num / p0.value_num - 1 AS fwd_return_1m,
       p1.knowable_at AS label_knowable_at
FROM pit.instrument i
CROSS JOIN LATERAL (SELECT value_num FROM pit.obs_as_of('2025-06-30 23:59:59+00') o
                    WHERE o.instrument_id = i.instrument_id AND o.field = 'close'
                    ORDER BY o.event_at DESC LIMIT 1) p0
CROSS JOIN LATERAL (SELECT value_num, knowable_at FROM pit.obs_as_of('2025-07-31 23:59:59+00') o
                    WHERE o.instrument_id = i.instrument_id AND o.field = 'close'
                    ORDER BY o.event_at DESC LIMIT 1) p1
WHERE i.venue = 'NSE';
```

Raw closes are not adjusted: apply `pit.corporate_action` split factors (as `pit_adjusted_series` does) before
computing returns across an ex-date.

### 10.1 News, filings and the downside-risk measures

What is collected and what is not:

| Source | Collected | Not collected |
|---|---|---|
| SEC EDGAR | Filing record per company: form, 8-K item codes, acceptance time | Filing text (archive requests need a declared contact in the User-Agent) |
| Google News RSS, Yahoo search-news | Recent headlines for 60 US tickers and the Nifty 50, from the first sweep onward | Anything older (feeds have no history), full article text |
| NSE and BSE announcement feeds | Nothing: both refuse automated clients and were not worked around | Indian filings, results, board outcomes |
| GDELT | Nothing: rate-limited (HTTP 429) | |

How it flows: `collect news` writes timestamped files → the loader parses them into `explore.news_item` → `pit.sql`
builds `pit.document` (each row knowable at its publication time) and applies `registry.flag_rule` to make
`pit.document_flag`. Filings are flagged by 8-K item code; headlines by word patterns. A flag is a pattern match, not
a judgement: "falls" in a headline is a market move, not a fundamental cause.

`quant.py` holds pure functions (no model, no randomness, no network): annualised volatility (20 and 60 days),
downside deviation, current and maximum drawdown over 252 days, historical 95% VaR and CVaR, worst 1-day and 5-day
return, count of gap-downs over 5%, 60-day momentum, and a 0-100 score:

| Component | Weight | Reaches full weight at |
|---|---|---|
| 60-day volatility | 25 | 60% a year |
| Drawdown now | 25 | 50% |
| CVaR 95% (1 day) | 20 | 8% |
| Adverse flag load, last 90 days | 20 | 6 severity points |
| Falling 60-day momentum | 10 | -30% |

Bands: 60 and above `high`, 30 and above `elevated`, otherwise `lower`. The weights and caps are a starting policy
(`quant.POLICY`, version `v1`): they were not fitted to data and not validated. The score describes how a stock has
behaved and what has been reported. It is **not** a forecast or a recommendation.

Rules the tools follow: only data knowable at `as_of` is used (the same `obs_as_of` rule as everything else); prices
are split-adjusted from corporate actions known at `as_of`; `risk_backtest` uses the price-only score (events have no
history), flags survivorship (current constituents), ignores costs, and counts as one trial, so a result there is not
evidence of predictive power.

Example calls: `risk_snapshot` with `symbol=RELIANCE, as_of=2026-12-09`; `risk_rank` with `index_name=nifty50`;
`news_search` with `symbol=AAPL`; `filings_list` with `symbol=AAPL, form=8-K`.

## 11. Tests

```bash
bash run.sh test-quant   # unit tests for quant.py, no database (15 checks)
bash run.sh test-pit
```

Runs inside the app image against the loaded database and checks that: nothing returned at `t` was knowable after `t`
(and the visible count never shrinks as `t` grows); a price is hidden before its assumed cut-off and visible after;
SEC facts appear only after their acceptance time; restatement links are valid; the insert-only triggers exist and the
reader cannot write; identifiers resolve; universes use the latest saved day on or before the date; split adjustment
applies before the ex-date and nothing is adjusted with an action not yet knowable; the admission report is honest
(licence fails, NSE timestamps fail). Exit code 1 if any check fails.

## 12. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `failed to resolve host mm-postgres` | The container is stopped. `docker start mm-postgres` (or `bash run.sh up`). Leave other projects' containers alone. |
| MCP tools do not appear | Check `.mcp.json` path; run `bash run.sh test`; restart Claude Code so it relaunches the server. |
| `update` stops at `collect` | Network or a source changed its URL. Read the last lines; rerun, it resumes. A 403 or 429 means slow down: `DELAY=1 bash run.sh update`. |
| A date returns nothing | It is not saved. Use `data_coverage` or the tool's hint, then `bash run.sh collect nse-bhav --from <date>`. |
| `pit_quote` hides today's close | By design: the close is assumed knowable at the next IST midnight. Pass a later `as_of`. |
| Load is slow or runs out of memory | The load rebuilds about millions of rows; give Docker or WSL more memory, or narrow the collected date range. |
| Passwords | In `.env` (git-ignored). Never paste them into commands, issues or commits. |

## 13. Data policy and limits

- **Training project.** The owner chose to collect public data from NSE, Yahoo, SEC, AMFI and mfapi.in for a short
  training project, not a commercial product, and to set aside the licence blockers a commercial design would
  impose. The terms of these sources were **not** read. That decision belongs to the owner and holds only for this
  use: do not redistribute the data, do not publish it, and re-read the terms before any wider use.
- **The record stays honest.** `licence_status` still reports training permission as `unknown` for every source, and
  `admission_report` still fails the licence test. Nothing marks a source as permitted that has not been read.
- **Never commit** `data/`, `.env`, or a model trained on this data. `.gitignore` excludes them.
- **Yahoo** is an unofficial endpoint and can change or disappear.
- **News and filings.** Headlines come from free third-party feeds whose terms were not read; keep them private to
  this project. NSE and BSE announcement endpoints block automated clients and are deliberately not bypassed.

Known gaps (see [ROADMAP.md](ROADMAP.md)): NSE publication times are assumed; corporate actions exist only for the
symbols collected from Yahoo and are not reconciled with a second source; index membership is the current list only;
one company can appear as two instruments when its ISIN changed; SEC facts exist only for the companies collected;
futures and options and funds are saved-day snapshots and are outside the original project scope.

## 14. File map

| Path | Role |
|---|---|
| `run.sh` | One entry point: `up`, `load`, `serve`, `test`, `test-pit`, `test-quant`, `collect`, `update`, `refresh`, `psql`, `down`, `wipe` |
| `quant.py` | Deterministic downside-risk measures and score (pure functions) |
| `tests/test_quant.py` | Unit tests for `quant.py` |
| `collect/collect.py` | Collectors (standard library only) |
| `loader.py` | Parsers and loader for `explore`; runs `pit.sql`; creates roles and grants |
| `schema.sql` | `explore` tables, `source_licence`, `ops.pipeline_run` |
| `pit.sql` | Builds `pit` and `registry` and the admission tests |
| `server.py`, `calc.py` | The MCP server and its calculations (PCR, max pain, indicators, returns) |
| `tests/test_pit.py` | Point-in-time checks |
| `Dockerfile` | Image for loader, server and tests |
| `.env.example` | Variable names only; `.env` is generated and ignored |
| `data/raw/` | Saved files and `manifest.tsv` (git-ignored) |
| `ROADMAP.md` | What each remaining gap needs |
