#!/usr/bin/env python3
"""Read-only inventory of ALL IBSng users: username, group, lock state,
expiry. Writes ~/workspace/ibsng-inventory.json and prints a summary.

Env: IBSNG_HOST, IBSNG_PASS, IBSNG_ADMIN (default muse_bridge).
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bridge.ibsng import IBSngClient, IBSngError

OUT = os.path.expanduser("~/workspace/ibsng-inventory.json")


def main():
    cli = IBSngClient(os.environ["IBSNG_HOST"], 110,
                      os.environ.get("IBSNG_ADMIN", "muse_bridge"),
                      os.environ["IBSNG_PASS"])
    ids = []
    page = 500
    start = 0
    total = None
    while total is None or start < total:
        # IBSngClient.call passes kwargs as the params struct; the
        # search API wants literal keys from/to/order_by/desc.
        res = cli.call("user.searchUser", **{
            "conds": {}, "from": start, "to": start + page,
            "order_by": "user_id", "desc": False})
        total, batch = int(res[0]), [int(x) for x in res[1]]
        ids.extend(batch)
        print(f"search: {len(ids)}/{total}", flush=True)
        if not batch:
            break
        start += page

    now = int(time.time())
    users = []
    for i, uid in enumerate(ids):
        info = cli.get_user_by_id(uid)
        if info is None:
            continue
        exp = info.get("nearest_exp_date_epoch")
        users.append({
            "user_id": uid,
            "username": info.get("username"),
            "group_name": info.get("group_name"),
            "credit": info.get("credit"),
            "locked": bool(info.get("locked")),
            "expire_epoch": int(exp) if exp else 0,
        })
        if (i + 1) % 200 == 0:
            print(f"info: {i + 1}/{len(ids)}", flush=True)

    json.dump({"taken_at": now, "users": users}, open(OUT, "w"), indent=1)

    groups = {}
    active = locked = expired = 0
    for u in users:
        g = groups.setdefault(u["group_name"], {"all": 0, "active": 0})
        g["all"] += 1
        is_exp = bool(u["expire_epoch"]) and u["expire_epoch"] <= now
        if u["locked"]:
            locked += 1
        elif is_exp:
            expired += 1
        else:
            active += 1
            g["active"] += 1
    print(f"\nTOTAL {len(users)}  active {active}  locked {locked}  "
          f"expired {expired}")
    print("groups (all/active):")
    for name in sorted(groups, key=lambda k: str(k)):
        print(f"  {name}: {groups[name]['all']}/{groups[name]['active']}")
    print("saved:", OUT)


if __name__ == "__main__":
    main()
