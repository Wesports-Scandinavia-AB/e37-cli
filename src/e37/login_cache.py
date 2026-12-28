"""Opt-in macOS Keychain storage for one expiring E37 authentication cookie.

Every request sequence starts with an independent server-side shop session.
Only a successful interactive login can populate an enabled record.
"""

import http.cookiejar
import re
import secrets
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

from . import E37Error, admin, keychain

AUTH = ".E37ADMINAUTH"
MAX_AGE = 3600


def _scope(account):
    return [account["name"], account["baseUrl"], account["webshopId"], account["web"]["email"]]


def _valid(record):
    expiry = record.get("expires")
    value = record.get("auth")
    return (type(expiry) is int and time.time() < expiry <= time.time() + MAX_AGE
            and isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._~%+/=-]+", value) is not None)


def configure(name, action):
    if sys.platform != "darwin":
        raise E37Error("Login reuse requires macOS Keychain.")
    if not admin.NAME_RE.fullmatch(name):
        raise E37Error("Invalid account name.")
    if action == "disable":
        keychain.forget_login(name)
        return "Disabled. Local login removed."
    raw = keychain.get(name)
    if not raw:
        raise E37Error("No stored account with that name.")
    account = admin._checked(name, raw)
    if not (account["webshopId"] and account["web"] and account["web"]["password"]):
        raise E37Error("Configure a web login first.")
    record = keychain.login_record(name)
    if not record or record.get("scope") != _scope(account):
        if action != "enable":
            return "Disabled."
        record = None
    if record is None or action == "clear" or ("auth" in record and not _valid(record)):
        record = {"scope": _scope(account), "generation": secrets.token_hex(16)}
        keychain.put_login(name, record)
    if not _valid(record):
        return "Enabled. No cached login."
    expiry = datetime.fromtimestamp(record["expires"], timezone.utc)
    return f"Enabled. Cached until {expiry:%Y-%m-%d %H:%M:%S} UTC, subject to server validation."


def for_account(account):
    if (sys.platform != "darwin" or not account.get("_stored")
            or not admin.NAME_RE.fullmatch(account["name"])
            or not re.fullmatch(r"https://admin[0-9]\.e37\.se/api", account["baseUrl"])):
        return None
    record = keychain.login_record(account["name"])
    if record and record.get("scope") == _scope(account) and record.get("generation"):
        return LoginCache(record)
    return None


class LoginCache:
    def __init__(self, record):
        self.record = record
        self.name, base, _, _ = record["scope"]
        self.host = urlsplit(base).hostname

    def _replace(self, **values):
        # An account edit, clear or disable while MFA was open takes precedence.
        if keychain.login_record(self.name) == self.record:
            updated = {k: self.record[k] for k in ("scope", "generation")}
            updated.update(values)
            keychain.put_login(self.name, updated)
            self.record = updated

    def clear(self):
        self._replace()

    def restore(self, jar):
        if not _valid(self.record):
            if "auth" in self.record:
                self.clear()
            return False
        jar.set_cookie(http.cookiejar.Cookie(
            version=0, name=AUTH, value=self.record["auth"], port=None, port_specified=False,
            domain=self.host, domain_specified=False, domain_initial_dot=False,
            path="/", path_specified=True, secure=True, expires=self.record["expires"],
            discard=False, comment=None, comment_url=None, rest={"HttpOnly": None}))
        return True

    def save(self, jar):
        for cookie in jar:
            if (cookie.name != AUTH or cookie.domain != self.host or cookie.domain_specified
                    or cookie.path != "/" or cookie.discard or not cookie.expires):
                continue
            values = {"auth": cookie.value, "expires": min(cookie.expires, int(time.time()) + MAX_AGE)}
            if _valid(values):
                self._replace(**values)
                return
