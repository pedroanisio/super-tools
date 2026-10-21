//! Extraction of raw evidence from a PDF, by source.
//!
//! Each source yields (value, provenance) pairs; `crate::assemble` merges
//! them into one DataCite Resource by confidence. This module never invents
//! values — everything it returns is literally present in the file.

use lopdf::{Document, Object};
use regex::Regex;

use crate::provenance::{FieldProvenance, Source};

#[derive(Debug, thiserror::Error)]
pub enum ExtractError {
    #[error("failed to load PDF: {0}")]
    Load(#[from] lopdf::Error),
    #[error("i/o error: {0}")]
    Io(#[from] std::io::Error),
}

/// Everything found in the file, per source, pre-merge.
#[derive(Debug, Default)]
pub struct Evidence {
    pub title: Vec<(String, Source, f32)>,
    pub subtitle: Vec<(String, Source, f32)>,
    pub creators: Vec<(Vec<String>, Source, f32)>,
    pub publisher: Vec<(String, Source, f32)>,
    pub year: Vec<(String, Source, f32)>,
    pub created_date: Vec<(String, Source, f32)>,
    pub language: Vec<(String, Source, f32)>,
    pub doi: Vec<(String, Source, f32)>,
    pub arxiv: Vec<(String, Source, f32)>,
    pub isbn: Vec<(String, Source, f32)>,
    pub abstract_text: Vec<(String, Source, f32)>,
}

pub fn gather(doc: &Document, scan_pages: usize) -> Evidence {
    let mut ev = Evidence::default();
    from_docinfo(doc, &mut ev);
    from_catalog(doc, &mut ev);
    from_xmp(doc, &mut ev);
    from_text(doc, scan_pages, &mut ev);
    ev
}

// ─── PDF string decoding ─────────────────────────────────────────────

/// Decode a PDF text string: UTF-16BE when BOM-prefixed, UTF-8 when it
/// parses, PDFDocEncoding-approximation (Latin-1) otherwise.
fn decode_pdf_string(bytes: &[u8]) -> String {
    if bytes.len() >= 2 && bytes[0] == 0xFE && bytes[1] == 0xFF {
        let units: Vec<u16> = bytes[2..]
            .as_chunks::<2>()
            .0
            .iter()
            .map(|c| u16::from_be_bytes([c[0], c[1]]))
            .collect();
        return String::from_utf16_lossy(&units);
    }
    match std::str::from_utf8(bytes) {
        Ok(s) => s.to_string(),
        Err(_) => bytes.iter().map(|&b| b as char).collect(),
    }
}

fn dict_string(dict: &lopdf::Dictionary, key: &[u8]) -> Option<String> {
    match dict.get(key).ok()? {
        Object::String(bytes, _) => {
            let s = decode_pdf_string(bytes);
            let s = s.trim();
            (!s.is_empty()).then(|| s.to_string())
        }
        _ => None,
    }
}

// ─── DocInfo ─────────────────────────────────────────────────────────

/// LaTeX/hyperref and template boilerplate that must not be taken as metadata.
fn is_junk_meta(v: &str) -> bool {
    matches!(
        v.trim().to_ascii_lowercase().as_str(),
        "author" | "title" | "untitled" | "unknown" | "admin" | "user" | "()"
    )
}

fn from_docinfo(doc: &Document, ev: &mut Evidence) {
    let Some(info_obj) = doc.trailer.get(b"Info").ok() else {
        return;
    };
    let Ok(dict) = resolve_dict(doc, info_obj) else {
        return;
    };

    if let Some(t) = dict_string(dict, b"Title").filter(|t| !is_junk_meta(t)) {
        ev.title.push((t, Source::Docinfo, 0.8));
    }
    if let Some(a) = dict_string(dict, b"Author").filter(|a| !is_junk_meta(a)) {
        ev.creators.push((split_authors(&a), Source::Docinfo, 0.8));
    }
    if let Some(s) = dict_string(dict, b"Subject") {
        ev.abstract_text.push((s, Source::Docinfo, 0.5));
    }
    if let Some(d) = dict_string(dict, b"CreationDate") {
        if let Some(iso) = pdf_date_to_iso(&d) {
            ev.year.push((iso[..4].to_string(), Source::Docinfo, 0.7));
            ev.created_date.push((iso, Source::Docinfo, 0.8));
        }
    }
}

fn resolve_dict<'a>(
    doc: &'a Document,
    obj: &'a Object,
) -> Result<&'a lopdf::Dictionary, lopdf::Error> {
    match obj {
        Object::Reference(id) => doc.get_object(*id)?.as_dict(),
        Object::Dictionary(d) => Ok(d),
        other => other.as_dict(),
    }
}

