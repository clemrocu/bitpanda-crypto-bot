"""Daily EMA200 regime check: the go/no-go push of the validated strategy.

Runs once a day shortly after the UTC close (schedule ~00:10 UTC). It
evaluates the SAME decision as the btc-poll daily mode (one source of
truth: rules.daily_decision) and publishes an ntfy go/no-go with the
numbers. It NEVER places orders: execution belongs to the btc-poll
schedule, whose executor picks the fresh signal within minutes of the
UTC close.
"""

from mistralai import workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    from worker.activities import (
        evaluate_daily,
        notify,
        read_account_state,
        read_daily_market,
        read_market,
    )
    from worker.config import SessionConfig


# Pre-registered leveraged advice, from the 10-year leveraged overlays of
# the SAME regime (backtest modes ema200_short_1s / ema200_margin_2x[_hi],
# revision ae1cdba): the exact mirror short on BTC1S loses 92.6 % over
# the window (2.4 % win rate, 2 positive years out of 9: bear-market
# rallies plus 0.1 %/night financing), and margin 2x returns +2 603 %
# vs +6 772 % in spot (funding 0.18 %/day eats more than the saved
# friction; the 0.3 %/day reading: +477 %). Both verdicts are NON in
# every regime; the bot itself stays long/cash spot.
LEVERAGED_ADVICE = ("Leviers : marge 2x NON (+2603 % sur 10 ans vs "
                    "+6772 % en spot, DD 76 %) ; short BTC1S NON "
                    "(-93 %, 2 annees positives sur 9).")


class DailyResult(BaseModel):
    status: str
    decision: str
    reason: str = ""
    # The numbers behind the go/no-go, so the push is self-verifying.
    regime_long: bool | None = None
    ema200_daily: float | None = None
    daily_close: float | None = None
    daily_distance_pct: float | None = None
    last_day: str | None = None
    daily_bars: int | None = None
    # Regime age: context for a possible MANUAL decision. The leveraged
    # advice line is an explicit verdict on BTC1S/margin, grounded in the
    # 10y overlay backtests; the bot itself stays long/cash spot.
    days_in_regime: int | None = None
    prev_regime_days: int | None = None
    regime_since: str | None = None
    leveraged_advice: str | None = None
    daily_source: str | None = None   # "fusion" (primary) or "yahoo" (fallback)
    position_qty: float | None = None
    swing_signal: bool | None = None   # secondary H4 candidate, log only
    notified: bool = False
    events: list[str] = []


@workflows.workflow.define(
    name="daily-regime",
    workflow_display_name="Bitpanda bot: daily EMA200 regime (go/no-go)",
    workflow_description=(
        "Once a day after the UTC close: evaluate the EMA200 daily regime "
        "(the strategy validated on 10 years of BTC-EUR) and push the "
        "go/no-go to ntfy. Never places orders: the btc-poll schedule is "
        "the executor."
    ),
)
class DailyRegime:
    @workflows.workflow.entrypoint
    async def run(self, config: SessionConfig | None = None) -> DailyResult:
        config = config or SessionConfig()
        market = await read_market(config)
        state = await read_account_state(config)
        daily = await read_daily_market(config)
        decision = await evaluate_daily(config, state, market, daily)
        reg = decision.get("regime") or {}
        pos = state.get("position") or {}
        qty = pos.get("qty") or 0.0
        action = decision["action"]
        close, e200 = reg.get("close"), reg.get("ema200")
        dist = reg.get("distance_pct")

        if action == "BUY":
            title = "Bitpanda daily: GO LONG"
            body = (f"BTC daily close {close:.0f} EUR > EMA200 {e200:.0f} "
                    f"({dist:+.1f} %). Flat -> BUY signal "
                    f"(executor: btc-poll). {decision['reason']}. "
                    f"Fin d'un régime cash de {reg.get('prev_regime_days')} jours. "
                    f"{LEVERAGED_ADVICE}")
            priority, tags = "default", "chart_with_upwards_trend"
        elif action == "SELL":
            title = "Bitpanda daily: GO CASH"
            body = (f"BTC daily close {close:.0f} EUR < EMA200 {e200:.0f} "
                    f"({dist:+.1f} %). Position {qty:.8f} BTC -> SELL signal "
                    f"(executor: btc-poll). Fin d'un régime long de "
                    f"{reg.get('prev_regime_days')} jours. "
                    f"{LEVERAGED_ADVICE}")
            priority, tags = "high", "chart_with_downwards_trend"
        elif action == "SKIP":
            title = "Bitpanda daily: evaluation blocked"
            body = f"Decision: {decision['reason']}."
            priority, tags = "high", "warning"
        else:
            title = "Bitpanda daily: no change"
            held = f"long {qty:.8f} BTC" if qty else "flat"
            body = (f"BTC daily close {close:.0f} EUR vs EMA200 {e200:.0f} "
                    f"({dist:+.1f} %), {held}. {decision['reason']}. "
                    f"Régime {'long' if reg.get('want_long') else 'cash'} "
                    f"depuis {reg.get('days_in_regime')} jours "
                    f"(flip le {reg.get('regime_since')}). "
                    f"{LEVERAGED_ADVICE}")
            priority, tags = "low", "white_check_mark"

        notified = await notify(title, body, priority, tags)
        delivered = bool(notified.get("delivered"))
        return DailyResult(
            status="notified" if delivered else "notify-failed",
            decision=action,
            reason=decision["reason"],
            regime_long=reg.get("want_long"),
            ema200_daily=e200,
            daily_close=close,
            daily_distance_pct=dist,
            last_day=reg.get("last_day"),
            daily_bars=daily.get("daily_bars"),
            daily_source=daily.get("source"),
            days_in_regime=reg.get("days_in_regime"),
            prev_regime_days=reg.get("prev_regime_days"),
            regime_since=reg.get("regime_since"),
            leveraged_advice=LEVERAGED_ADVICE,
            position_qty=qty or None,
            swing_signal=decision.get("swing_signal"),
            notified=delivered,
            events=[f"notify: {title}"],
        )
