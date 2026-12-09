"""Pure calculations over saved bars: no database, no network, no clock. Exact decimals throughout.

Each function takes oldest-first closes (or bars) and returns None, or a refusal string, when there are
too few bars. Code computes; nothing here is a forecast or a recommendation.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

Bar = dict[str, Decimal]
Q = Decimal("0.0001")


def _q(x: Decimal) -> str:
    return format(x.quantize(Q), "f")


def sma(closes: list[Decimal], n: int) -> Decimal | None:
    """Simple moving average of the last n closes; None if fewer than n."""
    return sum(closes[-n:], Decimal(0)) / n if len(closes) >= n else None


def ema_series(closes: list[Decimal], n: int) -> list[Decimal]:
    """Exponential moving average seeded with the first close; empty if no closes."""
    if not closes:
        return []
    k, out = Decimal(2) / (n + 1), [closes[0]]
    for c in closes[1:]:
        out.append(c * k + out[-1] * (1 - k))
    return out


def rsi(closes: list[Decimal], n: int = 14) -> Decimal | None:
    """Wilder RSI; None if fewer than n+1 closes."""
    if len(closes) < n + 1:
        return None
    ch = [b - a for a, b in zip(closes, closes[1:])]
    ag = sum((c for c in ch[:n] if c > 0), Decimal(0)) / n
    al = sum((-c for c in ch[:n] if c < 0), Decimal(0)) / n
    for c in ch[n:]:
        ag = (ag * (n - 1) + (c if c > 0 else 0)) / n
        al = (al * (n - 1) + (-c if c < 0 else 0)) / n
    return Decimal(100) if al == 0 else 100 - 100 / (1 + ag / al)


def macd(closes: list[Decimal]) -> dict[str, str] | None:
    """MACD(12,26,9); None if fewer than 35 closes."""
    if len(closes) < 35:
        return None
    line = [a - b for a, b in zip(ema_series(closes, 12), ema_series(closes, 26))]
    sig = ema_series(line, 9)
    return {"macd": _q(line[-1]), "signal": _q(sig[-1]), "histogram": _q(line[-1] - sig[-1])}


def bollinger(closes: list[Decimal], n: int = 20) -> dict[str, str] | None:
    """Bollinger bands, 2 population standard deviations; None if fewer than n closes."""
    if len(closes) < n:
        return None
    w = closes[-n:]
    m = sum(w, Decimal(0)) / n
    sd = (sum(((x - m) ** 2 for x in w), Decimal(0)) / n).sqrt()
    return {"middle": _q(m), "upper": _q(m + 2 * sd), "lower": _q(m - 2 * sd)}


def indicators(closes: list[Decimal]) -> dict[str, Any]:
    """All indicators that the saved bars allow, and which ones they do not."""
    out: dict[str, Any] = {"bars": len(closes), "last_close": _q(closes[-1]) if closes else None}
    for name, val in (("sma20", sma(closes, 20)), ("sma50", sma(closes, 50)), ("rsi14", rsi(closes))):
        out[name] = _q(val) if val is not None else "needs more bars"
    out["macd"] = macd(closes) or "needs 35 bars"
    out["bollinger20"] = bollinger(closes) or "needs 20 bars"
    return out


def levels(bars: list[Bar]) -> dict[str, str] | None:
    """Classic pivot, first support and resistance from the last bar, plus the range of all saved bars."""
    if not bars:
        return None
    b = bars[-1]
    p = (b["high"] + b["low"] + b["close"]) / 3
    return {"pivot": _q(p), "resistance1": _q(2 * p - b["low"]), "support1": _q(2 * p - b["high"]),
            "range_high": _q(max(x["high"] for x in bars)), "range_low": _q(min(x["low"] for x in bars)),
            "bars": str(len(bars))}


def candles(bars: list[Bar]) -> list[dict[str, str]]:
    """Doji, hammer and engulfing patterns found in the saved bars (needs open, high, low, close)."""
    found: list[dict[str, str]] = []
    for i, b in enumerate(bars):
        body, rng = abs(b["close"] - b["open"]), b["high"] - b["low"]
        if rng == 0:
            continue
        lower = min(b["open"], b["close"]) - b["low"]
        if body <= rng / 10:
            found.append({"index": str(i), "pattern": "doji"})
        elif lower >= 2 * body and (b["high"] - max(b["open"], b["close"])) <= body:
            found.append({"index": str(i), "pattern": "hammer"})
        if i:
            a = bars[i - 1]
            if (a["close"] < a["open"] and b["close"] > b["open"]
                    and b["open"] <= a["close"] and b["close"] >= a["open"]):
                found.append({"index": str(i), "pattern": "bullish_engulfing"})
            if (a["close"] > a["open"] and b["close"] < b["open"]
                    and b["open"] >= a["close"] and b["close"] <= a["open"]):
                found.append({"index": str(i), "pattern": "bearish_engulfing"})
    return found


def pcr(puts_oi: int, calls_oi: int) -> str | None:
    """Put-call ratio by open interest; None if there is no call open interest."""
    return _q(Decimal(puts_oi) / Decimal(calls_oi)) if calls_oi else None


def max_pain(chain: list[tuple[Decimal, str, int]]) -> dict[str, str] | None:
    """Strike where option writers' total payout is least. chain is (strike, 'CE'|'PE', open_interest)."""
    strikes = sorted({s for s, _, _ in chain})
    if not strikes:
        return None
    best: tuple[Decimal, Decimal] | None = None
    for k in strikes:
        pay = sum((max(k - s, Decimal(0)) * oi if t == "CE" else max(s - k, Decimal(0)) * oi
                   for s, t, oi in chain), Decimal(0))
        if best is None or pay < best[1]:
            best = (k, pay)
    assert best is not None
    return {"max_pain_strike": format(best[0], "f"), "total_payout_at_strike": format(best[1], "f")}


def returns_over(history: list[tuple[str, Decimal]], days: list[int]) -> dict[str, str]:
    """Percent change of the latest NAV against the NAV on or before N calendar days earlier.
    history is oldest-first (ISO date, value)."""
    from datetime import date, timedelta
    if not history:
        return {}
    last_d, last_v = date.fromisoformat(history[-1][0]), history[-1][1]
    out: dict[str, str] = {}
    for n in days:
        target = last_d - timedelta(days=n)
        past = [v for d, v in history if date.fromisoformat(d) <= target]
        out[f"{n}d"] = _q((last_v / past[-1] - 1) * 100) if past and past[-1] else "history too short"
    return out
