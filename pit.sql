-- Point-in-time layer (ADR-0012 `pit` and `registry`, as far as saved files allow). Derived from the scratch
-- `explore` tables on every load. Insert-only by trigger (E-30); every read goes through pit.obs_as_of (E-33).
-- Nothing here makes the saved files good enough: pit.admission_result says, test by test, what still fails.
DROP SCHEMA IF EXISTS pit CASCADE;
DROP SCHEMA IF EXISTS registry CASCADE;
CREATE SCHEMA pit;
CREATE SCHEMA registry;

CREATE FUNCTION pit.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'pit.% is insert-only: no update, no delete (E-30)', TG_TABLE_NAME; END $$;

-- Source documents: one row per saved file. The hash is the key; the bytes stay on disk.
CREATE TABLE pit.source_document (
    content_hash text PRIMARY KEY, file text NOT NULL UNIQUE, origin text,
    published_at timestamptz,            -- not in the files; always null
    retrieved_at timestamptz, retrieved_known boolean NOT NULL,
    media_type text NOT NULL, byte_size bigint NOT NULL,
    admission_status text NOT NULL DEFAULT 'not_assessed');
INSERT INTO pit.source_document (content_hash, file, origin, retrieved_at, retrieved_known, media_type, byte_size)
SELECT DISTINCT ON (sha256_16) sha256_16, file, url, fetched_at, fetched_at IS NOT NULL,
       CASE WHEN file ~ '\.zip$' THEN 'application/zip' WHEN file ~ '\.json$' THEN 'application/json'
            WHEN file ~ '\.csv$' THEN 'text/csv' ELSE 'text/plain' END, bytes
FROM explore.source_file ORDER BY sha256_16, file;

CREATE TABLE pit.issuer (issuer_id bigint PRIMARY KEY, legal_name text NOT NULL, basis text NOT NULL);
CREATE TABLE pit.issuer_identifier (
    issuer_id bigint NOT NULL REFERENCES pit.issuer, scheme text NOT NULL, value text NOT NULL,
    valid_from date, valid_to date, PRIMARY KEY (scheme, value));
CREATE TABLE pit.instrument (
    instrument_id bigint PRIMARY KEY, issuer_id bigint NOT NULL REFERENCES pit.issuer,
    venue text NOT NULL, instrument_key text NOT NULL, type text NOT NULL, currency text NOT NULL,
    listed_on date, delisted_on date,    -- from the NSE delisted list only; null = not known to be delisted
    first_seen date, last_seen date,     -- first and last saved price day
    in_current_listing boolean NOT NULL, UNIQUE (venue, instrument_key));
CREATE TABLE pit.instrument_ticker (
    instrument_id bigint NOT NULL REFERENCES pit.instrument, ticker text NOT NULL,
    valid_from date, valid_to date,      -- observed span in saved files, not the true span
    basis text NOT NULL, PRIMARY KEY (instrument_id, ticker));
CREATE INDEX instrument_ticker_ticker ON pit.instrument_ticker (ticker);

-- NSE: one instrument per ISIN (or per symbol when a row has no ISIN), so a rename keeps one instrument.
CREATE TEMP TABLE nse_keys AS
SELECT coalesce(isin, 'SYM:' || symbol) AS k, symbol, min(trade_date) AS fs, max(trade_date) AS ls
FROM explore.nse_bhav WHERE series = 'EQ' GROUP BY 1, 2;
CREATE TEMP TABLE nse_inst AS
SELECT row_number() OVER (ORDER BY k) AS n, k, max(name) AS name, min(listed_on) AS listed_on FROM (
    SELECT coalesce(isin, 'SYM:' || symbol) AS k, name, listed_on FROM explore.nse_listing
    UNION ALL SELECT k, NULL, NULL FROM nse_keys
    UNION ALL SELECT 'SYM:' || symbol, company, NULL FROM explore.nse_delisted d
              WHERE NOT EXISTS (SELECT 1 FROM nse_keys nk WHERE nk.symbol = d.symbol)) x GROUP BY k;
