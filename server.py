"""Read-only MCP server over the scratch Postgres schema `explore`.

Fixed, parameterised queries only. There is no free-SQL tool, no write path and no network access
beyond the database. Every answer carries the saved file it came from, with its short hash.
Values are returned exactly as stored; only the ranking, ratio and indicator tools compute, in code.
"""
from __future__ import annotations

import os
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import psycopg
import calc
from mcp.server.fastmcp import FastMCP
from psycopg.rows import dict_row

CAVEAT = ("Saved public files for exploration. Raw prices, not adjusted. Source terms were not read "
          "at the source. Not a recommendation and not performance.")

mcp = FastMCP(
    "local-data",
    instructions=("Read-only answers from public files saved on this machine: NSE daily price files, "
                  "NSE listings and indices, US listings, SEC filings and facts, a few Yahoo bars, Indian mutual fund NAVs and NSE futures and options. "
                  "Each answer names its source file. If a date or company is not saved, the tool says "
                  "what is saved. Never fill a gap from memory."),
)


def _conn() -> psycopg.Connection[dict[str, Any]]:
    """Open a read-only connection as `mm_reader`; the password comes from the environment."""
    return psycopg.connect(
        host=os.environ.get("PGHOST", "mm-postgres"), dbname=os.environ.get("PGDATABASE", "mm_local"),
        user="mm_reader", password=os.environ["MM_PG_READER_PASSWORD"], autocommit=True,
        row_factory=dict_row)


def _plain(value: Any) -> Any:
    """Make a stored value JSON-safe without changing it: exact decimals stay text."""
    if isinstance(value, (Decimal, date, datetime)):
        return value.isoformat() if isinstance(value, (date, datetime)) else format(value, "f")
    return value


def _answer(sql_text: str, params: tuple[Any, ...], hint: str = "") -> dict[str, Any]:
    """Run one parameterised query and attach the provenance of every file it touched."""
    with _conn() as c:
        rows = c.execute(sql_text, params).fetchall()
        files = sorted({r["file"] for r in rows if "file" in r})
        src = c.execute("SELECT file, sha256_16, fetched_at, http, url FROM explore.source_file "
                        "WHERE file = ANY(%s) ORDER BY file", (files,)).fetchall() if files else []
    out: dict[str, Any] = {
        "count": len(rows),
        "rows": [{k: _plain(v) for k, v in r.items() if k != "file"} | {"file": r["file"]}
                 if "file" in r else {k: _plain(v) for k, v in r.items()} for r in rows],
        "sources": {s["file"]: {k: _plain(v) for k, v in s.items() if k != "file"} for s in src},
        "caveat": CAVEAT,
    }
    if hint and not rows:
        out["hint"] = hint
    return out


def _saved_dates(table: str, column: str) -> str:
    with _conn() as c:
        rows = c.execute(f"SELECT DISTINCT {column} AS d FROM explore.{table} ORDER BY 1").fetchall()  # noqa: S608
    return "Saved dates: " + ", ".join(r["d"].isoformat() for r in rows)


@mcp.tool()
def list_sources() -> dict[str, Any]:
    """List every saved file with its hash, fetch time and HTTP code, and the row count per table."""
    out = _answer("SELECT file, sha256_16, bytes, fetched_at, http, url FROM explore.source_file "
                  "ORDER BY file", ())
    with _conn() as c:
        counts = {}
        for t in ("nse_bhav", "nse_listing", "nse_delivery", "nse_index", "us_listing", "sec_ticker",
                  "sec_filing", "sec_fact", "sec_frame", "yahoo_bar", "amfi_nav", "mf_scheme", "mf_nav_hist",
                  "nse_fo", "nse_etf"):
            counts[t] = c.execute(f"SELECT count(*) AS n FROM explore.{t}").fetchone()["n"]  # noqa: S608
    out["table_rows"] = counts
    return out


@mcp.tool()
def nse_quote(symbol: str, trade_date: str = "") -> dict[str, Any]:
    """NSE daily price file row (series EQ) for a symbol. Leave trade_date empty for the latest saved day.
    trade_date is YYYY-MM-DD. Prices are raw as filed, in rupees."""
    sql_text = ("SELECT trade_date, symbol, series, isin, open, high, low, close, last, prev_close, "
                "volume, turnover, trades, format, file FROM explore.nse_bhav "
                "WHERE symbol = upper(%s) AND series = 'EQ' AND (%s = '' OR trade_date = NULLIF(%s,'')::date) "
                "ORDER BY trade_date DESC LIMIT 1")
    return _answer(sql_text, (symbol, trade_date, trade_date),
                   "Not found for that symbol and date. " + _saved_dates("nse_bhav", "trade_date"))


@mcp.tool()
def nse_history(symbol: str) -> dict[str, Any]:
    """Every saved NSE daily row (series EQ) for a symbol, oldest first. Saved days are sparse."""
    return _answer("SELECT trade_date, symbol, isin, open, high, low, close, prev_close, volume, file "
                   "FROM explore.nse_bhav WHERE symbol = upper(%s) AND series = 'EQ' ORDER BY trade_date",
                   (symbol,), "Symbol not found. " + _saved_dates("nse_bhav", "trade_date"))


@mcp.tool()
def nse_find(query: str) -> dict[str, Any]:
    """Find NSE listed companies by symbol or name fragment: listing date, ISIN, series, face value."""
    return _answer("SELECT symbol, name, series, listed_on, isin, face_value, market_lot, file "
                   "FROM explore.nse_listing WHERE position(lower(%s) in lower(symbol)) > 0 "
                   "OR position(lower(%s) in lower(name)) > 0 ORDER BY symbol LIMIT 15", (query, query),
                   "No match in the saved listing.")


@mcp.tool()
def nse_delivery(symbol: str) -> dict[str, Any]:
    """Delivery data (traded and deliverable quantity, percent) for a symbol on the saved day."""
    return _answer("SELECT trade_date, symbol, close, traded_qty, deliverable_qty, deliverable_pct, file "
                   "FROM explore.nse_delivery WHERE symbol = upper(%s) AND series = 'EQ' "
                   "ORDER BY trade_date", (symbol,), "Symbol not found in the saved delivery file.")


@mcp.tool()
def nse_index(name: str = "") -> dict[str, Any]:
    """NSE index closes on the saved day. name is a fragment such as 'Nifty 50'; empty lists the first 25."""
    return _answer("SELECT index_name, index_date, open, high, low, close, points_change, change_pct, "
                   "pe, pb, div_yield, file FROM explore.nse_index "
                   "WHERE %s = '' OR position(lower(%s) in lower(index_name)) > 0 "
                   "ORDER BY index_name LIMIT 25", (name, name), "No index matched.")


@mcp.tool()
def us_find(query: str) -> dict[str, Any]:
    """Find US listings (Nasdaq Trader directory) by symbol or name fragment. Current names only."""
    return _answer("SELECT symbol, name, exchange_code, market_category, etf, test_issue, file "
                   "FROM explore.us_listing WHERE position(lower(%s) in lower(symbol)) > 0 "
                   "OR position(lower(%s) in lower(name)) > 0 ORDER BY symbol LIMIT 15", (query, query),
                   "No match in the saved US listings.")


@mcp.tool()
def sec_company(query: str) -> dict[str, Any]:
    """Map a ticker or company-name fragment to an SEC CIK and exchange."""
    return _answer("SELECT cik, lpad(cik::text, 10, '0') AS cik10, ticker, name, exchange, file "
                   "FROM explore.sec_ticker WHERE lower(ticker) = lower(%s) "
                   "OR position(lower(%s) in lower(name)) > 0 ORDER BY (lower(ticker) = lower(%s)) DESC, "
                   "ticker LIMIT 15", (query, query, query), "No match in the saved SEC ticker map.")


@mcp.tool()
def sec_filings(cik: int, form: str = "", limit: int = 10) -> dict[str, Any]:
    """Recent filings saved for a CIK, newest first, with the SEC acceptance time (UTC). form filters
    (e.g. '10-K', '8-K'). Only issuers whose submissions file was saved are available."""
    return _answer("SELECT accession, form, filing_date, accepted_at, report_date, items, primary_doc, file "
                   "FROM explore.sec_filing WHERE cik = %s AND (%s = '' OR form = %s) "
                   "ORDER BY accepted_at DESC LIMIT %s", (cik, form, form, min(max(limit, 1), 50)),
                   "No filings saved for that CIK. Only Apple (CIK 320193) is saved so far.")


