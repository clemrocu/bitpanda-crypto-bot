"""Ex-post backtest engine of the bot's exact strategy on Yahoo history.

Pure simulation of what btc-poll would have done bar by bar (same signal
contract as strategy._signal_on, same guardrails as rules.py, same
quote/accept cost model), plus a few exit variants for strategy review.
Nothing here is used by the live loop: it exists to judge the strategy on
long history (the worker fetches Yahoo, the sandbox cannot).

Fidelity: the incremental EMA/ATR recomputations are mathematically identical
to strategy.ema/strategy.atr applied to the growing prefix of bars; the
activity validates this against the real functions on sampled bars before
trusting the simulation, and returns an error instead of results otherwise.

The short_breakdown section is the pre-registered study of the
"Trend-Filtered Breakdown" spec (BTC1S, locked with Clement on 2026-12-05
BEFORE any result was seen). Nothing in it may be tuned after the results
are read: the report is rendered as-is and the go/no-go belongs to Clement.
"""

import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import structlog
from mistralai import workflows

from worker import fusion as fusion_lib
from worker import strategy
from worker.config import SessionConfig

TIMEOUT = timedelta(seconds=120)
logger = structlog.get_logger("bitpanda-bot")
YAHOO_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"


# ------------------------------------------------------------------
# incremental indicators (identical math to strategy.ema / strategy.atr)
# ------------------------------------------------------------------
class Indicators:
    """EMA20/50/200 and Wilder ATR14 updated bar by bar."""

    def __init__(self, period: int = 14) -> None:
        self.k = {p: 2.0 / (p + 1) for p in (20, 50, 200)}
        self.e = {20: None, 50: None, 200: None}
        self.e200_hist: list[float] = []
        self.atr_period = period
        self.trs: list[float] = []
        self._atr: float | None = None

    def macro_up(self, lag: int = 30) -> bool:
        """The H4 EMA200 (~33 days) is rising over the last ``lag`` bars:
        a cheap structural regime filter against bear-market rallies."""
        if len(self.e200_hist) <= lag:
            return False
        return self.e200_hist[-1] > self.e200_hist[-1 - lag]

    def update(self, bar: dict, prev_close: float | None) -> None:
        c = bar["close"]
        for p in (20, 50, 200):
            prev = self.e[p]
            self.e[p] = float(c) if prev is None else \
                c * self.k[p] + prev * (1 - self.k[p])
        self.e200_hist.append(self.e[200])
        if prev_close is not None:
            tr = max(bar["high"] - bar["low"], abs(bar["high"] - prev_close),
                     abs(bar["low"] - prev_close))
            self.trs.append(tr)
            n = len(self.trs)
            p = self.atr_period
            if n == p:
                self._atr = sum(self.trs) / p
            elif n > p:
                self._atr = (self._atr * (p - 1) + tr) / p

    def atr(self) -> float | None:
        return self._atr if len(self.trs) >= self.atr_period else None


def _day_id(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).date().isoformat()


def _signal_at(bars: list[dict], i: int, ind: Indicators, cfg) -> dict | None:
    """strategy._signal_on(bars[:i+1]) evaluated incrementally."""
    if i + 1 < 210:
        return None
    e20, e50, e200 = ind.e[20], ind.e[50], ind.e[200]
    last = bars[i]
    if not (e20 > e50 > e200 and last["close"] > e200):
        return None
    a = ind.atr()
    if a is None or a <= 0:
        return None
    far, near = e20 - cfg.zone_atr * a, e20 + cfg.touch_atr * a
    window = bars[i - 2: i + 1]
    if not any(b["low"] <= near for b in window):
        return None
    if any(b["close"] < far for b in window):
        return None
    prev = bars[i - 1]
    up_candle = last["close"] > last["open"] and last["close"] > prev["close"]
    rng = (last["high"] - last["low"]) or 1e-12
    close_pos = (last["close"] - last["low"]) / rng
    if not (up_candle and close_pos >= 0.6):
        return None
    entry = last["close"]
    swing = bars[i - cfg.swing_bars + 1: i + 1]
    stop = min(b["low"] for b in swing) - cfg.stop_atr * a
    dist = entry - stop
    if dist <= 0 or dist > cfg.max_stop_frac * entry:
        return None
    if dist < max(cfg.min_stop_frac * entry, 1.5 * a):
        return None
    return {"entry": entry, "stop": stop, "tp": entry + cfg.tp_r_multiple * dist}


# ------------------------------------------------------------------
# simulation (multi-day holds on H4 bars, long-only spot)
# ------------------------------------------------------------------
def simulate(bars: list[dict], cfg, *, fee_side: float,
             tp_r: float, trail: bool = False,
             macro: bool = False) -> dict[str, Any]:
    """One pass of the strategy over closed H4 bars, oldest first.

    Fills: stop/TP are checked against each bar's OHLC (gap opens respected,
    stop assumed first inside a bar); entry at the signal bar close. Entry
    and exit both pay ``fee_side`` friction (0.99 % fee class + basis
    margin). Guardrails: cooldown after each sell, 48 h pause after 2
    consecutive losses, 1 buy per day. All-in, budget compounded.
    ``trail``: no fixed TP, exit when a bar closes back through the EMA20.
    """
    ind = Indicators(cfg.atr_period)
    equity = cfg.max_notional_eur
    peak = equity
    max_dd = 0.0
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    last_sell_ts = 0
    paused_until = 0
    consec = 0
    last_buy_date = ""
    in_market_bars = 0
    start_i = 0
    for i in range(len(bars)):
        b = bars[i]
        ind.update(b, bars[i - 1]["close"] if i else None)
        if pos is not None:
            in_market_bars += 1
            exit_price = reason = None
            if b["open"] <= pos["stop"]:
                exit_price, reason = b["open"], "stop"
            elif b["low"] <= pos["stop"]:
                exit_price, reason = pos["stop"], "stop"
            elif pos["tp"] is not None and b["open"] >= pos["tp"]:
                exit_price, reason = b["open"], "tp"
            elif pos["tp"] is not None and b["high"] >= pos["tp"]:
                exit_price, reason = pos["tp"], "tp"
            elif trail and b["close"] < ind.e[20] and i > pos["bar"]:
                exit_price, reason = b["close"], "trail"
            if exit_price is None and b["ts"] - pos["ts"] > cfg.max_holding_days * 86400:
                exit_price, reason = b["close"], "time"
            if exit_price is not None:
                qty = pos["qty"]
                proceeds = qty * exit_price * (1 - fee_side)
                equity = proceeds
                pnl = proceeds - pos["cost"]
                r = (exit_price - pos["entry"]) / (pos["entry"] - pos["stop"]) \
                    if pos["entry"] != pos["stop"] else 0.0
                trades.append({
                    "entry_ts": pos["ts"], "exit_ts": b["ts"],
                    "entry": round(pos["entry"], 2), "exit": round(exit_price, 2),
                    "stop": round(pos["stop"], 2),
                    "tp": round(pos["tp"], 2) if pos["tp"] is not None else None,
                    "reason": reason, "pnl_eur": round(pnl, 2),
                    "pct": round(pnl / pos["cost"] * 100, 3),
                    "r": round(r, 3),
                    "bars_held": i - pos["bar"],
                })
                consec = consec + 1 if pnl < 0 else 0
                if consec >= cfg.max_consec_losses:
                    paused_until = b["ts"] + cfg.pause_after_losses_hours * 3600
                last_sell_ts = b["ts"]
                pos = None
            else:
                mtm = pos["qty"] * b["close"] * (1 - fee_side)
                peak = max(peak, mtm)
                max_dd = max(max_dd, (peak - mtm) / peak)
        else:
            sig = _signal_at(bars, i, ind, cfg)
            if macro and not ind.macro_up():
                sig = None
            can = (sig is not None and b["ts"] > paused_until
                   and b["ts"] - last_sell_ts >= cfg.cooldown_after_sell_hours * 3600)
            day = _day_id(b["ts"])
            if can and day == last_buy_date:
                can = False
            if can:
                cost = equity  # all-in
                dist = sig["entry"] - sig["stop"]
                tp = None if trail else sig["entry"] + tp_r * dist
                qty = cost / (sig["entry"] * (1 + fee_side))
                pos = {"bar": i, "ts": b["ts"], "entry": sig["entry"],
                       "stop": sig["stop"], "tp": tp, "qty": qty,
                       "cost": cost}
                if start_i == 0:
                    start_i = i
                last_buy_date = day
                peak = max(peak, equity)
    bh = 0.0
    if bars:
        bh = (bars[-1]["close"] / bars[max(start_i, 210)]["close"] - 1) * 100
    wins = [t for t in trades if t["pnl_eur"] > 0]
    return {
        "tp_r": tp_r, "trail": trail, "macro": macro,
        "fee_side_pct": round(fee_side * 100, 2),
        "trades": len(trades), "wins": len(wins),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "avg_r": round(statistics.fmean([t["r"] for t in trades]), 3) if trades else None,
        "total_pnl_eur": round(sum(t["pnl_eur"] for t in trades), 2),
        "return_pct": round((equity / cfg.max_notional_eur - 1) * 100, 2),
        "max_dd_pct": round(max_dd * 100, 2),
        "in_market_pct": round(in_market_bars / max(1, len(bars) - 210) * 100, 1),
        "exits": {r: sum(1 for t in trades if t["reason"] == r)
                  for r in ("stop", "tp", "time", "trail")},
        "buyhold_pct_gross": round(bh, 2),
        "first_signal_bar": start_i or None,
        "trade_log": trades,
    }


# ------------------------------------------------------------------
# daily-timeframe regime strategies (long-only spot, evaluated once per
# UTC daily close: the only vehicle the bot can actually trade through
# the v2 quotes API). The 1h/2y window holds a single bear regime; the
# daily window spans several bull/bear cycles and is where a regime
# filter can actually be validated.
# ------------------------------------------------------------------
DAILY_MODES = ("sma200_filter", "ema200_filter", "cross50_200",
               "donchian55_20")
DAILY_RANGE = "10y"


def simulate_daily(bars: list[dict], cfg, *, fee_side: float = 0.01,
                   mode: str = "sma200_filter") -> dict[str, Any]:
    """One long-only regime strategy over daily closes.

    Signals are evaluated on the CLOSE of each UTC day (the bot's poll
    executes shortly after 00:00 UTC). Entry and exit both pay
    ``fee_side`` friction (0.99 % fee class + spread basis). All-in,
    budget compounded, buy&hold over the same window for reference.

    Modes:
      sma200_filter  long while close > SMA200, exit when close < SMA200
      ema200_filter  same with the EMA200
      cross50_200    long while SMA50 > SMA200 (golden/death cross)
      donchian55_20  enter on a close above the prior 55-day high, exit
                     on a close below the prior 20-day low
    """
    closes: list[float] = []
    emas: dict[int, float | None] = {50: None, 200: None}
    equity = cfg.max_notional_eur
    peak = equity
    max_dd = 0.0
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    in_market = 0
    eq_list: list[float] = []

    def sma(p: int) -> float | None:
        if len(closes) < p:
            return None
        return statistics.fmean(closes[-p:])

    for i, b in enumerate(bars):
        c = b["close"]
        closes.append(c)
        for p, e in list(emas.items()):
            prev = emas[p]
            emas[p] = c if prev is None else (
                c * (2.0 / (p + 1)) + prev * (1 - 2.0 / (p + 1)))
        if mode == "donchian55_20":
            if pos is None and i >= 55:
                hh = max(x["high"] for x in bars[i - 55:i])
                if c > hh:
                    pos = {"qty": equity / (c * (1 + fee_side)), "entry": c,
                           "ts": b["ts"], "i": i, "cost": equity}
            elif pos is not None and i >= 20:
                ll = min(x["low"] for x in bars[i - 20:i])
                if c < ll:
                    proceeds = pos["qty"] * c * (1 - fee_side)
                    _daily_close_trade(trades, pos, c, b["ts"], i, proceeds)
                    equity = proceeds
                    pos = None
        else:
            if mode == "sma200_filter":
                s200 = sma(200)
                want = c > s200 if s200 is not None else False
            elif mode == "ema200_filter":
                e200 = emas[200]
                want = c > e200 if e200 is not None else False
            else:  # cross50_200
                s50, s200 = sma(50), sma(200)
                want = (s50 is not None and s200 is not None and s50 > s200)
            if pos is None and want:
                pos = {"qty": equity / (c * (1 + fee_side)), "entry": c,
                       "ts": b["ts"], "i": i, "cost": equity}
            elif pos is not None and not want:
                proceeds = pos["qty"] * c * (1 - fee_side)
                _daily_close_trade(trades, pos, c, b["ts"], i, proceeds)
                equity = proceeds
                pos = None
        if pos is not None:
            in_market += 1
        mtm = pos["qty"] * c * (1 - fee_side) if pos is not None else equity
        peak = max(peak, mtm)
        max_dd = max(max_dd, (peak - mtm) / peak)
        eq_list.append(mtm)

    wins = [t for t in trades if t["pnl_eur"] > 0]
    yearly: dict[int, list[float]] = {}
    for j, b in enumerate(bars):
        yr = datetime.fromtimestamp(b["ts"], timezone.utc).year
        if yr not in yearly:
            yearly[yr] = [eq_list[j - 1] if j else eq_list[0], eq_list[j]]
        yearly[yr][1] = eq_list[j]
    days_total = max(1, (bars[-1]["ts"] - bars[0]["ts"]) / 86400) if bars else 1
    bh = (closes[-1] / closes[0] - 1) * 100 if bars else 0.0
    years_n = days_total / 365.0
    return {
        "mode": mode,
        "bars": len(bars),
        "window_utc": [
            datetime.fromtimestamp(bars[0]["ts"], timezone.utc).isoformat(),
            datetime.fromtimestamp(bars[-1]["ts"], timezone.utc).isoformat(),
        ] if bars else None,
        "fee_side_pct": round(fee_side * 100, 2),
        "trades": len(trades), "wins": len(wins),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "avg_hold_days": round(statistics.fmean(
            [t["days"] for t in trades]), 1) if trades else None,
        "total_pnl_eur": round(equity - cfg.max_notional_eur, 2),
        "return_pct": round((equity / cfg.max_notional_eur - 1) * 100, 2),
        "cagr_pct": round(((equity / cfg.max_notional_eur)
                           ** (1 / years_n) - 1) * 100, 2) if years_n else None,
        "buyhold_pct": round(bh, 2),
        "buyhold_cagr_pct": round((((closes[-1] / closes[0])
                                    ** (1 / years_n)) - 1) * 100, 2)
        if bars and closes[0] > 0 else None,
        "max_dd_pct": round(max_dd * 100, 2),
        "in_market_pct": round(in_market / max(1, len(bars)) * 100, 1),
        "yearly_returns_pct": {str(k): round((v[1] / v[0] - 1) * 100, 1)
                               for k, v in sorted(yearly.items())},
        "trade_log": trades,
    }


def _daily_close_trade(trades: list, pos: dict, exit_price: float,
                       exit_ts: int, exit_i: int, proceeds: float) -> None:
    pnl = proceeds - pos["cost"]
    trades.append({
        "entry_ts": pos["ts"], "exit_ts": exit_ts,
        "entry": round(pos["entry"], 2), "exit": round(exit_price, 2),
        "pnl_eur": round(pnl, 2),
        "pct": round(pnl / pos["cost"] * 100, 3),
        "days": exit_i - pos["i"],
    })


def daily_parity(yahoo_bars: list[dict], fusion_bars: list[dict]) -> dict[str, Any]:
    """Source agreement: Fusion candles vs the Yahoo daily series on their
    common window: closes, EMA200 and the ema200_filter want-flag. Pure;
    grounds the daily_source decision in measured data instead of vibes."""
    y = {b["ts"]: b["close"] for b in yahoo_bars}
    f = {b["ts"]: b["close"] for b in fusion_bars}
    common = sorted(set(y) & set(f))
    if len(common) < 30:
        return {"error": f"only {len(common)} common days"}
    ycloses = [y[t] for t in common]
    fcloses = [f[t] for t in common]
    diffs = [abs(fcloses[i] - ycloses[i]) / ycloses[i]
             for i in range(len(common))]
    out: dict[str, Any] = {
        "common_days": len(common),
        "first_day": datetime.fromtimestamp(
            common[0], timezone.utc).date().isoformat(),
        "last_day": datetime.fromtimestamp(
            common[-1], timezone.utc).date().isoformat(),
        "close_diff_max_pct": round(max(diffs) * 100, 3),
        "close_diff_mean_pct": round(statistics.fmean(diffs) * 100, 4),
        "fusion_anchored_utc_midnight": all(t % 86400 == 0 for t in common),
        "close_yahoo": round(ycloses[-1], 2),
        "close_fusion": round(fcloses[-1], 2),
    }
    if len(common) >= 210:  # EMA200 has warmed up on the common window
        ye = strategy.ema(ycloses, 200)
        fe = strategy.ema(fcloses, 200)
        mism = sum(1 for i in range(199, len(common))
                   if (ycloses[i] > ye[i]) != (fcloses[i] > fe[i]))
        out.update({
            "ema200_yahoo": round(ye[-1], 2),
            "ema200_fusion": round(fe[-1], 2),
            "want_long_yahoo": ycloses[-1] > ye[-1],
            "want_long_fusion": fcloses[-1] > fe[-1],
            "want_flag_mismatches": mism,
            "want_flag_mismatch_pct": round(mism / (len(common) - 199) * 100, 2),
        })
    return out


