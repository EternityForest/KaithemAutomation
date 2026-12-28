# Mixing Board (CorePluginJackMixer)

Rust-backed audio mixer. Each mixing-board resource runs its own
engine subprocess (`crates/audio-graph`, built with Maturin) hosting
a Leyline realtime graph with LV2 (via lilv), Faust-generated, and
native effects over JACK (PipeWire-JACK compatible). The Python
plugin supervises the engine and is the only thing the browser
talks to: REST mutations are proxied over a Unix socket, levels /
meters / monitor audio arrive as TLV telemetry.

## Layout

- `__init__.py` — resource type, pages, proxy API routes
  (`/settings/mixer/<board>/api/...`, system_admin only)
- `engine_supervisor.py` — engine subprocess lifecycle, UDS REST +
  TLV clients, TagPoint bridge (`/jackmixer/channels/<n>.level|fader|beats`)
- `legacy_translate.py` — translates pre-Rust (GStreamer-era) presets
  to the engine format on load; unmappable effects are skipped and
  reported in logs
- `next/` — Lit frontend (manifest-driven effect controls, routing
  popover, monitor Opus playback via WebCodecs)

## Engine (crates/audio-graph)

- Preset JSON: channels with effects in a feed-forward chain;
  effect inputs may be reassigned to any addressable source
  (`channel/<n>/input`, `channel/<n>/effect/<id>`,
  `channel/<n>/output`, `jack/<port>`) and summed.
- Every effect pretends to be LV2-shaped (manifests with
  controls/meters); builtins include parametric/graphic EQ,
  compressor, delay, autopan, rotary, distortion, filters, zita
  reverb, Bungee pitch shifter, test tone, recorder.
- Framework `mix` (wet/dry, delay-compensated) on every effect.
- Monitor: `POST /monitor` leases a message type for 10 s
  (renew to keep alive); Opus frames stream over the telemetry
  socket. Telemetry sends are non-blocking droppers by design.
- Build needs: Rust ≥1.99, `liblilv-dev`, `libopus-dev`,
  `libeigen3-dev`, `faust`, C++ compiler. Faust DSP sources live in
  `crates/audio-graph/dsp/`; regenerate with the bridge action
  "Build audio-graph DSP (Faust)".

## Notes / limitations

- Adding/removing channels restarts the engine process (JACK ports
  are registered at start); effect/param/routing edits are live.
- Legacy board-level recording became a per-channel recorder
  effect; the old record button places one on the first channel.
