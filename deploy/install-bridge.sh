#!/usr/bin/env bash
# Install amo-bridge on s0 (run as root, from the project root).
#
# Optional env:
#   IBSNG_HOST=127.0.0.1 IBSNG_PORT=110
#   IBSNG_ADMIN=muse_bridge IBSNG_PASS=...     (bridge admin in IBSng)
#   IBSNG_GROUP=1M-25G                          (default group)
#   AGENT_URL=http://<s3-ip>:18091 AGENT_TOKEN=...
#   BRIDGE_PORT=18090
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEST=/opt/amo-bridge

id amo-bridge >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin amo-bridge
mkdir -p "$DEST/data"
cp -r "$SRC/bridge" "$DEST/"
cp -r "$SRC/amobot" "$DEST/" 2>/dev/null || true
chmod -R a+rX "$DEST/bridge" "$DEST/amobot" 2>/dev/null || true
chown -R amo-bridge:amo-bridge "$DEST/data"
chmod 700 "$DEST/data"

if [ ! -f "$DEST/data/config.json" ]; then
  IBSNG_PASS="${IBSNG_PASS:-}" python3 - "$DEST/data/config.json" <<'EOF'
import os, sys
sys.path.insert(0, "/opt/amo-bridge")
from bridge.config import Config, new_token
cfg = Config(sys.argv[1])
cfg.data["listen"] = {"host": "0.0.0.0",
                      "port": int(os.environ.get("BRIDGE_PORT", "18090"))}
cfg.data["api_token"] = new_token()
cfg.data["ibsng"] = {
    "host": os.environ.get("IBSNG_HOST", "127.0.0.1"),
    "port": int(os.environ.get("IBSNG_PORT", "110")),
    "admin": os.environ.get("IBSNG_ADMIN", "muse_bridge"),
    "password": os.environ.get("IBSNG_PASS", ""),
    "default_group": os.environ.get("IBSNG_GROUP", ""),
    "default_credit": 1,
}
if os.environ.get("IBSNG_GROUP"):
    cfg.data["groups"] = [os.environ["IBSNG_GROUP"]]
if os.environ.get("AGENT_URL"):
    cfg.data["agent"] = {"url": os.environ["AGENT_URL"],
                         "token": os.environ.get("AGENT_TOKEN", ""),
                         "timeout": 6}
panel_pass = new_token(9)
cfg.set_panel_password(panel_pass)
cfg.save()
print("=== amo-bridge first-run secrets (save them now) ===")
print("API token for AmoBot :", cfg.data["api_token"])
print("Web panel password   :", panel_pass)
print("Panel URL            : http://<server>:%d/panel/"
      % cfg.data["listen"]["port"])
EOF
  chown amo-bridge:amo-bridge "$DEST/data/config.json"
  chmod 600 "$DEST/data/config.json"
else
  echo "config.json already exists; keeping it"
fi

cp "$SRC/deploy/amo-bridge.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now amo-bridge
sleep 1
systemctl --no-pager status amo-bridge | head -12
echo
echo "NOTE: the panel/API port is open on all interfaces. Restrict it"
echo "with your firewall (allow only localhost / the AmoBot docker"
echo "network / your own IP), or reach the panel through an SSH tunnel:"
echo "  ssh -L 18090:127.0.0.1:18090 root@<s0>"
