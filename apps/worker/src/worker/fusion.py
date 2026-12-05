"""Bitpanda Fusion market data: venue-native OHLCV candles.

Fusion is Bitpanda's order-book venue (the former Bitpanda Pro): its candle
data is the price series of a Bitpanda order book, served fresh, without the
multi-hour lag of Yahoo's 1d interval. The bot only READS here: execution
stays on the retail spot quotes (api.public.bitpanda.com) and remains
guarded by the basis and cost checks. The API key lives in the workspace
secret bound as BITPANDA_FUSION_API_KEY (secrets manager), never in code,
chat or knowledge.
"""

import os
from datetime import datetime, timezone
from typing import Any

import httpx

FUSION_BASE = "https://api.fusion.bitpanda.com"
CANDLES_MAX = 1440          # API limit: bars per request
D1 = 86400

INTERVAL_SECONDS = {
    "1m": 60, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800,
}


def fusion_api_key() -> str | None:
    """The deployment binds the workspace secret under this env var name."""
    return os.environ.get("BITPANDA_FUSION_API_KEY", "").strip() or None


def parse_candles(payload: Any) -> list[dict]:
    """Fusion candle rows -> strategy bar dicts (ts, open, high, low, close,
    volume), oldest first, invalid rows dropped. Pure. The volume is kept
    when the venue serves it (0.0 otherwise): the short-breakdown study
    needs H4 volumes, the daily regime ignores the extra key."""
    out: list[dict] = []
    if not isinstance(payload, list):
        return out
    for row in payload:
        if not isinstance(row, dict):
            continue
        try:
            out.append({
                "ts": int(row["timestamp"]),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row.get("volume") or 0.0),
            })
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda b: b["ts"])
    return out


def closed_daily(bars: list[dict], now_epoch: float) -> list[dict]:
    """Keep only bars whose UTC day is complete: same convention as the
    Yahoo 1h aggregation, decisions happen on closed days only. Pure."""
    return [b for b in bars if b["ts"] + D1 <= now_epoch]


def closed_bars(bars: list[dict], interval: str,
                now_epoch: float) -> list[dict]:
    """Keep only bars of ``interval`` that are fully closed. Pure."""
    step = INTERVAL_SECONDS.get(interval)
    if step is None:
        raise ValueError(f"unknown fusion interval: {interval}")
    return [b for b in bars if b["ts"] + step <= now_epoch]


def anchored_utc_midnight(bars: list[dict]) -> bool:
    """True when every bar opens at 00:00 UTC, the exact day boundary the
    validated backtest used."""
    return bool(bars) and all(b["ts"] % D1 == 0 for b in bars)


async def fetch_daily(pair: str, min_bars: int, api_key: str,
                      timeout: float = 30.0) -> list[dict]:
    """Closed daily bars, oldest first, at least ``min_bars`` of them when
    the venue history allows: pages back with ``to`` (CANDLES_MAX bars max
    per request). Raises on HTTP errors; the caller falls back to Yahoo."""
    now_epoch = datetime.now(timezone.utc).timestamp()
    collected: dict[int, dict] = {}
    to: int | None = None
    async with httpx.AsyncClient(timeout=timeout) as http:
        for _page in range(4):  # 4 x 1440 bars: any EMA200 need, with margin
            params: dict[str, Any] = {"interval": "1d", "limit": CANDLES_MAX}
            if to is not None:
                params["to"] = to
            res = await http.get(
                f"{FUSION_BASE}/v1/candles/{pair}", params=params,
                headers={"x-api-key": api_key})
            if res.status_code != 200:
                raise RuntimeError(f"fusion candles HTTP {res.status_code}")
            page = closed_daily(parse_candles(res.json()), now_epoch)
            if not page:
                break
            for b in page:
                collected[b["ts"]] = b
            if len(collected) >= min_bars:
                break
            oldest = page[0]["ts"]
            if to is not None and oldest >= to:
                break  # no progress: end of history
            to = oldest
    return [collected[t] for t in sorted(collected)]


async def fetch_candles(pair: str, interval: str, min_bars: int, api_key: str,
                        timeout: float = 30.0,
                        max_pages: int = 10) -> list[dict]:
    """Closed candles of any served interval, oldest first, at least
    ``min_bars`` of them when the venue history allows (pages back with
    ``to``, CANDLES_MAX bars per request, up to ``max_pages`` pages).
    Raises on HTTP errors; the caller falls back to Yahoo. Used for the
    4h OHLCV history of the short-breakdown study."""
    now_epoch = datetime.now(timezone.utc).timestamp()
    step = INTERVAL_SECONDS[interval]
    collected: dict[int, dict] = {}
    to: int | None = None
    async with httpx.AsyncClient(timeout=timeout) as http:
        for _page in range(max_pages):
            params: dict[str, Any] = {"interval": interval, "limit": CANDLES_MAX}
            if to is not None:
                params["to"] = to
            res = await http.get(
                f"{FUSION_BASE}/v1/candles/{pair}", params=params,
                headers={"x-api-key": api_key})
            if res.status_code != 200:
                raise RuntimeError(f"fusion candles HTTP {res.status_code}")
            page = closed_bars(parse_candles(res.json()), interval, now_epoch)
            if not page:
                break
            for b in page:
                collected[b["ts"]] = b
            if len(collected) >= min_bars:
                break
            oldest = page[0]["ts"]
            if to is not None and oldest >= to:
                break  # no progress: end of history
            to = oldest
    return [collected[t] for t in sorted(collected)]
