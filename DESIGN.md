## Architecture

### Modules

Nearly all user content is stored in a "module", which is like a top level folder.  Modules contain "resources" of different types. These are not the same as Python modules.

You automate things by using the features that exist as resource type plugins.

These modules can be downloaded as a .zip and uploaded to another device.

With very few exceptions, we avoid storing anything dynamic outside of a module.



### Tag Points

A tag point is an object that holds a number, a string, JSON data, or binary data.

They are the primary way that different parts of the system connect to each other.

A light bulb device might expose a number tag representing the brightness, and a Chandler board might set that brightness in response to different conditions.

### Chandler

One of the star features of the system, and modeled after theater lighting control systems.
You have a board, which exists as a resource, and within that board you have groups.

Every group has a set of cues, only one of which can be active at a time.  A cue can have a sound, set lighting values, execute simple automation rules, or even display things on any web capable device for signage.

The automation rules work by triggering a row of commands whenever an event happens.  The pipeline runs in order until one of the commands tells it to stop, allowing for simple conditional logic.

### Users

By default, kaithem lets you log in with the username and password of the underlying linux user running the service, but also lets you create local users separate from the linux base system.


### Permissions

User accounts belong to one or more groups.  They have all permissions the groups have.  You can never assign a permission directly to a user, only through a group.

There's a special permission used almost everywhere, system_admin,
that is needed to create, edit, or delete most resources.  It is equivalent to full access to the underlying Linux user account that the server runs as.


In general, the permission model is binary rather than fine grained, making most changes requires system_adminbut there are some specific features that can be delegated to users with less authority.




## Devops concerns


When running inside a Docker container, the kaithem-host-services daemon must be running natively to enable login using host system credentials.  It runs as the same user the app does.

The standard way to run this in a real deployment is with the Docker instructions in the kaithem-scripts repo.



## Internals


### Language

Most everything is done in Python.  The frontend uses Typescript in Vue and Lit, and there are some modules(called "kegs") that are done in Rust.

The rust modules compile to WebAssembly and as such are cross platform, a separate rust build is not needed for every platform. The Python code is not distributed as a wheel; it installs from a source checkout or a Docker-built venv (the only wheel built is a stub-only `kaithem.api` types package for plugin authors).

Most frontend pieces compile with vite.  This is a multi page app, the difference pieces get put in various places.


### The public API

There is the kaithem.api module that defines the stable public interface.

Everything that can, should use this API.

### The public HTTP API

Stable HTTP endpoints live in the `kaithem.src.rest` package, are
served under `/api/`, and are registered on import.

* One endpoint per resource, GET unless it changes state.
* Prefer one endpoint that returns everything a client needs over
  several the client must combine.
* Describe every endpoint, with its parameters and assertions, in the
  Bruno collection at `kaithem/src/rest/bruno`.

For example, a page loads all of its CSS from a single
`/api/theming/style.css` link instead of several stylesheet tags; its `theme` parameter overrides the system theme for that page only.

This endpoint automatically gives you the Barrel.css framework in addition to configured theming.


### Core Plugins

These are always there. They load like plugins, but may access private internal APIs, and other plugins or even the main system itself can depend on them.

### Container apps

Container apps and the bridge test runner share one TOML dialect
and one parser (`cooperskeep_bridge`): fixtures, actions, pages,
runners, mains and container specs. Container apps are the same
config in a restricted mode: no sudo, no shell-evaluated global
env, and every command must run in a container.

A node's container spec (table, `[container.NAME]` string ref, or
the implicit `[container.default]`) is processed once into podman
flags/options by `cooperskeep_bridge.container`. All of a node's
commands `podman exec` into one shared keepalive instance named
`<project>-<node>` (project = the instance/app name, always
overridden programmatically), created through `podman_util`.
`/app` and `/data` are explicit binds in the spec (`/data` via
`${KAITHEM_CONTAINER_DATA_DIR}`); `/ipc` is always injected.
Shutdown is generated from the spec: stop, or remove when
`ephemeral`. Auto-started entries are `[[main]]` (webserver =
fixture + port proxy, staticfiles = directory, daemon = fixture).