@mcp.tool()
def sec_facts(cik: int, concept: str, limit: int = 10) -> dict[str, Any]:
    """Reported values of one us-gaap concept (e.g. 'Assets') for a CIK, newest filing first. 'filed' is a
    date only; 'accepted_at' joins in from the filing when that filing is saved."""
    return _answer("SELECT f.concept, f.unit, f.period_end, f.val, f.fy, f.fp, f.form, f.accn, f.filed, "
                   "s.accepted_at, f.file FROM explore.sec_fact f "
                   "LEFT JOIN explore.sec_filing s ON s.accession = f.accn "
                   "WHERE f.cik = %s AND f.taxonomy = 'us-gaap' AND f.concept = %s "
                   "ORDER BY f.filed DESC, f.period_end DESC LIMIT %s",
                   (cik, concept, min(max(limit, 1), 50)),
                   "No facts saved for that CIK and concept. Only Apple's company facts are saved so far.")


@mcp.tool()
def sec_frame(top: int = 10) -> dict[str, Any]:
    """The saved cross-section (Assets, calendar Q3 2025): the largest issuers by reported value."""
    return _answer("SELECT concept, period, unit, cik, entity, loc, period_end, val, accn, file "
                   "FROM explore.sec_frame ORDER BY val DESC LIMIT %s", (min(max(top, 1), 50),))


@mcp.tool()
def yahoo_bars(symbol: str) -> dict[str, Any]:
    """Saved Yahoo daily bars for a symbol such as 'AAPL' or 'RELIANCE.NS'. Exploration only: unofficial."""
    return _answer("SELECT symbol, bar_date, currency, open, high, low, close, volume, file "
                   "FROM explore.yahoo_bar WHERE symbol = upper(%s) ORDER BY bar_date", (symbol,),
                   "Only AAPL and RELIANCE.NS are saved.")


# --- Indian stocks: movers, ranges, screen -------------------------------------------------------

def _latest(table: str, column: str = "trade_date") -> str:
    with _conn() as c:
        return c.execute(f"SELECT max({column}) AS d FROM explore.{table}").fetchone()["d"].isoformat()  # noqa: S608


@mcp.tool()
def nse_movers(kind: str = "gainers", trade_date: str = "", limit: int = 10) -> dict[str, Any]:
    """Ranked EQ rows of one saved NSE day. kind: gainers or losers (percent change of close against the
    previous close), volume or value (most traded). Empty trade_date means the latest saved day."""
    day = trade_date or _latest("nse_bhav")
    order = {"gainers": "pct DESC", "losers": "pct ASC", "volume": "volume DESC",
             "value": "turnover DESC"}.get(kind)
    if order is None:
        return {"error": "kind must be gainers, losers, volume or value"}
    return _answer("SELECT trade_date, symbol, close, prev_close, "
                   "round((close - prev_close) / NULLIF(prev_close, 0) * 100, 2) AS pct, volume, turnover, file "
                   "FROM explore.nse_bhav WHERE series = 'EQ' AND trade_date = %s AND prev_close > 0 "
                   f"ORDER BY {order} NULLS LAST LIMIT %s",  # noqa: S608 (order comes from a fixed map)
                   (day, min(max(limit, 1), 50)), "No such day. " + _saved_dates("nse_bhav", "trade_date"))


@mcp.tool()
def nse_range(symbol: str, as_of: str) -> dict[str, Any]:
    """High and low of the saved days in the 365 days up to and including as_of (YYYY-MM-DD), and how many
    days are saved in that window. With sparse saved days this is NOT a true 52-week range."""
    return _answer("SELECT symbol, max(high) AS high, min(low) AS low, count(*) AS days_saved, "
                   "min(trade_date) AS first_day, max(trade_date) AS last_day "
                   "FROM explore.nse_bhav WHERE symbol = upper(%s) AND series = 'EQ' "
                   "AND trade_date <= %s::date AND trade_date > %s::date - 365 GROUP BY symbol",
                   (symbol, as_of, as_of), "No saved day for that symbol in the window.")


@mcp.tool()
def nse_screen(min_price: float = 0, max_price: float = 100000000, min_volume: int = 0,
               min_delivery_pct: float = 0, limit: int = 20) -> dict[str, Any]:
    """Filter the latest saved day by price, volume and delivery percent. There is no P/E, ROE or market
    cap in the saved files, so those filters do not exist."""
    return _answer("SELECT b.trade_date, b.symbol, b.close, b.volume, d.deliverable_pct, b.file "
                   "FROM explore.nse_bhav b LEFT JOIN explore.nse_delivery d "
                   "ON d.trade_date = b.trade_date AND d.symbol = b.symbol AND d.series = b.series "
                   "WHERE b.series = 'EQ' AND b.trade_date = (SELECT max(trade_date) FROM explore.nse_bhav) "
                   "AND b.close BETWEEN %s AND %s AND b.volume >= %s "
                   "AND coalesce(d.deliverable_pct, 0) >= %s ORDER BY b.volume DESC LIMIT %s",
                   (min_price, max_price, min_volume, min_delivery_pct, min(max(limit, 1), 100)))


@mcp.tool()
def nse_sgb(trade_date: str = "") -> dict[str, Any]:
    """Sovereign Gold Bond rows (series GB) in the saved NSE price file."""
    return _answer("SELECT trade_date, symbol, close, prev_close, volume, file FROM explore.nse_bhav "
                   "WHERE series = 'GB' AND trade_date = coalesce(NULLIF(%s,'')::date, "
                   "(SELECT max(trade_date) FROM explore.nse_bhav)) ORDER BY symbol", (trade_date,),
                   "No GB rows for that day.")


# --- Indices and ETFs ----------------------------------------------------------------------------

@mcp.tool()
def nse_index_rank(limit: int = 15, worst: bool = False) -> dict[str, Any]:
    """All NSE indices of the saved day ranked by percent change (sector performance is the Nifty sector
    indices among them)."""
    return _answer("SELECT index_name, index_date, close, change_pct, pe, pb, div_yield, file "
                   "FROM explore.nse_index ORDER BY change_pct " + ("ASC" if worst else "DESC")
                   + " NULLS LAST LIMIT %s", (min(max(limit, 1), 200),))


@mcp.tool()
def nse_etfs(query: str = "") -> dict[str, Any]:
    """NSE ETFs (Gold, Debt, Equity, International) from the saved ETF list, with the latest saved close."""
    return _answer("SELECT e.symbol, e.name, e.underlying, e.etf_underlying, e.listed_on, b.trade_date, "
                   "b.close, b.volume, e.file FROM explore.nse_etf e LEFT JOIN explore.nse_bhav b "
                   "ON b.symbol = e.symbol AND b.series IN ('EQ','BE') AND "
                   "b.trade_date = (SELECT max(trade_date) FROM explore.nse_bhav) "
                   "WHERE %s = '' OR position(lower(%s) in lower(e.symbol || ' ' || e.name || ' ' || "
                   "e.underlying)) > 0 ORDER BY e.symbol LIMIT 30", (query, query), "No ETF matched.")


# --- Futures and options (saved F&O price file) --------------------------------------------------

@mcp.tool()
def fo_expiries(symbol: str) -> dict[str, Any]:
    """Saved F&O expiries for an index or stock underlying, with contract counts."""
    return _answer("SELECT trade_date, symbol, expiry, count(*) AS contracts, "
                   "count(*) FILTER (WHERE opt_type IS NULL) AS futures, max(file) AS file "
                   "FROM explore.nse_fo WHERE symbol = upper(%s) GROUP BY trade_date, symbol, expiry "
                   "ORDER BY trade_date DESC, expiry", (symbol,), "No F&O rows for that symbol.")


@mcp.tool()
def fo_chain(symbol: str, expiry: str, trade_date: str = "") -> dict[str, Any]:
    """Option chain of the saved day: per strike, call and put close and open interest. expiry is
    YYYY-MM-DD. There is no implied volatility in the saved file."""
    day = trade_date or _latest("nse_fo")
    return _answer("SELECT strike, "
                   "max(close) FILTER (WHERE opt_type='CE') AS call_close, "
                   "max(open_interest) FILTER (WHERE opt_type='CE') AS call_oi, "
                   "max(change_in_oi) FILTER (WHERE opt_type='CE') AS call_oi_change, "
                   "max(close) FILTER (WHERE opt_type='PE') AS put_close, "
                   "max(open_interest) FILTER (WHERE opt_type='PE') AS put_oi, "
                   "max(change_in_oi) FILTER (WHERE opt_type='PE') AS put_oi_change, "
                   "max(underlying) AS underlying, max(file) AS file "
                   "FROM explore.nse_fo WHERE symbol = upper(%s) AND expiry = %s::date AND trade_date = %s::date "
                   "AND opt_type IN ('CE','PE') GROUP BY strike ORDER BY strike", (symbol, expiry, day),
                   "No chain for that symbol, expiry and day. Use fo_expiries.")


def _oi_rows(symbol: str, expiry: str, day: str) -> list[dict[str, Any]]:
    """Open-interest rows of one saved day for an underlying; all expiries when expiry is empty."""
    sql_text = ("SELECT strike, opt_type, open_interest FROM explore.nse_fo WHERE symbol = upper(%s) "
                "AND trade_date = %s::date AND opt_type IN ('CE','PE') "
                "AND (%s = '' OR expiry = NULLIF(%s,'')::date)")
    with _conn() as c:
        return c.execute(sql_text, (symbol, day, expiry, expiry)).fetchall()


