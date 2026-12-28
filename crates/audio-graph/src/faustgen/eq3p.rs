/* ------------------------------------------------------------
name: "eq3p"
Code generated with Faust 2.70.3 (https://faust.grame.fr)
Compilation options: -lang rust -ct 1 -es 1 -mcd 16 -mdd 1024 -mdy 33 -single -ftz 0
------------------------------------------------------------ */

fn mydsp_faustpower2_f(value: F32) -> F32 {
	return value * value;
}

#[cfg_attr(feature = "default-boxed", derive(default_boxed::DefaultBoxed))]
#[repr(C)]
pub struct mydsp {
	fHslider0: F32,
	fSampleRate: i32,
	fConst1: F32,
	fHslider1: F32,
	fHslider2: F32,
	fConst2: F32,
	fHslider3: F32,
	fHslider4: F32,
	fVec0: [F32;2],
	fRec4: [F32;2],
	fRec3: [F32;3],
	fHslider5: F32,
	fRec6: [F32;2],
	fRec5: [F32;3],
	fRec2: [F32;3],
	fVec1: [F32;2],
	fRec1: [F32;2],
	fRec0: [F32;3],
	fHslider6: F32,
	fRec8: [F32;2],
	fRec7: [F32;3],
}

impl FaustDsp for mydsp {
	type T = F32;
		
