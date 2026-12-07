import tempfile
import unittest
from pathlib import Path

from fdp.cmf import CmfError
from fdp.cmf import repo as R
from cmf_helpers import make_repo, needs_tools, sh


@needs_tools
class TestRepo(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.r = make_repo(Path(self.td.name) / "r", files={"a.txt": "a\n"})

    def tearDown(self):
        self.td.cleanup()

    def test_root_from_a_subdirectory(self):
        (self.r / "sub").mkdir()
        self.assertEqual(R.root(self.r / "sub"), self.r.resolve())

    def test_root_outside_git(self):
        with self.assertRaisesRegex(CmfError, "not inside a git repository"):
            R.root(self.td.name)

    def test_root_without_dvc(self):
        p = Path(self.td.name) / "plain"
        p.mkdir()
        sh(["git", "init", "-q"], p)
        with self.assertRaisesRegex(CmfError, "run `fdp init`"):
            R.root(p)

    def test_clean_repo_is_not_dirty(self):
        self.assertEqual(R.tracked_dirty(self.r), [])

    def test_changed_output_is_dirty(self):
        (self.r / "a.txt").write_text("changed\n")
        self.assertEqual(R.tracked_dirty(self.r), ["a.txt"])

    def test_readded_output_not_committed_is_dirty(self):
        (self.r / "a.txt").write_text("changed\n")
        sh(["dvc", "add", "-q", "a.txt"], self.r)
        self.assertIn("a.txt.dvc", R.tracked_dirty(self.r))

    def test_code_edits_and_untracked_files_are_not_dirty(self):
        (self.r / "notes.md").write_text("scratch\n")
        self.assertEqual(R.tracked_dirty(self.r), [])

    def test_renamed_tracking_file_is_dirty(self):
        (self.r / "sub").mkdir()
        sh(["git", "mv", "a.txt.dvc", "sub/a.txt.dvc"], self.r)
        self.assertTrue(R.tracked_dirty(self.r))

    def test_quoted_path_is_dirty(self):
        r = make_repo(Path(self.td.name) / "q", files={"my file.txt": "x\n"})
        sh(["git", "rm", "-q", "--cached", "my file.txt.dvc"], r)
        self.assertIn("my file.txt.dvc", R.tracked_dirty(r))

    def test_upstream_none_then_set(self):
        self.assertIsNone(R.upstream(self.r))
        bare = Path(self.td.name) / "bare.git"
        sh(["git", "init", "-q", "--bare", str(bare)], self.td.name)
        sh(["git", "remote", "add", "origin", str(bare)], self.r)
        sh(["git", "push", "-q", "-u", "origin", "main"], self.r)
        self.assertEqual(R.upstream(self.r), "origin/main")

    def test_config_roundtrip(self):
        self.assertIsNone(R.config_get(self.r, R.SHARE_KEY))
        R.config_set(self.r, R.SHARE_KEY, "alice/wf")
        self.assertEqual(R.config_get(self.r, R.SHARE_KEY), "alice/wf")
        R.config_unset(self.r, R.SHARE_KEY)
        self.assertIsNone(R.config_get(self.r, R.SHARE_KEY))

    def test_failed_command_message_hides_tokens(self):
        from cmf_helpers import READ
        with self.assertRaises(CmfError) as cm:
            R.run(["git", "show", f"HEAD:{READ}"], self.r)
        self.assertNotIn(READ, str(cm.exception))

    def test_jwt_in_staged_diff(self):
        from cmf_helpers import READ
        (self.r / "notes.md").write_text(f"token: {READ}\n")
        self.assertEqual(R.jwt_in_diff(self.r), [])          # not staged yet
        sh(["git", "add", "notes.md"], self.r)
        self.assertEqual(R.jwt_in_diff(self.r), ["notes.md"])

    def test_jwt_in_a_quoted_name_and_after_a_plus_plus_line(self):
        from cmf_helpers import READ
        (self.r / "\u00e9t\u00e9.md").write_text(f"{READ}\n")
        (self.r / "pp.md").write_text(f"++ x\n{READ}\n")
        (self.r / "with space.md").write_text(f"{READ}\n")
        sh(["git", "add", "-A"], self.r)
        self.assertEqual(R.jwt_in_diff(self.r),
                         sorted(["\u00e9t\u00e9.md", "pp.md", "with space.md"]))

    def test_jwt_in_worktree_diff_only_when_asked(self):
        from cmf_helpers import READ
        (self.r / ".gitignore").write_text(f"# {READ}\n", encoding="utf-8")
        sh(["git", "add", ".gitignore"], self.r)
        sh(["git", "commit", "-q", "-m", "x"], self.r)
        (self.r / ".gitignore").write_text(f"# {READ}\n# {READ}\n")
        self.assertEqual(R.jwt_in_diff(self.r), [])
        self.assertEqual(R.jwt_in_diff(self.r, worktree=True), [".gitignore"])


if __name__ == "__main__":
    unittest.main()
