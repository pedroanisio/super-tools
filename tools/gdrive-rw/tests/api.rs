//! Integration tests against a local mock server (wiremock).
//!
//! These verify the crate's HTTP behavior — endpoints, query parameters,
//! auth headers, multipart body layout, and the resumable-upload protocol
//! including recovery from a 503 mid-transfer. They do not (and cannot)
//! prove Google's production endpoints accept the requests; see the README
//! "Verification" section.

use bytes::Bytes;
use std::sync::atomic::{AtomicUsize, Ordering};
use wiremock::matchers::{header, method, path, query_param};
use wiremock::{Mock, MockServer, Request, Respond, ResponseTemplate};

use gdrive_rw::{
    Authenticator, DriveClient, ListParams, UploadMetadata, CHUNK_GRANULE, MULTIPART_MAX_BYTES,
};

fn client_for(server: &MockServer) -> DriveClient {
    DriveClient::builder(Authenticator::static_token("test-token"))
        .api_base(format!("{}/drive/v3", server.uri()))
        .upload_base(format!("{}/upload/drive/v3", server.uri()))
        .max_retries(3)
        .build()
}

/// Matcher: the raw request body contains the given byte substring.
struct BodyContains(&'static [u8]);

impl wiremock::Match for BodyContains {
    fn matches(&self, request: &Request) -> bool {
        request
            .body
            .windows(self.0.len().max(1))
            .any(|w| w == self.0)
    }
}

#[tokio::test]
async fn list_sends_bearer_and_query() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/drive/v3/files"))
        .and(header("authorization", "Bearer test-token"))
        .and(query_param("q", "trashed = false"))
        .and(query_param("pageSize", "7"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
            "files": [
                {"id": "f1", "name": "a.txt", "mimeType": "text/plain", "size": "5"},
                {"id": "f2", "name": "b.txt", "mimeType": "text/plain"}
            ],
            "nextPageToken": null
        })))
        .expect(1)
        .mount(&server)
        .await;

    let client = client_for(&server);
    let mut params = ListParams::query("trashed = false");
    params.page_size = Some(7);
    let page = client
        .list_files(&params)
        .await
        .expect("list should succeed");

    assert_eq!(page.files.len(), 2);
    assert_eq!(page.files[0].id.as_deref(), Some("f1"));
    assert_eq!(page.files[0].size_bytes(), Some(5));
    assert!(page.next_page_token.is_none());
}

#[tokio::test]
async fn download_uses_alt_media() {
    let server = MockServer::start().await;
    let payload: &[u8] = b"binary\x00content";
    Mock::given(method("GET"))
        .and(path("/drive/v3/files/f42"))
        .and(query_param("alt", "media"))
        .and(header("authorization", "Bearer test-token"))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(payload))
        .expect(1)
        .mount(&server)
        .await;

    let client = client_for(&server);
    let bytes = client.download_bytes("f42").await.expect("download");
    assert_eq!(&bytes[..], payload);
}

#[tokio::test]
async fn api_error_is_surfaced_with_status_and_message() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/drive/v3/files/missing"))
        .respond_with(ResponseTemplate::new(404).set_body_json(serde_json::json!({
            "error": {"code": 404, "message": "File not found: missing."}
        })))
        .mount(&server)
        .await;

    let client = client_for(&server);
    let err = client.get_metadata("missing").await.unwrap_err();
    match err {
        gdrive_rw::DriveError::Api { status, message } => {
            assert_eq!(status, 404);
            assert!(message.contains("File not found"), "message: {message}");
        }
        other => panic!("expected Api error, got: {other:?}"),
    }
}

#[tokio::test]
async fn multipart_upload_carries_metadata_and_content() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/upload/drive/v3/files"))
        .and(query_param("uploadType", "multipart"))
        .and(header("authorization", "Bearer test-token"))
        // metadata part (JSON) and media part (raw bytes) must both be present
        .and(BodyContains(br#""name":"hello.txt""#))
        .and(BodyContains(b"hello drive"))
        .and(BodyContains(b"Content-Type: text/plain"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
            "id": "new-id", "name": "hello.txt", "mimeType": "text/plain"
        })))
        .expect(1)
        .mount(&server)
        .await;

    let client = client_for(&server);
    let meta = UploadMetadata::named("hello.txt").parent("folder-1");
    let file = client
        .upload_bytes(&meta, "text/plain", Bytes::from_static(b"hello drive"))
        .await
        .expect("multipart upload");
    assert_eq!(file.id.as_deref(), Some("new-id"));
}

#[tokio::test]
async fn multipart_rejects_oversize_payload() {
    let server = MockServer::start().await; // no mocks: the call must not reach HTTP
    let client = client_for(&server);
    let meta = UploadMetadata::named("big.bin");
    let data = Bytes::from(vec![0u8; MULTIPART_MAX_BYTES + 1]);
    let err = client
        .upload_multipart(&meta, "application/octet-stream", data)
        .await
        .unwrap_err();
    assert!(matches!(err, gdrive_rw::DriveError::InvalidInput(_)));
}

