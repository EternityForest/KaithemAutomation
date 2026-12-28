//! Standalone engine binary. The Kaithem supervisor normally imports
//! the PyO3 module and calls `serve()` in a subprocess; this binary is
//! the same entry point for debugging and for deployments that prefer
//! not to load the extension module.
//!
//! Usage: audio-graph-engine <board-name> <rest-uds-path> <telemetry-uds-path>

use std::process::ExitCode;

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().collect();
    if args.len() != 4 {
        eprintln!("usage: {} <board-name> <rest-uds-path> <telemetry-uds-path>", args[0]);
        return ExitCode::from(2);
    }
    match audio_graph::serve(&args[1], &args[2], &args[3]) {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("audio-graph-engine: {e}");
            ExitCode::FAILURE
        }
    }
}
