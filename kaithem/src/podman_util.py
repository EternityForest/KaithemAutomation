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
- A portable OCI archive cache lives in ``<vardir>/.cache/oci`` alongside
  (not inside) podman storage.  Pulls and uploads export to it in the
  background; operations needing a missing image reinstall from the cache
  first, falling back to the network.  Deleting an image also deletes its
  cache entries.
- On first podman use, the OS/podman version fingerprint beside the
  storage is checked.  If it changed, ``podman system migrate`` runs
  under a warning alert; if migration fails the storage dir is wiped and
  rebuilt (images then reinstall from the cache).  All podman operations
  block/queue until this setup check finishes.
- If a quick podman command fails with podman's stale pause-process
  error (``invalid internal status ... resetting the pause process ...
  no such process``, left behind by a container/host restart with an
  unchanged fingerprint), ``podman system migrate`` runs once,
  serialized across threads, and the original command is retried once.
- If a quick podman command fails with ``database configuration
  mismatch`` (storage created under a different absolute path, e.g.
  host vs dev-container mount prefix), storage is wiped once,
  serialized across threads (images reinstall from the OCI cache), and
  the original command is retried once.
- Only rootless podman is supported (running as a normal user).  Spawning
  podman as root, or against a root-owned storage/conf dir, raises instead
  of silently corrupting the rootless storage.
"""

import atexit
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from typing import Any, BinaryIO, cast

import structlog
from scullery import messagebus

from kaithem.api.lifespan import at_shutdown
from kaithem.src import alerts, directories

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

# The real Popen class, saved at import so ``_podman_run`` can cast to
# ``Popen[bytes]`` even when a test double substitutes a plain callable
# for ``subprocess.Popen`` (subscripting that callable would fail).
_REAL_POPEN = subprocess.Popen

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
# from "/" too.  The storage root itself can stay in the repo for tests.
#
# In test mode the conf dir must also be per-process: a fixed path under
# /dev/shm is the *same* directory on the host and inside the dev
# container (which bind-mounts the host /dev), yet the absolute storage
# paths baked into the confs differ between the two sides
# (~/.../.kaithem-podman-storage vs /workspace/...), so whichever side
# rewrote the conf last silently won.  A unique mkdtemp dir per process
# keeps the two sides apart while staying on the reachable tmpfs.  The
# files are tiny and regenerated before every podman call, and the dir
# is removed at exit.
def _per_process_conf_dir() -> str:
    try:
        return tempfile.mkdtemp(prefix="kaithem-podman-conf-", dir="/dev/shm")
    except OSError:
        return tempfile.mkdtemp(prefix="kaithem-podman-conf-")


def _remove_per_process_conf_dir(path: str, pid: int) -> None:
    # Forked children inherit the atexit hook; only the process that
    # created the dir may remove it.
    if os.getpid() == pid:
        shutil.rmtree(path, ignore_errors=True)


if os.environ.get("KAITHEM_IS_TESTING") == "y":
    CONF_DIR = _per_process_conf_dir()
    atexit.register(_remove_per_process_conf_dir, CONF_DIR, os.getpid())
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

# Portable OCI archive cache: one zstd:chunked tar per image reference and
# architecture, under ``<vardir>/.cache/oci``.  Unlike podman storage this
# is meant to move with the vardir to another machine/OS/podman version,
# so the architecture is part of every cache path (see ``oci_cache_path``).
OCI_CACHE_DIR = os.path.join(directories.vardir, ".cache", "oci")

# Paths of the config files we hand to podman.  ``set_storage`` rewrites
# storage.conf whenever the storage location changes without relying on
# shell-style env var expansion in the conf file.
_STORAGE_CONF = os.path.join(CONF_DIR, "storage.conf")
_CONTAINERS_CONF = os.path.join(CONF_DIR, "containers.conf")
_REGISTRIES_CONF = os.path.join(CONF_DIR, "registries.conf")

# Podman's runtime dir.  ``/tmp`` is available in containers where
# ``/run/user/<uid>`` is missing, and avoids the podman resolution bug seen
# with ``/dev/shm`` on some hosts.  A test or host runner can override it.
# In test mode it must also be per-process (under CONF_DIR, like the conf
# files): /tmp and /dev are bind-mounted shared between the host and the
# dev container, so a fixed path would make both sides share one runroot
# (libpod locks, overlay run state, netns), corrupting each other's
# storage state -- the same isolation problem CONF_DIR already solves.
if os.environ.get("KAITHEM_IS_TESTING") == "y":
    PODMAN_RUNTIME_DIR = os.environ.get(
        "KAITHEM_PODMAN_RUNTIME_DIR",
        os.path.join(CONF_DIR, "podman-run"),
    )
    PODMAN_TMP_DIR = os.path.join(CONF_DIR, "libpod-run")
else:
    PODMAN_RUNTIME_DIR = os.environ.get(
        "KAITHEM_PODMAN_RUNTIME_DIR", "/tmp/kaithem-podman-run"
    )
    PODMAN_TMP_DIR = "/dev/shm/kaithem-libpod-run"

os.makedirs(PODMAN_RUNTIME_DIR, exist_ok=True)
os.makedirs(PODMAN_TMP_DIR, exist_ok=True)
os.chmod(PODMAN_RUNTIME_DIR, 0o700)
os.chmod(PODMAN_TMP_DIR, 0o700)


CONTAINER_CONF_CONTENT = """
[engine]
cgroup_manager = "cgroupfs"
tmpdir = "{tmpdir}"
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
        CONTAINER_CONF_CONTENT.format(
            tmpdir=PODMAN_TMP_DIR, image_copy_tmp_dir=IMAGE_TMP_DIR
        ),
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
            f.write("unqualified-search-registries = ['docker.io','ghcr.io']\n")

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


