"""Minimal HTTP for the store: stdlib only, tokens only in headers."""
from __future__ import annotations

import http.client
import os
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from pathlib import Path

from . import CmfError
from .session import hide_tokens

# Python-urllib's default User-Agent is refused by osg-htc.org; use our own.
UA = "fdp-cmf"
TIMEOUT = 120


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward the Authorization header to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        a, b = urlsplit(req.full_url), urlsplit(newurl)
        if (a.scheme, a.netloc) != (b.scheme, b.netloc):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SameHostRedirect)


def _req(method, url, token, data=None, headers=None):
    hd = {"User-Agent": UA}
    if token:
        hd["Authorization"] = "Bearer " + token
    hd.update(headers or {})
    return urllib.request.Request(url, data=data, method=method, headers=hd)


def request(method, url, token=None, *, data=None, headers=None):
    """(status, body). HTTP errors are returned, not raised."""
    try:
        with _OPENER.open(_req(method, url, token, data, headers),
                                    timeout=TIMEOUT) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        raise CmfError(f"{method} {url}: {hide_tokens(str(e))}") from None


class _Bounded:
    """At most size bytes of fh; a short read means the file shrank."""

    def __init__(self, fh, size, name):
        self.fh, self.left, self.name = fh, size, name

    def read(self, n=-1):
        if self.left <= 0:
            return b""
        b = self.fh.read(self.left if n is None or n < 0 else min(n, self.left))
        if not b:
            raise CmfError(f"{self.name} changed while it was being uploaded; run it again")
        self.left -= len(b)
        return b


def _stamp(st):
    return st.st_size, st.st_mtime_ns, st.st_ctime_ns


def head_info(url, token=None):
    """(status, Content-Length as an int, or None if absent) of a HEAD.
    HTTP errors are returned, not raised."""
    try:
        with _OPENER.open(_req("HEAD", url, token), timeout=TIMEOUT) as r:
            status, n = r.status, r.headers.get("Content-Length")
    except urllib.error.HTTPError as e:
        return e.code, None
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        raise CmfError(f"HEAD {url}: {hide_tokens(str(e))}") from None
    try:
        return status, int(n) if n is not None else None
    except ValueError:
        return status, None


def put_file(url, token, path, opener=None, label=None) -> int:
    """Stream a file with PUT; returns the status. With opener (returns an
    fd), the file is read from that fd only, never reopened by path, and
    must not change while it is sent; label names it in that error."""
    label = label or path
    headers = {"Content-Type": "application/octet-stream"}
    if opener is None:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            return request("PUT", url, token, data=fh,
                           headers={"Content-Length": str(size), **headers})[0]
    fd = opener()
    try:
        fh = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with fh:
        before = os.fstat(fh.fileno())
        status = request("PUT", url, token, data=_Bounded(fh, before.st_size, label),
                         headers={"Content-Length": str(before.st_size), **headers})[0]
        after = os.fstat(fh.fileno())
    if _stamp(after) != _stamp(before):
        raise CmfError(f"{label} changed while it was being uploaded; run it again")
    return status


def get_file(url, token, dest) -> None:
    """Stream a GET to dest (via dest.part); CmfError on any failure."""
    part = Path(str(dest) + ".part")
    try:
        with _OPENER.open(_req("GET", url, token), timeout=TIMEOUT) as r, \
                open(part, "wb") as out:
            want = r.headers.get("Content-Length")
            got = 0
            while chunk := r.read(1 << 20):
                out.write(chunk)
                got += len(chunk)
        if want is not None and got != int(want):
            raise CmfError(f"GET {url}: truncated ({got} of {want} bytes)")
        os.replace(part, dest)
    except CmfError:
        part.unlink(missing_ok=True)
        raise
    except urllib.error.HTTPError as e:
        part.unlink(missing_ok=True)
        raise CmfError(f"GET {url}: HTTP {e.code}") from None
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        part.unlink(missing_ok=True)
        raise CmfError(f"GET {url}: {hide_tokens(str(e))}") from None
