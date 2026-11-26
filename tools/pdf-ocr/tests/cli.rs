//! Offline CLI tests: only the external renderer/OCR processes are replaced.
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Output, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::RwLock;

static NEXT: AtomicUsize = AtomicUsize::new(0);
/// Held for writing while a program file is written and for reading while a child is started.
/// A child started while another test still has a program open for writing holds that descriptor
/// until its own exec, and running the program in that moment fails with "Text file busy".
static PROGRAMS: RwLock<()> = RwLock::new(());
/// `Command::output`, with the start of the child kept apart from the writing of program files.
fn output(command: &mut Command) -> Output {
    let child = {
        let _starting = PROGRAMS.read().unwrap();
        command
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap()
    };
    child.wait_with_output().unwrap()
}
struct Sandbox(PathBuf);
impl Sandbox {
    fn new() -> Self {
        // Keep all scratch inside the repository, including in a fresh checkout.
        let scratch = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../_tmp");
        fs::create_dir_all(&scratch).unwrap();
        let scratch = scratch.canonicalize().unwrap();
        // Exclusive creation avoids collisions, without time or global environment changes.
        loop {
            let p = scratch.join(format!(
                "pdf-ocr-test-{}-{}",
                std::process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            ));
            match fs::create_dir(&p) {
                Ok(()) => return Self(p),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => panic!("temporary directory: {e}"),
            }
        }
    }
    fn script(&self, name: &str, body: &str) {
        let p = self.0.join(name);
        let _writing = PROGRAMS.write().unwrap();
        fs::write(&p, format!("#!/bin/sh\n{body}\n")).unwrap();
        fs::set_permissions(p, fs::Permissions::from_mode(0o755)).unwrap();
    }
    fn command(&self, program: impl AsRef<Path>) -> Command {
        let mut c = Command::new(program.as_ref());
        c.env_clear()
            .env("PATH", &self.0)
            .env("ST_VAR", &self.0)
            .env("ST_ROOT", &self.0)
            .env("ST_RUN_ID", "test")
            .env("HOME", &self.0)
            .env("TMPDIR", &self.0)
            .env("LOG", self.0.join("argv"))
            .env("NO_COLOR", "1")
            .current_dir(&self.0);
        c
    }
    fn run(&self, args: &[&str]) -> Output {
        output(self.command(env!("CARGO_BIN_EXE_pdf-ocr")).args(args))
    }
    fn renderer(&self, mode: &str) {
        self.script(
            "pdftoppm",
            &format!(
                r#"
printf 'pdftoppm\n' >> "$LOG"
printf '%s\n' "$@" >> "$LOG"
for arg do prefix=$arg; done
{mode}
"#
            ),
        );
    }
    fn images(&self) {
        image::RgbImage::new(200, 400)
            .save(self.0.join("image.png"))
            .unwrap();
        self.renderer(
            r#"/bin/cp "$ST_VAR/image.png" "$prefix-010.png"
/bin/cp "$ST_VAR/image.png" "$prefix-002.png"
printf ignored > "${prefix}.txt""#,
        );
    }
    fn tsv(&self, text: &str) {
        fs::write(self.0.join("response"), text).unwrap();
        self.script(
            "tesseract",
            r#"printf 'tesseract\n' >> "$LOG"
printf '%s\n' "$@" >> "$LOG"
/bin/cat "$ST_VAR/response""#,
        );
    }
    fn log(&self) -> String {
        fs::read_to_string(self.0.join("argv")).unwrap()
    }
}
impl Drop for Sandbox {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}
fn strings(out: &Output, code: i32) -> (String, String) {
    let stdout = String::from_utf8(out.stdout.clone()).unwrap();
    let stderr = String::from_utf8(out.stderr.clone()).unwrap();
    assert_eq!(
        out.status.code(),
        Some(code),
        "stdout={stdout}\nstderr={stderr}"
    );
    (stdout, stderr)
}
fn usage() -> String {
    let s = Sandbox::new();
    strings(&s.run(&["--help"]), 0).0
}
const TSV: &str = "header\n\
5\t1\t2\t1\t1\t1\t40\t40\t10\t10\t70\tlater\n\
5\t1\t1\t1\t1\t1\t10\t20\t20\t10\t80\t café \n\
5\t1\t1\t1\t1\t2\t32\t18\t8\t14\t100\tworld\n\
5\t1\t1\t1\t2\t1\t0\t0\t1\t1\t60\tboundary\n\
5\t1\t1\t1\t3\t1\tbad\t0\t1\t1\t59\tdrop\n\
5\t1\t1\t1\t3\t1\t0\t0\t1\t1\tbad\tdrop\n\
5\t1\t1\t1\t3\t1\t0\t0\t1\t1\t99\t \n\
4\t1\t1\t1\t3\t1\t0\t0\t1\t1\t99\tnonword\nshort\n";

