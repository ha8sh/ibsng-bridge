"""Bridge configuration: a single JSON file next to the data directory.

Secrets (IBSng admin password, API token, agent token, panel password hash)
live only in this file. The installer creates it with mode 0600.
The web panel edits it through save(); passwords are shown masked there.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets as _secrets
import threading

DEFAULTS = {
    "listen": {"host": "0.0.0.0", "port": 18090},
    "api_token": "",
    "panel": {
        # sha256(salt + password); set on first run by the installer or
        # via the panel itself. Empty means the panel asks to set one.
        "password_salt": "",
        "password_hash": "",
        "session_secret": "",
    },
    "ibsng": {
        "host": "127.0.0.1",
        "port": 110,
        "admin": "muse_bridge",
        "password": "",
        "default_group": "",
        "default_credit": 1,
    },
    "groups": [],  # IBSng group names the bridge may create users in
    "patterns": {
        # Tokens: {random:N} {alpha:N} {digits:N} {chars:N}
        #         {telegram_id} {counter} / {counter:N} {date}
        "username": "ping{counter}",
        "password": "{digits:3}",
        "counter_start": 1000,
    },
    "agent": {
        "url": "",      # e.g. http://10.0.0.3:18091 ; empty = no usage data
        "token": "",
        "timeout": 6,
    },
    "watcher": {
        "enabled": True,
        "interval_seconds": 300,
    },
    # Optional: URL the watcher POSTs notification events to (the bot's
    # internal notify endpoint). Empty = events accumulate in the
    # outbox as pending and are retried every tick once a URL is set.
    "bot_notify_url": "",
    # Optional per-group concurrent-session limits, MONITOR/ALERT only
    # (the watcher records a violation + admin event; it never kicks
    # or locks for this). {"<IBSng group>": <max sessions>}; {} = off.
    "session_limits": {},
}


def _deep_merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    def __init__(self, path: str):
        self.path = path
        # The HTTP server is threaded and, since Issue #7, the shop
        # panel writes settings through the API while the bridge panel
        # may write too. save() serialises on this lock, and writers
        # doing read-modify-write (Service.set_session_limits /
        # set_groups) hold it across the whole operation so updates
        # cannot be lost between writers. Re-entrant: save() is called
        # while the lock is already held there.
        self.lock = threading.RLock()
        self.data = _deep_merge(DEFAULTS, self._load())

    def _load(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def save(self):
        with self.lock:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            # Unique tmp name per writer: a fixed name raced under the
            # threaded server (one writer replaced the tmp file out
            # from under another -> FileNotFoundError 500s, lost
            # updates, corruption risk).
            tmp = (f"{self.path}.tmp.{os.getpid()}."
                   f"{threading.get_ident()}.{_secrets.token_hex(4)}")
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    # -- panel password ---------------------------------------------------
    def set_panel_password(self, password: str):
        salt = _secrets.token_hex(16)
        self.data["panel"]["password_salt"] = salt
        self.data["panel"]["password_hash"] = hash_password(salt, password)
        if not self.data["panel"].get("session_secret"):
            self.data["panel"]["session_secret"] = _secrets.token_hex(32)

    def check_panel_password(self, password: str) -> bool:
        panel = self.data["panel"]
        if not panel.get("password_hash"):
            return False
        candidate = hash_password(panel["password_salt"], password)
        return hmac.compare_digest(candidate, panel["password_hash"])

    @property
    def panel_password_set(self) -> bool:
        return bool(self.data["panel"].get("password_hash"))


def hash_password(salt: str, password: str) -> str:
    return hashlib.sha256((salt + "\x00" + password).encode("utf-8")).hexdigest()


def new_token(nbytes: int = 24) -> str:
    return _secrets.token_urlsafe(nbytes)
