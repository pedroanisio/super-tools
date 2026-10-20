//! Drift tests for the crate's prose documentation against the code.
//!
//! - `README.md` has a section for every top-level command clap defines.
//! - The README's `plugin.toml` and `.repo/config.toml` examples deserialize
//!   into the types the CLI reads, with every documented key taking effect:
//!   the config example uses no key `RepoConfig` does not declare, and only
//!   the tables a command acts on.
//! - The README's `repo` overview sample is what `repo --plain` prints in a
//!   repository with the sample's name, documents, and plugins.
//! - Every relative Markdown link in the crate's documentation resolves.
//! - No document places plans under `_docs/plans`; plans live in
//!   `.repo/storage/` (see `DocKind::Plans` in `src/plugin/builtin/docs.rs`).
//! - Every description of plugin discovery names all external sources in the
//!   order the binary actually consults them, observed by planting a
//!   same-named plugin in each source and asking `repo plugins info`.

use std::any::type_name;
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use clap::CommandFactory;
use repo::cli::Cli;
use repo::config::{CheckSection, HooksSection, PluginsSection, RepoConfig, RepoSection};
use repo::plugin::manifest::Manifest;

const README: &str = include_str!("../README.md");

fn crate_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
}

/// The bodies of fenced code blocks tagged `lang`.
fn fences<'a>(text: &'a str, lang: &str) -> Vec<String> {
    let open = format!("```{lang}");
    let mut blocks = Vec::new();
    let mut current: Option<Vec<&'a str>> = None;
    for line in text.lines() {
        let trimmed = line.trim_start();
        match current.as_mut() {
            None if trimmed == open => current = Some(Vec::new()),
            Some(body) if trimmed.starts_with("```") => {
                blocks.push(body.join("\n"));
                current = None;
            }
            Some(body) => body.push(line),
            None => {}
        }
    }
    blocks
}

/// The one TOML example in `text` whose body contains `marker`.
fn toml_example(text: &str, marker: &str) -> String {
    let matching: Vec<String> = fences(text, "toml")
        .into_iter()
        .filter(|b| b.contains(marker))
        .collect();
    assert_eq!(
        matching.len(),
        1,
        "expected exactly one ```toml example containing {marker:?} in tools/repo/README.md"
    );
    matching.into_iter().next().unwrap_or_default()
}

#[test]
fn readme_has_a_section_for_every_top_level_command() {
    let missing: Vec<String> = Cli::command()
        .get_subcommands()
        .filter(|s| !s.is_hide_set())
        .map(|s| format!("### `repo {}`", s.get_name()))
        .filter(|heading| !README.lines().any(|l| l == heading))
        .collect();
    assert!(
        missing.is_empty(),
        "tools/repo/README.md has no section for: {missing:?}"
    );
}

#[test]
fn readme_plugin_manifest_example_sets_command_path() {
    let example = toml_example(README, "[plugin]");
    let manifest: Manifest = toml::from_str(&example)
        .unwrap_or_else(|e| panic!("README plugin.toml example does not parse: {e}"));
    assert!(
        manifest.plugin.command_path.is_some(),
        "README plugin.toml example sets `command_path` outside the [plugin] table, \
         where the manifest loader ignores it"
    );
}

/// What [`FieldProbe`] reports: the field list serde passed to
/// `deserialize_struct`, or why none was passed.
#[derive(Debug)]
enum Probe {
    Fields(&'static [&'static str]),
    Other(String),
}

impl std::fmt::Display for Probe {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Fields(fields) => write!(f, "fields {fields:?}"),
            Self::Other(msg) => f.write_str(msg),
        }
    }
}

impl std::error::Error for Probe {}

impl serde::de::Error for Probe {
    fn custom<T: std::fmt::Display>(msg: T) -> Self {
        Self::Other(msg.to_string())
    }
}

/// A deserializer that holds no data and answers every request with an
/// error, except that `deserialize_struct` returns the field names the
/// derived impl declares. That reads a config type's accepted keys from the
/// type itself, so the comparison below follows any field added or renamed.
struct FieldProbe;

impl<'de> serde::Deserializer<'de> for FieldProbe {
    type Error = Probe;

    fn deserialize_any<V: serde::de::Visitor<'de>>(self, _: V) -> Result<V::Value, Probe> {
        Err(Probe::Other("not a struct".into()))
    }

    fn deserialize_struct<V: serde::de::Visitor<'de>>(
        self,
        _: &'static str,
        fields: &'static [&'static str],
        _: V,
    ) -> Result<V::Value, Probe> {
        Err(Probe::Fields(fields))
    }

    serde::forward_to_deserialize_any! {
        bool i8 i16 i32 i64 i128 u8 u16 u32 u64 u128 f32 f64 char str string
        bytes byte_buf option unit unit_struct newtype_struct seq tuple
        tuple_struct map enum identifier ignored_any
    }
}

