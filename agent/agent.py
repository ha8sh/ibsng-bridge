#!/usr/bin/env python3
"""s3 usage agent for amo-bridge.

Runs on the ocserv server and serves per-user usage totals and traffic
caps to the bridge over a small token-authenticated HTTP API:

    GET    /health
    GET    /usage            -> {"users": {name: {"used_bytes": N,
                                                   "cap_bytes": N|None}}}
    GET    /usage/<user>
    POST   /caps/<user>      {"cap_bytes": N}   (0/null removes the cap)
    DELETE /caps/<user>
    POST   /reset/<user>     zero the user's accumulated usage
    GET    /sessions/<user>  live sessions [{id, ip, since, device, ...}]
    GET    /daily/<user>     daily usage series (last ~30 days)
    POST   /disconnect       {"username", "session_id"?} occtl disconnect

Usage sources (config "usage.mode"):

* "per_user_totals" — the layout Hassan's ocserv setup already uses:
  a disconnect script keeps "<log_dir>/<user>/total.log" containing
  "<MB> MB" (MiB, bytes/1048576), and caps live in a limits file with
  "user:MB" lines (the same file his Telegram checker bot reads).
  The agent reads and writes exactly those files, so both systems
  share one source of truth.
* "logfile" — tail a disconnect log and accumulate totals in a state
  file; caps live in a JSON file owned by the agent.
* "totals_file" — read a JSON {user: bytes} file maintained elsewhere;
  caps in the agent's JSON file.

Python 3 standard library only.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

MB = 1048576  # the existing system counts in MiB

CFG_PATH = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "agent.json")

with open(CFG_PATH, encoding="utf-8") as f:
    CFG = json.load(f)

TOKEN = CFG.get("token", "")
STATE_FILE = CFG.get("state_file", "/var/lib/s3-usage-agent/state.json")
CAPS_FILE = CFG.get("caps_file", "/var/lib/s3-usage-agent/caps.json")
USAGE = CFG.get("usage", {"mode": "logfile", "log_path": ""})
MODE = USAGE.get("mode", "logfile")
LOG_DIR = USAGE.get("log_dir", "")
LIMITS_FILE = USAGE.get("limits_file", "")

_lock = threading.RLock()
_state = {"totals": {}, "pos": 0, "inode": 0}
_caps = {}
_cache = {"t": 0.0, "totals": {}}

OCCTL_CONTAINERS = CFG.get("occtl_containers", ["ocservtu", "ocservtu2"])
_online_cache = {"t": 0.0, "map": None, "raw": None}


def _occtl_raw_sessions(runner=None):
    """Raw occtl connected-session rows (all containers), or None when
    occtl cannot be read at all. Cached for 20 seconds."""
    run = runner or subprocess.run
    now = time.time()
    if _online_cache["raw"] is not None and now - _online_cache["t"] < 20:
        return _online_cache["raw"]
    rows = []
    ok = False
    for container in OCCTL_CONTAINERS:
        try:
            out = run(["docker", "exec", container, "occtl", "-j", "show",
                       "users"], capture_output=True, text=True, timeout=10)
            sessions = json.loads(out.stdout)
        except Exception:
            continue
        ok = True
        for s in sessions:
            if s.get("State") == "connected" and s.get("Username") \
                    and s.get("Username") != "(none)":
                row = dict(s)
                row["_container"] = container
                rows.append(row)
    result = rows if ok else None
    _online_cache.update(t=now, raw=result)
    return result


def _occtl_sessions():
    """{username: live session count} from occtl, or None when occtl
    cannot be read at all (callers then treat online state as unknown).

    The connected-users list is real-time even though ocserv's byte
    counters only land on disconnect, so this is the one live signal
    ocserv gives. Cached for 20 seconds.
    """
    raw = _occtl_raw_sessions()
    if raw is None:
        _online_cache["map"] = None
        return None
    counts = {}
    for s in raw:
        counts[s["Username"]] = counts.get(s["Username"], 0) + 1
    _online_cache["map"] = counts
    return counts


def session_details(username):
    """Per-session detail for one user: [{id, ip, since, device, ...}]
    from the same occtl data as the counts. None when occtl is unknown."""
    raw = _occtl_raw_sessions()
    if raw is None:
        return None
    out = []
    for s in raw:
        if s.get("Username") != username:
            continue
        since = s.get("raw_connected_at") or s.get("raw_session_started_at")
        out.append({
            "id": s.get("ID"),
            "ip": s.get("Remote IP", ""),
            "local_ip": s.get("IPv4", ""),
            "since": int(since) if since else 0,
            "since_text": s.get("Session started at", ""),
            "device": s.get("Device", ""),
            "hostname": s.get("Hostname", ""),
            "user_agent": s.get("User-Agent", ""),
        })
    return out


_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\-+@]+$")


def disconnect_sessions(username, session_id=None, runner=None):
    """Disconnect a user's live session(s) via occtl.

    With session_id: `occtl disconnect id <id>`; otherwise
    `occtl disconnect user <name>` (all of that user's sessions).
    Returns (ok, detail). Uses argv lists only (no shell).
    """
    run = runner or subprocess.run
    if session_id is not None and str(session_id) != "":
        if not str(session_id).isdigit():
            return False, "invalid session_id"
        targets = [["occtl", "disconnect", "id", str(session_id)]]
    else:
        if not username or not _SAFE_NAME.match(str(username)):
            return False, "invalid username"
        targets = [["occtl", "disconnect", "user", str(username)]]
    done = 0
    errors = []
    for container in OCCTL_CONTAINERS:
        for args in targets:
            try:
                out = run(["docker", "exec", container] + args,
                          capture_output=True, text=True, timeout=10)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{container}: {type(e).__name__}")
                continue
            if out.returncode == 0:
                done += 1
                break  # id lives on one server only; user done here too
            errors.append((out.stderr or out.stdout or "").strip()[:120])
    _online_cache.update(t=0.0, raw=None, map=None)  # force a re-read
    if done:
        return True, f"disconnected via {done} container(s)"
    return False, "; ".join(e for e in errors if e)[:200] \
        or "no live session found"


_DAILY_RE = re.compile(r"^daily-(\d{4}-\d{2}-\d{2})\.log$")


def daily_series(username, days=30, log_dir=None):
    """Daily usage series from <log_dir>/<user>/daily-YYYY-MM-DD.log
    files (each holds "<MB> MB", the disconnect script's daily total).
    Returns the days present within the last `days` calendar days,
    oldest first: [{"date": "YYYY-MM-DD", "used_bytes": N}]."""
    base = log_dir if log_dir is not None else LOG_DIR
    if not base or not username or "/" in username or ".." in username:
        return []
    udir = os.path.join(base, username)
    if not os.path.isdir(udir):
        return []
    import datetime as _dt
    cutoff = _dt.date.today() - _dt.timedelta(days=max(1, int(days)) - 1)
    series = []
    for name in os.listdir(udir):
        m = _DAILY_RE.match(name)
        if not m:
            continue
        try:
            day = _dt.date.fromisoformat(m.group(1))
        except ValueError:
            continue
        if day < cutoff:
            continue
        mb = _read_total_mb(os.path.join(udir, name))
        series.append({"date": m.group(1),
                       "used_bytes": int(round(mb * MB))})
    series.sort(key=lambda e: e["date"])
    return series


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _atomic_write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# per_user_totals mode (the existing on-server files)
# ---------------------------------------------------------------------------

def _read_total_mb(path):
    try:
        with open(path, encoding="utf-8") as f:
            return float(f.read().replace(" MB", "").strip() or 0)
    except Exception:
        return 0.0


def _hassan_totals():
    now = time.time()
    if now - _cache["t"] < 3:
        return _cache["totals"]
    totals = {}
    if LOG_DIR and os.path.isdir(LOG_DIR):
        for name in os.listdir(LOG_DIR):
            p = os.path.join(LOG_DIR, name, "total.log")
            if os.path.isfile(p):
                totals[name] = int(_read_total_mb(p) * MB)
    _cache.update(t=now, totals=totals)
    return totals


def _hassan_caps():
    caps = {}
    try:
        with open(LIMITS_FILE, encoding="utf-8") as f:
            for line in f:
                if ":" in line:
                    user, val = line.strip().split(":", 1)
                    try:
                        caps[user] = int(float(val) * MB)
                    except ValueError:
                        pass
    except FileNotFoundError:
        pass
    return caps


def _hassan_write_caps(caps_bytes):
    lines = []
    for user in sorted(caps_bytes):
        lines.append(f"{user}:{caps_bytes[user] / MB}")
    _atomic_write(LIMITS_FILE, "\n".join(lines) + ("\n" if lines else ""))


def _hassan_reset(user):
    _atomic_write(os.path.join(LOG_DIR, user, "total.log"), "0.00 MB")
    _cache["t"] = 0.0


# ---------------------------------------------------------------------------
# logfile / totals_file modes
# ---------------------------------------------------------------------------

_LINE_PATTERNS = [
    (re.compile(r'"user(?:name)?"\s*:\s*"([^"]+)"'),
     re.compile(r'"(?:bytes|total_bytes|usage_bytes)"\s*:\s*(\d+)')),
    (re.compile(r'"user(?:name)?"\s*:\s*"([^"]+)"'),
     re.compile(r'"(?:rx|bytes_in)"\s*:\s*(\d+).*?"(?:tx|bytes_out)"\s*:\s*(\d+)')),
    (re.compile(r'\buser(?:name)?=([^\s,;]+)'),
     re.compile(r'\b(?:rx|in)=(\d+)\D+(?:tx|out)=(\d+)')),
    (re.compile(r'\buser(?:name)?=([^\s,;]+)'),
     re.compile(r'\b(?:bytes|total_bytes|usage)=(\d+)')),
]


def _parse_line(line):
    for upat, bpat in _LINE_PATTERNS:
        m = upat.search(line)
        if not m:
            continue
        b = bpat.search(line)
        if not b:
            continue
        return m.group(1), sum(int(g) for g in b.groups())
    return None


def _sync_log_locked():
    path = USAGE.get("log_path", "")
    if not path or not os.path.exists(path):
        return
    st = os.stat(path)
    if st.st_ino != _state["inode"] or st.st_size < _state["pos"]:
        _state["pos"] = 0
        _state["inode"] = st.st_ino
    if st.st_size == _state["pos"]:
        return
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        f.seek(_state["pos"])
        for line in f:
            parsed = _parse_line(line)
            if parsed:
                user, total = parsed
                _state["totals"][user] = \
                    _state["totals"].get(user, 0) + total
        _state["pos"] = f.tell()
    _save_json(STATE_FILE, _state)


def get_totals():
    if MODE == "per_user_totals":
        return _hassan_totals()
    if MODE == "totals_file":
        raw = _load_json(USAGE.get("totals_path", ""), {})
        return {k: int(v) for k, v in raw.items()}
    with _lock:
        _sync_log_locked()
        return dict(_state["totals"])


def get_caps():
    if MODE == "per_user_totals":
        return _hassan_caps()
    return dict(_caps)


def set_cap(user, cap_bytes):
    with _lock:
        if MODE == "per_user_totals":
            caps = _hassan_caps()
            if cap_bytes:
                caps[user] = int(cap_bytes)
            else:
                caps.pop(user, None)
            _hassan_write_caps(caps)
            return
        if cap_bytes:
            _caps[user] = int(cap_bytes)
        else:
            _caps.pop(user, None)
        _save_json(CAPS_FILE, _caps)


def reset_user(user):
    with _lock:
        if MODE == "per_user_totals":
            _hassan_reset(user)
            return
        if MODE == "logfile":
            _sync_log_locked()
            _state["totals"].pop(user, None)
            _save_json(STATE_FILE, _state)


# ---------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _auth_ok(self):
        if not TOKEN:
            return True
        return self.headers.get("Authorization", "") == f"Bearer {TOKEN}" \
            or self.headers.get("X-Api-Token") == TOKEN

    def _send(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        raw = self.rfile.read(n) if n > 0 else b""
        try:
            return json.loads(raw.decode()) if raw else {}
        except Exception:
            return {}

    def _route(self, method):
        path = urlparse(self.path).path
        parts = [unquote(p) for p in path.split("/") if p]
        if path == "/health":
            return self._send(200, {"ok": True, "mode": MODE})
        if not self._auth_ok():
            return self._send(401, {"detail": "unauthorized"})
        if method == "GET" and len(parts) == 2 and parts[0] == "sessions":
            details = session_details(parts[1])
            if details is None:
                return self._send(200, {"username": parts[1],
                                        "sessions": [],
                                        "online_known": False})
            return self._send(200, {"username": parts[1],
                                    "sessions": details,
                                    "online_known": True})
        if method == "GET" and len(parts) == 2 and parts[0] == "daily":
            return self._send(200, {"username": parts[1],
                                    "days": daily_series(parts[1])})
        if method == "POST" and parts == ["disconnect"]:
            body = self._body()
            username = str(body.get("username", "") or "")
            session_id = body.get("session_id")
            ok, detail = disconnect_sessions(username, session_id)
            if not ok and detail == "no live session found":
                return self._send(404, {"detail": detail})
            if not ok:
                return self._send(400, {"detail": detail})
            return self._send(200, {"ok": True, "username": username,
                                    "session_id": session_id,
                                    "detail": detail})
        totals = get_totals()
        caps = get_caps()
        online = _occtl_sessions()

        if method == "GET" and parts == ["usage"]:
            users = {}
            names = set(totals) | set(caps) | set(online or {})
            for name in names:
                entry = {"used_bytes": int(totals.get(name, 0)),
                         "cap_bytes": caps.get(name)}
                if online is not None:
                    entry["online"] = name in online
                    entry["sessions"] = int(online.get(name, 0))
                users[name] = entry
            return self._send(200, {
                "users": users,
                "online_known": online is not None,
                "online_users": len(online) if online is not None else 0,
                "online_sessions": (sum(online.values())
                                    if online is not None else 0)})
        if method == "GET" and len(parts) == 2 and parts[0] == "usage":
            user = parts[1]
            body = {
                "username": user,
                "used_bytes": int(totals.get(user, 0)),
                "cap_bytes": caps.get(user),
                "online_known": online is not None}
            if online is not None:
                body["online"] = user in online
                body["sessions"] = int(online.get(user, 0))
            return self._send(200, body)
        if method == "POST" and len(parts) == 2 and parts[0] == "caps":
            set_cap(parts[1], self._body().get("cap_bytes"))
            return self._send(200, {"ok": True})
        if method == "DELETE" and len(parts) == 2 and parts[0] == "caps":
            set_cap(parts[1], None)
            return self._send(200, {"ok": True})
        if method == "POST" and len(parts) == 2 and parts[0] == "reset":
            reset_user(parts[1])
            return self._send(200, {"ok": True})
        return self._send(404, {"detail": "not found"})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_DELETE(self):
        self._route("DELETE")


def main():
    global _state, _caps
    if MODE != "per_user_totals":
        _state = _load_json(STATE_FILE, _state)
        _caps = _load_json(CAPS_FILE, {})
    host = CFG.get("listen", {}).get("host", "0.0.0.0")
    port = int(CFG.get("listen", {}).get("port", 18091))
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"s3-usage-agent on {(host, port)} mode={MODE}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
