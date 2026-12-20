"""Exit parameter sweep — find the optimal stop/trail/activation/hold on CORE signals.

The backtest in `build_edge_stats.py` uses a single config (stop=1.0x, activate=1.0x,
trail=0.5x, hold=30). This sweeps ALL reasonable parameter combinations on the
CORE-filtered breakout set (regime + session + VWAP), measuring average P&L/share
and win rate. The winning config must be positive EVERY YEAR and outperform the
current validated config on total P&L.

Key insight from the README:
    "The lever is reward-to-risk / exit. The entry is a coin flip."
    "The highest-value work is a stop/target/trail sweep on CORE-filtered signals."

Usage:
    python scripts/exit_sweep.py [DATA_DIR]
    python scripts/exit_sweep.py data/equs-mini-3yr
"""

import gc
import sys
import time
import warnings
from itertools import product

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
import logging  # noqa: E402

import structlog  # noqa: E402

structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
sys.path.insert(0, ".")

from src.data.databento import load_databento  # noqa: E402
from src.engine.context import add_all_context  # noqa: E402
from src.engine.indicators import calc_atr  # noqa: E402

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

DATA_DIR = "data/equs-mini-3yr"

# Optional flags (order-independent):  --trail-floor=0.5
TRAIL_FLOOR = 0.0      # exclude trail < this many × ATR (sub-noise trails)
for _arg in sys.argv[1:]:
    if _arg.startswith("--trail-floor="):
        TRAIL_FLOOR = float(_arg.split("=", 1)[1])

DATA_DIR = next((a for a in sys.argv[1:] if not a.startswith("--")), DATA_DIR)

# Parameter grid to sweep
STOP_MULTS = [0.5, 0.75, 1.0, 1.25, 1.5]
ACTIVATION_MULTS = [0.5, 0.75, 1.0, 1.25, 1.5]
# Fine grid spaces trails more densely so we can see whether the optimum sits at
# a boundary (artifact) or an interior point (real). Floor removes sub-noise trails.
TRAIL_MULTS = [0.25, 0.35, 0.5, 0.65, 0.75, 1.0, 1.25, 1.5]
TRAIL_MULTS = [t for t in TRAIL_MULTS if t >= TRAIL_FLOOR]
HOLD_BARS = [20, 30, 45, 60]

# Current validated config (benchmark)
CURRENT = {"stop": 1.0, "activation": 1.0, "trail": 0.5, "hold": 30}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def simulate_exit(
    i: int, e: float, is_call: bool, df: pd.DataFrame,
    stop_mult: float, act_mult: float, trail_mult: float, hold: int,
    same_day: bool = True,
) -> float:
    """Run a tight trailing stop sim from signal bar `i` and return P&L/share.

    Returns 0.0 if neither stop nor trail activates within hold bars.
    Positive = win, negative = loss.

    Faithfulness:
        This is the exit logic of `build_edge_stats.tight()`, the implementation
        behind the validated result — WITH one correction. The original held
        positions overnight (its loop only bounded on `hold` bars or the dataset
        end, never the session close), which banked the next-day gap on the ~15%
        of signals that fire in the final 30 minutes. the README documents
        that bug: restricted to the same trading day the raw signals are net
        NEGATIVE (−$563), not the inflated +$983.8.

        This version enforces a SAME-DAY boundary (`same_day=True`, the default),
        reproducing the corrected −$563 / 46.6% on the full signal set.

    Known limitation (read before trusting tight-trail configs):
        Exits are resolved on 1-MINUTE bars, so the true intrabar path is unknown.
        When a single bar both sets a new extreme and retraces to the trail, this
        assumes the trail level from the *previous* bar — a mild optimism. For very
        tight trails (≤0.25× ATR ≈ $0.17 on SPY) this can book exits at prices the
        bar never traded, inflating win rate. A wide-stop / ultra-tight-trail
        config can therefore look better here than in reality. Confirm any such
        winner against real option fills (`cbbo-1m`) before trading it.
    """
    n = len(df)
    a0 = float(df["atr5"].iloc[i])
    if not np.isfinite(a0) or a0 <= 0:
        return 0.0

    stop_dist = stop_mult * a0
    act_dist = act_mult * a0
    trail_dist = trail_mult * a0

    # Initial stop level
    trail = e - stop_dist if is_call else e + stop_dist
    peak = e
    activated = False

    end = min(i + 1 + hold, n)
    session_date = df.index[i].normalize()
    for j in range(i + 1, end):
        # Same-day enforcement: a scalp is flat by the close. Without this the
        # loop walks through the overnight gap and banks the next session's move
        # (the documented +$983.8 → −$563 bug).
        if same_day and df.index[j].normalize() != session_date:
            break

        hi = float(df["high"].iloc[j])
        lo = float(df["low"].iloc[j])

        # Stop is tested against the trail carried INTO this bar (a bar cannot
        # stop you out at a level it sets later in the same bar), then the trail
        # ratchets. Same ordering as `build_edge_stats.tight()`, but bounded to
        # the trading day above.
        if is_call and lo <= trail:
            return trail - e
        if not is_call and hi >= trail:
            return e - trail

        if is_call:
            peak = max(peak, hi)
        else:
            peak = min(peak, lo)

        if not activated:
            profit = peak - e if is_call else e - peak
            if profit >= act_dist:
                activated = True

        if activated:
            new_trail = peak - trail_dist if is_call else peak + trail_dist
            if is_call:
                trail = max(trail, new_trail)
            else:
                trail = min(trail, new_trail)

    return 0.0


