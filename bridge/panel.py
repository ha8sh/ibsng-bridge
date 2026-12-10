"""Bridge web admin panel (Persian, RTL, server-rendered, stdlib only).

Lets the operator see and change everything: IBSng connection, groups,
username/password patterns, the s3 agent, the AmoBot API token, managed
users (with live usage), and the operation log.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import time
import urllib.parse

from .config import new_token
from .service import BridgeError, Service

CSS = """
* { box-sizing: border-box; }
body { font-family: Tahoma, Vazirmatn, sans-serif; background: #0f172a;
       color: #e2e8f0; margin: 0; }
a { color: #38bdf8; text-decoration: none; }
header { background: #1e293b; padding: 12px 20px; display: flex;
         gap: 18px; align-items: center; flex-wrap: wrap; }
header .brand { font-weight: bold; font-size: 18px; color: #f8fafc; }
header nav a { margin-inline-start: 14px; }
main { max-width: 1080px; margin: 24px auto; padding: 0 16px; }
.card { background: #1e293b; border: 1px solid #334155; border-radius: 10px;
        padding: 16px 20px; margin-bottom: 18px; }
h1 { font-size: 20px; } h2 { font-size: 16px; color: #bae6fd; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { border-bottom: 1px solid #334155; padding: 7px 8px;
         text-align: right; }
th { color: #94a3b8; }
input, select, textarea { background: #0f172a; color: #e2e8f0;
  border: 1px solid #475569; border-radius: 6px; padding: 7px 9px;
  font-family: inherit; width: 100%; }
label { display: block; margin: 10px 0 4px; color: #cbd5e1;
        font-size: 13px; }
button, .btn { background: #0284c7; color: #fff; border: 0;
  border-radius: 6px; padding: 7px 14px; cursor: pointer;
  font-family: inherit; font-size: 13px; }
button.danger { background: #b91c1c; }
button.gray { background: #475569; }
.ok { color: #4ade80; } .bad { color: #f87171; } .muted { color: #94a3b8; }
.grid { display: grid; grid-template-columns: repeat(auto-fit,
        minmax(220px, 1fr)); gap: 14px; }
.stat { font-size: 22px; font-weight: bold; }
.flash { background: #14532d; border: 1px solid #22c55e; color: #bbf7d0;
         padding: 9px 14px; border-radius: 8px; margin-bottom: 14px; }
.flash.err { background: #450a0a; border-color: #ef4444; color: #fecaca; }
.ltr { direction: ltr; unicode-bidi: embed; font-family: monospace; }
form.inline { display: inline; }
form.inline button { padding: 3px 9px; font-size: 12px; }
.center { max-width: 420px; margin: 60px auto; }
"""


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


def fmt_bytes(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if n == int(n) else f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def fmt_ts(ts) -> str:
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return "-"
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


class Panel:
    def __init__(self, service: Service):
        self.svc = service

    # -- session ---------------------------------------------------------
    def _secret(self) -> str:
        return self.svc.cfg.data["panel"].get("session_secret") or "unset"

    def make_session(self) -> str:
        ts = str(int(time.time()))
        sig = hmac.new(self._secret().encode(), ts.encode(),
                       hashlib.sha256).hexdigest()
        return base64.urlsafe_b64encode(f"{ts}.{sig}".encode()).decode()

    def valid_session(self, cookie_value: str) -> bool:
        try:
            raw = base64.urlsafe_b64decode(cookie_value.encode()).decode()
            ts, sig = raw.split(".", 1)
            if int(time.time()) - int(ts) > 7 * 86400:
                return False
            expect = hmac.new(self._secret().encode(), ts.encode(),
                              hashlib.sha256).hexdigest()
            return hmac.compare_digest(sig, expect)
        except Exception:
            return False

    def csrf(self, session: str) -> str:
        return hmac.new(self._secret().encode(),
                        ("csrf:" + session).encode(),
                        hashlib.sha256).hexdigest()[:32]

    # -- rendering ---------------------------------------------------------
    def page(self, title: str, body: str, session: str = "") -> str:
        nav = ""
        if session:
            nav = ("<nav>"
                   "<a href='/panel/'>داشبورد</a>"
                   "<a href='/panel/users'>کاربرها</a>"
                   "<a href='/panel/create'>ساخت کاربر</a>"
                   "<a href='/panel/adopt'>اتصال یوزر موجود</a>"
                   "<a href='/panel/settings'>تنظیمات</a>"
                   "<a href='/panel/logs'>لاگ عملیات</a>"
                   "<a href='/panel/logout'>خروج</a>"
                   "</nav>")
        return (f"<!DOCTYPE html><html lang='fa' dir='rtl'><head>"
                f"<meta charset='utf-8'>"
                f"<meta name='viewport' content='width=device-width,"
                f" initial-scale=1'><title>{esc(title)}</title>"
                f"<style>{CSS}</style></head><body>"
                f"<header><span class='brand'>🌉 بریج IBSng</span>{nav}"
                f"</header><main>{body}</main></body></html>")

    # -- routing -------------------------------------------------------------
    def handle(self, method: str, parts: list[str], query: dict,
               form: dict, cookies: dict):
        """Returns (status, html, extra_headers)."""
        cfg = self.svc.cfg
        session = cookies.get("bridge_session", "")
        authed = self.valid_session(session)

        if parts == ["login"]:
            if method == "GET":
                return 200, self._login_page(), {}
            if method == "POST":
                password = form.get("password", "")
                if not cfg.panel_password_set:
                    if len(password) < 6:
                        return 200, self._login_page(
                            "رمز باید دست‌کم ۶ حرف باشد."), {}
                    cfg.set_panel_password(password)
                    cfg.save()
                    self.svc.invalidate_clients()
                elif not cfg.check_panel_password(password):
                    return 200, self._login_page("رمز اشتباه است."), {}
                new_session = self.make_session()
                return 302, "", {
                    "Location": "/panel/",
                    "Set-Cookie": f"bridge_session={new_session}; "
                                  "Path=/; HttpOnly; SameSite=Lax"}
        if parts == ["logout"]:
            return 302, "", {
                "Location": "/panel/login",
                "Set-Cookie": "bridge_session=; Path=/; Max-Age=0"}
        if not authed:
            return 302, "", {"Location": "/panel/login"}
        if form and form.get("_csrf") != self.csrf(session):
            return 403, self.page("خطا", "<div class='card'>توکن فرم "
                                  "نامعتبر است.</div>", session), {}

        try:
            if parts in ([], [""]):
                return 200, self._dashboard(session), {}
            if parts == ["users"]:
                return 200, self._users(session), {}
            if parts == ["create"]:
                if method == "GET":
                    return 200, self._create_page(session), {}
                return self._do_create(session, form)
            if parts == ["adopt"]:
                if method == "GET":
                    return 200, self._adopt_page(session), {}
                return self._do_adopt(session, form)
            if parts == ["settings"]:
                if method == "GET":
                    return 200, self._settings_page(session), {}
                return self._do_settings(session, form)
            if parts == ["logs"]:
                return 200, self._logs(session), {}
            if len(parts) == 3 and parts[0] == "users" and method == "POST":
                return self._user_action(session, parts[1], parts[2], form)
        except BridgeError as e:
            return 200, self.page(
                "خطا", f"<div class='card'><p class='bad'>{esc(e.detail)}"
                        f"</p><p><a href='/panel/users'>بازگشت</a></p>"
                        f"</div>", session), {}
        return 404, self.page("پیدا نشد", "<div class='card'>صفحه پیدا "
                              "نشد.</div>", session), {}

    # -- pages -------------------------------------------------------------
    def _login_page(self, error: str = "") -> str:
        setup = not self.svc.cfg.panel_password_set
        title = "تنظیم رمز پنل" if setup else "ورود به پنل بریج"
        hint = ("برای اولین بار، یک رمز برای پنل بریج انتخاب کنید."
                if setup else "رمز پنل را وارد کنید.")
        err = f"<p class='bad'>{esc(error)}</p>" if error else ""
        body = (f"<div class='center card'><h1>{title}</h1><p>{hint}</p>"
                f"{err}<form method='post' action='/panel/login'>"
                f"<label>رمز عبور</label>"
                f"<input type='password' name='password' required>"
                f"<p><button type='submit'>"
                f"{'تنظیم و ورود' if setup else 'ورود'}</button></p>"
                f"</form></div>")
        return self.page(title, body)

    def _dashboard(self, session: str) -> str:
        st = self.svc.status()
        ibs = ("<span class='ok'>متصل</span>" if st["ibsng_ok"]
               else "<span class='bad'>قطع</span>")
        agent = ("<span class='ok'>متصل</span>" if st["agent_ok"]
                 else ("<span class='muted'>تنظیم نشده</span>"
                       if not st["agent_configured"]
                       else "<span class='bad'>قطع</span>"))
        events = self.svc.store.recent_events(8)
        rows = "".join(
            f"<tr><td>{fmt_ts(e['ts'])}</td><td>{esc(e['kind'])}</td>"
            f"<td class='ltr'>{esc(e['username'])}</td>"
            f"<td>{esc(e['detail'])}</td></tr>" for e in events)
        body = f"""
<div class='grid'>
  <div class='card'><h2>IBSng</h2><div class='stat'>{ibs}</div>
    <p class='muted'>ادمین: <span class='ltr'>{esc(st['ibsng_admin'])}</span>
    · دپوزیت: {esc(st['deposit'])}</p></div>
  <div class='card'><h2>ایجنت مصرف s3</h2><div class='stat'>{agent}</div>
    <p class='muted'>مصرف و سقف‌ها از ایجنت خوانده می‌شود.</p></div>
  <div class='card'><h2>کاربرهای بریج</h2><div class='stat'>{st['users']}</div>
    <p class='muted'><a href='/panel/users'>مدیریت کاربرها</a></p></div>
</div>
<div class='card'><h2>آخرین رویدادها</h2>
<table><tr><th>زمان</th><th>رویداد</th><th>کاربر</th><th>جزئیات</th></tr>
{rows or "<tr><td colspan='4' class='muted'>هنوز رویدادی نیست.</td></tr>"}
</table></div>"""
        return self.page("داشبورد بریج", body, session)

    # -- users -------------------------------------------------------------
    def _users(self, session: str) -> str:
        usage = {}
        all_usage = self.svc.agent().get_all_usage()
        if all_usage:
            usage = all_usage.get("users", {})
        csrf = self.csrf(session)
        rows = ""
        for rec in self.svc.store.list_users():
            name = rec["username"]
            info = None
            try:
                info = self.svc.ibsng().get_user_by_username(name)
            except Exception:
                info = None
            used = usage.get(name, {}).get("used_bytes")
            locked = bool(info and info["locked"])
            status = ("<span class='bad'>قفل</span>" if locked
                      else "<span class='ok'>فعال</span>")
            uinfo = usage.get(name, {})
            if uinfo.get("online"):
                sess = int(uinfo.get("sessions") or 0)
                status += " · <span class='ok'>آنلاین</span>"
                if sess > 1:
                    status += f" ({sess} سشن)"
            src = {"quota": " (سقف حجم)", "shop": " (فروشگاه)",
                   "panel": " (پنل)"}.get(rec.get("lock_source", ""), "")

            def btn(action, label, cls=""):
                return (f"<form class='inline' method='post' "
                        f"action='/panel/users/{urllib.parse.quote(name)}"
                        f"/{action}'><input type='hidden' name='_csrf' "
                        f"value='{csrf}'><button class='{cls}' "
                        f"type='submit'>{label}</button></form>")

            actions = (btn("unlock", "بازکردن") if locked
                       else btn("lock", "قفل"))
            actions += btn("reset-usage", "صفر مصرف")
            actions += btn("rotate", "رمز تازه")
            actions += btn("delete", "حذف", "danger")
            rows += (
                f"<tr><td class='ltr'>{esc(name)}</td>"
                f"<td class='ltr'>{esc(rec.get('password', ''))}</td>"
                f"<td>{esc(rec.get('group_name', ''))}</td>"
                f"<td>{fmt_bytes(rec.get('cap_bytes', 0)) if rec.get('cap_bytes') else 'نامحدود'}</td>"
                f"<td>{fmt_bytes(used) if used is not None else '<span class=muted>؟</span>'}</td>"
                f"<td>{fmt_ts(rec.get('expire_unix', 0)) if rec.get('expire_unix') else 'بدون پایان'}</td>"
                f"<td>{status}{src}</td><td>{actions}</td></tr>")
        online_line = ""
        if all_usage and all_usage.get("online_known"):
            online_line = (
                f"<p class='muted'>آنلاین‌ها: "
                f"{all_usage.get('online_users', 0)} کاربر، "
                f"{all_usage.get('online_sessions', 0)} سشن</p>")
        body = f"""
<div class='card'><h2>کاربرهای ساخته‌شده با بریج</h2>
{online_line}
<table><tr><th>نام کاربری</th><th>رمز</th><th>گروه</th><th>سقف</th>
<th>مصرف</th><th>پایان</th><th>وضعیت</th><th>عملیات</th></tr>
{rows or "<tr><td colspan='8' class='muted'>هنوز کاربری نیست.</td></tr>"}
</table></div>"""
        return self.page("کاربرها", body, session)

    def _user_action(self, session, username, action, form):
        username = urllib.parse.unquote(username)
        if action == "lock":
            self.svc.set_enabled(username, False, source="panel")
        elif action == "unlock":
            self.svc.set_enabled(username, True, source="panel")
        elif action == "delete":
            self.svc.delete_user(username)
        elif action == "reset-usage":
            self.svc.reset_usage(username)
        elif action == "rotate":
            self.svc.rotate_password(username)
        else:
            raise BridgeError("عملیات ناشناخته")
        return 302, "", {"Location": "/panel/users"}

    # -- create -------------------------------------------------------------
    def _create_page(self, session: str, error: str = "") -> str:
        cfg = self.svc.cfg.data
        groups = cfg.get("groups") or [cfg["ibsng"]["default_group"]]
        opts = "".join(f"<option value='{esc(g)}'>{esc(g)}</option>"
                       for g in groups if g)
        err = f"<div class='flash err'>{esc(error)}</div>" if error else ""
        body = f"""
{err}
<div class='card'><h2>ساخت کاربر تازه در IBSng</h2>
<form method='post' action='/panel/create'>
<input type='hidden' name='_csrf' value='{self.csrf(session)}'>
<label>گروه IBSng</label><select name='group_name'>{opts}</select>
<label>نام کاربری (خالی = ساخت با الگو)</label>
<input name='username' class='ltr' placeholder="{esc(cfg['patterns']['username'])}">
<label>رمز (خالی = ساخت با الگو)</label>
<input name='password' class='ltr' placeholder="{esc(cfg['patterns']['password'])}">
<label>سقف حجم (گیگابایت — ۰ = نامحدود)</label>
<input name='traffic_gb' type='number' step='0.1' min='0' value='0'>
<label>مدت (روز — ۰ = بدون پایان)</label>
<input name='days' type='number' min='0' value='30'>
<p><button type='submit'>ساخت کاربر</button></p>
</form></div>"""
        return self.page("ساخت کاربر", body, session)

    def _do_create(self, session, form):
        try:
            gb = float(form.get("traffic_gb", 0) or 0)
            view = self.svc.create_user(
                username=form.get("username", "").strip(),
                password=form.get("password", "").strip(),
                group_name=form.get("group_name", ""),
                traffic_bytes=int(gb * 1024 ** 3),
                expire_days=int(form.get("days", 0) or 0),
                comment="created from bridge panel")
        except BridgeError as e:
            return 200, self._create_page(session, e.detail), {}
        except ValueError:
            return 200, self._create_page(session, "عددها نامعتبرند."), {}
        return 302, "", {"Location": "/panel/users"}

    def _adopt_page(self, session: str, error: str = "") -> str:
        err = f"<div class='flash err'>{esc(error)}</div>" if error else ""
        body = f"""
{err}
<div class='card'><h2>اتصال یوزر موجود IBSng به بات</h2>
<p class='muted'>یوزری که قبلاً دستی در IBSng ساخته شده را اینجا ثبت
کنید؛ هیچ تغییری در IBSng داده نمی‌شود (رمز، انقضا، سقف و مصرف فعلی
حفظ می‌شود). بعد در پنل AmoBot برای همان مشتری یک سفارش دستی با همان
نام کاربری ثبت کنید تا سرویس به حساب بات او وصل شود. اگر آی‌دی عددی
تلگرام مشتری را وارد کنید، اتصال فقط برای همان مشتری انجام می‌شود.</p>
<form method='post' action='/panel/adopt'>
<input type='hidden' name='_csrf' value='{self.csrf(session)}'>
<label>نام کاربری موجود در IBSng</label>
<input name='username' class='ltr' required>
<label>آی‌دی عددی تلگرام مشتری (اختیاری)</label>
<input name='telegram_id' class='ltr' placeholder="38005121">
<p><button type='submit'>ثبت اتصال</button></p>
</form></div>"""
        return self.page("اتصال یوزر موجود", body, session)

    def _do_adopt(self, session, form):
        try:
            self.svc.adopt_user(
                form.get("username", ""),
                telegram_id=form.get("telegram_id", "").strip())
        except BridgeError as e:
            return 200, self._adopt_page(session, e.detail), {}
        return 302, "", {"Location": "/panel/users"}

    # -- settings -------------------------------------------------------------
    def _settings_page(self, session: str, saved: bool = False) -> str:
        cfg = self.svc.cfg.data
        ibs, ag, pat, wat = (cfg["ibsng"], cfg["agent"], cfg["patterns"],
                             cfg["watcher"])
        flash = ("<div class='flash'>تنظیمات ذخیره شد.</div>"
                 if saved else "")
        groups_text = "\n".join(cfg.get("groups") or [])
        limits = cfg.get("session_limits") or {}
        sl_rows = "".join(
            f"<tr><td class='ltr'>{esc(g)}</td>"
            f"<td><input type='hidden' name='slg_{i}' value='{esc(g)}'>"
            f"<input name='sl_{i}' type='number' min='0' class='ltr' "
            f"value='{esc(limits.get(g, ''))}' "
            f"placeholder='بدون محدودیت'></td></tr>"
            for i, g in enumerate(cfg.get("groups") or []))
        body = f"""
{flash}
<form method='post' action='/panel/settings'>
<input type='hidden' name='_csrf' value='{self.csrf(session)}'>
<div class='card'><h2>اتصال IBSng</h2>
<label>هاست</label><input name='ibs_host' class='ltr' value='{esc(ibs['host'])}'>
<label>پورت XML-RPC</label><input name='ibs_port' class='ltr' value='{esc(ibs['port'])}'>
<label>ادمین بریج</label><input name='ibs_admin' class='ltr' value='{esc(ibs['admin'])}'>
<label>رمز ادمین (خالی = بدون تغییر)</label><input name='ibs_password' type='password' class='ltr' placeholder='••••••'>
<label>گروه پیش‌فرض</label><input name='ibs_default_group' class='ltr' value='{esc(ibs['default_group'])}'>
<label>کردیت پیش‌فرض ساخت یوزر (دست‌کم ۱)</label><input name='ibs_default_credit' class='ltr' value='{esc(ibs['default_credit'])}'>
<label>گروه‌های مجاز (هر خط یک گروه)</label><textarea name='groups' rows='4' class='ltr'>{esc(groups_text)}</textarea>
</div>
<div class='card'><h2>الگوی نام کاربری و رمز</h2>
<p class='muted'>توکن‌ها: <span class='ltr'>{{random:N}} {{alpha:N}} {{digits:N}} {{chars:N}} {{telegram_id}} {{counter:N}} {{date}}</span></p>
<label>الگوی نام کاربری</label><input name='pat_username' class='ltr' value='{esc(pat['username'])}'>
<label>الگوی رمز</label><input name='pat_password' class='ltr' value='{esc(pat['password'])}'>
</div>
<div class='card'><h2>ایجنت مصرف s3</h2>
<label>آدرس ایجنت (خالی = بدون ایجنت)</label><input name='agent_url' class='ltr' value='{esc(ag['url'])}' placeholder='http://host:18091'>
<label>توکن ایجنت (خالی = بدون تغییر)</label><input name='agent_token' type='password' class='ltr' placeholder='••••••'>
</div>
<div class='card'><h2>واچر سقف حجم</h2>
<label>فاصله بررسی (ثانیه)</label><input name='watcher_interval' class='ltr' value='{esc(wat['interval_seconds'])}'>
<label><input type='checkbox' name='watcher_enabled' style='width:auto' {'checked' if wat.get('enabled', True) else ''}> واچر فعال باشد (قفل خودکار با رد شدن سقف)</label>
</div>
<div class='card'><h2>محدودیت سشن هم‌زمان (فقط پایش و هشدار)</h2>
<p class='muted'>برای هر گروه، حداکثر تعداد اتصال هم‌زمان هر کاربر را
تعیین کنید. این قابلیت فقط پایش می‌کند: اگر کاربری از حد رد شود، یک
رویداد و هشدار ادمین ثبت می‌شود و هیچ‌وقت کاربر قفل یا قطع نمی‌شود.
خالی یا ۰ یعنی بدون محدودیت. تغییرات از بررسی بعدی واچر (چند دقیقه)
بدون نیاز به ری‌استارت اعمال می‌شود.</p>
<label>یک عدد برای همه‌ی گروه‌ها (خالی = هر گروه جدا؛ ۰ = حذف همه‌ی محدودیت‌ها)</label>
<input name='sl_all' type='number' min='0' class='ltr' placeholder='مثلاً 3'>
<table><tr><th>گروه</th><th>حداکثر سشن هم‌زمان</th></tr>
{sl_rows or "<tr><td colspan='2' class='muted'>گروهی تعریف نشده است.</td></tr>"}
</table></div>
<div class='card'><h2>توکن API برای AmoBot</h2>
<label>توکن فعلی</label><input class='ltr' readonly value='{esc(cfg.get('api_token', ''))}'>
<label><input type='checkbox' name='regen_token' style='width:auto'> توکن تازه بساز (توکن قبلی باطل می‌شود و باید در AmoBot به‌روز شود)</label>
</div>
<div class='card'><h2>رمز پنل</h2>
<label>رمز تازه پنل (خالی = بدون تغییر)</label><input name='panel_password' type='password' class='ltr'>
</div>
<p><button type='submit'>ذخیره تنظیمات</button></p>
</form>"""
        return self.page("تنظیمات", body, session)

    def _do_settings(self, session, form):
        cfg = self.svc.cfg
        d = cfg.data
        d["ibsng"]["host"] = form.get("ibs_host", "").strip() or d["ibsng"]["host"]
        try:
            d["ibsng"]["port"] = int(form.get("ibs_port", "") or d["ibsng"]["port"])
        except ValueError:
            pass
        d["ibsng"]["admin"] = form.get("ibs_admin", "").strip() or d["ibsng"]["admin"]
        if form.get("ibs_password"):
            d["ibsng"]["password"] = form["ibs_password"]
        d["ibsng"]["default_group"] = form.get("ibs_default_group", "").strip()
        try:
            d["ibsng"]["default_credit"] = max(
                1, float(form.get("ibs_default_credit", 1) or 1))
        except ValueError:
            pass
        d["groups"] = [g.strip() for g in
                       form.get("groups", "").splitlines() if g.strip()]
        # Session limits (monitor/alert only): pairs slg_<i>/sl_<i> from
        # the settings form; a filled sl_all applies one number to every
        # group (0 clears all limits). Only limits >= 1 are stored;
        # the watcher reads cfg each tick, so this applies live.
        limits = {}
        all_raw = form.get("sl_all", "").strip()
        all_val = None
        if all_raw:
            try:
                all_val = int(all_raw)
            except ValueError:
                all_val = None
        i = 0
        while f"slg_{i}" in form:
            gname = form[f"slg_{i}"].strip()
            raw = all_raw if all_val is not None else form.get(f"sl_{i}", "")
            try:
                val = int(str(raw).strip() or 0)
            except ValueError:
                val = 0
            if gname and val >= 1:
                limits[gname] = val
            i += 1
        if d["groups"]:
            limits = {g: v for g, v in limits.items() if g in d["groups"]}
        d["session_limits"] = limits
        d["patterns"]["username"] = form.get("pat_username", "").strip() \
            or d["patterns"]["username"]
        d["patterns"]["password"] = form.get("pat_password", "").strip() \
            or d["patterns"]["password"]
        d["agent"]["url"] = form.get("agent_url", "").strip()
        if form.get("agent_token"):
            d["agent"]["token"] = form["agent_token"]
        try:
            d["watcher"]["interval_seconds"] = max(
                30, int(form.get("watcher_interval", 300) or 300))
        except ValueError:
            pass
        d["watcher"]["enabled"] = bool(form.get("watcher_enabled"))
        if form.get("regen_token"):
            d["api_token"] = new_token()
        if form.get("panel_password"):
            cfg.set_panel_password(form["panel_password"])
        cfg.save()
        self.svc.invalidate_clients()
        self.svc.store.log("settings", "", "panel settings updated")
        self.svc.store.log("settings", "",
                           f"session_limits={d['session_limits']}")
        return 200, self._settings_page(session, saved=True), {}

    # -- logs -------------------------------------------------------------
    def _logs(self, session: str) -> str:
        rows = "".join(
            f"<tr><td>{fmt_ts(e['ts'])}</td><td>{esc(e['kind'])}</td>"
            f"<td class='ltr'>{esc(e['username'])}</td>"
            f"<td>{esc(e['detail'])}</td></tr>"
            for e in self.svc.store.recent_events(200))
        body = f"""
<div class='card'><h2>لاگ عملیات بریج</h2>
<table><tr><th>زمان</th><th>رویداد</th><th>کاربر</th><th>جزئیات</th></tr>
{rows or "<tr><td colspan='4' class='muted'>هنوز رویدادی نیست.</td></tr>"}
</table></div>"""
        return self.page("لاگ عملیات", body, session)
