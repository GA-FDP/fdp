"""The data verbs: fdp push/pull/clone/share/shares (and the hidden fdp cmf …)."""
from __future__ import annotations

import argparse
import functools
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from .. import auth
from ..devices import resolve_for_capability
from . import CmfError
from . import folder
from . import index
from . import metadata
from .dvcrun import pull_data
from .http import get_file
from .objects import head_objects
from .remote import ensure_read_remote, token_command
from .repo import (SHARE_KEY, VERSION_KEY, config_get, config_set, root,
                   run, tracked_dirty, upstream)
from .session import open_session
from .share import _title_ok, check_meta, share, upstream_url
from .upload import upload
from . import worktree

_ADDR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[a-z0-9][a-z0-9._-]{0,63}(/[^/\s]+)?$")


def is_share_address(source: str) -> bool:
    return bool(_ADDR.match(source)) and ":" not in source and not os.path.exists(source)


def _cli(fn):
    """The argparse entry point: user-facing failures exit, handlers stay raw."""
    @functools.wraps(fn)
    def wrapper(args):
        try:
            return fn(args)
        except CmfError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        except KeyboardInterrupt:
            print("\nInterrupted; running the same command again resumes.",
                  file=sys.stderr)
            sys.exit(130)
    return wrapper


def _pull(repo, s, targets=()):
    s.read_token()
    pull_data(repo, s, targets, command=token_command(s))


def _no_metadata_given(args) -> bool:
    """True, after the one skip line, when --no-metadata was given."""
    if getattr(args, "no_metadata", False):
        print("Metadata: skipped (--no-metadata)")
        return True
    return False


def do_push(args, cwd="."):
    repo = root(cwd)
    dirty = tracked_dirty(repo)
    if dirty:
        print(f"Warning: {', '.join(dirty)} changed since your last commit; this push "
              "sends the committed version. Run `fdp commit` first to send the new one.",
              file=sys.stderr)
    s = open_session(args.device)
    upload(s, head_objects(repo), read_token=s.read_token(), store_token=s.store_token())
    ensure_read_remote(repo, s, token_command(s))
    if upstream(repo) is None:
        print("No upstream branch: data uploaded; nothing to git push.")
    elif subprocess.run(["git", "push"], cwd=repo).returncode:
        raise CmfError("Data is in the store, but `git push` failed. Pull, merge, "
                       "then run `fdp push` again.")
    if _no_metadata_given(args):
        return
    if not metadata.push_all(repo, s):
        raise CmfError("The data is in the store, but some metadata was not sent "
                       "(see above). Run `fdp push` again to retry it.")


_SHA = re.compile(r"[0-9a-f]{40}")
_SHOWN_COMMIT = re.compile(r"[0-9a-f]{7,64}")


def _share_commit(meta, login, name, version) -> str:
    """The commit SHARE.yaml names, checked before it reaches git."""
    commit = meta.get("commit") if isinstance(meta, dict) else None
    if not isinstance(commit, str) or not _SHA.fullmatch(commit):
        raise CmfError(f"share {login}/{name}/{version} has an invalid commit")
    return commit


def _fetch_version(repo, s, token, login, name, version):
    meta = index.share_yaml(s, token, login, name, version)
    commit = _share_commit(meta, login, name, version)
    with tempfile.TemporaryDirectory() as td:
        bundle = Path(td) / "repo.bundle"
        get_file(index.share_url(s, login, name, version) + "/repo.bundle", token, bundle)
        run(["git", "fetch", "--quiet", str(bundle), "HEAD"], repo)
    if run(["git", "merge", "--ff-only", "--quiet", commit], repo,
           check=False).returncode:
        raise CmfError(f"cannot fast-forward to {login}/{name}/{version}: your "
                       "history has diverged. Commit or stash your changes, then "
                       f"`git merge {commit[:12]}` yourself.")
    config_set(repo, VERSION_KEY, version)


def do_pull(args, cwd="."):
    repo = root(cwd)
    s = open_session(args.device)
    dirty = tracked_dirty(repo)
    if dirty:
        raise CmfError("uncommitted tracked data: " + ", ".join(dirty)
                       + "; commit or discard it first")
    origin = config_get(repo, SHARE_KEY)
    if origin:
        token = s.read_token()
        login, name, version = index.resolve(s, token, origin)
        if version != config_get(repo, VERSION_KEY):
            _fetch_version(repo, s, token, login, name, version)
    elif upstream(repo):
        if subprocess.run(["git", "pull", "--ff-only"], cwd=repo).returncode:
            raise CmfError("`git pull --ff-only` failed: your branch and its upstream "
                           "have diverged. Run `git pull` or `git pull --rebase` "
                           "yourself, then `fdp pull`.")
    _pull(repo, s, args.targets)
    if not _no_metadata_given(args) and not metadata.pull_all(repo, s):
        raise CmfError("The data is pulled, but some metadata was not (see above). "
                       "Run `fdp pull` again to retry it.")


