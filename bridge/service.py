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
    sets a fresh relative expiry, and resets the usage counter. It is
    detected against the effective expiry (the earlier of the
    registry date and IBSng's nearest_exp_date_epoch), so a term
    shortened by hand in IBSng is repaired by the next renewal.
  * Manual IBSng edits are adopted back into the registry: a group
    change, an expiry extension (nearest_exp_date_epoch later than
    the registry date once the term has started), and a manual
    renewal still awaiting its first login (group changed or the
    registry date passed, first_login cleared — adopted as a
    pending term of the new group's length, term_days). The
    operator renews customers by hand in IBSng sometimes; without
    adoption the registry — and the shop mirroring it — would keep
    showing the old, already-passed date forever. The traffic cap
    is never auto-changed. A manual shortening is NOT persisted
    (the view already reports the earlier date, and a queued next
    period legitimately has IBSng's nearest earlier than the
    registry's end-of-queued-term, which must not be overwritten).
  * The pending term echoed back by a cap/plan correction
    (expire_days no longer than the current term_days, no first
    login yet) is not a renewal: IBSng's expiry, first_login and
    the usage counter stay untouched.
"""
from __future__ import annotations

import math
import re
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


class AgentUnavailable(BridgeError):
    status = 503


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

    @staticmethod
    def _group_term_days(group: str) -> int:
        """A group's period length from its name: the operator's
        groups are named <months>M-<volume>G (1M-50G, 3M-100G, ...),
        and IBSng's group rel_exp matches it (30 days a month).
        0 when the name carries no term (Temp, Unlimit, v2ray...)."""
        match = re.match(r"^(\d+)M-", group or "")
        return int(match.group(1)) * 30 if match else 0

    @staticmethod
    def _effective_expire(record: dict | None, info: dict | None) -> int:
        """The expiry actually in force: the earlier of the registry's
        expire_unix and IBSng's nearest_exp_date_epoch, when IBSng has
        one — the same rule get_user_view reports. The two drift apart
        when a term is shortened in IBSng by hand (nearest moves in,
        the registry does not), and renewal detection must compare
        against the earlier date or a renewal that only just passes
        the registry date is missed and IBSng is never repaired."""
        expire = int((record or {}).get("expire_unix", 0) or 0)
        nearest = int((info or {}).get("nearest_exp_date_epoch") or 0)
        if nearest and (not expire or nearest < expire):
            return nearest
        return expire

    def _adopt_manual_ibsng(self, record: dict | None,
                            info: dict | None) -> dict | None:
        """Persist manual IBSng edits (group change, expiry extension)
        into the registry and return the record as updated.

        Guards:
          * No record or no IBSng answer: nothing to adopt into/from.
          * A started term's expiry adoption needs first_login set and
            a later nearest by more than an hour, so the small
            first-login drift of an ordinary term does not churn the
            registry (the view keeps reporting the earlier registry
            date, as before).
          * A manual renewal still awaiting its first login (group
            changed by hand, first_login cleared, no nearest yet) is
            adopted as a pending term of the new group's length:
            without this the registry kept the old period's date and
            the shop showed the old term (Arman1339, 2026-12-11).
            The same adoption applies when the registry date has
            already passed and IBSng shows neither first_login nor a
            nearest — a same-group manual renewal.
          * An earlier nearest (manual shortening, or the current
            period of a queued next period) is never persisted; the
            view's earlier-wins rule already reports it.
          * The traffic cap is never touched.
        """
        if not record or not info:
            return record
        fields = {}
        group = info.get("group_name") or ""
        group_changed = bool(group) and group != record.get(
            "group_name", "")
        if group_changed:
            fields["group_name"] = group
        nearest = int(info.get("nearest_exp_date_epoch") or 0)
        expire = int(record.get("expire_unix", 0) or 0)
        if nearest and info.get("first_login") \
                and nearest > expire + 3600:
            fields["expire_unix"] = nearest
            if info.get("first_login"):
                fields["term_days"] = self._group_term_days(group) \
                    or int(record.get("term_days") or 0)
        elif not info.get("first_login") and not nearest:
            term = self._group_term_days(group)
            pending_renewal = group_changed or (
                expire and expire <= int(time.time()))
            if term and pending_renewal:
                fields["term_days"] = term
                fields["expire_unix"] = int(time.time()) + term * 86400
        if not fields:
            return record
        self.store.upsert_user(**{
            "username": record["username"],
            "user_id": record["user_id"],
            "password": record.get("password", ""),
            "group_name": record.get("group_name", ""),
            **fields})
        detail = []
        if "expire_unix" in fields:
            detail.append(f"expire {expire} -> {fields['expire_unix']}")
        if "group_name" in fields:
            detail.append(
                f"group {record.get('group_name', '')} -> "
                f"{fields['group_name']}")
        self.store.log("manual_sync", record["username"],
                       "; ".join(detail))
        return self.store.get_user(record["username"]) or record

    def sync_manual_ibsng(self, username: str) -> dict | None:
        """Adopt manual IBSng edits for one user now (watcher sweep);
        returns the registry record as updated, or None."""
        record = self.store.get_user(username)
        if record is None:
            return None
        try:
            info = self.ibsng().get_user_by_username(username)
        except IBSngError:
            return record
        return self._adopt_manual_ibsng(record, info)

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
            term_days=(0 if info.get("first_login")
                       else self._group_term_days(group)),
            expire_unix=int(info.get("nearest_exp_date_epoch") or 0)
            or (0 if info.get("first_login") else
                int(time.time())
                + self._group_term_days(group) * 86400),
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
            # A manual IBSng renewal between adoption and this claim
            # (Arman1339: group raised, first_login cleared) must be
            # adopted first, or the shop claims the old term.
            try:
                record = self._adopt_manual_ibsng(
                    record, ibs.get_user_by_username(username)) or record
            except IBSngError:
                pass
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
            "term_days": self._days_from(expire_unix or None,
                                         expire_days or None),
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
        # A manual renewal/group change in IBSng is adopted into the
        # registry on read, so the shop mirroring this view sees the
        # real date instead of the stale one.
        record = self._adopt_manual_ibsng(record, info)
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
        if info and info.get("first_login") \
                and info.get("nearest_exp_date_epoch"):
            # Once the user has logged in, IBSng knows the real expiry.
            # A later nearest was already adopted into the registry
            # above (manual extension); an earlier one (manual
            # shortening, or the running period of a queued next
            # period) is reported but not persisted.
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
            # The current period's length: what a pending term waits
            # with. Registry first; a pending user the registry has
            # no term for (adopted before term_days existed) falls
            # back to its group's length.
            "term_days": int((record or {}).get("term_days") or 0)
            or (0 if (info or {}).get("first_login") else
                self._group_term_days(
                    (record or {}).get("group_name", "")
                    or (info or {}).get("group_name", ""))),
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
        # Manual IBSng edits land in the registry before this update
        # is judged against it (a hand renewal awaiting first login
        # must not read as an old, shorter term).
        record = self._adopt_manual_ibsng(record, info) or record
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
            old_expire = self._effective_expire(record, info)
            term = int((record or {}).get("term_days") or 0) or \
                self._group_term_days(
                    fields.get("group_name")
                    or (info or {}).get("group_name", "")
                    or (record or {}).get("group_name", ""))
            if expire_days and not (info or {}).get("first_login") \
                    and term and int(expire_days) <= term:
                # The pending term echoed back (a cap or plan
                # correction carries the term as it stands): not a
                # renewal. Touch neither IBSng's expiry/first_login
                # nor the usage counter, and keep the registry
                # estimate — recomputing it from now on every echo
                # is what fabricated renewals for Arman1339. A real
                # pending renewal stacks days on top (expire_days
                # beyond the current term) and falls through.
                fields["term_days"] = term
                fields["expire_unix"] = int(
                    (record or {}).get("expire_unix") or 0) \
                    or int(time.time()) + term * 86400
            elif new_expire == 0:
                fields["expire_unix"] = 0
                fields["term_days"] = 0
                self.ibsng().clear_relative_expiry(user_id)
            elif new_expire > old_expire + 3600:
                # Renewal: fresh period from next login, usage restarts.
                days = self._days_from(expire_unix, expire_days)
                fields["expire_unix"] = new_expire
                fields["term_days"] = days
                self.ibsng().set_relative_expiry(user_id, days)
                self.ibsng().reset_first_login(user_id)
                renewed = True
            elif new_expire < old_expire - 3600:
                # Shortening: make IBSng enforce the earlier date too.
                days = self._days_from(expire_unix, expire_days)
                fields["expire_unix"] = new_expire
                fields["term_days"] = days
                self.ibsng().set_relative_expiry(user_id, days)
                self.ibsng().reset_first_login(user_id)
            else:
                # Same expiry (e.g. a traffic-only top-up): leave
                # IBSng's expiry and the usage counter untouched.
                fields["expire_unix"] = new_expire
                if term:
                    fields["term_days"] = term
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

    def reset_first_login(self, username: str,
                          expire_days: int | None = None) -> dict:
        """Clear first_login so the term counts from the next login.

        The manual IBSng renewal procedure (ExpDates: tick Reset
        First Login, set the relative period) as one bridge act.
        Without ``expire_days`` only first_login is cleared and the
        registry term stands as set (its expiry estimate refreshed
        to now + term_days). With ``expire_days`` the relative
        period is set in the same act — a following update carrying
        expire_days no longer than the old term would otherwise read
        as the pending-term echo in update_user() and keep the old
        term. Usage, cap and lock state are untouched: this is not
        a renewal reset of the counter (reset_usage is separate).

        Only a user the bridge manages (a registry record) can be
        reset; an IBSng user outside the registry is 404, as is a
        registry user IBSng no longer has.
        """
        if expire_days is not None and (
                isinstance(expire_days, bool)
                or not isinstance(expire_days, int)
                or not 1 <= expire_days <= 3650):
            raise BadRequest(
                "expire_days must be a whole number of days, 1..3650")
        record = self.store.get_user(username)
        if record is None:
            raise NotFound("user not found")
        info = self.ibsng().get_user_by_username(username)
        if info is None:
            raise NotFound("user not found")
        user_id = info["user_id"]
        if expire_days is not None:
            self.ibsng().set_relative_expiry(user_id, expire_days)
        self.ibsng().reset_first_login(user_id)
        term = expire_days if expire_days is not None else int(
            record.get("term_days") or 0)
        fields = {}
        if expire_days is not None:
            fields["term_days"] = expire_days
        if term:
            # Pending-term estimate, as create/adopt record it: the
            # real deadline is set by IBSng at the next login.
            fields["expire_unix"] = int(time.time()) + term * 86400
        if fields:
            self.store.upsert_user(
                username=username, user_id=user_id,
                password=record.get("password", ""),
                group_name=record.get("group_name", ""), **fields)
        self.store.log("reset_first_login", username,
                       f"expire_days={expire_days or ''} term_days={term}")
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
        """Agent session data returned untouched: {"username",
        "sessions": [{id, ip, local_ip, since, since_text, device,
        hostname, user_agent, vhost, rx_bytes, tx_bytes}],
        "online_known"}."""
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

    # -- admin settings / lists (shop panel, Issue #7 section A) ----------
    # Additive only: these read/write the same config keys the bridge
    # panel's settings form writes, with the same pruning rules. The
    # watcher and registry semantics are untouched; session limits stay
    # monitor/alert-only and apply from the watcher's next tick (it
    # re-reads config every tick).

    def session_limits(self) -> dict:
        """{groups, limits, default_group, default_credit}: the allowed
        groups and each one's concurrent-session limit (absent/0 = no
        limit). Default group/credit ride along read-only, as context
        for create/adopt failures in the shop panel."""
        cfg = self.cfg.data
        groups = list(cfg.get("groups") or [])
        raw = cfg.get("session_limits") or {}
        limits = {}
        for group, value in raw.items():
            try:
                value = int(value or 0)
            except (TypeError, ValueError):
                continue
            if value >= 1 and (not groups or group in groups):
                limits[group] = value
        return {
            "groups": groups,
            "limits": limits,
            "default_group": cfg["ibsng"].get("default_group", ""),
            "default_credit": cfg["ibsng"].get("default_credit", 1),
        }

    # Sanity ceiling for a per-group concurrent-session limit; far
    # above any real group size, it only catches fat-fingered input.
    MAX_SESSION_LIMIT = 10000

    @classmethod
    def _session_limit_value(cls, value, group: str = "") -> int:
        """A session limit from the API must be a whole number, given
        as a JSON integer (or a digit string). Floats and booleans are
        refused, never truncated/coerced: 2.9 must not silently become
        2 and true must not become 1."""
        where = f" for {group}" if group else ""
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise BadRequest(
                f"session limit{where} must be a whole number")
        if isinstance(value, str):
            text = value.strip()
            if not text.lstrip("-").isdigit():
                raise BadRequest(
                    f"session limit{where} must be a whole number")
            value = int(text)
        if value < 0:
            raise BadRequest(f"session limit{where} must not be negative")
        if value > cls.MAX_SESSION_LIMIT:
            raise BadRequest(
                f"session limit{where} must not exceed "
                f"{cls.MAX_SESSION_LIMIT}")
        return value

    def set_session_limits(self, limits: dict | None = None,
                           apply_all: int | None = None) -> dict:
        """Replace the per-group limits, or apply one number to every
        allowed group (`apply_all`; 0 clears all limits) — exactly the
        bridge panel's sl_all semantics. Only limits >= 1 are stored,
        pruned to the allowed groups. Monitor/alert-only, as before.
        The read-modify-write runs under the config lock so concurrent
        shop-panel writes cannot lose each other's updates."""
        with self.cfg.lock:
            groups = list(self.cfg.data.get("groups") or [])
            if apply_all is not None:
                value = self._session_limit_value(apply_all)
                new = {g: value for g in groups} if value >= 1 else {}
            elif limits is not None:
                if not isinstance(limits, dict):
                    raise BadRequest("limits must be an object")
                new = {}
                for group, value in limits.items():
                    group = str(group).strip()
                    if not group:
                        continue
                    if value in (None, ""):
                        continue  # empty = unlimited, as in the panel form
                    value = self._session_limit_value(value, group)
                    if value >= 1:
                        new[group] = value
                if groups:
                    new = {g: v for g, v in new.items() if g in groups}
            else:
                raise BadRequest("give limits or all")
            self.cfg.data["session_limits"] = new
            self.cfg.save()
            self.store.log("settings", "", f"session_limits={new} (api)")
            return self.session_limits()

    def groups_info(self) -> dict:
        """{allowed, default_group, default_credit, in_use,
        in_use_source}: the bridge's allowed-group list plus the groups
        registry users actually sit in, with counts. `in_use` is
        registry-derived (IBSng group listing is not probed), so an
        empty IBSng group is invisible here — labelled as such."""
        in_use: dict[str, int] = {}
        for record in self.store.list_users():
            group = record.get("group_name") or ""
            if group:
                in_use[group] = in_use.get(group, 0) + 1
        cfg = self.cfg.data
        return {
            "allowed": list(cfg.get("groups") or []),
            "default_group": cfg["ibsng"].get("default_group", ""),
            "default_credit": cfg["ibsng"].get("default_credit", 1),
            "in_use": in_use,
            "in_use_source": "registry",
        }

    def set_groups(self, groups) -> dict:
        """Replace the allowed-group list (the panel settings' groups
        field, by API): trimmed, deduped, order kept; session limits
        pruned to the groups that remain. An empty list is refused —
        an empty allowed list means "any group" to create/adopt, which
        must never happen by accident from the shop panel. Non-string
        items are refused (never coerced), and a list that drops the
        configured default group is refused. Existing users are never
        re-grouped by this."""
        if not isinstance(groups, list):
            raise BadRequest("groups must be a list")
        cleaned: list[str] = []
        for group in groups:
            if not isinstance(group, str):
                # Never coerce: 123 must not silently become group
                # "123" (a typo'd payload would register a group that
                # does not exist in IBSng and fail later, elsewhere).
                raise BadRequest("group names must be strings")
            group = group.strip()
            if not group:
                continue
            if len(group) > 128 or any(c.isspace() for c in group):
                raise BadRequest(f"invalid group name: {group}")
            if group not in cleaned:
                cleaned.append(group)
        if not cleaned:
            raise BadRequest("the allowed-group list must not be empty")
        # Read-modify-write under the config lock (see
        # set_session_limits): concurrent writers must not lose
        # each other's updates or race the tmp file in save().
        with self.cfg.lock:
            default_group = (
                self.cfg.data.get("ibsng", {}).get("default_group") or "")
            if default_group and default_group not in cleaned:
                # Dropping the configured default would leave
                # default_group pointing at a disallowed group and
                # every later default create would fail with
                # "unknown group". Refuse; changing the default is a
                # bridge-panel settings change, not this endpoint.
                raise BadRequest(
                    f"the allowed-group list must keep the default "
                    f"group ({default_group})")
            self.cfg.data["groups"] = cleaned
            limits = self.cfg.data.get("session_limits") or {}
            self.cfg.data["session_limits"] = {
                g: v for g, v in limits.items() if g in cleaned}
            self.cfg.save()
            self.store.log("settings", "", f"groups={cleaned} (api)")
            return self.groups_info()

    def admin_users(self, *, search: str = "", group: str = "",
                    status: str = "", source: str = "",
                    page: int = 1, per_page: int = 50) -> dict:
        """The shop panel's user list: registry-only filter/search/
        paginate (adopted-unclaimed included, source="adopted"), then
        ONE bulk agent usage call intersected with the page's rows.
        Never a per-user IBSng or agent call — at ~1,780 users the old
        full-view loop was ~3,560 sequential calls. IBSng-live fields
        stay on the single-user detail view. No password ever leaves
        in a list row."""
        try:
            page = max(1, int(page or 1))
        except (TypeError, ValueError):
            page = 1
        try:
            per_page = min(100, max(1, int(per_page or 50)))
        except (TypeError, ValueError):
            per_page = 50
        needle = (search or "").strip().lower()
        now = int(time.time())

        def row_status(record: dict) -> str:
            if record.get("lock_source"):
                return "locked"
            expire = int(record.get("expire_unix") or 0)
            if expire and expire <= now and not record.get("term_days"):
                return "expired"
            return "active"

        rows = []
        for record in self.store.list_users():
            if group and (record.get("group_name") or "") != group:
                continue
            if source and (record.get("source") or "bridge") != source:
                continue
            state = row_status(record)
            if status:
                wanted = "locked" if status == "disabled" else status
                if state != wanted:
                    continue
            if needle and needle not in " ".join([
                    record.get("username") or "",
                    record.get("comment") or "",
                    record.get("telegram_id") or ""]).lower():
                continue
            rows.append((record, state))
        rows.sort(key=lambda item: (item[0].get("username") or "").lower())
        total = len(rows)
        page_rows = rows[(page - 1) * per_page: page * per_page]

        usage_map = None
        agent = self.agent()
        if agent.configured and page_rows:
            data = agent.get_all_usage()
            if data is not None and isinstance(data.get("users"), dict):
                usage_map = data["users"]

        users = []
        for record, state in page_rows:
            entry = (usage_map or {}).get(record["username"])
            known = entry is not None
            entry = entry or {}
            users.append({
                "username": record["username"],
                "group_name": record.get("group_name") or "",
                "source": record.get("source") or "bridge",
                "status": state,
                "locked": bool(record.get("lock_source")),
                "lock_source": record.get("lock_source") or "",
                "traffic_bytes": int(record.get("cap_bytes") or 0),
                "expire_unix": int(record.get("expire_unix") or 0),
                "term_days": int(record.get("term_days") or 0),
                "telegram_id": record.get("telegram_id") or "",
                "comment": record.get("comment") or "",
                "created_at": int(record.get("created_at") or 0),
                "used_bytes": (int(entry.get("used_bytes") or 0)
                               if known else None),
                "usage_known": known,
                "online": (bool(entry.get("online"))
                           if known and entry.get("online_known")
                           else None),
                "sessions": (int(entry.get("sessions") or 0)
                             if known else None),
            })
        return {"users": users, "total": total, "page": page,
                "per_page": per_page}

    # -- collector bulk feeds (usage-collector, P25) ------------------------
    def collector_totals(self) -> dict:
        """Bulk cumulative totals for the usage collector's hourly
        Cisco poll: {"users": {username: {"used_bytes", "cap_bytes"}}}.

        Unlike the per-user views this is NOT limited to bridge-managed
        users — every user the s3 agent knows is included, so the
        collector also tracks accounts the shop has not attached yet.
        Online/session fields are stripped. Raises AgentUnavailable
        (503) when the agent cannot be read, so the collector records
        a failed poll and keeps its baselines instead of mistaking an
        outage for "everyone used 0"."""
        data = self.agent().get_all_usage()
        if data is None or not isinstance(data.get("users"), dict):
            raise AgentUnavailable("usage agent unreachable")
        users = {}
        for name, entry in data["users"].items():
            entry = entry or {}
            cap = entry.get("cap_bytes")
            users[name] = {
                "used_bytes": int(entry.get("used_bytes") or 0),
                "cap_bytes": int(cap) if cap is not None else None,
            }
        return {"users": users}

    def collector_daily_all(self) -> dict:
        """Bulk daily history for the usage collector's Cisco
        backfill: {"users": {username: [{"date", "used_bytes"}]}}.
        All daily files the agent currently has; periods archived on
        usage reset (P17) are not included. 503 when unreachable."""
        data = self.agent().get_daily_all()
        if data is None or not isinstance(data.get("users"), dict):
            raise AgentUnavailable("usage agent unreachable")
        return {"users": data["users"]}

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
            "watcher_interval_seconds": int(
                self.cfg.data.get("watcher", {}).get(
                    "interval_seconds", 300) or 300),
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