#[test]
fn test_help_and_usage_errors() {
    let s = Sandbox::new();
    let help = usage();
    assert!(help.starts_with("pdf-ocr — OCR scanned PDF pages into text + boxes\n\nUSAGE:\n"));
    for flag in [
        "--engine",
        "--device",
        "--dpi",
        "--pages",
        "--lang",
        "--min-confidence",
    ] {
        assert!(help.contains(flag));
    }
    for flag in ["--help", "-h"] {
        assert_eq!(strings(&s.run(&[flag]), 0), (help.clone(), String::new()));
    }
    for (args, error) in [
        (vec![], "missing <file.pdf>"),
        (vec!["--bad"], "unexpected argument: --bad"),
        (vec!["a.pdf", "b.pdf"], "unexpected argument: b.pdf"),
    ] {
        assert_eq!(
            strings(&s.run(&args), 2),
            (String::new(), format!("pdf-ocr: {error}\n\n{help}\n"))
        );
    }
    assert!(!s.0.join("argv").exists());
}

fn assert_usage(args: &[&str], message: &str) {
    let s = Sandbox::new();
    s.renderer("exit 0");
    let out = s.run(args);
    assert!(!s.0.join("argv").exists(), "pdftoppm ran for {args:?}");
    assert_eq!(
        strings(&out, 2),
        (
            String::new(),
            format!("pdf-ocr: {message}\n\n{}\n", usage())
        )
    );
}

macro_rules! usage_case {
    ($name:ident, $args:expr, $message:expr) => {
        #[test]
        fn $name() {
            assert_usage($args, $message);
        }
    };
}
usage_case!(test_missing_engine, &["--engine"], "--engine needs a value");
usage_case!(test_missing_device, &["--device"], "--device needs a value");
usage_case!(test_missing_lang, &["--lang"], "--lang needs a value");
usage_case!(test_missing_pages, &["--pages"], "--pages needs a value");
usage_case!(test_missing_dpi, &["--dpi"], "--dpi needs a value");
usage_case!(
    test_missing_confidence,
    &["--min-confidence"],
    "--min-confidence needs a value"
);
usage_case!(
    test_bad_dpi,
    &["scan.pdf", "--dpi", "x"],
    "--dpi must be a positive integer (got: x)"
);
usage_case!(
    test_zero_dpi,
    &["scan.pdf", "--dpi", "0"],
    "--dpi must be a positive integer (got: 0)"
);
usage_case!(
    test_bad_confidence,
    &["scan.pdf", "--min-confidence", "x"],
    "--min-confidence must be a number from 0 to 100 (got: x)"
);
usage_case!(
    test_nan_confidence,
    &["scan.pdf", "--min-confidence", "nan"],
    "--min-confidence must be a number from 0 to 100 (got: nan)"
);
usage_case!(
    test_negative_confidence,
    &["scan.pdf", "--min-confidence", "-5"],
    "--min-confidence must be a number from 0 to 100 (got: -5)"
);
usage_case!(
    test_high_confidence,
    &["scan.pdf", "--min-confidence", "101"],
    "--min-confidence must be a number from 0 to 100 (got: 101)"
);
usage_case!(
    test_bad_pages,
    &["scan.pdf", "--pages", "x"],
    "--pages must be N, A-B, A- or -B (got: x)"
);
usage_case!(
    test_bad_start,
    &["scan.pdf", "--pages", "x-2"],
    "--pages must be N, A-B, A- or -B (got: x-2)"
);
usage_case!(
    test_bad_end,
    &["scan.pdf", "--pages", "2-x"],
    "--pages must be N, A-B, A- or -B (got: 2-x)"
);
usage_case!(
    test_zero_page,
    &["scan.pdf", "--pages", "0"],
    "--pages: page numbers start at 1 (got: 0)"
);
usage_case!(
    test_zero_start,
    &["scan.pdf", "--pages", "0-3"],
    "--pages: page numbers start at 1 (got: 0-3)"
);
usage_case!(
    test_reversed_pages,
    &["scan.pdf", "--pages", "9-5"],
    "--pages: start 9 is after end 5"
);
usage_case!(
    test_unknown_engine,
    &["scan.pdf", "--engine", "x"],
    "unknown --engine 'x' (choose tesseract or oar-ocr)"
);
usage_case!(
    test_unknown_device,
    &["scan.pdf", "--device", "gpu"],
    "unknown --device 'gpu' (cpu, cuda or cuda:N)"
);
usage_case!(
    test_cudax_device,
    &["scan.pdf", "--device", "cudax"],
    "unknown --device 'cudax' (cpu, cuda or cuda:N)"
);

