//! Batch orchestration for corpus-scale extraction (tens of thousands of
//! PDFs). Design constraints this encodes:
//!
//! * **One document per worker process.** pdfium binds once per process and
//!   is not thread-safe; separate processes also contain crashes and OOMs
//!   from pathological PDFs. Worker threads here only spawn and supervise
//!   child processes — they never touch pdfium.
//! * **Largest-first (LPT) scheduling.** The longest book lower-bounds wall
//!   time; starting it first prevents a straggler tail.
//! * **Hard per-job timeout.** A watchdog thread kills the child at the
//!   deadline; killing closes the pipe, which unblocks the streaming copy.
//! * **Gzip-streamed output.** Child stdout is streamed through a gzip
//!   encoder to disk (constant memory; ~8:1 on geometry bundles).
//! * **Append-only NDJSON manifest.** One row per job (ok | failed |
//!   timeout | skipped) with timing, sizes and a stderr excerpt — the shape
//!   a jobs table ingests.
//! * **Idempotent resume.** A job whose output already exists is skipped
//!   unless `force`; a rerun after a crash finishes only the remainder.

use std::collections::VecDeque;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde::Serialize;

#[derive(Debug, Clone)]
pub struct BatchConfig {
    /// The extractor binary to spawn (normally `std::env::current_exe()`).
    pub worker_exe: PathBuf,
    pub input_dir: PathBuf,
    pub out_dir: PathBuf,
    pub jobs: usize,
    pub timeout: Duration,
    pub force: bool,
    /// Pass-through extractor flags, e.g. ["--word-spans", "--geometry"].
    pub worker_flags: Vec<String>,
    /// When true, each document also gets `--slice-pages <out>/<name>.slices`.
    pub slice: bool,
}

#[derive(Debug, Serialize)]
pub struct JobRecord {
    pub path: String,
    pub status: &'static str, // ok | failed | timeout | skipped
    pub ms: u128,
    pub out: Option<String>,
    pub bytes_out: Option<u64>,
    pub exit: Option<i32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub err: Option<String>,
    /// The bundle's `document.scan_score`, rolled up so scans are visible in
    /// the manifest without opening each output (filter `scan_score >= 0.9` to
    /// route to OCR). Present on ok/skipped rows; absent when no output exists.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub scan_score: Option<f64>,
}

#[derive(serde::Deserialize)]
struct DocPeek {
    scan_score: f64,
}

/// Extract the first top-level `"document"` object from a JSON prefix by
/// string-aware brace matching. Returns the object's raw substring, or None if
/// it is not fully contained in `json`.
fn slice_object<'a>(json: &'a str, key: &str) -> Option<&'a str> {
    let k = json.find(key)?;
    let brace = json[k..].find('{')? + k;
    let bytes = json.as_bytes();
    let (mut depth, mut in_str, mut esc) = (0i32, false, false);
    for i in brace..bytes.len() {
        let c = bytes[i];
        if in_str {
            match c {
                _ if esc => esc = false,
                b'\\' => esc = true,
                b'"' => in_str = false,
                _ => {}
            }
        } else {
            match c {
                b'"' => in_str = true,
                b'{' => depth += 1,
                b'}' => {
                    depth -= 1;
                    if depth == 0 {
                        return Some(&json[brace..=i]);
                    }
                }
                _ => {}
            }
        }
    }
    None
}

/// Cheaply read the `document.scanned` / `document.text_coverage` rollup from a
/// finished gzip bundle. Bounded: decompresses at most ~16 KiB — the document
/// core serializes first, so this never touches the (possibly huge) body.
pub(crate) fn peek_document(gz: &Path) -> Option<DocPeek> {
    let f = std::fs::File::open(gz).ok()?;
    let mut dec = flate2::read::GzDecoder::new(f);
    let mut buf = Vec::new();
    let mut chunk = [0u8; 8192];
    while buf.len() < 16384 {
        match dec.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => buf.extend_from_slice(&chunk[..n]),
            Err(_) => break,
        }
    }
    let text = String::from_utf8_lossy(&buf);
    serde_json::from_str(slice_object(&text, "\"document\"")?).ok()
}

#[derive(Debug, Default)]
pub struct BatchSummary {
    pub ok: usize,
    pub failed: usize,
    pub timeout: usize,
    pub skipped: usize,
    pub wall_ms: u128,
}

