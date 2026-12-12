"""AmoBot-facing REST API.

Auth: `Authorization: Bearer <api_token>` on every request.
Errors are JSON {"detail": "..."} with a matching HTTP status, which is
what the AmoBot custom-panel recipe matches on (404 user not found,
409 name taken, 403 insufficient panel credit).

Routes (base = the bridge address + /api):
  POST   /users                     create user
  GET    /users                     list users
  GET    /users/{username}          read user
  PUT    /users/{username}          update (cap / expiry / status / note / group)
  DELETE /users/{username}          delete user
  POST   /users/{username}/enable
  POST   /users/{username}/disable
  POST   /users/{username}/reset-usage
  POST   /users/{username}/reset-first-login  {expire_days?} clear
         first_login (term counts from next login; optional relative
         period set in the same act)
  POST   /users/{username}/rotate   set a fresh password ({{secret}})
  GET    /balance                   bridge admin deposit in IBSng
  GET    /collector/totals          bulk Cisco totals (usage-collector)
  GET    /collector/daily-all       bulk Cisco daily history (backfill)
  GET    /session-limits            per-group session limits (monitor only)
  PUT    /session-limits            {limits: {group: n}} and/or {all: n}
  GET    /groups                    allowed groups + registry in-use counts
  PUT    /groups                    {groups: [...]} replace allowed list
  POST   /users/adopt               adopt an existing IBSng user
  GET    /admin/users               registry list: search/filter/paginate
"""
from __future__ import annotations

import hmac

from .service import BridgeError, NotFound, Service


def _enabled_from(body: dict):
    if "enabled" in body:
        return bool(body["enabled"])
    if "status" in body:
        return str(body["status"]).lower() not in ("disabled", "off",
                                                   "false", "0")
    return None


