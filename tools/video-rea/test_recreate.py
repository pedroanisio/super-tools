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
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont
from PIL import features as pil_features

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


def luminance_factor(
    colour: Sequence[int], base: Sequence[int], tolerance: float = 1.0
) -> float | None:
    """The factor of FILL_LUMINANCE_FACTORS that scales `base` onto `colour`
    within `tolerance` per channel, or None when no factor does."""
    for factor in R.FILL_LUMINANCE_FACTORS:
        scaled = [min(255, round(b * factor)) for b in base]
        if max(abs(c - s) for c, s in zip(colour, scaled)) <= tolerance:
            return factor
    return None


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


def draw_spaced(
    image: Image.Image,
    xy: tuple[int, int],
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: tuple[int, int, int],
    spacing: float,
    features: list[str] | None = None,
) -> None:
    """Draw `text` with `spacing` extra pixels after each glyph (a plain run at zero)."""
    draw = ImageDraw.Draw(image)
    x, y = float(xy[0]), float(xy[1])
    kw: dict = dict(features=features) if features else {}
    if spacing == 0.0:
        draw.text((x, y), text, font=font, fill=fill, **kw)
        return
    for ch in text:
        draw.text((x, y), ch, font=font, fill=fill, **kw)
        x += font.getlength(ch, **kw) + spacing


def tabular_font() -> R.FontFile | None:
    """The first candidate family whose tabular figures differ from the proportional ones."""
    if not pil_features.check("raqm"):
        return None
    fonts = font_candidates()
    for family in R.FONT_FAMILIES:
        # The heaviest regular cut nearest semi-bold: hairline strokes make
        # the overlap score too noisy to tell the settings apart.
        for font in sorted(fonts, key=lambda f: abs(f.weight - 600)):
            if font.family != family:
                continue
            face = ImageFont.truetype(str(font.path), 40)
            if face.getlength("1111") != face.getlength("1111", features=["tnum"]):
                return font
    return None


TABULAR = tabular_font()


