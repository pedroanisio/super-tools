# karaoke-subs

Word-level **karaoke ASS** subtitles from audio via faster-whisper — each word
fills with the highlight color as it's spoken (`\kf`).

```sh
karaoke-subs talk.mp3                      # -> talk.karaoke.ass (+ talk.words.json cache)
karaoke-subs talk.mp3 -m small -l en
karaoke-subs talk.mp3 --highlight-color '&H0000A5FF'
make-video talk.mp3 --ass talk.karaoke.ass # render it
```

Word timings are cached to `<audio>.words.json`, so restyling skips
re-transcription (`--no-cache` to force). Default device **auto** (CUDA if
present, else CPU). For GPU add `nvidia-cublas-cu12 nvidia-cudnn-cu12`.