/// The keys a derived `Deserialize` struct accepts.
fn declared_fields<T: serde::de::DeserializeOwned>() -> BTreeSet<&'static str> {
    match T::deserialize(FieldProbe) {
        Err(Probe::Fields(fields)) => fields.iter().copied().collect(),
        Err(Probe::Other(msg)) => panic!("{} is not a struct: {msg}", type_name::<T>()),
        Ok(_) => panic!("{} deserialized from no data", type_name::<T>()),
    }
}

/// Keys of `example` that `RepoConfig` does not declare, as `table.key`.
///
/// `RepoConfig` does not use `#[serde(deny_unknown_fields)]`, and adding it
/// would change what users see: `RepoConfig::load_from` treats any parse
/// error as "no config" and returns the defaults, so one misspelled key in a
/// user's `.repo/config.toml` would discard every other setting in it
/// (`extra_paths`, `disabled`, `name`), leaving only a stderr warning. The
/// test therefore compares key sets itself instead of relying on the parser
/// to reject unknown keys.
fn undeclared_config_keys(example: &str) -> Vec<String> {
    let sections: BTreeMap<&str, BTreeSet<&str>> = BTreeMap::from([
        ("repo", declared_fields::<RepoSection>()),
        ("plugins", declared_fields::<PluginsSection>()),
        ("hooks", declared_fields::<HooksSection>()),
        ("check", declared_fields::<CheckSection>()),
    ]);
    assert_eq!(
        declared_fields::<RepoConfig>(),
        sections.keys().copied().collect::<BTreeSet<_>>(),
        "RepoConfig's sections changed; map each to its type here"
    );
    let table: toml::Table =
        toml::from_str(example).unwrap_or_else(|e| panic!("config.toml example is not TOML: {e}"));
    let mut undeclared = Vec::new();
    for (name, value) in &table {
        let Some(fields) = sections.get(name.as_str()) else {
            undeclared.push(name.clone());
            continue;
        };
        let Some(section) = value.as_table() else {
            continue;
        };
        undeclared.extend(
            section
                .keys()
                .filter(|key| !fields.contains(key.as_str()))
                .map(|key| format!("{name}.{key}")),
        );
    }
    undeclared
}

#[test]
fn readme_config_example_uses_only_keys_repo_config_declares() {
    let example = toml_example(README, "extra_paths = []");
    if let Err(e) = toml::from_str::<RepoConfig>(&example) {
        panic!("README .repo/config.toml example does not deserialize into RepoConfig: {e}");
    }
    let undeclared = undeclared_config_keys(&example);
    assert!(
        undeclared.is_empty(),
        "README .repo/config.toml example uses keys RepoConfig does not declare, \
         which the loader silently ignores: {undeclared:?}"
    );
}

#[test]
fn undeclared_config_keys_finds_misspelled_keys_and_tables() {
    let example = "[repo]\nname = \"x\"\n\n[plugins]\nextra_pathz = [\"x\"]\ndisabled = []\n\n[plugin]\nextra_paths = []\n";
    assert_eq!(
        undeclared_config_keys(example),
        ["plugin", "plugins.extra_pathz"]
    );
    assert_eq!(
        undeclared_config_keys(
            "[hooks]\nenabled = true\ntimeout = 5\nskip_in_ci = false\n[check]\nfail_on = \"warn\"\n"
        ),
        [] as [String; 0]
    );
}

#[test]
fn readme_config_example_documents_only_tables_the_cli_reads() {
    // `[repo] name` is read by the overview (src/commands/overview.rs) and
    // `[plugins]` by discovery (src/plugin/mod.rs). `[hooks]` and `[check]`
    // parse but nothing acts on them.
    const READ: [&str; 2] = ["repo", "plugins"];
    let example = toml_example(README, "extra_paths = []");
    let table: toml::Table = toml::from_str(&example)
        .unwrap_or_else(|e| panic!("README config.toml example does not parse: {e}"));
    let unread: Vec<&String> = table
        .keys()
        .filter(|k| !READ.contains(&k.as_str()))
        .collect();
    assert!(
        unread.is_empty(),
        "README .repo/config.toml example documents tables nothing reads: {unread:?}"
    );
}

