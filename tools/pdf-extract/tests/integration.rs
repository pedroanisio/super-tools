//! Builds a synthetic PDF with lopdf — DocInfo dictionary, XMP metadata
//! stream, and page text containing a DOI and arXiv id — then asserts the
//! full pipeline: evidence → Resource → XML/JSON.

use lopdf::dictionary;
use lopdf::{Document, Object, Stream, StringFormat};

const XMP: &str = r#"<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
      xmlns:dc="http://purl.org/dc/elements/1.1/"
      xmlns:prism="http://prismstandard.org/namespaces/basic/2.0/">
   <dc:title><rdf:Alt><rdf:li xml:lang="x-default">Provenance-Stamped Extraction of Bibliographic Metadata</rdf:li></rdf:Alt></dc:title>
   <dc:creator><rdf:Seq><rdf:li>Souza, Ana</rdf:li><rdf:li>Lem, Kai</rdf:li></rdf:Seq></dc:creator>
   <dc:publisher><rdf:Bag><rdf:li>Example University Press</rdf:li></rdf:Bag></dc:publisher>
   <prism:doi>10.5555/demo.2026.001</prism:doi>
   <prism:publicationDate>2026-03-14</prism:publicationDate>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>"#;

fn build_fixture() -> Document {
    let mut doc = Document::with_version("1.7");

    let font_id = doc.add_object(dictionary! {
        "Type" => "Font", "Subtype" => "Type1", "BaseFont" => "Helvetica",
    });
    let resources_id = doc.add_object(dictionary! {
        "Font" => dictionary! { "F1" => font_id },
    });
    let content = lopdf::content::Content {
        operations: vec![
            lopdf::content::Operation::new("BT", vec![]),
            lopdf::content::Operation::new("Tf", vec!["F1".into(), 12.into()]),
            lopdf::content::Operation::new("Td", vec![72.into(), 720.into()]),
            lopdf::content::Operation::new(
                "Tj",
                vec![Object::string_literal(
                    "doi:10.5555/demo.2026.001  arXiv:2603.01234v2",
                )],
            ),
            lopdf::content::Operation::new("ET", vec![]),
        ],
    };
    let content_id = doc.add_object(Stream::new(dictionary! {}, content.encode().unwrap()));
    let page_id = doc.add_object(dictionary! {
        "Type" => "Page",
        "MediaBox" => vec![0.into(), 0.into(), 612.into(), 792.into()],
        "Contents" => content_id,
        "Resources" => resources_id,
    });
    let pages_id = doc.add_object(dictionary! {
        "Type" => "Pages",
        "Kids" => vec![page_id.into()],
        "Count" => 1,
    });
    doc.get_object_mut(page_id)
        .unwrap()
        .as_dict_mut()
        .unwrap()
        .set("Parent", pages_id);

    let mut xmp_dict = lopdf::Dictionary::new();
    xmp_dict.set("Type", Object::Name(b"Metadata".to_vec()));
    xmp_dict.set("Subtype", Object::Name(b"XML".to_vec()));
    let metadata_id = doc.add_object(Stream::new(xmp_dict, XMP.as_bytes().to_vec()));

    let catalog_id = doc.add_object(dictionary! {
        "Type" => "Catalog",
        "Pages" => pages_id,
        "Metadata" => metadata_id,
        "Lang" => Object::String(b"en".to_vec(), StringFormat::Literal),
    });

    let info_id = doc.add_object(dictionary! {
        "Title" => Object::String(b"Provenance-Stamped Extraction (DocInfo)".to_vec(), StringFormat::Literal),
        "Author" => Object::String(b"Souza, Ana; Lem, Kai".to_vec(), StringFormat::Literal),
        "CreationDate" => Object::String(b"D:20260314093000+00'00'".to_vec(), StringFormat::Literal),
    });

    doc.trailer.set("Root", catalog_id);
    doc.trailer.set("Info", info_id);
    doc
}

/// Materialize the shared fixture at a per-test-unique path and return it.
/// Tests run in parallel; giving each its own file removes the check-then-write
/// race the old shared `fixture2.pdf` had — one test's non-atomic `save` could
/// be read half-written by another, surfacing as `Load(Parse(InvalidFileHeader))`.
/// `build_fixture` is a tiny in-memory doc, so rebuilding per test is cheap.
fn fresh_fixture(name: &str) -> std::path::PathBuf {
    let dir = std::env::temp_dir().join("pdf-extract-test");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join(name);
    build_fixture().save(&path).unwrap();
    path
}

