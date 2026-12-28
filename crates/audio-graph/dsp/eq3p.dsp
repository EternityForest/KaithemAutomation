// SPDX-License-Identifier: GPL-3.0-or-later
// 3-band parametric EQ (mono). Builtin Faust effect for audio-graph.
import("stdfaust.lib");

low_freq  = hslider("low_freq", 100, 20, 1000, 1);
low_gain  = hslider("low_gain", 0, -15, 15, 0.1);
mid_freq  = hslider("mid_freq", 1000, 100, 10000, 1);
mid_gain  = hslider("mid_gain", 0, -15, 15, 0.1);
mid_q     = hslider("mid_q", 0.9, 0.3, 10, 0.01);
high_freq = hslider("high_freq", 8000, 1000, 20000, 1);
high_gain = hslider("high_gain", 0, -15, 15, 0.1);

process = _ : fi.low_shelf(low_gain, low_freq)
            : fi.peak_eq_cq(mid_gain, mid_freq, mid_q)
            : fi.high_shelf(high_gain, high_freq);
