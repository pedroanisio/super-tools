# video-rea

[Back to super-tools](../../README.md)

Reverse engineer any local video interval into a fully procedural scene:
measure what is on screen, author it again as a scene-render scene built only
from shapes, gradient paints, vector paths, fonts and keyframes, render that
scene, score the render against the source and export the result as a Motion
Composition Exchange document. One tool for every video; nothing in it is
written for a particular clip, and no pixel of the source enters the scene
unless the operator opts in with `--allow-raster`.

<!-- readme-example: skip: installs packages and needs a source video -->
```sh
python3.12 -m venv tools/video-rea/.venv
tools/video-rea/.venv/bin/python -m pip install -r tools/video-rea/requirements.txt
bin/video-rea orchestrate input.mp4 --start 39 --duration 15 --rights licensed -o out
bin/video-rea mcp          # the pipeline commands as Model Context Protocol tools
bin/st-man video-rea
```

## Pipeline

| Command | Reads | Writes |
| --- | --- | --- |
| `measure` | the video | `evidence.json` (contract `video-rea-evidence/1`), `contact-sheet.png` |
| `recreate` | `evidence.json`, the video | `recreate.scene.xml`, `recreate.mp4`, `recreation.json`, `recreate.mcx.json`, `assets/` |
| `verify` | `evidence.json`, a render, the video | `verify.json`, `compare.mp4`, `compare-sheet.png` |
| `mcx` | a finished directory | `recreate.mcx.json` with `verify.json`'s numbers as observations |
| `rev` | the video | all of the above plus `report.json`, in process |
| `orchestrate` | the video | all of the above plus `report.json` and `orchestration.json`, through the MCP server |

`measure` finds cuts, camera transforms, overlays, OCR text, flat shapes,
moving sprites, loudness, silence and (offline, optional) a transcript.

