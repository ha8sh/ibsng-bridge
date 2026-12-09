#!/usr/bin/env bash
# Local end-to-end smoke test: starts the agent (fake log) and the bridge
# (test config pointing at the real IBSng), runs smoke_test.py, cleans up.
#
# Usage: IBSNG_HOST=<ibsng-host> IBSNG_PASS=<bridge-admin-password> \
#          ./tests/run_smoke.sh
# All test tokens/passwords are generated randomly per run; nothing
# secret is stored in this repository.
set -eu
cd "$(dirname "$0")/.."
ROOT="$PWD"

: "${IBSNG_HOST:?set IBSNG_HOST to the IBSng server host}"
: "${IBSNG_PASS:?set IBSNG_PASS to the bridge admin password}"

export SMOKE_API_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
export SMOKE_AGENT_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
export SMOKE_PANEL_PASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(12))')"
export SMOKE_USER_PASS="$(python3 -c 'import secrets; print("T" + secrets.token_hex(5))')"
export SMOKE_USER_PASS2="$(python3 -c 'import secrets; print("R" + secrets.token_hex(5))')"

rm -rf /tmp/bridge-test /tmp/agent-test
mkdir -p /tmp/bridge-test /tmp/agent-test
touch /tmp/agent-test/usage.log

python3 - <<EOF
import json
cfg = {
  "listen": {"host": "127.0.0.1", "port": 18098},
  "token": "$SMOKE_AGENT_TOKEN",
  "state_file": "/tmp/agent-test/state.json",
  "caps_file": "/tmp/agent-test/caps.json",
  "usage": {"mode": "logfile", "log_path": "/tmp/agent-test/usage.log"}
}
open("/tmp/agent-test/agent.json", "w").write(json.dumps(cfg))
EOF

python3 - <<'EOF'
import os, sys
sys.path.insert(0, ".")
from bridge.config import Config
cfg = Config("/tmp/bridge-test/config.json")
cfg.data["listen"] = {"host": "127.0.0.1", "port": 18099}
cfg.data["api_token"] = os.environ["SMOKE_API_TOKEN"]
cfg.data["ibsng"] = {
    "host": os.environ["IBSNG_HOST"],
    "port": 110,
    "admin": os.environ.get("IBSNG_ADMIN", "muse_bridge"),
    "password": os.environ["IBSNG_PASS"],
    "default_group": "1M-25G",
    "default_credit": 1,
}
cfg.data["groups"] = ["1M-25G"]
cfg.data["agent"] = {"url": "http://127.0.0.1:18098",
                     "token": os.environ["SMOKE_AGENT_TOKEN"],
                     "timeout": 6}
cfg.data["watcher"] = {"enabled": True, "interval_seconds": 30}
cfg.set_panel_password(os.environ["SMOKE_PANEL_PASS"])
cfg.save()
print("test config written")
EOF

export BRIDGE_HOME=/tmp/bridge-test
export PYTHONPATH="$ROOT"
python3 agent/agent.py /tmp/agent-test/agent.json &
AGENT_PID=$!
python3 -m bridge.app &
BRIDGE_PID=$!
trap 'kill $AGENT_PID $BRIDGE_PID 2>/dev/null' EXIT
sleep 3
python3 tests/smoke_test.py
