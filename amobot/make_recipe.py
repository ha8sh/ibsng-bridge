#!/usr/bin/env python3
"""Generate an AmoBot custom-panel recipe file for one IBSng group.

Usage: python3 make_recipe.py "1M-25G" [more groups...]

Writes custom-panel-<group>.json next to this script. In AmoBot:
Servers -> Add server -> Custom panel -> set the panel address to the
bridge (http://<bridge-host>:18090/api), the API token from the bridge
panel, delivery = username & password, then "read from file" in the
recipe editor, run the full test, and save.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def recipe(group: str) -> dict:
    body_create = {
        "username": "{{username}}",
        "password": "{{secret}}",
        "group_name": group,
        "traffic_bytes": "{{traffic_bytes}}",
        "expire_unix": "{{expire_unix}}",
        "telegram_id": "{{telegram_id}}",
        "comment": "{{comment}}",
        "status": "{{status}}",
    }
    body_update = {
        "traffic_bytes": "{{traffic_bytes}}",
        "expire_unix": "{{expire_unix}}",
        "status": "{{status}}",
        "comment": "{{comment}}",
    }

    def req(method, path, body=None):
        if body is None:
            b = {"type": "none", "json": "", "form": []}
        else:
            b = {"type": "json", "json": json.dumps(body), "form": []}
        return {"method": method, "path": path, "query": [],
                "headers": [], "body": b}

    return {
        "version": 1,
        "auth": {"mode": "token",
                 "token": {"in": "header", "name": "Authorization",
                           "value": "Bearer {{token}}"}},
        "names": {"min": 3, "max": 32, "chars": "a-zA-Z0-9_",
                  "lowercase": False},
        "values": {"unlimited_traffic": "zero", "never_expires": "zero",
                   "on": "active", "off": "disabled"},
        "secret": {"length": 4, "chars": "0-9"},
        "requests": {
            "create": req("POST", "/users", body_create),
            "get": req("GET", "/users/{{username}}"),
            "update": req("PUT", "/users/{{username}}", body_update),
            "delete": req("DELETE", "/users/{{username}}"),
            "enable": req("POST", "/users/{{username}}/enable"),
            "disable": req("POST", "/users/{{username}}/disable"),
            "reset": req("POST", "/users/{{username}}/reset-usage"),
            "rotate": req("POST", "/users/{{username}}/rotate",
                          {"password": "{{secret}}"}),
            "list": req("GET", "/users"),
            "balance": req("GET", "/balance"),
        },
        "user": {
            "root": "",
            "many": False,
            "name": "username",
            "id": "id",
            "used": {"path": "used_bytes", "unit": "bytes"},
            "limit": {"path": "traffic_bytes", "unit": "bytes"},
            "expire": {"path": "expire_unix", "unit": "unix"},
            "enabled": {"path": "status", "on": ["active"]},
            "online": {"path": "online_at", "unit": "unix"},
            "credentials": {"username": "username",
                            "password": "password"},
        },
        "list": {"items": "users", "total": "total"},
        "balance": {"available": "deposit"},
        "errors": {
            "not_found": {"status": [404], "path": "detail",
                          "contains": "user not found"},
            "taken": {"status": [409]},
            "no_credit": {"status": [403]},
            "message": "detail",
        },
    }


def main():
    groups = sys.argv[1:]
    if not groups:
        raise SystemExit(__doc__)
    for group in groups:
        name = "custom-panel-" + "".join(
            c if c.isalnum() or c in "-_" else "_" for c in group) + ".json"
        path = os.path.join(HERE, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(recipe(group), f, ensure_ascii=False, indent=2)
        print("wrote", path)


if __name__ == "__main__":
    main()
