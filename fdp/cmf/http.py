"""Minimal HTTP for the store: stdlib only, tokens only in headers."""
from __future__ import annotations

import os
import shutil
import urllib.error
import urllib.request
from pathlib import Path

from . import CmfError
from .session import hide_tokens

# Python-urllib's default User-Agent is refused by osg-htc.org; use our own.
UA = "fdp-cmf"
TIMEOUT = 120


def _req(method, url, token, data=None, headers=None):
    hd = {"User-Agent": UA}
    if token:
        hd["Authorization"] = "Bearer " + token
    hd.update(headers or {})
    return urllib.request.Request(url, data=data, method=method, headers=hd)


def request(method, url, token=None, *, data=None, headers=None):
    """(status, body). HTTP errors are returned, not raised."""
    try:
        with urllib.request.urlopen(_req(method, url, token, data, headers),
                                    timeout=TIMEOUT) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        raise CmfError(f"{method} {url}: {hide_tokens(str(e))}") from None


def put_file(url, token, path) -> int:
    """Stream a file with PUT; returns the status."""
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        return request("PUT", url, token, data=fh, headers={
            "Content-Length": str(size),
            "Content-Type": "application/octet-stream"})[0]


def get_file(url, token, dest) -> None:
    """Stream a GET to dest; CmfError on any status but 200."""
    try:
        with urllib.request.urlopen(_req("GET", url, token), timeout=TIMEOUT) as r, \
                open(dest, "wb") as out:
            shutil.copyfileobj(r, out, 1 << 20)
    except urllib.error.HTTPError as e:
        Path(dest).unlink(missing_ok=True)
        raise CmfError(f"GET {url}: HTTP {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        Path(dest).unlink(missing_ok=True)
        raise CmfError(f"GET {url}: {hide_tokens(str(e))}") from None
