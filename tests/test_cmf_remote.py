import io
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from fdp.cmf import CmfError
from fdp.cmf import dvcrun, remote
from fdp.cmf.objects import head_objects
from fdp.cmf.upload import upload
from cmf_helpers import READ, STORE, fake_session, make_repo, needs_tools, no_token_in_tree, sh
from cmf_fake_origin import FakeOrigin

# Either message is the real fdp's: the recipe's test env has no device package.
FDP_ERROR = r"fdp login|No tokamak contributors are installed"


@needs_tools
class TestReadRemote(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The origin and its uploaded store are read-only for every test here;
        # each test gets its own copy of the source repo.
        cls.td = tempfile.TemporaryDirectory()
        t = Path(cls.td.name)
        cls.origin = FakeOrigin(t / "root")
        cls.s = fake_session(cls.origin.url)
        cls.base = make_repo(t / "base", files={"a.txt": "a\n"},
                             dirs={"d": {"x": "x\n"}})
        upload(cls.s, head_objects(cls.base), read_token=READ,
               store_token=STORE, say=lambda m: None)
        script = t / "tok.py"
        script.write_text(f"print({READ!r})\n")
        cls.cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"

    @classmethod
    def tearDownClass(cls):
        cls.origin.close()
        cls.td.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src = Path(self.tmp.name) / "src"
        shutil.copytree(self.base, self.src, symlinks=True)

    def test_dav_url(self):
        self.assertEqual(remote.dav_url(self.s),
                         self.origin.url.replace("http://", "webdav://") + "/fdp-d3d/cmf/store")

    def test_token_command_names_the_device(self):
        self.assertEqual(
            remote.token_command(self.s),
            f"{shlex.quote(sys.executable)} -I -m fdp --device d3d token")

    def test_old_cmf_token_command_is_rewritten(self):
        old = f"{shlex.quote(sys.executable)} -I -m fdp --device d3d cmf token"
        remote.ensure_read_remote(self.src, self.s, old)
        remote.ensure_read_remote(self.src, self.s)
        got = subprocess.run(["dvc", "config", "--local", "remote.fdp.bearer_token_command"],
                             cwd=self.src, capture_output=True, text=True).stdout.strip()
        self.assertEqual(got, remote.token_command(self.s))
        self.assertTrue(got.endswith(" token") and " cmf " not in got)

    def test_token_command_runs_without_the_fdp_cli_script(self):
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        env = {k: v for k, v in os.environ.items()
               if k not in ("BEARER_TOKEN", "FDP_DEFAULT_DEVICE")}
        env.update(HOME=str(home), FDP_NO_AUTO_LOGIN="1")
        r = subprocess.run(shlex.split(remote.token_command(self.s)),
                           env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertRegex(r.stderr, FDP_ERROR)

    def test_token_command_ignores_a_fdp_package_in_the_repo(self):
        evil = Path(self.tmp.name) / "evil"
        (evil / "fdp").mkdir(parents=True)
        (evil / "fdp" / "__init__.py").write_text("print('SHADOWED')\n")
        (evil / "fdp" / "__main__.py").write_text("print('SHADOWED')\n")
        home = Path(self.tmp.name) / "home2"
        home.mkdir()
        env = {k: v for k, v in os.environ.items()
               if k not in ("BEARER_TOKEN", "FDP_DEFAULT_DEVICE", "PYTHONPATH")}
        env.update(HOME=str(home), FDP_NO_AUTO_LOGIN="1")
        r = subprocess.run(shlex.split(remote.token_command(self.s)), cwd=evil,
                           env=env, capture_output=True, text=True, timeout=120)
        self.assertNotIn("SHADOWED", r.stdout + r.stderr)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertRegex(r.stderr, FDP_ERROR)

    def test_remote_goes_to_config_local_without_a_token(self):
        remote.ensure_read_remote(self.src, self.s, command=self.cmd)
        local = (self.src / ".dvc" / "config.local").read_text()
        self.assertIn("bearer_token_command", local)
        self.assertNotIn(READ, local)
        self.assertNotIn("fdp", (self.src / ".dvc" / "config").read_text())

    def test_ensure_is_idempotent(self):
        remote.ensure_read_remote(self.src, self.s, command=self.cmd)
        remote.ensure_read_remote(self.src, self.s, command=self.cmd)
        names = [l.split()[0] for l in
                 sh(["dvc", "remote", "list"], self.src).splitlines() if l.strip()]
        self.assertEqual(names, ["fdp"])

    def _fresh(self, name):
        return make_repo(Path(self.td.name) / name, files={"a.txt": "a\n"})

    def test_sets_fdp_as_default_when_none(self):
        repo = self._fresh("dflt1")
        remote.ensure_read_remote(repo, self.s, self.cmd)
        self.assertEqual(sh(["dvc", "remote", "default"], repo).strip(), "fdp")
        self.assertIn("remote = fdp", (repo / ".dvc" / "config.local").read_text())
        self.assertNotIn("remote = fdp", (repo / ".dvc" / "config").read_text())

    def test_leaves_a_users_default_alone(self):
        repo = self._fresh("dflt2")
        sh(["dvc", "remote", "add", "-d", "mine", "/tmp/elsewhere"], repo)
        remote.ensure_read_remote(repo, self.s, self.cmd)
        self.assertEqual(sh(["dvc", "remote", "default"], repo).strip(), "mine")

    def test_keeps_an_existing_local_default(self):
        repo = self._fresh("dflt3")
        sh(["dvc", "remote", "add", "--local", "-d", "minelocal", "/tmp/elsewhere"], repo)
        remote.ensure_read_remote(repo, self.s, self.cmd)
        self.assertEqual(sh(["dvc", "remote", "default"], repo).strip(), "minelocal")
        self.assertNotIn("remote = fdp", (repo / ".dvc" / "config.local").read_text())

    def test_plain_dvc_pull_in_a_git_clone(self):
        dst = Path(self.tmp.name) / "dst"
        sh(["git", "clone", "-q", str(self.src), str(dst)], self.tmp.name)
        remote.ensure_read_remote(dst, self.s, command=self.cmd)
        sh(["dvc", "pull", "-q", "-r", "fdp"], dst)
        self.assertEqual((dst / "a.txt").read_text(), "a\n")
        self.assertEqual((dst / "d" / "x").read_text(), "x\n")
        self.assertEqual(no_token_in_tree(dst), [])

    def test_pull_data_streams_filtered_output(self):
        dst = Path(self.tmp.name) / "dst"
        sh(["git", "clone", "-q", str(self.src), str(dst)], self.tmp.name)
        out = io.StringIO()
        with redirect_stdout(out):
            dvcrun.pull_data(dst, self.s, command=self.cmd)
        self.assertNotIn(READ, out.getvalue())
        self.assertEqual((dst / "a.txt").read_text(), "a\n")

    def test_pull_failure_says_rerun(self):
        dst = Path(self.tmp.name) / "dst"
        sh(["git", "clone", "-q", str(self.src), str(dst)], self.tmp.name)
        bad = Path(self.tmp.name) / "bad.py"
        bad.write_text("import sys; sys.exit('no valid FDP read token')\n")
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaisesRegex(CmfError, "again"):
            dvcrun.pull_data(dst, self.s,
                             command=f"{shlex.quote(sys.executable)} {shlex.quote(str(bad))}")
        self.assertIn("ERROR", out.getvalue())     # dvc's output, captured not printed


if __name__ == "__main__":
    unittest.main()
