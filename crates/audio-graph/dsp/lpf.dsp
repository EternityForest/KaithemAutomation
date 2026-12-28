// SPDX-License-Identifier: GPL-3.0-or-later
// Low-pass filter (mono), 2nd-order Butterworth.
import("stdfaust.lib");

freq_hz = hslider("freq_hz", 10000, 10, 20000, 1);
process = _ : fi.lowpass(2, freq_hz);
