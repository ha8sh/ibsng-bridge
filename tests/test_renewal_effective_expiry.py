#!/usr/bin/env python3
"""Renewal detection against the effective expiry (ping011, 2026-12-10).

No IBSng, no network: the service runs on a fake IBSng client and a
fake agent. The live failure: a Cisco service's term was shortened by
hand in IBSng to 10 minutes, so IBSng's nearest_exp_date_epoch was
today while the bridge registry still held +30 days. An Extend
renewal minutes before the real deadline sent an expiry 30 days past
the real one but only ~10 minutes past the registry date, and the
bridge compared against the registry alone, decided "not a renewal",
and never repaired IBSng, reset first_login or reset usage.

Verifies update_user expiry handling:
  * ping011 shape: registry far future, nearest today, new expiry
    nearest+30d (minutes beyond registry) -> renewed: fresh rel_exp,
    first_login reset, usage reset, registry/cap updated.
  * traffic-only top-up carrying the same expiry -> no resets.
  * top-up carrying the view's effective expiry (nearest, earlier
    than registry) -> no resets.
  * shortening against the effective expiry -> rel_exp/first_login
    reset, usage kept.
  * plain renewal with no nearest date -> renewed, as before.

Run: python3 tests/test_renewal_effective_expiry.py
"""
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from bridge.service import Service  # noqa: E402
from bridge.store import Store  # noqa: E402

PASS = []
DAY = 86400
GIB = 1024 ** 3


def check(name, cond):
    print(f"[{'OK ' if cond else 'FAIL'}] {name}")
    if not cond:
        raise SystemExit(f"FAILED: {name}")
    PASS.append(name)


class FakeCfg:
    data = {"groups": ["1M-50G"],
            "ibsng": {"default_group": "1M-50G", "default_credit": 1},
            "patterns": {}}


class FakeIbsng:
    def __init__(self, nearest):
        self.nearest = nearest
        self.rel_exp_days = []
        self.first_login_resets = 0
        self.cleared = 0

    def get_user_by_username(self, username):
        return {"user_id": 42, "group_name": "1M-50G", "locked": False,
                "lock_reason": None, "credit": 1.0, "online": False,
                "first_login": "2026-12-10 13:25:44",
                "nearest_exp_date_epoch": self.nearest}

    def set_relative_expiry(self, user_id, days):
        self.rel_exp_days.append((user_id, days))

    def reset_first_login(self, user_id):
        self.first_login_resets += 1

    def clear_relative_expiry(self, user_id):
        self.cleared += 1


class FakeAgent:
    def __init__(self):
        self.caps = []
        self.usage_resets = []

    def get_usage(self, username):
        return {"used_bytes": 0}

    def set_cap(self, username, cap_bytes):
        self.caps.append((username, cap_bytes))

    def reset_usage(self, username):
        self.usage_resets.append(username)


def make_service(registry_expire, nearest):
    store = Store(os.path.join(tempfile.mkdtemp(), "bridge.db"))
    store.upsert_user(username="ping011", user_id=42, password="x",
                      group_name="1M-50G", cap_bytes=60 * GIB,
                      expire_unix=registry_expire)
    svc = Service(FakeCfg(), store)
    svc._ibsng = FakeIbsng(nearest)
    svc._agent = FakeAgent()
    return svc


def main():
    now = int(time.time())

    # ping011: registry +30d, IBSng nearest in 5 minutes, renewal
    # sends nearest+30d — only 5 minutes beyond the registry date.
    nearest = now + 300
    registry = now + 30 * DAY
    svc = make_service(registry, nearest)
    view = svc.update_user("ping011", traffic_bytes=30 * GIB,
                           expire_unix=nearest + 30 * DAY)
    check("ping011 renewal detected (rel_exp set)",
          len(svc._ibsng.rel_exp_days) == 1)
    check("ping011 first_login reset", svc._ibsng.first_login_resets == 1)
    check("ping011 usage reset", svc._agent.usage_resets == ["ping011"])
    check("ping011 registry expiry is the new date",
          svc.store.get_user("ping011")["expire_unix"] == nearest + 30 * DAY)
    check("ping011 cap applied", svc._agent.caps == [("ping011", 30 * GIB)]
          and view["traffic_bytes"] == 30 * GIB)

    # Traffic-only top-up carrying the same expiry as registry+nearest.
    svc = make_service(now + 30 * DAY, now + 30 * DAY)
    svc.update_user("ping011", traffic_bytes=90 * GIB,
                    expire_unix=now + 30 * DAY)
    check("same-expiry top-up resets nothing",
          svc._ibsng.rel_exp_days == [] and svc._ibsng.first_login_resets == 0
          and svc._agent.usage_resets == [])

    # Top-up carrying the effective (nearest) expiry, earlier than the
    # registry date: still the same expiry, no resets.
    svc = make_service(now + 30 * DAY, nearest)
    svc.update_user("ping011", traffic_bytes=90 * GIB, expire_unix=nearest)
    check("effective-expiry top-up resets nothing",
          svc._ibsng.rel_exp_days == [] and svc._ibsng.first_login_resets == 0
          and svc._agent.usage_resets == [])

    # Shortening against the effective expiry: registry +30d, nearest
    # +10d, new +5d -> IBSng shortened, usage kept.
    svc = make_service(now + 30 * DAY, now + 10 * DAY)
    svc.update_user("ping011", expire_unix=now + 5 * DAY)
    check("shortening vs effective expiry sets rel_exp + first_login",
          len(svc._ibsng.rel_exp_days) == 1
          and svc._ibsng.first_login_resets == 1)
    check("shortening keeps usage", svc._agent.usage_resets == [])

    # Plain renewal, no nearest date from IBSng: as before.
    svc = make_service(now + DAY, None)
    svc.update_user("ping011", expire_unix=now + 31 * DAY)
    check("plain renewal still detected",
          len(svc._ibsng.rel_exp_days) == 1
          and svc._agent.usage_resets == ["ping011"])

    print(f"\n{len(PASS)} checks passed")


if __name__ == "__main__":
    main()
