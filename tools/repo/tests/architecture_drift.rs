//! Drift tests for `docs/architecture.md` against the source tree.
//!
//! - Every file in `src/commands/` has a row in the table under
//!   `## Command Dispatch Layer`, and every row names a file that exists.
//!   Mentions elsewhere in the document do not count.
//! - Every module of the shipped crate is named: the tree is walked from
//!   `src/lib.rs` and `src/main.rs` through their `mod` declarations, into
//!   directory modules such as `plugin/` and `commands/`.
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

/// The lines under the first `## ` heading that starts with `heading`, up to
/// the next `## ` heading.
fn h2_section<'a>(text: &'a str, heading: &str) -> Vec<&'a str> {
    let mut lines = text.lines().skip_while(|l| {
        !l.strip_prefix("## ")
            .is_some_and(|h| h.starts_with(heading))
    });
    assert!(
        lines.next().is_some(),
        "docs/architecture.md has no `## {heading}` section"
    );
    lines.take_while(|l| !l.starts_with("## ")).collect()
}

/// The first cell of every body row of the Markdown tables in `lines`.
fn first_cells<'a>(lines: &[&'a str]) -> Vec<&'a str> {
    lines
        .iter()
        .filter_map(|l| l.trim().strip_prefix('|'))
        .filter_map(|l| l.split('|').next())
        .map(str::trim)
        .filter(|cell| !cell.is_empty() && !cell.starts_with('-'))
        .skip(1) // the header row
        .collect()
}

/// The `commands/` files named by the dispatch table, and the cells that
/// name anything else.
fn dispatch_table(text: &str) -> (BTreeSet<String>, Vec<String>) {
    let mut files = BTreeSet::new();
    let mut other = Vec::new();
    for cell in first_cells(&h2_section(text, "Command Dispatch Layer")) {
        match cell
            .strip_prefix("`commands/")
            .and_then(|c| c.strip_suffix('`'))
        {
            Some(file) => {
                files.insert(file.to_string());
            }
            None => other.push(cell.to_string()),
        }
    }
    (files, other)
}

#[test]
fn dispatch_table_lists_exactly_the_command_modules() {
    let mut real = stems(&src_dir().join("commands"));
    real.remove("mod.rs");
    let (documented, other) = dispatch_table(ARCHITECTURE);
    assert!(
        other.is_empty(),
        "dispatch table rows that name no commands/ file: {other:?}"
    );
    assert_eq!(
        documented, real,
        "docs/architecture.md command table differs from src/commands/"
    );
}

#[test]
fn dispatch_table_ignores_mentions_outside_the_table() {
    let text = "\
## Entry Point

Routes unknown names to `commands/external.rs`.

## Command Dispatch Layer (`commands/`)

| File | Dispatches to |
|------|---------------|
| `commands/init.rs` | init |

## Core Support Modules

See `commands/docs.rs`.
";
    let (files, other) = dispatch_table(text);
    assert_eq!(files, BTreeSet::from(["init.rs".to_string()]));
    assert!(other.is_empty(), "{other:?}");
}

/// The modules `text` declares with `mod <name>;` (any visibility), except
/// those gated behind `#[cfg(test)]`, which are not part of the shipped crate.
/// Inline modules (`mod tests { ... }`) have no file of their own.
fn declared_modules(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut test_only = false;
    for line in text.lines().map(str::trim) {
        if line.is_empty() || line.starts_with("//") {
            continue;
        }
        if line.starts_with("#[") {
            test_only |= line == "#[cfg(test)]";
            continue;
        }
        let item = line
            .strip_prefix("pub ")
            .or_else(|| line.strip_prefix("pub(crate) "))
            .unwrap_or(line);
        if let Some(name) = item.strip_prefix("mod ").and_then(|r| r.strip_suffix(';'))
            && !test_only
        {
            out.push(name.trim().to_string());
        }
        test_only = false;
    }
    out
}

