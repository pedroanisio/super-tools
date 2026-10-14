# karaoke-subs

Part of [super-tools](../../README.md).

Word-level **karaoke ASS** subtitles from audio via faster-whisper — each word
fills with the highlight color as it's spoken (`\kf`).

<!-- readme-example: skip: needs talk.mp3 and a speech-recognition model -->
```sh
karaoke-subs talk.mp3                      # -> talk.karaoke.ass (+ talk.words.json cache)
karaoke-subs talk.mp3 -m small -l en
karaoke-subs talk.mp3 --highlight-color '&H0000A5FF'
make-video talk.mp3 --ass talk.karaoke.ass # render it
```

Both files are written next to the audio, with its extension replaced:
`talk.mp3` gives `talk.karaoke.ass` and `talk.words.json`. Word timings are
cached there, so restyling skips re-transcription. When the cache exists it is
used as is, whatever `--model`, `--language`, `--device` or `--compute-type`
say; pass `--no-cache` to re-transcribe and overwrite it. Progress and the
`wrote: <path>` line go to stderr; nothing is printed on stdout.

Default device **auto** (CUDA if present, else CPU). For GPU add
`nvidia-cublas-cu12 nvidia-cudnn-cu12` to the tool-local `.venv`; the launcher
puts their libraries on `LD_LIBRARY_PATH`. The launcher runs
`tools/karaoke-subs/.venv/bin/python` when it exists, else `python3`.

## Options

| Flag | Default | Meaning |
|---|---|---|
| `AUDIO` | (required) | Input audio file. |
| `-o`, `--output OUT.ass` | `<audio stem>.karaoke.ass` | Output subtitle file. |
| `-m`, `--model NAME` | `small` | Whisper model: `tiny`, `base`, `small`, `medium`, `large-v3`. |
| `-l`, `--language CODE` | auto-detect | Language code. |
| `-d`, `--device DEV` | `auto` | `auto`, `cpu` or `cuda`. |
| `-c`, `--compute-type T` | `int8` | CTranslate2 compute type, e.g. `float16`. |
| `--font NAME` | `DejaVu Sans` | Subtitle font family. |
| `--font-size N` | `46` | Subtitle font size. |
| `--width N` / `--height N` | `1280` / `720` | ASS `PlayResX` / `PlayResY`. |
| `--base-color BGR` | `&H00FFFFFF` (white) | Unsung word color, ASS `&HAABBGGRR`. |
| `--highlight-color BGR` | `&H0000A5FF` (orange) | Sung-fill color. |
| `--max-chars N` | `42` | Reflow words into cues no wider than this many characters. |
| `--cache PATH` | `<audio stem>.words.json` | Word-timing JSON cache. |
| `--no-cache` | off | Ignore the cache and re-transcribe. |

`karaoke-subs -h` or `--help` shows the manpage (`st-man karaoke-subs`).

## Exit status

`0` when the ASS file was written; `1` when the audio file is not found or
`faster-whisper` cannot be imported; `2` on bad usage.
