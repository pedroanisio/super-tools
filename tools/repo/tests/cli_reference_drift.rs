//! Drift test: `docs/cli-reference.md` against the clap command tree.
//!
//! The clap definitions in `src/cli.rs` are the source of truth. This test
//! extracts every command path and every long flag from `Cli::command()` and
//! asserts that the reference:
//!
//! - has a heading naming each command path (``## `repo docs` ``,
//!   ``### `repo docs plans` ``, ...), and no heading naming a command that
//!   does not exist;
//! - mentions each command's own long flags in that command's context;
//! - mentions no long flag in a context where clap does not accept it;
//! - writes no `repo ...` invocation in code (a code span or fenced line)
//!   whose words do not resolve: every word that is not a flag, an option's
//!   value, or a placeholder (`<NAME>`, `[QUERY]`) names a subcommand, unless
//!   the command reached so far takes a positional argument there.
//!
//! A flag's context is the command of the innermost enclosing command heading,
//! or, inside a code span or fenced code line, the command an inline
//! `repo <sub> <sub> ...` invocation resolves to.

use std::collections::{BTreeMap, BTreeSet};

use clap::{Command, CommandFactory};
use repo::cli::Cli;

const REFERENCE: &str = include_str!("../docs/cli-reference.md");

/// A command path below the root: `[]` is `repo`, `["docs", "plans"]` is
/// `repo docs plans`.
type CmdPath = Vec<String>;

struct Surface {
    root: Command,
    /// `root` after `Command::build`, which resolves derive-time settings
    /// such as `allow_external_subcommands`. Kept apart from `root` because
    /// building also adds the implicit `help` subcommands and flags, which
    /// the reference does not document per command.
    built: Command,
    /// Every visible command path and the long flags it defines itself.
    commands: BTreeMap<CmdPath, BTreeSet<String>>,
    /// Long flags accepted by every command.
    globals: BTreeSet<String>,
}

impl Surface {
    fn from_clap() -> Self {
        let root = Cli::command();
        let mut built = root.clone();
        built.build();
        let mut globals: BTreeSet<String> = ["help", "version"].map(String::from).into();
        for arg in root.get_arguments().filter(|a| a.is_global_set()) {
            if let Some(long) = arg.get_long() {
                globals.insert(long.to_string());
            }
        }
        let mut commands = BTreeMap::new();
        collect(&root, Vec::new(), &mut commands);
        Self {
            root,
            built,
            commands,
            globals,
        }
    }

    /// Resolve `word` as a subcommand name or alias of the command at `path`.
    fn child(&self, path: &[String], word: &str) -> Option<CmdPath> {
        let mut cmd = &self.root;
        for name in path {
            cmd = cmd.find_subcommand(name)?;
        }
        let sub = cmd.find_subcommand(word)?;
        if sub.is_hide_set() {
            return None;
        }
        let mut child = path.to_vec();
        child.push(sub.get_name().to_string());
        Some(child)
    }

    fn accepts(&self, path: &CmdPath, flag: &str) -> bool {
        self.globals.contains(flag) || self.commands.get(path).is_some_and(|f| f.contains(flag))
    }

    fn command(&self, path: &[String]) -> Option<&Command> {
        let mut cmd = &self.built;
        for name in path {
            cmd = cmd.find_subcommand(name)?;
        }
        Some(cmd)
    }

    /// Whether the command at `path` accepts a word that is not one of its
    /// subcommands: it has a positional argument, or it captures arbitrary
    /// words as an external subcommand (`repo prompt <NAME>`). The root's
    /// external subcommand is not counted: it names a plugin discovered at
    /// run time, which the reference can only write as a placeholder
    /// (`repo <name>`), never as a concrete word.
    fn takes_free_word(&self, path: &[String]) -> bool {
        self.command(path).is_some_and(|cmd| {
            cmd.get_positionals().next().is_some()
                || (!path.is_empty() && cmd.is_allow_external_subcommands_set())
        })
    }

    /// Whether `token` (`--status`, `--status=x`, `-n`) is an option of the
    /// command at `path`, or a global one, that consumes the next word.
    fn flag_takes_value(&self, path: &[String], token: &str) -> bool {
        if token.contains('=') {
            return false;
        }
        let matches = |arg: &clap::Arg| {
            if let Some(long) = token.strip_prefix("--") {
                return arg.get_long() == Some(long);
            }
            let short: Vec<char> = token.trim_start_matches('-').chars().collect();
            short.len() == 1 && arg.get_short() == Some(short[0])
        };
        let own = self
            .command(path)
            .into_iter()
            .flat_map(Command::get_arguments);
        let globals = self.root.get_arguments().filter(|a| a.is_global_set());
        own.chain(globals)
            .find(|arg| matches(arg))
            .is_some_and(|arg| arg.get_action().takes_values())
    }
}

/// Where a code segment's `repo` invocation stands while its words are read.
struct Invocation {
    path: CmdPath,
    /// The next word is the value of the preceding option.
    value_pending: bool,
    /// A positional, placeholder, or external word was reached: later words
    /// are arguments, not subcommands.
    arguments: bool,
}

