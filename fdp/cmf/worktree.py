"""fdp init, add, status and commit: git + DVC, with DVC out of sight."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import CmfError, pointer
from .classify import SNIFF, classify, classify_content, human, large_file_bytes
from .remote import ensure_read_remote
from .repo import (SHARE_KEY, VERSION_KEY, _is_tracking_file, _porcelain, config_get,
                   jwt_in_diff, root, run, upstream)
from .session import hide_tokens


def init(cwd, session, say=print) -> Path:
    """git init and dvc init where missing, the `fdp` read remote, and
    /mlmd in .gitignore (cmflib's local state). Commits nothing: dvc init's
    files, and a .gitignore init creates, are left staged."""
    cwd = Path(cwd)
    r = run(["git", "rev-parse", "--show-toplevel"], cwd, check=False)
    if r.returncode:
        run(["git", "init", "-q"], cwd)
        top = cwd.resolve()
        say(f"git: initialised {top}")
    else:
        top = Path(r.stdout.strip()).resolve()
        if top != cwd.resolve() and not (top / ".dvc").is_dir():
            raise CmfError(
                f"{cwd.resolve()} is inside the git repository {top}, which fdp "
                f"does not track yet. To give this folder a repository of its own, "
                f"run `git init` here, then `fdp init`. To use {top}, run "
                f"`fdp init` there.")
    if not (top / ".dvc").is_dir():
        run(["dvc", "init", "-q"], top)
        say("data tracking: set up (.dvc/)")
    ensure_read_remote(top, session)
    new = not (top / ".gitignore").exists()
    if pointer.ignore_mlmd(top) and new:
        run(["git", "add", "--", ".gitignore"], top)
    say("Next: `fdp add <data>`, `git add <code>`, then `fdp commit -m <message>`.")
    return top


_PIPELINE = re.compile(r"overlaps with an output of stage: '([^']+)'")


def _repo_rel(repo: Path, cwd, p) -> str:
    """p (relative to cwd, or absolute) as a path relative to the repo top.
    Symlinks in p itself are kept: DVC tracks the link's path."""
    full = os.path.abspath(os.path.join(os.path.realpath(cwd), str(p)))
    # resolve symlinks in the parent (repos reached through a symlinked dir), not the last part
    full = os.path.join(os.path.realpath(os.path.dirname(full)), os.path.basename(full))
    rel = os.path.relpath(full, repo)
    if rel == "..":
        raise CmfError(f"{p} is outside the repository")
    if rel.startswith(".." + os.sep):
        raise CmfError(f"{p} is outside the repository")
    if rel == ".":
        raise CmfError(f"{p} is the repository itself; add the files or directories in it")
    if rel.split(os.sep)[0] in (".git", ".dvc"):
        raise CmfError(f"{p} is git's or fdp's own bookkeeping, not data")
    return rel


def add(cwd, paths, say=print) -> None:
    """Track each path as data: dvc add, then git add its .dvc file and .gitignore."""
    repo = root(cwd)
    large = large_file_bytes(repo)
    for p in paths:
        rel = _repo_rel(repo, cwd, p)
        _, out = _owning_dvc_file(repo, rel)
        if out is not None and out != rel:
            say(f"{rel} is inside the data directory {out}; recording {out} again.")
            rel = out
        full = repo / rel
        if not os.path.lexists(full):
            raise CmfError(f"{p}: no such file or directory")
        v = classify(full, large)
        if v.kind == "code":
            say(f"Warning: {rel} looks like code ({v.reason}); as data it won't show "
                "in diffs or reviews. `git add` is usually right for it.")
        in_git = bool(run(["git", "--literal-pathspecs", "ls-files", "--", rel], repo).stdout.strip())
        if in_git:
            run(["git", "--literal-pathspecs", "rm", "-r", "-q", "--cached", "--", rel], repo)
        r = run(["dvc", "add", rel], repo, check=False)
        if r.returncode:
            if in_git:
                run(["git", "--literal-pathspecs", "reset", "-q", "--", rel], repo)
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


def _pipeline_stage(repo, rel):
    """The stage of any dvc.lock in the repo that produces rel, if any."""
    locks = _z(run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                    "--", "dvc.lock", "*/dvc.lock"], repo).stdout)
    for lock in dict.fromkeys(locks):
        if not (repo / lock).is_file():
            continue
        base = Path(lock).parent
        stages = (yaml.safe_load((repo / lock).read_text()) or {}).get("stages") or {}
        for name, st in stages.items():
            for out in (st or {}).get("outs") or []:
                path = os.path.normpath(base / str(out.get("path", "")))
                if path == rel:
                    return name
    return None


