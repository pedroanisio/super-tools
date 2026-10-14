#!/usr/bin/env python3
"""deps.py — check and idempotently install everything tts-dialogue needs.

The tool has three tiers of dependency, and they fail in very different ways:

  core    the ffmpeg + ffprobe binaries, and the `ttsdialogue` package itself.
          The library has NO Python dependencies of its own — it is stdlib plus
          ffmpeg — so this tier is small and always required.

  engine  a TTS backend. None is installed by default and none is implied: xtts
          (coqui-tts) is the usual choice because it ships built-in speakers, so
          it needs no reference audio. Without an engine the tool parses, plans
          and reports, but cannot synthesize a single word.

  qa      faster-whisper, for --qa gate/best (ASR round-trip quality gating).
          Optional; --qa basic works with nothing extra. Checked by decoding a
          short sample, not just by importing it: with PyAV 19 faster-whisper
          imports fine and then fails on every file, and the default `auto`
          scorer uses ASR whenever faster-whisper is importable. An install that
          cannot decode is reported as BROKEN and fails --check in any scope.

ffmpeg is resolved system-first: if the host has it, that one is used and nothing
is downloaded. Only when it is absent (and there is no sudo) do we vendor a
static build into vendor/ffmpeg/, which the launcher puts on PATH. Nothing global
is touched.

IDEMPOTENT: every step checks before it acts, so running it twice does nothing
the second time.

Stdlib only.

USAGE
    deps.py                 ensure core (ffmpeg + the package); report the rest
    deps.py --xtts          also install the xtts engine (coqui-tts)
    deps.py --qa            also install faster-whisper for --qa gate/best
    deps.py --all           core + xtts + qa
    deps.py --check         report only, install nothing (exit 0 = ready)
    deps.py --dry-run       alias for --check

EXIT
    0  everything required for the chosen scope is present
    1  something required is still missing, or faster-whisper is installed but
       broken (with guidance printed)
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENV = HERE / ".venv"
VENV_PY = VENV / "bin" / "python"
VENDOR = HERE / "vendor" / "ffmpeg"

# coqui-tts is picky about its neighbours, and the failures are import-time and
# opaque, so the versions it needs are pinned here rather than discovered again
# by the next person:
#   transformers>=5 removed `isin_mps_friendly`, which coqui-tts still calls;
#   torch>=2.9 moved audio IO to torchcodec, which coqui-tts does not pull in.
XTTS_PACKAGES = ("coqui-tts>=0.24", "transformers>=4.40,<5", "torchaudio", "torchcodec")
# faster-whisper (1.2.1) calls av.open(metadata_errors=...), which PyAV 19 removed,
# and declares only av>=11; uncapped, every transcription is a TypeError.
AV_MIN = 11
AV_FIRST_BROKEN = 19
AV_RANGE = f"av>={AV_MIN},<{AV_FIRST_BROKEN}"
QA_PACKAGES = ("faster-whisper>=1.0", AV_RANGE)

# Bounds the probe below; importing faster-whisper loads ctranslate2.
PROBE_TIMEOUT_S = 120

# Run in the tool interpreter. Prints exactly one JSON line with the installed
# faster-whisper and av versions and the error (if any) from importing
# faster-whisper and decoding 0.1 s of silence through it — the call that PyAV
# 19 breaks. find_spec tells "not installed" (null) from "installed but broken".
QA_PROBE = """
import io, json, wave
import importlib.util
from importlib import metadata

def version(dist):
    try:
        return metadata.version(dist)
    except metadata.PackageNotFoundError:
        return None

