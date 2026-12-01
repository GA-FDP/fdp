# Copyright 2024 General Atomics
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for fdp.environment.setup_environment."""

import base64 as _b64
import json as _json
import os
import tempfile
import time as _time
import unittest
import warnings
from pathlib import Path
from unittest import mock

from test_capabilities import CatalogFixture


def _unexpired_jwt(lifetime=86400):
    h = _b64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    p = _b64.urlsafe_b64encode(
        _json.dumps({"exp": int(_time.time()) + lifetime}).encode()
    ).rstrip(b"=").decode()
    return f"{h}.{p}.sig"

from fdp.environment import (
    apply_environment,
    setup_environment,
    _generic_config,
)


# Minimal catalog YAML for a fake d3d test tokamak.
_D3D_TEST_YAML = """\
schema_version: 1
name: d3d
description: test d3d
locators:
  - kind: mds_tree
    name: main
    transport: pelican
    search_path: [pelican://test/fdp-d3d/mds/~t]
    auth: { kind: bearer_token, env: BEARER_TOKEN }
  - kind: ptdata_indexed
    name: main
    transport: pelican
    index_dir: pelican://test/fdp-d3d/idx
    auth: { kind: bearer_token, env: BEARER_TOKEN }
  - kind: sql
    name: d3drdb
    driver: mssql
    host: d3drdb.gat.com
    database: d3drdb
    tdsver: "7.0"
"""


def _make_catalog_ep(name: str, yaml_text: str):
    """Create a mock entry-point that returns a Traversable-like source."""
    src = mock.MagicMock()
    src.read_text.return_value = yaml_text
    ep = mock.MagicMock()
    ep.name = name
    ep.load.return_value = src
    return ep


class TestApplyEnvironment(unittest.TestCase):
    def test_setdefault_semantics_for_most_keys(self):
        env = {"FOO": "preserved"}
        apply_environment({"FOO": "new", "BAR": "added", "PATH": "p"}, env)
        self.assertEqual(env["FOO"], "preserved")
        self.assertEqual(env["BAR"], "added")

    def test_path_is_overwritten(self):
        env = {"PATH": "old"}
        apply_environment({"PATH": "new"}, env)
        self.assertEqual(env["PATH"], "new")


class TestSetupEnvironment(unittest.TestCase):
    def setUp(self):
        # Save / clear FDP-related env vars so tests are isolated.
        self._saved = {}
        for k in ("BEARER_TOKEN", "XRDCP_ALLOW_HTTP", "default_tree_path",
                  "PTDATA_JSON_INDEX_DIR", "FDP_DEFAULT_DEVICE",
                  "TDSVER", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS",
                  "OMP_NUM_THREADS", "XRD_PELICANUSEAUTHHEADERS",
                  "XRD_CURLDISABLEPREFETCH", "XRD_PLUGINCONFDIR",
                  "X509_CERT_FILE", "MDS_PATH", "PTDATA_LOC",
                  "PTDATA_LIBRARY", "PTDATA_PLUGIN_LIB", "PTD3D_LIBRARY"):
            self._saved[k] = os.environ.pop(k, None)
        # Patch the catalog entry points to provide a fake d3d tokamak.
        ep = _make_catalog_ep("d3d", _D3D_TEST_YAML)
        self._cat_patch = mock.patch("fdp.catalog.entry_points",
                                      return_value=[ep])
        self._cat_patch.start()
        # Reset catalog cache so the patch takes effect.
        from fdp.catalog import catalog as _cat
        _cat._cache = None

    def tearDown(self):
        self._cat_patch.stop()
        from fdp.catalog import catalog as _cat
        _cat._cache = None
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)

    def test_generic_keys_applied(self):
        setup_environment(bearer_token="dummy")
        self.assertEqual(os.environ.get("XRDCP_ALLOW_HTTP"), "true")
        self.assertEqual(os.environ.get("MKL_NUM_THREADS"), "1")
        self.assertEqual(os.environ.get("TDSVER"), "7.0")

    def test_device_keys_applied(self):
        setup_environment(bearer_token="dummy")
        self.assertIn("default_tree_path", os.environ)
        self.assertIn("fdp-d3d", os.environ["default_tree_path"])

    def test_explicit_overrides_win(self):
        setup_environment(
            bearer_token="dummy",
            TDSVER="9.9",
        )
        self.assertEqual(os.environ["TDSVER"], "9.9")

    def test_bearer_token_arg_wins(self):
        setup_environment(bearer_token="explicit-token")
        self.assertEqual(os.environ["BEARER_TOKEN"], "explicit-token")

    def test_bearer_token_from_file(self):
        token = _unexpired_jwt()
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".fdp").mkdir()
            (home / ".fdp" / "token").write_text(token + "\n")
            with mock.patch.object(Path, "home", return_value=home):
                os.environ.pop("BEARER_TOKEN", None)
                setup_environment()
            self.assertEqual(os.environ["BEARER_TOKEN"], token)

    def test_device_by_name(self):
        setup_environment(device="d3d", bearer_token="dummy")
        self.assertIn("fdp-d3d", os.environ["default_tree_path"])

    def test_no_devices_installed_raises(self):
        # With no contributors in the catalog, setup_environment should raise.
        self._cat_patch.stop()
        from fdp.catalog import catalog as _cat
        _cat._cache = None
        try:
            with mock.patch("fdp.catalog.entry_points", return_value=[]):
                _cat._cache = None
                with self.assertRaises(ValueError):
                    setup_environment(bearer_token="dummy")
        finally:
            # Re-start the patch so tearDown's stop() matches a start().
            ep = _make_catalog_ep("d3d", _D3D_TEST_YAML)
            self._cat_patch = mock.patch("fdp.catalog.entry_points",
                                          return_value=[ep])
            self._cat_patch.start()
            from fdp.catalog import catalog as _cat
            _cat._cache = None

    def test_warns_when_the_token_is_about_to_expire(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".fdp" / "cache").mkdir(parents=True)
            (home / ".fdp" / "cache" / "d3d.token").write_text(
                _unexpired_jwt(lifetime=3600))
            with mock.patch.object(Path, "home", return_value=home):
                os.environ.pop("BEARER_TOKEN", None)
                with self.assertWarnsRegex(UserWarning, "expires in"):
                    setup_environment()

    def test_warns_when_bearer_device_has_no_token(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".fdp").mkdir()
            with mock.patch.object(Path, "home", return_value=home):
                os.environ.pop("BEARER_TOKEN", None)
                with self.assertWarns(UserWarning):
                    setup_environment()

    def test_no_warn_when_opted_out(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".fdp").mkdir()
            with mock.patch.object(Path, "home", return_value=home):
                os.environ.pop("BEARER_TOKEN", None)
                os.environ["FDP_NO_AUTO_LOGIN"] = "1"
                self.addCleanup(os.environ.pop, "FDP_NO_AUTO_LOGIN", None)
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    setup_environment()
                self.assertEqual(
                    [w for w in caught if issubclass(w.category, UserWarning)],
                    [])

    def test_auto_login_sets_token_end_to_end(self):
        token = _unexpired_jwt()
        from fdp import auth

        def fake_login(handle, write=False):
            cache = Path.home() / ".fdp" / "cache"
            cache.mkdir(parents=True, exist_ok=True)
            (cache / f"{handle.schema.name}.token").write_text(token)
            return auth.CachedToken(handle.schema.name, "read",
                                    auth.decode_exp(token))

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".fdp").mkdir()
            with mock.patch.object(Path, "home", return_value=home):
                os.environ.pop("BEARER_TOKEN", None)
                with mock.patch("fdp.auth.login", side_effect=fake_login), \
                     mock.patch("fdp.auth._auto_login_allowed",
                                return_value=True):
                    setup_environment(auto_login=True)
                self.assertEqual(os.environ["BEARER_TOKEN"], token)


_MAST_TEST_YAML = """\
schema_version: 1
name: mast
description: test mast
locators:
  - kind: zarr_store
    name: main
    protocol: s3
    base_url: s3://mast/level2/shots
    endpoint: https://s3.echo.stfc.ac.uk
    auth: { kind: none }
  - kind: http_catalog
    name: metadata
    base_url: https://mastapp.site
    shots_path: parquet/level2/shots
    signals_path: parquet/level2/signals
    auth: { kind: none }
"""


class TestGenericConfigParity(unittest.TestCase):
    """Pin the exact set of generic env keys emitted for a full d3d-like
    device (mds_tree + ptdata_indexed + sql, all over pelican transport).
    Guards against a generic var being accidentally dropped or added."""

    _EXPECTED_GENERIC_KEYS = {
        "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS", "OMP_NUM_THREADS", "PATH",
        "XRDCP_ALLOW_HTTP", "XRD_PELICANUSEAUTHHEADERS",
        "XRD_CURLDISABLEPREFETCH", "XRD_PLUGINCONFDIR", "X509_CERT_FILE",
        "MDS_PATH", "PTDATA_LOC", "PTDATA_LIBRARY", "PTDATA_PLUGIN_LIB",
        "PTD3D_LIBRARY", "TDSVER",
    }

    def setUp(self):
        ep = _make_catalog_ep("d3d", _D3D_TEST_YAML)
        self._cat_patch = mock.patch("fdp.catalog.entry_points",
                                     return_value=[ep])
        self._cat_patch.start()
        from fdp.catalog import catalog as _cat
        _cat._cache = None

    def tearDown(self):
        self._cat_patch.stop()
        from fdp.catalog import catalog as _cat
        _cat._cache = None

    def test_generic_keys_exact(self):
        from fdp.catalog import catalog
        handle = catalog["d3d"]
        self.assertEqual(
            set(_generic_config(handle).keys()),
            self._EXPECTED_GENERIC_KEYS,
        )

    def _mds_path_in(self, env_dir):
        from fdp.catalog import catalog
        with mock.patch("fdp.environment.sys.executable",
                        str(env_dir / "bin" / "python")):
            return _generic_config(catalog["d3d"])["MDS_PATH"]

    def test_mds_path_is_env_tdi_without_site_tdi(self):
        with tempfile.TemporaryDirectory() as d:
            env_dir = Path(d)
            self.assertEqual(self._mds_path_in(env_dir), str(env_dir / "tdi"))

    def test_site_tdi_comes_before_env_tdi(self):
        with tempfile.TemporaryDirectory() as d:
            env_dir = Path(d)
            site = env_dir / "share" / "fdp" / "tdi"
            site.mkdir(parents=True)
            self.assertEqual(self._mds_path_in(env_dir),
                             f"{site};{env_dir / 'tdi'}")

    def test_ptdata_library_suffix_follows_platform(self):
        from fdp.catalog import catalog
        handle = catalog["d3d"]
        for platform, ext in (("linux", ".so"), ("darwin", ".dylib")):
            with self.subTest(platform=platform), \
                    mock.patch("fdp.environment.sys.platform", platform):
                config = _generic_config(handle)
                self.assertEqual(Path(config["PTDATA_LIBRARY"]).name, f"libd3{ext}")
                self.assertEqual(Path(config["PTDATA_PLUGIN_LIB"]).name,
                                 f"libjson_index_plugin{ext}")
                self.assertEqual(Path(config["PTD3D_LIBRARY"]).name, f"libptd3d{ext}")


class TestMastCleanEnv(unittest.TestCase):
    """A public, no-XRootD/no-token device gets a clean env."""

    _XROOTD_PTDATA_KEYS = (
        "XRDCP_ALLOW_HTTP", "XRD_PELICANUSEAUTHHEADERS",
        "XRD_CURLDISABLEPREFETCH", "XRD_PLUGINCONFDIR", "X509_CERT_FILE",
        "PTDATA_LOC", "PTDATA_LIBRARY", "PTDATA_PLUGIN_LIB", "PTD3D_LIBRARY",
        "MDS_PATH", "TDSVER", "default_tree_path", "PTDATA_JSON_INDEX_DIR",
    )

    def setUp(self):
        self._saved = {}
        for k in self._XROOTD_PTDATA_KEYS + (
            "BEARER_TOKEN", "FDP_DEFAULT_DEVICE",
            "MKL_NUM_THREADS", "OMP_NUM_THREADS", "NUMEXPR_NUM_THREADS",
            "MAST_ZARR_BASE_URL", "MAST_ZARR_PROTOCOL", "MAST_ZARR_ENDPOINT",
            "MAST_ZARR_FILE_NAME_FORMAT", "MAST_CATALOG_URL",
            "MAST_CATALOG_SHOTS_PATH", "MAST_CATALOG_SIGNALS_PATH",
        ):
            self._saved[k] = os.environ.pop(k, None)
        ep = _make_catalog_ep("mast", _MAST_TEST_YAML)
        self._cat_patch = mock.patch("fdp.catalog.entry_points",
                                     return_value=[ep])
        self._cat_patch.start()
        from fdp.catalog import catalog as _cat
        _cat._cache = None

    def tearDown(self):
        self._cat_patch.stop()
        from fdp.catalog import catalog as _cat
        _cat._cache = None
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)

    def test_no_xrootd_ptdata_mds_sql_vars(self):
        setup_environment()
        for k in self._XROOTD_PTDATA_KEYS:
            self.assertNotIn(k, os.environ, f"{k} should not be set for mast")

    def test_universal_vars_present(self):
        setup_environment()
        self.assertEqual(os.environ.get("MKL_NUM_THREADS"), "1")
        self.assertIn("PATH", os.environ)

    def test_mast_vars_emitted(self):
        setup_environment()
        self.assertEqual(os.environ["MAST_ZARR_BASE_URL"],
                         "s3://mast/level2/shots")
        self.assertEqual(os.environ["MAST_ZARR_PROTOCOL"], "s3")
        self.assertEqual(os.environ["MAST_ZARR_ENDPOINT"],
                         "https://s3.echo.stfc.ac.uk")
        self.assertEqual(os.environ["MAST_CATALOG_URL"],
                         "https://mastapp.site")
        self.assertEqual(os.environ["MAST_CATALOG_SHOTS_PATH"],
                         "parquet/level2/shots")

    def test_no_bearer_token_and_no_warning(self):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("error")  # any warning -> test failure
            setup_environment()
        self.assertNotIn("BEARER_TOKEN", os.environ)


_PTDATA_PATTERN_YAML = """\
schema_version: 1
name: t
description: test ptdata pattern
locators:
  - kind: ptdata_indexed
    name: main
    transport: pelican
    index_dir: pelican://h/ns/idx
    index_pattern: "json_indexes_*"
    auth: { kind: bearer_token, env: BEARER_TOKEN }
"""


class TestPtDataIndexPatternEnv(unittest.TestCase):
    """_tokamak_env emits PTDATA_JSON_INDEX_PATTERN iff the locator has one."""

    def _env_for(self, yaml_text):
        from fdp.environment import _tokamak_env
        from fdp.catalog import catalog as _cat
        ep = _make_catalog_ep("t", yaml_text)
        with mock.patch("fdp.catalog.entry_points", return_value=[ep]):
            _cat._cache = None
            try:
                return _tokamak_env(_cat["t"])
            finally:
                _cat._cache = None

    def test_emits_pattern_when_set(self):
        env = self._env_for(_PTDATA_PATTERN_YAML)
        self.assertEqual(env["PTDATA_JSON_INDEX_DIR"], "pelican://h/ns/idx")
        self.assertEqual(env["PTDATA_JSON_INDEX_PATTERN"], "json_indexes_*")

    def test_omits_pattern_when_unset(self):
        yaml_no_pattern = _PTDATA_PATTERN_YAML.replace(
            '    index_pattern: "json_indexes_*"\n', "")
        env = self._env_for(yaml_no_pattern)
        self.assertTrue(env["PTDATA_JSON_INDEX_DIR"].endswith("idx"))
        self.assertNotIn("PTDATA_JSON_INDEX_PATTERN", env)


_MDSIP_YAML = """\
schema_version: 1
name: d3d
description: test d3d with an mdsip relay
locators:
  - kind: mds_tree
    name: main
    transport: pelican
    search_path:
      - pelican://test:443/fdp-d3d/codes/~t
      - pelican://test:443/fdp-d3d/shots/~t
    auth: { kind: bearer_token, env: BEARER_TOKEN }
  - kind: mdsip
    name: main
    url: fdp://origin.example:8443/mdsip
    auth: { kind: bearer_token, env: BEARER_TOKEN }
"""

_NO_MDSIP_YAML = """\
schema_version: 1
name: cmod
description: test cmod, tree files only
locators:
  - kind: mds_tree
    name: main
    transport: pelican
    search_path: [pelican://test:443/fdp-cmod/~t]
"""


class TestMdsipLocator(CatalogFixture):
    YAMLS = (("d3d", _MDSIP_YAML), ("cmod", _NO_MDSIP_YAML))

    def _env(self, name):
        from fdp.catalog import catalog
        from fdp.environment import _tokamak_env
        return _tokamak_env(catalog[name])

    def test_mdsip_locator_exports_its_url(self):
        self.assertEqual(self._env("d3d")["FDP_MDSIP_URL"],
                         "fdp://origin.example:8443/mdsip")

    def test_no_mdsip_locator_no_url(self):
        self.assertNotIn("FDP_MDSIP_URL", self._env("cmod"))

    def test_tree_path_is_one_entry_per_server(self):
        self.assertEqual(
            self._env("d3d")["default_tree_path"],
            "pelican://test:443::/fdp-d3d/codes/~t|/fdp-d3d/shots/~t")
        self.assertEqual(self._env("cmod")["default_tree_path"],
                         "pelican://test:443::/fdp-cmod/~t")


if __name__ == "__main__":
    unittest.main()
