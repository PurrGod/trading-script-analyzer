"""Separate, cache-only expiry GEX + session NDF window. Never contacts a vendor."""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from tkinter import Canvas, Label, PanedWindow, Scrollbar, StringVar, Tk, ttk
from tkinter import font as tkfont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.data.gex_expiry import (  # noqa: E402
    front_week_expiry,
    ladder,
    snapshot_day,
    summary,
    week_start,
)
from src.data.gexfocus import ET, SUPPORTED, number, timestamp  # noqa: E402
from src.data.weekly_gex_store import WeeklyGexStore  # noqa: E402

BG, PANEL, FG, DIM = "#1a1a1a", "#222222", "#d8d8d8", "#8a8a8a"
POS, NEG, CYAN, YELLOW = "#b4a3e0", "#7fb2d9", "#56b6c2", "#e5c07b"
GRID, SPOT_ROW = "#333333", "#2d3b4a"


def exposure(value):
    if value is None:
        return "—"
    for scale, unit in ((1e9, "bn"), (1e6, "M"), (1e3, "K")):
        if abs(value) >= scale:
            return f"{value/scale:+.2f}{unit}"
    return f"{value:+.0f}"


def et_time(value):
    parsed = timestamp(value)
    return parsed.astimezone(ET).strftime("%Y-%m-%d %H:%M:%S ET") if parsed else "unknown"


