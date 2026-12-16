# SPDX-License-Identifier: GPL-3.0-or-later
"""API for fetching and caching
immutable web resources (AI models, fonts, etc.).

Resources are downloaded once and shared across modules via hard links,
with automatic fallback to copies on cross-device boundaries.

Usage::

    from kaithem.api import web_resources

    # By URL
    path = await web_resources.get_web_resource(
        "https://example.com/font.ttf", cache_refresh=86400
    )

    # Named resource for a specific module
    path = await web_resources.get_web_resource(
        "https://example.com/model.bin",
        name="models/my-model.bin",
        module="my-module"
    )

    # Unpack an archive (zip or tar.bz2)
    path = await web_resources.get_web_resource(
        "https://example.com/model.tar.bz2",
        name="sherpa-onnx-models/model",
        unzip=True,
        module="stt"
    )
"""

from __future__ import annotations

import asyncio
import datetime
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tarfile
import tempfile
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Literal, override
from urllib.parse import unquote, urlparse

import httpx

from kaithem.src import directories, modules_state
from kaithem.src.messagebus import post_message as notify

logger = logging.getLogger(__name__)

#: Marker written at the root of a fully extracted resource tree.
COMPLETE_MARKER = ".web_resource_complete"
MANIFEST_VERSION = 1

#: Maximum number of concurrent downloads.
MAX_CONCURRENT_DOWNLOADS = 3
_DOWNLOAD_WAIT_SECONDS = 300.0
_SLOT_POLL_SECONDS = 0.05
_SLOT_WAIT_ATTEMPTS = int(_DOWNLOAD_WAIT_SECONDS / _SLOT_POLL_SECONDS)

_LINK_FALLBACK_ERRNOS = {
    errno.EXDEV,
    errno.EPERM,
    errno.EOPNOTSUPP,
    errno.EMLINK,
    errno.ENOSYS,
}

#: Per-URL locks prevent two loops or threads from downloading the same URL.
_download_locks: dict[str, threading.Lock] = {}
_global_lock = threading.Lock()

#: Semaphore limiting total concurrent downloads.
_download_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT_DOWNLOADS)


@dataclass(frozen=True)
class _DownloadResult:
    path: str
    size: int
    archive_type: str | None
    final_url: str


@dataclass(frozen=True)
class _DownloadSlot:
    url: str
    lock: threading.Lock


@dataclass(frozen=True)
class _ArchiveMatch:
    target: str
    root: str
    marker: str


@dataclass(frozen=True)
class FetchedResource:
    """Result of a URL-type fetch, ready to install."""

    path: str
    is_tree: bool
    archive_type: str | None = None
    content_root: str | None = None


class WebResourceUrlType:
    """Backend for one family of web resource URL schemes."""

    schemes: tuple[str, ...] = ()

    def global_cache_root(self, url: str) -> str:
        """Absolute root directory of the per-scheme global cache."""
        raise NotImplementedError

    def global_relative_path(self, url: str) -> str:
        """Path of the resource relative to the global cache root."""
        raise NotImplementedError

    def module_relative_path(self, url: str) -> str:
        """Path of the resource relative to a module's file data root."""
        raise NotImplementedError

    def cache_folder_name(self, url: str) -> str:
        """Name of the staging cache folder used for fetches."""
        return (
            _safe_part(os.path.basename(self.global_relative_path(url)))
            or "resource"
        )

    def is_tree_resource(self, url: str, unzip: bool) -> bool:
        """Whether this URL yields a directory tree rather than a file."""
        return unzip

    def result_path(self, installed_root: str, url: str) -> str:
        """Map the installed tree root to the path returned to the caller."""
        return installed_root

    async def fetch(
        self,
        url: str,
        cache_folder_name: str,
        staging_dir: str,
        unzip: bool = False,
    ) -> FetchedResource:
        """Fetch into ``staging_dir/cache_folder_name``."""
        raise NotImplementedError

    async def needs_refresh(
        self, path: str, url: str, cache_refresh: float | None
    ) -> bool:
        """Return True when an existing cached copy should be replaced."""
        return False


_url_types: dict[str, WebResourceUrlType] = {}


def register_url_type(url_type: WebResourceUrlType) -> None:
    """Register a URL-type backend for all of its schemes."""
    for scheme in url_type.schemes:
        _url_types[scheme.lower()] = url_type


def _get_url_type(url: str) -> WebResourceUrlType | None:
    return _url_types.get(urlparse(url).scheme.lower())


def _safe_part(text: str) -> str:
    """Return one safe path component derived from untrusted text."""
    text = unquote(text).strip()
    text = text.replace(chr(92), "/")
    text = text.split("/")[-1]
    if text in ("", ".", ".."):
        return ""

    safe_chars: list[str] = []
    for char in text:
        if char.isascii() and (char.isalnum() or char in "._-"):
            safe_chars.append(char)
        else:
            safe_chars.append("_")

    result = "".join(safe_chars).strip(".")
    return result or "resource"


def _validate_relative_name(name: str) -> str:
    """Validate and normalize a resource name used as a relative path."""
    original = name.strip().replace(chr(92), "/")
    path = PurePosixPath(original)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("Invalid resource name")

    parts = [_safe_part(part) for part in path.parts if part not in ("/", "")]
    parts = [part for part in parts if part]
    if not parts:
        raise ValueError("Invalid resource name")
    return str(PurePosixPath(*parts))


def _derive_name_from_url(url: str) -> str:
    """Derive a stable relative path name from a URL."""
    parsed = urlparse(url)
    host = _safe_part(parsed.hostname or "unknown")
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port:
        host = _safe_part(f"{host}-{port}")

    path_text = parsed.path.rstrip("/")
    path = PurePosixPath(path_text)
    parts = [_safe_part(part) for part in path.parts if part not in ("",)]
    parts = [part for part in parts if part]

    if not parsed.path or parsed.path.endswith("/"):
        filename = "index.html"
    elif parts:
        filename = parts.pop()
    else:
        filename = "index.html"

    if parsed.query:
        digest = hashlib.sha256(parsed.query.encode("utf-8")).hexdigest()[:8]
        stem, extension = os.path.splitext(filename)
        filename = f"{stem}-{digest}{extension}"

    return str(PurePosixPath(host, *parts, filename))


