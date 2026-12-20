# tests/test_devconfig.py
# Copyright 2024 General Atomics
# Licensed under the Apache License, Version 2.0.
"""fdp.devconfig: pure layered device configuration."""

import os
import tempfile
import unittest
from pathlib import Path


class TestPrefix(unittest.TestCase):
    def test_upper_cases_the_name(self):
        from fdp.devconfig import prefix
        self.assertEqual(prefix("cmod"), "FDP_DEV_CMOD_")

    def test_maps_other_characters_to_underscore(self):
        from fdp.devconfig import prefix
        self.assertEqual(prefix("west-7.x"), "FDP_DEV_WEST_7_X_")


class TestParseDevEnv(unittest.TestCase):
    def test_splits_device_and_variable_verbatim(self):
        from fdp.devconfig import parse_dev_env
        env = {"FDP_DEV_CMOD_default_tree_path": "p",
               "FDP_DEV_D3D_BEARER_TOKEN": "t", "HOME": "/h"}
        self.assertEqual(parse_dev_env(env, ["cmod", "d3d"]),
                         {"cmod": {"default_tree_path": "p"},
                          "d3d": {"BEARER_TOKEN": "t"}})

    def test_longest_device_name_wins(self):
        from fdp.devconfig import parse_dev_env
        env = {"FDP_DEV_C_MOD_X": "1"}
        self.assertEqual(parse_dev_env(env, ["c", "c_mod"]),
                         {"c": {}, "c_mod": {"X": "1"}})

    def test_unknown_device_is_ignored(self):
        from fdp.devconfig import parse_dev_env
        self.assertEqual(parse_dev_env({"FDP_DEV_WEST_X": "1"}, ["d3d"]),
                         {"d3d": {}})

    def test_names_with_the_same_prefix_are_an_error(self):
        from fdp.devconfig import ConfigError, parse_dev_env
        with self.assertRaises(ConfigError) as cm:
            parse_dev_env({}, ["c-mod", "c_mod"])
        self.assertIn("FDP_DEV_C_MOD_", str(cm.exception))

    def test_bare_prefix_is_ignored(self):
        from fdp.devconfig import parse_dev_env
        self.assertEqual(parse_dev_env({"FDP_DEV_D3D_": "1"}, ["d3d"]),
                         {"d3d": {}})


if __name__ == "__main__":
    unittest.main()
