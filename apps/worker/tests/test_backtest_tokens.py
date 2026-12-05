"""Local checks for the leveraged-token (BTC2L / BTC1S) backtest extension,
multi-day (exact daily-rebalance NAV) and intraday (same-day round trips).

Run from anywhere: `python3 apps/worker/tests/test_backtest_tokens.py`.
Stubs the third-party imports the worker has but the sandbox lacks, then
hand-checks the token NAV model on fully controlled synthetic scenarios:
  1. NAV helpers: entering mid-day after a rally gives (1+2m_x)/(1+2m_s)-1,
     NOT 2x the move from the entry (daily re-leverage reference = previous
     UTC day close).
  2. 2L multi-day hold, 21-day time exit, flat underlying + one +2 % final
     day: expected = nav0 * (1-day_fee)^21 * 1.04 * (1-exit_fee) - 1.
  3. 2L multi-day hold with a NON-flat entry day (midnight segment fold
     hand-checked), then a gap stop the next day.
  4. 2L gap stop the next bar, same UTC day: no nightly fee.
  5. Bearish mirror signal fires on the mirrored fixture (long stays silent).
  6. 1S multi-day hold, 21-day time exit, flat + one -2 % final day.
  7. Spot mode arithmetic unchanged (fees both sides).
  8. Intraday baseline: base2L on synthetic days, NAV formula + equity math
     with the 50 EUR/day cap.
  9. Intraday ORB: breakout entry + eod exit, and a stop case; trend modes
     stay flat without 210 closed H4 bars.
 10. Margin 2x time exit: funding per 4 h bar + 0.3 % closing fee.
 11. Margin liquidation: -46 % bar -> collateral fully lost (reason "liq").
 12. Margin gap stop: stop + 1 funding unit + closing fee.
 13. Intraday marg2x: funding prorated per held hour + closing fee.
 14. Daily lev momo: EMA50 confirmation entries/exits hand-checked.
 15. Daily lev events: crash/rebound triggers + time exit + wipeout.
 16. crash_ongoing state machine: entry/exit/re-entry.
 17. crash_anticip_15/20_1s: the EARLIER triggers see smaller falls the
     -25 % states stay silent on.
 18. Intraday oracle1S: perfect-foresight same-day short takes the best
     hourly peak-to-trough drop, stays flat on monotonic up days, and
     the 1 % exit fee share is isolated (fee-free run).
 19. Intraday oracle1S_fall: hindsight day selection trades only days
     that close below their first hourly close.
 20. crash_1d/3d/14d lookbacks: each pre-registered window fires on its
     own fixture while every other trigger stays silent.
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
    day BEFORE the entry bar (the daily re-leverage reference of the token)."""
    bars = h4_bars(230)
    _engineer_pullback(bars)
    entry = bars[-1]["close"]
    entry_ts = bars[-1]["ts"]
    n_bars = (1424 - 920) // 4 + 1
    bars += _flat_continuation(entry, entry_ts + H4, n_bars,
                               final_close=final_close)
    return bars, entry, bars[227]["close"]


def check_nav_helpers():
    # enter mid-day after a +2 % rally, exit at +3 %: NOT 2x the +0.98 % move
    n0 = backtest._token_open_nav(102.0, 100.0, 2.0)
    nx = backtest._token_level(103.0, 100.0, 2.0)
    assert abs(n0 - 1.04) < 1e-12 and abs(nx - 1.06) < 1e-12
    assert abs((nx / n0 - 1) * 100 - 1.923077) < 1e-4
    # no day close available: fresh reference
    assert backtest._token_open_nav(102.0, None, 2.0) == 1.0
    # 1S entered after a rally: the short token is BELOW its day-open level
    n0s = backtest._token_open_nav(102.0, 100.0, -1.0)
    assert abs(n0s - 0.98) < 1e-12
    return "NAV helpers: mid-day entry re-referenced on the day close"


