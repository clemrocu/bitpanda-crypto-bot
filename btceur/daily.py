"""Runner quotidien du bot BTCEUR v1 — croisement ET 200 j × Ichimoku (PROTOCOL.md §4).

PAR DÉFAUT : DRY-RUN, aucun ordre. LIVE != "true" requis pour l'exécution,
et seulement après l'armement formel (go de Clément + arbitrage du scope Trade
+ ordre pilote 10 EUR).

Évaluation sur la dernière barre daily COMPLÈTE (barre du jour UTC exclue) ;
notification ntfy UNIQUEMENT en cas de bascule (ACHAT/VENTE) ou d'échec de
données ; sinon silence. Journal local en JSONL (state/journal.jsonl).

Variables d'environnement :
  FUSION_API_KEY   clé API Fusion (scope Read suffit en dry-run)   [requis]
  PAIR             défaut BTC-EUR
  LIVE             "true" pour armer l'exécution                    [défaut false]
  MAX_EUR_ALLOC    plafond € alloué au bot par entrée               [défaut 0]
  NTFY_TOPIC       topic ntfy pour les notifications               [optionnel]
  STATE_DIR        dossier d'état/journal                           [défaut state]
"""
import datetime as dt
import json
import os
import sys

from .fusion_client import FusionClient
from .strategy import WARMUP, MIN_BARS, decide

FEE_SIDE = 0.0025  # Fusion palier 1, 0,25 %/côté


def last_complete_bars(bars):
    now = dt.datetime.now(dt.timezone.utc)
    today_start = int(dt.datetime(now.year, now.month, now.day, tzinfo=dt.timezone.utc).timestamp())
    return [b for b in bars if b["ts"] < today_start]


def notify(topic, title, message, priority=3, tags="chart_with_downwards_trend"):
    if not topic:
        return False
    import requests
    r = requests.post(f"https://ntfy.sh/{topic}", data=message.encode("utf-8"),
                      headers={"Title": title, "Priority": str(priority), "Tags": tags},
                      timeout=20)
    r.raise_for_status()
    return True


