# Tests, fixtures and actions

## Test groups

A group is a set of test files run by one command template.
`run_many` runs the whole suite in one invocation (preferred);
without it, `run_one` is looped per file. `%f` is the file list,
`%r` the runner wrapper (e.g. a `docker compose exec`), and
`%sessionid` a unique per-run id. Groups are serial: exactly one
test run at a time. `teardown_after` releases fixtures between
phases of a run-all sequence.

## Fixtures

Fixtures are the world your tests run against: containers,
servers, emulators. Lifecycle per run:

1. `detect=` is probed. If it already passes, `teardown=` runs
   first — every run starts from a **fresh** fixture.
2. A fixture is either inline (`run=`, runs to completion) or
   background (`background=`, a long-lived process whose output
   streams into its log pane). Exactly one of the two.
3. `detect=` is polled until ready; `ready_wait=`, if set, is
   polled in parallel with the same timeout.

Fixtures are **not** torn down after a run (you may need to
inspect a failed server). Tear down manually with `t`, or from
the CLI (which tears down at the end unless `--leave-fixtures`).

## Actions and sessions

`[[actions]]` are quick-access commands in the sidebar tree,
grouped by `category` (`"Reports/Old"` nests). Launching one
starts a **session**; unlimited sessions run at once, beside test
runs. Interactive actions get a real terminal (type in the
console box, Enter sends a line); pipe actions just stream
output. Sessions track elapsed time and appear as leaves under
their action. `s` on a session stops that session.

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
