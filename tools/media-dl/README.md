# media-dl

Part of [super-tools](../../README.md).

Download audio/video from YouTube and 1800+ other sites via **yt-dlp**.

<!-- readme-example: skip: talks to the network -->
```sh
media-dl "https://youtu.be/ID"                 # -> bestaudio extracted to MP3
media-dl URL --video --max-height 720          # keep mp4, cap height
media-dl URL --subs-only --sub-lang pt-BR,en   # just the subtitles
media-dl CHANNEL_URL -n 5 --playlist           # newest 5 of a channel
media-dl URL --cookies-from-browser chrome     # pass bot/age/login gates
```

Files are written to `-o DIR` (default: the current directory) as
`<title> [<id>].<ext>`.

## Execution mode

By default media-dl runs inside a Docker image, `super-tools/media-dl:latest`,
built from the `Dockerfile` next to `main.py`. The image carries the latest
yt-dlp (with `curl_cffi` for `--impersonate`), ffmpeg and **deno**. It is built
automatically on first use; `--update-image` rebuilds it with `--no-cache
--pull` to pick up a newer yt-dlp. `main.py` is bind-mounted, not baked in, so
editing the tool needs no rebuild.

In Docker mode the output directory (and the `--cookies` file, if given) is
mounted at the same absolute path, and the run uses your uid:gid. yt-dlp's
component cache lives in `$ST_VAR/cache/media-dl` (the launcher sets `ST_VAR`
to `var/`).

The download runs in-process instead when any of these holds:

- `--no-docker` is given;
- `--cookies-from-browser` is given (the container cannot read the host's
  browser profile);
- `docker` is not on `PATH` or `docker info` fails.

In-process mode needs the `yt_dlp` Python module importable by the launcher's
interpreter (`tools/media-dl/.venv/bin/python` if present, else `python3`) and
`ffmpeg` on `PATH`. For YouTube it also needs a JS runtime that yt-dlp can use
to solve signature challenges; yt-dlp enables deno by default.

## JS runtime and challenge solver

`--js-runtimes` defaults to empty, which leaves yt-dlp's own default in place
(deno, which the image ships). Pass a comma-separated list, such as
`--js-runtimes deno`, to override it. `--remote-components` defaults to
`ejs:github`, which lets yt-dlp fetch the EJS challenge-solver component from
GitHub; `''` disables the fetch.

## Options

| Flag | Default | Meaning |
|---|---|---|
| `URL...` | (required) | One or more video, playlist or channel URLs. |
| `-o`, `--output-dir DIR` | `.` | Output directory. |
| `--video` | off | Keep full video (mp4, merged with ffmpeg). Without it, bestaudio is extracted to MP3. |
| `-b`, `--bitrate RATE` | `192k` | MP3 bitrate for audio extraction. |
| `--max-height PX` | `1080` | Maximum video height with `--video`. |
| `--playlist` | off | Download the whole playlist when the URL is one. |
| `-n`, `--max-videos N` | none | Only the newest N entries of a channel or playlist; implies playlist mode. |
| `--subs` | off | Also download subtitles (manual and auto-generated). |
| `--subs-only` | off | Only subtitles; skip the media. Implies `--subs`. |
| `--sub-lang LANGS` | `en` | Comma-separated subtitle languages, e.g. `pt-BR,en`. |
| `--sub-format FMT` | `vtt` | Subtitle format, e.g. `vtt`, `srt`, `ttml`. |
| `--cookies-from-browser BROWSER` | none | Load cookies from `firefox`, `chrome`, `chromium`, ...; forces in-process mode. |
| `--cookies FILE` | none | Netscape-format `cookies.txt`. |
| `--js-runtimes LIST` | empty (yt-dlp default: deno) | JS runtimes for YouTube cipher solving. |
| `--remote-components LIST` | `ejs:github` | Remote challenge components yt-dlp may fetch. |
| `--extractor-args IE:ARGS` | none | Raw per-extractor args, repeatable, e.g. `youtube:player_client=web,ios`. |
| `--player-client LIST` | none | Shortcut for `youtube:player_client`; a common fix for HTTP 403. |
| `--impersonate TARGET` | none | Impersonate a browser TLS fingerprint, e.g. `chrome` (needs `curl_cffi`). |
| `--rm-cache-dir` | off | Clear yt-dlp's cache before downloading. |
| `--no-docker` | off | Run in-process instead of in the Docker image. |
| `--update-image` | off | Rebuild the Docker image from scratch before a Docker-mode run. |

`media-dl --help` shows the manpage (`st-man media-dl`).

## Exit status

`0` when every download succeeded. `1` when, in-process, `yt_dlp` cannot be
imported or `ffmpeg` is missing. `2` on bad usage (argparse rejects an unknown
option, a missing URL or an invalid value). Otherwise yt-dlp's (or the
container's) non-zero code when a download failed.
