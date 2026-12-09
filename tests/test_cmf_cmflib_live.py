"""Real cmflib (>=0.2.0) in an fdp repo, against the stub cmf-server.
Every cmflib call runs with cwd = a temporary repo made by the test, outside
any git checkout: cmflib's own tests have switched an enclosing repo's
branch before."""
import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from fdp.cmf import cmfapi, metadata, mlmdread, pointer, worktree
from fdp.cmf.remote import ensure_read_remote
from cmf_helpers import fake_session, needs_tools, no_token_in_tree, sh
from cmf_fake_origin import FakeOrigin
from cmf_stub_server import StubCmfServer

live = unittest.skipUnless(cmfapi.available(), "needs cmflib >=0.2.0")


@needs_tools
@live
class TestRealCmflib(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        t = Path(self.td.name)
        self.origin = FakeOrigin(t / "root")
        self.addCleanup(self.origin.close)
        self.srv = StubCmfServer(mode="required")
        self.addCleanup(self.srv.close)
        loc = NS(kind="cmf_server", name="main", url=self.srv.url, device_client_id=None)
        self.s = replace(fake_session(self.origin.url), cmf_server=loc)
        self.repo = t / "w"
        self.repo.mkdir()
        env = {"CMF_SERVER_TOKEN": self.srv.token, "HOME": str(t)}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        with redirect_stdout(io.StringIO()):
            worktree.init(self.repo, self.s)            # no git remote at all
        sh(["git", "config", "user.email", "t@example.org"], self.repo)
        sh(["git", "config", "user.name", "T"], self.repo)
        # a first commit, so executions record a real Git_Start_Commit
        sh(["git", "commit", "-q", "--allow-empty", "-m", "init"], self.repo)
        (self.repo / "data.txt").write_text("hello\n")
        self.branch = sh(["git", "symbolic-ref", "--short", "HEAD"], self.repo).strip()
        self._record()

    def _record(self):
        cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            from cmflib import cmf
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                c = cmf.Cmf(filepath="mlmd", pipeline_name="hello")
                c.create_context(pipeline_stage="s1")
                c.create_execution(execution_type="t1")
                c.log_dataset("data.txt", "input")
        finally:
            os.chdir(cwd)

    def _data_md5(self):
        for line in (self.repo / "data.txt.dvc").read_text().splitlines():
            if line.strip().startswith("- md5:") or line.strip().startswith("md5:"):
                return line.split("md5:")[1].strip()
        self.fail("no md5 in data.txt.dvc")

    def _rows(self, sql, *args):
        db = sqlite3.connect(f"file:{self.repo / 'mlmd'}?mode=ro", uri=True)
        try:
            return db.execute(sql, args).fetchall()
        finally:
            db.close()

    def test_prechecks_pass_without_git_remote_and_branch_unchanged(self):
        self.assertTrue((self.repo / "mlmd").exists())
        self.assertEqual(sh(["git", "symbolic-ref", "--short", "HEAD"], self.repo).strip(),
                         self.branch)
        self.assertEqual(sh(["dvc", "remote", "default"], self.repo).strip(), "fdp")

    def test_mlmd_layout_assumptions(self):
        """The layout mlmdread relies on, as real cmflib writes it."""
        # the pipeline is a context named by its label; the stage is its child
        stages = self._rows("""
            SELECT c.name FROM Context c
              JOIN ParentContext pc ON pc.context_id = c.id
              JOIN Context p ON p.id = pc.parent_context_id
             WHERE p.name = ?""", "hello")
        self.assertEqual(len(stages), 1)
        self.assertIn("s1", stages[0][0])
        # the execution is associated with the stage
        execs = self._rows("""
            SELECT a.execution_id FROM Association a
              JOIN ParentContext pc ON pc.context_id = a.context_id
              JOIN Context p ON p.id = pc.parent_context_id
             WHERE p.name = ?""", "hello")
        self.assertEqual(len(execs), 1)
        # artifacts reach the execution through events and the stage through
        # attributions; uri = the DVC md5. Besides the dataset, cmflib logs the
        # python environment (cmf_artifacts/python_env_<md5>.yaml) as an
        # Environment artifact, DVC-tracked like the data, with an md5 uri.
        by_event = self._rows("""
            SELECT t.name, ar.uri FROM Artifact ar JOIN Event e ON e.artifact_id = ar.id
              JOIN Type t ON t.id = ar.type_id
             WHERE e.execution_id = ?""", execs[0][0])
        by_attr = self._rows("""
            SELECT t.name, ar.uri FROM Artifact ar JOIN Attribution a ON a.artifact_id = ar.id
              JOIN Type t ON t.id = ar.type_id
              JOIN ParentContext pc ON pc.context_id = a.context_id
              JOIN Context p ON p.id = pc.parent_context_id
             WHERE p.name = ?""", "hello")
        self.assertEqual(sorted(by_event), sorted(by_attr))
        kinds = dict(by_event)
        self.assertEqual(sorted(kinds), ["Dataset", "Environment"])
        self.assertEqual(kinds["Dataset"], self._data_md5())
        self.assertRegex(kinds["Environment"], r"^[0-9a-f]{32}$")
        self.assertTrue((self.repo / "cmf_artifacts"
                         / f"python_env_{kinds['Environment']}.yaml.dvc").is_file())
        # Git_Start_Commit / Git_End_Commit as execution properties
        props = dict(self._rows("""
            SELECT name, string_value FROM ExecutionProperty
             WHERE execution_id = ? AND name LIKE 'Git_%'""", execs[0][0]))
        self.assertIn("Git_Start_Commit", props)
        self.assertIn("Git_End_Commit", props)
        head = sh(["git", "rev-parse", "HEAD"], self.repo).strip()
        self.assertEqual(props["Git_Start_Commit"], head)
        self.assertEqual(mlmdread.commits(self.repo / "mlmd", "hello"),
                         {v for v in props.values() if v and len(v) == 40})

    def test_mlmdread_matches_real_mlmd(self):
        md5s = mlmdread.artifact_md5s(self.repo / "mlmd", "hello")
        self.assertEqual(len(md5s), 2)                  # the data and the python env
        self.assertIn(self._data_md5(), md5s)
        for m in md5s:
            self.assertRegex(m, r"^[0-9a-f]{32}$")
        self.assertEqual(mlmdread.artifact_md5s(self.repo / "mlmd", "other"), set())

    def test_commit_push_clone_round_trip(self):
        sh(["git", "add", "-A"], self.repo)       # fdp init's .gitignore keeps mlmd out
        self.assertNotIn("mlmd", sh(["git", "diff", "--cached", "--name-only"],
                                    self.repo).split())
        with redirect_stdout(io.StringIO()):
            worktree.commit(self.repo, "first", say=lambda m: None)
        names = pointer.read_committed(self.repo)[0]
        self.assertEqual(len(names), 1)
        self.assertTrue(names[0].startswith("hello-"))
        out = []
        printed = io.StringIO()      # what cmflib and fdp print, besides say()
        with redirect_stdout(printed), redirect_stderr(printed):
            pushed = metadata.push_all(self.repo, self.s, say=out.append)
        self.assertTrue(pushed, out)
        self.assertIn(names[0], self.srv.pipelines)
        self.assertIn("2 object(s)", "\n".join(out))      # data + python env
        self.assertNotIn('"hello"', self.srv.pipelines[names[0]].replace(
            '"pipeline_label": "hello"', ""))
        clone = Path(self.td.name) / "c"
        sh(["git", "clone", "-q", str(self.repo), str(clone)], self.td.name)
        self.assertFalse((clone / "mlmd").exists())
        # as fdp clone and fdp pull do before metadata: cmflib's pull needs a
        # non-empty DVC config in the repo, which config.local gives it
        ensure_read_remote(clone, self.s)
        with redirect_stdout(printed), redirect_stderr(printed):
            pulled = metadata.pull_all(clone, self.s, say=out.append)
        self.assertTrue(pulled, out)
        ids = cmfapi.list_identities(clone / "mlmd")
        self.assertEqual([i.label for i in ids], ["hello"])
        joined = "\n".join(out)
        self.assertNotIn(self.srv.token, joined)
        self.assertNotIn(self.srv.token, printed.getvalue())
        self.assertEqual(no_token_in_tree(self.repo), [])
        self.assertIn("/mlmd", (self.repo / ".gitignore").read_text().split("\n"))
        self.assertTrue(all(h in (None, f"Bearer {self.srv.token}")
                            for h in self.srv.auth_seen))
        self.assertEqual(sh(["git", "symbolic-ref", "--short", "HEAD"], self.repo).strip(),
                         self.branch)


if __name__ == "__main__":
    unittest.main()
