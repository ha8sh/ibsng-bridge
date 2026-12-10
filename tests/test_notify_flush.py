#!/usr/bin/env python3
"""Outbox flush against the bot notify endpoint's contract (cutover fix).

The bot's POST /webhooks/ibsng/notify believes only the bridge backend
token in X-Internal-Token and wants {type, username, payload}; the stored
outbox rows keep {event, username, ...figures, customer:{...}}. Verifies
flush_outbox reshapes the body, sends the token, and marks rows sent only
on a 2xx — and that a 401 leaves them pending.

Run: python3 tests/test_notify_flush.py
"""
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from bridge.store import Store  # noqa: E402
from bridge.watcher import Watcher  # noqa: E402

PASS = []


def check(name, cond):
    print(f"[{'OK ' if cond else 'FAIL'}] {name}")
    if not cond:
        raise SystemExit(f"FAILED: {name}")
    PASS.append(name)


RECEIVED = []
STATUS = {"code": 200}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        RECEIVED.append({
            "path": self.path,
            "token": self.headers.get("X-Internal-Token"),
            "body": json.loads(body or b"{}"),
        })
        self.send_response(STATUS["code"])
        self.end_headers()

    def log_message(self, *args):
        pass


class StubCfg:
    def __init__(self, url):
        self.data = {"bot_notify_url": url, "api_token": "tok-123",
                     "watcher": {"enabled": True}, "session_limits": {}}


class StubService:
    def __init__(self, store, url):
        self.store = store
        self.cfg = StubCfg(url)


def main():
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/webhooks/ibsng/notify"

    store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
    store.enqueue_notification(
        "warn80", "alice", "warn80:alice:1",
        {"event": "warn80", "username": "alice", "used_bytes": 850,
         "cap_bytes": 1000, "percent": 85,
         "customer": {"text": "pre-rendered, must not be forwarded"}})
    svc = StubService(store, url)
    Watcher(svc).flush_outbox()

    check("one request posted", len(RECEIVED) == 1)
    req = RECEIVED[0]
    check("token header carries the bridge api token",
          req["token"] == "tok-123")
    check("body type is the event kind", req["body"].get("type") == "warn80")
    check("body username at top level", req["body"].get("username") == "alice")
    figures = req["body"].get("payload") or {}
    check("figures forwarded", figures.get("percent") == 85
          and figures.get("used_bytes") == 850)
    check("pre-rendered customer text not forwarded",
          "customer" not in figures and "event" not in figures)
    check("row marked sent on 200",
          store.count_notifications("pending") == 0
          and store.count_notifications("sent") == 1)

    # A 401 (bot has no matching IBSng server yet) leaves the row pending.
    store.enqueue_notification(
        "exp3", "bob", "exp3:bob:1",
        {"event": "exp3", "username": "bob", "days_left": 2})
    STATUS["code"] = 401
    Watcher(svc).flush_outbox()
    check("row stays pending on 401",
          store.count_notifications("pending") == 1)

    print(f"\n{len(PASS)} checks passed")


if __name__ == "__main__":
    main()