# --- Portable OCI cache naming ------------------------------------------------
#
# The cache mirrors the registry path so it stays intelligible when the
# vardir moves between machines:
#
#     hello-world        -> docker.io/library/hello-world/latest/amd64.tar
#     alpine:3.19        -> docker.io/library/alpine/3.19/amd64.tar
#     myhost:5000/a/b:v1 -> myhost-5000/a/b/v1/arm64.tar
#
# The leaf file is the architecture, so the same vardir can hold (and
# serve) tars for several architectures without collisions.


def oci_cache_dir() -> str:
    """Root of the portable OCI archive cache."""
    return OCI_CACHE_DIR


_ARCH_ALIASES = {
    "x86_64": "amd64",
    "amd64": "amd64",
    "aarch64": "arm64",
    "arm64": "arm64",
    "i386": "386",
    "i686": "386",
}


def host_architecture() -> str:
    """OCI architecture name (``amd64``, ``arm64``…) for this host."""
    machine = platform.machine().lower()
    return _ARCH_ALIASES.get(machine, machine or "unknown")


def normalize_image_name(image: str) -> str:
    """Fully qualify an image reference the way podman resolves it.

    ``hello-world`` becomes ``docker.io/library/hello-world:latest`` and
    ``myuser/app`` becomes ``docker.io/myuser/app:latest``; references
    that already carry a registry (a ``.``/``:`` in the first component,
    or ``localhost``) are kept.  A missing tag means ``:latest``; a
    digest reference keeps its digest.
    """
    if not image:
        raise ValueError("Image must be provided")
    ref = image.strip()
    digest = ""
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    tag = "latest"
    slash = ref.rfind("/")
    colon = ref.rfind(":")
    if colon > slash:
        tag = ref[colon + 1 :]
        ref = ref[:colon]
    parts = [p for p in ref.split("/") if p not in ("", ".")]
    if not parts:
        raise ValueError("Image must be provided")
    if len(parts) == 1:
        parts = ["docker.io", "library", parts[0]]
    elif (
        "." not in parts[0] and ":" not in parts[0] and parts[0] != "localhost"
    ):
        parts = ["docker.io", *parts]
    repo = "/".join(parts)
    return f"{repo}@{digest}" if digest else f"{repo}:{tag}"


# Transports whose remainder is ``<path>[:<reference>]``.
_PATH_TRANSPORTS = (
    "oci-archive:",
    "docker-archive:",
    "oci:",
    "dir:",
    "tarball:",
)


def _local_ref_for_export(image: str) -> str | None:
    """Local reference ``image`` installs, for cache-export scheduling.

    A pull may name a transport instead of a plain reference, e.g.
    ``oci-archive:/path/to.tar:ghcr.io/example/app:latest`` or
    ``docker://ghcr.io/example/app:latest``.  Podman installs the
    *reference* part locally, so that is what must be exported to the
    cache; scheduling the transport string itself would export
    ``containers-storage:oci-archive:...``, which podman rejects.
    Returns ``None`` for a path transport carrying no reference
    (``oci-archive:/path/to.tar``): the installed name is then only
    known from local storage after the pull.
    """
    ref = image.strip()
    while ref:
        if ref.startswith("containers-storage:"):
            ref = ref.removeprefix("containers-storage:").strip()
            continue
        if ref.startswith("docker://"):
            ref = ref.removeprefix("docker://").strip()
            continue
        for transport in _PATH_TRANSPORTS:
            if ref.startswith(transport):
                _path, sep, remainder = ref[len(transport) :].partition(":")
                if not sep:
                    return None
                return remainder.strip() or None
        return ref
    return None


