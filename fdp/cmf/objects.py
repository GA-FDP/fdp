"""The DVC objects a commit references, from its committed .dvc/dvc.lock."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import yaml

from . import CmfError
from .repo import _is_tracking_file, run


@dataclass(frozen=True)
class Obj:
    md5: str        # 32 hex, plus ".dir" for a directory manifest
    local: Path     # where it would be in the local cache (or the file itself)
    # Opens the content and returns an fd; when set, the object is read from
    # it and never by path (a folder share's open_entry).
    opener: Optional[Callable[[], int]] = field(default=None, compare=False)
    label: Optional[str] = field(default=None, compare=False)   # names it in errors

    @property
    def is_dir(self) -> bool:
        return self.md5.endswith(".dir")

    @property
    def available(self) -> bool:
        return self.opener is not None or self.local.is_file()

    @property
    def relpath(self) -> str:
        return f"files/md5/{self.md5[:2]}/{self.md5[2:]}"


def _unpushed(repo, lockname) -> set:
    """Paths dvc.yaml (beside this dvc.lock) declares cache/push: false.
    dvc.lock does not record those flags. Templated (`${`) specs are not
    resolved, so foreach/matrix stages are not covered."""
    d = lockname[: -len("dvc.lock")]
    r = run(["git", "show", f"HEAD:{d}dvc.yaml"], repo, check=False)
    if r.returncode:
        return set()
    skip = set()
    for stage in (yaml.safe_load(r.stdout) or {}).get("stages", {}).values():
        for key in ("outs", "metrics", "plots"):
            for item in (stage or {}).get(key) or []:
                if not isinstance(item, dict):
                    continue
                for path, spec in item.items():
                    if "${" in str(path) or not isinstance(spec, dict):
                        continue
                    if spec.get("cache") is False or spec.get("push") is False:
                        skip.add(path)
    return skip


def _outs(text, name, repo):
    doc = yaml.safe_load(text) or {}
    if name.endswith("dvc.lock"):
        skip = _unpushed(repo, name)
        for stage in (doc.get("stages") or {}).values():
            for out in stage.get("outs") or []:
                if out.get("path") not in skip:
                    yield out
    else:
        for out in doc.get("outs") or []:
            if out.get("cache") is not False and out.get("push") is not False:
                yield out


def head_objects(repo) -> "list[Obj]":
    """Files first, then .dir manifests (upload order). A .dir missing from
    the local cache is listed unexpanded; upload decides if that matters."""
    cache = Path(run(["dvc", "cache", "dir"], repo).stdout.strip())
    obj = lambda m: Obj(m, cache / "files" / "md5" / m[:2] / m[2:])
    # -z: names verbatim (git quotes spaces/non-ASCII otherwise)
    names = run(["git", "ls-tree", "-r", "--name-only", "-z", "HEAD"],
                repo).stdout.split("\0")
    files, dirs = {}, {}
    for name in filter(_is_tracking_file, names):
        text = run(["git", "show", f"HEAD:{name}"], repo).stdout
        for out in _outs(text, name, repo):
            m = out.get("md5")
            if not m:
                continue
            if out.get("hash") != "md5":
                raise CmfError(f"{name}: {out.get('path')} uses the DVC 2 hash "
                               "format; run `dvc cache migrate` and commit")
            o = obj(m)
            if not o.is_dir:
                files[m] = o
                continue
            dirs[m] = o
            if o.available:
                for entry in json.loads(o.local.read_text()):
                    files.setdefault(entry["md5"], obj(entry["md5"]))
    return list(files.values()) + list(dirs.values())


_MD5 = re.compile(r"[0-9a-f]{32}(\.dir)?")
_FILE_MD5 = re.compile(r"[0-9a-f]{32}")


def _bad(value) -> str:
    return repr(str(value)[:40])


def _manifest_md5s(m, data) -> list:
    """The file md5s a .dir manifest lists; CmfError if it is malformed."""
    try:
        entries = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise CmfError(f"manifest {m}: not valid JSON") from None
    if not isinstance(entries, list):
        raise CmfError(f"manifest {m}: not a list of entries")
    out = []
    for e in entries:
        v = e.get("md5") if isinstance(e, dict) else None
        if not isinstance(v, str):
            raise CmfError(f"manifest {m}: an entry without an md5")
        if not _FILE_MD5.fullmatch(v):
            raise CmfError(f"manifest {m}: bad md5 {_bad(v)}")
        out.append(v)
    return out


def objs_for_md5s(repo, md5s, fetch_dir=None) -> "list[Obj]":
    """Store objects for these md5s, files first, then .dir manifests, each
    manifest's entries included. A manifest missing from the local cache is
    read from fetch_dir(md5) -> bytes | None and checked against its md5; if
    that gives nothing it is listed unexpanded (upload decides whether that
    matters). md5s come from mlmd, so each is validated before it becomes a
    cache path: CmfError for a bad md5 or a malformed manifest."""
    for m in md5s:
        if not isinstance(m, str) or not _MD5.fullmatch(m):
            raise CmfError(f"not a DVC md5: {_bad(m)}")
    cache = Path(run(["dvc", "cache", "dir"], repo).stdout.strip())
    obj = lambda m: Obj(m, cache / "files" / "md5" / m[:2] / m[2:])
    files, dirs = {}, {}
    for m in sorted(md5s):
        o = obj(m)
        if not o.is_dir:
            files[m] = o
            continue
        dirs[m] = o
        if o.available:
            data = o.local.read_bytes()
        else:
            data = fetch_dir(m) if fetch_dir else None
            if data and hashlib.md5(data).hexdigest() != m[:32]:
                raise CmfError(f"fetched manifest {m} does not match its md5")
        if data:
            for f in _manifest_md5s(m, data):
                files.setdefault(f, obj(f))
    return list(files.values()) + list(dirs.values())
