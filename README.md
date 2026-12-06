# Bot BTCEUR v1 — croisement ET 200 j × Ichimoku (Bitpanda Fusion)

Bot de rotation long/cash sur BTC-EUR : **long uniquement quand le filtre 200 jours
(close > EMA200) ET l'Ichimoku mécanique (close au-dessus du nuage + Tenkan > Kijun)
sont d'accord ; cash dès que l'un des deux bascule**. Évaluation quotidienne sur la
dernière barre daily complète.

> ⚠️ **DRY-RUN strict.** Le workflow ne contient aucun code d'ordre. L'armement
> live suit la séquence du protocole §4 (go explicite du propriétaire + arbitrage
> du scope Trade + ordre pilote 10 EUR) et passera par une évolution versionnée.
> La décision d'armer appartient au propriétaire du compte. Rien ici n'est un
> conseil en investissement.

## Architecture : exécution 100 % Mistral Workflows (06/12/2026)

Sur le modèle du socle du bot eToro (`etoro-agent-workflow`) : le code vit dans ce
repo, le déploiement géré **`bitpanda-bot`** est construit depuis la branche `main`
(build dir `.`, Dockerfile `deploy/docker/Dockerfile.worker`), et la cadence est
une programmation créée côté Vibe (connecteur `mistral_mcp`,
`create_workflow_schedule`) — quotidien 9 h Paris. L'exécution GitHub Actions
(`daily.yml`) a été retirée.

- **`btceur-daily`** : le workflow quotidien. Lit 300 bougies daily Fusion, exclut
  la barre du jour UTC, évalue la règle gelée sur la dernière barre complète et
  compare à la veille. Notification ntfy UNIQUEMENT sur bascule ACHAT/VENTE ou
  échec de données ; sinon silence. Rédaction en toutes lettres, jamais de codes.
- **`smoke`** : health check sans appel externe.

Le worker découvre automatiquement les workflows du package `worker.workflows`
(`python -m worker.entrypoints.worker`) ; le déploiement n'enregistre aucune
programmation lui-même, donc un changement de cadence ne demande aucun redémarrage.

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
apps/worker/src/worker/
  indicators.py               EMA200 (amorçage SMA) + Ichimoku 9/26/52 — définitions gelées
  strategy.py                 états 200 j / Ichimoku / ET + décision du jour (J vs J-1)
  replay.py                   moteur de rejeu (clôture / open suivant), baseline appariée
  fusion.py                   client Fusion (httpx) — DONNÉES uniquement, aucun ordre
  workflows/btceur_daily.py   le workflow quotidien (dry-run strict, ntfy sur bascule)
  workflows/smoke.py          health check
apps/worker/tests/test_engine.py   tests unitaires purs (aucune clé ni réseau requis)
PROTOCOL.md                   protocole gelé + résultats de l'exécution du 06/12/2026
```

Socle (copié du scaffold Mistral/cookbook) : `apps.json`, `pyproject.toml` (workspace
uv), `packages/py/{env,utils}`, `deploy/docker/`, `tools/uv.sh`, `.mistral/`.

## Configuration

Secrets workspace Mistral (jamais dans le repo), liés au déploiement :

- `FUSION_API_KEY` : clé API Fusion, scope Read suffit (l'endpoint candles renvoie
  401 sans clé). Moindre privilège : clé Read dédiée recommandée à l'armement.
- `NTFY_TOPIC` : topic ntfy de notification (topic personnel).

Le workflow ne lit rien d'autre : ni fichier, ni écriture externe, aucun état
persistant (la décision se recalcule depuis l'historique des prix à chaque tour,
donc un run est rejouable et un doublon ne peut pas doubler un signal).

## Tests

```bash
PYTHONPATH=apps/worker/src python3 apps/worker/tests/test_engine.py   # 12 contrôles purs
python3 -m compileall -q apps packages                                # compilation
```

La CI (`.github/workflows/tests.yml`) lance les deux à chaque push ;
`generate-uv-lock.yml` régénère `uv.lock` — ne JAMAIS déployer avant que le lock
soit committé (`uv sync --frozen` le refuse).

## Déploiement

Console Mistral → Build/Workflows : déploiement géré **`bitpanda-bot`** construit
depuis ce repo (branche `main`, build dir `.`, Dockerfile
`deploy/docker/Dockerfile.worker`), secrets `fusion_api_key → FUSION_API_KEY` et
`ntfy_topic → NTFY_TOPIC`. Attendre `wait ready` sur la révision servie avant tout
test, puis health check `smoke`. Programmation quotidienne 9 h Europe/Paris créée
côté Vibe (`create_workflow_schedule`, `pause_on_failure`).

## Garde-fous (gelés par le protocole §4)

- Aucune action si < 220 barres complètes ou données incohérentes (échec notifié).
- 1 évaluation/jour ; idempotence structurelle : la bascule n'est vraie qu'un seul
  jour (J vs J-1), un run dupliqué ne peut pas re-notifier le même signal.
- Journal : chaque exécution est relue dans Studio (`list_executions`), résultat
  complet y compris les silences.
- Frais réels surveillés : 0,25 %/côté au palier 1 Fusion ; vérifier `GET /v1/account`.

## Séquence d'armement live (à ne PAS court-circuiter)

1. Protocole G1-G5 passé (fait, voir `PROTOCOL.md` §6).
2. Décision **go explicite** du propriétaire du compte.
3. Arbitrage du scope Trade : clé dédiée, expiration ≤ 1 an, moindre privilège ;
   revalider les champs d'ordre contre la spec OpenAPI officielle.
4. Ordre pilote de 10 EUR, vérification du cycle complet (ordre, trade, notif).
5. Évolution versionnée du workflow : portage du passage d'ordre + plafond de
   capital, redéployée, testée, puis programmée.
