//! Geometry backend (pdfium): per-character bounding boxes in page space,
//! grouped into baseline runs — the doc-ray `document_layout_runs` shape.
//!
//! When active, pdfium is the text authority for the bundle: page text,
//! full_text, word spans and runs are all derived from the same character
//! stream, so char offsets are consistent across layers. Coordinates are PDF
//! user space (points, origin bottom-left), matching page MediaBox space.
//!
//! The native library is resolved at runtime: `PDFIUM_LIB_PATH` (file or
//! directory), then `./libpdfium.so`, then next to the executable, then the
//! system loader. Binding failure is a clear error, not a crash.

use std::path::PathBuf;

use pdfium_render::prelude::*;

pub type BBox = [f64; 4]; // x0, y0, x1, y1

#[derive(Debug)]
pub struct RawRun {
    /// Page-local char offsets into this page's text.
    pub char_start: u64,
    pub char_end: u64,
    pub bbox: BBox,
    pub text: String,
    /// Font attributes, constant within a run (runs break on style change).
    pub bold: bool,
    pub italic: bool,
    pub font_size: f64,
    pub font: String,
}

/// Per-character font attributes captured from pdfium; a run is a maximal
/// baseline span sharing bold/italic/size, so run-in bold terms and italic
/// emphasis survive as their own runs instead of dissolving into the line.
#[derive(Clone, Debug, PartialEq)]
struct Style {
    bold: bool,
    italic: bool,
    size: f64,
    font: String,
}

fn weight_num(w: PdfFontWeight) -> u32 {
    use PdfFontWeight::*;
    match w {
        Weight100 => 100,
        Weight200 => 200,
        Weight300 => 300,
        Weight400Normal => 400,
        Weight500 => 500,
        Weight600 => 600,
        Weight700Bold => 700,
        Weight800 => 800,
        Weight900 => 900,
        Custom(n) => n,
    }
}

fn char_style(ch: &PdfPageTextChar) -> Style {
    let font = ch.font_name();
    let nl = font.to_ascii_lowercase();
    let heavy = ch
        .font_weight()
        .map(|w| weight_num(w) >= 600)
        .unwrap_or(false);
    let bold = heavy
        || ch.font_is_bold_reenforced()
        || nl.contains("bold")
        || nl.contains("black")
        || nl.contains("heavy")
        || nl.contains("semibold");
    let italic = ch.font_is_italic() || nl.contains("italic") || nl.contains("oblique");
    Style {
        bold,
        italic,
        size: ch.scaled_font_size().value as f64,
        font,
    }
}

#[derive(Debug)]
pub struct PageGeom {
    pub page_number: u32,
    pub page_width: f64,
    pub page_height: f64,
    pub text: String,
    /// One entry per char of `text`; None when pdfium reports no bounds.
    pub char_boxes: Vec<Option<BBox>>,
    pub runs: Vec<RawRun>,
}

/// pdfium may be bound only once per process; this shared, leaked singleton
/// makes repeat calls (and the test's availability probe) safe. pdfium is
/// NOT thread-safe: callers must not run geometry extraction concurrently.
struct Handle(*const Pdfium);
unsafe impl Send for Handle {}
unsafe impl Sync for Handle {}
static PDFIUM: std::sync::OnceLock<Result<Handle, String>> = std::sync::OnceLock::new();

pub fn shared() -> Result<&'static Pdfium, String> {
    let slot =
        PDFIUM.get_or_init(|| bind_once().map(|p| Handle(Box::leak(Box::new(p)) as *const Pdfium)));
    match slot {
        Ok(h) => Ok(unsafe { &*h.0 }),
        Err(e) => Err(e.clone()),
    }
}

