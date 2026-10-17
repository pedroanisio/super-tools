"""Tests for V2: evidence loading, element analysis, font matching, authoring,
engine handling, verification, the CLI and the MCP surface.

Integration tests synthesize a two-shot motion-graphics clip with ffmpeg and
run the real pipeline on it. The scene-render binary is used when present and
a stub engine covers the pass logic otherwise."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).parent))
import mcx as X  # noqa: E402
import recreate as R  # noqa: E402
import verify as V  # noqa: E402
from measure import measure  # noqa: E402
from recreate import (  # noqa: E402
    Background,
    Box,
    BoxKey,
    CameraKey,
    Plan,
    RecreateError,
    Shot,
    ShotPlan,
    background,
    camera_moves,
    cutout,
    downsample_keys,
    find_engine,
    font_candidates,
    interpolate_camera,
    load_evidence,
    match_font,
    sample_times,
    ssim_gray,
    warp,
)

spec = importlib.util.spec_from_file_location(
    "video_rea_cli", Path(__file__).parent / "main.py"
)
CLI = importlib.util.module_from_spec(spec)
spec.loader.exec_module(CLI)

ENGINE = os.environ.get("SCENE_RENDER") or shutil.which("scene-render")
HAS_SDK = importlib.util.find_spec("sr_core") is not None
HAS_OCR = shutil.which("tesseract") is not None
BOLD = subprocess.run(
    ["fc-match", "-f", "%{file}", "DejaVu Sans:bold"], capture_output=True, text=True
).stdout.strip()


def evidence_document(**overrides) -> dict:
    """A minimal, valid video-rea-evidence/1 document for a 2 s, 2-shot clip."""
    document = dict(
        schema="video-rea-evidence/1",
        schema_version="1.0.0",
        rights="own",
        source="/nonexistent.mp4",
        interval=dict(start=0.0, end=2.0),
        policy={},
        stages=dict(text=[]),
        findings=[
            dict(
                kind="project",
                t0=0,
                t1=2,
                value=dict(
                    width=64, height=36, fps="12/1", duration=2.0, audio_streams=[]
                ),
            ),
            dict(kind="shot", t0=0.0, t1=1.0, value={}),
            dict(kind="shot", t0=1.0, t1=2.0, value={}),
            dict(
                kind="camera",
                t0=0.0,
                t1=1.0,
                value=dict(
                    samples=[],
                    keyframes=[
                        dict(t=0.0, scale=1.0, rotation=0.0, tx=0.0, ty=0.0),
                        dict(t=1.0, scale=1.1, rotation=0.0, tx=-3.0, ty=-2.0),
                    ],
                ),
            ),
            dict(
                kind="overlay",
                t0=0.0,
                t1=1.0,
                value=dict(box=[2, 2, 20, 10], colour=[200, 10, 10], alpha=0.5),
            ),
            dict(
                kind="text",
                t0=0.0,
                t1=1.0,
                value=dict(
                    box=[4, 20, 30, 10],
                    keys=[
                        dict(
                            t=0.0,
                            text="HI",
                            box=[4, 20, 30, 10],
                            colour=[255, 255, 255],
                        ),
                        dict(
                            t=0.5,
                            text="HI",
                            box=[4, 20, 30, 10],
                            colour=[255, 255, 255],
                        ),
                        dict(
                            t=1.0,
                            text="YO",
                            box=[4, 20, 30, 10],
                            colour=[255, 255, 255],
                        ),
                    ],
                ),
            ),
            dict(
                kind="shape",
                t0=1.0,
                t1=1.5,
                value=dict(
                    colour=[0, 0, 255],
                    keys=[
                        dict(t=1.0, box=[10, 10, 5, 5]),
                        dict(t=1.5, box=[10, 10, 20, 12]),
                    ],
                ),
            ),
            dict(
                kind="sprite",
                t0=1.2,
                t1=1.9,
                value=dict(
                    colour=[0, 255, 0],
                    keys=[
                        dict(t=1.2, box=[30, 10, 8, 8]),
                        dict(t=1.9, box=[40, 12, 8, 8]),
                    ],
                ),
            ),
            dict(
                kind="audio",
                t0=0,
                t1=2,
                value=dict(
                    streams=[],
                    transcript=dict(
                        status="ok", segments=[dict(t0=0.1, t1=0.9, text=" hello ")]
                    ),
                ),
            ),
        ],
    )
    document.update(overrides)
    return document


class Base(unittest.TestCase):
    def setUp(self):
        (ROOT / "_tmp").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT / "_tmp")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def write_evidence(self, document: dict, name: str = "evidence.json") -> Path:
        path = self.dir / name
        path.write_text(json.dumps(document))
        return path

    def clip(
        self,
        frames: list[np.ndarray],
        fps: int = 12,
        name: str = "clip.mp4",
        audio: bool = False,
    ) -> Path:
        path = self.dir / name
        h, w = frames[0].shape[:2]
        args = [
            "ffmpeg",
            "-v",
            "error",
            "-y",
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
        ]
        if audio:
            args += [
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=440:duration={len(frames) / fps}",
                "-c:a",
                "aac",
                "-shortest",
            ]
        args += [
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "1",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ]
        subprocess.run(
            args,
            input=b"".join(np.ascontiguousarray(f).tobytes() for f in frames),
            check=True,
        )
        return path

    def motion_graphics(self) -> list[np.ndarray]:
        """Shot 1: light flat background, blue panel, 'HELLO' appears at 1 s. Shot 2 at 2 s: orange background, 'DONE'."""
        font = ImageFont.truetype(BOLD, 48)
        frames = []
        for i in range(36):
            t = i / 12
            if t < 2.0:
                image = Image.new("RGB", (640, 360), (235, 235, 235))
                draw = ImageDraw.Draw(image)
                draw.rectangle([40, 40, 240, 140], fill=(30, 60, 200))
                if t >= 1.0:
                    draw.text((60, 200), "HELLO", font=font, fill=(20, 20, 20))
            else:
                image = Image.new("RGB", (640, 360), (240, 120, 30))
                ImageDraw.Draw(image).text(
                    (200, 150), "DONE", font=font, fill=(255, 255, 255)
                )
            frames.append(np.array(image))
        return frames


class EvidenceTests(Base):
    def test_valid_document_loads_typed_records(self):
        ev = load_evidence(self.write_evidence(evidence_document()))
        self.assertEqual([s.t1 for s in ev.shots], [1.0, 2.0])
        self.assertAlmostEqual(ev.frame_seconds, 1 / 12)
        self.assertEqual(ev.shot_at(1.5).index, 1)
        self.assertEqual(ev.shot_at(9.0).index, 1)
        self.assertEqual(len(ev.cameras[0]), 2)
        self.assertEqual(ev.overlays[0].colour, (200, 10, 10))
        self.assertEqual([k.text for k in ev.texts[0].keys], ["HI", "HI", "YO"])
        self.assertEqual([t.kind for t in ev.tracks], ["shape", "sprite"])
        self.assertEqual(ev.transcript[0].text, " hello ")
        self.assertFalse(ev.has_audio)

    def test_unidentifiable_camera_keeps_the_shot_still(self):
        document = evidence_document()
        camera = document["findings"][3]["value"]
        camera["identifiable"] = False
        camera["reason"] = "Camera not identifiable: textured support too small."
        ev = load_evidence(self.write_evidence(document))
        self.assertEqual(ev.cameras[0], [])
        self.assertFalse(camera_moves(ev.cameras[0]))
        camera["identifiable"] = True
        ev = load_evidence(self.write_evidence(document))
        self.assertEqual(len(ev.cameras[0]), 2)
        self.assertTrue(camera_moves(ev.cameras[0]))

    def test_malformed_documents_raise_typed_errors(self):
        cases = {
            "schema": evidence_document(schema="other/1"),
            "rights": evidence_document(rights="public"),
            "interval": evidence_document(interval=dict(start=2.0, end=1.0)),
            "negative": evidence_document(interval=dict(start=-1.0, end=1.0)),
        }
        document = evidence_document()
        document["findings"] = [
            f for f in document["findings"] if f["kind"] != "project"
        ]
        cases["project"] = document
        document = evidence_document()
        document["findings"][2]["t0"] = 1.2
        cases["contiguous"] = document
        document = evidence_document()
        document["findings"][2]["t1"] = 1.5
        cases["coverage"] = document
        document = evidence_document()
        document["findings"][4]["value"]["box"] = [1, 1, 0, 5]
        cases["box"] = document
        document = evidence_document()
        document["findings"][4]["value"]["alpha"] = 1.5
        cases["alpha"] = document
        document = evidence_document()
        document["findings"][5]["value"]["keys"] = []
        cases["text-keys"] = document
        document = evidence_document()
        document["findings"][6]["value"]["colour"] = [1, 2]
        cases["colour"] = document
        document = evidence_document()
        document["findings"][7]["value"]["keys"] = []
        cases["sprite-keys"] = document
        document = evidence_document()
        document["findings"][1]["t1"] = 0.0
        document["findings"][2]["t0"] = 0.0
        cases["empty-shot"] = document
        document = evidence_document()
        document["findings"][0]["value"]["fps"] = "0/1"
        cases["fps"] = document
        document = evidence_document()
        document["findings"][3]["value"]["keyframes"][0]["t"] = "soon"
        cases["time"] = document
        document = evidence_document()
        document["findings"] = [f for f in document["findings"] if f["kind"] != "shot"]
        cases["no-shots"] = document
        for name, doc in cases.items():
            with self.subTest(name):
                with self.assertRaises(RecreateError) as ctx:
                    load_evidence(self.write_evidence(doc, f"{name}.json"))
                self.assertEqual(ctx.exception.code, "invalid_evidence")
        with self.assertRaises(RecreateError):
            load_evidence(self.dir / "missing.json")
        (self.dir / "broken.json").write_text("{")
        with self.assertRaises(RecreateError):
            load_evidence(self.dir / "broken.json")


class AnalysisTests(Base):
    def test_background_detects_flat_colour_and_rejects_texture(self):
        frame = np.full((40, 60, 3), (200, 210, 220), np.uint8)
        frame[5:15, 5:25] = (10, 10, 10)
        bg = background(frame, [Box(5, 5, 20, 10)])
        self.assertTrue(bg.flat)
        self.assertEqual(bg.colour, (200, 210, 220))
        self.assertGreater(bg.flat_fraction, 0.99)
        noise = np.random.default_rng(1).integers(0, 255, (40, 60, 3), np.uint8)
        self.assertFalse(background(noise).flat)
        self.assertTrue(background(frame, [Box(0, 0, 60, 40)]).flat)

    def test_downsample_keys_keeps_endpoints_within_the_bound(self):
        keys = tuple(BoxKey(i / 10, Box(i, 0, 1, 1)) for i in range(200))
        kept = downsample_keys(keys)
        self.assertEqual(len(kept), R.MAX_KEYS)
        self.assertEqual((kept[0], kept[-1]), (keys[0], keys[-1]))
        self.assertEqual(downsample_keys(keys[:10]), keys[:10])

    def test_cutout_keys_flat_backgrounds_and_segments_textured_ones(self):
        frame = np.full((60, 80, 3), (235, 235, 235), np.uint8)
        frame[20:40, 30:50] = (200, 30, 30)
        rgba = cutout(frame, Box(25, 15, 30, 30), Background((235, 235, 235), 1.0))
        self.assertEqual(rgba.shape, (30, 30, 4))
        self.assertEqual(int(rgba[15, 15, 3]), 255)
        self.assertEqual(int(rgba[1, 1, 3]), 0)
        noise = np.random.default_rng(2).integers(0, 255, (60, 80, 3), np.uint8)
        noise[20:40, 30:50] = (255, 255, 255)
        rgba = cutout(noise, Box(25, 15, 30, 30), Background((100, 100, 100), 0.1))
        self.assertEqual(rgba.shape, (30, 30, 4))
        self.assertTrue(set(np.unique(rgba[..., 3])) <= {0, 255})
        with self.assertRaises(RecreateError):
            cutout(frame, Box(100, 100, 5, 5), Background((235, 235, 235), 1.0))

    def test_ssim_and_camera_helpers(self):
        a = np.random.default_rng(3).integers(0, 255, (36, 64, 3), np.uint8)
        self.assertAlmostEqual(ssim_gray(a, a), 1.0, places=5)
        self.assertLess(ssim_gray(a, 255 - a), 0.5)
        with self.assertRaises(RecreateError):
            ssim_gray(a, a[:20])
        still = [CameraKey(0, 1.0, 0.0, 0.0, 0.0), CameraKey(1, 1.001, 0.01, 0.5, 0.5)]
        self.assertFalse(camera_moves(still))
        moving = [CameraKey(0, 1.0, 0.0, 0.0, 0.0), CameraKey(1, 1.2, 0.0, 10.0, 0.0)]
        self.assertTrue(camera_moves(moving))
        mid = interpolate_camera(moving, 0.5)
        self.assertAlmostEqual(mid.scale, 1.1)
        self.assertAlmostEqual(mid.tx, 5.0)
        self.assertEqual(interpolate_camera([], 0.3).scale, 1.0)
        np.testing.assert_array_equal(warp(a, CameraKey(0, 1.0, 0.0, 0.0, 0.0)), a)
        self.assertEqual(sample_times(Shot(0, 0.0, 0.01)), [0.0])
        self.assertEqual(sample_times(Shot(0, 1.0, 2.2)), [1.0, 1.5, 2.0, 2.15])
        self.assertEqual(
            sample_times(Shot(0, 0.0, 1.0), frame_seconds=1 / 12), [0.0, 0.5, 0.875]
        )

    def test_plan_json_reports_native_share(self):
        plan = Plan(fidelity=0.9, passes=2)
        bg = Background((1, 2, 3), 0.9)
        plan.shots = [
            ShotPlan(Shot(0, 0.0, 3.0), "native", bg),
            ShotPlan(Shot(1, 3.0, 4.0), "footage", bg),
        ]
        report = plan.to_json()
        self.assertEqual(report["native_share"], 0.75)
        self.assertEqual(report["shots"][1]["mode"], "footage")
        self.assertEqual(Plan(fidelity=0.9).to_json()["native_share"], 0.0)


class FontTests(Base):
    def test_candidates_come_from_fontconfig_without_italics(self):
        fonts = font_candidates()
        self.assertTrue(any(f.family == "DejaVu Sans" for f in fonts), fonts[:3])
        self.assertTrue(all(f.path.suffix.lower() in (".ttf", ".otf") for f in fonts))
        bold = [f for f in fonts if f.family == "DejaVu Sans" and f.weight == 700]
        self.assertEqual(len(bold), 1)
        listing = b"/x/A-Italic.ttf: Inter:style=Bold Italic,Italic\n/x/B.ttf: Inter,Inter Thin:style=Thin,Regular\n/x/C.woff: Inter:style=Bold\nbroken line\n"
        with patch.object(R, "_run", return_value=listing):
            fonts = font_candidates()
        self.assertEqual([(f.path.name, f.weight) for f in fonts], [("B.ttf", 100)])
        with patch.object(R.shutil, "which", return_value=None):
            self.assertEqual(font_candidates(), [])

    def test_text_colour_corrects_a_measurement_that_names_the_surround(self):
        crop = np.full((30, 90, 3), (235, 235, 235), np.uint8)
        crop[8:22, 10:80] = (20, 20, 20)
        self.assertEqual(R.text_colour(crop, (235, 235, 235)), (20, 20, 20))
        self.assertEqual(R.text_colour(crop, (20, 20, 20)), (20, 20, 20))
        self.assertEqual(R.text_colour(crop, (200, 30, 30)), (200, 30, 30))
        blank = np.full((30, 90, 3), (235, 235, 235), np.uint8)
        self.assertEqual(R.text_colour(blank, (235, 235, 235)), (235, 235, 235))

    def test_match_font_recovers_family_weight_and_size(self):
        font = ImageFont.truetype(BOLD, 40)
        image = Image.new("RGB", (260, 80), (240, 240, 240))
        ImageDraw.Draw(image).text((10, 10), "HELLO", font=font, fill=(10, 10, 10))
        crop = np.array(image)
        candidates = [
            f
            for f in font_candidates()
            if f.family
            in ("DejaVu Sans", "DejaVu Serif", "Roboto Condensed", "Liberation Mono")
        ]
        match = match_font(crop, "HELLO", (10, 10, 10), candidates)
        self.assertIsNotNone(match.font)
        self.assertEqual((match.font.family, match.font.weight), ("DejaVu Sans", 700))
        self.assertAlmostEqual(match.size, 40, delta=3)
        self.assertGreater(match.score, 0.8)
        self.assertAlmostEqual(match.origin_x, 10, delta=2)
        self.assertAlmostEqual(match.origin_y, 10, delta=2)
        blank = match_font(
            np.full((40, 80, 3), 240, np.uint8), "HELLO", (10, 10, 10), candidates
        )
        self.assertIsNone(blank.font)
        self.assertEqual(blank.score, 0.0)
        self.assertIsNone(match_font(crop, "HELLO", (10, 10, 10), []).font)
        with patch.object(R, "render_text", return_value=np.zeros((4, 4), np.uint8)):
            self.assertIsNone(match_font(crop, "HELLO", (10, 10, 10), candidates).font)
        with patch.object(
            R,
            "render_text",
            side_effect=[
                np.pad(np.full((10, 10), 255, np.uint8), 2),
                np.zeros((4, 4), np.uint8),
            ],
        ):
            self.assertIsNone(
                match_font(crop, "HELLO", (10, 10, 10), candidates[:1]).font
            )


@unittest.skipUnless(HAS_SDK, "sr_core SDK not installed")
class AuthorTests(Base):
    def source(self) -> Path:
        frames = []
        for i in range(24):
            frame = np.full((36, 64, 3), (120, 120, 120), np.uint8)
            if i >= 12:
                frame[:] = (30, 30, 30)
                frame[12:20, 30 + (i - 12) : 38 + (i - 12)] = (0, 255, 0)
            frames.append(frame)
        return self.clip(frames, audio=True)

    def build(self, rights: str, modes: list[str]) -> tuple[str, R.Author, Plan]:
        source = self.source()
        document = evidence_document(rights=rights, source=str(source))
        document["findings"][8]["value"]["streams"] = [
            dict(index=1, codec_type="audio")
        ]
        ev = load_evidence(self.write_evidence(document))
        author = R.Author(
            ev,
            self.dir / "out",
            fonts=[f for f in font_candidates() if f.family == "DejaVu Sans"][:2],
        )
        plan = Plan(fidelity=0.9)
        for shot, mode in zip(ev.shots, modes):
            plan.shots.append(ShotPlan(shot, mode, background(author.frame(shot.t0))))
        xml = author.build(plan).decode()
        return xml, author, plan

    def test_native_scene_has_every_measured_construct(self):
        xml, author, plan = self.build("own", ["native", "native"])
        for tag in (
            "<group ",
            "<shape ",
            "<text ",
            '<image id="s2-sprite2"',
            "<captionTrack",
            "<audioTrack",
            "<animate ",
        ):
            self.assertIn(tag, xml, tag)
        self.assertNotIn("<video", xml)
        self.assertIn('text="HI"', xml)
        self.assertIn('text="YO"', xml)
        self.assertIn('fill="#c80a0a80"', xml)
        self.assertEqual([p.elements for p in plan.shots], [4, 3])
        self.assertEqual(len(author.font_matches), 2)
        self.assertTrue((self.dir / "out/assets/s2-sprite2.png").is_file())
        self.assertEqual(
            stat.S_IMODE((self.dir / "out/assets/audio.wav").stat().st_mode), 0o600
        )

    def test_fallback_modes_use_plates_and_clipped_footage(self):
        xml, _, plan = self.build("licensed", ["plate+camera", "footage"])
        self.assertIn('<video id="footage"', xml)
        self.assertIn('clipIn="1', xml)
        self.assertIn('<image id="s1-plate"', xml)
        self.assertIn('property="scaleX"', xml)
        self.assertEqual([p.elements for p in plan.shots], [1, 1])

    def test_third_party_never_exports_source_pixels(self):
        xml, author, _ = self.build("third-party", ["native", "native"])
        self.assertNotIn("<video", xml)
        self.assertNotIn("<audio", xml)
        self.assertNotIn("plate", xml)
        self.assertNotIn("<text ", xml)
        self.assertNotIn("<caption", xml)
        self.assertNotIn("HI", xml)
        self.assertIn("sprite envelope", xml)
        self.assertIn("text envelope", xml)
        self.assertEqual(author.font_matches, [])
        self.assertFalse(list((self.dir / "out").glob("assets/*.png")))

    def test_textured_background_becomes_a_plate_under_native_elements(self):
        source = self.clip(
            [np.random.default_rng(5).integers(0, 255, (36, 64, 3), np.uint8)] * 24
        )
        ev = load_evidence(self.write_evidence(evidence_document(source=str(source))))
        author = R.Author(ev, self.dir / "out", fonts=[])
        plan = Plan(
            fidelity=0.9,
            shots=[
                ShotPlan(s, "native", background(author.frame(s.t0))) for s in ev.shots
            ],
        )
        xml = author.build(plan).decode()
        self.assertIn("photographic background plate", xml)
        self.assertIn('font="sans-serif"', xml)

    def test_sdk_rejection_is_a_typed_error(self):
        source = self.source()
        document = evidence_document(source=str(source))
        document["findings"][0]["value"]["width"] = 65
        ev = load_evidence(self.write_evidence(document))
        ev.width = -5
        author = R.Author(ev, self.dir / "out", fonts=[])
        with self.assertRaises((RecreateError, Exception)):
            author.build(
                Plan(
                    fidelity=0.9,
                    shots=[
                        ShotPlan(s, "native", Background((1, 1, 1), 1.0))
                        for s in ev.shots
                    ],
                )
            )


class EngineTests(Base):
    def stub(self, body: str) -> Path:
        path = self.dir / "engine.sh"
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o700)
        return path

    def test_find_engine_order_and_failure(self):
        with (
            patch.dict(os.environ, {"SCENE_RENDER": ""}),
            patch.object(R.shutil, "which", return_value=None),
        ):
            with self.assertRaises(RecreateError) as ctx:
                find_engine(None)
            self.assertEqual(ctx.exception.code, "engine_missing")
            with self.assertRaises(RecreateError):
                find_engine(self.dir / "absent")
        stub = self.stub("exit 0\n")
        with patch.dict(os.environ, {"SCENE_RENDER": str(stub)}):
            self.assertEqual(find_engine(None), stub)
        self.assertEqual(find_engine(stub), stub)

    def test_engine_json_reports_diagnostics_and_protocol_errors(self):
        failing = self.stub(
            'echo \'{"diagnostics":[{"code":"A01","message":"missing"}]}\'; exit 1\n'
        )
        with self.assertRaises(RecreateError) as ctx:
            R.engine_json(failing, ["validate", "x"])
        self.assertEqual(ctx.exception.code, "engine_failed")
        self.assertIn("A01", str(ctx.exception))
        garbage = self.stub("echo not-json\n")
        with self.assertRaises(RecreateError) as ctx:
            R.engine_json(garbage, ["validate", "x"])
        self.assertEqual(ctx.exception.code, "engine_protocol")
        silent = self.stub("echo failed >&2; exit 3\n")
        with self.assertRaises(RecreateError) as ctx:
            R.engine_json(silent, ["encode", "x"])
        self.assertIn("failed", str(ctx.exception))
        ok = self.stub('echo \'{"result":{"frames":3}}\'\n')
        self.assertEqual(R.encode(ok, Path("x"))["result"]["frames"], 3)


class PipelineTests(Base):
    """Run measure -> recreate -> verify on the synthetic motion-graphics clip."""

    def stub_engine(self, render_source: Path) -> Path:
        """An engine that ignores the scene and copies a fixed file to the render path."""
        path = self.dir / "stub-engine.sh"
        path.write_text(
            "#!/bin/sh\n"
            'case "$1" in validate) echo \'{"diagnostics":[]}\';; '
            f'encode) cp "{render_source}" "$(dirname "$2")/recreate.mp4"; echo \'{{"result":{{"stub":true}}}}\';; esac\n'
        )
        path.chmod(0o700)
        return path

    def measured(self) -> tuple[Path, Path]:
        source = self.clip(self.motion_graphics(), audio=True)
        out = self.dir / "run"
        measure(source, 0, 3, "own", out)
        return source, out

    def test_stub_engine_single_pass_when_render_matches(self):
        source, out = self.measured()
        report = R.recreate(
            out / "evidence.json", source, out, self.stub_engine(source), 0.9
        )
        self.assertEqual(report["passes"], 1)
        self.assertTrue(all(p["mode"] == "native" for p in report["shots"]))
        self.assertEqual(report["native_share"], 1.0)
        self.assertTrue((out / "recreate.scene.xml").is_file())
        self.assertEqual(
            json.loads((out / "recreation.json").read_text())["engine"],
            str(self.stub_engine(source)),
        )
        verification = V.verify(
            out / "evidence.json", out / "recreate.mp4", out, source
        )
        self.assertGreater(verification["ssim_all"], 0.99)
        self.assertEqual(verification["psnr_avg_db"], 99.0)
        self.assertEqual(verification["unmatched_source_cuts"], 0)
        self.assertEqual(verification["max_cut_delta"], 0.0)
        self.assertIn(2.0, verification["cuts_source"])
        self.assertTrue(Path(verification["compare_sheet"]).is_file())
        self.assertIsNotNone(verification["loudness_lufs"]["render"])

    def test_stub_engine_falls_back_when_render_misses_fidelity(self):
        source, out = self.measured()
        black = self.clip([np.zeros((360, 640, 3), np.uint8)] * 36, name="black.mp4")
        report = R.recreate(
            out / "evidence.json", source, out, self.stub_engine(black), 0.9
        )
        self.assertEqual(report["passes"], 2)
        modes = {p["mode"] for p in report["shots"]}
        self.assertTrue(modes <= {"plate", "plate+camera", "footage"}, modes)
        self.assertTrue(
            all(
                p["native_ssim"] < 0.9 and p["plate_ssim"] is not None
                for p in report["shots"]
            )
        )
        document = json.loads((out / "evidence.json").read_text())
        document["rights"] = "third-party"
        (out / "evidence.json").write_text(json.dumps(document))
        report = R.recreate(
            out / "evidence.json", source, out / "study", self.stub_engine(black), 0.9
        )
        self.assertTrue(
            all(
                p["mode"] == "native" and "study mode" in p["reason"]
                for p in report["shots"]
            )
        )

    def test_recreate_argument_and_input_errors(self):
        with self.assertRaises(RecreateError) as ctx:
            R.recreate(self.dir / "evidence.json", None, self.dir, None, 1.5)
        self.assertEqual(ctx.exception.code, "invalid_argument")
        path = self.write_evidence(evidence_document())
        with self.assertRaises(RecreateError) as ctx:
            R.recreate(path, None, self.dir, None, 0.9)
        self.assertEqual(ctx.exception.code, "source_missing")
        with self.assertRaises(RecreateError) as ctx:
            V.verify(path, self.dir / "render.mp4", self.dir)
        self.assertEqual(ctx.exception.code, "source_missing")
        source = self.clip([np.zeros((36, 64, 3), np.uint8)] * 24)
        with self.assertRaises(RecreateError) as ctx:
            V.verify(path, self.dir / "render.mp4", self.dir, source)
        self.assertEqual(ctx.exception.code, "render_missing")
        with self.assertRaises(RecreateError) as ctx:
            R.frame_at(source, 99.0)
        self.assertEqual(ctx.exception.code, "decode_failed")
        with self.assertRaises(RecreateError) as ctx:
            V.cuts(self.dir / "absent.mp4", 0.0, 1.0)
        self.assertEqual(ctx.exception.code, "verify_failed")
        with self.assertRaises(RecreateError):
            V.quality(self.dir / "absent.mp4", 0.0, 1.0, source)
        with patch.object(V, "_ffmpeg_log", return_value="no stats"):
            with self.assertRaises(RecreateError):
                V.quality(source, 0.0, 1.0, source)
            self.assertIsNone(V.loudness(source))
        self.assertEqual(
            V.pair_cuts([1.0], []), [dict(source=1.0, render=None, delta=None)]
        )

    @unittest.skipUnless(
        ENGINE and HAS_SDK and HAS_OCR,
        "scene-render, sr_core and tesseract are all required",
    )
    def test_real_engine_recreates_the_motion_graphics_natively(self):
        source, out = self.measured()
        report = R.recreate(out / "evidence.json", source, out, Path(ENGINE), 0.85)
        self.assertTrue((out / "recreate.mp4").is_file())
        xml = (out / "recreate.scene.xml").read_text()
        self.assertIn("<text ", xml)
        texts = [m["text"] for m in report["fonts"]]
        self.assertTrue(any("HELLO" in t for t in texts), texts)
        self.assertTrue(
            any(
                m["family"] == "DejaVu Sans" and m["weight"] == 700
                for m in report["fonts"]
            ),
            report["fonts"],
        )
        self.assertGreaterEqual(report["native_share"], 0.5, report["shots"])
        verification = V.verify(
            out / "evidence.json", out / "recreate.mp4", out, source
        )
        self.assertGreater(verification["ssim_all"], 0.85, verification)
        self.assertEqual(verification["unmatched_source_cuts"], 0)


class CliTests(Base):
    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = CLI.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_typed_failures_exit_2_with_json(self):
        code, _, err = self.run_cli(["recreate", str(self.dir / "missing.json")])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err)["error"]["code"], "invalid_evidence")
        code, _, err = self.run_cli(
            ["verify", str(self.dir / "missing.json"), str(self.dir / "r.mp4")]
        )
        self.assertEqual(code, 2)
        code, _, err = self.run_cli(
            [
                "measure",
                str(self.dir / "missing.mp4"),
                "--start",
                "0",
                "--duration",
                "1",
                "--rights",
                "own",
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("error", json.loads(err))

    def test_rev_runs_the_whole_pipeline_and_writes_a_report(self):
        source = self.clip(self.motion_graphics(), audio=True)
        stub = PipelineTests.stub_engine(self, source)
        out = self.dir / "rev"
        code, stdout, _ = self.run_cli(
            [
                "rev",
                str(source),
                "--start",
                "0",
                "--duration",
                "3",
                "--rights",
                "own",
                "-o",
                str(out),
                "--engine",
                str(stub),
                "--fidelity",
                "0.9",
            ]
        )
        self.assertEqual(code, 0)
        report = json.loads(stdout)
        self.assertEqual(report, json.loads((out / "report.json").read_text()))
        self.assertEqual(report["native_share"], 1.0)
        self.assertEqual(report["modes"], {"native": report["shots"]})
        self.assertEqual(stat.S_IMODE((out / "report.json").stat().st_mode), 0o600)
        code, stdout, _ = self.run_cli(
            [
                "recreate",
                str(out / "evidence.json"),
                "--source",
                str(source),
                "--engine",
                str(stub),
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["passes"], 1)
        code, stdout, _ = self.run_cli(
            [
                "verify",
                str(out / "evidence.json"),
                str(out / "recreate.mp4"),
                "--source",
                str(source),
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["unmatched_source_cuts"], 0)

    def test_mcp_subcommand_serves_stdio(self):
        with patch("mcp_server.serve") as serve:
            code, _, _ = self.run_cli(["mcp"])
        self.assertEqual(code, 0)
        serve.assert_called_once_with()


class McpTests(Base):
    def test_tools_are_registered_and_return_typed_errors(self):
        import mcp_server as S

        tools = asyncio.run(S.server.list_tools())
        self.assertEqual(
            {t.name for t in tools},
            {
                "measure_video",
                "recreate_scene",
                "verify_render",
                "export_mcx_document",
                "rev_video",
            },
        )
        result = S.verify_render(
            str(self.dir / "missing.json"), str(self.dir / "r.mp4"), str(self.dir)
        )
        self.assertEqual(result["error"]["code"], "invalid_evidence")
        result = S.measure_video(str(self.dir / "missing.mp4"), 0, 1, "own")
        self.assertIn("error", result)
        result = S.recreate_scene(str(self.dir / "missing.json"), str(self.dir))
        self.assertEqual(result["error"]["code"], "invalid_evidence")
        result = S.export_mcx_document(str(self.dir / "missing.json"), str(self.dir))
        self.assertEqual(result["error"]["code"], "invalid_evidence")
        result = S.rev_video(
            str(self.dir / "missing.mp4"), 0, 1, "own", str(self.dir / "o")
        )
        self.assertIn("error", result)
        with patch.object(S.server, "run") as run:
            S.serve()
        run.assert_called_once_with("stdio")


class McxTests(Base):
    """Motion Composition Exchange export: structure, semantics and failure paths."""

    SCENE = """<?xml version="1.0" encoding="UTF-8"?>
