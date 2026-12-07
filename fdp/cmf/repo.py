"""git and dvc in the user's repo."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from . import CmfError
from .session import hide_tokens

SHARE_KEY = "fdp.share"            # <login>/<name> a clone came from
VERSION_KEY = "fdp.shareversion"   # the version it is at
JWT_B = re.compile(rb"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")


def run(args, cwd, *, check=True):
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        msg = hide_tokens((r.stderr or r.stdout).strip())
        raise CmfError(f"`{hide_tokens(' '.join(args))}` failed: {msg}")
    return r


def root(cwd=".") -> Path:
    r = run(["git", "rev-parse", "--show-toplevel"], cwd, check=False)
    if r.returncode:
        raise CmfError("not inside a git repository")
    top = Path(r.stdout.strip()).resolve()
    if not (top / ".dvc").is_dir():
        raise CmfError(f"{top} is not a DVC repository; run `dvc init` first")
    return top


def head(repo) -> str:
    return run(["git", "rev-parse", "HEAD"], repo).stdout.strip()


def upstream(repo) -> "str | None":
    r = run(["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            repo, check=False)
    return r.stdout.strip() if r.returncode == 0 else None


def _is_tracking_file(path: str) -> bool:
    return path == "dvc.lock" or path.endswith("/dvc.lock") or path.endswith(".dvc")


def tracked_dirty(repo) -> "list[str]":
    """Uncommitted tracked data: outputs differing from their .dvc/dvc.lock,
    or .dvc/dvc.lock files differing from HEAD. Code edits do not count."""
    data = json.loads(run(["dvc", "data", "status", "--json"], repo).stdout or "{}")
    paths = set()
    for key in ("committed", "uncommitted"):
        val = data.get(key) or {}
        for items in (val.values() if isinstance(val, dict) else [val]):
            for item in items:
                if isinstance(item, dict):
                    paths.update(v for v in (item.get("old"), item.get("new")) if v)
                else:
                    paths.add(item)
    for _, p, orig in _porcelain(repo):
        for q in (p, orig):
            if q and _is_tracking_file(q):
                paths.add(q)
    return sorted(paths)


def _porcelain(repo):
    """(XY, path, original path or None) per `git status --porcelain -z` entry."""
    fields = run(["git", "status", "--porcelain", "-z"], repo).stdout.split("\0")
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        orig = None
        if "R" in entry[:2] or "C" in entry[:2]:
            orig = fields[i] if i < len(fields) else None
            i += 1
        yield entry[:2], entry[3:], orig


def edited_code(repo) -> "list[str]":
    """Edited tracked files and untracked files, bar the .dvc/dvc.lock
    bookkeeping (tracked_dirty's business): what a share leaves out. DVC
    outputs are git-ignored, so they appear only if not yet `dvc add`ed."""
    return sorted({p for _, p, _ in _porcelain(repo) if not _is_tracking_file(p)})


def config_get(repo, key) -> "str | None":
    r = run(["git", "config", "--local", "--get", key], repo, check=False)
    return (r.stdout.strip() or None) if r.returncode == 0 else None


def config_set(repo, key, value) -> None:
    run(["git", "config", "--local", key, value], repo)


def config_unset(repo, key) -> None:
    run(["git", "config", "--local", "--unset", key], repo, check=False)


def jwt_in_diff(repo, worktree=False) -> "list[str]":
    """Paths whose staged changes (with worktree, also unstaged ones) add a
    JWT-shaped string. Binary diffs are not looked into; share's history scan
    still is."""
    hits = set()
    cmds = [["git", "diff", "--cached"]] + ([["git", "diff"]] if worktree else [])
    for cmd in cmds:
        out = subprocess.run(cmd + ["--no-color", "--no-ext-diff", "-U0"], cwd=repo,
                             capture_output=True, check=True).stdout
        path = None
        for line in out.split(b"\n"):
            if line.startswith(b"+++ "):
                path = (line[6:].decode("utf-8", "surrogateescape")
                        if line.startswith(b"+++ b/") else None)
            elif line.startswith(b"+") and path and JWT_B.search(line):
                hits.add(path)
    return sorted(hits)
