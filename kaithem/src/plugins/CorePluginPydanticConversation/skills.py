# SPDX-License-Identifier: GPL-3.0-or-later
"""Agent Skill discovery and selection for a conversation.

A workspace's skills live in ``.agents/skills/<name>/SKILL.md``, which is
the library the harness ``Skills`` capability reads.  This module keeps
that path in one place, builds the capability for a stored selection, and
lists the skills a resource editor offers as checkboxes.

Discovery uses the harness loader itself rather than reimplementing it,
so the names and descriptions shown to a user are exactly the ones the
agent would see at the start of a run.
"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import structlog

from kaithem.src.directories import datadir

logger = structlog.get_logger(__name__)

#: The skill library a conversation reads, relative to its workspace.
SKILLS_LIBRARY = [".agents/skills", os.path.join(datadir, "agents", "skills")]


@dataclass(frozen=True)
class SkillInfo:
    """One discovered skill, as the resource editor shows it."""

    name: str
    description: str


def skills_capability(enabled: Sequence[str] | None = None) -> Any | None:
    """The harness ``Skills`` capability for a stored selection.

    ``None`` offers every discovered skill, which is the behaviour of a
    conversation that has never had a selection saved.  A sequence offers
    exactly the named skills; a name with no matching skill is ignored, so
    a stored selection survives a skill being removed from the workspace.
    Returns ``None`` when the harness is not installed.
    """
    try:
        from pydantic_ai_harness import Skills
    except ImportError:  # pragma: no cover - harness without Skills
        return None
    if enabled is None:
        return Skills(SKILLS_LIBRARY, missing_directories="skip")
    return Skills(
        SKILLS_LIBRARY,
        include=enabled,
        missing_directories="skip",
        unknown_names="skip",
    )


async def load_skills(workspace: str) -> list[SkillInfo]:
    """Discover the skills a run in ``workspace`` would be offered."""
    if not workspace or not os.path.isdir(workspace):
        return []
    try:
        # Optional dependency: harness may be absent (see except).
        from pydantic_ai.workspaces import (  # pragma: deadlock-ok
            LocalWorkspaceBackend,
        )
        from pydantic_ai_harness import Skills  # pragma: deadlock-ok
    except ImportError:  # pragma: no cover - harness without Skills
        return []
    try:
        catalog = await Skills(SKILLS_LIBRARY, missing_directories="skip").load(
            LocalWorkspaceBackend(workspace)
        )
    except Exception:
        logger.exception("Could not list skills in %s", workspace)
        return []
    return [
        SkillInfo(name=skill.name, description=skill.description)
        for skill in catalog.skills
        if skill.model_invocable
    ]


def discover_skills(workspace: str) -> list[SkillInfo]:
    """Discover a workspace's skills from synchronous code."""
    box: dict[str, list[SkillInfo]] = {}

    def target() -> None:
        try:
            box["result"] = asyncio.run(load_skills(workspace))
        except Exception:
            logger.exception("Skill discovery failed")

    thread = threading.Thread(
        target=target, daemon=True, name="skill-discovery"
    )
    thread.start()
    thread.join()
    return box.get("result", [])
