//! Plugin discovery and capability model.
//!
//! This module defines the [`PluginInfo`] and [`Capability`] types used to
//! represent both built-in and external plugins, and provides
//! [`discover_plugins`] which scans the repo for all available plugins.
//!
//! # Plugin sources
//! - **Built-in**: compiled into the binary (docs, health, skills, prompt, ulid).
//! - **External**: discovered from
//!   - `.repo/plugins/<name>/plugin.toml` (with an optional `command_path`) or a
//!     same-named executable in that directory,
//!   - directories listed in `[plugins] extra_paths` in `.repo/config.toml`,
//!   - `repo-*` executables on `$REPO_PLUGIN_PATH`, then on `$PATH` (git-style).
//!
//! Plugins named in `[plugins] disabled` are dropped; a name already provided by
//! an earlier source (built-ins first) wins, so external plugins can never
//! shadow a built-in command.

pub mod builtin;
pub mod manifest;

use crate::config::RepoConfig;
use std::collections::HashSet;
use std::path::{Path, PathBuf};

/// What a plugin can provide.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Capability {
    Command,
    Validation,
    Hook,
}

/// A discovered plugin (built-in or external).
#[derive(Debug)]
pub struct PluginInfo {
    pub name: String,
    pub version: String,
    pub description: String,
    pub capabilities: Vec<Capability>,
    pub builtin: bool,
    /// For external command plugins, the resolved executable that `repo <name>`
    /// dispatches to. `None` for built-ins.
    pub path: Option<String>,
}

/// Discover all available plugins (built-in + external).
///
/// Sources are consulted in priority order — built-ins, then `.repo/plugins/`,
/// then `[plugins] extra_paths`, then `repo-*` on `$REPO_PLUGIN_PATH`, then
/// `repo-*` on `$PATH`.
/// The first source to provide a given name wins (built-ins can't be shadowed),
/// and names listed in `[plugins] disabled` are dropped.
#[must_use]
pub fn discover_plugins(repo_root: &Path) -> Vec<PluginInfo> {
    let config = RepoConfig::load(repo_root);
    let disabled: HashSet<&str> = config.plugins.disabled.iter().map(String::as_str).collect();

    let mut plugins = builtin_plugins();

    // Directory sources: .repo/plugins first, then configured extra_paths.
    let mut dirs = vec![repo_root.join(".repo").join("plugins")];
    for extra in &config.plugins.extra_paths {
        let p = Path::new(extra);
        dirs.push(if p.is_absolute() {
            p.to_path_buf()
        } else {
            repo_root.join(p)
        });
    }
    for dir in &dirs {
        discover_dir_plugins(dir, &mut plugins);
    }

    // git-style: repo-<name> executables on $REPO_PLUGIN_PATH then $PATH.
    discover_path_plugins(&mut plugins);

    // Drop disabled (built-ins are never disabled), keep the first of each name,
    // then sort for stable output.
    plugins.retain(|p| p.builtin || !disabled.contains(p.name.as_str()));
    let mut seen = HashSet::new();
    plugins.retain(|p| seen.insert(p.name.clone()));
    plugins.sort_by(|a, b| a.name.cmp(&b.name));
    plugins
}

fn builtin_plugins() -> Vec<PluginInfo> {
    let v = env!("CARGO_PKG_VERSION");
    let builtin = |name: &str, description: &str, capabilities: Vec<Capability>| PluginInfo {
        name: name.into(),
        version: v.into(),
        description: description.into(),
        capabilities,
        builtin: true,
        path: None,
    };
    vec![
        builtin(
            "docs",
            "Browse plans in .repo/storage/ and designs, ADRs, and references in _docs/",
            vec![Capability::Command, Capability::Validation],
        ),
        builtin(
            "health",
            "Check development environment and repository health",
            vec![Capability::Command, Capability::Validation],
        ),
        builtin(
            "skills",
            "Manage required agent skills",
            vec![Capability::Command],
        ),
        builtin(
            "prompt",
            "Reusable prompt snippets for AI agents and workflows",
            vec![Capability::Command],
        ),
        builtin("ulid", "Generate valid ULIDs", vec![Capability::Command]),
    ]
}

/// Scan a `plugins/` directory: each subdirectory is a plugin, described by a
/// `plugin.toml` (with an optional `command_path`) or a same-named executable.
fn discover_dir_plugins(plugins_dir: &Path, plugins: &mut Vec<PluginInfo>) {
    let Ok(entries) = std::fs::read_dir(plugins_dir) else {
        return;
    };
    for entry in entries.flatten() {
        let dir = entry.path();
        if !dir.is_dir() {
            continue;
        }
        let dir_name = dir
            .file_name()
            .unwrap_or_default()
            .to_string_lossy()
            .into_owned();

        if let Some(manifest) = manifest::load(&dir.join("plugin.toml")) {
            // The executable is `command_path` (relative to the plugin dir) or,
            // by convention, an executable named after the plugin.
            let exec = manifest
                .plugin
                .command_path
                .as_ref()
                .map_or_else(|| dir.join(&manifest.plugin.name), |cp| dir.join(cp));
            plugins.push(PluginInfo {
                name: manifest.plugin.name,
                version: manifest.plugin.version,
                description: manifest.plugin.description,
                capabilities: capabilities_from(&manifest.plugin.provides),
                builtin: false,
                path: Some(exec.to_string_lossy().into_owned()),
            });
        } else {
            let exe = dir.join(&dir_name);
            if exe.is_file() {
                plugins.push(PluginInfo {
                    name: dir_name,
                    version: String::new(),
                    description: format!("Plugin at {}", dir.display()),
                    capabilities: vec![Capability::Command],
                    builtin: false,
                    path: Some(exe.to_string_lossy().into_owned()),
                });
            }
        }
    }
}