# ------------------------------------------------------------------
# Trend-Filtered Breakdown — short study on BTC1S (spec locked a priori,
# validated by Clement on 2026-12-05 BEFORE any result was seen)
# ------------------------------------------------------------------
# Vehicle: BTC1S (Bitpanda Leverage -1x token, DAILY replication, reset at
# 00:00 UTC; 0 % entry fee, 1 % per sold leg, 0.1 % per night, forced
# close at -50 % NAV). All trade levels are BTC/EUR underlying levels.
#
# Pre-registered protocol (steps 1-5):
#   1. Regime: last closed daily close strictly under EMA200(1D) and the
#      EMA50(4H) flat or falling (<= its value 3 H4 bars ago). No regime,
#      no short: bear traps in uptrends are the main risk.
#   2. Structure: S = rolling low of the last 10 closed days, tested at
#      least twice within 30 days (low <= S*1.005). Free drop to the next
#      weekly major support (lowest low of the last 26 weeks) must be
#      >= 6 % when that support sits below S; when the breakdown IS at
#      26-week lows there is no visible weekly support below and the
#      potential is open.
#   3. Breakdown + entry, classified by the volume of the breakdown bar
#      vs the SMA20 of the H4 volume:
#        1.2x-3.0x  immediate entry at the close
#        1.0x-1.2x  retest within 6 H4 bars: wick back into
#                    S*[0.995, 1.005], close < S, RSI <= 48 (a wick
#                    >= 40 % of the bar's range is logged, not required);
#                    cancelled by a close above S*1.005 or expiry
#        > 3.0x     climax: pullback between bars +2 and +9 into the
#                    38.2 % retrace of the climax candle (or the
#                    EMA20(4H) if shallower), rebound on volume < SMA20,
#                    RSI back in [30, 48], first red close in the zone;
#                    cancelled if the climax high is exceeded or expiry.
#                    A fresh qualifying breakdown bar re-arms the state.
#      Breakdown bar: H4 close <= S*0.999, close under EMA50(4H),
#      RSI14(4H) in [28, 45] (below 28 = oversold rebound risk).
#   4. Two-leg management: TP1 at -5 % sells 50 % and moves the leg-2
#      stop to the sliding breakeven (+1.5 % over entry for nights 1-5,
#      +1.6/1.7/1.8 % on nights 6/7/8; a TP1 taken at night 6+ sets
#      +1.8 % immediately). TP2: just above the weekly major support when
#      it falls in the -8 %..-10 % zone, else 2.5 x ATR14(1D) projected
#      from the entry, always clamped to [-8 %, -10 %]. Extension to
#      -12 % when the -10 % level breaks with volume > 2x SMA20 and
#      RSI(4H) > 25 (included per Clement's decision). Early leg-2 exit
#      on a bullish RSI(4H) divergence once -6 % is reached (a new
#      12-bar closing low whose RSI is higher than at the previous
#      12-bar closing low). Stops: structural = H4 close above S*1.005
#      (climax entries: above the pullback high * 1.005, capped at +3 %
#      over entry); catastrophe wick stop = entry x (1 + min(max(3.5 %,
#      1.5 x ATR14(4H)); 4.0 %)); time = 8 cumulative nights, sell the
#      remainder at market. Intra-bar priority: catastrophe > TP wicks >
#      night accrual > close-based stops.
#   5. Sizing: 2 % of capital risked per trade against the worst-case
#      net loss (catastrophe 4 % + 1 % exit fee + 3 nights = 5.3 % of
#      notional), capped at the API key's 50 EUR daily buy limit; one
#      position at a time, one entry per UTC day. Costs are the exact
#      BTC1S costs (0 % in, 1 % per leg out, 0.1 % per night at the
#      00:00 UTC reset; entering at a bar that closes at 00:00 UTC skips
#      that night's fee, entering at any other close pays it, matching
#      the "enter just after 23:05 CET" economics).
#
# Nothing below may be tuned after the results are read.

SHORT_DAILY_WARMUP = 200     # closed daily bars before EMA200 is trusted
SHORT_H4_WARMUP = 210        # closed H4 bars before any signal
SHORT_H4 = 14400
SHORT_DAY = 86400


@dataclass(frozen=True)
class ShortSpec:
    # step 1: regime
    ema50_lag: int = 3
    # step 2: structure
    support_days: int = 10
    touch_days: int = 30
    touch_tol: float = 0.005
    weekly_days: int = 182
    min_potential: float = 0.06
    # step 3: breakdown + entry classes
    breakdown_pen: float = 0.001
    rsi_lo: float = 28.0
    rsi_hi: float = 45.0
    vol_imm_lo: float = 1.2
    vol_imm_hi: float = 3.0
    vol_floor: float = 1.0
    retest_window: int = 6
    retest_band: tuple = (0.995, 1.005)
    retest_rsi_max: float = 48.0
    pullback_min_lag: int = 2
    pullback_window: int = 9
    fib_lo: float = 0.382
    pullback_rsi_lo: float = 30.0
    pullback_rsi_hi: float = 48.0
    # step 4: two-leg management
    tp1_frac: float = 0.05
    be_fracs: tuple = (0.015, 0.016, 0.017, 0.018)
    tp2_bounds: tuple = (0.08, 0.10)
    tp2_atr_mult: float = 2.5
    tp2_anchor_prem: float = 1.002
    tp2_ext_frac: float = 0.12
    tp2_ext_vol: float = 2.0
    tp2_ext_rsi_min: float = 25.0
    div_window: int = 12
    div_after_frac: float = 0.06
    struct_prem: float = 0.005
    climax_stop_cap: float = 0.03
    cat_min: float = 0.035
    cat_atr_mult: float = 1.5
    cat_max: float = 0.04
    max_nights: int = 8
    # step 5: sizing + costs
    risk_frac: float = 0.02
    worst_loss_frac: float = 0.053
    notional_cap: float = 50.0
    fee_out: float = 0.01
    fee_night: float = 0.001


class ShortH4:
    """Incremental H4 state for the short study: EMA20/50 (the 50 kept as
    a history for the flat-or-falling test), Wilder RSI14 (history kept
    for the divergence test), SMA20 of the H4 volume, Wilder ATR14."""

    def __init__(self) -> None:
        self.k20 = 2.0 / 21.0
        self.k50 = 2.0 / 51.0
        self.k12 = 2.0 / 13.0
        self.k26 = 2.0 / 27.0
        self.ksig = 2.0 / 10.0
        self.e20: float | None = None
        self.e50: float | None = None
        self.e12: float | None = None
        self.e26: float | None = None
        self.e20_hist: list[float] = []
        self.e50_hist: list[float] = []
        self.macd_hist: list[float] = []
        self.sig_hist: list[float] = []
        self.rsi_hist: list[float | None] = []
        self._prev_close: float | None = None
        self._g: float | None = None
        self._l: float | None = None
        self._seed: list[tuple[float, float]] = []
        self.vols: list[float] = []
        self.trs: list[float] = []
        self._atr: float | None = None

    def update(self, bar: dict) -> None:
        c = float(bar["close"])
        self.e20 = c if self.e20 is None else c * self.k20 + self.e20 * (1 - self.k20)
        self.e50 = c if self.e50 is None else c * self.k50 + self.e50 * (1 - self.k50)
        self.e20_hist.append(self.e20)
        self.e50_hist.append(self.e50)
        self.e12 = c if self.e12 is None else c * self.k12 + self.e12 * (1 - self.k12)
        self.e26 = c if self.e26 is None else c * self.k26 + self.e26 * (1 - self.k26)
        macd = self.e12 - self.e26
        self.macd_hist.append(macd)
        if self.sig_hist:
            prev = self.sig_hist[-1]
            self.sig_hist.append(macd * self.ksig + prev * (1 - self.ksig))
        else:
            self.sig_hist.append(macd)
        if self._prev_close is None:
            self.rsi_hist.append(None)
        else:
            ch = c - self._prev_close
            g, l = max(ch, 0.0), max(-ch, 0.0)
            if self._g is None:
                self._seed.append((g, l))
                if len(self._seed) == 14:
                    self._g = sum(x[0] for x in self._seed) / 14.0
                    self._l = sum(x[1] for x in self._seed) / 14.0
            else:
                self._g = (self._g * 13.0 + g) / 14.0
                self._l = (self._l * 13.0 + l) / 14.0
            if self._g is None:
                self.rsi_hist.append(None)
            elif self._l <= 0:
                self.rsi_hist.append(100.0)
            else:
                self.rsi_hist.append(100.0 - 100.0 / (1.0 + self._g / self._l))
            tr = max(bar["high"] - bar["low"],
                     abs(bar["high"] - self._prev_close),
                     abs(bar["low"] - self._prev_close))
            self.trs.append(tr)
            if len(self.trs) == 14:
                self._atr = sum(self.trs) / 14.0
            elif len(self.trs) > 14:
                self._atr = (self._atr * 13.0 + tr) / 14.0
        self._prev_close = c
        self.vols.append(float(bar.get("volume", 0.0)))

    def rsi(self) -> float | None:
        return self.rsi_hist[-1] if self.rsi_hist else None

    def vol_sma(self) -> float | None:
        return statistics.fmean(self.vols[-20:]) if len(self.vols) >= 20 else None

    def atr(self) -> float | None:
        return self._atr if len(self.trs) >= 14 else None

    def ema50_flat(self, lag: int) -> bool:
        return (len(self.e50_hist) > lag
                and self.e50_hist[-1] <= self.e50_hist[-1 - lag])


def _daily_arrays(d1: list[dict], sp: ShortSpec) -> dict[str, list]:
    """Per-day context, oldest first, aligned with ``d1``: EMA200, the
    rolling support low S, its touch count, the 26-week low SW and the
    Wilder ATR14 of the daily bars."""
    ema200: list[float | None] = []
    roll10: list[float | None] = []
    touches: list[int | None] = []
    sw: list[float | None] = []
    atr14: list[float | None] = []
    lows = [b["low"] for b in d1]
    e: float | None = None
    k = 2.0 / 201.0
    trs: list[float] = []
    a: float | None = None
    for i, b in enumerate(d1):
        c = b["close"]
        e = float(c) if e is None else c * k + e * (1 - k)
        ema200.append(e)
        if i >= sp.support_days - 1:
            s = min(lows[i - sp.support_days + 1: i + 1])
            roll10.append(s)
            if i >= sp.touch_days - 1:
                touches.append(sum(
                    1 for j in range(i - sp.touch_days + 1, i + 1)
                    if lows[j] <= s * (1 + sp.touch_tol)))
            else:
                touches.append(None)
        else:
            roll10.append(None)
            touches.append(None)
        sw.append(min(lows[i - sp.weekly_days + 1: i + 1])
                  if i >= sp.weekly_days - 1 else None)
        if i:
            prev = d1[i - 1]["close"]
            tr = max(b["high"] - b["low"], abs(b["high"] - prev),
                     abs(b["low"] - prev))
            trs.append(tr)
            if len(trs) == 14:
                a = sum(trs) / 14.0
            elif len(trs) > 14:
                a = (a * 13.0 + tr) / 14.0
        atr14.append(a)
    return {"ema200": ema200, "roll10": roll10, "touches": touches,
            "sw": sw, "atr14": atr14}


def _be_frac(nights: int, sp: ShortSpec) -> float:
    """Sliding breakeven stop (fraction over entry) by cumulative nights:
    +1.5 % for nights 1-5, then +1.6/1.7/1.8 % on nights 6/7/8."""
    if nights >= sp.max_nights:
        return sp.be_fracs[3]
    if nights == 7:
        return sp.be_fracs[2]
    if nights == 6:
        return sp.be_fracs[1]
    return sp.be_fracs[0]


def _nav_factor(pos: dict, price: float) -> float:
    """BTC1S NAV factor at ``price``: -1x daily replication since the
    00:00 UTC reset (pos['F'] holds the chain up to the reset,
    pos['p_ds'] the day-start underlying price)."""
    f = pos["F"] * (2.0 - price / pos["p_ds"])
    return f if f > 0 else 0.0


def _day_start_price(h4: list[dict], i: int) -> float:
    """The current day's start price for the BTC1S NAV chain: the close of
    the most recent bar that closed at 00:00 UTC. The entry bar itself
    when it closes at midnight (the position then lives in the fresh
    day and skips tonight's fee: the "enter just after 23:05 CET"
    economics of the spec)."""
    b = h4[i]
    if b["ts"] % SHORT_DAY == 72000:
        return b["close"]
    j = i - 1
    while j >= 0 and h4[j]["ts"] % SHORT_DAY != 72000:
        j -= 1
    return h4[j]["close"] if j >= 0 else b["open"]


def _short_enter(b: dict, i: int, mode: str, s: float, v_ratio: float,
                 rsi: float, ind: ShortH4, daily: dict, d_ptr: int,
                 cash: float, sp: ShortSpec, p_ds: float,
                 struct_stop: float | None = None,
                 wick_frac: float | None = None) -> dict:
    """Build the BTC1S position opened at the close of bar ``i`` (0 %
    entry fee). Sizing: 2 % of capital vs the 5.3 % worst-case net loss,
    capped at 50 EUR (the API key's daily buy limit). ``p_ds`` = the
    current day's start price (see _day_start_price)."""
    notional = min(sp.risk_frac * cash / sp.worst_loss_frac,
                   sp.notional_cap, cash)
    e_price = float(b["close"])
    atr4 = ind.atr() or 0.0
    cat_frac = min(max(sp.cat_min, sp.cat_atr_mult * atr4 / e_price)
                   if e_price > 0 else sp.cat_min, sp.cat_max)
    atr1d = daily["atr14"][d_ptr] or 0.0
    sw = daily["sw"][d_ptr]
    lo = e_price * (1 - sp.tp2_bounds[1])
    hi = e_price * (1 - sp.tp2_bounds[0])
    if sw is not None and lo <= sw * sp.tp2_anchor_prem <= hi:
        tp2 = min(max(sw * sp.tp2_anchor_prem, lo), hi)
    else:
        tp2 = min(max(e_price - sp.tp2_atr_mult * atr1d, lo), hi)
    # BTC1S NAV chain: the -1x daily replication resets at 00:00 UTC.
    # p_ds = the current day's start price = the close of the last bar
    # that closed at midnight (the entry bar itself when it closes at
    # 00:00 UTC: entering then skips tonight's fee, exactly the "enter
    # just after 23:05 CET" economics of the spec). The buy spends the
    # notional (0 % entry fee on BTC1S).
    return {
        "mode": mode, "S": s, "E": e_price,
        "entry_ts": b["ts"], "entry_i": i,
        "vol_ratio": v_ratio, "rsi_entry": rsi, "wick_frac": wick_frac,
        "notional": notional, "cash_before": cash,
        "cash_after": cash - notional,
        "cat": e_price * (1 + cat_frac),
        "tp1": e_price * (1 - sp.tp1_frac), "tp2": tp2,
        "struct_stop": struct_stop if struct_stop is not None
        else s * (1 + sp.struct_prem),
        "leg1_open": True, "leg2_open": True, "leg1": None, "leg2": None,
        "nights": 0, "nights_tp1": None, "be_floor": 0.0, "ext_taken": False,
        "p_ds": p_ds,
        "F": 1.0 / (2.0 - e_price / p_ds) if p_ds else 1.0,
    }


def _short_exit(pos: dict, b: dict, price: float | None, reason: str,
                sp: ShortSpec, legs: tuple[str, ...]) -> None:
    """Close the given legs at ``price`` (underlying BTC/EUR level; 1 %
    exit fee per leg). ``price`` None = the -50 % NAV forced close."""
    share_f = 0.5 if price is None else _nav_factor(pos, price)
    share_f = max(share_f, 0.0)
    for leg in legs:
        if not pos[f"{leg}_open"]:
            continue
        proceeds = pos["notional"] * 0.5 * share_f * (1 - sp.fee_out)
        pos[f"{leg}_open"] = False
        pos["cash_after"] += proceeds
        pos[leg] = {"ts": b["ts"],
                    "price": round(price, 2) if price is not None else None,
                    "reason": reason,
                    "proceeds_eur": round(proceeds, 2)}


def _short_finalize(trades: list, pos: dict, b: dict, i: int) -> None:
    """Record the completed two-leg trade once both legs are closed."""
    cash = pos["cash_after"]
    pnl = cash - pos["cash_before"]
    trades.append({
        "entry_ts": pos["entry_ts"], "exit_ts": b["ts"],
        "entry": round(pos["E"], 2), "mode": pos["mode"],
        "S": round(pos["S"], 2),
        "vol_ratio": round(pos["vol_ratio"], 3),
        "rsi_entry": round(pos["rsi_entry"], 1),
        "wick_frac": pos["wick_frac"],
        "cat": round(pos["cat"], 2),
        "tp1": round(pos["tp1"], 2), "tp2": round(pos["tp2"], 2),
        "nights": pos["nights"], "bars_held": i - pos["entry_i"],
        "notional_eur": round(pos["notional"], 2),
        "legs": {"leg1": pos["leg1"], "leg2": pos["leg2"]},
        "pnl_eur": round(pnl, 2),
        "pct_on_notional": round(pnl / pos["notional"] * 100, 3),
    })


