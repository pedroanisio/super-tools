# Changelog

## 0.2.0 — 2026-07-14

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

## 0.1.0 — 2026-07-14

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
