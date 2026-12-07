import tempfile
import unittest
from pathlib import Path

from fdp.cmf import CmfError
from fdp.cmf import worktree as W
from cmf_helpers import READ, fake_session, make_repo, needs_tools, sh

SESSION = fake_session("http://127.0.0.1:9")      # init and status never connect


def quiet(*_):
    pass


@needs_tools
class TestInit(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.t = Path(self.td.name)

    def remote_cmd(self, repo):
        return sh(["dvc", "config", "--local", "remote.fdp.bearer_token_command"], repo).strip()

    def test_empty_directory(self):
        d = self.t / "new"
        d.mkdir()
        top = W.init(d, SESSION, say=quiet)
        self.assertEqual(top, d.resolve())
        self.assertTrue((d / ".git").is_dir() and (d / ".dvc").is_dir())
        self.assertTrue(self.remote_cmd(d).endswith(" token"))
        self.assertIn(".dvc/config", sh(["git", "status", "--porcelain"], d))   # staged, not committed

    def test_git_repo_without_dvc(self):
        d = self.t / "g"
        d.mkdir()
        sh(["git", "init", "-q"], d)
        W.init(d, SESSION, say=quiet)
        self.assertTrue((d / ".dvc").is_dir())

    def test_existing_repo_from_a_subdirectory_and_twice(self):
        r = make_repo(self.t / "r", files={"a.txt": "a\n"})
        (r / "sub").mkdir()
        self.assertEqual(W.init(r / "sub", SESSION, say=quiet), r.resolve())
        before = sh(["git", "status", "--porcelain"], r)
        W.init(r, SESSION, say=quiet)
        self.assertEqual(sh(["git", "status", "--porcelain"], r), before)
        self.assertFalse((r / "sub" / ".dvc").exists())


@needs_tools
class TestAdd(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.r = make_repo(Path(self.td.name) / "r", files={"a.txt": "a\n"})
        self.said = []

    def add(self, *paths, cwd=None):
        W.add(cwd or self.r, list(paths), say=self.said.append)

    def staged(self):
        return sh(["git", "diff", "--cached", "--name-only"], self.r).split()

    def test_file(self):
        (self.r / "fit.h5").write_bytes(b"x" * 2000)
        self.add("fit.h5")
        self.assertIn("fit.h5.dvc", self.staged())
        self.assertIn(".gitignore", self.staged())
        self.assertIn("data: fit.h5 (2.0 KB)", self.said)

    def test_directory_from_a_subdirectory(self):
        (self.r / "sub" / "scans").mkdir(parents=True)
        (self.r / "sub" / "scans" / "s1").write_text("1\n")
        self.add("scans", cwd=self.r / "sub")
        self.assertIn("sub/scans.dvc", self.staged())
        self.assertIn("sub/.gitignore", self.staged())

    def test_file_already_in_git_becomes_data(self):
        (self.r / "big.bin").write_bytes(b"\0" * 100)
        sh(["git", "add", "big.bin"], self.r)
        sh(["git", "commit", "-q", "-m", "oops"], self.r)
        self.add("big.bin")
        self.assertEqual(sh(["git", "ls-files", "big.bin"], self.r), "")
        self.assertIn("big.bin.dvc", self.staged())
        self.assertTrue(any("was in git; it is now data" in m for m in self.said))

    def test_code_file_warns_and_is_added(self):
        (self.r / "fit.py").write_text("print(1)\n")
        self.add("fit.py")
        self.assertIn("fit.py.dvc", self.staged())
        self.assertTrue(any("looks like code" in m for m in self.said))

    def test_changed_data_again_records_a_new_version(self):
        (self.r / "a.txt").write_text("changed\n")
        self.add("a.txt")
        self.assertIn("a.txt.dvc", self.staged())

    def test_pipeline_output_is_refused(self):
        (self.r / "dvc.yaml").write_text(
            "stages:\n  gen:\n    cmd: echo g > out.txt\n    outs:\n    - out.txt\n")
        sh(["dvc", "repro", "-q"], self.r)
        (self.r / "out.txt").write_text("edited\n")
        with self.assertRaisesRegex(CmfError, "produced by stage 'gen'.*dvc repro"):
            self.add("out.txt")

    def test_missing_path_and_outside_the_repo(self):
        with self.assertRaisesRegex(CmfError, "no such file"):
            self.add("nope.h5")
        outside = Path(self.td.name) / "outside.h5"
        outside.write_text("x")
        with self.assertRaisesRegex(CmfError, "outside the repository"):
            self.add(str(outside))

    def test_failed_dvc_add_puts_the_file_back_in_git(self):
        (self.r / "keep.txt").write_text("k\n")
        sh(["git", "add", "keep.txt"], self.r)
        sh(["git", "commit", "-q", "-m", "k"], self.r)
        real = W.run

        def failing(args, cwd, **kw):
            if args[:2] == ["dvc", "add"]:
                return real(["false"], cwd, check=False)
            return real(args, cwd, **kw)
        from unittest import mock
        with mock.patch.object(W, "run", failing):
            with self.assertRaises(CmfError):
                self.add("keep.txt")
        self.assertEqual(sh(["git", "ls-files", "keep.txt"], self.r).strip(), "keep.txt")
        self.assertEqual(sh(["git", "status", "--porcelain", "keep.txt"], self.r), "")


if __name__ == "__main__":
    unittest.main()
