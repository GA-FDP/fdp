"""A bearer token for the device's cmf-server.

Order: CMF_SERVER_TOKEN, then CMF_SERVER_TOKEN_FILE; the login cache shared
with `cmf server login` (if valid for 30 s more); then, only with a terminal,
a login: the device grant when the catalog names a public client (the issuer
must be https), else the password grant through the cmf-server, only when its
URL is https or loopback. Otherwise NeedLogin, saying how to log in.

Passwords are read with getpass and passed to cmflib as arguments; only the
username is remembered (~/.fdp/cmf-server-users.json, 0600). The token
response goes to cmflib's 0600 login cache and nowhere else."""
from __future__ import annotations

import getpass
import ipaddress
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from .. import auth
from . import cmfapi
from .session import hide_tokens

USERS = Path(".fdp") / "cmf-server-users.json"


class NeedLogin(Exception):
    """No token, and no safe way to get one here."""


def _is_https(url) -> bool:
    """url is https with a host (parsed, not a string prefix)."""
    try:
        p = urlsplit(url or "")
        return p.scheme == "https" and bool(p.hostname)
    except ValueError:
        return False


def _norm_host(host) -> str:
    return (host or "").strip("[]").lower().rstrip(".")


def _secure_for_password(url) -> bool:
    """A password may go to url: https, or http to a loopback host.

    Refuses anything a parser could read two ways: userinfo, backslashes,
    whitespace or control characters, and URLs where urllib3 (what requests
    connects to) and urlsplit disagree about the host."""
    if not url or "\\" in url or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7f
                                     for c in url):
        return False
    try:
        u = urlsplit(url)
        host = u.hostname
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or "@" in u.netloc or not host:
        return False
    try:
        from urllib3.util import parse_url
        connect_host = parse_url(url).host
    except Exception:        # urllib3 missing, or LocationParseError
        return False
    host = _norm_host(host)
    if _norm_host(connect_host) != host:
        return False
    if u.scheme == "https":
        return True
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _users_file() -> Path:
    return Path.home() / USERS


def _read_users() -> dict:
    try:
        d = json.loads(_users_file().read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _remembered(url):
    user = _read_users().get(url)
    return user if isinstance(user, str) and user else None


def _remember(url, user):
    """Remember the username for url (never the password): atomic, 0600, in
    a 0700 ~/.fdp. Raises OSError."""
    d = _read_users()
    d[url] = user
    f = _users_file()
    f.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(f.parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=f.parent, prefix=".cmf-server-users-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(d, fh)
        os.replace(tmp, f)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def _ask(prompt):
    return input(prompt).strip()


def how_to_login(url, client_id=None):
    """fdp's advice for logging in to the cmf-server at url."""
    login = f"cmf server login --cmf-server-url {url}"
    if client_id:
        login += f" --client-id {client_id}"
    return (f"Log in with `{login}`, or set CMF_SERVER_TOKEN_FILE to a file "
            "holding a token (CMF_SERVER_TOKEN for the token itself).")


def _msg(exc) -> str:
    """An exception's text without tokens. cmflib's MsgFailure keeps its text
    in .msg_str (str() is empty)."""
    text = str(getattr(exc, "msg_str", None) or exc).strip()
    text = text.splitlines()[0] if text else type(exc).__name__
    if text.startswith("ERROR: "):
        text = text[len("ERROR: "):]
    return hide_tokens(text).rstrip(".")


def server_token(loc, config, *, say, interactive=None):
    """Token for the cmf-server loc.url, or None when it wants none.

    config: the server's /api/v1/auth/config (fetch_auth_config), {} for a
    server without the endpoint. say: prints one line to the user.
    interactive: None detects a terminal; False never prompts.
    Raises NeedLogin (never chained to the cmflib error it replaces);
    cmflib's AuthRequired (LoginFailed: wrong password), AuthDenied and
    ServerUnavailable come through from the login itself."""
    url = loc.url
    if config.get("mode", "off") in (None, "off"):
        return None
    sa = cmfapi.server_auth()
    msg_failure = getattr(sa, "MsgFailure", None) or ()
    cid = getattr(loc, "device_client_id", None)
    # Each NeedLogin below is raised outside its except block, so no
    # unredacted cmflib exception is kept as __context__.
    tok = failed = None
    try:
        tok = sa.token_from_env() or sa.load_cached(url, min_valid_s=30)
    except msg_failure as exc:         # an unreadable or malformed token file
        failed = _msg(exc)
    if failed:
        raise NeedLogin(f"{failed}. {how_to_login(url, cid)}")
    if tok:
        return tok
    if not auth._auto_login_allowed(interactive):
        raise NeedLogin(f"the cmf-server at {url} needs a login and there is no "
                        f"terminal to ask. {how_to_login(url, cid)}")
    user = None
    if cid:
        resp = _device(sa, url, config, cid, say, msg_failure)
    elif _secure_for_password(url):
        user = _remembered(url)
        if not user:
            default = getpass.getuser()
            user = _ask(f"cmf-server username for {url} [{default}]: ") or default
        resp = sa.password_login(url, user, getpass.getpass("cmf-server password: "),
                                 auth_config=config)
    else:
        raise NeedLogin(f"the cmf-server at {url} is not https or a loopback "
                        "address and offers no public client, so fdp will not send "
                        "it a password. The server needs https or a public client "
                        "(device grant). Until then, set CMF_SERVER_TOKEN_FILE to a "
                        "file holding a token.")
    try:
        sa.save_cached(url, resp)
    except msg_failure as exc:         # a malformed access token in the answer
        failed = _msg(exc)
    if failed:
        raise NeedLogin(f"{failed}. {how_to_login(url, cid)}")
    if user:
        try:
            _remember(url, user)
        except OSError:
            pass                       # only a convenience; the login stands
    return resp["access_token"]


def _device(sa, url, config, cid, say, msg_failure):
    issuer = config.get("issuer") or ""
    if not issuer:
        raise NeedLogin(f"the cmf-server at {url} does not report its identity "
                        f"provider's issuer, so a device login is not possible. "
                        f"{how_to_login(url)}")
    if not _is_https(issuer):
        raise NeedLogin(f"the cmf-server's identity provider issuer is not https; "
                        f"not logging in through it. {how_to_login(url)}")
    if not _is_https(url):
        # The issuer decides where the browser goes; over plain http it could
        # have been altered on the way. Decided: warn, don't refuse.
        host = urlsplit(issuer).hostname
        say(f"WARNING: the identity provider {host} was learned from {url} over "
            f"plain http; check that the browser shows {host}.")

    def prompt(uri, code):
        say(f"To log in to the cmf-server at {url}, open {uri} and enter the code {code}")

    failed = None
    try:
        return sa.device_login(issuer, cid, prompt)
    except msg_failure as exc:         # code expired, grant error, http endpoint
        failed = _msg(exc)
    raise NeedLogin(f"{failed}. {how_to_login(url, cid)}")
