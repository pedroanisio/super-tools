#!/usr/bin/env python3
"""Persistent Chatterbox v3 synthesis worker.

Runs under the ISOLATED .venv-chatterbox interpreter (Python 3.11 with the exact pins
of chatterbox-v3-requirements.txt, kept apart from the main venv's stack).
``ChatterboxEngine`` in the main process drives
it over a stdin/stdout line protocol, so the model is loaded once and reused for
every turn.

    chatterbox_worker.py [DEVICE] [--model pt-br|base-v3] [--allow-dummy-watermark]
                         [--cache-dir DIR] [--load-only]

Models (see ``chatterbox_models``): ``pt-br`` is Resemble's Brazilian-Portuguese
finetune, ``base-v3`` the 23-language base model with its v3 files. Both run on the
v3 inference code from Resemble's demo Space, fetched at a pinned revision into the
cache directory and imported under its own path: the ``chatterbox-tts`` wheel is
a different codebase and cannot load these checkpoints.

Watermark: Chatterbox stamps an inaudible Resemble "Perth" watermark on every
output, and this worker keeps it ON. If the real watermarker is unavailable the
worker stops with the reason; it does NOT fall back to the no-op watermarker.
``--allow-dummy-watermark`` is the explicit, loud opt-out (default off).

Protocol (one JSON object per stdin line):
    {"text": ..., "language_id": "pt", "ref": "ref.wav", "out": "chunk.wav",
     "exaggeration": 0.5, "temperature": 0.8, "cfg_weight": 0.5}      (last three optional)
    {"cmd": "quit"}
Replies one control line on stdout per request: "READY <json report>" once, then
"OK" or "ERR <msg>". Everything else (progress, warnings) goes to stderr.

``--load-only`` loads everything, stamps a synthetic tone with the model's own
watermarker (the output must differ from the input: the no-op dummy leaves it
identical; SNR and detector score are reported as information), prints the JSON load
report and exits. It synthesises no speech.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path
from typing import Any, Callable, Iterable, TextIO

# perth must be imported BEFORE torch: its real watermarker import is guarded by a
# try/except ImportError and is left as None when it fails, which later shows up as
# "'NoneType' object is not callable" deep inside the model constructor.
try:  # pragma: no cover - exercised only in the real venv
    import perth
except ImportError:  # pragma: no cover
    perth = None  # type: ignore[assignment]

def _load_models_module() -> Any:
    """chatterbox_models.py by file path: importing the ttsdialogue package would pull numpy, ffmpeg helpers and the
    other engines into this isolated venv, which has none of them."""
    import importlib.util

    path = Path(__file__).resolve().with_name("chatterbox_models.py")
    spec = importlib.util.spec_from_file_location("chatterbox_models", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["chatterbox_models"] = mod  # dataclasses look the module up by name
    spec.loader.exec_module(mod)
    return mod


M = _load_models_module()

OUT_SR = 24000  # pipeline rate; whatever the model emits is resampled to this
DEFAULT_CACHE = Path.home() / ".cache" / "ttsdialogue" / "chatterbox"


# ─────────────────────────────────────────────────────────────────────────────
# Watermark guard (pure: takes the perth module, so tests can pass a fake)
# ─────────────────────────────────────────────────────────────────────────────


class WatermarkError(RuntimeError):
    """The real Perth watermarker is not usable and the dummy was not allowed."""


def ensure_real_watermarker(perth_mod: Any, allow_dummy: bool = False) -> str:
    """Make sure ``perth_mod.PerthImplicitWatermarker`` is the real one; return its class name.

    Default: the real watermarker or a ``WatermarkError`` that says why. With
    ``allow_dummy`` the no-op ``DummyWatermarker`` is swapped in, which is the only way
    this function ever installs it, and the caller logs that loudly.
    """
    if perth_mod is None:
        raise WatermarkError(
            "the 'perth' package (resemble-perth) is not importable in this venv; install it, or pass "
            "--chatterbox-allow-dummy-watermark to run without the watermark (not recommended)"
        )
    real = getattr(perth_mod, "PerthImplicitWatermarker", None)
    dummy = getattr(perth_mod, "DummyWatermarker", None)
    if real is None or real is dummy:
        if allow_dummy and dummy is not None:
            perth_mod.PerthImplicitWatermarker = dummy
            return str(dummy.__name__)
        why = _why_perth_missing()
        raise WatermarkError(
            "perth.PerthImplicitWatermarker is not available (the import of its implementation failed"
            + (f": {why}" if why else "")
            + "). Fix the venv (resemble-perth needs setuptools/pkg_resources and numpy<2 compatible wheels), "
            "or pass --chatterbox-allow-dummy-watermark to run without the watermark (not recommended)"
        )
    return str(real.__name__)


def _why_perth_missing() -> str:  # pragma: no cover - real venv only
    try:
        import importlib

        importlib.import_module("perth.perth_net.perth_net_implicit.perth_watermarker")
    except Exception as exc:  # the real reason, which perth's own try/except swallowed
        return f"{type(exc).__name__}: {exc}"
    return ""


# ─────────────────────────────────────────────────────────────────────────────
# Serving (pure: the model and the wav writer are injected)
# ─────────────────────────────────────────────────────────────────────────────


def handle_request(req: dict[str, Any], model: Any, spec: M.ChatterboxModel, write_wav: Callable[[Any, Any, str], None]) -> None:
    """Synthesise one request with ``model`` and write the result with ``write_wav(wav, sr, path)``."""
    lang = M.normalize_language(str(req.get("language_id", "")))
    if not spec.supports(lang):
        raise ValueError(f"model {spec.key!r} speaks only {sorted(spec.languages or [])}, request language is {lang!r}")
    kwargs: dict[str, Any] = {"language_id": lang, "audio_prompt_path": req["ref"]}
    for key in ("exaggeration", "temperature", "cfg_weight"):
        if req.get(key) is not None:
            kwargs[key] = float(req[key])
    wav = model.generate(req["text"], **kwargs)
    write_wav(wav, int(getattr(model, "sr", OUT_SR)), req["out"])


def serve(lines: Iterable[str], out: TextIO, model: Any, spec: M.ChatterboxModel, write_wav: Callable[[Any, Any, str], None]) -> int:
    """The request loop. One reply line per request; never raises on a bad request."""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if req.get("cmd") == "quit":
                break
            handle_request(req, model, spec, write_wav)
            print("OK", file=out, flush=True)
        except Exception as e:  # one bad turn must not kill the worker
            print("ERR " + str(e).replace("\n", " ")[:500], file=out, flush=True)
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# Loading (needs the real venv)
# ─────────────────────────────────────────────────────────────────────────────


def fetch_files(spec: M.ChatterboxModel, cache: Path) -> tuple[Path, Path]:  # pragma: no cover - network
    """Download the pinned model files and the v3 code; return (checkpoint dir, code ``src`` dir)."""
    from huggingface_hub import hf_hub_download, snapshot_download

    token = os.environ.get("HF_TOKEN")
    ckpt = cache / spec.key
    ckpt.mkdir(parents=True, exist_ok=True)
    for f in spec.files():
        src = Path(hf_hub_download(repo_id=f.repo, filename=f.filename, revision=f.revision, repo_type="model", token=token))
        link = ckpt / f.local_name
        if link.is_symlink() or link.exists():
            link.unlink()
        try:
            os.symlink(src, link)
        except OSError:
            import shutil

            shutil.copy(src, link)
    code = Path(
        snapshot_download(
            repo_id=M.CODE_REPO,
            repo_type="space",
            revision=M.CODE_REVISION,
            allow_patterns=list(M.CODE_PATTERNS),
            token=token,
        )
    )
    return ckpt, code / "chatterbox" / "src"


def load_model(spec: M.ChatterboxModel, device: str, cache: Path, allow_dummy: bool) -> tuple[Any, dict[str, Any]]:  # pragma: no cover - real venv
    """Load the v3 model for ``spec``; return (model, load report)."""
    report: dict[str, Any] = {"model": spec.key, "title": spec.title, "device": device}
    report["watermarker"] = ensure_real_watermarker(perth, allow_dummy)
    if report["watermarker"] != "PerthImplicitWatermarker":
        print("worker: WARNING the watermark is OFF (" + report["watermarker"] + ")", file=sys.stderr)
    ckpt, code_src = fetch_files(spec, cache)
    report["files"] = {f.local_name: {"repo": f.repo, "revision": f.revision} for f in spec.files()}
    report["code"] = {"space": M.CODE_REPO, "revision": M.CODE_REVISION}
    report["t3_check"] = M.check_t3_header(ckpt / spec.t3.local_name, spec)

    sys.path.insert(0, str(code_src))  # the Space's tree, importable as `chatterbox`
    import torch  # after perth, see the import note at the top

    from chatterbox import tts as v3  # type: ignore[import-not-found]

    if getattr(v3, "T3_TEXT_VOCAB_SIZE", spec.text_vocab) != spec.text_vocab:
        raise RuntimeError(f"v3 code expects text vocab {v3.T3_TEXT_VOCAB_SIZE}, spec says {spec.text_vocab}")
    model = v3.ChatterboxTTS.from_local(ckpt, torch.device(device) if device != "cpu" else "cpu", t3_filename=spec.t3.local_name, s3gen_filename=spec.s3gen.local_name)
    report["parameters"] = {n: sum(p.numel() for p in getattr(model, n).parameters()) for n in ("t3", "s3gen", "ve")}
    report["text_vocab"] = int(model.t3.text_emb.weight.shape[0])
    report["sample_rate"] = int(model.sr)
    return model, report


def watermark_applied(original: Any, marked: Any) -> dict[str, float]:
    """Measure what ``apply_watermark`` did to a signal; pure Python over two sample sequences.

    The no-op ``DummyWatermarker`` returns its input unchanged (residual exactly 0), the real Perth network
    changes it, so "the output differs from the input" is the check that tells them apart. The residual's size
    is reported (SNR in dB) but NOT judged: on a quiet pure tone, the stand-in used for a no-speech check, it was
    measured at 14.6 dB on sr-lab-01, far louder than on speech, so no threshold from a tone would mean anything.
    The detector score is information only for the same reason: Perth's detector is trained on speech.
    """
    n = min(len(original), len(marked))
    if n == 0:
        raise WatermarkError("the watermark check got an empty signal")
    sig = err = peak = 0.0
    for i in range(n):
        o, m = float(original[i]), float(marked[i])
        sig += o * o
        d = m - o
        err += d * d
        peak = max(peak, abs(d))
    if err == 0.0:
        return {"snr_db": float("inf"), "max_abs_diff": 0.0}
    snr = 10.0 * math.log10(sig / err) if sig > 0 else float("-inf")
    return {"snr_db": snr, "max_abs_diff": peak}


def watermark_check(model: Any) -> dict[str, Any]:  # pragma: no cover - real venv
    """Stamp a synthetic tone with the model's own watermarker; no speech is synthesised."""
    import numpy as np

    sr = int(model.sr)
    t = np.arange(sr * 3) / sr
    tone = (0.2 * np.sin(2 * np.pi * 220 * t) + 0.05 * np.sin(2 * np.pi * 1330 * t)).astype(np.float32)
    marked = np.asarray(model.watermarker.apply_watermark(tone, sample_rate=sr), dtype=np.float32).reshape(-1)
    out: dict[str, Any] = watermark_applied(tone.tolist(), marked.tolist())
    try:
        out["detector_score_marked"] = float(model.watermarker.get_watermark(marked, sample_rate=sr))
        out["detector_score_unmarked"] = float(model.watermarker.get_watermark(tone, sample_rate=sr))
    except Exception as exc:  # information only
        out["detector_error"] = str(exc)[:200]
    return out


