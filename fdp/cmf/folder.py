"""Share a folder that is not in a repo. The folder is hashed in place and
uploaded from where it is; a hidden repo per device and name holds only the
pointer (data.dvc), so no copy of the folder is made."""
from __future__ import annotations

import errno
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
_OVERLAP = 1 << 16             # a JWT split across two chunks is still found
_LISTED = 10
_REPO_DIRS = (".git", ".dvc", ".hg")


@dataclass(frozen=True)
class Entry:
    relpath: str               # posix, relative to the folder
    path: Path
    size: int
    mtime_ns: int
    md5: str
    ino: int = 0
    dev: int = 0
    ctime_ns: int = 0


def _scan(path: Path, rel: str):
    """(md5, has a JWT, fstat) in one read. Opens without following a symlink
    and without blocking on a FIFO; the stamp comes from the open fd."""
    h, tail, hit = hashlib.md5(), b"", False
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise CmfError(f"{rel} is a symlink; folder shares take regular files only") from None
        raise CmfError(f"{rel}: cannot read ({e.strerror})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CmfError(f"{rel} is not a regular file")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            for chunk in iter(lambda: fh.read(_CHUNK), b""):
                h.update(chunk)
                if not hit and (JWT_B.search(chunk)
                                or (tail and JWT_B.search(tail + chunk[:_OVERLAP]))):
                    hit = True
                tail = chunk[-_OVERLAP:]
    except OSError as e:
        raise CmfError(f"{rel}: cannot read ({e.strerror})") from None
    finally:
        if fd >= 0:
            os.close(fd)
    return h.hexdigest(), hit, st


def _listed(items) -> str:
    more = " ..." if len(items) > _LISTED else ""
    return ", ".join(items[:_LISTED]) + more


def _check_name(rel: str) -> None:
    try:
        raw = rel.encode("utf-8")
    except UnicodeEncodeError:
        raise CmfError(f"{rel.encode('utf-8', 'replace').decode()}: name is not valid UTF-8") from None
    if JWT_B.search(raw):
        raise CmfError("a JWT-shaped file name (token?) in the folder; rename it: "
                       + rel[:20] + "...")
    _safe_relpath(rel)


def walk(top) -> "list[Entry]":
    """Every file under top, sorted by relpath, hashed. Refuses symlinks,
    special files, a repo, names cmfshare would refuse, and JWTs. A symlink
    as top itself is followed."""
    top = Path(os.path.abspath(top))
    try:
        st = os.stat(top)
    except FileNotFoundError:
        raise CmfError(f"{top}: no such directory") from None
    if not stat.S_ISDIR(st.st_mode):
        raise CmfError(f"{top} is not a directory")
    top = top.resolve()
    found = []
    stack = [top]
    while stack:
        d = stack.pop()
        drel = d.relative_to(top).as_posix()
        try:
            with os.scandir(d) as it:
                children = list(it)
        except OSError as e:
            raise CmfError(f"{drel}: cannot read directory ({e.strerror})") from None
        for de in children:
            name = de.name
            rel = Path(de.path).relative_to(top).as_posix()   # not a slice: top may be /
            if name in _REPO_DIRS:
                raise CmfError(f"{rel}: the folder contains a repository ({name}); "
                               "a folder share cannot include one")
            if name == ".dvcignore":
                raise CmfError(f"{rel}: .dvcignore files cannot be in a folder share")
            if de.is_symlink():
                raise CmfError(f"{rel} is a symlink; folder shares take regular files only")
            if de.is_dir(follow_symlinks=False):
                stack.append(Path(de.path))
                continue
            if not de.is_file(follow_symlinks=False):
                raise CmfError(f"{rel} is not a regular file")
            _check_name(rel)
            found.append((rel, Path(de.path)))
            if len(found) > MAX_FILES:
                raise CmfError(f"{top} has more than {MAX_FILES} files; the limit per share")
    if not found:
        raise CmfError(f"{top} has no files to share")
    entries, hits = [], []
    for rel, p in sorted(found):
        md5, hit, before = _scan(p, rel)
        if hit:
            hits.append(rel)
        entries.append(Entry(rel, p, before.st_size, before.st_mtime_ns, md5,
                             before.st_ino, before.st_dev, before.st_ctime_ns))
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


def _same(e: Entry, st) -> bool:
    return (stat.S_ISREG(st.st_mode)
            and (st.st_ino, st.st_dev, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            == (e.ino, e.dev, e.size, e.mtime_ns, e.ctime_ns))


def changed(entries) -> "list[str]":
    """relpaths whose identity or content stamp differ from the walk, or that are gone."""
    out = []
    for e in entries:
        try:
            st = os.lstat(e.path)
        except OSError:
            out.append(e.relpath)
            continue
        if not _same(e, st):
            out.append(e.relpath)
    return out


def open_entry(e: Entry) -> int:
    """Open e read-only without following a symlink, and check it is still the
    file that was hashed. Returns the fd; the caller closes it."""
    msg = f"{e.relpath} changed since it was hashed; run it again"
    try:
        fd = os.open(e.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        raise CmfError(msg) from None
    try:
        ok = _same(e, os.fstat(fd))
    except OSError:
        ok = False
    if not ok:
        os.close(fd)
        raise CmfError(msg)
    return fd
