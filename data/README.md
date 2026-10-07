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

The raw bars come from Databento. Downloads are driven by the loader in
`src/data/databento.py`. To rebuild a local dataset, point the loader at a
Databento download directory (or re-run the script that produced it) — for
example:

```bash
python -m src.data.databento --help    # adjust to the actual CLI/entry point
```

> **Licensing:** Databento market data is licensed and generally may **not** be
> redistributed. Do not commit raw bars to a public repository. Share the
> *download instructions* instead of the data itself.
