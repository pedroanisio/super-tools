#!/usr/bin/env python3
"""deps.py — check and idempotently install everything upscale-video needs.

The upscale-video tool has two backends with different requirements:

  fast  needs only ffmpeg + ffprobe (system packages).
  ai    additionally needs the realesrgan-ncnn-vulkan binary (a userspace
        download, no sudo) plus a Vulkan-capable GPU driver at runtime.

This sidecar inspects the host, reports what is present, and — unless run with
--check — installs whatever is missing. It is IDEMPOTENT: every step checks
before it acts, so running it twice does nothing the second time. The ai binary
is fetched into the tool's own vendor/ dir (git-ignored), which upscale-video
searches, so nothing global is touched for the ai backend.

Stdlib only.

USAGE
    deps.py                 ensure the fast backend (ffmpeg/ffprobe); report ai
    deps.py --ai            also ensure the ai backend (download Real-ESRGAN)
    deps.py --check         report only, install nothing (exit 0 = ready)
    deps.py --check --ai    report ai-scope readiness
    deps.py --yes           don't prompt before sudo package installs
    deps.py --dry-run       alias for --check

ENV
    REALESRGAN_URL   override the Real-ESRGAN release zip URL
    REALESRGAN_BIN   point at an already-installed binary (skips download)

EXIT
    0  everything required for the chosen scope is present
    1  something required is still missing (with guidance printed)
"""

from __future__ import annotations

import argparse
import ctypes.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
VENDOR = HERE / "vendor" / "realesrgan"
REALESRGAN_BIN = VENDOR / "realesrgan-ncnn-vulkan"
MODELS_DIR = VENDOR / "models"
SENTINEL_MODEL = "realesrgan-x4plus.param"  # proves models/ extracted, not just the binary

# Pinned Real-ESRGAN ncnn-vulkan release (prebuilt, userspace, no sudo).
_RELEASE = "v0.2.5.0"
_ASSETS = {
    "linux": "realesrgan-ncnn-vulkan-20220424-ubuntu.zip",
    "darwin": "realesrgan-ncnn-vulkan-20220424-macos.zip",
    "windows": "realesrgan-ncnn-vulkan-20220424-windows.zip",
}
_BASE_URL = f"https://github.com/xinntao/Real-ESRGAN/releases/download/{_RELEASE}"

# ANSI, but only when writing to a terminal.
_TTY = sys.stderr.isatty()
def _c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if _TTY else s

OK = _c("32", "ok")
MISS = _c("31", "miss")
INFO = _c("33", "--")


def log(msg: str = "") -> None:
    print(msg, file=sys.stderr)


# --------------------------------------------------------------------------- #
# detection (pure, no side effects)
# --------------------------------------------------------------------------- #

def which(name: str) -> str | None:
    return shutil.which(name)


def find_realesrgan() -> Path | None:
    """Resolve the binary the same way upscale-video does: env → vendor → PATH."""
    env = os.environ.get("REALESRGAN_BIN")
    if env and Path(env).is_file():
        return Path(env)
    if REALESRGAN_BIN.is_file() and os.access(REALESRGAN_BIN, os.X_OK):
        return REALESRGAN_BIN
    w = which("realesrgan-ncnn-vulkan")
    return Path(w) if w else None


def vendored_complete() -> bool:
    """True when our vendor/ dir holds a runnable binary AND its models."""
    return (
        REALESRGAN_BIN.is_file()
        and os.access(REALESRGAN_BIN, os.X_OK)
        and (MODELS_DIR / SENTINEL_MODEL).is_file()
    )


