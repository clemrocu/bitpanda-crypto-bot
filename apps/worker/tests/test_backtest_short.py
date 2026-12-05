"""Local checks for the Trend-Filtered Breakdown short engine (BTC1S).

Run from anywhere: `python3 apps/worker/tests/test_backtest_short.py`.
Stubs the third-party imports the worker has but the sandbox lacks, then
hand-checks the pre-registered engine on fully controlled synthetic
scenarios (all money math re-derived independently in this file):
  1. No trade when the daily close is above EMA200 (regime gate).
  2. Immediate entry (volume 1.2x-3.0x): TP1 -5 % + TP2 clamped -8 %,
     exact NAV chain, fees and sizing hand-checked.
  3. Retest entry (1.0x-1.2x): window wick trigger, wick journal.
  4. Climax entry (> 3.0x): pullback zone trigger, capped structural stop.
  5. Breakeven leg-2 stop after TP1 (+1.5 %).
  6. Catastrophe wick stop (min 3.5 %, cap 4.0 %).
  7. Night accrual at 00:00 UTC + the 8-night time exit (exact chain).
  8. Bullish RSI divergence leg-2 exit after -6 %.
  9. TP2 extension to -12 % on a -10 % wick break with 2x volume.
 10. _daily_arrays: support tested twice, 26-week low, daily ATR.
 11. Sliding breakeven mapping and 2 %-risk sizing.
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

from worker import backtest  # noqa: E402
from worker.config import SessionConfig  # noqa: E402

config = SessionConfig()
H4 = 14400
DAY = 86400
N_NOTIONAL = round(0.02 * 95.0 / 0.053, 2)   # 35.85: 2 % risk / 5.3 % worst


# ------------------------------------------------------------------
# synthetic market builders
# ------------------------------------------------------------------
def day_bar(k: int, p: float) -> dict:
    return {"ts": k * DAY, "open": p, "high": p * 1.002, "low": p * 0.99,
            "close": p}


def scene() -> tuple[list[dict], list[dict]]:
    """300 daily bars (260-day decline then a gentle 40-day decline that
    matches the H4 drift) + 240 H4 bars over the last 40 days: a balanced
    zigzag around p*1.01 with a -0.05 %/bar drift, volume 100."""
    d1 = []
    p = 100.0
    for k in range(260):
        d1.append(day_bar(k, p))
        p *= 0.998
    for k in range(260, 300):
        d1.append(day_bar(k, p))
        p *= 0.997
    h4 = []
    price = d1[260]["close"] * 1.01
    moves = (0.005, -0.005, 0.004, -0.004, 0.003, -0.003)
    for k in range(240):
        c = price * (1 + moves[k % 6]) * 0.9995
        h4.append({"ts": (260 + k // 6) * DAY + (k % 6) * H4,
                   "open": price, "high": max(price, c) * 1.001,
                   "low": min(price, c) * 0.999, "close": c,
                   "volume": 100.0})
        price = c
    return d1, h4


def set_bar(h4: list[dict], i: int, close: float, vol: float,
            low: float | None = None, high: float | None = None,
            open_: float | None = None) -> None:
    b = h4[i]
    if open_ is not None:
        b["open"] = open_
    elif i and "close" in h4[i - 1]:
        b["open"] = h4[i - 1]["close"]
    b["close"] = close
    b["low"] = low if low is not None else min(b["open"], close) * 0.999
    b["high"] = high if high is not None else max(b["open"], close) * 1.001
    b["volume"] = vol


def support(d1: list[dict]) -> float:
    """S as the engine computes it at bars of day 299 before its close:
    the rolling 10-day low of closed days, i.e. day 298's low."""
    return min(b["low"] for b in d1[289:299])


def p_ds_of(h4: list[dict]) -> float:
    """Day-start price for entries during day 299: the close of the last
    bar that closed at 00:00 UTC (day 298, m=5 = index 233)."""
    return h4[233]["close"]


def wilder_rsi(closes: list[float], period: int = 14) -> float | None:
    """Independent Wilder RSI for cross-checks (same seeding as engine)."""
    if len(closes) < period + 1:
        return None
    gains = [max(closes[i] - closes[i - 1], 0.0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0.0) for i in range(1, len(closes))]
    g = sum(gains[:period]) / period
    l = sum(losses[:period]) / period
    if l <= 0:
        return 100.0
    rsi = 100.0 - 100.0 / (1.0 + g / l)
    for i in range(period, len(gains)):
        g = (g * (period - 1) + gains[i]) / period
        l = (l * (period - 1) + losses[i]) / period
        rsi = 100.0 if l <= 0 else 100.0 - 100.0 / (1.0 + g / l)
    return rsi


