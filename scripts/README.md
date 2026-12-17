# Helper scripts

These are mostly meant to run from the makefile in the root and assume the project root as cwd.
Go to the root and do "make help" for more info.

## Route security checks

`check_route_security.py` statically checks Quart route handlers
(any decorator whose name contains `route`, plus `websocket` and
`legacy_route`):

- `KAITRAVERSAL`: filesystem path construction/access that does not go
  through `fsutil.safe_join` (or a `*_path` helper wrapping it).
  Waive a line with `# pragma: allow-unsafe-traversal` at end of line,
  on the preceding line, or on the closing line of a multi-line call.
- `KAITAUTH`: no `require()`/auth check on the main code path.
  Recognized gates include `require`, `canUserDoThis`, `has_permission`,
  `check_forbidden`, project helpers/decorators wrapping them
  (`_check_admin`, `_admin_api`, ...), negated guards, permission loops,
  and delegation returns. Intentionally public handlers must use the
  no-op `@unauthenticated` marker from `kaithem.api.web`.

Run it directly or via make:

    scripts/check_route_security.py [--check traversal|auth|both] [paths...]
    make dev-check-route-security

Exit status is 1 when findings are present. The first full-tree run is
expected to produce some false positives for unusual auth shapes; fix
the route or extend detection in the checker rather than annotating
blindly.

The exception is `render-compose-override.sh`, which is also designed to run
directly. It regenerates `docker/docker-compose.override.yaml` so that the
host's audio/video/etc. group GIDs are inlined as a proper YAML list. Use it
on its own before invoking `docker compose`:

    scripts/render-compose-override.sh
    COMPOSE_FILE=docker/docker-compose.yaml:docker/docker-compose.override.yaml \
        docker compose up -d