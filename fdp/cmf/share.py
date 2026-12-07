"""Publish HEAD as an immutable version under <users>/<login>/<name>/."""
from __future__ import annotations

import hashlib
import re
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import yaml

from . import CmfError
from .http import put_file, request
from .index import VERSION_RE
from .objects import head_objects
from .repo import (JWT_B, config_get, config_set, config_unset, edited_code, head, run,
                   tracked_dirty)
from .upload import upload

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")   # request.yaml `workflow`
MAX_BUNDLE = 1 << 30                                   # cmfshare's limits
MAX_REQUEST_BYTES = 64 * 1024
MAX_PATHS = 1000

META_KEYS = ("title", "description", "upstream", "tag", "source")   # share-request-2
MAX_TITLE = 200
MAX_DESCRIPTION = 8192
OLD_CMFSHARE = ("the origin runs a cmfshare that cannot record a title, description, "
                "upstream or tag (that needs cmfshare 0.3.0 or newer); ask the origin "
                "admins to upgrade it, or "
                "share without them (`--no-upstream`, no --title/--description/--tag)")


def default_name(repo: Path) -> "str | None":
    name = Path(repo).name.lower()
    return name if NAME_RE.fullmatch(name) else None


def _safe_relpath(p) -> str:
    """cmfshare.layout.safe_relpath: relative, no empty, '.' or '..' part."""
    ok = isinstance(p, str) and p and "\x00" not in p and "\\" not in p \
        and not p.startswith("/") and not any(ord(c) < 0x20 or ord(c) == 0x7F for c in p)
    if ok:
        for part in p.split("/"):
            if part in ("", ".", "..") or len(part.encode("utf-8", "surrogatepass")) > 255:
                ok = False
    if not ok:
        raise CmfError(f"bad path {p!r}: must be relative, with no '..', '.' "
                       "or empty component")
    return p


def check_tag(tag: str) -> str:
    if not (isinstance(tag, str) and NAME_RE.fullmatch(tag)
            and not VERSION_RE.match(tag) and tag != "tags"):
        raise CmfError(f"bad tag {tag!r}: lower-case letters, digits, '.', '_', '-' "
                       "(at most 64), and not shaped like a version")
    return tag


def check_meta(meta) -> dict:
    meta = {k: v for k, v in (meta or {}).items() if v is not None}
    unknown = set(meta) - set(META_KEYS)
    if unknown:
        raise CmfError(f"unknown share metadata: {sorted(unknown)}")
    t = meta.get("title")
    if t is not None and not (isinstance(t, str) and 0 < len(t) <= MAX_TITLE
                              and t.isprintable()):
        raise CmfError(f"the title must be 1–{MAX_TITLE} characters on one line")
    d = meta.get("description")
    if d is not None and not (isinstance(d, str) and d.strip()
                              and len(d.encode("utf-8")) <= MAX_DESCRIPTION):
        raise CmfError(f"the description must be non-empty and at most {MAX_DESCRIPTION} bytes")
    if "tag" in meta:
        check_tag(meta["tag"])
    return meta


def upstream_url(repo) -> "str | None":
    """origin's URL as https with no user info, query or fragment; None if
    there is no origin or it is not reachable over https."""
    r = run(["git", "remote", "get-url", "origin"], repo, check=False)
    url = r.stdout.strip() if r.returncode == 0 else ""
    if url.startswith("git@github.com:"):
        url = "https://github.com/" + url[len("git@github.com:"):]
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        return None
    if p.scheme != "https" or not p.hostname:
        return None
    host = p.hostname + (f":{port}" if port else "")
    return urlunsplit(("https", host, p.path, "", ""))


def _request_doc(name, commit, sha, size, paths, meta=None) -> dict:
    doc = {"schema": "share-request-1", "workflow": name, "commit": commit,
           "bundle": {"sha256": sha, "size": size}}
    if paths:
        doc["paths"] = list(paths)
    if meta:
        doc["schema"] = "share-request-2"
        doc.update(meta)
    return doc