`recreate` authors the scene with the `sr_core` SDK and nothing in it is a
copy of the source: flat backgrounds and panels become shapes, measured
shapes keep their outline (rounded rectangles with their corner radius and an
inside stroke, ellipses, polygons as closed paths; a four-vertex polygon on
the box corners or one whose box changes size is a rectangle, since a path
cannot scale; a panel measured as textured, a photograph or a curtain that
one colour misses, takes the fit below on its own pixels at its largest key:
a gradient paint on the shape and traced layers in a group clipped to the
panel's box that moves and resizes with it, while study mode keeps it at its
flat median), a textured
background becomes a fitted linear gradient paint plus traced colour layers
(k-means posterization at reduced resolution, contours as path shapes,
softened by a blur effect of one and three-quarter trace cells because the source
is soft where the contours are hard; the local luminance detail the
posterized layers miss, a document's print or an object's edges, is traced
at full resolution from the frame's grey high-pass into translucent black
and white path layers, kept crisper than the layers and with opacities
fitted over the softened base; the plate under a translucent panel is recovered
from the panel's measured alpha and colour before the trace, so what shows
through the panel is traced once and the panel is painted over it; text and
tracked boxes are excluded from the fit), OCR
text becomes text assets in one font per text track (glyph-mask comparison
over every fontconfig family at several probed instants, numbers also tried
in tabular figures, the letter spacing fitted to the measured width within a
quarter em, with the measured colour corrected against the surround; the
five faces the glyph-mask comparison ranks closest are each seated on a
still of the asset rendered alone by scene-render, whose ink box differs
from the preview's by a pixel or two: the layer origin is taken from that
still and the letter spacing confirmed on a second still, kept under
`out/seat/` as `<track>-c<n>`, and the face whose still best reproduces the
source crop by SSIM, composited over the crop with its type inpainted away,
is the track's font; the engine's stems are then measured against the
source's on that still, and a stroke of the gap in the text colour, at most
two pixels, is tried on one or two further stills `<track>-w<n>` and kept
while the stroked still scores better, a rejected width halved for the
next trial, because the installed faces set a caption lighter than the
measured type; the seat is then moved to a neighbouring whole pixel when
the chosen still's composite reproduces the crop better there, in numpy
with no further render, because the measured ink box can take in a soft row
or column the glyphs' own edge lies inside; and at that seat the still's
ink is softened by each of four sigmas up to one and a quarter pixels, and
the sigma whose composite reproduces the crop best becomes a blur on the
track's layers, because video softens the edges of type and the engine inks
them crisp; `recreation.json` lists every candidate with its overlap and
still fidelity, names what decided and records the stroke kept with every
width tried, the nudge kept and the sigma kept with every fidelity
measured), moving
regions become vectorized
sprites (the cut-out is clustered into at most three colours and each colour
traced into an even-odd path shape, animated as a group with per-frame
position and scale keys), a measured dissolve or wipe inside a shot becomes a
second background sampled after the transition and faded in over it, the
fade keyed at every frame of the transition at the cumulative share of the
measured frame change, so a dissolve that happens in a tenth of its measured
window is keyed in that tenth (every
background segment is measured from its representative frame: the sampled
instant inside it that agrees best with the other sampled instants, since a
cut can land on a one-frame remnant of the previous shot, and never from a
measured inverted frame, since a flash is the picture inverted and is
authored over it), a measured run
of negative frames (a lighting flash reported as `inversions` on the shot)
becomes a full-frame white rectangle in difference blend over those frames,
last in the shot so it inverts everything the shot draws, camera
motion becomes keyframes on a group that holds only the background (panels,
shapes, sprites and text are measured in frame pixels and keep those
positions above it), and the
source audio becomes an audio track with caption cues. The project blends in
display-encoded values (`linearLight="false"`, gradients interpolated in
sRGB), because every alpha, colour and gradient median was fitted in that
space and scene-render's default linear-light blend lightens every
translucent edge. scene-render encodes
the scene; every shot is then scored against the source. A shot that misses
`--fidelity` stays procedural and its score and reason are recorded in
`recreation.json`; the report says `procedural: true` and `raster_assets: 0`.
Only `--allow-raster` restores cut-out sprite images, plate backgrounds and
the per-shot fallback to a still plate, a plate under the measured camera, or
clipped footage; the report then counts every raster asset and says
`procedural: false`. `recreation.json` also records the matched fonts and the
encode result.

`verify` is independent of `recreate`: ffmpeg SSIM and PSNR over the interval,
per-shot SSIM, cut pairing (a lighting flash whose view returns within 0.2 s
is not a cut in either file), ebur128 loudness of both files, a side-by-side
`compare.mp4` and a `compare-sheet.png`.

`rev` runs measure, recreate, verify and the MCX export in process and writes
`report.json`.

`orchestrate` runs the same four steps through the tool's own MCP server with
a real stdio client: it spawns `video-rea mcp` as a child process, initializes
a Model Context Protocol session, checks that the five tools are listed and
calls `measure_video`, `recreate_scene`, `verify_render` and
`export_mcx_document` in turn, exactly as an external MCP host would.
`orchestration.json` (`video-rea-orchestration/1`) records the server name,
version and protocol, the listed tools and every call's arguments, result and
timing, and is rewritten after each call so a failed run is still auditable.
A tool result that is not a JSON object with the keys the next step needs, a
server that lacks a tool, or a server that does not complete the handshake
(initialize and the tool listing) within `HANDSHAKE_SECONDS` is the typed
error `mcp_protocol`, and a failed run's record carries the error's code and
message under `error`; a typed error
returned by a tool is recorded and raised under its own code.

## Rights and study mode

