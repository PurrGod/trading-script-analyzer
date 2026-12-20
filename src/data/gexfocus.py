"""GEXfocus REST maps and NDF stream. No credentials or request URLs are logged.

Vendor exposure units, expiry scope and dealer inventory are not independently
verified. NDF is options delta flow, NOT underlying-share cumulative volume delta.
"""

import asyncio
import json
import logging
import math
import re
from datetime import UTC, datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx
import websockets

SUPPORTED = frozenset("SPX NDX SPY QQQ AAPL MSFT AMZN GOOGL META NVDA TSLA".split())
# The vendor serves ONE ticker per websocket (a multi-ticker query is rejected
# with HTTP 403) and allows only a few concurrent streams per key, so a single
# process holds a small number of sockets. Verified: 3 concurrent sockets stream
# fine; a 4th+ opened rapidly trips a 1008 policy close.
MAX_STREAMS = 3
# ws/ndf-multi carries up to eight tickers on ONE socket (vendor 4.01). Off by
# default until a live session confirms ticks for every ticker; see gexfocus.multi_ws.
MULTI_MAX_STREAMS = 8
MULTI_URL = "wss://apitrading.gexfocus.app/trading/ws/ndf-multi"
BASE = "https://apitrading.gexfocus.app/trading"
# A 401/403 backs off and retries; it must never latch the feed off. On
# 2026-12-17 a single rejection after midnight set auth_failed, every loop
# exited, and the publisher kept re-writing its last cached snapshot as
# stale=True for 12 hours — the live windows looked frozen all morning.
AUTH_RETRY_SECONDS = 300.0
ET = ZoneInfo("America/New_York")


def select_symbols(symbols, max_streams: int = MAX_STREAMS) -> list[str]:
    """Filter to supported symbols, dedupe (keep order), cap to max_streams.

    Pure so it can be unit-tested; `start_many` starts exactly this list.
    """
    out: list[str] = []
    for s in symbols:
        u = str(s).upper()
        if u and u in SUPPORTED and u not in out:
            out.append(u)
    return out[: max(1, int(max_streams))]


def _unsupported_ticker(message):
    """'unsupported ticker: MU. Valid: [...]' -> 'MU'; None when not that error."""
    match = re.search(r"unsupported ticker:\s*([A-Za-z0-9_]+)", str(message or ""))
    return match.group(1).upper() if match else None


def number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


def timestamp(value):
    try:
        if isinstance(value, int | float) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, UTC)
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(UTC) if stamp.tzinfo else None
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        return None


def age_seconds(stamp, now):
    parsed = timestamp(stamp)
    return (now - parsed).total_seconds() if parsed else None


def fresh(stamp, now, max_age):
    age = age_seconds(stamp, now)
    parsed = timestamp(stamp)
    return bool(parsed and age is not None and 0 <= age <= max_age
                and parsed.astimezone(ET).date() == now.astimezone(ET).date())


def normalize_maps(payload, symbol):
    """Validate the unified envelope; preserve nulls and per-Greek clocks."""
    if not isinstance(payload, dict) or payload.get("ticker", "").upper() != symbol:
        raise ValueError("Unexpected ticker or envelope")
    result = {}
    for greek in ("gex", "delta", "vanna", "charm"):
        item = payload.get(greek)
        if item is None:
            continue
        if not isinstance(item, dict) or item.get("ticker", "").upper() != symbol:
            raise ValueError("Unexpected Greek ticker")
        stamp = timestamp(item.get("ts_iso")) or timestamp(item.get("ts"))
        rows = item.get("bars")
        if not isinstance(rows, list):
            raise ValueError("Missing strike bars")
        bars = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Invalid strike bar")
            bar = {key: number(row.get(key)) for key in
                   ("strike", "calls", "puts", "total", "gross")}
            if bar["strike"] is None or bar["strike"] <= 0:
                raise ValueError("Invalid strike")
            bars.append(bar)
        result[greek] = {
            "timestamp": stamp.isoformat() if stamp else None,
            "spot": number(item.get("spot")),
            "net_exposure": number(item.get("net_exposure")),
            "max_strike": number(item.get("max_strike")), "bars": bars,
        }
    return result


