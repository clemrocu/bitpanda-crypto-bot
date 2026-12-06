"""Client REST Bitpanda Fusion (https://api.fusion.bitpanda.com).

Auth : header x-api-key (variable d'environnement FUSION_API_KEY).
Scopes : Read suffit pour toutes les données ; Trade requis UNIQUEMENT pour
l'armement live (protocole §4). Principe du moindre privilège recommandé :
une clé Read dédiée aux scripts de données, le scope Trade ajouté seulement
au moment de l'armement, avec expiration ≤ 1 an.

AVANT TOUT ARMEMENT LIVE : vérifier les champs exacts de create_order contre la
spec OpenAPI officielle (docs.fusion.bitpanda.com) — les noms de champs ci-dessous
suivent la documentation du 06/12/2026 et doivent être revalidés — puis passer
un ordre pilote de 10 EUR.
"""
import os
import time

import requests

BASE = "https://api.fusion.bitpanda.com"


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


class FusionClient:
    def __init__(self, api_key=None):
        key = api_key or os.environ.get("FUSION_API_KEY")
        if not key:
            raise RuntimeError("FUSION_API_KEY manquante (une clé scope Read suffit pour les données).")
        self.session = requests.Session()
        self.session.headers["x-api-key"] = key

    def _get(self, path, params=None):
        r = self.session.get(BASE + path, params=params, timeout=30)
        r.raise_for_status()
        return r.json()

    def candles(self, pair="BTC-EUR", interval="1d", limit=300, to=None):
        """Bougies d'un seul appel (limit compté depuis « to » ou la fin ; ≤ 1440)."""
        params = {"interval": interval, "limit": min(int(limit), 1440)}
        if to:
            params["to"] = int(to)
        payload = self._get(f"/v1/candles/{pair}", params)
        return _norm_candles(_find_candles(payload) or [])

    def candles_all(self, pair="BTC-EUR", interval="1d", max_calls=6):
        """Série complète par pagination vers le passé (to = plus ancien - 1, dédup sur ts)."""
        all_bars, seen = [], set()
        to = None
        for _ in range(max_calls):
            batch = self.candles(pair, interval, 1440, to=to)
            fresh = [b for b in batch if b["ts"] not in seen]
            if not fresh:
                break
            for b in fresh:
                seen.add(b["ts"])
            all_bars.extend(fresh)
            to = min(b["ts"] for b in batch) - 1
        all_bars.sort(key=lambda b: b["ts"])
        return all_bars

    def ticker(self, pair="BTC-EUR"):
        return self._get("/v1/tickers", {"pair": pair})

    def account(self):
        return self._get("/v1/account")

    def balances(self):
        return self._get("/v1/account/balances")

    # ---- Ordres (scope Trade) : à valider contre la spec OpenAPI avant armement ----

    def create_order(self, pair, side, order_type, amount_eur=None, quantity=None,
                     time_in_force="IOC", trigger_price=None, limit_price=None):
        """side BUY/SELL, type MARKET/LIMIT/STOPLIMIT/STOPMARKET.

        amount = montant en quote (EUR, frais en sus) ; quantity = quantité d'actif.
        Un seul des deux. Ordre pilote 10 EUR avant tout armement (protocole §4).
        """
        if (amount_eur is None) == (quantity is None):
            raise ValueError("donner soit amount_eur, soit quantity (exclusivement)")
        body = {"pair": pair, "side": side.upper(), "type": order_type.upper(),
                "timeInForce": time_in_force.upper()}
        if amount_eur is not None:
            body["amount"] = str(amount_eur)
        else:
            body["quantity"] = str(quantity)
        if trigger_price is not None:
            body["triggerPrice"] = str(trigger_price)
        if limit_price is not None:
            body["limitPrice"] = str(limit_price)
        r = self.session.post(BASE + "/v1/account/orders", json=body, timeout=30)
        r.raise_for_status()
        return r.json()

    def list_trades(self, pair=None, cursor=None):
        params = {}
        if pair:
            params["pair"] = pair
        if cursor:
            params["cursor"] = cursor
        return self._get("/v1/account/trades", params)