def do_clone(args, cwd="."):
    s = open_session(args.device)
    if is_share_address(args.source):
        token = s.read_token()
        login, name, version = index.resolve(s, token, args.source)
        meta = index.share_yaml(s, token, login, name, version)
        commit = _share_commit(meta, login, name, version)
        dest = Path(cwd) / (args.dir or name)
        if dest.exists():
            raise CmfError(f"{dest} already exists")
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td) / "repo.bundle"
            get_file(index.share_url(s, login, name, version) + "/repo.bundle",
                     token, bundle)
            run(["git", "clone", "--quiet", "--no-checkout", str(bundle), str(dest)], cwd)
        run(["git", "remote", "remove", "origin"], dest)
        run(["git", "switch", "--quiet", "-C", "fdp-share", commit], dest)
        config_set(dest, SHARE_KEY, f"{login}/{name}")
        config_set(dest, VERSION_KEY, version)
    else:
        name = args.dir or re.sub(r"\.git$", "", args.source.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1])
        dest = Path(cwd) / name
        if subprocess.run(["git", "clone", args.source, str(dest)], cwd=cwd).returncode:
            raise CmfError(f"`git clone {args.source}` failed")
    repo = root(dest)
    if args.no_pull:
        ensure_read_remote(repo, s, token_command(s))
    else:
        _pull(repo, s)       # sets up the remote itself
        if not _no_metadata_given(args) and not metadata.pull_all(repo, s):
            print(f"Cloned into {dest}")
            raise CmfError("Cloned with its data, but some metadata was not pulled "
                           "(see above). Run `fdp pull` in the clone to retry it.")
    print(f"Cloned into {dest}")


def do_share(args, cwd="."):
    if args.source is not None:
        if not args.source or args.name is None or not args.title:
            raise CmfError("fdp share NAME --from DIR --title TITLE: NAME, DIR and "
                           "--title are required")
        if args.path or args.allow_dirty or args.no_upstream:
            raise CmfError("--path, --allow-dirty and --no-upstream are for sharing a "
                           "repo, not --from")
        # publish checks the metadata and prints its own progress and notes
        folder.publish(open_session(args.device), Path(args.source), args.name,
                       title=args.title, description=args.description, tag=args.tag,
                       wait=not args.no_wait)
        return
    repo = root(cwd)
    meta = {"title": args.title, "description": args.description, "tag": args.tag,
            "upstream": None if args.no_upstream else upstream_url(repo)}
    check_meta(meta)                   # a refusal comes before the notice below
    if meta["upstream"]:
        print(f"Recording upstream {meta['upstream']} (--no-upstream to leave it out)")
    share(open_session(args.device), repo, args.name, args.path, meta=meta,
          meta_defaults={"upstream"} if meta["upstream"] else set(),
          wait=not args.no_wait, allow_dirty=args.allow_dirty)


def _size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def do_list(args, cwd="."):
    s = open_session(args.device)
    token = s.read_token()
    logins = (index.children(s.users_url, token) if args.all
              else [args.login or s.login()])
    shown = 0
    for login in logins:
        for name in index.children(f"{s.users_url}/{login}", token):
            vs = index.versions(s, token, login, name)
            if not vs:
                continue
            try:
                meta = index.share_yaml(s, token, login, name, vs[-1])
            except CmfError:
                continue
            size = sum(o.get("size", 0) for o in meta.get("outputs") or [])
            n = len(vs)
            title = meta.get("title")
            # another user's SHARE.yaml reaches this terminal: only a commit
            # that is hex, and a title cmfshare would accept (one line, no
            # control characters)
            commit = meta.get("commit")
            if not (isinstance(commit, str) and _SHOWN_COMMIT.fullmatch(commit)):
                commit = "?"
            print(f"{login}/{name}  {vs[-1]}  {commit[:12]}  "
                  f"{_size(size)}  {n} version{'s' if n != 1 else ''}"
                  + (f"  {title}" if _title_ok(title) else ""))
            shown += 1
    if not shown:
        print("No shares.")


