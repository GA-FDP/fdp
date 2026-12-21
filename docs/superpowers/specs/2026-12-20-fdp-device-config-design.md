# fdp device configuration: layered config, `FDP_DEV_*` namespace, default device

**Date:** 2026-12-20
**Status:** design agreed in brainstorming; not built.
**Issue:** #41. Sub-project P1 of the device-configuration decomposition
(kept in the FDP workspace notes). Supersedes the env-composition design of
`2026-07-21-fdp-device-resolution-design.md`: composition, the conflict error,
and the per-command device rules for `run`/`env` go away. That spec's
capability scoping for `ls` and `login` stays.
**Builds on:** #56 (toksearch_d3d#48), whose "inherited from another device"
rule this design absorbs.

## Problem

With more than one device installed, fdp combines every device's environment
into one process environment. MDSplus-backed devices all set
`default_tree_path`, and any device with a versioned store sets
`FDP_STORE_ROOT`, so d3d and cmod together make plain `fdp run`, `fdp env` and
`fdp catalog` fail with "Devices 'cmod' and 'd3d' set default_tree_path to
different values". That kept toksearch_cmod out of fdp-core.

The root cause is that device settings live in the shell under the raw names
the libraries read, so only one device can be represented at a time. Since
the XRootD removal, MDSplus and ptdata read those settings on every open, not
when they load, so nothing forces them to sit in the shell any more.

## Principles

1. The application chooses the device (a signal's `device=`, P2). Users are
   never required to declare a device before running a script.
2. Device settings travel under `FDP_DEV_<DEV>_<VAR>`; raw names exist for one
   device at a time.
3. Whether a variable is device-scoped depends on where it comes from, never
   on a list of names in fdp.
4. A read that names no device uses the **default device**, which is
   configuration, not a guess. Existing installs get `d3d`.

## 1. Sources and resolution

Layers, highest priority first:

| # | Layer | Scope |
|---|---|---|
| 1 | `os.environ` `FDP_DEV_<DEV>_<VAR>` and `FDP_DEFAULT_DEVICE`, set from Python (`fdp.configure`) or the shell | per device |
| 2 | Raw variables in the shell (`BEARER_TOKEN`, `default_tree_path`, ...) | the default device only; see "Copies" |
| 3 | `fdp.toml`: the first found walking up from the current directory, stopping at the enclosing git repository root, or at `$HOME` outside a repository; outside both, only the current directory | any |
| 4 | `~/.fdp/config.toml` | any |
| 5 | The environment file `<prefix>/etc/fdp/config.toml`, where `<prefix>` is the running Python's environment (`sys.prefix`, which is `$CONDA_PREFIX` when it is activated) | any |
| 6 | The device's catalog entry (locators and `extra_env`) | per device |

The environment file is the installer's baseline, so the user's own choice
(`fdp device use`, which writes `~/.fdp/config.toml`) overrides it, and a
project pins its device with `fdp.toml` above both.

Beneath all layers sit fdp's own process defaults (the environment's `bin/`
prepended to `PATH`, the thread-count variables, the CA bundle). They are
device-neutral and any `[env]` table overrides them.

### Config file schema (layers 3 to 5)

```toml
[device]
default = "d3d"

[env]                      # device-neutral: any valid name, exported raw
OMP_NUM_THREADS = "4"

[devices.cmod]             # device-scoped: any valid name
default_tree_path = "pelican://..."
```

Every table is optional. Values are strings: TOML integers become their decimal text,
booleans become `true` or `false`, and anything else is an error naming the
file and key. A valid name is a shell variable name,
`[A-Za-z_][A-Za-z0-9_]*`, so `fdp env` output always evaluates; any other key
is an error naming the file and table. The existing `[device]` and `[llm]` tables of `~/.fdp/config.toml` are unchanged.

### Per-variable merge

Resolution is per variable, not per file: for each device and each variable,
the highest layer that sets it wins. A project `fdp.toml` that sets only
`default_tree_path` for cmod inherits every other cmod setting from the layers
below. `[env]` tables merge the same way.

### Default device

`FDP_DEFAULT_DEVICE`, then `[device] default` in layers 3, 4 and 5
(`fdp.toml`, `~/.fdp/config.toml`, the environment file), in that order. If none sets it and exactly one device is installed, that device. If
none sets it and several are installed, there is no default (section 2 says
what happens).

### Device-name mapping