@mcp.tool()
def fo_pcr(symbol: str, expiry: str = "", trade_date: str = "") -> dict[str, Any]:
    """Put-call ratio by open interest for one saved day (all expiries when expiry is empty). Computed by
    code from the saved file; it is a ratio, not a signal."""
    day = trade_date or _latest("nse_fo")
    rows = _oi_rows(symbol, expiry, day)
    puts = sum(int(r["open_interest"] or 0) for r in rows if r["opt_type"] == "PE")
    calls = sum(int(r["open_interest"] or 0) for r in rows if r["opt_type"] == "CE")
    return {"symbol": symbol.upper(), "trade_date": day, "expiry": expiry or "all", "put_oi": puts,
            "call_oi": calls, "pcr": calc.pcr(puts, calls), "caveat": CAVEAT}


@mcp.tool()
def fo_max_pain(symbol: str, expiry: str, trade_date: str = "") -> dict[str, Any]:
    """Max-pain strike (where option writers' total payout is least) from the saved open interest."""
    day = trade_date or _latest("nse_fo")
    chain = [(r["strike"], r["opt_type"], int(r["open_interest"] or 0)) for r in _oi_rows(symbol, expiry, day)]
    return {"symbol": symbol.upper(), "trade_date": day, "expiry": expiry, "result": calc.max_pain(chain),
            "caveat": CAVEAT}


@mcp.tool()
def fo_futures(symbol: str, trade_date: str = "") -> dict[str, Any]:
    """Futures contracts of the saved day: expiry, close, settle, open interest, volume, lot size."""
    day = trade_date or _latest("nse_fo")
    return _answer("SELECT trade_date, symbol, instrument, expiry, close, settle, underlying, open_interest, "
                   "change_in_oi, volume, lot, file FROM explore.nse_fo WHERE symbol = upper(%s) "
                   "AND opt_type IS NULL AND trade_date = %s::date ORDER BY expiry", (symbol, day),
                   "No futures for that symbol and day.")


# --- Mutual funds (AMFI NAV file and mfapi.in history) -------------------------------------------

@mcp.tool()
def mf_search(query: str, limit: int = 15) -> dict[str, Any]:
    """Search the saved AMFI NAV file (about 14,500 scheme lines) by scheme name, AMC or category fragment."""
    return _answer("SELECT scheme_code, name, plan, option, amc, category, nav, nav_date, file "
                   "FROM explore.amfi_nav WHERE position(lower(%s) in lower(name || ' ' || coalesce(amc,'') "
                   "|| ' ' || coalesce(category,''))) > 0 ORDER BY name LIMIT %s",
                   (query, min(max(limit, 1), 50)), "No scheme matched.")


@mcp.tool()
def mf_nav(scheme_code: int) -> dict[str, Any]:
    """Latest saved NAV for a scheme code, with its ISINs, AMC and category."""
    return _answer("SELECT scheme_code, name, plan, option, amc, category, isin_payout_growth, isin_reinvest, "
                   "nav, nav_date, file FROM explore.amfi_nav WHERE scheme_code = %s", (scheme_code,),
                   "Scheme code not in the saved AMFI file.")


@mcp.tool()
def mf_history(scheme_code: int, from_date: str = "", to_date: str = "") -> dict[str, Any]:
    """Saved NAV history for a scheme (only schemes whose mfapi.in history was saved; see mf_saved)."""
    return _answer("SELECT scheme_code, nav_date, nav, file FROM explore.mf_nav_hist WHERE scheme_code = %s "
                   "AND (%s = '' OR nav_date >= NULLIF(%s,'')::date) "
                   "AND (%s = '' OR nav_date <= NULLIF(%s,'')::date) ORDER BY nav_date",
                   (scheme_code, from_date, from_date, to_date, to_date),
                   "No history saved for that scheme. Use mf_saved.")


@mcp.tool()
def mf_saved() -> dict[str, Any]:
    """Schemes whose full NAV history is saved, with the date range."""
    return _answer("SELECT s.scheme_code, s.name, s.fund_house, s.scheme_category, count(*) AS days, "
                   "min(h.nav_date) AS first_day, max(h.nav_date) AS last_day, max(h.file) AS file "
                   "FROM explore.mf_scheme s JOIN explore.mf_nav_hist h USING (scheme_code) "
                   "GROUP BY s.scheme_code, s.name, s.fund_house, s.scheme_category ORDER BY s.name", ())


@mcp.tool()
def mf_categories() -> dict[str, Any]:
    """AMFI categories in the saved NAV file with the number of scheme lines in each."""
    return _answer("SELECT category, count(*) AS schemes FROM explore.amfi_nav GROUP BY category "
                   "ORDER BY schemes DESC", ())


@mcp.tool()
def mf_compare(scheme_codes: list[int]) -> dict[str, Any]:
    """Side-by-side latest NAV and percent returns over 30, 91, 182 and 365 days, for up to 5 schemes whose
    history is saved. Computed by code from saved NAVs; point-to-point, not a performance claim."""
    out: list[dict[str, Any]] = []
    with _conn() as c:
        for code in scheme_codes[:5]:
            meta = c.execute("SELECT name FROM explore.mf_scheme WHERE scheme_code = %s", (code,)).fetchone()
            hist = c.execute("SELECT nav_date, nav FROM explore.mf_nav_hist WHERE scheme_code = %s "
                             "ORDER BY nav_date", (code,)).fetchall()
            out.append({"scheme_code": code, "name": meta["name"] if meta else None,
                        "latest_nav": _plain(hist[-1]["nav"]) if hist else None,
                        "latest_date": hist[-1]["nav_date"].isoformat() if hist else None,
                        "returns_pct": calc.returns_over([(h["nav_date"].isoformat(), h["nav"]) for h in hist],
                                                         [30, 91, 182, 365]) if hist else "no history saved"})
    return {"schemes": out, "caveat": CAVEAT}


# --- Technical analysis over saved bars ----------------------------------------------------------

def _bars(symbol: str, source: str, as_of: str) -> list[dict[str, Any]]:
    """Oldest-first saved bars up to as_of from NSE price files ('nse') or Yahoo ('yahoo')."""
    if source == "yahoo":
        q = ("SELECT bar_date AS d, open, high, low, close FROM explore.yahoo_bar WHERE symbol = upper(%s) "
             "AND bar_date <= %s::date ORDER BY bar_date")
    else:
        q = ("SELECT trade_date AS d, open, high, low, close FROM explore.nse_bhav WHERE symbol = upper(%s) "
             "AND series = 'EQ' AND trade_date <= %s::date ORDER BY trade_date")
    with _conn() as c:
        return c.execute(q, (symbol, as_of)).fetchall()


@mcp.tool()
def ta_indicators(symbol: str, as_of: str, source: str = "nse") -> dict[str, Any]:
    """SMA20/50, RSI14, MACD(12,26,9) and Bollinger20 from the saved bars up to as_of. source is nse or
    yahoo. An indicator that needs more bars than are saved says so; nothing is guessed."""
    bars = _bars(symbol, source, as_of)
    return {"symbol": symbol.upper(), "source": source, "as_of": as_of,
            "indicators": calc.indicators([b["close"] for b in bars]), "caveat": CAVEAT}


@mcp.tool()
def ta_levels(symbol: str, as_of: str, source: str = "nse") -> dict[str, Any]:
    """Pivot, support and resistance from the last saved bar up to as_of, and the range of all saved bars."""
    bars = _bars(symbol, source, as_of)
    return {"symbol": symbol.upper(), "source": source, "as_of": as_of, "levels": calc.levels(bars),
            "caveat": CAVEAT}


@mcp.tool()
def ta_candles(symbol: str, as_of: str, source: str = "nse") -> dict[str, Any]:
    """Doji, hammer and engulfing patterns among the saved bars up to as_of, with the date of each."""
    bars = _bars(symbol, source, as_of)
    found = [{"date": bars[int(f["index"])]["d"].isoformat(), "pattern": f["pattern"]}
             for f in calc.candles(bars)]
    return {"symbol": symbol.upper(), "source": source, "as_of": as_of, "bars": len(bars), "patterns": found,
            "caveat": CAVEAT}


# --- US company financials from SEC facts --------------------------------------------------------

_STATEMENT = {
    "income": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "CostOfRevenue", "GrossProfit",
               "OperatingIncomeLoss", "NetIncomeLoss", "EarningsPerShareDiluted"],
    "balance": ["Assets", "Liabilities", "StockholdersEquity", "CashAndCashEquivalentsAtCarryingValue",
                "LongTermDebt"],
    "cashflow": ["NetCashProvidedByUsedInOperatingActivities", "NetCashProvidedByUsedInInvestingActivities",
                 "NetCashProvidedByUsedInFinancingActivities", "PaymentsToAcquirePropertyPlantAndEquipment"],
}


