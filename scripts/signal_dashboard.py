"""Tkinter desktop dashboard for the live signal feed.

A real window (no terminal): dark theme, resizable, smooth scrolling, and a
configurable font size.  Reads the SAME shared state that `watch` writes, so
there is exactly one GEX connection.

Usage:
    poetry run python scripts/signal_dashboard.py
    poetry run python scripts/signal_dashboard.py --symbol QQQ --font 13
    poetry run python scripts/signal_dashboard.py --source data/gex_signal_audit.jsonl

Data sources, in order of preference:
    1. --source PATH  (a JSONL file of signals, if you keep one)
    2. data/gex_live_{SYMBOL}.json  (written by `watch`, GEX context only)
    3. a live yfinance poll (bars only, no GEX) as a last resort

Keys / controls:
    ↑ ↓ / mouse wheel / PgUp PgDn   scroll signals
    Home / End                      jump to newest / oldest
    +/-                             font size
    r                               refresh now
    q / Esc                         close
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from zoneinfo import ZoneInfo
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import font as tkfont
except ImportError:  # pragma: no cover - tkinter is usually present
    print("tkinter is not available on this Python build. "
          "On Fedora: sudo dnf install python3-tkinter")
    sys.exit(1)

# ── palette (dark) ────────────────────────────────────────────────────────
MARKET_TZ = ZoneInfo("America/New_York")


def _market_now() -> datetime:
    """Current time in the exchange timezone (America/New_York).

    The user is in California but trades the US session, so tool clocks show
    exchange time to match the broker charts.
    """
    return datetime.now(MARKET_TZ)


def recorded_verdict(rec: dict) -> str:
    """Render stored final action, or preserve a legacy setup without rescoring."""
    features = rec.get("features")
    features = features if isinstance(features, dict) else {}
    final = rec.get("final_decision") or features.get("final_decision")
    if isinstance(final, dict) and final.get("verdict"):
        return final["verdict"]
    return rec.get("verdict") or "UNKNOWN"


def research_record(rec: dict) -> bool:
    features = rec.get("features")
    features = features if isinstance(features, dict) else {}
    final = rec.get("final_decision") or features.get("final_decision") or {}
    return (isinstance(final, dict) and final.get("policy") == "momentum_v1"
            and final.get("stream") == "research")


def power_hour_record(rec: dict) -> bool:
    """The specialized last-hour card (never a momentum setup)."""
    return bool(rec.get("power_hour")) or rec.get("type") == "POWER_HOUR"


def late_suppressed(rec: dict) -> bool:
    """After 15:00 ET the only NEW card is the power-hour card.

    Matches `watch`'s feed filter so the window and the terminal agree. The
    record still exists in the log; only its display is withheld.
    """
    if power_hour_record(rec):
        return False
    try:
        from src.config import settings

        if not (settings.signal_power_hour and settings.signal_power_hour_suppress):
            return False
        from src.engine.power_hour import in_window

        stamp = str(rec.get("bar_ts") or rec.get("generated_at") or "")
        return bool(stamp) and in_window(stamp)
    except Exception:
        return False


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
SELECT = "#2d3b4a"

VERDICT_BG = {"TAKE": "#2d5a2d", "CAUTION": "#5a5320", "SKIP": "#5a2d2d"}
SIG_COLOR = {
    "CALL_FADE": GREEN, "PUT_FADE": RED,
    "CALL_BREAKOUT": "#6fa8dc", "PUT_BREAKOUT": YELLOW,
    "POWER_HOUR": "#d9a441",   # amber: a WATCH gauge, not a directional card
}
POWER_BG = {"RELEASE": "#6b2d2d", "WATCH": "#4a3d1a"}
# Three independent cadences. Cards are append-only and must never be rebuilt
# on a timer: each card renders from its own frozen snapshot, so a rebuild is
# pure waste and produces a visible blank flash (the whole list is destroyed
# before being recreated). Only a genuinely new signal may touch the cards.
CLOCK_MS = 1000      # header clock
STATUS_MS = 2000     # price / flip / ndf strip
CARDS_MS = 3000      # poll the log for new signals only

MAX_CARDS = 100
"""Most cards kept in the window at once.

Every card lives inside one tall frame in the canvas. That frame is about
228 px per card, and X11 cannot allocate a window or pixmap taller than
32,767 px. Measured: 143 cards (32,604 px) renders; 144 cards (32,832 px)
raises BadAlloc on CreatePixmap and kills the process. Unbounded growth was
therefore a crash waiting for the log to get big enough.

