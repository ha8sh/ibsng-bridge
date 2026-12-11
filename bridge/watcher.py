"""Quota watcher.

Every interval, for each bridge-managed user with a traffic cap, ask the
s3 agent for the usage. When usage reaches the cap, lock the user in
IBSng (source "quota"). When usage drops below the cap again (after a
renewal reset the counter) and the lock is ours, unlock.

Note the known limitation of the whole setup: ocserv usage is written
when a session disconnects, so a single long session can overshoot the
cap before the watcher can see it. The watcher bounds the overshoot to
(interval + session remainder), it cannot make the cap hard real-time.

The watcher also (all best-effort, none of it can break the quota loop):
  * enqueues notification events into the store outbox (warn80 / exp3 /
    quota-lock / session-limit) and flushes them to the configured
    bot_notify_url — unset URL or a failed POST leaves them pending;
  * monitors per-group concurrent-session limits in ALERT-ONLY mode
    (records a violation + admin event, never kicks or locks);
  * adopts manual IBSng renewals/group changes into the registry
    for users near or past their registry expiry (bounded window
    and per-tick cap, so IBSng is not hammered), before the exp3
    warning is judged — a hand-renewed customer must not get an
    expiry warning for the old date even if nobody viewed them;
  * records a health heartbeat (last run + IBSng/agent reachability)
    into the store kv for GET /api/health/full.
"""
from __future__ import annotations

import json
import threading
import time

from .notify import NotifyClient
from .service import Service

