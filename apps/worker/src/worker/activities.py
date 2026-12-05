"""Socle activities: clock, account state, market, exits, decision, execution.

All non-deterministic or side-effecting work lives here (Temporal sandbox): the
workflow bodies only orchestrate. Order-sending activities are single-attempt
(retry_policy_max_attempts=1): an accept is never retried blindly (the trade
may have gone through); the activity re-reads the portfolio instead. A 401/
403/429/5xx on an order halts the session immediately (no further entry).
Activities never log credentials.

Exit levels are NOT persisted: they are rebuilt deterministically each poll
from the entry bar (strategy.reconstruct_exit), so any run is retryable and
no state survives a restart. The realized-P/L ledger is rebuilt from
/v1/operations (EUR MAIN wallet deltas, fees included by construction).
"""

import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import structlog
from mistralai import workflows
from pydantic import BaseModel

from env.bitpanda import env as bitpanda_env
from worker import bitpanda as bitpanda_lib
from worker import fusion as fusion_lib
from worker import rules, strategy
from worker.config import SessionConfig

TIMEOUT = timedelta(seconds=120)
logger = structlog.get_logger("bitpanda-bot")
PARIS = bitpanda_lib.PARIS
OPS_LOOKBACK_DAYS = 120          # roundtrip ledger horizon (all-in bot)
YAHOO_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"


# ------------------------------------------------------------------
# clock
# ------------------------------------------------------------------
@workflows.activity(start_to_close_timeout=TIMEOUT)
async def now_context() -> dict[str, Any]:
    """Everything the deterministic workflow body needs to know about time."""
    now = datetime.now(PARIS)
    return {
        "iso": now.isoformat(),
        "minute_of_day": now.hour * 60 + now.minute,
        "weekday": now.weekday(),
        "date": now.date().isoformat(),
        "utc_iso": datetime.now(timezone.utc).isoformat(),
    }


@workflows.activity(start_to_close_timeout=TIMEOUT)
async def smoke_diagnostics() -> dict[str, Any]:
    """Deployment health diagnostics for the smoke workflow: booleans and
    environment variable NAMES only, never any value. Makes the silent
    failure mode visible: a workspace secret bound under a name that does not
    resolve injects nothing, and the bot falls back to its "account state
    unreadable" guardrail with no other trace."""
    def nonblank(name: str) -> bool:
        return bool(os.environ.get(name, "").strip())

    return {
        "env_api_key": nonblank("BITPANDA_API_KEY"),
        "settings_api_key": bitpanda_env.has_auth(),
        "env_ntfy_topic": nonblank("NTFY_TOPIC"),
        "settings_ntfy_topic": bool(bitpanda_env.ntfy_topic),
        "secrets_enabled":
            os.environ.get("MISTRAL_SECRETS_ENABLED", "").strip() or None,
        "bound_var_names": sorted(
            name for name in os.environ
            if name.startswith(("BITPANDA", "NTFY"))
        ),
    }


# ------------------------------------------------------------------
# reads
# ------------------------------------------------------------------
def _roundtrips(legs: list[dict]) -> list[dict]:
    """Group chronological trade legs (all-in bot: qty 0 -> qty 0) into
    roundtrips: {pnl, buy_ts, sell_ts}. A leg has qty_delta, fiat_delta, ts."""
    out: list[dict] = []
    cur: dict | None = None
    for leg in legs:
        if not leg["ts"]:
            continue
        if leg["qty_delta"] > 0:  # buy
            if cur is None:
                cur = {"pnl": 0.0, "buy_ts": leg["ts"], "sell_ts": None, "open": True}
            cur["pnl"] += leg["fiat_delta"]
        elif leg["qty_delta"] < 0:  # sell
            if cur is None:
                # a sell without a known buy in the window: PRU unknown,
                # proceeds only (P/L of this fragment stays partial)
                cur = {"pnl": 0.0, "buy_ts": None, "sell_ts": None, "open": True}
            cur["pnl"] += leg["fiat_delta"]
            cur["sell_ts"] = leg["ts"]
            cur["open"] = False
            out.append(cur)
            cur = None
    if cur is not None:
        out.append(cur)
    return out


