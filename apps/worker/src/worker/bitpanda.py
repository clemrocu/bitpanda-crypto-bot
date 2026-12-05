"""Bitpanda API v2 client for the crypto bot worker (async httpx).

AUTH: the dedicated bot API key travels in the ``x-api-key`` header
(https://api.public.bitpanda.com, docs.public.bitpanda.com). The key itself
carries the DAILY TRADING LIMIT (set_trading_limit): the platform rejects any
quote acceptance beyond it (403 trading_limit.budget_exceeded), which is the
hard, side-of-platform budget guardrail of this project.

The client never raises for HTTP errors: it returns (status, data) so callers
(the activities) can apply the project halt rules on 401/403/429/5xx.
Credentials never appear in errors or logs.
"""

import asyncio
import zoneinfo
from typing import Any
from urllib.parse import urlencode

import httpx

from env.bitpanda import env as bitpanda_env

PARIS = zoneinfo.ZoneInfo("Europe/Paris")
TIMEOUT_SECONDS = 30
RETRYABLE = {500, 502, 503, 504, 0}  # 0 = network/timeout -> single retry
USER_AGENT = "bitpanda-crypto-bot/1.0"
TRADE_OPS = ("trade", "trade_sell")  # crypto buy / sell operations


def _booked(tx: dict) -> bool:
    return tx.get("status") == "BOOKED_BALANCE_CHANGED"