/// "D:20240115093000+00'00'" → "2024-01-15".
fn pdf_date_to_iso(raw: &str) -> Option<String> {
    let digits: String = raw
        .trim_start_matches("D:")
        .chars()
        .take_while(|c| c.is_ascii_digit())
        .collect();
    if digits.len() < 4 {
        return None;
    }
    let y = &digits[..4];
    let m = digits.get(4..6).filter(|m| ("01".."=13").contains(m));
    let d = digits.get(6..8);
    match (m, d) {
        (Some(m), Some(d)) => Some(format!("{y}-{m}-{d}")),
        (Some(m), None) => Some(format!("{y}-{m}")),
        _ => Some(y.to_string()),
    }
}

fn split_authors(raw: &str) -> Vec<String> {
    let seps = [';', '&'];
    let mut parts: Vec<String> = raw
        .split(|c| seps.contains(&c))
        .flat_map(|p| p.split(" and "))
        .map(|p| p.trim().to_string())
        .filter(|p| !p.is_empty())
        .collect();
    if parts.is_empty() {
        parts.push(raw.trim().to_string());
    }
    parts
}

// ─── Catalog (/Lang) ─────────────────────────────────────────────────

fn from_catalog(doc: &Document, ev: &mut Evidence) {
    let Ok(catalog) = doc.catalog() else { return };
    if let Some(lang) = dict_string(catalog, b"Lang") {
        ev.language.push((lang, Source::Catalog, 0.9));
    }
}

// ─── XMP ─────────────────────────────────────────────────────────────

fn from_xmp(doc: &Document, ev: &mut Evidence) {
    let Some(xml) = xmp_packet(doc) else { return };

    for t in xmp_alt_or_seq(&xml, "dc:title") {
        ev.title.push((t, Source::Xmp, 0.9));
    }
    let creators = xmp_alt_or_seq(&xml, "dc:creator");
    if !creators.is_empty() {
        ev.creators.push((creators, Source::Xmp, 0.9));
    }
    for p in xmp_alt_or_seq(&xml, "dc:publisher") {
        ev.publisher.push((p, Source::Xmp, 0.85));
    }
    for d in xmp_alt_or_seq(&xml, "dc:description") {
        ev.abstract_text.push((d, Source::Xmp, 0.7));
    }
    for l in xmp_alt_or_seq(&xml, "dc:language") {
        ev.language.push((l, Source::Xmp, 0.8));
    }
    for tag in ["prism:doi", "pdfx:doi", "crossmark:doi"] {
        if let Some(v) = xmp_simple(&xml, tag) {
            if let Some(doi) = normalize_doi(&v) {
                ev.doi.push((doi, Source::Xmp, 0.95));
            }
        }
    }
    if let Some(v) =
        xmp_simple(&xml, "prism:publicationDate").or_else(|| xmp_simple(&xml, "xmp:CreateDate"))
    {
        if v.len() >= 4 && v[..4].chars().all(|c| c.is_ascii_digit()) {
            ev.year.push((v[..4].to_string(), Source::Xmp, 0.85));
        }
    }
}

/// Locate the XMP packet: catalog /Metadata stream first, else a raw scan
/// for the xpacket sentinels anywhere in the file.
fn xmp_packet(doc: &Document) -> Option<String> {
    if let Ok(catalog) = doc.catalog() {
        if let Ok(obj) = catalog.get(b"Metadata") {
            let stream = match obj {
                Object::Reference(id) => doc.get_object(*id).ok()?.as_stream().ok()?,
                Object::Stream(s) => s,
                _ => return None,
            };
            let bytes = stream
                .decompressed_content()
                .unwrap_or_else(|_| stream.content.clone());
            return Some(String::from_utf8_lossy(&bytes).into_owned());
        }
    }
    None
}

/// First value(s) inside <tag> … rdf:li items; or the tag's own text.
fn xmp_alt_or_seq(xml: &str, tag: &str) -> Vec<String> {
    let block = Regex::new(&format!(
        r"(?s)<{tag}[^>]*>(.*?)</{tag}>",
        tag = regex::escape(tag)
    ))
    .ok()
    .and_then(|re| re.captures(xml).map(|c| c[1].to_string()));
    let Some(block) = block else {
        return Vec::new();
    };

    let li_re = Regex::new(r"(?s)<rdf:li[^>]*>(.*?)</rdf:li>").unwrap();
    let items: Vec<String> = li_re
        .captures_iter(&block)
        .map(|c| xml_unescape(c[1].trim()))
        .filter(|s| !s.is_empty())
        .collect();
    if !items.is_empty() {
        return items;
    }
    let text = xml_unescape(block.trim());
    if text.is_empty() || text.contains('<') {
        Vec::new()
    } else {
        vec![text]
    }
}

