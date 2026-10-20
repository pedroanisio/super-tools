//! pdf-ocr — OCR scanned PDF pages into text + boxes.
//!
//! The scanned-page counterpart to pdf-extract: render each page (pdftoppm),
//! OCR it with the chosen engine, and emit a JSON bundle of per-page text and
//! line boxes (PDF points). Route here when pdf-extract's `scan_score` is high.

mod engine;
use engine::Engine;

use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode};

use anyhow::{bail, Context, Result};
use serde::Serialize;

const USAGE: &str = "\
pdf-ocr — OCR scanned PDF pages into text + boxes

USAGE:
    pdf-ocr <file.pdf> [--engine tesseract|oar-ocr] [--device cpu|cuda]
            [--dpi N] [--pages A-B] [--lang L] [--min-confidence P]

OPTIONS:
    --engine E          tesseract (default, fast, CPU) | oar-ocr (PP-OCRv5, boxes, GPU-capable)
    --device D          cpu (default) | cuda | cuda:N   (oar-ocr only; CUDA needs a CUDA runtime)
    --dpi N             render resolution (default 200)
    --pages A-B         page range (e.g. 5-9, 5-, -9, or a single page); default all
    --lang L            tesseract language (default eng)
    --min-confidence P  drop regions below P% confidence (default 50)

Data (a JSON bundle: per-page text + line boxes) -> stdout; diagnostics -> stderr.
Exit: 0 ok, 1 runtime error, 2 bad usage.
";

#[derive(Serialize)]
struct Bundle {
    source_uri: String,
    engine: &'static str,
    device: String,
    dpi: u32,
    page_count: usize,
    char_count: usize,
    text_source: &'static str,
    pages: Vec<Page>,
}

#[derive(Serialize)]
struct Page {
    page_number: u32,
    width_pt: f64,
    height_pt: f64,
    region_count: usize,
    char_count: usize,
    text: String,
    regions: Vec<RegionOut>,
}

#[derive(Serialize)]
struct RegionOut {
    text: String,
    confidence: f64,
    bbox: [f64; 4], // x0, y0, x1, y1 — PDF points, origin bottom-left
}

fn main() -> ExitCode {
    match run() {
        Ok(code) => code,
        Err(e) => {
            eprintln!("pdf-ocr: error: {e:#}");
            ExitCode::from(1)
        }
    }
}

