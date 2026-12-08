import unittest
from types import SimpleNamespace
from unittest import mock

from fdp.cmf import CmfError
from fdp.cmf import session as S
from cmf_helpers import READ, STORE, fake_session


class TestHideTokens(unittest.TestCase):
    def test_replaces_jwt_shapes_and_keeps_the_rest(self):
        self.assertEqual(S.hide_tokens(f"auth {READ} done"),
                         "auth [token hidden] done")

    def test_leaves_urls_alone(self):
        url = "https://fdp-d3d-origin.nationalresearchplatform.org:8443/x"
        self.assertEqual(S.hide_tokens(url), url)


class TestSession(unittest.TestCase):
    def test_urls(self):
        s = fake_session("http://h:1")
        self.assertEqual(s.store_url, "http://h:1/fdp-d3d/cmf/store")
        self.assertEqual(s.users_url, "http://h:1/fdp-d3d/users")

    def test_login_is_the_read_tokens_sub(self):
        self.assertEqual(fake_session("http://h:1").login(), "alice")

    def test_login_rejects_a_sub_that_is_not_a_login(self):
        from cmf_helpers import jwt
        bad = jwt(sub="a/b")
        tokens = SimpleNamespace(read=lambda interactive=None: bad)
        s = fake_session("http://h:1")
        s = type(s)(s.device, s.write_url, s.store_path, s.users_path, tokens)
        with self.assertRaises(CmfError) as cm:
            s.login()
        self.assertIn("no valid login", str(cm.exception))

    def test_store_and_users_tokens(self):
        s = fake_session("http://h:1")
        self.assertEqual(s.store_token(), STORE)
        self.assertTrue(s.users_token().startswith("eyJ"))


class TestAuthTokens(unittest.TestCase):
    def setUp(self):
        self.handle = SimpleNamespace()

    def test_read_logs_in_once_when_allowed(self):
        with mock.patch.object(S.auth, "get_valid_token",
                               side_effect=[None, READ]), \
             mock.patch.object(S.auth, "_auto_login_allowed", return_value=True), \
             mock.patch.object(S.auth, "login") as login:
            self.assertEqual(S.AuthTokens(self.handle).read(), READ)
        login.assert_called_once_with(self.handle)

    def test_read_without_a_terminal_says_how_to_log_in(self):
        with mock.patch.object(S.auth, "get_valid_token", return_value=None), \
             mock.patch.object(S.auth, "_auto_login_allowed", return_value=False):
            with self.assertRaisesRegex(CmfError, "fdp login"):
                S.AuthTokens(self.handle).read()

    def test_write_logs_in_with_write(self):
        with mock.patch.object(S.auth, "get_write_token",
                               side_effect=[None, STORE]), \
             mock.patch.object(S.auth, "_auto_login_allowed", return_value=True), \
             mock.patch.object(S.auth, "login") as login:
            self.assertEqual(S.AuthTokens(self.handle).write("/cmf/store/files"),
                             STORE)
        login.assert_called_once_with(self.handle, write=True)

    def test_login_failure_becomes_cmferror(self):
        with mock.patch.object(S.auth, "get_write_token", return_value=None), \
             mock.patch.object(S.auth, "_auto_login_allowed", return_value=True), \
             mock.patch.object(S.auth, "login",
                               side_effect=S.auth.WriteAccessDenied("members only")):
            with self.assertRaisesRegex(CmfError, "members only"):
                S.AuthTokens(self.handle).write("/cmf/store/files")


class TestOpenSession(unittest.TestCase):
    def test_device_without_store(self):
        handle = SimpleNamespace(schema=SimpleNamespace(name="mast", locators=[]))
        with_store = SimpleNamespace(schema=SimpleNamespace(
            name="d3d", locators=[SimpleNamespace(kind="cmf_store")]))
        with mock.patch.object(S, "resolve_for_capability", return_value=handle):
            with mock.patch.object(S, "candidate_devices",
                                   return_value=[with_store, handle]):
                with self.assertRaisesRegex(
                        CmfError, "mast has no CMF store; devices with one: d3d$"):
                    S.open_session("mast")

    def test_no_device_has_a_store(self):
        handle = SimpleNamespace(schema=SimpleNamespace(name="mast", locators=[]))
        with mock.patch.object(S, "resolve_for_capability", return_value=handle), \
             mock.patch.object(S, "candidate_devices", return_value=[handle]):
            with self.assertRaisesRegex(CmfError, "mast has no CMF store$"):
                S.open_session("mast")


from types import SimpleNamespace as _NS

from fdp import auth as _auth


class TestCmfServerLocator(unittest.TestCase):
    def _handle(self, *locs):
        return _NS(schema=_NS(name="d3d", locators=list(locs)))

    def test_returns_the_cmf_server_locator(self):
        loc = _NS(kind="cmf_server", name="main", url="https://cmf.example.org",
                  device_client_id=None)
        h = self._handle(_NS(kind="cmf_store"), loc)
        self.assertIs(_auth.cmf_server(h), loc)

    def test_none_when_absent(self):
        self.assertIsNone(_auth.cmf_server(self._handle(_NS(kind="cmf_store"))))

    def test_open_session_fills_cmf_server(self):
        store = _NS(kind="cmf_store", write_url="https://o.example.org/fdp-d3d",
                    store_path="/cmf/store", users_path="/users")
        server = _NS(kind="cmf_server", name="main", url="https://cmf.example.org",
                     device_client_id=None)
        with mock.patch.object(S, "resolve_for_capability",
                               return_value=self._handle(store, server)):
            self.assertIs(S.open_session("d3d").cmf_server, server)
        with mock.patch.object(S, "resolve_for_capability",
                               return_value=self._handle(store)):
            self.assertIsNone(S.open_session("d3d").cmf_server)

    def test_session_default_is_none(self):
        from cmf_helpers import fake_session
        self.assertIsNone(fake_session("http://127.0.0.1:1").cmf_server)


if __name__ == "__main__":
    unittest.main()