def _resolve_target_list(
    name: str,
    module: str | None,
    global_name: str | None,
    absolute_path: str | None,
    *,
    module_relative_name: str | None = None,
    global_relative_name: str | None = None,
    global_cache_root: str | None = None,
) -> tuple[list[str], str]:
    """Return ordered unique target paths and the global target path."""
    if module_relative_name is not None:
        safe_module_name = _validate_relative_name(module_relative_name)
    else:
        safe_module_name = _validate_relative_name(name)
    targets: list[str] = []

    if module:
        clean_module = module.strip()
        if not clean_module:
            raise ValueError("Invalid module name")
        targets.append(
            modules_state.filename_for_file_resource(
                clean_module, safe_module_name
            )
        )

    if global_relative_name is not None:
        safe_global = _validate_relative_name(global_relative_name)
    elif global_name:
        safe_global = _validate_relative_name(global_name)
    else:
        safe_global = _validate_relative_name(name)

    cache_root = global_cache_root or os.path.join(
        directories.vardir, ".cache", "web-resources"
    )
    global_target = os.path.abspath(os.path.join(cache_root, safe_global))
    targets.append(global_target)

    if absolute_path:
        targets.append(os.path.abspath(absolute_path))

    unique_targets: list[str] = []
    seen: set[str] = set()
    for target in targets:
        normalized = os.path.abspath(target)
        if normalized not in seen:
            seen.add(normalized)
            unique_targets.append(normalized)
    return unique_targets, global_target


def _resolve_target(
    name: str,
    module: str | None,
    global_name: str | None,
    absolute_path: str | None,
) -> list[str]:
    """Return ordered, unique paths where the resource should live."""
    return _resolve_target_list(
        name,
        module,
        global_name,
        absolute_path,
    )[0]


def _marker_path(target: str) -> str:
    return os.path.join(target, COMPLETE_MARKER)


def _read_manifest(marker_path: str) -> dict[str, Any] | None:
    try:
        file_descriptor = os.open(marker_path, os.O_RDONLY)
        with os.fdopen(file_descriptor, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _write_manifest(
    target_dir: str,
    url: str,
    name: str,
    root: str,
    archive_type: str,
) -> None:
    root_value = os.path.relpath(root, target_dir)
    if root_value == ".":
        root_value = ""
    _safe_relative_path(root_value or ".")

    payload: dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "url": url,
        "name": name,
        "root": root_value,
        "archive_type": archive_type,
    }
    marker = _marker_path(target_dir)
    file_descriptor = os.open(
        marker,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        0o644,
    )
    with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
        json.dump(
            payload,
            handle,
            sort_keys=True,
            separators=(",", ":"),
        )
        handle.flush()
        os.fsync(handle.fileno())


def _safe_relative_path(raw: str) -> PurePosixPath:
    normalized = str(raw or ".").replace(chr(92), "/")
    path = PurePosixPath(normalized)
    if path.is_absolute() or ".." in path.parts:
        raise RuntimeError("Invalid web resource manifest root")

    parts: list[str] = []
    for part in path.parts:
        if part in ("/", "", "."):
            continue
        if part == COMPLETE_MARKER:
            raise RuntimeError("Invalid web resource manifest root")
        parts.append(part)
    return PurePosixPath(*parts)


def _complete_archive_root(
    target: str,
    expected_url: str | None,
    name: str,
) -> str | None:
    marker = _marker_path(target)
    if not os.path.isfile(marker):
        return None

    data = _read_manifest(marker)
    if data is None:
        return None
    if data.get("version") != MANIFEST_VERSION:
        return None
    if data.get("name") != name:
        return None
    if expected_url is not None and data.get("url") != expected_url:
        return None

    try:
        relative = _safe_relative_path(str(data.get("root") or "."))
        root = os.path.abspath(os.path.join(target, *relative.parts))
        base = os.path.abspath(target)
        if os.path.commonpath([base, root]) != base:
            return None
    except (RuntimeError, ValueError):
        return None

    if not os.path.isdir(root):
        return None
    return root


def _module_filedata_root(module: str) -> str:
    return os.path.dirname(
        modules_state.filename_for_file_resource(module, "probe")
    )


def _prune_walk_dirs(root: str, dirs: list[str]) -> None:
    dirs[:] = [
        directory
        for directory in dirs
        if ".old-" not in directory
        and not directory.startswith(".web_resource_")
        and not os.path.islink(os.path.join(root, directory))
    ]


def _search_all_modules_file(
    name: str,
    module_name: str | None = None,
) -> str | None:
    """Search active module file data for a cached resource file."""
    safe_name = _validate_relative_name(name)
    if module_name is not None:
        safe_module_name = _validate_relative_name(module_name)
    else:
        safe_module_name = safe_name
    basename = os.path.basename(safe_name)
    allow_basename_search = safe_module_name == safe_name

    for module in list(modules_state.ActiveModules):
        direct = modules_state.filename_for_file_resource(
            module, safe_module_name
        )
        if os.path.isfile(direct):
            return os.path.abspath(direct)

        if not allow_basename_search:
            continue
        folder = _module_filedata_root(module)
        if not os.path.isdir(folder):
            continue
        for root, dirs, files in os.walk(folder):
            _prune_walk_dirs(root, dirs)
            if basename in files:
                candidate = os.path.join(root, basename)
                if os.path.isfile(candidate):
                    return os.path.abspath(candidate)
    return None


def _archive_match_from_manifest(
    target: str,
    marker: str,
    expected_url: str | None,
    name: str,
) -> _ArchiveMatch | None:
    data = _read_manifest(marker)
    if data is None:
        return None
    if data.get("version") != MANIFEST_VERSION:
        return None
    if data.get("name") != name:
        return None
    if expected_url is not None and data.get("url") != expected_url:
        return None

    try:
        relative = _safe_relative_path(str(data.get("root") or "."))
        root = os.path.abspath(os.path.join(target, *relative.parts))
        base = os.path.abspath(target)
        if os.path.commonpath([base, root]) != base:
            return None
    except (RuntimeError, ValueError):
        return None
    if not os.path.isdir(root):
        return None
    return _ArchiveMatch(target=target, root=root, marker=marker)


