"""Load the saved public files in /data into the scratch schema. Idempotent: it rebuilds every table.

Runs as the database owner. Values are copied as the files give them; nothing is computed.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import zipfile
from collections.abc import Iterable, Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql

DATA = Path(os.environ.get("DATA_DIR", "/data"))
TABLES = [
    "nse_bhav", "nse_listing", "nse_delivery", "nse_index", "us_listing", "sec_ticker",
    "sec_filing", "sec_fact", "sec_frame", "yahoo_bar", "amfi_nav", "mf_scheme", "mf_nav_hist", "nse_fo",
    "nse_etf", "yahoo_event", "nse_delisted", "index_constituent", "news_item", "source_file",
]


def num(value: str | None) -> str | None:
    v = (value or "").strip().replace(",", "")
    return None if v in ("", "-", "NA", "nan", "null") else v


def day(value: str | None, fmt: str) -> date | None:
    v = (value or "").strip()
    if not v or v == "-":
        return None
    try:
        return datetime.strptime(v, fmt).date()
    except ValueError:
        if "%Y" in fmt:   # some older NSE files write a two-digit year, e.g. 13-Jul-20
            return datetime.strptime(v, fmt.replace("%Y", "%y")).date()
        raise


def stripped(rows: Iterable[dict[str, str]]) -> Iterator[dict[str, str]]:
    for r in rows:
        yield {(k or "").strip(): (v or "").strip() for k, v in r.items()}


def read_csv(path: Path, text: str | None = None) -> list[dict[str, str]]:
    raw = text if text is not None else path.read_bytes().decode("utf-8-sig", errors="replace")
    return list(stripped(csv.DictReader(io.StringIO(raw))))


def sha16(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def manifest() -> dict[str, dict[str, str]]:
    rows: dict[str, dict[str, str]] = {}
    p = DATA / "manifest.tsv"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            c = line.split("\t")
            if len(c) >= 8:
                rows[f"{c[1]}/{c[2]}"] = {"at": c[0], "http": c[3], "url": c[7]}
    return rows


# --- parsers: each returns (table, columns, rows) ------------------------------------------

def p_bhav(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    with zipfile.ZipFile(path) as z:
        text = z.read(z.namelist()[0]).decode("utf-8-sig")
    rows = read_csv(path, text)
    out: list[tuple[Any, ...]] = []
    for r in rows:
        if "TckrSymb" in r:
            fmt = "udiff"
            out.append((day(r["TradDt"], "%Y-%m-%d"), r["TckrSymb"], r["SctySrs"], r.get("ISIN") or None,
                        num(r["OpnPric"]), num(r["HghPric"]), num(r["LwPric"]), num(r["ClsPric"]),
                        num(r["LastPric"]), num(r["PrvsClsgPric"]), num(r["TtlTradgVol"]),
                        num(r["TtlTrfVal"]), num(r["TtlNbOfTxsExctd"]), fmt, rel))
        else:
            fmt = "legacy"
            out.append((day(r["TIMESTAMP"], "%d-%b-%Y"), r["SYMBOL"], r["SERIES"], r.get("ISIN") or None,
                        num(r["OPEN"]), num(r["HIGH"]), num(r["LOW"]), num(r["CLOSE"]), num(r["LAST"]),
                        num(r["PREVCLOSE"]), num(r["TOTTRDQTY"]), num(r["TOTTRDVAL"]),
                        num(r.get("TOTALTRADES")), fmt, rel))
    cols = ["trade_date", "symbol", "series", "isin", "open", "high", "low", "close", "last",
            "prev_close", "volume", "turnover", "trades", "format", "file"]
    return "nse_bhav", cols, out


def p_listing(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    out = [(r["SYMBOL"], r["NAME OF COMPANY"], r["SERIES"], day(r["DATE OF LISTING"], "%d-%b-%Y"),
            r["ISIN NUMBER"], num(r["FACE VALUE"]), num(r["PAID UP VALUE"]), num(r["MARKET LOT"]), rel)
           for r in read_csv(path)]
    return "nse_listing", ["symbol", "name", "series", "listed_on", "isin", "face_value",
                           "paid_up_value", "market_lot", "file"], out


def p_delivery(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    out = [(day(r["DATE1"], "%d-%b-%Y"), r["SYMBOL"], r["SERIES"], num(r["PREV_CLOSE"]), num(r["OPEN_PRICE"]),
            num(r["HIGH_PRICE"]), num(r["LOW_PRICE"]), num(r["LAST_PRICE"]), num(r["CLOSE_PRICE"]),
            num(r["AVG_PRICE"]), num(r["TTL_TRD_QNTY"]), num(r["TURNOVER_LACS"]), num(r["NO_OF_TRADES"]),
            num(r["DELIV_QTY"]), num(r["DELIV_PER"]), rel) for r in read_csv(path)]
    return "nse_delivery", ["trade_date", "symbol", "series", "prev_close", "open", "high", "low", "last",
                            "close", "avg_price", "traded_qty", "turnover_lacs", "trades",
                            "deliverable_qty", "deliverable_pct", "file"], out


def p_index(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    out = [(r["Index Name"], day(r["Index Date"], "%d-%m-%Y"), num(r["Open Index Value"]),
            num(r["High Index Value"]), num(r["Low Index Value"]), num(r["Closing Index Value"]),
            num(r["Points Change"]), num(r["Change(%)"]), num(r["Volume"]), num(r["Turnover (Rs. Cr.)"]),
            num(r["P/E"]), num(r["P/B"]), num(r["Div Yield"]), rel) for r in read_csv(path)]
    return "nse_index", ["index_name", "index_date", "open", "high", "low", "close", "points_change",
                         "change_pct", "volume", "turnover_cr", "pe", "pb", "div_yield", "file"], out


def p_us(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    lines = [ln for ln in path.read_text(encoding="utf-8-sig").splitlines()
             if ln and not ln.startswith("File Creation Time")]
    out: list[tuple[Any, ...]] = []
    for r in stripped(csv.DictReader(io.StringIO("\n".join(lines)), delimiter="|")):
        if "ACT Symbol" in r:
            out.append((r["ACT Symbol"], r["Security Name"], r["Exchange"], None, r["ETF"] == "Y",
                        r["Test Issue"] == "Y", rel))
        else:
            out.append((r["Symbol"], r["Security Name"], "Q", r["Market Category"], r["ETF"] == "Y",
                        r["Test Issue"] == "Y", rel))
    return "us_listing", ["symbol", "name", "exchange_code", "market_category", "etf", "test_issue",
                          "file"], out


def p_tickers(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    d = json.loads(path.read_text(encoding="utf-8"))
    idx = {f: i for i, f in enumerate(d["fields"])}
    out = [(row[idx["cik"]], row[idx["ticker"]], row[idx["name"]], row[idx["exchange"]], rel)
           for row in d["data"]]
    return "sec_ticker", ["cik", "ticker", "name", "exchange", "file"], out


def utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def p_submissions(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    d = json.loads(path.read_text(encoding="utf-8"))
    r = d["filings"]["recent"]
    cik = int(d["cik"])
    out = []
    for i, acc in enumerate(r["accessionNumber"]):
        out.append((acc, cik, day(r["filingDate"][i], "%Y-%m-%d"), utc(r["acceptanceDateTime"][i]),
                    day(r["reportDate"][i], "%Y-%m-%d"), r["form"][i], r["items"][i] or None,
                    r["primaryDocument"][i], bool(r["isXBRL"][i]), rel))
    return "sec_filing", ["accession", "cik", "filing_date", "accepted_at", "report_date", "form", "items",
                          "primary_doc", "is_xbrl", "file"], out


def p_facts(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    d = json.loads(path.read_text(encoding="utf-8"))
    cik = int(d["cik"])
    out = []
    for tax, concepts in d["facts"].items():
        for concept, body in concepts.items():
            for unit, rows in body["units"].items():
                for x in rows:
                    out.append((cik, tax, concept, unit, day(x.get("end"), "%Y-%m-%d"), x.get("val"),
                                x.get("accn"), x.get("form"), x.get("fy"), x.get("fp"),
                                day(x.get("filed"), "%Y-%m-%d"), rel))
    return "sec_fact", ["cik", "taxonomy", "concept", "unit", "period_end", "val", "accn", "form", "fy",
                        "fp", "filed", "file"], out


def p_frame(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    d = json.loads(path.read_text(encoding="utf-8"))
    out = [(d["tag"], d["ccp"], d["uom"], x["cik"], x.get("entityName"), x.get("loc"),
            day(x.get("end"), "%Y-%m-%d"), x.get("val"), x.get("accn"), rel) for x in d["data"]]
    return "sec_frame", ["concept", "period", "unit", "cik", "entity", "loc", "period_end", "val", "accn",
                         "file"], out


def p_yahoo(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    res = json.loads(path.read_text(encoding="utf-8"))["chart"]["result"][0]
    meta, q = res["meta"], res["indicators"]["quote"][0]
    off = timedelta(seconds=int(meta.get("gmtoffset", 0)))
    out = []
    for i, ts in enumerate(res["timestamp"]):
        d = (datetime.fromtimestamp(ts, tz=timezone.utc) + off).date()
        out.append((meta["symbol"], d, meta.get("currency"), q["open"][i], q["high"][i], q["low"][i],
                    q["close"][i], q["volume"][i], rel))
    return "yahoo_bar", ["symbol", "bar_date", "currency", "open", "high", "low", "close", "volume",
                         "file"], out




def p_yahoo_events(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    """Splits and dividends from a Yahoo chart file (events=div,splits). Empty for files without events."""
    res = json.loads(path.read_text(encoding="utf-8"))["chart"]["result"][0]
    sym = res["meta"]["symbol"]
    off = timedelta(seconds=int(res["meta"].get("gmtoffset", 0)))
    ev = res.get("events") or {}
    out: list[tuple[Any, ...]] = []
    for e in (ev.get("splits") or {}).values():
        out.append((sym, (datetime.fromtimestamp(e["date"], tz=timezone.utc) + off).date(), "split", None,
                    e["numerator"], e["denominator"], rel))
    for e in (ev.get("dividends") or {}).values():
        out.append((sym, (datetime.fromtimestamp(e["date"], tz=timezone.utc) + off).date(), "dividend",
                    e["amount"], None, None, rel))
    return "yahoo_event", ["symbol", "event_date", "kind", "amount", "ratio_num", "ratio_den", "file"], out


def p_delisted(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    out = [(r["Symbol"], r["Company"], day(r["Delisted Date"], "%d-%b-%y"), r["Type of Delisting"], rel)
           for r in read_csv(path) if r.get("Symbol")]
    return "nse_delisted", ["symbol", "company", "delisted_on", "kind", "file"], out


def p_constituents(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    name = re.sub(r"^ind_|list\.csv$", "", Path(rel).name)
    out = [(name, r["Symbol"], r.get("ISIN Code") or None, r["Company Name"], r.get("Industry"), rel)
           for r in read_csv(path) if r.get("Symbol")]
    return "index_constituent", ["index_name", "symbol", "isin", "company", "industry", "file"], out




def p_news(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    """Google News RSS snapshot named news/gn_<KEY>_<YYYYmmddTHHMMSSZ>.xml. Title keeps the publisher suffix removed."""
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    m = re.match(r"gn_(.+)_(\d{8}T\d{6}Z)\.xml$", path.name)
    key = m.group(1).replace("_NS", ".NS") if m else path.stem
    seen = datetime.strptime(m.group(2), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc) if m else None
    out: list[tuple[Any, ...]] = []
    try:
        root = ET.fromstring(path.read_bytes())
    except ET.ParseError:
        return "news_item", ["query_key", "title", "link", "published_at", "publisher", "seen_at", "source", "file"], out
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        pub = it.findtext("source")
        if pub and title.endswith(" - " + pub):
            title = title[: -len(pub) - 3]
        try:
            when = parsedate_to_datetime(it.findtext("pubDate") or "")
        except (TypeError, ValueError):
            when = None
        link = (it.findtext("link") or "").strip()
        if title and link:
            out.append((key, title, link, when, pub, seen, "google_news_rss", rel))
    return "news_item", ["query_key", "title", "link", "published_at", "publisher", "seen_at", "source", "file"], out




def p_news_yahoo(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    """Yahoo Finance search-news snapshot named news/yn_<KEY>_<YYYYmmddTHHMMSSZ>.json (unofficial, free)."""
    m = re.match(r"yn_(.+)_(\d{8}T\d{6}Z)\.json$", path.name)
    key = m.group(1).replace("_NS", ".NS") if m else path.stem
    seen = datetime.strptime(m.group(2), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc) if m else None
    out: list[tuple[Any, ...]] = []
    try:
        items = json.loads(path.read_text(encoding="utf-8")).get("news") or []
    except (ValueError, OSError):
        items = []
    for it in items:
        if it.get("title") and it.get("link") and it.get("providerPublishTime"):
            out.append((key, it["title"], it["link"], datetime.fromtimestamp(it["providerPublishTime"], tz=timezone.utc),
                        it.get("publisher"), seen, "yahoo_news", rel))
    return "news_item", ["query_key", "title", "link", "published_at", "publisher", "seen_at", "source", "file"], out


def p_amfi(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    """AMFI NAVAll.txt: category and fund-house header lines, then ';'-separated scheme lines."""
    amc = category = None
    out: list[tuple[Any, ...]] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("Scheme Code"):
            continue
        parts = [x.strip() for x in line.split(";")]
        if len(parts) == 8 and parts[0].isdigit():
            out.append((int(parts[0]), None if parts[1] in ("", "-") else parts[1],
                        None if parts[2] in ("", "-") else parts[2], parts[3], parts[4], parts[5],
                        num(parts[6]), day(parts[7], "%d-%b-%Y"), amc, category, rel))
        elif re.match(r"^(Open Ended|Close Ended|Interval Fund)", line):
            category = line
        else:
            amc = line
    return "amfi_nav", ["scheme_code", "isin_payout_growth", "isin_reinvest", "name", "plan", "option", "nav",
                        "nav_date", "amc", "category", "file"], out


def p_mf_scheme(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    m = json.loads(path.read_text(encoding="utf-8"))["meta"]
    return "mf_scheme", ["scheme_code", "fund_house", "scheme_type", "scheme_category", "name", "file"], [
        (m["scheme_code"], m["fund_house"], m["scheme_type"], m["scheme_category"], m["scheme_name"], rel)]


def p_mf_hist(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    d = json.loads(path.read_text(encoding="utf-8"))
    code = d["meta"]["scheme_code"]
    return "mf_nav_hist", ["scheme_code", "nav_date", "nav", "file"], [
        (code, day(x["date"], "%d-%m-%Y"), num(x["nav"]), rel) for x in d["data"]]


def p_fo(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    """NSE F&O UDiFF bhavcopy: futures and options on indices and stocks, one row per contract."""
    with zipfile.ZipFile(path) as z:
        rows = read_csv(path, z.read(z.namelist()[0]).decode("utf-8-sig"))
    out = [(day(r["TradDt"], "%Y-%m-%d"), r["FinInstrmTp"], r["TckrSymb"], day(r["XpryDt"], "%Y-%m-%d"),
            num(r["StrkPric"]), r["OptnTp"] or None, num(r["OpnPric"]), num(r["HghPric"]), num(r["LwPric"]),
            num(r["ClsPric"]), num(r["SttlmPric"]), num(r["UndrlygPric"]), num(r["OpnIntrst"]),
            num(r["ChngInOpnIntrst"]), num(r["TtlTradgVol"]), num(r["TtlTrfVal"]), num(r["NewBrdLotQty"]),
            rel) for r in rows]
    return "nse_fo", ["trade_date", "instrument", "symbol", "expiry", "strike", "opt_type", "open", "high",
                      "low", "close", "settle", "underlying", "open_interest", "change_in_oi", "volume",
                      "turnover", "lot", "file"], out


def p_etf(path: Path, rel: str) -> tuple[str, list[str], list[tuple[Any, ...]]]:
    out = [(r["Symbol"], r["Underlying Asset"], r["SecurityName"], day(r["DateofListing"], "%d-%b-%y"),
            num(r["MarketLot"]), r["ISINNumber"], num(r["FaceValue"]), r["ETF Underlying"], rel)
           for r in read_csv(path)]
    return "nse_etf", ["symbol", "underlying", "name", "listed_on", "market_lot", "isin", "face_value",
                       "etf_underlying", "file"], out


PLAN = [
    ("nse/*CM*.zip", p_bhav), ("nse/udiff_*.zip", p_bhav), ("nse/legacy_*.zip", p_bhav), ("nse/EQUITY_L.csv", p_listing), ("nse/sec_bhavdata_full_*.csv", p_delivery),
    ("nse/ind_close_all_*.csv", p_index), ("nasdaqtrader/*.txt", p_us),
    ("sec/company_tickers_exchange.json", p_tickers), ("sec/submissions_CIK*.json", p_submissions),
    ("sec/companyfacts_*.json", p_facts), ("sec/frames_*.json", p_frame), ("yahoo/chart_*.json", p_yahoo),
    ("amfi/NAVAll.txt", p_amfi), ("mfapi/mf_*.json", p_mf_scheme), ("mfapi/mf_*.json", p_mf_hist),
    ("nse/BhavCopy_NSE_FO_*.csv.zip", p_fo), ("nse/eq_etfseclist.csv", p_etf),
    ("news/gn_*.xml", p_news), ("news/yn_*.json", p_news_yahoo),     ("yahoo/chart_*.json", p_yahoo_events), ("nse/delisted.csv", p_delisted), ("nse/ind_nifty*list.csv", p_constituents),
]


def main() -> None:
    seen_all: dict[str, set[Any]] = {}
    env = os.environ
    conn = psycopg.connect(host=env.get("PGHOST", "mm-postgres"), dbname=env.get("PGDATABASE", "mm_local"),
                           user=env.get("PGUSER", "postgres"), password=env["MM_PG_ADMIN_PASSWORD"],
                           autocommit=False)
    man = manifest()
    with conn, conn.cursor() as cur:
        cur.execute((Path(__file__).parent / "schema.sql").read_text(encoding="utf-8"))
        cur.execute(sql.SQL("TRUNCATE {} CASCADE").format(
            sql.SQL(", ").join(sql.Identifier("explore", t) for t in TABLES)))
        for pattern, parser in PLAN:
            for path in sorted(DATA.glob(pattern)):
                rel = path.relative_to(DATA).as_posix()
                m = man.get(rel, {})
                cur.execute(
                    "INSERT INTO explore.source_file (file, sha256_16, bytes, fetched_at, http, url) "
                    "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (file) DO NOTHING",
                    (rel, sha16(path), path.stat().st_size, utc(m["at"]) if m else None,
                     int(m["http"]) if m else None, m.get("url")))
                table, cols, rows = parser(path, rel)
                stmt = sql.SQL("COPY {} ({}) FROM STDIN").format(
                    sql.Identifier("explore", table), sql.SQL(", ").join(map(sql.Identifier, cols)))
                seen: set[Any] = seen_all.setdefault(table, set())
                with cur.copy(stmt) as cp:
                    for row in rows:
                        key = hash(row[:3]) if table in ("nse_bhav", "nse_delivery", "yahoo_bar") else (row[0] if table == "sec_filing" else None)
                        if key is not None:
                            if key in seen:
                                continue
                            seen.add(key)
                        cp.write_row(row)
                print(f"loaded {rel}: {len(rows)} rows -> {table}")
        cur.execute((Path(__file__).parent / "pit.sql").read_text(encoding="utf-8"))
        pw = env["MM_PG_READER_PASSWORD"]
        cur.execute("DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'mm_reader') "
                    "THEN CREATE ROLE mm_reader LOGIN; END IF; END $$")
        cur.execute(sql.SQL("ALTER ROLE mm_reader PASSWORD {}").format(sql.Literal(pw)))
        cur.execute("ALTER ROLE mm_reader SET default_transaction_read_only = on")
        cur.execute("GRANT USAGE ON SCHEMA explore TO mm_reader")
        cur.execute("GRANT SELECT ON ALL TABLES IN SCHEMA explore TO mm_reader")
        cur.execute("GRANT USAGE ON SCHEMA pit, registry TO mm_reader")
        cur.execute("GRANT SELECT ON ALL TABLES IN SCHEMA pit, registry TO mm_reader")
        cur.execute("GRANT USAGE ON SCHEMA ops TO mm_reader")
        cur.execute("GRANT SELECT ON ALL TABLES IN SCHEMA ops TO mm_reader")
        # A builder role for work on top of the core: it can read everything and write only in schema `build`.
        cur.execute("DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'mm_builder') "
                    "THEN CREATE ROLE mm_builder LOGIN; END IF; END $$")
        if env.get("MM_PG_BUILDER_PASSWORD"):
            cur.execute(sql.SQL("ALTER ROLE mm_builder PASSWORD {}").format(sql.Literal(env["MM_PG_BUILDER_PASSWORD"])))
        cur.execute("CREATE SCHEMA IF NOT EXISTS build AUTHORIZATION mm_builder")
        cur.execute("GRANT USAGE ON SCHEMA explore, pit, registry, ops TO mm_builder")
        cur.execute("GRANT SELECT ON ALL TABLES IN SCHEMA explore, pit, registry, ops TO mm_builder")
        cur.execute("GRANT USAGE ON SCHEMA build TO mm_reader")
        cur.execute("ALTER DEFAULT PRIVILEGES FOR ROLE mm_builder IN SCHEMA build GRANT SELECT ON TABLES TO mm_reader")
        cur.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        for t in TABLES:
            cur.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier("explore", t)))
            print(f"  {t}: {cur.fetchone()[0]}")


if __name__ == "__main__":
    main()