_UNSAFE_CACHE_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def _cache_component(component: str) -> str:
    """Make one path component filesystem-safe (and never ``.``/``..``)."""
    cleaned = _UNSAFE_CACHE_CHARS.sub("-", component).strip("-")
    if cleaned in ("", ".", ".."):
        return "_"
    return cleaned


def oci_cache_path(image: str, arch: str | None = None) -> str:
    """Cache tar path for ``image`` (defaults to this host's architecture)."""
    normalized = normalize_image_name(image)
    if "@" in normalized:
        repo, tag = normalized.split("@", 1)
    else:
        repo, tag = normalized.rsplit(":", 1)
    parts = [_cache_component(p) for p in repo.split("/")]
    leaf = f"{_cache_component(arch or host_architecture())}.tar"
    return os.path.join(oci_cache_dir(), *parts, _cache_component(tag), leaf)


def _delete_cache_for_image(image: str) -> None:
    """Delete every cached arch tar for one image reference (and tag).

    Other tags of the same repository, and cache entries for other
    images, are left alone.  Empty parent directories up to the cache
    root are pruned so the cache does not accumulate husks.
    """
    try:
        tag_dir = os.path.dirname(oci_cache_path(image))
    except ValueError:
        return
    shutil.rmtree(tag_dir, ignore_errors=True)
    root = os.path.abspath(oci_cache_dir())
    parent = os.path.abspath(os.path.dirname(tag_dir))
    while parent != root and parent.startswith(root + os.sep):
        try:
            os.rmdir(parent)
        except OSError:
            break
        parent = os.path.dirname(parent)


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
    # Every podman subprocess funnels through here, so this is the gate:
    # callers block/queue until the storage setup check (migration or
    # wipe-and-rebuild) has finished.  The setup thread itself bypasses
    # via a thread-local flag (see ``_wait_ready``).
    _wait_ready()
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
    # Not ``subprocess.Popen[bytes](...)``: the runtime subscript breaks
    # callers/test doubles that substitute a plain callable for Popen.
    return cast(
        _REAL_POPEN[bytes],
        subprocess.Popen(
            _podman(*args),
            env=_podman_env(env),
            cwd=PODMAN_CWD,
            stdout=subprocess.PIPE,
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **kwargs,
        ),
    )


# --- Stale pause-process / storage-mismatch self-heal ------------------------
#
# Two storage-state failures make *every* podman command fail before
# doing any work, with no version change for the fingerprint gate below
# to catch:
#
# 1. Stale pause process.  Podman's pause-process bookkeeping lives in
#    storage but is validated against a live PID.  A container/host
#    restart (e.g. the dev container being recreated) can leave storage
#    pointing at a pause process that no longer exists::
#
#        invalid internal status, try resetting the pause process with
#        "podman system migrate": could not find any running process:
#        no such process
#
#    ``podman system migrate`` resets it, preserving storage.  Same PID
#    namespace → ``migrate`` works.
#
# 2. Database configuration mismatch.  The storage DB records absolute
#    paths (static dir, runroot, ...) from whoever created it.  If the
#    same storage tree is later used under a different mount prefix
#    (host ``~/.../.kaithem-podman-storage`` vs dev container
#    ``/workspace/...``), podman refuses::
#
#        database static dir "" does not match our static dir
#        ".../libpod": database configuration mismatch
#
#    Neither ``migrate`` nor any other command can fix this — migrate
#    hits the same mismatch.  The only recovery is wiping storage
#    (``_wipe_storage``), exactly as the fingerprint gate does after a
#    failed migration: images reinstall from the portable OCI cache in
#    the vardir (untouched by the wipe) or the network.
#
# So a quick command failing with either signature heals once and
# retries once: migrate for (1), wipe for (2).  A generation counter
# (bumped by each successful heal, checked under the heal lock)
# coalesces concurrent failures into a single heal: threads whose
# failure predates the latest heal just retry.  A thread-local depth
# budget caps healing at one heal+retry per top-level call, so a heal
# that "succeeds" without fixing the error cannot loop, and the heal's
# own podman calls (flagged thread-locally) never heal.  The streaming
# ``_podman_run`` paths are not healed here; the next quick command
# heals storage first.

_heal_lock = threading.Lock()
_heal_tls = threading.local()
_heal_generation = 0
_STALE_PAUSE_SIGNATURES = (
    "resetting the pause process",
    "invalid internal status",
)
_STORAGE_MISMATCH_SIGNATURE = "database configuration mismatch"


