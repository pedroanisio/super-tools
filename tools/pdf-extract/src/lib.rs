//! pdf-extract — extract bibliographic evidence from a PDF and emit a formal
//! DataCite Metadata Schema 4.5 instance (XML validating against the kernel
//! XSD, plus a JSON mirror), with per-field provenance.
//!
//! Pipeline: `extract::gather` collects evidence per source (DocInfo, XMP,
//! catalog, text scan) → `assemble` merges by confidence into a typed
//! [`model::Resource`] → `xml::to_xml` / serde JSON serialize it.
//!
//! Guarantees:
//! * Closed vocabularies are enums — an out-of-vocabulary instance cannot be
//!   constructed.
//! * Schema-mandatory fields are always present; unknowns carry the DataCite
//!   `:unav` marker (`"0000"` for publicationYear) and a provenance row with
//!   source = unknown, confidence = 0.
//! * Nothing is invented: every non-`:unav` value has a provenance row
//!   pointing at where in the file it was read.

pub mod batch;
pub mod content;
pub mod extract;
pub mod geometry;
pub mod model;
pub mod provenance;
pub mod slice;
pub mod xml;

use std::path::Path;

use extract::{best, prov, Evidence, ExtractError};
use model::*;
use provenance::{FieldProvenance, Source};
use serde::Serialize;

#[derive(Debug, Serialize)]
pub struct ExtractionReport {
    pub resource: Resource,
    pub provenance: Vec<FieldProvenance>,
}

/// Extract from `path`, scanning up to `scan_pages` pages of text for
/// identifiers (DOI / arXiv / ISBN).
pub fn extract_datacite(
    path: impl AsRef<Path>,
    scan_pages: usize,
) -> Result<ExtractionReport, ExtractError> {
    let doc = lopdf::Document::load(path.as_ref())?;
    Ok(assemble(extract::gather(&doc, scan_pages)))
}

/// The complete-content bundle: doc-ray `acquired -> extracted` stages.
/// Validates against `docs/shared/schemas/docray-ingest.schema.json` (draft-07).
#[derive(Debug, Serialize)]
pub struct IngestBundle {
    pub document: content::DocumentCore,
    pub text_source: &'static str, // "lopdf" | "pdfium"
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub word_spans: Vec<content::WordSpan>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub layout_runs: Vec<content::LayoutRun>,
    pub datacite: model::Resource,
    pub content: ContentText,
    pub pages: Vec<content::PageContent>,
    pub images: Vec<content::ImageInfo>,
    pub provenance: Vec<FieldProvenance>,
    pub extraction: ExtractionStamp,
}

#[derive(Debug, Serialize)]
pub struct ContentText {
    pub full_text: String,
}

#[derive(Debug, Serialize)]
pub struct ExtractionStamp {
    pub stages: Vec<&'static str>,
    pub detector: &'static str,
    pub detector_version: &'static str,
}

