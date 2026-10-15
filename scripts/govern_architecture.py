#!/usr/bin/env python3
"""Build the govern architecture diagram as a scene-render document and render it as one 3840x2160 frame.

The content mirrors tools/govern/ARCHITECTURE.md. The scene is built with the sr_core.scene SDK, checked at SDK
level 1 (and by the engine's `validate` when an engine is given), then rendered with `scene-render render`.

    python3 scripts/govern_architecture.py --engine PATH/TO/scene-render [--font-dir DIR]

Outputs go to generated/govern-architecture/ (directory mode 700, file mode 600). The SDK is the `sr-core` package
(`pip install sr-core`, or PYTHONPATH pointing at an sr-core checkout).
"""

from __future__ import annotations

import argparse
import os
import shutil
import struct
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

WIDTH, HEIGHT = 3840, 2160
REPO = Path(__file__).resolve().parents[1]
OUT_DIR = REPO / "generated" / "govern-architecture"
FONT_DIR = Path("/usr/share/fonts/truetype/dejavu")
FONTS = {
    "sans": ("DejaVuSans.ttf", "DejaVu Sans", 400),
    "bold": ("DejaVuSans-Bold.ttf", "DejaVu Sans", 700),
    "mono": ("DejaVuSansMono.ttf", "DejaVu Sans Mono", 400),
    "monob": ("DejaVuSansMono-Bold.ttf", "DejaVu Sans Mono", 700),
}

BG = "#0D1117"
PANEL = "#161B22"
EDGE = "#30363D"
TEXT = "#E6EDF3"
MUTED = "#9DA7B3"
CONTROL = "#58A6FF"
EXECUTION = "#3FB950"
MODEL = "#BC8CFF"
OWNER = "#F2CC60"
STATE = "#FF9E64"
REMEDY = "#39C5CF"

# What each colour and line style means; drawn as the legend in the header.
LEGEND = [
    ("swatch", CONTROL, "Control: lanes, processes, CLI"),
    ("swatch", EXECUTION, "Execution: jobs, resources, events"),
    ("swatch", MODEL, "Model work: agents, steps, queue"),
    ("swatch", OWNER, "Owner: gates, approvals, phone"),
    ("swatch", STATE, "State: files and ledgers"),
    ("swatch", "#F85149", "Common waste of tokens"),
    ("swatch", REMEDY, "What govern does instead"),
    ("dash", MUTED, "Dashed: crosses a network"),
]


class BuildError(Exception):
    """The scene failed a check, or the engine failed to validate or render it."""


@dataclass(frozen=True)
class Card:
    key: str
    title: str
    modules: str
    body: str
    color: str


ACTORS = [
    Card("session", "Working session", "Claude Code · Codex · Grok",
         "Works one lane from its brief.", CONTROL),
    Card("owner", "Owner", "terminal · desk · command center",
         "Decides at gates in their own words; grants peers and mesh joins.", OWNER),
    Card("phone", "Paired phone", "Android app",
         "Follows lanes; signs approvals.", OWNER),
    Card("external", "External systems", "CI · providers · adapters",
         "Deliver correlated events.", EXECUTION),
    Card("mesh-hosts", "Mesh hosts", "NAME@HOST · 30-day certificates",
         "Address agents across hosts; policy and runs stay local.", MODEL),
    Card("runners", "Headless runners", "codex exec · claude -p · grok",
         "One sealed session per message.", MODEL),
]

# The front doors: every way into govern's code.
DOORS = [
    Card("cli", "govern CLI", "bin/govern → govern.ts",
         "One short process per command: strict flags, lane lock, ledger append.", CONTROL),
    Card("center", "center serve  :5004", "center.ts · telemetry.ts",
         "Loopback, bearer token; read-only.", OWNER),
    Card("remote", "remote serve  :5002", "remote*.ts · govern-remote/2",
         "Loopback, else TLS; signed actions.", OWNER),
    Card("events", "event-listen  :5001", "event-server.ts",
         "Loopback; bearer token; typed JSON.", EXECUTION),
    Card("peer", "peer serve  :5003", "peer.ts · mesh.ts · govern-peer/2",
         "Ed25519-signed deliver, directory, telemetry; mesh join, sync.", MODEL),
]

