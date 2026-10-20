use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

static NEXT_ID: AtomicU64 = AtomicU64::new(0);

fn repo_bin() -> &'static str {
    env!("CARGO_BIN_EXE_repo")
}

fn temp_repo(name: &str) -> PathBuf {
    let unique = NEXT_ID.fetch_add(1, Ordering::Relaxed);
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let path = std::env::temp_dir().join(format!("therepo-{name}-{nanos}-{unique}"));
    std::fs::create_dir_all(path.join(".git")).unwrap();
    path
}

fn run_repo(repo_root: &Path, args: &[&str]) -> std::process::Output {
    Command::new(repo_bin())
        .args(args)
        .current_dir(repo_root)
        .output()
        .unwrap()
}

fn stdout(output: &std::process::Output) -> String {
    String::from_utf8_lossy(&output.stdout).into_owned()
}

fn stderr(output: &std::process::Output) -> String {
    String::from_utf8_lossy(&output.stderr).into_owned()
}

#[test]
fn version_prints_package_version() {
    let output = Command::new(repo_bin()).arg("--version").output().unwrap();

    assert!(output.status.success());
    assert_eq!(
        stdout(&output).trim(),
        format!("repo {}", env!("CARGO_PKG_VERSION"))
    );
}

#[test]
fn help_prints_top_level_usage() {
    let output = Command::new(repo_bin()).arg("--help").output().unwrap();

    assert!(output.status.success());
    let help = stdout(&output);
    assert!(help.contains("Repository maintenance CLI"));
    assert!(help.contains("Usage:"));
    assert!(help.contains("plugins"));
    assert!(help.contains("Examples:"));
}