def do_token(args):
    try:
        handle = resolve_for_capability("bearer", args.device)
    except (ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    tok = auth.get_valid_token(handle)
    if not tok:
        print("no valid FDP read token; run `fdp login`", file=sys.stderr)
        sys.exit(1)
    print(tok)


def _no_metadata(v):
    v.add_argument("--no-metadata", action="store_true",
                   help="Leave the CMF metadata out (cmf-server)")


def _args_push(v):
    _no_metadata(v)


def _args_pull(v):
    v.add_argument("targets", nargs="*", help="Only these outputs")
    _no_metadata(v)


def _args_clone(v):
    v.add_argument("source", help="git URL, or <login>/<name>[/<version or tag>]")
    v.add_argument("dir", nargs="?", default=None)
    v.add_argument("--no-pull", action="store_true",
                   help="Code only (no data, no metadata)")
    _no_metadata(v)


def _args_share(v):
    v.add_argument("name", nargs="?", default=None)
    v.add_argument("--from", dest="source", metavar="DIR", default=None,
                   help="Share this folder (no repo needed); needs NAME and --title")
    v.add_argument("--title", default=None, help="One-line title, recorded in the share")
    v.add_argument("--description", default=None,
                   help="What it is; with --from, defaults to the folder's README.md")
    v.add_argument("--tag", default=None,
                   help="An immutable name for this version, e.g. paper-v1")
    v.add_argument("--path", action="append", default=[],
                   help="Share only outputs under this prefix (repeatable)")
    v.add_argument("--no-wait", action="store_true")
    v.add_argument("--allow-dirty", action="store_true")
    v.add_argument("--no-upstream", action="store_true",
                   help="Do not record the repo's https origin URL")


def _args_shares(v):
    v.add_argument("login", nargs="?", default=None)
    v.add_argument("--all", action="store_true")


def do_init(args, cwd="."):
    worktree.init(cwd, open_session(args.device))


def do_add(args, cwd="."):
    worktree.add(cwd, args.paths)


def do_rm(args, cwd="."):
    worktree.rm(cwd, args.paths, cached=args.cached, force=args.force)


def do_status(args, cwd="."):
    print(worktree.render(worktree.status(root(cwd)), short=args.short))


def do_commit(args, cwd="."):
    worktree.commit(cwd, args.message, all_=args.all, paths=args.paths,
                    allow_in_git=args.allow_in_git)


def _args_add(v):
    v.add_argument("paths", nargs="+", help="Files or directories to track as data")


def _args_rm(v):
    v.add_argument("paths", nargs="+", help="Data files or directories")
    v.add_argument("--cached", action="store_true",
                   help="Stop tracking as data but keep the file")
    v.add_argument("-f", "--force", action="store_true",
                   help="Delete even if it has changes not yet recorded")


def _args_status(v):
    v.add_argument("--short", "-s", action="store_true", help="One line per path")


def _args_commit(v):
    v.add_argument("-m", "--message", required=True)
    v.add_argument("-a", "--all", action="store_true",
                   help="Also commit modified tracked code (as git commit -a)")
    v.add_argument("--allow-in-git", action="store_true",
                   help="Commit files that look like data into git anyway")
    v.add_argument("paths", nargs="*", help="Commit only these paths")


# (name, handler, help, add-arguments). Registered at the top level and,
# hidden, under `fdp cmf` (the P4 spelling).
VERBS = [
    ("init", do_init, "Set up git and data tracking here", None),
    ("add", do_add, "Track files or directories as data", _args_add),
    ("rm", do_rm, "Stop tracking data; deletes it unless --cached", _args_rm),
    ("status", do_status, "Code and data changes, and what to run next", _args_status),
    ("commit", do_commit, "git commit, plus your data", _args_commit),
    ("push", do_push, "Upload this repo's data, git push, then its CMF metadata", _args_push),
    ("pull", do_pull, "git pull (or the share's newest version), then data and CMF metadata", _args_pull),
    ("clone", do_clone, "Clone a git URL or a share, with its data", _args_clone),
    ("share", do_share, "Publish this commit, or a folder (--from), as an immutable version", _args_share),
    ("shares", do_list, "List shares (yours by default)", _args_shares),
    ("token", do_token, "Print the read token (used by DVC)", None),
]
HIDDEN = {"token", "cmf"}


def _add_verb(subparsers, add_device_arg, name, func, help, configure):
    v = subparsers.add_parser(name, help=help)
    add_device_arg(v)
    v.set_defaults(func=func if func is do_token else _cli(func), needs_env=False)
    if configure is not None:
        configure(v)
    return v


def _hide(subparsers, names) -> None:
    # Relies on argparse internals (_choices_actions, metavar); test_cmf_and_token_are_hidden guards it.
    # argparse prints help=SUPPRESS literally for a subcommand: drop its help
    # entry instead, and rebuild the usage's {a,b,...} from what is left, which
    # hides it from -h but keeps it runnable.
    subparsers._choices_actions[:] = [a for a in subparsers._choices_actions
                                      if a.dest not in names]
    subparsers.metavar = "{" + ",".join(a.dest for a in subparsers._choices_actions) + "}"


def register(sub, add_device_arg) -> None:
    for name, func, help, configure in VERBS:
        _add_verb(sub, add_device_arg, name, func, help, configure)
    # Repos set up by the P4 client run `fdp cmf token` from .dvc/config.local.
    p = sub.add_parser("cmf", help="Old spelling of the data verbs")
    verbs = p.add_subparsers(dest="cmf_command", required=True)
    for name, func, help, configure in VERBS + [("list", do_list, "List shares", _args_shares)]:
        _add_verb(verbs, add_device_arg, name, func, help, configure)
    _hide(sub, HIDDEN)
