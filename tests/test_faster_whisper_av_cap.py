"""Every declaration or install command that pulls in faster-whisper caps PyAV below 19.

faster-whisper 1.2.1 opens audio with ``av.open(..., metadata_errors="ignore")``
and declares only ``av>=11``. PyAV 19.0.0 removed the ``metadata_errors``
argument, so with it every transcription that hands faster-whisper a path or a
file fails with a TypeError before the model runs. faster-whisper does not cap
av itself, so every place in this repo that installs it has to.

The places are discovered, not listed: requirement lines in
``tools/*/requirements*.txt``, the dependency lists and extras of
``tools/*/pyproject.toml``, and every ``pip install`` command written into a
tracked file under ``tools/``, ``bin/`` or ``docs/`` or the root README (comments,
docs, the hint a tool prints when faster-whisper is missing). A tool that
starts depending on faster-whisper is checked without editing this file.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
import unittest
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement

if sys.version_info >= (3, 11):
    import tomllib
else:  # requirements-dev.txt installs tomli below 3.11
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]

FIRST_BROKEN_AV = "19.0.0"
KNOWN_GOOD_AV = ("11.0.0", "13.1.0", "18.1.0")

# The tools that install faster-whisper today. Discovery must find at least
# these, so a broken scan cannot pass by finding nothing.
KNOWN_WHISPER_TOOLS = {"karaoke-subs", "transcribe", "tts-dialogue", "video-analyze"}

# A pip install command up to the end of the line or of the string/code span it
# is written in. A backslash also ends it: in source it starts an escape such as
# "\n", and in a shell script it continues the line, which is not followed.
PIP_INSTALL_RE = re.compile(r"pip install\s+([^\"`\n\\]*)")
SCANNED_SUFFIXES = {".md", ".py", ".sh", ".toml", ".txt", ""}


class AvCapError(AssertionError):
    """A set of requirements installs faster-whisper without excluding av 19."""


def parse_requirement(word: str) -> Requirement | None:
    """A PEP 508 requirement, or None for flags, paths and other non-requirements."""
    if not word or word.startswith("-"):
        return None
    try:
        return Requirement(word)
    except InvalidRequirement:
        return None


def check_av_capped(requirements: list[Requirement], where: str) -> None:
    """Raise AvCapError unless the set caps av below 19 while admitting 11..18."""
    names = {r.name.lower(): r for r in requirements}
    if "faster-whisper" not in names:
        return
    av = names.get("av")
    if av is None:
        raise AvCapError(f"{where}: installs faster-whisper with no cap on av")
    if av.specifier.contains(FIRST_BROKEN_AV):
        raise AvCapError(
            f"{where}: av{av.specifier} admits {FIRST_BROKEN_AV}, which faster-whisper "
            "cannot open audio with"
        )
    for good in KNOWN_GOOD_AV:
        if not av.specifier.contains(good):
            raise AvCapError(f"{where}: av{av.specifier} excludes {good}")


def installs_whisper(requirements: list[Requirement]) -> bool:
    return any(r.name.lower() == "faster-whisper" for r in requirements)


def requirement_lines(text: str) -> list[Requirement]:
    """A requirements file's own requirement lines (installed together by ``-r``)."""
    reqs = []
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        req = parse_requirement(line)
        if req is not None:
            reqs.append(req)
    return reqs


def pyproject_sets(path: Path) -> list[list[Requirement]]:
    """The core dependencies, and each extra together with them."""
    with path.open("rb") as fh:
        project = tomllib.load(fh).get("project", {})
    core = [Requirement(r) for r in project.get("dependencies", [])]
    sets = [core]
    for reqs in project.get("optional-dependencies", {}).values():
        sets.append(core + [Requirement(r) for r in reqs])
    return sets


def pip_install_sets(text: str) -> list[list[Requirement]]:
    """The requirements named by each ``pip install`` command in the text."""
    sets = []
    for match in PIP_INSTALL_RE.finditer(text):
        try:
            words = shlex.split(match.group(1), comments=True)
        except ValueError:  # an unbalanced quote: not a command line
            continue
        reqs = [r for r in map(parse_requirement, words) if r is not None]
        sets.append(reqs)
    return sets


def tracked_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", "tools", "bin", "docs", "README.md"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout.decode("utf-8")
    return [ROOT / p for p in out.split("\0") if p]


