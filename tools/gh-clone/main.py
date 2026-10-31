#!/usr/bin/env python3
"""gh-clone — clone many GitHub repositories in parallel from a TXT or JSON list."""
# MANPAGE >>>
# NAME
#     gh-clone — clone many GitHub repositories in parallel from a list file
# NEEDS
#     binary: python3, git; credential: GitHub credentials for private repos; service: GitHub.
# SYNOPSIS
#     gh-clone <list> [-o DIR] [-w N] [--depth N] [--branch B]
#              [--update-existing] [--retries N] [--timeout S] [--dry-run]
#              [--log-file FILE]
# DESCRIPTION
#     Reads a TXT (one URL per line, # comments allowed) or JSON (a URL array,
#     or an object with a "repos" array) list of GitHub repositories and clones
#     them concurrently into <DIR>/<owner>/<repo>. URLs are validated (https or
#     git@ github.com only), de-duplicated, and each clone retries with backoff.
#     Already-present repos are skipped, or fast-forward pulled with
#     --update-existing. Progress goes to stderr; the destination directory is
#     printed on stdout.
#
#     With -o omitted, repos land run-stamped under
#     var/out/gh-clone/<run-id>/ (git-ignored). Pass -o to clone into a
#     location you keep (and to make --update-existing meaningful across runs).
# OPTIONS
#     -o, --output DIR    destination root (default: var/out/gh-clone/<run-id>)
#     -w, --workers N     concurrent clones (default 4)
#     --depth N           shallow clone to this history depth
#     --branch B          clone only branch B (--single-branch)
#     --update-existing   git pull --ff-only repos already cloned
#     --retries N         retries after the first attempt (default 2)
#     --timeout S         per-git-command timeout, seconds (default 1800)
#     --dry-run           show what would happen; clone nothing
#     --log-file FILE     also write a detailed log to FILE
# EXIT STATUS
#     0  all repositories cloned/updated/skipped
#     1  one or more repositories failed
#     2  usage error (bad option, missing argument, invalid value)
#     3  bad input file (including empty lists), or git unavailable
# ENVIRONMENT
#     ST_VAR, ST_RUN_ID, ST_LOG_LEVEL — set by the launcher (see README).
# EXAMPLES
#     gh-clone repos.txt -o ~/src
#     gh-clone repos.json --depth 1 --workers 8
#     gh-clone repos.txt --update-existing -o ~/src
# KEYWORDS
#     github git clone bulk batch parallel repositories mirror download
#     shallow pull update concurrent vcs
# SEE ALSO
#     st-man - README.md
# MANPAGE <<<

from __future__ import annotations

import argparse
import datetime as _dt
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

TOOL = "gh-clone"

# ── super-tools runtime: var/ output, per-run id, stderr logging ──────
# ST_VAR / ST_RUN_ID are set by the launcher; fall back for direct invocation.
VAR = Path(os.environ.get("ST_VAR") or Path(__file__).resolve().parents[2] / "var")
RUN_ID = os.environ.get("ST_RUN_ID") or (
    _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex()
)
os.environ["ST_RUN_ID"] = RUN_ID

LOG = logging.getLogger(TOOL)


@dataclass(frozen=True)
class Result:
    url: str
    destination: Path
    status: str
    message: str = ""


def run_out_dir() -> Path:
    """Created, run-stamped output dir: var/out/gh-clone/<run-id>/."""
    d = VAR / "out" / TOOL / RUN_ID
    d.mkdir(parents=True, exist_ok=True)
    return d


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog=TOOL, description="Clone many GitHub repositories in parallel."
    )
    parser.add_argument("input_file", type=Path, help="TXT or JSON file of repository URLs.")
    parser.add_argument(
        "-o", "--output", type=Path, default=None,
        help="Destination directory. Default: var/out/%s/<run-id>" % TOOL,
    )
    parser.add_argument("-w", "--workers", type=int, default=4,
                        help="Concurrent clone operations. Default: 4")
    parser.add_argument("--depth", type=int, default=None,
                        help="Use shallow clones with this history depth.")
    parser.add_argument("--branch", help="Clone only this branch.")
    parser.add_argument("--update-existing", action="store_true",
                        help="Run git pull --ff-only for repositories already cloned.")
    parser.add_argument("--retries", type=int, default=2,
                        help="Retries after the initial attempt. Default: 2")
    parser.add_argument("--timeout", type=int, default=1800,
                        help="Timeout per Git command in seconds. Default: 1800")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show operations without cloning.")
    parser.add_argument("--log-file", type=Path, help="Optional detailed log file.")
    return parser.parse_args(argv)


def configure_logging(log_file: Path | None) -> None:
    """Diagnostics to stderr; level from ST_LOG_LEVEL. Optional file handler."""
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=os.environ.get("ST_LOG_LEVEL", "info").upper(),
        format="%(levelname)s " + TOOL + ": %(message)s",
        handlers=handlers,
    )


