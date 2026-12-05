"""Pure strategy checks: H4 aggregation, trend, pullback signal, exit rebuild.

Run from the repo root (CI) or anywhere: `python3 apps/worker/tests/test_strategy.py`.
Exit 0 + "N/N PASS" when every check holds.
"""

import os
import sys
import types

try:
    import pydantic  # noqa: F401
except ImportError:
    _stub = types.ModuleType("pydantic")

    class _BaseModel:
        def __init__(self, **kw):
            for k, v in kw.items():
                setattr(self, k, v)

    class _Field:
        def __init__(self, *args, **kwargs):
            pass

    _stub.BaseModel = _BaseModel
    _stub.Field = _Field
    sys.modules["pydantic"] = _stub

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from worker import strategy  # noqa: E402
from worker.config import SessionConfig  # noqa: E402

config = SessionConfig()
H4 = 4 * 3600


def h1_bars(n: int, start_ts: int = 0, price: float = 100.0, growth: float = 0.001) -> list[dict]:
    """n synthetic closed 1h candles (oldest first), rising `growth` per bar."""
    out = []
    for i in range(n):
        c = price * ((1 + growth) ** i)
        out.append({
            "ts": start_ts + i * 3600,
            "open": c * 0.999,
            "high": c * 1.002,
            "low": c * 0.998,
            "close": c,
        })
    return out


def h4_bars(n: int, price: float = 100.0, growth: float = 0.004) -> list[dict]:
    """n synthetic H4 candles, rising `growth` per bar."""
    out = []
    for i in range(n):
        c = price * ((1 + growth) ** i)
        out.append({
            "ts": i * H4,
            "open": c * 0.999,
            "high": c * 1.002,
            "low": c * 0.998,
            "close": c,
        })
    return out


def check_ema():
    flat = [100.0] * 50
    assert all(abs(v - 100.0) < 1e-9 for v in strategy.ema(flat, 20)), "flat EMA"
    rising = strategy.ema([float(i) for i in range(1, 61)], 20)
    assert rising[-1] > rising[-6] > rising[-21], "rising EMA slopes up"
    assert len(strategy.ema([], 20)) == 0
    return "ema"


def check_atr():
    flat = h4_bars(30, growth=0.0)
    for b in flat:
        b["high"], b["low"] = b["close"], b["close"]
    assert strategy.atr(flat, 14) == 0.0, "flat bars -> ATR 0"
    assert strategy.atr(h4_bars(10), 14) is None, "too few bars -> None"
    assert strategy.atr(h4_bars(30), 14) > 0
    return "atr"


def check_to_h4():
    bars = h1_bars(10)  # 2 complete buckets (0-3, 4-7), bucket 8 incomplete
    h4 = strategy.to_h4(bars)
    assert len(h4) == 2, h4
    assert h4[0]["ts"] == 0 and h4[1]["ts"] == 4 * 3600
    assert h4[0]["open"] == bars[0]["open"], "bucket open = first bar open"
    assert h4[0]["close"] == bars[3]["close"], "bucket close = last bar close"
    assert h4[0]["high"] == max(b["high"] for b in bars[0:4])
    assert h4[0]["low"] == min(b["low"] for b in bars[0:4])
    return "to_h4 aggregation"


def check_h4_trend():
    up = strategy.h4_trend(h4_bars(230))
    assert up == "up", "steady rise -> up"
    assert strategy.h4_trend(h4_bars(150)) is None, "too few bars"
    assert strategy.h4_trend(h4_bars(230, growth=-0.004)) is None, "downtrend: long only"
    return "h4_trend (long only)"


def _engineer_pullback(bars: list[dict]) -> None:
    """Rewrite the last 3 bars into a clean pullback + resumption pattern."""
    for _ in range(3):  # fixed point: e20/atr barely move, converge in 1-2 passes
        closes = [b["close"] for b in bars]
        e20 = strategy.ema(closes, 20)[-1]
        a = strategy.atr(bars, config.atr_period) or (e20 * 0.008)
        pre, dip, res = bars[-3], bars[-2], bars[-1]
        dip["high"] = pre["close"] * 1.001
        dip["low"] = e20 - 1.2 * a       # deep touch inside the zone (near = e20 + 0.4 a)
        dip["close"] = e20 - 0.2 * a      # holds above the far edge (e20 - 1.5 a)
        dip["open"] = pre["close"]
        res["open"] = dip["close"]
        res["low"] = dip["low"]
        res["close"] = e20 + 2.5 * a      # strong resumption candle
        res["high"] = res["close"] + 0.2 * a


def check_analyze_signal():
    bars = h4_bars(230)
    _engineer_pullback(bars)
    sig = strategy.analyze(bars, config)
    assert sig is not None, "pullback + resumption -> signal"
    assert sig["direction"] == "buy"
    res = bars[-1]
    assert abs(sig["entry"] - res["close"]) < 1e-9, "entry = last closed H4 close"
    dist = sig["entry"] - sig["stop"]
    assert dist > 0 and abs(sig["tp"] - (sig["entry"] + config.tp_r_multiple * dist)) < 1e-6
    assert sig["score"] > 0
    return "analyze signal + tp/stop geometry"


def check_analyze_counterexamples():
    bars = h4_bars(230)
    assert strategy.analyze(bars, config) is None, "steady rise, no pullback -> None"
    no_res = h4_bars(230)
    _engineer_pullback(no_res)
    no_res[-1]["close"] = no_res[-1]["open"] - 0.1  # bearish resumption bar
    assert strategy.analyze(no_res, config) is None, "no resumption candle -> None"
    broke = h4_bars(230)
    _engineer_pullback(broke)
    broke[-2]["close"] = 1.0          # close far below the zone: invalidation
    assert strategy.analyze(broke, config) is None, "close beyond far edge -> None"
    short = h4_bars(230)
    _engineer_pullback(short)
    assert strategy.analyze(short[:150], config) is None, "not enough bars -> None"
    return "analyze counterexamples"


