import io
import re
import shlex
import shutil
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


# do_share arguments a plain `fdp share` leaves at their defaults
NO_META = dict(source=None, title=None, description=None, tag=None, no_upstream=False)


@needs_tools
class TestCommands(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Build the repo, its git remote and a first push once; every test
        # starts from a copy of that state (see setUp).
        cls.base_td = tempfile.TemporaryDirectory()
        base = Path(cls.base_td.name) / "base"
        base.mkdir()
        cls.script = Path(cls.base_td.name) / "tok.py"
        cls.script.write_text(f"print({READ!r})\n")
        sh(["git", "init", "-q", "--bare", "-b", "main", str(base / "hub.git")], base)
        src = make_repo(base / "wf", files={"a.txt": "a\n"},
                        dirs={"d": {"x": "x\n"}})
        sh(["git", "remote", "add", "origin", str(base / "hub.git")], src)
        sh(["git", "push", "-q", "-u", "origin", "main"], src)
        origin = FakeOrigin(base / "root")
        try:
            with mock.patch.object(C, "open_session",
                                   return_value=fake_session(origin.url)), \
                 mock.patch.object(C, "token_command",
                                   return_value=f"{shlex.quote(sys.executable)} {shlex.quote(str(cls.script))}"), \
                 redirect_stdout(io.StringIO()):
                C.do_push(SimpleNamespace(device=None), cwd=src)
        finally:
            origin.close()
        cls.base = base

    @classmethod
    def tearDownClass(cls):
        cls.base_td.cleanup()

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.t = Path(self.td.name)
        shutil.copytree(self.base, self.t / "w", symlinks=True)
        self.origin = FakeOrigin(self.t / "w" / "root")
        self.s = fake_session(self.origin.url)
        self.bare = self.t / "w" / "hub.git"
        self.src = self.t / "w" / "wf"
        sh(["git", "remote", "set-url", "origin", str(self.bare)], self.src)
        cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(self.script))}"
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

    def test_push_warns_about_changed_data_and_still_pushes(self):
        (self.src / "a.txt").write_text("changed, not committed\n")
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self._run(C.do_push, self.src)
        self.assertIn("a.txt changed since your last commit", err.getvalue())
        self.assertIn("fdp commit", err.getvalue())
        self.assertEqual(sh(["git", "rev-parse", "main"], self.bare),
                         sh(["git", "rev-parse", "HEAD"], self.src))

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
        dst = self.t / "dst"
        self._run(C.do_clone, self.t, source=str(self.bare), dir=str(dst), no_pull=False)
        self.assertEqual((dst / "a.txt").read_text(), "a\n")
        self.assertEqual((dst / "d" / "x").read_text(), "x\n")

    def test_pull_after_a_new_commit(self):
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
                  allow_dirty=False, **NO_META)
        dst = self.t / "sclone"
        self._run(C.do_clone, self.t, source="alice/wf", dir=str(dst), no_pull=False)
        self.assertEqual((dst / "a.txt").read_text(), "a\n")
        self.assertEqual(config_get(dst, SHARE_KEY), "alice/wf")
        (self.src / "a.txt").write_text("v2\n")
        sh(["dvc", "add", "-q", "a.txt"], self.src)
        sh(["git", "commit", "-q", "-am", "v2"], self.src)
        self._run(C.do_share, self.src, name=None, path=[], no_wait=False,
                  allow_dirty=False, **NO_META)
        self._run(C.do_pull, dst, targets=[])
        self.assertEqual((dst / "a.txt").read_text(), "v2\n")

    def test_list_mine(self):
        self._run(C.do_share, self.src, name=None, path=[], no_wait=False,
                  allow_dirty=False, **NO_META)
        out = self._run(C.do_list, self.src, login=None, all=False)
        self.assertIn("alice/wf", out)
        self.assertIn("1 version", out)

    def test_clone_refuses_an_invalid_share_commit(self):
        for bad in ("--upload-pack=x", "abc123", "A" * 40, None, ""):
            with mock.patch.object(C.index, "resolve",
                                   return_value=("alice", "wf", "v1")), \
                 mock.patch.object(C.index, "share_yaml", return_value={"commit": bad}), \
                 mock.patch.object(C, "get_file") as get:
                with self.assertRaisesRegex(CmfError, "alice/wf/v1 has an invalid commit"):
                    self._run(C.do_clone, self.t, source="alice/wf", dir="x",
                              no_pull=True)
            get.assert_not_called()
        self.assertFalse((self.t / "x").exists())

    def test_pull_refuses_an_invalid_share_commit(self):
        sh(["git", "config", "--local", SHARE_KEY, "alice/wf"], self.src)
        with mock.patch.object(C.index, "resolve", return_value=("alice", "wf", "v1")), \
             mock.patch.object(C.index, "share_yaml",
                               return_value={"commit": "--upload-pack=x"}), \
             mock.patch.object(C, "get_file") as get:
            with self.assertRaisesRegex(CmfError, "invalid commit"):
                self._run(C.do_pull, self.src, targets=[])
        get.assert_not_called()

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
    def test_top_level_data_verbs(self):
        parser = cli.build_parser()
        handlers = {"push": C.do_push, "pull": C.do_pull, "clone": C.do_clone,
                    "share": C.do_share, "shares": C.do_list}
        for verb in ("push", "pull", "clone", "share", "shares", "token"):
            args = parser.parse_args([verb] + (["x"] if verb == "clone" else []))
            self.assertIs(args.needs_env, False)
            if verb in handlers:
                self.assertIs(args.func.__wrapped__, handlers[verb])
        self.assertIs(parser.parse_args(["token"]).func, C.do_token)

    def test_worktree_verbs(self):
        parser = cli.build_parser()
        a = parser.parse_args(["init"])
        self.assertIs(a.needs_env, False)
        a = parser.parse_args(["add", "x.h5", "y"])
        self.assertEqual(a.paths, ["x.h5", "y"])
        a = parser.parse_args(["status", "--short"])
        self.assertTrue(a.short)
        a = parser.parse_args(["rm", "--cached", "-f", "x.h5"])
        self.assertEqual((a.paths, a.cached, a.force), (["x.h5"], True, True))
        a = parser.parse_args(["cmf", "rm", "x.h5"])
        self.assertEqual((a.cached, a.force), (False, False))
        a = parser.parse_args(["commit", "-m", "msg", "-a", "--allow-in-git", "p"])
        self.assertEqual((a.message, a.all, a.allow_in_git, a.paths), ("msg", True, True, ["p"]))
        with self.assertRaises(SystemExit):
            parser.parse_args(["commit"])                      # -m is required
        self.assertFalse(parser.parse_args(["commit", "-m", "x"]).all)

    @needs_tools
    def test_status_handler_prints(self):
        with tempfile.TemporaryDirectory() as td:
            r = make_repo(Path(td) / "r", files={"a.txt": "a\n"})
            out = io.StringIO()
            with redirect_stdout(out):
                C.do_status(SimpleNamespace(device=None, short=False), cwd=r)
            self.assertIn("Nothing to commit", out.getvalue())

    def test_cmf_spelling_still_works(self):
        parser = cli.build_parser()
        for verb in ("push", "pull", "clone", "share", "shares", "list", "token"):
            args = parser.parse_args(["cmf", verb] + (["x"] if verb == "clone" else []))
            self.assertIs(args.needs_env, False)

    def test_shares_and_cmf_list_run_the_same_handler(self):
        parser = cli.build_parser()
        self.assertIs(parser.parse_args(["shares"]).func.__wrapped__, C.do_list)
        self.assertIs(parser.parse_args(["cmf", "list"]).func.__wrapped__, C.do_list)

    def test_cmf_and_token_are_hidden(self):
        parser = cli.build_parser()
        usage, text = parser.format_usage(), parser.format_help()
        self.assertIn("shares", usage)
        self.assertNotIn("cmf", usage)
        self.assertNotIn(",token", usage)
        self.assertIsNone(re.search(r"^\s+(cmf|token)\s", text, re.M))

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
        self.assertIn("fdp login", err.getvalue())


