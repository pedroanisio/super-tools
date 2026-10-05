# video-analyze

Evidence-based analysis of a video's creative construction and technical
execution: a timestamped shot (and, with the model stage, scene) breakdown,
annotated representative frames, measurements, rubric scores, and findings that
each carry their evidence, basis and confidence.

```sh
video-analyze film.mp4                                   # local stage, plus the model stage if the key is set
video-analyze film.mp4 --screenplay film.scene.xml       # also compare against a screenplay/storyboard
video-analyze film.mp4 --llm off -o review/              # local only, nothing leaves the machine
video-analyze film.mp4 --dry-run-llm --max-frames 24     # what would be sent, and the cost ceiling
```

Setup (once): `uv venv tools/video-analyze/.venv && VIRTUAL_ENV=tools/video-analyze/.venv uv pip install -r tools/video-analyze/requirements.txt`.
Needs `ffmpeg` and `ffprobe` on PATH; `tesseract` for on-screen text.

## Two stages

**Local** — always runs, no key, no network (apart from faster-whisper
downloading its model on first use).

| What | How | Coverage |
| --- | --- | --- |
| Container, codecs, bitrate, stream offset, platform fit | ffprobe | whole file |
| Cuts, shots, pacing, black/frozen intervals, gradual transitions | ffmpeg scene score | every frame, 320 px |
| Brightness, contrast, saturation, palette | numpy on decoded frames | 2 fps, 160 px |
| Blockiness, blur | ffmpeg `blockdetect`, `blurdetect` | 1 fps, native size |
| Loudness, true peak, range, silences | ffmpeg `ebur128`, `astats`, `silencedetect` | whole audio |
| Onsets, pitch spread, speech level over the bed | numpy on 16 kHz mono | whole audio |
| Transcript, pace, pauses, recognition confidence | faster-whisper, or `--transcript` | whole audio |
| On-screen text size, safe area, contrast, reading load | tesseract on stills | sampled stills |
| Screenplay wording found in speech / on screen | word-pair matching | text only |

**Model** — optional. Claude accepts text and still images (JPEG, PNG, GIF,
WebP), not audio or video, so it cannot watch or listen. It is sent downscaled
stills, the transcript, the measurements and the screenplay text, and returns
the scene breakdown, per-dimension findings and scores, references, retention
hypotheses, the screenplay comparison and the closing lists. Its prompt tells
it what it cannot perceive and requires a basis and confidence on each finding.

Before anything is sent, the model is looked up through the Models API
(`client.models.retrieve`) for image input, structured outputs, adaptive
thinking, the chosen effort level and its context size; a model without image
input gets text only. Limits applied on our side: stills are re-encoded to
JPEG at `--frame-max-edge` (default 1024 px, well under the 2000 px cap that
applies above 20 images per request), at most 20 stills per request, 10 MB per
image.

## What leaves the machine

Only when the model stage runs, and only to the Anthropic API:

- JPEG stills of sampled frames, at most `--max-frames` (default 40);
- the transcript text (`--no-send-transcript` to withhold it);
- the measurements as JSON (numbers, OCR text, shot table);
- the screenplay text, if `--screenplay` was given.

Never sent: the video file, its audio, file paths. `transmission.json` lists
every still (timestamp, size, SHA-256) and the character counts of each text.
`--no-send-frames` gives a text-only analysis; `--llm off` sends nothing.

## API key, cost, cache

- The key is read from `ANTROPIC_API_KEY` (that spelling is deliberate;
  `--api-key-env NAME` changes it). It is passed to the SDK client and nowhere
  else: not logged, not written to reports, the cache or the manifest.
- `--max-usd` (default 2.00) is a hard ceiling per run. Before each request the
  worst case is estimated (images at ⌈w/28⌉×⌈h/28⌉ tokens, text at 3 characters
  per token, the full output cap); a request that could cross the limit is not
  sent and the report says where the stage stopped. Actual spend is taken from
  each response's `usage` and written to `usage.json`.
- Prices are a table in `va/llm.py` dated 2026-09-25. For a model not in it,
  pass `--price-in` and `--price-out`; without prices the stage refuses to run.
- Responses are cached under `var/cache/video-analyze/llm/`, keyed by model,
  effort, prompt, schema and the SHA-256 of every still. A repeated run costs
  nothing. `--no-cache` bypasses it; `st-clean cache` wipes it.
- Rate limits and server errors are retried by the SDK (`--retries`, default 4).
- Server-side refusal fallback is requested by default (`--no-fallback` to turn
  it off); if the API rejects the parameter the request is retried without it.

## Reading the report

`report.md` is also rendered to `report.pdf` (A4, images embedded) through WeasyPrint;
`--no-pdf` skips it, and it is skipped with a warning if WeasyPrint is not installed.

- **What was inspected** separates full coverage, sampling and what could not
  be assessed. The stills are a small share of the frames; text or defects that
  appear only between them are missed.
- **Local score** covers measurable criteria only and is produced by fixed
  rules (5, minus 1 per major and 0.5 per minor finding). Creative dimensions
  have no local score.
- **Model score** uses the rubric at the end of the report; 0 means the
  material could not support a score.
- **Basis** on each finding: measurement, transcript, sampled stills,
  screenplay, or inference.
- **Drop-off hypotheses** are not retention data.

Known limits: OCR misses stylised or light-on-busy text; gradual transitions
are flagged but do not split shots; pitch statistics include music when there
is no transcript; blockiness and blur values are relative, not absolute.
