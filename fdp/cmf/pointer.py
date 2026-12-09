""".fdp/pipelines: the server names of this repo's CMF pipelines, committed
so that pull and clone know what to fetch. One name per line, sorted. Names
are never dropped automatically (a clone whose metadata pull failed must not
erase them)."""
from __future__ import annotations

import re
from pathlib import Path

from . import cmfapi
from .repo import run

PATH = ".fdp/pipelines"
# <slug>-<12 hex>; the slug is at most 40 characters of [A-Za-z0-9_.-]
NAME = re.compile(r"[A-Za-z0-9_.-]{1,40}-[0-9a-f]{12}")


def _parse(text):
    names, bad = [], []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        (names if NAME.fullmatch(line) else bad).append(line)
    return sorted(set(names)), bad


def read_worktree(repo) -> "list[str]":
    """The valid names in the working tree's .fdp/pipelines ([] if absent)."""
    p = Path(repo) / PATH
    return _parse(p.read_text())[0] if p.is_file() else []


def read_committed(repo):
    """(names, bad lines) from HEAD's .fdp/pipelines; (None, []) if absent."""
    r = run(["git", "show", f"HEAD:{PATH}"], repo, check=False)
    if r.returncode:
        return None, []
    return _parse(r.stdout)


def refresh(repo, say) -> bool:
    """Give mlmd's pipelines identities and add their names. True if the
    file changed. No mlmd: nothing to do."""
    repo = Path(repo)
    mlmd = repo / cmfapi.MLMD
    if not mlmd.exists():
        return False
    if not cmfapi.available():
        say(f"note: {cmfapi.MLMD} found but cmflib >=0.2.0 is not installed; "
            f"{PATH} not updated")
        return False
    names = sorted(set(read_worktree(repo))
                   | {i.server_name for i in cmfapi.ensure_identities(mlmd)})
    text = "".join(n + "\n" for n in names)
    p = repo / PATH
    if p.is_file() and p.read_text() == text:
        return False
    p.parent.mkdir(exist_ok=True)
    p.write_text(text)
    return True
