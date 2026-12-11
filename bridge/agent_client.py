"""Client for the s3 usage agent.

The agent (agent/agent.py, running on the ocserv server) is the source of
truth for per-user traffic usage and caps, because IBSng's own volume
accounting is unreliable. All calls are best-effort: when the agent is not
configured or unreachable, usage reads as None and the bridge keeps working
(IBSng account management never depends on the agent).
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
import urllib.error


class AgentClient:
    def __init__(self, url: str, token: str, timeout: float = 6.0):
        self.url = (url or "").rstrip("/")
        self.token = token or ""
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.url)

    def _request(self, method: str, path: str, body: dict | None = None,
                 timeout: float | None = None):
        if not self.configured:
            return None
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method)
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(
                    req, timeout=self.timeout if timeout is None else timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            return None

    def health(self) -> dict | None:
        return self._request("GET", "/health")

    def get_usage(self, username: str) -> dict | None:
        """-> {"username", "used_bytes", "cap_bytes", "over_cap"} or None"""
        return self._request("GET", f"/usage/{urllib.parse.quote(username)}")

    def get_all_usage(self) -> dict | None:
        """-> {"users": {username: {...}}} or None"""
        return self._request("GET", "/usage")

    def set_cap(self, username: str, cap_bytes: int) -> bool:
        return self._request(
            "POST", f"/caps/{urllib.parse.quote(username)}",
            {"cap_bytes": int(cap_bytes)}) is not None

    def delete_cap(self, username: str) -> bool:
        return self._request(
            "DELETE", f"/caps/{urllib.parse.quote(username)}") is not None

    def reset_usage(self, username: str) -> bool:
        return self._request(
            "POST", f"/reset/{urllib.parse.quote(username)}", {}) is not None

    def get_sessions(self, username: str) -> dict | None:
        """-> {"username", "sessions": [{id, ip, local_ip,
        since (unix int), since_text, device, hostname, user_agent,
        vhost, rx_bytes (int), tx_bytes (int)}], "online_known"}
        or None. Session objects pass through from the agent
        untouched; rx_bytes is received from the client and
        tx_bytes is sent to the client (raw occtl RX/TX)."""
        return self._request(
            "GET", f"/sessions/{urllib.parse.quote(username)}")

    def get_daily(self, username: str) -> dict | None:
        """-> {"username", "days": [{"date", "used_bytes"}]} or None"""
        return self._request(
            "GET", f"/daily/{urllib.parse.quote(username)}")

    def get_daily_all(self) -> dict | None:
        """-> {"users": {username: [{"date", "used_bytes"}, ...]}}
        with every daily file the agent currently has (no day
        window), or None. Feeds the usage collector's Cisco
        backfill; archived pre-reset periods are not included.
        The agent scans ~1000 user directories for this, which takes
        well over the ordinary 6 s budget — hence the long timeout;
        it is a rare backfill call, never a hot path."""
        return self._request("GET", "/daily-all", timeout=180.0)

    def disconnect(self, username: str,
                   session_id=None) -> dict | None:
        body = {"username": username}
        if session_id is not None:
            body["session_id"] = session_id
        return self._request("POST", "/disconnect", body)
