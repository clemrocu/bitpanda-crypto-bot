"""Local checks for the backtest engine: spot swing H4 (multi-day holds)
and the daily-timeframe regime strategies (long-only spot).

Run from anywhere: `python3 apps/worker/tests/test_backtest.py`.
Stubs the third-party imports the worker has but the sandbox lacks, then
hand-checks the engine on fully controlled synthetic scenarios:
  1. Spot mode arithmetic unchanged (fees both sides, time exit).
  2. Daily sma200_filter: warm-up + round trip hand-checked.
  3. Daily cross50_200: golden cross entry, death cross exit.
  4. Daily donchian55_20: breakout entry, channel exit.
  5. Fusion candle parsing: closed days only, midnight anchoring.
  6. daily_parity: Fusion vs Yahoo agreement (closes, EMA200, flags).
Exit 0 + "N/N PASS" when every check holds.
"""

import os
import sys
import types

for name in ("mistralai", "structlog", "httpx"):
    if name not in sys.modules:
        try:
            __import__(name)
        except ImportError:
            sys.modules[name] = types.ModuleType(name)
_mistral = sys.modules["mistralai"]
if not hasattr(_mistral, "workflows"):
    _mistral.workflows = types.SimpleNamespace(
        activity=lambda **kw: (lambda fn: fn))
_structlog = sys.modules["structlog"]
if not hasattr(_structlog, "get_logger"):
    _structlog.get_logger = lambda name: None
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

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "src"))

from worker import strategy  # noqa: E402
from worker.config import SessionConfig  # noqa: E402
from worker import backtest  # noqa: E402
from worker import fusion  # noqa: E402

config = SessionConfig()
H4 = 4 * 3600
DAY = 86400


def h4_bars(n: int, price: float = 100.0, growth: float = 0.004) -> list[dict]:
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


def _engineer_pullback(bars: list[dict]) -> None:
    for _ in range(3):
        closes = [b["close"] for b in bars]
        e20 = strategy.ema(closes, 20)[-1]
        a = strategy.atr(bars, config.atr_period) or (e20 * 0.008)
        pre, dip, res = bars[-3], bars[-2], bars[-1]
        dip["high"] = pre["close"] * 1.001
        dip["low"] = e20 - 1.2 * a
        dip["close"] = e20 - 0.2 * a
        dip["open"] = pre["close"]
        res["open"] = dip["close"]
        res["low"] = dip["low"]
        res["close"] = e20 + 2.5 * a
        res["high"] = res["close"] + 0.2 * a


def _flat_continuation(entry: float, from_ts: int, n: int,
                       final_close: float | None = None) -> list[dict]:
    out = []
    for j in range(n):
        close = entry
        if final_close is not None and j == n - 1:
            close = final_close
        out.append({"ts": from_ts + j * H4, "open": entry, "high": close,
                    "low": entry, "close": close})
    return out


def _signal_scenario(final_close: float | None = None):
    """230 rising H4 bars + engineered pullback (entry at bar 229 close),
    plus a flat 21-day continuation whose last bar closes at ``final_close``.
    Returns (bars, entry, pdc): pdc = close of bar 227, the last bar of the
    day BEFORE the entry bar."""
    bars = h4_bars(230)
    _engineer_pullback(bars)
    entry = bars[-1]["close"]
    entry_ts = bars[-1]["ts"]
    n_bars = (1424 - 920) // 4 + 1
    bars += _flat_continuation(entry, entry_ts + H4, n_bars,
                               final_close=final_close)
    return bars, entry, bars[227]["close"]


