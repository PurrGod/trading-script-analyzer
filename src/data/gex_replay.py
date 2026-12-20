"""As-of GEX for signal replay. Never calls a live provider or writes data."""

import json
from bisect import bisect_right
from copy import deepcopy
from pathlib import Path

import pandas as pd


def _clock(value, naive_zone="America/New_York"):
    try:
        t = pd.Timestamp(value)
        if pd.isna(t):
            return None
        return (t.tz_localize(naive_zone) if t.tzinfo is None else t).tz_convert("UTC")
    except (ValueError, TypeError):
        return None


class ArchiveGexReplay:
    def __init__(self, path, *, defaults=None, max_frame_gap=15):
        self.path = Path(path)
        self.defaults = defaults or {}
        self.max_frame_gap = max_frame_gap
        records = []
        if self.path.exists():
            with self.path.open() as handle:
                for line in handle:
                    try:
                        r = json.loads(line)
                        t = _clock(r.get("ts"))
                        if t is not None:
                            records.append((t, r))
                    except (ValueError, TypeError):
                        continue
        records.sort(key=lambda x: x[0])
        self.times = [t for t, _ in records]
        self.frames = [r for _, r in records]

    def at(self, as_of, *, price=None):
        clock = _clock(as_of)
        if clock is None:
            return None
        local = clock.tz_convert("America/New_York")
        if local.weekday() >= 5 or not 929 <= local.hour * 100 + local.minute < 1600:
            return None
        i = bisect_right(self.times, clock) - 1
        if i < 0 or (clock - self.times[i]).total_seconds() > self.max_frame_gap:
            return None
        frame = self.frames[i]
        ctx = deepcopy(frame.get("scoring_context") or {})
        full = bool(ctx)
        if not full:
            aliases = {"price": "gex_spot", "net_gex": "gex_net", "regime": "gex_regime",
                       "shape_regime": "gex_shape", "flip": "gex_flip", "velocity": "gex_velocity",
                       "data_as_of": "_data_as_of", "ladder_as_of": "_ladder_as_of",
                       "flow_as_of": "_flow_as_of", "stale": "_stale", "flow_stale": "_flow_stale",
                       "ladder_stale": "_ladder_stale"}
            ctx = {aliases.get(k, k): deepcopy(v) for k, v in frame.items()
                   if k not in ("ts", "scoring_context")}
        for key, value in self.defaults.items():
            ctx.setdefault(key, value)
        if isinstance(ctx.get("_ladder_prev"), dict):
            # JSON object keys are strings; live drift readers use float strikes.
            previous = {}
            for strike, value in ctx["_ladder_prev"].items():
                try:
                    previous[float(strike)] = value
                except (TypeError, ValueError):
                    continue
            ctx["_ladder_prev"] = previous

        def valid(field, flag, limit):
            source = _clock(ctx.get(field))
            age = (clock - source).total_seconds() if source is not None else None
            return ctx.get(flag) is False and age is not None and 0 <= age <= limit

        ctx["_stale"] = not valid("_data_as_of", "_stale", 120)
        ctx["_flow_stale"] = not valid("_flow_as_of", "_flow_stale", 30)
        ctx["_ladder_stale"] = not valid("_ladder_as_of", "_ladder_stale", 120)
        source = _clock(ctx.get("_data_as_of"))
        ctx["_freshness_seconds"] = (clock - source).total_seconds() if source is not None else None
        # A write time is not a ladder source time. Incomplete legacy records
        # cannot silently acquire today's freshness or inferred zero exposure.
        if ctx["_ladder_stale"]:
            ctx["_replay_ladder_unverified"] = bool(ctx.get("ladder"))
            ctx["ladder"] = []
            ctx["gex_shape"] = "unknown"
            ctx["_ladder_enabled"] = False
            ctx["_structure_enabled"] = False
        ctx["_replay_valid"] = not ctx["_stale"]
        ctx["_replay_as_of"] = clock.isoformat()
        ctx["_replay_frame_at"] = self.times[i].isoformat()
        ctx["_replay_source"] = str(self.path)
        ctx["_replay_context_complete"] = full
        if price is not None:
            ctx["_captured_spot"] = ctx.get("gex_spot")
            ctx["gex_spot"] = float(price)
        return ctx
