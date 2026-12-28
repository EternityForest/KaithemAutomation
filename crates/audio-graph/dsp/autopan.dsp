// SPDX-License-Identifier: GPL-3.0-or-later
// Stereo auto-pan (stereo-native): sinusoidal balance LFO.
import("stdfaust.lib");

rate_hz = hslider("rate_hz", 0.5, 0.05, 20, 0.01);
depth   = hslider("depth", 0.8, 0, 1, 0.01);
phase   = hslider("phase", 0, 0, 360, 1);

process = _, _ : *(g_l), *(g_r)
with {
    t = os.phasor(ma.SR, rate_hz);
    pan = sin(2 * ma.PI * t + phase * ma.PI / 180) * depth;
    g_l = 1 - max(0, pan);
    g_r = 1 - max(0, -pan);
};