def simulate_short_breakdown(h4: list[dict], d1: list[dict], cfg,
                             spec: ShortSpec | None = None) -> dict[str, Any]:
    """One pass of the pre-registered Trend-Filtered Breakdown study.

    ``h4``: closed H4 bars with OHLCV (Fusion venue candles or the Yahoo
    1h aggregation), oldest first. ``d1``: closed daily bars. The engine
    is pure; every level is an underlying BTC/EUR price, the P/L runs
    through the BTC1S -1x daily-replication NAV with its exact costs.
    """
    sp = spec or ShortSpec()
    daily = _daily_arrays(d1, sp)
    ind = ShortH4()
    cash = cfg.max_notional_eur
    peak = cash
    max_dd = 0.0
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    pending: dict[str, Any] | None = None
    d_ptr = -1
    last_entry_day: str | None = None
    diag = {"regime_bars": 0, "breakdown_bars": 0, "touch_rejects": 0,
            "potential_rejects": 0, "rsi_rejects": 0, "vol_floor_rejects": 0,
            "retest_expired": 0, "retest_cancelled": 0, "retest_triggers": 0,
            "retest_wick_below_40pct": 0, "climax_expired": 0,
            "climax_cancelled": 0, "climax_triggers": 0,
            "rearmed_breakdowns": 0, "regime_cancels": 0,
            "one_per_day_skips": 0}
    eq_points: list[tuple[int, float]] = []
    first_trade_i: int | None = None

    def regime_ok() -> bool:
        if d_ptr + 1 < SHORT_DAILY_WARMUP:
            return False
        return (d1[d_ptr]["close"] < daily["ema200"][d_ptr]
                and ind.ema50_flat(sp.ema50_lag))

    def open_share(p: dict) -> float:
        return (0.5 if p["leg1_open"] else 0.0) + \
               (0.5 if p["leg2_open"] else 0.0)

    for i, b in enumerate(h4):
        # mark-to-market of the previous midnight close (state now final)
        if i and h4[i - 1]["ts"] % SHORT_DAY == 72000:
            prev = h4[i - 1]
            eqv = cash
            if pos is not None:
                eqv = pos["cash_after"] + pos["notional"] * open_share(pos) \
                    * _nav_factor(pos, prev["close"])
            peak = max(peak, eqv)
            max_dd = max(max_dd, (peak - eqv) / peak if peak else 0.0)
            eq_points.append((prev["ts"], eqv))

        tc = b["ts"] + SHORT_H4
        ind.update(b)
        while d_ptr + 1 < len(d1) and d1[d_ptr + 1]["ts"] + SHORT_DAY <= tc:
            d_ptr += 1

        # ---- in position: manage the two legs -----------------------
        if pos is not None:
            e_price = pos["E"]
            # 1. catastrophe wick stop: the whole position at the stop
            #    level (worst NAV point of the bar = the underlying high)
            if b["high"] >= pos["cat"]:
                _short_exit(pos, b, pos["cat"], "catastrophe", sp,
                            ("leg1", "leg2"))
            # 1b. forced close at -50 % NAV (unreachable with a 4 %
            #     catastrophe stop; kept for completeness)
            elif _nav_factor(pos, b["high"]) <= 0.5:
                _short_exit(pos, b, None, "nav_forced", sp, ("leg1", "leg2"))
            # 2. TP wicks. TP1 first: -5 % sells 50 % of the position.
            elif pos["leg1_open"] and b["low"] <= pos["tp1"]:
                _short_exit(pos, b, pos["tp1"], "tp1", sp, ("leg1",))
                pos["nights_tp1"] = pos["nights"]
                if pos["nights"] >= 6:
                    pos["be_floor"] = sp.be_fracs[3]
            # leg 2: -12 % extension (the -10 % level breaks with volume
            # and a non-extreme RSI -> the target moves BEFORE any TP2
            # exit on that bar), then the TP2 exit itself.
            if (pos["leg2_open"] and not pos["leg1_open"]
                    and not pos["ext_taken"]
                    and b["low"] <= e_price * (1 - sp.tp2_bounds[1])):
                vs = ind.vol_sma()
                if (vs and b.get("volume", 0.0) > sp.tp2_ext_vol * vs
                        and (ind.rsi() or 0.0) > sp.tp2_ext_rsi_min):
                    pos["ext_taken"] = True
                    pos["tp2"] = e_price * (1 - sp.tp2_ext_frac)
            if pos["leg2_open"] and not pos["leg1_open"] \
                    and b["low"] <= pos["tp2"]:
                _short_exit(pos, b, pos["tp2"],
                            "tp2_ext" if pos["ext_taken"] else "tp2",
                            sp, ("leg2",))
            # 3. night accrual at the 00:00 UTC reset bar
            if (pos["leg1_open"] or pos["leg2_open"]) \
                    and b["ts"] % SHORT_DAY == 72000:
                pos["F"] *= (2.0 - b["close"] / pos["p_ds"])
                pos["F"] *= (1 - sp.fee_night)
                pos["nights"] += 1
                pos["p_ds"] = b["close"]
                if pos["nights"] >= sp.max_nights:
                    _short_exit(pos, b, b["close"], "time", sp,
                                ("leg1", "leg2"))
            # 4. close-based exits, in priority order: bullish RSI
            #    divergence, sliding breakeven, structural invalidation
            if pos["leg2_open"] and not pos["leg1_open"]:
                if i >= sp.div_window:
                    prev_idx = min(range(i - sp.div_window, i),
                                   key=lambda j: h4[j]["close"])
                    if (b["close"] <= e_price * (1 - sp.div_after_frac)
                            and b["close"] < min(x["close"]
                                                 for x in h4[i - sp.div_window:i])
                            and ind.rsi() is not None
                            and ind.rsi_hist[prev_idx] is not None
                            and ind.rsi() > ind.rsi_hist[prev_idx]):
                        _short_exit(pos, b, b["close"], "divergence", sp,
                                    ("leg2",))
                if pos["leg2_open"] and b["close"] > e_price * (
                        1 + max(_be_frac(pos["nights"], sp), pos["be_floor"])):
                    _short_exit(pos, b, b["close"], "breakeven", sp, ("leg2",))
            if pos["leg1_open"] and b["close"] > pos["struct_stop"]:
                _short_exit(pos, b, b["close"], "structure", sp,
                            ("leg1", "leg2"))

            if not pos["leg1_open"] and not pos["leg2_open"]:
                cash = pos["cash_after"]
                _short_finalize(trades, pos, b, i)
                pos = None
            continue

        # ---- idle or pending: regime gate --------------------------
        if not regime_ok():
            if pending is not None:
                pending = None
                diag["regime_cancels"] += 1
            continue
        if pos is None:
            diag["regime_bars"] += 1
        s = daily["roll10"][d_ptr]
        touches = daily["touches"][d_ptr]
        sw = daily["sw"][d_ptr]
        if s is None or touches is None or sw is None or i < SHORT_H4_WARMUP:
            continue
        vs = ind.vol_sma()
        rsi = ind.rsi()
        # a fresh qualifying breakdown bar (re)arms the entry state
        base_ok = (b["close"] <= s * (1 - sp.breakdown_pen)
                   and ind.e50 is not None and b["close"] < ind.e50)
        if base_ok and (rsi is None or not sp.rsi_lo <= rsi <= sp.rsi_hi):
            diag["rsi_rejects"] += 1
            base_ok = False
        if base_ok and touches < 2:
            diag["touch_rejects"] += 1
            base_ok = False
        if base_ok and not ((sw >= s * 0.999)
                            or ((s - sw) / s >= sp.min_potential)):
            diag["potential_rejects"] += 1
            base_ok = False
        if base_ok and (vs is None or vs <= 0
                        or b.get("volume", 0.0) < sp.vol_floor * vs):
            diag["vol_floor_rejects"] += 1
            base_ok = False

        if base_ok:
            if pending is not None:
                diag["rearmed_breakdowns"] += 1
            diag["breakdown_bars"] += 1
            v_ratio = b.get("volume", 0.0) / vs
            if sp.vol_imm_lo <= v_ratio <= sp.vol_imm_hi:
                pending = None
                if _day_id(b["ts"]) == last_entry_day:
                    diag["one_per_day_skips"] += 1
                    continue
                pos = _short_enter(b, i, "immediate", s, v_ratio, rsi,
                                   ind, daily, d_ptr, cash, sp,
                                   _day_start_price(h4, i))
                last_entry_day = _day_id(b["ts"])
                if first_trade_i is None:
                    first_trade_i = i
            elif v_ratio < sp.vol_imm_lo:
                pending = {"kind": "retest", "bd_i": i, "S": s,
                           "v_ratio": v_ratio, "rsi_bd": rsi}
            else:
                pending = {"kind": "climax", "bd_i": i, "S": s,
                           "v_ratio": v_ratio, "rsi_bd": rsi,
                           "clim_low": b["low"], "clim_high": b["high"],
                           "pull_high": b["high"]}
            continue

        if pending is None:
            continue
        # ---- pending retest / climax windows -----------------------
        age = i - pending["bd_i"]
        s_p = pending["S"]
        if pending["kind"] == "retest":
            if age > sp.retest_window:
                pending = None
                diag["retest_expired"] += 1
            elif b["close"] > s_p * (1 + sp.struct_prem):
                pending = None
                diag["retest_cancelled"] += 1
            elif (s_p * sp.retest_band[0] <= b["high"] <= s_p * sp.retest_band[1]
                    and b["close"] < s_p and rsi is not None
                    and rsi <= sp.retest_rsi_max):
                rng = (b["high"] - b["low"]) or 1e-12
                wick = (b["high"] - max(b["open"], b["close"])) / rng
                if wick < 0.4:
                    diag["retest_wick_below_40pct"] += 1
                diag["retest_triggers"] += 1
                if _day_id(b["ts"]) == last_entry_day:
                    diag["one_per_day_skips"] += 1
                else:
                    pos = _short_enter(b, i, "retest", s_p,
                                       pending["v_ratio"], rsi, ind,
                                       daily, d_ptr, cash, sp,
                                       _day_start_price(h4, i),
                                       wick_frac=round(wick, 3))
                    last_entry_day = _day_id(b["ts"])
                    if first_trade_i is None:
                        first_trade_i = i
                pending = None
        else:  # climax
            if b["high"] > pending["clim_high"]:
                pending = None
                diag["climax_cancelled"] += 1
            elif age > sp.pullback_window:
                pending = None
                diag["climax_expired"] += 1
            else:
                amp = pending["clim_high"] - pending["clim_low"]
                zone_low = pending["clim_low"] + sp.fib_lo * amp
                if ind.e20 is not None:
                    zone_low = min(zone_low, ind.e20)
                pending["pull_high"] = max(pending["pull_high"], b["high"])
                if (age >= sp.pullback_min_lag
                        and b["high"] >= zone_low
                        and b["close"] < b["open"]
                        and vs is not None and b.get("volume", 0.0) < vs
                        and rsi is not None
                        and sp.pullback_rsi_lo <= rsi <= sp.pullback_rsi_hi):
                    diag["climax_triggers"] += 1
                    if _day_id(b["ts"]) == last_entry_day:
                        diag["one_per_day_skips"] += 1
                    else:
                        pos = _short_enter(
                            b, i, "climax", s_p, pending["v_ratio"], rsi,
                            ind, daily, d_ptr, cash, sp,
                            _day_start_price(h4, i),
                            struct_stop=min(
                                pending["pull_high"] * (1 + sp.struct_prem),
                                b["close"] * (1 + sp.climax_stop_cap)))
                        last_entry_day = _day_id(b["ts"])
                        if first_trade_i is None:
                            first_trade_i = i
                    pending = None

    # a position still open at the end of data is closed at the last
    # close (marked as such: it is a simulation artifact, not a signal)
    if pos is not None and (pos["leg1_open"] or pos["leg2_open"]):
        legs = tuple(leg for leg in ("leg1", "leg2") if pos[f"{leg}_open"])
        _short_exit(pos, h4[-1], h4[-1]["close"], "end_of_data", sp, legs)
        cash = pos["cash_after"]
        _short_finalize(trades, pos, h4[-1], len(h4) - 1)
        pos = None

    # ---- report ----------------------------------------------------
    wins = [t for t in trades if t["pnl_eur"] > 0]
    by_mode: dict[str, dict[str, Any]] = {}
    for m in ("immediate", "retest", "climax"):
        sub = [t for t in trades if t["mode"] == m]
        by_mode[m] = {
            "trades": len(sub),
            "wins": sum(1 for t in sub if t["pnl_eur"] > 0),
            "pnl_eur": round(sum(t["pnl_eur"] for t in sub), 2),
        }
    yearly: dict[str, list[float]] = {}
    for ts, v in eq_points:
        yr = str(datetime.fromtimestamp(ts, timezone.utc).year)
        if yr not in yearly:
            yearly[yr] = [v, v]
        yearly[yr][1] = v
    exits: dict[str, int] = {}
    for t in trades:
        for leg in (t["legs"]["leg1"], t["legs"]["leg2"]):
            if leg:
                exits[leg["reason"]] = exits.get(leg["reason"], 0) + 1
    return {
        "budget_eur": cfg.max_notional_eur,
        "h4_bars": len(h4), "daily_bars": len(d1),
        "trading_start_utc": (
            datetime.fromtimestamp(
                h4[first_trade_i]["ts"], timezone.utc).isoformat()
            if first_trade_i is not None else None),
        "trades": len(trades), "wins": len(wins),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "total_pnl_eur": round(cash - cfg.max_notional_eur, 2),
        "return_pct": round((cash / cfg.max_notional_eur - 1) * 100, 2),
        "max_dd_pct": round(max_dd * 100, 2),
        "avg_nights": round(statistics.fmean(
            [t["nights"] for t in trades]), 1) if trades else None,
        "avg_pnl_eur": round(statistics.fmean(
            [t["pnl_eur"] for t in trades]), 2) if trades else None,
        "exits": exits,
        "modes": by_mode,
        "yearly_mtm_pct": {k: round((v[1] / v[0] - 1) * 100, 1)
                           for k, v in sorted(yearly.items())},
        "diagnostics": diag,
        "trade_log": trades,
    }


# ---------------------------------------------------------------------------
# Pre-registered variant v2 ("TFB-A/B"), locked 2026-12-05 from Clément's
# TradingView Pine v5 script and tested AS-IS - no tuning after the fact:
#   regime: last closed daily close < EMA200(1D) AND EMA50(4H) <= its
#           value 1 bar earlier (1-bar slope, not the 3-bar lag of v1);
#   S = lowest LOW (not close) of the last 10 closed days - no touch
#           count, no -0.1 % penetration buffer, no under-EMA50 check;
#   trigger: ta.crossunder semantics - close < S and close[1] > S[1];
#   single immediate entry class: volume in [1.2; 3.0] x SMA20 and
#           RSI14(4H) in [28; 45];
#   free space: (close - lowest low of the last 45 closed days) / close
#           >= 6 % (the script's 45-day window, NOT the 26-week SW);
#   Mode A: single TP at clamp(8; 10; 0.95 x free space) % below entry,
#           no TP1, structure stop active the whole trade;
#   Mode B: TP1 -5 % sells 50 %, then a PROFIT-LOCK trailing stop at
#           entry - (1.5 % + 0.1 % per night past night 5) and TP2 -9 %
#           fixed; the structure stop is disabled after TP1;
#   both: catastrophe wick stop max(3.5 %, 1.5 x ATR14 4H) capped 4 %,
#           RSI pivot-low (3/3) bullish divergence exit once the latent
#           gain >= 6 %, time stop 8 nights at the 00:00 UTC reset;
#   sizing: 100 % of equity per trade (the script's "backtest pur").
# Costs stay the audited real-world ones: 0 % entry, 1 % per exit leg,
# 0.10 % per night, BTC1S -1x daily-replication NAV chain.

@dataclass(frozen=True)
class ShortSpecV2:
    ema50_lag: int = 1
    support_days: int = 10
    major_days: int = 45
    min_space: float = 0.06
    rsi_lo: float = 28.0
    rsi_hi: float = 45.0
    vol_lo: float = 1.2
    vol_hi: float = 3.0
    struct_prem: float = 0.005
    cat_min: float = 0.035
    cat_atr_mult: float = 1.5
    cat_max: float = 0.04
    tp1_frac: float = 0.05
    tp2_frac_b: float = 0.09
    tp2_lo: float = 0.08
    tp2_hi: float = 0.10
    tp2_space_mult: float = 0.95
    be_base: float = 0.015
    be_night: float = 0.001
    be_free_nights: int = 5
    div_gain: float = 0.06
    div_left: int = 3
    div_right: int = 3
    max_nights: int = 8
    fee_out: float = 0.01
    fee_night: float = 0.001


def _daily_arrays_v2(d1: list[dict], sp: ShortSpecV2) -> dict[str, list]:
    """Per-day context for the v2 variant, oldest first: EMA200 (same
    formula as v1) and the rolling lowest LOW of the last 10 and 45
    closed days (the Pine script's ta.lowest(low, n)[1])."""
    ema200: list[float] = []
    roll10: list[float | None] = []
    roll45: list[float | None] = []
    lows = [b["low"] for b in d1]
    e: float | None = None
    k = 2.0 / 201.0
    for i, b in enumerate(d1):
        c = b["close"]
        e = float(c) if e is None else c * k + e * (1 - k)
        ema200.append(e)
        roll10.append(min(lows[i - sp.support_days + 1: i + 1])
                      if i >= sp.support_days - 1 else None)
        roll45.append(min(lows[i - sp.major_days + 1: i + 1])
                      if i >= sp.major_days - 1 else None)
    return {"ema200": ema200, "roll10": roll10, "roll45": roll45}


def _v2_exit(pos: dict, b: dict, price: float, reason: str,
             sp: ShortSpecV2, legs: tuple[str, ...]) -> None:
    """Close the given legs at ``price`` (1 % exit fee per leg, NAV
    factor chained at the underlying level)."""
    f = max(_nav_factor(pos, price), 0.0)
    for leg in legs:
        if not pos[f"{leg}_open"]:
            continue
        proceeds = pos["notional"] * pos["leg_share"][leg] * f \
            * (1 - sp.fee_out)
        pos[f"{leg}_open"] = False
        pos["cash_after"] += proceeds
        pos[leg] = {"ts": b["ts"], "price": round(price, 2),
                    "reason": reason, "proceeds_eur": round(proceeds, 2)}


def _v2_finalize(trades: list, pos: dict, b: dict, i: int) -> None:
    """Record the completed v2 trade once all legs are closed."""
    pnl = pos["cash_after"] - pos["cash_before"]
    trades.append({
        "entry_ts": pos["entry_ts"], "exit_ts": b["ts"],
        "entry": round(pos["E"], 2), "mode": pos["mode"],
        "S": round(pos["S"], 2),
        "vol_ratio": round(pos["vol_ratio"], 3),
        "rsi_entry": round(pos["rsi_entry"], 1),
        "free_space_pct": round(pos["free_space"] * 100, 2),
        "tp2_frac_pct": round(pos["tp2_frac"] * 100, 2),
        "cat": round(pos["cat"], 2),
        "tp1": round(pos["tp1"], 2) if pos["tp1"] is not None else None,
        "tp2": round(pos["tp2"], 2),
        "nights": pos["nights"], "bars_held": i - pos["entry_i"],
        "notional_eur": round(pos["notional"], 2),
        "legs": {"leg1": pos["leg1"], "leg2": pos["leg2"]},
        "pnl_eur": round(pnl, 2),
        "pct_on_notional": round(pnl / pos["notional"] * 100, 3),
    })


