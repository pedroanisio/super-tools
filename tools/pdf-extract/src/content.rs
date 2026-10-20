//! Complete-content extraction: the `acquired → extracted` stages of the
//! doc-ray `provenance_kind` pipeline. Field names mirror the doc-ray tables
//! `documents`, `document_content`, `document_pages`, `document_image`;
//! segmentation, chunking and NLP layers stay downstream by design.
//!
//! Guarantees mirror the metadata layer: nothing invented, everything read
//! from the file; text is a faithful flat extraction (reading order as the
//! content stream provides it — no OCR, no layout reconstruction).

use lopdf::{Dictionary, Document, Object};
use serde::Serialize;
use sha2::{Digest, Sha256};
use unicode_segmentation::UnicodeSegmentation;

pub const DETECTOR: &str = "pdf-extract";

/// Mirrors the crate-supplied subset of doc-ray `documents` columns.
#[derive(Debug, Serialize)]
pub struct DocumentCore {
    pub source_uri: String,
    pub mime_type: &'static str, // "application/pdf"
    pub byte_size: u64,
    pub content_sha256: String,
    pub page_count: u32,
    pub char_count: u64,
    /// How much of the document reads as a scan rather than born-digital text,
    /// in `[0.0, 1.0]`: the fraction of pages carrying *no* text-showing
    /// operator (`1 - pages_with_text / page_count`; 0.0 when there are no
    /// pages). 1.0 is a pure scan (every page an image); 0.0 is fully
    /// born-digital; a book with a text table-of-contents but scanned body
    /// pages lands near 1.0. This is the structural routing signal — a document
    /// scoring high needs OCR — and is deliberately continuous: a hard boolean
    /// misses partial scans. It is distinct from [`TextQuality::plausible`],
    /// which judges whether the text that *is* present is mojibake and is not a
    /// reliable scan tell (form-feed page joins alone can read as "plausible").
    /// Route on a threshold, e.g. `scan_score >= 0.9`.
    pub scan_score: f64,
    pub text_sha256: String,
    pub text_quality: TextQuality,
}

/// Cheap, language-tolerant plausibility signal for the extracted text.
/// Some PDFs (notably CID subset fonts whose ToUnicode CMaps lopdf does not
/// apply) extract as shifted mojibake; the tell is the collapse of word
/// structure. `plausible` is None when the sample is too small to judge
/// (< 500 chars). Thresholds calibrated on real corpora: readable text sits
/// at space_ratio 0.14–0.23 / mean_token_len 5–6; broken extraction at
/// 0.04 / 30+.
#[derive(Debug, Serialize)]
pub struct TextQuality {
    pub space_ratio: f64,
    pub mean_token_len: f64,
    pub plausible: Option<bool>,
}

impl TextQuality {
    fn measure(text: &str) -> Self {
        let total = text.chars().count();
        let spaces = text.chars().filter(|c| c.is_whitespace()).count();
        let space_ratio = if total > 0 {
            spaces as f64 / total as f64
        } else {
            0.0
        };
        let (tok_n, tok_chars) = text.split_whitespace().fold((0u64, 0u64), |(n, ch), t| {
            (n + 1, ch + t.chars().count() as u64)
        });
        let mean_token_len = if tok_n > 0 {
            tok_chars as f64 / tok_n as f64
        } else {
            0.0
        };
        let plausible = (total >= 500).then_some(space_ratio >= 0.05 && mean_token_len <= 20.0);
        Self {
            space_ratio,
            mean_token_len,
            plausible,
        }
    }
}

/// One row of `document_pages`, plus the extracted text and its char span
/// within `full_text` (pages are joined with a single `\u{000C}` form feed).
#[derive(Debug, Serialize)]
pub struct PageContent {
    pub page_number: u32,
    pub page_width: f64,
    pub page_height: f64,
    pub has_text: bool,
    pub text_run_count: u32,
    pub text: String,
    pub char_start: u64,
    pub char_end: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bbox_available: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub slice_path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pdf_byte_size: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pdf_sha256: Option<String>,
}

/// One row of `document_image` as far as the extractor can populate it
/// (`object_key` is assigned by the storage layer downstream; bbox needs
/// layout interpretation and is intentionally left out).
#[derive(Debug, Serialize)]
pub struct ImageInfo {
    pub page_number: u32,
    pub source: &'static str, // "embedded-raster"
    pub xref: u32,
    pub name: String,
    pub width_px: i64,
    pub height_px: i64,
    pub sha256: String,
    pub byte_len: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub filter: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub color_space: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bits_per_component: Option<i64>,
    pub detector: &'static str,
    pub detector_version: &'static str,
}

