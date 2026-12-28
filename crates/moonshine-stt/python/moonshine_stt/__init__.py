# SPDX-License-Identifier: GPL-3.0-or-later
"""Moonshine streaming STT engine bindings.

The recognition engine runs via ``serve()`` in a dedicated subprocess
(``pw-jack python -c ...``), mirroring ``audio_graph.serve``, speaking
JSON lines over stdio so JACK and Moonshine audio threads stay out of
the Kaithem interpreter. The standalone ``moonshine-stt-engine`` binary
also exposes the same engine for testing.
"""

import ctypes
from pathlib import Path

_here = Path(__file__).resolve().parent
# Wheel installs ship libmoonshine.so as _native/libmoonshine.so.txt
# (maturin drops python-source *.so files); preload it by path so the
# extension's DT_NEEDED resolves. Editable installs have the library
# beside the extension and resolve via $ORIGIN RUNPATH directly.
_native_moonshine = _here / "_native" / "libmoonshine.so.txt"
if _native_moonshine.exists():
    ctypes.CDLL(str(_native_moonshine), mode=ctypes.RTLD_GLOBAL)

from ._moonshine_stt import catalog, manifest_for_arch, serve

__all__ = ["catalog", "manifest_for_arch", "serve"]
