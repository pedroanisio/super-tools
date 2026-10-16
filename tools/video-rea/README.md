# video-rea

[Back to super-tools](../../README.md)

Measure a local video interval into evidence about its structure. V1b writes
`evidence.json` and `contact-sheet.png`; it runs on a CPU without a network,
GPU, API key, or scene renderer.

```sh
python3.12 -m venv tools/video-rea/.venv
tools/video-rea/.venv/bin/python -m pip install -r tools/video-rea/requirements.txt
bin/video-rea measure input.mp4 --start 0 --duration 15 --rights own
bin/st-man video-rea
```

System requirements: `ffmpeg` and `ffprobe`. Install system `tesseract` for OCR;
otherwise `stages.text` explicitly reports `skipped`. The launcher uses the
local venv, falling back to `python3.12`.

`--rights own|licensed|third-party` is required. Third-party measurements use
study mode: evidence remains complete, including OCR and the contact sheet,
but no source-derived scene assets or scene are exported. The contact sheet is
analysis evidence, not an authoring asset. V1b emits no scene for any rights mode.
The evidence records the rights and the asset policy for downstream consumers.

Outputs default to `generated/video-rea/<random-run-id>/`; `-o DIR` overrides
this. Output directories use mode `700`, files `600`. Progress/errors go to
stderr; successful stdout contains the evidence JSON. Invalid input and missing
required dependencies produce typed JSON errors and exit status `2` (argument
syntax errors use argparse's usage message and the same status).

## Evidence contract

[JSON Schema 1.0.0](evidence-1.0.0.schema.json) describes the
`video-rea-evidence/1` envelope. Every finding carries an ID, kind, interval-relative
time range, value, method, evidence frame timestamps and metrics, confidence,
and explicit limitations. Finding timestamps are frame index / FPS relative to the selected interval.
The project retains `pts_offset` (stream PTS minus frame / FPS) and
`source_start_frame`; shot score rows retain original `pts`. The top-level
`interval` records the requested source interval. Boxes are
`[x, y, width, height]` in original source pixels. Camera rotation is degrees;
transforms map the first frame of each shot into a sampled frame, with scale
about the image origin. Project FPS is an exact rational string.

All frame reads, including source-resolution geometry refinement, use ffmpeg
raw RGB output rather than OpenCV's codec support. Project evidence metrics
record `decoder: "ffmpeg"` and `decoded_frames` for the measured interval.

| Kind | Measurement | Limits |
| --- | --- | --- |
| project | ffprobe dimensions, rational FPS, media duration and audio streams | Container duration may include padding; requested interval is recorded separately. |
| shot | Every-frame ffmpeg scene score, plus frame-difference impulses corroborated by similarity displacement or falling correlation; cut metrics retain both signals | Flashes, rapid camera moves and lighting changes can resemble edits. An unobservable camera fit is not evidence of a hidden cut. |
| camera | Normalized-correlation similarity with four coupled parameters, feature-flow initialization, static and appearing graphics excluded; reference-anchored, correlation-weighted linear/eased key fit and residual | Re-referenced at every cut, sampled at 2 fps plus shot endpoints. Samples retain rotation; composition keyframes set it to zero when every measured rotation is below 0.05 degrees. Parallax and non-similarity motion violate the model. Unconverged frames have no invented transform. |
| overlay | Stable rectangular edges and temporal attenuation; motion-exposed plate pixels provide display-value robust least-squares colour/alpha, residual and sample count | If no plate is exposed, alpha uses a local texture-statistics estimate with an explicit identifiability limitation. Segmentation favors axis-aligned panels. |
| text | tesseract TSV at 2 fps in overlay boxes (whole-frame fallback); overlap tracks, numeric counters, box height and colour estimate | OCR and colour can be inaccurate; exact font and sub-sample text-change times are not recovered. |
| shape | Frame-rate connected regions and current-frame fills; source-resolution edge refinement, persistent boxes and piecewise size velocities cover appear, grow and shrink | Solid fills already present at shot start can be tracked. Overlapping regions and registration error can merge/misclassify tracks. |
| sprite | Camera-compensated residuals with reference-colour support rejected, overlay/text envelopes excluded, and same-stroke fragments merged; per-frame boxes, drift and first sustained size-plateau reveal interval (95% area fallback) | OCR envelopes are excluded before detection. Touching/occluded regions may merge; foreground colours already present in the reference palette can be missed; no sprite assets are extracted. |
| audio | First audio stream downmixed to 16 kHz mono, RMS/peak dBFS and 20 ms silence windows | RMS is not LUFS; silence means below -45 dBFS for >=100 ms. |

Transcription is optional and strictly offline. Install `faster-whisper` separately
and pass `--asr-model /path/to/existing/model-directory`. The model is opened
with `local_files_only=True`, CPU/int8. Without a local model the transcript
reports `skipped`; model failures report `failed`. No model is downloaded.

## Development checks

```sh
tools/video-rea/.venv/bin/python -m unittest discover -s tools/video-rea -v
make -C tools/video-rea check
```

The `check` target uses the repository's development tools `ruff`, `mypy` and
`coverage` installed in the tool venv. The scoped CI workflow runs the same
target. Coverage gates are 80% for measurements and 60% for the CLI, with branch
instrumentation enabled. Tests synthesize numpy frames and encode them through
ffmpeg with lossless FFV1, then measure their known geometry and event timing.
An AV1 regression uses libsvtav1 when available (another local AV1 encoder
otherwise), checks the decoded count against ffprobe and an exact-frame cut,
and exercises source-resolution refinement with OpenCV decoding forbidden.
It skips only when ffmpeg lists no AV1 encoder.
OCR protocol tests use a local fake tesseract; transcription tests use a local
fake model. Real recognition quality requires those optional system/model
resources and is separate from protocol verification.

V1b regressions include a reframed-photo cut, per-shot rotation handling, a zooming
plate beneath a translucent panel, shrinking bars, counter churn excluded from
sprites, and five revealing strokes that drift. These are synthetic checks;
the argon golden numbers are not verified by this suite.

No scene rendering, authoring, model refinement or acceptance-fixture fetching
is implemented in V1b. Those commands belong to V2–V4.