/// One row of the doc-ray `spans` table, word granularity: doc-level char
/// offsets into `full_text` (bbox intentionally absent — it is nullable in
/// the DDL and belongs to the layout stage). Invariant, enforced by tests:
/// `full_text[char_start..char_end] == text` (char indices, not bytes).
#[derive(Debug, Serialize)]
pub struct WordSpan {
    pub text: String,
    pub char_start: u64,
    pub char_end: u64,
    pub page_number: u32,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bbox_x0: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bbox_y0: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bbox_x1: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bbox_y1: Option<f64>,
}

/// One row of doc-ray `document_layout_runs`: doc-level char offsets plus a
/// page-space bbox (PDF user space, origin bottom-left).
#[derive(Debug, Serialize)]
pub struct LayoutRun {
    pub ordinal: u32,
    pub page_number: u32,
    pub page_width: f64,
    pub page_height: f64,
    pub char_start: u64,
    pub char_end: u64,
    pub bbox_x0: f64,
    pub bbox_y0: f64,
    pub bbox_x1: f64,
    pub bbox_y1: f64,
    pub text: String,
    pub bold: bool,
    pub italic: bool,
    pub font_size: f64,
    pub font: String,
}

/// UAX#29 word segmentation of one page's text; `base` is the page's
/// doc-level char_start. unicode_word_indices yields byte offsets, so a
/// monotonic byte->char walker converts them in O(n).
pub fn word_spans_for_page(text: &str, base: u64, page_number: u32, out: &mut Vec<WordSpan>) {
    word_spans_for_page_boxed(text, base, page_number, None, out)
}

/// As `word_spans_for_page`, additionally unioning per-char boxes (page-local
/// index space) into a word bbox when a geometry layer is present.
pub fn word_spans_for_page_boxed(
    text: &str,
    base: u64,
    page_number: u32,
    char_boxes: Option<&[Option<[f64; 4]>]>,
    out: &mut Vec<WordSpan>,
) {
    let mut chars = text.char_indices();
    let mut byte_idx: usize = 0;
    let mut char_idx: u64 = 0;
    for (byte_off, word) in text.unicode_word_indices() {
        while byte_idx < byte_off {
            let (_, c) = chars.next().expect("byte offset within text");
            byte_idx += c.len_utf8();
            char_idx += 1;
        }
        let n = word.chars().count() as u64;
        let bbox = char_boxes.and_then(|boxes| {
            let s = char_idx as usize;
            let e = (char_idx + n) as usize;
            boxes
                .get(s..e.min(boxes.len()))?
                .iter()
                .flatten()
                .copied()
                .reduce(|a, b| {
                    [
                        a[0].min(b[0]),
                        a[1].min(b[1]),
                        a[2].max(b[2]),
                        a[3].max(b[3]),
                    ]
                })
        });
        out.push(WordSpan {
            text: word.to_string(),
            char_start: base + char_idx,
            char_end: base + char_idx + n,
            page_number,
            bbox_x0: bbox.map(|b| b[0]),
            bbox_y0: bbox.map(|b| b[1]),
            bbox_x1: bbox.map(|b| b[2]),
            bbox_y1: bbox.map(|b| b[3]),
        });
    }
}

#[derive(Debug, Serialize)]
pub struct ContentExtraction {
    pub full_text: String,
    pub pages: Vec<PageContent>,
    pub images: Vec<ImageInfo>,
}

fn sha_hex(bytes: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(bytes);
    h.finalize().iter().map(|b| format!("{b:02x}")).collect()
}

/// Walk the page → Parent chain for inheritable attributes
/// (MediaBox, Resources).
fn inherited<'a>(doc: &'a Document, page: &'a Dictionary, key: &[u8]) -> Option<&'a Object> {
    let mut dict = page;
    for _ in 0..32 {
        if let Ok(v) = dict.get(key) {
            return Some(v);
        }
        let parent = dict.get(b"Parent").ok()?;
        dict = match parent {
            Object::Reference(id) => doc.get_object(*id).ok()?.as_dict().ok()?,
            Object::Dictionary(d) => d,
            _ => return None,
        };
    }
    None
}