@mcp.tool()
def sec_financials(cik: int, statement: str = "income") -> dict[str, Any]:
    """Annual (10-K) values of the main us-gaap concepts of a statement: income, balance or cashflow, for the
    last three fiscal years saved. One row per concept and period: the newest filed value."""
    concepts = _STATEMENT.get(statement)
    if concepts is None:
        return {"error": "statement must be income, balance or cashflow"}
    return _answer("SELECT DISTINCT ON (concept, period_end) concept, unit, period_end, val, fy, fp, form, accn, "
                   "filed, file FROM explore.sec_fact WHERE cik = %s AND taxonomy = 'us-gaap' "
                   "AND concept = ANY(%s) AND form = '10-K' AND fp = 'FY' AND period_end >= "
                   "(SELECT max(period_end) FROM explore.sec_fact WHERE cik = %s AND form = '10-K') - 1100 "
                   "ORDER BY concept, period_end DESC, filed DESC", (cik, concepts, cik),
                   "No 10-K facts saved for that CIK. Only Apple (CIK 320193) is saved so far.")


@mcp.tool()
def licence_status() -> dict[str, Any]:
    """Licence record per source family: whether its terms were read, and whether training and transfer are
    allowed. 'unknown' means nobody has established it; it never means 'allowed'."""
    return _answer("SELECT source, publisher, terms_read, training_allowed, transfer_allowed, note "
                   "FROM explore.source_licence ORDER BY source", ())


# One row per saved dataset: (table, date column, key column counted as 'instruments').
_COVERAGE = [("nse_bhav", "trade_date", "symbol"), ("nse_delivery", "trade_date", "symbol"),
             ("nse_index", "index_date", "index_name"), ("nse_fo", "trade_date", "symbol"),
             ("yahoo_bar", "bar_date", "symbol"), ("mf_nav_hist", "nav_date", "scheme_code"),
             ("amfi_nav", "nav_date", "scheme_code"), ("sec_filing", "filing_date", "cik"),
             ("sec_fact", "filed", "cik")]


@mcp.tool()
def data_coverage() -> dict[str, Any]:
    """What is actually saved: per dataset the row count, first and last date, number of distinct dates and
    number of distinct instruments. Use it to see how thin the data is before trusting a range or a trend."""
    parts = [f"SELECT '{t}' AS dataset, count(*) AS rows, min({d}) AS first_date, max({d}) AS last_date, "  # noqa: S608
             f"count(DISTINCT {d}) AS distinct_dates, count(DISTINCT {k}) AS distinct_instruments "
             f"FROM explore.{t}" for t, d, k in _COVERAGE]
    return _answer(" UNION ALL ".join(parts) + " ORDER BY 1", ())



def _ts(as_of: str) -> str:
    """A date-only as_of means the end of that UTC day; a full ISO timestamp is used as given.
    Refuses anything else with a plain message instead of passing it to the database (E-09)."""
    a = as_of.strip()
    try:
        if len(a) == 10:
            date.fromisoformat(a)
            return f"{a} 23:59:59.999999+00"
        if datetime.fromisoformat(a).tzinfo is None:
            raise ValueError("no timezone")
    except ValueError:
        raise ValueError("as_of must be YYYY-MM-DD or an ISO timestamp with a timezone, "
                         "such as 2026-12-08T12:00:00+00:00") from None
    return a


@mcp.tool()
def pit_resolve(query: str, as_of: str = "") -> dict[str, Any]:
    """Map a ticker, ISIN or SEC CIK to instruments and issuers. With as_of (YYYY-MM-DD) only tickers whose
    observed span covers that date are returned. Spans come from saved files, not from the exchange, and
    in_current_listing = false means the name is in an old saved file but not in today's listing."""
    return _answer(
        "SELECT DISTINCT i.instrument_id, i.venue, tk.ticker, i.instrument_key, iss.legal_name, tk.valid_from, "
        "tk.valid_to, tk.basis, i.in_current_listing, i.first_seen, i.last_seen "
        "FROM pit.instrument i JOIN pit.issuer iss USING (issuer_id) JOIN pit.instrument_ticker tk USING (instrument_id) "
        "WHERE (tk.ticker = upper(%s) OR i.instrument_key = upper(%s) OR EXISTS (SELECT 1 FROM pit.issuer_identifier x "
        "WHERE x.issuer_id = i.issuer_id AND x.value = upper(%s))) AND (%s = '' OR "
        "((tk.valid_from IS NULL OR tk.valid_from <= NULLIF(%s,'')::date) AND (tk.valid_to IS NULL OR tk.valid_to >= NULLIF(%s,'')::date))) "
        "ORDER BY i.instrument_id LIMIT 20", (query, query, query, as_of, as_of, as_of),
        "No instrument matches that ticker, ISIN or CIK for that date.")


def _ticker_instruments(c: Any, symbol: str) -> tuple[list[int], list[int]]:
    """Instruments for a ticker with saved closes, as (used, not_used). A split can change an ISIN, so one company can be
    two ISIN instruments in a row (H-4): all of those are used. An instrument known only by its symbol in an old price
    file (key 'SYM:...') is set aside when an ISIN instrument exists, so it is never stitched in silently."""
    rows = c.execute(
        "SELECT tk.instrument_id, i.instrument_key, count(*) AS n FROM pit.instrument_ticker tk JOIN pit.instrument i "
        "USING (instrument_id) JOIN pit.observation o ON o.instrument_id = tk.instrument_id "
        "AND o.field IN ('close', 'yahoo_close') WHERE tk.ticker = upper(%s) GROUP BY 1, 2 ORDER BY n DESC", (symbol,)).fetchall()
    keyed = [r["instrument_id"] for r in rows if not r["instrument_key"].startswith("SYM:")]
    used = keyed or [r["instrument_id"] for r in rows]
    return used, [r["instrument_id"] for r in rows if r["instrument_id"] not in used]


def _note_instruments(out: dict[str, Any], used: list[int], unused: list[int]) -> None:
    """Say which instruments an answer read and which symbol-only ones it set aside."""
    out["instruments_used"] = used
    if unused:
        out["symbol_only_instruments_not_used"] = unused


@mcp.tool()
def pit_quote(symbol: str, as_of: str) -> dict[str, Any]:
    """Latest open, high, low, close and volume for a ticker that were KNOWABLE at as_of. A date-only as_of
    is the end of that UTC day; a timestamp such as 2026-12-08T12:00:00+00:00 is used as given. Each row shows
    when the value became knowable and on what basis (an assumption for NSE files). Raw, not adjusted."""
    ts = _ts(as_of)
    with _conn() as c:
        ids, unused = _ticker_instruments(c, symbol)
    hint = ("Nothing for that ticker was knowable at that time. The first knowable price for any ticker is the "
            "earliest saved day after its next-midnight cut-off.")
    if not ids:
        return {"count": 0, "rows": [], "sources": {}, "caveat": CAVEAT, "hint": hint}
    out = _answer(
        "SELECT DISTINCT ON (o.field) o.instrument_id, o.field, o.value_num, o.unit, o.event_at, "
        "o.knowable_at, o.knowable_basis, o.bias_flag, sd.file AS file FROM pit.obs_as_of(%s::timestamptz) o "
        "JOIN pit.source_document sd ON sd.content_hash = o.source_document_hash "
        "WHERE o.instrument_id = ANY(%s) AND o.field IN ('open','high','low','close','volume') "
        "ORDER BY o.field, o.event_at DESC, o.knowable_at DESC", (ts, ids), hint)
    _note_instruments(out, ids, unused)
    return out


@mcp.tool()
def pit_fact(cik: int, concept: str, as_of: str, limit: int = 10) -> dict[str, Any]:
    """Reported values of a us-gaap concept (e.g. Assets) for a CIK as they stood at as_of: only filings accepted
    at or before that time, newest period first. supersedes_id points at the earlier value this one replaced
    (a restatement is a new record, never an overwrite)."""
    field = concept if ":" in concept else f"us-gaap:{concept}"
    return _answer(
        "SELECT o.observation_id, o.field, o.value_num, o.unit, o.event_at::date AS period_end, o.knowable_at, "
        "o.knowable_basis, o.supersedes_id, sd.file AS file FROM pit.obs_as_of(%s::timestamptz) o "
        "JOIN pit.source_document sd ON sd.content_hash = o.source_document_hash "
        "WHERE o.instrument_id = (SELECT min(i.instrument_id) FROM pit.instrument i JOIN pit.issuer_identifier x "
        "ON x.issuer_id = i.issuer_id AND x.scheme = 'CIK' AND x.value = %s::text WHERE i.venue = 'US') "
        "AND o.field = %s ORDER BY o.event_at DESC, o.knowable_at DESC LIMIT %s", (_ts(as_of), str(cik), field, limit),
        "No such fact was knowable for that CIK at that time. Only Apple (CIK 320193) has facts saved.")