/// Markdown files of the crate's own documentation: everything outside
/// `target/` and `defaults/` (embedded templates with placeholder links).
fn doc_files(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let name = entry.file_name();
        if path.is_dir() {
            if dir == crate_dir() && (name == "target" || name == "defaults") {
                continue;
            }
            doc_files(&path, out);
        } else if path.extension().is_some_and(|e| e == "md") {
            out.push(path);
        }
    }
}

/// Relative link targets outside code fences: `(line, target)`.
fn relative_links(text: &str) -> Vec<(usize, String)> {
    let mut links = Vec::new();
    let mut in_fence = false;
    for (index, line) in text.lines().enumerate() {
        if line.trim_start().starts_with("```") {
            in_fence = !in_fence;
            continue;
        }
        if in_fence {
            continue;
        }
        let mut rest = line;
        while let Some(pos) = rest.find("](") {
            rest = &rest[pos + 2..];
            let Some(end) = rest.find(')') else { break };
            let target = rest[..end].trim_matches(['<', '>']);
            rest = &rest[end..];
            if target.is_empty()
                || target.starts_with('#')
                || target.contains("://")
                || target.starts_with("mailto:")
            {
                continue;
            }
            let path = target.split('#').next().unwrap_or_default();
            links.push((index + 1, path.to_string()));
        }
    }
    links
}

#[test]
fn every_relative_doc_link_resolves() {
    let root = crate_dir();
    let mut files = Vec::new();
    doc_files(&root, &mut files);
    files.sort();
    assert!(files.iter().any(|f| f.ends_with("README.md")));

    let mut broken = Vec::new();
    for file in &files {
        let text = std::fs::read_to_string(file).unwrap_or_default();
        let dir = file.parent().unwrap_or(&root);
        for (line, target) in relative_links(&text) {
            if !dir.join(&target).exists() {
                let shown = file.strip_prefix(&root).unwrap_or(file).display();
                broken.push(format!("tools/repo/{shown}:{line} -> {target}"));
            }
        }
    }
    assert!(
        broken.is_empty(),
        "broken links:\n  {}",
        broken.join("\n  ")
    );
}

#[test]
fn relative_links_skips_anchors_urls_and_fences() {
    let text = "\
[a](./A.md#part) [b](#local) [c](https://x.test/y) [d](<../B.md>)
```
[e](./not-a-link.md)
```";
    assert_eq!(
        relative_links(text),
        vec![(1, "./A.md".to_string()), (1, "../B.md".to_string())]
    );
}

#[test]
fn no_document_places_plans_under_docs_plans() {
    let root = crate_dir();
    let mut files = Vec::new();
    doc_files(&root, &mut files);
    let stale: Vec<String> = files
        .iter()
        .filter(|f| !f.ends_with("CHANGELOG.md"))
        .filter(|f| {
            std::fs::read_to_string(f)
                .unwrap_or_default()
                .contains("_docs/plans")
        })
        .map(|f| f.strip_prefix(&root).unwrap_or(f).display().to_string())
        .collect();
    assert!(
        stale.is_empty(),
        "plans are read from .repo/storage/, but these documents say _docs/plans: {stale:?}"
    );
}

#[test]
fn every_manifest_path_in_the_docs_exists() {
    // Commands in the docs run from the super-tools root (`tools/repo/../..`).
    let root = crate_dir();
    let workspace = root.join("..").join("..");
    let mut files = Vec::new();
    doc_files(&root, &mut files);
    files.sort();

    let mut missing = Vec::new();
    for file in &files {
        let text = std::fs::read_to_string(file).unwrap_or_default();
        for (index, line) in text.lines().enumerate() {
            let mut words = line.split_whitespace();
            while let Some(word) = words.next() {
                if word != "--manifest-path" {
                    continue;
                }
                let Some(path) = words.next() else { break };
                let path = path.trim_matches('`');
                if !workspace.join(path).is_file() {
                    let shown = file.strip_prefix(&root).unwrap_or(file).display();
                    missing.push(format!("tools/repo/{shown}:{} -> {path}", index + 1));
                }
            }
        }
    }
    assert!(
        missing.is_empty(),
        "--manifest-path names a file that does not exist:\n  {}",
        missing.join("\n  ")
    );
}

/// Sections of `text`: the lines from one heading (outside code fences) up to
/// the next, as `(first line number, body)`.
fn sections(text: &str) -> Vec<(usize, String)> {
    let mut out: Vec<(usize, String)> = vec![(1, String::new())];
    let mut in_fence = false;
    for (index, line) in text.lines().enumerate() {
        if line.trim_start().starts_with("```") {
            in_fence = !in_fence;
        } else if !in_fence && line.starts_with('#') {
            out.push((index + 1, String::new()));
        }
        if let Some((_, body)) = out.last_mut() {
            body.push_str(line);
            body.push('\n');
        }
    }
    out
}