def _is_stale_pause_error(error_text: str) -> bool:
    text = error_text.lower()
    return all(signature in text for signature in _STALE_PAUSE_SIGNATURES)


def _is_storage_mismatch_error(error_text: str) -> bool:
    return _STORAGE_MISMATCH_SIGNATURE in error_text.lower()


def _heal_stale_pause_process(
    error_text: str, generation_at_failure: int
) -> bool:
    """Run ``podman system migrate`` to reset stale pause-process state.

    Returns True if storage was healed (by this call, or by a concurrent
    thread's heal that already bumped the generation past
    ``generation_at_failure``) and the caller should retry; False if the
    migrate itself failed and the caller should raise its original error.
    """
    global _heal_generation
    with _heal_lock:
        if generation_at_failure != _heal_generation:
            return True
        _heal_tls.active = True
        try:
            logger.warning(
                "Podman pause-process state is stale (%s); "
                "running podman system migrate to reset it",
                error_text.strip()[:200],
            )
            _podman_quick_run("system", "migrate")
        except Exception:
            logger.debug(
                "Pause-process reset via podman system migrate failed",
                exc_info=True,
            )
            return False
        finally:
            _heal_tls.active = False
        _heal_generation += 1
        return True


def _heal_storage_mismatch(error_text: str, generation_at_failure: int) -> bool:
    """Wipe storage whose recorded paths belong to another mount prefix.

    Same contract as :func:`_heal_stale_pause_process`.  The wipe is
    announced: images reinstall from cache/network afterwards.
    """
    global _heal_generation
    with _heal_lock:
        if generation_at_failure != _heal_generation:
            return True
        _heal_tls.active = True
        try:
            logger.warning(
                "Podman storage was created under a different path (%s); "
                "wiping it — images will be reinstalled from cache",
                error_text.strip()[:200],
            )
            _wipe_storage()
        except Exception:
            logger.debug(
                "Storage wipe after configuration mismatch failed",
                exc_info=True,
            )
            return False
        finally:
            _heal_tls.active = False
        _heal_generation += 1
        _alert(
            "podman_storage_mismatch",
            "warning",
            "Podman storage belonged to a different path and was wiped; "
            "images will be reinstalled from the local cache.",
        )
        return True


def _podman_quick_run(*args: str) -> str:
    p = _podman_run(*args)
    o, e = p.communicate()
    if p.returncode == 0:
        return o.decode()

    error_text = e[-1024:].decode("utf-8", errors="ignore")
    # ``system migrate``/``system reset`` themselves (fingerprint gate,
    # heal, or wipe) must never trigger a heal: their failure is handled
    # by the caller.  The depth budget allows one heal+retry per
    # top-level call.
    is_system_maintenance = args[:1] == ("system",)
    heal_depth = getattr(_heal_tls, "retry_depth", 0)
    healed = False
    if (
        not is_system_maintenance
        and heal_depth == 0
        and not getattr(_heal_tls, "active", False)
    ):
        if _is_storage_mismatch_error(error_text):
            healed = _heal_storage_mismatch(error_text, _heal_generation)
        elif _is_stale_pause_error(error_text):
            healed = _heal_stale_pause_process(error_text, _heal_generation)
    if healed:
        _heal_tls.retry_depth = heal_depth + 1
        try:
            return _podman_quick_run(*args)
        finally:
            _heal_tls.retry_depth = heal_depth
    raise RuntimeError(error_text)


def _alert(name: str, priority: str, description: str) -> None:
    """Raise an alert with the given priority."""
    try:
        messagebus.post_message(
            "/system/notifications/errors",
            f"Podman alert: {description}",
        )
    except Exception:
        logger.exception("Failed to raise alert")


# --- Storage fingerprint, migration, and the setup gate ----------------------
#
# Podman storage is only guaranteed compatible with the OS/podman version
# that created it.  A fingerprint of that version is kept beside the
# storage (host-local state, deliberately *not* in the portable vardir
# cache).  The first podman operation of a process checks it: matching
# fingerprints proceed immediately; a changed fingerprint runs
# ``podman system migrate`` under a warning alert while every other
# podman caller blocks on ``_setup_lock``.  If migration fails, the whole
# storage dir is wiped and rebuilt — images reinstall from the OCI cache
# (or the web) on demand.

_setup_lock = threading.Lock()
_setup_done = threading.Event()
_setup_tls = threading.local()


def _fingerprint_path() -> str:
    """Where the storage fingerprint lives for the current storage path."""
    storage = os.path.abspath(env_extras["KAITHEM_PODMAN_STORAGE"])
    return os.path.join(os.path.dirname(storage), ".storage-fingerprint.json")


