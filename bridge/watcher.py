"""Quota watcher.

Every interval, for each bridge-managed user with a traffic cap, ask the
s3 agent for the usage. When usage reaches the cap, lock the user in
IBSng (source "quota"). When usage drops below the cap again (after a
renewal reset the counter) and the lock is ours, unlock.

Note the known limitation of the whole setup: ocserv usage is written
when a session disconnects, so a single long session can overshoot the
cap before the watcher can see it. The watcher bounds the overshoot to
(interval + session remainder), it cannot make the cap hard real-time.
"""
from __future__ import annotations

import threading
import time

from .service import Service


class Watcher(threading.Thread):
    def __init__(self, service: Service):
        super().__init__(daemon=True, name="quota-watcher")
        self.svc = service
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 - keep the watcher alive
                self.svc.store.log("watcher_error", "",
                                   f"{type(e).__name__}: {e}"[:200])
            interval = int(self.svc.cfg.data["watcher"]
                           .get("interval_seconds", 300))
            self._stop.wait(max(30, interval))

    def tick(self):
        cfg = self.svc.cfg.data
        if not cfg["watcher"].get("enabled", True):
            return
        agent = self.svc.agent()
        if not agent.configured:
            return
        all_usage = agent.get_all_usage()
        if all_usage is None:
            return
        usage_map = all_usage.get("users", {})
        for record in self.svc.store.list_users():
            cap = int(record.get("cap_bytes", 0))
            if cap <= 0:
                continue
            username = record["username"]
            entry = usage_map.get(username)
            if entry is None:
                continue
            used = int(entry.get("used_bytes", 0))
            source = record.get("lock_source", "")
            if used >= cap and source != "quota":
                self.svc.set_enabled(username, False, source="quota")
                self.svc.store.log(
                    "quota_lock", username,
                    f"used={used} cap={cap}")
            elif used < cap and source == "quota":
                self.svc.set_enabled(username, True, source="quota")
                self.svc.store.log(
                    "quota_unlock", username,
                    f"used={used} cap={cap}")
