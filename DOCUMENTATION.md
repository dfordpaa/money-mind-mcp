# local-data-mcp: documentation

A read-only [MCP](https://modelcontextprotocol.io) server over a local Postgres database of public market data,
plus the pipeline that fills and updates that database. It answers research questions in India and the US,
reads the past as it was knowable on any date, keeps a record of news and filings, scores downside risk with
fixed rules, and maps companies into sectors and supply links. The database is the **core data layer**: other work
(features, models, dashboards) reads from it and writes only into its own schema.

This is a short training project, not a commercial product. See [Data policy](#15-data-policy-and-limits).

Contents: [1 What it can do](#1-what-it-can-do) · [2 Overview](#2-overview) · [3 Architecture](#3-architecture) ·
[4 Data model](#4-data-model) · [5 Point-in-time rules](#5-point-in-time-rules) · [6 Capabilities in detail](#6-capabilities-in-detail) ·
[7 Tools](#7-tools) · [8 Connect: Docker](#8-connect-docker-setup-default) · [9 Connect: your own Postgres](#9-connect-your-own-postgres-install) ·
[10 Ingestion and update pipeline](#10-ingestion-and-update-pipeline) · [11 Scheduling](#11-scheduling) ·
[12 Building on top](#12-building-on-top-of-the-core-database) · [13 Tests and evaluation](#13-tests-and-evaluation) ·
[14 Troubleshooting](#14-troubleshooting) · [15 Data policy and limits](#15-data-policy-and-limits) · [16 File map](#16-file-map)

---

## 1. What it can do

Capabilities are listed by what you can ask. The last column says how far each one has been checked on real data.

| # | Capability | Example question | Tools | Checked |
|---|---|---|---|---|
| 1 | **Look things up** across Indian and US markets | "RELIANCE close on 2024-01-02", "NIFTY put-call ratio", "AAPL income statement" | `nse_*`, `sec_*`, `ta_*`, `fo_*`, `mf_*`, `yahoo_bars` | All run |
| 2 | **Read the past as it was knowable** | "What could we have known about this stock on 2023-03-01?" | `pit_quote`, `pit_fact`, `pit_universe`, `pit_adjusted_series`, `pit_leak_check` | All `test-pit` checks pass, including no-leak at 8 timestamps |
| 3 | **See what the data can and cannot be trusted for** | "Is this safe to train on?" | `admission_report`, `licence_status`, `data_coverage`, `pipeline_status` | Report runs; it states its failures |
| 4 | **Keep a record of news and filings** | "What has been said about Reliance, and what did Apple file?" | `news_search`, `filings_list` | Headlines and 8-K records returned |
| 5 | **Flag adverse news and filings by fixed rules** | "Which headlines or 8-Ks look adverse?" | flags in `news_search`, `filings_list`, `risk_snapshot` | Rules fire; they are pattern matches, not judgements |
| 6 | **Score downside risk, deterministically** | "How risky does TATASTEEL look on 2026-12-09?" | `risk_snapshot`, `risk_rank` | Same input gives the same output; US and Indian names score |
| 7 | **Place a company in sectors and peers** | "Who else is in Metals & Mining? Which semiconductor names exist?" | `graph_company`, `graph_sector` | 557 companies in 54 sectors |
| 8 | **Map suppliers and customers** | "Who supplies this company, and who does it supply?" | `graph_company` | Mechanism works; **no links are loaded** until you add sourced rows |
| 9 | **Treat views and portfolio separately** | "Score what I only watch, and what I hold, apart" | `watchlist_score` | Runs for both kinds; nothing is stored |
| 10 | **Run a weekly risk review** | "Weekly review of my views and portfolio, with lower-risk peers in the same sectors" | `weekly_risk_report` | Runs; peers are a screening aid |
| 11 | **Test the scoring on a basket** | "Does it work for these US and Indian stocks?" | `bash run.sh eval` | 49 checks pass on 6 US and 6 Indian names |
| 12 | **Update itself** | "Refresh prices, news and filings daily" | `bash run.sh update`, `collect live` | Daily and weekly jobs defined; the full load takes about 46 minutes |
| 13 | **Be built on** | "Add my own features without touching the core" | schema `build`, role `mm_builder` | Roles and grants created |

**What it does not do.** It does not forecast prices, recommend trades or promise returns; the risk score describes
behaviour and reports, with weights that were not fitted or validated. It does not store a person's portfolio or
views (see [6.7](#67-views-portfolio-and-the-weekly-review)). It has no filing text and no NSE or BSE announcements,
and it has no automatic source for who supplies whom.

## 2. Overview

| Question | Answer |
|---|---|
| What is it? | An MCP server (stdio) with 53 read-only tools, a Postgres database behind it, collectors that download public files, and a loader that builds the tables. |
| What data? | India: NSE daily prices from 2010 (about 2,200 saved trading days), delivery, indices, futures and options, delisted names, Nifty index lists. US: Nasdaq listings, SEC filing records and facts for 60 large companies. Both: Yahoo daily bars with splits and dividends (unofficial). Funds: AMFI NAVs, mfapi.in history. News: Google News RSS and Yahoo Finance search-news headlines from the first sweep onward. |
| What does a tool return? | Values exactly as stored, the saved file each came from (with hash and fetch time) where it applies, and a caveat. Ratios, indicators and scores are computed by code in the server, never by a model. |
| What can it not do? | Write, run free SQL, or fetch anything at query time. If a date or company is not saved, the tool says what is saved. |
| Why a database, not just files? | One place that answers "what could we have known on date X" for every source, with insert-only history and a pipeline log. |

## 3. Architecture

```mermaid
flowchart LR
    subgraph Internet
        NSE[NSE archives] --- SEC[SEC EDGAR] --- YH[Yahoo chart and news] --- GN[Google News RSS] --- AM[AMFI, mfapi]
    end
    COL[collect.py<br/>resumable, polite] -->|files + manifest.tsv| RAW[(data/raw<br/>never committed)]
    NSE --> COL
    SEC --> COL
    YH --> COL
    GN --> COL
    AM --> COL
    RAW --> LD[loader.py + pit.sql<br/>owner role]
    LD --> PG[(Postgres<br/>explore, pit, registry, ops, graph, build)]
    RAW --> GL[graph_loader.py<br/>seconds, optional CSVs]
    GL --> PG
    PG -->|SELECT only, read-only txn| SRV[server.py + quant.py<br/>MCP over stdio]
    SRV --> CL[Claude Code]
    PG -->|read all, write schema build| BLD[Your features, models, reports]
```

- **Collectors** need the internet. **The database and the server do not**: in the Docker setup they sit on an
  `--internal` network with no route out and no published port.
- **The loader runs as the database owner** and rebuilds `explore`, `pit` and `registry` from the files every time
  (idempotent). `ops` (the run log) and `build` (your tables) are never truncated. `graph` is rebuilt by its own
  loader, in seconds, so it can be refreshed without the long load.
- **The server logs in as `mm_reader`**: SELECT only, read-only transactions, fixed parameterised queries.
- Passwords live in `.env` (git-ignored, generated on first run) and reach containers by variable name.

## 4. Data model

Six schemas. The first five are rebuilt or fixed by the pipeline; `build` is yours.

| Schema | Purpose | Written by |
|---|---|---|
| `explore` | Scratch tables, one per saved dataset, loaded exactly as the files give them. Every row carries its `file`. Also `source_file` (hash, fetch time, HTTP code, URL) and `source_licence`. | loader |
| `pit` | The point-in-time layer: issuers, instruments, tickers, observations with two clocks, corporate actions, universes, index membership, final returns, documents and flags, admission results. Insert-only by trigger. | loader (`pit.sql`) |
| `registry` | Registered horizons (1, 3, 6, 12 months, proposed), flag rules, and rule versions (empty until registered). | loader |
| `ops` | `pipeline_run`: one row per pipeline step, kept across rebuilds. | pipeline |
| `graph` | Companies, sectors and supplier-customer links. | `graph_loader.py` |
| `build` | Work on top of the core. Owned by role `mm_builder`; readable by `mm_reader`. | you |

### 4.1 `explore` tables

| Table | Source | Notes |
|---|---|---|
| `nse_bhav` | NSE daily price files (udiff and legacy formats) | raw prices, series EQ and others; PK date, symbol, series |
| `nse_delivery` | NSE delivery file | delivery quantity and percent, saved days only |
| `nse_index` | NSE index closes | PE, PB, dividend yield per index per saved day |
| `nse_listing`, `nse_etf` | NSE listings, ETF list | current names only |
| `nse_delisted` | NSE delisted list | symbol, company, delisting date, type |
| `index_constituent` | Nifty index lists | current constituents at fetch time, with each company's industry |
| `nse_fo` | NSE futures and options price file | saved days only |
| `us_listing`, `sec_ticker` | Nasdaq Trader, SEC ticker file | current names only |
| `sec_filing`, `sec_fact`, `sec_frame` | SEC submissions, company facts, frames | companies collected only; `accepted_at` is the SEC acceptance time (UTC) |
| `yahoo_bar`, `yahoo_event` | Yahoo chart API | daily bars, splits (num new per den old) and dividends |
| `news_item` | Google News RSS, Yahoo search-news | every parsed headline from every sweep, with its source and the time it was seen |
| `amfi_nav`, `mf_scheme`, `mf_nav_hist` | AMFI NAV file, mfapi.in | funds are outside the original project scope |
| `source_file`, `source_licence` | provenance | one row per file; one licence record per source family |

### 4.2 `pit` tables

| Table | Key columns | Meaning |
|---|---|---|
| `source_document` | `content_hash`, `file`, `retrieved_at` | One row per saved file |
| `issuer`, `issuer_identifier` | `issuer_id`; `scheme` (ISIN, CIK), `value` | The company and its identifiers |
| `instrument`, `instrument_ticker` | `instrument_id`; `ticker`, `valid_from`, `valid_to` | A tradable line. NSE: one per ISIN. US: one per listed symbol. Ticker spans are observed spans, not exchange-declared. `in_current_listing = false` and `delisted_on` flag dead names. |
| `observation` | `instrument_id`, `field`, `value_num`, `unit`, `event_at`, `knowable_at`, `knowable_basis`, `bias_flag`, `supersedes_id` | One value with its two clocks. Fields: `close`, `volume` (NSE raw), `yahoo_close` (Yahoo, already split-adjusted by Yahoo), and every SEC concept as `us-gaap:Assets` etc. |
| `corporate_action` | `kind`, `ex_date`, `ratio_num`, `ratio_den`, `amount`, `knowable_at` | Splits and dividends (Yahoo, collected symbols), delistings (NSE list). Split price factor = `ratio_den / ratio_num`. |
| `final_return` | `last_bar`, `last_close`, `last_day_return` | Last saved bar of names that are gone. Not net of any delisting payout. |
| `universe_member` | `universe`, `as_of`, `instrument_id` | Names that traded on each saved day, dead ones included |
| `index_membership` | `index_name`, `valid_from`, `basis` | Current lists only, valid from the fetch date |
| `document` | `kind` (`filing` or `news`), `source`, `title`, `url`, `published_at`, `knowable_at`, `instrument_id`, `link_basis`, `form`, `items` | A filing or headline, knowable at its own publication time (SEC acceptance time, feed publish time). `link_basis` says how it was tied to a ticker: `cik`, or `search_query:<key>` (the headline matched a search, which is not proof it is about that company). Insert-only. |
| `document_flag` | `document_id`, `flag`, `severity` | Flags a document triggered. Insert-only. |
| `admission_result` | `test`, `dataset`, `status`, `detail` | Pass, partial, fail or not demonstrated, with the reason |
| `registry.flag_rule` | `flag`, `scope` (`sec_item` or `title`), `pattern`, `severity`, `note` | The fixed rules. Negative severity is adverse, positive favourable. |

### 4.3 `graph` tables

| Table | Meaning |
|---|---|
| `graph.company` | NSE names (from the Nifty lists), US names (from SEC submissions) and external stubs; linked to `pit.instrument` where prices exist |
| `graph.sector`, `graph.company_sector` | Sectors and who is in them. NSE: the index list's industry. US: the SEC SIC description. A company can have many rows, each with its basis and source. |
| `graph.edge` | A supplier to customer link with its relation and the source that states it |

## 5. Point-in-time rules

These are the reason the `pit` layer exists. Follow them when you read or build.

1. **Two clocks.** `event_at` is when the thing happened. `knowable_at` is when a reader could have known it.
2. **Read through `pit.obs_as_of(t)`**, never straight from `pit.observation`. It returns only rows with
   `knowable_at <= t`. Every `pit_*` and `risk_*` tool does this.
3. **How `knowable_at` is set:**
   - SEC facts and filings: the SEC acceptance time (basis `sec_accepted_at`), else the filed date plus one day.
   - NSE prices: the next IST midnight after the close (basis `assumed_next_day_start_ist`). **This is an assumption**: the files carry no publication time.
   - Yahoo: next local midnight (basis `assumed_next_day_start_local`).
   - News: the feed's publish time.
4. **Date-only `as_of`** means the end of that UTC day. A full timestamp is used as given.
5. **Never overwrite.** A restated value is a new observation whose `supersedes_id` points at the one it replaced. Triggers refuse UPDATE and DELETE on `pit` tables. (The loader rebuilds by dropping the schema; that is the only way rows disappear.)
6. **Prices.** NSE closes are stored raw; `pit_adjusted_series` and the risk tools apply splits known at `as_of`, by code. Yahoo closes are already split-adjusted by Yahoo, so they are not adjusted again.
7. **Flags travel with the data.** `bias_flag` on an observation says what is unverified (for example `raw_price_no_corp_actions`).

## 6. Capabilities in detail

### 6.1 Look things up

The older tools read the `explore` tables directly and answer exploration questions fast: quotes, history, movers,
screens, delivery, indices, ETFs, gold bonds, futures and options (PCR, max pain, chains), technical indicators and
levels, US company facts and filings, mutual funds. They are **not** as-of safe: use the `pit_*` tools when time matters.

### 6.2 Read the past as it was knowable

`pit_quote`, `pit_fact`, `pit_universe`, `pit_adjusted_series` and `pit_resolve` all take `as_of`. A price is hidden
before its assumed cut-off; an SEC fact appears only after its acceptance time; restated values chain through
`supersedes_id`; universes include dead and delisted names. `pit_leak_check` proves the rule for one time: how many rows
were visible, how many were hidden, and that zero rows with a later `knowable_at` came back.

### 6.3 News and filings

What is collected and what is not:

| Source | Collected | Not collected |
|---|---|---|
| SEC EDGAR | Filing record per company: form, 8-K item codes, acceptance time (about 108,000 records for the 60 companies) | Filing text (archive requests need a declared contact in the User-Agent) |
| Google News RSS, Yahoo search-news | Recent headlines for 60 US tickers and the Nifty 50, from the first sweep onward | Anything older (feeds have no history), full article text |
| NSE and BSE announcement feeds | Nothing: both refuse automated clients and were not worked around | Indian filings, results, board outcomes |
| GDELT | Nothing: rate-limited (HTTP 429) | |

`collect news` writes timestamped files, so no headline is overwritten. The loader parses them into
`explore.news_item`, and `pit.sql` builds `pit.document` and applies `registry.flag_rule` to make `pit.document_flag`.
A headline's link to a ticker is a search match, so it can be wrong: a Yahoo search for `RELIANCE.NS` returned
unrelated items. `link_basis` says so on every row.

### 6.4 Flags

Flag rules are fixed patterns with a severity. Filings are flagged by 8-K item code (1.03 bankruptcy, 4.02
non-reliance on financials, 3.01 delisting notice, 2.04 acceleration, 2.06 impairment, 2.05 exit costs, 4.01 auditor
change, 5.02 officer or director change). Headlines are flagged by word patterns (fraud or default, probe or penalty,
downgrade or profit warning, layoffs, price fall, miss or weak; favourable: upgrade or beat, buyback or dividend, rally).
A flag is a pattern match, not a judgement: "falls" in a headline is a market move, not a fundamental cause. Change a
rule by editing it in `pit.sql`; that is a new version of the policy, so treat results before and after as different.

### 6.5 Downside-risk score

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

- `risk_snapshot` profiles one ticker at `as_of`, with the recent adverse headlines and filings behind its event load.
  `events_90d` keeps two figures apart: `adverse_severity` (the weighted sum that feeds the score) and `adverse_count` (how many
  flags). `covered: false` means no news or filing for the name existed yet at `as_of`; the events part is then left out and the
  score is rescaled, so a missing record is never scored as good news. `price_source` says whether bars came from NSE or Yahoo
  (Yahoo bars carry no volume here, so `avg_volume_20` is null for them). `risk_rank` and `watchlist_score` report the same
  `adverse_count_90d`, `adverse_severity_90d` and `events_used`.
- `risk_rank` ranks the current members of a saved Nifty list. Constituents are today's list, so history carries survivorship.
- `risk_backtest` is a diagnostic: it compares the highest-scoring names with the rest over the next 21 days using the
  price-only score (news has no history). It ignores costs, counts as one trial, and is **not** evidence of predictive power.

### 6.6 Sectors, peers and supply links

`bash run.sh graph` builds schema `graph` from saved files in seconds. Sectors come from the NSE index lists (one
industry per company) and SEC SIC codes (one per company). Two optional files in the data folder feed the graph;
templates are in `graph/`:

- `graph_sectors.csv` (`symbol, venue, sector, source, note`): extra sectors, so a company that spans several businesses
  appears under each one.
- `graph_edges.csv` (`supplier, customer, relation, source, note`): use `NSE:SYMBOL` or `US:TICKER`, or any name (it
  becomes an external stub). A row with no `source` is ignored.

**There is no automatic source for who supplies whom.** SEC filing text (customer concentration, major suppliers) is not
collected and NSE and BSE disclosures are blocked. The graph holds sector structure now and supply links only where you
add a sourced row. It does not guess links from memory.

`graph_company` shows a company's sectors, peers, and suppliers and customers out to 3 hops. `graph_sector` lists the
companies in a sector with their other sectors.

### 6.7 Views, portfolio and the weekly review

A watchlist is a list of tickers passed to a tool and tagged `view` (names the user only observes) or `portfolio`
(names actively held). **Nothing about a person is stored**: doc 04 rule RB-3 says the system holds no user financial
profile, so lists are used for the call and discarded. A client that wants to remember lists keeps them itself.

- `watchlist_score` scores one list, with sector counts and any supplier or customer links between the names.
- `weekly_risk_report` scores views and portfolio separately, lists lower-scoring peers from the same sectors as a
  screening aid, and shows suppliers and customers of portfolio names and whether they are on a list. The peers come
  from sector membership and the score alone. They are not a suggestion to buy or sell.

### 6.8 Evaluation

`bash run.sh eval` runs 49 checks on 6 US names (AAPL, MSFT, JPM, XOM, TSLA, BA) and 6 Indian names (RELIANCE, TCS,
HDFCBANK, ADANIENT, INFY, TATASTEEL). Part A checks what must hold: each name scores, the result is identical on a
repeat, the numbers are in range, an earlier date reads no later bar, headlines and filings exist, sectors are placed,
and the graph and watchlist tools behave (an unknown ticker is reported, not guessed). Part B prints the score before six
known drawdowns and the 21-day move after. In the last run the score was elevated before four of the six and lower
before two (BA 2019, JPM 2023). The cases were picked knowing what happened, so six cases prove nothing about prediction.

## 7. Tools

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
| Graph and watchlists | `graph_company`, `graph_sector`, `watchlist_score`, `weekly_risk_report` |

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
| How risky does this stock look on date T? | `risk_snapshot` |
| Which Nifty names look riskiest on date T? | `risk_rank` |
| Does the price-only score line up with later falls? (diagnostic only) | `risk_backtest` |
| Which sector is a company in, and who are its peers? | `graph_company`, `graph_sector` |
| Score the names I only watch, or the names I hold | `watchlist_score` with `kind` = `view` or `portfolio` |
| Weekly review of both lists | `weekly_risk_report` |

Example calls: `risk_snapshot` with `symbol=RELIANCE, as_of=2026-12-09`; `watchlist_score` with
`tickers=[RELIANCE, TCS, AAPL], kind=portfolio, as_of=2026-12-09`; `weekly_risk_report` with `views=[ADANIENT],
portfolio=[TATASTEEL, INFY, JPM], as_of=2026-12-09`; `graph_sector` with `sector=Semiconductor`; `filings_list` with
`symbol=AAPL, form=8-K`. Use `NSE:SYMBOL` or `US:TICKER` when a ticker exists on both markets.

## 8. Connect: Docker setup (default)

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

`run.sh` can be pointed elsewhere: `RAW_DIR` (data folder), `ENV_FILE` (secrets file), `IMG` (image tag). After you
rebuild the image, reconnect the MCP server in your client so it starts the new build.

## 9. Connect: your own Postgres install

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
python loader.py        # creates explore, pit, registry, ops, build and the two roles
python graph_loader.py  # creates graph (sectors, companies, supply links)
```

```json
{ "mcpServers": { "local-data": { "command": "python", "args": ["C:/path/to/local-data-mcp/server.py"],
  "env": { "PGHOST": "localhost", "PGPORT": "5432", "PGDATABASE": "mm_local", "MM_PG_READER_PASSWORD": "<same>" } } } }
```

Create the empty database first (`createdb mm_local`). Do not commit passwords.

## 10. Ingestion and update pipeline

```mermaid
flowchart LR
    A[collect daily] --> N[collect news] --> B[load: rebuild explore, pit, registry] --> C[test-pit]
    B --> G[graph: rebuild sectors and links]
    A -. each step .-> L[(ops.pipeline_run)]
    B -.-> L
    C -.-> L
```

| Command | What it does |
|---|---|
| `bash run.sh collect nse-bhav --from 2018-01-01` | Download NSE daily price files (udiff for recent dates, legacy before). Resumable. Recent days that are not yet published are retried, not cached as missing. |
| `bash run.sh collect nse-lists` | NSE delisted list and the Nifty 50/100/200/500/Next 50/Midcap 100/Smallcap 100 lists |
| `bash run.sh collect yahoo --nifty500 --us` | Yahoo **daily** history with splits and dividends for Nifty 500 and 60 US large caps. Uses explicit `period1`/`period2`: `range=max` silently returns 3-month bars. Files that are not daily are refetched. |
| `bash run.sh collect sec --us` | SEC company facts and submissions for those 60 US companies |
| `bash run.sh collect news` | One sweep of Google News RSS and Yahoo search-news for the 60 US tickers and the Nifty 50. Saved as timestamped files under `news/`, never overwritten. |
| `python collect.py live [--news-every 900 --sec-every 900]` | Loop (run inside the collector container) that repeats the news sweep, refreshes SEC filing lists and fetches the newest NSE files. Stop the container to end it. Run `bash run.sh load` afterwards to see the new rows. |
| `bash run.sh update` | **Daily job**: `collect daily` (last 7 days of NSE files, lists) → `collect news` → `load` → `test-pit`. Stops on the first failure. Logged in `ops.pipeline_run`. |
| `bash run.sh refresh` | **Weekly job**: re-fetch Yahoo and SEC for tracked symbols, plus the last 14 NSE days → `load` → `test-pit` |
| `bash run.sh load` | Rebuild the tables from `data/raw` only. **Takes about 46 minutes** on the full history here (2,751 s in the last run). |
| `bash run.sh graph` | Rebuild schema `graph` from saved files and the optional CSVs. Seconds. Run after each `load`. |

Properties:

- **Idempotent and resumable.** A file already on disk is skipped. A 404 for an older date (holiday) is recorded in
  `manifest.tsv` and skipped next time. Every request, success or not, is a line in `manifest.tsv`
  (time, folder, file, HTTP code, bytes, hash, type, URL); the loader copies it into `explore.source_file`.
- **Polite.** One request at a time with a 0.3 s delay (`DELAY` env var), retries with back-off on 429, 403 and 5xx.
- **The load is a full rebuild.** It is deterministic: the same files give the same tables. That is simpler and
  safer than patching; the cost is time. Do not start a second load while one runs: both want the same tables and the
  second waits behind the first.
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

## 11. Scheduling

NSE publishes the day's file after the close (evening IST). Run the daily job once, late evening or next morning.
Because a load takes most of an hour, schedule it away from the time you are using the database.

**Windows Task Scheduler** (PowerShell, adjust the path; run once to register):

```powershell
$a = New-ScheduledTaskAction -Execute "wsl.exe" -Argument "-e bash /mnt/c/path/to/local-data-mcp/run.sh update"
$t = New-ScheduledTaskTrigger -Daily -At 7:30am
Register-ScheduledTask -TaskName "local-data-mcp daily" -Action $a -Trigger $t
```

Weekly refresh: the same with `refresh` and `-Weekly -DaysOfWeek Sunday -At 9am`. Add a step to run `run.sh graph`
after either job.

**cron** (Linux, WSL with cron running):

```cron
30 7 * * 2-6  cd /path/to/local-data-mcp && bash run.sh update   >> update.log 2>&1
0 9 * * 0     cd /path/to/local-data-mcp && bash run.sh refresh  >> update.log 2>&1
```

Docker must be running when the job fires, and `mm-postgres` must be up (`docker start mm-postgres`, or set a restart policy).

## 12. Building on top of the core database

Treat `explore`, `pit`, `registry`, `ops` and `graph` as **read-only inputs**. Write your own tables in schema `build`.

| Role | Can read | Can write |
|---|---|---|
| `mm_reader` (the MCP server) | everything, including `build` | nothing |
| `mm_builder` | `explore`, `pit`, `registry`, `ops`, `graph` | schema `build` only |
| owner (`postgres`) | everything | everything (used by the loaders and pipeline log) |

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
7. **Do not write to the core schemas.** Add a new collector and parser instead (see section 10).
8. **News has no history before the first sweep.** A feature built on headlines is empty for earlier dates.

Example: a point-in-time return table for one decision date.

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

Raw NSE closes are not adjusted: apply `pit.corporate_action` split factors (as `pit_adjusted_series` does) before
computing returns across an ex-date.

## 13. Tests and evaluation

```bash
bash run.sh test-quant   # unit tests for quant.py, no database (15 checks)
bash run.sh test-pit     # point-in-time and risk checks against the loaded database
bash run.sh eval         # basket evaluation (US and Indian stocks, graph, watchlists)
```

`test-pit` checks that: nothing returned at `t` was knowable after `t` (and the visible count never shrinks as `t`
grows); a price is hidden before its assumed cut-off and visible after; SEC facts appear only after their acceptance
time; restatement links are valid; the six insert-only triggers exist and the reader cannot write; identifiers resolve;
universes use the latest saved day on or before the date; split adjustment applies before the ex-date and a later
action is not applied to an earlier date; `risk_snapshot` scores a US and an Indian ticker; the admission report is
honest (licence fails, NSE timestamps fail). `eval` is described in [6.8](#68-evaluation). Each script exits with code 1
if any check fails.

## 14. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `failed to resolve host mm-postgres` | The container is stopped. `docker start mm-postgres` (or `bash run.sh up`). Leave other projects' containers alone. |
| MCP tools do not appear or are the old set | Check `.mcp.json`; rebuild the image (`docker build`); reconnect the MCP server in your client so it launches the new build. |
| `update` stops at `collect` | Network or a source changed its URL. Read the last lines; rerun, it resumes. A 403 or 429 means slow down: `DELAY=1 bash run.sh update`. |
| A date returns nothing | It is not saved. Use `data_coverage` or the tool's hint, then `bash run.sh collect nse-bhav --from <date>`. |
| `pit_quote` hides today's close | By design: the close is assumed knowable at the next IST midnight. Pass a later `as_of`. |
| `risk_snapshot` says "Only N bars knowable" | The ticker has under 61 saved daily bars at that time. Check the Yahoo file is daily (`"dataGranularity":"1d"`); refetch with `collect yahoo`. |
| `as_of` or `depth` is refused | `as_of` must be `YYYY-MM-DD` or an ISO timestamp with a timezone; `graph_company` depth must be 1, 2 or 3. Nothing is clamped or guessed. |
| A ticker has several instruments | A split can change an ISIN, so `pit_quote` and `pit_adjusted_series` read every ISIN instrument for the ticker. An instrument known only by symbol in an old price file (such as the 2010-01-04 row) is set aside and listed as `symbol_only_instruments_not_used`. The risk tools read the one instrument with the most saved closes. |
| `news_search` with a symbol | A headline tied to a name only by the collector's search query must also mention the ticker or the company's first name in its title. |
| `graph_company` says "Not in the graph" | Run `bash run.sh graph` after a load, or the ticker is not in a saved Nifty list or the 60 US companies. |
| The load seems stuck | It is one long transaction. Check that no second loader is running (`docker ps`); a second waits behind the first. |
| Load runs out of memory | The load rebuilds millions of rows; give Docker or WSL more memory, or narrow the collected date range. |
| Passwords | In `.env` (git-ignored). Never paste them into commands, issues or commits. |

## 15. Data policy and limits

- **Training project.** The owner chose to collect public data from NSE, Yahoo, SEC, AMFI, mfapi.in and news feeds for a
  short training project, not a commercial product, and to set aside the licence blockers a commercial design would
  impose. The terms of these sources were **not** read. That decision holds only for this use: do not redistribute the
  data, do not publish it, and re-read the terms before any wider use.
- **The record stays honest.** `licence_status` still reports training permission as `unknown` for every source, and
  `admission_report` still fails the licence test. Nothing marks a source as permitted that has not been read.
- **No personal data is stored.** Watchlists are per call (doc 04, RB-3). Do not add a table that stores a user's
  holdings or profile without a scope change.
- **Never commit** `data/`, `.env`, `graph_edges.csv` with unverified claims, or a model trained on this data.
- **Yahoo** is an unofficial endpoint and can change or disappear.
- **News and filings.** Headlines come from free third-party feeds; keep them private to this project. NSE and BSE
  announcement endpoints block automated clients and are deliberately not bypassed.
- **Nothing here is advice.** Scores, backtests and peer lists are descriptive. A backtest is not performance.

Known gaps (see [ROADMAP.md](ROADMAP.md)): NSE publication times are assumed; corporate actions exist only for the
symbols collected from Yahoo and are not reconciled with a second source (the cross-source test once compared raw NSE closes with
split-adjusted Yahoo closes and failed on split days; it now compares split-adjusted NSE closes, and reports the raw agreement
alongside. Dividend and rights-issue adjustments are still not compared. About 3.5% of days still disagree: in the one case traced (TRENT, 3:2 bonus in 2026) Yahoo's own closes were not adjusted for a bonus it lists, so the saved NSE adjustment was the correct one. Bonus, rights and demerger actions cannot be collected, because NSE and BSE refuse automated clients); index membership is the current list only, so
history carries survivorship; one company can appear as two instruments when its ISIN changed; SEC facts exist only for
the companies collected; no supply-chain data and one sector per company until you add sourced rows; futures and options
and funds are saved-day snapshots and are outside the original project scope.

## 16. File map

| Path | Role |
|---|---|
| `run.sh` | One entry point: `up`, `load`, `graph`, `serve`, `test`, `test-pit`, `test-quant`, `eval`, `collect`, `update`, `refresh`, `psql`, `down`, `wipe` |
| `collect/collect.py` | Collectors (standard library only), including news and the live loop |
| `loader.py` | Parsers and loader for `explore`; runs `pit.sql`; creates roles and grants |
| `graph_loader.py` | Builds schema `graph` (companies, sectors, supply links) from saved files and two optional CSVs |
| `graph/` | Example CSV templates for sectors and supply links |
| `schema.sql` | `explore` tables, `source_licence`, `ops.pipeline_run` |
| `pit.sql` | Builds `pit` and `registry`, documents and flags, and the admission tests |
| `quant.py` | Deterministic downside-risk measures and score (pure functions) |
| `server.py`, `calc.py` | The MCP server and its calculations (PCR, max pain, indicators, returns) |
| `tests/test_pit.py` | Point-in-time and risk checks |
| `tests/test_quant.py` | Unit tests for `quant.py` |
| `tests/eval_stocks.py` | Evaluation on a fixed basket of US and Indian stocks |
| `Dockerfile` | Image for loaders, server and tests |
| `.env.example` | Variable names only; `.env` is generated and ignored |
| `data/raw/` | Saved files and `manifest.tsv` (git-ignored) |
| `ROADMAP.md` | What each remaining gap needs |
