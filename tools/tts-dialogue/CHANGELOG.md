# Changelog

## [Unreleased]

### Added
- **Chatterbox v3 and Resemble's Brazilian-Portuguese finetune.** `--chatterbox-model auto|pt-br|base-v3`
  (default `auto`: `pt-br` for `--language pt`, `base-v3` otherwise). `pt-br` loads
  `ResembleAI/Chatterbox-Multilingual-pt-br` (`t3_pt_br.safetensors`, `s3gen_v3.pt`, the 2454-token
  vocabulary); `base-v3` loads the base repo's v3 files (`t3_mtl23ls_v3.safetensors`, `s3gen_v3.pt`).
  Both run on the v3 inference code from Resemble's demo Space, fetched at a pinned revision, because the
  `chatterbox-tts` 0.1.x wheel is a different codebase. Every download is pinned to a commit
  (`chatterbox_models.py`), and the T3 checkpoint's header is checked against the model before it is loaded.
- `python chatterbox_worker.py cpu --model pt-br --load-only` loads everything, stamps a synthetic tone with the
  model's watermarker and prints a JSON report, synthesising no speech.

- `chatterbox-v3-requirements.txt`: the stack Resemble's Space runs the v3 code on (torch 2.8.0, transformers
  4.46.3, numpy 1.26.0, librosa 0.10.0, diffusers 0.29.0, ...), for a Python 3.11 venv. Load-only checked for both
  models on sr-lab-01 (`~/venv-chatterbox-v3`, CPU): real Perth watermarker, text vocabulary 2454. Generation
  has not been run on any stack yet.

### Changed
- **The Perth watermark stays ON.** The old worker replaced the real watermarker with the no-op
  `DummyWatermarker` at import time because `perth` swallows an ImportError and leaves
  `PerthImplicitWatermarker = None`. The worker now imports `perth` first, requires the real class, and stops
  with the underlying reason if it is missing. `--chatterbox-allow-dummy-watermark` (default off) is the
  explicit opt-out and logs a warning.
- The worker loads `chatterbox_models.py` by file path, so the isolated venv no longer needs the package's own
  dependencies. The `READY` line now carries a JSON load report.

### Fixed
- **The missing-Chatterbox-venv error now gives a remedy that works from any directory.** The default
  interpreter is `./.venv-chatterbox/bin/python` under the cwd, but the commands it printed were relative and
  `-r chatterbox-v3-requirements.txt` resolved only inside `tools/tts-dialogue`. They now name the venv the
  lookup uses and the tool's requirements file by absolute path.
- **`deps.py` no longer reports a faster-whisper that cannot transcribe as `ok`.** With PyAV 19, `import
  faster_whisper` succeeds but every decode fails (`av.open()` lost `metadata_errors`), and the default `auto`
  scorer picks ASR whenever faster-whisper is importable. The check now decodes a 0.1 s sample in the tool
  interpreter and reads the installed av version; an install that fails to decode, lacks av, or has av outside
  `>=11,<19` is reported as `broken` with the reason, fails `--check` whatever the scope, and is reinstalled by
  `deps.py --qa`.

## [0.3.0] - 2026-07-14

The version the package carries (`pyproject.toml`). Adopted into super-tools
as `tools/tts-dialogue`, with fixes found by reading the code against the
speech-synthesis literature.

### Added
- Text normalization reads telephone numbers digit by digit, and adds
  fractions, Roman numerals, abbreviation expansion (EXPN) and verbatim
  tokens, plus a context gate on years. A cueless `555-1234` still reads as a
  range.
- `--loudness streaming|r128`. The default stays −16 LUFS (`streaming`), which
  is not EBU R 128; `r128` is −23 LUFS. Delivered loudness is measured after
  encoding and reported.
- A spectral-noise style axis; `angry` now spends its budget there instead of
  on +3 dB of gain.
- `--internal-pauses` (off by default): within-turn prosodic breaks.

### Fixed
- The CLI help and the options docstring no longer call −16 LUFS "EBU R128".
- A failed loudness measurement no longer falls back to one-pass `loudnorm`
  (a frame-wise AGC); the programme ships un-normalized with a warning.
