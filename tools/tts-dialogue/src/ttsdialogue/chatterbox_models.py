"""Chatterbox v3 checkpoints: which files, from where, at which revision.

Torch-free on purpose: the engine and the tests read this without the isolated
venv. The worker (``chatterbox_worker``) is what loads the weights.

Two models are known, both built on the Chatterbox **v3** inference code that
Resemble publishes inside its demo Space (the code is not the same as the
``chatterbox-tts`` 0.1.x wheel: a different S3Gen, a 2454-token multilingual
text vocabulary, and a tokenizer config of its own):

``pt-br``     ``ResembleAI/Chatterbox-Multilingual-pt-br``, the dedicated
              Brazilian-Portuguese finetune (``t3_pt_br.safetensors`` +
              ``s3gen_v3.pt``). Portuguese only.
``base-v3``   ``ResembleAI/chatterbox``, the 23-language base model with its v3
              files (``t3_mtl23ls_v3.safetensors`` + ``s3gen_v3.pt``).

Every download is pinned to a revision, so a run today and a run next month load
the same bytes. Update a pin on purpose, after a load-only check.
"""

from __future__ import annotations

import json
import re
import struct
from dataclasses import dataclass
from pathlib import Path

try:
    from .errors import EngineError
except ImportError:  # loaded by file path inside the isolated venv, where the package (and its numpy etc.) is not importable

    class EngineError(RuntimeError):  # type: ignore[no-redef]
        """Same role as ttsdialogue.errors.EngineError."""

#: Resemble's demo Space; its ``chatterbox/src/chatterbox`` tree is the v3 code.
CODE_REPO = "ResembleAI/Chatterbox-Multilingual-TTS-pt-br"
CODE_REVISION = "9e515821e826e207cd617a0fdd0223899ed108ea"
CODE_PATTERNS = ("chatterbox/src/chatterbox/*", "chatterbox/src/chatterbox/**/*")

PT_BR_REPO = "ResembleAI/Chatterbox-Multilingual-pt-br"
PT_BR_REVISION = "b3952f18bc2eaa72b9bd7c17d2c4653bcad4770d"
BASE_REPO = "ResembleAI/chatterbox"
BASE_REVISION = "5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18"

TOKENIZER_FILE = "grapheme_mtl_merged_expanded_v1.json"
S3GEN_FILE = "s3gen_v3.pt"
#: text vocabulary of every multilingual v3 T3 (``text_emb.weight`` rows)
TEXT_VOCAB = 2454
#: speech vocabulary of the S3 tokenizer (``speech_emb.weight`` rows)
SPEECH_VOCAB = 8194

MODEL_CHOICES = ("auto", "pt-br", "base-v3")


@dataclass(frozen=True)
class RemoteFile:
    """One file of a model: where it lives and what the worker names it locally."""

    repo: str
    revision: str
    filename: str
    local_name: str


@dataclass(frozen=True)
class ChatterboxModel:
    key: str
    title: str
    #: language ids the model speaks; ``None`` means every Chatterbox language
    languages: frozenset[str] | None
    t3: RemoteFile
    s3gen: RemoteFile
    tokenizer: RemoteFile
    #: ``ve.pt`` (voice encoder) and ``conds.pt`` (built-in voice) come from the base repo
    voice_encoder: RemoteFile
    conds: RemoteFile
    text_vocab: int = TEXT_VOCAB
    speech_vocab: int = SPEECH_VOCAB

    def files(self) -> tuple[RemoteFile, ...]:
        return (self.t3, self.s3gen, self.tokenizer, self.voice_encoder, self.conds)

    def supports(self, language: str) -> bool:
        return self.languages is None or normalize_language(language) in self.languages


_VE = RemoteFile(BASE_REPO, BASE_REVISION, "ve.pt", "ve.pt")
_CONDS = RemoteFile(BASE_REPO, BASE_REVISION, "conds.pt", "conds.pt")

