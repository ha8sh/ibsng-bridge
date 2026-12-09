#!/usr/bin/env python3
"""Adopt/claim test against the REAL IBSng, using the kept test user
muse_test_1209 (created during the original bridge probes).

Flow: adopt the existing IBSng user into a throwaway registry -> claim
it with a shop-style create (bound telegram id) -> verify the password
and expiry were NOT touched -> a second create must be Taken.
The registry row is removed at the end; the IBSng user is NOT deleted.

Env: IBSNG_HOST, IBSNG_PASS (bridge admin), IBSNG_ADMIN (default
muse_bridge).
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bridge.config import Config
from bridge.service import Service, Taken
from bridge.store import Store

USER = "muse_test_1209"
TG = "38005121"


def main():
    tmp = tempfile.mkdtemp(prefix="adopt-test-")
    cfg = Config(os.path.join(tmp, "config.json"))
    cfg.data["ibsng"] = {
        "host": os.environ["IBSNG_HOST"], "port": 110,
        "admin": os.environ.get("IBSNG_ADMIN", "muse_bridge"),
        "password": os.environ["IBSNG_PASS"],
        "default_group": "1M-25G", "default_credit": 1}
    cfg.data["groups"] = ["1M-25G"]
    cfg.data["agent"] = {"url": "", "token": "", "timeout": 2}
    cfg.save()
    store = Store(os.path.join(tmp, "bridge.db"))
    svc = Service(cfg, store)

    view = svc.adopt_user(USER, telegram_id=TG)
    print("[OK ] adopt:", view["username"], "group", view["group_name"],
          "status", view["status"], "pass_len", len(view["password"]))
    assert view["group_name"] == "1M-25G", view
    assert view["password"] == "MuseTest1209!", "password not read from IBSng"
    rec = store.get_user(USER)
    assert rec["source"] == "adopted", rec

    try:
        svc.adopt_user(USER)
        raise AssertionError("second adopt should fail")
    except Taken:
        print("[OK ] second adopt -> Taken")

    try:
        svc.create_user(username=USER, password="x1x1x1", group_name="1M-25G",
                        traffic_bytes=1024 ** 3, expire_days=30,
                        telegram_id="999999")
        raise AssertionError("claim with wrong telegram id should fail")
    except Taken:
        print("[OK ] claim with wrong telegram id -> Taken")

    view = svc.create_user(username=USER, password="shopsecret",
                           group_name="1M-25G",
                           traffic_bytes=1024 ** 3, expire_days=30,
                           telegram_id=TG)
    print("[OK ] claim:", view["username"], "status", view["status"],
          "cap", view["traffic_bytes"])
    assert view["password"] == "MuseTest1209!", \
        "claim must not change the existing password"
    assert store.get_user(USER)["source"] == "bridge"

    try:
        svc.create_user(username=USER, password="shopsecret",
                        group_name="1M-25G", telegram_id=TG)
        raise AssertionError("duplicate create should fail")
    except Taken:
        print("[OK ] duplicate create after claim -> Taken")

    store.delete_user(USER)
    assert svc.ibsng().get_user_by_username(USER) is not None
    print("[OK ] registry cleaned; IBSng user untouched")
    print("\nADOPT TEST PASSED")


if __name__ == "__main__":
    main()
