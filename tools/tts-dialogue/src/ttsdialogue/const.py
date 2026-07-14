"""Shared constants for the ttsdialogue package."""

from __future__ import annotations

# XTTS-v2, F5-TTS and Chatterbox all emit (or are resampled to) 24 kHz mono;
# every piece (speech, silence, sfx) is normalized to this so the concat
# demuxer can join them losslessly.
SAMPLE_RATE = 24000
