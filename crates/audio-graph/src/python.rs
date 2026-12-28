//! PyO3 bindings. The Kaithem supervisor runs `serve()` in a
//! subprocess per mixing-board resource; the engine then owns the
//! REST UDS socket and pushes telemetry to the supervisor's UDS.

use pyo3::prelude::*;

#[pyfunction]
fn serve(board_name: &str, rest_uds_path: &str, telemetry_uds_path: &str) -> PyResult<()> {
    // Release the GIL for the whole engine lifetime so the supervisor
    // process stays responsive if serve() is ever called in-process
    // (tests). Normal path is a dedicated subprocess.
    crate::serve(board_name, rest_uds_path, telemetry_uds_path)
        .map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(e))
}

#[pymodule]
fn _audio_graph(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(serve, m)?)?;
    Ok(())
}