def read_watch(symbol):
    try:
        data = json.loads((Path("data")/f"gex_live_{symbol}.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def display_spot(frame, state, *, frozen=False, now=None):
    """Fresh watch quote only in latest mode; historical captures keep their own spot."""
    now = now or datetime.now(UTC)
    source, written = timestamp(state.get("flow_as_of")), timestamp(state.get("written_at"))
    price = number(state.get("price"))
    if (not frozen and str(state.get("symbol", "")).upper() == frame["symbol"]
            and state.get("flow_stale") is False and price is not None and price > 0
            and source and written
            and all(0 <= (now-t).total_seconds() <= 30 for t in (source, written))):
        return price, f"WATCH spot · {et_time(source.isoformat())}"
    return frame["spot"], f"MAP spot · {et_time(frame['source_ts'])} (cached)"


class CanvasItems:
    """Reuse Tk canvas objects; resizing changes geometry, not hundreds of objects."""
    def __init__(self, canvas):
        self.canvas, self.items, self.used = canvas, {}, set()

    def begin(self):
        self.used.clear()

    def put(self, key, kind, coords, **options):
        self.used.add(key)
        coords = tuple(coords)
        previous = self.items.get(key)
        if previous is None:
            item = getattr(self.canvas, "create_"+kind)(*coords, **options)
        else:
            item, old_coords, old_options = previous
            if coords != old_coords:
                self.canvas.coords(item, *coords)
            changed = {k: v for k, v in options.items() if old_options.get(k) != v}
            if changed:
                self.canvas.itemconfigure(item, **changed)
        self.items[key] = (item, coords, options)
        return item

    def end(self):
        for key in set(self.items)-self.used:
            self.canvas.delete(self.items.pop(key)[0])


class StrikeProfile(ttk.Frame):
    """Fixed headings, signed bars and a spot line; preserve scroll between updates."""
    def __init__(self, parent, font):
        super().__init__(parent)
        self.font = font
        self.measured_font = tkfont.Font(master=self, font=font)
        self.rows, self.spot = [], None
        self.center_pending = True
        self.signature = None
        self.resize_job = None
        self.rows_key = ()
        self.layout_columns()
        self.head = Canvas(self, bg=BG, height=26, highlightthickness=0)
        self.head.pack(fill="x")
        wrap = ttk.Frame(self)
        wrap.pack(fill="both", expand=True)
        self.canvas = Canvas(wrap, bg=BG, highlightthickness=0)
        self.head_items, self.items = CanvasItems(self.head), CanvasItems(self.canvas)
        self.scroll = Scrollbar(wrap, orient="vertical", command=self.canvas.yview,
                                width=10, bd=0, relief="flat", highlightthickness=0,
                                troughcolor=BG, background=GRID, activebackground=NEG,
                                elementborderwidth=0, borderwidth=0)
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.scroll.pack(side="right", fill="y", padx=(0, 2), pady=4)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda event: self.request_render())
        self.canvas.bind("<Map>", lambda event: self.request_render())
        self.bind("<Destroy>", self.destroy_render, add="+")
        self.canvas.bind("<MouseWheel>", lambda e: self.canvas.yview_scroll(
            -int(e.delta/120), "units"))
        self.canvas.bind("<Button-4>", lambda e: self.canvas.yview_scroll(-3, "units"))
        self.canvas.bind("<Button-5>", lambda e: self.canvas.yview_scroll(3, "units"))

    def set_data(self, rows, spot):
        self.rows, self.spot = rows, spot
        if tuple(rows) != self.rows_key:
            self.rows_key = tuple(rows)
            self.layout_columns()
        self.render()

    def request_render(self):
        if self.resize_job is None:
            self.resize_job = self.after_idle(self.flush_render)

    def flush_render(self):
        self.resize_job = None
        self.render()

    def destroy_render(self, event):
        if event.widget is self and self.resize_job is not None:
            self.after_cancel(self.resize_job)
            self.resize_job = None

    def layout_columns(self):
        """Measure headers AND all displayed values, including K/M/bn suffixes."""
        headings = ("STRIKE", "SELECTED", "0DTE", "WEEK")
        texts = [[heading] for heading in headings]
        for strike, value, zero_dte, week in self.rows:
            for bucket, text in zip(texts, (f"{strike:.1f}", exposure(value),
                                            exposure(zero_dte), exposure(week)), strict=True):
                bucket.append(text)
        left, columns = 8, []
        for index, (heading, values) in enumerate(zip(headings, texts, strict=True)):
            width = max(self.measured_font.measure(text) for text in values)+24
            columns.append((left if index == 0 else left+width-12,
                            heading, "w" if index == 0 else "e"))
            left += width
        self.columns = columns
        self.bar_left = left+12
        bar_width = max(160, self.measured_font.measure("− GEX   |   + GEX")+20)
        self.minimum_width = self.bar_left+bar_width+28  # right margin + scrollbar

    def center_spot(self):
        if not self.rows or self.spot is None:
            return
        index = min(range(len(self.rows)), key=lambda i: abs(self.rows[i][0]-self.spot))
        height = len(self.rows)*self.row_height+12
        offset = (index*self.row_height-self.canvas.winfo_height()/2)/height
        self.canvas.yview_moveto(max(0, offset))

    def center_when_ready(self):
        # A minimized canvas can report a size but ignore scrolling. Keep the
        # initial-center request pending until it is actually mapped/viewable.
        if (self.center_pending and self.rows and self.canvas.winfo_height() > 20
                and self.canvas.winfo_viewable()):
            self.center_spot()
            self.center_pending = False
            return True
        return False

    def render(self):
        width = max(self.minimum_width-16, self.canvas.winfo_width())
        key = (tuple(self.rows), self.spot, width)
        if key == self.signature:
            self.center_when_ready()
            return
        self.signature = key
        view = self.canvas.yview()
        self.items.begin()
        self.head_items.begin()
        self.row_height = self.font[1]+13
        bar_left, bar_right = self.bar_left, width-12
        zero = (bar_left+bar_right)/2
        for column, (x, text, anchor) in enumerate(self.columns):
            self.head_items.put(f"header_{column}", "text", (x, 13), text=text, fill=CYAN,
                                font=self.font, anchor=anchor, tags=(f"header_{column}",))
        self.head_items.put("legend", "text", (zero, 13), text="− GEX   |   + GEX",
                            fill=CYAN, font=self.font, anchor="center")
        height = len(self.rows)*self.row_height+12
        self.canvas.configure(scrollregion=(0, 0, width, height))
        max_value = max((abs(r[1]) for r in self.rows if r[1] is not None), default=0) or 1.
        nearest = min((r[0] for r in self.rows), key=lambda s: abs(s-self.spot), default=None
                      ) if self.spot is not None else None
        for i, (strike, value, zero_dte, week) in enumerate(self.rows):
            y = 6+i*self.row_height
            if strike == nearest:
                item = self.items.put("spot_background", "rectangle",
                                      (0, y, width, y+self.row_height), fill=SPOT_ROW, outline="")
                self.canvas.tag_lower(item)
            color = POS if value is not None and value > 0 else NEG if value else DIM
            cells = (f"{strike:.1f}", exposure(value), exposure(zero_dte), exposure(week))
            for column, ((x, _, anchor), text) in enumerate(zip(self.columns, cells, strict=True)):
                ink = FG if column == 0 else color if column == 1 else DIM
                self.items.put(f"cell:{strike}:{column}", "text", (x, y+self.row_height/2),
                               text=text, anchor=anchor, fill=ink, font=self.font,
                               tags=(f"cell_{i}_{column}",))
            if value is not None:
                end = zero+value/max_value*(bar_right-bar_left)/2
                self.items.put(f"bar:{strike}", "rectangle",
                               (min(zero, end), y+4, max(zero, end), y+self.row_height-4),
                               fill=color, outline="", tags=("gex_bar",))
        self.items.put("axis", "line", (zero, 0, zero, height), fill=GRID)
        if self.rows and self.spot is not None:
            strikes = [r[0] for r in self.rows]
            index = float(strikes.index(nearest))
            for i in range(len(strikes)-1):
                if strikes[i] >= self.spot >= strikes[i+1]:
                    index = i+(strikes[i]-self.spot)/(strikes[i]-strikes[i+1])
                    break
            y = 6+(index+.5)*self.row_height
            outside = (" (outside map range)"
                       if not min(strikes) <= self.spot <= max(strikes) else "")
            self.items.put("spot_line", "line", (0, y, width, y), fill=YELLOW,
                           dash=(4, 3), tags=("spot",))
            self.items.put("spot_label", "text", (bar_right, y-7),
                           text=f"◄ SPOT {self.spot:.2f}{outside}", anchor="se",
                           fill=YELLOW, font=self.font, tags=("spot",))
            self.canvas.tag_raise("spot")
        self.items.end()
        self.head_items.end()
        if not self.center_when_ready() and view:
            self.canvas.yview_moveto(view[0])


class WeeklyGexWindow:
    def __init__(self, root, symbol="QQQ", *, cache="data/gex_weekly.sqlite", font=11):
        self.root, self.store = root, WeeklyGexStore(cache)
        self.symbol = symbol.upper()
        self.job = None
        self.chart_job = None
        self.wrap_job = None
        self._dragging = False
        self._cache_key = None
        self._sessions_view = None
        self._chart_data_key = None
        self._chart_signature = None
        self._pane_min_width = None
        self.closed = False
        self.labels = []
        self.view = {}
        self.snapshot_ids = {"Latest cached": None}
        self.week = StringVar(root)
        self.snapshot = StringVar(root, value="Latest cached")
        self.scope = StringVar(root)
        self.day = StringVar(root)
        root.title(f"Weekly GEX + NDF · {self.symbol} · cached context")
        root.configure(bg=BG)
        root.geometry("1280x900")
        root.minsize(980, 680)
        self.font = ("monospace", max(9, min(font, 18)))
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("Weekly.Treeview", background=PANEL, fieldbackground=PANEL,
                        foreground=FG, font=self.font, rowheight=max(23, font+10),
                        borderwidth=0, relief="flat", bordercolor=BG,
                        lightcolor=BG, darkcolor=BG)
        style.configure("Weekly.Treeview.Heading", background=BG, foreground=CYAN,
                        font=self.font, relief="flat", borderwidth=0,
                        bordercolor=GRID, lightcolor=BG, darkcolor=BG)
        style.map("Weekly.Treeview", background=[("selected", "#344353")])
        style.map("Weekly.Treeview.Heading", background=[("active", GRID)])
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=FG)
        style.configure("TButton", background=GRID, foreground=FG, bordercolor=BG,
                        lightcolor=BG, darkcolor=BG)
        style.map("TButton", background=[("active", SPOT_ROW)])
        style.configure("TCombobox", fieldbackground=PANEL, background=GRID,
                        foreground=FG, arrowcolor=CYAN, bordercolor=BG,
                        lightcolor=BG, darkcolor=BG)
        style.map("TCombobox", fieldbackground=[("readonly", PANEL)],
                  foreground=[("readonly", FG)], selectbackground=[("readonly", SPOT_ROW)])
        style.configure("Vertical.TScrollbar", background=GRID, troughcolor=BG,
                        arrowcolor=NEG, bordercolor=BG, lightcolor=GRID, darkcolor=GRID)
        for option, value in (("background", PANEL), ("foreground", FG),
                               ("selectBackground", SPOT_ROW), ("selectForeground", FG)):
            root.option_add(f"*TCombobox*Listbox.{option}", value)
        controls = ttk.Frame(root)
        controls.pack(fill="x", padx=10, pady=8)
        self.week_box = self.combo(controls, "Week starting", self.week, 12, self.select_week)
        self.snap_box = self.combo(controls, "Saved map", self.snapshot, 38, self.refresh)
        self.scope_box = self.combo(controls, "Expiry / scope", self.scope, 15, self.draw)
        ttk.Button(controls, text="Read cache", command=self.refresh).pack(side="left", padx=8)
        self.header = self.label(root, "Loading saved context…", CYAN)
        self.header.pack(fill="x", padx=12)
        self.spot_label = self.label(root, "SPOT —", YELLOW)
        self.spot_label.configure(font=("monospace", self.font[1]+2, "bold"))
        self.spot_label.pack(fill="x", padx=12, pady=4)
        self.warning = self.label(root, "", YELLOW)
        self.warning.pack(fill="x", padx=12, pady=4)
        self.expiry_table = self.table(root, ("Expiry", "Net", "Positive", "Negative"), height=5)
        self.expiry_table.pack(fill="x", padx=10)
        self.body = PanedWindow(root, orient="horizontal", bg=GRID, bd=0,
                                sashwidth=8, sashpad=3, sashrelief="flat",
                                showhandle=True, handlesize=10, opaqueresize=False,
                                proxybackground=GRID, proxyborderwidth=0, proxyrelief="flat",
                                sashcursor="sb_h_double_arrow")
        self.body.pack(fill="both", expand=True, padx=10, pady=8)
        left, right = self.left, self.right = ttk.Frame(self.body), ttk.Frame(self.body)
        self.body.add(left, minsize=400, stretch="always")
        self.body.add(right, minsize=280, stretch="always")
        self._sash_initialized = False
        self.body.bind("<Configure>", self.initial_sash, add="+")
        self.body.bind("<ButtonPress-1>", self.sash_press, add="+")
        self.body.bind("<ButtonRelease-1>", self.sash_release, add="+")
        left.bind("<Configure>", self.resize, add="+")
        right.bind("<Configure>", self.resize, add="+")
        self.label(left, "STRIKE PROFILE · bars = selected expiry/scope", CYAN).pack(fill="x")
        self.profile = StrikeProfile(left, self.font)
        self.profile.pack(fill="both", expand=True)
        ttk.Button(left, text="Center spot", command=self.profile.center_spot).pack(anchor="w")
        self.label(right, "SESSION NDF · all expiries, NOT Friday-specific flow",
                   CYAN).pack(fill="x")
        self.ndf_table = self.table(right, ("Session", "Last NDF", "ET time", "Source"), height=6)
        self.ndf_table.pack(fill="x")
        day_controls = ttk.Frame(right)
        day_controls.pack(fill="x", pady=5)
        self.day_box = self.combo(day_controls, "Chart session", self.day, 12, self.draw_chart)
        self.chart = Canvas(right, bg=PANEL, highlightthickness=0, height=240)
        self.chart_items = CanvasItems(self.chart)
        self.chart.pack(fill="both", expand=True)
        self.chart.bind("<Configure>", lambda event: self.request_chart())
        self.read = self.label(root, "", DIM)
        self.read.pack(fill="x", padx=12, pady=5)
        self.footer = self.label(root, "", DIM)
        self.footer.pack(fill="x", padx=12, pady=(0, 6))
        root.bind("<r>", self.refresh)
        root.bind("<q>", lambda event: root.destroy())
        root.bind("<Escape>", lambda event: root.destroy())
        root.bind("<Destroy>", self.destroy, add="+")
        root.bind("<Configure>", self.resize, add="+")
        self.refresh()

    def label(self, parent, text, color):
        label = Label(parent, text=text, bg=BG, fg=color, font=self.font,
                      anchor="w", justify="left", wraplength=1200)
        self.labels.append((label, parent is self.root))
        return label

    def resize(self, event):
        if event.widget in (self.root, self.left, self.right):
            self.request_wrap()

    def request_wrap(self):
        if not self._dragging and not self.closed and self.wrap_job is None:
            self.wrap_job = self.root.after_idle(self.wrap_labels)

    def wrap_labels(self):
        self.wrap_job = None
        for label, full in self.labels:
            width = self.root.winfo_width()-30 if full else label.master.winfo_width()-16
            width = max(250, width)
            if int(label.cget("wraplength")) != width:
                label.configure(wraplength=width)

    def sash_press(self, event):
        self._dragging = bool(self.body.identify(event.x, event.y))

    def sash_release(self, event):
        if self._dragging:
            self._dragging = False
            self.request_wrap()
            self.profile.request_render()
            self.request_chart()

    def request_chart(self):
        if not self._dragging and not self.closed and self.chart_job is None:
            self.chart_job = self.root.after_idle(self.flush_chart)

    def flush_chart(self):
        self.chart_job = None
        self.draw_chart()

    def initial_sash(self, event):
        if not self._sash_initialized and event.width > 500:
            self.body.sash_place(0, max(self.profile.minimum_width, int(event.width*.62)), 0)
            self._sash_initialized = True

    @staticmethod
    def combo(parent, text, variable, width, callback):
        ttk.Label(parent, text=text).pack(side="left", padx=(0, 4))
        box = ttk.Combobox(parent, textvariable=variable, state="readonly", width=width)
        box.pack(side="left", padx=(0, 10))
        box.bind("<<ComboboxSelected>>", lambda event: callback())
        return box

    @staticmethod
    def table(parent, columns, height):
        tree = ttk.Treeview(parent, columns=columns, show="headings", height=height,
                            style="Weekly.Treeview")
        for name in columns:
            tree.heading(name, text=name)
            tree.column(name, width=115, minwidth=70, anchor="e", stretch=True)
        return tree

    def destroy(self, event):
        if event.widget is self.root:
            self.closed = True
            for name in ("job", "chart_job", "wrap_job"):
                job = getattr(self, name)
                if job is not None:
                    self.root.after_cancel(job)
                    setattr(self, name, None)

    def select_week(self):
        self.snapshot.set("Latest cached")
        self.scope.set("")
        self.refresh()

    def refresh(self, event=None):
        if self.closed:
            return
        if self.job is not None:
            self.root.after_cancel(self.job)
        self.job = self.root.after(3000, self.refresh)
        if self._dragging:
            return  # Don't decode a week of cached NDF while the sash is being dragged.
        try:
            disk = []
            for path in (self.store.path, Path(str(self.store.path)+"-wal")):
                stat = path.stat() if path.exists() else None
                disk.append((stat.st_mtime_ns, stat.st_size) if stat else None)
            disk = tuple(disk)
            key = (disk, self.week.get(), self.snapshot.get())
            if key == self._cache_key and self.view:
                self.draw()  # Fresh watch spot/age labels; reuse unchanged cached data.
                return
            weeks = self.store.weeks(self.symbol)
            self.week_box.configure(values=weeks)
            if self.week.get() not in weeks:
                self.week.set(weeks[0] if weeks else "")
            if not weeks:
                self.header.configure(text=f"{self.symbol}: no weekly cache yet")
                empty = self.store.view(self.symbol, week_start(datetime.now(ET).date()))
                status = (empty.get("collector") or {}).get("status", "No captured map/flow")
                self.warning.configure(text=f"{status}. Run watch with weekly collection enabled, "
                                       "or: weeklycollect "
                                       f"{self.symbol} · this window never contacts the API")
                return
            snapshots = self.store.snapshots(self.symbol, self.week.get())
            self.snapshot_ids = {"Latest cached": None, **{
                f"#{s['id']} · {et_time(s['source_ts'])}": s["id"] for s in snapshots}}
            self.snap_box.configure(values=list(self.snapshot_ids))
            if self.snapshot.get() not in self.snapshot_ids:
                self.snapshot.set("Latest cached")
            self.view = self.store.view(self.symbol, self.week.get(),
                                        snapshot_id=self.snapshot_ids[self.snapshot.get()])
            self._cache_key = (disk, self.week.get(), self.snapshot.get())
            frame = self.view.get("map")
            choices = ([*frame["expirations"], "Week sum", "0DTE"] if frame else [])
            self.scope_box.configure(values=choices)
            if self.scope.get() not in choices:
                selected = (front_week_expiry(frame) or frame["expirations"][0]) if frame else ""
                self.scope.set(selected)
            self.draw()
        except Exception:
            self.warning.configure(text="Weekly cache unavailable/incomplete; "
                                   "previous view retained. "
                                   "No vendor request was made.")

    @staticmethod
    def replace_rows(tree, rows):
        signature = tuple((str(key), tuple(values), tag) for key, values, tag in rows)
        if getattr(tree, "_weekly_rows", None) == signature:
            return
        tree._weekly_rows = signature
        view = tree.yview()
        old = set(tree.get_children())
        for index, (key, values, tag) in enumerate(rows):
            key = str(key)
            if key in old:
                tree.item(key, values=values, tags=(tag,) if tag else ())
                old.remove(key)
            else:
                tree.insert("", "end", iid=key, values=values, tags=(tag,) if tag else ())
            tree.move(key, "", index)
        for key in old:
            tree.delete(key)
        if view:
            tree.yview_moveto(view[0])

    def draw(self):
        frame = self.view.get("map")
        if frame:
            day = snapshot_day(frame)
            frozen = self.snapshot_ids.get(self.snapshot.get()) is not None
            mode = "Historical capture" if frozen else "Latest cached"
            self.header.configure(text=f"{self.symbol} · {mode} · "
                                  f"map source {et_time(frame['source_ts'])} "
                                  f"· spot at map {frame['spot']:.2f}\n"
                                  f"First captured {et_time(self.view.get('observed_at'))} · "
                                  f"matrix unit: {frame['unit']} (vendor-declared)")
            spot, spot_source = display_spot(frame, read_watch(self.symbol), frozen=frozen)
            self.spot_label.configure(text=f"SPOT {spot:.2f} · {spot_source}")
            age = (datetime.now(UTC)-timestamp(frame["source_ts"])).total_seconds()
            status = (self.view.get("collector") or {}).get("status", "saved snapshot")
            caps = (self.view.get("collector") or {}).get("ndf_history") or {}
            cap_note = " · NDF history hit row cap: may be partial" if any(
                d.get("at_row_cap") for d in caps.values()) else ""
            self.warning.configure(text=f"{status} · map age {max(0, age)/60:.1f} min · "
                                   f"NDF has its own clock. Cached does not mean fresh.{cap_note}\n"
                                   "Aggregate comparison is UNVERIFIED: do not treat expiry sums "
                                   "as the intraday feed's total.")
            expiry_rows = []
            for expiry in frame["expirations"]:
                s = summary(frame, expiry)
                label = expiry+(" · 0DTE" if expiry == day else "")
                expiry_rows.append((expiry, [label, exposure(s["net"]), exposure(s["positive"]),
                                             exposure(s["negative"])], ""))
            self.replace_rows(self.expiry_table, expiry_rows)
            selected = ladder(frame, self.scope.get())
            zero = {b["strike"]: b["total"] for b in ladder(frame, "0DTE")}
            week = {b["strike"]: b["total"] for b in ladder(frame, "Week sum")}
            rows = []
            for b in sorted(selected, key=lambda b: -b["strike"]):
                value = b["total"]
                rows.append((b["strike"], value, zero.get(b["strike"]), week.get(b["strike"])))
            self.profile.set_data(rows, spot)
            if self._pane_min_width != self.profile.minimum_width:
                self._pane_min_width = self.profile.minimum_width
                self.body.paneconfigure(self.left, minsize=self.profile.minimum_width)
                self.root.minsize(max(980, self.profile.minimum_width+320), 680)
            comp = self.view.get("comparison") or {}
            self.read.configure(text=f"Selected: {self.scope.get()} · "
                                "Week sum includes ONLY returned "
                                "expiries in the viewed week, not the whole options chain.\n"
                                f"Reconciliation: {comp.get('shared_strikes', 0)} shared strikes · "
                                f"matrix minus aggregate {exposure(comp.get('difference'))} · "
                                f"clock gap {comp.get('clock_gap_seconds', 'unknown')}s. "
                                "Diagnostic only: scope/units not certified equivalent.")
        else:
            self.header.configure(text=f"{self.symbol} · NDF cached, "
                                  "but no expiry map for this week")
            status = (self.view.get("collector") or {}).get("status", "No saved expiry map")
            self.warning.configure(text=f"{status}. No saved expiry map in this week; "
                                   "NDF alone does not "
                                   "reconstruct historical gamma.")
            self.read.configure(text="NDF shown below is session-wide, not expiry-specific.")
            self.replace_rows(self.expiry_table, [])
            self.profile.set_data([], None)
            self.spot_label.configure(text="SPOT — no saved map")
        if self._sessions_view is not self.view:
            sessions = defaultdict(list)
            for sample in self.view.get("ndf", []):
                sessions[sample["session"]].append(sample)
            self.sessions = sessions
            self._sessions_view = self.view
        sessions = self.sessions
        self.replace_rows(self.ndf_table, [(d, [d, exposure(points[-1]["ndf"]),
                                               et_time(points[-1]["source_ts"])[11:19],
                                               points[-1]["origin"]], "")
                                           for d, points in sorted(sessions.items())])
        days = sorted(sessions)
        self.day_box.configure(values=days)
        if self.day.get() not in days:
            self.day.set(days[-1] if days else "")
        self.draw_chart()
        self.footer.configure(text="Purple +GEX / blue −GEX ≠ buy/sell. Negative gamma can amplify "
                              "either direction; concentrations are not gravity.\n"
                              "NDF resets each session; do not add cumulative samples. "
                              "No Friday-only NDF is supplied.\n"
                              "Drag the divider to resize panels · r reads cache · q closes.")

    def draw_chart(self):
        canvas = self.chart
        points = getattr(self, "sessions", {}).get(self.day.get(), [])
        width, height = max(360, canvas.winfo_width()), max(180, canvas.winfo_height())
        data_key = (self.day.get(), id(points), len(points))
        signature = (data_key, width, height)
        if signature == self._chart_signature:
            return
        self._chart_signature = signature
        items = self.chart_items
        items.begin()
        if not points:
            items.put("empty", "text", (12, 20), text="No saved NDF samples for this selection",
                      anchor="w", fill=DIM, font=self.font)
            items.end()
            return
        if data_key != self._chart_data_key:
            # Only prepare samples when DATA changes, never for a geometry event.
            plotted = []
            step = max(1, len(points)//250)
            for i in range(0, len(points), step):
                bucket = points[i:i+step]
                extrema = {id(p): p for p in (bucket[0], bucket[-1],
                                              min(bucket, key=lambda p: p["ndf"]),
                                              max(bucket, key=lambda p: p["ndf"]))}
                plotted.extend(sorted(extrema.values(), key=lambda p: p["source_ts"]))
            xs = [timestamp(p["source_ts"]).timestamp() for p in plotted]
            ys = [p["ndf"] for p in plotted]
            self._chart_series = (xs, ys, min(0., min(ys)), max(0., max(ys)))
            self._chart_data_key = data_key
        xs, ys, lo, hi = self._chart_series
        span = hi-lo or 1.
        coordinates = []
        for x, y in zip(xs, ys, strict=True):
            coordinates.extend([65+(x-xs[0])/max(1, xs[-1]-xs[0])*(width-95),
                                height-35-(y-lo)/span*(height-65)])
        zero_y = height-35-(0-lo)/span*(height-65)
        items.put("zero", "line", (65, zero_y, width-30, zero_y), fill=DIM, dash=(3, 3))
        if len(coordinates) >= 4:
            items.put("series", "line", coordinates, fill=CYAN, width=2)
        else:
            x, y = coordinates
            items.put("dot", "oval", (x-3, y-3, x+3, y+3), fill=CYAN)
        labels = ((6, 16, exposure(hi)), (6, height-35, exposure(lo)),
                  (65, height-12, et_time(points[0]["source_ts"])[11:19]),
                  (width-100, height-12, et_time(points[-1]["source_ts"])[11:19]))
        for i, (x, y, text) in enumerate(labels):
            items.put(f"label_{i}", "text", (x, y), text=text, fill=DIM,
                      font=self.font, anchor="w")
        items.end()


def main():
    from src.config import settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="QQQ", choices=sorted(SUPPORTED))
    parser.add_argument("--cache", default=settings.gexfocus_weekly_cache)
    parser.add_argument("--font", type=int, default=11)
    args = parser.parse_args()
    root = Tk()
    WeeklyGexWindow(root, args.symbol, cache=args.cache, font=args.font)
    root.mainloop()


if __name__ == "__main__":
    main()
