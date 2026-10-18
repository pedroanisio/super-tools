"""V1g-b: confirmed source text, content classification, line identity and OCR bounds."""

import hashlib
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageDraw, ImageFont

import measure as M

ROOT = Path(__file__).resolve().parents[2] / "generated/video-rea/v1g-b"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def caption(text="criteria met", size=(600, 160), position=(20, 50), font_size=32):
    image = Image.new("RGB", size, (235, 230, 220))
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(FONT, font_size)
    draw.text(position, text, font=font, fill=(20, 20, 20))
    bounds = draw.textbbox(position, text, font=font)
    return np.array(image), [
        bounds[0],
        bounds[1],
        bounds[2] - bounds[0],
        bounds[3] - bounds[1],
    ]


def tsv(words):
    return (
        "level\tblock_num\tpar_num\tline_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        + "".join(
            f"5\t1\t1\t1\t{x}\t{y}\t{w}\t{h}\t{conf}\t{text}\n"
            for text, (x, y, w, h), conf in words
        )
    ).encode()


class V1gTextTests(unittest.TestCase):
    def setUp(self):
        ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)

    def line_track(self, readings, box=(20, 30, 240, 32), start=0):
        keys = [
            dict(
                t=start + i * 0.5,
                text=text,
                box=list(box),
                confidence=0.95,
                colour=[255, 255, 255],
                size_px=32,
            )
            for i, text in enumerate(readings)
        ]
        return M._finding(
            "text",
            keys[0]["t"],
            keys[-1]["t"],
            dict(type="text", box=list(box), keys=keys),
            "test",
            [k["t"] for k in keys],
            dict(samples=len(keys)),
            0.95,
            [],
        )

    def continuation_reader(self, frames, times):
        def read(tiles, budget, psm=6):
            result = []
            for i, x, y, tile in tiles:
                enlarged = M.cv2.resize(tile, None, fx=3, fy=3)
                tracks, _ = M._line_ocr_tracks(
                    [enlarged], [0], [], self.directory, psm=7
                )
                for tr in tracks:
                    for key in tr["value"]["keys"]:
                        bx, by, w, h = key["box"]
                        result.append(
                            dict(
                                key,
                                t=times[i],
                                box=[
                                    x + round(bx / 3),
                                    y + round(by / 3),
                                    round(w / 3),
                                    round(h / 3),
                                ],
                            )
                        )
            return result

        return read

    def test_static_changing_counter_occlusion_has_two_complete_runs(self):
        frames, boxes = [], []
        readings = ["2", "2", "3", "4", None, "3", "4", "5", "6", "6"]
        times = [0, 0.25, 0.5, 1, 1.5, 2, 2.5, 3, 3.25, 3.5]
        for text in readings:
            frame, box = caption(
                text or "BIG TYPE",
                (640, 360),
                (50, 280) if text else (0, 70),
                24 if text else 110,
            )
            frames.append(frame)
            boxes.append(box)
        # Discovery supplied independent observations on either side of a wipe.
        seeds = [
            self.line_track(["2"], boxes[1], start=0.25),
            self.line_track(["6"], boxes[8], start=3.25),
        ]
        for seed in seeds:
            seed["value"]["type"] = "counter"
            seed["value"]["keys"][0]["colour"] = [20, 20, 20]

        def read(tiles, budget, psm):
            # Recognition is supplied independently; exercise registration,
            # changing numeric association and the occlusion boundary here.
            return [
                dict(
                    t=times[i],
                    text=readings[i],
                    box=boxes[i],
                    confidence=0.96,
                    colour=[20, 20, 20],
                    size_px=24,
                )
                for i, _, _, _ in tiles
                if readings[i] is not None
            ]

        tracks = M._continue_text_tracks(
            frames,
            times,
            seeds,
            read,
            1,
            scheduled_times={0, 0.5, 1, 1.5, 2, 2.5, 3, 3.5},
        )
        self.assertEqual(
            [
                [
                    (k["t"], k["text"])
                    for k in tr["value"]["keys"]
                    if k["t"] not in {0.25, 3.25}
                ]
                for tr in tracks
            ],
            [
                [(0, "2"), (0.5, "3"), (1, "4")],
                [(2, "3"), (2.5, "4"), (3, "5"), (3.5, "6")],
            ],
        )

    def test_stacked_hud_lines_share_first_readable_sample(self):
        frames, boxes = [], []
        for y in (100, 115, 132, 153):
            frame, upper = caption("ranking", (640, 360), (420, y), 18)
            image = Image.fromarray(frame)
            draw = ImageDraw.Draw(image)
            font = ImageFont.truetype(FONT, 18)
            draw.text(
                (420, y + 26), "14 explainer videos", font=font, fill=(20, 20, 20)
            )
            x, top, right, bottom = draw.textbbox(
                (420, y + 26), "14 explainer videos", font=font
            )
            frames.append(np.array(image))
            boxes.append((upper, [x, top, right - x, bottom - top]))
        # Only the lower line was discovered at the first scheduled sample;
        # the upper line was independently read at an in-between instant.
        seeds = [
            self.line_track(["14 explainer videos"], boxes[0][1]),
            self.line_track(["ranking"], boxes[1][0], start=0.25),
        ]
        times = [0, 0.25, 0.5, 1]
        tracks = M._continue_text_tracks(
            frames,
            times,
            seeds,
            self.continuation_reader(frames, times),
            1,
            scheduled_times={0, 0.5, 1},
        )
        for track in tracks:
            self.assertTrue(
                {0, 0.5, 1}.issubset({k["t"] for k in track["value"]["keys"]})
            )

    def test_static_label_continues_without_discovery(self):
        frame, box = caption("ranking", (640, 360), (420, 200), 18)
        frames, times = [frame] * 5, [0, 0.5, 1, 1.5, 2]
        seed = self.line_track(["ranking"], box=box)
        tracks = M._continue_text_tracks(
            frames, times, [seed], self.continuation_reader(frames, times), 1
        )
        self.assertEqual(len(tracks), 1)
        self.assertEqual([k["t"] for k in tracks[0]["value"]["keys"]], times)

    def test_backward_continuation_reaches_earliest_readable_sample(self):
        frame, box = caption("ranking", (640, 360), (420, 200), 18)
        blank = np.full_like(frame, (235, 230, 220))
        frames, times = [blank] + [frame] * 4, [0, 0.5, 1, 1.5, 2]
        seed = self.line_track(["ranking"], box=box, start=1.5)
        tracks = M._continue_text_tracks(
            frames, times, [seed], self.continuation_reader(frames, times), 1
        )
        self.assertEqual(len(tracks), 1)
        self.assertEqual([k["t"] for k in tracks[0]["value"]["keys"]], times[1:])

    def test_small_label_drifts_as_one_track(self):
        frames = [
            caption("ranking", (640, 360), (420, 280 - 26 * i), 18)[0]
            for i in range(10)
        ]
        tracks = M._source_texts(
            frames,
            [i * 0.5 for i in range(10)],
            [],
            1,
            self.directory,
            photographic=False,
        )
        self.assertEqual(len(tracks), 1)
        keys = tracks[0]["value"]["keys"]
        self.assertEqual(len(keys), 10)
        self.assertEqual(keys[0]["box"][2:], keys[-1]["box"][2:])
        self.assertGreater(keys[0]["box"][1] - keys[-1]["box"][1], 100)

    def test_small_counter_has_a_reading_per_key(self):
        frames, outputs = [], []
        for i in range(2, 8):
            frame, box = caption(str(i), (640, 360), (50, 240 - 8 * i), 24)
            frames.append(frame)
            outputs.append(tsv([(str(i), box, 96)]))
        with patch("measure._run", side_effect=outputs):
            tracks, _ = M._line_ocr_tracks(
                frames, [i * 0.5 for i in range(6)], [], self.directory
            )
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0]["value"]["type"], "counter")
        self.assertEqual(
            [k["text"] for k in tracks[0]["value"]["keys"]],
            [str(i) for i in range(2, 8)],
        )

    def test_small_label_occlusion_has_two_complete_runs(self):
        frames = [
            caption("ranking", (640, 360), (420, 200 - 8 * i), 18)[0] for i in range(10)
        ]
        for i in (4, 5):
            frames[i] = caption("BIG TYPE", (640, 360), (0, 70), 110)[0]
        tracks = M._source_texts(
            frames,
            [i * 0.5 for i in range(10)],
            [],
            1,
            self.directory,
            photographic=False,
        )
        tracks = [tr for tr in tracks if tr["value"]["keys"][0]["text"] == "ranking"]
        self.assertEqual(
            sorted([[k["t"] for k in tr["value"]["keys"]] for tr in tracks]),
            [[0, 0.5, 1, 1.5], [3, 3.5, 4, 4.5]],
        )

    def test_opening_title_confirmation_ignores_coloured_echo_rows(self):
        images = []
        boxes = []
        for size, position in [(70, (50, 150)), (48, (150, 150))]:
            image = Image.new("RGB", (1000, 600), (18, 14, 33))
            draw = ImageDraw.Draw(image)
            font = ImageFont.truetype(FONT, size)
            for offset in (-45, 45):
                draw.text(
                    (position[0], position[1] + offset),
                    "VIDEO EXPLAINER",
                    font=font,
                    fill=(255, 92, 28),
                )
            draw.text(position, "VIDEO EXPLAINER", font=font, fill="white")
            x, y, r, b = draw.textbbox(position, "VIDEO EXPLAINER", font=font)
            boxes.append([x, y, r - x, b - y])
            images.append(np.array(image))
        isolated = M._text_colour_mask(images[1], [255, 255, 255])
        orange = np.all(images[1] == (255, 92, 28), axis=2)
        self.assertTrue(orange.any())
        self.assertTrue(np.all(isolated[orange] == 0))
        blank = np.full_like(images[0], (18, 14, 33))
        coarse = [self.line_track(["VIDEO EXPLAINER"], box=boxes[0], start=0.5)]
        coarse[0]["value"]["keys"][0]["colour"] = [255, 255, 255]
        tracks = M._source_texts(
            [blank, images[0], blank],
            [0, 0.5, 1],
            coarse,
            1,
            self.directory,
            photographic=False,
            extra_samples={0.75: images[1]},
        )
        title = [
            tr for tr in tracks if tr["value"]["keys"][0]["text"] == "VIDEO EXPLAINER"
        ]
        self.assertEqual(len(title), 1)
        self.assertEqual([k["t"] for k in title[0]["value"]["keys"]], [0.5, 0.75])

    def test_subdued_tile_grid_is_not_recorded_screen_rules(self):
        image = Image.new("RGB", (1920, 1080), (18, 18, 22))
        draw = ImageDraw.Draw(image)
        for y in range(0, 1080, 90):
            for x in range(0, 1920, 100):
                draw.rectangle((x, y, x + 84, y + 74), fill=(130, 130, 135))
        self.assertTrue(M._illustration_grid(np.array(image)))

    def test_concurrent_contained_line_readings_merge(self):
        full = self.line_track(["THEN, IN"] * 3)
        part = self.line_track(["IN"] * 2, box=(170, 30, 70, 32), start=0.25)
        tracks = M._merge_concurrent_text([full, part])
        self.assertEqual(len(tracks), 1)
        self.assertEqual(
            [k["t"] for k in tracks[0]["value"]["keys"]], [0, 0.25, 0.5, 0.75, 1]
        )
        self.assertEqual({k["text"] for k in tracks[0]["value"]["keys"]}, {"THEN, IN"})

    def test_unchanged_box_dropout_keeps_fuller_reading(self):
        track = self.line_track(["MILLIONS", "LLION"])
        tracks = M._merge_concurrent_text([track])
        self.assertEqual(
            [k["text"] for k in tracks[0]["value"]["keys"]], ["MILLIONS", "MILLIONS"]
        )

    def test_lower_confidence_fragment_with_drifted_ocr_box_keeps_line(self):
        track = self.line_track(["MILLIONS", "LLION"], box=(476, 396, 968, 248))
        key = track["value"]["keys"][1]
        key.update(box=[728, 420, 560, 380], confidence=0.76, colour=[253, 245, 224])
        track["value"]["keys"][0]["colour"] = [243, 235, 219]
        tracks = M._merge_concurrent_text([track])
        self.assertEqual(
            [k["text"] for k in tracks[0]["value"]["keys"]], ["MILLIONS", "MILLIONS"]
        )

    def test_slanted_graph_axis_is_content_but_caption_survives(self):
        image = Image.new("RGB", (640, 1000), (65, 65, 60))
        draw = ImageDraw.Draw(image)
        for i in range(13):
            y = 80 + i * 60
            draw.line((0, y, 639, y + 75), fill=(20, 20, 20), width=2)
            draw.text(
                (10, y + 5),
                str(900 - i * 50),
                font=ImageFont.truetype(FONT, 22),
                fill="white",
            )
        draw.rounded_rectangle((140, 600, 510, 685), radius=30, fill=(220, 20, 20))
        draw.text(
            (170, 620), "IN AND OUT.", font=ImageFont.truetype(FONT, 36), fill="white"
        )
        frame = np.array(image)
        region = M._screen_content_region(frame)
        self.assertIsNotNone(region)
        tracks = M._source_texts([frame] * 2, [0, 0.125], [], 1, self.directory)
        self.assertEqual(
            [tr["value"]["keys"][0]["text"] for tr in tracks], ["IN AND OUT."]
        )

    def test_short_line_uses_an_extra_in_shot_read(self):
        frame, _ = caption("BRIEF TITLE", (640, 360), (100, 140), 40)
        blank = np.full_like(frame, (235, 230, 220))
        tracks = M._source_texts(
            [blank, frame, blank],
            [0, 0.5, 1],
            [],
            1,
            self.directory,
            extra_samples={0.25: frame, 0.75: blank},
        )
        self.assertEqual(len(tracks), 1)
        self.assertEqual([k["t"] for k in tracks[0]["value"]["keys"]], [0.25, 0.5])
        self.assertEqual(tracks[0]["value"]["keys"][0]["text"], "BRIEF TITLE")

    def test_legacy_singleton_is_not_emitted(self):
        frame, _ = caption("ONCE ONLY", (640, 360), (100, 140), 40)
        blank = np.full_like(frame, (235, 230, 220))
        coarse, _ = M._line_ocr_tracks([frame], [0], [], self.directory)
        self.assertEqual(len(coarse), 1)
        tracks = M._source_texts([frame, blank], [0, 0.5], coarse, 1, self.directory)
        self.assertEqual(tracks, [])

    def test_interrupted_illustration_rows_are_not_screen_rules(self):
        image = Image.new("RGB", (640, 480), (65, 55, 40))
        draw = ImageDraw.Draw(image)
        for y in range(20, 460, 30):
            for x in range(10, 630, 24):
                draw.line((x, y, x + 10, y), fill=(180, 180, 180), width=2)
        draw.rectangle((0, 175, 639, 290), fill=(65, 55, 40))
        draw.text(
            (60, 180), "MILLIONS", font=ImageFont.truetype(FONT, 90), fill="white"
        )
        frame = np.array(image)
        self.assertIsNone(M._screen_content_region(frame))
        tracks = M._source_texts([frame] * 3, [0, 0.5, 1], [], 1, self.directory)
        self.assertEqual(
            [tr["value"]["keys"][0]["text"] for tr in tracks], ["MILLIONS"]
        )

    def test_large_title_over_flat_tiled_illustration(self):
        image = Image.new("RGB", (640, 480), "white")
        draw = ImageDraw.Draw(image)
        for y in range(0, 480, 60):
            for x in range(0, 640, 80):
                draw.rectangle(
                    (x, y, x + 79, y + 59), fill=(80 + x % 170, 80 + y % 170, 120)
                )
                draw.ellipse((x + 35, y + 10, x + 42, y + 17), fill="black")
                draw.line((x + 38, y + 17, x + 38, y + 40), fill="black", width=2)
        draw.text(
            (45, 190),
            "MILLIONS",
            font=ImageFont.truetype(FONT, 100),
            fill="white",
            stroke_width=1,
        )
        frame = np.array(image)
        tracks = M._source_texts([frame] * 3, [0, 0.5, 1], [], 1, self.directory)
        self.assertEqual(
            [tr["value"]["keys"][0]["text"] for tr in tracks], ["MILLIONS"]
        )

    def test_recorded_ui_words_stay_inside_screen_content(self):
        image = Image.new("RGB", (640, 1000), (35, 35, 40))
        draw = ImageDraw.Draw(image)
        for i in range(12):
            y = 20 + 60 * i
            draw.line((20, y, 620, y), fill=(160, 160, 160), width=2)
            draw.text(
                (40, y + 8),
                "Rectangle Object Position",
                font=ImageFont.truetype(FONT, 22),
                fill="white",
            )
        draw.rounded_rectangle((40, 600, 600, 710), radius=30, fill=(220, 20, 20))
        draw.text(
            (100, 630), "OVERLAY TITLE", font=ImageFont.truetype(FONT, 36), fill="white"
        )
        frame = np.array(image)
        tracks = M._source_texts(
            [frame] * 4, [0, 0.5, 1, 1.5], [], 0.25, self.directory
        )
        self.assertEqual(
            [tr["value"]["keys"][0]["text"] for tr in tracks], ["OVERLAY TITLE"]
        )

    def test_static_printed_photo_words_are_not_overlay_text(self):
        rng = np.random.default_rng(92)
        pixels = np.full((1080, 640, 3), (235, 230, 220), np.uint8)
        pixels[300:700, 40:600] = rng.integers(30, 50, (400, 560, 3), dtype=np.uint8)
        image = Image.fromarray(pixels)
        draw = ImageDraw.Draw(image)
        draw.text(
            (80, 400),
            "Printed invoice",
            font=ImageFont.truetype(FONT, 28),
            fill="white",
        )
        draw.text(
            (40, 80), "OVERLAY TITLE", font=ImageFont.truetype(FONT, 38), fill="black"
        )
        frame = np.array(image)
        tracks = M._source_texts(
            [frame] * 4, [0, 0.5, 1, 1.5], [], 0.25, self.directory
        )
        self.assertEqual(
            [tr["value"]["keys"][0]["text"] for tr in tracks], ["OVERLAY TITLE"]
        )

    def test_caption_gap_is_preserved_when_primary_ocr_already_found_it(self):
        frame, _ = caption("CUTTING THE CURVE", (640, 180), (40, 70), 26)
        blank = np.full_like(frame, (235, 230, 220))
        frames = [frame, frame, blank, blank, frame, frame]
        times = [0, 0.5, 1, 1.5, 2, 2.5]
        coarse, _ = M._line_ocr_tracks(frames, times, [], self.directory)
        tracks = M._source_texts(frames, times, coarse, 1, self.directory)
        self.assertEqual(len(tracks), 2)
        self.assertEqual(
            [[k["t"] for k in tr["value"]["keys"]] for tr in tracks],
            [[0, 0.5], [2, 2.5]],
        )

    def test_unconfirmed_source_line_is_not_a_track(self):
        blank = np.full((1080, 1920, 3), (235, 230, 220), np.uint8)
        frame, _ = caption("ONCE ONLY", (1920, 1080), (450, 850), 26)
        observed = []
        original = M._line_ocr_tracks

        def read(*args, **kwargs):
            result = original(*args, **kwargs)
            observed.extend(
                key["text"] for track in result[0] for key in track["value"]["keys"]
            )
            return result

        with patch("measure._line_ocr_tracks", side_effect=read):
            tracks = M._source_texts(
                [frame, blank, blank, blank],
                [0, 0.5, 1, 1.5],
                [],
                0.25,
                self.directory,
                photographic=True,
            )
        self.assertEqual(observed, ["ONCE ONLY"])
        self.assertEqual(tracks, [])

    def test_repeated_source_caption_has_two_confirmed_appearances(self):
        blank = np.full((1080, 1920, 3), (235, 230, 220), np.uint8)
        frame, _ = caption("CUTTING THE CURVE", (1920, 1080), (450, 850), 26)
        tracks = M._source_texts(
            [frame, frame, blank, blank, frame, frame],
            [0, 0.5, 1, 1.5, 2, 2.5],
            [],
            0.25,
            self.directory,
        )
        self.assertEqual(len(tracks), 2)
        self.assertEqual(
            [[k["t"] for k in tr["value"]["keys"]] for tr in tracks],
            [[0, 0.5], [2, 2.5]],
        )

    def test_source_discovery_has_fixed_ocr_budget_under_changing_ink(self):
        frames = [
            caption(f"Changing label {i}", (640, 1080), (40, 180), 20)[0]
            for i in range(40)
        ]
        with patch("measure._run", wraps=M._run) as calls:
            M._source_texts(
                frames, [i * 0.5 for i in range(40)], [], 0.25, self.directory
            )
        self.assertGreater(calls.call_count, 0)
        self.assertLessEqual(calls.call_count, M.SOURCE_OCR_CALL_CAP)

    def test_printed_photo_words_are_not_overlay_text(self):
        rng = np.random.default_rng(78)
        frames = []
        for i in range(4):
            image = Image.fromarray(
                rng.integers(30, 50, (1080, 1920, 3), dtype=np.uint8)
            )
            draw = ImageDraw.Draw(image)
            draw.rectangle((300, 300, 1550, 800), fill=(200, 195, 180))
            draw.text(
                (500 + i * 4, 500),
                "Printed invoice",
                font=ImageFont.truetype(FONT, 28),
                fill="black",
            )
            draw.rectangle((400, 60, 1500, 180), fill=(20, 20, 20))
            draw.text(
                (500, 90),
                "OVERLAY TITLE",
                font=ImageFont.truetype(FONT, 38),
                fill="white",
            )
            frames.append(np.array(image))
        tracks = M._source_texts(frames, [0, 0.5, 1, 1.5], [], 0.25, self.directory)
        self.assertEqual(
            [tr["value"]["keys"][0]["text"] for tr in tracks], ["OVERLAY TITLE"]
        )

    def test_four_revealing_lines_keep_their_own_width(self):
        lines = ["14", "EXPLAINER", "VIDEO STYLES", "FOR 2023"]
        frames, outputs = [], []
        for i in range(12):
            image = Image.new("RGB", (1000, 400), (17, 12, 34))
            draw, words = ImageDraw.Draw(image), []
            for j, line in enumerate(lines):
                text = line[: max(1, i + 1)]
                font = ImageFont.truetype(FONT, 48)
                position = (60, 10 + 90 * j)
                draw.text(position, text, font=font, fill="white")
                x, y, r, b = draw.textbbox(position, text, font=font)
                words.append((text, [x, y, r - x, b - y], 96))
            frames.append(np.array(image))
            outputs.append(tsv(words))
        with patch("measure._run", side_effect=outputs):
            tracks, _ = M._line_ocr_tracks(
                frames, [i * 0.5 for i in range(12)], [], self.directory
            )
        self.assertEqual(len(tracks), 4)
        self.assertCountEqual([tr["value"]["keys"][-1]["text"] for tr in tracks], lines)
        self.assertTrue(all(tr["value"]["box"][2] < 500 for tr in tracks))
        self.assertEqual([tr["t0"] for tr in tracks], [0, 0, 0, 0])

    def test_stable_ink_over_a_slow_photo_is_not_printed_content(self):
        pixels = np.random.default_rng(92).integers(
            30, 50, (480, 640, 3), dtype=np.uint8
        )
        frames = []
        for i in range(4):
            image = Image.fromarray(pixels + i)
            ImageDraw.Draw(image).text(
                (80, 200),
                "OVERLAY TITLE",
                font=ImageFont.truetype(FONT, 38),
                fill="white",
            )
            frames.append(np.array(image))
        tracks = M._source_texts(
            frames,
            [0, 0.5, 1, 1.5],
            [],
            0.25,
            self.directory,
            photographic=True,
        )
        self.assertEqual(len(tracks), 1)
        self.assertEqual(
            [k["text"] for k in tracks[0]["value"]["keys"]],
            ["OVERLAY TITLE"] * 4,
        )

    def test_native_ocr_limits_threads_without_changing_the_parent_environment(self):
        import os

        frame, box = caption("TITLE", font_size=28)
        before = os.environ.get("OMP_THREAD_LIMIT")
        with patch("measure._run", return_value=tsv([("TITLE", box, 96)])) as run:
            M._line_ocr_tracks([frame], [0], [], self.directory)
        self.assertEqual(run.call_args.kwargs["env"]["OMP_THREAD_LIMIT"], "1")
        self.assertEqual(os.environ.get("OMP_THREAD_LIMIT"), before)

    def test_native_requests_across_shots_share_a_byte_identical_decode(self):
        video = self.directory / "shots.mkv"
        M._run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=64x48:rate=8:duration=1.5",
                "-c:v",
                "ffv1",
                str(video),
            ]
        )
        _, stream = M._probe(video)
        requests = [[0, 2, 3], [4, 6, 7], [8, 10, 11]]
        expected = {
            n: hashlib.sha256(frame.tobytes()).hexdigest()
            for shot in requests
            for n, frame in M.decode_selected(video, stream, shot)
        }
        decoded, pages = {}, []
        original_decode, original_selected = M._decode, M.decode_selected

        def coarse(*args):
            frames, _ = original_decode(*args)
            return frames, 0.25

        def selected(*args):
            for n, frame in original_selected(*args):
                decoded[n] = hashlib.sha256(frame.tobytes()).hexdigest()
                yield n, frame

        def camera(frames, times, mask):
            keys = [dict(t=t, tx=0.0, ty=0.0, scale=1.0, rotation=0.0) for t in times]
            return (
                keys,
                dict(
                    keyframes=[],
                    fit_residual_px=0.0,
                    identifiable=False,
                    reason="synthetic",
                ),
                [],
            )

        def source(frames, times, *args, extra_samples, **kwargs):
            pages.append(
                [
                    hashlib.sha256(frame.tobytes()).hexdigest()
                    for frame in frames + list(extra_samples.values())
                ]
            )
            return []

        with ExitStack() as stack:
            for name, value in {
                "cut_breaks": {4: {}, 8: {}},
                "gradual_spans": [],
                "lighting_changes": [],
                "events": ([], []),
                "still_layout": ([], {"limitations": []}),
                "ocr_tracks": ([], {}),
                "overlays": (np.zeros((48, 64), np.uint8), []),
            }.items():
                stack.enter_context(patch("measure." + name, return_value=value))
            stack.enter_context(patch("measure._decode", side_effect=coarse))
            stack.enter_context(patch("measure.camera", side_effect=camera))
            stack.enter_context(patch("measure._source_texts", side_effect=source))
            calls = stack.enter_context(
                patch("measure.decode_selected", side_effect=selected)
            )
            processes = stack.enter_context(
                patch("measure.subprocess.Popen", wraps=M.subprocess.Popen)
            )
            result = M.measure(video, 0, 1.5, "own", self.directory / "evidence")
        self.assertEqual(decoded, expected)
        self.assertEqual(
            pages,
            [
                [expected[shot[0]], expected[shot[2]], expected[shot[1]]]
                for shot in requests
            ],
        )
        self.assertEqual(sum(f["kind"] == "shot" for f in result["findings"]), 3)
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(calls.call_args.args[2], sorted(expected))
        native_passes = [
            c
            for c in processes.call_args_list
            if any(
                str(arg).startswith("select='") and str(arg).endswith("'")
                for arg in c.args[0]
            )
        ]
        self.assertEqual(len(native_passes), 1)

    def test_sparse_native_requests_use_one_byte_identical_pass(self):
        video = self.directory / "sparse.mkv"
        M._run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=32x24:rate=128:duration=2.1",
                "-c:v",
                "ffv1",
                str(video),
            ]
        )
        _, stream = M._probe(video)
        wanted = list(range(0, 260, 2))
        expected = {
            n: hashlib.sha256(frame.tobytes()).hexdigest()
            for start in range(0, len(wanted), 30)
            for n, frame in M.decode_selected(video, stream, wanted[start : start + 30])
        }
        with patch("measure.subprocess.Popen", wraps=M.subprocess.Popen) as processes:
            observed = {
                n: hashlib.sha256(frame.tobytes()).hexdigest()
                for n, frame in M.decode_selected(video, stream, wanted)
            }
        self.assertEqual(observed, expected)
        self.assertEqual(processes.call_count, 1)

    def test_coarse_ocr_limits_threads_without_changing_the_parent_environment(self):
        import os

        frame, box = caption("TITLE", font_size=28)
        before = os.environ.get("OMP_THREAD_LIMIT")
        with patch(
            "measure.subprocess.run",
            return_value=M.subprocess.CompletedProcess(
                [], 0, tsv([("TITLE", box, 96)]), b""
            ),
        ) as run:
            tracks, _ = M.ocr_tracks([frame], [0], [], self.directory)
        self.assertEqual(len(tracks), 1)
        self.assertEqual(run.call_args.kwargs["env"]["OMP_THREAD_LIMIT"], "1")
        self.assertEqual(os.environ.get("OMP_THREAD_LIMIT"), before)
