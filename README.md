# Bot BTCEUR v1 — croisement ET 200 j × Ichimoku (Bitpanda Fusion)

Bot de rotation long/cash sur BTC-EUR : **long uniquement quand le filtre 200 jours
(close > EMA200) ET l'Ichimoku mécanique (close au-dessus du nuage + Tenkan > Kijun)
sont d'accord ; cash dès que l'un des deux bascule**. Évaluation quotidienne sur la
dernière barre daily complète, exécution en market order via l'API Bitpanda Fusion.

> ⚠️ **DRY-RUN par défaut.** Aucun ordre n'est passé tant que `LIVE=true` n'est pas
> défini ET que l'armement formel du protocole n'a pas eu lieu (voir plus bas).
> La décision d'armer appartient au propriétaire du compte. Rien ici n'est un conseil
> en investissement.

## Pourquoi cette règle

Protocole pré-enregistré du 06/12/2026 (voir `PROTOCOL.md`), exécuté le même jour,
critères **G1-G5 tous passés** :

| Contrôle | Résultat |
| --- | --- |
| G1 Reproduction BTC-EUR (12/10/2020 → 06/12/2026, frais 0,25 %/côté) | ET ×12,22 net, 19 entrées, maxDD −33,8 % (références consignées reconduites à ≤ 1,3 %) |
| G2 Hors échantillon ETH-EUR | ET ×7,82 (CAGR 39,7 %) vs B&H ×3,76 (CAGR 24,0 %), maxDD −52,1 % vs −77,3 % |
| G3 Baseline aléatoire appariée (1 000 masques mélangés, graine fixe) | ET ×12,22 vs p95 ×0,38 |
| G4 Exécution open suivant, BTC-EUR | ×12,76, verdict inchangé |
| G5 Exécution open suivant, ETH-EUR | ×8,20, verdict inchangé |

Nuance consignée : la règle ET n'est pas uniformément dominante (sur ETH, l'Ichimoku
seul fait mieux ; sur BTC, l'ET fait mieux). Le WR d'un système de tendance est
faible (~20-30 %) : il se juge sur le ratio gain/perte et le drawdown, jamais sur le
taux de réussite. Des années whipsaw (2021 : +83,8 % de gain ET vs +73,2 % B&H) sont
le prix des années crise (2022 : −3,2 % ET vs −62,2 % B&H).

## Structure

```
btceur/
  indicators.py      EMA200 (amorçage SMA) + Ichimoku 9/26/52 — définitions gelées
  strategy.py         états 200j / Ichimoku / ET + décision du jour
  replay.py          moteur de rejeu (clôture / open suivant), baseline appariée
  fusion_client.py    client REST Bitpanda Fusion (candles, ordres, soldes)
  daily.py            runner quotidien : dry-run par défaut, garde-fous, ntfy
tests/test_engine.py tests unitaires sur données synthétiques (aucun réseau requis)
PROTOCOL.md          protocole gelé + résultats de l'exécution du 06/12/2026
```

## Installation

```bash
pip install -r requirements.txt
export FUSION_API_KEY=...     # clé Fusion scope Read (suffit en dry-run)
```

## Utilisation

```bash
# Évaluation quotidienne (dry-run, aucun ordre) :
python -m btceur.daily

# Tests (aucune clé requise) :
python -m unittest discover -s tests -v

# Audit indépendant du rejeu sur un snapshot de bougies :
python -m btceur.replay --bars btc_eur_daily.json --json-out rapport.json
```

Le runner ne notifie (ntfy, `NTFY_TOPIC`) qu'en cas de **bascule ACHAT/VENTE**, de
**kill-switch actif**, d'**échec de données** ou d'**erreur d'exécution**. Le reste du
temps : silence, journal local (`state/journal.jsonl`).

## Exécution GitHub Actions (option complémentaire)

`.github/workflows/daily.yml` exécute `python -m btceur.daily` tous les jours à
8 h UTC (9 h Paris en hiver) en dry-run forcé. Pour l'activer :

1. Créer une clé API Fusion **scope Read dédiée** (jamais la clé tous scopes).
2. Repo → Settings → Secrets and variables → Actions → secret `FUSION_API_KEY`
   (+ `NTFY_TOPIC` optionnel pour les notifications).
3. Premier test : onglet Actions → « Évaluation quotidienne » → Run workflow.

Limites connues : cron en UTC uniquement (dérive d'une heure en été), retard
possible de quelques minutes à ~1 h, workflow planifié désactivé après 60 jours
d'inactivité du repo, runner éphémère (le journal `state/` n'est pas persistant
d'un run à l'autre — la trace durable est la notification ntfy). `LIVE` est codé
en dur à `false` dans le workflow : tout armement live exige un commit auditable
et la séquence du protocole §4.

Variables : `PAIR` (défaut `BTC-EUR`), `LIVE` (défaut `false`), `MAX_EUR_ALLOC`
(plafond € par entrée, défaut 0), `NTFY_TOPIC`, `STATE_DIR` (défaut `state`).

## Garde-fous (gelés par le protocole §4)

- Kill-switch : créer le fichier `state/STOP` → tout signal est ignoré et notifié.
- 1 évaluation/jour, idempotence par état journalisé (`state/position.json`).
- Aucune action si < 220 barres complètes ou données incohérentes.
- Achat plafonné à `MAX_EUR_ALLOC` ; vente limitée à la quantité réellement acquise
  par le bot (jamais le solde manuel du compte).
- Journal JSONL de chaque évaluation (silences compris) + notification de chaque action.
- Frais réels surveillés : 0,25 %/côté au palier 1 Fusion ; vérifier `GET /v1/account`.

## Séquence d'armement live (à ne PAS court-circuiter)

1. Protocole G1-G5 passé (fait, voir `PROTOCOL.md` §6).
2. Décision **go explicite** du propriétaire du compte.
3. Arbitrage du scope Trade : clé dédiée, expiration ≤ 1 an, moindre privilège ;
   revalider les champs de `create_order` contre la spec OpenAPI officielle.
4. Ordre pilote de 10 EUR, vérification du cycle complet (ordre, trade, journal, notif).
5. `LIVE=true MAX_EUR_ALLOC=<plafond> python -m btceur.daily`.
