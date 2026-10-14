# to-mp3

Part of [super-tools](../../README.md).

Convert audio/video files (or whole directories) to MP3 via ffmpeg.

<!-- readme-example: skip: needs talk.m4a and ffmpeg -->
```sh
to-mp3 talk.m4a                      # -> talk.mp3 (beside source)
to-mp3 clips/ -r -o out/ -b 320k     # recurse, collect 320k MP3s into out/
to-mp3 a.wav b.flac -f               # overwrite existing
```

Pure stdlib — needs only **ffmpeg** on PATH. Drops video streams, encodes with
libmp3lame. Existing MP3s are skipped unless `-f`.
