"""Manual levels in data/scanner_levels.json, one implementation shared by the scanner and the CLI.

File format (object keyed by ticker, each entry an object with price and name):

    {"MU": [{"price": 770.0, "name": "Mon 12/14"}], "SPX": [{"price": 7050.0, "name": "pivot"}]}

Older shapes (bare numbers, or a price-only object) are accepted when read.
"""

from __future__ import annotations

import json
from pathlib import Path

DEFAULT_NAME = "USER LEVEL"


def _entries(raw) -> list[dict]:
    out = []
    for item in raw or []:
        if isinstance(item, int | float) and not isinstance(item, bool):
            out.append({"price": float(item), "name": DEFAULT_NAME})
        elif isinstance(item, dict) and item.get("price") is not None:
            out.append(
                {"price": float(item["price"]), "name": str(item.get("name") or DEFAULT_NAME)}
            )
    return out


def load(path: Path) -> dict[str, list[dict]]:
    path = Path(path)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k).upper(): _entries(v) for k, v in data.items() if isinstance(v, list)}


def _save(path: Path, data: dict[str, list[dict]]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = {k: v for k, v in sorted(data.items()) if v}
    path.write_text(json.dumps(clean, indent=2) + "\n")


def add(path: Path, symbol: str, price: float, name: str | None = None) -> bool:
    """Add a level. Returns False when the same price (to the cent) already exists."""
    data = load(path)
    sym = symbol.upper()
    rows = data.setdefault(sym, [])
    if any(f"{r['price']:.2f}" == f"{price:.2f}" for r in rows):
        return False
    rows.append({"price": float(price), "name": name or DEFAULT_NAME})
    rows.sort(key=lambda r: r["price"])
    _save(path, data)
    return True


def remove(path: Path, symbol: str, price: float) -> bool:
    data = load(path)
    sym = symbol.upper()
    rows = data.get(sym, [])
    kept = [r for r in rows if f"{r['price']:.2f}" != f"{price:.2f}"]
    if len(kept) == len(rows):
        return False
    data[sym] = kept
    _save(path, data)
    return True


def listing(path: Path, symbol: str | None = None) -> dict[str, list[dict]]:
    data = load(path)
    if symbol:
        return {symbol.upper(): data.get(symbol.upper(), [])}
    return {k: v for k, v in data.items() if v}
