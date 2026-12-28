# Vendored Bungee

- Upstream: https://github.com/bungee-audio-stretch/bungee
- Commit: f52feafedd8e7423982daba1a9a48f7ddfd76f85 (tag v2.4.43)
- License: MPL-2.0 (see LICENSE in this directory; Parabola Research Limited)
- Included: `bungee/` public headers, `src/` implementation,
  `submodules/pffft/` (FFT library Bungee links against),
  `ag_bungee_shim.cpp` (our C shim, MPL-2.0).
- Not included: `cmd/` (CLI demo, needs cxxopts), Eigen (system
  package `libeigen3-dev` at build time; header-only).
- Update procedure: re-clone upstream at a new tag, copy the same
  paths, update the commit line above and `BUNGEE_VERSION` in
  `crates/audio-graph/build.rs`.
