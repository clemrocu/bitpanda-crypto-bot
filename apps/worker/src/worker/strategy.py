"""BTC swing strategy on H4 candles: pure functions, stdlib only.

LONG ONLY (Bitpanda spot cannot short): trade only with the H4 uptrend
(EMA 20 > 50 > 200, >= 210 closed bars), enter after a pullback INTO the
EMA20 zone on a resumption candle, structural stop under the swing, take
profit at a fixed R multiple (3R: friction eats ~0.7R of a round trip, so a
2R target would not clear the costs). Exits are recomputed deterministically
from the entry bar each poll (stateless design, no persisted levels).

Signal contract (returned dict):
    {direction: "buy", entry, stop, tp, score, reason}
"""

import statistics
from datetime import datetime, timezone

H4_SECONDS = 4 * 3600


def ema(values: list[float], period: int) -> list[float]:
    """Classic EMA, oldest first, same length as the input."""
    if not values:
        return []
    k = 2.0 / (period + 1)
    out, prev = [], None
    for v in values:
        prev = float(v) if prev is None else v * k + prev * (1 - k)
        out.append(prev)
    return out


def atr(candles: list[dict], period: int = 14) -> float | None:
    """Wilder ATR of the latest candles (oldest first)."""
    if len(candles) < period + 1:
        return None
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    a = sum(trs[:period]) / period
    for i in range(period, len(trs)):
        a = (a * (period - 1) + trs[i]) / period
    return a


