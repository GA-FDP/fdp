"""Run dvc with its output filtered for tokens."""
from __future__ import annotations

import subprocess
import sys

from . import CmfError
from .remote import REMOTE, ensure_read_remote
from .session import hide_tokens


def dvc_stream(args, repo) -> int:
    p = subprocess.Popen(["dvc", *args], cwd=repo, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, bufsize=1)
    with p.stdout:
        for line in p.stdout:
            sys.stdout.write(hide_tokens(line))
    return p.wait()


def pull_data(repo, session, targets=(), command=None) -> None:
    """Fetch the checked-out commit's data from the store."""
    if command is None:
        session.read_token()     # log in now: dvc's token command cannot prompt
    ensure_read_remote(repo, session, command)
    if dvc_stream(["pull", "-r", REMOTE, *targets], repo):
        raise CmfError("`dvc pull` failed; run `fdp-cli cmf pull` again to resume")