def _find_complete_target(
    targets: list[str],
    expected_url: str | None,
    name: str,
) -> _ArchiveMatch | None:
    for target in targets:
        marker = _marker_path(target)
        if not os.path.isfile(marker):
            continue
        match = _archive_match_from_manifest(target, marker, expected_url, name)
        if match is not None:
            return match
    return None


def _search_all_modules_tree(
    expected_url: str | None,
    name: str,
) -> _ArchiveMatch | None:
    """Search module file data for a complete extracted tree."""
    for module in list(modules_state.ActiveModules):
        folder = _module_filedata_root(module)
        if not os.path.isdir(folder):
            continue
        for root, dirs, files in os.walk(folder):
            _prune_walk_dirs(root, dirs)
            if COMPLETE_MARKER not in files:
                continue
            marker = os.path.join(root, COMPLETE_MARKER)
            match = _archive_match_from_manifest(
                root, marker, expected_url, name
            )
            if match is not None:
                return match
    return None


def _format_http_date(timestamp: float) -> str:
    moment = datetime.datetime.fromtimestamp(timestamp, tz=datetime.UTC)
    return moment.strftime("%a, %d %b %Y %H:%M:%S GMT")


def _is_fresh(path: str, cache_refresh: float | None) -> bool:
    if cache_refresh is None:
        return True
    age = max(0.0, time.time() - os.path.getmtime(path))
    return age <= max(0.0, cache_refresh)


def _touch_tree(path: str, timestamp: float) -> None:
    if os.path.isfile(path):
        os.utime(path, (timestamp, timestamp))
        return

    for root, dirs, files in os.walk(path):
        for name in dirs:
            os.utime(
                os.path.join(root, name),
                (timestamp, timestamp),
            )
        for name in files:
            os.utime(
                os.path.join(root, name),
                (timestamp, timestamp),
            )
    os.utime(path, (timestamp, timestamp))


def _touch_resource(path: str, timestamp: float) -> None:
    if os.path.basename(path) == COMPLETE_MARKER:
        _touch_tree(os.path.dirname(path), timestamp)
    os.utime(path, (timestamp, timestamp))


async def _needs_full_refresh(
    path: str,
    url: str,
    cache_refresh: float | None,
) -> bool:
    """Return True when a conditional GET indicates changed content."""
    if cache_refresh is None:
        return False

    modified_since = _format_http_date(os.path.getmtime(path))
    headers = {"If-Modified-Since": modified_since}
    try:
        async with httpx.AsyncClient(
            timeout=30,
            follow_redirects=True,
            trust_env=False,
        ) as client:
            response = await client.get(url, headers=headers)

        if response.status_code == 304:
            await asyncio.to_thread(_touch_resource, path, time.time())
            return False
        if response.status_code == 200:
            return True
        response.raise_for_status()
    except Exception as error:
        logger.debug("Conditional GET failed for %s: %s", url, error)
        await asyncio.to_thread(_touch_resource, path, time.time())
        return False
    return False


def _archive_type_from_name(text: str) -> str | None:
    clean = text.strip().lower()
    if "://" in clean:
        clean = urlparse(clean).path
    clean = unquote(clean.split("?", 1)[0].split("#", 1)[0])
    if clean.endswith(".zip"):
        return "zip"
    if clean.endswith((".tar.bz2", ".tbz2")):
        return "tar.bz2"
    if clean.endswith((".tar.gz", ".tgz")):
        return "tar.gz"
    return None


def _content_type_archive_type(value: str) -> str | None:
    content_type = value.split(";", 1)[0].strip().lower()
    if content_type in (
        "application/zip",
        "application/x-zip-compressed",
    ):
        return "zip"
    if "gzip" in content_type or content_type in ("application/x-tar+gzip",):
        return "tar.gz"
    if "bzip2" in content_type or "x-bzip" in content_type:
        return "tar.bz2"
    return None


def _content_disposition_filename(header: str) -> str | None:
    filename = ""
    for part in header.split(";"):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip().lower()
        value = value.strip().strip(chr(34))
        if key == "filename*":
            marker = chr(39) * 2
            if marker in value:
                value = value.split(marker, 1)[1]
            return unquote(value) or None
        if key == "filename" and not filename:
            filename = unquote(value)
    return filename or None


def _archive_type_from_response(
    response: httpx.Response,
) -> str | None:
    candidates = [str(response.url)]
    disposition = _content_disposition_filename(
        response.headers.get("content-disposition", "")
    )
    if disposition:
        candidates.append(disposition)
    for candidate in candidates:
        archive_type = _archive_type_from_name(candidate)
        if archive_type:
            return archive_type
    return _content_type_archive_type(response.headers.get("content-type", ""))


async def _download_to_temp(
    web_url: str,
    staging_dir: str,
) -> _DownloadResult:
    file_descriptor, temporary_path = tempfile.mkstemp(
        dir=staging_dir,
        prefix="resource_",
        suffix=".download",
    )
    used_descriptor = False
    try:
        async with httpx.AsyncClient(
            timeout=300,
            follow_redirects=True,
            trust_env=False,
        ) as client:
            async with client.stream("GET", web_url) as response:
                response.raise_for_status()
                archive_type = _archive_type_from_response(response)
                with os.fdopen(file_descriptor, "wb") as handle:
                    used_descriptor = True
                    total = 0
                    async for chunk in response.aiter_bytes(chunk_size=8192):
                        handle.write(chunk)
                        total += len(chunk)
                    handle.flush()
                    os.fsync(handle.fileno())

        timestamp = time.time()
        os.utime(temporary_path, (timestamp, timestamp))
        logger.info(
            "Downloaded %s to %s (%s bytes)",
            str(web_url),
            temporary_path,
            total,
        )
        return _DownloadResult(
            path=temporary_path,
            size=total,
            archive_type=archive_type,
            final_url=str(response.url),
        )
    except BaseException:
        if not used_descriptor:
            os.close(file_descriptor)
        if os.path.lexists(temporary_path):
            os.unlink(temporary_path)
        raise


