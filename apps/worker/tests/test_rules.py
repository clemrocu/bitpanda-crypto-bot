"""Pure guardrail checks: runnable with or without pydantic installed.

Run from the repo root (CI) or anywhere: `python3 apps/worker/tests/test_rules.py`.
Exit 0 + "N/N PASS" when every check holds.
"""

import os
import sys
import types

try:
    import pydantic  # noqa: F401  (real dependency: preferred)
except ImportError:
    _stub = types.ModuleType("pydantic")

    class _BaseModel:  # minimal stand-in: class-level typed defaults only
        def __init__(self, **kw):
            for k, v in kw.items():
                setattr(self, k, v)

    class _Field:
        def __init__(self, *args, **kwargs):
            pass

    _stub.BaseModel = _BaseModel
    _stub.Field = _Field
    sys.modules["pydantic"] = _stub

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from worker import rules  # noqa: E402
from worker.config import SessionConfig  # noqa: E402

config = SessionConfig()
NOW = "2026-12-05T12:00:00+01:00"
NOW_CTX = {"iso": NOW, "weekday": 5, "minute_of_day": 720}


def check_day_stop():
    assert rules.day_stop_hit({"today_realized_pnl": -3.0}, config), "-3 EUR <= -2% x 95 EUR"
    assert not rules.day_stop_hit({"today_realized_pnl": -1.0}, config), "-1 EUR above the stop"
    assert not rules.day_stop_hit({}, config), "no pnl data -> no stop"
    return "day_stop_hit"


def check_blocked_position():
    state = {"position": {"qty": 0.001}}
    r = rules.entry_blocked_reason(state, NOW_CTX, config)
    assert r == "position already held (max 1)", r
    return "blocked: position held"


def check_blocked_buys_today():
    r = rules.entry_blocked_reason({"buys_today": 1}, NOW_CTX, config)
    assert r and "buys/day" in r, r
    return "blocked: buys/day cap"


def check_cooldown_after_sell():
    state = {"last_sell": "2026-12-05T06:00:00+01:00"}  # 6 h ago, cooldown 12 h
    r = rules.entry_blocked_reason(state, NOW_CTX, config)
    assert r and "cooldown" in r, r
    state = {"last_sell": "2026-12-04T20:00:00+01:00"}  # 16 h ago: over
    assert rules.entry_blocked_reason(state, NOW_CTX, config) is None
    return "cooldown after sell"


def check_consec_losses_pause():
    state = {"consec_losses": 2, "last_close": "2026-12-05T10:00:00+01:00"}
    r = rules.entry_blocked_reason(state, NOW_CTX, config)
    assert r and "consecutive losses" in r, r
    state = {"consec_losses": 2, "last_close": "2026-12-01T10:00:00+01:00"}  # >48 h
    assert rules.entry_blocked_reason(state, NOW_CTX, config) is None
    return "consecutive losses pause"


def check_ok_entry():
    r = rules.entry_blocked_reason({}, NOW_CTX, config)
    assert r is None, r
    return "clean entry allowed"


def check_exit_reasons():
    base = {"position": {"qty": 0.001, "opened_at": "2026-12-01T12:00:00+01:00"},
            "ticker": 100000.0}
    levels = {"stop": 98000.0, "tp": 106000.0}
    assert rules.exit_reason(base, levels, NOW_CTX, config) is None, "healthy hold"
    hit = {**base, "ticker": 97900.0}
    assert rules.exit_reason(hit, levels, NOW_CTX, config) == "stop"
    tp = {**base, "ticker": 106100.0}
    assert rules.exit_reason(tp, levels, NOW_CTX, config) == "tp"
    old = {"position": {"qty": 0.001, "opened_at": "2026-11-10T12:00:00+01:00"},
           "ticker": 100000.0}
    assert rules.exit_reason(old, levels, NOW_CTX, config) == "time-exit"
    noticker = {"position": {"qty": 0.001, "opened_at": "2026-12-01T12:00:00+01:00"},
                "ticker": None}
    assert rules.exit_reason(noticker, levels, NOW_CTX, config) is None, "no price: hold"
    assert rules.exit_reason({}, levels, NOW_CTX, config) is None, "no position"
    return "exit reasons"


