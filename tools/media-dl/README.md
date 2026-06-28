# media-dl

Download audio/video from YouTube and 1800+ other sites via **yt-dlp**.

```sh
media-dl "https://youtu.be/ID"                 # -> bestaudio extracted to MP3
media-dl URL --video --max-height 720          # keep mp4, cap height
media-dl URL --subs-only --sub-lang pt-BR,en   # just the subtitles
media-dl CHANNEL_URL -n 5 --playlist           # newest 5 of a channel
media-dl URL --cookies-from-browser chrome     # pass bot/age/login gates
```

Needs **ffmpeg** on PATH (extraction/merging) and, for YouTube, **node** (the
default `--js-runtimes node` solves signature ciphers; the EJS challenge solver
is fetched via `--remote-components ejs:github`).
