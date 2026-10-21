"""Reserve exit status 2 for usage errors in every rendered tool manpage."""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ST_MAN = ROOT / "bin" / "st-man"
KNOWN_VIOLATIONS = {"govern": "ST-46", "video-rea": "ST-45"}


def exit_status_entries(manpage: str) -> dict[int, str]:
    """Read status descriptions, including wrapped and inline entries."""
    entries: dict[int, str] = {}
    in_section = False
    active_code = None
    description_indent = 0
    entry = re.compile(r"(?<![\w.-])(\d+|other|non-zero)[ \t]+")
    separated_entry = re.compile(r"[;·][ \t]*(?=(?:\d+|other|non-zero)[ \t]+)")
    for line in manpage.splitlines():
        heading = line.strip()
        if heading == "EXIT STATUS":
            in_section = True
            continue
        if in_section and re.fullmatch(r"[A-Z][A-Z ]+", heading):
            break
        if not in_section:
            continue
        if not heading:
            active_code = None
            continue
        indent = len(line) - len(line.lstrip())
        separator = separated_entry.search(line, indent)
        if not entry.match(line, indent) and separator:
            # An inline layout wrapped onto this line: the text before the first separated code
            # continues the open entry, and the rest of the line holds new entries.
            head = line[indent:separator.start()].strip()
            if active_code is not None and head:
                entries[active_code] += " " + head
            line = " " * separator.end() + line[separator.end():]
            indent = separator.end()
        if entry.match(line, indent):
            matches = list(entry.finditer(line, indent))
            for i, match in enumerate(matches):
                end = matches[i + 1].start() if i + 1 < len(matches) else len(line)
                description = line[match.end():end].strip()
                if i + 1 < len(matches):
                    description = description.rstrip(" ;·")
                active_code = int(match[1]) if match[1].isdigit() else None
                description_indent = match.end()
                if active_code is not None:
                    entries[active_code] = " ".join(description.split())
        elif active_code is not None:
            if indent < description_indent:
                active_code = None
            else:
                entries[active_code] += " " + heading
    return entries


def documents_usage_error(manpage: str) -> bool:
    """Require status 2 to describe only a usage error."""
    description = exit_status_entries(manpage).get(2, "")
    while re.search(r"\([^()]*\)", description):
        description = re.sub(r"\([^()]*\)", "", description)
    description = " ".join(description.split()).removesuffix(".").lower()
    if any(separator in description for separator in (",", ";", "/", " or ", " and ")):
        return False
    return bool(re.search(
        r"\busage\b|\b(?:bad|invalid)\s+(?:arguments?|options?)\b",
        description,
        re.IGNORECASE,
    ))