def check_2l_time_exit():
    _e = _signal_scenario()[1]  # deterministic entry price
    bars, entry, pdc = _signal_scenario(final_close=_e * 1.02)
    res = backtest.simulate(bars, config, fee_side=0.01, tp_r=3.0,
                            token="2L", day_fee=0.002, exit_fee=0.01)
    t = res["trade_log"][0]
    assert t["reason"] == "time", t
    assert t["bars_held"] == 127, t
    # return since entry = N_exit/N_entry: the entry->midnight segment is
    # already inside N_entry and must NOT be re-counted (no nav0 factor).
    expected = ((1 - 0.002) ** 21 * 1.04 * (1 - 0.01) - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    return "2L multi-day time exit: 21 nights + 2x final day (entry-relative)"


def check_2l_nonflat_multiday():
    bars, entry, pdc = _signal_scenario()
    e = entry
    # rewrite the continuation: bars 230-233 close the entry day at 1.02*E,
    # bar 234 (00:00 next day) closes 1.03*E, bar 235 gaps down through the
    # stop -> exit at its open (0.90*E).
    closes = [e * 1.005, e * 1.01, e * 1.015, e * 1.02]
    for j, c in enumerate(closes):
        b = bars[230 + j]
        b["open"] = b["high"] = b["low"] = b["close"] = c
    for j, c in enumerate((e * 1.03, e * 0.90)):
        b = bars[234 + j]
        b["open"] = b["high"] = b["low"] = b["close"] = c
    res = backtest.simulate(bars[:236], config, fee_side=0.01, tp_r=3.0,
                            token="2L", day_fee=0.002, exit_fee=0.01)
    t = res["trade_log"][0]
    assert t["reason"] == "stop", t
    dc1 = e * 1.02  # close of the last bar of the entry day
    nav0 = 1 + 2 * (entry / pdc - 1)
    # correct model: fold the entry day at midnight (day base becomes
    # nav0*L(dc1,pdc)*(1-day_fee) relative to N_day_base, i.e. L(dc1,pdc)*
    # (1-day_fee) relative to N_entry = nav0*that), then exit during the
    # next day: R = L(0.9E, dc1) * L(dc1, pdc) * (1-day_fee) / nav0.
    r_expected = ((1 + 2 * (0.90 * e / dc1 - 1))
                  * (1 + 2 * (dc1 / pdc - 1)) * (1 - 0.002) / nav0)
    expected = (r_expected * (1 - 0.01) - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    return "2L non-flat entry day: midnight segment fold + gap stop, hand-checked"


def check_2l_gap_stop_same_day():
    bars = h4_bars(230)
    _engineer_pullback(bars)
    entry = bars[-1]["close"]
    pdc = bars[227]["close"]
    bars.append({"ts": bars[-1]["ts"] + H4, "open": entry * 0.90,
                 "high": entry * 0.90, "low": entry * 0.90,
                 "close": entry * 0.90})
    res = backtest.simulate(bars, config, fee_side=0.01, tp_r=3.0,
                            token="2L", day_fee=0.002, exit_fee=0.01)
    t = res["trade_log"][0]
    assert t["reason"] == "stop", t
    nav0 = 1 + 2 * (entry / pdc - 1)
    nx = 1 + 2 * (0.90 * entry / pdc - 1)
    expected = (nx / nav0 * (1 - 0.01) - 1) * 100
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
    pdc = bars[227]["close"]
    entry_ts = bars[-1]["ts"]
    n_bars = (1424 - 920) // 4 + 1
    bars += _flat_continuation(entry, entry_ts + H4, n_bars,
                               final_close=entry * 0.98)
    res = backtest.simulate(bars, config, fee_side=0.01, tp_r=3.0,
                            token="1S", short=True, day_fee=0.001, exit_fee=0.01)
    t = res["trade_log"][0]
    assert t["reason"] == "time", t
    nav0 = 1 - (entry / pdc - 1)  # k = -1
    # entry-relative: no nav0 factor (see check_2l_time_exit)
    expected = ((1 - 0.001) ** 21 * 1.02 * (1 - 0.01) - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    assert t["r"] > 0, "underlying short gained, token lost to fees"
    return "1S multi-day time exit: fees eat a winning underlying short"


def check_spot_unchanged_first_trade():
    _e = _signal_scenario()[1]
    bars, entry, _pdc = _signal_scenario(final_close=_e * 1.02)
    res = backtest.simulate(bars, config, fee_side=0.01, tp_r=3.0)
    t = res["trade_log"][0]
    assert t["reason"] == "time", t
    expected = ((1.02 / 1.01) * (1 - 0.01) - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    assert res["token"] is None and res["short"] is False
    return "spot mode arithmetic unchanged (fees both sides)"


# ------------------------------------------------------------------
# intraday (1h bars, same-day round trips)
# ------------------------------------------------------------------
def _day_h1(d0: int, closes: list[float], lows=None, opens=None) -> list[dict]:
    """24 hourly bars for one UTC day (high = max(open, close) + 0.1,
    low = min(open, given-or-default low))."""
    assert len(closes) == 24
    out = []
    for h in range(24):
        c = closes[h]
        o = opens[h] if opens else c
        lo = lows[h] if lows else c - 0.1
        out.append({"ts": d0 + h * 3600, "open": o,
                    "high": max(o, c) + 0.1, "low": min(o, lo), "close": c})
    return out


def check_intraday_baseline():
    day1 = _day_h1(0, [100.0] * 24)                 # flat: DC for day 2
    closes2 = [101.0] + [101.0 + 4.0 * h / 22 for h in range(1, 23)]
    closes2.append(105.5)                            # hour 23, unused
    closes2[22] = 105.0                              # hour-22 close = exit
    day2 = _day_h1(DAY, closes2)
    h1 = day1 + day2
    res = backtest.simulate_intraday(h1, config, mode="base2L")
    assert res["trades"] == 2, res
    # day 1: no previous day close -> nav0 = 1, r = 0, exit fee only
    # day 2: nav0 = 1+2*(101/100-1) = 1.02, nx = 1+2*(105/100-1) = 1.10
    pnl1 = 50 * (1 * 0.99 - 1)
    pnl2 = 50 * ((1.10 / 1.02) * 0.99 - 1)
    assert abs(res["total_pnl_eur"] - (pnl1 + pnl2)) < 0.02, \
        (res["total_pnl_eur"], pnl1 + pnl2)
    assert res["win_rate"] == 50.0, res
    return "intraday base2L: NAV formula + 50 EUR/day cap + exit fee"


def check_intraday_orb():
    # day 1 flat at 100 (no breakout, provides DC = 100)
    day1 = _day_h1(0, [100.0] * 24)
    closes2 = [99.5, 100.5, 99.8, 100.2] + [101.0] * 19 + [101.0]
    closes2[22] = 103.0                              # eod exit at 103
    day2 = _day_h1(DAY, closes2)
    h1 = day1 + day2
    res = backtest.simulate_intraday(h1, config, mode="orb2L")
    assert res["trades"] == 1, res
    assert res["exits"]["eod"] == 1, res
    # rh = 100.6 (hour-1 high), rl = 99.4, mid = 100.0; entry 101 > rh at h4
    nav0 = 1 + 2 * (101.0 / 100.0 - 1)
    nx = 1 + 2 * (103.0 / 100.0 - 1)
    pnl = 50 * ((nx / nav0) * 0.99 - 1)
    assert abs(res["total_pnl_eur"] - pnl) < 0.02, (res, pnl)
    return "intraday ORB: breakout entry + eod exit"


def check_intraday_orb_stop():
    day1 = _day_h1(0, [100.0] * 24)
    closes2 = [99.5, 100.5, 99.8, 100.2] + [101.0] * 19 + [101.0]
    day2 = _day_h1(DAY, closes2)
    # force the hour-5 bar to dip through the stop (range mid = 100.0)
    day2[5]["open"] = 100.5
    day2[5]["low"] = 99.9
    day2[5]["close"] = 100.4
    h1 = day1 + day2
    res = backtest.simulate_intraday(h1, config, mode="orb2L")
    assert res["trades"] == 1 and res["exits"]["stop"] == 1, res
    nav0 = 1 + 2 * (101.0 / 100.0 - 1)   # entry 101 vs DC 100
    nx = 1 + 2 * (100.0 / 100.0 - 1)     # stopped at the mid, = DC level
    pnl = 50 * ((nx / nav0) * 0.99 - 1)
    assert abs(res["total_pnl_eur"] - pnl) < 0.02, (res, pnl)
    return "intraday ORB stop: exit at the range midpoint"


def check_intraday_trend_gating():
    day1 = _day_h1(0, [100.0] * 24)
    day2 = _day_h1(DAY, [100.0] * 24)
    h1 = day1 + day2
    res_t = backtest.simulate_intraday(h1, config, mode="trend2L")
    assert res_t["trades"] == 0, "no 210 closed H4 bars -> no regime -> flat"
    res_b = backtest.simulate_intraday(h1, config, mode="base2L")
    assert res_b["trades"] == 2, res_b
    return "intraday trend gating: regime needs 210 H4 bars, baseline trades"


# ------------------------------------------------------------------
# Bitpanda Margin Trading (real leveraged spot, LONG only)
# ------------------------------------------------------------------
def check_margin_2x_time_exit():
    _e = _signal_scenario()[1]
    bars, entry, _pdc = _signal_scenario(final_close=_e * 1.02)
    res = backtest.simulate(bars, config, fee_side=0.01, tp_r=3.0,
                            margin_lev=2.0)
    t = res["trade_log"][0]
    assert t["reason"] == "time", t
    assert t["bars_held"] == 127, t
    # per unit of collateral: 2x(1+u) - 1 (borrowed) - funding (0.03 % of
    # the borrowed part per H4 bar held, 127 bars) - 0.3 % closing fee on
    # the position value, with u = +2 % on the final day.
    funding = 0.0003 * 127
    expected = (2 * 1.02 - 1 - funding - 0.003 * 2 * 1.02 - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    return "margin 2x multi-day time exit: funding + closing fee hand-checked"


def check_margin_liquidation():
    bars, entry, _pdc = _signal_scenario()
    # next bar collapses -46 %: margin level = 2*0.54 / (1 + fees) < 1.10
    e = entry
    b = bars[230]
    b["open"] = b["high"] = b["low"] = b["close"] = 0.54 * e
    res = backtest.simulate(bars[:231], config, fee_side=0.01, tp_r=3.0,
                            margin_lev=2.0)
    t = res["trade_log"][0]
    assert t["reason"] == "liq", t
    assert res["exits"]["liq"] == 1, res["exits"]
    assert t["pnl_eur"] == -config.max_notional_eur and t["pct"] == -100.0, t
    return "margin liquidation: collateral fully lost below ~110 % level"


def check_margin_gap_stop():
    bars, entry, _pdc = _signal_scenario()
    e = entry
    b = bars[230]
    # -5 %: below the structural stop (-4.44 % on this fixture)
    b["open"] = b["high"] = b["low"] = b["close"] = 0.95 * e
    res = backtest.simulate(bars[:231], config, fee_side=0.01, tp_r=3.0,
                            margin_lev=2.0)
    t = res["trade_log"][0]
    assert t["reason"] == "stop", t
    # one 4 h funding unit + 0.3 % closing fee on 2x position value
    expected = (2 * 0.95 - 1 - 0.0003 - 0.003 * 2 * 0.95 - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    return "margin gap stop: 2x stop + 1 funding unit + closing fee"


def check_intraday_marg2x():
    day1 = _day_h1(0, [100.0] * 24)
    closes2 = [101.0] + [101.0 + 4.0 * h / 22 for h in range(1, 23)]
    closes2.append(105.5)
    closes2[22] = 105.0
    day2 = _day_h1(DAY, closes2)
    h1 = day1 + day2
    res = backtest.simulate_intraday(h1, config, mode="marg2x")
    assert res["trades"] == 2, res
    # day 1: flat, u = 0 -> r = 2 - 1 - funding(5.5 units) - 0.003*2 - 1
    r1 = 2 * 1.0 - 1 - 0.0003 * 5.5 - 0.003 * 2.0 - 1
    # day 2: u = 105/101 - 1
    u = 105.0 / 101.0 - 1.0
    v = 2 * (1 + u)
    r2 = v - 1 - 0.0003 * 5.5 - 0.003 * v - 1
    pnl = 50 * r1 + 50 * r2
    assert abs(res["total_pnl_eur"] - pnl) < 0.02, (res["total_pnl_eur"], pnl)
    assert res["win_rate"] == 50.0, res
    return "intraday marg2x: funding prorated per hour + closing fee"


def check_intraday_oracle():
    day1 = _day_h1(0, [100.0] * 24)                 # flat: DC for day 2
    # day 2: falls 103 (hour 2) -> 94 (hour 5), the day's deepest drop
    closes2 = [101.0, 102.0, 103.0, 100.0, 95.0, 94.0, 96.0, 98.0] \
        + [99.0] * 16
    assert len(closes2) == 24
    day2 = _day_h1(DAY, closes2)
    # day 3: strictly rising all day: no shortable sequence, the
    # perfect-foresight short stays flat
    day3 = _day_h1(2 * DAY, [100.0 + h for h in range(24)])
    h1 = day1 + day2 + day3
    res = backtest.simulate_intraday(h1, config, mode="oracle1S")
    assert res["trades"] == 1, res
    assert res["exits"]["oracle"] == 1, res
    # best drop 103 -> 94 with DC = 100: nav0 = 0.97, nx = 1.06
    nav0 = 1 - (103.0 / 100.0 - 1)
    nx = 1 - (94.0 / 100.0 - 1)
    pnl = 50 * ((nx / nav0) * 0.99 - 1)
    assert abs(res["total_pnl_eur"] - pnl) < 0.02, (res["total_pnl_eur"], pnl)
    # fee-free sensitivity: the same perfect trade without the 1 % exit
    res0 = backtest.simulate_intraday(h1, config, mode="oracle1S",
                                      exit_fee=0.0)
    pnl0 = 50 * (nx / nav0 - 1)
    assert abs(res0["total_pnl_eur"] - pnl0) < 0.02, (res0, pnl0)
    return ("intraday oracle1S: best peak-to-trough drop, flat on up days, "
            "fee share isolated")


def check_intraday_oracle_fall():
    day1 = _day_h1(0, [100.0] * 24)
    # day 2: dips 101 -> 90 but CLOSES UP (100 -> 102): tradeable by
    # oracle1S, skipped by the hindsight fall-day selection
    closes2 = [100.0, 101.0, 90.0, 91.0] + [99.0] * 18 + [102.0, 102.0]
    assert len(closes2) == 24
    day2 = _day_h1(DAY, closes2)
    # day 3: a true fall day (first close 100, last close 95)
    closes3 = [100.0, 98.0, 92.0, 96.0] + [95.0] * 20
    assert len(closes3) == 24
    day3 = _day_h1(2 * DAY, closes3)
    h1 = day1 + day2 + day3
    res_a = backtest.simulate_intraday(h1, config, mode="oracle1S")
    res_f = backtest.simulate_intraday(h1, config, mode="oracle1S_fall")
    assert res_a["trades"] == 2, res_a
    assert res_f["trades"] == 1, res_f
    # day 2 (oracle1S only): best drop 101 (hour 1) -> 90 (hour 2), DC=100
    nav0 = 1 - (101.0 / 100.0 - 1)
    nx = 1 - (90.0 / 100.0 - 1)
    pnl2 = 50 * ((nx / nav0) * 0.99 - 1)
    # day 3 (both): best drop 100 (hour 0) -> 92 (hour 2), DC=102
    nav0b = 1 - (100.0 / 102.0 - 1)
    nxb = 1 - (92.0 / 102.0 - 1)
    pnl3 = 50 * ((nxb / nav0b) * 0.99 - 1)
    assert abs(res_a["total_pnl_eur"] - (pnl2 + pnl3)) < 0.02, (res_a, pnl2 + pnl3)
    assert abs(res_f["total_pnl_eur"] - pnl3) < 0.02, (res_f, pnl3)
    return "intraday oracle1S_fall: hindsight day selection skips close-up days"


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


def check_daily_short_1s():
    # mirror short on the daily regime: entry below the EMA200, exit above,
    # 0.1 %/night financing + 1 % commission, hand-checked NAV path
    bars = _day_bars(200, 100.0)
    bars.append(_day(200, 90.0))    # close < EMA200 -> short at 90
    bars.append(_day(201, 90.0))    # flat night 1
    bars.append(_day(202, 90.0))    # flat night 2
    bars.append(_day(203, 105.0))   # +16.67 % day, close > EMA200 -> exit
    res = backtest.simulate_daily_lev(bars, config, mode="ema200_short_1s")
    assert res["trades"] == 1 and res["liquidations"] == 0, res
    t = res["trade_log"][0]
    assert t["side"] == "short" and not t["liquidated"], t
    expected = ((0.999 ** 2) * (5.0 / 6.0) * 0.999 * 0.99 - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    assert t["days"] == 3, t
    # forced close: a +100 % day against the 1x short wipes the NAV
    bars2 = _day_bars(200, 100.0)
    bars2.append(_day(200, 90.0))
    bars2.append(_day(201, 180.0))
    res2 = backtest.simulate_daily_lev(bars2, config, mode="ema200_short_1s")
    assert res2["trades"] == 1 and res2["liquidations"] == 1, res2
    t2 = res2["trade_log"][0]
    assert t2["liquidated"] and t2["pct"] == -100.0, t2
    assert res2["return_pct"] == -100.0, res2
    return "daily ema200_short_1s: mirror round trip + forced close"


def check_daily_margin_2x():
    bars = _day_bars(200, 100.0)
    bars.append(_day(200, 110.0))   # close > EMA200 -> 2x long at 110
    bars.append(_day(201, 111.0))
    bars.append(_day(202, 115.0))
    bars.append(_day(203, 90.0))    # close < EMA200 -> exit at 90
    res = backtest.simulate_daily_lev(bars, config, mode="ema200_margin_2x")
    assert res["trades"] == 1 and res["liquidations"] == 0, res
    t = res["trade_log"][0]
    assert t["side"] == "long" and t["lev"] == 2.0 and not t["liquidated"], t
    # eq/eq0 = 2*c/entry - 1 - 0.0018*days_held, then 0.3 % of notional
    expected = ((2.0 * 90.0 / 110.0 - 1.0 - 0.0018 * 3)
                - 0.003 * 2.0 * 90.0 / 110.0 - 1.0) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    assert t["days"] == 3, t
    # forced liquidation: one -45 % day breaches the ~110 % margin level
    bars2 = _day_bars(200, 100.0)
    bars2.append(_day(200, 110.0))
    bars2.append(_day(201, 60.0))
    res2 = backtest.simulate_daily_lev(bars2, config, mode="ema200_margin_2x")
    assert res2["trades"] == 1 and res2["liquidations"] == 1, res2
    t2 = res2["trade_log"][0]
    assert t2["liquidated"] and t2["pct"] < -90.0, t2
    # the pessimistic funding variant only changes the funding rate
    res_hi = backtest.simulate_daily_lev(bars, config,
                                         mode="ema200_margin_2x_hi")
    assert res_hi["trades"] == 1 and res_hi["liquidations"] == 0, res_hi
    assert res_hi["trade_log"][0]["pct"] < t["pct"], "higher funding, worse"
    # unknown mode refuses loudly
    try:
        backtest.simulate_daily_lev(bars, config, mode="nope")
        raise AssertionError("unknown mode must raise")
    except ValueError:
        pass
    return "daily ema200_margin_2x: funding + close fee + liquidation"


def check_daily_lev_momo():
    # EMA50 confirmation, short side: exit rides the EMA50 cross BEFORE
    # the regime line would exit (close back above EMA50 but still below
    # the EMA200 -> momo exits, plain mirror stays short)
    bars = _day_bars(200, 100.0)
    bars.append(_day(200, 90.0))    # close < EMA200 and < EMA50 -> short
    bars.append(_day(201, 95.0))   # still below both -> keep
    bars.append(_day(202, 99.6))   # above EMA50 (~99.45), below EMA200 (~99.70)
    res = backtest.simulate_daily_lev(bars, config, mode="ema200_short_1s_momo")
    assert res["trades"] == 1 and res["liquidations"] == 0, res
    t = res["trade_log"][0]
    assert t["days"] == 2 and t["exit"] == 99.6, t
    # hand-checked NAV: (17/18) day1, (2 - 99.6/95) day2, 0.999^2 nights,
    # 1 % commission
    expected = ((17.0 / 18.0) * (2 - 99.6 / 95.0) * (0.999 ** 2)
                * 0.99 - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    # the plain mirror does NOT exit on day 202 (close still < EMA200)
    res_plain = backtest.simulate_daily_lev(bars, config,
                                            mode="ema200_short_1s")
    assert res_plain["trades"] == 0, res_plain
    # EMA50 confirmation, long side: a close back BELOW the EMA50 while
    # still ABOVE the EMA200 exits the momo margin early; the plain mode
    # (regime-line exit only) stays in
    bars2 = _day_bars(200, 100.0)
    bars2.append(_day(200, 110.0))   # close > EMA200 and > EMA50 -> 2x long
    bars2.append(_day(201, 102.0))   # above both -> keep
    bars2.append(_day(202, 100.28))  # below EMA50 (~100.45), above EMA200 (~100.12)
    res_m = backtest.simulate_daily_lev(bars2, config,
                                       mode="ema200_margin_2x_momo")
    assert res_m["trades"] == 1 and res_m["trade_log"][0]["days"] == 2, res_m
    assert res_m["trade_log"][0]["exit"] == 100.28, res_m
    res_p = backtest.simulate_daily_lev(bars2, config,
                                        mode="ema200_margin_2x")
    assert res_p["trades"] == 0, res_p  # regime line not breached -> stays in
    return "daily lev momo: EMA50 confirmation entries/exits hand-checked"


def check_daily_lev_events():
    # brutal crash: 7-day return -26 % <= -25 % -> short BTC1S at 74,
    # 30 flat nights of 0.1 % financing then the time exit + 1 % fee
    bars = _day_bars(300, 100.0)
    bars.append(_day(300, 74.0))    # 7d return -26 % -> event
    for k in range(1, 31):
        bars.append(_day(300 + k, 74.0))   # 30 days held, flat
    res = backtest.simulate_daily_lev(bars, config, mode="crash_short_1s")
    assert res["trades"] == 1 and res["liquidations"] == 0, res
    t = res["trade_log"][0]
    assert t["days"] == 30 and t["side"] == "short", t
    expected = ((0.999 ** 30) * 0.99 - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    # a mere -10 % week is NOT the event
    calm = _day_bars(300, 100.0)
    calm.append(_day(300, 90.0))
    res_calm = backtest.simulate_daily_lev(calm, config, mode="crash_short_1s")
    assert res_calm["trades"] == 0, res_calm
    # powerful rebound: 7-day return +21 % >= +20 % -> margin 2x at 121,
    # 30 days of funding then the 0.3 % closing fee
    bars2 = _day_bars(300, 100.0)
    bars2.append(_day(300, 121.0))   # 7d return +21 % -> event
    for k in range(1, 31):
        bars2.append(_day(300 + k, 121.0))
    res2 = backtest.simulate_daily_lev(bars2, config,
                                      mode="rebound_margin_2x")
    assert res2["trades"] == 1 and res2["liquidations"] == 0, res2
    t2 = res2["trade_log"][0]
    assert t2["days"] == 30 and t2["side"] == "long" and t2["lev"] == 2.0, t2
    expected2 = (2.0 - 1.0 - 0.0018 * 30 - 0.003 * 2.0 - 1.0) * 100
    assert abs(t2["pct"] - expected2) < 0.01, (t2["pct"], expected2)
    # rebound entry annihilated by the follow-through crash: liquidation
    bars3 = _day_bars(300, 100.0)
    bars3.append(_day(300, 121.0))
    bars3.append(_day(301, 60.0))    # -50 % day vs the 2x margin entry
    res3 = backtest.simulate_daily_lev(bars3, config,
                                      mode="rebound_margin_2x")
    assert res3["trades"] == 1 and res3["liquidations"] == 1, res3
    t3 = res3["trade_log"][0]
    assert t3["liquidated"] and t3["pct"] == -100.0, t3
    return "daily lev events: crash/rebound triggers + time exit + wipeout"


def check_crash_ongoing():
    # ONGOING crash state: short while the 7-day return stays <= -25 %,
    # exit the day the state ends (no blind 30-day hold)
    bars = _day_bars(300, 100.0)
    bars.append(_day(300, 74.0))    # 7d return -26 % -> crash state -> short
    bars.append(_day(301, 74.0))   # 7d still -26 % -> state holds
    bars.append(_day(302, 85.0))   # 7d -15 % -> state over -> exit at 85
    bars.append(_day(303, 70.0))   # 7d -30 % -> a SECOND crash fires
    bars.append(_day(304, 71.0))   # 7d -29 % -> holds
    bars.append(_day(305, 80.0))   # 7d -20 % -> state over -> exit
    res = backtest.simulate_daily_lev(bars, config,
                                      mode="crash_ongoing_short_1s")
    assert res["trades"] == 2 and res["liquidations"] == 0, res
    t1, t2 = res["trade_log"]
    assert t1["side"] == "short" and t1["days"] == 2, t1
    expected1 = ((2 - 85.0 / 74.0) * (0.999 ** 2) * 0.99 - 1) * 100
    assert abs(t1["pct"] - expected1) < 0.01, (t1["pct"], expected1)
    assert t2["side"] == "short" and t2["days"] == 2, t2
    # the plain crash mode (30-day hold) does NOT exit on day 302 there
    res_hold = backtest.simulate_daily_lev(bars[:303], config,
                                           mode="crash_short_1s")
    assert res_hold["trades"] == 0, res_hold  # still inside the 30 days
    return "crash_ongoing_short_1s: state machine entry/exit + re-entry"


def check_crash_anticip():
    # ANTICIPATORY crash state: a -16 % week fires the -15 % trigger while
    # the -20 % and -25 % states stay silent -> the earlier trigger SEES
    # the fall the late ones miss; exit the day the 7-day return recovers
    bars = _day_bars(300, 100.0)
    bars.append(_day(300, 84.0))   # 7d -16 % <= -15 % -> anticip fires
    bars.append(_day(301, 84.0))   # 7d still -16 % -> state holds
    bars.append(_day(302, 90.0))   # 7d -10 % -> state over -> exit at 90
    res = backtest.simulate_daily_lev(bars, config, mode="crash_anticip_15_1s")
    assert res["trades"] == 1 and res["liquidations"] == 0, res
    t = res["trade_log"][0]
    assert t["side"] == "short" and t["days"] == 2, t
    expected = ((2 - 90.0 / 84.0) * (0.999 ** 2) * 0.99 - 1) * 100
    assert abs(t["pct"] - expected) < 0.01, (t["pct"], expected)
    # the SAME -16 % week is invisible to the later triggers
    res_late = backtest.simulate_daily_lev(bars, config,
                                           mode="crash_ongoing_short_1s")
    assert res_late["trades"] == 0, res_late
    res_20 = backtest.simulate_daily_lev(bars, config,
                                        mode="crash_anticip_20_1s")
    assert res_20["trades"] == 0, res_20
    # -21 % week: the -20 % variant fires too and holds while r7 stays
    # clearly <= -20 % (79 -> 78 = -22 %), then exits on recovery
    bars2 = _day_bars(300, 100.0)
    bars2.append(_day(300, 79.0))   # 7d -21 % <= -20 % -> fires
    bars2.append(_day(301, 78.0))   # 7d -22 % -> holds
    bars2.append(_day(302, 90.0))   # 7d -10 % -> state over -> exit
    res2 = backtest.simulate_daily_lev(bars2, config,
                                       mode="crash_anticip_20_1s")
    assert res2["trades"] == 1 and res2["liquidations"] == 0, res2
    t2 = res2["trade_log"][0]
    assert t2["days"] == 2 and t2["entry"] == 79.0, t2
    expected2 = ((2 - 78.0 / 79.0) * (2 - 90.0 / 78.0)
                 * (0.999 ** 2) * 0.99 - 1) * 100
    assert abs(t2["pct"] - expected2) < 0.01, (t2["pct"], expected2)
    return "crash_anticip_15/20_1s: earlier triggers see smaller falls"


def check_crash_lookbacks():
    # LOOKBACK family (revoir les seuils): 1-day <= -10 %, 3-day <= -15 %,
    # 14-day <= -25 %, same ongoing state machine and BTC1S fees as the
    # 7-day modes. Each fixture isolates its window: no other trigger fires.
    # 1) 1-DAY window: -11 % single days fire crash_1d_10_1s, re-entry on a
    #    second fall; the 7-day and 14-day states stay silent.
    bars = _day_bars(300, 100.0)
    bars.append(_day(300, 89.0))   # 1d -11 % <= -10 % -> short
    bars.append(_day(301, 95.0))   # 1d +6.7 % -> state over -> exit at 95
    bars.append(_day(302, 84.0))   # 1d -11.6 % -> SECOND fall fires
    bars.append(_day(303, 90.0))   # 1d +7.1 % -> exit at 90
    res = backtest.simulate_daily_lev(bars, config, mode="crash_1d_10_1s")
    assert res["trades"] == 2 and res["liquidations"] == 0, res
    t1, t2 = res["trade_log"]
    assert t1["side"] == "short" and t1["days"] == 1, t1
    expected1 = ((2 - 95.0 / 89.0) * (0.999 ** 1) * 0.99 - 1) * 100
    assert abs(t1["pct"] - expected1) < 0.01, (t1["pct"], expected1)
    assert t2["side"] == "short" and t2["days"] == 1, t2
    expected2 = ((2 - 90.0 / 84.0) * (0.999 ** 1) * 0.99 - 1) * 100
    assert abs(t2["pct"] - expected2) < 0.01, (t2["pct"], expected2)
    # the same fixture is invisible to the 7-day and 14-day states
    for late in ("crash_ongoing_short_1s", "crash_14d_25_1s"):
        res_late = backtest.simulate_daily_lev(bars, config, mode=late)
        assert res_late["trades"] == 0, (late, res_late)

    # 2) 3-DAY window: a 3-day -17 % cascade (each day > -10 %) fires
    #    crash_3d_15_1s only: the 7-day return bottoms at -9.8 % because
    #    the window includes the earlier recovery.
    bars3 = _day_bars(294, 100.0)
    bars3.append(_day(294, 92.0))   # dip (1d -8 %)
    bars3.append(_day(295, 95.0))
    bars3.append(_day(296, 98.0))
    bars3.append(_day(297, 100.0))  # 3-day base
    bars3.append(_day(298, 100.0))
    bars3.append(_day(299, 94.0))   # 1d -6 %
    bars3.append(_day(300, 88.5))   # 1d -5.9 %
    bars3.append(_day(301, 83.0))   # 3d 83/100 -17 % <= -15 % -> short
    bars3.append(_day(302, 88.0))   # 3d -6.4 % -> state over -> exit at 88
    res3 = backtest.simulate_daily_lev(bars3, config, mode="crash_3d_15_1s")
    assert res3["trades"] == 1 and res3["liquidations"] == 0, res3
    t3 = res3["trade_log"][0]
    assert t3["side"] == "short" and t3["days"] == 1, t3
    expected3 = ((2 - 88.0 / 83.0) * (0.999 ** 1) * 0.99 - 1) * 100
    assert abs(t3["pct"] - expected3) < 0.01, (t3["pct"], expected3)
    for other in ("crash_1d_10_1s", "crash_anticip_15_1s",
                  "crash_ongoing_short_1s"):
        res_other = backtest.simulate_daily_lev(bars3, config, mode=other)
        assert res_other["trades"] == 0, (other, res_other)

    # 3) 14-DAY window: a slow -25.7 % cascade of fourteen -2.1 % days is
    #    ONLY visible to the 14-day state (the 7-day return bottoms at
    #    -13.8 %), exit the day the state ends.
    bars14 = _day_bars(300, 100.0)
    p = 100.0
    for i in range(14):
        p *= 0.979
        bars14.append(_day(300 + i, round(p, 6)))
    bars14.append(_day(314, 80.0))  # 14d 80/97.9 -18.3 % -> exit at 80
    res14 = backtest.simulate_daily_lev(bars14, config, mode="crash_14d_25_1s")
    assert res14["trades"] == 1 and res14["liquidations"] == 0, res14
    t14 = res14["trade_log"][0]
    assert t14["side"] == "short" and t14["days"] == 1, t14
    expected14 = ((2 - 80.0 / round(p, 6)) * (0.999 ** 1) * 0.99 - 1) * 100
    assert abs(t14["pct"] - expected14) < 0.01, (t14["pct"], expected14)
    # every shorter window misses the slow cascade entirely
    for other in ("crash_1d_10_1s", "crash_3d_15_1s", "crash_anticip_15_1s",
                  "crash_ongoing_short_1s"):
        res_other = backtest.simulate_daily_lev(bars14, config, mode=other)
        assert res_other["trades"] == 0, (other, res_other)
    return "crash_1d/3d/14d lookbacks: isolated windows, state machines"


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
        check_nav_helpers,
        check_2l_time_exit,
        check_2l_nonflat_multiday,
        check_2l_gap_stop_same_day,
        check_short_signal,
        check_1s_time_exit,
        check_spot_unchanged_first_trade,
        check_intraday_baseline,
        check_intraday_orb,
        check_intraday_orb_stop,
        check_intraday_trend_gating,
        check_margin_2x_time_exit,
        check_margin_liquidation,
        check_margin_gap_stop,
        check_intraday_marg2x,
        check_intraday_oracle,
        check_intraday_oracle_fall,
        check_daily_sma200_filter,
        check_daily_cross50_200,
        check_daily_donchian,
        check_daily_short_1s,
        check_daily_margin_2x,
        check_daily_lev_momo,
        check_daily_lev_events,
        check_crash_ongoing,
        check_crash_anticip,
        check_crash_lookbacks,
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