#[test]
fn test_success_json_commands_and_tsv_grouping() {
    let s = Sandbox::new();
    s.images();
    s.tsv(TSV);
    let (out, err) = strings(
        &s.run(&[
            "scan space.pdf",
            "--dpi",
            "144",
            "--pages",
            "2-10",
            "--lang",
            "fra+eng",
            "--min-confidence",
            "60",
            "--engine",
            "tesseract",
            "--device",
            "cpu",
        ]),
        0,
    );
    let region = serde_json::json!([
        {"text":"café world", "confidence":90.0, "bbox":[5.0,184.0,20.0,191.0]},
        {"text":"boundary", "confidence":60.0, "bbox":[0.0,199.5,0.5,200.0]},
        {"text":"later", "confidence":70.0, "bbox":[20.0,175.0,25.0,180.0]}
    ]);
    let expected = serde_json::json!({
        "source_uri":"scan space.pdf", "engine":"tesseract", "device":"cpu", "dpi":144,
        "page_count":2, "char_count":50, "text_source":"tesseract",
        "pages": ([2,10].map(|n| serde_json::json!({"page_number":n,"width_pt":100.0,"height_pt":200.0,
            "region_count":3,"char_count":25,"text":"café world\nboundary\nlater","regions":region})))
    });
    assert_eq!(
        serde_json::from_str::<serde_json::Value>(&out).unwrap(),
        expected
    );
    assert!(out.starts_with("{\n  \"source_uri\":"));
    assert!(out.ends_with("\n}\n"));
    assert_eq!(err, "pdf-ocr: rendering pages @144dpi via pdftoppm …\npdf-ocr: engine=tesseract · 2 page(s)\n  page 2: 3 line(s), 25 chars\n  page 10: 3 line(s), 25 chars\n");
    let prefix = s.0.join("tmp/pdf-ocr/test/pg").display().to_string();
    assert_eq!(s.log(), format!("pdftoppm\n-r\n144\n-png\n-f\n2\n-l\n10\nscan space.pdf\n{prefix}\ntesseract\n{prefix}-002.png\nstdout\n-l\nfra+eng\ntsv\ntesseract\n{prefix}-010.png\nstdout\n-l\nfra+eng\ntsv\n"));
    assert!(s.0.join("tmp/pdf-ocr/test/pg-002.png").is_file());
}

