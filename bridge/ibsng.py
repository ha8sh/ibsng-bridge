"""IBSng XML-RPC client.

Thin wrapper over IBSng's legacy XML-RPC interface (port 110 by default).
Every call merges the admin auth struct into the request params, exactly as
IBSng expects: {auth_name, auth_pass, auth_type: "ADMIN", ...params}.

All operations here were verified live against IBSng A1.24 (2026-12-09),
including the quirks:
  * updateUserAttrs for credentials requires the companion attrs
    normal_generate_password / normal_generate_password_len /
    normal_save_usernames, and normal_username must be present whenever
    normal_password is set.
  * rel_exp_date must be sent together with rel_exp_date_unit.
  * changeCredit is a *delta* (can be negative) and consumes admin deposit.
  * A user needs credit >= 1 to be able to connect (operator rule).
"""
from __future__ import annotations

import xmlrpc.client


class IBSngError(Exception):
    """An IBSng fault, with its faultCode/faultString split into a code."""

    def __init__(self, fault: xmlrpc.client.Fault):
        self.fault_code = fault.faultCode
        self.fault_string = fault.faultString or ""
        # IBSng faultString looks like "CODE|Human readable text"
        self.code = self.fault_string.split("|", 1)[0].strip()
        super().__init__(f"{self.code}: {self.fault_string}")

    @property
    def is_not_found(self) -> bool:
        return self.code in (
            "NORMAL_USERNAME_DOESNT_EXISTS",
            "USERID_DOESNT_EXISTS",
        )

    @property
    def is_no_deposit(self) -> bool:
        return self.code in (
            "NEGATIVE_DEPOSIT_NOT_ALLOWED",
            "NOT_ENOUGH_DEPOSIT",
            "DEPOSIT_NOT_ENOUGH",
        )


