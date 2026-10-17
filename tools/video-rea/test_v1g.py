"""Shape-only geometry, stroke and static layout regressions."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image, ImageDraw

import measure as M
from test_v1e import write_clip

ROOT = Path(__file__).resolve().parents[2] / "generated/video-rea/v1g-a"


class V1gTests(unittest.TestCase):
    def setUp(self):
        ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)

    def test_static_card_and_pills_have_geometry_and_stroke(self):
        image = Image.new("RGB", (640, 360), (240, 230, 210))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle(
            (70, 40, 569, 319), radius=24, fill="white", outline=(25, 30, 35), width=3
        )
        draw.rounded_rectangle((120, 95, 399, 144), radius=25, fill=(25, 30, 35))
        draw.rounded_rectangle((180, 185, 499, 234), radius=25, fill=(210, 190, 150))
        path = write_clip(self.directory / "cards.mkv", [np.array(image)] * 12)
        with patch("measure.shutil.which", return_value=None):
            evidence = M.measure(path, 0, 1, "own", self.directory / "out")
        shapes = [f for f in evidence["findings"] if f["kind"] == "shape"]
        self.assertEqual(len(shapes), 3)
        card = max(shapes, key=lambda f: np.prod(f["value"]["box"][2:]))
        np.testing.assert_allclose(card["value"]["box"], [70, 40, 500, 280], atol=2)
        self.assertEqual(card["value"]["geometry"]["type"], "rounded_rectangle")
        self.assertAlmostEqual(card["value"]["geometry"]["radius_px"], 24, delta=3)
        self.assertAlmostEqual(card["value"]["stroke"]["width_px"], 3, delta=1)
        np.testing.assert_allclose(
            card["value"]["stroke"]["colour"], [25, 30, 35], atol=2
        )
        self.assertEqual(card["t0"], 0)
        self.assertEqual(card["t1"], 1)

        for expected in ([120, 95, 280, 50], [180, 185, 320, 50]):
            pill = min(
                [f for f in shapes if f is not card],
                key=lambda f: sum(
                    abs(a - b) for a, b in zip(expected, f["value"]["box"])
                ),
            )
            np.testing.assert_allclose(pill["value"]["box"], expected, atol=2)
            self.assertEqual(pill["value"]["geometry"]["type"], "rounded_rectangle")
            self.assertAlmostEqual(pill["value"]["geometry"]["radius_px"], 25, delta=3)

        # A pre-existing event can describe exposed background at the card's box.
        # It must remain, while the differently coloured static card is added.
        background = M._finding(
            "shape",
            0,
            1,
            dict(colour=[230, 230, 230], keys=[dict(t=0, box=[52, 30, 375, 210])]),
            "event baseline",
            [0],
            {},
            0.8,
            [],
        )
        with (
            patch("measure.shutil.which", return_value=None),
            patch("measure.events", return_value=([background], [])),
        ):
            evidence = M.measure(path, 0, 1, "own", self.directory / "background-out")
        cards = [
            f
            for f in evidence["findings"]
            if f["kind"] == "shape"
            and f["value"].get("box") == [70, 40, 500, 280]
            and min(f["value"]["colour"]) >= 250
        ]
        self.assertEqual(len(cards), 1)

    def test_smooth_shading_does_not_hide_an_outlined_card(self):
        yy, xx = np.mgrid[:180, :300]
        frame = np.full((180, 300, 3), (235, 225, 205), np.uint8)
        cv2.rectangle(frame, (30, 25), (270, 155), (20, 20, 25), 3)
        fill = np.repeat(
            np.clip(239 + xx[28:153, 33:268] / 20, 0, 255)[:, :, None], 3, axis=2
        ).astype(np.uint8)
        frame[28:153, 33:268] = fill
        shapes, _ = M.still_layout([frame] * 3, [0, 0.5, 1], [], 1.5)
        self.assertEqual(len(shapes), 1)
        np.testing.assert_allclose(
            shapes[0]["value"]["box"], [29, 24, 243, 133], atol=4
        )

    def test_still_geometry_separates_ellipse_polygon_and_rectangle(self):
        for kind in ("ellipse", "polygon", "rectangle"):
            frame = np.full((160, 240, 3), 235, np.uint8)
            if kind == "ellipse":
                cv2.ellipse(frame, (120, 80), (80, 35), 0, 0, 360, (40, 70, 110), -1)
            elif kind == "polygon":
                cv2.fillPoly(
                    frame, [np.array([[30, 130], [120, 20], [210, 130]])], (40, 70, 110)
                )
            else:
                frame[30:130, 40:200] = (40, 70, 110)
            found = M._flat_geometry(frame, [30, 20, 181, 111], [40, 70, 110])
            self.assertEqual(found["geometry"]["type"], kind)
            self.assertNotIn("stroke", found)
        fallback = M._flat_geometry(frame, [0, 0, 4, 4], [0, 0, 0])
        self.assertEqual(fallback["box"], [0, 0, 4, 4])

    def test_background_region_bounded_by_card_is_not_shape(self):
        frame = np.full((360, 640, 3), (20, 20, 20), np.uint8)
        frame[1:-1, 1:-1] = 230
        cv2.rectangle(frame, (0, 60), (630, 320), (20, 20, 20), 3)
        cv2.rectangle(frame, (40, 60), (630, 320), (20, 20, 20), 3)
        frame[64:317, 44:627] = 255
        shapes, _ = M.still_layout([frame] * 3, [0, 0.5, 1], [], 1.5)
        self.assertFalse(
            any(
                np.linalg.norm(np.array(tr["value"]["colour"]) - 230) < 3
                for tr in shapes
            )
        )

        # A later background change must not turn the earlier enclosed cream
        # background into a card. The enclosed fill stays the same colour.
        enclosed = np.full((180, 300, 3), 230, np.uint8)
        cv2.rectangle(enclosed, (50, 30), (249, 149), (20, 20, 20), 3)
        _, labels = cv2.connectedComponents(
            cv2.inRange(enclosed, (230, 230, 230), (230, 230, 230))
        )
        later = enclosed.copy()
        later[labels == labels[5, 5]] = (100, 70, 40)
        shapes, _ = M.still_layout([enclosed, enclosed, later], [0, 0.5, 1], [], 1.5)
        self.assertFalse(
            any(
                np.linalg.norm(np.array(tr["value"]["colour"]) - 230) < 3
                for tr in shapes
            )
        )
