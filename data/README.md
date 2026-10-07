# Data directory

**Contents of this directory are not committed to git** (see `.gitignore`).
It holds generated market data, research artifacts, and local runtime state.

## What lives here

| Path | Description | Committed? |
|------|-------------|:----------:|
| `trades.db` | Local SQLite trade/signal database (runtime state) | No |
| `equs-mini/` | Cached Databento `EQUS.MINI` OHLCV download | No |
| `equs-mini-3yr/` | 3-year Databento `EQUS.MINI` OHLCV download | No |
| `*.parquet` | Derived signal/analysis tables | No |
| `edge_stats.json` | Derived edge statistics | No |

## Regenerating the data

The raw bars come from Databento (schema `ohlcv-1m`). Place a Databento CSV
export (or a directory containing one) under this tree and load it with
`src.data.databento.load_databento`:

```python
from src.data.databento import load_databento

df     = load_databento("data/equs-mini-3yr", symbol="SPY")                        # RTH only
df_all = load_databento("data/equs-mini-3yr", symbol="SPY", regular_hours=False)  # + pre/post
```

The research scripts under `scripts/` (e.g. `scripts/direction_test.py`) accept a
data directory as their first argument and use the same loader.

> **Licensing:** Databento market data is licensed and generally may **not** be
> redistributed. Do not commit raw bars to a public repository. Share the
> *download instructions* instead of the data itself.