SUBSYSTEMS = [
    Card("workspace", "Workspace and processes", "workspace.ts · process.ts · shape.ts",
         "Finds the workspace, never guessed; loads process JSON; typed parse of every file.", CONTROL),
    Card("lanes", "Lanes", "project.ts · lane-lock.ts",
         "A lane (Project in the code) is one instance of a process: govern.json, brief, advance.", CONTROL),
    Card("business", "Business graph", "business.ts · business-schema.ts · fanout.ts",
         "Routes, parallel stages, typed case data, human tasks, policies, bounded loops.", CONTROL),
    Card("lifecycle", "Lifecycle", "lifecycle*.ts · event-server.ts",
         "Timers and escalation, correlated events, retries, subprocesses.", EXECUTION),
    Card("jobs", "Jobs", "jobs.ts · locks.ts · lockwait.ts",
         "Detached runs; wait blocks with no model; a timeout kills the whole tree.", EXECUTION),
    Card("resources", "Resources and budgets", "resources.ts · slice*.ts · reap.ts · allowances.ts",
         "Machines and services with locks; recipe jobs; reaping; allowances.", EXECUTION),
    Card("steps", "Verified model steps", "codex.ts · rules.ts",
         "govern ask: JSON schema and house rules, one repair, exit 3 when unverified.", MODEL),
    Card("caps", "Capabilities", "caps.ts · capcheck.ts",
         "Profiles grant capabilities by side effect: read, write, spend, publish, push.", MODEL),
    Card("conversations", "Conversations", "conversation*.ts (7 modules)",
         "Durable serial turns, streamed events, cancellation, explicit recovery.", MODEL),
    Card("queue", "Task queue", "queue · replycheck · sessions · grokhome · peer-id · peer · mesh · agents · "
         "telemetry · center",
         "Checked replies; signed relay across the mesh.", MODEL),
    Card("gates", "Owner gates", "approval.ts",
         "Sessions work lanes; only words the owner typed approve a gate.", OWNER),
    Card("surfaces", "Owner surfaces and measurement", "desk · remote* · artifacts · usage · tune · decide",
         "The desk, the phone API, artifact digests, token usage.", OWNER),
]

STATE_TREE = """<workspace>/.govern/
├─ config.json
├─ processes/*.json
├─ capabilities/
├─ projects/<slug>/
│  ├─ govern.json
│  ├─ govern/ledger.jsonl
│  ├─ govern/jobs/<id>/
│  ├─ govern/ask/
│  └─ artifacts/
├─ queue/
│  ├─ open/ claimed/
│  ├─ done/ failed/
│  └─ ledger.jsonl
└─ state/
   ├─ conversations/
   ├─ lane-locks/ locks/
   ├─ remote/
   ├─ peer/
   │  ├─ host.json
   │  ├─ peers.json
   │  ├─ mesh.json
   │  ├─ mesh-registrar.json
   │  ├─ agents.json
   │  ├─ received.json
   │  └─ directory.json
   └─ ledger.jsonl"""

STATE_NOTES = [
    ("govern.json", "stage · decisions · approvals · commands · files"),
    ("ledger.jsonl", "append-only: segments, checks, advances, asks, runs, usage"),
    ("jobs/<id>/", "job.json · log · exit · ledgered"),
    ("artifacts/", "bytes · sha256 · reviews"),
]

FLOW = [
    ("new", "govern new", "lane at the first stage"),
    ("work", "govern work", "segment + brief"),
    ("cmd", "cmd · file", "name the lane's commands, files"),
    ("run", "run --bg · wait", "no model waits"),
    ("check", "check", "stage's exit command"),
    ("approve", "approve --quote", "owner's own words"),
    ("advance", "advance", "check, gate, deps pass"),
]

DEV_STAGES = ["plan", "build", "test", "review", "done"]
# Lanes drawn as instances of the dev process. ops/govern is govern's own lane on dev (SKILL.md); the others are
# placeholders, marked as examples on the frame.
LANE_EXAMPLES = [("<slug-a>", "build"), ("ops/govern", "test"), ("<slug-b>", "done")]

