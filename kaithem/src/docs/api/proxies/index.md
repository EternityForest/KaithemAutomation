# kaithem.api.proxies

Public API for exposing backends on a Kaithem path.

The implementation lives in the `CorePluginProxies` plugin; this module
is the stable import surface for other code:

```default
from kaithem.api.proxies import Proxy

proxy = Proxy(
    path="/myapp",
    target="http://127.0.0.1:8080",
    permissions=["view_status"],
)
...
proxy.close()
```

Two classes are available:

* [`Proxy`](#kaithem.api.proxies.Proxy) is the base implementation.  It forwards requests under
  its mount path with the prefix removed.
* [`PathProxy`](#kaithem.api.proxies.PathProxy) mounts a backend under a path prefix on the Kaithem
  host, for example `/apps/myapp`, and redirects the bare prefix to the
  canonical trailing-slash URL.  This is what the `proxy` resource type
  and container apps use.

## Attributes

| [`HeaderInterceptor`](#kaithem.api.proxies.HeaderInterceptor)   |    |
|-----------------------------------------------------------------|----|

## Classes

| [`PathProxy`](#kaithem.api.proxies.PathProxy)   | Expose a backend server under a path prefix on the Kaithem host.   |
|-------------------------------------------------|--------------------------------------------------------------------|
| [`Proxy`](#kaithem.api.proxies.Proxy)           | Expose a backend server at a path on the Kaithem host.             |

## Module Contents

### kaithem.api.proxies.HeaderInterceptor

### *class* kaithem.api.proxies.PathProxy(prefix: str, target: str, title: str | None = None, permissions: list[str] | None = None, module: str | None = None, resource: str | None = None, request_header_interceptors: list[HeaderInterceptor] | None = None, permissions_provider: collections.abc.Callable[[], list[str]] | None = None, rewrite: list[tuple[str, str] | list[str]] | None = None)

Bases: [`Proxy`](#kaithem.api.proxies.Proxy)

Expose a backend server under a path prefix on the Kaithem host.

Requests whose path is `prefix` or starts with `prefix` followed
by a slash are forwarded to the backend with the prefix removed.  The
bare prefix is 301-redirected to the canonical trailing-slash URL.

#### prefix

#### *async* \_\_call_\_(scope: asgiref.typing.Scope, receive: asgiref.typing.ASGIReceiveCallable, send: asgiref.typing.ASGISendCallable) → None

#### apps_page_url() → str

Return the path the apps page links to for this proxy.

### *class* kaithem.api.proxies.Proxy(path: str, target: str, title: str | None = None, permissions: list[str] | None = None, module: str | None = None, resource: str | None = None, request_header_interceptors: list[HeaderInterceptor] | None = None, permissions_provider: collections.abc.Callable[[], list[str]] | None = None, rewrite: list[tuple[str, str] | list[str]] | None = None)

Expose a backend server at a path on the Kaithem host.

Requests to the mount path and anything below it are forwarded to the
backend with the prefix removed.  Header handling (including cookie
scoping), HTTP and websocket relaying, target switching and teardown
all live here.

#### path

#### target

#### title

#### permissions *= []*

#### permissions_provider *= None*

#### module *= None*

#### resource *= None*

#### request_header_interceptors *= []*

#### rewrite *= [('^/$', '/index')]*

#### \_\_del_\_() → None

#### add_permission(permission: str) → None

Require an additional permission to reach the backend.

#### set_target(target: str) → None

Point the proxy at a different backend, atomically.

The new target is validated before anything changes, so an invalid
target leaves the proxy forwarding to the old backend.  In-flight
requests keep the target they started with; subsequent requests and
websockets use the new one.

#### close() → None

Unregister the proxy.  Safe to call more than once.

#### apps_page_url() → str

Return the URL the apps page links to for this proxy.

#### *async* \_\_call_\_(scope: asgiref.typing.Scope, receive: asgiref.typing.ASGIReceiveCallable, send: asgiref.typing.ASGISendCallable) → None
