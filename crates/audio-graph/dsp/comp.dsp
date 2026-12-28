// SPDX-License-Identifier: GPL-3.0-or-later
// Generic feed-forward compressor (mono) built on the Faust stdlib
// gain computer (co.peak_compression_gain_mono_db). Traditional
// ratio parameter is mapped to the lib's strength (1 - 1/ratio).
// Gain-reduction meter exposed; wet/dry mix is framework-level.
import("stdfaust.lib");

threshold_db = hslider("threshold_db", -18, -60, 0, 0.1);
ratio        = hslider("ratio", 4, 1, 20, 0.1);
attack_ms    = hslider("attack_ms", 10, 0.1, 300, 0.1);
release_ms   = hslider("release_ms", 150, 10, 2000, 1);
knee_db      = hslider("knee_db", 6, 0, 24, 0.1);
makeup_db    = hslider("makeup_db", 0, 0, 24, 0.1);

strength = 1 - 1 / ratio;
gr_db(x) = co.peak_compression_gain_mono_db(
    strength, threshold_db, attack_ms / 1000, release_ms / 1000, knee_db, 0, x);

main_path(x) = x * ba.db2linear(gr_db(x)) * ba.db2linear(makeup_db);
meter_path(x) = gr_db(x) : hbargraph("gr_db", -60, 0);

process = _ <: main_path(_), (_ : meter_path(_)) : attach;
