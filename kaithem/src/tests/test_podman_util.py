# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for podman_util's OCI cache, migration gate, and image lifecycle.

Unit tests mock the podman subprocess seams.  The hello-world-http
test at the bottom is a real integration test (skipped without a
podman binary): it installs the tiny fixture image from
``playwright/resources`` over an ``oci-archive:`` transport (no
network; podman's own registry pulling is assumed to work and is not
exercised), verifies the generated ``registries.conf`` is picked up,
verifies the background cache export, forces a failing migration,
verifies the storage wipe, and verifies reinstall from the surviving
cache and from the archive again after removal.
"""

import json
import os
import shutil
import socket
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from kaithem.src import podman_util

# Captured before any fixture monkeypatching replaces it.
_REAL_SCHEDULE_CACHE_EXPORT = podman_util._schedule_cache_export


class _FakeAlert:
    instances: list["_FakeAlert"] = []

    def __init__(self, name, **kwargs):
        self.name = name
        self.kwargs = kwargs
        self.tripped = False
        self.cleared = False
        _FakeAlert.instances.append(self)

    def trip(self):
        self.tripped = True

    def clear(self):
        self.cleared = True


@pytest.fixture
def sandbox(monkeypatch):
    """Isolated storage + OCI cache under /dev/shm, exports recorded."""
    os.makedirs("/dev/shm/kaithem_tests", exist_ok=True)
    root = Path(tempfile.mkdtemp(dir="/dev/shm/kaithem_tests"))
    scheduled: list[str] = []
    was_setup_done = podman_util._setup_done.is_set()
    podman_util._setup_done.set()
    monkeypatch.setattr(
        podman_util, "OCI_CACHE_DIR", str(root / ".cache" / "oci")
    )
    monkeypatch.setitem(
        podman_util.env_extras,
        "KAITHEM_PODMAN_STORAGE",
        str(root / "podman" / "storage"),
    )
    monkeypatch.setattr(podman_util, "_schedule_cache_export", scheduled.append)
    try:
        yield root, scheduled
    finally:
        if was_setup_done:
            podman_util._setup_done.set()
        else:
            podman_util._setup_done.clear()
        shutil.rmtree(root, ignore_errors=True)


def _touch(path: Path, content: bytes = b"tar") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


# -- Cache naming -------------------------------------------------------


def test_normalize_image_name_expands_shorthand():
    assert (
        podman_util.normalize_image_name("hello-world")
        == "docker.io/library/hello-world:latest"
    )
    assert (
        podman_util.normalize_image_name("alpine:3.19")
        == "docker.io/library/alpine:3.19"
    )
    assert (
        podman_util.normalize_image_name("myuser/app:v1")
        == "docker.io/myuser/app:v1"
    )
    assert (
        podman_util.normalize_image_name("docker.io/library/python:3-slim")
        == "docker.io/library/python:3-slim"
    )
    assert (
        podman_util.normalize_image_name("localhost:5000/foo/bar")
        == "localhost:5000/foo/bar:latest"
    )


def test_oci_cache_path_mirrors_registry_with_arch_leaf(sandbox):
    root, _scheduled = sandbox
    base = root / ".cache" / "oci"
    assert podman_util.oci_cache_path("hello-world", "amd64") == str(
        base / "docker.io/library/hello-world/latest/amd64.tar"
    )
    assert podman_util.oci_cache_path("alpine:3.19", "arm64") == str(
        base / "docker.io/library/alpine/3.19/arm64.tar"
    )
    assert podman_util.oci_cache_path("myhost:5000/foo/bar:v1", "amd64") == str(
        base / "myhost-5000/foo/bar/v1/amd64.tar"
    )
    digest = "sha256:" + "ab" * 32
    assert podman_util.oci_cache_path(f"python@{digest}", "amd64") == str(
        base / f"docker.io/library/python/sha256-{'ab' * 32}/amd64.tar"
    )
    # Default leaf is this host's architecture.
    default = podman_util.oci_cache_path("hello-world")
    assert default.endswith(f"/{podman_util.host_architecture()}.tar")


def test_oci_cache_path_cannot_escape_cache_root(sandbox):
    root, _scheduled = sandbox
    for nasty in ("../evil:latest", "a/../../evil:v1", "a//b:v1"):
        path = Path(podman_util.oci_cache_path(nasty))
        resolved_root = (root / ".cache" / "oci").resolve()
        assert resolved_root in path.resolve().parents
        assert ".." not in path.parts


def test_delete_cache_for_image_removes_all_arches_of_one_tag(sandbox):
    root, _scheduled = sandbox
    latest_amd = _touch(
        Path(podman_util.oci_cache_path("hello-world:latest", "amd64"))
    )
    latest_arm = _touch(
        Path(podman_util.oci_cache_path("hello-world:latest", "arm64"))
    )
    other_tag = _touch(
        Path(podman_util.oci_cache_path("hello-world:v1", "amd64"))
    )
    other_image = _touch(Path(podman_util.oci_cache_path("alpine", "amd64")))

    podman_util._delete_cache_for_image("hello-world:latest")

    assert not latest_amd.exists()
    assert not latest_arm.exists()
    assert other_tag.exists()
    assert other_image.exists()


# -- ensure_image: cache first, then web ---------------------------------


def test_ensure_image_prefers_cache_over_web(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    cache_path = _touch(Path(podman_util.oci_cache_path("hello-world")))
    loads: list[str] = []
    pulls: list[str] = []
    monkeypatch.setattr(podman_util, "_image_exists", lambda image: False)
    monkeypatch.setattr(
        podman_util, "_load_archive", lambda path: loads.append(path) or ""
    )
    monkeypatch.setattr(
        podman_util, "_pull_image", lambda image: pulls.append(image)
    )

    result = podman_util.ensure_image("hello-world")

    assert result == "docker.io/library/hello-world:latest"
    assert loads == [str(cache_path)]
    assert pulls == []


def test_ensure_image_pulls_from_web_without_cache(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    loads: list[str] = []
    pulls: list[str] = []
    monkeypatch.setattr(podman_util, "_image_exists", lambda image: False)
    monkeypatch.setattr(
        podman_util, "_load_archive", lambda path: loads.append(path) or ""
    )
    monkeypatch.setattr(
        podman_util, "_pull_image", lambda image: pulls.append(image)
    )

    podman_util.ensure_image("alpine")

    assert loads == []
    assert pulls == ["docker.io/library/alpine:latest"]


def test_ensure_image_discards_corrupt_cache_and_pulls(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    cache_path = _touch(Path(podman_util.oci_cache_path("hello-world")))
    pulls: list[str] = []

    def failing_load(path):
        raise RuntimeError("corrupt archive")

    monkeypatch.setattr(podman_util, "_image_exists", lambda image: False)
    monkeypatch.setattr(podman_util, "_load_archive", failing_load)
    monkeypatch.setattr(
        podman_util, "_pull_image", lambda image: pulls.append(image)
    )
    monkeypatch.setattr(podman_util, "_alert", lambda *args: None)

    podman_util.ensure_image("hello-world")

    assert not cache_path.exists()
    assert pulls == ["docker.io/library/hello-world:latest"]


def test_ensure_image_noop_when_already_local(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    pulls: list[str] = []
    monkeypatch.setattr(podman_util, "_image_exists", lambda image: True)
    monkeypatch.setattr(
        podman_util, "_pull_image", lambda image: pulls.append(image)
    )

    assert (
        podman_util.ensure_image("alpine") == "docker.io/library/alpine:latest"
    )
    assert pulls == []


# -- Resilient removal ---------------------------------------------------


def test_force_rmtree_removes_read_only_overlay_dirs(sandbox):
    """Podman overlay layers leave dirs read-only; plain rmtree fails."""
    root, _scheduled = sandbox
    diff = root / "storage" / "overlay" / "abc123" / "diff"
    diff.mkdir(parents=True)
    (diff / "hello").write_bytes(b"binary")
    diff.chmod(0o555)

    assert podman_util.force_rmtree(str(root / "storage"))
    assert not (root / "storage").exists()


def test_force_rmtree_is_idempotent(sandbox):
    root, _scheduled = sandbox
    assert podman_util.force_rmtree(str(root / "missing"))
    _touch(root / "plain" / "file")
    assert podman_util.force_rmtree(str(root / "plain"))
    assert not (root / "plain").exists()


# -- Background cache export triggers ------------------------------------


def test_pull_image_schedules_cache_export(sandbox, monkeypatch):
    _root, scheduled = sandbox
    _FakeAlert.instances.clear()
    monkeypatch.setattr(podman_util.alerts, "Alert", _FakeAlert)
    monkeypatch.setattr(podman_util, "_podman_quick_run", lambda *args: "")

    podman_util.pull_image("docker.io/library/alpine:latest")

    assert scheduled == ["docker.io/library/alpine:latest"]


def _restore_real_scheduler(monkeypatch):
    """Undo the sandbox recorder; real scheduler, but no worker thread."""
    monkeypatch.setattr(
        podman_util, "_schedule_cache_export", _REAL_SCHEDULE_CACHE_EXPORT
    )
    monkeypatch.setattr(podman_util, "_cache_worker_started", True)
    podman_util._cache_export_pending.clear()
    podman_util._cache_export_event.clear()


def test_local_ref_for_export_extracts_ref_from_transports():
    ref = "ghcr.io/kljensen/hello-world-http:latest"
    cases = {
        ref: ref,
        f"oci-archive:/workspace/x.tar:{ref}": ref,
        "oci-archive:/workspace/x.tar": None,
        f"docker://{ref}": ref,
        f"containers-storage:{ref}": ref,
        f"containers-storage:oci-archive:/workspace/x.tar:{ref}": ref,
        "localhost:5000/foo/bar:latest": "localhost:5000/foo/bar:latest",
        "oci-archive:rel.tar:docker.io/library/alpine:3.19": (
            "docker.io/library/alpine:3.19"
        ),
    }
    for given, expected in cases.items():
        assert podman_util._local_ref_for_export(given) == expected, given


def test_pull_image_schedules_export_under_installed_ref(sandbox, monkeypatch):
    """Pulling by transport must schedule export of the installed ref.

    Regression: ``podman pull oci-archive:<path>:<ref>`` succeeded but
    scheduled export of the transport string, so the background export
    ran ``containers-storage:oci-archive:...`` and podman rejected it.
    """
    _root, _scheduled = sandbox
    _restore_real_scheduler(monkeypatch)
    _FakeAlert.instances.clear()
    monkeypatch.setattr(podman_util.alerts, "Alert", _FakeAlert)
    monkeypatch.setattr(podman_util, "_podman_quick_run", lambda *args: "")
    monkeypatch.setattr(podman_util, "list_images", list)
    ref = "ghcr.io/kljensen/hello-world-http:latest"
    try:
        podman_util.pull_image(f"oci-archive:/workspace/x.tar:{ref}")
        assert podman_util._cache_export_pending == {ref}
    finally:
        podman_util._cache_export_pending.clear()
        podman_util._cache_export_event.clear()


def test_pull_image_schedules_export_for_ref_less_oci_archive(
    sandbox, monkeypatch
):
    """Ref-less ``oci-archive:<path>``: export under the name it installs."""
    _root, _scheduled = sandbox
    _restore_real_scheduler(monkeypatch)
    _FakeAlert.instances.clear()
    monkeypatch.setattr(podman_util.alerts, "Alert", _FakeAlert)
    monkeypatch.setattr(podman_util, "_podman_quick_run", lambda *args: "")
    ref = "ghcr.io/kljensen/hello-world-http:latest"
    snapshots = iter([[], [{"id": "2", "names": [ref]}]])
    monkeypatch.setattr(podman_util, "list_images", lambda: next(snapshots))
    try:
        podman_util.pull_image("oci-archive:/workspace/x.tar")
        assert podman_util._cache_export_pending == {ref}
    finally:
        podman_util._cache_export_pending.clear()
        podman_util._cache_export_event.clear()


def test_add_image_tag_schedules_export_for_new_tag(sandbox, monkeypatch):
    _root, scheduled = sandbox
    ensured: list[str] = []
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        podman_util, "ensure_image", lambda image: ensured.append(image)
    )
    monkeypatch.setattr(
        podman_util,
        "_podman_quick_run",
        lambda *args: calls.append(args) or "",
    )

    podman_util.add_image_tag("alpine:3.19", "alpine:mytag")

    assert ensured == ["alpine:3.19"]
    assert calls == [("tag", "alpine:3.19", "alpine:mytag")]
    assert scheduled == ["docker.io/library/alpine:mytag"]


def test_load_image_schedules_exports_for_loaded_images(sandbox, monkeypatch):
    _root, scheduled = sandbox
    _touch(Path(podman_util.oci_cache_path("alpine")))
    before = [{"id": "1", "names": ["docker.io/library/alpine:latest"]}]
    after = before + [
        {"id": "2", "names": ["docker.io/library/hello-world:latest"]}
    ]
    snapshots = iter([before, after])
    monkeypatch.setattr(podman_util, "list_images", lambda: next(snapshots))
    monkeypatch.setattr(podman_util, "_load_archive", lambda path: "loaded")

    assert podman_util.load_image("/some/archive.tar") == "loaded"
    assert scheduled == ["docker.io/library/hello-world:latest"]


def test_export_image_to_cache_writes_atomically(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    monkeypatch.setattr(
        podman_util, "image_architecture", lambda image: "arm64"
    )

    def fake_export(image, path):
        Path(path).write_bytes(b"archive-bytes")

    monkeypatch.setattr(podman_util, "_export_image_file", fake_export)
    monkeypatch.setattr(podman_util, "_alert", lambda *args: None)

    podman_util._export_image_to_cache("hello-world")

    destination = Path(podman_util.oci_cache_path("hello-world", "arm64"))
    assert destination.read_bytes() == b"archive-bytes"
    assert not list(destination.parent.glob("*.part-*"))


def test_export_image_to_cache_failure_leaves_no_partial(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    monkeypatch.setattr(
        podman_util, "image_architecture", lambda image: "amd64"
    )

    def failing_export(image, path):
        Path(path).write_bytes(b"partial")
        raise RuntimeError("boom")

    monkeypatch.setattr(podman_util, "_export_image_file", failing_export)
    monkeypatch.setattr(podman_util, "_alert", lambda *args: None)

    podman_util._export_image_to_cache("hello-world")  # must not raise

    destination = Path(podman_util.oci_cache_path("hello-world", "amd64"))
    assert not destination.exists()
    assert not list(destination.parent.glob("*.part-*"))


def test_export_image_file_pushes_local_ref_to_oci_archive(monkeypatch):
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        podman_util,
        "_podman_quick_run",
        lambda *args: calls.append(args) or "",
    )
    ref = "ghcr.io/kljensen/hello-world-http:latest"

    podman_util._export_image_file(ref, "/tmp/x.tar.part")

    assert calls == [
        (
            "push",
            "--compression-format",
            "zstd:chunked",
            f"containers-storage:{ref}",
            f"oci-archive:/tmp/x.tar.part:{ref}",
        )
    ]


def test_schedule_cache_export_dedupes_pending(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    # The fixture replaced the scheduler with a recorder; restore the
    # real one but keep the worker from starting.
    real_schedule = _REAL_SCHEDULE_CACHE_EXPORT
    monkeypatch.setattr(podman_util, "_schedule_cache_export", real_schedule)
    monkeypatch.setattr(podman_util, "_cache_worker_started", True)
    podman_util._cache_export_pending.clear()
    podman_util._cache_export_event.clear()
    try:
        real_schedule("alpine")
        real_schedule("docker.io/library/alpine:latest")
        assert podman_util._cache_export_pending == {
            "docker.io/library/alpine:latest"
        }
    finally:
        podman_util._cache_export_pending.clear()
        podman_util._cache_export_event.clear()


# -- Deletion removes cache -----------------------------------------------


def test_remove_image_deletes_cache_for_removed_name(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    removed_cache = _touch(
        Path(podman_util.oci_cache_path("hello-world:latest", "amd64"))
    )
    other_tag = _touch(
        Path(podman_util.oci_cache_path("hello-world:v1", "amd64"))
    )
    monkeypatch.setattr(
        podman_util,
        "list_images",
        lambda: [
            {
                "id": "abc123",
                "names": ["docker.io/library/hello-world:latest"],
            }
        ],
    )
    monkeypatch.setattr(
        podman_util, "_podman_quick_run", lambda *args: "removed"
    )
    monkeypatch.setattr(podman_util, "_image_exists", lambda image: False)

    output = podman_util.remove_image("docker.io/library/hello-world:latest")

    assert output == "removed"
    assert not removed_cache.exists()
    assert other_tag.exists()


def test_remove_image_keeps_cache_while_other_tag_remains(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    latest_cache = _touch(
        Path(podman_util.oci_cache_path("hello-world:latest", "amd64"))
    )
    v1_cache = _touch(
        Path(podman_util.oci_cache_path("hello-world:v1", "amd64"))
    )
    monkeypatch.setattr(
        podman_util,
        "list_images",
        lambda: [
            {
                "id": "abc123",
                "names": [
                    "docker.io/library/hello-world:latest",
                    "docker.io/library/hello-world:v1",
                ],
            }
        ],
    )
    monkeypatch.setattr(
        podman_util, "_podman_quick_run", lambda *args: "removed"
    )
    monkeypatch.setattr(
        podman_util,
        "_image_exists",
        lambda image: image.endswith(":v1"),
    )

    podman_util.remove_image("docker.io/library/hello-world:latest")

    assert not latest_cache.exists()
    assert v1_cache.exists()


def test_prune_deletes_cache_for_pruned_images(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    hello_cache = _touch(Path(podman_util.oci_cache_path("hello-world")))
    alpine_cache = _touch(Path(podman_util.oci_cache_path("alpine")))
    snapshots = iter(
        [
            [
                {"id": "1", "names": ["docker.io/library/hello-world:latest"]},
                {"id": "2", "names": ["docker.io/library/alpine:latest"]},
            ],
            [{"id": "2", "names": ["docker.io/library/alpine:latest"]}],
        ]
    )
    monkeypatch.setattr(podman_util, "list_images", lambda: next(snapshots))
    monkeypatch.setattr(podman_util, "_podman_quick_run", lambda *args: "ok")

    result = podman_util.prune()

    assert result == {"containers": "ok", "images": "ok"}
    assert not hello_cache.exists()
    assert alpine_cache.exists()


# -- Fingerprint / migration ----------------------------------------------


_OLD_FINGERPRINT = {"podman": "4.0.0", "os": "ubuntu:22.04", "arch": "amd64"}
_NEW_FINGERPRINT = {"podman": "4.9.3", "os": "ubuntu:24.04", "arch": "amd64"}


def _use_fingerprints(monkeypatch, current):
    _FakeAlert.instances.clear()
    monkeypatch.setattr(podman_util.alerts, "Alert", _FakeAlert)
    monkeypatch.setattr(
        podman_util, "_current_fingerprint", lambda: dict(current)
    )
    monkeypatch.setattr(podman_util, "_alert", lambda *args: None)


def test_first_run_records_fingerprint_without_migration(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    _use_fingerprints(monkeypatch, _NEW_FINGERPRINT)
    calls: list[str] = []
    monkeypatch.setattr(
        podman_util,
        "_run_system_migrate",
        lambda: calls.append("migrate") or "",
    )
    monkeypatch.setattr(
        podman_util, "_wipe_storage", lambda: calls.append("wipe")
    )

    assert podman_util._run_setup_check() is False
    assert calls == []
    assert podman_util._read_fingerprint() == _NEW_FINGERPRINT


def test_matching_fingerprint_skips_migration(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    _use_fingerprints(monkeypatch, _NEW_FINGERPRINT)
    podman_util._write_fingerprint(_NEW_FINGERPRINT)
    calls: list[str] = []
    monkeypatch.setattr(
        podman_util,
        "_run_system_migrate",
        lambda: calls.append("migrate") or "",
    )
    monkeypatch.setattr(
        podman_util, "_wipe_storage", lambda: calls.append("wipe")
    )

    assert podman_util._run_setup_check() is False
    assert calls == []


def test_changed_fingerprint_migrates_and_updates(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    _use_fingerprints(monkeypatch, _NEW_FINGERPRINT)
    podman_util._write_fingerprint(_OLD_FINGERPRINT)
    calls: list[str] = []
    monkeypatch.setattr(
        podman_util,
        "_run_system_migrate",
        lambda: calls.append("migrate") or "",
    )
    monkeypatch.setattr(
        podman_util, "_wipe_storage", lambda: calls.append("wipe")
    )

    assert podman_util.run_migration_check(force=True) is True
    assert calls == ["migrate"]
    assert podman_util._read_fingerprint() == _NEW_FINGERPRINT
    assert _FakeAlert.instances[0].tripped
    assert _FakeAlert.instances[0].cleared


def test_failed_migration_wipes_storage(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    _use_fingerprints(monkeypatch, _NEW_FINGERPRINT)
    podman_util._write_fingerprint(_OLD_FINGERPRINT)
    calls: list[str] = []

    def failing_migrate():
        calls.append("migrate")
        raise RuntimeError("migration broke")

    monkeypatch.setattr(podman_util, "_run_system_migrate", failing_migrate)
    monkeypatch.setattr(
        podman_util, "_wipe_storage", lambda: calls.append("wipe")
    )

    assert podman_util.run_migration_check(force=True) is True
    assert calls == ["migrate", "wipe"]
    assert podman_util._read_fingerprint() == _NEW_FINGERPRINT


def test_setup_check_fails_open_without_podman_version(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    _use_fingerprints(monkeypatch, _NEW_FINGERPRINT)
    podman_util._write_fingerprint(_OLD_FINGERPRINT)

    def no_version():
        raise RuntimeError("podman not found")

    monkeypatch.setattr(podman_util, "_current_fingerprint", no_version)
    calls: list[str] = []
    monkeypatch.setattr(
        podman_util, "_wipe_storage", lambda: calls.append("wipe")
    )

    assert podman_util._run_setup_check() is False
    assert calls == []
    # Saved fingerprint untouched: a later process can still compare.
    assert podman_util._read_fingerprint() == _OLD_FINGERPRINT


# -- Stale pause-process self-heal -------------------------------------------

_PAUSE_ERROR = (
    b'level=error msg="invalid internal status, try resetting the pause '
    b'process with \\"/usr/bin/podman system migrate\\": could not find '
    b'any running process: no such process"'
)


class _FakeProcess:
    def __init__(self, returncode, stdout=b"", stderr=b""):
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    def communicate(self):
        return self._stdout, self._stderr


def _fake_run_factory(handler, calls):
    # ``handler(args)`` -> (returncode, stdout, stderr); records every call.
    def fake_run(*args, **kwargs):
        calls.append(args)
        returncode, stdout, stderr = handler(args)
        return _FakeProcess(returncode, stdout, stderr)

    return fake_run


def test_stale_pause_error_migrates_and_retries_once(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    calls: list[tuple] = []
    state = {"pause_broken": True}

    def handler(args):
        if args[:2] == ("system", "migrate"):
            state["pause_broken"] = False
            return 0, b"", b""
        if state["pause_broken"]:
            return 1, b"", _PAUSE_ERROR
        return 0, b"pulled", b""

    monkeypatch.setattr(
        podman_util, "_podman_run", _fake_run_factory(handler, calls)
    )

    result = podman_util._podman_quick_run("pull", "docker.io/oven/bun:1-slim")

    assert result == "pulled"
    assert calls == [
        ("pull", "docker.io/oven/bun:1-slim"),
        ("system", "migrate"),
        ("pull", "docker.io/oven/bun:1-slim"),
    ]


def test_stale_pause_error_raises_without_loop_when_migrate_fails(
    sandbox, monkeypatch
):
    _root, _scheduled = sandbox
    calls: list[tuple] = []

    def handler(args):
        # Everything fails with the pause error, including migrate itself.
        return 1, b"", _PAUSE_ERROR

    monkeypatch.setattr(
        podman_util, "_podman_run", _fake_run_factory(handler, calls)
    )

    with pytest.raises(RuntimeError, match="pause process"):
        podman_util._podman_quick_run("pull", "docker.io/oven/bun:1-slim")

    # No retry of the original command, and migrate ran exactly once
    # (its own pause failure did not recursively trigger another heal).
    assert calls == [
        ("pull", "docker.io/oven/bun:1-slim"),
        ("system", "migrate"),
    ]


def test_stale_pause_error_no_second_heal_when_migrate_does_not_fix(
    sandbox, monkeypatch
):
    _root, _scheduled = sandbox
    calls: list[tuple] = []

    def handler(args):
        if args[:2] == ("system", "migrate"):
            # Migrate "succeeds" but the error persists (hypothetical).
            return 0, b"", b""
        return 1, b"", _PAUSE_ERROR

    monkeypatch.setattr(
        podman_util, "_podman_run", _fake_run_factory(handler, calls)
    )

    with pytest.raises(RuntimeError, match="pause process"):
        podman_util._podman_quick_run("pull", "docker.io/oven/bun:1-slim")

    # Exactly one migrate and one retry — never a second heal cycle.
    assert calls == [
        ("pull", "docker.io/oven/bun:1-slim"),
        ("system", "migrate"),
        ("pull", "docker.io/oven/bun:1-slim"),
    ]


def test_non_pause_error_never_migrates(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    calls: list[tuple] = []

    def handler(args):
        return 1, b"", b"Error: short-name mode is not supported"

    monkeypatch.setattr(
        podman_util, "_podman_run", _fake_run_factory(handler, calls)
    )

    with pytest.raises(RuntimeError, match="short-name"):
        podman_util._podman_quick_run("pull", "bun")

    assert calls == [("pull", "bun")]


def test_system_migrate_failure_never_triggers_heal(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    calls: list[tuple] = []

    def handler(args):
        return 1, b"", _PAUSE_ERROR

    monkeypatch.setattr(
        podman_util, "_podman_run", _fake_run_factory(handler, calls)
    )

    with pytest.raises(RuntimeError, match="pause process"):
        podman_util._podman_quick_run("system", "migrate")

    assert calls == [("system", "migrate")]


def test_concurrent_pause_failures_coalesce_to_one_migrate(
    sandbox, monkeypatch
):
    _root, _scheduled = sandbox
    calls: list[tuple] = []
    calls_lock = threading.Lock()
    migrate_started = threading.Event()
    release_migrate = threading.Event()
    state = {"pause_broken": True}

    def handler(args):
        if args[:2] == ("system", "migrate"):
            migrate_started.set()
            released = release_migrate.wait(timeout=10)
            state["pause_broken"] = False
            return (0, b"", b"") if released else (1, b"", b"migrate stuck")
        if state["pause_broken"]:
            return 1, b"", _PAUSE_ERROR
        return 0, b"ok", b""

    def fake_run(*args, **kwargs):
        with calls_lock:
            calls.append(args)
        returncode, stdout, stderr = handler(args)
        return _FakeProcess(returncode, stdout, stderr)

    monkeypatch.setattr(podman_util, "_podman_run", fake_run)

    results: dict[tuple, object] = {}

    def worker(label):
        try:
            results[label] = podman_util._podman_quick_run("pull", label)
        except Exception as exc:  # noqa: BLE001 - recorded for assertion
            results[label] = exc

    threads = [
        threading.Thread(target=worker, args=(f"img:{i}",), daemon=True)
        for i in range(3)
    ]
    for thread in threads:
        thread.start()
    try:
        assert migrate_started.wait(timeout=5)
        # Give the other workers time to fail and queue on the heal lock.
        time.sleep(0.5)
    finally:
        release_migrate.set()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    assert results == {f"img:{i}": "ok" for i in range(3)}
    assert calls.count(("system", "migrate")) == 1


# -- Storage configuration mismatch heal -------------------------------------

_MISMATCH_ERROR = (
    b'Error: database static dir "" does not match our static dir '
    b'"/home/daniel/.kaithem-podman-storage/libpod": '
    b"database configuration mismatch"
)


def _use_wipe_spy(monkeypatch, calls):
    # ``_wipe_storage`` is the heal; record it in the same call log.
    monkeypatch.setattr(
        podman_util, "_wipe_storage", lambda: calls.append(("wipe",))
    )


def test_storage_mismatch_wipes_and_retries_once(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    calls: list[tuple] = []
    _use_wipe_spy(monkeypatch, calls)
    state = {"mismatched": True}

    def handler(args):
        if state["mismatched"]:
            return 1, b"", _MISMATCH_ERROR
        return 0, b"pulled", b""

    def fake_wipe():
        calls.append(("wipe",))
        state["mismatched"] = False

    monkeypatch.setattr(podman_util, "_wipe_storage", fake_wipe)
    monkeypatch.setattr(
        podman_util, "_podman_run", _fake_run_factory(handler, calls)
    )

    result = podman_util._podman_quick_run("pull", "docker.io/oven/bun:1-slim")

    assert result == "pulled"
    # Wipe (not migrate — migrate would hit the same mismatch), then retry.
    assert calls == [
        ("pull", "docker.io/oven/bun:1-slim"),
        ("wipe",),
        ("pull", "docker.io/oven/bun:1-slim"),
    ]


def test_storage_mismatch_raises_without_retry_when_wipe_fails(
    sandbox, monkeypatch
):
    _root, _scheduled = sandbox
    calls: list[tuple] = []

    def failing_wipe():
        calls.append(("wipe",))
        raise RuntimeError("could not wipe storage")

    monkeypatch.setattr(podman_util, "_wipe_storage", failing_wipe)

    def handler(args):
        return 1, b"", _MISMATCH_ERROR

    monkeypatch.setattr(
        podman_util, "_podman_run", _fake_run_factory(handler, calls)
    )

    with pytest.raises(RuntimeError, match="configuration mismatch"):
        podman_util._podman_quick_run("pull", "docker.io/oven/bun:1-slim")

    # Original error surfaces; no retry after a failed wipe.
    assert calls == [("pull", "docker.io/oven/bun:1-slim"), ("wipe",)]


def test_storage_mismatch_no_second_wipe_when_retry_still_mismatches(
    sandbox, monkeypatch
):
    _root, _scheduled = sandbox
    calls: list[tuple] = []
    _use_wipe_spy(monkeypatch, calls)

    def handler(args):
        return 1, b"", _MISMATCH_ERROR

    monkeypatch.setattr(
        podman_util, "_podman_run", _fake_run_factory(handler, calls)
    )

    with pytest.raises(RuntimeError, match="configuration mismatch"):
        podman_util._podman_quick_run("pull", "docker.io/oven/bun:1-slim")

    # Exactly one wipe and one retry — never a second heal cycle.
    assert calls == [
        ("pull", "docker.io/oven/bun:1-slim"),
        ("wipe",),
        ("pull", "docker.io/oven/bun:1-slim"),
    ]


def test_concurrent_mismatches_coalesce_to_one_wipe(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    calls: list[tuple] = []
    calls_lock = threading.Lock()
    wipe_started = threading.Event()
    release_wipe = threading.Event()
    state = {"mismatched": True}

    def handler(args):
        if state["mismatched"]:
            return 1, b"", _MISMATCH_ERROR
        return 0, b"ok", b""

    def fake_wipe():
        with calls_lock:
            calls.append(("wipe",))
        wipe_started.set()
        released = release_wipe.wait(timeout=10)
        state["mismatched"] = False
        if not released:
            raise RuntimeError("wipe stuck")

    monkeypatch.setattr(podman_util, "_wipe_storage", fake_wipe)

    def fake_run(*args, **kwargs):
        with calls_lock:
            calls.append(args)
        returncode, stdout, stderr = handler(args)
        return _FakeProcess(returncode, stdout, stderr)

    monkeypatch.setattr(podman_util, "_podman_run", fake_run)

    results: dict[str, object] = {}

    def worker(label):
        try:
            results[label] = podman_util._podman_quick_run("pull", label)
        except Exception as exc:  # noqa: BLE001 - recorded for assertion
            results[label] = exc

    threads = [
        threading.Thread(target=worker, args=(f"img:{i}",), daemon=True)
        for i in range(3)
    ]
    for thread in threads:
        thread.start()
    try:
        assert wipe_started.wait(timeout=5)
        # Give the other workers time to fail and queue on the heal lock.
        time.sleep(0.5)
    finally:
        release_wipe.set()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    assert results == {f"img:{i}": "ok" for i in range(3)}
    assert calls.count(("wipe",)) == 1


# -- Gate -------------------------------------------------------------------


def test_gate_blocks_caller_until_setup_completes(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    entered = threading.Event()
    release = threading.Event()
    outcome: dict[str, bool] = {}

    def fake_check():
        entered.set()
        release.wait(timeout=10)
        return False

    monkeypatch.setattr(podman_util, "_run_setup_check", fake_check)
    podman_util._setup_done.clear()

    def caller():
        podman_util._wait_ready()
        outcome["done"] = True

    thread = threading.Thread(target=caller, daemon=True)
    thread.start()
    try:
        assert entered.wait(timeout=5)
        thread.join(timeout=0.3)
        assert thread.is_alive()
        assert "done" not in outcome
    finally:
        release.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert outcome["done"]
    assert podman_util._setup_done.is_set()


def test_setup_thread_bypasses_its_own_gate(sandbox, monkeypatch):
    _root, _scheduled = sandbox

    def fake_check():
        # The check's own podman calls re-enter _wait_ready via
        # _podman_env; that must return instead of deadlocking.
        podman_util._wait_ready()
        return False

    monkeypatch.setattr(podman_util, "_run_setup_check", fake_check)
    podman_util._setup_done.clear()

    outcome: dict[str, bool] = {}

    def run():
        podman_util._wait_ready()
        outcome["done"] = True

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert outcome["done"]


# -- run_container wiring ------------------------------------------------------


def test_run_container_ensures_image_before_spawn(sandbox, monkeypatch):
    _root, _scheduled = sandbox
    ensured: list[str] = []
    captured: dict[str, list[str]] = {}

    class _FakePopen:
        returncode = 0

        def poll(self):
            return 0

        def communicate(self, input=None, timeout=None):
            return (b"", b"")

    def fake_popen(cmd, **_kwargs):
        captured["cmd"] = list(cmd)
        return _FakePopen()

    monkeypatch.setattr(
        podman_util, "ensure_image", lambda image: ensured.append(image)
    )
    monkeypatch.setattr(podman_util.subprocess, "Popen", fake_popen)

    podman_util.run_container("alpine", "demo-ensure", detach=True)

    assert ensured == ["alpine:latest"]
    assert captured["cmd"][-1] == "alpine:latest"


# -- Integration: migration, wipe, reinstall -----------------------------------


# Fixture image for the integration test: the same tiny archive the
# Playwright podman-manager test pulls by transport.
_HELLO_HTTP_REF = "ghcr.io/kljensen/hello-world-http:latest"
_HELLO_HTTP_TAR = (
    Path(__file__).resolve().parents[3]
    / "playwright"
    / "resources"
    / "ghcr.io-kljensen-hello-world-http-latest-amd64.tar"
)


@pytest.mark.skipif(
    shutil.which("podman") is None, reason="podman binary not installed"
)
def test_podman_migration_wipe_and_reinstall_hello_world_http(monkeypatch):
    """Real podman, no network: archive pull -> cache export -> wipe.

    The fixture image comes from the tracked OCI archive in
    ``playwright/resources``, installed over an ``oci-archive:``
    transport.  Podman's own registry pulling is assumed to work and
    is not exercised; instead the generated ``registries.conf`` is
    sanity-checked through ``podman info``.  The migration is forced
    to fail so the wipe path runs; reinstall must then come from the
    surviving cache, and after an explicit removal (which deletes the
    cache entry) from the archive again -- with the background export
    re-populating the cache under the image reference, not under the
    transport string.
    """
    if podman_util.host_architecture() != "amd64":
        pytest.skip("fixture OCI archive is amd64-only")
    assert _HELLO_HTTP_TAR.is_file(), (
        f"missing fixture archive: {_HELLO_HTTP_TAR}"
    )
    os.makedirs("/dev/shm/kaithem_tests", exist_ok=True)
    root = Path(tempfile.mkdtemp(dir="/dev/shm/kaithem_tests"))
    storage = root / "storage"
    cache_root = root / ".cache" / "oci"
    old_storage = podman_util.env_extras["KAITHEM_PODMAN_STORAGE"]

    conf_dir = root / "conf"
    monkeypatch.setattr(podman_util, "OCI_CACHE_DIR", str(cache_root))
    monkeypatch.setattr(podman_util, "CONF_DIR", str(conf_dir))
    monkeypatch.setattr(
        podman_util, "_STORAGE_CONF", str(conf_dir / "storage.conf")
    )
    monkeypatch.setattr(
        podman_util, "_CONTAINERS_CONF", str(conf_dir / "containers.conf")
    )
    monkeypatch.setattr(
        podman_util, "_REGISTRIES_CONF", str(conf_dir / "registries.conf")
    )
    monkeypatch.setattr(podman_util, "IMAGE_TMP_DIR", str(root / "tmp"))
    monkeypatch.setattr(
        podman_util, "XDG_CONFIG_HOME", str(conf_dir / "xdg-config")
    )
    env_extras = podman_util.env_extras
    for key, leaf in (
        ("CONTAINERS_STORAGE_CONF", "storage.conf"),
        ("CONTAINERS_CONF", "containers.conf"),
        ("CONTAINERS_REGISTRIES_CONF", "registries.conf"),
    ):
        monkeypatch.setitem(env_extras, key, str(conf_dir / leaf))
    monkeypatch.setitem(
        env_extras, "XDG_CONFIG_HOME", str(conf_dir / "xdg-config")
    )
    monkeypatch.setattr(podman_util.alerts, "Alert", _FakeAlert)
    was_setup_done = podman_util._setup_done.is_set()
    podman_util._setup_done.set()

    def run_hello() -> None:
        """Start the fixture image; it must answer HTTP 'hello world'."""
        # Host networking: the container shares this process's loopback,
        # so no port-forwarding machinery is involved.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        name = "podman-it-hello-http"
        try:
            podman_util.run_container(
                _HELLO_HTTP_REF,
                name,
                env={"HOST": "0.0.0.0", "PORT": str(port)},
                network="host",
                detach=True,
                track=True,
            )
            deadline = time.time() + 30
            status = 0
            body = b""
            last_error: Exception | None = None
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/", timeout=3
                    ) as resp:
                        status = resp.status
                        body = resp.read()
                    break
                except Exception as ex:  # container still starting
                    last_error = ex
                    time.sleep(0.25)
            else:
                raise AssertionError(
                    f"hello-world-http never answered: {last_error}"
                )
            assert status == 200
            assert body == b"hello world"
        finally:
            podman_util.remove_container(name)

    def wait_for_cache(timeout: float = 60.0) -> Path:
        cache_path = Path(podman_util.oci_cache_path(_HELLO_HTTP_REF))
        deadline = time.time() + timeout
        while time.time() < deadline:
            if cache_path.is_file() and cache_path.stat().st_size > 0:
                return cache_path
            time.sleep(0.25)
        raise AssertionError(f"cache tar never appeared at {cache_path}")

    try:
        podman_util.set_storage(str(storage))

        # 0. The generated registries.conf must reach podman: its
        #    unqualified search registries are what let short image
        #    names resolve.  (Podman's own pulling is not exercised.)
        registries = (
            json.loads(
                podman_util._podman_quick_run(
                    "info", "--format", "{{json .Registries}}"
                )
            )
            or {}
        )
        search = registries.get("search") or registries.get("Search") or []
        assert "docker.io" in search, registries
        assert "ghcr.io" in search, registries

        # Clean slate: no local image and no cache entry.
        if podman_util._image_exists(_HELLO_HTTP_REF):
            podman_util.remove_image(_HELLO_HTTP_REF)
        podman_util._delete_cache_for_image(_HELLO_HTTP_REF)
        assert not podman_util._image_exists(_HELLO_HTTP_REF)
        assert not Path(podman_util.oci_cache_path(_HELLO_HTTP_REF)).exists()

        # 1. Install from the local archive over an oci-archive
        #    transport; the background export must populate the cache
        #    under the reference, not under the transport string.
        podman_util.pull_image(
            f"oci-archive:{_HELLO_HTTP_TAR}:{_HELLO_HTTP_REF}"
        )
        assert podman_util._image_exists(_HELLO_HTTP_REF)
        run_hello()
        cache_path = wait_for_cache()

        # 2. Simulate an OS/podman change with a failing migration:
        #    storage is wiped, the portable cache survives.
        podman_util._write_fingerprint(
            {"podman": "0.0.0-old", "os": "oldos:0", "arch": "none"}
        )

        def failing_migrate():
            raise RuntimeError("simulated migration failure")

        monkeypatch.setattr(podman_util, "_run_system_migrate", failing_migrate)
        monkeypatch.setattr(podman_util, "_alert", lambda *args: None)
        assert podman_util.run_migration_check(force=True) is True

        assert not podman_util._image_exists(_HELLO_HTTP_REF)
        assert cache_path.is_file()
        assert podman_util._read_fingerprint() == (
            podman_util._current_fingerprint()
        )

        # 3. Reinstall must come from the cache, not the network.
        with monkeypatch.context() as isolated:
            isolated.setattr(
                podman_util,
                "_pull_image",
                lambda image: (_ for _ in ()).throw(
                    AssertionError("network pull used despite cache hit")
                ),
            )
            podman_util.ensure_image(_HELLO_HTTP_REF)
        run_hello()

        # 4. Removing the image deletes the cache entry; reinstall
        #    from the archive again and re-populate the cache.
        podman_util.remove_image(_HELLO_HTTP_REF)
        assert not cache_path.exists()
        podman_util.pull_image(
            f"oci-archive:{_HELLO_HTTP_TAR}:{_HELLO_HTTP_REF}"
        )
        run_hello()
        cache_path = wait_for_cache()
    finally:
        if was_setup_done:
            podman_util._setup_done.set()
        else:
            podman_util._setup_done.clear()
        # Let podman tear down its own storage while the sandbox conf and
        # storage paths are still active (handles containers/images and
        # overlay dirs we cannot unlink ourselves), then clear whatever
        # remains.  Leftovers would otherwise break the next test run's
        # vardir cleanup with a PermissionError.
        try:
            podman_util._podman_quick_run("system", "reset", "--force")
        except Exception:
            pass
        podman_util.set_storage(old_storage)
        podman_util.force_rmtree(str(root))
