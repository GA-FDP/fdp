"""The DVC objects a commit references, from its committed .dvc/dvc.lock."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import CmfError
from .repo import _is_tracking_file, run


@dataclass(frozen=True)
class Obj:
    md5: str        # 32 hex, plus ".dir" for a directory manifest
    local: Path     # where it would be in the local cache

    @property
    def is_dir(self) -> bool:
        return self.md5.endswith(".dir")

    @property
    def available(self) -> bool:
        return self.local.is_file()

    @property
    def relpath(self) -> str:
        return f"files/md5/{self.md5[:2]}/{self.md5[2:]}"


def _outs(text, name):
    doc = yaml.safe_load(text) or {}
    if name.endswith("dvc.lock"):
        for stage in (doc.get("stages") or {}).values():
            yield from stage.get("outs") or []
    else:
        yield from doc.get("outs") or []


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
        for out in _outs(text, name):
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