class Api:
    def __init__(self, service: Service):
        self.svc = service

    def authorized(self, headers) -> bool:
        token = self.svc.cfg.data.get("api_token") or ""
        if not token:
            return False
        auth = headers.get("Authorization", "")
        given = auth[7:] if auth.lower().startswith("bearer ") else ""
        if not given:
            given = headers.get("X-Api-Token", "")
        return hmac.compare_digest(given, token)

    def handle(self, method: str, parts: list[str], body: dict,
               query: dict | None = None):
        """parts = path segments after /api. Returns (status, obj)."""
        try:
            return self._dispatch(method, parts, body or {}, query or {})
        except BridgeError as e:
            return e.status, {"detail": e.detail}
        except Exception as e:  # noqa: BLE001 - surface as 500 detail
            return 500, {"detail": f"internal error: {type(e).__name__}"}

    def _dispatch(self, method, parts, body, query=None):
        query = query or {}
        svc = self.svc
        if parts == ["health", "full"] and method == "GET":
            return 200, svc.health_full()
        if parts == ["collector", "totals"] and method == "GET":
            return 200, svc.collector_totals()
        if parts == ["collector", "daily-all"] and method == "GET":
            return 200, svc.collector_daily_all()
        if parts == ["balance"] and method == "GET":
            st = svc.status()
            if not st["ibsng_ok"]:
                return 503, {"detail": "ibsng unreachable"}
            return 200, {"deposit": "" if st["deposit"] is None
                         else str(st["deposit"])}
        if parts == ["session-limits"]:
            if method == "GET":
                return 200, svc.session_limits()
            if method == "PUT":
                return 200, svc.set_session_limits(
                    limits=body.get("limits") if "limits" in body else None,
                    apply_all=body.get("all") if "all" in body else None)
        if parts == ["groups"]:
            if method == "GET":
                return 200, svc.groups_info()
            if method == "PUT":
                return 200, svc.set_groups(body.get("groups"))
        if parts == ["admin", "users"] and method == "GET":
            return 200, svc.admin_users(
                search=str(query.get("search", "") or ""),
                group=str(query.get("group", "") or ""),
                status=str(query.get("status", "") or ""),
                source=str(query.get("source", "") or ""),
                page=query.get("page", 1),
                per_page=query.get("per_page", 50))
        if parts == ["users", "adopt"] and method == "POST":
            # Before the /users/{username} patterns below, and POST
            # only: a GET here would read as the username "adopt".
            view = svc.adopt_user(
                str(body.get("username", "") or ""),
                str(body.get("telegram_id", "") or ""))
            # Minimal answer, no password: the adopted user stays
            # invisible to the shop until an order claims the name.
            return 201, {
                "username": view.get("username", ""),
                "group_name": view.get("group_name", ""),
                "source": "adopted",
                "traffic_bytes": view.get("traffic_bytes", 0),
                "expire_unix": view.get("expire_unix", 0),
                "term_days": view.get("term_days", 0),
                "status": view.get("status", ""),
            }
        if parts == ["users"]:
            if method == "POST":
                enabled = _enabled_from(body)
                view = svc.create_user(
                    username=str(body.get("username", "") or ""),
                    password=str(body.get("password", "") or ""),
                    group_name=str(body.get("group_name", "") or ""),
                    traffic_bytes=int(body.get("traffic_bytes", 0) or 0),
                    expire_unix=int(body.get("expire_unix", 0) or 0),
                    expire_days=int(body.get("expire_days", 0) or 0),
                    telegram_id=str(body.get("telegram_id", "") or ""),
                    comment=str(body.get("comment", "") or ""),
                    enabled=True if enabled is None else enabled)
                return 201, view
            if method == "GET":
                views = []
                for rec in svc.store.list_users():
                    if rec.get("source") == "adopted":
                        # Unclaimed adopted users stay invisible to
                        # the shop (see the single-read note below).
                        continue
                    try:
                        views.append(svc.get_user_view(rec["username"]))
                    except NotFound:
                        continue
                return 200, {"users": views, "total": len(views)}
        if len(parts) >= 2 and parts[0] == "users":
            username = parts[1]
            if len(parts) == 2:
                if method == "GET":
                    rec = svc.store.get_user(username)
                    if rec is None:
                        # The registry is the shop's source of truth:
                        # an IBSng user the bridge does not manage is
                        # "not found" here, so a name check in the shop
                        # cannot mistake it for a managed service.
                        return 404, {"detail": "user not found"}
                    if rec.get("source") == "adopted":
                        # An adopted-but-unclaimed user must look
                        # "not taken" to the shop: AmoBot checks the
                        # requested name here before delivery and
                        # falls back to its generated pattern when the
                        # name exists. Hiding it lets the name through
                        # to create, where the claim path attaches the
                        # existing account instead of creating one.
                        return 404, {"detail": "user not found"}
                    return 200, svc.get_user_view(username)
                if method == "PUT":
                    view = svc.update_user(
                        username,
                        traffic_bytes=(int(body["traffic_bytes"])
                                       if "traffic_bytes" in body else None),
                        expire_unix=(int(body["expire_unix"])
                                     if "expire_unix" in body else None),
                        expire_days=(int(body["expire_days"])
                                     if "expire_days" in body else None),
                        enabled=_enabled_from(body),
                        comment=(str(body["comment"])
                                 if "comment" in body else None),
                        telegram_id=(str(body["telegram_id"])
                                     if "telegram_id" in body else None),
                        group_name=(str(body["group_name"])
                                    if "group_name" in body else None))
                    return 200, view
                if method == "DELETE":
                    svc.delete_user(username)
                    return 200, {"detail": "deleted"}
            if len(parts) == 3 and method == "GET":
                if parts[2] == "sessions":
                    return 200, svc.get_sessions(username)
                if parts[2] == "daily":
                    return 200, svc.get_daily(username)
            if len(parts) == 3 and method == "POST":
                action = parts[2]
                if action == "disconnect":
                    return 200, svc.disconnect_user(
                        username, body.get("session_id"))
                if action == "enable":
                    return 200, svc.set_enabled(username, True,
                                                source="shop")
                if action == "disable":
                    return 200, svc.set_enabled(username, False,
                                                source="shop")
                if action == "reset-usage":
                    return 200, svc.reset_usage(username)
                if action == "reset-first-login":
                    return 200, svc.reset_first_login(
                        username,
                        body.get("expire_days")
                        if "expire_days" in body else None)
                if action == "rotate":
                    return 200, svc.rotate_password(
                        username,
                        str(body.get("password", "") or ""))
        return 404, {"detail": "route not found"}
