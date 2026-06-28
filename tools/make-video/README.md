# make-video

Render an MP4 from an audio track + subtitles with an audio-reactive background.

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
