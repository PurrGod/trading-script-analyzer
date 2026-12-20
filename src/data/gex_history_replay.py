"""Offline source-clock replay through the existing live GEX normalizer.

No client is started and no HTTP calls occur. History is not assumed identical
to originally published live payloads: unavailable stream fields remain null.
"""

import json
from bisect import bisect_right
from pathlib import Path

import pandas as pd

from src.data.gexfocus import GexFocusProvider, normalize_maps, normalize_stream


def read_series(path, *, greek=False):
    path = Path(path)
    if not path.exists():
        return [], []
    rows = json.loads(path.read_text()).get("data", [])
    series = []
    for raw in rows:
        stamp = raw.get("ts_iso") if greek else raw.get("ts")
        stamp = stamp or raw.get("ts")
        try:
            clock = pd.Timestamp(stamp)
            if pd.isna(clock) or clock.tzinfo is None:
                continue
            series.append((clock.tz_convert("UTC"), raw))
        except (TypeError, ValueError):
            continue
    series.sort(key=lambda x: x[0])
    return [t for t, _ in series], [r for _, r in series]


class HistoryGexReplay:
    def __init__(self, symbol, gex_path, flow_path, **provider_settings):
        self.symbol = symbol.upper()
        self.gex_times, self.gex_rows = read_series(gex_path, greek=True)
        self.flow_times, self.flow_rows = read_series(flow_path)
        self.provider = GexFocusProvider("offline-not-an-api-key", **provider_settings)
        self.provider.status = "offline vendor-history replay"
        self.last_clock = None

    def at(self, as_of, *, price=None):
        clock = pd.Timestamp(as_of)
        clock = (clock.tz_localize("America/New_York") if clock.tzinfo is None
                 else clock.tz_convert("America/New_York"))
        if clock.weekday() >= 5 or not 929 <= clock.hour*100+clock.minute < 1600:
            return None
        clock = clock.tz_convert("UTC")
        if self.last_clock is not None and clock < self.last_clock:
            raise ValueError("Stateful history replay must advance chronologically")
        self.last_clock = clock
        i = bisect_right(self.gex_times, clock)-1
        j = bisect_right(self.flow_times, clock)-1
        self.provider.maps[self.symbol] = (
            normalize_maps({"ticker": self.symbol, "gex": self.gex_rows[i]}, self.symbol)
            if i >= 0 else {})
        self.provider.streams[self.symbol] = (
            normalize_stream(self.flow_rows[j], self.symbol) if j >= 0 else {})
        ctx = self.provider.context(self.symbol, price=price, now=clock.to_pydatetime())
        ctx.update(_replay_valid=not ctx["_stale"], _replay_as_of=clock.isoformat(),
                   _replay_source="vendor_history",
                   _replay_sampling="GEX minute maps; NDF every=10 records",
                   _replay_context_complete=False)
        return ctx