fn discover(dir: &Path, out: &mut Vec<(PathBuf, u64)>) -> std::io::Result<()> {
    for entry in std::fs::read_dir(dir)? {
        let entry = entry?;
        let path = entry.path();
        if path.is_dir() {
            discover(&path, out)?;
        } else if path
            .extension()
            .is_some_and(|e| e.eq_ignore_ascii_case("pdf"))
        {
            let size = entry.metadata().map(|m| m.len()).unwrap_or(0);
            out.push((path, size));
        }
    }
    Ok(())
}

/// Output name: input path relative to the batch root, separators folded to
/// `__` — collision-free across subdirectories.
fn out_name(root: &Path, file: &Path) -> String {
    let rel = file.strip_prefix(root).unwrap_or(file);
    let mut s = rel.to_string_lossy().replace(['/', '\\'], "__");
    if let Some(stripped) = s.strip_suffix(".pdf").or_else(|| s.strip_suffix(".PDF")) {
        s = stripped.to_string();
    }
    s
}

fn run_one(cfg: &BatchConfig, file: &Path) -> JobRecord {
    let started = Instant::now();
    let name = out_name(&cfg.input_dir, file);
    let out_path = cfg.out_dir.join(format!("{name}.json.gz"));

    if !cfg.force
        && out_path
            .metadata()
            .map(|m| m.len() > 0)
            .unwrap_or(false)
    {
        let peek = peek_document(&out_path);
        return JobRecord {
            path: file.to_string_lossy().into_owned(),
            status: "skipped",
            ms: started.elapsed().as_millis(),
            out: Some(out_path.to_string_lossy().into_owned()),
            bytes_out: out_path.metadata().ok().map(|m| m.len()),
            exit: None,
            err: None,
            scan_score: peek.as_ref().map(|p| p.scan_score),
        };
    }

    let mut cmd = Command::new(&cfg.worker_exe);
    cmd.arg(file).args(&cfg.worker_flags);
    if cfg.slice {
        cmd.arg("--slice-pages")
            .arg(cfg.out_dir.join(format!("{name}.slices")));
    }
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());

    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            return JobRecord {
                path: file.to_string_lossy().into_owned(),
                status: "failed",
                ms: started.elapsed().as_millis(),
                out: None,
                bytes_out: None,
                exit: None,
                err: Some(format!("spawn: {e}")),
                scan_score: None,
            }
        }
    };

    // Take the pipes, then park the child behind a mutex so the watchdog can
    // kill it while this thread does the blocking stream copy (the kill
    // closes the pipe and unblocks the copy).
    let stdout = child.stdout.take().expect("piped stdout");
    let mut stderr = child.stderr.take().expect("piped stderr");
    let child = Arc::new(Mutex::new(child));
    let timed_out = Arc::new(Mutex::new(false));
    let watchdog = {
        let child = Arc::clone(&child);
        let timed_out = Arc::clone(&timed_out);
        let deadline = cfg.timeout;
        std::thread::spawn(move || {
            let step = Duration::from_millis(100);
            let mut waited = Duration::ZERO;
            loop {
                std::thread::sleep(step);
                waited += step;
                let mut c = child.lock().unwrap();
                match c.try_wait() {
                    Ok(Some(_)) => return, // finished on its own
                    Ok(None) if waited >= deadline => {
                        *timed_out.lock().unwrap() = true;
                        let _ = c.kill();
                        return;
                    }
                    _ => {}
                }
            }
        })
    };

    // Stream stdout -> gzip -> disk; drain stderr into a bounded buffer.
    let tmp_path = cfg.out_dir.join(format!("{name}.json.gz.part"));
    let copy_result = (|| -> std::io::Result<u64> {
        let f = std::fs::File::create(&tmp_path)?;
        let mut enc = flate2::write::GzEncoder::new(f, flate2::Compression::new(6));
        let mut rd = stdout;
        let n = std::io::copy(&mut rd, &mut enc)?;
        enc.finish()?.sync_all()?;
        Ok(n)
    })();
    let mut err_buf = Vec::new();
    let _ = (&mut stderr).take(4096).read_to_end(&mut err_buf);
    let status = child.lock().unwrap().wait();
    let _ = watchdog.join();

    let ms = started.elapsed().as_millis();
    let was_timeout = *timed_out.lock().unwrap();
    let exit = status.ok().and_then(|s| s.code());
    let err_txt = String::from_utf8_lossy(&err_buf).trim().to_string();
    let err = (!err_txt.is_empty()).then_some(err_txt);

    let ok = !was_timeout && exit == Some(0) && copy_result.is_ok();
    if ok {
        if std::fs::rename(&tmp_path, &out_path).is_err() {
            let _ = std::fs::remove_file(&tmp_path);
            return JobRecord {
                path: file.to_string_lossy().into_owned(),
                status: "failed",
                ms,
                out: None,
                bytes_out: None,
                exit,
                err: Some("rename of completed output failed".into()),
                scan_score: None,
            };
        }
        let peek = peek_document(&out_path);
        JobRecord {
            path: file.to_string_lossy().into_owned(),
            status: "ok",
            ms,
            out: Some(out_path.to_string_lossy().into_owned()),
            bytes_out: out_path.metadata().ok().map(|m| m.len()),
            exit,
            err,
            scan_score: peek.as_ref().map(|p| p.scan_score),
        }
    } else {
        let _ = std::fs::remove_file(&tmp_path); // no partial outputs, ever
        JobRecord {
            path: file.to_string_lossy().into_owned(),
            status: if was_timeout { "timeout" } else { "failed" },
            ms,
            out: None,
            bytes_out: None,
            exit,
            err,
            scan_score: None,
        }
    }
}

