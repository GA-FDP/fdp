# Copyright 2024 General Atomics
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Bearer-credential (SciToken) lifecycle for FDP.

Owns the entire token story behind four public functions
(get_valid_token / ensure_token / login / logout) so that environment.py
and cli.py never shell out to `pelican` or touch the credential cache
directly. Tokens are minted via the `pelican` client's GitHub-OAuth flow
and cached per-device as bare JWTs under ~/.fdp/cache/: the read token in
`<device>.token`, create tokens in `<device>.write-<area>.token`.
"""

import base64
import json
import os
import re
import select
import shutil
import subprocess
import sys
import time
import warnings
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse


def _claims(token) -> dict:
    """A JWT's payload as a dict, or {} if it is not a decodable JWT.
    No signature verification."""
    try:
        payload_b64 = token.split(".")[1]
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except (IndexError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def decode_exp(token: str) -> "int | None":
    """Return a JWT's 'exp' claim (unix seconds), or None if the token is
    not a decodable JWT or carries no exp. No signature verification."""
    exp = _claims(token).get("exp")
    try:
        return int(exp) if exp is not None else None
    except (TypeError, ValueError):
        return None


def create_prefixes(token) -> "list[str]":
    """The namespace paths a token's `storage.create:` scopes name."""
    scope = _claims(token).get("scope", "")
    if not isinstance(scope, str):
        return []
    return [s.split(":", 1)[1] for s in scope.split()
            if s.startswith("storage.create:")]


def _covers(prefix: str, path: str) -> bool:
    prefix = prefix.rstrip("/") or "/"
    return prefix == "/" or path == prefix or path.startswith(prefix + "/")


CACHE_MARGIN_SEC = 300


def bearer_env(handle) -> "str | None":
    """The env-var name for this device's bearer auth, or None if the
    device declares no bearer_token locator."""
    for loc in handle.schema.locators:
        a = getattr(loc, "auth", None)
        if a is not None and getattr(a, "kind", None) == "bearer_token":
            return a.env or "BEARER_TOKEN"
    return None


def _is_unexpired(token: str, margin: int = CACHE_MARGIN_SEC) -> bool:
    """True if the token decodes to a JWT whose exp is at least `margin` seconds in the future."""
    exp = decode_exp(token)
    return exp is not None and exp >= time.time() + margin


def _is_expired_jwt(token: str) -> bool:
    """True iff `token` decodes to a JWT that is not currently usable (expired
    or within the refresh margin). Opaque / non-JWT tokens (no decodable exp)
    return False, so they are still trusted verbatim."""
    return decode_exp(token) is not None and not _is_unexpired(token)


def _cache_path(handle) -> Path:
    return Path.home() / ".fdp" / "cache" / f"{handle.schema.name}.token"


#: One cache file per write template: the issuer grants one per token.
_WRITE_AREAS = ("store", "users")

#: GitHub logins: what the issuer's /users/$USER template substitutes.
_LOGIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")  # use fullmatch

#: FDP_WRITE_TOKEN overrides the write caches, as BEARER_TOKEN does reads.
WRITE_TOKEN_ENV = "FDP_WRITE_TOKEN"


def _write_cache_path(handle, area: str) -> Path:
    return (Path.home() / ".fdp" / "cache"
            / f"{handle.schema.name}.write-{area}.token")


def cmf_store(handle):
    """The device's cmf_store locator, or None."""
    for loc in handle.schema.locators:
        if getattr(loc, "kind", None) == "cmf_store":
            return loc
    return None


def cmf_server(handle):
    """The device's cmf_server locator, or None (no metadata for this device)."""
    for loc in handle.schema.locators:
        if getattr(loc, "kind", None) == "cmf_server":
            return loc
    return None


def _read_token_file(path) -> "str | None":
    try:
        tok = Path(path).read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None
    return tok or None


def stored_token(handle) -> "str | None":
    """The device's usable stored token: its `fdp login` cache, then
    ~/.fdp/token. Never reads the environment."""
    if bearer_env(handle) is None:
        return None
    cached = _read_token_file(_cache_path(handle))
    if cached and _is_unexpired(cached):
        return cached
    legacy_path = Path.home() / ".fdp" / "token"
    legacy = _read_token_file(legacy_path)
    if legacy:
        if _is_unexpired(legacy):
            return legacy
        warnings.warn(
            f"{legacy_path} exists but is expired or not a valid JWT; "
            "run `fdp login` to refresh.")
    return None