def _in_git(repo, rel) -> bool:
    return run(_GIT + ["ls-files", "--error-unmatch", "--", rel], repo,
               check=False).returncode == 0


def _delete(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif os.path.lexists(path):
        path.unlink()


def rm(cwd, paths, *, cached=False, force=False, say=print) -> None:
    """Stop tracking each path as data, the inverse of add; without cached the
    file is deleted too. Staged for the next fdp commit, never committed."""
    repo = root(cwd)
    changed = {c.rstrip("/") for c in _data_status(repo).get("modified") or []}
    todo = {}
    for p in paths:                       # check every path before changing any
        rel = _repo_rel(repo, cwd, p)
        if rel.endswith(".dvc") and (repo / rel).is_file():
            rel = rel[:-4]                # fdp rm x.dvc means x
        stage = _pipeline_stage(repo, rel)
        if stage:
            raise CmfError(f"{rel} is produced by stage '{stage}'; remove the stage "
                           "from dvc.yaml instead")
        dvcfile, out = _owning_dvc_file(repo, rel)
        if dvcfile is None:
            raise CmfError(f"{rel} is in git, not data: use `git rm`" if _in_git(repo, rel)
                           else f"{rel} is not tracked as data")
        if out != rel and cached:
            raise CmfError(f"{rel} is inside the data directory {out}, which is recorded "
                           f"as one piece; `fdp rm --cached {out}` stops tracking all of it")
        if out != rel and not os.path.lexists(repo / rel):
            raise CmfError(f"{p}: no such file or directory")
        if not cached and not force:
            if out in changed:
                raise CmfError(f"{out} has changes not yet recorded; `fdp commit` them "
                               "first, or `fdp rm -f` to delete them")
            if run(["git", "cat-file", "-e", f"HEAD:{dvcfile}"], repo, check=False).returncode:
                raise CmfError(f"{out} was never committed, so nothing could bring it back; "
                               "`fdp commit` it first, or `fdp rm -f` to delete it")
        todo[rel] = (dvcfile, out)
    whole = {rel for rel, (_, out) in todo.items() if rel == out}
    unstaged_ignores = set()
    for rel in whole:
        gitignore = str(Path(rel).parent / ".gitignore")
        if run(_GIT + ["diff", "--quiet", "--", gitignore], repo, check=False).returncode:
            unstaged_ignores.add(gitignore)
    for rel, (dvcfile, out) in todo.items():
        if rel != out:
            if out not in whole:          # else removed with its directory below
                _delete(repo / rel)
                say(f"deleted {rel}; the next fdp commit records {out} without it")
            continue
        run(["dvc", "remove", dvcfile], repo)
        gitignore = str(Path(rel).parent / ".gitignore")
        stage = [dvcfile]
        if gitignore in unstaged_ignores:
            say(f"{gitignore} had other changes, so it is left unstaged; "
                f"`git add {shlex.quote(gitignore)}` when ready.")
        elif (repo / gitignore).exists() or _in_git(repo, gitignore):
            stage.append(gitignore)
        run(_GIT + ["add", "-A", "--", *stage], repo)
        if cached:
            say(f"{rel} is no longer data; it is untracked now. `git add` it to keep it in git.")
        else:
            _delete(repo / rel)
            say(f"removed: {rel}")
    say("Earlier versions stay in the store and in every share already made.")


def _data_status(repo) -> dict:
    """dvc data status's "uncommitted" part: {"modified": [...], "deleted": [...]}."""
    out = run(["dvc", "data", "status", "--json"], repo).stdout
    try:
        data = json.loads(out or "{}")
    except ValueError:
        raise CmfError(f"could not read `dvc data status` output: {hide_tokens(out[:200])}") from None
    return data.get("uncommitted") or {}


def _output_of(tracking: str) -> str:
    return tracking[:-4] if tracking.endswith(".dvc") else f"{tracking} (pipeline outputs)"


@dataclass
class Status:
    branch: "str | None"
    upstream: "str | None"
    ahead: "int | None"
    data_changed: list = field(default_factory=list)
    data_missing: list = field(default_factory=list)
    data_recorded: list = field(default_factory=list)   # re-added, not yet committed
    data_removed: list = field(default_factory=list)    # .dvc deleted: no longer data
    code_staged: list = field(default_factory=list)     # staged, nothing more to add
    code_modified: list = field(default_factory=list)
    code_deleted: list = field(default_factory=list)
    code_untracked: list = field(default_factory=list)
    probably_data: list = field(default_factory=list)   # (path, reason)
    share: "str | None" = None                           # "<login>/<name> at <version>"
    pending: list = field(default_factory=list)          # share names


def status(repo) -> Status:
    repo = Path(repo)
    large = large_file_bytes(repo)
    r = run(["git", "symbolic-ref", "--short", "-q", "HEAD"], repo, check=False)
    branch = r.stdout.strip() or None
    up = upstream(repo)
    ahead = None
    if up:
        c = run(["git", "rev-list", "--count", "@{u}..HEAD"], repo, check=False)
        ahead = int(c.stdout) if c.returncode == 0 else None
    st = Status(branch=branch, upstream=up, ahead=ahead)
    dvc = _data_status(repo)
    st.data_changed = sorted(p.rstrip("/") for p in dvc.get("modified") or [])
    st.data_missing = sorted(p.rstrip("/") for p in dvc.get("deleted") or [])
    for xy, path, _ in _porcelain(repo):
        if path.startswith(".dvc/") or path == ".dvcignore":
            continue                  # dvc init's own files
        if _is_tracking_file(path):
            (st.data_removed if "D" in xy else st.data_recorded).append(_output_of(path))
        elif xy == "??":
            v = classify(repo / path.rstrip("/"), large)
            if v.kind == "data":
                st.probably_data.append((path, v.reason))
            else:
                st.code_untracked.append(path)
        elif xy[1] == "D":
            st.code_deleted.append(path)
        elif xy[1] == " ":
            st.code_staged.append(path)
        else:
            st.code_modified.append(path)
    origin = config_get(repo, SHARE_KEY)
    if origin:
        st.share = f"{origin} at {config_get(repo, VERSION_KEY) or '?'}"
    r = run(["git", "config", "--local", "--name-only", "--get-regexp", r"^fdp-pending\."],
            repo, check=False)
    # keys are fdp-pending.<name>.c<commit>; a share name may contain dots
    st.pending = sorted({".".join(line.split(".")[1:-1]) for line in r.stdout.split() if line})
    return st


def _branch_line(st: Status) -> str:
    head = f"On branch {st.branch}" if st.branch else "Not on a branch"
    if st.upstream is None:
        return f"{head}; no upstream (fdp push uploads data only)"
    if st.ahead:
        s = "s" if st.ahead != 1 else ""
        return f"{head}; {st.ahead} commit{s} ahead of {st.upstream} (fdp push)"
    return f"{head}; up to date with {st.upstream}"


def render(st: Status, short: bool = False) -> str:
    if short:
        rows = ([f"DM {p}" for p in st.data_changed] + [f"D! {p}" for p in st.data_missing]
                + [f"DA {p}" for p in st.data_recorded] + [f"DD {p}" for p in st.data_removed]
                + [f"M  {p}" for p in st.code_staged] + [f" M {p}" for p in st.code_modified]
                + [f" D {p}" for p in st.code_deleted]
                + [f"?? {p}" for p in st.code_untracked]
                + [f"D? {p}" for p, _ in st.probably_data])
        return "\n".join(rows)
    out = [_branch_line(st), ""]
    q = shlex.quote
    if st.data_changed or st.data_missing or st.data_recorded or st.data_removed:
        out.append("Data:")
        out += [f"  changed:   {p}    fdp commit, or fdp add {q(p)}" for p in st.data_changed]
        out += [f"  missing:   {p}    fdp pull" for p in st.data_missing]
        out += [f"  recorded:  {p}    (in the next fdp commit)" for p in st.data_recorded]
        out += [f"  removed:   {p}    (no longer data after the next fdp commit)"
                for p in st.data_removed]
    if st.code_staged or st.code_modified or st.code_deleted or st.code_untracked:
        out.append("Code:")
        out += [f"  staged:    {p}" for p in st.code_staged]
        out += [f"  modified:  {p}    git add {q(p)}" for p in st.code_modified]
        out += [f"  deleted:   {p}    git rm {q(p)}" for p in st.code_deleted]
        out += [f"  untracked: {p}" for p in st.code_untracked]
    if st.probably_data:
        out.append("Probably data, not added:")
        out += [f"  {p} ({why})    fdp add {q(p.rstrip('/'))}" for p, why in st.probably_data]
    if len(out) == 2:
        out.append("Nothing to commit.")
    if st.share or st.pending:
        out.append("")
    if st.share:
        out.append(f"Cloned from share {st.share}")
    out += [f"Share pending: {n} (fdp share {n} checks it)" for n in st.pending]
    return "\n".join(out)


def _z(out: str) -> "list[str]":
    return [p for p in out.split("\0") if p]


_GIT = ["git", "--literal-pathspecs"]
_CHANGED = ["--name-only", "--no-renames", "--diff-filter=AM", "-z"]   # a rename counts as added


def _going_into_git(repo, all_, pathspec) -> "list[tuple[str, str]]":
    """(file, where its content comes from: "index" or "worktree") for each file
    this git commit would take, bar DVC's bookkeeping."""
    where = {}
    if pathspec:                          # git commit --only: worktree content of these paths
        has_head = run(_GIT + ["rev-parse", "-q", "--verify", "HEAD"], repo,
                       check=False).returncode == 0
        cmd = (["diff", "HEAD", *_CHANGED] if has_head else ["ls-files", "-z"])
        where = {n: "worktree" for n in _z(run(_GIT + cmd + ["--", *pathspec], repo).stdout)}
    else:
        where = {n: "index" for n in _z(run(_GIT + ["diff", "--cached", *_CHANGED], repo).stdout)}
        if all_:                          # -a stages the worktree copy over the index one
            where.update((n, "worktree") for n in _z(run(_GIT + ["diff", *_CHANGED], repo).stdout))
    return sorted((n, w) for n, w in where.items()
                  if (w == "index" or (repo / n).is_file())
                  and not _is_tracking_file(n) and not n.endswith(".gitignore"))


def _index_verdict(repo, name, large):
    """classify the staged copy of name (what git will commit), not the file on disk."""
    entry = run(_GIT + ["ls-files", "-s", "-z", "--", name], repo).stdout.split("\0")[0]
    if not entry or entry.startswith(("120000", "160000")):   # symlink, submodule
        return None
    sha = entry.split()[1]
    size = int(run(["git", "cat-file", "-s", sha], repo).stdout)

    def head():
        proc = subprocess.Popen(["git", "cat-file", "blob", sha], cwd=repo,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            return proc.stdout.read(SNIFF)
        finally:
            proc.kill()
            proc.wait()
    return classify_content(name, size, head, large)


def _owning_dvc_file(repo, rel):
    """(the .dvc file, its output) for rel or the data directory holding it."""
    parts = Path(rel).parts
    for i in range(len(parts), 0, -1):
        out = str(Path(*parts[:i]))
        if (repo / f"{out}.dvc").is_file():
            return f"{out}.dvc", out
    return None, None


def _mlmd_ignore_uncommitted(repo) -> bool:
    """The working .gitignore ignores mlmd and HEAD's does not (pointer.refresh
    or fdp init just added it)."""
    ignores = lambda text: any(l.rstrip("\r") in pointer._IGNORED  # noqa: E731
                               for l in text.split("\n"))
    p = repo / ".gitignore"
    if not p.is_file() or not ignores(p.read_bytes().decode("utf-8", "surrogateescape")):
        return False
    head = run(["git", "show", "HEAD:.gitignore"], repo, check=False)
    return head.returncode != 0 or not ignores(head.stdout)


def commit(cwd, message, *, all_=False, paths=(), allow_in_git=False, say=print) -> None:
    """git commit, plus your data: changed tracked data is re-recorded and
    staged first. Never -a unless asked."""
    repo = root(cwd)
    large = large_file_bytes(repo)
    # The repo's pipelines, so that pull and clone know what metadata to
    # fetch. First: giving a pipeline an identity writes to mlmd, which the
    # data step below then re-records if mlmd is tracked. It stays before the
    # offender and JWT checks because they need `changed`, which must be read
    # after it; a refused commit leaves only idempotent .fdp/pipelines and
    # .gitignore edits behind.
    pointer.refresh(repo, say)
    # dvc lists a changed directory output as "dir/"
    changed = sorted(c.rstrip("/") for c in _data_status(repo).get("modified") or [])
    pathspec = []
    if paths:
        outs = set()
        for rel in (_repo_rel(repo, cwd, p) for p in paths):
            dvcfile, out = _owning_dvc_file(repo, rel)
            if dvcfile:
                pathspec.append(dvcfile)
                outs.add(out)
            elif rel in changed:              # a pipeline output
                pathspec.append("dvc.lock")
                outs.add(rel)
            elif run(_GIT + ["ls-files", "--error-unmatch", "--", rel], repo,
                     check=False).returncode == 0:
                pathspec.append(rel)
            else:
                raise CmfError(f"{rel} is neither in git nor data: `git add` or "
                               "`fdp add` it first")
        pathspec = list(dict.fromkeys(pathspec))
        changed = [c for c in changed if c in outs]
    offenders = []
    for name, where in _going_into_git(repo, all_, pathspec):
        v = (_index_verdict(repo, name, large) if where == "index"
             else classify(repo / name, large))
        if v is not None and v.kind == "data":
            offenders.append(f"{name} ({v.reason})")
    if offenders and not allow_in_git:
        first = offenders[0].split(" (")[0]
        if first == pointer.IGNORE.lstrip("/"):
            raise CmfError(f"{first} is staged for git, but it is CMF's local state: "
                           "it belongs in neither git nor the store. Run "
                           f"`git rm --cached {first}` and commit again.")
        raise CmfError(", ".join(offenders) + " would go into git history, and into every "
                       "share of this repo, permanently. Track it as data with "
                       f"`fdp add {first}`, or put it in git anyway with --allow-in-git.")
    hits = jwt_in_diff(repo, worktree=all_ or bool(pathspec), paths=pathspec)
    if hits:
        raise CmfError("JWT-shaped strings (tokens?) in " + ", ".join(hits)
                       + "; remove them before committing")
    if changed:
        run(["dvc", "commit", "-f", "-q", *changed], repo)
        say("data: re-recorded " + ", ".join(changed))
    for path in (pointer.PATH, ".gitignore"):
        if path == ".gitignore" and not _mlmd_ignore_uncommitted(repo):
            continue
        if (repo / path).is_file() and run(
                ["git", "status", "--porcelain", "--", path], repo).stdout.strip():
            run(["git", "add", "--", path], repo)
            if pathspec:
                pathspec.append(path)
    tracking = sorted({p for xy, p, _ in _porcelain(repo)
                       if _is_tracking_file(p) and (xy[1] != " " or xy == "??")})
    if pathspec:
        tracking = [t for t in tracking if t in pathspec]
    if tracking:
        run(["git", "--literal-pathspecs", "add", "--", *tracking], repo)
    args = ["git", "--literal-pathspecs", "commit", "-m", message] + (["-a"] if all_ else [])
    if pathspec:
        args += ["--", *pathspec]
    r = run(args, repo, check=False)
    text = (r.stdout + r.stderr).strip()
    if r.returncode:
        raise CmfError(hide_tokens(text) or "`git commit` failed")
    say(text)