def load_urls(input_file: Path) -> list[str]:
    if not input_file.is_file():
        raise FileNotFoundError(f"Input file not found: {input_file}")

    if input_file.suffix.lower() == ".json":
        with input_file.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, list):
            raw_urls = data
        elif isinstance(data, dict) and isinstance(data.get("repos"), list):
            raw_urls = data["repos"]
        else:
            raise ValueError("JSON must be a URL list or an object containing a 'repos' list.")
    else:
        raw_urls = []
        with input_file.open("r", encoding="utf-8") as handle:
            for line in handle:
                value = line.strip()
                if value and not value.startswith("#"):
                    raw_urls.append(value)

    if not all(isinstance(url, str) for url in raw_urls):
        raise ValueError("Every repository URL must be a string.")

    # Stable de-duplication.
    return list(dict.fromkeys(url.strip() for url in raw_urls if url.strip()))


def validate_url(url: str) -> None:
    https = re.compile(r"^https?://(?:www\.)?github\.com/[^/\s]+/[^/\s]+/?$", re.IGNORECASE)
    ssh = re.compile(r"^git@github\.com:[^/\s]+/[^/\s]+/?$", re.IGNORECASE)
    if not (https.match(url) or ssh.match(url)):
        raise ValueError(f"Malformed or unsupported GitHub URL: {url}")


def repo_parts(url: str) -> tuple[str, str]:
    if url.startswith("git@"):
        path = url.split(":", 1)[1]
    else:
        path = urlparse(url).path.lstrip("/")

    parts = path.rstrip("/").split("/")
    if len(parts) < 2:
        raise ValueError(f"Cannot determine owner/repository from: {url}")

    owner = parts[-2]
    repo = parts[-1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    return owner, repo


def run_git(command: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, text=True, capture_output=True, timeout=timeout, check=False)


def clone_one(
    url: str,
    output: Path,
    depth: int | None,
    branch: str | None,
    update_existing: bool,
    retries: int,
    timeout: int,
    dry_run: bool,
) -> Result:
    validate_url(url)
    owner, repo = repo_parts(url)
    destination = output / owner / repo

    if dry_run:
        action = "update" if destination.exists() and update_existing else "clone"
        return Result(url, destination, "dry-run", action)

    if destination.exists():
        if not (destination / ".git").is_dir():
            return Result(url, destination, "failed", "Destination exists but is not a Git repository.")
        if not update_existing:
            return Result(url, destination, "skipped", "Already exists.")
        process = run_git(["git", "-C", str(destination), "pull", "--ff-only"], timeout)
        if process.returncode == 0:
            return Result(url, destination, "updated", process.stdout.strip())
        return Result(url, destination, "failed", (process.stderr or process.stdout).strip())

    destination.parent.mkdir(parents=True, exist_ok=True)

    command = ["git", "clone"]
    if depth is not None:
        command.extend(["--depth", str(depth)])
    if branch:
        command.extend(["--branch", branch, "--single-branch"])
    command.extend([url, str(destination)])

    attempts = retries + 1
    error = ""
    for attempt in range(1, attempts + 1):
        process = run_git(command, timeout)
        if process.returncode == 0:
            return Result(url, destination, "cloned", process.stdout.strip())
        error = (process.stderr or process.stdout).strip()
        if destination.exists() and not (destination / ".git").is_dir():
            shutil.rmtree(destination, ignore_errors=True)
        if attempt < attempts:
            delay = min(2 ** attempt, 10)
            LOG.warning("Failed %s; retrying in %ss (%s/%s)", url, delay, attempt, attempts)
            time.sleep(delay)

    return Result(url, destination, "failed", error)


def ensure_git() -> None:
    try:
        process = subprocess.run(["git", "--version"], text=True, capture_output=True, check=False)
    except FileNotFoundError as exc:
        raise RuntimeError("Git is not installed or not available in PATH.") from exc
    if process.returncode != 0:
        raise RuntimeError("Git could not be executed.")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    configure_logging(args.log_file)

    if args.workers < 1:
        LOG.error("--workers must be at least 1")
        return 2
    if args.retries < 0:
        LOG.error("--retries cannot be negative")
        return 2
    if args.depth is not None and args.depth < 1:
        LOG.error("--depth must be at least 1")
        return 2

    try:
        ensure_git()
        urls = load_urls(args.input_file)
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        LOG.error("%s", exc)
        return 3

    if not urls:
        LOG.error("No repository URLs found.")
        return 3

    # Default output: a run-stamped dir under var/out; -o overrides.
    output = args.output if args.output is not None else run_out_dir()
    output.mkdir(parents=True, exist_ok=True)
    LOG.info("Processing %d repositories into %s (run %s)", len(urls), output, RUN_ID)

    results: list[Result] = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(
                clone_one, url, output, args.depth, args.branch,
                args.update_existing, args.retries, args.timeout, args.dry_run,
            ): url
            for url in urls
        }
        for future in as_completed(futures):
            url = futures[future]
            try:
                result = future.result()
            except Exception as exc:  # noqa: BLE001 — one repo must not abort the batch
                result = Result(url, output, "failed", str(exc))
            results.append(result)
            level = logging.ERROR if result.status == "failed" else logging.INFO
            LOG.log(
                level, "[%s] %s -> %s%s",
                result.status.upper(), result.url, result.destination,
                f" | {result.message}" if result.message else "",
            )

    counts: dict[str, int] = {}
    for result in results:
        counts[result.status] = counts.get(result.status, 0) + 1
    summary = ", ".join(f"{status}={count}" for status, count in sorted(counts.items()))
    LOG.info("Finished: %s", summary)

    print(output)  # data on stdout: where the repositories landed
    return 1 if counts.get("failed", 0) else 0


if __name__ == "__main__":
    raise SystemExit(main())