#[test]
fn full_pipeline_on_fixture() {
    let dir = std::env::temp_dir().join("pdf-extract-test");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("fixture.pdf");
    build_fixture().save(&path).unwrap();

    let report = pdf_extract::extract_datacite(&path, 3).unwrap();
    let r = &report.resource;

    // XMP title wins over DocInfo (0.9 > 0.8).
    assert_eq!(
        r.titles[0].value,
        "Provenance-Stamped Extraction of Bibliographic Metadata"
    );
    // Two creators, name split applied.
    assert_eq!(r.creators.len(), 2);
    assert_eq!(r.creators[0].family_name.as_deref(), Some("Souza"));
    assert_eq!(r.creators[1].given_name.as_deref(), Some("Kai"));
    // DOI from XMP (0.95) and/or text scan — normalized either way.
    assert_eq!(r.identifier.value, "10.5555/demo.2026.001");
    // arXiv id from the text scan.
    assert_eq!(r.alternate_identifiers[0].value, "2603.01234v2");
    assert_eq!(r.publisher, "Example University Press");
    assert_eq!(r.publication_year, "2026");
    assert_eq!(r.language.as_deref(), Some("en"));

    // Every populated field carries provenance.
    assert!(report.provenance.iter().any(|p| p.field == "identifier"));
    assert!(report
        .provenance
        .iter()
        .all(|p| (0.0..=1.0).contains(&p.confidence)));

    // XML instance: well-formed enough to contain the mandatory sequence.
    let xml = pdf_extract::xml::to_xml(r).unwrap();
    for needle in [
        "identifierType=\"DOI\"",
        "<creators>",
        "<publicationYear>2026</publicationYear>",
        "resourceTypeGeneral=\"Text\"",
        "http://schema.datacite.org/meta/kernel-4.5/metadata.xsd",
    ] {
        assert!(xml.contains(needle), "missing {needle} in:\n{xml}");
    }
    std::fs::write(dir.join("fixture-datacite.xml"), &xml).unwrap();

    // JSON mirror parses back.
    let json = pdf_extract::to_json(&report).unwrap();
    let v: serde_json::Value = serde_json::from_str(&json).unwrap();
    assert_eq!(v["resource"]["publication_year"], "2026");
}

#[test]
fn empty_pdf_still_yields_valid_mandatory_fields() {
    let dir = std::env::temp_dir().join("pdf-extract-test");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("empty.pdf");

    let mut doc = Document::with_version("1.7");
    let pages_id = doc.add_object(dictionary! {
        "Type" => "Pages", "Kids" => Vec::<Object>::new(), "Count" => 0,
    });
    let catalog_id = doc.add_object(dictionary! {
        "Type" => "Catalog", "Pages" => pages_id,
    });
    doc.trailer.set("Root", catalog_id);
    doc.save(&path).unwrap();

    let report = pdf_extract::extract_datacite(&path, 3).unwrap();
    let r = &report.resource;
    assert_eq!(r.titles[0].value, ":unav");
    assert_eq!(r.creators[0].name, ":unav");
    assert_eq!(r.publication_year, "0000");
    assert_eq!(r.identifier.value, ":unav");
    // Provenance marks all of these unknown/0.0.
    assert!(report
        .provenance
        .iter()
        .filter(|p| ["titles[0]", "creators[0]", "publisher"].contains(&p.field.as_str()))
        .all(|p| p.confidence == 0.0));
}

#[test]
fn ingest_bundle_matches_content_contract() {
    let path = fresh_fixture("ingest-bundle.pdf");

    let b = pdf_extract::extract_ingest(&path, 3).unwrap();
    assert_eq!(b.document.page_count, 1);
    assert_eq!(b.document.mime_type, "application/pdf");
    assert_eq!(b.document.content_sha256.len(), 64);
    assert_eq!(b.document.text_sha256.len(), 64);
    assert_eq!(
        b.document.char_count as usize,
        b.content.full_text.chars().count()
    );

    let p = &b.pages[0];
    assert_eq!(p.page_number, 1);
    assert!(p.page_width > 0.0 && p.page_height > 0.0);
    // CHECK-pair coherence: has_text <=> text_run_count > 0
    assert_eq!(p.has_text, p.text_run_count > 0);
    assert!(p.has_text, "fixture has one Tj run");
    assert!(p.text.contains("10.5555/demo.2026.001"));
    assert_eq!(p.char_start, 0);
    assert_eq!(p.char_end as usize, p.text.chars().count());

    assert_eq!(b.extraction.stages, vec!["acquired", "extracted"]);
}

