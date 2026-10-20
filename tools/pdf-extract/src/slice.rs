//! Slice a PDF into single-page PDFs — one artifact per `document_pages` row,
//! ready for the doc-ray rendering / vision stages (`full-page` source).
//!
//! Method: for each page, materialize inheritable attributes (MediaBox,
//! Resources, CropBox, Rotate) onto the page dictionary, drop `Parent` and
//! `Annots` (annotation link targets would otherwise pull the entire
//! document's page tree into every slice), then copy the transitive closure
//! of referenced objects into a fresh document with its own Pages/Catalog.
//! Object ids are preserved, so slices remain diffable against the source.

use std::collections::HashSet;
use std::path::{Path, PathBuf};

use lopdf::{dictionary, Dictionary, Document, Object, ObjectId};
use serde::Serialize;
use sha2::{Digest, Sha256};

#[derive(Debug, Clone, Serialize)]
pub struct PageSlice {
    pub page_number: u32,
    /// Path relative to the slice directory (the storage-layer object key
    /// candidate), e.g. "page-0042.pdf".
    pub slice_path: String,
    pub pdf_byte_size: u64,
    pub pdf_sha256: String,
}

#[derive(Debug, thiserror::Error)]
pub enum SliceError {
    #[error("pdf error: {0}")]
    Pdf(#[from] lopdf::Error),
    #[error("i/o error: {0}")]
    Io(#[from] std::io::Error),
    #[error("page {0} not found")]
    PageMissing(u32),
}

const INHERITABLE: [&[u8]; 4] = [b"MediaBox", b"Resources", b"CropBox", b"Rotate"];
const DROP: [&[u8]; 3] = [b"Parent", b"Annots", b"B"];

fn inherited_value(doc: &Document, page: &Dictionary, key: &[u8]) -> Option<Object> {
    let mut dict = page;
    for _ in 0..32 {
        if let Ok(v) = dict.get(key) {
            return Some(v.clone());
        }
        dict = match dict.get(b"Parent").ok()? {
            Object::Reference(id) => doc.get_object(*id).ok()?.as_dict().ok()?,
            Object::Dictionary(d) => d,
            _ => return None,
        };
    }
    None
}

fn collect_refs(obj: &Object, out: &mut Vec<ObjectId>) {
    match obj {
        Object::Reference(id) => out.push(*id),
        Object::Array(a) => a.iter().for_each(|o| collect_refs(o, out)),
        Object::Dictionary(d) => d.iter().for_each(|(_, o)| collect_refs(o, out)),
        Object::Stream(s) => s.dict.iter().for_each(|(_, o)| collect_refs(o, out)),
        _ => {}
    }
}

fn slice_one(doc: &Document, page_id: ObjectId, page_number: u32) -> Result<Document, SliceError> {
    let src_page = doc.get_object(page_id)?.as_dict()?;

    // Materialize inheritance, then strip tree/link plumbing.
    let mut page = src_page.clone();
    for key in INHERITABLE {
        if page.get(key).is_err() {
            if let Some(v) = inherited_value(doc, src_page, key) {
                page.set(key, v);
            }
        }
    }
    for key in DROP {
        page.remove(key);
    }

    // Transitive closure of everything the page references.
    let mut out = Document::with_version(doc.version.clone());
    let mut seen: HashSet<ObjectId> = HashSet::new();
    let mut stack: Vec<ObjectId> = Vec::new();
    collect_refs(&Object::Dictionary(page.clone()), &mut stack);
    let mut max_id = page_id.0;
    while let Some(id) = stack.pop() {
        if !seen.insert(id) {
            continue;
        }
        let Ok(obj) = doc.get_object(id) else {
            continue;
        }; // dangling: skip
        collect_refs(obj, &mut stack);
        max_id = max_id.max(id.0);
        out.objects.insert(id, obj.clone());
    }

    out.max_id = max_id;
    let pages_id = out.add_object(dictionary! {
        "Type" => "Pages",
        "Kids" => vec![Object::Reference(page_id)],
        "Count" => 1,
    });
    page.set("Parent", pages_id);
    out.objects.insert(page_id, Object::Dictionary(page));
    let catalog_id = out.add_object(dictionary! {
        "Type" => "Catalog",
        "Pages" => pages_id,
    });
    out.trailer.set("Root", catalog_id);
    let _ = page_number; // page identity carried by the caller's manifest
    Ok(out)
}

/// Slice every page of `doc` into `out_dir/page-NNNN.pdf`. Returns the
/// manifest in page order.
pub fn slice_pages(doc: &Document, out_dir: &Path) -> Result<Vec<PageSlice>, SliceError> {
    std::fs::create_dir_all(out_dir)?;
    let width = 4.max(doc.get_pages().len().to_string().len());
    let mut slices = Vec::new();
    for (page_number, page_id) in doc.get_pages() {
        let mut single = slice_one(doc, page_id, page_number)?;
        let name = format!("page-{page_number:0width$}.pdf");
        let path: PathBuf = out_dir.join(&name);
        single.save(&path)?;
        let bytes = std::fs::read(&path)?;
        let mut h = Sha256::new();
        h.update(&bytes);
        slices.push(PageSlice {
            page_number,
            slice_path: name,
            pdf_byte_size: bytes.len() as u64,
            pdf_sha256: h.finalize().iter().map(|b| format!("{b:02x}")).collect(),
        });
    }
    Ok(slices)
}
