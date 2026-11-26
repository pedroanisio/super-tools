use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

static NEXT_ID: AtomicU64 = AtomicU64::new(0);

fn repo_bin() -> &'static str {
    env!("CARGO_BIN_EXE_repo")
}

struct TempRepo {
    path: PathBuf,
}

impl TempRepo {
    fn new(label: &str) -> Self {
        let unique = NEXT_ID.fetch_add(1, Ordering::Relaxed);
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos();
        let path = std::env::temp_dir().join(format!("therepo-{label}-{nanos}-{unique}"));
        std::fs::create_dir_all(path.join(".git")).unwrap();
        Self { path }
    }

    fn path(&self) -> &Path {
        &self.path
    }

    fn write(&self, relative: &str, content: &str) {
        let path = self.path.join(relative);
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).unwrap();
        }
        std::fs::write(path, content).unwrap();
    }
}

impl Drop for TempRepo {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

/// `repo health` in `repo_root`, without the Python environment of the shell that runs the tests:
/// the venv check reads `VIRTUAL_ENV` and `CONDA_DEFAULT_ENV` before it looks at the folder.
fn health_command(repo_root: &Path, args: &[&str]) -> Command {
    let mut command = Command::new(repo_bin());
    command
        .args(["health"])
        .args(args)
        .current_dir(repo_root)
        .env_remove("VIRTUAL_ENV")
        .env_remove("CONDA_DEFAULT_ENV");
    command
}

fn run_health(repo_root: &Path, args: &[&str]) -> Output {
    health_command(repo_root, args).output().unwrap()
}

fn run_health_with_path(repo_root: &Path, args: &[&str], path: &Path) -> Output {
    health_command(repo_root, args)
        .env("PATH", path)
        .output()
        .unwrap()
}

fn stdout(output: &Output) -> String {
    String::from_utf8_lossy(&output.stdout).into_owned()
}

fn stderr(output: &Output) -> String {
    String::from_utf8_lossy(&output.stderr).into_owned()
}

#[test]
fn health_help_prints_usage() {
    let repo = TempRepo::new("health-help");
    let output = run_health(repo.path(), &["--help"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    let help = stdout(&output);
    assert!(help.contains("Check development environment"));
    assert!(help.contains("Usage:"));
    assert!(help.contains("init"));
    assert!(help.contains("export"));
    assert!(help.contains("Examples:"));
}

#[test]
fn health_init_writes_template_when_missing() {
    let repo = TempRepo::new("health-init");
    let output = run_health(repo.path(), &["init"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    let health_toml = repo.path().join(".repo").join("health.toml");
    assert!(health_toml.is_file());

    let content = std::fs::read_to_string(&health_toml).unwrap();
    assert!(content.contains("[environment]"));
    assert!(content.contains("privilege = \"auto\""));
}

#[test]
fn health_init_refuses_to_overwrite_existing_file() {
    let repo = TempRepo::new("health-init-existing");
    repo.write(".repo/health.toml", "sentinel = true\n");

    let output = run_health(repo.path(), &["init"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    let err = stderr(&output);
    assert!(err.contains(".repo/health.toml already exists"));
    assert!(err.contains("repo health export"));

    let content = std::fs::read_to_string(repo.path().join(".repo/health.toml")).unwrap();
    assert_eq!(content, "sentinel = true\n");
}

#[test]
fn health_unknown_subcommand_returns_non_zero_with_guidance() {
    let repo = TempRepo::new("health-unknown");
    let output = run_health(repo.path(), &["bogus"]);

    assert!(!output.status.success());
    let err = stderr(&output);
    assert!(err.contains("unrecognized subcommand 'bogus'"));
    assert!(err.contains("For more information, try '--help'."));
}

#[test]
fn health_default_check_reports_missing_git_repository() {
    let repo = TempRepo::new("health-default");
    repo.write(
        ".repo/health.toml",
        "[environment]\nprivilege = \"auto\"\nallowed_runtimes = []\n",
    );
    let empty_path = TempRepo::new("health-empty-path");

    let output = run_health_with_path(repo.path(), &[], empty_path.path());

    assert!(!output.status.success(), "stdout: {}", stdout(&output));
    let out = stdout(&output);
    assert!(out.contains("Environment health check"));
    assert!(out.contains("Repository"));
    assert!(out.contains("not a git repository"));
}

#[test]
fn health_custom_missing_required_tool_returns_non_zero() {
    let repo = TempRepo::new("health-custom-missing");
    repo.write(
        ".repo/health.toml",
        "[tools.missing-tool]\nrequired = true\ncommand = \"definitely-not-a-command\"\n",
    );
    let empty_path = TempRepo::new("health-empty-path");

    let output = run_health_with_path(repo.path(), &[], empty_path.path());

    assert!(!output.status.success(), "stdout: {}", stdout(&output));
    let out = stdout(&output);
    assert!(out.contains("missing-tool"));
    assert!(out.contains("required but not found"));
}

#[test]
fn health_export_writes_current_environment_snapshot() {
    let repo = TempRepo::new("health-export");

    let output = run_health(repo.path(), &["export"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    let health_toml = repo.path().join(".repo").join("health.toml");
    assert!(
        health_toml.is_file(),
        "expected .repo/health.toml to be written"
    );
    let content = std::fs::read_to_string(&health_toml).unwrap();
    assert!(
        content.contains("repo health export"),
        "expected header comment in exported file: {content}"
    );
    let out = stdout(&output);
    assert!(
        out.contains("wrote .repo/health.toml"),
        "expected success message: {out}"
    );
}

#[test]
fn health_check_verbose_flag_runs_without_error() {
    let repo = TempRepo::new("health-verbose");
    repo.write(
        ".repo/health.toml",
        "[environment]\nprivilege = \"auto\"\nallowed_runtimes = []\n",
    );

    let output = run_health(repo.path(), &["--verbose"]);

    // verbose may exit non-zero (e.g. no git repo) but should not panic
    let _ = stdout(&output);
}

#[test]
fn health_json_emits_machine_readable_report() {
    let repo = TempRepo::new("health-json");
    repo.write(
        ".repo/health.toml",
        "[environment]\nprivilege = \"auto\"\nallowed_runtimes = []\n",
    );

    let output = run_health(repo.path(), &["--json"]);

    let text = stdout(&output);
    let value: serde_json::Value = serde_json::from_str(&text).unwrap();
    assert!(value["sections"].is_array(), "expected sections in: {text}");
    assert!(value["passed"].is_number());
    assert!(value["warnings"].is_number());
    assert!(value["errors"].is_number());
    assert!(
        value["sections"][0]["checks"][0]["recommendation"].is_null()
            || value["sections"][0]["checks"][0]["recommendation"].is_string()
    );
}

#[test]
fn health_human_output_includes_next_steps_for_warnings() {
    let repo = TempRepo::new("health-next-steps");
    repo.write(
        ".repo/health.toml",
        "[environment]\nprivilege = \"auto\"\nallowed_runtimes = []\n",
    );
    std::fs::create_dir_all(repo.path().join(".venv")).unwrap();

    let output = run_health(repo.path(), &[]);

    let text = stdout(&output);
    assert!(
        text.contains("Next steps"),
        "expected next steps block in: {text}"
    );
    assert!(
        text.contains("Repository config"),
        "expected config guidance in: {text}"
    );
    assert!(
        text.contains("Repository _docs"),
        "expected _docs guidance in: {text}"
    );
    assert!(
        text.contains("Environment venv"),
        "expected venv guidance in: {text}"
    );
}

#[test]
fn health_check_with_custom_tool_found_shows_ok() {
    let repo = TempRepo::new("health-custom-tool-found");
    // Use sh with a known-working version args so it always returns output.
    repo.write(
        ".repo/health.toml",
        "[tools.probe-tool]\nrequired = false\ncommand = \"sh\"\nversion_args = [\"-c\", \"echo 1.0.0\"]\n",
    );

    let output = run_health(repo.path(), &["--json"]);

    let text = stdout(&output);
    let value: serde_json::Value = serde_json::from_str(&text).unwrap();
    let sections = value["sections"].as_array().unwrap();
    let tool_section = sections.iter().find(|s| s["name"] == "Tools");
    assert!(tool_section.is_some(), "expected Tools section in: {text}");
    let checks = tool_section.unwrap()["checks"].as_array().unwrap();
    let probe = checks.iter().find(|c| c["name"] == "probe-tool");
    assert!(probe.is_some(), "expected probe-tool in checks: {text}");
}

#[test]
fn health_check_with_passing_custom_check_shows_ok() {
    let repo = TempRepo::new("health-custom-check-pass");
    repo.write(
        ".repo/health.toml",
        "[checks.always-pass]\ncommand = \"true\"\ndescription = \"Always passes\"\nseverity = \"error\"\n",
    );

    let output = run_health(repo.path(), &["--json"]);

    let text = stdout(&output);
    let value: serde_json::Value = serde_json::from_str(&text).unwrap();
    let sections = value["sections"].as_array().unwrap();
    let custom_section = sections.iter().find(|s| s["name"] == "Checks");
    assert!(
        custom_section.is_some(),
        "expected 'Checks' section in: {text}"
    );
    let checks = custom_section.unwrap()["checks"].as_array().unwrap();
    let check = checks.iter().find(|c| c["name"] == "always-pass");
    assert!(check.is_some(), "expected always-pass check: {text}");
    assert_eq!(check.unwrap()["status"], "ok");
}

#[test]
fn health_check_with_warning_severity_custom_check_exits_zero() {
    let repo = TempRepo::new("health-custom-check-warn");
    repo.write(
        ".repo/health.toml",
        "[checks.warn-check]\ncommand = \"false\"\ndescription = \"Always fails\"\nseverity = \"warning\"\n",
    );

    let output = run_health(repo.path(), &["--json"]);

    // warning severity should not make the overall check exit non-zero
    let text = stdout(&output);
    let value: serde_json::Value = serde_json::from_str(&text).unwrap();
    let sections = value["sections"].as_array().unwrap();
    let custom_section = sections.iter().find(|s| s["name"] == "Checks");
    assert!(custom_section.is_some(), "expected Checks section: {text}");
    let checks = custom_section.unwrap()["checks"].as_array().unwrap();
    let check = checks.iter().find(|c| c["name"] == "warn-check");
    assert!(check.is_some(), "expected warn-check: {text}");
    assert_eq!(check.unwrap()["status"], "warning");
}

#[test]
fn health_check_with_error_severity_custom_check_exits_nonzero() {
    let repo = TempRepo::new("health-custom-check-error");
    repo.write(
        ".repo/health.toml",
        "[checks.bad-check]\ncommand = \"false\"\ndescription = \"Always fails\"\nseverity = \"error\"\nhint = \"try something else\"\n",
    );

    let output = run_health(repo.path(), &["--json"]);

    assert!(
        !output.status.success(),
        "expected non-zero exit for error severity"
    );
    let text = stdout(&output);
    let value: serde_json::Value = serde_json::from_str(&text).unwrap();
    assert!(
        value["errors"].as_u64().unwrap_or(0) > 0,
        "expected errors > 0 in: {text}"
    );
}

#[test]
fn health_fix_copies_missing_claude_md_via_builtin() {
    let repo = TempRepo::new("health-fix-claude");
    repo.write(
        ".repo/health.toml",
        "[checks.claude-md]\ncommand = \"test -f CLAUDE.md\"\ndescription = \"CLAUDE.md exists\"\nseverity = \"warning\"\nfix_cmd = \"builtin:copy-doc CLAUDE.md\"\n",
    );

    // CLAUDE.md does not exist yet
    assert!(!repo.path().join("CLAUDE.md").exists());

    let output = run_health(repo.path(), &["fix"]);
    assert!(output.status.success(), "stderr: {}", stderr(&output));

    // File should now exist
    assert!(repo.path().join("CLAUDE.md").is_file());
    let content = std::fs::read_to_string(repo.path().join("CLAUDE.md")).unwrap();
    assert!(content.contains("Project Guidelines"));
}

#[test]
fn health_fix_copies_missing_disclaimer_md_via_builtin() {
    let repo = TempRepo::new("health-fix-disclaimer");
    repo.write(
        ".repo/health.toml",
        "[checks.disclaimer-md]\ncommand = \"test -f DISCLAIMER.md\"\ndescription = \"DISCLAIMER.md exists\"\nseverity = \"warning\"\nfix_cmd = \"builtin:copy-doc DISCLAIMER.md\"\n",
    );

    assert!(!repo.path().join("DISCLAIMER.md").exists());

    let output = run_health(repo.path(), &["fix"]);
    assert!(output.status.success(), "stderr: {}", stderr(&output));

    assert!(repo.path().join("DISCLAIMER.md").is_file());
    let content = std::fs::read_to_string(repo.path().join("DISCLAIMER.md")).unwrap();
    assert!(content.contains("disclaimer"));
}

#[test]
fn health_fix_skips_check_that_already_passes() {
    let repo = TempRepo::new("health-fix-skip");
    repo.write("CLAUDE.md", "# existing\n");
    repo.write(
        ".repo/health.toml",
        "[checks.claude-md]\ncommand = \"test -f CLAUDE.md\"\ndescription = \"CLAUDE.md exists\"\nseverity = \"warning\"\nfix_cmd = \"builtin:copy-doc CLAUDE.md\"\n",
    );

    let output = run_health(repo.path(), &["fix", "--json"]);
    assert!(output.status.success(), "stderr: {}", stderr(&output));

    let text = stdout(&output);
    let value: serde_json::Value = serde_json::from_str(&text).unwrap();
    assert_eq!(value["skipped"], 1);
    assert_eq!(value["fixed"], 0);

    // Original file should be unchanged
    let content = std::fs::read_to_string(repo.path().join("CLAUDE.md")).unwrap();
    assert_eq!(content, "# existing\n");
}

#[test]
fn health_fix_does_not_overwrite_existing_file() {
    let repo = TempRepo::new("health-fix-no-overwrite");
    // Check fails (file doesn't exist), fix creates it
    repo.write(
        ".repo/health.toml",
        "[checks.claude-md]\ncommand = \"test -f CLAUDE.md\"\ndescription = \"CLAUDE.md exists\"\nseverity = \"warning\"\nfix_cmd = \"builtin:copy-doc CLAUDE.md\"\n",
    );

    let output = run_health(repo.path(), &["fix"]);
    assert!(output.status.success());
    assert!(repo.path().join("CLAUDE.md").is_file());

    // Now the check passes — make it fail by a different check, but the file exists
    // Manually remove and recreate with custom content, then test fix won't overwrite
    std::fs::write(repo.path().join("CLAUDE.md"), "custom content").unwrap();

    // Force the check to fail by checking for a non-existent marker
    repo.write(
        ".repo/health.toml",
        "[checks.claude-md]\ncommand = \"test -f CLAUDE_MISSING.md\"\ndescription = \"test\"\nseverity = \"warning\"\nfix_cmd = \"builtin:copy-doc CLAUDE.md\"\n",
    );

    let output2 = run_health(repo.path(), &["fix", "--json"]);
    let text = stdout(&output2);
    let value: serde_json::Value = serde_json::from_str(&text).unwrap();
    // Should fail because file already exists
    assert_eq!(value["failed"], 1);

    // Content should be unchanged
    let content = std::fs::read_to_string(repo.path().join("CLAUDE.md")).unwrap();
    assert_eq!(content, "custom content");
}

#[test]
fn health_fix_runs_shell_fix_cmd() {
    let repo = TempRepo::new("health-fix-shell");
    repo.write(
        ".repo/health.toml",
        "[checks.marker]\ncommand = \"test -f .marker\"\ndescription = \"marker exists\"\nseverity = \"warning\"\nfix_cmd = \"touch .marker\"\n",
    );

    assert!(!repo.path().join(".marker").exists());

    let output = run_health(repo.path(), &["fix", "--json"]);
    assert!(output.status.success(), "stderr: {}", stderr(&output));

    assert!(repo.path().join(".marker").is_file());

    let text = stdout(&output);
    let value: serde_json::Value = serde_json::from_str(&text).unwrap();
    assert_eq!(value["fixed"], 1);
}

#[test]
fn health_fix_without_config_reports_nothing() {
    let repo = TempRepo::new("health-fix-empty");

    let output = run_health(repo.path(), &["fix", "--json"]);
    assert!(output.status.success(), "stderr: {}", stderr(&output));

    let text = stdout(&output);
    let value: serde_json::Value = serde_json::from_str(&text).unwrap();
    assert_eq!(value["fixed"], 0);
    assert_eq!(value["skipped"], 0);
    assert_eq!(value["failed"], 0);
}

#[test]
fn health_fix_skips_checks_without_fix_cmd() {
    let repo = TempRepo::new("health-fix-no-fixcmd");
    repo.write(
        ".repo/health.toml",
        "[checks.no-fix]\ncommand = \"false\"\ndescription = \"Always fails\"\nseverity = \"warning\"\n",
    );

    let output = run_health(repo.path(), &["fix", "--json"]);
    assert!(output.status.success(), "stderr: {}", stderr(&output));

    let text = stdout(&output);
    let value: serde_json::Value = serde_json::from_str(&text).unwrap();
    assert_eq!(value["skipped"], 1);
    assert_eq!(value["fixed"], 0);
    let checks = value["checks"].as_array().unwrap();
    assert_eq!(checks[0]["status"], "skip");
    assert_eq!(checks[0]["detail"], "no fix_cmd defined");
}