#[test]
fn text_quality_signal_present() {
    let path = fresh_fixture("text-quality.pdf");
    let b = pdf_extract::extract_ingest(&path, 3).unwrap();
    // Tiny fixture: below the 500-char judgement floor.
    assert!(b.document.text_quality.plausible.is_none());
    assert!(b.document.text_quality.space_ratio >= 0.0);
}

#[test]
fn slicing_produces_loadable_independent_pages() {
    use lopdf::{dictionary, Document, Object, Stream};
    let dir = std::env::temp_dir().join("pdf-extract-test/slices-src");
    std::fs::create_dir_all(&dir).unwrap();

    // Two pages sharing one font, distinct text.
    let mut doc = Document::with_version("1.7");
    let font_id = doc.add_object(dictionary! {
        "Type" => "Font", "Subtype" => "Type1", "BaseFont" => "Helvetica",
    });
    let res_id = doc.add_object(dictionary! { "Font" => dictionary! { "F1" => font_id } });
    let mut kids: Vec<Object> = Vec::new();
    let mut page_ids = Vec::new();
    for text in ["ALPHA-PAGE-ONE", "BETA-PAGE-TWO"] {
        let content = lopdf::content::Content {
            operations: vec![
                lopdf::content::Operation::new("BT", vec![]),
                lopdf::content::Operation::new("Tf", vec!["F1".into(), 12.into()]),
                lopdf::content::Operation::new("Td", vec![72.into(), 720.into()]),
                lopdf::content::Operation::new("Tj", vec![Object::string_literal(text)]),
                lopdf::content::Operation::new("ET", vec![]),
            ],
        };
        let cid = doc.add_object(Stream::new(dictionary! {}, content.encode().unwrap()));
        let pid = doc.add_object(dictionary! {
            "Type" => "Page",
            "MediaBox" => vec![0.into(), 0.into(), 612.into(), 792.into()],
            "Contents" => cid,
            "Resources" => res_id,
        });
        kids.push(pid.into());
        page_ids.push(pid);
    }
    let pages_id = doc.add_object(dictionary! {
        "Type" => "Pages", "Kids" => kids, "Count" => 2,
    });
    for pid in &page_ids {
        doc.get_object_mut(*pid)
            .unwrap()
            .as_dict_mut()
            .unwrap()
            .set("Parent", pages_id);
    }
    let cat = doc.add_object(dictionary! { "Type" => "Catalog", "Pages" => pages_id });
    doc.trailer.set("Root", cat);
    let src = dir.join("two.pdf");
    doc.save(&src).unwrap();

    let out = dir.join("out");
    let bundle = pdf_extract::extract_ingest_sliced(&src, 2, Some(&out)).unwrap();
    assert_eq!(bundle.pages.len(), 2);
    for (i, needle) in ["ALPHA-PAGE-ONE", "BETA-PAGE-TWO"].iter().enumerate() {
        let p = &bundle.pages[i];
        let sp = p.slice_path.as_ref().expect("slice path set");
        assert_eq!(p.pdf_sha256.as_ref().unwrap().len(), 64);
        let sliced = Document::load(out.join(sp)).unwrap();
        assert_eq!(sliced.get_pages().len(), 1, "slice must be single-page");
        let text = sliced.extract_text(&[1]).unwrap();
        assert!(text.contains(needle), "slice {sp} lost its text");
        // Independence: the other page's text must NOT be present.
        let other = ["ALPHA-PAGE-ONE", "BETA-PAGE-TWO"][1 - i];
        assert!(!text.contains(other));
    }
}

#[test]
fn word_spans_slice_invariant() {
    let path = fresh_fixture("word-spans.pdf");
    let b = pdf_extract::extract_ingest_opts(&path, 3, None, true, false).unwrap();
    assert!(!b.word_spans.is_empty());
    let chars: Vec<char> = b.content.full_text.chars().collect();
    for w in &b.word_spans {
        assert!(w.char_end > w.char_start, "empty span for {:?}", w.text);
        let got: String = chars[w.char_start as usize..w.char_end as usize]
            .iter()
            .collect();
        assert_eq!(got, w.text, "offset slice must reproduce the word");
        let page = b
            .pages
            .iter()
            .find(|p| p.page_number == w.page_number)
            .unwrap();
        assert!(w.char_start >= page.char_start && w.char_end <= page.char_end);
    }
}