def _podman_version() -> str:
    """Version string of the local podman binary (raises if unavailable)."""
    out = _podman_quick_run("version", "--format", "{{.Client.Version}}")
    version = out.strip().splitlines()[0].strip() if out.strip() else ""
    if not version:
        raise RuntimeError("Could not determine podman version")
    return version


def _os_fingerprint() -> str:
    """``id:version`` of the host OS, e.g. ``ubuntu:24.04``."""
    try:
        release = platform.freedesktop_os_release()
    except (AttributeError, OSError, ValueError):
        release = {}
    os_id = release.get("ID") or platform.system().lower()
    version = release.get("VERSION_ID") or platform.release()
    return f"{os_id}:{version}"


def _current_fingerprint() -> dict[str, str]:
    return {
        "podman": _podman_version(),
        "os": _os_fingerprint(),
        "arch": host_architecture(),
    }


def _read_fingerprint() -> dict[str, str] | None:
    try:
        with open(_fingerprint_path()) as handle:
            data = json.load(handle)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _write_fingerprint(fingerprint: dict[str, str]) -> None:
    # Best-effort: sandboxed/test environments may forbid the write; the
    # next process simply re-records (or re-checks) then.
    path = _fingerprint_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            json.dump(fingerprint, handle, sort_keys=True)
    except Exception:
        logger.debug("Could not write podman fingerprint", exc_info=True)


def _run_system_migrate() -> str:
    """Run podman's own storage/container migration for this version."""
    return _podman_quick_run("system", "migrate")


def force_rmtree(path: str) -> bool:
    """Delete a directory tree, fixing up permissions as needed.

    Rootless podman's overlay layers contain read-only directories (and
    files owned by mapped subordinate UIDs), so a plain ``shutil.rmtree``
    raises ``PermissionError`` and leaves them behind — which then breaks
    later cleanup that assumes it can unlink them.  Read-only dirs are
    chmod'ed writable and retried; anything still left (foreign owners)
    is deleted from inside a podman user namespace, where this user holds
    the mapped root.  Returns True if ``path`` no longer exists.
    """
    if not os.path.lexists(path):
        return True

    def retry_after_chmod(func, failed_path: str, exc: BaseException):
        for target in (os.path.dirname(failed_path), failed_path):
            try:
                os.chmod(target, 0o700)
            except OSError:  # pragma: no-cover - path already gone
                pass
        try:
            func(failed_path)
        except OSError:
            logger.debug(
                "Could not remove %s even after chmod",
                failed_path,
                exc_info=True,
            )

    try:
        shutil.rmtree(path, onexc=retry_after_chmod)
    except OSError:
        logger.debug("rmtree of %s failed", path, exc_info=True)
    if not os.path.lexists(path):
        return True

    try:
        subprocess.run(
            _podman("unshare", "rm", "-rf", path),
            env=_podman_env(),
            cwd=PODMAN_CWD,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=False,
        )
    except Exception:
        logger.debug("podman unshare cleanup of %s failed", path, exc_info=True)
    return not os.path.lexists(path)


def _wipe_storage() -> None:
    """Remove the entire podman storage dir and recreate it empty.

    ``podman system reset`` goes first: it stops/removes containers and
    deletes images/volumes through podman itself, which is the only
    correct way to knock down the storage podman is managing.  Whatever
    reset leaves behind is cleared with :func:`force_rmtree` (read-only
    dirs chmod'ed, foreign-owned files removed inside a podman user
    namespace).  This process's tracked-container registry is cleared
    (those containers no longer exist), config files are regenerated, and
    the portable OCI cache in the vardir is untouched, so images
    reinstall from there afterwards.
    """
    storage = os.path.abspath(env_extras["KAITHEM_PODMAN_STORAGE"])
    if storage in (
        os.path.abspath("/"),
        os.path.abspath(os.path.expanduser("~")),
    ):
        raise RuntimeError(
            f"Refusing to wipe unsafe podman storage path {storage}"
        )

    try:
        _podman_quick_run("system", "reset", "--force")
    except Exception:
        logger.debug(
            "podman system reset failed before storage wipe", exc_info=True
        )

    if not force_rmtree(storage):
        raise RuntimeError(f"Could not wipe podman storage dir {storage}")
    os.makedirs(storage, exist_ok=True)

    with _running_lock:
        _running.clear()
        _running_names.clear()

    _ensure_podman_conf(storage)