fn collect(cmd: &Command, path: CmdPath, out: &mut BTreeMap<CmdPath, BTreeSet<String>>) {
    let flags = cmd
        .get_arguments()
        .filter(|a| !a.is_global_set() && !a.is_hide_set())
        .filter_map(|a| a.get_long().map(str::to_string))
        .collect();
    for sub in cmd.get_subcommands().filter(|s| !s.is_hide_set()) {
        let mut child = path.clone();
        child.push(sub.get_name().to_string());
        collect(sub, child, out);
    }
    out.insert(path, flags);
}

fn show(path: &[String]) -> String {
    if path.is_empty() {
        "repo".to_string()
    } else {
        format!("repo {}", path.join(" "))
    }
}

#[derive(Default)]
struct Scan {
    /// Command paths that have a heading.
    headed: BTreeSet<CmdPath>,
    /// `(command, flag)` pairs the reference mentions in that command's context.
    mentioned: BTreeSet<(CmdPath, String)>,
    /// Headings or flags that name something clap does not define.
    errors: Vec<String>,
}

/// Resolve the words after `repo` in a heading's code span to a command path.
/// Stops at the first placeholder or flag (`<NAME>`, `[args...]`, `-n`).
fn heading_command(surface: &Surface, span: &str) -> Result<CmdPath, String> {
    let mut path = Vec::new();
    for word in span.split_whitespace().skip(1) {
        if word.starts_with(['<', '[', '-']) {
            break;
        }
        path = surface
            .child(&path, word)
            .ok_or_else(|| format!("heading `{span}` names a command clap does not define"))?;
    }
    Ok(path)
}

fn scan(surface: &Surface, text: &str) -> Scan {
    let mut out = Scan::default();
    // (heading level, commands that heading documents)
    let mut stack: Vec<(usize, Vec<CmdPath>)> = Vec::new();
    let mut in_fence = false;

    for (index, line) in text.lines().enumerate() {
        let line_no = index + 1;
        if line.trim_start().starts_with("```") {
            in_fence = !in_fence;
            continue;
        }

        if !in_fence && line.starts_with('#') {
            let level = line.chars().take_while(|&c| c == '#').count();
            while stack.last().is_some_and(|(l, _)| *l >= level) {
                stack.pop();
            }
            let mut paths = Vec::new();
            for span in line.split('`').skip(1).step_by(2) {
                if span == "repo" || span.starts_with("repo ") {
                    match heading_command(surface, span) {
                        Ok(path) => paths.push(path),
                        Err(e) => out.errors.push(format!("line {line_no}: {e}")),
                    }
                }
            }
            if !paths.is_empty() {
                out.headed.extend(paths.iter().cloned());
                stack.push((level, paths));
            }
            continue;
        }

        let section: Vec<CmdPath> = stack
            .last()
            .map_or_else(|| vec![Vec::new()], |(_, paths)| paths.clone());

        // Inside a fence the whole line is code; outside, odd segments between
        // backticks are inline code spans. Each segment starts a fresh context.
        let segments: Vec<&str> = if in_fence {
            vec![line]
        } else {
            line.split('`').collect()
        };
        for (index, segment) in segments.into_iter().enumerate() {
            let is_code = in_fence || index % 2 == 1;
            let mut invocation: Option<Invocation> = None;
            for raw in segment.split_whitespace() {
                let token = raw.trim_matches(|c: char| ",.;:()[]\"'".contains(c));
                if token == "repo" {
                    invocation = Some(Invocation {
                        path: Vec::new(),
                        value_pending: false,
                        arguments: false,
                    });
                    continue;
                }
                if !token.starts_with('-') {
                    let Some(inv) = invocation.as_mut() else {
                        continue;
                    };
                    if inv.value_pending {
                        inv.value_pending = false;
                    } else if inv.arguments || token.is_empty() {
                    } else if raw.starts_with(['<', '[', '{', '$']) {
                        inv.arguments = true;
                    } else if let Some(child) = surface.child(&inv.path, token) {
                        inv.path = child;
                    } else if surface.takes_free_word(&inv.path) {
                        inv.arguments = true;
                    } else if is_code {
                        out.errors.push(format!(
                            "line {line_no}: `{token}` is not a subcommand of `{}`, which takes no positional argument",
                            show(&inv.path)
                        ));
                        inv.arguments = true;
                    }
                    continue;
                }
                if let Some(inv) = invocation.as_mut() {
                    inv.value_pending = surface.flag_takes_value(&inv.path, token);
                }
                let Some(flag) = token.strip_prefix("--") else {
                    continue;
                };
                let flag = flag.split(['=', '<']).next().unwrap_or_default();
                if flag.is_empty() || !flag.chars().all(|c| c.is_ascii_alphanumeric() || c == '-') {
                    continue;
                }
                let contexts = invocation
                    .as_ref()
                    .map_or_else(|| section.clone(), |inv| vec![inv.path.clone()]);
                for ctx in contexts {
                    if surface.accepts(&ctx, flag) {
                        out.mentioned.insert((ctx, flag.to_string()));
                    } else {
                        out.errors.push(format!(
                            "line {line_no}: `--{flag}` is documented for `{}`, which does not accept it",
                            show(&ctx)
                        ));
                    }
                }
            }
        }
    }
    out
}

