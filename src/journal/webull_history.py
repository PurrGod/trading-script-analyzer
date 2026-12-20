"""Read-only Webull US order history. No trading mutations are exposed here."""

import logging
import math
import os
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path


class HistoryError(RuntimeError):
    """Sanitized error; never includes credentials, account IDs or response bodies."""


class WebullHistory:
    def __init__(self, key="", secret="", *, client=None, sleep=time.sleep,
                 clock=time.time, rate_file=None, notify=None):
        self.key, self.secret = key, secret
        self.client = client
        self.sleep = sleep
        self.clock = clock
        self.rate_file = Path(rate_file) if rate_file else None
        self.rate_state = {}
        self.notify = notify or (lambda text: None)

    @contextmanager
    def rate_lock(self):
        """Share journal pacing/cooldowns across processes using this application key."""
        if self.rate_file is None:
            yield self.rate_state
            return
        import fcntl
        import json

        self.rate_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.rate_file, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                state = json.load(fh)
                if not isinstance(state, dict):
                    state = {}
            except (ValueError, TypeError):
                state = {}
            try:
                yield state
            finally:
                fh.seek(0)
                fh.truncate()
                json.dump(state, fh, allow_nan=False)
                fh.flush()
                fcntl.flock(fh, fcntl.LOCK_UN)

    def retry_delay(self, response, minimum):
        headers = getattr(response, "headers", {}) or {}
        value = headers.get("Retry-After") or headers.get("retry-after")
        try:
            delay = float(value)
        except (TypeError, ValueError):
            try:
                stamp = parsedate_to_datetime(value)
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=UTC)
                delay = stamp.timestamp()-self.clock()
            except (TypeError, ValueError, OverflowError):
                delay = 30.  # SDK ServerException discards response headers.
        return max(minimum, delay) if math.isfinite(delay) else 30.

    def connect(self):
        if self.client is None:
            if not self.key or not self.secret:
                raise HistoryError("Webull API credentials are not configured in .env")
            from webull.core.client import ApiClient
            from webull.trade.trade_client import TradeClient

            api = ApiClient(self.key, self.secret, "us", connect_timeout=5, timeout=10,
                            auto_retry=False, token_check_duration_seconds=8,
                            token_check_interval_seconds=2)
            api.add_endpoint("us", "api.webull.com")
            # Suppress SDK's default console/file authentication logging.
            api.set_stream_logger(log_level=logging.CRITICAL + 1)
            self.client = TradeClient(api)
        return self.client

    def request(self, method, *args, endpoint="history", **kwargs):
        label = "account lookup" if endpoint == "accounts" else "order history"
        # Conservative spacing: documented account10/30s and history2/2s.
        interval = 3.1 if endpoint == "accounts" else 2.1
        with self.rate_lock() as state:
            slot = state.setdefault(endpoint, {})
            if not isinstance(slot, dict):
                slot = state[endpoint] = {}
            for field in ("next", "cooldown"):
                value = slot.get(field, 0)
                if not isinstance(value, int | float) or not math.isfinite(value):
                    slot[field] = 0
            for attempt in range(2):  # One retry only; never hammer on persistent 429s.
                now = self.clock()
                deadline = max(now, slot.get("next", 0), slot.get("cooldown", 0))
                wait = deadline-now
                if wait > 90:
                    raise HistoryError(f"Webull {label} cooling down; retry in "
                                       f"about {math.ceil(wait)}s")
                if wait >= 5:
                    self.notify(f"Webull {label}: waiting {math.ceil(wait)}s for cooldown…")
                if wait > 0:
                    self.sleep(wait)
                slot["next"] = max(deadline, self.clock())+interval
                response = None
                try:
                    response = method(*args, **kwargs)
                    response.raise_for_status()
                    value = response.json()
                    slot["cooldown"] = 0
                    return value
                except Exception as exc:
                    error_response = getattr(exc, "response", None)
                    if error_response is None:
                        error_response = response
                    status = getattr(exc, "http_status", None)
                    if status is None:
                        status = getattr(error_response, "status_code", None)
                    if status != 429:
                        raise HistoryError(f"Webull {label} request failed; check "
                                           "account access/authentication") from None
                    delay = self.retry_delay(error_response, interval)
                    slot["cooldown"] = self.clock()+delay
                    if attempt == 1:
                        raise HistoryError(f"Webull {label} still rate limited; "
                                           f"retry in about {math.ceil(delay)}s") from None
                    self.notify(f"Webull {label} rate limited; will retry once after cooldown.")

    def accounts(self):
        value = self.request(self.connect().account_v2.get_account_list, endpoint="accounts")
        if not isinstance(value, list) or any(not isinstance(a, dict) or not a.get("account_id")
                                              for a in value):
            raise HistoryError("Unexpected Webull account-list format")
        return value

    def history(self, account_id, start: datetime, end: datetime):
        if start.tzinfo is None or end.tzinfo is None or start >= end:
            raise HistoryError("History requires an ordered, timezone-aware date range")
        # SDK requires literal UTC Z, not the ET numeric offset used by older endpoints.
        def fmt(d):
            return d.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        key, seen, orders = None, set(), []
        for _ in range(200):
            args = dict(start_time=fmt(start), end_time=fmt(end))
            if key:
                args["pagination_key"] = key
            page = self.request(self.connect().order_v3.list_order_history, account_id, **args)
            if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                raise HistoryError("Unexpected Webull history format; nothing imported")
            for group in page["data"]:
                if not isinstance(group, dict) or not isinstance(group.get("orders"), list):
                    raise HistoryError("Unexpected Webull order group; nothing imported")
                for order in group["orders"]:
                    if (not isinstance(order, dict)
                            or not (order.get("order_id") or order.get("client_order_id"))):
                        raise HistoryError("Order lacks stable identity; nothing imported")
                    orders.append({"order": order, "group": {
                        k: v for k, v in group.items() if k != "orders"}})
            key = page.get("pagination_key")
            if not key:
                return orders
            if not isinstance(key, str) or key in seen:
                raise HistoryError("Webull pagination did not advance; nothing imported")
            seen.add(key)
        raise HistoryError("Webull history exceeded safety page limit; narrow the date range")
