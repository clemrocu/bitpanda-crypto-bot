"""Local checks for the pre-registered v5 regime-mirror study (BTC1S).

Run from anywhere: `python3 apps/worker/tests/test_backtest_v5.py`.
Same method as the previous suites: one synthetic daily series, every
regime flip discovered by an INDEPENDENT EMA200 replay, all money math
re-derived in this file:
  1. btc1s: entry/exit days == the replay's flips, exact -1x NAV chain
     (nightly fee charged on the exit day too, the engine's order),
     all-in compounding across episodes, open position MTM at the
     window end excluded from total_pnl.
  2. spot_short: exact sell-to-open / buy-to-cover formula, and the
     vehicle cost visible (spot pnl > btc1s pnl on the same episode).
  3. validation/design split by entry timestamp.
  4. structural mirror symmetry with simulate_daily(ema200_filter):
     mirror entry days == the long side's exit days, mirror exit days
     are a subset of the long side's entry days.
  5. in_market accounting.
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
E0 = config.max_notional_eur
FEE = backtest.REGIME_MIRROR_FEE_SIDE          # 0.01
FEE_NIGHT = backtest.REGIME_MIRROR_FEE_NIGHT   # 0.001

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


# --- synthetic daily series: bull ramp / dive / recovery x2 / dive end
base_ts = DS - 60 * DAY          # day 60 of the series == the split
closes: list[float] = []
c = 100.0
for _ in range(30):             # bull ramp, close stays above EMA200
    c *= 1.01
    closes.append(c)
for _ in range(25):             # dive 1: crosses under the EMA
    c *= 0.97
    closes.append(c)
for _ in range(25):             # recovery 1: crosses back over
    c *= 1.03
    closes.append(c)
for _ in range(20):             # dive 2 (design period)
    c *= 0.97
    closes.append(c)
for _ in range(20):             # recovery 2
    c *= 1.03
    closes.append(c)
for _ in range(15):             # dive 3, still open at the window end
    c *= 0.97
    closes.append(c)
BARS = [{"ts": base_ts + i * DAY, "open": x, "high": x, "low": x,
         "close": x} for i, x in enumerate(closes)]
N = len(BARS)


def replay_flips(series: list[float]) -> list[tuple[int, int | None]]:
    """Independent EMA200 replay -> bear episodes (entry_i, exit_i|None)."""
    ema = None
    wants = []
    for x in series:
        ema = x if ema is None else x * (2.0 / 201.0) + ema * (1 - 2.0 / 201.0)
        wants.append(x < ema)
    eps: list[tuple[int, int | None]] = []
    i = 0
    while i < len(wants):
        if wants[i]:
            j = i + 1
            while j < len(wants) and wants[j]:
                j += 1
            eps.append((i, j if j < len(wants) else None))
            i = j
        else:
            i += 1
    return eps


EPS = replay_flips(closes)


def nav_chain(d0: int, j: int) -> float:
    """Independent -1x NAV chain from the boundary close of day d0 to
    the boundary close of day j (nightly fee every rolled day,
    exit day included - the audited engine's order)."""
    f = 1.0
    for d in range(d0 + 1, j + 1):
        f *= (2.0 - closes[d] / closes[d - 1]) * (1 - FEE_NIGHT)
    return f


print(f"series: {N} days, replay found {len(EPS)} bear episodes: "
      f"{[(a, b) for a, b in EPS]}")

# ------------------------------------------------------------------
# 1. btc1s vehicle: flips, exact chain, compounding, open position
# ------------------------------------------------------------------
res = backtest.simulate_regime_mirror(BARS, config, vehicle="btc1s",
                                      source="test")
check("replay structure: 3 bear episodes, 2 closed + 1 open",
      len(EPS) == 3 and EPS[0][1] is not None and EPS[1][1] is not None
      and EPS[2][1] is None)
(D1, J1), (D2, J2), (D3, _) = EPS

check("labels", res["vehicle"] == "btc1s" and res["source"] == "test"
      and res["mode"] == "ema200_mirror"
      and res["sizing"] == "all_in_compounded")
check("trades = closed episodes only", res["trades"] == 2)
check("open position present", res["open_position"] is not None)

t0 = res["trade_log"][0]
p1 = E0 * nav_chain(D1, J1) * (1 - FEE)
check("ep1 entry/exit days match the replay",
      t0["entry_ts"] == BARS[D1]["ts"] and t0["exit_ts"] == BARS[J1]["ts"])
check("ep1 days", t0["days"] == J1 - D1)
check("ep1 pnl exact", abs(t0["pnl_eur"] - round(p1 - E0, 2)) < 0.005)
check("ep1 btc_move_pct", t0["btc_move_pct"]
      == round((closes[J1] / closes[D1] - 1) * 100, 2))
check("ep1 product_ret_pct", t0["product_ret_pct"]
      == round((p1 / E0 - 1) * 100, 2))
check("ep1 btc_move negative but the V path decays the -1x NAV: LOSS",
      t0["btc_move_pct"] < 0 and t0["pnl_eur"] < 0)

t1 = res["trade_log"][1]
p2 = p1 * nav_chain(D2, J2) * (1 - FEE)
check("ep2 entry/exit days match the replay",
      t1["entry_ts"] == BARS[D2]["ts"] and t1["exit_ts"] == BARS[J2]["ts"])
check("ep2 all-in compounding (notional = ep1 proceeds)",
      abs(t1["pnl_eur"] - round(p2 - p1, 2)) < 0.005)
check("ep2 same V-shaped decay: LOSS", t1["pnl_eur"] < 0)
check("wins counted (0 for btc1s on V paths)", res["wins"] == 0)

v_open = p2 * nav_chain(D3, N - 1) * (1 - FEE)
check("total_pnl excludes the open position",
      abs(res["total_pnl_eur"] - round(p2 - E0, 2)) < 0.005)
check("open position MTM exact",
      abs(res["open_position"]["value_mtm_eur"] - round(v_open, 2)) < 0.005)
check("open position unrealized exact",
      abs(res["open_position"]["unrealized_pnl_eur"]
          - round(v_open - p2, 2)) < 0.005)
check("open position entry/days",
      res["open_position"]["entry_ts"] == BARS[D3]["ts"]
      and res["open_position"]["days"] == N - 1 - D3)

# ------------------------------------------------------------------
# 2. spot_short vehicle: exact formula + the vehicle cost is visible
# ------------------------------------------------------------------
rs = backtest.simulate_regime_mirror(BARS, config, vehicle="spot_short",
                                     source="test")
check("spot trades mirror the same flips",
      rs["trades"] == 2 and rs["open_position"] is not None
      and rs["trade_log"][0]["entry_ts"] == BARS[D1]["ts"])
qty1 = E0 / closes[D1]
sp1 = E0 + qty1 * closes[D1] * (1 - FEE) - qty1 * closes[J1] * (1 + FEE)
s0 = rs["trade_log"][0]
check("spot ep1 exact (sell-to-open / buy-to-cover)",
      abs(s0["pnl_eur"] - round(sp1 - E0, 2)) < 0.005)
qty2 = sp1 / closes[D2]
sp2 = sp1 + qty2 * closes[D2] * (1 - FEE) - qty2 * closes[J2] * (1 + FEE)
check("spot ep2 compounding exact",
      abs(rs["trade_log"][1]["pnl_eur"] - round(sp2 - sp1, 2)) < 0.005)
qty3 = sp2 / closes[D3]
sp_open = sp2 + qty3 * closes[D3] * (1 - FEE) \
    - qty3 * closes[N - 1] * (1 + FEE)
check("spot open position exact",
      abs(rs["open_position"]["value_mtm_eur"] - round(sp_open, 2)) < 0.005)
check("vehicle cost visible: spot pnl > btc1s pnl on ep1",
      s0["pnl_eur"] > t0["pnl_eur"])
check("spot_short: 1 win / 1 loss (shallow V < 2 % fees), decay still costs",
      rs["wins"] == 1 and rs["trade_log"][1]["pnl_eur"] < 0
      and rs["trade_log"][1]["pnl_eur"] > t1["pnl_eur"])
check("both vehicles agree on the flips",
      [t["entry_ts"] for t in rs["trade_log"]]
      == [t["entry_ts"] for t in res["trade_log"]])

# ------------------------------------------------------------------
# 3. validation/design split by entry timestamp
# ------------------------------------------------------------------
sp = res["split_period"]
check("ep1 classified validation (entry < design start)",
      BARS[D1]["ts"] < DS
      and sp["validation_pre_2025_04"]["trades"] == 1
      and abs(sp["validation_pre_2025_04"]["pnl_eur"]
              - round(p1 - E0, 2)) < 0.005)
check("ep2 classified design (entry >= design start)",
      BARS[D2]["ts"] >= DS
      and sp["design_since_2025_04"]["trades"] == 1
      and abs(sp["design_since_2025_04"]["pnl_eur"]
              - round(p2 - p1, 2)) < 0.005)

# ------------------------------------------------------------------
# 4. structural symmetry with the validated long/cash strategy
# ------------------------------------------------------------------
long_res = backtest.simulate_daily(BARS, config, fee_side=0.01,
                                  mode="ema200_filter")
long_entries = {t["entry_ts"] for t in long_res["trade_log"]}
long_exits = {t["exit_ts"] for t in long_res["trade_log"]}
mirror_entries = ({t["entry_ts"] for t in res["trade_log"]}
                  | {res["open_position"]["entry_ts"]})
mirror_exits = {t["exit_ts"] for t in res["trade_log"]}
check("mirror entry days == long exit days",
      mirror_entries == long_exits and long_exits)
check("mirror exit days ⊆ long entry days",
      mirror_exits <= long_entries and mirror_exits)

# ------------------------------------------------------------------
# 5. in-market accounting
# ------------------------------------------------------------------
held = (J1 - D1) + (J2 - D2) + (N - D3)
check("in_market_pct exact",
      res["in_market_pct"] == round(held / N * 100, 1))
check("max_dd positive and bounded",
      0.0 < res["max_dd_pct"] <= 100.0)
check("yearly_mtm present", bool(res["yearly_mtm_pct"]))

print(f"{PASS}/{TOTAL} PASS")
sys.exit(0 if PASS == TOTAL else 1)
