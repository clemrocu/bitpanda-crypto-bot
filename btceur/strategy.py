"""États de la règle ET (200 j × Ichimoku), gelés par le protocole (PROTOCOL.md §1).

- Filtre 200 j : long si close > EMA200.
- Ichimoku mécanique : entrée si close > max(Senkou A, Senkou B) (décalées +26) ET
  Tenkan > Kijun ; sortie si close < min(Senkou A, Senkou B) ; à l'intérieur du
  nuage : maintien de l'état précédent. État initial : cash.
- Règle ET : long si et seulement si les deux filtres sont longs simultanément.

Échauffement : 200 premières barres, aucune évaluation (protocole §2).
"""
import datetime as dt

from .indicators import ema200, ichimoku

WARMUP = 200
MIN_BARS = 220  # 200 échauffement + 52 Ichimoku + 26 décalage nuage, avec marge


def compute_states(bars):
    """bars : liste de dicts {ts, o, h, l, c, v} triée par ts croissant, barres complètes.

    Renvoie un dict avec les listes d'états par barre (False avant l'échauffement).
    """
    closes = [b["c"] for b in bars]
    highs = [b["h"] for b in bars]
    lows = [b["l"] for b in bars]
    n = len(bars)
    ema = ema200(closes)
    tenkan, kijun, s_a, s_b = ichimoku(highs, lows)
    f200 = [False] * n
    ich_long = [False] * n
    et = [False] * n
    ich = False
    for i in range(WARMUP, n):
        c = closes[i]
        f200[i] = ema[i] is not None and c > ema[i]
        j = i - 26
        a, b = s_a[j], s_b[j]
        if a is not None and b is not None and tenkan[i] is not None and kijun[i] is not None:
            if c > max(a, b) and tenkan[i] > kijun[i]:
                ich = True
            elif c < min(a, b):
                ich = False
        ich_long[i] = ich
        et[i] = f200[i] and ich_long[i]
    return {
        "ema": ema, "tenkan": tenkan, "kijun": kijun,
        "senkou_a": s_a, "senkou_b": s_b,
        "f200": f200, "ich_long": ich_long, "et": et,
        "start": min(WARMUP, max(0, n - 1)),
    }


def decide(bars):
    """Décision du jour : état ET sur la dernière barre complète J vs J-1.

    Renvoie un dict complet pour le message/journal. Lève RuntimeError si données insuffisantes.
    """
    st = compute_states(bars)
    n = len(bars)
    if n < WARMUP + 2:
        raise RuntimeError(f"données insuffisantes : {n} barres, {WARMUP + 2} requises")
    j = n - 1
    cur, prev = st["et"][j], st["et"][j - 1]
    return {
        "date": dt.datetime.fromtimestamp(bars[j]["ts"], dt.timezone.utc).date().isoformat(),
        "close": bars[j]["c"],
        "ema200": st["ema"][j],
        "tenkan": st["tenkan"][j],
        "kijun": st["kijun"][j],
        "cloud_a": st["senkou_a"][j - 26],
        "cloud_b": st["senkou_b"][j - 26],
        "f200": st["f200"][j],
        "ich_long": st["ich_long"][j],
        "et_prev": prev,
        "et_cur": cur,
        "switch": cur != prev,
        "action": ("ACHAT" if cur else "VENTE") if cur != prev else None,
    }
