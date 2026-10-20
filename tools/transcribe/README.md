# transcribe

Part of [super-tools](../../README.md).

Local audio/video → text/SRT/VTT/JSON via **faster-whisper** (no API key, offline).

<!-- readme-example: skip: needs talk.mp3 and a speech-recognition model -->
```sh
transcribe talk.mp3                       # -> talk.<id>.txt + talk.<id>.srt
transcribe talk.mp3 -f txt,srt,vtt,json   # pick formats
transcribe talk.mp3 --diarize             # tag Speaker A/B/... turns
transcribe clips/ -m small -l pt -o out/  # batch a dir, model+lang, output dir
transcribe talk.mp3 -d cuda -c float16    # GPU
```

Outputs are stamped with a time-ordered session id so reruns never overwrite.
Default device is **auto** (CUDA if available, else CPU) at int8.

**Diarization** (`--diarize`) clusters segments into stable speaker labels. The
neural **resemblyzer** backend is used if installed (`pip install resemblyzer`);
otherwise a numpy/scipy MFCC+pitch backend. For GPU, also
`pip install nvidia-cublas-cu12 nvidia-cudnn-cu12` — the launcher puts them on
`LD_LIBRARY_PATH` automatically.

## Exit status

`0` when all files succeed; `1` when a dependency is missing; `2` for a usage
error (bad option, missing argument, invalid value); `3` when no input files
are found or one or more files fail; `130` when interrupted.
