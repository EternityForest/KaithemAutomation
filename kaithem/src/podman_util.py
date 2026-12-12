# SPDX-License-Identifier: GPL-3.0-or-later
"""Rootless podman wrapper.

Runs containers as a normal user. You pass the settings and bindings;
this module handles image pulling, failure alerts, and container cleanup.

- Images are pulled automatically if missing. While downloading, an info
  priority alert tells us. Failures raise alerts.
- Bindings are checked to exist before starting. Bindings are made
  writable via overlayfs so they work rootless.
- Containers are named with a ``kaithem-temp-`` prefix.
- Every hour (starting an hour after the system loads), any container with
  that prefix that hasn't been touched in a year is deleted.
- Images are never auto-pruned.
- Containers get stdin and stdout exposed as pipes.
- Containers registered with this module are shut off at exit via the
  kaithem.api lifespan hook.
- Helpers for listing, tagging, pulling, removing, pruning, exporting, and
  loading images back these tasks in the podman manager UI.
- Only rootless podman is supported (running as a normal user).  Spawning
  podman as root, or against a root-owned storage/conf dir, raises instead
  of silently corrupting the rootless storage.
"""

import json
import os
import shutil
import subprocess
import threading
import time
import traceback
from typing import Any, BinaryIO

import structlog
from scullery import messagebus

from kaithem.api.lifespan import at_shutdown
from kaithem.src import alerts

logger = structlog.get_logger(__name__)

CONTAINER_PREFIX = "kaithem-temp-"
CLEANUP_INTERVAL = 60 * 60
CLEANUP_MAX_AGE = 60 * 60 * 24 * 365

# Anything older than this is considered stale by ``prune``.  One week.
PRUNE_MAX_AGE = "168h"

# Every podman subprocess is launched from this directory.  Rootless podman
# re-execs itself: it saves the inherited cwd, unshares the user and mount
# namespaces, then ``chdir``s back to that path.  If Kaithem's cwd is not
# reachable in the new mount namespace (for example a host path that is
# masked or not yet mounted there), podman aborts with ``cannot chdir to
# <path>: No such file or directory``.  Launching from ``/``, which is always
# reachable, avoids that.  Podman's own paths are all absolute, so the cwd
# does not otherwise matter.
PODMAN_CWD = "/"

if os.environ.get("KAITHEM_IS_TESTING") == "y":
    v = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "../..",
        ".kaithem-podman-storage",
    )
else:
    v = os.path.expandvars("$HOME/.local/share/kaithem-containers/")

v = os.path.normpath(v)

# Podman subprocesses run from "/" so a rootless re-exec can always chdir
# back.  That means the small config files must live somewhere reachable
# from "/" too.  The storage root itself can stay in the repo for tests
if os.environ.get("KAITHEM_IS_TESTING") == "y":
    CONF_DIR = "/dev/shm/kaithem-podman-conf"
else:
    CONF_DIR = os.path.join(v, "podman", "conf")

# Podman also stats ``$XDG_CONFIG_HOME`` (default ``$HOME/.config``) when
# loading its config, and does so again after its rootless re-exec.  That
# path may not exist yet on a fresh home (e.g. the dev container's
# tmpfs ``/app-home``), and may be unreachable in the re-exec mount
# namespace even when it does exist, aborting every podman call with
# ``stat <home>/.config: no such file or directory``.  Point podman at an
# existing directory next to the other conf files, which are already
# chosen to be reachable from ``/``.
XDG_CONFIG_HOME = os.path.join(CONF_DIR, "xdg-config")

# Scratch space for image archives.  Deliberately on disk (not the vardir,
# which may be tmpfs) because exported images can be large.
IMAGE_TMP_DIR = os.path.join(v, "tmp")

# Paths of the config files we hand to podman.  ``set_storage`` rewrites
# storage.conf whenever the storage location changes without relying on
# shell-style env var expansion in the conf file.
_STORAGE_CONF = os.path.join(CONF_DIR, "storage.conf")
_CONTAINERS_CONF = os.path.join(CONF_DIR, "containers.conf")
_REGISTRIES_CONF = os.path.join(CONF_DIR, "registries.conf")

