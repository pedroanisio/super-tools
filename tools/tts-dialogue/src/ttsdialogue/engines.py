"""Pluggable TTS backends.

Each engine is constructed cheaply (so callers can query capabilities and
validate voice mappings *before* the slow model load), then ``load()``-ed
once and driven per part via ``synth()``.

Engine contract
---------------
    SAMPLE_RATE: int                 # output rate of the wavs synth() writes
    supports_builtin: bool           # True if a voice may be a built-in speaker
                                     #   name (XTTS); False if clone-only (F5)
    languages: set[str] | None       # allowed language codes, None = unchecked
    load() -> None                   # heavy, one-time model load
    close() -> None                  # release resources (idempotent)
    builtin_speakers() -> list[str]  # if supports_builtin
    validate_voice(voice) -> None    # raise on a bad mapping (fail fast, pre-load)
    synth(text, voice, language, speed, dest, seed=None) -> None  # write one wav

Add a backend by subclassing :class:`Engine` and calling
:func:`register_engine`. Engines are not thread-safe; drive one engine from
one thread/process.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

from .chatterbox_models import resolve_model
from .chunking import DEFAULT_LIMIT, chunk_text
from .const import SAMPLE_RATE
from .errors import DependencyError, EngineError, SynthesisError, VoiceError

log = logging.getLogger(__name__)

os.environ.setdefault("COQUI_TOS_AGREED", "1")

#: File suffixes treated as "this voice is a cloning reference, not a
#: built-in speaker name".
REFERENCE_SUFFIXES = (".wav", ".mp3", ".ogg", ".flac", ".m4a")


def resolve_device(device: str) -> str:
    """Map 'auto'/'cuda'/'cpu' to a concrete device (cuda only if available)."""
    if device in ("auto", "cuda"):
        try:
            import torch

            if torch.cuda.is_available():
                return "cuda"
        except Exception:
            pass
        if device == "cuda":
            log.warning("CUDA requested but unavailable — using CPU")
    return "cpu"


def _seed_torch(seed: int | None) -> None:
    if seed is None:
        return
    try:
        import torch

        torch.manual_seed(seed)
    except ImportError:
        pass


class Engine:
    """Base class for TTS backends. See the module docstring for the contract."""

    name = "base"
    SAMPLE_RATE = SAMPLE_RATE
    supports_builtin = False
    languages: ClassVar[set[str] | None] = None

    def __init__(self, device: str = "auto"):
        self.device = device

    def load(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass

    def __enter__(self) -> Engine:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def builtin_speakers(self) -> list[str]:
        return []

    def validate_voice(self, voice: str) -> None:
        raise NotImplementedError

    def synth(
        self,
        text: str,
        voice: str,
        language: str,
        speed: float,
        dest: Path,
        seed: int | None = None,
    ) -> None:
        raise NotImplementedError


def _looks_like_reference(voice: str) -> bool:
    """A voice string is a cloning-reference path (vs a built-in speaker name)
    if it has an audio suffix or points at an existing file."""
    p = Path(voice)
    return p.suffix.lower() in REFERENCE_SUFFIXES or p.is_file()


# ─────────────────────────────────────────────────────────────────────────────
# XTTS-v2 — built-in named speakers OR zero-shot cloning from a reference
# ─────────────────────────────────────────────────────────────────────────────


class XTTSEngine(Engine):
    name = "xtts"
    supports_builtin = True
    languages: ClassVar[set[str] | None] = {
        "en",
        "es",
        "fr",
        "de",
        "it",
        "pt",
        "pl",
        "tr",
        "ru",
        "nl",
        "cs",
        "ar",
        "zh-cn",
        "ja",
        "hu",
        "ko",
        "hi",
    }

    def __init__(self, device: str = "auto"):
        super().__init__(device)
        self._tts: Any = None

    def load(self) -> None:
        try:
            from TTS.api import TTS
        except ImportError as e:
            raise DependencyError(
                "XTTS engine requires the 'coqui-tts' package. Install with:\n"
                "  pip install 'ttsdialogue[xtts]'"
            ) from e
        dev = resolve_device(self.device)
        log.info("engine xtts: device %s", dev)
        log.info("loading XTTS-v2 (first run downloads ~1.8GB) ...")
        self._tts = TTS("tts_models/multilingual/multi-dataset/xtts_v2").to(dev)

    def builtin_speakers(self) -> list[str]:
        if self._tts is None:
            raise EngineError("engine not loaded — call load() first")
        speakers = self._tts.synthesizer.tts_model.speaker_manager.speakers
        return sorted(speakers.keys())

    def validate_voice(self, voice: str) -> None:
        p = Path(voice)
        if p.suffix.lower() in REFERENCE_SUFFIXES and not p.is_file():
            # Looks like a cloning reference but the file is absent — that's
            # an error, not a built-in speaker named "foo.wav".
            raise VoiceError(f"voice reference audio not found: {voice}")
        # Bare built-in names can't be checked without the model loaded; accept.

    def _voice_kwargs(self, voice: str) -> dict[str, str]:
        if _looks_like_reference(voice):
            return {"speaker_wav": str(Path(voice).resolve())}
        return {"speaker": voice}

    def synth(
        self,
        text: str,
        voice: str,
        language: str,
        speed: float,
        dest: Path,
        seed: int | None = None,
    ) -> None:
        if self._tts is None:
            raise EngineError("engine not loaded — call load() first")
        _seed_torch(seed)
        kw: dict[str, Any] = {
            "text": text,
            "language": language,
            "file_path": str(dest),
            "split_sentences": True,
            **self._voice_kwargs(voice),
        }
        if abs(speed - 1.0) > 1e-6:
            kw["speed"] = speed
        self._tts.tts_to_file(**kw)


# ─────────────────────────────────────────────────────────────────────────────
# F5-TTS — flow-matching zero-shot cloning (clone-only). A custom checkpoint
# (e.g. a community pt-br model) plugs in via ckpt_file/arch/vocab.
# ─────────────────────────────────────────────────────────────────────────────


class F5Engine(Engine):
    name = "f5"
    supports_builtin = False
    languages = None  # arch-dependent; not hard-validated

    REF_CLIP_SEC = 10.0  # F5 works best with a short (<~12s) reference

    def __init__(
        self,
        device: str = "auto",
        model: str = "F5TTS_v1_Base",
        ckpt_file: str | None = None,
        vocab_file: str | None = None,
        ref_language: str | None = None,
    ):
        super().__init__(device)
        self.model_name = model
        self.ckpt_file = ckpt_file
        self.vocab_file = vocab_file
        self.ref_language = ref_language
        self._f5: Any = None
        self._asr: Any = None
        self._ref_cache: dict[str, tuple[str, str]] = {}  # voice -> (clip, ref_text)
        self._tmp: tempfile.TemporaryDirectory[str] | None = None

    def load(self) -> None:
        try:
            from f5_tts.api import F5TTS
        except ImportError as e:
            raise DependencyError(
                "F5 engine requires the 'f5-tts' package. Install with:\n"
                "  pip install 'ttsdialogue[f5]'"
            ) from e
        dev = resolve_device(self.device)
        ck = f", ckpt {Path(self.ckpt_file).name}" if self.ckpt_file else ""
        log.info("engine f5: device %s, arch %s%s", dev, self.model_name, ck)
        log.info("loading F5-TTS (first run downloads model weights) ...")
        # A custom checkpoint may be the original or the v1 architecture; try
        # the requested arch, then the other, so the right one is picked.
        archs = [self.model_name] + [
            a for a in ("F5TTS_v1_Base", "F5TTS_Base") if a != self.model_name
        ]
        last_err: Exception | None = None
        for arch in archs:
            try:
                self._f5 = F5TTS(
                    model=arch,
                    device=dev,
                    ckpt_file=self.ckpt_file or "",
                    vocab_file=self.vocab_file or "",
                )
                if arch != self.model_name:
                    log.warning("f5: arch %s failed; loaded as %s", self.model_name, arch)
                    self.model_name = arch
                break
            except Exception as e:
                last_err = e
        if self._f5 is None:
            raise EngineError(f"could not load F5 checkpoint with any arch: {last_err}")
        self._tmp = tempfile.TemporaryDirectory(prefix="f5ref_")

    def close(self) -> None:
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None

    def validate_voice(self, voice: str) -> None:
        if not Path(voice).is_file():
            raise VoiceError(
                f"F5 is clone-only: every speaker needs an existing audio "
                f"reference file, got {voice!r}"
            )

    def _transcribe_ref(self, clip: Path) -> str:
        """Transcribe a short reference with a tiny CPU faster-whisper model —
        avoids loading F5's heavy GPU ASR pipeline alongside F5."""
        try:
            from faster_whisper import WhisperModel
        except ImportError as e:
            raise DependencyError(
                "transcribing F5 voice references requires 'faster-whisper' "
                "(pip install 'ttsdialogue[f5]'), or provide a '<ref>.txt' "
                "sidecar with the reference transcript"
            ) from e
        if self._asr is None:
            self._asr = WhisperModel("base", device="cpu", compute_type="int8")
        segments, _ = self._asr.transcribe(
            str(clip), beam_size=1, language=self.ref_language
        )
        return " ".join(s.text.strip() for s in segments).strip()

    def _prep_ref(self, voice: str) -> tuple[str, str]:
        """Per voice (once): clip to REF_CLIP_SEC mono/24k and get its
        transcript — from a '<voice>.txt' sidecar if present, else by
        transcribing. Cached for the engine's lifetime."""
        if voice in self._ref_cache:
            return self._ref_cache[voice]
        if self._tmp is None:
            raise EngineError("engine not loaded — call load() first")
        clip = Path(self._tmp.name) / (Path(voice).stem + ".ref.wav")
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-t",
                f"{self.REF_CLIP_SEC:g}",
                "-i",
                str(Path(voice).resolve()),
                "-ac",
                "1",
                "-ar",
                str(self.SAMPLE_RATE),
                "-c:a",
                "pcm_s16le",
                str(clip),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        sidecar = Path(voice).with_suffix(Path(voice).suffix + ".txt")
        if sidecar.is_file():
            ref_text = sidecar.read_text(encoding="utf-8").strip()
        else:
            ref_text = self._transcribe_ref(clip)
        log.info('f5 ref [%s]: "%.60s..."', Path(voice).name, ref_text)
        self._ref_cache[voice] = (str(clip), ref_text)
        return self._ref_cache[voice]

    def synth(
        self,
        text: str,
        voice: str,
        language: str,
        speed: float,
        dest: Path,
        seed: int | None = None,
    ) -> None:
        if self._f5 is None:
            raise EngineError("engine not loaded — call load() first")
        clip, ref_text = self._prep_ref(voice)
        self._f5.infer(
            ref_file=clip,
            ref_text=ref_text,
            gen_text=text,
            speed=speed,
            seed=seed,  # None → F5 chooses randomly
            file_wave=str(dest),
            show_info=lambda *a, **k: None,  # silence F5's per-call prints
        )


