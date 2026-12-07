"""An in-process origin for the fdp.cmf tests. Not a security boundary."""
import base64
import json
import shutil
import threading
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import yaml

NS = "/fdp-d3d"


def _scopes(header):
    if not header or not header.startswith("Bearer "):
        return []
    try:
        payload = header[7:].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return []
    return claims.get("scope", "").split()


def _covers(prefix, rel):
    prefix = prefix.rstrip("/") or ""
    return rel == prefix or rel.startswith(prefix + "/") or prefix == ""


class FakeOrigin:
    def __init__(self, root):
        self.root = Path(root)
        self.result_after = 0          # RESULT.yaml GETs answered 404 first
        self.requests = []             # (method, rel, scope-kind) log
        self._gets = {}
        self._lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def path(self, rel):
        return self.root / rel.lstrip("/")

    def _share(self, rel, body):
        parts = rel.strip("/").split("/")      # users/<login>/.requests/<id>/request.yaml
        login, rid = parts[1], parts[3]
        req = yaml.safe_load(body)
        self.last_request = req
        self._results = getattr(self, "_results", {})
        if getattr(self, "v1_only", False) and req.get("schema") != "share-request-1":
            self._results[rid] = (login, {"schema": "share-result-1", "status": "error",
                                          "errors": ["schema must be share-request-1"]})
            return
        tag = req.get("tag")
        tagfile = self.path(f"/users/{login}/{req['workflow']}/tags/{tag}") if tag else None
        if tagfile is not None and tagfile.exists():
            self._results[rid] = (login, {"schema": "share-result-1", "status": "error",
                                          "errors": [f"tag {tag} already names version "
                                                     f"{tagfile.read_text().strip()}"]})
            return
        with self._lock:
            now = datetime.now(timezone.utc)
            while True:
                version = now.strftime("%Y%m%dT%H%M%SZ") + "-" + req["commit"][:7]
                share = self.path(f"/users/{login}/{req['workflow']}/{version}")
                if not share.exists():
                    break
                now += timedelta(seconds=1)
        share.mkdir(parents=True)
        shutil.copy(self.path(f"/users/{login}/.requests/{rid}/repo.bundle"),
                    share / "repo.bundle")
        meta = {k: req[k] for k in ("title", "description", "upstream", "tag", "source")
                if k in req}
        (share / "SHARE.yaml").write_text(yaml.safe_dump({
            "schema": "share-2" if meta else "share-1", "login": login,
            "workflow": req["workflow"], "version": version, "commit": req["commit"],
            "request": rid, **meta,
            "outputs": [{"path": "x", "md5": "0" * 32, "size": 3}]}))
        address = f"users/{login}/{req['workflow']}/{version}"
        if getattr(self, "tag_fails_after_publish", False):
            # cmfshare 0.3.0 TagError: published, then the tag lost a race
            self._results[rid] = (login, {"schema": "share-result-1", "status": "error",
                                          "share": address,
                                          "errors": [f"shared as {address}, but tag {tag} "
                                                     "already names version "
                                                     "20261201T000000Z-0000000"]})
            return
        if tagfile is not None:
            tagfile.parent.mkdir(parents=True, exist_ok=True)
            tagfile.write_text(version + "\n")
        result = {"schema": "share-result-1", "status": "ok", "share": address,
                  "objects": 1, "bytes": 3}
        self._results[rid] = (login, result)

    def _handler(origin):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _rel(self):
                p = unquote(urlsplit(self.path).path)
                if not p.startswith(NS):
                    return None
                return p[len(NS):] or "/"

            def _allowed(self, rel, op):
                for s in _scopes(self.headers.get("Authorization")):
                    kind, _, prefix = s.partition(":")
                    if kind == "storage.read" and _covers(prefix, rel):
                        return "read"
                    if (kind == "storage.create" and op in ("stat", "create")
                            and _covers(prefix, rel)):
                        return "create"
                return None

            def _send(self, code, body=b"", ctype="application/octet-stream"):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Type", ctype)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _gate(self, op):
                rel = self._rel()
                who = self._allowed(rel, op) if rel else None
                origin.requests.append((self.command, rel, who))
                if who is None:
                    self._send(403)
                    return None
                return rel

            def do_HEAD(self):
                rel = self._gate("stat")
                if rel is None:
                    return
                p = origin.path(rel)
                if not p.is_file():
                    return self._send(200 if p.exists() else 404)
                self.send_response(200)                    # a file's real length
                self.send_header("Content-Length", str(p.stat().st_size))
                self.end_headers()

            def do_GET(self):
                rel = self._gate("read")
                if rel is None:
                    return
                if rel.endswith("/RESULT.yaml"):
                    rid = rel.split("/")[-2]
                    n = origin._gets.get(rid, 0)
                    origin._gets[rid] = n + 1
                    res = getattr(origin, "_results", {}).get(rid)
                    if res is None or n < origin.result_after:
                        return self._send(404)
                    return self._send(200, yaml.safe_dump(res[1]).encode())
                p = origin.path(rel)
                if not p.is_file():
                    return self._send(404)
                self._send(200, p.read_bytes())

            def do_PUT(self):
                rel = self._gate("create")
                if rel is None:
                    return
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                p = origin.path(rel)
                if p.exists():
                    return self._send(403)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(body)
                if rel.endswith("/request.yaml") and "/.requests/" in rel:
                    origin._share(rel, body)
                    if getattr(origin, "lose_request_reply", False):
                        origin.lose_request_reply = False      # one-shot
                        return self._send(500)                 # accepted; the reply is lost
                self._send(201)

            def do_MKCOL(self):
                rel = self._gate("create")
                if rel is None:
                    return
                p = origin.path(rel)
                if p.exists():
                    return self._send(405)
                p.mkdir(parents=True)
                self._send(201)

            def do_PROPFIND(self):
                depth = self.headers.get("Depth", "1")
                rel = self._gate("stat" if depth == "0" else "read")
                if rel is None:
                    return
                if self.headers.get("Content-Length"):
                    self.rfile.read(int(self.headers["Content-Length"]))
                p = origin.path(rel)
                if not p.exists():
                    return self._send(404)
                items = [p] + (sorted(p.iterdir()) if depth != "0" and p.is_dir() else [])
                out = ['<?xml version="1.0" encoding="utf-8"?><d:multistatus xmlns:d="DAV:">']
                for it in items:
                    href = NS + "/" + quote(str(it.relative_to(origin.root))) + ("/" if it.is_dir() else "")
                    if it == origin.root:
                        href = NS + "/"
                    st = it.stat()
                    rt = "<d:collection/>" if it.is_dir() else ""
                    size = "" if it.is_dir() else f"<d:getcontentlength>{st.st_size}</d:getcontentlength>"
                    out.append(
                        f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>"
                        f"<d:resourcetype>{rt}</d:resourcetype>{size}"
                        f"<d:getlastmodified>{formatdate(st.st_mtime, usegmt=True)}</d:getlastmodified>"
                        f"<d:getetag>\"{int(st.st_mtime)}-{st.st_size}\"</d:getetag>"
                        f"</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>")
                out.append("</d:multistatus>")
                self._send(207, "".join(out).encode(), "application/xml; charset=utf-8")
        return H
