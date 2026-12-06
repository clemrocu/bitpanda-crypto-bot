"""Tests du moteur (données synthétiques, aucune clé ni réseau requis).

Exécution : python -m unittest discover -s tests -v  (depuis la racine du repo)
"""
import unittest

from btceur.indicators import ema200, ichimoku
from btceur.replay import mulberry32, replay, buy_hold, shuffle_baseline
from btceur.strategy import compute_states, decide


def bars_from_closes(closes):
    return [{"ts": 1600000000 + i * 86400, "o": c, "h": c, "l": c, "c": c, "v": 1.0}
            for i, c in enumerate(closes)]


class TestIndicators(unittest.TestCase):
    def test_ema_seed_flat(self):
        ema = ema200([100.0] * 250)
        self.assertEqual(ema[198], None)
        self.assertAlmostEqual(ema[199], 100.0)
        self.assertAlmostEqual(ema[249], 100.0)

    def test_ema_first_update(self):
        closes = [100.0] * 201
        closes[200] = 101.0
        ema = ema200(closes)
        self.assertAlmostEqual(ema[200], 100.0 + (2.0 / 201.0) * 1.0)

    def test_ichimoku_rising(self):
        n = 80
        highs = [float(i) for i in range(n)]
        lows = [float(i) for i in range(n)]
        tenkan, kijun, s_a, s_b = ichimoku(highs, lows)
        self.assertEqual(tenkan[50], None)
        # série strictement croissante : HH_p = h[i], LL_p = l[i-p+1]
        self.assertAlmostEqual(tenkan[60], (highs[60] + lows[52]) / 2.0)   # 56
        self.assertAlmostEqual(kijun[60], (highs[60] + lows[35]) / 2.0)   # 47.5
        self.assertAlmostEqual(s_b[60], (highs[60] + lows[9]) / 2.0)      # 34.5
        self.assertAlmostEqual(s_a[60], (tenkan[60] + kijun[60]) / 2.0)  # 51.75


class TestStates(unittest.TestCase):
    def test_et_turns_long_on_uptrend(self):
        # 200 barres plates à 100 (échauffement), puis 120 barres en hausse régulière
        closes = [100.0] * 200 + [100.0 + 5.0 * (i + 1) for i in range(120)]
        bars = bars_from_closes(closes)
        st = compute_states(bars)
        self.assertFalse(st["et"][199])
        # après > 26 barres de hausse : prix très au-dessus du nuage (valeurs t-26
        # bien plus basses), Tenkan > Kijun, EMA200 dépassée
        self.assertTrue(st["f200"][-1])
        self.assertTrue(st["ich_long"][-1])
        self.assertTrue(st["et"][-1])

    def test_et_stays_cash_in_downtrend(self):
        closes = [100.0] * 200 + [100.0 - 1.0 * (i + 1) for i in range(120)]
        bars = bars_from_closes(closes)
        st = compute_states(bars)
        self.assertFalse(st["et"][-1])
        self.assertFalse(st["f200"][-1])

    def test_decide_detects_switch(self):
        closes = [100.0] * 200 + [100.0 + 5.0 * (i + 1) for i in range(120)]
        bars = bars_from_closes(closes)
        info = decide(bars)
        self.assertTrue(info["et_cur"])
        self.assertIn("action", info)
        # état initial cash -> la montée produit une bascule à un moment donné
        st = compute_states(bars)
        switches = [i for i in range(200, len(bars)) if st["et"][i] != st["et"][i - 1]]
        self.assertTrue(switches)


class TestReplay(unittest.TestCase):
    def setUp(self):
        self.bars = bars_from_closes([100.0] * 205 + [110.0, 121.0, 133.1])

    def test_single_switch_fee_only(self):
        n = 210
        bars = bars_from_closes([100.0] * n)  # plates : un aller-retour ne coûte que les frais
        state = [False] * n
        state[204] = True   # entrée à la clôture 204, sortie à la clôture 205
        r = replay(bars, state, 200, "close")
        self.assertAlmostEqual(r["nav"], (1 - 0.0025) ** 2, places=10)
        self.assertEqual(r["switches"], 2)
        self.assertEqual(r["entries"], 1)

    def test_long_entry_fee_then_full_gain(self):
        n = len(self.bars)
        state = [True] * n  # entrée dès la première évaluation : 1 frais d'entrée
        r = replay(self.bars, state, 200, "close")
        expected = (1 - 0.0025) * 133.1 / 100.0
        self.assertAlmostEqual(r["nav"], expected, places=10)
        self.assertEqual(r["switches"], 1)
        self.assertEqual(r["entries"], 0)

    def test_buy_hold_maxdd(self):
        r = buy_hold(self.bars, 200)
        self.assertAlmostEqual(r["nav"], 133.1 / 100.0, places=10)

    def test_nextopen_mode(self):
        # barres avec open != close pour exposer l'effet du décalage d'exécution
        seq = [(100.0, 100.0)] * 5 + [(100.0, 110.0), (121.0, 121.0), (133.1, 133.1)]
        bars = [{"ts": 1600000000 + i * 86400, "o": o, "h": max(o, c), "l": min(o, c),
                 "c": c, "v": 1.0} for i, (o, c) in enumerate(seq)]
        n = len(bars)
        state = [False] * n
        state[5] = True  # entrée : signal à la clôture 5, effective à l'open 6
        # mode close : frais d'entrée, gain c[6]/c[5] = 121/110, frais de sortie
        r_close = replay(bars, state, 5, "close")
        self.assertAlmostEqual(r_close["nav"], (1 - 0.0025) ** 2 * 121.0 / 110.0, places=10)
        # mode nextopen : frais d'entrée, position dès open 6 (o[6]=121, pas 110),
        # gain de la fenêtre suivante o[7]/c[6] = 133.1/121 pour la position tenue,
        # puis frais de sortie
        r_open = replay(bars, state, 5, "nextopen")
        self.assertAlmostEqual(r_open["nav"], (1 - 0.0025) ** 2 * 133.1 / 121.0, places=10)


class TestBaseline(unittest.TestCase):
    def test_mulberry32_deterministic(self):
        a = [mulberry32(20261206)() for _ in range(50)]
        b = [mulberry32(20261206)() for _ in range(50)]
        self.assertEqual(a, b)
        self.assertTrue(all(0.0 <= x < 1.0 for x in a))

    def test_baseline_reproducible(self):
        closes = [100.0 + (i % 7) for i in range(300)]
        bars = bars_from_closes(closes)
        st = compute_states(bars)
        r1 = shuffle_baseline(bars, st["et"], st["start"], draws=25)
        r2 = shuffle_baseline(bars, st["et"], st["start"], draws=25)
        self.assertEqual(r1, r2)


if __name__ == "__main__":
    unittest.main()
