# Self-contained runtime for media-dl: the latest yt-dlp plus the binaries it
# needs — ffmpeg (extract/merge) and deno (the JS runtime yt-dlp uses to solve
# YouTube's EJS signature/n challenges; node is NOT a supported EJS runtime).
# yt-dlp[default] pulls curl_cffi so yt-dlp can impersonate a browser TLS
# fingerprint, which gets past most of YouTube's 403/429 bot gates.
#
# main.py is NOT baked in — it is bind-mounted at /app at run time, so editing
# the tool never requires a rebuild. Rebuild only to refresh yt-dlp/deno:
#   media-dl --update-image
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl unzip \
 && rm -rf /var/lib/apt/lists/*

# deno — the JS runtime yt-dlp enables by default for EJS challenge solving.
RUN ARCH="$(dpkg --print-architecture)"; \
    case "$ARCH" in \
      amd64) DENO_ARCH=x86_64-unknown-linux-gnu ;; \
      arm64) DENO_ARCH=aarch64-unknown-linux-gnu ;; \
      *) echo "unsupported arch: $ARCH" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/denoland/deno/releases/latest/download/deno-${DENO_ARCH}.zip" -o /tmp/deno.zip \
 && unzip -q /tmp/deno.zip -d /usr/local/bin \
 && rm /tmp/deno.zip && chmod +x /usr/local/bin/deno

# Latest yt-dlp at build time, with impersonation support. The build is run with
# --pull --no-cache by `media-dl --update-image`, so that always picks up fresh.
RUN pip install --no-cache-dir --upgrade "yt-dlp[default,curl-cffi]"

WORKDIR /work
ENTRYPOINT ["python3", "/app/main.py"]