def nav_factor(e: float, p_ds0: float, night_closes: list[float],
               price: float) -> float:
    """Independent BTC1S NAV factor: -1x daily replication reset at 00:00
    UTC, 0.1 % night fee, normalized to 1.0 at entry."""
    f = 1.0 / (2.0 - e / p_ds0)
    cur = p_ds0
    for c in night_closes:
        f *= (2.0 - c / cur) * (1.0 - 0.001)
        cur = c
    return f * (2.0 - price / cur)


def assert_rsi_band(h4: list[dict], i: int, lo: float, hi: float) -> float:
    rsi = wilder_rsi([b["close"] for b in h4[: i + 1]])
    assert rsi is not None and lo <= rsi <= hi, \
        f"bar {i}: RSI {rsi} outside [{lo}, {hi}] - retune the scenario"
    return rsi


def extend_days(h4: list[dict], n_days: int, start_day: int = 300,
                drift: float = -0.0005, vol: float = 100.0) -> None:
    """Append n_days of gently drifting H4 bars (6 per day)."""
    price = h4[-1]["close"]
    ts = start_day * DAY
    for _ in range(n_days * 6):
        c = price * (1 + drift)
        h4.append({"ts": ts, "open": price, "high": max(price, c) * 1.0005,
                   "low": min(price, c) * 0.9995, "close": c,
                   "volume": vol})
        price = c
        ts += H4


# ------------------------------------------------------------------
# checks
# ------------------------------------------------------------------
def check_regime_blocks_above_ema200():
    d1 = []
    p = 100.0
    for k in range(300):           # steady rise: close ABOVE EMA200
        d1.append(day_bar(k, p))
        p *= 1.003
    _d, h4 = scene()
    set_bar(h4, 234, support(_d) * 0.95, 200.0)   # would-be breakdown bar
    res = backtest.simulate_short_breakdown(h4, d1, config)
    assert res["trades"] == 0, res["trade_log"]
    assert res["diagnostics"]["regime_bars"] == 0, res["diagnostics"]
    assert res["diagnostics"]["breakdown_bars"] == 0, res["diagnostics"]
    return "regime gate: no short while the daily close > EMA200"


def check_immediate_entry_tp1_tp2():
    d1, h4 = scene()
    s = support(d1)
    e = s * 0.9985
    assert_rsi_band(h4, 233, 30.0, 60.0)      # warm-up bars are balanced
    set_bar(h4, 234, e, 200.0)               # 2.0x volume -> immediate
    assert_rsi_band(h4, 234, 28.0, 45.0)
    set_bar(h4, 235, e * 0.947, 100.0, low=e * 0.945)   # TP1 wick
    set_bar(h4, 236, e * 0.918, 100.0, low=e * 0.915)  # TP2 wick
    res = backtest.simulate_short_breakdown(h4, d1, config)
    assert res["trades"] == 1, res
    t = res["trade_log"][0]
    assert t["mode"] == "immediate" and t["entry"] == round(e, 2), t
    assert t["notional_eur"] == N_NOTIONAL, t
    assert t["cat"] == round(e * 1.035, 2), t       # ATR small -> 3.5 %
    assert t["tp1"] == round(e * 0.95, 2) and t["tp2"] == round(e * 0.92, 2), t
    assert t["nights"] == 0 and t["legs"]["leg1"]["reason"] == "tp1" \
        and t["legs"]["leg2"]["reason"] == "tp2", t
    pd0 = p_ds_of(h4)
    f_tp1 = nav_factor(e, pd0, [], e * 0.95)
    f_tp2 = nav_factor(e, pd0, [], e * 0.92)
    expected = N_NOTIONAL * (0.5 * f_tp1 * 0.99 + 0.5 * f_tp2 * 0.99) \
        - N_NOTIONAL
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    assert res["total_pnl_eur"] == t["pnl_eur"], res
    return "immediate entry: TP1/TP2 NAV chain + fees + sizing hand-checked"


