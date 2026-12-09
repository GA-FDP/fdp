"""fdp push/pull/clone: CMF metadata after the data, and --no-metadata."""
import io
import shlex
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from fdp import cli
from fdp.cmf import CmfError
from fdp.cmf import commands as C
from cmf_helpers import READ, fake_session, make_repo, needs_tools, no_token_in_tree, sh
from cmf_fake_origin import FakeOrigin

LOC = NS(kind="cmf_server", name="main", url="https://cmf.example.org",
         device_client_id=None)


@needs_tools
class TestMetadataVerbs(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        t = Path(self.td.name)
        self.origin = FakeOrigin(t / "root")
        self.addCleanup(self.origin.close)
        self.s = replace(fake_session(self.origin.url), cmf_server=LOC)
        self.repo = make_repo(t / "r", files={"a.txt": "a\n"})
        script = t / "tok.py"
        script.write_text(f"print({READ!r})\n")
        for name, value in (("open_session", self.s),
                            ("token_command",
                             f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}")):
            p = mock.patch.object(C, name, return_value=value)
            p.start(); self.addCleanup(p.stop)
        self.push_all = mock.patch.object(C.metadata, "push_all", return_value=True)
        self.pull_all = mock.patch.object(C.metadata, "pull_all", return_value=True)
        self.mpush = self.push_all.start(); self.addCleanup(self.push_all.stop)
        self.mpull = self.pull_all.start(); self.addCleanup(self.pull_all.stop)

    def _run(self, fn, cwd, **kw):
        with redirect_stdout(io.StringIO()) as out:
            fn(NS(device=None, **kw), cwd=cwd)
        return out.getvalue()

    def test_push_sends_metadata_after_data(self):
        order = []
        real_upload = C.upload
        with mock.patch.object(C, "upload",
                               side_effect=lambda *a, **k: (order.append("data"),
                                                            real_upload(*a, **k))[1]):
            self.mpush.side_effect = lambda *a, **k: order.append("metadata") or True
            self._run(C.do_push, self.repo, no_metadata=False)
        self.mpush.assert_called_once()
        self.assertIs(self.mpush.call_args.args[1], self.s)
        self.assertEqual(order, ["data", "metadata"])

    def test_failed_upload_sends_no_metadata(self):
        with mock.patch.object(C, "upload", side_effect=CmfError("upload failed")):
            with self.assertRaises(CmfError):
                self._run(C.do_push, self.repo, no_metadata=False)
        self.mpush.assert_not_called()

    def test_failed_git_push_sends_no_metadata(self):
        bare = Path(self.td.name) / "hub.git"
        sh(["git", "init", "-q", "--bare", str(bare)], self.td.name)
        sh(["git", "remote", "add", "origin", str(bare)], self.repo)
        sh(["git", "push", "-q", "-u", "origin", "HEAD"], self.repo)
        hook = bare / "hooks" / "pre-receive"        # the remote now rejects pushes
        hook.write_text("#!/bin/sh\necho rejected >&2\nexit 1\n")
        hook.chmod(0o755)
        sh(["git", "commit", "-q", "--allow-empty", "-m", "more"], self.repo)
        with self.assertRaises(CmfError) as cm:
            self._run(C.do_push, self.repo, no_metadata=False)
        self.assertIn("`git push` failed", str(cm.exception))
        self.mpush.assert_not_called()

    def test_push_no_metadata(self):
        out = self._run(C.do_push, self.repo, no_metadata=True)
        self.mpush.assert_not_called()
        self.assertIn("Metadata: skipped (--no-metadata)", out)

    def test_push_metadata_failure_exits_nonzero_saying_data_is_stored(self):
        self.mpush.return_value = False
        with self.assertRaises(CmfError) as cm:
            self._run(C.do_push, self.repo, no_metadata=False)
        self.assertIn("data is in the store", str(cm.exception))
        self.assertIn("fdp push", str(cm.exception))

    def test_push_without_upstream_still_sends_metadata(self):
        out = self._run(C.do_push, self.repo, no_metadata=False)
        self.assertIn("No upstream branch", out)
        self.mpush.assert_called_once()

    def test_rerun_retries_only_metadata(self):
        self._run(C.do_push, self.repo, no_metadata=False)
        out = self._run(C.do_push, self.repo, no_metadata=False)
        self.assertIn("0 of", out)
        self.assertEqual(self.mpush.call_count, 2)

    def test_pull_fetches_metadata_after_data(self):
        self._run(C.do_push, self.repo, no_metadata=True)
        order = []
        real_pull = C._pull
        with mock.patch.object(C, "_pull",
                               side_effect=lambda *a, **k: (order.append("data"),
                                                            real_pull(*a, **k))[1]):
            self.mpull.side_effect = lambda *a, **k: order.append("metadata") or True
            self._run(C.do_pull, self.repo, targets=[], no_metadata=False)
        self.mpull.assert_called_once()
        self.assertIs(self.mpull.call_args.args[1], self.s)
        self.assertEqual(order, ["data", "metadata"])

    def test_pull_no_metadata(self):
        self._run(C.do_push, self.repo, no_metadata=True)
        out = self._run(C.do_pull, self.repo, targets=[], no_metadata=True)
        self.mpull.assert_not_called()
        self.assertIn("Metadata: skipped (--no-metadata)", out)

    def test_pull_metadata_failure_keeps_data_and_exits_nonzero(self):
        self._run(C.do_push, self.repo, no_metadata=True)
        self.mpull.return_value = False
        with self.assertRaises(CmfError) as cm:
            self._run(C.do_pull, self.repo, targets=[], no_metadata=False)
        self.assertIn("data is pulled", str(cm.exception))
        self.assertIn("fdp pull", str(cm.exception))
        self.assertEqual((self.repo / "a.txt").read_text(), "a\n")

    def test_clone_fetches_metadata_unless_told_not_to(self):
        self._run(C.do_push, self.repo, no_metadata=True)
        bare = Path(self.td.name) / "hub.git"
        sh(["git", "clone", "-q", "--bare", str(self.repo), str(bare)], self.td.name)
        self._run(C.do_clone, self.td.name, source=str(bare), dir="c1",
                  no_pull=False, no_metadata=False)
        self.assertEqual(self.mpull.call_count, 1)
        repo_arg, session_arg = self.mpull.call_args.args[:2]
        self.assertEqual(Path(repo_arg).resolve(),
                         (Path(self.td.name) / "c1").resolve())
        self.assertEqual(Path(repo_arg), C.root(Path(self.td.name) / "c1"))
        self.assertIs(session_arg, self.s)
        out = self._run(C.do_clone, self.td.name, source=str(bare), dir="c2",
                        no_pull=False, no_metadata=True)
        self.assertIn("Metadata: skipped (--no-metadata)", out)
        self._run(C.do_clone, self.td.name, source=str(bare), dir="c3",
                  no_pull=True, no_metadata=False)
        self.assertEqual(self.mpull.call_count, 1)

    def test_clone_metadata_failure_says_cloned_and_exits_nonzero(self):
        self._run(C.do_push, self.repo, no_metadata=True)
        bare = Path(self.td.name) / "hub.git"
        sh(["git", "clone", "-q", "--bare", str(self.repo), str(bare)], self.td.name)
        self.mpull.return_value = False
        self.mpull.side_effect = lambda *a, **k: print("Metadata: failed") or False
        with self.assertRaises(CmfError) as cm:
            with redirect_stdout(io.StringIO()) as out:
                C.do_clone(NS(device=None, source=str(bare), dir="c1",
                              no_pull=False, no_metadata=False), cwd=self.td.name)
        text = out.getvalue()
        self.assertEqual(text.count("Cloned into"), 1)
        self.assertLess(text.index("Cloned into"), text.index("Metadata"))
        self.assertIn("some metadata was not pulled", str(cm.exception))
        self.assertIn("fdp pull", str(cm.exception))
        self.assertEqual((Path(self.td.name) / "c1" / "a.txt").read_text(), "a\n")

    def test_flags_parse(self):
        p = cli.build_parser()
        for argv in (["push", "--no-metadata"], ["pull", "--no-metadata"],
                     ["clone", "x", "--no-metadata"]):
            self.assertTrue(p.parse_args(argv).no_metadata)
        for argv in (["push"], ["pull"], ["clone", "x"]):
            self.assertFalse(p.parse_args(argv).no_metadata)

    def test_no_token_in_repo(self):
        self._run(C.do_push, self.repo, no_metadata=False)
        self.assertEqual(no_token_in_tree(self.repo), [])


if __name__ == "__main__":
    unittest.main()
