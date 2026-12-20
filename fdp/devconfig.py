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
