#!/usr/bin/env python3
"""Download video/audio from YouTube (and 1800+ other sites) via yt-dlp.

Thin wrapper over yt-dlp: by default it grabs bestaudio and extracts an MP3
(ready to feed into a transcriber); use --video to keep the full muxed video.

Requires: yt-dlp (in the venv) and ffmpeg on PATH for extraction/merging.
"""

# MANPAGE >>>
# NAME
#     media-dl — download audio/video from YouTube and 1800+ sites (yt-dlp)
# NEEDS
#     binary: python3, Docker; or yt-dlp, ffmpeg, deno locally; credential: site cookies where required; service: Docker daemon by default; source media sites.
# SYNOPSIS
#     media-dl URL... [-o DIR] [--video] [-b BITRATE] [--max-height PX]
#              [--playlist] [-n N] [--subs|--subs-only] [--sub-lang LANGS]
#              [--cookies-from-browser BROWSER] [--cookies FILE]
#              [--player-client LIST] [--extractor-args IE:ARGS] [--impersonate T]
#              [--rm-cache-dir] [--no-docker] [--update-image]
# DESCRIPTION
#     Wraps yt-dlp. By default extracts bestaudio to MP3; --video keeps the full
#     muxed video (mp4, height-capped). Handles playlists/channels (--playlist,
#     -n to cap to the newest N), subtitle sidecars (--subs / --subs-only), and
#     bot/age/login gates via browser cookies. For YouTube it relies on deno
#     (the JS runtime) plus the EJS challenge solver, both bundled in the image.
#
#     By default the download runs inside a Docker image that bundles the LATEST
#     yt-dlp plus ffmpeg and deno — so it keeps working even when the local
#     yt-dlp is stale or missing. The image is built automatically on first use;
#     refresh it (newest yt-dlp) with --update-image. --no-docker forces the
#     in-process yt-dlp instead. Browser-cookie runs always stay in-process
#     (the container can't read the host's browser profile), and so does any
#     run where docker is not on PATH or `docker info` fails.
# OPTIONS
#     -o, --output-dir DIR        output directory (default: current dir)
#     --video                     keep full video (mp4); default extracts MP3
#     -b, --bitrate RATE          MP3 bitrate for audio extraction (default 192k)
#     --max-height PX             max video height with --video (default 1080)
#     --playlist                  download the whole playlist if the URL is one
#     -n, --max-videos N          for a channel/playlist, only the newest N
#     --subs                      also download subtitles (manual + auto)
#     --subs-only                 only subtitles/transcript, skip media
#     --sub-lang LANGS            subtitle langs, e.g. 'pt-BR,en' (default en)
#     --sub-format FMT            vtt|srt|ttml (default vtt)
#     --cookies-from-browser B    load cookies from firefox|chrome|chromium|...
#     --cookies FILE              Netscape cookies.txt instead of a browser
#     --js-runtimes LIST          JS runtimes for YouTube ciphers (default empty:
#                                 yt-dlp's own default, deno)
#     --remote-components LIST    remote challenge components (default ejs:github)
#     --player-client LIST        youtube player_client list, e.g. web,ios (403 fix)
#     --extractor-args IE:ARGS    raw per-extractor args (repeatable)
#     --impersonate TARGET        impersonate a browser TLS fingerprint (curl_cffi)
#     --rm-cache-dir              clear yt-dlp's cache before downloading
#     --no-docker                 run in-process instead of the Docker runtime
#     --update-image              rebuild the Docker runtime for the latest yt-dlp
#     -h, --help                  show this manpage
# EXIT STATUS
#     0         all downloads ok
#     1         in-process run: the yt_dlp module cannot be imported, or ffmpeg
#               is not on PATH
#     2         bad usage (argparse: unknown option, missing URL, bad value)
#     non-zero  otherwise, yt-dlp's (or the container's) code when a download
#               failed
# ENVIRONMENT
#     Default (Docker) mode needs only a working Docker daemon; the image bundles
#     yt-dlp, ffmpeg and deno. In-process, requires the yt_dlp Python module
#     and ffmpeg on PATH (and deno for YouTube). ST_VAR, if set, holds the runtime's yt-dlp
#     component cache (var/cache/media-dl).
#     MEDIA_DL_IN_CONTAINER=1 marks the copy of media-dl running inside its own
#     image (Docker mode passes it to `docker run`), so that copy downloads
#     in-process instead of dispatching to Docker again. Not for manual use.
# KEYWORDS
#     download youtube video audio mp3 yt-dlp playlist channel subtitles
#     transcript cookies media fetch stream rip ytdl
# SEE ALSO
#     to-mp3 - transcribe - st-man
# MANPAGE <<<

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

