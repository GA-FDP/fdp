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

Two halves: a *generic* config (XRootD plugin path, thread-affinity vars,
TDSVER, etc.) that applies regardless of tokamak; and a *tokamak* config
(MDSplus tree paths, PTData index, etc.) from the catalog. Merged into
``os.environ`` by ``setup_environment``.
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
from .config import read_default_device as _config_default_device  # noqa: F401
from .devices import (  # noqa: F401
    active_handles, candidate_devices, resolve_for_capability,
    _resolve_device_handle,
)
# The one remedy string for "you must pick a device", shared so composition
# and selection never drift into two divergent sets of instructions.
from .devices import _CHOOSE_HINT


def _get_default_xrd_pluginconfdir() -> str | None:
    """Find XRootD client plugin config dir based on the active env.

    Order:
      1. CONDA_PREFIX (set by activated conda envs)
      2. PREFIX (set by rattler-build inside a recipe test)
      3. existing XRD_PLUGINCONFDIR env var
    """
    conda_prefix = os.getenv("CONDA_PREFIX", None)
    prefix = os.getenv("PREFIX", None)

    def _plugin_conf_path(base_dir: str) -> str:
        return os.path.join(base_dir, "etc", "xrootd", "client.plugins.d")

    if conda_prefix is not None:
        return _plugin_conf_path(conda_prefix)
    elif prefix is not None:
        return _plugin_conf_path(prefix)
    else:
        val = os.getenv("XRD_PLUGINCONFDIR", None)
        if val is None:
            warnings.warn(
                "XRD_PLUGINCONFDIR is not set. "
                "This may cause problems with FDP access."
            )
        return val


def _locator_kinds(handle) -> set:
    if handle is None:
        return set()
    return {l.kind for l in handle.schema.locators}


def _has_xrootd_transport(handle) -> bool:
    if handle is None:
        return False
    return any(
        getattr(l, "transport", None) in ("pelican", "xrootd")
        for l in handle.schema.locators
    )