fn as_f64(o: &Object) -> Option<f64> {
    match o {
        Object::Integer(i) => Some(*i as f64),
        Object::Real(r) => Some(*r as f64),
        Object::Reference(_) => None,
        _ => None,
    }
}

fn media_box(doc: &Document, page: &Dictionary) -> (f64, f64) {
    let fallback = (612.0, 792.0); // US Letter; a MediaBox is formally
                                   // required, so this only covers damage.
    let Some(obj) = inherited(doc, page, b"MediaBox") else {
        return fallback;
    };
    let arr = match obj {
        Object::Array(a) => a,
        Object::Reference(id) => match doc.get_object(*id).ok().and_then(|o| o.as_array().ok()) {
            Some(a) => a,
            None => return fallback,
        },
        _ => return fallback,
    };
    if arr.len() != 4 {
        return fallback;
    }
    let v: Vec<f64> = arr.iter().filter_map(as_f64).collect();
    if v.len() != 4 {
        return fallback;
    }
    let (w, h) = ((v[2] - v[0]).abs(), (v[3] - v[1]).abs());
    if w > 0.0 && h > 0.0 {
        (w, h)
    } else {
        fallback
    }
}

/// Count text-showing operators (Tj, TJ, ', ") in the page content streams —
/// the doc-ray `text_run_count`.
fn text_run_count(doc: &Document, page_id: lopdf::ObjectId) -> u32 {
    let bytes = doc.get_page_content(page_id);
    if bytes.is_empty() {
        return 0;
    }
    let Ok(content) = lopdf::content::Content::decode(&bytes) else {
        return 0;
    };
    content
        .operations
        .iter()
        .filter(|op| matches!(op.operator.as_str(), "Tj" | "TJ" | "'" | "\""))
        .count() as u32
}

fn name_or_first(doc: &Document, obj: &Object) -> Option<String> {
    let resolved = match obj {
        Object::Reference(id) => doc.get_object(*id).ok()?,
        o => o,
    };
    match resolved {
        Object::Name(n) => Some(String::from_utf8_lossy(n).into_owned()),
        Object::Array(a) => a.first().and_then(|o| name_or_first(doc, o)),
        _ => None,
    }
}

fn images_on_page(doc: &Document, page: &Dictionary, page_number: u32, out: &mut Vec<ImageInfo>) {
    let Some(res_obj) = inherited(doc, page, b"Resources") else {
        return;
    };
    let resources = match res_obj {
        Object::Reference(id) => match doc.get_object(*id).ok().and_then(|o| o.as_dict().ok()) {
            Some(d) => d,
            None => return,
        },
        Object::Dictionary(d) => d,
        _ => return,
    };
    let Ok(xobj_obj) = resources.get(b"XObject") else {
        return;
    };
    let xobjects = match xobj_obj {
        Object::Reference(id) => match doc.get_object(*id).ok().and_then(|o| o.as_dict().ok()) {
            Some(d) => d,
            None => return,
        },
        Object::Dictionary(d) => d,
        _ => return,
    };
    for (name, entry) in xobjects.iter() {
        let Object::Reference(id) = entry else {
            continue;
        };
        let Ok(stream) = doc.get_object(*id).and_then(|o| o.as_stream()) else {
            continue;
        };
        let d = &stream.dict;
        let is_image = matches!(d.get(b"Subtype"), Ok(Object::Name(n)) if n.as_slice() == b"Image");
        if !is_image {
            continue;
        }
        let (Ok(w), Ok(h)) = (
            d.get(b"Width").and_then(|o| o.as_i64()),
            d.get(b"Height").and_then(|o| o.as_i64()),
        ) else {
            continue;
        };
        if w <= 0 || h <= 0 {
            continue;
        }
        out.push(ImageInfo {
            page_number,
            source: "embedded-raster",
            xref: id.0,
            name: String::from_utf8_lossy(name.as_ref()).into_owned(),
            width_px: w,
            height_px: h,
            sha256: sha_hex(&stream.content),
            byte_len: stream.content.len() as u64,
            filter: d.get(b"Filter").ok().and_then(|o| name_or_first(doc, o)),
            color_space: d
                .get(b"ColorSpace")
                .ok()
                .and_then(|o| name_or_first(doc, o)),
            bits_per_component: d
                .get(b"BitsPerComponent")
                .ok()
                .and_then(|o| o.as_i64().ok()),
            detector: DETECTOR,
            detector_version: env!("CARGO_PKG_VERSION"),
        });
    }
}