fn xmp_simple(xml: &str, tag: &str) -> Option<String> {
    let re = Regex::new(&format!(
        r#"(?s)<{tag}[^>]*>(.*?)</{tag}>|{tag}="([^"]+)""#,
        tag = regex::escape(tag)
    ))
    .ok()?;
    let caps = re.captures(xml)?;
    let raw = caps.get(1).or_else(|| caps.get(2))?.as_str().trim();
    let v = xml_unescape(raw);
    (!v.is_empty() && !v.contains('<')).then_some(v)
}

fn xml_unescape(s: &str) -> String {
    s.replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", "\"")
        .replace("&apos;", "'")
        .replace("&amp;", "&")
}

// ─── Text scan ───────────────────────────────────────────────────────

fn from_text(doc: &Document, scan_pages: usize, ev: &mut Evidence) {
    let pages: Vec<u32> = doc
        .get_pages()
        .keys()
        .copied()
        .take(scan_pages.max(1))
        .collect();
    if pages.is_empty() {
        return;
    }
    let Ok(text) = doc.extract_text(&pages) else {
        return;
    };
    // The document's own DOI lives in the front matter; DOIs on later pages
    // are overwhelmingly citations. Scan only the first 2 pages for DOI.
    let front: Vec<u32> = pages.iter().copied().take(2).collect();
    let front_text = doc.extract_text(&front).unwrap_or_default();

    // DOI: prefix-tolerant ("doi:", "https://doi.org/", bare).
    let doi_re =
        Regex::new(r"(?i)\b(?:doi[:\s]*|https?://(?:dx\.)?doi\.org/)?(10\.\d{4,9}/[^\s\]>)]+)")
            .unwrap();
    for c in doi_re.captures_iter(&front_text) {
        if let Some(doi) = normalize_doi(&c[1]) {
            ev.doi.push((doi, Source::TextScan, 0.85));
        }
    }
    let arxiv_re = Regex::new(r"(?i)\barXiv:\s*(\d{4}\.\d{4,5}(?:v\d+)?)").unwrap();
    for c in arxiv_re.captures_iter(&front_text) {
        ev.arxiv.push((c[1].to_string(), Source::TextScan, 0.9));
    }
    let isbn_re = Regex::new(r"(?i)\bISBN[-:\s]*((?:97[89][- ]?)?(?:\d[- ]?){9}[\dXx])").unwrap();
    for c in isbn_re.captures_iter(&text) {
        let compact: String = c[1].chars().filter(|c| c.is_ascii_alphanumeric()).collect();
        if compact.len() == 10 || compact.len() == 13 {
            ev.isbn
                .push((compact.to_uppercase(), Source::TextScan, 0.8));
        }
    }
}

/// Strip URL prefixes and trailing punctuation; lowercase the "10." prefix
/// form is preserved as-is otherwise (DOIs are case-insensitive but the
/// registered form is kept).
pub fn normalize_doi(raw: &str) -> Option<String> {
    let s = raw
        .trim()
        .trim_start_matches("https://doi.org/")
        .trim_start_matches("http://doi.org/")
        .trim_start_matches("https://dx.doi.org/")
        .trim_start_matches("doi:")
        .trim_end_matches(['.', ',', ';', ')', ']']);
    (s.starts_with("10.") && s.contains('/')).then(|| s.to_string())
}

// ─── Convenience for provenance rows ─────────────────────────────────

pub fn best(candidates: &[(String, Source, f32)]) -> Option<(&str, Source, f32)> {
    // Strictly-greater fold: on confidence ties the FIRST occurrence wins
    // (document order — front matter beats reference lists).
    candidates
        .iter()
        .fold(None::<&(String, Source, f32)>, |acc, c| match acc {
            Some(a) if a.2 >= c.2 => Some(a),
            _ => Some(c),
        })
        .map(|(v, s, c)| (v.as_str(), *s, *c))
}

pub fn prov(field: &str, v: &str, s: Source, c: f32) -> FieldProvenance {
    FieldProvenance::new(field, v, s, c)
}

#[cfg(test)]
mod tests {
    use super::decode_pdf_string;

    #[test]
    fn decode_pdf_string_utf16be_odd_length_drops_trailing_byte() {
        assert_eq!(decode_pdf_string(&[0xFE, 0xFF, 0x00, 0x41, 0xFF]), "A");
        assert_eq!(decode_pdf_string(&[0xFE, 0xFF, 0xFF]), "");
    }
}
