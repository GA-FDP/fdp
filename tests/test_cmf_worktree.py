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


if __name__ == "__main__":
    unittest.main()
