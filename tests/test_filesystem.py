# Copyright 2024 General Atomics
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for fdp.filesystem.FdpFileSystem (PROPFIND over HTTPS)."""

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

LISTING = (
    '<?xml version="1.0"?><D:multistatus xmlns:D="DAV:">'
    '<D:response><D:href>/fdp-d3d/x/</D:href><D:propstat><D:prop>'
    '<D:resourcetype><D:collection/></D:resourcetype></D:prop></D:propstat></D:response>'
    '<D:response><D:href>/fdp-d3d/x/dir1/</D:href><D:propstat><D:prop>'
    '<D:resourcetype><D:collection/></D:resourcetype></D:prop></D:propstat></D:response>'
    '<D:response><D:href>/fdp-d3d/x/file%3A1</D:href><D:propstat><D:prop>'
    '<D:resourcetype/></D:prop></D:propstat></D:response>'
    '</D:multistatus>')


class _Origin(BaseHTTPRequestHandler):
    seen = {}

    def log_message(self, *a):
        pass

    def do_PROPFIND(self):
        _Origin.seen = {"path": self.path, "depth": self.headers.get("Depth"),
                        "auth": self.headers.get("Authorization"),
                        "ua": self.headers.get("User-Agent")}
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        code, body = (207, LISTING.encode()) if self.path.startswith("/fdp-d3d/x") else (404, b"")
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestFdpFileSystem(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Origin)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def _fs(self):
        from fdp.filesystem import FdpFileSystem
        return FdpFileSystem(self.base)

    def test_ls_returns_path_objects_without_self(self):
        with mock.patch.dict("os.environ", {"BEARER_TOKEN": "t"}):
            out = self._fs().ls("/fdp-d3d/x")
        self.assertEqual(out, [Path("dir1"), Path("file:1")])
        self.assertEqual(_Origin.seen["depth"], "1")
        self.assertEqual(_Origin.seen["auth"], "Bearer t")
        self.assertNotIn("Python-urllib", _Origin.seen["ua"])

    def test_ls_dirs_only(self):
        self.assertEqual(self._fs().ls("/fdp-d3d/x", dirs_only=True), [Path("dir1")])

    def test_missing_is_empty(self):
        self.assertEqual(self._fs().ls("/nope"), [])

    def test_root_scheme_becomes_https(self):
        from fdp.filesystem import _https_base
        self.assertEqual(_https_base("root://o.example:8443"), "https://o.example:8443")
        self.assertEqual(_https_base("roots://o.example:8443/"), "https://o.example:8443")
        self.assertEqual(_https_base("https://o.example"), "https://o.example")


if __name__ == "__main__":
    unittest.main()