def simulate_short_v2(h4: list[dict], d1: list[dict], cfg,
                      mode: str = "A",
                      spec: ShortSpecV2 | None = None) -> dict[str, Any]:
    """One pass of the pre-registered v2 variant (Mode A or B). Same
    audited data layer and cost model as v1; the rules above are the
    Pine script's, translated mechanically."""
    sp = spec or ShortSpecV2()
    daily = _daily_arrays_v2(d1, sp)
    ind = ShortH4()
    cash = cfg.max_notional_eur
    peak = cash
    max_dd = 0.0
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    d_ptr = -1
    diag = {"regime_bars": 0, "breakdown_bars": 0, "no_cross_skips": 0,
            "rsi_rejects": 0, "vol_rejects": 0, "space_rejects": 0}
    eq_points: list[tuple[int, float]] = []
    first_trade_i: int | None = None
    prev_close: float | None = None
    prev_s: float | None = None
    last_pivot: tuple[float, float] | None = None
    bull_div = False

    def open_share(p: dict) -> float:
        return sum(p["leg_share"][leg] for leg in ("leg1", "leg2")
                   if p[f"{leg}_open"])

    for i, b in enumerate(h4):
        if i and h4[i - 1]["ts"] % SHORT_DAY == 72000:
            prev = h4[i - 1]
            eqv = cash
            if pos is not None:
                eqv = pos["cash_after"] + pos["notional"] * open_share(pos) \
                    * _nav_factor(pos, prev["close"])
            peak = max(peak, eqv)
            max_dd = max(max_dd, (peak - eqv) / peak if peak else 0.0)
            eq_points.append((prev["ts"], eqv))

        tc = b["ts"] + SHORT_H4
        ind.update(b)
        while d_ptr + 1 < len(d1) and d1[d_ptr + 1]["ts"] + SHORT_DAY <= tc:
            d_ptr += 1

        # crossunder state (evaluated on every bar, as in the script)
        s_now = daily["roll10"][d_ptr] if d_ptr >= 0 else None
        cross = (s_now is not None and prev_close is not None
                 and prev_s is not None
                 and b["close"] < s_now and prev_close > prev_s)

        # global RSI pivot-low tracker (Pine: ta.pivotlow(rsi, 3, 3))
        bull_div = False
        j = i - sp.div_right
        if j >= sp.div_left and ind.rsi_hist[j] is not None:
            vals_ok = all(ind.rsi_hist[j - k] is not None
                          and ind.rsi_hist[j + k] is not None
                          for k in range(1, sp.div_left + 1))
            if vals_ok:
                rj = ind.rsi_hist[j]
                if all(rj < ind.rsi_hist[j - k] for k in range(1, sp.div_left + 1)) \
                        and all(rj < ind.rsi_hist[j + k]
                                for k in range(1, sp.div_right + 1)):
                    if (last_pivot is not None
                            and h4[j]["low"] < last_pivot[0]
                            and rj > last_pivot[1]):
                        bull_div = True
                    last_pivot = (h4[j]["low"], rj)

        if pos is not None:
            e = pos["E"]
            # 1. catastrophe wick (the whole open position; in Mode B
            #    only before TP1 - after TP1 the profit-lock stop rules)
            if not pos["tp1_hit"] and b["high"] >= pos["cat"]:
                _v2_exit(pos, b, pos["cat"], "catastrophe", sp,
                         tuple(l for l in ("leg1", "leg2")
                               if pos[f"{l}_open"]))
            else:
                # 2. TP1 wick (Mode B): -5 % sells 50 %
                if (pos["tp1"] is not None and not pos["tp1_hit"]
                        and pos["leg1_open"]
                        and b["low"] <= pos["tp1"]):
                    _v2_exit(pos, b, pos["tp1"], "tp1", sp, ("leg1",))
                    pos["tp1_hit"] = True
                    pos["nights_tp1"] = pos["nights"]
                # 3. profit-lock trailing stop (Mode B after TP1): a
                #    wick at entry - (1.5 % + 0.1 %/night past night 5)
                if pos["tp1_hit"] and pos["leg2_open"]:
                    be_frac = sp.be_base + sp.be_night * max(
                        0, pos["nights"] - sp.be_free_nights)
                    if b["high"] >= e * (1 - be_frac):
                        _v2_exit(pos, b, e * (1 - be_frac), "breakeven",
                                 sp, ("leg2",))
                # 4. TP2 wick
                if pos["leg2_open"] and b["low"] <= pos["tp2"]:
                    _v2_exit(pos, b, pos["tp2"], "tp2", sp, ("leg2",))
                if pos["leg1_open"] and not pos["leg2_open"] \
                        and b["low"] <= pos["tp2"]:
                    _v2_exit(pos, b, pos["tp2"], "tp2", sp, ("leg1",))
            # 5. night accrual at the 00:00 UTC reset + time stop
            if open_share(pos) > 0 and b["ts"] % SHORT_DAY == 72000:
                pos["F"] *= (2.0 - b["close"] / pos["p_ds"])
                pos["F"] *= (1 - sp.fee_night)
                pos["nights"] += 1
                pos["p_ds"] = b["close"]
                if pos["nights"] >= sp.max_nights:
                    _v2_exit(pos, b, b["close"], "time", sp,
                             tuple(l for l in ("leg1", "leg2")
                                   if pos[f"{l}_open"]))
            # 6. close-based exits: structure (disabled after TP1),
            #    then the RSI-pivot divergence exit once >= +6 % latent
            if not pos["tp1_hit"] and open_share(pos) > 0 \
                    and b["close"] > pos["struct_stop"]:
                _v2_exit(pos, b, b["close"], "structure", sp,
                         tuple(l for l in ("leg1", "leg2")
                               if pos[f"{l}_open"]))
            if (bull_div and open_share(pos) > 0
                    and (e - b["close"]) / e >= sp.div_gain):
                _v2_exit(pos, b, b["close"], "divergence", sp,
                         tuple(l for l in ("leg1", "leg2")
                               if pos[f"{l}_open"]))
            if open_share(pos) <= 0:
                cash = pos["cash_after"]
                _v2_finalize(trades, pos, b, i)
                pos = None
            prev_close = b["close"]
            prev_s = s_now
            continue

        # ---- idle: the signal gates --------------------------------
        if s_now is not None:
            below = b["close"] < s_now and prev_close is not None \
                and prev_close > (prev_s if prev_s is not None else s_now)
            if b["close"] < s_now and not below:
                diag["no_cross_skips"] += 1
        if cross:
            in_regime = (d_ptr + 1 >= SHORT_DAILY_WARMUP
                         and d1[d_ptr]["close"] < daily["ema200"][d_ptr]
                         and ind.ema50_flat(sp.ema50_lag))
            if in_regime and i >= SHORT_H4_WARMUP:
                diag["regime_bars"] += 1
                diag["breakdown_bars"] += 1
                vs = ind.vol_sma()
                rsi = ind.rsi()
                m = daily["roll45"][d_ptr]
                space = ((b["close"] - m) / b["close"]
                         if (m is not None and b["close"] > 0) else None)
                if rsi is None or not sp.rsi_lo <= rsi <= sp.rsi_hi:
                    diag["rsi_rejects"] += 1
                elif vs is None or vs <= 0:
                    diag["vol_rejects"] += 1
                else:
                    v_ratio = b.get("volume", 0.0) / vs
                    if not sp.vol_lo <= v_ratio <= sp.vol_hi:
                        diag["vol_rejects"] += 1
                    elif space is None or space < sp.min_space:
                        diag["space_rejects"] += 1
                    else:
                        e = float(b["close"])
                        atr4 = ind.atr() or 0.0
                        cat_frac = (min(max(sp.cat_min,
                                            sp.cat_atr_mult * atr4 / e),
                                       sp.cat_max) if e > 0 else sp.cat_min)
                        tp2_frac = (min(sp.tp2_hi, max(sp.tp2_lo,
                                     sp.tp2_space_mult * space))
                                    if mode == "A" else sp.tp2_frac_b)
                        pos = {
                            "mode": mode, "S": s_now, "E": e,
                            "entry_ts": b["ts"], "entry_i": i,
                            "vol_ratio": v_ratio, "rsi_entry": rsi,
                            "free_space": space, "tp2_frac": tp2_frac,
                            "notional": cash, "cash_before": cash,
                            "cash_after": 0.0,
                            "cat": e * (1 + cat_frac),
                            "tp1": e * (1 - sp.tp1_frac) if mode == "B"
                            else None,
                            "tp2": e * (1 - tp2_frac),
                            "struct_stop": s_now * (1 + sp.struct_prem),
                            "leg_share": ({"leg1": 1.0, "leg2": 0.0}
                                          if mode == "A"
                                          else {"leg1": 0.5, "leg2": 0.5}),
                            "leg1_open": True, "leg2_open": mode == "B",
                            "leg1": None, "leg2": None,
                            "nights": 0, "nights_tp1": None,
                            "tp1_hit": False,
                            "p_ds": _day_start_price(h4, i),
                            "F": 1.0,
                        }
                        pos["F"] = (1.0 / (2.0 - e / pos["p_ds"])
                                    if pos["p_ds"] else 1.0)
                        if first_trade_i is None:
                            first_trade_i = i
        prev_close = b["close"]
        prev_s = s_now

    if pos is not None and open_share(pos) > 0:
        legs = tuple(l for l in ("leg1", "leg2") if pos[f"{l}_open"])
        _v2_exit(pos, h4[-1], h4[-1]["close"], "end_of_data", sp, legs)
        cash = pos["cash_after"]
        _v2_finalize(trades, pos, h4[-1], len(h4) - 1)
        pos = None

    wins = [t for t in trades if t["pnl_eur"] > 0]
    yearly: dict[str, list[float]] = {}
    for ts, v in eq_points:
        yr = str(datetime.fromtimestamp(ts, timezone.utc).year)
        if yr not in yearly:
            yearly[yr] = [v, v]
        yearly[yr][1] = v
    exits: dict[str, int] = {}
    for t in trades:
        for leg in (t["legs"]["leg1"], t["legs"]["leg2"]):
            if leg:
                exits[leg["reason"]] = exits.get(leg["reason"], 0) + 1
    return {
        "mode": mode, "budget_eur": cfg.max_notional_eur,
        "sizing": "100_pct_equity",
        "h4_bars": len(h4), "daily_bars": len(d1),
        "trading_start_utc": (
            datetime.fromtimestamp(
                h4[first_trade_i]["ts"], timezone.utc).isoformat()
            if first_trade_i is not None else None),
        "trades": len(trades), "wins": len(wins),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "total_pnl_eur": round(cash - cfg.max_notional_eur, 2),
        "return_pct": round((cash / cfg.max_notional_eur - 1) * 100, 2),
        "max_dd_pct": round(max_dd * 100, 2),
        "avg_nights": round(statistics.fmean(
            [t["nights"] for t in trades]), 1) if trades else None,
        "avg_pnl_eur": round(statistics.fmean(
            [t["pnl_eur"] for t in trades]), 2) if trades else None,
        "exits": exits,
        "yearly_mtm_pct": {k: round((v[1] / v[0] - 1) * 100, 1)
                           for k, v in sorted(yearly.items())},
        "diagnostics": diag,
        "trade_log": trades,
    }


# ---------------------------------------------------------------------------
# Pre-registered v3 batch (2026-12-05). Mechanism-driven from the v1/v2
# diagnosis (every short entry sat on a local flush low and was bought
# back within days: 10/10 structural stops swept, 0/4 TP1 reached), so
# two ablations, no retuning of any pre-existing number:
#   V3-S "follow-through short" (BTC1S): the v2-B signal and exit stack
#     UNCHANGED, but the entry is confirmed - the position opens only
#     when a subsequent H4 close breaks BELOW the breakdown bar's low
#     (proof of continuation) within ft_window=18 bars (3 days, the
#     observed rally-trap resolution time), else the signal expires;
#     cancelled by a close above S x 1.005 or a regime flip.
#   V3-L "flush-long" (spot BTC): the INVERTED signal - buy the same
#     capitulation breakdown bar (same crossunder of the 10-day low,
#     same RSI14 4H in [28;45] and volume in [1.2;3.0]x SMA20; no
#     regime gate, no space gate, so the class is also testable in
#     bull-regime dips), spot costs 1 % per side, no NAV drag, no
#     night fee. Exits: catastrophe-mirror wick stop
#     max(3.5 %, 1.5 x ATR14 4H) capped 4 %, 8-night time stop, and a
#     take-profit by mode: "ema20_tp" (reversion to the previous bar's
#     EMA20 4H, the short-term mean), "tp5" (fixed +5 %, mirror of the
#     short TP1), "hold8" (no TP: raw drift probe). Same-bar conflicts
#     resolve pessimistically (stop wick first).
# Period split (pre-registered): SHORT_STUDY_DESIGN_START is the first
# bar of the v1/v2 window - the results consulted while designing this
# batch. Everything before it is a validation period never consulted by
# the short studies; both periods are reported separately and a live
# go would require the validation period to be positive too.
# Nothing below may be tuned after the results are read.
# ---------------------------------------------------------------------------

SHORT_STUDY_DESIGN_START = 1743681600   # 2025-04-03T12:00Z (first v1 bar)


@dataclass(frozen=True)
class ShortSpecV3(ShortSpecV2):
    """v2 Mode-B spec inherited UNCHANGED plus the single pre-registered
    v3 constant: the follow-through confirmation window."""
    ft_window: int = 18


def _v3_split_stats(trades: list[dict]) -> dict[str, Any]:
    """Pre-registered validation/design split of a trade log."""
    def agg(ts: list[dict]) -> dict[str, Any]:
        if not ts:
            return {"trades": 0, "wins": 0, "pnl_eur": 0.0}
        wins = [t for t in ts if t["pnl_eur"] > 0]
        return {"trades": len(ts), "wins": len(wins),
                "win_rate": round(len(wins) / len(ts) * 100, 1),
                "pnl_eur": round(sum(t["pnl_eur"] for t in ts), 2)}
    return {
        "validation_pre_2025_04": agg(
            [t for t in trades if t["entry_ts"] < SHORT_STUDY_DESIGN_START]),
        "design_since_2025_04": agg(
            [t for t in trades if t["entry_ts"] >= SHORT_STUDY_DESIGN_START]),
    }


def simulate_short_v3(h4: list[dict], d1: list[dict], cfg,
                      spec: ShortSpecV3 | None = None) -> dict[str, Any]:
    """One pass of the pre-registered V3-S follow-through short (BTC1S):
    the v2-B signal, entry only on a confirmed continuation close."""
    sp = spec or ShortSpecV3()
    daily = _daily_arrays_v2(d1, sp)
    ind = ShortH4()
    cash = cfg.max_notional_eur
    peak = cash
    max_dd = 0.0
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    pending: dict[str, Any] | None = None
    d_ptr = -1
    diag = {"regime_bars": 0, "breakdown_bars": 0, "no_cross_skips": 0,
            "rsi_rejects": 0, "vol_rejects": 0, "space_rejects": 0,
            "ft_armed": 0, "ft_cancelled": 0, "ft_regime_cancels": 0,
            "ft_expired": 0, "ft_entries": 0}
    eq_points: list[tuple[int, float]] = []
    first_trade_i: int | None = None
    prev_close: float | None = None
    prev_s: float | None = None
    last_pivot: tuple[float, float] | None = None
    bull_div = False

    def open_share(p: dict) -> float:
        return sum(p["leg_share"][leg] for leg in ("leg1", "leg2")
                   if p[f"{leg}_open"])

    for i, b in enumerate(h4):
        if i and h4[i - 1]["ts"] % SHORT_DAY == 72000:
            prev = h4[i - 1]
            eqv = cash
            if pos is not None:
                eqv = pos["cash_after"] + pos["notional"] * open_share(pos) \
                    * _nav_factor(pos, prev["close"])
            peak = max(peak, eqv)
            max_dd = max(max_dd, (peak - eqv) / peak if peak else 0.0)
            eq_points.append((prev["ts"], eqv))

        tc = b["ts"] + SHORT_H4
        ind.update(b)
        while d_ptr + 1 < len(d1) and d1[d_ptr + 1]["ts"] + SHORT_DAY <= tc:
            d_ptr += 1

        s_now = daily["roll10"][d_ptr] if d_ptr >= 0 else None
        cross = (s_now is not None and prev_close is not None
                 and prev_s is not None
                 and b["close"] < s_now and prev_close > prev_s)

        bull_div = False
        j = i - sp.div_right
        if j >= sp.div_left and ind.rsi_hist[j] is not None:
            vals_ok = all(ind.rsi_hist[j - k] is not None
                          and ind.rsi_hist[j + k] is not None
                          for k in range(1, sp.div_left + 1))
            if vals_ok:
                rj = ind.rsi_hist[j]
                if all(rj < ind.rsi_hist[j - k] for k in range(1, sp.div_left + 1)) \
                        and all(rj < ind.rsi_hist[j + k]
                                for k in range(1, sp.div_right + 1)):
                    if (last_pivot is not None
                            and h4[j]["low"] < last_pivot[0]
                            and rj > last_pivot[1]):
                        bull_div = True
                    last_pivot = (h4[j]["low"], rj)

        if pos is not None:
            e = pos["E"]
            if not pos["tp1_hit"] and b["high"] >= pos["cat"]:
                _v2_exit(pos, b, pos["cat"], "catastrophe", sp,
                         tuple(l for l in ("leg1", "leg2")
                               if pos[f"{l}_open"]))
            else:
                if (pos["tp1"] is not None and not pos["tp1_hit"]
                        and pos["leg1_open"]
                        and b["low"] <= pos["tp1"]):
                    _v2_exit(pos, b, pos["tp1"], "tp1", sp, ("leg1",))
                    pos["tp1_hit"] = True
                    pos["nights_tp1"] = pos["nights"]
                if pos["tp1_hit"] and pos["leg2_open"]:
                    be_frac = sp.be_base + sp.be_night * max(
                        0, pos["nights"] - sp.be_free_nights)
                    if b["high"] >= e * (1 - be_frac):
                        _v2_exit(pos, b, e * (1 - be_frac), "breakeven",
                                 sp, ("leg2",))
                if pos["leg2_open"] and b["low"] <= pos["tp2"]:
                    _v2_exit(pos, b, pos["tp2"], "tp2", sp, ("leg2",))
                if pos["leg1_open"] and not pos["leg2_open"] \
                        and b["low"] <= pos["tp2"]:
                    _v2_exit(pos, b, pos["tp2"], "tp2", sp, ("leg1",))
            if open_share(pos) > 0 and b["ts"] % SHORT_DAY == 72000:
                pos["F"] *= (2.0 - b["close"] / pos["p_ds"])
                pos["F"] *= (1 - sp.fee_night)
                pos["nights"] += 1
                pos["p_ds"] = b["close"]
                if pos["nights"] >= sp.max_nights:
                    _v2_exit(pos, b, b["close"], "time", sp,
                             tuple(l for l in ("leg1", "leg2")
                                   if pos[f"{l}_open"]))
            if not pos["tp1_hit"] and open_share(pos) > 0 \
                    and b["close"] > pos["struct_stop"]:
                _v2_exit(pos, b, b["close"], "structure", sp,
                         tuple(l for l in ("leg1", "leg2")
                               if pos[f"{l}_open"]))
            if (bull_div and open_share(pos) > 0
                    and (e - b["close"]) / e >= sp.div_gain):
                _v2_exit(pos, b, b["close"], "divergence", sp,
                         tuple(l for l in ("leg1", "leg2")
                               if pos[f"{l}_open"]))
            if open_share(pos) <= 0:
                cash = pos["cash_after"]
                _v2_finalize(trades, pos, b, i)
                pos = None
            prev_close = b["close"]
            prev_s = s_now
            continue

        # ---- idle: pending follow-through, then the signal gates --------
        if pending is not None:
            if b["close"] > pending["S"] * (1 + sp.struct_prem):
                diag["ft_cancelled"] += 1
                pending = None
            elif not (d_ptr + 1 >= SHORT_DAILY_WARMUP
                      and d1[d_ptr]["close"] < daily["ema200"][d_ptr]):
                diag["ft_regime_cancels"] += 1
                pending = None
            elif b["close"] < pending["trigger_low"]:
                e = float(b["close"])
                atr4 = ind.atr() or 0.0
                cat_frac = (min(max(sp.cat_min,
                                    sp.cat_atr_mult * atr4 / e),
                               sp.cat_max) if e > 0 else sp.cat_min)
                pos = {
                    "mode": "FT", "S": pending["S"], "E": e,
                    "entry_ts": b["ts"], "entry_i": i,
                    "vol_ratio": pending["vol_ratio"],
                    "rsi_entry": pending["rsi_entry"],
                    "free_space": pending["free_space"],
                    "tp2_frac": sp.tp2_frac_b,
                    "notional": cash, "cash_before": cash,
                    "cash_after": 0.0,
                    "cat": e * (1 + cat_frac),
                    "tp1": e * (1 - sp.tp1_frac),
                    "tp2": e * (1 - sp.tp2_frac_b),
                    "struct_stop": pending["S"] * (1 + sp.struct_prem),
                    "leg_share": {"leg1": 0.5, "leg2": 0.5},
                    "leg1_open": True, "leg2_open": True,
                    "leg1": None, "leg2": None,
                    "nights": 0, "nights_tp1": None,
                    "tp1_hit": False,
                    "p_ds": _day_start_price(h4, i),
                    "F": 1.0,
                }
                pos["F"] = (1.0 / (2.0 - e / pos["p_ds"])
                            if pos["p_ds"] else 1.0)
                pending = None
                diag["ft_entries"] += 1
                if first_trade_i is None:
                    first_trade_i = i
            elif i >= pending["expires"]:
                diag["ft_expired"] += 1
                pending = None

        if s_now is not None and pending is None and pos is None:
            below = b["close"] < s_now and prev_close is not None \
                and prev_close > (prev_s if prev_s is not None else s_now)
            if b["close"] < s_now and not below:
                diag["no_cross_skips"] += 1
        if cross and pending is None:
            in_regime = (d_ptr + 1 >= SHORT_DAILY_WARMUP
                         and d1[d_ptr]["close"] < daily["ema200"][d_ptr]
                         and ind.ema50_flat(sp.ema50_lag))
            if in_regime and i >= SHORT_H4_WARMUP:
                diag["regime_bars"] += 1
                diag["breakdown_bars"] += 1
                vs = ind.vol_sma()
                rsi = ind.rsi()
                m = daily["roll45"][d_ptr]
                space = ((b["close"] - m) / b["close"]
                         if (m is not None and b["close"] > 0) else None)
                if rsi is None or not sp.rsi_lo <= rsi <= sp.rsi_hi:
                    diag["rsi_rejects"] += 1
                elif vs is None or vs <= 0:
                    diag["vol_rejects"] += 1
                else:
                    v_ratio = b.get("volume", 0.0) / vs
                    if not sp.vol_lo <= v_ratio <= sp.vol_hi:
                        diag["vol_rejects"] += 1
                    elif space is None or space < sp.min_space:
                        diag["space_rejects"] += 1
                    else:
                        pending = {
                            "S": s_now, "trigger_low": float(b["low"]),
                            "expires": i + sp.ft_window,
                            "vol_ratio": v_ratio, "rsi_entry": rsi,
                            "free_space": space, "arm_ts": b["ts"],
                        }
                        diag["ft_armed"] += 1
        prev_close = b["close"]
        prev_s = s_now

    if pos is not None and open_share(pos) > 0:
        legs = tuple(l for l in ("leg1", "leg2") if pos[f"{l}_open"])
        _v2_exit(pos, h4[-1], h4[-1]["close"], "end_of_data", sp, legs)
        cash = pos["cash_after"]
        _v2_finalize(trades, pos, h4[-1], len(h4) - 1)
        pos = None

    wins = [t for t in trades if t["pnl_eur"] > 0]
    yearly: dict[str, list[float]] = {}
    for ts, v in eq_points:
        yr = str(datetime.fromtimestamp(ts, timezone.utc).year)
        if yr not in yearly:
            yearly[yr] = [v, v]
        yearly[yr][1] = v
    exits: dict[str, int] = {}
    for t in trades:
        for leg in (t["legs"]["leg1"], t["legs"]["leg2"]):
            if leg:
                exits[leg["reason"]] = exits.get(leg["reason"], 0) + 1
    return {
        "mode": "FT", "budget_eur": cfg.max_notional_eur,
        "sizing": "100_pct_equity",
        "h4_bars": len(h4), "daily_bars": len(d1),
        "trading_start_utc": (
            datetime.fromtimestamp(
                h4[first_trade_i]["ts"], timezone.utc).isoformat()
            if first_trade_i is not None else None),
        "trades": len(trades), "wins": len(wins),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "total_pnl_eur": round(cash - cfg.max_notional_eur, 2),
        "return_pct": round((cash / cfg.max_notional_eur - 1) * 100, 2),
        "max_dd_pct": round(max_dd * 100, 2),
        "avg_nights": round(statistics.fmean(
            [t["nights"] for t in trades]), 1) if trades else None,
        "avg_pnl_eur": round(statistics.fmean(
            [t["pnl_eur"] for t in trades]), 2) if trades else None,
        "exits": exits,
        "yearly_mtm_pct": {k: round((v[1] / v[0] - 1) * 100, 1)
                           for k, v in sorted(yearly.items())},
        "diagnostics": diag,
        "split_period": _v3_split_stats(trades),
        "trade_log": trades,
    }


