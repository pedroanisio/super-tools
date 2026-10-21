# tts-dialogue

Part of [super-tools](../../README.md).

Render a written dialogue into a **produced, multi-voice audio program** — one
voice per speaker, expressive delivery, conversational pacing, non-verbal sounds,
aligned captions, and a mastered, loudness-normalized mixdown.

<!-- readme-example: skip: needs episode.txt and a TTS engine -->
```sh
tts-dialogue episode.txt                                   # -> episode.mp3
tts-dialogue episode.txt -o show.mp3 --captions show.srt   # + subtitles
tts-dialogue episode.txt -v "host=Andrew Chipper" -v "guest=Daisy Studious"
tts-dialogue episode.txt --loudness r128                   # broadcast: -23 LUFS
tts-dialogue transcript.json --sfx-dir refs/sfx            # diarized JSON in
tts-dialogue episode.txt --dsl-help                        # the DSL, in full
```

## The script is the interface

A script is speaker-tagged lines; the DSL layers delivery on top of them.

```text
[host]: Welcome to today's deep dive.
[guest|excited]: Thrilled to be here. (laugh) Let's get into it.
[pause: 1.0]
[host]: So — {slow}what actually changed{/slow} this year?
```

| Syntax | Means |
|---|---|
| `[tag]:` | the speaker — each tag maps to a voice with `-v tag=VOICE` |
| `\|style` | turn-level delivery (`excited`, `sad`, `angry`, `calm`, `whisper`, …) |
| `{style}…{/style}` | span-level delivery *inside* a line |
| `(laugh)` | a non-verbal sound (`laugh`, `chuckle`, `sigh`, `gasp`, `breath`, …) |
| `[pause: N]` | an explicit beat, in seconds |

`--list-styles` prints the delivery table; `--dsl-help` prints the grammar.

## What it does that a `for` loop over a TTS API does not

**Text is normalized before the engine sees it**, because the engines disagree
about how to read one. F5 and Chatterbox do no normalization at all; XTTS reads
`2026` as "two thousand and twenty-six". Numbers, dates, times, money, units,
phone numbers, fractions and Roman numerals are rewritten to a single canonical
spoken form, so one script reads identically on every engine.

**Pacing is modelled, not fixed.** A constant inter-turn silence is the single
most audible "this was rendered" tell. Gaps are drawn from a log-normal and
shaped by context: answers to questions land fast, a trailed-off line holds the
floor, a topic change gets a real beat. Seeded, so a re-run reproduces.

**Loudness is measured, not assumed.** The default target is −16 LUFS
(`streaming`), which suits spoken word on headphones. **That is not EBU R 128** —
the standard mandates −23.0 LUFS, and −16 is 7 LU louder than it permits. Use
`--loudness r128` for broadcast. Either way the delivered file is measured *after
encoding* and reported; missing the target is a warning, not a silence.

## Engines

| Engine | Voices | Languages | Notes |
|---|---|---|---|
| `xtts` | 50+ built-in speakers **or** cloning | 17 | the default; needs no reference audio |
| `f5` | clone-only (reference per speaker) | checkpoint-dependent | custom checkpoints via `--f5-ckpt` |
| `chatterbox` | clone-only | 23 (incl. pt) | runs in a **separate Python 3.11 venv** built from `chatterbox-v3-requirements.txt` (see `LIBRARY.md`), found via `--chatterbox-python` or `$TTSDIALOGUE_CHATTERBOX_PYTHON` (default `./.venv-chatterbox/bin/python`). `--chatterbox-model auto` uses Resemble's pt-BR finetune for `--language pt` and the v3 base model otherwise; the Perth watermark stays on (`--chatterbox-allow-dummy-watermark` is the explicit opt-out) |

A voice is either a built-in speaker name (`host=Andrew Chipper`) or a path to
reference audio to clone (`host=refs/host.wav`).

## Dependencies — the `deps.py` sidecar

The library core is **dependency-free** (stdlib + the `ffmpeg` binary). Engines
are opt-in, and none is installed by default: without one the tool parses, plans
and reports, but synthesizes nothing.

<!-- readme-example: skip: installs packages and multi-GB TTS models -->
```sh
tools/tts-dialogue/deps.py --check     # report only; exit 0 = ready
tools/tts-dialogue/deps.py             # ensure core (ffmpeg + the package)
tools/tts-dialogue/deps.py --xtts      # + the xtts engine (large, several GB)
tools/tts-dialogue/deps.py --all       # + faster-whisper for --qa gate/best
```

Idempotent: every step checks before it acts. **ffmpeg is resolved system-first** —
if the host has it, that one is used and nothing is downloaded. Only when it is
absent (and there is no sudo) is a static build vendored into `vendor/ffmpeg/`,
which the launcher puts on PATH. `tools/*/vendor/` is git-ignored, so none of it
reaches the repo.

`deps.py` also pins what `coqui-tts` needs but does not pull in — `transformers<5`
(v5 removed an API it still calls) and `torchcodec` (torch ≥2.9 moved audio IO
there). Both fail at import time with opaque errors; the pins are there so the
next person does not rediscover them. The same goes for `av<19`: faster-whisper
1.2.1 calls `av.open(metadata_errors=...)`, which PyAV 19 removed. `deps.py`
checks faster-whisper by decoding a short sample, not by importing it, so an
install that imports but cannot transcribe shows as `broken` and fails `--check`
(the default `auto` scorer would otherwise pick it up); `deps.py --qa` reinstalls
it with the cap.

## Caveat: `--internal-pauses`

Off by default — and **not** because the pauses land in the wrong places. They
land where the phonology says they should (commas, clause openers; never between
an article and its noun). It is that each fragment is synthesized as its *own
utterance*, so the engine gives every one of them utterance-final intonation: cut
a sentence in two and you get two falling contours where the speaker meant one.
No engine here can be told "pause, but keep the phrase open."

Worth turning on for long, list-like turns. Leave it off for tight dialogue.

## Layout

```text
main.py            the super-tools entry point (MANPAGE + a thin CLI skin)
deps.py            idempotent dependency check/installer
src/ttsdialogue/   the library — pip-installable, its own public API
tests/             the library's suite (pytest)
LIBRARY.md         the library's own README (pip usage, Python API, engines)
CHANGELOG.md       the library's release notes
chatterbox-v3-requirements.txt
                   the pinned stack for the isolated Chatterbox venv
vendor/ffmpeg/     vendored ffmpeg+ffprobe, when the host has none (git-ignored)
```

`src/ttsdialogue/` stays a real, installable package on purpose: it has a public
Python API and a life outside this repo. The tool is a **thin skin over its CLI**,
not a fork of it — so `pip install ttsdialogue` and `bin/tts-dialogue` run the
same code.

## Options and exit status

`tts-dialogue --help` shows the manpage (`st-man tts-dialogue`), which lists
every flag of the library CLI (`src/ttsdialogue/cli.py`). Exit status: `0` on
success, `1` on a runtime failure, `2` on a usage error (bad option, missing
argument, invalid value), `3` on `--strict` script warnings or failure to import
the ttsdialogue package, and `130` when interrupted.

## See also

`transcribe` — `to-mp3` — `make-video` — `karaoke-subs` — `st-man`
