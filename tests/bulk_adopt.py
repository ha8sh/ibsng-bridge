#!/usr/bin/env python3
"""Bulk-adopt all ACTIVE IBSng users from the inventory file into the
live bridge registry on s0. Skips users already registered. Logs one
line per user to stdout; safe to re-run (idempotent).

Run on s0:  BRIDGE_HOME=/opt/amo-bridge/data python3 bulk_adopt.py
"""
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, "/opt/amo-bridge")
from bridge.config import Config
from bridge.service import Service, BridgeError
from bridge.store import Store

HOME = os.environ.get("BRIDGE_HOME", "/opt/amo-bridge/data")
INV = os.environ.get("INVENTORY", "/root/ibsng-inventory.json")


def main():
    inv = json.load(open(INV))
    now = inv["taken_at"]
    if os.environ.get("MODE") == "all":
        # Every user that has a username at all (expired and locked
        # included); nameless IBSng shells cannot be adopted.
        active = [u["username"] for u in inv["users"] if u["username"]]
    else:
        active = [u["username"] for u in inv["users"]
                  if not u["locked"]
                  and not (u["expire_epoch"] and u["expire_epoch"] <= now)]
    cfg = Config(os.path.join(HOME, "config.json"))
    store = Store(os.path.join(HOME, "bridge.db"))
    svc = Service(cfg, store)

    ok = skip = fail = 0
    failures = []
    for name in active:
        if store.get_user(name) is not None:
            skip += 1
            continue
        for attempt in range(6):
            try:
                svc.adopt_user(name)
                ok += 1
                break
            except sqlite3.OperationalError:
                time.sleep(2 * (attempt + 1))
            except BridgeError as e:
                fail += 1
                failures.append((name, e.detail))
                break
            except Exception as e:  # keep going; report at the end
                fail += 1
                failures.append((name, f"{type(e).__name__}: {e}"))
                break
        else:
            fail += 1
            failures.append((name, "database locked (retries exhausted)"))
        if (ok + fail) % 50 == 0:
            print(f"progress: ok={ok} skip={skip} fail={fail}",
                  flush=True)
    print(f"DONE ok={ok} skip={skip} fail={fail}")
    for name, why in failures:
        print(f"FAIL {name}: {why}")


if __name__ == "__main__":
    main()