# ─────────────────────────────────────────────────────────────────────────────
# Chatterbox Multilingual v3 — clone-only, very natural, 23 languages incl. pt,
# plus Resemble's dedicated Brazilian-Portuguese finetune (model "pt-br").
# It pins its own torch version (often incompatible with the main venv), so
# it runs in an ISOLATED venv driven by a persistent stdin/stdout worker —
# the subprocess boundary keeps its dependency tree off this environment.
# Model selection and checkpoint pins live in chatterbox_models.py; the Perth
# watermark stays on unless the dummy is allowed explicitly.
# ─────────────────────────────────────────────────────────────────────────────

CHATTERBOX_PYTHON_ENV = "TTSDIALOGUE_CHATTERBOX_PYTHON"


# The pinned v3 stack ships next to the tool's pyproject.toml.
CHATTERBOX_REQUIREMENTS = (
    Path(__file__).resolve().parents[2] / "chatterbox-v3-requirements.txt"
)


def _default_chatterbox_python() -> Path:
    venv = Path.cwd() / ".venv-chatterbox"
    if os.name == "nt":  # pragma: no cover — windows layout
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


class ChatterboxEngine(Engine):
    name = "chatterbox"
    supports_builtin = False
    languages: ClassVar[set[str] | None] = {
        "ar",
        "da",
        "de",
        "el",
        "en",
        "es",
        "fi",
        "fr",
        "he",
        "hi",
        "it",
        "ja",
        "ko",
        "ms",
        "nl",
        "no",
        "pl",
        "pt",
        "ru",
        "sv",
        "sw",
        "tr",
        "zh",
    }

    def __init__(
        self,
        device: str = "auto",
        venv_python: str | os.PathLike[str] | None = None,
        model: str = "auto",
        language: str = "en",
        allow_dummy_watermark: bool = False,
    ):
        super().__init__(device)
        self.model = resolve_model(model, language)
        # a finetune has fewer languages than the engine class: validate against the model
        self.languages = set(self.model.languages) if self.model.languages is not None else type(self).languages
        self.allow_dummy_watermark = allow_dummy_watermark
        #: characters per request (the demo's limit) and the pause between the chunks of one turn
        self.max_chars = DEFAULT_LIMIT
        self.chunk_pause = 0.18
        self.load_report: dict[str, object] = {}
        self._py = Path(
            venv_python
            or os.environ.get(CHATTERBOX_PYTHON_ENV)
            or _default_chatterbox_python()
        )
        self._worker = Path(__file__).resolve().parent / "chatterbox_worker.py"
        self._proc: subprocess.Popen[str] | None = None

    def load(self) -> None:
        if not self._py.exists():
            # Absolute paths: the lookup is under the cwd, the requirements file
            # next to the tool, so the remedy works from any directory.
            bin_dir = self._py.parent
            if bin_dir.name not in ("bin", "Scripts"):
                bin_dir = _default_chatterbox_python().parent
            venv = bin_dir.parent
            raise DependencyError(
                "Chatterbox isolated venv not found at "
                f"{self._py}\n"
                "Create it (Python 3.11) with the pinned v3 stack:\n"
                f"  uv venv {venv} --python 3.11\n"
                f"  uv pip install --python {venv / 'bin' / 'python'} "
                "--extra-index-url https://download.pytorch.org/whl/cpu "
                f"--index-strategy unsafe-best-match -r {CHATTERBOX_REQUIREMENTS}\n"
                f"or point at an existing one via --chatterbox-python / "
                f"${CHATTERBOX_PYTHON_ENV}."
            )
        dev = resolve_device(self.device)
        log.info("engine chatterbox: device %s (isolated venv worker)", dev)
        log.info("loading %s (first run downloads weights) ...", self.model.title)
        if self.allow_dummy_watermark:
            log.warning("chatterbox: the Perth watermark is explicitly turned OFF")
        self._proc = subprocess.Popen(
            self._worker_command(dev),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        assert self._proc.stdout is not None
        while True:  # wait for the READY handshake
            line = self._proc.stdout.readline()
            if line == "":
                raise EngineError(
                    "chatterbox worker exited during load (see its stderr above)"
                )
            head, _, rest = line.strip().partition(" ")
            if head == "READY":
                if rest:
                    try:
                        self.load_report = json.loads(rest)
                    except ValueError:  # the report is information, never a reason to fail the load
                        self.load_report = {}
                break
            if head == "ERR":
                self.close()
                raise EngineError(f"chatterbox worker could not load {self.model.key!r}: {rest}")
        atexit.register(self.close)

    def _worker_command(self, dev: str) -> list[str]:
        cmd = [str(self._py), str(self._worker), dev, "--model", self.model.key]
        if self.allow_dummy_watermark:
            cmd.append("--allow-dummy-watermark")
        return cmd

    def close(self) -> None:
        if self._proc and self._proc.poll() is None:
            try:
                assert self._proc.stdin is not None
                self._proc.stdin.write('{"cmd": "quit"}\n')
                self._proc.stdin.flush()
                self._proc.wait(timeout=5)
            except Exception:
                self._proc.kill()
        self._proc = None

    def validate_voice(self, voice: str) -> None:
        if not Path(voice).is_file():
            raise VoiceError(
                f"Chatterbox is clone-only: every speaker needs an existing "
                f"audio reference file, got {voice!r}"
            )

    def synth(
        self,
        text: str,
        voice: str,
        language: str,
        speed: float,
        dest: Path,
        seed: int | None = None,
    ) -> None:
        # Chatterbox has no speed parameter; speed settings are ignored
        # (post-fx pitch/gain/filters still apply downstream).
        if self._proc is None or self._proc.poll() is not None:
            raise EngineError("chatterbox worker is not running")
        # The model takes about 300 characters per request (and stops after ~20 s of speech): a longer turn goes
        # in sentence-boundary chunks, never cut inside a number or a name, joined with a short natural pause.
        chunks = chunk_text(text or "", self.max_chars)
        for f in chunks.forced:
            log.warning("chatterbox: no safe break in %r; cut at a space", f[:60])
        parts = chunks.parts or [""]
        if len(parts) == 1:
            self._synth_chunk(parts[0], voice, language, dest)
            return
        with tempfile.TemporaryDirectory(prefix="cbx_") as td:
            files = []
            for i, part in enumerate(parts):
                f = Path(td) / f"c{i}.wav"
                self._synth_chunk(part, voice, language, f)
                files.append(f)
            join_wavs(files, dest, self.chunk_pause)

    def _synth_chunk(self, text: str, voice: str, language: str, dest: Path) -> None:
        assert self._proc is not None
        # Chatterbox raises "max(): reduction dim 1" on ultra-short fragments;
        # ensure terminal punctuation so tiny spans still generate tokens.
        text = (text or "").strip()
        if text and text[-1] not in ".!?,;:":
            text += "."
        req = {
            "text": text,
            "language_id": language,
            "ref": str(Path(voice).resolve()),
            "out": str(dest),
        }
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._proc.stdin.write(json.dumps(req) + "\n")
        self._proc.stdin.flush()
        resp = self._proc.stdout.readline().strip()
        if resp != "OK":
            raise SynthesisError(f"chatterbox synth failed: {resp or '<worker died>'}")


def join_wavs(files: list[Path], dest: Path, pause: float) -> None:
    """Concatenate 16-bit PCM wavs (same rate and channels) with ``pause`` seconds of silence between them."""
    import wave

    with wave.open(str(files[0]), "rb") as first:
        params = first.getparams()
    with wave.open(str(dest), "wb") as out:
        out.setparams(params)
        gap = b"\x00" * (int(round(pause * params.framerate)) * params.sampwidth * params.nchannels)
        for i, f in enumerate(files):
            with wave.open(str(f), "rb") as w:
                if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (params.framerate, params.nchannels, params.sampwidth):
                    raise SynthesisError(f"chunk {f.name} has a different wav format from the first chunk")
                if i:
                    out.writeframes(gap)
                out.writeframes(w.readframes(w.getnframes()))


# ─────────────────────────────────────────────────────────────────────────────
# Registry
# ─────────────────────────────────────────────────────────────────────────────

EngineFactory = Callable[..., Engine]

_REGISTRY: dict[str, EngineFactory] = {}


def register_engine(name: str, factory: EngineFactory) -> None:
    """Register a custom engine factory under ``name`` (overrides built-ins)."""
    _REGISTRY[name] = factory


def available_engines() -> list[str]:
    return sorted(_REGISTRY)


def make_engine(name: str, device: str = "auto", **opts: Any) -> Engine:
    """Instantiate a registered engine (cheap — no model load).

    Engine-specific ``opts``: F5 — ``f5_arch``, ``f5_ckpt``, ``f5_vocab``,
    ``ref_language``; Chatterbox — ``chatterbox_python``, ``chatterbox_model``,
    ``language`` (for ``auto``), ``chatterbox_allow_dummy_watermark``.
    """
    factory = _REGISTRY.get(name)
    if factory is None:
        raise EngineError(f"unknown engine {name!r}; choose from {available_engines()}")
    return factory(device=device, **opts)


def _make_xtts(device: str = "auto", **_: Any) -> Engine:
    return XTTSEngine(device=device)


def _make_f5(device: str = "auto", **opts: Any) -> Engine:
    return F5Engine(
        device=device,
        model=opts.get("f5_arch") or "F5TTS_v1_Base",
        ckpt_file=opts.get("f5_ckpt"),
        vocab_file=opts.get("f5_vocab"),
        ref_language=opts.get("ref_language"),
    )


def _make_chatterbox(device: str = "auto", **opts: Any) -> Engine:
    return ChatterboxEngine(
        device=device,
        venv_python=opts.get("chatterbox_python"),
        model=opts.get("chatterbox_model") or "auto",
        language=opts.get("language") or "en",
        allow_dummy_watermark=bool(opts.get("chatterbox_allow_dummy_watermark")),
    )


register_engine("xtts", _make_xtts)
register_engine("f5", _make_f5)
register_engine("chatterbox", _make_chatterbox)
