"""Tkinter GEX replay study window — scrub through a session's gamma history.

Prefers local watch archives; vendor history is a fallback when none exists.
Unavailable startup records remain gaps, never zero prices or exposures.

Layout
  ┌──────────────────────────┬──────────────────────────────┐
  │  LADDER (centre)         │  STRIKE HISTORY              │
  │  rows scale to fit       │  selected strike over time   │
  ├──────────────────────────┴──────────────────────────────┤
  │  NET GEX + NDF sparklines over the whole session        │
  ├─────────────────────────────────────────────────────────┤
  │  scrub slider · settings row · playback                 │
  └─────────────────────────────────────────────────────────┘

Everything in the settings row is live: symbol, date, strike span, bar scale
mode, magnet floor, font size and row density. Changes redraw immediately.

Controls
  ← / →        previous / next frame
  Shift + ←/→  jump 5 frames
  space        play / pause
  Home / End   first / last frame
  [ / ]        narrow / widen the strike ladder
  , / .        fewer / more rows on screen
  up / down    change the highlighted strike in the history panel
  Esc          pause playback and stop follow
  q            close

Usage
  poetry run python scripts/gex_replay_window.py --symbol QQQ
  poetry run python scripts/gex_replay_window.py --symbol QQQ --date 2026-10-23
  poetry run python scripts/gex_replay_window.py --symbol QQQ --focus 710
  poetry run python scripts/gex_replay_window.py --symbol QQQ --baseline fixed
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import tkinter as tk
    from tkinter import font as tkfont
    from tkinter import ttk
except ImportError:  # pragma: no cover
    print("tkinter is not available. On Fedora: sudo dnf install python3-tkinter")
    sys.exit(1)

import httpx
from dotenv import load_dotenv

# ── palette (matches gex_window.py) ───────────────────────────────────────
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
SPOT_ROW = "#2d3b4a"
STRIPE = "#1e1e1e"

CACHE = Path("/tmp/opencode")
BASE_DEFAULT = "https://apitrading.gexfocus.app"

SYMBOLS = ["QQQ", "SPY", "NDX", "SPX", "AAPL", "MSFT", "AMZN",
           "GOOGL", "META", "NVDA", "TSLA"]


# ── data ──────────────────────────────────────────────────────────────────
def _et_hhmm(stamp) -> str:
    """Format a frame timestamp as HH:MM in Eastern time.

    The archive writes local time with a `-07:00` offset; the vendor history
    may use `Z`. Displaying the raw string showed PDT (09:50) while the rest of
    the tool shows ET (12:50). Convert to ET so every window agrees.
    """
    s = str(stamp or "")
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(ZoneInfo("America/New_York"))
        return dt.strftime("%H:%M")
    except Exception:
        return s[11:16] if len(s) >= 16 else ""


SESSION_OPEN = (9, 30)


def in_session_open(stamp) -> bool:
    """True when a frame is at or after the 09:30 ET open.

    Pre-open frames carry the prior session's end-of-day GEX (stale, e.g. a
    flat 71.58bn), so they are kept out of the replay timeline.
    """
    try:
        dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return False
    if dt.tzinfo is not None:
        dt = dt.astimezone(ZoneInfo("America/New_York"))
    return (dt.hour, dt.minute) >= SESSION_OPEN


def _key() -> str:
    return (os.environ.get("GEXFOCUS_API_KEY") or "").strip()


def _base() -> str:
    return (os.environ.get("GEXFOCUS_BASE_URL") or BASE_DEFAULT).strip()


def _cache_usable(cache: Path, date: str, max_age_s: float = 300) -> bool:
    """True when a cache file may be reused.

    Past sessions are immutable, so any age is fine. TODAY's session is still
    growing: a cached copy fetched at 11:00 would pin the replay to 11:00
    forever, which looked like the vendor lagging behind. Re-fetch today's
    after `max_age_s` so the replay reaches the latest snapshot.
    """
    if not cache.exists():
        return False
    today = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
    if date != today:
        return True
    try:
        age = time.time() - cache.stat().st_mtime
    except OSError:
        return False
    return age < max_age_s


def fetch_gex(symbol: str, date: str) -> list[dict]:
    cache = CACHE / f"gex_hist_{symbol.lower()}_{date}.json"
    if _cache_usable(cache, date):
        try:
            return json.loads(cache.read_text()).get("data") or []
        except ValueError:
            pass
    r = httpx.get(f"{_base()}/trading/history/greeks/gex",
                  params={"ticker": symbol.lower(), "date": date,
                          "limit": 3000},
                  headers={"x-api-key": _key()}, timeout=90)
    r.raise_for_status()
    payload = r.json()
    # Never cache an empty session: the vendor returns count=0 for some dates
    # and a cached empty payload would pin that date to "no data" forever.
    if payload.get("data"):
        CACHE.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(payload))
    return payload.get("data") or []


def fetch_ndf(symbol: str, date: str) -> list[dict]:
    # New namespace: past-session caches from the former 3000-row cap may be
    # permanently truncated. Preserve those files, but do not reuse them.
    cache = CACHE / f"gex_ndf_v2_{symbol.lower()}_{date}.json"
    if _cache_usable(cache, date):
        try:
            return json.loads(cache.read_text()).get("data") or []
        except ValueError:
            pass
    try:
        r = httpx.get(f"{_base()}/trading/history/ndf",
                      params={"ticker": symbol.lower(), "date": date,
                              "limit": 20000, "every": 1},
                      headers={"x-api-key": _key()}, timeout=90)
        r.raise_for_status()
        payload = r.json()
    except Exception:
        return []
    if payload.get("data"):
        CACHE.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(payload))
    return payload.get("data") or []


def fetch_archive(symbol: str, date: str) -> list[dict]:
    """Read watch's own daily GEX archive, if one exists.

    Records exactly what watch observed (sampled every 5s), not an exact trade
    tape. NDF history now supports 20000 rows per session; Greeks still 3000.
    Neither response-row cap documents the vendor's historical retention.

    Returns records shaped like the vendor's: {"ts", "ndf", "price", ...}.
    """
    path = Path("data") / f"gex_archive_{symbol.upper()}_{date}.jsonl"
    if not path.exists():
        return []
    out: list[dict] = []
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return out


def _archive_dates(symbol: str) -> list[str]:
    """Session dates that have a local `watch` archive (full 5s ladder).

    These are the sessions the replay can open without touching the vendor.
    The archive filename is the only index that exists, so parse it.
    """
    import re

    pattern = re.compile(
        rf"^gex_archive_{re.escape(symbol.upper())}_(\d{{4}}-\d{{2}}-\d{{2}})\.jsonl$")
    found: set[str] = set()
    for path in Path("data").glob(f"gex_archive_{symbol.upper()}_*.jsonl"):
        match = pattern.match(path.name)
        if match:
            found.add(match.group(1))
    return sorted(found, reverse=True)


def fetch_sessions(symbol: str) -> list[str]:
    """Available session dates: local archives ∪ the vendor's session list.

    The vendor endpoint is not authoritative. It has returned an empty list,
    and it never knows about a session recorded only by `watch`. The old code
    cached that empty list and then refused to refresh — which is why the date
    dropdown stayed blank.

    When a local archive exists the vendor is not called at all: the archive
    is the complete source and this keeps the window instant and offline.
    The vendor is only queried when there is nothing local to show.
    """
    cache = CACHE / f"gex_sessions_{symbol.lower()}.json"
    vendor: list[str] = []
    if cache.exists():
        try:
            vendor = json.loads(cache.read_text()) or []
        except ValueError:
            vendor = []

    archives = _archive_dates(symbol)
    if not archives and not vendor:
        try:
            r = httpx.get(f"{_base()}/trading/history/greeks/gex/sessions",
                          params={"ticker": symbol.lower()},
                          headers={"x-api-key": _key()}, timeout=15)
            r.raise_for_status()
            vendor = [s["session_date"] for s in r.json().get("sessions", [])]
        except Exception:
            vendor = []
        if vendor:
            CACHE.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(vendor))

    return sorted(set(vendor) | set(archives), reverse=True)


def total(b: dict) -> float:
    t = b.get("total")
    return t if finite(t) else 0.0


def finite(value):
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def usable_frame(frame):
    return (finite(frame.get("spot")) and frame["spot"] > 0
            and any(finite(b.get("strike")) and b["strike"] > 0 and finite(b.get("total"))
                    for b in frame.get("bars") or [] if isinstance(b, dict)))


def session_centre(frames):
    spots = [f["spot"] for f in frames if finite(f.get("spot")) and f["spot"] > 0]
    if spots:
        return (min(spots)+max(spots))/2
    strikes = [b["strike"] for f in frames for b in f.get("bars") or []
               if isinstance(b, dict) and finite(b.get("strike")) and b["strike"] > 0]
    return (min(strikes)+max(strikes))/2 if strikes else None


def ndf_by_minute(rows: list[dict]) -> dict[str, float]:
    """Mean NDF per HH:MM (the raw feed is ~1/sec and very noisy).

    NDF history now allows 20000 records (Greeks3000). The caller must
    treat any minute missing from this dict as NO DATA, not as zero — a
    flat-lined series past the last sample is misleading.
    """
    buckets: dict[str, list[float]] = {}
    for r in rows:
        ts = _et_hhmm(r.get("flow_as_of") or r.get("ts") or r.get("ts_iso"))
        if len(ts) != 5:
            continue
        n = r.get("ndf")
        if not finite(n):
            continue
        buckets.setdefault(ts, []).append(float(n))
    return {k: sum(v) / len(v) for k, v in buckets.items() if v}


# ── window ────────────────────────────────────────────────────────────────
class ReplayWindow:
    def __init__(self, root: tk.Tk, symbol: str, date: str | None,
                 span: int, font_size: int, magnet_floor: float,
                 baseline: str = "fixed", rows: int = 0):
        self.root = root
        self.symbol = symbol.upper()
        self.span = span
        self.magnet_floor = magnet_floor
        self.baseline = baseline          # "fixed" | "session" | "frame"
        self.max_rows = rows              # 0 = fill the panel

        self.font_size = font_size
        self._make_fonts(font_size)

        self.frames: list[dict] = []
        self.ndf_buckets: dict[str, float] = {}
        self._ndf_source = ""
        self.index = 0
        self.playing = False
        self._play_job = None
        self._redraw_job = None
        self._closed = False
        self._setup_jobs = []
        self._last_key_move = -float("inf")
        self._frame_times = []
        self._net_series = []
        self._ndf_series = []
        self._strike_series = {}
        self.centre = None
        # Live-follow: while a session is running, append the new archive
        # frames and advance, so the replay doubles as a live study view.
        self.live = False
        self._live_job = None
        # Grow the frame count in place WITHOUT moving the view or refreshing,
        # unless the user opts into following the newest frame.
        self._following = False
        self._archive_pos = 0        # byte offset already read from the archive
        self.focus_strike: float | None = None
        # Half-width, in frames, of the sparkline zoom window. 60 frames is
        # +/- one hour of 1-minute data, enough to see a squeeze form.
        self.strip_window = 60
        # "window" scales each sparkline to the visible slice (default);
        # "session" pins the scale to the whole day so a 2bn move early on is
        # visible even when the afternoon reaches 90bn.
        self.strip_scale = "window"
        self.date = date or ""
        self.dates: list[str] = []

        self._build()
        self.set_symbol(self.symbol, date)

    def _make_fonts(self, size: int) -> None:
        self.mono = tkfont.Font(family="monospace", size=size)
        self.mono_small = tkfont.Font(family="monospace",
                                      size=max(7, size - 2))
        self.mono_big = tkfont.Font(family="monospace", size=size + 3,
                                    weight="bold")

    # ── layout ───────────────────────────────────────────────────────────
    def _build(self) -> None:
        r = self.root
        r.title(f"GEX Replay · {self.symbol}")
        r.configure(bg=BG)
        r.geometry("1500x900")
        r.minsize(900, 560)

        # ── header: large, colour-coded, one value per chip ──────────────
        top = tk.Frame(r, bg=BG_PANEL)
        top.pack(fill="x", side="top")

        tk.Label(top, text=" GEX REPLAY", bg=BG_PANEL, fg=FG_LABEL,
                 font=self.mono_big).pack(side="left", padx=(4, 12))
        self.sym_lbl = tk.Label(top, text=self.symbol, bg=BG_PANEL, fg=WHITE,
                                font=self.mono_big)
        self.sym_lbl.pack(side="left", padx=(0, 14))

        def chip(initial: str = "") -> tk.Label:
            w = tk.Label(top, text=initial, bg=BG_PANEL, fg=FG,
                         font=self.mono_big)
            w.pack(side="left", padx=(0, 14))
            return w

        self.hdr_time = chip()
        self.hdr_spot = chip()
        self.hdr_flip = chip()
        self.hdr_regime = chip()
        self.hdr_net = chip()
        self.hdr_delta = tk.Label(top, text="", bg=BG_PANEL, fg=FG_DIM,
                                  font=self.mono)
        self.hdr_delta.pack(side="left", padx=(0, 14))
        self.hdr_magnet = chip()
        self.hdr_frame = tk.Label(top, text="", bg=BG_PANEL, fg=FG_DIM,
                                  font=self.mono)
        self.hdr_frame.pack(side="right", padx=10)

        # ── settings bar: compact chips instead of bare white boxes ──────
        sbar = tk.Frame(r, bg=BG)
        sbar.pack(fill="x", side="top", pady=(2, 4))

        def field(label: str, make) -> tk.Widget:
            """One settings group: dim caption + inset widget, in its own chip."""
            grp = tk.Frame(sbar, bg=BG, highlightbackground=GRID,
                           highlightthickness=1, bd=0)
            grp.pack(side="left", padx=(8, 0), ipady=1)
            tk.Label(grp, text=label, bg=BG, fg=FG_LABEL,
                     font=self.mono_small).pack(side="left", padx=(6, 4))
            widget = make(grp)
            widget.pack(side="left", padx=(0, 4))
            return widget

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Gex.TCombobox", fieldbackground="#2b2b2b",
                        background="#2b2b2b", foreground=FG, arrowcolor=CYAN,
                        bordercolor=GRID, lightcolor="#2b2b2b",
                        darkcolor="#2b2b2b", selectbackground="#2b2b2b",
                        selectforeground=FG)
        style.map("Gex.TCombobox",
                  fieldbackground=[("readonly", "#2b2b2b")],
                  foreground=[("readonly", FG)])
        style.configure("Gex.TSpinbox", fieldbackground="#2b2b2b",
                        background="#2b2b2b", foreground=FG, arrowcolor=CYAN,
                        bordercolor=GRID, lightcolor="#2b2b2b",
                        darkcolor="#2b2b2b")
        style.map("Gex.TSpinbox",
                  fieldbackground=[("readonly", "#2b2b2b")])

        # Scrub bar in the app palette: dark trough, cyan-filled progress,
        # a visible thumb. Default ttk styling is light grey and clashes.
        style.configure("Gex.Horizontal.TScale",
                        background=BG_PANEL, troughcolor="#2b2b2b",
                        bordercolor=GRID, lightcolor=CYAN, darkcolor=CYAN,
                        sliderrelief="flat", gripcount=0)
        style.map("Gex.Horizontal.TScale",
                  background=[("active", BG_PANEL)],
                  troughcolor=[("active", "#2b2b2b")])

        self.sym_var = tk.StringVar(value=self.symbol)
        sym_box = field("symbol", lambda m: ttk.Combobox(
            m, textvariable=self.sym_var, values=SYMBOLS, width=7,
            state="readonly", style="Gex.TCombobox"))
        sym_box.bind("<<ComboboxSelected>>",
                     lambda e: self.set_symbol(self.sym_var.get(), None))

        self.date_var = tk.StringVar(value=self.date)
        self.date_box = field("date", lambda m: ttk.Combobox(
            m, textvariable=self.date_var, values=[], width=11,
            state="readonly", style="Gex.TCombobox"))
        self.date_box.bind("<<ComboboxSelected>>",
                           lambda e: self.load_date(self.date_var.get()))

        self.span_var = tk.IntVar(value=self.span)
        self.span_box = field("span", lambda m: ttk.Spinbox(
            m, from_=2, to=60, width=4, textvariable=self.span_var,
            command=self._apply_span, style="Gex.TSpinbox"))
        self.span_box.bind("<Return>", lambda e: self._apply_span())

        self.base_var = tk.StringVar(value=self.baseline)
        base_box = field("baseline", lambda m: ttk.Combobox(
            m, textvariable=self.base_var,
            values=["fixed", "session", "frame"], width=8,
            state="readonly", style="Gex.TCombobox"))
        base_box.bind("<<ComboboxSelected>>",
                      lambda e: self._apply_baseline())

        self.floor_var = tk.DoubleVar(value=self.magnet_floor / 1e6)
        floor_box = field("floor", lambda m: ttk.Spinbox(
            m, from_=0, to=100000, increment=100, width=6,
            textvariable=self.floor_var, command=self._apply_floor,
            style="Gex.TSpinbox"))
        floor_box.bind("<Return>", lambda e: self._apply_floor())

        self.font_var = tk.IntVar(value=self.font_size)
        fbox = field("font", lambda m: ttk.Spinbox(
            m, from_=7, to=22, width=3, textvariable=self.font_var,
            command=self._apply_font, style="Gex.TSpinbox"))
        fbox.bind("<Return>", lambda e: self._apply_font())

        self.rows_var = tk.IntVar(value=self.max_rows)
        rbox = field("rows", lambda m: ttk.Spinbox(
            m, from_=0, to=80, width=3, textvariable=self.rows_var,
            command=self._apply_rows, style="Gex.TSpinbox"))
        rbox.bind("<Return>", lambda e: self._apply_rows())

        tk.Label(sbar, text="0 = fill panel", bg=BG, fg=FG_DIM,
                 font=self.mono_small).pack(side="left", padx=(8, 0))
        self.status = tk.Label(sbar, text="", bg=BG, fg=FG_DIM,
                               font=self.mono_small, anchor="e")
        self.status.pack(side="right", padx=10)

        # ── main area: ladder + strike history, split by a draggable sash ──
        # A PanedWindow lets the user trade width between the two panels.
        # The history chart used to be a fixed 460px column, which left it
        # squeezed on a wide monitor and cramped on a small one.
        # Vertical splitter first: ladder/history on top, sparklines below.
        # Both PanedWindows are created as children of the frame that will
        # hold them — Tk does not reparent reliably, so adding a widget built
        # under `r` to `vpaned` leaves it unpainted.
        self.vpaned = tk.PanedWindow(r, orient="vertical", bg=GRID,
                                     sashwidth=6, sashrelief="flat",
                                     bd=0, opaqueresize=True)
        self.vpaned.pack(fill="both", expand=True, side="top")

        self.paned = tk.PanedWindow(self.vpaned, orient="horizontal", bg=GRID,
                                    sashwidth=6, sashrelief="flat",
                                    bd=0, opaqueresize=True)

        left = tk.Frame(self.paned, bg=BG)
        tk.Label(left, text="  STRIKE LADDER", bg=BG, fg=CYAN,
                 font=self.mono_small, anchor="w").pack(fill="x")
        self.ladder = tk.Canvas(left, bg=BG, highlightthickness=0)
        self.ladder.pack(fill="both", expand=True)
        self.ladder.bind("<Configure>", lambda e: self.draw_ladder())
        self.ladder.bind("<Button-1>", self._on_ladder_click)

        right = tk.Frame(self.paned, bg=BG, width=760)
        self.hist_title = tk.Label(right, text="  STRIKE HISTORY", bg=BG,
                                   fg=CYAN, font=self.mono_small, anchor="w")
        self.hist_title.pack(fill="x")
        self.hist = tk.Canvas(right, bg=BG, highlightthickness=0)
        self.hist.pack(fill="both", expand=True)
        self.hist.bind("<Configure>", lambda e: self.draw_history())

        self.read = tk.Label(right, text="", bg=BG, fg=FG_DIM,
                             font=self.mono_small, anchor="nw",
                             justify="left", wraplength=700)
        self.read.pack(fill="x", pady=(6, 0))

        self.paned.add(left, minsize=320, stretch="always")
        self.paned.add(right, minsize=280, stretch="always")
        # Start with roughly a 55/45 split; the sash is draggable after that.
        self._setup_jobs.append(r.after(120, lambda: self.paned.sash_place(
            0, int(r.winfo_width() * 0.55), 0)))

        # ── bottom sparklines, in their own draggable pane ───────────────
        # A fixed-height strip squeezed the NET GEX line flat. The whole
        # bottom block is now a sash the user can drag taller.
        self.vpaned.add(self.paned, minsize=200, stretch="always")

        strips = tk.Frame(self.vpaned, bg=BG)
        self.net_canvas = self._strip(strips, "NET GEX (bn)", height=110)
        self.ndf_canvas = self._strip(strips, "NDF (M, 1-min mean)", height=110)
        self.vpaned.add(strips, minsize=60, stretch="never")
        # Start with a modest strip height; drag the sash to enlarge. The
        # fraction is applied after the first idle so winfo_height is real.
        # PanedWindow children report 0 size until the window is mapped, so
        # every canvas must be redrawn once geometry is real.
        for delay in (150, 400, 800):
            self._setup_jobs.append(r.after(delay, lambda: self._place_vsash(0.75)))
        for delay in (300, 700, 1100):
            self._setup_jobs.append(r.after(delay, self.request_redraw))

        # ── scrub bar ────────────────────────────────────────────────────
        bar = tk.Frame(r, bg=BG_PANEL, highlightbackground=GRID,
                       highlightthickness=1, bd=0)
        bar.pack(fill="x", side="bottom")
        # ttk.Scale instead of tk.Scale: tk.Scale jumps the thumb to wherever
        # you click and re-fires its callback during layout, which read as
        # "stretchy". ttk.Scale drags smoothly and has no click-to-jump.
        self.slider = ttk.Scale(
            bar, from_=0, to=1, orient="horizontal",
            command=self._on_slide, style="Gex.Horizontal.TScale",
        )
        self.slider.pack(side="left", fill="x", expand=True, padx=8, pady=4)
        self.frame_lbl = tk.Label(bar, text="", bg=BG_PANEL, fg=WHITE,
                                  font=self.mono_small, width=16, anchor="e")
        self.frame_lbl.pack(side="right", padx=(0, 8))
        self.live_btn = tk.Button(bar, text="⏵ follow", command=self.toggle_live,
                                   bg=BG_PANEL, fg=FG_DIM, activebackground=BG_PANEL,
                                   relief="flat", font=self.mono_small, padx=6)
        self.live_btn.pack(side="right", padx=6)
        self.play_btn = tk.Button(bar, text="▶ play", command=self.toggle_play,
                                  bg=BG_PANEL, fg=FG, relief="flat",
                                  activebackground=GRID,
                                  font=self.mono_small, width=8)
        self.play_btn.pack(side="right", padx=6)
        tk.Button(bar, text="■ pause", command=self.pause, bg=BG_PANEL, fg=FG,
                  relief="flat", activebackground=GRID,
                  font=self.mono_small).pack(side="right", padx=4)
        self.step_lbl = tk.Label(bar, text="step 1", bg=BG_PANEL, fg=FG_DIM,
                                 font=self.mono_small, width=8)
        self.step_lbl.pack(side="right")
        tk.Button(bar, text="step", command=self.cycle_step, bg=BG_PANEL,
                  fg=FG, relief="flat", activebackground=GRID,
                  font=self.mono_small, width=6).pack(side="right")

        # Arrow keys drive the ladder. Bound with bind_all so they still fire
        # after a settings Spinbox has taken focus — a plain root binding is
        # consumed by the focused widget, which made the arrows keep editing
        # the last-touched setting instead of moving the strike.
        # Run navigation BEFORE widget-class bindings (Scale/Spinbox defaults
        # otherwise also seek/edit and can start their own key-repeat behavior).
        self._nav_tag = f"ReplayNavigation{id(self)}"
        bindings = {"<Left>": lambda e: self.key_move(-self.step),
                    "<Right>": lambda e: self.key_move(self.step),
                    "<Shift-Left>": lambda e: self.key_move(-5),
                    "<Shift-Right>": lambda e: self.key_move(5),
                    "<Home>": lambda e: self.key_goto(0),
                    "<End>": lambda e: self.key_goto(len(self.frames)-1),
                    "<space>": lambda e: self.key_toggle(),
                    "<Escape>": lambda e: self.key_pause()}
        for sequence, callback in bindings.items():
            r.bind_class(self._nav_tag, sequence, callback)

        def attach(widget):
            widget.bindtags((self._nav_tag, *widget.bindtags()))
            for child in widget.winfo_children():
                attach(child)

        attach(r)
        r.bind_all("<bracketleft>", lambda e: self.bump_span(-2))
        r.bind_all("<bracketright>", lambda e: self.bump_span(2))
        r.bind_all("<comma>", lambda e: self.bump_rows(-2))
        r.bind_all("<period>", lambda e: self.bump_rows(2))
        r.bind_all("<less>", lambda e: self.bump_strip_window(-30))
        r.bind_all("<greater>", lambda e: self.bump_strip_window(30))
        r.bind_all("<Key-y>", lambda e: self.cycle_strip_scale())
        r.bind_all("<Up>", lambda e: self._arrow_focus(1))
        r.bind_all("<Down>", lambda e: self._arrow_focus(-1))
        r.bind_all("<q>", lambda e: self.root.destroy())
        r.bind("<Destroy>", self._destroy, add="+")

        # Clicking empty space returns focus to the window so the ladder keys
        # work again without having to Tab out of a Spinbox.
        r.bind_all("<Button-1>", self._release_focus, add="+")

        self.steps = [1, 5, 15]
        self.step_idx = 0
        self.step = 1

    def _arrow_focus(self, d: int) -> str:
        """Up/Down: step the charted strike, but let Spinboxes keep theirs.

        Without the guard, bind_all would also hijack the arrow keys while a
        settings field is focused — you could no longer nudge the value.
        """
        w = self.root.focus_get()
        if isinstance(w, ttk.Spinbox | tk.Spinbox | tk.Entry | ttk.Entry):
            return ""          # let the widget handle its own arrows
        self.bump_focus(d)
        return "break"

    def _release_focus(self, ev) -> None:
        """Return keyboard focus to the window when clicking off a field."""
        w = ev.widget
        if not isinstance(w, ttk.Spinbox | tk.Spinbox | tk.Entry | ttk.Entry | ttk.Combobox):
            try:
                self.root.focus_set()
            except Exception:
                pass

    def _strip(self, parent: tk.Frame, title: str,
               height: int = 56) -> tk.Canvas:
        # Each strip is a ROW inside a vertical stack: the wrapper must expand
        # vertically or the canvas keeps its requested height and the plot
        # stays flat no matter how tall the pane is dragged.
        wrap = tk.Frame(parent, bg=BG)
        wrap.pack(fill="both", expand=True)
        tk.Label(wrap, text=f"  {title}", bg=BG, fg=FG_DIM,
                 font=self.mono_small, anchor="nw", width=24,
                 justify="left").pack(side="left", anchor="n", pady=(4, 0))
        c = tk.Canvas(wrap, bg=BG, height=height, highlightthickness=0)
        c.pack(side="left", fill="both", expand=True)
        c.bind("<Configure>", lambda e: self.draw_strips())
        c.bind("<Button-1>", self._on_strip_click)
        return c

    def _place_vsash(self, frac: float) -> None:
        """Position the vertical sash in pixels from the pane's real height.

        PanedWindow children report 0 until mapped, so this is retried on a
        timer; without it the sash lands at 0 and the top pane collapses.
        """
        try:
            self.root.update_idletasks()
            h = self.vpaned.winfo_height()
            if h < 50:
                return
            # Leave at least 300px for the ladder/history pane.
            target = min(int(h * frac), max(60, h - 300))
            self.vpaned.sash_place(0, 0, target)
        except Exception:
            pass

    # ── settings handlers ────────────────────────────────────────────────
    def set_symbol(self, symbol: str, date: str | None) -> None:
        self.symbol = symbol.upper()
        self.sym_var.set(self.symbol)
        self.sym_lbl.configure(text=self.symbol)
        self.root.title(f"GEX Replay · {self.symbol}")
        self.dates = fetch_sessions(self.symbol)
        if self.dates:
            self.date_box.configure(values=self.dates)
        today_et = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
        target = date or (self.dates[0] if self.dates else today_et)
        self.load_date(target or today_et)

    def load_date(self, date: str | None) -> None:
        if not date:
            return
        self.pause()
        if self._live_job is not None:
            self.root.after_cancel(self._live_job)
            self._live_job = None
        self._strike_series.clear()
        self.date = date
        self.date_var.set(date)
        self._set_status("loading…")
        self.root.update_idletasks()
        try:
            # Prefer watch's own archive for BOTH the ladder frames and the NDF
            # series. It holds a full session at 5s; the vendor history endpoint
            # caps at 3000 records and has returned count=0 even for days the
            # archive covers completely. Only fall back to the vendor when no
            # local archive exists.
            arch = fetch_archive(self.symbol, date)
            if arch:
                frames = [self._archive_to_frame(rec) for rec in arch]
                self.frames = [f for f in frames
                               if f.get("ts_iso") and in_session_open(f["ts_iso"])]
                self.ndf_buckets = ndf_by_minute(arch)
                self._ndf_source = f"archive ({len(arch)} frames)"
            else:
                self.frames = fetch_gex(self.symbol, date)
                self.ndf_buckets = ndf_by_minute(fetch_ndf(self.symbol, date))
                self._ndf_source = "vendor history (NDF20000 / Greeks3000 caps)"
        except Exception as exc:
            self.frames, self.ndf_buckets = [], {}
            self._set_status(f"load failed: {type(exc).__name__}")
            self.hdr_time.configure(text="  no data")
            self.hdr_spot.configure(text=str(exc)[:40])
            self.ladder.delete("all")
            self.hist.delete("all")
            self.net_canvas.delete("all")
            self.ndf_canvas.delete("all")
            return
        if not self.frames:
            self.centre = None
            self.focus_strike = None
            self._prepare_series()
            self._set_status("no snapshots")
            self.redraw()
            self._start_live()
            return

        self._set_session_scale()

        # Keep startup gaps in the timeline, but open on the first usable frame.
        self.index = next((i for i, f in enumerate(self.frames) if usable_frame(f)), 0)
        self._prepare_series()
        self.focus_strike = None
        self.slider.configure(from_=0, to=max(0, len(self.frames) - 1))
        self.slider.set(self.index)
        self._update_frame_label()
        self._set_status(f"{len(self.frames)} frames")
        self.redraw()
        self._start_live()

    def _set_session_scale(self) -> None:
        self.centre = session_centre(self.frames)

        # One bar scale for the whole session, so lengths stay comparable
        # while stepping (used by the "session" baseline).
        peak = 0.0
        for f in self.frames:
            for b in (f.get("bars") or []):
                if self.centre is not None and abs((b.get("strike") or 0)-self.centre) <= 80:
                    peak = max(peak, abs(total(b)))
        self.session_scale = peak or 1.0

    def _set_status(self, text: str) -> None:
        self.status.configure(text=text)

    def _apply_span(self) -> None:
        try:
            self.span = max(2, min(60, int(self.span_var.get())))
        except (tk.TclError, ValueError):
            self.span_var.set(self.span)
            return
        self.span_var.set(self.span)
        self.redraw()

    def _apply_baseline(self) -> None:
        self.baseline = self.base_var.get() or "fixed"
        self.redraw()

    def _apply_floor(self) -> None:
        try:
            self.magnet_floor = max(0.0, float(self.floor_var.get())) * 1e6
        except (tk.TclError, ValueError):
            self.floor_var.set(self.magnet_floor / 1e6)
            return
        self.redraw()

    def _apply_font(self) -> None:
        try:
            size = max(7, min(22, int(self.font_var.get())))
        except (tk.TclError, ValueError):
            self.font_var.set(self.font_size)
            return
        self.font_size = size
        self.font_var.set(size)
        self._make_fonts(size)
        self._restyle()
        self.redraw()

    def _restyle(self) -> None:
        """Re-apply the new fonts to widgets that hold their own font."""
        for w in (self.hdr_time, self.hdr_spot, self.hdr_flip,
                  self.hdr_regime, self.hdr_net, self.hdr_magnet):
            w.configure(font=self.mono_big)
        self.hdr_delta.configure(font=self.mono)
        self.hdr_frame.configure(font=self.mono)
        self.sym_lbl.configure(font=self.mono)
        self.hist_title.configure(font=self.mono_small)
        self.read.configure(font=self.mono_small)
        self.status.configure(font=self.mono_small)
        self.step_lbl.configure(font=self.mono_small)
        self.play_btn.configure(font=self.mono_small)

    def _apply_rows(self) -> None:
        try:
            self.max_rows = max(0, min(80, int(self.rows_var.get())))
        except (tk.TclError, ValueError):
            self.rows_var.set(self.max_rows)
            return
        self.rows_var.set(self.max_rows)
        self.draw_ladder()

    def bump_rows(self, d: int) -> None:
        base = self.max_rows or 20
        self.max_rows = max(0, min(80, base + d))
        self.rows_var.set(self.max_rows)
        self.draw_ladder()

    # ── navigation ───────────────────────────────────────────────────────
    def key_move(self, delta):
        now = time.monotonic()
        if now-self._last_key_move >= .06:
            self._last_key_move = now
            self.move(delta)
        return "break"

    def key_goto(self, index):
        self.goto(index)
        return "break"

    def key_toggle(self):
        self.toggle_play()
        return "break"

    def key_pause(self):
        self.pause()
        return "break"

    def move(self, delta: int) -> None:
        self.goto(self.index + delta)

    def goto(self, i: int, *, manual=True) -> None:
        if not self.frames:
            return
        if manual:
            self.pause()
        self.index = max(0, min(len(self.frames) - 1, i))
        self.slider.set(self.index)
        self._update_frame_label()
        self.request_redraw()

    def _update_frame_label(self) -> None:
        """Show 'HH:MM  n/total' next to the slider.

        Without this the slider gave no readout of where it had landed, which
        made click-navigation feel random.
        """
        try:
            if not self.frames:
                self.frame_lbl.configure(text="")
                return
            ts = _et_hhmm(self.frames[self.index].get("ts_iso"))
            self.frame_lbl.configure(
                text=f"{ts}  {self.index + 1}/{len(self.frames)}")
        except Exception:
            pass

    def _on_slide(self, value) -> None:
        try:
            i = int(float(value))
        except (TypeError, ValueError):
            return
        if i != self.index:
            self.goto(i)

    def cycle_step(self) -> None:
        self.step_idx = (self.step_idx + 1) % len(self.steps)
        self.step = self.steps[self.step_idx]
        self.step_lbl.configure(text=f"step {self.step}")

    def toggle_play(self) -> None:
        if self.playing:
            self.pause()
        elif self.frames and self.index < len(self.frames)-1:
            self.pause()
            self.playing = True
            self.play_btn.configure(text="⏸ pause")
            self._tick()

    def pause(self):
        self.playing = False
        self._following = False
        if self._play_job is not None:
            self.root.after_cancel(self._play_job)
            self._play_job = None
        self.play_btn.configure(text="▶ play")
        self.live_btn.configure(text="⏵ follow", fg=FG_DIM)

    def _destroy(self, event):
        if event.widget is self.root:
            self._closed = True
            for job in [self._play_job, self._live_job, self._redraw_job, *self._setup_jobs]:
                if job is not None:
                    try:
                        self.root.after_cancel(job)
                    except tk.TclError:
                        pass
            for sequence in ("<Left>", "<Right>", "<Shift-Left>", "<Shift-Right>",
                             "<Home>", "<End>", "<space>", "<Escape>"):
                self.root.unbind_class(self._nav_tag, sequence)

    def _tick(self) -> None:
        self._play_job = None
        if not self.playing or self._closed:
            return
        if self.index >= len(self.frames) - 1:
            self.pause()
            return
        self.goto(self.index + self.step, manual=False)
        self._play_job = self.root.after(250, self._tick)

    # ── live frame growth ────────────────────────────────────────────────
    # While today's session runs, `watch` appends to its GEX archive every 5s.
    # Poll that file and GROW THE FRAME COUNT IN PLACE — only the "n/total"
    # readout changes. The view is not refreshed and the current frame does not
    # move, so you can keep scrubbing or playing undisturbed. Press "⏵ follow"
    # to jump to the newest frame and stay on it instead.
    def _archive_file(self):
        from pathlib import Path as _Path

        return _Path("data") / f"gex_archive_{self.symbol.upper()}_{self.date}.jsonl"

    @staticmethod
    def _archive_to_frame(rec: dict) -> dict:
        """Convert a watch-archive row to the vendor frame shape the UI reads."""
        net = rec.get("net_gex")
        return {
            "ts_iso": rec.get("ts"),
            "spot": rec.get("price"),
            "net_exposure": (net * 1e9) if finite(net) else None,
            "ndf": rec.get("ndf"), "flow_as_of": rec.get("flow_as_of"),
            "bars": [{"strike": b.get("strike"), "total": b.get("total"),
                      "calls": b.get("calls"), "puts": b.get("puts")}
                     for b in (rec.get("ladder") or [])],
        }

    def _start_live(self) -> None:
        """For TODAY only: seed from watch's archive and poll for new frames."""
        from datetime import datetime as _dt

        if self.date != _dt.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d"):
            return
        path = self._archive_file()
        if not path.exists():
            return
        frames = []
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    frames.append(self._archive_to_frame(json.loads(line)))
                except ValueError:
                    continue
        except OSError:
            return
        # Today's archive is the complete, live source. Pre-open frames are
        # skipped, but the tick keeps polling so the replay fills from 09:30.
        frames = [f for f in frames if f.get("ts_iso") and in_session_open(f["ts_iso"])]
        self.frames = frames
        self.ndf_buckets = ndf_by_minute(frames)
        self._set_session_scale()
        self._prepare_series()
        self._strike_series.clear()
        self._archive_pos = path.stat().st_size
        self.slider.configure(from_=0, to=max(0, len(frames) - 1))
        self.index = max(0, len(frames) - 1)
        self.slider.set(self.index)
        self._update_frame_label()
        self._set_status(f"live · {len(self.frames)} frames" if frames
                         else "live · waiting for 09:30 ET open")
        self.redraw()
        self._live_job = self.root.after(2000, self._live_tick)

    def _live_tick(self) -> None:
        """Append new archive frames. Grow the count in place; do not refresh."""
        self._live_job = None
        if self._closed:
            return
        added = False
        try:
            path = self._archive_file()
            if path.exists():
                size = path.stat().st_size
                if size < self._archive_pos:      # file replaced/rotated
                    self._archive_pos = 0
                if size > self._archive_pos:
                    with path.open(encoding="utf-8") as fh:
                        fh.seek(self._archive_pos)
                        for line in fh:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                frame = self._archive_to_frame(json.loads(line))
                            except ValueError:
                                continue
                            if frame.get("ts_iso") and in_session_open(frame["ts_iso"]):
                                self.frames.append(frame)
                                added = True
                        self._archive_pos = fh.tell()
        except Exception:
            pass
        if added:
            if self.centre is None:
                self._set_session_scale()
            self.ndf_buckets = ndf_by_minute(self.frames)
            self._prepare_series()
            # Only the counter grows. No redraw, current frame unchanged — the
            # dashboard does not refresh. Only "follow" mode redraws.
            self.slider.configure(to=max(0, len(self.frames) - 1))
            self._update_frame_label()
            self._set_status(f"live · {len(self.frames)} frames")
            if self._following:
                self.index = len(self.frames) - 1
                self.slider.set(self.index)
                self.request_redraw()
        self._live_job = self.root.after(2000, self._live_tick)

    def toggle_live(self) -> None:
        """Toggle FOLLOW: jump to the newest frame and keep pace with it."""
        following = not self._following
        self.pause()
        self._following = following
        self.live_btn.configure(
            text="⏸ follow" if self._following else "⏵ follow",
            fg=GREEN if self._following else FG_DIM)
        if self._following and self.frames:
            self.goto(len(self.frames) - 1, manual=False)

    def bump_span(self, d: int) -> None:
        self.span = max(2, min(60, self.span + d))
        self.span_var.set(self.span)
        self.redraw()

    def cycle_strip_scale(self) -> None:
        """Toggle sparkline scaling between the window and the whole session."""
        self.strip_scale = ("session" if self.strip_scale == "window"
                            else "window")
        self.draw_strips()

    def bump_strip_window(self, d: int) -> None:
        """Widen or narrow the sparkline zoom window."""
        self.strip_window = max(10, min(400, self.strip_window + d))
        self.draw_strips()

    def bump_focus(self, d: int) -> None:
        """Move the charted strike up/down the ladder."""
        a = self._analyse()
        if not a or not a["rows"]:
            return
        # Rows run high-to-low, so index-1 is the strike ABOVE on screen.
        # The Up arrow passes d=+1 and must move toward the top of the ladder.
        strikes = [b.get("strike") or 0 for b in a["rows"]]
        if self.focus_strike is None or self.focus_strike not in strikes:
            self.focus_strike = strikes[len(strikes) // 2]
        i = strikes.index(self.focus_strike) - d
        self.focus_strike = strikes[max(0, min(len(strikes) - 1, i))]
        self.draw_ladder()      # move the highlight marker
        self.draw_history()     # redraw the chart for the new strike

    def _on_strip_click(self, ev) -> None:
        """Jump to the frame under the cursor.

        Must invert the SAME mapping _draw_series uses: the plot starts after
        a left gutter (pad_x) and spans plot_w, not the whole canvas. Mapping
        ev.x across the full width put the cursor ~60px right of where the
        line actually was.
        """
        if not self.frames:
            return
        w = max(1, ev.widget.winfo_width())
        pad_x = 58
        plot_w = max(30, w - pad_x - 8)

        half = max(10, self.strip_window)
        lo_i = max(0, self.index - half)
        hi_i = min(len(self.frames) - 1, self.index + half)
        span = hi_i - lo_i
        if span <= 0:
            return

        frac = (ev.x - pad_x) / plot_w
        frac = max(0.0, min(1.0, frac))
        self.goto(lo_i + int(round(frac * span)))

    def _on_ladder_click(self, ev) -> None:
        """Click a ladder row to chart that strike in the history panel."""
        a = self._analyse()
        if not a or not a["rows"]:
            return
        row_h, _ = self._row_geometry()
        i = int(ev.y // row_h)
        if 0 <= i < len(a["rows"]):
            self.focus_strike = a["rows"][i].get("strike")
            self.draw_ladder()      # move the highlight marker
            self.draw_history()     # redraw the chart for the new strike

    # ── analysis ─────────────────────────────────────────────────────────
    def _visible_strikes(self) -> list[float]:
        """Integer strikes shown, anchored on the session centre.

        Anchoring on the centre (not the current spot) keeps rows fixed while
        you step, so a bar growing is visible as a change in place. Strikes
        are always whole numbers because that is what the vendor publishes.
        """
        if self.centre is None:
            return []
        lo = int(round(self.centre - self.span))
        hi = int(round(self.centre + self.span))
        return [float(s) for s in range(hi, lo - 1, -1)]

    def _analyse(self, frame: dict | None = None) -> dict | None:
        if not self.frames:
            return None
        f = frame if frame is not None else self.frames[self.index]
        if not usable_frame(f):
            return None
        spot = float(f["spot"])
        by_strike = {(b.get("strike") or 0): b for b in (f.get("bars") or [])}

        strikes = self._visible_strikes()
        # If the user capped the row count, keep the ones nearest spot.
        if self.max_rows:
            strikes = sorted(strikes, key=lambda s: abs(s - spot))
            strikes = sorted(strikes[:self.max_rows], reverse=True)

        rows = []
        for s in strikes:
            b = by_strike.get(s)
            rows.append({"strike": s, "total": total(b) if b else 0.0,
                          "missing": b is None or not finite(b.get("total"))})
        rows.sort(key=lambda b: b["strike"], reverse=True)

        pos = [r for r in rows if r["total"] > 0 and not r["missing"]]
        neg = [r for r in rows if r["total"] < 0 and not r["missing"]]
        magnet = max(pos, key=lambda b: b["total"]) if pos else None
        slope = min(neg, key=lambda b: b["total"]) if neg else None
        nearest = min(strikes, key=lambda s: abs(s - spot), default=None)

        # Gamma sign boundary: where the ladder crosses zero nearest to price.
        # The ladder is NOT monotonic (a negative strike can sit between two
        # positive ones), and the visible span may exclude the crossing, so
        # this scans the FULL chain rather than only the displayed rows.
        full = sorted([{"strike": b.get("strike") or 0, "total": total(b)}
                       for b in (f.get("bars") or [])
                       if finite(b.get("total")) and finite(b.get("strike"))],
                      key=lambda r: r["strike"])

        # Regime from the local ladder shape. The history API does not expose
        # the vendor's gamma flip, and the ladder is frequently one-signed
        # around price, so the useful read is: how many of the nearby strikes
        # are positive vs negative?
        #   all positive  -> fully pinned, dampening, fades work
        #   mixed         -> transition; the boundary below price matters
        #   all negative  -> amplifying, breakouts run
        near = [r for r in full if abs(r["strike"] - spot) <= 5.0]
        n_pos = sum(1 for r in near if r["total"] > 0)
        n_neg = sum(1 for r in near if r["total"] < 0)

        boundary = None
        below = [r for r in full if r["strike"] <= spot]
        for i in range(len(below) - 1, 0, -1):
            if below[i]["total"] < 0 <= below[i - 1]["total"]:
                boundary = below[i]["strike"]
                break
        if boundary is None:
            above = [r for r in full if r["strike"] > spot]
            for i in range(len(above) - 1):
                if above[i]["total"] >= 0 > above[i + 1]["total"]:
                    boundary = above[i + 1]["strike"]
                    break
        if boundary is not None and abs(boundary - spot) > 6.0:
            boundary = None

        return {"frame": f, "spot": spot, "rows": rows, "magnet": magnet,
                "slope": slope, "nearest": nearest, "boundary": boundary,
                "n_pos": n_pos, "n_neg": n_neg}

    def _bar_scale(self, a: dict) -> float:
        if self.baseline == "session":
            return self.session_scale
        peak = max((abs(r["total"]) for r in a["rows"]), default=0.0)
        return peak or 1.0

    # ── rendering ────────────────────────────────────────────────────────
    def request_redraw(self):
        if not self._closed and self._redraw_job is None:
            self._redraw_job = self.root.after(20, self._flush_redraw)

    def _flush_redraw(self):
        self._redraw_job = None
        if not self._closed:
            self.redraw()

    def _prepare_series(self):
        self._frame_times = [_et_hhmm(f.get("ts_iso")) for f in self.frames]
        self._net_series = [f["net_exposure"]/1e9 if finite(f.get("net_exposure")) else None
                            for f in self.frames]
        self._ndf_series = [self.ndf_buckets[t]/1e6 if t in self.ndf_buckets else None
                            for t in self._frame_times]

    def redraw(self) -> None:
        if self._closed:
            return
        self.draw_header()
        self.draw_ladder()
        self.draw_history()
        self.draw_strips()
        self.draw_read()

    def draw_header(self) -> None:
        a = self._analyse()
        if not a:
            frame = self.frames[self.index] if self.frames else {}
            self.hdr_time.configure(text=_et_hhmm(frame.get("ts_iso")))
            self.hdr_spot.configure(text="spot unavailable", fg=YELLOW)
            self.hdr_flip.configure(text="ladder unavailable", fg=FG_DIM)
            self.hdr_regime.configure(text="NO VALID SNAPSHOT", fg=YELLOW)
            net = frame.get("net_exposure")
            self.hdr_net.configure(text=f"NET GEX {net/1e9:+.2f}bn" if finite(net)
                                   else "NET GEX unavailable", fg=FG_DIM)
            self.hdr_delta.configure(text="")
            self.hdr_magnet.configure(text="")
            position = self.index+1 if self.frames else 0
            self.hdr_frame.configure(text=f"[{position}/{len(self.frames)}]")
            return
        f = a["frame"]
        t = _et_hhmm(f.get("ts_iso"))
        net = f["net_exposure"]/1e9 if finite(f.get("net_exposure")) else None
        prev = self.frames[self.index - 1] if self.index > 0 else None

        d_net = None
        if prev and net is not None and finite(prev.get("net_exposure")):
            d_net = net - prev["net_exposure"]/1e9

        spot = a["spot"]
        boundary = a.get("boundary")

        # Regime from the nearby ladder shape.
        n_pos, n_neg = a.get("n_pos", 0), a.get("n_neg", 0)
        if n_neg == 0 and n_pos:
            regime, regime_colour = f"ALL POSITIVE ({n_pos})  pinned", GREEN
        elif n_pos == 0 and n_neg:
            regime, regime_colour = f"ALL NEGATIVE ({n_neg})  trending", RED
        elif boundary is not None:
            gap = spot - boundary
            if abs(gap) < 0.30:
                regime, regime_colour = f"AT BOUNDARY {boundary:.0f}", YELLOW
            elif gap > 0:
                regime, regime_colour = (f"ABOVE BOUNDARY {boundary:.0f} "
                                         f"({gap:+.2f})"), GREEN
            else:
                regime, regime_colour = (f"BELOW BOUNDARY {boundary:.0f} "
                                         f"({gap:+.2f})"), RED
        else:
            regime, regime_colour = f"MIXED ({n_pos}+/{n_neg}-)", FG_DIM

        net_colour = GREEN if d_net is not None and d_net > 0.005 else (
            RED if d_net is not None and d_net < -0.005 else FG_DIM)

        self.hdr_time.configure(text=f" {t} ")
        self.hdr_spot.configure(text=f"spot {spot:.2f}", fg=FG)
        self.hdr_flip.configure(
            text=f"shape {n_pos}+/{n_neg}-", fg=regime_colour)
        self.hdr_regime.configure(text=f"{regime}", fg=regime_colour)
        self.hdr_net.configure(text=f"NET GEX {net:+.2f}bn" if net is not None
                              else "NET GEX unavailable",
                              fg=GREEN if net is not None and net > 0 else (
                                  RED if net is not None and net < 0 else FG_DIM))
        self.hdr_delta.configure(text=f"{d_net:+.2f}" if d_net is not None else "",
                                 fg=net_colour)

        mag = a["magnet"]
        if mag:
            self.hdr_magnet.configure(
                text=f"magnet {mag['strike']:.0f}  {mag['total'] / 1e6:+,.0f}M",
                fg=GREEN)
        else:
            self.hdr_magnet.configure(text="magnet —", fg=FG_DIM)

        self.hdr_frame.configure(
            text=f"[{self.index + 1}/{len(self.frames)}]")

    def _row_geometry(self) -> tuple[float, float]:
        """Return (row_height, width) for the ladder, matching draw_ladder().

        Click hit-testing must use the SAME maths as the renderer, otherwise
        rows that stretch to fill the panel are only clickable in the top few
        pixels of the canvas.

        Row height is always exactly h / n. Using `max(min_height, h/n)` let
        the total exceed the canvas whenever the minimum was binding (14 rows
        at 34px = 476 in a 458px canvas), which clipped the last row.
        """
        w = max(400, self.ladder.winfo_width())
        h = max(120, self.ladder.winfo_height())
        rows = self._analyse()
        n = len(rows["rows"]) if rows else 1
        return h / max(1, n), w

    def draw_ladder(self) -> None:
        c = self.ladder
        c.delete("all")
        a = self._analyse()
        if not a:
            c.create_text(12, 25, text="No valid spot/strike map in this recorded frame",
                          anchor="w", fill=YELLOW, font=self.mono)
            return
        rows = a["rows"]
        if not rows:
            return

        row_h, w = self._row_geometry()

        label_w = 0.11 * w
        value_w = 0.14 * w
        tag_w = 0.24 * w
        bar_x = label_w + value_w
        bar_area = max(60, w - bar_x - tag_w - 8)
        scale = self._bar_scale(a)

        spot = a["spot"]
        for i, b in enumerate(rows):
            strike = b["strike"]
            t = b["total"]
            y = i * row_h
            colour = GREEN if t > 0 else RED
            is_spot = strike == a["nearest"]

            if is_spot:
                c.create_rectangle(0, y, w, y + row_h, fill=SPOT_ROW,
                                   outline="")
            elif i % 2:
                c.create_rectangle(0, y, w, y + row_h, fill=STRIPE,
                                   outline="")

            mid_y = y + row_h / 2
            c.create_text(6, mid_y, anchor="w", text=f"{strike:,.1f}",
                          fill=WHITE if is_spot else FG, font=self.mono)
            if b["missing"]:
                c.create_text(bar_x - 6, mid_y, anchor="e", text="—",
                              fill=FG_DIM, font=self.mono)
                continue
            c.create_text(bar_x - 6, mid_y, anchor="e",
                          text=f"{t / 1e6:+,.0f}M", fill=colour,
                          font=self.mono)

            blen = int(min(1.0, abs(t) / scale) * bar_area)
            if blen > 0:
                pad_y = max(2, row_h * 0.18)
                c.create_rectangle(bar_x, y + pad_y, bar_x + blen,
                                   y + row_h - pad_y, fill=colour,
                                   outline="")

            tag, tag_colour = "", FG_DIM
            if is_spot:
                tag, tag_colour = f"◄ SPOT ({spot - strike:+.2f})", YELLOW
            elif a["magnet"] and strike == a["magnet"]["strike"]:
                tag_colour = GREEN
                if abs(t) < self.magnet_floor:
                    tag = f"[max +{t / 1e6:,.0f}M · weak]"
                else:
                    tag = "[+ MAGNET]"
            elif a["slope"] and strike == a["slope"]["strike"]:
                tag, tag_colour = "[− SLOPE]", RED

            if tag:
                c.create_text(bar_x + blen + 8, mid_y, anchor="w",
                              text=tag, fill=tag_colour,
                              font=self.mono_small)

            if self.focus_strike is not None and strike == self.focus_strike:
                c.create_rectangle(0, y, 3, y + row_h, fill=CYAN,
                                   outline="")

            # Gamma sign boundary: dashed rule where the ladder turns from
            # negative (below) to positive (above). This is a proxy for the
            # vendor's gamma flip, which the history API does not expose.
            if a.get("boundary") is not None and strike == a["boundary"]:
                c.create_line(0, y + row_h, w, y + row_h,
                              fill=YELLOW, dash=(6, 4), width=2)
                c.create_text(w - 6, y + row_h - 4, anchor="se",
                              text=f"boundary {a['boundary']:.0f}",
                              fill=YELLOW, font=self.mono_small)

        c.configure(scrollregion=(0, 0, w, len(rows) * row_h))

    def draw_history(self) -> None:
        c = self.hist
        c.delete("all")
        if not self.frames:
            return
        a = self._analyse()
        if not a or not a["rows"]:
            return
        if self.focus_strike is None:
            self.focus_strike = a["nearest"] or a["rows"][0]["strike"]

        strike = self.focus_strike
        series = self._strike_series.setdefault(strike, [])
        # Extend lazily for today's archive; never rescan the full session on each keypress.
        for f in self.frames[len(series):]:
            v = None
            for b in (f.get("bars") or []):
                if (b.get("strike") or 0) == strike:
                    v = b.get("total") if finite(b.get("total")) else None
                    break
            series.append(v)

        self.hist_title.configure(
            text=f"  STRIKE HISTORY · {strike:.1f}   (↑/↓ or click a row)")

        w = max(120, c.winfo_width())
        h = max(80, c.winfo_height())
        # Side margins keep the labels from sitting on the plot edge; the
        # chart is plotted over the inner box so max/min text never overlaps
        # the line at wide aspect ratios.
        pad_x, pad_top, pad_bot = 62, 22, 22

        valid = [v for v in series if v is not None]
        if not valid:
            c.create_text(12, 25, text="No saved exposures for this strike", anchor="w",
                          fill=YELLOW, font=self.mono_small)
            return
        lo, hi = min(valid), max(valid)
        if lo == hi:
            lo, hi = lo - 1, hi + 1
        span = hi - lo
        plot_w = max(40, w - pad_x * 2)
        plot_h = max(30, h - pad_top - pad_bot)

        def x_of(i: int) -> float:
            return pad_x + (i / max(1, len(series) - 1)) * plot_w

        def y_of(v: float) -> float:
            return pad_top + ((hi - v) / span) * plot_h

        # zero baseline when the series crosses it
        if lo < 0 < hi:
            c.create_line(pad_x, y_of(0), pad_x + plot_w, y_of(0), fill=GRID)

        pts = []
        for i, v in enumerate(series):
            if v is None:
                if len(pts) >= 4:
                    c.create_line(*pts, fill=CYAN, width=2)
                pts = []
                continue
            pts.extend([x_of(i), y_of(v)])
        if len(pts) >= 4:
            current = series[self.index]
            fill = GREEN if current is not None and current >= 0 else RED
            c.create_line(*pts, fill=fill, width=2)

        if series[self.index] is not None:
            i = min(self.index, len(series) - 1)
            x, y = x_of(i), y_of(series[i])
            c.create_line(x, pad_top - 6, x, pad_top + plot_h + 6,
                          fill=CYAN, dash=(2, 4))
            c.create_oval(x - 4, y - 4, x + 4, y + 4, fill=CYAN, outline="")

        # Right-aligned in the left gutter, clamped inside the canvas so the
        # extremes never draw off the edge.
        for val, y in ((hi, y_of(hi)), (lo, y_of(lo))):
            ty = max(8, min(h - pad_bot, y))
            c.create_text(pad_x - 8, ty, anchor="e",
                          text=f"{val / 1e6:+,.0f}M", fill=FG_DIM,
                          font=self.mono_small)

        # time axis: first / middle / last stamps
        if self.frames:
            stamps = self._frame_times
            last = len(stamps) - 1
            for i, anchor in ((0, "sw"), (len(stamps) // 2, "s"), (last, "se")):
                if 0 <= i < len(stamps):
                    c.create_text(x_of(i), h - 3, anchor=anchor,
                                  text=stamps[i], fill=FG_DIM,
                                  font=self.mono_small)

    def draw_strips(self) -> None:
        if not self.frames:
            self.net_canvas.delete("all")
            self.ndf_canvas.delete("all")
            return
        self._draw_series(
            self.net_canvas,
            self._net_series,
            lambda v: f"{v:+.2f}bn")
        # None (not 0.0) where the vendor history is truncated: a missing
        # sample must read as a gap, not as a flat zero line.
        self._draw_series(self.ndf_canvas, self._ndf_series,
                          lambda v: f"{v:+,.0f}M" if v is not None else "—")

    def _draw_series(self, c: tk.Canvas, series: list[float], fmt) -> None:
        c.delete("all")
        if not series:
            return
        w = max(120, c.winfo_width())
        h = max(30, c.winfo_height())

        # Plot a WINDOW around the cursor, not the whole session. A full-day
        # series in a 110px strip is a flat line in the middle; zooming to
        # +/- `self.strip_window` frames makes the local shape readable.
        n_all = len(series)
        half = max(10, self.strip_window)
        lo_i = max(0, self.index - half)
        hi_i = min(n_all - 1, self.index + half)
        seg = series[lo_i:hi_i + 1]
        if len(seg) < 2:
            return

        # Left gutter for the value labels; bottom gutter for the time axis.
        pad_x, pad_top, pad_bot = 58, 14, 16
        plot_w = max(30, w - pad_x - 8)
        plot_h = max(16, h - pad_top - pad_bot)

        # Y-scale: either the visible window (local detail) or the whole
        # session (comparable across time). The session view matters because
        # NET GEX ranges from ~0bn in the morning to ~90bn by the close, so
        # window-scaling makes an early 5bn move look identical to a late
        # 40bn one.
        if self.strip_scale == "session":
            full = [v for v in series if v is not None]
            src = full or [v for v in seg if v is not None]
        else:
            src = [v for v in seg if v is not None]
        if not src:
            c.create_text(w / 2, h / 2, text="(no data in this window)",
                          fill=FG_DIM, font=self.mono_small)
            return
        lo, hi = min(src), max(src)
        if lo == hi:
            lo, hi = lo - 1, hi + 1
        rng = hi - lo

        def x_of(i: int) -> float:
            return pad_x + (i / max(1, len(seg) - 1)) * plot_w

        def y_of(v: float) -> float:
            return pad_top + ((hi - v) / rng) * plot_h

        if lo < 0 < hi:
            c.create_line(pad_x, y_of(0), pad_x + plot_w, y_of(0), fill=GRID)

        # Vertical gridlines every 15 minutes so the reader can place a point
        # in time. Two edge stamps alone were not enough.
        stamps_all = self._frame_times
        if len(stamps_all) == n_all:
            last_lbl = -99
            for i in range(lo_i, hi_i + 1):
                mm = stamps_all[i]
                if len(mm) < 5 or not mm.endswith(("00", "15", "30", "45")):
                    continue
                minute = int(mm[:2]) * 60 + int(mm[3:5])
                if minute - last_lbl < 10:
                    continue
                last_lbl = minute
                x = x_of(i - lo_i)
                c.create_line(x, pad_top, x, pad_top + plot_h,
                              fill=GRID, dash=(2, 4))
                c.create_text(x, h - 3, anchor="s", text=mm,
                              fill=FG_DIM, font=self.mono_small)

        # Break the line wherever data is missing, rather than drawing a
        # straight segment across the gap. `series` uses None for no-data.
        run: list[float] = []
        for i, v in enumerate(seg):
            if v is None:
                if len(run) >= 4:
                    c.create_line(*run, fill=CYAN, width=1)
                run = []
                continue
            run.extend([x_of(i), y_of(v)])
        if len(run) >= 4:
            c.create_line(*run, fill=CYAN, width=1)

        # Cursor marker at its position within the window.
        cur = self.index - lo_i
        if 0 <= cur < len(seg) and seg[cur] is not None:
            x, y = x_of(cur), y_of(seg[cur])
            c.create_line(x, pad_top - 4, x, pad_top + plot_h + 4,
                          fill=YELLOW, width=1)
            c.create_oval(x - 3, y - 3, x + 3, y + 3, fill=YELLOW, outline="")

        # Axis labels: high / low of the window, and the current value.
        c.create_text(pad_x - 6, pad_top, anchor="ne", text=f"{hi:,.2f}",
                      fill=FG_DIM, font=self.mono_small)
        c.create_text(pad_x - 6, pad_top + plot_h, anchor="se",
                      text=f"{lo:,.2f}", fill=FG_DIM, font=self.mono_small)
        cur_v = seg[cur] if 0 <= cur < len(seg) else None
        c.create_text(w - 6, pad_top, anchor="ne",
                      text=fmt(cur_v) if cur_v is not None else "no data",
                      fill=WHITE if cur_v is not None else YELLOW,
                      font=self.mono_small)

        # Time stamps at the window edges.
        stamps = self._frame_times
        if stamps and len(stamps) == n_all:
            c.create_text(pad_x, h - 3, anchor="sw", text=stamps[lo_i],
                          fill=FG_DIM, font=self.mono_small)
            c.create_text(pad_x + plot_w, h - 3, anchor="se",
                          text=stamps[hi_i], fill=FG_DIM,
                          font=self.mono_small)

    def draw_read(self) -> None:
        a = self._analyse()
        if not a:
            self.read.configure(text="Recorded data unavailable here; missing values are not zero.")
            return
        spot = a["spot"]
        lines = []
        mag = a["magnet"]
        if mag:
            strength = mag["total"]
            dist = mag["strike"] - spot
            weak = abs(strength) < self.magnet_floor
            label = (f"max +{strength / 1e6:,.0f}M"
                     if weak else f"MAGNET {strength / 1e6:+,.0f}M")
            if dist > 0.05:
                lines.append(f"{label} at {mag['strike']:.2f} — "
                             f"{dist:+.2f} ABOVE spot")
            elif dist < -0.05:
                lines.append(f"{label} at {mag['strike']:.2f} — "
                             f"{dist:+.2f} BELOW spot")
            else:
                lines.append(f"{label} at {mag['strike']:.2f} — spot is AT it")

        back = self.index - 15
        if back >= 0:
            pa = self._analyse(self.frames[back])
            if pa and pa["magnet"] and mag:
                if pa["magnet"]["strike"] != mag["strike"]:
                    lines.append(f"▲ max strike moved "
                                 f"{pa['magnet']['strike']:.0f} → "
                                 f"{mag['strike']:.0f} over 15 frames")
                else:
                    p0 = pa["magnet"]["total"] or 1
                    pct = (mag["total"] - p0) / abs(p0) * 100
                    lines.append(f"same strike 15 frames ago: {pct:+.0f}%")

        ts = _et_hhmm(a["frame"].get("ts_iso"))
        ndf_now = self.ndf_buckets.get(ts)
        if ndf_now is not None:
            lines.append(f"NDF {ndf_now / 1e6:+,.0f}M (1-min mean)")
        elif self.ndf_buckets:
            lines.append(f"NDF — no sample at {ts} "
                         f"(source: {self._ndf_source})")
        else:
            lines.append(f"NDF unavailable ({self._ndf_source})")

        self.read.configure(text="\n".join(lines))


def _print_sessions(symbol: str) -> int:
    """CLI: list every session the replay window can open."""
    arch = set(_archive_dates(symbol))
    dates = fetch_sessions(symbol)
    if not dates:
        print(f"No sessions available for {symbol.upper()}.")
        return 1
    print(f"{symbol.upper()} — {len(dates)} session(s), newest first")
    for date in dates:
        if date in arch:
            path = Path("data") / f"gex_archive_{symbol.upper()}_{date}.jsonl"
            try:
                note = f"archive · {path.stat().st_size / 1e6:.1f} MB"
            except OSError:
                note = "archive"
        else:
            note = "vendor history only"
        print(f"  {date}   {note}")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbol", default="QQQ")
    ap.add_argument("--date", default=None, help="YYYY-MM-DD (default: latest)")
    ap.add_argument("--span", type=int, default=8, help="Strikes each side")
    ap.add_argument("--font", type=int, default=11)
    ap.add_argument("--focus", type=float, default=None,
                    help="Strike to chart in the history panel")
    ap.add_argument("--magnet-floor", type=float, default=1_000.0,
                    help="Min |GEX| in millions for a strike to count as a "
                         "real magnet (default 1000)")
    ap.add_argument("--baseline", default="fixed",
                    choices=["fixed", "session", "frame"],
                    help="Bar scale: 'fixed' uses the magnet floor as the "
                         "full-width value (comparable across days); "
                         "'session' scales to the day's peak; 'frame' "
                         "rescales every frame (amplifies noise).")
    ap.add_argument("--rows", type=int, default=0,
                    help="Max ladder rows (0 = fill the panel)")
    ap.add_argument("--list", action="store_true",
                    help="Print the sessions available for replay and exit")
    args = ap.parse_args()

    load_dotenv()

    if args.list:
        raise SystemExit(_print_sessions(args.symbol))

    root = tk.Tk()
    ReplayWindow(root, args.symbol, args.date, args.span, args.font,
                 args.magnet_floor * 1e6, baseline=args.baseline,
                 rows=args.rows)
    root.mainloop()


if __name__ == "__main__":
    main()