INSERT INTO pit.issuer SELECT n, coalesce(name, 'unknown (price file symbol only)'), 'NSE listing and price files' FROM nse_inst;
INSERT INTO pit.issuer_identifier SELECT n, 'ISIN', k, NULL, NULL FROM nse_inst WHERE k NOT LIKE 'SYM:%';
INSERT INTO pit.instrument
SELECT i.n, i.n, 'NSE', i.k, 'equity', 'INR', i.listed_on,
       CASE WHEN EXISTS (SELECT 1 FROM explore.nse_listing l WHERE coalesce(l.isin, 'SYM:' || l.symbol) = i.k) THEN NULL ELSE
         coalesce((SELECT min(d.delisted_on) FROM explore.nse_delisted d JOIN nse_keys nk ON nk.symbol = d.symbol
                   WHERE nk.k = i.k AND d.delisted_on >= nk.ls),
                  (SELECT min(d.delisted_on) FROM explore.nse_delisted d WHERE 'SYM:' || d.symbol = i.k)) END,
       (SELECT min(fs) FROM nse_keys WHERE k = i.k), (SELECT max(ls) FROM nse_keys WHERE k = i.k),
       EXISTS (SELECT 1 FROM explore.nse_listing l WHERE coalesce(l.isin, 'SYM:' || l.symbol) = i.k)
FROM nse_inst i;
INSERT INTO pit.instrument_ticker
SELECT i.n, t.symbol, min(t.vf), CASE WHEN bool_or(t.cur) THEN NULL ELSE max(t.vt) END,
       string_agg(DISTINCT t.basis, ' + ')
FROM (SELECT k, symbol, fs AS vf, ls AS vt, false AS cur, 'saved price files' AS basis FROM nse_keys
      UNION ALL SELECT coalesce(isin, 'SYM:' || symbol), symbol, listed_on, NULL, true, 'current listing'
      FROM explore.nse_listing
      UNION ALL SELECT 'SYM:' || symbol, symbol, NULL, delisted_on, false, 'NSE delisted list' FROM explore.nse_delisted d
                WHERE NOT EXISTS (SELECT 1 FROM nse_keys nk WHERE nk.symbol = d.symbol)) t JOIN nse_inst i ON i.k = t.k GROUP BY i.n, t.symbol;

-- US: one issuer per SEC CIK where the ticker matches, else per symbol. Current names only.
CREATE TEMP TABLE us_sym AS
SELECT DISTINCT ON (u.symbol) u.symbol, u.name, u.etf, s.cik
FROM explore.us_listing u LEFT JOIN explore.sec_ticker s ON upper(s.ticker) = upper(u.symbol)
ORDER BY u.symbol, s.cik;
CREATE TEMP TABLE us_iss AS
SELECT (SELECT max(issuer_id) FROM pit.issuer) + row_number() OVER (ORDER BY ik) AS iid, ik, min(name) AS name, min(cik) AS cik
FROM (SELECT coalesce('CIK:' || cik, 'SYM:' || symbol) AS ik, name, cik FROM us_sym) x GROUP BY ik;
INSERT INTO pit.issuer SELECT iid, coalesce(name, 'unknown'), 'Nasdaq Trader listing / SEC ticker file' FROM us_iss;
INSERT INTO pit.issuer_identifier SELECT iid, 'CIK', cik::text, NULL, NULL FROM us_iss WHERE cik IS NOT NULL;
CREATE TEMP TABLE us_inst AS
SELECT (SELECT max(instrument_id) FROM pit.instrument) + row_number() OVER (ORDER BY s.symbol) AS n,
       s.symbol, s.etf, i.iid
FROM us_sym s JOIN us_iss i ON i.ik = coalesce('CIK:' || s.cik, 'SYM:' || s.symbol);
INSERT INTO pit.instrument
SELECT n, iid, 'US', symbol, CASE WHEN etf THEN 'etf' ELSE 'equity' END, 'USD', NULL, NULL, NULL, NULL, true FROM us_inst;
INSERT INTO pit.instrument_ticker SELECT n, symbol, NULL, NULL, 'current listing' FROM us_inst;


-- Observations: two clocks. knowable_at is when a reader could have known the value.
CREATE TABLE pit.observation (
    observation_id bigint PRIMARY KEY, instrument_id bigint NOT NULL REFERENCES pit.instrument,
    field text NOT NULL, value_num numeric NOT NULL, unit text NOT NULL,
    event_at timestamptz NOT NULL, knowable_at timestamptz NOT NULL, knowable_basis text NOT NULL,
    source_document_hash text NOT NULL REFERENCES pit.source_document,
    class text NOT NULL DEFAULT 'reported', bias_flag text,
    supersedes_id bigint REFERENCES pit.observation, CHECK (knowable_at >= event_at));

-- SEC facts first (numbered in order so a restatement points at the value it replaced).
-- knowable at the SEC acceptance time of the filing that reported the value.
INSERT INTO pit.observation (observation_id, instrument_id, field, value_num, unit, event_at, knowable_at,
                             knowable_basis, source_document_hash, class, bias_flag, supersedes_id)
