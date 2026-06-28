#!/usr/bin/env python3
"""Download video/audio from YouTube (and 1800+ other sites) via yt-dlp.

Thin wrapper over yt-dlp: by default it grabs bestaudio and extracts an MP3
(ready to feed into a transcriber); use --video to keep the full muxed video.

Requires: yt-dlp (in the venv) and ffmpeg on PATH for extraction/merging.
"""

# MANPAGE >>>
# NAME
#     media-dl — download audio/video from YouTube and 1800+ sites (yt-dlp)
# SYNOPSIS
#     media-dl URL... [-o DIR] [--video] [-b BITRATE] [--max-height PX]
#              [--playlist] [-n N] [--subs|--subs-only] [--sub-lang LANGS]
#              [--cookies-from-browser BROWSER] [--cookies FILE]
# DESCRIPTION
#     Wraps yt-dlp. By default extracts bestaudio to MP3; --video keeps the full
#     muxed video (mp4, height-capped). Handles playlists/channels (--playlist,
#     -n to cap to the newest N), subtitle sidecars (--subs / --subs-only), and
#     bot/age/login gates via browser cookies. For YouTube it points yt-dlp at a
#     JS runtime (node) and fetches the EJS challenge solver by default.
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
#     --js-runtimes LIST          JS runtimes for YouTube ciphers (default node)
#     --remote-components LIST    remote challenge components (default ejs:github)
#     -h, --help                  show this manpage
# EXIT STATUS
#     0  all downloads ok      1  ffmpeg missing      non-zero  a download failed
# ENVIRONMENT
#     Requires ffmpeg on PATH; YouTube also needs node (for --js-runtimes node).
# KEYWORDS
#     download youtube video audio mp3 yt-dlp playlist channel subtitles
#     transcript cookies media fetch stream rip ytdl
# SEE ALSO
#     to-mp3 - transcribe - st-man
# MANPAGE <<<

import argparse
import shutil
import sys
from pathlib import Path

try:
    import yt_dlp
except ImportError:
    print("yt-dlp not installed. Run: uv pip install yt-dlp", file=sys.stderr)
    sys.exit(1)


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
    # YouTube needs a JS runtime to solve signature ciphers; yt-dlp only
    # auto-enables deno, so point it at node if that's what's available.
    if args.js_runtimes:
        opts["js_runtimes"] = {r: {} for r in args.js_runtimes.split(",")}
    # The n-challenge solver is shipped as a remote EJS component; without it
    # YouTube returns only storyboard images. Default to fetching it.
    if args.remote_components:
        opts["remote_components"] = set(args.remote_components.split(","))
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
        "--js-runtimes", default="node", metavar="LIST",
        help="Comma-separated JS runtimes for YouTube cipher solving, e.g. "
             "'node' or 'deno' (default: node). Pass '' to let yt-dlp decide.",
    )
    p.add_argument(
        "--remote-components", default="ejs:github", metavar="LIST",
        help="Remote components yt-dlp may fetch for challenge solving "
             "(default: ejs:github, needed for YouTube). Pass '' to disable.",
    )
    args = p.parse_args()
    if args.subs_only:
        args.subs = True

    if shutil.which("ffmpeg") is None:
        print("ffmpeg not found. Install it (e.g. `sudo apt install ffmpeg`).", file=sys.stderr)
        return 1

    args.output_dir.mkdir(parents=True, exist_ok=True)

    opts = build_opts(args)
    with yt_dlp.YoutubeDL(opts) as ydl:
        ret = ydl.download(args.urls)

    # yt-dlp returns 0 on success, non-zero if any download failed (with
    # ignoreerrors it still reports failures via this code).
    return int(ret)


if __name__ == "__main__":
    sys.exit(main())
