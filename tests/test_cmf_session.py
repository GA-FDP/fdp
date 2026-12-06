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
            with self.assertRaisesRegex(CmfError, "fdp-cli login"):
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


if __name__ == "__main__":
    unittest.main()
