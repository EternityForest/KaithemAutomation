# SPDX-License-Identifier: GPL-3.0-or-later
"""Reusable direct-constant-file-write analysis for Python sources.

Stdlib-only.  Does not import the analysed project.

Flags direct non-append writes (``open(path, "w")``,
``Path.write_text()``, ``os.open(path, O_TRUNC)``, ...) to paths
that are constant at runtime: literals, stable module globals,
init-only ``self.*`` attributes, and stable locals.  Such in-place
writes are not atomic; write to a temporary file and
``os.replace()`` it instead, or waive a line with
``# pragma: allow-direct-constant-file-write``.

Reuse from Python::

    from direct_file_write_check import Analyzer
    findings, sources = Analyzer().run([Path("myapp")])
"""

from .analyzer import Analyzer
from .model import Finding

__all__ = ["Analyzer", "Finding"]
