// SPDX-License-Identifier: GPL-3.0-or-later
// High-pass filter (mono), 2nd-order Butterworth.
import("stdfaust.lib");

freq_hz = hslider("freq_hz", 100, 10, 20000, 1);
process = _ : fi.highpass(2, freq_hz);