@dataclass(frozen=True)
class FlushLongSpec:
    """V3-L numbers: every constant is inherited from the pre-registered
    v1/v2 specs (RSI/vol gates, S length, catastrophe scale, 8 nights,
    +5 % mirror of the short TP1). No new tuned number."""
    support_days: int = 10
    rsi_lo: float = 28.0
    rsi_hi: float = 45.0
    vol_lo: float = 1.2
    vol_hi: float = 3.0
    cat_min: float = 0.035
    cat_atr_mult: float = 1.5
    cat_max: float = 0.04
    max_nights: int = 8
    tp5_frac: float = 0.05


FLUSH_LONG_MODES = ("ema20_tp", "tp5", "hold8")


def simulate_flush_long(h4: list[dict], d1: list[dict], cfg,
                        mode: str = "ema20_tp", fee_side: float = 0.01,
                        spec: FlushLongSpec | None = None) -> dict[str, Any]:
    """One pass of the pre-registered V3-L flush-long (spot BTC): buy the
    capitulation breakdown bar, spot costs only, TP by mode, mirror wick
    stop, 8-night time stop."""
    sp = spec or FlushLongSpec()
    daily = _daily_arrays_v2(d1, ShortSpecV2(support_days=sp.support_days))
    ind = ShortH4()
    cash = cfg.max_notional_eur
    peak = cash
    max_dd = 0.0
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    d_ptr = -1
    diag = {"cross_bars": 0, "rsi_rejects": 0, "vol_rejects": 0,
            "entries_bull": 0, "entries_bear": 0}
    eq_points: list[tuple[int, float]] = []
    first_trade_i: int | None = None
    prev_close: float | None = None
    prev_s: float | None = None

    for i, b in enumerate(h4):
        if i and h4[i - 1]["ts"] % SHORT_DAY == 72000:
            prev = h4[i - 1]
            eqv = cash
            if pos is not None and pos["open"]:
                eqv = pos["cash_after"] + pos["units"] * prev["close"]
            peak = max(peak, eqv)
            max_dd = max(max_dd, (peak - eqv) / peak if peak else 0.0)
            eq_points.append((prev["ts"], eqv))

        tc = b["ts"] + SHORT_H4
        ind.update(b)
        while d_ptr + 1 < len(d1) and d1[d_ptr + 1]["ts"] + SHORT_DAY <= tc:
            d_ptr += 1

        s_now = daily["roll10"][d_ptr] if d_ptr >= 0 else None
        cross = (s_now is not None and prev_close is not None
                 and prev_s is not None
                 and b["close"] < s_now and prev_close > prev_s)

        if pos is not None and pos["open"]:
            # 1. catastrophe-mirror wick stop (pessimistic on same-bar
            #    conflicts with the TP)
            if b["low"] <= pos["stop"]:
                price = pos["stop"]
                pos["open"] = False
                pos["cash_after"] += pos["units"] * price * (1 - fee_side)
                pos["exit"] = {"ts": b["ts"], "price": round(price, 2),
                               "reason": "stop"}
            else:
                # 2. take-profit by mode (gap-aware: a gap through the
                #    level fills at the open)
                tp = None
                if mode == "ema20_tp":
                    tp = ind.e20_hist[i - 1]
                elif mode == "tp5":
                    tp = pos["tp5"]
                if tp is not None:
                    if b["open"] >= tp:
                        price = float(b["open"])
                        pos["open"] = False
                        pos["cash_after"] += pos["units"] * price \
                            * (1 - fee_side)
                        pos["exit"] = {"ts": b["ts"],
                                       "price": round(price, 2),
                                       "reason": "tp_ema20"
                                       if mode == "ema20_tp" else "tp5"}
                    elif b["high"] >= tp:
                        price = float(tp)
                        pos["open"] = False
                        pos["cash_after"] += pos["units"] * price \
                            * (1 - fee_side)
                        pos["exit"] = {"ts": b["ts"],
                                       "price": round(price, 2),
                                       "reason": "tp_ema20"
                                       if mode == "ema20_tp" else "tp5"}
            # 3. night count + 8-night time stop (at the reset close)
            if pos["open"] and b["ts"] % SHORT_DAY == 72000:
                pos["nights"] += 1
                if pos["nights"] >= sp.max_nights:
                    price = float(b["close"])
                    pos["open"] = False
                    pos["cash_after"] += pos["units"] * price \
                        * (1 - fee_side)
                    pos["exit"] = {"ts": b["ts"], "price": round(price, 2),
                                   "reason": "time"}
            if not pos["open"]:
                pnl = pos["cash_after"] - pos["cash_before"]
                trades.append({
                    "entry_ts": pos["entry_ts"],
                    "exit_ts": pos["exit"]["ts"],
                    "entry": round(pos["E"], 2),
                    "exit": pos["exit"]["price"],
                    "S": round(pos["S"], 2),
                    "mode": mode, "regime": pos["regime"],
                    "vol_ratio": round(pos["vol_ratio"], 3),
                    "rsi_entry": round(pos["rsi_entry"], 1),
                    "free_space_pct": round(pos["free_space"] * 100, 2)
                    if pos["free_space"] is not None else None,
                    "stop": round(pos["stop"], 2),
                    "reason": pos["exit"]["reason"],
                    "nights": pos["nights"],
                    "bars_held": i - pos["entry_i"],
                    "invested_eur": round(pos["cash_before"], 2),
                    "pnl_eur": round(pnl, 2),
                    "pct_on_notional": round(
                        pnl / pos["cash_before"] * 100, 3),
                })
                cash = pos["cash_after"]
                pos = None
            prev_close = b["close"]
            prev_s = s_now
            continue

        # ---- idle: the (inverted) signal gates --------------------------
        if cross and i >= SHORT_H4_WARMUP and d_ptr + 1 >= SHORT_DAILY_WARMUP:
            diag["cross_bars"] += 1
            vs = ind.vol_sma()
            rsi = ind.rsi()
            if rsi is None or not sp.rsi_lo <= rsi <= sp.rsi_hi:
                diag["rsi_rejects"] += 1
            elif vs is None or vs <= 0:
                diag["vol_rejects"] += 1
            else:
                v_ratio = b.get("volume", 0.0) / vs
                if not sp.vol_lo <= v_ratio <= sp.vol_hi:
                    diag["vol_rejects"] += 1
                else:
                    e = float(b["close"])
                    atr4 = ind.atr() or 0.0
                    cat_frac = (min(max(sp.cat_min,
                                        sp.cat_atr_mult * atr4 / e),
                                   sp.cat_max) if e > 0 else sp.cat_min)
                    m = daily["roll45"][d_ptr]
                    regime = ("bull" if d1[d_ptr]["close"]
                              >= daily["ema200"][d_ptr] else "bear")
                    diag[f"entries_{regime}"] += 1
                    pos = {
                        "mode": mode, "S": s_now, "E": e,
                        "entry_ts": b["ts"], "entry_i": i,
                        "regime": regime,
                        "vol_ratio": v_ratio, "rsi_entry": rsi,
                        "free_space": ((e - m) / e if m is not None
                                       else None),
                        "units": cash * (1 - fee_side) / e,
                        "cash_before": cash, "cash_after": 0.0,
                        "stop": e * (1 - cat_frac),
                        "tp5": e * (1 + sp.tp5_frac),
                        "nights": 0, "open": True, "exit": None,
                    }
                    if first_trade_i is None:
                        first_trade_i = i
        prev_close = b["close"]
        prev_s = s_now

    if pos is not None and pos["open"]:
        price = float(h4[-1]["close"])
        pos["open"] = False
        pos["cash_after"] += pos["units"] * price * (1 - fee_side)
        pos["exit"] = {"ts": h4[-1]["ts"], "price": round(price, 2),
                       "reason": "end_of_data"}
        pnl = pos["cash_after"] - pos["cash_before"]
        trades.append({
            "entry_ts": pos["entry_ts"], "exit_ts": pos["exit"]["ts"],
            "entry": round(pos["E"], 2), "exit": pos["exit"]["price"],
            "S": round(pos["S"], 2), "mode": mode,
            "regime": pos["regime"],
            "vol_ratio": round(pos["vol_ratio"], 3),
            "rsi_entry": round(pos["rsi_entry"], 1),
            "free_space_pct": round(pos["free_space"] * 100, 2)
            if pos["free_space"] is not None else None,
            "stop": round(pos["stop"], 2),
            "reason": "end_of_data", "nights": pos["nights"],
            "bars_held": len(h4) - 1 - pos["entry_i"],
            "invested_eur": round(pos["cash_before"], 2),
            "pnl_eur": round(pnl, 2),
            "pct_on_notional": round(pnl / pos["cash_before"] * 100, 3),
        })
        cash = pos["cash_after"]
        pos = None

    wins = [t for t in trades if t["pnl_eur"] > 0]
    yearly: dict[str, list[float]] = {}
    for ts, v in eq_points:
        yr = str(datetime.fromtimestamp(ts, timezone.utc).year)
        if yr not in yearly:
            yearly[yr] = [v, v]
        yearly[yr][1] = v
    exits: dict[str, int] = {}
    for t in trades:
        exits[t["reason"]] = exits.get(t["reason"], 0) + 1
    by_regime: dict[str, dict[str, Any]] = {}
    for rg in ("bull", "bear"):
        ts = [t for t in trades if t["regime"] == rg]
        by_regime[rg] = {
            "trades": len(ts),
            "wins": len([t for t in ts if t["pnl_eur"] > 0]),
            "pnl_eur": round(sum(t["pnl_eur"] for t in ts), 2),
        }
    return {
        "mode": mode, "budget_eur": cfg.max_notional_eur,
        "sizing": "100_pct_equity",
        "fee_side_pct": round(fee_side * 100, 2),
        "h4_bars": len(h4), "daily_bars": len(d1),
        "trading_start_utc": (
            datetime.fromtimestamp(
                h4[first_trade_i]["ts"], timezone.utc).isoformat()
            if first_trade_i is not None else None),
        "trades": len(trades), "wins": len(wins),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "total_pnl_eur": round(cash - cfg.max_notional_eur, 2),
        "return_pct": round((cash / cfg.max_notional_eur - 1) * 100, 2),
        "max_dd_pct": round(max_dd * 100, 2),
        "avg_nights": round(statistics.fmean(
            [t["nights"] for t in trades]), 1) if trades else None,
        "avg_pnl_eur": round(statistics.fmean(
            [t["pnl_eur"] for t in trades]), 2) if trades else None,
        "avg_pct_on_notional": round(statistics.fmean(
            [t["pct_on_notional"] for t in trades]), 3) if trades else None,
        "exits": exits, "by_regime": by_regime,
        "yearly_mtm_pct": {k: round((v[1] / v[0] - 1) * 100, 1)
                           for k, v in sorted(yearly.items())},
        "diagnostics": diag,
        "split_period": _v3_split_stats(trades),
        "trade_log": trades,
    }


# ---------------------------------------------------------------------------
# Pre-registered v4 study (2026-12-05): "BTC1S only when the macro trend
# turns down, with strict volatility-decay management" - Clement's third
# proposed spec, translated mechanically. Its core (short BTC1S gated by
# a daily 200-period moving average) is what v1/v2/v3-S already tested;
# the genuinely new, testable deltas are the MACD trigger, the RSI>70
# branch and the EMA20 trend-inversion cut. Three pre-registered entry
# modes cover the three readings of the text:
#   trend:      close 1D < SMA200(1D) + bearish MACD(4H, 12/26/9) cross;
#   confluence: trend + RSI14(4H) > 70 turning down at the same bar;
#   overbought: RSI14(4H) > 70 turning down, no regime gate.
# Documented conventions where the text is ambiguous (nothing may be
# tuned after the results are read): SMA (not EMA) 200 on DAILY closes
# for the gate (an H4 200-MA gate was already refuted as non-macro in
# the 2y study); MACD 12/26/9 EMAs seeded at the first close, signal =
# EMA9 of the MACD line; staggered TP levels use the project's
# pre-registered scale (-5 % half, -9 %) because the text gives none;
# the hard stop sits just above the "last resistance" = highest high
# of the 18 H4 bars before entry +0.5 %, clamped to the pre-registered
# [3.5 %; 4 %] adverse floor/cap; the "back above VWAP or EMA20" cut is
# EMA20(4H) on close (VWAP is undefined for 24/7 crypto without a
# session anchor); time stop 8 nights (text: "a few days to a few
# weeks", claimed avg 4.5 days); sizing = v1's formula (max loss
# 1-2 % of capital per the text). Costs stay the audited real ones:
# 0 % entry, 1 % per exit leg, 0.10 %/night, -1x daily-replication NAV.
# ---------------------------------------------------------------------------

SHORT_V4_WARMUP = 60          # H4 bars: MACD 26+9 + RSI 14 convergence


def _daily_sma200(d1: list[dict]) -> list[float | None]:
    """Simple 200-day moving average of the daily closes, oldest first."""
    out: list[float | None] = []
    closes = [b["close"] for b in d1]
    for i in range(len(d1)):
        out.append(sum(closes[i - 199: i + 1]) / 200.0
                   if i >= 199 else None)
    return out