# Podman's runtime dir.  ``/tmp`` is available in containers where
# ``/run/user/<uid>`` is missing, and avoids the podman resolution bug seen
# with ``/dev/shm`` on some hosts.  A test or host runner can override it.
PODMAN_RUNTIME_DIR = os.environ.get(
    "KAITHEM_PODMAN_RUNTIME_DIR", "/tmp/kaithem-podman-run"
)

os.makedirs(PODMAN_RUNTIME_DIR, exist_ok=True)
os.makedirs("/dev/shm/kaithem-libpod-run", exist_ok=True)
os.chmod(PODMAN_RUNTIME_DIR, 0o700)
os.chmod("/dev/shm/kaithem-libpod-run", 0o700)


CONTAINER_CONF_CONTENT = """
[engine]
cgroup_manager = "cgroupfs"
tmpdir = "/dev/shm/kaithem-libpod-run"
image_copy_tmp_dir = "{image_copy_tmp_dir}"

"""

STORAGE_CONF_CONTENT = """
[storage]
rootless_storage_path = "{storage_path}"
driver = "overlay"
runroot = "{runroot}"

[storage.options.overlay]
ignore_chown_errors = "true"

[storage.options.pull_options]
use_hard_links="true"
enable_partial_images="true"

"""


def assert_integrity():
    uid = os.geteuid()
    if os.path.exists(v):
        assert os.stat(v).st_uid == uid, (
            f"Storage dir {v} is not owned by current user"
        )


def ensure_content(path: str, content: str):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        with open(path) as f:
            if f.read() == content:
                return
    with open(path, "w") as f:
        f.write(content)


def _write_storage_conf(storage_path: str) -> None:
    """Write ``storage.conf`` with the resolved ``storage_path`` baked in.

    Podman does not expand shell variables in ``rootless_storage_path``,
    so embedding the absolute path keeps the storage location correct
    no matter how the subprocess is launched.  ``set_storage`` rewrites
    this file every time the storage location changes.
    """
    ensure_content(
        _STORAGE_CONF,
        STORAGE_CONF_CONTENT.format(
            storage_path=storage_path, runroot=PODMAN_RUNTIME_DIR
        ),
    )
    # ``image_copy_tmp_dir`` is where podman unpacks OCI archives on
    # ``load``/``oci-archive:`` pull.  Its default (``/var/tmp``) may not
    # exist (e.g. in minimal containers), so point it at our disk-backed
    # scratch dir instead.
    os.makedirs(IMAGE_TMP_DIR, exist_ok=True)
    ensure_content(
        _CONTAINERS_CONF,
        CONTAINER_CONF_CONTENT.format(image_copy_tmp_dir=IMAGE_TMP_DIR),
    )

    assert_integrity()


def _ensure_podman_conf(storage_path: str) -> None:
    """Make sure podman's config files exist and are current.

    Called at import and again before every podman subprocess (via
    ``_podman_env``): the conf dir can be cleared under a running
    server (e.g. a tmpfs ``$HOME``), and podman aborts every call if a
    config file it is pointed at does not exist.
    """
    os.makedirs(CONF_DIR, exist_ok=True)
    os.makedirs(IMAGE_TMP_DIR, exist_ok=True)

    if not os.path.exists(_REGISTRIES_CONF):
        with open(_REGISTRIES_CONF, "w") as f:
            f.write("unqualified-search-registries = ['docker.io']\n")

    _write_storage_conf(storage_path)

    assert_integrity()


try:
    _ensure_podman_conf(os.path.join(v, "podman", "storage"))

except Exception:
    logger.exception("Failed to create dir for podman_util")

