"""Author a fully procedural scene-render document from video-rea evidence.

Every measured element becomes a native construct: solid backgrounds and
measured panels become <shape> rectangles, textured backgrounds become a fitted
gradient paint plus the residual cells that the gradient misses, OCR tracks
become <text> assets set in the best-matching installed open font, moving
regions become vectorized sprites (traced colour layers as <shape path>
elements) animated along their measured boxes, and camera motion becomes group
keyframes. The render is then compared shot by shot against the source and
every miss of the fidelity target is recorded; the recreation never contains a
pixel of the source. Only an explicit raster opt-in (allow_raster) restores the
cut-out sprites, photographic plates and clipped footage fallbacks, and the
report then says so (procedural=false, raster_assets>0). Rights "third-party"
(study mode) never exports source pixels, audio or text in either mode: such
shots stay native with text and sprite envelopes in place of the words and
cut-outs, no transcript cues, and their measured fidelity is reported instead.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.sax.saxutils import quoteattr

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont
from PIL import features as pil_features

JSON = dict[str, Any]

SCHEMA = "video-rea-evidence/1"
MAX_KEYS = 48
MAX_PASSES = 2
FLAT_FRACTION = 0.5
FLAT_DISTANCE = 12.0
SNAP_SECONDS = 0.55
MIN_TEXT_HEIGHT = 8
MAX_SPRITE_COLOURS = 3
TRACE_SCALE = 4
PATH_EPSILON = 0.01
GRADIENT_STOPS = 6
BACKGROUND_DISTANCE = 24.0
# A measured panel at or above this alpha hides its plate (measure reports it
# as `solid`); below it the plate is recovered from the panel's alpha and colour.
OPAQUE_ALPHA = 0.97
# Textured backgrounds are posterized into this many colours and traced at
# this many rows (1080p is traced at half resolution). On a document photograph
# 540 rows and 24 colours scored 0.8818 SSIM against 0.8686 for 270 rows and 12
# colours; full resolution scored below 540 rows (the trace follows the noise).
BACKGROUND_COLOURS = 24
BACKGROUND_TRACE_HEIGHT = 540
# The traced layers are posterized contours: hard edges where the source is
# soft. They are blurred by this many trace cells, in the layer group's own
# units (the group is scaled by the trace factor, so one unit is one cell on
# screen; the engine's radius is a Gaussian sigma, applied before the scale).
# The detail layers are fitted over the softened base and keep their own,
# crisper blur, in frame pixels: softening the base more while the detail
# stays sharp scored 0.9218 against 0.9037 on argon's background region, and
# the blur ratio matters more than either value alone. A preview sweep at
# three instants of argon (base sigma 2 to 4 screen px, detail 0.5 to 1.25)
# peaked at 3.5 and 1.0, a thousandth or two over 3.0 and 0.75.
BACKGROUND_SOFTEN = 1.75
DETAIL_SOFTEN = 1.0
# Local luminance detail the posterized layers miss (a document's print, the
# edges of an object; SSIM loses most of its score there) is traced at full
# resolution from the high-pass of the frame's grey (the grey minus its blur
# of this radius, in pixels) into translucent black and white layers, one per
# band of high-pass values, each with the alpha that best reproduces the frame
# over the base. A band whose fitted alpha is below the minimum paints nothing.
DETAIL_RADIUS = 3.0
DETAIL_BANDS = ((-math.inf, -16.0), (-16.0, -5.0), (5.0, 16.0), (16.0, math.inf))
DETAIL_MIN_ALPHA = 0.02
# Detail strokes are long and thin (print is two or three pixels wide), so
# their contours are simplified to within this many frame pixels rather than
# PATH_EPSILON of their perimeter, which would collapse a long stroke.
DETAIL_TOLERANCE = 0.5
# A flat stand-in is scored by SSIM, which compares local luminances by ratio,
# so the best flat colour for a frame of dark and bright regions is darker than
# the mean; each candidate is tried at these luminance factors.
FILL_LUMINANCE_FACTORS = tuple(round(0.5 + 0.1 * i, 1) for i in range(16))
MAX_TEXT_LAYERS = 400
FONT_PROBE_KEYS = 3
# A fitted letter spacing is bounded in em: beyond it the measured box does not
# describe the text (a clipped or merged reading) and the natural setting stays.
TEXT_SPACING_LIMIT = 0.25
# A text layer is seated on the engine's own still: the preview's glyph box
# (PIL) and the engine's differ by a pixel or two in seating and advance, and
# SSIM on a stroke edge is lost at one pixel of offset. One still measures the
# placement; a second confirms the letter spacing fitted to the ink width.
TEXT_SEAT_PASSES = 2
TEXT_SEAT_MARGIN = 16
# The preview overlap (IoU of binary masks at the ink height) cannot tell the
# faces it ranks closest apart, and SSIM can: the best few are each seated on
# an engine still and the still that best reproduces the source crop over
# its inpainted plate decides the track's font. Bounded renders per track.
TEXT_CANDIDATES = 5
# The engine's stems come out thinner than the source's for the faces it has
# (the measured face is rarely installed, and video softens stems), and a
# centred stroke in the text colour thickens a stem by its width. The gap
# between the source stems and the still's is tried as a stroke on one more
# still per pass, kept only when the still reproduces the crop better; a gap
# under TEXT_STROKE_MIN px is agreement, a stroke over TEXT_STROKE_LIMIT px
# would be a different weight, not a correction.
TEXT_WEIGHT_PASSES = 2
TEXT_STROKE_MIN = 0.1
TEXT_STROKE_LIMIT = 2.0
# Video softens the edges of type and the engine's ink is crisp, so the
# chosen still's coverage is softened by each of these sigmas (in frame
# pixels) before it is composited, in numpy with no further render, and the
# sigma whose composite reproduces the crop best becomes a blur effect on the
# track's layers; none when the crisp ink scores best. The engine renders a
# blur of radius r as a Gaussian of sigma r and skips radii under 0.375.
TEXT_SOFTEN_SIGMAS = (0.5, 0.75, 1.0, 1.25)
# The seat puts the still's ink box on the measured one, and the measured box
# can take in a soft row or column the glyphs' own edge lies inside, so the
# seat is tried at each neighbouring whole pixel on the softened composite
# and moved there when the crop is reproduced better. Bounded: one pixel.
TEXT_NUDGES = ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (1, -1), (-1, 1), (1, 1))
# Study mode draws a text track as envelopes that follow its ink: one cell per
# run of ink columns separated by a gap wider than STUDY_ENVELOPE_GAP of the
# inked line height (a word gap, not a letter gap: bold sans letter gaps reach
# 0.25 of the cap height, a word gap 0.5), trimmed to the cell's ink rows and
# painted at the ink's share of the cell, so each carries the words' mean
# luminance without the words. At most STUDY_ENVELOPE_CELLS cells per track.
STUDY_ENVELOPE_MIN_ALPHA = 0.05
# A sprite envelope follows the keyed box and is painted at the measured
# occupancy (the share of the box the sprite's mask covers, as text envelopes
# carry the ink's share), so thin line art is not a half-opaque slab; a track
# measured without occupancy keeps the half-opaque default.
STUDY_SPRITE_ALPHA = 0.5
# A line-art or textured sprite has no outline where its box edge is, so the
# envelope's edge is softened by a blur whose radius is this share of the
# box's shorter side at every key: the blur reaches about a quarter of the
# side in from each edge, so the central half of the box keeps the painted
# alpha and the mean inside the box is kept while the false edge goes. A flat
# solid (measure's `uniform` near 1: the share of the sprite's pixels at its
# median colour) has a real edge of its own, so the share is scaled by the
# part of the sprite that is not flat colour and a solid is left sharp. A
# head-window sweep on a walking line-art figure (box 272 to 48 px wide)
# moved SSIM 0.967661 to 0.968527 at this share and PSNR 21.852 to 21.835 dB
# (a quarter gained another 0.0002 SSIM for 0.05 dB); the same share on a
# flat solid (uniform 1.0) in its window cost 0.0020 SSIM and 0.43 dB, and
# on a textured sprite (uniform 0.003) gained 0.0001 for 0.01 dB.
STUDY_ENVELOPE_FEATHER = 0.125
STUDY_ENVELOPE_GAP = 0.35
STUDY_ENVELOPE_CELLS = 24
# OpenType features are tried for text with figures: counters are set in
# tabular figures, and proportional rendering drifts away from them on narrow
# digits. PIL shapes features only through libraqm.
TEXT_FEATURES_SUPPORTED = pil_features.check("raqm")
# The families tried, with the display cuts a title is often set in and the
# narrow cuts a caption is, which fontconfig lists as families of their own.
FONT_FAMILIES = (
    "Inter",
    "Inter Display",
    "Roboto",
    "Roboto Condensed",
    "Open Sans",
    "Open Sans Condensed",
    "Lato",
    "Montserrat",
    "Montserrat Alternates",
    "Liberation Sans",
    "Liberation Sans Narrow",
    "Liberation Serif",
    "Liberation Mono",
    "DejaVu Sans",
    "DejaVu Serif",
    "DejaVu Sans Mono",
    "Noto Sans",
    "Noto Sans Display",
    "Noto Serif",
    "Noto Serif Display",
    "Cantarell",
)
FONT_WEIGHTS = {
    "thin": 100,
    "extralight": 200,
    "ultralight": 200,
    "light": 300,
    "regular": 400,
    "book": 400,
    "normal": 400,
    "medium": 500,
    "semibold": 600,
    "demibold": 600,
    "bold": 700,
    "extrabold": 800,
    "ultrabold": 800,
    "black": 900,
    "heavy": 900,
}
FONT_WIDTHS = ("condensed", "semicondensed", "narrow", "extended", "expanded")


class RecreateError(Exception):
    """Typed authoring or rendering failure with a stable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _run(args: list[str], data: bytes | None = None) -> bytes:
    proc = subprocess.run(args, input=data, capture_output=True)
    if proc.returncode != 0:
        raise RecreateError(
            "subprocess_failed",
            f"{args[0]} exited {proc.returncode}: {proc.stderr.decode(errors='replace')[-800:]}",
        )
    return proc.stdout


def _sha256(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


# --------------------------------------------------------------------------- evidence


@dataclass(frozen=True)
class Box:
    """An axis-aligned box in source pixels: origin and size."""

    x: float
    y: float
    w: float
    h: float

    @staticmethod
    def parse(raw: Any) -> Box:
        """Parse an evidence `[x, y, w, h]` list; a malformed or empty box is invalid_evidence."""
        if not isinstance(raw, list) or len(raw) != 4:
            raise RecreateError(
                "invalid_evidence", f"box must be [x, y, w, h]: {raw!r}"
            )
        x, y, w, h = (float(v) for v in raw)
        if w <= 0 or h <= 0 or not all(math.isfinite(v) for v in (x, y, w, h)):
            raise RecreateError("invalid_evidence", f"box has no area: {raw!r}")
        return Box(x, y, w, h)


@dataclass(frozen=True)
class Transition:
    """A measured gradual transition (dissolve or wipe) inside a shot.

    `progress` keys the transition's advance at every measured frame inside
    it, as the cumulative share of the shot's per-frame change scores (see
    `transition_progress`); empty when the shot carries no scores, which
    reads as a linear advance over [t0, t1]."""

    t0: float
    t1: float
    kind: str
    progress: tuple[tuple[float, float], ...] = ()


def transition_progress(
    scores: tuple[tuple[float, float], ...], t0: float, t1: float
) -> tuple[tuple[float, float], ...]:
    """The advance of a transition over [t0, t1] from the shot's per-frame
    change scores, as (time, share) keys from (t0, 0) to (t1, 1).

    A frame's score is its change from the frame before it, so the score at
    t0 is the change into the transition and is not progress; every score
    after t0 up to t1 is. The share at a frame is the change accumulated
    through it over the change accumulated over the whole transition. No
    scores, or no change inside the window, is () — a linear advance."""
    inside = [(t, v) for t, v in scores if t0 + 1e-6 < t <= t1 + 1e-6]
    total = sum(v for _, v in inside)
    if total <= 0:
        return ()
    keys = [(t0, 0.0)]
    acc = 0.0
    for t, v in inside:
        acc += v
        keys.append((t, acc / total))
    if keys[-1][0] < t1 - 1e-6:
        keys.append((t1, 1.0))
    return tuple(keys)


@dataclass(frozen=True)
class Inversion:
    """A measured run of frames whose colours are the negative of the shot's
    (a lighting flash), with the mean absolute error of the negative match."""

    t0: float
    t1: float
    mae: float


@dataclass(frozen=True)
class Shot:
    """One shot of the interval in seconds from its start, with its transitions and inversions."""

    index: int
    t0: float
    t1: float
    transitions: tuple[Transition, ...] = ()
    inversions: tuple[Inversion, ...] = ()


@dataclass(frozen=True)
class BackgroundSegment:
    """One background of a shot: sampled at `sample`, shown over [start, end),
    faded in over `fade` when it follows a gradual transition."""

    sample: float
    start: float
    end: float
    fade: Transition | None


def decodes_inverted(t: float, shot: Shot, frame_seconds: float) -> bool:
    """Whether decoding at `t` yields one of the shot's measured inverted frames.

    Decoding at an instant yields the first frame at or after it, so the
    instant one frame before a flash decodes the flash. Instants are rounded
    to the millisecond, so the bounds allow one."""
    return any(
        inversion.t0 - frame_seconds - 1e-3 < t < inversion.t1 - frame_seconds + 1e-3
        for inversion in shot.inversions
    )


def past_inversions(t: float, shot: Shot, frame_seconds: float) -> float:
    """The first instant at or after `t` that decodes no inverted frame.

    A negative-flash cut leaves the shot's first frame inverted; the frame a
    background is measured from must be the shot's own picture, since the
    flash is authored over it as an inversion of what the shot draws."""
    for inversion in shot.inversions:
        if decodes_inverted(t, shot, frame_seconds) and t < inversion.t1:
            t = inversion.t1
    return t


def background_segments(shot: Shot, frame_seconds: float) -> list[BackgroundSegment]:
    """The backgrounds of a shot, one per gradual transition plus the first,
    each sampled at its first instant that is not a measured inverted frame."""
    first = past_inversions(shot.t0, shot, frame_seconds)
    segments = [BackgroundSegment(first, shot.t0, shot.t1, None)]
    for transition in shot.transitions:
        previous = segments[-1]
        segments[-1] = BackgroundSegment(
            previous.sample, previous.start, transition.t1, previous.fade
        )
        sample = min(transition.t1, max(transition.t0, shot.t1 - frame_seconds))
        sample = past_inversions(sample, shot, frame_seconds)
        segments.append(BackgroundSegment(sample, transition.t0, shot.t1, transition))
    return segments


@dataclass(frozen=True)
class CameraKey:
    """The measured camera at one instant: scale, rotation in degrees and translation in pixels."""

    t: float
    scale: float
    rotation: float
    tx: float
    ty: float


@dataclass(frozen=True)
class Overlay:
    """A translucent flat panel over a time span: box, colour and alpha."""

    t0: float
    t1: float
    box: Box
    colour: tuple[int, int, int]
    alpha: float


@dataclass(frozen=True)
class TextKey:
    """One reading of a text track: the text and its box at an instant."""

    t: float
    text: str
    box: Box


@dataclass(frozen=True)
class TextTrack:
    """A text element over its lifetime: its box, glyph colour and keyed readings."""

    t0: float
    t1: float
    box: Box
    colour: tuple[int, int, int]
    keys: tuple[TextKey, ...]


@dataclass(frozen=True)
class BoxKey:
    """A track's box at one instant."""

    t: float
    box: Box


GEOMETRY_KINDS = ("rectangle", "rounded_rectangle", "ellipse", "polygon")


@dataclass(frozen=True)
class Geometry:
    """A measured outline: the kind, the corner radius (rounded_rectangle) and the
    polygon vertices in frame pixels (polygon)."""

    kind: str
    radius: float
    points: tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class Stroke:
    """A measured outline stroke inside the shape's box."""

    width: float
    colour: tuple[int, int, int]


SHAPE_FILLS = ("flat", "textured")


@dataclass(frozen=True)
class Track:
    """A shape or sprite track. `fill` is "flat" for a shape one colour covers
    and "textured" for a panel it does not (a photograph, a curtain), whose
    pixels' per-channel standard deviation is `texture`."""

    kind: str
    t0: float
    t1: float
    colour: tuple[int, int, int]
    keys: tuple[BoxKey, ...]
    geometry: Geometry | None = None
    stroke: Stroke | None = None
    fill: str = "flat"
    texture: tuple[float, float, float] | None = None
    occupancy: float | None = None
    uniform: float | None = None


@dataclass(frozen=True)
class Segment:
    """One transcript segment: its span and text."""

    t0: float
    t1: float
    text: str


@dataclass
class Evidence:
    """A parsed and validated evidence.json: the source interval and every finding in it."""

    source: Path
    rights: str
    start: float
    end: float
    width: int
    height: int
    fps: str
    source_duration: float
    has_audio: bool
    shots: list[Shot]
    cameras: dict[int, list[CameraKey]]
    overlays: list[Overlay]
    texts: list[TextTrack]
    tracks: list[Track]
    transcript: list[Segment]
    transcript_status: str
    dropped_texts: int = 0

    @property
    def duration(self) -> float:
        """The interval's length in seconds."""
        return self.end - self.start

    @property
    def frame_seconds(self) -> float:
        """The length of one source frame in seconds."""
        num, den = (int(v) for v in self.fps.split("/"))
        return den / num

    def shot_at(self, t: float) -> Shot:
        """The shot that contains instant t; past the last shot, the last shot."""
        for shot in self.shots:
            if shot.t0 - 1e-6 <= t < shot.t1 + 1e-6:
                return shot
        return self.shots[-1]


def _colour(raw: Any) -> tuple[int, int, int]:
    if not isinstance(raw, list) or len(raw) != 3:
        raise RecreateError(
            "invalid_evidence", f"colour must have three channels: {raw!r}"
        )
    return tuple(int(min(255, max(0, round(float(v))))) for v in raw)  # type: ignore[return-value]


def _length(raw: Any, name: str) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise RecreateError(
            "invalid_evidence", f"{name} is not a number: {raw!r}"
        ) from exc
    if not math.isfinite(value) or value < 0:
        raise RecreateError(
            "invalid_evidence", f"{name} must be a finite non-negative number: {raw!r}"
        )
    return value


def _geometry(raw: Any) -> Geometry | None:
    """The optional measured outline of a shape finding, or a typed error."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or raw.get("type") not in GEOMETRY_KINDS:
        raise RecreateError(
            "invalid_evidence",
            f"geometry.type must be one of {', '.join(GEOMETRY_KINDS)}: {raw!r}",
        )
    kind = str(raw["type"])
    radius = _length(raw.get("radius_px", 0), "geometry.radius_px")
    points: tuple[tuple[float, float], ...] = ()
    if kind == "polygon":
        vertices = raw.get("points")
        if (
            not isinstance(vertices, list)
            or len(vertices) < 3
            or any(not isinstance(v, list) or len(v) != 2 for v in vertices)
        ):
            raise RecreateError(
                "invalid_evidence",
                f"polygon geometry needs at least three [x, y] points: {vertices!r}",
            )
        points = tuple(
            (_length(v[0], "geometry.points.x"), _length(v[1], "geometry.points.y"))
            for v in vertices
        )
    return Geometry(kind, radius, points)


def _stroke(raw: Any) -> Stroke | None:
    """The optional measured outline stroke of a shape finding, or a typed error."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or "width_px" not in raw or "colour" not in raw:
        raise RecreateError(
            "invalid_evidence", f"stroke must carry width_px and colour: {raw!r}"
        )
    return Stroke(_length(raw["width_px"], "stroke.width_px"), _colour(raw["colour"]))


def _fill(raw: Any) -> str:
    """The fill of a shape finding: flat unless the finding says otherwise."""
    if raw is None:
        return "flat"
    if raw not in SHAPE_FILLS:
        raise RecreateError(
            "invalid_evidence", f"fill must be one of {', '.join(SHAPE_FILLS)}: {raw!r}"
        )
    return str(raw)


def _share(raw: Any, name: str) -> float | None:
    """An optional measured share in [0, 1]: a sprite's mask share of its box
    (occupancy) or the share of its pixels at its flat colour (uniform)."""
    if raw is None:
        return None
    value = _length(raw, name)
    if value > 1:
        raise RecreateError(
            "invalid_evidence", f"{name} must be a share in [0, 1]: {raw!r}"
        )
    return value


def _texture(raw: Any) -> tuple[float, float, float] | None:
    """The optional per-channel deviation of a textured shape, or a typed error."""
    if raw is None:
        return None
    if not isinstance(raw, list) or len(raw) != 3:
        raise RecreateError(
            "invalid_evidence", f"texture_std must have three channels: {raw!r}"
        )
    r, g, b = (_length(v, "texture_std") for v in raw)
    return (r, g, b)


def _scores(raw: Any) -> tuple[tuple[float, float], ...]:
    """The shot's per-frame change scores (evidence.metric.scores) as
    (time, score) pairs; a score is a non-negative number."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise RecreateError("invalid_evidence", f"scores must be a list: {raw!r}")
    scores: list[tuple[float, float]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise RecreateError(
                "invalid_evidence", f"frame score must be an object: {item!r}"
            )
        scores.append(
            (_time(item.get("t"), "score.t"), _length(item.get("score"), "score"))
        )
    return tuple(scores)


def _transitions(
    raw: Any, t0: float, t1: float, scores: tuple[tuple[float, float], ...] = ()
) -> tuple[Transition, ...]:
    """The gradual transitions of a shot, ordered, disjoint and inside the shot,
    each keyed by its progress from the shot's frame scores."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise RecreateError(
            "invalid_evidence", f"gradual_transitions must be a list: {raw!r}"
        )
    transitions: list[Transition] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            raise RecreateError(
                "invalid_evidence", f"gradual transition needs a type: {item!r}"
            )
        a, b = (
            _time(item.get("t0"), "transition.t0"),
            _time(item.get("t1"), "transition.t1"),
        )
        if not (t0 - 1e-6 <= a < b <= t1 + 1e-6):
            raise RecreateError(
                "invalid_evidence",
                f"gradual transition {a}-{b} is not inside shot {t0}-{t1}",
            )
        if transitions and a < transitions[-1].t1:
            raise RecreateError(
                "invalid_evidence",
                f"gradual transition {a}-{b} overlaps the previous one",
            )
        transitions.append(
            Transition(a, b, item["type"], transition_progress(scores, a, b))
        )
    return tuple(transitions)


