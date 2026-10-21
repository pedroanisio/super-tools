#!/usr/bin/env python3
"""Offline self-tests; run from this folder with ../../.venv/bin/python.

Only external executables are faked. Their complete argv and deterministic
artifacts are checked; no media software, GPU, network or Python deps needed.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
HERE = Path(__file__).absolute().parent
ROOT = HERE.parent.parent
spec = importlib.util.spec_from_file_location("upscale_video_under_test", HERE / "main.py")
M = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = M
spec.loader.exec_module(M)

FAKE = r'''
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps([name, *args]) + "\n")
cfg = json.loads(os.environ.get("FAKE_CONFIG", "{}"))
if name == "ffprobe":
    print(cfg.get("probe", '{"streams":[{"codec_type":"video","width":1280,"height":720,"r_frame_rate":"30000/1001"},{"codec_type":"audio"}]}'))
    print(cfg.get("probe_error", ""), file=sys.stderr)
    sys.exit(cfg.get("probe_rc", 0))
if name == "nvidia-smi":
    sys.exit(cfg.get("gpu_rc", 1))
if name == "ffmpeg" and args == ["-hide_banner", "-encoders"]:
    print(cfg.get("encoders", " V..... h264_nvenc NVIDIA\n V..... libx264 software"))
    sys.exit(0)
phase = "upscale" if name == "realesrgan-ncnn-vulkan" else ("extract" if args[-1].endswith("%08d.png") else "mux")
if cfg.get("fail") == phase:
    sys.exit(17)
if phase == "upscale":
    dest = Path(args[args.index("-o") + 1]) / "00000001.png"
else:
    dest = Path(args[-1].replace("%08d", "00000001"))
dest.write_bytes(b"fake-frame" if phase != "mux" else b"fake-video")
'''

X264 = ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p"]
NVENC = ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "18", "-pix_fmt", "yuv420p"]


class UpscaleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="test-upscale-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.src = self.base / "clip with spaces.mp4"
        self.src.write_bytes(b"source-video")
        self.out = self.base / "nested" / "result.mp4"
        self.log = self.base / "commands.jsonl"
        self.config = {}
        env = {
            "PATH": str(self.bin), "ST_VAR": str(self.base / "var"),
            "ST_ROOT": str(self.base), "ST_RUN_ID": "isolated-test",
            "HOME": str(self.base), "TMPDIR": str(self.base),
            "PYTHONDONTWRITEBYTECODE": "1", "NO_COLOR": "1",
            "FAKE_LOG": str(self.log), "FAKE_CONFIG": "{}",
        }
        self.env = self.enterContext(patch.dict(os.environ, env, clear=True))
        # Relocate the vendor lookup, never consult a real installed AI backend.
        self.enterContext(patch.object(M, "VENDOR", self.base / "vendor"))
        for name in ("ffmpeg", "ffprobe", "nvidia-smi", "realesrgan-ncnn-vulkan"):
            self.fake(self.bin / name)

    def fake(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!" + sys.executable + "\n" + FAKE)
        path.chmod(0o755)
        return path

    def configure(self, **kwargs):
        self.config.update(kwargs)
        os.environ["FAKE_CONFIG"] = json.dumps(self.config)

    def commands(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def clear_commands(self):
        self.log.unlink(missing_ok=True)

    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["upscale-video", *map(str, args)]), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                rc = M.main()
            except SystemExit as exc:
                rc = exc.code
        self.assertEqual(stdout.getvalue(), "")
        return rc, stderr.getvalue()

    def probe_command(self):
        return ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(self.src)]

    def test_time_formats_and_window_placement(self):
        for value in ("0", "12.5", "01:30", "1:02:03.25"):
            self.assertTrue(M.valid_time(value), value)
        for value in ("", "-1", "1h", "1:234", "1.2:3", "1:2:3:4", " 12", "12."):
            self.assertFalse(M.valid_time(value), value)
        self.assertEqual(M.window_args(None, None), ([], []))
        self.assertEqual(M.window_args("90", "5"), (["-ss", "90"], ["-t", "5"]))
        self.assertEqual(M.window_args(None, "5"), ([], ["-t", "5"]))
        self.assertEqual(M.scale_filter(1600), "scale=-2:1600:flags=lanczos")

    def test_probe_exact_command_audio_and_fps(self):
        self.assertEqual(M.probe(self.src), M.Probe(1280, 720, "30000/1001", True))
        self.assertEqual(self.commands(), [self.probe_command()])
        for fields, fps in (({}, "30/1"), ({"avg_frame_rate": "24/1"}, "24/1"), ({"r_frame_rate": "0/0"}, "30/1"), ({"r_frame_rate": "0/1"}, "30/1")):
            with self.subTest(fields=fields):
                self.configure(probe=json.dumps({"streams": [{"codec_type": "video", "width": 640, "height": 360, **fields}]}))
                self.assertEqual(M.probe(self.src), M.Probe(640, 360, fps, False))

    def test_probe_failures(self):
        for config, error in (({"probe_rc": 9, "probe_error": " bad media "}, "bad media"), ({"probe_rc": 9, "probe_error": ""}, "ffprobe failed"), ({"probe_rc": 0, "probe": "{}"}, "no video stream found")):
            self.configure(**config)
            with self.assertRaisesRegex(RuntimeError, "^" + error + "$"):
                M.probe(self.src)
            rc, stderr = self.invoke(self.src)
            self.assertEqual((rc, stderr), (1, f"upscale-video: could not probe {self.src}: {error}\n"))
        malformed = (
            ("[]", "unexpected ffprobe output: no stream list"),
            ('{"streams": {}}', "unexpected ffprobe output: no stream list"),
            ('{"streams": ["video"]}', "unexpected ffprobe output: no stream list"),
            ('{"streams": [{"codec_type": "video", "height": 720}]}', "video stream has no valid width (got: None)"),
            ('{"streams": [{"codec_type": "video", "width": "abc", "height": 720}]}', "video stream has no valid width (got: 'abc')"),
            ('{"streams": [{"codec_type": "video", "width": 1280, "height": 0}]}', "video stream has no valid height (got: 0)"),
            ('{"streams": [{"codec_type": "video", "width": true, "height": 720}]}', "video stream has no valid width (got: True)"),
            ('{"streams": [{"codec_type": "video", "width": 1280, "height": 720, "r_frame_rate": 30}]}', "video stream has no valid frame rate (got: 30)"),
            ('{"streams": [{"codec_type": "video", "width": 1280, "height": 720, "r_frame_rate": "fast"}]}', "video stream has no valid frame rate (got: 'fast')"),
        )
        for probe, error in malformed:
            with self.subTest(probe=probe):
                self.configure(probe=probe, probe_rc=0)
                self.clear_commands()
                with self.assertRaisesRegex(M.ProbeError, "^" + re.escape(error) + "$"):
                    M.probe(self.src)
                rc, stderr = self.invoke(self.src)
                self.assertEqual((rc, stderr), (1, f"upscale-video: could not probe {self.src}: {error}\n"))
                self.assertEqual(self.commands(), [self.probe_command()] * 2)
        self.configure(probe="not json", probe_rc=0)
        with self.assertRaises(json.JSONDecodeError):
            M.probe(self.src)
        rc, stderr = self.invoke(self.src)
        self.assertEqual((rc, stderr), (1, f"upscale-video: could not probe {self.src}: Expecting value: line 1 column 1 (char 0)\n"))

    def test_encoders_and_auto_detection(self):
        self.assertEqual(M.video_encoder_args("x264", 18), X264)
        self.assertEqual(M.video_encoder_args("nvenc", 18), NVENC)
        self.assertEqual(M.video_encoder_args("x265", 20), ["-c:v", "libx265", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p"])
        self.assertEqual(M.video_encoder_args("auto", 18), X264)
        self.assertEqual(self.commands(), [["nvidia-smi"]])
        self.clear_commands()
        self.configure(gpu_rc=0)
        self.assertEqual(M.video_encoder_args("auto", 18), NVENC)
        self.assertEqual(self.commands(), [["nvidia-smi"], ["ffmpeg", "-hide_banner", "-encoders"]])
        self.configure(encoders=" V..... h264_nvenc_extra not-an-exact-match\n h264_nvenc wrong-column\n\n")
        self.assertEqual(M.video_encoder_args("auto", 18), X264)
        (self.bin / "nvidia-smi").unlink()
        self.assertFalse(M.has_nvidia())
        (self.bin / "nvidia-smi").write_text("invalid executable")
        (self.bin / "nvidia-smi").chmod(0o755)
        self.assertFalse(M.has_nvidia())
        (self.bin / "ffmpeg").unlink()
        self.assertFalse(M.ffmpeg_has_encoder("h264_nvenc"))

    def test_resolver_env_vendor_path_and_models(self):
        path_bin = self.bin / "realesrgan-ncnn-vulkan"
        self.assertEqual(M.resolve_realesrgan(), (path_bin, None))
        vendor_bin = self.fake(M.VENDOR / path_bin.name)
        models = M.VENDOR / "models"
        models.mkdir()
        self.assertEqual(M.resolve_realesrgan(), (vendor_bin, models))
        env_bin = self.fake(self.base / "override" / path_bin.name)
        os.environ["REALESRGAN_BIN"] = str(env_bin)
        self.assertEqual(M.resolve_realesrgan(), (env_bin, None))
        env_bin.chmod(0o644)
        self.assertEqual(M.resolve_realesrgan(), (vendor_bin, models))
        vendor_bin.unlink()
        path_bin.unlink()
        self.assertEqual(M.resolve_realesrgan(), (None, None))

    def test_missing_dependencies(self):
        for name in ("ffmpeg", "ffprobe"):
            path = self.bin / name
            saved = path.read_text()
            path.unlink()
            rc, stderr = self.invoke(self.src)
            self.assertEqual((rc, stderr), (1, f"upscale-video: {name} not found on PATH. Install it (e.g. `sudo apt install ffmpeg`).\n"))
            self.assertEqual(self.commands(), [])
            path.write_text(saved)
            path.chmod(0o755)

    def test_input_window_height_and_8k_validation(self):
        cases = [
            ([self.base / "absent"], f"input not found: {self.base / 'absent'}"),
            ([self.base], f"input not found: {self.base}"),
            ([self.src, "--start", "bad"], "--start 'bad' is not a valid time (use SS[.ms], MM:SS, or HH:MM:SS)."),
            ([self.src, "--duration", "-1"], "--duration '-1' is not a valid time (use SS[.ms], MM:SS, or HH:MM:SS)."),
            ([self.src, "--height", "721"], "target height must be even (got 721)."),
            ([self.src, "--scale", "8k"], "8K (≥4320p) is huge and slow; re-run with --force to confirm."),
            ([self.src, "--height", "4320"], "8K (≥4320p) is huge and slow; re-run with --force to confirm."),
        ]
        for args, message in cases:
            with self.subTest(args=args):
                self.assertEqual(self.invoke(*args), (1, f"upscale-video: {message}\n"))
                self.assertEqual(self.commands(), [])

    def test_argparse_rejects_missing_unknown_and_invalid_options(self):
        for args, message in (([], "the following arguments are required: input"), ([self.src, "--bogus"], "unrecognized arguments: --bogus"), ([self.src, "--mode", "wrong"], "argument --mode: invalid choice: 'wrong' (choose from fast, ai)"), ([self.src, "--height", "abc"], "argument --height: invalid int value: 'abc'"), ([self.src, "--height", "0"], "argument --height: must be a positive integer (got: 0)"), ([self.src, "--height", "-720"], "argument --height: must be a positive integer (got: -720)"), ([self.src, "--crf", "-1"], "argument --crf: must be an integer from 0 to 51 (got: -1)"), ([self.src, "--crf", "52"], "argument --crf: must be an integer from 0 to 51 (got: 52)"), ([self.src, "--crf", "x"], "argument --crf: invalid int value: 'x'")):
            rc, stderr = self.invoke(*args)
            self.assertEqual(rc, 2)
            self.assertTrue(stderr.endswith(f"upscale-video: error: {message}\n"), stderr)
            self.assertEqual(self.commands(), [])
            self.assertFalse(self.out.parent.exists())
            self.assertFalse(self.src.with_suffix(".4k.mp4").exists())

    def test_output_cannot_equal_input(self):
        self.assertEqual(self.invoke(self.src, "-o", self.src), (1, "upscale-video: output path equals input path; choose a different -o.\n"))
        self.assertEqual(self.src.read_bytes(), b"source-video")
        self.assertEqual(self.commands(), [self.probe_command()])

    def test_fast_default_output_commands_and_logs(self):
        out = self.src.with_suffix(".4k.mp4")
        cmd = ["ffmpeg", "-hide_banner", "-y", "-i", str(self.src), "-vf", "scale=-2:2160:flags=lanczos", *X264, "-c:a", "copy", "-movflags", "+faststart", str(out)]
        rc, stderr = self.invoke(self.src)
        self.assertEqual(rc, 0)
        self.assertEqual(self.commands(), [self.probe_command(), ["nvidia-smi"], cmd])
        self.assertEqual(stderr, f"upscale-video: 1280x720 → target 2160p  mode=fast  encoder=auto  out={out}\nupscale-video: $ {' '.join(cmd)}\nupscale-video: done → {out}\n")
        self.assertEqual(out.read_bytes(), b"fake-video")
        self.assertEqual(self.src.read_bytes(), b"source-video")

    def test_fast_window_custom_output_encoder_quality_and_height_override(self):
        rc, stderr = self.invoke(self.src, "-o", self.out, "--height", "1600", "--scale", "8k", "--encoder", "x265", "--crf", "20", "--start", "00:01:30", "--duration", "10")
        self.assertEqual(rc, 0)
        self.assertEqual(self.commands(), [self.probe_command(), ["ffmpeg", "-hide_banner", "-y", "-ss", "00:01:30", "-i", str(self.src), "-t", "10", "-vf", "scale=-2:1600:flags=lanczos", "-c:v", "libx265", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(self.out)]])
        self.assertIn("window=[start=00:01:30 dur=10]", stderr)
        self.assertEqual(self.out.read_bytes(), b"fake-video")

    def test_presets_force_and_exact_height_output_names(self):
        for args, height, tag in ((["--scale", "1080"], 1080, "1080"), (["--scale", "1440"], 1440, "1440"), (["--scale", "8k", "--force"], 4320, "8k"), (["--height", "4320", "--force"], 4320, "4320p"), (["--height", "1600"], 1600, "1600p")):
            with self.subTest(args=args):
                self.clear_commands()
                self.assertEqual(self.invoke(self.src, *args, "--encoder", "x264")[0], 0)
                cmd = self.commands()[-1]
                self.assertEqual(cmd[cmd.index("-vf") + 1], f"scale=-2:{height}:flags=lanczos")
                self.assertEqual(cmd[-1], str(self.src.with_suffix(f".{tag}.mp4")))

    def test_fast_dry_run_downscale_and_duration_only(self):
        rc, stderr = self.invoke(self.src, "--height", "720", "--duration", "5", "--dry-run", "-o", self.out, "--encoder", "x264")
        self.assertEqual(rc, 0)
        self.assertEqual(self.commands(), [self.probe_command()])
        self.assertFalse(self.out.exists())
        self.assertTrue(self.out.parent.is_dir())
        self.assertIn("note: target 720p is not larger than the source 720p — this will down/re-scale, not upscale.\n", stderr)
        self.assertIn("window=[start=0 dur=5]", stderr)
        self.assertIn(f"-i {self.src} -t 5 -vf scale=-2:720:flags=lanczos", stderr)
        self.assertNotIn("done →", stderr)

    def test_fast_subprocess_failure_returns_three(self):
        self.configure(fail="mux")
        rc, stderr = self.invoke(self.src, "-o", self.out, "--encoder", "x264")
        self.assertEqual(rc, 3)
        self.assertFalse(self.out.exists())
        self.assertNotIn("done →", stderr)
        self.assertEqual(len(self.commands()), 2)

    def ai_expected(self, work, audio=True, model="realesrgan-x4plus", models=None, start=None, duration=None):
        pre = ["-ss", start] if start else []
        post = ["-t", duration] if duration else []
        sr = ["realesrgan-ncnn-vulkan", "-i", str(work / "in"), "-o", str(work / "out"), "-n", model, "-s", "4", "-f", "png"]
        if models:
            sr += ["-m", str(models)]
        audio_input = [*pre, *post, "-i", str(self.src)] if audio else []
        return [
            ["ffmpeg", "-hide_banner", "-y", *pre, "-i", str(self.src), *post, str(work / "in" / "%08d.png")],
            sr,
            ["ffmpeg", "-hide_banner", "-y", "-framerate", "30000/1001", "-i", str(work / "out" / "%08d.png"), *audio_input, "-vf", "scale=-2:2160:flags=lanczos", "-map", "0:v:0", *(["-map", "1:a:0"] if audio else []), *X264, *(["-c:a", "aac", "-b:a", "192k"] if audio else ["-an"]), "-movflags", "+faststart", str(self.out)],
        ]

    def ai_work(self, stderr):
        line = next(line for line in stderr.splitlines() if line.startswith("upscale-video: scratch frame dir: "))
        work = Path(line.removeprefix("upscale-video: scratch frame dir: "))
        self.assertEqual(work.parent, self.base / "var" / "tmp" / "upscale-video")
        return work

    def test_ai_audio_window_models_and_cleanup(self):
        models = self.bin / "models"
        models.mkdir()
        rc, stderr = self.invoke(self.src, "--mode", "ai", "-o", self.out, "--encoder", "x264", "--start", "90", "--duration", "5")
        self.assertEqual(rc, 0)
        work = self.ai_work(stderr)
        self.assertEqual(self.commands(), [self.probe_command(), *self.ai_expected(work, models=models, start="90", duration="5")])
        self.assertFalse(work.exists())
        self.assertEqual(self.out.read_bytes(), b"fake-video")
        self.assertTrue(stderr.endswith(f"upscale-video: done → {self.out}\n"))

    def test_ai_no_audio_models_keep_frames(self):
        self.configure(probe=json.dumps({"streams": [{"codec_type": "video", "width": 1280, "height": 720, "r_frame_rate": "30000/1001"}]}))
        for model in ("realesr-animevideov3", "realesrgan-x4plus-anime"):
            self.clear_commands()
            rc, stderr = self.invoke(self.src, "--mode", "ai", "--model", model, "--keep-frames", "-o", self.out, "--encoder", "x264")
            self.assertEqual(rc, 0)
            work = self.ai_work(stderr)
            self.assertEqual(self.commands(), [self.probe_command(), *self.ai_expected(work, audio=False, model=model)])
            self.assertEqual((work / "in" / "00000001.png").read_bytes(), b"fake-frame")
            self.assertEqual((work / "out" / "00000001.png").read_bytes(), b"fake-frame")
            self.assertIn(f"upscale-video: kept frames in {work}\n", stderr)

    def test_ai_each_stage_failure_stops_and_cleans(self):
        for index, phase in enumerate(("extract", "upscale", "mux"), 1):
            with self.subTest(phase=phase):
                self.configure(fail=phase)
                self.clear_commands()
                rc, stderr = self.invoke(self.src, "--mode", "ai", "-o", self.out, "--encoder", "x264")
                work = self.ai_work(stderr)
                self.assertEqual(rc, 3)
                self.assertEqual(self.commands(), [self.probe_command(), *self.ai_expected(work)[:index]])
                self.assertFalse(work.exists())
                self.assertFalse(self.out.exists())
                self.assertNotIn("done →", stderr)

    def test_ai_dry_run_prints_commands_without_running_stages(self):
        rc, stderr = self.invoke(self.src, "--mode", "ai", "--dry-run", "-o", self.out, "--encoder", "x264")
        self.assertEqual(rc, 0)
        work = self.ai_work(stderr)
        self.assertEqual(self.commands(), [self.probe_command()])
        for cmd in self.ai_expected(work):
            # The log uses the resolved absolute AI executable, argv records basename.
            if cmd[0] == "realesrgan-ncnn-vulkan":
                cmd[0] = str(self.bin / cmd[0])
            self.assertIn(f"upscale-video: $ {' '.join(cmd)}\n", stderr)
        self.assertEqual(list((work / "in").iterdir()), [])
        self.assertEqual(list((work / "out").iterdir()), [])
        self.assertFalse(self.out.exists())
        self.assertNotIn("done →", stderr)
        self.assertNotIn("kept frames", stderr)

    def test_ai_missing_binary_guidance(self):
        (self.bin / "realesrgan-ncnn-vulkan").unlink()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = M.run_ai(self.src, self.out, 2160, "realesrgan-x4plus", 4, X264, M.Probe(1280, 720, "30/1", True), False, False, None, None)
        self.assertEqual(rc, 1)
        self.assertEqual(stderr.getvalue(), "upscale-video: mode 'ai' needs the realesrgan-ncnn-vulkan binary, which is not installed.\n" + f"  Install it automatically:  python3 {M.DEPS_SCRIPT} --ai\n" + "  (downloads the Real-ESRGAN ncnn-vulkan build into this tool's vendor/ dir; a Vulkan-capable GPU driver is needed to run it).\n" + "  Or use --mode fast for an ffmpeg-only (interpolated) upscale.\n")
        self.assertEqual(self.commands(), [])

    def test_scratch_root_without_st_var(self):
        os.environ.pop("ST_VAR")
        # tempfile caches its root; relocate that OS boundary for this branch.
        with patch.object(tempfile, "tempdir", str(self.base)):
            self.assertEqual(M.scratch_root(), self.base)

    def test_launcher_help_and_error_exit(self):
        # Only shell utilities needed by the real launcher and st-man are exposed.
        for name in ("sh", "dirname", "grep", "awk"):
            system = shutil.which(name, path=os.defpath)
            self.assertIsNotNone(system, name)
            (self.bin / name).symlink_to(system)
        (self.bin / "python3").symlink_to(sys.executable)
        wrapper = ROOT / "bin" / "upscale-video"
        proc = subprocess.run([str(wrapper), "--help"], cwd=self.base, capture_output=True, text=True)
        source = (HERE / "main.py").read_text()
        block = source.split("# MANPAGE >>>\n", 1)[1].split("# MANPAGE <<<", 1)[0]
        expected = "".join(line.removeprefix("# ").removeprefix("#") + "\n" for line in block.splitlines())
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, expected, ""))
        self.assertEqual(self.commands(), [])
        missing = self.base / "missing.mp4"
        proc = subprocess.run([str(wrapper), str(missing)], cwd=self.base, capture_output=True, text=True)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (1, "", f"upscale-video: input not found: {missing}\n"))
        self.assertEqual(self.commands(), [])


if __name__ == "__main__":
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(unittest.defaultTestLoader.loadTestsFromTestCase(UpscaleTests))
    failed = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - failed}/{result.testsRun} passed")
    sys.exit(0 if result.wasSuccessful() else 1)