fn bind_once() -> Result<Pdfium, String> {
    let mut tried: Vec<String> = Vec::new();
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(p) = std::env::var("PDFIUM_LIB_PATH") {
        let p = PathBuf::from(p);
        candidates.push(if p.is_dir() {
            p.join(Pdfium::pdfium_platform_library_name())
        } else {
            p
        });
    }
    candidates.push(PathBuf::from("./libpdfium.so"));
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            candidates.push(dir.join("libpdfium.so"));
        }
    }
    for c in candidates {
        if c.exists() {
            match Pdfium::bind_to_library(&c) {
                Ok(b) => return Ok(Pdfium::new(b)),
                Err(e) => tried.push(format!("{}: {e}", c.display())),
            }
        } else {
            tried.push(format!("{}: not found", c.display()));
        }
    }
    match Pdfium::bind_to_system_library() {
        Ok(b) => Ok(Pdfium::new(b)),
        Err(e) => Err(format!(
            "could not bind pdfium (set PDFIUM_LIB_PATH). Tried: {}; system: {e}",
            tried.join("; ")
        )),
    }
}

fn rect_to_bbox(r: &PdfRect) -> BBox {
    [
        r.left().value as f64,
        r.bottom().value as f64,
        r.right().value as f64,
        r.top().value as f64,
    ]
}

fn union(a: BBox, b: BBox) -> BBox {
    [
        a[0].min(b[0]),
        a[1].min(b[1]),
        a[2].max(b[2]),
        a[3].max(b[3]),
    ]
}

/// One accumulating run: its start index, union bbox, and captured style.
struct Cur {
    start: usize,
    bbox: BBox,
    style: Style,
}

fn push_run(runs: &mut Vec<RawRun>, cur: Option<Cur>, end: usize, chars: &[char]) {
    if let Some(c) = cur {
        let run_text: String = chars[c.start..end].iter().collect();
        if !run_text.trim().is_empty() {
            runs.push(RawRun {
                char_start: c.start as u64,
                char_end: end as u64,
                bbox: c.bbox,
                text: run_text,
                bold: c.style.bold,
                italic: c.style.italic,
                font_size: c.style.size,
                font: c.style.font,
            });
        }
    }
}

/// Group a page's char stream into style runs: break on newlines, on vertical
/// baseline shifts greater than 40% of the char height, and on a font-style
/// change (bold/italic toggle or a size jump) so styled spans stay intact.
fn group_runs(text: &str, boxes: &[Option<BBox>], styles: &[Style]) -> Vec<RawRun> {
    let chars: Vec<char> = text.chars().collect();
    let mut runs = Vec::new();
    let mut cur: Option<Cur> = None;
    let mut last_bottom: Option<f64> = None;

    for (i, &c) in chars.iter().enumerate() {
        if c == '\n' || c == '\r' {
            push_run(&mut runs, cur.take(), i, &chars);
            last_bottom = None;
            continue;
        }
        let b = boxes[i];
        let st = &styles[i];

        let mut brk = false;
        if let Some(ref cc) = cur {
            // Style break only on visible chars, so spaces don't split a run.
            if !c.is_whitespace()
                && (cc.style.bold != st.bold
                    || cc.style.italic != st.italic
                    || (cc.style.size - st.size).abs() > 1.5)
            {
                brk = true;
            }
        }
        if let (Some(bx), Some(lb)) = (b, last_bottom) {
            let height = (bx[3] - bx[1]).abs().max(1.0);
            if (bx[1] - lb).abs() > 0.4 * height {
                brk = true;
            }
        }
        if brk {
            push_run(&mut runs, cur.take(), i, &chars);
        }

        if let Some(bx) = b {
            last_bottom = Some(bx[1]);
            match &mut cur {
                Some(cc) => cc.bbox = union(cc.bbox, bx),
                None => {
                    cur = Some(Cur {
                        start: i,
                        bbox: bx,
                        style: st.clone(),
                    })
                }
            }
        } else if cur.is_none() {
            // boundless char (often spaces) before any box: skip as run lead
            continue;
        }
        // boundless char inside a run stays in the text slice, no bbox change
    }
    push_run(&mut runs, cur.take(), chars.len(), &chars);
    runs
}

