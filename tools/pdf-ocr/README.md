# pdf-ocr

Part of [super-tools](../../README.md).

OCR **scanned** PDF pages into text + boxes — the scanned-page counterpart to
`pdf-extract`. Render each page (pdftoppm), OCR it, emit a JSON bundle of
per-page text and line boxes in PDF points (origin bottom-left, the same space
as `pdf-extract`'s `layout_runs`). Route a document here when `pdf-extract`'s
`scan_score` is high (no usable text layer).

<!-- readme-example: skip: needs scan.pdf and an OCR engine -->
```sh
pdf-ocr scan.pdf                                  # tesseract (default), all pages
pdf-ocr scan.pdf --pages 1-5 --dpi 300            # first 5 pages at 300 dpi
pdf-ocr scan.pdf --engine oar-ocr                 # PP-OCRv5 (CPU), native boxes
```

Data (the JSON bundle) → stdout; diagnostics → stderr. Rendered PNGs are scratch
under `var/tmp/pdf-ocr/<run-id>/`.

## Build

`bin/pdf-ocr` builds `target/release/pdf-ocr` with cargo on its first run. The
build needs the OpenSSL headers and pkg-config (Debian/Ubuntu: `libssl-dev
pkg-config`): ONNX Runtime's build script (`ort-sys`, through oar-ocr's default
`download-binaries` feature) downloads the runtime over native TLS, which links
`openssl-sys`.

## Two engines (measured on a 476-page scanned textbook)

| engine | speed | quality | notes |
|---|---|---|---|
| **tesseract** (default) | ~0.6 s/page CPU | ~95% word recall, best reading order | fastest; plain text. Needs the `tesseract` CLI + a lang pack (eng). |
| **oar-ocr** (PP-OCRv5 / ONNX) | ~5 s/page CPU · **~1.6 s/page GPU** | ~95% word recall, native detection boxes | GPU-capable; models auto-download to `~/.oar`. |

Char accuracy is a wash between the two; **tesseract wins throughput even vs
oar-ocr on GPU** (an RTX 3050 gives oar-ocr ~3×, not enough to beat tesseract's
CPU baseline). Prefer **tesseract for plain text**; use **oar-ocr when you need
the detection boxes / structured output** for the doc-ray schema.

## GPU (oar-ocr `--device cuda`)

The CUDA execution provider needs a CUDA/cuDNN runtime, which a bare host usually
lacks — so `bin/pdf-ocr --device cuda` on the host **falls back to CPU**. Run it
in a CUDA container (which also needs poppler for rendering):

<!-- readme-example: skip: needs docker and a GPU -->
```sh
docker run --rm --gpus all \
  -v "$PWD":/work \
  -v "$HOME/.oar":/root/.oar \
  -v "$HOME/.cache/ort.pyke.io":"$HOME/.cache/ort.pyke.io":ro \
  -w /work nvidia/cuda:12.6.3-cudnn-runtime-ubuntu24.04 bash -lc '
    apt-get update -qq && apt-get install -y -qq poppler-utils
    export LD_LIBRARY_PATH=/work/tools/pdf-ocr/target/release:$LD_LIBRARY_PATH
    /work/tools/pdf-ocr/target/release/pdf-ocr scan.pdf --engine oar-ocr --device cuda'
```

The `ort.pyke.io` mount matters: ONNX Runtime's provider `.so`s in
`target/release/` are symlinks into that cache; without it the CUDA provider
can't load and silently falls back to CPU.

## Output shape

```json
{
  "source_uri": "...", "engine": "tesseract", "device": "cpu", "dpi": 200,
  "page_count": 2, "char_count": 4808, "text_source": "tesseract",
  "pages": [
    { "page_number": 20, "width_pt": 470.5, "height_pt": 640.4,
      "region_count": 40, "char_count": 1841,
      "text": "6 Introduction Chap. 1\n1. The processing element receives...",
      "regions": [
        { "text": "1. The processing element receives many signals.",
          "confidence": 96.3, "bbox": [85.3, 578.2, 306.4, 587.9] }
      ] }
  ]
}
```

`bbox` is `[x0, y0, x1, y1]` in PDF points, origin bottom-left. `regions` are
line-level for both engines (tesseract word rows are grouped into lines).

## Layout

```text
tools/pdf-ocr/
  Cargo.toml       crate manifest (binary `pdf-ocr`)
  src/main.rs      CLI, pdftoppm rendering, JSON bundle
  src/engine.rs    the two OCR backends behind one interface (tesseract TSV, oar-ocr)
bin/pdf-ocr        launcher (builds target/release/pdf-ocr on first run) + MANPAGE
```

Runtime deps: `pdftoppm` (poppler-utils) always; `tesseract` for the tesseract
engine; a CUDA/cuDNN runtime for oar-ocr on GPU. Models fetch to `~/.oar`.
