# SPDX-License-Identifier: GPL-3.0-or-later
"""CoopersKeep Bridge: the shared container/test orchestration core.

The bridge parses one TOML dialect (:mod:`cooperskeep_bridge.config`)
for fixtures, actions, test groups, runners, pages, mains and
container specs; :mod:`cooperskeep_bridge.container` turns a spec
into podman flags.  The asyncio/Textual runner in this package
drives tests on the host (raw podman); Kaithem's container-apps
plugin drives the same parsed nodes through ``podman_util``.

Entry point: ``cooperskeep_bridge.cli:main`` — installed as both
``ckbridge`` and ``cooperskeep-bridge`` (see ``pyproject.toml``;
``scripts/cooperskeep-bridge`` remains as a no-install wrapper).
"""
