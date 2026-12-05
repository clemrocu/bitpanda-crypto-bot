"""Local checks for the v6 phase-A diagnostic (bear-episode factors).

Run from anywhere: `python3 apps/worker/tests/test_backtest_v6_diag.py`.
The diagnostic is DESCRIPTIVE (design phase), so the checks pin the
feature definitions, not any trading outcome:
  1. episode discovery == an independent EMA200 replay,
  2. dist_ema200_pct / ema200_slope20_pct exact vs a manual EMA replay,
  3. Wilder ATR14 exact on a constant-TR series,
  4. dd_high_pct / days_since_high exact vs a manual running max,
  5. spot_ret_pct exact formula, eff ratios vs their definitions,
  6. prior_eps_365 counting + sweep table consistency.
Exit 0 + "N/N PASS" when every check holds.
"""

import os
import sys
import types

for name in ("mistralai", "structlog", "httpx"):
    if name not in sys.modules:
        try:
            __import__(name)
        except ImportError:
            sys.modules[name] = types.ModuleType(name)
_mistral = sys.modules["mistralai"]
if not hasattr(_mistral, "workflows"):
    _mistral.workflows = types.SimpleNamespace(
        activity=lambda **kw: (lambda fn: fn))
_structlog = sys.modules["structlog"]
if not hasattr(_structlog, "get_logger"):
    _structlog.get_logger = lambda name: None
try:
    import pydantic  # noqa: F401
except ImportError:
    _stub = types.ModuleType("pydantic")

    class _BaseModel:
        def __init__(self, **kw):
            for k, v in kw.items():
                setattr(self, k, v)

    class _Field:
        def __init__(self, *args, **kwargs):
            pass

    _stub.BaseModel = _BaseModel
    _stub.Field = _Field
    sys.modules["pydantic"] = _stub

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "src"))

from worker import backtest  # noqa: E402
from worker.config import SessionConfig  # noqa: E402

config = SessionConfig()
DAY = 86400
F = backtest.REGIME_MIRROR_FEE_SIDE

PASS = 0
TOTAL = 0


def check(name: str, ok: bool) -> None:
    global PASS, TOTAL
    TOTAL += 1
    if ok:
        PASS += 1
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name}")


# --- synthetic daily series: ramp, shallow dip, recovery, deep dive,
# recovery, second dive (two episodes for prior_eps_365), open at end.
closes: list[float] = []
c = 100.0
for _ in range(25):
    c *= 1.01
    closes.append(c)
for _ in range(5):
    c *= 0.995
    closes.append(c)
for _ in range(3):
    c *= 1.005
    closes.append(c)
for _ in range(12):
    c *= 0.96          # deep dive: crosses under the EMA
    closes.append(c)
for _ in range(15):
    c *= 1.04          # recovery: crosses back over
    closes.append(c)
for _ in range(8):
    c *= 0.96          # second dive, still open at the window end
    closes.append(c)
# constant-TR bars: high = close + 1, low = close - 1 (TR = 2 exactly,
# the +/-1 daily moves are smaller than the 2 EUR range)
BARS = [{"ts": i * DAY, "open": x, "high": x + 1.0, "low": x - 1.0,
         "close": x, "volume": 0.0} for i, x in enumerate(closes)]
N = len(BARS)

# independent EMA200 replay -> episodes (entry_i, exit_i | None)
ema = None
emas: list[float] = []
wants: list[bool] = []
for x in closes:
    ema = x if ema is None else x * (2.0 / 201.0) + ema * (1 - 2.0 / 201.0)
    emas.append(ema)
    wants.append(x < ema)
EPS: list[tuple[int, int | None]] = []
i = 0
while i < N:
    if wants[i]:
        j = i + 1
        while j < N and wants[j]:
            j += 1
        EPS.append((i, j if j < N else None))
        i = j
    else:
        i += 1

res = backtest.v6_diagnostic(BARS, config, source="test")
eps_out = res["episodes"]

check("episode discovery matches the independent replay",
      [(e["entry_ts"] // DAY, None if e["open"] else e["exit_ts"] // DAY)
       for e in eps_out] == EPS and len(EPS) >= 2)

a0 = EPS[0][0]
e0 = eps_out[0]
check("dist_ema200_pct exact",
      e0["dist_ema200_pct"] == round((closes[a0] / emas[a0] - 1) * 100, 2)
      and e0["dist_ema200_pct"] < 0)
check("ema200_slope20_pct exact",
      e0["ema200_slope20_pct"]
      == round((emas[a0] / emas[a0 - 20] - 1) * 100, 2))
# independent Wilder ATR14 replay (same definition, re-derived here)
trs: list[float] = []
prev = None
for b in BARS:
    hi, lo, cc = b["high"], b["low"], b["close"]
    trs.append(hi - lo if prev is None else max(
        hi - lo, abs(hi - prev), abs(lo - prev)))
    prev = cc
atr = [None] * N
atr[14] = sum(trs[1:15]) / 14.0
for k in range(15, N):
    atr[k] = (atr[k - 1] * 13 + trs[k]) / 14.0
check("Wilder ATR14 matches the independent replay",
      e0["atr14_pct"] == round(atr[a0] / closes[a0] * 100, 2))

# manual running max of closes
run_max, run_max_i = closes[0], 0
mx: list[float] = []
mx_i: list[int] = []
for k, x in enumerate(closes):
    if x > run_max:
        run_max, run_max_i = x, k
    mx.append(run_max)
    mx_i.append(run_max_i)
check("dd_high_pct / days_since_high exact",
      e0["dd_high_pct"] == round((closes[a0] / mx[a0] - 1) * 100, 2)
      and e0["days_since_high"] == a0 - mx_i[a0]
      and e0["dd_high_pct"] <= 0)

xb0 = EPS[0][1] if EPS[0][1] is not None else N - 1
r0 = closes[xb0] / closes[a0]
check("spot_ret_pct exact (sell-to-open / buy-to-cover)",
      e0["spot_ret_pct"] == round((1 - F - (1 + F) * r0) * 100, 2))


def eff_def(a: int, b: int) -> float | None:
    denom = sum(abs(closes[j] / closes[j - 1] - 1)
                for j in range(a + 1, b + 1))
    return None if denom <= 0 else abs(closes[b] / closes[a] - 1) / denom


check("eff20_entry / eff_episode match their definitions",
      e0["eff20_entry"] == round(eff_def(max(0, a0 - 20), a0), 3)
      and e0["eff_episode"] == round(eff_def(a0, xb0), 3)
      and 0 <= e0["eff_episode"] <= 1)

# second episode: prior_eps_365 == 1 (two entries < 365 days apart)
gap = EPS[1][0] - EPS[0][0]
check("prior_eps_365 counts the earlier episode",
      eps_out[1]["prior_eps_365"] == 1 and gap <= 365)

# sweep table consistency: the loosest dist threshold passes every
# episode; counts are ints; spot sums are the sums of episode values
sw = res["sweeps"]["dist_ema200_pct_le"]
check("sweep table consistent",
      all(row["n"] == sum(1 for e in eps_out
                          if e["dist_ema200_pct"] is not None
                          and e["dist_ema200_pct"] <= row["thr"])
          and row["n"] <= len(eps_out) for row in sw)
      and sw[-1]["n"] <= sw[0]["n"])

check("aggregates split big vs whipsaws",
      res["n_episodes"] == len(eps_out)
      and res["big_bears_days_ge_100"]["n"]
      + res["whipsaws_days_lt_100"]["n"] == len(eps_out))

print(f"{PASS}/{TOTAL} PASS")
sys.exit(0 if PASS == TOTAL else 1)
