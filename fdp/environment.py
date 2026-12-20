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

"""FDP environment configuration.

``setup_environment`` writes every installed device's settings into
``os.environ`` as ``FDP_DEV_<DEV>_<VAR>``, and the default device's also
under their raw names. See
docs/superpowers/specs/2026-12-20-fdp-device-config-design.md.
"""

import os
import sys
import warnings
from pathlib import Path

from . import auth
from fdp_schema import mds_tree_path

# Selection moved to fdp/devices.py; re-exported so existing imports of
# `fdp.environment._resolve_device_handle` (cli.py, tests, downstream shims
# in toksearch_d3d / toksearch_mast) keep working.
from .devices import (  # noqa: F401
    candidate_devices, explicit_device_name,
    resolve_for_capability, _resolve_device_handle,
)
from .catalog import catalog as _catalog
from . import devconfig
from .devconfig import DEFAULT_VAR, prefix
from .devices import NoDevicesError, _NO_DEVICES, _handle


def _locator_kinds(handle) -> set:
    if handle is None:
        return set()
    return {l.kind for l in handle.schema.locators}


def _has_pelican_transport(handle) -> bool:
    if handle is None:
        return False
    return any(
        getattr(l, "transport", None) in ("pelican", "xrootd")
        for l in handle.schema.locators
    )



def process_defaults() -> dict:
    """fdp's own process plumbing, the same for every device: the
    environment's bin/ first on PATH, single-threaded numerics, and the CA
    bundle libfdpio reads. Any ``[env]`` table overrides all but PATH."""
    env_dir = Path(sys.executable).parent.parent
    bin_dir = str(env_dir / "bin")
    path = os.getenv("PATH", "")
    if path.split(":", 1)[0] != bin_dir:
        path = f"{bin_dir}:{path}"
    return {
        "MKL_NUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "PATH": path,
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
    """Process defaults plus locator-derived settings, as one dict, for
    ``build_device_config``; the CA bundle only for Pelican devices."""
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


def _tokamak_env(handle) -> dict[str, str]:
    """Derive tokamak-specific env vars from a TokamakHandle's locators.

    The D3D output is pinned by test_env_parity.py: the legacy
    Device.to_env() values, except default_tree_path, which is in the
    mdsip-pelican form since 0.14.0.
    """
    out: dict[str, str] = {}
    delim = handle.extra_env.get("SYS_D3_DELIM", ";")

    # default_tree_path: every mds_tree locator's search path, with each
    # server's paths merged into one `server::a|b` entry for mdsip-pelican.
    mds = [l for l in handle.schema.locators if l.kind == "mds_tree"]
    if mds:
        out["default_tree_path"] = mds_tree_path(
            [p for m in mds for p in m.search_path], delim)

    # The origin's mdsip relay, which toksearch prefers to reading tree files.
    mdsip = [l for l in handle.schema.locators if l.kind == "mdsip"]
    if mdsip:
        out["FDP_MDSIP_URL"] = mdsip[0].url

    # PTDATA_JSON_INDEX_DIR — last ptdata_indexed wins if multiple.
    # When that locator carries an index_pattern, index_dir is the PARENT
    # and PTDATA_JSON_INDEX_PATTERN tells the libfdpio plugin to select the
    # latest matching subdir at read time.
    ptd = [l for l in handle.schema.locators if l.kind == "ptdata_indexed"]
    if ptd:
        out["PTDATA_JSON_INDEX_DIR"] = ptd[-1].index_dir
        if ptd[-1].index_pattern:
            out["PTDATA_JSON_INDEX_PATTERN"] = ptd[-1].index_pattern

    # Zarr-store locators → env consumed by zarr-based signal packages
    # (e.g. toksearch_mast). v1 emits the first zarr_store locator.
    zarr = [l for l in handle.schema.locators if l.kind == "zarr_store"]
    if zarr:
        z = zarr[0]
        out["MAST_ZARR_BASE_URL"] = z.base_url
        out["MAST_ZARR_PROTOCOL"] = z.protocol
        out["MAST_ZARR_FILE_NAME_FORMAT"] = z.file_name_format
        if z.endpoint:
            out["MAST_ZARR_ENDPOINT"] = z.endpoint

    # HTTP metadata catalog → env for parquet/REST shot-list helpers.
    cat = [l for l in handle.schema.locators if l.kind == "http_catalog"]
    if cat:
        c = cat[0]
        out["MAST_CATALOG_URL"] = c.base_url
        out["MAST_CATALOG_SHOTS_PATH"] = c.shots_path
        if c.signals_path:
            out["MAST_CATALOG_SIGNALS_PATH"] = c.signals_path

    # The per-shot versioned store. catalog/ and views/ sit directly beneath
    # the device's pelican_root, and a client resolves versions against it --
    # reading the catalog from where THIS process can reach it, which is not
    # the same place the origin's own tree paths point to.
    #
    # Emitted for any device with a pelican_root, store or not. A device
    # without one resolves nothing: unpinned reads fall back as before, and a
    # pinned read refuses rather than inventing an answer.
    if handle.schema.pelican_root:
        out["FDP_STORE_ROOT"] = handle.schema.pelican_root

    # extra_env passes through verbatim, so a deployment can point elsewhere.
    out.update(handle.extra_env)
    return out


def apply_environment(config: dict, env: dict) -> None:
    """Apply config to env, preserving existing values except PATH.

    Kept for released toksearch_d3d builds, which call it at import time;
    ``setup_environment`` and ``fdp env`` do not use it. It writes raw names
    only and never clears a key, so it knows nothing of ``FDP_DEV_*``.
    """
    if "PATH" in config:
        env["PATH"] = config["PATH"]
    for k, v in config.items():
        if k == "PATH" or v is None:
            continue
        env.setdefault(k, str(v))


def build_device_config(handle) -> dict:
    """One device's raw settings plus fdp's process defaults, as one dict.

    Kept for released toksearch_d3d builds, which call it at import time;
    ``setup_environment`` and ``fdp env`` do not use it."""
    config = _generic_config(handle)
    config.update(_tokamak_env(handle))
    return config


def resolve_bearer_token(handle, bearer_token=None) -> "str | None":
    """A usable bearer token for a device, or None. Never interactive.

    Kept for toksearch_d3d's staging-0.20.0 tag and user scripts that import
    it; ``setup_environment`` resolves tokens itself."""
    return auth.get_valid_token(handle, explicit=bearer_token)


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
                          "it. Run `fdp login` for a fresh one.")
            del view[key]
    return view


