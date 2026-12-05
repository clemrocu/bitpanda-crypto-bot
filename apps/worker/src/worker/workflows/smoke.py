"""Health check: proves the worker serves workflows, without any external call.

Also runs ``smoke_diagnostics`` (an activity, so outside the Temporal sandbox):
booleans and variable NAMES only, never any value, telling whether the
deployment secret bindings reached the container.
"""

from mistralai import workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    from worker.activities import smoke_diagnostics


class SmokeResult(BaseModel):
    status: str = "ok"
    whoami: str = "bitpanda-crypto-bot worker"
    env_api_key: bool = False          # BITPANDA_API_KEY non-blank in the process env
    settings_api_key: bool = False     # same key, resolved through the settings object
    env_ntfy_topic: bool = False
    settings_ntfy_topic: bool = False
    secrets_enabled: str | None = None  # MISTRAL_SECRETS_ENABLED as seen by the worker
    bound_var_names: list[str] = []     # names only: env vars matching the prefixes


@workflows.workflow.define(
    name="smoke",
    workflow_display_name="smoke check",
    workflow_description="Deployment health check with no external call.",
)
class Smoke:
    @workflows.workflow.entrypoint
    async def run(self) -> SmokeResult:
        diag = await smoke_diagnostics()
        return SmokeResult(status="ok", whoami="bitpanda-crypto-bot worker", **diag)