DAY = 86400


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

    # -- notifications ------------------------------------------------------
    def _enqueue(self, kind, username, dedupe_key, payload):
        try:
            self.svc.store.enqueue_notification(
                kind, username, dedupe_key, payload)
        except Exception as e:  # noqa: BLE001 - notifications never break us
            self.svc.store.log("notify_error", username,
                               f"{type(e).__name__}: {e}"[:200])

    def flush_outbox(self):
        """POST pending events to bot_notify_url; mark sent only on 2xx.
        No URL configured -> everything stays pending (expected until
        the bot-side endpoint lands)."""
        url = (self.svc.cfg.data.get("bot_notify_url") or "").strip()
        if not url:
            return
        client = NotifyClient(url, token=self.svc.cfg.data.get("api_token", ""))
        for row in self.svc.store.pending_notifications(limit=50):
            try:
                stored = json.loads(row.get("payload") or "{}")
            except (ValueError, TypeError):
                stored = {}
            # The bot endpoint's contract is {type, username, payload}: the
            # stored row keeps the event under "event" plus a pre-rendered
            # customer text the bot does not use (it renders its own), so
            # reshape here and forward only the event's own figures.
            kind = stored.get("event") or row["kind"]
            figures = {k: v for k, v in stored.items()
                       if k not in ("event", "username", "customer")}
            payload = {"type": kind, "username": row["username"],
                       "payload": figures}
            ok, err = client.post_event(payload)
            if ok:
                self.svc.store.mark_notification_sent(row["id"])
            else:
                self.svc.store.mark_notification_attempt(row["id"], err)

    # -- health heartbeat -----------------------------------------------------
    def _heartbeat(self, agent_ok):
        store = self.svc.store
        ibs_ok = False
        try:
            ibs_ok = bool(self.svc.ibsng().ping())
        except Exception:  # noqa: BLE001
            ibs_ok = False
        now = int(time.time())
        store.set_kv("watcher_last_run", str(now))
        store.set_kv("watcher_health", json.dumps({
            "ts": now, "ibsng_ok": ibs_ok, "agent_ok": bool(agent_ok)}))

    # -- main tick --------------------------------------------------------------
    def tick(self):
        cfg = self.svc.cfg.data
        if not cfg["watcher"].get("enabled", True):
            return
        agent = self.svc.agent()
        agent_ok = bool(agent.configured and agent.health() is not None)
        self._heartbeat(agent_ok)
        try:
            if agent.configured:
                all_usage = agent.get_all_usage()
                if all_usage is not None:
                    self._check_users(all_usage.get("users", {}))
        finally:
            self.flush_outbox()

    def _check_users(self, usage_map):
        cfg = self.svc.cfg.data
        now = int(time.time())
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        limits = cfg.get("session_limits") or {}
        manual_syncs = 0
        for record in self.svc.store.list_users():
            username = record["username"]
            cap = int(record.get("cap_bytes", 0))
            expire = int(record.get("expire_unix", 0) or 0)
            entry = usage_map.get(username)

            # Manual-IBSng adoption sweep: only users whose registry
            # expiry is near (exp3 judgement ahead) or recently past
            # (hand-renewed after expiry) are asked about, at most 50
            # per tick. Everyone else syncs on read (get_user_view).
            if expire and now - 45 * DAY <= expire <= now + 7 * DAY \
                    and manual_syncs < 50:
                manual_syncs += 1
                try:
                    synced = self.svc.sync_manual_ibsng(username)
                except Exception as e:  # noqa: BLE001 - never break tick
                    self.svc.store.log(
                        "manual_sync_error", username,
                        f"{type(e).__name__}: {e}"[:200])
                    synced = None
                if synced:
                    record = synced
                    expire = int(record.get("expire_unix", 0) or 0)

            # exp3: expiry within 3 days, once per user per expiry date.
            if expire and 0 < expire - now <= 3 * DAY:
                self._enqueue("exp3", username, f"exp3:{username}:{expire}", {
                    "event": "exp3", "username": username,
                    "expire_unix": expire,
                    "days_left": max(0, (expire - now) // DAY),
                    "customer": {
                        "text": "سرویس شما تا ۳ روز دیگر منقضی می‌شود."},
                    "admin": {
                        "text": f"{username} expires within 3 days"},
                })

            if entry is None:
                continue

            # sesslimit: MONITOR/ALERT only — record + admin event,
            # never kick or lock for a session-limit violation.
            group = record.get("group_name", "")
            try:
                limit = int(limits.get(group, 0) or 0)
            except (TypeError, ValueError):
                limit = 0
            sessions = int(entry.get("sessions", 0) or 0)
            if limit and sessions > limit:
                if self.svc.store.record_violation(
                        username, group, sessions, limit, today):
                    self._enqueue(
                        "sesslimit", username,
                        f"sesslimit:{username}:{today}", {
                            "event": "sesslimit", "username": username,
                            "group_name": group, "sessions": sessions,
                            "limit": limit,
                            "customer": {},
                            "admin": {
                                "text": f"{username} has {sessions} "
                                        f"sessions (limit {limit}, "
                                        f"group {group}) — monitor only"},
                        })
                    self.svc.store.log(
                        "sesslimit_violation", username,
                        f"sessions={sessions} limit={limit} group={group}")

            if cap <= 0:
                continue
            used = int(entry.get("used_bytes", 0))
            source = record.get("lock_source", "")
            # warn80: >=80% of cap, once per user per usage period
            # (the period marker is the current expiry + cap, both of
            # which change on renewal/reset).
            if used >= int(cap * 0.8) and used < cap:
                self._enqueue(
                    "warn80", username,
                    f"warn80:{username}:{expire}:{cap}", {
                        "event": "warn80", "username": username,
                        "used_bytes": used, "cap_bytes": cap,
                        "percent": int(used * 100 / cap) if cap else 0,
                        "customer": {
                            "text": "۸۰٪ حجم سرویس شما مصرف شده است."},
                        "admin": {
                            "text": f"{username} at >=80% of cap"},
                    })
            if used >= cap and source != "quota":
                self.svc.set_enabled(username, False, source="quota")
                self.svc.store.log(
                    "quota_lock", username,
                    f"used={used} cap={cap}")
                self._enqueue(
                    "lock", username,
                    f"lock:{username}:{expire}:{cap}", {
                        "event": "lock", "username": username,
                        "used_bytes": used, "cap_bytes": cap,
                        "customer": {
                            "text": "حجم سرویس شما تمام و سرویس قفل شد؛ "
                                    "برای ادامه تمدید یا حجم اضافه بخرید."},
                        "admin": {
                            "text": f"{username} quota-locked "
                                    f"(used={used} cap={cap})"},
                    })
            elif used < cap and source == "quota":
                self.svc.set_enabled(username, True, source="quota")
                self.svc.store.log(
                    "quota_unlock", username,
                    f"used={used} cap={cap}")