def _inversions(raw: Any, t0: float, t1: float) -> tuple[Inversion, ...]:
    """The inverted frames of a shot, ordered, disjoint and inside the shot."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise RecreateError("invalid_evidence", f"inversions must be a list: {raw!r}")
    inversions: list[Inversion] = []
    for item in raw:
        if not isinstance(item, dict):
            raise RecreateError(
                "invalid_evidence", f"inversion must be an object: {item!r}"
            )
        a, b = (
            _time(item.get("t0"), "inversion.t0"),
            _time(item.get("t1"), "inversion.t1"),
        )
        mae = _length(item.get("mae"), "inversion.mae")
        if not (t0 - 1e-6 <= a < b <= t1 + 1e-6):
            raise RecreateError(
                "invalid_evidence", f"inversion {a}-{b} is not inside shot {t0}-{t1}"
            )
        if inversions and a < inversions[-1].t1 - 1e-6:
            raise RecreateError(
                "invalid_evidence", f"inversion {a}-{b} overlaps the previous one"
            )
        inversions.append(Inversion(a, b, mae))
    return tuple(inversions)


def _time(raw: Any, name: str) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise RecreateError(
            "invalid_evidence", f"{name} is not a number: {raw!r}"
        ) from exc
    if not math.isfinite(value) or value < 0:
        raise RecreateError(
            "invalid_evidence", f"{name} must be finite and >= 0: {raw!r}"
        )
    return value


def load_evidence(path: Path) -> Evidence:
    """Parse evidence.json into typed records, rejecting anything malformed."""
    try:
        document = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise RecreateError("invalid_evidence", f"Cannot read evidence: {exc}") from exc
    if not isinstance(document, dict) or document.get("schema") != SCHEMA:
        raise RecreateError("invalid_evidence", f"Evidence schema must be {SCHEMA}")
    try:
        rights = document["rights"]
        interval = document["interval"]
        findings = document["findings"]
        start, end = (
            _time(interval["start"], "interval.start"),
            _time(interval["end"], "interval.end"),
        )
        if end <= start:
            raise RecreateError(
                "invalid_evidence", "interval.end must exceed interval.start"
            )
        projects = [f for f in findings if f["kind"] == "project"]
        if len(projects) != 1:
            raise RecreateError(
                "invalid_evidence", "Evidence must contain exactly one project finding"
            )
        project = projects[0]["value"]
        width, height = int(project["width"]), int(project["height"])
        fps = str(project["fps"])
        num, den = (int(v) for v in fps.split("/"))
        if width <= 0 or height <= 0 or num <= 0 or den <= 0:
            raise RecreateError(
                "invalid_evidence", "project geometry and fps must be positive"
            )
        shots: list[Shot] = []
        for f in findings:
            if f["kind"] == "shot":
                t0, t1 = _time(f["t0"], "shot.t0"), _time(f["t1"], "shot.t1")
                if t1 <= t0:
                    raise RecreateError("invalid_evidence", f"shot {t0}-{t1} is empty")
                shots.append(
                    Shot(
                        len(shots),
                        t0,
                        t1,
                        _transitions(
                            f["value"].get("gradual_transitions"),
                            t0,
                            t1,
                            _scores(
                                f.get("evidence", {}).get("metric", {}).get("scores")
                            ),
                        ),
                        _inversions(f["value"].get("inversions"), t0, t1),
                    )
                )
        if not shots:
            raise RecreateError("invalid_evidence", "Evidence has no shot findings")
        for a, b in zip(shots, shots[1:]):
            if abs(a.t1 - b.t0) > 1e-6:
                raise RecreateError(
                    "invalid_evidence", f"shots are not contiguous at {a.t1}"
                )
        duration = end - start
        if abs(shots[-1].t1 - duration) > 0.5 / num * den + 1e-6:
            raise RecreateError("invalid_evidence", "shots do not cover the interval")
        cameras: dict[int, list[CameraKey]] = {}
        overlays: list[Overlay] = []
        texts: list[TextTrack] = []
        dropped_texts = 0
        tracks: list[Track] = []
        transcript: list[Segment] = []
        transcript_status = "skipped"
        has_audio = False
        for f in findings:
            kind, value = f["kind"], f["value"]
            if kind == "camera":
                shot = next(s for s in shots if abs(s.t0 - float(f["t0"])) < 1e-6)
                if value.get("identifiable", True) is False:
                    # measure could not identify a camera; a fit it reports
                    # anyway is not evidence of motion, so the shot stays still
                    cameras[shot.index] = []
                    continue
                cameras[shot.index] = [
                    CameraKey(
                        _time(k["t"], "camera.t"),
                        float(k["scale"]),
                        float(k["rotation"]),
                        float(k["tx"]),
                        float(k["ty"]),
                    )
                    for k in value["keyframes"]
                ]
            elif kind == "overlay":
                alpha = float(value["alpha"])
                if not 0 <= alpha <= 1:
                    raise RecreateError(
                        "invalid_evidence", f"overlay alpha out of range: {alpha}"
                    )
                overlays.append(
                    Overlay(
                        _time(f["t0"], "overlay.t0"),
                        _time(f["t1"], "overlay.t1"),
                        Box.parse(value["box"]),
                        _colour(value["colour"]),
                        alpha,
                    )
                )
            elif kind == "text":
                keys = tuple(
                    TextKey(
                        _time(k["t"], "text.t"), str(k["text"]), Box.parse(k["box"])
                    )
                    for k in value["keys"]
                )
                if not keys:
                    raise RecreateError("invalid_evidence", "text track without keys")
                keys = tuple(k for k in keys if plausible_text(k.text, k.box))
                if not keys:
                    dropped_texts += 1
                    continue
                texts.append(
                    TextTrack(
                        _time(f["t0"], "text.t0"),
                        _time(f["t1"], "text.t1"),
                        Box.parse(value["box"]),
                        _colour(value["keys"][-1]["colour"]),
                        keys,
                    )
                )
            elif kind in ("shape", "sprite"):
                boxes = tuple(
                    BoxKey(_time(k["t"], f"{kind}.t"), Box.parse(k["box"]))
                    for k in value["keys"]
                )
                if not boxes:
                    raise RecreateError(
                        "invalid_evidence", f"{kind} track without keys"
                    )
                tracks.append(
                    Track(
                        kind,
                        _time(f["t0"], f"{kind}.t0"),
                        _time(f["t1"], f"{kind}.t1"),
                        _colour(value["colour"]),
                        boxes,
                        _geometry(value.get("geometry")),
                        _stroke(value.get("stroke")),
                        _fill(value.get("fill")),
                        _texture(value.get("texture_std")),
                        _share(
                            f.get("evidence", {}).get("metric", {}).get("occupancy"),
                            "occupancy",
                        ),
                        _share(
                            f.get("evidence", {}).get("metric", {}).get("uniform"),
                            "uniform",
                        ),
                    )
                )
            elif kind == "audio":
                has_audio = bool(value.get("streams"))
                report = value["transcript"]
                transcript_status = str(report["status"])
                for s in report.get("segments", []):
                    transcript.append(
                        Segment(
                            _time(s["t0"], "segment.t0"),
                            _time(s["t1"], "segment.t1"),
                            str(s["text"]),
                        )
                    )
    except (KeyError, TypeError, ValueError, AttributeError, StopIteration) as exc:
        raise RecreateError(
            "invalid_evidence", f"Malformed evidence: {type(exc).__name__}: {exc}"
        ) from exc
    if rights not in ("own", "licensed", "third-party"):
        raise RecreateError("invalid_evidence", f"Unknown rights value: {rights!r}")
    return Evidence(
        Path(document["source"]),
        rights,
        start,
        end,
        width,
        height,
        fps,
        float(project["duration"]),
        has_audio,
        shots,
        cameras,
        overlays,
        texts,
        tracks,
        transcript,
        transcript_status,
        dropped_texts,
    )


# --------------------------------------------------------------------------- frames


_SIZES: dict[Path, tuple[int, int]] = {}


def frame_size(path: Path) -> tuple[int, int]:
    """Width and height of the first video stream, probed once per path."""
    path = Path(path)
    if path not in _SIZES:
        size = json.loads(
            _run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=width,height",
                    "-of",
                    "json",
                    str(path),
                ]
            )
        )["streams"][0]
        _SIZES[path] = (int(size["width"]), int(size["height"]))
    return _SIZES[path]


def frame_at(path: Path, t: float) -> np.ndarray:
    """Decode one RGB frame at an absolute source time with ffmpeg."""
    w, h = frame_size(path)
    raw = _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            f"{max(0.0, t):.6f}",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ]
    )
    if len(raw) < w * h * 3:
        raise RecreateError(
            "decode_failed", f"No frame decoded at {t:.3f}s from {path}"
        )
    return np.frombuffer(raw[: w * h * 3], np.uint8).reshape(h, w, 3).copy()


def ssim_gray(a: np.ndarray, b: np.ndarray) -> float:
    """Mean Gaussian-window SSIM between two same-sized 8-bit RGB or gray frames."""
    if a.shape[:2] != b.shape[:2]:
        raise RecreateError(
            "verify_failed", f"Frame sizes differ: {a.shape} vs {b.shape}"
        )
    fa: np.ndarray = (cv2.cvtColor(a, cv2.COLOR_RGB2GRAY) if a.ndim == 3 else a).astype(
        np.float32
    )
    fb: np.ndarray = (cv2.cvtColor(b, cv2.COLOR_RGB2GRAY) if b.ndim == 3 else b).astype(
        np.float32
    )
    c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
    mu_a = cv2.GaussianBlur(fa, (11, 11), 1.5)
    mu_b = cv2.GaussianBlur(fb, (11, 11), 1.5)
    s_aa = cv2.GaussianBlur(fa * fa, (11, 11), 1.5) - mu_a**2
    s_bb = cv2.GaussianBlur(fb * fb, (11, 11), 1.5) - mu_b**2
    s_ab = cv2.GaussianBlur(fa * fb, (11, 11), 1.5) - mu_a * mu_b
    m = ((2 * mu_a * mu_b + c1) * (2 * s_ab + c2)) / (
        (mu_a**2 + mu_b**2 + c1) * (s_aa + s_bb + c2)
    )
    return float(m.mean())


def sample_times(
    shot: Shot, step: float = 0.5, frame_seconds: float = 1 / 30
) -> list[float]:
    """Deterministic sample instants inside a shot: every `step`, plus a frame near the end.

    The last sample sits one and a half frames before the cut so that decoding
    at that instant always lands on a frame the shot still owns."""
    times = [
        shot.t0 + i * step for i in range(int((shot.t1 - shot.t0 - 0.02) / step) + 1)
    ]
    last = shot.t1 - 1.5 * frame_seconds
    if last > shot.t0 and last - times[-1] > 0.15:
        times.append(last)
    return [round(t, 3) for t in times]


# --------------------------------------------------------------------------- analysis


@dataclass(frozen=True)
class Background:
    """A frame's background: dominant colour, how flat it is, its mean and the chosen stand-in."""

    colour: tuple[int, int, int]
    flat_fraction: float
    mean: tuple[int, int, int] | None = None
    stand_in: tuple[int, int, int] | None = None

    @property
    def flat(self) -> bool:
        """True when enough of the frame is the dominant colour to paint it flat."""
        return self.flat_fraction >= FLAT_FRACTION

    @property
    def fill(self) -> tuple[int, int, int]:
        """The one colour a flat stand-in for this background is painted with.

        `background()` picks it between the dominant and the mean colour by
        their agreement with the frame; a Background built without a frame
        falls back to its dominant colour."""
        return self.stand_in if self.stand_in is not None else self.colour


