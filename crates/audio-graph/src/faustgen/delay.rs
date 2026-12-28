/* ------------------------------------------------------------
name: "delay"
Code generated with Faust 2.70.3 (https://faust.grame.fr)
Compilation options: -lang rust -ct 1 -es 1 -mcd 16 -mdd 1024 -mdy 33 -single -ftz 0
------------------------------------------------------------ */


#[cfg_attr(feature = "default-boxed", derive(default_boxed::DefaultBoxed))]
#[repr(C)]
pub struct mydsp {
	IOTA0: i32,
	fHslider0: F32,
	fRec1: [F32;131072],
	fHslider1: F32,
	fSampleRate: i32,
	fConst1: F32,
	fVec0: [F32;2],
	fHslider2: F32,
	fConst2: F32,
	fRec0: [F32;2],
	fHslider3: F32,
}

impl FaustDsp for mydsp {
	type T = F32;
		
	fn new() -> mydsp { 
		mydsp {
			IOTA0: 0,
			fHslider0: 0.0,
			fRec1: [0.0;131072],
			fHslider1: 0.0,
			fSampleRate: 0,
			fConst1: 0.0,
			fVec0: [0.0;2],
			fHslider2: 0.0,
			fConst2: 0.0,
			fRec0: [0.0;2],
			fHslider3: 0.0,
		}
	}
	fn metadata(&self, m: &mut dyn Meta) { 
		m.declare("basics.lib/name", r"Faust Basic Element Library");
		m.declare("basics.lib/tabulateNd", r"Copyright (C) 2023 Bart Brouns <bart@magnetophon.nl>");
		m.declare("basics.lib/version", r"1.12.0");
		m.declare("compile_options", r"-lang rust -ct 1 -es 1 -mcd 16 -mdd 1024 -mdy 33 -single -ftz 0");
		m.declare("delays.lib/name", r"Faust Delay Library");
		m.declare("delays.lib/version", r"1.1.0");
		m.declare("filename", r"delay.dsp");
		m.declare("filters.lib/lowpass0_highpass1", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/lowpass0_highpass1:author", r"Julius O. Smith III");
		m.declare("filters.lib/lowpass:author", r"Julius O. Smith III");
		m.declare("filters.lib/lowpass:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/lowpass:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/name", r"Faust Filters Library");
		m.declare("filters.lib/tf1:author", r"Julius O. Smith III");
		m.declare("filters.lib/tf1:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/tf1:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/tf1s:author", r"Julius O. Smith III");
		m.declare("filters.lib/tf1s:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/tf1s:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/version", r"1.3.0");
		m.declare("maths.lib/author", r"GRAME");
		m.declare("maths.lib/copyright", r"GRAME");
		m.declare("maths.lib/license", r"LGPL with exception");
		m.declare("maths.lib/name", r"Faust Math Library");
		m.declare("maths.lib/version", r"2.7.0");
		m.declare("name", r"delay");
		m.declare("platform.lib/name", r"Generic Platform Library");
		m.declare("platform.lib/version", r"1.3.0");
	}

	fn get_sample_rate(&self) -> i32 {
		return self.fSampleRate;
	}
	fn get_num_inputs(&self) -> i32 {
		return 1;
	}
	fn get_num_outputs(&self) -> i32 {
		return 1;
	}
	
	fn class_init(sample_rate: i32) {
	}
	fn instance_reset_params(&mut self) {
		self.fHslider0 = 0.35;
		self.fHslider1 = 2.5e+02;
		self.fHslider2 = 6e+03;
		self.fHslider3 = 0.0;
	}
	fn instance_clear(&mut self) {
		self.IOTA0 = 0;
		for l0 in 0..131072 {
			self.fRec1[l0 as usize] = 0.0;
		}
		for l1 in 0..2 {
			self.fVec0[l1 as usize] = 0.0;
		}
		for l2 in 0..2 {
			self.fRec0[l2 as usize] = 0.0;
		}
	}
	fn instance_constants(&mut self, sample_rate: i32) {
		self.fSampleRate = sample_rate;
		let mut fConst0: F32 = F32::min(1.92e+05, F32::max(1.0, (self.fSampleRate) as F32));
		self.fConst1 = 0.001 * fConst0;
		self.fConst2 = 3.1415927 / fConst0;
	}
	fn instance_init(&mut self, sample_rate: i32) {
		self.instance_constants(sample_rate);
		self.instance_reset_params();
		self.instance_clear();
	}
	fn init(&mut self, sample_rate: i32) {
		mydsp::class_init(sample_rate);
		self.instance_init(sample_rate);
	}
	
	fn build_user_interface(&self, ui_interface: &mut dyn UI<Self::T>) {
		Self::build_user_interface_static(ui_interface);
	}
	
	fn build_user_interface_static(ui_interface: &mut dyn UI<Self::T>) {
		ui_interface.open_vertical_box("delay");
		ui_interface.add_horizontal_slider("feedback", ParamIndex(0), 0.35, 0.0, 0.95, 0.01);
		ui_interface.add_horizontal_slider("level_db", ParamIndex(1), 0.0, -24.0, 12.0, 0.1);
		ui_interface.add_horizontal_slider("lp_hz", ParamIndex(2), 6e+03, 1e+02, 2e+04, 1.0);
		ui_interface.add_horizontal_slider("time_ms", ParamIndex(3), 2.5e+02, 1.0, 2e+03, 0.1);
		ui_interface.close_box();
	}
	
	fn get_param(&self, param: ParamIndex) -> Option<Self::T> {
		match param.0 {
			0 => Some(self.fHslider0),
			3 => Some(self.fHslider1),
			2 => Some(self.fHslider2),
			1 => Some(self.fHslider3),
			_ => None,
		}
	}
	
	fn set_param(&mut self, param: ParamIndex, value: Self::T) {
		match param.0 {
			0 => { self.fHslider0 = value }
			3 => { self.fHslider1 = value }
			2 => { self.fHslider2 = value }
			1 => { self.fHslider3 = value }
			_ => {}
		}
	}
	
	fn compute(&mut self, count: i32, inputs: &[&[Self::T]], outputs: &mut[&mut[Self::T]]) {
		let (inputs0) = if let [inputs0, ..] = inputs {
			let inputs0 = inputs0[..count as usize].iter();
			(inputs0)
		} else {
			panic!("wrong number of inputs");
		};
		let (outputs0) = if let [outputs0, ..] = outputs {
			let outputs0 = outputs0[..count as usize].iter_mut();
			(outputs0)
		} else {
			panic!("wrong number of outputs");
		};
		let mut fSlow0: F32 = self.fHslider0;
		let mut iSlow1: i32 = std::cmp::min(96000, std::cmp::max(0, (self.fConst1 * self.fHslider1) as i32));
		let mut fSlow2: F32 = 1.0 / F32::tan(self.fConst2 * self.fHslider2);
		let mut fSlow3: F32 = 1.0 - fSlow2;
		let mut fSlow4: F32 = 1.0 / (fSlow2 + 1.0);
		let mut fSlow5: F32 = F32::powf(1e+01, 0.05 * self.fHslider3);
		let zipped_iterators = inputs0.zip(outputs0);
		for (input0, output0) in zipped_iterators {
			self.fRec1[(self.IOTA0 & 131071) as usize] = *input0 + fSlow0 * self.fRec1[((i32::wrapping_sub(self.IOTA0, 1)) & 131071) as usize];
			let mut fTemp0: F32 = self.fRec1[((i32::wrapping_sub(self.IOTA0, iSlow1)) & 131071) as usize];
			self.fVec0[0] = fTemp0;
			self.fRec0[0] = -(fSlow4 * (fSlow3 * self.fRec0[1] - (fTemp0 + self.fVec0[1])));
			*output0 = fSlow5 * self.fRec0[0];
			self.IOTA0 = i32::wrapping_add(self.IOTA0, 1);
			self.fVec0[1] = self.fVec0[0];
			self.fRec0[1] = self.fRec0[0];
		}
	}

}

