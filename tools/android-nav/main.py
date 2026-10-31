#!/usr/bin/env python3
"""
android-nav — Install an Android app and capture all of its navigation.

Drives a connected device or emulator over `adb`: installs an APK (or targets an
already-installed package), launches it, and then systematically *explores* the
app's UI — tapping through every reachable screen — recording a screenshot and
the full view hierarchy of each distinct state plus the transitions between them.
The result is a navigation graph you can browse offline (index.html), the raw
graph (graph.json), and per-state screenshots + UI dumps.

Engine: the Android platform tools. No Python packages are required — everything
goes through the `adb` CLI (uiautomator for the view hierarchy, `screencap` for
images, `input` for taps). The only hard requirements are `adb` on PATH and one
reachable device/emulator with USB debugging enabled.

How "all the navigation" is approached: a model-based explorer. Each screen is
fingerprinted from its activity + interactive elements; unseen screens are added
to a graph and their clickable/long-clickable elements become a frontier of
untried actions. The explorer drills in, backs out, and relaunches to reach
unexplored actions until the frontier is exhausted or a budget (steps / states /
time) is hit.

NOTE: No claim here should be taken for granted. A generic crawler cannot
guarantee total coverage of a *specific* app: gated flows (login, OTP, payment),
WebViews and Compose surfaces with no resource-ids, non-deterministic content,
and anti-automation measures all limit what is reachable. Coverage is
best-effort and bounded; inspect the output to see what was actually captured.
"""

from __future__ import annotations

# MANPAGE >>>
# NAME
#     android-nav — install an Android app and capture all of its navigation
# NEEDS
#     binary: python3, adb; Android device/emulator; credential: none; service: none.
# SYNOPSIS
#     android-nav (--apk FILE | --package NAME) [--serial SERIAL]
#                 [--max-steps N] [--max-states N] [--time-budget SEC]
#                 [--settle-ms MS] [--include-text] [--long-press] [--scroll]
#                 [--input-text STR] [--uninstall] [--no-reinstall] [-o DIR]
# DESCRIPTION
#     Connects to a device/emulator via adb, installs --apk (granting all
#     runtime permissions) or targets an installed --package, launches it, and
#     explores its UI: it fingerprints each screen from its activity and
#     interactive elements, taps through untried clickable elements, backs out
#     and relaunches to reach the frontier, and stops when the frontier is
#     exhausted or a budget is reached. For every distinct screen it saves a
#     screenshot and the uiautomator hierarchy; it records every transition.
#     Output lands run-stamped under var/out/android-nav/<run-id>/ (index.html,
#     graph.json, manifest.json, screens/, states/); the dir is printed on stdout.
# OPTIONS
#     --apk FILE          install this APK (adb install -r -g), then explore it
#     --package NAME      explore this already-installed package (skip install)
#     --serial SERIAL     target a specific adb device (else the only one attached)
#     --max-steps N       stop after N actions taken (default 200)
#     --max-states N      stop after N distinct screens discovered (default 150)
#     --time-budget SEC   stop after SEC seconds of exploration (default 300)
#     --settle-ms MS      wait after each action for the UI to settle (default 900)
#     --include-text      treat differing on-screen text as a distinct screen (stricter)
#     --long-press        also try long-press on long-clickable elements
#     --scroll            also try scrolling scrollable containers
#     --input-text STR    type STR into the first empty text field of each new screen
#     --no-reinstall      skip install if the package is already present
#     --uninstall         uninstall the APK when finished (only if we installed it)
#     -o, --output DIR    output directory (default under var/out/android-nav/<run-id>/)
# ENVIRONMENT
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher.
#     ADB                 path to the adb binary (default: adb on PATH)
# EXIT STATUS
#     0  explored      1  setup/run failed      130  interrupted
#     2  usage error (bad option, missing argument, invalid value)
# KEYWORDS
#     android adb apk app emulator device uiautomator crawl explore navigation
#     screens ui-hierarchy screenshot install monkey graph mobile capture
# SEE ALSO
#     snapshot - page-archive - st-man
# MANPAGE <<<

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha1
from pathlib import Path
from typing import Iterable, Optional

# Ephemeral output lives under var/ (git-ignored); ST_VAR/ST_RUN_ID are set by the
# launcher (with fallbacks here for direct `python3 main.py` runs). Each crawl is
# run-stamped — var/out/android-nav/<run-id>/ — so runs never collide and a bare
# run never litters the working directory. See the repo README.
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex()
)
os.environ["ST_RUN_ID"] = RUN_ID  # share the id with any child processes
_DEFAULT_OUTDIR = VAR / "out" / "android-nav" / RUN_ID

