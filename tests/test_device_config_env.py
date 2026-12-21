# tests/test_device_config_env.py
# Copyright 2024 General Atomics
# Licensed under the Apache License, Version 2.0.
"""setup_environment and the device-config API, with fake catalogs (#41)."""

import os
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

from test_capabilities import CatalogFixture, _D3D_YAML, _DEVB_YAML, _MAST_YAML


class TestDeviceBase(CatalogFixture):
    YAMLS = (("d3d", _D3D_YAML), ("mast", _MAST_YAML))

    def test_process_defaults_are_not_device_settings(self):
        from fdp.environment import device_base
        from fdp.catalog import catalog
        base = device_base(catalog["d3d"])
        for key in ("PATH", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
                    "NUMEXPR_NUM_THREADS", "X509_CERT_FILE"):
            self.assertNotIn(key, base)
        self.assertIn("default_tree_path", base)
        self.assertIn("MDS_PATH", base)

    def test_process_defaults(self):
        from fdp.environment import process_defaults
        d = process_defaults()
        self.assertEqual(d["OMP_NUM_THREADS"], "1")
        self.assertTrue(d["X509_CERT_FILE"].endswith("cacert.pem"))
        self.assertIn("PATH", d)

    def test_device_base_has_no_none_values(self):
        from fdp.environment import device_base
        from fdp.catalog import catalog
        for name in ("d3d", "mast"):
            self.assertNotIn(None, device_base(catalog[name]).values())


_D3D = "pelican://test::/fdp-d3d/mds/~t"
_DEVB = "pelican://test::/fdp-devb/mds/~t"


class _EnvBase(CatalogFixture):
    """Fake d3d + devb + mast, a temp HOME and cwd, no env file, a clean
    environment apart from PATH."""
    YAMLS = (("d3d", _D3D_YAML), ("devb", _DEVB_YAML), ("mast", _MAST_YAML))

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"PATH": os.environ["PATH"],
                                           "FDP_NO_AUTO_LOGIN": "1"},
                              clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.cwd = self._home / "work"
        self.cwd.mkdir()
        old = os.getcwd()
        os.chdir(self.cwd)
        self.addCleanup(os.chdir, old)
        self.env_toml = self._home / "env" / "etc" / "fdp" / "config.toml"
        envfile = mock.patch("fdp.devconfig.env_file_path",
                             return_value=self.env_toml)
        envfile.start()
        self.addCleanup(envfile.stop)
        w = warnings.catch_warnings(record=True)
        self.warnings = w.__enter__()
        self.addCleanup(w.__exit__, None, None, None)
        warnings.simplefilter("always")

    def setup(self, device=None, **kw):
        from fdp.environment import setup_environment
        setup_environment(device, **kw)

    def fdp_toml(self, text):
        (self.cwd / "fdp.toml").write_text(text)

    def env_file(self, text):
        self.env_toml.parent.mkdir(parents=True, exist_ok=True)
        self.env_toml.write_text(text)

    def user_file(self, text):
        path = self._home / ".fdp" / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


