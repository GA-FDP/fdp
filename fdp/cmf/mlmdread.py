"""Read-only queries on a cmflib `mlmd` (ml-metadata's SQLite layout)."""
from __future__ import annotations

import re
import sqlite3
import urllib.request
from pathlib import Path

from . import CmfError

_MD5 = re.compile(r"[0-9a-f]{32}(\.dir)?")
_SHA = re.compile(r"[0-9a-f]{40}")

# executions of a pipeline: its stages' associations
_EXECS = """
SELECT a.execution_id FROM Association a
  JOIN ParentContext pc ON pc.context_id = a.context_id
  JOIN Context p ON p.id = pc.parent_context_id
 WHERE p.name = ?
"""


def _query(mlmd, sql, args):
    try:
        uri = f"file:{urllib.request.pathname2url(str(Path(mlmd).resolve()))}?mode=ro"
        db = sqlite3.connect(uri, uri=True)
        try:
            return db.execute(sql, args).fetchall()
        finally:
            db.close()
    except sqlite3.DatabaseError as exc:
        raise CmfError(f"cannot read {mlmd}: {exc}") from None


def artifact_md5s(mlmd, label) -> "set[str]":
    """DVC md5s (with .dir) of the artifacts the pipeline's executions used
    or produced, plus those attributed to its stages."""
    rows = _query(mlmd, f"""
        SELECT ar.uri FROM Artifact ar JOIN Event e ON e.artifact_id = ar.id
         WHERE e.execution_id IN ({_EXECS})
        UNION
        SELECT ar.uri FROM Artifact ar JOIN Attribution t ON t.artifact_id = ar.id
          JOIN ParentContext pc ON pc.context_id = t.context_id
          JOIN Context p ON p.id = pc.parent_context_id
         WHERE p.name = ?""", (label, label))
    return {u for (u,) in rows if u and _MD5.fullmatch(u)}


def commits(mlmd, label) -> "set[str]":
    rows = _query(mlmd, f"""
        SELECT string_value FROM ExecutionProperty
         WHERE name IN ('Git_Start_Commit', 'Git_End_Commit')
           AND execution_id IN ({_EXECS})""", (label,))
    return {c for (c,) in rows if c and _SHA.fullmatch(c)}