def get_valid_token(handle, explicit=None) -> "str | None":
    """First usable token by precedence, or None. Never interactive.

    explicit and $BEARER_TOKEN are trusted verbatim; file sources are
    only used when they decode to an unexpired JWT.

    An empty or None `explicit` is treated as 'no override'.
    """
    env_var = bearer_env(handle)
    if env_var is None:
        return None
    if explicit:
        return explicit
    env_tok = os.environ.get(env_var)
    if env_tok:
        # Trust an env-provided token verbatim UNLESS it decodes to an expired
        # JWT: a stale exported BEARER_TOKEN otherwise silently shadows a fresh
        # `fdp login` and yields a confusing 401 downstream.
        if _is_expired_jwt(env_tok):
            warnings.warn(
                f"${env_var} is set but its token is expired; ignoring it and "
                f"falling back to the cached/refreshed token. Unset {env_var} "
                "or run `fdp login` to use a fresh token.")
        else:
            return env_tok
    return stored_token(handle)


class AuthError(Exception):
    """Token acquisition failed (pelican missing, flow aborted, etc.)."""


class WriteAccessDenied(AuthError):
    """The issuer would not grant a create token for a prefix."""


@dataclass
class CachedToken:
    """In-memory result of login() for the CLI summary. NOT the on-disk
    format -- the cache file holds the bare JWT."""
    device: str
    scope: str
    exp: "int | None"
    scopes: "tuple[str, ...]" = ()


