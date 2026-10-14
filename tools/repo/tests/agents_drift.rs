//! Drift tests for `AGENTS.md` against the binary and the CLI reference.
//!
//! - Running the "Bootstrap a New Repository" commands in an empty repository
//!   creates exactly the tree the section says it creates, with the stated
//!   number of entries in each counted directory.
//! - The exit-code table lists the same codes as `docs/cli-reference.md`.

use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

const AGENTS: &str = include_str!("../AGENTS.md");
const REFERENCE: &str = include_str!("../docs/cli-reference.md");

static NEXT_ID: AtomicU64 = AtomicU64::new(0);

fn temp_dir(name: &str) -> PathBuf {
    let unique = NEXT_ID.fetch_add(1, Ordering::Relaxed);
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let path = std::env::temp_dir().join(format!("therepo-{name}-{nanos}-{unique}"));
    std::fs::create_dir_all(&path).unwrap();
    path
}

/// The body of the first fenced block after the first line containing `marker`.
fn fence_after(text: &str, marker: &str) -> Vec<String> {
    let mut lines = text.lines().skip_while(|l| !l.contains(marker));
    lines.next();
    let mut lines = lines.skip_while(|l| !l.trim_start().starts_with("```"));
    lines.next();
    lines
        .take_while(|l| !l.trim_start().starts_with("```"))
        .map(str::to_string)
        .collect()
}

/// The documented tree: top-level entries and `.repo/` children, with a
/// trailing `/` for directories, mapped to the count in `(N <noun>)`, if any.
fn documented_tree(block: &[String]) -> BTreeMap<String, Option<usize>> {
    let mut tree = BTreeMap::new();
    let mut parent = String::new();
    for line in block {
        let (entry, comment) = line.split_once('#').unwrap_or((line, ""));
        let name = entry.trim();
        if name.is_empty() {
            continue;
        }
        let path = if entry.starts_with(' ') {
            format!("{parent}{name}")
        } else {
            parent = name.to_string();
            name.to_string()
        };
        let count = comment
            .split_once('(')
            .and_then(|(_, inner)| inner.split_whitespace().next())
            .and_then(|n| n.parse().ok());
        tree.insert(path, count);
    }
    tree
}

/// What exists in `root`: top-level entries and `.repo/` children, with a
/// trailing `/` for directories, mapped to each directory's entry count.
fn actual_tree(root: &Path) -> BTreeMap<String, Option<usize>> {
    fn entries(dir: &Path) -> Vec<(String, PathBuf)> {
        let mut out: Vec<(String, PathBuf)> = std::fs::read_dir(dir)
            .unwrap()
            .flatten()
            .map(|e| {
                let path = e.path();
                let mut name = e.file_name().to_string_lossy().into_owned();
                if path.is_dir() {
                    name.push('/');
                }
                (name, path)
            })
            .collect();
        out.sort();
        out
    }
    let count = |path: &Path| path.is_dir().then(|| entries(path).len());

    let mut tree = BTreeMap::new();
    for (name, path) in entries(root).into_iter().filter(|(n, _)| n != ".git/") {
        if name == ".repo/" {
            for (child, child_path) in entries(&path) {
                tree.insert(format!("{name}{child}"), count(&child_path));
            }
        }
        tree.insert(name, count(&path));
    }
    tree
}

#[test]
fn bootstrap_commands_create_the_documented_tree() {
    let commands: Vec<Vec<String>> = fence_after(AGENTS, "## 2. Bootstrap")
        .iter()
        .map(|l| l.trim())
        .filter(|l| !l.is_empty() && !l.starts_with('#'))
        .map(|l| l.split_whitespace().map(str::to_string).collect())
        .collect();
    assert!(!commands.is_empty(), "AGENTS.md section 2 has no commands");

    let repo_root = temp_dir("agents-bootstrap");
    std::fs::create_dir_all(repo_root.join(".git")).unwrap();
    let home = temp_dir("agents-bootstrap-home");
    for argv in &commands {
        assert_eq!(
            argv[0], "repo",
            "bootstrap step is not a repo command: {argv:?}"
        );
        let output = Command::new(env!("CARGO_BIN_EXE_repo"))
            .args(&argv[1..])
            .current_dir(&repo_root)
            .env("HOME", &home)
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{argv:?} failed: {}",
            String::from_utf8_lossy(&output.stderr)
        );
    }

    let actual = actual_tree(&repo_root);
    std::fs::remove_dir_all(&repo_root).ok();
    std::fs::remove_dir_all(&home).ok();

    let documented = documented_tree(&fence_after(AGENTS, "This creates:"));
    let doc_paths: BTreeSet<&String> = documented.keys().collect();
    let real_paths: BTreeSet<&String> = actual.keys().collect();
    assert_eq!(
        doc_paths, real_paths,
        "AGENTS.md section 2 tree differs from what its commands create"
    );
    for (path, stated) in &documented {
        if let Some(n) = stated {
            assert_eq!(
                actual[path],
                Some(*n),
                "AGENTS.md states {n} entries in {path}"
            );
        }
    }
}

#[test]
fn documented_tree_reads_entries_and_counts() {
    let block: Vec<String> = [
        "CLAUDE.md          # written if missing",
        ".repo/",
        "  skills/          # Skills (48 skills)",
        "  health.toml",
    ]
    .map(String::from)
    .to_vec();
    let tree = documented_tree(&block);
    assert_eq!(
        tree.into_iter().collect::<Vec<_>>(),
        vec![
            (".repo/".to_string(), None),
            (".repo/health.toml".to_string(), None),
            (".repo/skills/".to_string(), Some(48)),
            ("CLAUDE.md".to_string(), None),
        ]
    );
}

/// The first-column values of the table under the first heading containing
/// `heading`, without the header and separator rows.
fn exit_codes(text: &str, heading: &str) -> BTreeSet<String> {
    text.lines()
        .skip_while(|l| !(l.starts_with('#') && l.contains(heading)))
        .skip(1)
        .take_while(|l| !l.starts_with('#'))
        .filter_map(|l| l.strip_prefix('|'))
        .filter_map(|l| l.split('|').next())
        .map(|cell| cell.trim().to_string())
        .filter(|cell| cell != "Code" && !cell.starts_with('-'))
        .collect()
}

#[test]
fn agents_exit_codes_match_the_cli_reference() {
    let reference = exit_codes(REFERENCE, "Exit Status");
    assert!(reference.contains("127"), "{reference:?}");
    assert_eq!(
        exit_codes(AGENTS, "Exit Codes"),
        reference,
        "AGENTS.md exit-code table differs from docs/cli-reference.md"
    );
}
