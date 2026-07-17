//! Per-field provenance: where each populated value came from and how much
//! to trust it. Shape mirrors doc-ray's `document_metadata_suggestion`
//! (field / value / source / confidence), so a report row can feed that
//! table directly.

use serde::Serialize;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "kebab-case")]
pub enum Source {
    /// PDF DocInfo dictionary (/Title, /Author, /CreationDate …).
    Docinfo,
    /// XMP packet in the catalog Metadata stream (dc:, prism: …).
    Xmp,
    /// Regex scan of extracted page text (DOI, arXiv, ISBN patterns).
    TextScan,
    /// PDF catalog entries other than Metadata (e.g. /Lang).
    Catalog,
    /// Nothing found; schema-mandatory value filled with a standard marker.
    Unknown,
}

#[derive(Debug, Clone, Serialize)]
pub struct FieldProvenance {
    /// DataCite property path, e.g. "titles[0]", "identifier".
    pub field: String,
    pub value: String,
    pub source: Source,
    /// 0.0 ..= 1.0
    pub confidence: f32,
}

impl FieldProvenance {
    pub fn new(
        field: impl Into<String>,
        value: impl Into<String>,
        source: Source,
        confidence: f32,
    ) -> Self {
        Self {
            field: field.into(),
            value: value.into(),
            source,
            confidence: confidence.clamp(0.0, 1.0),
        }
    }
}
