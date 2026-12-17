# tests.toml reference

`tests.toml` in the repo root is **trusted input**: commands run
via `bash -c`. A command is a plain string, or an object for
privileged steps:

```toml
run = { cmd = "bash scripts/setup.sh", sudo = "root" }
```

`sudo = "root"` runs via `sudo -S`; the password is prompted
once (`p` in the TUI), kept in RAM only, and never written to a
file or a log.

## Top level

```toml
run_all = ["playwright", "pytest"]   # ordered groups for "run all tests"
```

## Fixtures — `[fixtures.NAME]`

| key | meaning |
| --- | --- |
| `depends` | other fixtures first (string or list) |
| `run` | inline command; runs to completion, must succeed |
| `background` | long-lived process, kept alive, output streams to its log pane. XOR with `run` — sequence any pre-steps inside it (`set -e; …; server`) |
| `detect` | probe: exit 0 = ready/running (background fixtures only; forbidden with `run`) |
| `ready_wait` | extra probe polled in parallel until ready (either kind) |
| `teardown` | manual teardown command |
| `timeout`, `detect_timeout` | seconds (defaults 3600 / 120) |
| `env` | extra environment for this fixture's commands |

## Test groups — `[testgroups.NAME]`

| key | meaning |
| --- | --- |
| `runner` | command prefix wrapper, e.g. `docker compose … exec -T svc` |
| `pattern` / `patterns` | glob(s) discovering test files |
| `run_one` | per-file template (`%f`, `%r`, `%sessionid`) |
| `run_many` | whole-group template; preferred when present |
| `run` | alias used as both |
| `depends` | fixtures this group needs |
| `teardown_after` | fixtures to release after this group |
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
| `cmd` (or `run`) | command string or `{cmd, sudo}` object |
| `interactive` | true = real PTY console; false = streamed pipe |
| `depends` | fixtures brought up before launch |
| `env`, `timeout` | session environment/limit |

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