def check_paths(name, commit, paths, meta=None) -> "list[str]":
    """Validate paths like the daemon (trailing '/' stripped) and bound the
    request.yaml they produce; returns the cleaned list."""
    paths = list(paths)
    if len(paths) > MAX_PATHS:
        raise CmfError(f"at most {MAX_PATHS} paths may be shared, got {len(paths)}")
    clean = [_safe_relpath(p.rstrip("/") if isinstance(p, str) else p) for p in paths]
    clean = list(dict.fromkeys(clean))
    probe = yaml.safe_dump(_request_doc(name, commit, "0" * 64, MAX_BUNDLE, clean, meta),
                           sort_keys=False).encode()
    if len(probe) > MAX_REQUEST_BYTES:
        raise CmfError("the request would be larger than 64 KiB; share fewer paths")
    return clean


def pending_key(name, commit) -> str:
    # git config variable names must start with a letter, hence the "c".
    return f"fdp-pending.{name}.c{commit}"


def scan_history(repo, commit) -> "list[str]":
    """Blobs, commits and tags reachable from commit that contain a
    JWT-shaped string, as '<sha12> <path or type>'."""
    lines = run(["git", "rev-list", "--objects", commit], repo).stdout.splitlines()
    where = {}
    hits = []
    for line in lines:
        sha, _, path = line.partition(" ")
        where.setdefault(sha, path)
        if path and JWT_B.search(path.encode("utf-8", "surrogateescape")):
            hits.append(f"{sha[:12]} {path} (name)")
    check = subprocess.run(["git", "cat-file", "--batch-check"], cwd=repo, check=True,
                           input="\n".join(where) + "\n", capture_output=True,
                           text=True).stdout.split("\n")
    wanted = [c.split()[0] for c in check
              if len(c.split()) == 3 and c.split()[1] in ("blob", "commit", "tag")]
    proc = subprocess.Popen(["git", "cat-file", "--batch"], cwd=repo,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def feed():
        try:
            for sha in wanted:
                proc.stdin.write(sha.encode() + b"\n")
        except OSError:
            pass                      # the reader gave up; it reports the error
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
    t = threading.Thread(target=feed)
    t.start()
    try:
        for _ in wanted:
            header = proc.stdout.readline().split()
            if len(header) != 3:
                raise CmfError("git cat-file --batch returned an unexpected reply")
            sha, kind, size = header
            data = proc.stdout.read(int(size))
            proc.stdout.read(1)       # the newline after each object
            if JWT_B.search(data):
                sha = sha.decode()
                hits.append(f"{sha[:12]} {where.get(sha) or kind.decode()}")
        return hits
    finally:
        if proc.poll() is None and t.is_alive():
            proc.kill()
        t.join()
        proc.stdout.close()
        proc.wait()


def build_bundle(repo, dest: Path):
    run(["git", "bundle", "create", "--quiet", str(dest), "HEAD"], repo)
    h = hashlib.sha256()
    with open(dest, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest(), dest.stat().st_size


def _submit(session, repo, name, commit, paths, login, meta=None) -> str:
    users_token = session.users_token()
    rid = str(uuid.uuid4())
    base = f"{session.users_url}/{login}/.requests/{rid}"
    with tempfile.TemporaryDirectory() as td:
        bundle = Path(td) / "repo.bundle"
        sha, size = build_bundle(repo, bundle)
        if size > MAX_BUNDLE:
            raise CmfError(f"the bundle is {size} bytes; the limit is {MAX_BUNDLE}")
        status = put_file(base + "/repo.bundle", users_token, bundle)
        if status not in (200, 201, 204):
            raise CmfError(f"uploading the bundle: HTTP {status}")
    doc = _request_doc(name, commit, sha, size, paths, meta)
    status, _ = request("PUT", base + "/request.yaml", users_token,
                        data=yaml.safe_dump(doc, sort_keys=False).encode())
    if status not in (200, 201, 204):
        raise CmfError(f"uploading the request: HTTP {status}")
    config_set(repo, pending_key(name, commit), rid)
    return rid


def _result(session, read_token, login, rid):
    url = f"{session.users_url}/{login}/.requests/{rid}/RESULT.yaml"
    status, body = request("GET", url, read_token)
    if status == 404:
        return None
    if status != 200:
        raise CmfError(f"reading the share result: HTTP {status}")
    try:
        res = yaml.safe_load(body)
    except yaml.YAMLError:
        res = None
    errs = res.get("errors") if isinstance(res, dict) else None
    if (not isinstance(res, dict)
            or (errs is not None and not (isinstance(errs, list)
                                          and all(isinstance(e, str) for e in errs)))):
        raise CmfError("unreadable share result")
    return res


def share(session, repo, name=None, paths=(), *, meta=None, uploaded=False, wait=True,
          allow_dirty=False, say=print, poll=30.0):
    """Publish HEAD. Returns RESULT.yaml as a dict, or None if not waiting.

    meta: share-request-2 keys (META_KEYS); uploaded: the caller has already
    put the data objects in the store, so skip the upload step."""
    name = name or default_name(repo)
    if not name or not NAME_RE.fullmatch(name):
        raise CmfError("pass a NAME: lower-case letters, digits, '.', '_', '-'")
    commit = head(repo)
    meta = check_meta(meta)
    paths = check_paths(name, commit, paths, meta)   # cheap checks before dvc runs
    if not allow_dirty:
        dirty = tracked_dirty(repo)
        if dirty:
            raise CmfError("uncommitted tracked data: " + ", ".join(dirty)
                           + "; commit it, or pass --allow-dirty")
    left_out = edited_code(repo)
    if left_out:
        say("Warning: a share is the committed state; these uncommitted files "
            "are not in it: " + ", ".join(left_out))
    login = session.login()
    read_token = session.read_token()
    rid = config_get(repo, pending_key(name, commit))
    if rid is None:
        hits = scan_history(repo, commit)
        if hits:
            raise CmfError("JWT-shaped strings in the history to be shared: "
                           + "; ".join(hits))
        if not uploaded:
            upload(session, head_objects(repo), read_token=read_token,
                   store_token=session.store_token(), say=say)
        say("Note: a share carries this commit's full git history, "
            "readable by every DIII-D member.")
        rid = _submit(session, repo, name, commit, paths, login, meta)
        say(f"Submitted {login}/{name} at {commit[:12]}. This usually takes a few "
            "minutes; Ctrl-C is safe, and running "
            f"`fdp share {name}` again picks this request up.")
    else:
        say(f"A share of {commit[:12]} as {name} is already pending; checking it.")
    while True:
        res = _result(session, read_token, login, rid)
        if res is not None:
            break
        if not wait:
            say("Pending.")
            return None
        time.sleep(poll)
    config_unset(repo, pending_key(name, commit))
    if res.get("status") != "ok":
        errs = res.get("errors") or ["no reason given"]
        if isinstance(res.get("share"), str) and "/" in res["share"]:
            # cmfshare 0.3.0: the version was published (permanently), then
            # something after it, such as the tag, failed.
            address = res["share"].split("/", 1)[1]
            raise CmfError(f"share {res['share']} was published, but: " + "; ".join(errs)
                           + f"; it is reachable by its version: fdp clone {address}")
        if meta and any("share-request-1" in e for e in errs):
            raise CmfError("share failed: " + "; ".join(errs) + "; " + OLD_CMFSHARE)
        raise CmfError("share failed: " + "; ".join(errs))
    address = res["share"].split("/", 1)[1]
    say(f"Shared {res['share']} ({res.get('objects')} objects, {res.get('bytes')} bytes)")
    say(f"Clone it with: fdp clone {address}")
    return res