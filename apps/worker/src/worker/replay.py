"""Moteur de rejeu du protocole : frais 0,25 %/côté, exécution clôture ou open suivant.

Convention de compte : « entrées » = changements d'état / 2 (réconciliée en G1 avec les
références consignées du 06/12/2026). Baseline aléatoire : masque ET mélangé, PRNG
mulberry32 à graine fixe 20261206 (PROTOCOL.md §3-G3).
"""
import argparse
import datetime as dt
import json


def mulberry32(seed):
    """Portage exact du mulberry32 JS utilisé pour la baseline appariée."""
    state = seed & 0xFFFFFFFF

    def _imul(x, y):
        return (x * y) & 0xFFFFFFFF

    def rnd():
        nonlocal state
        state = (state + 0x6D2B79F5) & 0xFFFFFFFF
        a = state
        t = _imul(a ^ (a >> 15), 1 | a)
        t = ((t + _imul(t ^ (t >> 7), 61 | t)) ^ t) & 0xFFFFFFFF
        return ((t ^ (t >> 14)) & 0xFFFFFFFF) / 4294967296.0

    return rnd


def replay(bars, state, start, mode="close", fee=0.0025):
    """Rejeu d'une série d'états sur les barres, fenêtre [start, fin).

    mode "close" : position effective à la clôture du jour de signal (convention du protocole).
    mode "nextopen" : bascule effective à l'open de la barre suivante (robustesse G4/G5).
    Renvoie nav, cagr, maxdd, switches, entries, expo_pct, per_year.
    """
    n = len(bars)
    c = [b["c"] for b in bars]
    o = [b["o"] for b in bars]
    ts = [b["ts"] for b in bars]
    nav, pos, switches, expo = 1.0, False, 0, 0
    per_year, peak, maxdd = {}, 1.0, 0.0
    for i in range(start, n - 1):
        day = 1.0
        if mode == "close":
            if state[i] != pos:
                nav *= 1 - fee
                day *= 1 - fee
                switches += 1
                pos = state[i]
            if pos:
                f = c[i + 1] / c[i]
                nav *= f
                day *= f
                expo += 1
        else:
            prev = False if i == start else state[i - 1]
            cur = state[i]
            if cur != prev:
                nav *= 1 - fee
                day *= 1 - fee
                switches += 1
            if prev:
                f = o[i + 1] / c[i]
                nav *= f
                day *= f
            if cur:
                f = c[i + 1] / o[i + 1]
                nav *= f
                day *= f
                expo += 1
        year = dt.datetime.fromtimestamp(ts[i + 1], dt.timezone.utc).year
        per_year[year] = per_year.get(year, 1.0) * day
        peak = max(peak, nav)
        maxdd = max(maxdd, (peak - nav) / peak)
    days = (ts[-1] - ts[start]) / 86400.0
    cagr = nav ** (365.25 / days) - 1 if days > 0 else 0.0
    total = max(1, n - 1 - start)
    return {
        "nav": nav, "cagr": cagr, "maxdd": maxdd,
        "switches": switches, "entries": switches // 2,
        "expo_pct": expo / total, "per_year": dict(sorted(per_year.items())),
    }


def buy_hold(bars, start):
    n = len(bars)
    c = [b["c"] for b in bars]
    ts = [b["ts"] for b in bars]
    nav = c[n - 1] / c[start]
    cur, peak, maxdd = 1.0, 1.0, 0.0
    per_year = {}
    for i in range(start + 1, n):
        cur *= c[i] / c[i - 1]
        peak = max(peak, cur)
        maxdd = max(maxdd, (peak - cur) / peak)
        year = dt.datetime.fromtimestamp(ts[i], dt.timezone.utc).year
        per_year[year] = per_year.get(year, 1.0) * (c[i] / c[i - 1])
    days = (ts[-1] - ts[start]) / 86400.0
    return {
        "nav": nav,
        "cagr": nav ** (365.25 / days) - 1 if days > 0 else 0.0,
        "maxdd": maxdd, "per_year": dict(sorted(per_year.items())),
    }


def shuffle_baseline(bars, state, start, draws=1000, seed=20261206, fee=0.0025):
    """G3 : mélange uniforme du masque des jours en marché (exposition appariée), frais inclus."""
    mask = list(state[start:len(bars) - 1])
    rng = mulberry32(seed)
    multiples = []
    for _ in range(draws):
        m = mask[:]
        for i in range(len(m) - 1, 0, -1):
            j = int(rng() * (i + 1))
            m[i], m[j] = m[j], m[i]
        full = [False] * len(bars)
        for i, v in enumerate(m):
            full[start + i] = v
        multiples.append(replay(bars, full, start, "close", fee)["nav"])
    multiples.sort()
    p = lambda q: multiples[min(len(multiples) - 1, int(q * len(multiples)))]
    return {"draws": draws, "p50": p(0.50), "p90": p(0.90), "p95": p(0.95),
            "p99": p(0.99), "max": multiples[-1]}


def _load_bars(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        data = data.get("bars") or data.get("candles")
    out = []
    for b in data:
        ts = b["ts"] if "ts" in b else b.get("timestamp", b.get("time"))
        out.append({"ts": int(ts), "o": float(b["o"]), "h": float(b["h"]),
                    "l": float(b["l"]), "c": float(b["c"]), "v": float(b.get("v", 0))})
    out.sort(key=lambda b: b["ts"])
    return out


def main():
    ap = argparse.ArgumentParser(description="Rejeu du protocole ET sur un snapshot JSON de bougies")
    ap.add_argument("--bars", required=True, help="fichier JSON [{ts,o,h,l,c,v}...] trié croissant")
    ap.add_argument("--json-out", help="écrire le rapport complet en JSON dans ce fichier")
    args = ap.parse_args()

    from .strategy import compute_states
    bars = _load_bars(args.bars)
    st = compute_states(bars)
    start = st["start"]
    report = {
        "bars": len(bars),
        "first": bars[0]["ts"], "last": bars[-1]["ts"], "start_eval": bars[start]["ts"],
        "buy_hold": buy_hold(bars, start),
        "regime_200j": replay(bars, st["f200"], start, "close"),
        "ichimoku": replay(bars, st["ich_long"], start, "close"),
        "et": replay(bars, st["et"], start, "close"),
        "et_nextopen": replay(bars, st["et"], start, "nextopen"),
        "baseline": shuffle_baseline(bars, st["et"], start),
    }
    txt = json.dumps(report, indent=2, default=str)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            f.write(txt)
    print(txt)


if __name__ == "__main__":
    main()
