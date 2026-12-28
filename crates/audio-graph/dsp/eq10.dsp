// SPDX-License-Identifier: GPL-3.0-or-later
// 10-band graphic EQ (mono), single full-range version.
// Band gains g1..g10 at ISO center frequencies, shared Q and level.
import("stdfaust.lib");

q        = hslider("q", 1.4, 0.5, 4, 0.01);
level_db = hslider("level_db", 0, -12, 12, 0.1);
g1  = hslider("g1", 0, -12, 12, 0.1);
g2  = hslider("g2", 0, -12, 12, 0.1);
g3  = hslider("g3", 0, -12, 12, 0.1);
g4  = hslider("g4", 0, -12, 12, 0.1);
g5  = hslider("g5", 0, -12, 12, 0.1);
g6  = hslider("g6", 0, -12, 12, 0.1);
g7  = hslider("g7", 0, -12, 12, 0.1);
g8  = hslider("g8", 0, -12, 12, 0.1);
g9  = hslider("g9", 0, -12, 12, 0.1);
g10 = hslider("g10", 0, -12, 12, 0.1);

process = _ : fi.peak_eq_cq(g1, 31.5, q)
            : fi.peak_eq_cq(g2, 63, q)
            : fi.peak_eq_cq(g3, 125, q)
            : fi.peak_eq_cq(g4, 250, q)
            : fi.peak_eq_cq(g5, 500, q)
            : fi.peak_eq_cq(g6, 1000, q)
            : fi.peak_eq_cq(g7, 2000, q)
            : fi.peak_eq_cq(g8, 4000, q)
            : fi.peak_eq_cq(g9, 8000, q)
            : fi.peak_eq_cq(g10, 16000, q)
            : *(ba.db2linear(level_db));
