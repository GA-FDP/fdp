"""CMF metadata with push, pull and clone: one line per pipeline.

push_all sends every pipeline in the repo's mlmd to the device's cmf-server,
after making sure the store holds every artifact the pipeline names. pull_all
fetches the pipelines HEAD's .fdp/pipelines lists. Both print one line per
pipeline through say() and return True when nothing failed; the caller turns
False into a nonzero exit. Every message built from an exception goes through
hide_tokens() and a _Hider that also blanks the exact tokens this run holds
(an opaque token is not JWT-shaped, so hide_tokens alone would miss it).
Tokens are never printed."""
from __future__ import annotations

import os
from pathlib import Path

from . import CmfError, cmfapi, cmfauth, mlmdread, pointer
from .http import request
from .objects import objs_for_md5s
from .repo import run, upstream
from .session import hide_tokens
from .upload import missing, upload


HIDDEN = "[token hidden]"


class _Hider:
    """hide_tokens() plus the exact tokens known to this run: the server
    token (and CMF_SERVER_TOKEN, which cmflib may have read), the FDP read
    token and the store write token."""

    def __init__(self):
        self.secrets = set()
        self.add(os.environ.get("CMF_SERVER_TOKEN"))

    def add(self, token):
        if isinstance(token, str) and token.strip():
            self.secrets.add(token.strip())
        return token

    def __call__(self, text) -> str:
        text = hide_tokens(str(text))
        for s in sorted(self.secrets, key=len, reverse=True):
            text = text.replace(s, HIDDEN)
        return text


def _first(exc, hide) -> str:
    """The first line of an exception's text, tokens hidden. cmflib's
    MsgFailure keeps its text in .msg_str (str() is empty)."""
    text = str(getattr(exc, "msg_str", None) or exc).strip()
    text = text.splitlines()[0].strip() if text else type(exc).__name__
    return hide(text)


def _auth_classes(sa):
    return tuple(c for c in (getattr(sa, "AuthRequired", None),
                             getattr(sa, "AuthDenied", None)) if c)


def _unavailable(sa):
    return getattr(sa, "ServerUnavailable", None) or ()


def _why(exc, loc, sa, hide) -> str:
    """The reason line for an exception from a token request or a transfer."""
    if isinstance(exc, cmfauth.NeedLogin):
        return hide(str(exc))
    if isinstance(exc, _unavailable(sa)):
        return f"cannot reach the cmf-server at {loc.url}"
    if isinstance(exc, _auth_classes(sa)):
        return f"{_first(exc, hide).rstrip('.')}. " + cmfauth.how_to_login(
            loc.url, getattr(loc, "device_client_id", None))
    return _first(exc, hide)


def _skip(session, repo, say, need_mlmd) -> bool:
    """Print one 'skipped' line and return True, or return False to go ahead."""
    if session.cmf_server is None:
        say(f"Metadata: skipped (no cmf-server for {session.device})")
        return True
    if need_mlmd and not (Path(repo) / cmfapi.MLMD).exists():
        say(f"Metadata: skipped (no {cmfapi.MLMD} at the repo root)")
        return True
    if not cmfapi.available():
        say(f"Metadata: skipped ({pointer.NO_CMFLIB})")
        return True
    return False


def _token(session, say, hide):
    """(token, None) or (None, reason). The token may be None: a server
    without auth wants none."""
    loc = session.cmf_server
    sa = cmfapi.server_auth()
    try:
        cfg = sa.fetch_auth_config(loc.url)
        return hide.add(cmfauth.server_token(loc, cfg, say=say)), None
    except Exception as exc:
        return None, _why(exc, loc, sa, hide)


def _fetch_dir(session, read_token):
    def fetch(md5):
        st, body = request("GET", f"{session.store_url}/files/md5/{md5[:2]}/{md5[2:]}",
                           read_token)
        return body if st == 200 else None
    return fetch


def _unpushed(repo, shas):
    """A warning about recorded commits readers cannot fetch, or None."""
    if not shas:
        return None
    if upstream(repo) is None:
        return "no upstream: readers can fetch the data, not the code"
    off = [c for c in sorted(shas) if run(
        ["git", "merge-base", "--is-ancestor", c, "@{u}"], repo,
        check=False).returncode]
    return (f"{len(off)} recorded commit(s) not on the upstream, e.g. {off[0][:12]}; "
            "readers can fetch the data, not that code" if off else None)


def _prepare(repo, session, mlmd, ident, read, store_token, say) -> bool:
    """Make the store hold every artifact the pipeline names. False (and a
    line saying why) holds the pipeline back."""
    objs = objs_for_md5s(repo, mlmdread.artifact_md5s(mlmd, ident.label),
                         _fetch_dir(session, read))
    todo = missing(session, objs, read)
    lost = sorted(o.md5 for o in todo if not o.available)
    if lost:
        say(f"  {ident.label}: held back; in neither the store nor the local DVC "
            "cache: " + ", ".join(lost))
        return False
    if todo:
        n = upload(session, todo, read_token=read, store_token=store_token(),
                   say=lambda m: None)
        say(f"  {ident.label}: uploaded {n} object(s) its records name to the store")
    return True