PREMIUM_SIDE_KEYS = (
    "call_buy_premium", "call_sell_premium", "put_buy_premium", "put_sell_premium",
    "call_buy_premium_0dte", "call_sell_premium_0dte",
    "put_buy_premium_0dte", "put_sell_premium_0dte",
)


def normalize_stream(payload, symbol):
    if not isinstance(payload, dict) or payload.get("ticker", "").upper() != symbol:
        raise ValueError("Unexpected stream ticker")
    stamp = timestamp(payload.get("ts"))
    if stamp is None:
        raise ValueError("Missing stream timestamp")
    keys = ("ndf", "price", "fep", "threshold_long", "threshold_short",
            "buy_premium", "sell_premium", "net_premium", "net_call_premium",
            "net_put_premium", "net_premium_0dte", "net_call_premium_0dte",
            "net_put_premium_0dte", *PREMIUM_SIDE_KEYS, "ndf_filtered", "gex_total", "gex_calls",
            "gex_puts", "delta_exposure", "vanna_exposure", "charm_exposure",
            "gamma_flip", "max_gamma_strike", "call_wall_gamma", "put_wall_gamma")
    gex_positive = payload.get("gex_positive")
    return {"timestamp": stamp.isoformat(), **{key: number(payload.get(key)) for key in keys},
            "gex_positive": gex_positive if isinstance(gex_positive, bool) else None}


