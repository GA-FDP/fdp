"""fdp init, add, status and commit: git + DVC, with DVC out of sight."""
from __future__ import annotations

from pathlib import Path

from .remote import ensure_read_remote
from .repo import run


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