/// Every module of the crate below `src/`, walked from the crate roots
/// (`lib.rs`, `main.rs`) through their `mod` declarations: the path relative
/// to `src/`, with a trailing `/` for a directory module (`plugin/`) and the
/// file name otherwise (`plugin/manifest.rs`).
fn crate_modules() -> BTreeSet<String> {
    let src = src_dir();
    let mut out: BTreeSet<String> = ["lib.rs", "main.rs"].map(String::from).into();
    // (file to read, directory its child modules live in, their relative prefix)
    let mut queue: Vec<(PathBuf, PathBuf, String)> = ["lib.rs", "main.rs"]
        .map(|root| (src.join(root), src.clone(), String::new()))
        .to_vec();
    while let Some((file, dir, prefix)) = queue.pop() {
        let text = std::fs::read_to_string(&file).unwrap();
        for name in declared_modules(&text) {
            let flat = dir.join(format!("{name}.rs"));
            let nested = dir.join(&name).join("mod.rs");
            if flat.is_file() {
                out.insert(format!("{prefix}{name}.rs"));
                queue.push((flat, dir.join(&name), format!("{prefix}{name}/")));
            } else if nested.is_file() {
                out.insert(format!("{prefix}{name}/"));
                queue.push((nested, dir.join(&name), format!("{prefix}{name}/")));
            } else {
                panic!("{} declares `mod {name}` with no file", file.display());
            }
        }
    }
    out
}

/// Whether `span` names `path` (relative to `src/`) on its own or behind a
/// longer prefix ending in `src/`: `cli.rs`, `tools/repo/src/plugin/builtin/`.
fn names_path(span: &str, path: &str) -> bool {
    span == path || span.ends_with(&format!("src/{path}"))
}

/// The modules `text` does not name. A module is named by a code span holding
/// its path relative to `src/` (see [`names_path`]), or by its bare file name
/// inside a `## ` section that names its parent directory module.
fn unnamed_modules(text: &str, modules: &BTreeSet<String>) -> Vec<String> {
    let mut sections: Vec<BTreeSet<String>> = vec![BTreeSet::new()];
    for line in text.lines() {
        if line.starts_with("## ") {
            sections.push(BTreeSet::new());
        }
        if let Some(spans) = sections.last_mut() {
            spans.extend(line.split('`').skip(1).step_by(2).map(str::to_string));
        }
    }
    modules
        .iter()
        .filter(|module| {
            // `plugin/builtin/` -> (`plugin/`, `builtin/`); `cli.rs` -> (``, `cli.rs`).
            let (parent, own) = match module.trim_end_matches('/').rfind('/') {
                Some(i) => (&module[..=i], &module[i + 1..]),
                None => ("", module.as_str()),
            };
            let anywhere = sections.iter().flatten().any(|s| names_path(s, module));
            let in_parent = !parent.is_empty()
                && sections.iter().any(|spans| {
                    spans.iter().any(|s| names_path(s, parent)) && spans.contains(own)
                });
            !(anywhere || in_parent)
        })
        .cloned()
        .collect()
}

#[test]
fn every_module_is_named() {
    let modules = crate_modules();
    for expected in [
        "cli.rs",
        "plugin/",
        "plugin/manifest.rs",
        "commands/external.rs",
    ] {
        assert!(modules.contains(expected), "{expected} not in {modules:?}");
    }
    let missing = unnamed_modules(ARCHITECTURE, &modules);
    assert!(
        missing.is_empty(),
        "docs/architecture.md does not name src/ modules: {missing:?}"
    );
}

#[test]
fn declared_modules_skips_inline_and_test_only_modules() {
    let text = "\
pub mod a;
mod b;
#[cfg(test)]
mod helpers;
pub(crate) mod c;
#[cfg(test)]
mod tests {
}
";
    assert_eq!(declared_modules(text), ["a", "b", "c"]);
}

#[test]
fn unnamed_modules_scopes_bare_file_names_to_their_parent_section() {
    let modules: BTreeSet<String> = ["cli.rs", "plugin/", "plugin/manifest.rs", "x/", "x/docs.rs"]
        .map(String::from)
        .into();
    let text = "\
## Core

### `cli.rs`

### `plugin/`

Manifests: `manifest.rs`.

## Other (`x/`)

See `commands/docs.rs`, `tools/repo/src/x/`.
";
    assert_eq!(unnamed_modules(text, &modules), ["x/docs.rs"]);
    let without_plugin = text.replace("### `plugin/`", "### plugins");
    assert_eq!(
        unnamed_modules(&without_plugin, &modules),
        ["plugin/", "plugin/manifest.rs", "x/docs.rs"]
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