	fn new() -> mydsp { 
		mydsp {
			fHslider0: 0.0,
			fSampleRate: 0,
			fConst1: 0.0,
			fHslider1: 0.0,
			fHslider2: 0.0,
			fConst2: 0.0,
			fHslider3: 0.0,
			fHslider4: 0.0,
			fVec0: [0.0;2],
			fRec4: [0.0;2],
			fRec3: [0.0;3],
			fHslider5: 0.0,
			fRec6: [0.0;2],
			fRec5: [0.0;3],
			fRec2: [0.0;3],
			fVec1: [0.0;2],
			fRec1: [0.0;2],
			fRec0: [0.0;3],
			fHslider6: 0.0,
			fRec8: [0.0;2],
			fRec7: [0.0;3],
		}
	}
	fn metadata(&self, m: &mut dyn Meta) { 
		m.declare("analyzers.lib/name", r"Faust Analyzer Library");
		m.declare("analyzers.lib/version", r"1.2.0");
		m.declare("basics.lib/name", r"Faust Basic Element Library");
		m.declare("basics.lib/tabulateNd", r"Copyright (C) 2023 Bart Brouns <bart@magnetophon.nl>");
		m.declare("basics.lib/version", r"1.12.0");
		m.declare("compile_options", r"-lang rust -ct 1 -es 1 -mcd 16 -mdd 1024 -mdy 33 -single -ftz 0");
		m.declare("filename", r"eq3p.dsp");
		m.declare("filters.lib/filterbank:author", r"Julius O. Smith III");
		m.declare("filters.lib/filterbank:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/filterbank:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/fir:author", r"Julius O. Smith III");
		m.declare("filters.lib/fir:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/fir:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/highpass:author", r"Julius O. Smith III");
		m.declare("filters.lib/highpass:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/highshelf:author", r"Julius O. Smith III");
		m.declare("filters.lib/highshelf:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/highshelf:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/iir:author", r"Julius O. Smith III");
		m.declare("filters.lib/iir:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/iir:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/low_shelf:author", r"Julius O. Smith III");
		m.declare("filters.lib/low_shelf:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/low_shelf:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/lowpass0_highpass1", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/lowpass0_highpass1:author", r"Julius O. Smith III");
		m.declare("filters.lib/lowpass:author", r"Julius O. Smith III");
		m.declare("filters.lib/lowpass:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/lowpass:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/lowshelf:author", r"Julius O. Smith III");
		m.declare("filters.lib/lowshelf:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/lowshelf:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/name", r"Faust Filters Library");
		m.declare("filters.lib/peak_eq:author", r"Julius O. Smith III");
		m.declare("filters.lib/peak_eq:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/peak_eq:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/peak_eq_cq:author", r"Julius O. Smith III");
		m.declare("filters.lib/peak_eq_cq:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/peak_eq_cq:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/tf1:author", r"Julius O. Smith III");
		m.declare("filters.lib/tf1:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/tf1:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/tf1s:author", r"Julius O. Smith III");
		m.declare("filters.lib/tf1s:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/tf1s:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/tf2:author", r"Julius O. Smith III");
		m.declare("filters.lib/tf2:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/tf2:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/tf2s:author", r"Julius O. Smith III");
		m.declare("filters.lib/tf2s:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/tf2s:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/version", r"1.3.0");
		m.declare("maths.lib/author", r"GRAME");
		m.declare("maths.lib/copyright", r"GRAME");
		m.declare("maths.lib/license", r"LGPL with exception");
		m.declare("maths.lib/name", r"Faust Math Library");
		m.declare("maths.lib/version", r"2.7.0");
		m.declare("name", r"eq3p");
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
		self.fHslider0 = 8e+03;
		self.fHslider1 = 0.0;
		self.fHslider2 = 1e+03;
		self.fHslider3 = 0.9;
		self.fHslider4 = 1e+02;
		self.fHslider5 = 0.0;
		self.fHslider6 = 0.0;
	}
	fn instance_clear(&mut self) {
		for l0 in 0..2 {
			self.fVec0[l0 as usize] = 0.0;
		}
		for l1 in 0..2 {
			self.fRec4[l1 as usize] = 0.0;
		}
		for l2 in 0..3 {
			self.fRec3[l2 as usize] = 0.0;
		}
		for l3 in 0..2 {
			self.fRec6[l3 as usize] = 0.0;
		}
		for l4 in 0..3 {
			self.fRec5[l4 as usize] = 0.0;
		}
		for l5 in 0..3 {
			self.fRec2[l5 as usize] = 0.0;
		}
		for l6 in 0..2 {
			self.fVec1[l6 as usize] = 0.0;
		}
		for l7 in 0..2 {
			self.fRec1[l7 as usize] = 0.0;
		}
		for l8 in 0..3 {
			self.fRec0[l8 as usize] = 0.0;
		}
		for l9 in 0..2 {
			self.fRec8[l9 as usize] = 0.0;
		}
		for l10 in 0..3 {
			self.fRec7[l10 as usize] = 0.0;
		}
	}
	fn instance_constants(&mut self, sample_rate: i32) {
		self.fSampleRate = sample_rate;
		let mut fConst0: F32 = F32::min(1.92e+05, F32::max(1.0, (self.fSampleRate) as F32));
		self.fConst1 = 3.1415927 / fConst0;
		self.fConst2 = 6.2831855 / fConst0;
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
		ui_interface.open_vertical_box("eq3p");
		ui_interface.add_horizontal_slider("high_freq", ParamIndex(0), 8e+03, 1e+03, 2e+04, 1.0);
		ui_interface.add_horizontal_slider("high_gain", ParamIndex(1), 0.0, -15.0, 15.0, 0.1);
		ui_interface.add_horizontal_slider("low_freq", ParamIndex(2), 1e+02, 2e+01, 1e+03, 1.0);
		ui_interface.add_horizontal_slider("low_gain", ParamIndex(3), 0.0, -15.0, 15.0, 0.1);
		ui_interface.add_horizontal_slider("mid_freq", ParamIndex(4), 1e+03, 1e+02, 1e+04, 1.0);
		ui_interface.add_horizontal_slider("mid_gain", ParamIndex(5), 0.0, -15.0, 15.0, 0.1);
		ui_interface.add_horizontal_slider("mid_q", ParamIndex(6), 0.9, 0.3, 1e+01, 0.01);
		ui_interface.close_box();
	}
	
	fn get_param(&self, param: ParamIndex) -> Option<Self::T> {
		match param.0 {
			0 => Some(self.fHslider0),
			5 => Some(self.fHslider1),
			4 => Some(self.fHslider2),
			6 => Some(self.fHslider3),
			2 => Some(self.fHslider4),
			3 => Some(self.fHslider5),
			1 => Some(self.fHslider6),
			_ => None,
		}
	}
	
	fn set_param(&mut self, param: ParamIndex, value: Self::T) {
		match param.0 {
			0 => { self.fHslider0 = value }
			5 => { self.fHslider1 = value }
			4 => { self.fHslider2 = value }
			6 => { self.fHslider3 = value }
			2 => { self.fHslider4 = value }
			3 => { self.fHslider5 = value }
			1 => { self.fHslider6 = value }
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
		let mut fSlow0: F32 = F32::tan(self.fConst1 * self.fHslider0);
		let mut fSlow1: F32 = mydsp_faustpower2_f(fSlow0);
		let mut fSlow2: F32 = 2.0 * (1.0 - 1.0 / fSlow1);
		let mut fSlow3: F32 = 1.0 / fSlow0;
		let mut fSlow4: F32 = (fSlow3 + -1.0) / fSlow0 + 1.0;
		let mut fSlow5: F32 = 1.0 / ((fSlow3 + 1.0) / fSlow0 + 1.0);
		let mut fSlow6: F32 = self.fHslider1;
		let mut iSlow7: i32 = (fSlow6 > 0.0) as i32;
		let mut fSlow8: F32 = self.fHslider2;
		let mut fSlow9: F32 = self.fHslider3 * F32::sin(self.fConst2 * fSlow8);
		let mut fSlow10: F32 = self.fConst1 * (fSlow8 * F32::powf(1e+01, 0.05 * F32::abs(fSlow6)) / fSlow9);
		let mut fSlow11: F32 = self.fConst1 * (fSlow8 / fSlow9);
		let mut fSlow12: F32 = if iSlow7 != 0 {fSlow11} else {fSlow10};
		let mut fSlow13: F32 = F32::tan(self.fConst1 * fSlow8);
		let mut fSlow14: F32 = 1.0 / fSlow13;
		let mut fSlow15: F32 = fSlow14 * (fSlow14 + fSlow12) + 1.0;
		let mut fSlow16: F32 = if iSlow7 != 0 {fSlow10} else {fSlow11};
		let mut fSlow17: F32 = fSlow14 * (fSlow14 - fSlow16) + 1.0;
		let mut fSlow18: F32 = 2.0 * (1.0 - 1.0 / mydsp_faustpower2_f(fSlow13));
		let mut fSlow19: F32 = fSlow14 * (fSlow14 - fSlow12) + 1.0;
		let mut fSlow20: F32 = F32::tan(self.fConst1 * self.fHslider4);
		let mut fSlow21: F32 = 1.0 / mydsp_faustpower2_f(fSlow20);
		let mut fSlow22: F32 = 2.0 * (1.0 - fSlow21);
		let mut fSlow23: F32 = 1.0 / fSlow20;
		let mut fSlow24: F32 = (fSlow23 + -1.0) / fSlow20 + 1.0;
		let mut fSlow25: F32 = 1.0 / ((fSlow23 + 1.0) / fSlow20 + 1.0);
		let mut fSlow26: F32 = 1.0 - fSlow23;
		let mut fSlow27: F32 = 1.0 / (fSlow23 + 1.0);
		let mut fSlow28: F32 = F32::powf(1e+01, 0.05 * self.fHslider5);
		let mut fSlow29: F32 = fSlow14 * (fSlow14 + fSlow16) + 1.0;
		let mut fSlow30: F32 = 1.0 - fSlow3;
		let mut fSlow31: F32 = 1.0 / (fSlow3 + 1.0);
		let mut fSlow32: F32 = F32::powf(1e+01, 0.05 * self.fHslider6) / fSlow1;
		let zipped_iterators = inputs0.zip(outputs0);
		for (input0, output0) in zipped_iterators {
			let mut fTemp0: F32 = fSlow18 * self.fRec2[1];
			let mut fTemp1: F32 = *input0;
			self.fVec0[0] = fTemp1;
			self.fRec4[0] = -(fSlow27 * (fSlow26 * self.fRec4[1] - (fTemp1 + self.fVec0[1])));
			self.fRec3[0] = self.fRec4[0] - fSlow25 * (fSlow24 * self.fRec3[2] + fSlow22 * self.fRec3[1]);
			self.fRec6[0] = -(fSlow27 * (fSlow26 * self.fRec6[1] - fSlow23 * (fTemp1 - self.fVec0[1])));
			self.fRec5[0] = self.fRec6[0] - fSlow25 * (fSlow24 * self.fRec5[2] + fSlow22 * self.fRec5[1]);
			self.fRec2[0] = fSlow25 * (fSlow21 * (self.fRec5[2] + (self.fRec5[0] - 2.0 * self.fRec5[1])) + fSlow28 * (self.fRec3[2] + self.fRec3[0] + 2.0 * self.fRec3[1])) - (self.fRec2[2] * fSlow19 + fTemp0) / fSlow15;
			let mut fTemp2: F32 = (fTemp0 + self.fRec2[0] * fSlow29 + self.fRec2[2] * fSlow17) / fSlow15;
			self.fVec1[0] = fTemp2;
			self.fRec1[0] = -(fSlow31 * (fSlow30 * self.fRec1[1] - fSlow3 * (fTemp2 - self.fVec1[1])));
			self.fRec0[0] = self.fRec1[0] - fSlow5 * (fSlow4 * self.fRec0[2] + fSlow2 * self.fRec0[1]);
			self.fRec8[0] = -(fSlow31 * (fSlow30 * self.fRec8[1] - (fTemp2 + self.fVec1[1])));
			self.fRec7[0] = self.fRec8[0] - fSlow5 * (fSlow4 * self.fRec7[2] + fSlow2 * self.fRec7[1]);
			*output0 = fSlow5 * (self.fRec7[2] + self.fRec7[0] + 2.0 * self.fRec7[1] + fSlow32 * (self.fRec0[0] + self.fRec0[2] - 2.0 * self.fRec0[1]));
			self.fVec0[1] = self.fVec0[0];
			self.fRec4[1] = self.fRec4[0];
			self.fRec3[2] = self.fRec3[1];
			self.fRec3[1] = self.fRec3[0];
			self.fRec6[1] = self.fRec6[0];
			self.fRec5[2] = self.fRec5[1];
			self.fRec5[1] = self.fRec5[0];
			self.fRec2[2] = self.fRec2[1];
			self.fRec2[1] = self.fRec2[0];
			self.fVec1[1] = self.fVec1[0];
			self.fRec1[1] = self.fRec1[0];
			self.fRec0[2] = self.fRec0[1];
			self.fRec0[1] = self.fRec0[0];
			self.fRec8[1] = self.fRec8[0];
			self.fRec7[2] = self.fRec7[1];
			self.fRec7[1] = self.fRec7[0];
		}
	}

}