def _copy_regular_file(source: str, destination: str) -> None:
    try:
        os.link(source, destination)
    except OSError as error:
        if error.errno not in _LINK_FALLBACK_ERRNOS:
            raise
        shutil.copy2(source, destination)


def _install_file(source: str, target: str) -> None:
    parent = os.path.dirname(target) or "."
    os.makedirs(parent, exist_ok=True)
    if os.path.isdir(target):
        raise RuntimeError("Cannot replace a directory with a file resource")

    basename = os.path.basename(target) or "resource"
    temporary = os.path.join(
        parent,
        f".{basename}.{uuid.uuid4().hex}.tmp",
    )
    try:
        _copy_regular_file(source, temporary)
        os.replace(temporary, target)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def _install_existing_file_to_first_target(
    source: str,
    targets: list[str],
) -> None:
    for target in targets:
        if os.path.abspath(target) == os.path.abspath(source):
            return
        _install_file(source, target)
        return


def _copy_tree(source: str, destination: str) -> None:
    if os.path.lexists(destination):
        raise RuntimeError("Web resource staging tree already exists")
    os.makedirs(destination)

    with os.scandir(source) as entries:
        for entry in entries:
            if entry.is_symlink():
                raise RuntimeError("Unsafe symlink in web resource")
            target = os.path.join(destination, entry.name)
            if entry.is_dir(follow_symlinks=False):
                _copy_tree(entry.path, target)
            elif entry.is_file(follow_symlinks=False):
                _copy_regular_file(entry.path, target)
            else:
                raise RuntimeError(
                    "Unsafe file type in web resource extraction"
                )
    shutil.copystat(source, destination)


def _install_tree(source: str, target: str) -> None:
    target = os.path.abspath(target)
    parent = os.path.dirname(target)
    basename = os.path.basename(target) or "resource"
    os.makedirs(parent, exist_ok=True)

    staged = os.path.join(
        parent,
        f".{basename}.{uuid.uuid4().hex}.stage",
    )
    backup = f"{target}.old-{uuid.uuid4().hex}"
    backed_up = False
    try:
        _copy_tree(source, staged)
        if os.path.lexists(target):
            os.replace(target, backup)
            backed_up = True
        os.replace(staged, target)
    except Exception:
        if backed_up and not os.path.lexists(target):
            os.replace(backup, target)
            backed_up = False
        raise
    finally:
        if os.path.lexists(staged):
            shutil.rmtree(staged, ignore_errors=True)

    if backed_up:
        logger.info("Previous web resource tree saved at %s", backup)


def _install_existing_tree_to_first_target(
    source_target: str,
    targets: list[str],
) -> None:
    for target in targets:
        if os.path.abspath(target) == os.path.abspath(source_target):
            return
        _install_tree(source_target, target)
        return


def _install_file_to_targets(source: str, targets: list[str]) -> None:
    for target in targets:
        _install_existing_file_to_first_target(source, [target])


def _install_tree_to_targets(source_target: str, targets: list[str]) -> None:
    for target in targets:
        _install_existing_tree_to_first_target(source_target, [target])


def _ensure_file_installed_from(
    source: str,
    install_targets: list[str],
) -> None:
    for target in install_targets:
        if os.path.abspath(target) == os.path.abspath(source):
            continue
        if os.path.isfile(target):
            continue
        _install_existing_file_to_first_target(source, [target])


def _ensure_tree_installed_from(
    source_target: str,
    install_targets: list[str],
    expected_url: str | None,
    name: str,
) -> None:
    for target in install_targets:
        if os.path.abspath(target) == os.path.abspath(source_target):
            continue
        if _complete_archive_root(target, expected_url, name) is not None:
            continue
        _install_existing_tree_to_first_target(source_target, [target])


def _safe_archive_member(name: str) -> PurePosixPath:
    normalized = name.replace(chr(92), "/")
    path = PurePosixPath(normalized)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("Unsafe archive member path")

    parts: list[str] = []
    for part in path.parts:
        if part in ("/", "", "."):
            continue
        if part == COMPLETE_MARKER or ":" in part:
            raise ValueError("Unsafe archive member path")
        parts.append(part)
    return PurePosixPath(*parts)


def _member_destination(
    dest_dir: str,
    member_name: str,
) -> tuple[str, PurePosixPath]:
    relative = _safe_archive_member(member_name)
    base = os.path.abspath(dest_dir)
    target = os.path.abspath(os.path.join(base, *relative.parts))
    if os.path.commonpath([base, target]) != base:
        raise ValueError("Unsafe archive member path")
    return target, relative


def _regular_file_mode(mode: int) -> int:
    clean_mode = stat.S_IMODE(mode) & 0o755
    return clean_mode or 0o644


def _write_archive_stream(
    source: Any,
    target: str,
    mode: int,
) -> None:
    os.makedirs(os.path.dirname(target), exist_ok=True)
    file_descriptor = os.open(
        target,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        mode,
    )
    with os.fdopen(file_descriptor, "wb") as handle:
        shutil.copyfileobj(source, handle)
        handle.flush()
        os.fsync(handle.fileno())


def _extract_zip(archive_path: str, dest_dir: str) -> None:
    with zipfile.ZipFile(archive_path, "r") as archive:
        for info in archive.infolist():
            target, relative = _member_destination(dest_dir, info.filename)
            external_mode = (info.external_attr >> 16) & 0xFFF
            file_type = stat.S_IFMT(external_mode)

            if info.create_system == 3 and file_type:
                if external_mode and stat.S_ISLNK(external_mode):
                    raise ValueError("Unsafe symlink in archive")
                if external_mode and not (
                    stat.S_ISREG(external_mode) or stat.S_ISDIR(external_mode)
                ):
                    raise ValueError(
                        f"Unsafe file type in archive on {info.filename}"
                    )
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            if not relative.parts:
                raise ValueError(f"Unsafe archive member path {info.filename}")
            mode = _regular_file_mode(external_mode or 0o644)
            with archive.open(info, "r") as source:
                _write_archive_stream(source, target, mode)


