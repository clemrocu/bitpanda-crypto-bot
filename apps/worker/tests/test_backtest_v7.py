"""Local checks for the pre-registered v7 feasibility map.

Run from anywhere: `python3 apps/worker/tests/test_backtest_v7.py`.
The map records entry events + RAW forward paths; nothing here tests
a strategy - it tests the EVENT DETECTION and the PATH SHAPE:
  1. E1 (gate-red midnight close): detected on the first gate day,
     E4 flagged when the gate day return <= -5 %, no events before
     the first gate day.
  2. E2 (H4 breakdown of the previous day's low): fires at the first
     bar closing strictly below it, requires the previous day's
     gates (no event when the previous day fails the dd gate).
  3. E3 (failed bounce at 20:00): intraday break above the previous
     midnight close that fails by the 20:00 close; no event when the
     20:00 close stays above it.
  4. Path shape: bars recorded AFTER the entry bar, up to and
     including the 8th midnight close, [ts, high, low, close] arrays.
  5. Splits: events before the design boundary are "validation",
     events after it are "design".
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
BASE = (DS - 225 * DAY) // DAY * DAY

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


def build(scenario: dict[int, dict], n_days: int = 240):
    """Same warmup as the v6 suite: geometric fall days 0..219 to 80.6
    (dd never below -20 %), green day 220, red day 221 crossing dd
    -20 % (the FIRST gate day). Then scenario days; unspecified days
    fall 0.25 %/day with flat bars."""
    f = (80.6 / 100.0) ** (1.0 / 219)
    closes = [100000.0 * f ** d for d in range(220)]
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


def run(scenario, n_days=240):
    h4, d1, closes = build(scenario, n_days)
    return backtest.v7_feasibility(d1, h4, config), closes


C = build({})[2]          # deterministic series
C221 = C[221]              # day 221 close = the first gate-day close


def ev(res, etype):
    return [e for e in res["events"] if e["type"] == etype]


# ------------------------------------------------------------------
print("scene 1: E1/E4 detection, no events before the first gate day")
# day 222: -6 % red gate day -> E1 + E4 (panic) at its midnight close.
res, closes = run({222: {"closes": [C221 * 0.94] * 6}})
e1 = ev(res, "e1")
e4 = ev(res, "e4")
first_mid = BASE + 221 * DAY + 72000
check("first E1 at day 221's midnight close",
      e1 and e1[0]["entry_ts"] == first_mid
      and e1[0]["entry_price"] == round(C221, 1))
check("E4 (panic <= -5 %) flagged on day 222, same entry point",
      len(e4) == 1
      and e4[0]["entry_ts"] == BASE + 222 * DAY + 72000
      and e4[0]["gate_day_ret_pct"] <= -5.0)
check("no events before the first gate day",
      all(e["entry_ts"] >= first_mid for e in res["events"]))
check("all events in the deep-bear context",
      all(e["gate_dd_pct"] <= -20.0 and e["gate_dist_ema200_pct"] < 0
          and e["gate_slope20_pct"] <= 0 for e in res["events"]))
check("counts consistent with the event list",
      res["counts"]["e1"]["total"] == len(e1)
      and res["counts"]["e4"]["total"] == len(e4))

# ------------------------------------------------------------------
print("scene 2: E2 breakdown below the previous day's low")
res, closes = run({222: {"closes":
                         [C221 * 1.002, C221 * 0.999,
                          C221 * 0.99, C221 * 0.985,
                          C221 * 0.98, C221 * 0.98]}})
e2 = ev(res, "e2")
check("E2 at the first H4 close below the previous day's low",
      e2 and e2[0]["entry_ts"] == BASE + 222 * DAY + 14400
      and e2[0]["entry_price"] == round(C221 * 0.999, 1))
check("no E2 when the previous day fails the dd gate (day 221)",
      all(e["entry_ts"] >= BASE + 222 * DAY for e in e2))
# negative: intraday break but 20:00 close stays above -> no E3
res3, closes = run({222: {"closes":
                          [C221 * 1.01, C221 * 1.005,
                           C221 * 1.0, C221 * 1.0,
                           C221 * 1.005, C221 * 1.0]}})

# ------------------------------------------------------------------
print("scene 3: E3 failed bounce at the 20:00 UTC close")
res, closes = run({222: {"closes":
                         [C221 * 1.01, C221 * 1.005,
                          C221 * 1.0, C221 * 0.995,
                          C221 * 0.99, C221 * 0.99]}})
e3 = ev(res, "e3")
check("E3 at the 20:00 close after a failed intraday break",
      len(e3) == 1
      and e3[0]["entry_ts"] == BASE + 222 * DAY + 4 * 14400
      and e3[0]["entry_price"] == round(C221 * 0.99, 1)
      and e3[0]["entry_ts"] % DAY == 57600)
check("no E3 when the 20:00 close stays above the prior midnight close",
      ev(res3, "e3") == [])

# ------------------------------------------------------------------
print("scene 4: path shape (8 nights, raw bar arrays)")
res, closes = run({222: {"closes": [C221 * 0.94] * 6}})
ev1 = ev(res, "e1")[0]
p = ev1["bars"]
first_mid = ev1["entry_ts"]
midnights = [b for b in p
             if (first_mid + b[0] * 14400) % DAY == 72000]
check("path starts at the bar AFTER the entry bar (k=1)",
      p[0][0] == 1
      and p[0][3] == int(round(closes[222])))
check("exactly 8 midnight closes recorded, path ends on one",
      len(midnights) == 8
      and (first_mid + p[-1][0] * 14400) % DAY == 72000
      and len(p) <= 60)
check("bar arrays are [k, high, low, close] with high >= low",
      all(len(b) == 4 and b[1] >= b[2] for b in p))
e2p = ev(res, "e2")
if e2p:
    q = e2p[0]["bars"]
    qm = [b for b in q
          if (e2p[0]["entry_ts"] + b[0] * 14400) % DAY == 72000]
    check("intraday event path also starts right after its entry bar",
          q[0][0] == 1 and len(qm) == 8)
else:
    check("intraday event path also starts right after its entry bar",
          False)

# ------------------------------------------------------------------
print("scene 5: split labels")
res, closes = run({})
e1 = ev(res, "e1")
check("day-221 events are validation, post-boundary events are design",
      e1[0]["split"] == "validation"
      and any(e["split"] == "design" for e in res["events"])
      and all(e["split"] == ("validation" if e["entry_ts"] < DS
                             else "design")
              for e in res["events"]))

print(f"{PASS}/{TOTAL} PASS")
sys.exit(0 if PASS == TOTAL else 1)
