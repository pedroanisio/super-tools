//! pdf-ocr — OCR scanned PDF pages into text + boxes.
//!
//! The scanned-page counterpart to pdf-extract: render each page (pdftoppm),
//! OCR it with the chosen engine, and emit a JSON bundle of per-page text and
//! line boxes (PDF points). Route here when pdf-extract's `scan_score` is high.

mod engine;
use engine::{Device, Engine};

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

#[derive(Debug)]
struct UsageError(String);

impl std::fmt::Display for UsageError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}
impl std::error::Error for UsageError {}

fn usage_error(message: impl Into<String>) -> anyhow::Error {
    UsageError(message.into()).into()
}

fn option_value(args: &mut impl Iterator<Item = String>, flag: &str) -> Result<String> {
    args.next()
        .ok_or_else(|| usage_error(format!("{flag} needs a value")))
}

fn main() -> ExitCode {
    match run() {
        Ok(code) => code,
        Err(e) if e.is::<UsageError>() => {
            eprintln!("pdf-ocr: {e}\n\n{USAGE}");
            ExitCode::from(2)
        }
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
    let mut parsed_device = Device::Cpu;
    let mut dpi: u32 = 200;
    let mut lang = "eng".to_string();
    let mut min_conf: f64 = 50.0;
    let (mut first, mut last): (Option<u32>, Option<u32>) = (None, None);

    while let Some(a) = args.next() {
        match a.as_str() {
            "--engine" => {
                engine_name = option_value(&mut args, "--engine")?;
                if !matches!(engine_name.as_str(), "tesseract" | "oar-ocr" | "oar") {
                    return Err(usage_error(format!(
                        "unknown --engine '{engine_name}' (choose tesseract or oar-ocr)"
                    )));
                }
            }
            "--device" => {
                device = option_value(&mut args, "--device")?;
                parsed_device = device.parse().map_err(usage_error)?;
            }
            "--dpi" => {
                let value = option_value(&mut args, "--dpi")?;
                dpi = value
                    .parse::<u32>()
                    .ok()
                    .filter(|n| *n > 0)
                    .ok_or_else(|| {
                        usage_error(format!("--dpi must be a positive integer (got: {value})"))
                    })?;
            }
            "--lang" => lang = option_value(&mut args, "--lang")?,
            "--min-confidence" => {
                let value = option_value(&mut args, "--min-confidence")?;
                min_conf = value
                    .parse::<f64>()
                    .ok()
                    .filter(|n| n.is_finite() && (0.0..=100.0).contains(n))
                    .ok_or_else(|| {
                        usage_error(format!(
                            "--min-confidence must be a number from 0 to 100 (got: {value})"
                        ))
                    })?;
            }
            "--pages" => {
                (first, last) = parse_pages(&option_value(&mut args, "--pages")?)
                    .map_err(|e| usage_error(e.to_string()))?;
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
            Engine::oar(parsed_device)?
        }
        _ => unreachable!("engine validated during argument parsing"),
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
    let malformed = || anyhow::anyhow!("--pages must be N, A-B, A- or -B (got: {s})");
    let bound = |part: &str| -> Result<Option<u32>> {
        if part.is_empty() {
            Ok(None)
        } else {
            part.parse().map(Some).map_err(|_| malformed())
        }
    };
    let (first, last) = if let Some((a, b)) = s.split_once('-') {
        (bound(a)?, bound(b)?)
    } else {
        let n: u32 = s.parse().map_err(|_| malformed())?;
        (Some(n), Some(n))
    };
    if first == Some(0) || last == Some(0) {
        bail!("--pages: page numbers start at 1 (got: {s})");
    }
    if let (Some(start), Some(end)) = (first, last) {
        if start > end {
            bail!("--pages: start {start} is after end {end}");
        }
    }
    Ok((first, last))
}

/// pdftoppm names files `pg-<NNN>.png`; recover the page number from the stem.
fn page_num_of(p: &Path) -> Option<u32> {
    p.file_stem()?.to_str()?.rsplit('-').next()?.parse().ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_parse_pages_supported_ranges() {
        for (s, expected) in [
            ("5-9", (Some(5), Some(9))),
            ("5-", (Some(5), None)),
            ("-9", (None, Some(9))),
            ("5", (Some(5), Some(5))),
            ("-", (None, None)),
        ] {
            assert_eq!(parse_pages(s).unwrap(), expected, "{s}");
        }
    }

    #[test]
    fn test_parse_pages_invalid_numbers() {
        for (s, message) in [
            ("x", "--pages must be N, A-B, A- or -B (got: x)"),
            ("x-2", "--pages must be N, A-B, A- or -B (got: x-2)"),
            ("2-x", "--pages must be N, A-B, A- or -B (got: 2-x)"),
            ("1-2-3", "--pages must be N, A-B, A- or -B (got: 1-2-3)"),
            (
                "4294967296",
                "--pages must be N, A-B, A- or -B (got: 4294967296)",
            ),
        ] {
            assert_eq!(parse_pages(s).unwrap_err().to_string(), message);
        }
    }

    #[test]
    fn test_page_number_and_rounding() {
        assert_eq!(page_num_of(Path::new("some-dir/pg-009.png")), Some(9));
        assert_eq!(page_num_of(Path::new("pg-no.png")), None);
        assert_eq!(page_num_of(Path::new("/")), None);
        assert_eq!(round1(72.36), 72.4);
        assert_eq!(round1(-1.26), -1.3);
    }
}
