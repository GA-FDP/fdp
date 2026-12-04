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

"""fdp - Fusion Data Platform CLI.

Public surface:

- ``catalog``: Tokamak catalog singleton (fdp_schema.catalogs entry points).
- ``setup_environment(device=None, bearer_token=None)``: apply FDP env
  vars to ``os.environ`` for the chosen tokamak.
- ``mds_tree_path(entries)``: MDSplus search path in mdsip-pelican form.
- ``FdpFileSystem``: XRootD wrapper used by ``fdp-cli ls``.
"""

import os as _os

from .catalog import catalog
from .environment import setup_environment, apply_environment
from fdp_schema import mds_tree_path
from . import _version

__version__ = _version.get_versions()["version"]


def __getattr__(name):
    # Importing XRootD starts XrdCl, which reads its plugin dir and token
    # once; doing that at `import fdp` would defeat setup_environment().
    if name == "FdpFileSystem":
        from .filesystem import FdpFileSystem
        return FdpFileSystem
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main_logo_path() -> str | None:
    """Return the filesystem path to the FDP main brand logo, or ``None``.

    The PNG ships as package data under ``fdp/logos/``. Consumers
    (notably the toksearch chat GUI) call this to stylize their
    surface with the FDP mark when running inside the platform's
    ecosystem. Returns ``None`` if the asset isn't installed (e.g.,
    a sdist-only build or a future stripped-down deployment).
    """
    candidate = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                                "logos", "FDP Main Logo.png")
    return candidate if _os.path.isfile(candidate) else None


__all__ = [
    "catalog",
    "setup_environment",
    "apply_environment",
    "mds_tree_path",
    "FdpFileSystem",
    "main_logo_path",
    "__version__",
]
