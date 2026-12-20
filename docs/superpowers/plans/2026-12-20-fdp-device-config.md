# fdp device configuration (P1) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace fdp's multi-device env composition with layered device configuration: every installed device's settings travel as `FDP_DEV_<DEV>_<VAR>`, raw variables exist for the default device only, and two devices can never conflict (#41).

**Architecture:** A new pure module `fdp/devconfig.py` reads the config files (project `fdp.toml`, environment file, user file), parses `FDP_DEV_*`, and resolves per-device settings and the default device from plain dicts. `fdp/environment.py` feeds it the catalog-derived base settings and stored tokens, then writes the result into `os.environ`. The CLI, the snapshot code and `toksearch_mast` adapt to the new contract.

**Tech Stack:** Python 3.11+ (`tomllib`), unittest via `tests/testit --mock`, pixi.

**Spec:** `docs/superpowers/specs/2026-12-20-fdp-device-config-design.md`.

**Conventions for every task:**
- Run tests from `tests/`: `cd tests && pixi run python -m unittest <module> -v`. The full suite is `cd tests && pixi run ./testit --mock` (about 14 minutes; never plain `unittest discover`, which runs live tests that hang).
- The shell is zsh: quote globs.
- Commit after each task with a message ending in the `Co-Authored-By` line the session gives.

---

## File structure

| File | Responsibility |
|---|---|
| `fdp/devconfig.py` (new) | Pure: name prefixes, `FDP_DEV_*` parsing, config-file discovery and parsing, layered resolution. No catalog, no auth, no `os.environ` writes. |
| `fdp/environment.py` | Catalog-derived base settings per device, process defaults, `setup_environment`, `configure`, `device_settings`, `default_device`, `default_device_source`. Composition removed. |
| `fdp/auth.py` | New `stored_token(handle)` (login cache, then `~/.fdp/token`); `get_valid_token` reuses it. |
| `fdp/cli.py` | `fdp env` prints the diff `setup_environment` makes; `fdp device use` notes an overriding layer; chat comment. |
| `fdp/saved_snapshot.py` | `sql_locators` uses the default device. |
| `fdp/__init__.py` | Exports `configure`, `device_settings`, `default_device`. |
| `tests/test_devconfig.py` (new) | Unit tests of `fdp/devconfig.py`. |
| `tests/test_device_config_env.py` (new) | `setup_environment` / API behaviour with fake catalogs. |
| `tests/test_composition.py` | Deleted (composition no longer exists). |
| `tests/test_selected_device_env.py` | From #56; one test changes. |
| `toksearch_mast/toksearch_mast/signal/mast.py` and friends | Read `FDP_DEV_MAST_<VAR>` first (Task 12, separate repo). |

---

### Task 0: Start from main with #56 merged

#56 (toksearch_d3d#48) changes `fdp/catalog.py` and `fdp/environment.py`; this plan replaces part of it.

**Files:** none

- [ ] **Step 1: Wait for #56 to merge, then rebase**