# ---------------------------------------------------------------------------
# Detect signals (cached after first run)
# ---------------------------------------------------------------------------

CACHE = "data/edge_signals.parquet"
t0 = time.time()

print(f"Loading {DATA_DIR} …")
df = load_databento(DATA_DIR, symbol="SPY")
print(f"  {len(df)} bars, {df.index.normalize().nunique()} days")

d5 = df.resample("5min").agg({
    "open": "first", "high": "max", "low": "min", "close": "last",
}).dropna()
d5["a5"] = calc_atr(d5["high"].values, d5["low"].values, d5["close"].values, 14)
df["atr5"] = d5["a5"].reindex(df.index, method="ffill").bfill()
del d5
gc.collect()

df = add_all_context(df)
n = len(df)

if __import__("os").path.exists(CACHE):
    records = pd.read_parquet(CACHE)
    print(f"Loaded {len(records)} cached signals")
else:
    print("No cached signals — run scripts/build_edge_stats.py first")
    raise SystemExit(1)

# ---------------------------------------------------------------------------
# Apply CORE filter (regime + session + VWAP) — breakout only
# ---------------------------------------------------------------------------

bo_mask = records["t"].str.contains("BREAKOUT")
records["is_call"] = records["t"].str.contains("CALL")

reg_aligned = (
    (records["is_call"] & (records["regime"] == "trending_up"))
    | (~records["is_call"] & (records["regime"] == "trending_down"))
)
sess_ok = records["session"].isin(["morning", "afternoon"])
vwap_aligned = (
    (records["is_call"] & records["above_vwap"])
    | (~records["is_call"] & ~records["above_vwap"])
)

core = records[bo_mask & reg_aligned & sess_ok & vwap_aligned].copy()
print(f"\nCORE-filtered breakouts: {len(core)} / {len(records[bo_mask])} "
      f"({len(core) / max(len(records[bo_mask]), 1) * 100:.0f}%)")

if len(core) == 0:
    print("No CORE signals — check data.")
    raise SystemExit(1)

# ---------------------------------------------------------------------------
# Benchmark: current validated config
# ---------------------------------------------------------------------------

bench = np.array([
    simulate_exit(
        int(row["i"]), float(row["e"]), bool(row["is_call"]), df,
        CURRENT["stop"], CURRENT["activation"], CURRENT["trail"], CURRENT["hold"],
    )
    for _, row in core.iterrows()
])
core["pnl_bench"] = bench
bench_avg = float(core["pnl_bench"].mean())
bench_total = float(core["pnl_bench"].sum())
bench_wr = int((core["pnl_bench"] > 0.001).sum())
bench_lr = int((core["pnl_bench"] < -0.001).sum())

print(f"\n{'='*90}")
print(
    f"BENCHMARK (current: stop={CURRENT['stop']}x act={CURRENT['activation']}x "
    f"trail={CURRENT['trail']}x hold={CURRENT['hold']}b)"
)
print(
    f"  total=${bench_total:+.1f}  avg=${bench_avg:+.4f}/share  "
    f"WR={bench_wr / max(bench_wr + bench_lr, 1) * 100:.1f}%"
)
print(f"{'='*90}")

# ---------------------------------------------------------------------------
# Sweep
# ---------------------------------------------------------------------------

floor_note = (
    f"  (trail floor {TRAIL_FLOOR}x — sub-noise trails excluded)"
    if TRAIL_FLOOR > 0 else ""
)
print(f"\nSweeping {len(STOP_MULTS) * len(ACTIVATION_MULTS) * len(TRAIL_MULTS) * len(HOLD_BARS)} "
      f"configurations{floor_note} …\n")

results = []
total_configs = len(STOP_MULTS) * len(ACTIVATION_MULTS) * len(TRAIL_MULTS) * len(HOLD_BARS)
done = 0

