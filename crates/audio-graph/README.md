# audio-graph

Rust mixer engine for Kaithem: Leyline realtime graph, LV2 hosting via
lilv, JACK audio I/O. One engine process per mixing-board resource;
the Kaithem Python app supervises it and proxies its REST-over-UDS
API to the browser.

Build (dev):

    maturin develop --manifest-path crates/audio-graph/Cargo.toml

Pure-Rust build check (no Python):

    cargo check --manifest-path crates/audio-graph/Cargo.toml

System build dependencies: `liblilv-dev`, `libopus-dev`, and the
Faust compiler (`faust`) for builtin DSP code generation.
