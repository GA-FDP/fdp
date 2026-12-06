"""Shared fixtures for the fdp.cmf tests. Tokens here are fake."""
import atexit
import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from fdp.cmf import CmfError
from fdp.cmf.session import Session


def jwt(**claims):
    claims.setdefault("exp", int(time.time()) + 3600)
    enc = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    header = enc(b'{"alg":"none"}')
    return f"{header}.{enc(json.dumps(claims).encode())}.c2lnbmF0dXJl"


READ = jwt(sub="alice", scope="wlcg storage.read:/")
STORE = jwt(sub="alice", scope="storage.create:/cmf/store")
USERS = jwt(sub="alice", scope="storage.create:/users/alice")


class FakeTokens:
    def read(self, interactive=None):
        return READ

    def write(self, path, interactive=None):
        if path.startswith("/cmf/store/"):
            return STORE
        if path.startswith("/users/alice/"):
            return USERS
        raise CmfError(f"no write token for {path}")


def fake_session(base_url):
    """A Session against the fake origin at base_url (e.g. http://127.0.0.1:N)."""
    return Session(device="d3d", write_url=base_url + "/fdp-d3d",
                   store_path="/cmf/store", users_path="/users",
                   tokens=FakeTokens())


needs_tools = unittest.skipUnless(
    shutil.which("git") and shutil.which("dvc"), "needs git and dvc")


def sh(args, cwd):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


_TEMPLATES = {}
_TEMPLATE_DIR = None


def _build_repo(path, files, dirs):
    path.mkdir(parents=True)
    sh(["git", "init", "-q", "-b", "main"], path)
    sh(["git", "config", "user.email", "t@example.org"], path)
    sh(["git", "config", "user.name", "Test"], path)
    sh(["dvc", "init", "-q"], path)
    sh(["dvc", "config", "core.analytics", "false"], path)
    for name, text in (files or {}).items():
        (path / name).write_text(text)
        sh(["dvc", "add", "-q", name], path)
    for name, entries in (dirs or {}).items():
        (path / name).mkdir()
        for entry, text in entries.items():
            (path / name / entry).write_text(text)
        sh(["dvc", "add", "-q", name], path)
    sh(["git", "add", "-A"], path)
    sh(["git", "commit", "-q", "-m", "init"], path)


def _cleanup_templates():
    if _TEMPLATE_DIR is not None:
        shutil.rmtree(_TEMPLATE_DIR, ignore_errors=True)


def make_repo(path, files=None, dirs=None):
    """A git+DVC repo at path with each file/dir `dvc add`ed and committed.

    `dvc init`/`dvc add` dominate the cmf test time, so each distinct
    (files, dirs) repo is built once per process and copied for every later
    caller; git and DVC repos copy as plain directory trees.
    """
    global _TEMPLATE_DIR
    path = Path(path)
    key = json.dumps([files or {}, dirs or {}], sort_keys=True)
    if key not in _TEMPLATES:
        if _TEMPLATE_DIR is None:
            _TEMPLATE_DIR = Path(tempfile.mkdtemp(prefix="cmf-repo-templates-"))
            atexit.register(_cleanup_templates)
        tpl = _TEMPLATE_DIR / f"t{len(_TEMPLATES)}"
        _build_repo(tpl, files, dirs)
        _TEMPLATES[key] = tpl
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(_TEMPLATES[key], path, symlinks=True)
    return path


def no_token_in_tree(path):
    """Paths under path whose bytes contain any of the fake tokens."""
    hits = []
    for root, _, names in os.walk(path):
        for n in names:
            p = Path(root) / n
            try:
                data = p.read_bytes()
            except OSError:
                continue
            if any(t.encode() in data for t in (READ, STORE, USERS)):
                hits.append(str(p))
    return hits