/// Extract geometry for every page of the document at `bytes`.
pub fn extract(pdfium: &Pdfium, bytes: &[u8]) -> Result<Vec<PageGeom>, String> {
    let doc = pdfium
        .load_pdf_from_byte_slice(bytes, None)
        .map_err(|e| format!("pdfium load: {e}"))?;
    let mut out = Vec::new();
    for (i, page) in doc.pages().iter().enumerate() {
        let page_number = (i + 1) as u32;
        let page_width = page.width().value as f64;
        let page_height = page.height().value as f64;
        let tp = page
            .text()
            .map_err(|e| format!("pdfium text page {page_number}: {e}"))?;
        let mut text = String::new();
        let mut boxes: Vec<Option<BBox>> = Vec::new();
        let mut styles: Vec<Style> = Vec::new();
        for ch in tp.chars().iter() {
            text.push(ch.unicode_char().unwrap_or('\u{FFFD}'));
            boxes.push(ch.loose_bounds().ok().map(|r| rect_to_bbox(&r)));
            styles.push(char_style(&ch));
        }
        let runs = group_runs(&text, &boxes, &styles);
        out.push(PageGeom {
            page_number,
            page_width,
            page_height,
            text,
            char_boxes: boxes,
            runs,
        });
    }
    Ok(out)
}

/// Heuristic title candidate from page-1 geometry.
///
/// Anchors are strongly-horizontal runs (w > 2h, >=3 chars) in the upper
/// half — this excludes fragments of rotated margin stamps, whose boxes are
/// tall and narrow. The tallest anchors define baseline band(s); the title
/// is every horizontal run sharing those bands, in reading order. Bands
/// below the first are joined only when close enough to be a wrapped line.
pub fn title_candidate(page: &PageGeom) -> Option<String> {
    let half = page.page_height * 0.5;
    let hor = |r: &RawRun| (r.bbox[2] - r.bbox[0]) > (r.bbox[3] - r.bbox[1]);
    let anchors: Vec<&RawRun> = page
        .runs
        .iter()
        .filter(|r| {
            let w = r.bbox[2] - r.bbox[0];
            let h = r.bbox[3] - r.bbox[1];
            h > 0.0 && w > 2.0 * h && r.bbox[1] >= half && r.text.trim().len() >= 3
        })
        .collect();
    let max_h = anchors
        .iter()
        .map(|r| r.bbox[3] - r.bbox[1])
        .fold(0.0_f64, f64::max);
    if max_h < 6.0 {
        return None;
    }
    // Baseline y0 of every tall anchor, clustered into bands.
    let mut ys: Vec<f64> = anchors
        .iter()
        .filter(|r| (r.bbox[3] - r.bbox[1]) >= 0.85 * max_h)
        .map(|r| r.bbox[1])
        .collect();
    ys.sort_by(|a, b| b.partial_cmp(a).unwrap());
    let mut bands: Vec<f64> = Vec::new();
    for y in ys {
        if bands.iter().all(|b| (b - y).abs() > 3.0) {
            bands.push(y);
        }
    }
    // Keep the top band plus wrapped-title continuation bands.
    let mut kept: Vec<f64> = Vec::new();
    for b in bands {
        match kept.last() {
            None => kept.push(b),
            Some(prev) if (prev - b) <= 1.8 * max_h && kept.len() < 3 => kept.push(b),
            _ => break,
        }
    }
    // Band members: horizontal runs, plus short words ("of", "a") whose
    // x-height-only boxes fail the aspect test; height guards keep out
    // superscripts and rotated-stamp fragments.
    let member = |r: &RawRun| {
        let w = r.bbox[2] - r.bbox[0];
        let h = r.bbox[3] - r.bbox[1];
        if h < 0.3 * max_h || h > 1.3 * max_h {
            return false;
        }
        hor(r) || (r.text.trim().len() <= 3 && w <= 3.0 * max_h)
    };
    let mut words: Vec<(&RawRun, usize)> = Vec::new();
    for (bi, band_y) in kept.iter().enumerate() {
        for r in page.runs.iter().filter(|r| member(r)) {
            if (r.bbox[1] - band_y).abs() <= 0.35 * max_h {
                words.push((r, bi));
            }
        }
    }
    words.sort_by(|a, b| {
        a.1.cmp(&b.1)
            .then(a.0.bbox[0].partial_cmp(&b.0.bbox[0]).unwrap())
    });
    let joined = words
        .iter()
        .map(|(r, _)| r.text.trim())
        .collect::<Vec<_>>()
        .join(" ");
    let cleaned = joined.split_whitespace().collect::<Vec<_>>().join(" ");
    (cleaned.split_whitespace().count() >= 2).then_some(cleaned)
}