WITH s AS (
    SELECT (SELECT min(i2.instrument_id) FROM pit.instrument i2 JOIN pit.issuer_identifier x ON x.issuer_id = i2.issuer_id
            WHERE x.scheme = 'CIK' AND x.value = f.cik::text AND i2.venue = 'US') AS instrument_id,
           f.taxonomy || ':' || f.concept AS field, f.val AS value_num, f.unit,
           (f.period_end::timestamp AT TIME ZONE 'UTC') AS event_at,
           greatest(coalesce(fl.accepted_at, ((f.filed + 1)::timestamp AT TIME ZONE 'UTC')), (f.period_end::timestamp AT TIME ZONE 'UTC')) AS knowable_at,
           CASE WHEN fl.accepted_at IS NOT NULL THEN 'sec_accepted_at' ELSE 'filed_date_plus_one' END AS knowable_basis,
           sd.content_hash AS h
    FROM explore.sec_fact f
    LEFT JOIN explore.sec_filing fl ON fl.accession = f.accn
    JOIN pit.source_document sd ON sd.file = f.file
    WHERE f.val IS NOT NULL AND f.period_end IS NOT NULL AND f.filed IS NOT NULL
), n AS (
    SELECT row_number() OVER (ORDER BY instrument_id, field, unit, event_at, knowable_at, h) AS id, s.*
    FROM s WHERE instrument_id IS NOT NULL)
SELECT id, instrument_id, field, value_num, unit, event_at, knowable_at, knowable_basis, h, 'reported', NULL,
       CASE WHEN lag(value_num) OVER w IS DISTINCT FROM value_num THEN lag(id) OVER w END
FROM n WINDOW w AS (PARTITION BY instrument_id, field, unit, event_at ORDER BY knowable_at, id);
CREATE SEQUENCE pit.obs_seq;
SELECT setval('pit.obs_seq', coalesce((SELECT max(observation_id) FROM pit.observation), 0) + 1, false);

-- Yahoo symbol to instrument (.NS = NSE, otherwise a US ticker).
CREATE TEMP TABLE yahoo_map AS
SELECT y.symbol, m.instrument_id FROM (SELECT DISTINCT symbol FROM explore.yahoo_bar) y
JOIN LATERAL (SELECT i2.instrument_id FROM pit.instrument i2 JOIN pit.instrument_ticker tk USING (instrument_id)
              WHERE tk.ticker = regexp_replace(upper(y.symbol), '\.NS$', '')
                AND i2.venue = CASE WHEN y.symbol ~ '\.NS$' THEN 'NSE' ELSE 'US' END AND i2.in_current_listing
              ORDER BY i2.instrument_id LIMIT 1) m ON true;

-- NSE daily price file: close and volume. Publication time is not in the file: assume knowable from the next
-- IST midnight. Names with Yahoo coverage have corporate actions (partial); the rest are unverified.
INSERT INTO pit.observation (observation_id, instrument_id, field, value_num, unit, event_at, knowable_at,
                             knowable_basis, source_document_hash, class, bias_flag)
SELECT nextval('pit.obs_seq'), i.instrument_id, f.field, f.v, CASE WHEN f.field = 'volume' THEN 'shares' ELSE 'INR' END,
       ((b.trade_date + time '15:30') AT TIME ZONE 'Asia/Kolkata'),
       (((b.trade_date + 1) + time '00:00') AT TIME ZONE 'Asia/Kolkata'),
       'assumed_next_day_start_ist', sd.content_hash, 'reported',
       CASE WHEN i.instrument_id IN (SELECT instrument_id FROM yahoo_map) THEN 'raw_price_corp_actions_unofficial'
            ELSE 'raw_price_no_corp_actions' END
FROM explore.nse_bhav b
JOIN pit.instrument i ON i.venue = 'NSE' AND i.instrument_key = coalesce(b.isin, 'SYM:' || b.symbol)
JOIN pit.source_document sd ON sd.file = b.file
CROSS JOIN LATERAL (VALUES ('close', b.close), ('volume', b.volume::numeric)) f(field, v)
WHERE b.series = 'EQ' AND f.v IS NOT NULL;

-- Yahoo bars (unofficial): close only.
INSERT INTO pit.observation (observation_id, instrument_id, field, value_num, unit, event_at, knowable_at,
                             knowable_basis, source_document_hash, class, bias_flag)
