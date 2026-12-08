"""Helpers de l'armement live (protocole §4, v1.1 du 08/12/2026) — aucune E/S réseau.

Décisions consignées le 08/12/2026 par le propriétaire :
- clé Fusion actuelle conservée (Read + Trade + Transfer), connecteur Vibe inchangé ;
- capital alloué au bot : 100 EUR (défaut, surcharge BOT_CAPITAL_EUR) ;
- ordre pilote 10 EUR validé avant le passage live.

Conventions d'ordre : achat = market Buy en montant quote (frais en sus, IOC) ;
vente = market Sell en quantité = solde BTC disponible, arrondi AU-DESSOUS à la
précision de la paire (jamais au-dessus : on ne vend jamais plus que détenu).

Les fonctions ici sont volontairement pures/défensives : formes de réponses
Fusion parsées sans échec dur, valeurs par défaut explicites.
"""
import math
import os

DEFAULT_CAPITAL_EUR = 100.0
MAX_CAPITAL_EUR = 1_000_000.0
DEFAULT_QUANTITY_PRECISION = 8


def armed() -> bool:
    """Kill-switch live : BOT_ARMED = « true » (secret workspace), relu à chaque appel."""
    return os.environ.get("BOT_ARMED", "").strip().lower() == "true"


def parse_capital(raw) -> float:
    """Capital alloué depuis BOT_CAPITAL_EUR ; défaut 100 EUR si absent/vide."""
    if raw is None or str(raw).strip() == "":
        return DEFAULT_CAPITAL_EUR
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"BOT_CAPITAL_EUR illisible : {raw!r}") from exc
    if not (0.0 < value <= MAX_CAPITAL_EUR):
        raise ValueError(f"BOT_CAPITAL_EUR hors bornes (0, {MAX_CAPITAL_EUR:.0f}] : {value}")
    return value


def capital() -> float:
    """Capital alloué courant (env), défaut 100 EUR. Lève ValueError si invalide."""
    return parse_capital(os.environ.get("BOT_CAPITAL_EUR"))


def _balance_items(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("balances", "result", "data", "items"):
            if isinstance(payload.get(key), list):
                return payload[key]
        for v in payload.values():
            if isinstance(v, list):
                return v
    return []


def available_balance(payload, symbol) -> float:
    """Solde disponible d'un actif depuis la réponse GET /v1/account/balances.

    Forme documentée : [{« symbol »: « BTC », « available »: « 1.57 », « locked »: « 0 »}, …].
    Parsage défensif (synonymes de clés, nombres en chaînes) ; 0.0 si absent.
    """
    target = str(symbol).upper()
    for item in _balance_items(payload):
        if not isinstance(item, dict):
            continue
        sym = item.get("symbol", item.get("currency", item.get("asset", item.get("code"))))
        if str(sym or "").upper() != target:
            continue
        raw = item.get("available", item.get("availableBalance", item.get("free", item.get("balance"))))
        if raw is None:
            return 0.0
        try:
            return float(raw)
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def quantity_precision(pair_info) -> int:
    """Précision quantité depuis un item GET /v1/pairs ; défaut 8 décimales.

    Accepte « quantityPrecision: 8 » (nombre de décimales) ou un incrément
    (« quantityIncrement »/« lotSize »/« stepSize » : 0.00000001 → 8).
    """
    if not isinstance(pair_info, dict):
        return DEFAULT_QUANTITY_PRECISION
    for key in ("quantityPrecision", "quantity_precision", "quantityIncrement",
                "quantity_increment", "lotSize", "lot_size", "stepSize", "step_size",
                "minQuantity", "min_quantity"):
        raw = pair_info.get(key)
        if raw is None or str(raw).strip() in ("", "null", "None"):
            continue
        try:
            value = float(str(raw))
        except (TypeError, ValueError):
            continue
        if value <= 0:
            continue
        if "precision" in key.lower():
            if value == int(value) and 0 < value <= 18:
                return int(value)
            continue
        if value < 1.0:
            return _decimals_of(value)
    return DEFAULT_QUANTITY_PRECISION


def _decimals_of(value: float) -> int:
    """Nombre de décimales utiles d'un incrément (< 1), ex. 0.00000001 → 8.

    N.B. format(v, "f") tronque à 6 décimales : passer par Decimal(str(v)),
    seul moyen d'attraper la vraie précision d'un incrément type Satoshi.
    """
    from decimal import Decimal, InvalidOperation  # noqa: PLC0415

    try:
        exp = Decimal(str(value)).as_tuple().exponent
        return max(0, -int(exp))
    except (TypeError, ValueError, InvalidOperation):
        return DEFAULT_QUANTITY_PRECISION


def floor_quantity(qty: float, precision=None) -> float:
    """Arrondit la quantité AU-DESSOUS à la précision donnée (défaut 8 décimales).

    Jamais au-dessus : une vente ne peut pas dépasser le solde détenu. Le
    round intermédiaire neutralise le bruit de représentation flottante.
    """
    p = DEFAULT_QUANTITY_PRECISION
    try:
        candidate = int(precision)
        if 0 <= candidate <= 18:
            p = candidate
    except (TypeError, ValueError):
        pass
    factor = 10 ** p
    return math.floor(round(qty * factor, 6)) / factor


def order_journal(order) -> dict:
    """Journal normalisé d'une réponse POST /v1/account/orders (défensif, sans exception)."""
    if not isinstance(order, dict):
        return {"raw": order}

    def first(*keys):
        for k in keys:
            if k in order and order[k] is not None:
                return order[k]
        return None

    return {
        "order_id": first("id", "orderId", "order_id"),
        "status": first("status", "state"),
        "side": first("side"),
        "type": first("type"),
        "quantity": first("quantity"),
        "amount": first("amount"),
        "avg_price": first("averagePrice", "avgPrice", "averageExecutedPrice", "price"),
        "filled_quantity": first("filledQuantity", "executedQuantity", "filled_quantity"),
        "fee": first("fee", "fees", "tradingFee", "trading_fee"),
        "raw": order,
    }