/// Scan `$REPO_PLUGIN_PATH` then `$PATH` for `repo-<name>` executables; each
/// provides the external command `<name>` (git's subcommand convention).
fn discover_path_plugins(plugins: &mut Vec<PluginInfo>) {
    let mut search: Vec<PathBuf> = Vec::new();
    if let Some(rpp) = std::env::var_os("REPO_PLUGIN_PATH") {
        search.extend(std::env::split_paths(&rpp));
    }
    if let Some(path) = std::env::var_os("PATH") {
        search.extend(std::env::split_paths(&path));
    }

    for dir in search {
        let Ok(entries) = std::fs::read_dir(&dir) else {
            continue;
        };
        for entry in entries.flatten() {
            let file_name = entry.file_name().to_string_lossy().into_owned();
            let Some(name) = file_name.strip_prefix("repo-") else {
                continue;
            };
            if name.is_empty() || !is_executable(&entry.path()) {
                continue;
            }
            plugins.push(PluginInfo {
                name: name.to_string(),
                version: String::new(),
                description: format!("PATH plugin ({file_name})"),
                capabilities: vec![Capability::Command],
                builtin: false,
                path: Some(entry.path().to_string_lossy().into_owned()),
            });
        }
    }
}

fn capabilities_from(provides: &[String]) -> Vec<Capability> {
    provides
        .iter()
        .filter_map(|s| match s.as_str() {
            "command" => Some(Capability::Command),
            "validation" => Some(Capability::Validation),
            "hook" => Some(Capability::Hook),
            _ => None,
        })
        .collect()
}

#[cfg(unix)]
fn is_executable(path: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt;
    std::fs::metadata(path).is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
}

#[cfg(not(unix))]
fn is_executable(path: &Path) -> bool {
    path.is_file()
}

#[cfg(test)]
mod tests {
    use super::*;

    mod capability {
        use super::*;

        #[test]
        fn equality_holds_for_same_variant() {
            assert_eq!(Capability::Command, Capability::Command);
            assert_eq!(Capability::Validation, Capability::Validation);
            assert_eq!(Capability::Hook, Capability::Hook);
        }

        #[test]
        fn inequality_holds_for_different_variants() {
            assert_ne!(Capability::Command, Capability::Validation);
            assert_ne!(Capability::Command, Capability::Hook);
            assert_ne!(Capability::Validation, Capability::Hook);
        }
    }

    mod discover_plugins {
        use super::*;

        #[test]
        fn returns_sorted_builtin_plugins_when_no_external_plugins_dir() {
            let tmp = std::env::temp_dir().join("repo_test_no_plugins");
            std::fs::create_dir_all(&tmp).unwrap();
            let plugins = super::discover_plugins(&tmp);
            let names: Vec<&str> = plugins.iter().map(|p| p.name.as_str()).collect();
            // Registered built-ins are always present and sorted.
            assert!(names.contains(&"docs"));
            assert!(names.contains(&"prompt"));
            assert!(names.contains(&"ulid"));
            assert_eq!(names, {
                let mut sorted = names.clone();
                sorted.sort_unstable();
                sorted
            });
            std::fs::remove_dir_all(&tmp).ok();
        }

        #[test]
        fn all_builtins_are_marked_builtin() {
            let tmp = std::env::temp_dir().join("repo_test_builtin_flag");
            std::fs::create_dir_all(&tmp).unwrap();
            let plugins = super::discover_plugins(&tmp);
            for p in plugins.iter().filter(|p| p.builtin) {
                assert!(
                    p.path.is_none(),
                    "built-in '{}' should have no path",
                    p.name
                );
            }
            std::fs::remove_dir_all(&tmp).ok();
        }

        #[test]
        fn external_plugin_loaded_from_plugin_toml() {
            let tmp = std::env::temp_dir().join("repo_test_ext_plugin");
            let plugin_dir = tmp.join(".repo").join("plugins").join("my-tool");
            std::fs::create_dir_all(&plugin_dir).unwrap();
            std::fs::write(
                plugin_dir.join("plugin.toml"),
                "[plugin]\nname = \"my-tool\"\nversion = \"1.0.0\"\ndescription = \"A test plugin\"\nprovides = [\"command\"]\n",
            )
            .unwrap();

            let plugins = super::discover_plugins(&tmp);
            let ext: Vec<_> = plugins.iter().filter(|p| !p.builtin).collect();
            assert_eq!(ext.len(), 1);
            assert_eq!(ext[0].name, "my-tool");
            assert_eq!(ext[0].version, "1.0.0");
            assert!(ext[0].capabilities.contains(&Capability::Command));
            std::fs::remove_dir_all(&tmp).ok();
        }
    }
}
