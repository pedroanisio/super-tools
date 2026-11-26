"""super_tools.doc_coverage: env-var and flag coverage of tool manpages.

Every check runs against a synthetic repository built in a temporary
directory, so the tests pin the checker's contract, not the state of the real
tools (tests/test_doc_coverage_repo.py covers the real repository).
"""

from __future__ import annotations

import io
import os
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from super_tools.doc_coverage import (
    DynamicEnvRead,
    EnvAllowance,
    FlagExemption,
    ForeignSource,
    Policy,
    check_env,
    check_flags,
    env_reads,
    flag_defs,
    main,
)

EMPTY = Policy(allowances=(), dynamic=(), flag_exemptions=(), excluded_paths=())


def manpage(environment: str = "", options: str = "", extra: str = "") -> str:
    """A shell launcher whose MANPAGE has the given ENVIRONMENT and OPTIONS."""
    body = ["NAME", "    demo — a synthetic tool", "SYNOPSIS", "    demo [--quiet] FILE"]
    if options:
        body += ["OPTIONS"] + ["    " + line for line in options.splitlines()]
    if environment:
        body += ["ENVIRONMENT"] + ["    " + line for line in environment.splitlines()]
    if extra:
        body += extra.splitlines()
    lines = ["#!/usr/bin/env sh", "# MANPAGE >>>"]
    lines += ["# " + line for line in body]
    lines += ["# MANPAGE <<<", 'exec python3 "$(dirname "$0")/../tools/demo/main.py" "$@"', ""]
    return "\n".join(lines)


class Repo:
    """A throwaway repository with one tool, `demo`."""

    def __init__(self, test: unittest.TestCase, launcher: str, files: dict[str, str]):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "bin").mkdir()
        bin_path = self.root / "bin" / "demo"
        bin_path.write_text(launcher, encoding="utf-8")
        bin_path.chmod(0o755)
        for rel, text in files.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text), encoding="utf-8")


def subjects(findings, kind: str) -> list[str]:
    return sorted(f.subject for f in findings if f.kind == kind)


