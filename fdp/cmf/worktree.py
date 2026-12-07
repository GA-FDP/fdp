"""fdp init, add, status and commit: git + DVC, with DVC out of sight."""
from __future__ import annotations

import os
import re
from pathlib import Path

from . import CmfError
from .classify import classify, human, large_file_bytes
from .remote import ensure_read_remote
from .repo import root, run
from .session import hide_tokens


def init(cwd, session, say=print) -> Path:
    """git init and dvc init where missing, and the `fdp` read remote.
    Commits nothing: dvc init's files are left staged."""
    cwd = Path(cwd)
    r = run(["git", "rev-parse", "--show-toplevel"], cwd, check=False)
    if r.returncode:
        run(["git", "init", "-q"], cwd)
        top = cwd.resolve()
        say(f"git: initialised {top}")
    else:
        top = Path(r.stdout.strip()).resolve()
    if not (top / ".dvc").is_dir():
        run(["dvc", "init", "-q"], top)
        say("data tracking: set up (.dvc/)")
    ensure_read_remote(top, session)
    say("Next: `fdp add <data>`, `git add <code>`, then `fdp commit -m <message>`.")
    return top


_PIPELINE = re.compile(r"overlaps with an output of stage: '([^']+)'")


def _repo_rel(repo: Path, cwd, p) -> str:
    """p (relative to cwd, or absolute) as a path relative to the repo top.
    Symlinks in p itself are kept: DVC tracks the link's path."""
    full = os.path.abspath(os.path.join(os.path.realpath(cwd), p))
    rel = os.path.relpath(full, repo)
    if rel == "." or rel.startswith(".." + os.sep) or rel == "..":
        raise CmfError(f"{p} is outside the repository")
    return rel


def add(cwd, paths, say=print) -> None:
    """Track each path as data: dvc add, then git add its .dvc file and .gitignore."""
    repo = root(cwd)
    large = large_file_bytes(repo)
    for p in paths:
        rel = _repo_rel(repo, cwd, p)
        full = repo / rel
        if not os.path.lexists(full):
            raise CmfError(f"{p}: no such file or directory")
        v = classify(full, large)
        if v.kind == "code":
            say(f"Warning: {rel} looks like code ({v.reason}); as data it won't show "
                "in diffs or reviews. `git add` is usually right for it.")
        in_git = bool(run(["git", "ls-files", "--", rel], repo).stdout.strip())
        if in_git:
            run(["git", "rm", "-r", "-q", "--cached", "--", rel], repo)
        r = run(["dvc", "add", rel], repo, check=False)
        if r.returncode:
            if in_git:
                run(["git", "reset", "-q", "--", rel], repo)
            msg = (r.stderr or r.stdout).strip()
            m = _PIPELINE.search(msg)
            if m:
                raise CmfError(f"{rel} is produced by stage '{m.group(1)}'; run the "
                               "pipeline (`dvc repro`) to update it")
            raise CmfError(f"could not add {rel} as data: {hide_tokens(msg)}")
        if in_git:
            say(f"{rel} was in git; it is now data. Its earlier versions stay in git history.")
        gitignore = str(Path(rel).parent / ".gitignore")
        stage = [f"{rel}.dvc"] + ([gitignore] if (repo / gitignore).exists() else [])
        run(["git", "add", "--", *stage], repo)
        say(f"data: {rel} ({human(v.size)})")