- A truncated fx-derived cache entry is detected instead of surviving every
  later render.

## [0.2.0] - 2026-07-14

Non-verbal sounds are now *shaped* rather than emitted flat. Grounded in the
laughter-synthesis literature (Mori 2019, Tits 2020, Xin 2023), which converges
on the same finding: a laughter **bout** is a run of "calls" with gradually
decreasing pitch and amplitude, closed by an audible **inhalation**. A flat,
constant-level "Ha ha ha!" that stops dead is the shape listeners in those
studies consistently rated robotic — and it is exactly what 0.1.0 produced.

### Added
- `audio.detect_segments()` — locates a sound's actual calls via `silencedetect`.
- `audio.shape_sound()` — trims engine padding and ramps pitch/gain across a
  sound's own segments (a staircase; a static ffmpeg graph cannot glide),
  preserving the inter-call gaps that carry the rhythm.
- `audio.make_inhale()` — the procedural in-breath that closes a bout.
- `sounds.SoundShape` / `sounds.sound_shape()` — the delivery contour for a
  voiced sound, declared per sound via the new optional `bout` key on
  `NONVERBAL` (`pitch_end`, `gain_end`, `inhale`).
- `styles.pitch_filters()` — the time-preserving pitch-shift chain, factored out
  of `build_fx_filter` and now shared with the shaper.
- `demo/laugh_lab.py` — an A/B bench that sweeps contours over one raw laugh.

### Changed
- **Voiced sounds sound different.** `laugh` and `chuckle` decay in pitch and
  level and end on an in-breath; `sigh`, `groan` and `yawn` decay without one.
  `gasp` (an inhalation), `hmm` and `cough` (closed-mouth) stay flat — there is
  no bout to decay across.
- **Engine padding is trimmed from every voiced sound.** Measured on XTTS-v2, a
  synthesized `"Ha ha ha ha!"` was 36% trailing silence, which 0.1.0 cached into
  every laugh and then added `sound_gap` on top of.
- Voiced sounds are synthesized *dry* (speed and timbral filters only); pitch and
  gain are applied by the shaper, which ramps them. Shaped pieces are cached like
  any other, keyed by the dry audio plus the shape fingerprint.

## [0.1.0] - 2026-07-14

First production release (from the v0 proof of concept).

### Added
- Packaging: `pyproject.toml`, PyPI-ready `ttsdialogue` distribution with
  per-engine extras (`[xtts]`, `[f5]`) and a `tts-dialogue` console script.
- Programmatic API: `render()`, `RenderOptions`, `RenderResult` (duration,
  stats, script warnings, caption timeline), `ProgressEvent` callback,
  `parse_dialogue()` / `parse_transcript()` / `load_script()`.
- Typed exception hierarchy (`TTSDialogueError` and subclasses); the library
  no longer prints to stderr or calls `sys.exit()` — diagnostics go through
  the `ttsdialogue` logging namespace.
- Engine registry (`register_engine`) for third-party backends; engines are
  context managers with `close()`.
- Atomic cache/piece writes (temp file + rename): interrupted or concurrent
  runs can no longer leave corrupt cache entries.
- Test suite (140+ tests) covering parser, styles math, voices/cache keys,
  audio helpers, engines, options, the full render pipeline (via a fake
  engine), and the CLI. CI: ruff + mypy (strict) + pytest on Python
  3.10–3.13.
- `--version`, `-q/--quiet`, `--debug`, `--chatterbox-python` CLI flags;
  `TTSDIALOGUE_CHATTERBOX_PYTHON` env var.

### Changed
- Chatterbox's isolated venv is resolved from `--chatterbox-python`, the env
  var, or `./.venv-chatterbox` — no longer relative to the package source.
- XTTS voice validation now recognizes any audio-suffixed path (`.mp3`,
  `.flac`, ...) as a cloning reference, not just `.wav`.
- Script warnings are collected per parse (no global state) and returned on
  `ParsedScript.warnings` / `RenderResult.warnings`.

### Unchanged
- The script DSL, transcript JSON input, voice mapping semantics, style
  composition rules, cache key format, and all v0 CLI flags.
