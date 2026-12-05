"""Local checks for the pre-registered v3 batch (mechanism ablations).

Run from anywhere: `python3 apps/worker/tests/test_backtest_v3.py`.
Same method as the v1/v2 suites: stubs the third-party imports the worker
has but the sandbox lacks, then hand-checks the v3 engines on fully
controlled synthetic scenarios with all money math re-derived
independently in this file:
  1. V3-S: follow-through entry (close < breakdown bar low) + structural
     exit, exact BTC1S NAV chain from the confirmed entry.
  2. V3-S: pending cancelled by a close above S x 1.005.
  3. V3-S: pending expiry after 18 bars without confirmation.
  4. V3-L: TP at the previous bar's EMA20 (independent EMA replay).
  5. V3-L: fixed +5 % TP (mirror of the short TP1).
  6. V3-L: no TP, 8-night time exit (raw drift probe semantics).
  7. V3-L: catastrophe-mirror wick stop, exact spot money chain.
  8. V3-L: same-bar conflict resolves pessimistically (stop wick first).
  9. Pre-registered validation/design period split.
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
BUDGET = 95.0
FEE = 0.01
H4_START_DAY = 262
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


def scene_d1(warm_rate: float = 0.998) -> list[dict]:
    d1 = []
    price = 100.0
    for d in range(320):
        if d == 260:
            close, low = 55.0, 54.0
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
    h4 = []
    for d in range(H4_START_DAY, 320):
        start = d1[d - 1]["close"]
        end = d1[d]["close"]
        for m in range(6):
            base = start * (end / start) ** ((m + 1) / 6.0)
            tilt = -0.0040 if m % 2 == 0 else 0.0028
            if d <= 296:
                tilt = -0.0028 if m % 2 == 0 else 0.0040
            close = base * (1 + tilt)
            prev = h4[-1]["close"] if h4 else start
            h4.append(_bar(d * DAY + m * H4, prev, max(prev, close) * 1.0005,
                           min(prev, close) * 0.9995, close, 100.0))
    return h4


def trigger(h4: list[dict], d1: list[dict]) -> float:
    s = min(d1[d]["low"] for d in range(TRIG_DAY - 10, TRIG_DAY))
    i = trig_idx()
    set_bar(h4, i, s * 0.9935, 200.0)
    return s


def trig_idx() -> int:
    return (TRIG_DAY - H4_START_DAY) * 6 + TRIG_M


def p_ds_of(h4: list[dict]) -> float:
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


def ema20_replay(closes: list[float]) -> float:
    """Independent EMA20 replay matching ShortH4 (seeded at the first
    close, alpha 2/21)."""
    k = 2.0 / 21.0
    e = closes[0]
    for c in closes[1:]:
        e = c * k + e * (1 - k)
    return e


def nav_factor(e: float, p_ds0: float, night_closes: list[float],
               price: float) -> float:
    f = 1.0 / (2.0 - e / p_ds0)
    cur = p_ds0
    for c in night_closes:
        f *= (2.0 - c / cur) * (1.0 - 0.001)
        cur = c
    return f * (2.0 - price / cur)


def freeze(h4: list[dict], from_i: int, close: float) -> None:
    for i in range(from_i, len(h4)):
        set_bar(h4, i, close, 100.0)


def check_ft_confirm_and_structure():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    s = trigger(h4, d1)
    e = h4[trig_idx()]["close"]
    rsi = wilder_rsi([b["close"] for b in h4[:trig_idx() + 1]])
    assert rsi is not None and 28.0 <= rsi <= 45.0, (rsi, "retune")
    trigger_low = h4[trig_idx()]["low"]
    e2 = e * 0.995                       # shallow confirm, still under low
    assert e2 < trigger_low, "retune: confirm too shallow"
    set_bar(h4, trig_idx() + 1, e2, 100.0)
    px = s * 1.012                        # close back above S x 1.005
    set_bar(h4, trig_idx() + 2, px, 100.0)
    freeze(h4, trig_idx() + 3, px)
    res = backtest.simulate_short_v3(h4, d1, config)
    assert res["trades"] == 1, res["trade_log"]
    t = res["trade_log"][0]
    dg = res["diagnostics"]
    assert dg["ft_armed"] == 1 and dg["ft_entries"] == 1, dg
    assert dg["ft_cancelled"] == 0 and dg["ft_expired"] == 0, dg
    assert t["entry_ts"] == h4[trig_idx() + 1]["ts"], t
    assert abs(t["entry"] - round(e2, 2)) < 0.01, t
    assert abs(t["S"] - round(s, 2)) < 0.01, t
    assert abs(t["tp1"] - round(e2 * 0.95, 2)) < 0.01, t
    assert abs(t["tp2"] - round(e2 * 0.91, 2)) < 0.01, t
    assert t["legs"]["leg1"]["reason"] == "structure", t
    assert t["legs"]["leg2"]["reason"] == "structure", t
    assert t["nights"] == 1, t
    assert t["notional_eur"] == BUDGET, t
    f = nav_factor(e2, p_ds_of(h4), [px], px)
    expected = BUDGET * f * 0.99 - BUDGET
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "V3-S: follow-through entry + structural exit, exact NAV chain"


def check_ft_cancel():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    s = trigger(h4, d1)
    px = s * 1.012
    set_bar(h4, trig_idx() + 1, px, 100.0)   # close > S x 1.005
    freeze(h4, trig_idx() + 2, px)
    res = backtest.simulate_short_v3(h4, d1, config)
    assert res["trades"] == 0, res["trade_log"]
    dg = res["diagnostics"]
    assert dg["ft_armed"] == 1 and dg["ft_cancelled"] == 1, dg
    assert dg["ft_entries"] == 0 and dg["ft_expired"] == 0, dg
    return "V3-S: pending cancelled by a close above S x 1.005"


def check_ft_expiry():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    s = trigger(h4, d1)
    e = h4[trig_idx()]["close"]
    c = e * 0.9997                    # above the breakdown low, below S
    for k in range(1, 20):
        i = trig_idx() + k
        if i < len(h4):
            set_bar(h4, i, c, 100.0)
    freeze(h4, trig_idx() + 20, c)
    res = backtest.simulate_short_v3(h4, d1, config)
    assert res["trades"] == 0, res["trade_log"]
    dg = res["diagnostics"]
    assert dg["ft_armed"] == 1 and dg["ft_expired"] == 1, dg
    assert dg["ft_entries"] == 0 and dg["ft_cancelled"] == 0, dg
    return "V3-S: pending expires after 18 bars without confirmation"


def _flush_target(res: dict, h4: list[dict]) -> dict:
    """The trade opened at the engineered trigger bar (there may be
    others elsewhere in the scene; each trade's money is self-contained,
    so only the target is asserted)."""
    ts = h4[trig_idx()]["ts"]
    for t in res["trade_log"]:
        if t["entry_ts"] == ts:
            return t
    raise AssertionError(f"no trade at the trigger bar: {res['trade_log']}")


def _flush_expected(t: dict, price: float) -> float:
    inv = t["invested_eur"]
    return inv * (1 - FEE) * (price / t["entry"]) * (1 - FEE) - inv


def check_flush_long_ema20_tp():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    trigger(h4, d1)
    e = h4[trig_idx()]["close"]
    for k in range(1, 14):
        i = trig_idx() + k
        if i < len(h4):
            set_bar(h4, i, e * 1.004 ** k, 100.0)
    # the TP is the PREVIOUS bar's EMA20 (a sliding level): replay the
    # EMA20 in lockstep and find the first bar whose wick reaches it
    k20 = 2.0 / 21.0
    ema = ema20_replay([b["close"] for b in h4[:trig_idx() + 1]])
    assert ema > e, "retune: EMA20 below the flush entry"
    k_tp, tp = None, None
    for k in range(1, 14):
        if h4[trig_idx() + k]["high"] >= ema:
            k_tp, tp = k, ema
            break
        ema = h4[trig_idx() + k]["close"] * k20 + ema * (1 - k20)
    assert k_tp is not None, "retune: the rise never reaches EMA20"
    freeze(h4, trig_idx() + 14, h4[trig_idx() + 13]["close"])
    res = backtest.simulate_flush_long(h4, d1, config, "ema20_tp",
                                       fee_side=FEE)
    t = _flush_target(res, h4)
    assert t["reason"] == "tp_ema20", t
    assert t["exit_ts"] == h4[trig_idx() + k_tp]["ts"], t
    assert abs(t["exit"] - round(tp, 2)) < 0.01, t
    assert t["regime"] == "bear", t
    expected = _flush_expected(t, tp)
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "V3-L: TP at the previous bar's EMA20, exact spot chain"


def check_flush_long_tp5():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    trigger(h4, d1)
    e = h4[trig_idx()]["close"]
    for k in range(1, 14):
        i = trig_idx() + k
        if i < len(h4):
            set_bar(h4, i, e * 1.006 ** k, 100.0)
    k_tp = next(k for k in range(1, 14)
                if h4[trig_idx() + k]["high"] >= e * 1.05)
    assert h4[trig_idx() + k_tp]["open"] < e * 1.05, "not a wick fill"
    freeze(h4, trig_idx() + 14, h4[trig_idx() + 13]["close"])
    res = backtest.simulate_flush_long(h4, d1, config, "tp5", fee_side=FEE)
    t = _flush_target(res, h4)
    assert t["reason"] == "tp5", t
    assert t["exit_ts"] == h4[trig_idx() + k_tp]["ts"], t
    assert abs(t["exit"] - round(e * 1.05, 2)) < 0.01, t
    expected = _flush_expected(t, e * 1.05)
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "V3-L: fixed +5 % TP (wick fill), exact spot chain"


def check_flush_long_hold8():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    trigger(h4, d1)
    e = h4[trig_idx()]["close"]
    for k in range(1, 60):
        i = trig_idx() + k
        if i < len(h4):
            set_bar(h4, i, e * 1.001 ** k, 100.0)
    freeze(h4, trig_idx() + 60, h4[trig_idx() + 59]["close"])
    res = backtest.simulate_flush_long(h4, d1, config, "hold8",
                                       fee_side=FEE)
    t = _flush_target(res, h4)
    assert t["reason"] == "time", t
    assert t["nights"] == 8, t
    assert t["exit_ts"] == h4[trig_idx() + 44]["ts"], t
    px = h4[trig_idx() + 44]["close"]
    expected = _flush_expected(t, px)
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "V3-L: hold8 time exit at the 8th reset close, exact chain"


def check_flush_long_stop_wick():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    trigger(h4, d1)
    e = h4[trig_idx()]["close"]
    set_bar(h4, trig_idx() + 1, e * 0.97, 100.0, low=e * 0.96)
    freeze(h4, trig_idx() + 2, e * 0.97)
    res = backtest.simulate_flush_long(h4, d1, config, "ema20_tp",
                                       fee_side=FEE)
    t = _flush_target(res, h4)
    assert t["reason"] == "stop", t
    assert abs(t["exit"] - round(e * 0.965, 2)) < 0.01, t
    assert t["nights"] == 0, t
    expected = _flush_expected(t, e * 0.965)
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "V3-L: catastrophe-mirror wick stop at -3.5 %, exact chain"


def check_flush_long_stop_priority():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    trigger(h4, d1)
    e = h4[trig_idx()]["close"]
    tp = ema20_replay([b["close"] for b in h4[:trig_idx() + 1]])
    set_bar(h4, trig_idx() + 1, e * 0.97, 100.0,
            low=e * 0.96, high=tp + 0.2)   # both levels wick in one bar
    freeze(h4, trig_idx() + 2, e * 0.97)
    res = backtest.simulate_flush_long(h4, d1, config, "ema20_tp",
                                       fee_side=FEE)
    t = _flush_target(res, h4)
    assert t["reason"] == "stop", t
    assert abs(t["exit"] - round(e * 0.965, 2)) < 0.01, t
    return "V3-L: same-bar stop/TP conflict resolves pessimistically"


def check_split_period():
    cut = backtest.SHORT_STUDY_DESIGN_START
    fake = [{"entry_ts": cut - 1, "pnl_eur": 2.0},
            {"entry_ts": cut, "pnl_eur": -1.0},
            {"entry_ts": cut + 10, "pnl_eur": -3.0}]
    out = backtest._v3_split_stats(fake)
    v = out["validation_pre_2025_04"]
    d = out["design_since_2025_04"]
    assert v["trades"] == 1 and v["wins"] == 1 and v["pnl_eur"] == 2.0, v
    assert d["trades"] == 2 and d["wins"] == 0 and d["pnl_eur"] == -4.0, d
    return "pre-registered validation/design split"


def main() -> int:
    checks = [
        check_ft_confirm_and_structure,
        check_ft_cancel,
        check_ft_expiry,
        check_flush_long_ema20_tp,
        check_flush_long_tp5,
        check_flush_long_hold8,
        check_flush_long_stop_wick,
        check_flush_long_stop_priority,
        check_split_period,
    ]
    names = []
    for fn in checks:
        names.append(fn())
    print(f"{len(names)}/{len(checks)} PASS")
    return 0


sys.exit(main())
