"""Upload missing objects: read token to look, create token to write."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from . import CmfError
from .http import put_file, request

JOBS = 8


def _exists(session, obj, read_token) -> bool:
    status, _ = request("HEAD", f"{session.store_url}/{obj.relpath}", read_token)
    if status == 200:
        return True
    if status == 404:
        return False
    raise CmfError(f"checking {obj.relpath}: HTTP {status}")


def missing(session, objs, read_token, jobs=JOBS):
    with ThreadPoolExecutor(jobs) as ex:
        present = list(ex.map(lambda o: _exists(session, o, read_token), objs))
    return [o for o, p in zip(objs, present) if not p]


def _mkcols(session, obj, token):
    parts = obj.relpath.split("/")[:-1]
    for i in range(1, len(parts) + 1):
        request("MKCOL", f"{session.store_url}/{'/'.join(parts[:i])}", token)


def _put(session, obj, store_token, read_token):
    url = f"{session.store_url}/{obj.relpath}"
    status = put_file(url, store_token, obj.local, opener=obj.opener, label=obj.label)
    if status == 409:                       # parent missing on this server
        _mkcols(session, obj, store_token)
        status = put_file(url, store_token, obj.local, opener=obj.opener, label=obj.label)
    if status in (200, 201, 204):
        return
    # Create-only: a PUT onto an existing object is 403. If it exists now,
    # another push put it there first; its content matches its name.
    if status == 403 and _exists(session, obj, read_token):
        return
    raise CmfError(f"uploading {obj.relpath}: HTTP {status}")


def upload(session, objs, *, read_token, store_token, jobs=JOBS, say=print) -> int:
    """Upload what the store lacks; returns how many objects were sent.
    Files go before the .dir manifests that list them."""
    todo = missing(session, objs, read_token, jobs)
    lost = [o.md5 for o in todo if not o.available]
    if lost:
        raise CmfError("in neither the store nor the local DVC cache: "
                       + ", ".join(lost) + " (run `dvc commit`)")
    say(f"{len(todo)} of {len(objs)} objects to upload")
    for batch in ([o for o in todo if not o.is_dir], [o for o in todo if o.is_dir]):
        with ThreadPoolExecutor(jobs) as ex:
            list(ex.map(lambda o: _put(session, o, store_token, read_token), batch))
    return len(todo)
