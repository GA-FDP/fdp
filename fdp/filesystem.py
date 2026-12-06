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

"""Origin directory listing for `fdp ls`, over WebDAV PROPFIND."""

import os
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

_DAV = "{DAV:}"
_BODY = (b'<?xml version="1.0" encoding="utf-8"?><D:propfind xmlns:D="DAV:">'
         b'<D:prop><D:resourcetype/></D:prop></D:propfind>')
# osg-htc.org and some origins refuse Python-urllib's default User-Agent.
_UA = "fdp-ls"


def _https_base(server: str) -> str:
    """root(s)://h:p and xroot(s)://h:p are served as HTTPS on the same port."""
    s = server.rstrip("/")
    for scheme in ("roots://", "root://", "xroots://", "xroot://"):
        if s.startswith(scheme):
            return "https://" + s[len(scheme):]
    return s


class FdpFileSystem:
    """Lists directories on a device's origin server."""

    def __init__(self, server: str):
        self.server = server
        self.base = _https_base(server)

    def ls(self, path: str | Path, dirs_only: bool = False) -> list[Path]:
        """List the directory at `path`. Returns a list of Path objects;
        an empty list when the path is missing or unreadable."""
        stripped = str(path).strip("/")
        rel = "/" + stripped + "/" if stripped else "/"
        url = self.base + urllib.parse.quote(rel)
        headers = {"Depth": "1", "Content-Type": "application/xml", "User-Agent": _UA}
        token = os.environ.get("BEARER_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=_BODY, method="PROPFIND", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                root = ET.fromstring(r.read())
        except (urllib.error.URLError, ET.ParseError):
            return []
        self_path = urllib.parse.unquote(rel).rstrip("/")
        out = []
        for resp in root.iter(f"{_DAV}response"):
            href = resp.findtext(f"{_DAV}href") or ""
            p = urllib.parse.unquote(urllib.parse.urlsplit(href).path).rstrip("/")
            if p == self_path or not p:
                continue
            is_dir = resp.find(f".//{_DAV}collection") is not None
            if dirs_only and not is_dir:
                continue
            out.append(Path(p.rsplit("/", 1)[-1]))
        return out
