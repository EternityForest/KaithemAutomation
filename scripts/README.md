# Helper scripts

These are mostly meant to run from the project root (assume the
project root as cwd) or via `ckbridge`:

    ckbridge actions/diagnostics/check-route-security
    ckbridge list                       # every fixture/group/action + paths

There is no makefile anymore; `ckbridge` (see `bridge.toml` and
`cooperskeep_bridge/`) is the one entry point.

## Route security checks

`check_route_security.py` is a thin CLI over the reusable
`route_taint` package in this directory (stdlib-only; copy
`scripts/route_taint/` into another project to reuse it). It statically
checks web handlers — any decorator whose name contains `route`, plus
`websocket`, `legacy_route`, and anything decorated by a `@router`:

- `KAITAUTH`: public endpoint with no `require()`/auth check on the
  main code path. Recognized gates include `require`,
  `canUserDoThis`, `has_permission`, `check_forbidden`, negated
  guards, permission loops, delegation returns, and helpers/decorators
  wrapping them. Intentionally public handlers must use the no-op
  `@unauthenticated` marker from `kaithem.api.decorator_tags`.
- `KAITRAVERSAL`: tainted data reaches a filesystem sink, or a
  non-constant `os.path.join` is not sanitized. Sanitize with
  `fsutil.safe_join` (or a `@sanitizer`/`*_path` helper), or waive a
  line with `# pragma: allow-unsafe-traversal` at end of line, on the
  preceding line, or on the closing line of a multi-line call.
- `KAITAINT`: tainted data reaches a `@no_untrusted` sink
  (`eval`/`exec`/`compile`, `subprocess.*`, `pickle.loads`,
  unsafe `yaml.load`, ... built-in list).
- `KAITTAG`: misplaced tags — `@admin_only` without an
  `@authenticator`, or an `@authenticator` whose body has no gate.

Tags: `@router` (meta: its targets are public endpoints),
`@public_endpoint` (implies tainted inputs unless `@admin_only`),
`@authenticator` (meta: the decorated decorator authenticates its
target), `@unauthenticated`, `@admin_only` (full-trust; params
untainted; only legal inside an authenticator), `@sanitizer`,
`@no_untrusted`, `@returns_untrusted` (e.g. Quart cookie getters are
built-in sources). On handlers prefer the real decorators
`web.admin_only_page(permission)` (raises → login redirect) and
`web.admin_only_api(permission)` (returns JSON 401/403).

Run it directly or via ckbridge:

    scripts/check_route_security.py [--check traversal|auth|both] [--config config.json] [paths...]
    ckbridge actions/diagnostics/check-route-security

Exit status is 1 when findings are present.

### Reusing in another project

Python API:

    import sys
    sys.path.insert(0, "scripts")  # or copy route_taint/ alongside
    from route_taint import Analyzer, BuiltinTables
    from route_taint.tags import Tables

    tables = BuiltinTables.merged_with(Tables(
        sanitizer_calls=frozenset({"my_clean"}),
        sink_calls=frozenset({"my_exec"}),
        returns_untrusted_calls=frozenset({"request_cookie"}),
    ))
    findings = Analyzer(tables).run([Path("myapp")])

Or supply the same names as JSON via `--config`:

    {"sanitizer_calls": ["my_clean"], "sink_calls": ["my_exec"],
     "returns_untrusted_calls": ["request_cookie"],
     "tainted_attributes": ["args", "form"],
     "router_names": ["route", "websocket", "myrouter"]}

Expect some false positives for unusual auth shapes in a new
codebase; fix the route or extend `Tables` rather than annotating
blindly.

## Direct file write checks

`check_direct_file_writes.py` is a thin CLI over the stdlib-only
`direct_file_write_check` package in this directory. It flags
direct writes to constant file paths — `DIRECT_CONSTANT_WRITE`:

- Sinks: `open()`/`io.open()`/`Path.open()` with a non-append
  writable mode (`w`, `x`, `+`; modes containing `a` are excluded),
  `Path.write_text()`/`write_bytes()`, and `os.open()` with
  `O_WRONLY`/`O_RDWR`/`O_TRUNC` and no `O_APPEND`. The mode/flags
  must be a literal or stable constant; unknown ones are skipped.
- Constant-at-runtime paths: literals and stable constructions
  (`os.path.join`, `Path(...) / "name"`, f-strings, ...); module
  globals/class attributes only ever assigned stable values; locals
  whose assignments are all stable; and `self.*` attributes whose
  every assignment is in `__init__` (`__init__` parameters count,
  so `self.path = os.path.join(foo, "boottime")` is flagged).
  Parameters elsewhere, call results (incl. `tempfile`), and
  `os.environ` are not constant.
- Not flagged: append writes, temp-file writes later passed to
  `os.replace`/`os.rename`/`Path.replace`/`shutil.move` in the same
  function, and test code (`test_*.py`, `conftest.py`, `*/tests/*`
  are excluded from directory scans; explicitly passed files are
  always scanned).

Such writes are not atomic — a crash mid-write leaves a partial
file. Write a temporary file in the same directory and
`os.replace()` it over the destination instead. To waive a line,
add `# pragma: allow-direct-constant-file-write` on the line, the
preceding line, or the closing line of a multi-line call.

Run it directly:

    scripts/check_direct_file_writes.py [--format text|json] [paths...]

Defaults to `kaithem/src` and `kaithem/api`. Exit status is 1 when
findings are present. Limitations: same-file name resolution
(imported names count as stable atoms), flow-insensitive within a
scope, and `shutil.copy*`/archive/third-party writers are out of
scope.

The exception is `render-compose-override.sh`, which is also designed to run
directly. It regenerates `docker/docker-compose.override.yaml` so that the
host's audio/video/etc. group GIDs are inlined as a proper YAML list. Use it
on its own before invoking `docker compose`:

    scripts/render-compose-override.sh
    COMPOSE_FILE=docker/docker-compose.yaml:docker/docker-compose.override.yaml \
        docker compose up -d