/// The external plugin sources, as the documentation names them.
const SOURCES: [&str; 4] = [".repo/plugins", "extra_paths", "$REPO_PLUGIN_PATH", "$PATH"];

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

fn write_executable(path: &Path) {
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    std::fs::write(path, "#!/bin/sh\nexit 0\n").unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755)).unwrap();
    }
}

/// The order in which the binary consults the external plugin sources,
/// observed rather than assumed: a plugin named `drift-probe` is placed in
/// every source, `repo plugins info drift-probe` reports which one won, that
/// copy is removed, and the question is asked again until none is left.
fn observed_discovery_order() -> Vec<&'static str> {
    const NAME: &str = "drift-probe";
    let root = temp_dir("discovery-order");
    std::fs::create_dir_all(root.join(".git")).unwrap();
    std::fs::create_dir_all(root.join(".repo")).unwrap();
    std::fs::write(
        root.join(".repo").join("config.toml"),
        "[plugins]\nextra_paths = [\"extra\"]\n",
    )
    .unwrap();
    let copies: [(&str, PathBuf); 4] = [
        (SOURCES[0], root.join(".repo/plugins").join(NAME).join(NAME)),
        (SOURCES[1], root.join("extra").join(NAME).join(NAME)),
        (SOURCES[2], root.join("rpp").join(format!("repo-{NAME}"))),
        (SOURCES[3], root.join("path").join(format!("repo-{NAME}"))),
    ];
    for (_, path) in &copies {
        write_executable(path);
    }

    let info = || {
        Command::new(env!("CARGO_BIN_EXE_repo"))
            .args(["plugins", "info", NAME, "--json"])
            .current_dir(&root)
            .env("REPO_PLUGIN_PATH", root.join("rpp"))
            .env("PATH", root.join("path"))
            .output()
            .unwrap()
    };
    let mut order = Vec::new();
    for _ in 0..copies.len() {
        let output = info();
        assert!(
            output.status.success(),
            "repo plugins info {NAME} failed with {} copies left: {}",
            copies.len() - order.len(),
            String::from_utf8_lossy(&output.stderr)
        );
        let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        let resolved = PathBuf::from(json["path"].as_str().unwrap_or_default());
        let (source, path) = copies
            .iter()
            .find(|(_, path)| *path == resolved)
            .unwrap_or_else(|| {
                panic!(
                    "{NAME} resolved to an unplanted path: {}",
                    resolved.display()
                )
            });
        order.push(*source);
        std::fs::remove_file(path).unwrap();
    }
    let none_left = info();
    std::fs::remove_dir_all(&root).ok();
    assert_eq!(
        none_left.status.code(),
        Some(1),
        "no copy of {NAME} is left"
    );
    order
}

#[test]
fn discovery_consults_every_external_source_once() {
    let mut order = observed_discovery_order();
    order.sort_unstable();
    let mut all = SOURCES.to_vec();
    all.sort_unstable();
    assert_eq!(order, all);
}

/// `text` without in-page links (`[label](#anchor)`): a pointer to the
/// discovery section is not itself a description of discovery.
fn without_anchor_links(text: &str) -> String {
    let mut out = String::new();
    let mut rest = text;
    while let Some(start) = rest.find('[') {
        let tail = &rest[start..];
        // The label's first `]` must open an anchor target: `[label](#...)`.
        let span = tail
            .find(']')
            .filter(|close| tail[*close..].starts_with("](#") && !tail[..*close].contains('\n'))
            .and_then(|close| tail[close..].find(')').map(|end| close + end + 1));
        if let Some(len) = span {
            out.push_str(&rest[..start]);
            rest = &tail[len..];
        } else {
            out.push_str(&rest[..=start]);
            rest = &rest[start + 1..];
        }
    }
    out.push_str(rest);
    out
}

/// Why a section that describes plugin discovery misstates its sources, if it
/// does, against the order the binary consults them in.
fn discovery_problem(section: &str, order: &[&str]) -> Option<String> {
    let positions: Vec<Option<usize>> = order.iter().map(|s| section.find(s)).collect();
    let prose = without_anchor_links(section).to_lowercase();
    if !prose.contains("discover") || positions.iter().all(Option::is_none) {
        return None;
    }
    let missing: Vec<&str> = order
        .iter()
        .zip(&positions)
        .filter(|(_, p)| p.is_none())
        .map(|(s, _)| *s)
        .collect();
    if !missing.is_empty() {
        return Some(format!("omits {missing:?}"));
    }
    let found: Vec<usize> = positions.into_iter().flatten().collect();
    if found.windows(2).any(|w| w[0] > w[1]) {
        return Some(format!("does not list them in the order {order:?}"));
    }
    None
}

