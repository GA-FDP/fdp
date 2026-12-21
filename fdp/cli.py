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
"""fdp CLI entrypoint."""

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import auth, config
from .catalog import catalog
from .cmf.commands import register as _register_cmf
from .devices import CAPABILITIES, NoDevicesError, resolve_for_capability
from .environment import setup_environment
from .filesystem import FdpFileSystem
from .llm_shims import do_backends as _llm_do_backends
from .llm_shims import do_chat as _llm_do_chat
from .llm_shims import do_query as _llm_do_query
from .skills import BACKENDS, _parse_skill_md, discover_skill_dirs
from . import catalog_pin as catalog_mod
from . import saved_snapshot as snap_mod

# The one non-boolean `needs_env` state: attempt setup, but warn and continue
# when no device contributor is installed. Named so a typo is a NameError
# rather than a silent fall-back to strict behaviour (`if needs_env:` treats
# any truthy value as strict).
BEST_EFFORT = "best-effort"   # needs_env: True | False | BEST_EFFORT


# ----------------------------------------------------------------------
# Subcommand handlers
# ----------------------------------------------------------------------

def do_env(args) -> None:
    """Print, as shell commands, the changes `fdp run` would make."""
    before = dict(os.environ)
    try:
        setup_environment(device=args.device,
                          bearer_token=args.bearer_token or None)
    except (ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    requested = getattr(args, "catalog", None)
    catalog_mod.apply_flag(os.environ, requested)
    # An explicit --catalog is printed even when the caller already has
    # that pin exported, or the user cannot see what they asked for.
    forced = {catalog_mod.VAR} if requested else set()
    for key in sorted(os.environ):
        if key in forced or before.get(key) != os.environ[key]:
            print(f"export {key}={shlex.quote(os.environ[key])}")
    for key in sorted(before):
        if key not in os.environ:
            print(f"unset {key}")


def do_login(args) -> None:
    try:
        handle = resolve_for_capability("bearer", args.device)
        result = auth.login(handle, write=args.write, fresh=args.fresh)
    except (ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    except auth.AuthError as exc:
        print(f"Login failed: {exc}", file=sys.stderr)
        sys.exit(1)
    if result is None:
        print(f"Device '{handle.schema.name}' needs no bearer token.")
        return
    if result.exp:
        when = datetime.fromtimestamp(
            result.exp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        left = auth.format_remaining(result.exp - time.time())
        when = f"{when} ({left} left)"
    else:
        when = "unknown"
    scope = result.scope
    if result.scopes:
        scope = f"{scope}: {', '.join(result.scopes)}"
    print(f"Logged in to {result.device} ({scope}); "
          f"token valid until {when}.")


def do_logout(args) -> None:
    try:
        handle = resolve_for_capability("bearer", args.device)
    except (ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    removed = auth.logout(handle)
    print("Removed cached token."
          if removed else "No cached token to remove.")


#: Set in the child so a re-exec cannot recurse. Not a public interface.
_ENV_APPLIED = "_FDP_ENV_APPLIED"


def _reexec_with_composed_env(args) -> None:
    """Restart once, with the composed environment already in place.

    Some subcommands read the versioned store **in this process**. That
    cannot be trusted when the environment is composed in Python: C
    libraries may read their environment once, when they load, which can be
    before `setup_environment` assigns to `os.environ`. Under XRootD the
    variables were then present and had no effect -- `fdp catalog` reported
    "no catalog found" against a perfectly healthy store.

    `fdp run` never had the problem: it spawns a child, and a child starts
    with the whole environment. This gives the in-process subcommands the
    same footing by becoming that child.

    Marked rather than counted, so a failure to apply the environment cannot
    turn into an exec loop.
    """
    if os.environ.get(_ENV_APPLIED) or not getattr(args, "reads_store", False):
        return
    os.environ[_ENV_APPLIED] = "1"
    os.execve(sys.executable,
              [sys.executable, "-m", "fdp"] + sys.argv[1:],
              os.environ)


def refuse_renamed_spellings(args) -> None:
    """Reject the pre-B7b spellings, naming what replaced each.

    Called from main() BEFORE the device environment is composed. These are
    facts about the argv the user typed, so they must not depend on a device
    package being installed -- otherwise someone on a bare install is told
    "no tokamak contributors are installed" when what is actually wrong is
    that they used last week's flag.
    """
    # `fdp catalog list|show <name>` was a deprecated alias for `fdp device`.
    # The name now belongs to the store's published catalog, so the old form
    # is refused rather than reinterpreted: a user typing it wants tokamaks.
    legacy = getattr(args, "legacy", None)
    if legacy in ("list", "show"):
        print("`fdp catalog {0}` was the deprecated alias for `fdp device {0}`,"
              " and `fdp catalog` now shows the store's published catalog.\n"
              "Use `fdp device {0}` instead.".format(legacy), file=sys.stderr)
        sys.exit(2)

    # `--snapshot` now names a saved snapshot FILE (B7b), not a catalog.
    # Taking a stamp would be accepted as a filename later and leave the run
    # unpinned -- reporting a catalog it never read.
    value = getattr(args, "snapshot", None)
    if value and str(value).strip().lower().startswith("catalog_"):
        print("`--snapshot {}` looks like a published catalog. That is now "
              "`--catalog`; --snapshot takes the path of a saved snapshot "
              "file.".format(value), file=sys.stderr)
        sys.exit(2)
    if value:
        # Not "not yet": there is nothing here to build. A saved snapshot
        # names a VERSION PER SHOT, and an environment variable cannot carry
        # that to a script that chooses its own shots -- whose list would
        # win? Exporting only the catalog and the shards would pin the model
        # trees and leave the measurements floating, which is precisely the
        # half-pinned run that looks reproducible and is not.
        #
        # So the file is read where the shot list is decided, in the script:
        print("`--snapshot` takes a saved snapshot, which pins a version per "
              "shot -- more than an environment can carry to a script that "
              "picks its own shots.\n"
              "Replay it in the script instead:\n"
              "    from toksearch import Pipeline\n"
              "    pipe = Pipeline.from_snapshot({!r})\n"
              "`fdp run --catalog <stamp>` pins a published catalog for a "
              "whole command.".format(str(value)), file=sys.stderr)
        sys.exit(2)


def do_run(args) -> None:
    # setup_environment has already composed the device env into os.environ,
    # so the store root is in there and subprocess.run passes the lot down.
    catalog_mod.apply_flag(os.environ, getattr(args, "catalog", None))

    passthrough = args.command_args
    if args.debug:
        print(f"Running: {' '.join(passthrough)}")
        print("With env:")
        for k, v in os.environ.items():
            print(f"  {k}={v}")
    result = subprocess.run(passthrough, env=os.environ)
    sys.exit(result.returncode)


def do_catalog_cmd(args) -> None:
    if not args.list:
        print(catalog_mod.describe(os.environ))
        return

    root = os.environ.get("FDP_STORE_ROOT", "")
    if not root:
        print("no versioned store configured for this device")
        return

    # Listed through the origin the way `fdp ls` does, rather than through
    # ptdata: the resolver answers "which is newest", not "which exist".
    path = catalog_mod.catalog_path(root)
    fs = FdpFileSystem(_resolve_origin_server(args.device))
    names = catalog_mod.order_catalogs(fs.ls(path, dirs_only=True))
    if not names:
        print("no catalog snapshots under {}".format(path))
        sys.exit(1)
    for name in names:
        print(name)


def do_snapshot(args) -> None:
    if args.snapshot_command == "save":
        shots = snap_mod.parse_shots(args.shot)
        root = os.environ.get("FDP_STORE_ROOT", "")
        if not root:
            sys.exit("this device declares no versioned store "
                     "(no FDP_STORE_ROOT), so there is nothing to snapshot.")
        catalog = catalog_mod.resolve_flag(args.catalog or "latest", root)
        shards = snap_mod.parse_names(args.shard)
        shards += snap_mod.shards_for(snap_mod.parse_names(args.tree), shots)
        ptdata = snap_mod._ptdata()
        # The shot database a run here would read, by locator name. Settled
        # BEFORE building, so a device that declares one but cannot name it
        # writes nothing rather than a /1 file that silently omits it.
        sql_snapshots = snap_mod.resolve_sql_snapshots(
            snap_mod.sql_locators(getattr(args, "device", None)))
        extra = {}
        if sql_snapshots:
            snap_mod._ptdata_writes_v2(ptdata)
            # Only passed when there is something to record, so a device
            # without a shot database writes the /1 file it always did.
            extra["sql_snapshots"] = sql_snapshots
        try:
            doc = ptdata.build_snapshot(root, shots=shots,
                                        shards=sorted(set(shards)),
                                        catalog=catalog, **extra)
        except Exception as exc:
            # A snapshot that quietly omits a shot misrepresents what a run
            # read, so build_snapshot refuses rather than shortens. Relay
            # that plainly instead of a traceback.
            sys.exit("cannot build the snapshot: {}".format(
                str(exc).replace("StoreMiss.", "").rstrip()))
        with open(args.output, "w") as fh:
            json.dump(doc, fh, indent=2, sort_keys=True)
            fh.write("\n")
        n_shots, n_shards = len(doc["shots"]), len(doc["shared"])
        print("{}  {} shot{}, {} shard{}".format(
            args.output, n_shots, "" if n_shots == 1 else "s",
            n_shards, "" if n_shards == 1 else "s"))
        if not n_shards:
            print("    No shards named. Model trees will resolve through "
                  "catalog {}, so this citation lasts only as long as that "
                  "catalog does -- pass --tree to pin them.".format(catalog))
        for name, sid in sql_snapshots.items():
            print("{}  {}".format(name, sid))
        print("token {}".format(ptdata.snapshot_token(doc)))
        return

    if args.snapshot_command == "show":
        snap_mod.show(snap_mod.load(args.path))
        return

    if args.snapshot_command == "extract":
        doc = snap_mod.extract(args.path)
        with open(args.output, "w") as fh:
            json.dump(doc, fh, indent=2, sort_keys=True)
            fh.write("\n")
        print("{}  token {}".format(args.output, snap_mod._token(doc)))
        return

    if args.snapshot_command == "verify":
        doc = snap_mod.load(args.path)
        ptdata = snap_mod._ptdata()
        result = ptdata.verify_snapshot(doc, sample=args.sample)
        for kind, key, expected, actual in result.failures:
            print("FAIL  {} {}: expected {} got {}".format(
                kind, key, expected, actual), file=sys.stderr)
        scope = ("{} of {} (SAMPLED)".format(result.checked, result.total)
                 if result.sampled else "all {}".format(result.total))
        ok, sampled = result.ok, result.sampled
        if result.ok:
            print("OK  {} entries verified against their bytes".format(scope))
        else:
            print("FAILED  {} entries checked, {} did not match".format(
                scope, len(result.failures)), file=sys.stderr)

        # The shot database's Parquet files, after the shots: the same
        # sample size applies to its tables as to the shots.
        sql_snapshots = doc.get("sql_snapshots") or {}
        if sql_snapshots:
            by_name = {l.name: l for l in snap_mod.sql_locators(
                getattr(args, "device", None))}
            client = snap_mod._sql_client()
            for name, sid in sql_snapshots.items():
                locator = by_name.get(name)
                if locator is None:
                    sys.exit("{} pins {} snapshot {}, and no device here "
                             "declares a sql_snapshot locator named {!r}, "
                             "so its bytes cannot be checked.".format(
                                 args.path, name, sid, name))
                try:
                    res = client.verify_files(locator, sid,
                                              sample=args.sample)
                except client.SnapshotError as exc:
                    sys.exit("cannot check {} snapshot {}: {}".format(
                        name, sid, exc))
                for path, expected, actual in res.failures:
                    print("FAIL  parquet {}: expected {} got {}".format(
                        path, expected, actual), file=sys.stderr)
                part = res.checked < res.total
                sampled = sampled or part
                where = ("{} of {} (SAMPLED)".format(res.checked, res.total)
                         if part else "all {}".format(res.total))
                if res.failures:
                    ok = False
                    print("FAILED  {} {}: {} parquet files checked, {} did "
                          "not match".format(name, sid, where,
                                             len(res.failures)),
                          file=sys.stderr)
                else:
                    print("OK  {} {}: {} parquet files verified against "
                          "their bytes".format(name, sid, where))

        if not ok:
            sys.exit(1)
        if sampled:
            print("    A sample is a weaker claim: the rest is unchecked.")
        return


def _device_for_ls(path: str, device_name: str | None):
    """Resolve the device whose origin server should serve `fdp ls`.

    `fdp ls` normally takes a path relative to the origin, so the capability
    rule ("which devices even have an origin server?") does the real work. A
    full pelican:// URL that matches exactly one device's pelican_root is
    honored first as a convenience -- but only when that device also
    declares an origin server. `pelican_root` and `origin_server` are
    independent optional fields in fdp_schema, so a device could in
    principle declare the former without the latter; falling through to the
    capability check in that case gives a clean error instead of resolving
    to a device with no origin and crashing inside FdpFileSystem(None).
    """
    if device_name is None and str(path).startswith("pelican://"):
        matches = [
            catalog[n] for n in catalog.names()
            if catalog[n].schema.pelican_root
            and str(path).startswith(catalog[n].schema.pelican_root)
            and catalog[n].schema.origin_server
        ]
        if len(matches) == 1:
            return matches[0]
    return resolve_for_capability("origin", device_name)


def _resolve_origin_server(device_name: str | None) -> str:
    """Origin server for the resolved tokamak. Kept as a named function
    because the test suite imports it directly; `do_ls` calls
    `_device_for_ls` instead (it also needs the path for URL matching)."""
    return _device_for_ls("", device_name).schema.origin_server


def do_ls(args) -> None:
    origin = _device_for_ls(args.path, args.device).schema.origin_server
    fs = FdpFileSystem(origin)
    listing = fs.ls(args.path, dirs_only=args.dirs_only)
    if listing:
        for entry in listing:
            print(entry)
    else:
        print("No such file or directory")
        sys.exit(1)


def do_catalog(args) -> None:
    if args.subcmd == "list":
        for name in catalog.names():
            tk = catalog[name]
            print(f"{name}\t{tk.description}")
    elif args.subcmd == "show":
        tk = catalog[args.name]
        import yaml
        print(yaml.safe_dump(tk.schema.model_dump(), sort_keys=False))
    else:
        raise ValueError(f"Unknown catalog subcommand: {args.subcmd!r}")


def do_device(args) -> None:
    if args.device_command == "list":
        for name in catalog.names():
            handle = catalog[name]
            caps = [cap for cap, (predicate, _) in CAPABILITIES.items()
                    if predicate(handle)]
            print(f"{name}\t{handle.description}\t"
                  f"[{', '.join(caps) if caps else 'none'}]")
    elif args.device_command == "show":
        import yaml
        print(yaml.safe_dump(catalog[args.name].schema.model_dump(),
                              sort_keys=False))
    elif args.device_command == "use":
        if args.clear:
            config.set_default_device(None)
            print("Cleared the default device.")
            return
        if args.name is None:
            print("Error: `fdp device use` needs a device name "
                  "(or --clear).", file=sys.stderr)
            sys.exit(1)
        if args.name not in catalog:
            print(f"Error: unknown device {args.name!r}. Registered: "
                  f"{', '.join(catalog.names())}", file=sys.stderr)
            sys.exit(1)
        config.set_default_device(args.name)
        print(f"Default device set to '{args.name}' in "
              f"{config.config_path()}.")
        from .environment import default_device_source
        try:
            name, source = default_device_source()
        except ValueError:
            return
        if source != str(config.config_path()):
            print(f"Note: {source} sets the default device to '{name}', "
                  "which overrides this.")
    else:
        raise ValueError(
            f"Unknown device subcommand: {args.device_command!r}")


def do_skills(args) -> None:
    skill_dirs = discover_skill_dirs()
    backend_arg = getattr(args, "backend", "claude")
    if backend_arg == "all":
        backends = [b for b in BACKENDS.values() if b.is_detected()]
        if not backends:
            print("No supported coding assistant tool detected.")
            return
    elif backend_arg in BACKENDS:
        backends = [BACKENDS[backend_arg]]
    else:
        print(f"Unknown backend '{backend_arg}'. Choose from: "
              f"{', '.join(BACKENDS)}, all")
        sys.exit(1)

    if args.skills_command == "list":
        for backend in backends:
            print(f"[{backend.name}]")
            for d in skill_dirs:
                status = ("installed" if backend.is_skill_installed(d.name)
                          else "not installed")
                print(f"  {d.name}  [{status}]")
        return

    force = getattr(args, "force", False)
    for backend in backends:
        print(f"\n[{backend.name}] Installing to {backend.dest_root}")
        installed = skipped = 0
        for skill_dir in skill_dirs:
            result = backend.install_skill(skill_dir, force)
            if result == "installed":
                print(f"  install  {skill_dir.name}")
                installed += 1
            else:
                print(f"  skip     {skill_dir.name}  "
                      "(use --force to overwrite)")
                skipped += 1
        print(f"  {installed} installed, {skipped} skipped")


def _resolve_default_handle_or_none(args):
    """Resolve the default tokamak handle, or return ``None`` if no
    contributors are installed. chat / query are pure LLM operations and
    degrade gracefully when run in a bare fdp dev env."""
    try:
        name = args.device
        if name is not None:
            return catalog[name]
        names = catalog.names()
        if len(names) == 1:
            return catalog[names[0]]
        return None
    except (KeyError, ValueError):
        return None


def do_chat(args) -> None:
    handle = _resolve_default_handle_or_none(args)
    _llm_do_chat(args, handle)


def do_query(args) -> None:
    handle = _resolve_default_handle_or_none(args)
    _llm_do_query(args, handle)


def do_backends(args) -> None:
    """List available LLM backend presets (delegates to toksearch.llm.cli)."""
    _llm_do_backends(args)


# ----------------------------------------------------------------------
# argparse wiring
# ----------------------------------------------------------------------

def _add_llm_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--backend", default=None,
        help="Backend / preset name. Defaults to $FDP_LLM_BACKEND, then "
             "~/.fdp/config.toml [llm].backend, then the built-in default.")
    p.add_argument(
        "--model", default=None,
        help="Override the preset's default model.")
    p.add_argument(
        "-n", "--max-iterations", type=int, default=None,
        help="Cap on tool-call rounds per turn.")


def _add_catalog_arg(parser) -> None:
    parser.add_argument(
        "--catalog", default=None, metavar="STAMP",
        help="Pin to a published catalog, so every store read resolves "
             "through it. 'latest' resolves one now and writes down the "
             "answer -- what is exported is always a concrete stamp.")
    # Survives the rename meaning something else (a saved snapshot file,
    # B7b). Accepting a stamp here would silently leave the run unpinned.
    parser.add_argument(
        "--snapshot", default=None, metavar="FILE", help=argparse.SUPPRESS)


def _add_device_arg(parser, top_level: bool = False) -> None:
    """Declare --device/-D.

    Subparsers use SUPPRESS as the default so that omitting the flag leaves
    the top-level value untouched; supplying it on the subparser overwrites
    the top-level value. That is what makes both positions work.
    """
    default = None if top_level else argparse.SUPPRESS
    # The FDP_DEV_* note only makes sense at the top level; on a subparser
    # like `ls`/`login` the flag scopes to a single device, so appending it
    # there (via the shared helper) would mislead. Keep it top-level only.
    help_text = ("Device (tokamak) to use for this command. Defaults to "
                 "$FDP_DEFAULT_DEVICE, then [device] default in fdp.toml, "
                 "~/.fdp/config.toml or <env>/etc/fdp/config.toml.")
    if top_level:
        help_text += (" For env/run it makes that device the default; every "
                      "installed device's settings are still exported as "
                      "FDP_DEV_<DEV>_*.")
    parser.add_argument(
        "--device", "-D", dest="device", default=default, help=help_text)
    parser.add_argument(
        "--default-device", dest="device", default=default,
        help=argparse.SUPPRESS)  # deprecated alias


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CLI interface for the Fusion Data Platform"
    )
    _add_device_arg(parser, top_level=True)
    parser.add_argument("--bearer-token", "-t", default="",
                         help="Override BEARER_TOKEN for this invocation.")
    parser.add_argument("--debug", action="store_true",
                         help="Print debug info.")

    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run",
                            help="Run a command with FDP env applied")
    # Must precede the REMAINDER positional: argparse's interaction between
    # REMAINDER and a preceding optional is version-sensitive, and this order
    # is what lets `fdp run -D d3d echo hi` bind -D to run (not the child).
    _add_device_arg(p_run)
    _add_catalog_arg(p_run)
    p_run.add_argument("command_args", nargs=argparse.REMAINDER,
                        help="Command and args to pass through")
    p_run.set_defaults(func=do_run, auto_login=True)

    p_env = sub.add_parser("env",
                            help="Print env vars for shell eval")
    _add_device_arg(p_env)
    _add_catalog_arg(p_env)
    p_env.set_defaults(func=do_env, needs_env=False)

    p_cat = sub.add_parser("catalog",
                           help="Show the published catalog a run would use")
    _add_device_arg(p_cat)
    p_cat.add_argument("--list", action="store_true",
                       help="List available catalogs, newest first.")
    # The retired `fdp catalog list|show` alias for `fdp device`. Positional
    # rather than silently ignored: a user typing the old form must be told,
    # not shown something else entirely.
    p_cat.add_argument("legacy", nargs="?", default=None,
                       help=argparse.SUPPRESS)
    p_cat.add_argument("legacy_arg", nargs="?", default=None,
                       help=argparse.SUPPRESS)
    p_cat.set_defaults(func=do_catalog_cmd, reads_store=True)

    p_snap = sub.add_parser(
        "snapshot", help="Save, inspect and verify a citable shot list")
    _add_device_arg(p_snap)
    snap_sub = p_snap.add_subparsers(dest="snapshot_command", required=True)

    sv = snap_sub.add_parser("save", help="Write a saved snapshot")
    sv.add_argument("--catalog", default=None, metavar="STAMP",
                    help="Which published catalog decides the versions "
                         "('latest' resolves one now).")
    sv.add_argument("--shot", required=True, metavar="LIST",
                    help="Shots: '1,2,3', '1-5', or '@file' (one per line; "
                         "blank lines and # comments ignored).")
    sv.add_argument("--tree", action="append", metavar="NAME",
                    help="Record the shard behind this MDSplus tree. "
                         "Comma-separate or repeat for several. Naming your "
                         "trees is what lets the citation outlive the "
                         "catalog.")
    sv.add_argument("--shard", action="append", metavar="NAME",
                    help="Record this shard by name, if you know it. "
                         "Comma-separate or repeat for several.")
    sv.add_argument("-o", "--output", required=True, metavar="FILE")
    sv.set_defaults(func=do_snapshot, reads_store=True)

    sh = snap_sub.add_parser("show", help="What a snapshot names")
    sh.add_argument("path")
    sh.set_defaults(func=do_snapshot, needs_env=False)

    vf = snap_sub.add_parser("verify", help="Re-fetch and check the bytes")
    vf.add_argument("path")
    vf.add_argument("--sample", type=int, default=None, metavar="N",
                    help="Check N entries chosen at random, and the "
                         "Parquet files of N tables of a pinned shot "
                         "database. Downloads every version directory it "
                         "checks, so a full run is an occasional deliberate "
                         "act.")
    vf.set_defaults(func=do_snapshot, reads_store=True)

    ex = snap_sub.add_parser("extract",
                             help="Lift the snapshot out of a run's inputs.json")
    ex.add_argument("path")
    ex.add_argument("-o", "--output", required=True, metavar="FILE")
    ex.set_defaults(func=do_snapshot, needs_env=False)

    p_login = sub.add_parser("login",
                             help="Acquire/refresh a bearer token via pelican")
    _add_device_arg(p_login)
    p_login.add_argument("--write", action="store_true",
                         help="Also get create-only tokens for the device's "
                              "CMF store and your /users area (DIII-D members).")
    p_login.add_argument(
        "--fresh", action="store_true",
        help="Discard the stored login and consent again, for a token with "
             "its full lifetime. Without this, the stored token is returned "
             "for as long as it is valid, however little time it has left.")
    p_login.set_defaults(func=do_login, needs_env=False)

    p_logout = sub.add_parser("logout",
                              help="Delete the cached bearer token")
    _add_device_arg(p_logout)
    p_logout.set_defaults(func=do_logout, needs_env=False)

    p_ls = sub.add_parser("ls", help="List files on the FDP")
    _add_device_arg(p_ls)
    p_ls.add_argument("--dirs-only", "-d", action="store_true",
                       help="Only show subdirectories")
    p_ls.add_argument("path", type=str,
                       help="The path whose contents will be listed")
    p_ls.set_defaults(func=do_ls)

    p_dev = sub.add_parser("device", help="Inspect and select devices")
    dev_sub = p_dev.add_subparsers(dest="device_command", required=True)
    dev_sub.add_parser("list", help="List devices and their capabilities")
    dev_show = dev_sub.add_parser("show", help="Print a device's catalog YAML")
    dev_show.add_argument("name")
    dev_use = dev_sub.add_parser(
        "use", help="Record a default device in ~/.fdp/config.toml")
    dev_use.add_argument("name", nargs="?", default=None)
    dev_use.add_argument("--clear", action="store_true",
                          help="Remove the recorded default device.")
    p_dev.set_defaults(func=do_device, needs_env=False)

    p_sk = sub.add_parser("skills",
                           help="Manage AI assistant skills")
    sk_sub = p_sk.add_subparsers(dest="skills_command", required=True)
    sk_list = sk_sub.add_parser("list",
                                  help="List skills + install status")
    sk_list.add_argument("--backend", default="claude",
                          help="claude, cursor, codex, or all")
    sk_install = sk_sub.add_parser("install",
                                      help="Install skills")
    sk_install.add_argument("--backend", default="claude",
                              help="claude, cursor, codex, or all")
    sk_install.add_argument("--force", "-f", action="store_true",
                              help="Overwrite already-installed skills")
    p_sk.set_defaults(func=do_skills, needs_env=False)

    p_chat = sub.add_parser("chat",
                              help="Interactive conversational query")
    _add_device_arg(p_chat)
    _add_llm_args(p_chat)
    p_chat.add_argument("--gui", action="store_true",
                          help="Launch the local Gradio chat GUI "
                               "instead of the terminal REPL.")
    p_chat.add_argument("--no-browser", dest="open_browser",
                          action="store_false", default=True,
                          help="When --gui is set, do not open a "
                               "browser tab.")
    # chat / query want the FDP environment -- the agent fetches shot data --
    # but must still run where no device contributor is installed (fdp's own
    # dev env). "best-effort" is that middle state: try, warn, continue.
    # Setting it up here is safe precisely because these subcommands execvpe
    # into a fresh process, so libfdpio reads the vars at load time.
    p_chat.set_defaults(func=do_chat, needs_env=BEST_EFFORT,
                        auto_login=True)

    p_query = sub.add_parser("query", help="One-shot query")
    # Unlike `run`, the positional here is a plain one, not REMAINDER, so it
    # does not swallow following optionals and the order is free; keep it
    # matching `run` anyway.
    _add_device_arg(p_query)
    p_query.add_argument("query", type=str,
                           help="Natural-language query (quote it)")
    _add_llm_args(p_query)
    p_query.set_defaults(func=do_query, needs_env=BEST_EFFORT,
                         auto_login=True)

    p_be = sub.add_parser(
        "backends",
        help="List available LLM backend presets (built-in, discovered, "
             "and user-defined).")
    p_be.set_defaults(func=do_backends, needs_env=False)

    _register_cmf(sub, _add_device_arg)
    return parser


def main(argv=None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Pure-metadata subcommands (devices, skills, backends) don't touch
    # the FDP env and shouldn't require a device contributor to be
    # installed, so they opt out via `needs_env=False`. chat/query use
    # `needs_env="best-effort"`: they want the env when it is available
    # but must not die when it isn't.
    refuse_renamed_spellings(args)

    needs_env = getattr(args, "needs_env", True)
    if needs_env:
        best_effort = needs_env == BEST_EFFORT
        # Device resolution can fail (e.g. no default chosen among several
        # registered tokamaks); present it as a clean message, not a traceback.
        try:
            setup_environment(
                device=args.device,
                bearer_token=args.bearer_token or None,
                auto_login=getattr(args, "auto_login", False),
            )
            _reexec_with_composed_env(args)
        except (ValueError, KeyError) as exc:
            # Only "nothing is installed here" is worth continuing past: it
            # is the fdp-dev-env case, and the user asked for a chat, not for
            # data. A mistyped --device or a broken config file (ConfigError,
            # also a ValueError) still exits -- degrading there would hand
            # the user an agent that silently cannot fetch anything.
            no_device_here = best_effort and isinstance(exc, NoDevicesError)
            if not no_device_here:
                print(f"Error: {exc}", file=sys.stderr)
                sys.exit(1)
            else:
                print("Warning: continuing without the FDP environment. "
                      f"Data access will not work in this session. ({exc})",
                      file=sys.stderr)
        except auth.AuthError as exc:
            if not best_effort:
                print(f"Login failed: {exc}", file=sys.stderr)
                sys.exit(1)
            else:
                print("Warning: continuing without a bearer token. Data "
                      "access will not work in this session; run "
                      f"`fdp login` to fix it. ({exc})", file=sys.stderr)

    try:
        args.func(args)
    except (ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
