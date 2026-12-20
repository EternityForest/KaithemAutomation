# Troubleshooting

## A run hangs with the UI at 100% CPU

That used to be our bug, twice over: line-based pipe draining
dies on >64KiB lines (the child then blocks on a full pipe while
the UI spins), and unbounded logs repainted per line. Both are
fixed (chunked draining, bounded panes, tick-throttled refresh).
If a *test itself* hangs, select its group and press `s` to stop
the test run — that kills the whole process group.

## "docker can't find the image" / interpolation errors

Compose needs `KAITHEM_VERSION` and image names like
`localhost:5000/cooperskeep/kaithem-dev:<version>`. The runner
sets them automatically (version from
`pyproject.toml`, `IMAGE_PREFIX=localhost:5000/`; see the
`[env]` table in `bridge.toml`). Set
`IMAGE_PREFIX=` (empty) explicitly if your images live on
Docker Hub instead. `UV_LINK_MODE=copy` is also defaulted —
the dev container's bind-mounted venv/cache cross filesystems,
where uv hardlinks fail.

## pytest: unrecognized arguments: --report-log

The plugin must exist in the venv python actually runs. Inside
`kaithem-dev`, `.venv` is your **host** venv bind-mounted over
the image's, so run `uv sync --group test` on the host once
after pulling changes that add test dependencies. (And the flag
spelling is `--report-log`, with a hyphen.)

## A fixture is stuck in "starting"

The bring-up is holding the run lock, so the normal teardown
path cannot rescue it. Select the fixture: if the runner owns
its process, the inspector shows **Stop fixture** (SIGTERM) and
**Force-stop fixture** (kill -9) — force-stop escalates when a
process ignores SIGTERM, and only appears while the node is
`starting`/`stopping` with a direct process. The node shows
`stopping` between the signal and the exit. With no direct
process (server started outside the runner), fix and re-run
its `teardown=` instead, or kill the server by hand and press
`d` to re-scan.

## A fixture node says "failed to stop"

`detect=` still passes after `teardown=`. Open the fixture's
log in the center pane, check what is answering the probe, fix
the teardown command, then use the Dashboard's *Teardown all
fixtures* button.

## Port 8002 already in use

A previous test server is still running. Its fixture should
show `●` detected — use the Dashboard's *Teardown all fixtures*
button, or the *Diagnostics › Stop test server* action. Other
dev instances can keep the port if `KAITHEM_TEST_HTTP_PORT` is
set for both.

## sudo keeps asking

Enter the password once with the Dashboard's *Sudo password…*
button — it stays in RAM until the runner closes. A wrong
password re-prompts up to 3 attempts per command. It is never
written to disk or shown in logs.

Back to [index](index.md).
