"""Workflow quotidien du bot BTCEUR v1 — croisement ET 200 j × Ichimoku.

Architecture du 06/12/2026 (décision de Clément) : exécution 100 % Mistral
Workflows, sur le modèle du socle du bot eToro (repo etoro-agent-workflow).
Le workflow GitHub Actions daily.yml a été retiré : ce workflow, programmé
côté Vibe (connecteur mistral_mcp, create_workflow_schedule), le remplace.

- Évaluation sur la dernière barre daily COMPLÈTE (barre du jour UTC exclue),
  mêmes conventions que le protocole (PROTOCOL.md §1-§4) et que le détecteur.
- Deux modes, pilotés par le kill-switch d'armement (secret workspace BOT_ARMED) :
  * absent ou ≠ « true » → DRY-RUN STRICT (v1) : aucun ordre ;
  * « true » → LIVE (v1.1, armement du 08/12/2026) : ordre au marché immédiat
    via Fusion UNIQUEMENT au changement d'état, kill-switch revérifié juste
    avant l'ordre, journal systématique, notification ntfy à chaque action ou
    anomalie. Capital alloué plafonné : BOT_CAPITAL_EUR (défaut 100 EUR,
    décision du propriétaire du 08/12/2026). ACHAT = market Buy en montant
    quote ; VENTE = market Sell du solde BTC disponible, arrondi au-dessous à
    la précision de la paire. Sur toute anomalie (solde insuffisant, ordre
    refusé, configuration invalide) : notification puis échec du run → la
    programmation (pause_on_failure) s'arrête jusqu'à intervention humaine ;
    aucun état divergent ne s'accumule en silence.
- Notification ntfy UNIQUEMENT sur bascule ACHAT/VENTE ou échec de données ;
  sinon silence. Topic : secret workspace NTFY_TOPIC. Rédaction en toutes
  lettres, jamais de codes internes (préférence de Clément du 06/12/2026).
- Données : candles Fusion avec le secret FUSION_API_KEY (401 sans clé,
  vérifié le 06/12/2026 ; une clé scope Read suffit).

LEÇON TEMPORAL : datetime.now() est interdit dans le contexte déterministe du
workflow ; tout tourne dans l'activité. LEÇON TZDATA : le worker n'a pas
tzdata ; la borne « barre du jour UTC » se calcule à la main (UTC sans DST).
"""
from datetime import timedelta

import mistralai.workflows as workflows
from pydantic import BaseModel, Field

from worker import fusion_orders, live
from worker.fusion import balances as fusion_balances
from worker.fusion import candles as fusion_candles
from worker.fusion import trading_pairs as fusion_trading_pairs
from worker.strategy import MIN_BARS, decide

FEE_SIDE = 0.0025  # Fusion palier 1, 0,25 %/côté
NTFY_BASE_URL = "https://ntfy.sh"


class BtceurDailyInput(BaseModel):
    """Entrée de l'évaluation quotidienne (aucune donnée sensible)."""

    pair: str = Field(default="BTC-EUR", description="Paire Fusion (défaut BTC-EUR)")


async def _ntfy_publish(title: str, message: str, priority: int, tags: list[str]) -> dict:
    """Publication ntfy par corps JSON ; topic = secret NTFY_TOPIC (topic personnel)."""
    import os  # noqa: PLC0415 - accès env dans l'activité (sandbox Temporal)

    import httpx  # noqa: PLC0415 - leçon worker : import réseau dans la fonction

    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return {"delivered": False, "error": "NTFY_TOPIC absent (secret workspace)"}
    payload = {"topic": topic, "title": title, "message": message, "priority": priority}
    if tags:
        payload["tags"] = tags
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
            resp = await client.post(NTFY_BASE_URL, json=payload,
                                     headers={"User-Agent": "btceur-daily/1.1"})
        return {"delivered": resp.status_code == 200, "http_status": resp.status_code, "topic": topic}
    except Exception as exc:  # noqa: BLE001
        return {"delivered": False, "topic": topic, "error": f"{type(exc).__name__}: {exc}"[:300]}