def _generic_config(handle=None) -> dict:
    """FDP env vars. Universal vars are always emitted; transport/auth
    vars only when the device declares a locator that needs them. With
    handle=None only the universal vars are returned."""
    env_dir = Path(sys.executable).parent.parent
    lib_dir = env_dir / "lib"
    bin_dir = env_dir / "bin"

    config = {
        # Thread-affinity vars (keep NumPy / MKL single-threaded)
        "MKL_NUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        # Prepend env's bin/ to PATH
        "PATH": f"{bin_dir}:{os.getenv('PATH', '')}",
    }

    kinds = _locator_kinds(handle)

    # XRootD / Pelican transport — only for pelican/xrootd locators.
    if _has_xrootd_transport(handle):
        config.update({
            "XRDCP_ALLOW_HTTP": "true",
            "XRD_PELICANUSEAUTHHEADERS": "true",
            "XRD_CURLDISABLEPREFETCH": "1",
            "XRD_PLUGINCONFDIR": _get_default_xrd_pluginconfdir() or "",
            "X509_CERT_FILE": str(env_dir / "ssl" / "cacert.pem"),
        })

    # MDSplus TDI search path — only with an mds_tree locator. MDSplus takes
    # the first match along the path, so mdsip-fdp's PTDATA2/PTHEAD2 under
    # share/fdp/tdi replace the copies in mdsplus's tdi/d3d, which stock TDI
    # cannot compile.
    if "mds_tree" in kinds:
        site_tdi = env_dir / "share" / "fdp" / "tdi"
        tdi = [site_tdi] if site_tdi.is_dir() else []
        config["MDS_PATH"] = ";".join(str(p) for p in tdi + [env_dir / "tdi"])

    # PTData library hookup — only with a ptdata_indexed locator.
    if "ptdata_indexed" in kinds:
        shlib = ".dylib" if sys.platform == "darwin" else ".so"
        config.update({
            "PTDATA_LOC": os.getenv("PTDATA_LOC", "1"),
            "PTDATA_LIBRARY": str(lib_dir / f"libd3{shlib}"),
            # mdsip-fdp's PTDATA2/PTHEAD2 TDI (share/fdp/tdi) BUILD_CALL this.
            "PTD3D_LIBRARY": str(lib_dir / f"libptd3d{shlib}"),
            "PTDATA_PLUGIN_LIB": str(lib_dir / f"libjson_index_plugin{shlib}"),
        })

    # pymssql TLS requirement — only with a sql locator.
    if "sql" in kinds:
        config["TDSVER"] = "7.0"

    return config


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

    PATH is overwritten unconditionally because config["PATH"] is built
    by prepending env's bin/ to the existing PATH at config-build time;
    we must always write it through to honor that prepending.

    Note: ``setdefault`` semantics mean this never *clears* a key already in
    ``env``. FDP assumes one device per process (one device package per pixi
    env); switching devices within a single process would leave the prior
    device's vars (e.g. ``MAST_*`` vs ``XRD_*``) stale. That is not a
    supported workflow.
    """
    if "PATH" in config:
        env["PATH"] = config["PATH"]
    for k, v in config.items():
        if k == "PATH" or v is None:
            continue
        env.setdefault(k, str(v))


def build_device_config(handle) -> dict:
    """Assemble the full env-var dict for a resolved device handle:
    generic (locator-gated) config merged with the tokamak's catalog env.
    Shared by setup_environment() and the `fdp-cli env` CLI so the printed env
    and the in-process env never drift."""
    config = _generic_config(handle)
    config.update(_tokamak_env(handle))
    return config


class DeviceEnvConflict(ValueError):
    """Two registered devices assign different values to the same env var.

    Subclasses ValueError so cli.main's handler renders it as a clean
    message rather than a traceback.
    """


def compose_device_config(handles) -> dict:
    """Merge several devices' env dicts into one.

    Devices are merged in catalog-name order -- ``active_handles`` already
    sorts, but this is public and callers may pass any iterable, so the sort
    is what makes the conflict message deterministic rather than a function
    of entry-point discovery order.

    Keys that several devices set to the *same* value (the thread-affinity
    vars and PATH) merge silently; only a genuine disagreement is an error.
    Values are compared as strings because that is what actually reaches the
    environment (``apply_environment`` stringifies too), so ``1`` and ``"1"``
    from two devices' ``extra_env`` are the agreement they look like.
    """
    merged: dict = {}
    source: dict = {}
    for handle in sorted(handles, key=lambda h: h.schema.name):
        name = handle.schema.name
        for key, value in build_device_config(handle).items():
            if value is None:
                continue  # matches apply_environment, which skips None
            value = str(value)
            if key in merged and merged[key] != value:
                raise DeviceEnvConflict(
                    f"Devices {source[key]!r} and {name!r} set {key} to "
                    f"different values, so their environments cannot be "
                    f"combined:\n"
                    f"  {source[key]} = {merged[key]}\n"
                    f"  {name} = {value}\n"
                    f"{_CHOOSE_HINT}"
                )
            if key not in merged:
                # First writer wins the attribution: a later device that
                # *agrees* is not part of any subsequent disagreement.
                merged[key] = value
                source[key] = name
    return merged


def resolve_bearer_token(handle, bearer_token=None) -> "str | None":
    """Resolve a usable bearer token for a device, or None when the device
    declares no bearer auth or nothing usable is found. Delegates to
    fdp.auth; never triggers an interactive flow."""
    return auth.get_valid_token(handle, explicit=bearer_token)


def _apply_tokens(handles, bearer_token, auto_login) -> None:
    """Resolve and export a bearer token for each device that wants one.

    Auto-login fires only when exactly one registered device declares bearer
    auth. With several, we cannot justify choosing whose consent flow to
    launch, so we emit the env without tokens and say what to run. This keeps
    today's behavior identical (d3d needs a token, mast does not) and fails
    toward "no surprise prompt".

    The warning only fires on the non-interactive ``get_valid_token`` path.
    On the interactive ``ensure_token`` path (single bearer device +
    auto_login), ``ensure_token`` already warns for itself, so warning again
    here would double up on the common ``fdp-cli run`` case.
    """
    bearers = [h for h in handles if auth.bearer_env(h) is not None]
    single = len(bearers) == 1
    interactive = auto_login and single
    for handle in bearers:
        if interactive:
            token = auth.ensure_token(handle, explicit=bearer_token)
        else:
            token = auth.get_valid_token(handle, explicit=bearer_token)
        if token is not None:
            os.environ[auth.bearer_env(handle)] = token
            auth.warn_if_expiring(handle, token)
        elif not interactive and not os.environ.get("FDP_NO_AUTO_LOGIN"):
            suffix = "" if single else f" --device {handle.schema.name}"
            warnings.warn(
                f"No valid bearer token for device "
                f"'{handle.schema.name}'; run `fdp-cli login{suffix}`."
            )


def setup_environment(
    device: str | None = None,
    bearer_token: str | None = None,
    *,
    auto_login: bool = False,
    **overrides,
) -> None:
    """Populate os.environ with FDP variables.

    With no device selected, every registered device's environment is
    composed; a genuine key conflict raises DeviceEnvConflict. Selecting a
    device (argument, $FDP_DEFAULT_DEVICE, or ~/.fdp/config.toml) narrows to
    that one. Env emission is locator-driven. Mutates os.environ in place and
    is safe to call repeatedly.

    Call it before importing toksearch, MDSplus, ptdata or XRootD: loading
    libXrdCl starts it, and it reads its plugin dir and bearer token then.
    """
    # Loading the catalog imports device packages, which may set env vars
    # and start XrdCl themselves; compare against the env XrdCl started with.
    started = _xrdcl_started()
    before = dict(os.environ)
    handles = active_handles(device)
    if not started:
        started = _xrdcl_started()
        before = dict(os.environ)
    read_at_start = ["XRD_PLUGINCONFDIR"] + [
        e for e in (auth.bearer_env(h) for h in handles) if e]

    apply_environment(compose_device_config(handles), os.environ)

    for key, value in overrides.items():
        os.environ[key] = str(value)

    _apply_tokens(handles, bearer_token, auto_login)
    if started:
        _warn_too_late_for_xrdcl(
            [k for k in dict.fromkeys(read_at_start)
             if os.environ.get(k) != before.get(k)])


class XrdClStartedWarning(RuntimeWarning):
    """setup_environment() changed a value XrdCl had already read."""


def _xrdcl_started() -> bool:
    # libXrdCl starts from a static initializer, so loaded means started;
    # MDSplus and ptdata load it too, not only the Python bindings.
    if sys.platform == "darwin":
        return any("libXrdCl" in name for name in _dyld_images())
    try:
        with open("/proc/self/maps") as maps:
            return "libXrdCl" in maps.read()
    except OSError:
        return "pyxrootd.client" in sys.modules or "MDSplus" in sys.modules


def _dyld_images() -> list:
    import ctypes
    libc = ctypes.CDLL(None)
    libc._dyld_get_image_name.restype = ctypes.c_char_p
    libc._dyld_get_image_name.argtypes = [ctypes.c_uint32]
    names = (libc._dyld_get_image_name(i)
             for i in range(libc._dyld_image_count()))
    return [n.decode(errors="replace") for n in names if n]


def _warn_too_late_for_xrdcl(changed: list) -> None:
    if not changed:
        return
    warnings.warn(
        f"setup_environment() set {', '.join(changed)} after the XRootD "
        "client had already started in this process, so XRootD will not see "
        "the change and MDSplus reads over Pelican will fail (TreeFOPENR). "
        "Call setup_environment() before importing toksearch, MDSplus, "
        "ptdata or XRootD, or launch the process under `fdp-cli run`.",
        XrdClStartedWarning, stacklevel=3)
