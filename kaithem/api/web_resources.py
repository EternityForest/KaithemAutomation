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
from typing import Any, Literal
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

    return str(PurePosixPath("web_resources", host, *parts, filename))


def _resolve_target(
    name: str,
    module: str | None,
    global_name: str | None,
    absolute_path: str | None,
) -> list[str]:
    """Return ordered, unique paths where the resource should live."""
    safe_name = _validate_relative_name(name)
    targets: list[str] = []

    if module:
        clean_module = module.strip()
        if not clean_module:
            raise ValueError("Invalid module name")
        targets.append(
            modules_state.filename_for_file_resource(clean_module, safe_name)
        )

    if global_name:
        safe_global = _validate_relative_name(global_name)
    else:
        safe_global = safe_name

    targets.append(
        os.path.join(directories.vardir, ".cache", "web-resources", safe_global)
    )

    if absolute_path:
        targets.append(os.path.abspath(absolute_path))

    unique_targets: list[str] = []
    seen: set[str] = set()
    for target in targets:
        normalized = os.path.abspath(target)
        if normalized not in seen:
            seen.add(normalized)
            unique_targets.append(normalized)
    return unique_targets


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


def _search_all_modules_file(name: str) -> str | None:
    """Search active module file data for a cached resource file."""
    safe_name = _validate_relative_name(name)
    basename = os.path.basename(safe_name)

    for module in list(modules_state.ActiveModules):
        direct = modules_state.filename_for_file_resource(module, safe_name)
        if os.path.isfile(direct):
            return os.path.abspath(direct)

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


async def _download_file_to_targets(
    web_url: str,
    targets: list[str],
) -> str:
    parent = os.path.dirname(targets[0]) or "."
    os.makedirs(parent, exist_ok=True)
    staging_dir = tempfile.mkdtemp(
        prefix=".web_resource_file_",
        dir=parent,
    )
    try:
        result = await _download_to_temp(web_url, staging_dir)
        await asyncio.to_thread(
            _install_existing_file_to_first_target,
            result.path,
            targets,
        )
        return os.path.abspath(targets[0])
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


async def _download_archive_to_targets(
    web_url: str,
    name: str,
    targets: list[str],
) -> str:
    parent = os.path.dirname(targets[0]) or "."
    os.makedirs(parent, exist_ok=True)
    staging_dir = tempfile.mkdtemp(
        prefix=".web_resource_archive_",
        dir=parent,
    )
    try:
        result = await _download_to_temp(web_url, staging_dir)
        if result.archive_type is None:
            raise ValueError(
                "unzip=True requires a zip, tar.bz2, or tar.gz URL"
            )

        tree_dir = os.path.join(staging_dir, "tree")
        os.makedirs(tree_dir)
        extracted_root = await asyncio.to_thread(
            _extract_archive,
            result.path,
            tree_dir,
            result.archive_type,
        )
        await asyncio.to_thread(
            _write_manifest,
            tree_dir,
            web_url,
            name,
            extracted_root,
            result.archive_type,
        )
        await asyncio.to_thread(_touch_tree, tree_dir, time.time())
        await asyncio.to_thread(
            _install_existing_tree_to_first_target,
            tree_dir,
            targets,
        )
        installed_root = _complete_archive_root(targets[0], web_url, name)
        if installed_root is None:
            raise RuntimeError(
                "Extracted web resource did not install correctly"
            )
        logger.info("Extracted %s to %s", web_url, installed_root)
        return installed_root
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
    targets: list[str],
    cache_refresh: float | None,
) -> str:
    needs_refresh = False
    for target in targets:
        if os.path.isfile(target):
            if _is_fresh(target, cache_refresh) or web_url is None:
                if not target == targets[0]:
                    await asyncio.to_thread(
                        _install_existing_file_to_first_target,
                        target,
                        targets,
                    )
                return os.path.abspath(targets[0])
            needs_refresh = True
            break

    if not needs_refresh:
        shared = _search_all_modules_file(name)
        if shared:
            if _is_fresh(shared, cache_refresh) or web_url is None:
                await asyncio.to_thread(
                    _install_existing_file_to_first_target,
                    shared,
                    targets,
                )
                return os.path.abspath(targets[0])

    if web_url is None:
        raise FileNotFoundError(
            f"Resource {name} not found anywhere and no URL provided"
        )

    slot = await _acquire_slot(web_url)
    success = True
    try:
        needs_download = False
        for target in targets:
            if not os.path.isfile(target):
                continue
            if _is_fresh(target, cache_refresh):
                if not target == targets[0]:
                    await asyncio.to_thread(
                        _install_existing_file_to_first_target,
                        target,
                        targets,
                    )
                return os.path.abspath(targets[0])

            if await _needs_full_refresh(target, web_url, cache_refresh):
                needs_download = True
                break
            return os.path.abspath(target)

        if not needs_download:
            shared = _search_all_modules_file(name)
            if shared:
                if _is_fresh(shared, cache_refresh):
                    await asyncio.to_thread(
                        _install_existing_file_to_first_target,
                        shared,
                        targets,
                    )
                    return os.path.abspath(targets[0])
                if not await _needs_full_refresh(
                    shared, web_url, cache_refresh
                ):
                    await asyncio.to_thread(
                        _install_existing_file_to_first_target,
                        shared,
                        targets,
                    )
                    return os.path.abspath(targets[0])

        result = await _download_file_to_targets(web_url, targets)
    except BaseException:
        success = False
        raise

    else:
        return result
    finally:
        _release_slot(slot, success)