try:
    os.makedirs(XDG_CONFIG_HOME, exist_ok=True)
    # Keep the user's real config dir (and registry auth in it) working:
    # create ``$HOME/.config`` on a fresh home, and link any existing
    # ``containers/auth.json`` into the managed config home podman sees.
    real_config_home = os.path.abspath(
        os.environ.get("XDG_CONFIG_HOME")
        or os.path.join(os.path.expanduser("~"), ".config")
    )
    os.makedirs(real_config_home, exist_ok=True)
    if real_config_home != os.path.abspath(XDG_CONFIG_HOME):
        auth = os.path.join(real_config_home, "containers", "auth.json")
        link = os.path.join(XDG_CONFIG_HOME, "containers", "auth.json")
        if os.path.exists(auth) and not os.path.lexists(link):
            os.makedirs(os.path.dirname(link), exist_ok=True)
            os.symlink(auth, link)
except Exception:
    logger.exception("Failed to create XDG_CONFIG_HOME for podman_util")


env_extras = {
    "CONTAINERS_REGISTRIES_CONF": _REGISTRIES_CONF,
    "KAITHEM_PODMAN_STORAGE": os.path.join(v, "podman", "storage"),
    "CONTAINERS_STORAGE_CONF": _STORAGE_CONF,
    "CONTAINERS_CONF": _CONTAINERS_CONF,
}


for i in env_extras:
    os.environ[i] = env_extras[i]

# Not in global env, only give this to podman itself.
env_extras["XDG_RUNTIME_DIR"] = PODMAN_RUNTIME_DIR
env_extras["XDG_CONFIG_HOME"] = XDG_CONFIG_HOME


def set_storage(path: str) -> None:
    """Point rootless podman storage at ``path``.

    Tests use this to keep a persistent, gitignored storage directory
    shared across runs, so large images are not refetched every time.
    The storage.conf is rewritten with the resolved path so podman does
    not have to expand ``$KAITHEM_PODMAN_STORAGE`` itself, and the parent
    directory is created so the conf and storage tree always exist when
    podman first runs.
    """
    path = os.path.abspath(path)
    # Podman reaches into the parent of the storage path during startup
    # (for example to validate the libpod/overlay layout), so the parent
    # must exist even when only the leaf is being created fresh.
    os.makedirs(path, exist_ok=True)
    env_extras["KAITHEM_PODMAN_STORAGE"] = path
    _write_storage_conf(path)


def resolve_image_name(image: str):
    if ":" not in image:
        return f"{image}:latest"
    return image


def _podman(*args: str) -> list[str]:
    podman = shutil.which("podman")
    if not podman:
        raise RuntimeError("podman not found")
    return [podman, *args]


def _dir_uid(path: str) -> int | None:
    """Owning uid of ``path``, or None if it does not exist (yet)."""
    try:
        return os.stat(path).st_uid
    except OSError:
        return None


def _refuse_root_podman() -> None:
    """Refuse rootful podman and root-owned storage before spawning.

    This module is rootless-only: running as root would make every podman
    subprocess rootful against the same storage/conf paths, leaving
    root-owned files that break later rootless runs.  Likewise a storage
    or conf dir left root-owned by a one-off manual root command must fail
    loud here rather than corrupt state obscurely inside podman.
    """
    if os.geteuid() == 0:
        raise RuntimeError(
            "Refusing to run podman as root: podman_util is rootless-only "
            "and a rootful run against the same storage would corrupt it. "
            "Re-run Kaithem as a normal user."
        )
    for path in (env_extras["KAITHEM_PODMAN_STORAGE"], CONF_DIR):
        if _dir_uid(path) == 0:
            raise RuntimeError(
                f"Refusing to use podman path {path}: it is owned by root "
                f"but Kaithem is running as uid {os.getuid()}. Remove the "
                "directory (podman will recreate it) or chown it to the "
                "current user, then restart."
            )


