"""Username / password pattern engine.

A pattern is literal text with tokens:
  {random:N}   N random chars from [a-z0-9]
  {alpha:N}    N random lowercase letters
  {digits:N}   N random digits
  {chars:N}    N random chars from [a-zA-Z0-9]  (password friendly)
  {telegram_id}  the customer's Telegram id (empty when unknown)
  {counter} / {counter:6}  a per-bridge increasing number, zero padded
  {date}       today as YYMMDD

Examples: "u{random:9}", "pc_{digits:6}", "{telegram_id}_{random:4}"
"""
from __future__ import annotations

import datetime
import re
import secrets
import string

_TOKEN_RE = re.compile(r"\{([a-z_]+)(?::(\d+))?\}")
_LOWER_ALNUM = string.ascii_lowercase + string.digits
_ALNUM = string.ascii_letters + string.digits


def _rand(alphabet: str, n: int) -> str:
    return "".join(secrets.choice(alphabet) for _ in range(max(0, n)))


def render(pattern: str, *, telegram_id: str = "", counter: int = 0) -> str:
    def repl(m: re.Match) -> str:
        name, arg = m.group(1), m.group(2)
        n = int(arg) if arg else 0
        if name == "random":
            return _rand(_LOWER_ALNUM, n or 8)
        if name == "alpha":
            return _rand(string.ascii_lowercase, n or 6)
        if name == "digits":
            return _rand(string.digits, n or 6)
        if name == "chars":
            return _rand(_ALNUM, n or 10)
        if name == "telegram_id":
            return str(telegram_id or "")
        if name == "counter":
            return str(counter).zfill(n) if n else str(counter)
        if name == "date":
            return datetime.date.today().strftime("%y%m%d")
        return m.group(0)  # unknown token: leave as-is

    return _TOKEN_RE.sub(repl, pattern or "")


_USERNAME_OK = re.compile(r"^[A-Za-z0-9_.\-]+$")


def valid_username(name: str) -> bool:
    return bool(name) and len(name) <= 64 and bool(_USERNAME_OK.match(name))
