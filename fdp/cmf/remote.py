"""The `fdp` DVC remote for reads: WebDAV with a token command, no secret."""
from __future__ import annotations

import shlex
import sys

from . import CmfError
from .repo import run

REMOTE = "fdp"


def dav_url(session) -> str:
    url = session.store_url
    for http, dav in (("https://", "webdavs://"), ("http://", "webdav://")):
        if url.startswith(http):
            return dav + url[len(http):]
    raise CmfError(f"unsupported store URL {url}")


def token_command(session) -> str:
    # .dvc/config.local is machine-local and refreshed by every fdp command, and
    # this works whether or not any fdp console script is installed or on PATH.
    # -I: dvc runs it with cwd = the repo, and a repo (clone, share) must not
    # shadow fdp via cwd on sys.path; it also ignores PYTHON* and the user site.
    return (f"{shlex.quote(sys.executable)} -I -m fdp "
            f"--device {shlex.quote(session.device)} token")


def ensure_read_remote(repo, session, command=None) -> None:
    """Add or refresh `fdp` in .dvc/config.local, and make it the local
    default when no default is set at any level (cmflib's Cmf() needs one,
    and records artifact URLs from it). Never changes a default the user set,
    another remote, or the committed .dvc/config. The default goes to
    .dvc/config.local, which outranks .dvc/config, so a default the repo
    commits later is hidden in this clone until
    `dvc remote default --local --unset`."""
    url = dav_url(session)
    cur = run(["dvc", "config", "--local", f"remote.{REMOTE}.url"], repo,
              check=False).stdout.strip()
    if cur != url:
        run(["dvc", "remote", "add", "--local", "--force", REMOTE, url], repo)
    run(["dvc", "remote", "modify", "--local", REMOTE, "bearer_token_command",
         command or token_command(session)], repo)
    d = run(["dvc", "remote", "default"], repo, check=False)
    if d.returncode or not d.stdout.strip():
        run(["dvc", "remote", "default", "--local", REMOTE], repo)
