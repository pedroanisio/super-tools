# yt-channel-stats

Part of [super-tools](../../README.md).

Public stats for any YouTube channel via **yt-dlp** — no API key, nothing downloaded.

<!-- readme-example: skip: talks to the network -->
```sh
yt-channel-stats @JulianGoldieSEO                    # videos + shorts + live
yt-channel-stats @a @b @c --tabs videos -n 200       # quick side-by-side
yt-channel-stats @x --deep 30                        # + exact likes/comments, newest 30 per tab
yt-channel-stats @x --json | jq '.tabs.videos.top'   # machine-readable
yt-channel-stats --from-dir var/out/yt-channel-stats/<run-id>/x   # re-analyse offline
```

Per tab: upload count, total / median / mean / p90 / max views, median length,
cadence over 30/90/365 days, top videos scored against the tab's median views,
and the title terms over-represented in the top 10%.

Each run writes `<tab>.json` (raw listing), `videos.csv`, `stats.json`,
`report.md` and `report.pdf` (`--no-pdf` skips it; a multi-channel run adds `comparison.pdf`) under `var/out/yt-channel-stats/<run-id>/<channel>/`.

The listing only carries what the channel page shows: rounded view counts,
approximate dates beyond a few weeks, and no date or duration for Shorts.
`--deep N` costs one request per video and YouTube may rate-limit large values.

## Exit status

0 every channel reported; 1 one or more channels could not be fetched; 2 usage error (bad option, missing argument, invalid value); 3 yt-dlp unavailable.