`--rights own|licensed|third-party` is required. Third-party material is
handled in study mode, decided from the `rights` field in the evidence and not
from any per-video setting: the recreation emits no source pixels, audio or
text. Text and sprite findings become envelope shapes (a text track becomes
one rectangle per word, trimmed to the word's ink and painted at the ink's
share of it, so the envelopes carry the words' mean luminance and layout
without the words; a sprite track becomes one rectangle that follows its
keyed box in position and size, painted at the sprite's measured occupancy
so thin line art stays faint and a solid asset stays dense, with its edge
feathered by a blur of an eighth of the box's shorter side at every key,
scaled by the share of the sprite that is not its flat colour, so line art
and texture carry their mean without a rectangular outline the source does
not have while a flat solid keeps its real edge), no plate or
footage fallback is ever taken even with `--allow-raster`, no audio track or captions
are written, and the MCX document carries no source asset. Every background
is one flat shape, painted with whichever of the dominant colour and the mean
colour of its representative frame outside the measured elements, each tried
at a fixed grid of luminance factors, agrees better by the SSIM `verify`
scores with the frames sampled inside that background segment (SSIM compares
local luminances by ratio, so the best flat colour for a frame with dark and
bright regions is darker than its mean). The
evidence itself stays complete.

## MCX export

`recreate.mcx.json` is the scene as a Motion Composition Exchange 1.0.0
document, validated against the bundled
[mcx-1.0.0.schema.json](mcx-1.0.0.schema.json) and a semantic subset
(identifiers resolve, rationals are reduced, ranges fit their composition,
every root node is in a pass, shots select a take, observations point at a
hashed artifact). Rectangles, rounded rectangles (corner radius), ellipses
and path shapes map to MCX primitives with their path commands, fill rule,
stroke colour and stroke width; a node's scale, anchor and opacity map to
its transform and opacity; a gradient paint, which MCX cannot
express, becomes the mean stop colour on the node with the exact gradient
kept under the `videorea.paint.gradient` extension, and the effects a node
references, which MCX cannot express either, are kept under its
`videorea.node.effects` extension (a reference to an undeclared effect is
`invalid_mcx`). A document that fails
either check, references an unknown paint or carries path data outside
absolute `M L Q C Z` is never written and the command fails with the typed
error `invalid_mcx`. The document holds the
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
schema validation), jsonschema (MCX validation), the `mcp` SDK (the server
and the orchestrating client),
and optionally faster-whisper (offline transcription with
`--asr-model DIR`; no model is ever downloaded).

Outputs default to `generated/video-rea/<random-run-id>/`; `-o DIR` overrides
this. Directories use mode `700`, files `600`. Progress and errors go to
stderr; successful stdout is the command's JSON. Typed failures exit `1` with a
JSON error object. Exit `2` is reserved for usage errors: an unknown or missing
argument, or a `--start`, `--duration` or `--fidelity` outside the range its
option states.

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

<!-- readme-example: skip: needs the tool venv and a scene-render build; make -C tools/video-rea check is the gate -->
```sh
tools/video-rea/.venv/bin/python -m unittest discover -s tools/video-rea -v
SCENE_RENDER=/path/to/scene-render make -C tools/video-rea check
```

The `check` target runs `ruff`, `mypy` and `coverage` from the tool venv; the
scoped CI workflow runs the same target with `ffmpeg`, `tesseract` and the
DejaVu fonts installed and without a renderer. Coverage gates are 80% for
`measure`, `recreate`, `verify`, `mcx`, `mcp_server` and `orchestrate` and
60% for the CLI,
with branch instrumentation enabled.

Measurement tests synthesize numpy frames and encode them through ffmpeg,
then measure their known geometry and event timing. Recreation tests author a
synthetic motion-graphics clip (flat background, panel, two text cards in
DejaVu Sans Bold, a cut and a sine audio track), run the whole pipeline with
a stub engine that copies a fixed file in place of a render, and check the
plan, the procedural authoring (vectorized sprites, gradient backgrounds, the
raster opt-in), the study-mode rules, the CLI, the MCP tools, the MCX export
including its failure paths, and the orchestration: a real stdio MCP client
drives the server through the four tools and the recorded calls, server
errors and protocol defects are asserted. When `SCENE_RENDER` names a real
engine, one test renders the synthetic clip for real and asserts the recovered
font, weight, size and text positions.
