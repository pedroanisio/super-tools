use crate::config::find_repo_root;
use crate::plugin::{Capability, discover_plugins};
use std::path::Path;
use std::process::Command;

/// Dispatch an external plugin command: `repo <name> <args...>` runs the
/// executable a discovered plugin resolves to, forwarding the remaining args
/// and propagating its exit code.
#[must_use]
pub fn run(args: &[String]) -> i32 {
    let repo_root = find_repo_root();
    super::overview::ensure_repo_dirs(&repo_root);

    let Some(cmd) = args.first() else {
        eprintln!("Unknown command.");
        eprintln!("Run `repo --help` for usage.");
        return 2;
    };

    let plugins = discover_plugins(&repo_root);
    let matched = plugins.iter().find(|plugin| {
        !plugin.builtin
            && plugin.capabilities.contains(&Capability::Command)
            && plugin.name == *cmd
    });

    let Some(plugin) = matched else {
        eprintln!("Unknown command: {cmd}");
        eprintln!("Run `repo --help` for usage.");
        return 1;
    };

    let Some(exec) = plugin.path.as_deref() else {
        eprintln!("Plugin '{cmd}' provides no executable to run.");
        return 1;
    };

    dispatch(exec, &args[1..], &repo_root, cmd)
}

/// Run `exec` with the remaining args, inheriting stdio and the caller's working
/// directory, exposing the repository root as `$REPO_ROOT`. Returns the child's
/// exit code, or `127` if it could not be spawned.
fn dispatch(exec: &str, rest: &[String], repo_root: &Path, cmd: &str) -> i32 {
    match Command::new(exec)
        .args(rest)
        .env("REPO_ROOT", repo_root)
        .status()
    {
        Ok(status) => status.code().unwrap_or(1),
        Err(e) => {
            eprintln!("Failed to run plugin '{cmd}' ({exec}): {e}");
            127
        }
    }
}