@dataclass(frozen=True)
class ShortSpecV4:
    sma_days: int = 200
    rsi_ob: float = 70.0
    tp1_frac: float = 0.05
    tp2_frac: float = 0.09
    res_lookback: int = 18
    res_prem: float = 0.005
    stop_floor: float = 0.035
    stop_cap: float = 0.04
    max_nights: int = 8
    risk_frac: float = 0.02
    worst_loss_frac: float = 0.053
    notional_cap: float = 50.0
    fee_out: float = 0.01
    fee_night: float = 0.001


SHORT_V4_MODES = ("trend", "confluence", "overbought")


def _v4_finalize(trades: list, pos: dict, b: dict, i: int) -> None:
    """Record the completed v4 trade once all legs are closed."""
    pnl = pos["cash_after"] - pos["cash_before"]
    trades.append({
        "entry_ts": pos["entry_ts"], "exit_ts": b["ts"],
        "entry": round(pos["E"], 2), "mode": pos["mode"],
        "regime": pos["regime"],
        "macd": round(pos["macd"], 3),
        "macd_sig": round(pos["macd_sig"], 3),
        "rsi_entry": round(pos["rsi_entry"], 1)
        if pos["rsi_entry"] is not None else None,
        "stop": round(pos["stop"], 2),
        "tp1": round(pos["tp1"], 2), "tp2": round(pos["tp2"], 2),
        "nights": pos["nights"], "bars_held": i - pos["entry_i"],
        "notional_eur": round(pos["notional"], 2),
        "legs": {"leg1": pos["leg1"], "leg2": pos["leg2"]},
        "pnl_eur": round(pnl, 2),
        "pct_on_notional": round(pnl / pos["notional"] * 100, 3),
    })


def simulate_short_v4(h4: list[dict], d1: list[dict], cfg,
                      mode: str = "trend",
                      spec: ShortSpecV4 | None = None) -> dict[str, Any]:
    """One pass of the pre-registered v4 study (BTC1S), one entry mode."""
    sp = spec or ShortSpecV4()
    sma200 = _daily_sma200(d1)
    ind = ShortH4()
    cash = cfg.max_notional_eur
    peak = cash
    max_dd = 0.0
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    d_ptr = -1
    diag = {"macd_crosses": 0, "rsi_turns": 0, "entries": 0,
            "regime_rejects": 0, "rsi_rejects": 0}
    eq_points: list[tuple[int, float]] = []
    first_trade_i: int | None = None

    def macd_cross(i: int) -> bool:
        return (i >= 1
                and ind.sig_hist[i - 1] is not None
                and ind.macd_hist[i - 1] >= ind.sig_hist[i - 1]
                and ind.macd_hist[i] < ind.sig_hist[i])

    def rsi_turn(i: int) -> bool:
        return (i >= 1 and ind.rsi_hist[i - 1] is not None
                and ind.rsi_hist[i] is not None
                and ind.rsi_hist[i - 1] > sp.rsi_ob
                and ind.rsi_hist[i] < ind.rsi_hist[i - 1])

    def open_share(p: dict) -> float:
        return sum(p["leg_share"][leg] for leg in ("leg1", "leg2")
                   if p[f"{leg}_open"])

    for i, b in enumerate(h4):
        if i and h4[i - 1]["ts"] % SHORT_DAY == 72000:
            prev = h4[i - 1]
            eqv = cash
            if pos is not None:
                eqv = pos["cash_after"] + pos["notional"] * open_share(pos) \
                    * _nav_factor(pos, prev["close"])
            peak = max(peak, eqv)
            max_dd = max(max_dd, (peak - eqv) / peak if peak else 0.0)
            eq_points.append((prev["ts"], eqv))

        tc = b["ts"] + SHORT_H4
        ind.update(b)
        while d_ptr + 1 < len(d1) and d1[d_ptr + 1]["ts"] + SHORT_DAY <= tc:
            d_ptr += 1

        if pos is not None:
            # 1. hard stop wick just above the last resistance
            if b["high"] >= pos["stop"] and open_share(pos) > 0:
                _v2_exit(pos, b, pos["stop"], "stop", sp,
                         tuple(l for l in ("leg1", "leg2")
                               if pos[f"{l}_open"]))
            else:
                # 2. staggered TP: -5 % sells half, -9 % the rest
                if pos["leg1_open"] and b["low"] <= pos["tp1"]:
                    _v2_exit(pos, b, pos["tp1"], "tp1", sp, ("leg1",))
                if pos["leg2_open"] and b["low"] <= pos["tp2"]:
                    _v2_exit(pos, b, pos["tp2"], "tp2", sp, ("leg2",))
                if pos["leg1_open"] and b["low"] <= pos["tp2"]:
                    _v2_exit(pos, b, pos["tp2"], "tp2", sp, ("leg1",))
            # 3. night accrual at the 00:00 UTC reset + time stop
            if open_share(pos) > 0 and b["ts"] % SHORT_DAY == 72000:
                pos["F"] *= (2.0 - b["close"] / pos["p_ds"])
                pos["F"] *= (1 - sp.fee_night)
                pos["nights"] += 1
                pos["p_ds"] = b["close"]
                if pos["nights"] >= sp.max_nights:
                    _v2_exit(pos, b, b["close"], "time", sp,
                             tuple(l for l in ("leg1", "leg2")
                                   if pos[f"{l}_open"]))
            # 4. trend-inversion cut: close back above EMA20(4H)
            if open_share(pos) > 0 and b["close"] > ind.e20:
                _v2_exit(pos, b, b["close"], "trend_inversion", sp,
                         tuple(l for l in ("leg1", "leg2")
                               if pos[f"{l}_open"]))
            if open_share(pos) <= 0:
                cash = pos["cash_after"]
                _v4_finalize(trades, pos, b, i)
                pos = None
            continue

        # ---- idle: the mode's trigger ------------------------------------
        if i < SHORT_V4_WARMUP:
            continue
        mx = macd_cross(i)
        rt = rsi_turn(i)
        if mx:
            diag["macd_crosses"] += 1
        if rt:
            diag["rsi_turns"] += 1
        gate = (d_ptr + 1 >= sp.sma_days and sma200[d_ptr] is not None)
        in_regime = (gate and d1[d_ptr]["close"] < sma200[d_ptr])
        trigger = False
        if mode == "trend":
            if mx and gate:
                if in_regime:
                    trigger = True
                else:
                    diag["regime_rejects"] += 1
        elif mode == "confluence":
            if mx and gate and rt:
                if in_regime:
                    trigger = True
                else:
                    diag["regime_rejects"] += 1
            elif mx and gate and in_regime and not rt:
                diag["rsi_rejects"] += 1
        elif mode == "overbought":
            trigger = rt
        if not trigger:
            continue
        e = float(b["close"])
        res_high = max(x["high"] for x in h4[i - sp.res_lookback: i])
        stop = max(e * (1 + sp.stop_floor),
                   min(res_high * (1 + sp.res_prem),
                       e * (1 + sp.stop_cap)))
        notional = min(sp.risk_frac * cash / sp.worst_loss_frac,
                       sp.notional_cap, cash)
        regime = (None if not gate else
                  ("bull" if d1[d_ptr]["close"] >= sma200[d_ptr]
                   else "bear"))
        pos = {
            "mode": mode, "E": e, "entry_ts": b["ts"], "entry_i": i,
            "regime": regime,
            "macd": ind.macd_hist[i], "macd_sig": ind.sig_hist[i],
            "rsi_entry": ind.rsi_hist[i],
            "notional": notional, "cash_before": cash,
            "cash_after": cash - notional,
            "stop": stop,
            "tp1": e * (1 - sp.tp1_frac),
            "tp2": e * (1 - sp.tp2_frac),
            "leg_share": {"leg1": 0.5, "leg2": 0.5},
            "leg1_open": True, "leg2_open": True,
            "leg1": None, "leg2": None,
            "nights": 0,
            "p_ds": _day_start_price(h4, i),
            "F": 1.0,
        }
        pos["F"] = (1.0 / (2.0 - e / pos["p_ds"])
                    if pos["p_ds"] else 1.0)
        diag["entries"] += 1
        if first_trade_i is None:
            first_trade_i = i

    if pos is not None and open_share(pos) > 0:
        legs = tuple(l for l in ("leg1", "leg2") if pos[f"{l}_open"])
        _v2_exit(pos, h4[-1], h4[-1]["close"], "end_of_data", sp, legs)
        cash = pos["cash_after"]
        _v4_finalize(trades, pos, h4[-1], len(h4) - 1)
        pos = None

    wins = [t for t in trades if t["pnl_eur"] > 0]
    yearly: dict[str, list[float]] = {}
    for ts, v in eq_points:
        yr = str(datetime.fromtimestamp(ts, timezone.utc).year)
        if yr not in yearly:
            yearly[yr] = [v, v]
        yearly[yr][1] = v
    exits: dict[str, int] = {}
    for t in trades:
        for leg in (t["legs"]["leg1"], t["legs"]["leg2"]):
            if leg:
                exits[leg["reason"]] = exits.get(leg["reason"], 0) + 1
    by_regime: dict[str, dict[str, Any]] = {}
    for rg in ("bull", "bear"):
        ts = [t for t in trades if t["regime"] == rg]
        by_regime[rg] = {
            "trades": len(ts),
            "wins": len([t for t in ts if t["pnl_eur"] > 0]),
            "pnl_eur": round(sum(t["pnl_eur"] for t in ts), 2),
        }
    return {
        "mode": mode, "budget_eur": cfg.max_notional_eur,
        "sizing": "risk_2pct_capped_50",
        "h4_bars": len(h4), "daily_bars": len(d1),
        "trading_start_utc": (
            datetime.fromtimestamp(
                h4[first_trade_i]["ts"], timezone.utc).isoformat()
            if first_trade_i is not None else None),
        "trades": len(trades), "wins": len(wins),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "total_pnl_eur": round(cash - cfg.max_notional_eur, 2),
        "return_pct": round((cash / cfg.max_notional_eur - 1) * 100, 2),
        "max_dd_pct": round(max_dd * 100, 2),
        "avg_nights": round(statistics.fmean(
            [t["nights"] for t in trades]), 1) if trades else None,
        "avg_pnl_eur": round(statistics.fmean(
            [t["pnl_eur"] for t in trades]), 2) if trades else None,
        "avg_pct_on_notional": round(statistics.fmean(
            [t["pct_on_notional"] for t in trades]), 3) if trades else None,
        "exits": exits, "by_regime": by_regime,
        "yearly_mtm_pct": {k: round((v[1] / v[0] - 1) * 100, 1)
                           for k, v in sorted(yearly.items())},
        "diagnostics": diag,
        "split_period": _v3_split_stats(trades),
        "trade_log": trades,
    }


# ------------------------------------------------------------------
# v5: regime mirror - the exact inverse of the validated daily
# ema200_filter long/cash strategy, applied to BTC1S (pre-registered
# before any result was seen, zero added parameters, zero tuning).
#
# The v1-v4 studies tested flush-timed shorts with tight stops under a
# bear regime gate. This one holds BTC1S for the WHOLE bear regime:
# enter at the close of the first day close < EMA200(1D), exit at the
# close of the first day close >= EMA200(1D). No stop, no TP, no time
# limit - none of them exist in the long/cash strategy being mirrored.
# All-in compounding mirrors the long side's all-in; the split and the
# honest contamination disclosure live in the Knowledge pre-registration.
# ------------------------------------------------------------------

REGIME_MIRROR_VEHICLES = ("spot_short", "btc1s")
REGIME_MIRROR_FEE_SIDE = 0.01      # 1 % per side (spot_short) / per leg out
REGIME_MIRROR_FEE_NIGHT = 0.001    # 0.1 % per night on BTC1S


def simulate_regime_mirror(d1: list[dict], cfg, *, vehicle: str = "btc1s",
                           source: str = "yahoo_10y") -> dict[str, Any]:
    """Mirror of simulate_daily(mode="ema200_filter"): hold the short
    vehicle while close < EMA200(1D), cash otherwise, all-in compounded.

    ``vehicle``:
      "btc1s"      - the real product: 0 % entry, 1 % exit, 0.1 %/night,
                     -1x daily NAV replication reset at 00:00 UTC. A
                     daily close IS the 00:00 UTC boundary, so entry sets
                     F = 1, p_ds = entry close (entering at a boundary
                     skips that night's fee, the engine's convention);
                     every later held day (exit day included, the
                     night-accrual-before-close-cut engine order) rolls
                     F by (2 - close/prev_close) * (1 - fee_night).
      "spot_short" - hypothetical, NOT executable on Bitpanda spot:
                     qty = equity / entry close, 1 % fee on the sold
                     notional at entry, 1 % fee on the covering notional
                     at exit, no nightly fee, no NAV decay. Isolates the
                     signal quality from the vehicle's cost.
    Account conventions copy simulate_daily exactly: closed-trade equity
    compounds, open-position value is excluded from total_pnl but feeds
    the daily MTM / max drawdown, EMA200 is seeded at the first close.
    """
    if vehicle not in REGIME_MIRROR_VEHICLES:
        raise ValueError(f"unknown vehicle: {vehicle}")
    fee_side = REGIME_MIRROR_FEE_SIDE
    fee_night = REGIME_MIRROR_FEE_NIGHT
    equity = cfg.max_notional_eur
    peak = equity
    max_dd = 0.0
    ema200: float | None = None
    pos: dict[str, Any] | None = None
    episodes: list[dict[str, Any]] = []
    in_market = 0
    eq_list: list[float] = []

    def exit_proceeds(p: dict[str, Any], price: float) -> float:
        """Net cash if the position were closed at ``price`` right now.
        btc1s: NAV value minus the 1 % sold-leg fee. spot_short: the
        pre-registered sell-to-open / buy-to-cover formula (1 % fee on
        the entry notional at the open, 1 % fee on the covering
        notional at the cover), marked at ``price``."""
        if vehicle == "btc1s":
            return (p["notional"] * p["F"]
                    * (2.0 - price / p["p_ds"]) * (1 - fee_side))
        return (p["notional"] + p["qty"] * p["entry"] * (1 - fee_side)
                - p["qty"] * price * (1 + fee_side))

    def close_episode(exit_i: int, exit_price: float) -> None:
        nonlocal equity, pos
        proceeds = exit_proceeds(pos, exit_price)
        notional = pos["notional"]
        pnl = proceeds - notional
        episodes.append({
            "entry_ts": pos["entry_ts"], "exit_ts": d1[exit_i]["ts"],
            "entry": round(pos["entry"], 2),
            "exit": round(exit_price, 2),
            "days": exit_i - pos["entry_i"],
            "btc_move_pct": round(
                (exit_price / pos["entry"] - 1) * 100, 2),
            "product_ret_pct": round((proceeds / notional - 1) * 100, 2),
            "pnl_eur": round(pnl, 2),
            "pct": round(pnl / notional * 100, 3),
        })
        equity = proceeds
        pos = None

    for i, b in enumerate(d1):
        c = float(b["close"])
        ema200 = c if ema200 is None else (
            c * (2.0 / 201.0) + ema200 * (1.0 - 2.0 / 201.0))
        want = c < ema200
        if (pos is not None and i > pos["entry_i"]
                and vehicle == "btc1s"):
            # daily close = the 00:00 UTC rollover: chain the day's -1x
            # return and the nightly fee BEFORE any close-based exit
            # (the audited engine's order), exit day included.
            pos["F"] *= (2.0 - c / pos["p_ds"]) * (1 - fee_night)
            pos["p_ds"] = c
            # spot_short has no nightly chain: its P/L is marked below.
        if pos is None and want:
            if vehicle == "btc1s":
                pos = {"entry_i": i, "entry_ts": b["ts"], "entry": c,
                       "notional": equity, "F": 1.0, "p_ds": c}
            else:
                pos = {"entry_i": i, "entry_ts": b["ts"], "entry": c,
                       "notional": equity,
                       "qty": equity / c}   # short qty sold at entry
        elif pos is not None and not want:
            close_episode(i, c)
        # MTM at this day's close: net of all frictions, the exact cash
        # a close right now would return (simulate_daily's convention)
        if pos is not None:
            in_market += 1
            mtm = exit_proceeds(pos, c)
        else:
            mtm = equity
        peak = max(peak, mtm)
        max_dd = max(max_dd, (peak - mtm) / peak)
        eq_list.append(mtm)

    open_pos: dict[str, Any] | None = None
    if pos is not None:
        last_c = float(d1[-1]["close"])
        value = exit_proceeds(pos, last_c)
        open_pos = {
            "entry_ts": pos["entry_ts"], "entry": round(pos["entry"], 2),
            "days": len(d1) - 1 - pos["entry_i"],
            "value_mtm_eur": round(value, 2),
            "unrealized_pnl_eur": round(value - pos["notional"], 2),
        }
    wins = [t for t in episodes if t["pnl_eur"] > 0]
    yearly: dict[int, list[float]] = {}
    for j, b in enumerate(d1):
        yr = datetime.fromtimestamp(b["ts"], timezone.utc).year
        if yr not in yearly:
            yearly[yr] = [eq_list[j - 1] if j else eq_list[0], eq_list[j]]
        yearly[yr][1] = eq_list[j]
    days_total = max(1, (d1[-1]["ts"] - d1[0]["ts"]) / 86400) if d1 else 1
    years_n = days_total / 365.0
    return {
        "vehicle": vehicle, "source": source,
        "mode": "ema200_mirror",
        "bars": len(d1),
        "window_utc": [
            datetime.fromtimestamp(d1[0]["ts"], timezone.utc).isoformat(),
            datetime.fromtimestamp(d1[-1]["ts"], timezone.utc).isoformat(),
        ] if d1 else None,
        "budget_eur": cfg.max_notional_eur,
        "sizing": "all_in_compounded",
        "trades": len(episodes), "wins": len(wins),
        "win_rate": round(len(wins) / len(episodes) * 100, 1)
        if episodes else None,
        "avg_hold_days": round(statistics.fmean(
            [t["days"] for t in episodes]), 1) if episodes else None,
        "total_pnl_eur": round(equity - cfg.max_notional_eur, 2),
        "return_pct": round((equity / cfg.max_notional_eur - 1) * 100, 2),
        "cagr_pct": round(((equity / cfg.max_notional_eur)
                           ** (1 / years_n) - 1) * 100, 2) if years_n else None,
        "max_dd_pct": round(max_dd * 100, 2),
        "in_market_pct": round(in_market / max(1, len(d1)) * 100, 1),
        "open_position": open_pos,
        "yearly_mtm_pct": {str(k): round((v[1] / v[0] - 1) * 100, 1)
                           for k, v in sorted(yearly.items())},
        "split_period": _v3_split_stats(episodes),
        "trade_log": episodes,
    }


