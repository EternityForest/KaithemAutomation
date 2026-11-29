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
import logging
import os
import shutil
import tarfile
import tempfile
import threading
import time
import zipfile
from urllib.parse import urlparse

import httpx

from kaithem.src import directories, modules_state
from kaithem.src.messagebus import post_message as notify

logger = logging.getLogger(__name__)

#: Maximum number of concurrent downloads.
MAX_CONCURRENT_DOWNLOADS = 3

#: Lock to prevent concurrent downloads of the same URL.
_download_locks: dict[str, asyncio.Lock] = {}
_global_lock = threading.Lock()

#: Semaphore limiting total concurrent downloads.
_download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)

#: Tracks active download slots: url -> notification topic
_active_downloads: dict[str, str] = {}


def _derive_name(url: str) -> str:
    """Derive a resource name from a URL.

    e.g. ``https://foo.com/bar/baz/file.bin`` →
    ``web_resources/foo.com/bar/baz/file.bin``
    """
    parsed = urlparse(url)
    host = parsed.hostname or "unknown"
    path = parsed.path.lstrip("/")
    return f"web_resources/{host}/{path}"


def _detect_archive_type(url: str) -> str | None:
    """Detect archive type from URL extension.

    Returns 'zip', 'tar.bz2', 'tar.gz', or None.
    """
    lower_url = url.lower()
    if lower_url.endswith(".zip"):
        return "zip"
    elif lower_url.endswith((".tar.bz2", ".tbz2")):
        return "tar.bz2"
    elif lower_url.endswith((".tar.gz", ".tgz")):
        return "tar.gz"
    return None


def _resolve_target(
    name: str,
    module: str | None,
    global_name: str | None,
    absolute_path: str | None,
) -> list[str]:
    """Return ordered list of candidate paths where the resource should live."""
    targets: list[str] = []

    if module:
        targets.append(modules_state.filename_for_file_resource(module, name))

    if global_name:
        targets.append(os.path.join(directories.datadir, global_name))
    else:
        targets.append(os.path.join(directories.datadir, name))

    if absolute_path:
        targets.append(os.path.abspath(absolute_path))

    return targets


def _search_all_modules(name: str) -> str | None:
    """Search every active module's __filedata__ for a matching filename."""
    base = os.path.basename(name)
    for mod_name in modules_state.ActiveModules:
        target = modules_state.filename_for_file_resource(mod_name, name)
        if os.path.isfile(target):
            return target
        # Also try just the basename in any subfolder
        folder = os.path.dirname(
            modules_state.filename_for_file_resource(mod_name, "")
        )
        for root, dirs, files in os.walk(folder):
            if base in files:
                return os.path.join(root, base)
    return None


def _get_download_lock(url: str) -> asyncio.Lock:
    """Get or create a per-URL download lock."""
    with _global_lock:
        if url not in _download_locks:
            _download_locks[url] = asyncio.Lock()
        return _download_locks[url]


async def _acquire_slot(url: str) -> str:
    """Acquire a download slot, showing an alert while waiting.

    Returns the notification topic used for tracking.
    """
    topic = f"/system/notifications/web_resources/{url}"

    # Wait for semaphore with a 3-second delay before posting "waiting" alert
    await _download_semaphore.acquire()

    try:
        # Post waiting alert
        notify(topic, f"Waiting for download slot: {url}")
        _active_downloads[url] = topic

        # 3-second delay while waiting
        await asyncio.sleep(3)

        # Update to downloading alert
        notify(topic, f"Downloading: {url}")
        return topic
    except Exception:
        _download_semaphore.release()
        raise


def _release_slot(url: str, success: bool = True) -> None:
    """Release a download slot and clear its alert."""
    topic = _active_downloads.pop(url, None)

    if topic:
        if success:
            notify(topic, f"Download complete: {url}")
        else:
            notify(topic, f"Download failed: {url}")

    _download_semaphore.release()


