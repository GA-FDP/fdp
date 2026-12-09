import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from fdp.cmf import cmfauth

PW = "pw-secret-0001"
TOK = "SRV-TOKEN-0001"
JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"


class FakeSA:
    """The parts of cmflib.utils.server_auth that cmfauth uses."""

    class AuthRequired(Exception): pass
    class AuthDenied(Exception): pass
    class LoginFailed(AuthRequired): pass
    class ServerUnavailable(Exception): pass

    class MsgFailure(Exception):
        # cmflib's MsgFailure: the text is in .msg_str, str(exc) is empty.
        def __init__(self, msg_str=None):
            self.msg_str = msg_str
            super().__init__()

    def __init__(self, env=None, cached=None, device_error=None, env_error=None):
        self.env, self.cached, self.saved, self.calls = env, cached, [], []
        self.device_error, self.env_error = device_error, env_error

    def token_from_env(self):
        if self.env_error:
            raise self.env_error
        return self.env

    def load_cached(self, url, min_valid_s=30):
        self.calls.append(("cache", url, min_valid_s)); return self.cached

    def save_cached(self, url, resp): self.saved.append((url, resp))

    def password_login(self, url, u, p, *, auth_config=None):
        self.calls.append(("password", url, u, auth_config))
        return {"access_token": TOK}

    def device_login(self, issuer, cid, on_prompt):
        self.calls.append(("device", issuer, cid))
        if self.device_error:
            raise self.device_error
        on_prompt("https://kc/device", "ABCD-EFGH")
        return {"access_token": TOK, "token_endpoint": "https://kc/token",
                "client_id": cid}


REQ = {"mode": "required", "issuer": "https://kc.example.org/realms/r"}


def loc(url, cid=None):
    return NS(kind="cmf_server", name="main", url=url, device_client_id=cid)


