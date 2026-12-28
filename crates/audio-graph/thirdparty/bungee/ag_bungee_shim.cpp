// C shim over Bungee::Stream for the audio-graph pitch shifter node.
// SPDX-License-Identifier: MPL-2.0 (shim), Bungee is MPL-2.0 (Parabola Research Limited).
#include <stddef.h>
#include <stdint.h>

#include "bungee/Stream.h"

struct AgBungee {
    Bungee::Stream<Bungee::Basic> *stream;
    Bungee::Stretcher<Bungee::Basic> *stretcher;
    int channels;
    int max_input;
};

extern "C" {

// sample_rate used only for stretcher mode selection parity with cmd;
// grain size 0 = library default.
void *ag_bungee_create(int sample_rate, int channels, int max_input_frames) {
    Bungee::SampleRates rates;
    rates.input = sample_rate;
    rates.output = sample_rate;
    auto *stretcher = new Bungee::Stretcher<Bungee::Basic>(rates, channels, 0);
    auto *stream = new Bungee::Stream<Bungee::Basic>(*stretcher, max_input_frames, channels);
    auto *ag = new AgBungee;
    ag->stream = stream;
    ag->stretcher = stretcher;
    ag->channels = channels;
    ag->max_input = max_input_frames;
    return ag;
}

int ag_bungee_process(void *handle, const float *const *input, float *const *output,
                      int input_frames, double pitch) {
    auto *ag = static_cast<AgBungee *>(handle);
    // Pitch shift at unity speed: output frames == input frames.
    return ag->stream->process(input, output, input_frames, (double)input_frames, pitch);
}

// Algorithmic latency estimate in frames: stretcher input buffering
// (Stream::latency() is dynamic/NaN early; Leyline needs a static
// per-node value).
int ag_bungee_latency(void *handle) {
    auto *ag = static_cast<AgBungee *>(handle);
    return ag->stretcher->maxInputFrameCount();
}

void ag_bungee_destroy(void *handle) {
    auto *ag = static_cast<AgBungee *>(handle);
    if (!ag) return;
    delete ag->stream;
    delete ag->stretcher;
    delete ag;
}

} // extern "C"
