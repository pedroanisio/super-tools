"""Negative flashes retain content boundaries and normal-polarity tracks."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

import measure as M
from test_v1e import write_clip


class NegativeCutTests(unittest.TestCase):
    def images(self):
        light = np.full((180, 320, 3), (235, 225, 205), np.uint8)
        cv2.rectangle(light, (35, 35), (130, 130), (45, 70, 110), -1)
        dark = np.full_like(light, (20, 30, 45))
        cv2.rectangle(dark, (185, 65), (285, 150), (190, 130, 65), -1)
        return light, dark

    def measure(self, frames, forbidden=()):
        original_events, original_selected = M.events, M.decode_selected

        def events(observed, *args):
            for image in observed:
                self.assertFalse(
                    any(np.array_equal(image, frames[i]) for i in forbidden)
                )
            return original_events(observed, *args)

        def selected(path, stream, numbers):
            self.assertFalse(set(numbers) & set(forbidden))
            return original_selected(path, stream, numbers)

        with tempfile.TemporaryDirectory() as tmp:
            path = write_clip(Path(tmp) / "negative.mkv", frames, fps=12)
            with (
                patch("measure.shutil.which", return_value=None),
                patch("measure.events", side_effect=events),
                patch("measure.decode_selected", side_effect=selected),
            ):
                evidence = M.measure(
                    path, 0, len(frames) / 12, "own", Path(tmp) / "out"
                )
        return evidence["findings"]

    def test_negative_pair_cut_tracks_and_samples(self):
        light, dark = self.images()
        findings = self.measure(
            [light] * 17 + [255 - light, 255 - dark] + [dark] * 17, (17, 18)
        )
        shots = [f for f in findings if f["kind"] == "shot"]
        self.assertEqual([(s["t0"], s["t1"]) for s in shots], [(0, 1.5), (1.5, 3)])
        for shot, index, x in zip(shots, (17, 18), (35, 185)):
            self.assertEqual(
                shot["value"]["inversions"],
                [{"t0": index / 12, "t1": (index + 1) / 12, "mae": 0.0}],
            )
            self.assertEqual(shot["value"]["element_changes"], [])
            tracks = [
                f
                for f in findings
                if f["kind"] == "shape"
                and abs(f["value"]["keys"][0]["box"][0] - x) < 3
                and f["t0"] <= index / 12 <= f["t1"]
            ]
            self.assertTrue(tracks, (index, findings))
            for track in tracks:
                self.assertTrue(
                    all(abs(k["box"][0] - x) <= 2 for k in track["value"]["keys"])
                )
        for finding in findings:
            if finding["kind"] not in ("shot", "project", "audio"):
                self.assertFalse(
                    set(finding["evidence"]["frames"]) & {17 / 12, 18 / 12}
                )

    def test_two_raw_cuts_schedule_the_whole_corrected_shot(self):
        light, dark = self.images()
        frames = [light] * 17 + [255 - light, 255 - dark] + [dark] * 17
        original_raw, original_ocr = M._raw_cut_breaks, M.ocr_tracks
        observed = []

        def raw(images, rows, candidates=None):
            breaks = original_raw(images, rows, candidates)
            # Exercise two provisional boundaries around the same negative pair.
            # Correction must discard both as scheduling anchors.
            provisional = next(iter(breaks.values()), {})
            breaks = {17: dict(provisional), 19: dict(provisional)}
            if candidates is not None:
                candidates.update((17, 18))
            return breaks

        def ocr(images, times, *args, **kwargs):
            observed.append(times)
            return original_ocr(images, times, *args, **kwargs)

        with (
            patch("measure._raw_cut_breaks", side_effect=raw),
            patch("measure.ocr_tracks", side_effect=ocr),
        ):
            findings = self.measure(frames, (17, 18))
        shots = [f for f in findings if f["kind"] == "shot"]
        self.assertEqual([(s["t0"], s["t1"]) for s in shots], [(0, 1.5), (1.5, 3)])
        self.assertEqual(len(observed), len(shots))
        for shot, samples in zip(shots, observed):
            self.assertGreater(len(samples), 1, (shot["t0"], samples))
            self.assertTrue(all(shot["t0"] <= t < shot["t1"] for t in samples))
            self.assertEqual(samples[-1], (16 if shot["t0"] == 0 else 35) / 12)

    def test_unrelated_hard_cut_unchanged(self):
        light, dark = self.images()
        findings = self.measure([light] * 18 + [dark] * 18)
        shots = [f for f in findings if f["kind"] == "shot"]
        self.assertEqual([(s["t0"], s["t1"]) for s in shots], [(0, 1.5), (1.5, 3)])
        self.assertTrue(all("inversions" not in s["value"] for s in shots))

    def test_white_wash_keeps_lighting_change(self):
        light, _ = self.images()
        wash = np.rint(light * 0.18 + 255 * 0.82).astype(np.uint8)
        findings = self.measure([light] * 18 + [wash] + [light] * 17)
        shots = [f for f in findings if f["kind"] == "shot"]
        self.assertEqual(len(shots), 1)
        self.assertNotIn("inversions", shots[0]["value"])
        self.assertIn(1.5, [c["t"] for c in shots[0]["value"]["element_changes"]])

    def test_isolated_negative_no_cut_or_lighting_change(self):
        light, _ = self.images()
        findings = self.measure([light] * 18 + [255 - light] + [light] * 17, (18,))
        shots = [f for f in findings if f["kind"] == "shot"]
        self.assertEqual(len(shots), 1)
        self.assertEqual(
            shots[0]["value"]["inversions"], [{"t0": 1.5, "t1": 19 / 12, "mae": 0.0}]
        )
        self.assertEqual(shots[0]["value"]["element_changes"], [])


class ZoomStageTests(unittest.TestCase):
    def zoom_clip(self, title=False):
        rng = np.random.default_rng(413)
        panel = rng.integers(35, 195, (390, 820, 3), dtype=np.uint8)
        panel = cv2.GaussianBlur(panel, (3, 3), 0)
        base = np.full((720, 1280, 3), 7, np.uint8)
        base[150:540, 230:1050] = panel
        base[540:558, 230:1050] = (233, 163, 65)
        frames = []
        for i in range(60):
            t = i / 20
            scale = 1 + 0.009 * t + (0.07 if t >= 1.25 else 0)
            matrix = np.array(
                [[scale, 0, 640 * (1 - scale)], [0, scale, 354 * (1 - scale)]],
                dtype=np.float32,
            )
            frame = cv2.warpAffine(base, matrix, (1280, 720), borderValue=(7, 7, 7))
            if title:
                cv2.putText(
                    frame,
                    "STATIC TITLE",
                    (410, 60),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    1.5,
                    (245, 245, 245),
                    3,
                )
                cv2.putText(
                    frame,
                    "SPRING / SUMMER",
                    (440, 105),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.8,
                    (245, 245, 245),
                    2,
                )
            frames.append(frame)
        return frames

    def measure_zoom(self, title=False):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_clip(Path(tmp) / "zoom.mkv", self.zoom_clip(title), fps=20)
            return M.measure(path, 0, 3, "own", Path(tmp) / "out")["findings"]

    def test_camera_retains_between_sample_scale_step(self):
        findings = self.measure_zoom()
        cameras = [f for f in findings if f["kind"] == "camera"]
        self.assertEqual(len(cameras), 1)
        self.assertTrue(cameras[0]["value"]["identifiable"])
        keys = cameras[0]["value"]["keyframes"]
        for t in (0.5, 1.0, 1.2, 1.3, 1.5, 2.9):
            scale = np.interp(t, [k["t"] for k in keys], [k["scale"] for k in keys])
            expected = 1 + 0.009 * t + (0.07 if t >= 1.25 else 0)
            self.assertLess(abs(scale / expected - 1), 0.01, (t, scale, expected))

    def test_dark_fragment_boxes_do_not_certify_a_sprite(self):
        frames = [np.full((180, 320, 3), 8, np.uint8) for _ in range(7)]
        times = [i / 10 for i in range(7)]
        track = {
            "value": {
                "keys": [
                    {"t": t, "box": [200, 40, 8, 100 if i % 2 == 0 else 12]}
                    for i, t in enumerate(times)
                ]
            }
        }
        self.assertFalse(M._rigid_sprite(track, frames, times, all_poses=True))

    def test_zoom_keeps_title_subtitle_without_residual_sprite(self):
        findings = self.measure_zoom(title=True)
        self.assertEqual([f for f in findings if f["kind"] == "sprite"], [])
        for reading in ("STATIC TITLE", "SPRING / SUMMER"):
            tracks = [
                f
                for f in findings
                if f["kind"] == "text"
                and any(k["text"] == reading for k in f["value"]["keys"])
            ]
            self.assertEqual(
                len(tracks), 1, [(f["t0"], f["t1"], f["value"]) for f in tracks]
            )
            self.assertEqual(tracks[0]["t0"], 0)
            self.assertGreaterEqual(tracks[0]["t1"], 2.95)
            self.assertTrue(
                all(k["text"] == reading for k in tracks[0]["value"]["keys"])
            )


class TextLifetimeTests(unittest.TestCase):
    def clip(self, zoom=False, wipe=False, end=1.8):
        times = [i / 20 for i in range(41)]
        base = np.full((180, 320, 3), 30, np.uint8)
        cv2.putText(
            base,
            "STATIC TITLE",
            (55, 90),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.7,
            (240, 240, 240),
            2,
        )
        mask = cv2.inRange(base, (180, 180, 180), (255, 255, 255))
        box = list(cv2.boundingRect(mask))
        frames, camera, expected = [], [], []
        for t in times:
            scale = 1 + 0.05 * t if zoom else 1
            matrix = np.array(
                [[scale, 0, 160 * (1 - scale)], [0, scale, 90 * (1 - scale)]],
                np.float32,
            )
            image = cv2.warpAffine(base, matrix, (320, 180), borderValue=(30, 30, 30))
            ink = cv2.warpAffine(mask, matrix, (320, 180))
            expected.append(list(cv2.boundingRect(ink)))
            if t < 0.3 or t > end:
                image[:] = 30
            elif wipe and t < 0.55:
                # At onset only the top quarter of the line is uncovered.
                edge = box[1] + max(4, round(box[3] * (t - 0.25) / 0.3))
                image[edge:] = 30
            frames.append(image)
            camera.append(
                dict(
                    t=t,
                    scale=scale,
                    rotation=0,
                    tx=float(matrix[0, 2]),
                    ty=float(matrix[1, 2]),
                )
            )
        keys = [
            dict(
                t=t,
                box=expected[times.index(t)],
                text="STATIC TITLE",
                colour=[240, 240, 240],
                confidence=1,
            )
            for t in (0.5, 1.5)
        ]
        track = M._finding(
            "text",
            0.5,
            1.5,
            dict(type="text", box=box, keys=keys),
            "test",
            [0.5, 1.5],
            dict(samples=2),
            1,
            [],
        )
        return frames, times, track, camera, expected

    def refine(self, zoom=False, wipe=False):
        frames, times, track, camera, expected = self.clip(zoom, wipe)
        M._refine_text_lifetimes(
            frames, times, [track], {0, 0.5, 1, 1.5, 2}, camera if zoom else [], zoom
        )
        return track, expected

    def test_wipe_onset_uses_full_line_box(self):
        track, expected = self.refine(wipe=True)
        self.assertLessEqual(abs(track["t0"] - 0.3), 0.05)
        self.assertEqual(track["value"]["keys"][0]["box"], expected[6])
        self.assertEqual(track["value"]["keys"][0]["text"], "STATIC TITLE")

    def test_caption_end_precedes_next_sample(self):
        track, _ = self.refine()
        self.assertLessEqual(abs(track["t1"] - 1.8), 0.05)
        self.assertEqual(track["value"]["keys"][-1]["t"], track["t1"])

    def test_word_reveal_waits_for_last_word_at_both_ends(self):
        times = [i / 20 for i in range(41)]
        base = np.full((180, 480, 3), 30, np.uint8)
        cv2.putText(
            base,
            "THEY USE THIS",
            (35, 90),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.9,
            (240, 240, 240),
            2,
        )
        box = list(
            cv2.boundingRect(cv2.inRange(base, (180, 180, 180), (255, 255, 255)))
        )
        frames = []
        for t in times:
            image = base.copy()
            if t < 0.2 or t > 1.8:
                image[:] = 30
            elif t < 0.4 or t > 1.6:
                image[:, 115:] = 30
            elif t < 0.6 or t > 1.4:
                image[:, 185:] = 30
            frames.append(image)
        keys = [
            dict(
                t=t,
                box=box.copy(),
                text="THEY USE THIS",
                colour=[240, 240, 240],
                confidence=1,
            )
            for t in (1.0, 1.25)
        ]
        track = M._finding(
            "text",
            1.0,
            1.25,
            dict(type="text", box=box, keys=keys),
            "test",
            [1.0, 1.25],
            dict(samples=2),
            1,
            [],
        )
        M._refine_text_lifetimes(frames, times, [track], {0, 1, 2}, [], False)
        self.assertAlmostEqual(track["t0"], 0.6)
        self.assertAlmostEqual(track["t1"], 1.4)
        self.assertEqual({k["text"] for k in track["value"]["keys"]}, {"THEY USE THIS"})

    def test_inversion_does_not_restore_partial_horizontal_reading(self):
        frames, times, track, _, _ = self.clip()
        # Low contrast keeps background-dominated crop MAE below the old bound.
        for frame in frames:
            frame[:] = np.rint(30 + (frame.astype(float) - 30) * 0.06).astype(np.uint8)
        track["t0"] = 0.5
        for key in track["value"]["keys"]:
            key["colour"] = [43, 43, 43]
        x, y, w, h = track["value"]["keys"][0]["box"]
        frames[6][:, x + w // 2 :] = 30
        frames[5] = 255 - frames[6]
        M._cover_inversions([track], frames, times, 0, len(times), {5: (6, 0)}, 1)
        self.assertEqual(track["t0"], 0.5)

    def test_zoom_onset_maps_full_line_box(self):
        track, expected = self.refine(zoom=True)
        self.assertLessEqual(abs(track["t0"] - 0.3), 0.05)
        key = track["value"]["keys"][0]
        self.assertLessEqual(
            max(abs(a - b) for a, b in zip(key["box"], expected[round(key["t"] * 20)])),
            4,
        )


class LineEvidenceTests(unittest.TestCase):
    def test_low_contrast_last_glyph_keeps_confirmed_envelope(self):
        mask = np.zeros((180, 640), np.uint8)
        cv2.putText(
            mask, "GRADIENT TITLE", (50, 90), cv2.FONT_HERSHEY_SIMPLEX, 1.1, 255, 2
        )
        box = list(cv2.boundingRect(mask))
        # The final glyph has only about 5/255 contrast at the gradient's
        # bright end, while the first glyph retains strong contrast.
        gradient = np.clip(35 + np.arange(640) * 200 / (box[0] + box[2] - 1), 35, 235)
        frame = (
            np.broadcast_to(gradient[None, :, None], (180, 640, 3))
            .astype(np.uint8)
            .copy()
        )
        frame[mask > 0] = 240
        clipped = box.copy()
        clipped[2] -= 10
        keys = [
            dict(
                t=t,
                text="GRADIENT TITLI",
                box=clipped.copy(),
                colour=[240, 240, 240],
                confidence=0.96,
            )
            for t in (0, 0.5)
        ]
        track = M._finding(
            "text",
            0,
            0.5,
            dict(type="text", box=clipped, keys=keys),
            "test",
            [0, 0.5],
            dict(samples=2),
            1,
            [],
        )
        # Independent confirmation recovers the faint final glyph. Coordinates
        # follow the consensus page's ordinary crop/padding/scale transform.
        x, y, w, h = box
        left, top = x - 8, y - 2
        tile_height = (h + 4 + 24) * 2
        rows = [
            dict(
                t=0,
                text="GRADIENT TITLE",
                box=[24 + (x - left + 12) * 2, row + (y - top + 12) * 2, w * 2, h * 2],
                colour=[0, 0, 0],
                confidence=0.94,
            )
            for row in (24, 24 + tile_height + 48)
        ]
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("measure._graphic_ink_pose", return_value=box),
            patch(
                "measure._line_ocr_tracks",
                return_value=([dict(value=dict(keys=rows))], {}),
            ),
        ):
            M._panel_text_consensus([frame, frame], [0, 0.5], [track], Path(tmp), 1, [])
        for key in track["value"]["keys"]:
            self.assertEqual(key["text"], "GRADIENT TITLE")
            self.assertGreaterEqual(key["box"][0] + key["box"][2], x + w)

        # A consensus spelling change must not discard a native envelope that
        # already covers the whole line (including its antialiased fringes).
        intact = [x - 1, y + 1, w + 2, h - 2]
        for key in track["value"]["keys"]:
            key.update(text="GRADIENT TITLI", box=intact.copy())
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("measure._graphic_ink_pose", return_value=box),
            patch(
                "measure._line_ocr_tracks",
                return_value=([dict(value=dict(keys=rows))], {}),
            ),
        ):
            M._panel_text_consensus([frame, frame], [0, 0.5], [track], Path(tmp), 1, [])
        self.assertTrue(all(k["box"] == intact for k in track["value"]["keys"]))

    def test_panel_edge_is_not_glyph_but_real_caption_is(self):
        edge = np.full((180, 320, 3), 8, np.uint8)
        edge[15:165, :160] = (150, 25, 25)

        # Model OCR's false reading at two independently sampled panel poses.
        def tracks(frame, box, reading="i"):
            x, y, w, h = box
            raw = (
                "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
                f"5\t1\t1\t1\t1\t1\t{x}\t{y}\t{w}\t{h}\t92\t{reading}\n"
            )
            readings = {(t, 0, 0, 320, 180): raw for t in (0, 0.5)}
            with (
                tempfile.TemporaryDirectory() as tmp,
                patch("measure.shutil.which", return_value="tesseract"),
            ):
                coarse = M._line_ocr_tracks(
                    [frame, frame], [0, 0.5], [], Path(tmp), readings=readings
                )[0]
                with patch("measure._line_ocr_tracks", return_value=([], {})):
                    return M._source_texts(
                        [frame, frame],
                        [0, 0.5],
                        coarse,
                        1,
                        Path(tmp),
                        photographic=False,
                    )

        self.assertEqual(tracks(edge, [152, 50, 16, 50]), [])
        real = np.full_like(edge, 8)
        cv2.putText(
            real, "A", (150, 100), cv2.FONT_HERSHEY_SIMPLEX, 1.5, (240, 240, 240), 2
        )
        box = list(
            cv2.boundingRect(cv2.inRange(real, (180, 180, 180), (255, 255, 255)))
        )
        self.assertEqual(len(tracks(real, box, "A")), 1)


if __name__ == "__main__":
    unittest.main()