def _token_from_json(text: str) -> "str | None":
    """If *text* is a JSON dict carrying access_token/token, or a bare JSON
    string, return that token; otherwise None."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if isinstance(data, dict):
        for key in ("access_token", "token"):
            v = data.get(key)
            if isinstance(v, str) and v:
                return v
    elif isinstance(data, str) and data:
        return data
    return None


def _extract_token(stdout: str) -> "str | None":
    """Pull the raw JWT out of pelican's output.

    Handles pure --json output (the whole stream is one JSON dict), and also
    the interleaved stream produced when pelican runs under a PTY: WARNING
    lines and the device-approval URL precede the token, which is printed
    last. We therefore scan bottom-up, accepting either a per-line JSON dict
    or a bare JWT (three dot-separated, space-free segments)."""
    text = stdout.strip()
    if not text:
        return None
    tok = _token_from_json(text)
    if tok:
        return tok
    for line in reversed(text.splitlines()):
        tok = _token_in_line(line)
        if tok:
            return tok
    return None


def _token_in_line(line: str) -> "str | None":
    """The token a single output line carries, if it is a JSON token line or
    a bare JWT (three dot-separated, space-free segments)."""
    line = line.strip()
    if not line:
        return None
    tok = _token_from_json(line)
    if tok:
        return tok
    if _BARE_JWT_RE.fullmatch(line):
        return line
    return None


# A bare JWT is three base64url segments (header.payload.signature). Matching
# on "two dots and no spaces" alone also swallowed URLs such as pelican's
# device-approval link (https://fdp-d3d-origin.nationalresearchplatform.org:8000/...).
_BARE_JWT_RE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")


_JWT_RE = re.compile(rb"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
_MAYBE_TOKEN_START = re.compile(rb"^\s*(\{|[A-Za-z0-9_.-]+$)")


class _TokenFilter:
    """Filters pelican's terminal output before it is shown to the user.

    The output ends with the token itself, which must never reach the
    terminal (or a log capturing it). Whole lines carrying a token are
    dropped and any JWT inside another line is replaced. An unfinished line
    -- a prompt waiting for input -- is shown once output pauses, unless it
    could still turn out to be a token line.
    """

    def __init__(self):
        self._pending = b""

    def feed(self, data: bytes) -> bytes:
        self._pending += data
        out = []
        while b"\n" in self._pending:
            line, self._pending = self._pending.split(b"\n", 1)
            line += b"\n"
            if not _token_in_line(line.decode("utf-8", errors="replace")):
                out.append(_JWT_RE.sub(b"[token hidden]", line))
        return b"".join(out)

    def idle(self) -> bytes:
        if (not self._pending or b"eyJ" in self._pending
                or _MAYBE_TOKEN_START.match(self._pending)):
            return b""
        return self.finish()

    def finish(self) -> bytes:
        rest, self._pending = self._pending, b""
        if _token_in_line(rest.decode("utf-8", errors="replace")):
            return b""
        return _JWT_RE.sub(b"[token hidden]", rest)


@dataclass
class _PtyResult:
    """Exit status and combined terminal output of a PTY-hosted subprocess."""
    returncode: int
    output: str


def _run_in_pty(cmd) -> "_PtyResult":
    """Run *cmd* with stdin/stdout/stderr attached to a pseudo-terminal.

    pelican gates *interactive* token acquisition on its **stdout** being a
    TTY: once the cached refresh token expires it must re-consent via the
    device-code/browser flow, and it refuses to start that flow when stdout
    is a pipe. Capturing stdout with an ordinary pipe (the obvious approach)
    therefore makes re-consent impossible. So we give pelican a real terminal
    on all three fds. The child's combined output is captured, so the JWT can
    be parsed once the flow completes, and streamed to our stderr through
    _TokenFilter, so the user sees the approval URL and any prompt live but
    never the token. When our own stdin is a TTY it is forwarded to the
    child so the user can answer a prompt; our terminal's echo is off
    meanwhile, because only the child's terminal knows when input is a
    password. Silent renewal (valid refresh token) simply prints the token
    and returns the same way -- no terminal interaction needed.
    """
    import pty  # POSIX-only; the whole FDP stack is Linux.

    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen(
            cmd, stdin=slave, stdout=slave, stderr=slave, close_fds=True)
    except OSError:
        os.close(master)
        os.close(slave)
        raise
    os.close(slave)

    try:
        err_fd = sys.stderr.fileno()
    except (OSError, ValueError, AttributeError):
        err_fd = None
    try:
        stdin_fd = sys.stdin.fileno()
        watch_stdin = sys.stdin.isatty()
    except (OSError, ValueError, AttributeError):
        stdin_fd, watch_stdin = None, False

    def show(data):
        if data and err_fd is not None:
            try:
                os.write(err_fd, data)
            except OSError:
                pass

    saved_tty = _quiet_terminal(stdin_fd) if watch_stdin else None
    shown = _TokenFilter()
    chunks = []
    try:
        while True:
            watch = [master] + ([stdin_fd] if watch_stdin else [])
            try:
                ready, _, _ = select.select(watch, [], [], 0.2)
            except (OSError, ValueError):
                break
            if not ready:
                show(shown.idle())
            if master in ready:
                try:
                    data = os.read(master, 4096)
                except OSError:  # slave closed -> EIO on Linux
                    data = b""
                if not data:
                    break
                chunks.append(data)
                show(shown.feed(data))
            if watch_stdin and stdin_fd in ready:
                try:
                    fwd = os.read(stdin_fd, 4096)
                except OSError:
                    fwd = b""
                if fwd:
                    try:
                        os.write(master, fwd)
                    except OSError:
                        pass
    finally:
        os.close(master)
        if saved_tty is not None:
            _restore_terminal(stdin_fd, saved_tty)
    show(shown.finish())
    proc.wait()
    return _PtyResult(
        returncode=proc.returncode,
        output=b"".join(chunks).decode("utf-8", errors="replace"))


def _quiet_terminal(fd):
    """Stop *fd*'s terminal echoing and line-buffering what the user types,
    so each keystroke goes straight to the child's terminal, which echoes it
    or not. Signals stay on: Ctrl-C still interrupts. Returns the settings
    to restore, or None if they could not be changed."""
    import termios
    try:
        saved = termios.tcgetattr(fd)
        quiet = termios.tcgetattr(fd)
        quiet[3] &= ~(termios.ECHO | termios.ECHONL | termios.ICANON)
        quiet[6][termios.VMIN] = 1
        quiet[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, quiet)
    except termios.error:
        return None
    return saved


def _restore_terminal(fd, saved) -> None:
    import termios
    try:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    except termios.error:
        pass


def _run_pelican(cmd) -> "_PtyResult":
    try:
        return _run_in_pty(cmd)
    except OSError as exc:
        raise AuthError(f"failed to invoke pelican: {exc}")


# The OAuth error code an issuer returns for a client id it has no record of.
# pelican keeps reusing the registration it stored and never recovers, so a
# reset or replaced issuer leaves every earlier user unable to log in.
_UNKNOWN_CLIENT = '"invalid_client"'

# pelican's message when the issuer's token does not cover the requested
# path: no template grants it (e.g. a user outside the template's group).
_NOT_GRANTED = "acquired token not valid for"


def _client_prefix(pelican_root: str) -> str:
    return urlparse(pelican_root).path.rstrip("/")


def _drop_client_registration(pelican: str, pelican_root: str) -> None:
    """Forget pelican's stored OAuth client for this device's namespace, and
    nothing else: the same credential file holds other devices' logins."""
    prefix = _client_prefix(pelican_root)
    cmd = [pelican, "credentials", "prefix", "delete", prefix]
    if _run_pelican(cmd).returncode != 0:
        raise AuthError(
            "could not remove the stored login; run "
            f"`pelican credentials prefix delete {prefix}` and retry")