MODELS: dict[str, ChatterboxModel] = {
    "pt-br": ChatterboxModel(
        key="pt-br",
        title="Chatterbox Multilingual v3, Brazilian Portuguese finetune",
        languages=frozenset({"pt"}),
        t3=RemoteFile(PT_BR_REPO, PT_BR_REVISION, "t3_pt_br.safetensors", "t3_pt_br.safetensors"),
        s3gen=RemoteFile(PT_BR_REPO, PT_BR_REVISION, S3GEN_FILE, S3GEN_FILE),
        tokenizer=RemoteFile(PT_BR_REPO, PT_BR_REVISION, TOKENIZER_FILE, TOKENIZER_FILE),
        voice_encoder=_VE,
        conds=_CONDS,
    ),
    "base-v3": ChatterboxModel(
        key="base-v3",
        title="Chatterbox Multilingual v3 (23 languages)",
        languages=None,
        t3=RemoteFile(BASE_REPO, BASE_REVISION, "t3_mtl23ls_v3.safetensors", "t3_mtl23ls_v3.safetensors"),
        s3gen=RemoteFile(BASE_REPO, BASE_REVISION, S3GEN_FILE, S3GEN_FILE),
        tokenizer=RemoteFile(BASE_REPO, BASE_REVISION, TOKENIZER_FILE, TOKENIZER_FILE),
        voice_encoder=_VE,
        conds=_CONDS,
    ),
}


def normalize_language(language: str) -> str:
    """``pt-BR``, ``pt_br`` and ``PT`` are all Chatterbox's ``pt``."""
    return re.split(r"[-_]", (language or "").strip().lower())[0]


def resolve_model(choice: str, language: str) -> ChatterboxModel:
    """The model for ``choice`` (``auto``, ``pt-br`` or ``base-v3``) and a script language.

    ``auto`` picks the Brazilian finetune for Portuguese and the base v3 model for
    everything else. An explicit ``pt-br`` with a non-Portuguese language is an error:
    that finetune has one language, and silently reading English with it would only
    produce a wrong-sounding take.
    """
    if choice not in MODEL_CHOICES:
        raise EngineError(f"unknown chatterbox model {choice!r}; choose from {list(MODEL_CHOICES)}")
    lang = normalize_language(language)
    key = ("pt-br" if lang == "pt" else "base-v3") if choice == "auto" else choice
    model = MODELS[key]
    if not model.supports(lang):
        raise EngineError(
            f"chatterbox model {key!r} speaks only {sorted(model.languages or [])}, "
            f"the script language is {language!r}; use --chatterbox-model base-v3 or auto"
        )
    return model


def read_safetensors_header(path: str | Path) -> dict[str, object]:
    """The JSON header of a ``.safetensors`` file (tensor names, dtypes, shapes), without torch."""
    with open(path, "rb") as fh:
        raw = fh.read(8)
        if len(raw) != 8:
            raise EngineError(f"{path}: too short to be a safetensors file")
        (n,) = struct.unpack("<Q", raw)
        if n > 64 * 1024 * 1024:
            raise EngineError(f"{path}: implausible safetensors header length {n}")
        body = fh.read(n)
    if len(body) != n:
        raise EngineError(f"{path}: truncated safetensors header")
    try:
        header = json.loads(body)
    except ValueError as exc:
        raise EngineError(f"{path}: safetensors header is not JSON ({exc})") from exc
    if not isinstance(header, dict):
        raise EngineError(f"{path}: safetensors header is not an object")
    return header


def check_t3_header(path: str | Path, model: ChatterboxModel) -> dict[str, object]:
    """Fail early, with the numbers, when a T3 checkpoint is not the one ``model`` expects.

    Loading a 2.1 GB state dict into a T3 of the wrong vocabulary fails late and with a
    shape error that does not say which file is at fault. The header says it for free.
    Returns the evidence (shapes) for the load report.
    """
    header = read_safetensors_header(path)
    shapes: dict[str, list[int]] = {}
    for name in ("text_emb.weight", "text_head.weight", "speech_emb.weight", "speech_head.weight"):
        entry = header.get(name)
        if not isinstance(entry, dict) or "shape" not in entry:
            raise EngineError(f"{path}: no tensor {name!r}; this is not a Chatterbox T3 checkpoint")
        shapes[name] = [int(x) for x in entry["shape"]]  # type: ignore[call-overload]
    bad = []
    if shapes["text_emb.weight"][0] != model.text_vocab:
        bad.append(f"text_emb.weight has {shapes['text_emb.weight'][0]} rows, expected {model.text_vocab}")
    if shapes["text_head.weight"][0] != model.text_vocab:
        bad.append(f"text_head.weight has {shapes['text_head.weight'][0]} rows, expected {model.text_vocab}")
    if shapes["speech_emb.weight"][0] != model.speech_vocab:
        bad.append(f"speech_emb.weight has {shapes['speech_emb.weight'][0]} rows, expected {model.speech_vocab}")
    if bad:
        raise EngineError(f"{Path(path).name} does not match model {model.key!r}: " + "; ".join(bad))
    meta = header.get("__metadata__")
    return {"shapes": shapes, "metadata": meta if isinstance(meta, dict) else {}}
