#!/usr/bin/env python3
"""Persistent Chatterbox synthesis worker.

Runs under the ISOLATED .venv-chatterbox interpreter (Chatterbox pins
torch 2.6 / cu124, incompatible with the main venv). The ChatterboxEngine in
the main process drives this over a stdin/stdout line protocol so the 0.5B
model is loaded once and reused across all turns.

Protocol (one JSON object per stdin line):
    {"text": ..., "language_id": "pt", "ref": "ref.wav", "out": "chunk.wav"}
    {"cmd": "quit"}
Replies one control line on stdout per request: "READY" once, then "OK" or
"ERR <msg>". Everything else (progress, warnings) goes to stderr.
"""

import json
import sys

# Chatterbox stamps an inaudible Resemble "Perth" watermark on output; its real
# implementation imports unreliably (its lazy submodule load resolves to None
# once torch is imported first), which crashes model construction. We don't
# need provenance marking, so force perth's no-op DummyWatermarker. Do this
# BEFORE importing torch/chatterbox, and re-affirm it on the module Chatterbox
# actually references, so the override can't be undone by import ordering.
import perth

perth.PerthImplicitWatermarker = perth.DummyWatermarker

import torch
import torchaudio
from chatterbox import mtl_tts

mtl_tts.perth.PerthImplicitWatermarker = perth.DummyWatermarker
ChatterboxMultilingualTTS = mtl_tts.ChatterboxMultilingualTTS
print(
    "worker: watermarker ->",
    mtl_tts.perth.PerthImplicitWatermarker.__name__,
    file=sys.stderr,
)

OUT_SR = 24000  # pipeline rate; resample whatever the model emits to this


def main() -> int:
    dev = sys.argv[1] if len(sys.argv) > 1 else "cuda"
    if dev == "cuda" and not torch.cuda.is_available():
        dev = "cpu"
    model = ChatterboxMultilingualTTS.from_pretrained(device=torch.device(dev))
    sr = int(getattr(model, "sr", OUT_SR))
    print("READY", flush=True)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if req.get("cmd") == "quit":
                break
            wav = model.generate(
                req["text"], language_id=req["language_id"], audio_prompt_path=req["ref"]
            )
            wav = wav.detach().cpu().float()
            if wav.dim() == 1:
                wav = wav.unsqueeze(0)
            if sr != OUT_SR:
                wav = torchaudio.functional.resample(wav, sr, OUT_SR)
            torchaudio.save(req["out"], wav, OUT_SR, encoding="PCM_S", bits_per_sample=16)
            print("OK", flush=True)
        except Exception as e:
            print("ERR " + str(e).replace("\n", " ")[:500], flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
