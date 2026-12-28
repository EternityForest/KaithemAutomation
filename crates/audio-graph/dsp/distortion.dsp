// SPDX-License-Identifier: GPL-3.0-or-later
// Wiener-Hammerstein distortion (mono): input lowpass -> static
// nonlinearity (tanh waveshaper) -> output lowpass, with makeup gain.
import("stdfaust.lib");

drive       = hslider("drive", 10, 0, 100, 0.1);
tone_in_hz  = hslider("tone_in_hz", 20000, 200, 20000, 10);
tone_out_hz = hslider("tone_out_hz", 8000, 200, 20000, 10);
level_db    = hslider("level_db", 0, -24, 12, 0.1);

mytanh(x) = (1 - exp(-2 * x)) / (1 + exp(-2 * x));
shaper(x) = mytanh(x * drive / 10) / mytanh(max(drive / 10, 0.001));

process = _ : fi.lowpass(1, tone_in_hz)
            : shaper
            : fi.lowpass(1, tone_out_hz)
            : *(ba.db2linear(level_db));
