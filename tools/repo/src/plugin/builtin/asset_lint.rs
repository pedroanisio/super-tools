//! Integrity lint for the default assets compiled into the binary.
//!
//! Every file under `defaults/` that an embedding table pulls in with
//! `include_str!` / `include_bytes!` ships verbatim into downstream
//! repositories. A 0-byte file, a document cut off mid-section, or a pointer
//! to a file that is never shipped is therefore a defect every install
//! reproduces. A pointer is any `references/`, `examples/` or `templates/`
//! path, bare or under `.repo/`. Each embedding table runs its own entries through
//! [`check_asset`], so the set of assets checked is derived from the code that
//! embeds them rather than from a hand-maintained list.

/// A shipped-asset directory a skill or document can point into.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AssetDir {
    /// `references/`: reference documents.
    References,
    /// `examples/`: worked examples.
    Examples,
    /// `templates/`: blank starting points.
    Templates,
}

impl AssetDir {
    /// Every directory [`asset_mentions`] scans for.
    pub const ALL: [Self; 3] = [Self::References, Self::Examples, Self::Templates];

    /// The directory name, without a trailing slash.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::References => "references",
            Self::Examples => "examples",
            Self::Templates => "templates",
        }
    }
}

/// A `<dir>/<file>` path mentioned inside an embedded asset, where `<dir>` is
/// one of the [`AssetDir`]s.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RefMention {
    /// `.repo/<dir>/<file>`: a project copy under `.repo/`.
    Repo(AssetDir, String),
    /// Bare `<dir>/<file>`: relative to the deployed skill.
    Bundle(AssetDir, String),
}

impl std::fmt::Display for RefMention {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Repo(dir, name) => write!(f, "{REPO_PREFIX}{}/{name}", dir.as_str()),
            Self::Bundle(dir, name) => write!(f, "{}/{name}", dir.as_str()),
        }
    }
}

const REPO_PREFIX: &str = ".repo/";

fn is_file_name_char(c: char) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-')
}

fn is_path_char(c: char) -> bool {
    is_file_name_char(c) || matches!(c, '/' | '~' | '$' | '{' | '}')
}

/// Every `<dir>/<file>` mention in `body` for each [`AssetDir`], in order of
/// appearance.
///
/// A mention preceded by `.repo/` is a [`RefMention::Repo`]; one preceded by
/// anything that is not a path character is a [`RefMention::Bundle`]. A
/// mention that is the tail of some other path (`docs/references/x.md`,
/// `code-examples/y.md`) points outside the shipped assets and is not
/// returned. Trailing sentence punctuation is not part of the file name.
pub fn reference_mentions(body: &str) -> Vec<RefMention> {
    let mut found: Vec<(usize, RefMention)> = Vec::new();
    for dir in AssetDir::ALL {
        let needle = format!("{}/", dir.as_str());
        for (start, _) in body.match_indices(&needle) {
            let tail = &body[start + needle.len()..];
            let name_len = tail
                .char_indices()
                .find(|&(_, c)| !is_file_name_char(c))
                .map_or(tail.len(), |(i, _)| i);
            let name = tail[..name_len].trim_end_matches('.');
            if name.is_empty() {
                continue;
            }
            let head = &body[..start];
            if head.ends_with(REPO_PREFIX) {
                found.push((start, RefMention::Repo(dir, name.to_owned())));
            } else if !head.chars().next_back().is_some_and(is_path_char) {
                found.push((start, RefMention::Bundle(dir, name.to_owned())));
            }
        }
    }
    found.sort_by_key(|&(start, _)| start);
    found.into_iter().map(|(_, mention)| mention).collect()
}

/// Shape problems in one text asset: empty, missing the final newline, or
/// visibly truncated.
///
/// Truncation means the last non-blank line ends with a colon (a list or table
/// that never arrived) or, for Markdown, is a heading with no body or leaves a
/// code fence open.
pub fn lint_text(label: &str, body: &str) -> Vec<String> {
    if body.trim().is_empty() {
        return vec![format!("{label}: empty")];
    }
    let mut problems = Vec::new();
    if !body.ends_with('\n') {
        problems.push(format!("{label}: does not end with a newline"));
    }
    let last = body
        .lines()
        .rev()
        .map(str::trim)
        .find(|line| !line.is_empty())
        .unwrap_or_default();
    if last.ends_with(':') {
        problems.push(format!(
            "{label}: truncated, last line ends with a colon: {last:?}"
        ));
    }
    if std::path::Path::new(label)
        .extension()
        .is_some_and(|ext| ext.eq_ignore_ascii_case("md"))
    {
        if last.starts_with('#') {
            problems.push(format!(
                "{label}: truncated, last line is a heading: {last:?}"
            ));
        }
        let fences = body
            .lines()
            .filter(|line| line.trim_start().starts_with("```"))
            .count();
        if fences % 2 == 1 {
            problems.push(format!("{label}: truncated, a code fence is left open"));
        }
    }
    problems
}

