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


# Leveraged advice, DYNAMIC: grounded in (1) the day's recent market data
# (30-day momentum, close vs the EMA50 of daily closes) and (2) the
# 10-year leveraged overlays of the SAME regime, INCLUDING the
# pre-registered short-term-confirmation variants (revision 9e9fced):
# mirror short on BTC1S -92.6 % plain / -91.5 % with EMA50 confirmation
# (9 negative years out of 9), margin 2x +2 603 % plain / +1 111 %
# with confirmation, vs +6 772 % in spot. Even conditioned on a
# short-term downtrend, the short loses; even confirmed, the margin
# loses to spot. Verdicts are NON in every regime; the bot itself stays
# long/cash spot and never executes a leveraged vehicle.
LEVERAGED_SHORT_10Y = -92
LEVERAGED_SHORT_MOMO_10Y = -91
LEVERAGED_MARGIN_10Y = 2603
LEVERAGED_MARGIN_MOMO_10Y = 1111
SPOT_10Y = 6772
# Event-driven setups, tested over the same 10 years (revision 15ef5ca,
# pre-registered round-number triggers, 30-day time exit, real fees):
# BRUTAL CRASH = 7-day return <= -25 % -> short BTC1S: -84.7 %, 9
# trades, 22 % win rate, 1 forced close (shorting the bottom, the V
# bounces destroy it). POWERFUL REBOUND = 7-day return >= +20 % ->
# margin 2x: +87 % total, 65.5 % win rate BUT max DD 99.55 % and 2018
# at -97.7 % (January 2018 entry liquidated). Both events are refuted.
CRASH_TRIGGER_7D_PCT = -25.0
REBOUND_TRIGGER_7D_PCT = 20.0
CRASH_SHORT_10Y = -85
REBOUND_MARGIN_10Y = 87
# "chute en cours" state machine (short only while 7d <= -25 %, exit the
# day the state ends), revision aba44bf: -64.2 % over 10 years, 14
# trades, 3 winners (the two 2018 cascades), avg hold 2 days: the state
# ends exactly at the V-bounce, so the short exits at the worst moment.
CRASH_ONGOING_10Y = -64
# Anticipatory crash entry (revision 176963f, pre-registered round
# thresholds): same state machine as crash_ongoing but triggered
# EARLIER, at -15 % (crash_anticip_15_1s) and -20 % (crash_anticip_20_1s)
# on the 7-day return, to answer "the bot should anticipate crashes".
# 10 years: -83.0 % / 40 trades / 25 % win and -81.5 % / 27 trades /
# 11 % win; 2017 alone -52 % (the V-bounces of the bull years destroy
# the premature short). Anticipation is refuted: the earlier the
# trigger, the worse the loss (-92.6 % always short > -83 % / -81.5 %
# anticipatory > -64.2 % after -25 %).
ANTICIP_TRIGGER_7D_PCT = -15.0
CRASH_ANTICIP_15_10Y = -83
CRASH_ANTICIP_20_10Y = -81


def _leveraged_advice(reg: dict) -> str:
    """Daily leveraged verdict, fed by the recent market data.

    BTC1S wording: the ONLY viable operation is BUYING the token (a
    1x-short BTC exposure; entry 0 %, exit 1 % commission, 0.1 %/night
    financing). Bitpanda offers no way to short-sell the token itself,
    and every backtest below models that buy. The verdicts say
    "achat BTC1S (short BTC)" so the direction is never ambiguous.
    """
    mom7 = reg.get("mom_7d_pct")
    if mom7 is not None and mom7 <= CRASH_TRIGGER_7D_PCT:
        return (f"CHUTE BRUTALE (7j {mom7:+.0f} %) : achat BTC1S "
                f"(short BTC) NON, meme en cours "
                f"({CRASH_ONGOING_10Y} % sur 10 ans, "
                f"14 trades dont 3 gagnants : l'etat s'arrete au rebond "
                f"en V, mars 2020 -30 % ; tenue 30 j : "
                f"{CRASH_SHORT_10Y} % ; anticipation plus tot : "
                f"{CRASH_ANTICIP_15_10Y} % a -15 % / "
                f"{CRASH_ANTICIP_20_10Y} % a -20 %). "
                f"Bot reste long/cash spot.")
    if mom7 is not None and CRASH_TRIGGER_7D_PCT < mom7 <= ANTICIP_TRIGGER_7D_PCT:
        return (f"CHUTE EN FORMATION (7j {mom7:+.1f} %) : anticiper "
                f"l'achat BTC1S (short BTC) NON (teste sur 10 ans : "
                f"{CRASH_ANTICIP_15_10Y} % en entrant des -15 %, "
                f"{CRASH_ANTICIP_20_10Y} % des -20 %, 2017 -52 % : les "
                f"rebonds en V frappent le short premature ; meme "
                f"attendre -25 % : {CRASH_ONGOING_10Y} %). "
                f"Bot reste long/cash spot.")
    if mom7 is not None and mom7 >= REBOUND_TRIGGER_7D_PCT:
        return (f"REBOND PUISSANT (7j {mom7:+.0f} %) : marge 2x NON "
                f"(+{REBOUND_MARGIN_10Y} % sur 10 ans mais DD 99,5 %, "
                f"2018 -98 % : le spot régime reste le véhicule).")
    mom30 = reg.get("mom_30d_pct")
    above50 = reg.get("above_ema50")
    trend = ""
    if mom30 is not None and above50 is not None:
        trend = (f"mom 30j {mom30:+.0f} %, "
                 f"{'au-dessus' if above50 else 'sous'} EMA50. ")
    return (f"{trend}Leviers : achat BTC1S (short BTC) NON "
            f"({LEVERAGED_SHORT_10Y} % "
            f"sur 10 ans, {LEVERAGED_SHORT_MOMO_10Y} % avec filtre CT) ; "
            f"marge 2x NON (+{LEVERAGED_MARGIN_10Y} % vs +{SPOT_10Y} % "
            f"en spot, +{LEVERAGED_MARGIN_MOMO_10Y} % avec filtre CT).")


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
    # Recent market data + short-term trend feeding the daily advice.
    ema50_daily: float | None = None
    above_ema50: bool | None = None
    mom_7d_pct: float | None = None
    mom_30d_pct: float | None = None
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
        advice = _leveraged_advice(reg)

        if action == "BUY":
            title = "Bitpanda daily: GO LONG"
            body = (f"BTC daily close {close:.0f} EUR > EMA200 {e200:.0f} "
                    f"({dist:+.1f} %). Flat -> BUY signal "
                    f"(executor: btc-poll). {decision['reason']}. "
                    f"Fin d'un régime cash de {reg.get('prev_regime_days')} jours. "
                    f"{advice}")
            priority, tags = "default", "chart_with_upwards_trend"
        elif action == "SELL":
            title = "Bitpanda daily: GO CASH"
            body = (f"BTC daily close {close:.0f} EUR < EMA200 {e200:.0f} "
                    f"({dist:+.1f} %). Position {qty:.8f} BTC -> SELL signal "
                    f"(executor: btc-poll). Fin d'un régime long de "
                    f"{reg.get('prev_regime_days')} jours. "
                    f"{advice}")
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
                    f"{advice}")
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
            leveraged_advice=advice,
            ema50_daily=reg.get("ema50"),
            above_ema50=reg.get("above_ema50"),
            mom_7d_pct=reg.get("mom_7d_pct"),
            mom_30d_pct=reg.get("mom_30d_pct"),
            position_qty=qty or None,
            swing_signal=decision.get("swing_signal"),
            notified=delivered,
            events=[f"notify: {title}"],
        )