def _layers_without_expired_tokens(layers, token_vars) -> list:
    """*layers* with expired bearer tokens removed from their device tables,
    warning for each, so the device falls back to its stored token."""
    for layer in layers:
        for name, var in sorted(token_vars.items()):
            table = layer.devices.get(name, {})
            value = table.get(var)
            if value and auth._is_expired_jwt(value):
                warnings.warn(f"{layer.source}: [devices.{name}] {var} is "
                              "set but its token is expired; ignoring it. "
                              "Run `fdp login` for a fresh one.")
                del table[var]
    return layers


def _resolve(env, *, drop_expired=False) -> devconfig.Resolution:
    """Resolve *env*. With *drop_expired*, expired tokens are also removed
    from *env* itself, so children do not inherit them."""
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
    if drop_expired:
        for key in set(env) - set(view):
            del env[key]
    layers = _layers_without_expired_tokens(devconfig.file_layers(),
                                            token_vars)
    return devconfig.resolve(view, bases, layers, token_vars)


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
    res = _resolve(os.environ, drop_expired=True)
    if overrides:
        if res.default is None:
            raise ValueError("setup_environment(**overrides) applies them to "
                             "the default device, and none is set")
        p = prefix(res.default)
        for key, value in overrides.items():
            os.environ[p + key] = str(value)
        res = _resolve(os.environ, drop_expired=True)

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
