# local-data-mcp

A read-only [MCP](https://modelcontextprotocol.io) server that answers questions about public market data
saved as files on your own machine: NSE daily prices, indices, delivery, futures and options; AMFI mutual fund
NAVs; SEC filings and facts; Nasdaq listings; a few Yahoo bars. It has 43 tools, including `licence_status` (per-source licence record) and `data_coverage` (what is actually saved), as well as technical
indicators, put-call ratio and max pain, and fund return comparison. Numbers are computed by code from the
saved files. Nothing is fetched at query time and nothing is filled from memory.

Exploration only. Not investment advice, not performance.

## How it works

```
data/raw/ (saved files) --loader.py--> scratch Postgres (mm-postgres) <--read-only-- server.py (stdio MCP)
```

- Postgres runs in Docker on an `--internal` network (no internet, no published port).
- The server logs in as `mm_reader` (SELECT only, read-only transactions) and runs fixed parameterised
  queries. There is no free SQL.
- The saved files are mounted read-only. Passwords live in `.env` (git-ignored), generated on first run.

## Requirements

Docker, bash (WSL on Windows), openssl.

## Use

```bash
bash run.sh up      # start Postgres, build the image, load data/raw
bash run.sh test    # smoke test over stdio
bash run.sh serve   # the MCP server on stdio
bash run.sh down    # stop Postgres (data kept);  run.sh wipe removes everything
```

Register it in Claude Code (`.mcp.json`; on Windows launch through WSL):

```json
{ "mcpServers": { "local-data": { "command": "bash", "args": ["/abs/path/to/local-data-mcp/run.sh", "serve"] } } }
```

## Data you supply

This repo holds no data. Put the files under `data/raw/` (or set `RAW_DIR`), in these places:

| Path | Source | Tools |
|---|---|---|
| `nse/BhavCopy_NSE_CM_*.csv.zip`, `nse/udiff_*.zip`, `nse/legacy_*.zip` | NSE daily price files | `nse_quote`, `nse_history`, `nse_movers`, `nse_screen`, `nse_sgb`, `nse_range`, `ta_*` |
| `nse/sec_bhavdata_full_*.csv` | NSE delivery data | `nse_delivery`, `nse_screen` |
| `nse/EQUITY_L.csv` | NSE listings | `nse_find` |
| `nse/eq_etfseclist.csv` | NSE ETF list | `nse_etfs` |
| `nse/ind_close_all_*.csv` | NSE index closes | `nse_index`, `nse_index_rank` |
| `nse/BhavCopy_NSE_FO_*.csv.zip` | NSE F&O price file | `fo_*` |
| `amfi/NAVAll.txt`, `mfapi/mf_<code>.json` | AMFI NAVs, mfapi.in history | `mf_*` |
| `nasdaqtrader/*.txt` | Nasdaq Trader listings | `us_find` |
| `sec/company_tickers_exchange.json`, `sec/submissions_CIK*.json`, `sec/companyfacts_*.json`, `sec/frames_*.json` | SEC EDGAR | `sec_*` |
| `yahoo/chart_<SYMBOL>.json` | Yahoo chart API (unofficial) | `yahoo_bars`, `ta_*` |
| `manifest.tsv` (optional) | file, url, fetch time, HTTP code, hash | `list_sources` |

Read each source's terms before you download or redistribute its files. Do not commit them.

See [DOCUMENTATION.md](DOCUMENTATION.md) for the full guide: architecture, tools, connecting, the update pipeline and building on top.

## Overrides

`RAW_DIR` (saved files), `ENV_FILE` (secrets file) and `IMG` (image tag) can be set when running `run.sh`.

## Point-in-time layer

`pit.sql` builds, on every load, an insert-only `pit` schema (instruments, tickers, observations with two clocks,
corporate actions, universes) and a `registry` schema. Tools that start `pit_` answer "as of" a date or time
and never return a value that became knowable later. `admission_report` says which data requirements still
fail; `ROADMAP.md` lists what each needs. `bash run.sh test-pit` runs the checks.
