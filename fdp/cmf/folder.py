"""Share a folder that is not in a repo. The folder is hashed in place and
uploaded from where it is; a hidden repo per device and name holds only the
pointer (data.dvc), so no copy of the folder is made."""
from __future__ import annotations

import errno
import functools
import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from . import CmfError
from .objects import Obj
from .remote import ensure_read_remote
from .repo import JWT_B, config_get, head, run, shares_root
from .share import (MAX_DESCRIPTION, NAME_RE, _description_ok, _safe_relpath, check_meta,
                    read_shared, share, shared_key)
from .upload import upload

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


def state_dir(device: str, name: str) -> Path:
    """The hidden pointer-only repo for the folder share <name> on device."""
    return shares_root() / device / name


def _readme_description(p: Path) -> str:
    """The README's text with CRLF and lone CR line ends made LF; refused,
    naming the file, if cmfshare would not take it as a description."""
    text = p.read_bytes().decode("utf-8", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not _description_ok(text):
        if len(text.encode("utf-8", "surrogatepass")) > MAX_DESCRIPTION:
            why = f"it is over {MAX_DESCRIPTION} bytes"
        elif not text.strip():
            why = "it is empty"
        else:
            why = "it has a control or bidi character"
        raise CmfError(f"{p.name} can't be used as the description ({why}); "
                       "pass --description")
    return text


def description_for(src: Path, given) -> str:
    if given:
        return given
    for n in ("README.md", "README.txt"):
        p = Path(src) / n
        if p.is_file() and not p.is_symlink():
            return _readme_description(p)
    raise CmfError("pass --description, or put a README.md in the folder: a share with "
                   "no description cannot be judged when it is proposed as a dataset")


def _size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def _hidden_repo(session, name: str) -> Path:
    """Make or finish the hidden repo. Each step runs whenever its result is
    missing, so a run stopped part way (Ctrl-C, no dvc) is completed next time."""
    repo = state_dir(session.device, name)
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / ".git" / "HEAD").is_file():
        # no template: a user's info/exclude could hide README.md or data.dvc
        run(["git", "init", "-q", "--template="], repo)
    if not all((repo / p).is_file() for p in (".dvc/config", ".dvc/.gitignore", ".dvcignore")):
        run(["dvc", "init", "-q", "--force"], repo)
    if not (repo / ".gitignore").is_file():
        (repo / ".gitignore").write_text("/data\n")
    ensure_read_remote(repo, session)           # the remote is (re)checked every run
    return repo


def _write_atomic(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(body)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _has_head(repo) -> bool:
    return run(["git", "rev-parse", "-q", "--verify", "HEAD"], repo, check=False).returncode == 0


def _undo_commit(repo) -> None:
    """Drop the commit just made, keeping its changes staged, so the next run
    commits again instead of finding nothing new."""
    if run(["git", "rev-parse", "-q", "--verify", "HEAD~1"], repo, check=False).returncode == 0:
        run(["git", "reset", "-q", "--soft", "HEAD~1"], repo)
    else:
        run(["git", "update-ref", "-d", "HEAD"], repo)


def publish(session, src, name, *, title, description=None, tag=None,
            wait=True, say=print, poll=30.0):
    """Share the folder src as <login>/<name>. Returns RESULT.yaml as a
    dict; None if nothing changed since the last publish or not waiting."""
    src = Path(src)
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise CmfError("pass a NAME: lower-case letters, digits, '.', '_', '-'")
    if not title:
        raise CmfError("pass --title: a folder share needs a title")
    if not src.is_dir():
        raise CmfError(f"{src} is not a directory")
    meta = check_meta({"title": title, "description": description_for(src, description),
                       "tag": tag, "source": "folder"})
    entries = walk(src)
    say(f"{len(entries)} files, {_size(sum(e.size for e in entries))}, from {src}. "
        "A share is permanent and readable by every DIII-D member.")
    login = session.login()
    repo = _hidden_repo(session, name)
    body, dir_md5 = dir_object(entries)
    cache = Path(run(["dvc", "cache", "dir"], repo).stdout.strip())
    dir_local = cache / "files" / "md5" / dir_md5[:2] / dir_md5[2:]
    try:
        good = dir_local.read_bytes() == body
    except OSError:
        good = False
    if not good:                       # missing, or left short by an interrupted write
        _write_atomic(dir_local, body)
    (repo / "data.dvc").write_text(dvc_file(dir_md5, entries))
    (repo / "README.md").write_text(f"# {meta['title']}\n\n{meta['description'].rstrip()}\n")
    run(["git", "add", "-A"], repo)
    committed = not (_has_head(repo) and run(["git", "diff", "--cached", "--quiet"], repo,
                                             check=False).returncode == 0)
    if committed:
        run(["git", "-c", f"user.name={login}", "-c", f"user.email={login}@users.fdp.invalid",
             "commit", "--no-verify", "-q", "-m", f"publish: {meta['title']}"], repo)
    else:
        # "nothing to do" means HEAD was shared, not merely that the tree is unchanged:
        # a commit whose request never got in, or got an error result, is shared again.
        done = config_get(repo, shared_key(name, head(repo)))
        if done is not None:
            path, shared_tag = read_shared(done)
            version = str(path).rsplit("/", 1)[-1]
            if meta.get("tag") and meta["tag"] != shared_tag:
                say(f"Note: tag {meta['tag']} was not applied: this commit is already "
                    f"shared as {version}, and a tag can only be set when sharing.")
            say(f"{name} is unchanged since {version}; nothing to do.")
            return None
    # On a rerun (HEAD not shared yet) the earlier upload may have been
    # partial; the store's existence check skips what is already there.
    try:
        objs = list({e.md5: Obj(e.md5, e.path, opener=functools.partial(open_entry, e),
                                label=e.relpath)
                     for e in entries}.values())
        objs.append(Obj(dir_md5, dir_local))
        upload(session, objs, read_token=session.read_token(),
               store_token=session.store_token(), say=say)
        moved = changed(entries)
        if moved:
            raise CmfError(f"{src} changed while it was being published ("
                           + _listed(moved) + "); run it again")
    except BaseException:
        if committed:
            _undo_commit(repo)
        raise
    return share(session, repo, name, meta=meta, uploaded=True, allow_dirty=True,
                 wait=wait, say=say, poll=poll)
