# fdp

## Authentication

`fdp login` mints a SciToken via the pelican GitHub-OAuth flow and caches it
under `~/.fdp/cache/<device>.token`. `fdp run ...` auto-acquires a token when
none is valid and the session is interactive; set `FDP_NO_AUTO_LOGIN=1` to
disable that (e.g. in batch jobs). `fdp logout` deletes the cached token.
`fdp env` never launches the flow. Resolution order: `-t/--bearer-token`,
then `$BEARER_TOKEN`, then the managed cache, then the legacy `~/.fdp/token`.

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

## Devices

`fdp` discovers devices (tokamaks) from installed packages: `toksearch_d3d`
contributes `d3d`, `toksearch_mast` contributes `mast`.

Most commands need no device selection:

- `fdp env` / `fdp run` / `fdp chat` / `fdp query` compose the environments of
  **all** installed devices. Their variables are disjoint, so the union is
  well-defined. If two devices ever set the same variable to different values,
  `fdp` reports the conflicting variable and asks you to choose. `chat` and
  `query` differ in one way: with no device installed at all they warn and
  carry on, since an LLM session that never fetches shot data is still useful.
- `fdp ls` uses the device that has an origin server.
- `fdp login` / `fdp logout` use the device that requires a bearer token.

To choose explicitly, in increasing order of persistence:

```bash
fdp --device d3d ls /fdp-d3d/archives   # one invocation (also: fdp ls -D d3d)
export FDP_DEFAULT_DEVICE=d3d       # one shell
fdp device use d3d                  # recorded in ~/.fdp/config.toml
fdp device use --clear              # undo
```

`fdp device list` shows each installed device and its capabilities.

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
