# SPDX-License-Identifier: GPL-3.0-or-later
"""Filesystem helpers that must stay importable before the app starts."""

import os


def clear_dir_keep_mounts(path: str) -> None:
    """Delete everything under ``path`` but leave mount points untouched.

    Test vardirs are sometimes bind mounted to persistent host folders (the
    web resource and Hugging Face caches, for example).  A plain
    ``shutil.rmtree`` would wipe the mounted contents and then fail to
    remove the mount point, so mount points are skipped and a failure to
    remove ``path`` itself is ignored.
    """
    if not os.path.exists(path):
        return

    for entry in os.listdir(path):
        child = os.path.join(path, entry)
        if os.path.ismount(child):
            continue
        if os.path.isdir(child) and not os.path.islink(child):
            clear_dir_keep_mounts(child)
        else:
            os.unlink(child)

    try:
        os.rmdir(path)
    except OSError:
        # Not empty because it still contains a mount point.
        pass