class EnvCoverageTests(unittest.TestCase):
    def test_undocumented_env_var_fails(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/main.py": """
            import os
            token = os.environ.get("DEMO_TOKEN")
        """})
        findings = check_env(repo.root, policy=EMPTY)
        self.assertEqual(subjects(findings, "env-undocumented"), ["DEMO_TOKEN"])
        self.assertEqual(findings[0].tool, "demo")
        self.assertIn("tools/demo/main.py:3", findings[0].location)

    def test_documented_env_var_passes(self) -> None:
        repo = Repo(self, manpage(environment="DEMO_TOKEN  API token"), {"tools/demo/main.py": """
            import os
            token = os.environ.get("DEMO_TOKEN")
        """})
        self.assertEqual(check_env(repo.root, policy=EMPTY), [])

    def test_name_outside_environment_section_does_not_document_it(self) -> None:
        repo = Repo(self, manpage(options="--token  overrides DEMO_TOKEN"), {"tools/demo/main.py": """
            import os
            token = os.getenv("DEMO_TOKEN")
        """})
        self.assertEqual(subjects(check_env(repo.root, policy=EMPTY), "env-undocumented"),
                         ["DEMO_TOKEN"])

    def test_documentation_match_is_whole_word(self) -> None:
        repo = Repo(self, manpage(environment="DEMO_TOKEN_FILE  path"), {"tools/demo/main.py": """
            import os
            token = os.getenv("DEMO_TOKEN")
        """})
        self.assertEqual(subjects(check_env(repo.root, policy=EMPTY), "env-undocumented"),
                         ["DEMO_TOKEN"])

    def test_allowlisted_env_var_passes(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/main.py": """
            import os
            home = os.environ["HOME"]
        """})
        policy = Policy(allowances=(EnvAllowance("HOME", "inherited from the login shell"),),
                        dynamic=(), flag_exemptions=(), excluded_paths=())
        self.assertEqual(check_env(repo.root, policy=policy), [])

    def test_allowance_scoped_to_other_tool_does_not_apply(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/main.py": """
            import os
            home = os.environ["HOME"]
        """})
        policy = Policy(allowances=(EnvAllowance("HOME", "reason", tools=("other",)),),
                        dynamic=(), flag_exemptions=(), excluded_paths=())
        self.assertEqual(subjects(check_env(repo.root, policy=policy), "env-undocumented"),
                         ["HOME"])

    def test_stale_allowance_fails(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/main.py": "print('no env')\n"})
        policy = Policy(allowances=(EnvAllowance("UNUSED_VAR", "reason"),),
                        dynamic=(), flag_exemptions=(), excluded_paths=())
        self.assertEqual(subjects(check_env(repo.root, policy=policy), "allowlist-stale"),
                         ["UNUSED_VAR"])

    def test_allowance_pointing_at_a_doc_needs_the_doc_to_name_it(self) -> None:
        repo = Repo(self, manpage(), {
            "tools/demo/main.py": "import os\nos.getenv('ST_VAR')\nos.getenv('ST_RUN_ID')\n",
            "README.md": "ST_VAR is the per-tool state directory.\n",
        })
        policy = Policy(allowances=(EnvAllowance("ST_VAR", "convention", doc="README.md"),
                                    EnvAllowance("ST_RUN_ID", "convention", doc="README.md")),
                        dynamic=(), flag_exemptions=(), excluded_paths=())
        self.assertEqual(subjects(check_env(repo.root, policy=policy), "allowlist-undocumented"),
                         ["ST_RUN_ID"])

    def test_writes_and_removals_are_not_reads(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/main.py": """
            import os
            os.environ["CHILD_ONLY"] = "1"
            del os.environ["SCRUBBED"]
            os.environ.pop("ALSO_SCRUBBED", None)
            env = {**os.environ, "PASSED_DOWN": "x"}
        """})
        self.assertEqual(check_env(repo.root, policy=EMPTY), [])

    def test_python_read_forms(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/main.py": """
            import os
            import os as _os
            from os import environ, getenv
            KEY = "CONST_NAME"
            a = os.environ["SUBSCRIPT"]
            b = _os.getenv("ALIASED")
            c = environ.get("FROM_IMPORT")
            d = getenv(KEY)
            e = "MEMBERSHIP" in os.environ
            f = os.environ.setdefault("SETDEFAULT", "1")
        """})
        names = sorted(r.name for r in env_reads(repo.root, "demo", EMPTY))
        self.assertEqual(names, ["ALIASED", "CONST_NAME", "FROM_IMPORT", "MEMBERSHIP",
                                 "SETDEFAULT", "SUBSCRIPT"])

    def test_unresolved_python_read_is_dynamic(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/main.py": """
            import os
            def knob(name):
                return os.environ.get(name)
        """})
        findings = check_env(repo.root, policy=EMPTY)
        self.assertEqual([(f.kind, f.subject) for f in findings], [("env-dynamic", "name")])

    def test_declared_dynamic_read_checks_its_names(self) -> None:
        repo = Repo(self, manpage(environment="DEMO_A  first knob"), {"tools/demo/main.py": """
            import os
            def knob(name):
                return os.environ.get(name)
        """})
        policy = Policy(allowances=(), flag_exemptions=(), excluded_paths=(), dynamic=(
            DynamicEnvRead("demo", "tools/demo/main.py", "name", ("DEMO_A", "DEMO_B"),
                           "knob() is called with DEMO_A and DEMO_B"),))
        self.assertEqual(subjects(check_env(repo.root, policy=policy), "env-undocumented"),
                         ["DEMO_B"])

    def test_stale_dynamic_declaration_fails(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/main.py": "print('static')\n"})
        policy = Policy(allowances=(), flag_exemptions=(), excluded_paths=(), dynamic=(
            DynamicEnvRead("demo", "tools/demo/main.py", "name", ("DEMO_A",), "reason"),))
        self.assertEqual(subjects(check_env(repo.root, policy=policy), "allowlist-stale"),
                         ["tools/demo/main.py: name"])

    def test_typescript_dynamic_declaration_only_covers_its_path_and_expression(self) -> None:
        repo = Repo(self, manpage(environment="DEMO_TOKEN  default token; config selects another name"), {
            "tools/demo/index.ts": """
                function token(cfg) {
                    const variable = cfg.tokenVar ?? "DEMO_TOKEN";
                    return process.env[variable];
                }
                const undeclared = process.env[other];
            """,
            "tools/demo/other.ts": "const undeclared = process.env[variable];\n",
        })
        policy = Policy(allowances=(), flag_exemptions=(), excluded_paths=(), dynamic=(
            DynamicEnvRead("demo", "tools/demo/index.ts", "variable", ("DEMO_TOKEN",),
                           "config selects a user-owned name; check the default"),))
        findings = check_env(repo.root, policy=policy)
        self.assertEqual([(f.kind, f.subject, f.location.split(":")[0]) for f in findings], [
            ("env-dynamic", "other", "tools/demo/index.ts"),
            ("env-dynamic", "variable", "tools/demo/other.ts"),
        ])
        (repo.root / "bin/demo").write_text(manpage())
        self.assertEqual(subjects(check_env(repo.root, policy=policy), "env-undocumented"),
                         ["DEMO_TOKEN"])

    def test_rust_reads(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/src/main.rs": """
            use std::env;
            const KEY_VAR: &str = "RUST_CONST";
            fn main() {
                let a = env::var("RUST_LITERAL");
                let b = std::env::var_os(KEY_VAR);
            }
            #[cfg(test)]
            mod tests {
                fn t() { std::env::var("TEST_ONLY").ok(); }
            }
        """, "tools/demo/src/cli.rs": """
            #[derive(Parser)]
            struct Cli {
                #[arg(long, env = "CLAP_ENV")]
                token: String,
            }
        """})
        names = sorted(r.name for r in env_reads(repo.root, "demo", EMPTY))
        self.assertEqual(names, ["CLAP_ENV", "RUST_CONST", "RUST_LITERAL"])

    def test_typescript_reads_and_writes(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/index.ts": """
            const a = process.env.TS_DOT;
            const b = process.env["TS_BRACKET"];
            const { TS_DESTRUCT, TS_RENAMED: renamed } = process.env;
            process.env.TS_WRITTEN = "1";
            delete process.env.TS_DELETED;
            if (process.env.TS_COMPARED === "1") {}
            const c = process.env[`DEMO_${kind}`];
            // process.env.IN_COMMENT
        """})
        reads = env_reads(repo.root, "demo", EMPTY)
        self.assertEqual(sorted(r.name for r in reads if r.name),
                         ["TS_BRACKET", "TS_COMPARED", "TS_DESTRUCT", "TS_DOT", "TS_RENAMED"])
        self.assertEqual([r.expr for r in reads if r.name is None], ["`DEMO_${kind}`"])

    def test_typescript_aliases_constants_and_line_numbers(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/lib.ts": """
            export const KNOB = "TS_CONST";

            // a comment

            export function f(o: { env?: NodeJS.ProcessEnv } = {}) {
              const env = o.env ?? process.env;
              if (env.TS_ALIASED) return env.TS_ALIASED;
              const copy = { ...process.env };
              copy.NOT_A_READ;
              return MARKERS.find((k) => env[k]) ?? process.env[KNOB];
            }
        """})
        reads = env_reads(repo.root, "demo", EMPTY)
        self.assertEqual(sorted((r.name, r.line) for r in reads if r.name),
                         [("TS_ALIASED", 8), ("TS_ALIASED", 8), ("TS_CONST", 11)])
        self.assertEqual([(r.expr, r.line) for r in reads if r.name is None], [("k", 11)])

    def test_shell_reads(self) -> None:
        launcher = manpage() + textwrap.dedent("""\
            OUT=${OUT_DIR:-out}
            LOCAL=1
            echo "$LOCAL $OUT"
            awk '{ print $NF }' file
            cat <<'EOF'
            $HEREDOC_LITERAL
            EOF
            # $COMMENTED
            echo "\\$ESCAPED"
            : "${SH_DEFAULTED:=x}"
            for ITEM in a b; do echo "$ITEM"; done
        """)
        repo = Repo(self, launcher, {})
        names = sorted(r.name for r in env_reads(repo.root, "demo", EMPTY))
        self.assertEqual(names, ["OUT_DIR", "SH_DEFAULTED"])

    def test_variables_bash_sets_itself_are_not_env_reads(self) -> None:
        launcher = manpage() + textwrap.dedent("""\
            here="$(dirname "${BASH_SOURCE[0]}")"
            echo "$LINENO $PWD $RANDOM $FUNCNAME $BASH_VERSION $DEMO_HOME"
        """)
        repo = Repo(self, launcher, {})
        names = sorted(r.name for r in env_reads(repo.root, "demo", EMPTY))
        self.assertEqual(names, ["DEMO_HOME"])

    def test_extension_manpage_documents_env_and_flags(self) -> None:
        ext_page = textwrap.dedent("""\
            // The ext's part of the manpage.
            export const MANPAGE = `SYNOPSIS
                demo ext run [--ext-flag]
            ENVIRONMENT
                EXT_TOKEN (the extension's key)
            `;
        """)
        repo = Repo(self, manpage(), {
            "tools/demo/ext/one/manpage.ts": ext_page,
            "tools/demo/ext/one/index.ts": "const t = process.env.EXT_TOKEN;\n",
            "tools/demo/main.py": """
                import argparse
                p = argparse.ArgumentParser()
                p.add_argument("--ext-flag", action="store_true")
            """,
        })
        self.assertEqual(check_env(repo.root, policy=EMPTY), [])
        self.assertEqual(check_flags(repo.root, policy=EMPTY), [])

    def test_extension_manpage_that_is_not_a_plain_literal_documents_nothing(self) -> None:
        repo = Repo(self, manpage(), {
            "tools/demo/ext/one/manpage.ts": "export const MANPAGE = `ENVIRONMENT\n    ${NAMES}\n`;\n",
            "tools/demo/ext/one/index.ts": "const t = process.env.EXT_TOKEN;\n",
        })
        findings = check_env(repo.root, policy=EMPTY)
        self.assertEqual(subjects(findings, "env-undocumented"), ["EXT_TOKEN"])

    def test_extension_manpage_naming_a_variable_with_a_dollar_still_documents(self) -> None:
        # A `$NAME` in prose is plain text in a template literal; only `${...}` interpolates.
        repo = Repo(self, manpage(), {
            "tools/demo/ext/one/manpage.ts":
                "export const MANPAGE = `DESCRIPTION\n    writes to $EXT_OUT\nENVIRONMENT\n    EXT_TOKEN (the key)\n`;\n",
            "tools/demo/ext/one/index.ts": "const t = process.env.EXT_TOKEN;\n",
        })
        self.assertEqual(check_env(repo.root, policy=EMPTY), [])

    def test_excluded_paths_and_test_files_are_not_scanned(self) -> None:
        repo = Repo(self, manpage(), {
            "tools/demo/tests/test_x.py": "import os\nos.getenv('IN_TESTS')\n",
            "tools/demo/test_self.py": "import os\nos.getenv('IN_SELF_TEST')\n",
            "tools/demo/node_modules/x/index.js": "process.env.IN_DEPS\n",
            "tools/demo/templates/t.sh": "echo $IN_TEMPLATE\n",
        })
        policy = Policy(allowances=(), dynamic=(), flag_exemptions=(),
                        excluded_paths=(("tools/demo/templates", "scaffolded, never run"),))
        self.assertEqual(env_reads(repo.root, "demo", policy), [])

    def test_missing_manpage_is_reported(self) -> None:
        repo = Repo(self, "#!/bin/sh\necho $NOPE\n", {})
        findings = check_env(repo.root, policy=EMPTY)
        self.assertEqual([f.kind for f in findings], ["no-manpage"])


class FlagCoverageTests(unittest.TestCase):
    def test_undocumented_flag_fails(self) -> None:
        repo = Repo(self, manpage(options="--quiet  less output"), {"tools/demo/main.py": """
            import argparse
            p = argparse.ArgumentParser()
            p.add_argument("--quiet", action="store_true")
            p.add_argument("-o", "--output-dir")
        """})
        findings = check_flags(repo.root, policy=EMPTY)
        self.assertEqual(subjects(findings, "flag-undocumented"), ["--output-dir"])
        self.assertIn("tools/demo/main.py:5", findings[0].location)

    def test_documented_flag_passes(self) -> None:
        repo = Repo(self, manpage(options="--quiet  less output\n-o, --output-dir DIR"),
                    {"tools/demo/main.py": """
            import argparse
            p = argparse.ArgumentParser()
            p.add_argument("--quiet", action="store_true")
            p.add_argument("-o", "--output-dir")
        """})
        self.assertEqual(check_flags(repo.root, policy=EMPTY), [])

    def test_flag_in_synopsis_or_commands_counts(self) -> None:
        repo = Repo(self, manpage(extra="COMMANDS\n    run --fast   go fast"),
                    {"tools/demo/main.py": """
            import argparse
            p = argparse.ArgumentParser()
            p.add_argument("--quiet")
            p.add_argument("--fast")
        """})
        self.assertEqual(check_flags(repo.root, policy=EMPTY), [])

    def test_flag_match_is_whole_token(self) -> None:
        repo = Repo(self, manpage(options="--output-dir DIR"), {"tools/demo/main.py": """
            import argparse
            p = argparse.ArgumentParser()
            p.add_argument("--quiet")
            p.add_argument("--output")
        """})
        self.assertEqual(subjects(check_flags(repo.root, policy=EMPTY), "flag-undocumented"),
                         ["--output"])

    def test_flag_in_description_only_does_not_count(self) -> None:
        repo = Repo(self, manpage(extra="DESCRIPTION\n    Pass --hidden to hide."),
                    {"tools/demo/main.py": """
            import argparse
            p = argparse.ArgumentParser()
            p.add_argument("--quiet")
            p.add_argument("--hidden")
        """})
        self.assertEqual(subjects(check_flags(repo.root, policy=EMPTY), "flag-undocumented"),
                         ["--hidden"])

    def test_short_only_flag_must_appear(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/main.py": """
            import argparse
            p = argparse.ArgumentParser()
            p.add_argument("--quiet")
            p.add_argument("-v", action="count")
        """})
        self.assertEqual(subjects(check_flags(repo.root, policy=EMPTY), "flag-undocumented"),
                         ["-v"])

    def test_clap_derive_flags(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/src/cli.rs": """
            #[derive(Parser)]
            struct Cli {
                #[arg(long, global = true)]
                plain: bool,
                #[arg(short = 'u', long = "check-updates")]
                check_updates: bool,
                #[arg(short = 'n', long, default_value_t = 1)]
                dry_run_count: usize,
                #[arg(short)]
                verbose: bool,
                #[arg(value_enum)]
                shell: Shell,
            }
        """})
        flags = sorted(f.flag for f in flag_defs(repo.root, "demo", EMPTY))
        self.assertEqual(flags, ["--check-updates", "--dry-run-count", "--plain", "-v"])

    def test_hand_rolled_match_arm_flags(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/src/main.rs": """
            fn main() {
                match a.as_str() {
                    "--xml" => xml = true,
                    "-q" | "--query" => q = next(),
                    "--pages" => { pages = next() }
                    other => eprintln!("unknown {other}; try --help"),
                }
                cmd.arg("-r").arg("-png");
            }
        """})
        flags = sorted(f.flag for f in flag_defs(repo.root, "demo", EMPTY))
        self.assertEqual(flags, ["--pages", "--query", "--xml"])

    def test_shell_case_arm_flags(self) -> None:
        launcher = manpage() + textwrap.dedent("""\
            case "${1:-}" in
              --list|"") list ;;
              -n|--dry-run) DRY=1 ;;
              -*) die ;;
            esac
        """)
        repo = Repo(self, launcher, {})
        flags = sorted(f.flag for f in flag_defs(repo.root, "demo", EMPTY))
        self.assertEqual(flags, ["--dry-run", "--list"])

    def test_python_flags_built_over_literal_loops_are_resolved(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/main.py": """
            import argparse
            p = argparse.ArgumentParser()
            p.add_argument("--quiet")
            for k in ("locale", "use-case"):
                p.add_argument("--" + k)
            for k in ["speed"]:
                p.add_argument(f"--{k}", type=float)
        """})
        flags = sorted((f.flag, f.line) for f in flag_defs(repo.root, "demo", EMPTY))
        self.assertEqual(flags, [("--locale", 6), ("--quiet", 4), ("--speed", 8), ("--use-case", 6)])

    def test_unresolvable_python_flag_is_a_finding(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/main.py": """
            import argparse
            p = argparse.ArgumentParser()
            p.add_argument("--quiet")
            for k in names():
                p.add_argument("--" + k)
            p.add_argument(PREFIX + "x")
        """})
        findings = check_flags(repo.root, policy=EMPTY)
        self.assertEqual(subjects(findings, "flag-dynamic"), ["'--' + k", "PREFIX + 'x'"])
        self.assertEqual(sorted(f.location for f in findings),
                         ["tools/demo/main.py:6", "tools/demo/main.py:7"])

    def test_exempted_file_is_not_flag_checked(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/deps.py": """
            import argparse
            p = argparse.ArgumentParser()
            p.add_argument("--upgrade")
        """})
        policy = Policy(allowances=(), dynamic=(), excluded_paths=(), flag_exemptions=(
            FlagExemption("tools/demo/deps.py", "installer with its own usage text"),))
        self.assertEqual(check_flags(repo.root, policy=policy), [])
        self.assertEqual(subjects(check_flags(repo.root, policy=EMPTY), "flag-undocumented"),
                         ["--upgrade"])

    def test_stale_flag_exemption_fails(self) -> None:
        repo = Repo(self, manpage(), {})
        policy = Policy(allowances=(), dynamic=(), excluded_paths=(), flag_exemptions=(
            FlagExemption("tools/demo/gone.py", "reason"),))
        self.assertEqual(subjects(check_flags(repo.root, policy=policy), "allowlist-stale"),
                         ["tools/demo/gone.py"])


class CliTests(unittest.TestCase):
    def run_main(self, argv: list[str]) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(argv, policy=EMPTY)
        return code, out.getvalue()

    def test_env_failure_exit_and_report(self) -> None:
        repo = Repo(self, manpage(), {"tools/demo/main.py": "import os\nos.getenv('DEMO_X')\n"})
        code, out = self.run_main(["env", "--root", str(repo.root)])
        self.assertEqual(code, 1)
        self.assertIn("demo: env-undocumented DEMO_X", out)

    def test_flags_pass_exit_zero(self) -> None:
        repo = Repo(self, manpage(), {})
        code, out = self.run_main(["flags", "--root", str(repo.root)])
        self.assertEqual(code, 0)
        self.assertIn("1 tool(s)", out)

    def test_unknown_tool_is_a_usage_error(self) -> None:
        repo = Repo(self, manpage(), {})
        code, _ = self.run_main(["env", "--root", str(repo.root), "nope"])
        self.assertEqual(code, 2)

    def test_named_tool_subset_skips_stale_check(self) -> None:
        repo = Repo(self, manpage(), {})
        policy = Policy(allowances=(EnvAllowance("UNUSED", "reason"),), dynamic=(),
                        flag_exemptions=(), excluded_paths=())
        self.assertEqual(check_env(repo.root, tools=["demo"], policy=policy), [])
        self.assertEqual(len(check_env(repo.root, policy=policy)), 1)


class ForeignSourceTests(unittest.TestCase):
    """A second launcher whose entry point lives in another tool's directory."""

    def _repo(self) -> Repo:
        repo = Repo(self, manpage(options="--quiet  less output"), {"tools/demo/main.py": """
            import argparse
            argparse.ArgumentParser().add_argument("--quiet")
        """, "tools/demo/other.py": ("#!/usr/bin/env python3\nimport argparse, os\n"
                                    "argparse.ArgumentParser().add_argument('--title')\n"
                                    "os.getenv('OTHER_TOKEN')\n")})
        other = manpage(options="--title  report title", environment="OTHER_TOKEN  token")
        (repo.root / "bin" / "other").write_text(other.replace("demo", "other"), encoding="utf-8")
        (repo.root / "bin" / "other").chmod(0o755)
        return repo

    POLICY = Policy(allowances=(), dynamic=(), flag_exemptions=(), excluded_paths=(), foreign_sources=(
        ForeignSource("other", "tools/demo/other.py", "bin/other execs it"),))

    def test_without_the_entry_the_owner_is_blamed(self) -> None:
        repo = self._repo()
        self.assertEqual(subjects(check_flags(repo.root, tools=["demo"], policy=EMPTY),
                                  "flag-undocumented"), ["--title"])
        self.assertEqual(subjects(check_env(repo.root, tools=["demo"], policy=EMPTY),
                                  "env-undocumented"), ["OTHER_TOKEN"])

    def test_the_file_is_checked_against_the_claiming_tool(self) -> None:
        repo = self._repo()
        self.assertEqual(check_flags(repo.root, policy=self.POLICY), [])
        self.assertEqual(check_env(repo.root, policy=self.POLICY), [])
        self.assertEqual([r.name for r in env_reads(repo.root, "other", self.POLICY)], ["OTHER_TOKEN"])
        self.assertEqual(env_reads(repo.root, "demo", self.POLICY), [])

    def test_claimed_file_still_has_to_be_documented_by_the_claimer(self) -> None:
        repo = self._repo()
        (repo.root / "bin" / "other").write_text(manpage().replace("demo", "other"), encoding="utf-8")
        self.assertEqual(subjects(check_flags(repo.root, tools=["other"], policy=self.POLICY),
                                  "flag-undocumented"), ["--title"])
        self.assertEqual(subjects(check_env(repo.root, tools=["other"], policy=self.POLICY),
                                  "env-undocumented"), ["OTHER_TOKEN"])

    def test_stale_entry_is_reported(self) -> None:
        repo = Repo(self, manpage(), {})
        policy = Policy(allowances=(), dynamic=(), flag_exemptions=(), excluded_paths=(), foreign_sources=(
            ForeignSource("gone", "tools/demo/gone.py", "removed"),))
        self.assertEqual(subjects(check_env(repo.root, policy=policy), "allowlist-stale"),
                         ["tools/demo/gone.py"])


class NoExecutionTests(unittest.TestCase):
    def test_checker_never_runs_the_tool(self) -> None:
        sentinel = "touch-if-run"
        launcher = manpage() + f'touch "$(dirname "$0")/{sentinel}"\n'
        repo = Repo(self, launcher, {})
        check_env(repo.root, policy=EMPTY)
        check_flags(repo.root, policy=EMPTY)
        self.assertFalse(os.path.exists(repo.root / "bin" / sentinel))


if __name__ == "__main__":
    unittest.main()
