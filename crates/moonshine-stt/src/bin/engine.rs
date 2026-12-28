// SPDX-License-Identifier: GPL-3.0-or-later
//! Standalone Moonshine STT engine binary.
//!
//! Usage:
//!   moonshine-stt-engine --model-dir DIR --arch ARCH
//!       [--jack-client-name NAME] [--jack-connect PORT]
//!       [--keyterms CSV] [--keyterm-boost N]
//!
//! Or subcommand `manifest <arch>` / `catalog` to print the native
//! Moonshine dependency manifest / STT catalog as JSON on stdout.

use moonshine_stt::{arch_from_name, EngineConfig};
use std::process::ExitCode;

fn usage(program: &str) {
    eprintln!(
        "usage: {program} --model-dir DIR --arch ARCH \
         [--jack-client-name NAME] [--jack-connect PORT] \
         [--keyterms CSV] [--keyterm-boost N]"
    );
    eprintln!("       {program} manifest <tiny-streaming|small-streaming|medium-streaming>");
    eprintln!("       {program} catalog");
}

fn take_value(args: &[String], index: &mut usize) -> Option<String> {
    let value = args.get(*index + 1)?;
    if value.starts_with("--") {
        return None;
    }
    *index += 1;
    Some(value.clone())
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().collect();
    let program = args.first().map_or("moonshine-stt-engine", String::as_str);

    if args.len() >= 3 && args[1] == "manifest" {
        return match moonshine_stt::manifest_for_arch(&args[2]) {
            Ok(manifest) => {
                println!("{manifest}");
                ExitCode::SUCCESS
            }
            Err(err) => {
                eprintln!("{err}");
                ExitCode::FAILURE
            }
        };
    }
    if args.len() >= 2 && args[1] == "catalog" {
        return match moonshine_stt::catalog() {
            Ok(catalog) => {
                println!("{catalog}");
                ExitCode::SUCCESS
            }
            Err(err) => {
                eprintln!("{err}");
                ExitCode::FAILURE
            }
        };
    }

    let mut model_dir: Option<String> = None;
    let mut arch: Option<String> = None;
    let mut jack_client_name = "kaithem-voice".to_string();
    let mut jack_connect = String::new();
    let mut keyterms_csv = String::new();
    let mut keyterm_boost = 2.0f32;

    let mut index = 1;
    while index < args.len() {
        match args[index].as_str() {
            "--model-dir" => match take_value(&args, &mut index) {
                Some(value) => model_dir = Some(value),
                None => {
                    usage(program);
                    return ExitCode::from(2);
                }
            },
            "--arch" => match take_value(&args, &mut index) {
                Some(value) => arch = Some(value),
                None => {
                    usage(program);
                    return ExitCode::from(2);
                }
            },
            "--jack-client-name" => {
                if let Some(value) = take_value(&args, &mut index) {
                    jack_client_name = value;
                }
            }
            "--jack-connect" => {
                if let Some(value) = take_value(&args, &mut index) {
                    jack_connect = value;
                }
            }
            "--keyterms" => {
                if let Some(value) = take_value(&args, &mut index) {
                    keyterms_csv = value;
                }
            }
            "--keyterm-boost" => {
                if let Some(value) = take_value(&args, &mut index) {
                    match value.parse::<f32>() {
                        Ok(parsed) => keyterm_boost = parsed,
                        Err(_) => {
                            eprintln!("invalid --keyterm-boost: {value}");
                            return ExitCode::from(2);
                        }
                    }
                }
            }
            other => {
                eprintln!("unknown argument: {other}");
                usage(program);
                return ExitCode::from(2);
            }
        }
        index += 1;
    }

    let (Some(model_dir), Some(arch)) = (model_dir, arch) else {
        usage(program);
        return ExitCode::from(2);
    };
    if let Err(err) = arch_from_name(&arch) {
        eprintln!("{err}");
        return ExitCode::from(2);
    }

    let config = EngineConfig {
        model_dir,
        arch,
        jack_client_name,
        jack_connect,
        keyterms_csv,
        keyterm_boost,
    };
    match moonshine_stt::serve(&config) {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("[moonshine-stt] {err}");
            ExitCode::FAILURE
        }
    }
}
