"""audio_graph: Rust mixer engine entry point.

The Kaithem supervisor imports this module in a subprocess per
mixing-board resource and calls :func:`serve`, re-exported here from
the compiled extension submodule, which blocks running the engine
(REST over UDS + realtime audio graph).
"""

from ._audio_graph import serve

__all__ = ["serve"]
