"""Tkinter live context window — ARCHIVED fallback (see vault/README.md).

The primary window is now the native web window (`context-web`). This Tk
version is kept runnable unchanged as a fallback: `context-tk` /
`make context-win`. Same visual style as the other dashboards.

Reads the same context the terminal panel uses (macro, flow, rotation,
calendar, headlines) and optionally an OpenRouter summary.

The window is built ONCE as a persistent skeleton; refreshes update widget
text/colors in place (no destroy/recreate, no flicker, scroll positions and
sash splits survive naturally). Pane sizes are draggable (dark thin sashes)
and track the window height.

Usage:
    poetry run python scripts/live_context_window.py
    poetry run python scripts/live_context_window.py --symbol SPY --ai
    poetry run python scripts/live_context_window.py --font 12 --interval 300

Controls:
    +/-      font size
    r        refresh now
    q / Esc  close
    READ nav: ◀ ▶ step reads · LIVE follow · time box jumps to the read
              at or before the typed/selected ET time (HH:MM or HH:MM:SS)
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import tkinter as tk
    from tkinter import font as tkfont
    from tkinter import ttk
except ImportError:  # pragma: no cover
    print("tkinter is not available. On Fedora: sudo dnf install python3-tkinter")
    sys.exit(1)

# ── palette (identical to the other windows) ──────────────────────────────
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

REFRESH_MS = 2000
SESSION_5M_BARS = 78  # 09:30-16:00 ET; fixed x-slots keep candle width stable intraday
HL_POOL = 12
MOVE_POOL = 4
MOVE_LINES = 3
SR_POOL = 18
CAL_POOL = 6
# Vertical-stack pane minimum heights (MACRO/CAL, HEADLINES|READ, MOVES,
# S/R|chart). The stack grows to fill a tall window and pins to these when the
# window is short, at which point the outer canvas scrolls.
VPANE_MINS = (150, 220, 100, 220)

# Keep direct script invocation working as well as the module launcher.
# vault/ sits at the same depth as scripts/, so parents[1] is the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class LiveContextWindow:
    def __init__(self, root: tk.Tk, symbol: str, font_size: int,
                 interval: int, use_ai: bool, ai_interval: int = 180):
        self.root = root
        self.symbol = symbol.upper()
        self.font_size = max(9, min(22, font_size))
        self.interval = max(20, interval)
        self.use_ai = use_ai
        self._data: dict | None = None
        self._ai_text: str | None = None
        self._loading = False
        self._cycle = 0
        self._refresh_job = None
        self._closed = False
        from scripts.live_context import (
            gather,
            gather_calendar,
            gather_levels,
            gather_news_context,
            gather_prices,
        )
        from src.data.context_log import append_state, load_ai_reads
        from src.data.context_refresh import ContextRefresh
        from src.data.news_judge import judge_headlines
        from src.data.openrouter import read_model, summarize

        self.ai_model = read_model("context")
        self._controller = ContextRefresh(
            market=lambda: gather(self.symbol),
            headlines=lambda: gather_news_context(self.symbol),
            calendar=gather_calendar, levels=lambda: gather_levels(self.symbol),
            prices=lambda: gather_prices(self.symbol),
            judge=lambda items: asyncio.run(judge_headlines(items, model=self.ai_model)),
            state_sink=lambda payload: append_state(
                {**payload, "symbol": self.symbol, "model": self.ai_model}),
            summarize=(lambda ctx: asyncio.run(summarize(ctx, model=self.ai_model)))
            if use_ai else None, interval=self.interval,
            ai_interval=ai_interval)
        # Restore reads logged by earlier runs so a restart does not lose the
        # day's history (the live read still streams in on the first tick).
        try:
            restored = load_ai_reads(self.symbol)
            if restored:
                self._controller.ai_history = restored
        except Exception:
            pass

        root.title(f"Live Context · {self.symbol}")
        root.configure(bg=BG)
        root.geometry("1280x860")
        root.minsize(980, 620)
        # Layout state: read-history selection (None = follow latest), S/R
        # hysteresis set, sash fractions, inner scroll canvases for wheel routing.
        self._read_sel: str | None = None
        # READ date/time picker state: the selected ET date (a date object, None
        # until reads exist) and the hour/minute spinbox values.
        self._read_day = None
        self._read_hour_var = tk.StringVar(value="09")
        self._read_min_var = tk.StringVar(value="30")
        self._sr_prev: set[float] = set()
        self._inner_canvases: list = []
        self._hl_canvas = None
        self._sr_canvas = None
        self._pair_frac = 0.5
        self._sr_frac = 0.34
        self._pair_w = 0
        self._sr_w = 0
        self._pair_pane = None
        self._sr_pane = None
        self._vpanes = None
        self._chart_canvas = None
        self._chart_sig = None
        self._read_label = None
        self._read_scroll = None
        self._hl_labels: list = []
        self._geom_job = None
        self._last_size = (0, 0)
        self._dragging = False
        self._scrollregion_job = None
        self._sb_jobs: dict = {}
        self._sb_for_canvas: dict = {}
        self._skeleton = False
        self._w: dict = {}
        self._sr_zones: list = []
        root.bind("<Configure>", self._on_root_configure, add="+")

        self.mono = tkfont.Font(family="monospace", size=self.font_size)
        self.mono_bold = tkfont.Font(family="monospace", size=self.font_size,
                                     weight="bold")
        self.mono_small = tkfont.Font(family="monospace", size=self.font_size - 1)

        # Dark combobox for the READ time-jump box (typing/selecting a time
        # must not look like a light native control against this palette).
        style = ttk.Style(root)
        try:
            style.theme_use("clam")
        except tk.TclError:  # pragma: no cover - theme not present
            pass
        style.configure("Read.TCombobox", fieldbackground=BG_PANEL,
                        background=BG_PANEL, foreground=FG, arrowcolor=CYAN,
                        bordercolor=BG, lightcolor=BG, darkcolor=BG)
        style.map("Read.TCombobox",
                  fieldbackground=[("readonly", BG_PANEL), ("!disabled", BG_PANEL)],
                  foreground=[("readonly", FG)])
        for option, value in (("background", BG_PANEL), ("foreground", FG),
                              ("selectBackground", "#3a3a3a"),
                              ("selectForeground", WHITE)):
            root.option_add(f"*TCombobox*Listbox.{option}", value)
        # Dark spinboxes for the READ date/time picker (clam draws native
        # light fields otherwise).
        style.configure("Read.TSpinbox", fieldbackground=BG_PANEL,
                        background="#3a3a3a", foreground=FG, arrowcolor=CYAN,
                        bordercolor=BG, lightcolor=BG, darkcolor=BG,
                        insertcolor=FG, arrowsize=10)
        style.map("Read.TSpinbox",
                  fieldbackground=[("readonly", BG_PANEL), ("!disabled", BG_PANEL)],
                  foreground=[("readonly", FG)],
                  background=[("active", "#555555"), ("pressed", "#555555")])

        # header
        self.header = tk.Label(root, text="", anchor="w", bg=BG, fg=WHITE,
                               font=self.mono_bold, padx=14, pady=8)
        self.header.pack(fill="x")

        # scrollable body
        wrap = tk.Frame(root, bg=BG)
        wrap.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0)
        self.scroll = tk.Scrollbar(wrap, orient="vertical",
                                   command=self._outer_scroll_cmd,
                                   troughcolor=BG, background="#3a3a3a",
                                   activebackground="#555555", relief="flat",
                                   width=10)
        self.canvas.configure(yscrollcommand=self.scroll.set)
        # Auto-hidden: shown only while actively scrolling (see _flash_sb).
        self.canvas.pack(side="left", fill="both", expand=True)
        self._sb_for_canvas[self.canvas] = self.scroll

        self.inner = tk.Frame(self.canvas, bg=BG)
        self._win = self.canvas.create_window((0, 0), window=self.inner,
                                              anchor="nw")
        self.inner.bind("<Configure>", lambda e: self._update_scrollregion())
        self.canvas.bind("<Configure>",
                         lambda e: self.canvas.itemconfigure(self._win,
                                                             width=e.width))

        # footer
        self.footer = tk.Label(root, text="", anchor="w", bg=BG_PANEL,
                               fg=FG_DIM, font=self.mono_small, padx=14, pady=6)
        self.footer.pack(fill="x")

        root.bind("<plus>", lambda e: self._bump_font(1))
        root.bind("<equal>", lambda e: self._bump_font(1))
        root.bind("<minus>", lambda e: self._bump_font(-1))
        root.bind("<r>", lambda e: self._kick(force=True))
        root.bind("<q>", lambda e: root.destroy())
        root.bind("<Escape>", lambda e: root.destroy())
        root.bind("<Destroy>", self._on_destroy, add="+")
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            root.bind_all(seq, self._wheel)

        self._kick(force=True)

    # ── controls ─────────────────────────────────────────────────────────
    def _bump_font(self, d: int) -> None:
        self.font_size = max(9, min(22, self.font_size + d))
        self.mono.configure(size=self.font_size)
        self.mono_bold.configure(size=self.font_size)
        self.mono_small.configure(size=self.font_size - 1)
        self._update_scrollregion()
        self._schedule_geometry()

    def _wheel(self, event) -> None:
        # Route the wheel to the inner pane under the pointer (headlines/SR
        # lists scroll independently); if that pane has nothing to scroll,
        # fall back to scrolling the whole window.
        target = self.canvas
        try:
            w = self.root.winfo_containing(event.x_root, event.y_root)
            while w is not None:
                if w in self._inner_canvases:
                    target = w
                    break
                w = getattr(w, "master", None)
        except Exception:
            pass
        if target is not self.canvas:
            try:
                y0, y1 = target.yview()
                if y0 <= 0.0 and y1 >= 1.0:  # nothing to scroll here
                    target = self.canvas
            except Exception:
                pass
        if getattr(event, "num", None) == 4:
            target.yview_scroll(-3, "units")
        elif getattr(event, "num", None) == 5:
            target.yview_scroll(3, "units")
        else:
            target.yview_scroll(-1 * int(event.delta / 40), "units")
        sb = self._sb_for_canvas.get(target)
        if sb is not None:
            self._flash_sb(sb)

    # ── auto-hiding scrollbars ───────────────────────────────────────────
    def _outer_scroll_cmd(self, *args):
        self.canvas.yview(*args)
        self._flash_sb(self.scroll)

    def _flash_sb(self, sb) -> None:
        """Show a scrollbar while scrolling; hide it 1.2s after activity."""
        try:
            if not sb.winfo_ismapped():
                sb.pack(side="right", fill="y")
            job = self._sb_jobs.get(sb)
            if job is not None:
                self.root.after_cancel(job)
            self._sb_jobs[sb] = self.root.after(1200, self._hide_sb, sb)
        except Exception:
            pass

    def _hide_sb(self, sb) -> None:
        self._sb_jobs.pop(sb, None)
        try:
            sb.pack_forget()
        except Exception:
            pass

    # ── data ─────────────────────────────────────────────────────────────
    def _on_destroy(self, event) -> None:
        if event.widget is self.root:
            self._closed = True
            for job in (self._refresh_job, self._geom_job, self._scrollregion_job):
                if job is not None:
                    try:
                        self.root.after_cancel(job)
                    except Exception:
                        pass
            self._refresh_job = self._geom_job = self._scrollregion_job = None
            for job in self._sb_jobs.values():
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
            self._sb_jobs.clear()
            self._controller.close()

    def _kick(self, force: bool = False) -> None:
        """Harvest independent workers on Tk's thread; maintain exactly one timer."""
        if self._closed:
            return
        if self._refresh_job is not None:
            self.root.after_cancel(self._refresh_job)
        controller = self._controller
        previous = controller.revision
        controller.tick(force=force)
        self._loading = bool(controller.pending)
        self._data = controller.data
        self._ai_text = controller.ai_text
        # In-place updates are cheap, but never touch widgets mid-sash-drag.
        if (force or previous != controller.revision) and not self._dragging:
            self._render()
        self._refresh_job = self.root.after(500, self._kick)

    def _update_scrollregion(self) -> None:
        """Coalesced scrollregion sizing (one idle pass per configure burst)."""
        if self._closed or self._scrollregion_job is not None:
            return
        self._scrollregion_job = self.root.after_idle(self._flush_scrollregion)

    def _flush_scrollregion(self) -> None:
        self._scrollregion_job = None
        if self._closed:
            return
        try:
            self.canvas.update_idletasks()
            content = 0
            for child in self.inner.winfo_children():
                if not child.winfo_ismapped():
                    continue
                bottom = child.winfo_y() + child.winfo_height()
                content = max(content, bottom)
            width = max(1, self.canvas.winfo_width())
            self.canvas.configure(scrollregion=(0, 0, width, max(content + 8, 1)))
        except Exception:
            pass

    # ── responsive geometry / sashes ─────────────────────────────────────
    def _on_root_configure(self, event) -> None:
        if event.widget is not self.root:
            return
        size = (event.width, event.height)
        if size != self._last_size:
            self._last_size = size
            self._schedule_geometry()

    def _schedule_geometry(self) -> None:
        # Trailing debounce: continuous resize/motion events collapse into ONE
        # geometry pass 60ms after the last event (per-event relayout was the
        # drag/resize lag).
        if self._closed:
            return
        if self._geom_job is not None:
            self.root.after_cancel(self._geom_job)
        self._geom_job = self.root.after(60, self._apply_geometry)

    def _capture_sashes(self) -> None:
        for pane, attr in ((self._pair_pane, "_pair_frac"),
                           (self._sr_pane, "_sr_frac")):
            if pane is None:
                continue
            try:
                w = pane.winfo_width()
                if w > 10:
                    x = pane.sash_coord(0)[0]
                    setattr(self, attr, min(0.85, max(0.15, x / w)))
            except Exception:
                pass

    def _sash_press(self, pane):
        def handler(event):
            try:
                self._dragging = bool(pane.identify(event.x, event.y))
            except Exception:
                self._dragging = False
        return handler

    def _sash_release(self, pane, attr):
        def handler(event):
            self._dragging = False
            # Tk's class binding applies the sash move AFTER widget bindings;
            # capture on idle so we read the NEW position, not the old one.
            self.root.after_idle(self._capture_sashes)
            self._schedule_geometry()
        return handler

    def _pane_heights(self) -> tuple[int, int]:
        rh = max(400, self.root.winfo_height())
        return (max(280, min(720, int(rh * 0.40))),
                max(300, min(780, int(rh * 0.42))))

    def _pin_vertical_mins(self) -> None:
        """Place the vertical sashes at the section minimums (no spare room)."""
        v = self._vpanes
        if v is None:
            return
        y = 0
        for i, m in enumerate(VPANE_MINS[:-1]):
            y += m
            try:
                if abs(v.sash_coord(i)[1] - y) > 2:
                    v.sash_place(i, 0, y)
            except Exception:
                pass

    def _apply_geometry(self) -> None:
        """Fit the section stack to the window; place the horizontal sashes.

        Change-only updates: re-setting an unchanged height/sash/wraplength
        still emits Configure events, which fed the relayout loop.
        """
        self._geom_job = None
        if self._closed or not self._skeleton:
            return
        try:
            fw = max(400, self.root.winfo_width() - 30)
            if int(self.footer.cget("wraplength")) != fw:
                self.footer.configure(wraplength=fw)
            # Vertical stack: fill the viewport when it fits, otherwise pin to
            # the pane minimums and let the outer canvas scroll the excess.
            if self._vpanes is not None:
                avail = max(1, self.canvas.winfo_height())
                # Sashes consume a little height too; budget for them so each
                # pane really reaches its minimum in a short window.
                need = sum(VPANE_MINS) + 6 * (len(VPANE_MINS) - 1)
                want = max(avail - 4, need)
                cur = self._vpanes.cget("height")
                cur = int(cur) if str(cur).strip() else -1
                if cur != want:
                    self._vpanes.configure(height=want)
                # When there is no spare height, pin every section to at least
                # its minimum so the outer canvas scrolls instead of squeezing
                # one pane (Tk scales panes proportionally on resize).
                if want <= need + 2:
                    self._pin_vertical_mins()
            for pane, attr, wattr, min_left in (
                    (self._pair_pane, "_pair_frac", "_pair_w", 240),
                    (self._sr_pane, "_sr_frac", "_sr_w", 250)):
                if pane is None:
                    continue
                w = pane.winfo_width()
                if w <= 10:
                    continue
                last = getattr(self, wattr)
                if last and abs(w - last) > 1:
                    # Pane resized: rescale the stored fraction to the new width.
                    x = max(min_left, min(w - min_left,
                                          int(w * getattr(self, attr))))
                    if abs(pane.sash_coord(0)[0] - x) > 2:
                        pane.sash_place(0, x, 0)
                else:
                    # First sight or steady width: adopt whatever is on screen,
                    # so a relayout pass never yanks a sash the user just moved.
                    x = pane.sash_coord(0)[0]
                    setattr(self, attr, min(0.85, max(0.15, x / w)))
                setattr(self, wattr, w)
            if self._pair_pane is not None and self._read_label is not None:
                pw = self._pair_pane.winfo_width()
                if pw > 10:
                    rw = max(220, pw - int(pw * self._pair_frac) - 28)
                    if int(self._read_label.cget("wraplength")) != rw:
                        self._read_label.configure(wraplength=rw)
                    lw = max(220, int(pw * self._pair_frac) - 44)
                    for lbl in self._hl_labels:
                        if int(lbl.cget("wraplength")) != lw:
                            lbl.configure(wraplength=lw)
            self._update_scrollregion()
        except Exception:
            pass

    # ── skeleton (built once) ────────────────────────────────────────────
    def _title(self, parent, text, pad=10):
        bar = tk.Frame(parent, bg=BG)
        bar.pack(fill="x", padx=pad, pady=(10, 0))
        tk.Label(bar, text=text, bg=BG, fg=CYAN, font=self.mono_bold,
                 anchor="w").pack(side="left")
        tk.Frame(bar, bg="#333333", height=1).pack(
            side="left", fill="x", expand=True, padx=(8, 0))
        return bar

    def _scroll_area(self, parent, height: int, bg: str = BG_PANEL):
        wrap = tk.Frame(parent, bg=bg)
        wrap.pack(fill="both", expand=True)
        c = tk.Canvas(wrap, bg=bg, highlightthickness=0, height=height)
        sb = tk.Scrollbar(wrap, orient="vertical",
                          command=lambda *a: (c.yview(*a), self._flash_sb(sb)),
                          troughcolor=BG, background="#3a3a3a",
                          activebackground="#555555", relief="flat", width=10)
        c.configure(yscrollcommand=sb.set)
        c.pack(side="left", fill="both", expand=True)
        self._sb_for_canvas[c] = sb
        inner = tk.Frame(c, bg=bg)
        win = c.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: c.configure(scrollregion=c.bbox("all")))
        c.bind("<Configure>", lambda e: c.itemconfigure(win, width=e.width))
        self._inner_canvases.append(c)
        return c, inner

    def _pane_scroll(self, parent, bg: str = BG_PANEL):
        """Give a vertical pane body that scrolls when the pane is short."""
        wrap = tk.Frame(parent, bg=bg)
        wrap.pack(fill="both", expand=True)
        return self._scroll_area(wrap, 120, bg=bg)

    def _sash_pane(self, parent, height):
        pane = tk.PanedWindow(parent, orient="horizontal", bg="#333333",
                              bd=0, sashwidth=3, sashpad=2, sashrelief="flat",
                              showhandle=False, height=height,
                              opaqueresize=False, sashcursor="sb_h_double_arrow")
        return pane

    def _build_skeleton(self) -> None:
        w = self._w
        pair_h, sr_h = self._pane_heights()
        w["loading"] = tk.Label(self.inner, text="  Loading market context…",
                                bg=BG, fg=FG_DIM, font=self.mono, anchor="w",
                                padx=14, pady=16)

        # Vertical stack of independently resizable sections. When the window
        # is tall the stack fills the viewport (sections share the height, so
        # nothing is pushed below the fold); when it is short the stack pins to
        # the pane minimums and the outer canvas scrolls.
        v = tk.PanedWindow(self.inner, orient="vertical", bg="#333333",
                           bd=0, sashwidth=4, sashpad=1, sashrelief="flat",
                           showhandle=False, opaqueresize=False,
                           sashcursor="sb_v_double_arrow")
        v.pack(fill="x")
        self._vpanes = v
        top = tk.Frame(v, bg=BG)
        mid = tk.Frame(v, bg=BG)
        moves = tk.Frame(v, bg=BG)
        srp = tk.Frame(v, bg=BG)
        v.add(top, stretch="always", minsize=VPANE_MINS[0])
        v.add(mid, stretch="always", minsize=VPANE_MINS[1])
        v.add(moves, stretch="always", minsize=VPANE_MINS[2])
        v.add(srp, stretch="always", minsize=VPANE_MINS[3])
        v.bind("<ButtonPress-1>", self._sash_press(v), add="+")
        v.bind("<ButtonRelease-1>", self._sash_release(v, None), add="+")
        v.bind("<Configure>", lambda e: self._schedule_geometry(), add="+")

        # MACRO | FLOW  (section 1 — scrolls internally when its pane is short)
        _c, top_body = self._pane_scroll(top, bg=BG)
        self._title(top_body, "MACRO · FLOW")
        box = tk.Frame(top_body, bg=BG_PANEL)
        box.pack(fill="x", padx=10)
        row = tk.Frame(box, bg=BG_PANEL)
        row.pack(fill="x")
        left = tk.Frame(row, bg=BG_PANEL)
        left.pack(side="left", fill="y")
        w["macro"] = {}
        for key, label in (("ES", "ES"), ("NQ", "NQ"), ("VIX", "VIX"),
                           ("TNX", "10Y"), ("2Y", "2Y"), ("30Y", "30Y")):
            cell = tk.Frame(left, bg=BG_PANEL)
            tk.Label(cell, text=label, bg=BG_PANEL, fg=FG_DIM,
                     font=self.mono_small).pack(anchor="w")
            val = tk.Label(cell, text="", bg=BG_PANEL, fg=FG,
                           font=self.mono_bold)
            val.pack(anchor="w")
            w["macro"][key] = (cell, val)
        right = tk.Frame(row, bg=BG_PANEL)
        right.pack(side="left", fill="both", expand=True, padx=(16, 0))
        w["flow"] = {}
        for label, key, color in (("IN ", "in", GREEN), ("OUT", "out", RED)):
            line = tk.Frame(right, bg=BG_PANEL)
            line.pack(fill="x", pady=2)
            tk.Label(line, text=label, bg=BG_PANEL, fg=color,
                     font=self.mono_bold).pack(side="left")
            txt = tk.Label(line, text="", bg=BG_PANEL, fg=FG,
                           font=self.mono_small, anchor="w", justify="left",
                           wraplength=560)
            txt.pack(side="left", padx=8, fill="x")
            w["flow"][key] = txt
        w["rot"] = tk.Label(box, text="", bg=BG_PANEL, fg=FG_DIM,
                            font=self.mono_small, anchor="w", justify="left",
                            wraplength=1200, padx=10)
        w["rot"].pack(fill="x", pady=(0, 4))

        # CALENDAR
        self._title(top_body, "CALENDAR")
        box = tk.Frame(top_body, bg=BG_PANEL)
        box.pack(fill="x", padx=10)
        w["cal"] = []
        for _ in range(CAL_POOL):
            line = tk.Frame(box, bg=BG_PANEL)
            when = tk.Label(line, text="", bg=BG_PANEL, fg=FG_DIM,
                            font=self.mono_small)
            when.pack(side="left")
            imp = tk.Label(line, text="", bg=BG_PANEL, fg=YELLOW,
                           font=self.mono_small)
            imp.pack(side="left")
            name = tk.Label(line, text="", bg=BG_PANEL, fg=WHITE,
                            font=self.mono_small)
            name.pack(side="left")
            w["cal"].append((line, when, imp, name))

        # HEADLINES | READ  (section 2 — fills its pane; each side scrolls)
        pane = self._sash_pane(mid, pair_h)
        pane.pack(fill="both", expand=True)
        lp = tk.Frame(pane, bg=BG)
        rp = tk.Frame(pane, bg=BG)
        self._title(lp, "HEADLINES · model-ranked · scroll", pad=0)
        hbox = tk.Frame(lp, bg=BG_PANEL)
        hbox.pack(fill="both", expand=True)
        w["hl_cov"] = tk.Label(hbox, text="", bg=BG_PANEL, fg=FG_DIM,
                               font=self.mono_small, anchor="w", padx=8)
        w["hl_cov"].pack(fill="x")
        c, inner = self._scroll_area(hbox, max(200, pair_h - 64))
        self._hl_canvas = c
        w["hl"] = []
        for _ in range(HL_POOL):
            block = tk.Frame(inner, bg=BG_PANEL)
            meta = tk.Label(block, text="", bg=BG_PANEL, fg=FG_DIM,
                            font=self.mono_small, anchor="w")
            meta.pack(fill="x")
            title = tk.Label(block, text="", bg=BG_PANEL, fg=WHITE,
                             font=self.mono_small, anchor="w", justify="left",
                             wraplength=560)
            title.pack(fill="x")
            why = tk.Label(block, text="", bg=BG_PANEL, fg=FG_DIM,
                           font=self.mono_small, anchor="w", justify="left",
                           wraplength=560)
            w["hl"].append((block, meta, title, why))
            self._hl_labels.extend((title, why))
        # READ pane
        nav = tk.Frame(rp, bg=BG)
        nav.pack(fill="x")
        tk.Label(nav, text="READ", bg=BG, fg=CYAN, font=self.mono_bold,
                 anchor="w").pack(side="left")
        btn = dict(bg=BG_PANEL, fg=FG, activebackground="#3a3a3a",
                   activeforeground=WHITE, relief="flat", font=self.mono_small,
                   padx=6, pady=0, cursor="hand2")
        tk.Button(nav, text="◀", command=lambda: self._step_read(-1),
                  **btn).pack(side="left", padx=(8, 1))
        tk.Button(nav, text="▶", command=lambda: self._step_read(1),
                  **btn).pack(side="left", padx=1)
        tk.Button(nav, text="LIVE", command=self._read_live,
                  **btn).pack(side="left", padx=1)
        w["read_pos"] = tk.Label(nav, text="", bg=BG, fg=FG_DIM,
                                 font=self.mono_small)
        w["read_pos"].pack(side="left", padx=6)
        # Date + time picker sits at the BOTTOM LEFT of the READ panel: step
        # days with ◀ ▶ (the position line above already shows the date), then
        # pick hour and minute in 5-minute steps. GO shows the read at or
        # before that ET time on the selected day.
        pick = tk.Frame(rp, bg=BG)
        pick.pack(side="bottom", fill="x", pady=(4, 0))
        tk.Label(pick, text="at/before ET", bg=BG, fg=FG_DIM,
                 font=self.mono_small).pack(side="left", padx=(0, 6))
        tk.Button(pick, text="◀", command=lambda: self._step_read_day(-1),
                  **btn).pack(side="left")
        tk.Button(pick, text="▶", command=lambda: self._step_read_day(1),
                  **btn).pack(side="left", padx=(2, 8))
        hour = ttk.Spinbox(pick, values=[f"{h:02d}" for h in range(24)], width=3,
                           textvariable=self._read_hour_var, wrap=True,
                           font=self.mono_small, style="Read.TSpinbox")
        hour.pack(side="left")
        tk.Label(pick, text=":", bg=BG, fg=FG, font=self.mono_small).pack(side="left")
        minute = ttk.Spinbox(pick, values=[f"{m:02d}" for m in range(0, 60, 5)],
                             width=3, textvariable=self._read_min_var, wrap=True,
                             font=self.mono_small, style="Read.TSpinbox")
        minute.pack(side="left")
        tk.Button(pick, text="GO", command=self._jump_read_time,
                  **btn).pack(side="left", padx=(6, 0))
        w["read_hour"], w["read_min"] = hour, minute
        hour.bind("<Return>", lambda e: self._jump_read_time())
        minute.bind("<Return>", lambda e: self._jump_read_time())
        w["read_time"] = None
        rbox = tk.Frame(rp, bg=BG_PANEL)
        rbox.pack(fill="both", expand=True)
        self._read_scroll, rinner = self._scroll_area(rbox, max(200, pair_h - 64))
        self._read_label = tk.Label(rinner, text="", bg=BG_PANEL, fg=WHITE,
                                    font=self.mono, anchor="nw", justify="left",
                                    wraplength=560, padx=10, pady=8)
        self._read_label.pack(fill="x", anchor="nw")
        pane.add(lp, stretch="always", minsize=240)
        pane.add(rp, stretch="always", minsize=240)
        pane.bind("<ButtonPress-1>", self._sash_press(pane), add="+")
        pane.bind("<ButtonRelease-1>", self._sash_release(pane, "_pair_frac"),
                  add="+")
        pane.bind("<Configure>", lambda e: self._schedule_geometry(), add="+")
        self._pair_pane = pane

        # MOVES ↔ NEWS  (section 3 — scrolls internally when its pane is short)
        self._title(moves, "MOVES ↔ NEWS · timing coincidence, not causation")
        _mc, box = self._pane_scroll(moves, bg=BG_PANEL)
        w["mv_none"] = tk.Label(box, text="", bg=BG_PANEL, fg=FG_DIM,
                                font=self.mono_small, anchor="w", padx=10,
                                pady=6)
        w["moves"] = []
        for _ in range(MOVE_POOL):
            mblock = tk.Frame(box, bg=BG_PANEL)
            head = tk.Label(mblock, text="", bg=BG_PANEL, fg=FG,
                            font=self.mono_small, anchor="w")
            head.pack(fill="x", padx=10, pady=(4, 1))
            lines = []
            for _ in range(MOVE_LINES):
                line = tk.Frame(mblock, bg=BG_PANEL)
                meta = tk.Label(line, text="", bg=BG_PANEL, fg=FG_DIM,
                                font=self.mono_small)
                meta.pack(side="left")
                title = tk.Label(line, text="", bg=BG_PANEL, fg=WHITE,
                                 font=self.mono_small, anchor="w",
                                 justify="left", wraplength=820)
                title.pack(side="left", fill="x")
                lines.append((line, meta, title))
            none = tk.Label(mblock, text="", bg=BG_PANEL, fg=FG_DIM,
                            font=self.mono_small, anchor="w", padx=10)
            w["moves"].append((mblock, head, lines, none))

        # S/R table | chart  (section 4 — fills its pane; table scrolls)
        self._title(srp, "S/R LEVELS · condensed advisory zones, not predictions")
        box = tk.Frame(srp, bg=BG_PANEL)
        box.pack(fill="both", expand=True, padx=10)
        w["sr_info"] = tk.Label(box, text="", bg=BG_PANEL, fg=FG_DIM,
                                font=self.mono_small, anchor="w", padx=10)
        w["sr_info"].pack(fill="x")
        pane = self._sash_pane(box, sr_h)
        pane.pack(fill="both", expand=True)
        lp = tk.Frame(pane, bg=BG_PANEL)
        rp = tk.Frame(pane, bg=BG_PANEL)
        tk.Label(lp, text=f"{'price':>8} {'kind':<10} {'dist':>7}  source",
                 bg=BG_PANEL, fg=FG_LABEL, font=self.mono_small, anchor="w",
                 padx=8).pack(fill="x")
        c, inner = self._scroll_area(lp, max(220, sr_h - 56))
        self._sr_canvas = c
        w["sr"] = []
        for _ in range(SR_POOL):
            line = tk.Frame(inner, bg=BG_PANEL)
            left_l = tk.Label(line, text="", bg=BG_PANEL, fg=FG,
                              font=self.mono_small)
            left_l.pack(side="left")
            src = tk.Label(line, text="", bg=BG_PANEL, fg=FG_DIM,
                           font=self.mono_small, anchor="w", justify="left",
                           wraplength=210)
            src.pack(side="left", fill="x")
            w["sr"].append((line, left_l, src))
        self._chart_canvas = tk.Canvas(rp, bg=BG, highlightthickness=0,
                                       height=sr_h)
        self._chart_canvas.pack(fill="both", expand=True, padx=(0, 8),
                                pady=(6, 4))
        self._chart_canvas.bind("<Configure>", lambda e: self._draw_chart())
        w["sr_beyond"] = tk.Label(box, text="", bg=BG_PANEL, fg=FG_DIM,
                                  font=self.mono_small, anchor="w", padx=10)
        pane.add(lp, stretch="always", minsize=250)
        pane.add(rp, stretch="always", minsize=320)
        pane.bind("<ButtonPress-1>", self._sash_press(pane), add="+")
        pane.bind("<ButtonRelease-1>", self._sash_release(pane, "_sr_frac"),
                  add="+")
        pane.bind("<Configure>", lambda e: self._schedule_geometry(), add="+")
        self._sr_pane = pane
        self._skeleton = True

    # ── in-place refresh ─────────────────────────────────────────────────
    def _render(self) -> None:
        if not self._skeleton:
            self._build_skeleton()
        self._update_in_place()

    def _update_in_place(self) -> None:
        w = self._w
        data = self._data
        now = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M:%S ET")
        state = (f"news {self.interval}s · AI {self._controller.ai_interval}s"
                 f" · macro {self._controller.periods['market']}s")
        self.header.configure(
            text=f"  LIVE CONTEXT · {self.symbol}      {now}      {state}"
                 f"      {self.ai_model}")
        if not data:
            w["loading"].pack(fill="x")
            self.footer.configure(text="  q quit")
            return
        w["loading"].pack_forget()

        # macro / flow / rotation
        macro = data.get("macro") or {}
        for key, (cell, val) in w["macro"].items():
            if key in macro:
                chg = macro[key].get("chg_pct", 0)
                val.configure(text=f"{chg:+.2f}%",
                              fg=GREEN if chg >= 0 else RED)
                cell.pack(side="left", padx=10, pady=6)
            else:
                cell.pack_forget()
        flow = data.get("flow") or {}
        for key, txt in w["flow"].items():
            rows = flow.get(key) or []
            txt.configure(text="  ".join(f"{n} {v:+.2f}%" for n, v in rows))
        rot = data.get("rotation") or {}
        w["rot"].configure(text=rot.get("note") or "")

        # calendar
        events = data.get("events") or []
        from scripts.live_context import event_when
        for i, (line, when, imp, name) in enumerate(w["cal"]):
            if i < len(events[:CAL_POOL]):
                e = events[i]
                when.configure(text=event_when(e.get("date", ""), e.get("time", "")))
                impact = (e.get("impact") or "").upper()
                imp.configure(text=f" [{impact}]" if impact else "")
                name.configure(text=f" {e.get('name', '')}")
                line.pack(fill="x", padx=10, pady=1)
            else:
                line.pack_forget()

        self._update_headlines(data)
        self._update_read()
        self._update_moves(data)
        self._update_sr(data)

        coverage = data.get("news_status") or {}
        ok = len(coverage.get("successful_sources", []))
        failed = len(coverage.get("failed_sources", {}))
        self.footer.configure(
            text=f"  RSS sources {ok} OK / {failed} failed · polling, not a live wire · "
                 "+/- font · r refresh · q quit",
            wraplength=max(400, self.root.winfo_width() - 30))
        self._update_scrollregion()
        self._schedule_geometry()

    def _update_headlines(self, data: dict) -> None:
        from scripts.live_context import headline_when

        w = self._w
        collected = (data.get("source_fetched_at") or {}).get("headlines")
        when_collected = "not yet collected"
        if collected:
            when_collected = datetime.fromisoformat(collected).astimezone(
                ZoneInfo("America/New_York")).strftime("%H:%M:%S ET")
        failed = (data.get("news_status") or {}).get("failed_sources") or {}
        cov = f"collected {when_collected}"
        if failed:
            cov += " · failed: " + ", ".join(failed)
        w["hl_cov"].configure(text=cov, fg=YELLOW if failed else FG_DIM)
        headlines = data.get("headlines") or []
        for i, (block, meta, title, why) in enumerate(w["hl"]):
            if i >= len(headlines[:HL_POOL]):
                block.pack_forget()
                continue
            h = headlines[i]
            when = headline_when(h.get("published", ""))
            if when == "  :  ":
                when = "time unknown"
            tag = "NEW " if h.get("new_to_feed") else ""
            impact = (h.get("impact") or "").upper()
            affects = "/".join(h.get("affects") or [])
            imp_txt = f" · {impact}→{affects}" if impact else ""
            age = h.get("age_minutes")
            age_txt = f" · {age:.0f}m" if isinstance(age, int | float) else ""
            meta.configure(
                text=f"{tag}{when} ET · {(h.get('source') or '')[:14]}{imp_txt}{age_txt}",
                fg=YELLOW if impact == "HIGH" else FG_DIM)
            title.configure(text=h.get("title") or "")
            if h.get("why"):
                why.configure(text=f"↳ {h['why']}")
                why.pack(fill="x")
            else:
                why.pack_forget()
            block.pack(fill="x", padx=8, pady=(3, 0))

    def _update_read(self) -> None:
        w = self._w
        history = self._controller.ai_history
        self._sync_read_days()
        if not history:
            self._read_label.configure(
                text=("(collecting market/news context for AI…)" if self.use_ai
                      else "AI disabled — launch with --ai"), fg=FG_DIM)
            w["read_pos"].configure(text="")
            return
        idx = len(history) - 1
        if self._read_sel is not None:
            for i, entry in enumerate(history):
                if entry["captured_at"] == self._read_sel:
                    idx = i
                    break
            else:
                self._read_sel = None
        entry = history[idx]
        following = idx == len(history) - 1 and self._read_sel is None
        when = "unknown"
        if entry.get("captured_at"):
            when = datetime.fromisoformat(entry["captured_at"]).astimezone(
                ZoneInfo("America/New_York")).strftime("%a %m-%d %H:%M:%S ET")
        warning = ""
        if not following:
            warning = " · HISTORY (not current)"
        elif self._controller.ai_error:
            warning = " · AI unavailable; previous read retained"
        else:
            pending = self._controller.key() != self._controller.ai_key
            old = bool(entry.get("captured_at") and
                       (datetime.now(UTC) -
                        datetime.fromisoformat(entry["captured_at"])).total_seconds() > 90)
            if pending or old:
                warning = " · updates pending"
        w["read_pos"].configure(text=f"{idx + 1}/{len(history)} · {when}{warning}",
                                fg=YELLOW if warning else FG_DIM)
        self._read_label.configure(text=entry["text"], fg=WHITE)

    def _step_read(self, d: int) -> None:
        history = self._controller.ai_history
        if not history:
            return
        idx = len(history) - 1
        if self._read_sel is not None:
            for i, entry in enumerate(history):
                if entry["captured_at"] == self._read_sel:
                    idx = i
                    break
        idx = max(0, min(len(history) - 1, idx + d))
        self._read_sel = (None if idx == len(history) - 1
                          else history[idx]["captured_at"])
        self._update_read()

    def _read_live(self) -> None:
        self._read_sel = None
        self._update_read()

    def _read_days(self) -> list:
        """Distinct ET dates that have at least one stored read, oldest first."""
        tz = ZoneInfo("America/New_York")
        days = set()
        for entry in self._controller.ai_history:
            ts = entry.get("captured_at")
            if not ts:
                continue
            try:
                days.add(datetime.fromisoformat(ts).astimezone(tz).date())
            except ValueError:
                continue
        return sorted(days)

    def _sync_read_days(self) -> None:
        """Keep the selected day valid; default to the newest day with reads."""
        days = self._read_days()
        if not days:
            self._read_day = None
        elif self._read_day not in days:
            self._read_day = days[-1]

    def _step_read_day(self, d: int) -> None:
        days = self._read_days()
        if not days:
            return
        if self._read_day not in days:
            self._read_day = days[-1]
        idx = days.index(self._read_day) + d
        self._read_day = days[max(0, min(len(days) - 1, idx))]
        self._jump_read_time()

    def _jump_read_time(self) -> None:
        """Show the read at or immediately before the selected day + ET time."""
        history = self._controller.ai_history
        w = self._w
        if not history or "read_hour" not in w:
            return
        self._sync_read_days()
        try:
            hh = int(w["read_hour"].get())
            mm = int(w["read_min"].get())
        except ValueError:
            w["read_pos"].configure(text="pick an hour and minute", fg=YELLOW)
            return
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            w["read_pos"].configure(text="pick an hour and minute", fg=YELLOW)
            return
        day = self._read_day
        if day is None:
            return
        tz = ZoneInfo("America/New_York")
        target = datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
        on_day = []
        for entry in history:
            ts = entry.get("captured_at")
            if not ts:
                continue
            try:
                et = datetime.fromisoformat(ts).astimezone(tz)
            except ValueError:
                continue
            if et.date() == day:
                on_day.append((entry, et))
        if not on_day:
            return
        chosen = None
        for entry, et in on_day:
            if et <= target:
                chosen = entry  # history is oldest-first, so keep the latest <= target
        note = ""
        if chosen is None:
            chosen = on_day[0][0]
            first = on_day[0][1].strftime("%H:%M:%S")
            note = f" · no read before {hh:02d}:{mm:02d}; first is {first}"
        if chosen["captured_at"] == history[-1]["captured_at"] and note == "":
            self._read_live()
        else:
            self._read_sel = chosen["captured_at"]
            self._update_read()
        if note:
            w["read_pos"].configure(fg=YELLOW, text=w["read_pos"].cget("text") + note)

    def _update_moves(self, data: dict) -> None:
        w = self._w
        moves = data.get("move_news") or []
        if not data.get("prices"):
            err = (data.get("source_errors") or {}).get("prices")
            w["mv_none"].configure(
                text=err or "collecting today's 5m bars for move detection…",
                fg=YELLOW if err else FG_DIM)
            w["mv_none"].pack(fill="x")
            for mblock, _head, lines, none in w["moves"]:
                mblock.pack_forget()
            return
        if not moves:
            w["mv_none"].configure(
                text="No sharp move today (≥0.5× 5m ATR over 15 min, RTH).",
                fg=FG_DIM)
            w["mv_none"].pack(fill="x")
            for mblock, _head, lines, none in w["moves"]:
                mblock.pack_forget()
            return
        w["mv_none"].pack_forget()

        def hm(iso: str) -> str:
            try:
                return datetime.fromisoformat(iso).astimezone(
                    ZoneInfo("America/New_York")).strftime("%H:%M")
            except (TypeError, ValueError):
                return "?"

        for i, (mblock, head, lines, none) in enumerate(w["moves"]):
            if i >= len(moves[:MOVE_POOL]):
                mblock.pack_forget()
                continue
            m = moves[i]
            color = RED if m.get("direction") == "down" else GREEN
            head.configure(
                text=(f"{m.get('symbol', '')} {hm(m.get('start', ''))}→"
                      f"{hm(m.get('end', ''))} ET  {m.get('points', 0):+.2f} pts "
                      f"({m.get('atr_multiple', 0):.1f}×ATR)  "
                      f"low {m.get('low', 0):.2f} · high {m.get('high', 0):.2f}"),
                fg=color)
            near = m.get("headlines") or []
            for j, (line, meta, title) in enumerate(lines):
                if j < len(near[:MOVE_LINES]):
                    h = near[j]
                    off = h.get("offset_min", 0)
                    meta.configure(
                        text=(f"{hm(h.get('published', ''))} ({off:+.0f}m vs start) · "
                              f"{(h.get('source') or '')[:14]}"))
                    title.configure(text=h.get("title", ""))
                    line.pack(fill="x", padx=24, pady=1)
                else:
                    line.pack_forget()
            if not near:
                none.configure(
                    text="    no headline in ±15 min — may be flow/positioning, not news")
                none.pack(fill="x")
            else:
                none.pack_forget()
            mblock.pack(fill="x")

    def _update_sr(self, data: dict) -> None:
        from src.engine.sr_levels import display_levels

        w = self._w
        sr = data.get("sr")
        if not sr or not sr.get("levels"):
            err = (data.get("source_errors") or {}).get("levels")
            w["sr_info"].configure(
                text=err or "collecting prior-session levels…",
                fg=YELLOW if err else FG_DIM)
            for line, _l, _s in w["sr"]:
                line.pack_forget()
            w["sr_beyond"].pack_forget()
            self._chart_sig = None
            self._chart_canvas.delete("all")
            return
        spot, atr = sr.get("spot"), sr.get("atr_5m")
        captured = (data.get("source_fetched_at") or {}).get("levels", "")
        when = ""
        if captured:
            when = datetime.fromisoformat(captured).astimezone(
                ZoneInfo("America/New_York")).strftime("%H:%M:%S ET")
        em = sr.get("expected_move")
        em_txt = (f" · ±1σ {em['points']:.2f} ({em['expiry']})" if em else "")
        # Session range box: in a choppy tape the useful levels are the box
        # edges, not every pivot inside it.
        bars = sr.get("chart_bars") or []
        box_txt = ""
        if bars and atr:
            hi = max(b[2] for b in bars)
            lo = min(b[3] for b in bars)
            box_txt = (f" · session range {lo:.2f}–{hi:.2f} "
                       f"({hi - lo:.2f} pts, {(hi - lo) / atr:.1f} ATR)")
        w["sr_info"].configure(
            text=(f"spot {spot} · 5m ATR {atr:.2f}{box_txt}{em_txt} · collected {when}"
                  if atr else f"spot {spot}{box_txt}{em_txt} · collected {when}"),
            fg=FG_DIM)
        zones, kept = display_levels(sr["levels"], spot, atr,
                                     previous=self._sr_prev)
        self._sr_prev = kept
        for i, (line, left_l, src) in enumerate(w["sr"]):
            if i >= len(zones):
                line.pack_forget()
                continue
            lv = zones[i]
            color = {"resistance": RED, "support": GREEN}.get(lv["kind"], YELLOW)
            if "gamma" in lv["source"]:
                color = CYAN
            tag = " [stale]" if lv.get("gamma_stale") else ""
            span = (f"{lv['lo']:.2f}-{lv['hi']:.2f}"
                    if lv.get("hi", lv["price"]) - lv.get("lo", lv["price"]) > 0.05
                    else f"{lv['price']:.2f}")
            left_l.configure(text=f"{span:>15} {lv['kind']:<10} "
                                  f"{lv['dist']:>+7.2f}", fg=color)
            src.configure(text=f" {lv['source']}{tag}")
            line.pack(fill="x", padx=8, pady=1)
        if zones:
            hi = max(z["price"] for z in zones)
            lo = min(z["price"] for z in zones)
            above = sorted((lv for lv in sr["levels"] if lv["price"] > hi),
                           key=lambda lv: lv["price"])[:2]
            below = sorted((lv for lv in sr["levels"] if lv["price"] < lo),
                           key=lambda lv: -lv["price"])[:2]
            if above or below:
                def fmt(lv):
                    return f"{lv['price']:.2f} {lv['source'].split('+')[0]}"
                up_txt = " · ".join(fmt(lv) for lv in above) or "—"
                dn_txt = " · ".join(fmt(lv) for lv in below) or "—"
                w["sr_beyond"].configure(
                    text=f"beyond:  ↑ {up_txt}    ↓ {dn_txt}")
                w["sr_beyond"].pack(fill="x")
            else:
                w["sr_beyond"].pack_forget()
        else:
            w["sr_beyond"].pack_forget()
        self._sr_zones = zones
        self._draw_chart()

    # ── chart ────────────────────────────────────────────────────────────
    def _draw_chart(self) -> None:
        c = self._chart_canvas
        sr = (self._data or {}).get("sr") or {}
        bars = sr.get("chart_bars") or []
        zones = getattr(self, "_sr_zones", None) or []
        if c is None or not bars:
            return
        width, height = c.winfo_width(), c.winfo_height()
        sig = (width, height, len(bars), bars[-1][4],
               tuple((z["price"], z["kind"]) for z in zones))
        if sig == self._chart_sig:
            return
        self._chart_sig = sig
        self._draw_sr_chart(c, sr, bars, width, height, zones)

    def _draw_sr_chart(self, c, sr: dict, bars: list, width: int, height: int,
                       zones: list | None = None) -> None:
        c.delete("all")
        if width < 200:
            return
        pad_l, pad_r, pad_t, pad_b = 10, 150, 16, 22
        low = min(b[3] for b in bars)
        high = max(b[2] for b in bars)
        span = max(high - low, 0.01)
        bottom = low - span * 0.05
        top = high + span * 0.05
        plot_w = width - pad_l - pad_r
        plot_h = height - pad_t - pad_b

        def y_of(p):
            return pad_t + (top - p) / (top - bottom) * plot_h

        n = len(bars)
        slots = max(n, SESSION_5M_BARS)
        step = plot_w / slots
        body_w = min(max(2.0, step * 0.6), 8.0)
        for i, (_ts, o, h, lo, cl) in enumerate(bars):
            x = pad_l + (i + 0.5) * step
            color = GREEN if cl >= o else RED
            c.create_line(x, y_of(h), x, y_of(lo), fill=color)
            y_top, y_bot = y_of(max(o, cl)), y_of(min(o, cl))
            c.create_rectangle(x - body_w / 2, y_top, x + body_w / 2,
                               max(y_bot, y_top + 1), fill=color, outline="")

        tags = []
        for lv in (zones if zones is not None else sr.get("levels", [])):
            p = lv["price"]
            if not bottom <= p <= top:
                continue
            color = {"resistance": RED, "support": GREEN}.get(lv["kind"], YELLOW)
            if "gamma" in lv["source"]:
                color = CYAN
            y = y_of(p)
            c.create_line(pad_l, y, pad_l + plot_w, y, fill=color, dash=(4, 4))
            label = f"{p:.2f} {lv['source'].split('+')[0][:14]}"
            if lv.get("gamma_stale"):
                label += " stale"
            tags.append((y, label, color))
        last = bars[-1][4]
        if bottom <= last <= top:
            c.create_line(pad_l, y_of(last), pad_l + plot_w, y_of(last),
                          fill=WHITE, dash=(2, 4))
            tags.append((y_of(last), f"{last:.2f} last", WHITE))

        min_gap = self.mono_small.metrics("linespace") + 2
        next_free = -1e9
        for y, label, color in sorted(tags):
            y_label = max(y, next_free)
            next_free = y_label + min_gap
            c.create_text(pad_l + plot_w + 6, y_label, anchor="w", text=label,
                          fill=color, font=self.mono_small)

        for i in range(0, n, 12):
            c.create_text(pad_l + (i + 0.5) * step, height - 4, anchor="s",
                          text=bars[i][0], fill=FG_DIM, font=self.mono_small)
        c.create_text(pad_l, 2, anchor="nw",
                      text=f"{sr.get('symbol', '')} 5m · {sr.get('chart_session', '')} ET",
                      fill=FG_DIM, font=self.mono_small)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="SPY")
    parser.add_argument("--font", type=int, default=11)
    parser.add_argument("--interval", type=int, default=20,
                        help="Headline poll / minimum AI refresh seconds (floor 20)")
    parser.add_argument("--ai", action="store_true")
    parser.add_argument("--ai-interval", type=int, default=180,
                        help="Minimum seconds between AI reads (floor 120; default 150)")
    args = parser.parse_args()

    root = tk.Tk()
    LiveContextWindow(root, args.symbol, args.font, args.interval, args.ai,
                      ai_interval=args.ai_interval)
    root.mainloop()


if __name__ == "__main__":
    main()
