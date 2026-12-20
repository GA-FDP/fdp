# tests/test_devconfig.py
# Copyright 2024 General Atomics
# Licensed under the Apache License, Version 2.0.
"""fdp.devconfig: pure layered device configuration."""

import os
import tempfile
import unittest
from pathlib import Path

from fdp.devconfig import Layer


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

    def test_names_a_shell_cannot_export_are_errors(self):
        from fdp.devconfig import ConfigError, read_layer
        for table in ("env", "devices.d3d"):
            for key in ("1X", "A B", "A-B", "A.B", "X\\u00e9"):
                with self.subTest(table=table, key=key):
                    p = _write(self.dir / "fdp.toml", f'[{table}]\n"{key}" = 1\n')
                    with self.assertRaises(ConfigError) as cm:
                        read_layer(p)
                    self.assertIn(str(p), str(cm.exception))
                    self.assertIn(f"[{table}]", str(cm.exception))

    def test_shell_names_of_any_case_are_accepted(self):
        from fdp.devconfig import read_layer
        p = _write(self.dir / "fdp.toml",
                   '[devices.d3d]\ndefault_tree_path = "x"\n_A1 = "y"\n'
                   'MDS_PATH = "z"\n')
        self.assertEqual(read_layer(p).devices["d3d"],
                         {"default_tree_path": "x", "_A1": "y", "MDS_PATH": "z"})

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


BASES = {
    "d3d": {"default_tree_path": "D3D-TREE", "FDP_MDSIP_URL": "D3D-RELAY",
            "BEARER_TOKEN": "D3D-TOKEN"},
    "cmod": {"default_tree_path": "CMOD-TREE", "BEARER_TOKEN": "CMOD-TOKEN"},
}
TOKENS = {"d3d": "BEARER_TOKEN", "cmod": "BEARER_TOKEN"}


def _resolve(env=None, layers=(), bases=None):
    from fdp.devconfig import resolve
    return resolve(env or {}, {k: dict(v) for k, v in (bases or BASES).items()},
                   list(layers), TOKENS)


class TestDefaultDevice(unittest.TestCase):
    def test_env_var_wins(self):
        r = _resolve({"FDP_DEFAULT_DEVICE": "cmod"},
                     [Layer("f", default="d3d")])
        self.assertEqual((r.default, r.default_source),
                         ("cmod", "FDP_DEFAULT_DEVICE"))

    def test_first_file_layer_with_a_default(self):
        r = _resolve(layers=[Layer("p"), Layer("e", default="d3d"),
                             Layer("u", default="cmod")])
        self.assertEqual((r.default, r.default_source), ("d3d", "e"))

    def test_sole_device_is_the_default(self):
        r = _resolve(bases={"d3d": BASES["d3d"]})
        self.assertEqual(r.default, "d3d")

    def test_several_devices_and_no_default(self):
        self.assertIsNone(_resolve().default)

    def test_uninstalled_default_names_its_source(self):
        from fdp.devconfig import ConfigError
        with self.assertRaises(ConfigError) as cm:
            _resolve(layers=[Layer("/p/fdp.toml", default="west")])
        msg = str(cm.exception)
        self.assertIn("'west'", msg)
        self.assertIn("/p/fdp.toml", msg)
        self.assertIn("cmod, d3d", msg)


class TestPrecedence(unittest.TestCase):
    """One row per adjacent pair of layers, for the default device d3d."""

    def value(self, env=None, layers=()):
        env = {"FDP_DEFAULT_DEVICE": "d3d", **(env or {})}
        return _resolve(env, layers).devices["d3d"]["default_tree_path"]

    def test_catalog_alone(self):
        self.assertEqual(self.value(), "D3D-TREE")

    def test_user_file_beats_catalog(self):
        u = Layer("u", devices={"d3d": {"default_tree_path": "U"}})
        self.assertEqual(self.value(layers=[u]), "U")

    def test_env_file_beats_user_file(self):
        e = Layer("e", devices={"d3d": {"default_tree_path": "E"}})
        u = Layer("u", devices={"d3d": {"default_tree_path": "U"}})
        self.assertEqual(self.value(layers=[e, u]), "E")

    def test_project_beats_env_file(self):
        p = Layer("p", devices={"d3d": {"default_tree_path": "P"}})
        e = Layer("e", devices={"d3d": {"default_tree_path": "E"}})
        self.assertEqual(self.value(layers=[p, e]), "P")

    def test_raw_shell_beats_project(self):
        p = Layer("p", devices={"d3d": {"default_tree_path": "P"}})
        self.assertEqual(self.value({"default_tree_path": "RAW"}, [p]), "RAW")

    def test_fdp_dev_beats_raw_shell(self):
        env = {"default_tree_path": "RAW",
               "FDP_DEV_D3D_default_tree_path": "NS"}
        self.assertEqual(self.value(env), "NS")

    def test_merge_is_per_variable(self):
        p = Layer("p", devices={"d3d": {"default_tree_path": "P"}})
        r = _resolve({"FDP_DEFAULT_DEVICE": "d3d"}, [p])
        self.assertEqual(r.devices["d3d"]["FDP_MDSIP_URL"], "D3D-RELAY")

    def test_raw_shell_reaches_the_default_device_only(self):
        env = {"FDP_DEFAULT_DEVICE": "d3d", "default_tree_path": "RAW"}
        r = _resolve(env)
        self.assertEqual(r.devices["cmod"]["default_tree_path"], "CMOD-TREE")

    def test_raw_shell_ignored_without_a_default(self):
        r = _resolve({"default_tree_path": "RAW"})
        self.assertEqual(r.devices["d3d"]["default_tree_path"], "D3D-TREE")

    def test_raw_shell_only_for_variables_the_device_has(self):
        r = _resolve({"FDP_DEFAULT_DEVICE": "d3d", "HOME": "/h"})
        self.assertNotIn("HOME", r.devices["d3d"])


