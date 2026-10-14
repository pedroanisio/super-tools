# make-video

Part of [super-tools](../../README.md).

Render an MP4 from an audio track + subtitles with an audio-reactive background.

<!-- readme-example: skip: needs talk.mp3 and ffmpeg -->
```sh
make-video talk.mp3                          # uses talk.srt -> talk.mp4 (waveform bg)
make-video talk.mp3 subs.srt --visual bars   # spectrum/bars/waveform/solid
make-video talk.mp3 --ass words.karaoke.ass  # word-level ASS from karaoke-subs
make-video talk.mp3 --gpu                     # NVENC encode
```

Converts SRT to a styled ASS (per-line fade, optional karaoke), or takes a ready
ASS via `--ass`. Pure stdlib — needs **ffmpeg** built with libass; `--gpu` needs
an NVENC-capable NVIDIA GPU. Pairs with `karaoke-subs` (word-level ASS) and
`transcribe` (SRT).

## Inputs and outputs

- The SRT defaults to the audio path with its extension replaced by `.srt`, and
  the video to the same path with `.mp4` (`talk.mp3` gives `talk.srt` and
  `talk.mp4`).
- On the SRT path the converted subtitles are written next to the output video,
  with its extension replaced by `.ass` (`talk.mp4` gives `talk.ass`), and that
  file is left in place.
- With `--ass`, the SRT argument and `--font`, `--font-size`, `--fade-ms` and
  `--karaoke` are ignored; the ASS file's own styles apply.
- The video is 30 fps H.264 (`yuv420p`, `+faststart`) with AAC audio at
  192 kb/s, cut to the shorter of the audio and the video stream.
- The ffmpeg command line, progress and the `wrote: <path>` line go to stderr;
  nothing is printed on stdout.
- The launcher runs `tools/make-video/.venv/bin/python` when it exists, else
  `python3`.

## Options

| Flag | Default | Meaning |
|---|---|---|
| `AUDIO` | (required) | Audio file (mp3, m4a, wav, ...). |
| `SRT` | `<audio stem>.srt` | SRT subtitle file. |
| `--ass FILE` | none | Use this ASS file directly, skipping the SRT conversion. |
| `-o`, `--output OUT.mp4` | `<audio stem>.mp4` | Output video. |
| `--visual STYLE` | `waveform` | Background: `solid`, `waveform`, `spectrum` or `bars`. |
| `--bg-color C` | `0x101820` | Background color (dark navy). |
| `--width PX` / `--height PX` | `1280` / `720` | Frame size, also the ASS `PlayRes` on the SRT path. |
| `--font NAME` | `DejaVu Sans` | Subtitle font family (SRT path). |
| `--font-size N` | `42` | Subtitle font size (SRT path). |
| `--fade-ms MS` | `200` | Per-line fade in and out; `0` disables it (SRT path). |
| `--karaoke` | off | Approximate per-line karaoke fill over each cue's duration (SRT path). |
| `--gpu` | off | Encode with NVENC (`h264_nvenc`, preset `p5`). |
| `--crf N` | `20` | Quality, lower is better: x264 `-crf`, or NVENC `-cq` with `--gpu`. |
| `--preset P` | `medium` | x264 preset; ignored with `--gpu`. |

`make-video -h` or `--help` shows the manpage (`st-man make-video`).

## Exit status

`0` when the video was written; `1` when ffmpeg is not on `PATH` or the audio,
SRT or ASS file is missing; `2` on bad usage; otherwise ffmpeg's own exit code.
