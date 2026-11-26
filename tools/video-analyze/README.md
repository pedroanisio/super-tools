# video-analyze

Part of [super-tools](../../README.md).

Evidence-based analysis of a video's creative construction and technical
execution: a timestamped shot (and, with the model stage, scene) breakdown,
annotated representative frames, measurements, rubric scores, and findings that
each carry their evidence, basis and confidence.

<!-- readme-example: skip: needs film.mp4, ffmpeg and an LLM API -->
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
| Frame timestamps, motion, pixel-grid alignment | ffprobe, OpenCV, numpy (opt-in: `--pts`, `--motion`, `--grid P`) | see below |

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

## Model output

The model's reply is untrusted. `va/synthesis.py` parses it into typed
dataclasses and checks it against what the request carried. It rejects
malformed JSON, JSON nested too deeply to decode, unknown or missing fields,
wrong types, and blank or control-character text. It also rejects:

- scenes that are out of order, overlapping, or past the end of the video;
- a missing, repeated or out-of-range (0 to 5) score;
- frame ids that are not frames of this video, notes on stills that were not
  sent, and timestamps past the end;
- a finding based on a transcript, stills or screenplay that was not sent;
- a screenplay comparison that does not match whether a screenplay was sent.

A refusal, a reply cut off at the token limit, or a reply without exactly one
text block is rejected too. A rejected reply is not cached and not reported.
The run's notes list its problems, and its cost stays in `usage.json`. Cache
entries go through the same checks, and one that fails is ignored and
requested again. There is one request per run and no retry.

The prompt also asks for economy and a fixed form:

- at most 12 scenes, each with up to 5 beats written as `mm:ss — what happens`;
- at most 5 findings per dimension, each with one sentence of evidence and a
  timestamp or frame id in `when`;
- at most 6 entries in each of strengths, weaknesses, reusable techniques and
  improvements;
- one frame note of under 25 words per still sent.

A reply that passes the checks above but departs from this form is kept as
returned. Nothing is dropped or shortened, because the departure does not make
the reply false, and its tokens are already paid for. The output size is
bounded by the request's token cap. Every departure is listed in
`llm.form_departures` in `analysis.json`. The notes, and so the report, say the
reply was kept, and the log has a warning. A beat whose leading timestamp is
invalid or outside its scene is still rejected.

## Optional checks: PTS, motion, pixel grid

Three checks that are **off by default**, so a plain run costs what it did
before. Each adds an "Optional checks" section to `report.md` and a `pts`,
`motion` or `grid` key to `analysis.json`. A check that cannot run says why in
both (for example `motion: skipped (opencv-python-headless not installed)`).

<!-- readme-example: skip: needs film.mp4 and ffmpeg -->
```sh
video-analyze film.mp4 --llm off --pts --motion                 # timing and motion
video-analyze film.mp4 --llm off --grid 4                       # pixel art on a 4 px logical grid
video-analyze film.mp4 --llm off --pts --motion --grid 3 --grid-samples 20
```

| Flag | What it measures | Cost | Needs |
| --- | --- | --- | --- |
| `--pts` | Per-frame timestamps: frame count, nominal and median interval, duplicate, decreasing and irregular timestamps, longest gaps | one ffprobe decode of the whole video | ffprobe |
| `--motion` | Global (camera) and residual (object) motion in % of frame width per second, active-area fraction | 12 short decodes + optical flow at 320 px (`--motion-pairs N`, `--motion-gap S`) | `opencv-python-headless` (optional) |
| `--grid P` | Pixel-grid alignment ratio for pixel art with logical pixel size P (min / median / max over `--grid-samples N` frames, default 12), plus the same at 2P | 12 single-frame decodes at native size | numpy |

Install the optional dependency with
`VIRTUAL_ENV=tools/video-analyze/.venv uv pip install -r tools/video-analyze/requirements-motion.txt`.
Without it everything else works and `--motion` is skipped with that message.

### PTS diagnostics (`--pts`)

Reads `pts_time` of every decoded frame (falling back to the best-effort and
packet times). An interval is **irregular** when it differs from the median by
more than 20 %; **variable frame timing** is reported when at least 5 % of the
intervals are irregular. A dropped frame shows as one interval of twice the
median; a repeated frame as a duplicate timestamp. A minor local finding is
raised when any defect is counted.

Segment or concat joins are **not defects**. This tool cannot recognise them
reliably: the x264 header that would identify a join is not exposed by ffprobe,
and no other signal that separates a join from a real drop was implemented. So the
only thing it does is separate events by one fact, whether the frame after the
event is a keyframe. Such events go to a separate **notes** list as
"timestamp irregularity at a keyframe", with confidence low and the sentence
saying how they were recognised (they land on a keyframe, nothing else checked);
they are not counted as defects and are never called joins. The consequence: a
real dropped frame that happens to sit on a keyframe is listed as a note, not a
defect.

Does not mean: that the picture is smooth or stutter-free (a repeated *image*
with a regular timestamp is not seen; `freezedetect` covers part of that), or
that audio and video are in sync.

### Motion (`--motion`)

On N evenly spaced frame pairs (default 12, 0.1 s apart so that content shown
"on twos" or with repeated frames still moves between the two), grey, scaled to
320 px wide, OpenCV Farneback dense flow. **Global** = the median flow vector
(camera or whole-scene translation); **residual** = flow minus global. Values
are percent of frame width per second. **Active area** = share of pixels whose
residual exceeds 3 % of width per second (about 1 px between the two frames at
320 px); the residual speed inside it is reported as well. Min / median / max
over the pairs.