out = {"faster_whisper": None, "av": None, "error": None}
if importlib.util.find_spec("faster_whisper") is not None:
    out["faster_whisper"] = version("faster-whisper") or "unknown"
    out["av"] = version("av")
    try:
        import faster_whisper
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\\x00\\x00" * 1600)
        buf.seek(0)
        audio = faster_whisper.decode_audio(buf, sampling_rate=16000)
        if len(audio) == 0:
            out["error"] = "decoding a 0.1 s sample returned no audio"
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
print(json.dumps(out))
"""
PROBE_KEYS = frozenset({"faster_whisper", "av", "error"})


class ProbeError(RuntimeError):
    """The qa probe crashed, timed out, or printed something other than its report."""


@dataclass(frozen=True)
class QaProbe:
    """What the qa probe found in the venv: the installed faster-whisper and av, and whether a sample decoded."""

    faster_whisper: str | None  # installed version; None = not installed
    av: str | None  # installed version; None = not installed
    error: str | None  # import/decode failure; None = decoded a sample


def parse_probe(stdout: str) -> QaProbe:
    """The probe's report: its last non-empty line, as a JSON object with exactly
    PROBE_KEYS, each a string or null. Anything else raises ProbeError."""
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        raise ProbeError("the qa probe printed nothing")
    try:
        data = json.loads(lines[-1])
    except json.JSONDecodeError as exc:
        raise ProbeError(f"the qa probe printed non-JSON: {lines[-1][:200]!r}") from exc
    if not isinstance(data, dict) or set(data) != PROBE_KEYS:
        raise ProbeError(f"the qa probe printed an unexpected report: {lines[-1][:200]!r}")
    for key in sorted(PROBE_KEYS):
        if data[key] is not None and not isinstance(data[key], str):
            raise ProbeError(f"the qa probe reported a non-string {key}: {data[key]!r}")
    return QaProbe(
        faster_whisper=data["faster_whisper"], av=data["av"], error=data["error"]
    )


def probe_qa(python_exe: str | None = None, env: dict[str, str] | None = None) -> QaProbe:
    """Run QA_PROBE in the tool interpreter (or `python_exe`) and parse its report."""
    try:
        proc = subprocess.run(
            [python_exe or python(), "-c", QA_PROBE],
            capture_output=True,
            text=True,
            env=env,
            timeout=PROBE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProbeError(f"the qa probe did not finish within {PROBE_TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        tail = (proc.stderr.strip().splitlines() or ["no output"])[-1]
        raise ProbeError(f"the qa probe exited {proc.returncode}: {tail[:200]}")
    return parse_probe(proc.stdout)


def _major(version: str) -> int | None:
    m = re.match(r"\s*v?(\d+)(?:\.\d+)*", version)
    return int(m.group(1)) if m else None


def qa_health(probe: QaProbe) -> tuple[str, str]:
    """("ok" | "missing" | "broken", detail). Broken means faster-whisper is
    installed but transcription cannot work: a failed import/decode, no av, or
    an av outside AV_RANGE (the range faster-whisper can actually open files
    with, whatever it declares)."""
    if probe.faster_whisper is None:
        return "missing", "only for --qa gate/best"
    fix = f"faster-whisper needs {AV_RANGE} — run deps.py --qa to reinstall"
    if probe.error is not None:
        return "broken", f"cannot decode audio ({probe.error}); {fix}"
    if probe.av is None:
        return "broken", f"av is not installed; {fix}"
    major = _major(probe.av)
    if major is None:
        return "broken", f"av version {probe.av!r} is unreadable; {fix}"
    if not AV_MIN <= major < AV_FIRST_BROKEN:
        return "broken", f"av {probe.av} installed; {fix}"
    return "ok", f"{probe.faster_whisper} with av {probe.av}; only for --qa gate/best"


def check_qa() -> tuple[str, str]:
    """qa_health of the tool interpreter; a probe that fails counts as broken."""
    try:
        return qa_health(probe_qa())
    except ProbeError as exc:
        return "broken", f"{exc}; run deps.py --qa to reinstall"


def _c(code: str, s: str) -> str:
    return s if not sys.stdout.isatty() else f"\033[{code}m{s}\033[0m"


def log(msg: str = "") -> None:
    print(msg, flush=True)


def status(name: str, present: bool, detail: str = "") -> bool:
    mark = _c("32", "  ok  ") if present else _c("31", " miss ")
    log(f"{mark} {name:<22} {detail}")
    return present


def status_broken(name: str, detail: str) -> None:
    log(f"{_c('31', 'broken')} {name:<22} {detail}")


def python() -> str:
    """The interpreter the tool actually runs under (the launcher prefers .venv)."""
    return str(VENV_PY) if VENV_PY.is_file() else sys.executable


def pip_install(packages: tuple[str, ...]) -> bool:
    """Install into the tool venv. uv when available (it hardlinks from cache and
    is an order of magnitude faster on a stack this size), else pip."""
    if shutil.which("uv"):
        cmd = [
            "uv", "pip", "install", "--python", python(), *packages,
        ]  # fmt: skip
    else:
        cmd = [python(), "-m", "pip", "install", *packages]
    log(f"  $ {' '.join(cmd)}")
    return subprocess.run(cmd).returncode == 0


def ffmpeg_path() -> str | None:
    """Resolve ffmpeg the same way the launcher does: system PATH, then vendor."""
    return shutil.which("ffmpeg") or (
        str(VENDOR / "ffmpeg") if (VENDOR / "ffmpeg").is_file() else None
    )


def ffprobe_path() -> str | None:
    return shutil.which("ffprobe") or (
        str(VENDOR / "ffprobe") if (VENDOR / "ffprobe").is_file() else None
    )


def has_module(name: str) -> bool:
    return (
        subprocess.run(
            [python(), "-c", f"import {name}"],
            capture_output=True,
        ).returncode
        == 0
    )


def ensure_venv() -> bool:
    if VENV_PY.is_file():
        return True
    log("  creating the tool venv ...")
    if shutil.which("uv"):
        cmd = ["uv", "venv", str(VENV), "--python", "3.12"]
    else:
        cmd = [sys.executable, "-m", "venv", str(VENV)]
    return subprocess.run(cmd).returncode == 0


def ensure_ffmpeg() -> bool:
    """System ffmpeg if the host has one; otherwise vendor a static build.

    The vendored copy is a symlink into static-ffmpeg's wheel, not a 200 MB copy
    per binary — one payload, two names, and `tools/*/vendor/` is git-ignored so
    none of it reaches the repo.
    """
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return True
    log("  no system ffmpeg — vendoring a static build (no sudo needed) ...")
    if not pip_install(("static-ffmpeg",)):
        return False
    probe = subprocess.run(
        [
            python(),
            "-c",
            "import static_ffmpeg.run as r;"
            "a,b = r.get_or_fetch_platform_executables_else_raise();"
            "print(a); print(b)",
        ],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        log(f"  static-ffmpeg failed: {probe.stderr.strip()[:200]}")
        return False
    src_ffmpeg, src_ffprobe = probe.stdout.split()
    VENDOR.mkdir(parents=True, exist_ok=True)
    for src, name in ((src_ffmpeg, "ffmpeg"), (src_ffprobe, "ffprobe")):
        dst = VENDOR / name
        if dst.is_symlink() or dst.exists():
            dst.unlink()
        dst.symlink_to(src)
    return (VENDOR / "ffmpeg").is_file() and (VENDOR / "ffprobe").is_file()


def report() -> dict[str, bool]:
    log(_c("1", "tts-dialogue dependencies"))
    log()
    log("core")
    ff = status("ffmpeg", ffmpeg_path() is not None, ffmpeg_path() or "required")
    fp = status("ffprobe", ffprobe_path() is not None, ffprobe_path() or "required")
    pkg = status(
        "ttsdialogue",
        has_module("ttsdialogue"),
        "the library (src/ttsdialogue)",
    )
    log()
    log("engines  (none installed = no synthesis; install at least one)")
    xtts = status("xtts (coqui-tts)", has_module("TTS"), "built-in speakers, 17 langs")
    f5 = status("f5 (f5-tts)", has_module("f5_tts"), "clone-only; optional")
    log()
    log("optional")
    qa_state, qa_detail = check_qa()
    if qa_state == "broken":
        status_broken("faster-whisper", qa_detail)
    else:
        status("faster-whisper", qa_state == "ok", qa_detail)
    log()
    return {
        "core": ff and fp and pkg,
        "xtts": xtts,
        "f5": f5,
        "qa": qa_state == "ok",
        "qa_broken": qa_state == "broken",
    }


def ready_for(have: dict[str, bool], want_xtts: bool, want_qa: bool) -> bool:
    """Ready = the scope is present, and nothing installed is broken: the default
    `auto` scorer uses faster-whisper whenever it is importable, so a broken one
    breaks plain runs too, not only --qa gate/best."""
    return (
        have["core"]
        and (have["xtts"] or not want_xtts)
        and (have["qa"] or not want_qa)
        and not have["qa_broken"]
    )


BROKEN_QA_HINT = (
    "faster-whisper is installed but cannot decode audio — run deps.py --qa to "
    f"reinstall it with {AV_RANGE}"
)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        add_help=False, description=(__doc__ or "").splitlines()[0]
    )
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("--xtts", action="store_true", help="install the xtts engine")
    p.add_argument("--qa", action="store_true", help="install faster-whisper")
    p.add_argument("--all", action="store_true", help="core + xtts + qa")
    p.add_argument("--check", action="store_true", help="report only, install nothing")
    p.add_argument("--dry-run", action="store_true", help="alias for --check")
    args = p.parse_args(argv)

    if args.help:
        log(__doc__ or "")
        return 0

    want_xtts = args.xtts or args.all
    want_qa = args.qa or args.all
    check_only = args.check or args.dry_run

    have = report()

    if check_only:
        need = ready_for(have, want_xtts, want_qa)
        if need:
            log(_c("32", "ready"))
        elif have["qa_broken"]:
            log(_c("31", "not ready") + f" — {BROKEN_QA_HINT}")
        else:
            log(_c("31", "not ready") + " — run deps.py without --check to install")
        return 0 if need else 1

    if not ensure_venv():
        log(_c("31", "could not create the tool venv"))
        return 1

    if not have["core"]:
        log("installing core ...")
        if not ensure_ffmpeg():
            log(_c("31", "ffmpeg is still missing — install it and re-run"))
            return 1
        if not has_module("ttsdialogue") and not pip_install(("-e", str(HERE))):
            return 1

    if want_xtts and not have["xtts"]:
        log("installing the xtts engine (large — several GB) ...")
        if not pip_install(XTTS_PACKAGES):
            return 1

    if want_qa and not have["qa"]:
        if have["qa_broken"]:
            log(f"faster-whisper is broken — reinstalling it with {AV_RANGE} ...")
        else:
            log("installing faster-whisper ...")
        if not pip_install(QA_PACKAGES):
            return 1

    log()
    final = report()
    ready = ready_for(final, want_xtts, want_qa)
    if ready:
        log(_c("32", "ready"))
    elif final["qa_broken"]:
        log(_c("31", "still incomplete") + f" — {BROKEN_QA_HINT}")
    else:
        log(_c("31", "still incomplete"))
    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