def to_h4(h1: list[dict]) -> list[dict]:
    """Aggregate closed 1h candles (oldest first) into H4 buckets aligned on
    UTC 00/04/08/12/16/20. Bars whose 4h bucket is not complete yet are
    dropped (closed bars only)."""
    buckets: dict[int, dict] = {}
    for c in h1:
        start = (c["ts"] // H4_SECONDS) * H4_SECONDS
        b = buckets.get(start)
        if b is None:
            b = {"ts": start, "open": c["open"], "high": c["high"],
                 "low": c["low"], "close": c["close"], "n": 1}
            buckets[start] = b
        else:
            b["high"] = max(b["high"], c["high"])
            b["low"] = min(b["low"], c["low"])
            b["close"] = c["close"]
            b["n"] += 1
    out = []
    for start in sorted(buckets):
        b = buckets[start]
        if b["n"] == 4:  # only complete buckets
            out.append({"ts": b["ts"], "open": b["open"], "high": b["high"],
                        "low": b["low"], "close": b["close"]})
    return out


def to_d1(h1: list[dict]) -> list[dict]:
    """Aggregate closed 1h candles (oldest first) into daily buckets aligned
    on UTC midnight, the exact boundary the validated backtest used. Only
    complete 24-hour days are kept: the current partial day (and days with
    missing hours) never produce a signal. Fresh: a day closes at 00:00 UTC
    and the 1h feed serves it immediately, unlike Yahoo's own 1d interval
    which lags by hours."""
    day = 86400
    buckets: dict[int, dict] = {}
    for c in h1:
        start = (c["ts"] // day) * day
        b = buckets.get(start)
        if b is None:
            b = {"ts": start, "open": c["open"], "high": c["high"],
                 "low": c["low"], "close": c["close"], "n": 1}
            buckets[start] = b
        else:
            b["high"] = max(b["high"], c["high"])
            b["low"] = min(b["low"], c["low"])
            b["close"] = c["close"]
            b["n"] += 1
    out = []
    for start in sorted(buckets):
        b = buckets[start]
        if b["n"] == 24:  # only complete UTC days
            out.append({"ts": b["ts"], "open": b["open"], "high": b["high"],
                        "low": b["low"], "close": b["close"]})
    return out


def h4_trend(h4: list[dict]) -> str | None:
    """"up" / None from H4 EMA alignment (long only; no "down" side)."""
    if len(h4) < 210:
        return None
    closes = [c["close"] for c in h4]
    e20, e50, e200 = ema(closes, 20), ema(closes, 50), ema(closes, 200)
    last = closes[-1]
    if e20[-1] > e50[-1] > e200[-1] and last > e200[-1]:
        return "up"
    return None


def trend_strength(h4: list[dict]) -> float:
    """Normalized EMA20 slope of the last 6 H4 bars (0 when flat/unknown)."""
    if len(h4) < 26:
        return 0.0
    closes = [c["close"] for c in h4]
    e20 = ema(closes, 20)
    base = abs(e20[-1]) or 1.0
    return (e20[-1] - e20[-6]) / base


def _pullback_zone(h4: list[dict], a: float) -> tuple[float, float]:
    """(far, near) for the LONG pullback test: far = invalidation edge closes
    must not cross, near = touch edge the wicks must reach. Uptrend: price
    above the EMA, pullback dips down (wick to e20 + 0.4 ATR, no close below
    e20 - 1.5 ATR)."""
    closes = [c["close"] for c in h4]
    e20 = ema(closes, 20)[-1]
    return e20 - 1.5 * a, e20 + 0.4 * a


def _signal_on(bars: list[dict], atr_period: int, zone_atr: float, touch_atr: float,
               swing_bars: int, stop_atr: float, min_stop_frac: float,
               max_stop_frac: float, tp_r: float) -> dict | None:
    """Pullback signal on the LAST closed bar of ``bars`` (long only)."""
    if len(bars) < 210:
        return None
    if h4_trend(bars) is None:
        return None
    a = atr(bars, atr_period)
    if a is None or a <= 0:
        return None
    far, near = _pullback_zone(bars, a)

    window = bars[-3:]
    if not any(b["low"] <= near for b in window):
        return None
    if any(b["close"] < far for b in window):
        return None

    last, prev = bars[-1], bars[-2]
    up_candle = last["close"] > last["open"] and last["close"] > prev["close"]
    rng = (last["high"] - last["low"]) or 1e-12
    close_pos = (last["close"] - last["low"]) / rng
    if not (up_candle and close_pos >= 0.6):
        return None

    entry = last["close"]
    swing = bars[-swing_bars:]
    stop = min(b["low"] for b in swing) - stop_atr * a
    dist = entry - stop
    if dist <= 0 or dist > max_stop_frac * entry:
        return None
    if dist < max(min_stop_frac * entry, 1.5 * a):
        return None
    tp = entry + tp_r * dist

    depth = statistics.mean((near - b["low"]) / a for b in window)
    score = round(depth + max(0.0, trend_strength(bars) * 40), 4)
    return {
        "direction": "buy",
        "entry": entry,
        "stop": stop,
        "tp": tp,
        "score": score,
        "reason": "BTC pullback up-trend resumption candle (H4)",
    }


def daily_regime(bars_1d: list[dict], min_bars: int = 200) -> dict | None:
    """EMA200 daily regime = the 10y-validated ``ema200_filter``: long while
    the last CLOSED UTC daily close is above the EMA200, cash otherwise.

    Live parity with the backtest: same EMA formula and seeding (first
    close); on a 2-year fetch the EMA200 warm-up residual vs the 10-year
    backtest window is < 0.07 % of the EMA value, negligible for the
    close-vs-EMA200 comparison. None when the history is insufficient.

    Also measures the regime's age (context for the daily push) and the
    SHORT-TERM market state feeding the daily leveraged advice: the EMA50
    of daily closes plus the 7-day and 30-day momentum, all from the same
    closed-daily series (recent data, no other source)."""
    if len(bars_1d) < max(min_bars, 2):
        return None
    closes = [b["close"] for b in bars_1d]
    emas = ema(closes, 200)
    e200 = emas[-1]
    e50 = ema(closes, 50)[-1]
    close = closes[-1]
    flags = [c > e for c, e in zip(closes, emas)]
    if len(flags) >= 2 and not flags[0] and closes[0] == emas[0]:
        # seed bar: EMA200 == first close by construction, so its flag is
        # always False and carries no signal -> inherit the first
        # meaningful flag (a steady rise is ONE regime since bar 0,
        # not a phantom 1-day cash stretch).
        flags[0] = flags[1]
    days_in_regime = 1
    for i in range(len(flags) - 2, -1, -1):
        if flags[i] == flags[-1]:
            days_in_regime += 1
        else:
            break
    prev_regime_days = 0
    j = len(flags) - 1 - days_in_regime
    while j >= 0 and flags[j] != flags[-1]:
        prev_regime_days += 1
        j -= 1
    return {
        "want_long": flags[-1],
        "close": close,
        "ema200": e200,
        "distance_pct": round((close - e200) / e200 * 100.0, 2),
        "last_day": datetime.fromtimestamp(
            bars_1d[-1]["ts"], tz=timezone.utc).date().isoformat(),
        "bars": len(bars_1d),
        "days_in_regime": days_in_regime,
        "prev_regime_days": prev_regime_days,
        "regime_since": datetime.fromtimestamp(
            bars_1d[-days_in_regime]["ts"], tz=timezone.utc
        ).date().isoformat(),
        # short-term market state for the leveraged advice (same series)
        "ema50": e50,
        "above_ema50": close > e50,
        "mom_7d_pct": round((close / closes[-8] - 1) * 100.0, 2)
        if len(closes) >= 8 else None,
        "mom_30d_pct": round((close / closes[-31] - 1) * 100.0, 2)
        if len(closes) >= 31 else None,
    }


def analyze(h4: list[dict], config) -> dict | None:
    """Signal on the last closed H4 bar, or None. Pure, stateless, no i/o."""
    return _signal_on(
        h4, config.atr_period, config.zone_atr, config.touch_atr,
        config.swing_bars, config.stop_atr, config.min_stop_frac,
        config.max_stop_frac, config.tp_r_multiple,
    )


def reconstruct_exit(h4_history: list[dict], entry_iso: str, config) -> dict | None:
    """Rebuild {stop, tp} as they were at entry, from the bar that just closed
    when the entry happened (deterministic: same candles, same math). None
    when the history cannot cover the entry bar."""
    from datetime import datetime, timezone

    try:
        entry_ts = datetime.fromisoformat(str(entry_iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    entry_epoch = entry_ts.timestamp()
    bars = [c for c in h4_history if c["ts"] + H4_SECONDS <= entry_epoch + 60]
    if not bars:
        return None
    sig = _signal_on(
        bars, config.atr_period, config.zone_atr, config.touch_atr,
        config.swing_bars, config.stop_atr, config.min_stop_frac,
        config.max_stop_frac, config.tp_r_multiple,
    )
    if sig:
        return {"stop": sig["stop"], "tp": sig["tp"], "entry": sig["entry"]}
    # The entry bar is no longer a signal (e.g. trend faded in hindsight):
    # fall back to the fallback stop under the entry price, no TP.
    entry_price = bars[-1]["close"]
    return {"stop": entry_price * (1 - config.fallback_stop_frac),
            "tp": None, "entry": entry_price}
