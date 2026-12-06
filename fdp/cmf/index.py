"""Shares under <users>/<login>/<name>/<version>, read with the read token."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from urllib.parse import unquote, urlsplit

import yaml

from . import CmfError
from .http import request

VERSION_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{7}$")   # cmfshare: <stamp>-<commit[:7]>


def children(url, token) -> "list[str]":
    """Names directly under url (PROPFIND depth 1), hidden ones skipped."""
    status, body = request("PROPFIND", url.rstrip("/") + "/", token,
                           headers={"Depth": "1"})
    if status == 404:
        return []
    if status != 207:
        raise CmfError(f"listing {url}: HTTP {status}")
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise CmfError(f"listing {url}: reply is not valid XML") from None
    base = unquote(urlsplit(url).path).rstrip("/")
    names = set()
    for href in root.iter("{DAV:}href"):
        # hrefs are absolute paths or full URLs; urlsplit(...).path handles both
        path = unquote(urlsplit((href.text or "").strip()).path).rstrip("/")
        if path == base:
            continue
        name = path.rsplit("/", 1)[-1]
        if name and not name.startswith("."):
            names.add(name)
    return sorted(names)


def versions(session, token, login, name) -> "list[str]":
    return [v for v in children(f"{session.users_url}/{login}/{name}", token)
            if VERSION_RE.match(v)]


def share_url(session, login, name, version) -> str:
    return f"{session.users_url}/{login}/{name}/{version}"


def share_yaml(session, token, login, name, version) -> dict:
    url = share_url(session, login, name, version) + "/SHARE.yaml"
    status, body = request("GET", url, token)
    if status != 200:
        raise CmfError(f"reading {login}/{name}/{version}: HTTP {status}")
    try:
        meta = yaml.safe_load(body)
    except yaml.YAMLError:
        raise CmfError(f"SHARE.yaml of {login}/{name}/{version} is not valid YAML") from None
    if not isinstance(meta, dict):
        raise CmfError(f"SHARE.yaml of {login}/{name}/{version} is not a mapping")
    return meta


def resolve(session, token, address):
    """'<login>/<name>[/<version>]' -> (login, name, version); latest by default."""
    parts = address.strip("/").split("/")
    if len(parts) not in (2, 3):
        raise CmfError("a share address is <login>/<name>[/<version>]")
    login, name = parts[0], parts[1]
    vs = versions(session, token, login, name)
    if not vs:
        raise CmfError(f"no share {login}/{name}")
    version = parts[2] if len(parts) == 3 else vs[-1]
    if version not in vs:
        raise CmfError(f"no version {version} of {login}/{name}")
    return login, name, version
