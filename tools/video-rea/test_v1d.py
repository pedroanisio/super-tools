"""V1d regressions: photometric flashes, glyph colours and OCR noise."""

import unittest
from unittest.mock import patch

import cv2
import numpy as np

import measure as M
import test_v1c as V1c


class V1dTests(unittest.TestCase):
    setUp = V1c.V1cTests.setUp
    clip = V1c.V1cTests.clip
    background = V1c.V1cTests.background
    measured = V1c.V1cTests.measured

    def test_global_brightness_and_tint_flashes_are_lighting(self):
        a = self.background()
        frames = [a.copy() for _ in range(45)]
        for begin, count in ((8, 1), (18, 3), (31, 1)):
            for i in range(begin, begin + count):
                frames[i] = np.clip(
                    a * [0.2, 0.4, 0.25] + [180, 130, 190], 0, 255
                ).astype(np.uint8)
        ev = self.measured(frames, 60)
        shots = [f for f in ev["findings"] if f["kind"] == "shot"]
        self.assertEqual(len(shots), 1)
        self.assertGreater(
            max(r["score"] for r in shots[0]["evidence"]["metric"]["scores"]), 0.3
        )
        changes = shots[0]["value"]["element_changes"]
        self.assertEqual([round(c["t"] * 60) for c in changes], [8, 9, 18, 21, 31, 32])
        self.assertTrue(all(c["type"] == "lighting change" for c in changes))

    def test_two_frame_colour_card_is_one_transition(self):
        a = self.background()
        b = 255 - np.flip(a, axis=1)
        ev = self.measured(
            [a] * 15 + [np.full_like(a, [0, 220, 230])] * 2 + [b] * 15, 60
        )
        shots = [f for f in ev["findings"] if f["kind"] == "shot"]
        self.assertEqual(len(shots), 2)
        self.assertEqual(shots[1]["value"]["start_frame"], 17)
        self.assertEqual(
            shots[1]["evidence"]["metric"]["cut_evidence"]["transition"], "flash"
        )

    def test_cut_under_a_one_frame_flash_starts_at_flash(self):
        a = self.background()
        b = np.flip(a, axis=1).copy()
        flash = np.clip(a * 0.4 + 160, 0, 255).astype(np.uint8)
        ev = self.measured([a] * 15 + [flash] + [b] * 15, 60)
        shots = [f for f in ev["findings"] if f["kind"] == "shot"]
        self.assertEqual([f["value"]["start_frame"] for f in shots], [0, 15])
        self.assertEqual(
            shots[1]["evidence"]["metric"]["cut_evidence"]["transition"], "flash"
        )

    def test_one_frame_view_requires_recorded_structural_evidence(self):
        a, b = self.background(), self.background()
        a[:, 140:] = 20
        b[:, :140] = 230
        ev = self.measured([a] * 15 + [b] + [a] * 15, 60)
        shots = [f for f in ev["findings"] if f["kind"] == "shot"]
        self.assertEqual([f["value"]["start_frame"] for f in shots], [0, 15, 16])
        evidence = shots[1]["evidence"]["metric"]["cut_evidence"]["short_view_evidence"]
        self.assertGreater(evidence[0]["texture_support"], 0.35)
        self.assertLess(max(evidence[0]["neighbour_structure_cosines"]), 0.5)

    @staticmethod
    def tsv(tokens):
        return (
            "level\tblock_num\tpar_num\tline_num\tleft\ttop\twidth\theight\tconf\ttext\n"
            + "".join(
                f"5\t1\t1\t{i}\t10\t20\t160\t45\t{conf}\t{text}\n"
                for i, (text, conf) in enumerate(tokens, 1)
            )
        ).encode()

    def test_dark_and_light_glyph_colour_from_encoded_frames(self):
        for glyph, surround in ((20, 235), (235, 20)):
            frame = np.full((100, 200, 3), surround, np.uint8)
            cv2.putText(frame, "HELLO", (10, 60), 0, 1.4, (glyph,) * 3, 3)
            path = self.clip([frame] * 6)
            _, stream = M._probe(path)
            frames, _ = M._decode(path, stream, M.scene_scores(path, 0, 0, 0.5))
            with (
                patch("measure.shutil.which", return_value="tesseract"),
                patch("measure._run", return_value=self.tsv([("HELLO", 96)])),
            ):
                tracks, _ = M.ocr_tracks(frames[:1], [0], [], self.dir)
            np.testing.assert_allclose(
                tracks[0]["value"]["keys"][0]["colour"], [glyph] * 3, atol=24
            )

    def test_ocr_junk_dropped_and_count_recorded(self):
        junk = [(s, 35) for s in ("om", "st", "aay", "1")]
        junk.append(("st", 73.5))
        junk += [(s, 96) for s in ("=", "= =", '="', "°)", "\\", "|", "+e")]
        real = [(s, 96) for s in ("PICTURE", "A", "CITY", "7.98%", "94.04", "1", "AI")]
        with (
            patch("measure.shutil.which", return_value="tesseract"),
            patch("measure._run", return_value=self.tsv(junk + real)),
        ):
            tracks, status = M.ocr_tracks([self.background()], [0], [], self.dir)
        keys = [k["text"] for tr in tracks for k in tr["value"]["keys"]]
        self.assertEqual(keys, [s for s, _ in real])
        self.assertEqual(status["dropped_tokens"], len(junk))
        self.assertIn(f"Dropped {len(junk)}", tracks[0]["limitations"][-1])

    def test_source_resolution_colour_preserves_thin_glyphs(self):
        for glyph, surround in ((20, 235), (235, 20)):
            frame = np.full((400, 800, 3), surround, np.uint8)
            cv2.putText(frame, "HELLO", (80, 230), 0, 4, (glyph,) * 3, 2)
            path = self.clip([frame] * 6)
            _, stream = M._probe(path)
            rows = M.scene_scores(path, 0, 0, 0.5)
            text = {
                "value": {
                    "keys": [{"t": 0, "box": [48, 80, 240, 64], "colour": [128] * 3}]
                }
            }
            M.source_geometry(path, stream, rows, 0.6, [], [], [], [text])
            np.testing.assert_allclose(
                text["value"]["keys"][0]["colour"], [glyph] * 3, atol=24
            )


if __name__ == "__main__":
    unittest.main()