def check_quote_cost_ok():
    ok, why = rules.quote_cost_ok("BUY", 101.6, 0.5, 100.0, config)
    assert not ok and "cost" in why, (ok, why)  # 1.6% > 1.5%
    ok, _ = rules.quote_cost_ok("BUY", 101.0, 0.5, 100.0, config)
    assert ok, "1% cost passes"
    ok, why = rules.quote_cost_ok("BUY", 101.0, 2.5, 100.0, config)
    assert not ok and "fee" in why, (ok, why)  # fee 2.5/101 > 1.2%
    ok, _ = rules.quote_cost_ok("SELL", 99.0, 0.5, 100.0, config)
    assert ok, "sell 1% under reference passes"
    ok, _ = rules.quote_cost_ok("SELL", 98.0, 0.5, 100.0, config)
    assert not ok, "sell 2% under reference fails"
    ok, _ = rules.quote_cost_ok("BUY", 0.0, 0.0, 100.0, config)
    assert not ok, "unparseable quote fails"
    return "quote_cost_ok"


def check_trade_budget():
    ok, why = rules.trade_budget_ok("BUY", 95.0, None, config)
    assert not ok and "no trading limit" in why, (ok, why)  # require_trading_limit
    ok, why = rules.trade_budget_ok("BUY", 95.0, {"buy_budget_remaining": 50.0}, config)
    assert not ok and "remaining daily budget" in why, (ok, why)
    ok, _ = rules.trade_budget_ok("BUY", 95.0, {"buy_budget_remaining": 100.0}, config)
    assert ok, "budget covers the notional"
    ok, _ = rules.trade_budget_ok("SELL", 90.0, {"sell_budget_remaining": None}, config)
    assert ok, "null remaining field: no cap known"
    return "trade_budget_ok"


def check_in_cooldown_boundary():
    # exactly at the boundary: the cooldown is over (now == last + 12 h)
    assert not rules.in_cooldown("2026-12-05T18:00:00+01:00",
                                 "2026-12-05T06:00:00+01:00", 12.0)
    assert rules.in_cooldown("2026-12-05T17:59:00+01:00",
                             "2026-12-05T06:00:00+01:00", 12.0)
    assert not rules.in_cooldown(NOW, None, 12.0)
    return "cooldown boundary"


def check_daily_decision():
    reg_long = {"want_long": True, "close": 110.0, "ema200": 100.0}
    reg_cash = {"want_long": False, "close": 90.0, "ema200": 100.0}
    a, r = rules.daily_decision({}, reg_long, config)
    assert a == "BUY" and "above" in r, (a, r)
    a, _ = rules.daily_decision({"position": {"qty": 0.001}}, reg_long, config)
    assert a == "HOLD", "long + held -> hold"
    a, _ = rules.daily_decision({"position": {"qty": 0.001}}, reg_cash, config)
    assert a == "SELL", "cash + held -> sell"
    a, _ = rules.daily_decision({}, reg_cash, config)
    assert a == "HOLD", "cash + flat -> hold"
    a, r = rules.daily_decision({}, None, config)
    assert a == "SKIP" and "unreadable" in r, (a, r)
    a, r = rules.daily_decision({"buys_today": 1}, reg_long, config)
    assert a == "SKIP" and "buys/day" in r, (a, r)
    a, r = rules.daily_decision({"read_error": "x"}, reg_long, config)
    assert a == "SKIP" and "unreadable" in r, (a, r)
    a, r = rules.daily_decision({"today_realized_pnl": -3.0}, reg_long, config)
    assert a == "SKIP" and "daily stop" in r, (a, r)
    # swing-specific pauses must NOT apply to the daily strategy (faithful
    # to the validated backtest: no loss-pause, no post-sell cooldown)
    state = {"consec_losses": 2, "last_close": NOW,
             "last_sell": "2026-12-05T06:00:00+01:00"}
    a, _ = rules.daily_decision(state, reg_long, config)
    assert a == "BUY", "swing pauses do not block the daily regime entry"
    return "daily_decision (EMA200 regime actions)"


def main() -> int:
    checks = [
        check_day_stop,
        check_blocked_position,
        check_blocked_buys_today,
        check_cooldown_after_sell,
        check_consec_losses_pause,
        check_ok_entry,
        check_exit_reasons,
        check_quote_cost_ok,
        check_trade_budget,
        check_in_cooldown_boundary,
        check_daily_decision,
    ]
    names = []
    for fn in checks:
        names.append(fn())
    print(f"{len(names)}/{len(checks)} PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