# ------------------------------------------------------------------
# v6: deep-bear session short (BTC1S) - Clement's constraints after
# the v5 NO-GO, gates chosen from the v6 phase-A diagnostic and
# pre-registered BEFORE any v6 run. Multi-week holding excluded;
# a trade that is net-losing after open/close fees is closed at the
# 20:00 UTC close (last close before the 00:00 UTC reset) and pays
# ZERO nightly fees. Entries happen at 00:00 UTC closes (night 0 is
# free), only on red days passing the three daily gates.
# ------------------------------------------------------------------

@dataclass(frozen=True)
class ShortSpecV6:
    warmup_days: int = 200     # daily bars before the gates are trusted
    slope_days: int = 20        # EMA200 slope window (gate 2)
    dd_gate: float = 0.20       # min drawdown from the running max close
    tp1_frac: float = 0.05
    tp2_frac: float = 0.09
    cat_min: float = 0.035
    cat_atr_mult: float = 1.5
    cat_max: float = 0.04
    max_nights: int = 8
    risk_frac: float = 0.02
    worst_loss_frac: float = 0.053
    notional_cap: float = 50.0
    fee_out: float = 0.01
    fee_night: float = 0.001


def _v6_daily_gates(d1: list[dict], sp: ShortSpecV6) -> tuple[list[dict], dict[int, int]]:
    """Daily gate state for the v6 study: EMA200 (seeded at the first
    close, same as simulate_daily), 20-day slope, drawdown from the
    running max close, red-day flag. Returns the per-day state list
    and a {day_ts: index} map."""
    out: list[dict] = []
    day_by_ts: dict[int, int] = {}
    ema: float | None = None
    emas: list[float] = []
    max_c = float(d1[0]["close"]) if d1 else 0.0
    for j, b in enumerate(d1):
        c = float(b["close"])
        ema = c if ema is None else c * (2.0 / 201.0) + ema * (1 - 2.0 / 201.0)
        emas.append(ema)
        max_c = max(max_c, c)
        slope_ok = (j >= sp.slope_days and ema <= emas[j - sp.slope_days])
        dd_ok = (c / max_c - 1) <= -sp.dd_gate
        out.append({
            "bear": c < ema,
            "slope_ok": slope_ok,
            "slope20_pct": (ema / emas[j - sp.slope_days] - 1) * 100
            if j >= sp.slope_days else None,
            "dd_ok": dd_ok,
            "gate": (j >= sp.warmup_days and c < ema and slope_ok and dd_ok),
            "red": j >= 1 and c < float(d1[j - 1]["close"]),
            "close": c, "ema": ema, "dd_pct": (c / max_c - 1) * 100,
        })
        day_by_ts[int(b["ts"])] = j
    return out, day_by_ts


def _v6_finalize(trades: list, pos: dict, b: dict, i: int) -> None:
    """Record the completed v6 trade once all legs are closed."""
    pnl = pos["cash_after"] - pos["cash_before"]
    trades.append({
        "entry_ts": pos["entry_ts"], "exit_ts": b["ts"],
        "entry": round(pos["E"], 2), "regime": pos["regime"],
        "gate_dist_ema200_pct": round(pos["gate_dist"], 2),
        "gate_slope20_pct": round(pos["gate_slope"], 3),
        "gate_dd_pct": round(pos["gate_dd"], 2),
        "cat": round(pos["cat"], 2),
        "nights": pos["nights"], "bars_held": i - pos["entry_i"],
        "notional_eur": round(pos["notional"], 2),
        "legs": {"leg1": pos["leg1"], "leg2": pos["leg2"]},
        "pnl_eur": round(pnl, 2),
        "pct_on_notional": round(pnl / pos["notional"] * 100, 3),
    })


def simulate_short_v6(h4: list[dict], d1: list[dict], cfg,
                      spec: ShortSpecV6 | None = None) -> dict[str, Any]:
    """One pass of the pre-registered v6 deep-bear session short."""
    sp = spec or ShortSpecV6()
    gates, day_by_ts = _v6_daily_gates(d1, sp)
    ind = ShortH4()
    cash = cfg.max_notional_eur
    peak = cash
    max_dd = 0.0
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    diag = {"midnight_checks": 0, "entries": 0, "regime_rejects": 0,
            "slope_rejects": 0, "dd_rejects": 0, "red_rejects": 0}
    eq_points: list[tuple[int, float]] = []
    first_trade_i: int | None = None

    def open_share(p: dict) -> float:
        return sum(p["leg_share"][leg] for leg in ("leg1", "leg2")
                   if p[f"{leg}_open"])

    def open_legs(p: dict) -> tuple[str, ...]:
        return tuple(l for l in ("leg1", "leg2") if p[f"{l}_open"])

    for i, b in enumerate(h4):
        if i and h4[i - 1]["ts"] % SHORT_DAY == 72000:
            prev = h4[i - 1]
            eqv = cash
            if pos is not None:
                eqv = pos["cash_after"] + pos["notional"] * open_share(pos) \
                    * _nav_factor(pos, prev["close"])
            peak = max(peak, eqv)
            max_dd = max(max_dd, (peak - eqv) / peak if peak else 0.0)
            eq_points.append((prev["ts"], eqv))

        ind.update(b)

        if pos is not None:
            # 1. catastrophe wick stop (v1-v4 formula)
            if b["high"] >= pos["cat"] and open_share(pos) > 0:
                _v2_exit(pos, b, pos["cat"], "cat", sp, open_legs(pos))
            else:
                # 2. staggered TP wicks: -5 % sells half, -9 % the rest
                if pos["leg1_open"] and b["low"] <= pos["tp1"]:
                    _v2_exit(pos, b, pos["tp1"], "tp1", sp, ("leg1",))
                if pos["leg2_open"] and b["low"] <= pos["tp2"]:
                    _v2_exit(pos, b, pos["tp2"], "tp2", sp, ("leg2",))
                if pos["leg1_open"] and b["low"] <= pos["tp2"]:
                    _v2_exit(pos, b, pos["tp2"], "tp2", sp, ("leg1",))
                # 3. loser-close at the 20:00 UTC close (the 16:00->20:00
                #    bar, ts mod 86400 == 57600: the LAST close before
                #    the 00:00 UTC reset): the trade net (realized legs
                #    + open MTM after exit fees) below zero -> close
                #    everything NOW, before the nightly fee window.
                #    Zero night fees on this trade.
                if open_share(pos) > 0 and b["ts"] % SHORT_DAY == 57600:
                    f = max(_nav_factor(pos, b["close"]), 0.0)
                    open_mtm = (pos["notional"] * open_share(pos)
                                * f * (1 - sp.fee_out))
                    if pos["cash_after"] - pos["cash_before"] + open_mtm < 0:
                        _v2_exit(pos, b, b["close"], "loser_close", sp,
                                 open_legs(pos))
            # 4. night accrual at the 00:00 UTC reset + time stop
            if open_share(pos) > 0 and b["ts"] % SHORT_DAY == 72000:
                pos["F"] *= (2.0 - b["close"] / pos["p_ds"])
                pos["F"] *= (1 - sp.fee_night)
                pos["nights"] += 1
                pos["p_ds"] = b["close"]
                if pos["nights"] >= sp.max_nights:
                    _v2_exit(pos, b, b["close"], "time", sp, open_legs(pos))
            if open_share(pos) <= 0:
                cash = pos["cash_after"]
                _v6_finalize(trades, pos, b, i)
                pos = None
            continue

        # ---- idle: entry only at 00:00 UTC closes -------------------
        if b["ts"] % SHORT_DAY != 72000:
            continue
        j = day_by_ts.get(b["ts"] - 72000)
        if j is None:
            continue
        g = gates[j]
        diag["midnight_checks"] += 1
        if not g["bear"]:
            diag["regime_rejects"] += 1
            continue
        if not g["slope_ok"]:
            diag["slope_rejects"] += 1
            continue
        if not g["dd_ok"]:
            diag["dd_rejects"] += 1
            continue
        if not g["red"]:
            diag["red_rejects"] += 1
            continue
        # all gates pass on a red day: enter at this midnight close
        e = float(b["close"])
        atr4 = ind.atr() or 0.0
        cat_frac = min(max(sp.cat_min, sp.cat_atr_mult * atr4 / e)
                       if e > 0 else sp.cat_min, sp.cat_max)
        notional = min(sp.risk_frac * cash / sp.worst_loss_frac,
                       sp.notional_cap, cash)
        pos = {
            "mode": "v6", "E": e, "entry_ts": b["ts"], "entry_i": i,
            "regime": "bear",
            "gate_dist": (g["close"] / g["ema"] - 1) * 100,
            "gate_slope": g["slope20_pct"],
            "gate_dd": g["dd_pct"],
            "notional": notional, "cash_before": cash,
            "cash_after": cash - notional,
            "cat": e * (1 + cat_frac),
            "tp1": e * (1 - sp.tp1_frac), "tp2": e * (1 - sp.tp2_frac),
            "leg_share": {"leg1": 0.5, "leg2": 0.5},
            "leg1_open": True, "leg2_open": True,
            "leg1": None, "leg2": None,
            "nights": 0,
            "p_ds": e, "F": 1.0,
        }
        diag["entries"] += 1
        if first_trade_i is None:
            first_trade_i = i

    if pos is not None and open_share(pos) > 0:
        legs = open_legs(pos)
        _v2_exit(pos, h4[-1], h4[-1]["close"], "end_of_data", sp, legs)
        cash = pos["cash_after"]
        _v6_finalize(trades, pos, h4[-1], len(h4) - 1)
        pos = None

    wins = [t for t in trades if t["pnl_eur"] > 0]
    yearly: dict[str, list[float]] = {}
    for ts, v in eq_points:
        yr = str(datetime.fromtimestamp(ts, timezone.utc).year)
        if yr not in yearly:
            yearly[yr] = [v, v]
        yearly[yr][1] = v
    exits: dict[str, int] = {}
    for t in trades:
        for leg in (t["legs"]["leg1"], t["legs"]["leg2"]):
            if leg:
                exits[leg["reason"]] = exits.get(leg["reason"], 0) + 1
    return {
        "mode": "deep_bear_session_short",
        "budget_eur": cfg.max_notional_eur,
        "sizing": "risk_2pct_capped_50",
        "h4_bars": len(h4), "daily_bars": len(d1),
        "trading_start_utc": (
            datetime.fromtimestamp(
                h4[first_trade_i]["ts"], timezone.utc).isoformat()
            if first_trade_i is not None else None),
        "trades": len(trades), "wins": len(wins),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "total_pnl_eur": round(cash - cfg.max_notional_eur, 2),
        "return_pct": round((cash / cfg.max_notional_eur - 1) * 100, 2),
        "max_dd_pct": round(max_dd * 100, 2),
        "avg_nights": round(statistics.fmean(
            [t["nights"] for t in trades]), 2) if trades else None,
        "avg_pnl_eur": round(statistics.fmean(
            [t["pnl_eur"] for t in trades]), 2) if trades else None,
        "avg_pct_on_notional": round(statistics.fmean(
            [t["pct_on_notional"] for t in trades]), 3) if trades else None,
        "exits": exits,
        "yearly_mtm_pct": {k: round((v[1] / v[0] - 1) * 100, 1)
                           for k, v in sorted(yearly.items())},
        "diagnostics": diag,
        "split_period": _v3_split_stats(trades),
        "trade_log": trades,
    }



# three big bear-market wins (2018, 2022, 2025-26, all >= 100 days)
# from the whipsaw losses. Descriptive ONLY: this table is consulted
# BEFORE the v6 gates are chosen and pre-registered in the Knowledge.
# The v6 backtest then runs on those frozen rules. Standing
# disclosure: these factors are derived on data the validation period
# (< 2025-04-03) contains, so the validation split is weaker than an
# untouched holdout - same disclosure as v5.
# ------------------------------------------------------------------