def _run_setup_check() -> bool:
    """Check the fingerprint; migrate (or wipe) if OS/podman changed.

    Returns True if a migration or wipe was performed.  Unknown-current
    (podman missing/unusable) fails open: log and let later operations
    surface the real error, rather than wiping storage blind.
    """
    try:
        current = _current_fingerprint()
    except Exception:
        logger.debug(
            "Skipping podman storage check: cannot determine current version",
            exc_info=True,
        )
        return False

    saved = _read_fingerprint()
    if saved == current:
        return False
    if saved is None:
        # First run (or a pre-cache install): nothing trustworthy to
        # migrate from, so just record the fingerprint.
        _write_fingerprint(current)
        return False

    logger.info(
        "Podman/OS version changed (%s -> %s); migrating storage",
        saved,
        current,
    )
    alert = alerts.Alert(
        "podman_storage_migration",
        priority="warning",
        description=(
            "Podman or OS version changed. Migrating container storage; "
            "container operations are paused until it finishes."
        ),
    )
    alert.trip()
    try:
        try:
            _run_system_migrate()
        except Exception:
            logger.exception(
                "Podman storage migration failed; wiping storage and "
                "reinstalling images from cache"
            )
            _alert(
                "podman_storage_migration",
                "error",
                "Podman storage migration failed; storage was wiped and "
                "images will be reinstalled from the local cache.",
            )
            _wipe_storage()
        _write_fingerprint(current)
        return True
    finally:
        alert.clear()


def _wait_ready() -> None:
    """Block until the storage setup check has run exactly once.

    The first caller runs the check itself (the podman calls it makes
    bypass this gate via a thread-local flag); concurrent callers queue
    on the lock behind it.
    """
    if _setup_done.is_set() or getattr(_setup_tls, "active", False):
        return
    with _setup_lock:
        if _setup_done.is_set():
            return
        _setup_tls.active = True
        try:
            _run_setup_check()
        except Exception:
            logger.exception("Podman storage setup check failed")
        finally:
            _setup_tls.active = False
            _setup_done.set()


def run_migration_check(force: bool = False) -> bool:
    """Run the storage fingerprint/migration check now, blocking.

    Normally a no-op once the first podman operation has run the check.
    With ``force=True`` the check re-runs immediately (e.g. a test that
    tampered with the fingerprint).  Returns True if a migration or
    storage wipe was performed.
    """
    if getattr(_setup_tls, "active", False):
        return _run_setup_check()
    with _setup_lock:
        if _setup_done.is_set() and not force:
            return False
        _setup_tls.active = True
        try:
            migrated = _run_setup_check()
        finally:
            _setup_tls.active = False
            _setup_done.set()
        return migrated


def _image_exists(image: str) -> bool:
    image = resolve_image_name(image)
    r = _podman_run("image", "exists", image)
    r.communicate()
    return r.returncode == 0


def _image_names_by_id() -> dict[str, set[str]]:
    """Snapshot of local images as ``{image id: {names}}`` ({} on error)."""
    try:
        return {entry["id"]: set(entry["names"]) for entry in list_images()}
    except Exception:
        logger.debug("Could not snapshot local images", exc_info=True)
        return {}


def _schedule_new_or_uncached_exports(before: dict[str, set[str]]) -> None:
    """Schedule cache exports for names introduced since ``before``.

    Also schedules names whose cache entry is missing, covering a
    pull/archive replacing an existing image under the same name.
    """
    to_schedule: set[str] = set()
    for image_id, names in _image_names_by_id().items():
        to_schedule.update(names - before.get(image_id, set()))
        for name in names:
            if not os.path.isfile(oci_cache_path(name)):
                to_schedule.add(name)
    for name in sorted(to_schedule):
        _schedule_cache_export(name)


def _pull_image(image: str) -> None:
    """Pull the image if missing, raising an info alert while downloading."""
    image = resolve_image_name(image)
    before = _image_names_by_id()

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
        # Refresh the portable cache copy in the background; a failure
        # there must not fail this pull.
        # ``_schedule_cache_export`` resolves transport references
        # (``oci-archive:<path>:<ref>``, ``docker://<ref>``...) to the
        # local reference they install; the snapshot pass additionally
        # covers ref-less transports, whose installed name is only
        # known from local storage after the pull.
        _schedule_cache_export(image)
        _schedule_new_or_uncached_exports(before)


def _load_archive(path: str) -> str:
    """Load an OCI archive into local storage, returning podman output."""
    return _podman_quick_run("load", "-i", path)


_image_locks: dict[str, threading.Lock] = {}
_image_locks_lock = threading.Lock()


def _image_lock_for(key: str) -> threading.Lock:
    with _image_locks_lock:
        return _image_locks.setdefault(key, threading.Lock())


