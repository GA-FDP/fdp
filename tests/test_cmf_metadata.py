import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from fdp.cmf import metadata as M
from fdp.cmf.objects import head_objects
from cmf_helpers import fake_session, make_repo, needs_tools, sh
from cmf_fake_origin import FakeOrigin

H = "hello-0123456789ab"
O = "other-0123456789ab"
LOC = NS(kind="cmf_server", name="main", url="https://cmf.example.org",
         device_client_id=None)
TOKEN = "SRV-TOKEN-0001"
JWT = "eyJabc.eyJdef.ghi"
STORE_TOKEN = "STORE-OPAQUE-0002"


class _StoreTokens:
    """FakeTokens whose store write token is opaque."""
    def __init__(self, inner):
        self.inner = inner

    def read(self, interactive=None):
        return self.inner.read(interactive)

    def write(self, path, interactive=None):
        return STORE_TOKEN


class FakeSA:
    """The parts of cmflib.utils.server_auth that metadata uses."""
    class AuthRequired(Exception): pass
    class AuthDenied(Exception): pass
    class LoginFailed(AuthRequired): pass
    class ServerUnavailable(Exception): pass

    def __init__(self, config_error=None):
        self.config_error = config_error

    def fetch_auth_config(self, url):
        if self.config_error:
            raise self.config_error
        return {"mode": "required", "issuer": "https://kc/r"}


class FakeAPI:
    MLMD = "mlmd"

    def __init__(self, ids, push=None, pull=None, available=True, sa=None,
                 ids_error=None):
        self.ids, self.pushed, self.pulled = ids, [], []
        self.push_status = push or {}
        self.pull_status = pull or {}
        self._available = available
        self.sa = sa or FakeSA()
        self.ids_error = ids_error

    def available(self): return self._available

    def ensure_identities(self, mlmd):
        if self.ids_error:
            raise self.ids_error
        return self.ids

    def list_identities(self, mlmd): return self.ids

    def push(self, repo, url, label, token):
        self.pushed.append((label, token))
        r = self.push_status.get(label, "success")
        if isinstance(r, Exception):
            raise r
        return r

    def pull(self, repo, url, name, token):
        self.pulled.append((name, token))
        r = self.pull_status.get(name, "pulled")
        if isinstance(r, Exception):
            raise r
        return r

    def server_auth(self):
        return self.sa


def ident(label, server_name, n="0"):
    return NS(label=label, server_name=server_name, uuid=n * 32)


