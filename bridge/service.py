"""Bridge service layer: combines IBSng, the local registry and the s3
usage agent into the operations the AmoBot API and the web panel expose.

Semantics (matching how the operator runs IBSng by hand):
  * A user is created in an IBSng group with credit >= 1 (below 1 the
    user cannot connect), a username/password, and a relative expiry in
    days counted from first login.
  * The traffic cap is NOT enforced by IBSng (its volume accounting is
    unreliable); the bridge records the cap and mirrors it to the s3
    agent, and the quota watcher locks the user in IBSng when the agent
    reports the cap exceeded.
  * Renewal (an update carrying a new expiry) resets first_login and
    sets a fresh relative expiry, and resets the usage counter.
"""
from __future__ import annotations

import math
import threading
import time

from . import patterns
from .agent_client import AgentClient
from .config import Config
from .ibsng import IBSngClient, IBSngError
from .store import Store


class BridgeError(Exception):
    status = 500

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class NotFound(BridgeError):
    status = 404


class Taken(BridgeError):
    status = 409


class NoCredit(BridgeError):
    status = 403


class BadRequest(BridgeError):
    status = 400


class Service:
    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self._ibsng: IBSngClient | None = None
        self._agent: AgentClient | None = None
        self._clients_lock = threading.Lock()

    # -- clients (rebuilt when settings change) --------------------------
    def ibsng(self) -> IBSngClient:
        with self._clients_lock:
            if self._ibsng is None:
                c = self.cfg.data["ibsng"]
                self._ibsng = IBSngClient(
                    c["host"], c["port"], c["admin"], c["password"])
            return self._ibsng

    def agent(self) -> AgentClient:
        with self._clients_lock:
            if self._agent is None:
                a = self.cfg.data["agent"]
                self._agent = AgentClient(
                    a["url"], a["token"], float(a.get("timeout", 6)))
            return self._agent

    def invalidate_clients(self):
        with self._clients_lock:
            self._ibsng = None
            self._agent = None

    # -- helpers -----------------------------------------------------------
    def _counter_start(self) -> int:
        try:
            return int(self.cfg.data["patterns"].get("counter_start", 1000))
        except (TypeError, ValueError):
            return 1000

    def _generate_username(self, telegram_id: str = "") -> str:
        pat = self.cfg.data["patterns"]["username"]
        for _ in range(8):
            name = patterns.render(
                pat, telegram_id=telegram_id,
                counter=self.store.next_counter(start=self._counter_start()))
            if patterns.valid_username(name):
                return name
        raise BridgeError("could not generate a valid username from pattern")

    def _generate_password(self) -> str:
        pat = self.cfg.data["patterns"]["password"]
        return patterns.render(
            pat, counter=self.store.next_counter(start=self._counter_start()))

    @staticmethod
    def _days_from(expire_unix: int | None, expire_days: int | None) -> int:
        if expire_days:
            return int(expire_days)
        if expire_unix:
            seconds = int(expire_unix) - int(time.time())
            return max(1, math.ceil(seconds / 86400))
        return 0

    @staticmethod
    def _expire_unix_from(expire_unix: int | None,
                          expire_days: int | None) -> int:
        if expire_unix:
            return int(expire_unix)
        if expire_days:
            return int(time.time()) + int(expire_days) * 86400
        return 0

    # -- operations ---------------------------------------------------------
    def adopt_user(self, username: str, telegram_id: str = "") -> dict:
        """Register a pre-existing IBSng user so a shop order can
        claim it (see the claim path in create_user).

        Nothing in IBSng is changed: group, password, expiry, credit
        and accumulated usage are read as-is; the traffic cap is taken
        from the s3 agent (limits.map) when one is set there.
        """
        username = (username or "").strip()
        if not patterns.valid_username(username):
            raise BadRequest(f"invalid username: {username}")
        if self.store.get_user(username) is not None:
            raise Taken("user is already managed by the bridge")
        ibs = self.ibsng()
        info = ibs.get_user_by_username(username)
        if info is None:
            raise NotFound("user not found in IBSng")
        group = info.get("group_name") or ""
        known = self.cfg.data.get("groups") or []
        if known and group not in known:
            raise BadRequest(
                f"user is in group {group}, which is not enabled in "
                "the bridge settings")
        usage = self.agent().get_usage(username) or {}
        cap = int(usage.get("cap_bytes") or 0)
        self.store.upsert_user(
            username=username,
            user_id=int(info["user_id"]),
            password=ibs.get_user_password(username) or "",
            group_name=group,
            cap_bytes=cap,
            expire_unix=int(info.get("nearest_exp_date_epoch") or 0),
            telegram_id=str(telegram_id or ""),
            comment="adopted from IBSng",
            lock_source="panel" if info.get("locked") else "",
            source="adopted")
        self.store.log("adopt", username, f"group={group} cap={cap}")
        return self.get_user_view(username)

    def create_user(self, *, username: str = "", password: str = "",
                    group_name: str = "", traffic_bytes: int = 0,
                    expire_unix: int = 0, expire_days: int = 0,
                    telegram_id: str = "", comment: str = "",
                    enabled: bool = True) -> dict:
        cfg = self.cfg.data
        group = group_name or cfg["ibsng"]["default_group"]
        if not group:
            raise BadRequest("no group given and no default group configured")
        known = cfg.get("groups") or []
        if known and group not in known:
            raise BadRequest(f"unknown group: {group}")
        credit = float(cfg["ibsng"].get("default_credit") or 1)
        if credit < 1:
            credit = 1

        if not username:
            username = self._generate_username(telegram_id)
        if not patterns.valid_username(username):
            raise BadRequest(f"invalid username: {username}")
        if not password:
            password = self._generate_password()

        ibs = self.ibsng()

        # Claim path: a pre-existing IBSng user that the admin adopted
        # from the bridge panel is attached to this order instead of
        # being created. Password, expiry and usage stay untouched.
        record = self.store.get_user(username)
        if record and record.get("source") == "adopted":
            bound = record.get("telegram_id") or ""
            if bound and telegram_id and bound != str(telegram_id):
                raise Taken("username taken")
            fields = {"user_id": record["user_id"], "source": "bridge"}
            if telegram_id:
                fields["telegram_id"] = str(telegram_id)
            if comment:
                fields["comment"] = comment
            if not record.get("cap_bytes") and traffic_bytes:
                fields["cap_bytes"] = int(traffic_bytes)
                self.agent().set_cap(username, int(traffic_bytes))
            self.store.upsert_user(username=username, **fields)
            self.store.log("claim", username,
                           "adopted user claimed by shop order")
            return self.get_user_view(username)

        if ibs.get_user_by_username(username) is not None:
            raise Taken("username taken")
        try:
            user_id = ibs.create_shell_user(group, credit,
                                            comment="amo-bridge create")
        except IBSngError as e:
            if e.is_no_deposit:
                raise NoCredit("insufficient panel credit") from e
            raise BridgeError(f"IBSng create failed: {e.code}") from e
        try:
            ibs.set_credentials(user_id, username, password)
            days = self._days_from(expire_unix or None,
                                    expire_days or None)
            if days:
                ibs.set_relative_expiry(user_id, days)
            if not enabled:
                ibs.lock(user_id, "disabled by shop")
        except IBSngError as e:
            # Roll back the shell user so a failed create leaves nothing.
            try:
                ibs.delete_user(user_id, comment="amo-bridge rollback")
            except Exception:
                pass
            raise BridgeError(f"IBSng setup failed: {e.code}") from e

        record = {
            "username": username,
            "user_id": user_id,
            "password": password,
            "group_name": group,
            "cap_bytes": int(traffic_bytes or 0),
            "expire_unix": self._expire_unix_from(expire_unix or None,
                                                  expire_days or None),
            "telegram_id": str(telegram_id or ""),
            "comment": comment or "",
            "lock_source": "" if enabled else "shop",
        }
        self.store.upsert_user(**record)
        if record["cap_bytes"]:
            self.agent().set_cap(username, record["cap_bytes"])
        self.store.log("create", username,
                       f"group={group} user_id={user_id} "
                       f"cap={record['cap_bytes']} "
                       f"expire={record['expire_unix']}")
        return self.get_user_view(username)

    def get_user_view(self, username: str) -> dict:
        record = self.store.get_user(username)
        info = None
        try:
            info = self.ibsng().get_user_by_username(username)
        except IBSngError:
            info = None
        if record is None and info is None:
            raise NotFound("user not found")
        usage = self.agent().get_usage(username) or {}
        used = usage.get("used_bytes")
        # Live online state comes from the agent's occtl feed when it
        # is available; IBSng's own online flag is only a fallback (it
        # misses users whose sessions IBSng did not register).
        online = bool(info and info["online"])
        sessions = 0
        if usage.get("online_known"):
            online = bool(usage.get("online"))
            sessions = int(usage.get("sessions") or 0)
        locked = bool(info and info["locked"])
        lock_source = (record or {}).get("lock_source", "")
        expire = (record or {}).get("expire_unix", 0)
        if info and info.get("nearest_exp_date_epoch"):
            # Once the user has logged in, IBSng knows the real expiry;
            # prefer it when it is earlier than the stored one (drift
            # only ever extends, from the wait before first login).
            real = int(info["nearest_exp_date_epoch"])
            if not expire or real < expire:
                expire = real
        return {
            "username": username,
            "id": (record or {}).get("user_id",
                                     info["user_id"] if info else 0),
            "password": (record or {}).get("password", ""),
            "group_name": (record or {}).get(
                "group_name", (info or {}).get("group_name", "")),
            "credit": (info or {}).get("credit"),
            "used_bytes": int(used) if used is not None else 0,
            "usage_known": used is not None,
            "traffic_bytes": int((record or {}).get("cap_bytes", 0)),
            "expire_unix": int(expire or 0),
            "status": "disabled" if locked else "active",
            "locked": locked,
            "lock_reason": (info or {}).get("lock_reason"),
            "lock_source": lock_source,
            "online": online,
            "online_at": int(time.time()) if online else 0,
            "sessions": sessions,
            "first_login": (info or {}).get("first_login"),
            "telegram_id": (record or {}).get("telegram_id", ""),
            "comment": (record or {}).get("comment", ""),
            "created_at": (record or {}).get("created_at", 0),
        }

    def update_user(self, username: str, *, traffic_bytes: int | None = None,
                    expire_unix: int | None = None,
                    expire_days: int | None = None,
                    enabled: bool | None = None,
                    comment: str | None = None,
                    telegram_id: str | None = None,
                    group_name: str | None = None) -> dict:
        record = self.store.get_user(username)
        info = self.ibsng().get_user_by_username(username)
        if info is None and record is None:
            raise NotFound("user not found")
        user_id = info["user_id"] if info else record["user_id"]
        fields = {}
        renewed = False
        if group_name is not None:
            # A renewal on another plan (AmoBot fork P4): move the user to
            # the new plan's group. Same group is a no-op; an unknown one
            # is refused like a create's. The cap lives on the agent keyed
            # by username, so it follows the user untouched.
            known = self.cfg.data.get("groups") or []
            if known and group_name not in known:
                raise BadRequest(f"unknown group: {group_name}")
            current = (info or {}).get("group_name") or \
                (record or {}).get("group_name", "")
            if group_name != current:
                if info is None:
                    raise BadRequest(
                        "user is not in IBSng; cannot change its group")
                self.ibsng().change_group(user_id, group_name)
                fields["group_name"] = group_name
                self.store.log("group", username,
                               f"{current} -> {group_name}")
        if traffic_bytes is not None:
            fields["cap_bytes"] = int(traffic_bytes)
            self.agent().set_cap(username, int(traffic_bytes))
        if expire_unix is not None or expire_days is not None:
            new_expire = self._expire_unix_from(expire_unix, expire_days)
            old_expire = int((record or {}).get("expire_unix", 0))
            fields["expire_unix"] = new_expire
            if new_expire == 0:
                self.ibsng().clear_relative_expiry(user_id)
            elif new_expire > old_expire + 3600:
                # Renewal: fresh period from next login, usage restarts.
                self.ibsng().set_relative_expiry(
                    user_id, self._days_from(new_expire, None))
                self.ibsng().reset_first_login(user_id)
                renewed = True
            elif new_expire < old_expire - 3600:
                # Shortening: make IBSng enforce the earlier date too.
                self.ibsng().set_relative_expiry(
                    user_id, self._days_from(new_expire, None))
                self.ibsng().reset_first_login(user_id)
            # Same expiry (e.g. a traffic-only top-up): leave IBSng's
            # expiry and the usage counter untouched.
        if comment is not None:
            fields["comment"] = comment
        if telegram_id is not None:
            fields["telegram_id"] = str(telegram_id)
        if fields:
            fields["username"] = username
            fields.setdefault("user_id", user_id)
            fields.setdefault("password", (record or {}).get("password", ""))
            fields.setdefault("group_name",
                                (record or {}).get("group_name", ""))
            self.store.upsert_user(**fields)
        if renewed:
            # A renewed period restarts the usage counter as well.
            self.agent().reset_usage(username)
            self.store.log("renew", username,
                           f"expire={fields.get('expire_unix')}")
        if enabled is not None:
            self.set_enabled(username, enabled, source="shop")
        self.store.log("update", username,
                       f"fields={sorted(fields)} renewed={renewed}")
        return self.get_user_view(username)

    def set_enabled(self, username: str, enabled: bool,
                    source: str = "shop") -> dict:
        record = self.store.get_user(username)
        info = self.ibsng().get_user_by_username(username)
        if info is None and record is None:
            raise NotFound("user not found")
        user_id = info["user_id"] if info else record["user_id"]
        if enabled:
            if info and info["locked"]:
                self.ibsng().unlock(user_id)
            self.store.set_lock_source(username, "")
            self.store.log("unlock", username, f"source={source}")
        else:
            self.ibsng().lock(user_id,
                               "quota exceeded" if source == "quota"
                               else "disabled by shop")
            self.store.set_lock_source(username, source)
            self.store.log("lock", username, f"source={source}")
        return self.get_user_view(username)

    def rotate_password(self, username: str,
                        new_password: str = "") -> dict:
        record = self.store.get_user(username)
        info = self.ibsng().get_user_by_username(username)
        if info is None and record is None:
            raise NotFound("user not found")
        user_id = info["user_id"] if info else record["user_id"]
        password = new_password or self._generate_password()
        self.ibsng().set_password(user_id, username, password)
        self.store.upsert_user(
            username=username, user_id=user_id, password=password,
            group_name=(record or {}).get("group_name", ""))
        self.store.log("rotate", username, "password rotated")
        return self.get_user_view(username)

    def reset_usage(self, username: str) -> dict:
        if self.store.get_user(username) is None and \
                self.ibsng().get_user_by_username(username) is None:
            raise NotFound("user not found")
        self.agent().reset_usage(username)
        self.store.log("reset_usage", username, "")
        return self.get_user_view(username)

    def delete_user(self, username: str) -> None:
        record = self.store.get_user(username)
        info = self.ibsng().get_user_by_username(username)
        if info is None and record is None:
            raise NotFound("user not found")
        if info is not None:
            self.ibsng().delete_user(info["user_id"],
                                     comment="amo-bridge delete")
        self.agent().delete_cap(username)
        self.store.delete_user(username)
        self.store.log("delete", username, "")

    # -- sessions / daily / disconnect (via the s3 agent) -------------------
    def get_sessions(self, username: str) -> dict:
        if self.store.get_user(username) is None:
            raise NotFound("user not found")
        data = self.agent().get_sessions(username)
        if data is None:
            return {"username": username, "sessions": [],
                    "online_known": False}
        return data

    def get_daily(self, username: str) -> dict:
        if self.store.get_user(username) is None:
            raise NotFound("user not found")
        data = self.agent().get_daily(username)
        if data is None:
            return {"username": username, "days": []}
        return data

    def disconnect_user(self, username: str, session_id=None) -> dict:
        if self.store.get_user(username) is None and \
                self.ibsng().get_user_by_username(username) is None:
            raise NotFound("user not found")
        result = self.agent().disconnect(username, session_id)
        if result is None:
            raise BridgeError("agent unreachable or session not found")
        self.store.log("disconnect", username,
                       f"session_id={session_id or ''}")
        return result

    def health_full(self) -> dict:
        st = self.status()
        watcher_health = {}
        try:
            import json as _json
            watcher_health = _json.loads(
                self.store.get_kv("watcher_health", "{}") or "{}")
        except Exception:
            watcher_health = {}
        try:
            last_run = int(self.store.get_kv("watcher_last_run", "0") or 0)
        except ValueError:
            last_run = 0
        return {
            "ok": bool(st["ibsng_ok"]),
            "ibsng_ok": st["ibsng_ok"],
            "deposit": st["deposit"],
            "agent_configured": st["agent_configured"],
            "agent_ok": st["agent_ok"],
            "agent": st["agent"],
            "watcher_last_run": last_run,
            "watcher_health": watcher_health,
            "notifications_pending": self.store.count_notifications(
                "pending"),
            "users": st["users"],
        }

    # -- status -------------------------------------------------------------
    def status(self) -> dict:
        ibs_ok, deposit = False, None
        try:
            ibs_ok = self.ibsng().ping()
            if ibs_ok:
                info = self.ibsng().own_admin_info()
                deposit = info.get("deposit")
        except Exception:
            ibs_ok = False
        agent_health = self.agent().health() if self.agent().configured \
            else None
        return {
            "ibsng_ok": ibs_ok,
            "ibsng_admin": self.cfg.data["ibsng"]["admin"],
            "deposit": deposit,
            "agent_configured": self.agent().configured,
            "agent_ok": agent_health is not None,
            "agent": agent_health,
            "users": len(self.store.list_users()),
        }
