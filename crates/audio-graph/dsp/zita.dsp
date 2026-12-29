// SPDX-License-Identifier: GPL-3.0-or-later
// Stereo reverb based on re.zita_rev1_stereo (Faust stdlib, based on
// Fons Adriaensen's zita-rev1). Stereo-native; wet/dry is the
// framework-level `mix` param.
import("stdfaust.lib");

predelay_ms = hslider("predelay_ms", 20, 0, 200, 0.1);
f1_hz       = hslider("f1_hz", 150, 20, 10000, 1);
f2_hz       = hslider("f2_hz", 2500, 20, 10000, 1);
t60dc_s     = hslider("t60dc_s", 2.5, 0.1, 10, 0.01);
t60m_s      = hslider("t60m_s", 2.0, 0.1, 10, 0.01);

process = _, _ : re.zita_rev1_stereo(predelay_ms, f1_hz, f2_hz, t60dc_s, t60m_s, 192000.0);
