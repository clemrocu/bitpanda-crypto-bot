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
are CFDs with a DAILY re-leverage. Between two UTC midnights the token NAV
moves k x the underlying move measured from the previous day close (k = +2
for 2x Long, -1 for 1x Short); each midnight crossed charges a financing fee
(day_fee, fraction of NAV: the helpdesk grid is 0.1 %/day of the leveraged
notional, i.e. 0.2 %/day of NAV for 2L and 0.1 %/day for 1S); entry costs 0,
exit costs 1 % (helpdesk grid; the token pages also display a "frais de
nuit 10 %" reading, run as a benign sensitivity). The simulation keeps
signal, stop, TP and time exits on the UNDERLYING (how the bot would drive
the position) and only re-prices the P/L through the token NAV.
"""

import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import structlog
from mistralai import workflows

from worker import strategy
from worker.config import SessionConfig

TIMEOUT = timedelta(seconds=120)
logger = structlog.get_logger("bitpanda-bot")
YAHOO_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"
H4_SECONDS = strategy.H4_SECONDS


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
# simulation
# ------------------------------------------------------------------
def simulate(bars: list[dict], cfg, *, fee_side: float,
             tp_r: float, trail: bool = False, macro: bool = False,
             token: str | None = None, short: bool = False,
             day_fee: float = 0.0, exit_fee: float = 0.01) -> dict[str, Any]:
    """One pass of the strategy over closed H4 bars, oldest first.

    Fills: stop/TP are checked against each bar's OHLC (gap opens respected,
    stop assumed first inside a bar); entry at the signal bar close. Spot
    mode: entry and exit both pay ``fee_side`` friction (0.99 % fee class +
    basis margin). Token mode (``token`` "2L"/"1S", Bitpanda Leverage CFD):
    0 % entry fee, ``exit_fee`` on close, ``day_fee`` of NAV per UTC midnight
    crossed, daily re-leverage (NAV compounds k x the underlying day return).
    Short mode (``short``) trades the bearish mirror signal on the 1S token.
    Guardrails: cooldown after each sell, 48 h pause after 2 consecutive
    losses, 1 buy per day. All-in, budget compounded.
    ``trail``: no fixed TP, exit when a bar closes back through the EMA20.
    """
    k = {"2L": 2.0, "1S": -1.0}.get(token) if token else None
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
                    pos["nav"] *= (1 - day_fee)
                    pos["ref"] = bars[i - 1]["close"]
                    pos["day"] = dj
            exit_price = reason = None
            if short:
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
                    nav_exit = pos["nav"] * (1 + k * (exit_price / pos["ref"] - 1))
                    proceeds = pos["cost"] * nav_exit * (1 - exit_fee)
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
                    nav_mtm = pos["nav"] * (1 + k * (b["close"] / pos["ref"] - 1))
                    mtm = pos["cost"] * nav_mtm * (1 - exit_fee)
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
                if start_i == 0:
                    start_i = i
                cost = equity  # all-in
                if short:
                    dist = sig["stop"] - sig["entry"]
                    tp = None if trail else sig["entry"] - tp_r * dist
                else:
                    dist = sig["entry"] - sig["stop"]
                    tp = None if trail else sig["entry"] + tp_r * dist
                if token:
                    pos = {"bar": i, "ts": b["ts"], "entry": sig["entry"],
                           "stop": sig["stop"], "tp": tp, "cost": cost,
                           "nav": 1.0, "ref": sig["entry"], "day": day}
                else:
                    qty = cost / (sig["entry"] * (1 + fee_side))
                    pos = {"bar": i, "ts": b["ts"], "entry": sig["entry"],
                           "stop": sig["stop"], "tp": tp, "qty": qty, "cost": cost}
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
# activity + fetch
# ------------------------------------------------------------------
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
    step = {"1h": 3600, "30m": 1800, "15m": 900}[interval]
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
    # Bitpanda Leverage tokens (BTC2L on the same long signals, BTC1S on the
    # bearish mirror signals). Helpdesk grid: 0 % entry, 1 % exit, daily
    # financing 0.1 % of the leveraged notional (0.2 %/day of NAV for 2L,
    # 0.1 %/day for 1S). "page" sensitivity: the token price pages display
    # "frais de nuit 10 %" (read as 10 % p.a. of NAV) — the benign bound.
    variants.append(simulate(h4, cfg, fee_side=fee_side, tp_r=3.0,
                             token="2L", day_fee=0.002, exit_fee=0.01))
    variants.append(simulate(h4, cfg, fee_side=fee_side, tp_r=3.0,
                             token="1S", short=True, day_fee=0.001, exit_fee=0.01))
    variants.append(simulate(h4, cfg, fee_side=fee_side, tp_r=3.0,
                             token="2L", day_fee=0.10 / 365, exit_fee=0.01))
    variants.append(simulate(h4, cfg, fee_side=fee_side, tp_r=3.0,
                             token="1S", short=True, day_fee=0.10 / 365,
                             exit_fee=0.01))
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
        "variants": variants,
    }
