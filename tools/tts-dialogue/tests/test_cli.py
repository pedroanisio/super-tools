from __future__ import annotations

from pathlib import Path

import pytest

from conftest import FakeEngine, requires_ffmpeg, write_wav
from ttsdialogue import register_engine
from ttsdialogue.cli import build_parser, main


@pytest.fixture(autouse=True)
def _register_fake():
    register_engine("fake", lambda device="auto", **_: FakeEngine(device))


class TestStandaloneModes:
    def test_dsl_help(self, capsys: pytest.CaptureFixture):
        assert main(["--dsl-help"]) == 0
        assert "SCRIPT DSL REFERENCE" in capsys.readouterr().out

    def test_version(self, capsys: pytest.CaptureFixture):
        with pytest.raises(SystemExit) as ei:
            main(["--version"])
        assert ei.value.code == 0
        assert "tts-dialogue" in capsys.readouterr().out

    def test_list_styles(self, capsys: pytest.CaptureFixture):
        assert main(["--list-styles"]) == 0
        out = capsys.readouterr().out
        assert "excited" in out and "whisper" in out

    def test_list_styles_with_user_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ):
        styles = tmp_path / "styles.json"
        styles.write_text('{"boom": {"gain": 6.0}}')
        assert main(["--list-styles", "--styles", str(styles)]) == 0
        assert "boom" in capsys.readouterr().out

    def test_bad_styles_file_exit2(self, tmp_path: Path):
        styles = tmp_path / "styles.json"
        styles.write_text('{"boom": {"volume": 6.0}}')
        assert main(["--list-styles", "--styles", str(styles)]) == 2

    @requires_ffmpeg
    def test_preview_styles(self, tmp_path: Path, capsys: pytest.CaptureFixture):
        src = write_wav(tmp_path / "v.wav", 0.3)
        outdir = tmp_path / "prev"
        assert main(["--preview-styles", str(src), str(outdir)]) == 0
        assert (outdir / "excited.wav").is_file()


class TestUsageErrors:
    def test_missing_script_exit2(self):
        assert main([]) == 2

    def test_absent_script_exit1(self, tmp_path: Path):
        assert main([str(tmp_path / "nope.txt")]) == 1

    def test_bad_voice_arg_exit2(self, dialogue_file: Path):
        assert main([str(dialogue_file), "-v", "hostAndrew"]) == 2

    def test_bad_output_ext_exit2(self, dialogue_file: Path, tmp_path: Path):
        code = main([str(dialogue_file), "-e", "fake", "-o", str(tmp_path / "out.aiff")])
        assert code == 2

    def test_strict_warnings_exit3(self, tmp_path: Path):
        script = tmp_path / "warny.txt"
        script.write_text("[a]: hello {bogus}x{/bogus}.\n")
        assert main([str(script), "--strict", "--dry-run"]) == 3


class TestDryRun:
    def test_plan_printed(self, dialogue_file: Path, capsys: pytest.CaptureFixture):
        assert main([str(dialogue_file), "--dry-run"]) == 0
        captured = capsys.readouterr()
        assert "[host]" in captured.out
        assert "-- pause 0.40s" in captured.out
        assert "3 turns" in captured.err

    def test_plan_shows_sound_sources(self, tmp_path: Path, capsys: pytest.CaptureFixture):
        script = tmp_path / "s.txt"
        script.write_text("[a]: (laugh) hi (breath) ok.\n")
        assert main([str(script), "--dry-run"]) == 0
        out = capsys.readouterr().out
        assert "(laugh:voiced)" in out and "(breath:noise)" in out


@requires_ffmpeg
class TestFullCliRender:
    def test_render_with_captions(
        self, dialogue_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture
    ):
        out = tmp_path / "ep.wav"
        cap = tmp_path / "ep.srt"
        code = main(
            [
                str(dialogue_file),
                "-e",
                "fake",
                "-o",
                str(out),
                "--captions",
                str(cap),
                "--no-normalize",
                "--seed",
                "7",
            ]
        )
        assert code == 0
        assert out.is_file() and cap.is_file()
        assert "wrote:" in capsys.readouterr().err

    def test_default_output_next_to_script(self, tmp_path: Path):
        script = tmp_path / "mini.txt"
        script.write_text("[a]: tiny script here.\n")
        assert main([str(script), "-e", "fake", "--no-normalize"]) == 0
        assert (tmp_path / "mini.mp3").is_file()

    def test_quiet_flag(self, dialogue_file: Path, tmp_path: Path):
        code = main(
            [
                str(dialogue_file),
                "-e",
                "fake",
                "-o",
                str(tmp_path / "q.wav"),
                "--no-normalize",
                "-q",
            ]
        )
        assert code == 0


class TestParser:
    def test_all_v0_flags_still_exist(self):
        parser = build_parser()
        argv = [
            "script.txt",
            "--input-format",
            "dialogue",
            "-o",
            "out.mp3",
            "-e",
            "xtts",
            "--f5-ckpt",
            "m.pt",
            "--f5-vocab",
            "v.txt",
            "--f5-arch",
            "F5TTS_Base",
            "--ref-language",
            "pt",
            "-v",
            "host=Andrew",
            "-l",
            "en",
            "-d",
            "cpu",
            "--gap",
            "0.4",
            "--same-gap",
            "0.2",
            "--micro-gap",
            "0.1",
            "--sound-gap",
            "0.1",
            "--no-declick",
            "--speed",
            "1.1",
            "--sfx-dir",
            "sfx",
            "--nonverbal",
            "auto",
            "--no-sfx-norm",
            "--captions",
            "c.srt",
            "--seed",
            "1",
            "--retries",
            "3",
            "--cache-dir",
            "cache",
            "--no-normalize",
            "--no-clean",
            "--no-acronyms",
            "--strict",
            "--dry-run",
        ]
        args = parser.parse_args(argv)
        assert args.engine == "xtts" and args.retries == 3


class TestChatterboxFlags:
    def test_defaults(self):
        a = build_parser().parse_args(["x.txt"])
        assert (a.chatterbox_model, a.chatterbox_allow_dummy_watermark) == ("auto", False)

    def test_flags_reach_the_options(self):
        from ttsdialogue.cli import _build_options

        a = build_parser().parse_args(["x.txt", "--chatterbox-model", "pt-br", "--chatterbox-allow-dummy-watermark"])
        o = _build_options(a)
        assert (o.chatterbox_model, o.chatterbox_allow_dummy_watermark) == ("pt-br", True)

    def test_unknown_model_is_a_usage_error(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["x.txt", "--chatterbox-model", "v2"])