pub fn run_batch(cfg: BatchConfig) -> std::io::Result<BatchSummary> {
    std::fs::create_dir_all(&cfg.out_dir)?;
    let mut files: Vec<(PathBuf, u64)> = Vec::new();
    discover(&cfg.input_dir, &mut files)?;
    // LPT: largest first, so the longest jobs never form a tail.
    files.sort_by(|a, b| b.1.cmp(&a.1));
    let total = files.len();
    eprintln!(
        "batch: {total} pdf(s), {} worker(s), timeout {}s, out {}",
        cfg.jobs.max(1),
        cfg.timeout.as_secs(),
        cfg.out_dir.display()
    );

    let queue: Arc<Mutex<VecDeque<PathBuf>>> =
        Arc::new(Mutex::new(files.into_iter().map(|(p, _)| p).collect()));
    let manifest = Arc::new(Mutex::new(
        std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(cfg.out_dir.join("manifest.ndjson"))?,
    ));
    let summary = Arc::new(Mutex::new(BatchSummary::default()));
    let cfg = Arc::new(cfg);
    let started = Instant::now();

    let mut handles = Vec::new();
    for _ in 0..cfg.jobs.max(1) {
        let queue = Arc::clone(&queue);
        let manifest = Arc::clone(&manifest);
        let summary = Arc::clone(&summary);
        let cfg = Arc::clone(&cfg);
        handles.push(std::thread::spawn(move || loop {
            let Some(file) = queue.lock().unwrap().pop_front() else { break };
            let rec = run_one(&cfg, &file);
            {
                let mut s = summary.lock().unwrap();
                match rec.status {
                    "ok" => s.ok += 1,
                    "failed" => s.failed += 1,
                    "timeout" => s.timeout += 1,
                    _ => s.skipped += 1,
                }
                let done = s.ok + s.failed + s.timeout + s.skipped;
                eprintln!(
                    "[{done}/{total}] {} {} ({} ms)",
                    rec.status,
                    rec.path,
                    rec.ms
                );
            }
            let line = serde_json::to_string(&rec).expect("manifest row");
            let mut m = manifest.lock().unwrap();
            let _ = writeln!(m, "{line}");
        }));
    }
    for h in handles {
        let _ = h.join();
    }

    let mut s = Arc::try_unwrap(summary)
        .map(|m| m.into_inner().unwrap())
        .unwrap_or_default();
    s.wall_ms = started.elapsed().as_millis();
    eprintln!(
        "batch done: ok={} failed={} timeout={} skipped={} wall={}ms",
        s.ok, s.failed, s.timeout, s.skipped, s.wall_ms
    );
    Ok(s)
}

#[cfg(test)]
mod tests {
    use super::slice_object;

    #[test]
    fn slice_object_matches_nested_and_string_braces() {
        // Nested objects and braces *inside* a string must not confuse matching.
        let j = r#"{"document":{"a":1,"n":{"x":2},"s":"a } b { c"},"tail":0}"#;
        assert_eq!(
            slice_object(j, "\"document\"").unwrap(),
            r#"{"a":1,"n":{"x":2},"s":"a } b { c"}"#
        );
    }

    #[test]
    fn slice_object_none_on_truncation() {
        // A prefix that never closes the object yields None (rather than a
        // bogus partial slice) — the peek then reports no rollup.
        assert!(slice_object(r#"{"document":{"a":1,"n":{"#, "\"document\"").is_none());
    }
}
