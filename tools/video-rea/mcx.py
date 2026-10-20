"""Export a recreation as a Motion Composition Exchange (MCX 1.0.0) document.

The rendered scene XML is the source of truth: every construct scene-render
encoded maps onto an MCX node, track, text style, asset or audio clip. The
measured shots become editorial items, verify.json's numbers become
observations tied to the hashed render, and the delivery and production
records pin the engine and tools. The document is checked against the bundled
structural schema and a semantic subset before it is written, and a document
that fails either check is never written.

MCX is a proposed interchange contract (see mcx-1.0.0.schema.json); no
renderer consumes it directly. The executable form stays recreate.scene.xml.
"""

from __future__ import annotations

import json
import math
import os
import platform
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

import jsonschema

from recreate import Evidence, RecreateError, _sha256, load_evidence

JSON = dict[str, Any]
SCHEMA_PATH = Path(__file__).with_name("mcx-1.0.0.schema.json")
SPEC_VERSION = "1.0.0"
# Gradient stop interpolation spaces scene-render 1.1 defines.
INTERPOLATION_SPACES = ("linear", "srgb", "oklab", "oklch")
TOOL_VERSION = "2.0.0"
ID_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$")
MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".mp4": "video/mp4",
    ".wav": "audio/wav",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".xml": "application/xml",
    ".json": "application/json",
}
AUDIO_ROLES = {
    "dialogue": "dialogue",
    "voice": "voice_over",
    "music": "music",
    "sfx": "sfx",
    "ambience": "ambience",
}


# ------------------------------------------------------------------- primitives