class TestWritesEveryDevice(_EnvBase):
    def test_fdp_dev_for_every_device_and_raw_for_the_default(self):
        self.fdp_toml('[device]\ndefault = "d3d"\n')
        self.setup()
        self.assertEqual(os.environ["FDP_DEV_D3D_default_tree_path"], _D3D)
        self.assertEqual(os.environ["FDP_DEV_DEVB_default_tree_path"], _DEVB)
        self.assertIn("FDP_DEV_MAST_MAST_ZARR_BASE_URL", os.environ)
        self.assertEqual(os.environ["default_tree_path"], _D3D)
        self.assertEqual(os.environ["FDP_DEFAULT_DEVICE"], "d3d")
        self.assertNotIn("MAST_ZARR_BASE_URL", os.environ)

    def test_two_devices_never_conflict(self):
        self.setup()          # no default: used to raise DeviceEnvConflict
        self.assertIn("FDP_DEV_D3D_default_tree_path", os.environ)

    def test_no_default_writes_no_device_raw_and_warns_once(self):
        self.setup()
        self.assertNotIn("default_tree_path", os.environ)
        self.assertNotIn("FDP_DEFAULT_DEVICE", os.environ)
        msgs = [str(w.message) for w in self.warnings]
        self.assertTrue(any("none is the default" in m for m in msgs), msgs)

    def test_device_argument_is_the_default_for_this_process(self):
        self.setup("devb")
        self.assertEqual(os.environ["FDP_DEFAULT_DEVICE"], "devb")
        self.assertEqual(os.environ["default_tree_path"], _DEVB)

    def test_unknown_device_argument(self):
        with self.assertRaises(ValueError):
            self.setup("west")

    def test_process_defaults_and_env_table(self):
        self.fdp_toml('[device]\ndefault = "d3d"\n[env]\nOMP_NUM_THREADS = 4\n'
                      'MY_FLAG = "x"\n')
        self.setup()
        self.assertEqual(os.environ["OMP_NUM_THREADS"], "4")
        self.assertEqual(os.environ["MY_FLAG"], "x")
        self.assertEqual(os.environ["MKL_NUM_THREADS"], "1")

    def test_shell_beats_env_table_for_neutral_values(self):
        os.environ["OMP_NUM_THREADS"] = "8"
        self.fdp_toml('[env]\nOMP_NUM_THREADS = 4\n')
        self.setup("d3d")
        self.assertEqual(os.environ["OMP_NUM_THREADS"], "8")

    def test_overrides_apply_to_the_default_device(self):
        self.setup("d3d", PTDATA_LOC="2")
        self.assertEqual(os.environ["FDP_DEV_D3D_PTDATA_LOC"], "2")

    def test_overrides_without_a_default_raise(self):
        with self.assertRaises(ValueError):
            self.setup(PTDATA_LOC="2")

    def test_malformed_project_file_raises(self):
        from fdp.devconfig import ConfigError
        self.fdp_toml("[device\n")
        with self.assertRaises(ConfigError):
            self.setup("d3d")


class TestFileLayerOrder(_EnvBase):
    """fdp.toml > ~/.fdp/config.toml > the environment file."""

    def test_user_file_default_beats_environment_file(self):
        self.env_file('[device]\ndefault = "d3d"\n')
        self.user_file('[device]\ndefault = "devb"\n')
        self.setup()
        self.assertEqual(os.environ["FDP_DEFAULT_DEVICE"], "devb")

    def test_user_file_device_table_beats_environment_file(self):
        self.env_file('[devices.d3d]\ndefault_tree_path = "ENV"\n')
        self.user_file('[devices.d3d]\ndefault_tree_path = "USER"\n')
        self.setup("d3d")
        self.assertEqual(os.environ["FDP_DEV_D3D_default_tree_path"], "USER")

    def test_environment_file_applies_when_the_user_file_is_silent(self):
        self.env_file('[device]\ndefault = "d3d"\n'
                      '[devices.d3d]\ndefault_tree_path = "ENV"\n')
        self.user_file('[devices.devb]\ndefault_tree_path = "USER"\n')
        self.setup()
        self.assertEqual(os.environ["FDP_DEFAULT_DEVICE"], "d3d")
        self.assertEqual(os.environ["default_tree_path"], "ENV")

    def test_project_file_beats_user_file(self):
        self.user_file('[device]\ndefault = "devb"\n'
                       '[devices.d3d]\ndefault_tree_path = "USER"\n')
        self.fdp_toml('[device]\ndefault = "d3d"\n'
                      '[devices.d3d]\ndefault_tree_path = "PROJ"\n')
        self.setup()
        self.assertEqual(os.environ["FDP_DEFAULT_DEVICE"], "d3d")
        self.assertEqual(os.environ["default_tree_path"], "PROJ")


