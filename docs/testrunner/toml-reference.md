# tests.toml reference

`tests.toml` in the repo root is **trusted input**: commands run
via `bash -c`. A command is a plain string, or an object for
privileged steps:

```toml
run = { cmd = "bash scripts/setup.sh", sudo = "root" }
```

`sudo = "root"` runs via `sudo -S`; the password is prompted
once (on demand, or ahead of time via the Dashboard's *Sudo
password…* button), kept in RAM only, and never written to a
file or a log.

## Top level

```toml
run_all = ["playwright", "pytest"]   # ordered groups for "run all tests"
include = ["tests.d/*.toml"]         # optional: fragment files, see below
```

### `include = [...]`

Extra TOML files (a string is also accepted) merged **before**
validation. Patterns are globs resolved relative to the file
containing the `include`, matched in sorted order; a pattern
matching no files is an error, as is an include cycle. Included
files may include further files (a file reached twice merges
once). Merging is deep: tables merge recursively (so fragments
can each define different `[fixtures.x]` sections, or different
keys of the same one), lists concatenate (`[[actions]]`,
`[[pages]]`, `run_all`, …), and scalars are won by the
including/later file — the root `tests.toml` always wins over
its fragments.

### `[env]` — global environment

```toml
[env]
ROOT_DIR = "pwd"
DOCKER_BUILD_DIR = "echo $ROOT_DIR/docker-build"
KAITHEM_VERSION = "python3 -c '…'"
```

Each value is a **shell command**, run with `bash -c` when the
config loads (cwd = the config's directory). Its stdout,
trailing newline stripped, becomes the variable's value — so
`$()`, pipes and `${OTHER}` expansions all work as in bash.
Entries are evaluated in order with earlier entries (and the
inherited environment) already set. Evaluated values are put
in `os.environ`, so they apply to **every** command the runner
spawns (fixtures, groups, actions, probes); a per-fixture /
per-group / per-action `env=` still overrides them for that
command. A command that exits non-zero fails the config load.
Variable names must match `[A-Za-z_][A-Za-z0-9_]*`.

## Fixtures — `[fixtures.NAME]`

| key | meaning |
| --- | --- |
| `depends` | other fixtures first (string or list) |
| `run` | inline command; runs to completion, must succeed |
| `background` | long-lived process, kept alive, output streams to its log pane. XOR with `run` — sequence any pre-steps inside it (`set -e; …; server`) |
| `detect` | probe: exit 0 = ready/running (either kind; on an inline fixture it probes whatever `run` left behind) |
| `ready_wait` | extra probe polled in parallel until ready (either kind) |
| `teardown` | manual teardown command |
| `timeout`, `detect_timeout` | seconds (defaults 3600 / 120) |
| `env` | extra environment for this fixture's commands |

Stopping a fixture that is still `starting` (or any node that is
`stopping` — stop signal sent, process not yet gone) can be done
by pid when the runner owns a direct subprocess for it: the
inspector then offers **Stop fixture** (SIGTERM to the process
group) and **Force-stop fixture** (immediate SIGKILL). These
bypass the run lock, which a hung bring-up holds. Nodes with no
direct subprocess (a detect-only fixture started outside the
runner) show no force-stop button — use `teardown=` for those.
A background process that dies after becoming ready is noticed
automatically (the node flips to `failed`, or `stopped` if a
stop was requested); fixtures are also re-probed periodically
in the TUI.

## Test groups — `[testgroups.NAME]`

| key | meaning |
| --- | --- |
| `runner` | command prefix wrapper, e.g. `docker compose … exec -T svc` |
| `pattern` / `patterns` | glob(s) discovering test files |
| `run_one` | per-file template (`%f`, `%r`, `%sessionid`) |
| `run_many` | whole-group template; preferred when present |
| `run` | alias used as both |
| `depends` | fixtures this group needs |
| `teardown_after` | fixtures to release after a passing group, between phases of a run-all (left up on failure or at the end of the run, for debugging) |
| `reportlog_file` | JSONL status file to tail live (`%sessionid` expands) |
| `cleanup` | command at the end of every session of this group |
| `parallel`, `exclusive` | validated; runs are serial in v1 |
| `timeout`, `env` | per-group limits/environment |

Templates: `%r` = runner, `%f` = quoted file list, `%s` /
`%sessionid` = unique run id, `%%` = literal `%`. Without `%r`,
the runner is prepended automatically.

## Actions — `[[actions]]`

| key | meaning |
| --- | --- |
| `name` | label in the tree |
| `category` | `"Foo/Bar Baz"` nests Foo › Bar Baz |
| `description` | shown in the inspector |
| `cmd` (or `run`) | command string or `{cmd, sudo}` object; optional when `includes=` composes the whole action |
| `interactive` | true = real PTY console; false = streamed pipe (cannot combine with `includes=`/`preconditions=`) |
| `depends` | fixtures brought up before launch (union over the whole composition tree) |
| `includes` | other actions run **in order** before `cmd`, output streamed into the same session log |
| `preconditions` | other actions run **in parallel** before everything, output captured (see below) |
| `env`, `timeout` | session environment/limit |

### Composing actions: `includes=` and `preconditions=`

```toml
[[actions]]
name = "Build project"
category = "Build"
preconditions = ["Build docs", "Build builtin kegs", "Build Vite"]
cmd = "bash scripts/uv_pinned_build.sh"
```

References are action names, or `"Category/Name"` (full
`action:…` ids work too) when a name is ambiguous. Unknown or
ambiguous refs and dependency cycles are config errors.
Referenced actions stay launchable on their own and run with
their own `env=`; composition is recursive.

Execution order per session: **preconditions** (all at once,
deduplicated), then **includes** (in listed order), then the
action's own `cmd`. The first failing step aborts the rest.

Output handling differs by kind:

- *Includes* stream live, line by line, into the session log —
  indistinguishable from one long command.
- *Preconditions* are captured. The log gets one
  `[precondition X] started` line and one
  `[precondition X] completed (exit N)` line per step, and
  nothing else. If a precondition fails, all preconditions are
  still awaited, then the failed step's whole captured output
  is merged into the log for debugging before the session
  ends `failed`.

Stopping a composite session (Stop, or Force-stop/kill -9)
signals every running step's process group and cancels the
session's runner task, so no further steps start.

## Pages — `[[pages]]`

Help pages shown in the sidebar as a file tree:

```toml
[[pages]]
page = "guide/Getting started"   # shortcut tree path (label only)
path = "docs/guide/start.md"     # real file/dir relative to repo root
```

A directory path shows its `index.md` (or nothing). Markdown
links always resolve against the **real filesystem** relative to
the file being viewed — never against the shortcut path.

Back to [index](index.md).