async def _extract_archive(
    archive_path: str, dest_dir: str, archive_type: str
) -> str:
    """Extract an archive to dest_dir, returning the extraction root.

    Handles zip, tar.bz2, and tar.gz formats. If the archive contains a
    single top-level directory, returns that directory. Otherwise returns
    dest_dir itself.
    """
    logger.info(f"Extracting {archive_type} archive: {archive_path}")

    if archive_type == "zip":
        with zipfile.ZipFile(archive_path, "r") as zf:
            zf.extractall(dest_dir)
    elif archive_type in ("tar.bz2", "tar.gz"):
        mode = "r:bz2" if archive_type == "tar.bz2" else "r:gz"
        with tarfile.open(archive_path, mode, encoding="utf-8") as tf:
            tf.extractall(dest_dir)
    else:
        raise ValueError(f"Unsupported archive type: {archive_type}")

    # Determine extraction root
    # Check if all extracted items share a common top-level directory
    extracted_items = [p for p in os.listdir(dest_dir) if not p.startswith(".")]

    if len(extracted_items) == 1:
        # Single item - check if it's a directory
        item_path = os.path.join(dest_dir, extracted_items[0])
        if os.path.isdir(item_path):
            return item_path

    return dest_dir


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

    Returns the resolved local path.  The file is downloaded once and
    shared across callers via hard links (with copy fallback).

    Args:
        web_url: URL to fetch from.
        name: Logical name like ``"fonts/foo.ttf"``.
        Derived from URL if absent.
        module: If given, resource lives in that module's ``__filedata__``
        first.
        global_name: Override the global datadir path (relative to datadir).
        absolute_path: Fallback absolute path to use.
        cache_refresh: If set, re-fetch when the on-disk file is older ]than this
                       number of seconds.  Uses ``If-Modified-Since``;
                       on 304 the mtime is updated to avoid repeated checks.
        unzip: If True and the URL points to a .zip or .tar.bz2/.tar.gz
        archive,
               extract the archive contents to the target directory
               instead of storing the archive file. Returns the root directory
               of extracted contents.

    Returns:
        Absolute path to the cached file or extracted directory.
    """
    if not web_url and not absolute_path:
        raise ValueError("Either web_url or absolute_path must be provided")

    # Derive name from URL if not given
    if not name:
        if web_url:
            name = _derive_name(web_url)
        else:
            raise ValueError("No name or url")

    # Determine candidate locations
    targets = _resolve_target(name, module, global_name, absolute_path)

    # Handle archive extraction
    if unzip and web_url:
        archive_type = _detect_archive_type(web_url)
        if archive_type:
            # For archives, target is a directory
            target_dir = targets[0]
            os.makedirs(target_dir, exist_ok=True)

            # Check if already extracted
            if os.path.isdir(target_dir) and os.listdir(target_dir):
                # Already extracted - check cache refresh on first file
                if cache_refresh is not None:
                    first_file = next(
                        (
                            f
                            for f in os.listdir(target_dir)
                            if not os.path.isdir(os.path.join(target_dir, f))
                        ),
                        None,
                    )
                    if first_file:
                        mtime = os.path.getmtime(
                            os.path.join(target_dir, first_file)
                        )
                        age = time.time() - mtime
                        if age > cache_refresh:
                            result = await _try_conditional_refresh(
                                target_dir, web_url, age
                            )
                            if result is not None:
                                return result
                return os.path.abspath(target_dir)

            # Download and extract
            lock = _get_download_lock(web_url)
            async with lock:
                # Double-check inside the lock
                if os.path.isdir(target_dir) and os.listdir(target_dir):
                    return os.path.abspath(target_dir)

                # Acquire a download slot (semaphore + delay + alert)
                topic = await _acquire_slot(web_url)

                tmp_archive = None
                try:
                    async with httpx.AsyncClient(timeout=300) as client:
                        async with client.stream("GET", web_url) as response:
                            response.raise_for_status()

                            # Download to temp file
                            fd, tmp_archive = tempfile.mkstemp(
                                dir=os.path.dirname(targets[0]),
                                prefix=".tmp_",
                                suffix="_" + name.replace("/", "_"),
                            )
                            try:
                                total = 0
                                async for chunk in response.aiter_bytes(
                                    chunk_size=8192
                                ):
                                    os.write(fd, chunk)
                                    total += len(chunk)

                                os.fsync(fd)
                            finally:
                                os.close(fd)

                            logger.info(
                                f"Downloaded {web_url} ({total} bytes), extracting..."
                            )

                    # Extract archive
                    extracted_root = await _extract_archive(
                        tmp_archive, target_dir, archive_type
                    )

                    # Clean up archive
                    os.unlink(tmp_archive)
                    tmp_archive = None

                    # Set mtime on extracted contents
                    now = time.time()
                    for root, dirs, files in os.walk(extracted_root):
                        for d in dirs:
                            os.utime(os.path.join(root, d), (now, now))
                        for f in files:
                            os.utime(os.path.join(root, f), (now, now))

                    logger.info(
                        f"Extracted {web_url} → {extracted_root} "
                        f"({archive_type}, {total} bytes)"
                    )

                    return os.path.abspath(extracted_root)

                except Exception:
                    if tmp_archive and os.path.exists(tmp_archive):
                        os.unlink(tmp_archive)
                    raise

            # On success, release the slot and clear the alert
            _release_slot(web_url, success=True)

    # Non-archive path: original logic
    # 1. Check primary targets in order
    for target in targets:
        if os.path.isfile(target):
            # Check cache refresh on the first valid target
            if cache_refresh is not None and web_url:
                mtime = os.path.getmtime(target)
                age = time.time() - mtime
                if age > cache_refresh:
                    result = await _try_conditional_refresh(
                        target, web_url, age
                    )
                    if result is not None:
                        return result
            return os.path.abspath(target)

    # 2. Search all modules for a match by name
    shared_location = _search_all_modules(name)
    if shared_location:
        if cache_refresh is not None and web_url:
            mtime = os.path.getmtime(shared_location)
            age = time.time() - mtime
            if age > cache_refresh:
                result = await _try_conditional_refresh(
                    shared_location, web_url, age
                )
                if result is not None:
                    return result
        return os.path.abspath(shared_location)

    # 3. Still not found — download it
    if not web_url:
        raise FileNotFoundError(
            f"Resource {name} not found anywhere and no URL provided"
        )

    lock = _get_download_lock(web_url)
    async with lock:
        # Double-check inside the lock
        for target in targets:
            if os.path.isfile(target):
                return os.path.abspath(target)
        shared_location = _search_all_modules(name)
        if shared_location:
            return os.path.abspath(shared_location)

        # Acquire a download slot (semaphore + delay + alert)
        topic = await _acquire_slot(web_url)

        try:
            # Download to a temporary location in the same filesystem as the
            # first writable target, then rename atomically.
            dest_dir = os.path.dirname(targets[0])
            os.makedirs(dest_dir, exist_ok=True)

            tmp_path = None
            try:
                async with httpx.AsyncClient(timeout=300) as client:
                    async with client.stream("GET", web_url) as response:
                        response.raise_for_status()

                        # Write to temp file first
                        fd, tmp_path = tempfile.mkstemp(
                            dir=dest_dir,
                            prefix=".tmp_",
                            suffix="_" + name.replace("/", "_"),
                        )
                        try:
                            total = 0
                            async for chunk in response.aiter_bytes(
                                chunk_size=8192
                            ):
                                os.write(fd, chunk)
                                total += len(chunk)

                            os.fsync(fd)
                        finally:
                            os.close(fd)

                        # Set mtime to now before finalizing
                        now = time.time()
                        os.utime(tmp_path, (now, now))

                        # Atomic rename to shared location (first target)
                        os.replace(tmp_path, targets[0])
                        tmp_path = None  # Successfully moved

                        logger.info(
                            f"Downloaded {web_url} → {targets[0]} ({total} bytes)"
                        )

            except Exception:
                if tmp_path and os.path.exists(tmp_path):
                    os.unlink(tmp_path)
                raise

            # 4. Link/copy to remaining targets
            for target in targets[1:]:
                target_dir = os.path.dirname(target)
                if target_dir:
                    os.makedirs(target_dir, exist_ok=True)
                try:
                    os.link(targets[0], target)
                except OSError:
                    # Cross-device or other error — fall back to copy
                    shutil.copy2(targets[0], target)

            return os.path.abspath(targets[0])

        except Exception:
            _release_slot(web_url, success=False)
            raise

        # On success, release the slot and clear the alert
        _release_slot(web_url, success=True)

    raise RuntimeError(f"Could not get {name}")


async def _try_conditional_refresh(
    existing_path: str, url: str, age_seconds: float
) -> str | None:
    """Try conditional GET with If-Modified-Since.

    Returns the path if still valid (or new path if refreshed),
    or None if nothing changed but mtime was updated.
    """
    if age_seconds <= 0:
        return None

    mtime = os.path.getmtime(existing_path)
    modified_since = datetime.datetime.fromtimestamp(mtime, tz=datetime.UTC)

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            headers = {
                "If-Modified-Since": modified_since.strftime(
                    "%a, %d %b %Y %H:%M:%S GMT"
                )
            }
            response = await client.get(url, headers=headers)

            if response.status_code == 304:
                # Not modified — update mtime to avoid redoing this check
                now = time.time()
                os.utime(existing_path, (now, now))
                return None
            elif response.status_code == 200:
                # Content changed — fall through to re-download
                pass
            else:
                response.raise_for_status()

    except Exception as e:
        logger.debug(f"Conditional GET failed for {url}: {e}")
        # Keep existing file; don't retry until next cycle

    return existing_path  # Signal to proceed with full download
