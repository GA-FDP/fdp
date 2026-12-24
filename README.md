# fdp

## Authentication

`fdp login` mints a SciToken via the pelican GitHub-OAuth flow and caches it
under `~/.fdp/cache/<device>.token`. `fdp run ...` auto-acquires a token when
none is valid and the session is interactive; set `FDP_NO_AUTO_LOGIN=1` to
disable that (e.g. in batch jobs). `fdp logout` deletes the cached token.
`fdp env` never launches the flow. Resolution order: `-t/--bearer-token`,
then `$BEARER_TOKEN`, then the managed cache, then the legacy `~/.fdp/token`
(in practice a valid `~/.fdp/token` wins over the cache; see the guide).
`fdp login --fresh` gets a full-lifetime token at the cost of a browser
approval. When a login fails or a job loses access, see the
[troubleshooting page](https://ga-fdp.github.io/troubleshooting/).

## Versioning and sharing data

fdp versions data next to your code in git, and shares both with DIII-D. Code
goes through git as usual; data goes through `fdp add`. (Under the hood the data
is tracked with DVC; you don't need to know it.)

```bash
fdp init                  # in your project: sets up git and data tracking
fdp add data/ results/fit.h5   # track as data (large or binary files)
git add analysis.py       # code, as usual
fdp status                # what changed, code and data, and what to run next
fdp commit -m "first fit" # git commit, plus your data (never -a unless you ask)
fdp push                  # upload the data, then git push
fdp share hl-fit          # publish this commit, permanently, to DIII-D
fdp clone alice/hl-fit    # someone else's share, code and data
fdp pull                  # newer commits (or the share's newest version) and their data
fdp shares [login] [--all]
```

`fdp commit` refuses to put a file that looks like data (10 MB or more, a data
file type such as HDF5 or Parquet over 100 KB, or a binary over 1 MB) into git:
git history is permanent and every share carries it. `fdp add` it instead, or
pass `--allow-in-git`. Change the size limit per repo with
`git config fdp.largeFile 50M`.

`fdp rm PATH` stops tracking PATH as data and deletes it; `fdp rm --cached PATH`
keeps the file, so you can `git add` it instead. Like `git rm`, it refuses to delete
changes you have not committed unless you pass `-f`. The next `fdp commit` records
the removal. Earlier versions stay in the store and in every share already made.

`push` and `share` write, so they need the write tokens from `fdp login
--write`. Data goes to the device's append-only CMF store (d3d:
`/fdp-d3d/cmf/store`). Everything there, and every share, is readable by all
DIII-D members, and a share is permanent. A share usually takes a few minutes;
`share` can be interrupted and run again. A repo share also records the repo's
https origin URL, readable by all of DIII-D like the rest of the share, unless you
pass `--no-upstream`. The git remote can be anywhere, GitHub
included. No token is ever written into your repo. DVC pipelines (`dvc repro`)
work alongside; `fdp commit`, `push`, `pull` and `share` carry their outputs.

**Sharing a folder without a repo.** `fdp share NAME --from DIR --title "…"` publishes a plain
folder: fdp hashes it where it is, uploads it to the store, and records only a pointer in a
hidden repo (`~/.local/share/fdp/shares/<device>/NAME`); no copy is made. The description comes
from `--description` or the folder's `README.md`. Run it again after changing the folder to
publish a new version; unchanged files are not uploaded again. Like every share it is
permanent and readable by every DIII-D member. `--tag paper-v1` gives a version a name that
`fdp clone <login>/NAME/paper-v1` accepts.

## Devices and configuration

`fdp` discovers devices (tokamaks) from installed packages: `toksearch_d3d`
contributes `d3d`, `toksearch_mast` contributes `mast`. `fdp device list`
shows each installed device and its capabilities.

Every installed device's settings are in the environment as
`FDP_DEV_<DEVICE>_<VAR>` (for example `FDP_DEV_CMOD_default_tree_path`). The
**default device** also gets its settings under the raw names MDSplus and
PTData read (`default_tree_path`, `BEARER_TOKEN`, ...). Code that names no
device uses the default device. Each device's bearer token is
`FDP_DEV_<DEVICE>_BEARER_TOKEN`.

The default device is `FDP_DEFAULT_DEVICE`, then `[device] default` from the
config files below, then the only installed device. With several devices
installed and none chosen, there is no default: `fdp` warns and exports no raw
device variables.

```bash
fdp -D d3d run python script.py     # one command
export FDP_DEFAULT_DEVICE=d3d       # one shell
fdp device use d3d                  # recorded in ~/.fdp/config.toml
fdp device use --clear              # undo
```

Settings resolve per variable, highest priority first:

1. `fdp.configure(...)` from Python, or `FDP_DEV_*` / `FDP_DEFAULT_DEVICE` in the shell
2. raw variables in the shell (the default device only)
3. `fdp.toml`, the first found walking up from the current directory to the
   repository root (or `$HOME`)
4. `~/.fdp/config.toml`
5. `<env>/etc/fdp/config.toml`, the environment file
6. the device's catalog

```toml
[device]
default = "d3d"

[env]                 # device-neutral, exported as written
OMP_NUM_THREADS = "4"

[devices.cmod]        # one device's settings
default_tree_path = "pelican://..."
```

Keep tokens out of a project `fdp.toml`, which may be committed; an expired
token in any config file is ignored in favour of the one from `fdp login`.

From Python:

```python
import fdp
fdp.configure("cmod", default_tree_path="pelican://...")
fdp.configure(default_device="cmod")
fdp.device_settings("cmod")     # resolved settings, changes nothing
fdp.default_device()
```

**Changing a setting inside `fdp run`.** An `fdp run` shell already holds
every device's `FDP_DEV_<DEVICE>_<VAR>`, and those outrank raw variables. So
editing a raw name there (`export BEARER_TOKEN=...`, a new `MDS_PATH`) is
reverted the next time fdp sets up the environment: a nested `fdp run`, or a
script that calls `setup_environment`. Set `FDP_DEV_<DEVICE>_<VAR>` instead,
or call `fdp.configure` from Python.

Commands that act on one device pick it by capability when no default is set:
`fdp ls` uses the device with an origin server, `fdp login` / `fdp logout` the
device that requires a bearer token. `fdp chat` and `fdp query` warn and carry
on when no device is installed, since an LLM session that never fetches shot
data is still useful.

## AI assistant

`fdp` fronts the TokSearch LLM agent (`toksearch.llm`), which turns
plain-language requests into executable TokSearch pipelines and runs them
against the FDP stack:

```bash
fdp query "Fetch ip for shot 200000 and report the peak current in MA."
fdp chat                # interactive terminal session
fdp chat --gui          # local Gradio GUI (--no-browser to skip the tab)
fdp backends            # list available LLM backends/presets
```

Both accept `--backend`, `--model`, and `-n/--max-iterations`. Backend
resolution: `--backend` → `$FDP_LLM_BACKEND` → `~/.fdp/config.toml
[llm].backend` → built-in `anthropic` (needs `ANTHROPIC_API_KEY`). Other
backends: `openai` (`OPENAI_API_KEY`), `claude-max` (Claude Max plan via
`claude login`, no API key), and site presets like `amsc` (key in
`~/amsc_api_key`), contributed by device packages.

The agent's documentation library also serves your coding assistant:

```bash
fdp skills list                       # available skills + install status
fdp skills install                    # → ~/.claude/skills (Claude Code)
fdp skills install --backend cursor   # or codex; --force to overwrite
```

MCP-capable agents can consume the same skills from the standalone server
(toksearch >= 2.8.2): `claude mcp add toksearch-skills -- fdp run python -m
toksearch.llm.mcp`.

Full reference: <https://ga-fdp.github.io/toksearch/latest/llm/> and the
tutorial at <https://ga-fdp.github.io/toksearch/latest/LLM_Tutorial/>.