def check_retest_entry():
    d1, h4 = scene()
    s = support(d1)
    set_bar(h4, 234, s * 0.9985, 110.0)       # 1.1x volume -> retest window
    assert_rsi_band(h4, 234, 28.0, 45.0)
    # trigger bar: wick back into the band, close under S, RSI <= 48
    set_bar(h4, 235, s * 0.985, 100.0, low=s * 0.983, high=s * 1.0)
    set_bar(h4, 236, s * 0.985 * 0.947, 100.0, low=s * 0.985 * 0.945)
    set_bar(h4, 237, s * 0.985 * 0.918, 100.0, low=s * 0.985 * 0.915)
    res = backtest.simulate_short_breakdown(h4, d1, config)
    assert res["trades"] == 1, res
    t = res["trade_log"][0]
    e = s * 0.985
    assert t["mode"] == "retest" and t["entry"] == round(e, 2), t
    assert t["wick_frac"] is not None and t["wick_frac"] < 0.4, t
    assert res["diagnostics"]["retest_triggers"] == 1, res["diagnostics"]
    assert res["diagnostics"]["retest_wick_below_40pct"] == 1, res["diagnostics"]
    pd0 = p_ds_of(h4)
    f_tp1 = nav_factor(e, pd0, [], e * 0.95)
    f_tp2 = nav_factor(e, pd0, [], e * 0.92)
    expected = N_NOTIONAL * (0.5 * f_tp1 * 0.99 + 0.5 * f_tp2 * 0.99) \
        - N_NOTIONAL
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "retest entry: window wick trigger + wick journal"


def check_retest_cancelled_by_close_above_support():
    d1, h4 = scene()
    s = support(d1)
    set_bar(h4, 234, s * 0.9985, 110.0)       # 1.1x -> retest window
    set_bar(h4, 235, s * 1.01, 100.0)         # close above S*1.005: cancel
    res = backtest.simulate_short_breakdown(h4, d1, config)
    assert res["trades"] == 0, res["trade_log"]
    assert res["diagnostics"]["retest_cancelled"] == 1, res["diagnostics"]
    return "retest window: cancelled by a close above S*1.005"


def check_climax_entry_and_structure_stop():
    d1, h4 = scene()
    s = support(d1)
    p298 = d1[298]["close"]
    set_bar(h4, 234, s * 0.9985, 350.0)       # 3.5x volume -> climax
    assert_rsi_band(h4, 234, 28.0, 45.0)
    set_bar(h4, 235, p298 * 0.99, 90.0)       # age 1: bounce, no trigger yet
    set_bar(h4, 236, p298 * 0.989, 90.0, high=p298 * 0.997)  # red bar in zone
    assert_rsi_band(h4, 236, 30.0, 48.0)
    set_bar(h4, 237, p298 * 1.015, 100.0, high=p298 * 1.016)  # stop run-up
    res = backtest.simulate_short_breakdown(h4, d1, config)
    assert res["trades"] == 1, res
    t = res["trade_log"][0]
    e = p298 * 0.989
    assert t["mode"] == "climax" and t["entry"] == round(e, 2), t
    assert res["diagnostics"]["climax_triggers"] == 1, res["diagnostics"]
    # structural stop: min(pullback high * 1.005, entry * 1.03)
    pull_high = max(h4[235]["high"], h4[236]["high"], h4[234]["high"])
    assert t["legs"]["leg1"]["reason"] == "structure", t
    assert t["legs"]["leg2"]["reason"] == "structure", t
    pd0 = p_ds_of(h4)
    stop = min(pull_high * 1.005, e * 1.03)
    f_exit = nav_factor(e, pd0, [], h4[237]["close"])
    expected = N_NOTIONAL * f_exit * 0.99 - N_NOTIONAL
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    assert h4[237]["close"] > stop, "scenario must exit via structure"
    return "climax entry: pullback zone trigger + capped structural stop"


def check_breakeven_after_tp1():
    d1, h4 = scene()
    s = support(d1)
    e = s * 0.9985
    set_bar(h4, 234, e, 200.0)
    set_bar(h4, 235, e * 0.947, 100.0, low=e * 0.945)     # TP1
    set_bar(h4, 236, e * 1.02, 100.0)                    # close > +1.5 %
    res = backtest.simulate_short_breakdown(h4, d1, config)
    t = res["trade_log"][0]
    assert t["legs"]["leg1"]["reason"] == "tp1", t
    assert t["legs"]["leg2"]["reason"] == "breakeven", t
    pd0 = p_ds_of(h4)
    f_tp1 = nav_factor(e, pd0, [], e * 0.95)
    f_be = nav_factor(e, pd0, [], e * 1.02)
    expected = N_NOTIONAL * (0.5 * f_tp1 * 0.99 + 0.5 * f_be * 0.99) \
        - N_NOTIONAL
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "sliding breakeven: leg 2 stopped at +1.5 % after TP1"


