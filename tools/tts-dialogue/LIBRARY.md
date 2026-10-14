# ttsdialogue

Multi-voice dialogue text-to-speech. Feed it a script (or a diarized
transcript JSON) and get a produced conversation: distinct voices per
speaker, expressive delivery styles, non-verbal sounds (laughs, sighs,
breaths), natural pacing, aligned captions, and broadcast loudness
normalization — with pluggable TTS engines behind a single interface.

```
[host]: Welcome to today's deep dive.
[guest|excited]: Thrilled to be here. (laugh) Let's get into it.
[pause: 1.0]
[host]: So — {slow}what actually changed{/slow} this year?
```

```bash
tts-dialogue episode.txt -o episode.mp3 --captions episode.srt
```

## Install

The core package has **no Python dependencies** — it needs only the
`ffmpeg` binary on your PATH. TTS engines are optional extras:

```bash
pip install ttsdialogue            # core (parsing, pipeline, CLI)
pip install 'ttsdialogue[xtts]'    # + Coqui XTTS-v2 (built-in voices + cloning)
pip install 'ttsdialogue[f5]'      # + F5-TTS (zero-shot cloning) + faster-whisper
```

ffmpeg: `sudo apt install ffmpeg` (Debian/Ubuntu) or `brew install ffmpeg` (macOS).

### Chatterbox (isolated venv)

The engine runs Chatterbox v3: Resemble's Brazilian-Portuguese finetune
(`pt-br`) and the 23-language base model (`base-v3`). Both need the v3
inference code from Resemble's demo Space, which the worker downloads at a
pinned revision into the Hugging Face hub cache and imports from there. The `chatterbox-tts`
wheel on PyPI is a different codebase and cannot load these checkpoints, so do
not install it. The Space's exact stack is pinned in
`chatterbox-v3-requirements.txt` (Python 3.11). Install it in a **separate
venv** and point ttsdialogue at that interpreter:

```bash
uv python install 3.11
uv venv .venv-chatterbox --python 3.11
uv pip install --python .venv-chatterbox/bin/python \
    --extra-index-url https://download.pytorch.org/whl/cpu \
    --index-strategy unsafe-best-match -r chatterbox-v3-requirements.txt
# optional: fetch the weights and the v3 code and check the watermarker
.venv-chatterbox/bin/python src/ttsdialogue/chatterbox_worker.py cpu --model pt-br --load-only

tts-dialogue episode.txt -e chatterbox -l pt -v "host=refs/host.wav" \
    --chatterbox-python .venv-chatterbox/bin/python   # or $TTSDIALOGUE_CHATTERBOX_PYTHON
```

On a CUDA host, use the PyTorch `cu128` index instead of the CPU one. The
worker downloads into the Hugging Face hub cache (under `HF_HOME`, by default
`~/.cache/huggingface`), links each model's checkpoint files into
`~/.cache/ttsdialogue/chatterbox/<model>` (copies them where links fail), and
passes `HF_TOKEN` to Hugging Face when it is set. `--chatterbox-model auto` (the
default) picks `pt-br` for `--language pt` and `base-v3` otherwise. The Perth
watermark stays on, and a missing watermarker is an error unless
`--chatterbox-allow-dummy-watermark` is given.

The engine drives a persistent worker subprocess over stdin/stdout, so the
model loads once per run regardless of turn count.

## Engines

| Engine       | Voices                              | Languages | Notes |
|--------------|-------------------------------------|-----------|-------|
| `xtts`       | 50+ built-in speakers **or** cloning from a reference file | 17 | default; auto-assigns voices to unmapped speakers |
| `f5`         | clone-only (reference per speaker)  | checkpoint-dependent | custom checkpoints via `--f5-ckpt` (e.g. community pt-br models) |
| `chatterbox` | clone-only                          | 23 (incl. pt) | isolated venv, see above |

A voice is either a built-in speaker name (`host=Andrew Chipper`) or a path
to reference audio for cloning (`host=refs/host.wav`). Clone-only engines
require a reference for every speaker. For F5, a `<ref>.wav.txt` sidecar
supplies the reference transcript; otherwise it is transcribed automatically
with a small CPU whisper model.

## The script DSL

Run `tts-dialogue --dsl-help` for the full reference.

```
[host]: One turn per [tag] line.  Colon optional; long turns
        continue on following lines until a blank line or new tag.
# comments are ignored
[pause: 1.5]                       standalone pause between turns

[host|excited]: Turn-level style!
[guest]: Inline {slow}slow span{/slow} — spans nest and compose.
[guest]: (laugh) Non-verbal sounds. (sigh) Inline pause (pause:0.6) too.
```

