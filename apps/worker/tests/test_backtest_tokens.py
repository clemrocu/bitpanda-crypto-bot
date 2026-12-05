"""Local checks for the leveraged-token (BTC2L / BTC1S) backtest extension.

Run from anywhere: `python3 apps/worker/tests/test_backtest_tokens.py`.
Stubs the third-party imports the worker has but the sandbox lacks, then
hand-checks the token NAV model on fully controlled synthetic scenarios:
  1. 2L long trade, 21-day time exit, flat underlying + one +2 % final day
     -> expected NAV = (1 - day_fee)^nights * (1 + 2*0.02) * (1 - exit_fee).
  2. 2L long trade stopped the next bar on a gap (same UTC day) -> no
     nightly fee: NAV = (1 + 2*(-0.10)) * (1 - exit_fee).
  3. bearish mirror signal fires on the mirrored fixture (and the long
     signal does not), stop above entry.
  4. 1S short trade, 21-day time exit, flat underlying + one -2 % final day
     -> expected NAV = (1 - day_fee)^nights * (1 + 0.02) * (1 - exit_fee).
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

config = SessionConfig()
H4 = 4 * 3600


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


def _engineer_rally(bars: list[dict]) -> None:
    """Mirror of _engineer_pullback for the short side."""
    for _ in range(3):
        closes = [b["close"] for b in bars]
        e20 = strategy.ema(closes, 20)[-1]
        a = strategy.atr(bars, config.atr_period) or (e20 * 0.008)
        pre, rally, rej = bars[-3], bars[-2], bars[-1]
        rally["low"] = pre["close"] * 0.999
        rally["high"] = e20 + 1.2 * a
        rally["close"] = e20 + 0.2 * a
        rally["open"] = pre["close"]
        rej["open"] = rally["close"]
        rej["high"] = rally["high"]
        rej["close"] = e20 - 2.5 * a
        rej["low"] = rej["close"] - 0.2 * a


def _flat_continuation(entry: float, from_ts: int, n: int,
                       final_close: float | None = None) -> list[dict]:
    """n flat H4 bars at `entry`; the last bar closes at `final_close`."""
    out = []
    for j in range(n):
        close = entry
        if final_close is not None and j == n - 1:
            close = final_close
        out.append({"ts": from_ts + j * H4, "open": entry, "high": close,
                    "low": entry, "close": close})
    return out


def check_2l_time_exit():
    bars = h4_bars(230)
    _engineer_pullback(bars)
    entry = bars[-1]["close"]
    entry_ts = bars[-1]["ts"]
    # exit at the first bar past 21 days: ts > 916h + 504h -> 1424h (index 356)
    n_bars = (1424 - 920) // 4 + 1
    bars += _flat_continuation(entry, entry_ts + H4, n_bars, final_close=entry * 1.02)
    res = backtest.simulate(bars, config, fee_side=0.01, tp_r=3.0,
                            token="2L", day_fee=0.002, exit_fee=0.01)
    assert res["trades"] >= 1, "expected at least the time-exit trade"
    t = res["trade_log"][0]
    assert t["reason"] == "time", t
    assert t["bars_held"] == 127, t
    nights = 21
    expected = ((1 - 0.002) ** nights * (1 + 2 * 0.02) * (1 - 0.01) - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    return "2L time exit: nightly fees + 2x final day, hand-checked NAV"


def check_2l_gap_stop_same_day():
    bars = h4_bars(230)
    _engineer_pullback(bars)
    entry = bars[-1]["close"]
    bars.append({"ts": bars[-1]["ts"] + H4, "open": entry * 0.90,
                 "high": entry * 0.90, "low": entry * 0.90,
                 "close": entry * 0.90})
    res = backtest.simulate(bars, config, fee_side=0.01, tp_r=3.0,
                            token="2L", day_fee=0.002, exit_fee=0.01)
    t = res["trade_log"][0]
    assert t["reason"] == "stop", t
    expected = ((1 + 2 * -0.10) * (1 - 0.01) - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    return "2L gap stop the next bar, same UTC day: no nightly fee"


def check_short_signal():
    bars = h4_bars(230, growth=-0.004)
    _engineer_rally(bars)
    ind = backtest.Indicators(config.atr_period)
    for i, b in enumerate(bars):
        ind.update(b, bars[i - 1]["close"] if i else None)
    assert backtest._signal_at(bars, 229, ind, config) is None, \
        "no long signal in a downtrend"
    sig = backtest._short_signal_at(bars, 229, ind, config)
    assert sig is not None, "mirror rally + rejection -> short signal"
    assert sig["stop"] > sig["entry"], sig
    return "bearish mirror signal fires (long signal stays silent)"


def check_1s_time_exit():
    bars = h4_bars(230, growth=-0.004)
    _engineer_rally(bars)
    entry = bars[-1]["close"]
    entry_ts = bars[-1]["ts"]
    n_bars = (1424 - 920) // 4 + 1
    bars += _flat_continuation(entry, entry_ts + H4, n_bars, final_close=entry * 0.98)
    res = backtest.simulate(bars, config, fee_side=0.01, tp_r=3.0,
                            token="1S", short=True, day_fee=0.001, exit_fee=0.01)
    assert res["trades"] >= 1, "expected at least the time-exit short trade"
    t = res["trade_log"][0]
    assert t["reason"] == "time", t
    assert t["bars_held"] == 127, t
    nights = 21
    expected = ((1 - 0.001) ** nights * (1 + 0.02) * (1 - 0.01) - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    assert t["r"] > 0, "underlying short gained, token lost to fees"
    return "1S time exit: fees eat a winning underlying short"


def check_spot_unchanged_first_trade():
    """Spot mode must behave exactly as before the token extension."""
    bars = h4_bars(230)
    _engineer_pullback(bars)
    entry = bars[-1]["close"]
    entry_ts = bars[-1]["ts"]
    n_bars = (1424 - 920) // 4 + 1
    bars += _flat_continuation(entry, entry_ts + H4, n_bars, final_close=entry * 1.02)
    res = backtest.simulate(bars, config, fee_side=0.01, tp_r=3.0)
    t = res["trade_log"][0]
    assert t["reason"] == "time", t
    # spot: qty bought with 95 EUR incl. 1 % entry friction, 1 % exit friction
    expected = ((1.02 / 1.01) * (1 - 0.01) - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    assert res["token"] is None and res["short"] is False
    return "spot mode arithmetic unchanged (fees both sides)"


def main() -> int:
    checks = [
        check_2l_time_exit,
        check_2l_gap_stop_same_day,
        check_short_signal,
        check_1s_time_exit,
        check_spot_unchanged_first_trade,
    ]
    names = []
    for fn in checks:
        names.append(fn())
    print(f"{len(names)}/{len(checks)} PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