The prefix is the device name upper-cased, with every character other than a
letter, digit or underscore replaced by `_`: `cmod` gives `FDP_DEV_CMOD_`.
Reading `FDP_DEV_*` back, fdp matches installed device names longest first, so
a name containing `_` parses unambiguously. `FDP_DEV_*` variables and
`[devices.x]` tables for devices that are not installed are ignored: shells
and config files are shared across environments. Two installed names that
map to the same prefix (`c-mod`, `c_mod`) are an error. A name that is a
prefix of an uninstalled one (`c` and `c_mod`) reads the other's variables as
its own (`FDP_DEV_C_MOD_X` as `c`'s `MOD_X`); that only adds an unused
variable, so it is accepted.

### Copies

A raw variable whose value equals some installed device's resolved
`FDP_DEV_<DEV>_<VAR>` for the same variable, and that device is not the
default, is a copy fdp made for that device (an outer `fdp run`), not a user
override. It is ignored as layer 2. This is #56's rule, decided from the
environment alone, and it is what keeps a nested `fdp -D cmod run` inside
`fdp -D d3d run` from inheriting d3d's tree path, relay URL or token.

Two consequences are accepted. A real override that happens to equal another
device's value is indistinguishable from a copy and is ignored; where two
devices share a value, overriding to it changes nothing anyway. And an empty
raw value is never an override, so an unset CI secret exported as
`BEARER_TOKEN=""` does not hide the stored login token.

A third consequence follows from layer 1 outranking layer 2, and is accepted
and documented rather than changed. An `fdp run` shell inherits every
device's `FDP_DEV_<DEV>_<VAR>`, so editing a raw name there (`export
BEARER_TOKEN=...`, a new `MDS_PATH`) is reverted the next time fdp sets up the
environment: a nested `fdp run`, or a script that calls `setup_environment`.
To change a setting inside an `fdp run` shell, set `FDP_DEV_<DEV>_<VAR>` or
call `fdp.configure` from Python.

## 2. What fdp writes, and the CLI

`setup_environment()` (called by `fdp run`, `fdp env` and every command that
needs an environment) resolves the layers and writes into `os.environ`:

- for every installed device, each resolved variable as
  `FDP_DEV_<DEV>_<VAR>`;
- `FDP_DEFAULT_DEVICE`, when a default resolves;
- the merged `[env]` values and fdp's process defaults, raw;
- the default device's resolved variables, raw, overwriting what was there
  (a raw user override was already folded in as layer 2, and copies were set
  aside);
- removal of any raw variable that is a copy of another device's value and
  that the default device does not set (another device's `FDP_MDSIP_URL`,
  for example).

Because every device's resolved settings are written as `FDP_DEV_*`, a process
started under `fdp run` inherits its parent's resolution as layer 1: a nested
fdp in another project directory keeps the parent's values rather than reading
its own `fdp.toml`. This is intended; it is what keeps workers and helpers
consistent with the process that started them.

With no default and several devices installed, no device-scoped raw variable
is written, and `setup_environment` issues a `NoDefaultDevice` warning (a
`UserWarning` subclass, so callers can filter or catch it; Python prints it
to stderr):

```
fdp: several devices are installed (cmod, d3d, mast) and none is the default;
     reads that name no device will fail. Set one in fdp.toml
     ([device] default = "..."), with `fdp device use <name>`, or with
     FDP_DEFAULT_DEVICE.
```

CLI:

- `-D <dev>` means "default device for this command": exactly
  `FDP_DEFAULT_DEVICE=<dev>` for the invocation, also passed to the child.
  The MDSplus `pelicanthin://<dev>` helper (`fdp -D <dev> run mdsip`) relies on
  this.
- `fdp env` prints exactly the changes `fdp run` would make: `export` lines,
  and `unset` lines for removed copies.
- `fdp login`, `fdp logout` and `fdp device` already build no environment.
  `fdp catalog` and `fdp ls` keep building it: they act on the default device
  (or `-D`), and building can no longer fail on a conflict. `ls` and `login`
  keep their capability rules for choosing a device.
- `fdp device use <dev>` keeps writing `~/.fdp/config.toml`, which outranks
  the environment file. When a higher layer overrides it, it says which (an
  `fdp.toml` path or `FDP_DEFAULT_DEVICE`).
- Removed: `compose_device_config`, `DeviceEnvConflict` and the "cannot be
  combined" error. `_drop_other_devices_values` from #56 is replaced by the
  copy rule.

## 3. Python API

- `fdp.configure(device=None, *, default_device=None, **vars)`: layer 1 from
  Python. `default_device=` writes `FDP_DEFAULT_DEVICE`;
  `fdp.configure("cmod", default_tree_path=...)` writes
  `FDP_DEV_CMOD_default_tree_path`, always overwriting. It then re-runs
  `setup_environment()` so the raw copies for the default device stay
  consistent. An unknown device raises `ValueError` listing the installed
  ones; `**vars` without a device raises `TypeError` (device-neutral values are
  plain `os.environ`).
- `fdp.device_settings(name) -> dict[str, str]`: one device's resolved raw
  settings, from layers 1 to 6, without changing the environment.
- `fdp.default_device() -> str | None`.
- `setup_environment(device=None, bearer_token=None, *, auto_login=False,
  **overrides)`: signature unchanged. `device` means `-D`; `overrides` apply
  to the default device as layer 1, so
  `toksearch_d3d.setup_environment(PTDATA_LOC="2")` keeps working.

Writing `os.environ` (rather than an in-memory layer) is deliberate: settings
reach forked workers, subprocesses and the pelicanthin helper the way the
environment already does. Ray and Spark workers do not inherit it; toksearch
passes `FDP_DEV_*` and `FDP_DEFAULT_DEVICE` to them (P2).

## 4. Tokens

Each device with bearer auth gets its token as `FDP_DEV_<DEV>_<name>`, where
`<name>` is its catalog `auth.env` (`BEARER_TOKEN` for d3d and cmod).
Per device, highest first:

1. an explicit token (`--bearer-token`, `bearer_token=`), for the default
   device;
2. `FDP_DEV_<DEV>_<name>`;
3. a raw `<name>` in the shell, for the default device only, unless it is a
   copy (section 1);
4. that device's `fdp login` cache;
5. `~/.fdp/token`.

Expired JWTs are skipped with a warning, as now. Tokens in config files
(`[devices.d3d] BEARER_TOKEN = "..."`) are allowed and rank between items 3
and 4, but expired ones are ignored with the same warning, so the stored token
applies. A project `fdp.toml` should not hold a token, because it may be
committed. The raw `BEARER_TOKEN` is the default device's token, so CI and
anything reading the raw name behave as today. Interactive auto-login fires only for the default device; a missing
token for another device is silent in P1 (toksearch reports it at read time
in P2).

Every process under `fdp run` carries every installed device's token, not one.
Accepted: they are 24-hour read tokens in the user's own processes, and
filling them lazily would put fdp back on the read path.

## 5. Compatibility

- **d3d users:** unchanged once the default is `d3d` (P5 ships it in the
  environment file). Raw variables, `fdp run`, `setup_environment()` and
  `toksearch_d3d.setup_environment(**overrides)` behave as today.
- **MAST:** mast is not the default, so under plain `fdp run` it gets only
  `FDP_DEV_MAST_*`. toksearch_mast's MastSignal and metadata helpers read
  `MAST_*` raw, so they would break. toksearch_mast is changed to read
  `FDP_DEV_MAST_<VAR>` first and fall back to the raw name; this ships before
  the fdp-core bless that takes this fdp.
- **`PTDATA_LOC`:** the catalog base sets it to `1`; a user's own raw
  `PTDATA_LOC` reaches the default device as a layer-2 override.
- **The pelicanthin helper:** works through `-D`, no change.
- **CI `BEARER_TOKEN`:** works as the default device's token.
- **Ordering constraint:** a d3d+mast install with no default gets no raw d3d
  variables. This fdp must never be blessed into fdp-core without the
  environment file setting `default = "d3d"` (P5); the fdp-core gate checks
  that plain `fdp run` sets d3d's `default_tree_path`.

## 6. Errors

- Malformed TOML in any layer: error naming the file and the parse error
  (today `read_default_device` silently ignores a broken file; a silent
  fallback is the failure mode this stack keeps hitting).
- Default device not installed: error naming the layer that set it, e.g.
  `default device 'cmod' (from /path/to/fdp.toml) is not installed;
  installed: d3d, mast`.
- Unknown `[devices.x]` or `FDP_DEV_X_*`: ignored.
- A non-string, non-integer, non-boolean value: error naming file and key.
- A variable name that is not a shell name: error naming file and table.

## 7. Testing

Unit (fdp, fake catalogs as in `tests/test_capabilities.py`):

- precedence across all six layers, table-driven, one row per adjacent pair,
  plus per-variable merge across files;
- `fdp.toml` discovery: stops at the git root, at `$HOME` outside a repo,
  first file wins, none found;
- default device: each source, sole installed device, none with several (the
  notice, and no device-scoped raw variables);
- name mapping and longest-match parsing;
- copies: a d3d copy inside `-D cmod` and the reverse; a user value equal to
  nothing is kept; another device's own-only key is removed;
- token order, including an expired `FDP_DEV_*` token and a raw token that is
  another device's copy;
- `configure` writes and re-runs setup; `device_settings` changes nothing;
- `fdp env` output equals the changes `fdp run` makes;
- `fdp catalog` works with two devices that would have conflicted.

Integration, in a scratch environment with this fdp, fdp-core, toksearch_cmod
and the environment file:

- plain `fdp run` gives d3d's raw `default_tree_path` and both `FDP_DEV_` sets;
- `fdp -D cmod run`, `fdp -D cmod run` nested in `fdp -D d3d run`, and the
  `pelicanthin://cmod` server all report cmod's tree path;
- `pelicanthin://d3d` reads efit01 `\ipmhd` for 198873;
- a MAST read works under plain `fdp run` (with the toksearch_mast change);
- negative control: without the environment file, plain `fdp run` sets no
  `default_tree_path` and prints the notice.

## 8. Release

fdp minor version (behaviour change; the conflict error is gone). toksearch_mast
patch (reads `FDP_DEV_MAST_*`). Both through staging. The fdp-core bless
(environment file, toksearch_cmod membership, gate checks) is P5's spec; it
must take both releases together.

## Out of scope

- Per-read device application in toksearch, Ray/Spark propagation, and
  device-keyed caches (P2).
- toksearch_d3d and toksearch_cmod binding their device (P3), apart from the
  MAST change pulled forward here.
- Whether plain `fdp run` keeps exporting the default device's raw variables
  once P2 and P3 ship (P4).