SHAPE_PRIMITIVES = {
    "rect": "rectangle",
    "rounded-rect": "rectangle",
    "ellipse": "ellipse",
    "path": "path",
}
PATH_ARITY = {"M": 1, "L": 1, "Q": 2, "C": 3, "Z": 0}
PATH_TOKEN = re.compile(r"[A-Za-z]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def path_commands(data: str) -> list[JSON]:
    """Parse absolute SVG path data (M L Q C Z) into MCX path commands."""
    tokens = PATH_TOKEN.findall(data)
    if "".join(tokens) != re.sub(r"[\s,]", "", data) or not tokens:
        raise RecreateError("invalid_mcx", f"path data is not M/L/Q/C/Z: {data[:60]!r}")
    commands: list[JSON] = []
    i = 0
    while i < len(tokens):
        op = tokens[i]
        if op not in PATH_ARITY:
            raise RecreateError("invalid_mcx", f"path data: unsupported command {op!r}")
        count = 2 * PATH_ARITY[op]
        numbers = tokens[i + 1 : i + 1 + count]
        if len(numbers) < count or any(n in PATH_ARITY for n in numbers):
            raise RecreateError(
                "invalid_mcx", f"path data: {op} needs {PATH_ARITY[op]} point(s)"
            )
        points = [
            [float(numbers[2 * k]), float(numbers[2 * k + 1])]
            for k in range(PATH_ARITY[op])
        ]
        commands.append(dict(op=op, points=points))
        i += 1 + count
    if commands[0]["op"] != "M":
        raise RecreateError("invalid_mcx", "path data must start with M")
    return commands


def seconds(value: float | str) -> JSON:
    """Exact rational seconds {n, d} in lowest terms from a decimal string or float."""
    fraction = Fraction(str(value)).limit_denominator(1_000_000)
    return dict(n=fraction.numerator, d=fraction.denominator)


def ratio(value: str) -> JSON:
    """A positive rational {n, d} from an 'n/d' string such as a frame rate."""
    fraction = Fraction(value)
    if fraction <= 0:
        raise RecreateError("invalid_mcx", f"ratio must be positive: {value}")
    return dict(n=fraction.numerator, d=fraction.denominator)


def span(start: float | str, end: float | str) -> JSON:
    """A Range {start, duration} from two instants; the duration is never negative."""
    s, e = Fraction(str(start)), Fraction(str(end))
    return dict(start=seconds(start), duration=seconds(str(max(e - s, Fraction(0)))))


def colour(value: str) -> JSON:
    """An sRGB Color record from '#rrggbb' or '#rrggbbaa'."""
    digits = value.lstrip("#")
    if len(digits) not in (6, 8) or not re.fullmatch(r"[0-9a-fA-F]+", digits):
        raise RecreateError("invalid_mcx", f"not a colour: {value}")
    channels = [int(digits[i : i + 2], 16) / 255 for i in range(0, len(digits), 2)]
    if len(channels) == 3:
        channels.append(1.0)
    return dict(space="srgb", rgba=[round(c, 4) for c in channels])


def ident(text: str) -> str:
    """An MCX identifier derived from free text; never empty, always letter-led."""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip("-") or "x"
    if not cleaned[0].isalpha():
        cleaned = "a-" + cleaned
    return cleaned[:128]


def file_asset(path: Path, kind: str, root: Path, **extra: Any) -> JSON:
    """An available asset record for a local file with its hash and size."""
    try:
        uri = str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        uri = str(path.resolve())
    record = dict(
        kind=kind,
        uri=uri,
        availability="available",
        mimeType=MIME.get(path.suffix.lower(), "application/octet-stream"),
        sha256=_sha256(path),
        byteLength=path.stat().st_size,
    )
    record.update(extra)
    return record


def interpolate(keys: list[tuple[Fraction, float]], t: Fraction) -> float:
    """Linear interpolation of a sorted key list at t, clamped outside the keys."""
    if t <= keys[0][0]:
        return keys[0][1]
    if t >= keys[-1][0]:
        return keys[-1][1]
    for (t0, v0), (t1, v1) in zip(keys, keys[1:]):
        if t0 <= t <= t1:
            return v0 if t1 == t0 else v0 + (v1 - v0) * float((t - t0) / (t1 - t0))
    return keys[-1][1]


def tool_versions() -> list[JSON]:
    """Name and version of every external tool the pipeline ran, as reported by the tool."""
    tools = [dict(name="video-rea", version=TOOL_VERSION)]
    for name, args, pattern in (
        ("ffmpeg", ["ffmpeg", "-version"], r"ffmpeg version (\S+)"),
        ("tesseract", ["tesseract", "--version"], r"tesseract (\S+)"),
    ):
        if shutil.which(name) is None:
            continue
        output = subprocess.run(args, capture_output=True, text=True).stdout
        found = re.search(pattern, output)
        tools.append(dict(name=name, version=found.group(1) if found else "unknown"))
    return tools


def engine_version(engine: Path | None) -> str:
    """The engine's semantic version from `--version`, or "unknown" when it has none."""
    if engine is None or not Path(engine).is_file():
        return "unknown"
    output = subprocess.run(
        [str(engine), "--version"], capture_output=True, text=True
    ).stdout
    found = re.search(r"(\d+\.\d+\.\d+)", output)
    return found.group(1) if found else "unknown"


# ---------------------------------------------------------------------- exporter


class Exporter:
    """Build the MCX document for one recreation directory."""

    def __init__(
        self,
        evidence: Evidence,
        out_dir: Path,
        scene: ET.Element,
        recreation: JSON,
        verification: JSON | None,
        verified_at: str | None,
        tools: list[JSON],
        engine_version: str,
    ) -> None:
        self.ev = evidence
        self.out = out_dir
        self.scene = scene
        self.recreation = recreation
        self.verification = verification
        self.verified_at = verified_at
        self.tools = tools
        self.engine_version = engine_version
        self.assets: dict[str, JSON] = {}
        self.text_styles: dict[str, JSON] = {}
        self.nodes: dict[str, JSON] = {}
        self.tracks: dict[str, JSON] = {}
        self.roots: list[str] = []
        self.audio_clips: dict[str, JSON] = {}
        self.has_audio_output = False
        self.paints = self._scene_paints()

    # -- scene constructs ----------------------------------------------------

    def _scene_assets(self) -> dict[str, ET.Element]:
        assets = self.scene.find("assets")
        return {} if assets is None else {a.get("id", ""): a for a in assets}

    def _scene_paints(self) -> dict[str, JSON]:
        """Gradient paints by id; MCX has no paint type, so they ride in node extensions."""
        paints = self.scene.find("paints")
        found: dict[str, JSON] = {}
        for paint in [] if paints is None else paints:
            stops = [
                dict(
                    offset=float(stop.get("offset", 0)),
                    color=colour(stop.get("color", "#000000")),
                )
                for stop in paint.findall("stop")
            ]
            if not stops:
                raise RecreateError(
                    "invalid_mcx", f"paint {paint.get('id')} has no stops"
                )
            space = paint.get("interpolationSpace", "linear")
            if space not in INTERPOLATION_SPACES:
                raise RecreateError(
                    "invalid_mcx",
                    f"paint {paint.get('id')} interpolates in unknown space {space!r}",
                )
            if paint.tag == "linearGradient":
                found[paint.get("id", "")] = dict(
                    kind="linear",
                    interpolationSpace=space,
                    vector=[
                        float(paint.get(name, default))
                        for name, default in (
                            ("x1", 0),
                            ("y1", 0),
                            ("x2", 1),
                            ("y2", 0),
                        )
                    ],
                    stops=stops,
                )
            elif paint.tag == "radialGradient":
                found[paint.get("id", "")] = dict(
                    kind="radial",
                    centre=[float(paint.get("cx", 0.5)), float(paint.get("cy", 0.5))],
                    radius=float(paint.get("r", 0.5)),
                    stops=stops,
                )
            else:
                raise RecreateError(
                    "invalid_mcx", f"unsupported paint element <{paint.tag}>"
                )
        return found

    @staticmethod
    def _blend_space(project: ET.Element) -> JSON:
        """The space the scene composites in. MCX fixes alpha to
        premultiplied-linear, so a scene that blends display-encoded values
        (project linearLight="false", as recreate authors) is recorded as a
        document extension for the consumer to reproduce."""
        value = project.get("linearLight", "true")
        if value not in ("true", "false"):
            raise RecreateError(
                "invalid_mcx", f"project linearLight is not boolean: {value!r}"
            )
        return dict(
            blend="linear" if value == "true" else "display-encoded", transfer="srgb"
        )

    def _fill(self, value: str, node: JSON) -> JSON:
        """A fill colour; a gradient reference becomes its mean colour plus the exact paint."""
        match = re.fullmatch(r"url\(#([^)]+)\)", value.strip())
        if match is None:
            return colour(value)
        paint = self.paints.get(match.group(1))
        if paint is None:
            raise RecreateError("invalid_mcx", f"unknown paint {match.group(1)}")
        stops = paint["stops"]
        rgba = [
            round(sum(stop["color"]["rgba"][i] for stop in stops) / len(stops), 4)
            for i in range(4)
        ]
        node.setdefault("extensions", {})["videorea.paint.gradient"] = paint
        return dict(space="srgb", rgba=rgba)

    def _font_asset(self, text: ET.Element) -> str:
        font_file = text.get("fontFile")
        family = text.get("font", "sans-serif")
        if font_file:
            path = Path(font_file)
            font_id = ident("font-" + path.stem)
            if font_id not in self.assets:
                self.assets[font_id] = file_asset(path, "font", self.out)
            return font_id
        font_id = ident("font-" + family)
        self.assets.setdefault(
            font_id,
            dict(kind="font", uri="fontconfig:" + family, availability="unresolved"),
        )
        return font_id

    def _base_node(
        self, element: ET.Element, kind: str, parent: str | None
    ) -> tuple[str, JSON]:
        node_id = element.get("id") or ident(kind)
        node: JSON = dict(
            kind=kind,
            label=element.get("name", node_id),
            space="canvas",
            range=span(element.get("start", "0"), element.get("end", "0")),
            transform=dict(
                position=[float(element.get("x", 0)), float(element.get("y", 0)), 0.0],
                rotation=[0.0, 0.0, 0.0, 1.0],
                scale=[
                    float(element.get("scaleX", 1)),
                    float(element.get("scaleY", 1)),
                    1.0,
                ],
                pivot=[
                    float(element.get("anchorX", 0)),
                    float(element.get("anchorY", 0)),
                    0.0,
                ],
            ),
            opacity=float(element.get("opacity", 1)),
        )
        if parent is not None:
            node["parentId"] = parent
        effects = self._effects(element.get("effects"), node_id)
        if effects:
            node.setdefault("extensions", {})["videorea.node.effects"] = effects
        return node_id, node

    def _effects(self, names: str | None, node_id: str) -> list[JSON]:
        """The effects a node references, by id, with any keyed parameter; MCX has no effect type, so they ride in an extension."""
        if not names:
            return []
        root = self.scene.find("effects")
        found = []
        for name in names.split():
            effect = None if root is None else root.find(f"effect[@id='{name}']")
            if effect is None:
                raise RecreateError(
                    "invalid_mcx", f"node {node_id} references unknown effect {name!r}"
                )
            entry: JSON = dict(type=effect.get("type", ""))
            for key, value in effect.attrib.items():
                if key in ("id", "type"):
                    continue
                try:
                    entry[key] = float(value)
                except ValueError:
                    entry[key] = value
            keyed = self._animations(effect)
            if keyed:
                entry["keys"] = {
                    prop: [dict(time=seconds(str(t)), value=v) for t, v in keys]
                    for prop, keys in keyed.items()
                }
            found.append(entry)
        return found

    def _animations(
        self, element: ET.Element
    ) -> dict[str, list[tuple[Fraction, float]]]:
        props: dict[str, list[tuple[Fraction, float]]] = {}
        for animate in element.findall("animate"):
            keys = [
                (Fraction(k.get("time", "0")), float(k.get("value", 0)))
                for k in animate.findall("key")
            ]
            if keys:
                props[animate.get("property", "")] = sorted(keys)
        return props

    def _vector_track(
        self,
        node_id: str,
        name: str,
        path: str,
        components: list[tuple[str, float]],
        props: dict[str, list[tuple[Fraction, float]]],
        pad: float,
    ) -> None:
        """One vector track from per-component scalar animations, sampled at the union of key times."""
        present = {c for c, _ in components if c in props}
        if not present:
            return
        times = sorted({t for c in present for t, _ in props[c]})
        keys = []
        for t in times:
            value = [
                interpolate(props[c], t) if c in props else default
                for c, default in components
            ]
            keys.append(dict(time=seconds(str(t)), value=[*value, pad]))
        self.tracks[f"{node_id}.{name}"] = dict(
            target=dict(collection="node", id=node_id, path=path),
            valueType="vec3",
            keys=keys,
            outside="clamp",
            interpolation="linear",
        )

    def _tracks(self, node_id: str, node: JSON, element: ET.Element) -> None:
        props = self._animations(element)
        position = node["transform"]["position"]
        self._vector_track(
            node_id,
            "position",
            "/transform/position",
            [("x", position[0]), ("y", position[1])],
            props,
            0.0,
        )
        self._vector_track(
            node_id,
            "scale",
            "/transform/scale",
            [("scaleX", 1.0), ("scaleY", 1.0)],
            props,
            1.0,
        )
        if "shape" in node:
            size = node["shape"]["size"]
            self._vector_track(
                node_id,
                "size",
                "/shape/size",
                [("width", size[0]), ("height", size[1])],
                props,
                0.0,
            )
        if "rotation" in props:
            self.tracks[f"{node_id}.rotation"] = dict(
                target=dict(collection="node", id=node_id, path="/transform/rotation"),
                valueType="quaternion",
                keys=[
                    dict(
                        time=seconds(str(t)),
                        value=[
                            0.0,
                            0.0,
                            round(math.sin(math.radians(v) / 2), 6),
                            round(math.cos(math.radians(v) / 2), 6),
                        ],
                    )
                    for t, v in props["rotation"]
                ],
                outside="clamp",
                interpolation="slerp",
            )
        if "opacity" in props:
            self.tracks[f"{node_id}.opacity"] = dict(
                target=dict(collection="node", id=node_id, path="/opacity"),
                valueType="number",
                keys=[dict(time=seconds(str(t)), value=v) for t, v in props["opacity"]],
                outside="clamp",
                interpolation="linear",
            )

    def _layer(self, element: ET.Element, parent: str | None) -> tuple[str, JSON]:
        asset = self._scene_assets().get(element.get("asset", ""))
        if asset is None:
            raise RecreateError(
                "invalid_mcx", f"layer {element.get('id')} names an unknown asset"
            )
        width, height = float(asset.get("width", 0)), float(asset.get("height", 0))
        if asset.tag == "text":
            node_id, node = self._base_node(element, "text", parent)
            style_id = ident(asset.get("id", node_id) + "-style")
            size = float(asset.get("size", 16))
            style: JSON = dict(
                fontAssetIds=[self._font_asset(asset)],
                fontSizePx=size,
                weight=int(asset.get("weight", 400)),
                color=colour(asset.get("color", "#ffffff")),
                hierarchyRole="caption",
            )
            names = [f.strip() for f in asset.get("features", "").split(",")]
            if any(names):
                # scene-render lists features as "liga, tnum, -kern"; MCX keys
                # each tag by its value, 0 for a disabled feature.
                style["features"] = {
                    name.lstrip("-"): 0 if name.startswith("-") else 1
                    for name in names
                    if name
                }
            spacing = float(asset.get("letterSpacing", 0))
            if spacing:
                style["trackingEm"] = round(spacing / size, 4)
            self.text_styles[style_id] = style
            node["text"] = dict(
                content=asset.get("text", ""),
                styleId=style_id,
                language="en",
                direction="ltr",
                boxPx=[width, height],
                align=asset.get("align", "start"),
                verticalAlign=asset.get("verticalAlign", "top"),
                wrap=asset.get("wrap", "none"),
                overflow="visible",
            )
            return node_id, node
        asset_id = asset.get("id", "")
        src = Path(asset.get("src", ""))
        if asset.tag == "image":
            node_id, node = self._base_node(element, "image", parent)
            self.assets.setdefault(asset_id, file_asset(src, "image", self.out))
            node["media"] = dict(assetId=asset_id, size=[width, height], fit="stretch")
            node["size"] = [width, height]
            return node_id, node
        if asset.tag == "video":
            node_id, node = self._base_node(element, "video", parent)
            self.assets.setdefault(
                asset_id,
                file_asset(
                    src,
                    "video",
                    self.out,
                    duration=seconds(asset.get("duration", "0")),
                    frameRate=ratio(asset.get("fps", self.ev.fps)),
                ),
            )
            clip_in = element.get("clipIn", element.get("start", "0"))
            clip_out = element.get("clipOut", element.get("end", "0"))
            node["media"] = dict(
                assetId=asset_id,
                size=[width, height],
                fit="stretch",
                timeMap=dict(
                    points=[
                        dict(
                            time=None,
                            at=seconds(element.get("start", "0")),
                            source=seconds(clip_in),
                        ),
                        dict(
                            time=None,
                            at=seconds(element.get("end", "0")),
                            source=seconds(clip_out),
                        ),
                    ],
                    interpolation="linear",
                    outside="clamp",
                ),
            )
            for point in node["media"]["timeMap"]["points"]:
                del point["time"]
            node["size"] = [width, height]
            return node_id, node
        raise RecreateError("invalid_mcx", f"unsupported asset element <{asset.tag}>")

    def _walk(self, container: ET.Element, parent: str | None) -> list[str]:
        order = []
        for element in container:
            if element.tag == "animate":
                continue
            if element.tag == "shape":
                node_id, node = self._base_node(element, "shape", parent)
                kind = element.get("shape", "rect")
                if kind not in SHAPE_PRIMITIVES:
                    raise RecreateError(
                        "invalid_mcx", f"unsupported shape kind {kind!r} on {node_id}"
                    )
                shape: JSON = dict(
                    primitive=SHAPE_PRIMITIVES[kind],
                    size=[
                        float(element.get("width", 0)),
                        float(element.get("height", 0)),
                        0.0,
                    ],
                    fill=self._fill(element.get("fill", "#000000"), node),
                )
                if kind == "path":
                    shape["commands"] = path_commands(element.get("path", ""))
                    shape["fillRule"] = element.get("fillRule", "nonzero")
                if kind == "rounded-rect":
                    shape["cornerRadius"] = float(element.get("radius", 0))
                stroke_width = float(element.get("strokeWidth", 0))
                if stroke_width > 0:
                    shape["stroke"] = colour(element.get("stroke", "#000000"))
                    shape["strokeWidth"] = stroke_width
                node["shape"] = shape
            elif element.tag == "group":
                node_id, node = self._base_node(element, "group", parent)
            elif element.tag == "layer":
                node_id, node = self._layer(element, parent)
            else:
                raise RecreateError(
                    "invalid_mcx", f"unsupported composition element <{element.tag}>"
                )
            if node_id in self.nodes:
                raise RecreateError("invalid_mcx", f"duplicate node id {node_id}")
            self.nodes[node_id] = node
            self._tracks(node_id, node, element)
            order.append(node_id)
            if element.tag == "group":
                self._walk(element, node_id)
        return order

    def _audio(self) -> JSON | None:
        mix = self.scene.find("audioMix")
        if mix is None:
            return None
        assets = self._scene_assets()
        captions = [
            cue.get("text", "")
            for track in self.scene.iter("captionTrack")
            for cue in track.findall("cue")
        ]
        clips: dict[str, JSON] = {}
        for track in mix.findall("audioTrack"):
            asset = assets.get(track.get("asset", ""))
            if asset is None:
                raise RecreateError("invalid_mcx", "audio track names an unknown asset")
            asset_id = asset.get("id", "")
            duration = asset.get("duration", "0")
            self.assets.setdefault(
                asset_id,
                file_asset(
                    Path(asset.get("src", "")),
                    "audio",
                    self.out,
                    duration=seconds(duration),
                    sampleRateHz=int(asset.get("sampleRate", 48000)),
                    channels=["L", "R"],
                ),
            )
            start = track.get("start", "0")
            clip = dict(
                assetId=asset_id,
                role=AUDIO_ROLES.get(track.get("role", "dialogue"), "dialogue"),
                range=dict(start=seconds(start), duration=seconds(duration)),
                timeMap=dict(
                    points=[
                        dict(at=seconds(start), source=seconds("0")),
                        dict(
                            at=seconds(str(Fraction(start) + Fraction(duration))),
                            source=seconds(duration),
                        ),
                    ],
                    interpolation="linear",
                    outside="clamp",
                ),
                busId="master",
            )
            if captions:
                clip["transcript"] = " ".join(captions)
                clip["language"] = "en"
            clips[track.get("id", asset_id)] = clip
        self.has_audio_output = bool(clips)
        return dict(
            sampleRateHz=48000,
            masterBusId="master",
            buses=dict(master=dict(channels=["L", "R"], gainDb=0)),
            clips=clips,
        )

    # -- records -------------------------------------------------------------

    def _editorial(self) -> JSON:
        items: dict[str, JSON] = {
            "interval": dict(
                kind="sequence",
                label=f"{self.ev.source.name} {self.ev.start:.3f}-{self.ev.end:.3f} s",
                range=span(0, self.ev.duration),
            )
        }
        plans = {p["shot"]: p for p in self.recreation.get("shots", [])}
        for shot in self.ev.shots:
            plan = plans.get(shot.index + 1, {})
            bound = [
                dict(compositionId="main", nodeId=n)
                for n in self.nodes
                if n.startswith(f"s{shot.index + 1}-")
            ]
            shot_id = f"shot-{shot.index + 1}"
            take_id = f"{shot_id}-take"
            items[shot_id] = dict(
                kind="shot",
                label=f"shot {shot.index + 1}",
                parentId="interval",
                range=span(shot.t0, shot.t1),
                selectedTakeId=take_id,
            )
            take: JSON = dict(
                kind="take",
                label=f"{plan.get('mode', 'native')} recreation: {plan.get('reason', 'measured shot')}",
                parentId=shot_id,
                range=span(shot.t0, shot.t1),
                takeCompositionId="main",
                sourceRange=span(shot.t0, shot.t1),
            )
            if bound:
                take["bindings"] = bound
            items[take_id] = take
        return dict(items=items)

    def _observations(self) -> dict[str, JSON]:
        if self.verification is None or self.verified_at is None:
            return {}
        v = self.verification
        ffmpeg = next(
            (t["version"] for t in self.tools if t["name"] == "ffmpeg"), "unknown"
        )

        def measurement(
            scope: JSON, metric: str, value: float, unit: str, method: str, tool: str
        ) -> JSON:
            return dict(
                kind="property",
                scope=scope,
                metricUri=f"urn:videorea:metric:{metric}",
                value=float(value),
                unit=unit,
                method=method,
                toolVersion=tool,
                artifactAssetId="render-artifact",
                measuredAt=self.verified_at,
            )

        whole = dict(compositionId="main")
        rows = {
            "ssim-all": measurement(
                whole,
                "ssim",
                v["ssim_all"],
                "ratio",
                "ffmpeg ssim filter, source interval against the render, all planes",
                f"ffmpeg {ffmpeg}",
            ),
            "psnr-all": measurement(
                whole,
                "psnr",
                v["psnr_avg_db"],
                "dB",
                "ffmpeg psnr filter average, capped at 99 dB for identical input",
                f"ffmpeg {ffmpeg}",
            ),
            "unmatched-cuts": measurement(
                whole,
                "unmatched-source-cuts",
                v["unmatched_source_cuts"],
                "count",
                "ffmpeg scene scores >= 0.3 on both files, paired within 0.05 s",
                f"ffmpeg {ffmpeg}",
            ),
        }
        if v.get("max_cut_delta") is not None:
            rows["cut-max-delta"] = measurement(
                whole,
                "cut-max-delta",
                v["max_cut_delta"],
                "s",
                "largest |render cut - source cut| over paired cuts",
                f"ffmpeg {ffmpeg}",
            )
        render_loudness = (v.get("loudness_lufs") or {}).get("render")
        if render_loudness is not None:
            rows["loudness-render"] = measurement(
                whole,
                "integrated-loudness",
                render_loudness,
                "LUFS",
                "ffmpeg ebur128 integrated loudness of the render",
                f"ffmpeg {ffmpeg}",
            )
        for row in v.get("shots", []):
            rows[f"ssim-shot-{row['shot']}"] = measurement(
                dict(editorialItemId=f"shot-{row['shot']}"),
                "ssim",
                row["ssim"],
                "ratio",
                "Gaussian SSIM on grey frames sampled every 0.5 s plus the last frame of the shot",
                f"video-rea {TOOL_VERSION}",
            )
        return rows

    def _delivery(self) -> JSON:
        outputs = (self.recreation.get("encode") or {}).get("outputs") or [{}]
        first = outputs[0] if outputs else {}
        adapter = first.get("render_adapter") or {}
        encoder = first.get("encoder", "unknown")
        delivery = dict(
            kind="video",
            uri="recreate.mp4",
            widthPx=self.ev.width,
            heightPx=self.ev.height,
            pixelAspect=dict(n=1, d=1),
            frameRate=ratio(self.ev.fps),
            range=span(0, self.ev.duration),
            container="mp4",
            video=dict(
                codec="h264",
                pixelFormat="yuv420p",
                bitDepth=8,
                crf=18,
                encoderVersion=f"scene-render {self.engine_version} ({encoder})",
            ),
            alpha="none",
            color=dict(
                space="srgb",
                primariesTag="bt709",
                transferTag="iec61966-2-1",
                matrixTag="bt709",
                range="limited",
            ),
            render=dict(
                engine="scene-render",
                engineVersion=self.engine_version,
                capabilityProfile="urn:scene-render:scene:1.1",
                samplesPerPixel=1,
                seed=0,
                precision="float32",
                device="cpu" if adapter.get("software", True) else "gpu",
                shutter=dict(
                    openOffset=seconds("0"),
                    closeOffset=seconds("0"),
                    samples=1,
                    weighting="box",
                    boundary="clamp",
                ),
                historyPolicy="baked",
                effectBoundary="clamp",
            ),
        )
        if self.has_audio_output:
            delivery["audio"] = dict(
                codec="aac",
                sampleRateHz=48000,
                channels=["L", "R"],
                encoderVersion=f"scene-render {self.engine_version}",
            )
        return delivery

    def _production(self) -> JSON:
        outputs = (self.recreation.get("encode") or {}).get("outputs") or [{}]
        adapter = (outputs[0] if outputs else {}).get("render_adapter") or {}
        environment = dict(
            os=f"{platform.system()} {platform.release()}",
            architecture=platform.machine(),
            locale="en-US",
        )
        if adapter.get("name"):
            environment["gpu"] = str(adapter["name"])
        return dict(
            tools=[*self.tools, dict(name="scene-render", version=self.engine_version)],
            environment=environment,
            reproducibility="best_effort",
            notes=(
                f"Reverse-engineered recreation; rights={self.ev.rights}. "
                f"native_share={self.recreation.get('native_share')}, passes={self.recreation.get('passes')}, "
                f"procedural={self.recreation.get('procedural')}, raster_assets={self.recreation.get('raster_assets')}. "
                "The executable scene is recreate.scene.xml (scene-render); this document is its exchange form."
            ),
        )

    def document(self) -> JSON:
        """The MCX document for the scene: canvas, node tree, audio and extensions."""
        project = self.scene.find("project")
        composition = self.scene.find("composition")
        if project is None or composition is None:
            raise RecreateError("invalid_mcx", "scene lacks <project> or <composition>")
        self.roots = self._walk(composition, None)
        audio = self._audio()
        main: JSON = dict(
            label="recreation",
            mode="2d",
            canvas=dict(
                widthPx=int(project.get("width", self.ev.width)),
                heightPx=int(project.get("height", self.ev.height)),
                pixelAspect=dict(n=1, d=1),
                background=colour(project.get("background", "#000000")),
            ),
            duration=seconds(project.get("duration", str(self.ev.duration))),
            nodes=self.nodes,
            passes=[dict(kind="canvas", nodeIds=self.roots)],
        )
        if self.tracks:
            main["tracks"] = self.tracks
        if audio is not None:
            main["audio"] = audio
        self.assets["render-artifact"] = file_asset(
            self.out / "recreate.mp4",
            "video",
            self.out,
            duration=seconds(str(self.ev.duration)),
            frameRate=ratio(self.ev.fps),
        )
        self.assets["scene-source"] = file_asset(
            self.out / "recreate.scene.xml", "document", self.out
        )
        for name, path in (
            ("evidence-record", self.out / "evidence.json"),
            ("recreation-record", self.out / "recreation.json"),
            ("verification-record", self.out / "verify.json"),
        ):
            if path.is_file():
                self.assets[name] = file_asset(path, "document", self.out)
        if self.ev.rights != "third-party" and self.ev.source.is_file():
            self.assets["source-video"] = file_asset(
                self.ev.source,
                "video",
                self.out,
                duration=seconds(str(self.ev.source_duration)),
                frameRate=ratio(self.ev.fps),
                license=f"rights: {self.ev.rights}",
            )
        document: JSON = {
            "$schema": "urn:mcx:schema:1.0.0",
            "specVersion": SPEC_VERSION,
            "documentId": ident(
                "videorea-" + _sha256(self.out / "recreate.scene.xml")[:16]
            ),
            "revision": 1,
            "title": f"Recreation of {self.ev.source.name} {self.ev.start:.3f}-{self.ev.end:.3f} s",
            "status": "draft",
            "entryCompositionId": "main",
            "colorManagement": dict(
                spaces=dict(
                    srgb=dict(
                        encoding="srgb",
                        primaries="sRGB-Rec709",
                        whitePoint="D65",
                        reference="display",
                    )
                ),
                workingSpace="srgb",
                alpha="premultiplied-linear",
            ),
            "extensions": {"videorea.composite.space": self._blend_space(project)},
            "assets": self.assets,
            "compositions": {"main": main},
            "editorial": self._editorial(),
            "deliveries": {"main": self._delivery()},
            "production": self._production(),
        }
        if self.text_styles:
            document["textStyles"] = self.text_styles
        observations = self._observations()
        if observations:
            document["observations"] = observations
        return document


# -------------------------------------------------------------------- validation


def _reduced(value: Any, where: str, errors: list[str]) -> None:
    if isinstance(value, dict) and set(value) == {"n", "d"}:
        n, d = value["n"], value["d"]
        if not isinstance(n, int) or not isinstance(d, int) or d < 1:
            errors.append(f"{where}: rational needs integer n and d >= 1")
        elif math.gcd(abs(n), d) != 1:
            errors.append(f"{where}: rational {n}/{d} is not reduced")


def _walk_values(value: Any, where: str, errors: list[str], spaces: set[str]) -> None:
    if isinstance(value, dict):
        _reduced(value, where, errors)
        if set(value) == {"space", "rgba"} and value["space"] not in spaces:
            errors.append(f"{where}: undeclared colour space {value['space']!r}")
        if (
            "start" in value
            and "duration" in value
            and isinstance(value["duration"], dict)
        ):
            if value["duration"].get("n", 0) < 0:
                errors.append(f"{where}: negative duration")
        for k, v in value.items():
            _walk_values(v, f"{where}/{k}", errors, spaces)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _walk_values(v, f"{where}/{i}", errors, spaces)
    elif isinstance(value, float) and not math.isfinite(value):
        errors.append(f"{where}: non-finite number")


def _as_fraction(time: JSON) -> Fraction:
    return Fraction(int(time["n"]), int(time["d"]))


def _no_cycles(items: dict[str, JSON], where: str, errors: list[str]) -> None:
    for start in items:
        seen = set()
        current: str | None = start
        while current is not None:
            if current in seen:
                errors.append(f"{where}: parent cycle through {start!r}")
                break
            seen.add(current)
            parent = items[current].get("parentId") if current in items else None
            if parent is not None and parent not in items:
                errors.append(f"{where}/{current}: unknown parent {parent!r}")
                break
            current = parent


def semantic_errors(document: JSON) -> list[str]:
    """The semantic subset the spec names that the structural schema cannot express."""
    errors: list[str] = []
    spaces = set((document.get("colorManagement") or {}).get("spaces") or {})
    _walk_values(document, "", errors, spaces)
    if (document.get("colorManagement") or {}).get("workingSpace") not in spaces:
        errors.append("colorManagement: workingSpace is not a declared space")
    compositions = document.get("compositions") or {}
    assets = document.get("assets") or {}
    styles = document.get("textStyles") or {}
    if document.get("entryCompositionId") not in compositions:
        errors.append("entryCompositionId does not name a composition")
    for style_id, style in styles.items():
        for font in style.get("fontAssetIds", []):
            if assets.get(font, {}).get("kind") != "font":
                errors.append(f"textStyles/{style_id}: {font!r} is not a font asset")
    for comp_id, comp in compositions.items():
        where = f"compositions/{comp_id}"
        nodes = comp.get("nodes") or {}
        duration = _as_fraction(comp["duration"])
        _no_cycles(nodes, where, errors)
        covered = {n for p in comp.get("passes", []) for n in p.get("nodeIds", [])}
        for pass_index, item in enumerate(comp.get("passes", [])):
            for n in item.get("nodeIds", []):
                if n not in nodes:
                    errors.append(f"{where}/passes/{pass_index}: unknown node {n!r}")
        for node_id, node in nodes.items():
            if node_id not in covered and node.get("parentId") is None:
                errors.append(f"{where}/nodes/{node_id}: root node is in no pass")
            if "range" in node:
                start = _as_fraction(node["range"]["start"])
                end = start + _as_fraction(node["range"]["duration"])
                if start < 0 or end > duration:
                    errors.append(
                        f"{where}/nodes/{node_id}: range outside the composition"
                    )
            kind = node.get("kind")
            if kind == "text" and node.get("text", {}).get("styleId") not in styles:
                errors.append(f"{where}/nodes/{node_id}: unknown text style")
            if kind in ("image", "video"):
                asset = assets.get(node.get("media", {}).get("assetId", ""))
                if asset is None or asset.get("kind") != kind:
                    errors.append(
                        f"{where}/nodes/{node_id}: media asset is not a {kind}"
                    )
            if kind == "shape" and "shape" not in node:
                errors.append(f"{where}/nodes/{node_id}: shape node without shape")
        for track_id, track in (comp.get("tracks") or {}).items():
            target = track["target"]
            node = nodes.get(target["id"]) if target["collection"] == "node" else None
            if node is None:
                errors.append(f"{where}/tracks/{track_id}: target node missing")
            else:
                cursor: Any = node
                for part in target["path"].split("/")[1:]:
                    cursor = cursor.get(part) if isinstance(cursor, dict) else None
                if cursor is None:
                    errors.append(
                        f"{where}/tracks/{track_id}: path {target['path']} is not a leaf of the node"
                    )
            times = [_as_fraction(k["time"]) for k in track.get("keys", [])]
            if any(b <= a for a, b in zip(times, times[1:])):
                errors.append(
                    f"{where}/tracks/{track_id}: keys do not strictly increase"
                )
        audio = comp.get("audio")
        if audio is not None:
            if audio["masterBusId"] not in audio["buses"]:
                errors.append(f"{where}/audio: master bus missing")
            for clip_id, clip in audio.get("clips", {}).items():
                if assets.get(clip["assetId"], {}).get("kind") != "audio":
                    errors.append(f"{where}/audio/clips/{clip_id}: asset is not audio")
                if clip["busId"] not in audio["buses"]:
                    errors.append(f"{where}/audio/clips/{clip_id}: unknown bus")
    editorial = (document.get("editorial") or {}).get("items") or {}
    _no_cycles(editorial, "editorial", errors)
    for item_id, item in editorial.items():
        parent = editorial.get(item.get("parentId", ""), None)
        if parent is not None and item.get("parentId") in editorial:
            s0 = _as_fraction(parent["range"]["start"])
            e0 = s0 + _as_fraction(parent["range"]["duration"])
            s1 = _as_fraction(item["range"]["start"])
            e1 = s1 + _as_fraction(item["range"]["duration"])
            if s1 < s0 or e1 > e0:
                errors.append(f"editorial/{item_id}: range outside its parent")
        for binding in item.get("bindings", []):
            comp = compositions.get(binding["compositionId"])
            if comp is None or binding["nodeId"] not in comp.get("nodes", {}):
                errors.append(f"editorial/{item_id}: binding does not resolve")
        if item.get("kind") == "shot":
            take = editorial.get(item.get("selectedTakeId", ""))
            if (
                take is None
                or take.get("kind") != "take"
                or take.get("parentId") != item_id
            ):
                errors.append(
                    f"editorial/{item_id}: selected take is not a take of this shot"
                )
        if item.get("kind") == "take":
            comp = compositions.get(item.get("takeCompositionId", ""))
            if comp is None:
                errors.append(f"editorial/{item_id}: take composition missing")
            else:
                s = _as_fraction(item["sourceRange"]["start"])
                e = s + _as_fraction(item["sourceRange"]["duration"])
                if s < 0 or e > _as_fraction(comp["duration"]):
                    errors.append(
                        f"editorial/{item_id}: source range outside the take composition"
                    )
    for obs_id, obs in (document.get("observations") or {}).items():
        if obs.get("artifactAssetId") not in assets:
            errors.append(f"observations/{obs_id}: artifact asset missing")
        scope = obs.get("scope") or {}
        if "editorialItemId" in scope and scope["editorialItemId"] not in editorial:
            errors.append(
                f"observations/{obs_id}: scope names an unknown editorial item"
            )
        if "compositionId" in scope and scope["compositionId"] not in compositions:
            errors.append(f"observations/{obs_id}: scope names an unknown composition")
    for delivery_id, delivery in (document.get("deliveries") or {}).items():
        if delivery.get("color", {}).get("space") not in spaces:
            errors.append(f"deliveries/{delivery_id}: output colour space undeclared")
    return errors


def validate_mcx(document: JSON) -> list[str]:
    """Structural (JSON Schema) and semantic errors of an MCX document; empty when valid."""
    schema = json.loads(SCHEMA_PATH.read_text())
    validator = jsonschema.Draft202012Validator(
        schema, format_checker=jsonschema.FormatChecker()
    )
    errors = [
        "/" + "/".join(str(p) for p in e.absolute_path) + ": " + e.message[:200]
        for e in sorted(
            validator.iter_errors(document),
            key=lambda e: list(map(str, e.absolute_path)),
        )
    ]
    if not errors:
        errors = semantic_errors(document)
    return errors


# ------------------------------------------------------------------------ entry


def export_mcx(
    evidence_path: Path,
    out_dir: Path,
    source: Path | None = None,
    engine: Path | None = None,
) -> JSON:
    """Write out_dir/recreate.mcx.json from the recreation already in out_dir; returns a summary."""
    ev = load_evidence(evidence_path)
    if source is not None:
        ev.source = Path(source)
    out_dir = Path(out_dir)
    scene_path = out_dir / "recreate.scene.xml"
    recreation_path = out_dir / "recreation.json"
    for path, what in (
        (scene_path, "scene"),
        (recreation_path, "recreation record"),
        (out_dir / "recreate.mp4", "render"),
    ):
        if not path.is_file():
            raise RecreateError("recreation_missing", f"{what} not found: {path}")
    try:
        scene = ET.parse(scene_path).getroot()
        recreation = json.loads(recreation_path.read_text())
    except (ET.ParseError, ValueError) as exc:
        raise RecreateError(
            "invalid_mcx", f"cannot read the recreation: {exc}"
        ) from exc
    verification = None
    verified_at = None
    verify_path = out_dir / "verify.json"
    if verify_path.is_file():
        try:
            verification = json.loads(verify_path.read_text())
        except ValueError as exc:
            raise RecreateError(
                "invalid_mcx", f"cannot read verify.json: {exc}"
            ) from exc
        verified_at = (
            datetime.fromtimestamp(verify_path.stat().st_mtime, timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
    exporter = Exporter(
        ev,
        out_dir,
        scene,
        recreation,
        verification,
        verified_at,
        tool_versions(),
        engine_version(engine or Path(recreation.get("engine", ""))),
    )
    document = exporter.document()
    errors = validate_mcx(document)
    if errors:
        raise RecreateError(
            "invalid_mcx", "MCX document rejected:\n" + "\n".join(errors[:25])
        )
    target = out_dir / "recreate.mcx.json"
    old = os.umask(0o077)
    try:
        target.write_text(json.dumps(document, indent=2, allow_nan=False) + "\n")
    finally:
        os.umask(old)
    return dict(
        mcx=str(target),
        document_id=document["documentId"],
        nodes=len(exporter.nodes),
        tracks=len(exporter.tracks),
        assets=len(exporter.assets),
        text_styles=len(exporter.text_styles),
        editorial_items=len(document["editorial"]["items"]),
        observations=len(document.get("observations", {})),
        valid=True,
    )
