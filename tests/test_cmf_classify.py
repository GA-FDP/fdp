import os
import tempfile
import unittest
from pathlib import Path

from fdp.cmf import CmfError
from fdp.cmf import classify as K
from cmf_helpers import make_repo, needs_tools, sh

MB = 1024 * 1024


class TestClassify(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.d = Path(self.td.name)

    def put(self, name, size=0, data=None):
        p = self.d / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if data is not None else b"x" * size)
        return p

    def test_large_file_is_data_whatever_its_type(self):
        v = K.classify(self.put("notes.txt", 10 * MB))
        self.assertEqual(v.kind, "data")
        self.assertIn("10.0 MB", v.reason)

    def test_data_type_over_the_floor(self):
        self.assertEqual(K.classify(self.put("fit.h5", 200_000)).kind, "data")
        self.assertIn(".h5 file", K.classify(self.d / "fit.h5").reason)

    def test_small_data_type_is_a_fixture(self):
        self.assertEqual(K.classify(self.put("tiny.h5", 2_000)).kind, "other")

    def test_table_over_the_floor(self):
        v = K.classify(self.put("shots.csv", 200_000))
        self.assertEqual(v.kind, "data")
        self.assertIn("table", v.reason)

    def test_code_type(self):
        v = K.classify(self.put("fit.py", 5_000))
        self.assertEqual(v.kind, "code")
        self.assertIn(".py", v.reason)

    def test_extension_case_is_ignored(self):
        self.assertEqual(K.classify(self.put("FIT.H5", 200_000)).kind, "data")

    def test_binary_over_a_megabyte(self):
        v = K.classify(self.put("blob", data=b"\0" * (2 * MB)))
        self.assertEqual(v.kind, "data")
        self.assertIn("binary", v.reason)

    def test_small_binary_and_large_text_without_a_type(self):
        self.assertEqual(K.classify(self.put("logo", data=b"\0" * 5_000)).kind, "other")
        self.assertEqual(K.classify(self.put("README", 2 * MB)).kind, "other")

    def test_zarr_directory(self):
        self.put("run.zarr/.zarray", 10)
        self.assertEqual(K.classify(self.d / "run.zarr").kind, "data")

    def test_directory_by_total_size(self):
        for i in range(3):
            self.put(f"scans/s{i}.txt", 4 * MB)
        v = K.classify(self.d / "scans")
        self.assertEqual(v.kind, "data")
        self.assertEqual(v.size, 12 * MB)

    def test_directory_holding_a_data_file(self):
        self.put("results/fit.py", 100)
        self.put("results/fit.h5", 200_000)
        v = K.classify(self.d / "results")
        self.assertEqual(v.kind, "data")
        self.assertIn("fit.h5", v.reason)

    def test_directory_of_code(self):
        self.put("src/a.py", 100)
        self.assertEqual(K.classify(self.d / "src").kind, "other")

    def test_directory_with_too_many_files(self):
        for i in range(K.MAX_WALK + 1):
            self.put(f"many/f{i}", 1)
        self.assertEqual(K.classify(self.d / "many").kind, "data")

    def test_symlinks_are_not_followed(self):
        big = self.put("big.h5", 200_000)
        os.symlink(big, self.d / "link.h5")
        self.assertEqual(K.classify(self.d / "link.h5").kind, "other")

    def test_symlinked_zarr_dir_inside_a_directory_is_not_followed(self):
        self.put("code/a.py", 10)
        (self.d / "proj").mkdir()
        os.symlink(self.d / "code", self.d / "proj" / "x.zarr")
        self.assertEqual(K.classify(self.d / "proj").kind, "other")

    def test_zarr_inside_a_directory(self):
        self.put("proj/run.zarr/.zarray", 10)
        self.assertEqual(K.classify(self.d / "proj").kind, "data")

    def test_threshold_argument(self):
        self.assertEqual(K.classify(self.put("n.txt", 2 * MB), large=MB).kind, "data")

    def test_parse_size(self):
        self.assertEqual(K.parse_size("50M"), 50 * MB)
        self.assertEqual(K.parse_size("1g"), 1024 * MB)
        self.assertEqual(K.parse_size("500KB"), 500 * 1024)
        self.assertEqual(K.parse_size("123"), 123)
        for bad in ("lots", "0", "0M", "\uff15M"):
            with self.assertRaises(CmfError):
                K.parse_size(bad)

    def test_human(self):
        self.assertEqual(K.human(512), "512 B")
        self.assertEqual(K.human(240 * MB), "240.0 MB")


@needs_tools
class TestLargeFileConfig(unittest.TestCase):
    def test_default_and_configured(self):
        with tempfile.TemporaryDirectory() as td:
            r = make_repo(Path(td) / "r", files={"a.txt": "a\n"})
            self.assertEqual(K.large_file_bytes(r), K.DEFAULT_LARGE)
            sh(["git", "config", "fdp.largeFile", "50M"], r)
            self.assertEqual(K.large_file_bytes(r), 50 * MB)
            sh(["git", "config", "fdp.largeFile", "huge"], r)
            with self.assertRaisesRegex(CmfError, "fdp.largeFile"):
                K.large_file_bytes(r)


if __name__ == "__main__":
    unittest.main()