@mcp.tool()
def pit_universe(as_of: str, universe: str = "nse_traded_eq", limit: int = 20) -> dict[str, Any]:
    """The universe as of a date: the latest SAVED day on or before as_of and the names that traded on it,
    including any not in today's listing. Saved days are sparse, so this is a snapshot, not a full history."""
    d = as_of.strip()[:10]
    out = _answer(
        "WITH d AS (SELECT max(as_of) AS snap FROM pit.universe_member WHERE universe = %s AND as_of <= %s::date) "
        "SELECT d.snap AS snapshot_date, count(u.instrument_id) AS members, "
        "count(*) FILTER (WHERE NOT i.in_current_listing) AS not_in_current_listing FROM d "
        "LEFT JOIN pit.universe_member u ON u.universe = %s AND u.as_of = d.snap "
        "LEFT JOIN pit.instrument i ON i.instrument_id = u.instrument_id GROUP BY d.snap", (universe, d, universe))
    snap = out["rows"][0]["snapshot_date"] if out["rows"] else None
    if snap is None:
        out["hint"] = "No saved day on or before that date. " + _saved_dates("nse_bhav", "trade_date")
        return out
    out["sample_members"] = _answer(
        "SELECT i.instrument_id, tk.ticker, i.in_current_listing FROM pit.universe_member u "
        "JOIN pit.instrument i USING (instrument_id) JOIN pit.instrument_ticker tk USING (instrument_id) "
        "WHERE u.universe = %s AND u.as_of = %s::date AND (tk.valid_from IS NULL OR tk.valid_from <= u.as_of) "
        "AND (tk.valid_to IS NULL OR tk.valid_to >= u.as_of) ORDER BY tk.ticker LIMIT %s",
        (universe, snap, limit))["rows"]
    return out


@mcp.tool()
def ca_list(symbol: str) -> dict[str, Any]:
    """Corporate actions (splits, bonuses, dividends, mergers, delistings) saved for a ticker. Empty today:
    no saved file carries them, so no price here is adjusted."""
    return _answer(
        "SELECT ca.instrument_id, ca.kind, ca.ex_date, ca.ratio_num, ca.ratio_den, ca.amount, ca.knowable_at "
        "FROM pit.corporate_action ca JOIN pit.instrument_ticker tk USING (instrument_id) "
        "WHERE tk.ticker = upper(%s) ORDER BY ca.ex_date", (symbol,),
        "No corporate actions are saved for that ticker.")


@mcp.tool()
def pit_adjusted_series(symbol: str, as_of: str) -> dict[str, Any]:
    """Close prices knowable at as_of, with a split/bonus adjustment computed by code from the corporate
    actions knowable at as_of. With no saved actions the series is raw and the answer says so."""
    ts = _ts(as_of)
    with _conn() as c:
        ids, unused = _ticker_instruments(c, symbol)
        if not ids:
            return {"count": 0, "rows": [], "actions_applied": 0, "caveat": CAVEAT,
                    "hint": "No close was knowable for that ticker at that time."}
        bars = c.execute(
            "SELECT o.event_at::date AS d, o.value_num AS close FROM pit.obs_as_of(%s::timestamptz) o "
            "WHERE o.field = 'close' AND o.instrument_id = ANY(%s) ORDER BY o.event_at", (ts, ids)).fetchall()
        acts = c.execute(
            "SELECT ca.kind, ca.ex_date, ca.ratio_num, ca.ratio_den FROM pit.corporate_action ca "
            "WHERE ca.instrument_id = ANY(%s) AND ca.kind IN ('split','bonus') AND ca.knowable_at <= %s::timestamptz "
            "ORDER BY ca.ex_date", (ids, ts)).fetchall()
    rows = []
    for b in bars:
        f = Decimal(1)
        for a in acts:
            if a["ex_date"] > b["d"] and a["ratio_num"] and a["ratio_den"]:
                f *= a["ratio_den"] / a["ratio_num"]
        rows.append({"date": b["d"].isoformat(), "raw_close": format(b["close"], "f"),
                     "factor": format(f, "f"), "adjusted_close": format((b["close"] * f).normalize(), "f")})
    out: dict[str, Any] = {"count": len(rows), "rows": rows, "actions_applied": len(acts), "caveat": CAVEAT}
    _note_instruments(out, ids, unused)
    if not acts:
        out["warning"] = "No corporate actions are saved, so adjusted_close equals raw_close. Not a true adjusted series."
    if not rows:
        out["hint"] = "No close was knowable for that ticker at that time."
    return out


@mcp.tool()
def admission_report() -> dict[str, Any]:
    """Result of each data admission test (dead names, final returns, timestamps, restatements, corporate actions,
    identifiers, membership, cross-source, history depth, licence). A fail means the data must not be used for
    validation or training yet; it may be used for exploration only."""
    return _answer("SELECT test, dataset, status, detail FROM pit.admission_result ORDER BY test, dataset", ())


@mcp.tool()
def pit_leak_check(as_of: str) -> dict[str, Any]:
    """Prove the as_of rule for one time: how many observations were knowable, how many were hidden because they
    became knowable later, and how many rows a read at as_of returned with a later knowable_at (must be 0)."""
    return _answer(
        "SELECT count(*) FILTER (WHERE knowable_at <= %s::timestamptz) AS visible, "
        "count(*) FILTER (WHERE knowable_at > %s::timestamptz) AS hidden_until_later, "
        "(SELECT count(*) FROM pit.obs_as_of(%s::timestamptz) WHERE knowable_at > %s::timestamptz) AS leaked "
        "FROM pit.observation", (_ts(as_of),) * 4)



@mcp.tool()
def pipeline_status(limit: int = 10) -> dict[str, Any]:
    """The last pipeline runs (collect, load, checks) with their status, and how fresh the data is: the latest
    NSE price day, Yahoo bar and SEC filing saved."""
    out = _answer("SELECT run_id, step, status, detail, finished_at FROM ops.pipeline_run "
                  "ORDER BY run_id DESC LIMIT %s", (limit,), "No pipeline run is logged yet (run: bash run.sh update).")
    out["freshness"] = _answer(
        "SELECT 'nse_prices' AS dataset, max(trade_date) AS latest FROM explore.nse_bhav UNION ALL "
        "SELECT 'yahoo_bars', max(bar_date) FROM explore.yahoo_bar UNION ALL "
        "SELECT 'sec_filings', max(filing_date) FROM explore.sec_filing UNION ALL "
        "SELECT 'index_lists_fetched', max(fetched_at)::date FROM explore.source_file WHERE file LIKE 'nse/ind_nifty%%'", ())["rows"]
    return out



# --- documents (news, filings) and deterministic downside-risk tools ----------------------------------------
import bisect  # noqa: E402
from datetime import timedelta  # noqa: E402

import quant  # noqa: E402

RISK_CAVEAT = ("Descriptive, deterministic measures from saved prices and flagged news and filings. Not a forecast, "
               "not a recommendation, not performance. Weights are an unvalidated starting policy.")


def _instruments(c: Any, symbol: str) -> list[int]:
    """Instrument ids for a ticker that have saved closes (NSE raw close, or Yahoo close for US names), most history first."""
    rows = c.execute(
        "SELECT tk.instrument_id, count(*) AS n FROM pit.instrument_ticker tk JOIN pit.observation o "
        "ON o.instrument_id = tk.instrument_id AND o.field IN ('close', 'yahoo_close') WHERE tk.ticker = upper(%s) "
        "GROUP BY tk.instrument_id ORDER BY n DESC", (symbol,)).fetchall()
    return [r["instrument_id"] for r in rows]


