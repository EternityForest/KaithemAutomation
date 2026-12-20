# SPDX-License-Identifier: GPL-3.0-or-later
"""Materialize a container app project from a template or git repository.

Templates are ordinary folders that may ship an ``instance-template``
folder.  That folder is the seed for the default instance's data
directory, so a template without one creates an app with no default
instance.

Builtin templates ship with the plugin.  Custom templates are git
repositories kept in a cache under the vardir so repeated projects can
reuse one clone.  "Clone project" clones a repository straight into the
app's project folder, exactly as the git CLI would.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess

import structlog

from kaithem.api.util import get_vardir

logger = structlog.get_logger(__name__)

#: Folder that seeds a new instance's persistent data directory.
INSTANCE_TEMPLATE = "instance-template"

_TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")

#: Shipped starter projects offered by the builtin template mode.
TEMPLATES: dict[str, str] = {
    "bun-lit-static": os.path.join(_TEMPLATES_DIR, "bun-lit-static"),
    "uv-python": os.path.join(_TEMPLATES_DIR, "uv-python"),
}

#: Template selected when the client does not name one.
DEFAULT_TEMPLATE = "bun-lit-static"

#: Folder under the vardir where custom templates are cached.
CACHE_DIR_NAME = "container-app-templates"

#: Git commands that force a cached template back to its remote branch.
_UPDATE_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("fetch", "--all", "--prune"),
    ("reset", "--hard", "@{u}"),
    ("clean", "-fdx"),
)


def cache_root() -> str:
    """Return the folder custom templates are cloned into."""
    return os.path.join(get_vardir(), ".cache", CACHE_DIR_NAME)


def _git(args: list[str], cwd: str) -> subprocess.CompletedProcess[str] | None:
    cmd = ["git", *args]
    try:
        return subprocess.run(  # noqa: S603 - fixed git subcommands
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=600,
        )
    except Exception:  # pragma: no-cover - git binary missing/broken
        logger.exception("Failed to run git", command=cmd)
        return None


def _git_error(
    prefix: str, result: subprocess.CompletedProcess[str] | None
) -> str:
    if result is None:
        return prefix
    detail = (result.stderr or result.stdout or "").strip()
    return f"{prefix}: {detail}" if detail else prefix


def cache_path(repo: str, branch: str = "") -> str:
    """Return the cache folder for a repository, deterministic per source."""
    name = repo.rstrip("/").split("/")[-1].split(":")[-1]
    name = name.removesuffix(".git")
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or "template"
    digest = hashlib.sha256(f"{repo}\x00{branch}".encode()).hexdigest()[:10]
    return os.path.join(cache_root(), f"{name}-{digest}")


def _update_cache(dest: str, repo: str) -> None:
    """Force a cached clone back onto its remote branch.

    Failures are logged and swallowed: there are no local changes worth
    preserving, so the cached copy is still usable when a fetch fails.
    """
    for args in _UPDATE_COMMANDS:
        result = _git(list(args), dest)
        if result is None or result.returncode != 0:
            logger.warning(
                "Could not update cached custom template; using existing copy",
                repo=repo,
                git_args=list(args),
                error=_git_error("git update failed", result),
            )
            return


def fetch_custom_template(repo: str, branch: str = "") -> str:
    """Return a fresh clone of ``repo`` from the custom template cache."""
    os.makedirs(cache_root(), exist_ok=True)
    dest = cache_path(repo, branch)
    if os.path.isdir(os.path.join(dest, ".git")):
        _update_cache(dest, repo)
        return dest

    # A broken or partial clone is worthless; start over.
    shutil.rmtree(dest, ignore_errors=True)
    args = ["clone"]
    if branch:
        args += ["--branch", branch]
    args += ["--", repo, dest]
    result = _git(args, cache_root())
    if result is None or result.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        raise RuntimeError(_git_error("git clone failed", result))
    return dest


def _instance_seed(source: str) -> str | None:
    seed = os.path.join(source, INSTANCE_TEMPLATE)
    return seed if os.path.isdir(seed) else None


def _copy_project(source: str, project_folder: str) -> None:
    """Copy a template into the project folder, leaving the seed behind."""
    os.makedirs(project_folder, exist_ok=True)
    shutil.copytree(
        source,
        project_folder,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(".git", INSTANCE_TEMPLATE),
    )


def provision_builtin(name: str, project_folder: str) -> str | None:
    """Copy a shipped template into ``project_folder``.

    Returns the instance seed folder, or None for an instanceless template.
    """
    source = TEMPLATES.get(name)
    if source is None:
        raise ValueError(f"Unknown template {name!r}")
    if not os.path.isdir(source):  # pragma: no-cover - shipped with plugin
        raise RuntimeError(f"Template {name!r} is missing")
    seed = _instance_seed(source)
    _copy_project(source, project_folder)
    return seed


def provision_custom(repo: str, branch: str, project_folder: str) -> str | None:
    """Copy a git repository from the custom template cache."""
    if not repo.strip():
        raise ValueError("A repository is required")
    source = fetch_custom_template(repo.strip(), branch.strip())
    seed = _instance_seed(source)
    _copy_project(source, project_folder)
    return seed


def provision_clone(repo: str, branch: str, project_folder: str) -> str | None:
    """Clone a repository straight into the project folder.

    This is a literal ``git clone``, so the checkout keeps everything the
    CLI would produce, including any ``instance-template`` folder.
    """
    if not repo.strip():
        raise ValueError("A repository is required")
    parent = os.path.dirname(project_folder)
    os.makedirs(parent, exist_ok=True)
    shutil.rmtree(project_folder, ignore_errors=True)
    args = ["clone"]
    if branch.strip():
        args += ["--branch", branch.strip()]
    args += ["--", repo.strip(), project_folder]
    result = _git(args, parent)
    if result is None or result.returncode != 0:
        shutil.rmtree(project_folder, ignore_errors=True)
        raise RuntimeError(_git_error("git clone failed", result))
    return _instance_seed(project_folder)


def copy_instance_seed(seed: str, data_dir: str) -> None:
    """Copy the contents of an instance template into a data directory."""
    os.makedirs(data_dir, exist_ok=True)
    for entry in os.listdir(seed):
        src = os.path.join(seed, entry)
        dst = os.path.join(data_dir, entry)
        if os.path.isdir(src):
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