class TestNestedRuns(_EnvBase):
    def test_path_does_not_grow(self):
        self.setup("d3d")
        path = os.environ["PATH"]
        self.setup("d3d")
        self.assertEqual(os.environ["PATH"], path)

    def test_d3d_run_inside_devb_run_and_back(self):
        self.setup("d3d")
        os.environ.pop("FDP_DEFAULT_DEVICE")      # the inner run's -D decides
        self.setup("devb")
        self.assertEqual(os.environ["default_tree_path"], _DEVB)
        self.assertEqual(os.environ["FDP_STORE_ROOT"], "pelican://test/fdp-devb")
        self.setup("d3d")
        self.assertEqual(os.environ["default_tree_path"], _D3D)

    def test_other_devices_own_keys_are_removed(self):
        self.setup("d3d")
        self.assertIn("FDP_STORE_ROOT", os.environ)
        self.setup("mast")
        self.assertNotIn("FDP_STORE_ROOT", os.environ)
        self.assertNotIn("default_tree_path", os.environ)
        self.assertIn("MAST_ZARR_BASE_URL", os.environ)


class TestTokens(_EnvBase):
    def _jwt(self, lifetime=86400):
        import base64, json, time
        enc = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
        payload = json.dumps({"exp": int(time.time()) + lifetime,
                              "n": os.urandom(4).hex()}).encode()
        return f"{enc(b'{}')}.{enc(payload)}.sig"

    def _cache(self, device):
        token = self._jwt()
        cache = self._home / ".fdp" / "cache"
        cache.mkdir(exist_ok=True)
        (cache / f"{device}.token").write_text(token)
        return token

    def test_each_device_gets_its_own_cached_token(self):
        d3d, devb = self._cache("d3d"), self._cache("devb")
        self.setup("d3d")
        self.assertEqual(os.environ["FDP_DEV_D3D_BEARER_TOKEN"], d3d)
        self.assertEqual(os.environ["FDP_DEV_DEVB_BEARER_TOKEN"], devb)
        self.assertEqual(os.environ["BEARER_TOKEN"], d3d)

    def test_raw_token_is_the_default_devices(self):
        self._cache("d3d"); self._cache("devb")
        mine = self._jwt()
        os.environ["BEARER_TOKEN"] = mine
        self.setup("devb")
        self.assertEqual(os.environ["FDP_DEV_DEVB_BEARER_TOKEN"], mine)
        self.assertNotEqual(os.environ["FDP_DEV_D3D_BEARER_TOKEN"], mine)

    def test_another_devices_token_is_a_copy(self):
        d3d, devb = self._cache("d3d"), self._cache("devb")
        os.environ["BEARER_TOKEN"] = d3d
        self.setup("devb")
        self.assertEqual(os.environ["BEARER_TOKEN"], devb)

    def test_expired_env_token_falls_back_with_a_warning(self):
        cached = self._cache("d3d")
        os.environ["FDP_DEV_D3D_BEARER_TOKEN"] = self._jwt(-60)
        self.setup("d3d")
        self.assertEqual(os.environ["BEARER_TOKEN"], cached)
        self.assertTrue(any("expired" in str(w.message) for w in self.warnings))

    def test_expired_token_without_a_stored_one_is_not_passed_on(self):
        os.environ["BEARER_TOKEN"] = self._jwt(-60)
        self.setup("d3d")
        self.assertNotIn("BEARER_TOKEN", os.environ)
        self.assertNotIn("FDP_DEV_D3D_BEARER_TOKEN", os.environ)
        self.setup("d3d")
        expired = [w for w in self.warnings if "expired" in str(w.message)]
        self.assertEqual(len(expired), 1)

    def test_unexpired_file_token_beats_the_stored_one(self):
        self._cache("d3d")
        mine = self._jwt()
        self.fdp_toml(f'[devices.d3d]\nBEARER_TOKEN = "{mine}"\n')
        self.setup("d3d")
        self.assertEqual(os.environ["BEARER_TOKEN"], mine)

    def test_expired_file_token_falls_back_with_a_warning(self):
        cached = self._cache("d3d")
        stale = self._jwt(-60)
        self.fdp_toml(f'[devices.d3d]\nBEARER_TOKEN = "{stale}"\n')
        self.setup("d3d")
        self.assertEqual(os.environ["BEARER_TOKEN"], cached)
        self.assertEqual(os.environ["FDP_DEV_D3D_BEARER_TOKEN"], cached)
        msgs = [str(w.message) for w in self.warnings if "expired" in
                str(w.message)]
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("fdp.toml", msgs[0])
        self.assertNotIn(stale, msgs[0])

    def test_expired_file_token_for_another_device_falls_back(self):
        devb = self._cache("devb")
        self.fdp_toml(f'[devices.devb]\nBEARER_TOKEN = "{self._jwt(-60)}"\n')
        self.setup("d3d")
        self.assertEqual(os.environ["FDP_DEV_DEVB_BEARER_TOKEN"], devb)

    def test_expired_file_token_without_a_stored_one_is_not_passed_on(self):
        self.fdp_toml(f'[devices.d3d]\nBEARER_TOKEN = "{self._jwt(-60)}"\n')
        self.setup("d3d")
        self.assertNotIn("BEARER_TOKEN", os.environ)
        self.assertNotIn("FDP_DEV_D3D_BEARER_TOKEN", os.environ)

    def test_explicit_token_for_the_default_device(self):
        self._cache("d3d")
        explicit = self._jwt()
        self.setup("d3d", bearer_token=explicit)
        self.assertEqual(os.environ["BEARER_TOKEN"], explicit)

    def test_missing_token_warns_for_the_default_device_only(self):
        os.environ.pop("FDP_NO_AUTO_LOGIN")
        with mock.patch("fdp.auth._auto_login_allowed", return_value=False):
            self.setup("d3d")
        msgs = [str(w.message) for w in self.warnings]
        self.assertTrue(any("'d3d'" in m and "fdp login" in m for m in msgs))
        self.assertFalse(any("'devb'" in m for m in msgs))