#[test]
fn geometry_runs_and_word_boxes() {
    if pdf_extract::geometry::shared().is_err() {
        eprintln!("skipping geometry test: libpdfium not available");
        return;
    }
    let path = fresh_fixture("geometry.pdf");
    let b = pdf_extract::extract_ingest_opts(&path, 3, None, true, true).unwrap();
    assert_eq!(b.text_source, "pdfium");
    assert!(!b.layout_runs.is_empty());
    let chars: Vec<char> = b.content.full_text.chars().collect();
    for r in &b.layout_runs {
        assert!(r.char_end >= r.char_start);
        assert!(r.bbox_x1 >= r.bbox_x0 && r.bbox_y1 >= r.bbox_y0);
        let got: String = chars[r.char_start as usize..r.char_end as usize]
            .iter()
            .collect();
        assert_eq!(got, r.text, "run slice must reproduce run text");
    }
    // At least one word carries a bbox, and boxed words are geometrically sane.
    let boxed: Vec<_> = b
        .word_spans
        .iter()
        .filter(|w| w.bbox_x0.is_some())
        .collect();
    assert!(!boxed.is_empty());
    for w in boxed {
        assert!(w.bbox_x1.unwrap() >= w.bbox_x0.unwrap());
        assert!(w.bbox_y1.unwrap() >= w.bbox_y0.unwrap());
    }
}

#[test]
fn batch_processes_resumes_and_records_failures() {
    let root = std::env::temp_dir().join("pdf-extract-batch");
    let _ = std::fs::remove_dir_all(&root);
    let input = root.join("in/sub");
    std::fs::create_dir_all(&input).unwrap();
    for i in 0..3 {
        build_fixture()
            .save(input.join(format!("doc{i}.pdf")))
            .unwrap();
    }
    std::fs::write(input.join("corrupt.pdf"), b"not a pdf at all").unwrap();

    let cfg = pdf_extract::batch::BatchConfig {
        worker_exe: std::path::PathBuf::from(env!("CARGO_BIN_EXE_pdf-extract")),
        input_dir: root.join("in"),
        out_dir: root.join("out"),
        jobs: 2,
        timeout: std::time::Duration::from_secs(60),
        force: false,
        worker_flags: vec!["--ingest".into(), "--word-spans".into()],
        slice: false,
    };
    let s = pdf_extract::batch::run_batch(cfg.clone()).unwrap();
    assert_eq!((s.ok, s.failed, s.timeout, s.skipped), (3, 1, 0, 0));

    // Outputs exist, gzipped, and no .part remnants.
    let names: Vec<String> = std::fs::read_dir(root.join("out"))
        .unwrap()
        .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
        .collect();
    assert_eq!(names.iter().filter(|n| n.ends_with(".json.gz")).count(), 3);
    assert!(names.iter().all(|n| !n.ends_with(".part")));
    assert!(names.iter().any(|n| n == "sub__doc0.json.gz"));

    // Manifest has 4 rows; the corrupt one failed with a recorded error.
    let manifest = std::fs::read_to_string(root.join("out/manifest.ndjson")).unwrap();
    let rows: Vec<serde_json::Value> = manifest
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect();
    assert_eq!(rows.len(), 4);
    let corrupt = rows
        .iter()
        .find(|r| r["path"].as_str().unwrap().contains("corrupt"))
        .unwrap();
    assert_eq!(corrupt["status"], "failed");
    assert!(!corrupt["err"].as_str().unwrap_or("").is_empty());

    // Resume: everything completed is skipped; the corrupt one fails again.
    let s2 = pdf_extract::batch::run_batch(cfg).unwrap();
    assert_eq!((s2.ok, s2.failed, s2.skipped), (0, 1, 3));
}

// ── scanned / text-coverage regression fixtures ─────────────────────
// An image-only page carries an Image XObject drawn with `Do` and no text
// operator, so text_run_count == 0 and has_text == false — the structural
// signature of a scanned page.