class GexFocusProvider:
    """One watch-owned client; all caches are accessed on the asyncio loop."""

    def __init__(self, api_key, *, refresh_seconds=15, max_age=120,
                  stream_max_age=30, score_enabled=True, gex_points=5, flow_points=5,
                  ladder_enabled=True, structure_enabled=True, velocity_points=0,
                  weekly_enabled=True, weekly_refresh_seconds=30, multi_ws=False):
        self.api_key = api_key
        # One socket for every ticker (ws/ndf-multi) instead of one per ticker.
        self.multi_ws = bool(multi_ws)
        # Floor of 15s protects the vendor link from a runaway config. The
        # ladder only updates as fast as this REST poll; the NDF WebSocket
        # (flow/flip/walls) is independent and already ~2s. A 429 forces a
        # 120s cooldown, so going too fast degrades rather than hammers.
        self.refresh_seconds = max(15, refresh_seconds)
        self.max_age = max_age
        self.stream_max_age = stream_max_age
        self.score_enabled = score_enabled
        self.ladder_enabled = ladder_enabled
        self.structure_enabled = structure_enabled
        self.velocity_points = max(0, min(10, int(velocity_points)))
        self.gex_points = max(0, min(10, gex_points))
        self.flow_points = max(0, min(10, flow_points))
        self.maps = {}
        self.streams = {}
        # Rolling NET GEX samples for velocity. The absolute level says which
        # regime we are in; the RATE of change says whether a squeeze is
        # forming, which is what actually preceded the 2026-10-26 move.
        self.net_history: dict[str, list[tuple[float, float]]] = {}
        self.history_seconds = 900.0
        # Strike-level ladder history, keyed by the vendor's own snapshot time.
        # Count-based shape cannot see negatives deepening while positives stay
        # flat, so the drift factor needs the actual per-strike numbers.
        self.ladder_history: dict[str, list[tuple[float, dict[float, float]]]] = {}
        self.ladder_seconds = 900.0
        self.status = "not started"
        self.tasks = []
        self.client = None
        self.auth_failed = False
        self.weekly_enabled = weekly_enabled
        self.weekly_refresh_seconds = max(30, weekly_refresh_seconds)
        self.weekly_maps = {}
        self.weekly_status = "waiting for expiry map" if weekly_enabled else "disabled"
        self.weekly_polled_at = None
        self.rest_cooldown_until = 0.
        # One process can hold several symbols (see start_many); per-symbol
        # status keeps each symbol's dashboard truthful instead of showing the
        # last status update from whichever stream changed most recently.
        self.statuses: dict[str, str] = {}
        self.symbols: list[str] = []

    def _set_status(self, symbol, text):
        """Record a status for one symbol, keeping the legacy single status."""
        self.statuses[symbol] = text
        self.status = text

    async def start(self, symbol):
        await self.start_many([symbol])

    async def start_many(self, symbols, max_streams: int = MAX_STREAMS):
        """Start one REST poll + one NDF websocket per supported symbol.

        One process, one shared HTTP client, one shared REST cooldown, and at
        most `max_streams` sockets — the vendor takes exactly one ticker per
        socket and caps concurrency, so N uncoordinated `watch` processes fight
        over the allowance and starve each other. Returns the symbols started.
        """
        cap = MULTI_MAX_STREAMS if self.multi_ws else max_streams
        syms = select_symbols(symbols, cap)
        if self.tasks or not self.api_key or not syms:
            self.status = "disabled or unsupported symbol"
            return []
        # Disable transport logging: the WS URL necessarily contains the secret.
        silent = logging.Logger("gexfocus.transport", level=logging.CRITICAL + 1)
        silent.addHandler(logging.NullHandler())
        self.ws_logger = silent
        self.client = httpx.AsyncClient(timeout=10, follow_redirects=False)
        self.symbols = syms
        self.statuses = {s: "connecting" for s in syms}
        self.status = "connecting"
        for s in syms:
            self.tasks.append(asyncio.create_task(self._poll_maps(s)))
            if not self.multi_ws:
                self.tasks.append(asyncio.create_task(self._stream(s)))
            if self.weekly_enabled:
                self.tasks.append(asyncio.create_task(self._poll_weekly(s)))
        if self.multi_ws:
            self.tasks.append(asyncio.create_task(self._stream_multi(syms)))
        return syms

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks = []
        if self.client:
            await self.client.aclose()
        self.status = "closed"

    async def _poll_maps(self, symbol):
        delay = self.refresh_seconds
        while not self.auth_failed:
            try:
                await self._rest_ready()
                response = await self.client.get(
                    f"{BASE}/greeks/last/{symbol.lower()}",
                    headers={"x-api-key": self.api_key})
                if response.status_code in (401, 403):
                    # Back off and retry. Latching auth_failed here used to stop
                    # every loop for the life of the process (see
                    # AUTH_RETRY_SECONDS): a transient 401 froze the feed and the
                    # windows until a manual restart.
                    self._set_status(
                        symbol,
                        f"authentication/access rejected; retrying in "
                        f"{int(AUTH_RETRY_SECONDS // 60)}m")
                    await asyncio.sleep(AUTH_RETRY_SECONDS)
                    continue
                if response.status_code == 429:
                    delay = max(120, self.refresh_seconds)
                    self._rest_limited(delay)
                    self._set_status(symbol, "rate limited; cooling down")
                else:
                    response.raise_for_status()
                    maps = normalize_maps(response.json(), symbol)
                    self.maps[symbol] = maps
                    delay = self.refresh_seconds
            except asyncio.CancelledError:
                raise
            except Exception:
                # Never print exception bodies, headers, or credential-bearing URLs.
                self._set_status(symbol, "REST unavailable; retaining timestamped cache")
                delay = min(max(delay * 2, 30), 300)
            await asyncio.sleep(delay)

    async def _rest_ready(self):
        remaining = self.rest_cooldown_until-asyncio.get_running_loop().time()
        if remaining > 0:
            await asyncio.sleep(remaining)

    def _rest_limited(self, seconds=120):
        self.rest_cooldown_until = max(self.rest_cooldown_until,
                                      asyncio.get_running_loop().time()+seconds)

    async def _poll_weekly(self, symbol):
        """Separate REST cadence; failures never replace intraday maps/score inputs."""
        from src.data.gex_expiry import normalize_expiry_map

        delay = self.weekly_refresh_seconds
        while not self.auth_failed:
            try:
                await self._rest_ready()
                response = await self.client.get(
                    f"{BASE}/mapa_gamma/last/{symbol.lower()}",
                    headers={"x-api-key": self.api_key})
                self.weekly_polled_at = datetime.now(UTC).isoformat()
                if response.status_code in (401, 403):
                    self.weekly_status = ("expiry-map access rejected; intraday collection "
                                          "unchanged; retrying")
                    await asyncio.sleep(AUTH_RETRY_SECONDS)
                    continue
                if response.status_code == 429:
                    self._rest_limited()
                    self.weekly_status = "expiry-map rate limited; shared REST cooldown"
                    delay = max(120, self.weekly_refresh_seconds)
                else:
                    response.raise_for_status()
                    raw = response.json()
                    normalize_expiry_map(raw, symbol)
                    self.weekly_maps[symbol] = raw
                    self.weekly_status = "expiry map received (vendor publication may be slower)"
                    delay = self.weekly_refresh_seconds
            except asyncio.CancelledError:
                raise
            except Exception:
                self.weekly_status = "expiry-map fetch unavailable; last cached snapshot retained"
                delay = min(max(delay*2, 120), 600)
            await asyncio.sleep(delay)

    def weekly_snapshot(self, symbol):
        symbol = str(symbol).upper()   # weekly_maps is keyed UPPERCASE
        if not self.weekly_enabled:
            return None
        return {"raw_map": self.weekly_maps.get(symbol),
                "aggregate": self.maps.get(symbol, {}).get("gex"),
                "flow": self.streams.get(symbol),
                "collector": {"status": self.weekly_status, "polled_at": self.weekly_polled_at,
                              "poll_seconds": self.weekly_refresh_seconds}}

    async def _stream(self, symbol):
        backoff = 1
        query = urlencode({"key": self.api_key, "ticker": symbol.lower()})
        url = f"wss://apitrading.gexfocus.app/trading/ws/ndf?{query}"
        while not self.auth_failed:
            try:
                async with websockets.connect(url, logger=self.ws_logger,
                                              open_timeout=10, close_timeout=5) as ws:
                    self._set_status(symbol, "connected; waiting for market updates")
                    while not self.auth_failed:
                        try:
                            message = await asyncio.wait_for(ws.recv(), timeout=30)
                        except TimeoutError:
                            self._set_status(
                                symbol, "connected; no new message (market may be closed)")
                            continue
                        try:
                            item = normalize_stream(json.loads(message), symbol)
                        except (ValueError, TypeError):
                            self._set_status(symbol, "invalid stream message ignored")
                            continue
                        previous = self.streams.get(symbol)
                        if previous and item["timestamp"] <= previous["timestamp"]:
                            continue
                        self.streams[symbol] = item
                        self._set_status(symbol, "stream receiving")
                        backoff = 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # websockets versions differ in handshake/close exception shape.
                response = getattr(exc, "response", None)
                status = getattr(response, "status_code", None)
                received = getattr(exc, "rcvd", None)
                if status in (401, 403) or getattr(received, "code", None) == 1008:
                    self._set_status(symbol, "WebSocket access rejected; retrying with backoff")
                    backoff = max(backoff, 60)  # let IP binding expire
                else:
                    self._set_status(symbol, "stream disconnected; reconnecting")
                    if status == 429:
                        backoff = 120
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 120)

    async def _stream_multi(self, symbols):
        """One websocket for several tickers (ws/ndf-multi).

        Every tick names its own ticker, so it is routed to that symbol's stream.
        Control frames (ws_subscribed / ws_rejected) update the status of every
        symbol on the socket. The vendor allows ONE multi socket per key, so a
        second process on this endpoint gets closed with 1008; only one owner
        (gexpub) should run it. An unsupported ticker rejects the WHOLE
        subscription, so it is dropped and the rest resubscribe immediately.
        """
        backoff = 1
        syms = list(symbols)
        while not self.auth_failed and syms:
            wanted = set(syms)
            query = urlencode({"key": self.api_key, "tickers": ",".join(syms)})
            url = f"{MULTI_URL}?{query}"
            try:
                async with websockets.connect(url, logger=self.ws_logger,
                                              open_timeout=10, close_timeout=5) as ws:
                    for s in syms:
                        self._set_status(s, "connected (multi); subscribing")
                    while not self.auth_failed:
                        try:
                            message = await asyncio.wait_for(ws.recv(), timeout=30)
                        except TimeoutError:
                            for s in syms:
                                self._set_status(s, "connected (multi); idle (market closed?)")
                            continue
                        try:
                            data = json.loads(message)
                        except (ValueError, TypeError):
                            continue
                        if not isinstance(data, dict):
                            continue
                        kind = data.get("type")
                        if kind == "ws_subscribed":
                            for s in syms:
                                self._set_status(s, "connected (multi); subscribed")
                            continue
                        if kind == "ws_rejected":
                            reason = str(data.get("reason") or "rejected")
                            bad = (_unsupported_ticker(data.get("message"))
                                   if reason == "invalid_subscription" else None)
                            if bad and bad in syms:
                                syms.remove(bad)
                                self._set_status(bad, "not vendor-streamable; dropped")
                                backoff = 1
                                break
                            for s in syms:
                                self._set_status(s, f"ws_rejected: {reason}")
                            backoff = max(backoff, 60)
                            break
                        if kind is not None:
                            continue
                        ticker = str(data.get("ticker") or "").upper()
                        if ticker not in wanted:
                            continue
                        try:
                            item = normalize_stream(data, ticker)
                        except (ValueError, TypeError):
                            self._set_status(ticker, "invalid stream message ignored")
                            continue
                        previous = self.streams.get(ticker)
                        if previous and item["timestamp"] <= previous["timestamp"]:
                            continue
                        self.streams[ticker] = item
                        self._set_status(ticker, "stream receiving (multi)")
                        backoff = 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                response = getattr(exc, "response", None)
                status = getattr(response, "status_code", None)
                received = getattr(exc, "rcvd", None)
                if status in (401, 403) or getattr(received, "code", None) == 1008:
                    for s in syms:
                        self._set_status(s, "WebSocket access rejected; retrying with backoff")
                    backoff = max(backoff, 60)
                else:
                    for s in syms:
                        self._set_status(s, "multi stream disconnected; reconnecting")
                    if status == 429:
                        backoff = 120
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 120)

    @staticmethod
    def _shape_label(bars, spot) -> str:
        """Label the ladder structure within +/-5 points of spot.

        Counts positive vs negative strikes and applies the same 3x rule the
        dashboard uses, so the window and the data agree.
        """
        if not bars or not isinstance(spot, (int, float)):
            return "unknown"
        near = [b for b in bars
                if isinstance(b.get("strike"), (int, float))
                and abs(b["strike"] - spot) <= 5.0
                and isinstance(b.get("total"), (int, float))]
        if not near:
            return "unknown"
        n_pos = sum(1 for b in near if b["total"] > 0)
        n_neg = sum(1 for b in near if b["total"] < 0)
        if n_pos >= 3 * max(1, n_neg):
            return "positive"
        if n_neg >= 3 * max(1, n_pos):
            return "negative"
        return "mixed"

    def _record_net(self, symbol, net, now, valid):
        """Track NET GEX over time and return its rate of change.

        Velocity is expressed in vendor units (bn) per minute over the last
        `history_seconds`, using the oldest sample inside the window. That
        window is long enough to smooth stream noise but short enough to
        still catch an ignition, which took ~5 minutes on 2026-10-26.

        Returns a dict; all fields are None/0 when there is not enough data.
        """
        out = {"bn_per_min": None, "window_s": None, "samples": 0}
        if not valid or net is None:
            return out

        try:
            ts = now.timestamp()
            net_bn = float(net) / 1e9
        except (TypeError, ValueError):
            return out

        hist = self.net_history.setdefault(symbol, [])
        hist.append((ts, net_bn))
        cutoff = ts - self.history_seconds
        while hist and hist[0][0] < cutoff:
            hist.pop(0)

        out["samples"] = len(hist)
        if len(hist) < 2:
            return out

        t0, v0 = hist[0]
        window = ts - t0
        # Ignore near-zero windows: a velocity over a fraction of a second is
        # noise amplified by division.
        if window < 20.0:
            out["window_s"] = round(window, 1)
            return out

        out["bn_per_min"] = round((net_bn - v0) / (window / 60.0), 3)
        out["window_s"] = round(window, 1)
        return out

    def _record_ladder(self, symbol, bars, stamp, valid, now, *,
                       window_seconds=300.0):
        """Keep per-strike ladder snapshots and return the 5-minute comparison.

        Only the vendor's own snapshot time advances the history, so twelve
        identical reads of one 60s-cadence map are a single sample — not
        twelve samples that would fake a flat drift.
        """
        out = {"prev": None, "prev_seconds": None}
        parsed = timestamp(stamp)
        if not valid or parsed is None or not bars:
            return out
        sample_time = parsed.timestamp()
        current = {b["strike"]: b["total"] for b in bars
                   if isinstance(b.get("strike"), (int, float))
                   and isinstance(b.get("total"), (int, float))}

        history = self.ladder_history.setdefault(symbol, [])
        if not history or history[-1][0] != sample_time:
            history.append((sample_time, current))
        cutoff = sample_time - self.ladder_seconds
        while history and history[0][0] < cutoff:
            history.pop(0)

        # Oldest sample still inside the window: a genuine multi-minute
        # comparison rather than the previous frame.
        prior = next(((t, v) for t, v in history
                      if window_seconds <= sample_time - t <= window_seconds + 120.0),
                     None)
        if prior is not None:
            out["prev"] = prior[1]
            out["prev_seconds"] = sample_time - prior[0]
        return out

    def context(self, symbol, price=None, *, now=None):
        # Maps/streams are keyed UPPERCASE (select_symbols normalises on start),
        # so a lower-case caller (e.g. `watch --symbol qqq`) must be normalised
        # too or every read returns an empty map: no spot, no ladder, all null.
        symbol = str(symbol).upper()
        now = now or datetime.now(UTC)
        maps = self.maps.get(symbol, {})
        gex = maps.get("gex", {})
        stream = self.streams.get(symbol, {})
        stream_fresh = fresh(stream.get("timestamp"), now, self.stream_max_age)
        map_fresh = fresh(gex.get("timestamp"), now, self.max_age)
        # Choose a single timestamped source for aggregate GEX, not a mixed clock.
        use_stream = stream_fresh and stream.get("gex_total") is not None
        net = stream.get("gex_total") if use_stream else gex.get("net_exposure")
        stamp = stream.get("timestamp") if use_stream else gex.get("timestamp")
        valid = stream_fresh if use_stream else map_fresh
        spot = number(price) or stream.get("price") or gex.get("spot")
        bars = gex.get("bars", [])
        calls = [b for b in bars if b["calls"] is not None and b["calls"] > 0]
        puts = [b for b in bars if b["puts"] is not None and b["puts"] < 0]

        # Record a NET GEX sample and derive the rate of change. Only fresh
        # data is recorded so a stale value cannot masquerade as movement.
        vel = self._record_net(symbol, net, now, valid)
        drift = self._record_ladder(symbol, bars, gex.get("timestamp"), map_fresh, now)
        ctx = {
            "_provider": "gexfocus", "_units": "bn vendor units",
            "_scope": "vendor scope (expiry coverage unverified)",
            "_data_as_of": stamp, "_freshness_seconds": age_seconds(stamp, now),
            "_stale": not valid, "_oi_as_of": None,
            "_ladder_as_of": gex.get("timestamp"), "_ladder_stale": not map_fresh,
            "_ladder_poll_seconds": self.refresh_seconds,
            # 5-minute per-strike comparison for the drift factor.
            "_ladder_prev": drift["prev"],
            "_ladder_prev_seconds": drift["prev_seconds"],
            "gex_net": net / 1e9 if net is not None else None,
            "gex_net_raw": net, "gex_spot": spot,
            "gex_regime": ("positive" if net > 0 else "negative" if net < 0 else "neutral")
            if net is not None and valid else "unknown",
            # `gex_regime` above is only the SIGN of net gamma: +0.7bn reads
            # "positive" even when the local ladder is 6pos/4neg with a 5bn
            # negative pocket underneath. `gex_shape` describes the structure
            # near price instead, which is what the dashboard shows and what
            # a trader actually acts on. Both are published: gex_regime still
            # drives scoring, gex_shape is display-only until validated.
            "gex_shape": self._shape_label(bars, spot) if map_fresh else "unknown",
            "gex_flip": stream.get("gamma_flip") if stream_fresh else None,
            "gex_flip_status": "vendor estimate" if stream_fresh else "stream unavailable/stale",
            "ndf": stream.get("ndf"), "fep": stream.get("fep"),
            "threshold_long": stream.get("threshold_long"),
            "threshold_short": stream.get("threshold_short"),
            "net_premium": stream.get("net_premium"),
            # ── Previously parsed and discarded (roadmap step #2) ──────────
            # The vendor sends these in the same WebSocket frame as NDF, so
            # logging them costs nothing extra. They are candidate factors to
            # test against the outcome labels, NOT score inputs: nothing here
            # touches scoring until the validation in step #4 says it separates.
            "buy_premium": stream.get("buy_premium"),
            "sell_premium": stream.get("sell_premium"),
            "net_call_premium": stream.get("net_call_premium"),
            "net_put_premium": stream.get("net_put_premium"),
            "net_call_premium_0dte": stream.get("net_call_premium_0dte"),
            "net_put_premium_0dte": stream.get("net_put_premium_0dte"),
            # Per-side premium split (ws/ndf-multi carries it live; the REST
            # endpoints do not). Same candidate-factor status as the above.
            **{key: stream.get(key) for key in PREMIUM_SIDE_KEYS},
            "ndf_filtered": stream.get("ndf_filtered"),
            "gex_positive": stream.get("gex_positive"),
            # 0DTE flow split — the user trades 0DTE frequently, so the
            # same-day expiry concentration is directly relevant.
            "net_premium_0dte": stream.get("net_premium_0dte"),
            # Dealer-inventory Greeks from the stream. Sign conventions are the
            # vendor's and are NOT independently verified; treat as features.
            "gex_calls": stream.get("gex_calls"),
            "gex_puts": stream.get("gex_puts"),
            "delta_exposure": stream.get("delta_exposure"),
            "vanna_exposure": stream.get("vanna_exposure"),
            "charm_exposure": stream.get("charm_exposure"),
            "max_gamma_strike": stream.get("max_gamma_strike"),
            "call_wall_gamma": stream.get("call_wall_gamma"),
            "put_wall_gamma": stream.get("put_wall_gamma"),
            # Per-expiry Greek maps (delta/vanna/charm) from the REST poll.
            # Kept as the raw normalized maps; a multi-expiration matrix is a
            # separate normalisation and is left untouched for now.
            "_greeks_delta": (maps.get("delta") or {}).get("net_exposure"),
            "_greeks_vanna": (maps.get("vanna") or {}).get("net_exposure"),
            "_greeks_charm": (maps.get("charm") or {}).get("net_exposure"),
            "_flow_stale": not stream_fresh, "_flow_as_of": stream.get("timestamp"),
            "_status": self.statuses.get(symbol, self.status), "_greeks": maps,
            "_score_enabled": self.score_enabled,
            "_gex_points": self.gex_points, "_flow_points": self.flow_points,
            "_ladder_enabled": getattr(self, "ladder_enabled", True),
            "_structure_enabled": getattr(self, "structure_enabled", True),
            # NET GEX velocity: (change in bn, window seconds, sample count).
            # `gex_velocity` is None until there are at least two samples.
            "_velocity_points": getattr(self, "velocity_points", 0),
            "gex_velocity": vel["bn_per_min"],
            "gex_velocity_window": vel["window_s"],
            "gex_velocity_samples": vel["samples"],
            # Compact copy of the strike ladder so scoring can reason about
            # walls, pits and magnet distance without touching vendor payloads.
            "ladder": [
                {"strike": b.get("strike"), "total": b.get("total")}
                for b in bars
                if isinstance(b.get("strike"), (int, float))
                and isinstance(b.get("total"), (int, float))
            ] if map_fresh else [],
        }
        for side, rows, field, choose in (("call", calls, "calls", max),
                                          ("put", puts, "puts", min)):
            wall = stream.get(f"{side}_wall_gamma") if stream_fresh else None
            if wall is None and map_fresh and rows:
                wall = choose(rows, key=lambda b: b[field])["strike"]
            ctx[f"gex_{side}_wall"] = wall if wall and wall > 0 else None
            ctx[f"near_{side}_wall"] = bool(spot and wall and wall > 0
                                              and abs(spot - wall) / wall < 0.005)
        if ctx["gex_flip"] is not None and ctx["gex_flip"] <= 0:
            ctx["gex_flip"] = None
        ctx["above_gamma_flip"] = spot > ctx["gex_flip"] if spot and ctx["gex_flip"] else None
        return ctx
