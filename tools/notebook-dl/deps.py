#!/usr/bin/env python3
"""deps.py — check and idempotently install everything notebook-dl needs.

notebook-dl talks to NotebookLM's private web endpoints through the unofficial
`notebooklm-py` library, so its dependencies are:

  core     a tool-local .venv holding notebooklm-py (plus the `cookies` extra,
           which lets it import an existing browser session without Playwright).
  browser  Playwright + a Chromium build (~170 MB), used by the interactive
           `notebook-dl --login` flow. Skip it with --no-browser if you would
           rather import cookies from an already-installed Chrome/Firefox.
  auth     a stored Google session. Not installable — you log in once.

This sidecar inspects the host, reports what is present, and — unless run with
--check — installs whatever is missing. It is IDEMPOTENT: every step checks
before it acts, so running it twice does nothing the second time. Everything
lands in the tool's own .venv (git-ignored); nothing global is touched.

Because the upstream endpoints are private and unversioned, Google can break
them at any time. --upgrade pulls the newest notebooklm-py, which is the usual
fix when a run suddenly starts failing.

Stdlib only.

USAGE
    deps.py                 ensure the venv + notebooklm-py + Chromium
    deps.py --no-browser    ensure the venv only (cookie-import auth path)
    deps.py --upgrade       upgrade notebooklm-py to the latest release
    deps.py --check         report only, install nothing (exit 0 = ready)
    deps.py --login         run the Google login flow after ensuring deps

EXIT
    0  everything required is present (auth may still be pending — see report)
    1  something required is still missing
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENV = HERE / ".venv"
PY = VENV / "bin" / "python"
CLI = VENV / "bin" / "notebooklm"
REQUIREMENTS = HERE / "requirements.txt"
MIN_PY = (3, 10)

# ANSI, but only when writing to a terminal.
_TTY = sys.stderr.isatty()


def _c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if _TTY else s


OK = _c("32", "ok")
MISS = _c("31", "miss")
INFO = _c("33", "--")


def log(msg: str = "") -> None:
    print(msg, file=sys.stderr)


def which(name: str) -> str | None:
    return shutil.which(name)


def run(cmd: list[str], **kw) -> int:
    log(f"  $ {' '.join(cmd)}")
    return subprocess.run(cmd, **kw).returncode


# --------------------------------------------------------------------------- #
# detection (pure, no side effects)
# --------------------------------------------------------------------------- #

def venv_ready() -> bool:
    return PY.is_file() and os.access(PY, os.X_OK)


def installed_version() -> str | None:
    """The notebooklm-py version inside our venv, or None if absent."""
    if not venv_ready():
        return None
    code = "import importlib.metadata as m; print(m.version('notebooklm-py'))"
    p = subprocess.run([str(PY), "-c", code], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else None


def markdownify_ready() -> bool:
    """`--format markdown` (notebook-dl's default) hard-fails without markdownify.

    Checked separately from notebooklm-py: a venv installed before this extra was
    required still satisfies the version check, but every source fetch would fail.
    """
    if not venv_ready():
        return False
    return subprocess.run(
        [str(PY), "-c", "import markdownify"], capture_output=True
    ).returncode == 0


def ensure_markdownify(*, do_install: bool) -> str:
    if markdownify_ready():
        return "present (needed by --format markdown)"
    if not do_install:
        return "would install markdownify"
    cmd = ([("uv"), "pip", "install", "--python", str(PY), "markdownify"]
           if which("uv") else [str(PY), "-m", "pip", "install", "markdownify"])
    rc = run(cmd)
    if rc != 0:
        return f"install failed (exit {rc}) — run manually: {' '.join(cmd)}"
    return "installed" if markdownify_ready() else "install did not verify"


def chromium_ready() -> bool:
    """True when Playwright has a Chromium build downloaded (the --login flow)."""
    if not venv_ready():
        return False
    code = (
        "from playwright.sync_api import sync_playwright\n"
        "import pathlib, sys\n"
        "with sync_playwright() as p:\n"
        "    sys.exit(0 if pathlib.Path(p.chromium.executable_path).exists() else 1)\n"
    )
    return subprocess.run([str(PY), "-c", code], capture_output=True).returncode == 0


def auth_state() -> tuple[bool, str]:
    """(logged_in, detail) — a file check against notebooklm-py's storage path."""
    if not venv_ready():
        return False, "venv missing"
    code = (
        "import json,pathlib\n"
        "from notebooklm.paths import get_storage_path\n"
        "p = pathlib.Path(get_storage_path())\n"
        "print(json.dumps({'path': str(p), 'exists': p.is_file() and p.stat().st_size > 0}))\n"
    )
    p = subprocess.run([str(PY), "-c", code], capture_output=True, text=True)
    if p.returncode != 0:
        return False, "could not resolve storage path"
    try:
        d = json.loads(p.stdout)
    except json.JSONDecodeError:
        return False, "could not parse storage path"
    return bool(d["exists"]), d["path"]


# --------------------------------------------------------------------------- #
# install (idempotent)
# --------------------------------------------------------------------------- #

def ensure_venv(*, do_install: bool) -> str:
    if venv_ready():
        return f"{VENV}"
    if not do_install:
        return f"would create {VENV}"
    if which("uv"):
        rc = run(["uv", "venv", str(VENV), "--python", "3.12"])
    else:
        rc = run([sys.executable, "-m", "venv", str(VENV)])
    return f"created {VENV}" if rc == 0 else f"venv creation failed (exit {rc})"


def ensure_package(*, do_install: bool, upgrade: bool, browser: bool) -> str:
    have = installed_version()
    if have and not upgrade:
        return f"{have}  (upgrade with: deps.py --upgrade)"
    if not do_install:
        return "would install notebooklm-py" if not have else "would upgrade notebooklm-py"

    # markdown (markdownify) is not optional in practice: notebook-dl defaults to
    # --format markdown, and the fetch hard-fails without it.
    extras = "browser,cookies,markdown" if browser else "cookies,markdown"
    spec = f"notebooklm-py[{extras}]"
    if which("uv"):
        cmd = ["uv", "pip", "install", "--python", str(PY), spec]
        if upgrade:
            cmd.insert(3, "--upgrade")
    else:
        cmd = [str(PY), "-m", "pip", "install", spec]
        if upgrade:
            cmd.insert(4, "--upgrade")
    rc = run(cmd)
    if rc != 0:
        return f"install failed (exit {rc}) — run manually: {' '.join(cmd)}"
    v = installed_version()
    return f"{'upgraded to' if upgrade else 'installed'} notebooklm-py {v}"


def ensure_chromium(*, do_install: bool) -> str:
    # Idempotency guard: Playwright's own installer is a no-op when the build is
    # present, but checking first keeps the report honest and the run silent.
    if chromium_ready():
        return "chromium present"
    if not do_install:
        return "would run: playwright install chromium (~170 MB)"
    rc = run([str(PY), "-m", "playwright", "install", "chromium"])
    if rc != 0:
        return f"chromium install failed (exit {rc})"
    return "chromium installed" if chromium_ready() else "chromium install did not verify"


def do_login() -> int:
    log()
    log(_c("1", "Opening a browser for Google sign-in…"))
    return subprocess.run([str(CLI), "login"]).returncode


# --------------------------------------------------------------------------- #

def main() -> int:
    p = argparse.ArgumentParser(
        description="Check and idempotently install notebook-dl's dependencies.")
    p.add_argument("--check", "--dry-run", dest="check", action="store_true",
                   help="Report only; install nothing.")
    p.add_argument("--no-browser", action="store_true",
                   help="Skip Playwright/Chromium (use browser-cookie auth instead).")
    p.add_argument("--upgrade", action="store_true",
                   help="Upgrade notebooklm-py (the fix when Google changes endpoints).")
    p.add_argument("--login", action="store_true",
                   help="Run the Google login flow once deps are ready.")
    args = p.parse_args()

    do_install = not args.check
    browser = not args.no_browser
    rows: list[tuple[str, str, str]] = []

    # --- python ------------------------------------------------------------ #
    if sys.version_info < MIN_PY:
        rows.append((MISS, "python", f"{sys.version_info.major}.{sys.version_info.minor} "
                                     f"— notebooklm-py needs >= {MIN_PY[0]}.{MIN_PY[1]}"))
    else:
        rows.append((OK, "python", sys.version.split()[0]))

    # --- venv + package ----------------------------------------------------- #
    venv_detail = ensure_venv(do_install=do_install)
    rows.append((OK if venv_ready() else MISS, "venv", venv_detail))

    pkg_detail = ensure_package(do_install=do_install, upgrade=args.upgrade, browser=browser)
    version = installed_version()
    rows.append((OK if version else MISS, "notebooklm-py", pkg_detail))

    md_detail = ensure_markdownify(do_install=do_install and bool(version))
    rows.append((OK if markdownify_ready() else MISS, "markdownify", md_detail))

    # --- chromium (only when the browser login path is wanted) -------------- #
    if browser:
        chromium_detail = ensure_chromium(do_install=do_install and bool(version))
        rows.append((OK if chromium_ready() else MISS, "chromium", chromium_detail))
    else:
        rows.append((INFO, "chromium", "skipped (--no-browser); use --browser-cookies to auth"))

    # --- auth (never auto-installable) -------------------------------------- #
    logged_in, detail = auth_state()
    if logged_in:
        rows.append((OK, "google auth", detail))
    else:
        rows.append((INFO, "google auth",
                     "not logged in — run: notebook-dl --login"))

    # --- report ------------------------------------------------------------- #
    log()
    log(_c("1", "notebook-dl — dependency check"))
    log("─" * 62)
    width = max(len(r[1]) for r in rows)
    for tag, name, detail in rows:
        log(f"  [{tag}]  {name.ljust(width)}  {detail}")
    log("─" * 62)

    deps_ready = (
        bool(version)
        and sys.version_info >= MIN_PY
        and markdownify_ready()
        and (chromium_ready() if browser else True)
    )
    log(f"  deps:  {OK if deps_ready else MISS}  {'READY' if deps_ready else 'NOT READY'}")
    log(f"  auth:  {OK if logged_in else INFO}  "
        f"{'READY' if logged_in else 'PENDING — run: notebook-dl --login'}")
    log()

    if args.login and deps_ready and not logged_in:
        rc = do_login()
        if rc != 0:
            log(_c("31", "login failed."))
            return 1
        log(_c("32", "logged in. Try:  notebook-dl --list"))
        return 0

    if not deps_ready:
        log(_c("31", "Some required dependencies are still missing (see above)."))
        if args.check:
            log("Re-run without --check to install them.")
        return 1

    if not logged_in:
        log("Next:  notebook-dl --login    (or: deps.py --login)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