def _extract_tar(
    archive_path: str, dest_dir: str, mode: Literal["r:gz", "r:bz2"]
) -> None:
    with tarfile.open(
        archive_path,
        mode,
        encoding="utf-8",
    ) as archive:
        for member in archive.getmembers():
            target, relative = _member_destination(dest_dir, member.name)
            if member.issym() or member.islnk():
                raise ValueError(f"Unsafe symlink in archive on {member.name}")
            if not (member.isfile() or member.isdir()):
                raise ValueError(
                    f"Unsafe file type in archive on {member.name}"
                )
            if member.isdir():
                os.makedirs(target, exist_ok=True)
                os.chmod(
                    target,
                    _regular_file_mode(member.mode) | 0o700,
                )
                continue
            if not relative.parts:
                raise ValueError(f"Unsafe archive member path {member.name}")
            source = archive.extractfile(member)
            if source is None:
                raise RuntimeError("Could not read archive member")
            with source:
                _write_archive_stream(
                    source,
                    target,
                    _regular_file_mode(member.mode),
                )


def _find_extraction_root(dest_dir: str) -> str:
    root = dest_dir
    for _ in range(20):
        entries = [name for name in os.listdir(root) if name != COMPLETE_MARKER]
        if len(entries) != 1:
            return os.path.abspath(root)
        child = os.path.join(root, entries[0])
        if os.path.islink(child) or not os.path.isdir(child):
            return os.path.abspath(root)
        root = child
    return os.path.abspath(root)


def _extract_archive(
    archive_path: str,
    dest_dir: str,
    archive_type: str,
) -> str:
    logger.info("Extracting %s archive: %s", archive_type, archive_path)
    if archive_type == "zip":
        _extract_zip(archive_path, dest_dir)
    elif archive_type == "tar.bz2":
        _extract_tar(archive_path, dest_dir, "r:bz2")
    elif archive_type == "tar.gz":
        _extract_tar(archive_path, dest_dir, "r:gz")
    else:
        raise ValueError(f"Unsupported archive type: {archive_type}")
    return _find_extraction_root(dest_dir)


def _make_staging_dir(targets: list[str]) -> str:
    parent = os.path.dirname(targets[0]) or "."
    os.makedirs(parent, exist_ok=True)
    return tempfile.mkdtemp(prefix=".web_resource_", dir=parent)


async def _fetch_file_to_targets(
    url_type: WebResourceUrlType,
    web_url: str,
    install_targets: list[str],
) -> str:
    staging_dir = _make_staging_dir(install_targets)
    try:
        fetched = await url_type.fetch(
            web_url,
            url_type.cache_folder_name(web_url),
            staging_dir,
            unzip=False,
        )
        if fetched.is_tree:
            raise RuntimeError("URL type returned a tree for a file resource")
        await asyncio.to_thread(
            _install_file_to_targets,
            fetched.path,
            install_targets,
        )
        return os.path.abspath(install_targets[0])
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


async def _fetch_tree_to_targets(
    url_type: WebResourceUrlType,
    web_url: str,
    name: str,
    install_targets: list[str],
    unzip: bool,
) -> str:
    staging_dir = _make_staging_dir(install_targets)
    try:
        fetched = await url_type.fetch(
            web_url,
            url_type.cache_folder_name(web_url),
            staging_dir,
            unzip=unzip,
        )
        if not fetched.is_tree:
            raise RuntimeError("URL type returned a file for a tree resource")
        content_root = fetched.content_root or fetched.path
        manifest_type = fetched.archive_type or "tree"
        await asyncio.to_thread(
            _write_manifest,
            fetched.path,
            web_url,
            name,
            content_root,
            manifest_type,
        )
        await asyncio.to_thread(_touch_tree, fetched.path, time.time())
        await asyncio.to_thread(
            _install_tree_to_targets,
            fetched.path,
            install_targets,
        )
        installed_root = _complete_archive_root(
            install_targets[0], web_url, name
        )
        if installed_root is None:
            raise RuntimeError("Web resource tree did not install correctly")
        result = url_type.result_path(installed_root, web_url)
        logger.info("Fetched web resource tree %s to %s", web_url, result)
        return result
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def _get_download_lock(url: str) -> threading.Lock:
    with _global_lock:
        lock = _download_locks.get(url)
        if lock is None:
            lock = threading.Lock()
            _download_locks[url] = lock
        return lock


async def _wait_for_url_lock(url: str, lock: threading.Lock) -> None:
    topic = f"/system/notifications/web_resources/{url}"
    try:
        notify(topic, f"Waiting for download slot: {url}")
    except Exception:
        logger.exception("Could not post web resource wait notice")

    for _ in range(_SLOT_WAIT_ATTEMPTS):
        if lock.acquire(blocking=False):
            return
        await asyncio.sleep(_SLOT_POLL_SECONDS)
    raise TimeoutError(f"Timed out waiting for URL lock: {url}")


async def _wait_for_semaphore(url: str) -> None:
    for _ in range(_SLOT_WAIT_ATTEMPTS):
        if _download_semaphore.acquire(blocking=False):
            return
        await asyncio.sleep(_SLOT_POLL_SECONDS)
    raise TimeoutError(f"Timed out waiting for download slot: {url}")


async def _acquire_slot(url: str) -> _DownloadSlot:
    url_lock = _get_download_lock(url)
    await _wait_for_url_lock(url, url_lock)
    semaphore_acquired = False
    try:
        await _wait_for_semaphore(url)
        semaphore_acquired = True
        topic = f"/system/notifications/web_resources/{url}"
        try:
            notify(topic, f"Downloading: {url}")
        except Exception:
            logger.exception("Could not post web resource download notice")
        return _DownloadSlot(url=url, lock=url_lock)
    except BaseException:
        if semaphore_acquired:
            _download_semaphore.release()
        url_lock.release()
        raise


