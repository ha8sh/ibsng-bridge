#!/usr/bin/env bash
# Install the s3 usage agent (run as root on s3, from the project root).
#
# Default mode is "per_user_totals" (Hassan's existing layout):
#   LOG_DIR=/srv/ocserv/ocserv/conf/log     (<user>/total.log, "<MB> MB")
#   LIMITS_FILE=/srv/bot/limits.map         ("user:MB" lines)
# Alternatives:
#   OCSERV_LOG=/path/to/disconnect.log      (mode logfile)
#   TOTALS_PATH=/path/to/totals.json        (mode totals_file)
# Optional env:
#   AGENT_PORT=18091 AGENT_TOKEN=...        (generated when not given)
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEST=/opt/s3-usage-agent

mkdir -p "$DEST" /var/lib/s3-usage-agent
cp "$SRC/agent/agent.py" "$DEST/"

if [ ! -f "$DEST/agent.json" ]; then
  AGENT_TOKEN="${AGENT_TOKEN:-}" OCSERV_LOG="${OCSERV_LOG:-}" \
  TOTALS_PATH="${TOTALS_PATH:-}" LOG_DIR="${LOG_DIR:-}" \
  LIMITS_FILE="${LIMITS_FILE:-}" python3 - <<'EOF'
import json, os, secrets
token = os.environ.get("AGENT_TOKEN") or secrets.token_urlsafe(24)
usage = {"mode": "per_user_totals",
         "log_dir": os.environ.get("LOG_DIR")
             or "/srv/ocserv/ocserv/conf/log",
         "limits_file": os.environ.get("LIMITS_FILE")
             or "/srv/bot/limits.map"}
if os.environ.get("OCSERV_LOG"):
    usage = {"mode": "logfile", "log_path": os.environ["OCSERV_LOG"]}
if os.environ.get("TOTALS_PATH"):
    usage = {"mode": "totals_file",
             "totals_path": os.environ["TOTALS_PATH"]}
cfg = {
    "listen": {"host": "0.0.0.0",
               "port": int(os.environ.get("AGENT_PORT", "18091"))},
    "token": token,
    "state_file": "/var/lib/s3-usage-agent/state.json",
    "caps_file": "/var/lib/s3-usage-agent/caps.json",
    "usage": usage,
}
with open("/opt/s3-usage-agent/agent.json", "w") as f:
    json.dump(cfg, f, indent=2)
print("=== s3-usage-agent first-run ===")
print("Agent token (put it in the bridge panel settings):", token)
EOF
  chmod 600 "$DEST/agent.json"
else
  echo "agent.json already exists; keeping it"
fi

cp "$SRC/deploy/s3-usage-agent.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now s3-usage-agent
sleep 1
systemctl --no-pager status s3-usage-agent | head -12
echo
echo "NOTE: restrict the agent port with your firewall so only s0"
echo "(the bridge) can reach it."
