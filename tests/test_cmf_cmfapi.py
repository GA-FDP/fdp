import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

from fdp.cmf import cmfapi


def _fake_cmflib(seen):
    """Stand-ins for cmflib.cmf / pipeline_identity / utils.server_auth with
    cmflib 0.2.0's signatures (file_name second, keyword-only token= and
    server_url=)."""
    cmf = ModuleType("cmflib.cmf")

    def metadata_push(pipeline_name, file_name="./mlmd", tensorboard_path=None,
                      execution_uuid=None, *, filepath=None, token=None, server_url=None):
        seen.append(("push", pipeline_name, file_name, token, server_url, os.getcwd()))
        return SimpleNamespace(status="success", server_name="hello-0123456789ab", log="")

    def metadata_pull(pipeline_name, file_name="./mlmd", execution_uuid=None,
                      *, filepath=None, token=None, server_url=None):
        seen.append(("pull", pipeline_name, file_name, token, server_url, os.getcwd()))
        return SimpleNamespace(status="pulled", local_name="hello", log="")

    cmf.metadata_push, cmf.metadata_pull = metadata_push, metadata_pull

    ident = ModuleType("cmflib.pipeline_identity")
    ident.ensure_identities = lambda p: seen.append(("ensure", p)) or ["E"]
    ident.list_identities = lambda p: seen.append(("list", p)) or ["L"]

    utils = ModuleType("cmflib.utils")
    sa = ModuleType("cmflib.utils.server_auth")
    utils.server_auth = sa

    pkg = ModuleType("cmflib")
    pkg.cmf, pkg.pipeline_identity, pkg.utils = cmf, ident, utils
    return {"cmflib": pkg, "cmflib.cmf": cmf, "cmflib.pipeline_identity": ident,
            "cmflib.utils": utils, "cmflib.utils.server_auth": sa}


class TestCmfApi(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.repo = Path(self.td.name).resolve()

    def test_push_runs_in_the_repo_and_passes_the_url(self):
        seen = []
        before_cwd, before_cfg = os.getcwd(), os.environ.get("CONFIG_FILE")
        with mock.patch.dict(sys.modules, _fake_cmflib(seen)):
            st = cmfapi.push(self.repo, "https://cmf.example.org", "hello", "TOK")
        self.assertEqual(st, "success")
        self.assertEqual(seen[0], ("push", "hello", str(self.repo / "mlmd"), "TOK",
                                   "https://cmf.example.org", str(self.repo)))
        self.assertEqual(os.getcwd(), before_cwd)
        self.assertEqual(os.environ.get("CONFIG_FILE"), before_cfg)
        self.assertEqual(sorted(p.name for p in self.repo.iterdir()), [])

    def test_restores_cwd_on_error_and_does_not_wrap_it(self):
        cmf = ModuleType("cmflib.cmf")
        err = RuntimeError("boom")
        err.log = "captured"
        cmf.metadata_push = mock.Mock(side_effect=err)
        pkg = ModuleType("cmflib")
        pkg.cmf = cmf
        before_cwd = os.getcwd()
        with mock.patch.dict(sys.modules, {"cmflib": pkg, "cmflib.cmf": cmf}):
            with self.assertRaises(RuntimeError) as cm:
                cmfapi.push(self.repo, "https://x", "hello", None)
        self.assertIs(cm.exception, err)
        self.assertEqual(cm.exception.log, "captured")
        self.assertEqual(os.getcwd(), before_cwd)

    def test_pull_passes_the_server_name(self):
        seen = []
        with mock.patch.dict(sys.modules, _fake_cmflib(seen)):
            self.assertEqual(cmfapi.pull(self.repo, "https://x", "hello-0123456789ab", "T"),
                             "pulled")
        self.assertEqual(seen[0], ("pull", "hello-0123456789ab", str(self.repo / "mlmd"),
                                   "T", "https://x", str(self.repo)))

    def test_identities_pass_the_mlmd_path_as_str(self):
        seen = []
        with mock.patch.dict(sys.modules, _fake_cmflib(seen)):
            self.assertEqual(cmfapi.ensure_identities(self.repo / "mlmd"), ["E"])
            self.assertEqual(cmfapi.list_identities(self.repo / "mlmd"), ["L"])
        self.assertEqual(seen, [("ensure", str(self.repo / "mlmd")),
                                ("list", str(self.repo / "mlmd"))])

    def test_server_auth_is_cmflibs_module(self):
        mods = _fake_cmflib([])
        with mock.patch.dict(sys.modules, mods):
            self.assertIs(cmfapi.server_auth(), mods["cmflib.utils.server_auth"])

    def _specs(self, present):
        def find_spec(name):
            # like importlib: a submodule of a missing package raises
            if "." in name and "cmflib" not in present:
                raise ModuleNotFoundError(name)
            return object() if name in present else None
        return mock.patch.object(cmfapi.importlib.util, "find_spec", side_effect=find_spec)

    def test_available_without_cmflib(self):
        with self._specs(set()):
            self.assertFalse(cmfapi.available())

    def test_available_with_an_old_cmflib(self):
        # stock cmflib: no metadata_transfer / pipeline_identity
        with self._specs({"cmflib", "cmflib.cmf"}):
            self.assertFalse(cmfapi.available())
        with self._specs({"cmflib", "cmflib.cmf", "cmflib.pipeline_identity"}):
            self.assertFalse(cmfapi.available())

    def test_available_with_the_patched_cmflib(self):
        # the patched 0.2.0rc1 reports version 0.1.0; only its modules count
        with self._specs({"cmflib", "cmflib.cmf", "cmflib.metadata_transfer",
                          "cmflib.pipeline_identity"}):
            self.assertTrue(cmfapi.available())

    def test_find_spec_errors_mean_unavailable(self):
        for exc in (ModuleNotFoundError("cmflib"), ImportError("x"), ValueError("x")):
            with mock.patch.object(cmfapi.importlib.util, "find_spec", side_effect=exc):
                self.assertFalse(cmfapi.available(), exc)

    def test_no_cmflib_installed(self):
        # importing cmfapi needs no cmflib; available() says no
        with mock.patch.dict(sys.modules, {"cmflib": None}):
            self.assertFalse(cmfapi.available())
            with self.assertRaises(ImportError):
                cmfapi.push(self.repo, "https://x", "hello", None)

if __name__ == "__main__":
    unittest.main()
