"""Health check: proves the worker serves workflows, without any external call.

Also reports, as booleans and variable NAMES only (never any value), whether
the deployment secret bindings reached this container: a workspace secret bound
under a name that does not resolve injects nothing, and the bot silently falls
back to its "account state unreadable" guardrail. This makes that failure
visible on the health check itself.
"""

import os

from pydantic import BaseModel

from env.bitpanda import env as bitpanda_env
from mistralai import workflows

_PREFIXES = ("BITPANDA", "NTFY")


class SmokeResult(BaseModel):
    status: str = "ok"
    whoami: str = "bitpanda-crypto-bot worker"
    env_api_key: bool = False          # BITPANDA_API_KEY non-blank in the process env
    settings_api_key: bool = False     # same key, resolved through the settings object
    env_ntfy_topic: bool = False
    settings_ntfy_topic: bool = False
    secrets_enabled: str | None = None  # MISTRAL_SECRETS_ENABLED as seen by the worker
    bound_var_names: list[str] = []     # names only: env vars matching the prefixes


def _nonblank(name: str) -> bool:
    return bool(os.environ.get(name, "").strip())


@workflows.workflow.define(
    name="smoke",
    workflow_display_name="smoke check",
    workflow_description="Deployment health check with no external call.",
)
class Smoke:
    @workflows.workflow.entrypoint
    async def run(self) -> SmokeResult:
        return SmokeResult(
            env_api_key=_nonblank("BITPANDA_API_KEY"),
            settings_api_key=bitpanda_env.has_auth(),
            env_ntfy_topic=_nonblank("NTFY_TOPIC"),
            settings_ntfy_topic=bool(bitpanda_env.ntfy_topic),
            secrets_enabled=os.environ.get("MISTRAL_SECRETS_ENABLED", "").strip()
            or None,
            bound_var_names=sorted(
                name for name in os.environ if name.startswith(_PREFIXES)
            ),
        )
