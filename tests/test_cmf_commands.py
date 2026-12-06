import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fdp import cli
from fdp.cmf import CmfError
from fdp.cmf import commands as C
from fdp.cmf.repo import SHARE_KEY, VERSION_KEY, config_get
from cmf_helpers import READ, fake_session, make_repo, needs_tools, no_token_in_tree, sh
from cmf_fake_origin import FakeOrigin


@needs_tools
class TestCommands(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.t = Path(self.td.name)
        self.origin = FakeOrigin(self.t / "root")
        self.s = fake_session(self.origin.url)
        self.bare = self.t / "hub.git"
        sh(["git", "init", "-q", "--bare", "-b", "main", str(self.bare)], self.t)
        self.src = make_repo(self.t / "wf", files={"a.txt": "a\n"},
                             dirs={"d": {"x": "x\n"}})
        sh(["git", "remote", "add", "origin", str(self.bare)], self.src)
        sh(["git", "push", "-q", "-u", "origin", "main"], self.src)
        script = self.t / "tok.py"
        script.write_text(f"print({READ!r})\n")
        cmd = f"{sys.executable} {script}"
        for name, value in (("open_session", self.s), ("token_command", cmd)):
            p = mock.patch.object(C, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.origin.close()
        self.td.cleanup()

    def _run(self, fn, cwd, **kw):
        args = SimpleNamespace(device=None, **kw)
        out = io.StringIO()
        with redirect_stdout(out):
            fn(args, cwd=cwd)
        return out.getvalue()

    def test_push_uploads_data_then_git_pushes(self):
        (self.src / "b.txt").write_text("b\n")
        sh(["dvc", "add", "-q", "b.txt"], self.src)
        sh(["git", "add", "-A"], self.src)
        sh(["git", "commit", "-q", "-m", "b"], self.src)
        self._run(C.do_push, self.src)
        self.assertEqual(sh(["git", "rev-parse", "main"], self.bare),
                         sh(["git", "rev-parse", "HEAD"], self.src))
        self.assertEqual(no_token_in_tree(self.src), [])

    def test_failed_upload_never_git_pushes(self):
        before = sh(["git", "rev-parse", "main"], self.bare)
        (self.src / "c.txt").write_text("c\n")
        sh(["dvc", "add", "-q", "c.txt"], self.src)
        sh(["git", "add", "-A"], self.src)
        sh(["git", "commit", "-q", "-m", "c"], self.src)
        with mock.patch.object(C, "upload", side_effect=CmfError("network")):
            with self.assertRaises(CmfError):
                self._run(C.do_push, self.src)
        self.assertEqual(sh(["git", "rev-parse", "main"], self.bare), before)

    def test_clone_from_git_url_gets_code_and_data(self):
        self._run(C.do_push, self.src)
        dst = self.t / "dst"
        self._run(C.do_clone, self.t, source=str(self.bare), dir=str(dst), no_pull=False)
        self.assertEqual((dst / "a.txt").read_text(), "a\n")
        self.assertEqual((dst / "d" / "x").read_text(), "x\n")

    def test_pull_after_a_new_commit(self):
        self._run(C.do_push, self.src)
        dst = self.t / "dst"
        self._run(C.do_clone, self.t, source=str(self.bare), dir=str(dst), no_pull=False)
        (self.src / "a.txt").write_text("a2\n")
        sh(["dvc", "add", "-q", "a.txt"], self.src)
        sh(["git", "commit", "-q", "-am", "a2"], self.src)
        self._run(C.do_push, self.src)
        self._run(C.do_pull, dst, targets=[])
        self.assertEqual((dst / "a.txt").read_text(), "a2\n")

    def test_share_then_clone_then_pull_new_version(self):
        self._run(C.do_share, self.src, name=None, path=[], no_wait=False,
                  allow_dirty=False)
        dst = self.t / "sclone"
        self._run(C.do_clone, self.t, source="alice/wf", dir=str(dst), no_pull=False)
        self.assertEqual((dst / "a.txt").read_text(), "a\n")
        self.assertEqual(config_get(dst, SHARE_KEY), "alice/wf")
        (self.src / "a.txt").write_text("v2\n")
        sh(["dvc", "add", "-q", "a.txt"], self.src)
        sh(["git", "commit", "-q", "-am", "v2"], self.src)
        self._run(C.do_share, self.src, name=None, path=[], no_wait=False,
                  allow_dirty=False)
        self._run(C.do_pull, dst, targets=[])
        self.assertEqual((dst / "a.txt").read_text(), "v2\n")

    def test_list_mine(self):
        self._run(C.do_share, self.src, name=None, path=[], no_wait=False,
                  allow_dirty=False)
        out = self._run(C.do_list, self.src, login=None, all=False)
        self.assertIn("alice/wf", out)
        self.assertIn("1 version", out)

    def test_is_share_address(self):
        self.assertTrue(C.is_share_address("alice/wf"))
        self.assertTrue(C.is_share_address("alice/wf/20261202T000000Z-2"))
        self.assertFalse(C.is_share_address("git@github.com:org/repo"))
        self.assertFalse(C.is_share_address("https://github.com/org/repo"))
        self.assertFalse(C.is_share_address(str(self.bare)))
        self.assertFalse(C.is_share_address("../hub.git"))
        self.assertFalse(C.is_share_address("user@host:alice/wf"))
        self.assertFalse(C.is_share_address("./alice/wf"))


class TestCliWiring(unittest.TestCase):
    def test_parser_has_cmf_verbs(self):
        parser = cli.build_parser()
        for verb in ("push", "pull", "clone", "share", "list", "token"):
            args = parser.parse_args(["cmf", verb] + (["x"] if verb == "clone" else []))
            self.assertIs(args.needs_env, False)

    def test_token_prints_only_the_token(self):
        out = io.StringIO()
        with mock.patch.object(C, "resolve_for_capability"), \
             mock.patch.object(C.auth, "get_valid_token", return_value=READ), \
             redirect_stdout(out):
            C.do_token(SimpleNamespace(device="d3d"))
        self.assertEqual(out.getvalue(), READ + "\n")

    def test_token_without_login_exits_1_with_hint(self):
        err = io.StringIO()
        with mock.patch.object(C, "resolve_for_capability"), \
             mock.patch.object(C.auth, "get_valid_token", return_value=None), \
             mock.patch("sys.stderr", err):
            with self.assertRaises(SystemExit) as cm:
                C.do_token(SimpleNamespace(device="d3d"))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("fdp-cli login", err.getvalue())


if __name__ == "__main__":
    unittest.main()
