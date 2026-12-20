"""Independent context refresh jobs. Workers never call Tk or block news on macro."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

EVENT_WINDOW_MIN = 45
# Feed items for one release often land across consecutive polls; wait this
# long after the first new event so the batch becomes one read, not several.
EVENT_BATCH_SECONDS = 15
# A fresh high-impact headline breaks the steady cadence — but never within
# this many seconds of the previous read, so it cannot fire back-to-back on
# top of a scheduled read.
MIN_EVENT_GAP = 45

ET = ZoneInfo("America/New_York")


def _within_read_window(now_et: datetime, start: str | None, end: str | None,
                        weekdays_only: bool) -> bool:
    """True when the AI READ may fire.

    `start`/`end` are ET ``HH:MM`` bounds, half-open (``start <= now < end``).
    Either bound missing disables the gate (always allowed), which is the
    library default so tests and non-web callers are time-agnostic.
    """
    if not start or not end:
        return True
    if weekdays_only and now_et.weekday() >= 5:
        return False
    try:
        start_h, start_m = (int(part) for part in start.split(":"))
        end_h, end_m = (int(part) for part in end.split(":"))
    except (ValueError, AttributeError):
        return True  # malformed window must not silently suppress reads
    minute = now_et.hour * 60 + now_et.minute
    return start_h * 60 + start_m <= minute < end_h * 60 + end_m


class ContextRefresh:
    def __init__(self, *, market, headlines, calendar, summarize=None, interval=20,
                 executor=None, clock=time.monotonic, levels=None, prices=None,
                 judge=None, state_sink=None, ai_interval=180,
                 read_start=None, read_end=None, read_weekdays_only=True,
                 read_clock=None):
        self.interval = max(20, interval)
        # The READ runs on a steady cadence (default 3 minutes) so the trader can
        # keep up, and breaks that cadence only for a fresh high-impact headline.
        self.ai_interval = max(120, ai_interval)
        # Optional ET window for the READ so an always-on window does not keep
        # calling the AI overnight. Both bounds None = ungated (library default);
        # the live web app sets 08:30-16:00 ET. A manual `force` read always runs.
        self.read_start = read_start
        self.read_end = read_end
        self.read_weekdays_only = read_weekdays_only
        self.read_clock = read_clock or (lambda: datetime.now(ET))
        self.jobs = {"market": market, "headlines": headlines, "calendar": calendar}
        self.periods = {"market": max(60, self.interval), "headlines": self.interval,
                        "calendar": max(300, self.interval)}
        if levels is not None:
            # Prior-session levels change slowly; the chart rides the same job.
            self.jobs["levels"] = levels
            self.periods["levels"] = max(300, self.interval)
        if prices is not None:
            # Today's bars for move detection: fresher than the levels job,
            # lighter than a full levels rebuild (no options chain).
            self.jobs["prices"] = prices
            self.periods["prices"] = max(60, self.interval)
        self.summarize = summarize
        self.judge = judge
        self.judgments: dict[str, dict] = {}
        self._judge_last = -float("inf")
        self.state_sink = state_sink
        # High-impact events: each item triggers one immediate read, then is
        # reported once. Only items published within EVENT_WINDOW_MIN count.
        self.event_seen: set[str] = set()
        self.reported_events: list[str] = []
        self.pending_events: list[dict] = []
        self._event_queued_at = None
        self._last_log_sig = None
        self._last_log_at = -float("inf")
        self.executor = executor if executor is not None else ThreadPoolExecutor(max_workers=4)
        self.clock = clock
        self.pending = {}
        self.started = {}
        self.data = {"source_fetched_at": {}, "source_errors": {}}
        self.ai_text = None
        self.ai_captured_at = None
        self.ai_key = None
        self.ai_error = None
        # Every read for the window's history browser (oldest first). Kept for
        # the whole lifetime of the window so any earlier read can be revisited;
        # the on-disk context_state_*.jsonl remains the durable copy.
        self.ai_history: list[dict] = []
        self.seen = set()
        # Wider rolling headline retention for move correlation: a catalyst
        # that has fallen out of the ranked display list must still be
        # pairable with the move it coincided with. Keyed by normalized title.
        self.headline_pool: dict[str, dict] = {}
        self.closed = False
        self.revision = 0
        # Set by an out-of-band trigger (e.g. a captured macro release) to run
        # one READ on the next tick, without waiting for ai_interval.
        self._read_requested = False

    def key(self):
        # AI re-reads only on MATERIAL change: judged high/medium headlines,
        # sharp moves, calendar events. Macro/flow drift and low-impact news
        # do not churn the read; they still ride along in the prompt data.
        # Without a judge (or before any judgment lands) fall back to the
        # legacy full-headline key so the panel works with no model key.
        hl = self.data.get("headlines") or []
        if self.judge is not None and self.judgments:
            hl = [{"title": h.get("title"), "impact": h.get("impact"),
                   "why": h.get("why")}
                  for h in hl if h.get("impact") in ("high", "medium")]
        return json.dumps({"headlines": hl, "events": self.data.get("events"),
                           "move_news": self.data.get("move_news")},
                          sort_keys=True, default=str)

    def request_read(self) -> None:
        """Ask for one READ on the next tick (used after a release is captured)."""
        self._read_requested = True

    def _read_window_open(self) -> bool:
        """Whether the AI READ is currently allowed (see read_start/read_end)."""
        try:
            now_et = self.read_clock()
        except Exception:
            return True  # a clock fault must not silently disable the READ
        return _within_read_window(
            now_et, self.read_start, self.read_end, self.read_weekdays_only)

    def tick(self, *, force=False):
        """Called only by the UI thread. Publish each finished source immediately."""
        if self.closed:
            return
        now = self.clock()
        harvested = False
        for name, pending in list(self.pending.items()):
            future, snapshot_key, captured = pending
            if not future.done():
                continue
            del self.pending[name]
            try:
                value = future.result()
                if name == "ai":
                    if not value:
                        raise ValueError("AI unavailable; previous read retained")
                    self.ai_text, self.ai_key = value, snapshot_key
                    self.ai_captured_at, self.ai_error = captured, None
                    self.ai_history.append({"captured_at": captured, "text": value})
                    harvested = True
                else:
                    if name == "market":
                        self.data.update(value)
                    elif name == "calendar":
                        self.data["events"] = value
                    elif name == "levels":
                        self.data["sr"] = value
                    elif name == "prices":
                        self.data["prices"] = value
                    elif name == "judge":
                        if isinstance(value, dict) and value:
                            self.judgments.update(value)
                            if len(self.judgments) > 1500:
                                excess = len(self.judgments) - 1500
                                for k in list(self.judgments)[:excess]:
                                    del self.judgments[k]
                            self._apply_judgments()
                    else:
                        status = value.get("news_status", {})
                        self.data["news_status"] = status
                        if status.get("failed_sources") and not status.get("successful_sources"):
                            raise ValueError("all RSS sources failed")
                        rows = [dict(h) for h in value["headlines"]]
                        for h in rows:
                            title = h.get("title", "").casefold()
                            h["new_to_feed"] = bool(self.seen and title not in self.seen)
                        self.seen.update(h.get("title", "").casefold() for h in rows)
                        if len(self.seen) > 2000:
                            self.seen = {h.get("title", "").casefold() for h in rows}
                        self.data["headlines"] = rows
                        self._merge_headline_pool(value.get("headline_pool") or rows)
                        self._apply_judgments()
                    self.data["source_fetched_at"][name] = datetime.now(UTC).isoformat()
                    self.data["source_errors"].pop(name, None)
                    harvested = True
            except Exception:
                if name == "ai":
                    self.ai_error = "AI unavailable; previous read retained"
                else:
                    self.data["source_errors"][name] = "fetch failed; prior data retained"
            self.revision += 1

        # Judge only UNSEEN titles, event-driven with a cadence floor: a poll
        # with nothing new costs no model call, and an empty result (missing
        # key / model down) cannot busy-loop — retry waits one interval.
        if (self.judge and "judge" not in self.pending and self.headline_pool
                and now - self._judge_last >= self.interval):
            unjudged = [h for k, h in self.headline_pool.items()
                        if k not in self.judgments]
            if unjudged:
                unjudged.sort(key=lambda h: str(h.get("published") or ""),
                              reverse=True)
                self._judge_last = now
                self.pending["judge"] = (
                    self.executor.submit(self.judge, deepcopy(unjudged[:30])),
                    None, None)

        self._check_events(now_utc=datetime.now(UTC))

        # Re-pair moves with headlines whenever either input refreshes. Cheap
        # list scans on the UI thread; a failure keeps the prior correlation.
        # Correlate against the retained pool, not just the ranked display
        # list: the catalyst may have aged out of the top headlines.
        if harvested and self.data.get("prices") and "headlines" in self.data:
            try:
                from src.data.price_news import move_news

                pool = list(self.headline_pool.values()) or self.data["headlines"]
                self.data["move_news"] = move_news(self.data["prices"], pool)
                self.data["source_errors"].pop("move_news", None)
            except Exception:
                self.data["source_errors"]["move_news"] = "correlation failed; prior retained"

        # Log state for later analysis only on MATERIAL change (new read,
        # material headline set, moves) or a slow 300s heartbeat — not every
        # 20s poll, which would bury the signal in noise.
        if harvested and self.state_sink:
            sig = json.dumps({"ai": self.ai_text, "key": self.key()},
                             sort_keys=True, default=str)
            if sig != self._last_log_sig or now - self._last_log_at >= 300:
                try:
                    self.state_sink(self._state_snapshot())
                    self._last_log_sig = sig
                    self._last_log_at = now
                    self.data["source_errors"].pop("state_log", None)
                except Exception:
                    self.data["source_errors"]["state_log"] = "state log failed"

        for name, job in self.jobs.items():
            if name not in self.pending and (force or now-self.started.get(name, -float("inf"))
                                              >= self.periods[name]):
                self.started[name] = now
                self.pending[name] = (self.executor.submit(job), None, None)

        # The READ runs on a STEADY cadence (ai_interval, default 3 minutes) and
        # breaks it ONLY for a fresh high-impact headline. The old gate re-read
        # on any "material input change", but the key was built from the displayed
        # headline list (capped at 12) + move_news — both churn by design — so it
        # always read as changed and collapsed the pace to the floor (and the
        # event trigger then produced back-to-back reads). A steady interval is
        # what the trader actually wants to keep up with.
        if self.summarize and "headlines" in self.data and "ai" not in self.pending:
            elapsed = now-self.started.get("ai", -float("inf"))
            queued = self._event_queued_at
            event_due = (bool(self.pending_events) and queued is not None
                         and now - queued >= EVENT_BATCH_SECONDS
                         and elapsed >= MIN_EVENT_GAP)
            requested = self._read_requested
            if (force or event_due or requested or elapsed >= self.ai_interval) and (
                    force or self._read_window_open()):
                self._read_requested = False
                self.started["ai"] = now
                captured = datetime.now(UTC).isoformat()
                key = self.key()
                ctx = deepcopy(self.data)
                ctx["reported_events"] = list(self.reported_events)
                if event_due:
                    ctx["new_events"] = self.pending_events
                    self.reported_events.extend(e["title"] for e in self.pending_events)
                    self.pending_events = []
                self.pending["ai"] = (self.executor.submit(self.summarize, ctx),
                                      key, captured)

    def _check_events(self, *, now_utc: datetime) -> None:
        """Queue one immediate read per new, recent, high-impact headline."""
        from src.data.news_judge import title_key
        from src.data.price_news import price_since

        for key, h in list(self.headline_pool.items()):
            judged = (self.judgments.get(title_key(h.get("title", ""))) or {}).get("impact")
            impact = judged or h.get("impact")
            high = impact == "high" or (h.get("scheduled_release")
                                        and h.get("importance") == "HIGH")
            if not high or key in self.event_seen:
                continue
            self.event_seen.add(key)
            try:
                pub = datetime.fromisoformat(str(h.get("published") or ""))
                if pub.tzinfo is None:
                    pub = pub.replace(tzinfo=UTC)
            except (TypeError, ValueError):
                continue  # cannot place it in time: do not report it as an event
            if (now_utc - pub).total_seconds() > EVENT_WINDOW_MIN * 60:
                continue  # older items were already in the feed; no fresh read
            moves = {}
            for sym, bars in ((self.data.get("prices") or {}).get("bars") or {}).items():
                ps = price_since(bars, h.get("published"))
                if ps:
                    moves[sym] = ps
            if not self.pending_events:
                self._event_queued_at = self.clock()
            self.pending_events.append({
                "title": h.get("title", ""), "source": h.get("source", ""),
                "published": h.get("published", ""),
                "official": bool(h.get("scheduled_release")), "price": moves})

    def _state_snapshot(self) -> dict:
        """Lean, analysis-ready snapshot of what the window was showing."""
        spot = {}
        for sym, bars in ((self.data.get("prices") or {}).get("bars") or {}).items():
            if bars:
                spot[sym] = bars[-1][4]
        return {
            "ai_text": self.ai_text,
            "ai_captured_at": self.ai_captured_at,
            "headlines": [{k: h.get(k) for k in
                           ("title", "source", "published", "impact", "affects",
                            "why", "age_minutes", "new_to_feed")}
                          for h in (self.data.get("headlines") or [])],
            "move_news": self.data.get("move_news") or [],
            "macro": {k: v.get("chg_pct") for k, v in
                      (self.data.get("macro") or {}).items()
                      if isinstance(v, dict)},
            "events": self.data.get("events") or [],
            "spot": spot,
            "news_status": {k: self.data.get("news_status", {}).get(k) for k in
                            ("successful_sources", "failed_sources", "fetched_at")},
        }

    def _apply_judgments(self) -> None:
        """Attach model judgments, rank by impact then recency, cap display.

        Judged 'none' stories leave the display list but stay in the pool for
        move correlation. Unjudged stories keep keyword/recency order, so a
        model outage degrades gracefully instead of blanking the panel.
        """
        from src.data.news_judge import title_key

        rows = self.data.get("headlines") or []
        for h in rows:
            j = self.judgments.get(title_key(h.get("title", "")))
            if j:
                h.update(j)
        weights = {"high": 3, "medium": 2, "low": 1, "none": 0}
        rows.sort(key=lambda h: (weights.get(h.get("impact"), 1),
                                 h.get("rank_score", 0)), reverse=True)
        self.data["headlines"] = [h for h in rows if h.get("impact") != "none"][:12]

    def _merge_headline_pool(self, rows: list[dict]) -> None:
        from src.data.price_news import merge_headline_pool

        self.headline_pool = merge_headline_pool(self.headline_pool, rows)

    def close(self):
        self.closed = True
        self.executor.shutdown(wait=False, cancel_futures=True)
