// SPDX-License-Identifier: GPL-3.0-or-later
//! pyo3 bindings: expose the native Moonshine manifests to Python so the
//! supervisor can fetch model files through Kaithem's web-resources API.

use pyo3::prelude::*;

#[pyfunction]
fn manifest_for_arch(arch: &str) -> PyResult<String> {
    crate::manifest_for_arch(arch)
        .map_err(|err| pyo3::exceptions::PyRuntimeError::new_err(err))
}

#[pyfunction]
fn catalog() -> PyResult<String> {
    crate::catalog().map_err(|err| pyo3::exceptions::PyRuntimeError::new_err(err))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn serve(
    model_dir: &str,
    arch: &str,
    jack_client_name: &str,
    jack_connect: &str,
    keyterms_csv: &str,
    keyterm_boost: f32,
) -> PyResult<()> {
    // The Kaithem supervisor runs this in a dedicated subprocess
    // (`pw-jack python -c ...`), mirroring audio_graph.serve; the
    // engine owns JACK/Moonshine threads and JSON-lines stdio.
    let config = crate::EngineConfig {
        model_dir: model_dir.to_string(),
        arch: arch.to_string(),
        jack_client_name: jack_client_name.to_string(),
        jack_connect: jack_connect.to_string(),
        keyterms_csv: keyterms_csv.to_string(),
        keyterm_boost,
    };
    crate::serve(&config).map_err(|err| pyo3::exceptions::PyRuntimeError::new_err(err))
}

#[pymodule]
fn _moonshine_stt(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(manifest_for_arch, m)?)?;
    m.add_function(wrap_pyfunction!(catalog, m)?)?;
    m.add_function(wrap_pyfunction!(serve, m)?)?;
    Ok(())
}
