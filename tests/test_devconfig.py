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


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class TestReadLayer(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)

    def test_missing_file_is_no_layer(self):
        from fdp.devconfig import read_layer
        self.assertIsNone(read_layer(self.dir / "absent.toml"))

    def test_reads_all_three_tables(self):
        from fdp.devconfig import read_layer
        p = _write(self.dir / "fdp.toml", """
[device]
default = "d3d"
[env]
OMP_NUM_THREADS = 4
FLAG = true
[devices.cmod]
default_tree_path = "pelican://x"
""")
        layer = read_layer(p)
        self.assertEqual(layer.source, str(p))
        self.assertEqual(layer.default, "d3d")
        self.assertEqual(layer.env, {"OMP_NUM_THREADS": "4", "FLAG": "true"})
        self.assertEqual(layer.devices,
                         {"cmod": {"default_tree_path": "pelican://x"}})

    def test_other_tables_are_ignored(self):
        from fdp.devconfig import read_layer
        p = _write(self.dir / "config.toml", '[llm]\nbackend = "x"\n')
        layer = read_layer(p)
        self.assertIsNone(layer.default)
        self.assertEqual((layer.env, layer.devices), ({}, {}))

    def test_malformed_toml_names_the_file(self):
        from fdp.devconfig import ConfigError, read_layer
        p = _write(self.dir / "fdp.toml", "[device\n")
        with self.assertRaises(ConfigError) as cm:
            read_layer(p)
        self.assertIn(str(p), str(cm.exception))

    def test_unsupported_value_names_file_and_key(self):
        from fdp.devconfig import ConfigError, read_layer
        p = _write(self.dir / "fdp.toml", "[devices.cmod]\nX = [1, 2]\n")
        with self.assertRaises(ConfigError) as cm:
            read_layer(p)
        self.assertIn("devices.cmod.X", str(cm.exception))
        self.assertIn(str(p), str(cm.exception))

    def test_false_becomes_false(self):
        from fdp.devconfig import read_layer
        p = _write(self.dir / "fdp.toml", "[env]\nX = false\n")
        self.assertEqual(read_layer(p).env, {"X": "false"})

    def test_invalid_variable_name_is_an_error(self):
        from fdp.devconfig import ConfigError, read_layer
        for text in ('[env]\n"A=B" = 1\n', '[devices.d3d]\n"" = 1\n'):
            p = _write(self.dir / "fdp.toml", text)
            with self.assertRaises(ConfigError):
                read_layer(p)

    def test_non_table_device_entry_is_an_error(self):
        from fdp.devconfig import ConfigError, read_layer
        p = _write(self.dir / "fdp.toml", "[devices]\nx = 1\n")
        with self.assertRaises(ConfigError):
            read_layer(p)

    def test_empty_default_is_an_error(self):
        from fdp.devconfig import ConfigError, read_layer
        p = _write(self.dir / "fdp.toml", '[device]\ndefault = ""\n')
        with self.assertRaises(ConfigError):
            read_layer(p)


class TestFindProjectFile(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()

    def find(self, start):
        from fdp.devconfig import find_project_file
        return find_project_file(start, self.home)

    def test_first_file_walking_up_wins(self):
        repo = self.home / "repo"
        (repo / ".git").mkdir(parents=True)
        outer = _write(repo / "fdp.toml", "")
        inner = _write(repo / "sub" / "fdp.toml", "")
        self.assertEqual(self.find(repo / "sub"), inner)
        (repo / "other").mkdir()
        self.assertEqual(self.find(repo / "other"), outer)

    def test_stops_at_the_repository_root(self):
        _write(self.home / "fdp.toml", "")
        repo = self.home / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "sub").mkdir()
        self.assertIsNone(self.find(repo / "sub"))

    def test_git_file_marks_a_worktree_root(self):
        _write(self.home / "fdp.toml", "")
        wt = self.home / "wt"
        _write(wt / ".git", "gitdir: elsewhere\n")
        self.assertIsNone(self.find(wt))

    def test_stops_at_home_outside_a_repository(self):
        _write(self.root / "fdp.toml", "")
        (self.home / "a" / "b").mkdir(parents=True)
        self.assertIsNone(self.find(self.home / "a" / "b"))
        found = _write(self.home / "fdp.toml", "")
        self.assertEqual(self.find(self.home / "a" / "b"), found)

    def test_repository_above_home_stops_at_home(self):
        (self.root / ".git").mkdir()
        _write(self.root / "fdp.toml", "")
        (self.home / "a").mkdir()
        self.assertIsNone(self.find(self.home / "a"))

    def test_dotfiles_repository_at_home(self):
        (self.home / ".git").mkdir()
        found = _write(self.home / "fdp.toml", "")
        (self.home / "a").mkdir()
        self.assertEqual(self.find(self.home / "a"), found)

    def test_a_directory_named_fdp_toml_is_skipped(self):
        (self.home / "a" / "fdp.toml").mkdir(parents=True)
        found = _write(self.home / "fdp.toml", "")
        self.assertEqual(self.find(self.home / "a"), found)

    def test_outside_repo_and_home_only_the_start_directory(self):
        other = self.root / "elsewhere" / "deep"
        other.mkdir(parents=True)
        _write(self.root / "elsewhere" / "fdp.toml", "")
        self.assertIsNone(self.find(other))
        here = _write(other / "fdp.toml", "")
        self.assertEqual(self.find(other), here)


class TestFileLayers(unittest.TestCase):
    def test_deleted_cwd_skips_the_project_file(self):
        from unittest import mock
        from fdp.devconfig import file_layers
        with tempfile.TemporaryDirectory() as td, \
                mock.patch("pathlib.Path.cwd",
                           side_effect=FileNotFoundError("gone")):
            self.assertEqual(file_layers(home=Path(td), prefix_dir=Path(td)),
                             [])

    def test_priority_order_project_env_user(self):
        from fdp.devconfig import file_layers
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home, prefix_dir = root / "home", root / "env"
            project = home / "proj"
            (project / ".git").mkdir(parents=True)
            p = _write(project / "fdp.toml", '[device]\ndefault = "a"\n')
            e = _write(prefix_dir / "etc" / "fdp" / "config.toml",
                       '[device]\ndefault = "b"\n')
            u = _write(home / ".fdp" / "config.toml",
                       '[device]\ndefault = "c"\n')
            layers = file_layers(cwd=project, home=home,
                                 prefix_dir=prefix_dir)
        self.assertEqual([l.source for l in layers], [str(p), str(e), str(u)])


if __name__ == "__main__":
    unittest.main()