async def _get_web_archive(
    web_url: str | None,
    name: str,
    targets: list[str],
    cache_refresh: float | None,
) -> str:
    match = _find_complete_target(targets, web_url, name)
    needs_refresh = False
    if match:
        if _is_fresh(match.marker, cache_refresh) or web_url is None:
            await asyncio.to_thread(
                _install_existing_tree_to_first_target,
                match.target,
                targets,
            )
            installed = _complete_archive_root(targets[0], web_url, name)
            if installed is None:
                raise RuntimeError("Could not install cached web resource tree")
            return installed
        needs_refresh = True

    shared = None
    if not needs_refresh:
        shared = _search_all_modules_tree(web_url, name)
        if shared:
            if _is_fresh(shared.marker, cache_refresh) or web_url is None:
                await asyncio.to_thread(
                    _install_existing_tree_to_first_target,
                    shared.target,
                    targets,
                )
                installed = _complete_archive_root(targets[0], web_url, name)
                if installed is None:
                    raise RuntimeError(
                        "Could not install shared web resource tree"
                    )
                return installed

    if web_url is None:
        raise FileNotFoundError(
            f"Resource {name} not found anywhere and no URL provided"
        )

    slot = await _acquire_slot(web_url)
    success = True
    try:
        needs_download = False
        match = _find_complete_target(targets, web_url, name)
        if match:
            if _is_fresh(match.marker, cache_refresh):
                return match.root
            if not await _needs_full_refresh(
                match.marker, web_url, cache_refresh
            ):
                if not match.root == targets[0]:
                    await asyncio.to_thread(
                        _install_existing_tree_to_first_target,
                        match.target,
                        targets,
                    )
                return match.root
            needs_download = True

        if not needs_download:
            shared = _search_all_modules_tree(web_url, name)
            if shared:
                if _is_fresh(shared.marker, cache_refresh):
                    await asyncio.to_thread(
                        _install_existing_tree_to_first_target,
                        shared.target,
                        targets,
                    )
                    installed = _complete_archive_root(
                        targets[0], web_url, name
                    )
                    if installed is not None:
                        return installed
                elif not await _needs_full_refresh(
                    shared.marker, web_url, cache_refresh
                ):
                    await asyncio.to_thread(
                        _install_existing_tree_to_first_target,
                        shared.target,
                        targets,
                    )
                    installed = _complete_archive_root(
                        targets[0], web_url, name
                    )
                    if installed is not None:
                        return installed

        result = await _download_archive_to_targets(web_url, name, targets)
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
) -> str:
    """Fetch and cache an immutable web resource.

    Returns the resolved local path. Files are downloaded once and
    installed into all requested targets via hard links with copy
    fallback. Extracted trees get a completion marker so partial
    extractions are never reused.
    """
    if web_url is not None:
        web_url = web_url.strip() or None
    if absolute_path is not None:
        absolute_path = absolute_path.strip() or None
    if cache_refresh is not None and cache_refresh < 0:
        raise ValueError("cache_refresh must not be negative")
    if not web_url and not absolute_path:
        raise ValueError("Either web_url or absolute_path must be provided")

    if not name:
        if web_url:
            name = _derive_name_from_url(web_url)
        elif absolute_path:
            name = (
                os.path.basename(os.path.normpath(absolute_path)) or "resource"
            )
        else:
            raise ValueError("No name or url")

    targets = _resolve_target(name, module, global_name, absolute_path)
    if unzip:
        return await _get_web_archive(web_url, name, targets, cache_refresh)
    return await _get_web_file(web_url, name, targets, cache_refresh)
