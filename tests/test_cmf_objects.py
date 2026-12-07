import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path

from fdp.cmf import CmfError
from fdp.cmf import objects as O
from cmf_helpers import make_repo, needs_tools, sh


def md5(text):
    return hashlib.md5(text.encode()).hexdigest()


@needs_tools
class TestHeadObjects(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.r = make_repo(Path(self.td.name) / "r", files={"a.txt": "a\n"},
                           dirs={"d": {"x": "x\n", "y": "y\n"}})

    def tearDown(self):
        self.td.cleanup()

    def test_files_then_dirs_with_entries_expanded(self):
        objs = O.head_objects(self.r)
        names = [o.md5 for o in objs]
        self.assertEqual(set(names[:3]), {md5("a\n"), md5("x\n"), md5("y\n")})
        self.assertTrue(names[3].endswith(".dir"))
        self.assertEqual(len(objs), 4)
        self.assertTrue(all(o.available for o in objs))

    def test_relpath_layout(self):
        o = O.Obj("d41d8cd98f00b204e9800998ecf8427e", Path("/nope"))
        self.assertEqual(o.relpath, "files/md5/d4/1d8cd98f00b204e9800998ecf8427e")

    def test_dvc_lock_outs_count(self):
        sh(["dvc", "stage", "add", "-q", "-n", "s", "-o", "out.txt",
            "echo out > out.txt"], self.r)
        sh(["dvc", "repro", "-q"], self.r)
        sh(["git", "add", "-A"], self.r)
        sh(["git", "commit", "-q", "-m", "stage"], self.r)
        self.assertIn(md5("out\n"), [o.md5 for o in O.head_objects(self.r)])

    def test_only_committed_state_counts(self):
        (self.r / "a.txt").write_text("new\n")
        sh(["dvc", "add", "-q", "a.txt"], self.r)
        self.assertNotIn(md5("new\n"), [o.md5 for o in O.head_objects(self.r)])

    def test_dir_missing_locally_is_listed_unexpanded(self):
        shutil.rmtree(self.r / ".dvc" / "cache")
        objs = O.head_objects(self.r)
        self.assertEqual(len(objs), 2)            # a.txt and d's .dir
        self.assertFalse(any(o.available for o in objs))

    def test_dvc2_format_is_refused(self):
        p = self.r / "a.txt.dvc"
        text = p.read_text()
        self.assertIn("hash: md5\n", text)
        p.write_text("\n".join(l for l in text.splitlines()
                               if l.strip() != "hash: md5") + "\n")
        sh(["git", "commit", "-q", "-am", "old"], self.r)
        with self.assertRaisesRegex(CmfError, "DVC 2"):
            O.head_objects(self.r)

    def test_unusual_file_names(self):
        for name, text in (("my file.txt", "sp\n"), ("café.txt", "ca\n")):
            (self.r / name).write_text(text)
            sh(["dvc", "add", "-q", name], self.r)
        sh(["git", "add", "-A"], self.r)
        sh(["git", "commit", "-q", "-m", "odd"], self.r)
        have = [o.md5 for o in O.head_objects(self.r)]
        self.assertIn(md5("sp\n"), have)
        self.assertIn(md5("ca\n"), have)

    def test_outs_dvc_push_skips_are_skipped(self):
        for name, flag in (("nc.txt", "cache"), ("pf.txt", "push")):
            (self.r / name).write_text(name + "\n")
            sh(["dvc", "add", "-q", name], self.r)
            with open(self.r / (name + ".dvc"), "a") as f:
                f.write(f"  {flag}: false\n")
        sh(["dvc", "stage", "add", "-q", "-n", "s", "-O", "o.txt",
            "echo o > o.txt"], self.r)
        sh(["dvc", "stage", "add", "-q", "-n", "t", "-o", "k.txt",
            "echo k > k.txt"], self.r)
        sh(["dvc", "repro", "-q"], self.r)
        sh(["git", "add", "-A"], self.r)
        sh(["git", "commit", "-q", "-m", "flags"], self.r)
        have = [o.md5 for o in O.head_objects(self.r)]
        for text in ("nc.txt\n", "pf.txt\n", "o\n"):
            self.assertNotIn(md5(text), have)
        self.assertIn(md5("k\n"), have)
        self.assertIn(md5("a\n"), have)


if __name__ == "__main__":
    unittest.main()
