/* ------------------------------------------------------------
name: "rotary"
Code generated with Faust 2.70.3 (https://faust.grame.fr)
Compilation options: -lang rust -ct 1 -es 1 -mcd 16 -mdd 1024 -mdy 33 -single -ftz 0
------------------------------------------------------------ */


#[cfg_attr(feature = "default-boxed", derive(default_boxed::DefaultBoxed))]
#[repr(C)]
pub struct mydsp {
	fVec0: [F32;2],
	iVec1: [i32;2],
	IOTA0: i32,
	fHslider0: F32,
	fSampleRate: i32,
	fConst0: F32,
	fConst1: F32,
	fRec0: [F32;2048],
	fHslider1: F32,
	fConst2: F32,
	fRec1: [F32;2],
	fConst3: F32,
	fHslider2: F32,
	fConst4: F32,
	fHslider3: F32,
	fRec2: [F32;2048],
}

impl FaustDsp for mydsp {
	type T = F32;
		
	fn new() -> mydsp { 
		mydsp {
			fVec0: [0.0;2],
			iVec1: [0;2],
			IOTA0: 0,
			fHslider0: 0.0,
			fSampleRate: 0,
			fConst0: 0.0,
			fConst1: 0.0,
			fRec0: [0.0;2048],
			fHslider1: 0.0,
			fConst2: 0.0,
			fRec1: [0.0;2],
			fConst3: 0.0,
			fHslider2: 0.0,
			fConst4: 0.0,
			fHslider3: 0.0,
			fRec2: [0.0;2048],
		}
	}
	fn metadata(&self, m: &mut dyn Meta) { 
		m.declare("basics.lib/name", r"Faust Basic Element Library");
		m.declare("basics.lib/tabulateNd", r"Copyright (C) 2023 Bart Brouns <bart@magnetophon.nl>");
		m.declare("basics.lib/version", r"1.12.0");
		m.declare("compile_options", r"-lang rust -ct 1 -es 1 -mcd 16 -mdd 1024 -mdy 33 -single -ftz 0");
		m.declare("delays.lib/name", r"Faust Delay Library");
		m.declare("delays.lib/version", r"1.1.0");
		m.declare("filename", r"rotary.dsp");
		m.declare("filters.lib/highpass:author", r"Julius O. Smith III");
		m.declare("filters.lib/highpass:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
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
		m.declare("name", r"rotary");
		m.declare("oscillators.lib/name", r"Faust Oscillator Library");
		m.declare("oscillators.lib/version", r"1.5.0");
		m.declare("platform.lib/name", r"Generic Platform Library");
		m.declare("platform.lib/version", r"1.3.0");
	}

	fn get_sample_rate(&self) -> i32 {
		return self.fSampleRate;
	}
	fn get_num_inputs(&self) -> i32 {
		return 2;
	}
	fn get_num_outputs(&self) -> i32 {
		return 2;
	}
	
	fn class_init(sample_rate: i32) {
	}
	fn instance_reset_params(&mut self) {
		self.fHslider0 = 8e+02;
		self.fHslider1 = 6.0;
		self.fHslider2 = 1.5;
		self.fHslider3 = 0.0;
	}
	fn instance_clear(&mut self) {
		for l0 in 0..2 {
			self.fVec0[l0 as usize] = 0.0;
		}
		for l1 in 0..2 {
			self.iVec1[l1 as usize] = 0;
		}
		self.IOTA0 = 0;
		for l2 in 0..2048 {
			self.fRec0[l2 as usize] = 0.0;
		}
		for l3 in 0..2 {
			self.fRec1[l3 as usize] = 0.0;
		}
		for l4 in 0..2048 {
			self.fRec2[l4 as usize] = 0.0;
		}
	}
	fn instance_constants(&mut self, sample_rate: i32) {
		self.fSampleRate = sample_rate;
		self.fConst0 = F32::min(1.92e+05, F32::max(1.0, (self.fSampleRate) as F32));
		self.fConst1 = 3.1415927 / self.fConst0;
		self.fConst2 = 1.0 / self.fConst0;
		self.fConst3 = 6.2831855 * self.fConst0;
		self.fConst4 = 0.0005 * self.fConst0;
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
		ui_interface.open_vertical_box("rotary");
		ui_interface.add_horizontal_slider("depth_ms", ParamIndex(0), 1.5, 0.0, 8.0, 0.1);
		ui_interface.add_horizontal_slider("level_db", ParamIndex(1), 0.0, -24.0, 12.0, 0.1);
		ui_interface.add_horizontal_slider("mix_hz", ParamIndex(2), 8e+02, 1e+02, 4e+03, 1.0);
		ui_interface.add_horizontal_slider("speed_hz", ParamIndex(3), 6.0, 0.5, 12.0, 0.1);
		ui_interface.close_box();
	}
	
	fn get_param(&self, param: ParamIndex) -> Option<Self::T> {
		match param.0 {
			2 => Some(self.fHslider0),
			3 => Some(self.fHslider1),
			0 => Some(self.fHslider2),
			1 => Some(self.fHslider3),
			_ => None,
		}
	}
	
	fn set_param(&mut self, param: ParamIndex, value: Self::T) {
		match param.0 {
			2 => { self.fHslider0 = value }
			3 => { self.fHslider1 = value }
			0 => { self.fHslider2 = value }
			1 => { self.fHslider3 = value }
			_ => {}
		}
	}
	
	fn compute(&mut self, count: i32, inputs: &[&[Self::T]], outputs: &mut[&mut[Self::T]]) {
		let (inputs0, inputs1) = if let [inputs0, inputs1, ..] = inputs {
			let inputs0 = inputs0[..count as usize].iter();
			let inputs1 = inputs1[..count as usize].iter();
			(inputs0, inputs1)
		} else {
			panic!("wrong number of inputs");
		};
		let (outputs0, outputs1) = if let [outputs0, outputs1, ..] = outputs {
			let outputs0 = outputs0[..count as usize].iter_mut();
			let outputs1 = outputs1[..count as usize].iter_mut();
			(outputs0, outputs1)
		} else {
			panic!("wrong number of outputs");
		};
		let mut fSlow0: F32 = 1.0 / F32::tan(self.fConst1 * self.fHslider0);
		let mut fSlow1: F32 = 1.0 - fSlow0;
		let mut fSlow2: F32 = 1.0 / (fSlow0 + 1.0);
		let mut fSlow3: F32 = self.fConst2 * self.fHslider1;
		let mut fSlow4: F32 = self.fConst4 * self.fHslider2;
		let mut fSlow5: F32 = F32::powf(1e+01, 0.05 * self.fHslider3);
		let zipped_iterators = inputs0.zip(inputs1).zip(outputs0).zip(outputs1);
		for (((input0, input1), output0), output1) in zipped_iterators {
			let mut fTemp0: F32 = *input0 + *input1;
			self.fVec0[0] = fTemp0;
			self.iVec1[0] = 1;
			self.fRec0[(self.IOTA0 & 2047) as usize] = -(fSlow2 * (fSlow1 * self.fRec0[((i32::wrapping_sub(self.IOTA0, 1)) & 2047) as usize] - (fTemp0 + self.fVec0[1])));
			let mut fTemp1: F32 = if i32::wrapping_sub(1, self.iVec1[1]) != 0 {0.0} else {fSlow3 + self.fRec1[1]};
			self.fRec1[0] = fTemp1 - F32::floor(fTemp1);
			*output0 = fSlow5 * self.fRec0[((i32::wrapping_sub(self.IOTA0, std::cmp::min(4096, std::cmp::max(0, (fSlow4 * (F32::sin(self.fConst3 * self.fRec1[0]) + 1.0)) as i32)))) & 2047) as usize];
			self.fRec2[(self.IOTA0 & 2047) as usize] = -(fSlow2 * (fSlow1 * self.fRec2[((i32::wrapping_sub(self.IOTA0, 1)) & 2047) as usize] - fSlow0 * (fTemp0 - self.fVec0[1])));
			*output1 = fSlow5 * self.fRec2[((i32::wrapping_sub(self.IOTA0, std::cmp::min(4096, std::cmp::max(0, (fSlow4 * (F32::sin(6.2831855 * (self.fConst0 * self.fRec1[0] + 0.25)) + 1.0)) as i32)))) & 2047) as usize];
			self.fVec0[1] = self.fVec0[0];
			self.iVec1[1] = self.iVec1[0];
			self.IOTA0 = i32::wrapping_add(self.IOTA0, 1);
			self.fRec1[1] = self.fRec1[0];
		}
	}

}