def _ledger(legs: list[dict], today: str) -> dict[str, Any]:
    """Day stats from chronological legs: trades, realized pnl, loss streak."""
    trips = _roundtrips(legs)
    buys_today = 0
    last_sell: str | None = None
    for leg in legs:
        if not leg["ts"]:
            continue
        try:
            ts = datetime.fromisoformat(str(leg["ts"]).replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts.astimezone(PARIS).date().isoformat() == today:
            if leg["qty_delta"] > 0:
                buys_today += 1
        if leg["qty_delta"] < 0:
            last_sell = leg["ts"]
    closed = [t for t in trips if not t["open"]]
    realized_today = 0.0
    streak = 0
    for t in reversed(closed):
        if t["sell_ts"]:
            try:
                ts = datetime.fromisoformat(str(t["sell_ts"]).replace("Z", "+00:00"))
            except ValueError:
                continue
            if ts.astimezone(PARIS).date().isoformat() == today:
                realized_today += t["pnl"]
    for t in reversed(closed):
        if t["pnl"] < 0:
            streak += 1
        else:
            break
    return {
        "buys_today": buys_today,
        "today_realized_pnl": round(realized_today, 2),
        "consec_losses": streak,
        "last_close": closed[-1]["sell_ts"] if closed else None,
        "last_sell": last_sell,
    }


@workflows.activity(start_to_close_timeout=TIMEOUT)
async def read_account_state(config: SessionConfig) -> dict[str, Any]:
    """Single-source-of-truth account snapshot: EUR cash, BTC position, ledger,
    the API key's daily trading limit. The BTC line belongs to the bot."""
    if not bitpanda_env.has_auth():
        return {"read_error": "no Bitpanda credential configured (BITPANDA_API_KEY)"}
    client = bitpanda_lib.BitpandaClient()
    asset_id, currency_id = await client.resolve_ids(config.symbol, config.fiat)
    if not asset_id or not currency_id:
        return {"read_error": f"cannot resolve {config.symbol}/{config.fiat} ids"}
    positions = await client.get_portfolio()
    if positions is None:
        return {"read_error": "portfolio unreadable", "position": None,
                "eur_balance": None, "limits": None}
    eur = next((p for p in positions
                if p["is_fiat"] and p["currency_id"] == currency_id), None)
    btc = next((p for p in positions if p["asset_id"] == asset_id), None)
    eur_balance = float(eur["balance"] or 0.0) if eur else 0.0
    position = None
    if btc and float(btc["balance"] or 0.0) > 0:
        position = {
            "qty": float(btc["balance"]),
            "pru": btc["average_buy_price"],
        }
    # ledger from operations (server-side filtered to ops touching BTC, but
    # with ALL their transactions, fiat legs included)
    from_iso = (datetime.now(timezone.utc) - timedelta(days=OPS_LOOKBACK_DAYS)) \
        .isoformat().replace("+00:00", "Z")
    ops = await client.get_operations(from_iso, asset_id=asset_id)
    legs = []
    if ops is not None:
        for op in ops:
            legs.extend(bitpanda_lib.BitpandaClient.trade_legs(
                op, asset_id, currency_id))
        legs = [l for l in legs if abs(l["qty_delta"]) > 0]
        legs.sort(key=lambda l: str(l["ts"]))
    today = datetime.now(PARIS).date().isoformat()
    ledger = _ledger(legs, today) if ops is not None else {
        "buys_today": 0, "today_realized_pnl": 0.0, "consec_losses": 0,
        "last_close": None, "last_sell": None}
    # entry time of the open position: the buy leg of the OPEN roundtrip
    if position:
        open_trip = next((t for t in reversed(_roundtrips(legs)) if t["open"]),
                         None)
        position["opened_at"] = open_trip["buy_ts"] if open_trip else None
    limits = await client.get_trading_limit()
    state = {
        "eur_balance": eur_balance,
        "position": position,
        "limits": limits,
        **ledger,
    }
    if ops is None:
        state["read_error"] = "operations unreadable"
    return state


@workflows.activity(start_to_close_timeout=TIMEOUT)
async def read_market(config: SessionConfig) -> dict[str, Any]:
    """{h4: closed H4 candles (oldest first), ref: last H4 close, ticker}."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{config.yahoo_symbol}"
    params = {"interval": config.yahoo_interval, "range": config.yahoo_range}
    h4: list[dict] = []
    async with httpx.AsyncClient(timeout=30) as http:
        try:
            res = await http.get(url, params=params,
                                 headers={"User-Agent": YAHOO_UA})
        except httpx.HTTPError:
            return {"h4": [], "ref": None, "ticker": None, "read_error": "yahoo network"}
    if res.status_code != 200:
        return {"h4": [], "ref": None, "ticker": None,
                "read_error": f"yahoo HTTP {res.status_code}"}
    try:
        result = res.json()["chart"]["result"][0]
        ts = result["timestamp"]
        q = result["indicators"]["quote"][0]
        now_epoch = datetime.now(timezone.utc).timestamp()
        h1 = [
            {"ts": t, "open": float(o), "high": float(h), "low": float(l), "close": float(c)}
            for t, o, h, l, c in zip(ts, q["open"], q["high"], q["low"], q["close"])
            if None not in (o, h, l, c) and t + 3600 <= now_epoch
        ]
        h1.sort(key=lambda c: c["ts"])
        h4 = strategy.to_h4(h1)
    except (KeyError, IndexError, TypeError, ValueError):
        return {"h4": [], "ref": None, "ticker": None, "read_error": "yahoo parse"}
    if not bitpanda_env.has_auth():
        return {"h4": h4, "ref": h4[-1]["close"] if h4 else None, "ticker": None,
                "read_error": "no credential for the ticker"}
    client = bitpanda_lib.BitpandaClient()
    asset_id, _ = await client.resolve_ids(config.symbol, config.fiat)
    ticker = await client.get_ticker(asset_id) if asset_id else None
    ref = h4[-1]["close"] if h4 else None
    return {"h4": h4, "ref": ref, "ticker": ticker,
            "read_error": None if ticker else "ticker unreadable"}


# ------------------------------------------------------------------
# daily regime market (EMA200 filter, the 10y-validated strategy)
# ------------------------------------------------------------------
@workflows.activity(start_to_close_timeout=TIMEOUT)
async def read_daily_market(config: SessionConfig) -> dict[str, Any]:
    """Closed UTC daily bars + the EMA200 regime computed on them.

    Primary: venue-native Fusion candles (a Bitpanda order book, served
    fresh, no Yahoo 1d lag). Fallback on any read failure: daily bars
    aggregated from the fresh 1h Yahoo feed. Decisions happen on closed
    days only, either way; ``source`` records which feed was used."""
    fusion_error: str | None = None
    key = fusion_lib.fusion_api_key()
    if config.daily_source == "fusion" and key:
        try:
            bars = await fusion_lib.fetch_daily(
                config.fusion_pair, min_bars=config.daily_bars_min,
                api_key=key)
        except (httpx.HTTPError, RuntimeError) as exc:
            bars, fusion_error = [], f"fusion unreadable ({exc})"
        if bars:
            regime = strategy.daily_regime(bars, min_bars=config.daily_bars_min)
            return {"daily_bars": len(bars), "regime": regime,
                    "source": "fusion",
                    "read_error": None if regime else "insufficient daily history"}
        fusion_error = fusion_error or "fusion: no closed daily bars"
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{config.yahoo_symbol}"
    params = {"interval": config.yahoo_interval, "range": config.yahoo_daily_range}
    async with httpx.AsyncClient(timeout=30) as http:
        try:
            res = await http.get(url, params=params,
                                 headers={"User-Agent": YAHOO_UA})
        except httpx.HTTPError:
            out = {"daily_bars": 0, "regime": None, "source": "yahoo",
                   "read_error": "yahoo network"}
            if fusion_error:
                out["fusion_error"] = fusion_error
            return out
    if res.status_code != 200:
        out = {"daily_bars": 0, "regime": None, "source": "yahoo",
               "read_error": f"yahoo HTTP {res.status_code}"}
        if fusion_error:
            out["fusion_error"] = fusion_error
        return out
    try:
        result = res.json()["chart"]["result"][0]
        ts = result["timestamp"]
        q = result["indicators"]["quote"][0]
        now_epoch = datetime.now(timezone.utc).timestamp()
        h1 = [
            {"ts": t, "open": float(o), "high": float(h),
             "low": float(l), "close": float(c)}
            for t, o, h, l, c in zip(ts, q["open"], q["high"], q["low"],
                                     q["close"])
            if None not in (o, h, l, c) and t + 3600 <= now_epoch
        ]
        h1.sort(key=lambda b: b["ts"])
        bars = strategy.to_d1(h1)
    except (KeyError, IndexError, TypeError, ValueError):
        out = {"daily_bars": 0, "regime": None, "source": "yahoo",
               "read_error": "yahoo parse"}
        if fusion_error:
            out["fusion_error"] = fusion_error
        return out
    regime = strategy.daily_regime(bars, min_bars=config.daily_bars_min)
    out = {"daily_bars": len(bars), "regime": regime, "source": "yahoo",
           "read_error": None if regime else "insufficient daily history"}
    if fusion_error:
        out["fusion_error"] = fusion_error
    return out


@workflows.activity(start_to_close_timeout=TIMEOUT)
async def evaluate_daily(config: SessionConfig, state: dict[str, Any],
                         market: dict[str, Any],
                         daily: dict[str, Any]) -> dict[str, Any]:
    """Decision of the EMA200 daily regime strategy (rules.daily_decision is
    the single source of truth, shared with the daily-regime notifier), plus
    the basis guardrail on a BUY. The swing H4 signal is computed for the
    LOG only (secondary): daily mode never acts on it."""
    regime = daily.get("regime")
    sig = None
    if not daily.get("read_error"):
        sig = strategy.analyze(market.get("h4") or [], config)
    action, reason = rules.daily_decision(state, regime, config)
    out = {
        "action": action,
        "reason": reason,
        "regime": regime,
        "daily_error": daily.get("read_error"),
        "ticker": market.get("ticker"),
        "ref": market.get("ref"),
        "score": sig["score"] if sig else None,
        "swing_signal": bool(sig),
    }
    if action != "BUY":
        return out
    ref, ticker = market.get("ref"), market.get("ticker")
    if not ref or not ticker:
        return {**out, "action": "SKIP",
                "reason": "guardrail: price reference unreadable"}
    if abs(ticker - ref) / ref > config.max_cost_frac:
        return {**out, "action": "SKIP",
                "reason": (f"guardrail: basis {abs(ticker - ref) / ref:.2%} "
                           f"Bitpanda vs Yahoo above "
                           f"{config.max_cost_frac:.1%}")}
    return {**out,
            "notional": round(min(state.get("eur_balance") or 0.0,
                                  config.max_notional_eur), 2),
            "ref_price": ref,
            "limits": state.get("limits")}


# ------------------------------------------------------------------
# exits (stop / tp / time), rebuilt levels, no persisted state
# ------------------------------------------------------------------
class OrderResult(BaseModel):
    ok: bool = False
    detail: str = ""
    halt_session: bool = False


@workflows.activity(start_to_close_timeout=TIMEOUT, retry_policy_max_attempts=1)
async def execute_exit(config: SessionConfig, state: dict[str, Any],
                       market: dict[str, Any], reason: str) -> OrderResult:
    """Sell the whole BTC position via quote -> accept. A structural exit is
    never blocked by a cost check (not selling at the stop is worse); only the
    platform budget can reject it, and that halts the session."""
    client = bitpanda_lib.BitpandaClient()
    asset_id, currency_id = await client.resolve_ids(config.symbol, config.fiat)
    pos = state.get("position") or {}
    qty = pos.get("qty") or 0.0
    if not asset_id or not currency_id or qty <= 0:
        return OrderResult(ok=False, detail="exit: missing ids or empty position")
    quantity = f"{qty:.8f}".rstrip("0").rstrip(".") or "0"
    status, quote = await client.create_quote(
        asset_id, currency_id, "SELL", quantity=quantity)
    if status != 200 or not quote:
        return OrderResult(ok=False, halt_session=True,
                          detail=f"exit quote rejected: HTTP {status}")
    q = quote.get("quote") or {}
    try:
        pwf = float(q["price_with_fee"])
        fee = float(q.get("fee") or 0.0)
    except (KeyError, TypeError, ValueError):
        return OrderResult(ok=False, halt_session=True, detail="exit quote unparseable")
    ok, why = rules.trade_budget_ok("SELL", qty * pwf, state.get("limits"), config)
    if not ok:
        return OrderResult(ok=False, halt_session=True, detail=f"exit budget: {why}")
    status, data = await client.accept_quote(quote["quote_id"])
    if status in bitpanda_lib.RETRYABLE or status == 0:
        # The accept may have gone through: re-read the position.
        await _sleep(4)
        check = await client.get_portfolio(asset_id=asset_id)
        remaining = next((float(p["balance"] or 0.0) for p in check if p["asset_id"] == asset_id), 0.0)
        if remaining < qty * 0.5:
            await _notify_http(
                title="Bitpanda bot: sell in timeout, position closed",
                message=f"Sell after HTTP {status} on {reason}: BTC left {remaining:.8f}.",
                priority="high", tags="warning")
            return OrderResult(ok=True, detail=f"closed after HTTP {status} ({reason})")
        return OrderResult(ok=False, halt_session=True,
                          detail=f"exit accept failed: HTTP {status}")
    if status != 200:
        return OrderResult(ok=False, halt_session=True,
                          detail=f"exit accept rejected: HTTP {status} {str(data)[:160]}")
    proceeds = qty * pwf
    await _notify_http(
        title=f"Bitpanda bot: position sold ({reason})",
        message=(f"Sold {qty:.8f} BTC @ {pwf:.2f} EUR (net ~{proceeds:.2f} EUR, "
                 f"fee {fee:.2f} EUR). Reason: {reason}."),
        priority="default" if reason == "tp" else "high",
        tags="chart_with_downwards_trend" if reason == "stop" else "no_entry_sign")
    return OrderResult(ok=True, detail=f"closed ({reason})")


@workflows.activity(start_to_close_timeout=TIMEOUT)
async def manage_exit(config: SessionConfig, state: dict[str, Any],
                      market: dict[str, Any], now_ctx: dict[str, Any]) -> dict[str, Any]:
    """{closed, events, halted, levels}: stop/tp/time exit of the held position."""
    events: list[str] = []
    pos = state.get("position")
    if not pos:
        return {"closed": False, "events": [], "halted": False, "levels": None}
    levels = None
    if pos.get("opened_at") and market.get("h4"):
        levels = strategy.reconstruct_exit(market["h4"], pos["opened_at"], config)
        if levels is None:
            events.append("exit levels: could not reconstruct, fallback unused")
    state = {**state, "ticker": market.get("ticker")}
    reason = rules.exit_reason(state, levels, now_ctx, config)
    if not reason:
        if market.get("ticker") is None:
            events.append("hold: ticker unreadable, exit check skipped")
        elif levels:
            tp_txt = f"{levels['tp']:.0f}" if levels.get("tp") is not None else "none"
            events.append(f"hold: {market['ticker']:.0f} vs stop "
                          f"{levels['stop']:.0f} tp {tp_txt}")
        return {"closed": False, "events": events, "halted": False, "levels": levels}
    res = await execute_exit(config, state, market, reason)
    events.append(f"{reason} sell: {'ok' if res.ok else res.detail}")
    return {"closed": res.ok, "events": events, "halted": res.halt_session,
            "levels": levels}


# ------------------------------------------------------------------
# decision (strategy + guardrails)
# ------------------------------------------------------------------
@workflows.activity(start_to_close_timeout=TIMEOUT)
async def evaluate(config: SessionConfig, state: dict[str, Any],
                   market: dict[str, Any], now_ctx: dict[str, Any]) -> dict[str, Any]:
    """Strategy decision under the guardrails: {action: open|skip, reason, ...}."""
    scan = {"h4_bars": len(market.get("h4") or []),
            "h4_ok": len(market.get("h4") or []) >= config.h4_bars_min,
            "ticker": market.get("ticker"), "ref": market.get("ref")}
    blocked = rules.entry_blocked_reason(state, now_ctx, config)
    if blocked:
        return {"action": "skip", "reason": f"guardrail: {blocked}", **scan}
    if market.get("read_error"):
        return {"action": "skip", "reason": f"guardrail: {market['read_error']}", **scan}
    sig = strategy.analyze(market.get("h4") or [], config)
    if sig is None:
        return {"action": "skip", "reason": "no pullback candidate", **scan}
    ref = market.get("ref")
    ticker = market.get("ticker")
    if not ref or not ticker:
        return {"action": "skip", "reason": "guardrail: price reference unreadable",
                "score": sig["score"], **scan}
    if abs(ticker - ref) / ref > config.max_cost_frac:
        return {"action": "skip",
                "reason": (f"guardrail: basis {abs(ticker - ref) / ref:.2%} "
                           f"Bitpanda vs Yahoo above {config.max_cost_frac:.1%}"),
                "score": sig["score"], **scan}
    if not rules.spread_ok(ref, ticker, sig["entry"], sig["stop"], config):
        dist = abs(sig["entry"] - sig["stop"])
        return {"action": "skip",
                "reason": (f"guardrail: basis {(ticker - ref) / ref:.2%} above "
                           f"{config.max_spread_of_stop:.0%} of the stop distance {dist:.0f}"),
                "score": sig["score"], **scan}
    return {"action": "open", **sig,
            "notional": round(min(state.get("eur_balance") or 0.0,
                                  config.max_notional_eur), 2),
            "ref_price": ref, "limits": state.get("limits"), **scan}


# ------------------------------------------------------------------
# execution (entry)
# ------------------------------------------------------------------
@workflows.activity(start_to_close_timeout=TIMEOUT, retry_policy_max_attempts=1)
async def execute_entry(config: SessionConfig, decision: dict[str, Any]) -> OrderResult:
    """Buy via quote -> accept: platform-truth cost and budget checks, then a
    single accept. Any 401/403/429/5xx halts the session."""
    client = bitpanda_lib.BitpandaClient()
    asset_id, currency_id = await client.resolve_ids(config.symbol, config.fiat)
    notional = decision.get("notional") or 0.0
    if not asset_id or not currency_id or notional < 1.0:
        return OrderResult(ok=False, detail="entry: missing ids or notional < 1 EUR")
    ok, why = rules.trade_budget_ok("BUY", notional, decision.get("limits"), config)
    if not ok:
        return OrderResult(ok=False, detail=f"entry budget: {why}")
    status, quote = await client.create_quote(
        asset_id, currency_id, "BUY", notional=f"{notional:.2f}")
    if status != 200 or not quote:
        return OrderResult(ok=False, halt_session=True,
                          detail=f"quote rejected: HTTP {status}")
    q = quote.get("quote") or {}
    try:
        pwf = float(q["price_with_fee"])
        fee = float(q.get("fee") or 0.0)
        qty = float(q["quantity"])
    except (KeyError, TypeError, ValueError):
        return OrderResult(ok=False, halt_session=True, detail="quote unparseable")
    ok, why = rules.quote_cost_ok("BUY", pwf, fee, decision.get("ref_price"), config)
    if not ok:
        return OrderResult(ok=False, halt_session=True,
                          detail=f"cost guardrail: {why}")
    status, data = await client.accept_quote(quote["quote_id"])
    if status in bitpanda_lib.RETRYABLE or status == 0:
        # The accept may have gone through: re-read the position.
        await _sleep(4)
        check = await client.get_portfolio(asset_id=asset_id)
        bought = next((float(p["balance"] or 0.0) for p in check if p["asset_id"] == asset_id), 0.0)
        if bought >= qty * 0.5:
            await _notify_http(
                title="Bitpanda bot: order in timeout, position opened",
                message=(f"BUY {qty:.8f} BTC visible after HTTP {status} "
                         f"(notional {notional:.2f} EUR). Check the account."),
                priority="high", tags="warning")
            return OrderResult(ok=True, halt_session=True,
                               detail=f"opened after HTTP {status}")
        return OrderResult(ok=False, halt_session=True,
                          detail=f"accept failed: HTTP {status}")
    if status != 200:
        return OrderResult(ok=False, halt_session=True,
                          detail=f"accept rejected: HTTP {status} {str(data)[:160]}")
    await _notify_http(
        title="Bitpanda bot: position opened",
        message=(f"BUY {qty:.8f} BTC for {notional:.2f} EUR @ {pwf:.2f} EUR "
                 f"(fee {fee:.2f} EUR). "
                 + (f"Stop {decision['stop']:.0f}, TP {decision['tp']:.0f}, "
                    f"time exit {config.max_holding_days} d."
                    if decision.get("stop") is not None else
                    "Exit: daily close below EMA200.")),
        priority="default", tags="chart_with_upwards_trend")
    return OrderResult(ok=True, detail=f"bought {qty:.8f} BTC")


async def _sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


# ------------------------------------------------------------------
# notify (ntfy)
# ------------------------------------------------------------------
def _header_value(value: str) -> str:
    """httpx refuses non-ASCII header values: encode them as %XX UTF-8 (ntfy native)."""
    if value.isascii():
        return value
    return "".join(
        chr(b) if b < 0x80 else f"%{b:02X}" for b in value.encode("utf-8")
    )


async def _notify_http(title: str, message: str, priority: str = "default",
                       tags: str = "") -> dict[str, Any]:
    """Plain helper (activities never call other activities): publish to ntfy."""
    topic = bitpanda_env.ntfy_topic
    if not topic:
        logger.warning("ntfy topic absent: notification skipped", title=title)
        return {"delivered": False, "reason": "no topic"}
    base = bitpanda_env.ntfy_base_url.rstrip("/")
    url = f"{base}/{topic}"
    async with httpx.AsyncClient(timeout=15) as client:
        res = await client.post(
            url,
            content=message.encode("utf-8"),
            headers={
                "Title": _header_value(title),
                "Priority": priority,
                "Tags": tags,
                "User-Agent": "bitpanda-crypto-bot/1.0",
            },
        )
    return {"delivered": res.status_code == 200, "http_status": res.status_code}


@workflows.activity(start_to_close_timeout=TIMEOUT, retry_policy_max_attempts=1)
async def notify(title: str, message: str, priority: str = "default",
                 tags: str = "") -> dict[str, Any]:
    """Publish to ntfy. Missing topic logs a warning and returns not-delivered."""
    return await _notify_http(title, message, priority, tags)