def fake_engine(
    directory: Path,
    offset: tuple[int, int] = (3, 5),
    width: int = 120,
    height: int = 30,
    blank: bool = False,
    silent: bool = False,
    heights: dict[str, int] | None = None,
    stroke_gain: float = 1.0,
) -> Path:
    """An engine whose `render` draws one rectangle of the text colour into the still.

    The rectangle sits `offset` pixels into the layer and is `width` plus the
    letter spacing over the text's gaps wide, so a seating pass can measure a
    placement and a spacing that the PIL preview does not predict. `heights`
    gives a family its own rectangle height, so two candidate fonts render
    differently. A `strokeWidth` on the asset grows the rectangle's height by
    `stroke_gain` times the width, centred, as the engine's centred text
    stroke thickens a stem by the stroke width. `validate` and `encode`
    behave as the shell stub does.
    """
    script = directory / "fake-engine.py"
    script.write_text(
        "import json, re, sys\n"
        "from PIL import Image, ImageDraw\n"
        "cmd = sys.argv[1]\n"
        "if cmd == 'validate':\n"
        "    print(json.dumps({'diagnostics': []})); sys.exit(0)\n"
        "if cmd != 'render':\n"
        "    sys.exit(2)\n"
        f"if {silent!r}:\n"
        "    print('{}'); sys.exit(0)\n"
        "scene, out = sys.argv[2], sys.argv[sys.argv.index('-o') + 1]\n"
        "doc = open(scene).read()\n"
        'found = re.search(r\'letterSpacing="([^"]+)"\', doc)\n'
        "spacing = float(found[1]) if found else 0.0\n"
        'text = re.search(r\' text="([^"]*)"\', doc)[1]\n'
        "colour = re.search(r' color=\"#([0-9a-f]{6})\"', doc)[1]\n"
        "background = re.search(r' background=\"#([0-9a-f]{6})\"', doc)[1]\n"
        "rgb = lambda h: tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))\n"
        "margin = int(re.search(r'<layer [^>]*x=\"(\\d+)\"', doc)[1])\n"
        "w = int(re.search(r'<project width=\"(\\d+)\"', doc)[1])\n"
        "h = int(re.search(r'<project [^>]*height=\"(\\d+)\"', doc)[1])\n"
        "image = Image.new('RGB', (w, h), rgb(background))\n"
        'family = re.search(r\' font="([^"]*)"\', doc)[1]\n'
        f"box_h = ({heights or {}}).get(family, {height})\n"
        'stroke = re.search(r\' strokeWidth="([^"]+)"\', doc)\n'
        f"grow = int({stroke_gain} * float(stroke[1]) + 0.5) if stroke else 0\n"
        "box_h += grow\n"
        f"if not {blank!r}:\n"
        f"    box_w = {width} + spacing * (len(text) - 1)\n"
        f"    x0, y0 = margin + {offset[0]}, margin + {offset[1]} - grow // 2\n"
        "    ImageDraw.Draw(image).rectangle([x0, y0, x0 + box_w - 1, y0 + box_h - 1], fill=rgb(colour))\n"
        "image.save(out)\n"
        "print(json.dumps({'result': {'stub': True}}))\n"
    )
    wrapper = directory / "fake-engine.sh"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    wrapper.chmod(0o700)
    return wrapper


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

    def test_shape_geometry_and_stroke_are_typed(self):
        # V1g-a shape findings carry the measured outline (rectangle,
        # rounded_rectangle with radius_px, ellipse, polygon with points) and an
        # optional stroke (width_px, colour). Both are optional and both are
        # validated: a shape with an unknown outline or a negative width is
        # evidence the author cannot act on.
        document = evidence_document()
        shape = next(f for f in document["findings"] if f["kind"] == "shape")
        ev = load_evidence(self.write_evidence(document))
        self.assertIsNone(ev.tracks[0].geometry)
        self.assertIsNone(ev.tracks[0].stroke)
        shape["value"]["geometry"] = dict(type="rounded_rectangle", radius_px=7.0)
        shape["value"]["stroke"] = dict(width_px=4, colour=[17.5, 12.0, 17.5])
        ev = load_evidence(self.write_evidence(document))
        self.assertEqual(
            ev.tracks[0].geometry, R.Geometry("rounded_rectangle", 7.0, ())
        )
        self.assertEqual(ev.tracks[0].stroke, R.Stroke(4.0, (18, 12, 18)))
        shape["value"]["geometry"] = dict(
            type="polygon", points=[[10, 10], [15, 10], [12, 15]]
        )
        ev = load_evidence(self.write_evidence(document))
        assert ev.tracks[0].geometry is not None
        self.assertEqual(
            ev.tracks[0].geometry.points, ((10.0, 10.0), (15.0, 10.0), (12.0, 15.0))
        )
        bad_geometry = (
            dict(type="blob"),
            dict(type="rounded_rectangle", radius_px=-1),
            dict(type="rounded_rectangle", radius_px="wide"),
            dict(type="polygon", points=[[0, 0], [1, 1]]),
            dict(type="polygon", points=[[0, 0, 0], [1, 1], [2, 2]]),
            "rectangle",
        )
        for bad in bad_geometry:
            shape["value"]["geometry"] = bad
            with self.assertRaises(RecreateError, msg=repr(bad)) as ctx:
                load_evidence(self.write_evidence(document))
            self.assertEqual(ctx.exception.code, "invalid_evidence")
        shape["value"]["geometry"] = dict(type="rectangle")
        bad_stroke = (
            dict(width_px=-1, colour=[0, 0, 0]),
            dict(width_px=2),
            dict(width_px="thin", colour=[0, 0, 0]),
            3,
        )
        for bad in bad_stroke:
            shape["value"]["stroke"] = bad
            with self.assertRaises(RecreateError, msg=repr(bad)) as ctx:
                load_evidence(self.write_evidence(document))
            self.assertEqual(ctx.exception.code, "invalid_evidence")

    def test_sprite_occupancy_is_typed(self):
        # A sprite finding's evidence.metric.occupancy is the share of its box
        # the sprite's mask covers; study mode paints the envelope at it.
        ev = load_evidence(self.write_evidence(evidence_document()))
        self.assertIsNone(ev.tracks[1].occupancy)
        document = evidence_document()
        document["findings"][7]["evidence"] = dict(metric=dict(occupancy=0.1))
        ev = load_evidence(self.write_evidence(document))
        self.assertEqual(ev.tracks[1].occupancy, 0.1)
        for bad in (1.5, -0.1, "dense", float("nan")):
            document = evidence_document()
            document["findings"][7]["evidence"] = dict(metric=dict(occupancy=bad))
            with self.assertRaises(RecreateError) as caught:
                load_evidence(self.write_evidence(document))
            self.assertEqual(caught.exception.code, "invalid_evidence", bad)

    def test_sprite_uniform_is_typed(self):
        # A sprite finding's evidence.metric.uniform is the share of its
        # pixels within a few levels of its median colour: 1 is a flat solid
        # with its own edge, near 0 is texture or line art.
        ev = load_evidence(self.write_evidence(evidence_document()))
        self.assertIsNone(ev.tracks[1].uniform)
        document = evidence_document()
        document["findings"][7]["evidence"] = dict(metric=dict(uniform=0.75))
        ev = load_evidence(self.write_evidence(document))
        self.assertEqual(ev.tracks[1].uniform, 0.75)
        for bad in (1.5, -0.1, "flat", float("nan")):
            document = evidence_document()
            document["findings"][7]["evidence"] = dict(metric=dict(uniform=bad))
            with self.assertRaises(RecreateError) as caught:
                load_evidence(self.write_evidence(document))
            self.assertEqual(caught.exception.code, "invalid_evidence", bad)

    def test_shape_fill_and_texture_are_typed(self):
        # V1g-c panel findings carry fill "textured" and the per-channel
        # texture_std of their pixels; both are optional, a shape without them
        # is flat, and an unknown fill or a malformed deviation is evidence
        # the author cannot act on.
        document = evidence_document()
        shape = next(f for f in document["findings"] if f["kind"] == "shape")
        ev = load_evidence(self.write_evidence(document))
        self.assertEqual(ev.tracks[0].fill, "flat")
        self.assertIsNone(ev.tracks[0].texture)
        shape["value"]["fill"] = "textured"
        shape["value"]["texture_std"] = [17.7, 17.2, 18.0]
        ev = load_evidence(self.write_evidence(document))
        self.assertEqual(ev.tracks[0].fill, "textured")
        self.assertEqual(ev.tracks[0].texture, (17.7, 17.2, 18.0))
        for bad in (
            {"fill": "noise"},
            {"texture_std": [1, 2]},
            {"texture_std": [-1, 0, 0]},
        ):
            shape["value"].update(fill="textured", texture_std=[1, 1, 1])
            shape["value"].update(bad)
            with self.assertRaises(RecreateError, msg=repr(bad)) as ctx:
                load_evidence(self.write_evidence(document))
            self.assertEqual(ctx.exception.code, "invalid_evidence")

    def test_gradual_transitions_are_typed_and_validated(self):
        # measure reports a dissolve or wipe inside a shot as a gradual
        # transition; recreate reads it as a background change at that time.
        document = evidence_document()
        shot = [f for f in document["findings"] if f["kind"] == "shot"][1]
        ev = load_evidence(self.write_evidence(document))
        self.assertEqual(ev.shots[1].transitions, ())
        shot["value"]["gradual_transitions"] = [
            dict(t0=1.25, t1=1.5, type="possible wipe / dissolve")
        ]
        ev = load_evidence(self.write_evidence(document))
        self.assertEqual(
            ev.shots[1].transitions,
            (R.Transition(1.25, 1.5, "possible wipe / dissolve"),),
        )
        bad_lists = (
            [dict(t0=1.5, t1=1.25, type="x")],
            [dict(t0=0.5, t1=1.5, type="x")],
            [dict(t0=1.25, t1=2.5, type="x")],
            [dict(t0="late", t1=1.5, type="x")],
            [dict(t0=1.25, t1=1.5, type="x"), dict(t0=1.4, t1=1.8, type="x")],
            [dict(t0=1.25, t1=1.5)],
            "dissolve",
        )
        for bad in bad_lists:
            shot["value"]["gradual_transitions"] = bad
            with self.assertRaises(RecreateError, msg=repr(bad)) as ctx:
                load_evidence(self.write_evidence(document))
            self.assertEqual(ctx.exception.code, "invalid_evidence")

    def test_transition_progress_follows_the_measured_frame_change(self):
        # measure scores every frame by its change from the previous frame
        # (evidence.metric.scores on the shot). Inside a gradual transition the
        # cumulative change is the transition's progress: a dissolve that
        # happens in the middle third of its measured window is keyed there,
        # not spread linearly over the whole window.
        document = evidence_document()
        shot = [f for f in document["findings"] if f["kind"] == "shot"][1]
        shot["value"]["gradual_transitions"] = [
            dict(t0=1.25, t1=1.5, type="possible wipe / dissolve")
        ]
        scores = [
            dict(t=1.2, score=0.5),
            dict(t=1.25, score=0.1),
            dict(t=1.3, score=0.2),
            dict(t=1.35, score=0.0),
            dict(t=1.4, score=0.6),
            dict(t=1.45, score=0.2),
            dict(t=1.5, score=0.0),
            dict(t=1.55, score=0.9),
        ]
        shot["evidence"] = dict(metric=dict(scores=scores))
        ev = load_evidence(self.write_evidence(document))
        (transition,) = ev.shots[1].transitions
        # The score at 1.25 is the change into the first transition frame
        # from the frame before the transition: it is not progress.
        self.assertEqual(
            transition.progress,
            ((1.25, 0.0), (1.3, 0.2), (1.35, 0.2), (1.4, 0.8), (1.45, 1.0), (1.5, 1.0)),
        )
        self.assertEqual(
            R.transition_progress(((1.3, 0.2), (1.4, 0.6)), 1.25, 1.5),
            ((1.25, 0.0), (1.3, 0.25), (1.4, 1.0), (1.5, 1.0)),
        )
        # No change inside the window, or no scores at all, is a linear fade.
        self.assertEqual(R.transition_progress(((1.3, 0.0),), 1.25, 1.5), ())
        self.assertEqual(R.transition_progress((), 1.25, 1.5), ())
        del shot["evidence"]
        ev = load_evidence(self.write_evidence(document))
        self.assertEqual(ev.shots[1].transitions[0].progress, ())
        for bad in (
            "scores",
            [1.0],
            [dict(t="late", score=0.1)],
            [dict(t=1.3, score=-0.1)],
            [dict(t=1.3, score="high")],
            [dict(t=1.3)],
        ):
            shot["evidence"] = dict(metric=dict(scores=bad))
            with self.assertRaises(RecreateError, msg=repr(bad)) as ctx:
                load_evidence(self.write_evidence(document))
            self.assertEqual(ctx.exception.code, "invalid_evidence")

    def test_inversions_are_typed_and_validated(self):
        # V1g-e: measure reports a frame whose colours are the negative of its
        # neighbours (a lighting flash) as an inversion of the shot, one entry
        # per frame with the mean absolute error of the negative match.
        document = evidence_document()
        shot = [f for f in document["findings"] if f["kind"] == "shot"][1]
        ev = load_evidence(self.write_evidence(document))
        self.assertEqual(ev.shots[1].inversions, ())
        shot["value"]["inversions"] = [
            dict(t0=1.25, t1=1.3333, mae=0.8),
            dict(t0=1.3333, t1=1.4167, mae=1.5),
        ]
        ev = load_evidence(self.write_evidence(document))
        self.assertEqual(
            ev.shots[1].inversions,
            (R.Inversion(1.25, 1.3333, 0.8), R.Inversion(1.3333, 1.4167, 1.5)),
        )
        bad_lists = (
            [dict(t0=1.3, t1=1.25, mae=0.8)],
            [dict(t0=0.5, t1=1.25, mae=0.8)],
            [dict(t0=1.9, t1=2.5, mae=0.8)],
            [dict(t0="late", t1=1.3, mae=0.8)],
            [dict(t0=1.25, t1=1.3, mae=-0.1)],
            [dict(t0=1.25, t1=1.3, mae=float("nan"))],
            [dict(t0=1.25, t1=1.3)],
            [dict(t0=1.25, t1=1.4, mae=0.8), dict(t0=1.3, t1=1.5, mae=0.8)],
            "flash",
        )
        for bad in bad_lists:
            shot["value"]["inversions"] = bad
            with self.assertRaises(RecreateError, msg=repr(bad)) as ctx:
                load_evidence(self.write_evidence(document))
            self.assertEqual(ctx.exception.code, "invalid_evidence")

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

    def test_background_reports_the_mean_colour_outside_exclusions(self):
        # A textured frame has no background colour. Three equal bands keep
        # every colour under the flat share; the mean is taken outside the
        # measured elements.
        frame = np.zeros((40, 60, 3), np.uint8)
        frame[:, :20] = (10, 20, 30)
        frame[:, 20:40] = (50, 60, 70)
        frame[:, 40:] = (90, 100, 110)
        frame[5:15, 5:15] = (250, 250, 250)
        excluded = background(frame, [Box(5, 5, 10, 10)])
        # 700 + 800 + 800 band pixels remain; the white block counts only when
        # nothing is excluded.
        self.assertEqual(excluded.mean, (52, 62, 72))
        self.assertEqual(background(frame).mean, (60, 70, 79))
        self.assertFalse(excluded.flat)

    def test_background_fill_is_the_candidate_that_agrees_with_the_frame(self):
        # The flat stand-in is whichever of the dominant and the mean colour
        # scores higher against the frame by the SSIM verify uses. Neither wins
        # everywhere: fixture3's curtain shot (largest bin: the black floor)
        # wants the mean, its bright backdrop with a dark subject wants the
        # dominant colour.
        curtain = np.zeros((72, 128, 3), np.uint8)
        folds = (np.sin(np.arange(128) / 3.0) * 30 + 150).astype(np.uint8)
        thirty = np.full(128, 30, np.uint8)
        curtain[:48] = np.stack([folds, thirty, thirty], -1)[None]
        curtain[48:] = (13, 12, 13)
        bg = background(curtain)
        self.assertEqual((bg.colour, bg.mean), ((13, 12, 13), (104, 24, 24)))
        # The chosen candidate is then refined in luminance (see choose_fill).
        self.assertEqual(luminance_factor(bg.fill, bg.mean), 1.1)
        self.assertIsNone(luminance_factor(bg.fill, bg.colour))
        backdrop = np.full((72, 128, 3), (238, 229, 216), np.uint8)
        backdrop[:, 30:100] = np.random.default_rng(0).integers(
            20, 120, (72, 70, 3), dtype=np.uint8
        )
        bg = background(backdrop)
        self.assertFalse(bg.flat)
        self.assertEqual(bg.colour, (238, 229, 216))
        self.assertEqual(luminance_factor(bg.fill, bg.colour), 0.9)
        self.assertIsNone(luminance_factor(bg.fill, bg.mean or (0, 0, 0)))
        flat = np.full((40, 60, 3), (200, 210, 220), np.uint8)
        flat[5:15, 5:25] = (10, 10, 10)
        self.assertEqual(background(flat).fill, (200, 210, 220))
        # A Background built without a frame falls back to its colour.
        self.assertEqual(Background((1, 2, 3), 0.2).fill, (1, 2, 3))
        # The candidates come from the sampled frame, the choice from the
        # frames the stand-in has to cover: a segment that starts at the end of
        # a dissolve is judged on what follows, not on the fading frame.
        later = np.full((72, 128, 3), (146, 142, 136), np.uint8)
        bg = background(backdrop, against=[later, later])
        self.assertEqual((bg.colour, bg.fill), ((238, 229, 216), (146, 142, 136)))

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

    def test_vectorize_traces_a_cutout_into_bounded_colour_path_layers(self):
        image = np.zeros((16, 20, 4), np.uint8)
        image[2:14, 2:10] = (200, 20, 20, 255)
        image[5:11, 4:8] = (0, 0, 0, 0)  # a hole
        image[3:13, 12:18] = (20, 20, 220, 255)
        layers = R.vectorize(image)
        self.assertTrue(1 <= len(layers) <= R.MAX_SPRITE_COLOURS)
        colours = {layer.colour for layer in layers}
        self.assertTrue(any(c[0] > 150 and c[2] < 80 for c in colours), colours)
        self.assertTrue(any(c[2] > 150 and c[0] < 80 for c in colours), colours)
        for layer in layers:
            self.assertTrue(layer.path.startswith("M"), layer.path)
            self.assertTrue(layer.path.endswith("Z"), layer.path)
            numbers = [
                float(v)
                for v in layer.path.replace("M", " ")
                .replace("L", " ")
                .replace("Z", " ")
                .split()
            ]
            self.assertTrue(all(0 <= v <= 20 for v in numbers), layer.path)
        red = next(layer for layer in layers if layer.colour[0] > 150)
        self.assertGreaterEqual(red.path.count("M"), 2, "the hole is a second subpath")
        traced = R.rasterize(layers, 20, 16)
        self.assertGreater(ssim_gray(traced, image[..., :3]), 0.9)
        self.assertEqual(R.vectorize(np.zeros((4, 4, 4), np.uint8)), [])

    def test_procedural_background_fits_a_gradient_and_vectorizes_the_rest(self):
        frame = np.zeros((36, 64, 3), np.uint8)
        frame[..., 0] = np.linspace(20, 220, 36)[:, None]
        frame[..., 1] = 40
        frame[..., 2] = np.linspace(220, 20, 36)[:, None]
        fit = R.procedural_background(frame)
        self.assertEqual(fit.axis, "y")
        self.assertGreaterEqual(len(fit.stops), 2)
        self.assertLess(fit.stops[0][1][0], fit.stops[-1][1][0])
        self.assertEqual(fit.layers, [])
        self.assertEqual(fit.scale, 1)
        blocked = frame.copy()
        blocked[8:20, 30:50] = (250, 250, 250)
        fit = R.procedural_background(blocked)
        self.assertTrue(fit.layers)
        self.assertLessEqual(len(fit.layers), R.BACKGROUND_COLOURS)
        for layer in fit.layers:
            self.assertGreater(min(layer.colour), 200, layer.colour)
            for polygon in R._subpaths(layer.path):
                self.assertTrue(
                    (polygon[:, 0] >= 29).all() and (polygon[:, 0] <= 51).all()
                )
                self.assertTrue(
                    (polygon[:, 1] >= 7).all() and (polygon[:, 1] <= 21).all()
                )
        self.assertGreater(ssim_gray(R.render_background(fit, 64, 36), blocked), 0.9)
        horizontal = np.ascontiguousarray(np.transpose(frame, (1, 0, 2)))
        self.assertEqual(R.procedural_background(horizontal).axis, "x")
        # A 1080p photographic frame is traced at half resolution (540 rows:
        # on argon's document photo 540 rows and 24 colours scored 0.8818
        # against 0.8686 for 270 rows and 12 colours, and full resolution
        # scored below 540), speckle-free, into at most BACKGROUND_COLOURS
        # layers that still resemble it.
        rng = np.random.default_rng(7)
        smooth = cv2.GaussianBlur(
            rng.random((1080, 1920, 3)).astype(np.float32), (0, 0), 32
        )
        smooth = (smooth - smooth.min()) / (smooth.max() - smooth.min())
        photo = np.clip(smooth * 255 + rng.normal(0, 6, smooth.shape), 0, 255).astype(
            np.uint8
        )
        fit = R.procedural_background(photo)
        self.assertEqual(fit.scale, 2)
        self.assertEqual(R.BACKGROUND_COLOURS, 24)
        self.assertLessEqual(len(fit.layers), R.BACKGROUND_COLOURS)

        def mae(a: np.ndarray, b: np.ndarray) -> float:
            return float(np.abs(a.astype(np.float32) - b.astype(np.float32)).mean())

        flat = np.full_like(photo, photo.mean(axis=(0, 1)).astype(np.uint8))
        self.assertLess(
            mae(R.render_background(fit, 1920, 1080), photo), 0.6 * mae(flat, photo)
        )
        self.assertLess(sum(len(layer.path) for layer in fit.layers), 1_600_000)

    def test_procedural_background_traces_local_detail_as_translucent_layers(self):
        # A document's print sits within BACKGROUND_DISTANCE of the gradient,
        # so the posterized layers never see it; the detail layers trace the
        # grey high-pass at full resolution into translucent black and white
        # whose alpha reproduces the frame over the base.
        frame = np.full((120, 160, 3), 150, np.uint8)
        for y in range(20, 100, 8):
            frame[y : y + 2, 20:140] = 135
        frame[60:62, 20:140] = 170
        fit = R.procedural_background(frame)
        self.assertEqual(fit.layers, [])
        self.assertTrue(fit.detail)
        for layer in fit.detail:
            self.assertIn(layer.colour, [(0, 0, 0), (255, 255, 255)])
            self.assertTrue(0.0 < layer.alpha <= 1.0, layer.alpha)
        plain = R.render_background(
            R.BackgroundFit(fit.axis, fit.stops, [], fit.scale), 160, 120
        )
        self.assertGreater(
            ssim_gray(R.render_background(fit, 160, 120), frame),
            ssim_gray(plain, frame) + 0.1,
        )
        self.assertEqual(R.DETAIL_RADIUS, 3.0)
        self.assertEqual(R.procedural_background(np.full_like(frame, 150)).detail, [])

    def test_soften_is_a_gaussian_of_the_given_sigma(self):
        canvas = np.zeros((41, 41, 3), np.uint8)
        canvas[:, 20] = 255
        soft = R.soften(canvas, 2.0)
        row = soft[20, :, 0].astype(np.float64)
        x = np.arange(41)
        centre = (row * x).sum() / row.sum()
        sigma = float(np.sqrt(((x - centre) ** 2 * row).sum() / row.sum()))
        self.assertAlmostEqual(sigma, 2.0, delta=0.1)
        self.assertAlmostEqual(row.sum(), 255.0, delta=3.0, msg="energy is kept")
        np.testing.assert_array_equal(R.soften(canvas, 0.0), canvas)

    def test_detail_layers_are_fitted_over_the_softened_base(self):
        # The engine blurs the posterized layers by BACKGROUND_SOFTEN cells, so
        # the detail alphas are fitted over that softened base, not the crisp
        # painting: at a traced edge the blur is what the detail corrects.
        frame = np.full((120, 160, 3), 150, np.uint8)
        frame[30:90, 30:70] = 40
        for y in range(20, 100, 8):
            frame[y : y + 2, 80:140] = 135
        fit = R.procedural_background(frame)
        self.assertTrue(fit.layers, "the dark block is a traced layer")
        self.assertTrue(fit.detail)
        crisp = R.render_background(
            R.BackgroundFit(fit.axis, fit.stops, fit.layers, fit.scale), 160, 120
        )
        keep = np.ones((120, 160), bool)
        softened = R.soften(crisp, R.BACKGROUND_SOFTEN * fit.scale)
        expected = R.detail_layers(frame, softened, keep)
        self.assertEqual(
            [(d.colour, d.alpha) for d in fit.detail],
            [(d.colour, d.alpha) for d in expected],
        )
        over_crisp = R.detail_layers(frame, crisp, keep)
        self.assertNotEqual(
            [d.alpha for d in fit.detail], [d.alpha for d in over_crisp]
        )

    def test_paint_blends_translucent_layers_over_the_canvas(self):
        canvas = np.full((16, 20, 3), 128, np.uint8)
        layer = R.VectorLayer("M2 2 L18 2 L18 14 L2 14 Z", (255, 255, 255), 192, 0.5)
        R._paint(canvas, [layer], 1.0)
        self.assertEqual(tuple(canvas[8, 10]), (192, 192, 192))
        self.assertEqual(tuple(canvas[0, 0]), (128, 128, 128))
        self.assertEqual(R.VectorLayer("M0 0 L1 0 L1 1 Z", (0, 0, 0), 1).alpha, 1.0)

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

    def test_display_and_narrow_cuts_of_the_families_are_candidates(self):
        # A title face is often the display cut of a text face, and a caption
        # the narrow one; fontconfig lists them as families of their own.
        for family in (
            "Inter Display",
            "Noto Sans Display",
            "Noto Serif Display",
            "Open Sans Condensed",
            "Liberation Sans Narrow",
            "Montserrat Alternates",
        ):
            self.assertIn(family, R.FONT_FAMILIES)
        listing = (
            b"/x/D.otf: Inter Display,Inter Display Black:style=Black,Regular\n"
            b"/x/E.ttf: Open Sans Condensed:style=Bold\n"
            b"/x/F.ttf: Liberation Sans Narrow:style=Regular\n"
            b"/x/G.ttf: Open Sans:style=Condensed Bold\n"
        )
        with patch.object(R, "_run", return_value=listing):
            fonts = font_candidates()
        self.assertEqual(
            [(f.family, f.weight) for f in fonts],
            [
                ("Inter Display", 900),
                ("Liberation Sans Narrow", 400),
                ("Open Sans Condensed", 700),
            ],
            "a condensed style of a regular family is still not a candidate",
        )
        installed = {f.family for f in font_candidates()}
        if "Inter Display" in {
            line.split(",")[0].strip()
            for line in R._run(["fc-list", ":", "family"]).decode().splitlines()
        }:
            self.assertIn("Inter Display", installed)

    def test_text_with_control_characters_is_not_plausible(self):
        box = R.Box(0, 0, 40, 10)
        self.assertTrue(R.plausible_text("hello", box))
        for junk in ("ab\tcd", "ab\ncd", "ab\x00cd", "level\tconf\ttext\n5\t96"):
            self.assertFalse(R.plausible_text(junk, box), repr(junk))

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

    def test_match_font_fits_the_letter_spacing_within_a_bound(self):
        # A caption set with tracking is wider than the face's natural setting;
        # the match carries the per-glyph spacing that reproduces the measured
        # width, but only within TEXT_SPACING_LIMIT em: beyond it the box does
        # not describe the text and the natural setting is kept.
        font = ImageFont.truetype(BOLD, 40)
        candidates = [
            f
            for f in font_candidates()
            if f.family == "DejaVu Sans" and f.weight == 700
        ]
        for spacing, expected in ((0.0, 0.0), (6.0, 6.0), (40.0, 0.0)):
            image = Image.new("RGB", (520, 80), (240, 240, 240))
            draw_spaced(image, (10, 10), "HELLO", font, (10, 10, 10), spacing)
            match = match_font(np.array(image), "HELLO", (10, 10, 10), candidates)
            self.assertIsNotNone(match.font, spacing)
            self.assertAlmostEqual(match.size, 40, delta=3)
            self.assertAlmostEqual(match.letter_spacing, expected, delta=1.5)
            self.assertEqual(match.features, "")
            if spacing == 6.0:
                self.assertGreater(match.score, 0.7)
                self.assertAlmostEqual(match.origin_x, 10, delta=2)
        self.assertEqual(R.TEXT_SPACING_LIMIT, 0.25)

    @unittest.skipUnless(TABULAR, "no installed candidate font has tabular figures")
    def test_match_font_detects_tabular_figures(self):
        assert TABULAR is not None
        face = ImageFont.truetype(str(TABULAR.path), 40)
        for features, expected in ((["tnum"], "tnum"), (None, "")):
            image = Image.new("RGB", (400, 80), (240, 240, 240))
            draw_spaced(image, (10, 10), "11.11%", face, (10, 10, 10), 0.0, features)
            match = match_font(np.array(image), "11.11%", (10, 10, 10), [TABULAR])
            self.assertEqual(match.features, expected, features)
            self.assertAlmostEqual(match.letter_spacing, 0.0, delta=1.0)
        # Letters have no figure variants, so no feature is tried for them.
        self.assertEqual(R.text_feature_options("HELLO"), ("",))
        self.assertEqual(R.text_feature_options("7 of 9"), ("", "tnum"))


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

    def build(
        self,
        rights: str,
        modes: list[str],
        allow_raster: bool = False,
        shape_value: dict | None = None,
        source: Path | None = None,
        sprite: dict | None = None,
        shot_value: dict | None = None,
    ) -> tuple[str, R.Author, Plan]:
        source = source or self.source()
        document = evidence_document(rights=rights, source=str(source))
        if shot_value is not None:
            shot = [f for f in document["findings"] if f["kind"] == "shot"][1]
            shot["value"].update(shot_value)
        if shape_value is not None:
            shape = next(f for f in document["findings"] if f["kind"] == "shape")
            shape["value"].update(shape_value)
        if sprite is not None:
            finding = next(f for f in document["findings"] if f["kind"] == "sprite")
            finding.update(sprite)
        document["findings"][8]["value"]["streams"] = [
            dict(index=1, codec_type="audio")
        ]
        ev = load_evidence(self.write_evidence(document))
        author = R.Author(
            ev,
            self.dir / "out",
            fonts=[f for f in font_candidates() if f.family == "DejaVu Sans"][:2],
            allow_raster=allow_raster,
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
            'shape="path"',
            "vectorized sprite",
            "<captionTrack",
            "<audioTrack",
            "<animate ",
        ):
            self.assertIn(tag, xml, tag)
        self.assertNotIn("<video", xml)
        self.assertNotIn("<image", xml)
        self.assertIn('text="HI"', xml)
        self.assertIn('text="YO"', xml)
        self.assertIn('fill="#c80a0a80"', xml)
        self.assertEqual([p.elements for p in plan.shots], [4, 3])
        self.assertEqual(len(author.font_matches), 1, "one font per text track")
        self.assertEqual(author.font_matches[0]["runs"], 2)
        self.assertEqual(author.raster_assets, 0)
        self.assertFalse(list((self.dir / "out").glob("assets/*.png")))
        self.assertEqual(
            stat.S_IMODE((self.dir / "out/assets/audio.wav").stat().st_mode), 0o600
        )

    def test_screen_space_elements_stay_outside_the_camera_group(self):
        """Measured boxes are frame pixels: only the background rides the camera."""
        xml, _, _ = self.build("own", ["native", "native"])
        root = ET.fromstring(xml)
        camera = root.find(".//group[@id='s1-camera']")
        assert camera is not None
        self.assertIsNotNone(camera.find(".//animate[@property='scaleX']"))
        under_camera = {n.get("name") for n in camera.iter()} - {None}
        self.assertIn("background", under_camera)
        screen = {"measured panel", "measured shape", "vectorized sprite"}
        self.assertEqual(under_camera & screen, set())
        self.assertFalse([n for n in camera.iter("layer")], "text rides the frame")
        comp = root.find(".//composition")
        assert comp is not None
        names = [n.get("name") for n in comp]
        after_camera = names[names.index("shot 1 camera") + 1 :]
        for name in screen:
            self.assertIn(name, after_camera, name)
        self.assertTrue(any(n.tag == "layer" for n in comp), "text layer in the comp")

    def shape_node(self, xml: str) -> ET.Element:
        node = ET.fromstring(xml).find(".//shape[@name='measured shape']")
        assert node is not None
        return node

    def test_measured_geometry_authors_native_primitives(self):
        # A measured outline is authored as the engine's own primitive, not as
        # a plain rectangle: rounded cards keep their radius and their outline
        # as an inside stroke (the measured box is the outer bound), ellipses
        # are ellipses, polygons are a closed path in box coordinates.
        xml, _, _ = self.build(
            "own",
            ["native", "native"],
            shape_value=dict(
                geometry=dict(type="rounded_rectangle", radius_px=2.5),
                stroke=dict(width_px=1, colour=[17, 12, 17]),
            ),
        )
        node = self.shape_node(xml)
        self.assertEqual(node.get("shape"), "rounded-rect")
        self.assertEqual(node.get("radius"), "2.5")
        self.assertEqual(node.get("stroke"), "#110c11")
        self.assertEqual(node.get("strokeWidth"), "1")
        self.assertEqual(node.get("strokePosition"), "inside")
        self.assertEqual(node.get("fill"), "#0000ff")
        self.assertEqual(
            {a.get("property") for a in node.findall("animate")}, {"width", "height"}
        )
        xml, _, _ = self.build(
            "third-party",
            ["native", "native"],
            shape_value=dict(geometry=dict(type="ellipse")),
        )
        node = self.shape_node(xml)
        self.assertEqual(node.get("shape"), "ellipse")
        self.assertIsNone(node.get("stroke"))
        xml, _, _ = self.build(
            "own",
            ["native", "native"],
            shape_value=dict(
                geometry=dict(type="polygon", points=[[10, 10], [15, 10], [12, 15]]),
                keys=[dict(t=1.0, box=[10, 10, 5, 5]), dict(t=1.5, box=[10, 10, 5, 5])],
            ),
        )
        node = self.shape_node(xml)
        self.assertEqual(node.get("shape"), "path")
        self.assertEqual(node.get("path"), "M0 0 L5 0 L2 5 Z")
        self.assertEqual((node.get("x"), node.get("y")), ("10", "10"))
        # A traced polygon of constant size and place has nothing to animate;
        # its path is the outline.
        self.assertEqual(node.findall("animate"), [])
        xml, _, _ = self.build(
            "own",
            ["native", "native"],
            shape_value=dict(geometry=dict(type="rectangle")),
        )
        self.assertEqual(self.shape_node(xml).get("shape"), "rect")

    def textured_source(self) -> Path:
        """The build's clip with a panel at [8, 6, 40, 20] in its second shot: a
        vertical ramp from dark to light with a red block that no ramp fits."""
        frames = []
        for i in range(24):
            frame = np.full((36, 64, 3), (120, 120, 120), np.uint8)
            if i >= 12:
                frame[:] = (30, 30, 30)
                ramp = np.linspace(40, 200, 20).round().astype(np.uint8)
                frame[6:26, 8:48] = ramp[:, None, None]
                frame[10:14, 12:20] = (255, 0, 0)
            frames.append(frame)
        return self.clip(frames, audio=True)

    def test_textured_panels_are_fitted_gradients_with_traced_layers(self):
        # A V1g-c panel is a photograph or a curtain: one colour misses it.
        # The panel's pixels at its largest key are fitted as a background is,
        # a one-axis gradient paint on the shape itself plus the colour
        # layers traced from what the gradient misses, in a group at the
        # panel's origin that moves with it; nothing is a copy of the source.
        panel = dict(
            fill="textured",
            texture_std=[46.0, 46.0, 46.0],
            colour=[120, 120, 120],
            keys=[dict(t=1.0, box=[8, 6, 40, 20]), dict(t=1.5, box=[8, 6, 40, 20])],
        )
        xml, _, _ = self.build(
            "own",
            ["native", "native"],
            shape_value=panel,
            source=self.textured_source(),
        )
        root = ET.fromstring(xml)
        node = self.shape_node(xml)
        self.assertEqual(node.get("fill"), "url(#s2-shape1-paint)")
        paint = root.find(".//linearGradient[@id='s2-shape1-paint']")
        assert paint is not None
        self.assertEqual((paint.get("x2"), paint.get("y2")), ("0", "1"), "ramp axis")
        stops = paint.findall("stop")
        self.assertEqual(len(stops), R.GRADIENT_STOPS)
        first, last = (int(st.get("color")[1:3], 16) for st in (stops[0], stops[-1]))
        self.assertLess(first, 90)
        self.assertGreater(last, 150)
        clip = root.find(".//group[@id='s2-shape1-clip']")
        assert clip is not None
        self.assertEqual(clip.get("clip"), "true")
        self.assertEqual(
            tuple(clip.get(a) for a in ("x", "y", "width", "height")),
            ("8", "6", "40", "20"),
        )
        comp = root.find(".//composition")
        assert comp is not None
        order = [child.get("id") for child in comp]
        self.assertLess(
            order.index("s2-shape1"),
            order.index("s2-shape1-clip"),
            "the traced layers paint over the gradient, so they follow the shape",
        )
        group = clip.find("group[@id='s2-shape1-layers']")
        assert group is not None, "the layers sit inside the clip group"
        self.assertEqual((group.get("x"), group.get("y")), ("0", "0"))
        self.assertEqual(
            (group.get("start"), group.get("end")), (node.get("start"), node.get("end"))
        )
        layers = group.findall("shape")
        self.assertTrue(layers, "the red block is traced")
        reds = [int(sh.get("fill")[1:3], 16) for sh in layers]
        greens = [int(sh.get("fill")[3:5], 16) for sh in layers]
        self.assertTrue(any(r > 150 and g < 60 for r, g in zip(reds, greens)), layers)
        self.assertTrue(all(sh.get("shape") == "path" for sh in layers))
        self.assertIn("s2-shape1-soften", {e.get("id") for e in root.iter("effect")})
        # Study mode has no source pixels: the panel stays its flat median.
        xml, _, _ = self.build(
            "third-party",
            ["native", "native"],
            shape_value=panel,
            source=self.textured_source(),
        )
        self.assertEqual(self.shape_node(xml).get("fill"), "#787878")
        self.assertNotIn("s2-shape1-paint", xml)
        self.assertNotIn("s2-shape1-clip", xml)

    def transition_scene(
        self,
        frames: list[np.ndarray],
        shot: int,
        t0: float,
        t1: float,
        rights: str = "own",
        scores: list[dict] | None = None,
    ) -> str:
        source = self.clip(frames)
        document = evidence_document(rights=rights, source=str(source))
        finding = [f for f in document["findings"] if f["kind"] == "shot"][shot]
        finding["value"]["gradual_transitions"] = [
            dict(t0=t0, t1=t1, type="possible wipe / dissolve")
        ]
        if scores is not None:
            finding["evidence"] = dict(metric=dict(scores=scores))
        ev = load_evidence(self.write_evidence(document))
        author = R.Author(ev, self.dir / "out", fonts=[])
        plan = Plan(
            fidelity=0.9,
            shots=[
                ShotPlan(s, "native", background(author.frame(s.t0))) for s in ev.shots
            ],
        )
        return author.build(plan).decode()

    def test_a_gradual_transition_crossfades_the_flat_background(self):
        # A shot whose background changes through a measured dissolve is not
        # one colour for its whole length: the colour after the transition is
        # measured at the transition's end and faded in over the transition
        # above the colour before it (fixture3 held beige for 8 s across a
        # dissolve into a dark scene).
        frames = [np.full((36, 64, 3), (120, 120, 120), np.uint8)] * 12
        frames += [np.full((36, 64, 3), (30, 30, 30), np.uint8)] * 6
        frames += [np.full((36, 64, 3), (200, 50, 50), np.uint8)] * 6
        for rights in ("own", "third-party"):
            xml = self.transition_scene(frames, 1, 1.4, 1.6, rights)
            root = ET.fromstring(xml)
            before = root.find(".//shape[@id='s2-bg']")
            fade = root.find(".//group[@id='s2-bg2-fade']")
            after = root.find(".//shape[@id='s2-bg2']")
            assert before is not None and fade is not None and after is not None
            self.assertEqual(
                (before.get("fill"), before.get("start"), before.get("end")),
                ("#1e1e1e", "1", "1.6"),
            )
            # The clip is H.264 encoded, so the sampled colour is near, not exact.
            fill = after.get("fill") or ""
            rgb = [int(fill[i : i + 2], 16) for i in (1, 3, 5)]
            self.assertLessEqual(
                max(abs(a - b) for a, b in zip(rgb, (200, 50, 50))), 4, fill
            )
            self.assertEqual((after.get("start"), after.get("end")), ("1.4", "2"))
            self.assertEqual((fade.get("start"), fade.get("end")), ("1.4", "2"))
            animate = fade.find("animate[@property='opacity']")
            assert animate is not None
            self.assertEqual(
                [(k.get("time"), k.get("value")) for k in animate.findall("key")],
                [("1.4", "0.0"), ("1.6", "1.0")],
            )
            self.assertIsNone(before.find("animate"))
            self.assertEqual(len(root.findall(".//shape[@name='background']")), 3)

    def test_a_crossfade_follows_the_measured_change_through_the_transition(self):
        # The ai0 dissolve at 10.5-10.9 s happens in 0.15 s around 10.7 s; a
        # linear fade over the whole measured window is wrong for most of it.
        # The crossfade's opacity is keyed at every frame of the transition at
        # the cumulative share of the measured frame change.
        frames = [np.full((36, 64, 3), (120, 120, 120), np.uint8)] * 12
        frames += [np.full((36, 64, 3), (30, 30, 30), np.uint8)] * 6
        frames += [np.full((36, 64, 3), (200, 50, 50), np.uint8)] * 6
        scores = [
            dict(t=1.4, score=0.7),
            dict(t=1.45, score=0.1),
            dict(t=1.5, score=0.3),
            dict(t=1.55, score=0.0),
            dict(t=1.6, score=0.6),
        ]
        for rights in ("own", "third-party"):
            xml = self.transition_scene(frames, 1, 1.4, 1.6, rights, scores)
            root = ET.fromstring(xml)
            fade = root.find(".//group[@id='s2-bg2-fade']")
            assert fade is not None
            animate = fade.find("animate[@property='opacity']")
            assert animate is not None
            self.assertEqual(
                [(k.get("time"), k.get("value")) for k in animate.findall("key")],
                [
                    ("1.4", "0.0"),
                    ("1.45", "0.1"),
                    ("1.5", "0.4"),
                    ("1.55", "0.4"),
                    ("1.6", "1.0"),
                ],
            )

    def test_a_gradual_transition_crossfades_the_textured_background(self):
        a = np.zeros((36, 64, 3), np.uint8)
        a[..., 0] = np.linspace(20, 220, 36)[:, None]
        a[..., 2] = np.linspace(220, 20, 36)[:, None]
        a[24:34, 40:60] = (250, 250, 250)
        b = np.zeros((36, 64, 3), np.uint8)
        b[..., 1] = np.linspace(200, 40, 64)[None, :]
        b[4:14, 4:24] = (250, 250, 250)
        xml = self.transition_scene([a] * 5 + [b] * 19, 0, 0.4, 0.6)
        root = ET.fromstring(xml)
        before = root.find(".//shape[@id='s1-bg']")
        after = root.find(".//shape[@id='s1-bg2']")
        fade = root.find(".//group[@id='s1-bg2-fade']")
        assert before is not None and after is not None and fade is not None
        self.assertEqual(
            (before.get("fill"), before.get("end")), ("url(#s1-bg-paint)", "0.6")
        )
        self.assertEqual(
            (after.get("fill"), after.get("start"), after.get("end")),
            ("url(#s1-bg2-paint)", "0.4", "1"),
        )
        self.assertIsNotNone(root.find(".//linearGradient[@id='s1-bg2-paint']"))
        self.assertIsNotNone(root.find(".//group[@id='s1-bg2-layers']"))
        self.assertIsNotNone(root.find(".//shape[@id='s1-bg2-layer1']"))
        self.assertIsNotNone(fade.find("animate[@property='opacity']"))

    def test_near_rectangular_or_resizing_polygons_stay_rectangles(self):
        # A traced polygon is a static outline. Argon's growing bars came back
        # from measure as four-vertex polygons within 2 px of their box and lost
        # their height keys as paths; a polygon whose vertices sit on the box
        # corners, or whose box changes size, is authored as a rect.
        track = R.Track(
            "shape",
            1.0,
            1.5,
            (1, 2, 3),
            (R.BoxKey(1.0, Box(330, 420, 270, 480)),),
            R.Geometry(
                "polygon",
                0.0,
                ((330, 422), (330, 897), (598, 899), (599, 422)),
            ),
        )
        self.assertEqual(R.shape_attributes(track, track.keys[0].box)["shape"], "rect")
        triangle = R.Geometry("polygon", 0.0, ((10, 10), (15, 10), (12, 15)))
        static = R.Track(
            "shape", 1.0, 1.5, (1, 2, 3), (R.BoxKey(1.0, Box(10, 10, 5, 5)),), triangle
        )
        self.assertEqual(
            R.shape_attributes(static, static.keys[0].box)["shape"], "path"
        )
        growing = R.Track(
            "shape",
            1.0,
            1.5,
            (1, 2, 3),
            (R.BoxKey(1.0, Box(10, 10, 5, 5)), R.BoxKey(1.5, Box(10, 10, 20, 12))),
            triangle,
        )
        attrs = R.shape_attributes(growing, growing.keys[0].box)
        self.assertEqual(attrs["shape"], "rect")
        self.assertNotIn("path", attrs)

    def test_choose_fill_refines_the_candidate_luminance(self):
        # SSIM compares local luminances by ratio, so the flat fill that agrees
        # best with a frame of dark and bright halves is darker than the mean.
        # The chosen fill keeps the candidate's chroma, scaled by one factor
        # of a fixed grid, and beats the raw candidate on the same frames.
        frame = np.zeros((36, 64, 3), np.uint8)
        frame[:, :32] = (20, 16, 12)
        frame[:, 32:] = (200, 160, 120)
        mean = (110, 88, 66)
        chosen = R.choose_fill([mean], [frame])
        self.assertNotEqual(chosen, mean)
        factor = chosen[0] / mean[0]
        self.assertIn(round(factor, 1), R.FILL_LUMINANCE_FACTORS)
        for value, base in zip(chosen, mean):
            self.assertLessEqual(abs(value - base * factor), 1.0, (chosen, factor))
        score = lambda c: R.ssim_gray(np.full(frame.shape, c, np.uint8), frame)  # noqa: E731
        self.assertGreater(score(chosen), score(mean))
        # A flat frame is matched exactly: factor 1 of the frame's own colour.
        flat = np.full((36, 64, 3), (90, 50, 30), np.uint8)
        self.assertEqual(
            R.choose_fill([(90, 50, 30), (10, 10, 10)], [flat]), (90, 50, 30)
        )
        # Scaling never leaves the 8-bit range.
        bright = np.full((36, 64, 3), (255, 255, 255), np.uint8)
        self.assertEqual(R.choose_fill([(200, 200, 200)], [bright]), (255, 255, 255))

    def test_study_mode_background_fill_is_chosen_against_the_frame(self):
        # A curtain over a dark floor: the largest colour bin is the floor, the
        # stand-in that agrees with the frame is the mean, and study mode
        # paints that.
        frame = np.zeros((36, 64, 3), np.uint8)
        folds = (np.sin(np.arange(64) / 3.0) * 30 + 150).astype(np.uint8)
        thirty = np.full(64, 30, np.uint8)
        frame[:24] = np.stack([folds, thirty, thirty], -1)[None]
        frame[24:] = (13, 12, 13)
        # The second shot opens on a bright backdrop with a dark noisy subject
        # (the dominant colour wins on that frame alone) and then holds a frame
        # of that frame's mean colour; scored on the shot's sample instants the
        # mean wins.
        backdrop = np.full((36, 64, 3), (238, 229, 216), np.uint8)
        backdrop[:, 14:50] = np.random.default_rng(0).integers(
            20, 120, (36, 36, 3), dtype=np.uint8
        )
        alone = background(backdrop)
        self.assertEqual((alone.flat, alone.colour), (False, (238, 229, 216)))
        # The stand-in is the dominant colour at the luminance that agrees best
        # with the frame (the dark subject pulls it below the backdrop).
        self.assertEqual(luminance_factor(alone.fill, alone.colour), 0.9)
        assert alone.mean is not None
        later = np.full((36, 64, 3), alone.mean, np.uint8)
        source = self.clip([frame] * 12 + [backdrop] + [later] * 11)
        document = evidence_document(rights="third-party", source=str(source))
        ev = load_evidence(self.write_evidence(document))
        author = R.Author(ev, self.dir / "out", fonts=[])
        plan = Plan(
            fidelity=0.9,
            shots=[
                ShotPlan(s, "native", background(author.frame(s.t0))) for s in ev.shots
            ],
        )
        first = plan.shots[0].background
        assert first.mean is not None
        self.assertIsNotNone(luminance_factor(first.fill, first.mean))
        self.assertIsNone(luminance_factor(first.fill, first.colour))
        root = ET.fromstring(author.build(plan).decode())
        for shot_id, expected in (("s1-bg", (104, 24, 24)), ("s2-bg", alone.mean)):
            bg = root.find(f".//shape[@id='{shot_id}']")
            assert bg is not None
            fill = bg.get("fill") or ""
            rgb = tuple(int(fill[i : i + 2], 16) for i in (1, 3, 5))
            # The clip is H.264 encoded, so the colour is near, not exact.
            self.assertIsNotNone(
                luminance_factor(rgb, expected, tolerance=10), (shot_id, fill)
            )

    def test_segment_background_is_sampled_at_the_representative_instant(self):
        # The cut frame is a one-frame remnant of the previous shot (inverted
        # to navy with a bright card); every later frame is the curtain. The
        # segment is sampled at the instant that agrees best with the other
        # sampled instants, so the stand-in and the gradient are the curtain's,
        # not the remnant's (fixture3's shot 5 starts on such a frame).
        curtain = np.zeros((36, 64, 3), np.uint8)
        folds = (np.sin(np.arange(64) / 3.0) * 30 + 150).astype(np.uint8)
        thirty = np.full(64, 30, np.uint8)
        curtain[:24] = np.stack([folds, thirty, thirty], -1)[None]
        curtain[24:] = (13, 12, 13)
        remnant = np.full((36, 64, 3), (30, 38, 50), np.uint8)
        remnant[8:20, 10:54] = (230, 230, 240)
        source = self.clip([remnant] + [curtain] * 23)
        means = [frame.reshape(-1, 3).mean(0) for frame in (curtain, remnant)]
        for rights in ("third-party", "own"):
            document = evidence_document(rights=rights, source=str(source))
            # The camera keyframes map the shot's first frame to every later
            # one, so a shot with camera motion keeps that reference frame.
            ev = load_evidence(self.write_evidence(document))
            author = R.Author(ev, self.dir / f"out-{rights}-camera", fonts=[])
            shot = ev.shots[0]
            segment = R.background_segments(shot, ev.frame_seconds)[0]
            self.assertTrue(camera_moves(ev.cameras[0]))
            self.assertEqual(author.representative_instant(shot, segment), 0.0)
            document["findings"][3]["value"]["identifiable"] = False
            document["findings"][3]["value"]["reason"] = "Camera not identifiable."
            ev = load_evidence(self.write_evidence(document))
            author = R.Author(ev, self.dir / f"out-{rights}", fonts=[])
            shot = ev.shots[0]
            segment = R.background_segments(shot, ev.frame_seconds)[0]
            self.assertEqual(segment.sample, 0.0)
            self.assertEqual(author.representative_instant(shot, segment), 0.5)
            plan = Plan(
                fidelity=0.9,
                shots=[
                    ShotPlan(s, "native", background(author.segment_frame(s, segment)))
                    for s in ev.shots
                ],
            )
            root = ET.fromstring(author.build(plan).decode())
            bg = root.find(".//shape[@id='s1-bg']")
            assert bg is not None
            fill = bg.get("fill") or ""
            if rights == "own":
                self.assertEqual(fill, "url(#s1-bg-paint)")
                stops = root.findall(".//linearGradient[@id='s1-bg-paint']/stop")
                colours = [stop.get("color") or "" for stop in stops]
            else:
                colours = [fill]
            for colour in colours:
                rgb = np.array([int(colour[i : i + 2], 16) for i in (1, 3, 5)])
                to_curtain, to_remnant = (np.abs(rgb - m).sum() for m in means)
                self.assertLess(to_curtain, to_remnant, (rights, colour))

    def test_a_segment_is_never_sampled_on_a_measured_inverted_frame(self):
        # A negative-flash cut leaves the shot's first frame inverted (fixture3's
        # shot 5 starts on one, and its camera moves, so the first frame is
        # the background: it came out teal instead of dark red). The segment
        # sample steps past every inversion it would decode; a flash later in
        # the shot leaves it alone, and the sample after a transition steps
        # past a flash at the transition's end too.
        shot = R.Shot(
            4,
            12.3,
            15.0,
            inversions=(
                R.Inversion(12.3, 12.3167, 4.2),
                R.Inversion(13.0, 13.0167, 2.0),
            ),
        )
        segment = R.background_segments(shot, 1 / 60)[0]
        self.assertEqual(segment.sample, 12.3167)
        self.assertEqual((segment.start, segment.end), (12.3, 15.0))
        later = R.Shot(4, 12.3, 15.0, inversions=(R.Inversion(13.0, 13.0167, 2.0),))
        self.assertEqual(R.background_segments(later, 1 / 60)[0].sample, 12.3)
        faded = R.Shot(
            4,
            12.3,
            15.0,
            transitions=(R.Transition(13.8833, 14.15, "possible wipe / dissolve"),),
            inversions=(R.Inversion(14.15, 14.1833, 1.5),),
        )
        self.assertEqual(R.background_segments(faded, 1 / 60)[1].sample, 14.1833)
        # Decoding at an instant yields the first frame at or after it, so the
        # instant one frame before the flash decodes the flash: fixture3's
        # shot 4 sampled its last instant, 12.275, on the inverted 12.2833
        # frame and chose a darker stand-in for the whole shot.
        document = evidence_document()
        document["findings"][1]["value"]["inversions"] = [
            dict(t0=0.0, t1=1 / 12, mae=3.0)
        ]
        document["findings"][2]["value"]["inversions"] = [
            dict(t0=1.0 + 11 / 12, t1=2.0, mae=3.0)
        ]
        ev = load_evidence(self.write_evidence(document))
        author = R.Author(ev, self.dir / "out", fonts=[])
        first = ev.shots[0]
        segment = R.background_segments(first, ev.frame_seconds)[0]
        self.assertAlmostEqual(segment.sample, 1 / 12)
        self.assertTrue(camera_moves(ev.cameras[0]))
        self.assertAlmostEqual(author.representative_instant(first, segment), 1 / 12)
        self.assertEqual(author._segment_instants(first, segment), [0.5, 0.875])
        second = ev.shots[1]
        segment = R.background_segments(second, ev.frame_seconds)[0]
        self.assertEqual(segment.sample, 1.0)
        self.assertEqual(author._segment_instants(second, segment), [1.0, 1.5])

    def test_segment_instants_keep_the_cut_instant_despite_rounding(self):
        # sample_times rounds to the millisecond, so the first instant of a
        # shot starting at 12.2833 is 12.283, a hair before the segment; it
        # is still the segment's own cut frame (fixture3's shot 5 lost it).
        ev = load_evidence(self.write_evidence(evidence_document()))
        author = R.Author(ev, self.dir / "out", fonts=[])
        shot = R.Shot(4, 12.283333333333333, 15.0)
        segment = R.background_segments(shot, ev.frame_seconds)[0]
        self.assertEqual(
            author._segment_instants(shot, segment),
            [12.283, 12.783, 13.283, 13.783, 14.283, 14.783],
        )

    def test_background_fit_excludes_every_measured_element(self):
        # The gradient medians and the traced residual must not see panels,
        # shapes or sprites of the shot, or a bar authored as a shape is also
        # baked into the background paint (argon shot 2 came out purple to
        # orange). Every key box of every track inside the shot is excluded.
        # A translucent panel is not excluded: the plate under it is recovered
        # from its measured alpha and colour (uncomposite), so the background
        # keeps whatever shows through it. A solid panel hides its plate.
        ev = R.load_evidence(self.write_evidence(evidence_document()))
        self.assertEqual(ev.overlays[0].alpha, 0.5)
        ev.overlays.append(R.Overlay(0.0, 1.0, R.Box(1, 1, 8, 8), (0, 0, 0), 0.98))
        first = [[b.x, b.y, b.w, b.h] for b in R.background_exclusions(ev, ev.shots[0])]
        second = [
            [b.x, b.y, b.w, b.h] for b in R.background_exclusions(ev, ev.shots[1])
        ]
        self.assertEqual(R.OPAQUE_ALPHA, 0.97)
        # Text key boxes are excluded too (a counter's digits at the
        # representative frame were traced into argon's background as a
        # ghost); a box repeated by several keys is listed once.
        self.assertEqual(first, [[1, 1, 8, 8], [4, 20, 30, 10]])
        self.assertEqual(
            second, [[10, 10, 5, 5], [10, 10, 20, 12], [30, 10, 8, 8], [40, 12, 8, 8]]
        )

    def test_uncomposite_recovers_the_plate_under_a_translucent_panel(self):
        # argon's headline panel is a dark rectangle at alpha 0.61 over a
        # document photograph; the text under it shows through in the source
        # and was missing from the recreation, whose trace never saw it.
        rng = np.random.default_rng(3)
        plate = rng.integers(40, 220, (36, 64, 3)).astype(np.uint8)
        panel = R.Overlay(0.0, 1.0, R.Box(4, 6, 30, 12), (10, 10, 14), 0.6)
        solid = R.Overlay(0.0, 1.0, R.Box(40, 20, 10, 10), (250, 250, 250), 0.98)
        frame = plate.astype(np.float32)
        for o, a in ((panel, 0.6), (solid, 0.98)):
            region = frame[o.box.y : o.box.y + o.box.h, o.box.x : o.box.x + o.box.w]
            region[:] = (1 - a) * region + a * np.array(o.colour, np.float32)
        frame = frame.round().astype(np.uint8)
        plate_back = R.uncomposite(frame, [panel, solid])
        inside = (slice(6, 18), slice(4, 34))
        error = np.abs(plate_back[inside].astype(int) - plate[inside].astype(int))
        self.assertLess(error.mean(), 1.2)
        self.assertLessEqual(error.max(), 3)
        outside = np.ones((36, 64), bool)
        outside[inside] = False
        self.assertTrue((plate_back[outside] == frame[outside]).all())
        self.assertEqual(plate_back.dtype, np.uint8)
        self.assertIsNot(plate_back, frame)

    def test_segment_frame_recovers_the_plate_under_the_visible_panel(self):
        # The frame a background is measured from has the shot's translucent
        # panels removed when they are on screen at that instant.
        ev = load_evidence(self.write_evidence(evidence_document()))
        author = R.Author(ev, self.dir / "out", fonts=[])
        shot = ev.shots[0]  # camera motion: the sampled instant stands
        segment = R.background_segments(shot, ev.frame_seconds)[0]
        plate = np.full((36, 64, 3), (120, 120, 120), np.uint8)
        composite = plate.copy()
        composite[2:12, 2:22] = (160, 65, 65)  # 0.5 * (200, 10, 10) + 0.5 * plate
        author._frames[round(segment.sample, 4)] = composite
        measured = author.segment_frame(shot, segment)
        self.assertLessEqual(np.abs(measured[2:12, 2:22].astype(int) - 120).max(), 1)
        self.assertTrue((measured[12:] == plate[12:]).all())
        later = ev.shots[1]
        later_segment = R.background_segments(later, ev.frame_seconds)[0]
        for t in {
            later_segment.sample,
            *author._segment_instants(later, later_segment),
        }:
            author._frames[round(t, 4)] = composite
        self.assertTrue((author.segment_frame(later, later_segment) == composite).all())

    def test_raster_opt_in_restores_cut_out_sprites(self):
        xml, author, _ = self.build("own", ["native", "native"], allow_raster=True)
        self.assertIn('<image id="s2-sprite2"', xml)
        self.assertIn("cut-out sprite", xml)
        self.assertEqual(author.raster_assets, 1)
        self.assertTrue((self.dir / "out/assets/s2-sprite2.png").is_file())

    def test_procedural_author_refuses_raster_modes(self):
        with self.assertRaises(RecreateError) as ctx:
            self.build("licensed", ["plate", "native"])
        self.assertEqual(ctx.exception.code, "invalid_plan")

    def test_fallback_modes_use_plates_and_clipped_footage(self):
        xml, author, plan = self.build(
            "licensed", ["plate+camera", "footage"], allow_raster=True
        )
        self.assertEqual(author.raster_assets, 2)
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

    def test_study_envelopes_follow_the_sprite_box_at_its_occupancy(self):
        # A walking line-art figure's box shrinks as the camera zooms out and
        # its ink covers a tenth of the box: the envelope follows the keyed
        # width and height and is painted at the measured occupancy, so a
        # thin figure does not become a half-opaque slab over the background.
        xml, _, _ = self.build(
            "third-party",
            ["native", "native"],
            sprite=dict(
                value=dict(
                    colour=[0, 0, 0],
                    keys=[
                        dict(t=1.2, box=[30, 0, 27, 55]),
                        dict(t=1.9, box=[40, 12, 6, 27]),
                    ],
                ),
                evidence=dict(metric=dict(occupancy=0.1)),
            ),
        )
        root = ET.fromstring(xml)
        node = next(e for e in root.iter() if e.get("id") == "s2-sprite2")
        self.assertEqual(node.get("fill"), "#0000001a")
        self.assertEqual(
            (node.get("x"), node.get("y"), node.get("width"), node.get("height")),
            ("30", "0", "27", "55"),
        )
        animated = {a.get("property") for a in node.iter() if a.tag.endswith("animate")}
        self.assertEqual(animated, {"x", "y", "width", "height"})
        heights = next(a for a in node.iter() if a.get("property") == "height")
        self.assertEqual(
            [float(k.get("value")) for k in heights.findall("key")], [55.0, 27.0]
        )
        # Without the metric the envelope keeps the half-opaque default.
        xml, _, _ = self.build("third-party", ["native", "native"])
        root = ET.fromstring(xml)
        node = next(e for e in root.iter() if e.get("id") == "s2-sprite2")
        self.assertEqual(node.get("fill"), "#00ff0080")

    def test_study_sprite_envelope_edge_is_feathered_with_its_box(self):
        # The source figure has no rectangular outline, so the envelope's
        # edge is softened by a blur whose radius follows the box: an eighth
        # of the shorter side at every key, which keeps the central half of
        # the box at the painted alpha while the false edge goes away.
        xml, _, _ = self.build(
            "third-party",
            ["native", "native"],
            sprite=dict(
                value=dict(
                    colour=[0, 0, 0],
                    keys=[
                        dict(t=1.2, box=[30, 0, 27, 55]),
                        dict(t=1.9, box=[40, 12, 6, 27]),
                    ],
                ),
                evidence=dict(metric=dict(occupancy=0.1)),
            ),
        )
        root = ET.fromstring(xml)
        node = next(e for e in root.iter() if e.get("id") == "s2-sprite2")
        self.assertEqual(node.get("effects"), "s2-sprite2-feather")
        effect = root.find(".//effects/effect[@id='s2-sprite2-feather']")
        self.assertEqual(effect.get("type"), "blur")
        self.assertEqual(effect.get("radius"), "3.375")
        radius = next(a for a in effect.iter() if a.get("property") == "radius")
        self.assertEqual(
            [
                (float(k.get("time")), float(k.get("value")))
                for k in radius.findall("key")
            ],
            [(1.2, 3.375), (1.9, 0.75)],
        )
        # A box that keeps its size has a fixed radius and no key track.
        xml, _, _ = self.build("third-party", ["native", "native"])
        root = ET.fromstring(xml)
        effect = root.find(".//effects/effect[@id='s2-sprite2-feather']")
        self.assertIsNotNone(effect)
        self.assertEqual(effect.findall("animate"), [])
        # The feather is the share of the sprite that is not its flat colour:
        # a half-uniform sprite gets half the radius, a flat solid (uniform 1)
        # has a real edge at its outline and is not feathered at all.
        for uniform, radius in ((0.5, "1.688"), (1.0, None)):
            xml, _, _ = self.build(
                "third-party",
                ["native", "native"],
                sprite=dict(
                    value=dict(
                        colour=[0, 0, 0], keys=[dict(t=1.2, box=[30, 0, 27, 55])]
                    ),
                    evidence=dict(metric=dict(occupancy=0.7, uniform=uniform)),
                ),
            )
            root = ET.fromstring(xml)
            node = next(e for e in root.iter() if e.get("id") == "s2-sprite2")
            effect = root.find(".//effects/effect[@id='s2-sprite2-feather']")
            if radius is None:
                self.assertIsNone(node.get("effects"), uniform)
                self.assertIsNone(effect, uniform)
            else:
                self.assertEqual(node.get("effects"), "s2-sprite2-feather")
                self.assertEqual(effect.get("radius"), radius)
        # Own footage traces the sprite and feathers nothing.
        xml, _, _ = self.build("own", ["native", "native"])
        self.assertNotIn("-feather", xml)

    def test_an_inverted_frame_is_a_white_difference_rect_over_the_shot(self):
        # The negative frame is the shot's own picture with every colour
        # inverted, so it is not a second background: a full-frame white
        # rectangle in difference blend over the inverted frames, last in
        # the shot so it inverts everything the shot draws, in both modes.
        for rights in ("own", "third-party"):
            xml, _, _ = self.build(
                rights,
                ["native", "native"],
                shot_value=dict(
                    inversions=[
                        dict(t0=1.25, t1=1.3333, mae=0.8),
                        dict(t0=1.5, t1=1.5833, mae=1.1),
                    ]
                ),
            )
            root = ET.fromstring(xml)
            comp = root.find("composition")
            children = list(comp)
            ids = [c.get("id") for c in children]
            first = next(c for c in children if c.get("id") == "s2-invert1")
            self.assertEqual(first.get("shape"), "rect", rights)
            self.assertEqual(
                (
                    first.get("x"),
                    first.get("y"),
                    first.get("width"),
                    first.get("height"),
                ),
                ("0", "0", "64", "36"),
            )
            self.assertEqual(first.get("fill"), "#ffffff")
            self.assertEqual(first.get("blend"), "difference")
            self.assertEqual((first.get("start"), first.get("end")), ("1.25", "1.3333"))
            second = next(c for c in children if c.get("id") == "s2-invert2")
            self.assertEqual(
                (second.get("start"), second.get("end")), ("1.5", "1.5833")
            )
            # Last in the shot: after every other node of shot 2.
            shot_nodes = [i for i, n in enumerate(ids) if n and n.startswith("s2-")]
            self.assertEqual(ids[shot_nodes[-2]], "s2-invert1", ids)
            self.assertEqual(ids[shot_nodes[-1]], "s2-invert2", ids)
            self.assertNotIn("s1-invert1", ids)

    def test_textured_background_is_a_gradient_paint_with_vector_layers(self):
        frame = np.zeros((36, 64, 3), np.uint8)
        frame[..., 0] = np.linspace(20, 220, 36)[:, None]
        frame[..., 2] = np.linspace(220, 20, 36)[:, None]
        frame[24:34, 40:60] = (250, 250, 250)
        source = self.clip([frame] * 24)
        ev = load_evidence(self.write_evidence(evidence_document(source=str(source))))
        author = R.Author(ev, self.dir / "out", fonts=[])
        plan = Plan(
            fidelity=0.9,
            shots=[
                ShotPlan(s, "native", background(author.frame(s.t0))) for s in ev.shots
            ],
        )
        xml = author.build(plan).decode()
        self.assertNotIn("photographic background plate", xml)
        self.assertNotIn("<image", xml)
        self.assertNotIn("background cell", xml)
        self.assertIn("<linearGradient", xml)
        self.assertIn('fill="url(#s1-bg-paint)"', xml)
        self.assertIn('id="s1-bg-layer1"', xml)
        # measure fits panel alpha, colours and the gradient medians in
        # display-encoded values; scene-render composites in linear light by
        # default (argon's panel rendered at 98 where the fit predicts 64), so
        # the project blends encoded values and the gradient interpolates in
        # sRGB.
        root = ET.fromstring(xml)
        self.assertEqual(root.find("project").get("linearLight"), "false")
        self.assertEqual(
            root.find(".//linearGradient[@id='s1-bg-paint']").get("interpolationSpace"),
            "srgb",
        )
        self.assertIn('name="background layer"', xml)
        # The traced contours are hard edges where the source is soft, so the
        # layer group is softened by one trace cell (local units: the group
        # is scaled by the trace factor, so the radius is the fraction itself).
        layers = ET.fromstring(xml).find(".//group[@id='s1-bg-layers']")
        assert layers is not None
        self.assertEqual(layers.get("effects"), "s1-bg-soften")
        soften = ET.fromstring(xml).find(".//effects/effect[@id='s1-bg-soften']")
        assert soften is not None
        self.assertEqual(soften.get("type"), "blur")
        self.assertEqual(float(soften.get("radius", 0)), R.BACKGROUND_SOFTEN)
        self.assertIn('font="sans-serif"', xml)
        self.assertEqual(author.raster_assets, 0)

    def text_scene(
        self, keys: list[tuple[float, str]], rights: str = "own", fps: int = 12
    ) -> tuple[str, R.Author]:
        frames = [np.full((36, 64, 3), (120, 120, 120), np.uint8)] * (2 * fps)
        source = self.clip(frames, fps=fps)
        document = evidence_document(rights=rights, source=str(source))
        document["findings"][0]["value"]["fps"] = f"{fps}/1"
        track = document["findings"][5]
        assert track["kind"] == "text"
        track["value"]["keys"] = [
            dict(t=t, text=text, box=[4, 20, 30, 10], colour=[255, 255, 255])
            for t, text in keys
        ]
        ev = load_evidence(self.write_evidence(document))
        author = R.Author(ev, self.dir / "out", fonts=[])
        plan = Plan(fidelity=0.9)
        for shot in ev.shots:
            plan.shots.append(
                ShotPlan(shot, "native", background(author.frame(shot.t0)))
            )
        return author.build(plan).decode(), author

    def layers(self, xml: str, prefix: str) -> list[tuple[str, float, float]]:
        found = []
        for line in xml.splitlines():
            if f'id="{prefix}' not in line or "start=" not in line:
                continue
            if "<layer " not in line and "text envelope" not in line:
                continue
            ident = line.split('id="')[1].split('"')[0]
            start = float(line.split('start="')[1].split('"')[0])
            end = float(line.split('end="')[1].split('"')[0])
            found.append((ident, start, end))
        return found

    def test_text_runs_merge_ocr_variants_and_never_overlap(self):
        keys = [(0.0, "HI THERE"), (0.25, "HI"), (0.5, "HI THERE"), (0.75, "YO")]
        for rights in ("own", "third-party"):
            xml, author = self.text_scene(keys, rights=rights)
            runs = self.layers(xml, "s1-text1-")
            self.assertEqual(
                [(start, end) for _, start, end in runs],
                [(0.0, 0.75), (0.75, 1.0)],
                runs,
            )
            if rights == "own":
                self.assertIn('text="HI THERE"', xml)
                self.assertIn('text="YO"', xml)
                self.assertNotIn('text="HI"', xml)
                self.assertEqual(
                    len(
                        {
                            (m["family"], m["weight"], m["size"])
                            for m in author.font_matches
                        }
                    ),
                    1,
                    author.font_matches,
                )

    def test_track_font_comes_from_the_best_scoring_key(self):
        # OCR reports HELLO from 0.5 s, but the glyphs are only drawn from 1 s:
        # the font must be matched where there is type to compare, not on the
        # first or longest key.
        source = self.clip(self.motion_graphics(), audio=False)
        document = evidence_document(rights="own", source=str(source))
        document["findings"][0]["value"].update(width=640, height=360, duration=3.0)
        document["interval"]["end"] = 3.0
        document["findings"][1]["t1"] = 2.0
        document["findings"][2].update(t0=2.0, t1=3.0)
        document["findings"][3]["t1"] = 2.0
        document["findings"][3]["value"]["keyframes"][1]["t"] = 2.0
        document["findings"][4]["t1"] = 2.0
        track = document["findings"][5]
        track.update(t0=0.5, t1=2.0)
        box = [56, 196, 200, 60]
        track["value"]["box"] = box
        track["value"]["keys"] = [
            dict(t=t, text="HELLO", box=box, colour=[20, 20, 20])
            for t in (0.5, 1.0, 1.5)
        ]
        for finding in document["findings"][6:8]:
            finding.update(t0=2.0, t1=2.5)
            for key in finding["value"]["keys"]:
                key["t"] = 2.0 if key["t"] < 1.5 else 2.5
        ev = load_evidence(self.write_evidence(document))
        fonts = [
            f
            for f in font_candidates()
            if f.family == "DejaVu Sans" and f.weight in (400, 700)
        ]
        author = R.Author(ev, self.dir / "out", fonts=fonts)
        plan = Plan(fidelity=0.9)
        for shot in ev.shots:
            plan.shots.append(
                ShotPlan(shot, "native", background(author.frame(shot.t0)))
            )
        author.build(plan)
        (match,) = author.font_matches
        self.assertEqual((match["family"], match["weight"]), ("DejaVu Sans", 700))
        self.assertAlmostEqual(match["size"], 48, delta=4)
        self.assertEqual(match["probed"], 3, "three distinct instants probed")

    @unittest.skipUnless(TABULAR, "no installed candidate font has tabular figures")
    def test_counter_track_is_authored_with_tabular_figures_and_fitted_spacing(self):
        assert TABULAR is not None
        face = ImageFont.truetype(str(TABULAR.path), 48)
        frames = []
        for i in range(24):
            image = Image.new("RGB", (640, 360), (120, 120, 120))
            if i < 12:
                draw_spaced(
                    image, (60, 100), "17.10%", face, (255, 255, 255), 4.0, ["tnum"]
                )
            frames.append(np.array(image))
        source = self.clip(frames)
        document = evidence_document(rights="own", source=str(source))
        document["findings"][0]["value"].update(width=640, height=360)
        track = document["findings"][5]
        box = [50, 90, 420, 80]
        track["value"]["box"] = box
        track["value"]["keys"] = [
            dict(t=t, text="17.10%", box=box, colour=[255, 255, 255])
            for t in (0.0, 0.5)
        ]
        ev = load_evidence(self.write_evidence(document))
        author = R.Author(ev, self.dir / "out", fonts=[TABULAR])
        plan = Plan(fidelity=0.9)
        for shot in ev.shots:
            plan.shots.append(
                ShotPlan(shot, "native", background(author.frame(shot.t0)))
            )
        xml = author.build(plan).decode()
        (match,) = author.font_matches
        self.assertEqual(match["features"], "tnum")
        self.assertAlmostEqual(match["letter_spacing"], 4.0, delta=1.5)
        text = next(line for line in xml.splitlines() if 'id="s1-text1-1"' in line)
        self.assertIn('features="tnum"', text)
        spacing = float(text.split('letterSpacing="')[1].split('"')[0])
        self.assertEqual(spacing, match["letter_spacing"])

    def test_counter_text_is_interpolated_per_frame_within_a_bound(self):
        keys = [(0.0, "0.00%"), (0.5, "6.00%"), (1.0, "6.00%")]
        xml, _ = self.text_scene(keys)
        for value in range(7):
            self.assertIn(f'text="{value}.00%"', xml)
        self.assertNotIn('text="6.50%"', xml)
        runs = self.layers(xml, "s1-text1-")
        self.assertEqual(len(runs), 7)
        for (_, start, end), (_, next_start, _) in zip(runs, runs[1:]):
            self.assertAlmostEqual(end, next_start, places=4)
        self.assertAlmostEqual(runs[3][1], 0.25, places=4)
        self.assertAlmostEqual(runs[3][2], 1 / 3, places=4)
        self.assertEqual((runs[-1][1], runs[-1][2]), (0.5, 1.0))
        with patch.object(R, "MAX_TEXT_LAYERS", 4):
            xml, _ = self.text_scene(keys)
        self.assertEqual(len(self.layers(xml, "s1-text1-")), 4)
        for value in (0, 2, 4, 6):
            self.assertIn(f'text="{value}.00%"', xml)
        self.assertNotIn('text="1.00%"', xml)

    def test_detail_layers_are_translucent_shapes_at_full_resolution(self):
        frame = np.zeros((36, 64, 3), np.uint8)
        frame[..., 0] = np.linspace(20, 220, 36)[:, None]
        frame[..., 2] = np.linspace(220, 20, 36)[:, None]
        frame[24:34, 40:60] = (250, 250, 250)
        frame[10:12, 4:30, 0] -= 20
        frame[10:12, 4:30, 2] -= 20
        source = self.clip([frame] * 24)
        ev = load_evidence(self.write_evidence(evidence_document(source=str(source))))
        author = R.Author(ev, self.dir / "out", fonts=[])
        plan = Plan(
            fidelity=0.9,
            shots=[
                ShotPlan(s, "native", background(author.frame(s.t0))) for s in ev.shots
            ],
        )
        root = ET.fromstring(author.build(plan).decode())
        # The detail layers are traced in frame pixels, so their group is not
        # scaled, and it is softened by the same screen distance as the
        # reduced-resolution layer group.
        group = root.find(".//group[@id='s1-bg-detail']")
        assert group is not None
        self.assertEqual(float(group.get("scaleX", 1)), 1.0)
        self.assertEqual(group.get("effects"), "s1-bg-soften-detail")
        soften = root.find(".//effects/effect[@id='s1-bg-soften-detail']")
        assert soften is not None
        self.assertEqual(soften.get("type"), "blur")
        self.assertEqual(float(soften.get("radius", 0)), R.DETAIL_SOFTEN)
        self.assertLess(
            R.DETAIL_SOFTEN, R.BACKGROUND_SOFTEN * 1, "detail stays crisper"
        )
        shapes = group.findall("shape")
        self.assertTrue(shapes)
        for shape in shapes:
            self.assertEqual(shape.get("shape"), "path")
            self.assertEqual(shape.get("fillRule"), "evenodd")
            self.assertIn(shape.get("fill"), ("#000000", "#ffffff"))
            self.assertTrue(0.0 < float(shape.get("opacity", 0)) <= 1.0)

    def test_textured_background_becomes_a_plate_only_with_raster_opt_in(self):
        source = self.clip(
            [np.random.default_rng(5).integers(0, 255, (36, 64, 3), np.uint8)] * 24
        )
        ev = load_evidence(self.write_evidence(evidence_document(source=str(source))))
        author = R.Author(ev, self.dir / "out", fonts=[], allow_raster=True)
        plan = Plan(
            fidelity=0.9,
            shots=[
                ShotPlan(s, "native", background(author.frame(s.t0))) for s in ev.shots
            ],
        )
        xml = author.build(plan).decode()
        self.assertIn("photographic background plate", xml)
        self.assertEqual(author.raster_assets, 3, "two plates and one cut-out sprite")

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


