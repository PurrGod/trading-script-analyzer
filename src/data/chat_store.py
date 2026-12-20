"""Persistent MCP chat log, one row per message, grouped by ET session day.

Keeps the conversations so a past trading day's questions and answers can be
reopened in the chat panel. Local SQLite only; the browser never stores them.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
DEFAULT_DB = Path("data") / "mcp_chat.sqlite"


def _conn(db) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db), timeout=10)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS chat_messages("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, day TEXT, role TEXT, "
        "content TEXT, tools TEXT)")
    return conn


def append(role: str, content: str, tools: list | None = None, *, db=DEFAULT_DB,
           now: datetime | None = None) -> None:
    now = now or datetime.now(ET)
    Path(db).parent.mkdir(parents=True, exist_ok=True)
    conn = _conn(db)
    with conn:
        conn.execute(
            "INSERT INTO chat_messages(ts, day, role, content, tools) VALUES (?,?,?,?,?)",
            (now.isoformat(timespec="seconds"), now.date().isoformat(), role,
             content or "", json.dumps(tools or [])))
    conn.close()


def day_messages(day: str, *, db=DEFAULT_DB) -> list[dict]:
    if not Path(db).exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{Path(db)}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT ts, role, content, tools FROM chat_messages WHERE day=? "
            "ORDER BY id", (day,)).fetchall()
        conn.close()
    except sqlite3.Error:
        return []
    out = []
    for r in rows:
        try:
            tools = json.loads(r["tools"] or "[]")
        except ValueError:
            tools = []
        out.append({"ts": r["ts"], "role": r["role"], "content": r["content"],
                    "tools": tools})
    return out


def days(*, db=DEFAULT_DB) -> list[dict]:
    if not Path(db).exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{Path(db)}?mode=ro", uri=True, timeout=5)
        rows = conn.execute(
            "SELECT day, COUNT(*) n FROM chat_messages GROUP BY day ORDER BY day").fetchall()
        conn.close()
    except sqlite3.Error:
        return []
    return [{"day": d, "count": n} for d, n in rows]


def clear_day(day: str, *, db=DEFAULT_DB) -> int:
    if not Path(db).exists():
        return 0
    conn = _conn(db)
    with conn:
        cur = conn.execute("DELETE FROM chat_messages WHERE day=?", (day,))
    n = cur.rowcount
    conn.close()
    return n
