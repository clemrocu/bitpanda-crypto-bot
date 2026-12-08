# PROTOCOL.md — protocole pré-enregistré, croisement ET 200 j × Ichimoku (bot BTCEUR v1)

Gelé le 06/12/2026 (~04 h 45 UTC), AVANT toute exécution du protocole. Aucun paramètre
n'est modifiable après consultation des résultats ; toute retouche relance le protocole
depuis zéro. Décision go/no-go : propriétaire du compte.

## 1. Règle gelée

Actifs : BTC-EUR (in-échantillon) et ETH-EUR (hors échantillon), bougies daily Fusion
(barres 00:00 UTC, complètes uniquement, close > 0).

- **Filtre 200 j** : EMA200 période 200, α = 2/201, amorcée par la moyenne simple des
  200 premières clôtures ; long si close > EMA200, cash sinon.
- **Ichimoku mécanique (9/26/52)** : Tenkan = (HH9+LL9)/2, Kijun = (HH26+LL26)/2
  (sur high/low), Senkou A = (Tenkan+Kijun)/2 et Senkou B = (HH52+LL52)/2, projetées
  +26 barres. Entrée : close > max(A, B) ET Tenkan > Kijun. Sortie : close < min(A, B).
  À l'intérieur du nuage : maintien de l'état précédent. Chikou non utilisée. Cash au départ.
- **Règle ET** : long si les deux filtres sont longs simultanément ; cash dès que l'un
  des deux passe cash. Position effective à la clôture du jour de signal
  (variante de robustesse : open de la barre suivante, §3-G4/G5).
- **Frais** : 0,25 %/côté (Fusion palier 1) à chaque changement d'état. B&H sans frais.

## 2. Fenêtres gelées

- Échauffement : 200 premières barres, aucune évaluation.
- BTC-EUR (in-échantillon) : 12/10/2020 → 06/12/2026. Références consignées à
  reproduire : B&H ×4,1 ; 200 j ×6,8 (33 trades, 59,6 % du temps) ; Ichimoku ×11,1
  (17 trades) ; ET ×12,3 (19 trades, 49,3 %, maxDD −34,0 %).
- ETH-EUR (hors échantillon) : intégralité de la série + 200 barres d'échauffement.

## 3. Critères de succès (tous requis pour proposer un go)