# Where agent tokens go (SKILL.md names these four), what govern does instead, and how it is measured.
TOKENS = [
    ("Re-reading the whole history on every call", "govern work · brief",
     "Each session starts from a compact brief: stage, exit condition, approvals, files, commands, the last 3 jobs "
     "and the last 8 decisions. Decisions go to govern note, not to the chat."),
    ("A model polling long jobs", "run --bg · wait",
     "Code blocks on the job (up to 540 s per call), then prints the exit code, new files and the last 12 log lines. "
     "No tokens while it runs; govern usage counts sleep polls."),
    ("Review-and-fix agent cascades", "govern ask · no subagents",
     "One-shot steps checked against a JSON schema and house rules, one automatic repair, exit 3 when unverified. "
     "One session works one lane."),
    ("Sessions messaging each other", "task queue · dispatch",
     "Dispatch is code. Each message gets one fresh sealed session with only the message, its thread and named "
     "files (at most 40,000 characters inlined); --to auto picks the cheapest runner whose replies pass."),
]
MEASURE = ("Measured, not assumed", "govern ctx · tune · usage",
           "A warning above 150k tokens per call; tune measures hourly and moves the compaction window (at most every "
           "6 h); usage reports tokens per segment against the chat baseline. Pilot: the same fact-check took 56k tokens on Codex, 122k on claude -p.")
SINK = "#F85149"

# How actors and front doors share rows: each actor sits level with its door, so every arrow is a straight run.
ROW_HEIGHTS: list[float | None] = [124, 124, 136, 146, 136, 166, None]   # None takes what is left
ACTOR_ROWS = {"session": (0, 0), "owner": (1, 2), "phone": (3, 3), "external": (4, 4), "mesh-hosts": (5, 5),
              "runners": (6, 6)}   # actor -> first and last row it spans
DOOR_ROWS = {"cli": (0, 1), "center": (2, 2), "remote": (3, 3), "events": (4, 4), "peer": (5, 5)}  # door -> first and last row it spans
# (row, direction, colour, label, label width, dashed); "in": actor -> door, "out": grid -> actor through a row with
# no door, "both": a pair of arrows between actor and door.
LINKS = [
    (0, "in", CONTROL, "govern <cmd>", 128, False),
    (1, "in", OWNER, "commands", 124, False),
    (2, "in", OWNER, "browser", 110, False),
    (3, "in", OWNER, "HTTPS", 110, True),
    (4, "in", EXECUTION, "POST", 110, False),
    (5, "both", MODEL, "HTTPS", 110, True),
    (6, "out", MODEL, "dispatch", 130, False),
]
CAPTION_ROW: int | None = None     # the doors' caption goes in this row of the doors column (None: no caption)
CARD_SIZES = (26, 21)           # title and body size of actor and door cards
HEADER_META = "govern.ts + 54 lib modules · 4 servers · no daemon"
TREE_SIZE = 22                  # font size of the state tree
GRID_ROWS = ["control", "execution", "model work", "hand-off and owner"]   # what each grid row holds
DRAFT_NOTE: str | None = None   # a banner across the header, for drafts of unmerged work


def _sdk():
    try:
        import sr_core.scene as sdk
    except ImportError as exc:  # pragma: no cover - environment guard
        raise BuildError("sr_core is not importable: pip install sr-core, or set PYTHONPATH to an sr-core checkout") from exc
    return sdk


