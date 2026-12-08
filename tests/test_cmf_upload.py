import hashlib
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fdp.cmf import CmfError
from fdp.cmf import http as H
from fdp.cmf import upload as U
from fdp.cmf.objects import Obj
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

        def racing(url, token, path, **kw):
            orig(url, token, path, **kw)          # someone else's PUT lands first
            return orig(url, token, path, **kw)   # ours then gets 403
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


class _Appending:
    """A file object that appends to its file on the first read."""
    def __init__(self, fh, path):
        self.fh, self.path, self.done = fh, path, False

    def read(self, n=-1):
        if not self.done:
            self.done = True
            with open(self.path, "ab") as out:
                out.write(b"more")
        return self.fh.read(n)

    def fileno(self):
        return self.fh.fileno()

    def close(self):
        self.fh.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class TestUploadFromFd(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.origin = FakeOrigin(Path(self.td.name) / "root")
        self.s = fake_session(self.origin.url)
        self.f = Path(self.td.name) / "f.bin"
        self.f.write_bytes(b"payload")
        self.md5 = hashlib.md5(b"payload").hexdigest()

    def tearDown(self):
        self.origin.close()
        self.td.cleanup()

    def test_object_with_an_opener_is_sent_from_the_fd(self):
        opened = []

        def opener():
            opened.append(1)
            return os.open(self.real, os.O_RDONLY)
        self.real = self.f
        missing_path = Path(self.td.name) / "not-there"      # never opened by path
        obj = Obj(self.md5, missing_path, opener=opener)
        self.assertTrue(obj.available)
        self.assertEqual(U.upload(self.s, [obj], read_token=READ, store_token=STORE,
                                  say=lambda m: None), 1)
        self.assertEqual(opened, [1])
        self.assertEqual(self.origin.path("/cmf/store/" + obj.relpath).read_bytes(),
                         b"payload")

    def test_opener_does_not_change_equality(self):
        self.assertEqual(Obj(self.md5, self.f, opener=lambda: 0), Obj(self.md5, self.f))

    def test_file_truncated_during_upload_refuses(self):
        real = os.fdopen
        f = self.f

        class Truncating(_Appending):
            def read(self, n=-1):
                if not self.done:
                    self.done = True
                    os.truncate(f, 2)
                    self.fh.seek(2)
                return self.fh.read(n)
        url = f"{self.s.store_url}/files/md5/{self.md5[:2]}/{self.md5[2:]}"
        with mock.patch.object(H.os, "fdopen",
                               side_effect=lambda fd, mode: Truncating(real(fd, mode), f)):
            with self.assertRaisesRegex(CmfError, "^lbl changed while it was being uploaded"):
                H.put_file(url, STORE, f, opener=lambda: os.open(f, os.O_RDONLY), label="lbl")

    def test_409_retry_reopens_through_the_opener(self):
        opened = []

        def opener():
            opened.append(1)
            return os.open(self.f, os.O_RDONLY)
        obj = Obj(self.md5, Path(self.td.name) / "not-there", opener=opener, label="f.bin")
        real = U.put_file
        calls = []

        def first_409(url, token, path, **kw):
            calls.append(kw)
            if len(calls) == 1:
                return 409
            return real(url, token, path, **kw)
        with mock.patch.object(U, "put_file", first_409):
            self.assertEqual(U.upload(self.s, [obj], read_token=READ, store_token=STORE,
                                      say=lambda m: None), 1)
        self.assertEqual([c["opener"] for c in calls], [opener, opener])
        self.assertEqual(opened, [1])                   # only the real PUT opened it
        self.assertEqual(self.origin.path("/cmf/store/" + obj.relpath).read_bytes(),
                         b"payload")

    def test_file_appended_during_upload_refuses(self):
        real = os.fdopen
        url = f"{self.s.store_url}/files/md5/{self.md5[:2]}/{self.md5[2:]}"
        H.request("MKCOL", f"{self.s.store_url}/files", STORE)
        H.request("MKCOL", f"{self.s.store_url}/files/md5", STORE)
        H.request("MKCOL", f"{self.s.store_url}/files/md5/{self.md5[:2]}", STORE)
        with mock.patch.object(H.os, "fdopen",
                               side_effect=lambda fd, mode: _Appending(real(fd, mode), self.f)):
            with self.assertRaisesRegex(CmfError, "changed while it was being uploaded"):
                H.put_file(url, STORE, self.f, opener=lambda: os.open(self.f, os.O_RDONLY))


if __name__ == "__main__":
    unittest.main()
