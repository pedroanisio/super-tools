"""V1c: view boundaries, gradual wipes and unobservable graphics cameras."""

import unittest
from unittest.mock import patch

import cv2
import numpy as np

import measure as M
import test_v1b as V1b


class V1cTests(unittest.TestCase):
    setUp = V1b.V1bTests.setUp
    clip = V1b.V1bTests.clip
    background = V1b.V1bTests.background
    motion = V1b.V1bTests.motion

    def measured(self, frames, fps=30):
        path = self.clip(frames, fps)
        with patch("measure.shutil.which", return_value=None):
            return M.measure(path, 0, len(frames) / fps, "own", self.dir / "out")

    def test_kinetic_text_one_shot_unidentifiable_camera(self):
        frames = []
        for i in range(60):
            f = np.full((180, 280, 3), [18, 26, 47], np.uint8)
            if 10 <= i < 20:
                f[20:160, 20:260] = 245
            if i >= 8:
                cv2.putText(
                    f,
                    "WORDS" if i < 30 else "TITLE",
                    (5 + i % 15, 55 + i % 3 * 45),
                    0,
                    1.1 + i % 10 * 0.08,
                    (245, 245, 245),
                    5,
                )
            frames.append(f)
        ev = self.measured(frames)
        shots = [f for f in ev["findings"] if f["kind"] == "shot"]
        self.assertEqual(len(shots), 1)
        cam = next(f for f in ev["findings"] if f["kind"] == "camera")
        self.assertFalse(cam["value"]["identifiable"])
        self.assertTrue(cam["value"]["reason"])
        self.assertLessEqual(cam["confidence"], 0.2)
        self.assertTrue(all(k["rotation"] == 0 for k in cam["value"]["samples"]))

    def test_textured_wipe_one_gradual_no_cut(self):
        a = self.background()
        b = np.flip(a, axis=1).copy()
        b[:] = np.clip(b.astype(float) * 0.6 + [70, 0, 20], 0, 255)
        frames = [a.copy() for _ in range(20)]
        for i in range(1, 16):
            f = a.copy()
            x = round(a.shape[1] * i / 15)
            f[:, :x] = b[:, :x]
            frames.append(f)
        frames += [b.copy() for _ in range(20)]
        ev = self.measured(frames)
        shots = [f for f in ev["findings"] if f["kind"] == "shot"]
        self.assertEqual(len(shots), 1)
        gradual = shots[0]["value"]["gradual_transitions"]
        self.assertEqual(len(gradual), 1)
        self.assertAlmostEqual(gradual[0]["t0"], 20 / 30, delta=2 / 30)
        self.assertAlmostEqual(gradual[0]["t1"], 34 / 30, delta=2 / 30)

    def test_moving_graphic_not_overlay(self):
        frames = self.motion(count=36)
        for i, f in enumerate(frames):
            x = 25 + i * 3
            f[35:110, x : x + 85] = np.round(
                f[35:110, x : x + 85] * 0.35 + np.array([15, 30, 55]) * 0.65
            )
        ev = self.measured(frames)
        self.assertEqual([f for f in ev["findings"] if f["kind"] == "overlay"], [])

    def test_animated_texture_is_not_a_sprite(self):
        frames = self.motion(count=36)
        # An independently animated textured subject introduces new colours,
        # but does not establish a connected, stable-colour foreground asset.
        image = self.background()
        for i, f in enumerate(frames):
            if i < 4:
                continue
            tile = np.roll(image[:70, :90], i * 3, axis=1).copy()
            tile[:, :, 0] = np.clip(tile[:, :, 0].astype(int) + 90, 0, 255)
            f[60:130, 80:170] = tile
        ev = self.measured(frames)
        self.assertEqual([f for f in ev["findings"] if f["kind"] == "sprite"], [])

    def test_panel_colour_and_box_must_hold_for_every_frame(self):
        frames = self.motion(count=36)
        for f in frames:
            f[20:90, 25:250] = np.round(f[20:90, 25:250] * 0.4 + [8, 12, 20])
        self.assertTrue(M._stable_panel(frames, [25, 20, 225, 70]))
        # A single intervening frame must not escape the lifetime check.
        changed = [f.copy() for f in frames]
        changed[11][20:90, 25:250] += 30
        self.assertFalse(M._stable_panel(changed, [25, 20, 225, 70]))
        moved = [f.copy() for f in frames]
        moved[11] = np.roll(moved[11], 4, axis=1)
        self.assertFalse(M._stable_panel(moved, [25, 20, 225, 70]))

    def test_shared_letterbox_does_not_hide_a_photo_cut(self):
        a, b = self.background(), np.flip(self.background(), axis=1).copy()
        a[:30] = b[:30] = 0
        a[-30:] = b[-30:] = 0
        b[30:-30] = 255 - b[30:-30]
        ev = self.measured([a] * 15 + [b] * 15)
        self.assertEqual(
            [f["value"]["start_frame"] for f in ev["findings"] if f["kind"] == "shot"],
            [0, 15],
        )

    def test_separate_stroke_appearances_do_not_merge_across_time(self):
        frames = []
        for i in range(65):
            f = np.full((180, 280, 3), 35, np.uint8)
            if 4 <= i <= 14 or 40 <= i <= 60:
                cv2.line(f, (120, 60), (150, 85), (169, 138, 250), 3)
            frames.append(f)
        ev = self.measured(frames)
        sprites = [f for f in ev["findings"] if f["kind"] == "sprite"]
        self.assertEqual(len(sprites), 2)
        self.assertEqual([f["t0"] for f in sprites], [4 / 30, 40 / 30])

    def test_short_dissolve_is_one_gradual(self):
        a = self.background()
        b = np.flip(a, axis=1).copy()
        b = np.clip(b.astype(float) * 0.3 + [140, 60, 100], 0, 255)
        frames = [
            np.round(a * (1 - i / 14) + b * (i / 14)).astype(np.uint8)
            for i in range(15)
        ]
        ev = self.measured(frames)
        shots = [f for f in ev["findings"] if f["kind"] == "shot"]
        self.assertEqual(len(shots), 1)
        self.assertEqual(len(shots[0]["value"]["gradual_transitions"]), 1)

    def test_graphic_mask_preserves_texture_inside_an_outline(self):
        frames = self.motion(count=24)
        for f in frames:
            cv2.rectangle(f, (25, 25), (250, 155), (169, 138, 250), 15)
        path = self.clip(frames)
        _, stream = M._probe(path)
        rows = M.scene_scores(path, 0, 0, 2)
        decoded, _ = M._decode(path, stream, rows)
        mask = M.camera_exclusions(decoded, np.zeros((180, 280), np.uint8))
        self.assertEqual(mask[90, 140], 0)
        keys, metric, _ = M.camera(decoded, [r["t"] for r in rows], mask)
        self.assertTrue(metric["identifiable"])
        self.assertAlmostEqual(keys[-1]["scale"], 1.046, delta=0.002)

    def test_static_photographic_texture_is_registration_support(self):
        path = self.clip([self.background()] * 24)
        _, stream = M._probe(path)
        rows = M.scene_scores(path, 0, 0, 2)
        frames, _ = M._decode(path, stream, rows)
        mask = M.camera_exclusions(frames, np.zeros((180, 280), np.uint8))
        keys, metric, _ = M.camera(frames, [r["t"] for r in rows], mask)
        self.assertTrue(metric["identifiable"])
        self.assertAlmostEqual(keys[-1]["scale"], 1, delta=0.002)
        self.assertAlmostEqual(keys[-1]["rotation"], 0, delta=0.01)

    def test_deforming_stroke_is_not_a_rigid_sprite(self):
        frames = []
        for i in range(36):
            f = np.full((180, 280, 3), 35, np.uint8)
            if i >= 4:
                # Equal boxes and colours are insufficient: the interior path
                # changes continuously after reaching its complete size.
                cv2.polylines(
                    f,
                    [
                        np.int32(
                            [[70, 40], [85, 55 + (i % 8) * 8], [110, 40], [140, 130]]
                        )
                    ],
                    False,
                    (169, 138, 250),
                    4,
                )
            frames.append(f)
        ev = self.measured(frames)
        self.assertEqual([f for f in ev["findings"] if f["kind"] == "sprite"], [])

    def test_hidden_cut_stays_exact(self):
        ev = self.measured(self.motion(cut=19))
        self.assertEqual(
            [f["value"]["start_frame"] for f in ev["findings"] if f["kind"] == "shot"],
            [0, 19],
        )


if __name__ == "__main__":
    unittest.main()
