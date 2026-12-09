""".fdp/pipelines: the server names of this repo's CMF pipelines, committed
so that pull and clone know what to fetch. One name per line, sorted. Names
are never dropped automatically (a clone whose metadata pull failed must not
erase them).

The file is machine-written: refresh rewrites it, and comments are not kept.
Blank lines and lines starting with "#" are skipped when reading."""
from __future__ import annotations

import re
from pathlib import Path

from . import cmfapi
from .repo import run
from .session import hide_tokens

PATH = ".fdp/pipelines"
NO_CMFLIB = "cmflib with metadata push/pull (ga-fdp cmflib 0.2.0 or later) not found"
MAX_NAME = 256
IGNORE = "/" + cmfapi.MLMD          # mlmd is local state: never in git, never data
_IGNORED = {IGNORE, cmfapi.MLMD}     # spellings that already ignore it at the root
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def valid_name(name: str) -> bool:
    """A server name as fdp accepts it: `<label>-<12 hex>` for pipelines with
    an identity, or a stock pipeline's bare label, which may be any text.
    Names travel in JSON bodies, never URLs, so this only keeps the file
    line-oriented and unambiguous."""
    return (0 < len(name) <= MAX_NAME and name == name.strip()
            and not name.startswith("#") and not _CONTROL.search(name))


def _parse(text):
    names, bad = [], []
    for line in text.split("\n"):
        line = line.removesuffix("\r")
        if not line.strip() or line.startswith("#"):
            continue
        (names if valid_name(line) else bad).append(line)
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


def ignore_mlmd(repo) -> bool:
    """Append /mlmd to the repo's root .gitignore unless a line already
    ignores it. Keeps the existing content; adds the missing final newline
    first. True if the file changed."""
    p = Path(repo) / ".gitignore"
    # bytes, not read_text: universal newlines would turn CRLF into LF
    text = p.read_bytes().decode("utf-8", "surrogateescape") if p.is_file() else ""
    if any(line.rstrip("\r") in _IGNORED for line in text.split("\n")):
        return False
    eol = "\r\n" if "\n" in text and text.split("\n")[0].endswith("\r") else "\n"
    if text and not text.endswith("\n"):
        text += eol
    p.write_bytes((text + IGNORE + eol).encode("utf-8", "surrogateescape"))
    return True


def refresh(repo, say) -> bool:
    """Give mlmd's pipelines identities and add their names. True if the
    file changed. No mlmd: nothing to do. With an mlmd, also make sure the
    repo's .gitignore ignores it (repos made before fdp init did that)."""
    repo = Path(repo)
    mlmd = repo / cmfapi.MLMD
    if not mlmd.exists():
        return False
    ignore_mlmd(repo)
    if not cmfapi.available():
        say(f"note: {cmfapi.MLMD} found but {NO_CMFLIB}; {PATH} not updated")
        return False
    try:
        ids = cmfapi.ensure_identities(mlmd)
    except Exception as exc:    # sqlite, cmflib: fdp commit must still finish
        first = (str(exc).splitlines() or [type(exc).__name__])[0]
        say(f"note: could not read pipelines from {cmfapi.MLMD} ({hide_tokens(first)}); "
            f"{PATH} not updated")
        return False
    found = {i.server_name for i in ids}
    for n in sorted(n for n in found if not valid_name(n)):
        say(f"note: pipeline {n!r} has a name {PATH} cannot hold; it is not listed")
    names = sorted(set(read_worktree(repo)) | {n for n in found if valid_name(n)})
    text = "".join(n + "\n" for n in names)
    p = repo / PATH
    if p.is_file() and p.read_text() == text:
        return False
    p.parent.mkdir(exist_ok=True)
    p.write_text(text)
    return True
