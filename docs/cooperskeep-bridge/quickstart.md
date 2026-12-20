# Quick start

Every node also runs non-interactively with its `ckbridge`
path (shown in the inspector when a node is selected):

    ckbridge tests/pytest
    ckbridge actions/build/docker/create-buildx-builder
    ckbridge fixtures/appserver   # brought up inline, left running
    ckbridge --stop fixtures/appserver

Exit codes: 0 passed, 1 failed, 2 config/usage, 130 stopped
(Ctrl-C).

1. **Look at the Dashboard** (top of the sidebar). It shows the
   combined output of everything, plus pass/fail/blocked counts.
2. **Press the *Run all tests* button** (Dashboard) to run the
   whole suite in series. Fixtures (servers, containers, virtual
   Bluetooth) come up fresh first; you will see nodes flip to
   `… pending: waiting for fixtures` immediately, then to
   `▶` while they run.
3. **Run one thing:** select a test file, a test group, a fixture,
   or an action in the sidebar and press `r`.
   - Test file/group → runs it (fixtures permitting).
   - Fixture → brings it up fresh.
   - Action → launches a new session (see
     [concepts](concepts.md)).
4. **Stop:** `s` stops the current test run (or the selected
   action session when a session is selected).
5. **Clean up:** fixtures deliberately stay **up** after a run so
   you can poke at a failed server. Use the Dashboard's
   *Teardown all fixtures* button (with confirmation) when done.

## Reading the sidebar

- `○` idle · `…` pending (waiting) · `⛔` blocked (a dependency
  failed — the reason is in the inspector) · `▶` running ·
  `✓` passed · `✗` failed · `■` stopped.
- Fixture glyphs describe *detected reality* from the `detect=`
  probe, not just what we started: `●` running, `○` stopped,
  `✗` failed to start, `⚠` failed to stop, `?` not scanned yet.
  Press `d` to re-scan.

## Inspector

The right rail shows status, last ran/passed, last disk write,
duration, exit code, the command that will run, and live
CPU/RAM/disk totals for the node's processes.

Next: [concepts](concepts.md) ·
[troubleshooting](troubleshooting.md)
