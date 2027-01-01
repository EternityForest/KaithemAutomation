# SPDX-License-Identifier: GPL-3.0-or-later
"""Filesystem helpers that must stay importable before the app starts."""

import os
import uuid


class PathOutsideBaseError(ValueError):
    """A joined path escaped the directory it was supposed to stay inside."""


def safe_join(base: str, *parts: str) -> str:
    """Join ``parts`` onto ``base``, raising ValueError if the result escapes.

    ``..`` components, absolute parts, and symlinks are all resolved by
    ``realpath`` before the containment check, so nothing can reach outside
    ``base``.  ``parts`` are expected to be already URL-decoded.
    """
    real_base = os.path.realpath(base)
    candidate = os.path.realpath(os.path.join(real_base, *parts))
    try:
        inside = os.path.commonpath([real_base, candidate]) == real_base
    except ValueError:
        inside = False
    if not inside:
        raise PathOutsideBaseError(
            f"Path {candidate!r} is outside of {real_base!r}"
        )
    return candidate


def atomic_write(path: str, data: bytes, mode: int = 0o660) -> None:
    """Replace a file so that a crash or power loss at any point leaves
    either the complete old version or the complete new one.

    If ``path`` is a symlink, the file it points to is replaced.
    """
    path = os.path.realpath(path)
    parent = os.path.dirname(path)
    # Same folder, as renaming is only atomic within one filesystem.
    # Files starting with a dot are ignored by the module loader.
    temporary = os.path.join(
        parent, f".{os.path.basename(path)}.{uuid.uuid4().hex}.tmp"
    )
    try:
        with open(temporary, "wb") as f:
            os.chmod(temporary, mode)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
    except BaseException:
        if os.path.lexists(temporary):
            os.unlink(temporary)
        raise

    # Make the rename itself survive a power loss
    try:
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        # Some network filesystems can't sync directories
        pass


def clear_dir_keep_mounts(path: str) -> None:
    """Delete everything under ``path`` but leave mount points untouched.

    Test vardirs are sometimes bind mounted to persistent host folders (the
    web resource and Hugging Face caches, for example).  A plain
    ``shutil.rmtree`` would wipe the mounted contents and then fail to
    remove the mount point, so mount points are skipped and a failure to
    remove ``path`` itself is ignored.

    Anything that cannot be removed even after making its parent
    writable is left in place rather than raising: this runs at test
    import, so one stale unremovable tree (for example a podman overlay
    layer whose directories were left read-only) must not abort the whole
    test session.
    """
    if not os.path.exists(path):
        return

    try:
        entries = os.listdir(path)
    except OSError:
        try:
            os.chmod(path, 0o700)
            entries = os.listdir(path)
        except OSError:
            return

    for entry in entries:
        child = os.path.join(path, entry)
        if os.path.ismount(child):
            continue
        if os.path.isdir(child) and not os.path.islink(child):
            clear_dir_keep_mounts(child)
        else:
            try:
                os.unlink(child)
            except OSError:
                # Unlinking needs write access to the *parent* dir, which
                # podman's overlay layers leave read-only.
                try:
                    os.chmod(path, 0o700)
                    os.unlink(child)
                except OSError:  # pragma: no-cover - file already gone
                    pass

    try:
        os.rmdir(path)
    except OSError:
        # Not empty because it still contains a mount point or something
        # unremovable.
        pass