def _torch_writer() -> Callable[[Any, Any, str], None]:  # pragma: no cover - real venv
    import torch
    import torchaudio

    def write(wav: Any, sr: Any, path: str) -> None:
        wav = wav.detach().cpu().float()
        if wav.dim() == 1:
            wav = wav.unsqueeze(0)
        if sr != OUT_SR:
            wav = torchaudio.functional.resample(wav, sr, OUT_SR)
        torchaudio.save(path, wav, OUT_SR, encoding="PCM_S", bits_per_sample=16)

    return write


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="chatterbox_worker", description=__doc__.split("\n")[0])
    p.add_argument("device", nargs="?", default="cuda")
    p.add_argument("--model", choices=sorted(M.MODELS), default="pt-br")
    p.add_argument("--allow-dummy-watermark", action="store_true", help="explicit opt-out of the Perth watermark (default: off)")
    p.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE)
    p.add_argument("--load-only", action="store_true", help="load, check, print the report, synthesise nothing")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - real venv
    a = parse_args(sys.argv[1:] if argv is None else argv)
    import torch

    dev = a.device
    if dev == "cuda" and not torch.cuda.is_available():
        dev = "cpu"
    spec = M.MODELS[a.model]
    try:
        model, report = load_model(spec, dev, a.cache_dir, a.allow_dummy_watermark)
        report["watermark_check"] = watermark_check(model)
        if report["watermarker"] == "PerthImplicitWatermarker":
            wc = report["watermark_check"]
            if wc["max_abs_diff"] == 0.0:
                raise WatermarkError(f"the watermarker left a tone untouched (it behaves like the dummy): {wc}")
    except (WatermarkError, M.EngineError) as exc:
        print("ERR " + str(exc).replace("\n", " ")[:900], flush=True)
        print(f"worker: {exc}", file=sys.stderr)
        return 3
    if a.load_only:
        print(json.dumps(report, indent=1, default=str))
        return 0
    print("READY " + json.dumps(report, default=str), flush=True)
    return serve(sys.stdin, sys.stdout, model, spec, _torch_writer())


if __name__ == "__main__":
    sys.exit(main())