def _parse(argv):
    return cli.build_parser().parse_args(argv)


def _call(argv):
    """Run argv through the real parser and the _cli wrapper; (stdout, stderr)."""
    a = _parse(argv)
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), mock.patch("sys.stderr", err):
        a.func(a)
    return out.getvalue(), err.getvalue()


JWT = "eyJ" + "a" * 10 + "." + "b" * 10 + "." + "c" * 10


class TestShareCli(unittest.TestCase):
    def test_share_help_mentions_folders(self):
        help_ = {v[0]: v[2] for v in C.VERBS}["share"]
        self.assertEqual(help_, "Publish this commit, or a folder (--from), as an immutable version")

    def test_share_from_dispatches_to_folder_publish(self):
        with mock.patch.object(C.folder, "publish") as pub, \
             mock.patch.object(C, "open_session") as op, \
             mock.patch.object(C, "share") as sh_:
            out, _ = _call(["share", "hl-fits", "--from", "/x/results", "--title", "HL fits",
                            "--tag", "v1"])
        sh_.assert_not_called()
        pub.assert_called_once()
        a, k = pub.call_args
        self.assertIs(a[0], op.return_value)
        self.assertEqual((a[1], a[2]), (Path("/x/results"), "hl-fits"))
        self.assertEqual((k["title"], k["tag"], k["description"], k["wait"]),
                         ("HL fits", "v1", None, True))
        self.assertEqual(out, "")            # publish prints its own messages

    def test_share_from_passes_description_and_no_wait(self):
        with mock.patch.object(C.folder, "publish") as pub, \
             mock.patch.object(C, "open_session"):
            _call(["share", "n", "--from", "/x", "--title", "t",
                   "--description", "what it is", "--no-wait"])
        k = pub.call_args.kwargs
        self.assertEqual((k["description"], k["wait"]), ("what it is", False))

    def test_share_from_needs_name_title_and_dir(self):
        for argv in (["share", "--from", "/x", "--title", "t"],
                     ["share", "n", "--from", "/x"],
                     ["share", "n", "--from", "", "--title", "t"]):
            with mock.patch.object(C.folder, "publish") as pub, \
                 mock.patch.object(C, "open_session"):
                with self.assertRaises(SystemExit) as cm:
                    _call(argv)
            self.assertEqual(cm.exception.code, 1, argv)
            pub.assert_not_called()

    def test_share_from_refuses_repo_only_flags(self):
        for flag in (["--path", "a"], ["--allow-dirty"], ["--no-upstream"]):
            with mock.patch.object(C.folder, "publish") as pub, \
                 mock.patch.object(C, "open_session"):
                with self.assertRaises(SystemExit) as cm:
                    _call(["share", "n", "--from", "/x", "--title", "t", *flag])
            self.assertEqual(cm.exception.code, 1, flag)
            pub.assert_not_called()

    def test_share_from_bad_metadata_is_a_clean_error(self):
        # check_meta's CmfError reaches the user as "Error: ...", exit 1, and
        # the JWT-shaped string is never echoed
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(C, "open_session"), mock.patch("sys.stderr", err), \
             redirect_stdout(io.StringIO()):
            a = _parse(["share", "n", "--from", td, "--title", JWT, "--description", "d"])
            with self.assertRaises(SystemExit) as cm:
                a.func(a)
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("Error: the title contains a JWT-shaped string", err.getvalue())
        self.assertNotIn(JWT, err.getvalue())

    def _repo_share(self, argv, upstream="https://github.com/a/b"):
        with mock.patch.object(C, "share") as sh_, \
             mock.patch.object(C, "root", return_value=Path("/r")), \
             mock.patch.object(C, "upstream_url", return_value=upstream), \
             mock.patch.object(C, "open_session"):
            out, _ = _call(argv)
        return sh_, out

    def test_repo_share_sends_title_tag_and_upstream(self):
        sh_, out = self._repo_share(["share", "n", "--title", "T", "--tag", "v1"])
        self.assertEqual(sh_.call_args.kwargs["meta"],
                         {"title": "T", "description": None, "tag": "v1",
                          "upstream": "https://github.com/a/b"})
        self.assertIn("Recording upstream https://github.com/a/b (--no-upstream", out)
        # filled in by default, so a pending request with another upstream resumes
        self.assertEqual(set(sh_.call_args.kwargs["meta_defaults"]), {"upstream"})

    def test_refused_title_prints_no_upstream_notice(self):
        with mock.patch.object(C, "share") as sh_, \
             mock.patch.object(C, "root", return_value=Path("/r")), \
             mock.patch.object(C, "upstream_url", return_value="https://github.com/a/b"), \
             mock.patch.object(C, "open_session"):
            a = _parse(["share", "n", "--title", " padded "])
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), mock.patch("sys.stderr", err):
                with self.assertRaises(SystemExit):
                    a.func(a)
        sh_.assert_not_called()
        self.assertEqual(out.getvalue(), "")
        self.assertIn("Error: the title must be", err.getvalue())

    def test_share_from_missing_folder(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(C, "open_session"):
            missing = str(Path(td) / "nope")
            err = io.StringIO()
            a = _parse(["share", "n", "--from", missing, "--title", "T"])
            with redirect_stdout(io.StringIO()), mock.patch("sys.stderr", err):
                with self.assertRaises(SystemExit):
                    a.func(a)
        self.assertIn(f"Error: {missing} is not a directory", err.getvalue())
        self.assertNotIn("README", err.getvalue())

    def test_repo_share_passes_name_paths_and_flags(self):
        sh_, _ = self._repo_share(["share", "n", "--path", "a/", "--path", "b",
                                   "--no-wait", "--allow-dirty"], upstream=None)
        a, k = sh_.call_args
        self.assertEqual((a[1], a[2], a[3]), (Path("/r"), "n", ["a/", "b"]))
        self.assertEqual((k["wait"], k["allow_dirty"]), (False, True))

    def test_no_upstream(self):
        sh_, out = self._repo_share(["share", "n", "--no-upstream"])
        self.assertIsNone(sh_.call_args.kwargs["meta"].get("upstream"))
        self.assertNotIn("Recording upstream", out)
        self.assertFalse(sh_.call_args.kwargs["meta_defaults"])

    def test_no_https_origin_says_nothing(self):
        sh_, out = self._repo_share(["share"], upstream=None)
        self.assertIsNone(sh_.call_args.kwargs["meta"]["upstream"])
        self.assertIsNone(sh_.call_args.args[2])
        self.assertEqual(out, "")

    def test_clone_help_mentions_tags(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit):
            _parse(["clone", "-h"])
        self.assertIn("<login>/<name>[/<version or tag>]", out.getvalue())

    def _list(self, metas):
        s = mock.Mock()
        s.login.return_value = "alice"
        with mock.patch.object(C, "open_session", return_value=s), \
             mock.patch.object(C.index, "children", return_value=list(metas)), \
             mock.patch.object(C.index, "versions",
                               return_value=["20261201T000000Z-abc1234"]), \
             mock.patch.object(C.index, "share_yaml",
                               side_effect=lambda s, t, l, n, v: metas[n]):
            out, _ = _call(["shares"])
        return {l.split()[0]: l for l in out.splitlines()}

    def test_shares_shows_titles(self):
        lines = self._list({"fits": {"commit": "c" * 40, "title": "HL fits, 2019-2024",
                                     "outputs": [{"size": 2048}]},
                            "old": {"commit": "d" * 40, "outputs": []}})
        self.assertTrue(lines["alice/fits"].endswith("1 version  HL fits, 2019-2024"),
                        lines["alice/fits"])
        self.assertTrue(lines["alice/old"].endswith("1 version"), lines["alice/old"])

    def test_shares_skips_titles_cmfshare_would_refuse(self):
        # another user's SHARE.yaml reaches this terminal: no escape sequences
        lines = self._list({"odd": {"commit": "e" * 40, "title": ["not", "a", "str"]},
                            "esc": {"commit": "f" * 40, "title": "x\x1b[2Jy"}})
        self.assertTrue(lines["alice/odd"].endswith("1 version"), lines["alice/odd"])
        self.assertTrue(lines["alice/esc"].endswith("1 version"), lines["alice/esc"])

    def test_shares_filters_the_commit(self):
        lines = self._list({"ok": {"commit": "abcdef0123456789" * 2},
                            "esc": {"commit": "\x1b[2Jabcdef"},
                            "num": {"commit": 1234567},
                            "none": {}})
        self.assertEqual(lines["alice/ok"].split()[2], "abcdef012345")
        for n in ("esc", "num", "none"):
            self.assertEqual(lines[f"alice/{n}"].split("  ")[2], "?", lines[f"alice/{n}"])
        self.assertNotIn("\x1b", "".join(lines.values()))


if __name__ == "__main__":
    unittest.main()
