"""Shared brief state — the hand-off between `brief` and `watch`.

`brief` classifies the day's macro character and writes it to
`data/briefs/<date>.json`. `watch` reads it and surfaces the day's bias as an
ADVISORY reason on each signal — it never flips a verdict on its own, but it
tells you when a signal is swimming with or against the macro tide.

The file is best-effort: if it's missing or stale, `watch` simply runs without
the brief context.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

BRIEF_DIR = os.path.join("data", "briefs")


def _today_et() -> str:
    """Session date in US/Eastern — NEVER the machine's local date.

    The box may run Pacific: at 21:30 PT it is already the next day in ET, so
    `date.today()` put the brief under the wrong session date.
    """
    return datetime.now(ZoneInfo("America/New_York")).date().isoformat()


@dataclass
class BriefState:
    """Structured snapshot of the day's macro character."""

    day: str                       # YYYY-MM-DD
    risk: str = "mixed"            # risk-ON | risk-OFF | mixed
    bias: str = ""                 # plain-English lean (e.g. "lean CALLS")
    gap_pct: float = 0.0           # pre-market gap vs prior close
    gap_kind: str = ""             # breakout_up | breakout_down | into_wall | inside
    gap_note: str = ""             # human explanation of the gap
    es_pct: float = 0.0
    nq_pct: float = 0.0
    vix: float = 0.0
    vix_pct: float = 0.0
    breadth: str = ""              # e.g. "8/10 risk-on"
    breadth_score: int = 0         # signed: +risk-on, -risk-off
    event_day: bool = False
    events: list[dict] = field(default_factory=list)
    prior_high: float = 0.0
    prior_low: float = 0.0
    prior_close: float = 0.0
    read: str = ""                 # the one-line READ
    ai_summary: str = ""

    def is_fresh(self) -> bool:
        """True if this state is for today."""
        return self.day == _today_et()

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2)


def brief_path(day: str | None = None, directory: str = BRIEF_DIR) -> str:
    """Path to the brief state file for a day (default: today)."""
    d = day or _today_et()
    return os.path.join(directory, f"{d}.json")


def save_brief_state(state: BriefState, directory: str = BRIEF_DIR) -> str:
    """Persist the day's brief state (and the markdown journal). Best-effort."""
    os.makedirs(directory, exist_ok=True)
    path = brief_path(state.day, directory)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(state.to_json())
    return path


def load_brief_state(
    day: str | None = None,
    directory: str = BRIEF_DIR,
    require_fresh: bool = True,
) -> BriefState | None:
    """Load the brief state.

    Args:
        day: YYYY-MM-DD (default: today).
        directory: Where briefs live.
        require_fresh: If True, return None unless the state is for today.

    Returns:
        BriefState, or None if missing/unreadable/stale (never raises).
    """
    path = brief_path(day, directory)
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    try:
        known = BriefState.__dataclass_fields__
        state = BriefState(**{k: v for k, v in data.items() if k in known})
    except Exception:
        return None
    if require_fresh and not state.is_fresh():
        return None
    return state


def signal_alignment(signal_type: str, state: BriefState) -> tuple[bool, str]:
    """Does a signal agree with an explicitly directional brief bias? (advisory only)

    Risk-on/off is contextual, not an option-side instruction. Only compare
    when the stored bias explicitly names CALL/LONG or PUT/SHORT; newer briefs
    deliberately leave the side unset and therefore produce no alignment note.
    """
    is_call = "CALL" in signal_type.upper()
    bias = state.bias.upper()
    if state.risk == "risk-ON" and ("CALL" in bias or "LONG" in bias):
        if is_call:
            return True, f"With the brief — risk-ON day, CALLS favored ({state.bias})"
        return False, f"Against the brief — risk-ON day, you're leaning short ({state.bias})"
    if state.risk == "risk-OFF" and ("PUT" in bias or "SHORT" in bias):
        if is_call:
            return False, f"Against the brief — risk-OFF day, you're leaning long ({state.bias})"
        return True, f"With the brief — risk-OFF day, PUTS favored ({state.bias})"
    return False, ""


def month_to_date_briefs(directory: str = BRIEF_DIR, limit: int = 30) -> list[dict]:
    """Most recent briefs (for correlation/reporting). Best-effort."""
    if not os.path.isdir(directory):
        return []
    files = sorted(
        (f for f in os.listdir(directory) if f.endswith(".json")),
        reverse=True,
    )[:limit]
    out = []
    for f in files:
        try:
            with open(os.path.join(directory, f), encoding="utf-8") as fh:
                out.append(json.load(fh))
        except Exception:
            continue
    return out
