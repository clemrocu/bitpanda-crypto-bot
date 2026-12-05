"""Ex-post backtest of the live BTC strategy on long Yahoo history.

Read-only diagnostic for strategy review (the sandbox cannot reach Yahoo; the
worker can): fetches the configured range once, then simulates the exact
btc-poll decision loop bar by bar, plus exit variants (TP 2R/3R/4R, EMA20
trail, pessimistic costs). The live schedule never calls this workflow.
The short_breakdown section is the pre-registered BTC1S study; it is
rendered as-is and never tuned here.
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
    up_trend_bars: int | None = None
    up_trend_pct: float | None = None
    up_trend_window_utc: list[str] | None = None
    raw_signals: int | None = None
    fee_side_base_pct: float | None = None
    variants: list[dict[str, Any]] | None = None
    daily: list[dict[str, Any]] | None = None
    fusion_parity: dict[str, Any] | None = None
    short_breakdown: dict[str, Any] | None = None
    short_breakdown_v2: dict[str, Any] | None = None
    v3_studies: dict[str, Any] | None = None
    v7_page: dict[str, Any] | None = None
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
                  fee_side: float = 0.01,
                  v7_offset: int = 0,
                  v7_limit: int | None = None) -> BacktestResult:
        out = await run_backtest(config, fee_side)
        if out.get("error"):
            return BacktestResult(status="error", error=out["error"])
        v7_page: dict[str, Any] | None = None
        studies = out.get("v3_studies")
        if studies is not None and "v7_feasibility" in studies:
            v7 = studies["v7_feasibility"]
            events = v7.get("events", [])
            if v7_limit is not None:
                # transport pagination: the raw path map is too large
                # for a single result payload; return one slice.
                v7["events"] = events[v7_offset:v7_offset + v7_limit]
                v7_page = {"offset": v7_offset, "limit": v7_limit,
                           "returned": len(v7["events"]),
                           "total": len(events)}
        return BacktestResult(
            status="ok", bars=out["bars"], window_utc=out["window_utc"],
            up_trend_bars=out["up_trend_bars"], up_trend_pct=out["up_trend_pct"],
            up_trend_window_utc=out["up_trend_window_utc"],
            raw_signals=out["raw_signals"],
            fee_side_base_pct=out["fee_side_base_pct"],
            variants=out["variants"],
            daily=out["daily"], fusion_parity=out.get("fusion_parity"),
            short_breakdown=out.get("short_breakdown"),
            short_breakdown_v2=out.get("short_breakdown_v2"),
            v3_studies=studies,
            v7_page=v7_page,
        )