class TestPythonApi(_EnvBase):
    def test_configure_default_device(self):
        import fdp
        fdp.configure(default_device="devb")
        self.assertEqual(os.environ["FDP_DEFAULT_DEVICE"], "devb")
        self.assertEqual(os.environ["default_tree_path"], _DEVB)

    def test_configure_device_settings_win_and_refresh_raw(self):
        import fdp
        fdp.configure(default_device="d3d")
        fdp.configure("d3d", default_tree_path="pelican://mine/~t")
        self.assertEqual(os.environ["FDP_DEV_D3D_default_tree_path"],
                         "pelican://mine/~t")
        self.assertEqual(os.environ["default_tree_path"], "pelican://mine/~t")

    def test_configure_beats_shell(self):
        import fdp
        os.environ["FDP_DEV_D3D_default_tree_path"] = "shell"
        fdp.configure("d3d", default_tree_path="python")
        self.assertEqual(os.environ["FDP_DEV_D3D_default_tree_path"], "python")

    def test_configure_unknown_device(self):
        import fdp
        with self.assertRaises(ValueError):
            fdp.configure("west", X="1")
        with self.assertRaises(ValueError):
            fdp.configure(default_device="west")

    def test_configure_vars_need_a_device(self):
        import fdp
        with self.assertRaises(TypeError):
            fdp.configure(X="1")

    def test_device_settings_changes_nothing(self):
        import fdp
        before = dict(os.environ)
        s = fdp.device_settings("devb")
        self.assertEqual(s["default_tree_path"], _DEVB)
        self.assertEqual(dict(os.environ), before)

    def test_device_settings_unknown(self):
        import fdp
        with self.assertRaises(ValueError):
            fdp.device_settings("west")

    def test_default_device(self):
        import fdp
        self.assertIsNone(fdp.default_device())
        self.fdp_toml('[device]\ndefault = "devb"\n')
        self.assertEqual(fdp.default_device(), "devb")
        from fdp.environment import default_device_source
        self.assertEqual(default_device_source(),
                         ("devb", str(self.cwd.resolve() / "fdp.toml")))


