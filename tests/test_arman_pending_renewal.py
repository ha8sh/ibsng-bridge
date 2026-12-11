#!/usr/bin/env python3
"""Arman1339 (2026-12-11): manual IBSng renewal awaiting first login.

Hassan renewed the user by hand in IBSng (group 1M-20G -> 3M-100G,
first_login cleared), attached him in the shop, then changed the cap
and pressed plan-change. The bridge's awaiting-first-login guard
blocked expiry adoption, the shop derived a ~9-day term from
expire_unix - created_at and echoed it back as expire_days, and each
echo fabricated a renewal (first_login + usage reset).

Verifies:
  * adopt -> manual renewal (group change, no first_login/nearest)
    -> claim: registry + view carry term_days=90 and a ~90d expiry
    estimate, group 3M-100G, cap untouched.
  * cap change echoing expire_days=90: no set_relative_expiry, no
    reset_first_login, no usage reset, registry expiry unmoved.
  * a stale shorter echo (expire_days=9) is likewise ignored.
  * plan-change group move to the same group is a no-op; the term
    echo after it still fabricates nothing.
  * a real pending renewal stacking days (expire_days=180) does
    renew: rel_exp set, first_login reset, usage reset, term 180.
  * same-group manual renewal after the registry date passed is
    adopted as a pending term of the group's length.

Run: python3 tests/test_arman_pending_renewal.py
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
    data = {"groups": ["1M-20G", "1M-50G", "3M-100G"],
            "ibsng": {"default_group": "1M-50G", "default_credit": 1},
            "patterns": {}, "session_limits": {},
            "watcher": {"enabled": True, "interval_seconds": 300}}


class FakeIbsng:
    def __init__(self, infos):
        self.infos = infos
        self.calls = []

    def get_user_by_username(self, username):
        info = self.infos.get(username)
        return dict(info) if info else None

    def get_user_password(self, username):
        return "1234"

    def change_group(self, user_id, group):
        self.calls.append(("change_group", group))
        for info in self.infos.values():
            if info["user_id"] == user_id:
                info["group_name"] = group

    def set_relative_expiry(self, user_id, days):
        self.calls.append(("set_relative_expiry", days))

    def clear_relative_expiry(self, user_id):
        self.calls.append(("clear_relative_expiry",))

    def reset_first_login(self, user_id):
        self.calls.append(("reset_first_login",))


class FakeAgent:
    def __init__(self):
        self.caps = {}
        self.resets = []

    def get_usage(self, username):
        return {"used_bytes": 0, "cap_bytes": self.caps.get(username, 0)}

    def set_cap(self, username, cap):
        self.caps[username] = cap

    def reset_usage(self, username):
        self.resets.append(username)


def info(group, nearest=None, first_login=None):
    return {"user_id": 42, "group_name": group, "locked": False,
            "lock_reason": None, "credit": 1.0, "online": True,
            "first_login": first_login,
            "nearest_exp_date_epoch": nearest}


def main():
    now = int(time.time())
    store = Store(os.path.join(tempfile.mkdtemp(), "bridge.db"))
    svc = Service(FakeCfg(), store)
    agent = FakeAgent()
    svc._agent = agent

    # Adopted the night before: 1M-20G, cap 20GiB on the agent,
    # old expiry ~4 days out, term started long ago.
    agent.caps["Arman1339"] = 20 * GIB
    svc._ibsng = FakeIbsng({"Arman1339": info(
        "1M-20G", nearest=now + 4 * DAY,
        first_login="2026-11-15 10:00")})
    svc.adopt_user("Arman1339")
    record = store.get_user("Arman1339")
    check("adopt keeps group/cap/old expiry",
          record["group_name"] == "1M-20G"
          and record["cap_bytes"] == 20 * GIB
          and record["expire_unix"] == now + 4 * DAY)

    # Hassan renews by hand: 3M-100G, first_login cleared, no nearest.
    svc._ibsng.infos["Arman1339"] = info("3M-100G")
    view = svc.create_user(username="Arman1339", password="9999",
                           group_name="1M-50G",
                           traffic_bytes=100 * GIB, expire_days=90,
                           telegram_id="555")
    record = store.get_user("Arman1339")
    check("claim adopts manual renewal group",
          view["group_name"] == "3M-100G"
          and record["group_name"] == "3M-100G")
    check("claim carries 90-day pending term",
          view["term_days"] == 90 and record["term_days"] == 90)
    check("registry expiry estimate ~90d out",
          abs(record["expire_unix"] - (now + 90 * DAY)) < 120
          and abs(view["expire_unix"] - (now + 90 * DAY)) < 120)
    check("claim keeps adopted cap (20GiB, not the plan's)",
          view["traffic_bytes"] == 20 * GIB)
    check("claim touched nothing in IBSng",
          svc._ibsng.calls == [] and agent.resets == [])
    estimate = record["expire_unix"]

    # Cap change 20 -> 100GiB, shop echoing the pending term.
    view = svc.update_user("Arman1339", traffic_bytes=100 * GIB,
                           expire_days=90)
    record = store.get_user("Arman1339")
    check("cap change applies the cap",
          view["traffic_bytes"] == 100 * GIB
          and agent.caps["Arman1339"] == 100 * GIB)
    check("cap echo fabricates no renewal",
          svc._ibsng.calls == [] and agent.resets == [])
    check("cap echo leaves registry expiry/term unmoved",
          record["expire_unix"] == estimate
          and record["term_days"] == 90)

    # A stale shorter echo (the old derived ~9d) is ignored too.
    svc.update_user("Arman1339", traffic_bytes=100 * GIB, expire_days=9)
    record = store.get_user("Arman1339")
    check("stale shorter echo ignored",
          svc._ibsng.calls == [] and agent.resets == []
          and record["expire_unix"] == estimate
          and record["term_days"] == 90)

    # Plan change 22 -> 22: relocate to the plan's group (same) plus
    # the term echo. Group must stay 3M-100G.
    view = svc.update_user("Arman1339", group_name="3M-100G",
                           traffic_bytes=100 * GIB, expire_days=90)
    check("same-group plan change is a no-op",
          view["group_name"] == "3M-100G"
          and svc._ibsng.calls == [] and agent.resets == [])

    # Second read: no churn, no new manual_sync events.
    events = [e for e in store.recent_events(100)
              if e["kind"] == "manual_sync"]
    svc.get_user_view("Arman1339")
    check("re-read adds no manual_sync churn",
          len([e for e in store.recent_events(100)
               if e["kind"] == "manual_sync"]) == len(events))

    # A real pending renewal stacks: 90 + 90 = 180 days.
    view = svc.update_user("Arman1339", traffic_bytes=100 * GIB,
                           expire_days=180)
    record = store.get_user("Arman1339")
    check("stacked pending renewal renews",
          ("set_relative_expiry", 180) in svc._ibsng.calls
          and ("reset_first_login",) in svc._ibsng.calls
          and agent.resets == ["Arman1339"]
          and record["term_days"] == 180
          and view["term_days"] == 180)

    # Same-group manual renewal after the registry date passed.
    store.upsert_user(username="u2", user_id=43, password="x",
                      group_name="1M-50G", cap_bytes=50 * GIB,
                      expire_unix=now - DAY, term_days=30)
    svc._ibsng.infos["u2"] = {"user_id": 43, "group_name": "1M-50G",
                              "locked": False, "lock_reason": None,
                              "credit": 1.0, "online": False,
                              "first_login": None,
                              "nearest_exp_date_epoch": None}
    view = svc.get_user_view("u2")
    record = store.get_user("u2")
    check("same-group manual renewal adopted as pending 30d",
          view["term_days"] == 30
          and abs(record["expire_unix"] - (now + 30 * DAY)) < 120)

    print(f"\n{len(PASS)} checks passed")


if __name__ == "__main__":
    main()