def choose_fill(
    candidates: Sequence[tuple[int, int, int]], frames: Sequence[np.ndarray]
) -> tuple[int, int, int]:
    """The candidate colour whose flat frame agrees best, by mean SSIM, with the
    frames, then scaled in luminance by the factor of FILL_LUMINANCE_FACTORS
    that agrees best (ties keep the unscaled colour). SSIM here is a grey
    measure, so the candidate is chosen at its own luminance first; scaling
    every candidate would leave only chroma, which it cannot see, to decide."""

    def agreement(colour: tuple[int, int, int]) -> float:
        return sum(ssim_gray(np.full(f.shape, colour, np.uint8), f) for f in frames)

    chosen = max(candidates, key=agreement)
    scaled = [
        (
            min(255, int(round(chosen[0] * factor))),
            min(255, int(round(chosen[1] * factor))),
            min(255, int(round(chosen[2] * factor))),
        )
        for factor in FILL_LUMINANCE_FACTORS
    ]
    return max(scaled, key=lambda c: (agreement(c), c == chosen))


def background(
    frame: np.ndarray,
    exclude: list[Box] | None = None,
    against: Sequence[np.ndarray] = (),
) -> Background:
    """Dominant colour of a frame outside the excluded boxes, how much of it is
    that colour, the mean colour, and the stand-in to paint when the background
    is one flat shape. `against` are the frames the stand-in has to cover (the
    sampled frame itself when empty)."""
    mask = np.ones(frame.shape[:2], bool)
    for b in exclude or []:
        mask[int(b.y) : int(b.y + b.h), int(b.x) : int(b.x + b.w)] = False
    pixels = frame.reshape(-1, 3)[mask.reshape(-1)]
    if len(pixels) == 0:
        pixels = frame.reshape(-1, 3)
    bins = (pixels // 16).astype(np.int32)
    codes = bins[:, 0] * 256 + bins[:, 1] * 16 + bins[:, 2]
    code = int(np.bincount(codes).argmax())
    members = pixels[codes == code]
    centre = members.mean(axis=0)
    distance = np.abs(pixels.astype(np.float32) - centre).max(axis=1)
    flat = pixels[distance <= FLAT_DISTANCE]
    colour = tuple(int(round(v)) for v in (flat.mean(axis=0) if len(flat) else centre))
    mean = tuple(int(round(float(v))) for v in pixels.mean(axis=0))
    # Neither candidate is right everywhere: a frame that is mostly one colour
    # with a dark subject wants the dominant colour, a dark floor under a lit
    # curtain wants the mean. The frames decide, by the SSIM verify scores.
    stand_in = choose_fill((colour, mean), against or (frame,))  # type: ignore[arg-type]
    return Background(colour, float(len(flat) / len(pixels)), mean, stand_in)  # type: ignore[arg-type]


def downsample_keys(
    keys: tuple[BoxKey, ...], limit: int = MAX_KEYS
) -> tuple[BoxKey, ...]:
    """Keep at most `limit` keys, always the first and last; the count is owned here."""
    if len(keys) <= limit:
        return keys
    picks = np.unique(np.linspace(0, len(keys) - 1, limit).round().astype(int))
    return tuple(keys[i] for i in picks)


def cutout(frame: np.ndarray, box: Box, bg: Background) -> np.ndarray:
    """RGBA crop of a sprite: colour-keyed on a flat background, GrabCut otherwise."""
    h, w = frame.shape[:2]
    x0, y0 = max(0, int(box.x)), max(0, int(box.y))
    x1, y1 = (
        min(w, int(math.ceil(box.x + box.w))),
        min(h, int(math.ceil(box.y + box.h))),
    )
    if x1 <= x0 or y1 <= y0:
        raise RecreateError("invalid_evidence", f"sprite box outside the frame: {box}")
    crop = frame[y0:y1, x0:x1]
    if bg.flat:
        distance = np.abs(
            crop.astype(np.float32) - np.array(bg.colour, np.float32)
        ).max(axis=2)
        alpha = np.clip((distance - FLAT_DISTANCE) / (3 * FLAT_DISTANCE), 0, 1) * 255
    else:
        mask = np.zeros(crop.shape[:2], np.uint8)
        bgd: np.ndarray = np.zeros((1, 65), np.float64)
        fgd: np.ndarray = np.zeros((1, 65), np.float64)
        inset = max(1, min(crop.shape[:2]) // 20)
        rect = (
            inset,
            inset,
            max(1, crop.shape[1] - 2 * inset),
            max(1, crop.shape[0] - 2 * inset),
        )
        cv2.grabCut(
            cv2.cvtColor(crop, cv2.COLOR_RGB2BGR),
            mask,
            rect,
            bgd,
            fgd,
            3,
            cv2.GC_INIT_WITH_RECT,
        )
        alpha = np.where((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD), 255, 0).astype(
            np.float32
        )
    return np.dstack([crop, alpha.astype(np.uint8)])


# --------------------------------------------------------------------------- vectors


@dataclass(frozen=True)
class VectorLayer:
    """One traced colour layer: an SVG path (even-odd) in the pixels it was traced
    from. An alpha below 1 blends the colour over what is already painted
    (background detail); sprites and posterized layers are opaque."""

    path: str
    colour: tuple[int, int, int]
    area: int
    alpha: float = 1.0


def _trace(mask: np.ndarray, tolerance: float | None = None) -> str:
    """Trace a binary mask into subpaths; holes become further subpaths (even-odd fill).

    Contours are simplified to within PATH_EPSILON of their perimeter, capped
    at `tolerance` mask pixels when given (thin strokes keep their width)."""
    big = cv2.resize(
        mask.astype(np.uint8) * 255,
        (mask.shape[1] * TRACE_SCALE, mask.shape[0] * TRACE_SCALE),
        interpolation=cv2.INTER_NEAREST,
    )
    contours, _ = cv2.findContours(big, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    parts = []
    for contour in contours:
        epsilon = max(1.0, PATH_EPSILON * cv2.arcLength(contour, True))
        if tolerance is not None:
            epsilon = min(epsilon, tolerance * TRACE_SCALE)
        points = cv2.approxPolyDP(contour, epsilon, True).reshape(-1, 2)
        if len(points) < 3:
            continue
        coords = (points.astype(np.float64) + 0.5) / TRACE_SCALE
        words = [f"M{coords[0, 0]:.2f} {coords[0, 1]:.2f}"]
        words += [f"L{x:.2f} {y:.2f}" for x, y in coords[1:]]
        parts.append(" ".join(words) + " Z")
    return " ".join(parts)


def vectorize(image: np.ndarray) -> list[VectorLayer]:
    """Trace an RGBA cut-out into at most MAX_SPRITE_COLOURS flat colour path layers."""
    opaque = image[..., 3] > 127
    pixels = image[..., :3][opaque].astype(np.float32)
    if len(pixels) == 0:
        return []
    distinct = len(np.unique((pixels // 32).astype(np.int32), axis=0))
    k = max(1, min(MAX_SPRITE_COLOURS, distinct, len(pixels)))
    labels: np.ndarray = np.zeros(len(pixels), np.int32)
    if k > 1:
        cv2.setRNGSeed(0)
        criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 20, 0.5)
        _, found, _ = cv2.kmeans(pixels, k, None, criteria, 3, cv2.KMEANS_PP_CENTERS)
        labels = found.reshape(-1)
    label_image = np.full(image.shape[:2], -1, np.int32)
    label_image[opaque] = labels
    layers = []
    for cluster in range(k):
        mask = label_image == cluster
        if not mask.any():
            continue
        path = _trace(mask)
        if not path:
            continue
        colour = tuple(int(round(v)) for v in pixels[labels == cluster].mean(axis=0))
        layers.append(VectorLayer(path, colour, int(mask.sum())))  # type: ignore[arg-type]
    return sorted(layers, key=lambda layer: -layer.area)


def _subpaths(path: str) -> list[np.ndarray]:
    polygons = []
    for part in path.split("M")[1:]:
        numbers = [float(v) for v in part.replace("L", " ").replace("Z", " ").split()]
        polygons.append(np.array(numbers, np.float64).reshape(-1, 2))
    return polygons


def rasterize(
    layers: list[VectorLayer], width: int, height: int, scale: float = 1.0
) -> np.ndarray:
    """Paint traced layers onto black at 1/16 px precision, the way the engine will."""
    canvas: np.ndarray = np.zeros((height, width, 3), np.uint8)
    _paint(canvas, layers, scale)
    return canvas


def _paint(canvas: np.ndarray, layers: list[VectorLayer], scale: float) -> None:
    for layer in layers:
        polygons = [  # OpenCV samples pixel centres at integer coordinates
            np.round((poly * scale - 0.5) * 16).astype(np.int32)
            for poly in _subpaths(layer.path)
        ]
        if layer.alpha >= 1.0:
            cv2.fillPoly(canvas, polygons, layer.colour, lineType=cv2.LINE_8, shift=4)
            continue
        coverage = np.zeros(canvas.shape[:2], np.uint8)
        cv2.fillPoly(coverage, polygons, 255, lineType=cv2.LINE_8, shift=4)
        inside = coverage > 0
        mixed = (
            canvas[inside].astype(np.float32) * (1.0 - layer.alpha)
            + np.array(layer.colour, np.float32) * layer.alpha
        )
        canvas[inside] = mixed.round().astype(np.uint8)


@dataclass
class BackgroundFit:
    """A linear gradient along one axis plus traced colour layers for what it misses.

    The layers are traced at 1/scale resolution (about BACKGROUND_TRACE_HEIGHT
    rows), so their paths are in reduced pixels and the author scales them up.
    The detail layers (`detail_layers`) are translucent black and white traced
    in frame pixels, painted over the gradient and the layers.
    """

    axis: str
    stops: list[tuple[float, tuple[int, int, int]]]
    layers: list[VectorLayer]
    scale: int = 1
    detail: list[VectorLayer] = field(default_factory=list)


def _gradient_image(fit: BackgroundFit, width: int, height: int) -> np.ndarray:
    length = height if fit.axis == "y" else width
    offsets = [o for o, _ in fit.stops]
    ramp = np.stack(
        [
            np.interp(np.linspace(0, 1, length), offsets, [c[i] for _, c in fit.stops])
            for i in range(3)
        ],
        axis=1,
    )
    if fit.axis == "y":
        return np.broadcast_to(ramp[:, None, :], (height, width, 3))
    return np.broadcast_to(ramp[None, :, :], (height, width, 3))


def posterize(frame: np.ndarray, mask: np.ndarray, colours: int) -> list[VectorLayer]:
    """Trace the masked pixels of a frame into at most `colours` flat, speckle-free layers."""
    pixels = frame[mask].astype(np.float32)
    if len(pixels) == 0:
        return []
    distinct = len(np.unique((pixels // 32).astype(np.int32), axis=0))
    k = max(1, min(colours, distinct, len(pixels)))
    labels: np.ndarray = np.zeros(len(pixels), np.int32)
    if k > 1:
        cv2.setRNGSeed(0)
        criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 20, 0.5)
        _, found, _ = cv2.kmeans(pixels, k, None, criteria, 3, cv2.KMEANS_PP_CENTERS)
        labels = found.reshape(-1)
    label_image = np.full(frame.shape[:2], 255, np.uint8)
    label_image[mask] = labels
    if min(label_image.shape) >= 3:
        # A median over the label field removes single-pixel speckle, which
        # would otherwise become hundreds of tiny subpaths.
        label_image = cv2.medianBlur(label_image, 3)
    layers = []
    for cluster in range(k):
        cluster_mask = label_image == cluster
        if not cluster_mask.any():
            continue
        path = _trace(cluster_mask)
        if not path:
            continue
        colour = tuple(int(round(v)) for v in frame[cluster_mask].mean(axis=0))
        layers.append(VectorLayer(path, colour, int(cluster_mask.sum())))  # type: ignore[arg-type]
    return sorted(layers, key=lambda layer: -layer.area)


def background_exclusions(ev: Evidence, shot: Shot) -> list[Box]:
    """Every measured element of the shot, so the background fit never sees it.

    Solid panels, shapes, sprites and text are authored on top of the
    background; a bar that also reaches the gradient medians or the traced
    residual is painted twice and tints the background around it, and a
    counter's digits at the reference frame become a ghost under every later
    value. Every key box of every track and text inside the shot is excluded,
    not only the box at the reference frame; a translucent panel is not, its
    plate is recovered instead (`uncomposite`).
    """
    inside = lambda t0: shot.t0 - 1e-6 <= t0 < shot.t1  # noqa: E731
    boxes = [o.box for o in ev.overlays if inside(o.t0) and o.alpha >= OPAQUE_ALPHA]
    for track in ev.tracks:
        if inside(track.t0):
            boxes.extend(key.box for key in track.keys)
    for text in ev.texts:
        if inside(text.t0):
            boxes.extend(key.box for key in text.keys)
    unique: dict[tuple[float, float, float, float], Box] = {}
    for b in boxes:
        unique.setdefault((b.x, b.y, b.w, b.h), b)
    return list(unique.values())


def uncomposite(frame: np.ndarray, overlays: Sequence[Overlay]) -> np.ndarray:
    """The frame with its translucent panels removed: inside each panel the
    plate is `(pixel - alpha * colour) / (1 - alpha)`, the inverse of the blend
    measure fitted. A panel at or above OPAQUE_ALPHA hides its plate and is
    left in place (callers exclude it). The frame itself is not modified."""
    plate = frame.copy()
    for o in overlays:
        if o.alpha >= OPAQUE_ALPHA:
            continue
        b = o.box
        region = plate[int(b.y) : int(b.y + b.h), int(b.x) : int(b.x + b.w)]
        if region.size == 0:
            continue
        colour = np.array(o.colour, np.float32)
        recovered = (region.astype(np.float32) - o.alpha * colour) / (1 - o.alpha)
        region[:] = np.clip(recovered, 0, 255).round().astype(np.uint8)
    return plate


def detail_layers(
    frame: np.ndarray, base: np.ndarray, keep: np.ndarray
) -> list[VectorLayer]:
    """Local luminance detail the base misses, as translucent layers in frame pixels.

    The grey high-pass of the frame (its grey minus a DETAIL_RADIUS blur) is
    split into DETAIL_BANDS; each band's pixels are traced, speckle-free, into
    one layer of black (dark bands) or white (light bands) whose alpha is the
    least-squares fit of that flat colour over the base to the frame. Bands
    are fitted in turn, each over the base with the earlier bands painted. A
    band that traces nothing or wants less than DETAIL_MIN_ALPHA is dropped.
    """
    grey = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY).astype(np.float32)
    high_pass = grey - cv2.GaussianBlur(grey, (0, 0), DETAIL_RADIUS)
    painted = base.copy()
    layers: list[VectorLayer] = []
    for low, high in DETAIL_BANDS:
        mask = (high_pass >= low) & (high_pass < high) & keep
        if min(mask.shape) >= 3:
            mask = cv2.medianBlur(mask.astype(np.uint8), 3).astype(bool)
        if not mask.any():
            continue
        colour = (0, 0, 0) if high <= 0 else (255, 255, 255)
        target = frame[mask].astype(np.float32)
        under = painted[mask].astype(np.float32)
        step = np.array(colour, np.float32) - under
        alpha = float(
            np.clip(
                ((target - under) * step).sum() / max(float((step * step).sum()), 1e-6),
                0.0,
                1.0,
            )
        )
        if alpha < DETAIL_MIN_ALPHA:
            continue
        path = _trace(mask, DETAIL_TOLERANCE)
        if not path:
            continue
        layer = VectorLayer(path, colour, int(mask.sum()), round(alpha, 3))
        _paint(painted, [layer], 1.0)
        layers.append(layer)
    return layers


def procedural_background(
    frame: np.ndarray, exclude: list[Box] | None = None
) -> BackgroundFit:
    """Fit a one-axis gradient to the frame's medians and trace what it misses.

    The residual (pixels farther than BACKGROUND_DISTANCE from the gradient) is
    posterized into at most BACKGROUND_COLOURS traced layers at a bounded
    resolution, so a photograph becomes a vector poster rather than a mosaic;
    the local luminance detail both miss is traced over them (`detail_layers`).
    """
    h, w = frame.shape[:2]
    keep = np.ones((h, w), bool)
    for b in exclude or []:
        keep[int(b.y) : int(b.y + b.h), int(b.x) : int(b.x + b.w)] = False
    if not keep.any():
        keep[:] = True
    masked = np.where(keep[..., None], frame.astype(np.float32), np.nan)
    rows = np.nanmedian(masked, axis=1)
    cols = np.nanmedian(masked, axis=0)
    rows = np.where(np.isnan(rows), np.nanmean(rows, axis=0), rows)
    cols = np.where(np.isnan(cols), np.nanmean(cols, axis=0), cols)
    axis = "y" if rows.var(axis=0).sum() >= cols.var(axis=0).sum() else "x"
    profile = rows if axis == "y" else cols
    stops = []
    positions = np.linspace(0, len(profile) - 1, GRADIENT_STOPS)
    for i, position in enumerate(positions):
        lo = int(round(position - (len(profile) / GRADIENT_STOPS) / 2))
        hi = int(round(position + (len(profile) / GRADIENT_STOPS) / 2))
        band = profile[max(0, lo) : min(len(profile), max(hi, lo + 1))]
        colour = tuple(int(round(v)) for v in np.clip(band.mean(axis=0), 0, 255))
        stops.append((round(i / (GRADIENT_STOPS - 1), 4), colour))
    scale = max(1, int(round(h / BACKGROUND_TRACE_HEIGHT)))
    fit = BackgroundFit(axis, stops, [], scale)  # type: ignore[arg-type]
    predicted = _gradient_image(fit, w, h)
    distance = np.abs(frame.astype(np.float32) - predicted).max(axis=2)
    deviating = (distance > BACKGROUND_DISTANCE) & keep
    if scale > 1:
        size = (w // scale, h // scale)
        small = cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
        mask = (
            cv2.resize(deviating.astype(np.float32), size, interpolation=cv2.INTER_AREA)
            >= 0.5
        )
    else:
        small, mask = frame, deviating
    fit.layers = posterize(small, mask, BACKGROUND_COLOURS)
    base = soften(render_background(fit, w, h), BACKGROUND_SOFTEN * fit.scale)
    fit.detail = detail_layers(frame, base, keep)
    return fit


def soften(canvas: np.ndarray, sigma: float) -> np.ndarray:
    """The canvas blurred by a Gaussian of ``sigma`` pixels, as the engine's blur
    effect renders it; the canvas itself at zero."""
    if sigma <= 0:
        return canvas
    return cv2.GaussianBlur(canvas, (0, 0), sigma)


def render_background(fit: BackgroundFit, width: int, height: int) -> np.ndarray:
    """The fitted gradient with its traced layers painted, for previews and tests."""
    canvas = np.ascontiguousarray(
        np.array(_gradient_image(fit, width, height)).round().astype(np.uint8)
    )
    _paint(canvas, fit.layers, float(fit.scale))
    _paint(canvas, fit.detail, 1.0)
    return canvas


# --------------------------------------------------------------------------- fonts


@dataclass(frozen=True)
class FontFile:
    """An installed font file with its family and weight."""

    path: Path
    family: str
    weight: int


@dataclass(frozen=True)
class FontMatch:
    """How a font renders a text reading: size, score, origin, features, spacing and ink box."""

    font: FontFile | None
    size: float
    score: float
    origin_x: float
    origin_y: float
    features: str = ""
    letter_spacing: float = 0.0
    ink: Box | None = None


def font_candidates(families: tuple[str, ...] = FONT_FAMILIES) -> list[FontFile]:
    """Installed upright TTF/OTF files of the candidate families, from fontconfig."""
    if not shutil.which("fc-list"):
        return []
    fonts: list[FontFile] = []
    for line in (
        _run(["fc-list", ":", "family", "style", "file"])
        .decode(errors="replace")
        .splitlines()
    ):
        try:
            file, rest = line.split(":", 1)
            family_part, style_part = rest.split(":style=", 1)
        except ValueError:
            continue
        family = family_part.strip().split(",")[0]
        style = style_part.strip().split(",")[0]
        if family not in families or not file.lower().endswith((".ttf", ".otf")):
            continue
        words = [w.lower() for w in style.replace("-", " ").split()]
        if any(w in ("italic", "oblique") for w in words):
            continue
        if any(w in FONT_WIDTHS and w not in family.lower() for w in words):
            continue
        weight = next((FONT_WEIGHTS[w] for w in words if w in FONT_WEIGHTS), 400)
        fonts.append(FontFile(Path(file.strip()), family, weight))
    unique: dict[tuple[str, int], FontFile] = {}
    for font in sorted(set(fonts), key=lambda f: (f.family, f.weight, str(f.path))):
        unique.setdefault((font.family, font.weight), font)
    return list(unique.values())


def _ink(image: np.ndarray) -> tuple[np.ndarray, Box] | None:
    ys, xs = np.where(image > 0)
    if len(xs) == 0:
        return None
    x0, x1, y0, y1 = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
    return image[y0:y1, x0:x1], Box(
        float(x0), float(y0), float(x1 - x0), float(y1 - y0)
    )


def text_colour(
    crop: np.ndarray, measured: tuple[int, int, int]
) -> tuple[int, int, int]:
    """The ink colour of a text crop, corrected when the measurement names the surround.

    The crop's border is the surround. When the measured colour is that
    surround, the ink is the pixels farthest from it, so their mean is used.
    """
    pixels: np.ndarray = crop.reshape(-1, 3).astype(np.float32)
    border = np.concatenate([crop[0], crop[-1], crop[:, 0], crop[:, -1]]).reshape(-1, 3)
    surround = np.median(border, axis=0)
    if np.abs(np.array(measured, np.float32) - surround).max() > FLAT_DISTANCE:
        return measured
    distance = np.abs(pixels - surround).max(axis=1)
    far = pixels[distance >= max(distance.max() / 2, FLAT_DISTANCE)]
    if len(far) == 0:
        return measured
    return tuple(int(round(v)) for v in far.mean(axis=0))  # type: ignore[return-value]


def text_mask(crop: np.ndarray, colour: tuple[int, int, int]) -> np.ndarray:
    """Binary mask of the glyph pixels: those nearer the text colour than the surround."""
    distance = np.abs(crop.astype(np.float32) - np.array(colour, np.float32)).mean(
        axis=2
    )
    border = np.concatenate(
        [distance[0], distance[-1], distance[:, 0], distance[:, -1]]
    )
    threshold = float(np.median(border)) / 2
    return (distance < max(threshold, 24.0)).astype(np.uint8) * 255


def text_feature_options(text: str) -> tuple[str, ...]:
    """The OpenType feature settings tried for `text`: plain, and tabular figures for numbers."""
    if TEXT_FEATURES_SUPPORTED and sum(c.isdigit() for c in text) >= 2:
        return ("", "tnum")
    return ("",)


def render_text(
    font: FontFile, text: str, size: float, features: str = "", spacing: float = 0.0
) -> np.ndarray:
    """Glyph mask of `text` drawn at the origin; the canvas keeps the side bearings.

    `features` is the scene-render feature list ("tnum, -kern"). A non-zero
    `spacing` is added after every glyph, as the engine does; the glyphs are
    then drawn one at a time, so this preview loses kerning.
    """
    face = ImageFont.truetype(str(font.path), max(1, int(round(size))))
    kw: dict[str, Any] = {}
    if features:
        kw["features"] = [f.strip() for f in features.split(",") if f.strip()]
    if spacing == 0.0:
        _, _, right, bottom = face.getbbox(text, **kw)
        canvas = Image.new("L", (max(1, right + 8), max(1, bottom + 8)), 0)
        ImageDraw.Draw(canvas).text((0, 0), text, font=face, fill=255, **kw)
        return np.array(canvas)
    # Each glyph sits at its advance in the kerned run plus the spacing added
    # after the glyphs before it, so the preview keeps the run's kerning.
    positions = [face.getlength(text[:i], **kw) + i * spacing for i in range(len(text))]
    right, bottom = 0.0, 0
    for ch, px in zip(text, positions):
        _, _, r, b = face.getbbox(ch, **kw)
        right, bottom = max(right, px + r), max(bottom, b)
    canvas = Image.new("L", (max(1, int(math.ceil(right)) + 8), max(1, bottom + 8)), 0)
    draw = ImageDraw.Draw(canvas)
    for ch, px in zip(text, positions):
        draw.text((px, 0), ch, font=face, fill=255, **kw)
    return np.array(canvas)


def _glyphs(
    font: FontFile, text: str, size: float, features: str, spacing: float = 0.0
) -> tuple[np.ndarray, Box] | None:
    """The rendering's ink at half coverage, the threshold `text_mask` applies to the frame."""
    rendered = render_text(font, text, size, features, spacing)
    return _ink((rendered > 127).astype(np.uint8) * 255)


def plausible_text(text: str, box: Box) -> bool:
    """Whether an OCR key can be a real caption rather than a glyph-shaped artefact.

    Printable characters only, two or more alphanumerics including a vowel or
    digit, in a box at least as wide as tall and tall enough to set type in.
    """
    if not text.isprintable():
        # Tabs, newlines and control characters are OCR tooling output, not type.
        return False
    alnum = [c for c in text if c.isalnum()]
    if len(alnum) < 2 or box.h < MIN_TEXT_HEIGHT or box.w < box.h:
        return False
    return any(c.isdigit() or c.lower() in "aeiouy" for c in alnum)


def _overlap(ink: np.ndarray, box: Box, glyphs: np.ndarray) -> float:
    """Intersection over union of the measured ink and a rendering, both at the ink height.

    Both are left aligned on a shared canvas and the rendering keeps its own
    width, so a condensed face cannot pass for a regular one by being
    stretched into the measured box.
    """
    width = max(int(box.w), glyphs.shape[1])
    a = np.zeros((int(box.h), width), np.float32)
    b = np.zeros((int(box.h), width), np.float32)
    scaled = cv2.resize(
        glyphs, (glyphs.shape[1], int(box.h)), interpolation=cv2.INTER_AREA
    )
    a[:, : glyphs.shape[1]] = scaled > 127
    b[:, : int(box.w)] = (
        cv2.resize(ink, (int(box.w), int(box.h)), interpolation=cv2.INTER_AREA) > 127
    )
    union = float(np.maximum(a, b).sum())
    return float((a * b).sum() / union) if union else 0.0


def match_font(
    crop: np.ndarray,
    text: str,
    colour: tuple[int, int, int],
    fonts: list[FontFile],
    features: str | None = None,
) -> FontMatch:
    """Pick the installed font whose rendering of `text` best overlaps the crop's glyph mask.

    The first of `rank_fonts`; without a usable ink or a font, a match with
    no font at a size read from the crop.
    """
    ranked = rank_fonts(crop, text, colour, fonts, features)
    if ranked:
        return ranked[0]
    target = _ink(text_mask(crop, colour))
    if target is None or target[1].h < MIN_TEXT_HEIGHT:
        return FontMatch(None, float(crop.shape[0]) * 0.75, 0.0, 0.0, 0.0)
    return FontMatch(None, target[1].h * 1.3, -1.0, 0.0, 0.0)


def rank_fonts(
    crop: np.ndarray,
    text: str,
    colour: tuple[int, int, int],
    fonts: list[FontFile],
    features: str | None = None,
) -> list[FontMatch]:
    """Every font's best rendering of `text` against the crop's glyph mask, best first.

    Each font is tried with every feature setting of `text_feature_options`
    (or only `features` when given), at its natural setting and with the
    letter spacing that reproduces the measured width, when that spacing lies
    within TEXT_SPACING_LIMIT em; its best setting is kept. Empty when the
    crop shows no ink tall enough to set type in.
    """
    target = _ink(text_mask(crop, colour))
    if target is None or target[1].h < MIN_TEXT_HEIGHT:
        return []
    ink, box = target
    options = text_feature_options(text) if features is None else (features,)
    ranked: list[FontMatch] = []
    for font in fonts:
        best = FontMatch(None, box.h * 1.3, -1.0, 0.0, 0.0)
        for feats in options:
            probe = _glyphs(font, text, 100, feats)
            if probe is None:
                continue
            size = 100.0 * box.h / probe[1].h
            rendered = _glyphs(font, text, size, feats)
            if rendered is None:
                continue
            settings = [(0.0, rendered)]
            if len(text) > 1:
                fitted = round((box.w - rendered[1].w) / (len(text) - 1), 2)
                if fitted and abs(fitted) <= TEXT_SPACING_LIMIT * size:
                    spaced = _glyphs(font, text, size, feats, fitted)
                    if spaced is not None:
                        settings.append((fitted, spaced))
            for spacing, (glyphs, gbox) in settings:
                score = _overlap(ink, box, glyphs)
                if score > best.score:
                    # The text layer origin is the draw origin; the glyph ink
                    # starts gbox.x, gbox.y to the right of and below it.
                    best = FontMatch(
                        font,
                        round(size, 2),
                        round(score, 4),
                        box.x - gbox.x,
                        box.y - gbox.y,
                        feats,
                        spacing,
                        ink=box,
                    )
        if best.font is not None:
            ranked.append(best)
    ranked.sort(key=lambda m: -m.score)
    return ranked


# --------------------------------------------------------------------------- envelopes


@dataclass(frozen=True)
class InkCell:
    """A rectangle of ink inside a text box, as fractions of the box, with its ink share."""

    x: float
    y: float
    w: float
    h: float
    alpha: float


def ink_cells(
    mask: np.ndarray, gap: float, limit: int = STUDY_ENVELOPE_CELLS
) -> list[InkCell]:
    """Split an ink mask into word cells.

    Consecutive inked columns form spans; spans closer than `gap` times the
    height of the inked rows are one cell. Each cell is trimmed to the rows it
    inks and
    carries the ink's share of its area as `alpha`. When more than `limit`
    cells result, the narrowest gaps are closed first until the bound holds.
    An empty mask yields no cells.
    """
    if mask.ndim != 2 or mask.size == 0:
        return []
    height, width = mask.shape
    inked = mask > 0
    columns = np.flatnonzero(inked.any(axis=0))
    if columns.size == 0:
        return []
    line_rows = np.flatnonzero(inked.any(axis=1))
    line_height = int(line_rows[-1]) + 1 - int(line_rows[0])
    breaks = np.flatnonzero(np.diff(columns) > 1)
    starts = np.concatenate(([columns[0]], columns[breaks + 1]))
    ends = np.concatenate((columns[breaks], [columns[-1]]))
    spans: list[list[int]] = [[int(starts[0]), int(ends[0])]]
    for start, end in zip(starts[1:], ends[1:]):
        if start - spans[-1][1] - 1 < gap * line_height:
            spans[-1][1] = int(end)
        else:
            spans.append([int(start), int(end)])
    while len(spans) > limit:
        gaps = [spans[i + 1][0] - spans[i][1] for i in range(len(spans) - 1)]
        i = int(np.argmin(gaps))
        spans[i][1] = spans[i + 1][1]
        del spans[i + 1]
    cells = []
    for start, end in spans:
        block = inked[:, start : end + 1]
        rows = np.flatnonzero(block.any(axis=1))
        top, bottom = int(rows[0]), int(rows[-1]) + 1
        share = float(block[top:bottom].mean())
        cells.append(
            InkCell(
                start / width,
                top / height,
                (end + 1 - start) / width,
                (bottom - top) / height,
                round(min(1.0, max(STUDY_ENVELOPE_MIN_ALPHA, share)), 2),
            )
        )
    return cells


# --------------------------------------------------------------------------- seating


@dataclass(frozen=True)
class TextSeat:
    """Where the engine inks a text asset, measured on its own still."""

    origin_x: float
    origin_y: float
    letter_spacing: float
    width_error: float
    passes: int
    still: np.ndarray = field(
        compare=False, repr=False, default_factory=lambda: np.zeros((0, 0, 3), np.uint8)
    )


def text_still_scene(attrs: JSON, margin: int) -> bytes:
    """A one-layer document drawing the text asset `margin` px into a contrasting frame.

    The frame is black under light type and white under dark type, so the
    ink is the part of the still nearest the text colour. The project blends
    display-encoded values as the recreation does, so the edges match.
    """
    colour = str(attrs["color"]).lstrip("#")
    light = sum(int(colour[i : i + 2], 16) for i in (0, 2, 4)) >= 384
    width = int(attrs["width"]) + 2 * margin
    height = int(attrs["height"]) + 2 * margin
    fields = " ".join(f"{k}={quoteattr(str(v))}" for k, v in attrs.items())
    background = "#000000" if light else "#ffffff"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<scene version="1.1">\n'
        f'  <project width="{width}" height="{height}" fps="30/1" duration="1"'
        f' linearLight="false" background="{background}"/>\n'
        f'  <assets>\n    <text id="seat" {fields}/>\n  </assets>\n'
        "  <composition>\n"
        f'    <layer id="seat-layer" asset="seat" x="{margin}" y="{margin}"'
        ' anchorX="0" anchorY="0"/>\n'
        "  </composition>\n</scene>\n"
    ).encode()


def engine_still(engine: Path, scene_path: Path, png_path: Path) -> np.ndarray:
    """Render the document's first frame to `png_path` and return it as RGB."""
    engine_json(engine, ["render", str(scene_path), "--time", "0", "-o", str(png_path)])
    image = cv2.imread(str(png_path), cv2.IMREAD_COLOR)
    if image is None:
        raise RecreateError(
            "engine_failed", f"scene-render wrote no still at {png_path}"
        )
    png_path.chmod(0o600)
    return cv2.cvtColor(image, cv2.COLOR_BGR2RGB)


def seat_text(
    engine: Path,
    out_dir: Path,
    ident: str,
    attrs: JSON,
    colour: tuple[int, int, int],
    ink: Box,
) -> TextSeat:
    """Seat a text asset so the engine's ink lands on the measured ink.

    The asset is rendered alone through the engine; the still's ink box gives
    the layer origin that puts its top-left corner on `ink`. When the ink is
    wider or narrower than the still's by a pixel or more, the letter spacing
    is refitted over the text's gaps (within TEXT_SPACING_LIMIT em) and one
    confirming still re-measures the origin. At most TEXT_SEAT_PASSES stills
    are rendered; a still with no ink of the text colour is an error.
    """
    seat_dir = out_dir / "seat"
    seat_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    seat_dir.chmod(0o700)
    text = str(attrs["text"])
    size = float(attrs["size"])
    gaps = len(text) - 1
    spacing = float(attrs.get("letterSpacing", 0.0))
    passes = 0
    while True:
        passes += 1
        fields = {k: v for k, v in attrs.items() if k != "letterSpacing"}
        if spacing:
            fields["letterSpacing"] = spacing
        scene_path = seat_dir / f"{ident}.scene.xml"
        scene_path.write_bytes(text_still_scene(fields, TEXT_SEAT_MARGIN))
        scene_path.chmod(0o600)
        still = engine_still(engine, scene_path, seat_dir / f"{ident}.png")
        found = _ink(text_mask(still, colour))
        if found is None:
            raise RecreateError(
                "text_seat", f"{ident}: the engine still shows no ink for {text!r}"
            )
        _, box = found
        error = round(ink.w - box.w, 2)
        fitted = round(spacing + error / gaps, 2) if gaps else spacing
        if (
            passes < TEXT_SEAT_PASSES
            and abs(error) >= 1.0
            and fitted != spacing
            and abs(fitted) <= TEXT_SPACING_LIMIT * size
        ):
            spacing = fitted
            continue
        return TextSeat(
            round(ink.x - (box.x - TEXT_SEAT_MARGIN), 2),
            round(ink.y - (box.y - TEXT_SEAT_MARGIN), 2),
            spacing,
            error,
            passes,
            still,
        )


def text_plate(crop: np.ndarray, colour: tuple[int, int, int]) -> np.ndarray:
    """The crop with its type inpainted away: what lies under the text."""
    mask = cv2.dilate(text_mask(crop, colour), np.ones((3, 3), np.uint8))
    return cv2.inpaint(np.ascontiguousarray(crop), mask, 3, cv2.INPAINT_TELEA)


def still_fidelity(
    crop: np.ndarray,
    still: np.ndarray,
    colour: tuple[int, int, int],
    origin: tuple[float, float],
    sigma: float = 0.0,
) -> float:
    """SSIM of the source crop against the engine's ink composited over the crop's plate.

    The still is a `text_still_scene` render: the text colour over black
    when the type is light and over white when it is dark, so its grey is the
    ink coverage. The layer frame, TEXT_SEAT_MARGIN in, is placed at `origin`
    in crop pixels (rounded to whole pixels, as the still was rendered) and
    blended in the text colour over `text_plate`; what falls outside the crop
    is not scored. A `sigma` softens the coverage by that Gaussian first, as
    a blur effect of that radius on the layer would.
    """
    margin = TEXT_SEAT_MARGIN
    grey = cv2.cvtColor(still, cv2.COLOR_RGB2GRAY).astype(np.float32)
    grey = grey[margin : grey.shape[0] - margin, margin : grey.shape[1] - margin]
    luma = float(np.dot((0.299, 0.587, 0.114), colour))
    if sum(colour) >= 384:
        coverage = grey / max(luma, 1.0)
    else:
        coverage = (255.0 - grey) / max(255.0 - luma, 1.0)
    coverage = soften(np.clip(coverage, 0.0, 1.0), sigma)
    composite: np.ndarray = text_plate(crop, colour).astype(np.float32)
    h, w = composite.shape[:2]
    ox, oy = int(round(origin[0])), int(round(origin[1]))
    x0, y0 = max(0, ox), max(0, oy)
    x1 = min(w, ox + coverage.shape[1])
    y1 = min(h, oy + coverage.shape[0])
    if x1 > x0 and y1 > y0:
        alpha = coverage[y0 - oy : y1 - oy, x0 - ox : x1 - ox][..., None]
        window = composite[y0:y1, x0:x1]
        composite[y0:y1, x0:x1] = (
            window * (1 - alpha) + np.array(colour, np.float32) * alpha
        )
    return ssim_gray(composite.round().astype(np.uint8), crop)


def fit_soften(
    crop: np.ndarray,
    still: np.ndarray,
    colour: tuple[int, int, int],
    origin: tuple[float, float],
    fidelity: float,
) -> tuple[float, JSON]:
    """The sigma of TEXT_SOFTEN_SIGMAS whose softened ink reproduces the crop best.

    `fidelity` is the crisp still's score at `origin`; the sigma is 0.0 when
    no softened composite beats it. The record lists the crisp score first
    and then one per sigma, in order.
    """
    scores = [round(fidelity, 4)]
    best, best_sigma = fidelity, 0.0
    for sigma in TEXT_SOFTEN_SIGMAS:
        scored = still_fidelity(crop, still, colour, origin, sigma)
        scores.append(round(scored, 4))
        if scored > best:
            best, best_sigma = scored, sigma
    return best_sigma, dict(sigma=best_sigma, fidelity=scores)


def fit_origin(
    crop: np.ndarray,
    still: np.ndarray,
    colour: tuple[int, int, int],
    origin: tuple[float, float],
    sigma: float,
    fidelity: float,
) -> tuple[tuple[float, float], JSON]:
    """The whole-pixel nudge of TEXT_NUDGES at which the still reproduces the crop best.

    `fidelity` is the seated still's score at `origin` under `sigma`; the
    nudge is (0, 0) when no neighbour beats it. The record lists the seated
    score first and then one per nudge, in order.
    """
    scores = [round(fidelity, 4)]
    best, best_nudge = fidelity, (0.0, 0.0)
    for dx, dy in TEXT_NUDGES:
        scored = still_fidelity(
            crop, still, colour, (origin[0] + dx, origin[1] + dy), sigma
        )
        scores.append(round(scored, 4))
        if scored > best:
            best, best_nudge = scored, (float(dx), float(dy))
    return best_nudge, dict(dx=best_nudge[0], dy=best_nudge[1], fidelity=scores)


def stem_width(mask: np.ndarray) -> float:
    """The mean stem width of a binary mask, in pixels; 0.0 without ink.

    Four times the mean distance from an inked pixel to the nearest un-inked
    one, less two: exact for a bar of even height (its distances run 1 to
    h/2 and back), close for a glyph's stems.
    """
    inked = mask > 0
    if not inked.any():
        return 0.0
    distance = cv2.distanceTransform(
        inked.astype(np.uint8), cv2.DIST_L2, cv2.DIST_MASK_PRECISE
    )
    return max(0.0, float(4 * distance[inked].mean() - 2))


def weight_gap(
    crop: np.ndarray, still: np.ndarray, colour: tuple[int, int, int]
) -> float:
    """How much thinner the still's stems are than the source crop's, in pixels.

    Positive when the engine's type is lighter than the source's; 0.0 when
    either shows no ink of the text colour.
    """
    source = stem_width(text_mask(crop, colour))
    rendered = stem_width(text_mask(still, colour))
    if source == 0.0 or rendered == 0.0:
        return 0.0
    return round(source - rendered, 2)


# --------------------------------------------------------------------------- plan


@dataclass
class ShotPlan:
    """How one shot is authored (its mode and background) and the fidelity each mode scored."""

    shot: Shot
    mode: str
    background: Background
    native_ssim: float | None = None
    plate_ssim: float | None = None
    camera_ssim: float | None = None
    reason: str = ""
    elements: int = 0


@dataclass
class Plan:
    """The authoring plan: the fidelity target, the passes run, and one ShotPlan per shot."""

    fidelity: float
    passes: int = 0
    shots: list[ShotPlan] = field(default_factory=list)

    def to_json(self) -> JSON:
        """The plan as recorded in recreation.json, with the native share of the interval."""
        native = sum(p.shot.t1 - p.shot.t0 for p in self.shots if p.mode == "native")
        total = sum(p.shot.t1 - p.shot.t0 for p in self.shots)
        return dict(
            fidelity=self.fidelity,
            passes=self.passes,
            native_share=round(native / total, 4) if total else 0.0,
            shots=[
                dict(
                    shot=p.shot.index + 1,
                    t0=p.shot.t0,
                    t1=p.shot.t1,
                    mode=p.mode,
                    background=dict(
                        colour=list(p.background.colour),
                        flat_fraction=round(p.background.flat_fraction, 4),
                    ),
                    native_ssim=p.native_ssim,
                    plate_ssim=p.plate_ssim,
                    camera_ssim=p.camera_ssim,
                    elements=p.elements,
                    reason=p.reason,
                )
                for p in self.shots
            ],
        )


def camera_moves(keys: list[CameraKey]) -> bool:
    """True when any key departs from identity beyond the camera's noise thresholds."""
    return any(
        abs(k.scale - 1) > 0.002
        or abs(k.rotation) > 0.05
        or abs(k.tx) > 1
        or abs(k.ty) > 1
        for k in keys
    )


def interpolate_camera(keys: list[CameraKey], t: float) -> CameraKey:
    """The camera at instant t, linear between keys; identity when there are none."""
    if not keys:
        return CameraKey(t, 1.0, 0.0, 0.0, 0.0)
    ts = [k.t for k in keys]
    return CameraKey(
        t,
        float(np.interp(t, ts, [k.scale for k in keys])),
        float(np.interp(t, ts, [k.rotation for k in keys])),
        float(np.interp(t, ts, [k.tx for k in keys])),
        float(np.interp(t, ts, [k.ty for k in keys])),
    )


def warp(plate: np.ndarray, cam: CameraKey) -> np.ndarray:
    """Apply a measured similarity (scale about the origin, then translate) to a plate."""
    h, w = plate.shape[:2]
    angle = math.radians(cam.rotation)
    a, b = cam.scale * math.cos(angle), cam.scale * math.sin(angle)
    matrix = np.float32([[a, -b, cam.tx], [b, a, cam.ty]])
    return cv2.warpAffine(
        plate, matrix, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT
    )


def plate_fidelity(
    evidence: Evidence, shot: Shot, reals: dict[float, np.ndarray]
) -> tuple[float, float]:
    """Mean SSIM of the shot's first frame, still and camera-warped, against the real frames."""
    plate = (
        reals[shot.t0]
        if shot.t0 in reals
        else frame_at(evidence.source, evidence.start + shot.t0)
    )
    keys = evidence.cameras.get(shot.index, [])
    still, moved = [], []
    for t, real in reals.items():
        still.append(ssim_gray(plate, real))
        moved.append(
            ssim_gray(warp(plate, interpolate_camera(keys, t)), real)
            if camera_moves(keys)
            else still[-1]
        )
    return float(np.mean(still)), float(np.mean(moved))


# --------------------------------------------------------------------------- text runs


@dataclass(frozen=True)
class TextRun:
    """One string shown over [t0, t1) at a box: what a text layer is authored from."""

    t0: float
    t1: float
    text: str
    box: Box


COUNTER_RE = re.compile(
    r"^(?P<prefix>[^\d]*)(?P<number>\d[\d,]*(?:\.(?P<decimals>\d+))?)(?P<suffix>[^\d]*)$"
)


def _words(text: str) -> set[str]:
    return set(text.split())


def counter_values(
    keys: tuple[TextKey, ...],
) -> tuple[list[float], str, str, int, bool] | None:
    """The numbers of a counter track with their shared prefix, suffix, decimals and grouping.

    None unless every key is one number in the same prefix and suffix, at
    least two distinct values appear and they change monotonically.
    """
    values, decimals, affixes, grouped = [], set(), set(), False
    for key in keys:
        m = COUNTER_RE.match(key.text.strip())
        if m is None:
            return None
        number = m.group("number")
        grouped = grouped or "," in number
        try:
            values.append(float(number.replace(",", "")))
        except ValueError:
            return None
        decimals.add(len(m.group("decimals") or ""))
        affixes.add((m.group("prefix"), m.group("suffix")))
    if len(decimals) != 1 or len(affixes) != 1 or len(set(values)) < 2:
        return None
    steps = [b - a for a, b in zip(values, values[1:])]
    if not (all(d >= 0 for d in steps) or all(d <= 0 for d in steps)):
        return None
    ((prefix, suffix),) = affixes
    return values, prefix, suffix, decimals.pop(), grouped


def _format_counter(
    value: float, prefix: str, suffix: str, decimals: int, grouped: bool
) -> str:
    body = f"{value:,.{decimals}f}" if grouped else f"{value:.{decimals}f}"
    return f"{prefix}{body}{suffix}"


def text_runs(track: TextTrack, frame_seconds: float) -> list[TextRun]:
    """Author-ready runs of a text track: merged OCR variants, or an interpolated counter.

    Keys whose words are a subset of a neighbouring key's words are dropouts of
    the same caption and join its run under the longest reading. A counter
    track (one number per key, changing monotonically) is interpolated per
    source frame between its keys; the number of runs is bounded by
    MAX_TEXT_LAYERS, thinning evenly when the frames exceed it.
    """
    keys = tuple(k for k in track.keys if k.text.strip())
    if not keys:
        return []
    counter = counter_values(keys)
    if counter is not None:
        values, prefix, suffix, decimals, grouped = counter
        runs: list[TextRun] = []
        for i, key in enumerate(keys):
            if i + 1 < len(keys) and values[i + 1] != values[i]:
                nxt = keys[i + 1]
                frames = max(1, int(round((nxt.t - key.t) / frame_seconds)))
                for f in range(frames):
                    t = key.t + f * frame_seconds
                    value = values[i] + (values[i + 1] - values[i]) * f / frames
                    runs.append(
                        TextRun(
                            t,
                            min(t + frame_seconds, nxt.t),
                            _format_counter(value, prefix, suffix, decimals, grouped),
                            key.box,
                        )
                    )
            else:
                text = _format_counter(values[i], prefix, suffix, decimals, grouped)
                if runs and runs[-1].text == text:
                    runs[-1] = TextRun(runs[-1].t0, track.t1, text, runs[-1].box)
                else:
                    end = keys[i + 1].t if i + 1 < len(keys) else track.t1
                    runs.append(TextRun(key.t, end, text, key.box))
        if len(runs) > MAX_TEXT_LAYERS:
            stride = math.ceil(len(runs) / MAX_TEXT_LAYERS)
            kept = runs[::stride]
            runs = [
                TextRun(a.t0, b.t0, a.text, a.box) for a, b in zip(kept, kept[1:])
            ] + [TextRun(kept[-1].t0, runs[-1].t1, kept[-1].text, kept[-1].box)]
        return runs
    groups: list[list[TextKey]] = []
    for key in keys:
        if groups:
            canon = max(groups[-1], key=lambda k: len(k.text.strip()))
            a, b = _words(key.text), _words(canon.text)
            if a <= b or b <= a:
                groups[-1].append(key)
                continue
        groups.append([key])
    runs = []
    for g, group in enumerate(groups):
        canon = max(group, key=lambda k: len(k.text.strip()))
        end = groups[g + 1][0].t if g + 1 < len(groups) else track.t1
        runs.append(TextRun(group[0].t, end, canon.text.strip(), canon.box))
    return runs


# --------------------------------------------------------------------------- authoring


def _hex(colour: tuple[int, int, int], alpha: float | None = None) -> str:
    rgb = "#%02x%02x%02x" % colour
    return rgb if alpha is None else rgb + "%02x" % int(round(alpha * 255))


def _snap(
    t0: float, t1: float, shot: Shot, head: bool = True, tail: bool = True
) -> tuple[float, float]:
    """Clamp an interval to its shot, pulling an edge near a cut onto the cut.

    Measurement samples lag a cut by up to SNAP_SECONDS, so an element seen
    just after one starts at it. `head`/`tail` are false for a boundary
    between two runs of one track, which is a real change, not a lag.
    """
    if head and t0 - shot.t0 < SNAP_SECONDS:
        t0 = shot.t0
    if tail and shot.t1 - t1 < SNAP_SECONDS:
        t1 = shot.t1
    return max(t0, shot.t0), min(max(t1, t0 + 1e-3), shot.t1)


def _animate(node: Any, prop: str, keys: list[tuple[float, float]]) -> None:
    values = {round(v, 3) for _, v in keys}
    if len(keys) < 2 or len(values) == 1:
        return
    track = node.add_animate(property=prop, defaultInterpolation="linear")
    for t, v in keys:
        track.add_key(time=round(t, 4), value=str(round(v, 3)))


def _polygon_path(points: tuple[tuple[float, float], ...], origin: Box) -> str:
    """A closed path of the polygon vertices in the shape's own box coordinates."""
    moves = []
    for i, (x, y) in enumerate(points):
        px, py = _num(x - origin.x), _num(y - origin.y)
        moves.append(f"{'M' if i == 0 else 'L'}{px} {py}")
    return " ".join(moves) + " Z"


def _num(value: float) -> str:
    rounded = round(value, 2)
    return str(int(rounded)) if rounded == int(rounded) else str(rounded)


# A polygon vertex this close to a box corner, in pixels or as a share of the
# shorter side, is a traced rectangle corner, not a shape of its own.
CORNER_TOLERANCE_PX = 3.0
CORNER_TOLERANCE_SHARE = 0.02


def _is_rectangle(points: tuple[tuple[float, float], ...], box: Box) -> bool:
    """Four vertices, one within tolerance of each corner of the box."""
    if len(points) != 4:
        return False
    tolerance = max(CORNER_TOLERANCE_PX, CORNER_TOLERANCE_SHARE * min(box.w, box.h))
    corners = [
        (box.x, box.y),
        (box.x + box.w, box.y),
        (box.x + box.w, box.y + box.h),
        (box.x, box.y + box.h),
    ]
    for cx, cy in corners:
        if not any(
            abs(x - cx) <= tolerance and abs(y - cy) <= tolerance for x, y in points
        ):
            return False
    return True


def _resizes(track: Track) -> bool:
    """Whether the track's boxes change size between keys (a path cannot scale)."""
    first = track.keys[0].box
    return any(
        abs(k.box.w - first.w) > 0.5 or abs(k.box.h - first.h) > 0.5
        for k in track.keys[1:]
    )


def shape_attributes(track: Track, box: Box) -> dict[str, Any]:
    """The scene-render primitive for a measured shape: its kind, corner radius,
    polygon path and inside stroke. Without geometry the shape is a rectangle.
    A polygon is a static outline, so one whose vertices sit on the box corners,
    or whose box changes size over the track, is authored as a rect instead:
    measure traces near-rectangles as polygons within a pixel or two of the
    box, and a path would freeze a bar that grows."""
    attrs: dict[str, Any] = dict(
        shape="rect",
        x=round(box.x, 2),
        y=round(box.y, 2),
        width=round(box.w, 2),
        height=round(box.h, 2),
    )
    geometry = track.geometry
    if geometry is not None and geometry.kind == "rounded_rectangle":
        attrs["shape"] = "rounded-rect"
        attrs["radius"] = min(geometry.radius, box.w / 2, box.h / 2)
    elif geometry is not None and geometry.kind == "ellipse":
        attrs["shape"] = "ellipse"
    elif (
        geometry is not None
        and geometry.kind == "polygon"
        and not _is_rectangle(geometry.points, box)
        and not _resizes(track)
    ):
        attrs["shape"] = "path"
        attrs["path"] = _polygon_path(geometry.points, box)
        attrs["fillRule"] = "nonzero"
    if track.stroke is not None and track.stroke.width > 0:
        attrs["stroke"] = _hex(track.stroke.colour)
        attrs["strokeWidth"] = _num(track.stroke.width)
        attrs["strokePosition"] = "inside"
    return attrs


@dataclass(frozen=True)
class Candidate:
    """A font for a text track: the probed reading it matched best, and how."""

    key: TextKey
    colour: tuple[int, int, int]
    match: FontMatch


@dataclass(frozen=True)
class TrackFont:
    """The ranked font candidates of a track, best preview overlap first."""

    candidates: list[Candidate]
    probed: int

    @property
    def best(self) -> Candidate:
        """The first-ranked candidate."""
        return self.candidates[0]


class Author:
    """Build one scene document from evidence and a plan with the sr_core SDK."""

    def __init__(
        self,
        evidence: Evidence,
        out_dir: Path,
        fonts: list[FontFile] | None = None,
        allow_raster: bool = False,
        engine: Path | None = None,
    ) -> None:
        self.ev = evidence
        self.out = out_dir
        self.assets_dir = out_dir / "assets"
        self.fonts = font_candidates() if fonts is None else fonts
        self.allow_raster = allow_raster
        # With an engine, text layers are seated on its stills (seat_text);
        # without one they sit at the PIL preview's glyph box.
        self.engine = engine
        self.raster_assets = 0
        self.font_matches: list[JSON] = []
        self._frames: dict[float, np.ndarray] = {}
        self._paints: Any = None
        self._effects: Any = None
        self._scene: Any = None

    def _paint_root(self) -> Any:
        if self._paints is None:
            self._paints = self._scene.add_paints()
        return self._paints

    def _effect_root(self) -> Any:
        if self._effects is None:
            self._effects = self._scene.add_effects()
        return self._effects

    def frame(self, t: float) -> np.ndarray:
        """The source frame at instant t of the interval, decoded once and cached."""
        key = round(t, 4)
        if key not in self._frames:
            self._frames[key] = frame_at(self.ev.source, self.ev.start + t)
        return self._frames[key]

    def _segment_instants(self, shot: Shot, segment: BackgroundSegment) -> list[float]:
        """The instants verify samples inside a segment and outside the shot's
        transitions (frames during a dissolve or wipe are blends of two
        backgrounds) and off the shot's inverted frames (a flash is the
        picture inverted, authored over it, not evidence of its colours). The
        instants are rounded to the millisecond, so the bounds allow half a
        frame: the cut instant of a shot starting at 12.2833 is 12.283."""
        slack = self.ev.frame_seconds / 2
        return [
            t
            for t in sample_times(shot, frame_seconds=self.ev.frame_seconds)
            if segment.start - slack <= t <= segment.end + slack
            and not any(tr.t0 - slack < t < tr.t1 + slack for tr in shot.transitions)
            and not decodes_inverted(t, shot, self.ev.frame_seconds)
        ]

    def representative_instant(self, shot: Shot, segment: BackgroundSegment) -> float:
        """The instant whose frame stands for the segment: the medoid, by mean
        absolute grey difference at reduced resolution, of the segment's sampled
        instants and `segment.sample`, the earliest on a tie. A cut can land on
        a one-frame remnant of the previous shot, so the first frame alone is
        not evidence of what the segment shows; with fewer than three instants
        there is no majority and the sampled instant stands. A shot with camera
        motion keeps it too: its camera keyframes map the shot's first frame
        onto every later one, so the background has to be that frame."""
        if camera_moves(self.ev.cameras.get(shot.index, [])):
            return segment.sample
        times = sorted({segment.sample, *self._segment_instants(shot, segment)})
        if len(times) < 3:
            return segment.sample
        greys = [
            cv2.resize(
                cv2.cvtColor(self.frame(t), cv2.COLOR_RGB2GRAY),
                (64, 36),
                interpolation=cv2.INTER_AREA,
            ).astype(np.float32)
            for t in times
        ]
        totals = [sum(float(np.abs(g - h).mean()) for h in greys) for g in greys]
        return times[min(range(len(times)), key=lambda i: (totals[i], times[i]))]

    def segment_frame(self, shot: Shot, segment: BackgroundSegment) -> np.ndarray:
        """The frame a segment's background is measured from, with the
        translucent panels on screen at that instant removed, so the plate
        under a panel is traced and the panel is painted over it once."""
        t = self.representative_instant(shot, segment)
        visible = [o for o in self.ev.overlays if o.t0 - 1e-6 <= t < o.t1]
        return uncomposite(self.frame(t), visible)

    def _segment_background(
        self,
        planned: Background | None,
        shot: Shot,
        segment: BackgroundSegment,
        exclude: list[Box],
    ) -> Background:
        """The background of one segment, measured from its representative frame,
        its flat stand-in chosen against the instants verify samples inside the
        segment (the representative frame when none falls inside). The planned
        background keeps its colour and flatness, which decided the shot's
        mode; only the stand-in is re-chosen."""
        frames = [self.frame(t) for t in self._segment_instants(shot, segment)] or [
            self.segment_frame(shot, segment)
        ]
        if planned is None:
            return background(
                self.segment_frame(shot, segment), exclude, against=frames
            )
        candidates = (planned.colour,) + (
            (planned.mean,) if planned.mean is not None else ()
        )
        return dataclasses.replace(planned, stand_in=choose_fill(candidates, frames))

    def _write_image(self, name: str, image: np.ndarray) -> tuple[Path, str]:
        self.assets_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.assets_dir / name
        Image.fromarray(image, "RGBA" if image.shape[2] == 4 else "RGB").save(path)
        path.chmod(0o600)
        return path, _sha256(path)

    def build(self, plan: Plan) -> bytes:
        """Author the scene for a plan and return the serialized scene document."""
        try:
            from sr_core.scene import Scene
        except ImportError as exc:  # pragma: no cover - environment without the SDK
            raise RecreateError(
                "sdk_missing", f"sr_core is not installed: {exc}"
            ) from exc
        ev = self.ev
        allow_source = ev.rights != "third-party"
        raster_modes = [p.mode for p in plan.shots if p.mode != "native"]
        if raster_modes and not self.allow_raster:
            raise RecreateError(
                "invalid_plan",
                f"procedural recreation cannot author raster modes {sorted(set(raster_modes))}; pass allow_raster",
            )
        self.raster_assets = 0
        self._paints = None
        self._effects = None
        scene = Scene(version="auto")
        self._scene = scene
        # measure fits panel alpha and colour, sprite edges and the gradient
        # medians in display-encoded values, the space the source itself was
        # composited in. scene-render blends in linear light unless told
        # otherwise, which lightens every translucent edge (argon's panel
        # rendered at 98 where the fit predicts 64), so the project blends
        # encoded values and gradients interpolate in sRGB.
        scene.add_project(
            width=ev.width,
            height=ev.height,
            fps=ev.fps,
            duration=round(ev.duration, 6),
            background="#000000",
            linearLight=False,
        )
        meta = scene.add_metadata()
        meta.add_meta(
            name="generator",
            value="video-rea recreate (sr_core SDK); model Claude Fable 5.1 wrote the tool, no model ran here",
        )
        meta.add_meta(
            name="source",
            value=f"{ev.source.name} interval={ev.start:.3f}-{ev.end:.3f} rights={ev.rights}",
        )
        assets = scene.add_assets()
        comp = scene.add_composition()
        needs_footage = allow_source and any(p.mode == "footage" for p in plan.shots)
        if needs_footage:
            self.raster_assets += 1
            assets.add_video(
                id="footage",
                src=str(ev.source.resolve()),
                width=ev.width,
                height=ev.height,
                fps=ev.fps,
                duration=round(ev.source_duration, 6),
                hasAudio=ev.has_audio,
                sha256=_sha256(ev.source),
            )
        self.font_matches = []
        for p in plan.shots:
            shot = p.shot
            prefix = f"s{shot.index + 1}"
            if p.mode == "footage":
                comp.add_layer(
                    id=f"{prefix}-footage",
                    name=f"shot {shot.index + 1} footage {shot.t0:.3f}-{shot.t1:.3f}",
                    asset="footage",
                    start=round(shot.t0, 4),
                    end=round(shot.t1, 4),
                    clipIn=round(ev.start + shot.t0, 4),
                    clipOut=round(ev.start + shot.t1, 4),
                    mute=True,
                )
                p.elements = 1
                continue
            if p.mode in ("plate", "plate+camera"):
                path, sha = self._write_image(
                    f"{prefix}-plate.png", self.frame(shot.t0)
                )
                self.raster_assets += 1
                assets.add_image(
                    id=f"{prefix}-plate",
                    src=str(path.resolve()),
                    width=ev.width,
                    height=ev.height,
                    sha256=sha,
                )
                layer = comp.add_layer(
                    id=f"{prefix}-plate-layer",
                    name=f"shot {shot.index + 1} {p.mode} {shot.t0:.3f}-{shot.t1:.3f}",
                    asset=f"{prefix}-plate",
                    start=round(shot.t0, 4),
                    end=round(shot.t1, 4),
                    x=0,
                    y=0,
                    anchorX=0,
                    anchorY=0,
                )
                if p.mode == "plate+camera":
                    self._camera(layer, shot)
                p.elements = 1
                continue
            p.elements = self._native(assets, comp, shot, p, prefix)
        if allow_source and ev.has_audio:
            wav = self._audio()
            assets.add_audio(
                id="voice",
                src=str(wav.resolve()),
                duration=round(ev.duration, 6),
                sampleRate=48000,
                channels=2,
            )
            scene.add_audioMix().add_audioTrack(
                id="voice-track", asset="voice", start=0, role="dialogue"
            )
        if allow_source and ev.transcript:
            # Study mode (third-party) exports no source text, so no transcript cues.
            track = scene.add_captions().add_captionTrack(
                id="transcript", language="en", preset="classic", mode="sidecar"
            )
            for i, seg in enumerate(ev.transcript):
                t1 = min(seg.t1, ev.duration)
                if t1 <= seg.t0 or not seg.text.strip():
                    continue
                track.add_cue(
                    start=round(seg.t0, 3), end=round(t1, 3), text=seg.text.strip()
                )
        output = dict(
            id="main",
            path=str((self.out / "recreate.mp4").resolve()),
            codec="h264",
            container="mp4",
            crf=18,
        )
        if allow_source and ev.has_audio:
            output["audioTracks"] = "voice-track"
        scene.add_output(**output)
        findings = scene.check(schema=True)
        errors = [
            str(f)
            for f in findings
            if getattr(f, "severity", "error") in ("error", "fatal")
        ]
        if errors:
            raise RecreateError(
                "scene_rejected",
                "SDK check rejected the scene: " + "; ".join(errors)[:1500],
            )
        return bytes(scene.to_bytes(layout="pretty"))

    def _audio(self) -> Path:
        self.assets_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        wav = self.assets_dir / "audio.wav"
        _run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-ss",
                f"{self.ev.start:.6f}",
                "-t",
                f"{self.ev.duration:.6f}",
                "-i",
                str(self.ev.source),
                "-vn",
                "-ac",
                "2",
                "-ar",
                "48000",
                "-c:a",
                "pcm_s16le",
                str(wav),
            ]
        )
        wav.chmod(0o600)
        return wav

    def _camera(self, node: Any, shot: Shot) -> None:
        keys = self.ev.cameras.get(shot.index, [])
        if not camera_moves(keys):
            return
        _animate(node, "scaleX", [(k.t, k.scale) for k in keys])
        _animate(node, "scaleY", [(k.t, k.scale) for k in keys])
        _animate(node, "x", [(k.t, k.tx) for k in keys])
        _animate(node, "y", [(k.t, k.ty) for k in keys])
        _animate(node, "rotation", [(k.t, k.rotation) for k in keys])

    def _native(
        self, assets: Any, comp: Any, shot: Shot, p: ShotPlan, prefix: str
    ) -> int:
        ev = self.ev
        keys = ev.cameras.get(shot.index, [])
        # Only the background rides the camera. Panels, shapes, sprites and
        # text are measured as frame pixels, so they sit in the composition
        # itself, above the camera group, and stay where the source shows them.
        parent = comp
        if camera_moves(keys):
            parent = comp.add_group(
                id=f"{prefix}-camera",
                name=f"shot {shot.index + 1} camera",
                start=round(shot.t0, 4),
                end=round(shot.t1, 4),
                x=0,
                y=0,
                anchorX=0,
                anchorY=0,
            )
            self._camera(parent, shot)
        count = 0
        exclude = background_exclusions(ev, shot)
        for k, segment in enumerate(background_segments(shot, ev.frame_seconds)):
            suffix = "" if k == 0 else str(k + 1)
            bg_id = f"{prefix}-bg{suffix}"
            bg = self._segment_background(
                p.background if k == 0 else None, shot, segment, exclude
            )
            holder = parent
            start, end = round(segment.start, 4), round(segment.end, 4)
            if segment.fade is not None:
                # The background after a measured dissolve or wipe fades in
                # over the transition above the background before it, keyed
                # at the measured progress of the transition when the shot's
                # frame scores give one (the ai0 dissolve measured as 10.5-10.9
                # s happens in 0.15 s around 10.7 s), linearly otherwise.
                holder = parent.add_group(
                    id=f"{bg_id}-fade",
                    name=f"background crossfade ({segment.fade.kind})",
                    start=start,
                    end=end,
                    x=0,
                    y=0,
                    anchorX=0,
                    anchorY=0,
                )
                _animate(
                    holder,
                    "opacity",
                    list(segment.fade.progress)
                    or [(segment.fade.t0, 0.0), (segment.fade.t1, 1.0)],
                )
            if bg.flat or ev.rights == "third-party":
                holder.add_shape(
                    id=bg_id,
                    name="background",
                    shape="rect",
                    x=0,
                    y=0,
                    width=ev.width,
                    height=ev.height,
                    fill=_hex(bg.fill),
                    start=start,
                    end=end,
                )
            elif not self.allow_raster:
                count += self._gradient(holder, bg_id, exclude, shot, segment) - 1
            else:
                plate = f"{prefix}-plate{suffix}"
                path, sha = self._write_image(
                    f"{plate}.png", self.segment_frame(shot, segment)
                )
                self.raster_assets += 1
                assets.add_image(
                    id=plate,
                    src=str(path.resolve()),
                    width=ev.width,
                    height=ev.height,
                    sha256=sha,
                )
                holder.add_layer(
                    id=f"{plate}-layer",
                    name="photographic background plate",
                    asset=plate,
                    start=start,
                    end=end,
                    x=0,
                    y=0,
                    anchorX=0,
                    anchorY=0,
                )
            count += 1
        for j, o in enumerate(ev.overlays):
            if not (shot.t0 - 1e-6 <= o.t0 < shot.t1):
                continue
            t0, t1 = _snap(o.t0, o.t1, shot)
            comp.add_shape(
                id=f"{prefix}-overlay{j + 1}",
                name="measured panel",
                shape="rect",
                x=round(o.box.x, 2),
                y=round(o.box.y, 2),
                width=round(o.box.w, 2),
                height=round(o.box.h, 2),
                fill=_hex(o.colour, o.alpha),
                start=round(t0, 4),
                end=round(t1, 4),
            )
            count += 1
        for j, track in enumerate(ev.tracks):
            if not (shot.t0 - 1e-6 <= track.t0 < shot.t1):
                continue
            keys_ = downsample_keys(track.keys)
            t0, t1 = _snap(track.t0, track.t1 + ev.frame_seconds, shot)
            first = keys_[0].box
            if track.kind == "shape":
                attrs = shape_attributes(track, first)
                ident = f"{prefix}-shape{j + 1}"
                textured = (
                    self._textured_fit(track)
                    if track.fill == "textured" and ev.rights != "third-party"
                    else None
                )
                node = comp.add_shape(
                    id=ident,
                    name="measured shape",
                    fill=self._fit_paint(ident, textured[0])
                    if textured
                    else _hex(track.colour),
                    start=round(t0, 4),
                    end=round(t1, 4),
                    **attrs,
                )
                if textured:
                    # After the shape, so the traced layers paint over its
                    # gradient, inside a group clipped to the panel's box that
                    # moves and resizes with it: a curtain whose bottom rises
                    # must not leave its texture hanging below the shape.
                    clip = comp.add_group(
                        id=f"{ident}-clip",
                        name="panel texture (clipped to the panel)",
                        start=round(t0, 4),
                        end=round(t1, 4),
                        x=round(first.x, 2),
                        y=round(first.y, 2),
                        width=round(first.w, 2),
                        height=round(first.h, 2),
                        anchorX=0,
                        anchorY=0,
                        clip=True,
                    )
                    for prop in ("x", "y", "width", "height"):
                        _animate(
                            clip, prop, [(k.t, getattr(k.box, prop[0])) for k in keys_]
                        )
                    _, traced = self._fit_layers(
                        clip,
                        ident,
                        "panel texture",
                        textured[0],
                        (0.0, 0.0),
                        textured[1],
                        round(t0, 4),
                        round(t1, 4),
                    )
                    count += traced
                if attrs["shape"] == "path":
                    # A traced polygon is its outline; moving it is the only
                    # animation its vertices support.
                    _animate(node, "x", [(k.t, k.box.x) for k in keys_])
                    _animate(node, "y", [(k.t, k.box.y) for k in keys_])
                else:
                    _animate(node, "x", [(k.t, k.box.x) for k in keys_])
                    _animate(node, "y", [(k.t, k.box.y) for k in keys_])
                    _animate(node, "width", [(k.t, k.box.w) for k in keys_])
                    _animate(node, "height", [(k.t, k.box.h) for k in keys_])
            else:
                if ev.rights == "third-party":
                    alpha = (
                        STUDY_SPRITE_ALPHA
                        if track.occupancy is None
                        else max(STUDY_ENVELOPE_MIN_ALPHA, track.occupancy)
                    )
                    share = STUDY_ENVELOPE_FEATHER * (1.0 - (track.uniform or 0.0))
                    effects: dict[str, str] = {}
                    if share > 0:
                        feather = self._effect_root().add_effect(
                            id=f"{prefix}-sprite{j + 1}-feather",
                            type="blur",
                            radius=round(share * min(first.w, first.h), 3),
                        )
                        _animate(
                            feather,
                            "radius",
                            [(k.t, share * min(k.box.w, k.box.h)) for k in keys_],
                        )
                        effects["effects"] = f"{prefix}-sprite{j + 1}-feather"
                    node = comp.add_shape(
                        id=f"{prefix}-sprite{j + 1}",
                        name="sprite envelope (study mode: no source pixels)",
                        shape="rect",
                        x=round(first.x, 2),
                        y=round(first.y, 2),
                        width=round(first.w, 2),
                        height=round(first.h, 2),
                        fill=_hex(track.colour, round(alpha, 4)),
                        start=round(t0, 4),
                        end=round(t1, 4),
                        **effects,
                    )
                    _animate(node, "x", [(k.t, k.box.x) for k in keys_])
                    _animate(node, "y", [(k.t, k.box.y) for k in keys_])
                    _animate(node, "width", [(k.t, k.box.w) for k in keys_])
                    _animate(node, "height", [(k.t, k.box.h) for k in keys_])
                    count += 1
                    continue
                ref = max(track.keys, key=lambda k: k.box.w * k.box.h)
                image = cutout(self.frame(ref.t), ref.box, bg)
                if not self.allow_raster:
                    self._vector_sprite(
                        comp, f"{prefix}-sprite{j + 1}", track, keys_, image, t0, t1
                    )
                    count += 1
                    continue
                path, sha = self._write_image(f"{prefix}-sprite{j + 1}.png", image)
                self.raster_assets += 1
                assets.add_image(
                    id=f"{prefix}-sprite{j + 1}",
                    src=str(path.resolve()),
                    width=image.shape[1],
                    height=image.shape[0],
                    sha256=sha,
                )
                node = comp.add_layer(
                    id=f"{prefix}-sprite{j + 1}-layer",
                    name="cut-out sprite",
                    asset=f"{prefix}-sprite{j + 1}",
                    start=round(t0, 4),
                    end=round(t1, 4),
                    x=round(first.x, 2),
                    y=round(first.y, 2),
                    anchorX=0,
                    anchorY=0,
                )
                _animate(node, "x", [(k.t, k.box.x) for k in keys_])
                _animate(node, "y", [(k.t, k.box.y) for k in keys_])
                _animate(
                    node, "scaleX", [(k.t, k.box.w / image.shape[1]) for k in keys_]
                )
                _animate(
                    node, "scaleY", [(k.t, k.box.h / image.shape[0]) for k in keys_]
                )
            count += 1
        for j, text in enumerate(ev.texts):
            if not (shot.t0 - 1e-6 <= text.t0 < shot.t1):
                continue
            count += self._text(assets, comp, shot, text, f"{prefix}-text{j + 1}")
        # A negative frame is the shot's own picture with every colour
        # inverted, not a second background: a full-frame white rectangle in
        # difference blend over the inverted frames, last in the shot so it
        # inverts everything the shot draws (study mode included: it draws
        # no pixel of the source).
        for i, inversion in enumerate(shot.inversions):
            comp.add_shape(
                id=f"{prefix}-invert{i + 1}",
                name=f"inverted frames (lighting flash, mae {inversion.mae:.3g})",
                shape="rect",
                x=0,
                y=0,
                width=ev.width,
                height=ev.height,
                fill="#ffffff",
                blend="difference",
                start=round(inversion.t0, 4),
                end=round(inversion.t1, 4),
            )
            count += 1
        return count

    def _gradient(
        self,
        parent: Any,
        bg_id: str,
        exclude: list[Box],
        shot: Shot,
        segment: BackgroundSegment,
    ) -> int:
        """A textured background as a fitted gradient paint plus traced colour layers."""
        ev = self.ev
        start, end = round(segment.start, 4), round(segment.end, 4)
        fit = procedural_background(self.segment_frame(shot, segment), exclude)
        parent.add_shape(
            id=bg_id,
            name="procedural background",
            shape="rect",
            x=0,
            y=0,
            width=ev.width,
            height=ev.height,
            fill=self._fit_paint(bg_id, fit),
            start=start,
            end=end,
        )
        _, count = self._fit_layers(
            parent,
            bg_id,
            "background",
            fit,
            (0.0, 0.0),
            (ev.width, ev.height),
            start,
            end,
        )
        return count + 1

    def _fit_paint(self, ident: str, fit: BackgroundFit) -> str:
        """The fitted gradient as a paint `<ident>-paint`; the fill that uses it."""
        vector = (
            dict(x1=0, y1=0, x2=0, y2=1)
            if fit.axis == "y"
            else dict(x1=0, y1=0, x2=1, y2=0)
        )
        gradient = self._paint_root().add_linearGradient(
            id=f"{ident}-paint", interpolationSpace="srgb", **vector
        )
        for offset, colour in fit.stops:
            gradient.add_stop(offset=offset, color=_hex(colour))
        return f"url(#{ident}-paint)"

    def _fit_layers(
        self,
        parent: Any,
        ident: str,
        what: str,
        fit: BackgroundFit,
        origin: tuple[float, float],
        size: tuple[int, int],
        start: float,
        end: float,
    ) -> tuple[list[Any], int]:
        """The fit's traced layers and detail as groups at `origin` in frame pixels.

        The colour layers were traced at 1/scale resolution over a `size`
        frame, so their group is scaled up and softened by BACKGROUND_SOFTEN;
        the detail layers are in frame pixels, so their group is not scaled,
        and kept crisper than the layers it corrects (its alphas were fitted
        over the softened layers). The groups are returned for the caller to
        animate, with the count of shapes added.
        """
        groups: list[Any] = []
        count = 0
        x, y = round(origin[0], 2), round(origin[1], 2)
        if fit.layers:
            width, height = size[0] // fit.scale, size[1] // fit.scale
            self._effect_root().add_effect(
                id=f"{ident}-soften", type="blur", radius=BACKGROUND_SOFTEN
            )
            group = parent.add_group(
                id=f"{ident}-layers",
                name=f"{what} layers (traced at reduced resolution)",
                start=start,
                end=end,
                x=x,
                y=y,
                anchorX=0,
                anchorY=0,
                scaleX=fit.scale,
                scaleY=fit.scale,
                effects=f"{ident}-soften",
            )
            for i, layer in enumerate(fit.layers):
                group.add_shape(
                    id=f"{ident}-layer{i + 1}",
                    name=f"{what} layer",
                    shape="path",
                    path=layer.path,
                    fillRule="evenodd",
                    x=0,
                    y=0,
                    width=width,
                    height=height,
                    fill=_hex(layer.colour),
                    start=start,
                    end=end,
                )
            groups.append(group)
            count += len(fit.layers)
        if fit.detail:
            self._effect_root().add_effect(
                id=f"{ident}-soften-detail", type="blur", radius=DETAIL_SOFTEN
            )
            detail = parent.add_group(
                id=f"{ident}-detail",
                name=f"{what} detail (translucent luminance layers)",
                start=start,
                end=end,
                x=x,
                y=y,
                anchorX=0,
                anchorY=0,
                effects=f"{ident}-soften-detail",
            )
            for i, layer in enumerate(fit.detail):
                detail.add_shape(
                    id=f"{ident}-detail{i + 1}",
                    name=f"{what} detail layer",
                    shape="path",
                    path=layer.path,
                    fillRule="evenodd",
                    x=0,
                    y=0,
                    width=size[0],
                    height=size[1],
                    fill=_hex(layer.colour),
                    opacity=layer.alpha,
                    start=start,
                    end=end,
                )
            groups.append(detail)
            count += len(fit.detail)
        return groups, count

    def _textured_fit(
        self, track: Track
    ) -> tuple[BackgroundFit, tuple[int, int]] | None:
        """A textured panel's pixels at its largest key, fitted as a background
        is: a one-axis gradient plus the layers traced from what it misses, with
        the fitted crop's size. None for a panel too small to fit. Study mode
        never asks: without source pixels the panel is its flat median."""
        ref = max(track.keys, key=lambda k: k.box.w * k.box.h)
        box = ref.box
        frame = self.frame(ref.t)
        x0, y0 = max(0, int(round(box.x))), max(0, int(round(box.y)))
        x1 = min(frame.shape[1], int(round(box.x + box.w)))
        y1 = min(frame.shape[0], int(round(box.y + box.h)))
        if x1 - x0 < 2 or y1 - y0 < 2:
            return None
        crop = np.ascontiguousarray(frame[y0:y1, x0:x1])
        return procedural_background(crop), (x1 - x0, y1 - y0)

    def _vector_sprite(
        self,
        parent: Any,
        ident: str,
        track: Track,
        keys: tuple[BoxKey, ...],
        image: np.ndarray,
        t0: float,
        t1: float,
    ) -> None:
        """A moving region as a group of traced path layers scaled to its measured boxes."""
        first = keys[0].box
        height, width = image.shape[:2]
        group = parent.add_group(
            id=ident,
            name="vectorized sprite",
            start=round(t0, 4),
            end=round(t1, 4),
            x=round(first.x, 2),
            y=round(first.y, 2),
            anchorX=0,
            anchorY=0,
        )
        layers = vectorize(image)
        if not layers:
            group.add_shape(
                id=f"{ident}-envelope",
                name="sprite envelope (nothing traceable)",
                shape="rect",
                x=0,
                y=0,
                width=width,
                height=height,
                fill=_hex(track.colour, 0.5),
                start=round(t0, 4),
                end=round(t1, 4),
            )
        for i, layer in enumerate(layers):
            group.add_shape(
                id=f"{ident}-layer{i + 1}",
                name="vectorized sprite layer",
                shape="path",
                path=layer.path,
                fillRule="evenodd",
                x=0,
                y=0,
                width=width,
                height=height,
                fill=_hex(layer.colour),
                start=round(t0, 4),
                end=round(t1, 4),
            )
        _animate(group, "x", [(k.t, k.box.x) for k in keys])
        _animate(group, "y", [(k.t, k.box.y) for k in keys])
        _animate(group, "scaleX", [(k.t, k.box.w / width) for k in keys])
        _animate(group, "scaleY", [(k.t, k.box.h / height) for k in keys])

    def _track_font(self, track: TextTrack) -> TrackFont:
        """The font candidates of a track, over up to FONT_PROBE_KEYS instants.

        OCR can report a string before its glyphs are fully drawn, or from a
        clipped box, so the longest readings at distinct instants are probed.
        The feature setting (plain or tabular figures) is decided for the
        whole track by the summed score over the probed instants, because a
        reading without narrow digits cannot tell the two apart; ties keep the
        plain setting. Fonts are then ranked by their summed score under that
        setting and the best TEXT_CANDIDATES are the candidates, each with its
        best-scoring probed reading; a track whose readings show no ink has one
        candidate without a font.
        """
        chosen = self._probe_keys(track)
        matches: list[tuple[TextKey, tuple[int, int, int], FontMatch]] = []
        totals: dict[str, float] = {}
        for key in chosen:
            crop = self._key_crop(key)
            colour = text_colour(crop, track.colour)
            text = key.text.strip()
            for features in text_feature_options(text):
                ranked = rank_fonts(crop, text, colour, self.fonts, features)
                if not ranked:
                    ranked = [match_font(crop, text, colour, self.fonts, features)]
                for match in ranked:
                    matches.append((key, colour, match))
                totals[features] = totals.get(features, 0.0) + ranked[0].score
        setting = max(totals, key=lambda f: (round(totals[f], 6), f == ""))
        by_font: dict[
            FontFile | None, list[tuple[TextKey, tuple[int, int, int], FontMatch]]
        ] = {}
        for key, colour, match in matches:
            if match.features == setting or match.font is None:
                by_font.setdefault(match.font, []).append((key, colour, match))
        ranked_fonts = sorted(
            by_font.items(),
            key=lambda item: (-sum(m.score for _, _, m in item[1]), item[0] is None),
        )
        candidates = [
            Candidate(*max(entries, key=lambda e: e[2].score))
            for _, entries in ranked_fonts[:TEXT_CANDIDATES]
        ]
        if len(candidates) > 1:
            candidates = [c for c in candidates if c.match.font is not None]
        return TrackFont(candidates, len(chosen))

    @staticmethod
    def _probe_keys(track: TextTrack) -> list[TextKey]:
        """The longest readings at up to FONT_PROBE_KEYS distinct instants."""
        candidates = sorted(track.keys, key=lambda k: (-len(k.text.strip()), k.t))
        chosen: list[TextKey] = []
        for key in candidates:
            if all(abs(key.t - c.t) > 1e-6 for c in chosen):
                chosen.append(key)
            if len(chosen) == FONT_PROBE_KEYS:
                break
        return chosen

    def _key_crop(self, key: TextKey, pad: int = 2) -> np.ndarray:
        frame = self.frame(key.t)
        return frame[
            max(0, int(key.box.y) - pad) : int(key.box.y + key.box.h) + pad,
            max(0, int(key.box.x) - pad) : int(key.box.x + key.box.w) + pad,
        ]

    def _ink_cells(self, track: TextTrack) -> list[InkCell]:
        """The study envelopes of a track: its longest reading's ink, in word cells.

        Measured on the longest probed key, whose box carries the fullest
        layout; the cells are fractions of that box and apply to every run.
        A track whose box shows no ink of its colour is one full cell at the
        minimum opacity, so the finding is still shown.
        """
        for key in self._probe_keys(track)[:1]:
            crop = self._key_crop(key, pad=0)
            if crop.size == 0:
                break
            mask = text_mask(crop, text_colour(crop, track.colour))
            cells = ink_cells(mask, STUDY_ENVELOPE_GAP)
            if cells:
                # The crop is the box clipped to the frame: map the cells from
                # crop fractions to fractions of the key box.
                box = key.box
                left = (max(0, int(box.x)) - box.x) / box.w
                top = (max(0, int(box.y)) - box.y) / box.h
                sx = crop.shape[1] / box.w
                sy = crop.shape[0] / box.h
                return [
                    InkCell(
                        left + c.x * sx, top + c.y * sy, c.w * sx, c.h * sy, c.alpha
                    )
                    for c in cells
                ]
        return [InkCell(0.0, 0.0, 1.0, 1.0, STUDY_ENVELOPE_MIN_ALPHA)]

    @staticmethod
    def _text_attrs(
        text: str,
        box: Box,
        match: FontMatch,
        colour: tuple[int, int, int],
        spacing: float,
        stroke: float = 0.0,
    ) -> JSON:
        attrs: JSON = dict(
            text=text,
            width=int(math.ceil(box.w + 16)),
            height=int(math.ceil(max(box.h * 2, match.size * 1.5))),
            size=round(match.size, 2),
            color=_hex(colour),
            align="start",
            verticalAlign="top",
            wrap="none",
        )
        if match.font is not None:
            attrs.update(
                font=match.font.family,
                fontFile=str(match.font.path),
                weight=match.font.weight,
            )
            if match.features:
                attrs["features"] = match.features
            if spacing:
                attrs["letterSpacing"] = spacing
            if stroke > 0:
                attrs.update(strokeWidth=stroke, strokeColor=_hex(colour))
        else:
            attrs.update(font="sans-serif")
        return attrs

    def _seat(
        self, ident: str, track: TextTrack, candidate: Candidate, stroke: float = 0.0
    ) -> TextSeat:
        """Seat a candidate's text asset on an engine still under `ident`."""
        match = candidate.match
        assert match.ink is not None and self.engine is not None
        attrs = self._text_attrs(
            candidate.key.text.strip(),
            track.box,
            match,
            candidate.colour,
            match.letter_spacing,
            stroke,
        )
        return seat_text(
            self.engine, self.out, ident, attrs, candidate.colour, match.ink
        )

    def _seat_candidates(
        self, ident: str, track: TextTrack, candidates: list[Candidate]
    ) -> list[tuple[TextSeat, float]]:
        """Seat every candidate (stills `<ident>-c<n>`) and score each still
        against the reading it matched, with `still_fidelity`. A candidate
        whose match carries no ink box cannot be seated and scores zero."""
        scored: list[tuple[TextSeat, float]] = []
        for n, candidate in enumerate(candidates):
            match = candidate.match
            if match.ink is None:
                scored.append(
                    (
                        TextSeat(
                            match.origin_x, match.origin_y, match.letter_spacing, 0.0, 0
                        ),
                        0.0,
                    )
                )
                continue
            seat = self._seat(f"{ident}-c{n + 1}", track, candidate)
            crop = self._key_crop(candidate.key)
            fidelity = still_fidelity(
                crop, seat.still, candidate.colour, (seat.origin_x, seat.origin_y)
            )
            scored.append((seat, fidelity))
        return scored

    def _fit_weight(
        self,
        ident: str,
        track: TextTrack,
        candidate: Candidate,
        seat: TextSeat,
        fidelity: float,
    ) -> tuple[float, TextSeat, JSON]:
        """Thicken the chosen face's stems to the source's with a stroke.

        Each pass renders one still `<ident>-w<n>` with a trial stroke and
        keeps the stroke when that still reproduces the crop better than the
        best so far. After a kept (or no) trial, the next trial is the best
        stroke plus the stem gap measured on the best still, capped at
        TEXT_STROKE_LIMIT; after a rejected trial it is half the rejected
        width, because the measured gap overstates the stems where the
        surround shares the text colour. The fit stops at agreement (gap or
        trial under TEXT_STROKE_MIN), when the trial would not change, or
        after TEXT_WEIGHT_PASSES. Returns the stroke kept, its seat and the
        record: the width kept, the passes rendered, every width tried and
        every fidelity measured.
        """
        crop = self._key_crop(candidate.key)
        best_stroke, best_seat, best_fidelity = 0.0, seat, fidelity
        widths: list[float] = []
        fidelities = [round(fidelity, 4)]
        rejected: float | None = None
        while len(widths) < TEXT_WEIGHT_PASSES:
            if rejected is None:
                gap = weight_gap(crop, best_seat.still, candidate.colour)
                if gap < TEXT_STROKE_MIN:
                    break
                tried = min(round(best_stroke + gap, 2), TEXT_STROKE_LIMIT)
            else:
                tried = round(rejected / 2, 2)
            if tried < TEXT_STROKE_MIN or tried in widths or tried == best_stroke:
                break
            widths.append(tried)
            trial = self._seat(f"{ident}-w{len(widths)}", track, candidate, tried)
            scored = still_fidelity(
                crop, trial.still, candidate.colour, (trial.origin_x, trial.origin_y)
            )
            fidelities.append(round(scored, 4))
            if scored > best_fidelity:
                best_stroke, best_seat, best_fidelity = tried, trial, scored
                rejected = None
            else:
                rejected = tried
        return (
            best_stroke,
            best_seat,
            dict(
                width=best_stroke,
                passes=len(widths),
                widths=widths,
                fidelity=fidelities,
            ),
        )

    def _text(
        self, assets: Any, parent: Any, shot: Shot, track: TextTrack, ident: str
    ) -> int:
        runs = text_runs(track, self.ev.frame_seconds)
        if not runs:
            return 0
        count = 0
        if self.ev.rights == "third-party":
            # Study mode: the words are source text, so only their envelopes
            # are authored: one cell per word, at the ink's share of the cell.
            cells = self._ink_cells(track)
            for r, run in enumerate(runs):
                t0, t1 = _snap(
                    run.t0, run.t1, shot, head=r == 0, tail=r == len(runs) - 1
                )
                box = run.box
                for c, cell in enumerate(cells):
                    parent.add_shape(
                        id=f"{ident}-{r + 1}-{c + 1}",
                        name="text envelope (study mode: no source text)",
                        shape="rect",
                        x=round(box.x + cell.x * box.w, 2),
                        y=round(box.y + cell.y * box.h, 2),
                        width=round(cell.w * box.w, 2),
                        height=round(cell.h * box.h, 2),
                        fill=_hex(track.colour, cell.alpha),
                        start=round(t0, 4),
                        end=round(t1, 4),
                    )
                    count += 1
            return count
        fonts = self._track_font(track)
        chosen = fonts.best
        seat: TextSeat | None = None
        decided_by = "overlap"
        candidates: list[JSON] = [
            dict(
                family=c.match.font.family if c.match.font else None,
                weight=c.match.font.weight if c.match.font else None,
                score=c.match.score,
                fidelity=None,
            )
            for c in fonts.candidates
        ]
        stroke = 0.0
        stroke_fit: JSON | None = None
        soften_sigma = 0.0
        soften_fit: JSON | None = None
        nudge = (0.0, 0.0)
        nudge_fit: JSON | None = None
        if self.engine is not None and chosen.match.font is not None:
            fidelity: float | None = None
            if len(fonts.candidates) > 1:
                seats = self._seat_candidates(ident, track, fonts.candidates)
                for record, (_, scored) in zip(candidates, seats):
                    record["fidelity"] = round(scored, 4)
                index = max(
                    range(len(seats)), key=lambda i: (round(seats[i][1], 6), -i)
                )
                chosen, (seat, fidelity) = fonts.candidates[index], seats[index]
                decided_by = "still"
            elif chosen.match.ink is not None:
                seat = self._seat(ident, track, chosen)
                fidelity = still_fidelity(
                    self._key_crop(chosen.key),
                    seat.still,
                    chosen.colour,
                    (seat.origin_x, seat.origin_y),
                )
            if seat is not None and fidelity is not None:
                stroke, seat, stroke_fit = self._fit_weight(
                    ident, track, chosen, seat, fidelity
                )
                nudge, nudge_fit = fit_origin(
                    self._key_crop(chosen.key),
                    seat.still,
                    chosen.colour,
                    (seat.origin_x, seat.origin_y),
                    0.0,
                    max(stroke_fit["fidelity"]),
                )
                soften_sigma, soften_fit = fit_soften(
                    self._key_crop(chosen.key),
                    seat.still,
                    chosen.colour,
                    (seat.origin_x + nudge[0], seat.origin_y + nudge[1]),
                    max(nudge_fit["fidelity"]),
                )
        ref_text, colour, match = chosen.key.text.strip(), chosen.colour, chosen.match
        origin_x, origin_y = match.origin_x, match.origin_y
        spacing = match.letter_spacing
        if seat is not None:
            origin_x = round(seat.origin_x + nudge[0], 2)
            origin_y = round(seat.origin_y + nudge[1], 2)
            spacing = seat.letter_spacing
        self.font_matches.append(
            dict(
                id=ident,
                text=ref_text,
                runs=len(runs),
                probed=fonts.probed,
                family=match.font.family if match.font else None,
                weight=match.font.weight if match.font else None,
                size=match.size,
                score=match.score,
                features=match.features,
                letter_spacing=spacing,
                colour=list(colour),
                origin=[origin_x, origin_y],
                candidates=candidates,
                decided_by=decided_by,
                stroke=stroke_fit,
                soften=soften_fit,
                nudge=nudge_fit,
                seat=None
                if seat is None
                else dict(
                    passes=seat.passes,
                    width_error=seat.width_error,
                    dx=round(origin_x - match.origin_x, 2),
                    dy=round(origin_y - match.origin_y, 2),
                ),
            )
        )
        effects: JSON = {}
        if soften_sigma > 0:
            self._effect_root().add_effect(
                id=f"{ident}-soften", type="blur", radius=soften_sigma
            )
            effects["effects"] = f"{ident}-soften"
        for r, run in enumerate(runs):
            t0, t1 = _snap(run.t0, run.t1, shot, head=r == 0, tail=r == len(runs) - 1)
            box = run.box
            attrs = self._text_attrs(run.text, box, match, colour, spacing, stroke)
            attrs["id"] = f"{ident}-{r + 1}"
            assets.add_text(**attrs)
            parent.add_layer(
                id=f"{ident}-{r + 1}-layer",
                name=f"text {run.text[:24]!r}",
                asset=f"{ident}-{r + 1}",
                start=round(t0, 4),
                end=round(t1, 4),
                x=round(max(0, int(box.x) - 2) + origin_x, 2),
                y=round(max(0, int(box.y) - 2) + origin_y, 2),
                anchorX=0,
                anchorY=0,
                **effects,
            )
            count += 1
        return count


# --------------------------------------------------------------------------- engine


def find_engine(explicit: Path | None) -> Path:
    """The scene-render binary: the explicit path, then SCENE_RENDER, then PATH."""
    for candidate in (
        explicit,
        os.environ.get("SCENE_RENDER"),
        shutil.which("scene-render"),
    ):
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    raise RecreateError(
        "engine_missing",
        "scene-render binary not found: pass --engine or set SCENE_RENDER",
    )


def engine_json(engine: Path, args: list[str]) -> JSON:
    """Run a scene-render command with --json and return its envelope; a failure raises a typed error."""
    proc = subprocess.run(
        [str(engine), *args, "--json"], capture_output=True, text=True
    )
    try:
        envelope = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except ValueError as exc:
        raise RecreateError(
            "engine_protocol", f"scene-render printed invalid JSON: {exc}"
        ) from exc
    if proc.returncode != 0:
        diagnostics = envelope.get("diagnostics") or []
        detail = (
            "; ".join(json.dumps(d)[:300] for d in diagnostics[:5])
            or proc.stderr[-800:]
        )
        raise RecreateError(
            "engine_failed",
            f"scene-render {args[0]} exited {proc.returncode}: {detail}",
        )
    return envelope


def encode(engine: Path, scene_path: Path) -> JSON:
    """Validate a scene, then encode it with scene-render, and return the encode envelope."""
    engine_json(engine, ["validate", str(scene_path)])
    return engine_json(engine, ["encode", str(scene_path)])


# --------------------------------------------------------------------------- pipeline


def shot_fidelity(render: Path, reals: dict[float, np.ndarray]) -> float:
    """Mean SSIM between the render and the source over the shot's sample instants."""
    scores = [ssim_gray(frame_at(render, t), real) for t, real in reals.items()]
    return float(np.mean(scores))


def recreate(
    evidence_path: Path,
    source: Path | None,
    out_dir: Path,
    engine_path: Path | None = None,
    fidelity: float = 0.95,
    allow_raster: bool = False,
) -> JSON:
    """Author, render and refine a recreation; returns the recorded plan.

    The recreation is fully procedural unless allow_raster is set: without it no
    plate, footage or cut-out pixel of the source enters the scene and a shot
    that misses the fidelity target is reported, not replaced.
    """
    if not 0 < fidelity <= 1:
        raise RecreateError(
            "invalid_argument", f"fidelity must be in (0, 1]: {fidelity}"
        )
    ev = load_evidence(evidence_path)
    if source is not None:
        ev.source = Path(source)
    if not ev.source.is_file():
        raise RecreateError("source_missing", f"Source video not found: {ev.source}")
    engine = find_engine(engine_path)
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    out_dir.chmod(0o700)
    author = Author(ev, out_dir, allow_raster=allow_raster, engine=engine)
    allow_source = ev.rights != "third-party"
    plan = Plan(fidelity=fidelity)
    reals: dict[int, dict[float, np.ndarray]] = {}
    for shot in ev.shots:
        reals[shot.index] = {
            t: author.frame(t)
            for t in sample_times(shot, frame_seconds=ev.frame_seconds)
        }
        exclude = [
            o.box
            for o in ev.overlays
            if shot.t0 - 1e-6 <= o.t0 < shot.t1 and o.alpha >= OPAQUE_ALPHA
        ]
        first = background_segments(shot, ev.frame_seconds)[0]
        bg = background(author.segment_frame(shot, first), exclude)
        plan.shots.append(
            ShotPlan(shot, "native", bg, reason="pass 1: every shot authored natively")
        )
    scene_path = out_dir / "recreate.scene.xml"
    for pass_number in range(1, MAX_PASSES + 1):
        plan.passes = pass_number
        xml = author.build(plan)
        old = os.umask(0o077)
        try:
            scene_path.write_bytes(xml)
        finally:
            os.umask(old)
        result = encode(engine, scene_path)
        render = out_dir / "recreate.mp4"
        if not render.is_file():
            raise RecreateError(
                "engine_failed", f"encode reported success but {render} is missing"
            )
        changed = False
        for p in plan.shots:
            score = shot_fidelity(render, reals[p.shot.index])
            if p.mode == "native":
                p.native_ssim = round(score, 4)
            if score >= fidelity or p.mode != "native" or pass_number == MAX_PASSES:
                continue
            if not allow_source:
                p.reason = f"native SSIM {score:.3f} below {fidelity}; study mode keeps native authoring (no source pixels)"
                continue
            if not allow_raster:
                p.reason = f"native SSIM {score:.3f} below {fidelity}; procedural recreation keeps native authoring (no raster fallback)"
                continue
            still, moved = plate_fidelity(ev, p.shot, reals[p.shot.index])
            p.plate_ssim, p.camera_ssim = round(still, 4), round(moved, 4)
            changed = True
            if moved >= fidelity and moved > still:
                p.mode, p.reason = (
                    "plate+camera",
                    f"native SSIM {score:.3f} below {fidelity}; measured camera over a still plate reaches {moved:.3f}",
                )
            elif still >= fidelity:
                p.mode, p.reason = (
                    "plate",
                    f"native SSIM {score:.3f} below {fidelity}; still plate reaches {still:.3f}",
                )
            else:
                p.mode, p.reason = (
                    "footage",
                    f"native SSIM {score:.3f}, plate {still:.3f}, camera {moved:.3f} all below {fidelity}; clipped source footage",
                )
        if not changed:
            break
    report = plan.to_json()
    report.update(
        procedural=author.raster_assets == 0,
        raster_assets=author.raster_assets,
        scene=str(scene_path),
        render=str(out_dir / "recreate.mp4"),
        engine=str(engine),
        fonts=author.font_matches,
        dropped_texts=ev.dropped_texts,
        encode=result.get("result"),
        mcx=str(out_dir / "recreate.mcx.json"),
    )
    old = os.umask(0o077)
    try:
        (out_dir / "recreation.json").write_text(
            json.dumps(report, indent=2, allow_nan=False) + "\n"
        )
    finally:
        os.umask(old)
    from mcx import export_mcx  # the exporter imports this module's contracts

    report["mcx_summary"] = export_mcx(evidence_path, out_dir, ev.source, engine)
    return report