def _podman_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for a podman subprocess, pinned to an accessible cwd."""
    _refuse_root_podman()
    try:
        # ``/dev/shm`` (test conf dir) can be cleared under a running
        # server; podman fails if its config home does not exist.
        os.makedirs(XDG_CONFIG_HOME, exist_ok=True)
        # Same for the storage/container/registry conf files: a cleared
        # conf dir (or a failed import-time write) must not make every
        # podman call fail for the life of the process.
        _ensure_podman_conf(env_extras["KAITHEM_PODMAN_STORAGE"])
    except Exception:
        logger.debug("Could not create podman config", exc_info=True)
    return {
        **os.environ,
        **env_extras,
        **(env or {}),
        # Keep PWD consistent with the ``cwd`` we pass to Popen.
        "PWD": PODMAN_CWD,
    }


def _podman_run(
    *args: str, env: dict[str, str] | None = None, **kwargs: Any
) -> subprocess.Popen[bytes]:
    return subprocess.Popen[bytes](
        _podman(*args),
        env=_podman_env(env),
        cwd=PODMAN_CWD,
        stdout=subprocess.PIPE,
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **kwargs,
    )


def _podman_quick_run(*args: str) -> str:
    p = _podman_run(*args)
    o, e = p.communicate()
    if not p.returncode == 0:
        raise RuntimeError(e[-1024:].decode("utf-8", errors="ignore"))

    return o.decode()


def _alert(name: str, priority: str, description: str) -> None:
    """Raise an alert with the given priority."""
    try:
        messagebus.post_message(
            "/system/notifications/errors",
            f"Podman alert: {description}",
        )
    except Exception:
        logger.exception("Failed to raise alert")


def _image_exists(image: str) -> bool:
    image = resolve_image_name(image)
    r = _podman_run("image", "exists", image)
    r.communicate()
    return r.returncode == 0


def _pull_image(image: str) -> None:
    """Pull the image if missing, raising an info alert while downloading."""
    image = resolve_image_name(image)

    alert = alerts.Alert(
        f"podman_pull_{image}",
        priority="info",
        description=f"Pulling image {image}",
        trip_delay=1,
    )
    alert.trip()

    try:
        _podman_quick_run("pull", image)
    except Exception:
        _alert(f"podman_pull_{image}", "error", traceback.format_exc())
        raise RuntimeError(f"Failed to pull image {image}")
    else:
        alert.clear()


def list_images() -> list[dict[str, Any]]:
    """Return local images grouped by image ID.

    Podman prints one row per tag and repeats the image's full tag list in
    every row, so rows are grouped by ID and their names unioned.

    Each entry is ``{"id", "names", "size", "created"}``.
    """
    out = _podman_quick_run("images", "--format", "json")
    try:
        raw = json.loads(out)
    except ValueError as e:
        raise RuntimeError(f"Could not parse podman image list: {e}")

    images: dict[str, dict[str, Any]] = {}
    for row in raw:
        image_id = row.get("Id")
        if not image_id:
            continue
        entry = images.setdefault(
            image_id,
            {
                "id": image_id,
                "names": [],
                "size": row.get("Size", 0),
                "created": row.get("Created", 0),
            },
        )
        for name in row.get("Names") or []:
            if name not in entry["names"]:
                entry["names"].append(name)
    return list(images.values())


def image_architecture(image: str) -> str:
    """Return the architecture (e.g. ``amd64``) of a local image."""
    if not image:
        raise ValueError("Image must be provided")
    out = _podman_quick_run(
        "image", "inspect", "--format", "{{.Architecture}}", image
    )
    return out.strip()


def get_image_arch(image: str) -> str:
    """Return an image's architecture, pulling the image if it is missing.

    Unlike :func:`image_architecture` this never fails just because the
    image has not been downloaded yet; it pulls a missing image first and
    then reports its architecture.  Used to expand ``${IMAGE_ARCH}`` in a
    project's ``[env]`` before a command runs.
    """
    if not image:
        raise ValueError("Image must be provided")
    resolved = resolve_image_name(image)
    if not _image_exists(resolved):
        _pull_image(resolved)
    return image_architecture(resolved)


def add_image_tag(image: str, new_tag: str) -> None:
    """Add another tag pointing at an existing local image."""
    if not image:
        raise ValueError("Image must be provided")
    if not new_tag:
        raise ValueError("New tag must be provided")
    _podman_quick_run("tag", image, new_tag)


def pull_image(image: str) -> None:
    """Pull the latest version of an image by tag, showing a progress alert."""
    if not image:
        raise ValueError("Image must be provided")
    _pull_image(image)


def prune(max_age: str = PRUNE_MAX_AGE) -> dict[str, str]:
    """Remove stopped containers and unused images older than ``max_age``.

    ``max_age`` is a podman duration such as ``"168h"`` (one week).  Running
    containers are never pruned.  Returns the podman output for each step.
    """
    return {
        "containers": _podman_quick_run(
            "container", "prune", "--force", "--filter", f"until={max_age}"
        ),
        "images": _podman_quick_run(
            "image", "prune", "--all", "--force", "--filter", f"until={max_age}"
        ),
    }


def export_image(image: str, path: str) -> None:
    """Write ``image`` to ``path`` as an OCI archive with zstd:chunked layers.

    The image's reference is preserved inside the archive so ``load_image``
    can restore the tag.
    """
    if not image:
        raise ValueError("Image must be provided")
    if not path:
        raise ValueError("Destination path must be provided")
    _podman_quick_run(
        "push",
        "--compression-format",
        "zstd:chunked",
        f"containers-storage:{image}",
        f"oci-archive:{path}:{image}",
    )


def load_image(path: str) -> str:
    """Load an image from an archive produced by :func:`export_image`."""
    if not path:
        raise ValueError("Archive path must be provided")
    return _podman_quick_run("load", "-i", path)


def remove_image(image: str) -> str:
    """Remove a local image by reference (tag or ID).

    If the image still has other tags, only the given reference is removed
    and the underlying image is kept; it is deleted once its last tag goes
    away.  Podman refuses to remove an image in use by a container.
    """
    if not image:
        raise ValueError("Image must be provided")
    return _podman_quick_run("rmi", image)


def _container_name(name: str) -> str:
    return f"{CONTAINER_PREFIX}{name}"


# Containers this process started.  Attached runs keep a Popen handle so we
# can wait on them; detached runs only keep the name.  Either way, stopping
# means removing the container by name, because signalling the ``podman run``
# client is not reliable.
_running: dict[str, subprocess.Popen[bytes]] = {}
_running_names: set[str] = set()
_running_lock = threading.RLock()


def run_container(
    image: str,
    name: str,
    bindings: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
    workdir: str = "/",
    stdin: BinaryIO | int | None = None,
    stdout: BinaryIO | int | None = None,
    stderr: BinaryIO | int | None = None,
    args: list[str] | None = None,
    detach: bool = False,
    publish: list[tuple[int, int]] | None = None,
    network: str | None = None,
    track: bool = False,
    remove_on_exit: bool = True,
    entrypoint: str | None = None,
    keep_user: bool = False,
) -> subprocess.Popen[bytes] | None:
    """Start a container with the settings and bindings you pass to it.

    bindings: dict of host_path -> container_path
    publish: list of (host_port, container_port) pairs
    network: podman network mode, for example ``"host"``.  When omitted
        podman's default private network is used.
    detach: run in the background and return None
    track: remember a detached container so ``stop_container`` can stop it.
        Attached containers are always tracked.
    remove_on_exit: add podman's ``--rm`` so an exited container is deleted
        at once.  Pass False to keep a stopped container around so its logs
        can still be read after a crash; ``stop_container``/``remove_container``
        delete it either way.
    entrypoint: override the image's ENTRYPOINT, so a keepalive container
        can run something reliable regardless of the image's default.
    keep_user: run the container as the invoking host user (``--userns=keep-id``
        plus an explicit ``--user``).  Use this for trusted first-party
        projects that need to read and write host files as the owning user
        rather than through subordinate UID/GID mappings.

    Returns a Popen handle if not detached, else None.
    """

    image = resolve_image_name(image)
    if bindings:
        for host in bindings:
            if not os.path.exists(host):
                _alert(
                    f"podman_bind_{host}",
                    "error",
                    f"Binding path {host} does not exist",
                )
                raise RuntimeError(f"Binding path {host} does not exist")

    cmd = _podman(
        "run",
        "--name",
        _container_name(name),
        "--storage-driver=overlay",
        "--replace",
        # Only fetch the image if it is not already local; never go
        # looking for a newer one on every run.
        "--pull=missing",
        "--detach" if detach else "--interactive",
        "--workdir",
        workdir,
    )
    if keep_user and os.geteuid() != 0:
        # Keep the host user's UID/GID inside the container so files the
        # app writes to bind mounts stay owned by the invoking user.
        cmd += [
            "--userns=keep-id",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
        ]
    if entrypoint is not None:
        cmd += ["--entrypoint", entrypoint]
    if network is not None:
        cmd += ["--network", network]
    if remove_on_exit:
        cmd.append("--rm")
    for host, ctr in (bindings or {}).items():
        cmd += ["--mount", f"type=bind,src={host},dst={ctr}"]
    for host_port, ctr_port in publish or []:
        cmd += ["--publish", f"{host_port}:{ctr_port}"]
    for k, v in (env or {}).items():
        cmd += ["--env", f"{k}={v}"]
    cmd += [image]
    if args:
        cmd += args

    try:
        p = subprocess.Popen(
            cmd,
            env=_podman_env(),
            cwd=PODMAN_CWD,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
        )
    except Exception:
        logger.exception("Failed to start container %s", name)
        _alert(
            f"podman_run_{name}",
            "error",
            f"Failed to start container {name}",
        )
        raise

    if not detach or track:
        # Track the running container so it can be shut off at exit.
        with _running_lock:
            _running_names.add(name)
            if not detach:
                _running[name] = p
    return p


def container_exists(name: str) -> bool:
    """Return whether a container with this name exists (any state)."""
    r = _podman_run("container", "exists", _container_name(name))
    r.communicate()
    return r.returncode == 0


def container_status(name: str) -> str:
    """Return podman's status string (e.g. ``running``), or ``missing``."""
    try:
        out = _podman_quick_run(
            "container",
            "inspect",
            "--format",
            "{{.State.Status}}",
            _container_name(name),
        )
    except Exception:
        return "missing"
    return out.strip()