def _adjusted_bars(c: Any, ids: list[int], t: str, lookback_days: int = 460,
                   source: dict[int, str] | None = None) -> dict[int, list[quant.Bar]]:
    """Ascending (date, adjusted close, volume) per instrument, using only what was knowable at t. Splits known at t
    are applied by code: price factor = ratio_den / ratio_num for every split with ex_date after the bar."""
    px = c.execute(
        "SELECT o.instrument_id, o.event_at::date AS d, o.field, o.value_num FROM pit.obs_as_of(%s::timestamptz) o "
        "WHERE o.instrument_id = ANY(%s) AND o.field IN ('close','yahoo_close','volume') "
        "AND o.event_at >= %s::timestamptz - make_interval(days => %s) ORDER BY o.instrument_id, o.event_at",
        (t, ids, t, lookback_days)).fetchall()
    acts = c.execute(
        "SELECT instrument_id, ex_date, ratio_num, ratio_den FROM pit.corporate_action WHERE instrument_id = ANY(%s) "
        "AND kind = 'split' AND ratio_num > 0 AND ratio_den > 0 AND knowable_at <= %s::timestamptz", (ids, t)).fetchall()
    splits: dict[int, list[tuple[date, float]]] = {}
    for a in acts:
        splits.setdefault(a["instrument_id"], []).append((a["ex_date"], float(a["ratio_den"] / a["ratio_num"])))
    raw: dict[tuple[int, date], float] = {}     # NSE closes as filed: split-adjusted here by code
    yah: dict[tuple[int, date], float] = {}     # Yahoo closes: already split-adjusted by Yahoo, so not adjusted again
    vols: dict[tuple[int, date], float] = {}
    for r in px:
        {"close": raw, "yahoo_close": yah, "volume": vols}[r["field"]][(r["instrument_id"], r["d"])] = float(r["value_num"])
    has_raw = {iid for iid, _ in raw}
    if source is not None:      # which feed the bars came from; Yahoo bars carry no volume in this store
        source.update({iid: ("nse" if iid in has_raw else "yahoo") for iid in {k[0] for k in list(raw) + list(yah)}})
    out: dict[int, list[quant.Bar]] = {}
    for (iid, d), cl in sorted(list(raw.items()) + [kv for kv in yah.items() if kv[0][0] not in has_raw]):
        f = 1.0
        if iid in has_raw:
            for ex, fac in splits.get(iid, []):
                if ex > d:
                    f *= fac
        out.setdefault(iid, []).append((d, cl * f, vols.get((iid, d))))
    return out


def _flags(c: Any, ids: list[int], t: str, days: int) -> dict[int, list[tuple[date, int]]]:
    rows = c.execute(
        "SELECT d.instrument_id, d.knowable_at::date AS k, f.severity FROM pit.document d JOIN pit.document_flag f USING (document_id) "
        "WHERE d.instrument_id = ANY(%s) AND d.knowable_at <= %s::timestamptz "
        "AND d.knowable_at >= %s::timestamptz - make_interval(days => %s)", (ids, t, t, days)).fetchall()
    out: dict[int, list[tuple[date, int]]] = {}
    for r in rows:
        out.setdefault(r["instrument_id"], []).append((r["k"], r["severity"]))
    return out


def _coverage(c: Any, ids: list[int], t: str) -> dict[int, date]:
    """First date a news item or filing for each instrument was knowable at t. A name with none has no entry."""
    rows = c.execute("SELECT instrument_id, min(knowable_at)::date AS k FROM pit.document WHERE instrument_id = ANY(%s) "
                     "AND knowable_at <= %s::timestamptz GROUP BY 1", (ids, t)).fetchall()
    return {r["instrument_id"]: r["k"] for r in rows}


def _event_block(ev: dict[str, float], first_doc: date | None) -> dict[str, Any]:
    """Event load for output. adverse_severity is the severity-weighted sum that feeds the score; adverse_count is
    the number of adverse flags. covered is false when no document for the name existed yet (not 'no bad news')."""
    return {"adverse_severity": ev["adverse"], "favourable_severity": ev["favourable"],
            "adverse_count": int(ev["adverse_count"]), "window_days": int(ev["window_days"]),
            "first_document_knowable": first_doc.isoformat() if first_doc else None, "covered": first_doc is not None}


@mcp.tool()
def risk_snapshot(symbol: str, as_of: str) -> dict[str, Any]:
    """Deterministic downside-risk profile of a ticker as it stood at as_of: volatility, downside deviation, drawdown,
    historical VaR/CVaR, worst day, gap-downs, momentum, average volume, the flagged adverse news and filings of the
    last 90 days, and a 0-100 score built from fixed weights. Uses only what was knowable at as_of."""
    t = _ts(as_of)
    with _conn() as c:
        ids = _instruments(c, symbol)
        if not ids:
            return {"error": "No saved prices for that ticker.", "caveat": RISK_CAVEAT}
        return _risk_core(c, ids[0], symbol.upper(), as_of, t)


def _risk_core(c: Any, iid: int, label: str, as_of: str, t: str) -> dict[str, Any]:
    """Risk profile of one instrument at t. Takes an open connection; returns an error dict when bars are too few."""
    src: dict[int, str] = {}
    bars = _adjusted_bars(c, [iid], t, source=src).get(iid, [])
    m = quant.metrics(bars)
    if m is None:
        return {"error": f"Only {len(bars)} bars knowable at that time; 61 are needed.", "caveat": RISK_CAVEAT}
    fl = _flags(c, [iid], t, 90)
    ev = quant.event_load(fl.get(iid, []), bars[-1][0])
    first_doc = _coverage(c, [iid], t).get(iid)
    docs = c.execute(
        "SELECT d.kind, d.knowable_at, d.title, d.url, array_agg(f.flag ORDER BY f.flag) AS flags FROM pit.document d "
        "JOIN pit.document_flag f USING (document_id) WHERE d.instrument_id = %s AND d.knowable_at <= %s::timestamptz "
        "AND d.knowable_at >= %s::timestamptz - interval '90 days' AND f.severity < 0 "
        "GROUP BY d.document_id ORDER BY d.knowable_at DESC LIMIT 10", (iid, t, t)).fetchall()
    return {"symbol": label, "instrument_id": iid, "as_of": as_of, "metrics": m, "price_source": src.get(iid),
            "events_90d": _event_block(ev, first_doc),
            "score": quant.score(m, ev["adverse"] if first_doc else None),
            "recent_adverse_documents": [{k: _plain(v) for k, v in d.items()} for d in docs],
            "note": "Prices are split-adjusted from saved corporate actions where they exist (see ca_list).",
            "caveat": RISK_CAVEAT}


@mcp.tool()
def risk_rank(as_of: str, index_name: str = "nifty500", limit: int = 20, lowest: bool = False) -> dict[str, Any]:
    """Rank the current constituents of a saved Nifty list (nifty50, nifty100, nifty200, nifty500, niftynext50,
    niftymidcap100, niftysmallcap100) by the deterministic downside-risk score at as_of, highest risk first
    (lowest=true for the lowest). Constituents are the current list, so history carries survivorship."""
    t = _ts(as_of)
    with _conn() as c:
        mem = c.execute(
            "SELECT DISTINCT m.instrument_id, (SELECT tk.ticker FROM pit.instrument_ticker tk WHERE tk.instrument_id = m.instrument_id "
            "ORDER BY tk.valid_to NULLS FIRST LIMIT 1) AS ticker FROM pit.index_membership m WHERE m.index_name = %s",
            (index_name,)).fetchall()
        if not mem:
            return {"error": f"No saved list named {index_name}.", "caveat": RISK_CAVEAT}
        ids = [m["instrument_id"] for m in mem]
        bars = _adjusted_bars(c, ids, t)
        fl = _flags(c, ids, t, 90)
        cov = _coverage(c, ids, t)
    rows = []
    for m in mem:
        b = bars.get(m["instrument_id"], [])
        mt = quant.metrics(b)
        if mt is None:
            continue
        ev = quant.event_load(fl.get(m["instrument_id"], []), b[-1][0])
        s = quant.score(mt, ev["adverse"] if m["instrument_id"] in cov else None)
        rows.append({"ticker": m["ticker"], "score": s["score"], "band": s["band"], "vol60": mt["vol60"],
                     "drawdown_now": mt["drawdown_now"], "cvar95_1d": mt["cvar95_1d"], "momentum_60": mt["momentum_60"],
                     "adverse_count_90d": int(ev["adverse_count"]),
                     "adverse_severity_90d": ev["adverse"], "events_used": s["events_used"], "last_date": mt["last_date"]})
    rows.sort(key=lambda r: r["score"], reverse=not lowest)
    return {"as_of": as_of, "index": index_name, "scored": len(rows), "of": len(mem), "rows": rows[:limit],
            "caveat": RISK_CAVEAT}


