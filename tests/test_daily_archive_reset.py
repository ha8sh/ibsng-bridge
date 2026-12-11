#!/usr/bin/env python3
"""Regression tests: usage reset archives the daily chart (ping011).

After a renewal the usage counter reset to 0 but the daily-usage chart
kept the previous period, because _hassan_reset only zeroed total.log
and left daily-YYYY-MM-DD.log files in place. Reset must now archive
those files under <user>/archive/<timestamp>/ (history preserved, not
deleted), so daily_series starts empty for the new period.

Run: python3 tests/test_daily_archive_reset.py
"""
import glob
import importlib.util
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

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
    with open(path, "w") as f:
        f.write(content + "\n")


def main():
    tmp = tempfile.mkdtemp()
    udir = os.path.join(tmp, "ping011")
    os.makedirs(udir)
    today = time.strftime("%Y-%m-%d")
    yesterday = time.strftime(
        "%Y-%m-%d", time.localtime(time.time() - 86400))
    write(os.path.join(udir, "total.log"), "20.93 MB")
    write(os.path.join(udir, f"daily-{today}.log"), "20.93 MB")
    write(os.path.join(udir, f"daily-{yesterday}.log"), "100.00 MB")
    write(os.path.join(udir, "daily-not-a-date.log"), "1.00 MB")
    write(os.path.join(udir, "sessions.log"), "junk")

    agent = load_agent(tmp)
    check("chart has both days before reset",
          len(agent.daily_series("ping011")) == 2)

    agent.reset_user("ping011")

    check("total.log zeroed",
          open(os.path.join(udir, "total.log")).read().strip()
          == "0.00 MB")
    check("daily series empty after reset",
          agent.daily_series("ping011") == [])
    check("no top-level daily files left",
          glob.glob(os.path.join(udir, "daily-*.log"))
          == [os.path.join(udir, "daily-not-a-date.log")])
    archived = glob.glob(os.path.join(udir, "archive", "*", "daily-*.log"))
    check("both daily files archived, not deleted", len(archived) == 2)
    contents = sorted(open(p).read().strip() for p in archived)
    check("archived contents preserved",
          contents == ["100.00 MB", "20.93 MB"])
    check("non-daily files untouched",
          open(os.path.join(udir, "sessions.log")).read().strip()
          == "junk")

    # New period usage lands in a fresh daily file and shows alone.
    write(os.path.join(udir, f"daily-{today}.log"), "5.00 MB")
    check("new period day shows alone",
          agent.daily_series("ping011")
          == [{"date": today, "used_bytes": 5 * 1048576}])

    # Second reset in the same second must not collide or overwrite.
    agent.reset_user("ping011")
    agent.reset_user("ping011")  # nothing left to archive: still fine
    check("series empty after second reset",
          agent.daily_series("ping011") == [])
    archived = glob.glob(os.path.join(udir, "archive", "*", "daily-*.log"))
    check("second reset archived separately (3 files total)",
          len(archived) == 3)
    contents = sorted(open(p).read().strip() for p in archived)
    check("all archived contents still preserved",
          contents == ["100.00 MB", "20.93 MB", "5.00 MB"])

    # Reset for a user with no dir / no daily files is fine.
    agent.reset_user("ghost")
    check("reset of unknown user is fine",
          agent.daily_series("ghost") == [])

    print(f"\nDAILY ARCHIVE RESET TESTS PASSED ({len(PASS)} checks)")


if __name__ == "__main__":
    main()
