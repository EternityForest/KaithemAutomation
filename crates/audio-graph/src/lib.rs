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
pub mod midi;
pub mod monitor;
pub mod recorder;
pub mod rest;
pub mod state;
pub mod telemetry;

#[cfg(feature = "python")]
mod python;

use std::path::Path;

/// Watchdog: exit when our parent *process* dies (we get reparented
/// to init, ppid == 1). PR_SET_PDEATHSIG was considered and rejected:
/// it fires when the parent *thread* exits, and supervisors that
/// spawn from recycled worker threads would spuriously kill the
/// engine. Polling getppid() has process-level semantics.
fn watch_parent() {
    #[cfg(target_os = "linux")]
    std::thread::spawn(|| unsafe {
        extern "C" {
            fn getppid() -> i32;
        }
        let parent = getppid();
        if parent <= 1 {
            std::process::exit(0);
        }
        loop {
            std::thread::sleep(std::time::Duration::from_secs(1));
            if getppid() != parent {
                std::process::exit(0);
            }
        }
    });
}

/// Run the engine in the current thread. Blocks until the process is
/// asked to stop (SIGTERM) or `shutdown` is requested via REST.
pub fn serve(
    board_name: &str,
    rest_uds_path: &str,
    telemetry_uds_path: &str,
) -> Result<(), String> {
    watch_parent();
    // Only the REST socket is engine-owned (we bind it). The
    // telemetry socket belongs to the host app, which binds it and
    // accepts our connection — never unlink it.
    if Path::new(rest_uds_path).exists() {
        let _ = std::fs::remove_file(rest_uds_path);
    }
    // Kick off the LV2 scan in the background: engine startup and
    // /health must not wait ~10 s for system bundles. The scan
    // watcher in rest.rs announces completion over telemetry and
    // rebuilds the graph if a preset was already applied.
    let _ = lv2host::start_scan_async();
    let state = rest::EngineState::new(board_name.to_string(), telemetry_uds_path.to_string());
    rest::serve_uds(rest_uds_path, state)
}
