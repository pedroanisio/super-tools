"""V1f: bounded colour work, literal TSV words, and concise camera reasons."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

import measure as M


class V1fTests(unittest.TestCase):
    def test_literal_quote_does_not_swallow_following_tsv_words(self):
        header = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        words = ['"', "HELLO", "WORLD", "BAD\x00WORD", "BAD\x1bWORD"]
        raw = header + "".join(
            f"5\t1\t1\t1\t1\t{i + 1}\t{i * 15}\t10\t12\t10\t95\t{word}\n"
            for i, word in enumerate(words)
        )
        root = Path(__file__).resolve().parents[2] / "generated/video-rea/v1f"
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=root) as directory:
            with (
                patch("measure.shutil.which", return_value="/usr/bin/tesseract"),
                patch("measure._run", return_value=raw.encode()),
            ):
                tracks, status = M.ocr_tracks(
                    [np.zeros((60, 120, 3), np.uint8)], [0.0], [], Path(directory)
                )
        self.assertEqual(status["dropped_tokens"], 3)
        self.assertEqual(
            [k["text"] for tr in tracks for k in tr["value"]["keys"]], ["HELLO WORLD"]
        )
        self.assertFalse(
            any(
                c in k["text"]
                for tr in tracks
                for k in tr["value"]["keys"]
                for c in "\t\n\r\x00\x1b"
            )
        )

    def test_colour_full_frame_passes_do_not_grow_with_seeds(self):
        for count in (4, 64):
            first = np.full((180, 280, 3), 20, np.uint8)
            next_frame = first.copy()
            for i in range(count):
                x, y = 5 + (i % 8) * 33, 5 + (i // 8) * 21
                next_frame[y : y + 10, x : x + 12] = [80 + i * 2, 180, 220 - i]
            frames = [first, next_frame, next_frame.copy(), next_frame.copy()]
            absolute = np.abs
            passes = []

            def counted(array, *args, **kwargs):
                if array.shape == first.shape:
                    passes.append(1)
                return absolute(array, *args, **kwargs)

            with patch("measure.np.abs", side_effect=counted):
                shapes, _ = M.events(
                    frames, [0, 0.1, 0.2, 0.3], np.zeros(first.shape[:2], np.uint8)
                )
            self.assertEqual(len(shapes), count)
            self.assertLessEqual(len(passes), len(frames) * 3)

    def test_camera_failed_thresholds_are_single_statements(self):
        frames = [np.full((80, 120, 3), 30, np.uint8)] * 3
        _, metric, limits = M.camera(frames, [0, 0.5, 1], np.zeros((80, 120), np.uint8))
        expected = (
            "Textured support 0.0% < 1% required. Dense texture 0.0% < 12% required."
        )
        self.assertEqual(metric["reason"], expected)
        self.assertEqual(limits, [expected])

    def test_sparse_and_dense_colour_regions_match_full_frame_labelling(self):
        import cv2

        rng = np.random.default_rng(17)
        for sparse in (True, False):
            frame = rng.integers(0, 256, (80, 120, 3), dtype=np.uint8)
            if sparse:
                for y, x in ((0, 0), (1, 1), (40, 60), (79, 119)):
                    frame[y, x] = [100, 120, 140]
            else:
                frame[10:30, 20:60] = [100, 120, 140]
            allowed = np.ones((80, 120), bool)
            allowed[12:15, 20:60] = False
            index = M._ColourIndex(frame, allowed)
            for colour in (
                np.array([100, 120, 140]),
                np.array([100.5, 120.5, 140.5]),
                np.array([250, 250, 250]),
            ):
                expected = np.max(np.abs(frame.astype(float) - colour), axis=2) < 8
                np.testing.assert_array_equal(
                    index.pixels(colour), np.flatnonzero(expected)
                )
                self.assertEqual(index.count(colour), int(expected.sum()))
                ids, labels, stats = index.regions(colour)
                _, dense, reference, _ = cv2.connectedComponentsWithStats(
                    (expected & allowed).astype(np.uint8)
                )
                self.assertEqual(
                    sorted(map(tuple, stats[1:])), sorted(map(tuple, reference[1:]))
                )
                for label in range(1, len(stats)):
                    selected = ids[labels == label]
                    self.assertEqual(len(np.unique(dense.ravel()[selected])), 1)
                # Exercise cached regions without another labelling pass.
                again = index.regions(colour)
                np.testing.assert_array_equal(again[1], labels)

    def test_colour_tolerance_strict_boundaries_and_cache_eviction(self):
        frame = np.array(
            [[[92, 100, 100], [93, 100, 100], [107, 100, 100], [108, 100, 100]]],
            dtype=np.uint8,
        )
        index = M._ColourIndex(frame, np.ones((1, 4), bool))
        for i in range(40):
            index.regions(np.array([100 + i / 2, 100, 100]))
        np.testing.assert_array_equal(index.pixels(np.array([100, 100, 100])), [1, 2])
        np.testing.assert_array_equal(
            index.pixels(np.array([100.5, 100, 100])), [1, 2, 3]
        )

    def test_selection_caches_remain_bounded_after_many_colours(self):
        values = np.arange(400)
        frame = np.column_stack(
            (values % 256, values // 256 * 80, np.full(400, 100))
        ).astype(np.uint8)[None]
        index = M._ColourIndex(frame, np.ones((1, 400), bool))
        for colour in frame[0]:
            index.regions(colour.astype(float))
        self.assertLessEqual(index.cached_pixels, 4 * 400)
        self.assertLessEqual(index.cached_region_pixels, 4 * 400)
        self.assertLessEqual(len(index.cache), 256)
        self.assertLessEqual(len(index.region_cache), 256)
        np.testing.assert_array_equal(
            index.pixels(frame[0, 0].astype(float)), np.arange(8)
        )

    def test_sparse_labels_preserve_full_frame_tie_break_order(self):
        import cv2

        chosen = np.random.default_rng(12).random((40, 60)) < 0.02
        frame = np.full((40, 60, 3), 20, np.uint8)
        frame[chosen] = [100, 120, 140]
        ids, labels, _ = M._ColourIndex(frame, np.ones_like(chosen)).regions(
            np.array([100, 120, 140])
        )
        _, reference, _, _ = cv2.connectedComponentsWithStats(chosen.astype(np.uint8))
        np.testing.assert_array_equal(labels, reference.ravel()[ids])

    def test_scattered_selection_uses_bounded_packed_component_pass(self):
        import cv2

        frame = np.full((400, 600, 3), 20, np.uint8)
        for y in range(5, 400, 40):
            for x in range(5, 600, 60):
                frame[y : y + 4, x : x + 4] = [100, 120, 140]
        index = M._ColourIndex(frame, np.ones(frame.shape[:2], bool))
        colour = np.array([100, 120, 140])
        with patch(
            "measure.cv2.connectedComponents", wraps=cv2.connectedComponents
        ) as label:
            ids, _, stats = index.regions(colour)
        self.assertEqual(len(stats) - 1, 100)
        self.assertEqual(label.call_count, 1)
        self.assertLessEqual(label.call_args.args[0].size, 289 * len(ids))

    def test_equal_selections_share_labels_across_float_seed_medians(self):
        import cv2

        frame = np.full((80, 120, 3), 20, np.uint8)
        frame[10:30, 20:40] = [100, 120, 140]
        index = M._ColourIndex(frame, np.ones(frame.shape[:2], bool))
        with patch(
            "measure.cv2.connectedComponentsWithStats",
            wraps=cv2.connectedComponentsWithStats,
        ) as label:
            for offset in np.linspace(-1, 1, 40):
                index.regions(np.array([100, 120, 140]) + offset)
        self.assertEqual(label.call_count, 1)

    def test_component_indices_preserve_boxes_membership_and_order(self):
        mask = np.random.default_rng(31).random((60, 90)) < 0.2
        expected = M._components(mask, 4)
        actual = M._component_pixels(mask, 4)
        self.assertEqual([box for box, _ in actual], [box for box, _ in expected])
        for (_, ids), (_, component) in zip(actual, expected):
            self.assertEqual(ids.ndim, 1)
            np.testing.assert_array_equal(ids, np.flatnonzero(component))

    def test_dense_crop_is_preferred_when_packing_would_cost_more(self):
        import cv2

        selected = np.random.default_rng(62).random((160, 240)) < 0.02
        frame = np.full((160, 240, 3), 20, np.uint8)
        frame[selected] = [100, 120, 140]
        index = M._ColourIndex(frame, np.ones(selected.shape, bool))
        with patch(
            "measure.cv2.connectedComponentsWithStats",
            wraps=cv2.connectedComponentsWithStats,
        ) as label:
            ids, _, _ = index.regions(np.array([100, 120, 140]))
        self.assertEqual(label.call_count, 1)
        self.assertLessEqual(label.call_args.args[0].size, 578 * len(ids))

    def test_local_selection_recovers_complete_components_touching_seed(self):
        frame = np.full((120, 200, 3), 20, np.uint8)
        frame[30:90, 20:80] = [100, 120, 140]
        frame[20:30, 150:160] = [100, 120, 140]
        index = M._ColourIndex(frame, np.ones(frame.shape[:2], bool))
        seed = np.array([50 * 200 + 50])
        ids, labels, stats = index.touching(
            np.array([100, 120, 140]), seed, [50, 50, 1, 1]
        )
        hit = labels[np.searchsorted(ids, seed)][0]
        np.testing.assert_array_equal(stats[hit, :4], [20, 30, 60, 60])
        self.assertEqual(np.count_nonzero(labels == hit), 3600)

        # Compare touched components with the full-frame oracle on fragmented
        # masks, including ties and connections beyond the initial margin.
        for random_seed in range(5):
            chosen = np.random.default_rng(random_seed).random((60, 90)) < 0.3
            frame = np.full((60, 90, 3), 20, np.uint8)
            frame[chosen] = [100, 120, 140]
            seed_mask = np.zeros_like(chosen)
            seed_mask[20:35, 30:45] = chosen[20:35, 30:45]
            seed = np.flatnonzero(seed_mask)
            index = M._ColourIndex(frame, np.ones_like(chosen))
            local = index.touching(np.array([100, 120, 140]), seed, [30, 20, 15, 15])
            global_regions = index.regions(np.array([100, 120, 140]))

            def touched(result):
                ids, labels, stats = result
                values = np.unique(labels[np.searchsorted(ids, seed)])
                return sorted(
                    (tuple(stats[label]), tuple(ids[labels == label]))
                    for label in values
                )

            self.assertEqual(touched(local), touched(global_regions))

    def test_prior_box_query_preserves_hollow_and_fragmented_candidates(self):
        import cv2

        for hollow in (True, False):
            frame = np.random.default_rng(705).integers(
                0, 256, (180, 280, 3), dtype=np.uint8
            )
            if hollow:
                cv2.rectangle(frame, (60, 30), (220, 150), (100, 120, 140), 2)
            else:
                selected = np.random.default_rng(51).random((180, 280)) < 0.1
                frame[selected] = [100, 120, 140]
            index = M._ColourIndex(frame, np.ones(frame.shape[:2], bool))
            box = [130, 80, 20, 20]
            actual = index.overlapping(np.array([100, 120, 140]), box)
            expected = index.regions(np.array([100, 120, 140]))

            def candidates(result):
                ids, labels, stats = result
                return [
                    (tuple(stats[label]), tuple(ids[labels == label]))
                    for label in range(1, len(stats))
                    if stats[label, 4] >= 4
                    and M._overlap(box, stats[label, :4].tolist()) > 0.1
                ]

            self.assertEqual(candidates(actual), candidates(expected))

    def test_local_colour_selection_uses_exact_compiled_integer_ranges(self):
        import cv2

        for red in (0, 0.5, 100, 100.5, 254.5, 255):
            frame = np.full((80, 120, 3), 20, np.uint8)
            frame[10:30, 20:40] = [int(red), 120, 140]
            frame[10:30, 19] = [max(0, int(red) - 8), 120, 140]
            frame[10:30, 40] = [min(255, int(red) + 8), 120, 140]
            colour = np.array([red, 120, 140])
            index = M._ColourIndex(frame, np.ones(frame.shape[:2], bool))
            seed = np.array([20 * 120 + 30])
            with patch("measure.cv2.inRange", wraps=cv2.inRange) as select:
                ids, labels, stats = index.touching(colour, seed, [30, 20, 1, 1])
            self.assertGreater(select.call_count, 0)
            label = labels[np.searchsorted(ids, seed)][0]
            expected = np.max(np.abs(frame.astype(float) - colour), axis=2) < 8
            _, dense, reference, _ = cv2.connectedComponentsWithStats(
                expected.astype(np.uint8)
            )
            np.testing.assert_array_equal(stats[label], reference[dense[20, 30]])
