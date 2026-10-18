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


class NearRectangleTests(unittest.TestCase):
    @staticmethod
    def bar_frame(height=480, quadrilateral=False):
        """Compression-like two-pixel edge steps bias the old radius median."""
        frame = np.full((520, 320, 3), 235, np.uint8)
        colour = (167, 138, 249)
        if quadrilateral:
            cv2.fillPoly(
                frame,
                [
                    np.array(
                        [[47, 20], [289, 20], [289, 19 + height], [20, 19 + height]]
                    )
                ],
                colour,
            )
        else:
            for row in range(height):
                left = 20 + (row // 7) % 3
                right = 290 - (row // 11) % 3
                frame[20 + row, left:right] = colour
        return frame

    def test_noisy_270_by_480_bar_is_rectangle(self):
        frame = self.bar_frame()
        measured = M._flat_geometry(frame, [20, 20, 270, 480], [167, 138, 249])
        self.assertEqual(measured["geometry"], dict(type="rectangle"))
        self.assertEqual(measured["box"], [20, 20, 270, 480])

    def test_displaced_quadrilateral_stays_polygon(self):
        measured = M._flat_geometry(
            self.bar_frame(quadrilateral=True), [20, 20, 270, 480], [167, 138, 249]
        )
        self.assertEqual(measured["geometry"]["type"], "polygon")
        self.assertEqual(len(measured["geometry"]["points"]), 4)

    def growing_shape(self, quadrilateral=False, heights=None):
        heights = [423, 450, 480] if heights is None else heights
        keys = [dict(t=i, box=[20, 20, 270, h]) for i, h in enumerate(heights)]
        shape = M._finding(
            "shape",
            0,
            3,
            dict(keys=keys, colour=[167, 138, 249]),
            "connected foreground colour tracks",
            [0, 1, 2],
            {},
            0.8,
            [],
        )
        frames = [(i, self.bar_frame(h, quadrilateral)) for i, h in enumerate(heights)]
        with patch("measure.decode_selected", return_value=iter(frames)):
            M.source_geometry(
                Path("unused.mkv"),
                {},
                [dict(t=i, frame=i) for i in range(3)],
                1,
                [],
                [shape],
                [],
            )
        return shape

    def test_polygon_size_jitter_keeps_geometry(self):
        for heights in ([478, 479, 480], [474, 477, 479], [474, 477, 480]):
            with self.subTest(heights=heights):
                shape = self.growing_shape(quadrilateral=True, heights=heights)
                if max(heights) - min(heights) <= 0.02 * 270:
                    self.assertEqual(shape["value"]["geometry"]["type"], "polygon")
                    self.assertNotIn("withheld_polygon", shape["evidence"]["metric"])
                else:
                    self.assertNotIn("geometry", shape["value"])

    def test_withheld_polygon_has_structured_points_and_key_box(self):
        shape = self.growing_shape(quadrilateral=True)
        measured = M._flat_geometry(
            self.bar_frame(423, True), [20, 20, 270, 423], [167, 138, 249]
        )
        self.assertEqual(
            shape["evidence"]["metric"]["withheld_polygon"],
            dict(
                points=measured["geometry"]["points"],
                key_box=shape["value"]["keys"][0]["box"],
            ),
        )
        self.assertEqual(
            shape["limitations"][-1],
            "A single-key absolute polygon cannot describe resizing boxes; geometry withheld.",
        )

    def test_withheld_polygon_rescales_to_source_pixels(self):
        for factor in (0.25, 0.4):
            with self.subTest(factor=factor):
                shape = self.growing_shape(quadrilateral=True)
                withheld = shape["evidence"]["metric"]["withheld_polygon"]
                # source_geometry stores both the fitted outline and key boxes
                # in analysis coordinates before the final _rescale pass.
                for key in shape["value"]["keys"]:
                    key["box"] = [x * factor for x in key["box"]]
                withheld["key_box"] = [x * factor for x in withheld["key_box"]]
                M._scale_geometry({"geometry": withheld}, factor)
                expected = {"geometry": {"points": [p[:] for p in withheld["points"]]}}
                M._scale_geometry(expected, 1 / factor)

                M._rescale([shape], factor)

                self.assertEqual(withheld["key_box"], shape["value"]["keys"][0]["box"])
                self.assertEqual(withheld["points"], expected["geometry"]["points"])
                x, y, width, height = withheld["key_box"]
                for px, py in withheld["points"]:
                    self.assertTrue(x - 1 <= px <= x + width + 1)
                    self.assertTrue(y - 1 <= py <= y + height + 1)

    def test_growing_bar_geometry_valid_for_every_key(self):
        shape = self.growing_shape()
        self.assertEqual(shape["value"]["geometry"], dict(type="rectangle"))
        self.assertEqual(len({tuple(k["box"][2:]) for k in shape["value"]["keys"]}), 3)

    def test_resizing_polygon_is_reported_as_limit(self):
        shape = self.growing_shape(quadrilateral=True)
        self.assertNotIn("geometry", shape["value"])
        self.assertTrue(
            any(
                "polygon" in limit and "resiz" in limit
                for limit in shape["limitations"]
            )
        )
