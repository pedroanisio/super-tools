"""Synthetic V1b regressions; no acceptance source or scene is consulted."""

import unittest
from unittest.mock import patch

import cv2
import numpy as np

import measure as M
import test_video_rea as V1


class V1bTests(unittest.TestCase):
    setUp = V1.VideoReaTests.setUp
    clip = V1.VideoReaTests.clip

    def decoded(self, frames, fps=12):
        path = self.clip(frames, fps)
        _, stream = M._probe(path)
        rows = M.scene_scores(path, 0, 0, len(frames) / fps)
        decoded, _ = M._decode(path, stream, rows)
        return path, decoded, [r["t"] for r in rows]

    def background(self):
        rng = np.random.default_rng(177)
        return cv2.GaussianBlur(
            rng.integers(20, 240, (180, 280, 3), dtype=np.uint8), (5, 5), 0
        )

    def motion(self, count=36, cut=None, rotation=0):
        bg = self.background()
        frames = []
        for i in range(count):
            j = i if cut is None or i < cut else i - cut
            scale = 1 + j * 0.002
            theta = np.deg2rad(rotation * j / max(1, count - 1))
            tx = -j * 0.3 + (28 if cut is not None and i >= cut else 0)
            matrix = np.float32(
                [
                    [scale * np.cos(theta), -scale * np.sin(theta), tx],
                    [scale * np.sin(theta), scale * np.cos(theta), -j * 0.1],
                ]
            )
            frames.append(
                cv2.warpAffine(bg, matrix, (280, 180), borderMode=cv2.BORDER_REFLECT)
            )
        return frames

    def measure(self, frames):
        path = self.clip(frames)
        with patch("measure.shutil.which", return_value=None):
            return M.measure(path, 0, len(frames) / 12, "own", self.dir / "out")

    def test_hidden_cut_reframed_crop_exact_frame(self):
        ev = self.measure(self.motion(cut=19))
        shots = [f for f in ev["findings"] if f["kind"] == "shot"]
        self.assertEqual([f["value"]["start_frame"] for f in shots], [0, 19])
        metric = shots[1]["evidence"]["metric"]["cut_evidence"]
        self.assertLess(metric["scene_score"], 0.3)
        self.assertGreater(metric["difference_jump"], 4)
        self.assertIn("difference_jump", metric)
        self.assertIn("transform_jump_px", metric)

    def test_camera_per_shot_rotation_reported_but_small_rotation_dropped(self):
        ev = self.measure(self.motion(cut=19, rotation=0.02))
        cams = [f for f in ev["findings"] if f["kind"] == "camera"]
        self.assertEqual(len(cams), 2)
        for cam in cams:
            self.assertEqual(cam["value"]["samples"][0]["scale"], 1)
            self.assertAlmostEqual(
                cam["value"]["samples"][-1]["scale"],
                1.036 if cam is cams[0] else 1.032,
                delta=0.002,
            )
            self.assertLess(abs(cam["value"]["samples"][-1]["rotation"]), 0.05)
            self.assertTrue(all(k["rotation"] == 0 for k in cam["value"]["keyframes"]))
            end = cam["value"]["samples"][-1]
            self.assertAlmostEqual(
                end["tx"], -5.4 if cam is cams[0] else -5.696, delta=0.5
            )
            self.assertAlmostEqual(
                end["ty"], -1.8 if cam is cams[0] else -1.6, delta=0.5
            )
            self.assertIn("rotation", end)
        _, frames, times = self.decoded(self.motion(rotation=1))
        keys, _, _ = M.camera(frames, times, np.zeros((180, 280), np.uint8))
        self.assertAlmostEqual(keys[-1]["rotation"], 1, delta=0.05)

    def test_translucent_overlay_under_zooming_camera(self):
        for brightness in (1.0, 0.2):
            with self.subTest(brightness=brightness):
                frames = self.motion(count=54)
                for f in frames:
                    f[:] = np.round(f * brightness).astype(np.uint8)
                    f[15:82, 12:267] = np.round(
                        0.393 * f[15:82, 12:267] + 0.607 * np.array([10.5, 9.4, 13.1])
                    ).astype(np.uint8)
                ev = self.measure(frames)
                panels = [f["value"] for f in ev["findings"] if f["kind"] == "overlay"]
                self.assertTrue(panels)
                panel = min(panels, key=lambda p: abs(p["box"][2] - 255))
                np.testing.assert_allclose(panel["box"], [12, 15, 255, 67], atol=2)
                self.assertAlmostEqual(panel["alpha"], 0.607, delta=0.05)
                self.assertIn("motion-exposed", panel["alpha_method"])
                self.assertGreater(panel["plate_samples"], 10)

    def test_textureless_plate_appearance_is_not_hidden_cut(self):
        frames = []
        for i in range(18):
            f = np.full((180, 280, 3), 35, np.uint8)
            if i >= 4:
                f[50:150, 40:75] = [169, 138, 250]
            frames.append(f)
        ev = self.measure(frames)
        self.assertEqual(len([f for f in ev["findings"] if f["kind"] == "shot"]), 1)
        shapes = [f for f in ev["findings"] if f["kind"] == "shape"]
        self.assertEqual(len(shapes), 1)
        self.assertAlmostEqual(shapes[0]["t0"], 4 / 12, delta=1 / 12)
        # The second shot may start with its bars already present.
        for i, f in enumerate(frames):
            f[:] = 35
            f[50 + i * 3 : 150, 40:75] = [169, 138, 250]
        _, decoded, times = self.decoded(frames)
        shapes, _ = M.events(decoded, times, np.zeros((180, 280), np.uint8))
        self.assertEqual(len(shapes), 1)
        self.assertEqual(shapes[0]["t0"], 0)
        self.assertEqual(shapes[0]["value"]["keys"][-1]["box"], [40, 101, 35, 49])

    def test_bars_appear_then_shrink_keep_one_id(self):
        frames = []
        for i in range(30):
            f = np.full((180, 280, 3), 35, np.uint8)
            if i >= 4:
                f[50:150, 40:75] = [169, 138, 250]
                top = 50 + max(0, i - 14) * 3
                f[top:150, 180:215] = [232, 86, 27]
            frames.append(f)
        _, decoded, times = self.decoded(frames)
        shapes, _ = M.events(decoded, times, np.zeros((180, 280), np.uint8))
        self.assertEqual(len(shapes), 2)
        bar = max(shapes, key=lambda tr: tr["value"]["keys"][0]["box"][0])
        self.assertAlmostEqual(bar["t0"], 4 / 12, delta=1 / 12)
        self.assertEqual(bar["value"]["keys"][-1]["box"], [180, 95, 35, 55])
        self.assertEqual(bar["t1"], times[-1])
        self.assertAlmostEqual(
            bar["value"]["size_segments"][-1]["velocity_px_s"][1], 36, delta=1.8
        )
        self.assertAlmostEqual(
            bar["value"]["size_segments"][-1]["velocity_px_s"][3], -36, delta=1.8
        )

    def test_counter_digit_churn_one_counter_no_sprites(self):
        frames = []
        for i in range(30):
            f = np.full((180, 280, 3), 35, np.uint8)
            cv2.putText(
                f,
                f"{8 + i * 2}.00%",
                (45, 75),
                cv2.FONT_HERSHEY_SIMPLEX,
                1,
                [240, 240, 240],
                2,
            )
            frames.append(f)
        path = self.clip(frames)
        real_run = M._run

        def run(args, data=None):
            if args[0] != "tesseract":
                return real_run(args, data)
            idx = run.calls
            run.calls += 1
            return (
                "level\tblock_num\tpar_num\tline_num\tleft\ttop\twidth\theight\tconf\ttext\n"
                f"5\t1\t1\t1\t45\t50\t150\t30\t99\t{8 + idx * 12}.00%\n"
            ).encode()

        run.calls = 0
        with (
            patch("measure.shutil.which", return_value="/fake/tesseract"),
            patch("measure._run", side_effect=run),
        ):
            ev = M.measure(path, 0, 2.5, "own", self.dir / "out")
        texts = [f for f in ev["findings"] if f["kind"] == "text"]
        self.assertEqual(len(texts), 1)
        self.assertEqual(texts[0]["value"]["type"], "counter")
        self.assertGreater(len(texts[0]["value"]["keys"]), 3)
        self.assertEqual([f for f in ev["findings"] if f["kind"] == "sprite"], [])

    def test_five_strokes_reveal_and_drift_one_track_each(self):
        frames = []
        for i in range(110):
            f = np.full((180, 280, 3), 35, np.uint8)
            for k in range(5):
                age = i - (4 + 20 * k)
                if age < 0:
                    continue
                x = 200 - i // 8
                y = 20 + k * 30
                length = min(20, age + 1)
                cv2.line(f, (x, y), (x + length, y + length // 2), (169, 138, 250), 3)
            frames.append(f)
        _, decoded, times = self.decoded(frames)
        _, sprites = M.events(decoded, times, np.zeros((180, 280), np.uint8))
        self.assertEqual(len(sprites), 5)
        for k, tr in enumerate(sorted(sprites, key=lambda t: t["t0"])):
            self.assertAlmostEqual(tr["t0"], (4 + 20 * k) / 12, delta=1 / 12)
            self.assertGreater(tr["value"]["reveal_interval"][1], tr["t0"])
            self.assertEqual(tr["t1"], times[-1])
            self.assertLess(
                tr["value"]["keys"][-1]["box"][0], tr["value"]["keys"][0]["box"][0]
            )


if __name__ == "__main__":
    unittest.main()
