"""Regressions for reference drift, masked motion, exposed edges and event residuals."""

import unittest
from unittest.mock import patch

import cv2
import numpy as np

import measure as M
import test_v1b as V1b


class Round2Tests(unittest.TestCase):
    setUp = V1b.V1bTests.setUp
    clip = V1b.V1bTests.clip
    motion = V1b.V1bTests.motion
    background = V1b.V1bTests.background

    def test_camera_fit_preserves_reference_despite_late_bias(self):
        keys = [
            dict(
                t=i,
                scale=1 + 0.003 * i,
                rotation=0.0,
                tx=-i * 0.7,
                ty=-i * 0.2,
                correlation=1 if i < 5 else 0.79,
            )
            for i in range(12)
        ]
        for key in keys[5:]:
            key["tx"] -= 2
            key["scale"] += 0.01
        fitted, _ = M._fit(keys)
        self.assertEqual(fitted[0]["tx"], 0)
        self.assertEqual(fitted[0]["scale"], 1)

    def test_camera_masks_static_and_appearing_graphics(self):
        frames = self.motion(count=18)
        for i, f in enumerate(frames):
            f[5:65, 5:275] = 15
            f[110:170, 30:100] = [169, 138, 250]
            cv2.putText(f, "CREDIT", (10, 175), 0, 0.5, (255, 255, 255), 1)
            if i > 4:
                f[80:105, 210:260] = [169, 138, 250]
        mask = M.camera_exclusions(frames, np.zeros((180, 280), np.uint8))
        self.assertEqual(mask[130, 50], 1)
        self.assertEqual(mask[90, 230], 1)
        keys, _, _ = M.camera(frames, list(np.arange(18) / 12), mask)
        self.assertAlmostEqual(keys[-1]["tx"], -5.1, delta=0.6)

    def test_shallow_zoom_plate_exposed_at_bottom_edge(self):
        bg = self.background()
        frames, keys = [], []
        for i in range(12):
            s = 1 + 0.001 * i
            ty = -0.06 * i
            f = cv2.warpAffine(
                bg, np.float32([[s, 0, -0.2 * i], [0, s, ty]]), (280, 180)
            )
            f[10:82, 12:267] = np.round(
                f[10:82, 12:267] * 0.393 + np.array([10, 9, 13]) * 0.607
            )
            frames.append(f)
            keys.append(dict(t=i / 2, scale=s, rotation=0, tx=-0.2 * i, ty=ty))
        boxes = [dict(box=[12, 10, 255, 72], plate_samples=0)]
        M._refine_alpha(frames, keys, boxes)
        self.assertGreater(boxes[0]["plate_samples"], 10)
        self.assertAlmostEqual(boxes[0]["alpha"], 0.607, delta=0.05)

    def test_solid_bars_are_shapes_not_overlays(self):
        frames = self.motion(count=18)
        for f in frames:
            f[50:150, 40:75] = [169, 138, 250]
        _, boxes = M.overlays(frames)
        self.assertFalse(
            any(M._overlap(b["box"], [40, 50, 35, 100]) > 0.8 for b in boxes)
        )

    def test_shape_edges_refined_from_source_resolution(self):
        frame = np.full((540, 960, 3), 35, np.uint8)
        frame[211:451, 167:302] = [169, 138, 250]
        box = M.refine_box(frame, [168, 212, 132, 236], [169, 138, 250])
        self.assertEqual(box, [167, 211, 135, 240])

    def test_thin_tiny_and_text_regions_are_not_shapes(self):
        frames = [np.full((180, 280, 3), 35, np.uint8) for _ in range(12)]
        for f in frames:
            f[20:90, 40:41] = [169, 138, 250]
            f[20:22, 90:92] = [169, 138, 250]
            cv2.putText(f, "CREDIT", (10, 160), 0, 0.5, (255, 255, 255), 1)
        shapes, _ = M.events(
            frames, list(np.arange(12) / 12), np.zeros((180, 280), np.uint8)
        )
        self.assertEqual(shapes, [])

    def test_motion_residual_does_not_emit_photo_sprites(self):
        frames = self.motion(count=30)
        keys = [
            dict(t=i / 12, scale=1 + 0.002 * i, rotation=0, tx=-0.3 * i, ty=-0.1 * i)
            for i in range(30)
        ]
        _, sprites = M.events(
            frames, list(np.arange(30) / 12), np.zeros((180, 280), np.uint8), keys
        )
        self.assertEqual(sprites, [])

    def test_fragments_of_one_revealed_stroke_merge(self):
        frames = []
        for i in range(24):
            f = np.full((120, 200, 3), 35, np.uint8)
            if i >= 4:
                cv2.line(f, (120, 50), (127, 57), (169, 138, 250), 2)
            if i >= 7:
                cv2.line(f, (134, 57), (149, 40), (169, 138, 250), 2)
            frames.append(f)
        _, sprites = M.events(
            frames, list(np.arange(24) / 12), np.zeros((120, 200), np.uint8)
        )
        self.assertEqual(len(sprites), 1)
        self.assertEqual(sprites[0]["t0"], 4 / 12)

    def test_plate_regression_rejects_foreground_text_outliers(self):
        bg = self.background()
        frames, keys = [], []
        for i in range(8):
            f = cv2.warpAffine(bg, np.float32([[1, 0, i * 5], [0, 1, 0]]), (280, 180))
            f[20:100, 60:220] = np.round(
                f[20:100, 60:220] * 0.393 + np.array([10, 9, 13]) * 0.607
            )
            cv2.putText(f, "TEXT", (65, 75), 0, 1, (240, 240, 240), 2)
            frames.append(f)
            keys.append(dict(t=i / 2, scale=1, rotation=0, tx=i * 5, ty=0))
        boxes = [dict(box=[60, 20, 160, 80])]
        M._refine_alpha(frames, keys, boxes)
        self.assertAlmostEqual(boxes[0]["alpha"], 0.607, delta=0.04)
        np.testing.assert_allclose(boxes[0]["colour"], [10, 9, 13], atol=4)

    def test_stroke_crossing_overlay_keeps_its_complete_envelope(self):
        frames = []
        for i in range(24):
            f = np.full((120, 200, 3), 70, np.uint8)
            f[10:60, 10:190] = 25
            if i >= 4:
                cv2.line(f, (130, 70), (150, 45), (169, 138, 250), 3)
            frames.append(f)
        _, sprites = M.events(
            frames,
            list(np.arange(24) / 12),
            np.zeros((120, 200), np.uint8),
            excluded_regions=[[10, 10, 180, 50]],
        )
        self.assertEqual(len(sprites), 1)
        self.assertLessEqual(sprites[0]["value"]["keys"][-1]["box"][1], 45)

    def test_shape_blended_edges_use_source_gradient(self):
        frame = np.full((180, 280, 3), 35, np.uint8)
        frame[50:150, 40:75] = [169, 138, 250]
        frame = cv2.GaussianBlur(frame, (3, 3), 0.7)
        self.assertEqual(
            M.refine_box(frame, [42, 52, 31, 96], [169, 138, 250]), [40, 50, 35, 100]
        )

    def test_reveal_ignores_later_small_scale_drift(self):
        frames = []
        for i in range(70):
            f = np.full((120, 200, 3), 35, np.uint8)
            if i >= 4:
                length = min(20, i - 3) + max(0, (i - 35) // 12)
                cv2.line(
                    f, (120, 50), (120 + length, 50 + length // 2), (169, 138, 250), 3
                )
            frames.append(f)
        _, sprites = M.events(
            frames, list(np.arange(70) / 12), np.zeros((120, 200), np.uint8)
        )
        self.assertEqual(len(sprites), 1)
        self.assertLess(sprites[0]["value"]["reveal_interval"][1], 2.5)

    def test_frame_times_relative_and_pts_offset_retained(self):
        frames = [np.full((48, 64, 3), 35, np.uint8)] * 12
        path = self.clip(frames)
        real = M.scene_scores

        def shifted(*args):
            rows = real(*args)
            for row in rows:
                row["t"] += 0.0210286
            return rows

        with patch("measure.scene_scores", side_effect=shifted):
            ev = M.measure(path, 0, 1, "own", self.dir / "out")
        shot = next(f for f in ev["findings"] if f["kind"] == "shot")
        self.assertEqual(shot["evidence"]["frames"][0], 0)
        project = next(f["value"] for f in ev["findings"] if f["kind"] == "project")
        self.assertAlmostEqual(project["pts_offset"], 0.0210286)


if __name__ == "__main__":
    unittest.main()