def check_catastrophe_wick_stop():
    d1, h4 = scene()
    s = support(d1)
    e = s * 0.9985
    set_bar(h4, 234, e, 200.0)
    set_bar(h4, 235, e * 1.02, 100.0, high=e * 1.04, low=e * 0.999)
    res = backtest.simulate_short_breakdown(h4, d1, config)
    t = res["trade_log"][0]
    assert t["cat"] == round(e * 1.035, 2), t
    assert t["legs"]["leg1"]["reason"] == "catastrophe", t
    assert t["legs"]["leg2"]["reason"] == "catastrophe", t
    pd0 = p_ds_of(h4)
    f_exit = nav_factor(e, pd0, [], e * 1.035)
    expected = N_NOTIONAL * f_exit * 0.99 - N_NOTIONAL
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "catastrophe wick stop: both legs out at +3.5 %"


def check_nights_and_time_exit():
    d1, h4 = scene()
    s = support(d1)
    e = s * 0.9985
    set_bar(h4, 234, e, 200.0)
    for i in range(235, 240):               # gentle drift, stays under S*1.005
        set_bar(h4, i, e * (0.999 ** (i - 234)), 100.0)
    extend_days(h4, 8, drift=-0.0005)        # days 300..307, gentle drift
    res = backtest.simulate_short_breakdown(h4, d1, config)
    assert res["trades"] == 1, res
    t = res["trade_log"][0]
    assert t["nights"] == 8, t
    assert t["legs"]["leg1"]["reason"] == "time", t
    assert t["legs"]["leg2"]["reason"] == "time", t
    # exact chain: the 8 midnight closes are the m=5 bars of days 299..306;
    # the engine exits AT the 8th reset (bar 281 close), having held the 8th night
    midnights = [h4[i]["close"] for i in range(239, 240 + 6 * 7, 6)][:8]
    assert len(midnights) == 8, midnights
    pd0 = p_ds_of(h4)
    f_exit = nav_factor(e, pd0, midnights, h4[281]["close"])
    expected = N_NOTIONAL * f_exit * 0.99 - N_NOTIONAL
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "nights: 8 x 0.1 % accrued at 00:00 UTC, time exit exact"


def check_rsi_divergence_exit():
    d1, h4 = scene()
    s = support(d1)
    e = s * 0.9985
    set_bar(h4, 234, e, 200.0)
    set_bar(h4, 235, e * 0.947, 100.0, low=e * 0.945)      # TP1, RSI crushed
    set_bar(h4, 236, e * 0.930, 100.0, low=e * 0.933)     # prior 12-bar low
    set_bar(h4, 237, e * 0.942, 100.0)                    # bounce
    set_bar(h4, 238, e * 0.945, 100.0)                    # bounce
    set_bar(h4, 239, e * 0.929, 100.0)                    # new low, higher RSI
    rsi_236 = wilder_rsi([b["close"] for b in h4[:237]])
    rsi_239 = wilder_rsi([b["close"] for b in h4[:240]])
    assert rsi_239 > rsi_236, (rsi_236, rsi_239)
    res = backtest.simulate_short_breakdown(h4, d1, config)
    t = res["trade_log"][0]
    assert t["legs"]["leg1"]["reason"] == "tp1", t
    assert t["legs"]["leg2"]["reason"] == "divergence", t
    assert t["nights"] == 1, t            # bar 239 closes at 00:00 UTC
    pd0 = p_ds_of(h4)
    f_tp1 = nav_factor(e, pd0, [], e * 0.95)
    f_div = nav_factor(e, pd0, [h4[239]["close"]], h4[239]["close"])
    expected = N_NOTIONAL * (0.5 * f_tp1 * 0.99 + 0.5 * f_div * 0.99) \
        - N_NOTIONAL
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "RSI divergence: leg 2 out on a higher-RSI closing low past -6 %"


