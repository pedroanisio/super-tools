"""Deterministic synthetic-video integration tests for V1."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# The repository self-test runner may use a venv without this tool's dependencies.
if __name__ == "__main__" and any(
    importlib.util.find_spec(m) is None for m in ("numpy", "cv2", "PIL")
):
    local_python = Path(__file__).parent / ".venv/bin/python"
    if local_python.is_file() and Path(sys.prefix) != Path(__file__).parent / ".venv":
        os.execv(str(local_python), [str(local_python), str(Path(__file__).resolve())])

import cv2  # noqa: E402
import numpy as np  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).parent))
import measure as M  # noqa: E402
from measure import (  # noqa: E402
    MeasureError,
    audio,
    camera,
    events,
    measure,
    ocr_tracks,
    overlays,
    scene_scores,
)

spec = importlib.util.spec_from_file_location(
    "video_rea_cli", Path(__file__).parent / "main.py"
)
CLI = importlib.util.module_from_spec(spec)
spec.loader.exec_module(CLI)


class VideoReaTests(unittest.TestCase):
    """Exercise actual ffmpeg decoding, geometry, evidence and CLI contracts."""

    def setUp(self):
        (ROOT / "_tmp").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT / "_tmp")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def clip(self, frames, fps=12):
        path = self.dir / f"clip-{len(list(self.dir.glob('*.mkv')))}.mkv"
        h, w = frames[0].shape[:2]
        p = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-threads",
                "1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                f"{w}x{h}",
                "-r",
                str(fps),
                "-i",
                "-",
                "-c:v",
                "ffv1",
                str(path),
            ],
            input=np.stack(frames).tobytes(),
            capture_output=True,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        return path

    def motion_frames(self):
        rng = np.random.default_rng(73)
        bg = cv2.GaussianBlur(
            rng.integers(35, 235, (240, 320, 3), dtype=np.uint8), (5, 5), 0
        )
        frames = []
        for i in range(25):
            s = 1 + i * 0.002
            f = cv2.warpAffine(
                bg,
                np.float32([[s, 0, i * 0.6], [0, s, i * 0.25]]),
                (320, 240),
                borderMode=cv2.BORDER_REFLECT,
            )
            f[65:130, 95:210] = np.round(
                f[65:130, 95:210] * 0.55 + np.array([20, 30, 45]) * 0.45
            ).astype("uint8")
            frames.append(f)
        return frames

    def test_camera_pan_zoom_and_translucent_overlay(self):
        frames = self.motion_frames()
        masks, boxes = overlays(frames)
        self.assertTrue(boxes)
        keys, metric, limits = camera(frames, list(np.arange(25) / 12), masks)
        self.assertAlmostEqual(keys[-1]["scale"], 1.048, delta=0.01)
        self.assertAlmostEqual(keys[-1]["tx"], 14.4, delta=2)
        self.assertAlmostEqual(keys[-1]["ty"], 6, delta=2)
        match = min(boxes, key=lambda b: abs(b["box"][0] - 95) + abs(b["box"][1] - 65))
        self.assertAlmostEqual(match["alpha"], 0.45, delta=0.05)
        self.assertIn("residual", match)
        self.assertIn("fit_residual_px", metric)

    def indexed_clip(self, count):
        frames = []
        for i in range(count):
            f = np.zeros((36, 64, 3), np.uint8)
            f[:, :, 0] = i % 256
            f[:, :, 1] = i // 256
            frames.append(f)
        return self.clip(frames, fps=30)

    def test_select_expression_collapses_runs_into_between_terms(self):
        self.assertEqual(M._select_expression([4]), "eq(n,4)")
        self.assertEqual(
            M._select_expression([0, 5, 6, 7, 9, 10]),
            "eq(n,0)+between(n,5,7)+between(n,9,10)",
        )

    def test_selected_frames_decode_beyond_the_ffmpeg_expression_term_limit(self):
        # ffmpeg's expression parser rejects a sum of more than ~100 terms, so
        # 130 isolated frames must be fetched over several decoder passes.
        path = self.indexed_clip(262)
        _, stream = M._probe(path)
        wanted = list(range(0, 260, 2))
        got = list(M.decode_selected(path, stream, wanted))
        self.assertEqual([n for n, _ in got], wanted)
        for n, frame in got:
            self.assertEqual(frame.shape, (36, 64, 3))
            self.assertEqual((int(frame[0, 0, 1]) << 8) + int(frame[0, 0, 0]), n)

    def test_selected_frames_past_the_end_raise_a_typed_error(self):
        path = self.indexed_clip(12)
        _, stream = M._probe(path)
        with self.assertRaises(MeasureError) as ctx:
            list(M.decode_selected(path, stream, [3, 40]))
        self.assertEqual(ctx.exception.code, "frame_count_mismatch")
        self.assertIn("40", str(ctx.exception))

    def test_overlay_edges_on_frame_border_do_not_index_past_derivatives(self):
        # A bright band that runs to the last image row puts a Hough line on
        # row h-1 while a panel supplies vertical sides. Spatial derivatives
        # have h-1 rows, so border rows must be rejected, never indexed.
        rng = np.random.default_rng(3)
        bg = rng.integers(30, 50, (240, 320, 3), dtype=np.uint8)
        frames = []
        for i in range(6):
            f = bg.copy()
            f[100:200, 40:280] = 200
            f[238:240, :] = 230
            frames.append(np.clip(f.astype(int) + i, 0, 255).astype(np.uint8))
        masks, boxes = overlays(frames)
        self.assertEqual(masks.shape, (240, 320))
        for box in boxes:
            x, y, w, h = box["box"]
            self.assertLessEqual(y + h, 239)

    def test_measure_project_schema_permissions_and_contact(self):
        video = self.clip(self.motion_frames())
        out = self.dir / "out"
        evidence = measure(video, 0, 2, "own", out)
        self.assertEqual(evidence["schema"], "video-rea-evidence/1")
        self.assertEqual(evidence["schema_version"], "1.0.0")
        movement = next(
            f["value"]["samples"][-1]
            for f in evidence["findings"]
            if f["kind"] == "camera"
        )
        self.assertAlmostEqual(movement["scale"], 1.046, delta=0.01)
        self.assertAlmostEqual(movement["tx"], 13.8, delta=2)
        panels = [f["value"] for f in evidence["findings"] if f["kind"] == "overlay"]
        panel = min(panels, key=lambda b: abs(b["box"][0] - 95) + abs(b["box"][1] - 65))
        self.assertAlmostEqual(panel["alpha"], 0.45, delta=0.05)
        project = next(
            f["value"] for f in evidence["findings"] if f["kind"] == "project"
        )
        self.assertEqual(
            (project["width"], project["height"], project["fps"]), (320, 240, "12/1")
        )
        self.assertEqual(evidence, json.loads((out / "evidence.json").read_text()))
        self.assertEqual(out.stat().st_mode & 0o777, 0o700)
        self.assertEqual((out / "evidence.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual((out / "contact-sheet.png").stat().st_mode & 0o777, 0o600)
        schema = json.loads(
            (Path(__file__).parent / "evidence-1.0.0.schema.json").read_text()
        )
        required = schema["$defs"]["finding"]["required"]
        for f in evidence["findings"]:
            self.assertFalse(set(required) - f.keys())
            self.assertTrue(0 <= f["confidence"] <= 1)
            self.assertGreaterEqual(f["t1"], f["t0"])
            self.assertIn("metric", f["evidence"])

    def test_hard_cut_exact_frame_and_interval(self):
        frames = [
            np.full((96, 160, 3), 15 if i < 9 else 240, np.uint8) for i in range(24)
        ]
        ev = measure(self.clip(frames), 0.25, 1.5, "licensed", self.dir / "out")
        shots = [f for f in ev["findings"] if f["kind"] == "shot"]
        self.assertEqual(len(shots), 2)
        self.assertAlmostEqual(shots[1]["t0"], 0.5, places=5)
        self.assertEqual(shots[1]["value"]["start_frame"], 9)

    def test_growing_bar_appear_frame(self):
        frames = []
        for i in range(24):
            f = np.full((120, 200, 3), 35, np.uint8)
            if i >= 7:
                f[70:85, 30 : 30 + (i - 6) * 6] = [240, 80, 30]
            frames.append(f)
        shapes, sprites = events(
            frames, list(np.arange(24) / 12), np.zeros((120, 200), np.uint8)
        )
        bar = max(shapes, key=lambda f: f["value"]["keys"][-1]["box"][2])
        self.assertAlmostEqual(bar["t0"], 7 / 12, delta=1 / 12)
        self.assertGreater(
            bar["value"]["keys"][-1]["box"][2], bar["value"]["keys"][0]["box"][2]
        )

    def test_sprite_reveal(self):
        frames = []
        for i in range(12):
            f = np.full((120, 200, 3), 35, np.uint8)
            if i >= 4:
                cv2.line(f, (50, 60), (62, 75), (180, 140, 230), 3)
                cv2.line(f, (62, 75), (92, 40), (180, 140, 230), 3)
            frames.append(f)
        shapes, sprites = events(
            frames, list(np.arange(12) / 12), np.zeros((120, 200), np.uint8)
        )
        self.assertTrue(sprites)
        self.assertAlmostEqual(sprites[0]["t0"], 4 / 12, delta=1 / 12)

    def test_counter_tracks_from_tesseract_tsv(self):
        # A fake system OCR command tests the TSV protocol without installing OCR.
        fake = self.dir / "tesseract"
        fake.write_text(
            f"#!{sys.executable}\n"
            + 'import sys\nfrom PIL import Image\nv=Image.open(sys.argv[1]).getpixel((0,0))[0]\nprint("level\\tpage_num\\tblock_num\\tpar_num\\tline_num\\tword_num\\tleft\\ttop\\twidth\\theight\\tconf\\ttext")\nprint(f"5\\t1\\t1\\t1\\t1\\t1\\t10\\t10\\t60\\t25\\t98\\t{v}.00%")\n'
        )
        fake.chmod(0o755)
        frames = [np.full((80, 120, 3), v, np.uint8) for v in [10, 20, 30]]
        with patch.dict(
            os.environ, {"PATH": str(self.dir) + os.pathsep + os.environ["PATH"]}
        ):
            tracks, status = ocr_tracks(
                frames, [0, 0.5, 1], [[0, 0, 120, 80]], self.dir
            )
        self.assertEqual(status["status"], "ok")
        self.assertEqual(tracks[0]["value"]["type"], "counter")
        self.assertEqual(
            [k["number"] for k in tracks[0]["value"]["keys"]], [10, 20, 30]
        )

    def test_missing_tesseract_explicit_skip(self):
        with patch("measure.shutil.which", return_value=None):
            tracks, status = ocr_tracks(
                [np.zeros((50, 50, 3), np.uint8)], [0], [], self.dir
            )
        self.assertEqual(status["status"], "skipped")
        self.assertIn("tesseract", status["reason"])

    def test_no_video_typed_error(self):
        path = self.dir / "audio.wav"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "anullsrc",
                "-t",
                "1",
                str(path),
            ],
            check=True,
        )
        with self.assertRaises(MeasureError) as ctx:
            measure(path, 0, 1, "own", self.dir / "out")
        self.assertEqual(ctx.exception.code, "no_video_stream")

    def test_start_past_end_and_bad_range(self):
        video = self.clip([np.zeros((48, 64, 3), np.uint8)] * 12)
        for start, duration, code in [
            (5, 1, "start_past_end"),
            (-1, 1, "invalid_interval"),
            (0, 0, "invalid_interval"),
            (0, float("nan"), "invalid_interval"),
        ]:
            with self.subTest(code=code), self.assertRaises(MeasureError) as ctx:
                measure(video, start, duration, "own", self.dir / "out")
            self.assertEqual(ctx.exception.code, code)

    def test_cli_rights_required_and_typed_exit(self):
        launcher = ROOT / "bin/video-rea"
        p = subprocess.run(
            [
                str(launcher),
                "measure",
                "missing.mp4",
                "--start",
                "0",
                "--duration",
                "1",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(p.returncode, 2)
        self.assertIn("--rights", p.stderr)
        p = subprocess.run(
            [
                str(launcher),
                "measure",
                "missing.mp4",
                "--start",
                "0",
                "--duration",
                "1",
                "--rights",
                "own",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(p.returncode, 2)
        self.assertEqual(json.loads(p.stderr)["error"]["code"], "probe_failed")

    def test_third_party_evidence_has_no_scene_or_assets(self):
        ev = measure(
            self.clip([np.full((48, 64, 3), 60, np.uint8)] * 12),
            0,
            1,
            "third-party",
            self.dir / "study",
        )
        self.assertEqual(ev["rights"], "third-party")
        self.assertEqual(
            {p.name for p in (self.dir / "study").iterdir()},
            {"evidence.json", "contact-sheet.png"},
        )
        self.assertEqual(ev["policy"]["source_assets_allowed"], False)

    def test_audio_loudness_silence_and_no_model_download(self):
        path = self.dir / "tone.wav"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                r"aevalsrc=if(lt(t\,0.5)\,0\,0.2*sin(2*PI*440*t)):s=16000:d=1",
                str(path),
            ],
            check=True,
        )
        result = audio(path, 0, 1, [{"codec_type": "audio"}], None)
        self.assertTrue(result["value"]["silences"])
        self.assertGreater(result["value"]["rms_dbfs"], -30)
        self.assertEqual(result["value"]["transcript"]["status"], "skipped")

    def test_cli_success_and_library_failure(self):
        video = self.clip([np.zeros((48, 64, 3), np.uint8)] * 6)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = CLI.main(
                [
                    "measure",
                    str(video),
                    "--start",
                    "0",
                    "--duration",
                    ".5",
                    "--rights",
                    "own",
                    "-o",
                    str(self.dir / "out"),
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["rights"], "own")
        with contextlib.redirect_stderr(io.StringIO()) as error:
            code = CLI.main(
                [
                    "measure",
                    str(video),
                    "--start",
                    "5",
                    "--duration",
                    "1",
                    "--rights",
                    "own",
                ]
            )
        self.assertEqual(code, 2)
        self.assertEqual(
            json.loads(error.getvalue())["error"]["code"], "start_past_end"
        )

    def test_gradual_fade_flagged(self):
        frames = [np.full((48, 64, 3), 20 + i * 8, np.uint8) for i in range(24)]
        ev = measure(self.clip(frames), 0, 2, "own", self.dir / "out")
        self.assertTrue(
            any(
                f["value"]["gradual_transitions"]
                for f in ev["findings"]
                if f["kind"] == "shot"
            )
        )

    def test_missing_dependency_and_bad_decode_typed(self):
        with patch("measure.subprocess.run", side_effect=FileNotFoundError("missing")):
            with self.assertRaises(MeasureError) as ctx:
                scene_scores(self.dir / "a", 0, 0, 1)
            self.assertEqual(ctx.exception.code, "dependency_missing")
        video = self.clip([np.zeros((48, 64, 3), np.uint8)] * 6)
        with self.assertRaises(MeasureError) as ctx:
            scene_scores(video, 99, 0, 1)
        self.assertEqual(ctx.exception.code, "decode_failed")
        with self.assertRaises(MeasureError) as ctx:
            scene_scores(video, 0, 5, 6)
        self.assertEqual(ctx.exception.code, "empty_interval")

    def test_rights_invalid_before_any_output(self):
        with self.assertRaises(MeasureError) as ctx:
            measure(self.dir / "missing", 0, 1, "unknown", self.dir / "out")
        self.assertEqual(ctx.exception.code, "invalid_rights")
        self.assertFalse((self.dir / "out").exists())

    def test_ecc_failure_reports_unobservable_frames(self):
        frames = [np.zeros((48, 64, 3), np.uint8)] * 3
        keys, metric, limits = camera(frames, [0, 0.5, 1], np.zeros((48, 64), np.uint8))
        self.assertEqual(len(keys), 1)
        self.assertEqual(metric["estimated_frames"], 1)
        self.assertTrue(limits)
        self.assertFalse(metric["identifiable"])
        self.assertEqual(
            metric["reason"],
            "Textured support 0.0% < 1% required. Dense texture 0.0% < 12% required.",
        )

    def test_transcript_offline_local_model_and_failure(self):
        path = self.dir / "tone.wav"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=1", str(path)],
            check=True,
        )
        modeldir = self.dir / "model"
        modeldir.mkdir()
        calls = []

        class Model:
            def __init__(self, path, **kwargs):
                calls.append(kwargs)

            def transcribe(self, samples, **kwargs):
                return iter(
                    [SimpleNamespace(start=0.0, end=0.5, text="synthetic")]
                ), None

        with patch.dict(
            sys.modules, {"faster_whisper": SimpleNamespace(WhisperModel=Model)}
        ):
            result = audio(path, 0, 1, [{}], modeldir)
        self.assertEqual(result["value"]["transcript"]["status"], "ok")
        self.assertTrue(calls[0]["local_files_only"])
        with patch.dict(sys.modules, {"faster_whisper": None}):
            result = audio(path, 0, 1, [{}], modeldir)
        self.assertEqual(result["value"]["transcript"]["status"], "skipped")
        with self.assertRaises(MeasureError) as ctx:
            audio(path, 0, 1, [{}], self.dir / "missing-model")
        self.assertEqual(ctx.exception.code, "asr_model_missing")

    def test_plate_regression_recovers_known_alpha(self):
        rng = np.random.default_rng(90)
        bg = cv2.GaussianBlur(
            rng.integers(30, 230, (120, 220, 3), dtype=np.uint8), (5, 5), 0
        )
        frames = []
        keys = []
        for i in range(5):
            tx = i * 12
            f = cv2.warpAffine(
                bg,
                np.float32([[1, 0, tx], [0, 1, 0]]),
                (220, 120),
                borderMode=cv2.BORDER_REFLECT,
            )
            f[30:90, 80:140] = np.round(
                f[30:90, 80:140] * 0.6 + np.array([20, 30, 40]) * 0.4
            ).astype("uint8")
            frames.append(f)
            keys.append(dict(t=i * 0.5, scale=1.0, rotation=0.0, tx=tx, ty=0.0))
        boxes = [dict(box=[80, 30, 60, 60])]
        M._refine_alpha(frames, keys, boxes)
        self.assertAlmostEqual(boxes[0]["alpha"], 0.4, delta=0.05)
        np.testing.assert_allclose(boxes[0]["colour"], [20, 30, 40], atol=4)
        self.assertIn("least squares", boxes[0]["alpha_method"])

    def test_textured_sprite_appears_over_static_panel(self):
        rng = np.random.default_rng(27)
        tile = rng.integers(80, 250, (24, 24, 3), dtype=np.uint8)
        frames = []
        for i in range(12):
            f = np.full((120, 200, 3), 35, np.uint8)
            if i >= 4:
                f[50:74, 80:104] = tile
            frames.append(f)
        mask = np.ones((120, 200), np.uint8)
        shapes, sprites = events(frames, list(np.arange(12) / 12), mask)
        self.assertTrue(sprites)
        self.assertAlmostEqual(sprites[0]["t0"], 4 / 12, delta=1 / 12)

    def test_cli_script_entrypoint(self):
        with (
            patch.object(sys, "argv", ["video-rea", "--help"]),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            with self.assertRaises(SystemExit) as ctx:
                runpy.run_path(
                    str(Path(__file__).parent / "main.py"), run_name="__main__"
                )
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("measure", output.getvalue())

    def test_existing_bar_growth_tracks_full_box(self):
        frames = []
        for i in range(12):
            f = np.full((120, 200, 3), 35, np.uint8)
            f[70:85, 30 : 50 + i * 6] = [240, 80, 30]
            frames.append(f)
        shapes, _ = events(
            frames, list(np.arange(12) / 12), np.zeros((120, 200), np.uint8)
        )
        bar = max(shapes, key=lambda f: f["value"]["keys"][-1]["box"][2])
        self.assertAlmostEqual(bar["t0"], 0, delta=1e-6)
        self.assertEqual(bar["value"]["keys"][-1]["box"], [30, 70, 86, 15])


if __name__ == "__main__":
    unittest.main()