def has_nvidia() -> bool:
    if not which("nvidia-smi"):
        return False
    try:
        return subprocess.run(
            ["nvidia-smi"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode == 0
    except OSError:
        return False


def has_nvenc() -> bool:
    if not which("ffmpeg"):
        return False
    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        ).stdout
    except OSError:
        return False
    return "h264_nvenc" in out


def has_vulkan_loader() -> bool:
    """The ncnn-vulkan binary dlopen()s the Vulkan loader at runtime."""
    return ctypes.util.find_library("vulkan") is not None


# Standard locations where Vulkan drivers register an ICD manifest.
_ICD_DIRS = (
    "/usr/share/vulkan/icd.d",
    "/etc/vulkan/icd.d",
    "/usr/local/share/vulkan/icd.d",
    str(Path.home() / ".local/share/vulkan/icd.d"),
)


def vulkan_devices() -> tuple[bool, list[str], list[str]]:
    """Inspect installed Vulkan ICDs. Returns (loader_present, hardware, software).

    A present loader with only a software ICD (llvmpipe / Lavapipe) means the ai
    backend runs on the CPU — correct but far too slow to be practical."""
    loader = ctypes.util.find_library("vulkan") is not None
    files: list[Path] = []
    env = os.environ.get("VK_ICD_FILENAMES")
    if env:
        files += [Path(p) for p in env.split(os.pathsep) if p]
    for d in _ICD_DIRS:
        p = Path(d)
        if p.is_dir():
            files += sorted(p.glob("*.json"))
    hardware, software = [], []
    for f in files:
        n = f.name.lower()
        if any(k in n for k in ("lvp", "lavapipe", "software", "swrast")):
            software.append(f.name)
        else:
            hardware.append(f.name)  # nvidia_icd, radeon_icd, intel_icd, …
    return loader, hardware, software


def _is_software(name: str) -> bool:
    return any(k in name.lower() for k in ("llvmpipe", "lavapipe", "software", "swrast"))


def probe_vulkan_device(binary: Path | None, models_dir: Path | None) -> tuple[list[str] | None, bool]:
    """Ground truth: run the binary on a tiny frame and read ncnn's device banner.

    A registered ICD manifest does NOT guarantee a usable device (the driver
    library may fail to load, so the loader silently falls back to software).
    This is the only reliable way to know which device ai will actually use.
    Returns (devices, gpu_present) or (None, False) if it could not run."""
    if binary is None or not which("ffmpeg"):
        return None, False
    with tempfile.TemporaryDirectory(prefix="vk-probe-") as td:
        t = Path(td)
        img, out = t / "in.png", t / "out.png"
        mk = subprocess.run(
            ["ffmpeg", "-hide_banner", "-y", "-f", "lavfi",
             "-i", "color=c=gray:s=64x64", "-frames:v", "1", str(img)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if mk.returncode != 0:
            return None, False
        cmd = [str(binary), "-i", str(img), "-o", str(out),
               "-n", "realesrgan-x4plus", "-s", "4"]
        if models_dir is not None:
            cmd += ["-m", str(models_dir)]
        try:
            p = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, text=True, timeout=150)
        except (OSError, subprocess.TimeoutExpired):
            return None, False
    # ncnn prints one banner line per device: "[0 NVIDIA GeForce ...]  queueC=…"
    devices: list[str] = []
    for m in re.findall(r"\[\d+\s+([^\]]+)\]", p.stderr):
        d = m.strip()
        if d not in devices:
            devices.append(d)
    gpu = any(not _is_software(d) for d in devices)
    return devices, gpu


# --------------------------------------------------------------------------- #
# system-package install (ffmpeg) — needs a package manager, usually sudo
# --------------------------------------------------------------------------- #

def pkg_install_cmd(pkgs: list[str]) -> tuple[list[str] | None, bool]:
    """Return (command, needs_sudo) for the host's package manager, or (None, _)."""
    if which("apt-get"):
        return (["apt-get", "install", "-y", *pkgs], True)
    if which("dnf"):
        return (["dnf", "install", "-y", *pkgs], True)
    if which("pacman"):
        return (["pacman", "-S", "--noconfirm", *pkgs], True)
    if which("brew"):
        return (["brew", "install", *pkgs], False)  # brew must not run as root
    return (None, False)


def confirm(prompt: str) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def install_system_pkgs(pkgs: list[str], *, do_install: bool, assume_yes: bool) -> str:
    """Idempotent: caller only invokes this when the tool is actually missing."""
    cmd, needs_sudo = pkg_install_cmd(pkgs)
    if cmd is None:
        return f"no supported package manager found — install manually: {' '.join(pkgs)}"
    if needs_sudo and os.geteuid() != 0:
        cmd = ["sudo", *cmd]
    shown = " ".join(cmd)
    if not do_install:
        return f"would run: {shown}"
    if needs_sudo and not assume_yes and not confirm(f"run '{shown}'?"):
        return f"skipped — run manually: {shown}"
    log(f"  $ {shown}")
    rc = subprocess.run(cmd).returncode
    return "installed" if rc == 0 else f"install failed (exit {rc}) — run manually: {shown}"


# --------------------------------------------------------------------------- #
# Real-ESRGAN install (userspace download into vendor/, no sudo)
# --------------------------------------------------------------------------- #

def _download(url: str, dest: Path) -> None:
    req = Request(url, headers={"User-Agent": "upscale-video-deps/1.0"})
    with urlopen(req, timeout=120) as resp, open(dest, "wb") as fh:
        total = int(resp.headers.get("Content-Length", 0))
        read = 0
        while True:
            chunk = resp.read(1 << 16)
            if not chunk:
                break
            fh.write(chunk)
            read += len(chunk)
            if total and _TTY:
                pct = read * 100 // total
                print(f"\r  downloading… {pct:3d}% ({read >> 20} MiB)",
                      end="", file=sys.stderr)
        if total and _TTY:
            print(file=sys.stderr)


def install_realesrgan(*, do_install: bool) -> str:
    # Idempotency guard #1: already resolvable somewhere → nothing to do.
    if find_realesrgan() is not None and (vendored_complete() or which("realesrgan-ncnn-vulkan")):
        return "already installed"

    key = {"linux": "linux", "darwin": "darwin", "win32": "windows"}.get(sys.platform)
    if key is None:
        return f"unsupported platform {sys.platform!r} — install realesrgan-ncnn-vulkan manually"
    url = os.environ.get("REALESRGAN_URL", f"{_BASE_URL}/{_ASSETS[key]}")

    if not do_install:
        return f"would download + extract into {VENDOR}\n         from {url}"

    VENDOR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="realesrgan-dl-") as td:
        tmp = Path(td)
        zpath = tmp / "realesrgan.zip"
        try:
            _download(url, zpath)
        except (URLError, HTTPError, OSError) as e:
            return f"download failed: {e} — set REALESRGAN_URL or install manually"

        extract = tmp / "x"
        try:
            with zipfile.ZipFile(zpath) as zf:
                zf.extractall(extract)
        except zipfile.BadZipFile:
            return "downloaded file is not a valid zip — check REALESRGAN_URL"

        # The archive layout varies; find the binary wherever it landed.
        found = next((p for p in extract.rglob("realesrgan-ncnn-vulkan") if p.is_file()), None)
        if found is None:
            return "extracted archive has no realesrgan-ncnn-vulkan binary"
        root = found.parent

        shutil.copy2(found, REALESRGAN_BIN)
        os.chmod(REALESRGAN_BIN, 0o755)
        src_models = root / "models"
        if src_models.is_dir():
            shutil.copytree(src_models, MODELS_DIR, dirs_exist_ok=True)

    if not vendored_complete():
        return f"post-install verification failed (missing {SENTINEL_MODEL} in {MODELS_DIR})"
    return f"installed → {VENDOR}"


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #

@dataclass
class Row:
    tag: str        # OK / MISS / INFO
    name: str
    detail: str


def print_report(rows: list[Row], fast_ready: bool, ai_ready: bool) -> None:
    log()
    log(_c("1", "upscale-video — dependency check"))
    log("─" * 52)
    width = max(len(r.name) for r in rows)
    for r in rows:
        log(f"  [{r.tag}]  {r.name.ljust(width)}  {r.detail}")
    log("─" * 52)
    log(f"  fast mode: {OK if fast_ready else MISS}"
        f"{'  READY' if fast_ready else '  NOT READY'}")
    log(f"  ai mode:   {OK if ai_ready else MISS}"
        f"{'  READY' if ai_ready else '  NOT READY (see rows above)'}")
    log()


# --------------------------------------------------------------------------- #

def main() -> int:
    p = argparse.ArgumentParser(
        description="Check and idempotently install upscale-video's dependencies.")
    p.add_argument("--ai", action="store_true",
                   help="Also ensure the ai backend (Real-ESRGAN + Vulkan).")
    p.add_argument("--check", "--dry-run", dest="check", action="store_true",
                   help="Report only; install nothing.")
    p.add_argument("--yes", action="store_true",
                   help="Assume 'yes' for sudo package installs (non-interactive).")
    p.add_argument("--probe", action="store_true",
                   help="Actually run the ai binary once to report the REAL "
                        "Vulkan device it selects (GPU vs CPU fallback).")
    args = p.parse_args()

    do_install = not args.check
    rows: list[Row] = []

    # --- ffmpeg / ffprobe (both backends) --------------------------------- #
    for tool in ("ffmpeg", "ffprobe"):
        path = which(tool)
        if path:
            rows.append(Row(OK, tool, path))
    missing_ff = [t for t in ("ffmpeg", "ffprobe") if not which(t)]
    if missing_ff:
        # ffmpeg + ffprobe ship in the single 'ffmpeg' package on every manager.
        result = install_system_pkgs(["ffmpeg"], do_install=do_install,
                                      assume_yes=args.yes)
        # Re-probe after a real install attempt so the report reflects reality.
        for t in ("ffmpeg", "ffprobe"):
            path = which(t)
            rows.append(Row(OK if path else MISS, t, path or result))

    fast_ready = all(which(t) for t in ("ffmpeg", "ffprobe"))

    # --- GPU / NVENC (informational: speeds up encoding, not required) ---- #
    if has_nvidia() and has_nvenc():
        rows.append(Row(OK, "NVIDIA / NVENC", "h264_nvenc available (fast 8K encodes)"))
    elif has_nvidia():
        rows.append(Row(INFO, "NVIDIA / NVENC", "GPU present, ffmpeg lacks nvenc → libx264"))
    else:
        rows.append(Row(INFO, "NVIDIA / NVENC", "no NVIDIA GPU → libx264 encoding"))

    # --- ai backend (always reported; only *installed* under --ai) -------- #
    # Install first so --probe (below) has a binary to run.
    if args.ai and not (find_realesrgan() and vendored_complete()):
        result = install_realesrgan(do_install=do_install)
    else:
        result = None
    binary = find_realesrgan()
    models_dir = (binary.parent / "models") if binary else None

    loader, hw, sw = vulkan_devices()
    # Ground truth if asked; else a manifest-based guess (which can be wrong —
    # a registered ICD may still fail to produce a device at runtime).
    gpu_accel = False
    if not loader:
        vk_row = Row(MISS, "Vulkan runtime",
                     "no libvulkan loader — install your GPU's Vulkan driver "
                     "(apt: mesa-vulkan-drivers / libvulkan1)")
    elif args.probe:
        devices, gpu_accel = probe_vulkan_device(binary, models_dir)
        if devices is None:
            vk_row = Row(INFO, "Vulkan runtime", "probe could not run "
                         "(binary/ffmpeg missing) — falling back to manifests")
        elif gpu_accel:
            vk_row = Row(OK, "Vulkan runtime", f"active device: {devices[0]} (GPU)")
        else:
            vk_row = Row(INFO, "Vulkan runtime",
                         f"active device: {', '.join(devices) or 'none'} — SOFTWARE "
                         "(CPU) fallback; install a working GPU Vulkan driver")
    elif hw:
        vk_row = Row(INFO, "Vulkan runtime",
                     f"GPU ICD(s) registered ({', '.join(hw)}); run --probe to "
                     "confirm the device is actually usable")
    elif sw:
        vk_row = Row(INFO, "Vulkan runtime",
                     f"software only ({', '.join(sw)}) — ai runs on CPU, very slow")
    else:
        vk_row = Row(INFO, "Vulkan runtime", "loader present, no ICD manifest found")
    rows.append(vk_row)

    if binary is not None:
        rows.append(Row(OK, "Real-ESRGAN", str(binary)))
    else:
        detail = result or (f"not installed — run: python3 {Path(__file__).name} --ai")
        rows.append(Row(MISS, "Real-ESRGAN", detail))

    # Installed deps make ai runnable; a software-only Vulkan device is a
    # performance warning, not a hard failure (output is still correct).
    ai_ready = fast_ready and loader and (binary is not None)

    print_report(rows, fast_ready, ai_ready)

    if ai_ready and args.probe and not gpu_accel:
        log(_c("33", "WARNING: ai backend runs on the CPU (software Vulkan) — "
                     "expect minutes per frame. Install a GPU Vulkan driver for "
                     "usable speed, or use --mode fast."))
    elif ai_ready and not args.probe:
        log("Tip: add --probe to confirm ai uses the GPU (not slow CPU fallback).")

    scope_ready = ai_ready if args.ai else fast_ready
    if not scope_ready:
        log(_c("31", "Some required dependencies are still missing (see above)."))
        if not do_install:
            log("Re-run without --check to install them"
                + (" (add --ai for the ai backend)." if not args.ai else "."))
    return 0 if scope_ready else 1


if __name__ == "__main__":
    sys.exit(main())
