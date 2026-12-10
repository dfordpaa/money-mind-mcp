"""Deterministic downside-risk measures. Pure functions of price bars and flagged events: no randomness, no model,
no network. The same inputs always give the same numbers (INV-020: code computes).

These describe how a stock has behaved and what has been reported about it. They are not a forecast, a
recommendation or a promise. The weights below are a starting policy, not fitted to data and not validated.
"""
from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any

TRADING_DAYS = 252
POLICY: dict[str, Any] = {
    "version": "v1",
    # score = sum of component weight * min(1, value / cap); weights add to 100
    "weights": {"vol60": 25, "drawdown": 25, "tail": 20, "events": 20, "momentum": 10},
    "caps": {"vol60": 0.60, "drawdown": 0.50, "tail": 0.08, "events": 6.0, "momentum": 0.30},
    "bands": {"high": 60.0, "elevated": 30.0},
    "event_window_days": 90,
}

Bar = tuple[date, float, "float | None"]   # (date, close, volume)


def _returns(closes: list[float]) -> list[float]:
    return [closes[i] / closes[i - 1] - 1.0 for i in range(1, len(closes)) if closes[i - 1] > 0]


def _std(xs: list[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    m = sum(xs) / n
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))


def _nearest_rank(xs: list[float], p: float) -> float:
    s = sorted(xs)
    return s[max(0, math.ceil(p * len(s)) - 1)]


def metrics(bars: list[Bar]) -> dict[str, Any] | None:
    """Risk measures from bars in ascending date order. Needs at least 61 bars; returns None otherwise."""
    if len(bars) < 61:
        return None
    closes = [b[1] for b in bars]
    r = _returns(closes)
    if len(r) < 60:
        return None
    ann = math.sqrt(TRADING_DAYS)
    r60, r252 = r[-60:], r[-TRADING_DAYS:]
    window = closes[-TRADING_DAYS:]
    peak = window[0]
    max_dd = 0.0
    for c in window:
        peak = max(peak, c)
        max_dd = max(max_dd, 1.0 - c / peak)
    q = _nearest_rank(r252, 0.05)
    tail = [x for x in r252 if x <= q]
    five = [window[i] / window[i - 5] - 1.0 for i in range(5, len(window))]
    vols = [b[2] for b in bars[-20:] if b[2] is not None]
    out = {
        "bars": len(bars), "last_date": bars[-1][0].isoformat(), "last_close": closes[-1],
        "vol20": _std(r[-20:]) * ann, "vol60": _std(r60) * ann,
        "downside_dev60": math.sqrt(sum(min(x, 0.0) ** 2 for x in r60) / len(r60)) * ann,
        "drawdown_now": 1.0 - closes[-1] / max(window), "max_drawdown_252": max_dd,
        "var95_1d": -q, "cvar95_1d": -(sum(tail) / len(tail)),
        "worst_1d": min(r252), "worst_5d": min(five) if five else 0.0,
        "gap_down_days_60": sum(1 for x in r60 if x < -0.05),
        "momentum_60": closes[-1] / closes[-61] - 1.0,
        "avg_volume_20": (sum(vols) / len(vols)) if vols else None,
    }
    return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in out.items()}


def event_load(flags: list[tuple[date, int]], as_of: date, days: int | None = None) -> dict[str, float]:
    """Severity-weighted adverse and favourable flag load in the window ending at as_of. flags = (knowable date, severity)."""
    d = days or POLICY["event_window_days"]
    lo = as_of - timedelta(days=d)
    win = [(when, sev) for when, sev in flags if lo <= when <= as_of]
    return {"adverse": float(sum(-s for _, s in win if s < 0)), "favourable": float(sum(s for _, s in win if s > 0)),
            "adverse_count": float(sum(1 for _, s in win if s < 0)), "window_days": float(d)}


def score(m: dict[str, Any], adverse: float | None) -> dict[str, Any]:
    """Downside-risk score 0-100 from the policy. adverse=None drops the events component and rescales to 100
    (used when events are not available for the whole history, e.g. in a backtest)."""
    w, c = POLICY["weights"], POLICY["caps"]
    parts = {
        "vol60": w["vol60"] * min(1.0, m["vol60"] / c["vol60"]),
        "drawdown": w["drawdown"] * min(1.0, m["drawdown_now"] / c["drawdown"]),
        "tail": w["tail"] * min(1.0, m["cvar95_1d"] / c["tail"]),
        "momentum": w["momentum"] * min(1.0, max(0.0, -m["momentum_60"]) / c["momentum"]),
    }
    if adverse is not None:
        parts["events"] = w["events"] * min(1.0, adverse / c["events"])
        total = sum(parts.values())
    else:
        total = sum(parts.values()) * 100.0 / (100.0 - w["events"])
    b = POLICY["bands"]
    band = "high" if total >= b["high"] else "elevated" if total >= b["elevated"] else "lower"
    return {"score": round(total, 1), "band": band, "components": {k: round(v, 2) for k, v in parts.items()},
            "policy_version": POLICY["version"], "events_used": adverse is not None}
