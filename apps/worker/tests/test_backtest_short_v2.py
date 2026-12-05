"""Local checks for the pre-registered v2 short variant (TFB-A/B, BTC1S).

Run from anywhere: `python3 apps/worker/tests/test_backtest_short_v2.py`.
Same method as test_backtest_short.py: stubs the third-party imports the
worker has but the sandbox lacks, then hand-checks the v2 engine (the
Pine-script rules translated mechanically) on fully controlled synthetic
scenarios, with all money math re-derived independently in this file:
  1. No trade when the daily close is above EMA200 (regime gate).
  2. Mode A entry + clamped TP2 (-10 %), exact NAV chain, 100 % sizing.
  3. Free-space gate: 45-day low within 6 % -> no trade.
  4. Structural stop on close (Mode A).
  5. Catastrophe wick stop (exact chain).
  6. 8-night time exit (exact chain).
  7. Mode B: TP1 wick + profit-lock breakeven exit (leg 2 in gain).
  8. Mode B: TP1 + TP2, exact two-leg chain.
  9. RSI pivot-low bullish divergence exit (>= +6 % latent gain).
 10. EMA50 flat/falling lag semantics.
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
DAY = 86400
H4 = 14400
BUDGET = 95.0          # config.max_notional_eur
H4_START_DAY = 262     # H4 bars cover days 262..319 (348 bars)
TRIG_DAY = 302
TRIG_M = 3


def _bar(ts, open_, high, low, close, vol):
    return {"ts": ts, "open": open_, "high": high, "low": low,
            "close": close, "volume": vol}


def set_bar(h4: list[dict], i: int, close: float, vol: float = 100.0,
            high: float | None = None, low: float | None = None,
            open_: float | None = None) -> None:
    o = open_ if open_ is not None else h4[i - 1]["close"]
    hi = high if high is not None else max(o, close) * 1.0005
    lo = low if low is not None else min(o, close) * 0.9995
    h4[i] = _bar(h4[i]["ts"], o, hi, lo, close, vol)


def scene_d1(dip_low: float = 54.0, warm_rate: float = 0.998) -> list[dict]:
    """Daily bars, days 0..319. Warm decline (100 x warm_rate^d), a deep
    dip on day 260 (close 55, low dip_low), a +0.45 %/day recovery to
    day 296, then a -0.3 %/day sag to day 319."""
    d1 = []
    price = 100.0
    for d in range(320):
        if d == 260:
            close, low = 55.0, dip_low
        elif 261 <= d <= 296:
            close = d1[-1]["close"] * 1.0045
            low = close * 0.996
        elif d > 296:
            close = d1[-1]["close"] * 0.997
            low = close * 0.9975
        else:
            close = 100.0 * warm_rate ** d
            low = close * 0.996
        d1.append({"ts": d * DAY, "open": close * 1.001, "high": close * 1.004,
                   "low": low, "close": close, "volume": 10.0})
    return d1


def scene_h4(d1: list[dict]) -> list[dict]:
    """H4 bars for days 262..319 following the d1 closes: geometric
    interpolation through each day with an up/down zigzag tilt (losses
    slightly larger than gains in the sag so RSI stays in [28;45])."""
    h4 = []
    for d in range(H4_START_DAY, 320):
        start = d1[d - 1]["close"]
        end = d1[d]["close"]
        for m in range(6):
            base = start * (end / start) ** ((m + 1) / 6.0)
            tilt = -0.0040 if m % 2 == 0 else 0.0028
            if d <= 296:                      # recovery: tilt up
                tilt = -0.0028 if m % 2 == 0 else 0.0040
            close = base * (1 + tilt)
            prev = h4[-1]["close"] if h4 else start
            h4.append(_bar(d * DAY + m * H4, prev, max(prev, close) * 1.0005,
                           min(prev, close) * 0.9995, close, 100.0))
    return h4


def trigger(h4: list[dict], d1: list[dict]) -> float:
    """Force the breakdown trigger at day 302 m=3 and return the expected
    support S (lowest low of days 292..301)."""
    s = min(d1[d]["low"] for d in range(TRIG_DAY - 10, TRIG_DAY))
    i = (TRIG_DAY - H4_START_DAY) * 6 + TRIG_M
    set_bar(h4, i, s * 0.9935, 200.0)
    return s


def trig_idx() -> int:
    return (TRIG_DAY - H4_START_DAY) * 6 + TRIG_M


def p_ds_of(h4: list[dict]) -> float:
    """Day-start price at the trigger: the close of the day-301 m=5 bar."""
    return h4[(TRIG_DAY - H4_START_DAY) * 6 - 1]["close"]


def wilder_rsi(closes: list[float], period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        ch = closes[i] - closes[i - 1]
        gains.append(max(ch, 0.0))
        losses.append(max(-ch, 0.0))
    g = sum(gains[:period]) / period
    l = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        g = (g * (period - 1) + gains[i]) / period
        l = (l * (period - 1) + losses[i]) / period
    return 100.0 if l <= 0 else 100.0 - 100.0 / (1.0 + g / l)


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


def one_trade(res: dict) -> dict:
    assert res["trades"] == 1, res
    return res["trade_log"][0]


def check_regime_blocks_above_ema200():
    d1 = scene_d1(warm_rate=0.996)      # warmup far below -> EMA200 low
    h4 = scene_h4(d1)
    s = trigger(h4, d1)
    arr = backtest._daily_arrays_v2(d1, backtest.ShortSpecV2())
    d_ptr = TRIG_DAY - 1
    assert d1[d_ptr]["close"] > arr["ema200"][d_ptr], "retune: EMA200 too high"
    res = backtest.simulate_short_v2(h4, d1, config, "A")
    assert res["trades"] == 0 and res["diagnostics"]["breakdown_bars"] == 0, res
    return "regime gate blocks when close 1D > EMA200"


def check_mode_a_entry_tp2_chain():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    s = trigger(h4, d1)
    e = h4[trig_idx()]["close"]
    major = min(d1[d]["low"] for d in range(TRIG_DAY - 45, TRIG_DAY))
    space = (e - major) / e
    assert space >= 0.06, (space, "retune the scene")
    rsi = wilder_rsi([b["close"] for b in h4[:trig_idx() + 1]])
    assert rsi is not None and 28.0 <= rsi <= 45.0, (rsi, "retune the scene")
    # post-trigger: -0.5 %/bar decline with explicit wicks
    for k in range(1, 30):
        i = trig_idx() + k
        c = e * 0.995 ** k
        if i < len(h4):
            set_bar(h4, i, c, 100.0, low=c * 0.999)
    res = backtest.simulate_short_v2(h4, d1, config, "A")
    t = one_trade(res)
    assert abs(t["entry"] - round(e, 2)) < 0.01, t
    assert abs(t["S"] - round(s, 2)) < 0.01, t
    assert t["tp2_frac_pct"] == 10.0, t            # clamp(8; 10; 13.0x)
    assert t["notional_eur"] == BUDGET, t          # 100 % equity sizing
    assert abs(t["tp2"] - round(e * 0.90, 2)) < 0.01, t
    assert t["legs"]["leg1"]["reason"] == "tp2", t
    # TP2 wick exit: first k whose wick low reaches e x 0.90
    k_exit = next(k for k in range(1, 30)
                  if e * 0.995 ** k * 0.999 <= e * 0.90)
    assert t["exit_ts"] == h4[trig_idx() + k_exit]["ts"], t
    assert t["nights"] == len([k for k in range(2, k_exit, 6)]), t
    midnights = [h4[trig_idx() + k]["close"]
                 for k in range(2, k_exit, 6)]
    f = nav_factor(e, p_ds_of(h4), midnights, e * 0.90)
    expected = BUDGET * f * 0.99 - BUDGET
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "Mode A: entry, TP2 clamp -10 %, exact NAV chain, 100 % sizing"


def check_free_space_gate():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    trigger(h4, d1)
    # the gate itself: raise the required space to 20 % while the scene
    # offers ~14 % -> the (otherwise valid) trigger must be rejected
    sp = backtest.ShortSpecV2(min_space=0.20)
    res = backtest.simulate_short_v2(h4, d1, config, "A", spec=sp)
    assert res["trades"] == 0, res
    assert res["diagnostics"]["space_rejects"] == 1, res["diagnostics"]
    assert res["diagnostics"]["breakdown_bars"] >= 1, res["diagnostics"]
    return "free-space gate: < min_space to the 45-day low -> reject"


def check_structure_stop_mode_a():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    s = trigger(h4, d1)
    e = h4[trig_idx()]["close"]
    set_bar(h4, trig_idx() + 1, s * 1.012, 100.0)   # close > S x 1.005
    res = backtest.simulate_short_v2(h4, d1, config, "A")
    t = one_trade(res)
    assert t["legs"]["leg1"]["reason"] == "structure", t
    px = s * 1.012
    assert abs(t["legs"]["leg1"]["price"] - round(px, 2)) < 0.01, t
    f = nav_factor(e, p_ds_of(h4), [], px)
    expected = BUDGET * f * 0.99 - BUDGET
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "structural stop on close (Mode A), exact chain"


def check_catastrophe_wick():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    trigger(h4, d1)
    e = h4[trig_idx()]["close"]
    cat = e * 1.035
    set_bar(h4, trig_idx() + 1, e * 1.02, 100.0, high=cat + 0.3)
    res = backtest.simulate_short_v2(h4, d1, config, "A")
    t = one_trade(res)
    assert t["legs"]["leg1"]["reason"] == "catastrophe", t
    assert abs(t["legs"]["leg1"]["price"] - round(cat, 2)) < 0.01, t
    f = nav_factor(e, p_ds_of(h4), [], cat)
    expected = BUDGET * f * 0.99 - BUDGET
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "catastrophe wick stop at +3.5 %, exact chain"


def check_time_exit_8_nights():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    trigger(h4, d1)
    e = h4[trig_idx()]["close"]
    for k in range(1, 55):
        i = trig_idx() + k
        if i < len(h4):
            set_bar(h4, i, e * 0.9985 ** k, 100.0)
    res = backtest.simulate_short_v2(h4, d1, config, "A")
    t = one_trade(res)
    assert t["nights"] == 8, t
    assert t["legs"]["leg1"]["reason"] == "time", t
    midnights = [h4[trig_idx() + k]["close"] for k in range(2, 45, 6)]
    assert len(midnights) == 8, midnights
    f = nav_factor(e, p_ds_of(h4), midnights, midnights[-1])
    expected = BUDGET * f * 0.99 - BUDGET
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "8-night time exit at the reset close, exact chain"


def check_mode_b_tp1_breakeven_lock():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    trigger(h4, d1)
    e = h4[trig_idx()]["close"]
    tp1 = e * 0.95
    # decline -0.5 %/bar: TP1 wick hit at k=11 (close 59.24 <= 59.47)
    for k in range(1, 12):
        i = trig_idx() + k
        if i < len(h4):
            set_bar(h4, i, e * 0.995 ** k, 100.0, low=e * 0.995 ** k * 0.999)
    # bounce bar: high reaches the profit-lock stop e x 0.985
    be = e * 0.985
    set_bar(h4, trig_idx() + 12, e * 0.995 ** 10, 100.0, high=be + 0.1)
    res = backtest.simulate_short_v2(h4, d1, config, "B")
    t = one_trade(res)
    assert t["legs"]["leg1"]["reason"] == "tp1", t
    assert abs(t["legs"]["leg1"]["price"] - round(tp1, 2)) < 0.01, t
    assert t["legs"]["leg2"]["reason"] == "breakeven", t
    assert abs(t["legs"]["leg2"]["price"] - round(be, 2)) < 0.01, t
    midnights = [h4[trig_idx() + k]["close"] for k in (2, 8)]
    f1 = nav_factor(e, p_ds_of(h4), midnights, tp1)
    f2 = nav_factor(e, p_ds_of(h4), midnights, be)
    expected = BUDGET * (0.5 * f1 * 0.99 + 0.5 * f2 * 0.99) - BUDGET
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "Mode B: TP1 wick then profit-lock breakeven (leg 2 exits in gain)"


def check_mode_b_tp1_tp2():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    trigger(h4, d1)
    e = h4[trig_idx()]["close"]
    tp1, tp2 = e * 0.95, e * 0.91
    for k in range(1, 25):
        i = trig_idx() + k
        if i < len(h4):
            set_bar(h4, i, e * 0.995 ** k, 100.0, low=e * 0.995 ** k * 0.999)
    res = backtest.simulate_short_v2(h4, d1, config, "B")
    t = one_trade(res)
    assert t["legs"]["leg1"]["reason"] == "tp1", t
    assert t["legs"]["leg2"]["reason"] == "tp2", t
    assert abs(t["legs"]["leg2"]["price"] - round(tp2, 2)) < 0.01, t
    # TP2 wick at k=20 (0.995^19 = 0.9092 -> 56.83 > 56.97? wick low k=19)
    assert t["exit_ts"] == h4[trig_idx() + 19]["ts"] or \
        t["exit_ts"] == h4[trig_idx() + 20]["ts"], t
    m1 = [h4[trig_idx() + k]["close"] for k in (2, 8)]
    m2 = m1 + [h4[trig_idx() + 14]["close"]]
    f1 = nav_factor(e, p_ds_of(h4), m1, tp1)
    f2 = nav_factor(e, p_ds_of(h4), m2, tp2)
    expected = BUDGET * (0.5 * f1 * 0.99 + 0.5 * f2 * 0.99) - BUDGET
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "Mode B: TP1 (-5 %) + TP2 (-9 %), exact two-leg chain"


def check_divergence_exit():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    trigger(h4, d1)
    e = h4[trig_idx()]["close"]
    # sharp drop to the first trough (pivot A), bounce, slow drift to a
    # lower low (pivot B, higher RSI), then a 3-bar confirmation bounce
    path = [61.3, 60.2, 59.5, 59.3, 60.0, 60.6, 60.2,
            59.8, 59.4, 59.0, 58.7, 58.5, 58.3, 58.5, 58.6, 58.7]
    for k, c in enumerate(path, start=1):
        set_bar(h4, trig_idx() + k, c, 100.0)
    rsi_a = wilder_rsi([b["close"] for b in h4[:trig_idx() + 5]])
    rsi_b = wilder_rsi([b["close"] for b in h4[:trig_idx() + 14]])
    assert rsi_b > rsi_a, (rsi_a, rsi_b, "retune the pivot amplitudes")
    res = backtest.simulate_short_v2(h4, d1, config, "A")
    t = one_trade(res)
    assert t["legs"]["leg1"]["reason"] == "divergence", t
    assert t["exit_ts"] == h4[trig_idx() + 16]["ts"], t
    assert (e - h4[trig_idx() + 16]["close"]) / e >= 0.06, t
    midnights = [h4[trig_idx() + k]["close"] for k in (2, 8, 14)]
    px = h4[trig_idx() + 16]["close"]
    f = nav_factor(e, p_ds_of(h4), midnights, px)
    expected = BUDGET * f * 0.99 - BUDGET
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "RSI pivot divergence exit at >= +6 % latent gain, exact chain"


def check_ema50_lag_semantics():
    ind = backtest.ShortH4()
    for c in (50.0, 51.0, 52.0, 53.0):
        ind.update({"close": c, "high": c * 1.001, "low": c * 0.999,
                    "volume": 1.0})
    assert not ind.ema50_flat(1) and not ind.ema50_flat(3)
    for c in (53.0, 52.0, 51.0, 50.0, 49.0):
        ind.update({"close": c, "high": c * 1.001, "low": c * 0.999,
                    "volume": 1.0})
    assert ind.ema50_flat(1) and ind.ema50_flat(3)
    return "EMA50 flat/falling lag semantics (v2 uses lag 1)"


def main() -> int:
    checks = [
        check_regime_blocks_above_ema200,
        check_mode_a_entry_tp2_chain,
        check_free_space_gate,
        check_structure_stop_mode_a,
        check_catastrophe_wick,
        check_time_exit_8_nights,
        check_mode_b_tp1_breakeven_lock,
        check_mode_b_tp1_tp2,
        check_divergence_exit,
        check_ema50_lag_semantics,
    ]
    names = []
    for fn in checks:
        names.append(fn())
    print(f"{len(names)}/{len(checks)} PASS")
    return 0


sys.exit(main())