@needs_tools
class TestMetadata(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        t = Path(self.td.name)
        self.origin = FakeOrigin(t / "root")
        self.addCleanup(self.origin.close)
        self.s = replace(fake_session(self.origin.url), cmf_server=LOC)
        self.repo = make_repo(t / "r", files={"a.txt": "a\n"})
        self.objs = head_objects(self.repo)
        self.md5 = self.objs[0].md5
        (self.repo / "mlmd").write_bytes(b"")
        self.out = []
        self.token = mock.patch.object(M.cmfauth, "server_token", return_value=TOKEN)
        self.mtoken = self.token.start(); self.addCleanup(self.token.stop)

    def _api(self, ids=None, **kw):
        api = FakeAPI(ids if ids is not None else [ident("hello", H)], **kw)
        self._start(mock.patch.object(M, "cmfapi", api))
        return api

    def _start(self, *patches):
        for p in patches:
            p.start(); self.addCleanup(p.stop)

    def _md5s(self, md5s, commits=()):
        self._start(mock.patch.object(M.mlmdread, "artifact_md5s", return_value=set(md5s)),
                    mock.patch.object(M.mlmdread, "commits", return_value=set(commits)))

    def _push(self):
        return M.push_all(self.repo, self.s, say=self.out.append)

    def _pull(self):
        return M.pull_all(self.repo, self.s, say=self.out.append)

    def _has(self, *words):
        return any(all(w in l for w in words) for l in self.out)

    # ---- push ----

    def test_push_uploads_missing_objects_from_cache_then_sends(self):
        api = self._api()
        self._md5s({self.md5})
        self.assertTrue(self._push())
        self.assertEqual(api.pushed, [("hello", TOKEN)])
        self.assertTrue(self.origin.path("/cmf/store/" + self.objs[0].relpath)
                        .is_file())
        self.assertTrue(self._has("hello", "sent"), self.out)

    def test_object_gone_holds_back_only_its_pipeline(self):
        api = self._api([ident("hello", H), ident("other", O, "1")])
        lost = "f" * 32
        md5s = {"hello": {lost}, "other": {self.md5}}
        self._start(mock.patch.object(M.mlmdread, "artifact_md5s",
                                      side_effect=lambda m, l: md5s[l]),
                    mock.patch.object(M.mlmdread, "commits", return_value=set()))
        self.assertFalse(self._push())
        self.assertEqual([p[0] for p in api.pushed], ["other"])
        self.assertTrue(self._has("hello", "held back", lost), self.out)

    def test_prep_error_holds_back_only_its_pipeline(self):
        api = self._api([ident("hello", H), ident("other", O, "1")])
        def md5s(m, label):
            if label == "hello":
                raise M.CmfError(f"cannot read mlmd: broken {JWT}")
            return set()
        self._start(mock.patch.object(M.mlmdread, "artifact_md5s", side_effect=md5s),
                    mock.patch.object(M.mlmdread, "commits", return_value=set()))
        self.assertFalse(self._push())
        self.assertEqual([p[0] for p in api.pushed], ["other"])
        self.assertTrue(self._has("hello", "held back", "broken"), self.out)
        self.assertFalse(self._has("eyJabc"))

    def test_no_locator(self):
        self.s = replace(self.s, cmf_server=None)
        self._api()
        self.assertTrue(self._push())
        self.assertIn("no cmf-server", self.out[0])

    def test_no_mlmd(self):
        (self.repo / "mlmd").unlink()
        self._api()
        self.assertTrue(self._push())
        self.assertIn("no mlmd", self.out[0])

    def test_no_cmflib(self):
        api = self._api(available=False)
        self.assertTrue(self._push())
        self.assertEqual(len(self.out), 1)
        self.assertIn("skipped", self.out[0])
        self.assertIn("cmflib", self.out[0])
        self.assertEqual(api.pushed, [])

    def test_no_pipelines(self):
        api = self._api([])
        self.assertTrue(self._push())
        self.assertTrue(self._has("no pipelines"), self.out)
        self.mtoken.assert_not_called()
        self.assertEqual(api.pushed, [])

    def test_unreadable_mlmd_fails(self):
        self._api(ids_error=RuntimeError(f"database disk image is malformed {JWT}"))
        self.assertFalse(self._push())
        self.assertTrue(self._has("malformed"), self.out)
        self.assertFalse(self._has("eyJabc"))

    def test_unpushed_commits_warn_but_send(self):
        api = self._api()
        self._md5s(set(), commits={"9" * 40})
        self.assertTrue(self._push())
        self.assertTrue(self._has("no upstream") or self._has("not on the upstream"))
        self.assertEqual(len(api.pushed), 1)

    def test_commits_off_the_upstream_warn(self):
        up = Path(self.td.name) / "up.git"
        sh(["git", "init", "-q", "--bare", str(up)], self.repo)
        sh(["git", "remote", "add", "origin", str(up)], self.repo)
        sh(["git", "push", "-q", "-u", "origin", "main"], self.repo)
        pushed = sh(["git", "rev-parse", "HEAD"], self.repo).strip()
        api = self._api()
        self._md5s(set(), commits={pushed, "9" * 40})
        self.assertTrue(self._push())
        self.assertTrue(self._has("1 recorded commit", "not on the upstream", "9" * 12),
                        self.out)
        self.assertEqual(len(api.pushed), 1)

    def test_needs_pull_fails_and_says_pull(self):
        self._api(push={"hello": "needs_pull"})
        self._md5s(set())
        self.assertFalse(self._push())
        self.assertTrue(self._has("fdp pull"))

    def test_exists_is_already_there(self):
        self._api(push={"hello": "exists"})
        self._md5s(set())
        self.assertTrue(self._push())
        self.assertTrue(self._has("already there"))

    def test_auth_errors_report_first_line_and_how(self):
        for exc in (FakeSA.AuthRequired(f"401: the cmf-server rejected the token {JWT}\n"
                                        "Run `cmf server login`"),
                    FakeSA.AuthDenied("403: not allowed to push hello")):
            self.out.clear()
            self._api(push={"hello": exc})
            self._md5s(set())
            self.assertFalse(self._push())
            first = str(exc).splitlines()[0].replace(JWT, "[token hidden]")
            self.assertTrue(self._has("hello", first), self.out)
            self.assertTrue(self._has("CMF_SERVER_TOKEN_FILE"), self.out)
            self.assertFalse(self._has("cmf server login`\n"))
            self.assertFalse(self._has("eyJabc"))

    def test_other_push_error_does_not_stop_the_rest(self):
        api = self._api([ident("hello", H), ident("other", O, "1")],
                        push={"hello": RuntimeError(f"bad {JWT}")})
        self._md5s(set())
        self.assertFalse(self._push())
        self.assertEqual([p[0] for p in api.pushed], ["hello", "other"])
        self.assertTrue(self._has("hello", "not sent", "bad"))
        self.assertTrue(self._has("other", "sent"))
        self.assertFalse(self._has("eyJabc"))

    def test_server_unavailable_mid_push_stops_trying(self):
        api = self._api([ident("hello", H), ident("other", O, "1")],
                        push={"hello": FakeSA.ServerUnavailable("connection refused")})
        self._md5s(set())
        self.assertFalse(self._push())
        self.assertEqual([p[0] for p in api.pushed], ["hello"])
        self.assertTrue(self._has("hello", "cannot reach", LOC.url))
        self.assertTrue(self._has("other", "cannot reach", LOC.url))

    def test_need_login_holds_back_all(self):
        api = self._api()
        self._md5s(set())
        self.mtoken.side_effect = M.cmfauth.NeedLogin("log in please")
        self.assertFalse(self._push())
        self.assertEqual(api.pushed, [])
        self.assertTrue(self._has("hello", "log in please"))

    def test_token_server_unavailable_is_cannot_reach(self):
        api = self._api(sa=FakeSA(config_error=FakeSA.ServerUnavailable("refused")))
        self._md5s(set())
        self.assertFalse(self._push())
        self.assertEqual(api.pushed, [])
        self.assertTrue(self._has("hello", "cannot reach", LOC.url))

    def test_token_login_failed_reports_message_and_how(self):
        api = self._api()
        self._md5s(set())
        self.mtoken.side_effect = FakeSA.LoginFailed(f"wrong password {JWT}\nhint")
        self.assertFalse(self._push())
        self.assertEqual(api.pushed, [])
        self.assertTrue(self._has("hello", "wrong password", "CMF_SERVER_TOKEN_FILE"))
        self.assertFalse(self._has("eyJabc"))
        self.assertFalse(self._has("cannot reach"))

    def test_token_other_error_is_reported_not_cannot_reach(self):
        self._api(sa=FakeSA(config_error=ValueError(f"odd answer {JWT}")))
        self._md5s(set())
        self.assertFalse(self._push())
        self.assertTrue(self._has("hello", "odd answer"), self.out)
        self.assertFalse(self._has("cannot reach"))
        self.assertFalse(self._has("eyJabc"))

    def test_not_in_pointer_warns(self):
        self._api()
        self._md5s(set())
        self._push()
        self.assertTrue(self._has(".fdp/pipelines"))

    def test_in_committed_pointer_no_warning(self):
        self._api()
        self._md5s(set())
        self._commit_pointer(H)
        self._push()
        self.assertFalse(self._has(".fdp/pipelines"), self.out)

    def test_pointer_only_in_worktree_still_warns(self):
        # clones see HEAD's .fdp/pipelines, not the working tree's
        self._api()
        self._md5s(set())
        (self.repo / ".fdp").mkdir()
        (self.repo / ".fdp" / "pipelines").write_text(H + "\n")
        self._push()
        self.assertTrue(self._has(".fdp/pipelines"), self.out)

    # ---- opaque tokens (not JWT-shaped) never reach the output ----

    def _no_token(self):
        self.assertTrue(self.out)
        self.assertFalse(self._has(TOKEN), self.out)
        self.assertFalse(self._has(STORE_TOKEN), self.out)

    def _opaque_excs(self):
        return [FakeSA.AuthRequired(f"401: token {TOKEN} rejected"),
                FakeSA.AuthDenied(f"403: {TOKEN} may not"),
                RuntimeError(f"server echoed Authorization: Bearer {TOKEN}")]

    def test_push_errors_hide_the_opaque_token(self):
        for exc in self._opaque_excs():
            self.out.clear()
            self._api(push={"hello": exc})
            self._md5s(set())
            self.assertFalse(self._push())
            self._no_token()

    def test_push_unexpected_status_hides_the_opaque_token(self):
        self._api(push={"hello": f"weird {TOKEN}"})
        self._md5s(set())
        self.assertFalse(self._push())
        self.assertTrue(self._has("unexpected status"))
        self._no_token()

    def test_need_login_hides_the_env_token(self):
        self._api()
        self._md5s(set())
        self.mtoken.side_effect = M.cmfauth.NeedLogin(f"token {TOKEN} expired")
        with mock.patch.dict("os.environ", {"CMF_SERVER_TOKEN": TOKEN}):
            self.assertFalse(self._push())
            self._no_token()
            self.out.clear()
            self._commit_pointer(H)
            self.assertFalse(self._pull())
            self._no_token()

    def test_upload_error_hides_the_store_token(self):
        self._api()
        self._md5s({self.md5})
        self.s = replace(self.s, tokens=_StoreTokens(self.s.tokens))
        with mock.patch.object(M, "upload",
                               side_effect=RuntimeError(f"PUT failed {STORE_TOKEN}")):
            self.assertFalse(self._push())
        self.assertTrue(self._has("hello", "held back", "PUT failed"), self.out)
        self._no_token()

    def test_pull_errors_hide_the_opaque_token(self):
        self._commit_pointer(H)
        for exc in self._opaque_excs():
            self.out.clear()
            self._api(pull={H: exc})
            self.assertFalse(self._pull())
            self._no_token()

    def test_pull_unexpected_status_hides_the_opaque_token(self):
        self._commit_pointer(H)
        self._api(pull={H: f"weird {TOKEN}"})
        self.assertFalse(self._pull())
        self.assertTrue(self._has("unexpected status"))
        self._no_token()

    # ---- pull ----

    def _commit_pointer(self, *lines):
        (self.repo / ".fdp").mkdir(exist_ok=True)
        (self.repo / ".fdp" / "pipelines").write_text("".join(n + "\n" for n in lines))
        sh(["git", "add", ".fdp/pipelines"], self.repo)
        sh(["git", "commit", "-q", "-m", "p"], self.repo)

    def test_pull_fetches_every_listed_pipeline(self):
        api = self._api(pull={"b-0123456789ab": "up_to_date"})
        self._commit_pointer(H, "b-0123456789ab")
        self.assertTrue(self._pull())
        self.assertEqual(api.pulled, [("b-0123456789ab", TOKEN), (H, TOKEN)])
        self.assertTrue(self._has("b-0123456789ab", "up to date"))
        self.assertTrue(self._has(H, "pulled"))

    def test_pull_not_found_is_a_note(self):
        self._api(pull={H: "not_found"})
        self._commit_pointer(H)
        self.assertTrue(self._pull())
        self.assertTrue(self._has("not on the server yet"))

    def test_pull_failure_returns_false_and_goes_on(self):
        api = self._api(pull={H: RuntimeError(f"server said no {JWT}")})
        self._commit_pointer(H, O)
        self.assertFalse(self._pull())
        self.assertEqual([p[0] for p in api.pulled], [H, O])
        self.assertTrue(self._has(H, "failed", "server said no"))
        self.assertFalse(self._has("eyJabc"))

    def test_pull_auth_denied_reports_how(self):
        self._api(pull={H: FakeSA.AuthDenied("403: not allowed\nmore")})
        self._commit_pointer(H)
        self.assertFalse(self._pull())
        self.assertTrue(self._has(H, "403: not allowed", "CMF_SERVER_TOKEN_FILE"))

    def test_pull_server_unavailable_stops_trying(self):
        api = self._api(pull={H: FakeSA.ServerUnavailable("refused")})
        self._commit_pointer(H, O)
        self.assertFalse(self._pull())
        self.assertEqual([p[0] for p in api.pulled], [H])
        self.assertTrue(self._has(O, "cannot reach"))

    def test_pull_need_login_fails_all(self):
        api = self._api()
        self._commit_pointer(H)
        self.mtoken.side_effect = M.cmfauth.NeedLogin("log in please")
        self.assertFalse(self._pull())
        self.assertEqual(api.pulled, [])
        self.assertTrue(self._has(H, "log in please"))

    def test_pull_no_pointer(self):
        api = self._api()
        self.assertTrue(self._pull())
        self.assertEqual(api.pulled, [])
        self.assertIn(".fdp/pipelines", self.out[0])

    def test_pull_empty_pointer_asks_no_token(self):
        api = self._api()
        self._commit_pointer("# nothing")
        self.assertTrue(self._pull())
        self.assertEqual(api.pulled, [])
        self.mtoken.assert_not_called()

    def test_pull_invalid_line_noted(self):
        api = self._api()
        self._commit_pointer(H, " bad ")
        self.assertTrue(self._pull())
        self.assertEqual([p[0] for p in api.pulled], [H])
        self.assertTrue(self._has("ignoring", "' bad '"), self.out)

    def test_pull_no_locator(self):
        self.s = replace(self.s, cmf_server=None)
        self._api()
        self._commit_pointer(H)
        self.assertTrue(self._pull())
        self.assertIn("no cmf-server", self.out[0])

    def test_pull_no_cmflib(self):
        api = self._api(available=False)
        self._commit_pointer(H)
        self.assertTrue(self._pull())
        self.assertEqual(len(self.out), 1)
        self.assertIn("cmflib", self.out[0])
        self.assertEqual(api.pulled, [])


if __name__ == "__main__":
    unittest.main()
