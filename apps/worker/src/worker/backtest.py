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
        "fee_side_base_pct": round(fee_side * 100, 2),
        "variants": variants,
        "daily": daily,
        "fusion_parity": fusion_parity,
    }
