"""Evaluation of the risk and graph tools on a fixed basket of US and Indian stocks.

Part A checks what must hold for every name (coverage, determinism, the as-of rule, sane ranges).
Part B shows what the score said before known drawdowns, and what followed. Part B is descriptive: a handful
of cases cannot show that the score predicts anything, and the output says so. Run: bash run.sh eval
"""
from __future__ import annotations

import sys
from datetime import date, timedelta

sys.path.insert(0, "/app")
import server  # noqa: E402

US = ["AAPL", "MSFT", "JPM", "XOM", "TSLA", "BA"]
IN = ["RELIANCE", "TCS", "HDFCBANK", "ADANIENT", "INFY", "TATASTEEL"]
AS_OF = "2026-12-09"
fails: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        fails.append(name)


print("== A. every name in the basket ==")
for sym in US + IN:
    a = server.risk_snapshot(sym, AS_OF)
    if "error" in a:
        check(f"{sym} scores", False, a["error"])
        continue
    b = server.risk_snapshot(sym, AS_OF)
    m, s = a["metrics"], a["score"]
    check(f"{sym} scores and is deterministic", a == b, f"score {s['score']} {s['band']} bars {m['bars']}")
    check(f"{sym} numbers are in range", 0 <= s["score"] <= 100 and 0 <= m["vol60"] < 5 and 0 <= m["drawdown_now"] <= 1
          and m["var95_1d"] >= 0 and m["cvar95_1d"] >= m["var95_1d"] - 1e-9)
    early = server.risk_snapshot(sym, "2024-06-03")
    check(f"{sym} as-of rule: an earlier date reads no later bar", "error" in early or early["metrics"]["last_date"] <= "2024-06-03",
          early.get("metrics", {}).get("last_date", early.get("error", "")))

print("\n== A2. news, filings and flags ==")
for sym in ("AAPL", "RELIANCE"):
    n = server.news_search(symbol=sym if sym == "AAPL" else sym + ".NS", limit=5)
    check(f"{sym} has saved headlines", n["count"] > 0, f"{n['count']} returned")
f = server.filings_list("AAPL", "8-K", AS_OF, 5)
check("AAPL has 8-K filing records, newest first", f["count"] > 0 and f["rows"][0]["accepted_at"] >= f["rows"][-1]["accepted_at"])
fut = server.filings_list("AAPL", "", "2010-01-01", 5)
check("filings are hidden before they were public", all(r["accepted_at"] < "2010-01-02" for r in fut["rows"]))

print("\n== A3. sector map and graph ==")
for sym in ("NSE:RELIANCE", "NSE:TCS", "US:AAPL", "US:JPM"):
    g = server.graph_company(sym)
    check(f"{sym} is in the graph with a sector", "error" not in g and len(g["sectors"]) >= 1,
          ", ".join(s["sector"] for s in g.get("sectors", [])) or g.get("error", ""))
sec = server.graph_sector("Bank", 30)
check("graph_sector finds banks on both markets or at least one", sec["count"] > 0, f"{sec['count']} rows")
check("graph_company says when no supply links are recorded", "No supplier or customer rows" in server.graph_company("US:AAPL")["note"]
      or server.graph_company("US:AAPL")["suppliers_upstream"] or server.graph_company("US:AAPL")["customers_downstream"])

print("\n== A4. watchlists, views against portfolio ==")
w = server.watchlist_score(["RELIANCE", "TCS", "AAPL"], "portfolio", AS_OF)
v = server.watchlist_score(["ADANIENT", "NOPE_TICKER"], "view", AS_OF)
check("portfolio list is scored with sector counts", w["summary"]["scored"] == 3 and bool(w["summary"]["sector_counts"]))
check("an unknown ticker is reported, not guessed", any("error" in r for r in v["rows"]))
rep = server.weekly_risk_report(["ADANIENT"], ["RELIANCE", "TCS", "AAPL"], AS_OF)
check("weekly report keeps views and portfolio separate", len(rep["view"]) == 1 and len(rep["portfolio"]) == 3)
check("weekly report names lower-scoring same-sector peers as screening only", "not a suggestion" in rep["caveat"]
      and all("lower_scoring_peers_in_same_sector" in r for r in rep["review"]))

print("\n== B. before known drawdowns (descriptive, not evidence) ==")
cases = [("ADANIENT", "2023-01-20", "Hindenburg report, late Jan 2023"), ("TATASTEEL", "2022-04-04", "metals fall, mid 2022"),
         ("TSLA", "2021-12-01", "2022 fall"), ("BA", "2019-03-01", "737 MAX grounding, March 2019"),
         ("XOM", "2020-02-14", "pandemic oil fall, Feb 2020"), ("JPM", "2023-03-01", "bank stress, March 2023")]
print(f"{'name':10} {'as of':11} {'score':>6} {'band':9} {'fwd 21d':>8}  event")
for sym, d0, why in cases:
    snap = server.risk_snapshot(sym, d0)
    if "error" in snap:
        print(f"{sym:10} {d0:11} no score ({snap['error'][:40]})  {why}")
        continue
    end = (date.fromisoformat(d0) + timedelta(days=21)).isoformat()
    # forward path from the same adjusted bars the score uses, read at a later date
    later = server.risk_snapshot(sym, end)
    p0, p1 = snap["metrics"]["last_close"], later.get("metrics", {}).get("last_close")
    ret = f"{(p1 / p0 - 1) * 100:7.1f}%" if p1 else "      n/a"
    print(f"{sym:10} {d0:11} {snap['score']['score']:6.1f} {snap['score']['band']:9} {ret:>8}  {why}")

print("\nPart B shows six cases the score was not tuned on. Six cases prove nothing about prediction.")
print("\nall passed" if not fails else f"\n{len(fails)} failed")
sys.exit(1 if fails else 0)