/// [`lint_text`] plus every [`RefMention`] that `resolves` rejects.
pub fn check_asset(label: &str, body: &str, resolves: &dyn Fn(&RefMention) -> bool) -> Vec<String> {
    let mut problems = lint_text(label, body);
    for mention in reference_mentions(body) {
        if !resolves(&mention) {
            problems.push(format!(
                "{label}: `{mention}` does not resolve to a shipped asset"
            ));
        }
    }
    problems
}

/// Fail the calling test with every problem, one per line.
///
/// # Panics
///
/// Panics when `problems` is non-empty.
pub fn assert_clean(problems: &[String]) {
    assert!(
        problems.is_empty(),
        "{} embedded default asset problem(s):\n  {}",
        problems.len(),
        problems.join("\n  ")
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bundle(name: &str) -> RefMention {
        RefMention::Bundle(AssetDir::References, name.to_owned())
    }

    fn repo(name: &str) -> RefMention {
        RefMention::Repo(AssetDir::References, name.to_owned())
    }

    #[test]
    fn mentions_classify_repo_and_bundle_forms() {
        let body = "Read `references/a.md`, then `.repo/references/01X-b.md`.\n";
        assert_eq!(
            reference_mentions(body),
            vec![bundle("a.md"), repo("01X-b.md")]
        );
    }

    #[test]
    fn mentions_drop_trailing_sentence_punctuation() {
        assert_eq!(
            reference_mentions("see references/a.md."),
            vec![bundle("a.md")]
        );
    }

    #[test]
    fn mentions_ignore_foreign_paths_and_bare_directory() {
        let body = "docs/references/x.md and the references/ folder and cross-references/y";
        assert_eq!(reference_mentions(body), [] as [RefMention; 0]);
    }

    #[test]
    fn mention_at_start_of_body_is_bundle() {
        assert_eq!(reference_mentions("references/a.md"), vec![bundle("a.md")]);
    }

    fn shown(body: &str) -> Vec<String> {
        reference_mentions(body)
            .iter()
            .map(ToString::to_string)
            .collect()
    }

    #[test]
    fn mentions_cover_examples_and_templates_in_order() {
        let body = "Use `templates/t.md`, then `examples/a.md`, `references/r.md`, \
                    `.repo/templates/01X-c.md` and `.repo/examples/01X-d.md`.\n";
        assert_eq!(
            shown(body),
            [
                "templates/t.md",
                "examples/a.md",
                "references/r.md",
                ".repo/templates/01X-c.md",
                ".repo/examples/01X-d.md",
            ]
        );
    }

    #[test]
    fn mentions_ignore_foreign_examples_and_templates_paths() {
        let body = "docs/examples/x.md, code-examples/y.md, the templates/ folder\n";
        assert!(shown(body).is_empty(), "{:?}", shown(body));
    }

    #[test]
    fn check_asset_reports_unresolved_template_mention() {
        let body = "Copy `.repo/templates/01X-t.md`.\n";
        let problems = check_asset("s.md", body, &|_| false);
        assert_eq!(
            problems,
            ["s.md: `.repo/templates/01X-t.md` does not resolve to a shipped asset"]
        );
    }

    #[test]
    fn clean_markdown_passes() {
        assert_eq!(lint_text("a.md", "# T\n\nBody.\n"), [] as [String; 0]);
    }

    #[test]
    fn empty_and_whitespace_only_are_rejected() {
        assert_eq!(lint_text("a.md", ""), vec!["a.md: empty".to_owned()]);
        assert_eq!(lint_text("a.md", " \n\n"), vec!["a.md: empty".to_owned()]);
    }

    #[test]
    fn missing_final_newline_is_rejected() {
        let problems = lint_text("a.md", "# T\n\nBody.");
        assert_eq!(problems.len(), 1);
        assert!(problems[0].contains("newline"));
    }

    #[test]
    fn trailing_colon_is_truncation() {
        let problems = lint_text("a.md", "# T\n\nKey sections:\n");
        assert!(problems.iter().any(|p| p.contains("colon")));
    }

    #[test]
    fn trailing_colon_applies_to_non_markdown() {
        let problems = lint_text("a.sh", "echo hi\n# steps:\n");
        assert!(problems.iter().any(|p| p.contains("colon")));
    }

    #[test]
    fn trailing_heading_is_truncation_for_markdown_only() {
        assert!(
            lint_text("a.md", "# T\n\n## Next\n")
                .iter()
                .any(|p| p.contains("heading"))
        );
        assert_eq!(
            lint_text("a.toml", "x = 1\n# commented out\n"),
            [] as [String; 0]
        );
    }

    #[test]
    fn open_code_fence_is_truncation() {
        let problems = lint_text("a.md", "# T\n\n```rust\nfn main() {}\n");
        assert!(problems.iter().any(|p| p.contains("fence")));
    }

    #[test]
    fn check_asset_reports_unresolved_mentions_only() {
        let body = "Read `references/a.md` and `references/b.md`.\n";
        let problems = check_asset("s.md", body, &|m| *m == bundle("a.md"));
        assert_eq!(problems.len(), 1);
        assert!(problems[0].contains("`references/b.md`"));
    }

    #[test]
    #[should_panic(expected = "1 embedded default asset problem(s)")]
    fn assert_clean_panics_with_count() {
        assert_clean(&["x: empty".to_owned()]);
    }
}