The bridge engine drives the same parsed nodes on the host with
raw podman (user environment as baseline); container apps drive
them through `podman_util` with only explicit environment.



## Dev Info

* Plugins in kaithem/src/plugins get discovered and imported
* We use a Quart based web UI
* pages.require("permission_name") is used to secure those endpoints
* New dynamic UI pages compile with Vite as a multi page app
* Very simple UI pages can use server side Jinja2, but Mako is deprecated legacy work
* Vite sources are scattered everywhere but output to /static/vite
* /static/vite URLs map to /kaithem/data/static/vite
* Both Vue and Lit JS are used. Lit components do not use shadow DOM, they must work with the global barrel.css theme unless there's a specicic reason to isolate them.

### Running directly in uv

Running directly in a UV on bare metal is currently fully supported for development, because it makes debugging using VS Code tools much easier.

See https://github.com/EternityForest/KaithemAutomation/blob/master/kaithem/data/debian_runtime_dependencies.sh for what to install at the host level.



## Docker

Docker is normally used here for almost everything.  Development requires having a local docker
registry on port 5000, and being user 1000 on AMD64 linux, which you probably are.

### Dockerignore

Put something like this in the folder with your Kaithem and Dashbeard clones,
or else building may take way too long.

```
node_modules
vendor
.git
*.log
.venv
.test_venvs
__pycache__
.buildx-cache
docker-build

**/docker-build
**/.venv
**/.git
**/__pycache__
**/.buildx-cache
**/.test_venvs
**/node_modules
**/dist
**/.kaithem-podman-storage
**/.kaithem-podman-storage-in-container
**/.kaithem-web-resources-cache-in-container
**/.kaithem-hf-cache-in-container
```

### Code style

AI agents and humans alike can read the cooperskeep-code-style skill:

https://github.com/EternityForest/agent-skills


### The kaithem-host-services service

This a tiny python script living in the kaithem-scripts repo that installs with uv and provides authentication using the system auth mechanism.

### The Docker Compose images

### The Docker build steps

* build (`kaithem-build`): frontend/docs/kegs builds plus pinned requirements and a stub-only types wheel, built on amd64 only, runs on the host. Also tars the source tree for platform-build.
* platform-build (`kaithem-platform-build`): runs per platform, installs the pinned requirements and the source tree (including the compiled Rust crates) into a native `.venv`. Only build and platform-build need `kaithem/data/debian_setup_dependencies.sh`.
* kaithem (app): copies the platform-build venv into the slim runtime image.
* kaithem-dev: extends build; dev and build only run on the host (amd64).
* kiosk: Chromium configured for kiosk use.

### Build all containers

* Install docker compose with buildx support.
* Set up a local docker registry on port 5000


Local registry: `docker start d -p 5000:5000 --restart no --name local-registry registry:2`

Create the builder: `ckbridge actions/build/docker/create-buildx-builder`

Run the build command: `ckbridge actions/build/docker/build-production-docker-images`

Run the unit tests: `ckbridge tests/pytest` (or `cooperskeep-bridge run-all` for the full suite)

That command runs the tests against whatever is currently in the local filesystem,
but does it inside the docker.

`ckbridge tests/playwright-prod` Runs against `localhost:5000/cooperskeep/kaithem-dev:XXXX`,
which is the built production image lacking the dev tools.  This matters because we have to make
sure we don't depend on a dev tool.


#### Test on embedded hardware:

Now you can pull them on a Pi after configuring an unsecured repo:
`docker pull --platform linux/arm64 192.168.1.XX:5000/cooperskeep/kaithem:0.96.0`

Unsecured repo setup in /etc/docker/daemon.json

```json
{
  "insecure-registries" : ["192.168.1.26:5000"]
}
```