@mcp.tool()
def risk_backtest(index_name: str = "nifty500", start: str = "2019-01-01", horizon_days: int = 21,
                  step_days: int = 21, top_n: int = 50) -> dict[str, Any]:
    """Exploratory diagnostic, not evidence: at each step date score every current constituent with the PRICE-ONLY
    score (news and filings have no history), then compare the top_n highest-risk names with the rest over the next
    horizon_days: mean forward return, and the share that fell more than 10%. Known biases: survivorship (current
    constituents), no costs, overlapping windows when step < horizon, and this run is itself one trial."""
    t_end = "2100-01-01"
    with _conn() as c:
        ids = [r["instrument_id"] for r in c.execute(
            "SELECT DISTINCT instrument_id FROM pit.index_membership WHERE index_name = %s", (index_name,)).fetchall()]
        if not ids:
            return {"error": f"No saved list named {index_name}."}
        rows = c.execute("SELECT instrument_id, event_at::date AS d, knowable_at, field, value_num FROM pit.observation "
                         "WHERE instrument_id = ANY(%s) AND field IN ('close','volume') ORDER BY instrument_id, event_at",
                         (ids,)).fetchall()
        acts = c.execute("SELECT instrument_id, ex_date, ratio_num, ratio_den FROM pit.corporate_action WHERE instrument_id = ANY(%s) "
                         "AND kind = 'split' AND ratio_num > 0 AND ratio_den > 0", (ids,)).fetchall()
    splits: dict[int, list[tuple[date, float]]] = {}
    for a in acts:
        splits.setdefault(a["instrument_id"], []).append((a["ex_date"], float(a["ratio_den"] / a["ratio_num"])))
    series: dict[int, dict[str, Any]] = {}
    for r in rows:
        s = series.setdefault(r["instrument_id"], {"d": [], "raw": [], "vol": {}, "k": []})
        if r["field"] == "close":
            s["d"].append(r["d"]); s["raw"].append(float(r["value_num"])); s["k"].append(r["knowable_at"])
        else:
            s["vol"][r["d"]] = float(r["value_num"])

    def adj(iid: int, i: int, upto: date) -> float:
        f = 1.0
        for ex, fac in splits.get(iid, []):
            if series[iid]["d"][i] < ex <= upto:
                f *= fac
        return series[iid]["raw"][i] * f

    first = date.fromisoformat(start)
    last_bar = max((s["d"][-1] for s in series.values() if s["d"]), default=first)
    t0 = first
    results = []
    while t0 + timedelta(days=horizon_days) <= last_bar:
        t = date.fromordinal(t0.toordinal())
        t_ts = f"{t.isoformat()} 23:59:59+00"
        scored = []
        for iid, s in series.items():
            n = bisect.bisect_right(s["d"], t)                       # bars with event date <= t
            while n > 0 and s["k"][n - 1].isoformat() > t_ts.replace(" ", "T"):   # not yet knowable at t
                n -= 1
            if n < 100:
                continue
            lo = max(0, n - 260)
            bars = [(s["d"][i], adj(iid, i, t), s["vol"].get(s["d"][i])) for i in range(lo, n)]
            m = quant.metrics(bars)
            j = bisect.bisect_left(s["d"], t + timedelta(days=horizon_days))
            if m is None or j >= len(s["d"]) or j < n:
                continue
            end = s["d"][j]
            p0, p1 = adj(iid, n - 1, end), adj(iid, j, end)
            if p0 > 0:
                scored.append((quant.score(m, None)["score"], p1 / p0 - 1.0))
        if len(scored) >= top_n * 2:
            scored.sort(key=lambda x: -x[0])
            top, rest = scored[:top_n], scored[top_n:]
            results.append((t, sum(x[1] for x in top) / len(top), sum(x[1] for x in rest) / len(rest),
                            sum(1 for x in top if x[1] < -0.10) / len(top), sum(1 for x in rest if x[1] < -0.10) / len(rest)))
        t0 += timedelta(days=step_days)
    if not results:
        return {"error": "Not enough saved history for that start date and horizon.", "caveat": RISK_CAVEAT}
    n = len(results)
    mean = lambda i: sum(r[i] for r in results) / n  # noqa: E731
    return {"index": index_name, "dates": n, "first": results[0][0].isoformat(), "last": results[-1][0].isoformat(),
            "horizon_days": horizon_days, "top_n": top_n, "score": "price-only (events excluded)",
            "mean_fwd_return_top_risk": round(mean(1), 4), "mean_fwd_return_rest": round(mean(2), 4),
            "share_fell_10pct_top_risk": round(mean(3), 4), "share_fell_10pct_rest": round(mean(4), 4),
            "dates_top_risk_underperformed": sum(1 for r in results if r[1] < r[2]),
            "caveats": ["survivorship: only names in today's list", "no costs", "overlapping windows if step < horizon",
                        "this run is one trial of one scoring policy; a result here is not evidence of predictive power",
                        "NSE closes are knowable from the next IST midnight by assumption"]}


@mcp.tool()
def news_search(query: str = "", symbol: str = "", as_of: str = "2100-01-01", limit: int = 20) -> dict[str, Any]:
    """Headlines saved from the news feeds, newest first, that were published at or before as_of. Filter by words in
    the title and/or a ticker. Each row shows its source, publisher link and the deterministic flags it triggered.
    Only headlines since collection began exist (feeds do not give history)."""
    return _answer(
        "SELECT d.knowable_at AS published_at, d.title, d.source, d.link_basis, d.url, "
        "coalesce((SELECT array_agg(f.flag ORDER BY f.flag) FROM pit.document_flag f WHERE f.document_id = d.document_id), '{}') AS flags "
        "FROM pit.document d WHERE d.kind = 'news' AND d.knowable_at <= %s::timestamptz "
        "AND (%s = '' OR d.title ILIKE '%%' || %s || '%%') AND (%s = '' OR (d.instrument_id IN "
        "(SELECT instrument_id FROM pit.instrument_ticker WHERE ticker = upper(regexp_replace(%s, '\\.NS$', ''))) "
        "AND (d.link_basis NOT LIKE 'search_query:%%' OR d.title ILIKE '%%' || regexp_replace(%s, '\\.NS$', '') || '%%' "
        "OR d.title ILIKE '%%' || (SELECT split_part(iss.legal_name, ' ', 1) FROM pit.instrument i JOIN pit.issuer iss "
        "USING (issuer_id) WHERE i.instrument_id = d.instrument_id) || '%%'))) "
        "ORDER BY d.knowable_at DESC LIMIT %s", (_ts(as_of), query, query, symbol, symbol, symbol, limit),
        "No saved headline matches. Run a news sweep (bash run.sh collect news) and reload.")


@mcp.tool()
def filings_list(symbol: str = "", form: str = "", as_of: str = "2100-01-01", limit: int = 20) -> dict[str, Any]:
    """SEC filings saved for a US ticker (form, 8-K item codes, acceptance time) that were public at as_of, newest
    first, with their flags. Only the filing record is saved, not the filing text. Indian filings are not collected."""
    return _answer(
        "SELECT d.knowable_at AS accepted_at, d.form, d.items, d.url, "
        "coalesce((SELECT array_agg(f.flag ORDER BY f.flag) FROM pit.document_flag f WHERE f.document_id = d.document_id), '{}') AS flags "
        "FROM pit.document d WHERE d.kind = 'filing' AND d.knowable_at <= %s::timestamptz "
        "AND d.instrument_id IN (SELECT instrument_id FROM pit.instrument_ticker WHERE ticker = upper(%s)) "
        "AND (%s = '' OR d.form = %s) ORDER BY d.knowable_at DESC LIMIT %s", (_ts(as_of), symbol, form, form, limit),
        "No saved filings for that ticker. Only the collected US companies have filing lists.")

# --- knowledge graph (sectors, companies, supply links) and stateless watchlists -----------------------------
# The graph holds companies, sectors and supplier-customer links, built by graph_loader.py from saved files and
# two optional CSVs. A watchlist is a list of tickers passed in per call and tagged 'view' (observing) or
# 'portfolio' (actively held). Nothing about a person is stored (RB-3): the lists exist only for the call.
GRAPH_NOTE = ("Sector comes from the NSE index lists (one industry per company) and SEC SIC codes (one per company). "
              "Supplier and customer links exist only where a CSV row names a source; there is no automatic source.")


def _node(c: Any, text: str) -> dict[str, Any] | None:
    """graph.company row for 'NSE:SYM', 'US:TICKER' or a bare ticker (NSE tried first)."""
    t = text.strip()
    cands = [t.upper()] if re.match(r"^(NSE|US):", t, re.I) else [f"NSE:{t.upper()}", f"US:{t.upper()}"]
    for nid in cands:
        r = c.execute("SELECT * FROM graph.company WHERE node_id = %s", (nid,)).fetchone()
        if r:
            return r
    return None


def _sectors(c: Any, nid: str) -> list[str]:
    return [r["label"] for r in c.execute(
        "SELECT s.label FROM graph.company_sector cs JOIN graph.sector s USING (sector_id) WHERE cs.node_id = %s ORDER BY 1",
        (nid,)).fetchall()]


def _links(c: Any, nid: str) -> dict[str, list[dict[str, Any]]]:
    sup = c.execute("SELECT e.src AS node_id, co.name, e.relation, e.source FROM graph.edge e JOIN graph.company co "
                    "ON co.node_id = e.src WHERE e.dst = %s", (nid,)).fetchall()
    cus = c.execute("SELECT e.dst AS node_id, co.name, e.relation, e.source FROM graph.edge e JOIN graph.company co "
                    "ON co.node_id = e.dst WHERE e.src = %s", (nid,)).fetchall()
    return {"suppliers": [dict(r) for r in sup], "customers": [dict(r) for r in cus]}