/// Extract metadata AND complete content in one pass over the document.
/// When `slice_dir` is given, additionally writes one single-page PDF per
/// page and back-references it (path, size, sha256) on the page rows.
pub fn extract_ingest_opts(
    path: impl AsRef<Path>,
    scan_pages: usize,
    slice_dir: Option<&Path>,
    word_spans: bool,
    geometry: bool,
) -> Result<IngestBundle, ExtractError> {
    let path = path.as_ref();
    let file_bytes = std::fs::read(path)?;
    let doc = lopdf::Document::load_mem(&file_bytes)?;

    let mut ev = extract::gather(&doc, scan_pages);
    let (mut core, extraction) =
        content::extract_content(&doc, &path.to_string_lossy(), &file_bytes, !geometry);
    let content::ContentExtraction {
        mut full_text,
        mut pages,
        images,
    } = extraction;

    // Geometry mode: pdfium becomes the text authority. Page text is swapped
    // for pdfium's character stream (fixing CID fonts lopdf garbles), then
    // the derived layer (offsets, full_text, hashes, quality) is recomputed
    // so word spans and layout runs share one consistent offset space.
    let mut text_source: &'static str = "lopdf";
    let mut layout_runs: Vec<content::LayoutRun> = Vec::new();
    let mut page_char_boxes: std::collections::HashMap<u32, Vec<Option<[f64; 4]>>> =
        std::collections::HashMap::new();
    if geometry {
        let pdfium = geometry::shared().map_err(|e| ExtractError::Io(std::io::Error::other(e)))?;
        let geoms = geometry::extract(pdfium, &file_bytes)
            .map_err(|e| ExtractError::Io(std::io::Error::other(e)))?;
        // Cover pages carry no title text: probe the first few pages and
        // take the first geometric candidate.
        for g_page in geoms.iter().take(5) {
            if let Some(cand) = geometry::title_candidate(g_page) {
                ev.title.push((cand, provenance::Source::TextScan, 0.6));
                break;
            }
        }
        for g in &geoms {
            if let Some(p) = pages.iter_mut().find(|p| p.page_number == g.page_number) {
                p.text = g.text.clone();
                p.bbox_available = Some(true);
            }
        }
        let layer = content::relayer(&mut pages);
        full_text = layer.full_text;
        core.char_count = layer.char_count;
        core.text_sha256 = layer.text_sha256;
        core.text_quality = layer.text_quality;
        text_source = "pdfium";
        let mut ordinal: u32 = 0;
        for g in geoms {
            let base = pages
                .iter()
                .find(|p| p.page_number == g.page_number)
                .map(|p| p.char_start)
                .unwrap_or(0);
            for r in &g.runs {
                ordinal += 1;
                layout_runs.push(content::LayoutRun {
                    ordinal,
                    page_number: g.page_number,
                    page_width: g.page_width,
                    page_height: g.page_height,
                    char_start: base + r.char_start,
                    char_end: base + r.char_end,
                    bbox_x0: r.bbox[0],
                    bbox_y0: r.bbox[1],
                    bbox_x1: r.bbox[2],
                    bbox_y1: r.bbox[3],
                    text: r.text.clone(),
                    bold: r.bold,
                    italic: r.italic,
                    font_size: r.font_size,
                    font: r.font.clone(),
                });
            }
            page_char_boxes.insert(g.page_number, g.char_boxes);
        }
    }

    if let Some(dir) = slice_dir {
        let slices = slice::slice_pages(&doc, dir)
            .map_err(|e| ExtractError::Io(std::io::Error::other(e.to_string())))?;
        for s in slices {
            if let Some(p) = pages.iter_mut().find(|p| p.page_number == s.page_number) {
                p.slice_path = Some(s.slice_path);
                p.pdf_byte_size = Some(s.pdf_byte_size);
                p.pdf_sha256 = Some(s.pdf_sha256);
            }
        }
    }

    let report = assemble(ev);

    let mut spans: Vec<content::WordSpan> = Vec::new();
    if word_spans {
        for p in &pages {
            content::word_spans_for_page_boxed(
                &p.text,
                p.char_start,
                p.page_number,
                page_char_boxes.get(&p.page_number).map(|v| v.as_slice()),
                &mut spans,
            );
        }
    }

    Ok(IngestBundle {
        document: core,
        text_source,
        word_spans: spans,
        layout_runs,
        datacite: report.resource,
        content: ContentText { full_text },
        pages,
        images,
        provenance: report.provenance,
        extraction: ExtractionStamp {
            stages: vec!["acquired", "extracted"],
            detector: content::DETECTOR,
            detector_version: env!("CARGO_PKG_VERSION"),
        },
    })
}

pub fn extract_ingest_sliced(
    path: impl AsRef<Path>,
    scan_pages: usize,
    slice_dir: Option<&Path>,
) -> Result<IngestBundle, ExtractError> {
    extract_ingest_opts(path, scan_pages, slice_dir, false, false)
}

pub fn extract_ingest(
    path: impl AsRef<Path>,
    scan_pages: usize,
) -> Result<IngestBundle, ExtractError> {
    extract_ingest_opts(path, scan_pages, None, false, false)
}

