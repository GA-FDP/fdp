import tempfile
import unittest
from pathlib import Path

import yaml

from fdp.cmf import CmfError
from fdp.cmf import share as SH
from fdp.cmf.repo import config_get
from cmf_helpers import READ, fake_session, make_repo, needs_tools, no_token_in_tree, sh
from cmf_fake_origin import FakeOrigin


@needs_tools
class TestShare(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.origin = FakeOrigin(Path(self.td.name) / "root")
        self.s = fake_session(self.origin.url)
        self.r = make_repo(Path(self.td.name) / "hl-transitions",
                           files={"a.txt": "a\n"})
        self.out = []

    def tearDown(self):
        self.origin.close()
        self.td.cleanup()

    def _share(self, **kw):
        kw.setdefault("poll", 0)
        return SH.share(self.s, self.r, kw.pop("name", None), say=self.out.append, **kw)

    def test_name_rules(self):
        self.assertEqual(SH.default_name(Path("/x/HL-Transitions")), "hl-transitions")
        self.assertIsNone(SH.default_name(Path("/x/my repo")))
        with self.assertRaisesRegex(CmfError, "NAME"):
            self._share(name="Bad Name")

    def test_shares_and_records_nothing_pending(self):
        res = self._share()
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["share"].startswith("users/alice/hl-transitions/"))
        req = next(self.origin.path("/users/alice/.requests").glob("*/request.yaml"))
        doc = yaml.safe_load(req.read_text())
        self.assertEqual(doc["schema"], "share-request-1")
        self.assertEqual(doc["commit"], sh(["git", "rev-parse", "HEAD"], self.r).strip())
        self.assertEqual(doc["bundle"]["size"],
                         (req.parent / "repo.bundle").stat().st_size)
        self.assertTrue(any("full git history" in m for m in self.out))
        self.assertIsNone(config_get(self.r, SH.pending_key("hl-transitions",
                                                            doc["commit"])))

    def test_uploads_data_first(self):
        self._share()
        self.assertTrue(list(self.origin.path("/cmf/store/files/md5").rglob("*")))

    def test_refuses_dirty_tracked_data(self):
        (self.r / "a.txt").write_text("changed\n")
        with self.assertRaisesRegex(CmfError, "a.txt"):
            self._share()
        self.assertEqual(self._share(allow_dirty=True)["status"], "ok")

    def test_warns_about_edited_code_and_untracked_files(self):
        (self.r / "analysis.py").write_text("print(1)\n")
        sh(["git", "add", "analysis.py"], self.r)
        sh(["git", "commit", "-q", "-m", "code"], self.r)
        (self.r / "analysis.py").write_text("print(2)\n")
        (self.r / "scratch.txt").write_text("s\n")
        self.assertEqual(self._share()["status"], "ok")
        warning = [m for m in self.out if m.startswith("Warning")]
        self.assertEqual(len(warning), 1)
        self.assertIn("analysis.py", warning[0])
        self.assertIn("scratch.txt", warning[0])
        self.assertNotIn("a.txt", warning[0])

    def test_no_warning_for_a_clean_repo(self):
        self._share()
        self.assertEqual([m for m in self.out if m.startswith("Warning")], [])

    def test_no_wait_then_rerun_polls_the_same_request(self):
        self.origin.result_after = 1
        self.assertIsNone(self._share(wait=False))
        self.assertIsNotNone(config_get(self.r, SH.pending_key(
            "hl-transitions", sh(["git", "rev-parse", "HEAD"], self.r).strip())))
        self.assertEqual(self._share()["status"], "ok")
        self.assertEqual(len(list(self.origin.path("/users/alice/.requests").iterdir())), 1)
        puts = [r for r in self.origin.requests
                if r[0] == "PUT" and (r[1] or "").endswith("/request.yaml")]
        self.assertEqual(len(puts), 1)

    def test_server_error_is_reported(self):
        orig = self.origin._share

        def fail(rel, body):
            orig(rel, body)
            rid = rel.strip("/").split("/")[3]
            self.origin._results[rid] = ("alice", {"status": "error",
                                                   "errors": ["missing objects: 1"]})
        self.origin._share = fail
        with self.assertRaisesRegex(CmfError, "missing objects"):
            self._share()

    def test_jwt_in_history_is_refused(self):
        (self.r / "notes.md").write_text("token " + READ + "\n")
        sh(["git", "add", "notes.md"], self.r)
        sh(["git", "commit", "-q", "-m", "oops"], self.r)
        with self.assertRaisesRegex(CmfError, "notes.md"):
            self._share()
        self.assertEqual([r for r in self.origin.requests
                          if r[0] == "PUT" and (r[1] or "").startswith("/cmf/store")], [])

    def test_jwt_shaped_file_name_is_refused(self):
        name = "eyJ" + "a" * 10 + "." + "b" * 10 + "." + "c" * 10
        (self.r / name).write_text("x\n")
        sh(["git", "add", name], self.r)
        sh(["git", "commit", "-q", "-m", "name"], self.r)
        hits = SH.scan_history(self.r, "HEAD")
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0].endswith(f" {name} (name)"))
        with self.assertRaisesRegex(CmfError, "name"):
            self._share()

    def test_unreadable_result_is_an_error(self):
        orig = self.origin._share

        def bad(rel, body):
            orig(rel, body)
            rid = rel.strip("/").split("/")[3]
            self.origin._results[rid] = ("alice", ["not", "a", "mapping"])
        self.origin._share = bad
        with self.assertRaisesRegex(CmfError, "unreadable share result"):
            self._share()

    def test_unreadable_errors_field_is_an_error(self):
        orig = self.origin._share

        def bad(rel, body):
            orig(rel, body)
            rid = rel.strip("/").split("/")[3]
            self.origin._results[rid] = ("alice", {"status": "error", "errors": "x"})
        self.origin._share = bad
        with self.assertRaisesRegex(CmfError, "unreadable share result"):
            self._share()

    def _no_request(self):
        self.assertFalse(self.origin.path("/users/alice/.requests").exists())

    def test_rejects_too_many_paths(self):
        with self.assertRaisesRegex(CmfError, "1000"):
            self._share(paths=[f"p{i}" for i in range(1001)])
        self._no_request()

    def test_rejects_bad_paths(self):
        for bad in ("../x", "a/../b", "/abs", "a//b", "./a", "", "a\\b", "a\nb"):
            with self.assertRaisesRegex(CmfError, "bad path", msg=repr(bad)):
                self._share(paths=[bad])
        self._no_request()

    def test_rejects_oversized_request(self):
        paths = [("d%03d/" % i) + "x" * 200 for i in range(400)]
        with self.assertRaisesRegex(CmfError, "64 KiB"):
            self._share(paths=paths)
        self._no_request()

    def test_trailing_slash_is_stripped(self):
        self._share(paths=["out/"])
        req = next(self.origin.path("/users/alice/.requests").glob("*/request.yaml"))
        self.assertEqual(yaml.safe_load(req.read_text())["paths"], ["out"])

    def test_jwt_in_path_with_space_is_reported_whole(self):
        (self.r / "my notes.md").write_text(READ)
        sh(["git", "add", "my notes.md"], self.r)
        sh(["git", "commit", "-q", "-m", "oops"], self.r)
        hits = SH.scan_history(self.r, "HEAD")
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0].endswith(" my notes.md"))

    def test_scan_history_clean(self):
        self.assertEqual(SH.scan_history(self.r, "HEAD"), [])

    def test_no_token_in_repo_afterwards(self):
        self._share()
        self.assertEqual(no_token_in_tree(self.r), [])

    def test_metadata_sends_request_2(self):
        res = self._share(meta={"title": "HL fits", "description": "Fits."})
        self.assertEqual(res["status"], "ok")
        req = self.origin.last_request
        self.assertEqual(req["schema"], "share-request-2")
        self.assertEqual((req["title"], req["description"]), ("HL fits", "Fits."))

    def test_no_metadata_sends_request_1(self):
        self._share()
        self.assertEqual(self.origin.last_request["schema"], "share-request-1")
        self.assertNotIn("title", self.origin.last_request)

    def test_old_cmfshare_gets_a_hint(self):
        self.origin.v1_only = True
        with self.assertRaisesRegex(CmfError, "cmfshare 0.3.0"):
            self._share(meta={"title": "HL fits"})

    def test_uploaded_skips_the_upload(self):
        self._share(uploaded=True)
        self.assertFalse(list(self.origin.path("/cmf/store/files/md5").rglob("*")))

    def test_tag_rules(self):
        for bad in ("Paper", "20261203T000000Z-abcdef0", "tags", "x" * 65):
            with self.assertRaisesRegex(CmfError, "tag"):
                SH.check_tag(bad)
        self.assertEqual(SH.check_tag("paper-v1"), "paper-v1")

    def test_existing_tag_fails_the_share(self):
        self._share(meta={"tag": "v1"})
        (self.r / "b.txt").write_text("b\n")         # a.txt is DVC-tracked
        sh(["git", "add", "b.txt"], self.r)
        sh(["git", "commit", "-qm", "b"], self.r)
        with self.assertRaisesRegex(CmfError, "tag v1 already names"):
            self._share(meta={"tag": "v1"})

    def test_published_but_tag_failed_names_the_version(self):
        self.origin.tag_fails_after_publish = True
        with self.assertRaises(CmfError) as cm:
            self._share(meta={"tag": "v1"})
        msg = str(cm.exception)
        (version,) = [v.name for v in self.origin.path("/users/alice/hl-transitions").iterdir()]
        self.assertIn("was published", msg)
        self.assertIn(version, msg)
        self.assertIn("tag v1", msg)
        self.assertIsNone(config_get(self.r, SH.pending_key(
            "hl-transitions", sh(["git", "rev-parse", "HEAD"], self.r).strip())))

    def test_request_size_counts_metadata(self):
        paths = [("p%03d/" % i) + "x" * 200 for i in range(290)]   # distinct: no dedup
        self.assertEqual(len(SH.check_paths("n", "0" * 40, paths)), 290)
        with self.assertRaisesRegex(CmfError, "64 KiB"):
            SH.check_paths("n", "0" * 40, paths, meta={"description": "d" * 8000})


@needs_tools
class TestUpstreamUrl(unittest.TestCase):
    def _url(self, remote):
        with tempfile.TemporaryDirectory() as td:
            sh(["git", "init", "-q"], td)
            if remote:
                sh(["git", "remote", "add", "origin", remote], td)
            return SH.upstream_url(Path(td))

    def test_forms(self):
        self.assertEqual(self._url("https://github.com/ga-fdp/x.git"), "https://github.com/ga-fdp/x.git")
        self.assertEqual(self._url("git@github.com:ga-fdp/x.git"), "https://github.com/ga-fdp/x.git")
        self.assertEqual(self._url("https://user:ghp_secret@github.com/ga-fdp/x"),
                         "https://github.com/ga-fdp/x")
        self.assertEqual(self._url("https://github.com/x?token=abc#frag"), "https://github.com/x")
        self.assertIsNone(self._url("/local/path/repo"))
        self.assertIsNone(self._url("ssh://git@example.org/x"))
        self.assertIsNone(self._url(None))


if __name__ == "__main__":
    unittest.main()