class BitpandaClient:
    """Thin async wrapper returning (status, data). Never raises for HTTP errors."""

    def __init__(self) -> None:
        self._base = bitpanda_env.bitpanda_base_url.rstrip("/")
        self._asset_id: str | None = None
        self._currency_id: str | None = None

    def _headers(self) -> dict[str, str]:
        if not bitpanda_env.bitpanda_api_key:
            raise RuntimeError(
                "No Bitpanda credential: set BITPANDA_API_KEY as a workspace secret"
            )
        return {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "x-api-key": bitpanda_env.bitpanda_api_key,
        }

    async def call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        retries: int = 1,
    ) -> tuple[int, Any]:
        url = f"{self._base}{path}"
        if params:
            url += "?" + urlencode(params)
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            for attempt in range(retries + 1):
                try:
                    res = await client.request(
                        method, url, headers=self._headers(), json=body
                    )
                except httpx.HTTPError:
                    return 0, {"error": "network"}
                if res.status_code in RETRYABLE and attempt < retries:
                    await asyncio.sleep(2)
                    continue
                text = res.text
                parsed: Any = None
                if text:
                    try:
                        parsed = res.json()
                    except ValueError:
                        parsed = {"raw": text[:220]}
                return res.status_code, parsed
        return 0, {"error": "network"}

    # -- catalog resolution -------------------------------------------
    async def resolve_ids(self, symbol: str, fiat: str) -> tuple[str | None, str | None]:
        """(asset_id, currency_id) for the configured pair, or (None, None)."""
        if self._asset_id and self._currency_id:
            return self._asset_id, self._currency_id
        status, data = await self.call("GET", "/v1/assets")
        if status == 200:
            for a in (data or {}).get("data") or []:
                if a.get("attributes", {}).get("symbol") == symbol and a.get("attributes", {}).get("available"):
                    self._asset_id = a.get("id")
                    break
        status, data = await self.call("GET", "/v1/currencies")
        if status == 200:
            for c in (data or {}).get("data") or []:
                if c.get("attributes", {}).get("symbol") == fiat:
                    self._currency_id = c.get("id")
                    break
        return self._asset_id, self._currency_id

    # -- reads ----------------------------------------------------------
    async def get_ticker(self, asset_id: str) -> float | None:
        """Current unit price in EUR."""
        status, data = await self.call("GET", f"/v1/tickers/{asset_id}")
        if status != 200 or not data:
            return None
        try:
            return float(data["data"]["price"])
        except (KeyError, TypeError, ValueError):
            return None

    async def get_portfolio(self, asset_id: str | None = None,
                            currency_id: str | None = None) -> list[dict[str, Any]]:
        """Positions (crypto and fiat), parsed defensively; [] on failure."""
        params: dict[str, Any] = {}
        if asset_id:
            params["asset_id"] = asset_id
        if currency_id:
            params["currency_id"] = currency_id
        status, data = await self.call("GET", "/v1/portfolio", params=params or None)
        out: list[dict[str, Any]] = []
        if status != 200 or not data:
            return out
        for p in (data or {}).get("data") or []:
            a = p.get("attributes") or {}
            out.append({
                "id": p.get("id"),
                "symbol": a.get("symbol"),
                "is_fiat": bool(a.get("is_fiat")),
                "balance": a.get("balance"),
                "currency_balance": a.get("currency_balance"),
                "average_buy_price": a.get("average_buy_price"),
                "invested_amount": a.get("invested_amount"),
                "total_return": a.get("total_return"),
            })
        return out

    async def get_operations(self, from_iso: str, to_iso: str | None = None,
                             page_size: int = 100) -> list[dict[str, Any]] | None:
        """Operations newest-first, paginated, or None on failure."""
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):  # hard page cap: 2000 ops is far beyond the bot's scope
            params: dict[str, Any] = {"page_size": page_size, "from": from_iso}
            if to_iso:
                params["to"] = to_iso
            if cursor:
                params["cursor"] = cursor
            status, data = await self.call("GET", "/v1/operations", params=params)
            if status != 200 or not data:
                return None
            out.extend((data or {}).get("data") or [])
            if not (data or {}).get("has_next_page"):
                return out
            cursor = data.get("next_cursor")
            if not cursor:
                return out
        return out

    @staticmethod
    def trade_legs(op: dict, asset_id: str, currency_id: str) -> dict | None:
        """Booked MAIN-wallet legs of a trade op: {qty_delta, fiat_delta, ts, kind}.

        qty_delta > 0 = buy, < 0 = sell; fiat_delta < 0 = spent, > 0 = received
        (fees included: the EUR wallet delta is the whole truth of a trade).
        """
        if op.get("type") not in TRADE_OPS:
            return None
        a = op.get("attributes") or {}
        qty = fiat = 0.0
        booked_any = False
        for tx in a.get("transactions") or []:
            if tx.get("wallet_type") != "MAIN" or not _booked(tx):
                continue
            try:
                if tx.get("asset_id") == asset_id:
                    qty += float((tx.get("asset_amount") or {}).get("value") or 0.0)
                    booked_any = True
                elif tx.get("currency_id") == currency_id:
                    fiat += float((tx.get("fiat_amount") or {}).get("value") or 0.0)
                    booked_any = True
            except (TypeError, ValueError):
                continue
        if not booked_any:
            return None
        return {
            "qty_delta": qty,
            "fiat_delta": fiat,
            "ts": a.get("credited_at"),
            "kind": op.get("type"),
        }

    # -- trading ---------------------------------------------------------
    async def create_quote(self, asset_id: str, currency_id: str, side: str,
                           *, notional: str | None = None,
                           quantity: str | None = None) -> tuple[int, dict | None]:
        """Create a quote; exactly one of notional (EUR, 2 dec.) / quantity."""
        body: dict[str, Any] = {
            "asset_id": asset_id,
            "currency_id": currency_id,
            "side": side,
        }
        if notional is not None:
            body["notional"] = notional
        else:
            body["quantity"] = quantity
        status, data = await self.call("POST", "/v1/quotes", body=body)
        return status, (data or {}).get("data") if isinstance(data, dict) else None

    async def accept_quote(self, quote_id: str) -> tuple[int, Any]:
        """Accept a quote before expires_at. NOT retried on 5xx: the accept may
        have gone through; the caller re-reads the portfolio instead."""
        return await self.call("POST", f"/v1/quotes/{quote_id}/accept", body={}, retries=0)

    async def get_trading_limit(self) -> dict[str, Any] | None:
        status, data = await self.call("GET", "/v1/trading-limits")
        if status != 200 or not isinstance(data, dict):
            return None
        d = data.get("data") or {}
        if not d:
            return None
        return {
            "buy_limit": d.get("buy_limit"),
            "sell_limit": d.get("sell_limit"),
            "buy_budget_remaining": d.get("buy_budget_remaining"),
            "sell_budget_remaining": d.get("sell_budget_remaining"),
        }
