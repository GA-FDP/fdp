"""The one place fdp imports cmflib (0.2.0's contract), always lazily.

fdp works without cmflib (available() is then False). cmflib's metadata push
and pull need a DVC repo in the current directory, so they run with cwd = the
repo; the server is passed as server_url=, which cmflib turns into a
temporary CONFIG_FILE for the call, so nothing is written to the repo.

cmflib's failures propagate unwrapped: AuthRequired (401; LoginFailed is a
subclass), AuthDenied (403), MetadataServerUnavailable (also a
server_auth.ServerUnavailable) and MetadataTransferError, each with .log;
errors that are not cmflib's (sqlite3, ValueError) come through as they are.
Callers put any message built from them through session.hide_tokens().

Not thread-safe: os.chdir is process-wide and cmflib swaps CONFIG_FILE."""
from __future__ import annotations

import contextlib
import importlib.util
import os
from pathlib import Path

MLMD = "mlmd"
# Modules the patched cmflib (ga/cmflib-0.2.0) adds. Its published build
# reports version 0.1.0 (pip uses upstream's pyproject), so fdp checks for
# these instead of a version.
_NEEDS = ("cmflib", "cmflib.metadata_transfer", "cmflib.pipeline_identity")


def available() -> bool:
    """The patched cmflib (0.2.0's metadata push/pull API) is installed."""
    try:
        return all(importlib.util.find_spec(m) is not None for m in _NEEDS)
    except (ImportError, ValueError):   # ModuleNotFoundError: no parent package
        return False


@contextlib.contextmanager
def _in_repo(repo):
    old = os.getcwd()
    os.chdir(repo)
    try:
        yield
    finally:
        os.chdir(old)


def push(repo, url, label, token) -> str:
    """Push pipeline `label` from repo/mlmd to the cmf-server at url.
    Returns the status: "success", "exists" or "needs_pull"."""
    from cmflib import cmf
    with _in_repo(repo):
        return cmf.metadata_push(label, str(Path(repo) / MLMD),
                                 token=token, server_url=url).status


def pull(repo, url, server_name, token) -> str:
    """Pull the pipeline named server_name on the server into repo/mlmd.
    Returns the status: "pulled", "up_to_date" or "not_found"."""
    from cmflib import cmf
    with _in_repo(repo):
        return cmf.metadata_pull(server_name, str(Path(repo) / MLMD),
                                 token=token, server_url=url).status


def ensure_identities(mlmd) -> list:
    """Give every pipeline in mlmd an identity; all PipelineIdentity(uuid,
    label, server_name), sorted by server name ([] when there is no file)."""
    from cmflib import pipeline_identity
    return pipeline_identity.ensure_identities(str(mlmd))


def list_identities(mlmd) -> list:
    """The identities mlmd's pipelines already have, sorted by server name.
    fdp itself calls only ensure_identities; tests/test_cmf_cmflib_live.py
    uses this to check a clone's pulled pipelines."""
    from cmflib import pipeline_identity
    return pipeline_identity.list_identities(str(mlmd))


def server_auth():
    """cmflib.utils.server_auth: token_from_env, load_cached, save_cached,
    fetch_auth_config, password_login, device_login, AuthRequired,
    AuthDenied, LoginFailed, ServerUnavailable."""
    from cmflib.utils import server_auth as sa
    return sa
