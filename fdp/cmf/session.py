"""Device, store URLs and tokens for the cmf commands."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .. import auth
from ..devices import candidate_devices, resolve_for_capability
from . import CmfError

_JWT = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")


def hide_tokens(text: str) -> str:
    return _JWT.sub("[token hidden]", text)


class AuthTokens:
    """Tokens from fdp's 0600 cache, logging in when a terminal allows it."""

    def __init__(self, handle):
        self.handle = handle

    def _login(self, **kw):
        try:
            auth.login(self.handle, **kw)
        except auth.AuthError as exc:
            raise CmfError(str(exc)) from None

    def read(self, interactive=None) -> str:
        tok = auth.get_valid_token(self.handle)
        if tok is None and auth._auto_login_allowed(interactive):
            self._login()
            tok = auth.get_valid_token(self.handle)
        if tok is None:
            raise CmfError("no valid FDP read token; run `fdp login` "
                           "(`fdp login --write` to push or share)")
        return tok

    def write(self, path: str, interactive=None) -> str:
        tok = auth.get_write_token(self.handle, path)
        if tok is None and auth._auto_login_allowed(interactive):
            self._login(write=True)
            tok = auth.get_write_token(self.handle, path)
        if tok is None:
            raise CmfError(f"no write token covering {path}; "
                           "run `fdp login --write`")
        return tok


@dataclass(frozen=True)
class Session:
    device: str
    write_url: str
    store_path: str
    users_path: str
    tokens: object
    cmf_server: object = None

    @property
    def store_url(self) -> str:
        return self.write_url + self.store_path

    @property
    def users_url(self) -> str:
        return self.write_url + self.users_path

    def read_token(self, interactive=None) -> str:
        return self.tokens.read(interactive)

    def login(self) -> str:
        sub = auth._claims(self.read_token()).get("sub")
        if not isinstance(sub, str) or not sub:
            raise CmfError("the read token names no login")
        if not auth._LOGIN_RE.fullmatch(sub):
            raise CmfError("the read token names no valid login")
        return sub

    def store_token(self, interactive=None) -> str:
        return self.tokens.write(self.store_path + "/files", interactive)

    def users_token(self, interactive=None) -> str:
        return self.tokens.write(
            f"{self.users_path}/{self.login()}/.requests", interactive)


def open_session(device=None) -> Session:
    handle = resolve_for_capability("bearer", device)
    loc = auth.cmf_store(handle)
    if loc is None:
        msg = f"{handle.schema.name} has no CMF store"
        have = [h.schema.name for h in candidate_devices("bearer")
                if auth.cmf_store(h) is not None]
        if have:
            msg += "; devices with one: " + ", ".join(have)
        raise CmfError(msg)
    return Session(handle.schema.name, loc.write_url, loc.store_path,
                   loc.users_path, AuthTokens(handle), auth.cmf_server(handle))
