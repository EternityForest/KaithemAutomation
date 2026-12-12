# SPDX-License-Identifier: GPL-3.0-or-later
"""End to end test for the text to speech plugin.

The model is fetched through the web resource cache, so it is only
downloaded on the first run and then kept in the persistent cache.
"""

from __future__ import annotations

import os

from kaithem.src.plugins.CorePluginTTS import get_model

MODEL = "vits-piper-en_US-amy-low"
OUTPUT = "/dev/shm/kaithem_tests/tts-test.mp3"


def test_tts_synthesizes_audio():
    """Synthesize speech and make sure the output is not just silence."""
    import soundfile as sf

    tts = get_model(MODEL, timeout=600)
    assert tts is not None

    if os.path.exists(OUTPUT):
        os.unlink(OUTPUT)

    tts.synth(
        "Hello, this is a test of the text to speech engine.", file=OUTPUT
    )
    assert os.path.getsize(OUTPUT) > 0

    samples, samplerate = sf.read(OUTPUT)
    assert samplerate == 48000
    assert len(samples) > 0

    peak = float(abs(samples).max())
    assert peak > 0.01, "synthesized audio is silence"
