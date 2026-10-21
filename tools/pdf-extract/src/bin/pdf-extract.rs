//! CLI: pdf-extract <file.pdf> [--xml|--ingest] [--slice-pages DIR] [--word-spans] [--geometry] [--scan-pages N]
//!
//! Default output is the JSON extraction report (resource + provenance) on
//! stdout; --xml emits the kernel-4.5 XML instance instead. Diagnostics on
//! stderr; exit 0 ok, 1 extraction failure, 2 bad usage.

use std::process::ExitCode;

fn main() -> ExitCode {
    let mut args = std::env::args().skip(1);
    let raw: Vec<String> = std::env::args().skip(1).collect();
    if raw.first().map(String::as_str) == Some("batch") {
        return run_batch_cli(&raw[1..]);
    }
    let mut path: Option<String> = None;
    let mut as_xml = false;
    let mut as_ingest = false;
    let mut slice_dir: Option<String> = None;
    let mut word_spans = false;
    let mut geometry = false;
    let mut scan_pages: usize = 3;

    while let Some(a) = args.next() {
        match a.as_str() {
            "--xml" => as_xml = true,
            "--ingest" => as_ingest = true,
            "--word-spans" => {
                word_spans = true;
                as_ingest = true;
            }
            "--geometry" => {
                geometry = true;
                as_ingest = true;
            }
            "--slice-pages" => {
                slice_dir = args.next();
                if slice_dir.is_none() {
                    eprintln!("--slice-pages needs a directory");
                    return ExitCode::from(2);
                }
                as_ingest = true;
            }
            "--scan-pages" => {
                scan_pages = match args.next().and_then(|v| v.parse().ok()) {
                    Some(n) => n,
                    None => {
                        eprintln!("--scan-pages needs a number");
                        return ExitCode::from(2);
                    }
                }
            }
            "-h" | "--help" => {
                eprintln!("usage: pdf-extract <file.pdf> [--xml|--ingest] [--slice-pages DIR] [--word-spans] [--geometry] [--scan-pages N]");
                eprintln!("       pdf-extract batch <dir> [--out DIR] [--jobs N] [--timeout-secs S] [--force] [--slice] [--word-spans] [--geometry] [--scan-pages N]");
                return ExitCode::SUCCESS;
            }
            other if path.is_none() => path = Some(other.to_string()),
            other => {
                eprintln!("unexpected argument: {other}");
                return ExitCode::from(2);
            }
        }
    }
    let Some(path) = path else {
        eprintln!("usage: pdf-extract <file.pdf> [--xml|--ingest] [--slice-pages DIR] [--word-spans] [--geometry] [--scan-pages N]");
        return ExitCode::from(2);
    };

    if as_ingest {
        return match pdf_extract::extract_ingest_opts(
            &path,
            scan_pages,
            slice_dir.as_deref().map(std::path::Path::new),
            word_spans,
            geometry,
        ) {
            Ok(bundle) => {
                println!("{}", serde_json::to_string_pretty(&bundle).expect("JSON"));
                ExitCode::SUCCESS
            }
            Err(e) => {
                eprintln!("error: {e}");
                ExitCode::from(1)
            }
        };
    }
    match pdf_extract::extract_datacite(&path, scan_pages) {
        Ok(report) => {
            let out = if as_xml {
                pdf_extract::xml::to_xml(&report.resource)
                    .expect("XML serialization cannot fail on valid model")
            } else {
                pdf_extract::to_json(&report).expect("JSON serialization")
            };
            println!("{out}");
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("error: {e}");
            ExitCode::from(1)
        }
    }
}

fn run_batch_cli(args: &[String]) -> ExitCode {
    let mut input: Option<String> = None;
    let mut out = String::from("batch-out");
    let mut jobs = std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(4);
    let mut timeout_secs: u64 = 180;
    let mut force = false;
    let mut slice = false;
    let mut worker_flags: Vec<String> = vec!["--ingest".into()];
    let mut it = args.iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--out" => out = it.next().cloned().unwrap_or(out),
            "--jobs" => jobs = it.next().and_then(|v| v.parse().ok()).unwrap_or(jobs),
            "--timeout-secs" => {
                timeout_secs = it
                    .next()
                    .and_then(|v| v.parse().ok())
                    .unwrap_or(timeout_secs)
            }
            "--force" => force = true,
            "--slice" => slice = true,
            "--word-spans" | "--geometry" => worker_flags.push(a.clone()),
            "--scan-pages" => {
                if let Some(n) = it.next() {
                    worker_flags.push("--scan-pages".into());
                    worker_flags.push(n.clone());
                }
            }
            other if input.is_none() => input = Some(other.to_string()),
            other => {
                eprintln!("batch: unexpected argument {other}");
                return ExitCode::from(2);
            }
        }
    }
    let Some(input) = input else {
        eprintln!("usage: pdf-extract batch <dir> [--out DIR] [--jobs N] [--timeout-secs S] [--force] [--slice] [--word-spans] [--geometry]");
        return ExitCode::from(2);
    };
    let cfg = pdf_extract::batch::BatchConfig {
        worker_exe: std::env::current_exe().expect("current exe"),
        input_dir: input.into(),
        out_dir: out.into(),
        jobs,
        timeout: std::time::Duration::from_secs(timeout_secs),
        force,
        worker_flags,
        slice,
    };
    match pdf_extract::batch::run_batch(cfg) {
        Ok(s) if s.failed == 0 && s.timeout == 0 => ExitCode::SUCCESS,
        Ok(_) => ExitCode::from(1),
        Err(e) => {
            eprintln!("batch error: {e}");
            ExitCode::from(1)
        }
    }
}
