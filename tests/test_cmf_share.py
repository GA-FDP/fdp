import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from fdp.cmf import CmfError
from fdp.cmf import share as SH
from fdp.cmf.repo import config_get
from cmf_helpers import READ, fake_session, jwt, make_repo, needs_tools, no_token_in_tree, sh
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

    def test_records_the_shared_commit(self):
        res = self._share()
        commit = sh(["git", "rev-parse", "HEAD"], self.r).strip()
        self.assertEqual(SH.read_shared(config_get(
            self.r, SH.shared_key("hl-transitions", commit))), (res["share"], None))

    def test_error_result_records_nothing_shared(self):
        self._share(meta={"tag": "v1"})
        (self.r / "b.txt").write_text("b\n")
        sh(["git", "add", "b.txt"], self.r)
        sh(["git", "commit", "-qm", "b"], self.r)
        with self.assertRaises(CmfError):
            self._share(meta={"tag": "v1"})
        commit = sh(["git", "rev-parse", "HEAD"], self.r).strip()
        self.assertIsNone(config_get(self.r, SH.shared_key("hl-transitions", commit)))

    def test_published_but_tag_failed_records_the_share(self):
        self.origin.tag_fails_after_publish = True
        with self.assertRaises(CmfError):
            self._share(meta={"tag": "v1"})
        (version,) = [v.name for v in self.origin.path("/users/alice/hl-transitions").iterdir()]
        commit = sh(["git", "rev-parse", "HEAD"], self.r).strip()
        # published, but tag v1 was not applied
        self.assertEqual(SH.read_shared(config_get(
            self.r, SH.shared_key("hl-transitions", commit))),
            (f"users/alice/hl-transitions/{version}", None))

    def _head(self):
        return sh(["git", "rev-parse", "HEAD"], self.r).strip()

    def _versions(self):
        d = self.origin.path("/users/alice/hl-transitions")
        return sorted(p.name for p in d.iterdir() if p.name != "tags") if d.is_dir() else []

    def _request_dirs(self):
        return sorted(p.name for p in self.origin.path("/users/alice/.requests").iterdir())

    def _puts(self, suffix):
        return [r for r in self.origin.requests
                if r[0] == "PUT" and (r[1] or "").endswith(suffix)]

    def test_shared_tag_is_recorded(self):
        res = self._share(meta={"tag": "v1"})
        self.assertEqual(SH.read_shared(config_get(
            self.r, SH.shared_key("hl-transitions", self._head()))), (res["share"], "v1"))

    def test_read_shared_of_a_bare_path(self):
        self.assertEqual(SH.read_shared("users/a/b/v"), ("users/a/b/v", None))

    def test_interrupt_before_recording_the_share_resumes_once(self):
        real = SH.config_set

        def boom(repo, key, value):
            if key.startswith("fdp-shared."):
                raise KeyboardInterrupt
            return real(repo, key, value)
        with mock.patch.object(SH, "config_set", boom):
            with self.assertRaises(KeyboardInterrupt):
                self._share()
        self.assertEqual(len(self._versions()), 1)
        self.assertEqual(self._share()["status"], "ok")        # the pending request is resumed
        self.assertEqual(len(self._versions()), 1)
        self.assertEqual(len(self._puts("/request.yaml")), 1)

    def test_share_is_recorded_before_pending_is_dropped(self):
        with mock.patch.object(SH, "config_unset", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._share()
        self.assertIsNotNone(config_get(self.r, SH.shared_key("hl-transitions", self._head())))

    def test_pending_is_written_before_the_bundle_put(self):
        seen = []
        real = SH.put_file

        def spy(url, token, path, **kw):
            seen.append(config_get(self.r, SH.pending_key("hl-transitions", self._head())))
            return real(url, token, path, **kw)
        with mock.patch.object(SH, "put_file", spy):
            self._share()
        rid, _, sent, bundle = SH._read_pending(seen[0])
        self.assertFalse(sent)
        self.assertEqual(sorted(bundle), ["sha256", "size"])
        self.assertEqual(self._request_dirs(), [rid])

    def test_lost_request_reply_then_rerun_polls_once(self):
        self.origin.lose_request_reply = True
        with self.assertRaisesRegex(CmfError, "uploading the request: HTTP 500"):
            self._share()
        rid, _, sent, _ = SH._read_pending(
            config_get(self.r, SH.pending_key("hl-transitions", self._head())))
        self.assertFalse(sent)
        self.origin.result_after = 1         # the first RESULT poll on the rerun is a 404
        self.assertEqual(self._share()["status"], "ok")
        self.assertEqual(len(self._versions()), 1)
        self.assertEqual(len(self._puts("/request.yaml")), 1)    # never sent again
        self.assertEqual(len(self._puts("/repo.bundle")), 1)
        self.assertIn(("HEAD", f"/users/alice/.requests/{rid}/request.yaml", "read"),
                      self.origin.requests)

    def test_request_put_never_arrived_then_rerun_resends_same_rid(self):
        real = SH.request

        def lost(method, url, *a, **k):
            if method == "PUT" and url.endswith("/request.yaml"):
                return 500, b""
            return real(method, url, *a, **k)
        with mock.patch.object(SH, "request", lost):
            with self.assertRaisesRegex(CmfError, "uploading the request: HTTP 500"):
                self._share()
        (rid,) = self._request_dirs()
        self.assertEqual(self._versions(), [])
        self.assertEqual(self._share()["status"], "ok")
        self.assertEqual(self._request_dirs(), [rid])           # the SAME request id
        self.assertEqual(len(self._versions()), 1)
        self.assertEqual(len(self._puts("/repo.bundle")), 1)    # the bundle was already there

    def test_bundle_put_never_arrived_then_rerun_resends_it(self):
        real = SH.put_file
        with mock.patch.object(SH, "put_file", return_value=500):
            with self.assertRaisesRegex(CmfError, "uploading the bundle: HTTP 500"):
                self._share()
        rid, _, sent, _ = SH._read_pending(
            config_get(self.r, SH.pending_key("hl-transitions", self._head())))
        self.assertFalse(sent)
        self.assertEqual(self._share()["status"], "ok")
        self.assertEqual(self._request_dirs(), [rid])
        self.assertEqual(len(self._versions()), 1)

    def _fail_request_put(self):
        real = SH.request

        def lost(method, url, *a, **k):
            if method == "PUT" and url.endswith("/request.yaml"):
                return 500, b""
            return real(method, url, *a, **k)
        return mock.patch.object(SH, "request", lost)

    def test_short_bundle_is_not_reused(self):
        with self._fail_request_put():
            with self.assertRaises(CmfError):
                self._share()
        (old,) = self._request_dirs()
        b = self.origin.path(f"/users/alice/.requests/{old}/repo.bundle")
        full = b.stat().st_size
        b.write_bytes(b.read_bytes()[:10])                  # a partly sent bundle
        self.assertEqual(self._share()["status"], "ok")
        dirs = self._request_dirs()
        self.assertEqual(len(dirs), 2)                      # a NEW request id
        (new,) = [d for d in dirs if d != old]
        self.assertEqual(self.origin.last_request["bundle"]["size"], full)
        self.assertEqual(self.origin.path(f"/users/alice/.requests/{new}/repo.bundle")
                         .stat().st_size, full)
        self.assertFalse(self.origin.path(f"/users/alice/.requests/{old}/request.yaml").exists())
        self.assertEqual(len(self._versions()), 1)
        self.assertIsNone(config_get(self.r, SH.pending_key("hl-transitions", self._head())))

    def test_bundle_of_unknown_length_is_not_reused(self):
        with self._fail_request_put():
            with self.assertRaises(CmfError):
                self._share()
        (old,) = self._request_dirs()
        real = SH.head_info

        def no_length(url, token):
            status, _ = real(url, token)
            return status, None
        with mock.patch.object(SH, "head_info", no_length):
            self.assertEqual(self._share()["status"], "ok")
        self.assertEqual(len(self._request_dirs()), 2)
        self.assertEqual(len(self._versions()), 1)

    def test_changed_metadata_after_a_request_that_never_arrived(self):
        with self._fail_request_put():
            with self.assertRaises(CmfError):
                self._share(meta={"title": "A"})
        self.out.clear()
        self.assertEqual(self._share(meta={"title": "B"})["status"], "ok")
        self.assertTrue(any("never reached the origin; sending a new one" in m
                            for m in self.out), self.out)
        self.assertEqual(self.origin.last_request["title"], "B")
        self.assertEqual(len(self._versions()), 1)

    def test_changed_metadata_after_a_lost_reply_is_refused(self):
        self.origin.lose_request_reply = True
        with self.assertRaises(CmfError):
            self._share(meta={"title": "A"})
        with self.assertRaisesRegex(CmfError, "different metadata"):
            self._share(meta={"title": "B"})
        self.assertEqual(self._share(meta={"title": "A"})["status"], "ok")
        self.assertEqual(len(self._versions()), 1)

    def test_jwt_in_metadata_is_refused_without_echoing_it(self):
        tok = jwt(sub="x")
        for key in ("title", "description"):
            with self.subTest(key=key):
                with self.assertRaisesRegex(CmfError, f"the {key} contains a JWT") as cm:
                    SH.check_meta({key: "see " + tok})
                self.assertNotIn(tok[:20], str(cm.exception))
        with self.assertRaisesRegex(CmfError, "JWT"):
            self._share(meta={"description": "see " + tok})
        self.assertEqual(self._request_dirs() if self.origin.path(
            "/users/alice/.requests").is_dir() else [], [])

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
        with self.assertRaisesRegex(CmfError, "cmfshare 0.3.0") as cm:
            self._share(meta={"title": "HL fits"})
        self.assertIn("schema must be share-request-1", str(cm.exception))   # server's text kept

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
        addr = f"users/alice/hl-transitions/{version}"
        self.assertTrue(msg.startswith(f"shared as {addr}, but tag v1"), msg)   # server leads
        self.assertEqual(msg.count(version), 2)           # the server's text + the clone hint
        self.assertIn("published and permanent", msg)
        self.assertIn(f"fdp clone alice/hl-transitions/{version}", msg)
        self.assertIsNone(config_get(self.r, SH.pending_key(
            "hl-transitions", sh(["git", "rev-parse", "HEAD"], self.r).strip())))

    def test_resume_with_different_metadata_is_refused(self):
        self.origin.result_after = 1
        self.assertIsNone(self._share(meta={"title": "A"}, wait=False))
        with self.assertRaisesRegex(CmfError, "hl-transitions with different metadata"):
            self._share(meta={"title": "B"})
        with self.assertRaisesRegex(CmfError, "different metadata"):
            self._share()
        self.assertEqual(self._share(meta={"title": "A"})["status"], "ok")
        puts = [r for r in self.origin.requests
                if r[0] == "PUT" and (r[1] or "").endswith("/request.yaml")]
        self.assertEqual(len(puts), 1)
        self.assertEqual(self.origin.last_request["title"], "A")

    def test_resume_of_a_bare_pending_id(self):
        # fdp before 0.16 stored only the request id; that means no metadata.
        self.origin.result_after = 1
        self.assertIsNone(self._share(wait=False))
        key = SH.pending_key("hl-transitions", sh(["git", "rev-parse", "HEAD"], self.r).strip())
        rid = next(self.origin.path("/users/alice/.requests").iterdir()).name
        sh(["git", "config", "--local", key, rid], self.r)
        with self.assertRaisesRegex(CmfError, "different metadata"):
            self._share(meta={"title": "A"})
        self.assertEqual(self._share()["status"], "ok")

    def test_bare_pending_id_resumes_with_a_default_upstream(self):
        # fdp 0.15 left a bare id; today's CLI fills upstream in by default
        self.origin.result_after = 1
        self.assertIsNone(self._share(wait=False))
        key = SH.pending_key("hl-transitions", sh(["git", "rev-parse", "HEAD"], self.r).strip())
        rid = next(self.origin.path("/users/alice/.requests").iterdir()).name
        sh(["git", "config", "--local", key, rid], self.r)
        self.out.clear()
        res = self._share(meta={"upstream": "https://github.com/a/b"},
                          meta_defaults={"upstream"})
        self.assertEqual(res["status"], "ok")
        self.assertTrue(any("already pending" in m for m in self.out), self.out)
        self.assertEqual(len(self._versions()), 1)

    def test_bare_pending_id_with_a_typed_title_is_refused(self):
        self.origin.result_after = 1
        self.assertIsNone(self._share(wait=False))
        key = SH.pending_key("hl-transitions", sh(["git", "rev-parse", "HEAD"], self.r).strip())
        rid = next(self.origin.path("/users/alice/.requests").iterdir()).name
        sh(["git", "config", "--local", key, rid], self.r)
        with self.assertRaisesRegex(CmfError, r"\(different: title\)"):
            self._share(meta={"title": "A", "upstream": "https://github.com/a/b"},
                        meta_defaults={"upstream"})

    def test_changed_default_upstream_resumes(self):
        self.origin.result_after = 1
        self.assertIsNone(self._share(meta={"title": "A", "upstream": "https://github.com/a/old"},
                                      meta_defaults={"upstream"}, wait=False))
        res = self._share(meta={"title": "A", "upstream": "https://github.com/a/new"},
                          meta_defaults={"upstream"})
        self.assertEqual(res["status"], "ok")
        self.assertEqual(self.origin.last_request["upstream"], "https://github.com/a/old")
        puts = [r for r in self.origin.requests
                if r[0] == "PUT" and (r[1] or "").endswith("/request.yaml")]
        self.assertEqual(len(puts), 1)

    def test_resumed_default_upstream_is_named(self):
        self.origin.result_after = 1
        self.assertIsNone(self._share(meta={"title": "A", "upstream": "https://github.com/a/old"},
                                      meta_defaults={"upstream"}, wait=False))
        self.out.clear()
        self._share(meta={"title": "A", "upstream": "https://github.com/a/new"},
                    meta_defaults={"upstream"})
        self.assertTrue(any("https://github.com/a/old" in m and "pending" in m
                            for m in self.out), self.out)

    def test_resumed_request_without_upstream_says_so(self):
        self.origin.result_after = 1
        self.assertIsNone(self._share(meta={"title": "A"}, wait=False))
        self.out.clear()
        self._share(meta={"title": "A", "upstream": "https://github.com/a/new"},
                    meta_defaults={"upstream"})
        self.assertNotIn("upstream", self.origin.last_request)
        self.assertTrue(any("records no upstream" in m for m in self.out), self.out)

    def test_typed_upstream_difference_still_refuses(self):
        self.origin.result_after = 1
        self.assertIsNone(self._share(meta={"upstream": "https://github.com/a/old"},
                                      wait=False))
        with self.assertRaisesRegex(CmfError, r"\(different: upstream\)"):
            self._share(meta={"upstream": "https://github.com/a/new"})

    def test_refusal_names_the_differing_keys_not_values(self):
        self.origin.result_after = 1
        self.assertIsNone(self._share(meta={"title": "Secret A", "tag": "v1",
                                            "upstream": "https://github.com/a/old"},
                                      meta_defaults={"upstream"}, wait=False))
        with self.assertRaises(CmfError) as cm:
            self._share(meta={"title": "Secret B", "tag": "v2",
                              "upstream": "https://github.com/a/new"},
                        meta_defaults={"upstream"})
        msg = str(cm.exception)
        self.assertIn("(different: tag, title)", msg)
        for v in ("Secret", "v1", "v2", "github"):
            self.assertNotIn(v, msg)

    def test_request_size_counts_metadata(self):
        paths = [("p%03d/" % i) + "x" * 200 for i in range(290)]   # distinct: no dedup
        self.assertEqual(len(SH.check_paths("n", "0" * 40, paths)), 290)
        with self.assertRaisesRegex(CmfError, "64 KiB"):
            SH.check_paths("n", "0" * 40, paths, meta={"description": "d" * 8000})


# (value, accepted by cmfshare 0.3.0) per share-request-2 key
LONG_OK = "https://github.com/" + "x" * 493           # 512 characters
META_CASES = {
    "title": [
        ("HL fits", True), ("Caf\u00e9\u00a0fits", True), ("\U0001F469\u200d\U0001F52C study", True),
        ("soft\u00adhyphen", True), ("x" * 200, True), ("\u00e9" * 200, True),
        (" padded ", False), ("padded ", False), ("\u00a0padded", False), ("", False),
        ("x" * 201, False), ("a\nb", False), ("a\tb", False), ("a\rb", False),
        ("a\x00b", False), ("a\x7fb", False), ("a\x85b", False), ("a\u2028b", False),
        ("a\u2029b", False), ("a\u202eb", False), ("a\u2066b", False), ("a\udc80b", False),
        (5, False),
    ],
    "description": [
        ("Fits.", True), ("line 1\nline 2\tx", True), (" leading space is fine ", True),
        ("Caf\u00e9\u00a0\U0001F469\u200d\U0001F52C", True), ("d" * 8192, True),
        ("\u00e9" * 4096, True), ("", False), (" \n\t", False), ("d" * 8193, False),
        ("\u00e9" * 4097, False), ("a\x00b", False), ("a\u202eb", False), ("a\rb", False),
        ("a\x0bb", False), ("a\u2028b", False), ("a\udc80b", False), (["x"], False),
    ],
    "upstream": [
        ("https://github.com/ga-fdp/x.git", True), ("https://github.com", True),
        ("https://github.com:443/x", True), ("https://github.com/x?q=1&r=a_b#f", True),
        ("https://git.example.org:65535/", True), (LONG_OK, True),
        (LONG_OK + "x", False), ("https://u:tok@github.com/x", False), ("http://x", False),
        ("HTTPS://github.com/x", False), ("https://github.com:0/x", False),
        ("https://github.com:65536/x", False), ("https://github.com:123456/x", False),
        ("https://github.com/a b", False), ('https://github.com/a"b', False),
        ("https://github.com/a<b", False), ("https://github.com/a`b", False),
        ("https://github.com/a\\b", False), ("https://my_host/x", False),
        ("https://b\u00fccher.de/x", False), ("https://[::1]:8443/x", False),
        ("https://github.com/x\n", False), ("", False), (None, True),
    ],
    "tag": [
        ("paper-v1", True), ("v1.0_a", True), ("0", True), ("x" * 64, True),
        ("Paper", False), ("tags", False), ("x" * 65, False), ("-x", False), (".x", False),
        ("20261203T000000Z-abcdef0", False), ("v1\n", False), ("", False), (1, False),
    ],
    "source": [("folder", True), ("repo", False), ("Folder", False), ("", False)],
}


def client_accepts(key, value) -> bool:
    try:
        SH.check_meta({key: value})
    except CmfError:
        return False
    return True


class TestMetaRules(unittest.TestCase):
    def test_table(self):
        for key, cases in META_CASES.items():
            for value, ok in cases:
                with self.subTest(key=key, value=value):
                    self.assertEqual(client_accepts(key, value), ok)

    def test_lone_surrogate_is_not_utf8(self):
        for key in ("title", "description"):
            with self.assertRaisesRegex(CmfError, "not valid UTF-8"):
                SH.check_meta({key: "fits \udcc3"})

    def test_none_values_are_dropped(self):
        self.assertEqual(SH.check_meta({"title": "t", "upstream": None}), {"title": "t"})

    def test_unknown_key(self):
        with self.assertRaisesRegex(CmfError, "unknown share metadata"):
            SH.check_meta({"colour": "red"})

    @unittest.skipUnless(os.environ.get("CMFSHARE_SRC"), "CMFSHARE_SRC not set")
    def test_matches_the_server(self):
        sys.path.insert(0, os.environ["CMFSHARE_SRC"])
        try:
            req = importlib.import_module("cmfshare.request")
        finally:
            sys.path.pop(0)
        for key, cases in META_CASES.items():
            for value, _ in cases:
                if value is None:
                    continue                  # the client drops None; it is never sent
                with self.subTest(key=key, value=value):
                    self.assertEqual(client_accepts(key, value),
                                     req._v2_errors({key: value}) == [])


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

    def test_only_what_the_server_accepts(self):
        for remote in ("https://github.com/a/b c", "https://[::1]:8443/x",
                       "https://b\u00fccher.de/x", "https://github.com/" + "x" * 600,
                       "https://my_host/x", 'https://github.com/a"b', "https://github.com:0/x"):
            with self.subTest(remote=remote):
                self.assertIsNone(self._url(remote))
        self.assertIsNone(self._url("https://github.com/a/b;tok=1"))   # path parameter
        self.assertEqual(self._url("https://tok@github.com:8443/a/b"),
                         "https://github.com:8443/a/b")


if __name__ == "__main__":
    unittest.main()
