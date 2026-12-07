import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import unittest
from pathlib import Path

from fdp.cmf import CmfError
from fdp.cmf import http
from cmf_helpers import READ, STORE
from cmf_fake_origin import FakeOrigin


class TestHttp(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.origin = FakeOrigin(Path(self.td.name) / "root")
        self.base = self.origin.url + "/fdp-d3d/cmf/store"

    def tearDown(self):
        self.origin.close()
        self.td.cleanup()

    def test_put_file_then_head_and_get(self):
        src = Path(self.td.name) / "f"
        src.write_bytes(b"abc")
        self.assertEqual(http.put_file(self.base + "/files/md5/aa/b", STORE, src), 201)
        self.assertEqual(http.request("HEAD", self.base + "/files/md5/aa/b", STORE)[0], 200)
        self.assertEqual(http.request("GET", self.base + "/files/md5/aa/b", READ),
                         (200, b"abc"))

    def test_create_token_cannot_get_or_overwrite(self):
        src = Path(self.td.name) / "f"
        src.write_bytes(b"abc")
        http.put_file(self.base + "/o", STORE, src)
        self.assertEqual(http.request("GET", self.base + "/o", STORE)[0], 403)
        self.assertEqual(http.put_file(self.base + "/o", STORE, src), 403)

    def test_get_file_streams_to_disk(self):
        src = Path(self.td.name) / "f"
        src.write_bytes(b"x" * 300000)
        http.put_file(self.base + "/big", STORE, src)
        dest = Path(self.td.name) / "out"
        http.get_file(self.base + "/big", READ, dest)
        self.assertEqual(dest.read_bytes(), b"x" * 300000)

    def test_get_file_error_names_status_not_token(self):
        with self.assertRaises(CmfError) as cm:
            http.get_file(self.base + "/missing", READ, Path(self.td.name) / "o")
        self.assertIn("404", str(cm.exception))
        self.assertNotIn(READ, str(cm.exception))

    def test_unreachable_host_is_cmferror(self):
        with self.assertRaises(CmfError):
            http.request("HEAD", "http://127.0.0.1:1/x", READ)

    def _serve(self, handler):
        srv = HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def test_truncated_download_is_detected(self):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"abc")
                self.wfile.flush()
                self.close_connection = True
        port = self._serve(H)
        dest = Path(self.td.name) / "t"
        with self.assertRaises(CmfError) as cm:
            http.get_file(f"http://127.0.0.1:{port}/x", READ, dest)
        self.assertIn("truncated", str(cm.exception))
        self.assertFalse(dest.exists())
        self.assertFalse(Path(str(dest) + ".part").exists())

    def test_failed_get_keeps_existing_dest(self):
        dest = Path(self.td.name) / "keep"
        dest.write_bytes(b"old")
        with self.assertRaises(CmfError):
            http.get_file(self.base + "/missing", READ, dest)
        self.assertEqual(dest.read_bytes(), b"old")
        self.assertFalse(Path(str(dest) + ".part").exists())

    def test_cross_host_redirect_is_not_followed(self):
        hits = []

        class Other(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
        other = self._serve(Other)

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{other}/x")
                self.send_header("Content-Length", "0")
                self.end_headers()
        port = self._serve(H)
        self.assertEqual(http.request("GET", f"http://127.0.0.1:{port}/x", READ)[0], 302)
        self.assertEqual(hits, [])

    def test_user_agent_is_fixed(self):
        self.assertEqual(http.UA, "fdp-cmf")


if __name__ == "__main__":
    unittest.main()
