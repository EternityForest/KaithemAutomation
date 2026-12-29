/* ------------------------------------------------------------
name: "zita"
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
	fConst2: F32,
	fHslider1: F32,
	fConst3: F32,
	fHslider2: F32,
	fConst4: F32,
	fRec11: [F32;2],
	fHslider3: F32,
	fRec10: [F32;2],
	IOTA0: i32,
	fVec0: [F32;65536],
	iConst6: i32,
	fVec1: [F32;16384],
	fHslider4: F32,
	fConst7: F32,
	fVec2: [F32;8192],
	iConst8: i32,
	fRec8: [F32;2],
	fConst10: F32,
	fRec15: [F32;2],
	fRec14: [F32;2],
	fVec3: [F32;32768],
	iConst12: i32,
	fVec4: [F32;4096],
	iConst13: i32,
	fRec12: [F32;2],
	fConst15: F32,
	fRec19: [F32;2],
	fRec18: [F32;2],
	fVec5: [F32;32768],
	iConst17: i32,
	fVec6: [F32;8192],
	iConst18: i32,
	fRec16: [F32;2],
	fConst20: F32,
	fRec23: [F32;2],
	fRec22: [F32;2],
	fVec7: [F32;32768],
	iConst22: i32,
	fVec8: [F32;4096],
	iConst23: i32,
	fRec20: [F32;2],
	fConst25: F32,
	fRec27: [F32;2],
	fRec26: [F32;2],
	fVec9: [F32;65536],
	iConst27: i32,
	fVec10: [F32;16384],
	fVec11: [F32;8192],
	iConst28: i32,
	fRec24: [F32;2],
	fConst30: F32,
	fRec31: [F32;2],
	fRec30: [F32;2],
	fVec12: [F32;65536],
	iConst32: i32,
	fVec13: [F32;8192],
	iConst33: i32,
	fRec28: [F32;2],
	fConst35: F32,
	fRec35: [F32;2],
	fRec34: [F32;2],
	fVec14: [F32;65536],
	iConst37: i32,
	fVec15: [F32;8192],
	iConst38: i32,
	fRec32: [F32;2],
	fConst40: F32,
	fRec39: [F32;2],
	fRec38: [F32;2],
	fVec16: [F32;65536],
	iConst42: i32,
	fVec17: [F32;4096],
	iConst43: i32,
	fRec36: [F32;2],
	fRec0: [F32;3],
	fRec1: [F32;3],
	fRec2: [F32;3],
	fRec3: [F32;3],
	fRec4: [F32;3],
	fRec5: [F32;3],
	fRec6: [F32;3],
	fRec7: [F32;3],
}

impl FaustDsp for mydsp {
	type T = F32;
		
	fn new() -> mydsp { 
		mydsp {
			fHslider0: 0.0,
			fSampleRate: 0,
			fConst2: 0.0,
			fHslider1: 0.0,
			fConst3: 0.0,
			fHslider2: 0.0,
			fConst4: 0.0,
			fRec11: [0.0;2],
			fHslider3: 0.0,
			fRec10: [0.0;2],
			IOTA0: 0,
			fVec0: [0.0;65536],
			iConst6: 0,
			fVec1: [0.0;16384],
			fHslider4: 0.0,
			fConst7: 0.0,
			fVec2: [0.0;8192],
			iConst8: 0,
			fRec8: [0.0;2],
			fConst10: 0.0,
			fRec15: [0.0;2],
			fRec14: [0.0;2],
			fVec3: [0.0;32768],
			iConst12: 0,
			fVec4: [0.0;4096],
			iConst13: 0,
			fRec12: [0.0;2],
			fConst15: 0.0,
			fRec19: [0.0;2],
			fRec18: [0.0;2],
			fVec5: [0.0;32768],
			iConst17: 0,
			fVec6: [0.0;8192],
			iConst18: 0,
			fRec16: [0.0;2],
			fConst20: 0.0,
			fRec23: [0.0;2],
			fRec22: [0.0;2],
			fVec7: [0.0;32768],
			iConst22: 0,
			fVec8: [0.0;4096],
			iConst23: 0,
			fRec20: [0.0;2],
			fConst25: 0.0,
			fRec27: [0.0;2],
			fRec26: [0.0;2],
			fVec9: [0.0;65536],
			iConst27: 0,
			fVec10: [0.0;16384],
			fVec11: [0.0;8192],
			iConst28: 0,
			fRec24: [0.0;2],
			fConst30: 0.0,
			fRec31: [0.0;2],
			fRec30: [0.0;2],
			fVec12: [0.0;65536],
			iConst32: 0,
			fVec13: [0.0;8192],
			iConst33: 0,
			fRec28: [0.0;2],
			fConst35: 0.0,
			fRec35: [0.0;2],
			fRec34: [0.0;2],
			fVec14: [0.0;65536],
			iConst37: 0,
			fVec15: [0.0;8192],
			iConst38: 0,
			fRec32: [0.0;2],
			fConst40: 0.0,
			fRec39: [0.0;2],
			fRec38: [0.0;2],
			fVec16: [0.0;65536],
			iConst42: 0,
			fVec17: [0.0;4096],
			iConst43: 0,
			fRec36: [0.0;2],
			fRec0: [0.0;3],
			fRec1: [0.0;3],
			fRec2: [0.0;3],
			fRec3: [0.0;3],
			fRec4: [0.0;3],
			fRec5: [0.0;3],
			fRec6: [0.0;3],
			fRec7: [0.0;3],
		}
	}
	fn metadata(&self, m: &mut dyn Meta) { 
		m.declare("basics.lib/name", r"Faust Basic Element Library");
		m.declare("basics.lib/tabulateNd", r"Copyright (C) 2023 Bart Brouns <bart@magnetophon.nl>");
		m.declare("basics.lib/version", r"1.12.0");
		m.declare("compile_options", r"-lang rust -ct 1 -es 1 -mcd 16 -mdd 1024 -mdy 33 -single -ftz 0");
		m.declare("delays.lib/name", r"Faust Delay Library");
		m.declare("delays.lib/version", r"1.1.0");
		m.declare("filename", r"zita.dsp");
		m.declare("filters.lib/allpass_comb:author", r"Julius O. Smith III");
		m.declare("filters.lib/allpass_comb:copyright", r"Copyright (C) 2003-2019 by Julius O. Smith III <jos@ccrma.stanford.edu>");
		m.declare("filters.lib/allpass_comb:license", r"MIT-style STK-4.3 license");
		m.declare("filters.lib/lowpass0_highpass1", r"MIT-style STK-4.3 license");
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
		m.declare("name", r"zita");
		m.declare("platform.lib/name", r"Generic Platform Library");
		m.declare("platform.lib/version", r"1.3.0");
		m.declare("reverbs.lib/name", r"Faust Reverb Library");
		m.declare("reverbs.lib/version", r"1.2.1");
		m.declare("routes.lib/hadamard:author", r"Remy Muller, revised by Romain Michon");
		m.declare("routes.lib/name", r"Faust Signal Routing Library");
		m.declare("routes.lib/version", r"1.2.0");
		m.declare("signals.lib/name", r"Faust Signal Routing Library");
		m.declare("signals.lib/version", r"1.5.0");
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
		self.fHslider0 = 2.0;
		self.fHslider1 = 2.5e+03;
		self.fHslider2 = 1.5e+02;
		self.fHslider3 = 2.5;
		self.fHslider4 = 2e+01;
	}
	fn instance_clear(&mut self) {
		for l0 in 0..2 {
			self.fRec11[l0 as usize] = 0.0;
		}
		for l1 in 0..2 {
			self.fRec10[l1 as usize] = 0.0;
		}
		self.IOTA0 = 0;
		for l2 in 0..65536 {
			self.fVec0[l2 as usize] = 0.0;
		}
		for l3 in 0..16384 {
			self.fVec1[l3 as usize] = 0.0;
		}
		for l4 in 0..8192 {
			self.fVec2[l4 as usize] = 0.0;
		}
		for l5 in 0..2 {
			self.fRec8[l5 as usize] = 0.0;
		}
		for l6 in 0..2 {
			self.fRec15[l6 as usize] = 0.0;
		}
		for l7 in 0..2 {
			self.fRec14[l7 as usize] = 0.0;
		}
		for l8 in 0..32768 {
			self.fVec3[l8 as usize] = 0.0;
		}
		for l9 in 0..4096 {
			self.fVec4[l9 as usize] = 0.0;
		}
		for l10 in 0..2 {
			self.fRec12[l10 as usize] = 0.0;
		}
		for l11 in 0..2 {
			self.fRec19[l11 as usize] = 0.0;
		}
		for l12 in 0..2 {
			self.fRec18[l12 as usize] = 0.0;
		}
		for l13 in 0..32768 {
			self.fVec5[l13 as usize] = 0.0;
		}
		for l14 in 0..8192 {
			self.fVec6[l14 as usize] = 0.0;
		}
		for l15 in 0..2 {
			self.fRec16[l15 as usize] = 0.0;
		}
		for l16 in 0..2 {
			self.fRec23[l16 as usize] = 0.0;
		}
		for l17 in 0..2 {
			self.fRec22[l17 as usize] = 0.0;
		}
		for l18 in 0..32768 {
			self.fVec7[l18 as usize] = 0.0;
		}
		for l19 in 0..4096 {
			self.fVec8[l19 as usize] = 0.0;
		}
		for l20 in 0..2 {
			self.fRec20[l20 as usize] = 0.0;
		}
		for l21 in 0..2 {
			self.fRec27[l21 as usize] = 0.0;
		}
		for l22 in 0..2 {
			self.fRec26[l22 as usize] = 0.0;
		}
		for l23 in 0..65536 {
			self.fVec9[l23 as usize] = 0.0;
		}
		for l24 in 0..16384 {
			self.fVec10[l24 as usize] = 0.0;
		}
		for l25 in 0..8192 {
			self.fVec11[l25 as usize] = 0.0;
		}
		for l26 in 0..2 {
			self.fRec24[l26 as usize] = 0.0;
		}
		for l27 in 0..2 {
			self.fRec31[l27 as usize] = 0.0;
		}
		for l28 in 0..2 {
			self.fRec30[l28 as usize] = 0.0;
		}
		for l29 in 0..65536 {
			self.fVec12[l29 as usize] = 0.0;
		}
		for l30 in 0..8192 {
			self.fVec13[l30 as usize] = 0.0;
		}
		for l31 in 0..2 {
			self.fRec28[l31 as usize] = 0.0;
		}
		for l32 in 0..2 {
			self.fRec35[l32 as usize] = 0.0;
		}
		for l33 in 0..2 {
			self.fRec34[l33 as usize] = 0.0;
		}
		for l34 in 0..65536 {
			self.fVec14[l34 as usize] = 0.0;
		}
		for l35 in 0..8192 {
			self.fVec15[l35 as usize] = 0.0;
		}
		for l36 in 0..2 {
			self.fRec32[l36 as usize] = 0.0;
		}
		for l37 in 0..2 {
			self.fRec39[l37 as usize] = 0.0;
		}
		for l38 in 0..2 {
			self.fRec38[l38 as usize] = 0.0;
		}
		for l39 in 0..65536 {
			self.fVec16[l39 as usize] = 0.0;
		}
		for l40 in 0..4096 {
			self.fVec17[l40 as usize] = 0.0;
		}
		for l41 in 0..2 {
			self.fRec36[l41 as usize] = 0.0;
		}
		for l42 in 0..3 {
			self.fRec0[l42 as usize] = 0.0;
		}
		for l43 in 0..3 {
			self.fRec1[l43 as usize] = 0.0;
		}
		for l44 in 0..3 {
			self.fRec2[l44 as usize] = 0.0;
		}
		for l45 in 0..3 {
			self.fRec3[l45 as usize] = 0.0;
		}
		for l46 in 0..3 {
			self.fRec4[l46 as usize] = 0.0;
		}
		for l47 in 0..3 {
			self.fRec5[l47 as usize] = 0.0;
		}
		for l48 in 0..3 {
			self.fRec6[l48 as usize] = 0.0;
		}
		for l49 in 0..3 {
			self.fRec7[l49 as usize] = 0.0;
		}
	}
	fn instance_constants(&mut self, sample_rate: i32) {
		self.fSampleRate = sample_rate;
		let mut fConst0: F32 = F32::min(1.92e+05, F32::max(1.0, (self.fSampleRate) as F32));
		let mut fConst1: F32 = F32::floor(0.174713 * fConst0 + 0.5);
		self.fConst2 = 6.9077554 * (fConst1 / fConst0);
		self.fConst3 = 6.2831855 / fConst0;
		self.fConst4 = 3.1415927 / fConst0;
		let mut fConst5: F32 = F32::floor(0.022904 * fConst0 + 0.5);
		self.iConst6 = (F32::min(32768.0, F32::max(0.0, fConst1 - fConst5))) as i32;
		self.fConst7 = 0.001 * fConst0;
		self.iConst8 = (F32::min(8192.0, F32::max(0.0, fConst5 + -1.0))) as i32;
		let mut fConst9: F32 = F32::floor(0.153129 * fConst0 + 0.5);
		self.fConst10 = 6.9077554 * (fConst9 / fConst0);
		let mut fConst11: F32 = F32::floor(0.020346 * fConst0 + 0.5);
		self.iConst12 = (F32::min(32768.0, F32::max(0.0, fConst9 - fConst11))) as i32;
		self.iConst13 = (F32::min(4096.0, F32::max(0.0, fConst11 + -1.0))) as i32;
		let mut fConst14: F32 = F32::floor(0.127837 * fConst0 + 0.5);
		self.fConst15 = 6.9077554 * (fConst14 / fConst0);
		let mut fConst16: F32 = F32::floor(0.031604 * fConst0 + 0.5);
		self.iConst17 = (F32::min(32768.0, F32::max(0.0, fConst14 - fConst16))) as i32;
		self.iConst18 = (F32::min(8192.0, F32::max(0.0, fConst16 + -1.0))) as i32;
		let mut fConst19: F32 = F32::floor(0.125 * fConst0 + 0.5);
		self.fConst20 = 6.9077554 * (fConst19 / fConst0);
		let mut fConst21: F32 = F32::floor(0.013458 * fConst0 + 0.5);
		self.iConst22 = (F32::min(32768.0, F32::max(0.0, fConst19 - fConst21))) as i32;
		self.iConst23 = (F32::min(4096.0, F32::max(0.0, fConst21 + -1.0))) as i32;
		let mut fConst24: F32 = F32::floor(0.210389 * fConst0 + 0.5);
		self.fConst25 = 6.9077554 * (fConst24 / fConst0);
		let mut fConst26: F32 = F32::floor(0.024421 * fConst0 + 0.5);
		self.iConst27 = (F32::min(65536.0, F32::max(0.0, fConst24 - fConst26))) as i32;
		self.iConst28 = (F32::min(8192.0, F32::max(0.0, fConst26 + -1.0))) as i32;
		let mut fConst29: F32 = F32::floor(0.192303 * fConst0 + 0.5);
		self.fConst30 = 6.9077554 * (fConst29 / fConst0);
		let mut fConst31: F32 = F32::floor(0.029291 * fConst0 + 0.5);
		self.iConst32 = (F32::min(32768.0, F32::max(0.0, fConst29 - fConst31))) as i32;
		self.iConst33 = (F32::min(8192.0, F32::max(0.0, fConst31 + -1.0))) as i32;
		let mut fConst34: F32 = F32::floor(0.256891 * fConst0 + 0.5);
		self.fConst35 = 6.9077554 * (fConst34 / fConst0);
		let mut fConst36: F32 = F32::floor(0.027333 * fConst0 + 0.5);
		self.iConst37 = (F32::min(65536.0, F32::max(0.0, fConst34 - fConst36))) as i32;
		self.iConst38 = (F32::min(8192.0, F32::max(0.0, fConst36 + -1.0))) as i32;
		let mut fConst39: F32 = F32::floor(0.219991 * fConst0 + 0.5);
		self.fConst40 = 6.9077554 * (fConst39 / fConst0);
		let mut fConst41: F32 = F32::floor(0.019123 * fConst0 + 0.5);
		self.iConst42 = (F32::min(65536.0, F32::max(0.0, fConst39 - fConst41))) as i32;
		self.iConst43 = (F32::min(4096.0, F32::max(0.0, fConst41 + -1.0))) as i32;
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
		ui_interface.open_vertical_box("zita");
		ui_interface.add_horizontal_slider("f1_hz", ParamIndex(0), 1.5e+02, 2e+01, 1e+04, 1.0);
		ui_interface.add_horizontal_slider("f2_hz", ParamIndex(1), 2.5e+03, 2e+01, 1e+04, 1.0);
		ui_interface.add_horizontal_slider("predelay_ms", ParamIndex(2), 2e+01, 0.0, 2e+02, 0.1);
		ui_interface.add_horizontal_slider("t60dc_s", ParamIndex(3), 2.5, 0.1, 1e+01, 0.01);
		ui_interface.add_horizontal_slider("t60m_s", ParamIndex(4), 2.0, 0.1, 1e+01, 0.01);
		ui_interface.close_box();
	}
	
	fn get_param(&self, param: ParamIndex) -> Option<Self::T> {
		match param.0 {
			4 => Some(self.fHslider0),
			1 => Some(self.fHslider1),
			0 => Some(self.fHslider2),
			3 => Some(self.fHslider3),
			2 => Some(self.fHslider4),
			_ => None,
		}
	}
	
	fn set_param(&mut self, param: ParamIndex, value: Self::T) {
		match param.0 {
			4 => { self.fHslider0 = value }
			1 => { self.fHslider1 = value }
			0 => { self.fHslider2 = value }
			3 => { self.fHslider3 = value }
			2 => { self.fHslider4 = value }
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
		let mut fSlow0: F32 = self.fHslider0;
		let mut fSlow1: F32 = F32::exp(-(self.fConst2 / fSlow0));
		let mut fSlow2: F32 = mydsp_faustpower2_f(fSlow1);
		let mut fSlow3: F32 = 1.0 - fSlow2;
		let mut fSlow4: F32 = F32::cos(self.fConst3 * self.fHslider1);
		let mut fSlow5: F32 = 1.0 - fSlow4 * fSlow2;
		let mut fSlow6: F32 = F32::sqrt(F32::max(0.0, mydsp_faustpower2_f(fSlow5) / mydsp_faustpower2_f(fSlow3) + -1.0));
		let mut fSlow7: F32 = fSlow5 / fSlow3;
		let mut fSlow8: F32 = fSlow7 - fSlow6;
		let mut fSlow9: F32 = 1.0 / F32::tan(self.fConst4 * self.fHslider2);
		let mut fSlow10: F32 = 1.0 - fSlow9;
		let mut fSlow11: F32 = 1.0 / (fSlow9 + 1.0);
		let mut fSlow12: F32 = self.fHslider3;
		let mut fSlow13: F32 = F32::exp(-(self.fConst2 / fSlow12)) / fSlow1 + -1.0;
		let mut fSlow14: F32 = fSlow1 * (fSlow6 + (1.0 - fSlow7));
		let mut iSlow15: i32 = (F32::min(8192.0, F32::max(0.0, self.fConst7 * self.fHslider4))) as i32;
		let mut fSlow16: F32 = F32::exp(-(self.fConst10 / fSlow0));
		let mut fSlow17: F32 = mydsp_faustpower2_f(fSlow16);
		let mut fSlow18: F32 = 1.0 - fSlow17;
		let mut fSlow19: F32 = 1.0 - fSlow17 * fSlow4;
		let mut fSlow20: F32 = F32::sqrt(F32::max(0.0, mydsp_faustpower2_f(fSlow19) / mydsp_faustpower2_f(fSlow18) + -1.0));
		let mut fSlow21: F32 = fSlow19 / fSlow18;
		let mut fSlow22: F32 = fSlow21 - fSlow20;
		let mut fSlow23: F32 = F32::exp(-(self.fConst10 / fSlow12)) / fSlow16 + -1.0;
		let mut fSlow24: F32 = fSlow16 * (fSlow20 + (1.0 - fSlow21));
		let mut fSlow25: F32 = F32::exp(-(self.fConst15 / fSlow0));
		let mut fSlow26: F32 = mydsp_faustpower2_f(fSlow25);
		let mut fSlow27: F32 = 1.0 - fSlow26;
		let mut fSlow28: F32 = 1.0 - fSlow4 * fSlow26;
		let mut fSlow29: F32 = F32::sqrt(F32::max(0.0, mydsp_faustpower2_f(fSlow28) / mydsp_faustpower2_f(fSlow27) + -1.0));
		let mut fSlow30: F32 = fSlow28 / fSlow27;
		let mut fSlow31: F32 = fSlow30 - fSlow29;
		let mut fSlow32: F32 = F32::exp(-(self.fConst15 / fSlow12)) / fSlow25 + -1.0;
		let mut fSlow33: F32 = fSlow25 * (fSlow29 + (1.0 - fSlow30));
		let mut fSlow34: F32 = F32::exp(-(self.fConst20 / fSlow0));
		let mut fSlow35: F32 = mydsp_faustpower2_f(fSlow34);
		let mut fSlow36: F32 = 1.0 - fSlow35;
		let mut fSlow37: F32 = 1.0 - fSlow4 * fSlow35;
		let mut fSlow38: F32 = F32::sqrt(F32::max(0.0, mydsp_faustpower2_f(fSlow37) / mydsp_faustpower2_f(fSlow36) + -1.0));
		let mut fSlow39: F32 = fSlow37 / fSlow36;
		let mut fSlow40: F32 = fSlow39 - fSlow38;
		let mut fSlow41: F32 = F32::exp(-(self.fConst20 / fSlow12)) / fSlow34 + -1.0;
		let mut fSlow42: F32 = fSlow34 * (fSlow38 + (1.0 - fSlow39));
		let mut fSlow43: F32 = F32::exp(-(self.fConst25 / fSlow0));
		let mut fSlow44: F32 = mydsp_faustpower2_f(fSlow43);
		let mut fSlow45: F32 = 1.0 - fSlow44;
		let mut fSlow46: F32 = 1.0 - fSlow4 * fSlow44;
		let mut fSlow47: F32 = F32::sqrt(F32::max(0.0, mydsp_faustpower2_f(fSlow46) / mydsp_faustpower2_f(fSlow45) + -1.0));
		let mut fSlow48: F32 = fSlow46 / fSlow45;
		let mut fSlow49: F32 = fSlow48 - fSlow47;
		let mut fSlow50: F32 = F32::exp(-(self.fConst25 / fSlow12)) / fSlow43 + -1.0;
		let mut fSlow51: F32 = fSlow43 * (fSlow47 + (1.0 - fSlow48));
		let mut fSlow52: F32 = F32::exp(-(self.fConst30 / fSlow0));
		let mut fSlow53: F32 = mydsp_faustpower2_f(fSlow52);
		let mut fSlow54: F32 = 1.0 - fSlow53;
		let mut fSlow55: F32 = 1.0 - fSlow4 * fSlow53;
		let mut fSlow56: F32 = F32::sqrt(F32::max(0.0, mydsp_faustpower2_f(fSlow55) / mydsp_faustpower2_f(fSlow54) + -1.0));
		let mut fSlow57: F32 = fSlow55 / fSlow54;
		let mut fSlow58: F32 = fSlow57 - fSlow56;
		let mut fSlow59: F32 = F32::exp(-(self.fConst30 / fSlow12)) / fSlow52 + -1.0;
		let mut fSlow60: F32 = fSlow52 * (fSlow56 + (1.0 - fSlow57));
		let mut fSlow61: F32 = F32::exp(-(self.fConst35 / fSlow0));
		let mut fSlow62: F32 = mydsp_faustpower2_f(fSlow61);
		let mut fSlow63: F32 = 1.0 - fSlow62;
		let mut fSlow64: F32 = 1.0 - fSlow4 * fSlow62;
		let mut fSlow65: F32 = F32::sqrt(F32::max(0.0, mydsp_faustpower2_f(fSlow64) / mydsp_faustpower2_f(fSlow63) + -1.0));
		let mut fSlow66: F32 = fSlow64 / fSlow63;
		let mut fSlow67: F32 = fSlow66 - fSlow65;
		let mut fSlow68: F32 = F32::exp(-(self.fConst35 / fSlow12)) / fSlow61 + -1.0;
		let mut fSlow69: F32 = fSlow61 * (fSlow65 + (1.0 - fSlow66));
		let mut fSlow70: F32 = F32::exp(-(self.fConst40 / fSlow0));
		let mut fSlow71: F32 = mydsp_faustpower2_f(fSlow70);
		let mut fSlow72: F32 = 1.0 - fSlow71;
		let mut fSlow73: F32 = 1.0 - fSlow4 * fSlow71;
		let mut fSlow74: F32 = F32::sqrt(F32::max(0.0, mydsp_faustpower2_f(fSlow73) / mydsp_faustpower2_f(fSlow72) + -1.0));
		let mut fSlow75: F32 = fSlow73 / fSlow72;
		let mut fSlow76: F32 = fSlow75 - fSlow74;
		let mut fSlow77: F32 = F32::exp(-(self.fConst40 / fSlow12)) / fSlow70 + -1.0;
		let mut fSlow78: F32 = fSlow70 * (fSlow74 + (1.0 - fSlow75));
		let zipped_iterators = inputs0.zip(inputs1).zip(outputs0).zip(outputs1);
		for (((input0, input1), output0), output1) in zipped_iterators {
			self.fRec11[0] = -(fSlow11 * (fSlow10 * self.fRec11[1] - (self.fRec4[1] + self.fRec4[2])));
			self.fRec10[0] = fSlow14 * (self.fRec4[1] + fSlow13 * self.fRec11[0]) + fSlow8 * self.fRec10[1];
			self.fVec0[(self.IOTA0 & 65535) as usize] = 0.35355338 * self.fRec10[0] + 1e-20;
			self.fVec1[(self.IOTA0 & 16383) as usize] = *input0;
			let mut fTemp0: F32 = 0.3 * self.fVec1[((i32::wrapping_sub(self.IOTA0, iSlow15)) & 16383) as usize];
			let mut fTemp1: F32 = fTemp0 + self.fVec0[((i32::wrapping_sub(self.IOTA0, self.iConst6)) & 65535) as usize] - 0.6 * self.fRec8[1];
			self.fVec2[(self.IOTA0 & 8191) as usize] = fTemp1;
			self.fRec8[0] = self.fVec2[((i32::wrapping_sub(self.IOTA0, self.iConst8)) & 8191) as usize];
			let mut fRec9: F32 = 0.6 * fTemp1;
			self.fRec15[0] = -(fSlow11 * (fSlow10 * self.fRec15[1] - (self.fRec0[1] + self.fRec0[2])));
			self.fRec14[0] = fSlow24 * (self.fRec0[1] + fSlow23 * self.fRec15[0]) + fSlow22 * self.fRec14[1];
			self.fVec3[(self.IOTA0 & 32767) as usize] = 0.35355338 * self.fRec14[0] + 1e-20;
			let mut fTemp2: F32 = self.fVec3[((i32::wrapping_sub(self.IOTA0, self.iConst12)) & 32767) as usize] + fTemp0 - 0.6 * self.fRec12[1];
			self.fVec4[(self.IOTA0 & 4095) as usize] = fTemp2;
			self.fRec12[0] = self.fVec4[((i32::wrapping_sub(self.IOTA0, self.iConst13)) & 4095) as usize];
			let mut fRec13: F32 = 0.6 * fTemp2;
			let mut fTemp3: F32 = fRec13 + fRec9;
			self.fRec19[0] = -(fSlow11 * (fSlow10 * self.fRec19[1] - (self.fRec2[1] + self.fRec2[2])));
			self.fRec18[0] = fSlow33 * (self.fRec2[1] + fSlow32 * self.fRec19[0]) + fSlow31 * self.fRec18[1];
			self.fVec5[(self.IOTA0 & 32767) as usize] = 0.35355338 * self.fRec18[0] + 1e-20;
			let mut fTemp4: F32 = self.fVec5[((i32::wrapping_sub(self.IOTA0, self.iConst17)) & 32767) as usize] - (fTemp0 + 0.6 * self.fRec16[1]);
			self.fVec6[(self.IOTA0 & 8191) as usize] = fTemp4;
			self.fRec16[0] = self.fVec6[((i32::wrapping_sub(self.IOTA0, self.iConst18)) & 8191) as usize];
			let mut fRec17: F32 = 0.6 * fTemp4;
			self.fRec23[0] = -(fSlow11 * (fSlow10 * self.fRec23[1] - (self.fRec6[1] + self.fRec6[2])));
			self.fRec22[0] = fSlow42 * (self.fRec6[1] + fSlow41 * self.fRec23[0]) + fSlow40 * self.fRec22[1];
			self.fVec7[(self.IOTA0 & 32767) as usize] = 0.35355338 * self.fRec22[0] + 1e-20;
			let mut fTemp5: F32 = self.fVec7[((i32::wrapping_sub(self.IOTA0, self.iConst22)) & 32767) as usize] - (fTemp0 + 0.6 * self.fRec20[1]);
			self.fVec8[(self.IOTA0 & 4095) as usize] = fTemp5;
			self.fRec20[0] = self.fVec8[((i32::wrapping_sub(self.IOTA0, self.iConst23)) & 4095) as usize];
			let mut fRec21: F32 = 0.6 * fTemp5;
			let mut fTemp6: F32 = fRec21 + fRec17 + fTemp3;
			self.fRec27[0] = -(fSlow11 * (fSlow10 * self.fRec27[1] - (self.fRec1[1] + self.fRec1[2])));
			self.fRec26[0] = fSlow51 * (self.fRec1[1] + fSlow50 * self.fRec27[0]) + fSlow49 * self.fRec26[1];
			self.fVec9[(self.IOTA0 & 65535) as usize] = 0.35355338 * self.fRec26[0] + 1e-20;
			self.fVec10[(self.IOTA0 & 16383) as usize] = *input1;
			let mut fTemp7: F32 = 0.3 * self.fVec10[((i32::wrapping_sub(self.IOTA0, iSlow15)) & 16383) as usize];
			let mut fTemp8: F32 = fTemp7 + 0.6 * self.fRec24[1] + self.fVec9[((i32::wrapping_sub(self.IOTA0, self.iConst27)) & 65535) as usize];
			self.fVec11[(self.IOTA0 & 8191) as usize] = fTemp8;
			self.fRec24[0] = self.fVec11[((i32::wrapping_sub(self.IOTA0, self.iConst28)) & 8191) as usize];
			let mut fRec25: F32 = -(0.6 * fTemp8);
			self.fRec31[0] = -(fSlow11 * (fSlow10 * self.fRec31[1] - (self.fRec5[1] + self.fRec5[2])));
			self.fRec30[0] = fSlow60 * (self.fRec5[1] + fSlow59 * self.fRec31[0]) + fSlow58 * self.fRec30[1];
			self.fVec12[(self.IOTA0 & 65535) as usize] = 0.35355338 * self.fRec30[0] + 1e-20;
			let mut fTemp9: F32 = self.fVec12[((i32::wrapping_sub(self.IOTA0, self.iConst32)) & 65535) as usize] + fTemp7 + 0.6 * self.fRec28[1];
			self.fVec13[(self.IOTA0 & 8191) as usize] = fTemp9;
			self.fRec28[0] = self.fVec13[((i32::wrapping_sub(self.IOTA0, self.iConst33)) & 8191) as usize];
			let mut fRec29: F32 = -(0.6 * fTemp9);
			self.fRec35[0] = -(fSlow11 * (fSlow10 * self.fRec35[1] - (self.fRec3[1] + self.fRec3[2])));
			self.fRec34[0] = fSlow69 * (self.fRec3[1] + fSlow68 * self.fRec35[0]) + fSlow67 * self.fRec34[1];
			self.fVec14[(self.IOTA0 & 65535) as usize] = 0.35355338 * self.fRec34[0] + 1e-20;
			let mut fTemp10: F32 = 0.6 * self.fRec32[1] + self.fVec14[((i32::wrapping_sub(self.IOTA0, self.iConst37)) & 65535) as usize];
			self.fVec15[(self.IOTA0 & 8191) as usize] = fTemp10 - fTemp7;
			self.fRec32[0] = self.fVec15[((i32::wrapping_sub(self.IOTA0, self.iConst38)) & 8191) as usize];
			let mut fRec33: F32 = 0.6 * (fTemp7 - fTemp10);
			self.fRec39[0] = -(fSlow11 * (fSlow10 * self.fRec39[1] - (self.fRec7[1] + self.fRec7[2])));
			self.fRec38[0] = fSlow78 * (self.fRec7[1] + fSlow77 * self.fRec39[0]) + fSlow76 * self.fRec38[1];
			self.fVec16[(self.IOTA0 & 65535) as usize] = 0.35355338 * self.fRec38[0] + 1e-20;
			let mut fTemp11: F32 = 0.6 * self.fRec36[1] + self.fVec16[((i32::wrapping_sub(self.IOTA0, self.iConst42)) & 65535) as usize];
			self.fVec17[(self.IOTA0 & 4095) as usize] = fTemp11 - fTemp7;
			self.fRec36[0] = self.fVec17[((i32::wrapping_sub(self.IOTA0, self.iConst43)) & 4095) as usize];
			let mut fRec37: F32 = 0.6 * (fTemp7 - fTemp11);
			self.fRec0[0] = self.fRec36[1] + self.fRec32[1] + self.fRec28[1] + self.fRec24[1] + self.fRec20[1] + self.fRec16[1] + self.fRec8[1] + self.fRec12[1] + fRec37 + fRec33 + fRec29 + fRec25 + fTemp6;
			self.fRec1[0] = self.fRec20[1] + self.fRec16[1] + self.fRec8[1] + self.fRec12[1] + fTemp6 - (self.fRec36[1] + self.fRec32[1] + self.fRec28[1] + self.fRec24[1] + fRec37 + fRec33 + fRec25 + fRec29);
			let mut fTemp12: F32 = fRec17 + fRec21;
			self.fRec2[0] = self.fRec28[1] + self.fRec24[1] + self.fRec8[1] + self.fRec12[1] + fRec29 + fRec25 + fTemp3 - (self.fRec36[1] + self.fRec32[1] + self.fRec20[1] + self.fRec16[1] + fRec37 + fRec33 + fTemp12);
			self.fRec3[0] = self.fRec36[1] + self.fRec32[1] + self.fRec8[1] + self.fRec12[1] + fRec37 + fRec33 + fTemp3 - (self.fRec28[1] + self.fRec24[1] + self.fRec20[1] + self.fRec16[1] + fRec29 + fRec25 + fTemp12);
			let mut fTemp13: F32 = fRec9 + fRec21;
			let mut fTemp14: F32 = fRec13 + fRec17;
			self.fRec4[0] = self.fRec32[1] + self.fRec24[1] + self.fRec16[1] + self.fRec12[1] + fRec33 + fRec25 + fTemp14 - (self.fRec36[1] + self.fRec28[1] + self.fRec20[1] + self.fRec8[1] + fRec37 + fRec29 + fTemp13);
			self.fRec5[0] = self.fRec36[1] + self.fRec28[1] + self.fRec16[1] + self.fRec12[1] + fRec37 + fRec29 + fTemp14 - (self.fRec32[1] + self.fRec24[1] + self.fRec20[1] + self.fRec8[1] + fRec33 + fRec25 + fTemp13);
			let mut fTemp15: F32 = fRec9 + fRec17;
			let mut fTemp16: F32 = fRec13 + fRec21;
			self.fRec6[0] = self.fRec36[1] + self.fRec24[1] + self.fRec20[1] + self.fRec12[1] + fRec37 + fRec25 + fTemp16 - (self.fRec32[1] + self.fRec28[1] + self.fRec16[1] + self.fRec8[1] + fRec33 + fRec29 + fTemp15);
			self.fRec7[0] = self.fRec32[1] + self.fRec28[1] + self.fRec20[1] + self.fRec12[1] + fRec33 + fRec29 + fTemp16 - (self.fRec36[1] + self.fRec24[1] + self.fRec16[1] + self.fRec8[1] + fRec37 + fRec25 + fTemp15);
			*output0 = 0.37 * (self.fRec1[0] + self.fRec2[0]);
			*output1 = 0.37 * (self.fRec1[0] - self.fRec2[0]);
			self.fRec11[1] = self.fRec11[0];
			self.fRec10[1] = self.fRec10[0];
			self.IOTA0 = i32::wrapping_add(self.IOTA0, 1);
			self.fRec8[1] = self.fRec8[0];
			self.fRec15[1] = self.fRec15[0];
			self.fRec14[1] = self.fRec14[0];
			self.fRec12[1] = self.fRec12[0];
			self.fRec19[1] = self.fRec19[0];
			self.fRec18[1] = self.fRec18[0];
			self.fRec16[1] = self.fRec16[0];
			self.fRec23[1] = self.fRec23[0];
			self.fRec22[1] = self.fRec22[0];
			self.fRec20[1] = self.fRec20[0];
			self.fRec27[1] = self.fRec27[0];
			self.fRec26[1] = self.fRec26[0];
			self.fRec24[1] = self.fRec24[0];
			self.fRec31[1] = self.fRec31[0];
			self.fRec30[1] = self.fRec30[0];
			self.fRec28[1] = self.fRec28[0];
			self.fRec35[1] = self.fRec35[0];
			self.fRec34[1] = self.fRec34[0];
			self.fRec32[1] = self.fRec32[0];
			self.fRec39[1] = self.fRec39[0];
			self.fRec38[1] = self.fRec38[0];
			self.fRec36[1] = self.fRec36[0];
			self.fRec0[2] = self.fRec0[1];
			self.fRec0[1] = self.fRec0[0];
			self.fRec1[2] = self.fRec1[1];
			self.fRec1[1] = self.fRec1[0];
			self.fRec2[2] = self.fRec2[1];
			self.fRec2[1] = self.fRec2[0];
			self.fRec3[2] = self.fRec3[1];
			self.fRec3[1] = self.fRec3[0];
			self.fRec4[2] = self.fRec4[1];
			self.fRec4[1] = self.fRec4[0];
			self.fRec5[2] = self.fRec5[1];
			self.fRec5[1] = self.fRec5[0];
			self.fRec6[2] = self.fRec6[1];
			self.fRec6[1] = self.fRec6[0];
			self.fRec7[2] = self.fRec7[1];
			self.fRec7[1] = self.fRec7[0];
		}
	}

}

