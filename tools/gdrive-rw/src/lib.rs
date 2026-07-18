//! # gdrive-rw
//!
//! A small, auditable async client for reading from and writing to
//! Google Drive via the Drive API v3.
//!
//! ## Capabilities
//! - **Auth**: service-account JWT-bearer grant (RS256), OAuth refresh-token
//!   grant, or a static token you supply. Tokens are cached and refreshed
//!   with a 60 s expiry skew.
//! - **Read**: list/search files (with pagination), fetch metadata, download
//!   binary content (to memory or streamed to disk), export Google-native
//!   documents (Docs/Sheets/Slides) to a concrete MIME type.
//! - **Write**: create folders, upload files (multipart ≤ 5 MB, resumable
//!   above — chunked in 256 KiB multiples with interruption recovery),
//!   replace file content, patch metadata, move between folders, delete.
//!
//! ## Example
//! ```no_run
//! use gdrive_rw::{Authenticator, DriveClient, ListParams, UploadMetadata};
//!
//! # async fn run() -> gdrive_rw::Result<()> {
//! let key = gdrive_rw::ServiceAccountKey::from_file("sa.json").await?;
//! let client = DriveClient::new(Authenticator::service_account(key));
//!
//! // Write
//! let meta = UploadMetadata::named("notes.txt");
//! let file = client
//!     .upload_bytes(&meta, "text/plain", bytes::Bytes::from_static(b"hello"))
//!     .await?;
//!
//! // Read
//! let bytes = client.download_bytes(file.id.as_deref().unwrap()).await?;
//! assert_eq!(&bytes[..], b"hello");
//!
//! // Search
//! let q = format!(
//!     "name = '{}' and trashed = false",
//!     gdrive_rw::escape_query_value("notes.txt")
//! );
//! let page = client.list_files(&ListParams::query(q)).await?;
//! println!("{} match(es)", page.files.len());
//! # Ok(())
//! # }
//! ```
//!
//! The API and upload endpoints are overridable via
//! [`DriveClient::builder`], which is how the integration tests exercise the
//! full HTTP protocol against a local mock server.

#![forbid(unsafe_code)]
#![warn(missing_docs)]

mod auth;
mod client;
mod error;
mod models;

pub use auth::{
    Authenticator, ServiceAccountKey, DEFAULT_TOKEN_URI, SCOPE_DRIVE, SCOPE_DRIVE_FILE,
    SCOPE_DRIVE_READONLY,
};
pub use client::{
    escape_query_value, DriveClient, DriveClientBuilder, FilePatch, ListParams, UploadMetadata,
    CHUNK_GRANULE, DEFAULT_API_BASE, DEFAULT_CHUNK_SIZE, DEFAULT_UPLOAD_BASE, MULTIPART_MAX_BYTES,
};
pub use error::{DriveError, Result};
pub use models::{DriveFile, FileList};