def _pelican_get_token(pelican_root: str, *, write: bool = False,
                       fresh: bool = False, path: str = "") -> str:
    """Run the pelican OAuth flow and return the raw JWT.

    pelican returns its stored token until that token's own expiry, with no
    way to ask for a newer one. `fresh` drops the stored login first, which
    costs a consent but is the only route to a full-lifetime token.

    pelican is run under a pseudo-terminal (see _run_in_pty) so its
    stdout-is-a-TTY gate is satisfied and a fresh interactive consent can
    proceed when the cached refresh token has expired -- the case where
    piping stdout would make `fdp login` fail with "must be run in a
    terminal".

    `path` is namespace-relative: the token is requested for
    `pelican_root + path`, while the stored login is still named by
    `pelican_root`.
    """
    pelican = shutil.which("pelican")
    if pelican is None:
        raise AuthError("pelican client not found in environment")
    scope = "write" if write else "read"
    url = pelican_root.rstrip("/") + path if path else pelican_root
    cmd = [pelican, "credentials", "token", "get", scope, url, "--json"]
    if fresh:
        _drop_client_registration(pelican, pelican_root)
    result = _run_pelican(cmd)
    if result.returncode != 0 and _UNKNOWN_CLIENT in result.output:
        sys.stderr.write(
            "fdp: the issuer no longer recognises the stored login for "
            f"{_client_prefix(pelican_root)}; registering again.\n")
        _drop_client_registration(pelican, pelican_root)
        result = _run_pelican(cmd)
    if write and result.returncode != 0 and _NOT_GRANTED in result.output:
        raise WriteAccessDenied(f"the issuer granted no token for {url}")
    if result.returncode != 0:
        raise AuthError(
            f"pelican token request failed (exit {result.returncode})")
    token = _extract_token(result.output)
    if not token:
        raise AuthError("could not parse a token from pelican output")
    return token


def _write_token_file(path: Path, token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(path.name + ".tmp")
    # Create with 0o600 from the start so the token is never briefly
    # world-readable under a permissive umask. O_TRUNC overwrites any
    # stale tmp from a crashed run; the explicit chmod fixes the mode of
    # such a pre-existing file (O_CREAT won't change an existing file's mode).
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _write_cache(handle, token: str) -> None:
    _write_token_file(_cache_path(handle), token)


def login(handle, *, write: bool = False,
          fresh: bool = False) -> "CachedToken | None":
    """Get the read token via pelican and cache it; with write=True also get
    one create token per cmf_store prefix. Returns None when the device
    declares no bearer auth (a no-op the CLI reports friendlily)."""
    env_var = bearer_env(handle)
    if env_var is None:
        return None
    name = handle.schema.name
    pelican_root = handle.schema.pelican_root
    if not pelican_root:
        raise AuthError(
            f"device '{name}' has no pelican_root; cannot mint a token")
    store = cmf_store(handle)
    if write and store is None:
        raise AuthError(f"device '{name}' has no CMF store; "
                        "there is nothing to write to")
    token = _pelican_get_token(pelican_root, fresh=fresh)
    _write_cache(handle, token)
    if not write:
        return CachedToken(device=name, scope="read", exp=decode_exp(token))
    return _login_write(handle, store, pelican_root, token)


def _login_write(handle, store, pelican_root: str,
                 read_token: str) -> CachedToken:
    login_name = _claims(read_token).get("sub")
    if not isinstance(login_name, str) or not _LOGIN_RE.fullmatch(login_name):
        raise AuthError("the read token carries no usable login (its 'sub' "
                        "claim), so your /users area cannot be named")
    # A failed or partial --write must not leave a token from an earlier
    # login behind (for example another user's /users area).
    for area in _WRITE_AREAS:
        try:
            _write_cache_path(handle, area).unlink()
        except FileNotFoundError:
            pass
    targets = {"store": store.store_path,
               "users": f"{store.users_path}/{login_name}"}
    # The summary reports when the first of the three tokens expires.
    scopes, exps = [], [decode_exp(read_token)]
    for area, prefix in targets.items():
        try:
            tok = _pelican_get_token(pelican_root, write=True,
                                     path=f"{prefix}/.fdp-login")
        except WriteAccessDenied:
            raise WriteAccessDenied(
                f"no write access to {prefix} on {handle.schema.name}: "
                "create tokens are for DIII-D members") from None
        granted = create_prefixes(tok)
        if not any(_covers(p, prefix) for p in granted):
            raise WriteAccessDenied(
                f"the issuer granted no create scope covering {prefix}")
        _write_token_file(_write_cache_path(handle, area), tok)
        scopes += [f"storage.create:{p}" for p in granted]
        exps.append(decode_exp(tok))
    known = [e for e in exps if e is not None]
    return CachedToken(device=handle.schema.name, scope="write",
                       exp=min(known) if known else None,
                       scopes=tuple(scopes))


def get_write_token(handle, path: str, explicit=None) -> "str | None":
    """A create token whose scope covers namespace `path`, or None. Never
    interactive, and never a read token: BEARER_TOKEN and ~/.fdp/token
    are not consulted. A relative path, or one with a '.' or '..'
    segment, is covered by no token."""
    if not path.startswith("/") or set(path.split("/")) & {"..", "."}:
        return None
    if explicit:
        return explicit
    env_tok = os.environ.get(WRITE_TOKEN_ENV)
    if env_tok and not _is_expired_jwt(env_tok):
        return env_tok
    for area in _WRITE_AREAS:
        tok = _read_token_file(_write_cache_path(handle, area))
        if tok and _is_unexpired(tok) and any(
                _covers(p, path) for p in create_prefixes(tok)):
            return tok
    return None


def logout(handle) -> bool:
    """Delete the device's cached read and write tokens. Returns whether
    any file was removed."""
    removed = False
    paths = [_cache_path(handle)] + [
        _write_cache_path(handle, a) for a in _WRITE_AREAS]
    for path in paths:
        try:
            path.unlink()
            removed = True
        except FileNotFoundError:
            pass
    return removed


def format_remaining(seconds) -> str:
    """A duration as a person would say it: '2 h 38 min', '3 d 4 h'."""
    seconds = int(seconds)
    if seconds <= 0:
        return "expired"
    if seconds < 60:
        return "less than a minute"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes} min"
    return f"{hours // 24} d {hours % 24} h"


