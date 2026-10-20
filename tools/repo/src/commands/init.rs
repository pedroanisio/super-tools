use crate::config::find_repo_root;
use crate::output::{self, dim, green, yellow};
use crate::plugin;

const BUILTIN_DOCS: &[(&str, &str)] = &[
    ("CLAUDE.md", include_str!("../../defaults/docs/CLAUDE.md")),
    (
        "DISCLAIMER.md",
        include_str!("../../defaults/docs/DISCLAIMER.md"),
    ),
];

#[must_use]
pub fn run(json: bool) -> i32 {
    let repo_root = find_repo_root();
    super::overview::ensure_repo_dirs(&repo_root);

    // In JSON mode we suppress every sub-step's human stdout (routed through
    // `sout!`) so the only thing on stdout is the single aggregate object we
    // print at the end. Diagnostics on stderr are never suppressed.
    if json {
        output::set_quiet(true);
    } else {
        println!(
            "  {} initializing .repo/ in {}",
            green("=>"),
            repo_root.display()
        );
        println!();
        println!("  {} health", green("::"));
    }

    let mut overall: i32 = 0;

    let health_code = plugin::builtin::health::run(&repo_root, &["init"]);
    if health_code != 0 {
        overall = health_code;
    }

    if !json {
        println!();
        println!("  {} skills, references, schemas", green("::"));
    }
    let skills_code = plugin::builtin::skills::run(&repo_root, &["init"]);
    if skills_code != 0 {
        overall = skills_code;
    }

    if !json {
        println!();
        println!("  {} prompts", green("::"));
    }
    let prompt_code = plugin::builtin::prompt::run(&repo_root, &["init"]);
    if prompt_code != 0 {
        overall = prompt_code;
    }

    if !json {
        println!();
        println!("  {} docs", green("::"));
    }
    let mut docs_written = 0u32;
    let mut docs_code = 0;
    for (name, content) in BUILTIN_DOCS {
        let target = repo_root.join(name);
        if target.exists() {
            if !json {
                println!("  {} {} already exists (not overwritten)", dim("--"), name);
            }
            continue;
        }
        if let Err(e) = std::fs::write(&target, *content) {
            eprintln!("  {} failed to write {name}: {e}", yellow("!!"));
            overall = 1;
            docs_code = 1;
        } else {
            docs_written += 1;
            if !json {
                println!("  {} wrote {name}", green("ok"));
            }
        }
    }

    if json {
        output::set_quiet(false);
        let report = serde_json::json!({
            "ok": overall == 0,
            "exit_code": overall,
            "repo_root": repo_root.display().to_string(),
            "steps": {
                "health":  { "exit_code": health_code },
                "skills":  { "exit_code": skills_code },
                "prompts": { "exit_code": prompt_code },
                "docs":    { "exit_code": docs_code, "written": docs_written },
            }
        });
        println!("{report}");
    } else {
        println!();
        if overall == 0 {
            println!("  {} repo initialized", green("done"));
        } else {
            println!("  {} repo init completed with errors", yellow("!!"));
        }
    }

    overall
}

#[cfg(test)]
mod tests {
    use super::BUILTIN_DOCS;
    use crate::plugin::builtin::asset_lint::{RefMention, assert_clean, check_asset};
    use crate::plugin::builtin::skills::ships_repo_asset;

    /// Every document `repo init` writes is non-empty, complete,
    /// newline-terminated, and only points at shipped references.
    #[test]
    fn embedded_docs_are_complete_and_resolve() {
        let mut problems = Vec::new();
        for (name, content) in BUILTIN_DOCS {
            let label = format!("docs/{name}");
            problems.extend(check_asset(&label, content, &|m| match m {
                RefMention::Repo(dir, name) => ships_repo_asset(*dir, name),
                RefMention::Bundle(..) => false,
            }));
        }
        assert_clean(&problems);
    }
}
