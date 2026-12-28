//! Generated Faust DSP classes (one submodule per .dsp).
//! Regenerate with the bridge action "Build audio-graph DSP (Faust)"
//! (tests.d/build.toml) or `faust -lang rust dsp/<name>.dsp`.
//! All classes are named `mydsp` by the generator, hence the
//! per-file submodules.
#![allow(warnings)]

pub mod autopan {
    use crate::faust_shim::*;
    include!("autopan.rs");
}
pub mod comp {
    use crate::faust_shim::*;
    include!("comp.rs");
}
pub mod delay {
    use crate::faust_shim::*;
    include!("delay.rs");
}
pub mod distortion {
    use crate::faust_shim::*;
    include!("distortion.rs");
}
pub mod eq10 {
    use crate::faust_shim::*;
    include!("eq10.rs");
}
pub mod eq3p {
    use crate::faust_shim::*;
    include!("eq3p.rs");
}
pub mod hpf {
    use crate::faust_shim::*;
    include!("hpf.rs");
}
pub mod lpf {
    use crate::faust_shim::*;
    include!("lpf.rs");
}
pub mod rotary {
    use crate::faust_shim::*;
    include!("rotary.rs");
}
pub mod testtone {
    use crate::faust_shim::*;
    include!("testtone.rs");
}
pub mod zita {
    use crate::faust_shim::*;
    include!("zita.rs");
}
