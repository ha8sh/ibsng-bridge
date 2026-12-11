#!/usr/bin/env python3
"""Manual IBSng renewal/group-change adoption (pingvip921, 2026-12-10).

No IBSng, no network: fake IBSng client + fake agent, as in
test_renewal_effective_expiry.py. The live failure: Hassan renewed a
customer by hand in IBSng (new group, expiry ~60 days out, first
login recorded) and attached the service in the bot panel, but the
bridge registry kept the old group and the already-passed expiry —
get_user_view only ever preferred IBSng's nearest_exp_date_epoch
when it was EARLIER than the registry date — so the shop kept
showing the service expired.

Verifies:
  * pingvip921 shape: later nearest + started term + new group ->
    view and registry adopt expiry and group, cap untouched, one
    manual_sync audit event, second read adds none.
  * manual shortening: earlier nearest reported, registry kept.
  * pending first login: later nearest NOT adopted.
  * queued next period: nearest = running period's end (earlier
    than the registry's queued end) -> registry kept.
  * small first-login drift (<= 1h later) -> not adopted.
  * group-only change -> group adopted, expiry kept.
  * watcher sweep: near/past-expiry user adopted before exp3 is
    judged (no warning for the old date); far-future user not
    asked about by the watcher (syncs on read instead).

Run: python3 tests/test_manual_ibsng_sync.py
"""
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from bridge.service import Service  # noqa: E402
from bridge.store import Store  # noqa: E402
from bridge.watcher import Watcher  # noqa: E402

PASS = []
DAY = 86400
GIB = 1024 ** 3


def check(name, cond):
    print(f"[{'OK ' if cond else 'FAIL'}] {name}")
    if not cond:
        raise SystemExit(f"FAILED: {name}")
    PASS.append(name)


class FakeCfg:
    data = {"groups": ["1M-50G", "2M-80G"],
            "ibsng": {"default_group": "1M-50G", "default_credit": 1},
            "patterns": {}, "session_limits": {},
            "watcher": {"enabled": True, "interval_seconds": 300}}


class FakeIbsng:
    def __init__(self, infos):
        self.infos = infos  # username -> info dict
        self.asked = []

    def get_user_by_username(self, username):
        self.asked.append(username)
        info = self.infos.get(username)
        return dict(info) if info else None


class FakeAgent:
    def get_usage(self, username):
        return {"used_bytes": 0}


def info(group="1M-50G", nearest=None, first_login="2026-12-10 23:48"):
    return {"user_id": 42, "group_name": group, "locked": False,
            "lock_reason": None, "credit": 1.0, "online": True,
            "first_login": first_login,
            "nearest_exp_date_epoch": nearest}


def make_service(users, infos):
    store = Store(os.path.join(tempfile.mkdtemp(), "bridge.db"))
    for username, expire, group, cap in users:
        store.upsert_user(username=username, user_id=42, password="x",
                          group_name=group, cap_bytes=cap,
                          expire_unix=expire)
    svc = Service(FakeCfg(), store)
    svc._ibsng = FakeIbsng(infos)
    svc._agent = FakeAgent()
    return svc


def sync_events(svc, username):
    return [e for e in svc.store.recent_events(100)
            if e["kind"] == "manual_sync" and e["username"] == username]