fn run() -> Result<ExitCode> {
    let mut args = std::env::args().skip(1);
    let mut pdf: Option<String> = None;
    let mut engine_name = "tesseract".to_string();
    let mut device = "cpu".to_string();
    let mut dpi: u32 = 200;
    let mut lang = "eng".to_string();
    let mut min_conf: f64 = 50.0;
    let (mut first, mut last): (Option<u32>, Option<u32>) = (None, None);

    while let Some(a) = args.next() {
        match a.as_str() {
            "--engine" => engine_name = args.next().context("--engine needs a value")?,
            "--device" => device = args.next().context("--device needs a value")?,
            "--dpi" => {
                dpi = args
                    .next()
                    .context("--dpi")?
                    .parse()
                    .context("--dpi must be a number")?
            }
            "--lang" => lang = args.next().context("--lang needs a value")?,
            "--min-confidence" => {
                min_conf = args
                    .next()
                    .context("--min-confidence")?
                    .parse()
                    .context("--min-confidence must be a number")?
            }
            "--pages" => {
                (first, last) = parse_pages(&args.next().context("--pages needs a range")?)?
            }
            "-h" | "--help" => {
                print!("{USAGE}");
                return Ok(ExitCode::SUCCESS);
            }
            other if pdf.is_none() && !other.starts_with('-') => pdf = Some(other.to_string()),
            other => {
                eprintln!("pdf-ocr: unexpected argument: {other}\n\n{USAGE}");
                return Ok(ExitCode::from(2));
            }
        }
    }

    let Some(pdf) = pdf else {
        eprintln!("pdf-ocr: missing <file.pdf>\n\n{USAGE}");
        return Ok(ExitCode::from(2));
    };
    let pdf = PathBuf::from(pdf);

    // Rendered PNGs are throwaway scratch — var/tmp/pdf-ocr/<run-id>/ (git-ignored).
    let var = std::env::var("ST_VAR").unwrap_or_else(|_| "var".into());
    let run_id = std::env::var("ST_RUN_ID").unwrap_or_else(|_| "run".into());
    let render_dir = PathBuf::from(&var)
        .join("tmp")
        .join("pdf-ocr")
        .join(&run_id);

    eprintln!("pdf-ocr: rendering pages @{dpi}dpi via pdftoppm …");
    let pngs = render_pages(&pdf, &render_dir, dpi, first, last)?;
    if pngs.is_empty() {
        bail!("no pages rendered from {}", pdf.display());
    }

    let engine = match engine_name.as_str() {
        "tesseract" => Engine::tesseract(&lang),
        "oar-ocr" | "oar" => {
            eprintln!(
                "pdf-ocr: building oar-ocr (device={device}; models auto-download on first run) …"
            );
            Engine::oar(&device)?
        }
        other => bail!("unknown --engine '{other}' (choose tesseract or oar-ocr)"),
    };
    eprintln!("pdf-ocr: engine={} · {} page(s)", engine.name(), pngs.len());

    let scale = dpi as f64 / 72.0;
    let mut pages = Vec::new();
    let mut total_chars = 0usize;
    for png in &pngs {
        let page_number = page_num_of(png).unwrap_or(pages.len() as u32 + 1);
        let (w_px, h_px) =
            image::image_dimensions(png).with_context(|| format!("reading {}", png.display()))?;
        let regions = engine.ocr_page(png, h_px as f64, scale, min_conf)?;
        let text = regions
            .iter()
            .map(|r| r.text.as_str())
            .collect::<Vec<_>>()
            .join("\n");
        let char_count = text.chars().count();
        total_chars += char_count;
        eprintln!(
            "  page {page_number}: {} line(s), {char_count} chars",
            regions.len()
        );
        pages.push(Page {
            page_number,
            width_pt: round1(w_px as f64 / scale),
            height_pt: round1(h_px as f64 / scale),
            region_count: regions.len(),
            char_count,
            text,
            regions: regions
                .into_iter()
                .map(|r| RegionOut {
                    text: r.text,
                    confidence: round1(r.confidence),
                    bbox: r.bbox.map(round1),
                })
                .collect(),
        });
    }

    let bundle = Bundle {
        source_uri: pdf.to_string_lossy().into_owned(),
        engine: engine.name(),
        device,
        dpi,
        page_count: pages.len(),
        char_count: total_chars,
        text_source: engine.name(),
        pages,
    };
    println!("{}", serde_json::to_string_pretty(&bundle)?);
    Ok(ExitCode::SUCCESS)
}

fn round1(v: f64) -> f64 {
    (v * 10.0).round() / 10.0
}

/// Render pages to PNG with pdftoppm; return the page images sorted by number.
fn render_pages(
    pdf: &Path,
    out: &Path,
    dpi: u32,
    first: Option<u32>,
    last: Option<u32>,
) -> Result<Vec<PathBuf>> {
    std::fs::create_dir_all(out).with_context(|| format!("creating {}", out.display()))?;
    let mut cmd = Command::new("pdftoppm");
    cmd.arg("-r").arg(dpi.to_string()).arg("-png");
    if let Some(f) = first {
        cmd.arg("-f").arg(f.to_string());
    }
    if let Some(l) = last {
        cmd.arg("-l").arg(l.to_string());
    }
    cmd.arg(pdf).arg(out.join("pg"));
    let status = cmd
        .status()
        .context("running `pdftoppm` (install poppler-utils)")?;
    if !status.success() {
        bail!("pdftoppm failed to render {}", pdf.display());
    }
    let mut pngs: Vec<PathBuf> = std::fs::read_dir(out)?
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.extension().and_then(|e| e.to_str()) == Some("png"))
        .collect();
    pngs.sort();
    Ok(pngs)
}

/// "5-9" | "5-" | "-9" | "5" -> (first, last) inclusive, either bound optional.
fn parse_pages(s: &str) -> Result<(Option<u32>, Option<u32>)> {
    if let Some((a, b)) = s.split_once('-') {
        let f = if a.is_empty() {
            None
        } else {
            Some(a.parse().context("--pages start")?)
        };
        let l = if b.is_empty() {
            None
        } else {
            Some(b.parse().context("--pages end")?)
        };
        Ok((f, l))
    } else {
        let n: u32 = s.parse().context("--pages must be a number or A-B range")?;
        Ok((Some(n), Some(n)))
    }
}

/// pdftoppm names files `pg-<NNN>.png`; recover the page number from the stem.
fn page_num_of(p: &Path) -> Option<u32> {
    p.file_stem()?.to_str()?.rsplit('-').next()?.parse().ok()
}