def container_running(name: str) -> bool:
    """Return whether a container is currently running."""
    return container_status(name) == "running"


def start_container(name: str, track: bool = True) -> None:
    """Start an existing, stopped container by name.

    Unlike :func:`run_container` this never recreates the container, so a
    container kept around from an earlier run keeps its writable layer.
    """
    _podman_quick_run("restart", _container_name(name))
    if track:
        with _running_lock:
            _running_names.add(name)
    assert_integrity()


def stop_keep(name: str) -> None:
    """Stop a container but keep it, and its writable layer, around.

    Use this to shut a service off without losing whatever the container
    wrote to its own filesystem.  :func:`stop_container` removes instead.
    """
    try:
        _podman_quick_run("stop", _container_name(name))
    except Exception:
        logger.debug("Container %s was not running", name)
    with _running_lock:
        _running.pop(name, None)
    assert_integrity()


def exec_container(
    name: str,
    args: list[str],
    env: dict[str, str] | None = None,
    workdir: str | None = None,
    stdin: BinaryIO | int | None = None,
    stdout: BinaryIO | int | None = None,
    stderr: BinaryIO | int | None = None,
    detach: bool = False,
    tty: bool = False,
) -> subprocess.Popen[bytes]:
    """Run a command inside an already-running container.

    Uses ``podman exec`` so repeated commands share one container's
    writable layer rather than paying to create a fresh container each
    time.  The container must already be running.

    Set ``tty`` to allocate a pseudo terminal for the command.  Without
    one the command's stdout is a pipe, so most runtimes buffer their
    output and it only arrives when the command exits; with a TTY they
    line buffer it instead.  Use it whenever the output is streamed
    live.  The caller owns any cleanup, but note that killing the
    returned ``podman`` client now hangs up the command.
    """
    cmd = _podman("exec", "--detach" if detach else "--interactive")
    if tty and not detach:
        cmd.append("--tty")
    if workdir:
        cmd += ["--workdir", workdir]
    for k, v in (env or {}).items():
        cmd += ["--env", f"{k}={v}"]
    cmd += [_container_name(name), *args]
    assert_integrity()
    return subprocess.Popen(
        cmd,
        env=_podman_env(),
        cwd=PODMAN_CWD,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
    )


