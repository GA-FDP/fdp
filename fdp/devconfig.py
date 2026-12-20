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
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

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
    Two installed names with the same prefix are a ConfigError.
    """
    names = list(names)
    by_prefix = {}
    for name in names:
        other = by_prefix.setdefault(prefix(name), name)
        if other != name:
            raise ConfigError(f"devices {other!r} and {name!r} both map to "
                              f"{prefix(name)}*; rename one")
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
