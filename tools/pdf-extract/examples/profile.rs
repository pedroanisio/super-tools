use std::time::Instant;
fn main() {
    let path = std::env::args().nth(1).unwrap();
    let t = Instant::now();
    let doc = lopdf::Document::load(&path).unwrap();
    println!("load: {:?}", t.elapsed());
    let pages: Vec<(u32, lopdf::ObjectId)> = doc.get_pages().into_iter().collect();
    let t = Instant::now();
    let mut ops = 0usize;
    for (_, id) in &pages {
        let bytes = doc.get_page_content(*id);
        if let Ok(c) = lopdf::content::Content::decode(&bytes) {
            ops += c.operations.len();
        }
    }
    println!("decode+count all pages: {:?} ({ops} ops)", t.elapsed());
    let t = Instant::now();
    let sample: Vec<u32> = pages.iter().map(|(n, _)| *n).take(20).collect();
    for n in &sample {
        let _ = doc.extract_text(&[*n]);
    }
    println!(
        "extract_text per-page x20: {:?}  -> est full: {:?}",
        t.elapsed(),
        t.elapsed() * (pages.len() as u32 / 20)
    );
    let t = Instant::now();
    let all: Vec<u32> = pages.iter().map(|(n, _)| *n).collect();
    let _ = doc.extract_text(&all);
    println!("extract_text single-call all pages: {:?}", t.elapsed());
}
