"""Checks on the point-in-time layer. Runs inside the app image against the loaded database:
    bash run.sh test-pit
Each check prints PASS or FAIL; the exit code is 1 if any fails."""
from __future__ import annotations

import sys

sys.path.insert(0, "/app")
import psycopg  # noqa: E402
import server  # noqa: E402

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        failures.append(name)


def one(sql_text: str, *params):
    with server._conn() as c:
        return c.execute(sql_text, params).fetchone()


# 1. No read at t returns a row that became knowable after t; the visible count never shrinks as t grows.
stamps = ["2010-01-01", "2019-01-03", "2024-01-03", "2026-11-02", "2026-11-04", "2026-12-08T12:00:00+00:00",
          "2026-12-09T00:00:00+00:00", "2026-12-31"]
prev = -1
for t in stamps:
    r = server.pit_leak_check(t)["rows"][0]
    check(f"leak_check {t}", r["leaked"] == 0 and r["visible"] >= prev, f"visible={r['visible']} leaked={r['leaked']}")
    prev = r["visible"]
r = one("SELECT max(knowable_at) AS m FROM pit.obs_as_of('2024-06-01T00:00:00+00'::timestamptz)")
check("obs_as_of max(knowable_at) <= as_of", r["m"] is None or r["m"].isoformat() <= "2024-06-01T00:00:00+00:00")

# 2. A price is not knowable on the day it trades until the (assumed) next midnight IST = 18:30 UTC.
hidden = server.pit_quote("RELIANCE", "2026-12-08T12:00:00+00:00")
check("quote hidden before cut-off", all(not str(x["event_at"]).startswith("2026-12-08") for x in hidden["rows"]))
shown = server.pit_quote("RELIANCE", "2026-12-09T00:00:00+00:00")
close = [x["value_num"] for x in shown["rows"] if x["field"] == "close" and str(x["event_at"]).startswith("2026-12-08")]
check("quote visible after cut-off", close == ["1327.10"] or close == ["1327.1"], str(close))
check("quote says its basis", all(x["knowable_basis"].startswith("assumed") for x in shown["rows"]))

# 3. SEC facts: FY2026 Assets (accepted 2026-11-03 13:05 UTC) is hidden the day before, visible the day after.
before = server.pit_fact(320193, "Assets", "2026-11-02")["rows"]
after = server.pit_fact(320193, "Assets", "2026-11-04")["rows"]
check("sec fact hidden before acceptance", all(x["period_end"] != "2026-09-26" for x in before))
check("sec fact visible after acceptance", any(x["period_end"] == "2026-09-26" and x["value_num"] == "404548000000" for x in after))

# 4. Restatements are new records: every superseded row points at an earlier row of the same fact.
bad = one("SELECT count(*) AS n FROM pit.observation o JOIN pit.observation p ON p.observation_id = o.supersedes_id "
          "WHERE NOT (p.instrument_id = o.instrument_id AND p.field = o.field AND p.event_at = o.event_at "
          "AND p.knowable_at <= o.knowable_at AND p.value_num <> o.value_num)")["n"]
check("supersedes links are valid", bad == 0, f"bad={bad}")

# 5. Insert-only: the triggers exist, and the reader role cannot write.
trg = one("SELECT count(*) AS n FROM pg_trigger WHERE tgname = 'no_change' AND NOT tgisinternal")["n"]
check("insert-only triggers present", trg == 6, f"triggers={trg}")
try:
    with server._conn() as c:
        c.execute("UPDATE pit.observation SET value_num = 0")
    check("reader cannot update", False)
except psycopg.Error:
    check("reader cannot update", True)

