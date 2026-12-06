import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fdp.cmf import CmfError
from fdp.cmf import upload as U
from fdp.cmf.objects import head_objects
from cmf_helpers import READ, STORE, fake_session, make_repo, needs_tools, no_token_in_tree
from cmf_fake_origin import FakeOrigin


@needs_tools
class TestUpload(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.origin = FakeOrigin(Path(self.td.name) / "root")
        self.s = fake_session(self.origin.url)
        self.r = make_repo(Path(self.td.name) / "r", files={"a.txt": "a\n"},
                           dirs={"d": {"x": "x\n", "y": "y\n"}})
        self.say = []

    def tearDown(self):
        self.origin.close()
        self.td.cleanup()

    def _up(self):
        return U.upload(self.s, head_objects(self.r), read_token=READ,
                        store_token=STORE, say=self.say.append)

    def test_first_push_uploads_everything_and_dir_last(self):
        self.assertEqual(self._up(), 4)
        puts = [rel for m, rel, _ in self.origin.requests if m == "PUT"]
        self.assertTrue(puts[-1].endswith(".dir"))
        for o in head_objects(self.r):
            self.assertEqual(self.origin.path("/cmf/store/" + o.relpath).read_bytes(),
                             o.local.read_bytes())

    def test_second_push_uploads_nothing_and_never_gets(self):
        self._up()
        self.origin.requests.clear()
        self.assertEqual(self._up(), 0)
        self.assertFalse([1 for m, _, _ in self.origin.requests if m in ("PUT", "GET")])

    def test_existence_checks_use_the_read_token(self):
        self._up()
        heads = [who for m, _, who in self.origin.requests if m == "HEAD"]
        self.assertEqual(set(heads), {"read"})

    def test_lost_race_403_counts_as_present(self):
        objs = head_objects(self.r)
        orig = U.put_file

        def racing(url, token, path):
            orig(url, token, path)          # someone else's PUT lands first
            return orig(url, token, path)   # ours then gets 403
        with mock.patch.object(U, "put_file", side_effect=racing):
            self.assertEqual(U.upload(self.s, objs, read_token=READ,
                                      store_token=STORE, say=self.say.append), 4)

    def test_missing_both_locally_and_in_store_is_an_error(self):
        shutil.rmtree(self.r / ".dvc" / "cache")
        with self.assertRaisesRegex(CmfError, "dvc commit"):
            self._up()

    def test_dir_missing_locally_but_in_store_is_fine(self):
        self._up()
        shutil.rmtree(self.r / ".dvc" / "cache")
        self.assertEqual(self._up(), 0)

    def test_unexpected_status_is_an_error(self):
        with mock.patch.object(U, "request", return_value=(500, b"")):
            with self.assertRaisesRegex(CmfError, "HTTP 500"):
                self._up()

    def test_no_token_lands_in_the_repo(self):
        self._up()
        self.assertEqual(no_token_in_tree(self.r), [])


if __name__ == "__main__":
    unittest.main()
