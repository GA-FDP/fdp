import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from fdp.cmf import pointer
from cmf_helpers import make_repo, needs_tools, sh

H = "hello-0123456789ab"
S = "shot-scan-a81e0c55d2f7"


@needs_tools
class TestPointer(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.repo = make_repo(Path(self.td.name) / "r", files={"a.txt": "a\n"})
        self.say = []

    def _ids(self, *names):
        return mock.patch.object(pointer.cmfapi, "ensure_identities",
                                 return_value=[NS(label=n.rsplit("-", 1)[0], server_name=n,
                                                  uuid="0" * 32) for n in names])

    def _avail(self, ok=True):
        return mock.patch.object(pointer.cmfapi, "available", return_value=ok)

    def test_no_mlmd_leaves_file_alone(self):
        with self._avail():
            self.assertFalse(pointer.refresh(self.repo, self.say.append))
        self.assertFalse((self.repo / ".fdp" / "pipelines").exists())

    def test_writes_sorted_names(self):
        (self.repo / "mlmd").write_bytes(b"")
        with self._avail(), self._ids(S, H):
            self.assertTrue(pointer.refresh(self.repo, self.say.append))
        self.assertEqual((self.repo / ".fdp" / "pipelines").read_text(), f"{H}\n{S}\n")

    def test_keeps_names_already_listed(self):
        (self.repo / ".fdp").mkdir()
        (self.repo / ".fdp" / "pipelines").write_text(f"{S}\n")
        (self.repo / "mlmd").write_bytes(b"")
        with self._avail(), self._ids(H):
            pointer.refresh(self.repo, self.say.append)
        self.assertEqual(pointer.read_worktree(self.repo), [H, S])

    def test_unchanged_returns_false(self):
        (self.repo / "mlmd").write_bytes(b"")
        with self._avail(), self._ids(H):
            pointer.refresh(self.repo, self.say.append)
            self.assertFalse(pointer.refresh(self.repo, self.say.append))

    def gitignore(self):
        return (self.repo / ".gitignore").read_text()

    def test_ignore_mlmd_creates_gitignore(self):
        (self.repo / ".gitignore").unlink(missing_ok=True)
        self.assertTrue(pointer.ignore_mlmd(self.repo))
        self.assertEqual(self.gitignore(), "/mlmd\n")
        self.assertFalse(pointer.ignore_mlmd(self.repo))
        self.assertEqual(self.gitignore(), "/mlmd\n")

    def test_ignore_mlmd_keeps_content_and_fixes_missing_newline(self):
        (self.repo / ".gitignore").write_text("/a.txt\n*.tmp")
        self.assertTrue(pointer.ignore_mlmd(self.repo))
        self.assertEqual(self.gitignore(), "/a.txt\n*.tmp\n/mlmd\n")

    def test_ignore_mlmd_keeps_crlf(self):
        (self.repo / ".gitignore").write_bytes(b"/a.txt\r\n")
        self.assertTrue(pointer.ignore_mlmd(self.repo))
        self.assertEqual((self.repo / ".gitignore").read_bytes(), b"/a.txt\r\n/mlmd\r\n")

    def test_ignore_mlmd_accepts_existing_spellings(self):
        for text in ("mlmd\n", "/mlmd\n", "x\r\n/mlmd\r\n", "/mlmd"):
            (self.repo / ".gitignore").write_bytes(text.encode())
            self.assertFalse(pointer.ignore_mlmd(self.repo), text)
            self.assertEqual((self.repo / ".gitignore").read_bytes(), text.encode())

    def test_refresh_on_old_repo_ignores_mlmd_once(self):
        before = self.gitignore()
        self.assertNotIn("/mlmd", before.split("\n"))
        (self.repo / "mlmd").write_bytes(b"")
        with self._avail(), self._ids(H):
            pointer.refresh(self.repo, self.say.append)
            pointer.refresh(self.repo, self.say.append)
        self.assertEqual(self.gitignore(), before + "/mlmd\n")
        self.assertNotIn("mlmd", sh(["git", "status", "--porcelain", "--untracked-files=all"],
                                    self.repo).replace(".gitignore", ""))

    def test_refresh_without_cmflib_still_ignores_mlmd(self):
        (self.repo / "mlmd").write_bytes(b"")
        with self._avail(False):
            pointer.refresh(self.repo, self.say.append)
        self.assertIn("/mlmd", self.gitignore().split("\n"))

    def test_without_cmflib_says_so(self):
        (self.repo / "mlmd").write_bytes(b"")
        with self._avail(False):
            self.assertFalse(pointer.refresh(self.repo, self.say.append))
        self.assertIn("cmflib with metadata push/pull (ga-fdp cmflib 0.2.0 or later) "
                      "not found", self.say[0])

    def test_read_committed_and_bad_lines(self):
        (self.repo / ".fdp").mkdir()
        (self.repo / ".fdp" / "pipelines").write_text(f"{H}\n bad\n\n")
        sh(["git", "add", ".fdp/pipelines"], self.repo)
        sh(["git", "commit", "-q", "-m", "p"], self.repo)
        names, bad = pointer.read_committed(self.repo)
        self.assertEqual((names, bad), ([H], [" bad"]))

    def test_mlmd_read_error_is_a_note(self):
        (self.repo / "mlmd").write_bytes(b"")
        jwt = "eyJ" + "a" * 20 + "." + "b" * 20 + "." + "c" * 20
        boom = mock.patch.object(pointer.cmfapi, "ensure_identities",
                                 side_effect=RuntimeError(f"bad {jwt}\nsecond line"))
        with self._avail(), boom:
            self.assertFalse(pointer.refresh(self.repo, self.say.append))
        self.assertEqual(len(self.say), 1)
        self.assertTrue(self.say[0].startswith("note: could not read pipelines from mlmd (bad "))
        self.assertTrue(self.say[0].endswith("); .fdp/pipelines not updated"))
        self.assertNotIn(jwt, self.say[0])
        self.assertNotIn("second line", self.say[0])
        self.assertFalse((self.repo / ".fdp" / "pipelines").exists())

    def test_bare_stock_names_are_kept(self):
        (self.repo / "mlmd").write_bytes(b"")
        with self._avail(), self._ids("my pipeline", H):
            self.assertTrue(pointer.refresh(self.repo, self.say.append))
        self.assertEqual(pointer.read_worktree(self.repo), [H, "my pipeline"])

    def test_unlistable_name_is_skipped_with_a_note(self):
        (self.repo / "mlmd").write_bytes(b"")
        with self._avail(), self._ids("two\nlines", H):
            self.assertTrue(pointer.refresh(self.repo, self.say.append))
        self.assertEqual((self.repo / ".fdp" / "pipelines").read_text(), f"{H}\n")
        self.assertIn("'two\\nlines'", self.say[0])

    def test_name_rules(self):
        for ok in (S, "my pipeline", "Hello", "x" * 256, "a#b"):
            self.assertTrue(pointer.valid_name(ok), ok)
        for bad in ("", " lead", "trail ", "#c", "x" * 257, "a\tb", "a\x00b", "a\x7fb",
                    "a\x1fb"):
            self.assertFalse(pointer.valid_name(bad), repr(bad))

    def test_comments_and_blanks_skipped(self):
        (self.repo / ".fdp").mkdir()
        (self.repo / ".fdp" / "pipelines").write_text(
            f"# written by fdp\n\n{H}\n   \nmy pipeline\n x\n")
        sh(["git", "add", ".fdp/pipelines"], self.repo)
        sh(["git", "commit", "-q", "-m", "p"], self.repo)
        self.assertEqual(pointer.read_committed(self.repo), ([H, "my pipeline"], [" x"]))
        self.assertEqual(pointer.read_worktree(self.repo), [H, "my pipeline"])

    def test_read_committed_absent(self):
        self.assertEqual(pointer.read_committed(self.repo), (None, []))


if __name__ == "__main__":
    unittest.main()
