"""Durable, append-only weekly-map snapshots and session-wide NDF samples."""

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from src.data.gex_expiry import normalize_expiry_map, reconcile, snapshot_day, week_start
from src.data.gexfocus import ET, number, timestamp


def dumps(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class WeeklyGexStore:
    def __init__(self, path="data/gex_weekly.sqlite"):
        self.path = Path(path).expanduser().resolve()

    @contextmanager
    def connect(self, *, write=False):
        if not write and not self.path.exists():
            yield None
            return
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, timeout=10)
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            if tables and not {"expiry_maps", "ndf_samples"} <= tables:
                conn.close()
                raise ValueError("Selected cache is not a weekly GEX database")
            os.chmod(self.path, 0o600)
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS expiry_maps(
                  id INTEGER PRIMARY KEY,symbol TEXT NOT NULL,week TEXT NOT NULL,
                  source_ts TEXT NOT NULL,observed_at TEXT NOT NULL,hash TEXT NOT NULL,
                  normalized TEXT NOT NULL,raw TEXT NOT NULL,comparison TEXT NOT NULL,
                  UNIQUE(symbol,source_ts,hash));
                CREATE INDEX IF NOT EXISTS maps_week ON expiry_maps(symbol,week,observed_at);
                CREATE TABLE IF NOT EXISTS ndf_samples(
                  id INTEGER PRIMARY KEY,symbol TEXT NOT NULL,week TEXT NOT NULL,
                  session TEXT NOT NULL,source_ts TEXT NOT NULL,observed_at TEXT NOT NULL,
                  origin TEXT NOT NULL,payload TEXT NOT NULL,raw TEXT NOT NULL,hash TEXT NOT NULL,
                  UNIQUE(symbol,source_ts,origin,hash));
                CREATE INDEX IF NOT EXISTS ndf_week
                    ON ndf_samples(symbol,week,source_ts,observed_at);
                CREATE TABLE IF NOT EXISTS collector_state(
                    symbol TEXT PRIMARY KEY,payload TEXT NOT NULL);
            """)
            if "raw" not in {r[1] for r in conn.execute("PRAGMA table_info(ndf_samples)")}:
                conn.execute("ALTER TABLE ndf_samples ADD COLUMN raw TEXT")
        else:
            conn = sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def capture(self, symbol, raw_map=None, *, aggregate=None, flow=None, history=None,
                observed_at=None, collector=None):
        observed = timestamp(observed_at) if observed_at else datetime.now(UTC)
        if observed is None:
            raise ValueError("Capture requires a timezone-aware observed time")
        symbol = symbol.upper()
        frame = normalize_expiry_map(raw_map, symbol) if raw_map else None
        if frame and timestamp(frame["source_ts"]) > observed:
            raise ValueError("Future map source timestamp")
        records = []
        if flow and timestamp(flow.get("timestamp")) and number(flow.get("ndf")) is not None:
            records.append(("live_stream", flow))
        for row in history or []:
            if not isinstance(row, dict) or str(row.get("ticker", symbol)).upper() != symbol:
                raise ValueError("Unexpected NDF history ticker/envelope")
            source = timestamp(row.get("ts"))
            if source is None or number(row.get("ndf")) is None:
                raise ValueError("Invalid NDF history row")
            records.append(("vendor_history", {**row, "timestamp": source.isoformat()}))
        samples = []
        for origin, row in records:
            source = timestamp(row["timestamp"])
            if source > observed:
                raise ValueError("Future NDF timestamp")
            session = source.astimezone(ET).date()
            # Keep scalar flow fields only. Never attach expiry labels to session NDF.
            payload = {k: number(row.get(k)) for k in (
                "ndf", "price", "fep", "threshold_long", "threshold_short", "net_premium",
                "net_call_premium", "net_put_premium", "net_premium_0dte")}
            text = dumps(payload)
            raw = dumps(row)
            samples.append((symbol, week_start(session), session.isoformat(), source.isoformat(),
                            observed.isoformat(), origin, text, raw,
                            hashlib.sha256((text+raw).encode()).hexdigest()))
        if frame is None and not samples and collector is None:
            return {"maps_added": 0, "ndf_added": 0}
        counts = {"maps_added": 0, "ndf_added": 0}
        with self.connect(write=True) as conn:
            if collector is not None:
                conn.execute("INSERT INTO collector_state VALUES(?,?) ON CONFLICT(symbol) "
                             "DO UPDATE SET payload=excluded.payload "
                             "WHERE payload!=excluded.payload",
                             (symbol, dumps(collector)))
            if frame:
                text = dumps(raw_map)
                cursor = conn.execute("INSERT OR IGNORE INTO expiry_maps "
                                      "(symbol,week,source_ts,observed_at,hash,"
                                      "normalized,raw,comparison) "
                                      "VALUES(?,?,?,?,?,?,?,?)",
                                      (symbol, week_start(snapshot_day(frame)), frame["source_ts"],
                                       observed.isoformat(),
                                       hashlib.sha256(text.encode()).hexdigest(),
                                       dumps(frame), text, dumps(reconcile(frame, aggregate))))
                counts["maps_added"] = cursor.rowcount
            before = conn.total_changes
            conn.executemany("INSERT OR IGNORE INTO ndf_samples "
                             "(symbol,week,session,source_ts,observed_at,origin,payload,raw,hash) "
                              "VALUES(?,?,?,?,?,?,?,?,?)", samples)
            counts["ndf_added"] = conn.total_changes-before
        return counts

    def weeks(self, symbol):
        symbol = symbol.upper()
        with self.connect() as conn:
            if conn is None:
                return []
            return [row[0] for row in conn.execute(
                "SELECT week FROM expiry_maps WHERE symbol=? UNION "
                "SELECT week FROM ndf_samples WHERE symbol=? ORDER BY week DESC", (symbol, symbol))]

    def snapshots(self, symbol, week):
        symbol = symbol.upper()
        with self.connect() as conn:
            if conn is None:
                return []
            return [dict(row) for row in conn.execute(
                "SELECT id,source_ts,observed_at FROM expiry_maps WHERE symbol=? AND week=? "
                "ORDER BY observed_at DESC,id DESC", (symbol, week))]

    def view(self, symbol, week, *, snapshot_id=None):
        """Cached only. Historical selection never borrows later observed flow."""
        symbol = symbol.upper()
        with self.connect() as conn:
            if conn is None:
                return {"map": None, "ndf": [], "comparison": {}, "observed_at": None}
            args = [symbol, week]
            where = "symbol=? AND week=?"
            if snapshot_id is not None:
                where += " AND id=?"
                args.append(snapshot_id)
            row = conn.execute("SELECT * FROM expiry_maps WHERE "+where+
                               " ORDER BY observed_at DESC,id DESC LIMIT 1", args).fetchone()
            if snapshot_id is not None and row is None:
                raise ValueError("Saved snapshot not found in this symbol/week")
            cutoff = (row["observed_at"] if row and snapshot_id is not None
                      else datetime.now(UTC).isoformat())
            samples = conn.execute("SELECT id,symbol,week,session,source_ts,"
                                   "observed_at,origin,payload "
                                   "FROM ndf_samples WHERE symbol=? AND week=? "
                                   "AND observed_at<=? AND source_ts<=? "
                                   "ORDER BY source_ts,observed_at,id",
                                   (symbol, week, cutoff, cutoff))
            # At a source-clock tie prefer the last actually observed revision/origin.
            by_time = {}
            for sample in samples:
                by_time[sample["source_ts"]] = {**dict(sample), **json.loads(sample["payload"])}
            status = conn.execute("SELECT payload FROM collector_state WHERE symbol=?",
                                  (symbol,)).fetchone()
            return {"map": json.loads(row["normalized"]) if row else None,
                    "ndf": list(by_time.values()),
                    "comparison": json.loads(row["comparison"]) if row else {},
                    "observed_at": row["observed_at"] if row else None,
                    "snapshot_id": row["id"] if row else None,
                    "collector": json.loads(status[0]) if status and snapshot_id is None else None}
