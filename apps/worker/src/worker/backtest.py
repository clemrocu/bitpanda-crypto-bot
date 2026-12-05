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

Leveraged token model (Bitpanda Leverage, e.g. BTC2L / BTC1S): the tokens
are CFDs with a DAILY re-leverage at UTC midnight. The NAV at any instant of
day D is NAV(midnight of D) * (1 + k * (P / DC - 1)) with DC = the underlying
close of the previous UTC day and k = +2 (2x Long) or -1 (1x Short). A trade
opened mid-day therefore earns (N_exit / N_entry) - 1, NOT k x the underlying
move from its own entry. Each midnight crossed while holding charges the
financing fee (day_fee, fraction of NAV: the helpdesk grid is 0.1 %/day of
the leveraged notional, i.e. 0.2 %/day of NAV for 2L and 0.1 %/day for 1S);
entry costs 0 %, exit costs 1 %. A same-day position crosses no midnight and
pays no financing fee: that is the intraday case, simulated exactly by
simulate_intraday on 1h bars. The token pages also display "frais de nuit
10 %", run as a benign fee sensitivity. Signals, stops, TPs and time exits
stay on the UNDERLYING (how the bot drives the position); only the P/L is
re-priced through the token NAV.
"""

import statistics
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
H4_SECONDS = strategy.H4_SECONDS
DAY_SECONDS = 86400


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


def _prev_day_closes(bars: list[dict]) -> list[float | None]:
    """pdc[i] = close of the last bar of the UTC day BEFORE bars[i]'s day
    (the daily re-leverage reference of the token), or None on the first
    day seen."""
    out: list[float | None] = [None] * len(bars)
    day = None
    last_close = None
    for i, b in enumerate(bars):
        d = _day_id(b["ts"])
        if day is None:
            day = d
        elif d != day:
            last_close = bars[i - 1]["close"]
            day = d
        out[i] = last_close
    return out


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


def _short_signal_at(bars: list[dict], i: int, ind: Indicators, cfg) -> dict | None:
    """Bearish mirror of _signal_at: H4 downtrend (EMA 20 < 50 < 200), rally
    INTO the EMA20 zone, rejection candle. Entry at the close, structural
    stop above the swing high, mirrored distance bounds. Study-only variant
    for the BTC1S (1x short token) question; the live strategy stays long
    only."""
    if i + 1 < 210:
        return None
    e20, e50, e200 = ind.e[20], ind.e[50], ind.e[200]
    last = bars[i]
    if not (e20 < e50 < e200 and last["close"] < e200):
        return None
    a = ind.atr()
    if a is None or a <= 0:
        return None
    far, near = e20 + cfg.zone_atr * a, e20 - cfg.touch_atr * a
    window = bars[i - 2: i + 1]
    if not any(b["high"] >= near for b in window):
        return None
    if any(b["close"] > far for b in window):
        return None
    prev = bars[i - 1]
    down_candle = last["close"] < last["open"] and last["close"] < prev["close"]
    rng = (last["high"] - last["low"]) or 1e-12
    close_pos = (last["close"] - last["low"]) / rng
    if not (down_candle and close_pos <= 0.4):
        return None
    entry = last["close"]
    swing = bars[i - cfg.swing_bars + 1: i + 1]
    stop = max(b["high"] for b in swing) + cfg.stop_atr * a
    dist = stop - entry
    if dist <= 0 or dist > cfg.max_stop_frac * entry:
        return None
    if dist < max(cfg.min_stop_frac * entry, 1.5 * a):
        return None
    return {"entry": entry, "stop": stop}


# ------------------------------------------------------------------
# leveraged token NAV helpers (daily re-leverage at UTC midnight)
# ------------------------------------------------------------------
def _token_open_nav(entry: float, dc: float | None, k: float) -> float:
    """NAV level (in units of the NAV at the last re-leverage) when the
    underlying sits at ``entry`` during a day whose re-leverage reference
    (previous UTC day close) is ``dc``. ``dc`` None -> fresh reference."""
    if dc is None or dc <= 0:
        return 1.0
    return 1.0 + k * (entry / dc - 1.0)


def _token_level(price: float, dc: float, k: float) -> float:
    return 1.0 + k * (price / dc - 1.0)


# Bitpanda Margin Trading fee grid (helpdesk, positions opened after
# 08 July 2026): 0 % opening, funding 0.03 % of the BORROWED amount per 4 h
# (tier 1 = days 1-60; every hold here is <= 21 days so tier 1 always
# applies), closing 0.3 % of the position value, liquidation ~1 % when the
# margin level (position value / (borrowed + accrued fees)) falls under
# ~105-110 %. LONG only: SHORT returns 422 on the public API.
MARGIN_FUNDING_4H = 0.0003
MARGIN_CLOSE = 0.003
MARGIN_LIQ_LEVEL = 1.10


# ------------------------------------------------------------------
# simulation (multi-day holds on H4 bars)
# ------------------------------------------------------------------
def simulate(bars: list[dict], cfg, *, fee_side: float,
             tp_r: float, trail: bool = False, macro: bool = False,
             token: str | None = None, short: bool = False,
             day_fee: float = 0.0, exit_fee: float = 0.01,
             margin_lev: float | None = None,
             margin_funding_4h: float = MARGIN_FUNDING_4H) -> dict[str, Any]:
    """One pass of the strategy over closed H4 bars, oldest first.

    Fills: stop/TP are checked against each bar's OHLC (gap opens respected,
    stop assumed first inside a bar); entry at the signal bar close. Spot
    mode: entry and exit both pay ``fee_side`` friction (0.99 % fee class +
    basis margin). Token mode (``token`` "2L"/"1S", Bitpanda Leverage CFD):
    exact daily-rebalance NAV (see module docstring), 0 % entry fee,
    ``exit_fee`` on close, ``day_fee`` of NAV per UTC midnight crossed.
    Short mode (``short``) trades the bearish mirror signal on the 1S token.
    Margin mode (``margin_lev`` 2..10, Bitpanda Margin Trading, LONG only):
    real leveraged spot, 0 % opening, funding 0.03 %/4 h of the borrowed
    amount accrued per H4 bar held (added to the debt), closing 0.3 % of the
    position value, forced liquidation (collateral fully lost) when the
    margin level at the bar low drops under MARGIN_LIQ_LEVEL.
    Guardrails: cooldown after each sell, 48 h pause after 2 consecutive
    losses, 1 buy per day. All-in, budget compounded.
    ``trail``: no fixed TP, exit when a bar closes back through the EMA20.
    """
    k = {"2L": 2.0, "1S": -1.0}.get(token) if token else None
    if margin_lev is not None:
        if short:
            raise ValueError("Bitpanda margin trading is LONG only")
        if token:
            raise ValueError("token and margin modes are exclusive")
    pdc = _prev_day_closes(bars) if token else None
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
            if token:
                dj = _day_id(b["ts"])
                if dj != pos["day"]:
                    # close the finished day segment at the rebalance price,
                    # charge the nightly financing fee, re-reference the NAV
                    pos["nav"] *= _token_level(bars[i - 1]["close"],
                                              pos["ref"], k)
                    pos["nav"] *= (1 - day_fee)
                    pos["ref"] = bars[i - 1]["close"]
                    pos["day"] = dj
            margin_liq = False
            if margin_lev is not None:
                # funding accrues per 4 h bar held, on the borrowed amount,
                # added to the debt (not deducted from the collateral)
                pos["fees"] += margin_funding_4h * pos["borrowed"]
                v_low = margin_lev * pos["cost"] * (b["low"] / pos["entry"])
                if v_low / (pos["borrowed"] + pos["fees"]) < MARGIN_LIQ_LEVEL:
                    margin_liq = True
            exit_price = reason = None
            if margin_liq:
                # forced liquidation at the bar low: the collateral (and the
                # 1 % liquidation fee) is gone
                exit_price, reason = b["low"], "liq"
            elif short:
                if b["open"] >= pos["stop"]:
                    exit_price, reason = b["open"], "stop"
                elif b["high"] >= pos["stop"]:
                    exit_price, reason = pos["stop"], "stop"
                elif pos["tp"] is not None and b["open"] <= pos["tp"]:
                    exit_price, reason = b["open"], "tp"
                elif pos["tp"] is not None and b["low"] <= pos["tp"]:
                    exit_price, reason = pos["tp"], "tp"
                elif trail and b["close"] > ind.e[20] and i > pos["bar"]:
                    exit_price, reason = b["close"], "trail"
            else:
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
                if token:
                    # pos["nav"] tracks N_day_base / N_entry: the exit factor
                    # IS the return since entry (no extra nav0 division, and
                    # the entry->midnight segment must not be counted twice).
                    nav_exit = pos["nav"] * _token_level(exit_price,
                                                        pos["ref"], k)
                    factor = max(nav_exit, 0.0) * (1 - exit_fee)
                    proceeds = pos["cost"] * factor
                elif margin_lev is not None:
                    if reason == "liq":
                        proceeds = 0.0
                    else:
                        v = (margin_lev * pos["cost"]
                             * (exit_price / pos["entry"]))
                        proceeds = (v - pos["borrowed"] - pos["fees"]
                                    - MARGIN_CLOSE * v)
                        proceeds = max(proceeds, 0.0)
                else:
                    qty = pos["qty"]
                    proceeds = qty * exit_price * (1 - fee_side)
                equity = proceeds
                pnl = proceeds - pos["cost"]
                if short:
                    r = (pos["entry"] - exit_price) / (pos["stop"] - pos["entry"]) \
                        if pos["stop"] != pos["entry"] else 0.0
                else:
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
                if token:
                    nav_mtm = pos["nav"] * _token_level(b["close"],
                                                        pos["ref"], k)
                    mtm = pos["cost"] * max(nav_mtm, 0.0) * (1 - exit_fee)
                elif margin_lev is not None:
                    v = (margin_lev * pos["cost"]
                         * (b["close"] / pos["entry"]))
                    mtm = (v - pos["borrowed"] - pos["fees"]
                           - MARGIN_CLOSE * v)
                    mtm = max(mtm, 0.0)
                else:
                    mtm = pos["qty"] * b["close"] * (1 - fee_side)
                peak = max(peak, mtm)
                max_dd = max(max_dd, (peak - mtm) / peak)
        else:
            sig = _short_signal_at(bars, i, ind, cfg) if short \
                else _signal_at(bars, i, ind, cfg)
            if macro and not ind.macro_up():
                sig = None
            can = (sig is not None and b["ts"] > paused_until
                   and b["ts"] - last_sell_ts >= cfg.cooldown_after_sell_hours * 3600)
            day = _day_id(b["ts"])
            if can and day == last_buy_date:
                can = False
            if can:
                cost = equity  # all-in
                if short:
                    dist = sig["stop"] - sig["entry"]
                    tp = None if trail else sig["entry"] - tp_r * dist
                else:
                    dist = sig["entry"] - sig["stop"]
                    tp = None if trail else sig["entry"] + tp_r * dist
                new_pos = None
                if token:
                    ref = pdc[i] if pdc[i] is not None else sig["entry"]
                    nav0 = _token_open_nav(sig["entry"], pdc[i], k)
                    # nav0 <= 0.5: the token would sit in margin-close
                    # territory intraday (NAV halved vs the day base) and
                    # is not tradeable -> skip the entry.
                    if nav0 > 0.5:
                        # nav = N_day_base / N_entry: 1.0 at the entry only
                        # when entry == the day re-leverage reference.
                        new_pos = {"bar": i, "ts": b["ts"],
                                   "entry": sig["entry"], "stop": sig["stop"],
                                   "tp": tp, "cost": cost, "nav0": nav0,
                                   "nav": 1.0 / nav0, "ref": ref, "day": day}
                elif margin_lev is not None:
                    new_pos = {"bar": i, "ts": b["ts"], "entry": sig["entry"],
                               "stop": sig["stop"], "tp": tp, "cost": cost,
                               "lev": margin_lev,
                               "borrowed": cost * (margin_lev - 1.0),
                               "fees": 0.0}
                else:
                    qty = cost / (sig["entry"] * (1 + fee_side))
                    new_pos = {"bar": i, "ts": b["ts"], "entry": sig["entry"],
                               "stop": sig["stop"], "tp": tp, "qty": qty,
                               "cost": cost}
                if new_pos is not None:
                    pos = new_pos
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
        "token": token, "short": short,
        "day_fee_pct": round(day_fee * 100, 4) if token else None,
        "exit_fee_pct": round(exit_fee * 100, 2) if token else None,
        "margin_lev": margin_lev,
        "margin_funding_4h_pct": round(margin_funding_4h * 100, 4)
        if margin_lev is not None else None,
        "fee_side_pct": round(fee_side * 100, 2),
        "trades": len(trades), "wins": len(wins),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "avg_r": round(statistics.fmean([t["r"] for t in trades]), 3) if trades else None,
        "total_pnl_eur": round(sum(t["pnl_eur"] for t in trades), 2),
        "return_pct": round((equity / cfg.max_notional_eur - 1) * 100, 2),
        "max_dd_pct": round(max_dd * 100, 2),
        "in_market_pct": round(in_market_bars / max(1, len(bars) - 210) * 100, 1),
        "exits": {r: sum(1 for t in trades if t["reason"] == r)
                  for r in ("stop", "tp", "time", "trail", "liq")},
        "buyhold_pct_gross": round(bh, 2),
        "first_signal_bar": start_i or None,
        "trade_log": trades,
    }


# ------------------------------------------------------------------
# intraday simulation (same-day round trips on 1h bars, flat before UTC
# midnight: no nightly financing fee, 0 % entry + 1 % exit friction)
# ------------------------------------------------------------------
INTRADAY_MODES = ("base2L", "base1S", "trend2L", "trend1S", "trendboth",
                  "orb2L", "orb1S", "orbboth", "marg2x",
                  "oracle1S", "oracle1S_fall")


def _h4_regime(h4: list[dict], ind: Indicators, p4: list, ts_day_start: int,
               last4_close: list) -> tuple[bool, bool]:
    """Advance the shared H4 indicator state to the last H4 bar closed
    before ``ts_day_start`` and return (up, down) EMA regime. ``p4`` is a
    one-element cursor, ``last4_close`` a one-element close cache."""
    while p4[0] < len(h4) and h4[p4[0]]["ts"] + H4_SECONDS <= ts_day_start:
        i = p4[0]
        ind.update(h4[i], h4[i - 1]["close"] if i else None)
        last4_close[0] = h4[i]["close"]
        p4[0] += 1
    if p4[0] < 210 or ind.e[200] is None:
        return False, False
    c = last4_close[0]
    up = ind.e[20] > ind.e[50] > ind.e[200] and c > ind.e[200]
    dn = ind.e[20] < ind.e[50] < ind.e[200] and c < ind.e[200]
    return up, dn


def simulate_intraday(h1: list[dict], cfg, *, mode: str,
                      exit_fee: float = 0.01,
                      day_cap: float = 50.0) -> dict[str, Any]:
    """One intraday pass on 1h bars: at most ONE round trip per UTC day,
    always flat before midnight (no financing fee), all-in capped at
    ``day_cap`` (the 50 EUR/day trading limit of the bot key).

    Modes:
      base2L/base1S   hold the 2L/1S token from the first to the last hour
                      of every day (pure 2x/-1x daily beta, cost baseline)
      trend2L/trend1S same, but only on days whose H4 EMA regime (computed
                      at midnight, >= 210 closed H4 bars) is up/down
      trendboth      2L on up days, 1S on down days, cash otherwise
      orb2L/orb1S    opening-range breakout: range = hours 0-3, enter on an
                      hourly close beyond the range edge (hours 4..20),
                      stop at the range midpoint, forced flat at hour 22
      orbboth        first breakout direction of the day wins
      marg2x         2x MARGIN (real leveraged spot, not a token) long every
                      day hour 0 -> hour 22: 0 % opening, funding 0.03 %/4 h
                      of the borrowed part, 0.3 % closing fee
      oracle1S       PERFECT-FORESIGHT same-day short (advisory CEILING,
                      not a tradeable rule): buy the 1S token at the day's
                      best hourly close BEFORE its deepest intra-day drop
                      and sell at the bottom of that drop, flat before
                      midnight; skips monotonic up days (no shortable
                      sequence). No real signal can do better intra-day.
      oracle1S_fall   same, plus hindsight DAY selection: only days that
                      actually close below their first hourly close (the
                      bot would also need to know in advance which days
                      fall)

    Token P/L: exact daily-rebalance NAV relative to the previous day close
    (see module docstring); exit pays ``exit_fee``; the 50 % margin close is
    approximated as a forced exit when the token NAV halves from its entry.
    """
    k_mode = 2.0 if "2L" in mode else (-1.0 if "1S" in mode else None)
    h4 = strategy.to_h4(h1)
    ind = Indicators(cfg.atr_period)
    p4 = [0]
    last4_close = [None]
    # group 1h bars by UTC day
    days: list[tuple[int, list[dict]]] = []
    cur_day, cur = None, []
    for b in h1:
        d0 = (b["ts"] // DAY_SECONDS) * DAY_SECONDS
        if d0 != cur_day:
            if cur:
                days.append((cur_day, cur))
            cur_day, cur = d0, []
        cur.append(b)
    if cur:
        days.append((cur_day, cur))

    equity = cfg.max_notional_eur
    peak = equity
    max_dd = 0.0
    trades: list[dict[str, Any]] = []
    mco = 0
    skipped_days = 0
    dc_prev: float | None = None

    for d0, day_bars in days:
        up, dn = _h4_regime(h4, ind, p4, d0, last4_close)
        hours = {int((b["ts"] - d0) // 3600): b for b in day_bars}
        if len(hours) < 23 or 0 not in hours or 22 not in hours:
            skipped_days += 1
            dc_prev = day_bars[-1]["close"]
            continue
        dc = dc_prev
        k_dir: float | None
        if mode == "base2L":
            k_dir = 2.0
        elif mode == "base1S":
            k_dir = -1.0
        elif mode == "trend2L":
            k_dir = 2.0 if up else None
        elif mode == "trend1S":
            k_dir = -1.0 if dn else None
        elif mode == "trendboth":
            k_dir = 2.0 if up else (-1.0 if dn else None)
        elif mode == "marg2x":
            k_dir = 2.0
        elif mode in ("oracle1S", "oracle1S_fall"):
            k_dir = None          # handled by the oracle branch below
        else:  # opening-range breakout modes
            k_dir = None
        entry = exit_price = stop = None
        entry_hour = exit_hour = None
        reason = None
        if mode in ("oracle1S", "oracle1S_fall"):
            # Perfect-foresight same-day short of the clarified client
            # strategy: buy BTC1S before the fall (the highest hourly
            # close preceding the day's deepest drop) and sell it before
            # the rebound (the lowest close of that drop). Parameter-free
            # by construction; bounds EVERY realizable same-day rule.
            hs = sorted(hours)
            seq = [hours[h]["close"] for h in hs]
            best = None          # (drop, entry idx, exit idx)
            top, top_i = seq[0], 0
            for j in range(1, len(seq)):
                if seq[j] > top:
                    top, top_i = seq[j], j
                drop = top - seq[j]
                if drop > 0 and (best is None or drop > best[0]):
                    best = (drop, top_i, j)
            if mode == "oracle1S_fall" and seq[-1] >= seq[0]:
                best = None     # hindsight: this day does not fall
            if best is None:
                dc_prev = day_bars[-1]["close"]
                continue
            _, bi, bj = best
            entry, exit_price = seq[bi], seq[bj]
            entry_hour, exit_hour = hs[bi], hs[bj]
            k_eff = -1.0
            reason = "oracle"
        elif k_dir is not None:
            entry = hours[0]["close"]
            entry_hour = 0
            exit_price = hours[22]["close"]
            exit_hour = 22
            reason = "eod"
            k_eff = k_dir
        else:
            range_bars = [hours[h] for h in (0, 1, 2, 3) if h in hours]
            if len(range_bars) == 4:
                rh = max(b["high"] for b in range_bars)
                rl = min(b["low"] for b in range_bars)
                mid = (rh + rl) / 2.0
                allow_long = mode in ("orb2L", "orbboth")
                allow_short = mode in ("orb1S", "orbboth")
                k_eff = None
                for h in sorted(hours):
                    if h < 4 or h > 20:
                        continue
                    b = hours[h]
                    if k_eff is None:
                        if allow_long and b["close"] > rh:
                            entry, entry_hour, stop = b["close"], h, mid
                            k_eff = 2.0
                        elif allow_short and b["close"] < rl:
                            entry, entry_hour, stop = b["close"], h, mid
                            k_eff = -1.0
                        continue
                    # manage the open ORB position on the underlying
                    if k_eff > 0:
                        if b["open"] <= stop:
                            exit_price, exit_hour, reason = b["open"], h, "stop"
                            break
                        if b["low"] <= stop:
                            exit_price, exit_hour, reason = stop, h, "stop"
                            break
                    else:
                        if b["open"] >= stop:
                            exit_price, exit_hour, reason = b["open"], h, "stop"
                            break
                        if b["high"] >= stop:
                            exit_price, exit_hour, reason = stop, h, "stop"
                            break
                if k_eff is not None and exit_price is None:
                    exit_price = hours[22]["close"]
                    exit_hour = 22
                    reason = "eod"
                if k_eff is None:
                    dc_prev = day_bars[-1]["close"]
                    continue
            else:
                skipped_days += 1
                dc_prev = day_bars[-1]["close"]
                continue
        if entry is None or exit_price is None:
            dc_prev = day_bars[-1]["close"]
            continue
        cost = min(equity, day_cap)
        if mode.startswith("marg"):
            # margin (real leveraged spot): funding on the borrowed part
            # prorated per held hour; closing fee on the position value
            u = exit_price / entry - 1.0
            v = k_eff * (1.0 + u)  # position value per unit of collateral
            funding = (MARGIN_FUNDING_4H * (k_eff - 1.0)
                       * (exit_hour - entry_hour) / 4.0)
            rr = v - (k_eff - 1.0) - funding - MARGIN_CLOSE * v
            r = max(rr - 1.0, -1.0)
            proceeds = cost * (1.0 + r)
        else:
            n0 = _token_open_nav(entry, dc, k_eff)
            # first day of the window: no re-leverage reference yet -> the
            # token NAV is by convention flat (same None convention as n0).
            nx = _token_level(exit_price, dc, k_eff) if dc is not None else 1.0
            r = (nx / n0 - 1.0) if abs(n0) > 1e-9 else -1.0
            if abs(n0) > 1e-9 and nx / n0 <= 0.5:
                mco += 1  # token NAV halved from entry: margin-close territory
            proceeds = cost * (1 + r) * (1 - exit_fee)
        equity = equity - cost + proceeds
        pnl = proceeds - cost
        trades.append({
            "day": _day_id(d0), "k": k_eff,
            "entry_hour": entry_hour, "exit_hour": exit_hour,
            "entry": round(entry, 2), "exit": round(exit_price, 2),
            "under_pct": round((exit_price / entry - 1) * 100, 3),
            "pct": round(pnl / cost * 100, 3),
            "pnl_eur": round(pnl, 2), "reason": reason,
            "hold_hours": (exit_hour or 0) - (entry_hour or 0),
        })
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak)
        dc_prev = day_bars[-1]["close"]

    wins = [t for t in trades if t["pnl_eur"] > 0]
    pcts = [t["pct"] for t in trades]
    return {
        "mode": mode,
        "exit_fee_pct": round(exit_fee * 100, 2),
        "day_cap_eur": day_cap,
        "trades": len(trades), "wins": len(wins),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "avg_pct": round(statistics.fmean(pcts), 3) if trades else None,
        "avg_under_pct": round(statistics.fmean([t["under_pct"] for t in trades]), 3)
        if trades else None,
        "total_pnl_eur": round(sum(t["pnl_eur"] for t in trades), 2),
        "return_pct": round((equity / cfg.max_notional_eur - 1) * 100, 2),
        "max_dd_pct": round(max_dd * 100, 2),
        "avg_hold_hours": round(statistics.fmean([t["hold_hours"] for t in trades]), 1)
        if trades else None,
        "mco": mco, "skipped_days": skipped_days,
        "exits": {r: sum(1 for t in trades if t["reason"] == r)
                  for r in ("stop", "eod", "oracle")},
    }


def daily_stats(h1: list[dict]) -> dict[str, Any]:
    """Underlying daily move statistics over the fetched window."""
    day_close: dict[int, float] = {}
    for b in h1:
        d0 = (b["ts"] // DAY_SECONDS) * DAY_SECONDS
        day_close[d0] = b["close"]
    keys = sorted(day_close)
    moves = [(day_close[keys[i]] / day_close[keys[i - 1]] - 1) * 100
             for i in range(1, len(keys))]
    big = sum(1 for m in moves if abs(m) >= 1.0)
    return {
        "days": len(moves),
        "avg_abs_daily_move_pct": round(statistics.fmean([abs(m) for m in moves]), 3),
        "median_abs_daily_move_pct": round(statistics.median([abs(m) for m in moves]), 3),
        "pct_days_move_over_1pct": round(big / len(moves) * 100, 1) if moves else None,
    }


# ------------------------------------------------------------------
# activity + fetch
# ------------------------------------------------------------------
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

# Leveraged overlays of the SAME pre-registered ema200_filter regime, on
# the two leveraged vehicles Bitpanda offers. Fee grids are the official
# helpdesk ones (no tuning): BTC1S = 1x short L-Token, 0 % entry, 1 % exit
# commission, 0.1 %/night financing of NAV, forced close at -50 % NAV;
# Margin 2x = 0 % opening, 0.03 %/4 h funding of the borrowed amount
# (0.18 %/day; "_hi" reads the marketing rounding as a pessimistic
# 0.3 %/day), 0.3 % closing fee on position value, forced liquidation
# below ~110 % margin level (equity <= 10 % of the borrowed amount),
# 1 % liquidation fee, negative-balance protection.
DAILY_LEV_MODES = ("ema200_short_1s", "ema200_margin_2x",
                   "ema200_margin_2x_hi", "ema200_short_1s_momo",
                   "ema200_margin_2x_momo", "crash_short_1s",
                   "rebound_margin_2x", "crash_ongoing_short_1s",
                   "crash_anticip_15_1s", "crash_anticip_20_1s",
                   "crash_1d_10_1s", "crash_3d_15_1s", "crash_14d_25_1s")
DAILY_LEV_SPEC = {
    "ema200_short_1s": {"side": "short", "night_fee": 0.001,
                        "exit_fee": 0.01},
    "ema200_margin_2x": {"side": "long", "lev": 2.0, "day_fee": 0.0018,
                        "exit_fee": 0.003},
    "ema200_margin_2x_hi": {"side": "long", "lev": 2.0, "day_fee": 0.003,
                            "exit_fee": 0.003},
    # Short-term trend confirmation (close vs the EMA50 of daily closes) on
    # top of the regime: entries need BOTH the regime flag and the EMA50
    # confirmation, exits ride the confirmation-line cross. Pre-registered
    # once for each vehicle (rationale: fewer whipsaw entries, fewer
    # funding days); NOT tuned, reported regardless of outcome.
    "ema200_short_1s_momo": {"side": "short", "night_fee": 0.001,
                             "exit_fee": 0.01, "confirm_ema50": True},
    "ema200_margin_2x_momo": {"side": "long", "lev": 2.0, "day_fee": 0.0018,
                              "exit_fee": 0.003, "confirm_ema50": True},
    # Event-driven setups (pre-registered round-number thresholds, no
    # tuning): a BRUTAL CRASH = 7-day return <= -25 % -> short BTC1S
    # (ride the fall), a POWERFUL REBOUND = 7-day return >= +20 % ->
    # margin 2x long (ride the bounce). Pure event triggers (no regime
    # filter: the event IS the setup), one position at a time, fixed
    # 30-day time exit, vehicle fee models unchanged.
    "crash_short_1s": {"side": "short", "night_fee": 0.001, "exit_fee": 0.01,
                       "event_7d": -0.25, "hold_days": 30},
    "rebound_margin_2x": {"side": "long", "lev": 2.0, "day_fee": 0.0018,
                          "exit_fee": 0.003, "event_7d": 0.20,
                          "hold_days": 30},
    # ONGOING crash state (Clément's reading: BTC1S is justified WHILE
    # the brutal crash is in progress, not on a blind 30-day hold):
    # short while the 7-day return stays <= -25 %, exit the day the
    # state ends (7-day return > -25 %), re-enter if it fires again.
    # Same vehicle fees; no time exit, no regime filter.
    "crash_ongoing_short_1s": {"side": "short", "night_fee": 0.001,
                               "exit_fee": 0.01, "event_7d": -0.25,
                               "exit_7d": -0.25},
    # ANTICIPATORY crash state (Clément's ask: the push should orient him
    # toward BTC1S BEFORE the fall is complete, not after the -25 %
    # "brutal crash" state becomes observable). Same state machine as
    # crash_ongoing with the trigger moved EARLIER on the pre-registered
    # round thresholds -15 % and -20 % 7-day return: enter while the
    # 7-day return <= threshold, exit the day it recovers above. Fixed
    # a priori, no tuning, reported whatever the outcome.
    "crash_anticip_15_1s": {"side": "short", "night_fee": 0.001,
                            "exit_fee": 0.01, "event_7d": -0.15,
                            "exit_7d": -0.15},
    "crash_anticip_20_1s": {"side": "short", "night_fee": 0.001,
                            "exit_fee": 0.01, "event_7d": -0.20,
                            "exit_7d": -0.20},
    # LOOKBACK family (Clément's ask: revoir les seuils - the 7-day lookback
    # makes the crash state observable only once most of the fall is done).
    # Same ongoing state machine and BTC1S fee model, with the event window
    # generalized (event_lb); pre-registered round thresholds fixed a priori,
    # no tuning, reported whatever the outcome: 1-day return <= -10 % (the
    # Dec-2026 krach class: -11 to -15 % days), 3-day <= -15 %, 14-day
    # <= -25 % (slow cascades). Spectrum now spans 1/3/7/14-day windows.
    "crash_1d_10_1s": {"side": "short", "night_fee": 0.001,
                      "exit_fee": 0.01, "event_7d": -0.10,
                      "exit_7d": -0.10, "event_lb": 1},
    "crash_3d_15_1s": {"side": "short", "night_fee": 0.001,
                      "exit_fee": 0.01, "event_7d": -0.15,
                      "exit_7d": -0.15, "event_lb": 3},
    "crash_14d_25_1s": {"side": "short", "night_fee": 0.001,
                       "exit_fee": 0.01, "event_7d": -0.25,
                       "exit_7d": -0.25, "event_lb": 14},
}


def simulate_daily_lev(bars: list[dict], cfg, *, mode: str = "ema200_short_1s"
                       ) -> dict[str, Any]:
    """Leveraged overlays of the winning ema200_filter daily regime.

    Same regime flag as the live strategy (close vs the incrementally
    seeded EMA200, strict comparisons). Unlike the spot mode (which keeps
    its validated warm-up behavior), entries only start after the full
    200-bar EMA warm-up: the advisory must not trade seed noise. The
    short overlay is the exact mirror of the long one (short while
    close < EMA200). The "_momo" variants add the pre-registered EMA50
    short-term confirmation: entries need both flags, exits ride the
    EMA50 cross. The event modes ("crash_short_1s": 7-day return
    <= -25 % -> short; "rebound_margin_2x": 7-day return >= +20 % ->
    2x long) are pure event triggers with a fixed 30-day time exit, and
    "crash_ongoing_short_1s" holds the short ONLY while the crash
    state persists (7-day return <= -25 %), exiting the day it ends.
    The anticipatory twins "crash_anticip_15_1s" / "crash_anticip_20_1s"
    are the same ongoing-state machine with the earlier round triggers
    (-15 % / -20 % 7-day return). Evidence for the push advisory only:
    the API cannot trade margin and L-Tokens need manual terms
    acceptance, so the bot never executes these.

    Daily-granularity model: liquidation barriers are checked at each
    daily close, intraday paths are not simulated (a real forced close
    can only be worse). Equity is floored at 0 (negative-balance
    protection on both vehicles).
    """
    if mode not in DAILY_LEV_SPEC:
        raise ValueError(f"unknown leveraged daily mode: {mode}")
    spec = DAILY_LEV_SPEC[mode]
    short = spec["side"] == "short"
    closes: list[float] = []
    e200: float | None = None
    e50: float | None = None
    equity = cfg.max_notional_eur
    peak = equity
    max_dd = 0.0
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    in_market = 0
    liquidations = 0
    eq_list: list[float] = []

    for i, b in enumerate(bars):
        c = b["close"]
        closes.append(c)
        e200 = c if e200 is None else (
            c * (2.0 / 201) + e200 * (1 - 2.0 / 201))
        e50 = c if e50 is None else (
            c * (2.0 / 51) + e50 * (1 - 2.0 / 51))
        confirm = bool(spec.get("confirm_ema50"))
        hold_days = spec.get("hold_days")
        exit_7d = spec.get("exit_7d")
        ev_lb = spec.get("event_lb", 7)
        r7 = (c / closes[-(ev_lb + 1)] - 1.0) if len(closes) >= ev_lb + 1 \
            else None
        want_long = e200 is not None and c > e200
        want_short = e200 is not None and c < e200
        # momo modes: entries need the regime flag AND the EMA50
        # confirmation; exits ride the EMA50 cross (short-term trend
        # reversal), not the regime line
        short_entry = want_short and (not confirm or c < e50)
        short_exit = (c > e50) if confirm else want_long
        long_entry = want_long and (not confirm or c > e50)
        long_exit = (c < e50) if confirm else not want_long
        if pos is not None:
            days_held = i - pos["i"]
            if short:
                r = c / pos["prev_close"] - 1.0
                pos["prev_close"] = c
                nav = pos["nav"] * (1 - r) * (1 - spec["night_fee"])
                if nav <= 0.0:  # negative-balance protection
                    nav = 0.0
                forced = nav <= 0.5 * pos["eq0"]
                if exit_7d is not None:
                    # ongoing-event state machine: the short lives ONLY
                    # while the event state holds (7-day return <= the
                    # trigger), exit the day it ends
                    do_exit = forced or (r7 is None or r7 > exit_7d)
                else:
                    do_exit = forced or (days_held >= hold_days if hold_days
                                         else short_exit)
                if do_exit:
                    proceeds = nav * (1 - spec["exit_fee"])
                    _daily_close_trade(trades, pos, c, b["ts"], i, proceeds)
                    trades[-1]["side"] = "short"
                    trades[-1]["liquidated"] = bool(forced)
                    liquidations += int(forced)
                    equity = proceeds
                    pos = None
                else:
                    pos["nav"] = nav
                    equity = nav
            else:
                notional = spec["lev"] * pos["eq0"] * (c / pos["entry"])
                debt = pos["eq0"] * (1 + spec["day_fee"] * days_held)
                eq = notional - debt
                forced = eq <= 0.10 * pos["eq0"]
                do_exit = forced or (days_held >= hold_days if hold_days
                                     else long_exit)
                if do_exit:
                    if forced:
                        eq = max(0.0, eq - 0.01 * notional)
                    proceeds = max(0.0, eq - spec["exit_fee"] * notional)
                    _daily_close_trade(trades, pos, c, b["ts"], i, proceeds)
                    trades[-1]["side"] = "long"
                    trades[-1]["lev"] = spec["lev"]
                    trades[-1]["liquidated"] = bool(forced)
                    liquidations += int(forced)
                    equity = proceeds
                    pos = None
                else:
                    equity = eq
        if pos is None:
            ev = spec.get("event_7d")
            if ev is not None:
                # event-driven: from the first bar where the 7-day return
                # exists (no EMA warm-up: the event IS the setup)
                hit = r7 is not None and (
                    (ev < 0 and r7 <= ev) or (ev > 0 and r7 >= ev))
                if hit:
                    pos = {"entry": c, "ts": b["ts"], "i": i, "cost": equity,
                           "eq0": equity, "nav": equity, "prev_close": c}
            elif i < 200:
                pass  # full EMA200 warm-up: the advisory never trades seed noise
            elif short and short_entry:
                pos = {"entry": c, "ts": b["ts"], "i": i, "cost": equity,
                       "eq0": equity, "nav": equity, "prev_close": c}
            elif not short and long_entry:
                pos = {"entry": c, "ts": b["ts"], "i": i, "cost": equity,
                       "eq0": equity, "prev_close": c}
        if pos is not None:
            in_market += 1
        mtm = equity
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
        "liquidations": liquidations,
        "yearly_returns_pct": {str(k): round((v[1] / v[0] - 1) * 100, 1)
                               for k, v in sorted(yearly.items())},
        "trade_log": trades,
    }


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
    h1 = [
        {"ts": t, "open": float(o), "high": float(h), "low": float(l), "close": float(c)}
        for t, o, h, l, c in zip(ts, q["open"], q["high"], q["low"], q["close"])
        if None not in (o, h, l, c) and t + step <= now_epoch
    ]
    h1.sort(key=lambda c: c["ts"])
    return h1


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
    raw_short_signals = 0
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
            if _short_signal_at(h4, i, run, cfg) is not None:
                raw_short_signals += 1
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
    # Bitpanda Leverage tokens, multi-day holds (exact daily-rebalance NAV).
    # Helpdesk grid: 0 % entry, 1 % exit, financing 0.1 %/day of the leveraged
    # notional (0.2 %/day of NAV for 2L, 0.1 %/day for 1S); "page" sensitivity:
    # the token pages display "frais de nuit 10 %" (read as 10 % p.a. of NAV).
    variants.append(simulate(h4, cfg, fee_side=fee_side, tp_r=3.0,
                             token="2L", day_fee=0.002, exit_fee=0.01))
    variants.append(simulate(h4, cfg, fee_side=fee_side, tp_r=3.0,
                             token="1S", short=True, day_fee=0.001, exit_fee=0.01))
    variants.append(simulate(h4, cfg, fee_side=fee_side, tp_r=3.0,
                             token="2L", day_fee=0.10 / 365, exit_fee=0.01))
    variants.append(simulate(h4, cfg, fee_side=fee_side, tp_r=3.0,
                             token="1S", short=True, day_fee=0.10 / 365,
                             exit_fee=0.01))
    # Bitpanda Margin Trading (real leveraged spot, LONG only, API cannot
    # open/close positions yet): 0 % opening, funding 0.03 %/4 h of the
    # borrowed amount (tier 1), closing 0.3 % of position value, forced
    # liquidation under ~110 % margin level.
    variants.append(simulate(h4, cfg, fee_side=fee_side, tp_r=3.0,
                             margin_lev=2.0))
    variants.append(simulate(h4, cfg, fee_side=fee_side, tp_r=3.0,
                             margin_lev=3.0))
    # sensitivity: the marketing page rounds the financing to "0.3 %"
    variants.append(simulate(h4, cfg, fee_side=fee_side, tp_r=3.0,
                             margin_lev=2.0, margin_funding_4h=0.00075))
    # Intraday sleeve on the same window: same-day round trips on the tokens,
    # flat before UTC midnight (no financing fee), capped 50 EUR/day.
    intraday = [simulate_intraday(h1, cfg, mode=m) for m in INTRADAY_MODES]
    intraday.append(simulate_intraday(h1, cfg, mode="orbboth", exit_fee=0.015))
    # Friction share of the oracle ceiling: what the 1 % exit commission
    # alone removes from the perfect-foresight same-day short.
    intraday.append(simulate_intraday(h1, cfg, mode="oracle1S", exit_fee=0.0))
    # Daily-timeframe regime strategies on the longest Yahoo history: the
    # 1h/2y window holds a single bear regime, the daily window spans
    # several bull/bear cycles. All long-only spot (the only vehicle the
    # bot can execute through the v2 quotes API).
    d1 = await fetch_h1(cfg.yahoo_symbol, "1d", DAILY_RANGE)
    daily = ([simulate_daily(d1, cfg, fee_side=fee_side, mode=m)
              for m in DAILY_MODES] if len(d1) >= 400
             else [{"error": f"not enough daily bars: {len(d1)}"}])
    if len(d1) >= 400:
        # leveraged overlays of the same regime (advisory evidence only)
        daily += [simulate_daily_lev(d1, cfg, mode=m)
                  for m in DAILY_LEV_MODES]
    # Fusion vs Yahoo source agreement (only when the Fusion key is bound):
    # closes, EMA200 and regime flag on the common window, so switching the
    # live daily source to Fusion is validated on measured data first.
    fusion_parity = None
    fusion_key = fusion_lib.fusion_api_key()
    if fusion_key:
        try:
            fbars = await fusion_lib.fetch_daily(
                cfg.fusion_pair, min_bars=250, api_key=fusion_key)
            fusion_parity = (daily_parity(d1, fbars) if len(d1) >= 400
                             else {"error": "yahoo daily series too short"})
        except (httpx.HTTPError, RuntimeError) as exc:
            fusion_parity = {"error": str(exc)[:160]}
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
        "raw_short_signals": raw_short_signals,
        "fee_side_base_pct": round(fee_side * 100, 2),
        "daily_move_stats": daily_stats(h1),
        "variants": variants,
        "intraday": intraday,
        "daily": daily,
        "fusion_parity": fusion_parity,
    }
