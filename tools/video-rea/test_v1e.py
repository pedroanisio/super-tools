"""V1e: initially visible foreground and fine-textured static registration."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

import measure as M


def disc_frames(textured=True, moving=True):
    """Fixed sigma-six RGB noise and gradient; an 80px two-colour disc."""
    yy, xx = np.mgrid[:360, :640]
    base = np.stack([45 + xx / 12, 65 + yy / 10, 100 + xx / 20], axis=2)
    if textured:
        base += np.random.default_rng(510).normal(0, 6, base.shape)
    else:
        base[:] = [45, 65, 100]
    base = np.clip(base, 0, 255).astype(np.uint8)
    frames = []
    for i in range(48):
        f = base.copy()
        centre = (round(80 + (100 * i / 12 if moving else 0)), 150)
        cv2.circle(f, centre, 40, (250, 200, 40), -1)
        cv2.circle(f, centre, 14, (200, 30, 30), -1)
        frames.append(f)
    return frames


def write_clip(path, frames, fps=12):
    """Encode generated RGB pixels losslessly, also usable by CLI verification."""
    h, w = frames[0].shape[:2]
    subprocess.run(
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
            "-y",
            str(path),
        ],
        input=b"".join(f.tobytes() for f in frames),
        check=True,
        capture_output=True,
    )
    return path


class V1eTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[2] / "generated/video-rea/v1e"
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.tmp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def measured(self, frames):
        path = write_clip(self.dir / "source.mkv", frames)
        with patch("measure.shutil.which", return_value=None):
            return M.measure(path, 0, len(frames) / 12, "own", self.dir / "out")

    def check_disc(self, textured):
        ev = self.measured(disc_frames(textured))
        sprites = [f for f in ev["findings"] if f["kind"] == "sprite"]
        self.assertEqual(len(sprites), 1)
        tr = sprites[0]
        self.assertEqual(tr["t0"], 0)
        self.assertAlmostEqual(tr["t1"], 47 / 12, places=5)
        self.assertEqual(len(tr["value"]["keys"]), 48)
        for k in tr["value"]["keys"]:
            x, y, w, h = k["box"]
            np.testing.assert_allclose(
                [x + w / 2, y + h / 2], [80 + 100 * k["t"], 150], atol=3
            )
            np.testing.assert_allclose([w, h], [80, 80], atol=3)
        cam = next(f for f in ev["findings"] if f["kind"] == "camera")
        self.assertEqual(cam["value"]["identifiable"], textured)
        if textured:
            for k in cam["value"]["samples"]:
                np.testing.assert_allclose(
                    [k["scale"], k["tx"], k["ty"]], [1, 0, 0], atol=0.002
                )
            self.assertGreater(cam["confidence"], 0.5)
        else:
            support = cam["evidence"]["metric"]["textured_support_fraction"]
            self.assertIn(f"{100 * support:.1f}%", cam["value"]["reason"])
            self.assertIn("1%", cam["value"]["reason"])
        return ev

    def test_disc_visible_at_start_on_fine_texture(self):
        self.check_disc(True)

    def test_disc_visible_at_start_on_flat_background(self):
        self.check_disc(False)

    def test_stationary_textured_element_is_background(self):
        frames = disc_frames(moving=False)
        tile = np.random.default_rng(16).integers(0, 255, (50, 65, 3), dtype=np.uint8)
        for f in frames:
            f[200:250, 200:265] = tile
        ev = self.measured(frames)
        self.assertEqual([f for f in ev["findings"] if f["kind"] == "sprite"], [])

    def test_late_tick_strokes_keep_appear_frames(self):
        frames = [np.full((180, 280, 3), [30, 45, 65], np.uint8) for _ in range(72)]
        for i, f in enumerate(frames):
            for k, onset in enumerate((4, 16, 28, 40, 52)):
                if i >= onset:
                    x, y = 25 + k * 48, 70
                    n = min(12, i - onset + 1)
                    points = np.array(
                        [[x, y], [x + min(n, 4), y + min(n, 4)], [x + n, y + 8 - n]]
                    )
                    cv2.polylines(f, [points], False, (169, 138, 250), 3)
        ev = self.measured(frames)
        sprites = sorted(
            (f for f in ev["findings"] if f["kind"] == "sprite"), key=lambda f: f["t0"]
        )
        self.assertEqual(len(sprites), 5)
        np.testing.assert_allclose(
            [f["t0"] * 12 for f in sprites], [4, 16, 28, 40, 52], atol=1
        )

    def test_identity_on_dense_fine_noise_and_near_flat_guard(self):
        for textured in (True, False):
            frames = disc_frames(textured=textured)
            if not textured:
                # Near-flat noise must not qualify as registration texture.
                noise = np.random.default_rng(14).normal(0, 0.5, frames[0].shape)
                frames = [
                    np.clip(f.astype(float) + noise, 0, 255).astype(np.uint8)
                    for f in frames
                ]
            keys, metric, limits = M.camera(
                frames[::6],
                [i / 12 for i in range(0, 48, 6)],
                np.zeros((360, 640), np.uint8),
            )
            self.assertEqual(metric["identifiable"], textured)
            if textured:
                self.assertFalse(limits)
                self.assertIn("Static identity", metric["reason"])
                self.assertTrue(
                    all(k["scale"] == 1 and k["tx"] == 0 and k["ty"] == 0 for k in keys)
                )
            else:
                self.assertIn("< 1% required.", metric["reason"])
                self.assertEqual(metric["reason"].count("Textured support"), 1)
                self.assertEqual(metric["reason"].count("Dense texture"), 1)
                self.assertNotIn("Camera not identifiable:", metric["reason"])
                self.assertNotIn("Textured registration support", metric["reason"])

    def test_bars_present_at_later_shot_start_keep_shape_tracks(self):
        frames = []
        for i in range(24):
            f = np.full((180, 280, 3), 35, np.uint8)
            f[50:150, 40:75] = [169, 138, 250]
            f[50 + max(0, i - 10) * 3 : 150, 180:215] = [232, 86, 27]
            frames.append(f)
        shapes, sprites = M.events(
            frames, [13.333 + i / 12 for i in range(24)], np.zeros((180, 280), np.uint8)
        )
        self.assertEqual(len(shapes), 2)
        self.assertFalse(sprites)
        self.assertTrue(all(f["t0"] == 13.333 for f in shapes))

    def test_zooming_texture_under_fixed_panel_is_background(self):
        yy, xx = np.mgrid[:180, :280]
        gray = 110 + 70 * np.sin(xx / 7) + 20 * np.cos(yy / 9)
        bg = np.stack(
            [np.minimum(gray + 90, 255), gray * 0.2, gray * 0.4], axis=2
        ).astype(np.uint8)
        frames, keys = [], []
        mask = np.zeros((180, 280), np.uint8)
        mask[15:100, 12:267] = 1
        for i in range(54):
            matrix = np.float32(
                [[1 + i * 0.002, 0, -i * 0.3], [0, 1 + i * 0.002, -i * 0.1]]
            )
            f = cv2.warpAffine(bg, matrix, (280, 180), borderMode=cv2.BORDER_REFLECT)
            f[mask > 0] = np.round(f[mask > 0] * 0.393 + np.array([10, 9, 13]) * 0.607)
            frames.append(f)
            keys.append(
                dict(
                    t=i / 12, scale=1 + i * 0.002, rotation=0, tx=-i * 0.3, ty=-i * 0.1
                )
            )
        _, sprites = M.events(
            frames,
            [i / 12 for i in range(54)],
            mask,
            keys,
            excluded_regions=[[12, 15, 255, 85]],
        )
        self.assertFalse(sprites)
