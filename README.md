# bitpanda-crypto-bot

Bot de trading crypto automatisé sur Bitpanda, 100 % Mistral Workflows.
Socle sans état persistant (toute la vérité relue à chaque tour depuis les
API), calqué sur le socle éprouvé du bot eToro (`etoro-agent-workflow`).

## Décisions fondatrices (validées le 05/12/2026)

- **Réel direct, budget ~100 €** : `dry_run=True` par défaut ; le passage en
  réel (`dry_run=false`) est le feu vert explicite de Clément.
- **BTC uniquement** (frais 0,99 % ; les altcoins à 1,49 %+spread sont non
  viables à ce budget).
- **Swing trend-following H4** (EMA 20>50>200, pullback vers EMA20, bougie de
  reprise, stop structurel, TP 3R, sortie temps 21 j), LONG ONLY, ~2-6
  trades/mois.
- **Signaux sur chandeliers Yahoo BTC-EUR** (1h agrégés en H4 ; l'API
  Bitpanda n'a aucun historique de prix), **exécution sur quotes Bitpanda**
  avec contrôle du coût réel (`price_with_fee`, `fee`) avant acceptation.

## Garde-fous

- **Clé API dédiée avec limite quotidienne** (50 € achat / 50 € vente,
  immuable, rejet 403 côté plateforme) : le mur dur, indépendant du code.
- 1 position max (notional ≤ 95 €), 1 achat/jour, pause 48 h après 2 pertes
  consécutives, cooldown 12 h après une vente, stop journalier −2 % du
  budget, arrêt immédiat de la session sur 401/403/429/5xx au passage d'ordre.
- Exits (stop/TP/temps) reconstruits de façon déterministe depuis la barre
  d'entrée à chaque poll : aucun état persistant, tout run rejouable.

## Layout

```
apps/worker/src/worker/
  bitpanda.py     client API v2 (quote -> accept, portfolio, operations, limites)
  strategy.py     logique pure H4 (EMA/ATR/pullback, reconstruction des exits)
  rules.py        garde-fous purs (caps, pauses, coûts, budget)
  activities.py   I/O réseau + exécution + notifications (Temporal sandbox)
  config.py       SessionConfig (tout paramètre explicite et surchargeable)
  workflows/      btc-poll (le poll 24/7) + smoke (health check)
apps/worker/tests/  test_rules.py, test_strategy.py (logique pure, pydantic stub)
```

## Déploiement

Déploiement géré Mistral Workflows : build dir `.`, dockerfile
`deploy/docker/Dockerfile.worker` (scaffold cookbook Mistral). Secrets
workspace bindés : `bitpanda_bot` -> `BITPANDA_API_KEY`, `ntfy_topic` ->
`NTFY_TOPIC`. Le lock `uv.lock` est généré par la CI au premier push
(generate-uv-lock.yml) : attendre son commit avant de déployer.

## Fiscalité

Chaque vente crypto->EUR est imposable (PFU 31,4 %, formulaire 2086) ; les
swaps sont en sursis mais tracés. Le journal fiscal de référence est
l'historique `/v1/operations` (source autoritaire), à exporter par exercice.
