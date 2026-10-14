"""Tests for make-video's filtergraph construction.

make-video burns subtitles in with ffmpeg's ``ass`` filter, and the subtitle path
is written into a ``-filter_complex`` graph. ffmpeg parses that graph twice: the
filtergraph parser splits it on ``[],;`` (level 2), then the filter's option
parser splits each filter's arguments on ``:`` (level 1). Both levels treat
``\\`` and ``'`` as escapes and trim unescaped leading and trailing whitespace.
A path with any of those characters has to be escaped for level 1, and the result
escaped again for level 2, or ffmpeg opens a different file or rejects the graph.

The reference parser below is a port of libavutil's ``av_get_token`` and the
option split in libavfilter; the real-ffmpeg tests run when ffmpeg with libass is
on PATH.
"""

import importlib.util
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOL_MAIN = REPO / "tools" / "make-video" / "main.py"

WHITESPACES = " \n\t\r"

# Directory names that each break an unescaped graph in a different way.
NASTY = [
    "it's [a], b; c: d",
    "back\\slash",
    "eq=sign",
    " leading and trailing ",
    "tab\there",
    "''quoted''",
    "\\'",
    "plain",
]


def load_tool_module():
    spec = importlib.util.spec_from_file_location("make_video_main", TOOL_MAIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def av_get_token(buf: str, term: str) -> tuple[str, str]:
    """libavutil/avstring.c av_get_token: (token, rest of buf starting at the terminator)."""
    p = 0
    while p < len(buf) and buf[p] in WHITESPACES:
        p += 1
    out: list[str] = []
    end = 0
    while p < len(buf) and buf[p] not in term:
        c = buf[p]
        p += 1
        if c == "\\" and p < len(buf):
            out.append(buf[p])
            p += 1
            end = len(out)
        elif c == "'":
            while p < len(buf) and buf[p] != "'":
                out.append(buf[p])
                p += 1
            if p < len(buf):
                p += 1
                end = len(out)
        else:
            out.append(c)
    while len(out) > end and out[-1] in WHITESPACES:
        out.pop()
    return "".join(out), buf[p:]


def parse_single_filter(graph: str) -> tuple[str, str, str]:
    """Parse ``NAME=ARGS`` the way avfilter_graph_parse2 does: (name, args, rest)."""
    name, rest = av_get_token(graph, "=,;[")
    if not rest.startswith("="):
        return name, "", rest
    args, rest = av_get_token(rest[1:], "[],;")
    return name, args, rest


def parse_option(args: str, key: str) -> tuple[str, str]:
    """libavfilter's explicit ``key=value`` option split: (value, rest)."""
    assert args.startswith(key + "="), f"expected explicit {key}=, got {args!r}"
    return av_get_token(args[len(key) + 1:], ":")


def ffmpeg_with_libass() -> bool:
    if shutil.which("ffmpeg") is None:
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    return any(line.split()[1:2] == ["ass"] for line in out.splitlines())


class TestFfmpegEscape(unittest.TestCase):
    def setUp(self):
        self.mv = load_tool_module()

    def test_escapes_the_special_characters_and_the_two_escapes(self):
        self.assertEqual(self.mv.ffmpeg_escape("a:b", ":"), "a\\:b")
        self.assertEqual(self.mv.ffmpeg_escape("it's", ":"), "it\\'s")
        self.assertEqual(self.mv.ffmpeg_escape("a\\b", ":"), "a\\\\b")
        self.assertEqual(self.mv.ffmpeg_escape("[x],y;z", "[],;"), "\\[x\\]\\,y\\;z")

    def test_escapes_whitespace_only_at_the_ends(self):
        self.assertEqual(self.mv.ffmpeg_escape(" a b ", ":"), "\\ a b\\ ")
        self.assertEqual(self.mv.ffmpeg_escape("\ta\n", ":"), "\\\ta\\\n")

    def test_leaves_ordinary_text_alone(self):
        self.assertEqual(self.mv.ffmpeg_escape("/srv/out/talk.ass", ":"), "/srv/out/talk.ass")
        self.assertEqual(self.mv.ffmpeg_escape("", ":"), "")

    def test_filter_arg_escapes_level_one_then_level_two(self):
        # ':' is level-1 special: "\:" after level 1, whose '\' level 2 escapes again.
        self.assertEqual(self.mv.filter_arg("a:b"), "a\\\\:b")
        # ',' is level-2 special only.
        self.assertEqual(self.mv.filter_arg("a,b"), "a\\,b")
        # "'" is an escape at both levels: "\'" after level 1, then "\\\'".
        self.assertEqual(self.mv.filter_arg("'"), "\\\\\\'")


class TestSubtitlesFilterRoundTrip(unittest.TestCase):
    """What ffmpeg's two parsers recover from the graph is the path that was put in."""

    def setUp(self):
        self.mv = load_tool_module()

    def test_every_nasty_path_survives_both_parse_levels(self):
        for name in NASTY + ["new\nline", "a" * 300, ":,;[]'\\= \t"]:
            path = Path("/data") / name / "subs.ass"
            with self.subTest(path=str(path)):
                filt = self.mv.subtitles_filter(path)
                fname, args, rest = parse_single_filter(filt + "[v]")
                self.assertEqual(fname, "ass")
                self.assertEqual(rest, "[v]")
                value, after = parse_option(args, "filename")
                self.assertEqual(value, str(path))
                self.assertEqual(after, "")

    def test_the_graph_carries_the_path_for_every_visual(self):
        path = Path("/data") / NASTY[0] / "subs.ass"
        for visual in ("solid", "waveform", "spectrum", "bars"):
            with self.subTest(visual=visual):
                graph = self.mv.render_graph(visual, 640, 360, "0x101820", path)
                self.assertTrue(graph.endswith("[v]"), graph)
                tail = graph[graph.rindex("ass=") :]
                _, args, rest = parse_single_filter(tail)
                self.assertEqual(rest, "[v]")
                self.assertEqual(parse_option(args, "filename")[0], str(path))

    def test_the_unescaped_form_is_what_this_guards_against(self):
        # The reference parser is not vacuous: a raw path is split at its first special character.
        path = Path("/data") / NASTY[0] / "subs.ass"
        _, args, rest = parse_single_filter(f"ass=filename={path}[v]")
        self.assertNotEqual(parse_option(args, "filename")[0], str(path))
        self.assertNotEqual(rest, "[v]")


@unittest.skipUnless(ffmpeg_with_libass(), "needs ffmpeg built with libass on PATH")
class TestRealFfmpeg(unittest.TestCase):
    """ffmpeg itself opens the subtitle file through the graph make-video builds."""

    ASS = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 64\nPlayResY: 64\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    def setUp(self):
        self.mv = load_tool_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_graph(self, visual: str, ass: Path) -> subprocess.CompletedProcess:
        graph = self.mv.render_graph(visual, 64, 64, "0x101820", ass)
        # Input 0 is what main() gives the graph: a color source for solid, the audio otherwise.
        source = "color=c=black:s=64x64:r=5:d=0.4" if visual == "solid" else "sine=f=440:d=0.4"
        return subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", source, "-filter_complex", graph,
             "-map", "[v]", "-frames:v", "1", "-f", "null", "-"],
            capture_output=True, text=True,
        )

    def test_ffmpeg_opens_subtitles_at_nasty_paths(self):
        for name in NASTY:
            d = Path(self.tmp.name) / name
            d.mkdir()
            ass = d / "subs.ass"
            ass.write_text(self.ASS, encoding="utf-8")
            for visual in ("solid", "waveform"):
                with self.subTest(dir=name, visual=visual):
                    r = self.run_graph(visual, ass)
                    self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_missing_subtitle_file_fails(self):
        # The control can fail: libass not finding the file makes ffmpeg exit non-zero.
        r = self.run_graph("solid", Path(self.tmp.name) / NASTY[0] / "absent.ass")
        self.assertNotEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
