"""Local checks for the pre-registered v4 study (BTC1S, MACD/RSI trigger).

Run from anywhere: `python3 apps/worker/tests/test_backtest_v4.py`.
Same method as the previous suites: synthetic scenes, every trigger bar
found by INDEPENDENT replays (MACD 12/26/9, Wilder RSI14, SMA200), all
money math re-derived in this file:
  1. trend mode: regime-gated MACD cross entry, staggered TP chain,
     exact NAV chain, v1 sizing (min(2 %/5.3 %; 50 EUR)).
  2. hard stop wick just above the last resistance, exact chain.
  3. trend-inversion cut: close back above EMA20(4H).
  4. overbought mode: RSI>70 turn entry without any regime gate, then
     the immediate EMA20 cut (the text's own bull-phase story).
  5. confluence mode: the RSI>70 gate blocks the trend-mode entry.
  6. 8-night time exit on a flat path, exact chain.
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
H4_START_DAY = 262
NOTIONAL = round(min(0.02 * BUDGET / 0.053, 50.0, BUDGET), 2)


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


# ---- independent replays (must match the engine's conventions) --------


def macd_replay(closes: list[float]) -> tuple[list[float], list[float]]:
    k12, k26, ksig = 2.0 / 13.0, 2.0 / 27.0, 2.0 / 10.0
    e12 = e26 = None
    macd_l, sig_l = [], []
    for c in closes:
        e12 = c if e12 is None else c * k12 + e12 * (1 - k12)
        e26 = c if e26 is None else c * k26 + e26 * (1 - k26)
        macd = e12 - e26
        macd_l.append(macd)
        sig = macd if not sig_l else macd * ksig + sig_l[-1] * (1 - ksig)
        sig_l.append(sig)
    return macd_l, sig_l


def ema20_replay(closes: list[float]) -> float:
    k = 2.0 / 21.0
    e = closes[0]
    for c in closes[1:]:
        e = c * k + e * (1 - k)
    return e


def rsi_replay(closes: list[float]) -> list[float | None]:
    out: list[float | None] = [None]
    g = l = None
    seed: list[tuple[float, float]] = []
    for i in range(1, len(closes)):
        ch = closes[i] - closes[i - 1]
        gg, ll = max(ch, 0.0), max(-ch, 0.0)
        if g is None:
            seed.append((gg, ll))
            if len(seed) == 14:
                g = sum(x[0] for x in seed) / 14.0
                l = sum(x[1] for x in seed) / 14.0
        else:
            g = (g * 13.0 + gg) / 14.0
            l = (l * 13.0 + ll) / 14.0
        out.append(100.0 if l is None else
                   (100.0 if l <= 0 else 100.0 - 100.0 / (1.0 + g / l))
                   if g is not None else None)
    return out


def sma200_replay(d1: list[dict]) -> list[float | None]:
    closes = [b["close"] for b in d1]
    return [sum(closes[i - 199: i + 1]) / 200.0 if i >= 199 else None
            for i in range(len(d1))]


def d_ptr_of(i: int) -> int:
    """Daily index the engine has aligned at H4 bar i (midnight-close bars
    close the day itself, bars m<5 close the day before)."""
    d = H4_START_DAY + i // 6
    m = i % 6
    return d if m == 5 else d - 1


def find_trend_entry(h4: list[dict], d1: list[dict]) -> int:
    """First warmup-passed bar with a bearish MACD cross in regime
    (close 1D < SMA200), replayed independently."""
    closes = [b["close"] for b in h4]
    macd_l, sig_l = macd_replay(closes)
    sma = sma200_replay(d1)
    for i in range(60, len(h4)):
        dd = d_ptr_of(i)
        if dd < 199 or sma[dd] is None:
            continue
        if d1[dd]["close"] >= sma[dd]:
            continue
        if (macd_l[i - 1] >= sig_l[i - 1]
                and macd_l[i] < sig_l[i]):
            return i
    raise AssertionError("no regime MACD cross in the scene: retune it")


def p_ds_before(h4: list[dict], i: int) -> float:
    j = i
    while j >= 0 and h4[j]["ts"] % DAY != 72000:
        j -= 1
    return h4[j]["close"]


def midnights_between(h4: list[dict], i0: int, kmax: int) -> list[int]:
    return [k for k in range(1, kmax + 1)
            if i0 + k < len(h4)
            and h4[i0 + k]["ts"] % DAY == 72000]


def nav_factor(e: float, p_ds0: float, night_closes: list[float],
               price: float) -> float:
    f = 1.0 / (2.0 - e / p_ds0)
    cur = p_ds0
    for c in night_closes:
        f *= (2.0 - c / cur) * (1.0 - 0.001)
        cur = c
    return f * (2.0 - price / cur)


def one_trade(res: dict) -> dict:
    assert res["trades"] == 1, res["trade_log"]
    return res["trade_log"][0]


def base_scene():
    d1 = scene_d1()
    h4 = scene_h4(d1)
    return d1, h4


def check_trend_entry_tp_chain():
    d1, h4 = base_scene()
    i0 = find_trend_entry(h4, d1)
    e = h4[i0]["close"]
    # post-entry: -0.5 %/bar decline with explicit wicks
    for k in range(1, 30):
        i = i0 + k
        if i < len(h4):
            set_bar(h4, i, e * 0.995 ** k, 100.0,
                    low=e * 0.995 ** k * 0.999)
    for i in range(i0 + 30, len(h4)):
        set_bar(h4, i, e * 0.995 ** 29, 100.0)
    res = backtest.simulate_short_v4(h4, d1, config, "trend")
    t = one_trade(res)
    assert t["entry_ts"] == h4[i0]["ts"], t
    assert abs(t["entry"] - round(e, 2)) < 0.01, t
    assert t["mode"] == "trend" and t["regime"] == "bear", t
    assert t["notional_eur"] == NOTIONAL, t          # v1 sizing formula
    assert abs(t["tp1"] - round(e * 0.95, 2)) < 0.01, t
    assert abs(t["tp2"] - round(e * 0.91, 2)) < 0.01, t
    assert t["legs"]["leg1"]["reason"] == "tp1", t
    assert t["legs"]["leg2"]["reason"] == "tp2", t
    k1 = next(k for k in range(1, 30)
              if e * 0.995 ** k * 0.999 <= e * 0.95)
    k2 = next(k for k in range(k1, 30)
              if e * 0.995 ** k * 0.999 <= e * 0.91)
    assert t["exit_ts"] == h4[i0 + k2]["ts"], t
    pds = p_ds_before(h4, i0)
    mids = midnights_between(h4, i0, k2)
    m1 = [h4[i0 + k]["close"] for k in mids if k < k1]
    m2 = [h4[i0 + k]["close"] for k in mids if k < k2]
    f1 = nav_factor(e, pds, m1, e * 0.95)
    f2 = nav_factor(e, pds, m2, e * 0.91)
    expected = NOTIONAL * (0.5 * f1 * 0.99 + 0.5 * f2 * 0.99) - NOTIONAL
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "trend mode: regime MACD entry, staggered TP, exact NAV chain"


def check_resistance_stop():
    d1, h4 = base_scene()
    i0 = find_trend_entry(h4, d1)
    e = h4[i0]["close"]
    res_high = max(x["high"] for x in h4[i0 - 18: i0])
    stop = max(e * 1.035, min(res_high * 1.005, e * 1.04))
    set_bar(h4, i0 + 1, e * 1.02, 100.0, high=stop + 0.3)
    h4 = h4[: i0 + 2]          # nothing after the exit bar
    res = backtest.simulate_short_v4(h4, d1, config, "trend")
    t = one_trade(res)
    assert t["legs"]["leg1"]["reason"] == "stop", t
    assert t["legs"]["leg2"]["reason"] == "stop", t
    assert abs(t["stop"] - round(stop, 2)) < 0.01, t
    assert abs(t["legs"]["leg1"]["price"] - round(stop, 2)) < 0.01, t
    pds = p_ds_before(h4, i0)
    f = nav_factor(e, pds, [], stop)
    expected = NOTIONAL * f * 0.99 - NOTIONAL
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "hard stop wick just above the last resistance, exact chain"


def check_trend_inversion_cut():
    d1, h4 = base_scene()
    i0 = find_trend_entry(h4, d1)
    e = h4[i0]["close"]
    e20 = ema20_replay([b["close"] for b in h4[:i0 + 2]])
    cut = e20 + 0.5
    assert cut < max(e * 1.035, min(max(x["high"] for x in h4[i0 - 18: i0])
                                     * 1.005, e * 1.04)) + 0.3, "retune"
    set_bar(h4, i0 + 1, cut, 100.0)
    h4 = h4[: i0 + 2]          # nothing after the exit bar
    res = backtest.simulate_short_v4(h4, d1, config, "trend")
    t = one_trade(res)
    assert t["legs"]["leg1"]["reason"] == "trend_inversion", t
    assert t["legs"]["leg2"]["reason"] == "trend_inversion", t
    assert abs(t["legs"]["leg1"]["price"] - round(cut, 2)) < 0.01, t
    k1 = 1
    pds = p_ds_before(h4, i0)
    mids = [h4[i0 + k]["close"] for k in midnights_between(h4, i0, k1)
            if i0 + k < len(h4)]
    f = nav_factor(e, pds, mids, cut)
    expected = NOTIONAL * f * 0.99 - NOTIONAL
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "trend-inversion cut: close back above EMA20(4H)"


def check_overbought_mode():
    d1, h4 = base_scene()
    # 40-bar ramp then one down bar: RSI14 peaks > 70 then turns down
    ramp_start = h4[299]["close"]
    for i in range(300, 340):
        set_bar(h4, i, ramp_start * 1.009 ** (i - 299), 100.0)
    dip = ramp_start * 1.009 ** 40 * 0.994
    set_bar(h4, 340, dip, 100.0)
    set_bar(h4, 341, dip * 1.001, 100.0)
    for i in range(342, len(h4)):
        set_bar(h4, i, dip * 1.001, 100.0)
    closes = [b["close"] for b in h4]
    rs = rsi_replay(closes)
    assert rs[339] > 70 and rs[340] < rs[339], (rs[339], rs[340], "retune")
    res = backtest.simulate_short_v4(h4, d1, config, "overbought")
    t = one_trade(res)
    assert t["entry_ts"] == h4[340]["ts"], t
    assert abs(t["entry"] - round(dip, 2)) < 0.01, t
    assert t["mode"] == "overbought", t
    assert t["legs"]["leg1"]["reason"] == "trend_inversion", t
    assert t["legs"]["leg2"]["reason"] == "trend_inversion", t
    pds = p_ds_before(h4, 340)
    px = dip * 1.001
    mids = [h4[340 + k]["close"] for k in (1,)]
    f = nav_factor(dip, pds, mids, px)
    expected = NOTIONAL * f * 0.99 - NOTIONAL
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "overbought mode: RSI>70 turn entry, immediate EMA20 cut"


def check_confluence_gate_blocks():
    d1, h4 = base_scene()
    i0 = find_trend_entry(h4, d1)
    e = h4[i0]["close"]
    for k in range(1, 30):
        i = i0 + k
        if i < len(h4):
            set_bar(h4, i, e * 0.995 ** k, 100.0,
                    low=e * 0.995 ** k * 0.999)
    for i in range(i0 + 30, len(h4)):
        set_bar(h4, i, e * 0.995 ** 29, 100.0)
    res = backtest.simulate_short_v4(h4, d1, config, "confluence")
    assert res["trades"] == 0, res["trade_log"]
    assert res["diagnostics"]["rsi_rejects"] >= 1, res["diagnostics"]
    return "confluence mode: the RSI>70 gate blocks the trend entry"


def check_time_exit():
    d1, h4 = base_scene()
    i0 = find_trend_entry(h4, d1)
    e = h4[i0]["close"]
    mids = midnights_between(h4, i0, 60)
    assert len(mids) >= 8, mids
    # dive below EMA20 at once (the entry bar sits above it), then a
    # slow drift that stays under the mean, above TP1, below the stop
    closes = [e * 0.985]
    for k in range(2, mids[7] + 1):
        closes.append(closes[-1] * 0.9995)
    assert min(closes) > e * 0.95, "retune: the drift hits TP1"
    for k, c in enumerate(closes, start=1):
        set_bar(h4, i0 + k, c, 100.0)
    h4 = h4[: i0 + mids[7] + 1]   # nothing after the time exit
    res = backtest.simulate_short_v4(h4, d1, config, "trend")
    t = one_trade(res)
    assert t["legs"]["leg1"]["reason"] == "time", t
    assert t["legs"]["leg2"]["reason"] == "time", t
    assert t["nights"] == 8, t
    mids = midnights_between(h4, i0, 60)
    assert len(mids) >= 8, mids
    k8 = mids[7]
    assert t["exit_ts"] == h4[i0 + k8]["ts"], t
    pds = p_ds_before(h4, i0)
    night_closes = [h4[i0 + k]["close"] for k in mids[:8]]
    px = night_closes[-1]
    f = nav_factor(e, pds, night_closes, px)
    expected = NOTIONAL * f * 0.99 - NOTIONAL
    assert abs(t["pnl_eur"] - round(expected, 2)) < 0.02, (t["pnl_eur"], expected)
    return "8-night time exit at the reset close, exact chain"


def main() -> int:
    checks = [
        check_trend_entry_tp_chain,
        check_resistance_stop,
        check_trend_inversion_cut,
        check_overbought_mode,
        check_confluence_gate_blocks,
        check_time_exit,
    ]
    names = []
    for fn in checks:
        names.append(fn())
    print(f"{len(names)}/{len(checks)} PASS")
    return 0


sys.exit(main())
