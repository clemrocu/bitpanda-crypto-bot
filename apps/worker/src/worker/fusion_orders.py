"""Client Bitpanda Fusion (https://api.fusion.bitpanda.com) — ORDRES uniquement.

Évolution versionnée v1.1 de l'armement live (protocole §4, 08/12/2026). Le
module données reste worker/fusion.py ; les ordres vivent ici.

Sécurités :
- UNE SEULE tentative, AUCUN retry : un retry aveugle sur une création d'ordre
  peut doubler la position (l'ordre peut être passé et la réponse perdue). Une
  anomalie remonte au workflow, qui notifie puis échoue.
- Auth : header « x-api-key », secret workspace FUSION_API_KEY ; le scope Trade
  est requis (arbitrage consigné du 08/12/2026 : clé actuelle conservée).
- Champs revalidés contre la spec OpenAPI officielle (docs.fusion.bitpanda.com,
  POST /v1/account/orders : side Buy|Sell, type Market, amount en devise quote
  ou quantity en actif, timeInForce IOC|FOK pour Market).

LEÇON TEMPORAL : httpx ne s'importe jamais au niveau du module d'un workflow
(le sandbox déterministe le refuse au boot) ; l'import réseau est DANS la
fonction.
"""
import os

BASE = "https://api.fusion.bitpanda.com"
UA = "bitpanda-crypto-bot/1.1"


def _api_key() -> str:
    key = os.environ.get("FUSION_API_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "FUSION_API_KEY manquante (secret workspace ; scope Trade requis pour un ordre).")
    return key


async def create_market_order(pair: str, side: str, *, amount=None, quantity=None,
                              time_in_force: str = "IOC") -> dict:
    """Passe un ordre au marché sur Fusion. side : « Buy » ou « Sell ».

    Exactly one of amount (devise quote, ex. 100 = 100 EUR, frais en sus) ou
    quantity (actif de base, ex. 0.001 BTC). Retourne l'ordre tel que confirmé
    par la bourse (il peut être déjà partiellement ou totalement exécuté).
    """
    import httpx  # noqa: PLC0415 - leçon worker : import réseau dans la fonction

    if (amount is None) == (quantity is None):
        raise ValueError("exactement un de amount/quantity est requis")
    if side not in ("Buy", "Sell"):
        raise ValueError(f"side invalide : {side!r} (attendu Buy/Sell)")
    body = {"pair": pair, "side": side, "type": "Market", "timeInForce": time_in_force}
    if amount is not None:
        body["amount"] = amount
    else:
        body["quantity"] = quantity
    async with httpx.AsyncClient(
        timeout=30.0,
        follow_redirects=True,
        headers={"x-api-key": _api_key(), "User-Agent": UA, "Accept": "application/json"},
    ) as client:
        resp = await client.post(BASE + "/v1/account/orders", json=body)
        if resp.status_code >= 400:
            raise RuntimeError(f"Fusion a rejeté l'ordre ({resp.status_code}) : {resp.text[:300]}")
        payload = resp.json()
    return payload if isinstance(payload, dict) else {"raw": payload}
