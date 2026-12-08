"""A minimal SQLite file with ml-metadata's table layout, for tests that must
not need ml-metadata. Only the columns fdp.cmf.mlmdread reads."""
import sqlite3

_DDL = """
CREATE TABLE Context (id INTEGER PRIMARY KEY, type_id INT, name TEXT);
CREATE TABLE ParentContext (context_id INT, parent_context_id INT);
CREATE TABLE Association (id INTEGER PRIMARY KEY, context_id INT, execution_id INT);
CREATE TABLE Attribution (id INTEGER PRIMARY KEY, context_id INT, artifact_id INT);
CREATE TABLE Event (id INTEGER PRIMARY KEY, artifact_id INT, execution_id INT, type INT);
CREATE TABLE Artifact (id INTEGER PRIMARY KEY, type_id INT, uri TEXT, name TEXT);
CREATE TABLE ExecutionProperty (execution_id INT, name TEXT, is_custom_property INT,
                                string_value TEXT);
"""


def build(path, pipelines):
    """pipelines: {label: [{"uris": [...], "commits": [start, end],
    "attributed": [...]}, ...]}, one dict per execution, each in its own
    stage. "uris" reach the execution through events; "attributed" uris are
    attributed to the stage only (no event)."""
    db = sqlite3.connect(path)
    db.executescript(_DDL)
    ctx = art = exe = 0
    for label, executions in pipelines.items():
        ctx += 1
        pid = ctx
        db.execute("INSERT INTO Context VALUES (?,?,?)", (pid, 1, label))
        for i, e in enumerate(executions):
            ctx += 1
            exe += 1
            db.execute("INSERT INTO Context VALUES (?,?,?)", (ctx, 2, f"{label}/stage{i}"))
            db.execute("INSERT INTO ParentContext VALUES (?,?)", (ctx, pid))
            db.execute("INSERT INTO Association (context_id, execution_id) VALUES (?,?)",
                       (ctx, exe))
            start, end = e.get("commits", ("", ""))
            for name, val in (("Git_Start_Commit", start), ("Git_End_Commit", end)):
                db.execute("INSERT INTO ExecutionProperty VALUES (?,?,?,?)",
                           (exe, name, 0, val))
            for uri in e.get("uris", []):
                art += 1
                db.execute("INSERT INTO Artifact VALUES (?,?,?,?)", (art, 1, uri, f"x:{uri}"))
                db.execute("INSERT INTO Event (artifact_id, execution_id, type) "
                           "VALUES (?,?,?)", (art, exe, 4))
            for uri in e.get("attributed", []):
                art += 1
                db.execute("INSERT INTO Artifact VALUES (?,?,?,?)", (art, 1, uri, f"x:{uri}"))
                db.execute("INSERT INTO Attribution (context_id, artifact_id) "
                           "VALUES (?,?)", (ctx, art))
    db.commit()
    db.close()
    return path