class IBSngClient:
    def __init__(self, host: str, port: int, admin: str, password: str,
                 timeout: float = 20.0):
        self.host = host
        self.port = int(port)
        self.admin = admin
        self._password = password
        self._proxy = xmlrpc.client.ServerProxy(
            f"http://{host}:{int(port)}/xmlrpc", allow_none=True)
        # xmlrpc.client has no per-call timeout; the socket default is set
        # by the transport at connection time. We keep the default and rely
        # on IBSng being local/fast.

    # -- low level ------------------------------------------------------
    def _auth(self) -> dict:
        return {"auth_name": self.admin, "auth_pass": self._password,
                "auth_type": "ADMIN"}

    def call(self, method: str, **params):
        fn = self._proxy
        for part in method.split("."):
            fn = getattr(fn, part)
        try:
            return fn({**self._auth(), **params})
        except xmlrpc.client.Fault as f:
            raise IBSngError(f) from f

    # -- users ----------------------------------------------------------
    def create_shell_user(self, group_name: str, credit: float,
                          comment: str = "amo-bridge") -> int:
        """addNewUsers: creates a user with no username/password yet."""
        ids = self.call(
            "user.addNewUsers", count=1, credit=float(credit),
            group_name=group_name, owner_name=self.admin,
            credit_comment=comment)
        if not ids:
            raise RuntimeError("addNewUsers returned no user id")
        return int(ids[0])

    def set_credentials(self, user_id: int, username: str, password: str):
        self.call(
            "user.updateUserAttrs", user_id=str(user_id),
            attrs={
                "normal_username": username,
                "normal_password": password,
                "normal_generate_password": False,
                "normal_generate_password_len": 8,
                "normal_save_usernames": False,
            },
            to_del_attrs=[])

    def change_group(self, user_id: int, group_name: str):
        """Move the user to another IBSng group: group_name is an
        updateUserAttrs attr on A1.24 (verified live 2026-12-10 with a
        throwaway user: Temp -> Temp2, no fault, user id and credentials
        untouched)."""
        self.call(
            "user.updateUserAttrs", user_id=str(user_id),
            attrs={"group_name": group_name},
            to_del_attrs=[])

    def set_password(self, user_id: int, username: str, password: str):
        # Same call as set_credentials: IBSng requires normal_username to
        # accompany normal_password in every update.
        self.set_credentials(user_id, username, password)

    def set_relative_expiry(self, user_id: int, days: int):
        """Expiry counts from the user's first login (IBSng rel_exp)."""
        self.call(
            "user.updateUserAttrs", user_id=str(user_id),
            attrs={"rel_exp_date": int(days), "rel_exp_date_unit": "Days"},
            to_del_attrs=[])

    def clear_relative_expiry(self, user_id: int):
        self.call(
            "user.updateUserAttrs", user_id=str(user_id),
            attrs={}, to_del_attrs=["rel_exp_date"])

    def reset_first_login(self, user_id: int):
        self.call(
            "user.updateUserAttrs", user_id=str(user_id),
            attrs={}, to_del_attrs=["first_login"])

    def lock(self, user_id: int, reason: str):
        self.call(
            "user.updateUserAttrs", user_id=str(user_id),
            attrs={"lock": reason}, to_del_attrs=[])

    def unlock(self, user_id: int):
        self.call(
            "user.updateUserAttrs", user_id=str(user_id),
            attrs={}, to_del_attrs=["lock"])

    def change_credit(self, user_id: int, delta: float,
                      comment: str = "amo-bridge"):
        """changeCredit applies a delta and consumes admin deposit."""
        self.call(
            "user.changeCredit", user_id=str(user_id),
            credit=float(delta), credit_comment=comment)

    def delete_user(self, user_id: int, comment: str = "amo-bridge"):
        self.call(
            "user.delUser", user_id=str(user_id), delete_comment=comment,
            del_connection_logs=False, del_audit_logs=False)

    def get_user_by_username(self, username: str) -> dict | None:
        try:
            info = self.call("user.getUserInfo", normal_username=username)
        except IBSngError as e:
            if e.is_not_found:
                return None
            raise
        return _parse_user_info(info)

    def get_user_password(self, username: str) -> str | None:
        """The user's current password as stored in IBSng, or None.

        Used only when adopting a pre-existing user, so the shop can
        deliver the credentials the customer already has. The value is
        never logged.
        """
        try:
            info = self.call("user.getUserInfo", normal_username=username)
        except IBSngError as e:
            if e.is_not_found:
                return None
            raise
        if not isinstance(info, dict) or not info:
            return None
        _uid, data = next(iter(info.items()))
        attrs = (data or {}).get("attrs", {}) or {}
        pw = attrs.get("normal_password")
        return str(pw) if pw else None

    def get_user_by_id(self, user_id: int) -> dict | None:
        try:
            info = self.call("user.getUserInfo", user_id=str(user_id))
        except IBSngError as e:
            if e.is_not_found:
                return None
            raise
        return _parse_user_info(info)

    # -- admin ----------------------------------------------------------
    def own_admin_info(self) -> dict:
        """Deposit etc. for the bridge admin itself (allowed without the
        SEE ADMIN INFO permission when asking about oneself)."""
        return self.call("admin.getAdminInfo", admin_username=self.admin)

    def ping(self) -> bool:
        """Cheap authenticated read: a user that cannot exist."""
        try:
            self.call("user.getUserInfo",
                      normal_username="___bridge_ping_no_such___")
            return True
        except IBSngError as e:
            # Any IBSng fault (e.g. user-not-found) means auth+server OK.
            return e.code not in ("ADMIN_USERNAME_INVALID",
                                  "ADMIN_PASSWORD_INVALID",
                                  "AUTHENTICATION_FAILED")


def _parse_user_info(info) -> dict | None:
    """getUserInfo returns {user_id: {attrs: {...}, basic_info: {...}}}."""
    if not isinstance(info, dict) or not info:
        return None
    user_id_str, data = next(iter(info.items()))
    if not isinstance(data, dict):
        return None
    attrs = data.get("attrs", {}) or {}
    basic = data.get("basic_info", {}) or {}
    lock = attrs.get("lock")
    return {
        "user_id": int(user_id_str),
        "username": attrs.get("normal_username"),
        "group_name": basic.get("group_name"),
        "credit": basic.get("credit"),
        "owner_name": basic.get("owner_name"),
        "creation_date": basic.get("creation_date"),
        "locked": bool(lock),
        "lock_reason": lock or None,
        "first_login": attrs.get("first_login"),
        "nearest_exp_date": attrs.get("nearest_exp_date"),
        "nearest_exp_date_epoch": attrs.get("nearest_exp_date_epoch"),
        "online": bool(data.get("online_status")),
        # NOTE: attrs may contain normal_password; it is deliberately not
        # copied here so it can never leak into logs or API responses.
    }
