// SPDX-License-Identifier: GPL-3.0-or-later
// Delay with feedback (mono). Wet/dry mix is framework-level `mix`;
// this DSP outputs ONLY the delayed (wet) signal.
import("stdfaust.lib");

time_ms    = hslider("time_ms", 250, 1, 2000, 0.1);
feedback   = hslider("feedback", 0.35, 0, 0.95, 0.01);
lp_hz      = hslider("lp_hz", 6000, 100, 20000, 1);
level_db   = hslider("level_db", 0, -24, 12, 0.1);

process = (+~*(feedback))
        : de.delay(96000, int(time_ms * ma.SR / 1000.0))
        : fi.lowpass(1, lp_hz)
        : *(ba.db2linear(level_db));
