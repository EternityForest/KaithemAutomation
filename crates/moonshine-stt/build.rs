// SPDX-License-Identifier: GPL-3.0-or-later
//! Ship the Moonshine/ONNX Runtime shared libraries next to our artifacts.
//!
//! moonshine-sys downloads a prebuilt libmoonshine and links it with an
//! rpath into Cargo's build-output directory, which does not survive
//! installation (maturin wheel / venv). Here we copy the libraries into
//! this crate's build output, add $ORIGIN rpath, and expose the copies so
//! maturin can include them in the wheel.

use std::path::{Path, PathBuf};

fn main() {
    let out_dir = PathBuf::from(std::env::var_os("OUT_DIR").unwrap());
    let profile = std::env::var("PROFILE").unwrap_or_else(|_| "debug".to_string());
    let target_dir = out_dir
        .ancestors()
        .find(|path| path.file_name().is_some_and(|name| name == profile.as_str()))
        .map(|path| path.to_path_buf())
        .unwrap_or_else(|| out_dir.clone());
    let deps_dir = target_dir.join("deps");

    for lib in ["libmoonshine.so", "libonnxruntime.so", "libonnxruntime.so.1"] {
        if let Some(source) = find_prebuilt_lib(&target_dir, lib) {
            copy_if_newer(&source, &deps_dir.join(lib));
            copy_if_newer(&source, &out_dir.join(lib));
            println!("cargo:warning=copied {lib} from {}", source.display());
        } else {
            println!("cargo:warning=prebuilt {lib} not found under {}", deps_dir.display());
        }
    }

    // Copy into the profile dir too, where cargo places final binaries.
    for lib in ["libmoonshine.so", "libonnxruntime.so", "libonnxruntime.so.1"] {
        let source = out_dir.join(lib);
        if source.exists() {
            copy_if_newer(&source, &target_dir.join(lib));
        }
    }

    // Editable (venv) installs keep the Python package in this source
    // tree; ship the libraries next to the extension module there too,
    // plus under _native/, which maturin copies into wheels as plain
    // package data (its `include` handling drops files whose SONAME
    // matches a DT_NEEDED entry). The extension's $ORIGIN/_native
    // RUNPATH resolves them in wheel installs.
    let manifest_dir = PathBuf::from(std::env::var_os("CARGO_MANIFEST_DIR").unwrap());
    let package_dir = manifest_dir.join("python/moonshine_stt");
    let native_dir = package_dir.join("_native");
    for lib in ["libmoonshine.so", "libonnxruntime.so", "libonnxruntime.so.1"] {
        let source = out_dir.join(lib);
        if source.exists() {
            copy_if_newer(&source, &package_dir.join(lib));
        }
    }
    // Wheel copies: maturin drops python-source files ending in .so
    // (treats them as extension modules), so ship libmoonshine with a
    // .txt suffix; __init__.py CDLLs it by path before importing the
    // extension. libonnxruntime.so.1 keeps its name (not .so-suffixed)
    // and is found via the extension's $ORIGIN/_native RUNPATH.
    for (lib, shipped_name) in [
        ("libmoonshine.so", "libmoonshine.so.txt"),
        ("libonnxruntime.so.1", "libonnxruntime.so.1"),
    ] {
        let source = out_dir.join(lib);
        if source.exists() {
            copy_if_newer(&source, &native_dir.join(shipped_name));
        }
    }

    println!("cargo:rustc-link-arg=-Wl,-rpath,$ORIGIN");
    println!("cargo:rustc-link-arg=-Wl,-rpath,$ORIGIN/deps");
    println!("cargo:rustc-link-arg=-Wl,-rpath,$ORIGIN/_native");
    println!("cargo:rustc-link-search=native={}", deps_dir.display());
    println!("cargo:rustc-link-search=native={}", out_dir.display());
    println!("cargo:rerun-if-changed=build.rs");
}

fn find_prebuilt_lib(target_dir: &Path, lib: &str) -> Option<PathBuf> {
    let build_dir = target_dir.join("build");
    let entries = std::fs::read_dir(&build_dir).ok()?;
    for entry in entries.flatten() {
        if !entry.file_name().to_string_lossy().starts_with("moonshine-sys") {
            continue;
        }
        // <hash>/out/moonshine-prebuilt/<pkg>/lib/<lib>
        let Ok(hash_dirs) = std::fs::read_dir(entry.path()) else {
            continue;
        };
        for hash_dir in hash_dirs.flatten() {
            let prebuilt = hash_dir.path().join("out/moonshine-prebuilt");
            let Ok(pkgs) = std::fs::read_dir(&prebuilt) else {
                continue;
            };
            for pkg in pkgs.flatten() {
                let candidate = pkg.path().join("lib").join(lib);
                if candidate.exists() {
                    return Some(candidate);
                }
            }
        }
    }
    None
}

fn copy_if_newer(source: &Path, destination: &Path) {
    if let Some(parent) = destination.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let needs_copy = match (std::fs::metadata(source), std::fs::metadata(destination)) {
        (Ok(src), Ok(dst)) => match (src.modified(), dst.modified()) {
            (Ok(src_time), Ok(dst_time)) => src_time > dst_time,
            _ => true,
        },
        _ => true,
    };
    if needs_copy {
        if let Err(err) = std::fs::copy(source, destination) {
            println!("cargo:warning=copy {} -> {}: {err}", source.display(), destination.display());
        }
    }
}
