#!/usr/bin/env python3
"""Tests: collector bulk feeds (P25 calendar usage charts).

Agent GET /daily-all (daily_all): one scan of log_dir, every daily
file present however old, archived pre-reset files excluded.
Bridge: AgentClient.get_daily_all, Service.collector_totals /
collector_daily_all (503 when the agent is unreachable, online
fields stripped, unmanaged users included), and the API routes
GET /api/collector/totals + GET /api/collector/daily-all behind the
same bearer auth as every other /api route.

Run: python3 tests/test_collector_endpoints.py
"""
import importlib.util
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASS = []


def check(name, cond):
    print(f"[{'OK ' if cond else 'FAIL'}] {name}")
    if not cond:
        raise SystemExit(f"FAILED: {name}")
    PASS.append(name)


def load_agent(log_dir):
    cfg = {"token": "t", "state_file": "/tmp/x-state.json",
           "caps_file": "/tmp/x-caps.json",
           "usage": {"mode": "per_user_totals", "log_dir": log_dir,
                     "limits_file": "/tmp/x-limits.map"}}
    path = os.path.join(tempfile.mkdtemp(), "agent.json")
    with open(path, "w") as f:
        json.dump(cfg, f)
    spec = importlib.util.spec_from_file_location(
        "agent_under_test", os.path.join(ROOT, "agent", "agent.py"))
    mod = importlib.util.module_from_spec(spec)
    old_argv = sys.argv
    sys.argv = ["agent.py", path]
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.argv = old_argv
    return mod


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(content + "\n")


def test_agent_daily_all():
    tmp = tempfile.mkdtemp()
    # alice: recent + very old (>30d window) + archived pre-reset file
    write(os.path.join(tmp, "alice", "daily-2026-12-10.log"), "10.00 MB")
    write(os.path.join(tmp, "alice", "daily-2025-01-15.log"), "2.50 MB")
    write(os.path.join(tmp, "alice", "archive", "20261201-000000",
                       "daily-2026-11-30.log"), "99.00 MB")
    write(os.path.join(tmp, "alice", "daily-not-a-date.log"), "1.00 MB")
    write(os.path.join(tmp, "alice", "total.log"), "12.50 MB")
    # bob: one day; carol: dir without daily files; stray file at top
    write(os.path.join(tmp, "bob", "daily-2026-12-09.log"), "0.50 MB")
    os.makedirs(os.path.join(tmp, "carol"))
    write(os.path.join(tmp, "stray.log"), "junk")

    agent = load_agent(tmp)
    all_users = agent.daily_all()
    check("daily_all includes old files beyond the 30d window",
          all_users.get("alice") == [
              {"date": "2025-01-15", "used_bytes": int(2.5 * 1048576)},
              {"date": "2026-12-10", "used_bytes": 10 * 1048576}])
    check("daily_all excludes archived pre-reset files",
          all(e["used_bytes"] != 99 * 1048576
              for e in all_users["alice"]))
    check("daily_all second user",
          all_users.get("bob") == [
              {"date": "2026-12-09", "used_bytes": 524288}])
    check("daily_all omits users without daily files",
          "carol" not in all_users and "stray.log" not in all_users)
    check("daily_series still windows to ~30 days",
          all(e["date"] > "2025-01-15"
              for e in agent.daily_series("alice")))
    check("daily_all of missing dir is empty",
          agent.daily_all("/nonexistent-dir-xyz") == {})


class FakeAgent:
    def __init__(self, usage=None, daily_all=None):
        self._usage = usage
        self._daily_all = daily_all

    def get_all_usage(self):
        return self._usage

    def get_daily_all(self):
        return self._daily_all


def make_service(fake_agent):
    from bridge.config import Config
    from bridge.service import Service
    from bridge.store import Store
    tmp = tempfile.mkdtemp()
    cfg = Config(os.path.join(tmp, "config.json"))
    cfg.data["api_token"] = "test-token"
    svc = Service(cfg, Store(os.path.join(tmp, "bridge.db")))
    svc.agent = lambda: fake_agent
    return svc


def test_bridge_service_and_api():
    from bridge.api import Api
    from bridge.service import AgentUnavailable

    usage = {"users": {
        "alice": {"used_bytes": 123, "cap_bytes": 999,
                  "online": True, "sessions": 2},
        "unmanaged": {"used_bytes": 5, "cap_bytes": None}},
        "online_known": True, "online_users": 1, "online_sessions": 2}
    daily = {"users": {"alice": [{"date": "2026-12-10",
                                  "used_bytes": 10}]}}
    svc = make_service(FakeAgent(usage, daily))

    totals = svc.collector_totals()
    check("collector_totals strips online fields",
          totals == {"users": {
              "alice": {"used_bytes": 123, "cap_bytes": 999},
              "unmanaged": {"used_bytes": 5, "cap_bytes": None}}})
    check("collector_daily_all passes through",
          svc.collector_daily_all() == daily)

    api = Api(svc)
    status, obj = api.handle("GET", ["collector", "totals"], {})
    check("GET /api/collector/totals", status == 200 and obj == totals)
    status, obj = api.handle("GET", ["collector", "daily-all"], {})
    check("GET /api/collector/daily-all",
          status == 200 and obj == daily)
    status, _ = api.handle("POST", ["collector", "totals"], {})
    check("collector routes are GET-only", status == 404)

    check("bearer auth accepts the api token",
          api.authorized({"Authorization": "Bearer test-token"}))
    check("bearer auth rejects a wrong token",
          not api.authorized({"Authorization": "Bearer nope"}))
    check("bearer auth rejects a missing token",
          not api.authorized({}))

    down = make_service(FakeAgent(None, None))
    for name, fn in (("collector_totals", down.collector_totals),
                     ("collector_daily_all", down.collector_daily_all)):
        try:
            fn()
            check(f"{name} raises when agent down", False)
        except AgentUnavailable as e:
            check(f"{name} raises 503 when agent down", e.status == 503)
    status, obj = Api(down).handle("GET", ["collector", "totals"], {})
    check("API surfaces agent outage as 503", status == 503)


def test_agent_client():
    from bridge.agent_client import AgentClient
    client = AgentClient("http://127.0.0.1:18091", "tok")
    seen = []
    client._request = lambda m, p, b=None, timeout=None: seen.append((m, p)) or {}
    client.get_daily_all()
    check("AgentClient.get_daily_all hits GET /daily-all",
          seen == [("GET", "/daily-all")])


def main():
    test_agent_daily_all()
    test_bridge_service_and_api()
    test_agent_client()
    print(f"\nCOLLECTOR ENDPOINT TESTS PASSED ({len(PASS)} checks)")


if __name__ == "__main__":
    main()
