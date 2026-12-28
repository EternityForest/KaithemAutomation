//! Minimal Faust-Rust runtime shim: the types and traits that
//! Faust's `-lang rust` backend expects generated code to find in
//! scope (`F32`, `ParamIndex`, `Meta`, `UI`, `FaustDsp`).
//!
//! We capture the UI declaration once per DSP class via `CaptureUi`
//! to build manifests (controls/meters with ranges/defaults) and to
//! map manifest symbols to Faust param indexes.

/// Faust float type.
pub type F32 = f32;

/// Parameter index (matches generated code's `param.0`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct ParamIndex(pub usize);

impl ParamIndex {
    pub fn new(i: usize) -> Self {
        ParamIndex(i)
    }
}

/// Metadata sink used by generated `metadata()`.
pub trait Meta {
    fn declare(&mut self, key: &str, value: &str);
}

/// UI declaration sink used by generated `build_user_interface`.
pub trait UI<T> {
    fn open_vertical_box(&mut self, label: &str);
    fn open_horizontal_box(&mut self, label: &str);
    fn open_tab_box(&mut self, label: &str);
    fn close_box(&mut self);
    fn add_button(&mut self, label: &str, zone: ParamIndex);
    fn add_check_button(&mut self, label: &str, zone: ParamIndex);
    fn add_horizontal_slider(&mut self, label: &str, zone: ParamIndex, init: T, min: T, max: T, step: T);
    fn add_vertical_slider(&mut self, label: &str, zone: ParamIndex, init: T, min: T, max: T, step: T);
    fn add_num_entry(&mut self, label: &str, zone: ParamIndex, init: T, min: T, max: T, step: T);
    fn add_horizontal_bargraph(&mut self, label: &str, zone: ParamIndex, min: T, max: T);
    fn add_vertical_bargraph(&mut self, label: &str, zone: ParamIndex, min: T, max: T);
}

/// DSP trait implemented by generated classes.
pub trait FaustDsp {
    type T;
    fn new() -> Self;
    fn metadata(&self, m: &mut dyn Meta);
    fn get_sample_rate(&self) -> i32;
    fn get_num_inputs(&self) -> i32;
    fn get_num_outputs(&self) -> i32;
    fn class_init(sample_rate: i32);
    fn instance_reset_params(&mut self);
    fn instance_clear(&mut self);
    fn instance_constants(&mut self, sample_rate: i32);
    fn instance_init(&mut self, sample_rate: i32);
    fn init(&mut self, sample_rate: i32);
    fn build_user_interface(&self, ui_interface: &mut dyn UI<Self::T>);
    fn build_user_interface_static(ui_interface: &mut dyn UI<Self::T>);
    fn get_param(&self, param: ParamIndex) -> Option<Self::T>;
    fn set_param(&mut self, param: ParamIndex, value: Self::T);
    fn compute(&mut self, count: i32, inputs: &[&[Self::T]], outputs: &mut [&mut [Self::T]]);
}

#[derive(Debug, Clone, PartialEq)]
pub enum WidgetKind {
    Slider,
    Button,
    CheckButton,
    NumEntry,
    Bargraph,
}

#[derive(Debug, Clone)]
pub struct CapturedControl {
    pub label: String,
    pub index: usize,
    pub kind: WidgetKind,
    pub init: f32,
    pub min: f32,
    pub max: f32,
    pub step: f32,
}

#[derive(Default)]
pub struct CaptureUi {
    pub controls: Vec<CapturedControl>,
}

impl CaptureUi {
    fn push(&mut self, label: &str, zone: ParamIndex, kind: WidgetKind, init: f32, min: f32, max: f32, step: f32) {
        // Faust labels may carry "[root]" group markers etc.; strip
        // bracket metadata for the symbol, keep remainder as label.
        let (sym, _meta) = split_faust_label(label);
        self.controls.push(CapturedControl {
            label: sym,
            index: zone.0,
            kind,
            init,
            min,
            max,
            step,
        });
    }
}

/// Faust widget labels can embed metadata like "freq[unit:Hz]".
/// Symbol = text before '[', trimmed.
pub fn split_faust_label(label: &str) -> (String, Option<String>) {
    if let Some(pos) = label.find('[') {
        let sym = label[..pos].trim().to_string();
        let meta = label[pos..].trim_matches(|c| c == '[' || c == ']').to_string();
        (sym, Some(meta))
    } else {
        (label.trim().to_string(), None)
    }
}

impl UI<F32> for CaptureUi {
    fn open_vertical_box(&mut self, _label: &str) {}
    fn open_horizontal_box(&mut self, _label: &str) {}
    fn open_tab_box(&mut self, _label: &str) {}
    fn close_box(&mut self) {}
    fn add_button(&mut self, label: &str, zone: ParamIndex) {
        self.push(label, zone, WidgetKind::Button, 0.0, 0.0, 1.0, 1.0);
    }
    fn add_check_button(&mut self, label: &str, zone: ParamIndex) {
        self.push(label, zone, WidgetKind::CheckButton, 0.0, 0.0, 1.0, 1.0);
    }
    fn add_horizontal_slider(&mut self, label: &str, zone: ParamIndex, init: F32, min: F32, max: F32, step: F32) {
        self.push(label, zone, WidgetKind::Slider, init, min, max, step);
    }
    fn add_vertical_slider(&mut self, label: &str, zone: ParamIndex, init: F32, min: F32, max: F32, step: F32) {
        self.push(label, zone, WidgetKind::Slider, init, min, max, step);
    }
    fn add_num_entry(&mut self, label: &str, zone: ParamIndex, init: F32, min: F32, max: F32, step: F32) {
        self.push(label, zone, WidgetKind::NumEntry, init, min, max, step);
    }
    fn add_horizontal_bargraph(&mut self, label: &str, zone: ParamIndex, min: F32, max: F32) {
        self.push(label, zone, WidgetKind::Bargraph, 0.0, min, max, 0.0);
    }
    fn add_vertical_bargraph(&mut self, label: &str, zone: ParamIndex, min: F32, max: F32) {
        self.push(label, zone, WidgetKind::Bargraph, 0.0, min, max, 0.0);
    }
}

/// Null Meta sink.
pub struct NullMeta;
impl Meta for NullMeta {
    fn declare(&mut self, _key: &str, _value: &str) {}
}