def v6_diagnostic(d1: list[dict], cfg, *, source: str = "yahoo_10y") -> dict[str, Any]:
    """Per-episode entry features of the EMA200 mirror's bear episodes.

    Features are computed at the episode's ENTRY day (first close under
    EMA200) and are all usable as next-day gates; outcomes (days, BTC
    move, hypothetical spot-short net return, ex-post path efficiency)
    are reported alongside for the factor study. No thresholds are
    applied here - every episode is reported.
    """
    f = REGIME_MIRROR_FEE_SIDE
    n = len(d1)
    closes = [float(b["close"]) for b in d1]
    # Wilder ATR14 / RSI14 on the daily bars
    trs: list[float] = []
    prev_c: float | None = None
    gains: list[float] = []
    losses: list[float] = []
    for b in d1:
        hi, lo, c = float(b["high"]), float(b["low"]), float(b["close"])
        trs.append(hi - lo if prev_c is None else max(
            hi - lo, abs(hi - prev_c), abs(lo - prev_c)))
        gains.append(max(0.0, c - prev_c) if prev_c is not None else 0.0)
        losses.append(max(0.0, prev_c - c) if prev_c is not None else 0.0)
        prev_c = c
    atr14: list[float | None] = [None] * n
    rsi14: list[float | None] = [None] * n
    if n >= 15:
        atr14[14] = statistics.fmean(trs[1:15])
        ag, al = statistics.fmean(gains[1:15]), statistics.fmean(losses[1:15])
        rsi14[14] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
        for i in range(15, n):
            atr14[i] = (atr14[i - 1] * 13 + trs[i]) / 14
            ag = (ag * 13 + gains[i]) / 14
            al = (al * 13 + losses[i]) / 14
            rsi14[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    # EMA200 / running max close / efficiency arrays
    ema200: list[float | None] = [None] * n
    e: float | None = None
    for i, c in enumerate(closes):
        e = c if e is None else c * (2.0 / 201.0) + e * (1.0 - 2.0 / 201.0)
        ema200[i] = e
    run_max = closes[0]
    run_max_i = 0
    max_close: list[float] = [0.0] * n
    max_close_i: list[int] = [0] * n
    for i, c in enumerate(closes):
        if c > run_max:
            run_max, run_max_i = c, i
        max_close[i] = run_max
        max_close_i[i] = run_max_i

    def eff(a: int, b: int) -> float | None:
        """Path efficiency of closes over days (a, b]: |net move| /
        sum of |daily moves| (1 = perfectly straight, 0 = pure churn)."""
        denom = sum(abs(closes[j] / closes[j - 1] - 1)
                    for j in range(a + 1, b + 1))
        if denom <= 0:
            return None
        return abs(closes[b] / closes[a] - 1) / denom

    eps: list[dict[str, Any]] = []
    entry_i: int | None = None
    for i in range(n):
        want = closes[i] < ema200[i]   # ema200[0] == closes[0], never <
        if entry_i is None and want:
            entry_i = i
        elif entry_i is not None and not want:
            eps.append((entry_i, i))
            entry_i = None
    if entry_i is not None:
        eps.append((entry_i, None))

    episodes: list[dict[str, Any]] = []
    for k, (a, xb) in enumerate(eps):
        b = xb if xb is not None else n - 1
        r = closes[b] / closes[a]
        c = closes[a]
        slope = (ema200[a] / ema200[a - 20] - 1) * 100 if a >= 20 else None
        atrp = atr14[a] / c * 100 if atr14[a] else None
        episodes.append({
            "k": k,
            "entry_ts": d1[a]["ts"], "exit_ts": d1[xb]["ts"] if xb else None,
            "open": xb is None,
            "entry_close": round(c, 2),
            "dist_ema200_pct": round((c / ema200[a] - 1) * 100, 2),
            "ema200_slope20_pct": round(slope, 2) if slope is not None else None,
            "dd_high_pct": round((c / max_close[a] - 1) * 100, 2),
            "days_since_high": a - max_close_i[a],
            "atr14_pct": round(atrp, 2) if atrp is not None else None,
            "rsi14_1d": round(rsi14[a], 1) if rsi14[a] is not None else None,
            "eff20_entry": round(eff(max(0, a - 20), a), 3)
            if a >= 20 else None,
            "prior_eps_365": sum(
                1 for (pa, _) in eps[:k]
                if a - pa <= 365),
            "days": b - a,
            "btc_move_pct": round((r - 1) * 100, 2),
            "spot_ret_pct": round(((2 - f - (1 + f) * r) - 1) * 100, 2),
            "eff_episode": round(eff(a, b), 3),
        })

    def agg(rows: list[dict[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {"n": len(rows)}
        for key in ("dist_ema200_pct", "ema200_slope20_pct", "dd_high_pct",
                    "atr14_pct", "rsi14_1d", "eff20_entry", "days",
                    "btc_move_pct", "spot_ret_pct", "eff_episode"):
            vals = [row[key] for row in rows if row[key] is not None]
            out[key] = round(statistics.fmean(vals), 2) if vals else None
        return out

    big = [ep for ep in episodes if ep["days"] >= 100]
    rest = [ep for ep in episodes if ep["days"] < 100]

    def sweep(key: str, thresholds: list[float], below: bool = True):
        rows = []
        for thr in thresholds:
            rows_selected = [ep for ep in episodes
                              if ep[key] is not None
                              and ((ep[key] <= thr) if below
                                   else (ep[key] >= thr))]
            rows.append({
                "thr": thr, "n": len(rows_selected),
                "spot_sum_pct": round(sum(ep["spot_ret_pct"]
                                          for ep in rows_selected), 1),
                "big_pass": sum(1 for ep in big if ep in rows_selected),
            })
        return rows

    summary = {
        "source": source, "bars": n,
        "n_episodes": len(episodes),
        "big_bears_days_ge_100": agg(big),
        "whipsaws_days_lt_100": agg(rest),
        "sweeps": {
            "dist_ema200_pct_le": sweep("dist_ema200_pct",
                                       [-2, -4, -5, -6, -8, -10, -12]),
            "dd_high_pct_le": sweep("dd_high_pct",
                                    [-15, -20, -25, -30, -35, -40]),
            "ema200_slope20_pct_le": sweep("ema200_slope20_pct",
                                           [-0.5, -1, -2, -3]),
            "eff20_entry_ge": sweep("eff20_entry", [0.3, 0.4, 0.5, 0.6],
                                    below=False),
        },
        "episodes": episodes,
    }
    return summary


async def fetch_h4_ohlcv_deep(cfg) -> tuple[list[dict], str]:
    """Deep H4 history for the v3 studies: the venue's full candle history
    (~4 years; the Fusion daily series starts 2022-12-27). No Yahoo
    fallback: a silently shorter window would corrupt the validation
    period, so an unavailable deep history is an explicit error."""
    key = fusion_lib.fusion_api_key()
    if not key:
        raise RuntimeError("fusion key not bound: the v3 study needs the "
                           "deep venue history")
    bars = await fusion_lib.fetch_candles(
        cfg.fusion_pair, "4h", 8800, key, max_pages=8)
    if len(bars) < 220:
        raise RuntimeError(f"insufficient fusion H4 history: {len(bars)}")
    return bars, "fusion"


async def fetch_h1(symbol: str, interval: str, rng: str) -> list[dict]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    async with httpx.AsyncClient(timeout=60) as http:
        res = await http.get(url, params={"interval": interval, "range": rng},
                             headers={"User-Agent": YAHOO_UA})
    res.raise_for_status()
    result = res.json()["chart"]["result"][0]
    ts = result["timestamp"]
    q = result["indicators"]["quote"][0]
    now_epoch = datetime.now(timezone.utc).timestamp()
    step = {"1h": 3600, "30m": 1800, "15m": 900, "1d": 86400}[interval]
    vols = q.get("volume") or []
    if not vols:
        vols = [0] * len(ts)
    h1 = [
        {"ts": t, "open": float(o), "high": float(h), "low": float(l),
         "close": float(c), "volume": float(v or 0)}
        for t, o, h, l, c, v in zip(ts, q["open"], q["high"], q["low"],
                                   q["close"], vols)
        if None not in (o, h, l, c) and t + step <= now_epoch
    ]
    h1.sort(key=lambda c: c["ts"])
    return h1


# ---------------------------------------------------------------------------
# v7 phase A: feasibility map. Records entry events (four timing types in
# the deep-bear gate context) plus the RAW forward H4 paths, so that any
# exit policy can be replayed offline under the real cost model. The
# engine takes NO strategy decision here - pre-registered 06/12/2026.
# ---------------------------------------------------------------------------

V7_PATH_NIGHTS = 8          # nights of forward path per event
V7_PATH_MAX_BARS = 60       # hard cap on recorded bars per event


def v7_feasibility(d1: list[dict], h4: list[dict], cfg) -> dict[str, Any]:
    """Event map for the v7 study: E1 gate-red midnight close (v6
    baseline), E2 first H4 close below the previous day's low, E3
    failed bounce confirmed at the 20:00 UTC close, E4 post-panic
    (gate day with a <= -5 % daily return). Gates (G1 bear, G2 EMA200
    20d-slope <= 0, G3 drawdown <= -20 %) come from the long daily
    series, evaluated at J for E1/E4 and at J-1 (known at entry time)
    for E2/E3. Entry prices/timestamps come from the deep H4 venue.
    Per event the forward bars (up to the 8th midnight close) are
    recorded as [ts, high, low, close] rounded arrays."""
    sp = ShortSpecV6()
    gates, _day_by_ts = _v6_daily_gates(d1, sp)
    bars_by_day: dict[int, list[dict]] = {}
    idx_by_ts: dict[int, int] = {}
    for i, b in enumerate(h4):
        d_ts = int(b["ts"]) - (int(b["ts"]) % SHORT_DAY)
        bars_by_day.setdefault(d_ts, []).append(b)
        idx_by_ts[int(b["ts"])] = i

    def record(etype: str, entry_ts: int, price: float,
               g_ctx: dict, ret_ctx: float | None) -> None:
        i0 = idx_by_ts.get(entry_ts)
        if i0 is None:
            return
        # transport-compact encoding: k = bar index offset from the
        # entry bar (H4 grid-aligned, ts = entry_ts + k*14400), bar
        # prices as integer EUR (0.003 % granularity at 30k BTC).
        bars: list[list[int]] = []
        midnights = 0
        for b in h4[i0 + 1:i0 + 1 + V7_PATH_MAX_BARS]:
            bars.append([(int(b["ts"]) - entry_ts) // 14400,
                         int(round(float(b["high"]))),
                         int(round(float(b["low"]))),
                         int(round(float(b["close"])))])
            if int(b["ts"]) % SHORT_DAY == 72000:
                midnights += 1
                if midnights >= V7_PATH_NIGHTS:
                    break
        events.append({
            "type": etype,
            "split": "design" if entry_ts >= SHORT_STUDY_DESIGN_START
            else "validation",
            "entry_ts": int(entry_ts),
            "entry_price": round(float(price), 1),
            "gate_dist_ema200_pct":
                None if g_ctx is None else round(
                    (g_ctx["close"] / g_ctx["ema"] - 1) * 100, 2),
            "gate_slope20_pct":
                None if g_ctx is None
                else (None if g_ctx["slope20_pct"] is None
                      else round(g_ctx["slope20_pct"], 3)),
            "gate_dd_pct":
                None if g_ctx is None else round(g_ctx["dd_pct"], 2),
            "gate_day_ret_pct":
                None if ret_ctx is None else round(ret_ctx * 100, 2),
            "bars": bars,
        })

    events: list[dict[str, Any]] = []
    for j in range(sp.warmup_days + 1, len(d1)):
        day_ts = int(d1[j]["ts"])
        bars = bars_by_day.get(day_ts, [])
        prev_bars = bars_by_day.get(day_ts - SHORT_DAY, [])
        if len(bars) < 6 or len(prev_bars) < 6:
            continue
        g = gates[j]
        gp = gates[j - 1]
        ret_j = (g["close"] / gates[j - 1]["close"] - 1
                 if gates[j - 1]["close"] else 0.0)
        midnight_close = float(bars[-1]["close"])   # bars sorted by ts
        # E1 / E4: entry at this day's midnight close
        if g["gate"] and g["red"]:
            record("e1", int(bars[-1]["ts"]), midnight_close, g, ret_j)
            if ret_j <= -0.05:
                record("e4", int(bars[-1]["ts"]), midnight_close, g, ret_j)
        # E2: first H4 close strictly below the previous day's low
        if gp["gate"]:
            # gate-day return (j-1): known at the intraday entry time
            ret_gate = (gp["close"] / gates[j - 2]["close"] - 1
                        if j >= 2 and gates[j - 2]["close"] else 0.0)
            prev_low = min(float(b["low"]) for b in prev_bars)
            for b in bars:
                if float(b["close"]) < prev_low:
                    record("e2", int(b["ts"]), float(b["close"]), gp,
                           ret_gate)
                    break
            # E3: intraday break above the previous midnight close that
            # fails by the 20:00 UTC close
            prev_mid = float(prev_bars[-1]["close"])
            intraday_hi = max(float(b["high"]) for b in bars[:5])
            close_2000 = float(bars[4]["close"]) \
                if int(bars[4]["ts"]) % SHORT_DAY == 57600 else None
            if (intraday_hi > prev_mid and close_2000 is not None
                    and close_2000 < prev_mid):
                record("e3", int(bars[4]["ts"]), close_2000, gp,
                       ret_gate)

    counts: dict[str, dict[str, int]] = {}
    for ev in events:
        c = counts.setdefault(ev["type"],
                               {"validation": 0, "design": 0,
                                "total": 0, "paths_with_8_nights": 0})
        c[ev["split"]] += 1
        c["total"] += 1
        if sum(1 for k in ev["bars"]
               if (ev["entry_ts"] + k[0] * 14400) % SHORT_DAY == 72000) \
                >= V7_PATH_NIGHTS:
            c["paths_with_8_nights"] += 1
    return {
        "mode": "v7_feasibility_map",
        "nights_per_event": V7_PATH_NIGHTS,
        "daily_bars": len(d1), "h4_bars": len(h4),
        "cost_model": {"fee_in": 0.0, "fee_out": sp.fee_out,
                       "fee_night": sp.fee_night},
        "counts": counts,
        "events": events,
    }


def _to_h4v(h1: list[dict]) -> list[dict]:
    """Aggregate closed 1h candles (oldest first) into complete H4 buckets
    with OHLCV (volume summed). Same convention as strategy.to_h4."""
    buckets: dict[int, dict] = {}
    for c in h1:
        start = (c["ts"] // SHORT_H4) * SHORT_H4
        b = buckets.get(start)
        if b is None:
            b = {"ts": start, "open": c["open"], "high": c["high"],
                 "low": c["low"], "close": c["close"], "n": 1,
                 "volume": c.get("volume", 0.0)}
            buckets[start] = b
        else:
            b["high"] = max(b["high"], c["high"])
            b["low"] = min(b["low"], c["low"])
            b["close"] = c["close"]
            b["volume"] = b["volume"] + c.get("volume", 0.0)
            b["n"] += 1
    out = []
    for start in sorted(buckets):
        b = buckets[start]
        if b["n"] == 4:
            out.append({"ts": b["ts"], "open": b["open"], "high": b["high"],
                        "low": b["low"], "close": b["close"],
                        "volume": b["volume"]})
    return out


async def fetch_h4_ohlcv(cfg) -> tuple[list[dict], str]:
    """Closed H4 OHLCV bars, oldest first: Fusion venue candles when the
    key is bound, else the Yahoo 1h aggregation (2 y limit)."""
    key = fusion_lib.fusion_api_key()
    if key:
        try:
            bars = await fusion_lib.fetch_candles(
                cfg.fusion_pair, "4h", 4200, key, max_pages=8)
            if len(bars) >= 220:
                return bars, "fusion"
        except (httpx.HTTPError, RuntimeError):
            pass
    h1 = await fetch_h1(cfg.yahoo_symbol, "1h", "2y")
    return _to_h4v(h1), "yahoo"


@workflows.activity(start_to_close_timeout=TIMEOUT)
async def run_backtest(config: SessionConfig | None = None,
                       fee_side: float = 0.01) -> dict[str, Any]:
    """Backtest the exact live strategy + exit variants on long Yahoo history."""
    cfg = config or SessionConfig()
    h1 = await fetch_h1(cfg.yahoo_symbol, cfg.yahoo_interval, cfg.yahoo_range)
    h4 = strategy.to_h4(h1)
    if len(h4) < 260:
        return {"error": f"not enough closed H4 bars: {len(h4)}"}
    # Fidelity gate: the incremental EMA/ATR used by the simulation must equal
    # strategy.ema/strategy.atr recomputed on the prefix, checked at sampled
    # bars DURING the pass (the state is only valid at its own bar).
    samples = {i for i in (215, len(h4) // 3, len(h4) // 2,
                           len(h4) - 2, len(h4) - 1) if 215 <= i < len(h4)}
    run = Indicators(cfg.atr_period)
    faithful = True
    up_bars = 0
    raw_signals = 0
    first_up = last_up = None
    for i, b in enumerate(h4):
        run.update(b, h4[i - 1]["close"] if i else None)
        if i >= 210:
            if run.e[20] > run.e[50] > run.e[200] and b["close"] > run.e[200]:
                up_bars += 1
                if first_up is None:
                    first_up = b["ts"]
                last_up = b["ts"]
            if _signal_at(h4, i, run, cfg) is not None:
                raw_signals += 1
        if i not in samples:
            continue
        prefix = h4[: i + 1]
        closes = [x["close"] for x in prefix]
        tol = 1e-9 * max(1.0, closes[-1])
        for p in (20, 50, 200):
            if abs(strategy.ema(closes, p)[-1] - run.e[p]) > tol:
                logger.error("backtest fidelity: EMA mismatch", bar=i, period=p)
                faithful = False
        ref = strategy.atr(prefix)
        if ref is not None and abs(ref - run.atr()) > tol:
            logger.error("backtest fidelity: ATR mismatch", bar=i)
            faithful = False
    if not faithful:
        return {"error": "indicator fidelity check failed"}
    first = h4[0]["ts"]
    last = h4[-1]["ts"]
    eligible = max(1, len(h4) - 210)
    variants = [simulate(h4, cfg, fee_side=fee_side, tp_r=r) for r in (2.0, 3.0, 4.0)]
    variants.append(simulate(h4, cfg, fee_side=fee_side, tp_r=3.0, trail=True))
    variants.append(simulate(h4, cfg, fee_side=fee_side, tp_r=3.0, macro=True))
    variants.append(simulate(h4, cfg, fee_side=fee_side + 0.0025, tp_r=3.0))
    variants.append(simulate(h4, cfg, fee_side=fee_side + 0.0025, tp_r=3.0, macro=True))
    # Daily-timeframe regime strategies on the longest Yahoo history: the
    # 1h/2y window holds a single bear regime, the daily window spans
    # several bull/bear cycles. All long-only spot (the only vehicle the
    # bot can execute through the v2 quotes API).
    d1 = await fetch_h1(cfg.yahoo_symbol, "1d", DAILY_RANGE)
    daily = ([simulate_daily(d1, cfg, fee_side=fee_side, mode=m)
              for m in DAILY_MODES] if len(d1) >= 400
             else [{"error": f"not enough daily bars: {len(d1)}"}])
    # Fusion vs Yahoo source agreement (only when the Fusion key is bound):
    # closes, EMA200 and regime flag on the common window, so switching the
    # live daily source to Fusion is validated on measured data first.
    fusion_parity = None
    fbars: list[dict] | None = None
    fusion_key = fusion_lib.fusion_api_key()
    if fusion_key:
        try:
            fbars = await fusion_lib.fetch_daily(
                cfg.fusion_pair, min_bars=400, api_key=fusion_key)
            fusion_parity = (daily_parity(d1, fbars) if len(d1) >= 400
                             else {"error": "yahoo daily series too short"})
        except (httpx.HTTPError, RuntimeError) as exc:
            fusion_parity = {"error": str(exc)[:160]}
    # Short-breakdown study (BTC1S, pre-registered spec): venue H4 OHLCV
    # (Fusion primary, Yahoo 1h aggregation fallback) + daily context from
    # the same source as the live regime decision when available.
    short: dict[str, Any] | None = None
    try:
        h4v, h4_src = await fetch_h4_ohlcv(cfg)
        d1s = fbars if (fbars is not None and len(fbars) >= 400) else d1
        if len(h4v) >= 220 and len(d1s) >= 400:
            short = simulate_short_breakdown(h4v, d1s, cfg)
            short["h4_source"] = h4_src
            short["daily_source"] = "fusion" if d1s is fbars else "yahoo"
        else:
            short = {"error": f"insufficient history: h4={len(h4v)} "
                              f"daily={len(d1s)}"}
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        short = {"error": str(exc)[:160]}
    # Pre-registered v2 variant (the Pine-script rules, Mode A + Mode B),
    # same data layer and cost model, run in the same pass.
    short_v2: dict[str, Any] | None = None
    try:
        h4v2, h4_src2 = await fetch_h4_ohlcv(cfg)
        d1v2 = fbars if (fbars is not None and len(fbars) >= 400) else d1
        if len(h4v2) >= 220 and len(d1v2) >= 400:
            short_v2 = {
                "mode_a": simulate_short_v2(h4v2, d1v2, cfg, "A"),
                "mode_b": simulate_short_v2(h4v2, d1v2, cfg, "B"),
                "h4_source": h4_src2,
                "daily_source": "fusion" if d1v2 is fbars else "yahoo",
            }
        else:
            short_v2 = {"error": f"insufficient history: h4={len(h4v2)} "
                                 f"daily={len(d1v2)}"}
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        short_v2 = {"error": str(exc)[:160]}
    # Pre-registered v3 batch (mechanism-driven ablations): the
    # follow-through short and the inverted flush-long, both on the
    # DEEP venue history so the pre-2025-04 period acts as validation.
    v3: dict[str, Any] | None = None
    try:
        h4v3, h4_src3 = await fetch_h4_ohlcv_deep(cfg)
        d1v3 = fbars if (fbars is not None and len(fbars) >= 400) else None
        if d1v3 is not None and len(h4v3) >= 220:
            v3 = {
                "h4_bars": len(h4v3), "h4_source": h4_src3,
                "daily_bars": len(d1v3),
                "daily_source": "fusion" if d1v3 is fbars else "yahoo",
                "short_follow_through": simulate_short_v3(h4v3, d1v3, cfg),
                "flush_long": [simulate_flush_long(h4v3, d1v3, cfg, m,
                                                   fee_side=fee_side)
                               for m in FLUSH_LONG_MODES],
                "short_v4": [simulate_short_v4(h4v3, d1v3, cfg, m)
                             for m in SHORT_V4_MODES],
                # v5 regime mirror (BTC1S): the inverse of the validated
                # daily ema200_filter long/cash, 2 vehicles x 2 windows,
                # no new fetch (Yahoo 10y = the daily study's bars,
                # Fusion daily = the parity section's bars).
                "regime_mirror": (
                    [simulate_regime_mirror(d1, cfg, vehicle=v,
                                            source="yahoo_10y")
                     for v in REGIME_MIRROR_VEHICLES]
                    + ([simulate_regime_mirror(d1v3, cfg, vehicle=v,
                                               source="fusion_daily")
                        for v in REGIME_MIRROR_VEHICLES]
                       if d1v3 is not None else [])
                ),
                # v6 phase B: the pre-registered deep-bear session
                # short, on the deep venue H4 history; gates computed
                # on the long Yahoo daily series (converged EMA200).
                "short_v6": simulate_short_v6(h4v3, d1, cfg),
                # v6 phase A: design diagnostic of the mirror's bear
                # episodes (descriptive, consulted BEFORE the v6 gates
                # are chosen and pre-registered).
                "v6_diagnostic": {
                    "yahoo_10y": v6_diagnostic(d1, cfg, source="yahoo_10y"),
                    "fusion_daily": (v6_diagnostic(d1v3, cfg,
                                                    source="fusion_daily")
                                     if d1v3 is not None else None),
                },
                # v7 phase A: feasibility map (entry events + raw
                # forward paths, no strategy decision in the engine).
                "v7_feasibility": v7_feasibility(d1, h4v3, cfg),
            }
        else:
            v3 = {"error": f"insufficient history: h4={len(h4v3)} "
                           f"daily={len(d1v3) if d1v3 else 0}"}
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        v3 = {"error": str(exc)[:160]}
    return {
        "bars": len(h4),
        "window_utc": [
            datetime.fromtimestamp(first, timezone.utc).isoformat(),
            datetime.fromtimestamp(last, timezone.utc).isoformat(),
        ],
        "up_trend_bars": up_bars,
        "up_trend_pct": round(up_bars / eligible * 100, 1),
        "up_trend_window_utc": ([
            datetime.fromtimestamp(first_up, timezone.utc).isoformat(),
            datetime.fromtimestamp(last_up, timezone.utc).isoformat(),
        ] if first_up is not None else None),
        "raw_signals": raw_signals,
        "fee_side_base_pct": round(fee_side * 100, 2),
        "variants": variants,
        "daily": daily,
        "fusion_parity": fusion_parity,
        "short_breakdown": short,
        "short_breakdown_v2": short_v2,
        "v3_studies": v3,
    }
