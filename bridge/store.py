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
CREATE TABLE IF NOT EXISTS notifications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          INTEGER NOT NULL,
    kind        TEXT NOT NULL,       -- warn80 / exp3 / lock / sesslimit
    username    TEXT NOT NULL DEFAULT '',
    dedupe_key  TEXT NOT NULL UNIQUE,
    payload     TEXT NOT NULL DEFAULT '{}',  -- JSON event body
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending / sent
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT NOT NULL DEFAULT '',
    sent_at     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS session_violations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          INTEGER NOT NULL,
    username    TEXT NOT NULL,
    group_name  TEXT NOT NULL DEFAULT '',
    sessions    INTEGER NOT NULL DEFAULT 0,
    sess_limit  INTEGER NOT NULL DEFAULT 0,
    day         TEXT NOT NULL,
    UNIQUE(username, day)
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
            if "term_days" not in cols:
                # Length of the current period in days (0 = unknown /
                # no term). The shop needs the pending term's length
                # itself; deriving it from expire_unix - created_at
                # breaks for adopted users, whose created_at is the
                # adoption time, not the period start (Arman1339,
                # 2026-12-11: a 90-day manual renewal read back as
                # ~9 days and round-tripped into fake renewals).
                self._conn.execute(
                    "ALTER TABLE users ADD COLUMN term_days "
                    "INTEGER NOT NULL DEFAULT 0")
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

    # -- notification outbox --------------------------------------------------
    def enqueue_notification(self, kind: str, username: str,
                             dedupe_key: str, payload: dict) -> bool:
        """Insert a pending notification unless its dedupe key already
        exists. Returns True when a new row was created."""
        import json as _json
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO notifications "
                "(ts, kind, username, dedupe_key, payload) "
                "VALUES (?, ?, ?, ?, ?)",
                (int(time.time()), kind, username, dedupe_key,
                 _json.dumps(payload, ensure_ascii=False)))
            self._conn.commit()
            return cur.rowcount > 0

    def pending_notifications(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM notifications WHERE status='pending' "
                "ORDER BY id LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def mark_notification_sent(self, notif_id: int):
        with self._lock:
            self._conn.execute(
                "UPDATE notifications SET status='sent', sent_at=?, "
                "attempts=attempts+1 WHERE id=?",
                (int(time.time()), notif_id))
            self._conn.commit()

    def mark_notification_attempt(self, notif_id: int, error: str = ""):
        with self._lock:
            self._conn.execute(
                "UPDATE notifications SET attempts=attempts+1, "
                "last_error=? WHERE id=?", (error[:200], notif_id))
            self._conn.commit()

    def count_notifications(self, status: str = "") -> int:
        with self._lock:
            if status:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM notifications "
                    "WHERE status=?", (status,)).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM notifications").fetchone()
        return int(row["n"])

    # -- session-limit violations (monitor only) ------------------------------
    def record_violation(self, username: str, group_name: str,
                         sessions: int, sess_limit: int,
                         day: str) -> bool:
        """One violation row per user per day. True when newly recorded."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO session_violations "
                "(ts, username, group_name, sessions, sess_limit, day) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (int(time.time()), username, group_name, int(sessions),
                 int(sess_limit), day))
            self._conn.commit()
            return cur.rowcount > 0

    def list_violations(self, limit: int = 100) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM session_violations ORDER BY id DESC "
                "LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # -- kv (counters etc.) ---------------------------------------------------
    def get_kv(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_kv(self, key: str, value: str):
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)))
            self._conn.commit()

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
