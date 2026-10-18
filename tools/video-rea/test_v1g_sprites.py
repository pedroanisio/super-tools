"""Sparse animated ink retains identity through scale, clipping and contact."""

import unittest

import cv2
import numpy as np

import measure as M


class SparseSpriteTests(unittest.TestCase):
    def clip(self, pencil=False, clipped=False, ground=False):
        frames, boxes = [], []
        for i in range(31):
            frame = np.full((240, 400, 3), (232, 224, 211), np.uint8)
            scale = 1 - i / 60
            x, y = 70 + 3 * i, -25 if clipped else 25
            height, width = round(160 * scale), round(60 * scale)
            ink = np.zeros(frame.shape[:2], np.uint8)
            points = np.array(
                [
                    [x, y],
                    [x + width // 2, y + height // 2],
                    [x, y + height],
                    [x + width, y + height],
                ],
                np.int32,
            )
            cv2.polylines(ink, [points], False, 1, max(3, round(6 * scale)))
            if pencil:
                # Disconnected, then touching the knee, then disconnected again.
                offset = 25 if i < 10 or i >= 21 else 0
                px = x + width // 2 + offset
                cv2.line(ink, (px, y + height // 3), (px, y + 2 * height // 3), 2, 5)
            expected = cv2.boundingRect(ink)
            frame[ink == 1] = (15, 15, 20)
            frame[ink == 2] = (240, 180, 50)
            if ground:
                cv2.line(frame, (0, y + height), (399, y + height), (15, 15, 20), 2)
            frames.append(frame)
            boxes.append(expected)
        return frames, boxes

    def assert_track(self, **options):
        frames, expected = self.clip(**options)
        _, sprites = M.events(
            frames,
            [i / 30 for i in range(len(frames))],
            np.zeros(frames[0].shape[:2], np.uint8),
        )
        self.assertEqual(len(sprites), 1)
        track = sprites[0]
        self.assertEqual(track["t0"], 0)
        self.assertEqual(track["t1"], 1)
        for i, box in enumerate(expected):
            key_box = [
                np.interp(
                    i / 30,
                    [k["t"] for k in track["value"]["keys"]],
                    [k["box"][edge] for k in track["value"]["keys"]],
                )
                for edge in range(4)
            ]
            actual_edges = np.array(
                key_box[:2] + [key_box[0] + key_box[2], key_box[1] + key_box[3]]
            )
            edges = np.array([box[0], box[1], box[0] + box[2], box[1] + box[3]])
            self.assertLessEqual(
                float(np.max(np.abs(actual_edges - edges))),
                3,
                f"frame {i}: {key_box} versus {box}",
            )

    def test_thin_ink_scales_and_translates(self):
        self.assert_track()

    def test_part_joins_and_leaves(self):
        self.assert_track(pencil=True)

    def test_clipped_top(self):
        self.assert_track(clipped=True)

    def test_ground_contact(self):
        self.assert_track(ground=True)

    def walking_contact(self, wipe=False):
        frames, boxes, bands = [], [], []
        for i in range(61):
            frame = np.full((240, 400, 3), (232, 224, 211), np.uint8)
            ink = np.zeros(frame.shape[:2], np.uint8)
            x = 170 + round(4 * np.sin(i * 0.5))
            spread = 12 + round(10 * np.sin(i * 0.7))
            cv2.circle(ink, (x, 50), 12, 1, 3)
            cv2.line(ink, (x, 63), (x, 125), 1, 3)
            cv2.polylines(
                ink,
                [np.array([[x, 125], [x - spread, 175], [x + spread, 175]], np.int32)],
                False,
                1,
                3,
            )
            cv2.line(ink, (x, 85), (x + spread + 8, 110), 1, 3)
            # A separate drawing appears and touches the moving right arm.
            if i >= 18:
                cv2.polylines(
                    frame,
                    [
                        np.array(
                            [[190, 175], [190, 105], [275, 80], [360, 105], [360, 175]],
                            np.int32,
                        )
                    ],
                    False,
                    (15, 15, 20),
                    1,
                )
                cv2.rectangle(frame, (220, 120), (226, 127), (15, 15, 20), -1)
            frame[ink > 0] = (15, 15, 20)
            band = 240 if not wipe or i < 42 else 178 - (i - 42) * 5
            frame[band:] = (20, 20, 25)
            ink[band:] = 0
            boxes.append(cv2.boundingRect(ink))
            bands.append(band)
            frames.append(frame)
        return frames, boxes, bands

    def test_walking_width_after_outline_contact(self):
        frames, boxes, _ = self.walking_contact()
        sprites = M._sparse_ink_sprites(frames, [i / 60 for i in range(61)])
        self.assertEqual(len(sprites), 1)
        keys = sprites[0]["value"]["keys"]
        self.assertEqual(len(keys), 61)
        for i, key in enumerate(keys):
            x, y, w, h = boxes[i]
            a, b, c, d = key["box"]
            self.assertLessEqual(
                max(abs(a - x), abs(b - y), abs(a + c - x - w), abs(b + d - y - h)),
                3,
                f"frame {i}: {key}",
            )

    def test_rising_band_clips_or_ends_track(self):
        frames, _, bands = self.walking_contact(wipe=True)
        sprites = M._sparse_ink_sprites(frames, [i / 60 for i in range(61)])
        self.assertEqual(len(sprites), 1)
        self.assertGreaterEqual(sprites[0]["t1"], 40 / 60)
        for key in sprites[0]["value"]["keys"]:
            i = round(key["t"] * 60)
            self.assertLessEqual(
                key["box"][1] + key["box"][3], bands[i], f"frame {i}: {key}"
            )

    def test_static_dot_has_no_sprite(self):
        frame = np.full((240, 400, 3), (232, 224, 211), np.uint8)
        cv2.circle(frame, (180, 180), 5, (15, 15, 20), -1)
        _, sprites = M.events(
            [frame] * 31,
            [i / 30 for i in range(31)],
            np.zeros(frame.shape[:2], np.uint8),
        )
        self.assertEqual(sprites, [])


if __name__ == "__main__":
    unittest.main()
