import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fdp.cmf import CmfError
from fdp.cmf import dvcrun, remote
from fdp.cmf.objects import head_objects
from fdp.cmf.upload import upload
from cmf_helpers import READ, STORE, fake_session, make_repo, needs_tools, no_token_in_tree, sh
from cmf_fake_origin import FakeOrigin


@needs_tools
class TestReadRemote(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        t = Path(self.td.name)
        self.origin = FakeOrigin(t / "root")
        self.s = fake_session(self.origin.url)
        self.src = make_repo(t / "src", files={"a.txt": "a\n"},
                             dirs={"d": {"x": "x\n"}})
        upload(self.s, head_objects(self.src), read_token=READ,
               store_token=STORE, say=lambda m: None)
        script = t / "tok.py"
        script.write_text(f"print({READ!r})\n")
        self.cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"

    def tearDown(self):
        self.origin.close()
        self.td.cleanup()

    def test_dav_url(self):
        self.assertEqual(remote.dav_url(self.s),
                         self.origin.url.replace("http://", "webdav://") + "/fdp-d3d/cmf/store")

    def test_token_command_names_the_device(self):
        self.assertEqual(
            remote.token_command(self.s),
            f"{shlex.quote(sys.executable)} -m fdp --device d3d cmf token")

    def test_token_command_runs_without_the_fdp_cli_script(self):
        home = Path(self.td.name) / "home"
        home.mkdir()
        env = {k: v for k, v in os.environ.items()
               if k not in ("BEARER_TOKEN", "FDP_DEFAULT_DEVICE")}
        env.update(HOME=str(home), FDP_NO_AUTO_LOGIN="1")
        r = subprocess.run(shlex.split(remote.token_command(self.s)),
                           env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertIn("fdp-cli login", r.stderr)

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

    def test_plain_dvc_pull_in_a_git_clone(self):
        dst = Path(self.td.name) / "dst"
        sh(["git", "clone", "-q", str(self.src), str(dst)], self.td.name)
        remote.ensure_read_remote(dst, self.s, command=self.cmd)
        sh(["dvc", "pull", "-q", "-r", "fdp"], dst)
        self.assertEqual((dst / "a.txt").read_text(), "a\n")
        self.assertEqual((dst / "d" / "x").read_text(), "x\n")
        self.assertEqual(no_token_in_tree(dst), [])

    def test_pull_data_streams_filtered_output(self):
        dst = Path(self.td.name) / "dst"
        sh(["git", "clone", "-q", str(self.src), str(dst)], self.td.name)
        dvcrun.pull_data(dst, self.s, command=self.cmd)
        self.assertEqual((dst / "a.txt").read_text(), "a\n")

    def test_pull_failure_says_rerun(self):
        dst = Path(self.td.name) / "dst"
        sh(["git", "clone", "-q", str(self.src), str(dst)], self.td.name)
        bad = Path(self.td.name) / "bad.py"
        bad.write_text("import sys; sys.exit('no valid FDP read token')\n")
        with self.assertRaisesRegex(CmfError, "again"):
            dvcrun.pull_data(dst, self.s, command=f"{shlex.quote(sys.executable)} {shlex.quote(str(bad))}")


if __name__ == "__main__":
    unittest.main()
