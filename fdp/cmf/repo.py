"""git and dvc in the user's repo."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from . import CmfError
from .session import hide_tokens

SHARE_KEY = "fdp.share"            # <login>/<name> a clone came from
VERSION_KEY = "fdp.shareversion"   # the version it is at
JWT_B = re.compile(rb"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")


# The user's git setup that must not reach a hidden folder-share repo.
_GIT_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
             "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CEILING_DIRECTORIES",
             "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_TEMPLATE_DIR")
ISOLATED_GIT = ("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false")


def shares_root() -> Path:
    """Where the hidden folder-share repos live (one per device and name)."""
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "fdp" / "shares"


def is_hidden(cwd) -> bool:
    try:
        return Path(cwd).resolve().is_relative_to(shares_root().resolve())
    except OSError:
        return False


def git_env(cwd):
    """None (inherit everything) for a user's repo. For a hidden folder-share
    repo, os.environ without the user's git setup: no GIT_DIR and friends, no
    GIT_CONFIG*, no global or system config, and no GIT_AUTHOR_*/GIT_COMMITTER_*
    (they beat -c user.name and would put a real identity in the bundle)."""
    if not is_hidden(cwd):
        return None
    env = {k: v for k, v in os.environ.items()
           if k not in _GIT_DROP
           and not k.startswith(("GIT_CONFIG", "GIT_AUTHOR_", "GIT_COMMITTER_"))}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return env


def run(args, cwd, *, check=True):
    env = git_env(cwd)
    if env is not None and args and args[0] == "git":
        args = ["git", *ISOLATED_GIT, *args[1:]]
    try:
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, env=env)
    except FileNotFoundError:
        raise CmfError(f"`{args[0]}` is not installed or not on PATH") from None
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
        raise CmfError(f"{top} is not set up for fdp data tracking; run `fdp init` first")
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


def jwt_in_diff(repo, worktree=False, paths=()) -> "list[str]":
    """Paths whose staged changes (with worktree, also unstaged ones) add a
    JWT-shaped string, or whose names hold one; only under paths, if given. Binary diffs are not looked
    into; share's history scan still is."""
    hits = set()
    for cached in ([True, False] if worktree else [True]):
        base = ["git", "--literal-pathspecs", "diff"] + (["--cached"] if cached else [])
        limit = ["--", *paths] if paths else []
        names = subprocess.run(base + ["--name-only", "-z", *limit], cwd=repo,
                               capture_output=True, check=True).stdout.split(b"\0")
        for name in filter(None, names):
            path = name.decode("utf-8", "surrogateescape")
            if JWT_B.search(name):
                hits.add(path)
                continue
            out = subprocess.run(base + ["--no-color", "--no-ext-diff", "-U0", "--", path],
                                 cwd=repo, capture_output=True, check=True).stdout
            in_hunk = False          # a "+++" before the first @@ is a header, after it content
            for line in out.split(b"\n"):
                if line.startswith(b"diff --git "):
                    in_hunk = False
                elif line.startswith(b"@@"):
                    in_hunk = True
                elif in_hunk and line.startswith(b"+") and JWT_B.search(line):
                    hits.add(path)
                    break
    return sorted(hits)
