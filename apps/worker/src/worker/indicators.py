"""Indicateurs du protocole ET 200 j × Ichimoku (définitions gelées, PROTOCOL.md §1)."""


def ema200(closes):
    """EMA200, alpha = 2/201, amorcée par la moyenne simple des 200 premières clôtures.

    Renvoie une liste de même longueur ; None avant l'index 199.
    """
    n = len(closes)
    out = [None] * n
    if n < 200:
        return out
    out[199] = sum(closes[:200]) / 200.0
    a = 2.0 / 201.0
    for i in range(200, n):
        out[i] = out[i - 1] + a * (closes[i] - out[i - 1])
    return out


def ichimoku(highs, lows):
    """Ichimoku 9/26/52. Renvoie (tenkan, kijun, senkou_a, senkou_b) BRUTS (non décalés).

    Au jour t, le nuage effectif = les valeurs calculées à t-26.
    Tenkan = (HH9+LL9)/2, Kijun = (HH26+LL26)/2, Senkou A = (Tenkan+Kijun)/2,
    Senkou B = (HH52+LL52)/2, sur high/low. Chikou non utilisée (protocole).
    """
    n = len(highs)
    tenkan = [None] * n
    kijun = [None] * n
    s_a = [None] * n
    s_b = [None] * n
    for i in range(51, n):
        hh9, ll9 = max(highs[i - 8:i + 1]), min(lows[i - 8:i + 1])
        hh26, ll26 = max(highs[i - 25:i + 1]), min(lows[i - 25:i + 1])
        hh52, ll52 = max(highs[i - 51:i + 1]), min(lows[i - 51:i + 1])
        tenkan[i] = (hh9 + ll9) / 2.0
        kijun[i] = (hh26 + ll26) / 2.0
        s_a[i] = (tenkan[i] + kijun[i]) / 2.0
        s_b[i] = (hh52 + ll52) / 2.0
    return tenkan, kijun, s_a, s_b