/// Everything the reference gets wrong, against the clap surface.
fn drift(surface: &Surface, text: &str) -> Vec<String> {
    let scan = scan(surface, text);
    let mut problems = scan.errors;
    for (path, flags) in &surface.commands {
        if !scan.headed.contains(path) {
            problems.push(format!("no heading documents `{}`", show(path)));
        }
        let required = if path.is_empty() {
            flags.union(&surface.globals).cloned().collect()
        } else {
            flags.clone()
        };
        for flag in required {
            if !scan.mentioned.contains(&(path.clone(), flag.clone())) {
                problems.push(format!("`{}` does not document `--{flag}`", show(path)));
            }
        }
    }
    problems
}

#[test]
fn cli_reference_matches_clap_surface() {
    let surface = Surface::from_clap();
    let problems = drift(&surface, REFERENCE);
    assert!(
        problems.is_empty(),
        "tools/repo/docs/cli-reference.md drifted from src/cli.rs:\n  {}",
        problems.join("\n  ")
    );
}

#[test]
fn surface_extraction_sees_nested_commands_and_flags() {
    let surface = Surface::from_clap();
    let plans = vec!["docs".to_string(), "plans".to_string()];
    assert!(surface.commands[&plans].contains("sort"));
    assert!(surface.commands.contains_key(&vec!["init".to_string()]));
    assert!(surface.globals.contains("json") && surface.globals.contains("plain"));
    assert_eq!(surface.child(&[], "docs").map(|p| p.len()), Some(1));
    assert_eq!(
        surface.child(&["docs".to_string()], "refs"),
        Some(vec!["docs".to_string(), "references".to_string()])
    );
}

#[test]
fn drift_flags_a_heading_for_a_nonexistent_command() {
    let surface = Surface::from_clap();
    let problems = drift(&surface, "## `repo frobnicate`\n");
    assert!(
        problems.iter().any(|p| p.contains("repo frobnicate")),
        "{problems:?}"
    );
}

#[test]
fn drift_flags_a_flag_documented_on_the_wrong_command() {
    let surface = Surface::from_clap();
    let problems = drift(
        &surface,
        "## `repo docs`\n\n- `--status <STATUS>` filters\n",
    );
    assert!(
        problems
            .iter()
            .any(|p| p.contains("`--status` is documented for `repo docs`")),
        "{problems:?}"
    );
}

#[test]
fn drift_flags_an_invocation_with_a_nonexistent_flag() {
    let surface = Surface::from_clap();
    let problems = drift(&surface, "```bash\nrepo ulid --frobnicate\n```\n");
    assert!(
        problems
            .iter()
            .any(|p| p.contains("`--frobnicate` is documented for `repo ulid`")),
        "{problems:?}"
    );
}

#[test]
fn drift_flags_an_undocumented_command_and_flag() {
    let surface = Surface::from_clap();
    let problems = drift(&surface, "");
    assert!(
        problems
            .iter()
            .any(|p| p == "no heading documents `repo init`")
    );
    assert!(
        problems
            .iter()
            .any(|p| p == "`repo skills deploy` does not document `--force`")
    );
}

#[test]
fn shell_comments_in_fences_are_not_headings() {
    let surface = Surface::from_clap();
    let scan = scan(&surface, "```bash\n# `repo frobnicate`\n```\n");
    assert!(scan.errors.is_empty(), "{:?}", scan.errors);
}

#[test]
fn drift_flags_an_invocation_of_a_nonexistent_subcommand() {
    let surface = Surface::from_clap();
    let problems = drift(
        &surface,
        "Run `repo frobnicate` first.\n\n```bash\nrepo plugins frobnicate\n```\n",
    );
    for expected in [
        "line 1: `frobnicate` is not a subcommand of `repo`",
        "line 4: `frobnicate` is not a subcommand of `repo plugins`",
    ] {
        assert!(
            problems.iter().any(|p| p.starts_with(expected)),
            "{expected:?} not in {problems:?}"
        );
    }
}

#[test]
fn invocations_accept_positionals_option_values_and_placeholders() {
    let surface = Surface::from_clap();
    let text = "\
```bash
repo docs plans plan-phase-0
repo docs designs --status accepted --json
repo ulid -n 3
repo prompt format-plan
repo plugins info docs
repo completions zsh
repo <name> [args...]
repo docs [COMMAND]
```

The repo root is where `repo` runs; run `repo docs` there.
";
    assert!(
        scan(&surface, text).errors.is_empty(),
        "{:?}",
        scan(&surface, text).errors
    );
}