def whisper_declarations() -> dict[str, list[list[Requirement]]]:
    """Every requirement set that installs faster-whisper, keyed by where it is."""
    found: dict[str, list[list[Requirement]]] = {}
    for path in tracked_files():
        if path.suffix not in SCANNED_SUFFIXES or not path.is_file():
            continue
        rel = path.relative_to(ROOT).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        sets: list[list[Requirement]] = []
        parts = path.relative_to(ROOT).parts
        if parts[0] == "tools" and len(parts) == 3:
            if path.name.startswith("requirements") and path.suffix == ".txt":
                sets.append(requirement_lines(text))
            if path.name == "pyproject.toml":
                sets += pyproject_sets(path)
        sets += pip_install_sets(text)
        whisper_sets = [s for s in sets if installs_whisper(s)]
        if whisper_sets:
            found[rel] = whisper_sets
    return found


def tool_of(rel: str) -> str:
    parts = rel.split("/")
    return parts[1] if parts[0] in ("tools", "bin") and len(parts) > 1 else rel


class FasterWhisperAvCapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.found = whisper_declarations()

    def test_discovery_finds_every_tool_known_to_install_faster_whisper(self):
        tools = {tool_of(rel) for rel in self.found}
        self.assertTrue(KNOWN_WHISPER_TOOLS <= tools, f"discovered only {sorted(tools)}")

    def test_each_tool_requirements_file_is_discovered(self):
        for tool in ("karaoke-subs", "transcribe", "video-analyze"):
            with self.subTest(tool=tool):
                self.assertIn(f"tools/{tool}/requirements.txt", self.found)

    def test_every_declaration_that_installs_faster_whisper_caps_av(self):
        for rel, sets in sorted(self.found.items()):
            for i, reqs in enumerate(sets):
                with self.subTest(where=rel, set=i):
                    check_av_capped(reqs, f"{rel} [{i}]")


class CheckerFailurePathTests(unittest.TestCase):
    """The checks above can fail: inputs shaped like the uncapped declarations."""

    def reqs(self, *specs: str) -> list[Requirement]:
        return [Requirement(s) for s in specs]

    def test_rejects_faster_whisper_with_no_av(self):
        with self.assertRaisesRegex(AvCapError, "no cap on av"):
            check_av_capped(self.reqs("faster-whisper"), "old")

    def test_rejects_an_av_range_that_admits_19(self):
        with self.assertRaisesRegex(AvCapError, r"admits 19\.0\.0"):
            check_av_capped(self.reqs("faster-whisper", "av>=11"), "old")

    def test_rejects_a_cap_that_excludes_working_versions(self):
        with self.assertRaisesRegex(AvCapError, r"excludes 11\.0\.0"):
            check_av_capped(self.reqs("faster-whisper", "av>=12,<19"), "old")

    def test_accepts_the_cap_and_ignores_sets_without_faster_whisper(self):
        check_av_capped(self.reqs("faster-whisper", "av>=11,<19"), "new")
        check_av_capped(self.reqs("numpy"), "unrelated")

    def test_requirements_file_lines_are_parsed_past_comments_and_flags(self):
        reqs = requirement_lines("# header\n-r base.txt\nfaster-whisper  # ASR\nnumpy\n")
        self.assertEqual([r.name for r in reqs], ["faster-whisper", "numpy"])
        with self.assertRaisesRegex(AvCapError, "no cap on av"):
            check_av_capped(reqs, "file")

    def test_a_string_escape_ends_the_install_command(self):
        # In source, "\n" after the command is an escape, not part of a requirement.
        text = """self.assertEqual(err, "Install with:\\n  pip install faster-whisper 'av>=11,<19'\\n")\n"""
        self.assertEqual([[str(r) for r in s] for s in pip_install_sets(text)],
                         [["faster-whisper", "av<19,>=11"]])

    def test_pip_install_commands_in_prose_and_code_are_parsed(self):
        text = (
            "Install with `uv pip install --python .venv/bin/python faster-whisper`.\n"
            'print("Missing dependency. Install with:\\n  pip install faster-whisper", file=sys.stderr)\n'
            "#   uv pip install 'faster-whisper>=1.0' 'av>=11,<19'\n"
            "pip install 'ttsdialogue[f5]'  # + F5-TTS + faster-whisper\n"
        )
        sets = pip_install_sets(text)
        self.assertEqual(
            [[str(r) for r in s] for s in sets],
            [
                ["faster-whisper"],
                ["faster-whisper"],
                ["faster-whisper>=1.0", "av<19,>=11"],
                ["ttsdialogue[f5]"],  # the trailing comment names no package
            ],
        )
        with self.assertRaises(AvCapError):
            check_av_capped(sets[0], "prose")
        with self.assertRaises(AvCapError):
            check_av_capped(sets[1], "hint")
        check_av_capped(sets[2], "capped")


if __name__ == "__main__":
    unittest.main()
