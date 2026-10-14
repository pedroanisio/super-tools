//! Drift tests for the crate's prose documentation against the code.
//!
//! - `README.md` has a section for every top-level command clap defines.
//! - The README's `plugin.toml` and `.repo/config.toml` examples deserialize
//!   into the types the CLI reads, with every documented key taking effect.
//! - Every relative Markdown link in the crate's documentation resolves.
//! - No document places plans under `_docs/plans`; plans live in
//!   `.repo/storage/` (see `DocKind::Plans` in `src/plugin/builtin/docs.rs`).

use std::path::{Path, PathBuf};

use clap::CommandFactory;
use repo::cli::Cli;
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

/// External plugin sources in the order `discover_plugins` consults them
/// (src/plugin/mod.rs).
const DISCOVERY_ORDER: [&str; 4] = [".repo/plugins", "extra_paths", "$REPO_PLUGIN_PATH", "$PATH"];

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

/// Why a section that describes plugin discovery misstates its sources, if it does.
fn discovery_problem(section: &str) -> Option<String> {
    let positions: Vec<Option<usize>> = DISCOVERY_ORDER.iter().map(|s| section.find(s)).collect();
    let prose = without_anchor_links(section).to_lowercase();
    if !prose.contains("discover") || positions.iter().all(Option::is_none) {
        return None;
    }
    let missing: Vec<&str> = DISCOVERY_ORDER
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
        return Some(format!(
            "does not list them in the order {DISCOVERY_ORDER:?}"
        ));
    }
    None
}

#[test]
fn every_plugin_discovery_description_names_all_sources_in_order() {
    let root = crate_dir();
    let mut files = Vec::new();
    doc_files(&root, &mut files);
    files.sort();

    let mut problems = Vec::new();
    for file in files.iter().filter(|f| !f.ends_with("CHANGELOG.md")) {
        let text = std::fs::read_to_string(file).unwrap_or_default();
        for (line, body) in sections(&text) {
            if let Some(problem) = discovery_problem(&body) {
                let shown = file.strip_prefix(&root).unwrap_or(file).display();
                problems.push(format!("tools/repo/{shown}:{line} {problem}"));
            }
        }
    }
    assert!(
        problems.is_empty(),
        "plugin discovery described against src/plugin/mod.rs:\n  {}",
        problems.join("\n  ")
    );
}

#[test]
fn discovery_problem_checks_presence_and_order() {
    let all = "discovered from `.repo/plugins/`, `extra_paths`, `$REPO_PLUGIN_PATH`, then `$PATH`";
    assert_eq!(discovery_problem(all), None);
    assert_eq!(discovery_problem("no sources are discovered here"), None);
    assert_eq!(discovery_problem("`.repo/plugins/` holds files"), None);
    assert!(
        discovery_problem("discovered from `.repo/plugins/<name>/plugin.toml`")
            .is_some_and(|p| p.starts_with("omits"))
    );
    let swapped =
        "discovered in `.repo/plugins/`, `extra_paths`, and on `$PATH`/`$REPO_PLUGIN_PATH`";
    assert!(discovery_problem(swapped).is_some_and(|p| p.contains("order")));
    let pointer = "`extra_paths` is described under [Discovery sources](#discovery-sources).";
    assert_eq!(discovery_problem(pointer), None);
}

#[test]
fn without_anchor_links_keeps_other_links_and_brackets() {
    assert_eq!(
        without_anchor_links("see [A](#a) and [B](./b.md#c), [x] [C](#c)."),
        "see  and [B](./b.md#c), [x] ."
    );
}