#[test]
fn test_defaults_empty_ocr_and_page_ranges() {
    for (args, bounds) in [
        (vec![], ""),
        (vec!["--pages", "5"], "-f\n5\n-l\n5\n"),
        (vec!["--pages", "5-"], "-f\n5\n"),
        (vec!["--pages", "-9"], "-l\n9\n"),
    ] {
        let s = Sandbox::new();
        s.images();
        s.tsv("header\n");
        let mut argv = vec!["scan.pdf"];
        argv.extend(args);
        let (out, err) = strings(&s.run(&argv), 0);
        let v: serde_json::Value = serde_json::from_str(&out).unwrap();
        assert_eq!(v["dpi"], 200);
        assert_eq!(v["device"], "cpu");
        assert_eq!(v["char_count"], 0);
        assert_eq!(v["pages"][0]["regions"], serde_json::json!([]));
        assert_eq!(v["pages"][0]["text"], "");
        assert_eq!(v["pages"][0]["width_pt"], 72.0);
        assert_eq!(v["pages"][0]["height_pt"], 144.0);
        assert_eq!(err, "pdf-ocr: rendering pages @200dpi via pdftoppm …\npdf-ocr: engine=tesseract · 2 page(s)\n  page 2: 0 line(s), 0 chars\n  page 10: 0 line(s), 0 chars\n");
        let prefix = s.0.join("tmp/pdf-ocr/test/pg").display().to_string();
        assert_eq!(s.log(), format!("pdftoppm\n-r\n200\n-png\n{bounds}scan.pdf\n{prefix}\ntesseract\n{prefix}-002.png\nstdout\n-l\neng\ntsv\ntesseract\n{prefix}-010.png\nstdout\n-l\neng\ntsv\n"));
    }
}

#[test]
fn test_default_confidence_and_invalid_group_keys() {
    let s = Sandbox::new();
    s.images();
    s.tsv("header\n5\t1\tx\tx\tx\t1\t0\t0\t2\t2\t50\tkept\n5\t1\t1\t1\t1\t1\t0\t0\t2\t2\t49\tdropped\n");
    let (out, _) = strings(&s.run(&["scan.pdf"]), 0);
    let value: serde_json::Value = serde_json::from_str(&out).unwrap();
    assert_eq!(value["char_count"], 8);
    assert_eq!(value["pages"][0]["text"], "kept");
    assert_eq!(
        value["pages"][0]["regions"],
        serde_json::json!([
            {"text":"kept", "confidence":50.0,"bbox":[0.0,143.3,0.7,144.0]}
        ])
    );
}

#[test]
fn test_render_and_engine_failures() {
    for (mode, error) in [
        ("exit 7", "pdftoppm failed to render scan.pdf"),
        ("exit 0", "no pages rendered from scan.pdf"),
    ] {
        let s = Sandbox::new();
        s.renderer(mode);
        let args = vec!["scan.pdf"];
        assert_eq!(
            strings(&s.run(&args), 1),
            (
                String::new(),
                format!(
                    "pdf-ocr: rendering pages @200dpi via pdftoppm …\npdf-ocr: error: {error}\n"
                )
            )
        );
    }
}

#[test]
fn test_ocr_failures_and_invalid_geometry() {
    for (script, message) in [
        (
            "printf '  engine broke  \\n' >&2; exit 9".to_string(),
            "tesseract failed: engine broke",
        ),
        (
            "printf 'header\\n5\\t1\\t1\\t1\\t1\\t1\\tbad\\t0\\t1\\t1\\t90\\tword\\n'".to_string(),
            "invalid float literal",
        ),
    ] {
        let s = Sandbox::new();
        s.images();
        s.script("tesseract", &script);
        assert_eq!(strings(&s.run(&["scan.pdf"]), 1), (String::new(), format!("pdf-ocr: rendering pages @200dpi via pdftoppm …\npdf-ocr: engine=tesseract · 2 page(s)\npdf-ocr: error: {message}\n")));
    }
}

