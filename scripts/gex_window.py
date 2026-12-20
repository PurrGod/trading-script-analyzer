"""Tkinter GEX dashboard — real bars, resizable, dark theme.

Reads the SAME shared state the terminal GEX dashboard uses
(`data/gex_live_{SYMBOL}.json`, written by `watch`).  No API connection, so it
never conflicts with watch or the terminal dashboard.

Usage:
    poetry run python scripts/gex_window.py
    poetry run python scripts/gex_window.py --symbol QQQ --font 12
    poetry run python scripts/gex_window.py --span 20

Controls:
    +/-        font size
    [ ]        narrow / widen the strike ladder
    r          refresh now
    q / Esc    close
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import threading
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import tkinter as tk
    from tkinter import font as tkfont
except ImportError:  # pragma: no cover
    print("tkinter is not available. On Fedora: sudo dnf install python3-tkinter")
    sys.exit(1)

# ── palette ───────────────────────────────────────────────────────────────
BG = "#1a1a1a"
BG_PANEL = "#222222"
FG = "#d8d8d8"
FG_DIM = "#8a8a8a"
FG_LABEL = "#7fb2d9"
GREEN = "#7fc97f"
RED = "#e06c75"
YELLOW = "#e5c07b"
CYAN = "#56b6c2"
WHITE = "#ffffff"
GRID = "#333333"
GAMMA_POS = "#b4a3e0"  # exposure signs, deliberately not bullish/bearish colors
GAMMA_NEG = "#7fb2d9"

REFRESH_MS = 500

# Market time. The user is in California but trades the US session, so every
# clock in the tools shows exchange time to avoid off-by-three-hours confusion
# when comparing against Thinkorswim or Webull.
MARKET_TZ = ZoneInfo("America/New_York")


def market_now() -> datetime:
    """Current time in the exchange timezone (America/New_York)."""
    return datetime.now(MARKET_TZ)


def _load(symbol: str) -> dict | None:
    path = Path("data") / f"gex_live_{symbol.upper()}.json"
    try:
        state = json.loads(path.read_text())
        return state if isinstance(state, dict) else None
    except (FileNotFoundError, ValueError, OSError):
        return None


def _load_vp(symbol: str) -> dict | None:
    """The session volume profile watch publishes alongside the GEX state."""
    path = Path("data") / f"vp_live_{symbol.upper()}.json"
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else None
    except (FileNotFoundError, ValueError, OSError):
        return None


def _timestamp(value) -> float | None:
    """Only explicit source clocks count as freshness, never the write time."""
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None


def _age_text(stamp, now: float) -> str:
    parsed = _timestamp(stamp)
    if parsed is None:
        return "unknown"
    age = now - parsed
    if age < -2:
        return "clock ahead"
    return f"{max(0, age):.0f}s" if age < 90 else f"{age / 60:.1f}m"


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value)


def _format_change(value: float | None) -> str:
    if value is None:
        return "—"
    if value == 0:
        return "= 0"
    arrow = "▲" if value > 0 else "▼"
    scale, unit = (1e6, "M") if abs(value) >= 1e6 else (
        (1e3, "K") if abs(value) >= 1e3 else (1, "")
    )
    return f"{arrow} {value / scale:+,.1f}{unit}"


class LadderChanges:
    """Per-source-update changes; repeated file writes/repaints do not advance it."""

    def __init__(self):
        self.current: dict[float, float] = {}
        self.previous: dict[float, float] = {}
        self.deltas: dict[float, float | None] = {}
        self.minute: dict[float, float | None] = {}
        self.minute_baseline: tuple[float, dict[float, float]] | None = None
        self.history: list[tuple[float, dict[float, float]]] = []
        # Per-strike call/put gamma composition. total = calls + puts, but the
        # two halves say WHO is hedging: call gamma above price caps upside,
        # put gamma below accelerates downside. Same total, opposite meaning.
        self.parts: dict[float, tuple[float | None, float | None]] = {}
        self.key = None
        self.observed_at: float | None = None
        self.minute_span: float | None = None
        # Level-change windows used for the live tags. 5m drives the tag; 30m is
        # shown as context only, because it lags too much to tag on.
        self.change5: dict[float, float] = {}
        self.change30: dict[float, float] = {}

    @staticmethod
    def _change_over(history, now_t, current, lo, hi, target):
        """Change since the stored sample whose age is nearest `target`, within [lo, hi]."""
        window = [(t, v) for t, v in history if lo <= now_t - t <= hi]
        if not window:
            return {}
        base = min(window, key=lambda item: abs((now_t - item[0]) - target))[1]
        return {s: current[s] - base[s] for s in current if s in base}

    def observe(self, state: dict, now: float) -> bool:
        ladder = [b for b in (state.get("ladder") or []) if isinstance(b, dict)]
        current = {b["strike"]: b["total"] for b in ladder
                   if _finite(b.get("strike")) and _finite(b.get("total"))}
        parts = {b["strike"]: (b.get("calls"), b.get("puts")) for b in ladder
                 if _finite(b.get("strike"))}
        source = _timestamp(state.get("ladder_as_of"))
        key = (source, tuple(sorted(current.items())),
               tuple(sorted((s, p) for s, p in parts.items() if s in current)))
        if key == self.key:
            return False
        sample_time = source if source is not None else now
        reset = (self.observed_at is not None
                 and (sample_time < self.observed_at or sample_time - self.observed_at > 120))
        if reset or not current:
            self.current = {}
            self.history = []
        previous = self.current
        # Keep a first-frame baseline for compatibility, but show —, not invented 0s.
        self.previous = previous or current
        self.deltas = {s: v - previous[s] if s in previous else None
                       for s, v in current.items()}
        self.current = current
        self.parts = parts
        self.key = key
        self.observed_at = sample_time
        # No minute interpolation: use the latest actual sample >=45s behind,
        # at most 120s behind, and expose its actual interval in the footer.
        # The earlier >=60s floor meant a single 60s-cadence update never had
        # a qualifying baseline, so the "~1m" column silently mirrored the
        # previous-update column. 45s admits one 60s step and 2x30s steps.
        # Keep 31 minutes so the 30-minute context window always has a sample.
        self.history = [(t, v) for t, v in self.history if sample_time - t <= 1860]
        self.change5 = self._change_over(self.history, sample_time, current,
                                         240, 360, 300)
        self.change30 = self._change_over(self.history, sample_time, current,
                                          1500, 1800, 1800)
        # Baseline = the historical sample whose age is closest to 60s. Taking
        # the newest 45-120s sample mostly returns the immediately preceding
        # update (Δ~1m then duplicates Δ update); taking the oldest can reach
        # 120s. Closest-to-60s gives a genuine ~1-minute lookback.
        window = [(t, v) for t, v in self.history if 45 <= sample_time - t <= 120]
        baseline = min(window, key=lambda item: abs((sample_time - item[0]) - 60.0),
                       default=None)
        self.minute_span = sample_time - baseline[0] if baseline else None
        self.minute_baseline = ((sample_time - baseline[0], baseline[1])
                                if baseline else None)
        self.minute = {s: v - baseline[1][s] if baseline and s in baseline[1] else None
                       for s, v in current.items()}
        if current:
            self.history.append((sample_time, current.copy()))
        return True


class GexWindow:
    def __init__(self, root: tk.Tk, symbol: str, font_size: int, span: int,
                 ai: bool = False):
        self.root = root
        self.symbol = symbol.upper()
        self.font_size = max(9, min(24, font_size))
        self.span = max(3, min(60, span))
        self._last: dict | None = None
        # Previous ladder + flip so the window can show CHANGE, not just level.
        # Levels alone cannot tell you whether a wall is building or bleeding
        # off, and the flip jumping is the single most misleading thing the
        # READ panel does.
        self._prev_ladder: dict[float, float] = {}
        self._prev_flip: float | None = None
        self._flip_history: list[tuple[float, float]] = []
        self._changes = LadderChanges()
        # Confirmed DEEPEN/FILL/BUILD/MELT tag per strike. Updated only when the
        # vendor publishes a new ladder, so the tags move at ladder cadence.
        from src.engine.level_change import LevelTagger

        self._tagger = LevelTagger()
        self._tags: dict[float, str] = {}
        # Ladder window. Rows are placed by strike inside a fixed window, and
        # the window recentres only when price leaves its middle band. Placing
        # rows by their index in a moving list shifted the whole ladder by a
        # row each time a strike crossed the edge of the window.
        self._win_center: float | None = None
        self._win_span: int | None = None
        self._win_lo: float = 0.0
        self._win_hi: float = 0.0
        self._step: float | None = None
        self._ladder_items: dict[float, dict[str, int]] = {}
        self._heading_items: dict[str, int] = {}
        self._message_items: dict[str, int] = {}
        self._item_cache: dict[int, tuple] = {}
        self._refresh_job = None
        self._flip_key = None
        self._flip_move = None
        # Session volume profile (POC/VAH/VAL/HVN), published by watch. Used to
        # annotate the ladder with price/volume levels so a gamma wall that is
        # ALSO a volume node is distinguishable from one with nothing behind it.
        self._vp: dict | None = None

        # AI read of the panel itself, so the window narrates instead of being
        # screenshotted. Fetched on a background thread (Tk is single-threaded);
        # the worker only ever writes `_ai_text`, the UI thread only reads it.
        # OFF by default (or `--ai`): it costs money and must never run in tests.
        self._ai_text: str | None = None
        self._ai_result: tuple | None = None
        self._ai_stop = threading.Event()
        self._ai_thread: threading.Thread | None = None
        self._show_details = False
        self._ai_model = "unknown"
        try:
            from src.config import settings
            from src.data.openrouter import read_model

            self._ai_available = bool(settings.openrouter_api_key)
            self._ai_model = read_model("gex")
        except Exception:
            self._ai_available = False
        self._ai_on = bool(ai) and self._ai_available

        root.title(f"GEX · {self.symbol}")
        root.configure(bg=BG)
        root.geometry("980x920")
        root.minsize(720, 520)

        self.mono = tkfont.Font(family="monospace", size=self.font_size)
        self.mono_bold = tkfont.Font(family="monospace", size=self.font_size,
                                     weight="bold")
        self.mono_small = tkfont.Font(family="monospace", size=self.font_size - 1)

        # header
        self.header = tk.Label(root, text="", anchor="w", bg=BG, fg=WHITE,
                               font=self.mono_bold, padx=14, pady=8)
        self.header.pack(fill="x")

        # key-value panel
        self.panel = tk.Frame(root, bg=BG_PANEL)
        self.panel.pack(fill="x", padx=10)
        # Right-hand detail block is packed FIRST, on the right, so its space is
        # reserved. Packed after a left column with long text, it was pushed out
        # of the window when the ladder was quiet.
        self.kv2 = tk.Label(self.panel, text="", anchor="nw", justify="left",
                            bg=BG_PANEL, fg=FG_DIM, font=self.mono_small,
                            padx=12, pady=8)
        self.kv2.pack(side="right", fill="both", expand=True)
        self.kv = tk.Label(self.panel, text="", anchor="w", justify="left",
                           bg=BG_PANEL, fg=FG, font=self.mono, padx=12, pady=8)
        self.kv.pack(side="left", fill="y")

        # ladder section label — same left inset as the STRIKE column below it
        self.ladder_label = tk.Label(root, text="", anchor="w",
                                     bg=BG, fg=CYAN, font=self.mono_bold,
                                     padx=18)
        self.ladder_label.pack(fill="x", pady=(10, 0))

        # Fixed column-title strip. It sits OUTSIDE the scrolling canvas, so the
        # titles stay put while the ladder is scrolled.
        self.head = tk.Canvas(root, bg=BG, highlightthickness=0, height=28)
        self.head.pack(fill="x", padx=10)
        self._head_items: dict[str, int] = {}

        # read panel — packed BEFORE the ladder so it always gets its space
        # first and the ladder takes whatever remains. Packed the other way
        # round, a tall ladder squeezed READ off the bottom of the window.
        self.read_label = tk.Label(root, text="  READ", anchor="w", bg=BG,
                                   fg=CYAN, font=self.mono_bold, padx=14)
        self.read_label.pack(side="bottom", fill="x")
        self.read = tk.Label(root, text="", anchor="w", justify="left", bg=BG,
                             fg=FG_DIM, font=self.mono_small, padx=14)
        self.read.pack(side="bottom", fill="x", pady=(0, 6))

        # AI READ — packed after READ so (side=bottom stacks upward) it sits
        # ABOVE the detailed stats and stays visible when they are collapsed.
        self.ai_label = tk.Label(root, text="  AI READ", anchor="w", bg=BG,
                                 fg=CYAN, font=self.mono_bold, padx=14)
        self.ai_label.pack(side="bottom", fill="x")
        # wraplength is set from the real label/font geometry on every render;
        # Tk then wraps by PIXELS, so a long read can never run off the edge the
        # way manual `textwrap` at a guessed chars-per-pixel did.
        self.ai = tk.Label(root, text="", anchor="w", justify="left", bg=BG,
                           fg=WHITE, font=self.mono_small, padx=14,
                           wraplength=800)
        self.ai.pack(side="bottom", fill="x", pady=(0, 4))

        # scrollable ladder canvas — vertical only. Width is measured to the
        # content and set as a minimum, so `fill="both"` always provides enough
        # room; a horizontal scrollbar would never have anything to scroll.
        wrap = tk.Frame(root, bg=BG)
        wrap.pack(fill="both", expand=True, padx=10)
        self.canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0,
                                xscrollincrement=0, yscrollincrement=0)
        # Thin themed scrollbar (no hand-drawn trough/arrows), tinted to match.
        self.scroll = tk.Scrollbar(
            wrap, orient="vertical", command=self.canvas.yview,
            width=10, bd=0, relief="flat", highlightthickness=0,
            troughcolor=BG, background=GRID, activebackground=FG_LABEL,
            elementborderwidth=0, borderwidth=0)
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.scroll.pack(side="right", fill="y", padx=(0, 2), pady=4)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda e: self._draw_ladder())

        # footer
        self.footer = tk.Label(root, text="", anchor="w", bg=BG_PANEL,
                               fg=FG_DIM, font=self.mono_small, padx=14, pady=6)
        # Packed to the bottom BEFORE READ: the footer (the key hints) is small and
        # must never be the first thing squeezed off a short window.
        self.footer.pack(side="bottom", fill="x", before=self.read_label)

        root.bind("<plus>", lambda e: self._bump_font(1))
        root.bind("<equal>", lambda e: self._bump_font(1))
        root.bind("<minus>", lambda e: self._bump_font(-1))
        root.bind("<bracketleft>", lambda e: self._bump_span(-2))
        root.bind("<bracketright>", lambda e: self._bump_span(2))
        root.bind("<r>", lambda e: self.refresh())
        root.bind("<q>", lambda e: root.destroy())
        root.bind("<Escape>", lambda e: root.destroy())
        root.bind("<a>", lambda e: self._toggle_ai())
        root.bind("<d>", lambda e: self._toggle_details())
        root.bind("<Destroy>", self._on_destroy, add="+")
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.canvas.bind_all(seq, self._wheel)

        if self._ai_on:
            self._start_ai()

        self.refresh()

    # ── controls ─────────────────────────────────────────────────────────
    def _on_destroy(self, event) -> None:
        if event.widget == self.root and self._refresh_job is not None:
            self.root.after_cancel(self._refresh_job)
            self._refresh_job = None
        self._ai_stop.set()

    # ── AI read (background) ─────────────────────────────────────────────
    AI_INTERVAL = 60.0
    """Seconds between AI reads. The panel refreshes at 0.5s; the LLM does not
    need to be re-asked that often and a call costs money."""

    def _start_ai(self) -> None:
        if self._ai_thread is not None:
            return
        self._ai_thread = threading.Thread(target=self._ai_worker, daemon=True)
        self._ai_thread.start()

    def _stop_ai(self) -> None:
        self._ai_stop.set()
        self._ai_thread = None
        self._ai_text = None
        self._ai_result = None

    def _toggle_ai(self) -> None:
        if not self._ai_available:
            return
        if self._ai_on:
            self._ai_on = False
            self._stop_ai()
        else:
            self._ai_on = True
            self._ai_stop.clear()
            self._start_ai()
        self.refresh()

    def _toggle_details(self) -> None:
        """Toggle extra exposure-change and flow detail; never a directional verdict."""
        self._show_details = not self._show_details
        self.refresh()

    def _ai_worker(self) -> None:
        """Fetch the GEX read off the UI thread. Never touches Tk."""
        import asyncio

        while not self._ai_stop.is_set():
            state = deepcopy(self._last)
            if not state:
                # The thread starts before the first refresh; retry quickly
                # rather than blocking a full interval with nothing to read.
                self._ai_stop.wait(1.0)
                continue
            try:
                from src.data.openrouter import summarize_gex
                from src.engine.gex_panel import snapshot_key

                captured_at = datetime.now(UTC).isoformat()
                text = asyncio.run(summarize_gex(state, model=self._ai_model))
                if text:
                    # Publish one immutable result; never attach a new key to old text.
                    self._ai_result = (text, snapshot_key(state), captured_at)
            except Exception:
                pass
            self._ai_stop.wait(self.AI_INTERVAL)

    def _bump_font(self, d: int) -> None:
        self.font_size = max(9, min(24, self.font_size + d))
        for f in (self.mono, self.mono_bold, self.mono_small):
            f.configure(size=self.font_size if f is not self.mono_small
                        else self.font_size - 1)
        self.refresh()

    def _bump_span(self, d: int) -> None:
        self.span = max(3, min(60, self.span + d))
        self._draw_ladder()

    def _wheel(self, event) -> None:
        if getattr(event, "num", None) == 4:
            self.canvas.yview_scroll(-3, "units")
        elif getattr(event, "num", None) == 5:
            self.canvas.yview_scroll(3, "units")
        else:
            self.canvas.yview_scroll(-1 * int(event.delta / 40), "units")

    # ── refresh ──────────────────────────────────────────────────────────
    def refresh(self) -> None:
        # Manual refresh/font changes must not spawn extra recurring timer chains.
        if self._refresh_job is not None:
            self.root.after_cancel(self._refresh_job)
        self._refresh_job = self.root.after(REFRESH_MS, self.refresh)
        state = _load(self.symbol)
        now = market_now().strftime("%H:%M:%S")
        now_ts = datetime.now(UTC).timestamp()
        if state is None:
            self._last = None
            self._render_ai()
            self.header.configure(text=f"  GEX · {self.symbol}      {now}")
            self.kv.configure(
                text=(f"No shared state for {self.symbol}.\n\n"
                      f"Run:  python -m src.runner.main watch --symbol "
                      f"{self.symbol}"))
            # A transient file-read failure must not blank the ladder.
            self.read.configure(text="Shared state unavailable — previous ladder retained",
                                fg=YELLOW)
            self.kv.configure(fg=YELLOW)
            self.ladder_label.configure(text="STRIKE LADDER · DATA UNAVAILABLE", fg=YELLOW)
            self.footer.configure(text="  DATA UNAVAILABLE · q quit")
            return

        self._last = state
        self._vp = _load_vp(self.symbol)
        written = state.get("written_at", "")
        age_s: float | None = None
        try:
            ts = datetime.fromisoformat(written.replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            age_s = (datetime.now(UTC) - ts).total_seconds()
        except (ValueError, TypeError, AttributeError):
            age_s = None
        age_txt = (f"{age_s:.0f}s ago" if age_s is not None and age_s < 90
                   else f"{age_s / 60:.0f}m ago" if age_s is not None else "unknown")
        stale = bool(state.get("stale", True)) or (age_s is None or age_s > 30)

        self.header.configure(
            text=f"  GEX · {self.symbol}   watch wrote {age_txt}   {now} ET")

        ladder_age = _timestamp(state.get("ladder_as_of"))
        ladder_stale = (state.get("ladder_stale", False) or ladder_age is None
                         or now_ts - ladder_age > 120 or now_ts - ladder_age < -2)
        self._last = {**state, "stale": stale, "ladder_stale": ladder_stale}
        self._render_ai()
        if self._changes.observe(state, now_ts):
            readings = {s: (v, self._changes.change5.get(s))
                        for s, v in self._changes.current.items()}
            self._tags = self._tagger.update(readings)
        self._prev_ladder = self._changes.previous

        price = state.get("price")
        flip = state.get("flip")
        ndf = state.get("ndf")
        net = state.get("net_gex")
        regime = state.get("regime", "?")
        shape_regime = state.get("shape_regime")
        provider = state.get("provider", "—")
        vel = state.get("net_gex_velocity")

        # Track how far the flip has travelled recently. A flip that moves
        # several points while price is flat is re-computing, not repricing,
        # and its "above/below" verdict should not be trusted.
        flip_key = (state.get("flow_as_of"), state.get("data_as_of"), flip)
        if _finite(flip) and flip_key != self._flip_key:
            flip_time = _timestamp(state.get("flow_as_of")) or now_ts
            self._flip_history.append((flip_time, float(flip)))
            if self._prev_flip is not None:
                self._flip_move = float(flip) - self._prev_flip
            self._prev_flip = float(flip)
            self._flip_key = flip_key
        self._flip_history = [(t, v) for t, v in self._flip_history if t >= now_ts - 300]
        flip_move = self._flip_move

        flip_span = None
        if len(self._flip_history) >= 2:
            vals = [v for _, v in self._flip_history]
            flip_span = max(vals) - min(vals)

        lines = []
        lines.append(f"PRICE      {price:.2f}" if isinstance(price, (int, float))
                     else "PRICE      —")
        # Separate scopes, neither a directional regime or a price forecast.
        lines.append(f"NET SIGN   {regime} (not price direction)")
        if shape_regime and shape_regime != "unknown":
            lines.append(f"LOCAL MIX  {shape_regime} (strike counts)")
        if isinstance(flip, (int, float)):
            move_txt = ""
            if flip_move is not None and abs(flip_move) >= 0.01:
                move_txt = f"  ({flip_move:+.2f})"
            lines.append(f"FLIP       {flip:.2f}{move_txt}")
        else:
            lines.append("FLIP       unavailable")
        lines.append(f"NDF ΔFLOW  {ndf / 1e6:+,.0f}M"
                     if isinstance(ndf, (int, float)) else "NDF        —")
        lines.append(f"NET GEX    {net:+.2f} bn"
                     if isinstance(net, (int, float)) else "NET GEX    —")
        if isinstance(vel, (int, float)):
            lines.append(f"NET Δ/min  {vel:+.2f} bn/min (not momentum)")
        lines.append(f"PROVIDER   {provider}")
        lines.append(f"SOURCE AGE aggregate {_age_text(state.get('data_as_of'), now_ts)}"
                     + (" [stale]" if state.get("stale", True) else "")
                     + f" · flow {_age_text(state.get('flow_as_of'), now_ts)}"
                     + (" [stale]" if state.get("flow_stale", True) else "")
                     + f" · ladder {_age_text(state.get('ladder_as_of'), now_ts)}"
                      + (" [STALE/UNKNOWN — live stream does not freshen ladder]"
                         if ladder_stale else ""))
        if stale:
            lines.append("")
            lines.append("⚠ STALE — displayed exposure context may be outdated")
        self.kv.configure(text="\n".join(lines))
        self.kv.configure(fg=YELLOW if stale else FG,
                          wraplength=max(240, self.root.winfo_width() // 2 - 24))
        self.kv2.configure(text=self._extras_text(state))

        self._draw_ladder()
        self._draw_read({**state, "stale": stale, "ladder_stale": ladder_stale},
                        flip_span=flip_span)
        self.ladder_label.configure(
            text=("STRIKE LADDER · WAITING FOR STRIKE MAP"
                  if not self._changes.current else
                  "STRIKE LADDER · purple +GEX / blue −GEX ≠ buy/sell | Δ update | Δ 30m"
                  + (" · STALE/UNKNOWN AGE" if ladder_stale else "")),
            fg=YELLOW if ladder_stale else CYAN)
        coverage = ("Δ UPDATE = since last distinct vendor map · Δ 5m tag confirmed over 3 updates"
                    " · Δ 30m context "
                    + ("ready" if self._changes.change30 else "warming up"))
        poll = state.get("ladder_poll_seconds")
        poll_text = f"{poll:g}s" if _finite(poll) else "unknown (restart watch for telemetry)"
        self.footer.configure(
            text=f"  ▲ numerical increase · ▼ decrease (not trade direction) · {coverage}\n"
                 f"  Screen 0.5s · relay ~1s · REST poll {poll_text}; "
                 "vendor map may publish slower\n"
                 f"  +/- font · [ ] span (±{self.span}) · d details · a AI · r refresh · q quit")

    def _render_ai(self) -> None:
        """Repaint the AI READ block from the worker's latest result.

        Wrapping is delegated to Tk via `wraplength`, set from the label's real
        pixel width. The previous manual `textwrap.wrap(text, width // 9)`
        assumed ~9px per monospace character and overflowed the right edge at
        every font size, and it truncated the read to 4 lines.
        """
        if not self._ai_available:
            self.ai_label.configure(
                text="  AI READ · unavailable (set OPENROUTER_API_KEY)", fg=FG_DIM)
            self.ai.configure(text="")
            return
        if not self._ai_on:
            self.ai_label.configure(text="  AI READ · press a to start", fg=FG_DIM)
            self.ai.configure(text="")
            return
        from src.engine.gex_panel import snapshot_key

        result = self._ai_result
        captured = _timestamp(result[2]) if result else None
        age = datetime.now(UTC).timestamp() - captured if captured is not None else None
        current = bool(result and self._last and not self._last.get("stale", True)
                       and not self._last.get("ladder_stale", True)
                       and age is not None and 0 <= age <= 90
                       and result[1] == snapshot_key(self._last))
        if result:
            clock = (datetime.fromtimestamp(captured, MARKET_TZ).strftime("%Y-%m-%d %H:%M:%S ET")
                     if captured is not None else result[2])
            price = result[1][0]
            price_text = f" · price {price:.2f}" if _finite(price) else ""
            age_text = f" · {max(0, age):.0f}s ago" if age is not None else " · unknown age"
            status = "UNCHANGED INPUTS" if current else "OUTDATED — not live levels"
            caption = (f"  AI · {self._ai_model} · snapshot {clock}{price_text}{age_text} "
                       f"· {status} · a to pause")
        else:
            caption = (f"  AI · {self._ai_model} · waiting for first completed read "
                       "· refresh ~60s · a to pause")
        self.ai_label.configure(text=caption, fg=CYAN if current else YELLOW)
        # Measure the real available width: prefer the label's own width once it
        # has been laid out, else the root width, else a sane default. Subtract
        # the horizontal padding (14px each side) so text never touches the edge.
        width_px = self.ai.winfo_width()
        if width_px <= 1:
            width_px = self.root.winfo_width()
        if width_px <= 1:
            width_px = 800
        self.ai.configure(wraplength=max(200, width_px - 36))
        self.ai_label.configure(wraplength=max(200, width_px - 36), justify="left")
        # Keep a completed read visible through market ticks and API/file failures.
        # Snapshot identity/time/price and the OUTDATED banner prevent it posing as live.
        self.ai.configure(text=result[0] if result else "",
                          fg=WHITE if current else FG_DIM)

    # ── ladder ───────────────────────────────────────────────────────────
    def _put_item(self, items: dict, name: str, kind: str, coords: tuple, **options):
        """Reuse canvas IDs. Avoid delete-all, re-entrancy and unchanged redraws."""
        item = items.get(name)
        if item is None:
            item = getattr(self.canvas, f"create_{kind}")(*coords, **options)
            items[name] = item
        else:
            old_coords, old_options = self._item_cache[item]
            if old_coords != coords:
                self.canvas.coords(item, *coords)
            changed = {k: v for k, v in options.items() if old_options.get(k) != v}
            if changed:
                self.canvas.itemconfigure(item, **changed)
        self._item_cache[item] = (coords, options)

    def _extras_text(self, state: dict) -> str:
        """Right-hand panel: the gamma detail the left column leaves out.

        Everything here is read from the shared state or the current ladder. The
        ±5 sums are computed from the displayed ladder; the vendor fields are
        shown in vendor units, labelled bn.
        """
        def bn(x):
            return f"{x / 1e9:+.2f}bn" if _finite(x) else "—"

        # Kept to about the height of the left column, so the panel never pushes
        # the AI read or the footer off the bottom of the window.
        price = state.get("price")
        lines = []
        if _finite(price):
            near = [v for s, v in self._changes.current.items() if abs(s - price) <= 5]
            pos = [v for v in near if v > 0]
            neg = [v for v in near if v < 0]
            lines.append(f"LOCAL ±5  {len(pos)}p/{len(neg)}n  {bn(sum(pos))} {bn(sum(neg))}")
            above = [(s, v) for s, v in self._changes.current.items() if s > price and v >= 1e9]
            below = [(s, v) for s, v in self._changes.current.items() if s < price and v < 0]
            if above:
                s, v = min(above, key=lambda x: x[0])
                lines.append(f"POS ≥1bn ↑ {s:.1f} {bn(v)} ({s - price:+.2f})")
            if below:
                s, v = max(below, key=lambda x: x[0])
                lines.append(f"NEG NEAR ↓ {s:.1f} {bn(v)} ({s - price:+.2f})")
            if _finite(state.get("flip")):
                lines.append(f"FLIP  {state['flip']:.2f} ({price - state['flip']:+.2f})")
        if _finite(state.get("max_gamma_strike")):
            call = state.get("call_wall_gamma")
            put = state.get("put_wall_gamma")
            call_text = f"{call:.1f}" if _finite(call) else "—"
            put_text = f"{put:.1f}" if _finite(put) else "—"
            lines.append(f"VENDOR MAX {state['max_gamma_strike']:.1f}  "
                         f"CALL LVL {call_text}  PUT LVL {put_text}")
        lines.append(f"CALL GEX {bn(state.get('gex_calls'))}  PUT GEX {bn(state.get('gex_puts'))}")
        lines.append(f"0DTE PREM {bn(state.get('net_premium_0dte'))}  "
                     f"CALL {bn(state.get('net_call_premium'))}  "
                     f"PUT {bn(state.get('net_put_premium'))}")
        lines.append(f"DELTA {bn(state.get('delta_exposure'))}  "
                     f"VANNA {bn(state.get('vanna_exposure'))}")
        if _finite(state.get("threshold_long")) and _finite(state.get("threshold_short")):
            lines.append(f"NDF BANDS +{state['threshold_long'] / 1e6:.1f}M / "
                         f"{state['threshold_short'] / 1e6:.1f}M")
        age = _age_text(state.get("ladder_as_of"), datetime.now(UTC).timestamp())
        lines.append(f"LADDER AGE {age}")
        if state.get("status"):
            lines.append(f"LINK {state['status']}")
        return "\n".join(lines)

    def _ensure_window(self, spot: float, ladder: list[dict]) -> bool:
        """Keep the strike window fixed; recentre only when price leaves its middle.

        Returns True when the window was (re)set, so the caller can reset the
        scroll position once. Normal ticks never move the window.
        """
        if self._step is None:
            strikes = sorted({b["strike"] for b in ladder})
            diffs = [b - a for a, b in zip(strikes, strikes[1:]) if b - a > 0]
            if diffs:
                diffs.sort()
                self._step = round(diffs[len(diffs) // 2], 4) or 1.0
            elif not strikes:
                return False
            else:
                self._step = 1.0
        step = self._step
        needs = (self._win_center is None or self._win_span != self.span
                 or abs(spot - self._win_center) > self.span / 2)
        if not needs:
            return False
        self._win_center = round(spot / step) * step
        self._win_span = self.span
        self._win_lo = self._win_center - self.span
        self._win_hi = self._win_center + self.span
        return True

    def _draw_head(self, width: int, columns: list[tuple[str, float, str]],
                   row_h: float) -> None:
        self.head.configure(height=row_h + 6)
        for name, x, text in columns:
            item = self._head_items.get(name)
            anchor = "w" if name == "strike" else "e"
            if item is None:
                item = self.head.create_text(x, (row_h + 6) / 2, text=text,
                                             anchor=anchor, fill=FG_LABEL,
                                             font=self.mono_small)
                self._head_items[name] = item
            else:
                self.head.coords(item, x, (row_h + 6) / 2)
                self.head.itemconfigure(item, text=text, anchor=anchor)

    def _draw_ladder(self) -> None:
        c = self.canvas
        state = self._last
        if not state:
            return
        ladder = [{"strike": s, "total": v} for s, v in self._changes.current.items()]
        spot = state.get("price")
        if not _finite(spot):
            return
        window_moved = self._ensure_window(spot, ladder)
        lo, hi, step = self._win_lo, self._win_hi, self._step or 1.0
        rows = sorted([b for b in ladder if lo <= b["strike"] <= hi],
                      key=lambda b: b["strike"], reverse=True)
        visible = {b["strike"] for b in rows}
        for strike in set(self._ladder_items) - visible:
            for item in self._ladder_items.pop(strike).values():
                c.delete(item)
                self._item_cache.pop(item, None)

        # Columns are measured to their content with a full space of padding,
        # so a wide value (e.g. -3,066.4M) or a long tag can never overlap the
        # neighbouring column or clip against the left edge.
        label_w = max(84, self.mono.measure("0000.0") + 22)
        value_w = max(116, self.mono.measure("-99,999.9M") + 26)
        split_w = max(132, self.mono_small.measure("+99,999/-99,999") + 26)
        delta_w = max(124, self.mono_small.measure("▼ -9,999.9M") + 26)
        tag_w = max(150, self.mono_small.measure("◄ SPOT (-0.99)") + 34)
        five_w = max(124, self.mono_small.measure("▼ -9,999.9M") + 26)
        base = label_w + value_w + split_w + 2 * delta_w
        x0 = base + five_w
        width = max(c.winfo_width(), x0 + tag_w + 90)
        # Keep the canvas at least as wide as its content so no horizontal
        # scrolling is ever needed; fill="both" stretches it further.
        if self.canvas.winfo_reqwidth() != width:
            self.canvas.configure(width=width)
        row_h = self.font_size + 10
        nslots = int(round((hi - lo) / step)) + 1
        total_h = row_h * nslots + 12
        # The scroll region only changes with the window or the canvas width.
        # Restore the viewport after a width change; a recentre goes to the top.
        view = c.yview()
        region = (0, 0, width, total_h)
        if getattr(self, "_scrollregion", None) != region:
            c.configure(scrollregion=region)
            self._scrollregion = region
            if window_moved or not view:
                c.yview_moveto(0)
            elif view:
                c.yview_moveto(view[0])
        self.head.configure(width=width)
        self._draw_head(width, [
            ("strike", 8, "STRIKE"),
            ("value", label_w + value_w - 8, "GEX"),
            ("split", label_w + value_w + split_w - 8, "CALL/PUT"),
            ("delta", label_w + value_w + split_w + delta_w - 8, "Δ UPDATE"),
            ("minute", base - 8, "Δ 30m"),
            ("five", x0 - 8, "Δ 5m · TAG"),
        ], row_h)
        if not ladder:
            message = ("Waiting for GEXfocus strike map. Stream values can arrive first.\n"
                       "Watch fetches the ladder separately; this window updates automatically.")
            if state.get("available") is False:
                message = f"GEX unavailable: {state.get('status') or 'waiting for watch'}"
        else:
            message = "No strikes within the displayed price range. Widen with ]."
        self._put_item(self._message_items, "status", "text", (12, row_h + 16),
                       text=message, anchor="nw", fill=YELLOW, font=self.mono_small,
                       width=width - 24, state="hidden" if rows else "normal")
        bar_area = max(80, width - x0 - tag_w)
        scale = max((abs(b.get("total") or 0) for b in rows), default=1.0) or 1.0

        pos = [b for b in ladder if (b.get("total") or 0) > 0]
        neg = [b for b in ladder if (b.get("total") or 0) < 0]
        magnet = max(pos, key=lambda b: b["total"])["strike"] if pos else None
        slope = min(neg, key=lambda b: b["total"])["strike"] if neg else None

        # Highlight the strike nearest to spot. The vendor only publishes
        # integer strikes, so an exact-proximity test leaves the marker
        # invisible whenever price sits mid-strike.
        nearest = min((b.get("strike") or 0 for b in rows),
                      key=lambda s: abs(s - spot), default=None)

        # Price/volume levels landing on the ladder, via confluence. Tolerant of
        # a missing profile — no file simply means no volume markers.
        marks: dict[float, list[str]] = {}
        try:
            from src.engine.confluence import annotate, levels_from_vp, strike_marks

            if self._vp:
                annotated = annotate(levels_from_vp(self._vp), ladder)
                marks = strike_marks(annotated)
        except Exception:
            marks = {}

        for b in rows:
            strike, total = b["strike"], b["total"]
            # Position comes from the strike, not from the row's index, so a row
            # never moves because another strike appeared or left.
            slot = round((hi - strike) / step)
            y = 6 + slot * row_h
            center = y + row_h / 2 - 2
            color = GAMMA_POS if total > 0 else GAMMA_NEG if total < 0 else FG_DIM
            items = self._ladder_items.setdefault(strike, {})
            is_spot = strike == nearest
            self._put_item(items, "background", "rectangle",
                           (0, y - 2, width, y + row_h - 4),
                           fill="#2d3b4a" if is_spot else BG, outline="")
            self._put_item(items, "strike", "text", (8, center), anchor="w",
                           text=f"{strike:,.1f}", fill=WHITE, font=self.mono)
            self._put_item(items, "value", "text", (label_w + value_w - 8, center),
                           anchor="e", text=f"{total / 1e6:+,.1f}M", fill=color, font=self.mono)

            # Vendor signed call/put components, not observed dealer hedge trades.
            calls, puts = self._changes.parts.get(strike, (None, None))
            if _finite(calls) or _finite(puts):
                c_txt = f"{calls / 1e6:+,.0f}" if _finite(calls) else "—"
                p_txt = f"{puts / 1e6:+,.0f}" if _finite(puts) else "—"
                split_text = f"{c_txt}/{p_txt}"
            else:
                split_text = "—"
            self._put_item(items, "split", "text",
                           (label_w + value_w + split_w - 8, center),
                           anchor="e", text=split_text, fill=FG_DIM,
                           font=self.mono_small)
            for name, x, changes in (("delta", label_w + value_w + split_w + delta_w - 8,
                                      self._changes.deltas),
                                     ("minute", base - 8, self._changes.change30),
                                     ("five", x0 - 8, self._changes.change5)):
                d = changes.get(strike)
                # Cyan/yellow encode numerical change independently of the
                # purple/blue GEX sign. Neither is a buy/sell instruction.
                dcol = CYAN if d is not None and d > 0 else (
                    YELLOW if d is not None and d < 0 else FG_DIM)
                self._put_item(items, name, "text", (x, center), anchor="e",
                               text=_format_change(d), fill=dcol, font=self.mono_small)
            bar_len = int(abs(total) / scale * bar_area)
            self._put_item(items, "bar", "rectangle",
                           (x0, y + 2, x0 + bar_len, y + row_h - 6), fill=color, outline="")

            tag = ""
            if is_spot:
                off = spot - strike
                tag = f"◄ SPOT ({off:+.2f})"
            elif strike == magnet:
                tag = "[MAX +GEX]"
            elif strike == slope:
                tag = "[MAX −GEX]"
            vp_labels = marks.get(strike)
            if vp_labels:
                tag = (tag + " " if tag else "") + "·" + "/".join(vp_labels)
            level_state = self._tags.get(strike, "-")
            if level_state != "-":
                tag = (tag + " " if tag else "") + level_state
            self._put_item(items, "tag", "text", (x0 + bar_len + 10, center),
                           anchor="w", text=tag,
                           fill=YELLOW if (is_spot or vp_labels or level_state != "-")
                           else FG_DIM, font=self.mono_small)

    # ── read panel ───────────────────────────────────────────────────────
    @staticmethod
    def _strength_tag(value: float) -> str:
        """Label a gamma level by magnitude.

        Below ~500M a strike is noise and should not be traded as a level;
        500M-1bn is moderate; above 1bn is a real wall or floor.
        """
        v = abs(value)
        if v >= 1e9:
            return "  [strong]"
        if v >= 500e6:
            return "  [moderate]"
        return "  [weak]"

    def _magnitudes(self, state: dict) -> dict:
        """Current levels plus the same persistent changes the ladder displays."""
        out = {"magnet": 0.0, "slope": 0.0,
               "magnet_delta": None, "slope_delta": None}
        ladder = state.get("ladder") or []
        pos = [b for b in ladder if (b.get("total") or 0) > 0]
        neg = [b for b in ladder if (b.get("total") or 0) < 0]
        if pos:
            top = max(pos, key=lambda b: b["total"])
            out["magnet"] = top["total"]
            out["magnet_delta"] = self._changes.deltas.get(top["strike"])
        if neg:
            bot = min(neg, key=lambda b: b["total"])
            out["slope"] = bot["total"]
            out["slope_delta"] = self._changes.deltas.get(bot["strike"])
        return out

    def _structure(self, state: dict) -> dict:
        """Structural read for the panel. Recomputed from the displayed ladder."""
        try:
            from src.engine.gex_structure import structural_factors

            gex = {"ladder": [{"strike": s, "total": v}
                              for s, v in self._changes.current.items()],
                   "gex_spot": state.get("price"), "_stale": False}
            factors = structural_factors(gex, atr=None)
            # Feed the same 5-minute baseline the ladder columns use.
            baseline = self._changes.minute_baseline
            if baseline:
                factors.update(structural_factors(
                    gex, atr=None, ladder_prev=baseline[1],
                    drift_seconds=baseline[0]) or {})
            return factors
        except Exception:
            return {}

    def _draw_read(self, state: dict, flip_span: float | None = None) -> None:
        from src.engine.gex_panel import read_lines

        lines = read_lines(state, changes=self._changes.deltas,
                           change5=self._changes.change5, flip_span=flip_span,
                           details=self._show_details)
        self.read.configure(text="\n".join(lines),
                            wraplength=max(240, self.root.winfo_width() - 36),
                            fg=YELLOW if state.get("stale") or state.get("ladder_stale")
                            else FG_DIM)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="QQQ")
    parser.add_argument("--font", type=int, default=11)
    parser.add_argument("--span", type=int, default=10,
                        help="Strike-ladder half-width in points")
    parser.add_argument("--ai", action="store_true",
                        help="Start the AI panel read (needs OPENROUTER_API_KEY)")
    args = parser.parse_args()

    root = tk.Tk()
    GexWindow(root, args.symbol, args.font, args.span, ai=args.ai)
    root.mainloop()


if __name__ == "__main__":
    main()
