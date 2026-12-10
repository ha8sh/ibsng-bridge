"""One-way notification client for the watcher outbox.

POSTs JSON events to the bot-side notify URL (config "bot_notify_url").
Best-effort by design: an unset URL or any failure simply leaves the
outbox rows pending for the next watcher tick — the watcher never
crashes or spams because of notifications.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request


class NotifyClient:
    def __init__(self, url: str, timeout: float = 6.0, token: str = ""):
        self.url = (url or "").strip()
        self.timeout = timeout
        self.token = (token or "").strip()

    @property
    def configured(self) -> bool:
        return bool(self.url)

    def post_event(self, payload: dict) -> tuple[bool, str]:
        """-> (sent, error). sent only on an HTTP 2xx response."""
        if not self.configured:
            return False, "bot_notify_url not set"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        if self.token:
            # The bot's notify endpoint believes only the bridge backend
            # token (the same one the shop's IBSng server keeps).
            req.add_header("X-Internal-Token", self.token)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                if 200 <= resp.status < 300:
                    return True, ""
                return False, f"http {resp.status}"
        except urllib.error.HTTPError as e:
            return False, f"http {e.code}"
        except Exception as e:  # noqa: BLE001 - never propagate
            return False, f"{type(e).__name__}: {e}"[:200]
