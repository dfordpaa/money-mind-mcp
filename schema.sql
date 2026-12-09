-- Scratch schema for the saved public files. Local only, rebuildable from data/raw/.
-- This is NOT the product schema (ADR-0012). It has no two clocks and no admission tests.
CREATE SCHEMA IF NOT EXISTS explore;

CREATE TABLE IF NOT EXISTS explore.source_file (
    file        text PRIMARY KEY,          -- path under data/raw
    sha256_16   text NOT NULL,
    bytes       bigint NOT NULL,
    fetched_at  timestamptz,               -- from manifest.tsv; null for files copied from early probes
    http        int,
    url         text,
    loaded_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS explore.nse_bhav (
    trade_date date NOT NULL, symbol text NOT NULL, series text NOT NULL, isin text,
    open numeric, high numeric, low numeric, close numeric, last numeric, prev_close numeric,
    volume bigint, turnover numeric, trades bigint, format text NOT NULL,
    file text NOT NULL REFERENCES explore.source_file(file),
    PRIMARY KEY (trade_date, symbol, series)
);

CREATE TABLE IF NOT EXISTS explore.nse_listing (
    symbol text PRIMARY KEY, name text, series text, listed_on date, isin text,
    face_value numeric, paid_up_value numeric, market_lot int,
    file text NOT NULL REFERENCES explore.source_file(file)
);

CREATE TABLE IF NOT EXISTS explore.nse_delivery (
    trade_date date NOT NULL, symbol text NOT NULL, series text NOT NULL,
    prev_close numeric, open numeric, high numeric, low numeric, last numeric, close numeric,
    avg_price numeric, traded_qty bigint, turnover_lacs numeric, trades bigint,
    deliverable_qty bigint, deliverable_pct numeric,
    file text NOT NULL REFERENCES explore.source_file(file),
    PRIMARY KEY (trade_date, symbol, series)
);

CREATE TABLE IF NOT EXISTS explore.nse_index (
    index_name text NOT NULL, index_date date NOT NULL,
    open numeric, high numeric, low numeric, close numeric, points_change numeric, change_pct numeric,
    volume bigint, turnover_cr numeric, pe numeric, pb numeric, div_yield numeric,
    file text NOT NULL REFERENCES explore.source_file(file),
    PRIMARY KEY (index_name, index_date)
);

CREATE TABLE IF NOT EXISTS explore.us_listing (
    symbol text NOT NULL, name text, exchange_code text, market_category text,
    etf boolean, test_issue boolean,
    file text NOT NULL REFERENCES explore.source_file(file)
);
CREATE INDEX IF NOT EXISTS us_listing_symbol ON explore.us_listing (symbol);

CREATE TABLE IF NOT EXISTS explore.sec_ticker (
    cik bigint NOT NULL, ticker text, name text, exchange text,
    file text NOT NULL REFERENCES explore.source_file(file)
);
CREATE INDEX IF NOT EXISTS sec_ticker_ticker ON explore.sec_ticker (ticker);

CREATE TABLE IF NOT EXISTS explore.sec_filing (
    accession text PRIMARY KEY, cik bigint NOT NULL,
    filing_date date, accepted_at timestamptz,   -- accepted_at is the SEC acceptanceDateTime, UTC
    report_date date, form text, items text, primary_doc text, is_xbrl boolean,
    file text NOT NULL REFERENCES explore.source_file(file)
);
CREATE INDEX IF NOT EXISTS sec_filing_cik_form ON explore.sec_filing (cik, form, accepted_at DESC);

CREATE TABLE IF NOT EXISTS explore.sec_fact (
    cik bigint NOT NULL, taxonomy text NOT NULL, concept text NOT NULL, unit text NOT NULL,
    period_end date, val numeric, accn text, form text, fy int, fp text,
    filed date,                                  -- date only; the acceptance time is in sec_filing
    file text NOT NULL REFERENCES explore.source_file(file)
);
CREATE INDEX IF NOT EXISTS sec_fact_lookup ON explore.sec_fact (cik, concept, filed DESC);

CREATE TABLE IF NOT EXISTS explore.sec_frame (
    concept text NOT NULL, period text NOT NULL, unit text NOT NULL,
    cik bigint NOT NULL, entity text, loc text, period_end date, val numeric, accn text,
    file text NOT NULL REFERENCES explore.source_file(file)
);

CREATE TABLE IF NOT EXISTS explore.yahoo_bar (
    symbol text NOT NULL, bar_date date NOT NULL, currency text,
    open numeric, high numeric, low numeric, close numeric, volume bigint,
    file text NOT NULL REFERENCES explore.source_file(file),
    PRIMARY KEY (symbol, bar_date)
);

CREATE TABLE IF NOT EXISTS explore.amfi_nav (
    scheme_code bigint PRIMARY KEY, isin_payout_growth text, isin_reinvest text, name text, plan text,
    option text, nav numeric, nav_date date, amc text, category text,
    file text NOT NULL REFERENCES explore.source_file(file)
);

CREATE TABLE IF NOT EXISTS explore.mf_scheme (
    scheme_code bigint PRIMARY KEY, fund_house text, scheme_type text, scheme_category text, name text,
    file text NOT NULL REFERENCES explore.source_file(file)
);

CREATE TABLE IF NOT EXISTS explore.mf_nav_hist (
    scheme_code bigint NOT NULL, nav_date date NOT NULL, nav numeric,
    file text NOT NULL REFERENCES explore.source_file(file),
    PRIMARY KEY (scheme_code, nav_date)
);

CREATE TABLE IF NOT EXISTS explore.nse_fo (
    trade_date date NOT NULL, instrument text NOT NULL,   -- IDF/IDO index, STF/STO stock; F future, O option
    symbol text NOT NULL, expiry date, strike numeric, opt_type text,
    open numeric, high numeric, low numeric, close numeric, settle numeric, underlying numeric,
    open_interest bigint, change_in_oi bigint, volume bigint, turnover numeric, lot int,
    file text NOT NULL REFERENCES explore.source_file(file)
);
CREATE INDEX IF NOT EXISTS nse_fo_lookup ON explore.nse_fo (symbol, trade_date, expiry);

CREATE TABLE IF NOT EXISTS explore.nse_etf (
    symbol text PRIMARY KEY, underlying text, name text, listed_on date, market_lot int, isin text,
    face_value numeric, etf_underlying text,
    file text NOT NULL REFERENCES explore.source_file(file)
);
