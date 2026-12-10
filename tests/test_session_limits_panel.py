#!/usr/bin/env python3
"""Tests for the panel-editable per-group session limits:
  * settings page renders one numeric field per group with current values
  * saving the form stores limits (empty/0 = no limit) and persists them
  * the "one number for all groups" field applies / clears in one save
  * the watcher, reading the SAME Config the panel saved, records a
    violation + admin event for an over-limit user and NEVER locks/kicks

Run: python3 tests/test_session_limits_panel.py
"""
import json
import os
import sys
import tempfile
import time
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASS = []


def check(name, cond):
    print(f"[{'OK ' if cond else 'FAIL'}] {name}")
    if not cond:
        raise SystemExit(f"FAILED: {name}")
    PASS.append(name)


class FakeSvc:
    """Minimal Service stand-in for the Panel: real Config + real Store."""

    def __init__(self, cfg, store):
        self.cfg = cfg
        self.store = store

    def invalidate_clients(self):
        pass


def base_form(groups, **over):
    form = {
        "ibs_host": "127.0.0.1", "ibs_port": "110", "ibs_admin": "muse_bridge",
        "ibs_password": "", "ibs_default_group": groups[0],
        "ibs_default_credit": "1", "groups": "\n".join(groups),
        "pat_username": "ping{counter}", "pat_password": "{digits:4}",
        "agent_url": "", "agent_token": "", "watcher_interval": "300",
        "watcher_enabled": "on", "panel_password": "", "sl_all": "",
    }
    form.update(over)
    return form


def main():
    from bridge.config import Config
    from bridge.panel import Panel
    from bridge.store import Store

    tmp = tempfile.mkdtemp()
    cfg_path = os.path.join(tmp, "config.json")
    with open(cfg_path, "w") as f:
        json.dump({"groups": ["Temp", "G1"]}, f)
    cfg = Config(cfg_path)
    store = Store(os.path.join(tmp, "t.db"))
    panel = Panel(FakeSvc(cfg, store))

    # -- rendering ------------------------------------------------------
    page = panel._settings_page("sess")
    check("settings page has a session-limit field per group",
          "name='sl_0'" in page and "name='sl_1'" in page
          and "name='slg_0'" in page and "name='sl_all'" in page)
    check("page states monitor/alert-only semantics",
          "فقط پایش و هشدار" in page)

    # -- save per-group values -------------------------------------------
    form = base_form(["Temp", "G1"], slg_0="Temp", sl_0="3",
                     slg_1="G1", sl_1="")
    status, _, _ = panel._do_settings("sess", form)
    check("save ok", status == 200)
    check("only the filled group got a limit",
          cfg.data["session_limits"] == {"Temp": 3})
    reloaded = Config(cfg_path)
    check("limits persisted to config.json",
          reloaded.data["session_limits"] == {"Temp": 3})
    page2 = panel._settings_page("sess")
    check("saved value re-rendered in the form", "value='3'" in page2)

    # -- one number for all, then clear ----------------------------------
    form = base_form(["Temp", "G1"], sl_all="5",
                     slg_0="Temp", sl_0="3", slg_1="G1", sl_1="")
    panel._do_settings("sess", form)
    check("sl_all applies to every group",
          cfg.data["session_limits"] == {"Temp": 5, "G1": 5})
    form = base_form(["Temp", "G1"], sl_all="0",
                     slg_0="Temp", sl_0="5", slg_1="G1", sl_1="5")
    panel._do_settings("sess", form)
    check("sl_all=0 clears all limits", cfg.data["session_limits"] == {})

    # -- watcher consumes the panel-saved config (alert-only) ------------
    from bridge.watcher import Watcher

    form = base_form(["Temp", "G1"], slg_0="Temp", sl_0="3",
                     slg_1="G1", sl_1="")
    panel._do_settings("sess", form)

    class FakeAgent:
        configured = True

        def health(self):
            return {"ok": True}

        def get_all_usage(self):
            return {"users": {"dave": {"used_bytes": 0, "sessions": 5}}}

    class FakeIbsng:
        def ping(self):
            return True

    class StubSvc:
        def __init__(self):
            self.store = store
            self.cfg = SimpleNamespace(data=cfg.data)
            self.enabled_calls = []

        def agent(self):
            return FakeAgent()

        def ibsng(self):
            return FakeIbsng()

        def set_enabled(self, username, enabled, source="shop"):
            self.enabled_calls.append((username, enabled, source))
            return {}

    store.upsert_user(username="dave", user_id=1, password="x",
                      group_name="Temp", cap_bytes=0,
                      expire_unix=int(time.time()) + 30 * 86400,
                      telegram_id="", comment="", lock_source="")
    svc = StubSvc()
    w = Watcher(svc)
    w.tick()
    w.tick()  # dedupe: still exactly one violation/event per day
    v = store.list_violations()
    check("violation recorded from panel-set limit",
          len(v) == 1 and v[0]["sess_limit"] == 3 and v[0]["sessions"] == 5)
    check("monitor never locks or kicks", svc.enabled_calls == [])
    kinds = [r["kind"] for r in store.pending_notifications()]
    check("one sesslimit admin event enqueued", kinds.count("sesslimit") == 1)

    print(f"\nSESSION-LIMIT PANEL TESTS PASSED ({len(PASS)} checks)")


if __name__ == "__main__":
    main()