/// Scripted resumable session for a 600 000-byte upload in 256 KiB chunks:
///   chunk 1 (bytes 0-262143)      -> 308, committed 0-262143
///   chunk 2 (bytes 262144-524287) -> 503 on the first attempt (server hiccup)
///   probe   (bytes */600000)      -> 308, still committed only 0-262143
///   chunk 2 retry                 -> 308, committed 0-524287
///   chunk 3 (bytes 524288-599999) -> 200 + file resource
struct ResumableScript {
    chunk2_attempts: AtomicUsize,
    total: u64,
}

impl Respond for ResumableScript {
    fn respond(&self, request: &Request) -> ResponseTemplate {
        let content_range = request
            .headers
            .get("content-range")
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .to_string();
        let expect_len = |lo: u64, hi: u64| (hi - lo + 1) as usize;

        match content_range.as_str() {
            r if r == format!("bytes */{}", self.total) => {
                ResponseTemplate::new(308).insert_header("Range", "bytes=0-262143")
            }
            "bytes 0-262143/600000" => {
                if request.body.len() != expect_len(0, 262_143) {
                    return ResponseTemplate::new(400).set_body_string("bad chunk 1 length");
                }
                ResponseTemplate::new(308).insert_header("Range", "bytes=0-262143")
            }
            "bytes 262144-524287/600000" => {
                if request.body.len() != expect_len(262_144, 524_287) {
                    return ResponseTemplate::new(400).set_body_string("bad chunk 2 length");
                }
                if self.chunk2_attempts.fetch_add(1, Ordering::SeqCst) == 0 {
                    ResponseTemplate::new(503).set_body_string("transient")
                } else {
                    ResponseTemplate::new(308).insert_header("Range", "bytes=0-524287")
                }
            }
            "bytes 524288-599999/600000" => {
                if request.body.len() != expect_len(524_288, 599_999) {
                    return ResponseTemplate::new(400).set_body_string("bad final chunk length");
                }
                ResponseTemplate::new(200).set_body_json(serde_json::json!({
                    "id": "resumed-id", "name": "big.bin",
                    "mimeType": "application/octet-stream", "size": "600000"
                }))
            }
            other => ResponseTemplate::new(400)
                .set_body_string(format!("unexpected Content-Range: {other}")),
        }
    }
}

#[tokio::test]
async fn resumable_upload_recovers_from_interruption() {
    let server = MockServer::start().await;
    let total: u64 = 600_000;

    // Session initiation: metadata JSON in, session URI out via Location.
    Mock::given(method("POST"))
        .and(path("/upload/drive/v3/files"))
        .and(query_param("uploadType", "resumable"))
        .and(header("authorization", "Bearer test-token"))
        .and(header("x-upload-content-type", "application/octet-stream"))
        .and(header("x-upload-content-length", "600000"))
        .and(BodyContains(br#""name":"big.bin""#))
        .respond_with(ResponseTemplate::new(200).insert_header(
            "Location",
            format!("{}/resumable-session", server.uri()).as_str(),
        ))
        .expect(1)
        .mount(&server)
        .await;

    // Chunk traffic: session URI is pre-authorized, keyed on Content-Range.
    Mock::given(method("PUT"))
        .and(path("/resumable-session"))
        .respond_with(ResumableScript {
            chunk2_attempts: AtomicUsize::new(0),
            total,
        })
        .mount(&server)
        .await;

    let payload: Vec<u8> = (0..total).map(|i| (i % 251) as u8).collect();
    let client = client_for(&server);
    let meta = UploadMetadata::named("big.bin");
    let file = client
        .upload_resumable(
            &meta,
            "application/octet-stream",
            std::io::Cursor::new(Bytes::from(payload)),
            total,
            CHUNK_GRANULE, // force 3 chunks
        )
        .await
        .expect("resumable upload should recover from the 503");

    assert_eq!(file.id.as_deref(), Some("resumed-id"));
    assert_eq!(file.size_bytes(), Some(600_000));
}

#[tokio::test]
async fn transient_500_on_metadata_is_retried() {
    let server = MockServer::start().await;

    // First response 500, then 200 — send_with_retry must absorb the first.
    struct FlakyOnce(AtomicUsize);
    impl Respond for FlakyOnce {
        fn respond(&self, _: &Request) -> ResponseTemplate {
            if self.0.fetch_add(1, Ordering::SeqCst) == 0 {
                ResponseTemplate::new(500).set_body_string("boom")
            } else {
                ResponseTemplate::new(200).set_body_json(serde_json::json!({
                    "id": "f9", "name": "meta.txt"
                }))
            }
        }
    }

    Mock::given(method("GET"))
        .and(path("/drive/v3/files/f9"))
        .respond_with(FlakyOnce(AtomicUsize::new(0)))
        .expect(2)
        .mount(&server)
        .await;

    let client = client_for(&server);
    let file = client.get_metadata("f9").await.expect("retry then succeed");
    assert_eq!(file.id.as_deref(), Some("f9"));
}
