import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from fdp.cmf import CmfError
from fdp.cmf import folder as F
from cmf_helpers import jwt, needs_tools


def tree(root, files):
    for rel, data in files.items():
        p = Path(root) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


class TestWalk(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.d = Path(self.td.name) / "results"
        tree(self.d, {"a.txt": b"A", "sub/b.txt": b"B", "empty": b""})

    def tearDown(self):
        self.td.cleanup()

    def test_entries_sorted_with_md5_and_stat(self):
        es = F.walk(self.d)
        self.assertEqual([e.relpath for e in es], ["a.txt", "empty", "sub/b.txt"])
        a = es[0]
        self.assertEqual(a.md5, hashlib.md5(b"A").hexdigest())
        self.assertEqual(a.size, 1)
        self.assertEqual(a.path, self.d / "a.txt")
        self.assertEqual(a.mtime_ns, os.stat(self.d / "a.txt").st_mtime_ns)

    def test_refuses_symlinks(self):
        (self.d / "link").symlink_to(self.d / "a.txt")
        with self.assertRaisesRegex(CmfError, "link.*symlink"):
            F.walk(self.d)

    def test_refuses_symlinked_dir(self):
        (self.d / "ld").symlink_to(self.d / "sub")
        with self.assertRaisesRegex(CmfError, "ld.*symlink"):
            F.walk(self.d)

    def test_refuses_fifo(self):
        os.mkfifo(self.d / "pipe")
        with self.assertRaisesRegex(CmfError, "pipe.*not a regular file"):
            F.walk(self.d)

    def test_refuses_a_repo(self):
        (self.d / ".git").mkdir()
        with self.assertRaisesRegex(CmfError, "repo.*fdp share.*inside it"):
            F.walk(self.d)

    def test_refuses_empty(self):
        e = Path(self.td.name) / "e"
        (e / "only-dirs").mkdir(parents=True)
        with self.assertRaisesRegex(CmfError, "no files"):
            F.walk(e)

    def test_refuses_not_a_dir(self):
        with self.assertRaisesRegex(CmfError, "not a directory"):
            F.walk(self.d / "a.txt")
        with self.assertRaisesRegex(CmfError, "no such directory"):
            F.walk(self.d / "nope")

    def test_refuses_jwt_in_content_even_across_chunks(self):
        tok = jwt(sub="alice").encode()
        tree(self.d, {"notes.txt": b"x" * (F._CHUNK - 20) + tok + b"\n"})
        with self.assertRaisesRegex(CmfError, "notes.txt"):
            F.walk(self.d)

    def test_refuses_bad_names(self):
        tree(self.d, {"bad\nname": b"x"})
        with self.assertRaisesRegex(CmfError, "bad path"):
            F.walk(self.d)

    def test_file_limit(self):
        old = F.MAX_FILES
        F.MAX_FILES = 2
        try:
            with self.assertRaisesRegex(CmfError, "more than 2 files"):
                F.walk(self.d)
        finally:
            F.MAX_FILES = old

    def test_changed(self):
        es = F.walk(self.d)
        self.assertEqual(F.changed(es), [])
        (self.d / "a.txt").write_bytes(b"AA")
        (self.d / "empty").unlink()
        self.assertEqual(F.changed(es), ["a.txt", "empty"])


class TestDirObject(unittest.TestCase):
    def test_format(self):
        es = [F.Entry("b", Path("/x/b"), 1, 0, "2" * 32), F.Entry("a", Path("/x/a"), 1, 0, "1" * 32)]
        body, name = F.dir_object(es)
        self.assertEqual(json.loads(body), [{"md5": "1" * 32, "relpath": "a"},
                                            {"md5": "2" * 32, "relpath": "b"}])
        self.assertEqual(name, hashlib.md5(body).hexdigest() + ".dir")

    @needs_tools
    def test_matches_dvc_add(self):
        with tempfile.TemporaryDirectory() as td:
            r = Path(td)
            tree(r / "data", {"a.txt": b"A", "sub/b.txt": b"B", "empty": b"",
                              "ünï code.txt": b"U"})
            subprocess.run(["git", "init", "-q"], cwd=r, check=True)
            subprocess.run(["dvc", "init", "-q"], cwd=r, check=True)
            subprocess.run(["dvc", "add", "-q", "data"], cwd=r, check=True)
            es = F.walk(r / "data")
            body, name = F.dir_object(es)
            self.assertEqual(F.dvc_file(name, es), (r / "data.dvc").read_text())
            cached = r / ".dvc" / "cache" / "files" / "md5" / name[:2] / name[2:]
            self.assertEqual(cached.read_bytes(), body)


if __name__ == "__main__":
    unittest.main()