def _append_journal(state_dir, entry):
    os.makedirs(state_dir, exist_ok=True)
    with open(os.path.join(state_dir, "journal.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, default=str) + "
")


def _load_position(state_dir):
    path = os.path.join(state_dir, "position.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {"et_long": False, "btc_qty": 0.0}


def _save_position(state_dir, pos):
    os.makedirs(state_dir, exist_ok=True)
    with open(os.path.join(state_dir, "position.json"), "w", encoding="utf-8") as f:
        json.dump(pos, f, indent=2)


def run():
    pair = os.environ.get("PAIR", "BTC-EUR")
    live = os.environ.get("LIVE", "false").lower() == "true"
    alloc = float(os.environ.get("MAX_EUR_ALLOC", "0"))
    topic = os.environ.get("NTFY_TOPIC", "")
    state_dir = os.environ.get("STATE_DIR", "state")
    now_utc = dt.datetime.now(dt.timezone.utc)

    client = FusionClient()
    bars = last_complete_bars(client.candles(pair, "1d", 300))
    if len(bars) < MIN_BARS:
        msg = (f"Bot {pair} — ÉCHEC DONNÉES : {len(bars)} barres complètes < {MIN_BARS} requises. "
               f"Aucune action prise.")
        _append_journal(state_dir, {"ts": now_utc.isoformat(), "type": "data_failure", "detail": msg})
        notify(topic, f"Bot {pair} — échec données", msg, priority=4)
        print(msg)
        return 2

    info = decide(bars)
    summary = (f"{pair} {info['date']} — close {info['close']:.2f} EUR, EMA200 {info['ema200']:.2f} "
               f"( {'au-dessus' if info['f200'] else 'en dessous'} ), Tenkan {info['tenkan']:.2f} / "
               f"Kijun {info['kijun']:.2f}, nuage {min(info['cloud_a'], info['cloud_b']):.2f}-"
               f"{max(info['cloud_a'], info['cloud_b']):.2f}, ET = "
               f"{'LONG' if info['et_cur'] else 'CASH'}")

    if not info["switch"]:
        _append_journal(state_dir, {"ts": now_utc.isoformat(), "type": "silence", "summary": summary})
        print(summary + " — pas de bascule, silence.")
        return 0

    # Bascule détectée sur la dernière barre complète
    pos = _load_position(state_dir)
    kill = os.path.exists(os.path.join(state_dir, "STOP"))
    if kill:
        msg = f"Bot {pair} — KILL-SWITCH actif : signal {info['action']} IGNORÉ. {summary}"
        _append_journal(state_dir, {"ts": now_utc.isoformat(), "type": "kill_switch", "detail": msg})
        notify(topic, f"Bot {pair} — kill-switch", msg, priority=4)
        print(msg)
        return 0

    # Idempotence : ne rien faire si l'état journalisé correspond déjà à la cible
    if pos.get("et_long") == info["et_cur"]:
        print(summary + " — signal déjà traité (état journalisé identique).")
        return 0

    if not live or alloc <= 0:
        msg = (f"DRY-RUN Bot {pair} — BASCULE {info['action']} détectée sur la barre du "
               f"{info['date']}.\n{summary}\nAucun ordre passé (dry-run). "
               f"Frais à l'armement : 0,25 %/côté. L'armement exige le go de Clément, "
               f"l'arbitrage du scope Trade et un ordre pilote de 10 EUR.")
        _append_journal(state_dir, {"ts": now_utc.isoformat(), "type": "dry_run_signal", "info": info})
        pos["et_long"] = info["et_cur"]  # idempotence : un même signal n'est pas re-notifié
        _save_position(state_dir, pos)
        notify(topic, f"Bot {pair} — signal {info['action']} (dry-run)", msg, priority=4)
        print(msg)
        return 0

    # ---- Exécution live (uniquement après armement formel) ----
    try:
        if info["et_cur"]:  # ACHAT
            order = client.create_order(pair, "BUY", "MARKET", amount_eur=alloc)
            trades = client.list_trades(pair=pair)
            _append_journal(state_dir, {"ts": now_utc.isoformat(), "type": "live_buy",
                                        "order": order, "info": info})
            pos.update({"et_long": True, "last_order": order, "last_trades": trades})
            _save_position(state_dir, pos)
            notify(topic, f"Bot {pair} — ACHAT exécuté",
                   f"{summary}\nOrdre : {json.dumps(order, default=str)}\n"
                   f"Vérifier la quantité réellement exécutée dans position.json avant la vente.",
                   priority=5)
        else:  # VENTE de la quantité détenue par le bot
            qty = float(pos.get("btc_qty", 0) or 0)
            if qty <= 0:
                raise RuntimeError("VENTE demandée mais quantité bot inconnue (position.json) — "
                                   "vérifier manuellement, ne JAMAIS vendre au-doigt mouillé.")
            order = client.create_order(pair, "SELL", "MARKET", quantity=qty)
            trades = client.list_trades(pair=pair)
            _append_journal(state_dir, {"ts": now_utc.isoformat(), "type": "live_sell",
                                        "order": order, "info": info})
            pos.update({"et_long": False, "btc_qty": 0.0, "last_order": order, "last_trades": trades})
            _save_position(state_dir, pos)
            notify(topic, f"Bot {pair} — VENTE exécutée",
                   f"{summary}\nOrdre : {json.dumps(order, default=str)}", priority=5)
    except Exception as e:  # noqa: BLE001
        msg = f"Bot {pair} — ERREUR d'exécution live : {e}. {summary}"
        _append_journal(state_dir, {"ts": now_utc.isoformat(), "type": "live_error", "detail": str(e)})
        notify(topic, f"Bot {pair} — erreur live", msg, priority=5)
        print(msg, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run())