@mcp.tool()
def graph_company(symbol: str, depth: int = 2) -> dict[str, Any]:
    """Where a company sits in the graph: its sectors, how many peers share each sector, and its suppliers and
    customers out to `depth` hops (1 to 3). Use NSE:SYMBOL or US:TICKER, or a bare ticker."""
    if not 1 <= depth <= 3:
        return {"error": "depth must be 1, 2 or 3.", "depth_given": depth}
    with _conn() as c:
        n = _node(c, symbol)
        if n is None:
            return {"error": "Not in the graph. Run `bash run.sh graph` after a load, or the ticker is not in a saved list.",
                    "note": GRAPH_NOTE}
        sectors = []
        for r in c.execute("SELECT s.sector_id, s.label, cs.basis, cs.source FROM graph.company_sector cs "
                           "JOIN graph.sector s USING (sector_id) WHERE cs.node_id = %s ORDER BY 2", (n["node_id"],)).fetchall():
            peers = c.execute("SELECT co.node_id FROM graph.company_sector cs JOIN graph.company co USING (node_id) "
                              "WHERE cs.sector_id = %s AND cs.node_id <> %s ORDER BY co.node_id LIMIT 12",
                              (r["sector_id"], n["node_id"])).fetchall()
            total = c.execute("SELECT count(*) AS n FROM graph.company_sector WHERE sector_id = %s", (r["sector_id"],)).fetchone()["n"]
            sectors.append({"sector": r["label"], "basis": r["basis"], "source": r["source"],
                            "companies_in_sector": total, "sample_peers": [p["node_id"] for p in peers]})
        up, down, seen = [], [], {n["node_id"]}
        frontier = [n["node_id"]]
        for hop in range(1, depth + 1):
            nxt = []
            for f in frontier:
                for s in _links(c, f)["suppliers"]:
                    if s["node_id"] not in seen:
                        seen.add(s["node_id"]); nxt.append(s["node_id"]); up.append(s | {"hop": hop, "via": f})
            frontier = nxt
        seen, frontier = {n["node_id"]}, [n["node_id"]]
        for hop in range(1, depth + 1):
            nxt = []
            for f in frontier:
                for s in _links(c, f)["customers"]:
                    if s["node_id"] not in seen:
                        seen.add(s["node_id"]); nxt.append(s["node_id"]); down.append(s | {"hop": hop, "via": f})
            frontier = nxt
    return {"company": {k: _plain(v) for k, v in n.items()}, "sectors": sectors, "suppliers_upstream": up,
            "customers_downstream": down, "multi_sector": len(sectors) > 1,
            "note": GRAPH_NOTE + (" No supplier or customer rows are recorded for this company." if not up and not down else "")}


@mcp.tool()
def graph_sector(sector: str, limit: int = 60) -> dict[str, Any]:
    """Companies in every sector whose name contains the text (case-insensitive), with each company's other sectors.
    Examples: 'Metals', 'Pharma', 'Semiconductors', 'Electronic Computers'."""
    return _answer(
        "SELECT s.label AS sector, s.scheme, co.node_id, co.name, (SELECT array_agg(s2.label ORDER BY s2.label) "
        "FROM graph.company_sector c2 JOIN graph.sector s2 USING (sector_id) WHERE c2.node_id = co.node_id "
        "AND c2.sector_id <> s.sector_id) AS also_in FROM graph.sector s JOIN graph.company_sector cs USING (sector_id) "
        "JOIN graph.company co USING (node_id) WHERE s.label ILIKE '%%' || %s || '%%' ORDER BY s.label, co.node_id LIMIT %s",
        (sector, limit), "No sector matches that text. Try graph_company on a ticker to see its sector names.")


def _resolve_list(c: Any, names: list[str]) -> list[dict[str, Any]]:
    out = []
    for raw in names:
        n = _node(c, raw)
        out.append({"input": raw, "node": n})
    return out


def _score_nodes(c: Any, items: list[dict[str, Any]], as_of: str, kind: str) -> list[dict[str, Any]]:
    t = _ts(as_of)
    rows = []
    for it in items:
        n = it["node"]
        if n is None or n["instrument_id"] is None:
            rows.append({"input": it["input"], "kind": kind, "error": "Not in the graph or no saved prices."})
            continue
        r = _risk_core(c, n["instrument_id"], n["node_id"], as_of, t)
        if "error" in r:
            rows.append({"input": it["input"], "node_id": n["node_id"], "kind": kind, "error": r["error"]})
            continue
        rows.append({"input": it["input"], "node_id": n["node_id"], "kind": kind, "sectors": _sectors(c, n["node_id"]),
                     "score": r["score"]["score"], "band": r["score"]["band"], "vol60": r["metrics"]["vol60"],
                     "drawdown_now": r["metrics"]["drawdown_now"], "cvar95_1d": r["metrics"]["cvar95_1d"],
                     "adverse_count_90d": r["events_90d"]["adverse_count"],
                     "adverse_severity_90d": r["events_90d"]["adverse_severity"], "events_used": r["score"]["events_used"],
                     "latest_adverse": [d["title"] for d in r["recent_adverse_documents"][:3]]})
    return rows


@mcp.tool()
def watchlist_score(tickers: list[str], kind: str, as_of: str) -> dict[str, Any]:
    """Score a list of tickers as they stood at as_of. kind is 'view' (names the user is only observing) or
    'portfolio' (names actively held). Adds sector concentration and any supplier or customer links between the
    names. The list is used for this call only and is not stored."""
    if kind not in ("view", "portfolio"):
        return {"error": "kind must be 'view' or 'portfolio'."}
    with _conn() as c:
        rows = _score_nodes(c, _resolve_list(c, tickers), as_of, kind)
        ids = [r["node_id"] for r in rows if "node_id" in r]
        links = c.execute("SELECT src, dst, relation, source FROM graph.edge WHERE src = ANY(%s) AND dst = ANY(%s)",
                          (ids, ids)).fetchall() if ids else []
    scored = [r for r in rows if "score" in r]
    conc: dict[str, int] = {}
    for r in scored:
        for s in r["sectors"]:
            conc[s] = conc.get(s, 0) + 1
    return {"kind": kind, "as_of": as_of, "rows": rows,
            "summary": {"scored": len(scored), "of": len(rows),
                        "mean_score": round(sum(r["score"] for r in scored) / len(scored), 1) if scored else None,
                        "high_band": [r["node_id"] for r in scored if r["band"] == "high"],
                        "sector_counts": dict(sorted(conc.items(), key=lambda kv: -kv[1]))},
            "links_within_list": [dict(link) for link in links], "note": GRAPH_NOTE, "caveat": RISK_CAVEAT}


@mcp.tool()
def weekly_risk_report(views: list[str], portfolio: list[str], as_of: str, peers_per_name: int = 5) -> dict[str, Any]:
    """Weekly risk review. Scores the viewed names and the portfolio names separately, then lists same-sector
    peers that score lower than each name, as a screening list to look at. Also shows suppliers and customers
    that sit on the lists or score high. Lists are used for this call only. Descriptive screening, not advice."""
    out: dict[str, Any] = {"as_of": as_of}
    with _conn() as c:
        for kind, names in (("view", views), ("portfolio", portfolio)):
            out[kind] = _score_nodes(c, _resolve_list(c, names), as_of, kind)
        listed = {r["node_id"] for k in ("view", "portfolio") for r in out[k] if "node_id" in r}
        review = []
        for r in out["portfolio"] + out["view"]:
            if "score" not in r:
                continue
            peers = c.execute(
                "SELECT DISTINCT co.node_id, co.instrument_id FROM graph.company_sector a JOIN graph.company_sector b "
                "ON a.sector_id = b.sector_id AND b.node_id <> a.node_id JOIN graph.company co ON co.node_id = b.node_id "
                "WHERE a.node_id = %s AND co.instrument_id IS NOT NULL AND co.node_id <> ALL(%s) ORDER BY co.node_id LIMIT 40",
                (r["node_id"], list(listed))).fetchall()
            scored = []
            for p in peers:
                s = _risk_core(c, p["instrument_id"], p["node_id"], as_of, _ts(as_of))
                if "score" in s:
                    scored.append({"node_id": p["node_id"], "score": s["score"]["score"], "band": s["score"]["band"]})
            lower = sorted((s for s in scored if s["score"] < r["score"]), key=lambda s: s["score"])[:peers_per_name]
            review.append({"name": r["node_id"], "kind": r["kind"], "score": r["score"], "band": r["band"],
                           "lower_scoring_peers_in_same_sector": lower, "peers_checked": len(scored)})
        exposure = []
        for r in out["portfolio"]:
            if "node_id" not in r:
                continue
            lk = _links(c, r["node_id"])
            for side in ("suppliers", "customers"):
                for x in lk[side]:
                    exposure.append({"portfolio_name": r["node_id"], "relation": side, "counterparty": x["node_id"],
                                     "on_a_list": x["node_id"] in listed, "source": x["source"]})
    out["review"] = review
    out["supply_exposure"] = exposure
    out["note"] = GRAPH_NOTE
    out["caveat"] = RISK_CAVEAT + " Peers listed are a screening aid from sector membership alone, not a suggestion to buy or sell."
    return out


if __name__ == "__main__":
    mcp.run()
