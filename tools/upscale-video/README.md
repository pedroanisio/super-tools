# upscale-video

Part of [super-tools](../../README.md).

Raise a video's resolution (e.g. **720p → 4K/8K**) with two backends behind one
interface.

<!-- readme-example: skip: needs clip.mp4 and ffmpeg -->
```sh
upscale-video clip.mp4                       # 720p→4K, ffmpeg Lanczos, NVENC if present
upscale-video clip.mp4 --scale 1080          # gentler 720p→1080p
upscale-video clip.mp4 --mode ai --scale 4k  # Real-ESRGAN super-resolution
upscale-video clip.mp4 --scale 8k --force    # 8K is opt-in (huge + slow)
upscale-video clip.mp4 --mode ai --start 00:01:30 --duration 10   # 10s sample
upscale-video clip.mp4 --dry-run             # print the commands, run nothing
```

## Sampling a time window (`--start` / `--duration`)

AI mode is slow (seconds per frame). Before committing to a full render, test
your settings on a short slice: `--start` seeks into the source and `--duration`
caps how much is processed — so only the sampled frames get extracted and
upscaled, and the audio is trimmed to match. Times accept `SS[.ms]`, `MM:SS`, or
`HH:MM:SS`.

<!-- readme-example: skip: needs movie.mp4 and a GPU -->
```sh
upscale-video movie.mp4 --mode ai --scale 4k --start 90 --duration 5   # 5s @ 1m30s
```

Tip: `--model realesr-animevideov3` is much faster (and lighter on VRAM) than the
default `realesrgan-x4plus` — pair it with a sample window for quick iteration.

Two modes (`--mode`):

- **`fast`** (default) — ffmpeg `scale=lanczos`. Zero extra deps, runs anywhere
  ffmpeg does. This is *interpolation*: it enlarges frames without inventing
  detail. Great for 720p→1080p; a clean-but-soft path to 4K/8K.
- **`ai`** — Real-ESRGAN via `realesrgan-ncnn-vulkan`: extracts every frame,
  super-resolves it on the GPU (native ×4), re-muxes the original audio. Real
  detail, but far slower and needs the binary + a working Vulkan GPU.

Either way the pipeline ends with an ffmpeg scale to the **exact** target height,
so the AI model's fixed ×4 output lands on real 4K (2160) or 8K (4320). Encoding
auto-selects **NVENC** when an NVIDIA GPU is present (makes 8K tractable), else
libx264. Aspect ratio, audio, and frame rate are preserved.

## Dependencies — the `deps.py` sidecar

`fast` needs only **ffmpeg + ffprobe**. `ai` additionally needs the
`realesrgan-ncnn-vulkan` binary and a Vulkan-capable GPU driver.
[`deps.py`](deps.py) checks for all of these and installs what's missing. It is
**idempotent** — every step checks before acting, so re-running is a no-op.

<!-- readme-example: skip: installs packages and downloads models -->
```sh
python3 tools/upscale-video/deps.py              # ensure fast backend; report ai
python3 tools/upscale-video/deps.py --ai         # + download Real-ESRGAN into vendor/
python3 tools/upscale-video/deps.py --check --ai # report only (exit 0 = ready)
python3 tools/upscale-video/deps.py --check --ai --probe   # confirm ai uses the GPU
```

The AI binary is downloaded into this tool's `vendor/` dir (git-ignored); nothing
global is touched. `--probe` runs the binary once and reports the **actual**
Vulkan device selected — a registered GPU driver can still fall back to slow CPU
(software) rendering, and this is the only reliable way to tell.

**Models** (`--model`): `realesrgan-x4plus` (photo, default),
`realesr-animevideov3` (anime/cartoon — much faster), `realesrgan-x4plus-anime`.