fn build_image_only_doc(pages: usize) -> Document {
    let mut doc = Document::with_version("1.7");
    let img_id = doc.add_object(Stream::new(
        dictionary! {
            "Type" => "XObject", "Subtype" => "Image",
            "Width" => 1, "Height" => 1,
            "ColorSpace" => "DeviceGray", "BitsPerComponent" => 8,
        },
        vec![0u8],
    ));
    let res_id = doc.add_object(dictionary! { "XObject" => dictionary! { "Im0" => img_id } });
    let mut kids: Vec<Object> = Vec::new();
    let mut pids = Vec::new();
    for _ in 0..pages {
        let content = lopdf::content::Content {
            operations: vec![
                lopdf::content::Operation::new("q", vec![]),
                lopdf::content::Operation::new(
                    "cm",
                    vec![
                        100.into(),
                        0.into(),
                        0.into(),
                        100.into(),
                        0.into(),
                        0.into(),
                    ],
                ),
                lopdf::content::Operation::new("Do", vec!["Im0".into()]),
                lopdf::content::Operation::new("Q", vec![]),
            ],
        };
        let cid = doc.add_object(Stream::new(dictionary! {}, content.encode().unwrap()));
        let pid = doc.add_object(dictionary! {
            "Type" => "Page",
            "MediaBox" => vec![0.into(), 0.into(), 612.into(), 792.into()],
            "Contents" => cid,
            "Resources" => res_id,
        });
        kids.push(pid.into());
        pids.push(pid);
    }
    let pages_id = doc.add_object(dictionary! {
        "Type" => "Pages", "Kids" => kids, "Count" => pages as i64,
    });
    for pid in &pids {
        doc.get_object_mut(*pid)
            .unwrap()
            .as_dict_mut()
            .unwrap()
            .set("Parent", pages_id);
    }
    let cat = doc.add_object(dictionary! { "Type" => "Catalog", "Pages" => pages_id });
    doc.trailer.set("Root", cat);
    doc
}

/// One born-digital text page + one image-only page (coverage 0.5).
fn build_mixed_doc() -> Document {
    let mut doc = Document::with_version("1.7");
    let font_id = doc.add_object(dictionary! {
        "Type" => "Font", "Subtype" => "Type1", "BaseFont" => "Helvetica",
    });
    let text_res = doc.add_object(dictionary! { "Font" => dictionary! { "F1" => font_id } });
    let img_id = doc.add_object(Stream::new(
        dictionary! {
            "Type" => "XObject", "Subtype" => "Image", "Width" => 1, "Height" => 1,
            "ColorSpace" => "DeviceGray", "BitsPerComponent" => 8,
        },
        vec![0u8],
    ));
    let img_res = doc.add_object(dictionary! { "XObject" => dictionary! { "Im0" => img_id } });

    let tc = lopdf::content::Content {
        operations: vec![
            lopdf::content::Operation::new("BT", vec![]),
            lopdf::content::Operation::new("Tf", vec!["F1".into(), 12.into()]),
            lopdf::content::Operation::new("Td", vec![72.into(), 720.into()]),
            lopdf::content::Operation::new(
                "Tj",
                vec![Object::string_literal("Born-digital page with real text.")],
            ),
            lopdf::content::Operation::new("ET", vec![]),
        ],
    };
    let tc_id = doc.add_object(Stream::new(dictionary! {}, tc.encode().unwrap()));
    let text_pid = doc.add_object(dictionary! {
        "Type" => "Page", "MediaBox" => vec![0.into(), 0.into(), 612.into(), 792.into()],
        "Contents" => tc_id, "Resources" => text_res,
    });

    let ic = lopdf::content::Content {
        operations: vec![
            lopdf::content::Operation::new("q", vec![]),
            lopdf::content::Operation::new(
                "cm",
                vec![
                    100.into(),
                    0.into(),
                    0.into(),
                    100.into(),
                    0.into(),
                    0.into(),
                ],
            ),
            lopdf::content::Operation::new("Do", vec!["Im0".into()]),
            lopdf::content::Operation::new("Q", vec![]),
        ],
    };
    let ic_id = doc.add_object(Stream::new(dictionary! {}, ic.encode().unwrap()));
    let img_pid = doc.add_object(dictionary! {
        "Type" => "Page", "MediaBox" => vec![0.into(), 0.into(), 612.into(), 792.into()],
        "Contents" => ic_id, "Resources" => img_res,
    });

    let pages_id = doc.add_object(dictionary! {
        "Type" => "Pages", "Kids" => vec![text_pid.into(), img_pid.into()], "Count" => 2,
    });
    for pid in [text_pid, img_pid] {
        doc.get_object_mut(pid)
            .unwrap()
            .as_dict_mut()
            .unwrap()
            .set("Parent", pages_id);
    }
    let cat = doc.add_object(dictionary! { "Type" => "Catalog", "Pages" => pages_id });
    doc.trailer.set("Root", cat);
    doc
}

