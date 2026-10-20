//! Drift tests for the task guides in `docs/` against the binary.
//!
//! - `docs/quickstart.md` lists every top-level command clap defines, and
//!   every `.repo/` path in its "What Gets Created" list exists after
//!   `repo init`.
//! - Running the commands in `docs/how-to-bootstrap-repo-metadata.md` in an
//!   empty repository succeeds and creates every `.repo/` path its steps name;
//!   the guide uses `repo init`, the one-step bootstrap.

use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use clap::CommandFactory;
use repo::cli::Cli;

const QUICKSTART: &str = include_str!("../docs/quickstart.md");
const HOW_TO: &str = include_str!("../docs/how-to-bootstrap-repo-metadata.md");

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

/// Run `repo <args>` in `root` with `$HOME` at `home`; panic on failure.
fn run_repo(root: &Path, home: &Path, args: &[&str]) {
    let output = Command::new(env!("CARGO_BIN_EXE_repo"))
        .args(args)
        .current_dir(root)
        .env("HOME", home)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "repo {args:?} failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
}

/// The lines from the heading that starts with `heading` up to the next
/// heading of the same or a higher level.
fn section<'a>(text: &'a str, heading: &str) -> Vec<&'a str> {
    let level = heading.chars().take_while(|&c| c == '#').count();
    let mut lines = text.lines().skip_while(|l| !l.starts_with(heading));
    lines.next();
    lines
        .take_while(|l| {
            let hashes = l.chars().take_while(|&c| c == '#').count();
            hashes == 0 || hashes > level
        })
        .collect()
}

/// Inline code spans in `lines` that start with `.repo/`.
fn repo_paths(lines: &[&str]) -> Vec<String> {
    lines
        .iter()
        .flat_map(|l| l.split('`').skip(1).step_by(2))
        .filter(|span| span.starts_with(".repo/"))
        .map(str::to_string)
        .collect()
}

#[test]
fn quickstart_lists_every_top_level_command() {
    let listed: Vec<String> = QUICKSTART
        .lines()
        .skip_while(|l| !l.contains("built-in command list"))
        .skip(1)
        .skip_while(|l| l.trim().is_empty())
        .take_while(|l| l.starts_with("- "))
        .map(|l| l.trim_start_matches("- ").trim_matches('`').to_string())
        .collect();
    let commands: Vec<String> = Cli::command()
        .get_subcommands()
        .filter(|s| !s.is_hide_set())
        .map(|s| s.get_name().to_string())
        .collect();
    assert_eq!(
        listed, commands,
        "docs/quickstart.md command list differs from src/cli.rs"
    );
}

#[test]
fn quickstart_created_paths_exist_after_repo_init() {
    // The bulleted list is the claim; prose in the section may name optional
    // inputs that `repo init` does not create.
    let list: Vec<&str> = section(QUICKSTART, "## What Gets Created")
        .into_iter()
        .filter(|l| l.starts_with("- "))
        .collect();
    let claimed = repo_paths(&list);
    assert!(
        !claimed.is_empty(),
        "no .repo/ paths listed under What Gets Created"
    );

    let root = temp_dir("quickstart");
    let home = temp_dir("quickstart-home");
    std::fs::create_dir_all(root.join(".git")).unwrap();
    run_repo(&root, &home, &["init"]);
    let missing: Vec<&String> = claimed.iter().filter(|p| !root.join(p).exists()).collect();
    std::fs::remove_dir_all(&root).ok();
    std::fs::remove_dir_all(&home).ok();
    assert!(
        missing.is_empty(),
        "docs/quickstart.md says these are created, but repo init does not create them: {missing:?}"
    );
}

#[test]
fn how_to_commands_create_every_path_its_steps_name() {
    let steps = section(HOW_TO, "## Steps");
    let mut commands: Vec<Vec<&str>> = Vec::new();
    let mut in_fence = false;
    for line in &steps {
        if line.trim_start().starts_with("```") {
            in_fence = !in_fence;
        } else if in_fence && line.trim_start().starts_with("repo ") {
            commands.push(line.split_whitespace().skip(1).collect());
        }
    }
    assert!(
        commands.iter().any(|c| c.first() == Some(&"init")),
        "docs/how-to-bootstrap-repo-metadata.md never runs `repo init`: {commands:?}"
    );

    let root = temp_dir("how-to");
    let home = temp_dir("how-to-home");
    std::fs::create_dir_all(root.join(".git")).unwrap();
    for args in &commands {
        run_repo(&root, &home, args);
    }
    let claimed = repo_paths(&steps);
    let missing: Vec<&String> = claimed.iter().filter(|p| !root.join(p).exists()).collect();
    std::fs::remove_dir_all(&root).ok();
    std::fs::remove_dir_all(&home).ok();
    assert_ne!(claimed, [] as [String; 0]);
    assert!(
        missing.is_empty(),
        "docs/how-to-bootstrap-repo-metadata.md steps name paths its commands do not create: {missing:?}"
    );
}

#[test]
fn section_stops_at_a_sibling_heading() {
    let text = "## A\nx\n### A.1\ny\n## B\nz\n";
    assert_eq!(section(text, "## A"), vec!["x", "### A.1", "y"]);
    assert_eq!(
        repo_paths(&["see `.repo/a` and `b` and `.repo/c/`"]),
        vec![".repo/a", ".repo/c/"]
    );
}
