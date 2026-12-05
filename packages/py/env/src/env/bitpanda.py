"""Settings for the Bitpanda crypto bot (API key, notification topic).

Values live in the environment, the repo-root `.env` or the Mistral workspace
secrets (fields marked `WorkspaceSecret`). Never commit a real API key.
"""

from typing import Annotated

from env._base import BaseEnv
from env._mistral_secrets import WorkspaceSecret


class Env(BaseEnv):
    bitpanda_base_url: str = "https://api.public.bitpanda.com"
    # Dedicated bot key: scopes trading, trading-write, balance, transaction,
    # with a DAILY TRADING LIMIT set on the key (hard platform-side guardrail).
    bitpanda_api_key: Annotated[str | None, WorkspaceSecret()] = None
    ntfy_base_url: str = "https://ntfy.sh"
    ntfy_topic: Annotated[str | None, WorkspaceSecret()] = None

    def require(self, name: str) -> str:
        """The value of setting ``name``, or an error naming the variable to set."""
        value = getattr(self, name)
        if not value:
            raise RuntimeError(f"{name.upper()} is not set")
        return value

    def has_auth(self) -> bool:
        return bool(self.bitpanda_api_key)


env = Env()