def check_tp2_extension():
    d1, h4 = scene()
    s = support(d1)
    e = s * 0.9985
    set_bar(h4, 234, e, 200.0)
    set_bar(h4, 235, e * 0.947, 100.0, low=e * 0.945)      # TP1
    set_bar(h4, 236, e * 0.956, 100.0)                    # bounce
    set_bar(h4, 237, e * 0.965, 100.0)                    # bounce
    # wick through -10 % with 2.5x volume and a non-extreme RSI
    set_bar(h4, 238, e * 0.966, 250.0, low=e * 0.895)
    set_bar(h4, 239, e * 0.885, 100.0, low=e * 0.875)     # reaches -12 %
    assert wilder_rsi([b["close"] for b in h4[:239]]) > 25.0, \
        "scenario needs RSI > 25 on the extension bar - retune"
    res = backtest.simulate_short_breakdown(h4, d1, config)
    t = res["trade_log"][0]
    assert t["legs"]["leg2"]["reason"] == "tp2_ext", t
    assert t["legs"]["leg2"]["price"] == round(e * 0.88, 2), t
    assert t["nights"] == 0, t   # wick exit on the midnight bar: no fee due
    pd0 = p_ds_of(h4)
    f_tp1 = nav_factor(e, pd0, [], e * 0.95)
    f_ext = nav_factor(e, pd0, [], e * 0.88)
    expected = N_NOTIONAL * (0.5 * f_tp1 * 0.99 + 0.5 * f_ext * 0.99) \
        - N_NOTIONAL
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "TP2 extension: -10 % wick break with 2x volume moves TP2 to -12 %"


def check_daily_arrays_touches_and_sw():
    # flat lows shared by several days -> S touched at least twice
    d1 = [day_bar(k, 100.0) for k in range(200)]
    arr = backtest._daily_arrays(d1, backtest.ShortSpec())
    assert arr["roll10"][-1] == 99.0, arr["roll10"][-1]
    assert arr["touches"][-1] >= 2, arr["touches"][-1]
    assert arr["sw"][-1] == 99.0, arr["sw"][-1]
    assert arr["atr14"][-1] > 0, arr["atr14"][-1]
    # one deep isolated low -> a single touch (structure not confirmed)
    d2 = [day_bar(k, 100.0) for k in range(200)]
    d2[199]["low"] = 90.0
    arr2 = backtest._daily_arrays(d2, backtest.ShortSpec())
    assert arr2["roll10"][-1] == 90.0
    assert arr2["touches"][-1] == 1, arr2["touches"][-1]
    # the 26-week low 3 % under the support -> the potential gate bites
    d3 = [day_bar(k, 100.0) for k in range(200)]
    for k in range(100, 130):        # an old bottom at 97
        d3[k]["low"] = 97.0
    arr3 = backtest._daily_arrays(d3, backtest.ShortSpec())
    s3, sw3 = arr3["roll10"][-1], arr3["sw"][-1]
    assert sw3 == 97.0 and (s3 - sw3) / s3 < 0.06, (s3, sw3)
    return "_daily_arrays: touches, 26-week low, daily ATR"


def check_be_mapping_and_sizing():
    sp = backtest.ShortSpec()
    assert backtest._be_frac(0, sp) == 0.015
    assert backtest._be_frac(5, sp) == 0.015
    assert backtest._be_frac(6, sp) == 0.016
    assert backtest._be_frac(7, sp) == 0.017
    assert backtest._be_frac(8, sp) == 0.018
    assert backtest._be_frac(9, sp) == 0.018
    assert N_NOTIONAL == 35.85, N_NOTIONAL   # 2 % risk / 5.3 % worst loss
    return "breakeven mapping + 2 %-risk sizing"


def main() -> int:
    checks = [
        check_regime_blocks_above_ema200,
        check_immediate_entry_tp1_tp2,
        check_retest_entry,
        check_retest_cancelled_by_close_above_support,
        check_climax_entry_and_structure_stop,
        check_breakeven_after_tp1,
        check_catastrophe_wick_stop,
        check_nights_and_time_exit,
        check_rsi_divergence_exit,
        check_tp2_extension,
        check_daily_arrays_touches_and_sw,
        check_be_mapping_and_sizing,
    ]
    names = []
    for fn in checks:
        names.append(fn())
    print(f"{len(names)}/{len(checks)} PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
