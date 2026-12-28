//! Build script: compile vendored Bungee (C++) + pffft (C) + our C
//! shim into a static library linked into audio-graph.
//!
//! Requires Eigen headers (libeigen3-dev on Debian/Ubuntu, or
//! $EIGEN3_INCLUDE_DIR pointing at an Eigen include tree).
//! Errors out clearly if Eigen is missing (no fallback configs).

use std::path::PathBuf;

fn main() {
    let manifest_dir = PathBuf::from(std::env::var("CARGO_MANIFEST_DIR").unwrap());
    let bungee = manifest_dir.join("thirdparty/bungee");

    // Locate Eigen: $EIGEN3_INCLUDE_DIR, else pkg-config, else the
    // standard system path. Fail loudly otherwise.
    let eigen_inc = find_eigen();
    println!("cargo:rerun-if-env-changed=EIGEN3_INCLUDE_DIR");

    let mut cc = cc::Build::new();
    cc.cpp(true)
        .std("c++20")
        .opt_level(2)
        .include(&bungee)
        .include(eigen_inc)
        .include(bungee.join("submodules/pffft"))
        .define("EIGEN_DONT_PARALLELIZE", "1")
        .define("eigen_assert(...) {}", None)
        .define("BUNGEE_VERSION", "\"2.4.43\"")
        .warnings(false);
    // Bungee sources.
    let src_dir = bungee.join("src");
    let mut entries: Vec<PathBuf> = std::fs::read_dir(&src_dir)
        .expect("bungee src dir")
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.extension().map(|x| x == "cpp").unwrap_or(false))
        .collect();
    entries.sort();
    for f in entries {
        cc.file(f);
    }
    // pffft (C FFT library Bungee is built against).
    cc.file(bungee.join("submodules/pffft/pffft.c"));
    cc.file(bungee.join("submodules/pffft/fftpack.c"));
    // Our C shim (compiled last; separate Build to keep C++ std for C++ files,
    // the shim is added to the same build as C++).
    cc.file(bungee.join("ag_bungee_shim.cpp"));
    cc.compile("agbungee");

    println!("cargo:rerun-if-changed={}", bungee.display());
    println!("cargo:rustc-link-lib=stdc++");
}

fn find_eigen() -> PathBuf {
    if let Ok(d) = std::env::var("EIGEN3_INCLUDE_DIR") {
        let p = PathBuf::from(&d);
        if p.join("Eigen/Core").exists() {
            return p;
        }
        panic!("EIGEN3_INCLUDE_DIR={d} does not contain Eigen/Core");
    }
    // pkg-config eigen3
    if let Ok(out) = std::process::Command::new("pkg-config")
        .args(["--cflags", "eigen3"])
        .output()
    {
        if out.status.success() {
            let s = String::from_utf8_lossy(&out.stdout);
            for tok in s.split_whitespace() {
                if let Some(rest) = tok.strip_prefix("-I") {
                    let p = PathBuf::from(rest);
                    if p.join("Eigen/Core").exists() {
                        return p;
                    }
                }
            }
        }
    }
    for cand in ["/usr/include/eigen3", "/usr/local/include/eigen3"] {
        let p = PathBuf::from(cand);
        if p.join("Eigen/Core").exists() {
            return p;
        }
    }
    panic!(
        "Eigen headers not found. Install libeigen3-dev (apt install libeigen3-dev) \
         or set EIGEN3_INCLUDE_DIR to an Eigen include directory."
    );
}
