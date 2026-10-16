"""Real AV1 regressions for dense and source-resolution ffmpeg frame reads."""

import json
import subprocess
import unittest
from unittest.mock import patch

import numpy as np

import measure as M
import test_video_rea as V1


class DecodingTests(unittest.TestCase):
    setUp = V1.VideoReaTests.setUp

    def test_av1_frame_count_cut_and_source_geometry(self):
        encoders = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        available = [
            line.split()[1]
            for line in encoders.splitlines()
            if "(codec av1)" in line or " SVT-AV1" in line
        ]
        if not available:
            self.skipTest("Local ffmpeg lists no AV1 encoder")
        encoder = "libsvtav1" if "libsvtav1" in available else available[0]
        options = (
            ["-preset", "12", "-svtav1-params", "lp=1"]
            if encoder == "libsvtav1"
            else []
        )
        frames = []
        for i in range(24):
            frame = np.full((360, 640, 3), 25 if i < 12 else 230, np.uint8)
            if 4 <= i < 12:
                frame[100:280, 80:180] = [169, 138, 250]
            frames.append(frame)
        path = self.dir / "known-av1.mkv"
        encoded = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                "640x360",
                "-r",
                "12",
                "-i",
                "-",
                "-c:v",
                encoder,
                *options,
                "-g",
                "1",
                "-pix_fmt",
                "yuv420p",
                str(path),
            ],
            input=np.stack(frames).tobytes(),
            capture_output=True,
        )
        self.assertEqual(encoded.returncode, 0, encoded.stderr.decode())
        probe = json.loads(
            subprocess.check_output(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-count_frames",
                    "-show_entries",
                    "stream=codec_name,nb_read_frames",
                    "-of",
                    "json",
                    str(path),
                ]
            )
        )["streams"][0]
        self.assertEqual(probe["codec_name"], "av1")
        self.assertEqual(int(probe["nb_read_frames"]), 24)
        with (
            patch("measure.cv2.VideoCapture", side_effect=AssertionError("Use ffmpeg")),
            patch("measure.shutil.which", return_value=None),
            patch("measure.source_geometry", wraps=M.source_geometry) as geometry,
        ):
            evidence = M.measure(path, 0, 2, "third-party", self.dir / "out")
        shots = [f for f in evidence["findings"] if f["kind"] == "shot"]
        self.assertEqual([s["value"]["start_frame"] for s in shots], [0, 12])
        self.assertEqual(
            sum(len(s["evidence"]["metric"]["scores"]) for s in shots),
            int(probe["nb_read_frames"]),
        )
        self.assertTrue(any(call.args[5] for call in geometry.call_args_list))
        project = next(f for f in evidence["findings"] if f["kind"] == "project")
        self.assertEqual(
            project["evidence"]["metric"]["decoded_frames"],
            int(probe["nb_read_frames"]),
        )


if __name__ == "__main__":
    unittest.main()