# 6. Identifiers and universe.
res = server.pit_resolve("INE002A01018")["rows"]
check("ISIN resolves to RELIANCE", any(x["ticker"] == "RELIANCE" for x in res))
u = server.pit_universe("2026-12-08")["rows"][0]
check("universe snapshot on saved day", u["snapshot_date"] == "2026-12-08" and u["members"] > 1000, str(u["members"]))
u = server.pit_universe("2020-06-01")["rows"][0]
check("universe uses latest saved day on or before", u["snapshot_date"] is not None and u["snapshot_date"] <= "2020-06-01" and u["snapshot_date"] >= "2019-01-02", str(u["snapshot_date"]))
check("universe before any saved day is empty", server.pit_universe("2009-01-01")["rows"][0]["snapshot_date"] is None)

# 7. Adjustment is honest when there is nothing to adjust with.
sp = one("SELECT tk.ticker, ca.ex_date, ca.ratio_num, ca.ratio_den FROM pit.corporate_action ca "
         "JOIN pit.instrument i USING (instrument_id) JOIN pit.instrument_ticker tk USING (instrument_id) "
         "WHERE ca.kind = 'split' AND i.venue = 'NSE' AND tk.valid_to IS NULL AND ca.ratio_num <> ca.ratio_den "
         "AND EXISTS (SELECT 1 FROM pit.observation o WHERE o.instrument_id = ca.instrument_id AND o.field = 'close' "
         "AND o.event_at::date < ca.ex_date) AND EXISTS (SELECT 1 FROM pit.observation o WHERE o.instrument_id = ca.instrument_id "
         "AND o.field = 'close' AND o.event_at::date >= ca.ex_date) ORDER BY ca.ex_date DESC LIMIT 1")
if sp is None:
    check("adjusted series applies a split", False, "no NSE split with bars on both sides")
else:
    s = server.pit_adjusted_series(sp["ticker"], "2026-12-31")
    before_rows = [r for r in s["rows"] if r["date"] < sp["ex_date"].isoformat()]
    after_rows = [r for r in s["rows"] if r["date"] >= sp["ex_date"].isoformat()]
    want = str((sp["ratio_den"] / sp["ratio_num"]).normalize())
    check("adjusted series applies a split before ex_date", s["actions_applied"] >= 1 and before_rows
          and all(r["factor"] != "1" for r in before_rows), f"{sp['ticker']} {sp['ex_date']} factor~{want}")
    check("adjusted series leaves later bars alone", all(r["factor"] in ("1",) for r in after_rows) or s["actions_applied"] > 1)
    early = server.pit_adjusted_series(sp["ticker"], (sp["ex_date"] - __import__("datetime").timedelta(days=5)).isoformat())
    check("adjustment knows nothing before the action was knowable", early["actions_applied"] < s["actions_applied"],
          f"{early['actions_applied']} actions at ex_date-5d, {s['actions_applied']} at the end")

# 7b. The risk tools read US prices too (Yahoo closes are already split-adjusted, so no second adjustment).
us = server.risk_snapshot("AAPL", "2026-12-09")
check("risk_snapshot scores a US ticker", "score" in us and us["metrics"]["bars"] >= 61, str(us.get("error", us.get("score", {}).get("score"))))
in_ = server.risk_snapshot("RELIANCE", "2026-12-09")
check("risk_snapshot scores an NSE ticker", "score" in in_ and 0 <= in_["score"]["score"] <= 100)

# 8. The admission report says what still fails.
rep = {(x["test"], x["dataset"]): x["status"] for x in server.admission_report()["rows"]}
check("admission: licence fails until permission is recorded", rep.get(("licence", "all_sources")) == "fail")
check("admission: corporate actions are partial at best (unofficial, collected symbols only)", rep.get(("corporate_actions", "all")) in ("fail", "partial"))
check("admission: NSE timestamps still fail (publication time unknown)", rep.get(("timestamp", "nse_prices")) == "fail")
check("admission: membership is partial or fail, never pass", rep.get(("membership", "indices")) in ("fail", "partial"))

print(f"\n{len(failures)} failed" if failures else "\nall passed")
sys.exit(1 if failures else 0)
