"""Textured panels retain measured boundaries through reveals and flashes."""

import unittest

import numpy as np

import measure as M


class RegionTests(unittest.TestCase):
    def panel(self, bottom=150, rim=False):
        frame = np.full((200, 320, 3), 7, np.uint8)
        stripe = 25 * np.sin(np.arange(220) * np.pi / 12)
        frame[30:bottom, 50:270] = np.clip(
            np.array([150, 44, 40]) + stripe[:, None], 0, 255
        ).astype(np.uint8)
        if rim:
            frame[bottom : bottom + 18, 50:270] = (233, 163, 65)
        return frame

    def tracks(self, frames):
        return M._stage_shape_tracks(frames, [i / 10 for i in range(len(frames))], 1)

    def test_striped_rectangle_is_one_textured_track(self):
        tracks = self.tracks([self.panel()] * 10)
        self.assertEqual(len(tracks), 1)
        value = tracks[0]["value"]
        self.assertEqual(value["fill"], "textured")
        self.assertEqual(value["geometry"], {"type": "rectangle"})
        self.assertEqual(value["growth_keys"], value["keys"])
        np.testing.assert_allclose(value["colour"], [150, 44, 40], atol=2)
        np.testing.assert_allclose(value["texture_std"], [17.7] * 3, atol=1)
        np.testing.assert_allclose(value["keys"][0]["box"], [50, 30, 220, 120])

    def test_rising_bottom_keeps_top_and_track(self):
        tracks = self.tracks([self.panel(150 - 10 * i) for i in range(10)])
        self.assertEqual(len(tracks), 1)
        for key in tracks[0]["value"]["keys"]:
            expected = [50, 30, 220, 120 - round(key["t"] * 100)]
            np.testing.assert_allclose(key["box"], expected, atol=1)

    def test_flash_at_sample_is_substituted(self):
        frames = [self.panel()] * 10
        frames[5] = np.full_like(frames[0], 170)
        tracks = self.tracks(frames)
        self.assertEqual(len(tracks), 1)
        self.assertEqual((tracks[0]["t0"], tracks[0]["t1"]), (0, 1))
        self.assertNotIn(0.5, [key["t"] for key in tracks[0]["value"]["keys"]])
        self.assertIn([0.5, 0.4], tracks[0]["evidence"]["metric"]["substitutions"])

    def test_flat_rectangle_keeps_existing_finding(self):
        frame = self.panel()
        frame[30:150, 50:270] = (150, 44, 40)
        self.assertEqual(self.tracks([frame] * 10), [])
        shapes, _ = M.still_layout([frame] * 3, [0, 0.5, 0.9], [], 1)
        self.assertEqual(len(shapes), 1)
        self.assertNotIn("fill", shapes[0]["value"])
        self.assertEqual(shapes[0]["value"]["colour"], [150, 44, 40])
        self.assertEqual(shapes[0]["value"]["box"], [50, 30, 220, 120])

    def test_thin_strip_is_separate_track(self):
        tracks = self.tracks([self.panel(rim=True)] * 10)
        self.assertEqual(len(tracks), 2)
        rim = next(tr for tr in tracks if "fill" not in tr["value"])
        np.testing.assert_allclose(rim["value"]["box"], [50, 150, 220, 18])
        self.assertEqual(rim["value"]["colour"], [233, 163, 65])


if __name__ == "__main__":
    unittest.main()