def _release_slot(slot: _DownloadSlot, success: bool) -> None:
    topic = f"/system/notifications/web_resources/{slot.url}"
    message = (
        f"Download complete: {slot.url}"
        if success
        else f"Download failed: {slot.url}"
    )
    try:
        notify(topic, message)
    except Exception:
        logger.exception("Could not post web resource release notice")
    finally:
        try:
            slot.lock.release()
        finally:
            _download_semaphore.release()


async def _get_web_file(
    web_url: str | None,
    name: str,
    module_relative_name: str,
    targets: list[str],
    install_targets: list[str],
    cache_refresh: float | None,
    url_type: WebResourceUrlType | None,
) -> str:
    needs_refresh = False
    for target in targets:
        if os.path.isfile(target):
            if _is_fresh(target, cache_refresh) or web_url is None:
                await asyncio.to_thread(
                    _ensure_file_installed_from,
                    target,
                    install_targets,
                )
                return os.path.abspath(targets[0])
            needs_refresh = True
            break

    if not needs_refresh:
        shared = _search_all_modules_file(name, module_relative_name)
        if shared:
            if _is_fresh(shared, cache_refresh) or web_url is None:
                await asyncio.to_thread(
                    _ensure_file_installed_from,
                    shared,
                    install_targets,
                )
                return os.path.abspath(targets[0])

    if web_url is None:
        raise FileNotFoundError(
            f"Resource {name} not found anywhere and no URL provided"
        )
    assert url_type is not None

    slot = await _acquire_slot(web_url)
    success = True
    try:
        needs_download = False
        for target in targets:
            if not os.path.isfile(target):
                continue
            if _is_fresh(target, cache_refresh):
                await asyncio.to_thread(
                    _ensure_file_installed_from,
                    target,
                    install_targets,
                )
                return os.path.abspath(targets[0])

            if await url_type.needs_refresh(target, web_url, cache_refresh):
                needs_download = True
                break
            await asyncio.to_thread(
                _ensure_file_installed_from,
                target,
                install_targets,
            )
            return os.path.abspath(targets[0])

        if not needs_download:
            shared = _search_all_modules_file(name, module_relative_name)
            if shared:
                if _is_fresh(shared, cache_refresh):
                    await asyncio.to_thread(
                        _ensure_file_installed_from,
                        shared,
                        install_targets,
                    )
                    return os.path.abspath(targets[0])
                if not await url_type.needs_refresh(
                    shared, web_url, cache_refresh
                ):
                    await asyncio.to_thread(
                        _ensure_file_installed_from,
                        shared,
                        install_targets,
                    )
                    return os.path.abspath(targets[0])

        result = await _fetch_file_to_targets(
            url_type,
            web_url,
            install_targets,
        )
    except BaseException:
        success = False
        raise

    else:
        return result
    finally:
        _release_slot(slot, success)


def _installed_tree_result(
    url_type: WebResourceUrlType | None,
    web_url: str | None,
    target_root: str,
    name: str,
) -> str:
    installed = _complete_archive_root(target_root, web_url, name)
    if installed is None:
        raise RuntimeError("Could not install cached web resource tree")
    if url_type is not None and web_url is not None:
        return url_type.result_path(installed, web_url)
    return installed


async def _get_web_archive(
    web_url: str | None,
    name: str,
    targets: list[str],
    install_targets: list[str],
    cache_refresh: float | None,
    url_type: WebResourceUrlType | None,
    unzip: bool,
) -> str:
    match = _find_complete_target(targets, web_url, name)
    needs_refresh = False
    if match:
        if _is_fresh(match.marker, cache_refresh) or web_url is None:
            await asyncio.to_thread(
                _ensure_tree_installed_from,
                match.target,
                install_targets,
                web_url,
                name,
            )
            return _installed_tree_result(url_type, web_url, targets[0], name)
        needs_refresh = True

    shared = None
    if not needs_refresh:
        shared = _search_all_modules_tree(web_url, name)
        if shared:
            if _is_fresh(shared.marker, cache_refresh) or web_url is None:
                await asyncio.to_thread(
                    _ensure_tree_installed_from,
                    shared.target,
                    install_targets,
                    web_url,
                    name,
                )
                return _installed_tree_result(
                    url_type, web_url, targets[0], name
                )

    if web_url is None:
        raise FileNotFoundError(
            f"Resource {name} not found anywhere and no URL provided"
        )
    assert url_type is not None

    slot = await _acquire_slot(web_url)
    success = True
    try:
        needs_download = False
        match = _find_complete_target(targets, web_url, name)
        if match:
            if _is_fresh(match.marker, cache_refresh):
                await asyncio.to_thread(
                    _ensure_tree_installed_from,
                    match.target,
                    install_targets,
                    web_url,
                    name,
                )
                return _installed_tree_result(
                    url_type, web_url, targets[0], name
                )
            if not await url_type.needs_refresh(
                match.marker, web_url, cache_refresh
            ):
                await asyncio.to_thread(
                    _ensure_tree_installed_from,
                    match.target,
                    install_targets,
                    web_url,
                    name,
                )
                return _installed_tree_result(
                    url_type, web_url, targets[0], name
                )
            needs_download = True

        if not needs_download:
            shared = _search_all_modules_tree(web_url, name)
            if shared:
                if _is_fresh(shared.marker, cache_refresh):
                    await asyncio.to_thread(
                        _ensure_tree_installed_from,
                        shared.target,
                        install_targets,
                        web_url,
                        name,
                    )
                    installed = _installed_tree_result(
                        url_type, web_url, targets[0], name
                    )
                    return installed
                elif not await url_type.needs_refresh(
                    shared.marker, web_url, cache_refresh
                ):
                    await asyncio.to_thread(
                        _ensure_tree_installed_from,
                        shared.target,
                        install_targets,
                        web_url,
                        name,
                    )
                    installed = _installed_tree_result(
                        url_type, web_url, targets[0], name
                    )
                    return installed

        result = await _fetch_tree_to_targets(
            url_type,
            web_url,
            name,
            install_targets,
            unzip,
        )
    except BaseException:
        success = False
        raise
    else:
        return result
    finally:
        _release_slot(slot, success)