def check_spot_unchanged_first_trade():
    _e = _signal_scenario()[1]
    bars, entry, _pdc = _signal_scenario(final_close=_e * 1.02)
    res = backtest.simulate(bars, config, fee_side=0.01, tp_r=3.0)
    t = res["trade_log"][0]
    assert t["reason"] == "time", t
    expected = ((1.02 / 1.01) * (1 - 0.01) - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    return "spot mode arithmetic unchanged (fees both sides)"


# ------------------------------------------------------------------
# daily-timeframe regime strategies (long-only spot)
# ------------------------------------------------------------------
def _day_bars(n: int, price: float) -> list[dict]:
    return [{"ts": d * DAY, "open": price, "high": price, "low": price,
             "close": price} for d in range(n)]


def _day(i: int, price: float) -> dict:
    return {"ts": i * DAY, "open": price, "high": price, "low": price,
            "close": price}


def check_daily_sma200_filter():
    # flat series never trades (strict close > SMA)
    res_flat = backtest.simulate_daily(_day_bars(300, 100.0), config,
                                       mode="sma200_filter")
    assert res_flat["trades"] == 0, res_flat
    bars = _day_bars(200, 100.0)
    bars.append(_day(200, 110.0))   # close > SMA200 (100.55) -> enter at 110
    bars.append(_day(201, 100.0))   # close < SMA200 (100.05) -> exit at 100
    res = backtest.simulate_daily(bars, config, mode="sma200_filter")
    assert res["trades"] == 1, res
    t = res["trade_log"][0]
    expected = ((100.0 / 110.0) * (0.99 / 1.01) - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    assert t["days"] == 1, t
    return "daily sma200_filter: warm-up + round trip hand-checked"


def check_daily_cross50_200():
    bars = _day_bars(200, 100.0)
    bars.append(_day(200, 200.0))  # SMA50 102 > SMA200 100.5 -> enter at 200
    for k in range(11):
        bars.append(_day(201 + k, 90.0))  # SMA50 <= SMA200 at k=10 -> exit
    res = backtest.simulate_daily(bars, config, mode="cross50_200")
    assert res["trades"] == 1, res
    t = res["trade_log"][0]
    expected = ((90.0 / 200.0) * (0.99 / 1.01) - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    assert t["days"] == 10, t
    return "daily cross50_200: golden cross entry, death cross exit"


def check_daily_donchian():
    bars = _day_bars(60, 100.0)
    bars.append(_day(60, 110.0))  # close above the prior 55-day high -> enter
    bars.append(_day(61, 95.0))   # close below the prior 20-day low -> exit
    res = backtest.simulate_daily(bars, config, mode="donchian55_20")
    assert res["trades"] == 1, res
    t = res["trade_log"][0]
    expected = ((95.0 / 110.0) * (0.99 / 1.01) - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    assert t["days"] == 1, t
    return "daily donchian55_20: breakout entry, channel exit"


def check_fusion_parse():
    payload = [
        {"timestamp": 86400 * 3, "open": 100.0, "high": 101.0, "low": 99.0,
         "close": 100.5, "volume": 1.0},
        {"timestamp": 86400 * 2, "open": 99.0, "high": 100.0, "low": 98.0,
         "close": 99.5, "volume": 2.0},
        {"timestamp": "oops", "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0},
        {"timestamp": 86400 * 5, "open": None, "high": 1.0, "low": 1.0,
         "close": 1.0},
    ]
    bars = fusion.parse_candles(payload)
    assert [b["ts"] for b in bars] == [86400 * 2, 86400 * 3], \
        "oldest first, invalid rows dropped"
    assert fusion.parse_candles({"not": "a list"}) == []
    # closed days only, same convention as the Yahoo 1h aggregation
    partial = dict(bars[-1], ts=86400 * 9)
    closed = fusion.closed_daily(bars + [partial], 86400 * 9 + 3600.0)
    assert [b["ts"] for b in closed] == [86400 * 2, 86400 * 3], \
        "partial day dropped"
    assert fusion.anchored_utc_midnight(bars), "midnight-anchored bars"
    off = [dict(bars[0], ts=bars[0]["ts"] + 13 * 3600)]
    assert not fusion.anchored_utc_midnight(off), "off-anchor detected"
    return "fusion parse_candles/closed_daily/anchoring"


def check_daily_parity():
    yahoo = _day_bars(260, 100.0)
    # identical series: zero deviation, flags agree everywhere
    res = backtest.daily_parity(yahoo, yahoo)
    assert res["common_days"] == 260 and res["close_diff_max_pct"] == 0.0, res
    assert res["want_flag_mismatches"] == 0, res
    assert res["fusion_anchored_utc_midnight"] is True, res
    # +1 % on every Fusion close: measured, flags still agree (far from EMA)
    shifted = [dict(b, close=b["close"] * 1.01) for b in yahoo]
    res2 = backtest.daily_parity(yahoo, shifted)
    assert abs(res2["close_diff_max_pct"] - 1.0) < 0.001, res2
    assert res2["want_flag_mismatches"] == 0, res2
    # razor-thin divergence right at the EMA200 boundary: flags disagree,
    # the mismatch is visible instead of silently flipping the signal
    ya = _day_bars(260, 100.0)
    fu = _day_bars(260, 100.0)
    ya[-1]["close"], ya[-2]["close"] = 100.5, 100.4
    fu[-1]["close"], fu[-2]["close"] = 99.5, 99.6
    res3 = backtest.daily_parity(ya, fu)
    assert res3["want_flag_mismatches"] >= 1, res3
    assert res3["want_long_yahoo"] is True and res3["want_long_fusion"] is False
    # disjoint windows -> explicit error, never a silent empty comparison
    moved = [dict(b, ts=b["ts"] + 10 * 86400) for b in yahoo[:5]]
    assert "error" in backtest.daily_parity(yahoo[:5], moved), "disjoint"
    return "daily_parity (fusion vs yahoo agreement)"


def main() -> int:
    checks = [
        check_spot_unchanged_first_trade,
        check_daily_sma200_filter,
        check_daily_cross50_200,
        check_daily_donchian,
        check_fusion_parse,
        check_daily_parity,
    ]
    names = []
    for fn in checks:
        names.append(fn())
    print(f"{len(names)}/{len(checks)} PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
