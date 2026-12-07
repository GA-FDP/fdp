"""Share a folder that is not in a repo. The folder is hashed in place and
uploaded from where it is; a hidden repo per device and name holds only the
pointer (data.dvc), so no copy of the folder is made."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from . import CmfError
from .repo import JWT_B
from .share import _safe_relpath

MAX_FILES = 1_000_000          # cmfshare's object limit per share
_CHUNK = 1 << 20
_OVERLAP = 4096                # a JWT split across two chunks is still found
_LISTED = 10


@dataclass(frozen=True)
class Entry:
    relpath: str               # posix, relative to the folder
    path: Path
    size: int
    mtime_ns: int
    md5: str


def _scan(path: Path):
    """(md5, has a JWT) in one read."""
    h, tail, hit = hashlib.md5(), b"", False
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            h.update(chunk)
            if not hit and JWT_B.search(tail + chunk):
                hit = True
            tail = chunk[-_OVERLAP:]
    return h.hexdigest(), hit


def _listed(items) -> str:
    more = " ..." if len(items) > _LISTED else ""
    return ", ".join(items[:_LISTED]) + more


def walk(top) -> "list[Entry]":
    """Every file under top, sorted by relpath, hashed. Refuses symlinks,
    special files, a repo, names cmfshare would refuse, and JWTs."""
    top = Path(top)
    try:
        st = os.lstat(top)
    except FileNotFoundError:
        raise CmfError(f"{top}: no such directory") from None
    if not stat.S_ISDIR(st.st_mode):
        raise CmfError(f"{top} is not a directory")
    found = []
    for d, dirs, files in os.walk(top):
        dirs.sort()
        for name in dirs + files:
            p = Path(d) / name
            rel = p.relative_to(top).as_posix()
            if name in (".git", ".dvc"):
                raise CmfError(f"{rel}: this folder holds a repo; run `fdp share` inside it instead")
            m = os.lstat(p).st_mode
            if stat.S_ISLNK(m):
                raise CmfError(f"{rel} is a symlink; folder shares take regular files only")
            if name in files:
                if not stat.S_ISREG(m):
                    raise CmfError(f"{rel} is not a regular file")
                _safe_relpath(rel)
                found.append((rel, p))
                if len(found) > MAX_FILES:
                    raise CmfError(f"{top} has more than {MAX_FILES} files; the limit per share")
    if not found:
        raise CmfError(f"{top} has no files to share")
    entries, hits = [], []
    for rel, p in sorted(found):
        before = os.stat(p)
        md5, hit = _scan(p)
        if hit:
            hits.append(rel)
        entries.append(Entry(rel, p, before.st_size, before.st_mtime_ns, md5))
    if hits:
        raise CmfError("JWT-shaped strings (tokens?) in: " + _listed(hits)
                       + "; remove them before sharing")
    return entries


def dir_object(entries) -> "tuple[bytes, str]":
    """DVC 3's directory object (dvc_data Tree.as_bytes) and its name."""
    items = sorted(({"md5": e.md5, "relpath": e.relpath} for e in entries),
                   key=lambda i: i["relpath"])
    body = json.dumps(items, sort_keys=True).encode()
    return body, hashlib.md5(body).hexdigest() + ".dir"


def dvc_file(dir_md5: str, entries, path: str = "data") -> str:
    """data.dvc exactly as `dvc add` writes it."""
    return (f"outs:\n- md5: {dir_md5}\n  size: {sum(e.size for e in entries)}\n"
            f"  nfiles: {len(entries)}\n  hash: md5\n  path: {path}\n")


def changed(entries) -> "list[str]":
    """relpaths whose size or mtime differ from the walk, or that are gone."""
    out = []
    for e in entries:
        try:
            st = os.stat(e.path)
        except FileNotFoundError:
            out.append(e.relpath)
            continue
        if (st.st_size, st.st_mtime_ns) != (e.size, e.mtime_ns):
            out.append(e.relpath)
    return out