async def get_web_resource(
    web_url: str | None = None,
    name: str | None = None,
    module: str | None = None,
    global_name: str | None = None,
    absolute_path: str | None = None,
    cache_refresh: float | None = None,
    unzip: bool = False,
    ensure_also_at_global: bool = False,
) -> str:
    """Fetch and cache an immutable web resource.

    Returns the resolved local path. Files are downloaded once and
    installed into all requested targets via hard links with copy
    fallback. Trees get a completion marker so partial extractions are
    never reused. URL scheme backends derive global and module cache
    locations and fetch into a staging tree. When
    ``ensure_also_at_global`` is true, the scheme's global cache target is
    installed in addition to the primary in-module target.
    """
    if web_url is not None:
        web_url = web_url.strip() or None
    if absolute_path is not None:
        absolute_path = absolute_path.strip() or None
    if cache_refresh is not None and cache_refresh < 0:
        raise ValueError("cache_refresh must not be negative")
    if not web_url and not absolute_path:
        raise ValueError("Either web_url or absolute_path must be provided")

    url_type: WebResourceUrlType | None = None
    if web_url:
        url_type = _get_url_type(web_url)
        if url_type is None:
            scheme = urlparse(web_url).scheme.lower() or "unknown"
            raise ValueError(f"Unsupported web resource URL scheme: {scheme}")

    if url_type is not None and web_url is not None:
        default_global_name = url_type.global_relative_path(web_url)
        default_module_name = url_type.module_relative_path(web_url)
        global_cache_root = url_type.global_cache_root(web_url)
    else:
        default_global_name = ""
        default_module_name = ""
        global_cache_root = None

    explicit_name = name or None
    if explicit_name is None:
        if web_url and url_type is not None:
            name = default_global_name
        elif absolute_path:
            name = (
                os.path.basename(os.path.normpath(absolute_path)) or "resource"
            )
        else:
            raise ValueError("No name or url")
    else:
        name = explicit_name

    if explicit_name is not None:
        module_relative_name = explicit_name
        global_relative_name = global_name or explicit_name
    elif web_url and url_type is not None:
        module_relative_name = default_module_name
        global_relative_name = global_name or default_global_name
    else:
        module_relative_name = name
        global_relative_name = global_name or name

    targets, global_target = _resolve_target_list(
        name,
        module,
        None,
        absolute_path,
        module_relative_name=module_relative_name,
        global_relative_name=global_relative_name,
        global_cache_root=global_cache_root,
    )
    install_targets = [targets[0]]
    if ensure_also_at_global and os.path.abspath(
        global_target
    ) != os.path.abspath(targets[0]):
        install_targets.append(global_target)

    is_tree = bool(unzip)
    if url_type is not None and web_url is not None:
        is_tree = is_tree or url_type.is_tree_resource(web_url, unzip)
    if is_tree:
        return await _get_web_archive(
            web_url,
            name,
            targets,
            install_targets,
            cache_refresh,
            url_type,
            unzip,
        )
    return await _get_web_file(
        web_url,
        name,
        module_relative_name,
        targets,
        install_targets,
        cache_refresh,
        url_type,
    )


class _HttpUrlType(WebResourceUrlType):
    schemes = ("http", "https")

    @override
    def global_cache_root(self, url: str) -> str:
        return os.path.join(directories.vardir, ".cache", "web-resources")

    @override
    def global_relative_path(self, url: str) -> str:
        return _derive_name_from_url(url)

    @override
    def module_relative_path(self, url: str) -> str:
        return _derive_name_from_url(url)

    @override
    def cache_folder_name(self, url: str) -> str:
        return (
            _safe_part(os.path.basename(self.global_relative_path(url)))
            or "resource"
        )

    @override
    async def fetch(
        self,
        url: str,
        cache_folder_name: str,
        staging_dir: str,
        unzip: bool = False,
    ) -> FetchedResource:
        fetch_dir = os.path.join(staging_dir, cache_folder_name)
        os.makedirs(fetch_dir, exist_ok=True)
        result = await _download_to_temp(url, fetch_dir)
        if not unzip:
            return FetchedResource(
                path=result.path,
                is_tree=False,
                archive_type=result.archive_type,
            )
        if result.archive_type is None:
            raise ValueError(
                "unzip=True requires a zip, tar.bz2, or tar.gz URL"
            )
        tree_dir = os.path.join(fetch_dir, "tree")
        os.makedirs(tree_dir)
        extracted_root = await asyncio.to_thread(
            _extract_archive,
            result.path,
            tree_dir,
            result.archive_type,
        )
        return FetchedResource(
            path=tree_dir,
            is_tree=True,
            archive_type=result.archive_type,
            content_root=extracted_root,
        )

    @override
    async def needs_refresh(
        self, path: str, url: str, cache_refresh: float | None
    ) -> bool:
        return await _needs_full_refresh(path, url, cache_refresh)


_HF_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_HF_COMPONENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _hf_repo_folder(repo_id: str) -> str:
    return "models--" + repo_id.replace("/", "--")