- **G1** Reproduction BTC-EUR : multiples à ±2 %, trades à ±1 (convention réconciliée
  a posteriori : un « trade » = une entrée = changements d'état / 2).
- **G2** ETH-EUR : CAGR(ET) > CAGR(B&H) ET maxDD(ET) < maxDD(B&H) ET ≥ 5 trades.
- **G3** Baseline aléatoire BTC-EUR : multiple(ET) > p95 de 1 000 masques d'exposition
  appariée mélangés (frais inclus, PRNG mulberry32 graine 20261206).
- **G4/G5** Robustesse open suivant (BTC-EUR / ETH-EUR) : verdict qualitatif inchangé
  (CAGR > B&H, maxDD < B&H).

## 4. Conventions live gelées

- Évaluation quotidienne 9 h Paris sur la dernière barre complète ; exécution market
  order immédiate via Fusion. Écart clôture → 9 h = risque de suivi, mesuré en dry-run.
- Démarrage DRY-RUN (aucun ordre). Armement live, dans l'ordre : G1-G5 passés + go
  explicite du propriétaire + arbitrage du scope Trade (clé dédiée, expiration) + ordre
  pilote 10 EUR.
- Garde-fous : kill-switch, 1 évaluation/jour, un ordre par changement d'état,
  journal systématique, notification ntfy, capital plafonné, pas d'ordre si < 220 barres.

## 5. Interdits

Pas de retouche post-résultats ; pas d'extension de fenêtre ; pas d'autre actif avant
tranchement de G1-G5 ; pas d'ordre réel avant armement formel ; aucun secret dans le repo.

## 6. Résultats (exécutés le 06/12/2026, ~05 h UTC, données Fusion)

Séries : BTC-EUR et ETH-EUR, 2 446 barres daily complètes chacune (26/03/2020 →
05/12/2026, 3 appels paginés, barre du jour exclue). Frais 0,25 %/côté.

| Contrôle | Résultat | Verdict |
| --- | --- | --- |
| G1 | B&H ×4,08 (réf ×4,1) ; 200 j ×6,71 / 33 entrées / 59,7 % (réf ×6,8 / 33 / 59,6 %) ; Ichimoku ×10,99 / 17 entrées (réf ×11,1 / 17) ; ET ×12,22 / 19 entrées / 49,4 % / maxDD −33,8 % (réf ×12,3 / 19 / 49,3 % / −34,0 %) | PASS (écarts ≤ 1,3 %) |
| G2 | ETH : ET ×7,82, CAGR 39,7 %, maxDD −52,1 %, 29 entrées vs B&H ×3,76, CAGR 24,0 %, maxDD −77,3 % | PASS |
| G3 | p50 ×0,119 / p95 ×0,376 / p99 ×0,684 / max ×1,95 vs ET ×12,22 | PASS |
| G4 | BTC open suivant : ×12,76, CAGR 51,3 %, maxDD −33,9 % | PASS |
| G5 | ETH open suivant : ×8,20, CAGR 40,8 %, maxDD −52,1 % | PASS |

État live au 06/12/2026 : BTC-EUR ET = CASH depuis le 05/11/2026 (prix ~40,7 k€,
EMA200 ~64 k€, sous le nuage, Tenkan < Kijun). ETH-EUR : CASH.

**Verdict : G1-G5 tous PASS.** Le dry-run quotidien est autorisé par le protocole ;
l'armement live suit la séquence du §4. Nuance consignée : l'ET n'est pas uniformément
dominant (ETH : Ichimoku seul ×9,02 > ET ×7,82 ; BTC : ET ×12,22 > Ichimoku ×10,99).

## 7. Armement live (v1.1, consigné le 08/12/2026)

Séquence du §4 : G1-G5 PASS (§6) + go explicite du propriétaire (« Ok Go », 08/12/2026)
+ arbitrage consigné du scope Trade + ordre pilote 10 EUR.

- **Arbitrage consigné** : clé Fusion ACTUELLE conservée (Read + Trade + Transfer,
  expiration à surveiller à chaque renouvellement), connecteur Vibe inchangé (décision
  du propriétaire du 08/12/2026, levant la réserve du 06/12). Alternative rejetée pour
  l'instant : clé dédiée à expiration courte.
- **Capital alloué** : 100 EUR (BOT_CAPITAL_EUR, défaut 100 dans le code ; plafond de
  parsing 1 000 000 EUR).
- **Kill-switch** : secret workspace BOT_ARMED. Absent ou ≠ « true » → dry-run strict
  (v1, aucun ordre). « true » → live. Revérifié juste avant chaque ordre.
- **Ordre pilote 10 EUR** : validé par le propriétaire ; première tentative le
  08/12/2026 → REFUS (compte de trading Fusion à solde nul, jamais alimenté : ni EUR
  ni BTC). À repasser après alimentation du compte Fusion (au moins ~10,03 EUR pour le
  pilote ; 100 EUR + frais pour la stratégie). L'endpoint d'ordre répond correctement
  (rejet 422 « taille/valeur trop grande », pas 401/403) : clé et scope Trade
  fonctionnels, seul le financement manque.
- **Évolution versionnée** (apps/worker 0.1.0 → 0.2.0) : worker/live.py (helpers purs :
  kill-switch, capital, soldes, précision, journal d'ordre), worker/fusion_orders.py
  (client ordres POST /v1/account/orders : UNE tentative, jamais de retry — un retry
  aveugle peut doubler la position), worker/fusion.py (+ trading_pairs, données
  uniquement), branche live du workflow btceur-daily gated par BOT_ARMED, tests purs
  (apps/worker/tests/test_live.py).
- **Défense sur anomalie** : solde insuffisant, ordre refusé ou configuration invalide →
  notification ntfy puis échec du run → la programmation (pause_on_failure) s'arrête
  jusqu'à intervention : aucun état divergent ne s'accumule en silence. VENTE =
  market Sell du solde BTC disponible arrondi au-dessous à la précision de la paire
  (défaut 8 décimales).
- **États de sortie du workflow** : silence / signal (dry-run) / executed (live) /
  aborted_kill_switch ; anomalies → run FAILED + notification.
- **Étape restante avant le premier ordre automatique** : alimentation du compte
  Fusion, ordre pilote 10 EUR réussi, puis création du secret BOT_ARMED = « true » et
  redéploiement avec le binding correspondant. Le bot reste en dry-run tant que
  BOT_ARMED n'est pas armé sur le déploiement.
