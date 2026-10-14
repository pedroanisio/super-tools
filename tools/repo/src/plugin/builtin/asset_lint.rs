//! Integrity lint for the default assets compiled into the binary.
//!
//! Every file under `defaults/` that an embedding table pulls in with
//! `include_str!` / `include_bytes!` ships verbatim into downstream
//! repositories. A 0-byte file, a document cut off mid-section, or a pointer
//! to a reference that is never shipped is therefore a defect every install
//! reproduces. Each embedding table runs its own entries through
//! [`check_asset`], so the set of assets checked is derived from the code that
//! embeds them rather than from a hand-maintained list.

/// A `references/<file>` path mentioned inside an embedded asset.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RefMention {
    /// `.repo/references/<file>`: the project copy written by `repo skills init`.
    Repo(String),
    /// Bare `references/<file>`: relative to the deployed skill directory.
    Bundle(String),
}

impl std::fmt::Display for RefMention {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Repo(name) => write!(f, ".repo/references/{name}"),
            Self::Bundle(name) => write!(f, "references/{name}"),
        }
    }
}

const REFERENCES_DIR: &str = "references/";
const REPO_PREFIX: &str = ".repo/";

fn is_file_name_char(c: char) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-')
}

fn is_path_char(c: char) -> bool {
    is_file_name_char(c) || matches!(c, '/' | '~' | '$' | '{' | '}')
}

/// Every `references/<file>` mention in `body`, in order of appearance.
///
/// A mention preceded by `.repo/` is a [`RefMention::Repo`]; one preceded by
/// anything that is not a path character is a [`RefMention::Bundle`]. A
/// mention that is the tail of some other path (`docs/references/x.md`) points
/// outside the shipped assets and is not returned. Trailing sentence
/// punctuation is not part of the file name.
pub fn reference_mentions(body: &str) -> Vec<RefMention> {
    let mut mentions = Vec::new();
    for (start, _) in body.match_indices(REFERENCES_DIR) {
        let tail = &body[start + REFERENCES_DIR.len()..];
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
            mentions.push(RefMention::Repo(name.to_owned()));
        } else if !head.chars().next_back().is_some_and(is_path_char) {
            mentions.push(RefMention::Bundle(name.to_owned()));
        }
    }
    mentions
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
        RefMention::Bundle(name.to_owned())
    }

    fn repo(name: &str) -> RefMention {
        RefMention::Repo(name.to_owned())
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
        assert!(reference_mentions(body).is_empty());
    }

    #[test]
    fn mention_at_start_of_body_is_bundle() {
        assert_eq!(reference_mentions("references/a.md"), vec![bundle("a.md")]);
    }

    #[test]
    fn clean_markdown_passes() {
        assert!(lint_text("a.md", "# T\n\nBody.\n").is_empty());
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
        assert!(lint_text("a.toml", "x = 1\n# commented out\n").is_empty());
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