100 cards is ~22,800 px, well under the limit. The newest cards are kept and
the oldest are dropped; the footer says how many are hidden.
"""


def _load_shared(symbol: str) -> dict | None:
    """Read the shared GEX state watch writes."""
    path = Path("data") / f"gex_live_{symbol.upper()}.json"
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError, OSError):
        return None


def _generate_from_replay(symbol: str, date: str | None = None) -> list[dict]:
    """Run the replay path to produce signals for the window to show.

    Useful for verifying the window renders without waiting for market hours.
    """
    import asyncio

    try:
        from src.runner.watch import _load_today
    except Exception:
        return []

    async def _run():
        return await _load_today(symbol, day=date)

    try:
        _target, signals, _ml, _rl = asyncio.run(_run())
    except Exception:
        return []

    out = []
    for s in signals or []:
        ctx = s.get("ctx") or {}
        # Run the same explain() the live feed uses so the window matches it.
        try:
            from src.runner.watch import explain

            verdict, reasons = explain(s["type"], ctx)
        except Exception:
            verdict, reasons = "?", []

        # Fall back to the score breakdown when reasons are empty.
        if not reasons and ctx.get("score_breakdown"):
            reasons = [[v > 0, f"{k}: {v:+d}"]
                       for k, v in ctx["score_breakdown"].items() if v]

        gex = ctx.get("gex") or {}
        out.append({
            "symbol": symbol.upper(),
            "bar_ts": str(s.get("bar_ts")),
            "type": s.get("type"),
            "price": s.get("price"),
            "verdict": verdict,
            "regime": ctx.get("regime"),
            "tier": ctx.get("tier"),
            "at_level": ctx.get("at_level"),
            "above_vwap": ctx.get("above_vwap"),
            "reasons": [[bool(p), r] for p, r in reasons],
            "baseline_score": ctx.get("baseline_score"),
            "score": ctx.get("score"),
            "adjustment": ctx.get("gex_score_adjustment"),
            "vendor": {"gex_regime": gex.get("gex_regime"),
                       "gex_flip": gex.get("gex_flip"),
                       "ndf": gex.get("ndf")},
        })
    return out[-200:]


def _load_signals(source: str | None, limit: int = 200,
                  today_only: bool = True) -> list[dict]:
    """Read a JSONL signal log.

    By default only today's signals are returned, so a log that accumulates
    across sessions doesn't show stale cards from previous days.
    """
    if not source:
        return []
    path = Path(source)
    if not path.exists():
        return []
    today = _market_now().strftime("%Y-%m-%d")
    out: list[dict] = []
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if today_only:
                    ts = str(rec.get("bar_ts") or rec.get("generated_at") or "")
                    if not ts.startswith(today):
                        continue
                out.append(rec)
    except OSError:
        return []
    return out[-limit:]


class SignalDashboard:
    def __init__(self, root: tk.Tk, symbol: str, font_size: int,
                 source: str | None, replay_date: str | None = None,
                 all_days: bool = False):
        self.root = root
        self.symbol = symbol.upper()
        self.source = source
        self.replay_date = replay_date
        self.all_days = all_days
        from src.config import settings

        self.show_research = settings.signal_show_research
        self.replay_records: list[dict] = []
        self.font_size = max(9, min(28, font_size))

        root.title(f"Signals · {self.symbol}")
        root.configure(bg=BG)
        root.geometry("1000x760")
        root.minsize(720, 480)

        self.mono = tkfont.Font(family="monospace", size=self.font_size)
        self.mono_bold = tkfont.Font(family="monospace", size=self.font_size,
                                     weight="bold")
        self.mono_small = tkfont.Font(family="monospace", size=self.font_size - 1)

        # ── header ──
        self.header = tk.Label(
            root, text="", anchor="w", bg=BG, fg=WHITE, font=self.mono_bold,
            padx=12, pady=8,
        )
        self.header.pack(fill="x")

        # ── status strip ──
        self.status = tk.Label(
            root, text="", anchor="w", bg=BG_PANEL, fg=FG_LABEL,
            font=self.mono_small, padx=12, pady=6,
        )
        self.status.pack(fill="x")

        # ── scrollable signal area ──
        wrap = tk.Frame(root, bg=BG)
        wrap.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0)
        self.scrollbar = tk.Scrollbar(wrap, orient="vertical",
                                      command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.inner = tk.Frame(self.canvas, bg=BG)
        self._win = self.canvas.create_window((0, 0), window=self.inner,
                                              anchor="nw")
        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)

        # ── footer ──
        self.footer = tk.Label(
            root, text="", anchor="w", bg=BG_PANEL, fg=FG_DIM,
            font=self.mono_small, padx=12, pady=6,
        )
        self.footer.pack(fill="x")

        root.bind("<Up>", lambda e: self._scroll(-1))
        root.bind("<Down>", lambda e: self._scroll(1))
        root.bind("<Prior>", lambda e: self._scroll(-5))
        root.bind("<Next>", lambda e: self._scroll(5))
        root.bind("<Home>", lambda e: self.canvas.yview_moveto(0))
        root.bind("<End>", lambda e: self.canvas.yview_moveto(1.0))
        root.bind("<plus>", lambda e: self._bump_font(1))
        root.bind("<equal>", lambda e: self._bump_font(1))
        root.bind("<minus>", lambda e: self._bump_font(-1))
        root.bind("<r>", lambda e: self.refresh())
        root.bind("<q>", lambda e: root.destroy())
        root.bind("<Escape>", lambda e: root.destroy())
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            root.bind_all(seq, self._on_wheel)

        self._seen_keys: set = set()
        # State must exist BEFORE the first render, which populates it. Setting
        # these after refresh() wiped the frame list the render had just built,
        # leaving no anchor for prepending later signals.
        self._card_keys = None
        self._card_frames = []
        self.refresh()
        # Independent cadences: a 1s clock and 2s status strip must not drag
        # the card list into a rebuild. Cards poll separately and only touch
        # the widget tree when a genuinely new signal appears.
        self.root.after(CLOCK_MS, self._tick_clock)
        self.root.after(STATUS_MS, self._tick_status)
        self.root.after(CARDS_MS, self._tick_cards)

    # ── geometry callbacks ───────────────────────────────────────────────
    def _on_inner_configure(self, _e=None) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event) -> None:
        self.canvas.itemconfigure(self._win, width=event.width)

    def _scroll(self, signals: int) -> None:
        # Approximate one "signal" as a fraction of the viewport.
        self.canvas.yview_scroll(signals * 3, "units")

    def _on_wheel(self, event) -> None:
        if getattr(event, "num", None) == 4:
            self.canvas.yview_scroll(-3, "units")
        elif getattr(event, "num", None) == 5:
            self.canvas.yview_scroll(3, "units")
        else:
            self.canvas.yview_scroll(-1 * int(event.delta / 40), "units")

    def _bump_font(self, delta: int) -> None:
        self.font_size = max(9, min(28, self.font_size + delta))
        self.mono.configure(size=self.font_size)
        self.mono_bold.configure(size=self.font_size)
        self.mono_small.configure(size=self.font_size - 1)
        # Fonts are baked into the labels, so this is the one case that needs
        # a full rebuild. It is a user action, not a timer.
        self.refresh()

    # ── rendering ────────────────────────────────────────────────────────
    def refresh(self) -> None:
        """Full render. Called once at startup and on manual refresh / font
        change. Routine updates use the three independent timers instead."""
        state = _load_shared(self.symbol)
        self._tick_header_once()
        self._render_status(state)

        # Rebuild the scrollable cards
        self._reset_cards()
        for child in self.inner.winfo_children():
            child.destroy()

        # A live subclass may inject records directly.
        records = getattr(self, "_records_override", None)
        if records is None:
            records = _load_signals(self.source, today_only=not self.all_days)
            if not records and self.replay_date is not None:
                if not self.replay_records:
                    self.replay_records = _generate_from_replay(
                        self.symbol, self.replay_date)
                records = self.replay_records
        if not records:
            today = _market_now().strftime("%a %b %d")
            scope = "today" if not self.all_days else "any day"
            tk.Label(
                self.inner,
                text=(
                    f"  No signals for {self.symbol} ({scope}) — {today}.\n\n"
                    f"  Reading signal log:  {self.source or '(none)'}\n"
                    f"  Reading GEX state:   data/gex_live_{self.symbol}.json\n\n"
                    "  Signals are written by `watch` when the detector fires.\n"
                    f"  Run:  python -m src.runner.main watch --symbol "
                    f"{self.symbol}\n\n"
                    "  If watch is already running and the market is quiet,\n"
                    "  there may simply be no signals yet."
                ),
                bg=BG, fg=FG_DIM, font=self.mono_small, justify="left",
                anchor="w", padx=12, pady=16,
            ).pack(fill="x")
        else:
            self._render_cards(records)
            self._note_card_count()
        if not records:
            self.footer.configure(
                text="  ↑↓ scroll · +/- font · r refresh · q quit")

    # ── incremental card management ──────────────────────────────────────
    def _signal_key(self, rec: dict) -> tuple:
        """Identity of a signal.

        The log can contain duplicates (the detector re-audits a bar on
        several polls), so the key is the bar plus the signal type — the same
        key the live path uses.
        """
        return (str(rec.get("bar_ts")), rec.get("type"))

    def _render_cards(self, records: list[dict]) -> None:
        """Render cards once, then only append new ones.

        Cards are ordered by BAR time, not by write time. A signal for an old
        bar can be written late (the detector re-derives the whole session on
        every poll), so log order is NOT bar order — without this sort the top
        card can be an hours-old premarket signal that happened to be written
        last. Sorting here covers every caller.

        `records` is treated as oldest-first below. Cards are packed
        newest-first, so a new signal is prepended by packing it before the
        existing card list with side="top".
        """
        # Order by BAR time (string sort works for ISO "YYYY-MM-DD HH:MM:SS"),
        # never by write order. The top card must always be the latest signal.
        records = sorted(
            (r for r in records
             if (self.show_research or not research_record(r))
             and not late_suppressed(r)),
            key=lambda r: str(r.get("bar_ts") or r.get("generated_at") or ""))
        # New cards carry source clocks and risk references and can be taller
        # than legacy cards. Budget their height before allocating the inner
        # X11 window, especially at large font sizes.
        momentum_cards = any((r.get("final_decision") or
                              (r.get("features") or {}).get("final_decision") or
                              {}).get("policy") == "momentum_v1" for r in records)
        card_limit = (max(1, min(MAX_CARDS, 28000 //
                                (self.mono_small.metrics("linespace") * 28 + 80)))
                      if momentum_cards else MAX_CARDS)

        # NOTE: _reset_cards() sets _card_keys to None; _card_frames is always
        # a list. Checking the wrong attribute here left the frame list empty,
        # so the prepend anchor never existed.
        seen = getattr(self, "_card_keys", None)
        if seen is None:
            # First render: build the newest MAX_CARDS, newest at the top. Every
            # signal is still recorded in _card_keys so a later poll cannot
            # resurrect one that was left out of the window.
            self._card_keys = set()
            self._card_frames = []
            for rec in reversed(records):
                key = self._signal_key(rec)
                if key in self._card_keys:
                    continue
                self._card_keys.add(key)
                if len(self._card_frames) < card_limit:
                    self._card_frames.append(self._build_card(rec))
            self._note_card_count()
            return

        new = []
        for rec in records:
            key = self._signal_key(rec)
            if key in self._card_keys:
                continue
            self._card_keys.add(key)
            new.append(rec)

        # Prepend: newest signal at the top. `pack_configure(before=...)` was
        # unreliable once the window had scrolled, so re-pack explicitly with
        # side="top" and keep the frame list in the same order as the screen.
        for rec in new:
            card = self._build_card(rec)
            if self._card_frames:
                card.pack_forget()
                card.pack(fill="x", padx=10, pady=(6, 0),
                          before=self._card_frames[0])
            self._card_frames.insert(0, card)

        # Keep the window bounded through a long session: drop the OLDEST
        # cards. Their keys stay in _card_keys, so they are not re-added.
        while len(self._card_frames) > card_limit:
            self._card_frames.pop().destroy()
        if new:
            self._note_card_count()

    def _note_card_count(self) -> None:
        """Footer shows how many signals exist versus how many are on screen."""
        total = len(self._card_keys or ())
        shown = len(self._card_frames)
        hidden = max(0, total - shown)
        note = f"  ·  showing newest {shown} of {total}" if hidden else ""
        self.footer.configure(
            text=f"  ↑↓ scroll · +/- font · r refresh · q quit{note}")

    def _reset_cards(self) -> None:
        """Force a full rebuild (font change, reload, manual refresh)."""
        self._card_keys = None
        self._card_frames = []

    def _tick_header_once(self) -> None:
        now = _market_now().strftime("%H:%M:%S")
        today = _market_now().strftime("%a %b %d")
        scope = "all days" if self.all_days else "today"
        self.header.configure(
            text=f"  SIGNALS · {self.symbol}      {today} ({scope})      {now} ET")

    def _tick_clock(self) -> None:
        """Update only the timestamp. Cheap: one label configure, no rebuild."""
        try:
            now = _market_now().strftime("%H:%M:%S")
            today = _market_now().strftime("%a %b %d")
            scope = "all days" if self.all_days else "today"
            self.header.configure(
                text=f"  SIGNALS · {self.symbol}      {today} ({scope})      {now} ET")
        except Exception:
            pass
        self.root.after(CLOCK_MS, self._tick_clock)

    def _tick_status(self) -> None:
        """Refresh the price/flip/NDF strip only."""
        try:
            self._render_status(_load_shared(self.symbol))
        except Exception:
            pass
        self.root.after(STATUS_MS, self._tick_status)

    def _tick_cards(self) -> None:
        """Poll for new signals. Does nothing when there are none."""
        try:
            records = getattr(self, "_records_override", None)
            if records is None:
                records = _load_signals(self.source,
                                        today_only=not self.all_days)
            if records:
                self._render_cards(records)
        except Exception:
            pass
        self.root.after(CARDS_MS, self._tick_cards)

    def _render_status(self, state: dict | None) -> None:
        """The one-line GEX strip under the header."""
        if state:
            price = state.get("price")
            price_s = f"{price:.2f}" if isinstance(price, (int, float)) else "—"
            bits = [
                f"PRICE {price_s}",
                f"regime {state.get('regime', '?')}",
                f"flip {state.get('flip') or '—'}",
                f"ndf {state.get('ndf', 0) / 1e6:+.0f}M"
                if state.get("ndf") is not None else "ndf —",
                f"gex {state.get('net_gex', 0):+.2f}bn"
                if state.get("net_gex") is not None else "gex —",
                f"{state.get('provider', '—')}",
            ]
            self.status.configure(text="   ".join(bits))
        else:
            self.status.configure(
                text=f"no shared state for {self.symbol} — run: "
                     f"watch --symbol {self.symbol} --tui")

    def _build_power_hour_card(self, rec: dict) -> tk.Frame:
        """The specialized last-hour pin/vacuum card — a WATCH gauge, never a TAKE."""
        power = rec.get("power_hour") or {}
        geo = power.get("geometry") or {}
        final = rec.get("final_decision") or {}
        verdict = final.get("verdict") or rec.get("verdict") or "WATCH"
        direction = str(power.get("direction") or geo.get("direction") or "").upper()
        phase = power.get("phase") or "?"
        raw_ts = str(rec.get("bar_ts") or "")
        ts = (raw_ts.split("T", 1)[1][:5] if "T" in raw_ts
              else raw_ts[11:16] if len(raw_ts) >= 16 else "--:--")
        price = rec.get("price")

        outer = tk.Frame(self.inner, bg=BG_PANEL)
        outer.pack(fill="x", padx=10, pady=(6, 0))

        head = tk.Frame(outer, bg=BG_PANEL)
        head.pack(fill="x", padx=8, pady=(6, 2))
        tk.Label(head, text=ts, bg=BG_PANEL, fg=WHITE,
                 font=self.mono_bold).pack(side="left")
        tk.Label(head, text="  POWER HOUR", bg=BG_PANEL,
                 fg=SIG_COLOR["POWER_HOUR"],
                 font=self.mono_bold).pack(side="left")
        tk.Label(head, text=f"  {verdict}", bg=POWER_BG.get(verdict, BG_PANEL),
                 fg=WHITE, font=self.mono_bold, padx=8).pack(side="left")
        tk.Label(head, text=f"  {direction} · {phase}" if direction else f"  {phase}",
                 bg=BG_PANEL, fg=FG_DIM, font=self.mono_small).pack(side="left")
        if isinstance(price, int | float):
            tk.Label(head, text=f"  @ {price:.2f}", bg=BG_PANEL, fg=FG,
                     font=self.mono).pack(side="left")

        summary = power.get("summary") or rec.get("entry_reason") or ""
        if summary:
            tk.Label(outer, text=f"  {summary}", bg=BG_PANEL, fg=FG,
                     font=self.mono_small, anchor="w", justify="left",
                     wraplength=900).pack(fill="x", padx=8)

        def num(v):
            return f"{v:+.1f}" if isinstance(v, int | float) else "—"

        bits = []
        if geo.get("pin") is not None:
            bits.append(f"pin {geo['pin']:.0f} ({num(geo.get('pin_bn'))}bn)")
        if geo.get("pin_lo") is not None and geo.get("pin_hi") is not None:
            bits.append(f"block {geo['pin_lo']:.0f}-{geo['pin_hi']:.0f}")
        if geo.get("target") is not None:
            bits.append(f"target {geo.get('target_kind') or 'ref'} {geo['target']:.2f}")
        if geo.get("release_points") is not None:
            bits.append(f"release {geo['release_points']:.1f}pts")
        if geo.get("support_bn") is not None:
            bits.append(f"gap {num(geo.get('support_bn'))}bn")
        if geo.get("wall_bn") is not None:
            bits.append(f"wall {num(geo.get('wall_bn'))}bn")
        if power.get("pin_delta_pct") is not None:
            bits.append(f"pin \u0394 {power['pin_delta_pct'] * 100:+.0f}%")
        tk.Label(outer, text="  " + "  ·  ".join(bits), bg=BG_PANEL, fg=FG_DIM,
                 font=self.mono_small, anchor="w", justify="left",
                 wraplength=900).pack(fill="x", padx=8)

        for reason in (power.get("reasons") or [])[:6]:
            tk.Label(outer, text=f"  · {reason}", bg=BG_PANEL, fg=FG,
                     font=self.mono_small, anchor="w", justify="left",
                     wraplength=900).pack(fill="x", padx=8)

        tk.Label(outer,
                 text="  WATCH gauge — last-hour pin/vacuum geometry, not a "
                      "TAKE/SKIP and not validated. You set entry, stop and exit.",
                 bg=BG_PANEL, fg=FG_DIM, font=self.mono_small, anchor="w",
                 justify="left", wraplength=900).pack(fill="x", padx=8, pady=(0, 6))
        return outer

    def _build_card(self, rec: dict) -> None:
        if power_hour_record(rec):
            return self._build_power_hour_card(rec)
        stype = rec.get("type", "?")
        feature_snapshot = rec.get("features")
        features = feature_snapshot if isinstance(feature_snapshot, dict) else {}
        final = rec.get("final_decision") or features.get("final_decision")
        final = final if isinstance(final, dict) else {}
        momentum = final.get("policy") == "momentum_v1"
        # Freeze the recorded action. Never infer TAKE merely from a score or
        # reclassify a legacy card under today's rules.
        verdict = recorded_verdict(rec)
        raw_ts = str(rec.get("bar_ts") or "")
        # Accept "YYYY-MM-DDTHH:MM:SS", "... HH:MM:SS+00:00", or "... HH:MM"
        ts = "--:--"
        if "T" in raw_ts:
            ts = raw_ts.split("T", 1)[1][:5]
        elif " " in raw_ts:
            ts = raw_ts.split(" ", 1)[1][:5]
        elif len(raw_ts) >= 5:
            ts = raw_ts[-8:-3] if len(raw_ts) >= 8 else raw_ts[:5]
        price = rec.get("price")
        score = rec.get("score")
        baseline = rec.get("baseline_score")
        adj = rec.get("adjustment") or 0
        regime = rec.get("regime") or rec.get("vendor", {}).get("gex_regime", "?")

        outer = tk.Frame(self.inner, bg=BG_PANEL)
        outer.pack(fill="x", padx=10, pady=(6, 0))

        # header row
        head = tk.Frame(outer, bg=BG_PANEL)
        head.pack(fill="x", padx=8, pady=(6, 2))

        tk.Label(head, text=ts or "--:--", bg=BG_PANEL, fg=WHITE,
                 font=self.mono_bold).pack(side="left")
        tk.Label(head, text=f"  {stype}", bg=BG_PANEL,
                 fg=SIG_COLOR.get(stype, FG), font=self.mono_bold).pack(side="left")
        tk.Label(head, text=f"  @ {price:.2f}" if isinstance(price, (int, float))
                 else "  @ —", bg=BG_PANEL, fg=FG, font=self.mono).pack(side="left")
        tk.Label(head, text=f"  {verdict}", bg=VERDICT_BG.get(verdict, BG_PANEL),
                 fg=WHITE, font=self.mono_bold, padx=8).pack(side="left")
        score_txt = (f"  {baseline}→{score}" if adj else f"  {score}")
        score_label = (f"{score_txt} legacy points · tier {rec.get('tier', '?')} · UNVALIDATED"
                       if momentum else
                       f"{score_txt} setup points · tier {rec.get('tier', '?')}")
        tk.Label(head, text=score_label, bg=BG_PANEL, fg=FG_DIM,
                 font=self.mono).pack(side="left")

        # ── "took it" button — records the HUMAN decision, not the machine's.
        # The durable edge is in selection (which setups you take vs skip), so
        # this marks the taken ones for later comparison against the skipped.
        try:
            from src.journal.taken import is_taken, record_taken

            state = {"taken": is_taken(rec)}
            btn = tk.Button(
                head,
                text=("✓ TAKEN" if state["taken"] else "✓ took it"),
                bg=("#2d5a2d" if state["taken"] else BG_PANEL),
                fg=(WHITE if state["taken"] else FG_DIM),
                activebackground="#2d5a2d", activeforeground=WHITE,
                font=self.mono_small, bd=0, padx=8, cursor="hand2",
                highlightthickness=0)

            def _on_take(_e=None, r=rec, b=btn, s=state):
                if s["taken"]:
                    return
                try:
                    record_taken(r)
                    s["taken"] = True
                    b.configure(text="✓ TAKEN", bg="#2d5a2d", fg=WHITE)
                except Exception:
                    pass

            btn.bind("<Button-1>", _on_take)
            btn.pack(side="right", padx=(6, 0))
        except Exception:
            pass

        # meta row — regime PLUS the profile A/B, folded into ONE label. A
        # separate label per card doubled the widget count and exhausted the X
        # server (BadAlloc) once the log had 200+ signals.
        sp = rec.get("scoring_profile") or "baseline"
        sb = rec.get("score_baseline_profile")
        se = rec.get("score_experimental_profile")
        ab = ""
        if sb is not None or se is not None:
            vb = rec.get("verdict_baseline") or "?"
            ve = rec.get("verdict_experimental") or "?"
            ab = (f"   ·   {sp}  base {sb}/{vb} vs exp {se}/{ve}"
                   + (" ⟵ flips" if vb != ve else ""))
        if final:
            ab += (f"\n  setup {final.get('setup_verdict', '?')} · "
                   f"ENTRY {final.get('entry_decision', '?')} · {final.get('reason', '')}")
        else:
            ab += "\n  legacy setup verdict — final entry action was not recorded"
        feature_snapshot = rec.get("features")
        candidate = rec.get("price_gamma_candidate") or (
            feature_snapshot.get("price_gamma_candidate") if isinstance(feature_snapshot, dict) else None)
        if isinstance(candidate, dict):
            reasons = candidate.get("reasons") or []
            reason = str(reasons[0]).replace("_", " ") if reasons else ""
            ab += f"\n  price+GEX SHADOW {candidate.get('verdict', '?')} · {reason}"
        if momentum:
            ab = (f"\n  momentum_v1 · {final.get('stream', 'main')} · "
                  f"ENTRY {final.get('entry_decision', '?')} · {final.get('reason', '')}")
        meta = tk.Label(outer, text=f"  regime {regime}{ab}",
                        bg=BG_PANEL, fg=FG_DIM, font=self.mono_small,
                        anchor="w", justify="left", wraplength=900)
        meta.pack(fill="x", padx=8)

        # factor rows (+/-)
        reasons = rec.get("reasons") or []
        if not reasons and rec.get("breakdown"):
            for k, v in rec["breakdown"].items():
                if v:
                    reasons.append([v > 0, f"{k}: {v:+d}"])
        for item in reasons[:8]:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                pos, text = item
            else:
                pos, text = True, str(item)
            row = tk.Frame(outer, bg=BG_PANEL)
            row.pack(fill="x", padx=8)
            tk.Label(row, text="+" if pos else "−",
                     bg=BG_PANEL, fg=GREEN if pos else RED,
                     font=self.mono_bold, width=2, anchor="w").pack(side="left")
            tk.Label(row, text=text, bg=BG_PANEL, fg=FG,
                     font=self.mono_small, anchor="w", justify="left",
                     wraplength=900).pack(side="left", fill="x")

        # ── GEX provenance ───────────────────────────────────────────────
        # Say plainly HOW gamma influenced the score, and which snapshot the
        # gamma lines above describe. A re-derived signal is re-rendered from
        # its stored snapshot, never from live state.
        #
        # A net adjustment of 0 does NOT mean "no GEX influence": the factors
        # can be present and cancel (e.g. +5 flow −8 flip +8 magnet −5 wall).
        # Labelling that "produced without GEX influence" was misleading, so
        # both cases now list the contributing factors.
        snap = rec.get("gex_context") or {}
        breakdown = rec.get("breakdown") or {}
        gex_factors = {k: v for k, v in breakdown.items()
                       if k.startswith("gex_") and v}
        factor_txt = ", ".join(f"{k.replace('gex_', '')} {v:+d}"
                               for k, v in gex_factors.items())
        if adj:
            provenance = f"gex: NET {adj:+d}"
            colour = CYAN
        elif gex_factors:
            provenance = "gex: NET 0 — factors present but cancelled"
            colour = FG_DIM
        else:
            provenance = "gex: none — no gamma factor applied"
            colour = FG_DIM
        if factor_txt:
            provenance += f" ({factor_txt})"

        detail = ""
        if snap:
            stamp = str(snap.get("as_of") or "")[11:16]
            bits = []
            if snap.get("shape"):
                bits.append(f"shape {snap['shape']}")
            if snap.get("above_bn") is not None:
                bits.append(f"skew {snap['above_bn']:+.1f}bn/"
                            f"{snap['below_bn']:+.1f}bn")
            if stamp:
                bits.append(f"snapshot {stamp}")
            detail = " · ".join(bits)

        if momentum:
            gamma = final.get("gamma_context") or {}
            provenance = ("GEX room gate; legacy score factors do not choose this action"
                          if final.get("gamma_required") else
                          "Price-only; GEX intentionally excluded")
            detail = (f"scope: {gamma.get('scope', 'unknown')} · "
                      "captured snapshot, not live entry validity")
            colour = FG_DIM

        line = f"  {provenance}"
        if detail:
            line += f"  —  {detail}"
        tk.Label(outer, text=line, bg=BG_PANEL, fg=colour,
                 font=self.mono_small, anchor="w", justify="left",
                 wraplength=900).pack(fill="x", padx=8, pady=(0, 6))
        return outer


class LiveSignalDashboard(SignalDashboard):
    """Reads the live detector directly so it matches `watch --tui` exactly.

    Polls the same `_load_today` path the terminal uses, in a background
    thread, and merges results into the visible cards.
    """

    def __init__(self, root: tk.Tk, symbol: str, font_size: int):
        self._live_seen: set = set()
        self._live_records: list[dict] = []
        super().__init__(root, symbol, font_size, source=None, replay_date=None)

    def refresh(self) -> None:
        # Kick a background load, then render whatever we have.
        import threading

        def worker():
            try:
                import asyncio

                from src.runner.watch import _load_today, _snapshot_gex, explain

                _t, signals, _m, _rl = asyncio.run(_load_today(self.symbol, live=True))
                for s in signals or []:
                    key = (str(s.get("bar_ts")), s.get("type"))
                    if key in self._live_seen:
                        continue
                    self._live_seen.add(key)
                    ctx = s.get("ctx") or {}
                    try:
                        verdict, reasons = explain(s["type"], ctx)
                    except Exception:
                        verdict, reasons = "?", []
                    gex = ctx.get("gex") or {}
                    self._live_records.append({
                        "symbol": self.symbol,
                        "bar_ts": str(s.get("bar_ts")),
                        "type": s.get("type"),
                        "price": s.get("price"),
                        "verdict": verdict,
                        "regime": ctx.get("regime"),
                        "final_decision": ctx.get("final_decision"),
                        "entry_decision": ctx.get("entry_decision"),
                        "entry_reason": ctx.get("entry_reason"),
                        "price_gamma_candidate": ctx.get("price_gamma_candidate"),
                        "tier": ctx.get("tier"),
                        "power_hour": ctx.get("power_hour"),
                        "reasons": [[bool(p), r] for p, r in reasons],
                        "baseline_score": ctx.get("baseline_score"),
                        "score": ctx.get("score"),
                        "adjustment": ctx.get("gex_score_adjustment"),
                        "vendor": {"gex_regime": gex.get("gex_regime"),
                                   "gex_flip": gex.get("gex_flip"),
                                   "ndf": gex.get("ndf")},
                        # Same freeze as the audit record, so a live card and
                        # the persisted card show identical provenance.
                        "gex_context": _snapshot_gex(gex),
                    })
                self._live_records[:] = self._live_records[-200:]
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()
        self._records_override = list(self._live_records)
        super().refresh()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="QQQ")
    parser.add_argument("--font", type=int, default=12)
    parser.add_argument("--source", default="data/gex_signal_audit.jsonl",
                        help="JSONL signal log (default: the watch audit log)")
    parser.add_argument("--replay", default=None, metavar="YYYY-MM-DD",
                        help="If no log exists, generate signals from a past "
                             "session so the window has something to render")
    parser.add_argument("--today", action="store_true",
                        help="Replay the most recent session")
    parser.add_argument("--live", action="store_true",
                        help="Poll the live detector directly (same source as "
                             "--tui) instead of reading the JSONL log")
    parser.add_argument("--all-days", action="store_true",
                        help="Show every signal in the log, not just today's")
    args = parser.parse_args()

    replay_date = args.replay
    if args.today and replay_date is None:
        replay_date = _market_now().strftime("%Y-%m-%d")

    root = tk.Tk()
    if args.live:
        LiveSignalDashboard(root, args.symbol, args.font)
    else:
        SignalDashboard(root, args.symbol, args.font, args.source, replay_date,
                        all_days=args.all_days)
    root.mainloop()


if __name__ == "__main__":
    main()
