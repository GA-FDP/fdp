import tempfile
import unittest
from pathlib import Path

from fdp.cmf import CmfError
from fdp.cmf import mlmdread
from cmf_mlmd_fixture import build

A = "a" * 32
B = "b" * 32
C = "c" * 32
D = "d" * 32 + ".dir"


class TestMlmdRead(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.mlmd = build(Path(self.td.name) / "mlmd", {
            "hello": [{"uris": [A, D, "1b4e28ba-2fa1-11d2-883f-0016d3cca427"],
                       "commits": ("1" * 40, "2" * 40)},
                      {"uris": [A, ""], "commits": ("2" * 40, "3" * 40)}],
            "other": [{"uris": [B], "commits": ("4" * 40, "4" * 40)}],
        })

    def test_artifact_md5s_are_per_pipeline_and_only_dvc_hashes(self):
        self.assertEqual(mlmdread.artifact_md5s(self.mlmd, "hello"), {A, D})
        self.assertEqual(mlmdread.artifact_md5s(self.mlmd, "other"), {B})

    def test_commits(self):
        self.assertEqual(mlmdread.commits(self.mlmd, "hello"),
                         {"1" * 40, "2" * 40, "3" * 40})

    def test_unknown_pipeline_is_empty(self):
        self.assertEqual(mlmdread.artifact_md5s(self.mlmd, "nope"), set())

    def test_not_an_mlmd(self):
        bad = Path(self.td.name) / "bad"
        bad.write_text("not sqlite")
        with self.assertRaises(CmfError):
            mlmdread.artifact_md5s(bad, "hello")

    def test_attributed_only_artifacts_are_included(self):
        mlmd = build(Path(self.td.name) / "attr", {
            "p": [{"uris": [A], "attributed": [C, "not-an-md5"]}]})
        self.assertEqual(mlmdread.artifact_md5s(mlmd, "p"), {A, C})

    def test_path_with_uri_special_characters(self):
        d = Path(self.td.name) / "a#b?c%20d"
        d.mkdir()
        mlmd = build(d / "mlmd", {"p": [{"uris": [B]}]})
        self.assertEqual(mlmdread.artifact_md5s(mlmd, "p"), {B})

    def test_opens_read_only(self):
        before = self.mlmd.stat().st_mtime_ns
        mlmdread.artifact_md5s(self.mlmd, "hello")
        self.assertEqual(self.mlmd.stat().st_mtime_ns, before)


if __name__ == "__main__":
    unittest.main()
