"""Parsing checks for the Bitpanda v2 client, locked to LIVE API shapes.

Every fixture below mirrors a response observed on the real API on
2026-12-05 (docs.public.bitpanda.com OpenAPI + the account's own operation
history): flat list items (no ``attributes`` envelope), string amounts in
``asset_amount``, NO fiat_amount field, signs carried by ``flow``
(INCOMING/OUTGOING), per-transaction ``credited_at``, fiat legs identified by
``currency_id`` with no ``asset_id``.

Runnable with or without pydantic installed: the heavy env/httpx imports are
stubbed when absent, because only pure functions are exercised.
Run: `python3 apps/worker/tests/test_bitpanda_parsing.py`.
Exit 0 + "N/N PASS" when every check holds.
"""

import os
import sys
import types

BTC = "b86c034b-efe3-11eb-b56f-0691764446a7"
EUR = "b88b8466-efe3-11eb-b56f-0691764446a7"


def _install_stubs() -> None:
    """env.* and httpx stubs, so worker.bitpanda imports without its deps."""
    if "worker" in sys.modules:
        return
    try:
        import httpx  # noqa: F401
    except ImportError:
        httpx_stub = types.ModuleType("httpx")

        class _HTTPError(Exception):
            pass

        class _AsyncClient:
            def __init__(self, *args, **kwargs) -> None:
                raise AssertionError("network use in a parsing test")

        httpx_stub.HTTPError = _HTTPError
        httpx_stub.AsyncClient = _AsyncClient
        sys.modules["httpx"] = httpx_stub
    try:
        import env.bitpanda  # noqa: F401
    except ImportError:
        env_pkg = types.ModuleType("env")
        env_pkg.__path__ = []  # mark as package for "env.bitpanda"
        env_bit = types.ModuleType("env.bitpanda")

        class _Env:
            bitpanda_api_key = None
            bitpanda_base_url = "https://api.public.bitpanda.com"
            ntfy_base_url = "https://ntfy.sh"
            ntfy_topic = None

        env_bit.env = _Env()
        env_pkg.bitpanda = env_bit
        sys.modules["env"] = env_pkg
        sys.modules["env.bitpanda"] = env_bit


_install_stubs()
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from worker.bitpanda import BitpandaClient  # noqa: E402

PASS = 0
TOTAL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, TOTAL
    TOTAL += 1
    if ok:
        PASS += 1
        print(f"PASS {name}")
    else:
        print(f"FAIL {name} {detail}")


def _tx(asset_id=None, currency_id=None, value="0", flow="INCOMING",
        status="BOOKED_BALANCE_CHANGED", wallet="MAIN", trade_id=None,
        credited="2026-12-04T23:06:19.723Z"):
    tx = {
        "transaction_id": "t",
        "status": status,
        "wallet_id": "w",
        "wallet_type": wallet,
        "wallet_owner": "shared-default",
        "asset_amount": {"value": value},
        "fee_amount": {"value": "0"},
        "transaction_type": "sell",
        "flow": flow,
        "order_id": "1",
        "credited_at": credited,
        "asset_balance_after": {"value": "0"},
    }
    if asset_id:
        tx["asset_id"] = asset_id
        tx["asset_amount"]["asset_id"] = asset_id
    if currency_id:
        tx["currency_id"] = currency_id
        tx["asset_amount"]["currency_id"] = currency_id
    if trade_id:
        tx["trade"] = {"trade_id": trade_id}
    return tx


# 1. A crypto BUY: BTC INCOMING + EUR OUTGOING, one shared trade_id.
buy_op = {
    "operation_id": "op-buy",
    "operation_type": "buy",
    "transactions": [
        _tx(asset_id=BTC, value="0.001", flow="INCOMING", trade_id="tr-1"),
        _tx(currency_id=EUR, value="40.78", flow="OUTGOING", trade_id="tr-1",
            credited="2026-12-04T10:00:00.000Z"),
    ],
}
legs = BitpandaClient.trade_legs(buy_op, BTC, EUR)
check("buy: one leg", len(legs) == 1, repr(legs))
check("buy: qty delta positive", legs and legs[0]["qty_delta"] == 0.001)
check("buy: fiat delta negative (fees included)",
      legs and legs[0]["fiat_delta"] == -40.78)
check("buy: timestamp from the first transaction seen",
      legs and legs[0]["ts"] == "2026-12-04T23:06:19.723Z",
      repr(legs and legs[0]["ts"]))
