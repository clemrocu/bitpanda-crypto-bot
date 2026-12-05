"""Pure guardrails: day caps, pauses, cooldowns, exits and quote cost checks.

Every function here is deterministic and side-effect free: it computes what
the session may or must do from the account state and the clock context.
This module is the project's core risk surface: change it with care.
"""

from datetime import datetime, timedelta


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def day_stop_hit(state: dict, config) -> bool:
    """True when the day's realized P/L reached the daily stop (fraction of
    the bot budget). Blocks new entries; never forces a position out."""
    pnl = state.get("today_realized_pnl")
    if pnl is None:
        return False
    return pnl <= config.daily_stop_pct * config.max_notional_eur


def in_cooldown(now_iso: str, last_ts: str | None, hours: float) -> bool:
    """True while ``hours`` have not passed since ``last_ts``."""
    last = _parse_ts(last_ts)
    if last is None:
        return False
    now = _parse_ts(now_iso)
    if now is None:
        return False
    return now < last + timedelta(hours=hours)


def entry_blocked_reason(state: dict, now_ctx: dict, config) -> str | None:
    """Why no new entry is allowed right now, or None when it is."""
    if state.get("read_error"):
        return "account state unreadable"
    if now_ctx["weekday"] not in config.weekdays:
        return "outside the allowed days"
    if state.get("position"):
        return "position already held (max 1)"
    if state.get("buys_today", 0) >= config.max_buys_per_day:
        return f"max {config.max_buys_per_day} buys/day reached"
    if day_stop_hit(state, config):
        return "daily stop reached"
    streak = state.get("consec_losses", 0)
    if streak >= config.max_consec_losses and in_cooldown(
        now_ctx["iso"], state.get("last_close"), config.pause_after_losses_hours
    ):
        return (f"{streak} consecutive losses: cooldown "
                f"{config.pause_after_losses_hours} h")
    if in_cooldown(now_ctx["iso"], state.get("last_sell"),
                   config.cooldown_after_sell_hours):
        return f"cooldown {config.cooldown_after_sell_hours} h after the last sell"
    return None


def entry_blocked_reason_daily(state: dict, config) -> str | None:
    """Why the daily regime strategy may not enter now, or None. Kept
    faithful to the validated 10y backtest: the swing-specific loss-pause
    and post-sell cooldown are NOT applied (they would change the strategy);
    only the caps the simulation kept: 1 position, 1 buy/day, daily stop."""
    if state.get("read_error"):
        return "account state unreadable"
    if state.get("position"):
        return "position already held (max 1)"
    if state.get("buys_today", 0) >= config.max_buys_per_day:
        return f"max {config.max_buys_per_day} buys/day reached"
    if day_stop_hit(state, config):
        return "daily stop reached"
    return None


def daily_decision(state: dict, regime: dict | None, config) -> tuple[str, str]:
    """(action, reason) of the EMA200 daily regime strategy, pure and
    stateless: BUY (regime long, flat, guardrails clear), SELL (regime cash,
    position held), HOLD (already aligned) or SKIP (blocked/unreadable).
    The basis/quote cost guardrails run later, on the live quote."""
    if regime is None:
        return "SKIP", "daily regime unreadable"
    close, e200 = regime["close"], regime["ema200"]
    if not regime["want_long"]:
        if state.get("position"):
            return "SELL", (f"regime cash: daily close {close:.0f} "
                            f"below EMA200 {e200:.0f}")
        return "HOLD", (f"regime cash: close {close:.0f} below "
                        f"EMA200 {e200:.0f}, flat")
    if state.get("position"):
        return "HOLD", (f"regime long: close {close:.0f} above "
                        f"EMA200 {e200:.0f}, position held")
    blocked = entry_blocked_reason_daily(state, config)
    if blocked:
        return "SKIP", f"guardrail: {blocked}"
    return "BUY", (f"regime long: daily close {close:.0f} above "
                   f"EMA200 {e200:.0f}")


def exit_reason(state: dict, levels: dict | None, now_ctx: dict, config) -> str | None:
    """Why the held position must be sold now (stop / tp / time), or None."""
    pos = state.get("position")
    if not pos or pos.get("qty", 0) <= 0:
        return None
    price = state.get("ticker")
    if not price:
        return None
    if levels:
        stop, tp = levels.get("stop"), levels.get("tp")
        if stop is not None and price <= stop:
            return "stop"
        if tp is not None and price >= tp:
            return "tp"
    opened = _parse_ts(pos.get("opened_at"))
    now = _parse_ts(now_ctx["iso"])
    if opened and now and now - opened > timedelta(days=config.max_holding_days):
        return "time-exit"
    return None


def spread_ok(ref_price: float, quote_price: float, entry: float, stop: float,
              config) -> bool:
    """The effective cost (quote price vs the Yahoo reference) must stay under
    a fraction of the structural stop distance (the cost is capped relative
    to the risk R)."""
    dist = abs(entry - stop)
    if dist <= 0 or not ref_price:
        return False
    return abs(quote_price - ref_price) <= config.max_spread_of_stop * dist


def quote_cost_ok(side: str, price_with_fee: float, fee: float,
                  ref_price: float, config) -> tuple[bool, str]:
    """(ok, reason): platform-truth cost check run BEFORE accepting a quote.
    BUY: cost = (price_with_fee - ref) / ref. SELL: cost = (ref - price_with_fee)/ref."""
    if not ref_price or not price_with_fee or price_with_fee <= 0:
        return False, "quote or reference price unreadable"
    if fee and fee / price_with_fee > config.max_fee_frac:
        return False, f"fee {fee / price_with_fee:.2%} above {config.max_fee_frac:.1%}"
    cost = (price_with_fee - ref_price) / ref_price
    if side == "SELL":
        cost = -cost
    if cost > config.max_cost_frac:
        return False, f"effective cost {cost:.2%} above {config.max_cost_frac:.1%}"
    return True, ""


def trade_budget_ok(side: str, notional: float, limits: dict | None,
                    config) -> tuple[bool, str]:
    """(ok, reason): the remaining daily budget of the API key must cover the
    trade; and a limit must be configured at all when require_trading_limit."""
    if limits is None:
        if config.require_trading_limit:
            return False, "no trading limit configured on the API key"
        return True, ""
    remaining = limits.get("buy_budget_remaining" if side == "BUY"
                           else "sell_budget_remaining")
    if remaining is None:
        return True, ""
    if notional > float(remaining):
        return False, (f"notional {notional:.2f} EUR above the remaining daily "
                       f"budget {float(remaining):.2f} EUR")
    return True, ""
