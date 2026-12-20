"""Private SQLite journal: broker truth and editable user overlays never overwrite each other."""

import csv
import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path

from src.journal.matching import project
from src.journal.store import FIELDS, _row_to_trade, session_for

ANNOTATIONS = {"notes", "thesis", "signal_type", "signal_id", "verdict", "exit_reason",
               "followed_plan", "excluded"}
GROUP_ANNOTATIONS = {"thesis", "exit_reason", "followed_plan", "signal_type", "notes"}
EDITABLE = (set(FIELDS) - {"id", "timestamp", "pnl_dollars", "pnl_pct"}) | ANNOTATIONS | {"state"}


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


class JournalDB:
    def __init__(self, path=None):
        from src.config import settings

        self.path = Path(path or os.environ.get("JOURNAL_DB") or settings.journal_db).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=15)
        self.conn.row_factory = sqlite3.Row
        tables = {row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        expected = {"meta", "broker_orders", "broker_revisions", "entries"}
        if tables and not expected <= tables:
            self.conn.close()
            raise ValueError("Selected database is not a journal database; no tables modified")
        os.chmod(self.path, 0o600)
        self.conn.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS broker_orders(
                account TEXT NOT NULL,order_id TEXT NOT NULL,payload TEXT NOT NULL,
                hash TEXT NOT NULL,first_seen TEXT NOT NULL,last_seen TEXT NOT NULL,
                PRIMARY KEY(account,order_id));
            CREATE TABLE IF NOT EXISTS broker_revisions(
                account TEXT NOT NULL,order_id TEXT NOT NULL,hash TEXT NOT NULL,
                payload TEXT NOT NULL,seen_at TEXT NOT NULL,
                PRIMARY KEY(account,order_id,hash));
            CREATE TABLE IF NOT EXISTS entries(
                id INTEGER PRIMARY KEY,source_key TEXT UNIQUE NOT NULL,
                account TEXT,base TEXT NOT NULL,user TEXT NOT NULL DEFAULT '{}',
                reviewed INTEGER NOT NULL DEFAULT 0,needs_review INTEGER NOT NULL DEFAULT 1,
                active INTEGER NOT NULL DEFAULT 1,broker_changed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS trade_groups(
                id INTEGER PRIMARY KEY,date TEXT NOT NULL,title TEXT NOT NULL,
                thesis TEXT NOT NULL DEFAULT '',exit_reason TEXT NOT NULL DEFAULT '',
                followed_plan TEXT NOT NULL DEFAULT '',signal_type TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS trade_group_members(
                group_id INTEGER NOT NULL REFERENCES trade_groups(id) ON DELETE CASCADE,
                entry_id INTEGER NOT NULL UNIQUE REFERENCES entries(id) ON DELETE CASCADE,
                PRIMARY KEY(group_id,entry_id));
        """)

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def get_meta(self, key):
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key, value):
        with self.conn:
            self.conn.execute("INSERT INTO meta VALUES(?,?) ON CONFLICT(key) "
                              "DO UPDATE SET value=excluded.value",
                              (key, str(value)))

    def append_manual(self, trade):
        now = datetime.now(UTC)
        trade.timestamp = now.isoformat()
        if not trade.date:
            from src.journal.matching import ET

            trade.date = now.astimezone(ET).date().isoformat()
        trade.session = trade.session or session_for(trade.entry_time)
        trade.compute_pnl()
        base = {**trade.to_row(), "state": "complete"}
        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO entries(source_key,base,reviewed,needs_review,created_at) "
                "VALUES(?,?,1,0,?)",
                ("manual:"+str(uuid.uuid4()), encode(base), now.isoformat()))
        trade.id = cursor.lastrowid
        return trade

    def migrate_csv(self, path):
        """Import once, with an exact private backup. Never edit/remove the source CSV."""
        path = Path(path)
        marker = "migrated:"+str(path.resolve())
        if not path.exists() or self.get_meta(marker):
            return 0
        raw = path.read_bytes()
        # Parse/validate before marking migration complete or touching the database.
        rows = list(csv.DictReader(raw.decode("utf-8-sig").splitlines(keepends=True)))
        trades = [_row_to_trade(row) for row in rows]
        if rows and not {"symbol", "entry_price", "exit_price"}.issubset(rows[0]):
            raise ValueError("Unrecognized journal CSV; original preserved")
        backup_dir = self.path.parent / "journal-backups"
        backup_dir.mkdir(mode=0o700, exist_ok=True)
        backup = backup_dir / (path.name+"."+hashlib.sha256(raw).hexdigest()[:16]+".bak")
        if not backup.exists():
            with backup.open("xb") as fh:
                os.chmod(backup, 0o600)
                fh.write(raw)
        now = datetime.now(UTC).isoformat()
        with self.conn:
            for index, trade in enumerate(trades):
                base = trade.to_row()
                base["state"] = "complete"
                source = f"legacy:{path.resolve()}:{index}"
                free_id = trade.id > 0 and not self.conn.execute(
                    "SELECT 1 FROM entries WHERE id=?", (trade.id,)).fetchone()
                self.conn.execute("INSERT INTO entries(id,source_key,base,reviewed,"
                                  "needs_review,created_at) "
                                  "VALUES(?,?,?,1,0,?)",
                                  (trade.id if free_id else None, source, encode(base), now))
            self.conn.execute("INSERT INTO meta VALUES(?,?)", (marker, str(backup)))
        return len(trades)

    def sync(self, account, records):
        """All pages fetched first. One atomic import and deterministic projection rebuild."""
        now = datetime.now(UTC).isoformat()
        counts = {"new_orders": 0, "changed_orders": 0, "new_trades": 0, "changed_trades": 0}
        with self.conn:
            for record in records:
                order = record["order"]
                identity = str(order.get("order_id") or order["client_order_id"])
                payload, hashed = encode(record), digest(record)
                existing = self.conn.execute("SELECT hash FROM broker_orders "
                                             "WHERE account=? AND order_id=?",
                                             (account, identity)).fetchone()
                if existing and existing[0] == hashed:
                    continue
                counts["changed_orders" if existing else "new_orders"] += 1
                self.conn.execute("INSERT OR IGNORE INTO broker_revisions VALUES(?,?,?,?,?)",
                                  (account, identity, hashed, payload, now))
                self.conn.execute("INSERT INTO broker_orders VALUES(?,?,?,?,?,?) "
                                  "ON CONFLICT(account,order_id) DO UPDATE SET "
                                  "payload=excluded.payload,hash=excluded.hash,last_seen=excluded.last_seen",
                                  (account, identity, payload, hashed, now, now))
            cached = [json.loads(row[0]) for row in self.conn.execute(
                "SELECT payload FROM broker_orders WHERE account=?", (account,))]
            projections = project(cached)
            prefix = "webull:"+hashlib.sha256(account.encode()).hexdigest()+":"
            current_keys = set()
            for identity, base in projections.items():
                source = prefix+identity
                current_keys.add(source)
                old = self.conn.execute("SELECT base,active FROM entries WHERE source_key=?",
                                        (source,)).fetchone()
                payload = encode(base)
                if not old:
                    self.conn.execute("INSERT INTO entries(source_key,account,base,created_at) "
                                      "VALUES(?,?,?,?)",
                                      (source, account, payload, now))
                    counts["new_trades"] += 1
                elif old[0] != payload or not old[1]:
                    # Notes/overrides/review history remain untouched. A changed broker
                    # projection reopens the review queue rather than hiding a correction.
                    self.conn.execute("UPDATE entries SET base=?,active=1,needs_review=1,"
                                      "broker_changed=1 "
                                      "WHERE source_key=?", (payload, source))
                    counts["changed_trades"] += 1
            for row in self.conn.execute("SELECT id,source_key FROM entries "
                                         "WHERE account=? AND active=1", (account,)):
                if row["source_key"] not in current_keys:
                    self.conn.execute("UPDATE entries SET active=0,needs_review=1,"
                                      "broker_changed=1 WHERE id=?",
                                      (row["id"],))
        return counts

    def entries(self, *, include_inactive=False):
        sql = ("SELECT e.*,tg.id AS group_id,tg.date AS group_date,tg.title AS group_title,"
               "tg.thesis AS group_thesis,tg.exit_reason AS group_exit_reason,"
               "tg.followed_plan AS group_followed_plan,tg.signal_type AS group_signal_type,"
               "tg.notes AS group_notes FROM entries e "
               "LEFT JOIN trade_group_members tgm ON tgm.entry_id=e.id "
               "LEFT JOIN trade_groups tg ON tg.id=tgm.group_id"
               + ("" if include_inactive else " WHERE e.active=1") + " ORDER BY e.id")
        result = []
        for row in self.conn.execute(sql):
            base, user = json.loads(row["base"]), json.loads(row["user"])
            effective = {**base, **user}
            effective.update(id=row["id"], source_key=row["source_key"],
                             account_label=(self.get_meta("account_label:"+row["account"])
                                            or "Webull account") if row["account"] else "Manual",
                             reviewed=bool(row["reviewed"]), needs_review=bool(row["needs_review"]),
                             active=bool(row["active"]), broker_changed=bool(row["broker_changed"]),
                             group_id=row["group_id"], group_date=row["group_date"],
                             group_title=row["group_title"], group_thesis=row["group_thesis"],
                             group_exit_reason=row["group_exit_reason"],
                             group_followed_plan=row["group_followed_plan"],
                             group_signal_type=row["group_signal_type"],
                             group_notes=row["group_notes"],
                             broker=base, overrides=user)
            result.append(effective)
        return result

    def prepare_group(self, identities):
        """Validate a same-day selection and return any existing shared group."""
        ids = list(dict.fromkeys(int(identity) for identity in identities))
        if len(ids) < 2:
            raise ValueError("A trade group needs at least two distinct trade IDs")
        members = [self.get(identity) for identity in ids]
        if any(not entry["active"] for entry in members):
            raise ValueError("Archived trades cannot be added to a group")
        dates = {entry.get("date") for entry in members}
        if len(dates) != 1 or not next(iter(dates)):
            raise ValueError("All grouped trades must be from the same trading date")
        if any(entry.get("skipped") == "Y" for entry in members):
            raise ValueError("Skipped signals cannot be grouped with executed trades")

        group_ids = {entry["group_id"] for entry in members if entry["group_id"] is not None}
        if len(group_ids) > 1:
            raise ValueError("Selected trades belong to different groups")
        group = None
        if group_ids:
            group_id = next(iter(group_ids))
            existing_members = {row[0] for row in self.conn.execute(
                "SELECT entry_id FROM trade_group_members WHERE group_id=?", (group_id,))}
            if not existing_members <= set(ids):
                missing = ", ".join(str(identity) for identity in sorted(existing_members-set(ids)))
                raise ValueError(f"Include the group's other member IDs too: {missing}")
            row = self.conn.execute("SELECT * FROM trade_groups WHERE id=?", (group_id,)).fetchone()
            group = dict(row)
        return {"ids": ids, "members": members, "date": next(iter(dates)), "group": group}

    def save_group(self, identities, title, annotations):
        if not annotations.keys() <= GROUP_ANNOTATIONS:
            raise ValueError("Unsupported shared group field")
        title = str(title).strip()
        if not title:
            raise ValueError("Group title cannot be blank")
        if annotations.get("followed_plan", "") not in ("", "Y", "N"):
            raise ValueError("Followed plan must be Y, N or blank")
        prepared = self.prepare_group(identities)
        values = {key: annotations.get(key, "") for key in GROUP_ANNOTATIONS}
        now = datetime.now(UTC).isoformat()
        with self.conn:
            # Revalidate after entering the write transaction to avoid a stale membership check.
            prepared = self.prepare_group(identities)
            if prepared["group"]:
                group_id = prepared["group"]["id"]
                self.conn.execute(
                    "UPDATE trade_groups SET title=?,thesis=?,exit_reason=?,followed_plan=?,"
                    "signal_type=?,notes=? WHERE id=?",
                    (title, values["thesis"], values["exit_reason"], values["followed_plan"],
                     values["signal_type"], values["notes"], group_id))
            else:
                cursor = self.conn.execute(
                    "INSERT INTO trade_groups(date,title,thesis,exit_reason,followed_plan,"
                    "signal_type,notes,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (prepared["date"], title, values["thesis"], values["exit_reason"],
                     values["followed_plan"], values["signal_type"], values["notes"], now))
                group_id = cursor.lastrowid
            self.conn.executemany(
                "INSERT OR IGNORE INTO trade_group_members(group_id,entry_id) VALUES(?,?)",
                ((group_id, identity) for identity in prepared["ids"]))
        return group_id

    def group_summary(self, group_id):
        row = self.conn.execute("SELECT * FROM trade_groups WHERE id=?", (group_id,)).fetchone()
        if row is None:
            raise ValueError("Trade group not found")
        group = dict(row)
        members = [entry for entry in self.entries(include_inactive=True)
                   if entry["group_id"] == group_id]
        included = [entry for entry in members if entry["active"]
                    and entry.get("state") == "complete" and not entry.get("excluded")
                    and entry.get("skipped") != "Y"]
        gross_pnl = sum((float(entry.get("exit_price", 0)) -
                         float(entry.get("entry_price", 0))) *
                        int(entry.get("quantity", 0)) * 100 for entry in included)
        group.update(members=members, member_ids=[entry["id"] for entry in members],
                     member_count=len(members),
                     complete_count=len(included), gross_pnl=gross_pnl,
                     unresolved_count=len(members)-len(included))
        return group

    def groups(self):
        return [self.group_summary(row[0]) for row in self.conn.execute(
            "SELECT id FROM trade_groups ORDER BY date DESC,id DESC")]

    def get(self, identity):
        entry = next((e for e in self.entries(include_inactive=True) if e["id"] == identity), None)
        if entry is None:
            raise ValueError("Journal entry not found")
        return entry

    def edit(self, identity, changes, *, reviewed=True, _commit=True):
        if not changes.keys() <= EDITABLE:
            raise ValueError("Unsupported edit field")
        entry = self.get(identity)
        overrides = {**entry["overrides"], **changes}
        # Validate numeric/date fields and P&L inputs before persisting an overlay.
        candidate = {**entry["broker"], **overrides}
        for field in ("entry_price", "exit_price", "strike", "quantity"):
            if field in candidate:
                from src.journal.matching import number

                if number(candidate[field]) < 0:
                    raise ValueError(f"{field} cannot be negative")
        if "quantity" in candidate:
            q = number(candidate["quantity"])
            if q <= 0 or q != int(q):
                raise ValueError("Quantity must be a positive integer")
        if candidate.get("followed_plan", "") not in ("", "Y", "N"):
            raise ValueError("Followed plan must be Y, N or blank")
        if candidate.get("direction") and candidate["direction"] not in {"CALL", "PUT"}:
            raise ValueError("Direction must be CALL or PUT")
        if "excluded" in candidate and not isinstance(candidate["excluded"], bool):
            raise ValueError("Excluded must be true or false")
        states = {"complete", "open", "provisional", "unmatched", "unsupported"}
        if candidate.get("state") not in states:
            raise ValueError("Invalid journal state")
        if candidate.get("state") == "complete":
            required = {"symbol", "direction", "quantity", "entry_price", "exit_price"}
            if not required <= candidate.keys():
                raise ValueError("Completed entries require contract, quantity "
                                 "and entry/exit premiums")
        if candidate.get("date"):
            datetime.strptime(candidate["date"], "%Y-%m-%d")
        for field in ("entry_time", "exit_time"):
            value = candidate.get(field)
            if value:
                datetime.strptime(value, "%H:%M:%S" if value.count(":") == 2 else "%H:%M")
        encode(overrides)
        with self.conn if _commit else nullcontext():
            self.conn.execute("UPDATE entries SET user=?,reviewed=?,needs_review=?,"
                              "broker_changed=0 WHERE id=?",
                              (encode(overrides), int(reviewed), int(not reviewed), identity))

    def trades(self):
        """Only completed, included rows contribute to stats/CSV trade exports."""
        rows = []
        for entry in self.entries():
            if entry.get("state") != "complete" or entry.get("excluded"):
                continue
            values = {field: entry.get(field, "") for field in FIELDS}
            values.update(id=entry["id"], signal_type=entry.get("signal_type") or "MANUAL",
                          skipped=entry.get("skipped") or "N",
                          followed_plan=entry.get("followed_plan") or "")
            trade = _row_to_trade(values)
            trade.session = entry.get("session") or session_for(trade.entry_time)
            trade.compute_pnl()
            rows.append(trade)
        return rows

    def export_csv(self, dest):
        target = Path(dest).expanduser()
        if target.resolve() == self.path.resolve():
            raise ValueError("Export cannot overwrite the journal database")
        # Exclusive create prevents accidentally clobbering an existing journal/export.
        with target.open("x", newline="") as fh:
            os.chmod(target, 0o600)
            extra = ["thesis", "signal_id", "broker_entry_at", "broker_exit_at",
                     "reviewed", "needs_review", "account_label", "group_id", "group_date",
                     "group_title", "group_thesis", "group_exit_reason", "group_followed_plan",
                     "group_signal_type", "group_notes"]
            writer = csv.DictWriter(fh, fieldnames=FIELDS+extra)
            writer.writeheader()
            entries = {e["id"]: e for e in self.entries()}
            for trade in self.trades():
                entry = entries[trade.id]
                row = trade.to_row()
                row.update({k: ("" if entry.get(k) is None else entry[k]) for k in extra})
                row.update(broker_entry_at=entry["broker"].get("entry_at", ""),
                           broker_exit_at=entry["broker"].get("exit_at", ""))
                writer.writerow(row)

    def merge_manual(self, imported_id, manual_id):
        imported, manual = self.get(imported_id), self.get(manual_id)
        if (not imported["source_key"].startswith("webull:")
                or not manual["source_key"].startswith(("legacy:", "manual:"))):
            raise ValueError("Merge requires a Webull entry and a migrated manual entry")
        if not imported["active"] or not manual["active"]:
            raise ValueError("Cannot merge an inactive entry")
        for key in ("symbol", "direction", "expiry", "strike", "date", "quantity"):
            if manual.get(key) and imported.get(key) and manual[key] != imported[key]:
                raise ValueError("Manual/imported contracts disagree; no merge performed")
        changes = {}
        for key in ANNOTATIONS - {"excluded"}:
            if manual.get(key) and not imported.get(key):
                changes[key] = manual[key]
        if imported.get("notes") and manual.get("notes") and imported["notes"] != manual["notes"]:
            changes["notes"] = imported["notes"]+"\nManual journal notes: "+manual["notes"]
        with self.conn:
            self.edit(imported_id, changes, _commit=False)
            self.conn.execute("UPDATE entries SET active=0 WHERE id=?", (manual_id,))
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",
                              (f"merged:{manual_id}", str(imported_id)))
