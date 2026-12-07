import tempfile
import unittest
from unittest import mock
from pathlib import Path

import yaml

from fdp.cmf import CmfError
from fdp.cmf import index as I
from cmf_helpers import READ, fake_session
from cmf_fake_origin import FakeOrigin


class TestIndex(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.origin = FakeOrigin(Path(self.td.name) / "root")
        self.s = fake_session(self.origin.url)
        for login, name, version in (("alice", "wf", "20261201T000000Z-abc1234"),
                                     ("alice", "wf", "20261202T000000Z-def5678"),
                                     ("bob", "other", "20261203T000000Z-0123abc")):
            d = self.origin.path(f"/users/{login}/{name}/{version}")
            d.mkdir(parents=True)
            (d / "SHARE.yaml").write_text(yaml.safe_dump(
                {"commit": "c" * 40, "outputs": [{"size": 5}, {"size": 7}]}))
        self.origin.path("/users/alice/.requests").mkdir()
        self.origin.path("/users/alice/scratch").mkdir()

    def tearDown(self):
        self.origin.close()
        self.td.cleanup()

    def test_children_skips_hidden(self):
        self.assertEqual(I.children(self.s.users_url + "/alice", READ), ["scratch", "wf"])

    def test_children_of_missing_is_empty(self):
        self.assertEqual(I.children(self.s.users_url + "/nobody", READ), [])

    def test_versions_filter_by_pattern(self):
        self.assertEqual(I.versions(self.s, READ, "alice", "scratch"), [])
        self.assertEqual(I.versions(self.s, READ, "alice", "wf"),
                         ["20261201T000000Z-abc1234", "20261202T000000Z-def5678"])

    def test_resolve_latest_and_pinned(self):
        self.assertEqual(I.resolve(self.s, READ, "alice/wf"),
                         ("alice", "wf", "20261202T000000Z-def5678"))
        self.assertEqual(I.resolve(self.s, READ, "alice/wf/20261201T000000Z-abc1234")[2],
                         "20261201T000000Z-abc1234")

    def test_resolve_errors(self):
        with self.assertRaisesRegex(CmfError, "no share alice/nope"):
            I.resolve(self.s, READ, "alice/nope")
        with self.assertRaisesRegex(CmfError, "no version"):
            I.resolve(self.s, READ, "alice/wf/20991231T000000Z-9999999")
        with self.assertRaisesRegex(CmfError, "<login>/<name>"):
            I.resolve(self.s, READ, "justone")

    def _tag(self, tag, body):
        tags = self.origin.path("/users/alice/wf/tags")
        tags.mkdir(exist_ok=True)
        (tags / tag).write_text(body)

    def test_resolve_follows_a_tag(self):
        self._tag("paper-v1", "20261201T000000Z-abc1234\n")
        self.assertEqual(I.resolve(self.s, READ, "alice/wf/paper-v1"),
                         ("alice", "wf", "20261201T000000Z-abc1234"))

    def test_resolve_unknown_tag(self):
        with self.assertRaisesRegex(CmfError, "no version or tag nope of alice/wf"):
            I.resolve(self.s, READ, "alice/wf/nope")

    def test_tag_naming_a_missing_version(self):
        self._tag("bad", "20991231T000000Z-0000000\n")
        with self.assertRaisesRegex(CmfError, "tag bad names .*not a version of alice/wf"):
            I.resolve(self.s, READ, "alice/wf/bad")

    def test_tag_with_garbage_is_refused_briefly(self):
        self._tag("junk", "not a version\n" * 100)
        with self.assertRaisesRegex(CmfError, "tag junk names") as cm:
            I.resolve(self.s, READ, "alice/wf/junk")
        self.assertLess(len(str(cm.exception)), 300)

    def test_version_shaped_never_reads_a_tag(self):
        # A version-shaped third part is a version, never a tag (cmfshare and
        # check_tag refuse version-shaped tags), so no tag file is consulted.
        self._tag("20991231T000000Z-9999999", "20261201T000000Z-abc1234\n")
        with self.assertRaisesRegex(CmfError, "no version 20991231T000000Z-9999999"):
            I.resolve(self.s, READ, "alice/wf/20991231T000000Z-9999999")

    def test_bad_tag_names_are_refused_without_reading_a_tag(self):
        with mock.patch.object(I, "request", wraps=I.request) as req:
            for bad in ("..", ".", "Tags", "tags", "a b", "x" * 65):
                with self.assertRaisesRegex(CmfError, "no version or tag"):
                    I.resolve(self.s, READ, f"alice/wf/{bad}")
        self.assertFalse([c for c in req.call_args_list if "/tags" in c.args[1]])

    def test_version_names_match_cmfshare(self):
        self.assertTrue(I.VERSION_RE.match("20261206T110000Z-abc1234"))
        for bad in ("20261206T110000Z-1", "20261206T110000Z", "20261206T110000Z-ABC1234"):
            self.assertFalse(I.VERSION_RE.match(bad), bad)

    def test_share_yaml(self):
        meta = I.share_yaml(self.s, READ, "bob", "other", "20261203T000000Z-0123abc")
        self.assertEqual(meta["commit"], "c" * 40)

    def test_listing_needs_the_read_token(self):
        from cmf_helpers import STORE
        with self.assertRaisesRegex(CmfError, "403"):
            I.children(self.s.users_url, STORE)



    def test_hrefs_absolute_full_url_encoded_and_self_excluded(self):
        body = (b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">'
                b'<d:response><d:href>https://h:8443/fdp-d3d/users/alice/</d:href></d:response>'
                b'<d:response><d:href>https://h:8443/fdp-d3d/users/alice/my%20wf/</d:href></d:response>'
                b'<d:response><d:href>/fdp-d3d/users/alice/plain</d:href></d:response>'
                b'<d:response><d:href>/fdp-d3d/users/alice/.hidden/</d:href></d:response>'
                b'</d:multistatus>')
        with mock.patch.object(I, "request", return_value=(207, body)):
            self.assertEqual(I.children("https://h:8443/fdp-d3d/users/alice", READ),
                             ["my wf", "plain"])

    def test_non_xml_207_is_cmferror(self):
        with mock.patch.object(I, "request", return_value=(207, b"<html>nope")):
            with self.assertRaisesRegex(CmfError, "not valid XML"):
                I.children(self.s.users_url, READ)

    def test_share_yaml_non_mapping_is_cmferror(self):
        d = self.origin.path("/users/bob/bad/20261204T000000Z-4444444")
        d.mkdir(parents=True)
        (d / "SHARE.yaml").write_text("- a\n- b\n")
        with self.assertRaisesRegex(CmfError, "not a mapping"):
            I.share_yaml(self.s, READ, "bob", "bad", "20261204T000000Z-4444444")


if __name__ == "__main__":
    unittest.main()