def container_logs(name: str, follow: bool = False) -> subprocess.Popen[bytes]:
    """Return a Popen streaming a container's logs (stdout+stderr merged)."""
    cmd = _podman("logs", _container_name(name))
    if follow:
        cmd.append("--follow")
    assert_integrity()
    return subprocess.Popen(
        cmd,
        env=_podman_env(),
        cwd=PODMAN_CWD,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


def remove_container(name: str) -> None:
    """Remove a container by name.  Missing containers are ignored."""
    try:
        _podman_quick_run("rm", "--force", _container_name(name))
    except Exception:
        logger.debug("Container %s not present", name)
    with _running_lock:
        _running.pop(name, None)
        _running_names.discard(name)
    assert_integrity()


def stop_container(name: str) -> None:
    with _running_lock:
        p = _running.pop(name, None)
        _running_names.discard(name)

    # Signalling the ``podman run`` client does not reliably stop the
    # container it started, so remove the container itself; the attached
    # client then exits on its own.  A container started in a previous
    # process has no handle here but still needs removing, so always try.
    try:
        _podman_quick_run("rm", "--force", _container_name(name))
    except Exception:
        if p is not None:
            logger.exception("Failed to remove container %s", name)
            # Fall back to signalling the client.  Never let this raise:
            # a dead/raced client (or a handle without ``terminate``)
            # must not abort shutdown of the remaining containers.
            try:
                p.terminate()
            except Exception:
                logger.debug(
                    "Could not terminate client for container %s",
                    name,
                    exc_info=True,
                )

    if p is not None:
        try:
            p.wait(timeout=10)
        except Exception:
            logger.exception("Failed to stop container %s", name)
            try:
                p.kill()
            except Exception:
                pass


def _cleanup() -> None:
    """Delete containers with our prefix that haven't been touched in a year."""
    try:
        r = _podman_quick_run(
            "ps",
            "-a",
            "--filter",
            f"name={CONTAINER_PREFIX}",
            "--format",
            "{{.Names}}",
        )

        for line in r.splitlines():
            line = line.strip()
            if not line.startswith(CONTAINER_PREFIX):
                continue
            try:
                inspect = _podman_quick_run(
                    "container",
                    "inspect",
                    "--format",
                    "{{.Created.Unix}}",
                    line,
                )

                created = int(inspect.strip())
                if time.time() - created > CLEANUP_MAX_AGE:
                    _podman_quick_run("rm", "--force", line)

            except Exception:
                logger.exception("Cleanup error")

    except Exception:
        logger.exception("Failed to cleanup podman containers")


def _cleanup_loop() -> None:
    # Start an hour after the system loads.
    time.sleep(60 * 60)
    while True:
        try:
            _cleanup()
        except Exception:
            logger.exception("Failed to cleanup podman containers")
        time.sleep(CLEANUP_INTERVAL)


threading.Thread(
    target=_cleanup_loop, daemon=True, name="podman_cleanup"
).start()


def _shutdown() -> None:
    with _running_lock:
        names = set(_running) | set(_running_names)
    for name in names:
        # Stop every container we can; one failure (e.g. podman itself
        # is broken) must not strand the rest or fail the shutdown hook.
        try:
            stop_container(name)
        except Exception:
            logger.exception("Failed to stop container %s at shutdown", name)


# Explicit registration (rather than ``@at_shutdown``) so ``_shutdown``
# stays callable under its own name, e.g. from tests.
at_shutdown(_shutdown)