Accuracy, from the synthetic tests in `test_checks.py`: a textured pan of
18.75 % per second is recovered within 15 %; a textured object over a still
background is recovered within 30 % and leaves global motion near 0. Limits:
Farneback needs texture, so the inside of a flat-coloured shape has no flow and
only its edges are measured (under-counted); motion of more than a few percent
of the width per gap is under-estimated; zoom, rotation and parallax appear as
residual; the pairs are a sample, not every frame; compression noise sets a floor
of a few hundredths of a percent per second. Not a quality score: low motion is
neither good nor bad. A numpy-only fallback (block matching) was not added: it
would be a second, less accurate implementation of the same number, and a
skipped check that says so is more honest.

### Pixel-grid alignment ratio (`--grid P`)

For pixel art drawn on a P x P screen-pixel grid and upscaled by nearest
neighbour, intensity changes occur only between logical pixels, i.e. across the
columns and rows at multiples of P. On the grey frame at native size:

    ratio = mean |gradient| across multiples of P  /  mean |gradient| elsewhere

(horizontal and vertical pooled; grid origin = top-left pixel). Smooth footage
gives about 1; lossless on-grid art gives a very large value (capped at 999
when nothing is off-grid); H.264 noise pulls real films down to low single
digits. The report gives P, min / median / max over the sampled frames, and the
ratio at 2P for comparison.

Does not mean: it does **not** detect codec blocking (macroblock edges sit on a
regular grid too and raise the ratio at P = 8 or 16); a high ratio at P shows
edges cluster on that grid, not that P is the true logical pixel (on lossless
4 px art, P = 8 still reads about 7); and a low ratio can come from a crop,
scale or sub-pixel animation, not only from a flaw.

### Measured on

Run on the render VM style1 (not locally), 1080x1920, 30 fps H.264, with the
three checks called directly (default settings: 12 motion pairs 0.1 s apart,
12 grid frames, 20 % PTS tolerance):

| Film | PTS | Motion (median, min-max) | Grid ratio |
| --- | --- | --- | --- |
| F-35 pixel-art film, `FINAL.mp4`, 145.6 s, 4,368 frames | 0 duplicate, 0 decreasing, 0 irregular intervals; median 0.033333 s; constant frame rate; no notes | global 0.0 % of width/s (0.0-0.0); residual 0.036 (0.02-0.171); active area 0.0 % (0.0-0.7 %) | P=4: 2.239 (2.028-3.483); 2P=8: 1.877 (1.439-3.364) |
| Brazil 2026 results film, `FINAL-E.mp4`, 89.1 s, 2,672 frames | 0 / 0 / 0; median 0.033333 s; constant; no notes | global 0.0 (0.0-0.0); residual 0.001 (0.001-2.48); active area 0.0 % (0.0-6.3 %) | P=3: 1.022 (0.918-1.113); 2P=6: 0.966 (0.905-1.066) |

Reading: both films have clean, constant timing. Both are nearly static in the
sampled pairs, with a few pairs containing a moving element (the 6.3 % active
area and 2.48 residual maximum in the Brazil film). The F-35 film is
grid-aligned at P=4 (ratio about 2.2 after H.264, about 1.9 at 2P); the Brazil
film is not (about 1). The F-35 2P median of 1.877 agrees with an independent
check of about 1.86 at P=8 (a sanity check, not a target); the Brazil P=3
median of 1.02 is close to the independent value of about 1.07 and shows no
grid. Sampling differs, so exact agreement is not expected.

## Comparing several videos: `channel-study`

`channel-study` reads 2 to 12 finished run directories (usually one channel's
videos) and writes one consolidated report: `study.pdf`, `study.html`,
`study.md` and `study.json`.

<!-- readme-example: skip: needs finished video-analyze runs and an LLM API -->
```sh
video-analyze a.mp4 -o runs/a && video-analyze b.mp4 -o runs/b && video-analyze c.mp4 -o runs/c
channel-study runs/a runs/b runs/c --title "Quanta Magazine" -o study/
channel-study runs/* --llm off           # measurements only, nothing leaves the machine
```

- **Local part** (always runs): a side-by-side table of the measurements, each
  labelled *consistent* (coefficient of variation ≤ 0.15), *moderate* (≤ 0.35)
  or *varies*. Loudness is judged by its spread in LU instead: ≤ 1.5 or ≤ 4.
  The local part also shows hues that cover at least 10% of every video,
  cuts-per-30 s and words-per-minute sparklines, and one page per video. Each
  video page has stills, palette, opening words and that run's own model
  analysis, if it had one.
- **Model part** (when the key is set): one request with 8 stills per video
  (768 px), each video's measurements, the start and end of its transcript and
  its per-video analysis. `va.study_synthesis.parse_study` validates the reply.
  It must cite only known videos (`V1`…) and stills that were actually sent
  (`V2/F013`). Each recurring technique must cite at least two videos.
  `per_video` must have exactly one entry per video, in order, and list
  lengths are capped. A failing reply gets `--corrections` correction turns.
  If it still fails, it is discarded and the reason goes into the report.
  `transmission.json` records what was sent.
- The runs must be distinct (by input SHA-256) and come from `video-analyze`.
  Runs made with `--llm off` work; their pages just lack the per-video
  model analysis.

Exit status: 0 report written; 1 report could not be written; 2 usage error
(bad option, invalid value, fewer than 2 or more than 12 run directories);
3 `--llm on` with an unusable key or model; 4 a run directory is missing, is
not a `video-analyze` run, or repeats another's video.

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

Known limits: the optional checks above have their own limits; OCR misses stylised or light-on-busy text; gradual transitions
are flagged but do not split shots; pitch statistics include music when there
is no transcript; blockiness and blur values are relative, not absolute.

## Exit status

0 report written; 1 video could not be read or measured; 2 usage error (bad option, missing argument, invalid value); 3 missing ffmpeg/ffprobe or unusable model-stage key/model.