class ExitStatusParserTest(unittest.TestCase):
    def test_compliant_section(self) -> None:
        page = "NAME\n    demo\nEXIT STATUS\n    0 ok\n    2 usage error\nKEYWORDS\n    demo"
        self.assertEqual(exit_status_entries(page), {0: "ok", 2: "usage error"})
        self.assertTrue(documents_usage_error(page))

    def test_section_without_two(self) -> None:
        page = "EXIT STATUS\n    0 ok\n    1 usage error\nOPTIONS\n    2 invalid arguments"
        self.assertNotIn(2, exit_status_entries(page))
        self.assertFalse(documents_usage_error(page))

    def test_two_has_tool_specific_meaning(self) -> None:
        page = "EXIT STATUS\n    1 usage error\n    2 no usable input\n    3 invalid arguments"
        self.assertEqual(exit_status_entries(page)[2], "no usable input")
        self.assertFalse(documents_usage_error(page))

    def test_one_line_section(self) -> None:
        page = "EXIT STATUS\n    0 ok; 1 error; 2 invalid arguments; 130 interrupted"
        self.assertEqual(exit_status_entries(page)[2], "invalid arguments")
        self.assertTrue(documents_usage_error(page))

    def test_wrapped_description_and_alternative_wording(self) -> None:
        for description in ("invalid\n      arguments", "bad option", "invalid options", "bad argument"):
            with self.subTest(description=description):
                self.assertTrue(documents_usage_error(f"EXIT STATUS\n    2 {description}"))

    def test_missing_section_and_other_codes_are_rejected(self) -> None:
        self.assertFalse(documents_usage_error("NAME\n    2 usage error"))
        self.assertFalse(documents_usage_error("EXIT STATUS\n    12 usage error\n    20 bad option"))

    def test_jira_cli_inline_entry_wrapped_onto_next_line(self) -> None:
        page = (
            "EXIT STATUS\n"
            "    0 success or preview; 1 Jira API, network or validation error (JSON on stderr); 2 invalid\n"
            "    arguments; 130 interrupted.\n"
        )
        self.assertEqual(exit_status_entries(page)[2], "invalid arguments")
        self.assertEqual(exit_status_entries(page)[130], "interrupted.")
        self.assertTrue(documents_usage_error(page))

    def test_govern_line_starting_with_separator_holds_entries(self) -> None:
        page = (
            "EXIT STATUS\n"
            "    0 ok · 1 a failed check (install-skill --check, a lane status or desk could not read)\n"
            "    · 2 usage or state error · 3 a Codex reply failed verification · 124 wait timed out\n"
        )
        entries = exit_status_entries(page)
        self.assertEqual(entries[2], "usage or state error")
        self.assertEqual(entries[3], "a Codex reply failed verification")
        self.assertEqual(entries[124], "wait timed out")
        self.assertFalse(documents_usage_error(page))

    def test_karaoke_subs_inline_entries_end_before_prose(self) -> None:
        page = (
            "EXIT STATUS\n"
            "    0  wrote ass      1  audio not found / missing dependency      2  bad usage\n"
            "    Progress and the written path go to stderr; nothing is printed on stdout.\n"
        )
        self.assertEqual(exit_status_entries(page), {
            0: "wrote ass", 1: "audio not found / missing dependency", 2: "bad usage",
        })
        self.assertTrue(documents_usage_error(page))

    def test_make_video_other_entry_ends_numeric_description(self) -> None:
        page = (
            "EXIT STATUS\n"
            "    0  wrote video      1  ffmpeg/inputs missing      2  bad usage\n"
            "    other  ffmpeg error code\n"
        )
        self.assertEqual(exit_status_entries(page), {
            0: "wrote video", 1: "ffmpeg/inputs missing", 2: "bad usage",
        })
        self.assertTrue(documents_usage_error(page))

    def test_media_dl_non_zero_entry_ends_numeric_description(self) -> None:
        page = (
            "EXIT STATUS\n"
            "    0         all downloads ok\n"
            "    1         in-process run: the yt_dlp module cannot be imported, or ffmpeg\n"
            "              is not on PATH\n"
            "    2         bad usage (argparse: unknown option, missing URL, bad value)\n"
            "    non-zero  otherwise, yt-dlp's (or the container's) code when a download\n"
            "              failed\n"
        )
        self.assertEqual(exit_status_entries(page), {
            0: "all downloads ok",
            1: "in-process run: the yt_dlp module cannot be imported, or ffmpeg is not on PATH",
            2: "bad usage (argparse: unknown option, missing URL, bad value)",
        })
        self.assertTrue(documents_usage_error(page))

    def test_blank_line_ends_description(self) -> None:
        page = "EXIT STATUS\n    2 usage error\n\n      or runtime error\n    130 interrupted"
        self.assertEqual(exit_status_entries(page), {2: "usage error", 130: "interrupted"})

    def test_less_indented_line_ends_description(self) -> None:
        page = "EXIT STATUS\n    2 usage error\n    or runtime error\n      and more prose"
        self.assertEqual(exit_status_entries(page), {2: "usage error"})

    def test_usage_only_descriptions_are_accepted(self) -> None:
        for description in (
            "bad usage", "invalid arguments", "on bad usage",
            "usage error (bad option, missing argument, invalid value)",
            "usage error (bad option, missing argument, invalid value).",
        ):
            with self.subTest(description=description):
                self.assertTrue(documents_usage_error(f"EXIT STATUS\n    2 {description}"))

    def test_mixed_descriptions_are_rejected(self) -> None:
        for description in (
            "usage or state error", "bad usage, or yt-dlp unavailable",
            "nothing could be extracted, or bad usage", "usage; runtime error",
            "usage/runtime error", "usage and runtime error", "usage, runtime error",
            "USAGE OR STATE ERROR", "usage error (bad option) or state error.",
        ):
            with self.subTest(description=description):
                self.assertFalse(documents_usage_error(f"EXIT STATUS\n    2 {description}"))

    def test_inline_non_numeric_labels_end_description(self) -> None:
        for label in ("other", "non-zero"):
            with self.subTest(label=label):
                page = f"EXIT STATUS\n    2 bad usage; {label} runtime error; 130 interrupted"
                self.assertEqual(exit_status_entries(page), {2: "bad usage", 130: "interrupted"})


class ExitStatusConventionTest(unittest.TestCase):
    def test_every_tool_documents_two_as_usage_error(self) -> None:
        listing = subprocess.run([str(ST_MAN), "--list"], capture_output=True, text=True, check=True)
        tools = [line.split()[0] for line in listing.stdout.splitlines() if line.strip()]
        self.assertTrue(tools, "st-man --list reported no tools")
        self.assertFalse(
            KNOWN_VIOLATIONS.keys() - set(tools),
            "KNOWN_VIOLATIONS contains tools absent from st-man --list",
        )
        failures = []
        for tool in tools:
            page = subprocess.run([str(ST_MAN), tool], capture_output=True, text=True)
            self.assertEqual(page.returncode, 0, f"{tool}: {page.stderr}")
            complies = documents_usage_error(page.stdout)
            if tool in KNOWN_VIOLATIONS:
                with self.subTest(tool=tool):
                    self.assertFalse(
                        complies,
                        f"{tool} now complies: remove it from KNOWN_VIOLATIONS "
                        f"({KNOWN_VIOLATIONS[tool]})",
                    )
            elif not complies:
                description = exit_status_entries(page.stdout).get(2, "")
                failures.append(f"{tool}: {description!r}")
        self.assertFalse(
            failures,
            "Tools missing EXIT STATUS 2 as a usage error: " + ", ".join(failures),
        )

    def test_st_man_unknown_option_exits_two(self) -> None:
        result = subprocess.run([str(ST_MAN), "--not-a-real-option"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("unknown option", result.stderr)


if __name__ == "__main__":
    unittest.main()