# Runtime that ships the latest yt-dlp + ffmpeg + deno (see Dockerfile alongside).
HERE = Path(__file__).resolve().parent
IMAGE = "super-tools/media-dl:latest"
_DEVNULL = subprocess.DEVNULL


def in_container() -> bool:
    """True when we are already running inside the media-dl image (set by the
    docker invocation below), so the native code path runs without re-dispatching."""
    return os.environ.get("MEDIA_DL_IN_CONTAINER") == "1"


def docker_usable() -> bool:
    """docker on PATH AND a daemon we can actually talk to."""
    if shutil.which("docker") is None:
        return False
    return subprocess.run(
        ["docker", "info"], stdout=_DEVNULL, stderr=_DEVNULL
    ).returncode == 0


def ensure_image(force: bool = False) -> None:
    """Build the runtime image if it is missing (or rebuild fresh when forced)."""
    if not force:
        have = subprocess.run(
            ["docker", "image", "inspect", IMAGE], stdout=_DEVNULL, stderr=_DEVNULL
        ).returncode == 0
        if have:
            return
    print(f"media-dl: building {IMAGE} (latest yt-dlp)…", file=sys.stderr)
    cmd = ["docker", "build", "-t", IMAGE]
    if force:
        cmd += ["--no-cache", "--pull"]
    cmd += [str(HERE)]
    subprocess.run(cmd, check=True)


def run_in_docker(args: argparse.Namespace) -> int:
    """Re-run this tool inside the image. We bind-mount the output dir (and any
    cookies file) at their *same absolute paths*, then append `-o <abs>` so the
    in-container run writes to the exact host location with no path rewriting."""
    ensure_image(force=args.update_image)

    out = args.output_dir.resolve()
    out.mkdir(parents=True, exist_ok=True)

    # A writable HOME for yt-dlp's remote-component cache (we run as the host
    # uid:gid, which has no entry in the image's /etc/passwd).
    st_var = os.environ.get("ST_VAR")
    cache = (Path(st_var) / "cache" / "media-dl") if st_var else (out / ".media-dl-cache")
    cache.mkdir(parents=True, exist_ok=True)

    mounts = ["-v", f"{out}:{out}", "-v", f"{HERE}:/app:ro", "-v", f"{cache}:/cache"]
    overrides = ["-o", str(out)]
    if args.cookies:
        cookies = Path(args.cookies).resolve()
        mounts += ["-v", f"{cookies}:{cookies}:ro"]
        overrides += ["--cookies", str(cookies)]

    cmd = [
        "docker", "run", "--rm",
        "--user", f"{os.getuid()}:{os.getgid()}",
        "-e", "MEDIA_DL_IN_CONTAINER=1",
        "-e", "HOME=/cache",
        *mounts,
        "-w", str(out),
        IMAGE,
        # Original argv first, then the path overrides win (argparse takes the
        # last value for single-valued options).
        *sys.argv[1:], *overrides,
    ]
    return subprocess.run(cmd).returncode


def parse_extractor_args(items: list[str]) -> dict:
    """Parse yt-dlp-style 'IE:key=v1,v2;key2=v3' strings into the nested dict
    yt-dlp's extractor_args option expects: {'youtube': {'player_client': ['web']}}."""
    out: dict = {}
    for item in items:
        if ":" not in item:
            raise ValueError(f"--extractor-args needs IE:ARGS form, got: {item!r}")
        ie, _, argstr = item.partition(":")
        bucket = out.setdefault(ie.strip().lower(), {})
        for part in argstr.split(";"):
            part = part.strip()
            if not part:
                continue
            key, _, val = part.partition("=")
            bucket[key.strip()] = [v for v in val.split(",") if v]
    return out


