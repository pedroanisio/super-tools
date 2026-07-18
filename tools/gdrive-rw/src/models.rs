use serde::{Deserialize, Serialize};

/// Subset of the Drive v3 `File` resource used by this crate.
///
/// Reference: <https://developers.google.com/workspace/drive/api/reference/rest/v3/files>
///
/// Notes:
/// * Drive v3 only returns the fields you request via the `fields` query
///   parameter; anything not requested deserializes to `None` / empty.
/// * `size` is an int64 transmitted as a JSON *string* by the API, so it is
///   kept as `Option<String>` here; use [`DriveFile::size_bytes`] for a
///   parsed value.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct DriveFile {
    /// Server-assigned file id.
    pub id: Option<String>,
    /// Display name.
    pub name: Option<String>,
    /// MIME type; folders are `application/vnd.google-apps.folder`.
    pub mime_type: Option<String>,
    /// Parent folder ids (v3 files have at most one).
    pub parents: Vec<String>,
    /// Size in bytes, serialized by the API as a decimal string.
    pub size: Option<String>,
    /// MD5 of the binary content; absent for Google-native documents.
    pub md5_checksum: Option<String>,
    /// RFC 3339 creation timestamp.
    pub created_time: Option<String>,
    /// RFC 3339 last-modification timestamp.
    pub modified_time: Option<String>,
    /// Whether the file sits in the trash.
    pub trashed: Option<bool>,
    /// Browser link for opening the file.
    pub web_view_link: Option<String>,
}

impl DriveFile {
    /// `size` parsed to bytes, when the field was requested and present.
    pub fn size_bytes(&self) -> Option<u64> {
        self.size.as_deref().and_then(|s| s.parse().ok())
    }
}

/// Result page of `files.list`.
///
/// Reference: <https://developers.google.com/workspace/drive/api/reference/rest/v3/files/list>
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct FileList {
    /// The files on this page.
    pub files: Vec<DriveFile>,
    /// Pass back as `page_token` to fetch the next page; `None` on the last page.
    pub next_page_token: Option<String>,
    /// `true` means the corpus was too large to search completely.
    pub incomplete_search: Option<bool>,
}

/// Standard Google API error envelope: `{"error": {"code": ..., "message": ...}}`.
#[derive(Debug, Deserialize)]
pub(crate) struct ApiErrorEnvelope {
    pub(crate) error: ApiErrorBody,
}

#[derive(Debug, Deserialize)]
pub(crate) struct ApiErrorBody {
    #[allow(dead_code)]
    pub(crate) code: Option<i64>,
    pub(crate) message: String,
}
