//! Drift tests for `docs/architecture.md` against the source tree.
//!
//! - Every file in `src/commands/` has a row in the dispatch table, and every
//!   row names a file that exists.
//! - Every top-level module in `src/` is named.
//! - The "Embedded Defaults" list equals the `defaults/` entries that the
//!   sources actually embed with `include_str!` / `include_bytes!`.

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

const ARCHITECTURE: &str = include_str!("../docs/architecture.md");

fn src_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("src")
}

fn rust_files(dir: &Path, out: &mut Vec<PathBuf>) {
    for entry in std::fs::read_dir(dir).unwrap().flatten() {
        let path = entry.path();
        if path.is_dir() {
            rust_files(&path, out);
        } else if path.extension().is_some_and(|e| e == "rs") {
            out.push(path);
        }
    }
}

fn stems(dir: &Path) -> BTreeSet<String> {
    std::fs::read_dir(dir)
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.extension().is_some_and(|e| e == "rs"))
        .filter_map(|p| p.file_name().map(|n| n.to_string_lossy().into_owned()))
        .collect()
}

/// Inline code spans in `text` that name a `.rs` file.
fn rust_spans(text: &str) -> BTreeSet<String> {
    text.split('`')
        .skip(1)
        .step_by(2)
        .filter(|span| Path::new(span).extension().is_some_and(|e| e == "rs"))
        .map(str::to_string)
        .collect()
}

#[test]
fn dispatch_table_lists_exactly_the_command_modules() {
    let mut real = stems(&src_dir().join("commands"));
    real.remove("mod.rs");
    let documented: BTreeSet<String> = rust_spans(ARCHITECTURE)
        .iter()
        .filter_map(|s| s.strip_prefix("commands/"))
        .map(str::to_string)
        .collect();
    assert_eq!(
        documented, real,
        "docs/architecture.md command table differs from src/commands/"
    );
}

#[test]
fn every_top_level_module_is_named() {
    let spans = rust_spans(ARCHITECTURE);
    let missing: Vec<String> = stems(&src_dir())
        .into_iter()
        .filter(|m| {
            !spans
                .iter()
                .any(|s| s == m || s.ends_with(&format!("src/{m}")))
        })
        .collect();
    assert!(
        missing.is_empty(),
        "docs/architecture.md does not name src/ modules: {missing:?}"
    );
}

/// The first path segment after `defaults/` in each embedded path, with a
/// trailing `/` for directories: `skills/`, `health.toml`.
fn embedded_defaults() -> BTreeSet<String> {
    let mut files = Vec::new();
    rust_files(&src_dir(), &mut files);
    let mut out = BTreeSet::new();
    for file in files {
        let text = std::fs::read_to_string(&file).unwrap();
        // The path literal that follows each `include_str!(` / `include_bytes!(`.
        let paths = text
            .split("include_str!(")
            .skip(1)
            .chain(text.split("include_bytes!(").skip(1))
            .filter_map(|after| after.split('"').nth(1));
        for path in paths {
            let Some((_, rest)) = path.split_once("defaults/") else {
                continue;
            };
            match rest.split_once('/') {
                Some((dir, _)) => out.insert(format!("{dir}/")),
                None => out.insert(rest.to_string()),
            };
        }
    }
    out
}

#[test]
fn embedded_defaults_list_matches_the_includes() {
    let documented: BTreeSet<String> = ARCHITECTURE
        .lines()
        .skip_while(|l| l.trim() != "## Embedded Defaults")
        .skip(1)
        .take_while(|l| !l.starts_with("## "))
        .filter_map(|l| l.strip_prefix("- `tools/repo/defaults/"))
        .filter_map(|l| l.split('`').next())
        .map(str::to_string)
        .collect();
    let embedded = embedded_defaults();
    assert!(embedded.contains("skills/"), "{embedded:?}");
    assert_eq!(
        documented, embedded,
        "docs/architecture.md Embedded Defaults differs from what src/ embeds"
    );
}
