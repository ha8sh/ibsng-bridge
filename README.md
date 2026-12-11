# amo-bridge — AmoBot ⇄ IBSng bridge

A small, dependency-free (Python 3 stdlib only) bridge that lets
**AmoBot** sell **IBSng** (A1.24) accounts — Cisco/OpenConnect-style
username+password services — plus a usage agent for the ocserv server.

```
AmoBot ──REST (custom panel)──▶ amo-bridge (s0) ──XML-RPC──▶ IBSng
                                   │  ▲
                                   │  └── quota watcher (locks in IBSng)
                                   ▼
                            s3 usage agent ──▶ ocserv disconnect log
```

## Why

* AmoBot has no IBSng driver; its custom panel needs a modern HTTP API,
  IBSng only speaks legacy XML-RPC. The bridge translates.
* IBSng's own volume accounting is unreliable, so traffic caps live in
  the bridge + s3 agent: the agent tails the ocserv disconnect log and
  accumulates per-user usage; the bridge's watcher locks the IBSng user
  when the cap is reached and unlocks after renewal.
* Expiry uses IBSng relative expiration from first login, exactly like
  the operator's manual renewal procedure (reset First Login + set
  relative expiry).

## Components

| Path | What |
|---|---|
| `bridge/` | The bridge: AmoBot REST API, IBSng XML-RPC client, SQLite registry, quota watcher, Persian web admin panel |
| `agent/agent.py` | s3 usage agent: usage totals + caps over HTTP |
| `amobot/` | AmoBot custom-panel recipe generator + Persian setup guide |
| `deploy/` | systemd units + install scripts for s0 (bridge) and s3 (agent) |
| `tests/` | End-to-end smoke test against a real IBSng |

## Quick start

On **s0** (bridge), as root, from the project root:

```bash
IBSNG_PASS='<bridge admin password>' IBSNG_GROUP='1M-25G' \
AGENT_URL='http://<s3-ip>:18091' AGENT_TOKEN='<agent token>' \
  bash deploy/install-bridge.sh
```

On **s3** (agent), as root:

```bash
OCSERV_LOG=/path/to/ocserv-usage.log bash deploy/install-agent.sh
```

The installers print the first-run secrets once (bridge API token,
panel password, agent token). Then:

1. Open the bridge panel (`http://<s0>:18090/panel/`, preferably via
   SSH tunnel) and check the dashboard: IBSng connected, agent
   connected.
2. In AmoBot, add one custom-panel server per IBSng group using the
   generated recipe file — see `amobot/README-fa.md`.
3. Run AmoBot's full test for the server, save, create plans, sell.

## Security notes

* The bridge talks to IBSng with a **dedicated least-privilege admin**
  (create/read/update/delete users, credit, own deposit) — never the
  `system` admin. Its deposit bounds the blast radius: user creation
  consumes deposit equal to the user's initial credit.
* `config.json` (in the data dir) holds all secrets; keep it `0600`.
* Restrict the bridge port with a firewall: AmoBot (docker network)
  and the operator (panel) are the only legitimate clients. Restrict
  the agent port to the bridge host only.
* IBSng's XML-RPC port (110) being reachable from the internet is a
  pre-existing exposure of the IBSng install, unrelated to this bridge;
  the bridge itself only needs it reachable from s0.

## Collector bulk feeds (P25)

For the usage-collector's calendar charts, the agent exposes
`GET /daily-all` (every user's daily series, all files present;
periods archived on reset are excluded) and the bridge re-exposes
bulk Cisco data behind the usual bearer auth:
`GET /api/collector/totals` (`{users:{name:{used_bytes,cap_bytes}}}`,
all agent users, 503 when the agent is unreachable) and
`GET /api/collector/daily-all`.

## Known limitations

* ocserv usage is logged **on disconnect**, so a single long session
  can overshoot the cap before the watcher sees it. The cap is enforced
  with a delay of at most (watcher interval + session remainder).
* IBSng has no group-list XML-RPC method; group names are configured
  in the bridge panel by hand.