def ensure_image(image: str) -> str:
    """Make ``image`` available locally, reinstalling it if missing.

    Preference order: already local, then the portable OCI cache in the
    vardir, then the network (which also schedules a background cache
    export).  A cache tar that fails to load is discarded and the
    network is used.  Returns the normalized image reference.
    """
    if not image:
        raise ValueError("Image must be provided")
    resolved = resolve_image_name(image)
    normalized = normalize_image_name(image)
    # Serialize concurrent reinstalls of the same image (e.g. several
    # container apps starting at once after a storage wipe).
    with _image_lock_for(normalized):
        if _image_exists(resolved):
            return normalized

        cache_path = oci_cache_path(normalized)
        if os.path.isfile(cache_path):
            try:
                _load_archive(cache_path)
            except Exception:
                logger.exception(
                    "Cached image %s failed to load; discarding it", normalized
                )
                _alert(
                    f"podman_cache_{normalized}",
                    "error",
                    f"Cached image {normalized} could not be loaded; "
                    "it was discarded and will be pulled again.",
                )
                try:
                    os.remove(cache_path)
                except OSError:  # pragma: no-cover - cache already gone
                    pass
            else:
                return normalized

        _pull_image(normalized)
        return normalized


# --- Background OCI cache exports ---------------------------------------------

_cache_export_pending: set[str] = set()
_cache_export_lock = threading.Lock()
_cache_export_event = threading.Event()
_cache_worker_started = False


def _schedule_cache_export(image: str) -> None:
    """Export ``image`` to the OCI cache in the background (coalesced)."""
    global _cache_worker_started
    local_ref = _local_ref_for_export(image)
    if local_ref is None:
        logger.debug("Skipping cache export for %s: no local reference", image)
        return
    try:
        normalized = normalize_image_name(local_ref)
    except ValueError:
        return
    with _cache_export_lock:
        _cache_export_pending.add(normalized)
        start_worker = not _cache_worker_started
        _cache_worker_started = True
    _cache_export_event.set()
    if start_worker:
        threading.Thread(
            target=_cache_export_loop, daemon=True, name="podman_cache_export"
        ).start()


def _cache_export_loop() -> None:
    while True:
        _cache_export_event.wait()
        _cache_export_event.clear()
        # Coalesce bursts of pulls/uploads into one export pass.
        time.sleep(1.0)
        with _cache_export_lock:
            batch = sorted(_cache_export_pending)
            _cache_export_pending.clear()
        for image in batch:
            _export_image_to_cache(image)


def _export_image_to_cache(image: str) -> None:
    """Write ``image`` to its cache path atomically; never raises."""
    arch = host_architecture()
    try:
        arch = image_architecture(image) or arch
    except Exception:
        logger.debug(
            "Could not inspect cached image %s arch", image, exc_info=True
        )
    destination = oci_cache_path(image, arch)
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    # Write beside the destination and rename, so a crash mid-export
    # never leaves a partial tar that looks like a valid cache entry.
    temporary = f"{destination}.part-{os.getpid()}-{threading.get_ident()}"
    try:
        try:
            os.remove(temporary)
        except OSError:  # pragma: no-cover - temp file does not exist
            pass
        _export_image_file(normalize_image_name(image), temporary)
        os.replace(temporary, destination)
    except Exception:
        logger.exception("Failed to export image %s to OCI cache", image)
        _alert(
            f"podman_cache_export_{image}",
            "error",
            f"Could not export image {image} to the local OCI cache.",
        )
        try:
            os.remove(temporary)
        except OSError:  # pragma: no-cover - defensive teardown/best-effort path
            pass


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
    """Return the architecture (e.g. ``amd64``) of an image.

    A missing image is installed first (cache before web), so this only
    fails if the image cannot be obtained at all.
    """
    if not image:
        raise ValueError("Image must be provided")
    ensure_image(image)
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
    ensure_image(resolved)
    return image_architecture(resolved)


def add_image_tag(image: str, new_tag: str) -> None:
    """Add another tag pointing at an existing local image."""
    if not image:
        raise ValueError("Image must be provided")
    if not new_tag:
        raise ValueError("New tag must be provided")
    ensure_image(image)
    _podman_quick_run("tag", image, new_tag)
    # The new name needs its own cache entry so later reinstalls by that
    # name hit the cache too.
    _schedule_cache_export(normalize_image_name(new_tag))


def pull_image(image: str) -> None:
    """Pull the latest version of an image by tag, showing a progress alert.

    This is an explicit user request for a fresh copy, so it always
    goes to the network (unlike auto-pulls, which prefer the OCI cache)
    and refreshes the cache entry in the background afterwards.
    """
    if not image:
        raise ValueError("Image must be provided")
    _pull_image(image)


