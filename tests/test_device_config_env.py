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


if __name__ == "__main__":
    unittest.main()
