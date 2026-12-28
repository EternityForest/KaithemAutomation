//! audio-graph engine: one process per mixing-board resource.
//!
//! The Python supervisor (Kaithem app) spawns `serve()` in a subprocess
//! (via the `audio-graph-engine` binary or by importing this module),
//! then talks to the engine over a REST-over-UDS socket and consumes
//! realtime telemetry (levels, meters, monitor Opus) from a second UDS.
//! The browser only ever talks to the Kaithem app, which proxies.
//!
//! Audio: JACK only (PipeWire-JACK compatible). Graph: Leyline.
//! Effects: native + Faust-Rust builtins + external LV2 via lilv.

pub mod bungee;
pub mod engine;
pub mod faust_shim;
pub mod faustfx;
pub mod faustgen;
pub mod graph;
pub mod jack_io;
pub mod lv2host;
pub mod manifest;
pub mod monitor;
pub mod recorder;
pub mod rest;
pub mod state;
pub mod telemetry;

#[cfg(feature = "python")]
mod python;

use std::path::Path;

/// Run the engine in the current thread. Blocks until the process is
/// asked to stop (SIGTERM) or `shutdown` is requested via REST.
pub fn serve(
    board_name: &str,
    rest_uds_path: &str,
    telemetry_uds_path: &str,
) -> Result<(), String> {
    // Only the REST socket is engine-owned (we bind it). The
    // telemetry socket belongs to the host app, which binds it and
    // accepts our connection — never unlink it.
    if Path::new(rest_uds_path).exists() {
        let _ = std::fs::remove_file(rest_uds_path);
    }
    // Preload the LV2 catalog (~seconds for system bundles) so the
    // first preset load does not stall.
    let _ = lv2host::Lv2Catalog::load();
    let state = rest::EngineState::new(board_name.to_string(), telemetry_uds_path.to_string());
    rest::serve_uds(rest_uds_path, state)
}
