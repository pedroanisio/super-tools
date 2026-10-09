"""Audio decoding regressions; no model download or inference is needed."""
import contextlib
import importlib.util
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
from faster_whisper.audio import decode_audio


def load_tool():
    path = Path(__file__).resolve().parents[1] / "main.py"
    spec = importlib.util.spec_from_file_location("transcribe_audio_test_tool", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class RecordingModel:
    """Replace inference, retaining Whisper's real path-versus-array decode boundary."""
    def __init__(self):
        self.audio = None
        self.options = None

    def transcribe(self, audio, **options):
        if not isinstance(audio, np.ndarray):
            audio = decode_audio(audio)
        self.audio = audio
        self.options = options
        word = SimpleNamespace(start=0.0, end=0.1, word=" Olá", probability=0.9)
        segment = SimpleNamespace(start=0.0, end=0.2, text=" Olá. ", words=[word])
        info = SimpleNamespace(language="pt", language_probability=0.99,
                               duration=len(audio) / 16000)
        return iter([segment]), info


class AudioDecodingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tool = load_tool()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.wav = self.directory / "stereo input.wav"
        rate = 48000
        samples = (np.sin(np.arange(rate // 4) * (2 * np.pi * 440 / rate)) * 12000).astype("<i2")
        with wave.open(str(self.wav), "wb") as out:
            out.setparams((2, 2, rate, 0, "NONE", "not compressed"))
            out.writeframes(np.column_stack((samples, samples)).tobytes())

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required for Ogg regression")
    def test_ogg_transcription_falls_back_when_pyav_rejects_metadata_errors(self):
        ogg = self.directory / "WhatsApp Audio.ogg"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(self.wav),
                        "-c:a", "libopus", str(ogg)], check=True, capture_output=True)
        model = RecordingModel()
        args = SimpleNamespace(output_dir=None, session_id="regression", formats=["txt", "srt", "vtt", "json"],
                               skip_existing=False, language="pt", no_vad=False,
                               word_timestamps=True, initial_prompt="Olá", diarize=False)
        with mock.patch("faster_whisper.audio.av.open", side_effect=TypeError(
                "open() got an unexpected keyword argument 'metadata_errors'")), contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(self.tool.process_file(ogg, model, args))
        self.assertEqual(model.audio.dtype, np.float32)
        self.assertEqual(model.audio.shape, (4000,))
        self.assertGreater(float(np.max(np.abs(model.audio))), 0.1)
        self.assertEqual(model.options, dict(language="pt", vad_filter=True, beam_size=5,
                                             word_timestamps=True, initial_prompt="Olá"))
        self.assertEqual(ogg.with_name("WhatsApp Audio.regression.txt").read_text(), "Olá.\n")
        for extension in args.formats:
            self.assertTrue(ogg.with_name(f"WhatsApp Audio.regression.{extension}").is_file())

    def test_wav_transcription_uses_wave_fallback_without_ffmpeg(self):
        model = RecordingModel()
        with mock.patch("faster_whisper.audio.av.open", side_effect=TypeError("metadata_errors")), \
                mock.patch("shutil.which", return_value=None), contextlib.redirect_stderr(io.StringIO()):
            segments, info = self.tool.transcribe(self.wav, model, None, vad=False)
        self.assertEqual(model.audio.dtype, np.float32)
        self.assertEqual(model.audio.shape, (4000,))
        self.assertEqual(segments[0].text, "Olá.")
        self.assertAlmostEqual(info.duration, 0.25)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required for decode failure regression")
    def test_invalid_media_does_not_reach_inference(self):
        src = self.directory / "broken.ogg"
        src.write_bytes(b"not an audio container")
        model = mock.Mock()
        with self.assertRaisesRegex(RuntimeError, "could not decode audio"):
            self.tool.transcribe(src, model, None, vad=True)
        model.transcribe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
