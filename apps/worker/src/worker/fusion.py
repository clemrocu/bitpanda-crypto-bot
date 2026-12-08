"""Client Bitpanda Fusion (https://api.fusion.bitpanda.com) — partie DONNÉES uniquement.

Auth : header « x-api-key », secret workspace FUSION_API_KEY (l'endpoint candles
renvoie 401 sans clé, vérifié le 06/12/2026). Une clé scope Read suffit pour toutes
les lectures ; le moindre privilège reste la règle au moment de l'armement live.

AUCUN code d'ordre dans ce module, même armé : les ordres vivent dans
worker/fusion_orders.py (v1.1 du 08/12/2026). L'armement live a suivi la séquence
du protocole §4 (go explicite du propriétaire + arbitrage consigné du scope Trade,
clé actuelle conservée + ordre pilote 10 EUR), par l'évolution versionnée v1.1,
champs revalidés contre la spec OpenAPI officielle (docs.fusion.bitpanda.com).

LEÇON TEMPORAL : httpx ne s'importe jamais au niveau du module d'un workflow (le
sandbox déterministe le refuse au boot) ; les imports réseau sont DANS les fonctions.
"""
import os

BASE = "https://api.fusion.bitpanda.com"
UA = "bitpanda-crypto-bot/1.0"


def _find_candles(payload):
    """Extraction générique du tableau de bougies dans la réponse."""
    if isinstance(payload, list):
        if payload and all(isinstance(x, dict) and ("close" in x or "c" in x) for x in payload):
            return payload
        return None
    if isinstance(payload, dict):
        for v in payload.values():
            r = _find_candles(v)
            if r:
                return r
    return None


def _norm_candles(raw):
    out = []
    for b in raw:
        ts = b.get("timestamp", b.get("time", b.get("ts", b.get("t"))))
        if ts is None:
            continue
        ts = float(ts)
        if ts > 1e12:  # piège ms vs secondes
            ts /= 1000.0
        bar = {
            "ts": int(ts),
            "o": float(b.get("open", b.get("o", 0)) or 0),
            "h": float(b.get("high", b.get("h", 0)) or 0),
            "l": float(b.get("low", b.get("l", 0)) or 0),
            "c": float(b.get("close", b.get("c", 0)) or 0),
            "v": float(b.get("volume", b.get("v", 0)) or 0),
        }
        if bar["o"] > 0 and bar["h"] > 0 and bar["l"] > 0 and bar["c"] > 0:
            out.append(bar)
    out.sort(key=lambda b: b["ts"])
    return out


def _api_key() -> str:
    key = os.environ.get("FUSION_API_KEY", "").strip()
    if not key:
        raise RuntimeError("FUSION_API_KEY manquante (secret workspace ; une clé scope Read suffit).")
    return key


async def _get_json(path, params=None, attempts=3, sleep_s=5):
    """GET JSON avec retries ; lève RuntimeError après les tentatives."""
    import asyncio  # noqa: PLC0415 - leçon worker : imports dans la fonction

    import httpx  # noqa: PLC0415

    last = None
    async with httpx.AsyncClient(
        timeout=30.0,
        follow_redirects=True,
        headers={"x-api-key": _api_key(), "User-Agent": UA, "Accept": "application/json"},
    ) as client:
        for attempt in range(attempts):
            try:
                resp = await client.get(BASE + path, params=params)
                resp.raise_for_status()
                return resp.json()
            except Exception as e:  # noqa: BLE001
                last = e
                if attempt < attempts - 1:
                    await asyncio.sleep(sleep_s * (attempt + 1))
    raise RuntimeError(f"Fusion indisponible ({path}) : {last}")


async def candles(pair="BTC-EUR", interval="1d", limit=300, to=None):
    """Bougies d'un seul appel (limit compté depuis « to » ou la fin ; ≤ 1440)."""
    params = {"interval": interval, "limit": min(int(limit), 1440)}
    if to:
        params["to"] = int(to)
    payload = await _get_json(f"/v1/candles/{pair}", params)
    return _norm_candles(_find_candles(payload) or [])


async def candles_all(pair="BTC-EUR", interval="1d", max_calls=6):
    """Série complète par pagination vers le passé (to = plus ancien - 1, dédup sur ts)."""
    all_bars, seen = [], set()
    to = None
    for _ in range(max_calls):
        batch = await candles(pair, interval, 1440, to=to)
        fresh = [b for b in batch if b["ts"] not in seen]
        if not fresh:
            break
        for b in fresh:
            seen.add(b["ts"])
        all_bars.extend(fresh)
        to = min(b["ts"] for b in batch) - 1
    all_bars.sort(key=lambda b: b["ts"])
    return all_bars


async def account():
    return await _get_json("/v1/account")


async def balances():
    return await _get_json("/v1/account/balances")


async def trading_pairs(pair=None):
    """Contraintes des paires actives (précisions, limites) — données, aucun ordre."""
    payload = await _get_json("/v1/pairs", {"pair": pair} if pair else None)
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("pairs", "result", "data"):
            if isinstance(payload.get(key), list):
                return payload[key]
        for v in payload.values():
            if isinstance(v, list):
                return v
    return []