_PUSHED = {"success": "sent", "exists": "already there"}


def push_all(repo, session, *, say=print) -> bool:
    """Send every pipeline in repo/mlmd to session.cmf_server. True when all
    went (or the metadata step was skipped)."""
    repo = Path(repo)
    hide = _Hider()
    if _skip(session, repo, say, need_mlmd=True):
        return True
    loc = session.cmf_server
    mlmd = repo / cmfapi.MLMD
    say(f"Metadata: {loc.url}")
    try:
        ids = cmfapi.ensure_identities(mlmd)
    except Exception as exc:          # sqlite, cmflib
        say(f"  not sent: could not read the pipelines in {cmfapi.MLMD}: "
            f"{_first(exc, hide)}")
        return False
    if not ids:
        say(f"  no pipelines in {cmfapi.MLMD}")
        return True
    try:
        read = hide.add(session.read_token())
    except CmfError as exc:
        say(f"  not sent: {_first(exc, hide)}")
        return False
    store = []

    def store_token():
        if not store:
            store.append(hide.add(session.store_token()))
        return store[0]

    listed = set(pointer.read_committed(repo)[0] or [])
    ready, ok = [], True
    for i in ids:
        try:
            if not _prepare(repo, session, mlmd, i, read, store_token, say):
                ok = False
                continue
            note = _unpushed(repo, mlmdread.commits(mlmd, i.label))
        except Exception as exc:      # CmfError, network, a bad manifest
            say(f"  {i.label}: held back: {_first(exc, hide)}")
            ok = False
            continue
        if note:
            say(f"  {i.label}: warning: {note}")
        if i.server_name not in listed:
            say(f"  {i.label}: warning: not in {pointer.PATH}; `fdp commit` records it "
                "so that clones fetch it")
        ready.append(i)
    if not ready:
        return ok
    token, why = _token(session, say, hide)
    if why:
        for i in ready:
            say(f"  {i.label}: not sent: {why}")
        return False
    sa = cmfapi.server_auth()
    down = None
    for i in ready:
        if down:
            say(f"  {i.label}: not sent: {down}")
            ok = False
            continue
        try:
            st = cmfapi.push(repo, loc.url, i.label, token)
        except Exception as exc:
            why = _why(exc, loc, sa, hide)
            if isinstance(exc, _unavailable(sa)):
                down = why
            say(f"  {i.label}: not sent: {why}")
            ok = False
            continue
        if st == "needs_pull":
            say(f"  {i.label}: not sent: the server has newer records for it; "
                "run `fdp pull`, then `fdp push`")
            ok = False
        elif st in _PUSHED:
            say(f"  {i.label} ({i.server_name}): {_PUSHED[st]}")
        else:
            say(f"  {i.label}: not sent: unexpected status {hide(str(st))!r}")
            ok = False
    return ok


_PULLED = {"pulled": "pulled", "up_to_date": "up to date",
           "not_found": "note: not on the server yet (committed, but its metadata "
                        "was never pushed)"}


def pull_all(repo, session, *, say=print) -> bool:
    """Fetch the pipelines HEAD's .fdp/pipelines lists into repo/mlmd. True
    unless one failed ("not on the server yet" is not a failure)."""
    repo = Path(repo)
    hide = _Hider()
    if session.cmf_server is None:
        say(f"Metadata: skipped (no cmf-server for {session.device})")
        return True
    names, bad = pointer.read_committed(repo)
    if names is None:
        say(f"Metadata: skipped (no {pointer.PATH} in this commit)")
        return True
    if not cmfapi.available():
        say(f"Metadata: skipped ({pointer.NO_CMFLIB})")
        return True
    loc = session.cmf_server
    say(f"Metadata: {loc.url}")
    for b in bad:
        say(f"  ignoring an invalid line in {pointer.PATH}: {hide(repr(b))}")
    if not names:
        say(f"  no pipelines listed in {pointer.PATH}")
        return True
    token, why = _token(session, say, hide)
    if why:
        for n in names:
            say(f"  {n}: not pulled: {why}")
        return False
    sa = cmfapi.server_auth()
    ok, down = True, None
    for n in names:
        if down:
            say(f"  {n}: failed: {down}")
            ok = False
            continue
        try:
            st = cmfapi.pull(repo, loc.url, n, token)
        except Exception as exc:
            why = _why(exc, loc, sa, hide)
            if isinstance(exc, _unavailable(sa)):
                down = why
            say(f"  {n}: failed: {why}")
            ok = False
            continue
        if st in _PULLED:
            say(f"  {n}: {_PULLED[st]}")
        else:
            say(f"  {n}: failed: unexpected status {hide(str(st))!r}")
            ok = False
    return ok