class TestCopies(unittest.TestCase):
    def test_another_devices_value_is_not_an_override(self):
        env = {"FDP_DEFAULT_DEVICE": "cmod", "default_tree_path": "D3D-TREE",
               "BEARER_TOKEN": "D3D-TOKEN"}
        cmod = _resolve(env).devices["cmod"]
        self.assertEqual(cmod["default_tree_path"], "CMOD-TREE")
        self.assertEqual(cmod["BEARER_TOKEN"], "CMOD-TOKEN")

    def test_another_devices_fdp_dev_value_marks_a_copy(self):
        env = {"FDP_DEFAULT_DEVICE": "cmod",
               "FDP_DEV_D3D_default_tree_path": "OUTER",
               "default_tree_path": "OUTER"}
        r = _resolve(env)
        self.assertEqual(r.devices["cmod"]["default_tree_path"], "CMOD-TREE")
        self.assertEqual(r.devices["d3d"]["default_tree_path"], "OUTER")

    def test_a_value_no_device_has_is_the_users(self):
        env = {"FDP_DEFAULT_DEVICE": "cmod", "default_tree_path": "MINE"}
        self.assertEqual(_resolve(env).devices["cmod"]["default_tree_path"],
                         "MINE")


class TestRawTokens(unittest.TestCase):
    NO_STORED = {"d3d": {"default_tree_path": "D3D-TREE"},
                 "cmod": {"default_tree_path": "CMOD-TREE"}}

    def test_raw_token_reaches_a_default_device_with_no_stored_token(self):
        r = _resolve({"FDP_DEFAULT_DEVICE": "d3d", "BEARER_TOKEN": "CI"},
                     bases=self.NO_STORED)
        self.assertEqual(r.devices["d3d"]["BEARER_TOKEN"], "CI")
        self.assertNotIn("BEARER_TOKEN", r.devices["cmod"])

    def test_empty_raw_value_is_not_an_override(self):
        r = _resolve({"FDP_DEFAULT_DEVICE": "d3d", "BEARER_TOKEN": "",
                      "default_tree_path": ""})
        self.assertEqual(r.devices["d3d"]["BEARER_TOKEN"], "D3D-TOKEN")
        self.assertEqual(r.devices["d3d"]["default_tree_path"], "D3D-TREE")

    def test_raw_token_equal_to_another_devices_fdp_dev_token(self):
        env = {"FDP_DEFAULT_DEVICE": "cmod", "FDP_DEV_D3D_BEARER_TOKEN": "OUT",
               "BEARER_TOKEN": "OUT"}
        self.assertEqual(_resolve(env).devices["cmod"]["BEARER_TOKEN"],
                         "CMOD-TOKEN")

    def test_inputs_are_not_mutated(self):
        from fdp.devconfig import resolve
        bases = {"d3d": {"X": "1"}, "cmod": {"X": "2"}}
        layer = Layer("p", devices={"d3d": {"X": "3"}}, env={"N": "1"})
        env = {"FDP_DEFAULT_DEVICE": "d3d", "FDP_DEV_D3D_Y": "4"}
        snapshot = (repr(bases), repr(layer), repr(env))
        resolve(env, bases, [layer], {})
        self.assertEqual((repr(bases), repr(layer), repr(env)), snapshot)


class TestNeutral(unittest.TestCase):
    def test_env_tables_merge_project_first(self):
        p = Layer("p", env={"A": "p"})
        u = Layer("u", env={"A": "u", "B": "u"})
        self.assertEqual(_resolve(layers=[p, u]).neutral,
                         {"A": "p", "B": "u"})

    def test_unknown_device_tables_are_ignored(self):
        r = _resolve(layers=[Layer("p", devices={"west": {"X": "1"}})])
        self.assertNotIn("west", r.devices)


if __name__ == "__main__":
    unittest.main()