Built-in styles: `excited happy sad angry calm whisper fast slow loud quiet
phone radio echo` — each maps to real mechanisms (native engine speed,
time-preserving pitch shift, gain, ffmpeg filter chains, punctuation hints).
Custom styles merge over built-ins via `--styles styles.json`.

Non-verbal sounds resolve in order: a file from `--sfx-dir` (variants like
`laugh_1.wav`, `laugh_2.wav` rotate per occurrence) → voiced onomatopoeia in
the same speaker's voice → procedural noise (`breath`). Policy via
`--nonverbal auto|sfx|voice|off`.

For convincing emotion, map **style-variant voices** — a reference recording
per emotion — and the engine clones the tone itself:

```bash
tts-dialogue ep.txt -e f5 \
  -v "host=refs/host_neutral.wav" \
  -v "host.excited=refs/host_excited.wav"
```

## Transcript input

A JSON file with `{"segments": [{"speaker": ..., "text": ...}, ...]}`
(whisper-style, diarized or not) renders directly; consecutive segments from
the same speaker are merged into turns:

```bash
tts-dialogue interview.json -v "speaker_a=refs/ana.wav" -v "speaker_b=refs/luis.wav" -e f5
```

## Library API

The CLI is a thin wrapper; everything is available programmatically. The
library never prints or exits — it raises typed exceptions and logs under
the `ttsdialogue` logger namespace.

```python
from ttsdialogue import RenderOptions, render

result = render(
    "episode.txt",
    "episode.mp3",
    RenderOptions(
        engine="xtts",
        voices={"host": "Andrew Chipper", "guest": "Claribel Dervla"},
        cache_dir="cache",          # resume-friendly piece cache
        seed=42,                    # reproducible runs
    ),
    captions="episode.srt",
    on_progress=lambda ev: print(f"{ev.index + 1}/{ev.total} {ev.speaker}"),
)
print(result.duration, result.stats, len(result.timeline))
```

Parse without rendering, or bring your own engine:

```python
from ttsdialogue import parse_dialogue, register_engine, Engine

parsed = parse_dialogue(open("episode.txt").read())
print(parsed.speakers, parsed.warnings)

class MyEngine(Engine):
    name = "mine"
    ...

register_engine("mine", lambda device="auto", **_: MyEngine(device))
```

Exceptions: `OptionsError`, `ScriptError`, `StrictWarningsError`,
`VoiceError`, `DependencyError`, `EngineError`, `SynthesisError`,
`AudioError` — all subclasses of `TTSDialogueError`.

## Caching & reproducibility

`--cache-dir` keys every synthesized piece by engine, voice (including the
reference file's size/mtime), language, speed, fx fingerprint, and text —
re-running after an edit only synthesizes changed parts, and interrupted
runs resume. Cache writes are atomic, so a killed run or two concurrent
renders sharing a cache directory cannot corrupt entries. `--seed` derives
an order-independent per-part seed, so editing one line doesn't change the
delivery of the others.

## CLI overview

```
tts-dialogue SCRIPT [-o OUT] [-e xtts|f5|chatterbox] [-v TAG=VOICE]...
    [-l LANG] [-d auto|cuda|cpu] [--speed X] [--styles FILE]
    [--sfx-dir DIR] [--nonverbal auto|sfx|voice|off]
    [--gap S] [--same-gap S] [--micro-gap S] [--sound-gap S]
    [--captions FILE.srt|.vtt] [--seed N] [--retries N] [--cache-dir DIR]
    [--pronounce FILE.json] [--strict] [--dry-run] [-q | --debug]
    [--chatterbox-python PY] [--chatterbox-model auto|pt-br|base-v3]
    [--chatterbox-allow-dummy-watermark]

tts-dialogue --dsl-help | --list-styles | --list-speakers | --version
tts-dialogue --preview-styles VOICE.wav OUTDIR    # audition styles, no model load
```

`tts-dialogue --help` lists every flag. Exit codes: `0` success, `1` runtime
failure, `2` usage/configuration error, `130` interrupted.

## Development

```bash
git clone https://github.com/pedroanisio/ttsdialogue && cd ttsdialogue
pip install -e '.[dev]'
ruff check . && ruff format --check .
mypy
pytest                     # no GPU or TTS models needed (fake engine + ffmpeg)
```

The test suite exercises the full pipeline with a deterministic fake engine;
only ffmpeg is required. Heavy engines are integration-tested manually.

## License

MIT
