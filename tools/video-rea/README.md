# video-rea

[Back to super-tools](../../README.md)

Reverse engineer any local video interval into a procedural scene: measure
what is on screen, author it again as a scene-render scene, render that scene,
score the render against the source and export the result as a Motion
Composition Exchange document. One tool for every video; nothing in it is
written for a particular clip.

```sh
python3.12 -m venv tools/video-rea/.venv
tools/video-rea/.venv/bin/python -m pip install -r tools/video-rea/requirements.txt
bin/video-rea rev input.mp4 --start 39 --duration 15 --rights licensed -o out
bin/video-rea mcp          # the same commands as Model Context Protocol tools
bin/st-man video-rea
```

## Pipeline

| Command | Reads | Writes |
| --- | --- | --- |
| `measure` | the video | `evidence.json` (contract `video-rea-evidence/1`), `contact-sheet.png` |
| `recreate` | `evidence.json`, the video | `recreate.scene.xml`, `recreate.mp4`, `recreation.json`, `recreate.mcx.json`, `assets/` |
| `verify` | `evidence.json`, a render, the video | `verify.json`, `compare.mp4`, `compare-sheet.png` |
| `mcx` | a finished directory | `recreate.mcx.json` with `verify.json`'s numbers as observations |
| `rev` | the video | all of the above plus `report.json` |

`measure` finds cuts, camera transforms, overlays, OCR text, flat shapes,
moving sprites, loudness, silence and (offline, optional) a transcript.

`recreate` authors the scene with the `sr_core` SDK: flat backgrounds and
panels become shapes, OCR text becomes text assets in the best matching
installed font (glyph-mask comparison over every fontconfig family, with the
measured colour corrected against the surround), moving regions become
cut-out sprite images with per-frame position keys, camera motion becomes
group keyframes, and the source audio becomes an audio track with caption
cues. scene-render encodes the scene; every shot is then scored against the
source and, when a native shot misses `--fidelity`, that shot alone falls back
to a still plate, a plate under the measured camera, or clipped footage,
whichever first reaches the target. `recreation.json` records every decision,
the matched fonts and the encode result.

`verify` is independent of `recreate`: ffmpeg SSIM and PSNR over the interval,
per-shot SSIM, cut pairing, ebur128 loudness of both files, a side-by-side
`compare.mp4` and a `compare-sheet.png`.

`rev` runs measure, recreate, verify and the MCX export and writes `report.json`.

## Rights and study mode

`--rights own|licensed|third-party` is required. Third-party material is
handled in study mode, decided from the `rights` field in the evidence and not
from any per-video setting: the recreation emits no source pixels, audio or
text. Text and sprite findings become envelope shapes, no plate or footage
fallback is ever taken, no audio track or captions are written, and the MCX
document carries no source asset. The evidence itself stays complete.

## MCX export

`recreate.mcx.json` is the scene as a Motion Composition Exchange 1.0.0
document, validated against the bundled
[mcx-1.0.0.schema.json](mcx-1.0.0.schema.json) and a semantic subset
(identifiers resolve, rationals are reduced, ranges fit their composition,
every root node is in a pass, shots select a take, observations point at a
hashed artifact). A document that fails either check is never written and the
command fails with the typed error `invalid_mcx`. The document holds the
composition (nodes, text styles, vector tracks, audio clips), the measured
shots as editorial shots with one take each, the verification numbers as
observations on the hashed render, the delivery record and the production
record with tool versions. The executable form of the scene remains
`recreate.scene.xml`; MCX is its exchange form and no renderer consumes it.

## Open-source components

ffmpeg and ffprobe (decoding, scene scores, SSIM, PSNR, ebur128, encoding),
tesseract (OCR), fontconfig and the installed fonts (font matching), OpenCV
(camera fit, segmentation, grabCut cut-outs), Pillow (glyph rendering),
numpy, scene-render (the renderer), the `sr_core` SDK (scene authoring and
schema validation), jsonschema (MCX validation), the `mcp` SDK (the server),
and optionally faster-whisper (offline transcription with
`--asr-model DIR`; no model is ever downloaded).

Outputs default to `generated/video-rea/<random-run-id>/`; `-o DIR` overrides
this. Directories use mode `700`, files `600`. Progress and errors go to
stderr; successful stdout is the command's JSON. Typed failures exit `2` with a
JSON error object.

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
SCENE_RENDER=/path/to/scene-render make -C tools/video-rea check
```

The `check` target runs `ruff`, `mypy` and `coverage` from the tool venv; the
scoped CI workflow runs the same target with `ffmpeg`, `tesseract` and the
DejaVu fonts installed and without a renderer. Coverage gates are 80% for
`measure`, `recreate`, `verify`, `mcx` and `mcp_server` and 60% for the CLI,
with branch instrumentation enabled.

Measurement tests synthesize numpy frames and encode them through ffmpeg,
then measure their known geometry and event timing. Recreation tests author a
synthetic motion-graphics clip (flat background, panel, two text cards in
DejaVu Sans Bold, a cut and a sine audio track), run the whole pipeline with
a stub engine that copies a fixed file in place of a render, and check the
plan, the fallback decisions, the study-mode rules, the CLI, the MCP tools and
the MCX export including its failure paths. When `SCENE_RENDER` names a real
engine, one test renders the synthetic clip for real and asserts the recovered
font, weight, size and text positions.
