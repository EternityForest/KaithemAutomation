// SPDX-License-Identifier: GPL-3.0-or-later
// Test tone generator (mono): sine or white noise for gain staging
// and end-to-end signal checks. `type` 0 = sine, 1 = white noise.
// Input is ignored (generator effect); framework mix still applies.
import("stdfaust.lib");

type     = hslider("type", 0, 0, 1, 1);
freq_hz  = hslider("freq_hz", 440, 20, 20000, 1);
level_db = hslider("level_db", -12, -60, 0, 0.1);

process(_ignored) = source * ba.db2linear(level_db)
with {
    sine = os.osc(freq_hz);
    noise = no.noise;
    source = select2(type > 0.5, sine, noise);
};
