// SPDX-License-Identifier: GPL-3.0-or-later
// Rotary speaker (Leslie-style): stereo-in (summed), stereo-out with
// opposing modulated delays for horn and drum.
import("stdfaust.lib");

speed_hz = hslider("speed_hz", 6, 0.5, 12, 0.1);
depth_ms = hslider("depth_ms", 1.5, 0, 8, 0.1);
mix_hz   = hslider("mix_hz", 800, 100, 4000, 1);
level_db = hslider("level_db", 0, -24, 12, 0.1);

rot_delay(phase_off, x) = x : de.delay(4096, int(d_samples))
with {
    t = os.phasor(ma.SR, speed_hz);
    d_samples = (depth_ms * 0.001 * ma.SR) * (0.5 + 0.5 * sin(2 * ma.PI * (t + phase_off)));
};

process = _, _ :> mono <: horn, drum
with {
    mono = _;
    horn(y) = y : fi.lowpass(1, mix_hz) : rot_delay(0.0) : *(ba.db2linear(level_db));
    drum(y) = y : fi.highpass(1, mix_hz) : rot_delay(0.25) : *(ba.db2linear(level_db));
};