class Diagram:
    """Accumulates shapes, text and connectors into one scene; each helper returns the id it created."""

    def __init__(self, font_dir: Path = FONT_DIR) -> None:
        sdk = _sdk()
        self.scene = sdk.Scene(version="auto")
        self.scene.add_project(width=WIDTH, height=HEIGHT, fps="1", duration=1, background=BG, supersample=2)
        self.assets = self.scene.add_assets()
        for fid, (fname, family, weight) in FONTS.items():
            path = font_dir / fname
            if not path.is_file():
                raise BuildError(f"font not found: {path} (pass --font-dir)")
            self.assets.add_font(id=fid, src=str(path), family=family, weight=weight)
        self.comp = self.scene.add_composition()
        self._n = 0

    def _id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}{self._n}"

    def box(self, x: float, y: float, w: float, h: float, *, fill: str = PANEL, stroke: str = EDGE,
            width: float = 3, radius: float = 18, z: int = 0, dash: list[float] | None = None, key: str | None = None) -> str:
        sid = key or self._id("box")
        shape = self.comp.add_shape(id=sid, shape="rect", x=x, y=y, width=w, height=h, radius=radius, fill=fill,
                                    stroke=stroke, strokeWidth=width, z=z)
        if dash:
            shape.dash = dash
        return sid

    def text(self, x: float, y: float, w: float, h: float, runs: list[tuple[str, str, float, str]], *,
             align: str = "start", valign: str = "top", line_height: float = 1.3, z: int = 2) -> str:
        """runs: (text, font id, size, colour). The asset's base size is the first run's."""
        tid = self._id("txt")
        asset = self.assets.add_text(id=tid, width=int(w), height=int(h), size=runs[0][2], color=runs[0][3],
                                     align=align, verticalAlign=valign, lineHeight=line_height)
        for content, font, size, color in runs:
            span = asset.add_span(fontAsset=font, size=size, color=color)
            span.content = content
        self.comp.add_layer(id=self._id("lay"), asset=tid, x=x, y=y, z=z)
        return tid

    def label(self, content: str, color: str = MUTED, size: float = 24, w: int = 420) -> str:
        tid = self._id("lbl")
        asset = self.assets.add_text(id=tid, width=w, height=int(size * 1.6), size=size, color=color, align="center",
                                     wrap="none", background=BG, backgroundPadding=6, backgroundRadius=6)
        span = asset.add_span(fontAsset="sans", size=size, color=color)
        span.content = content
        return tid

    def arrow(self, src: str, dst: str, *, color: str = MUTED, src_anchor: str = "auto", dst_anchor: str = "auto",
              route: str = "orthogonal", label: str | None = None, dashed: bool = False, z: int = 1) -> None:
        conn = self.comp.add_connector(id=self._id("arr"), from_=src, to=dst, fromAnchor=src_anchor,
                                       toAnchor=dst_anchor, route=route, stroke=color, strokeWidth=4,
                                       markerEnd="arrow", markerSize=4, fromGap=6, toGap=8, z=z)
        if dashed:
            conn.dash = [14, 10]
        if label:
            conn.label = label

    def arrow_xy(self, x0: float, y0: float, x1: float, y1: float, *, color: str = MUTED,
                 label: str | None = None, dashed: bool = False, z: int = 1, label_offset: float = -26) -> None:
        conn = self.comp.add_connector(id=self._id("arr"), fromX=x0, fromY=y0, toX=x1, toY=y1, route="straight",
                                       stroke=color, strokeWidth=4, markerEnd="arrow", markerSize=4, z=z,
                                       labelOffset=label_offset)
        if dashed:
            conn.dash = [14, 10]
        if label:
            conn.label = label

    def section(self, x: float, y: float, w: float, title: str, color: str) -> None:
        self.comp.add_shape(id=self._id("bar"), shape="rect", x=x, y=y + 8, width=8, height=34, fill=color, z=2)
        self.text(x + 22, y, w - 22, 50, [(title.upper(), "bold", 30, color)], line_height=1.0)

    def card(self, x: float, y: float, w: float, h: float, c: Card, *, title_size: float = 34,
             body_size: float = 25) -> str:
        bid = self.box(x, y, w, h, key=c.key)
        self.comp.add_shape(id=self._id("acc"), shape="rect", x=x, y=y, width=10, height=h, fill=c.color,
                            cornerRadii=[18, 0, 0, 18], z=1)
        pad = 34
        self.text(x + pad, y + 24, w - pad - 24, h - 40, [
            (c.title + "\n", "bold", title_size, TEXT),
            (c.modules + "\n", "mono", body_size - 3, c.color + "B3"),
            (c.body, "sans", body_size, MUTED),
        ], line_height=1.32)
        return bid