def _local_image_names() -> set[str]:
    """All names currently present in local storage (empty on error)."""
    try:
        return {name for entry in list_images() for name in entry["names"]}
    except Exception:
        logger.debug("Could not list local images", exc_info=True)
        return set()


def prune(max_age: str = PRUNE_MAX_AGE) -> dict[str, str]:
    """Remove stopped containers and unused images older than ``max_age``.

    ``max_age`` is a podman duration such as ``"168h"`` (one week).  Running
    containers are never pruned.  Cache entries for images this removes
    are deleted too.  Returns the podman output for each step.
    """
    names_before = _local_image_names()
    results = {
        "containers": _podman_quick_run(
            "container", "prune", "--force", "--filter", f"until={max_age}"
        ),
        "images": _podman_quick_run(
            "image", "prune", "--all", "--force", "--filter", f"until={max_age}"
        ),
    }
    for name in names_before - _local_image_names():
        _delete_cache_for_image(name)
    return results


def _export_image_file(image: str, path: str) -> None:
    """Export ``image`` to ``path``; the podman call shared by all exports."""
    _podman_quick_run(
        "push",
        "--compression-format",
        "zstd:chunked",
        f"containers-storage:{image}",
        f"oci-archive:{path}:{image}",
    )


def export_image(image: str, path: str) -> None:
    """Write ``image`` to ``path`` as an OCI archive with zstd:chunked layers.

    The image's reference is preserved inside the archive so ``load_image``
    can restore the tag.  A missing image is installed first (cache
    before web).
    """
    if not image:
        raise ValueError("Image must be provided")
    if not path:
        raise ValueError("Destination path must be provided")
    ensure_image(image)
    _export_image_file(image, path)


def load_image(path: str) -> str:
    """Load an image from an archive produced by :func:`export_image`.

    Images the archive introduces (or renames) are exported to the
    portable OCI cache in the background, so an uploaded image can be
    reinstalled later without re-uploading it.
    """
    if not path:
        raise ValueError("Archive path must be provided")

    before = _image_names_by_id()
    output = _load_archive(path)
    _schedule_new_or_uncached_exports(before)
    return output


def remove_image(image: str) -> str:
    """Remove a local image by reference (tag or ID).

    If the image still has other tags, only the given reference is removed
    and the underlying image is kept; it is deleted once its last tag goes
    away.  Podman refuses to remove an image in use by a container.
    Cache entries for names that are gone afterwards are deleted too;
    a name that still exists locally keeps its cache entry.
    """
    if not image:
        raise ValueError("Image must be provided")

    candidate_names: list[str] = []
    try:
        for entry in list_images():
            if image in entry["names"] or entry["id"] == image:
                candidate_names = list(entry["names"])
                break
    except Exception:
        logger.debug(
            "Could not resolve names for image %s", image, exc_info=True
        )
    if not candidate_names:
        candidate_names = [image]

    output = _podman_quick_run("rmi", image)
    for name in candidate_names:
        try:
            still_present = _image_exists(name)
        except Exception:
            still_present = False
        if not still_present:
            _delete_cache_for_image(name)
    return output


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
    publish: list[tuple[int, int] | str] | None = None,
    network: str | None = None,
    track: bool = False,
    remove_on_exit: bool = True,
    entrypoint: str | None = None,
    keep_user: bool = False,
    mounts: list[str] | None = None,
    cap_add: list[str] | None = None,
    ulimits: list[str] | None = None,
    group_add: list[str] | None = None,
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
    mounts: raw ``--mount`` specs, appended after ``bindings`` (bind and
        named-volume mounts the dict form cannot express, e.g. read-only).
    cap_add: capabilities to add (``--cap-add`` each).
    ulimits: ``--ulimit`` values like ``nofile=1024:1024``.
    group_add: supplementary groups to add (``--group-add`` each, usually
        numeric GIDs resolved by the caller).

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

    # Install the image before spawning: from the OCI cache if we have
    # it, else from the network.  ``--pull=missing`` below remains as a
    # backstop, but normally finds the image already local.
    ensure_image(image)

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
    for mount in mounts or []:
        cmd += ["--mount", mount]
    for published in publish or []:
        if isinstance(published, str):
            cmd += ["--publish", published]
        else:
            host_port, ctr_port = published
            cmd += ["--publish", f"{host_port}:{ctr_port}"]
    for cap in cap_add or []:
        cmd += ["--cap-add", cap]
    for ulimit in ulimits or []:
        cmd += ["--ulimit", ulimit]
    for group in group_add or []:
        cmd += ["--group-add", str(group)]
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
            except Exception:  # pragma: no-cover - defensive teardown/best-effort path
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
