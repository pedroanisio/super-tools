"""setup.sh puts bin/ on PATH and gives the repo the .venv the gate runs in.

Each test runs a copy of setup.sh in a throwaway root with a throwaway HOME. The
copy's requirements-dev.txt names a locally built wheel, so the install step is
exercised for real without a network.
"""

import base64
import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SETUP = REPO / "setup.sh"
SH = shutil.which("sh") or "/bin/sh"
MARKER = "# >>> super-tools PATH >>>"


def _record_line(name: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return f"{name},sha256={digest},{len(data)}"


def build_probe_wheel(dest: Path) -> Path:
    """A minimal pure-Python wheel providing the module `st_setup_probe`."""
    files = {
        "st_setup_probe.py": b"VALUE = 'installed by setup.sh'\n",
        "st_setup_probe-0.1.dist-info/METADATA": (
            b"Metadata-Version: 2.1\nName: st-setup-probe\nVersion: 0.1\n"
        ),
        "st_setup_probe-0.1.dist-info/WHEEL": (
            b"Wheel-Version: 1.0\nGenerator: test_setup_sh\nRoot-Is-Purelib: true\n"
            b"Tag: py3-none-any\n"
        ),
    }
    record = "\n".join(
        [_record_line(n, d) for n, d in files.items()] + ["st_setup_probe-0.1.dist-info/RECORD,,"]
    ) + "\n"
    files["st_setup_probe-0.1.dist-info/RECORD"] = record.encode()
    wheel = dest / "st_setup_probe-0.1-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return wheel


def tool_dir(dest: Path, names: list[str]) -> Path:
    """A PATH directory holding only the named host commands."""
    dest.mkdir()
    for name in names:
        found = shutil.which(name)
        if found is None:
            raise AssertionError(f"host command not found: {name}")
        (dest / name).symlink_to(found)
    return dest


class SetupShTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "super-tools"
        (self.root / "bin").mkdir(parents=True)
        shutil.copy2(SETUP, self.root / "setup.sh")
        wheel = build_probe_wheel(self.tmp)
        (self.root / "requirements-dev.txt").write_text(
            f"# test dependencies\n{wheel}\n", encoding="utf-8"
        )
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.venv_python = self.root / ".venv" / "bin" / "python"

    def run_setup(self, shell: str = "/bin/bash", path: str | None = None, args: tuple[str, ...] = ()):
        env = {
            "HOME": str(self.home),
            "SHELL": shell,
            "PATH": path if path is not None else os.environ.get("PATH", ""),
            "LANG": "C.UTF-8",
            "UV_OFFLINE": "1",
            "UV_PYTHON_DOWNLOADS": "never",
            "UV_CACHE_DIR": str(self.tmp / "uv-cache"),
            "PIP_NO_INDEX": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        }
        return subprocess.run(
            [SH, str(self.root / "setup.sh"), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )

    def test_path_only_needs_no_python_and_creates_no_venv(self):
        path = tool_dir(self.tmp / "path-only", ["dirname", "grep"])
        proc = self.run_setup(path=str(path), args=("--path-only",))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(MARKER, (self.home / ".bashrc").read_text())
        self.assertFalse((self.root / ".venv").exists())
        second = self.run_setup(path=str(path), args=("--path-only",))
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual((self.home / ".bashrc").read_text().count(MARKER), 1)

    def test_unknown_option_refuses_before_changing_rc(self):
        proc = self.run_setup(args=("--unknown",))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("usage:", proc.stderr)
        self.assertFalse((self.home / ".bashrc").exists())

    def assert_probe_installed(self) -> None:
        out = subprocess.run(
            [str(self.venv_python), "-c", "import st_setup_probe; print(st_setup_probe.VALUE)"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "installed by setup.sh")

    def test_bash_gets_bashrc_a_venv_and_the_test_deps(self):
        proc = self.run_setup("/bin/bash")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rc = (self.home / ".bashrc").read_text(encoding="utf-8")
        self.assertIn(f'export PATH="{self.root}/bin:$PATH"  {MARKER}', rc)
        self.assertFalse((self.home / ".zshrc").exists())
        self.assertTrue(os.access(self.venv_python, os.X_OK))
        self.assert_probe_installed()

    def test_any_other_shell_gets_zshrc(self):
        proc = self.run_setup("/usr/bin/zsh")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual((self.home / ".zshrc").read_text(encoding="utf-8").count(MARKER), 1)
        self.assertFalse((self.home / ".bashrc").exists())

    def test_a_second_run_changes_nothing(self):
        first = self.run_setup()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        rc_before = (self.home / ".bashrc").read_text(encoding="utf-8")
        sentinel = self.root / ".venv" / "kept-by-rerun"
        sentinel.write_text("x", encoding="utf-8")
        second = self.run_setup()
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual((self.home / ".bashrc").read_text(encoding="utf-8"), rc_before)
        self.assertTrue(sentinel.exists(), "the existing .venv was recreated")
        self.assertIn("Already set up", second.stdout)
        self.assert_probe_installed()

    def test_without_uv_it_falls_back_to_python3_venv_and_pip(self):
        path = tool_dir(self.tmp / "no-uv", ["dirname", "grep", "python3"])
        proc = self.run_setup(path=str(path))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assert_probe_installed()

    def venv_version(self) -> tuple[int, ...]:
        out = subprocess.run(
            [str(self.venv_python), "-c", "import sys; print(*sys.version_info[:3])"],
            capture_output=True,
            text=True,
            check=True,
        )
        return tuple(int(x) for x in out.stdout.split())

    def assert_version_warning_matches_the_venv(self, proc) -> None:
        # Tool tests match argparse's "invalid choice" wording: unquoted choices from 3.12.8 on in 3.12 only.
        fits = (3, 12, 8) <= self.venv_version() < (3, 13)
        self.assertEqual("needs Python 3.12 (3.12.8 or later)" in proc.stderr, not fits, proc.stderr)

    def test_it_warns_when_the_venv_python_is_not_a_3_12_8_or_later_3_12(self):
        proc = self.run_setup()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assert_version_warning_matches_the_venv(proc)

    def test_the_python3_fallback_venv_gets_the_same_version_warning(self):
        path = tool_dir(self.tmp / "no-uv-version", ["dirname", "grep", "python3"])
        proc = self.run_setup(path=str(path))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assert_version_warning_matches_the_venv(proc)

    def test_without_uv_or_python3_it_fails_and_says_why(self):
        path = tool_dir(self.tmp / "bare", ["dirname", "grep"])
        proc = self.run_setup(path=str(path))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("uv or python3", proc.stderr)
        self.assertFalse(self.venv_python.exists())


if __name__ == "__main__":
    unittest.main()
