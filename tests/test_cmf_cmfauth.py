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
# Joined at runtime so the packaged test file holds no JWT-shaped literal.
JWT = ".".join(["eyJhbGciOiJSUzI1NiJ9", "eyJzdWIiOiJ4In0", "c2lnbmF0dXJl"])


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


    def test_users_file_corrupt_reads_as_empty(self):
        d = Path(self.td.name) / ".fdp"
        d.mkdir()
        for junk in ("{not json", "[1, 2]", '{"https://h": 7}'):
            (d / "cmf-server-users.json").write_text(junk)
            self.asked.clear()
            sa = FakeSA()
            self.assertEqual(self._get(sa, loc("https://h")), TOK)
            self.assertEqual(len(self.asked), 1)   # asked again: nothing usable remembered
        self.assertEqual(json.loads((d / "cmf-server-users.json").read_text()),
                         {"https://h": "alice"})

    def test_users_file_atomic_and_private_dir(self):
        self._get(FakeSA(), loc("https://h"))
        d = Path(self.td.name) / ".fdp"
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["cmf-server-users.json"])

    def test_remember_failure_keeps_the_login(self):
        sa = FakeSA()
        with mock.patch.object(cmfauth.tempfile, "mkstemp", side_effect=OSError("disk full")):
            self.assertEqual(self._get(sa, loc("https://h")), TOK)
        self.assertEqual(sa.saved[0][0], "https://h")
        self.assertFalse((Path(self.td.name) / ".fdp" / "cmf-server-users.json").exists())

    def test_token_cached_before_username_remembered(self):
        order = []
        sa = FakeSA()
        real_save = sa.save_cached
        sa.save_cached = lambda u, r: (order.append("save"), real_save(u, r))
        real_remember = cmfauth._remember
        with mock.patch.object(cmfauth, "_remember",
                               side_effect=lambda u, n: (order.append("remember"),
                                                         real_remember(u, n))):
            self._get(sa, loc("https://h"))
        self.assertEqual(order, ["save", "remember"])

    def _need_login(self, sa, l, cfg=REQ):
        with self.assertRaises(cmfauth.NeedLogin) as cm:
            self._get(sa, l, cfg=cfg)
        e = cm.exception
        self.assertIsNone(e.__context__)
        self.assertIsNone(e.__cause__)
        self.assertNotIn(JWT, str(e))
        return e

    def test_need_login_keeps_no_exception_chain(self):
        bad = FakeSA.MsgFailure(f"ERROR: bad {JWT}")
        self._need_login(FakeSA(env_error=bad), loc("https://h"))           # token file
        self._need_login(FakeSA(device_error=bad), loc("https://h", "c"))   # device login
        sa = FakeSA()
        sa.save_cached = mock.Mock(side_effect=bad)                         # cache
        self._need_login(sa, loc("https://h"))

    def test_issuer_https_is_parsed(self):
        for issuer in ("https://", "https:///realms/r", "httpsx://kc/r", "http://kc/r"):
            sa = FakeSA()
            self._need_login(sa, loc("https://h", "c"), cfg=dict(REQ, issuer=issuer))
            self.assertFalse(any(c[0] == "device" for c in sa.calls), issuer)
        self.assertEqual(self._get(FakeSA(), loc("https://h", "c"),
                                   cfg=dict(REQ, issuer="HTTPS://KC.example.org/r")), TOK)

    def test_https_server_without_host_warns_as_plain(self):
        # "https://" alone is not an https server: the issuer warning is shown.
        self._get(FakeSA(), loc("https://h", "c"))
        self.assertFalse(any("plain http" in m for m in self.say))
        self._get(FakeSA(), loc("https:///x", "c"))
        self.assertTrue(any("plain http" in m for m in self.say))


class TestSecureForPassword(unittest.TestCase):
    ALLOW = ("https://h", "HTTPS://cmf.example.org:8443/x",
             "http://localhost:8080", "http://localhost.", "HTTP://LOCALHOST",
             "http://127.0.0.1:8080", "http://127.1.2.3", "http://[::1]:8080",
             "http://[::1]:80")
    REFUSE = ("http://evil.org\\@localhost", "http://[::1]@evil.org",
              "http://localhost@evil.org", "http://u:p@localhost",
              "http://localhost.evil.org", "http://127.0.0.1.evil.org",
              "http://awesome.example.org:8089", "http://local host",
              "http://localhost\t", "http://localhost\n.evil.org",
              "https://u@h", "https:///x", "https://", "ftp://localhost",
              "http://[::1", "localhost:8080", "")

    def test_allowed(self):
        for url in self.ALLOW:
            self.assertTrue(cmfauth._secure_for_password(url), url)

    def test_refused(self):
        for url in self.REFUSE:
            self.assertFalse(cmfauth._secure_for_password(url), url)

    def test_refused_without_urllib3(self):
        with mock.patch.dict("sys.modules", {"urllib3": None, "urllib3.util": None}):
            self.assertFalse(cmfauth._secure_for_password("http://localhost:8080"))



class TestHowToLogin(unittest.TestCase):
    def test_names_the_login_command_and_the_token_file(self):
        how = cmfauth.how_to_login("https://cmf.example.org")
        self.assertIn("cmf server login --cmf-server-url https://cmf.example.org", how)
        self.assertNotIn("--client-id", how)
        self.assertIn("CMF_SERVER_TOKEN_FILE", how)

    def test_adds_the_public_client(self):
        how = cmfauth.how_to_login("https://cmf.example.org", "fdp-cli")
        self.assertIn("--client-id fdp-cli", how)


if __name__ == "__main__":
    unittest.main()
