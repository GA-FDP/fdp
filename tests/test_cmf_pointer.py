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

    def test_without_cmflib_says_so(self):
        (self.repo / "mlmd").write_bytes(b"")
        with self._avail(False):
            self.assertFalse(pointer.refresh(self.repo, self.say.append))
        self.assertIn("cmflib", self.say[0])

    def test_read_committed_and_bad_lines(self):
        (self.repo / ".fdp").mkdir()
        (self.repo / ".fdp" / "pipelines").write_text(f"{H}\n../etc\n\n")
        sh(["git", "add", ".fdp/pipelines"], self.repo)
        sh(["git", "commit", "-q", "-m", "p"], self.repo)
        names, bad = pointer.read_committed(self.repo)
        self.assertEqual((names, bad), ([H], ["../etc"]))

    def test_read_committed_absent(self):
        self.assertEqual(pointer.read_committed(self.repo), (None, []))


if __name__ == "__main__":
    unittest.main()