#[test]
fn test_missing_programs_bad_image_and_scratch_directory() {
    let s = Sandbox::new();
    assert_eq!(strings(&s.run(&["scan.pdf"]), 1).1, "pdf-ocr: rendering pages @200dpi via pdftoppm …\npdf-ocr: error: running `pdftoppm` (install poppler-utils): No such file or directory (os error 2)\n");
    s.images();
    assert_eq!(strings(&s.run(&["scan.pdf"]), 1).1, "pdf-ocr: rendering pages @200dpi via pdftoppm …\npdf-ocr: engine=tesseract · 2 page(s)\npdf-ocr: error: running `tesseract` (is it installed?): No such file or directory (os error 2)\n");
    let s = Sandbox::new();
    s.renderer("printf bad > \"$prefix-001.png\"");
    let (out, err) = strings(&s.run(&["scan.pdf"]), 1);
    assert!(out.is_empty());
    assert_eq!(err, format!("pdf-ocr: rendering pages @200dpi via pdftoppm …\npdf-ocr: engine=tesseract · 1 page(s)\npdf-ocr: error: reading {}/tmp/pdf-ocr/test/pg-001.png: unexpected end of file\n", s.0.display()));
    let s = Sandbox::new();
    fs::write(s.0.join("tmp"), "blocked").unwrap();
    assert_eq!(strings(&s.run(&["scan.pdf"]), 1), (String::new(), format!("pdf-ocr: rendering pages @200dpi via pdftoppm …\npdf-ocr: error: creating {}/tmp/pdf-ocr/test: Not a directory (os error 20)\n", s.0.display())));
}

#[test]
fn test_launcher_help_build_failure_and_exec() {
    let s = Sandbox::new();
    let repo = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    // Run the real launcher. Cargo is deliberately unable to build or access a network.
    for tool in ["dirname", "awk", "sh", "grep", "basename"] {
        s.script(tool, &format!("exec /usr/bin/{tool} \"$@\""));
    }
    let source = fs::read_to_string(repo.join("bin/pdf-ocr")).unwrap();
    let man = source
        .split("# MANPAGE >>>\n")
        .nth(1)
        .unwrap()
        .split("# MANPAGE <<<")
        .next()
        .unwrap();
    let expected = man
        .lines()
        .map(|l| {
            format!(
                "{}\n",
                l.strip_prefix("# ")
                    .unwrap_or(l.strip_prefix('#').unwrap_or(l))
            )
        })
        .collect::<String>();
    assert_eq!(
        strings(
            &output(s.command(repo.join("bin/pdf-ocr")).arg("--help")),
            0
        ),
        (expected.clone(), String::new())
    );
    // Copy the launcher verbatim so the release executable/build artifacts stay temporary.
    fs::create_dir(s.0.join("bin")).unwrap();
    {
        let _writing = PROGRAMS.write().unwrap();
        fs::copy(repo.join("bin/pdf-ocr"), s.0.join("bin/pdf-ocr")).unwrap();
    }
    s.script(
        "cargo",
        "printf '%s\\n' \"$@\" > \"$LOG\"; printf 'build unavailable\\n' >&2; exit 73",
    );
    let actual = output(s.command(repo.join("bin/pdf-ocr")).arg("--bad"));
    if repo.join("tools/pdf-ocr/target/release/pdf-ocr").exists() {
        assert_eq!(
            strings(&actual, 2),
            (
                String::new(),
                format!("pdf-ocr: unexpected argument: --bad\n\n{}\n", usage())
            )
        );
    } else {
        assert_eq!(
            strings(&actual, 73),
            (String::new(), "build unavailable\n".into())
        );
        assert_eq!(
            s.log(),
            format!(
                "build\n--quiet\n--release\n--manifest-path\n{}/tools/pdf-ocr/Cargo.toml\n",
                repo.canonicalize().unwrap().display()
            )
        );
    }
    assert_eq!(
        strings(
            &output(s.command(s.0.join("bin/pdf-ocr")).arg("scan.pdf")),
            73
        ),
        (String::new(), "build unavailable\n".into())
    );
    assert_eq!(
        s.log(),
        format!(
            "build\n--quiet\n--release\n--manifest-path\n{}/tools/pdf-ocr/Cargo.toml\n",
            s.0.display()
        )
    );
    let release = s.0.join("tools/pdf-ocr/target/release");
    fs::create_dir_all(&release).unwrap();
    std::os::unix::fs::symlink(env!("CARGO_BIN_EXE_pdf-ocr"), release.join("pdf-ocr")).unwrap();
    assert_eq!(
        strings(&output(s.command(s.0.join("bin/pdf-ocr")).arg("--bad")), 2),
        (
            String::new(),
            format!("pdf-ocr: unexpected argument: --bad\n\n{}\n", usage())
        )
    );
}
