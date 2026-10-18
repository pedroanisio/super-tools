"""Structure metrics must depend on pixels, including across buffer alignments."""

import struct
import unittest
from unittest.mock import patch

import cv2
import numpy as np

import measure as M


class StructureTests(unittest.TestCase):
    @staticmethod
    def frames():
        rng = np.random.default_rng(0)
        a = rng.integers(0, 256, (270, 480, 3), dtype=np.uint8)
        return a, np.roll(a, 1, axis=1)

    @staticmethod
    def aligned_copy(frame, alignment):
        storage = np.empty(frame.size + 64, np.uint8)
        offset = (alignment - storage.ctypes.data) % 64
        copy = storage[offset : offset + frame.size].reshape(frame.shape)
        copy[:] = frame
        return copy

    def test_structure_aligned_inputs_and_interleaved_allocations(self):
        a, b = self.frames()
        expected = struct.pack("dd", *M._structure(a, b))
        for cycle in range(3):
            for alignment in range(64):
                with self.subTest(cycle=cycle, alignment=alignment):
                    garbage = [
                        np.empty(137 * (i + 1), np.uint8) for i in range(alignment)
                    ]
                    first = self.aligned_copy(a, alignment)
                    last = self.aligned_copy(b, 63 - alignment)
                    self.assertEqual(first.ctypes.data % 64, alignment)
                    self.assertEqual(last.ctypes.data % 64, 63 - alignment)
                    self.assertEqual(
                        struct.pack("dd", *M._structure(first, last)), expected
                    )
                    del garbage

    def test_structure_intermediate_magnitude_alignment(self):
        rng = np.random.default_rng(6)
        a = np.full((27, 48, 3), 230, np.uint8)
        a[-3:, -8:] = rng.integers(0, 256, (3, 8, 3), dtype=np.uint8)
        a[:, 0] = 0
        b = np.roll(a, 1, axis=1)
        magnitude = cv2.magnitude
        results = []
        for alignment in (0, 16, 32, 48):
            # Keep the real OpenCV computation; control only the allocator's
            # choice of destination address, as happens during a full measure.
            def aligned_magnitude(x, y):
                storage = np.empty(x.size * 4 + 64, np.uint8)
                offset = (alignment - storage.ctypes.data) % 64
                out = storage[offset : offset + x.size * 4].view(np.float32)
                return magnitude(x, y, out.reshape(x.shape))

            with patch.object(cv2, "magnitude", side_effect=aligned_magnitude):
                results.append(struct.pack("dd", *M._structure(a.copy(), b.copy())))
        self.assertEqual(len(set(results)), 1)

    def test_structure_uses_elementwise_sqrt_for_sobel_magnitude(self):
        # OpenCV magnitude's approximation depends on destination alignment.
        # This oracle performs the same Sobel operations with a correctly
        # rounded elementwise sqrt, independent of where each buffer lands.
        a, b = self.frames()
        with patch.object(
            cv2, "magnitude", side_effect=lambda x, y: np.sqrt(x * x + y * y)
        ):
            expected = M._structure(a, b)
        self.assertEqual(M._structure(a, b), expected)


if __name__ == "__main__":
    unittest.main()