#[test]
fn born_digital_scores_zero() {
    let path = fresh_fixture("scan-born-digital.pdf");
    let b = pdf_extract::extract_ingest(&path, 3).unwrap();
    assert_eq!(b.document.scan_score, 0.0);
    assert!(b.document.char_count > 0);
}

#[test]
fn image_only_pdf_scores_one() {
    let dir = std::env::temp_dir().join("pdf-extract-test");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("scanned.pdf");
    build_image_only_doc(3).save(&path).unwrap();

    let b = pdf_extract::extract_ingest(&path, 3).unwrap();
    assert_eq!(b.document.page_count, 3);
    assert_eq!(
        b.document.scan_score, 1.0,
        "3 image-only pages is a pure scan"
    );
    assert!(b.pages.iter().all(|p| !p.has_text));
    // The images were still inventoried — the score is about *text*, not images.
    assert!(!b.images.is_empty());
    // No real text: full_text is only the inter-page form feeds (whitespace).
    assert!(b.content.full_text.chars().all(char::is_whitespace));
    // And text_quality is NOT a reliable scan tell here — below the 500-char
    // floor it is null; above it, form-feed joins can even read as "plausible".
    assert!(b.document.text_quality.plausible.is_none());
}

#[test]
fn partial_scan_scores_between() {
    // One text page + one image page: a hard boolean would hide this, but the
    // score reflects that half the document is unextractable.
    let dir = std::env::temp_dir().join("pdf-extract-test");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("mixed.pdf");
    build_mixed_doc().save(&path).unwrap();

    let b = pdf_extract::extract_ingest(&path, 3).unwrap();
    assert_eq!(b.document.page_count, 2);
    assert!((b.document.scan_score - 0.5).abs() < 1e-9);
}

#[test]
fn empty_pdf_scores_zero() {
    // Zero pages: the score must stay 0.0 (page_count > 0 guard), so a
    // truncated/empty PDF is never mislabeled as a scan to route to OCR.
    let dir = std::env::temp_dir().join("pdf-extract-test");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("empty-ingest.pdf");
    let mut doc = Document::with_version("1.7");
    let pages_id = doc.add_object(dictionary! {
        "Type" => "Pages", "Kids" => Vec::<Object>::new(), "Count" => 0,
    });
    let cat = doc.add_object(dictionary! { "Type" => "Catalog", "Pages" => pages_id });
    doc.trailer.set("Root", cat);
    doc.save(&path).unwrap();

    let b = pdf_extract::extract_ingest(&path, 3).unwrap();
    assert_eq!(b.document.page_count, 0);
    assert_eq!(b.document.scan_score, 0.0);
}

#[test]
fn batch_manifest_surfaces_scan_score() {
    let root = std::env::temp_dir().join("pdf-extract-batch-scan");
    let _ = std::fs::remove_dir_all(&root);
    let input = root.join("in");
    std::fs::create_dir_all(&input).unwrap();
    build_fixture().save(input.join("text.pdf")).unwrap();
    build_image_only_doc(2)
        .save(input.join("scan.pdf"))
        .unwrap();

    let cfg = pdf_extract::batch::BatchConfig {
        worker_exe: std::path::PathBuf::from(env!("CARGO_BIN_EXE_pdf-extract")),
        input_dir: input,
        out_dir: root.join("out"),
        jobs: 2,
        timeout: std::time::Duration::from_secs(60),
        force: false,
        worker_flags: vec!["--ingest".into()],
        slice: false,
    };
    let s = pdf_extract::batch::run_batch(cfg).unwrap();
    assert_eq!((s.ok, s.failed), (2, 0));

    let manifest = std::fs::read_to_string(root.join("out/manifest.ndjson")).unwrap();
    let rows: Vec<serde_json::Value> = manifest
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect();
    let row = |needle: &str| {
        rows.iter()
            .find(|r| r["path"].as_str().unwrap().contains(needle))
            .unwrap()
            .clone()
    };

    let text = row("text.pdf");
    assert_eq!(text["scan_score"], serde_json::json!(0.0));

    let scan = row("scan.pdf");
    assert_eq!(scan["scan_score"], serde_json::json!(1.0));
}
