"""BTC poll: one bounded run, stateless, APIs as the source of truth.

The Vibe layer creates the bounded schedule (interval PT30M) that fires this
workflow. Each run: read the clock, the account (Bitpanda portfolio +
operations + the key's trading limit) and the market (Yahoo H4 candles +
Bitpanda ticker), manage the exit of the held position (stop / tp / time,
levels rebuilt deterministically from the entry bar), then evaluate at most
one pullback entry under the project guardrails. Nothing is kept between
runs: any run is safely retryable and no Temporal state survives a restart.
"""

from typing import Any

from mistralai import workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    from worker.activities import (
        evaluate,
        execute_entry,
        manage_exit,
        now_context,
        read_account_state,
        read_market,
    )
    from worker.config import SessionConfig


class PollResult(BaseModel):
    status: str
    minute_of_day: int
    decision: str
    events: list[str] = []
    # Decision context: the candidate's score, the Yahoo reference close, the
    # Bitpanda live ticker and the H4 bar count, logged for every outcome so
    # a later review can reprice signals ex-post. None when no candidate.
    score: float | None = None
    ref_price: float | None = None
    ticker: float | None = None
    h4_bars: int | None = None
    h4_ok: bool | None = None


@workflows.workflow.define(
    name="btc-poll",
    workflow_display_name="Bitpanda bot: BTC poll",
    workflow_description=(
        "One polling step of the BTC swing strategy on Bitpanda: manage the "
        "exit of the held position (stop / tp / time exit), then evaluate at "
        "most one H4 pullback entry under the project guardrails. Stateless "
        "by design."
    ),
)
class BtcPoll:
    @workflows.workflow.entrypoint
    async def run(self, config: SessionConfig | None = None) -> PollResult:
        config = config or SessionConfig()
        now = await now_context()
        state = await read_account_state(config)
        market = await read_market(config)

        managed = await manage_exit(config, state, market, now)
        events = list(managed["events"])

        # A failed exit halts the session: skip the entry.
        if managed["halted"]:
            return PollResult(
                status="halted", minute_of_day=now["minute_of_day"],
                decision="skip", events=events,
                ref_price=market.get("ref"), ticker=market.get("ticker"),
                h4_bars=len(market.get("h4") or []),
                h4_ok=len(market.get("h4") or []) >= config.h4_bars_min,
            )

        # A closed position is no longer held: the entry pass sees the fresh state.
        if managed["closed"]:
            state = await read_account_state(config)

        decision = await evaluate(config, state, market, now)
        if decision["action"] == "open":
            if config.dry_run:
                events.append(
                    f"dry-run entry skipped: {config.symbol} BUY "
                    f"{decision['notional']:.2f} EUR @ ref {decision['ref_price']:.0f} "
                    f"stop {decision['stop']:.0f} tp {decision['tp']:.0f}"
                )
                status = "dry-run"
            else:
                order = await execute_entry(config, decision)
                events.append(f"entry: {'ok - ' + order.detail if order.ok else order.detail}")
                status = "entered" if order.ok else "halted"
        else:
            status = "ok"
            events.append(decision["reason"])

        return PollResult(
            status=status,
            minute_of_day=now["minute_of_day"],
            decision=(
                f"{config.symbol} BUY"
                if decision["action"] == "open" else decision.get("reason", "skip")
            ),
            events=events,
            score=decision.get("score"),
            ref_price=decision.get("ref_price"),
            ticker=decision.get("ticker"),
            h4_bars=decision.get("h4_bars"),
            h4_ok=decision.get("h4_ok"),
        )
