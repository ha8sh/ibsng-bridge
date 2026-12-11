#!/usr/bin/env python3
"""Focused tests for the P7 bridge extensions (no IBSng, no network):
  * agent daily-series parsing from daily-YYYY-MM-DD.log files
  * agent disconnect via a mocked occtl runner
  * agent per-session details from mocked occtl rows
  * notification outbox dedupe (watcher logic run twice -> one event)
  * session-limit monitor records a violation WITHOUT locking/kicking
  * quota lock still locks and enqueues exactly one lock event

Run: python3 tests/test_p7.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASS = []


def check(name, cond):
    print(f"[{'OK ' if cond else 'FAIL'}] {name}")
    if not cond:
        raise SystemExit(f"FAILED: {name}")
    PASS.append(name)


# ---------------------------------------------------------------- agent ---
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


def test_agent():
    tmp = tempfile.mkdtemp()
    udir = os.path.join(tmp, "alice")
    os.makedirs(udir)
    today = time.strftime("%Y-%m-%d")
    old = time.strftime("%Y-%m-%d", time.localtime(time.time() - 40 * 86400))
    for name, content in [(f"daily-{today}.log", "12.50 MB"),
                          (f"daily-{old}.log", "99.00 MB"),
                          ("daily-not-a-date.log", "1.00 MB"),
                          ("sessions-2026-01-01.log", "junk")]:
        with open(os.path.join(udir, name), "w") as f:
            f.write(content + "\n")
    agent = load_agent(tmp)
    series = agent.daily_series("alice")
    check("daily: only today's file in the 30d window",
          series == [{"date": today, "used_bytes": int(12.5 * 1048576)}])
    check("daily: unknown user -> []", agent.daily_series("nobody") == [])
    check("daily: path traversal refused",
          agent.daily_series("../etc") == [])

    # mocked occtl: show users rows + disconnect recording
    calls = []

    class Out:
        def __init__(self, rc=0, stdout=""):
            self.returncode = rc
            self.stdout = stdout
            self.stderr = ""

    rows = [{"Username": "alice", "State": "connected", "ID": 42,
             "Remote IP": "1.2.3.4", "IPv4": "10.0.0.9",
             "Device": "vpns1", "Hostname": "android",
             "User-Agent": "AnyConnect", "raw_connected_at": 1700000000,
             "Session started at": "2026-01-01 00:00",
             "vhost": "vpn.example", "RX": "123456", "TX": 7890},
            # garbage / null counters and vhost -> 0 / ""
            {"Username": "alice", "State": "connected", "ID": 44,
             "Remote IP": "1.2.3.5", "IPv4": "10.0.0.11",
             "raw_connected_at": 1700000200,
             "vhost": None, "RX": "garbage", "TX": None},
            # vhost/RX/TX missing entirely -> "" / 0 / 0
            {"Username": "bob", "State": "connected", "ID": 43,
             "Remote IP": "5.6.7.8", "IPv4": "10.0.0.10",
             "raw_connected_at": 1700000100}]

    def fake_run(args, **kw):
        calls.append(args)
        if args[3:] == ["occtl", "-j", "show", "users"]:
            return Out(0, json.dumps(rows) if args[2] == "ocservtu"
                       else "[]")
        if "disconnect" in args:
            return Out(0, "")
        return Out(1, "")

    agent._online_cache.update(t=0.0, raw=None, map=None)
    # _occtl_raw_sessions and disconnect_sessions accept a runner.
    raw = agent._occtl_raw_sessions(runner=fake_run)
    check("occtl raw rows parsed", raw is not None and len(raw) == 3)
    det = [s for s in raw if s["Username"] == "alice"]
    check("session row carries id/ip/device fields",
          det and det[0]["ID"] == 42 and det[0]["Remote IP"] == "1.2.3.4")

    # session_details reads the cached raw rows above (no runner arg)
    alice = agent.session_details("alice")
    check("session_details: exact session object shape",
          alice is not None and len(alice) == 2 and alice[0] == {
              "id": 42, "ip": "1.2.3.4", "local_ip": "10.0.0.9",
              "since": 1700000000, "since_text": "2026-01-01 00:00",
              "device": "vpns1", "hostname": "android",
              "user_agent": "AnyConnect", "vhost": "vpn.example",
              "rx_bytes": 123456, "tx_bytes": 7890})
    check("session_details: rx/tx parsed to int (str and int inputs)",
          isinstance(alice[0]["rx_bytes"], int)
          and isinstance(alice[0]["tx_bytes"], int))
    check("session_details: garbage/null RX/TX/vhost -> 0/0/''",
          alice[1]["rx_bytes"] == 0 and alice[1]["tx_bytes"] == 0
          and alice[1]["vhost"] == "")
    bob = agent.session_details("bob")
    check("session_details: missing RX/TX/vhost -> 0/0/''",
          bob is not None and len(bob) == 1
          and bob[0]["rx_bytes"] == 0 and bob[0]["tx_bytes"] == 0
          and bob[0]["vhost"] == "")
    check("session_details: unknown user -> []",
          agent.session_details("nobody") == [])
    check("rx/tx parser: whitespace ok, empty/float-str/list -> 0",
          agent._int_or_zero(" 42 ") == 42
          and agent._int_or_zero("") == 0
          and agent._int_or_zero("12.5") == 0
          and agent._int_or_zero([]) == 0
          and agent._int_or_zero(None) == 0)

    ok, detail = agent.disconnect_sessions("alice", runner=fake_run)
    check("disconnect user ok", ok)
    check("disconnect used `occtl disconnect user alice`",
          any(a[3:] == ["occtl", "disconnect", "user", "alice"]
              for a in calls))
    calls.clear()
    ok, _ = agent.disconnect_sessions("alice", session_id=42,
                                      runner=fake_run)
    check("disconnect by session id ok", ok)
    check("disconnect used `occtl disconnect id 42`",
          any(a[3:] == ["occtl", "disconnect", "id", "42"] for a in calls))
    ok, detail = agent.disconnect_sessions("alice", session_id="4;rm",
                                           runner=fake_run)
    check("disconnect rejects non-numeric session id", not ok)
    ok, detail = agent.disconnect_sessions(
        "ghost", runner=lambda a, **k: Out(1, "no such user"))
    check("disconnect of unknown user fails cleanly", not ok)


# --------------------------------------------------------------- watcher ---
class FakeAgent:
    configured = True

    def __init__(self, usage):
        self._usage = usage

    def health(self):
        return {"ok": True}

    def get_all_usage(self):
        return {"users": self._usage}


class FakeIbsng:
    def ping(self):
        return True


class StubService:
    """Minimal Service stand-in driving the real Watcher + real Store."""

    def __init__(self, store, cfg_data, usage):
        self.store = store
        self.cfg = type("C", (), {"data": cfg_data})()
        self._agent = FakeAgent(usage)
        self.enabled_calls = []

    def agent(self):
        return self._agent

    def ibsng(self):
        return FakeIbsng()

    def set_enabled(self, username, enabled, source="shop"):
        self.enabled_calls.append((username, enabled, source))
        self.store.set_lock_source(username, "" if enabled else source)
        return {}


def base_cfg(**over):
    cfg = {"watcher": {"enabled": True, "interval_seconds": 300},
           "bot_notify_url": "", "session_limits": {}}
    cfg.update(over)
    return cfg


def add_user(store, username, cap=1000, expire=0, group="G1"):
    store.upsert_user(username=username, user_id=1, password="p",
                      group_name=group, cap_bytes=cap,
                      expire_unix=expire, telegram_id="", comment="",
                      lock_source="")


def test_watcher():
    from bridge.store import Store
    from bridge.watcher import Watcher

    tmp = tempfile.mkdtemp()
    store = Store(os.path.join(tmp, "t.db"))
    soon = int(time.time()) + 2 * 86400
    add_user(store, "alice", cap=1000, expire=soon)
    usage = {"alice": {"used_bytes": 850, "sessions": 1}}
    svc = StubService(store, base_cfg(), usage)
    w = Watcher(svc)
    w.tick()
    w.tick()  # second run must not duplicate events (dedupe keys)
    kinds = [r["kind"] for r in store.pending_notifications()]
    check("warn80 enqueued exactly once over two ticks",
          kinds.count("warn80") == 1)
    check("exp3 enqueued exactly once over two ticks",
          kinds.count("exp3") == 1)
    check("no lock at 85%", svc.enabled_calls == [])
    check("outbox stays pending with no bot_notify_url",
          store.count_notifications("pending") == 2)
    check("watcher heartbeat recorded",
          int(store.get_kv("watcher_last_run", "0")) > 0
          and json.loads(store.get_kv("watcher_health"))["ibsng_ok"])

    # quota lock: one lock + one lock event, even over two ticks
    store2 = Store(os.path.join(tmp, "t2.db"))
    add_user(store2, "bob", cap=1000)
    svc2 = StubService(store2, base_cfg(),
                       {"bob": {"used_bytes": 1500, "sessions": 1}})
    w2 = Watcher(svc2)
    w2.tick()
    w2.tick()
    check("quota lock applied once",
          svc2.enabled_calls == [("bob", False, "quota")])
    kinds2 = [r["kind"] for r in store2.pending_notifications()]
    check("lock event enqueued exactly once", kinds2.count("lock") == 1)

    # sesslimit monitor: violation recorded, NO lock / NO kick calls
    store3 = Store(os.path.join(tmp, "t3.db"))
    add_user(store3, "carol", cap=0, group="G1")  # cap 0: quota path off
    svc3 = StubService(store3, base_cfg(session_limits={"G1": 2}),
                       {"carol": {"used_bytes": 0, "sessions": 5}})
    w3 = Watcher(svc3)
    w3.tick()
    w3.tick()
    v = store3.list_violations()
    check("sesslimit violation recorded once per day", len(v) == 1
          and v[0]["sessions"] == 5 and v[0]["sess_limit"] == 2)
    check("sesslimit never locks", svc3.enabled_calls == [])
    kinds3 = [r["kind"] for r in store3.pending_notifications()]
    check("sesslimit admin event enqueued once",
          kinds3.count("sesslimit") == 1)


def main():
    test_agent()
    test_watcher()
    print(f"\nP7 TESTS PASSED ({len(PASS)} checks)")


if __name__ == "__main__":
    main()