def build(font_dir: Path = FONT_DIR) -> object:
    d = Diagram(font_dir)
    m = 80

    # Header.
    d.text(m, 52, 2300, 110, [("govern", "bold", 92, TEXT), ("  architecture", "sans", 92, MUTED)], line_height=1.0)
    d.text(m, 168, 2700, 60, [(
        "Runs lanes of agent work through the checked stages of a process, with few tokens. "
        "State lives in files; code does the waiting; models do the judgement; gates open on the owner's words.",
        "sans", 30, MUTED)], line_height=1.25)
    if DRAFT_NOTE:
        d.box(2960, 50, 800, 160, fill="#2A1215", stroke=SINK, width=3, radius=14, key="draft")
        d.text(2976, 58, 768, 144, [(DRAFT_NOTE, "bold", 23, SINK), ("\n" + HEADER_META, "sans", 21, TEXT)],
               align="center", valign="middle", line_height=1.3)
    else:
        d.text(2900, 62, 860, 140, [
            ("super-tools / tools/govern\n", "mono", 26, TEXT),
            ("TypeScript on Node (type stripping)\n", "sans", 24, MUTED),
            (HEADER_META, "sans", 24, MUTED),
        ], align="end", line_height=1.35)
    lx0, ly0, lcol, lrow = 1130, 58, 450, 46
    for i, (kind, color, text) in enumerate(LEGEND):
        r_, k_ = divmod(i, 4)
        x, y = lx0 + k_ * lcol, ly0 + r_ * lrow
        if kind == "swatch":
            d.comp.add_shape(id=d._id("key"), shape="rect", x=x, y=y + 4, width=28, height=28, radius=6, fill=color)
        else:
            d.comp.add_shape(id=d._id("key"), shape="line", x=x - 4, y=y + 4, width=40, height=28, stroke=color,
                             strokeWidth=4, dash=[10, 7])
        d.text(x + 44, y + 2, lcol - 50, 36, [(text, "sans", 21, TEXT)], valign="middle", line_height=1.0)
    d.comp.add_shape(id="rule", shape="rect", x=m, y=250, width=WIDTH - 2 * m, height=2, fill=EDGE)

    top = 290
    body_y = top + 70          # first row of every column
    body_h = 1150              # height shared by the four columns
    gap = 26
    ax, aw = m, 510            # actors
    fx, fw = ax + aw + 130, 500  # front doors
    gx, gw = fx + fw + 80, 1520  # subsystem grid
    sx = gx + gw + 90          # state
    sw = WIDTH - m - sx

    # Actors and doors share rows, so every actor sits level with its door.
    assert sorted(ACTOR_ROWS) == sorted(c.key for c in ACTORS), "every actor has rows"
    assert max(last for _, last in ACTOR_ROWS.values()) == len(ROW_HEIGHTS) - 1, "one height per row"
    fixed = sum(h for h in ROW_HEIGHTS if h is not None)
    rest = body_h - fixed - (len(ROW_HEIGHTS) - 1) * gap
    rows, y = [], body_y
    for h in ROW_HEIGHTS:
        rows.append((y, rest if h is None else h))
        y += rows[-1][1] + gap

    def mid(i: int) -> float:
        return rows[i][0] + rows[i][1] / 2

    ts, bs = CARD_SIZES
    d.section(ax, top, aw, "Actors", OWNER)
    for c in ACTORS:
        first, last = ACTOR_ROWS[c.key]
        ay0, ah_ = rows[first][0], rows[last][0] + rows[last][1] - rows[first][0]
        d.card(ax, ay0, aw, ah_, c, title_size=ts, body_size=bs)

    d.section(fx, top, fw, "Front doors", CONTROL)
    door_mid = {}
    for c in DOORS:
        first, last = DOOR_ROWS[c.key]
        dy0, dh = rows[first][0], rows[last][0] + rows[last][1] - rows[first][0]
        d.card(fx, dy0, fw, dh, c, title_size=ts, body_size=bs)
        door_mid[c.key] = (dy0 + dh / 2, c.color)

    # Subsystem grid: 3 columns x 4 rows; the queue sits bottom-left, level with the runners.
    d.section(gx, top, gw, "Subsystems (tools/govern/lib)", MODEL)
    key_runs: list[tuple[str, str, float, str]] = [("rows: ", "sans", 21, MUTED)]
    for i, (name, color) in enumerate(zip(GRID_ROWS, [CONTROL, EXECUTION, MODEL, OWNER])):
        key_runs.append((name + ("  ·  " if i < len(GRID_ROWS) - 1 else ""), "bold", 21, color))
    d.text(gx + 760, top + 8, gw - 760, 40, key_runs, align="end")
    cols, grows, cg = 3, 4, 26
    cw = (gw - (cols - 1) * cg) / cols
    ch = (body_h - (grows - 1) * cg) / grows
    by_key = {c.key: c for c in SUBSYSTEMS}
    order = ["workspace", "lanes", "business",
             "lifecycle", "jobs", "resources",
             "steps", "caps", "conversations",
             "queue", "gates", "surfaces"]
    assert sorted(order) == sorted(by_key), "grid order must place every subsystem once"
    for i, key in enumerate(order):
        r, k = divmod(i, cols)
        d.card(gx + k * (cw + cg), body_y + r * (ch + cg), cw, ch, by_key[key], title_size=30, body_size=24)
    queue_y = body_y + 3 * (ch + cg)
    out_rows = [row for row, kind, *_ in LINKS if kind == "out"]
    assert all(queue_y < mid(i) < queue_y + ch for i in out_rows), "the runners must sit level with the task queue"

    # State column.
    d.section(sx, top, sw, "State: files, not chats", STATE)
    d.box(sx, body_y, sw, body_h, fill="#1A1410", stroke=STATE, width=4, key="state")
    d.text(sx + 32, body_y + 28, sw - 64, 830, [(STATE_TREE, "mono", TREE_SIZE, TEXT)], line_height=1.36)
    ny = body_y + 830
    d.comp.add_shape(id="state-rule", shape="rect", x=sx + 32, y=ny, width=sw - 64, height=2, fill=EDGE)
    runs: list[tuple[str, str, float, str]] = []
    for name, note in STATE_NOTES:
        runs.append((name + "  ", "monob", 23, STATE))
        runs.append((note + "\n", "sans", 23, MUTED))
    runs.append(("Desk, usage and phone read the ledgers; none keeps its own counters.", "sans", 23, TEXT))
    d.text(sx + 32, ny + 24, sw - 64, body_h - (ny - body_y) - 40, runs, line_height=1.5)

    # Relations: straight runs through the gutters only.
    a0, a1 = ax + aw + 8, fx - 8
    for row, kind, color, text, lw, dashed in LINKS:
        lab = d.label(text, color, 20 if len(text) < 10 else 17, lw)
        if kind == "in":
            d.arrow_xy(a0, mid(row), a1, mid(row), color=color, label=lab, dashed=dashed)
        elif kind == "out":
            d.arrow_xy(gx - 8, mid(row), a0, mid(row), color=color, label=lab, dashed=dashed)
        else:  # both: in above the middle, out below it
            d.arrow_xy(a0, mid(row) - 16, a1, mid(row) - 16, color=color, label=lab, dashed=dashed)
            d.arrow_xy(a1, mid(row) + 16, a0, mid(row) + 16, color=color, dashed=dashed)
    # One bus from every door into lib/, entering the grid between rows so it names no single subsystem.
    bus_x = fx + fw + 34
    mids = [y_ for y_, _ in door_mid.values()]
    for y_, color in door_mid.values():
        d.comp.add_connector(id=d._id("tap"), fromX=fx + fw + 6, fromY=y_, toX=bus_x, toY=y_, route="straight",
                             stroke=color, strokeWidth=4, z=1)
    d.comp.add_shape(id="bus", shape="rect", x=bus_x - 3, y=min(mids) - 2, width=6, height=max(mids) - min(mids) + 4,
                     fill=TEXT, z=1)
    entry = body_y + 2 * (ch + cg) - cg / 2
    assert min(mids) <= entry <= max(mids), "the bus must reach the grid entry"
    d.arrow_xy(bus_x, entry, gx - 4, entry, color=TEXT)
    if CAPTION_ROW is not None:
        d.text(fx, rows[CAPTION_ROW][0] + 2, fw, 70, [(
            "Every door ends in one lane transaction: lock, parse, checks, ledger.",
            "sans", 22, MUTED)], line_height=1.35)
    # One bracket over the whole grid: every subsystem reads and writes the files.
    bx = gx + gw + 22
    d.comp.add_shape(id="bracket", shape="path", x=0, y=0, width=WIDTH, height=HEIGHT, fill="#00000000",
                     stroke=STATE, strokeWidth=4,
                     path=f"M {bx - 12} {body_y} L {bx} {body_y} L {bx} {body_y + body_h} L {bx - 12} {body_y + body_h}")
    bmid = body_y + body_h / 2
    d.arrow_xy(bx + 2, bmid - 14, sx - 6, bmid - 14, color=STATE)
    d.arrow_xy(sx - 6, bmid + 14, bx + 2, bmid + 14, color=STATE)
    d.text(bx + 6, bmid - 96, sx - bx - 10, 70, [("all\nread", "sans", 19, STATE)], align="center", line_height=1.2)
    d.text(bx + 6, bmid + 34, sx - bx - 10, 70, [("all\nwrite", "sans", 19, STATE)], align="center", line_height=1.2)

    # Bottom band: how a lane moves (left) and how govern keeps tokens few (right).
    by = body_y + body_h + 44
    d.comp.add_shape(id="rule2", shape="rect", x=m, y=by - 20, width=WIDTH - 2 * m, height=2, fill=EDGE)
    flow_w = 1700
    d.section(m, by, flow_w, "Process, lanes and how a lane moves", CONTROL)
    n = len(FLOW)
    chip_gap = 26
    chip_w = (flow_w - (n - 1) * chip_gap) / n
    chip_y, chip_h = by + 66, 128
    prev = None
    for i, (key, title, sub) in enumerate(FLOW):
        x = m + i * (chip_w + chip_gap)
        gate = key == "approve"
        color = OWNER if gate else CONTROL
        d.box(x, chip_y, chip_w, chip_h, fill="#1F1A0E" if gate else "#10243F", stroke=color, width=3, key=f"f-{key}")
        d.text(x + 8, chip_y + 16, chip_w - 16, chip_h - 20, [
            (title + "\n", "monob", 22, TEXT),
            (sub, "sans", 20, MUTED),
        ], align="center", line_height=1.3)
        if prev:
            d.arrow(prev, f"f-{key}", color=MUTED, src_anchor="right", dst_anchor="left", route="straight")
        prev = f"f-{key}"
    # The loop back runs 34 px below the chips, clear of their edges.
    work_cx = m + 1 * (chip_w + chip_gap) + chip_w / 2
    adv_cx = m + (n - 1) * (chip_w + chip_gap) + chip_w / 2
    low = chip_y + chip_h + 34
    d.comp.add_connector(id="loop", fromX=adv_cx, fromY=chip_y + chip_h + 4, toX=work_cx, toY=chip_y + chip_h + 6,
                         points=[f"{adv_cx},{low}", f"{work_cx},{low}"], route="straight", stroke=MUTED,
                         strokeWidth=4, markerEnd="arrow", markerSize=4, z=1,
                         label=d.label("next stage", MUTED, 21, 160), labelOffset=0)

    # The process is the template; each lane is an instance of it, sitting at its own current stage.
    dy = chip_y + chip_h + 74
    d.text(m, dy - 6, 220, 80, [("process\n", "bold", 24, TEXT), ("dev.json · template", "mono", 17, MUTED)],
           line_height=1.25)
    stage_w, stage_gap = 200, 40
    stage_x0 = m + 240
    prev = None
    for i, st in enumerate(DEV_STAGES):
        x = stage_x0 + i * (stage_w + stage_gap)
        is_test = st == "test"
        d.box(x, dy - 2, stage_w, 60, fill=PANEL, stroke=EXECUTION if is_test else EDGE, width=3, radius=30,
              key=f"d-{st}")
        d.text(x, dy + 10, stage_w, 40, [(st, "monob", 24, TEXT)], align="center")
        if prev:
            d.arrow(prev, f"d-{st}", color=MUTED, src_anchor="right", dst_anchor="left", route="straight")
        prev = f"d-{st}"
    d.text(stage_x0 + 5 * (stage_w + stage_gap), dy - 2, flow_w - 5 * (stage_w + stage_gap) - 240, 64, [
        ("test passes only\non its check (the suite)", "sans", 19, EXECUTION)], valign="middle", line_height=1.2)

    ly = dy + 108
    d.text(m, ly + 2, 220, 80, [("lanes\n", "bold", 24, TEXT), ("instances, e.g.", "sans", 18, MUTED)],
           line_height=1.25)
    for slug, stage in LANE_EXAMPLES:
        i = DEV_STAGES.index(stage)
        x = stage_x0 + i * (stage_w + stage_gap)
        key = f"lane-{i}"
        d.box(x, ly, stage_w, 84, fill="#10243F", stroke=CONTROL, width=2, radius=12, key=key)
        d.text(x + 8, ly + 10, stage_w - 16, 70, [
            (slug + "\n", "monob", 20, TEXT), ("govern.json", "mono", 17, MUTED)], align="center", line_height=1.3)
        d.arrow(key, f"d-{stage}", color=CONTROL, src_anchor="top", dst_anchor="bottom", route="straight")
    d.text(stage_x0 + 5 * (stage_w + stage_gap), ly + 4, flow_w - 5 * (stage_w + stage_gap) - 240, 84, [
        ("one folder each,\nat its own stage", "sans", 19, CONTROL)], valign="middle",
        line_height=1.2)
    d.text(m, HEIGHT - 50, flow_w, 34, [(
        "Sources: tools/govern — README.md, PURPOSE.md, SKILL.md, ARCHITECTURE.md, REMOTE.md, BUSINESS.md, "
        "LIFECYCLE.md, ITERATION.md, CONVERSATIONS.md, lib/", "sans", 20, MUTED)], line_height=1.35)

    tx = m + flow_w + 90
    tw = WIDTH - m - tx
    d.section(tx, by, tw, "How govern keeps tokens few", REMEDY)
    sink_w, row_h, row_gap = 470, 88, 10
    rem_x = tx + sink_w + 70
    rem_w = WIDTH - m - rem_x
    d.text(tx, by + 54, sink_w, 30, [("COMMON WASTE OF AGENT TOKENS", "bold", 19, SINK)])
    d.text(rem_x, by + 54, rem_w, 30, [("WHAT GOVERN DOES INSTEAD", "bold", 19, REMEDY)])
    for i, (sink, title, body) in enumerate(TOKENS):
        ry = by + 88 + i * (row_h + row_gap)
        d.box(tx, ry, sink_w, row_h, fill="#2A1215", stroke=SINK, width=2, radius=14, key=f"sink{i}")
        d.text(tx + 18, ry + 8, sink_w - 36, row_h - 16, [(sink, "bold", 23, TEXT)], valign="middle",
               line_height=1.2)
        d.box(rem_x, ry, rem_w, row_h, fill=PANEL, stroke=EDGE, width=2, radius=14, key=f"cure{i}")
        d.text(rem_x + 18, ry + 7, rem_w - 36, row_h - 12, [
            (title + "   ", "monob", 21, REMEDY),
            (body, "sans", 20, TEXT),
        ], valign="middle", line_height=1.28)
        d.arrow(f"sink{i}", f"cure{i}", color=SINK, src_anchor="right", dst_anchor="left", route="straight")
    # Measurement is not a waste: it spans both columns, under its own heading.
    my = by + 88 + len(TOKENS) * (row_h + row_gap)
    d.box(tx, my, tw, row_h, fill="#0E2326", stroke=REMEDY, width=2, radius=14, key="measured")
    d.text(tx + 18, my + 7, tw - 36, row_h - 12, [
        (MEASURE[0].upper() + "   ", "bold", 21, REMEDY),
        (MEASURE[1] + "   ", "monob", 21, REMEDY),
        (MEASURE[2], "sans", 20, TEXT),
    ], valign="middle", line_height=1.28)
    return d.scene


