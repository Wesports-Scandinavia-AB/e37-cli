import http.cookiejar
import subprocess
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request

from e37 import E37Error, keychain, login_cache, web

ACCOUNT = {"name": "test", "webshopId": "shop", "baseUrl": "https://admin3.e37.se/api",
           "_stored": True, "web": {"email": "test@example.org", "password": "secret"}}
HOME = ("https://admin3.e37.se/", '<input id="btnLogOut">')
LOGIN = ("https://admin3.e37.se/login", '<input name="tbPassword">')


def cookie(name=login_cache.AUTH, **overrides):
    fields = dict(version=0, name=name, value="test-ticket", port=None, port_specified=False,
                  domain="admin3.e37.se", domain_specified=False, domain_initial_dot=False,
                  path="/", path_specified=True, secure=False, expires=int(time.time()) + 900,
                  discard=False, comment=None, comment_url=None, rest={})
    return http.cookiejar.Cookie(**dict(fields, **overrides))


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.records = {}
        for p in (patch.object(login_cache.sys, "platform", "darwin"),
                  patch.object(keychain, "get", return_value=ACCOUNT),
                  patch.object(keychain, "login_record", side_effect=self.records.get),
                  patch.object(keychain, "put_login", side_effect=self.records.__setitem__),
                  patch.object(keychain, "forget_login", side_effect=lambda k: self.records.pop(k, None))):
            p.start()
            self.addCleanup(p.stop)

    def enable(self):
        login_cache.configure("test", "enable")
        return login_cache.for_account(ACCOUNT)

    def seed(self):
        cache = self.enable()
        cache.save([cookie(), cookie(".E37ADMINSESSION", value="shop-state"),
                    cookie("TritonAdminLogin", value="remember")])
        return cache

    def test_opt_in_and_identity(self):
        self.assertIsNone(login_cache.for_account(ACCOUNT))
        self.seed()
        for fields in ({"name": "other"}, {"webshopId": "other"}, {"_stored": False},
                       {"baseUrl": "https://admin2.e37.se/api"},
                       {"web": {"email": "other@example.org"}}):
            self.assertIsNone(login_cache.for_account(dict(ACCOUNT, **fields)))
        with patch.object(login_cache.sys, "platform", "linux"):
            self.assertIsNone(login_cache.for_account(ACCOUNT))

    def test_only_auth_saved_with_bounded_lifetime(self):
        cache = self.seed()
        self.assertEqual(set(cache.record), {"generation", "scope", "auth", "expires"})
        self.assertEqual(cache.record["auth"], "test-ticket")
        self.assertNotIn("test-ticket", login_cache.configure("test", "status"))
        cache.save([cookie(expires=int(time.time()) + 86400)])
        self.assertLessEqual(cache.record["expires"], time.time() + 3600)

    def test_reject_unsuitable_cookies(self):
        cache = self.enable()
        for kwargs in ({"domain": "admin2.e37.se"}, {"domain_specified": True},
                       {"path": "/other"}, {"expires": None}, {"expires": 1},
                       {"value": "bad\nvalue"}, {"discard": True}):
            cache.save([cookie(**kwargs)])
            self.assertNotIn("auth", cache.record)

    def test_resume_is_read_only_and_isolates_shop_sessions(self):
        self.seed()
        with patch.object(web.Session, "_page", return_value=HOME) as page:
            a = web.Session(ACCOUNT)
            b = web.Session(ACCOUNT)
        self.assertEqual([c.args for c in page.call_args_list], [(HOME[0],), (HOME[0],)])
        a._jar.set_cookie(cookie(".E37ADMINSESSION"))
        self.assertEqual([c.name for c in b._jar], [login_cache.AUTH])
        for host in ("http://admin3.e37.se/", "https://admin2.e37.se/", "https://x.admin3.e37.se/"):
            req = Request(host)
            b._jar.add_cookie_header(req)
            self.assertIsNone(req.get_header("Cookie"))

    def test_expired_is_removed_before_login(self):
        self.seed()
        self.records["test"]["expires"] = int(time.time()) - 1
        with patch.object(web.Session, "_login") as login:
            session = web.Session(ACCOUNT)
        login.assert_called_once()
        self.assertFalse(list(session._jar))
        self.assertNotIn("auth", self.records["test"])

    def test_rejected_login_falls_back_to_normal_mfa_and_saves_new_auth(self):
        self.seed()
        prompt = Mock(return_value="012345")
        pages = iter([LOGIN, LOGIN, (HOME[0], '<input name="tbVerifyCode">'), HOME])

        def response(session, path, data=None):
            page = next(pages)
            if data and "tbVerifyCode" in data:
                self.assertFalse(list(session._jar))
                session._jar.set_cookie(cookie(value="new-ticket"))
            return page

        with patch.object(web.Session, "_page", response):
            web.Session(ACCOUNT, mfa_prompt=prompt)
        prompt.assert_called_once()
        self.assertEqual(self.records["test"]["auth"], "new-ticket")

    def test_401_starts_fresh_login_but_403_and_429_do_not(self):
        for code in (401, 403, 429):
            self.seed()
            with self.subTest(code=code), patch.object(web.Session, "_login") as login, patch(
                    "urllib.request.OpenerDirector.open",
                    side_effect=HTTPError(HOME[0], code, "error", {}, None)):
                if code == 401:
                    web.Session(ACCOUNT)
                    login.assert_called_once()
                    self.assertNotIn("auth", self.records["test"])
                else:
                    with self.assertRaises(E37Error):
                        web.Session(ACCOUNT)
                    login.assert_not_called()
                    self.assertIn("auth", self.records["test"])

    def test_unexpected_page_does_not_submit_login(self):
        self.seed()
        for result in ((HOME[0], "maintenance"), ("https://example.org/", HOME[1])):
            with patch.object(web.Session, "_page", return_value=result) as page:
                with self.assertRaises(E37Error):
                    web.Session(ACCOUNT)
                page.assert_called_once_with(HOME[0])

    def test_clear_disable_and_late_login(self):
        old = self.seed()
        login_cache.configure("test", "clear")
        old.save([cookie()])
        self.assertNotIn("auth", self.records["test"])
        self.seed()
        login_cache.configure("test", "disable")
        old.save([cookie()])
        self.assertIsNone(login_cache.for_account(ACCOUNT))


class StorageTests(unittest.TestCase):
    def test_separate_service_and_redacted_errors(self):
        value = "synthetic-ticket"
        failed = subprocess.CompletedProcess([], 1, "", value)
        with patch.object(keychain, "_security", return_value=failed) as run:
            with self.assertRaises(E37Error) as raised:
                keychain.put_login("test", {"auth": value})
            self.assertNotIn(value, str(raised.exception))
            self.assertEqual(run.call_args.args[0], ["-i"])
            self.assertIn("-s e37-cli-login ", run.call_args.kwargs["stdin"])

    def test_edit_and_remove_clear_reuse(self):
        with patch.object(keychain.sys, "platform", "darwin"), \
                patch.object(keychain, "_mac_put"), patch.object(keychain, "_mac_delete") as delete:
            keychain.put("test", {})
            delete.assert_called_once_with("test", keychain.LOGIN_SERVICE)
            delete.reset_mock()
            keychain.delete("test")
            self.assertEqual([c.args for c in delete.call_args_list],
                             [("test", keychain.LOGIN_SERVICE), ("test",)])