SELECT nextval('pit.obs_seq'), m.instrument_id, 'yahoo_close', y.close, coalesce(y.currency, 'unknown'),
       CASE WHEN y.symbol ~ '\.NS$' THEN ((y.bar_date + time '15:30') AT TIME ZONE 'Asia/Kolkata')
            ELSE ((y.bar_date + time '16:00') AT TIME ZONE 'America/New_York') END,
       CASE WHEN y.symbol ~ '\.NS$' THEN (((y.bar_date + 1) + time '00:00') AT TIME ZONE 'Asia/Kolkata')
            ELSE (((y.bar_date + 1) + time '00:00') AT TIME ZONE 'America/New_York') END,
       'assumed_next_day_start_local', sd.content_hash, 'reported', 'unofficial_source'
FROM explore.yahoo_bar y JOIN yahoo_map m USING (symbol) JOIN pit.source_document sd ON sd.file = y.file
WHERE y.close IS NOT NULL;
CREATE INDEX observation_lookup ON pit.observation (instrument_id, field, knowable_at);
CREATE INDEX observation_knowable ON pit.observation (knowable_at);

-- Corporate actions: Yahoo splits and dividends (unofficial, only for symbols collected) and NSE delistings.
CREATE TABLE pit.corporate_action (
    action_id bigint PRIMARY KEY, instrument_id bigint NOT NULL REFERENCES pit.instrument,
    kind text NOT NULL CHECK (kind IN ('split', 'bonus', 'dividend', 'merger', 'delisting')),
    ex_date date NOT NULL,
    ratio_num numeric, ratio_den numeric,   -- split/bonus: ratio_num new shares per ratio_den old; price factor = den/num
    amount numeric, knowable_at timestamptz NOT NULL, source_document_hash text REFERENCES pit.source_document);
INSERT INTO pit.corporate_action
SELECT row_number() OVER (ORDER BY e.symbol, e.event_date, e.kind), m.instrument_id, e.kind, e.event_date,
       e.ratio_num, e.ratio_den, e.amount,
       (((e.event_date + 1) + time '00:00') AT TIME ZONE CASE WHEN e.symbol ~ '\.NS$' THEN 'Asia/Kolkata' ELSE 'America/New_York' END),
       sd.content_hash
FROM explore.yahoo_event e JOIN yahoo_map m USING (symbol) JOIN pit.source_document sd ON sd.file = e.file;
INSERT INTO pit.corporate_action
SELECT (SELECT coalesce(max(action_id), 0) FROM pit.corporate_action) + row_number() OVER (ORDER BY i.instrument_id),
       i.instrument_id, 'delisting', i.delisted_on, NULL, NULL, NULL,
       (((i.delisted_on + 1) + time '00:00') AT TIME ZONE 'Asia/Kolkata'),
       (SELECT content_hash FROM pit.source_document WHERE file = 'nse/delisted.csv')
FROM pit.instrument i WHERE i.delisted_on IS NOT NULL;

