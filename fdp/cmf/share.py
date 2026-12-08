"""Publish HEAD as an immutable version under <users>/<login>/<name>/."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import yaml

from . import CmfError
from .http import head_info, put_file, request
from .objects import head_objects
from .repo import (JWT_B, config_get, config_set, config_unset, edited_code, git_env,
                   head, run, tracked_dirty)
from .upload import upload

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")   # request.yaml `workflow`
MAX_BUNDLE = 1 << 30                                   # cmfshare's limits
MAX_REQUEST_BYTES = 64 * 1024
MAX_PATHS = 1000

META_KEYS = ("title", "description", "upstream", "tag", "source")   # share-request-2
# Ported from cmfshare request.py (and layout.py VERSION_RE); keep in sync.
MAX_TITLE = 200
MAX_DESCRIPTION = 8192          # bytes, UTF-8
MAX_UPSTREAM = 512
SOURCES = ("folder",)
RESERVED_TAGS = {"tags"}
VERSION_SHAPE_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{7}\Z")
# https (lowercase), a plain host (no user info), optional port, printable ASCII path minus the characters " < > \ and backtick
UPSTREAM_RE = re.compile(r"^https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[\x21\x23-\x3b\x3d\x3f-\x5b\x5d-\x5f\x61-\x7e]*)?\Z")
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


# --- cmfshare request.py: _bad_char, _text_ok, _title_ok, _description_ok,
# _upstream_ok, _tag_ok (keep in sync) ---
def _bad_char(c: str) -> bool:
    """Control, surrogate, line/paragraph separator, or bidi override."""
    return (unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp")
            or "\u202a" <= c <= "\u202e" or "\u2066" <= c <= "\u2069")


def _text_ok(s: str, allowed: str = "") -> bool:
    return not any(_bad_char(c) and c not in allowed for c in s)


def _title_ok(t) -> bool:
    return (isinstance(t, str) and 0 < len(t) <= MAX_TITLE
            and t.strip() == t and _text_ok(t))


def _description_ok(d) -> bool:
    if not (isinstance(d, str) and d.strip() and _text_ok(d, "\n\t")):
        return False
    try:
        return len(d.encode("utf-8")) <= MAX_DESCRIPTION
    except UnicodeEncodeError:
        return False


def _upstream_ok(u) -> bool:
    # the scheme must be lowercase https (the regex is case-sensitive)
    if not (isinstance(u, str) and len(u) <= MAX_UPSTREAM and UPSTREAM_RE.match(u)):
        return False
    port = u.split("/", 3)[2].partition(":")[2]
    return not port or 1 <= int(port) <= 65535


def _tag_ok(t) -> bool:
    return (isinstance(t, str) and bool(NAME_RE.fullmatch(t))
            and not VERSION_SHAPE_RE.match(t) and t not in RESERVED_TAGS)
# --- end of the cmfshare port ---


def check_tag(tag: str) -> str:
    if not _tag_ok(tag):
        raise CmfError(f"bad tag {tag!r}: lower-case letters, digits, '.', '_', '-' "
                       '(at most 64), not shaped like a version, and not "tags"')
    return tag


def _surrogates(s) -> bool:
    return isinstance(s, str) and any("\ud800" <= c <= "\udfff" for c in s)


def check_meta(meta) -> dict:
    """Refuse, before anything is uploaded, what cmfshare would refuse."""
    meta = {k: v for k, v in (meta or {}).items() if v is not None}
    unknown = set(meta) - set(META_KEYS)
    if unknown:
        raise CmfError(f"unknown share metadata: {sorted(unknown)}")
    for key in ("title", "description"):
        if _surrogates(meta.get(key)):
            raise CmfError(f"the {key} is not valid UTF-8")
    for key in ("title", "description", "upstream"):
        v = meta.get(key)
        if isinstance(v, str) and JWT_B.search(v.encode("utf-8", "surrogatepass")):
            # never echo it: it may be a live token
            raise CmfError(f"the {key} contains a JWT-shaped string (a token?); remove it")
    if "title" in meta and not _title_ok(meta["title"]):
        raise CmfError(f"the title must be 1–{MAX_TITLE} characters on one line, with no "
                       "leading or trailing space and no control or bidi characters")
    if "description" in meta and not _description_ok(meta["description"]):
        raise CmfError(f"the description must be non-empty text of at most {MAX_DESCRIPTION} "
                       "bytes, with no control characters other than newline and tab, "
                       "and no bidi characters")
    if "upstream" in meta and not _upstream_ok(meta["upstream"]):
        raise CmfError("upstream must be an https:// URL with a plain ASCII host, no user "
                       f"info, and at most {MAX_UPSTREAM} characters")
    if "tag" in meta:
        check_tag(meta["tag"])
    if "source" in meta and meta["source"] not in SOURCES:
        raise CmfError(f"source must be one of {list(SOURCES)}")
    return meta


def upstream_url(repo) -> "str | None":
    """origin's URL as https with no user info, query or fragment; None if
    there is no origin, it is not reachable over https, its path has a ';'
    parameter, or cmfshare would refuse the result as an upstream."""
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
    if ";" in p.path:                  # a path parameter can carry a credential
        return None
    host = p.hostname + (f":{port}" if port is not None else "")
    out = urlunsplit(("https", host, p.path, "", ""))
    return out if _upstream_ok(out) else None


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


def shared_key(name, commit) -> str:
    """Records that commit was published as name (see read_shared);
    permanent once written."""
    return f"fdp-shared.{name}.c{commit}"


def _shared_value(share_path, tag) -> str:
    return json.dumps({"share": share_path, "tag": tag}, sort_keys=True)


def read_shared(value) -> "tuple[str, str | None]":
    """(share path users/<login>/<name>/<version>, the tag it got or None)."""
    try:
        doc = json.loads(value)
    except ValueError:
        return value, None
    if not isinstance(doc, dict):
        return value, None
    return doc.get("share"), doc.get("tag")


def _pending_value(rid, meta, sent=True, bundle=None) -> str:
    doc = {"request": rid, "meta": meta, "sent": sent}
    if bundle:
        doc["bundle"] = bundle
    return json.dumps(doc, sort_keys=True)


def _read_pending(value) -> "tuple[str, dict, bool, dict | None]":
    """(request id, metadata, sent, bundle) of a pending key. sent is False
    from before the bundle PUT until request.yaml is in; bundle is the
    sha256 and size of the bundle then sent. A missing sent (older fdp)
    means True; fdp before 0.16 stored the bare request id, no metadata."""
    try:
        doc = json.loads(value)
    except ValueError:
        return value, {}, True, None
    if not isinstance(doc, dict):
        return value, {}, True, None
    bundle = doc.get("bundle") if isinstance(doc.get("bundle"), dict) else None
    return doc.get("request"), doc.get("meta") or {}, doc.get("sent") is not False, bundle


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
    env = git_env(repo)
    check = subprocess.run(["git", "cat-file", "--batch-check"], cwd=repo, check=True, env=env,
                           input="\n".join(where) + "\n", capture_output=True,
                           text=True).stdout.split("\n")
    wanted = [c.split()[0] for c in check
              if len(c.split()) == 3 and c.split()[1] in ("blob", "commit", "tag")]
    proc = subprocess.Popen(["git", "cat-file", "--batch"], cwd=repo, env=env,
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


def _exists(url, token) -> bool:
    status, _ = request("HEAD", url, token)
    if status in (200, 404):
        return status == 200
    raise CmfError(f"checking {url.rsplit('/', 1)[-1]}: HTTP {status}")


def _submit(session, repo, name, commit, paths, login, meta=None, rid=None,
            bundle=None) -> str:
    """Send the bundle and request.yaml. The request id is ours: the pending
    key holds it (sent: false) before anything is sent, so a rerun finds this
    request instead of making another. rid and bundle: resend that request."""
    users_token = session.users_token()
    rid = rid or str(uuid.uuid4())
    key = pending_key(name, commit)
    base = f"{session.users_url}/{login}/.requests/{rid}"
    reuse = False
    if bundle:
        status, length = head_info(base + "/repo.bundle", session.read_token())
        if status == 200 and length == bundle.get("size"):
            reuse = True                                       # it arrived last time
        elif status == 200:
            # Partly sent (or of unknown length): create-only blocks replacing
            # it, and that request dir never gets a request.yaml, so cmfshare
            # ignores it. Start over under a new request id.
            rid = str(uuid.uuid4())
            base = f"{session.users_url}/{login}/.requests/{rid}"
        elif status != 404:
            raise CmfError(f"checking repo.bundle: HTTP {status}")
    if reuse:
        sha, size = bundle["sha256"], bundle["size"]
    else:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "repo.bundle"
            sha, size = build_bundle(repo, path)
            if size > MAX_BUNDLE:
                raise CmfError(f"the bundle is {size} bytes; the limit is {MAX_BUNDLE}")
            config_set(repo, key, _pending_value(rid, meta or {}, sent=False,
                                                 bundle={"sha256": sha, "size": size}))
            status = put_file(base + "/repo.bundle", users_token, path)
            # create-only: a 403 onto a bundle that is there means it arrived
            if status not in (200, 201, 204) and not (
                    status == 403 and _exists(base + "/repo.bundle", session.read_token())):
                raise CmfError(f"uploading the bundle: HTTP {status}")
    doc = _request_doc(name, commit, sha, size, paths, meta)
    status, _ = request("PUT", base + "/request.yaml", users_token,
                        data=yaml.safe_dump(doc, sort_keys=False).encode())
    if status not in (200, 201, 204):
        raise CmfError(f"uploading the request: HTTP {status}")
    config_set(repo, key, _pending_value(rid, meta or {}))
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


def _differing(a: dict, b: dict) -> "list[str]":
    return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))


def share(session, repo, name=None, paths=(), *, meta=None, meta_defaults=(),
          uploaded=False, wait=True, allow_dirty=False, say=print, poll=30.0):
    """Publish HEAD. Returns RESULT.yaml as a dict, or None if not waiting.

    meta: share-request-2 keys (META_KEYS); meta_defaults: keys of meta the
    caller filled in itself (the upstream from the git remote), not typed by
    the user, so a pending request that differs only in them is resumed with
    its own metadata; uploaded: the caller has already put the data objects
    in the store, so skip the upload step."""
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
    sent, bundle = True, None
    if rid is not None:
        rid, pending_meta, sent, bundle = _read_pending(rid)
        if (pending_meta != meta and not sent and rid is not None and not _exists(
                f"{session.users_url}/{login}/.requests/{rid}/request.yaml", read_token)):
            # Nothing reached cmfshare, so the old metadata binds nothing.
            say("Note: an earlier request for this commit never reached the origin; "
                "sending a new one.")
            config_unset(repo, pending_key(name, commit))
            rid, sent, bundle = None, True, None
        elif pending_meta != meta:
            differ = [k for k in _differing(pending_meta, meta) if k not in meta_defaults]
            if differ:
                # names only: the values may be long, or the user's own text
                raise CmfError(
                    f"a share of {name} with different metadata (different: "
                    f"{', '.join(differ)}) is still pending for {commit[:12]} (request "
                    f"{rid}); run `fdp share {name}` with the same metadata as before to "
                    "check on it, and once it has finished, share again with the new "
                    "metadata")
            if pending_meta.get("upstream") != meta.get("upstream"):
                # the caller may have announced the new upstream; say what is sent
                old = pending_meta.get("upstream")
                say(f"Note: resuming the pending request for {commit[:12]}, which records "
                    + (f"upstream {old}" if old else "no upstream") + ".")
            meta = pending_meta        # only a default differs: resume what was sent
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
    elif not sent and _result(session, read_token, login, rid) is None:
        # The last run stopped between the bundle PUT and the request.yaml
        # reply: did request.yaml arrive?
        if _exists(f"{session.users_url}/{login}/.requests/{rid}/request.yaml", read_token):
            config_set(repo, pending_key(name, commit), _pending_value(rid, meta))
            say(f"A share of {commit[:12]} as {name} is already pending; checking it.")
        else:
            say(f"The share request for {commit[:12]} did not arrive; sending it again.")
            rid = _submit(session, repo, name, commit, paths, login, meta, rid=rid,
                          bundle=bundle)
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
    published = res.get("share")
    if isinstance(published, str) and "/" in published:
        # ok, or published and then the tag failed: either way it is permanent.
        # Recorded before the pending key goes, so no interruption can lead a
        # rerun to submit this commit again.
        tag = meta.get("tag") if res.get("status") == "ok" else None
        config_set(repo, shared_key(name, commit), _shared_value(published, tag))
    config_unset(repo, pending_key(name, commit))
    if res.get("status") != "ok":
        errs = res.get("errors") or ["no reason given"]
        if isinstance(res.get("share"), str) and "/" in res["share"]:
            # cmfshare 0.3.0 TagError: the version was published (permanently),
            # then its tag failed; the reason reads "shared as <path>, but ...".
            address = res["share"].split("/", 1)[1]
            raise CmfError("; ".join(errs) + "; the share is published and permanent: "
                           f"fdp clone {address}")
        if meta and any("share-request-1" in e for e in errs):
            raise CmfError("share failed: " + "; ".join(errs) + "; " + OLD_CMFSHARE)
        raise CmfError("share failed: " + "; ".join(errs))
    address = res["share"].split("/", 1)[1]
    say(f"Shared {res['share']} ({res.get('objects')} objects, {res.get('bytes')} bytes)")
    say(f"Clone it with: fdp clone {address}")
    return res