def check(scene) -> None:
    findings = scene.check()
    if findings:
        raise BuildError("scene check failed:\n" + "\n".join(str(f) for f in findings))


def png_size(path: Path) -> tuple[int, int]:
    head = path.read_bytes()[:24]
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        raise BuildError(f"{path} is not a PNG")
    return struct.unpack(">II", head[16:24])


def run_engine(engine: str, *args: str) -> str:
    proc = subprocess.run([engine, *args], capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        raise BuildError(f"{engine} {' '.join(args)} exited {proc.returncode}:\n{proc.stdout}{proc.stderr}")
    return proc.stdout


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--engine", default=shutil.which("scene-render"),
                    help="the scene-render binary (default: scene-render on PATH)")
    ap.add_argument("--font-dir", type=Path, default=FONT_DIR,
                    help=f"folder holding the DejaVu Sans and Sans Mono TTFs (default: {FONT_DIR})")
    ap.add_argument("--out", type=Path, default=OUT_DIR, help=f"output folder (default: {OUT_DIR})")
    ap.add_argument("--scene-only", action="store_true", help="write and check the scene; do not validate or render")
    a = ap.parse_args(argv)
    try:
        scene = build(a.font_dir)
        check(scene)
        a.out.mkdir(parents=True, exist_ok=True)
        os.chmod(a.out, 0o700)
        xml = a.out / "govern-architecture.scene.xml"
        xml.write_bytes(scene.to_bytes(layout="pretty"))
        os.chmod(xml, 0o600)
        print(f"wrote {xml}")
        if a.scene_only:
            return 0
        if not a.engine:
            raise BuildError("no scene-render engine: pass --engine")
        print(run_engine(a.engine, "validate", str(xml)).strip())
        png = a.out / "govern-architecture.png"
        print(run_engine(a.engine, "render", str(xml), "--time", "0", "-o", str(png)).strip())
        os.chmod(png, 0o600)
        size = png_size(png)
        if size != (WIDTH, HEIGHT):
            raise BuildError(f"{png} is {size[0]}x{size[1]}, expected {WIDTH}x{HEIGHT}")
        print(f"checked {png}: {size[0]}x{size[1]}")
    except BuildError as e:
        print(f"govern_architecture: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
