"""Shared fixtures: a dependency-free FakeEngine and small wav helpers.

The heavy TTS engines never run in tests; the pipeline is exercised end to
end with FakeEngine (which writes real little wavs via the stdlib ``wave``
module) plus the system ffmpeg for fx/concat/probe steps.
"""

from __future__ import annotations

import math
import shutil
import struct
import wave
from pathlib import Path
from typing import ClassVar

import pytest

from ttsdialogue.engines import Engine
from ttsdialogue.errors import VoiceError

SR = 24000

requires_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)


def write_wav(
    path: Path,
    seconds: float,
    freq: float = 440.0,
    sr: int = SR,
    amp: float = 0.3,
) -> Path:
    """Write a mono s16 sine wav (deterministic, no ffmpeg needed)."""
    n = max(1, int(seconds * sr))
    frames = bytearray()
    for i in range(n):
        v = int(amp * 32767 * math.sin(2 * math.pi * freq * i / sr))
        frames += struct.pack("<h", v)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(bytes(frames))
    return path


def wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / w.getframerate()


def write_bout_wav(
    path: Path,
    calls: int = 3,
    call: float = 0.18,
    gap: float = 0.08,
    tail: float = 0.5,
    sr: int = SR,
) -> Path:
    """A stand-in for a synthesized laugh: `calls` tone bursts separated by
    silent gaps, then a long silent TAIL — the padding real engines emit and
    that the shaper is supposed to trim."""
    frames = bytearray()

    def tone(seconds: float) -> None:
        for i in range(int(seconds * sr)):
            v = int(0.5 * 32767 * math.sin(2 * math.pi * 300 * i / sr))
            frames.extend(struct.pack("<h", v))

    def hush(seconds: float) -> None:
        frames.extend(b"\x00\x00" * int(seconds * sr))

    for i in range(calls):
        tone(call)
        if i < calls - 1:
            hush(gap)
    hush(tail)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(bytes(frames))
    return path


#: Characters per second of speech the fake engine emits. Real conversational
#: speech runs ~14-18 chars/s, and the quality gate rejects a part whose duration
#: is wildly out of line with its text — so a fixture that spoke at 250 chars/s
#: (the old 4 ms/char model) is indistinguishable from a truncated take, and
#: every part would be flagged. The fixture has to speak at a human rate.
FAKE_CHARS_PER_SEC = 15.0


class FakeEngine(Engine):
    """Deterministic engine: 'synthesis' time scales with text length.

    Duration model: 0.08s + len(text)/15 chars-per-second, divided by speed —
    plausible enough that pacing, captions and the QA gate all see something
    speech-shaped, while staying cheap to generate.
    """

    name = "fake"
    supports_builtin = True
    languages: ClassVar[set[str] | None] = {"en", "pt"}

    def __init__(
        self,
        device: str = "auto",
        clone_only: bool = False,
        fail_times: int = 0,
        **_: object,
    ):
        super().__init__(device)
        self.clone_only = clone_only
        self.fail_times = fail_times
        self.loaded = False
        self.closed = False
        self.calls: list[dict[str, object]] = []
        if clone_only:
            self.supports_builtin = False

    def load(self) -> None:
        self.loaded = True

    def close(self) -> None:
        self.closed = True

    def builtin_speakers(self) -> list[str]:
        return ["Alpha", "Beta"]

    def validate_voice(self, voice: str) -> None:
        if self.clone_only and not Path(voice).is_file():
            raise VoiceError(f"fake engine (clone-only) needs a file, got {voice!r}")

    def synth(
        self,
        text: str,
        voice: str,
        language: str,
        speed: float,
        dest: Path,
        seed: int | None = None,
    ) -> None:
        self.calls.append(
            {
                "text": text,
                "voice": voice,
                "language": language,
                "speed": speed,
                "dest": dest,
                "seed": seed,
            }
        )
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("flaky fake synthesis")
        seconds = 0.08 + len(text) / FAKE_CHARS_PER_SEC / max(speed, 0.1)
        write_wav(dest, seconds, freq=300 + 10 * (len(text) % 40))


@pytest.fixture
def fake_engine() -> FakeEngine:
    return FakeEngine()


@pytest.fixture
def dialogue_file(tmp_path: Path) -> Path:
    script = tmp_path / "dialogue.txt"
    script.write_text(
        "# a comment\n"
        "[host]: Welcome to the show.\n"
        "\n"
        "[guest|excited]: Thrilled to be here.\n"
        "\n"
        "[pause: 0.4]\n"
        "[host]: Let's begin.\n",
        encoding="utf-8",
    )
    return script