def check_reconstruct_exit():
    bars = h4_bars(230)
    _engineer_pullback(bars)
    sig = strategy.analyze(bars, config)
    assert sig is not None
    # entry happens right after the signal bar closes (+ 4 h bucket start)
    entry_ts = bars[-1]["ts"] + H4
    from datetime import datetime, timezone
    entry_iso = datetime.fromtimestamp(entry_ts, tz=timezone.utc).isoformat()
    levels = strategy.reconstruct_exit(bars, entry_iso, config)
    assert levels is not None, "levels rebuilt"
    assert abs(levels["stop"] - sig["stop"]) < 1e-6, "stop matches the signal"
    assert abs(levels["tp"] - sig["tp"]) < 1e-6, "tp matches the signal"
    assert strategy.reconstruct_exit(bars, "not-a-date", config) is None
    return "reconstruct_exit deterministic"


def check_daily_regime():
    # rising series: close above the (lagging) EMA200 -> regime long
    reg = strategy.daily_regime(h4_bars(300, growth=0.01))
    assert reg is not None and reg["want_long"], "steady rise -> long"
    assert reg["close"] > reg["ema200"] and reg["distance_pct"] > 0
    # falling series: EMA200 above price -> cash
    reg = strategy.daily_regime(h4_bars(300, growth=-0.01))
    assert reg is not None and not reg["want_long"], "steady fall -> cash"
    # insufficient history -> None (no live signal below the warm-up floor)
    assert strategy.daily_regime(h4_bars(150)) is None, "too few bars"
    assert strategy.daily_regime([]) is None, "no bars"
    # EMA parity with the backtest's incremental ema200_filter seeding:
    # simulate_daily seeds EMA200 with the FIRST close, k = 2/(200+1)
    bars = h4_bars(300, growth=0.005)
    closes = [b["close"] for b in bars]
    prev = None
    for c in closes:
        prev = c if prev is None else c * (2.0 / 201) + prev * (1 - 2.0 / 201)
    assert abs(prev - strategy.ema(closes, 200)[-1]) < 1e-9, "EMA seeding parity"
    reg = strategy.daily_regime(bars)
    assert reg["want_long"] == (closes[-1] > prev), "want_long = close > EMA200"
    # the regime reports the last CLOSED day
    from datetime import datetime, timezone
    assert reg["last_day"] == datetime.fromtimestamp(
        bars[-1]["ts"], tz=timezone.utc).date().isoformat()
    # steady rise: one single regime stretch since the first bar
    assert reg["days_in_regime"] == len(bars), reg
    assert reg["prev_regime_days"] == 0, reg
    assert reg["regime_since"] == datetime.fromtimestamp(
        bars[0]["ts"], tz=timezone.utc).date().isoformat()
    # short-term market state for the leveraged advice: EMA50 + momentum
    assert reg["above_ema50"] is True, reg
    assert abs(reg["mom_7d_pct"]
               - (closes[-1] / closes[-8] - 1) * 100) < 0.01, reg
    assert abs(reg["mom_30d_pct"]
               - (closes[-1] / closes[-31] - 1) * 100) < 0.01, reg
    # a fresh flip: age, previous stretch length and start date
    flip = [{"ts": i * 86400, "open": 100.0, "high": 100.0, "low": 100.0,
             "close": 100.0} for i in range(300)]
    for k in range(5):
        flip.append({"ts": (300 + k) * 86400, "open": 100.0, "high": 111.0,
                     "low": 100.0, "close": 110.0})
    reg2 = strategy.daily_regime(flip)
    assert reg2 is not None and reg2["want_long"], "110 above the warming EMA"
    assert reg2["days_in_regime"] == 5, reg2
    assert reg2["prev_regime_days"] == 300, reg2
    assert reg2["regime_since"] == datetime.fromtimestamp(
        300 * 86400, tz=timezone.utc).date().isoformat(), reg2
    return "daily_regime (EMA200 filter, backtest parity, regime age)"


def check_to_d1():
    # 3 days of 1h bars: 2 complete UTC days, the 3rd partial
    bars = h1_bars(24 * 2 + 5)  # 53 hours
    d1 = strategy.to_d1(bars)
    assert len(d1) == 2, d1
    assert d1[0]["ts"] == 0 and d1[1]["ts"] == 86400
    assert d1[0]["open"] == bars[0]["open"], "day open = first hour open"
    assert d1[0]["close"] == bars[23]["close"], "day close = last hour close"
    assert d1[0]["high"] == max(b["high"] for b in bars[0:24])
    assert d1[0]["low"] == min(b["low"] for b in bars[0:24])
    # a day with one missing hour never yields a bar
    gapped = h1_bars(48)
    del gapped[30]  # hole in day 2
    assert len(strategy.to_d1(gapped)) == 1, "incomplete day dropped"
    return "to_d1 aggregation (UTC days, 24 h only)"


def main() -> int:
    checks = [
        check_ema,
        check_atr,
        check_to_h4,
        check_h4_trend,
        check_analyze_signal,
        check_analyze_counterexamples,
        check_reconstruct_exit,
        check_daily_regime,
        check_to_d1,
    ]
    names = []
    for fn in checks:
        names.append(fn())
    print(f"{len(names)}/{len(checks)} PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