def build_opts(args: argparse.Namespace) -> dict:
    outtmpl = str(args.output_dir / "%(title)s [%(id)s].%(ext)s")
    # A channel/playlist URL with a cap counts as playlist mode.
    as_playlist = args.playlist or args.max_videos is not None
    opts: dict = {
        "outtmpl": outtmpl,
        "noplaylist": not as_playlist,
        "ignoreerrors": True,
        "quiet": False,
        "no_warnings": False,
        "writesubtitles": args.subs,
        "writeautomaticsub": args.subs,
        "subtitleslangs": (
            [l.strip() for l in args.sub_lang.split(",") if l.strip()]
            if args.subs else []
        ),
        "subtitlesformat": args.sub_format,
    }
    # Transcript-only: fetch the subtitle sidecars but skip the media stream.
    if args.subs_only:
        opts["skip_download"] = True
    # YouTube needs a JS runtime to solve signature/n ciphers. yt-dlp enables
    # deno by default (shipped in the image); only override when asked.
    if args.js_runtimes:
        opts["js_runtimes"] = {r: {} for r in args.js_runtimes.split(",")}
    # The n-challenge solver is shipped as a remote EJS component; without it
    # YouTube returns only storyboard images. Default to fetching it.
    if args.remote_components:
        opts["remote_components"] = set(args.remote_components.split(","))
    # Per-extractor knobs, e.g. youtube:player_client=web,ios to dodge 403s by
    # switching which client API yt-dlp pretends to be.
    extractor_args = parse_extractor_args(list(args.extractor_args or []))
    if args.player_client:
        clients = [c for c in args.player_client.split(",") if c]
        extractor_args.setdefault("youtube", {})["player_client"] = clients
    if extractor_args:
        opts["extractor_args"] = extractor_args
    # Impersonate a real browser's TLS/HTTP fingerprint (needs curl_cffi, in the
    # image). The YouTube extractor often requests this on its own; this forces it.
    if args.impersonate:
        from yt_dlp.networking.impersonate import ImpersonateTarget
        opts["impersonate"] = ImpersonateTarget.from_str(args.impersonate)
    # Browser cookies get past "confirm you're not a bot" / age / login gates.
    if args.cookies_from_browser:
        opts["cookiesfrombrowser"] = (args.cookies_from_browser,)
    if args.cookies:
        opts["cookiefile"] = str(args.cookies)
    # Cap to the newest N entries of a channel/playlist (sorted newest-first).
    if args.max_videos is not None:
        opts["playlistend"] = args.max_videos
    if args.video:
        # Keep video: cap height, prefer mp4, merge with ffmpeg.
        opts["format"] = (
            f"bestvideo[height<={args.max_height}]+bestaudio/best[height<={args.max_height}]"
        )
        opts["merge_output_format"] = "mp4"
    else:
        # Audio-only: extract to mp3 for the transcription pipeline.
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": args.bitrate.rstrip("k"),
            }
        ]
    return opts


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("urls", nargs="+", help="Video/playlist URLs to download.")
    p.add_argument(
        "-o", "--output-dir", type=Path, default=Path("."),
        help="Output directory (default: current dir).",
    )
    p.add_argument(
        "--video", action="store_true",
        help="Keep full video (mp4). Default extracts audio to mp3.",
    )
    p.add_argument(
        "-b", "--bitrate", default="192k",
        help="MP3 bitrate for audio extraction, e.g. 128k, 192k, 320k.",
    )
    p.add_argument(
        "--max-height", type=int, default=1080,
        help="Max video height when using --video (default: 1080).",
    )
    p.add_argument(
        "--playlist", action="store_true",
        help="Download whole playlist if URL points to one (default: single video).",
    )
    p.add_argument(
        "-n", "--max-videos", type=int, metavar="N",
        help="For a channel/playlist URL, download only the newest N entries.",
    )
    p.add_argument(
        "--subs", action="store_true",
        help="Also download subtitles (manual + auto-generated).",
    )
    p.add_argument(
        "--subs-only", action="store_true",
        help="Download only the transcript/subtitles, skip the media. "
             "Implies --subs.",
    )
    p.add_argument(
        "--sub-lang", default="en",
        help="Comma-separated subtitle language codes for --subs, e.g. "
             "'pt-BR,en' (default: en).",
    )
    p.add_argument(
        "--sub-format", default="vtt",
        help="Subtitle file format, e.g. vtt, srt, ttml (default: vtt).",
    )
    p.add_argument(
        "--cookies-from-browser", metavar="BROWSER",
        help="Load cookies from a browser (firefox, chrome, chromium, ...) "
             "to pass bot/age/login checks.",
    )
    p.add_argument(
        "--cookies", type=Path, metavar="FILE",
        help="Path to a Netscape-format cookies.txt file (alternative to "
             "--cookies-from-browser).",
    )
    p.add_argument(
        "--js-runtimes", default="", metavar="LIST",
        help="Comma-separated JS runtimes for YouTube cipher solving, e.g. "
             "'deno' (default: empty = yt-dlp's default, deno, shipped in the image).",
    )
    p.add_argument(
        "--remote-components", default="ejs:github", metavar="LIST",
        help="Remote components yt-dlp may fetch for challenge solving "
             "(default: ejs:github, needed for YouTube). Pass '' to disable.",
    )
    p.add_argument(
        "--extractor-args", action="append", metavar="IE:ARGS",
        help="Per-extractor args, repeatable, e.g. "
             "'youtube:player_client=web,ios'. See yt-dlp's extractor docs.",
    )
    p.add_argument(
        "--player-client", metavar="LIST",
        help="Shortcut for youtube:player_client — comma-separated clients to "
             "try, e.g. 'web,ios'. A common fix for HTTP 403 on video data.",
    )
    p.add_argument(
        "--impersonate", metavar="TARGET",
        help="Impersonate a browser's TLS fingerprint, e.g. 'chrome' or "
             "'chrome-110' (uses curl_cffi, bundled in the image).",
    )
    p.add_argument(
        "--rm-cache-dir", action="store_true",
        help="Clear yt-dlp's cache before downloading (stale player JS/sigs "
             "can cause 403s).",
    )
    p.add_argument(
        "--no-docker", action="store_true",
        help="Use the in-process yt-dlp instead of the Docker runtime.",
    )
    p.add_argument(
        "--update-image", action="store_true",
        help="Rebuild the Docker runtime from scratch to pull the latest yt-dlp.",
    )
    args = p.parse_args()
    if args.subs_only:
        args.subs = True

    # Dispatch to the Docker runtime by default: it carries the latest yt-dlp
    # plus ffmpeg and deno, sidestepping a stale/missing local install. Browser
    # cookies need the host's browser profile, so those runs stay in-process.
    use_docker = not (args.no_docker or in_container() or args.cookies_from_browser)
    if use_docker and docker_usable():
        return run_in_docker(args)
    if (args.no_docker or args.update_image) and not docker_usable() and not in_container():
        print("media-dl: docker requested but no usable daemon found.", file=sys.stderr)

    try:
        import yt_dlp
    except ImportError:
        print(
            "yt-dlp not installed and no Docker runtime available.\n"
            "Install Docker (media-dl uses it by default) or run: uv pip install yt-dlp",
            file=sys.stderr,
        )
        return 1

    if shutil.which("ffmpeg") is None:
        print("ffmpeg not found. Install it (e.g. `sudo apt install ffmpeg`).", file=sys.stderr)
        return 1

    args.output_dir.mkdir(parents=True, exist_ok=True)

    opts = build_opts(args)
    with yt_dlp.YoutubeDL(opts) as ydl:
        if args.rm_cache_dir:
            ydl.cache.remove()
        ret = ydl.download(args.urls)

    # yt-dlp returns 0 on success, non-zero if any download failed (with
    # ignoreerrors it still reports failures via this code).
    return int(ret)


if __name__ == "__main__":
    sys.exit(main())