<scene version="1.1">
  <project width="64" height="36" fps="12/1" duration="2" background="#101010"/>
  <output id="main" path="{out}/recreate.mp4" codec="h264" container="mp4" crf="18"/>
  <assets>
    <image id="sprite" src="{out}/sprite.png" width="8" height="6"/>
  </assets>
  <composition>
    <group id="g" name="moving group" start="0" end="2" x="1" y="2">
      <animate property="x"><key time="0" value="1"/><key time="1" value="11"/></animate>
      <animate property="y"><key time="0.5" value="2"/><key time="1.5" value="4"/></animate>
      <animate property="rotation"><key time="0" value="0"/><key time="2" value="90"/></animate>
      <animate property="opacity"><key time="0" value="1"/><key time="2" value="0.5"/></animate>
      <shape id="box" name="box" start="0" end="2" x="0" y="0" shape="rect" width="10" height="5" fill="#c80a0a80">
        <animate property="width"><key time="0" value="10"/><key time="2" value="20"/></animate>
        <animate property="scaleX"><key time="0" value="1"/><key time="2" value="2"/></animate>
      </shape>
      <layer id="spr" name="sprite" start="0.5" end="1.5" x="3" y="3" asset="sprite"/>
    </group>
  </composition>
</scene>
"""

    def exporter(self, scene: str) -> X.Exporter:
        out = self.dir / "run"
        out.mkdir()
        self.clip([np.zeros((36, 64, 3), np.uint8)] * 24, name="run/recreate.mp4")
        Image.new("RGBA", (8, 6), (255, 0, 0, 255)).save(out / "sprite.png")
        (out / "recreate.scene.xml").write_text(scene.format(out=out))
        ev = load_evidence(self.write_evidence(evidence_document()))
        return X.Exporter(
            ev,
            out,
            X.ET.parse(out / "recreate.scene.xml").getroot(),
            dict(shots=[], passes=1, native_share=1.0),
            None,
            None,
            [dict(name="video-rea", version="test")],
            "unknown",
        )

    def test_primitives_are_exact_and_reject_nonsense(self):
        self.assertEqual(X.seconds("0.5"), dict(n=1, d=2))
        self.assertEqual(X.seconds(1.25), dict(n=5, d=4))
        self.assertEqual(X.ratio("30000/1001"), dict(n=30000, d=1001))
        self.assertEqual(X.span("1.5", "1.0")["duration"], dict(n=0, d=1))
        self.assertEqual(X.colour("#c80a0a80")["rgba"], [0.7843, 0.0392, 0.0392, 0.502])
        self.assertEqual(X.colour("#ffffff")["rgba"], [1.0, 1.0, 1.0, 1.0])
        self.assertEqual(X.ident("1 bad id!"), "a-1-bad-id")
        self.assertEqual(X.ident("***"), "x")
        self.assertEqual(X.interpolate([(0, 0.0), (2, 10.0)], X.Fraction(1)), 5.0)
        self.assertEqual(X.interpolate([(0, 0.0), (2, 10.0)], X.Fraction(3)), 10.0)
        self.assertEqual(X.engine_version(None), "unknown")
        self.assertEqual(X.engine_version(self.dir / "missing"), "unknown")
        for bad in (
            lambda: X.ratio("0/1"),
            lambda: X.colour("#12"),
            lambda: X.colour("zz"),
        ):
            with self.assertRaises(RecreateError) as ctx:
                bad()
            self.assertEqual(ctx.exception.code, "invalid_mcx")

    def test_scene_constructs_map_to_nodes_tracks_and_media(self):
        document = self.exporter(self.SCENE).document()
        self.assertEqual(X.validate_mcx(document), [])
        main = document["compositions"]["main"]
        self.assertEqual(main["passes"], [dict(kind="canvas", nodeIds=["g"])])
        self.assertEqual(main["nodes"]["box"]["parentId"], "g")
        self.assertEqual(main["nodes"]["spr"]["media"]["assetId"], "sprite")
        self.assertEqual(document["assets"]["sprite"]["kind"], "image")
        self.assertEqual(main["nodes"]["box"]["shape"]["fill"]["rgba"][3], 0.502)
        tracks = main["tracks"]
        position = tracks["g.position"]
        self.assertEqual(position["valueType"], "vec3")
        self.assertEqual(
            [k["time"] for k in position["keys"]],
            [dict(n=0, d=1), dict(n=1, d=2), dict(n=1, d=1), dict(n=3, d=2)],
        )
        self.assertEqual(position["keys"][1]["value"], [6.0, 2.0, 0.0])
        self.assertEqual(position["keys"][3]["value"], [11.0, 4.0, 0.0])
        self.assertEqual(tracks["g.rotation"]["interpolation"], "slerp")
        self.assertAlmostEqual(tracks["g.rotation"]["keys"][1]["value"][2], 0.707107)
        self.assertEqual(tracks["g.opacity"]["valueType"], "number")
        self.assertEqual(tracks["box.size"]["keys"][1]["value"], [20.0, 5.0, 0.0])
        self.assertEqual(tracks["box.scale"]["keys"][1]["value"], [2.0, 1.0, 1.0])
        self.assertEqual(document["deliveries"]["main"]["render"]["device"], "cpu")
        self.assertNotIn("audio", document["deliveries"]["main"])
        self.assertEqual(
            {i["kind"] for i in document["editorial"]["items"].values()},
            {"sequence", "shot", "take"},
        )

    def test_malformed_scenes_are_typed_errors(self):
        for scene, message in (
            (
                self.SCENE.replace("<composition>", "<composition><blob/>"),
                "unsupported",
            ),
            (self.SCENE.replace('asset="sprite"', 'asset="nope"'), "unknown asset"),
            (self.SCENE.replace('id="spr"', 'id="box"'), "duplicate"),
            (
                self.SCENE.replace("<composition>", "").replace("</composition>", ""),
                "lacks",
            ),
        ):
            with self.assertRaises(RecreateError) as ctx:
                self.exporter(scene).document()
            self.assertEqual(ctx.exception.code, "invalid_mcx")
            self.assertIn(message, str(ctx.exception))
            shutil.rmtree(self.dir / "run")

    def test_validation_rejects_structural_and_semantic_defects(self):
        document = self.exporter(self.SCENE).document()
        self.assertEqual(X.validate_mcx(document), [])
        main = document["compositions"]["main"]

        def broken(mutate) -> str:
            copy = json.loads(json.dumps(document))
            mutate(copy)
            errors = X.validate_mcx(copy)
            self.assertTrue(errors, mutate.__name__)
            return "\n".join(errors)

        def missing_title(d):
            del d["title"]

        def unreduced(d):
            d["compositions"]["main"]["duration"] = dict(n=4, d=2)

        def dangling_binding(d):
            d["editorial"]["items"]["shot-1-take"]["bindings"] = [
                dict(compositionId="main", nodeId="ghost")
            ]

        def shot_without_take(d):
            del d["editorial"]["items"]["shot-1-take"]

        def track_without_node(d):
            d["compositions"]["main"]["tracks"]["g.position"]["target"]["id"] = "ghost"

        def track_bad_path(d):
            d["compositions"]["main"]["tracks"]["g.position"]["target"]["path"] = (
                "/nowhere"
            )

        def keys_out_of_order(d):
            keys = d["compositions"]["main"]["tracks"]["g.opacity"]["keys"]
            keys[1]["time"] = keys[0]["time"]

        def undeclared_space(d):
            d["compositions"]["main"]["canvas"]["background"]["space"] = "acescg"

        def range_outside(d):
            d["compositions"]["main"]["nodes"]["box"]["range"]["duration"] = dict(
                n=9, d=1
            )

        def parent_cycle(d):
            d["compositions"]["main"]["nodes"]["g"]["parentId"] = "box"

        def orphan_root(d):
            d["compositions"]["main"]["passes"][0]["nodeIds"] = []

        def media_kind(d):
            d["assets"]["sprite"]["kind"] = "video"

        def missing_entry(d):
            d["entryCompositionId"] = "other"

        def observation_artifact(d):
            d["observations"] = dict(
                o=dict(
                    kind="property",
                    scope=dict(compositionId="main"),
                    metricUri="urn:x:y",
                    value=1.0,
                    unit="ratio",
                    method="m",
                    toolVersion="t",
                    artifactAssetId="ghost",
                    measuredAt="2026-10-17T00:00:00Z",
                )
            )

        def take_outside(d):
            d["editorial"]["items"]["shot-1-take"]["sourceRange"]["duration"] = dict(
                n=9, d=1
            )

        def shot_outside_parent(d):
            d["editorial"]["items"]["shot-1"]["range"]["duration"] = dict(n=9, d=1)

        self.assertIn("'title' is a required property", broken(missing_title))
        self.assertIn("not reduced", broken(unreduced))
        self.assertIn("binding does not resolve", broken(dangling_binding))
        self.assertIn("selected take", broken(shot_without_take))
        self.assertIn("target node missing", broken(track_without_node))
        self.assertIn("not a leaf", broken(track_bad_path))
        self.assertIn("strictly increase", broken(keys_out_of_order))
        self.assertIn("undeclared colour space", broken(undeclared_space))
        self.assertIn("outside the composition", broken(range_outside))
        self.assertIn("parent cycle", broken(parent_cycle))
        self.assertIn("root node is in no pass", broken(orphan_root))
        self.assertIn("not a image", broken(media_kind))
        self.assertIn("entryCompositionId", broken(missing_entry))
        self.assertIn("artifact asset missing", broken(observation_artifact))
        self.assertIn("outside the take composition", broken(take_outside))
        self.assertIn("outside its parent", broken(shot_outside_parent))
        self.assertIn("g", main["nodes"])

    def test_export_requires_a_finished_recreation(self):
        evidence = self.write_evidence(evidence_document())
        with self.assertRaises(RecreateError) as ctx:
            X.export_mcx(evidence, self.dir)
        self.assertEqual(ctx.exception.code, "recreation_missing")
        (self.dir / "recreate.scene.xml").write_text("<scene")
        (self.dir / "recreation.json").write_text("{}")
        self.clip([np.zeros((36, 64, 3), np.uint8)] * 2, name="recreate.mp4")
        with self.assertRaises(RecreateError) as ctx:
            X.export_mcx(evidence, self.dir)
        self.assertEqual(ctx.exception.code, "invalid_mcx")
        (self.dir / "recreate.scene.xml").write_text(
            self.SCENE.format(out=self.dir).replace(
                "<composition>", "<composition><blob/>"
            )
        )
        with self.assertRaises(RecreateError) as ctx:
            X.export_mcx(evidence, self.dir)
        self.assertEqual(ctx.exception.code, "invalid_mcx")
        (self.dir / "verify.json").write_text("not json")
        (self.dir / "recreate.scene.xml").write_text("<scene/>")
        with self.assertRaises(RecreateError) as ctx:
            X.export_mcx(evidence, self.dir)
        self.assertIn("verify.json", str(ctx.exception))

    def test_pipeline_export_carries_text_fonts_audio_and_observations(self):
        source = self.clip(self.motion_graphics(), audio=True)
        out = self.dir / "run"
        measure(source, 0, 3, "own", out)
        stub = PipelineTests.stub_engine(self, source)
        report = R.recreate(out / "evidence.json", source, out, stub, 0.9)
        self.assertEqual(report["mcx"], str(out / "recreate.mcx.json"))
        self.assertTrue(report["mcx_summary"]["valid"])
        self.assertEqual(report["mcx_summary"]["observations"], 0)
        self.assertEqual(
            stat.S_IMODE((out / "recreate.mcx.json").stat().st_mode), 0o600
        )
        V.verify(out / "evidence.json", out / "recreate.mp4", out, source)
        summary = X.export_mcx(out / "evidence.json", out, source, stub)
        document = json.loads((out / "recreate.mcx.json").read_text())
        self.assertEqual(X.validate_mcx(document), [])
        self.assertEqual(document["specVersion"], "1.0.0")
        main = document["compositions"]["main"]
        texts = {
            n["text"]["content"] for n in main["nodes"].values() if n["kind"] == "text"
        }
        self.assertEqual(texts, {"HELLO", "DONE"})
        style = next(iter(document["textStyles"].values()))
        font = document["assets"][style["fontAssetIds"][0]]
        self.assertEqual(font["kind"], "font")
        self.assertEqual(font["availability"], "available")
        self.assertEqual(len(font["sha256"]), 64)
        self.assertEqual(style["weight"], 700)
        self.assertEqual(main["audio"]["clips"]["voice-track"]["assetId"], "voice")
        self.assertEqual(document["assets"]["voice"]["kind"], "audio")
        self.assertEqual(document["deliveries"]["main"]["audio"]["codec"], "aac")
        self.assertEqual(document["assets"]["source-video"]["license"], "rights: own")
        observations = document["observations"]
        self.assertEqual(summary["observations"], len(observations))
        self.assertEqual(observations["ssim-all"]["artifactAssetId"], "render-artifact")
        self.assertEqual(observations["psnr-all"]["value"], 99.0)
        self.assertEqual(
            observations["ssim-shot-1"]["scope"], dict(editorialItemId="shot-1")
        )
        self.assertEqual(observations["cut-max-delta"]["value"], 0.0)
        self.assertIn("loudness-render", observations)
        items = document["editorial"]["items"]
        self.assertEqual(items["shot-1"]["selectedTakeId"], "shot-1-take")
        self.assertTrue(items["shot-1-take"]["label"].startswith("native recreation"))
        self.assertEqual(
            {t["name"] for t in document["production"]["tools"]}
            >= {"video-rea", "ffmpeg", "scene-render"},
            True,
        )

    def test_study_mode_export_has_no_source_material(self):
        source = self.clip(self.motion_graphics(), audio=True)
        out = self.dir / "run"
        measure(source, 0, 3, "third-party", out)
        R.recreate(
            out / "evidence.json",
            source,
            out,
            PipelineTests.stub_engine(self, source),
            0.9,
        )
        document = json.loads((out / "recreate.mcx.json").read_text())
        self.assertEqual(X.validate_mcx(document), [])
        kinds = {n["kind"] for n in document["compositions"]["main"]["nodes"].values()}
        self.assertEqual(kinds, {"shape"})
        self.assertNotIn("source-video", document["assets"])
        self.assertNotIn("audio", document["compositions"]["main"])
        self.assertNotIn("textStyles", document)
        self.assertIn("rights=third-party", document["production"]["notes"])
        serialized = json.dumps(document)
        self.assertNotIn("HELLO", serialized)
        self.assertNotIn("DONE", serialized)


if __name__ == "__main__":
    unittest.main()
