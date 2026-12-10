#!/usr/bin/env python3
"""Group change on update (AmoBot fork P4: renewal with plan change).

No IBSng, no network: the service runs on a fake IBSng client and a fake
agent. Verifies that update_user(group_name=...):
  * moves the user via IBSngClient.change_group and stores the new group,
  * is a no-op when the group is unchanged (no IBSng call),
  * refuses a group the bridge does not know,
  * leaves the cap/expiry handling untouched when no group is given.

Run: python3 tests/test_group_change.py
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from bridge.service import BadRequest, Service  # noqa: E402
from bridge.store import Store  # noqa: E402

PASS = []


def check(name, cond):
    print(f"[{'OK ' if cond else 'FAIL'}] {name}")
    if not cond:
        raise SystemExit(f"FAILED: {name}")
    PASS.append(name)


class FakeCfg:
    data = {"groups": ["Temp", "Temp2", "1M-25G"],
            "ibsng": {"default_group": "Temp", "default_credit": 1},
            "patterns": {}}


class FakeIbsng:
    def __init__(self):
        self.group = "Temp"
        self.changed = []

    def get_user_by_username(self, username):
        return {"user_id": 42, "group_name": self.group, "locked": False,
                "lock_reason": None, "credit": 1.0, "online": False,
                "first_login": None, "nearest_exp_date_epoch": None}

    def change_group(self, user_id, group_name):
        self.changed.append((user_id, group_name))
        self.group = group_name


class FakeAgent:
    def get_usage(self, username):
        return {"used_bytes": 0}

    def set_cap(self, username, cap_bytes):
        pass


def make_service():
    store = Store(os.path.join(tempfile.mkdtemp(), "bridge.db"))
    store.upsert_user(username="muse_stg_x", user_id=42, password="1234",
                      group_name="Temp", cap_bytes=1000, expire_unix=0)
    svc = Service(FakeCfg(), store)
    svc._ibsng = FakeIbsng()
    svc._agent = FakeAgent()
    return svc


def main():
    svc = make_service()
    view = svc.update_user("muse_stg_x", group_name="Temp2")
    check("group change calls IBSng once", svc._ibsng.changed == [(42, "Temp2")])
    check("view carries the new group", view["group_name"] == "Temp2")
    check("registry carries the new group",
          svc.store.get_user("muse_stg_x")["group_name"] == "Temp2")

    view = svc.update_user("muse_stg_x", group_name="Temp2")
    check("same group is a no-op", svc._ibsng.changed == [(42, "Temp2")])
    check("view still Temp2", view["group_name"] == "Temp2")

    try:
        svc.update_user("muse_stg_x", group_name="NoSuchGroup")
        check("unknown group refused", False)
    except BadRequest:
        check("unknown group refused", True)
    check("group unchanged after refusal", svc._ibsng.group == "Temp2")

    view = svc.update_user("muse_stg_x", traffic_bytes=2000)
    check("update without group touches no group",
          svc._ibsng.changed == [(42, "Temp2")] and view["group_name"] == "Temp2")
    check("cap still applied", view["traffic_bytes"] == 2000)

    print(f"\n{len(PASS)} checks passed")


if __name__ == "__main__":
    main()
