"""Ex-post backtest of the live BTC strategy on long Yahoo history.

Read-only diagnostic for strategy review (the sandbox cannot reach Yahoo; the
worker can): fetches the configured range once, then simulates the exact
btc-poll decision loop bar by bar, plus exit variants (TP 2R/3R/4R, EMA20
trail, pessimistic costs). The live schedule never calls this workflow.
"""

from typing import Any

from mistralai import workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    from worker.backtest import run_backtest
    from worker.config import SessionConfig


class BacktestResult(BaseModel):
    status: str
    bars: int | None = None
    window_utc: list[str] | None = None
    variants: list[dict[str, Any]] | None = None
    error: str | None = None


@workflows.workflow.define(
    name="backtest",
    workflow_display_name="BTC strategy ex-post backtest",
    workflow_description=(
        "Simulates the live btc-poll strategy bar by bar on long Yahoo "
        "history, with exit and cost variants. Read-only, never scheduled."
    ),
)
class Backtest:
    @workflows.workflow.entrypoint
    async def run(self, config: SessionConfig | None = None,
                  fee_side: float = 0.01) -> BacktestResult:
        out = await run_backtest(config, fee_side)
        if out.get("error"):
            return BacktestResult(status="error", error=out["error"])
        return BacktestResult(
            status="ok", bars=out["bars"], window_utc=out["window_utc"],
            variants=out["variants"],
        )
