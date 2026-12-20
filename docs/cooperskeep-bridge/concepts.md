# Tests, fixtures and actions

## Test groups

A group is a set of test files run by one command template.
`run_many` runs the whole suite in one invocation (preferred);
without it, `run_one` is looped per file. `%f` is the file list,
the group's `[runners]` template wraps the command as `%c`
(e.g. a `docker compose exec`), and
`%sessionid` a unique per-run id. Groups are serial: exactly one
test run at a time. `teardown_after` releases fixtures between
phases of a run-all sequence.

## Fixtures

Fixtures are the world your tests run against: containers,
servers, emulators. Lifecycle per run:

1. `detect=` is probed (if the fixture has one). If it already
   passes, `teardown=` runs first — every run starts from a
   **fresh** fixture.
2. A fixture is either inline (`run=`, runs to completion) or
   background (`background=`, a long-lived process whose output
   streams into its log pane). Exactly one of the two.
3. `detect=` is polled until ready; `ready_wait=`, if set, is
   polled in parallel with the same timeout.

An inline fixture may also carry `detect=`, to probe whatever
its `run=` left behind (the Bluetooth fixture uses
`bluetoothctl list` this way, so an already-running set of fake
controllers is recognised and can be reused). Inline fixtures
*without* a `detect=` are considered started (`running`) as soon
as their `run=` completes and the `ready_wait=` gate is awaited;
scans keep that state until teardown, instead of falling back
to `unknown`.

Fixtures are **not** torn down after a run (you may need to
inspect a failed server). Tear them down with the Dashboard's
*Teardown all fixtures* button, the CLI (`ckbridge teardown`,
or `ckbridge --stop fixtures/<name>` for one fixture), or the
CLI run commands (which tear down at the end unless
`--leave-fixtures`).

### Running fixtures from the CLI

`ckbridge fixtures/<name>` brings a fixture up inline (bring-up
output streams to stdout). A `background=` fixture is left
running when the command exits — it is detached, not killed —
and `ckbridge --stop fixtures/<name>` runs its `teardown=`
from a fresh engine and verifies via `detect=`. Inline `run=`
fixtures simply run to completion. Test groups and pipe
actions run to completion and the CLI exits with their status;
interactive (PTY) actions need a terminal (the TUI, or
`ckbridge` attached to one) — `--stop` only applies to
fixtures, since sessions and runs are owned by the process
that started them.

While a fixture is `starting` (or `stopping`, after a stop signal
was sent but before the process actually exits), the inspector
offers direct Stop / Force-stop (kill -9) actions whenever the
runner owns the process — a hung bring-up holds the run lock, so
these signal the process group by pid instead. A background
process that dies after being ready flips its node automatically,
and the TUI re-probes fixtures every few seconds, so externally
started or killed servers are noticed without a manual scan.

## Actions and sessions

`[[actions]]` are quick-access commands in the sidebar tree,
grouped by `category` (`"Reports/Old"` nests). Launching one
starts a **session**; unlimited sessions run at once, beside test
runs. Interactive actions get a real terminal (type in the
console box, Enter sends a line); pipe actions just stream
output. Sessions track elapsed time and appear as leaves under
their action. `s` on a session stops that session.

Actions can compose other actions: `preconditions=` runs them
in parallel with captured output (only start/completed lines,
unless one fails and its output is merged in for debugging),
and `includes=` runs them in order with output streamed into
the same session log — see the `toml-reference` page. Stopping
or force-stopping a composite session cancels all its steps.

Handy built-ins in this repo: open/serve the Playwright and
coverage reports, shells (host and dev container), tail the
test-server log, docker status.

## Reports and cleanup

Groups may set `reportlog_file=` to a JSONL path in `/dev/shm`.
While tests run, the runner tails it and marks each file node
the moment its results land — pytest via `--report-log`,
Playwright via `playwright/status-reporter.ts` (one
`file_done` line per spec). `cleanup=` runs at the end of every
session (single file or run-all; pass, fail, or stop), e.g. to
delete the session's report file.

Back to [index](index.md).
