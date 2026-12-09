#!/usr/bin/env python3
"""End-to-end smoke test for amo-bridge against the REAL IBSng.

Prereqs (set up by run_smoke.sh):
  * bridge running on http://127.0.0.1:18099 with BRIDGE_HOME=/tmp/bridge-test
  * s3-usage-agent running on http://127.0.0.1:18098 with a fake log

The test drives the bridge exactly like AmoBot would (create -> read ->
update -> disable -> enable -> reset-usage -> rotate -> list -> balance
-> delete) and simulates ocserv usage through the agent log to watch the
quota watcher lock the user. Test users are deleted at the end.
"""
import json
import os
import time
import urllib.request
import urllib.error

# All credentials come from the environment (run_smoke.sh generates
# throwaway random ones per run). Nothing secret lives in this file.
BRIDGE = os.environ.get("SMOKE_BRIDGE", "http://127.0.0.1:18099/api")
TOKEN = os.environ["SMOKE_API_TOKEN"]
LOG = "/tmp/agent-test/usage.log"
USER = "bridgetest_smoke"
PASSWORD = os.environ["SMOKE_USER_PASS"]
PASSWORD2 = os.environ["SMOKE_USER_PASS2"]


def call(method, path, body=None, expect=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BRIDGE + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {TOKEN}")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            out = (resp.status, json.loads(resp.read().decode()))
    except urllib.error.HTTPError as e:
        out = (e.code, json.loads(e.read().decode()))
    status, obj = out
    mark = "OK " if expect is None or status == expect else "FAIL"
    print(f"[{mark}] {method} {path} -> {status} "
          f"{json.dumps(obj, ensure_ascii=False)[:220]}")
    if expect is not None and status != expect:
        raise SystemExit(f"expected {expect}, got {status} for {method} {path}")
    return obj


def main():
    # clean slate in case a previous run died mid-way
    call("DELETE", f"/users/{USER}", expect=None)

    view = call("POST", "/users", {
        "username": USER, "password": PASSWORD, "group_name": "1M-25G",
        "traffic_bytes": 1000, "expire_days": 1,
        "telegram_id": "424242", "comment": "smoke test"}, expect=201)
    assert view["username"] == USER and view["status"] == "active", view
    assert view["traffic_bytes"] == 1000, view

    view = call("GET", f"/users/{USER}", expect=200)
    assert view["used_bytes"] == 0, view

    view = call("PUT", f"/users/{USER}",
                {"traffic_bytes": 2000, "expire_days": 2}, expect=200)
    assert view["traffic_bytes"] == 2000, view

    # simulate two ocserv disconnect log lines: 900 + 800 bytes
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"user={USER} rx=500 tx=400\n")
        f.write(f"user={USER} rx=500 tx=300\n")
    time.sleep(2)
    view = call("GET", f"/users/{USER}", expect=200)
    assert view["used_bytes"] == 1700, view
    print("[OK ] agent usage aggregation: 1700 bytes")

    # quota watcher: cap is 2000, add 500 more -> 2200 >= 2000 -> lock
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"user={USER} rx=400 tx=100\n")
    print("waiting for the quota watcher to lock the user (<= 60s)...")
    deadline = time.time() + 75
    locked = False
    while time.time() < deadline:
        view = call("GET", f"/users/{USER}", expect=200)
        if view["status"] == "disabled" and \
                view.get("lock_source") == "quota":
            locked = True
            break
        time.sleep(5)
    assert locked, "watcher did not lock the user"
    print("[OK ] quota watcher locked the user")

    # renewal: bigger cap + new expiry -> usage resets, user unlocks
    view = call("PUT", f"/users/{USER}",
                {"traffic_bytes": 10 * 1024 ** 3, "expire_days": 30},
                expect=200)
    time.sleep(2)
    view = call("GET", f"/users/{USER}", expect=200)
    assert view["used_bytes"] == 0, view
    deadline = time.time() + 75
    while time.time() < deadline and view["status"] != "active":
        time.sleep(5)
        view = call("GET", f"/users/{USER}", expect=200)
    assert view["status"] == "active", view
    print("[OK ] renewal reset usage and watcher unlocked the user")

    view = call("POST", f"/users/{USER}/disable", {}, expect=200)
    assert view["status"] == "disabled", view
    view = call("POST", f"/users/{USER}/enable", {}, expect=200)
    assert view["status"] == "active", view
    view = call("POST", f"/users/{USER}/rotate",
                {"password": PASSWORD2}, expect=200)
    assert view["password"] == PASSWORD2, view
    call("POST", f"/users/{USER}/reset-usage", {}, expect=200)

    listing = call("GET", "/users", expect=200)
    assert any(u["username"] == USER for u in listing["users"]), listing
    bal = call("GET", "/balance", expect=200)
    assert "deposit" in bal, bal

    call("DELETE", f"/users/{USER}", expect=200)
    call("GET", f"/users/{USER}", expect=404)
    print("\nSMOKE TEST PASSED")


if __name__ == "__main__":
    main()
