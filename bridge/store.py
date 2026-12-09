"""SQLite registry for bridge-managed IBSng users + operation log.

The registry is the bridge's own source of truth for what IBSng cannot
hold: the traffic cap (IBSng's volume accounting is not used), the
expiry the shop asked for, the current password (so the panel can show
it and credential rotation can be verified) and who locked the user.
"""
from __future__ import annotations

import sqlite3
import threading
import time

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    username     TEXT PRIMARY KEY,
    user_id      INTEGER NOT NULL,
    password     TEXT NOT NULL DEFAULT '',
    group_name   TEXT NOT NULL DEFAULT '',
    cap_bytes    INTEGER NOT NULL DEFAULT 0,   -- 0 = unlimited
    expire_unix  INTEGER NOT NULL DEFAULT 0,   -- 0 = no expiry
    telegram_id  TEXT NOT NULL DEFAULT '',
    comment      TEXT NOT NULL DEFAULT '',
    lock_source  TEXT NOT NULL DEFAULT '',     -- '', 'shop', 'quota', 'panel'
    created_at   INTEGER NOT NULL,
    updated_at   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         INTEGER NOT NULL,
    kind       TEXT NOT NULL,        -- create/update/delete/lock/unlock/...
    username   TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"""


class Store:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            cols = [r["name"] for r in self._conn.execute(
                "PRAGMA table_info(users)").fetchall()]
            if "source" not in cols:
                # 'bridge' = created by the bridge; 'adopted' = a
                # pre-existing IBSng user registered from the panel,
                # waiting to be claimed by a shop order.
                self._conn.execute(
                    "ALTER TABLE users ADD COLUMN source "
                    "TEXT NOT NULL DEFAULT 'bridge'")
            self._conn.commit()

    # -- users ------------------------------------------------------------
    def upsert_user(self, **fields):
        now = int(time.time())
        fields.setdefault("created_at", now)
        fields["updated_at"] = now
        cols = list(fields)
        with self._lock:
            self._conn.execute(
                f"INSERT INTO users ({', '.join(cols)}) VALUES "
                f"({', '.join('?' for _ in cols)}) "
                "ON CONFLICT(username) DO UPDATE SET "
                + ", ".join(f"{c}=excluded.{c}" for c in cols
                            if c not in ("username", "created_at")),
                [fields[c] for c in cols])
            self._conn.commit()

    def get_user(self, username: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE username=?", (username,)).fetchone()
        return dict(row) if row else None

    def delete_user(self, username: str):
        with self._lock:
            self._conn.execute("DELETE FROM users WHERE username=?",
                               (username,))
            self._conn.commit()

    def list_users(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM users ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    def set_lock_source(self, username: str, source: str):
        with self._lock:
            self._conn.execute(
                "UPDATE users SET lock_source=?, updated_at=? WHERE username=?",
                (source, int(time.time()), username))
            self._conn.commit()

    # -- events -------------------------------------------------------------
    def log(self, kind: str, username: str = "", detail: str = ""):
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (ts, kind, username, detail) "
                "VALUES (?, ?, ?, ?)",
                (int(time.time()), kind, username, detail[:500]))
            self._conn.commit()

    def recent_events(self, limit: int = 100) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?",
                (limit,)).fetchall()
        return [dict(r) for r in rows]

    # -- kv (counters etc.) ---------------------------------------------------
    def next_counter(self, key: str = "user_counter",
                     start: int = 1) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            value = int(row["value"]) + 1 if row else int(start)
            self._conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)))
            self._conn.commit()
            return value