-- Last saved bar of names that are gone (delisted, or absent from today's listing and not traded for 30 days).
CREATE TABLE pit.final_return (
    instrument_id bigint PRIMARY KEY REFERENCES pit.instrument, confirmed_delisted boolean NOT NULL,
    last_bar date NOT NULL, last_close numeric NOT NULL, prev_close numeric, last_day_return numeric,
    basis text NOT NULL);
INSERT INTO pit.final_return
SELECT i.instrument_id, i.delisted_on IS NOT NULL, i.last_seen, b.close, b.prev_close,
       CASE WHEN b.prev_close > 0 THEN b.close / b.prev_close - 1 END,
       'last saved bar; not a return net of any delisting payout'
FROM pit.instrument i
JOIN explore.nse_bhav b ON b.series = 'EQ' AND b.trade_date = i.last_seen AND coalesce(b.isin, 'SYM:' || b.symbol) = i.instrument_key
WHERE i.venue = 'NSE' AND NOT i.in_current_listing AND i.last_seen < (SELECT max(trade_date) FROM explore.nse_bhav) - 30
ON CONFLICT DO NOTHING;

-- Index membership: only the current constituent lists exist, valid from the day they were fetched.
CREATE TABLE pit.index_membership (
    index_name text NOT NULL, instrument_id bigint NOT NULL REFERENCES pit.instrument,
    valid_from date NOT NULL, valid_to date, basis text NOT NULL);
INSERT INTO pit.index_membership
SELECT c.index_name, i.instrument_id, coalesce(sf.fetched_at::date, sf.loaded_at::date), NULL,
       'current constituent list at fetch; earlier membership unknown'
FROM explore.index_constituent c JOIN explore.source_file sf ON sf.file = c.file
JOIN pit.instrument i ON i.venue = 'NSE' AND i.instrument_key = coalesce(c.isin, 'SYM:' || c.symbol);

CREATE TABLE pit.universe_member (
    universe text NOT NULL, as_of date NOT NULL, instrument_id bigint NOT NULL REFERENCES pit.instrument,
    PRIMARY KEY (universe, as_of, instrument_id));
-- Saved days only: names that traded on that day, dead ones included if their file is saved.
INSERT INTO pit.universe_member
SELECT 'nse_traded_eq', b.trade_date, i.instrument_id
FROM explore.nse_bhav b JOIN pit.instrument i ON i.venue = 'NSE' AND i.instrument_key = coalesce(b.isin, 'SYM:' || b.symbol)
WHERE b.series = 'EQ' ON CONFLICT DO NOTHING;

-- Documents: filings and news, each knowable at its own publication time (SEC acceptance time, feed pubDate).
CREATE TABLE pit.document (
    document_id bigint PRIMARY KEY, kind text NOT NULL CHECK (kind IN ('filing', 'news')), source text NOT NULL,
    title text NOT NULL, url text, published_at timestamptz NOT NULL, knowable_at timestamptz NOT NULL,
    instrument_id bigint REFERENCES pit.instrument, link_basis text NOT NULL,
    form text, items text,                 -- filings: SEC form and 8-K item codes
    source_document_hash text REFERENCES pit.source_document, first_seen_at timestamptz);
INSERT INTO pit.document
SELECT row_number() OVER (ORDER BY f.accepted_at, f.accession), 'filing', 'sec_edgar',
       f.form || coalesce(' items ' || f.items, ''),
       'https://www.sec.gov/Archives/edgar/data/' || f.cik || '/' || replace(f.accession, '-', '') || '/' || coalesce(f.primary_doc, ''),
       f.accepted_at, f.accepted_at, m.instrument_id, 'cik', f.form, f.items, sd.content_hash, NULL
FROM explore.sec_filing f
JOIN LATERAL (SELECT min(i2.instrument_id) AS instrument_id FROM pit.instrument i2
              JOIN pit.issuer_identifier x ON x.issuer_id = i2.issuer_id AND x.scheme = 'CIK' AND x.value = f.cik::text
              WHERE i2.venue = 'US') m ON m.instrument_id IS NOT NULL
JOIN pit.source_document sd ON sd.file = f.file
WHERE f.accepted_at IS NOT NULL;
INSERT INTO pit.document
SELECT (SELECT coalesce(max(document_id), 0) FROM pit.document) + row_number() OVER (ORDER BY n.published_at, n.link, n.query_key),
       'news', n.source, n.title, n.link, n.published_at, n.published_at, m.instrument_id,
       'search_query:' || n.query_key, NULL, NULL, sd.content_hash, n.first_seen
FROM (SELECT DISTINCT ON (query_key, link) query_key, title, link, published_at, file, source,
             min(seen_at) OVER (PARTITION BY query_key, link) AS first_seen
      FROM explore.news_item WHERE published_at IS NOT NULL ORDER BY query_key, link, seen_at) n
JOIN LATERAL (SELECT i2.instrument_id FROM pit.instrument i2 JOIN pit.instrument_ticker tk USING (instrument_id)
              WHERE tk.ticker = regexp_replace(upper(n.query_key), '\.NS$', '')
                AND i2.venue = CASE WHEN n.query_key ~ '\.NS$' THEN 'NSE' ELSE 'US' END AND i2.in_current_listing
              ORDER BY i2.instrument_id LIMIT 1) m ON true
JOIN pit.source_document sd ON sd.file = n.file;
CREATE INDEX document_lookup ON pit.document (instrument_id, knowable_at);

-- Deterministic flag rules. A rule is a pattern with a severity (negative = adverse). Changing one is a new version.
CREATE TABLE registry.flag_rule (
    flag text PRIMARY KEY, scope text NOT NULL CHECK (scope IN ('sec_item', 'title')),
    pattern text NOT NULL, severity int NOT NULL, note text NOT NULL);
INSERT INTO registry.flag_rule VALUES
 ('bankruptcy',              'sec_item', '(^|,)1\.03(,|$)', -3, '8-K item 1.03 bankruptcy or receivership'),
 ('non_reliance_financials', 'sec_item', '(^|,)4\.02(,|$)', -3, '8-K item 4.02 financials should no longer be relied on'),
 ('delisting_notice',        'sec_item', '(^|,)3\.01(,|$)', -3, '8-K item 3.01 delisting or listing-standard notice'),
 ('debt_acceleration',       'sec_item', '(^|,)2\.04(,|$)', -2, '8-K item 2.04 triggering event accelerates an obligation'),
 ('material_impairment',     'sec_item', '(^|,)2\.06(,|$)', -2, '8-K item 2.06 material impairment'),
 ('exit_costs',              'sec_item', '(^|,)2\.05(,|$)', -1, '8-K item 2.05 exit or disposal costs'),
 ('auditor_change',          'sec_item', '(^|,)4\.01(,|$)', -1, '8-K item 4.01 change of auditor'),
 ('officer_director_change', 'sec_item', '(^|,)5\.02(,|$)', -1, '8-K item 5.02 officer or director change (appointments included)'),
 ('fraud_default_insolvency','title', '\m(fraud|insolvency|bankruptcy|bankrupt|default|defaults|defaulted|delisting|delisted|scam|embezzlement)\M', -3, 'headline: fraud, default, insolvency, delisting'),
 ('investigation_penalty',   'title', '\m(probe|investigation|investigating|subpoena|raid|raids|lawsuit|sued|penalty|fined|recall|violation)\M', -2, 'headline: probe, lawsuit, penalty, recall'),
 ('downgrade_warning',       'title', '\m(downgrade|downgrades|downgraded)\M|\mprofit warning\M|\mgoing concern\M|\mcuts? (guidance|forecast|outlook|target)\M', -2, 'headline: downgrade, profit warning, guidance cut'),
 ('workforce_cuts',          'title', '\m(layoffs?|job cuts|resigns?|resignation|steps down)\M', -1, 'headline: layoffs, resignation'),
 ('price_fall',              'title', '\m(plunges?|plunged|tumbles?|tumbled|slumps?|slumped|crash\w*|sinks?|sank|falls?|fell|drops?|dropped|declines?|declined|slides?)\M', -1, 'headline describes a price fall (a market move, not a fundamental)'),
 ('miss_weak',               'title', '\m(misses|missed|weak|disappointing|disappoints|slowdown)\M', -1, 'headline: miss, weak, slowdown'),
 ('upgrade_beat',            'title', '\m(upgrade|upgrades|upgraded|beats|beat)\M|\mrecord (profit|revenue|high|earnings)\M|\mraises? (guidance|forecast|outlook)\M', 1, 'headline: upgrade, beat, record'),
 ('buyback_dividend',        'title', '\m(buyback|dividend|bonus issue)\M', 1, 'headline: buyback, dividend, bonus'),
 ('rally',                   'title', '\m(surges?|surged|rallies|rallied|soars?|soared|jumps?|jumped|climbs?)\M', 1, 'headline describes a price rise');
CREATE TABLE pit.document_flag (
    document_id bigint NOT NULL REFERENCES pit.document, flag text NOT NULL REFERENCES registry.flag_rule,
    severity int NOT NULL, PRIMARY KEY (document_id, flag));
INSERT INTO pit.document_flag
SELECT d.document_id, r.flag, r.severity FROM pit.document d
JOIN registry.flag_rule r ON (r.scope = 'sec_item' AND d.kind = 'filing' AND d.items ~ r.pattern)
                          OR (r.scope = 'title' AND d.kind = 'news' AND d.title ~* r.pattern);

CREATE TRIGGER no_change BEFORE UPDATE OR DELETE ON pit.observation FOR EACH ROW EXECUTE FUNCTION pit.refuse_change();
CREATE TRIGGER no_change BEFORE UPDATE OR DELETE ON pit.source_document FOR EACH ROW EXECUTE FUNCTION pit.refuse_change();
CREATE TRIGGER no_change BEFORE UPDATE OR DELETE ON pit.corporate_action FOR EACH ROW EXECUTE FUNCTION pit.refuse_change();
CREATE TRIGGER no_change BEFORE UPDATE OR DELETE ON pit.universe_member FOR EACH ROW EXECUTE FUNCTION pit.refuse_change();
CREATE TRIGGER no_change BEFORE UPDATE OR DELETE ON pit.document FOR EACH ROW EXECUTE FUNCTION pit.refuse_change();
CREATE TRIGGER no_change BEFORE UPDATE OR DELETE ON pit.document_flag FOR EACH ROW EXECUTE FUNCTION pit.refuse_change();

-- The one way to read observations: nothing knowable after t is returned (E-33).
CREATE FUNCTION pit.obs_as_of(t timestamptz) RETURNS SETOF pit.observation LANGUAGE sql STABLE AS
$$ SELECT * FROM pit.observation WHERE knowable_at <= t $$;

-- Registry (ADR-0012): the registered horizon set is proposed in doc 04 S-03; rules wait for the owner.
CREATE TABLE registry.horizon (horizon_months int PRIMARY KEY, status text NOT NULL, note text NOT NULL);
INSERT INTO registry.horizon VALUES (1, 'proposed', 'doc 04 S-03'), (3, 'proposed', 'doc 04 S-03'),
                                    (6, 'proposed', 'doc 04 S-03'), (12, 'proposed', 'doc 04 S-03');
CREATE TABLE registry.rule_version (
    kind text NOT NULL CHECK (kind IN ('universe', 'benchmark', 'cost_model', 'risk_policy')),
    market text NOT NULL, version int NOT NULL, body jsonb NOT NULL, effective_from date NOT NULL,
    status text NOT NULL DEFAULT 'proposed', author text NOT NULL, PRIMARY KEY (kind, market, version));

-- Admission tests (ADR-0006 §5), computed from what is loaded. A pass is only claimed where it is shown.
CREATE TABLE pit.admission_result (
    test text NOT NULL, dataset text NOT NULL,
    status text NOT NULL CHECK (status IN ('pass', 'partial', 'fail', 'not_demonstrated')),
    detail text NOT NULL, PRIMARY KEY (test, dataset));
INSERT INTO pit.admission_result
SELECT 'dead_name_coverage', 'nse_prices', CASE WHEN conf = 0 THEN 'fail' ELSE 'partial' END,
       conf || ' names are on the NSE delisted list (' || withprice || ' of them have saved prices); ' || unconf
       || ' more are in saved price files but not in today''s listing and not on that list (renamed, new ISIN or unconfirmed).'
FROM (SELECT count(*) FILTER (WHERE delisted_on IS NOT NULL) AS conf,
             count(*) FILTER (WHERE delisted_on IS NOT NULL AND first_seen IS NOT NULL) AS withprice,
             count(*) FILTER (WHERE delisted_on IS NULL AND first_seen IS NOT NULL) AS unconf
      FROM pit.instrument WHERE venue = 'NSE' AND NOT in_current_listing) x;
INSERT INTO pit.admission_result
SELECT 'final_returns', 'nse_prices',
       CASE WHEN c = 0 THEN 'fail' WHEN c >= d THEN 'pass' ELSE 'partial' END,
       c || ' of ' || d || ' delisted names with saved prices have a last saved bar and last-day return (not net of any payout).'
FROM (SELECT (SELECT count(*) FROM pit.final_return WHERE confirmed_delisted) AS c,
             (SELECT count(*) FROM pit.instrument WHERE venue = 'NSE' AND delisted_on IS NOT NULL AND first_seen IS NOT NULL) AS d) x;
INSERT INTO pit.admission_result
SELECT 'timestamp', 'sec_facts', CASE WHEN a = t AND t > 0 THEN 'pass' WHEN a > 0 THEN 'partial' ELSE 'fail' END,
       a || ' of ' || t || ' SEC observations carry the SEC acceptance time; the rest use filed date plus one day.'
FROM (SELECT count(*) FILTER (WHERE knowable_basis = 'sec_accepted_at') AS a, count(*) AS t
      FROM pit.observation WHERE knowable_basis IN ('sec_accepted_at', 'filed_date_plus_one')) x;
INSERT INTO pit.admission_result
VALUES ('timestamp', 'nse_prices', 'fail',
        'The price files carry no publication time. knowable_at is assumed to be the next IST midnight.');
INSERT INTO pit.admission_result
SELECT 'restatement', 'sec_facts', CASE WHEN n > 0 THEN 'pass' ELSE 'not_demonstrated' END,
       n || ' observations replace an earlier value of the same fact as a new record.'
FROM (SELECT count(*) AS n FROM pit.observation WHERE supersedes_id IS NOT NULL) x;
INSERT INTO pit.admission_result
SELECT 'corporate_actions', 'all', CASE WHEN s + d = 0 THEN 'fail' ELSE 'partial' END,
       s || ' splits and ' || d || ' dividends for ' || sy || ' symbols (Yahoo, unofficial, collected symbols only). '
       || 'Not reconciled with a second source; names outside the collected set have none.'
FROM (SELECT count(*) FILTER (WHERE kind = 'split') AS s, count(*) FILTER (WHERE kind = 'dividend') AS d,
             count(DISTINCT instrument_id) AS sy FROM pit.corporate_action WHERE kind IN ('split', 'dividend')) x;
INSERT INTO pit.admission_result
SELECT 'identifier', 'nse_prices', 'not_demonstrated',
       reuse || ' NSE tickers map to more than one instrument and ' || renamed || ' instruments carry more than one ticker. Not proof of ticker reuse: an ISIN also changes on a split or merger, so one company can appear as two instruments (H-4).'
FROM (SELECT (SELECT count(*) FROM (SELECT ticker FROM pit.instrument_ticker t JOIN pit.instrument i USING (instrument_id)
                                    WHERE i.venue = 'NSE' GROUP BY ticker HAVING count(*) > 1) r) AS reuse,
             (SELECT count(*) FROM (SELECT instrument_id FROM pit.instrument_ticker GROUP BY instrument_id
                                    HAVING count(*) > 1) q) AS renamed) x;
INSERT INTO pit.admission_result
SELECT 'membership', 'indices', CASE WHEN n = 0 THEN 'fail' ELSE 'partial' END,
       n || ' current index constituent rows across ' || k || ' indices, valid from the fetch date. Earlier membership is unknown.'
FROM (SELECT count(*) AS n, count(DISTINCT index_name) AS k FROM pit.index_membership) x;
INSERT INTO pit.admission_result
SELECT 'cross_source', 'nse_vs_yahoo',
       CASE WHEN n = 0 THEN 'not_demonstrated' WHEN ok::numeric / n >= 0.99 AND n >= 1000 THEN 'pass'
            WHEN ok::numeric / n >= 0.99 THEN 'partial' ELSE 'fail' END,
       n || ' matching closes compared (NSE close split-adjusted by code, Yahoo close as Yahoo adjusts it); ' || ok
       || ' agree within 0.5%. Raw NSE closes agree on ' || raw_ok || '; split adjustment closes that gap. '
       || (n - ok) || ' days still disagree. One traced case is a Yahoo close not adjusted for a recent bonus it lists (TRENT 3:2, 2026), rights and demerger adjustments are suspected and not traced, and no source of bonus, rights or demerger actions is reachable (NSE and BSE refuse automated clients).'
FROM (SELECT count(*) AS n,
             count(*) FILTER (WHERE abs(a.value_num * coalesce(f.fac, 1) - b.value_num) / (a.value_num * coalesce(f.fac, 1)) <= 0.005) AS ok,
             count(*) FILTER (WHERE abs(a.value_num - b.value_num) / a.value_num <= 0.005) AS raw_ok
      FROM pit.observation a JOIN pit.observation b ON b.instrument_id = a.instrument_id AND b.event_at = a.event_at
      LEFT JOIN LATERAL (SELECT exp(sum(ln(ca.ratio_den / ca.ratio_num))) AS fac FROM pit.corporate_action ca
                         WHERE ca.instrument_id = a.instrument_id AND ca.kind = 'split' AND ca.ratio_num > 0 AND ca.ratio_den > 0
                           AND ca.ex_date > a.event_at::date) f ON true
      WHERE a.field = 'close' AND b.field = 'yahoo_close') x;
INSERT INTO pit.admission_result
SELECT 'history_depth', 'nse_prices', CASE WHEN n >= 250 THEN 'pass' ELSE 'fail' END,
       n || ' saved trading days between ' || coalesce(lo::text, 'n/a') || ' and ' || coalesce(hi::text, 'n/a') || '.'
FROM (SELECT count(DISTINCT as_of) AS n, min(as_of) AS lo, max(as_of) AS hi
      FROM pit.universe_member WHERE universe = 'nse_traded_eq') x;
INSERT INTO pit.admission_result
SELECT 'licence', 'all_sources', CASE WHEN n = 0 THEN 'pass' ELSE 'fail' END,
       n || ' of ' || t || ' source families have no recorded permission to train on them (RB-6). Owner override for this training project is noted in README; the record stays honest.'
FROM (SELECT count(*) FILTER (WHERE training_allowed <> 'yes') AS n, count(*) AS t FROM explore.source_licence) x;
INSERT INTO pit.admission_result
SELECT 'news_history', 'news_feeds', CASE WHEN n = 0 THEN 'fail' ELSE 'partial' END,
       n || ' headlines from ' || coalesce(lo::date::text, 'n/a') || '. A feed shows only recent items, so there is no history before the first sweep; the record grows from now.'
FROM (SELECT count(*) AS n, min(published_at) AS lo FROM pit.document WHERE kind = 'news') x;
INSERT INTO pit.admission_result
SELECT 'filing_text', 'sec_edgar', CASE WHEN n = 0 THEN 'fail' ELSE 'partial' END,
       n || ' filings with form, 8-K items and acceptance time. Filing bodies are not collected: SEC archive requests need a declared contact in the User-Agent.'
FROM (SELECT count(*) AS n FROM pit.document WHERE kind = 'filing') x;
INSERT INTO pit.admission_result
VALUES ('india_filings', 'nse_bse', 'fail',
        'NSE and BSE announcement feeds refuse automated clients and are not collected. Indian filings and results are missing.');