```bash
gh pr view 56 -R GA-FDP/fdp --json state -q .state     # expect MERGED
git fetch origin && git rebase origin/main
grep -n "_load_without_env_changes\|_drop_other_devices_values" fdp/catalog.py fdp/environment.py
```
Expected: both names found (the #56 code is present).

- [ ] **Step 2: Baseline the suite**

Run: `cd tests && pixi run ./testit --mock 2>&1 | tail -3`
Expected: `OK (skipped=1)`. Record the test count.

The spec already records the decisions taken while planning (catalog/ls keep building the env, value types, env-file prefix, search outside a repo and home, `PTDATA_LOC`).

---

### Task 1: devconfig names and `FDP_DEV_*` parsing

**Files:**
- Create: `fdp/devconfig.py`
- Test: `tests/test_devconfig.py`

- [ ] **Step 1: Write the failing tests**

```python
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

    def test_bare_prefix_is_ignored(self):
        from fdp.devconfig import parse_dev_env
        self.assertEqual(parse_dev_env({"FDP_DEV_D3D_": "1"}, ["d3d"]),
                         {"d3d": {}})


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd tests && pixi run python -m unittest test_devconfig -v`
Expected: `ModuleNotFoundError: No module named 'fdp.devconfig'`.

- [ ] **Step 3: Implement**

```python
# fdp/devconfig.py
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

"""Layered device configuration.

Pure functions over plain dicts and files: no catalog, no auth, and nothing
here writes ``os.environ``. See
docs/superpowers/specs/2026-12-20-fdp-device-config-design.md.
"""

import re

PREFIX = "FDP_DEV_"
DEFAULT_VAR = "FDP_DEFAULT_DEVICE"
PROJECT_FILE = "fdp.toml"


class ConfigError(ValueError):
    """A config layer is malformed or names a device that is not installed."""


def prefix(name: str) -> str:
    """``FDP_DEV_<DEV>_`` for a device name."""
    return PREFIX + re.sub(r"[^A-Za-z0-9_]", "_", name).upper() + "_"


def parse_dev_env(env, names) -> "dict[str, dict[str, str]]":
    """``{device: {VAR: value}}`` from the ``FDP_DEV_*`` keys of *env*.

    Installed names are matched longest prefix first, so a device whose name
    contains ``_`` parses unambiguously. Other devices' keys are ignored.
    """
    ordered = sorted(names, key=lambda n: len(prefix(n)), reverse=True)
    out = {name: {} for name in names}
    for key, value in env.items():
        if not key.startswith(PREFIX):
            continue
        for name in ordered:
            p = prefix(name)
            if key.startswith(p) and len(key) > len(p):
                out[name][key[len(p):]] = value
                break
    return out
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd tests && pixi run python -m unittest test_devconfig -v`
Expected: 6 tests OK.

- [ ] **Step 5: Commit**

```bash
git add fdp/devconfig.py tests/test_devconfig.py
git commit -m "devconfig: FDP_DEV_<DEV>_ prefixes and parsing (#41)"
```

---

### Task 2: devconfig config files and project-file discovery

**Files:**
- Modify: `fdp/devconfig.py`
- Test: `tests/test_devconfig.py`

- [ ] **Step 1: Write the failing tests** (append to `tests/test_devconfig.py`, before the `if __name__` block)

```python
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

    def test_outside_repo_and_home_only_the_start_directory(self):
        other = self.root / "elsewhere" / "deep"
        other.mkdir(parents=True)
        _write(self.root / "elsewhere" / "fdp.toml", "")
        self.assertIsNone(self.find(other))
        here = _write(other / "fdp.toml", "")
        self.assertEqual(self.find(other), here)


class TestFileLayers(unittest.TestCase):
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
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd tests && pixi run python -m unittest test_devconfig -v`
Expected: the new tests fail with `ImportError` for `read_layer`, `find_project_file`, `file_layers`.

- [ ] **Step 3: Implement** (append to `fdp/devconfig.py`; add the imports at the top)

```python
# top of fdp/devconfig.py, replacing `import re`
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
```

```python
@dataclass
class Layer:
    """One config file's contribution. ``source`` is its path, for messages."""
    source: str
    default: "str | None" = None
    env: dict = field(default_factory=dict)
    devices: dict = field(default_factory=dict)


def _string(value, source, key) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int)):
        return str(value)
    raise ConfigError(
        f"{source}: {key} must be a string, integer or boolean")


def _table(data, name, source) -> dict:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"{source}: [{name}] must be a table")
    return value


def read_layer(path: Path) -> "Layer | None":
    """Parse one config file, or None if it does not exist."""
    path = Path(path)
    if not path.is_file():
        return None
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from None

    layer = Layer(source=str(path))
    default = _table(data, "device", path).get("default")
    if default is not None:
        if not isinstance(default, str) or not default:
            raise ConfigError(
                f"{path}: [device] default must be a non-empty string")
        layer.default = default
    layer.env = {k: _string(v, path, f"env.{k}")
                 for k, v in _table(data, "env", path).items()}
    for name, table in _table(data, "devices", path).items():
        if not isinstance(table, dict):
            raise ConfigError(f"{path}: [devices.{name}] must be a table")
        layer.devices[name] = {k: _string(v, path, f"devices.{name}.{k}")
                               for k, v in table.items()}
    return layer


def _git_root(start: Path) -> "Path | None":
    for d in (start, *start.parents):
        if (d / ".git").exists():
            return d
    return None


def find_project_file(start: Path, home: Path) -> "Path | None":
    """The first ``fdp.toml`` walking up from *start*: up to the enclosing git
    repository root, else up to *home* when *start* is under it, else only
    *start* itself."""
    start, home = Path(start).resolve(), Path(home).resolve()
    stop = _git_root(start)
    if stop is None:
        stop = home if start == home or home in start.parents else start
    for d in (start, *start.parents):
        candidate = d / PROJECT_FILE
        if candidate.is_file():
            return candidate
        if d == stop:
            return None
    return None


def env_file_path(prefix_dir=None) -> Path:
    """The environment file: ``<sys.prefix>/etc/fdp/config.toml``."""
    base = Path(sys.prefix) if prefix_dir is None else Path(prefix_dir)
    return base / "etc" / "fdp" / "config.toml"


def file_layers(cwd=None, home=None, prefix_dir=None) -> "list[Layer]":
    """Layers 3, 4 and 5, highest priority first; absent files are skipped."""
    cwd = Path.cwd() if cwd is None else cwd
    home = Path.home() if home is None else home
    paths = [find_project_file(cwd, home), env_file_path(prefix_dir),
             Path(home) / ".fdp" / "config.toml"]
    layers = []
    for path in paths:
        if path is not None:
            layer = read_layer(path)
            if layer is not None:
                layers.append(layer)
    return layers
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd tests && pixi run python -m unittest test_devconfig -v`
Expected: all tests OK.

- [ ] **Step 5: Commit**

```bash
git add fdp/devconfig.py tests/test_devconfig.py
git commit -m "devconfig: config files and fdp.toml discovery (#41)"
```

---

### Task 3: devconfig resolution

**Files:**
- Modify: `fdp/devconfig.py`
- Test: `tests/test_devconfig.py`

`resolve(env, bases, layers, token_vars)` takes:
- `env`: the environment to read (layers 1 and 2);
- `bases`: `{device: {VAR: value}}` from the catalog plus stored tokens (layer 6);
- `layers`: `file_layers()` output (layers 3 to 5, highest first);
- `token_vars`: `{device: token variable name}` for bearer devices.

- [ ] **Step 1: Write the failing tests** (append)

```python
from fdp.devconfig import Layer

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


class TestNeutral(unittest.TestCase):
    def test_env_tables_merge_project_first(self):
        p = Layer("p", env={"A": "p"})
        u = Layer("u", env={"A": "u", "B": "u"})
        self.assertEqual(_resolve(layers=[p, u]).neutral,
                         {"A": "p", "B": "u"})

    def test_unknown_device_tables_are_ignored(self):
        r = _resolve(layers=[Layer("p", devices={"west": {"X": "1"}})])
        self.assertNotIn("west", r.devices)
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd tests && pixi run python -m unittest test_devconfig -v`
Expected: new tests fail with `ImportError: cannot import name 'resolve'`.

- [ ] **Step 3: Implement** (append to `fdp/devconfig.py`)

```python
@dataclass
class Resolution:
    """What a set of layers resolves to.

    ``devices`` holds every installed device's raw settings (``{VAR:
    value}``); ``neutral`` the merged ``[env]`` tables.
    """
    default: "str | None"
    default_source: "str | None"
    devices: dict
    neutral: dict
    token_vars: dict


def _default_device(env, names, layers):
    if env.get(DEFAULT_VAR):
        default, source = env[DEFAULT_VAR], DEFAULT_VAR
    else:
        default = source = None
        for layer in layers:
            if layer.default:
                default, source = layer.default, layer.source
                break
    if default is None and len(names) == 1:
        default, source = names[0], "the only installed device"
    if default is not None and default not in names:
        raise ConfigError(
            f"default device {default!r} (from {source}) is not installed; "
            f"installed: {', '.join(names)}")
    return default, source


def resolve(env, bases, layers, token_vars) -> Resolution:
    """Resolve every installed device's settings and the default device.

    Layers, highest first: ``FDP_DEV_*`` in *env*; raw variables in *env*
    (the default device only, and only for variables it has, and never a
    value another device has, which is a copy fdp made for it); the file
    *layers*; *bases*.
    """
    names = sorted(bases)
    default, source = _default_device(env, names, layers)
    dev_env = parse_dev_env(env, names)

    settings = {}
    for name in names:
        merged = dict(bases[name])
        for layer in reversed(layers):
            merged.update(layer.devices.get(name, {}))
        settings[name] = merged
    for name in names:
        if name != default:
            settings[name].update(dev_env[name])

    if default is not None:
        own = settings[default]
        others = [settings[n] for n in names if n != default]
        eligible = set(own)
        if default in token_vars:
            eligible.add(token_vars[default])
        for var in eligible:
            raw = env.get(var)
            if raw is None or any(o.get(var) == raw for o in others):
                continue
            own[var] = raw
        own.update(dev_env[default])

    neutral = {}
    for layer in reversed(layers):
        neutral.update(layer.env)
    return Resolution(default, source, settings, neutral, dict(token_vars))
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd tests && pixi run python -m unittest test_devconfig -v`
Expected: all OK.

- [ ] **Step 5: Commit**

```bash
git add fdp/devconfig.py tests/test_devconfig.py
git commit -m "devconfig: layered resolution, default device, copies (#41)"
```

---

### Task 4: Split process defaults from device-derived settings

`_generic_config` mixes fdp's own plumbing (threads, PATH, CA bundle) with values derived from a device's locators (`MDS_PATH`, PTData libraries, `TDSVER`). P1 needs them apart. `build_device_config` keeps its output for `test_env_parity.py` and existing callers.

**Files:**
- Modify: `fdp/environment.py` (`_generic_config`, new `process_defaults`, `_device_plumbing`, `device_base`)
- Test: `tests/test_device_config_env.py` (new)

- [ ] **Step 1: Write the failing tests**

```python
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
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd tests && pixi run python -m unittest test_device_config_env -v`
Expected: `ImportError: cannot import name 'device_base'`.

- [ ] **Step 3: Implement.** Replace `_generic_config` in `fdp/environment.py` with these four functions:

```python
def process_defaults() -> dict:
    """fdp's own process plumbing, the same for every device: the
    environment's bin/ first on PATH, single-threaded numerics, and the CA
    bundle libfdpio reads. Any ``[env]`` table overrides all but PATH."""
    env_dir = Path(sys.executable).parent.parent
    return {
        "MKL_NUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "PATH": f"{env_dir / 'bin'}:{os.getenv('PATH', '')}",
        "X509_CERT_FILE": str(env_dir / "ssl" / "cacert.pem"),
    }


def _device_plumbing(handle) -> dict:
    """Settings derived from a device's locator kinds."""
    env_dir = Path(sys.executable).parent.parent
    lib_dir = env_dir / "lib"
    kinds = _locator_kinds(handle)
    config = {}

    # MDSplus TDI search path — only with an mds_tree locator. MDSplus takes
    # the first match along the path, so mdsip-fdp's PTDATA2/PTHEAD2 under
    # share/fdp/tdi replace the copies in mdsplus's tdi/d3d, which stock TDI
    # cannot compile.
    if "mds_tree" in kinds:
        site_tdi = env_dir / "share" / "fdp" / "tdi"
        tdi = [site_tdi] if site_tdi.is_dir() else []
        config["MDS_PATH"] = ";".join(str(p) for p in tdi + [env_dir / "tdi"])

    # PTData library hookup — only with a ptdata_indexed locator. A user's
    # own PTDATA_LOC reaches the default device as a raw override.
    if "ptdata_indexed" in kinds:
        shlib = ".dylib" if sys.platform == "darwin" else ".so"
        config.update({
            "PTDATA_LOC": "1",
            "PTDATA_LIBRARY": str(lib_dir / f"libd3{shlib}"),
            # mdsip-fdp's PTDATA2/PTHEAD2 TDI (share/fdp/tdi) BUILD_CALL this.
            "PTD3D_LIBRARY": str(lib_dir / f"libptd3d{shlib}"),
            "PTDATA_PLUGIN_LIB": str(lib_dir / f"libjson_index_plugin{shlib}"),
        })

    # pymssql TLS requirement — only with a sql locator.
    if "sql" in kinds:
        config["TDSVER"] = "7.0"
    return config


def _generic_config(handle=None) -> dict:
    """Process defaults plus locator-derived settings, as one dict. Kept for
    ``build_device_config``; the CA bundle only for Pelican devices, as
    before."""
    config = process_defaults()
    if not _has_pelican_transport(handle):
        del config["X509_CERT_FILE"]
    if handle is not None:
        config.update(_device_plumbing(handle))
    return config


def device_base(handle) -> dict:
    """A device's catalog-derived settings (layer 6), without fdp's process
    defaults."""
    base = {**_device_plumbing(handle), **_tokamak_env(handle)}
    return {k: str(v) for k, v in base.items() if v is not None}
```

- [ ] **Step 4: Run the new tests and the parity tests**

Run: `cd tests && pixi run python -m unittest test_device_config_env test_environment test_env_parity -v`
Expected: all OK. If `TestGenericConfigParity.test_generic_keys_exact` pinned `PTDATA_LOC` from the environment, update its expected value to `"1"`: `PTDATA_LOC` is now a constant in the base and a user value reaches the default device through layer 2.

- [ ] **Step 5: Commit**

```bash
git add fdp/environment.py tests/test_device_config_env.py tests/test_environment.py
git commit -m "environment: split process defaults from device-derived settings (#41)"
```

---

### Task 5: `auth.stored_token`

**Files:**
- Modify: `fdp/auth.py` (`get_valid_token`, new `stored_token`)
- Test: `tests/test_auth.py`

- [ ] **Step 1: Write the failing test** (append to `tests/test_auth.py`, which already has `_make_jwt(exp_offset_sec)`; do not reuse its `_jwt(**claims)`, which takes claims)

```python
def _bearer_handle(name):
    from types import SimpleNamespace
    auth = SimpleNamespace(kind="bearer_token", env="BEARER_TOKEN")
    loc = SimpleNamespace(kind="mds_tree", auth=auth)
    return SimpleNamespace(schema=SimpleNamespace(name=name, locators=[loc]))


class TestStoredToken(unittest.TestCase):
    """stored_token: the login cache, then ~/.fdp/token; never the env."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.home = Path(self._td.name)
        (self.home / ".fdp" / "cache").mkdir(parents=True)
        p = mock.patch.object(Path, "home", return_value=self.home)
        p.start()
        self.addCleanup(p.stop)
        e = mock.patch.dict(os.environ, {"BEARER_TOKEN": _make_jwt(3600)})
        e.start()
        self.addCleanup(e.stop)
        self.handle = _bearer_handle("d3d")

    def test_ignores_the_environment(self):
        from fdp.auth import stored_token
        self.assertIsNone(stored_token(self.handle))

    def test_cache_then_legacy(self):
        from fdp.auth import stored_token
        legacy, cached = _make_jwt(7200), _make_jwt(7201)
        (self.home / ".fdp" / "token").write_text(legacy)
        self.assertEqual(stored_token(self.handle), legacy)
        (self.home / ".fdp" / "cache" / "d3d.token").write_text(cached)
        self.assertEqual(stored_token(self.handle), cached)
```

If `_cache_path` resolves the cache directory differently from `~/.fdp/cache/<name>.token` (read `fdp/auth.py:102`), write the cached token where it points.

- [ ] **Step 2: Run to verify it fails**

Run: `cd tests && pixi run python -m unittest test_auth.TestStoredToken -v`
Expected: `ImportError: cannot import name 'stored_token'`.

- [ ] **Step 3: Implement.** In `fdp/auth.py`, split the file half out of `get_valid_token`:

```python
def stored_token(handle) -> "str | None":
    """The device's usable stored token: its `fdp login` cache, then
    ~/.fdp/token. Never reads the environment."""
    if bearer_env(handle) is None:
        return None
    cached = _read_token_file(_cache_path(handle))
    if cached and _is_unexpired(cached):
        return cached
    legacy_path = Path.home() / ".fdp" / "token"
    legacy = _read_token_file(legacy_path)
    if legacy:
        if _is_unexpired(legacy):
            return legacy
        warnings.warn(
            f"{legacy_path} exists but is expired or not a valid JWT; "
            "run `fdp login` to refresh.")
    return None
```

and make the tail of `get_valid_token` (everything after the `$BEARER_TOKEN` block) `return stored_token(handle)`.

- [ ] **Step 4: Run auth tests**

Run: `cd tests && pixi run python -m unittest test_auth -v`
Expected: all OK.

- [ ] **Step 5: Commit**

```bash
git add fdp/auth.py tests/test_auth.py
git commit -m "auth: stored_token, the file half of get_valid_token (#41)"
```

---

### Task 6: `setup_environment` on the new model

**Files:**
- Modify: `fdp/environment.py` (replace `compose_device_config`, `DeviceEnvConflict`, `_drop_other_devices_values`, `_apply_tokens` and `setup_environment`; add `NoDefaultDevice`, `_resolve`, `_write`)
- Delete: `tests/test_composition.py`
- Modify: `tests/test_selected_device_env.py` (one test)
- Test: `tests/test_device_config_env.py`

- [ ] **Step 1: Write the failing tests** (append to `tests/test_device_config_env.py`, before `if __name__`)

```python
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
        envfile = mock.patch("fdp.devconfig.env_file_path",
                             return_value=self._home / "no-env-file.toml")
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


class TestNestedRuns(_EnvBase):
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
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd tests && pixi run python -m unittest test_device_config_env -v`
Expected: failures; for example `test_two_devices_never_conflict` raises `DeviceEnvConflict`, and the `FDP_DEV_*` assertions fail.

- [ ] **Step 3: Implement.** In `fdp/environment.py`:

1. Delete `class DeviceEnvConflict`, `compose_device_config`, `_drop_other_devices_values` (from #56), `_apply_tokens`, and the old `setup_environment`. Keep `apply_environment`, `build_device_config` and `resolve_bearer_token` (public; unchanged).
2. Add the imports and the new code:

```python
from . import devconfig
from .devconfig import DEFAULT_VAR, prefix
from .devices import NoDevicesError, _NO_DEVICES, _handle


class NoDefaultDevice(UserWarning):
    """Several devices are installed and none is the default."""


def _without_expired_tokens(env, names, token_vars) -> dict:
    """A copy of *env* without bearer tokens that decode to expired JWTs,
    warning for each, so the device falls back to its stored token."""
    view = dict(env)
    keys = set(token_vars.values())
    keys |= {prefix(n) + v for n, v in token_vars.items()}
    for key in sorted(keys):
        value = view.get(key)
        if value and auth._is_expired_jwt(value):
            warnings.warn(f"${key} is set but its token is expired; ignoring "
                          "it. Unset it or run `fdp login`.")
            del view[key]
    return view


def _resolve(env) -> devconfig.Resolution:
    names = _catalog.names()
    if not names:
        raise NoDevicesError(_NO_DEVICES)
    bases, token_vars = {}, {}
    for name in names:
        handle = _catalog[name]
        bases[name] = device_base(handle)
        var = auth.bearer_env(handle)
        if var:
            token_vars[name] = var
            stored = auth.stored_token(handle)
            if stored:
                bases[name][var] = stored
    view = _without_expired_tokens(env, names, token_vars)
    return devconfig.resolve(view, bases, devconfig.file_layers(), token_vars)


def _write(res, env) -> None:
    for name, settings in res.devices.items():
        p = prefix(name)
        for var, value in settings.items():
            env[p + var] = value
    own = {}
    if res.default is not None:
        env[DEFAULT_VAR] = res.default
        own = res.devices[res.default]
        for var, value in own.items():
            env[var] = value
    for name, settings in res.devices.items():
        if name == res.default:
            continue
        for var, value in settings.items():
            if var not in own and env.get(var) == value:
                del env[var]
    defaults = process_defaults()
    env["PATH"] = defaults.pop("PATH")
    for var, value in {**defaults, **res.neutral}.items():
        env.setdefault(var, value)


def _default_token(res, bearer_token, auto_login):
    """The default device's token after the explicit argument and
    auto-login; written into ``res``. Returns (handle, token)."""
    if res.default is None or res.default not in res.token_vars:
        return None, None
    handle = _catalog[res.default]
    var = res.token_vars[res.default]
    settings = res.devices[res.default]
    if bearer_token:
        settings[var] = bearer_token
    if var not in settings:
        if auto_login and auth._auto_login_allowed(None):
            try:
                auth.login(handle)
            except auth.AuthError as exc:
                warnings.warn(f"Automatic login failed: {exc}. "
                              f"Run `fdp login -D {res.default}`.")
            stored = auth.stored_token(handle)
            if stored:
                settings[var] = stored
        elif not os.environ.get("FDP_NO_AUTO_LOGIN"):
            warnings.warn(f"No valid bearer token for device "
                          f"'{res.default}'; run `fdp login -D {res.default}`.")
    return handle, settings.get(var)


def setup_environment(
    device: str | None = None,
    bearer_token: str | None = None,
    *,
    auto_login: bool = False,
    **overrides,
) -> None:
    """Write the FDP environment into ``os.environ``.

    Every installed device's settings as ``FDP_DEV_<DEV>_<VAR>``, and the
    default device's also under their raw names. *device* makes that device
    the default for this process (``-D``); *overrides* apply to the default
    device. See docs/superpowers/specs/2026-12-20-fdp-device-config-design.md.
    """
    if device is not None:
        _handle(device)
        os.environ[DEFAULT_VAR] = device
    res = _resolve(os.environ)
    if overrides:
        if res.default is None:
            raise ValueError("setup_environment(**overrides) applies them to "
                             "the default device, and none is set")
        p = prefix(res.default)
        for key, value in overrides.items():
            os.environ[p + key] = str(value)
        res = _resolve(os.environ)

    handle, token = _default_token(res, bearer_token, auto_login)
    _write(res, os.environ)
    if token:
        auth.warn_if_expiring(handle, token)
    if res.default is None and len(res.devices) > 1:
        warnings.warn(NoDefaultDevice(
            f"several devices are installed ({', '.join(res.devices)}) and "
            "none is the default; reads that name no device will fail. Set "
            "one in fdp.toml ([device] default = \"...\"), with "
            "`fdp device use <name>`, or with FDP_DEFAULT_DEVICE."))
```

3. `fdp/devices.py` already defines `_NO_DEVICES` and `_handle`; `_handle` raises `ValueError` for an unknown name and `NoDevicesError` when none are installed.

- [ ] **Step 4: Remove composition tests and update the #56 test**

```bash
git rm tests/test_composition.py
```

In `tests/test_selected_device_env.py`, replace `test_without_a_selection_inherited_values_are_kept` with:

```python
    def test_without_a_selection_nothing_raw_is_written(self):
        os.environ["default_tree_path"] = _tree_path("d3d")
        self.setup()     # several devices, no default
        self.assertEqual(os.environ["FDP_DEV_D3D_default_tree_path"],
                         _tree_path("d3d"))
        self.assertNotIn("default_tree_path", os.environ)  # a d3d copy
```

and in its `_Base.setUp`, add the same `fdp.devconfig.env_file_path` patch and `os.chdir` to a temp directory as `_EnvBase` above, so a real `fdp.toml` or environment file cannot leak in.

In `tests/test_cli.py`, `test_chat_exits_on_device_env_conflict` injects `DeviceEnvConflict`. Rename it `test_chat_exits_on_config_error`, import `from fdp.devconfig import ConfigError`, and inject `ConfigError("bad fdp.toml")`; assert `"bad fdp.toml"` is in stderr. Update the comment in `fdp/cli.py` main ("A mistyped --device or a real DeviceEnvConflict") to "A mistyped --device or a broken config file (ConfigError)".

- [ ] **Step 5: Run the affected modules**

Run: `cd tests && pixi run python -m unittest test_device_config_env test_selected_device_env test_environment test_cli test_capabilities test_device_resolution test_auth -v 2>&1 | tail -15`
Expected: all OK. Two kinds of existing assertion may need updating, and only these:
- a test that expects the old no-token warning text `"No valid BEARER_TOKEN found"`: the message is now `No valid bearer token for device '<name>'; run \`fdp login -D <name>\``. Change the asserted substring to `"fdp login"`.
- a test that calls `compose_device_config` or expects `DeviceEnvConflict`: delete it; composition no longer exists. `grep -n "compose_device_config\|DeviceEnvConflict" tests/*.py` must print nothing afterwards.

- [ ] **Step 6: Commit**

```bash
git add -A fdp/environment.py tests/
git commit -m "setup_environment: FDP_DEV_* for every device, raw for the default (#41)

Replaces env composition and its conflict error: two devices can no
longer conflict. Absorbs #56's inherited-value rule as the copy rule."
```

---

### Task 7: Python API: `configure`, `device_settings`, `default_device`

**Files:**
- Modify: `fdp/environment.py`, `fdp/__init__.py`
- Test: `tests/test_device_config_env.py`

- [ ] **Step 1: Write the failing tests** (append)

```python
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
                         ("devb", str(self.cwd / "fdp.toml")))
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd tests && pixi run python -m unittest test_device_config_env.TestPythonApi -v`
Expected: `AttributeError: module 'fdp' has no attribute 'configure'`.

- [ ] **Step 3: Implement.** Append to `fdp/environment.py`:

```python
def _require_installed(name) -> None:
    names = _catalog.names()
    if name not in names:
        raise ValueError(f"unknown device {name!r}; installed: "
                         f"{', '.join(names)}")


def configure(device: str | None = None, *,
              default_device: str | None = None, **vars) -> None:
    """Set device configuration from Python, above every other layer.

    ``configure(default_device="cmod")`` writes FDP_DEFAULT_DEVICE;
    ``configure("cmod", default_tree_path=...)`` writes
    FDP_DEV_CMOD_default_tree_path. Both go into os.environ, so workers and
    subprocesses inherit them; the environment is then rebuilt.
    """
    if vars and device is None:
        raise TypeError("configure(**vars) needs a device; set "
                        "device-neutral values in os.environ directly")
    for name in (device, default_device):
        if name is not None:
            _require_installed(name)
    if default_device is not None:
        os.environ[DEFAULT_VAR] = default_device
    if device is not None:
        p = prefix(device)
        for key, value in vars.items():
            os.environ[p + key] = str(value)
    setup_environment()


def device_settings(name: str) -> dict:
    """One device's resolved raw settings; changes nothing."""
    _require_installed(name)
    return dict(_resolve(os.environ).devices[name])


def default_device() -> "str | None":
    """The default device, or None when several are installed and none is
    configured."""
    return _resolve(os.environ).default


def default_device_source() -> "tuple[str | None, str | None]":
    """(default device, where it came from): ``FDP_DEFAULT_DEVICE``, a
    config file's path, or "the only installed device"."""
    res = _resolve(os.environ)
    return res.default, res.default_source
```

In `fdp/__init__.py`, import and export them:

```python
from .environment import (setup_environment, apply_environment, configure,
                          device_settings, default_device)
```

and add `"configure"`, `"device_settings"`, `"default_device"` to `__all__`. Add to the module docstring's public surface:

```
- ``configure(device=None, *, default_device=None, **vars)``,
  ``device_settings(name)``, ``default_device()``: device configuration
  from Python (see docs/superpowers/specs/2026-12-20-fdp-device-config-design.md).
```

- [ ] **Step 4: Run**

Run: `cd tests && pixi run python -m unittest test_device_config_env -v`
Expected: all OK.

- [ ] **Step 5: Commit**

```bash
git add fdp/environment.py fdp/__init__.py tests/test_device_config_env.py
git commit -m "fdp.configure, device_settings, default_device (#41)"
```

---

### Task 8: CLI: `fdp env` prints the diff; `fdp device use` notes overrides

**Files:**
- Modify: `fdp/cli.py` (`do_env`, `env` parser defaults, `do_device`)
- Test: `tests/test_cli.py` (`TestCliEnv`), `tests/test_device_config_env.py`

- [ ] **Step 1: Write the failing tests** (append to `tests/test_device_config_env.py`)

```python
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
        self.assertIn(f"export default_tree_path={_D3D}", lines)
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

    def test_device_use_notes_an_overriding_project_file(self):
        self.fdp_toml('[device]\ndefault = "devb"\n')
        lines = self.run_cli("device", "use", "d3d")
        self.assertTrue(any("fdp.toml" in l and "overrides" in l
                            for l in lines), lines)
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd tests && pixi run python -m unittest test_device_config_env.TestCliEnvDiff -v`
Expected: failures (`fdp env` still composes; no `unset` line; no note).

- [ ] **Step 3: Implement** in `fdp/cli.py`:

Replace `do_env`:

```python
def do_env(args) -> None:
    """Print, as shell commands, the changes `fdp run` would make."""
    before = dict(os.environ)
    try:
        setup_environment(device=args.device,
                          bearer_token=args.bearer_token or None)
    except (ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    catalog_mod.apply_flag(os.environ, getattr(args, "catalog", None))
    for key in sorted(os.environ):
        if before.get(key) != os.environ[key]:
            print(f"export {key}={shlex.quote(os.environ[key])}")
    for key in sorted(before):
        if key not in os.environ:
            print(f"unset {key}")
```

Change the parser line `p_env.set_defaults(func=do_env)` to `p_env.set_defaults(func=do_env, needs_env=False)` (do_env builds the environment itself, so it can diff).

Remove `compose_device_config` from the `from .environment import (...)` list at the top (keep `resolve_bearer_token` only if still used elsewhere in cli.py; `grep -n resolve_bearer_token fdp/cli.py`).

In `do_device`, after `print(f"Default device set to '{args.name}' in {config.config_path()}.")`, add:

```python
        from .environment import default_device_source
        name, source = default_device_source()
        if source != str(config.config_path()):
            print(f"Note: {source} sets the default device to '{name}', "
                  "which overrides this.")
```

- [ ] **Step 4: Rewrite `TestCliEnv` in `tests/test_cli.py`**

Its three tests call `_run_cli`, which mocks `setup_environment`, so `fdp env` would now print nothing. Give them a real environment: replace `_run_cli` in those three tests with a helper that patches only the catalog and a clean environment:

```python
def _run_env(yaml_text=_D3D_TEST_YAML, name="d3d"):
    from fdp import cli
    import tempfile
    buf = io.StringIO()
    with ExitStack() as stack:
        _patch_catalog(stack, yaml_text, name)
        td = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(mock.patch.dict(
            os.environ, {"PATH": os.environ["PATH"], "HOME": td,
                         "FDP_NO_AUTO_LOGIN": "1"}, clear=True))
        stack.enter_context(mock.patch("fdp.devconfig.env_file_path",
                                       return_value=Path(td) / "none.toml"))
        stack.enter_context(mock.patch.object(Path, "home",
                                              return_value=Path(td)))
        stack.enter_context(contextlib.chdir(td))
        stack.enter_context(mock.patch.object(sys, "argv", ["fdp", "env"]))
        stack.enter_context(redirect_stdout(buf))
        try:
            cli.main()
        except SystemExit:
            pass
    return buf.getvalue()
```

(import `contextlib` and `from pathlib import Path` at the top if missing). In the three tests, `out, _ = _run_cli(["fdp", "env"])` becomes `out = _run_env()` and the mast one `out = _run_env(_MAST_TEST_YAML, name="mast")`. Their assertions stand: with one installed device it is the default, so raw exports appear as before; `X509_CERT_FILE` is now printed for mast too (a process default), which none of them forbids.

- [ ] **Step 5: Run**

Run: `cd tests && pixi run python -m unittest test_device_config_env test_cli -v 2>&1 | tail -5`
Expected: all OK.

- [ ] **Step 6: Commit**

```bash
git add fdp/cli.py tests/test_cli.py tests/test_device_config_env.py
git commit -m "cli: fdp env prints what fdp run sets; device use notes overrides (#41)"
```

---

### Task 9: `sql_locators` uses the default device

**Files:**
- Modify: `fdp/saved_snapshot.py:105-127`
- Test: `tests/test_saved_snapshot.py` (`TestSqlLocators`)

- [ ] **Step 1: Rewrite the tests** (replace class `TestSqlLocators`)

```python
class TestSqlLocators(unittest.TestCase):
    def _catalog(self, handle):
        cat = mock.MagicMock()
        cat.__getitem__.side_effect = lambda n: handle
        return mock.patch("fdp.catalog.catalog", cat)

    def test_the_sql_snapshot_locators_of_the_named_device(self):
        other = SimpleNamespace(kind="mds_tree", name="main")
        handle = SimpleNamespace(schema=SimpleNamespace(
            name="d3d", locators=[other, a_sql_locator()]))
        with self._catalog(handle):
            locs = ss.sql_locators("d3d")
        self.assertEqual([l.name for l in locs], ["d3drdb"])

    def test_no_device_means_the_default_device(self):
        handle = SimpleNamespace(schema=SimpleNamespace(
            name="d3d", locators=[a_sql_locator()]))
        with self._catalog(handle), \
                mock.patch("fdp.environment.default_device",
                           return_value="d3d"):
            self.assertEqual([l.name for l in ss.sql_locators(None)],
                             ["d3drdb"])

    def test_no_default_device_has_none(self):
        with mock.patch("fdp.environment.default_device", return_value=None):
            self.assertEqual(ss.sql_locators(None), [])
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd tests && pixi run python -m unittest test_saved_snapshot.TestSqlLocators -v`
Expected: failures (the code still calls `active_handles`).

- [ ] **Step 3: Implement** (replace the body of `sql_locators`)

```python
def sql_locators(device=None):
    """The `sql_snapshot` locators of the device this command acts on: the
    named one, else the default device -- whose FDP_STORE_ROOT the shots
    came from. None without a default device."""
    from .catalog import catalog
    from . import environment
    name = device or environment.default_device()
    if name is None:
        return []
    return [loc for loc in catalog[name].schema.locators
            if loc.kind == "sql_snapshot"]
```

- [ ] **Step 4: Run**

Run: `cd tests && pixi run python -m unittest test_saved_snapshot -v 2>&1 | tail -3`
Expected: OK. If a `_Cli` test patched `fdp.devices.active_handles` to supply locators, it now must patch `fdp.saved_snapshot.sql_locators` instead (`grep -n active_handles tests/test_saved_snapshot.py` must print nothing).

- [ ] **Step 5: Commit**

```bash
git add fdp/saved_snapshot.py tests/test_saved_snapshot.py
git commit -m "snapshot: sql locators of the default device (#41)"
```

---

### Task 10: Docs

**Files:** `README.md`, `fdp/agent_skills/*/SKILL.md`, the `_CHOOSE_HINT` text in `fdp/devices.py`

- [ ] **Step 1: Find stale text**

```bash
grep -rn -i "combin\|compos\|cannot be combined\|DeviceEnvConflict\|FDP_DEFAULT_DEVICE\|fdp device use" README.md fdp/agent_skills fdp/devices.py
```

- [ ] **Step 2: Update.** README: replace any description of combining devices with a "Devices and configuration" section:

```markdown
## Devices and configuration

Every installed device's settings are in the environment as
`FDP_DEV_<DEVICE>_<VAR>` (for example `FDP_DEV_CMOD_default_tree_path`). The
**default device** also gets its settings under the raw names MDSplus and
PTData read (`default_tree_path`, `BEARER_TOKEN`, ...). Code that names no
device uses the default device.

Settings resolve per variable, highest priority first:

1. `fdp.configure(...)` from Python, or `FDP_DEV_*` / `FDP_DEFAULT_DEVICE` in the shell
2. raw variables in the shell (the default device only)
3. `fdp.toml`, the first found walking up from the current directory to the repository root (or `$HOME`)
4. `<env>/etc/fdp/config.toml`, the environment file
5. `~/.fdp/config.toml`
6. the device's catalog

```toml
[device]
default = "d3d"

[env]                 # device-neutral, exported as written
OMP_NUM_THREADS = "4"

[devices.cmod]        # one device's settings
default_tree_path = "pelican://..."
```

`fdp -D <device> run ...` makes that device the default for one command.
```

In `fdp/devices.py`, `_CHOOSE_HINT` says a default "also stops `fdp env`/`fdp run` from combining every installed device". Replace that parenthesis: the persistent remedies are now `fdp.toml` (`[device] default = "<name>"`), `fdp device use <name>`, and `export FDP_DEFAULT_DEVICE=<name>`. If a test pins the hint text (`grep -n "_CHOOSE_HINT\|combining" tests/*.py`), update it to match.

- [ ] **Step 3: Run the CLI and capability tests**

Run: `cd tests && pixi run python -m unittest test_cli test_capabilities test_device_command -v 2>&1 | tail -3`
Expected: OK.

- [ ] **Step 4: Commit**

```bash
git add README.md fdp/devices.py fdp/agent_skills tests
git commit -m "docs: devices and configuration (#41)"
```

---

### Task 11: Full suite and end-to-end check

**Files:** none changed (unless a check fails).

- [ ] **Step 1: Full suite**

Run: `cd tests && pixi run ./testit --mock 2>&1 | tail -3`
Expected: `OK (skipped=1)`; the count is the Task 0 baseline minus the deleted composition tests plus the new ones.

- [ ] **Step 2: Build a scratch environment** (outside the repo, on the project filesystem, not /tmp)

```bash
S=/fusion/projects/dt/sammuli/fdp_dev/scratch/p1-env && mkdir -p $S && cd $S
cat > pixi.toml <<'EOF'
[workspace]
name = "p1-env"
channels = ["conda-forge", "ga-fdp"]
platforms = ["linux-64"]
[dependencies]
fdp-core = "*"
toksearch_cmod = "*"
EOF
pixi install
mkdir -p .pixi/envs/default/etc/fdp
printf '[device]\ndefault = "d3d"\n' > .pixi/envs/default/etc/fdp/config.toml
export PYTHONPATH=<this worktree>
```

- [ ] **Step 3: Checks.** Each command with its expected output:

```bash
pixi run fdp run sh -c 'echo "$default_tree_path"'            # /fdp-d3d/archives/... path
pixi run fdp run sh -c 'env | grep -c "^FDP_DEV_CMOD_"'       # > 0
pixi run fdp catalog                                          # no "cannot be combined"
pixi run fdp -D cmod run sh -c 'echo "$default_tree_path"'    # /fdp-cmod/cmod_archive/... path
pixi run fdp -D d3d run fdp -D cmod run sh -c 'echo "$default_tree_path ${FDP_MDSIP_URL:-no-relay}"'
                                                              # cmod path, no-relay
pixi run python -c 'import MDSplus; c=MDSplus.Connection("pelicanthin://cmod"); print(c.get("getenv(\"default_tree_path\")"))'
                                                              # cmod path
pixi run python -c 'import MDSplus; c=MDSplus.Connection("pelicanthin://d3d"); c.openTree("efit01",198873); print(len(c.get(r"\ipmhd").data()))'
                                                              # 304
```

MAST under plain `fdp run` needs Task 12's toksearch_mast; with it on `PYTHONPATH` too:

```bash
pixi run fdp run python -c 'from toksearch_mast import MastSignal; print(len(MastSignal("summary/ip").fetch(30420)["data"]))'
                                                              # a positive count
```

Negative control:

```bash
rm .pixi/envs/default/etc/fdp/config.toml
pixi run fdp run sh -c 'echo "[${default_tree_path:-unset}]"'  # [unset], plus the "none is the default" warning
```

- [ ] **Step 4: Record results** in the PR description (paths only; no internal hostnames, since fdp is public).

---

### Task 12: toksearch_mast reads `FDP_DEV_MAST_*` (P1m, separate repo)

Repo: `GA-FDP/toksearch_mast` (public). Work in a worktree: `git -C <repos>/toksearch_mast worktree add -b fdp-dev-env <wt>/toksearch-mast-fdp-dev origin/main`.

**Files:**
- Modify: `toksearch_mast/signal/mast.py` (add `_mast_env`, use it), `toksearch_mast/signal/imas.py`, `toksearch_mast/metadata.py`
- Test: `tests/test_env_wiring.py`

- [ ] **Step 1: Write the failing tests** (append to `tests/test_env_wiring.py`)

```python
import unittest
from unittest import mock


class TestNamespacedEnv(unittest.TestCase):
    def test_namespaced_value_wins_over_raw(self):
        from toksearch_mast.signal.mast import _mast_env
        env = {"FDP_DEV_MAST_MAST_ZARR_BASE_URL": "s3://ns",
               "MAST_ZARR_BASE_URL": "s3://raw"}
        with mock.patch.dict("os.environ", env, clear=True):
            self.assertEqual(_mast_env("MAST_ZARR_BASE_URL"), "s3://ns")

    def test_raw_is_the_fallback(self):
        from toksearch_mast.signal.mast import _mast_env
        with mock.patch.dict("os.environ", {"MAST_ZARR_PROTOCOL": "s3"},
                             clear=True):
            self.assertEqual(_mast_env("MAST_ZARR_PROTOCOL"), "s3")
            self.assertEqual(_mast_env("MAST_ZARR_ENDPOINT", "d"), "d")

    def test_required_lookup_reads_the_namespace(self):
        from toksearch_mast.signal.mast import _require_mast_env
        with mock.patch.dict("os.environ",
                             {"FDP_DEV_MAST_MAST_CATALOG_URL": "https://x"},
                             clear=True):
            self.assertEqual(_require_mast_env("MAST_CATALOG_URL"),
                             "https://x")

    def test_signal_built_from_the_namespace_only(self):
        from toksearch_mast import MastSignal
        env = {"FDP_DEV_MAST_MAST_ZARR_BASE_URL": "s3://mast/level2/shots",
               "FDP_DEV_MAST_MAST_ZARR_PROTOCOL": "s3",
               "FDP_DEV_MAST_MAST_ZARR_ENDPOINT": "https://s3.echo.stfc.ac.uk"}
        with mock.patch.dict("os.environ", env, clear=True):
            MastSignal("summary/ip")       # must not raise "not set"
```

- [ ] **Step 2: Run to verify they fail**

Run: `pixi run python -m pytest tests/test_env_wiring.py -q`
Expected: `ImportError: cannot import name '_mast_env'`.

- [ ] **Step 3: Implement.** In `toksearch_mast/signal/mast.py`, replace `_require_mast_env` with:

```python
_NAMESPACE = "FDP_DEV_MAST_"


def _mast_env(var, default=None):
    """The mast device's setting *var*: fdp's namespaced
    ``FDP_DEV_MAST_<var>`` first (present whenever fdp has set up the
    environment, whatever the default device), then the raw name."""
    value = os.environ.get(_NAMESPACE + var)
    if value is None:
        value = os.environ.get(var, default)
    return value


def _require_mast_env(var):
    """``_mast_env(var)``, or an actionable error if unset."""
    value = _mast_env(var)
    if value is None:
        raise RuntimeError(_ENV_NOT_SET_HINT.format(var=var))
    return value
```

Then replace each `os.environ.get("MAST_...", default)` with `_mast_env("MAST_...", default)`:
- `signal/mast.py` lines 96-98 (`MAST_ZARR_PROTOCOL`, `MAST_ZARR_ENDPOINT`, `MAST_ZARR_FILE_NAME_FORMAT`);
- `signal/imas.py` lines 57-60 and 108-110 (import `_mast_env` next to `_require_mast_env` from `.mast`);
- `metadata.py` line 30 (`MAST_CATALOG_SIGNALS_PATH`; import `_mast_env` from `.signal.mast`).

Check none remain: `grep -rn 'os.environ.get("MAST_' toksearch_mast` prints nothing.

- [ ] **Step 4: Run the suite**

Run: `pixi run python -m pytest tests -q -k "not integration"`
Expected: all pass. (`test_integration.py` reads FAIR MAST over the network; run it too if online: `pixi run python -m pytest tests -q`.)

- [ ] **Step 5: Commit and open a PR**

```bash
git add toksearch_mast tests/test_env_wiring.py
git commit -m "Read FDP_DEV_MAST_* first, so MAST works when it is not the default device"
```

PR body: fdp's #41 work makes mast a non-default device in fdp-core, where only `FDP_DEV_MAST_*` is set; this keeps raw `MAST_*` as the fallback, so it works with today's fdp too. It must be released before the fdp-core bless that takes the new fdp.

---

## Release (after review; tags only when the user asks)

1. fdp: PR from `device-config`, review, `gh pr merge --rebase`. Minor version: staging tag per the fdp-release skill.
2. toksearch_mast: PR, merge, patch version, staging tag.
3. P5 (separate spec): fdp-core ships `etc/fdp/config.toml` with `default = "d3d"`, re-adds toksearch_cmod, and blesses both releases together. Never bless this fdp without that file.
