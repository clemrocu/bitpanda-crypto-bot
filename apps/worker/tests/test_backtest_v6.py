"""Local checks for the pre-registered v6 deep-bear session short.

Run from anywhere: `python3 apps/worker/tests/test_backtest_v6.py`.
Same method as the previous suites: one synthetic series, every gate
replayed independently, all money math re-derived here:
  1. gates + entry timing: entry only at a 00:00 UTC close on a red
     day passing bear + EMA200-slope<=0 + drawdown<=-20 %; a green
     bounce inside the gate zone is rejected and the next red gate
     day re-enters (no same-bar re-entry).
  2. loser-close: a day-1 adverse move closes the trade at the 20:00
     UTC close with ZERO night fees (nights == 0), exact NAV.
  3. winner path: survives the 20:00 check, pays the night fee, then
     TP1 (-5 %) and TP2 (-9 %) legs, exact chained NAV with 0.999.
  4. catastrophe wick stop (3.5 % floor), zero nights.
  5. time exit at 8 nights, exact 0.999^8 chain + split by entry date.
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
DS = backtest.SHORT_STUDY_DESIGN_START
# DS is 12:00 UTC: floor-align the series start to 00:00 UTC so the
# H4 bars land on real midnight closes (day 225 == the boundary).
BASE = (DS - 225 * DAY) // DAY * DAY
E0 = config.max_notional_eur
NOTIONAL = min(0.02 * E0 / 0.053, 50.0, E0)   # 35.849...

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


def build(scenario: dict[int, dict], n_days: int = 235):
    """Geometric warmup days 0..219 ending at 80.6 (dd -19.4 %, never
    below -20 % yet), green day 220 (+1 %), red day 221 (-2 %) which
    crosses dd -20 % for the first time -> the FIRST gate day. Then
    the scenario days. ``scenario[d] = {"closes": [6 H4 closes],
    "highs": [...], "lows": [...]}`` - closes[5] is the daily close."""
    f = (80.6 / 100.0) ** (1.0 / 219)
    closes = [100.0 * f ** d for d in range(220)]
    closes.append(closes[219] * 1.01)       # day 220: green bounce
    closes.append(closes[220] * 0.98)        # day 221: red, dd ~ -20.2 %
    for d in range(222, n_days):
        spec = scenario.get(d)
        if spec:
            closes.append(spec["closes"][5])
        else:
            closes.append(closes[-1] * 0.9975)
    h4 = []
    for d, dc in enumerate(closes):
        spec = scenario.get(d)
        prev = closes[d - 1] if d else dc
        for k in range(6):
            ts = BASE + d * DAY + k * 14400
            if spec:
                o = prev if k == 0 else spec["closes"][k - 1]
                cc = spec["closes"][k]
                hi = spec.get("highs", [None] * 6)[k]
                lo = spec.get("lows", [None] * 6)[k]
                h4.append({"ts": ts, "open": o,
                           "high": hi if hi is not None else max(o, cc),
                           "low": lo if lo is not None else min(o, cc),
                           "close": cc, "volume": 100.0})
            else:
                h4.append({"ts": ts, "open": dc, "high": dc, "low": dc,
                           "close": dc, "volume": 100.0})
    d1 = [{"ts": BASE + d * DAY, "open": closes[d], "high": closes[d],
           "low": closes[d], "close": closes[d], "volume": 0.0}
          for d in range(len(closes))]
    return h4, d1, closes


def run(sim, scenario, n_days=235):
    h4, d1, closes = build(scenario, n_days)
    return sim(h4, d1, config), closes


sim = backtest.simulate_short_v6
_, _, C = build({})            # deterministic series: entry price below
E = C[221]                      # day 221 daily close == midnight close

# ------------------------------------------------------------------
print("scene 1: gates, entry timing, green-day rejection, re-arm")
# day 222: green bounce inside the gate zone (+0.2 %) -> the midnight
# check rejects it on the red gate; day 223 falls again -> re-entry.
res, closes = run(sim, {222: {"closes": [E * 1.002] * 6}})
t = res["trade_log"][0]
check("entry at the midnight close of the first red gate day (221)",
      t["entry_ts"] == BASE + 221 * DAY + 72000
      and t["entry"] == round(E, 2))
check("regime/slope/dd gates all true on the entry day",
      t["gate_dist_ema200_pct"] < 0 and t["gate_slope20_pct"] <= 0
      and t["gate_dd_pct"] <= -20)
check("green bounce day 222 rejected by the red gate",
      res["diagnostics"]["red_rejects"] >= 1)
check("sizing = v1 formula", abs(t["notional_eur"] - round(NOTIONAL, 2)) < 0.01)
check("re-arm: second entry at the next red gate day (223)",
      len(res["trade_log"]) >= 2
      and res["trade_log"][1]["entry_ts"] == BASE + 223 * DAY + 72000)

# ------------------------------------------------------------------
print("scene 2: loser-close at 20:00 UTC, zero night fees")
res, closes = run(sim, {222: {"closes":
      [E * 1.01, E * 1.015, E * 1.02, E * 1.025,
       E * 1.03, E * 1.035]}})
t = res["trade_log"][0]
c20 = E * 1.03
exp_pnl = NOTIONAL * ((2 - c20 / E) * 0.99 - 1)
check("loser-close at the 20:00 close of day 222",
      t["exit_ts"] == BASE + 222 * DAY + 4 * 14400
      and t["legs"]["leg1"]["reason"] == "loser_close"
      and t["legs"]["leg2"]["reason"] == "loser_close")
check("ZERO nights held (no nightly fee ever paid)",
      t["nights"] == 0)
check("loser pnl exact (F=1, 1 % exit fee, no 0.999)",
      abs(t["pnl_eur"] - round(exp_pnl, 2)) < 0.01)
check("bars held = 5 (00:00 entry -> 20:00 close)",
      t["bars_held"] == 5)

# ------------------------------------------------------------------
print("scene 3: winner path - night fee, TP1/TP2 chain")
res, closes = run(sim, {222: {"closes":
      [E * 0.995, E * 0.99, E * 0.985, E * 0.98,
       E * 0.98, E * 0.97]},
    223: {"closes": [E * 0.965, E * 0.96, E * 0.96,
                     E * 0.96, E * 0.96, E * 0.955],
           "lows": [E * 0.95, None, None, None, None, None]},
    224: {"closes": [E * 0.93, E * 0.92, E * 0.91,
                     E * 0.905, E * 0.905, E * 0.9],
          "lows": [E * 0.91, None, None, None, None, None]}})
t = res["trade_log"][0]
# independent chain replay
F1 = (2 - 0.97) * 0.999                       # night 1 accrual
f_tp1 = F1 * (2 - 0.95 / 0.97)                # TP1 fill factor
leg1 = 0.5 * NOTIONAL * f_tp1 * 0.99
F2 = F1 * (2 - 0.955 / 0.97) * 0.999           # night 2 accrual
f_tp2 = F2 * (2 - 0.91 / 0.955)               # TP2 fill factor
leg2 = 0.5 * NOTIONAL * f_tp2 * 0.99
exp_pnl = leg1 + leg2 - NOTIONAL
check("TP1 then TP2 legs fire",
      t["legs"]["leg1"]["reason"] == "tp1"
      and t["legs"]["leg2"]["reason"] == "tp2"
      and t["nights"] == 2)
check("TP leg proceeds exact (chained NAV with 0.001 nights)",
      abs(t["legs"]["leg1"]["proceeds_eur"] - round(leg1, 2)) < 0.01
      and abs(t["legs"]["leg2"]["proceeds_eur"] - round(leg2, 2)) < 0.01)
check("winner trade pnl exact",
      abs(t["pnl_eur"] - round(exp_pnl, 2)) < 0.01
      and t["pnl_eur"] > 0)

# ------------------------------------------------------------------
print("scene 4: catastrophe wick stop (3.5 % floor)")
res, closes = run(sim, {222: {"closes":
      [E * 1.01, E * 1.01, E * 1.01, E * 1.01,
       E * 1.01, E * 1.01],
      "highs": [None, E * 1.04, None, None, None, None]}})
t = res["trade_log"][0]
cat = E * 1.035             # ATR small on flat bars -> 3.5 % floor
exp_pnl = NOTIONAL * ((2 - 1.035) * 0.99 - 1)
check("cat wick stop at the 3.5 % floor, zero nights",
      t["legs"]["leg1"]["reason"] == "cat"
      and t["legs"]["leg2"]["reason"] == "cat"
      and t["nights"] == 0
      and t["legs"]["leg1"]["price"] == round(cat, 2))
check("cat pnl exact", abs(t["pnl_eur"] - round(exp_pnl, 2)) < 0.01)

# ------------------------------------------------------------------
print("scene 5: time exit at 8 nights + split by entry date")
# daily pattern: 20:00 close -1.5 % below the previous midnight close
# (clears the loser-close check: (2-0.985)*0.99 = 1.00485 > 1), then
# a bounce into a midnight close only -0.2 % lower (night accrual
# (2-0.998)*0.999), so 8 nights never reach TP1 (-5 %).
scen = {}
prev_c = E                     # scenario daily closes, self-referential
for d in range(222, 231):
    scen[d] = {"closes": [prev_c * 0.992, prev_c * 0.990, prev_c * 0.9885,
                          prev_c * 0.9855, prev_c * 0.985, prev_c * 0.998]}
    prev_c *= 0.998
res, closes = run(sim, scen, n_days=236)
t = res["trade_log"][0]
F = 1.0
for _ in range(8):            # nights 1..8: midnight close 0.998 x
    F *= (2 - 0.998) * 0.999
exp_pnl = NOTIONAL * F * 0.99 - NOTIONAL
check("time exit at 8 nights at the 8th rollover close",
      t["nights"] == 8
      and t["legs"]["leg1"]["reason"] == "time"
      and t["legs"]["leg2"]["reason"] == "time"
      and t["exit_ts"] == BASE + 229 * DAY + 72000)
check("time-exit pnl exact (0.999^8 chain)",
      abs(t["pnl_eur"] - round(exp_pnl, 2)) < 0.01)
sp = res["split_period"]
check("split: 8-night trade = validation, re-entry after = design",
      sp["validation_pre_2025_04"]["trades"] >= 1
      and sp["design_since_2025_04"]["trades"] >= 1
      and res["trade_log"][0]["entry_ts"] < DS
      and res["trade_log"][1]["entry_ts"] >= DS)

print(f"{PASS}/{TOTAL} PASS")
sys.exit(0 if PASS == TOTAL else 1)