def _parse_hf_url(url: str) -> tuple[str, str, PurePosixPath | None]:
    parsed = urlparse(url)
    if parsed.scheme.lower() != "hf":
        raise ValueError(f"Not a Hugging Face URL: {url}")
    if parsed.query or parsed.fragment:
        raise ValueError("hf:// URLs do not accept a query or fragment")
    owner = parsed.netloc
    if not owner or owner in (".", "..") or not _HF_COMPONENT_RE.match(owner):
        raise ValueError(f"Invalid Hugging Face owner in URL: {url}")
    raw_parts = parsed.path.split("/")
    if raw_parts and raw_parts[0] == "":
        raw_parts = raw_parts[1:]
    if not raw_parts:
        raise ValueError(
            "hf:// URLs must have the form "
            "hf://<owner>/<repo>@<40-hex-commit>[/<path>]"
        )
    repo_part = raw_parts[0]
    repo, separator, revision = repo_part.partition("@")
    if not repo or not separator or not revision:
        raise ValueError(
            "hf:// URLs must pin a commit revision: "
            "hf://<owner>/<repo>@<40-hex-commit>[/<path>]"
        )
    if repo in (".", "..") or not _HF_COMPONENT_RE.match(repo):
        raise ValueError(f"Invalid Hugging Face repo in URL: {url}")
    if not _HF_COMMIT_RE.match(revision):
        raise ValueError("hf:// revision must be a 40-character commit hash")
    filename: PurePosixPath | None = None
    filename_parts = raw_parts[1:]
    if filename_parts:
        if any(part in ("", ".", "..") for part in filename_parts):
            raise ValueError(f"Invalid Hugging Face file path in URL: {url}")
        filename = _safe_archive_member("/".join(filename_parts))
        if not filename.parts:
            raise ValueError(f"Invalid Hugging Face file path in URL: {url}")
    return f"{owner}/{repo}", revision.lower(), filename


def _copy_snapshot_files(source_root: str, dest_root: str) -> None:
    source_root = os.path.abspath(source_root)
    dest_root = os.path.abspath(dest_root)
    if not os.path.isdir(source_root):
        raise RuntimeError("Hugging Face download did not produce a snapshot")
    for root, dirs, files in os.walk(source_root):
        relative = os.path.relpath(root, source_root)
        target_root = (
            dest_root if relative == "." else os.path.join(dest_root, relative)
        )
        os.makedirs(target_root, exist_ok=True)
        for dirname in dirs:
            entry = os.path.join(root, dirname)
            if os.path.islink(entry):
                raise RuntimeError(
                    "Unexpected symlink in Hugging Face snapshot"
                )
            os.makedirs(os.path.join(target_root, dirname), exist_ok=True)
        for filename in files:
            source = os.path.join(root, filename)
            if not os.path.isfile(source):
                raise RuntimeError(
                    "Unexpected file type in Hugging Face snapshot"
                )
            shutil.copyfile(source, os.path.join(target_root, filename))


class _HuggingFaceUrlType(WebResourceUrlType):
    schemes = ("hf",)

    @override
    def global_cache_root(self, url: str) -> str:
        cachedir = (
            os.environ.get("HF_HUB_CACHE")
            or os.environ.get("HUGGINGFACE_HUB_CACHE")
            or directories.huggingfacecachedir
        )
        return os.path.abspath(os.path.expanduser(cachedir))

    @override
    def global_relative_path(self, url: str) -> str:
        repo_id, revision, filename = _parse_hf_url(url)
        repo_folder = _hf_repo_folder(repo_id)
        if filename is None:
            return _validate_relative_name(repo_folder)
        return _validate_relative_name(
            f"{repo_folder}/snapshots/{revision}/{filename}"
        )

    @override
    def module_relative_path(self, url: str) -> str:
        return _validate_relative_name(
            "hf_models/" + self.global_relative_path(url)
        )

    @override
    def cache_folder_name(self, url: str) -> str:
        repo_id, _, _ = _parse_hf_url(url)
        return _hf_repo_folder(repo_id)

    @override
    def is_tree_resource(self, url: str, unzip: bool) -> bool:
        _, _, filename = _parse_hf_url(url)
        return filename is None

    @override
    def result_path(self, installed_root: str, url: str) -> str:
        _, revision, filename = _parse_hf_url(url)
        snapshot = os.path.join(installed_root, "snapshots", revision)
        if filename is None:
            return snapshot
        base = os.path.abspath(installed_root)
        result = os.path.abspath(os.path.join(snapshot, *filename.parts))
        if os.path.commonpath([base, result]) != base:
            raise RuntimeError("Invalid Hugging Face result path")
        return result

    @override
    async def fetch(
        self,
        url: str,
        cache_folder_name: str,
        staging_dir: str,
        unzip: bool = False,
    ) -> FetchedResource:
        repo_id, revision, filename = _parse_hf_url(url)
        staging_root = os.path.abspath(staging_dir)
        cache_tree = os.path.abspath(
            os.path.join(staging_root, cache_folder_name)
        )
        if os.path.commonpath([staging_root, cache_tree]) != staging_root:
            raise ValueError("Invalid Hugging Face cache folder name")
        return await asyncio.to_thread(
            self._fetch_sync,
            repo_id,
            revision,
            filename,
            staging_dir,
            cache_tree,
        )

    @staticmethod
    def _fetch_sync(
        repo_id: str,
        revision: str,
        filename: PurePosixPath | None,
        staging_dir: str,
        cache_tree: str,
    ) -> FetchedResource:
        from huggingface_hub import hf_hub_download, snapshot_download

        os.makedirs(cache_tree, exist_ok=True)
        download_cache = os.path.join(staging_dir, ".hf_download_cache")
        os.makedirs(download_cache, exist_ok=True)
        if filename is None:
            snapshot_dir = os.path.join(cache_tree, "snapshots", revision)
            os.makedirs(snapshot_dir, exist_ok=True)
            source_snapshot = snapshot_download(
                repo_id=repo_id,
                revision=revision,
                cache_dir=download_cache,
            )
            _copy_snapshot_files(str(source_snapshot), snapshot_dir)
            return FetchedResource(
                path=cache_tree,
                is_tree=True,
                archive_type="hf",
            )

        source_file = hf_hub_download(
            repo_id=repo_id,
            filename=str(filename),
            revision=revision,
            cache_dir=download_cache,
        )
        staged_file = os.path.join(cache_tree, *filename.parts)
        os.makedirs(os.path.dirname(staged_file), exist_ok=True)
        shutil.copyfile(source_file, staged_file)
        return FetchedResource(
            path=staged_file,
            is_tree=False,
            archive_type="hf",
        )


register_url_type(_HttpUrlType())
register_url_type(_HuggingFaceUrlType())