#[test]
fn overview_creates_repo_storage_and_reports_missing_config() {
    let repo_root = temp_repo("overview");
    let output = run_repo(&repo_root, &[]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    assert!(
        repo_root
            .join(".repo")
            .join("storage")
            .join(".keep")
            .is_file()
    );

    let text = stdout(&output);
    assert!(text.contains("plugins"));
    assert!(text.contains("no .repo/config.toml found"));

    std::fs::remove_dir_all(repo_root).ok();
}

#[test]
fn plugins_lists_builtin_commands() {
    let repo_root = temp_repo("plugins");
    let output = run_repo(&repo_root, &["plugins"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    let text = stdout(&output);
    assert!(text.contains("docs"));
    assert!(text.contains("prompt"));
    assert!(text.contains("ulid"));
    assert!(text.contains("plugin(s)"));

    std::fs::remove_dir_all(repo_root).ok();
}

#[test]
fn overview_json_emits_machine_readable_summary() {
    let repo_root = temp_repo("overview-json");
    let output = run_repo(&repo_root, &["--json"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    let value: serde_json::Value = serde_json::from_str(&stdout(&output)).unwrap();
    assert!(value["name"].is_string());
    assert!(value["builtin_plugins"].is_number());
    assert!(value["external_plugins"].is_number());
    assert_eq!(value["config_present"], false);

    std::fs::remove_dir_all(repo_root).ok();
}

#[test]
fn plugins_json_lists_discovered_plugins() {
    let repo_root = temp_repo("plugins-json");
    let output = run_repo(&repo_root, &["plugins", "--json"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    let value: serde_json::Value = serde_json::from_str(&stdout(&output)).unwrap();
    let plugins = value["plugins"].as_array().unwrap();
    assert!(plugins.iter().any(|plugin| plugin["name"] == "docs"));
    assert!(plugins.iter().any(|plugin| plugin["name"] == "prompt"));

    std::fs::remove_dir_all(repo_root).ok();
}

#[test]
fn completions_json_emits_machine_readable_script() {
    let repo_root = temp_repo("completions-json");
    let output = run_repo(&repo_root, &["completions", "zsh", "--json"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    let value: serde_json::Value = serde_json::from_str(&stdout(&output)).unwrap();
    assert_eq!(value["shell"], "zsh");
    assert!(
        value["script"]
            .as_str()
            .unwrap_or_default()
            .contains("#compdef repo")
    );

    std::fs::remove_dir_all(repo_root).ok();
}

#[test]
fn unknown_command_returns_non_zero_with_guidance() {
    let repo_root = temp_repo("unknown");
    let output = run_repo(&repo_root, &["does-not-exist"]);

    assert!(!output.status.success());
    let text = stderr(&output);
    assert!(text.contains("Unknown command: does-not-exist"));
    assert!(text.contains("repo --help"));

    std::fs::remove_dir_all(repo_root).ok();
}

#[test]
fn plugins_info_shows_plugin_details() {
    let repo_root = temp_repo("plugins-info");
    let output = run_repo(&repo_root, &["plugins", "info", "docs"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    let text = stdout(&output);
    assert!(
        text.contains("docs"),
        "expected plugin name in output: {text}"
    );
    assert!(text.contains("built-in"), "expected type in output: {text}");
    assert!(text.contains("version:"), "expected version field: {text}");

    std::fs::remove_dir_all(repo_root).ok();
}

#[test]
fn plugins_info_json_emits_machine_readable_plugin() {
    let repo_root = temp_repo("plugins-info-json");
    let output = run_repo(&repo_root, &["plugins", "info", "docs", "--json"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    let value: serde_json::Value = serde_json::from_str(&stdout(&output)).unwrap();
    assert_eq!(value["name"], "docs");
    assert!(value["builtin"].as_bool().unwrap_or(false));
    assert!(value["capabilities"].is_array());

    std::fs::remove_dir_all(repo_root).ok();
}

#[test]
fn plugins_info_unknown_name_returns_non_zero() {
    let repo_root = temp_repo("plugins-info-unknown");
    let output = run_repo(&repo_root, &["plugins", "info", "no-such-plugin"]);

    assert!(!output.status.success());
    let text = stderr(&output);
    assert!(
        text.contains("Unknown plugin") || text.contains("no-such-plugin"),
        "expected error in stderr: {text}"
    );

    std::fs::remove_dir_all(repo_root).ok();
}

#[test]
fn init_writes_builtin_docs_and_repo_layout() {
    let repo_root = temp_repo("init");
    let output = run_repo(&repo_root, &["init"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    let text = stdout(&output);
    assert!(text.contains("initializing .repo/"));
    assert!(text.contains("repo initialized"));

    assert!(repo_root.join("CLAUDE.md").is_file());
    assert!(repo_root.join("DISCLAIMER.md").is_file());
    assert!(
        repo_root
            .join(".repo")
            .join("storage")
            .join(".keep")
            .is_file()
    );

    std::fs::remove_dir_all(repo_root).ok();
}

#[test]
fn init_json_emits_machine_readable_report() {
    let repo_root = temp_repo("init-json");
    let output = run_repo(&repo_root, &["--json", "init"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    // The ENTIRE stdout must be one valid JSON document — no interleaved human
    // text and no concatenated per-step documents.
    let value: serde_json::Value = serde_json::from_str(&stdout(&output))
        .expect("`repo init --json` stdout must be a single JSON document");
    assert_eq!(value["ok"], true);
    assert_eq!(value["exit_code"], 0);
    // Each orchestrated step reports its own exit code under `steps`.
    assert_eq!(value["steps"]["health"]["exit_code"], 0);
    assert_eq!(value["steps"]["skills"]["exit_code"], 0);
    assert_eq!(value["steps"]["prompts"]["exit_code"], 0);
    assert_eq!(value["steps"]["docs"]["exit_code"], 0);

    assert!(repo_root.join("CLAUDE.md").is_file());
    assert!(repo_root.join("DISCLAIMER.md").is_file());

    std::fs::remove_dir_all(repo_root).ok();
}

#[test]
fn init_json_stdout_is_exactly_one_json_document() {
    // Regression guard for the init --json mixed-output bug: stdout must parse
    // as a single JSON value and contain no stray non-JSON lines.
    let repo_root = temp_repo("init-json-single");
    let output = run_repo(&repo_root, &["--json", "init"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    let out = stdout(&output);
    // A single document: a Deserializer over the whole stream yields one value
    // and then EOF.
    let mut de = serde_json::Deserializer::from_str(&out).into_iter::<serde_json::Value>();
    assert!(
        de.next().is_some(),
        "expected one JSON document, got none:\n{out}"
    );
    assert!(
        de.next().is_none(),
        "stdout contained more than one JSON document (mixed output):\n{out}"
    );

    std::fs::remove_dir_all(repo_root).ok();
}

#[test]
fn init_does_not_overwrite_existing_docs() {
    let repo_root = temp_repo("init-idempotent");
    std::fs::write(repo_root.join("CLAUDE.md"), "preserved\n").unwrap();
    std::fs::write(repo_root.join("DISCLAIMER.md"), "preserved\n").unwrap();

    let output = run_repo(&repo_root, &["init"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    let text = stdout(&output);
    assert!(text.contains("CLAUDE.md already exists"));
    assert!(text.contains("DISCLAIMER.md already exists"));
    assert_eq!(
        std::fs::read_to_string(repo_root.join("CLAUDE.md")).unwrap(),
        "preserved\n"
    );
    assert_eq!(
        std::fs::read_to_string(repo_root.join("DISCLAIMER.md")).unwrap(),
        "preserved\n"
    );

    std::fs::remove_dir_all(repo_root).ok();
}

#[cfg(unix)]
fn write_plugin_script(dir: &Path, name: &str, body: &str) {
    use std::os::unix::fs::PermissionsExt;
    let script = dir.join(name);
    std::fs::write(&script, body).unwrap();
    std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
}

#[cfg(unix)]
#[test]
fn external_plugin_is_dispatched_and_exit_code_propagates() {
    let repo_root = temp_repo("external-dispatch");
    let plugin_dir = repo_root.join(".repo").join("plugins").join("demo");
    std::fs::create_dir_all(&plugin_dir).unwrap();
    // Plugin echoes its args + REPO_ROOT, then exits with a distinctive code.
    write_plugin_script(
        &plugin_dir,
        "demo",
        "#!/bin/sh\necho \"demo-ran args=[$*] root=$REPO_ROOT\"\nexit 7\n",
    );
    std::fs::write(
        plugin_dir.join("plugin.toml"),
        "[plugin]\nname = \"demo\"\nversion = \"1.0.0\"\ndescription = \"Demo\"\ncommand_path = \"demo\"\nprovides = [\"command\"]\n",
    )
    .unwrap();

    let output = run_repo(&repo_root, &["demo", "hello", "world"]);

    assert_eq!(
        output.status.code(),
        Some(7),
        "plugin exit code must propagate; stderr: {}",
        stderr(&output)
    );
    let text = stdout(&output);
    assert!(text.contains("demo-ran args=[hello world]"), "got: {text}");
    assert!(
        text.contains(&format!("root={}", repo_root.display())),
        "REPO_ROOT must be set in the plugin env; got: {text}"
    );

    std::fs::remove_dir_all(repo_root).ok();
}

#[cfg(unix)]
#[test]
fn external_plugin_via_convention_executable_is_dispatched() {
    // No plugin.toml: a same-named executable in the plugin dir is the command.
    let repo_root = temp_repo("external-convention");
    let plugin_dir = repo_root.join(".repo").join("plugins").join("greet");
    std::fs::create_dir_all(&plugin_dir).unwrap();
    write_plugin_script(
        &plugin_dir,
        "greet",
        "#!/bin/sh\necho hi-from-greet\nexit 0\n",
    );

    let output = run_repo(&repo_root, &["greet"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    assert!(stdout(&output).contains("hi-from-greet"));

    std::fs::remove_dir_all(repo_root).ok();
}

#[cfg(unix)]
#[test]
fn disabled_external_plugin_is_not_dispatched() {
    let repo_root = temp_repo("external-disabled");
    let plugin_dir = repo_root.join(".repo").join("plugins").join("demo");
    std::fs::create_dir_all(&plugin_dir).unwrap();
    write_plugin_script(
        &plugin_dir,
        "demo",
        "#!/bin/sh\necho should-not-run\nexit 0\n",
    );
    std::fs::write(
        plugin_dir.join("plugin.toml"),
        "[plugin]\nname = \"demo\"\nversion = \"1.0.0\"\ndescription = \"Demo\"\ncommand_path = \"demo\"\nprovides = [\"command\"]\n",
    )
    .unwrap();
    // Disable it via .repo/config.toml.
    std::fs::write(
        repo_root.join(".repo").join("config.toml"),
        "[plugins]\ndisabled = [\"demo\"]\n",
    )
    .unwrap();

    let output = run_repo(&repo_root, &["demo"]);

    assert!(!output.status.success(), "disabled plugin must not run");
    assert!(!stdout(&output).contains("should-not-run"));
    assert!(stderr(&output).contains("Unknown command: demo"));

    std::fs::remove_dir_all(repo_root).ok();
}

#[test]
fn unknown_external_command_returns_non_zero() {
    let repo_root = temp_repo("external-unknown");
    let output = run_repo(&repo_root, &["definitely-not-a-plugin"]);

    assert!(!output.status.success());
    assert!(stderr(&output).contains("Unknown command: definitely-not-a-plugin"));

    std::fs::remove_dir_all(repo_root).ok();
}

#[cfg(unix)]
#[test]
fn repo_dash_name_on_plugin_path_is_discovered_and_dispatched() {
    // git-style: a `repo-<name>` executable on $REPO_PLUGIN_PATH provides `<name>`.
    let repo_root = temp_repo("external-pluginpath");
    let bindir = repo_root.join("plugbin");
    std::fs::create_dir_all(&bindir).unwrap();
    write_plugin_script(
        &bindir,
        "repo-hello",
        "#!/bin/sh\necho path-plugin-ran\nexit 0\n",
    );

    let output = Command::new(repo_bin())
        .arg("hello")
        .current_dir(&repo_root)
        .env("REPO_PLUGIN_PATH", &bindir)
        .output()
        .unwrap();

    assert!(
        output.status.success(),
        "stderr: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(stdout(&output).contains("path-plugin-ran"));

    std::fs::remove_dir_all(repo_root).ok();
}

#[cfg(unix)]
#[test]
fn extra_paths_plugin_dir_is_discovered() {
    // A plugin living outside .repo/plugins, referenced via [plugins] extra_paths.
    let repo_root = temp_repo("external-extrapaths");
    let ext = repo_root.join("more-plugins").join("extra");
    std::fs::create_dir_all(&ext).unwrap();
    write_plugin_script(&ext, "extra", "#!/bin/sh\necho extra-ran\nexit 0\n");
    std::fs::create_dir_all(repo_root.join(".repo")).unwrap();
    std::fs::write(
        repo_root.join(".repo").join("config.toml"),
        "[plugins]\nextra_paths = [\"more-plugins\"]\n",
    )
    .unwrap();

    let output = run_repo(&repo_root, &["extra"]);

    assert!(output.status.success(), "stderr: {}", stderr(&output));
    assert!(stdout(&output).contains("extra-ran"));

    std::fs::remove_dir_all(repo_root).ok();
}
