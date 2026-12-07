import hashlib
import json
import os
import shutil
import signal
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
        with self.assertRaisesRegex(CmfError, r"\.git: the folder contains a repository \(\.git\)"):
            F.walk(self.d)

    def test_refuses_hg(self):
        (self.d / "sub" / ".hg").mkdir()
        with self.assertRaisesRegex(CmfError, r"sub/\.hg: the folder contains a repository"):
            F.walk(self.d)

    def test_refuses_dvcignore_at_any_depth(self):
        tree(self.d, {"sub/.dvcignore": b"x"})
        with self.assertRaisesRegex(CmfError, r"sub/\.dvcignore: .dvcignore files cannot"):
            F.walk(self.d)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_unreadable_dir(self):
        os.chmod(self.d / "sub", 0)
        try:
            with self.assertRaisesRegex(CmfError, "sub: cannot read directory"):
                F.walk(self.d)
        finally:
            os.chmod(self.d / "sub", 0o755)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_unreadable_file(self):
        os.chmod(self.d / "a.txt", 0)
        try:
            with self.assertRaisesRegex(CmfError, "a.txt: cannot read"):
                F.walk(self.d)
        finally:
            os.chmod(self.d / "a.txt", 0o644)

    def test_fifo_swapped_in_before_hashing_does_not_hang(self):
        orig = F._scan

        def swap(path, rel):
            if rel == "a.txt":
                os.unlink(path)
                os.mkfifo(path)
            return orig(path, rel)

        def boom(*_):
            raise AssertionError("walk hung on a FIFO")

        F._scan = swap
        old = signal.signal(signal.SIGALRM, boom)
        signal.alarm(10)
        try:
            with self.assertRaisesRegex(CmfError, "a.txt is not a regular file"):
                F.walk(self.d)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
            F._scan = orig

    def test_symlink_swapped_in_before_hashing_is_refused(self):
        orig = F._scan

        def swap(path, rel):
            if rel == "a.txt":
                os.unlink(path)
                os.symlink(self.d / "sub" / "b.txt", path)
            return orig(path, rel)

        F._scan = swap
        try:
            with self.assertRaisesRegex(CmfError, "a.txt is a symlink"):
                F.walk(self.d)
        finally:
            F._scan = orig

    def test_top_symlink_is_followed(self):
        link = Path(self.td.name) / "proj"
        link.symlink_to(self.d)
        es = F.walk(link)
        self.assertEqual([e.relpath for e in es], ["a.txt", "empty", "sub/b.txt"])

    def test_long_jwt_across_chunk_boundary(self):
        tok = jwt(sub="a" * 4500).encode()
        self.assertGreater(len(tok), 6000)
        tree(self.d, {"big.txt": b"x" * (F._CHUNK - 3000) + tok})
        with self.assertRaisesRegex(CmfError, "big.txt"):
            F.walk(self.d)

    def test_refuses_jwt_shaped_name(self):
        name = jwt(sub="alice")
        tree(self.d, {name: b"x"})
        with self.assertRaisesRegex(CmfError, "JWT-shaped file name"):
            F.walk(self.d)

    def test_refuses_non_utf8_name(self):
        try:
            with open(os.path.join(os.fsencode(self.d), b"bad\xff"), "wb") as fh:
                fh.write(b"x")
        except OSError:
            self.skipTest("filesystem refuses the name")
        with self.assertRaisesRegex(CmfError, "not valid UTF-8"):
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

    def _replace_same_mtime(self, rel):
        p = self.d / rel
        old = os.stat(p)
        tmp = self.d / "tmp-new"
        tmp.write_bytes(b"Z" * old.st_size)
        os.utime(tmp, ns=(old.st_atime_ns, old.st_mtime_ns))
        os.replace(tmp, p)

    def test_changed_flags_same_size_same_mtime_replace(self):
        es = F.walk(self.d)
        self._replace_same_mtime("a.txt")
        self.assertEqual(F.changed(es), ["a.txt"])

    def test_changed_flags_symlink_swap(self):
        es = F.walk(self.d)
        (self.d / "a.txt").unlink()
        (self.d / "a.txt").symlink_to(self.d / "sub" / "b.txt")
        self.assertEqual(F.changed(es), ["a.txt"])

    def test_changed_flags_dir_replaced_by_file(self):
        es = F.walk(self.d)
        shutil.rmtree(self.d / "sub")
        (self.d / "sub").write_bytes(b"f")
        self.assertEqual(F.changed(es), ["sub/b.txt"])

    def test_open_entry_accepts_unchanged(self):
        e = F.walk(self.d)[0]
        fd = F.open_entry(e)
        try:
            self.assertEqual(os.read(fd, 10), b"A")
        finally:
            os.close(fd)

    def test_open_entry_refuses_symlink_swap(self):
        es = F.walk(self.d)
        (self.d / "a.txt").unlink()
        (self.d / "a.txt").symlink_to(self.d / "sub" / "b.txt")
        with self.assertRaisesRegex(CmfError, "a.txt changed since it was hashed; run it again"):
            F.open_entry(es[0])

    def test_open_entry_refuses_same_mtime_replace(self):
        es = F.walk(self.d)
        self._replace_same_mtime("a.txt")
        with self.assertRaisesRegex(CmfError, "changed since it was hashed"):
            F.open_entry(es[0])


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
                              "ünï code.txt": b"U",
                              "a-b": b"1", "a/b": b"2", "a0": b"3"})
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