fn assemble(ev: Evidence) -> ExtractionReport {
    let mut rows: Vec<FieldProvenance> = Vec::new();

    // identifier (DOI)
    let identifier = match best(&ev.doi) {
        Some((v, s, c)) => {
            rows.push(prov("identifier", v, s, c));
            Identifier::doi(v)
        }
        None => {
            rows.push(prov("identifier", UNAV, Source::Unknown, 0.0));
            Identifier::missing()
        }
    };

    // creators
    let creators = match ev
        .creators
        .iter()
        .max_by(|a, b| a.2.partial_cmp(&b.2).unwrap_or(std::cmp::Ordering::Equal))
    {
        Some((names, s, c)) => names
            .iter()
            .enumerate()
            .map(|(i, n)| {
                rows.push(prov(&format!("creators[{i}]"), n, *s, *c));
                Creator::personal(n)
            })
            .collect(),
        None => {
            rows.push(prov("creators[0]", UNAV, Source::Unknown, 0.0));
            vec![Creator::unknown()]
        }
    };

    // titles
    let mut titles = Vec::new();
    match best(&ev.title) {
        Some((v, s, c)) => {
            rows.push(prov("titles[0]", v, s, c));
            titles.push(Title {
                value: v.to_string(),
                title_type: None,
            });
        }
        None => {
            rows.push(prov("titles[0]", UNAV, Source::Unknown, 0.0));
            titles.push(Title {
                value: UNAV.into(),
                title_type: None,
            });
        }
    }
    if let Some((v, s, c)) = best(&ev.subtitle) {
        rows.push(prov("titles[1]", v, s, c));
        titles.push(Title {
            value: v.to_string(),
            title_type: Some(TitleType::Subtitle),
        });
    }

    // publisher
    let publisher = match best(&ev.publisher) {
        Some((v, s, c)) => {
            rows.push(prov("publisher", v, s, c));
            v.to_string()
        }
        None => {
            rows.push(prov("publisher", UNAV, Source::Unknown, 0.0));
            UNAV.to_string()
        }
    };

    // publicationYear ("0000" validates against yearType when unknown)
    let publication_year = match best(&ev.year) {
        Some((v, s, c)) => {
            rows.push(prov("publicationYear", v, s, c));
            v.to_string()
        }
        None => {
            rows.push(prov("publicationYear", "0000", Source::Unknown, 0.0));
            "0000".to_string()
        }
    };

    // dates
    let mut dates = Vec::new();
    if let Some((v, s, c)) = best(&ev.created_date) {
        rows.push(prov("dates[0]", v, s, c));
        dates.push(DateEntry {
            value: v.to_string(),
            date_type: DateType::Created,
        });
    }

    // language
    let language = best(&ev.language).map(|(v, s, c)| {
        rows.push(prov("language", v, s, c));
        v.to_string()
    });

    // alternate identifiers
    let mut alternate_identifiers = Vec::new();
    if let Some((v, s, c)) = best(&ev.arxiv) {
        rows.push(prov("alternateIdentifiers[arXiv]", v, s, c));
        alternate_identifiers.push(AlternateIdentifier {
            value: v.to_string(),
            alternate_identifier_type: "arXiv".into(),
        });
    }
    if let Some((v, s, c)) = best(&ev.isbn) {
        rows.push(prov("alternateIdentifiers[ISBN]", v, s, c));
        alternate_identifiers.push(AlternateIdentifier {
            value: v.to_string(),
            alternate_identifier_type: "ISBN".into(),
        });
    }

    // descriptions (abstract)
    let mut descriptions = Vec::new();
    if let Some((v, s, c)) = best(&ev.abstract_text) {
        rows.push(prov("descriptions[0]", v, s, c));
        descriptions.push(Description {
            value: v.to_string(),
            description_type: DescriptionType::Abstract,
        });
    }

    let resource = Resource {
        identifier,
        creators,
        titles,
        publisher,
        publication_year,
        resource_type: ResourceType {
            value: "PDF document".into(),
            general: ResourceTypeGeneral::Text,
        },
        dates,
        language,
        alternate_identifiers,
        formats: vec!["application/pdf".into()],
        descriptions,
    };

    ExtractionReport {
        resource,
        provenance: rows,
    }
}

pub fn to_json(report: &ExtractionReport) -> serde_json::Result<String> {
    serde_json::to_string_pretty(report)
}
