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


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _key(key, source, table) -> str:
    if not _NAME.fullmatch(key):
        raise ConfigError(f"{source}: [{table}] has an invalid variable "
                          f"name {key!r}")
    return key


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
    layer.env = {_key(k, path, "env"): _string(v, path, f"env.{k}")
                 for k, v in _table(data, "env", path).items()}
    for name, table in _table(data, "devices", path).items():
        if not isinstance(table, dict):
            raise ConfigError(f"{path}: [devices.{name}] must be a table")
        layer.devices[name] = {
            _key(k, path, f"devices.{name}"):
                _string(v, path, f"devices.{name}.{k}")
            for k, v in table.items()}
    return layer


def _exists(path: Path, *, regular=False) -> bool:
    try:
        return path.is_file() if regular else path.exists()
    except OSError:
        return False


def _search_top(start: Path, home: Path) -> Path:
    """The highest directory searched: the enclosing git repository root, but
    never above *home* when *start* is under it; else *home*; else *start*."""
    under_home = start == home or home in start.parents
    for d in (start, *start.parents):
        if _exists(d / ".git") or (under_home and d == home):
            return d
    return start


def find_project_file(start: Path, home: Path) -> "Path | None":
    """The first ``fdp.toml`` walking up from *start* to ``_search_top``."""
    start, home = Path(start).resolve(), Path(home).resolve()
    top = _search_top(start, home)
    for d in (start, *start.parents):
        candidate = d / PROJECT_FILE
        if _exists(candidate, regular=True):
            return candidate
        if d == top:
            return None
    return None


def env_file_path(prefix_dir=None) -> Path:
    """The environment file: ``<sys.prefix>/etc/fdp/config.toml``."""
    base = Path(sys.prefix) if prefix_dir is None else Path(prefix_dir)
    return base / "etc" / "fdp" / "config.toml"


def file_layers(cwd=None, home=None, prefix_dir=None) -> "list[Layer]":
    """The file layers, highest priority first: the project ``fdp.toml``,
    ``~/.fdp/config.toml``, then the environment file. Absent files are
    skipped."""
    home = Path.home() if home is None else home
    if cwd is None:
        try:
            cwd = Path.cwd()
        except OSError:
            cwd = None
    project = None if cwd is None else find_project_file(cwd, home)
    paths = [project, Path(home) / ".fdp" / "config.toml",
             env_file_path(prefix_dir)]
    layers = []
    for path in paths:
        if path is not None:
            layer = read_layer(path)
            if layer is not None:
                layers.append(layer)
    return layers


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
            if not raw or any(o.get(var) == raw for o in others):
                continue
            own[var] = raw
        own.update(dev_env[default])

    neutral = {}
    for layer in reversed(layers):
        neutral.update(layer.env)
    return Resolution(default, source, settings, neutral, dict(token_vars))
