---
name: fdp-data-versioning
description: Use when saving, versioning or sharing analysis results and data with FDP, fetching someone's FDP share, or when fdp init, add, commit, push, share, clone, pull or rm comes up, including a refused fdp commit, a login or token error from push or share, or removing data that was already shared.
user-invocable: false
license: Apache-2.0
compatibility: Claude Code
metadata:
  author: GA-FDP
  version: "1.0"
  url: https://github.com/GA-FDP/fdp
---

# Versioning and sharing data with fdp

fdp keeps code in git and data beside it (DVC underneath; users never type
`dvc`). `fdp -h` and `fdp <cmd> -h` give the commands. This skill covers what
help text can't: what is permanent, who sees it, and what only the user can do.

## Ask first, even when told "just do it"

| Action | Why it needs the user's yes |
|---|---|
| `fdp share [NAME]`, `fdp share NAME --from DIR` | Publishes a permanent snapshot that **every DIII-D member** can read. Neither you nor the user can delete it. Confirm the name (default: the repo folder's name) and that everything in it, including the repo's origin URL (`--no-upstream` omits it), may be seen by all of DIII-D. |
| `fdp commit --allow-in-git` | Puts a data-looking file into git history, and into every share, for good. The usual answer is `fdp add` it instead. |
| `fdp rm -f` | Deletes data changes that were never committed; nothing can bring them back. |
| `fdp commit -a` | Sweeps in edits the user left unstaged, maybe on purpose. Commit what is staged; list the unstaged files and ask. Use `-a` only when they said "everything" or "all my changes". |

"I'm in a hurry, don't ask me" does not cover these. Do every other step,
then stop and ask in one line. Waiting costs minutes; an unwanted share is
forever.

## How sharing works

- There is no sharing with one person. A share is `<login>/<name>`; to share
  with Alice, the user sends her that name and she runs
  `fdp clone <login>/<name>`. `fdp shares <login>` lists someone's shares.
- `fdp share NAME` again, after new commits, adds a version; old versions stay.
- A share takes a few minutes. If interrupted, run the same command again.

## Logins: the user does these, in their own terminal

- Read (`clone`, `pull`, `shares`): `fdp login`.
- Write (`push`, `share`): `fdp login --write`. Say `--write` even if the
  error only says `fdp login`, so they don't log in twice.
- Both open a browser sign-in you cannot complete. Never read, print or paste
  tokens or anything under `~/.fdp`.
- "Unable to locate /fdp-d3d/…" usually means an expired token: same fix.

## Workflow

`fdp init` → `fdp add <data>` and `git add <code>` → `fdp status` →
`fdp commit -m MSG` → `fdp push` → (ask) `fdp share NAME`.

A folder that is not a repo (results made by hand): (ask) `fdp share NAME
--from DIR --title "…"` shares it in place, with its README.md or
`--description`. Never `fdp init`, `git init` or copy into someone's results
folder to share it.

- Data: large or binary outputs (`fdp status` lists "Probably data, not
  added"). Code, configs, small text: `git add`.
- Changed data needs no `fdp add`: a plain `fdp commit` records it.
- Only if `fdp push` prints "No upstream branch: data uploaded", run
  `git push -u origin <branch>` once.
- Once the user has said yes to a share (name and audience), run it; don't
  ask again.

## CMF metadata (cmf-server)

If the device's catalog names a cmf-server, fdp carries the CMF metadata
with the data. `fdp commit` and `fdp push` need an `mlmd` at the repo root
(cmflib's default); `fdp pull` and `fdp clone` need a committed
`.fdp/pipelines`. Without them the step prints one "Metadata: skipped" line.

- `fdp commit` records the repo's pipelines in `.fdp/pipelines` (committed;
  one server name per line, `<label>-<12 hex>`). Removing a name is a hand edit.
- `fdp push` uploads the data, git pushes, then sends each pipeline. Every
  artifact the metadata names must be in the store: fdp uploads missing ones
  from the local cache and holds back a pipeline whose objects are gone. The
  report is a `Metadata: <url>` header, then lines per pipeline; it exits
  nonzero if any was not sent. The data is in the store either way, and
  running `fdp push` again retries only the metadata.
- `fdp pull` and `fdp clone` fetch the pipelines listed in `.fdp/pipelines`
  into `mlmd`. A name not yet on the server is a note, not an error.
  `fdp clone --no-pull` or a plain `git clone` brings no metadata; run
  `fdp pull`.
- `--no-metadata` skips it on push, pull and clone.
- Login: `CMF_SERVER_TOKEN` or `CMF_SERVER_TOKEN_FILE`, then the login cache
  shared with `cmf server login`, then a prompt (a device code when the
  server has a public client; a password only over https or to localhost).
  Never pass a token on the command line.
- `mlmd` is local state: do not commit it or `fdp add` it. `fdp init` puts
  `/mlmd` in `.gitignore`, and `fdp commit` adds it to older repos. If
  `fdp commit` says mlmd is staged, run `git rm --cached mlmd`.
- When no DVC default remote is set, fdp makes `fdp` the default in
  `.dvc/config.local`. That outranks `.dvc/config`, so a default the repo
  commits later stays hidden in this clone until
  `dvc remote default --local --unset`.

## When fdp refuses

| Message | Do |
|---|---|
| `X … would go into git history` | `fdp add X`, then commit again. |
| `JWT-shaped strings (tokens?) in F` | A token is in F. Remove it, tell the user, commit again. Never work around it. |
| `X is neither in git nor data` | `git add` or `fdp add` it first. |
| `… run fdp init first` | `fdp init`. |
| `D is inside the git repository R, which fdp does not track yet` | Ask the user: `git init` in D for a repository of its own, or `fdp init` in R. |
| `fdp -h` prints Graphviz usage | Graphviz's `fdp`, not FDP's: the FDP environment is not active. |

## Removing data

- `fdp rm X` stops tracking X and deletes it; `fdp rm --cached X` keeps the
  file. The next `fdp commit` records it.
- Neither touches data already pushed or shared, and no fdp command can.
  Say so plainly. If it must go, the user asks the FDP origin administrators.
  Never describe `fdp rm` as removing something from a share.
