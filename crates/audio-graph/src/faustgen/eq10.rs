/* ------------------------------------------------------------
name: "eq10"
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
	fHslider1: F32,
	fSampleRate: i32,
	fConst1: F32,
	fConst4: F32,
	fConst5: F32,
	fHslider2: F32,
	fConst6: F32,
	fConst9: F32,
	fConst10: F32,
	fHslider3: F32,
	fConst11: F32,
	fConst14: F32,
	fConst15: F32,
	fHslider4: F32,
	fConst16: F32,
	fConst19: F32,
	fConst20: F32,
	fHslider5: F32,
	fConst21: F32,
	fConst24: F32,
	fConst25: F32,
	fHslider6: F32,
	fConst26: F32,
	fConst29: F32,
	fConst30: F32,
	fHslider7: F32,
	fConst31: F32,
	fConst34: F32,
	fConst35: F32,
	fHslider8: F32,
	fConst36: F32,
	fConst38: F32,
	fConst39: F32,
	fHslider9: F32,
	fConst40: F32,
	fConst43: F32,
	fConst44: F32,
	fHslider10: F32,
	fConst45: F32,
	fConst47: F32,
	fConst48: F32,
	fRec9: [F32;3],
	fRec8: [F32;3],
	fRec7: [F32;3],
	fRec6: [F32;3],
	fRec5: [F32;3],
	fRec4: [F32;3],
	fRec3: [F32;3],
	fRec2: [F32;3],
	fRec1: [F32;3],
	fRec0: [F32;3],
	fHslider11: F32,
}

impl FaustDsp for mydsp {
	type T = F32;
		
	fn new() -> mydsp { 
		mydsp {
			fHslider0: 0.0,
			fHslider1: 0.0,
			fSampleRate: 0,
			fConst1: 0.0,
			fConst4: 0.0,
			fConst5: 0.0,
			fHslider2: 0.0,
			fConst6: 0.0,
			fConst9: 0.0,
			fConst10: 0.0,
			fHslider3: 0.0,
			fConst11: 0.0,
			fConst14: 0.0,
			fConst15: 0.0,
			fHslider4: 0.0,
			fConst16: 0.0,
			fConst19: 0.0,
			fConst20: 0.0,
			fHslider5: 0.0,
			fConst21: 0.0,
			fConst24: 0.0,
			fConst25: 0.0,
			fHslider6: 0.0,
			fConst26: 0.0,
			fConst29: 0.0,
			fConst30: 0.0,
			fHslider7: 0.0,
			fConst31: 0.0,
			fConst34: 0.0,
			fConst35: 0.0,
			fHslider8: 0.0,
			fConst36: 0.0,
			fConst38: 0.0,
			fConst39: 0.0,
			fHslider9: 0.0,
			fConst40: 0.0,
			fConst43: 0.0,
			fConst44: 0.0,
			fHslider10: 0.0,
			fConst45: 0.0,
			fConst47: 0.0,
			fConst48: 0.0,
			fRec9: [0.0;3],
			fRec8: [0.0;3],
			fRec7: [0.0;3],
			fRec6: [0.0;3],
			fRec5: [0.0;3],
			fRec4: [0.0;3],
			fRec3: [0.0;3],
			fRec2: [0.0;3],
			fRec1: [0.0;3],
			fRec0: [0.0;3],
			fHslider11: 0.0,
		}
	}
	fn metadata(&self, m: &mut dyn Meta) { 
		m.declare("basics.lib/name", r"Faust Basic Element Library");
		m.declare("basics.lib/tabulateNd", r"Copyright (C) 2023 Bart Brouns <bart@magnetophon.nl>");
		m.declare("basics.lib/version", r"1.12.0");
		m.declare("compile_options", r"-lang rust -ct 1 -es 1 -mcd 16 -mdd 1024 -mdy 33 -single -ftz 0");
		m.declare("filename", r"eq10.dsp");
		m.declare("filters.lib/fir:author", r"Julius O. Smith III");
		m.declare("filters.lib/fir:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/fir:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/iir:author", r"Julius O. Smith III");
		m.declare("filters.lib/iir:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/iir:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/lowpass0_highpass1", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/name", r"Faust Filters Library");
		m.declare("filters.lib/peak_eq:author", r"Julius O. Smith III");
		m.declare("filters.lib/peak_eq:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/peak_eq:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/peak_eq_cq:author", r"Julius O. Smith III");
		m.declare("filters.lib/peak_eq_cq:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/peak_eq_cq:license", r"MIT-style STK-4.3 license");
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
		m.declare("name", r"eq10");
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
		self.fHslider0 = 0.0;
		self.fHslider1 = 1.4;
		self.fHslider2 = 0.0;
		self.fHslider3 = 0.0;
		self.fHslider4 = 0.0;
		self.fHslider5 = 0.0;
		self.fHslider6 = 0.0;
		self.fHslider7 = 0.0;
		self.fHslider8 = 0.0;
		self.fHslider9 = 0.0;
		self.fHslider10 = 0.0;
		self.fHslider11 = 0.0;
	}
	fn instance_clear(&mut self) {
		for l0 in 0..3 {
			self.fRec9[l0 as usize] = 0.0;
		}
		for l1 in 0..3 {
			self.fRec8[l1 as usize] = 0.0;
		}
		for l2 in 0..3 {
			self.fRec7[l2 as usize] = 0.0;
		}
		for l3 in 0..3 {
			self.fRec6[l3 as usize] = 0.0;
		}
		for l4 in 0..3 {
			self.fRec5[l4 as usize] = 0.0;
		}
		for l5 in 0..3 {
			self.fRec4[l5 as usize] = 0.0;
		}
		for l6 in 0..3 {
			self.fRec3[l6 as usize] = 0.0;
		}
		for l7 in 0..3 {
			self.fRec2[l7 as usize] = 0.0;
		}
		for l8 in 0..3 {
			self.fRec1[l8 as usize] = 0.0;
		}
		for l9 in 0..3 {
			self.fRec0[l9 as usize] = 0.0;
		}
	}
	fn instance_constants(&mut self, sample_rate: i32) {
		self.fSampleRate = sample_rate;
		let mut fConst0: F32 = F32::min(1.92e+05, F32::max(1.0, (self.fSampleRate) as F32));
		self.fConst1 = 50265.484 / (fConst0 * F32::sin(100530.97 / fConst0));
		let mut fConst2: F32 = 50265.484 / fConst0;
		let mut fConst3: F32 = F32::tan(fConst2);
		self.fConst4 = 1.0 / fConst3;
		self.fConst5 = 2.0 * (1.0 - 1.0 / mydsp_faustpower2_f(fConst3));
		self.fConst6 = 25132.742 / (fConst0 * F32::sin(fConst2));
		let mut fConst7: F32 = 25132.742 / fConst0;
		let mut fConst8: F32 = F32::tan(fConst7);
		self.fConst9 = 1.0 / fConst8;
		self.fConst10 = 2.0 * (1.0 - 1.0 / mydsp_faustpower2_f(fConst8));
		self.fConst11 = 12566.371 / (fConst0 * F32::sin(fConst7));
		let mut fConst12: F32 = 12566.371 / fConst0;
		let mut fConst13: F32 = F32::tan(fConst12);
		self.fConst14 = 1.0 / fConst13;
		self.fConst15 = 2.0 * (1.0 - 1.0 / mydsp_faustpower2_f(fConst13));
		self.fConst16 = 6283.1855 / (fConst0 * F32::sin(fConst12));
		let mut fConst17: F32 = 6283.1855 / fConst0;
		let mut fConst18: F32 = F32::tan(fConst17);
		self.fConst19 = 1.0 / fConst18;
		self.fConst20 = 2.0 * (1.0 - 1.0 / mydsp_faustpower2_f(fConst18));
		self.fConst21 = 3141.5928 / (fConst0 * F32::sin(fConst17));
		let mut fConst22: F32 = 3141.5928 / fConst0;
		let mut fConst23: F32 = F32::tan(fConst22);
		self.fConst24 = 1.0 / fConst23;
		self.fConst25 = 2.0 * (1.0 - 1.0 / mydsp_faustpower2_f(fConst23));
		self.fConst26 = 1570.7964 / (fConst0 * F32::sin(fConst22));
		let mut fConst27: F32 = 1570.7964 / fConst0;
		let mut fConst28: F32 = F32::tan(fConst27);
		self.fConst29 = 1.0 / fConst28;
		self.fConst30 = 2.0 * (1.0 - 1.0 / mydsp_faustpower2_f(fConst28));
		self.fConst31 = 785.3982 / (fConst0 * F32::sin(fConst27));
		let mut fConst32: F32 = 785.3982 / fConst0;
		let mut fConst33: F32 = F32::tan(fConst32);
		self.fConst34 = 1.0 / fConst33;
		self.fConst35 = 2.0 * (1.0 - 1.0 / mydsp_faustpower2_f(fConst33));
		self.fConst36 = 392.6991 / (fConst0 * F32::sin(fConst32));
		let mut fConst37: F32 = F32::tan(392.6991 / fConst0);
		self.fConst38 = 1.0 / fConst37;
		self.fConst39 = 2.0 * (1.0 - 1.0 / mydsp_faustpower2_f(fConst37));
		self.fConst40 = 197.92033 / (fConst0 * F32::sin(395.84067 / fConst0));
		let mut fConst41: F32 = 197.92033 / fConst0;
		let mut fConst42: F32 = F32::tan(fConst41);
		self.fConst43 = 1.0 / fConst42;
		self.fConst44 = 2.0 * (1.0 - 1.0 / mydsp_faustpower2_f(fConst42));
		self.fConst45 = 98.96017 / (fConst0 * F32::sin(fConst41));
		let mut fConst46: F32 = F32::tan(98.96017 / fConst0);
		self.fConst47 = 1.0 / fConst46;
		self.fConst48 = 2.0 * (1.0 - 1.0 / mydsp_faustpower2_f(fConst46));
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
		ui_interface.open_vertical_box("eq10");
		ui_interface.add_horizontal_slider("g1", ParamIndex(0), 0.0, -12.0, 12.0, 0.1);
		ui_interface.add_horizontal_slider("g10", ParamIndex(1), 0.0, -12.0, 12.0, 0.1);
		ui_interface.add_horizontal_slider("g2", ParamIndex(2), 0.0, -12.0, 12.0, 0.1);
		ui_interface.add_horizontal_slider("g3", ParamIndex(3), 0.0, -12.0, 12.0, 0.1);
		ui_interface.add_horizontal_slider("g4", ParamIndex(4), 0.0, -12.0, 12.0, 0.1);
		ui_interface.add_horizontal_slider("g5", ParamIndex(5), 0.0, -12.0, 12.0, 0.1);
		ui_interface.add_horizontal_slider("g6", ParamIndex(6), 0.0, -12.0, 12.0, 0.1);
		ui_interface.add_horizontal_slider("g7", ParamIndex(7), 0.0, -12.0, 12.0, 0.1);
		ui_interface.add_horizontal_slider("g8", ParamIndex(8), 0.0, -12.0, 12.0, 0.1);
		ui_interface.add_horizontal_slider("g9", ParamIndex(9), 0.0, -12.0, 12.0, 0.1);
		ui_interface.add_horizontal_slider("level_db", ParamIndex(10), 0.0, -12.0, 12.0, 0.1);
		ui_interface.add_horizontal_slider("q", ParamIndex(11), 1.4, 0.5, 4.0, 0.01);
		ui_interface.close_box();
	}
	
	fn get_param(&self, param: ParamIndex) -> Option<Self::T> {
		match param.0 {
			1 => Some(self.fHslider0),
			11 => Some(self.fHslider1),
			0 => Some(self.fHslider10),
			10 => Some(self.fHslider11),
			9 => Some(self.fHslider2),
			8 => Some(self.fHslider3),
			7 => Some(self.fHslider4),
			6 => Some(self.fHslider5),
			5 => Some(self.fHslider6),
			4 => Some(self.fHslider7),
			3 => Some(self.fHslider8),
			2 => Some(self.fHslider9),
			_ => None,
		}
	}
	
	fn set_param(&mut self, param: ParamIndex, value: Self::T) {
		match param.0 {
			1 => { self.fHslider0 = value }
			11 => { self.fHslider1 = value }
			0 => { self.fHslider10 = value }
			10 => { self.fHslider11 = value }
			9 => { self.fHslider2 = value }
			8 => { self.fHslider3 = value }
			7 => { self.fHslider4 = value }
			6 => { self.fHslider5 = value }
			5 => { self.fHslider6 = value }
			4 => { self.fHslider7 = value }
			3 => { self.fHslider8 = value }
			2 => { self.fHslider9 = value }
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
		let mut iSlow1: i32 = (fSlow0 > 0.0) as i32;
		let mut fSlow2: F32 = self.fHslider1;
		let mut fSlow3: F32 = self.fConst1 * (F32::powf(1e+01, 0.05 * F32::abs(fSlow0)) / fSlow2);
		let mut fSlow4: F32 = self.fConst1 / fSlow2;
		let mut fSlow5: F32 = if iSlow1 != 0 {fSlow4} else {fSlow3};
		let mut fSlow6: F32 = self.fConst4 * (self.fConst4 + fSlow5) + 1.0;
		let mut fSlow7: F32 = if iSlow1 != 0 {fSlow3} else {fSlow4};
		let mut fSlow8: F32 = self.fConst4 * (self.fConst4 - fSlow7) + 1.0;
		let mut fSlow9: F32 = self.fConst4 * (self.fConst4 - fSlow5) + 1.0;
		let mut fSlow10: F32 = self.fHslider2;
		let mut iSlow11: i32 = (fSlow10 > 0.0) as i32;
		let mut fSlow12: F32 = self.fConst6 * (F32::powf(1e+01, 0.05 * F32::abs(fSlow10)) / fSlow2);
		let mut fSlow13: F32 = self.fConst6 / fSlow2;
		let mut fSlow14: F32 = if iSlow11 != 0 {fSlow13} else {fSlow12};
		let mut fSlow15: F32 = self.fConst9 * (self.fConst9 + fSlow14) + 1.0;
		let mut fSlow16: F32 = if iSlow11 != 0 {fSlow12} else {fSlow13};
		let mut fSlow17: F32 = self.fConst9 * (self.fConst9 - fSlow16) + 1.0;
		let mut fSlow18: F32 = self.fConst9 * (self.fConst9 - fSlow14) + 1.0;
		let mut fSlow19: F32 = self.fHslider3;
		let mut iSlow20: i32 = (fSlow19 > 0.0) as i32;
		let mut fSlow21: F32 = self.fConst11 * (F32::powf(1e+01, 0.05 * F32::abs(fSlow19)) / fSlow2);
		let mut fSlow22: F32 = self.fConst11 / fSlow2;
		let mut fSlow23: F32 = if iSlow20 != 0 {fSlow22} else {fSlow21};
		let mut fSlow24: F32 = self.fConst14 * (self.fConst14 + fSlow23) + 1.0;
		let mut fSlow25: F32 = if iSlow20 != 0 {fSlow21} else {fSlow22};
		let mut fSlow26: F32 = self.fConst14 * (self.fConst14 - fSlow25) + 1.0;
		let mut fSlow27: F32 = self.fConst14 * (self.fConst14 - fSlow23) + 1.0;
		let mut fSlow28: F32 = self.fHslider4;
		let mut iSlow29: i32 = (fSlow28 > 0.0) as i32;
		let mut fSlow30: F32 = self.fConst16 * (F32::powf(1e+01, 0.05 * F32::abs(fSlow28)) / fSlow2);
		let mut fSlow31: F32 = self.fConst16 / fSlow2;
		let mut fSlow32: F32 = if iSlow29 != 0 {fSlow31} else {fSlow30};
		let mut fSlow33: F32 = self.fConst19 * (self.fConst19 + fSlow32) + 1.0;
		let mut fSlow34: F32 = if iSlow29 != 0 {fSlow30} else {fSlow31};
		let mut fSlow35: F32 = self.fConst19 * (self.fConst19 - fSlow34) + 1.0;
		let mut fSlow36: F32 = self.fConst19 * (self.fConst19 - fSlow32) + 1.0;
		let mut fSlow37: F32 = self.fHslider5;
		let mut iSlow38: i32 = (fSlow37 > 0.0) as i32;
		let mut fSlow39: F32 = self.fConst21 * (F32::powf(1e+01, 0.05 * F32::abs(fSlow37)) / fSlow2);
		let mut fSlow40: F32 = self.fConst21 / fSlow2;
		let mut fSlow41: F32 = if iSlow38 != 0 {fSlow40} else {fSlow39};
		let mut fSlow42: F32 = self.fConst24 * (self.fConst24 + fSlow41) + 1.0;
		let mut fSlow43: F32 = if iSlow38 != 0 {fSlow39} else {fSlow40};
		let mut fSlow44: F32 = self.fConst24 * (self.fConst24 - fSlow43) + 1.0;
		let mut fSlow45: F32 = self.fConst24 * (self.fConst24 - fSlow41) + 1.0;
		let mut fSlow46: F32 = self.fHslider6;
		let mut iSlow47: i32 = (fSlow46 > 0.0) as i32;
		let mut fSlow48: F32 = self.fConst26 * (F32::powf(1e+01, 0.05 * F32::abs(fSlow46)) / fSlow2);
		let mut fSlow49: F32 = self.fConst26 / fSlow2;
		let mut fSlow50: F32 = if iSlow47 != 0 {fSlow49} else {fSlow48};
		let mut fSlow51: F32 = self.fConst29 * (self.fConst29 + fSlow50) + 1.0;
		let mut fSlow52: F32 = if iSlow47 != 0 {fSlow48} else {fSlow49};
		let mut fSlow53: F32 = self.fConst29 * (self.fConst29 - fSlow52) + 1.0;
		let mut fSlow54: F32 = self.fConst29 * (self.fConst29 - fSlow50) + 1.0;
		let mut fSlow55: F32 = self.fHslider7;
		let mut iSlow56: i32 = (fSlow55 > 0.0) as i32;
		let mut fSlow57: F32 = self.fConst31 * (F32::powf(1e+01, 0.05 * F32::abs(fSlow55)) / fSlow2);
		let mut fSlow58: F32 = self.fConst31 / fSlow2;
		let mut fSlow59: F32 = if iSlow56 != 0 {fSlow58} else {fSlow57};
		let mut fSlow60: F32 = self.fConst34 * (self.fConst34 + fSlow59) + 1.0;
		let mut fSlow61: F32 = if iSlow56 != 0 {fSlow57} else {fSlow58};
		let mut fSlow62: F32 = self.fConst34 * (self.fConst34 - fSlow61) + 1.0;
		let mut fSlow63: F32 = self.fConst34 * (self.fConst34 - fSlow59) + 1.0;
		let mut fSlow64: F32 = self.fHslider8;
		let mut iSlow65: i32 = (fSlow64 > 0.0) as i32;
		let mut fSlow66: F32 = self.fConst36 * (F32::powf(1e+01, 0.05 * F32::abs(fSlow64)) / fSlow2);
		let mut fSlow67: F32 = self.fConst36 / fSlow2;
		let mut fSlow68: F32 = if iSlow65 != 0 {fSlow67} else {fSlow66};
		let mut fSlow69: F32 = self.fConst38 * (self.fConst38 + fSlow68) + 1.0;
		let mut fSlow70: F32 = if iSlow65 != 0 {fSlow66} else {fSlow67};
		let mut fSlow71: F32 = self.fConst38 * (self.fConst38 - fSlow70) + 1.0;
		let mut fSlow72: F32 = self.fConst38 * (self.fConst38 - fSlow68) + 1.0;
		let mut fSlow73: F32 = self.fHslider9;
		let mut iSlow74: i32 = (fSlow73 > 0.0) as i32;
		let mut fSlow75: F32 = self.fConst40 * (F32::powf(1e+01, 0.05 * F32::abs(fSlow73)) / fSlow2);
		let mut fSlow76: F32 = self.fConst40 / fSlow2;
		let mut fSlow77: F32 = if iSlow74 != 0 {fSlow76} else {fSlow75};
		let mut fSlow78: F32 = self.fConst43 * (self.fConst43 + fSlow77) + 1.0;
		let mut fSlow79: F32 = if iSlow74 != 0 {fSlow75} else {fSlow76};
		let mut fSlow80: F32 = self.fConst43 * (self.fConst43 - fSlow79) + 1.0;
		let mut fSlow81: F32 = self.fConst43 * (self.fConst43 - fSlow77) + 1.0;
		let mut fSlow82: F32 = self.fHslider10;
		let mut iSlow83: i32 = (fSlow82 > 0.0) as i32;
		let mut fSlow84: F32 = self.fConst45 * (F32::powf(1e+01, 0.05 * F32::abs(fSlow82)) / fSlow2);
		let mut fSlow85: F32 = self.fConst45 / fSlow2;
		let mut fSlow86: F32 = if iSlow83 != 0 {fSlow85} else {fSlow84};
		let mut fSlow87: F32 = self.fConst47 * (self.fConst47 + fSlow86) + 1.0;
		let mut fSlow88: F32 = if iSlow83 != 0 {fSlow84} else {fSlow85};
		let mut fSlow89: F32 = self.fConst47 * (self.fConst47 - fSlow88) + 1.0;
		let mut fSlow90: F32 = self.fConst47 * (self.fConst47 - fSlow86) + 1.0;
		let mut fSlow91: F32 = self.fConst47 * (self.fConst47 + fSlow88) + 1.0;
		let mut fSlow92: F32 = self.fConst43 * (self.fConst43 + fSlow79) + 1.0;
		let mut fSlow93: F32 = self.fConst38 * (self.fConst38 + fSlow70) + 1.0;
		let mut fSlow94: F32 = self.fConst34 * (self.fConst34 + fSlow61) + 1.0;
		let mut fSlow95: F32 = self.fConst29 * (self.fConst29 + fSlow52) + 1.0;
		let mut fSlow96: F32 = self.fConst24 * (self.fConst24 + fSlow43) + 1.0;
		let mut fSlow97: F32 = self.fConst19 * (self.fConst19 + fSlow34) + 1.0;
		let mut fSlow98: F32 = self.fConst14 * (self.fConst14 + fSlow25) + 1.0;
		let mut fSlow99: F32 = self.fConst9 * (self.fConst9 + fSlow16) + 1.0;
		let mut fSlow100: F32 = self.fConst4 * (self.fConst4 + fSlow7) + 1.0;
		let mut fSlow101: F32 = F32::powf(1e+01, 0.05 * self.fHslider11);
		let zipped_iterators = inputs0.zip(outputs0);
		for (input0, output0) in zipped_iterators {
			let mut fTemp0: F32 = self.fConst5 * self.fRec0[1];
			let mut fTemp1: F32 = self.fConst10 * self.fRec1[1];
			let mut fTemp2: F32 = self.fConst15 * self.fRec2[1];
			let mut fTemp3: F32 = self.fConst20 * self.fRec3[1];
			let mut fTemp4: F32 = self.fConst25 * self.fRec4[1];
			let mut fTemp5: F32 = self.fConst30 * self.fRec5[1];
			let mut fTemp6: F32 = self.fConst35 * self.fRec6[1];
			let mut fTemp7: F32 = self.fConst39 * self.fRec7[1];
			let mut fTemp8: F32 = self.fConst44 * self.fRec8[1];
			let mut fTemp9: F32 = self.fConst48 * self.fRec9[1];
			self.fRec9[0] = *input0 - (self.fRec9[2] * fSlow90 + fTemp9) / fSlow87;
			self.fRec8[0] = (fTemp9 + self.fRec9[0] * fSlow91 + self.fRec9[2] * fSlow89) / fSlow87 - (self.fRec8[2] * fSlow81 + fTemp8) / fSlow78;
			self.fRec7[0] = (fTemp8 + self.fRec8[0] * fSlow92 + self.fRec8[2] * fSlow80) / fSlow78 - (self.fRec7[2] * fSlow72 + fTemp7) / fSlow69;
			self.fRec6[0] = (fTemp7 + self.fRec7[0] * fSlow93 + self.fRec7[2] * fSlow71) / fSlow69 - (self.fRec6[2] * fSlow63 + fTemp6) / fSlow60;
			self.fRec5[0] = (fTemp6 + self.fRec6[0] * fSlow94 + self.fRec6[2] * fSlow62) / fSlow60 - (self.fRec5[2] * fSlow54 + fTemp5) / fSlow51;
			self.fRec4[0] = (fTemp5 + self.fRec5[0] * fSlow95 + self.fRec5[2] * fSlow53) / fSlow51 - (self.fRec4[2] * fSlow45 + fTemp4) / fSlow42;
			self.fRec3[0] = (fTemp4 + self.fRec4[0] * fSlow96 + self.fRec4[2] * fSlow44) / fSlow42 - (self.fRec3[2] * fSlow36 + fTemp3) / fSlow33;
			self.fRec2[0] = (fTemp3 + self.fRec3[0] * fSlow97 + self.fRec3[2] * fSlow35) / fSlow33 - (self.fRec2[2] * fSlow27 + fTemp2) / fSlow24;
			self.fRec1[0] = (fTemp2 + self.fRec2[0] * fSlow98 + self.fRec2[2] * fSlow26) / fSlow24 - (self.fRec1[2] * fSlow18 + fTemp1) / fSlow15;
			self.fRec0[0] = (fTemp1 + self.fRec1[0] * fSlow99 + self.fRec1[2] * fSlow17) / fSlow15 - (self.fRec0[2] * fSlow9 + fTemp0) / fSlow6;
			*output0 = fSlow101 * ((fTemp0 + self.fRec0[0] * fSlow100 + self.fRec0[2] * fSlow8) / fSlow6);
			self.fRec9[2] = self.fRec9[1];
			self.fRec9[1] = self.fRec9[0];
			self.fRec8[2] = self.fRec8[1];
			self.fRec8[1] = self.fRec8[0];
			self.fRec7[2] = self.fRec7[1];
			self.fRec7[1] = self.fRec7[0];
			self.fRec6[2] = self.fRec6[1];
			self.fRec6[1] = self.fRec6[0];
			self.fRec5[2] = self.fRec5[1];
			self.fRec5[1] = self.fRec5[0];
			self.fRec4[2] = self.fRec4[1];
			self.fRec4[1] = self.fRec4[0];
			self.fRec3[2] = self.fRec3[1];
			self.fRec3[1] = self.fRec3[0];
			self.fRec2[2] = self.fRec2[1];
			self.fRec2[1] = self.fRec2[0];
			self.fRec1[2] = self.fRec1[1];
			self.fRec1[1] = self.fRec1[0];
			self.fRec0[2] = self.fRec0[1];
			self.fRec0[1] = self.fRec0[0];
		}
	}

}