check("buy: kind is the operation_type",
      legs and legs[0]["kind"] == "buy")

# 2. A SELL: BTC OUTGOING + EUR INCOMING.
sell_op = {
    "operation_id": "op-sell",
    "operation_type": "sell",
    "transactions": [
        _tx(asset_id=BTC, value="0.001", flow="OUTGOING", trade_id="tr-2"),
        _tx(currency_id=EUR, value="39.20", flow="INCOMING", trade_id="tr-2"),
    ],
}
legs = BitpandaClient.trade_legs(sell_op, BTC, EUR)
check("sell: fiat delta positive",
      len(legs) == 1 and legs[0]["fiat_delta"] == 39.20, repr(legs))
check("sell: qty delta negative",
      len(legs) == 1 and legs[0]["qty_delta"] == -0.001)

# 3. The live SWAP shape: sell hop (BTC OUT + EUR IN) and buy hop (EUR OUT)
# in ONE operation, separated by their trade_ids.
swap_op = {
    "operation_id": "op-swap",
    "operation_type": "swap",
    "transactions": [
        _tx(currency_id=EUR, value="2.93", flow="INCOMING",
            trade_id="tr-sell", credited="2026-12-04T23:06:19.723Z"),
        _tx(asset_id=BTC, value="0.00007063", flow="OUTGOING",
            trade_id="tr-sell", credited="2026-12-04T23:06:19.723Z"),
        _tx(currency_id=EUR, value="2.93", flow="OUTGOING",
            trade_id="tr-buy", credited="2026-12-04T23:06:19.723Z"),
    ],
}
legs = BitpandaClient.trade_legs(swap_op, BTC, EUR)
check("swap: one BTC leg per trade hop", len(legs) == 1, repr(legs))
check("swap: BTC sold, EUR received",
      legs and legs[0]["qty_delta"] == -0.00007063
      and abs(legs[0]["fiat_delta"] - 2.93) < 1e-9, repr(legs))

# 4. A fiat deposit touches no BTC: no legs at all.
deposit_op = {
    "operation_id": "op-dep",
    "operation_type": "deposit",
    "transactions": [
        _tx(currency_id=EUR, value="100.00", flow="INCOMING"),
    ],
}
check("deposit: no BTC leg", BitpandaClient.trade_legs(deposit_op, BTC, EUR) == [])

# 5. Staking legs (STAKING wallet) and unbooked legs never count.
stake_op = {
    "operation_id": "op-stake",
    "operation_type": "staking",
    "transactions": [
        _tx(asset_id=BTC, value="0.0001", flow="OUTGOING", wallet="STAKING",
            trade_id="tr-3"),
        _tx(asset_id=BTC, value="0.0001", flow="OUTGOING",
            status="BOOKED_BALANCE_UNCHANGED"),
    ],
}
check("staking + unbooked: ignored",
      BitpandaClient.trade_legs(stake_op, BTC, EUR) == [])

# 6. A savings plan buy (no trade ids) still forms one leg from the op id.
sp_op = {
    "operation_id": "op-sp",
    "operation_type": "savings_plan",
    "transactions": [
        _tx(asset_id=BTC, value="0.00002", flow="INCOMING"),
        _tx(currency_id=EUR, value="1.00", flow="OUTGOING"),
    ],
}
legs = BitpandaClient.trade_legs(sp_op, BTC, EUR)
check("savings plan: single grouped leg",
      len(legs) == 1 and legs[0]["qty_delta"] == 0.00002
      and legs[0]["fiat_delta"] == -1.0, repr(legs))

# 7. _item tolerates the legacy attributes envelope and flat v2 alike.
flat = {"id": BTC, "symbol": "BTC", "available": True}
legacy = {"id": BTC, "attributes": {"symbol": "BTC", "available": True}}
from worker.bitpanda import _item, _num  # noqa: E402
check("_item: flat v2", _item(flat).get("symbol") == "BTC")
check("_item: legacy envelope", _item(legacy).get("symbol") == "BTC")

# 8. _num: string amounts, missing objects, garbage -> 0.
check("_num: string value", _num({"value": "35.77"}) == 35.77)
check("_num: missing object", _num(None) == 0.0)
check("_num: empty value", _num({"value": ""}) == 0.0)

print(f"{PASS}/{TOTAL} PASS")
sys.exit(0 if PASS == TOTAL else 1)
