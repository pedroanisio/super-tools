import os
import stat
import tempfile
import unittest
from pathlib import Path


class ApiSurfaceTests(unittest.TestCase):
    def make_repo(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "bin").mkdir()
        (root / "tools").mkdir()
        return root

    def write_tool(self, root: Path, name: str, body: str) -> Path:
        path = root / "bin" / name
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def test_discover_reads_manpages_without_executing_tools(self):
        root = self.make_repo()
        sentinel = root / "ran.txt"
        self.write_tool(
            root,
            "sample-tool",
            f"""#!/usr/bin/env sh
# MANPAGE >>>
# NAME
#     sample-tool — sample summary
# SYNOPSIS
#     sample-tool [--flag] ARG
# DESCRIPTION
#     Used by the API tests.
# KEYWORDS
#     sample testing api
# MANPAGE <<<
echo ran > {sentinel}
""",
        )

        from super_tools import discover_tools

        specs = discover_tools(root=root)

        self.assertEqual([spec.name for spec in specs], ["sample-tool"])
        self.assertEqual(specs[0].summary, "sample summary")
        self.assertEqual(specs[0].keywords, ("sample", "testing", "api"))
        self.assertFalse(sentinel.exists())

    def test_discover_ignores_non_executable_files_in_bin(self):
        root = self.make_repo()
        (root / "bin" / "README.txt").write_text("not a tool", encoding="utf-8")

        from super_tools import discover_tools

        self.assertEqual(discover_tools(root=root), [])

    def test_get_tool_runs_launcher_with_env_and_collects_artifacts(self):
        root = self.make_repo()
        self.write_tool(
            root,
            "echo-tool",
            """#!/usr/bin/env sh
# MANPAGE >>>
# NAME
#     echo-tool — echo through the API
# SYNOPSIS
#     echo-tool [--loud] ARG
# KEYWORDS
#     echo api
# MANPAGE <<<
set -eu
out="$ST_VAR/out/echo-tool/$ST_RUN_ID"
mkdir -p "$out"
printf 'payload=%s\\n' "$*" > "$out/result.txt"
printf 'diagnostic\\n' >&2
printf '%s\\n' "$out/result.txt"
""",
        )

        from super_tools import get_tool

        st_var = root / "var"
        result = get_tool("echo-tool", root=root).run(
            "hello",
            options={"loud": True, "skip_empty": False, "name": "Alice"},
            st_var=st_var,
            run_id="run-123",
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.run_id, "run-123")
        self.assertIn("--loud", result.argv)
        self.assertNotIn("--skip-empty", result.argv)
        self.assertIn("--name", result.argv)
        self.assertIn("Alice", result.argv)
        self.assertEqual(result.stderr, "diagnostic\n")
        self.assertEqual(len(result.artifacts), 1)
        self.assertEqual(result.artifacts[0].role, "stdout-path")
        self.assertEqual(result.artifacts[0].path.name, "result.txt")
        self.assertIn("payload=--loud --name Alice hello", result.artifacts[0].path.read_text())

    def test_run_loads_repo_env_file_when_enabled(self):
        root = self.make_repo()
        (root / ".env").write_text(
            """
# Comments and blank lines are ignored.
export API_TOKEN=from-dotenv
QUOTED="value with spaces"
SINGLE='single quoted'
EMPTY=
""",
            encoding="utf-8",
        )
        self.write_tool(
            root,
            "env-tool",
            """#!/usr/bin/env sh
# MANPAGE >>>
# NAME
#     env-tool — print selected environment
# SYNOPSIS
#     env-tool
# MANPAGE <<<
set -eu
printf '%s|%s|%s|%s\\n' "$API_TOKEN" "$QUOTED" "$SINGLE" "${EMPTY-set}"
""",
        )

        from super_tools import get_tool

        result = get_tool("env-tool", root=root).run(env_file=True)

        self.assertTrue(result.ok)
        self.assertEqual(result.stdout.strip(), "from-dotenv|value with spaces|single quoted|")

    def test_explicit_env_overrides_env_file_values(self):
        root = self.make_repo()
        custom_env = root / "custom.env"
        custom_env.write_text("API_TOKEN=from-file\n", encoding="utf-8")
        self.write_tool(
            root,
            "env-tool",
            """#!/usr/bin/env sh
# MANPAGE >>>
# NAME
#     env-tool — print selected environment
# SYNOPSIS
#     env-tool
# MANPAGE <<<
set -eu
printf '%s\\n' "$API_TOKEN"
""",
        )

        from super_tools import get_tool

        result = get_tool("env-tool", root=root).run(
            env_file=custom_env,
            env={"API_TOKEN": "from-explicit-env"},
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.stdout.strip(), "from-explicit-env")

    def test_failed_tool_returns_structured_error_without_raising(self):
        root = self.make_repo()
        self.write_tool(
            root,
            "fail-tool",
            """#!/usr/bin/env sh
# MANPAGE >>>
# NAME
#     fail-tool — fail predictably
# SYNOPSIS
#     fail-tool
# MANPAGE <<<
printf 'boom\\n' >&2
exit 7
""",
        )

        from super_tools import get_tool

        result = get_tool("fail-tool", root=root).run(run_id="fail-run")

        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 7)
        self.assertEqual(result.error["kind"], "process-exit")
        self.assertEqual(result.error["message"], "boom")

    def test_check_true_raises_tool_execution_error(self):
        root = self.make_repo()
        self.write_tool(
            root,
            "fail-tool",
            """#!/usr/bin/env sh
# MANPAGE >>>
# NAME
#     fail-tool — fail predictably
# SYNOPSIS
#     fail-tool
# MANPAGE <<<
exit 3
""",
        )

        from super_tools import ToolExecutionError, get_tool

        with self.assertRaises(ToolExecutionError) as ctx:
            get_tool("fail-tool", root=root).run(check=True, run_id="fail-run")

        self.assertEqual(ctx.exception.result.exit_code, 3)

    def test_run_tool_convenience_uses_repository_default_root(self):
        root = self.make_repo()
        self.write_tool(
            root,
            "pwd-tool",
            """#!/usr/bin/env sh
# MANPAGE >>>
# NAME
#     pwd-tool — print cwd
# SYNOPSIS
#     pwd-tool
# MANPAGE <<<
pwd
""",
        )

        from super_tools import run_tool

        result = run_tool("pwd-tool", root=root)

        self.assertTrue(result.ok)
        self.assertEqual(Path(result.stdout.strip()), root)


if __name__ == "__main__":
    unittest.main()