class TextSeatTests(Base):
    """Text layers are seated where the engine's own still puts the ink."""

    ATTRS = dict(
        text="HELLO",
        width=160,
        height=60,
        size=40.0,
        color="#ffffff",
        align="start",
        verticalAlign="top",
        wrap="none",
        font="DejaVu Sans",
        fontFile=BOLD,
        weight=700,
        letterSpacing=0.0,
    )

    def test_seat_text_measures_the_engine_ink_and_fits_the_width(self):
        ink = Box(10.0, 12.0, 128.0, 30.0)
        seat = R.seat_text(
            fake_engine(self.dir),
            self.dir / "out",
            "s1-text1",
            dict(self.ATTRS),
            (255, 255, 255),
            ink,
        )
        # The still inks (3, 5) px into the layer: the origin backs that out of the source ink.
        self.assertEqual((seat.origin_x, seat.origin_y), (7.0, 7.0))
        self.assertEqual(seat.passes, 2)
        self.assertAlmostEqual(seat.letter_spacing, 2.0, msg="(128 - 120) / 4 gaps")
        self.assertEqual(seat.width_error, 0.0)
        stills = sorted(p.name for p in (self.dir / "out/seat").iterdir())
        self.assertEqual(stills, ["s1-text1.png", "s1-text1.scene.xml"])
        for name in stills:
            self.assertEqual(
                stat.S_IMODE((self.dir / "out/seat" / name).stat().st_mode), 0o600
            )
        self.assertEqual(stat.S_IMODE((self.dir / "out/seat").stat().st_mode), 0o700)
        scene = (self.dir / "out/seat/s1-text1.scene.xml").read_text()
        self.assertIn(
            'letterSpacing="2.0"', scene, "the confirming pass carries the fit"
        )
        self.assertIn(
            'linearLight="false"', scene, "the still blends as the scene does"
        )
        exact = R.seat_text(
            fake_engine(self.dir),
            self.dir / "out",
            "s1-text2",
            dict(self.ATTRS),
            (255, 255, 255),
            Box(10.0, 12.0, 120.0, 30.0),
        )
        self.assertEqual(
            (exact.passes, exact.letter_spacing, exact.width_error), (1, 0.0, 0.0)
        )

    def test_seat_text_keeps_a_spacing_fit_within_the_limit(self):
        wide = Box(
            10.0, 12.0, 120.0 + 4 * 11.0, 30.0
        )  # 11 px per gap at size 40 exceeds a quarter em
        seat = R.seat_text(
            fake_engine(self.dir),
            self.dir / "out",
            "s1-text1",
            dict(self.ATTRS),
            (255, 255, 255),
            wide,
        )
        self.assertEqual(
            (seat.passes, seat.letter_spacing, seat.width_error), (1, 0.0, 44.0)
        )

    def test_seat_text_uses_a_contrasting_still_background(self):
        dark = dict(self.ATTRS, color="#141414")
        seat = R.seat_text(
            fake_engine(self.dir),
            self.dir / "out",
            "s1-text1",
            dark,
            (20, 20, 20),
            Box(10.0, 12.0, 120.0, 30.0),
        )
        self.assertEqual((seat.origin_x, seat.origin_y), (7.0, 7.0))
        scene = (self.dir / "out/seat/s1-text1.scene.xml").read_text()
        self.assertIn('background="#ffffff"', scene)

    def test_seat_text_reports_a_missing_or_blank_still(self):
        ink = Box(10.0, 12.0, 120.0, 30.0)
        with self.assertRaises(RecreateError) as ctx:
            R.seat_text(
                fake_engine(self.dir, silent=True),
                self.dir / "out",
                "s1-text1",
                dict(self.ATTRS),
                (255, 255, 255),
                ink,
            )
        self.assertEqual(ctx.exception.code, "engine_failed")
        with self.assertRaises(RecreateError) as ctx:
            R.seat_text(
                fake_engine(self.dir, blank=True),
                self.dir / "out",
                "s1-text1",
                dict(self.ATTRS),
                (255, 255, 255),
                ink,
            )
        self.assertEqual(ctx.exception.code, "text_seat")

    def test_still_fidelity_scores_the_engine_ink_over_the_inpainted_plate(self):
        # A crop of white type (a bar) over textured grey; two stills on the
        # seat frame: one reproduces the bar, one is a thinner bar. The faithful
        # still scores higher, and a still with no ink scores like the plate.
        rng = np.random.default_rng(3)
        crop = np.clip(120 + rng.normal(0, 6, (40, 100, 3)), 0, 255).astype(np.uint8)
        crop[14:26, 10:90] = 255
        colour = (255, 255, 255)
        margin = R.TEXT_SEAT_MARGIN

        def still(height: int) -> np.ndarray:
            image = np.zeros((40 + 2 * margin, 100 + 2 * margin, 3), np.uint8)
            image[margin + 14 : margin + 14 + height, margin + 10 : margin + 90] = 255
            return image

        faithful = R.still_fidelity(crop, still(12), colour, (0.0, 0.0))
        thin = R.still_fidelity(crop, still(4), colour, (0.0, 0.0))
        self.assertGreater(faithful, 0.9)
        self.assertGreater(faithful, thin + 0.1)
        # The origin moves the still: seated 6 px lower it no longer lands on the bar.
        shifted = R.still_fidelity(crop, still(12), colour, (0.0, 6.0))
        self.assertLess(shifted, faithful)
        plate = R.text_plate(crop, colour)
        self.assertEqual(plate.shape, crop.shape)
        self.assertLess(int(plate[20, 50].mean()), 160, "the bar is inpainted away")

    def test_fonts_are_ranked_by_overlap_and_the_best_is_the_match(self):
        ev, box, _ = self.drawn_text("own")
        fonts = [
            f
            for f in font_candidates()
            if (f.family, f.weight) in {("DejaVu Sans", 700), ("Liberation Sans", 700)}
        ]
        self.assertEqual(len(fonts), 2)
        frame = R.frame_at(ev.source, ev.start)
        crop = frame[box[1] - 2 : box[1] + box[3] + 2, box[0] - 2 : box[0] + box[2] + 2]
        ranked = R.rank_fonts(crop, "HELLO", (255, 255, 255), fonts, "")
        self.assertEqual(
            [m.font.family for m in ranked], ["DejaVu Sans", "Liberation Sans"]
        )
        self.assertGreaterEqual(ranked[0].score, ranked[1].score)
        self.assertEqual(
            R.match_font(crop, "HELLO", (255, 255, 255), fonts, ""), ranked[0]
        )
        self.assertEqual(R.rank_fonts(crop, "HELLO", (255, 255, 255), [], ""), [])

    def test_text_family_is_decided_on_the_engine_still(self):
        # The type is DejaVu Sans Bold, so the preview overlap ranks it first;
        # the engine, however, inks a thin bar for it and a full-height bar for
        # Liberation Sans, and the still decides.
        ev, box, _ = self.drawn_text("own")
        fonts = [
            f
            for f in font_candidates()
            if (f.family, f.weight) in {("DejaVu Sans", 700), ("Liberation Sans", 700)}
        ]
        engine = fake_engine(
            self.dir, heights={"DejaVu Sans": 4, "Liberation Sans": box[3] - 4}
        )
        author = R.Author(ev, self.dir / "out", fonts=fonts, engine=engine)
        plan = Plan(fidelity=0.9)
        for shot in ev.shots:
            plan.shots.append(
                ShotPlan(shot, "native", background(author.frame(shot.t0)))
            )
        xml = author.build(plan).decode()
        (match,) = author.font_matches
        self.assertEqual(
            [c["family"] for c in match["candidates"]],
            ["DejaVu Sans", "Liberation Sans"],
            "candidates are listed in overlap order",
        )
        self.assertTrue(all(0.0 <= c["fidelity"] <= 1.0 for c in match["candidates"]))
        self.assertGreater(
            match["candidates"][1]["fidelity"], match["candidates"][0]["fidelity"]
        )
        self.assertEqual(match["family"], "Liberation Sans")
        self.assertEqual(match["decided_by"], "still")
        self.assertIn('font="Liberation Sans"', xml)
        self.assertNotIn('font="DejaVu Sans"', xml)
        stills = sorted(
            p.name for p in (self.dir / "out/seat").iterdir() if p.suffix == ".png"
        )
        self.assertEqual(stills, ["s1-text1-c1.png", "s1-text1-c2.png"])
        # A single candidate is seated under the track id and decided by overlap.
        single = R.Author(ev, self.dir / "single", fonts=fonts[:1], engine=engine)
        single.build(plan)
        (only,) = single.font_matches
        self.assertEqual(only["decided_by"], "overlap")
        self.assertEqual(len(only["candidates"]), 1)
        self.assertTrue((self.dir / "single/seat/s1-text1.png").exists())

    def test_the_five_closest_faces_are_seated(self):
        # Overlap ranks faces whose stems differ by a hair the same, and the
        # still tells them apart, so the five closest faces are each seated.
        ev, _, _ = self.drawn_text("own")
        fonts = [f for f in font_candidates() if f.family == "Inter"]
        self.assertGreaterEqual(len(fonts), 7)
        engine = fake_engine(self.dir)
        author = R.Author(ev, self.dir / "out", fonts=fonts, engine=engine)
        plan = Plan(fidelity=0.9)
        for shot in ev.shots:
            plan.shots.append(
                ShotPlan(shot, "native", background(author.frame(shot.t0)))
            )
        author.build(plan)
        (match,) = author.font_matches
        self.assertEqual(R.TEXT_CANDIDATES, 5)
        self.assertEqual(len(match["candidates"]), 5)
        self.assertEqual(
            len({(c["family"], c["weight"]) for c in match["candidates"]}), 5
        )
        stills = sorted(
            p.name
            for p in (self.dir / "out/seat").iterdir()
            if p.suffix == ".png" and "-c" in p.name
        )
        self.assertEqual(stills, [f"s1-text1-c{n}.png" for n in range(1, 6)])

    @staticmethod
    def soft_bar(sigma: float) -> tuple[np.ndarray, np.ndarray]:
        """A grey crop with a white bar whose edges are softened by `sigma`, and
        the crisp still of the same bar as `text_still_scene` renders it."""
        crop = np.full((60, 160, 3), 120, np.uint8)
        crop[20:40, 30:130] = 255
        crop = R.soften(crop, sigma) if sigma > 0 else crop
        m = R.TEXT_SEAT_MARGIN
        still = np.zeros((60 + 2 * m, 160 + 2 * m, 3), np.uint8)
        still[m + 20 : m + 40, m + 30 : m + 130] = 255
        return crop, still

    def test_still_fidelity_softens_the_ink_by_sigma(self):
        # The source's type has video-soft edges and the engine's ink is
        # crisp: softening the still's coverage by a pixel before it is
        # composited reproduces the crop better; sigma 0 is the crisp score.
        white = (255, 255, 255)
        crop, still = self.soft_bar(1.0)
        crisp = R.still_fidelity(crop, still, white, (0.0, 0.0))
        soft = R.still_fidelity(crop, still, white, (0.0, 0.0), sigma=1.0)
        self.assertGreater(soft, crisp)
        self.assertEqual(
            R.still_fidelity(crop, still, white, (0.0, 0.0), sigma=0.0), crisp
        )
        crop, still = self.soft_bar(0.0)
        crisp = R.still_fidelity(crop, still, white, (0.0, 0.0))
        self.assertLess(
            R.still_fidelity(crop, still, white, (0.0, 0.0), sigma=1.0), crisp
        )

    def test_fit_soften_keeps_the_sigma_that_reproduces_the_crop_best(self):
        white = (255, 255, 255)
        crop, still = self.soft_bar(1.0)
        crisp = R.still_fidelity(crop, still, white, (0.0, 0.0))
        sigma, record = R.fit_soften(crop, still, white, (0.0, 0.0), crisp)
        self.assertIn(sigma, R.TEXT_SOFTEN_SIGMAS)
        self.assertEqual(record["sigma"], sigma)
        self.assertEqual(len(record["fidelity"]), 1 + len(R.TEXT_SOFTEN_SIGMAS))
        self.assertEqual(record["fidelity"][0], round(crisp, 4))
        best = 1 + R.TEXT_SOFTEN_SIGMAS.index(sigma)
        self.assertEqual(max(record["fidelity"]), record["fidelity"][best])
        self.assertGreater(record["fidelity"][best], crisp)
        # A crisp source keeps the crisp ink: every softened still scores lower.
        crop, still = self.soft_bar(0.0)
        crisp = R.still_fidelity(crop, still, white, (0.0, 0.0))
        sigma, record = R.fit_soften(crop, still, white, (0.0, 0.0), crisp)
        self.assertEqual(sigma, 0.0)
        self.assertTrue(all(f < crisp for f in record["fidelity"][1:]))

    def test_text_ink_is_softened_to_the_source_edge(self):
        # The source bar's edges are a pixel soft; the engine's are crisp, so
        # the track's layers carry a blur of the fitted sigma, as the engine
        # renders a Gaussian of that radius.
        xml, match = self.weighted(bar=10, still=10, soft=1.0)
        soften = match["soften"]
        self.assertGreater(soften["sigma"], 0.0)
        self.assertEqual(len(soften["fidelity"]), 1 + len(R.TEXT_SOFTEN_SIGMAS))
        root = ET.fromstring(xml)
        effect = root.find(".//effects/effect[@id='s1-text1-soften']")
        assert effect is not None
        self.assertEqual(effect.get("type"), "blur")
        self.assertEqual(float(effect.get("radius", 0)), soften["sigma"])
        layer = root.find(".//layer[@id='s1-text1-1-layer']")
        assert layer is not None
        self.assertEqual(layer.get("effects"), "s1-text1-soften")
        # A crisp source keeps crisp ink and no effect.
        xml, match = self.weighted(bar=10, still=10)
        self.assertEqual(match["soften"]["sigma"], 0.0)
        self.assertNotIn("-soften", xml)

    def test_fit_origin_nudges_the_seat_by_a_pixel_when_the_crop_prefers_it(self):
        # The still's bar sits one pixel right of the crop's: the seat is
        # nudged left; a seat already on the ink stays, every neighbour lower.
        white = (255, 255, 255)
        crop, still = self.soft_bar(0.0)
        shifted = np.zeros_like(still)
        shifted[:, 1:] = still[:, :-1]
        base = R.still_fidelity(crop, shifted, white, (0.0, 0.0))
        (dx, dy), record = R.fit_origin(crop, shifted, white, (0.0, 0.0), 0.0, base)
        self.assertEqual((dx, dy), (-1.0, 0.0))
        self.assertEqual(record["dx"], -1.0)
        self.assertEqual(record["dy"], 0.0)
        self.assertEqual(record["fidelity"][0], round(base, 4))
        self.assertEqual(len(record["fidelity"]), 1 + len(R.TEXT_NUDGES))
        self.assertEqual(
            max(record["fidelity"]),
            record["fidelity"][1 + R.TEXT_NUDGES.index((-1, 0))],
        )
        base = R.still_fidelity(crop, still, white, (0.0, 0.0))
        nudge, record = R.fit_origin(crop, still, white, (0.0, 0.0), 0.0, base)
        self.assertEqual(nudge, (0.0, 0.0))
        self.assertTrue(all(f < round(base, 4) for f in record["fidelity"][1:]))

    def test_text_layers_are_nudged_to_the_crop_on_the_still(self):
        # A near-white mark above the bar's left end widens the measured ink
        # box by a row without thickening the stems, so the seat lands the
        # engine's bar a row high; the composite a row lower reproduces the
        # crop better and the layers follow it.
        xml, match = self.weighted(bar=10, still=10, halo=1)
        nudge = match["nudge"]
        self.assertEqual((nudge["dx"], nudge["dy"]), (0.0, 1.0))
        self.assertEqual(len(nudge["fidelity"]), 1 + len(R.TEXT_NUDGES))
        self.assertGreater(max(nudge["fidelity"]), nudge["fidelity"][0])
        self.assertEqual(
            self.placed(xml, "s1-text1-1-layer")[1],
            round(max(0, 38 - 2) + match["origin"][1], 2),
            "the recorded origin carries the nudge and the layer sits on it",
        )
        xml, match = self.weighted(bar=10, still=10)
        self.assertEqual((match["nudge"]["dx"], match["nudge"]["dy"]), (0.0, 0.0))

    def test_stem_width_is_the_mean_stroke_of_a_mask(self):
        # A horizontal bar's distance transform is exact: a bar `h` rows high
        # measures `h` for even `h`, and an empty mask measures nothing.
        self.assertEqual(R.stem_width(np.zeros((20, 60), np.uint8)), 0.0)
        bars = {}
        for h in (4, 8):
            mask = np.zeros((20, 60), np.uint8)
            mask[6 : 6 + h] = 255
            bars[h] = R.stem_width(mask)
        self.assertAlmostEqual(bars[4], 4.0, places=5)
        self.assertAlmostEqual(bars[8], 8.0, places=5)

    def test_weight_gap_compares_the_source_stems_with_the_still_stems(self):
        margin = R.TEXT_SEAT_MARGIN
        # Bars across the whole width, so the stems have no ends: exact widths.
        crop = np.full((30, 80, 3), 120, np.uint8)
        crop[10:18] = 255
        still = np.zeros((30 + 2 * margin, 80 + 2 * margin, 3), np.uint8)
        still[margin + 10 : margin + 14] = 255
        white = (255, 255, 255)
        self.assertAlmostEqual(R.weight_gap(crop, still, white), 4.0, places=5)
        thick = still.copy()
        thick[margin + 10 : margin + 22] = 255
        self.assertAlmostEqual(R.weight_gap(crop, thick, white), -4.0, places=5)
        self.assertEqual(R.weight_gap(crop, np.zeros_like(still), white), 0.0)

    def weighted(
        self,
        bar: int,
        still: int,
        gain: float = 1.0,
        soft: float = 0.0,
        halo: int = 0,
    ) -> tuple[str, dict]:
        """Author a `bar` px high source bar with an engine inking `still` px."""
        ev, _, fonts = self.drawn_bar("own", bar, soft=soft, halo=halo)
        engine = fake_engine(self.dir, heights={"DejaVu Sans": still}, stroke_gain=gain)
        out = self.dir / "out"
        author = R.Author(ev, out, fonts=fonts[:1], engine=engine)
        plan = Plan(fidelity=0.9)
        for shot in ev.shots:
            plan.shots.append(
                ShotPlan(shot, "native", background(author.frame(shot.t0)))
            )
        xml = author.build(plan).decode()
        (match,) = author.font_matches
        match["stills"] = sorted(
            p.name for p in (out / "seat").iterdir() if p.suffix == ".png"
        )
        return xml, match

    def test_text_weight_is_fitted_by_a_stroke_on_the_engine_still(self):
        # The engine's stems are 4 px thinner than the source's: a stroke of
        # the gap, capped at TEXT_STROKE_LIMIT, is tried on a still and kept
        # because the stroked still reproduces the crop better.
        xml, match = self.weighted(bar=10, still=6)
        weight = match["stroke"]
        self.assertEqual(weight["width"], R.TEXT_STROKE_LIMIT)
        self.assertEqual(weight["passes"], 1)
        self.assertEqual(weight["widths"], [R.TEXT_STROKE_LIMIT])
        self.assertEqual(len(weight["fidelity"]), 2)
        self.assertGreater(weight["fidelity"][1], weight["fidelity"][0])
        self.assertEqual(match["stills"], ["s1-text1-w1.png", "s1-text1.png"])
        asset = next(
            line
            for line in xml.splitlines()
            if 'id="s1-text1-1"' in line and "<text" in line
        )
        width = float(asset.split(' strokeWidth="')[1].split('"')[0])
        self.assertEqual(width, R.TEXT_STROKE_LIMIT)
        self.assertIn('strokeColor="#ffffff"', asset)

    def test_text_weight_stays_when_the_stems_already_agree(self):
        xml, match = self.weighted(bar=10, still=10)
        self.assertEqual(
            match["stroke"],
            dict(
                width=0.0,
                passes=0,
                widths=[],
                fidelity=[match["stroke"]["fidelity"][0]],
            ),
        )
        self.assertEqual(match["stills"], ["s1-text1.png"])
        self.assertNotIn("strokeWidth", xml)
        self.assertNotIn("strokeColor", xml)

    def test_a_stroke_that_reproduces_the_crop_worse_is_dropped(self):
        # This engine's stroke thins the bar instead, so the stroked still
        # scores lower; the rejected width is halved for a second trial, which
        # scores lower too, and no stroke is kept with both trials on record.
        xml, match = self.weighted(bar=10, still=8, gain=-2.0)
        weight = match["stroke"]
        self.assertEqual(weight["width"], 0.0)
        self.assertEqual(weight["passes"], 2)
        self.assertEqual(weight["widths"][1], round(weight["widths"][0] / 2, 2))
        self.assertLess(weight["fidelity"][1], weight["fidelity"][0])
        self.assertLess(weight["fidelity"][2], weight["fidelity"][0])
        self.assertEqual(
            match["stills"], ["s1-text1-w1.png", "s1-text1-w2.png", "s1-text1.png"]
        )
        self.assertNotIn("strokeWidth", xml)

    def drawn_bar(
        self,
        rights: str,
        height: int,
        width: int = 120,
        soft: float = 0.0,
        halo: int = 0,
    ) -> tuple[R.Evidence, list[int], list[R.FontFile]]:
        """A 2 s clip with one white bar over flat grey, read by OCR as HELLO.

        `soft` blurs the bar's edges by that many pixels, as video does to type;
        `halo` draws a near-white mark that many rows high over the bar's left
        end, as a soft accent would sit over type: the ink mask takes it in,
        so the measured box starts above the bar's own edge, while the stems
        it adds are too few to read as a thicker face.
        """
        image = Image.new("RGB", (320, 120), (120, 120, 120))
        ImageDraw.Draw(image).rectangle(
            [20, 40, 20 + width - 1, 40 + height - 1], fill=(255, 255, 255)
        )
        if halo > 0:
            ImageDraw.Draw(image).rectangle(
                [20, 40 - halo, 27, 39], fill=(215, 215, 215)
            )
        if soft > 0:
            image = Image.fromarray(R.soften(np.array(image), soft))
        return self.drawn("HELLO", image, [18, 38, width + 4, height + 4], rights)

    def drawn_text(
        self, rights: str, text: str = "HELLO", pad: int = 2
    ) -> tuple[R.Evidence, list[int], list[R.FontFile]]:
        """A 2 s clip with `text` in DejaVu Sans Bold over flat grey, and its evidence."""
        face = ImageFont.truetype(BOLD, 40)
        image = Image.new("RGB", (320, 120), (120, 120, 120))
        ImageDraw.Draw(image).text((20, 30), text, font=face, fill=(255, 255, 255))
        left, top, right, bottom = ImageDraw.Draw(image).textbbox(
            (20, 30), text, font=face
        )
        box = [left - pad, top - pad, right - left + 2 * pad, bottom - top + 2 * pad]
        return self.drawn(text, image, box, rights)

    def drawn(
        self, text: str, image: Image.Image, box: list[int], rights: str
    ) -> tuple[R.Evidence, list[int], list[R.FontFile]]:
        """The evidence of a 2 s clip of `image` with one white text track at `box`."""
        source = self.clip([np.array(image)] * 24)
        document = evidence_document(rights=rights, source=str(source))
        document["findings"][0]["value"].update(width=320, height=120)
        track = document["findings"][5]
        track["value"]["box"] = box
        track["value"]["keys"] = [
            dict(t=t, text=text, box=box, colour=[255, 255, 255]) for t in (0.0, 0.5)
        ]
        fonts = [
            f
            for f in font_candidates()
            if f.family == "DejaVu Sans" and f.weight == 700
        ]
        return load_evidence(self.write_evidence(document)), box, fonts

    def authored(
        self, rights: str, engine: Path | None, text: str = "HELLO", pad: int = 2
    ) -> tuple[str, R.Author, list[int]]:
        ev, box, fonts = self.drawn_text(rights, text, pad)
        author = R.Author(ev, self.dir / "out", fonts=fonts, engine=engine)
        plan = Plan(fidelity=0.9)
        for shot in ev.shots:
            plan.shots.append(
                ShotPlan(shot, "native", background(author.frame(shot.t0)))
            )
        return author.build(plan).decode(), author, box

    @staticmethod
    def placed(xml: str, ident: str) -> tuple[float, float]:
        layer = next(line for line in xml.splitlines() if f'id="{ident}"' in line)
        return (
            float(layer.split(' x="')[1].split('"')[0]),
            float(layer.split(' y="')[1].split('"')[0]),
        )

    def test_text_layers_follow_the_engine_still_not_the_preview(self):
        xml, author, box = self.authored("own", fake_engine(self.dir))
        (match,) = author.font_matches
        frame = author.frame(0.0)
        crop = frame[box[1] - 2 : box[1] + box[3] + 2, box[0] - 2 : box[0] + box[2] + 2]
        _, ink = R._ink(R.text_mask(crop, (255, 255, 255)))
        x, y = self.placed(xml, "s1-text1-1-layer")
        self.assertEqual((x, y), (box[0] - 2 + ink.x - 3, box[1] - 2 + ink.y - 5))
        self.assertEqual(match["origin"], [ink.x - 3, ink.y - 5])
        self.assertEqual(match["seat"]["passes"], 2)
        self.assertEqual(match["seat"]["width_error"], 0.0)
        self.assertNotEqual(
            (match["seat"]["dx"], match["seat"]["dy"]),
            (0.0, 0.0),
            "the still disagreed with the preview",
        )
        asset = next(
            line
            for line in xml.splitlines()
            if 'id="s1-text1-1"' in line and "<text" in line
        )
        self.assertIn(f'letterSpacing="{match["letter_spacing"]}"', asset)
        self.assertAlmostEqual(match["letter_spacing"], (ink.w - 120) / 4, places=2)
        self.assertTrue((self.dir / "out/seat/s1-text1.png").exists())

    def test_text_layers_sit_at_the_preview_origin_without_an_engine(self):
        xml, author, box = self.authored("own", None)
        (match,) = author.font_matches
        self.assertIsNone(match["seat"])
        x, y = self.placed(xml, "s1-text1-1-layer")
        self.assertEqual(
            (x, y), (box[0] - 2 + match["origin"][0], box[1] - 2 + match["origin"][1])
        )

    @staticmethod
    def rects(xml: str, prefix: str) -> list[dict[str, float]]:
        """The rect shapes whose id starts with `prefix`: x, y, width, height, alpha."""
        found = []
        for line in xml.splitlines():
            if f'id="{prefix}' not in line or 'shape="rect"' not in line:
                continue
            rect = {
                k: float(line.split(f' {k}="')[1].split('"')[0])
                for k in ("x", "y", "width", "height")
            }
            fill = line.split('fill="')[1].split('"')[0]
            rect["alpha"] = int(fill[7:9], 16) / 255 if len(fill) == 9 else 1.0
            found.append(rect)
        return found

    def test_study_envelopes_take_the_measured_ink_fraction(self):
        xml, author, box = self.authored("third-party", fake_engine(self.dir))
        self.assertEqual(author.font_matches, [])
        self.assertFalse((self.dir / "out/seat").exists(), "study mode renders no text")
        cells = self.rects(xml, "s1-text1-1-")
        self.assertEqual(len(cells), 1, "one word is one envelope")
        cell = cells[0]
        frame = author.frame(0.0)
        ink = frame.min(axis=2) > 187
        rows = np.flatnonzero(ink.any(axis=1))
        cols = np.flatnonzero(ink.any(axis=0))
        # The envelope is trimmed to the ink, not the padded key box.
        self.assertAlmostEqual(cell["x"], cols[0], delta=1.0)
        self.assertAlmostEqual(cell["y"], rows[0], delta=1.0)
        self.assertAlmostEqual(cell["x"] + cell["width"], cols[-1] + 1, delta=1.0)
        self.assertAlmostEqual(cell["y"] + cell["height"], rows[-1] + 1, delta=1.0)
        fraction = float(ink[rows[0] : rows[-1] + 1, cols[0] : cols[-1] + 1].mean())
        self.assertGreater(fraction, 0.2)
        self.assertLess(fraction, 0.8)
        self.assertAlmostEqual(cell["alpha"], fraction, delta=0.05)

    def test_study_envelopes_follow_the_ink_one_cell_per_word(self):
        xml, author, box = self.authored(
            "third-party", fake_engine(self.dir), text="HELLO WORLD", pad=6
        )
        cells = sorted(self.rects(xml, "s1-text1-1-"), key=lambda c: c["x"])
        self.assertEqual(len(cells), 2, "two words are two envelopes")
        hello, world = cells
        self.assertGreater(world["x"], hello["x"] + hello["width"] + 4, "a word gap")
        frame = author.frame(0.0)
        ink = frame.min(axis=2) > 187
        for cell in cells:
            x0, y0 = int(round(cell["x"])), int(round(cell["y"]))
            x1 = int(round(cell["x"] + cell["width"]))
            y1 = int(round(cell["y"] + cell["height"]))
            self.assertGreater(x0, box[0], "trimmed inside the padded box")
            self.assertGreater(y0, box[1])
            self.assertLess(y1, box[1] + box[3])
            self.assertTrue(ink[y0:y1, x0].any(), "left edge on ink")
            self.assertTrue(ink[y0:y1, x1 - 1].any(), "right edge on ink")
            self.assertTrue(ink[y0, x0:x1].any(), "top edge on ink")
            self.assertTrue(ink[y1 - 1, x0:x1].any(), "bottom edge on ink")
            fraction = float(ink[y0:y1, x0:x1].mean())
            self.assertAlmostEqual(cell["alpha"], fraction, delta=0.05)
        self.assertEqual(len(self.rects(xml, "s1-text1-2-")), 0, "one run")

    def test_ink_cells_split_on_gaps_trim_rows_and_stay_bounded(self):
        mask = np.zeros((20, 100), dtype=np.uint8)
        mask[4:12, 10:30] = 255  # a word
        mask[6:16, 33:35] = 255  # a 3 px letter gap, under 0.35 of the 14 px line
        mask[2:10, 60:80] = 255  # a 25 px word gap: next word
        cells = R.ink_cells(mask, gap=0.35)
        self.assertEqual(len(cells), 2)
        first, second = cells
        self.assertEqual((first.x, first.w), (0.1, 0.25))
        self.assertEqual((first.y, first.h), (0.2, 0.6))
        self.assertAlmostEqual(first.alpha, (8 * 20 + 10 * 2) / (12 * 25), places=2)
        self.assertEqual((second.x, second.y, second.w, second.h), (0.6, 0.1, 0.2, 0.4))
        self.assertEqual(second.alpha, 1.0)
        self.assertEqual(R.ink_cells(np.zeros((20, 100), dtype=np.uint8), 0.35), [])
        self.assertEqual(R.ink_cells(np.zeros((0, 0), dtype=np.uint8), 0.35), [])
        comb = np.zeros((10, 400), dtype=np.uint8)
        comb[:, ::8] = 255  # 50 one-pixel strokes, gaps of 7 px > 0.35 * 10
        bounded = R.ink_cells(comb, gap=0.35)
        self.assertEqual(len(bounded), R.STUDY_ENVELOPE_CELLS)
        self.assertEqual(R.ink_cells(comb, gap=0.35, limit=3)[0].x, 0.0)
        self.assertEqual(len(R.ink_cells(comb, gap=0.35, limit=3)), 3)

    def test_study_envelopes_fall_back_to_the_box_without_ink(self):
        ev, box, fonts = self.drawn_text("third-party")
        author = R.Author(ev, self.dir / "out", fonts=fonts)
        author.frame = lambda t: np.full((120, 320, 3), 120, dtype=np.uint8)  # type: ignore[method-assign]
        plan = Plan(fidelity=0.9)
        for shot in ev.shots:
            plan.shots.append(
                ShotPlan(shot, "native", background(author.frame(shot.t0)))
            )
        xml = author.build(plan).decode()
        cells = self.rects(xml, "s1-text1-1-")
        self.assertEqual(len(cells), 1)
        self.assertEqual(
            (cells[0]["x"], cells[0]["y"], cells[0]["width"], cells[0]["height"]),
            tuple(float(v) for v in box),
        )
        self.assertAlmostEqual(
            cells[0]["alpha"], R.STUDY_ENVELOPE_MIN_ALPHA, delta=0.01
        )