def _summary_lines(info: dict) -> str:
    """Chiffres du jour en toutes lettres (jamais de codes internes)."""
    cloud_lo = min(info["cloud_a"], info["cloud_b"])
    cloud_hi = max(info["cloud_a"], info["cloud_b"])
    side_200 = "au-dessus" if info["f200"] else "en dessous"
    state_200 = "LONG" if info["f200"] else "CASH"
    side_tk = ("Tenkan au-dessus du Kijun" if info["tenkan"] > info["kijun"]
               else "Tenkan en dessous du Kijun")
    if info["close"] > cloud_hi:
        side_cloud = "au-dessus"
    elif info["close"] < cloud_lo:
        side_cloud = "en dessous"
    else:
        side_cloud = "à l'intérieur"
    state_ich = "LONG" if info["ich_long"] else "CASH"
    et_wording = (" (long uniquement quand les deux filtres sont longs)" if info["et_cur"]
                  else " (cash dès qu'un filtre bascule)")
    lines = [
        f"Barre du {info['date']} : clôture {info['close']:.2f} EUR.",
        f"Filtre 200 jours : EMA200 (moyenne 200 jours) à {info['ema200']:.2f} EUR, "
        f"clôture {side_200} → {state_200}.",
        f"Ichimoku : Tenkan {info['tenkan']:.2f} / Kijun {info['kijun']:.2f} "
        f"({side_tk}), clôture {side_cloud} "
        f"du nuage {cloud_lo:.2f}-{cloud_hi:.2f} → {state_ich}.",
        f"Règle ET : position {'LONG' if info['et_cur'] else 'CASH'}{et_wording}.",
    ]
    return "\n".join(lines)


def _order_lines(journal: dict) -> str:
    """Journal d'un ordre en toutes lettres (valeurs brutes, aucun secret)."""
    lines = []
    if journal.get("order_id") is not None:
        lines.append(f"Ordre n° {journal['order_id']}.")
    if journal.get("status") is not None:
        lines.append(f"Statut à la bourse : {journal['status']}.")
    if journal.get("amount") is not None:
        lines.append(f"Montant demandé : {journal['amount']} EUR.")
    if journal.get("quantity") is not None:
        lines.append(f"Quantité demandée : {journal['quantity']} BTC.")
    if journal.get("avg_price") is not None:
        lines.append(f"Prix moyen : {journal['avg_price']}.")
    if journal.get("filled_quantity") is not None:
        lines.append(f"Quantité exécutée : {journal['filled_quantity']}.")
    if journal.get("fee") is not None:
        lines.append(f"Frais : {journal['fee']}.")
    return "\n".join(lines)