class TestCliEnvDiff(_EnvBase):
    def run_cli(self, *argv):
        import io, sys
        from contextlib import redirect_stdout
        from fdp import cli
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["fdp", *argv]), \
                redirect_stdout(buf):
            try:
                cli.main()
            except SystemExit as exc:
                self.assertIn(exc.code, (0, None))
        return buf.getvalue().splitlines()

    def test_env_prints_what_run_would_set(self):
        snapshot = dict(os.environ)
        lines = self.run_cli("-D", "d3d", "env")
        import shlex
        self.assertIn(f"export default_tree_path={shlex.quote(_D3D)}", lines)
        self.assertIn("export FDP_DEFAULT_DEVICE=d3d", lines)
        self.assertTrue(any(l.startswith("export FDP_DEV_DEVB_") for l in lines))
        os.environ.clear(); os.environ.update(snapshot)
        from fdp.environment import setup_environment
        setup_environment("d3d")
        expected = {k for k, v in os.environ.items() if snapshot.get(k) != v}
        printed = {l.split("=", 1)[0][len("export "):]
                   for l in lines if l.startswith("export ")}
        self.assertEqual(printed, expected)

    def test_env_unsets_another_devices_copies(self):
        from fdp.environment import setup_environment
        setup_environment("d3d")
        os.environ.pop("FDP_DEFAULT_DEVICE")
        lines = self.run_cli("-D", "mast", "env")
        self.assertIn("unset default_tree_path", lines)

    def test_explicit_catalog_is_printed_even_when_unchanged(self):
        stamp = "catalog_20260907T232802Z"
        os.environ["FDP_STORE_CATALOG"] = stamp
        lines = self.run_cli("-D", "d3d", "env", "--catalog", stamp)
        self.assertEqual(
            [l for l in lines if "FDP_STORE_CATALOG" in l],
            [f"export FDP_STORE_CATALOG={stamp}"])

    def test_catalog_latest_prints_the_stamp_even_when_unchanged(self):
        stamp = "catalog_20260907T232802Z"
        os.environ["FDP_STORE_CATALOG"] = stamp
        os.environ["FDP_STORE_ROOT"] = "pelican://example.org:443/fdp-d3d"
        with mock.patch("fdp.catalog_pin._newest", return_value=stamp):
            lines = self.run_cli("-D", "d3d", "env", "--catalog", "latest")
        self.assertEqual(
            [l for l in lines if "FDP_STORE_CATALOG" in l],
            [f"export FDP_STORE_CATALOG={stamp}"])
        self.assertFalse(any("latest" in l for l in lines), lines)

    def test_unchanged_catalog_without_the_flag_is_not_printed(self):
        os.environ["FDP_STORE_CATALOG"] = "catalog_20260907T232802Z"
        lines = self.run_cli("-D", "d3d", "env")
        self.assertFalse(any("FDP_STORE_CATALOG" in l for l in lines), lines)

    def test_device_use_overrides_an_environment_file_default(self):
        from fdp.devices import explicit_device_name
        self.env_file('[device]\ndefault = "devb"\n')
        lines = self.run_cli("device", "use", "d3d")
        self.assertFalse(any("overrides" in l for l in lines), lines)
        self.assertEqual(explicit_device_name(), "d3d")

    def test_device_use_notes_an_overriding_project_file(self):
        self.fdp_toml('[device]\ndefault = "devb"\n')
        lines = self.run_cli("device", "use", "d3d")
        self.assertTrue(any("fdp.toml" in l and "overrides" in l
                            for l in lines), lines)


if __name__ == "__main__":
    unittest.main()
