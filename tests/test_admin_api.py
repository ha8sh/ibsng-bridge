"""Standalone tests for the Issue #7 section A bridge endpoints.

Run: python3 -m unittest discover -s tests -v   (from issue7-bridge/)
Fixtures only — no real users, tokens or IBSng. The IBSng client and
the usage agent are fakes; the registry is a temp SQLite file.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bridge.api import Api  # noqa: E402
from bridge.config import Config  # noqa: E402
from bridge.service import Service  # noqa: E402
from bridge.store import Store  # noqa: E402


class FakeAgent:
    configured = True

    def __init__(self):
        self.bulk_calls = 0

    def get_all_usage(self):
        self.bulk_calls += 1
        return {"users": {
            "fixture_a": {"used_bytes": 111, "online": True,
                          "online_known": True, "sessions": 2},
            "fixture_b": {"used_bytes": 222, "online": False,
                          "online_known": True, "sessions": 0},
        }}

    def get_usage(self, username):
        return {"used_bytes": 0, "cap_bytes": 0}

    def health(self):
        return {"ok": True}


class FakeIbsng:
    """One pre-existing IBSng user, fixture_existing, in group G1."""

    def get_user_by_username(self, username):
        if username != "fixture_existing":
            return None
        return {"user_id": 7, "group_name": "G1", "password": "fixture-pw",
                "first_login": "2026-01-01 00:00:00", "locked": False,
                "online": False, "nearest_exp_date_epoch": 1893456000,
                "credit": 1.0, "lock_reason": None}

    def get_user_password(self, user_id):
        return "fixture-pw"


class AdminApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = Config(os.path.join(self.tmp.name, "config.json"))
        cfg.data["api_token"] = "fixture-token"
        cfg.data["groups"] = ["G1", "G2"]
        cfg.data["ibsng"]["default_group"] = "G1"
        cfg.save()
        self.svc = Service(cfg, Store(os.path.join(self.tmp.name, "b.db")))
        self.agent = FakeAgent()
        self.svc._agent = self.agent
        self.svc._ibsng = FakeIbsng()
        self.api = Api(self.svc)
        for name, group, source, lock in [
                ("fixture_a", "G1", "bridge", ""),
                ("fixture_b", "G2", "bridge", "shop"),
                ("fixture_c", "G1", "adopted", "")]:
            self.svc.store.upsert_user(
                username=name, user_id=1, password="fixture-pw",
                group_name=group, cap_bytes=1000, expire_unix=1893456000,
                telegram_id="", comment="", lock_source=lock, source=source)

    def tearDown(self):
        self.tmp.cleanup()

    def test_auth_matches_existing_token_pattern(self):
        self.assertTrue(self.api.authorized(
            {"Authorization": "Bearer fixture-token"}))
        self.assertTrue(self.api.authorized(
            {"X-Api-Token": "fixture-token"}))
        self.assertFalse(self.api.authorized(
            {"Authorization": "Bearer wrong"}))
        self.assertFalse(self.api.authorized({}))

    def test_session_limits_apply_all_and_clear(self):
        status, body = self.api.handle(
            "PUT", ["session-limits"], {"all": 3})
        self.assertEqual(status, 200)
        self.assertEqual(body["limits"], {"G1": 3, "G2": 3})
        status, body = self.api.handle(
            "PUT", ["session-limits"], {"limits": {"G1": 2, "G2": 0,
                                                  "Nope": 5}})
        self.assertEqual(body["limits"], {"G1": 2})  # 0=unlimited, pruned
        status, body = self.api.handle(
            "PUT", ["session-limits"], {"all": 0})
        self.assertEqual(body["limits"], {})
        status, _ = self.api.handle(
            "PUT", ["session-limits"], {"limits": {"G1": -1}})
        self.assertEqual(status, 400)

    def test_groups_info_and_replace_prunes_limits(self):
        self.api.handle("PUT", ["session-limits"], {"all": 2})
        status, body = self.api.handle("GET", ["groups"], {})
        self.assertEqual(status, 200)
        self.assertEqual(body["allowed"], ["G1", "G2"])
        self.assertEqual(body["in_use"], {"G1": 2, "G2": 1})
        self.assertEqual(body["in_use_source"], "registry")
        status, body = self.api.handle(
            "PUT", ["groups"], {"groups": ["G1", "G3", "G1"]})
        self.assertEqual(body["allowed"], ["G1", "G3"])
        _, limits = self.api.handle("GET", ["session-limits"], {})
        self.assertEqual(limits["limits"], {"G1": 2})  # G2 pruned
        status, _ = self.api.handle("PUT", ["groups"], {"groups": []})
        self.assertEqual(status, 400)  # never "any group" by accident

    def test_set_groups_refuses_dropping_default_and_non_strings(self):
        # Default group is G1 (setUp): a list without it is refused
        # and changes nothing, instead of leaving default creates to
        # fail later with "unknown group".
        status, body = self.api.handle(
            "PUT", ["groups"], {"groups": ["G2", "G3"]})
        self.assertEqual(status, 400)
        self.assertIn("G1", body["detail"])
        _, body = self.api.handle("GET", ["groups"], {})
        self.assertEqual(body["allowed"], ["G1", "G2"])
        # Non-string items are refused, never coerced via str().
        for groups in (["G1", 123], ["G2", 123], ["G1", None],
                       ["G1", True]):
            status, _ = self.api.handle("PUT", ["groups"],
                                        {"groups": groups})
            self.assertEqual(status, 400, groups)
        _, body = self.api.handle("GET", ["groups"], {})
        self.assertEqual(body["allowed"], ["G1", "G2"])

    def test_session_limits_refuse_non_integer_types(self):
        # 2.9 must not truncate to 2, true must not become 1, and an
        # absurd value is refused; nothing is stored on refusal.
        for payload in ({"limits": {"G1": 2.9}}, {"limits": {"G1": True}},
                        {"limits": {"G1": 2.0}}, {"all": 2.9},
                        {"all": True}, {"limits": {"G1": 10001}},
                        {"all": 10001}, {"limits": {"G1": "two"}}):
            status, _ = self.api.handle("PUT", ["session-limits"], payload)
            self.assertEqual(status, 400, payload)
        _, body = self.api.handle("GET", ["session-limits"], {})
        self.assertEqual(body["limits"], {})
        # Plain integers (and digit strings) still work.
        status, body = self.api.handle(
            "PUT", ["session-limits"], {"limits": {"G1": "4", "G2": 5}})
        self.assertEqual(status, 200)
        self.assertEqual(body["limits"], {"G1": 4, "G2": 5})

    def test_concurrent_config_writes_do_not_race(self):
        # Regression: Config.save() used one fixed tmp path with no
        # lock, so concurrent PUTs under ThreadingHTTPServer 500'd
        # with FileNotFoundError and lost updates. Hammer the two
        # API writers plus bare save() from several threads: no
        # errors, the file stays valid JSON, and the final state is
        # one writer's complete update (no torn mix).
        errors = []

        def hammer(n):
            try:
                for i in range(60):
                    if n % 3 == 0:
                        self.svc.set_session_limits(apply_all=(i % 5))
                    elif n % 3 == 1:
                        self.svc.set_groups(["G1", "G2"])
                    else:
                        self.svc.cfg.save()
            except Exception as exc:  # noqa: BLE001 - collected below
                errors.append(exc)

        threads = [threading.Thread(target=hammer, args=(n,))
                   for n in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        with open(self.svc.cfg.path, encoding="utf-8") as f:
            on_disk = json.load(f)
        self.assertEqual(on_disk["groups"], ["G1", "G2"])
        self.assertEqual(on_disk["session_limits"],
                         self.svc.cfg.data["session_limits"])
        # No tmp litter left behind.
        leftovers = [name for name in os.listdir(self.tmp.name)
                     if ".tmp" in name]
        self.assertEqual(leftovers, [])

    def test_admin_users_filter_paginate_one_bulk_call_no_password(self):
        status, body = self.api.handle(
            "GET", ["admin", "users"], {},
            {"group": "G1", "page": "1", "per_page": "1"})
        self.assertEqual(status, 200)
        self.assertEqual(body["total"], 2)
        self.assertEqual(len(body["users"]), 1)
        self.assertEqual(self.agent.bulk_calls, 1)
        row = body["users"][0]
        self.assertNotIn("password", row)
        self.assertEqual(row["used_bytes"], 111)
        self.assertTrue(row["online"])

        _, body = self.api.handle(
            "GET", ["admin", "users"], {}, {"source": "adopted"})
        self.assertEqual([u["username"] for u in body["users"]],
                         ["fixture_c"])
        self.assertFalse(body["users"][0]["usage_known"])
        self.assertIsNone(body["users"][0]["used_bytes"])

        _, body = self.api.handle(
            "GET", ["admin", "users"], {}, {"status": "locked"})
        self.assertEqual([u["username"] for u in body["users"]],
                         ["fixture_b"])
        _, body = self.api.handle(
            "GET", ["admin", "users"], {}, {"search": "FIXTURE_A"})
        self.assertEqual(body["total"], 1)

    def test_adopt_minimal_answer_and_errors(self):
        status, body = self.api.handle(
            "POST", ["users", "adopt"], {"username": "fixture_existing"})
        self.assertEqual(status, 201)
        self.assertEqual(body["source"], "adopted")
        self.assertEqual(body["group_name"], "G1")
        self.assertNotIn("password", body)
        # Again: already managed.
        status, _ = self.api.handle(
            "POST", ["users", "adopt"], {"username": "fixture_existing"})
        self.assertEqual(status, 409)
        # Not in IBSng.
        status, _ = self.api.handle(
            "POST", ["users", "adopt"], {"username": "fixture_missing"})
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
