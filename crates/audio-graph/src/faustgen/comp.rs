/* ------------------------------------------------------------
name: "comp"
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
	fHslider2: F32,
	fSampleRate: i32,
	fConst0: F32,
	fHslider3: F32,
	fRec0: [F32;2],
	fHslider4: F32,
	fHbargraph0: F32,
	fHslider5: F32,
}

impl FaustDsp for mydsp {
	type T = F32;
		
	fn new() -> mydsp { 
		mydsp {
			fHslider0: 0.0,
			fHslider1: 0.0,
			fHslider2: 0.0,
			fSampleRate: 0,
			fConst0: 0.0,
			fHslider3: 0.0,
			fRec0: [0.0;2],
			fHslider4: 0.0,
			fHbargraph0: 0.0,
			fHslider5: 0.0,
		}
	}
	fn metadata(&self, m: &mut dyn Meta) { 
		m.declare("basics.lib/bypass1:author", r"Julius Smith");
		m.declare("basics.lib/name", r"Faust Basic Element Library");
		m.declare("basics.lib/tabulateNd", r"Copyright (C) 2023 Bart Brouns <bart@magnetophon.nl>");
		m.declare("basics.lib/version", r"1.12.0");
		m.declare("compile_options", r"-lang rust -ct 1 -es 1 -mcd 16 -mdd 1024 -mdy 33 -single -ftz 0");
		m.declare("compressors.lib/name", r"Faust Compressor Effect Library");
		m.declare("compressors.lib/peak_compression_gain_mono_db:author", r"Bart Brouns");
		m.declare("compressors.lib/peak_compression_gain_mono_db:license", r"GPLv3");
		m.declare("compressors.lib/version", r"1.6.0");
		m.declare("filename", r"comp.dsp");
		m.declare("maths.lib/author", r"GRAME");
		m.declare("maths.lib/copyright", r"GRAME");
		m.declare("maths.lib/license", r"LGPL with exception");
		m.declare("maths.lib/name", r"Faust Math Library");
		m.declare("maths.lib/version", r"2.7.0");
		m.declare("name", r"comp");
		m.declare("platform.lib/name", r"Generic Platform Library");
		m.declare("platform.lib/version", r"1.3.0");
		m.declare("signals.lib/name", r"Faust Signal Routing Library");
		m.declare("signals.lib/onePoleSwitching:author", r"Jonatan Liljedahl, revised by Dario Sanfilippo");
		m.declare("signals.lib/onePoleSwitching:licence", r"STK-4.3");
		m.declare("signals.lib/version", r"1.5.0");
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
		self.fHslider0 = 6.0;
		self.fHslider1 = -18.0;
		self.fHslider2 = 1.5e+02;
		self.fHslider3 = 1e+01;
		self.fHslider4 = 4.0;
		self.fHslider5 = 0.0;
	}
	fn instance_clear(&mut self) {
		for l0 in 0..2 {
			self.fRec0[l0 as usize] = 0.0;
		}
	}
	fn instance_constants(&mut self, sample_rate: i32) {
		self.fSampleRate = sample_rate;
		self.fConst0 = 1.0 / F32::min(1.92e+05, F32::max(1.0, (self.fSampleRate) as F32));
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
		ui_interface.open_vertical_box("comp");
		ui_interface.add_horizontal_slider("attack_ms", ParamIndex(0), 1e+01, 0.1, 3e+02, 0.1);
		ui_interface.add_horizontal_bargraph("gr_db", ParamIndex(1), -6e+01, 0.0);
		ui_interface.add_horizontal_slider("knee_db", ParamIndex(2), 6.0, 0.0, 24.0, 0.1);
		ui_interface.add_horizontal_slider("makeup_db", ParamIndex(3), 0.0, 0.0, 24.0, 0.1);
		ui_interface.add_horizontal_slider("ratio", ParamIndex(4), 4.0, 1.0, 2e+01, 0.1);
		ui_interface.add_horizontal_slider("release_ms", ParamIndex(5), 1.5e+02, 1e+01, 2e+03, 1.0);
		ui_interface.add_horizontal_slider("threshold_db", ParamIndex(6), -18.0, -6e+01, 0.0, 0.1);
		ui_interface.close_box();
	}
	
	fn get_param(&self, param: ParamIndex) -> Option<Self::T> {
		match param.0 {
			1 => Some(self.fHbargraph0),
			2 => Some(self.fHslider0),
			6 => Some(self.fHslider1),
			5 => Some(self.fHslider2),
			0 => Some(self.fHslider3),
			4 => Some(self.fHslider4),
			3 => Some(self.fHslider5),
			_ => None,
		}
	}
	
	fn set_param(&mut self, param: ParamIndex, value: Self::T) {
		match param.0 {
			1 => { self.fHbargraph0 = value }
			2 => { self.fHslider0 = value }
			6 => { self.fHslider1 = value }
			5 => { self.fHslider2 = value }
			0 => { self.fHslider3 = value }
			4 => { self.fHslider4 = value }
			3 => { self.fHslider5 = value }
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
		let mut fSlow1: F32 = 0.5 * fSlow0;
		let mut fSlow2: F32 = self.fHslider1;
		let mut fSlow3: F32 = fSlow2 + fSlow1;
		let mut fSlow4: F32 = 0.001 * self.fHslider2;
		let mut iSlow5: i32 = (F32::abs(fSlow4) < 1.1920929e-07) as i32;
		let mut fSlow6: F32 = if iSlow5 != 0 {0.0} else {F32::exp(-(self.fConst0 / if iSlow5 != 0 {1.0} else {fSlow4}))};
		let mut fSlow7: F32 = 0.001 * self.fHslider3;
		let mut iSlow8: i32 = (F32::abs(fSlow7) < 1.1920929e-07) as i32;
		let mut fSlow9: F32 = if iSlow8 != 0 {0.0} else {F32::exp(-(self.fConst0 / if iSlow8 != 0 {1.0} else {fSlow7}))};
		let mut fSlow10: F32 = fSlow2 - fSlow1;
		let mut fSlow11: F32 = 0.5 / F32::max(1.1920929e-07, fSlow0);
		let mut fSlow12: F32 = 1.0 - 1.0 / self.fHslider4;
		let mut fSlow13: F32 = 0.05 * fSlow12;
		let mut fSlow14: F32 = F32::powf(1e+01, 0.05 * self.fHslider5);
		let zipped_iterators = inputs0.zip(outputs0);
		for (input0, output0) in zipped_iterators {
			let mut fTemp0: F32 = *input0;
			let mut fTemp1: F32 = F32::abs(fTemp0);
			let mut fTemp2: F32 = if (fTemp1 > self.fRec0[1]) as i32 != 0 {fSlow9} else {fSlow6};
			self.fRec0[0] = fTemp1 * (1.0 - fTemp2) + self.fRec0[1] * fTemp2;
			let mut fTemp3: F32 = 2e+01 * F32::log10(F32::max(1.1754944e-38, self.fRec0[0]));
			let mut iTemp4: i32 = ((fTemp3 > fSlow10) as i32) + ((fTemp3 > fSlow3) as i32);
			let mut fTemp5: F32 = fTemp3 - fSlow2;
			let mut fTemp6: F32 = F32::max(0.0, if (iTemp4 == 0) as i32 != 0 {0.0} else {if (iTemp4 == 1) as i32 != 0 {fSlow11 * mydsp_faustpower2_f(fSlow1 + fTemp5)} else {fTemp5}});
			self.fHbargraph0 = -(fSlow12 * fTemp6);
			*output0 = fSlow14 * fTemp0 * F32::powf(1e+01, -(fSlow13 * fTemp6));
			self.fRec0[1] = self.fRec0[0];
		}
	}

}

