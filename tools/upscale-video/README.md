# upscale-video

Raise a video's resolution (e.g. **720p → 4K/8K**) with two backends behind one
interface.

```sh
upscale-video clip.mp4                       # 720p→4K, ffmpeg Lanczos, NVENC if present
upscale-video clip.mp4 --scale 1080          # gentler 720p→1080p
upscale-video clip.mp4 --mode ai --scale 4k  # Real-ESRGAN super-resolution
upscale-video clip.mp4 --scale 8k --force    # 8K is opt-in (huge + slow)
upscale-video clip.mp4 --dry-run             # print the commands, run nothing
```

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