def main():
    now = int(time.time())

    # pingvip921: registry expiry already passed, group 1M-50G,
    # cap 150GiB; IBSng manually renewed to 2M-80G, +60d, logged in.
    nearest = now + 60 * DAY
    svc = make_service(
        [("pingvip921", now - 3600, "1M-50G", 150 * GIB)],
        {"pingvip921": info(group="2M-80G", nearest=nearest)})
    view = svc.get_user_view("pingvip921")
    record = svc.store.get_user("pingvip921")
    check("manual extension adopted in view",
          view["expire_unix"] == nearest)
    check("manual extension persisted in registry",
          record["expire_unix"] == nearest)
    check("manual group change adopted in view + registry",
          view["group_name"] == "2M-80G"
          and record["group_name"] == "2M-80G")
    check("cap untouched by adoption",
          view["traffic_bytes"] == 150 * GIB
          and record["cap_bytes"] == 150 * GIB)
    check("one manual_sync audit event",
          len(sync_events(svc, "pingvip921")) == 1)
    svc.get_user_view("pingvip921")
    check("second read adds no audit event",
          len(sync_events(svc, "pingvip921")) == 1)

    # Manual shortening: earlier nearest wins in the view, the
    # registry date is kept (queued periods rely on this).
    svc = make_service(
        [("u", now + 30 * DAY, "1M-50G", 50 * GIB)],
        {"u": info(nearest=now + 10 * DAY)})
    view = svc.get_user_view("u")
    check("manual shortening reported in view",
          view["expire_unix"] == now + 10 * DAY)
    check("manual shortening not persisted",
          svc.store.get_user("u")["expire_unix"] == now + 30 * DAY)

    # Pending first login: registry estimate stands.
    svc = make_service(
        [("u", now + 30 * DAY, "1M-50G", 50 * GIB)],
        {"u": info(nearest=now + 90 * DAY, first_login=None)})
    view = svc.get_user_view("u")
    check("pending-first-login later nearest not adopted",
          view["expire_unix"] == now + 30 * DAY
          and svc.store.get_user("u")["expire_unix"] == now + 30 * DAY)

    # Queued next period: registry holds the queued term's end,
    # IBSng nearest is the running period's end (earlier).
    svc = make_service(
        [("u", now + 60 * DAY, "1M-50G", 80 * GIB)],
        {"u": info(nearest=now + 30 * DAY)})
    view = svc.get_user_view("u")
    check("queued period: view shows running period end",
          view["expire_unix"] == now + 30 * DAY)
    check("queued period: registry queued end kept",
          svc.store.get_user("u")["expire_unix"] == now + 60 * DAY)

    # Small drift (login an hour after purchase): no churn.
    svc = make_service(
        [("u", now + 30 * DAY, "1M-50G", 50 * GIB)],
        {"u": info(nearest=now + 30 * DAY + 1800)})
    view = svc.get_user_view("u")
    check("small drift not adopted",
          view["expire_unix"] == now + 30 * DAY
          and sync_events(svc, "u") == [])

    # Group-only manual change.
    svc = make_service(
        [("u", now + 30 * DAY, "1M-50G", 50 * GIB)],
        {"u": info(group="2M-80G", nearest=now + 30 * DAY)})
    view = svc.get_user_view("u")
    check("group-only change adopted, expiry kept",
          view["group_name"] == "2M-80G"
          and view["expire_unix"] == now + 30 * DAY
          and svc.store.get_user("u")["group_name"] == "2M-80G")

    # Watcher sweep: hand-renewed after expiry is adopted before
    # exp3 judgement; a far-future user is not asked about.
    svc = make_service(
        [("pingvip921", now - DAY, "1M-50G", 150 * GIB),
         ("far", now + 30 * DAY, "1M-50G", 50 * GIB)],
        {"pingvip921": info(group="2M-80G", nearest=now + 59 * DAY),
         "far": info(group="2M-80G", nearest=now + 90 * DAY)})
    Watcher(svc)._check_users({})
    check("watcher adopts hand-renewed past-expiry user",
          svc.store.get_user("pingvip921")["expire_unix"]
          == now + 59 * DAY
          and svc.store.get_user("pingvip921")["group_name"]
          == "2M-80G")
    check("watcher does not ask about far-future user",
          "far" not in svc._ibsng.asked
          and svc.store.get_user("far")["expire_unix"] == now + 30 * DAY)
    pending = svc.store.pending_notifications(limit=50)
    check("no exp3 warning for the old date",
          not any(n["kind"] == "exp3" for n in pending))

    print(f"\n{len(PASS)} checks passed")


if __name__ == "__main__":
    main()
