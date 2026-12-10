"""Collectors for the public files the loader reads. Standard library only; polite (one request at a time).

    python collect.py nse-bhav --from 2018-01-01 [--to 2026-12-09]   daily NSE price files (udiff, else legacy)
    python collect.py nse-lists                                      NSE delisted list and Nifty index lists
    python collect.py yahoo [--nifty500] [--us]                      Yahoo chart history with splits and dividends
    python collect.py sec [--us]                                     SEC company facts and submissions
    python collect.py daily                                          what a daily job needs: last 7 days + lists
    python collect.py refresh                                        weekly: re-fetch Yahoo and SEC for tracked symbols

Files go to $DATA_DIR (default /data) and every request is logged in manifest.tsv, 404s included, so a
rerun skips what is done. Runs resume. Training project: terms of the sources were NOT read (see licence_status).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

DATA = Path(os.environ.get("DATA_DIR", "/data"))
UA = "Mozilla/5.0 (X11; Linux x86_64) local-data-mcp-training"
DELAY = float(os.environ.get("DELAY", "0.3"))
MON = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
US = ("AAPL MSFT NVDA AMZN GOOGL META TSLA JPM V UNH XOM JNJ WMT MA PG HD CVX ABBV KO PEP COST MRK AVGO ORCL BAC "
      "CRM ADBE NFLX AMD INTC CSCO TMO ABT DIS WFC MCD NKE QCOM TXN PM IBM GE CAT BA GS MMM F GM T VZ PFE LLY AMGN "
      "HON UPS LOW SBUX").split()
INDEX_LISTS = ["nifty50", "nifty100", "nifty200", "nifty500", "niftynext50", "niftymidcap100", "niftysmallcap100"]
_manifest = DATA / "manifest.tsv"


def _seen() -> set[str]:
    out: set[str] = set()
    if _manifest.exists():
        for line in _manifest.read_text(encoding="utf-8").splitlines():
            c = line.split("\t")
            if len(c) >= 8 and c[3] == "404":
                out.add(f"{c[1]}/{c[2]}")
    return out


NOT_FOUND = _seen()


def _log(rel: str, http: int, size: int, sha: str, mime: str, url: str) -> None:
    d, f = rel.split("/", 1)
    with _manifest.open("a", encoding="utf-8") as m:
        m.write(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}\t{d}\t{f}\t{http}\t{size}\t{sha}\t{mime}\t{url}\n")


def fetch(url: str, rel: str, force: bool = False) -> int:
    """GET url into DATA/rel. Returns the HTTP status (0 = already have it, -1 = network error)."""
    dest = DATA / rel
    if not force and (dest.exists() or rel in NOT_FOUND):
        return 0
    for attempt in range(3):
        try:
            time.sleep(DELAY)
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=60) as r:
                body = r.read()
                mime = r.headers.get_content_type()
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + ".part")
            tmp.write_bytes(body)
            tmp.replace(dest)
            _log(rel, 200, len(body), hashlib.sha256(body).hexdigest()[:16], mime, url)
            return 200
        except urllib.error.HTTPError as e:
            if e.code == 404:
                _log(rel, 404, 0, "-", "text/html", url)
                NOT_FOUND.add(rel)
                return 404
            if e.code in (429, 403) or e.code >= 500:
                time.sleep(5 * (attempt + 1))
                continue
            return e.code
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(3 * (attempt + 1))
    print(f"  gave up: {url}", flush=True)
    return -1


def weekdays(a: date, b: date):
    d = a
    while d <= b:
        if d.weekday() < 5:
            yield d
        d += timedelta(days=1)


def nse_bhav(a: date, b: date) -> None:
    n_ok = n_missing = n_have = 0
    for d in weekdays(a, b):
        ymd = d.strftime("%Y%m%d")
        names = [f"nse/udiff_{ymd}.csv.zip", f"nse/BhavCopy_NSE_CM_{ymd}.csv.zip",
                 f"nse/legacy_cm{d:%d}{MON[d.month-1]}{d.year}bhav.csv.zip"]
        if any((DATA / n).exists() for n in names):
            n_have += 1
            continue
        u1 = (f"https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip", names[0])
        u2 = (f"https://nsearchives.nseindia.com/content/historical/EQUITIES/{d.year}/{MON[d.month-1]}/"
              f"cm{d:%d}{MON[d.month-1]}{d.year}bhav.csv.zip", names[2])
        order = [u1, u2] if d >= date(2024, 7, 8) else [u2, u1]
        got = False
        for url, rel in order:
            st = fetch(url, rel)
            if st == 200:
                got = True
                break
            if st == 0:
                got = True
                break
        n_ok += got
        n_missing += not got
        if (n_ok + n_missing) % 100 == 0:
            print(f"  {d}: fetched {n_ok}, no file {n_missing}, had {n_have}", flush=True)
    print(f"nse-bhav done: fetched {n_ok}, no file (holiday or not published) {n_missing}, already had {n_have}", flush=True)


def nse_lists() -> None:
    print("delisted.csv", fetch("https://archives.nseindia.com/content/equities/delisted.csv", "nse/delisted.csv", force=True))
    for k in INDEX_LISTS:
        print(k, fetch(f"https://niftyindices.com/IndexConstituent/ind_{k}list.csv", f"nse/ind_{k}list.csv", force=True))


def yahoo(symbols: list[str], refresh: bool = False) -> None:
    for i, s in enumerate(symbols, 1):
        rel = f"yahoo/chart_{s.replace('.', '_').replace('-', '_')}.json"
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{s}?range=max&interval=1d&events=div%2Csplits"
        # force: replaces the one-month probe files with full history
        existing = DATA / rel
        if not refresh and existing.exists() and existing.stat().st_size > 20000:
            continue
        fetch(url, rel, force=True)
        if i % 50 == 0:
            print(f"  yahoo {i}/{len(symbols)}", flush=True)
    print("yahoo done", flush=True)


def nifty500_symbols() -> list[str]:
    p = DATA / "nse/ind_nifty500list.csv"
    if not p.exists():
        nse_lists()
    with p.open(encoding="utf-8-sig") as f:
        return [r["Symbol"].strip() + ".NS" for r in csv.DictReader(f)]


def sec(tickers: list[str], refresh: bool = False) -> None:
    data = json.loads((DATA / "sec/company_tickers_exchange.json").read_text(encoding="utf-8"))
    by = {row[2].upper(): row[0] for row in data["data"]}
    for t in tickers:
        cik = by.get(t.upper())
        if cik is None:
            print(f"  no CIK for {t}")
            continue
        fetch(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json", f"sec/companyfacts_{t}.json", force=refresh)
        fetch(f"https://data.sec.gov/submissions/CIK{cik:010d}.json", f"sec/submissions_CIK{cik:010d}.json", force=refresh)
    print("sec done", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["nse-bhav", "nse-lists", "yahoo", "sec", "daily", "refresh"])
    ap.add_argument("--from", dest="a", default="2018-01-01")
    ap.add_argument("--to", dest="b", default=date.today().isoformat())
    ap.add_argument("--nifty500", action="store_true")
    ap.add_argument("--us", action="store_true")
    ap.add_argument("--symbols", default="")
    x = ap.parse_args()
    if x.cmd == "nse-bhav":
        nse_bhav(date.fromisoformat(x.a), date.fromisoformat(x.b))
    elif x.cmd == "nse-lists":
        nse_lists()
    elif x.cmd == "yahoo":
        syms = [s for s in x.symbols.split(",") if s]
        if x.nifty500:
            syms += nifty500_symbols()
        if x.us:
            syms += US
        yahoo(syms)
    elif x.cmd == "sec":
        sec(US if x.us else [s for s in x.symbols.split(",") if s])
    elif x.cmd == "refresh":
        nse_lists()
        nse_bhav(date.today() - timedelta(days=14), date.today())
        have = sorted(p.name for p in (DATA / "yahoo").glob("chart_*.json"))
        syms = [n[len("chart_"):-len(".json")] for n in have]
        # chart_RELIANCE_NS.json -> RELIANCE.NS ; US tickers have no suffix
        yahoo([s[:-3] + ".NS" if s.endswith("_NS") else s.replace("_", "-") for s in syms], refresh=True)
        sec(US, refresh=True)
    elif x.cmd == "daily":
        nse_bhav(date.today() - timedelta(days=7), date.today())
        nse_lists()


if __name__ == "__main__":
    sys.exit(main())
