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

"""A selected device gets its own environment (toksearch_d3d#48).

Two ways another device's values used to win: a device package writing its
env into os.environ when fdp imported its catalog entry point, and a value
inherited from an earlier ``fdp env``/``fdp run`` for another device.
"""

import os
import unittest
import warnings
from unittest import mock

from test_capabilities import (CatalogFixture, _D3D_YAML, _DEVB_YAML,
                               _MAST_YAML, make_ep)

_D3D_TREE = "pelican://test/fdp-d3d/mds/~t"


def _tree_path(handle_name):
    from fdp.devices import _resolve_device_handle
    from fdp.environment import build_device_config
    return build_device_config(_resolve_device_handle(handle_name))["default_tree_path"]


class _Base(CatalogFixture):
    YAMLS = (("d3d", _D3D_YAML), ("devb", _DEVB_YAML), ("mast", _MAST_YAML))

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"PATH": os.environ["PATH"],
                                           "FDP_NO_AUTO_LOGIN": "1"},
                              clear=True)
        env.start()
        self.addCleanup(env.stop)
        for key in ("default_tree_path", "FDP_STORE_ROOT", "FDP_TEST_LEAK",
                    "BEARER_TOKEN", "OMP_NUM_THREADS"):
            os.environ.pop(key, None)
        self.cwd = self._home / "work"
        self.cwd.mkdir()
        old = os.getcwd()
        os.chdir(self.cwd)
        self.addCleanup(os.chdir, old)
        envfile = mock.patch("fdp.devconfig.env_file_path",
                             return_value=self._home / "no-env-file.toml")
        envfile.start()
        self.addCleanup(envfile.stop)
        w = warnings.catch_warnings()
        w.__enter__()
        self.addCleanup(w.__exit__, None, None, None)
        warnings.simplefilter("ignore")

    def setup(self, device=None):
        from fdp.environment import setup_environment
        setup_environment(device)


class TestDiscoveryLeavesEnvironmentAlone(_Base):
    """Loading an entry point that writes os.environ, as toksearch_d3d's
    import did, must not change the environment fdp goes on to build."""

    def setUp(self):
        super().setUp()

        def leaky_load():
            os.environ["default_tree_path"] = _D3D_TREE
            os.environ["FDP_TEST_LEAK"] = "1"
            return make_ep("d3d", _D3D_YAML).load()

        eps = [make_ep("d3d", _D3D_YAML), make_ep("devb", _DEVB_YAML)]
        eps[0].load.side_effect = leaky_load
        patch = mock.patch("fdp.catalog.entry_points", return_value=eps)
        patch.start()
        self.addCleanup(patch.stop)
        self._reset_catalog_cache()

    def test_discovery_restores_environment(self):
        from fdp.catalog import catalog
        catalog.names()
        self.assertNotIn("default_tree_path", os.environ)
        self.assertNotIn("FDP_TEST_LEAK", os.environ)

    def test_discovery_restores_a_value_it_changed(self):
        os.environ["default_tree_path"] = "mine"
        from fdp.catalog import catalog
        catalog.names()
        self.assertEqual(os.environ["default_tree_path"], "mine")

    def test_selected_device_gets_its_own_tree_path(self):
        self.setup("devb")
        self.assertEqual(os.environ["default_tree_path"], _tree_path("devb"))


class TestSelectedDeviceReplacesAnotherDevicesValues(_Base):

    def _jwt(self):
        import base64, json, time
        enc = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
        payload = json.dumps({"exp": int(time.time()) + 86400,
                              "n": os.urandom(4).hex()}).encode()
        return f"{enc(b'{}')}.{enc(payload)}.sig"

    def _cache_token(self, device):
        token = self._jwt()
        cache = self._home / ".fdp" / "cache"
        cache.mkdir(exist_ok=True)
        (cache / f"{device}.token").write_text(token)
        return token

    def test_inherited_token_of_another_device_is_replaced(self):
        d3d_token = self._cache_token("d3d")
        devb_token = self._cache_token("devb")
        os.environ["BEARER_TOKEN"] = d3d_token
        self.setup("devb")
        self.assertEqual(os.environ["BEARER_TOKEN"], devb_token)

    def test_users_own_token_still_wins(self):
        self._cache_token("d3d")
        self._cache_token("devb")
        mine = self._jwt()
        os.environ["BEARER_TOKEN"] = mine
        self.setup("devb")
        self.assertEqual(os.environ["BEARER_TOKEN"], mine)

    def test_key_only_another_device_sets_is_removed(self):
        os.environ["FDP_STORE_ROOT"] = "pelican://test/fdp-d3d"
        self.setup("mast")
        self.assertNotIn("FDP_STORE_ROOT", os.environ)

    def test_key_both_devices_set_alike_is_kept(self):
        from fdp.devices import _resolve_device_handle
        from fdp.environment import build_device_config
        shared = build_device_config(_resolve_device_handle("d3d"))["OMP_NUM_THREADS"]
        os.environ["OMP_NUM_THREADS"] = shared
        self.setup("devb")
        self.assertEqual(os.environ["OMP_NUM_THREADS"], shared)

    def test_inherited_value_from_another_device_is_replaced(self):
        os.environ["default_tree_path"] = _tree_path("d3d")
        os.environ["FDP_STORE_ROOT"] = "pelican://test/fdp-d3d"
        self.setup("devb")
        self.assertEqual(os.environ["default_tree_path"], _tree_path("devb"))
        self.assertEqual(os.environ["FDP_STORE_ROOT"], "pelican://test/fdp-devb")

    def test_default_device_variable_counts_as_a_selection(self):
        os.environ["default_tree_path"] = _tree_path("d3d")
        os.environ["FDP_DEFAULT_DEVICE"] = "devb"
        self.setup()
        self.assertEqual(os.environ["default_tree_path"], _tree_path("devb"))

    def test_users_own_value_still_wins(self):
        os.environ["default_tree_path"] = "pelican://elsewhere/mine/~t"
        self.setup("devb")
        self.assertEqual(os.environ["default_tree_path"],
                         "pelican://elsewhere/mine/~t")

    def test_without_a_selection_nothing_raw_is_written(self):
        os.environ["default_tree_path"] = _tree_path("d3d")
        self.setup()     # several devices, no default
        self.assertEqual(os.environ["FDP_DEV_D3D_default_tree_path"],
                         _tree_path("d3d"))
        self.assertNotIn("default_tree_path", os.environ)  # a d3d copy


if __name__ == "__main__":
    unittest.main()