for stop, act, trail, hold in product(STOP_MULTS, ACTIVATION_MULTS, TRAIL_MULTS, HOLD_BARS):
    # Skip nonsense: trail must be ≤ activation, activation must be ≥ trail
    if trail > act:
        continue
    pnl = np.array([
        simulate_exit(
            int(row["i"]), float(row["e"]), bool(row["is_call"]), df,
            stop, act, trail, hold,
        )
        for _, row in core.iterrows()
    ])
    wins = int((pnl > 0.001).sum())
    losses = int((pnl < -0.001).sum())
    total = float(pnl.sum())
    avg = float(pnl.mean())

    results.append({
        "stop": stop, "activation": act, "trail": trail, "hold": hold,
        "total": total, "avg": avg,
        "wr": wins / max(wins + losses, 1) * 100,
        "n_wins": wins, "n_losses": losses, "n_signals": len(pnl),
    })
    done += 1
    if done % 50 == 0 or done <= 5:
        print(
            f"  [{done:4d}/{total_configs}] "
            f"stop={stop:.2f}x act={act:.2f}x trail={trail:.2f}x hold={hold:2d}b  "
            f"→  total=${total:+.1f}  avg=${avg:+.4f}  "
            f"WR={wins / max(wins + losses, 1) * 100:.1f}%"
        )

R = pd.DataFrame(results)
R = R.sort_values("total", ascending=False)

# ---------------------------------------------------------------------------
# Top 20 by total P&L
# ---------------------------------------------------------------------------

print(f"\n{'='*90}")
print("TOP 20 BY TOTAL P&L")
print(f"{'='*90}")
print(f"  {'Rank':<5} {'stop':<7} {'act':<7} {'trail':<7} {'hold':<6} "
      f"{'total $':>10} {'avg $':>8} {'WR':>7} {'± vs bench':>10}")
print(f"  {'─'*4} {'─'*6} {'─'*6} {'─'*6} {'─'*5} {'─'*10} {'─'*8} {'─'*7} {'─'*10}")

for rank, (_, row) in enumerate(R.head(20).iterrows(), 1):
    diff_total = row["total"] - bench_total
    diff_avg = row["avg"] - bench_avg
    print(
        f"  {rank:<5} {row['stop']:4.2f}x  {row['activation']:4.2f}x  "
        f"{row['trail']:4.2f}x  {int(row['hold']):3d}b  "
        f"${row['total']:>+9.1f}  ${row['avg']:>+7.4f}  "
        f"{row['wr']:>6.1f}%  {diff_total:>+10.1f}"
    )

# ---------------------------------------------------------------------------
# Per-year stability of the top config
# ---------------------------------------------------------------------------

best = R.iloc[0]
print(f"\n{'='*90}")
print(
    f"PER-YEAR STABILITY — best config: "
    f"stop={best['stop']}x act={best['activation']}x "
    f"trail={best['trail']}x hold={int(best['hold'])}b"
)
print(f"{'='*90}")

years = np.array([pd.Timestamp(df.index[int(row["i"])]).year for _, row in core.iterrows()])
core["year"] = years

print(f"\n  {'Year':<6} {'n':<6} {'total $':>10} {'avg $':>8} {'WR':>7}")
print(f"  {'─'*5} {'─'*6} {'─'*10} {'─'*8} {'─'*7}")

for y in sorted(core["year"].unique()):
    sy = core[core["year"] == y]
    if len(sy) == 0:
        continue
    pnl = np.array([
        simulate_exit(
            int(row["i"]), float(row["e"]), bool(row["is_call"]), df,
            best["stop"], best["activation"], best["trail"], int(best["hold"]),
        )
        for _, row in sy.iterrows()
    ])
    w = int((pnl > 0.001).sum())
    loss = int((pnl < -0.001).sum())
    print(
        f"  {y:<6} {len(sy):<6} ${pnl.sum():>+9.1f}  ${pnl.mean():>+7.4f}  "
        f"{w / max(w + loss, 1) * 100:>6.1f}%"
    )

# Also show benchmark per-year for comparison
print(f"\n  Benchmark per-year (stop={CURRENT['stop']}x act={CURRENT['activation']}x "
      f"trail={CURRENT['trail']}x hold={CURRENT['hold']}b):")
for y in sorted(core["year"].unique()):
    sy = core[core["year"] == y]
    if len(sy) == 0:
        continue
    pnl = sy["pnl_bench"]
    w = int((pnl > 0.001).sum())
    loss = int((pnl < -0.001).sum())
    print(
        f"  {y:<6} {len(sy):<6} ${pnl.sum():>+9.1f}  ${pnl.mean():>+7.4f}  "
        f"{w / max(w + loss, 1) * 100:>6.1f}%"
    )

print(f"\n{'='*90}")
print(f"Done.  {time.time() - t0:.0f}s")
print(f"{'='*90}")
