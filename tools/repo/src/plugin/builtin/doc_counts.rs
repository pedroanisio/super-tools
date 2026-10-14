//! Drift guard for counts stated in prose.
//!
//! The crate's documentation and the `repo skills` help text state how many
//! built-in skills, plugins, prompts, references, and schemas the binary
//! ships. Those numbers are derived here from the registries themselves, and
//! every count any of those texts states is checked against them.
//!
//! A stated count is one of:
//! - `<N> skills`, `<N> built-in skills` (likewise for the other nouns)
//! - `skills (<N>)`, `schemas (<N> files)`
//! - `plugins <N> built-in`, the shape of the `repo` overview line
//!
//! `CHANGELOG.md` is excluded: it records historical counts on purpose.

use std::collections::BTreeMap;

const NOUNS: [&str; 5] = ["skill", "plugin", "prompt", "reference", "schema"];

/// Texts whose counts must match the code: `(name, contents)`.
const DOCS: &[(&str, &str)] = &[
    ("README.md", include_str!("../../../README.md")),
    ("AGENTS.md", include_str!("../../../AGENTS.md")),
    ("CONTRIBUTING.md", include_str!("../../../CONTRIBUTING.md")),
    ("PURPOSE.md", include_str!("../../../PURPOSE.md")),
    (
        "docs/architecture.md",
        include_str!("../../../docs/architecture.md"),
    ),
    (
        "docs/cli-reference.md",
        include_str!("../../../docs/cli-reference.md"),
    ),
    (
        "docs/how-to-bootstrap-repo-metadata.md",
        include_str!("../../../docs/how-to-bootstrap-repo-metadata.md"),
    ),
    (
        "docs/quickstart.md",
        include_str!("../../../docs/quickstart.md"),
    ),
    (
        "docs/releasing.md",
        include_str!("../../../docs/releasing.md"),
    ),
];

#[derive(Debug, PartialEq, Eq)]
struct StatedCount {
    line: usize,
    noun: &'static str,
    value: usize,
}

/// The noun `word` starts with, when the character after the noun pluralizes
/// it or ends the word: `skills`, `skill`, `skills:`, and `skill-bundles`
/// qualify; `skillset` does not.
fn noun_at(word: &str) -> Option<&'static str> {
    NOUNS.into_iter().find(|noun| {
        word.strip_prefix(noun).is_some_and(|rest| {
            rest.chars()
                .next()
                .is_none_or(|c| c == 's' || !c.is_alphanumeric())
        })
    })
}

/// The noun that is the whole word immediately before byte offset `end`.
fn noun_before(line: &str, end: usize) -> Option<&'static str> {
    let head = line[..end].trim_end_matches([' ', '(']);
    let word = head
        .rsplit(|c: char| !c.is_alphanumeric() && c != '-')
        .next()
        .unwrap_or_default();
    noun_at(word).filter(|noun| word == *noun || word.strip_prefix(noun) == Some("s"))
}

fn stated_counts(text: &str) -> Vec<StatedCount> {
    let mut found = Vec::new();
    for (index, raw) in text.lines().enumerate() {
        let line = raw.to_lowercase();
        let bytes = line.as_bytes();
        let mut i = 0;
        while i < bytes.len() {
            if !bytes[i].is_ascii_digit() {
                i += 1;
                continue;
            }
            let start = i;
            while i < bytes.len() && bytes[i].is_ascii_digit() {
                i += 1;
            }
            let before = start.checked_sub(1).map(|p| bytes[p]);
            let after = bytes.get(i).copied();
            // Only free-standing integers: not `4.3`, `v0`, `x86`, `2026-10`.
            if before.is_some_and(|b| !matches!(b, b' ' | b'(' | b'\t' | b'*' | b'`' | b'|'))
                || after.is_some_and(|a| a != b' ' && a != b')')
            {
                continue;
            }
            let Ok(value) = line[start..i].parse::<usize>() else {
                continue;
            };
            let rest = line[i..].trim_start();
            let noun = match rest.strip_prefix("built-in") {
                Some(tail) => noun_at(tail.trim_start()).or_else(|| noun_before(&line, start)),
                None => noun_at(rest).or_else(|| {
                    (before == Some(b'('))
                        .then(|| noun_before(&line, start))
                        .flatten()
                }),
            };
            if let Some(noun) = noun {
                found.push(StatedCount {
                    line: index + 1,
                    noun,
                    value,
                });
            }
        }
    }
    found
}

fn expected_counts() -> BTreeMap<&'static str, usize> {
    BTreeMap::from([
        ("skill", super::skills::builtin_skill_count()),
        ("plugin", crate::plugin::builtin_plugins().len()),
        ("prompt", super::prompt::builtin_prompt_count()),
        ("reference", super::skills::builtin_reference_count()),
        ("schema", super::skills::builtin_schema_count()),
    ])
}

fn mismatches(name: &str, text: &str) -> Vec<String> {
    let expected = expected_counts();
    stated_counts(text)
        .into_iter()
        .filter(|c| expected[c.noun] != c.value)
        .map(|c| {
            format!(
                "tools/repo/{name}:{} states {} {}s; the code defines {}",
                c.line, c.value, c.noun, expected[c.noun]
            )
        })
        .collect()
}

#[test]
fn every_count_stated_in_the_docs_matches_the_code() {
    let problems: Vec<String> = DOCS
        .iter()
        .flat_map(|(name, text)| mismatches(name, text))
        .collect();
    assert!(
        problems.is_empty(),
        "stale counts:\n  {}",
        problems.join("\n  ")
    );
}

#[test]
fn every_count_stated_in_skills_help_matches_the_code() {
    let help = super::skills::help_text();
    let problems = mismatches("src/plugin/builtin/skills.rs (help text)", &help);
    assert!(
        problems.is_empty(),
        "stale counts:\n  {}",
        problems.join("\n  ")
    );
    assert!(
        !stated_counts(&help).is_empty(),
        "the skills help text no longer states the skill count; \
         drop this assertion if that is intended"
    );
}

#[test]
fn recognizes_each_count_shape() {
    let text = "\
all 48 built-in skills
skills/ (18 skills)
### Skills (18)
schemas/ # Formal schemas (2 files)
  plugins 2 built-in, 0 external
**7 built-in prompts:**
(8 references)";
    let got: Vec<(usize, &str, usize)> = stated_counts(text)
        .into_iter()
        .map(|c| (c.line, c.noun, c.value))
        .collect();
    assert_eq!(
        got,
        vec![
            (1, "skill", 48),
            (2, "skill", 18),
            (3, "skill", 18),
            (4, "schema", 2),
            (5, "plugin", 2),
            (6, "prompt", 7),
            (7, "reference", 8),
        ]
    );
}

#[test]
fn ignores_numbers_that_are_not_counts() {
    let text = "\
### 4.3 Skill Synchronization
v0.4.0 skills
2026-10-14 prompts
x86 plugins
Reference documents (8: tsdoc-spec, mental-model-schema)
plugins 0 external";
    assert_eq!(stated_counts(text), Vec::new());
}

#[test]
fn reports_a_stale_count_with_its_location() {
    let stale = format!(
        "all {} built-in skills",
        super::skills::builtin_skill_count() + 1
    );
    let problems = mismatches("README.md", &format!("intro\n{stale}\n"));
    assert_eq!(problems.len(), 1, "{problems:?}");
    assert!(
        problems[0].starts_with("tools/repo/README.md:2 states"),
        "{problems:?}"
    );
}