# Diagnostics -> stderr, level from ST_LOG_LEVEL (debug|info|warn|error); the
# produced path is the tool's data and goes to stdout. See README "Logging".
logging.basicConfig(
    level=os.environ.get("ST_LOG_LEVEL", "info").upper(),
    format="%(levelname)s android-nav: %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("android-nav")

ADB = os.environ.get("ADB", "adb")

# Non-target packages we treat as "still effectively inside the flow" rather than
# as having left the app: system UI / launchers / permission & install dialogs
# pop over the app; we back out of them instead of relaunching.
_OVERLAY_PACKAGES = {
    "com.android.systemui",
    "com.google.android.permissioncontroller",
    "com.android.permissioncontroller",
    "com.android.packageinstaller",
    "com.google.android.packageinstaller",
}


# --------------------------------------------------------------------------- #
# adb plumbing
# --------------------------------------------------------------------------- #
class AdbError(RuntimeError):
    """An adb invocation failed or the device was unusable."""


@dataclass(slots=True)
class Adb:
    """Thin wrapper around the adb CLI, bound to a single device serial."""

    serial: Optional[str] = None

    def _base(self) -> list[str]:
        cmd = [ADB]
        if self.serial:
            cmd += ["-s", self.serial]
        return cmd

    def run(self, *args: str, timeout: float = 60.0,
            check: bool = True) -> subprocess.CompletedProcess:
        """Run `adb <args>` capturing text output."""
        proc = subprocess.run(
            self._base() + list(args),
            capture_output=True, text=True, timeout=timeout,
        )
        if check and proc.returncode != 0:
            raise AdbError(
                f"adb {' '.join(args)} failed ({proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()}"
            )
        return proc

    def shell(self, *args: str, timeout: float = 60.0, check: bool = True) -> str:
        return self.run("shell", *args, timeout=timeout, check=check).stdout

    def exec_out(self, *args: str, timeout: float = 60.0) -> bytes:
        """Run `adb exec-out <args>` returning raw stdout bytes (binary-safe)."""
        proc = subprocess.run(
            self._base() + ["exec-out", *args],
            capture_output=True, timeout=timeout,
        )
        if proc.returncode != 0:
            raise AdbError(
                f"adb exec-out {' '.join(args)} failed ({proc.returncode}): "
                f"{proc.stderr.decode('utf-8', 'replace').strip()}"
            )
        return proc.stdout


def list_devices(adb_path: str = ADB) -> list[tuple[str, str]]:
    """Return [(serial, state), ...] from `adb devices`; [] if adb is unusable."""
    try:
        proc = subprocess.run(
            [adb_path, "devices"], capture_output=True, text=True, timeout=30
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return []
    out = []
    for line in proc.stdout.splitlines()[1:]:  # skip "List of devices attached"
        line = line.strip()
        if not line or "\t" not in line:
            continue
        serial, state = line.split("\t", 1)
        out.append((serial.strip(), state.strip()))
    return out


def select_device(serial: Optional[str]) -> Adb:
    """Pick the device to drive, with actionable errors when there isn't one."""
    if shutil.which(ADB) is None and not Path(ADB).exists():
        raise AdbError(
            f"'{ADB}' not found on PATH. Install the Android platform-tools "
            "(adb) and connect a device or start an emulator. "
            "See https://developer.android.com/tools/releases/platform-tools"
        )
    devices = list_devices()
    usable = [s for s, st in devices if st == "device"]
    unauthorized = [s for s, st in devices if st == "unauthorized"]
    if serial:
        if serial in usable:
            return Adb(serial)
        raise AdbError(
            f"requested --serial {serial} is not an authorized device. "
            f"adb devices: {devices or '[]'}"
        )
    if not usable:
        hint = ""
        if unauthorized:
            hint = (" One device is 'unauthorized' — accept the USB-debugging "
                    "prompt on the device screen.")
        raise AdbError(
            "no authorized device/emulator found. Start an emulator or plug in a "
            "device with USB debugging enabled, then check `adb devices`." + hint
        )
    if len(usable) > 1:
        raise AdbError(
            f"multiple devices attached ({', '.join(usable)}); pick one with "
            "--serial SERIAL."
        )
    return Adb(usable[0])


# --------------------------------------------------------------------------- #
# Device facts, install, launch
# --------------------------------------------------------------------------- #
def device_info(adb: Adb) -> dict:
    def prop(name: str) -> str:
        try:
            return adb.shell("getprop", name).strip()
        except AdbError:
            return ""
    return {
        "serial": adb.serial,
        "model": prop("ro.product.model"),
        "manufacturer": prop("ro.product.manufacturer"),
        "android_version": prop("ro.build.version.release"),
        "sdk": prop("ro.build.version.sdk"),
    }


def _installed_packages(adb: Adb) -> list[str]:
    out = adb.shell("pm", "list", "packages")
    return [l[len("package:"):].strip()
            for l in out.splitlines() if l.startswith("package:")]


def package_installed(adb: Adb, package: str) -> bool:
    out = adb.shell("pm", "list", "packages", package)
    return any(line.strip() == f"package:{package}" for line in out.splitlines())


def apk_package_name(apk: Path) -> Optional[str]:
    """Best-effort: read the package name from the APK via aapt/aapt2 if present."""
    for tool in ("aapt", "aapt2"):
        if shutil.which(tool) is None:
            continue
        try:
            out = subprocess.run(
                [tool, "dump", "badging", str(apk)],
                capture_output=True, text=True, timeout=60,
            ).stdout
        except subprocess.SubprocessError:
            continue
        m = re.search(r"package:\s*name='([^']+)'", out)
        if m:
            return m.group(1)
    return None


def install_apk(adb: Adb, apk: Path, reinstall: bool) -> tuple[str, bool]:
    """
    Install `apk` and return (package_name, we_installed_it).

    Resolves the package name via aapt when available, otherwise by diffing the
    installed-package list across the install. `-g` grants all runtime
    permissions so the crawl isn't blocked by permission dialogs.
    """
    if not apk.is_file():
        raise AdbError(f"APK not found: {apk}")

    pkg = apk_package_name(apk)
    if pkg and package_installed(adb, pkg) and not reinstall:
        log.info("package %s already installed; skipping install (--no-reinstall)", pkg)
        return pkg, False

    before = set() if pkg else set(_installed_packages(adb))
    log.info("installing %s", apk.name)
    adb.run("install", "-r", "-g", str(apk), timeout=300)
    if not pkg:
        new = set(_installed_packages(adb)) - before
        if len(new) == 1:
            pkg = next(iter(new))
        else:
            raise AdbError(
                "could not determine the package name from the APK. Install "
                "build-tools (aapt) or pass --package NAME explicitly."
            )
    log.info("installed package %s", pkg)
    return pkg, True


def resolve_launch_activity(adb: Adb, package: str) -> Optional[str]:
    """Return 'pkg/.Activity' for the launcher entry point, if resolvable."""
    try:
        out = adb.shell("cmd", "package", "resolve-activity", "--brief", package)
    except AdbError:
        return None
    for line in reversed(out.splitlines()):
        line = line.strip()
        if "/" in line and line.startswith(package):
            return line
    return None


def launch_app(adb: Adb, package: str, activity: Optional[str], force_stop: bool) -> None:
    if force_stop:
        adb.shell("am", "force-stop", package, check=False)
    if activity:
        adb.shell("am", "start", "-W", "-n", activity, check=False, timeout=60)
    else:
        # monkey reliably launches the LAUNCHER activity without knowing its name.
        adb.shell(
            "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1",
            check=False, timeout=60,
        )


def wake_device(adb: Adb) -> None:
    """Best-effort: wake the screen and dismiss a non-secure keyguard."""
    for ev in ("KEYCODE_WAKEUP", "KEYCODE_MENU"):
        adb.shell("input", "keyevent", ev, check=False)
    adb.shell("wm", "dismiss-keyguard", check=False)


# --------------------------------------------------------------------------- #
# UI hierarchy model (pure — no device needed; unit-testable)
# --------------------------------------------------------------------------- #
_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


@dataclass(frozen=True, slots=True)
class Bounds:
    x1: int
    y1: int
    x2: int
    y2: int

    @classmethod
    def parse(cls, raw: str) -> Optional["Bounds"]:
        m = _BOUNDS_RE.fullmatch(raw.strip()) if raw else None
        if not m:
            return None
        return cls(*(int(g) for g in m.groups()))

    @property
    def center(self) -> tuple[int, int]:
        return (self.x1 + self.x2) // 2, (self.y1 + self.y2) // 2

    @property
    def area(self) -> int:
        return max(0, self.x2 - self.x1) * max(0, self.y2 - self.y1)

    def __str__(self) -> str:
        return f"[{self.x1},{self.y1}][{self.x2},{self.y2}]"


def _b(v: str) -> bool:
    return v == "true"


@dataclass(frozen=True, slots=True)
class UiNode:
    cls: str
    package: str
    resource_id: str
    text: str
    content_desc: str
    clickable: bool
    long_clickable: bool
    scrollable: bool
    checkable: bool
    enabled: bool
    bounds: Optional[Bounds]

    @property
    def short_class(self) -> str:
        return self.cls.rsplit(".", 1)[-1] if self.cls else ""

    @property
    def short_id(self) -> str:
        # "com.app:id/login_button" -> "login_button"
        return self.resource_id.split("/", 1)[-1] if self.resource_id else ""

    @property
    def is_editable(self) -> bool:
        return "EditText" in self.cls or "AutoComplete" in self.cls

    @property
    def is_interactive(self) -> bool:
        return bool(
            self.clickable or self.long_clickable or self.scrollable
            or self.checkable or self.is_editable
        )

    def label(self) -> str:
        """Human-friendly handle for reports."""
        for cand in (self.text, self.content_desc, self.short_id, self.short_class):
            cand = (cand or "").strip()
            if cand:
                return cand[:60]
        return "?"


def parse_hierarchy(xml: bytes | str) -> list[UiNode]:
    """Parse a uiautomator XML dump into a flat list of nodes."""
    if isinstance(xml, bytes):
        xml = xml.decode("utf-8", "replace")
    xml = xml.strip()
    if not xml:
        return []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise AdbError(f"could not parse UI hierarchy: {exc}") from exc

    nodes: list[UiNode] = []
    for el in root.iter("node"):
        a = el.attrib
        nodes.append(UiNode(
            cls=a.get("class", ""),
            package=a.get("package", ""),
            resource_id=a.get("resource-id", ""),
            text=a.get("text", ""),
            content_desc=a.get("content-desc", ""),
            clickable=_b(a.get("clickable", "false")),
            long_clickable=_b(a.get("long-clickable", "false")),
            scrollable=_b(a.get("scrollable", "false")),
            checkable=_b(a.get("checkable", "false")),
            enabled=_b(a.get("enabled", "true")),
            bounds=Bounds.parse(a.get("bounds", "")),
        ))
    return nodes


def state_signature(activity: str, nodes: Iterable[UiNode], include_text: bool) -> str:
    """
    A stable fingerprint of a screen: its activity plus the structural set of
    interactive elements. Text is excluded by default so that dynamic content
    (feeds, timestamps) doesn't explode one logical screen into many; with
    include_text, all on-screen text/content-desc is folded in too, so screens
    that differ only in content are treated as distinct (stricter, but prone to
    state explosion on dynamic data).
    """
    parts: list[tuple] = []
    for n in nodes:
        if not n.is_interactive:
            continue
        parts.append((
            n.short_class, n.resource_id,
            n.clickable, n.long_clickable, n.scrollable, n.checkable,
        ))
    parts.sort()
    basis = activity + "|" + repr(parts)
    if include_text:
        texts = sorted(n.text.strip() for n in nodes if n.text.strip())
        descs = sorted(n.content_desc.strip() for n in nodes if n.content_desc.strip())
        basis += "|T" + repr(texts) + "|D" + repr(descs)
    digest = sha1(basis.encode("utf-8")).hexdigest()
    return digest[:10]


# --------------------------------------------------------------------------- #
# Actions
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class Action:
    kind: str          # tap | long_tap | scroll | input
    node: UiNode

    @property
    def key(self) -> str:
        n = self.node
        return "|".join((
            self.kind, n.resource_id, n.short_class,
            n.content_desc, n.text, str(n.bounds or ""),
        ))

    def label(self) -> str:
        verb = {"tap": "tap", "long_tap": "long-press",
                "scroll": "scroll", "input": "type"}[self.kind]
        return f"{verb}: {self.node.label()}"


def enumerate_actions(nodes: Iterable[UiNode], *, long_press: bool, scroll: bool,
                      input_text: Optional[str]) -> list[Action]:
    """The untried-action candidates a screen offers, ordered for exploration."""
    taps: list[Action] = []
    longs: list[Action] = []
    scrolls: list[Action] = []
    inputs: list[Action] = []
    for n in nodes:
        if not n.enabled or n.bounds is None or n.bounds.area <= 0:
            continue
        if input_text is not None and n.is_editable:
            inputs.append(Action("input", n))
        if n.clickable:
            taps.append(Action("tap", n))
        if long_press and n.long_clickable:
            longs.append(Action("long_tap", n))
        if scroll and n.scrollable:
            scrolls.append(Action("scroll", n))
    # Inputs first (fill a form before submitting it), then taps, then the rest.
    return inputs + taps + longs + scrolls


# --------------------------------------------------------------------------- #
# Device-side capture & action execution
# --------------------------------------------------------------------------- #
def _norm_activity(pkg: str, activity: str) -> str:
    return f"{pkg}{activity}" if activity.startswith(".") else activity


def current_focus(adb: Adb) -> tuple[str, str]:
    """Return (package, activity) of the currently focused window, best-effort."""
    try:
        out = adb.shell("dumpsys", "window", "windows", check=False)
    except AdbError:
        out = ""
    for pat in (r"mCurrentFocus=.*\{[^}]*\s+([\w.]+)/([\w.$]+)",
                r"mFocusedApp=.*\s+([\w.]+)/([\w.$]+)"):
        m = re.search(pat, out)
        if m:
            return m.group(1), _norm_activity(m.group(1), m.group(2))
    # Fallback: resumed activity from the activity manager.
    try:
        out = adb.shell("dumpsys", "activity", "activities", check=False)
    except AdbError:
        out = ""
    m = re.search(r"mResumedActivity:.*\s+([\w.]+)/([\w.$]+)", out)
    if m:
        return m.group(1), _norm_activity(m.group(1), m.group(2))
    return "", ""


def dump_hierarchy(adb: Adb, retries: int = 3) -> bytes:
    """uiautomator dump to a file then read it back (the reliable path)."""
    remote = "/sdcard/window_dump.xml"
    last = ""
    for _ in range(retries):
        try:
            adb.shell("uiautomator", "dump", remote, timeout=40, check=False)
            data = adb.exec_out("cat", remote, timeout=40)
            if data.strip().startswith(b"<?xml") or b"<hierarchy" in data[:200]:
                return data
            last = data[:120].decode("utf-8", "replace")
        except AdbError as exc:
            last = str(exc)
        time.sleep(0.6)
    raise AdbError(f"uiautomator dump failed after {retries} tries: {last}")


def screencap(adb: Adb) -> bytes:
    return adb.exec_out("screencap", "-p", timeout=60)


def do_action(adb: Adb, action: Action, input_text: Optional[str]) -> None:
    n = action.node
    if n.bounds is None:
        return
    cx, cy = n.bounds.center
    if action.kind == "input":
        adb.shell("input", "tap", str(cx), str(cy), check=False)
        time.sleep(0.2)
        safe = (input_text or "").replace(" ", "%s")
        adb.shell("input", "text", safe, check=False)
        adb.shell("input", "keyevent", "KEYCODE_BACK", check=False)  # dismiss IME
    elif action.kind == "tap":
        adb.shell("input", "tap", str(cx), str(cy), check=False)
    elif action.kind == "long_tap":
        adb.shell("input", "swipe", str(cx), str(cy), str(cx), str(cy), "700", check=False)
    elif action.kind == "scroll":
        b = n.bounds
        y_from = b.y1 + int((b.y2 - b.y1) * 0.8)
        y_to = b.y1 + int((b.y2 - b.y1) * 0.2)
        adb.shell("input", "swipe", str(cx), str(y_from), str(cx), str(y_to), "400", check=False)


def press_back(adb: Adb) -> None:
    adb.shell("input", "keyevent", "KEYCODE_BACK", check=False)


# --------------------------------------------------------------------------- #
# Exploration
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class StateInfo:
    id: str
    signature: str
    activity: str
    package: str
    screenshot: str            # relative path
    hierarchy: str             # relative path
    actions: list[Action]
    tried: set[str] = field(default_factory=set)

    def next_untried(self) -> Optional[Action]:
        for a in self.actions:
            if a.key not in self.tried:
                return a
        return None

    @property
    def fully_explored(self) -> bool:
        return all(a.key in self.tried for a in self.actions)


@dataclass(slots=True)
class Transition:
    src: str
    dst: str
    action_key: str
    kind: str
    label: str


@dataclass(slots=True)
class ExploreConfig:
    package: str
    max_steps: int = 200
    max_states: int = 150
    time_budget: float = 300.0
    settle_ms: int = 900
    include_text: bool = False
    long_press: bool = False
    scroll: bool = False
    input_text: Optional[str] = None


class Explorer:
    def __init__(self, adb: Adb, cfg: ExploreConfig, outdir: Path,
                 launch_activity: Optional[str]):
        self.adb = adb
        self.cfg = cfg
        self.outdir = outdir
        self.launch_activity = launch_activity
        self.states: dict[str, StateInfo] = {}     # signature -> state
        self.transitions: list[Transition] = []
        self.steps = 0
        self.stopped_reason = "explored-all"
        (outdir / "screens").mkdir(parents=True, exist_ok=True)
        (outdir / "states").mkdir(parents=True, exist_ok=True)

    # -- capture / register -------------------------------------------------- #
    def observe(self) -> Optional[StateInfo]:
        """Capture the current screen and register it (idempotent by signature)."""
        try:
            xml = dump_hierarchy(self.adb)
        except AdbError as exc:
            log.warning("hierarchy dump failed: %s", exc)
            return None
        nodes = parse_hierarchy(xml)
        package, activity = current_focus(self.adb)
        if not package and nodes:
            package = nodes[0].package
        sig = state_signature(activity, nodes, self.cfg.include_text)
        if sig in self.states:
            return self.states[sig]

        sid = f"S{len(self.states) + 1:04d}"
        png_rel = f"screens/{sid}.png"
        xml_rel = f"states/{sid}.xml"
        try:
            (self.outdir / png_rel).write_bytes(screencap(self.adb))
        except AdbError as exc:
            log.warning("screenshot failed for %s: %s", sid, exc)
        (self.outdir / xml_rel).write_bytes(xml)
        actions = enumerate_actions(
            nodes, long_press=self.cfg.long_press, scroll=self.cfg.scroll,
            input_text=self.cfg.input_text,
        )
        st = StateInfo(sid, sig, activity, package, png_rel, xml_rel, actions)
        self.states[sig] = st
        log.info("discovered %s  %s  (%d actions)  [%s]",
                 sid, activity or package or "?", len(actions), package)
        return st

    def _frontier_exists(self) -> bool:
        return any(not s.fully_explored for s in self.states.values())

    def _in_app(self, st: Optional[StateInfo]) -> bool:
        if st is None:
            return False
        return st.package == self.cfg.package or st.package in _OVERLAY_PACKAGES

    def _relaunch(self) -> None:
        log.info("relaunching %s to reach the frontier", self.cfg.package)
        launch_app(self.adb, self.cfg.package, self.launch_activity, force_stop=True)
        self._settle()

    def _settle(self) -> None:
        time.sleep(self.cfg.settle_ms / 1000.0)

    # -- main loop ----------------------------------------------------------- #
    def run(self) -> None:
        start = time.monotonic()
        cur = self.observe()
        no_progress = 0
        max_backs = 3  # bound stuck-recovery: a few Backs, a relaunch, then stop

        while True:
            if self.steps >= self.cfg.max_steps:
                self.stopped_reason = "max-steps"
                break
            if len(self.states) >= self.cfg.max_states:
                self.stopped_reason = "max-states"
                break
            if time.monotonic() - start >= self.cfg.time_budget:
                self.stopped_reason = "time-budget"
                break

            if not self._in_app(cur):
                # A dialog or another app is in front: back out, then relaunch.
                log.debug("off-app (%s); backing out", cur.package if cur else "?")
                press_back(self.adb)
                self._settle()
                cur = self.observe()
                if not self._in_app(cur):
                    self._relaunch()
                    cur = self.observe()
                continue

            action = cur.next_untried() if cur else None
            if action is None:
                # Current screen exhausted. Are there untried actions anywhere?
                if not self._frontier_exists():
                    self.stopped_reason = "explored-all"
                    break
                no_progress += 1
                if no_progress <= max_backs:
                    press_back(self.adb)
                    self._settle()
                    cur = self.observe()
                    continue
                if no_progress == max_backs + 1:
                    self._relaunch()
                    cur = self.observe()
                    continue
                # Frontier exists but we can't navigate to it (would need a
                # replayable path we don't reconstruct). Stop honestly, not spin.
                self.stopped_reason = "frontier-unreachable"
                break

            # Execute the chosen action and observe the result.
            cur.tried.add(action.key)
            log.info("step %d  %s  →  %s", self.steps + 1, cur.id, action.label())
            do_action(self.adb, action, self.cfg.input_text)
            self.steps += 1
            no_progress = 0
            self._settle()
            nxt = self.observe()
            if nxt is not None and cur is not None:
                self.transitions.append(Transition(
                    cur.id, nxt.id, action.key, action.kind, action.label(),
                ))
            cur = nxt

        log.info("exploration stopped (%s): %d screens, %d transitions, %d steps",
                 self.stopped_reason, len(self.states), len(self.transitions), self.steps)


# --------------------------------------------------------------------------- #
# Output: graph.json, manifest.json, index.html  (pure — unit-testable)
# --------------------------------------------------------------------------- #
def build_graph(states: dict[str, StateInfo], transitions: list[Transition]) -> dict:
    return {
        "states": [
            {
                "id": s.id,
                "signature": s.signature,
                "activity": s.activity,
                "package": s.package,
                "screenshot": s.screenshot,
                "hierarchy": s.hierarchy,
                "n_actions": len(s.actions),
                "n_tried": len(s.tried),
                "actions": [
                    {
                        "kind": a.kind, "key": a.key, "label": a.label(),
                        "resource_id": a.node.resource_id, "text": a.node.text,
                        "content_desc": a.node.content_desc,
                        "bounds": str(a.node.bounds or ""),
                        "tried": a.key in s.tried,
                    }
                    for a in s.actions
                ],
            }
            for s in states.values()
        ],
        "transitions": [
            {"from": t.src, "to": t.dst, "kind": t.kind,
             "label": t.label, "action_key": t.action_key}
            for t in transitions
        ],
    }


def _esc(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def render_index_html(graph: dict, manifest: dict) -> str:
    """A self-contained offline report: screen gallery + transition list."""
    app = manifest.get("app", {})
    stats = manifest.get("stats", {})
    dev = manifest.get("device", {})

    cards = []
    for s in graph["states"]:
        title = _esc(s["activity"] or s["package"] or s["id"])
        cards.append(
            f'      <figure class="card" id="{s["id"]}">\n'
            f'        <a href="{_esc(s["screenshot"])}" target="_blank">\n'
            f'          <img loading="lazy" src="{_esc(s["screenshot"])}" alt="{s["id"]}">\n'
            f'        </a>\n'
            f'        <figcaption>\n'
            f'          <span class="sid">{s["id"]}</span>\n'
            f'          <span class="act" title="{title}">{title}</span>\n'
            f'          <span class="meta">{s["n_tried"]}/{s["n_actions"]} actions explored</span>\n'
            f'        </figcaption>\n'
            f'      </figure>'
        )

    rows = []
    for t in graph["transitions"]:
        rows.append(
            f'<tr><td><a href="#{t["from"]}">{t["from"]}</a></td>'
            f'<td class="act-label">{_esc(t["label"])}</td>'
            f'<td><a href="#{t["to"]}">{t["to"]}</a></td></tr>'
        )

    nl = "\n"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>android-nav — {_esc(app.get('package', 'capture'))}</title>
<style>
  :root {{ color-scheme: light dark; }}
  * {{ box-sizing: border-box; }}
  body {{ font: 14px/1.5 -apple-system, system-ui, sans-serif; margin: 0;
         background: Canvas; color: CanvasText; }}
  header {{ padding: 1.2rem 1.5rem; border-bottom: 1px solid #8884; position: sticky;
           top: 0; background: Canvas; z-index: 5; }}
  header h1 {{ margin: 0 0 .3rem; font-size: 1.15rem; }}
  header .sub {{ opacity: .75; font-size: .85rem; }}
  .stats {{ display: flex; flex-wrap: wrap; gap: .4rem .8rem; margin-top: .6rem; }}
  .stats b {{ font-variant-numeric: tabular-nums; }}
  .pill {{ background: #8882; border-radius: 999px; padding: .15rem .6rem; }}
  main {{ padding: 1.2rem 1.5rem; }}
  h2 {{ font-size: 1rem; margin: 1.8rem 0 .8rem; }}
  .grid {{ display: grid; gap: 1rem;
          grid-template-columns: repeat(auto-fill, minmax(180px, 1fr)); }}
  .card {{ margin: 0; border: 1px solid #8883; border-radius: 10px; overflow: hidden;
          background: #80808010; }}
  .card img {{ width: 100%; height: 320px; object-fit: contain; object-position: top;
              display: block; background: #0001; }}
  figcaption {{ padding: .5rem .6rem; display: grid; gap: .15rem; }}
  .sid {{ font-weight: 700; }}
  .act {{ font-size: .8rem; opacity: .8; white-space: nowrap; overflow: hidden;
         text-overflow: ellipsis; }}
  .meta {{ font-size: .75rem; opacity: .6; }}
  table {{ border-collapse: collapse; width: 100%; font-size: .85rem; }}
  td, th {{ text-align: left; padding: .35rem .6rem; border-bottom: 1px solid #8883;
           vertical-align: top; }}
  .act-label {{ font-family: ui-monospace, monospace; font-size: .8rem; }}
  a {{ color: inherit; }}
  code {{ background: #8882; padding: .1rem .3rem; border-radius: 4px; }}
</style>
</head>
<body>
<header>
  <h1>android-nav · {_esc(app.get('package', '(unknown package)'))}</h1>
  <div class="sub">
    run <code>{_esc(manifest.get('run_id', ''))}</code> ·
    {_esc(dev.get('manufacturer', ''))} {_esc(dev.get('model', ''))}
    (Android {_esc(dev.get('android_version', '?'))}, SDK {_esc(dev.get('sdk', '?'))})
  </div>
  <div class="stats">
    <span class="pill"><b>{stats.get('states', 0)}</b> screens</span>
    <span class="pill"><b>{stats.get('transitions', 0)}</b> transitions</span>
    <span class="pill"><b>{stats.get('steps', 0)}</b> actions taken</span>
    <span class="pill">stopped: <b>{_esc(stats.get('stopped_reason', ''))}</b></span>
    <span class="pill">{_esc(stats.get('duration_s', ''))}s</span>
  </div>
</header>
<main>
  <h2>Screens ({len(graph['states'])})</h2>
  <div class="grid">
{nl.join(cards) if cards else '    <p>No screens captured.</p>'}
  </div>

  <h2>Transitions ({len(graph['transitions'])})</h2>
  <table>
    <thead><tr><th>From</th><th>Action</th><th>To</th></tr></thead>
    <tbody>
      {nl.join(rows) if rows else '<tr><td colspan="3">No transitions recorded.</td></tr>'}
    </tbody>
  </table>
</main>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# CLI / orchestration
# --------------------------------------------------------------------------- #
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="android-nav",
        description="Install an Android app and capture all of its navigation.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    src = p.add_argument_group("target (one required)")
    src.add_argument("--apk", type=Path, help="install this APK, then explore it")
    src.add_argument("--package", help="explore this already-installed package")
    p.add_argument("--serial", help="adb device serial (default: the only attached device)")
    p.add_argument("--max-steps", type=int, default=200, help="stop after N actions")
    p.add_argument("--max-states", type=int, default=150, help="stop after N screens")
    p.add_argument("--time-budget", type=float, default=300.0, help="stop after SEC seconds")
    p.add_argument("--settle-ms", type=int, default=900, help="settle wait after each action")
    p.add_argument("--include-text", action="store_true",
                   help="treat differing on-screen text as a distinct screen (stricter)")
    p.add_argument("--long-press", action="store_true", help="also try long-press actions")
    p.add_argument("--scroll", action="store_true", help="also try scrolling containers")
    p.add_argument("--input-text", default=None, metavar="STR",
                   help="type STR into the first empty text field of each new screen")
    p.add_argument("--no-reinstall", action="store_true",
                   help="skip install if the package is already present")
    p.add_argument("--uninstall", action="store_true",
                   help="uninstall the APK when finished (only if we installed it)")
    p.add_argument("-o", "--output", type=Path, default=_DEFAULT_OUTDIR,
                   help="output directory (default under var/out/android-nav/)")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.apk and not args.package:
        parser.error("nothing to explore: pass --apk FILE or --package NAME")

    started = datetime.now(timezone.utc)
    t0 = time.monotonic()
    explorer: Optional[Explorer] = None
    dev: dict = {}
    package = args.package or ""
    activity: Optional[str] = None
    we_installed = False
    try:
        adb = select_device(args.serial)
        dev = device_info(adb)
        log.info("device: %s %s (Android %s, SDK %s) [%s]",
                 dev.get("manufacturer"), dev.get("model"),
                 dev.get("android_version"), dev.get("sdk"), adb.serial)
        wake_device(adb)

        if args.apk:
            package, we_installed = install_apk(adb, args.apk, reinstall=not args.no_reinstall)
        else:
            if not package_installed(adb, package):
                raise AdbError(f"package {package} is not installed on {adb.serial}")

        activity = resolve_launch_activity(adb, package)
        log.info("launching %s (%s)", package, activity or "via LAUNCHER intent")
        launch_app(adb, package, activity, force_stop=True)

        cfg = ExploreConfig(
            package=package, max_steps=args.max_steps, max_states=args.max_states,
            time_budget=args.time_budget, settle_ms=args.settle_ms,
            include_text=args.include_text, long_press=args.long_press,
            scroll=args.scroll, input_text=args.input_text,
        )
        outdir = args.output
        outdir.mkdir(parents=True, exist_ok=True)
        explorer = Explorer(adb, cfg, outdir, activity)
        explorer.run()

        if we_installed and args.uninstall:
            log.info("uninstalling %s", package)
            adb.run("uninstall", package, check=False)

    except KeyboardInterrupt:
        log.warning("interrupted")
        return 130
    except AdbError as exc:
        log.error("%s", exc)
        return 1
    except Exception as exc:  # surface the real cause, don't swallow it
        log.error("failed: %s: %s", type(exc).__name__, exc)
        return 1

    finished = datetime.now(timezone.utc)
    graph = build_graph(explorer.states, explorer.transitions)
    duration = round(time.monotonic() - t0, 1)
    manifest = {
        "run_id": RUN_ID,
        "tool": "android-nav",
        "started_utc": started.isoformat(),
        "finished_utc": finished.isoformat(),
        "duration_s": duration,
        "device": dev,
        "app": {
            "package": package,
            "apk": str(args.apk) if args.apk else None,
            "launch_activity": activity,
            "installed_by_run": we_installed,
        },
        "config": {
            "max_steps": cfg.max_steps, "max_states": cfg.max_states,
            "time_budget": cfg.time_budget, "settle_ms": cfg.settle_ms,
            "include_text": cfg.include_text, "long_press": cfg.long_press,
            "scroll": cfg.scroll, "input_text": cfg.input_text,
        },
        "stats": {
            "states": len(explorer.states),
            "transitions": len(explorer.transitions),
            "steps": explorer.steps,
            "stopped_reason": explorer.stopped_reason,
            "duration_s": duration,
        },
    }

    (outdir / "graph.json").write_text(json.dumps(graph, indent=2))
    (outdir / "manifest.json").write_text(json.dumps(manifest, indent=2))
    (outdir / "index.html").write_text(render_index_html(graph, manifest))

    log.info("captured %d screens, %d transitions → %s",
             len(explorer.states), len(explorer.transitions), outdir)
    print(outdir)  # data on stdout: the directory we produced (pipe-friendly)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