class PipelineTests(Base):
    """Run measure -> recreate -> verify on the synthetic motion-graphics clip."""

    def stub_engine(self, render_source: Path) -> Path:
        """An engine that ignores the scene and copies a fixed file to the render path."""
        path = self.dir / "stub-engine.sh"
        fake = fake_engine(self.dir)
        path.write_text(
            "#!/bin/sh\n"
            'case "$1" in validate) echo \'{"diagnostics":[]}\';; '
            f'render) exec "{fake}" "$@";; '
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
        self.assertIs(report["procedural"], True)
        self.assertEqual(report["raster_assets"], 0)
        self.assertNotIn("<image", (out / "recreate.scene.xml").read_text())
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

    def test_procedural_recreation_never_falls_back_to_raster(self):
        source, out = self.measured()
        black = self.clip([np.zeros((360, 640, 3), np.uint8)] * 36, name="black.mp4")
        report = R.recreate(
            out / "evidence.json", source, out, self.stub_engine(black), 0.9
        )
        self.assertEqual(report["passes"], 1)
        self.assertIs(report["procedural"], True)
        self.assertEqual(report["raster_assets"], 0)
        self.assertTrue(
            all(
                p["mode"] == "native"
                and p["native_ssim"] < 0.9
                and p["plate_ssim"] is None
                and "procedural" in p["reason"]
                for p in report["shots"]
            ),
            report["shots"],
        )

    def test_raster_opt_in_falls_back_when_render_misses_fidelity(self):
        source, out = self.measured()
        black = self.clip([np.zeros((360, 640, 3), np.uint8)] * 36, name="black.mp4")
        report = R.recreate(
            out / "evidence.json",
            source,
            out,
            self.stub_engine(black),
            0.9,
            allow_raster=True,
        )
        self.assertEqual(report["passes"], 2)
        self.assertIs(report["procedural"], False)
        self.assertGreater(report["raster_assets"], 0)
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
            out / "evidence.json",
            source,
            out / "study",
            self.stub_engine(black),
            0.9,
            allow_raster=True,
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

    def test_flashes_are_not_cuts(self) -> None:
        # A crossing after which the previous view is back within the window
        # is a flash, and so is any crossing inside that window (the pulse's
        # way out, when ffmpeg scores it at all); every other crossing is a
        # cut. Measure applies the same rule, so verify must not count what
        # measure rightly left out of the shot list.
        flashes = {12.633, 13.833}
        returns = flashes.__contains__
        self.assertEqual(
            V.collapse_flashes(
                [0.583, 0.6, 2.2, 12.633, 12.683, 13.833, 13.883, 13.917, 13.967, 14.3],
                returns,
                1 / 60,
            ),
            [0.583, 2.2, 14.3],
        )
        self.assertEqual(V.collapse_flashes([], returns, 1 / 60), [])

    def test_measured_cuts_drop_a_lighting_flash_but_keep_a_colour_cut(self) -> None:
        # Blue, one white frame, blue again, then a cut to orange. The white
        # frame is a flash (the view returns); blue to orange is a cut even
        # though both views are flat and grey-SSIM would call them alike.
        blue = np.full((36, 64, 3), (30, 60, 200), np.uint8)
        white = np.full((36, 64, 3), 255, np.uint8)
        orange = np.full((36, 64, 3), (240, 120, 30), np.uint8)
        frames = [blue] * 6 + [white] + [blue] * 5 + [orange] * 12
        clip = self.clip(frames, fps=12)
        raw = V.cuts(clip, 0.0, 2.0)
        self.assertEqual(raw, [0.5, 1.0])
        self.assertEqual(V.measured_cuts(clip, 0.0, 2.0, 1 / 12), [1.0])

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

    def test_typed_failures_exit_1_with_json(self):
        code, _, err = self.run_cli(["recreate", str(self.dir / "missing.json")])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err)["error"]["code"], "invalid_evidence")
        code, _, err = self.run_cli(
            ["verify", str(self.dir / "missing.json"), str(self.dir / "r.mp4")]
        )
        self.assertEqual(code, 1)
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
        self.assertEqual(code, 1)
        self.assertIn("error", json.loads(err))

    def test_out_of_range_options_are_usage_errors_exit_2(self):
        interval = ["--duration", "1", "--rights", "own"]
        for argv, flag in [
            (["measure", "v.mp4", "--start", "-1", *interval], "--start"),
            (["measure", "v.mp4", "--start", "nan", *interval], "--start"),
            (
                ["rev", "v.mp4", "--start", "0", "--duration", "0", "--rights", "own"],
                "--duration",
            ),
            (
                [
                    "orchestrate",
                    "v.mp4",
                    "--start",
                    "0",
                    "--duration",
                    "inf",
                    "--rights",
                    "own",
                ],
                "--duration",
            ),
            (["recreate", "e.json", "--fidelity", "0"], "--fidelity"),
            (
                ["rev", "v.mp4", "--start", "0", *interval, "--fidelity", "1.5"],
                "--fidelity",
            ),
        ]:
            with self.subTest(argv=argv):
                err = io.StringIO()
                with (
                    contextlib.redirect_stderr(err),
                    self.assertRaises(SystemExit) as ctx,
                ):
                    CLI.main(argv)
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("usage:", err.getvalue())
                self.assertIn(f"argument {flag}", err.getvalue())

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
        by_name = {t.name: t for t in tools}
        for name in ("recreate_scene", "rev_video"):
            schema = by_name[name].input_schema["properties"]
            self.assertEqual(schema["allow_raster"]["default"], False, name)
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
  <effects><effect id="soft" type="blur" radius="1.5"/></effects>
  <paints>
    <linearGradient id="sky" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" color="#000000"/>
      <stop offset="1" color="#ffffff"/>
    </linearGradient>
  </paints>
  <composition>
    <shape id="bg" name="background" start="0" end="2" x="0" y="0" shape="rect" width="64" height="36" fill="url(#sky)"/>
    <shape id="vec" name="vectorized sprite" start="0" end="1" x="5" y="6" shape="path" width="8" height="6" path="M0 0 L8 0 L8 6 Z M1 1 L2 1 L2 2 Z" fillRule="evenodd" fill="#00ff00"/>
    <group id="g" name="moving group" start="0" end="2" x="1" y="2" scaleX="2" scaleY="2" anchorX="3" anchorY="4" opacity="0.5" effects="soft">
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

    def exporter(self, scene: str, name: str = "run") -> X.Exporter:
        out = self.dir / name
        out.mkdir()
        self.clip([np.zeros((36, 64, 3), np.uint8)] * 24, name=f"{name}/recreate.mp4")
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

    def test_text_features_and_letter_spacing_become_style_fields(self):
        scene = self.SCENE.replace(
            '<image id="sprite"',
            '<text id="cap" text="11" width="20" height="12" size="10" color="#ffffff"'
            f' fontFile="{BOLD}" features="tnum, -kern" letterSpacing="2"/>\n'
            '    <image id="sprite"',
        ).replace(
            "  </composition>",
            '    <layer id="capl" name="caption" start="0" end="1" x="0" y="0"'
            ' asset="cap"/>\n  </composition>',
        )
        scene = scene.replace(
            '<image id="sprite"',
            '<text id="plain" text="22" width="20" height="12" size="10"'
            f' color="#ffffff" fontFile="{BOLD}"/>\n    <image id="sprite"',
        ).replace(
            "  </composition>",
            '    <layer id="plainl" name="plain" start="0" end="1" x="0" y="0"'
            ' asset="plain"/>\n  </composition>',
        )
        document = self.exporter(scene).document()
        self.assertEqual(X.validate_mcx(document), [])
        nodes = document["compositions"]["main"]["nodes"]
        style = document["textStyles"][nodes["capl"]["text"]["styleId"]]
        self.assertEqual(style["features"], {"tnum": 1, "kern": 0})
        self.assertEqual(style["trackingEm"], 0.2)
        plain_style = document["textStyles"][nodes["plainl"]["text"]["styleId"]]
        self.assertNotIn("features", plain_style)
        self.assertNotIn("trackingEm", plain_style)

    def test_scene_constructs_map_to_nodes_tracks_and_media(self):
        document = self.exporter(self.SCENE).document()
        self.assertEqual(X.validate_mcx(document), [])
        main = document["compositions"]["main"]
        self.assertEqual(
            main["passes"], [dict(kind="canvas", nodeIds=["bg", "vec", "g"])]
        )
        self.assertEqual(main["nodes"]["box"]["parentId"], "g")
        group = main["nodes"]["g"]
        self.assertEqual(group["transform"]["scale"], [2.0, 2.0, 1.0])
        self.assertEqual(group["transform"]["pivot"], [3.0, 4.0, 0.0])
        self.assertEqual(group["opacity"], 0.5)
        self.assertEqual(
            group["extensions"]["videorea.node.effects"],
            [dict(type="blur", radius=1.5)],
        )
        self.assertNotIn("extensions", main["nodes"]["box"])
        vec = main["nodes"]["vec"]["shape"]
        self.assertEqual(vec["primitive"], "path")
        self.assertEqual(vec["fillRule"], "evenodd")
        self.assertEqual(vec["commands"][0], dict(op="M", points=[[0.0, 0.0]]))
        self.assertEqual(vec["commands"][3], dict(op="Z", points=[]))
        self.assertEqual(len(vec["commands"]), 8)
        bg = main["nodes"]["bg"]
        self.assertEqual(bg["shape"]["fill"]["rgba"], [0.5, 0.5, 0.5, 1.0])
        paint = bg["extensions"]["videorea.paint.gradient"]
        self.assertEqual(paint["kind"], "linear")
        self.assertEqual(paint["vector"], [0.0, 0.0, 0.0, 1.0])
        self.assertEqual(paint["interpolationSpace"], "linear")
        # MCX fixes alpha to premultiplied-linear; the space the scene blends
        # in is recorded as a document extension so a consumer can reproduce
        # a display-encoded blend.
        self.assertEqual(
            document["extensions"]["videorea.composite.space"],
            dict(blend="linear", transfer="srgb"),
        )
        self.assertEqual(paint["stops"][1]["color"]["rgba"], [1.0, 1.0, 1.0, 1.0])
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

    def test_display_encoded_blending_is_recorded(self):
        scene = self.SCENE.replace(
            'background="#101010"/>', 'background="#101010" linearLight="false"/>'
        ).replace(
            '<linearGradient id="sky"',
            '<linearGradient id="sky" interpolationSpace="srgb"',
        )
        document = self.exporter(scene).document()
        self.assertEqual(X.validate_mcx(document), [])
        self.assertEqual(
            document["extensions"]["videorea.composite.space"],
            dict(blend="display-encoded", transfer="srgb"),
        )
        bg = document["compositions"]["main"]["nodes"]["bg"]
        paint = bg["extensions"]["videorea.paint.gradient"]
        self.assertEqual(paint["interpolationSpace"], "srgb")

    def test_blend_space_defects_are_typed_errors(self):
        defects = (
            ('background="#101010"/>', 'background="#101010" linearLight="maybe"/>'),
            (
                '<linearGradient id="sky"',
                '<linearGradient id="sky" interpolationSpace="hsl"',
            ),
        )
        for i, (old, new) in enumerate(defects):
            with self.subTest(defect=new):
                with self.assertRaises(RecreateError) as ctx:
                    self.exporter(
                        self.SCENE.replace(old, new), name=f"run{i}"
                    ).document()
                self.assertEqual(ctx.exception.code, "invalid_mcx")

    def test_keyed_effect_parameters_ride_in_the_effects_extension(self):
        # An effect whose radius is animated exports its key track beside the
        # static attributes, so a consumer reproduces the feather over time.
        scene = self.SCENE.replace(
            '<effect id="soft" type="blur" radius="1.5"/>',
            '<effect id="soft" type="blur" radius="1.5">'
            '<animate property="radius"><key time="0" value="1.5"/>'
            '<key time="2" value="4"/></animate></effect>',
        )
        document = self.exporter(scene).document()
        self.assertEqual(X.validate_mcx(document), [])
        group = document["compositions"]["main"]["nodes"]["g"]
        self.assertEqual(
            group["extensions"]["videorea.node.effects"],
            [
                dict(
                    type="blur",
                    radius=1.5,
                    keys=dict(
                        radius=[
                            dict(time=dict(n=0, d=1), value=1.5),
                            dict(time=dict(n=2, d=1), value=4.0),
                        ]
                    ),
                )
            ],
        )

    def test_malformed_scenes_are_typed_errors(self):
        for scene, message in (
            (
                self.SCENE.replace("<composition>", "<composition><blob/>"),
                "unsupported",
            ),
            (self.SCENE.replace('asset="sprite"', 'asset="nope"'), "unknown asset"),
            (
                self.SCENE.replace('fill="url(#sky)"', 'fill="url(#sea)"'),
                "unknown paint",
            ),
            (
                self.SCENE.replace(
                    'path="M0 0 L8 0 L8 6 Z M1 1 L2 1 L2 2 Z"', 'path="M0 0 Q1"'
                ),
                "path",
            ),
            (self.SCENE.replace('id="spr"', 'id="box"'), "duplicate"),
            (self.SCENE.replace('effects="soft"', 'effects="nope"'), "unknown effect"),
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

    def test_stroked_rounded_rect_exports_stroke_and_corner_radius(self):
        plain = 'shape="rect" width="10" height="5" fill="#c80a0a80"'
        self.assertIn(plain, self.SCENE)
        scene = self.SCENE.replace(
            plain,
            'shape="rounded-rect" radius="2" stroke="#000000" strokeWidth="1" '
            'strokePosition="inside" width="10" height="5" fill="#c80a0a80"',
        )
        document = self.exporter(scene).document()
        self.assertEqual(X.validate_mcx(document), [])
        shape = document["compositions"]["main"]["nodes"]["box"]["shape"]
        self.assertEqual(shape["primitive"], "rectangle")
        self.assertEqual(shape["cornerRadius"], 2.0)
        self.assertEqual(shape["stroke"]["rgba"], [0.0, 0.0, 0.0, 1.0])
        self.assertEqual(shape["strokeWidth"], 1.0)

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


class OrchestrationTests(Base):
    """The pipeline driven through the MCP server by a real stdio client."""

    def test_client_drives_the_four_tools_and_records_every_call(self):
        import orchestrate as O

        source = self.clip(self.motion_graphics(), audio=True)
        stub = PipelineTests.stub_engine(self, source)
        out = self.dir / "mcp-run"
        report = O.orchestrate(source, 0.0, 3.0, "own", out, stub, 0.9)
        self.assertEqual(report["native_share"], 1.0)
        self.assertIs(report["procedural"], True)
        self.assertEqual(report["raster_assets"], 0)
        self.assertEqual(report["orchestration"], str(out / "orchestration.json"))
        self.assertEqual(report, json.loads((out / "report.json").read_text()))
        record = json.loads((out / "orchestration.json").read_text())
        self.assertEqual(
            stat.S_IMODE((out / "orchestration.json").stat().st_mode), 0o600
        )
        self.assertEqual(record["transport"], "stdio")
        self.assertEqual(record["server"]["name"], "video-rea")
        self.assertEqual(set(record["tools"]), set(O.REQUIRED_TOOLS))
        self.assertEqual(
            [c["tool"] for c in record["calls"]],
            ["measure_video", "recreate_scene", "verify_render", "export_mcx_document"],
        )
        self.assertTrue(all(c["ok"] for c in record["calls"]))
        self.assertEqual(record["calls"][0]["arguments"]["rights"], "own")
        self.assertEqual(record["calls"][1]["arguments"]["allow_raster"], False)
        self.assertEqual(record["calls"][1]["result"]["raster_assets"], 0)
        self.assertIn("ssim_all", record["calls"][2]["result"])
        self.assertTrue(record["calls"][3]["result"]["valid"])
        self.assertEqual(record["status"], "completed")
        self.assertTrue((out / "recreate.mcx.json").is_file())

    def test_server_errors_are_recorded_then_raised(self):
        import orchestrate as O

        out = self.dir / "mcp-fail"
        # Relative paths are the caller's, not the server child's: they must
        # reach the server resolved, or the child probes the wrong file.
        relative = Path(os.path.relpath(self.dir / "missing.mp4"))
        self.assertFalse(relative.is_absolute())
        with self.assertRaises(RecreateError) as ctx:
            O.orchestrate(relative, 0.0, 1.0, "own", out, None, 0.9)
        self.assertEqual(ctx.exception.code, "probe_failed")
        record = json.loads((out / "orchestration.json").read_text())
        self.assertEqual(record["status"], "failed")
        self.assertEqual(len(record["calls"]), 1)
        self.assertIs(record["calls"][0]["ok"], False)
        self.assertEqual(record["calls"][0]["result"]["error"]["code"], "probe_failed")
        sent = record["calls"][0]["arguments"]
        self.assertEqual(sent["video"], str((self.dir / "missing.mp4").resolve()))
        self.assertEqual(sent["output"], str(out.resolve()))

    def test_protocol_defects_are_typed_errors(self):
        import orchestrate as O

        out = self.dir / "mcp-proto"
        with patch.object(O, "REQUIRED_TOOLS", (*O.REQUIRED_TOOLS, "ghost_tool")):
            with self.assertRaises(RecreateError) as ctx:
                O.orchestrate(self.dir / "x.mp4", 0.0, 1.0, "own", out, None, 0.9)
        self.assertEqual(ctx.exception.code, "mcp_protocol")
        self.assertIn("ghost_tool", str(ctx.exception))
        for bad in ({"nope": 1}, "prose", {"error": "flat"}):
            with self.assertRaises(RecreateError) as ctx:
                O.check_result("measure_video", bad, ("findings",))
            self.assertEqual(ctx.exception.code, "mcp_protocol")
        self.assertEqual(
            O.check_result("measure_video", {"findings": []}, ("findings",)),
            {"findings": []},
        )
        with self.assertRaises(RecreateError) as ctx:
            O.orchestrate(self.dir / "x.mp4", 0.0, 1.0, "own", out, None, 2.0)
        self.assertEqual(ctx.exception.code, "invalid_argument")

    def test_stalled_server_handshake_is_a_typed_failure_within_the_bound(self):
        # A child that never answers the MCP initialize request (a server that
        # fails to come up, or a sandbox that starves it) must not hang the
        # client forever: the handshake is bounded by HANDSHAKE_SECONDS and a
        # stall is reported as a typed mcp_protocol error.
        import orchestrate as O

        stub = self.dir / "stalled_server.py"
        stub.write_text("import sys\nsys.stdin.buffer.read()\n")
        with (
            patch.object(O, "SERVER", stub),
            patch.object(O, "HANDSHAKE_SECONDS", 0.5),
        ):
            with self.assertRaises(RecreateError) as caught:
                O.orchestrate(
                    self.dir / "missing.mp4", 0.0, 1.0, "own", self.dir / "o", None, 0.9
                )
        self.assertEqual(caught.exception.code, "mcp_protocol")
        self.assertIn("handshake", str(caught.exception))
        self.assertIn("0.5", str(caught.exception))
        record = json.loads((self.dir / "o" / "orchestration.json").read_text())
        self.assertEqual(record["calls"], [])
        self.assertIn("handshake", record["error"]["message"])

    def test_cli_orchestrate_reports_typed_failures(self):
        cli = CliTests()
        cli.dir = self.dir
        code, _, err = cli.run_cli(
            [
                "orchestrate",
                str(self.dir / "missing.mp4"),
                "--start",
                "0",
                "--duration",
                "1",
                "--rights",
                "own",
                "-o",
                str(self.dir / "o"),
            ]
        )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err)["error"]["code"], "probe_failed")


if __name__ == "__main__":
    unittest.main()