/// Recompute the derived text layer (full_text with form-feed joins, page
/// char offsets, char_count, text sha, quality) from `pages[].text`. Used at
/// initial extraction and again after a text-authority swap (geometry mode).
pub struct TextLayer {
    pub full_text: String,
    pub char_count: u64,
    pub text_sha256: String,
    pub text_quality: TextQuality,
}

pub fn relayer(pages: &mut [PageContent]) -> TextLayer {
    let mut full_text = String::new();
    let mut cursor: u64 = 0;
    let n = pages.len();
    for (i, p) in pages.iter_mut().enumerate() {
        p.char_start = cursor;
        let chars = p.text.chars().count() as u64;
        p.char_end = cursor + chars;
        cursor = p.char_end;
        full_text.push_str(&p.text);
        if i + 1 != n {
            full_text.push('\u{000C}');
            cursor += 1;
        }
    }
    TextLayer {
        char_count: full_text.chars().count() as u64,
        text_sha256: sha_hex(full_text.as_bytes()),
        text_quality: TextQuality::measure(&full_text),
        full_text,
    }
}

/// Extract the complete content of the document. `file_bytes` are the exact
/// on-disk bytes (hashed as `content_sha256`, the doc-ray identity of the
/// pristine artifact).
/// `extract_page_text=false` skips lopdf's per-page text extraction (the
/// dominant cost on some producers, e.g. mPDF at ~650ms/page) — used when a
/// geometry backend will supply the text layer anyway. Run counts and page
/// geometry still come from the cheap decode pass.
pub fn extract_content(
    doc: &Document,
    source_uri: &str,
    file_bytes: &[u8],
    extract_page_text: bool,
) -> (DocumentCore, ContentExtraction) {
    let page_map = doc.get_pages();
    let mut pages: Vec<PageContent> = Vec::with_capacity(page_map.len());
    let mut images: Vec<ImageInfo> = Vec::new();
    let mut full_text = String::new();
    let mut char_cursor: u64 = 0;

    for (page_number, page_id) in &page_map {
        let page_dict = doc.get_object(*page_id).ok().and_then(|o| o.as_dict().ok());

        let (page_width, page_height) = page_dict
            .map(|d| media_box(doc, d))
            .unwrap_or((612.0, 792.0));

        let runs = text_run_count(doc, *page_id);
        let text = if runs > 0 && extract_page_text {
            doc.extract_text(&[*page_number]).unwrap_or_default()
        } else {
            String::new()
        };
        // Honor the doc-ray CHECK pair: has_text ⇔ text_run_count > 0.
        let has_text = runs > 0;

        if let Some(d) = page_dict {
            images_on_page(doc, d, *page_number, &mut images);
        }

        let char_start = char_cursor;
        let n_chars = text.chars().count() as u64;
        let char_end = char_start + n_chars;
        char_cursor = char_end;
        if *page_number as usize != page_map.len() {
            full_text.push_str(&text);
            full_text.push('\u{000C}');
            char_cursor += 1;
        } else {
            full_text.push_str(&text);
        }

        pages.push(PageContent {
            page_number: *page_number,
            page_width,
            page_height,
            has_text,
            text_run_count: runs,
            text,
            char_start,
            char_end,
            bbox_available: None,
            slice_path: None,
            pdf_byte_size: None,
            pdf_sha256: None,
        });
    }

    // Scan score, derived from per-page has_text (which is text_run_count > 0,
    // and is populated even when extract_page_text is false — so this stays
    // valid in geometry mode, where lopdf run counts, not pdfium, remain the
    // authority on whether a page has any text at all). A 0-page document
    // scores 0.0 (nothing to OCR), not 1.0.
    let page_count = page_map.len() as u32;
    let pages_with_text = pages.iter().filter(|p| p.has_text).count() as u32;
    let scan_score = if page_count > 0 {
        1.0 - pages_with_text as f64 / page_count as f64
    } else {
        0.0
    };

    let core = DocumentCore {
        source_uri: source_uri.to_string(),
        mime_type: "application/pdf",
        byte_size: file_bytes.len() as u64,
        content_sha256: sha_hex(file_bytes),
        page_count,
        char_count: full_text.chars().count() as u64,
        scan_score,
        text_sha256: sha_hex(full_text.as_bytes()),
        text_quality: TextQuality::measure(&full_text),
    };
    (
        core,
        ContentExtraction {
            full_text,
            pages,
            images,
        },
    )
}