@workflows.activity(
    name="btceur-daily-run",
    start_to_close_timeout=timedelta(minutes=4),
    retry_policy_max_attempts=1,
)
async def btceur_daily_run(pair: str) -> dict:
    import datetime as dt  # noqa: PLC0415 - maintenant() uniquement dans l'activité
    import os  # noqa: PLC0415

    if not os.environ.get("FUSION_API_KEY", "").strip():
        # Secret pas encore armé sur le déploiement : sortie propre, PAS de
        # notification (on n'alarme pas pendant la mise en service).
        return {"status": "config_missing", "pair": pair,
                "detail": "FUSION_API_KEY absente : ajouter le secret workspace et relier le déploiement."}

    # dernière barre daily COMPLÈTE : barre du jour UTC exclue (00:00 UTC = début de barre)
    now = dt.datetime.now(dt.timezone.utc)
    today_start = int(dt.datetime(now.year, now.month, now.day, tzinfo=dt.timezone.utc).timestamp())

    base = {"pair": pair, "eval_utc": now.isoformat(timespec="seconds")}
    try:
        bars = [b for b in await fusion_candles(pair, "1d", 300) if b["ts"] < today_start]
    except Exception as exc:  # noqa: BLE001
        detail = f"{type(exc).__name__}: {exc}"[:300]
        notify_res = await _ntfy_publish(
            f"Bot {pair} — échec données",
            f"Le bot {pair} n'a pas pu lire les bougies Fusion ({detail}). Aucune action prise.",
            4, ["warning"])
        return {**base, "status": "data_failure", "error": detail, "notified": notify_res.get("delivered", False)}

    if len(bars) < MIN_BARS:
        msg = (f"ÉCHEC DONNÉES : {len(bars)} barres complètes, {MIN_BARS} requises "
               f"pour évaluer la règle (échauffement 200 jours + Ichimoku). Aucune action prise.")
        notify_res = await _ntfy_publish(f"Bot {pair} — échec données", msg, 4, ["warning"])
        return {**base, "status": "data_failure", "bars": len(bars), "detail": msg,
                "notified": notify_res.get("delivered", False)}

    info = decide(bars)
    result = {**base, "status": None, "date": info["date"], "bars": len(bars),
              "close": info["close"], "ema200": info["ema200"],
              "tenkan": info["tenkan"], "kijun": info["kijun"],
              "cloud_a": info["cloud_a"], "cloud_b": info["cloud_b"],
              "f200": info["f200"], "ich_long": info["ich_long"],
              "et_prev": info["et_prev"], "et_cur": info["et_cur"]}

    if not info["switch"]:
        result["status"] = "silence"
        result["action"] = None
        result["notified"] = False  # silence par design (protocole §4)
        return result

    action = info["action"]  # ACHAT ou VENTE

    if not live.armed():
        # DRY-RUN v1 : message historique du protocole, aucun ordre.
        msg = (
            f"Bascule {action} détectée sur la barre du {info['date']} (dry-run, aucun ordre passé).\n"
            f"{_summary_lines(info)}\n"
            f"Aucun ordre passé (dry-run). Frais au moment de l'armement : 0,25 % par côté. "
            f"L'armement live exige le go explicite du propriétaire, l'arbitrage du scope Trade "
            f"et un ordre pilote de 10 EUR."
        )
        tags = ["chart_with_upwards_trend"] if info["et_cur"] else ["chart_with_downwards_trend"]
        notify_res = await _ntfy_publish(f"Bot {pair} — signal {action} (dry-run)", msg, 4, tags)
        result.update({"status": "signal", "action": action, "mode": "dry-run",
                       "notified": bool(notify_res.get("delivered")),
                       "notify": notify_res})
        return result

    # ---- LIVE v1.1 (armement du 08/12/2026, protocole §4) ----
    result["mode"] = "live"
    try:
        capital_used = live.capital()
    except ValueError as exc:
        await _ntfy_publish(
            f"Bot {pair} — ordre {action} annulé (configuration)",
            f"Bascule {action} détectée mais le capital alloué est mal configuré ({exc}). "
            f"Aucun ordre passé. Correction requise avant le prochain tour.",
            5, ["rotating_light"])
        raise RuntimeError(f"capital mal configuré : {exc}") from exc

    try:
        balances_payload = await fusion_balances()
        pairs_payload = await fusion_trading_pairs(pair)
    except Exception as exc:  # noqa: BLE001
        detail = f"{type(exc).__name__}: {exc}"[:300]
        await _ntfy_publish(
            f"Bot {pair} — ordre {action} annulé (données)",
            f"Bascule {action} détectée mais la lecture des soldes et de la paire Fusion a "
            f"échoué ({detail}). Aucun ordre passé.",
            5, ["rotating_light"])
        raise RuntimeError(f"lecture soldes/paires échouée avant ordre : {detail}") from exc

    precision = live.quantity_precision(pairs_payload[0] if pairs_payload else None)
    sell_qty = None
    if action == "ACHAT":
        eur = live.available_balance(balances_payload, "EUR")
        if eur + 1e-9 < capital_used:
            await _ntfy_publish(
                f"Bot {pair} — ordre ACHAT annulé (solde)",
                f"Bascule ACHAT détectée mais le solde EUR disponible du compte Fusion "
                f"({eur:.2f} EUR) est inférieur au capital alloué ({capital_used:.2f} EUR). "
                f"Aucun ordre passé. Le compte de trading doit être alimenté.",
                5, ["rotating_light"])
            raise RuntimeError(f"solde EUR insuffisant : {eur:.2f} < {capital_used:.2f}")
        intent = f"achat au marché de {capital_used:.2f} EUR (frais en sus)"
    else:  # VENTE
        btc = live.available_balance(balances_payload, "BTC")
        sell_qty = live.floor_quantity(btc, precision)
        if sell_qty <= 0.0:
            await _ntfy_publish(
                f"Bot {pair} — ordre VENTE annulé (solde)",
                f"Bascule VENTE détectée mais le solde BTC disponible ({btc} BTC) est nul "
                f"ou inférieur à la taille vendable à la précision de la paire. "
                f"Aucun ordre passé.",
                5, ["rotating_light"])
            raise RuntimeError(f"quantité BTC vendable nulle : {btc} BTC")
        intent = f"vente au marché de {sell_qty} BTC"

    if not live.armed():  # kill-switch revérifié juste avant l'ordre
        await _ntfy_publish(
            f"Bot {pair} — bascule {action} non exécutée (bot désarmé)",
            f"Bascule {action} détectée mais le bot a été désarmé pendant l'évaluation : "
            f"aucun ordre passé.",
            4, ["no_entry_sign"])
        result.update({"status": "aborted_kill_switch", "action": action})
        return result

    try:
        if action == "ACHAT":
            order = await fusion_orders.create_market_order(pair, "Buy", amount=capital_used)
        else:
            order = await fusion_orders.create_market_order(pair, "Sell", quantity=sell_qty)
    except Exception as exc:  # noqa: BLE001
        detail = f"{type(exc).__name__}: {exc}"[:300]
        await _ntfy_publish(
            f"Bot {pair} — ordre {action} REFUSÉ",
            f"Bascule {action} détectée, {intent} demandé, mais Fusion a refusé l'ordre ({detail}). "
            f"Aucune position prise. Intervention requise.",
            5, ["rotating_light"])
        raise RuntimeError(f"ordre refusé : {detail}") from exc

    journal = live.order_journal(order)
    tags = ["chart_with_upwards_trend"] if info["et_cur"] else ["chart_with_downwards_trend"]
    msg = (
        f"Bascule {action} exécutée en LIVE sur la barre du {info['date']} : {intent}.\n"
        f"{_summary_lines(info)}\n"
        f"{_order_lines(journal)}"
    )
    notify_res = await _ntfy_publish(f"Bot {pair} — ordre {action} exécuté (LIVE)", msg, 4, tags)
    result.update({"status": "executed", "action": action,
                   "order": journal,
                   "notified": bool(notify_res.get("delivered")),
                   "notify": notify_res})
    return result


@workflows.workflow.define(
    name="btceur-daily",
    workflow_display_name="Bot BTCEUR v1 — évaluation quotidienne",
    workflow_description=(
        "Évaluation quotidienne de la règle gelée ET 200 jours × Ichimoku sur BTC-EUR : "
        "lecture des bougies daily Fusion, décision sur la dernière barre complète, "
        "notification ntfy UNIQUEMENT sur bascule ACHAT/VENTE ou échec de données, "
        "silence sinon. Kill-switch d'armement : sans armement le bot reste en dry-run "
        "strict (aucun ordre) ; armé, il passe un ordre au marché UNIQUEMENT au changement "
        "d'état, capital plafonné (défaut 100 EUR), et s'arrête sur toute anomalie "
        "(protocole §4, armement v1.1 du 08/12/2026)."
    ),
    execution_timeout=timedelta(minutes=5),
)
class BtceurDaily:
    """Tour quotidien du bot BTCEUR v1, pour la programmation côté Vibe."""

    @workflows.workflow.entrypoint
    async def run(self, data: BtceurDailyInput) -> dict:
        return await btceur_daily_run(data.pair)