DEFAULT_MIN_TOKEN_HOURS = 4.0


def _min_token_seconds() -> float:
    raw = os.environ.get("FDP_MIN_TOKEN_HOURS")
    try:
        hours = float(raw) if raw else DEFAULT_MIN_TOKEN_HOURS
    except ValueError:
        hours = DEFAULT_MIN_TOKEN_HOURS
    return hours * 3600


def warn_if_expiring(handle, token) -> None:
    """Warn when work is about to start on a token with little time left.

    A process holds the token it started with and nothing renews it mid-run,
    so the failure would otherwise arrive hours later as a 401.
    $FDP_MIN_TOKEN_HOURS sets the threshold (default 4); 0 turns this off.
    """
    exp = decode_exp(token)
    if exp is None:
        return
    left = exp - time.time()
    if left >= _min_token_seconds():
        return
    name = handle.schema.name
    message = (f"The bearer token for '{name}' expires in "
               f"{format_remaining(left)}; anything still running then "
               "loses access.")
    # Only the login cache is ours to renew: $BEARER_TOKEN and an explicit
    # token take precedence over it, so a new login would not replace them.
    if token == _read_token_file(_cache_path(handle)):
        message += (f" `fdp login --fresh --device {name}` issues a "
                    "full-lifetime token.")
    warnings.warn(message)


def _auto_login_allowed(interactive) -> bool:
    if os.environ.get("FDP_NO_AUTO_LOGIN"):
        return False
    if interactive is None:
        interactive = sys.stdin.isatty() and sys.stderr.isatty()
    return bool(interactive)


def ensure_token(handle, explicit=None, *, interactive=None) -> "str | None":
    """get_valid_token(); if nothing usable and auto-login is allowed +
    possible, run login() and re-resolve. Warns and returns None when it
    cannot acquire. interactive=None auto-detects via TTY; callers may
    force True/False (e.g. `fdp env` passes False)."""
    tok = get_valid_token(handle, explicit)
    if tok is not None:
        return tok
    if bearer_env(handle) is None:
        return None
    if not _auto_login_allowed(interactive):
        if not os.environ.get("FDP_NO_AUTO_LOGIN"):
            warnings.warn("No valid BEARER_TOKEN found; run `fdp login`.")
        return None
    try:
        login(handle)
    except AuthError as exc:
        warnings.warn(f"Automatic login failed: {exc}. Run `fdp login`.")
        return None
    return get_valid_token(handle, explicit)