#[test]
fn every_plugin_discovery_description_names_all_sources_in_order() {
    let order = observed_discovery_order();
    let root = crate_dir();
    let mut files = Vec::new();
    doc_files(&root, &mut files);
    files.sort();

    let mut problems = Vec::new();
    for file in files.iter().filter(|f| !f.ends_with("CHANGELOG.md")) {
        let text = std::fs::read_to_string(file).unwrap_or_default();
        for (line, body) in sections(&text) {
            if let Some(problem) = discovery_problem(&body, &order) {
                let shown = file.strip_prefix(&root).unwrap_or(file).display();
                problems.push(format!("tools/repo/{shown}:{line} {problem}"));
            }
        }
    }
    assert!(
        problems.is_empty(),
        "plugin discovery described against the binary's order {order:?}:\n  {}",
        problems.join("\n  ")
    );
}

#[test]
fn discovery_problem_checks_presence_and_order() {
    let all = "discovered from `.repo/plugins/`, `extra_paths`, `$REPO_PLUGIN_PATH`, then `$PATH`";
    assert_eq!(discovery_problem(all, &SOURCES), None);
    assert_eq!(
        discovery_problem("no sources are discovered here", &SOURCES),
        None
    );
    assert_eq!(
        discovery_problem("`.repo/plugins/` holds files", &SOURCES),
        None
    );
    assert!(
        discovery_problem(
            "discovered from `.repo/plugins/<name>/plugin.toml`",
            &SOURCES
        )
        .is_some_and(|p| p.starts_with("omits"))
    );
    let swapped =
        "discovered in `.repo/plugins/`, `extra_paths`, and on `$PATH`/`$REPO_PLUGIN_PATH`";
    assert!(discovery_problem(swapped, &SOURCES).is_some_and(|p| p.contains("order")));
    let pointer = "`extra_paths` is described under [Discovery sources](#discovery-sources).";
    assert_eq!(discovery_problem(pointer, &SOURCES), None);
}

#[test]
fn without_anchor_links_keeps_other_links_and_brackets() {
    assert_eq!(
        without_anchor_links("see [A](#a) and [B](./b.md#c), [x] [C](#c)."),
        "see  and [B](./b.md#c), [x] ."
    );
}

/// Writes `files` (path relative to `root`, contents) under `root`.
fn write_files(root: &Path, files: &[(&str, &str)]) {
    for (rel, contents) in files {
        let path = root.join(rel);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, contents).unwrap();
    }
}

#[test]
fn readme_overview_sample_is_what_repo_prints() {
    let samples: Vec<String> = fences(README, "text")
        .into_iter()
        .filter(|b| b.contains("docs overview"))
        .collect();
    assert_eq!(
        samples.len(),
        1,
        "expected one ```text overview sample in README.md"
    );
    // A repository whose inventory matches the sample: two complete plans,
    // one proposed design, no ADRs, and two references, one of them without
    // frontmatter (status shown as an em dash).
    let root = temp_dir("overview-sample");
    write_files(
        &root,
        &[
            (".git/HEAD", ""),
            (".repo/config.toml", "[repo]\nname = \"formal-schema\"\n"),
            (
                ".repo/storage/plan-a.md",
                "---\ntitle: Plan A\nstatus: complete\n---\n",
            ),
            (
                ".repo/storage/plan-b.md",
                "---\ntitle: Plan B\nstatus: complete\n---\n",
            ),
            (
                "_docs/designs/design.md",
                "---\ntitle: Design\nstatus: proposal\n---\n",
            ),
            (
                "_docs/references/spec.md",
                "---\ntitle: Spec\nstatus: draft\n---\n",
            ),
            ("_docs/references/notes.md", "# Notes\n"),
        ],
    );
    let empty = root.join("empty-path");
    std::fs::create_dir_all(&empty).unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_repo"))
        .arg("--plain")
        .current_dir(&root)
        .env_remove("REPO_PLUGIN_PATH")
        .env("PATH", &empty)
        .output()
        .unwrap();
    std::fs::remove_dir_all(&root).ok();
    assert_eq!(output.status.code(), Some(0), "{output:?}");
    let printed = String::from_utf8(output.stdout).unwrap();
    assert_eq!(
        samples[0].trim_end(),
        printed.trim_end(),
        "README.md overview sample differs from `repo --plain` output"
    );
}