class TestServerToken(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        # HOME and XDG_CACHE_HOME in a temp dir: the real ~/.fdp and the real
        # cmflib login cache are never touched.
        env = {"HOME": self.td.name, "XDG_CACHE_HOME": os.path.join(self.td.name, "cache")}
        p = mock.patch.dict(os.environ, env)
        p.start(); self.addCleanup(p.stop)
        self.say = []
        self.asked = []

    def _get(self, sa, l, cfg=REQ, tty=True, user="alice"):
        def ask(prompt):
            self.asked.append(prompt)
            return user
        with mock.patch.object(cmfauth.cmfapi, "server_auth", return_value=sa), \
             mock.patch.object(cmfauth.auth, "_auto_login_allowed", return_value=tty), \
             mock.patch.object(cmfauth, "_ask", side_effect=ask), \
             mock.patch.object(cmfauth.getpass, "getpass", return_value=PW):
            return cmfauth.server_token(l, cfg, say=self.say.append)

    def test_env_first(self):
        sa = FakeSA(env="E", cached="C")
        self.assertEqual(self._get(sa, loc("http://h:8089")), "E")
        self.assertEqual(sa.calls, [])

    def test_cache_second(self):
        sa = FakeSA(cached="C")
        self.assertEqual(self._get(sa, loc("http://h:8089")), "C")
        self.assertEqual(sa.calls, [("cache", "http://h:8089", 30)])

    def test_mode_off_or_old_server_sends_nothing(self):
        for cfg in ({"mode": "off"}, {}):
            sa = FakeSA(env="E")
            self.assertIsNone(self._get(sa, loc("http://h"), cfg=cfg))
            self.assertEqual(sa.calls, [])
            self.assertEqual(self.asked, [])

    def test_no_tty_needs_login(self):
        sa = FakeSA()
        with self.assertRaises(cmfauth.NeedLogin) as cm:
            self._get(sa, loc("https://h"), tty=False)
        self.assertIn("CMF_SERVER_TOKEN", str(cm.exception))
        self.assertIn("cmf server login --cmf-server-url https://h", str(cm.exception))
        self.assertFalse(any(c[0] in ("password", "device") for c in sa.calls))
        self.assertEqual(self.asked, [])

    def test_no_tty_advice_names_client_id(self):
        with self.assertRaises(cmfauth.NeedLogin) as cm:
            self._get(FakeSA(), loc("http://h:8089", "fdp-cli"), tty=False)
        self.assertIn("--client-id fdp-cli", str(cm.exception))

    def test_device_grant(self):
        sa = FakeSA()
        self.assertEqual(self._get(sa, loc("https://h:8089", "fdp-cli")), TOK)
        self.assertEqual(sa.calls[-1], ("device", REQ["issuer"], "fdp-cli"))
        self.assertTrue(any("ABCD-EFGH" in m and "https://kc/device" in m for m in self.say))
        url, resp = sa.saved[0]
        self.assertEqual(url, "https://h:8089")
        # device_login's own token_endpoint/client_id reach save_cached, so
        # cmflib can refresh the token later.
        self.assertEqual(resp["client_id"], "fdp-cli")
        self.assertEqual(resp["token_endpoint"], "https://kc/token")
        self.assertFalse(any("plain http" in m for m in self.say))

    def test_device_grant_over_http_warns_issuer_host_first(self):
        sa = FakeSA()
        self.assertEqual(self._get(sa, loc("http://h:8089", "fdp-cli")), TOK)
        warn = [i for i, m in enumerate(self.say) if "plain http" in m]
        code = [i for i, m in enumerate(self.say) if "ABCD-EFGH" in m]
        self.assertEqual(len(warn), 1)
        self.assertIn("kc.example.org", self.say[warn[0]])
        self.assertLess(warn[0], code[0])

    def test_device_grant_refuses_http_issuer(self):
        cfg = dict(REQ, issuer="http://kc/realms/r")
        sa = FakeSA()
        with self.assertRaises(cmfauth.NeedLogin):
            self._get(sa, loc("https://h", "fdp-cli"), cfg=cfg)
        self.assertFalse(any(c[0] == "device" for c in sa.calls))

    def test_device_grant_without_issuer(self):
        with self.assertRaises(cmfauth.NeedLogin) as cm:
            self._get(FakeSA(), loc("https://h", "fdp-cli"), cfg={"mode": "required"})
        self.assertIn("issuer", str(cm.exception))

    def test_device_grant_failure_is_need_login_without_tokens(self):
        sa = FakeSA(device_error=FakeSA.MsgFailure(f"ERROR: The device login failed ({JWT})."))
        with self.assertRaises(cmfauth.NeedLogin) as cm:
            self._get(sa, loc("https://h", "fdp-cli"))
        msg = str(cm.exception)
        self.assertIn("device login failed", msg)
        self.assertNotIn(JWT, msg)
        self.assertEqual(sa.saved, [])

    def test_bad_token_file_is_need_login(self):
        sa = FakeSA(env_error=FakeSA.MsgFailure("ERROR: Cannot read the cmf-server token file /x."))
        with self.assertRaises(cmfauth.NeedLogin) as cm:
            self._get(sa, loc("https://h"))
        self.assertIn("/x", str(cm.exception))

    def test_password_over_https(self):
        sa = FakeSA()
        self.assertEqual(self._get(sa, loc("https://h")), TOK)
        # auth_config is passed through so cmflib does not fetch it again.
        self.assertEqual(sa.calls[-1], ("password", "https://h", "alice", REQ))
        self.assertEqual(sa.saved[0][0], "https://h")

    def test_password_over_localhost(self):
        for url in ("http://localhost:8080", "http://127.0.0.1:8080", "http://[::1]:80"):
            self.assertEqual(self._get(FakeSA(), loc(url)), TOK)

    def test_http_refuses_password(self):
        sa = FakeSA()
        with self.assertRaises(cmfauth.NeedLogin) as cm:
            self._get(sa, loc("http://awesome.example.org:8089"))
        self.assertIn("https or a public client", str(cm.exception))
        self.assertFalse(any(c[0] == "password" for c in sa.calls))
        self.assertEqual(self.asked, [])

    def test_lookalike_localhost_is_not_loopback(self):
        sa = FakeSA()
        for url in ("http://localhost.evil.org", "http://127.0.0.1.evil.org"):
            with self.assertRaises(cmfauth.NeedLogin):
                self._get(sa, loc(url))
        self.assertFalse(any(c[0] == "password" for c in sa.calls))

    def test_username_remembered_password_not(self):
        self._get(FakeSA(), loc("https://h"))
        f = Path(self.td.name) / ".fdp" / "cmf-server-users.json"
        self.assertEqual(json.loads(f.read_text()), {"https://h": "alice"})
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        for p in Path(self.td.name).rglob("*"):
            if p.is_file():
                self.assertNotIn(PW, p.read_text(errors="ignore"))
        self.assertFalse(any(PW in m or TOK in m for m in self.say))
        # Second login: the remembered name is used, no username prompt.
        self.asked.clear()
        sa = FakeSA()
        self._get(sa, loc("https://h"), user="bob")
        self.assertEqual(self.asked, [])
        self.assertEqual(sa.calls[-1][2], "alice")

    def test_failed_password_login_remembers_nothing(self):
        sa = FakeSA()
        sa.password_login = mock.Mock(side_effect=FakeSA.LoginFailed("bad"))
        with self.assertRaises(FakeSA.LoginFailed):
            self._get(sa, loc("https://h"))
        self.assertFalse((Path(self.td.name) / ".fdp" / "cmf-server-users.json").exists())
        self.assertEqual(sa.saved, [])


if __name__ == "__main__":
    unittest.main()
