use crate::auth::Authenticator;
use crate::error::{DriveError, Result};
use crate::models::{ApiErrorEnvelope, DriveFile, FileList};
use bytes::Bytes;
use futures_util::StreamExt;
use reqwest::header::{HeaderValue, CONTENT_LENGTH, CONTENT_RANGE, CONTENT_TYPE, LOCATION, RANGE, RETRY_AFTER};
use serde::Serialize;
use std::io::SeekFrom;
use std::path::Path;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncSeek, AsyncSeekExt, AsyncWriteExt};

/// Drive API v3 metadata endpoint base.
/// Reference: <https://developers.google.com/workspace/drive/api/reference/rest/v3>
pub const DEFAULT_API_BASE: &str = "https://www.googleapis.com/drive/v3";
/// Drive API v3 media-upload endpoint base.
/// Reference: <https://developers.google.com/workspace/drive/api/guides/manage-uploads>
pub const DEFAULT_UPLOAD_BASE: &str = "https://www.googleapis.com/upload/drive/v3";

/// Documented ceiling for simple/multipart uploads (5 MB); larger payloads
/// must use the resumable protocol.
pub const MULTIPART_MAX_BYTES: usize = 5 * 1024 * 1024;
/// Resumable chunks must be multiples of 256 KiB (except the final chunk).
pub const CHUNK_GRANULE: usize = 256 * 1024;
/// Default resumable chunk size (8 MiB = 32 granules).
pub const DEFAULT_CHUNK_SIZE: usize = 8 * 1024 * 1024;

/// Per-file fields requested by default (Drive v3 returns only what you ask for).
pub const FILE_FIELDS: &str =
    "id,name,mimeType,size,md5Checksum,parents,createdTime,modifiedTime,trashed,webViewLink";

fn default_list_fields() -> String {
    format!("nextPageToken,incompleteSearch,files({FILE_FIELDS})")
}

/// Escape a literal value for embedding in a Drive `q` search expression:
/// backslashes and single quotes must be backslash-escaped.
/// Reference: <https://developers.google.com/workspace/drive/api/guides/search-files>
pub fn escape_query_value(value: &str) -> String {
    value.replace('\\', "\\\\").replace('\'', "\\'")
}

/// Metadata sent when creating files (multipart or resumable initiation).
#[derive(Debug, Clone, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct UploadMetadata {
    /// File name to record in Drive.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    /// MIME type Drive should record for the file (may differ from the
    /// uploaded content type, e.g. to request conversion to a Google Doc).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mime_type: Option<String>,
    /// Destination folder id(s); empty means the credential's root ("My Drive").
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub parents: Vec<String>,
    /// Free-text description shown in the Drive UI.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
}

impl UploadMetadata {
    /// Start metadata for a file with the given display name.
    pub fn named(name: impl Into<String>) -> Self {
        Self {
            name: Some(name.into()),
            ..Self::default()
        }
    }

    /// Place the new file inside this folder ID.
    pub fn parent(mut self, folder_id: impl Into<String>) -> Self {
        self.parents.push(folder_id.into());
        self
    }

    /// Set the MIME type to record (see the field docs on `mime_type`).
    pub fn mime(mut self, mime_type: impl Into<String>) -> Self {
        self.mime_type = Some(mime_type.into());
        self
    }

    /// Set the free-text description.
    pub fn description(mut self, text: impl Into<String>) -> Self {
        self.description = Some(text.into());
        self
    }
}

/// Fields that `files.update` accepts in the request body via this crate.
/// `parents` is intentionally absent: Drive v3 changes parents through the
/// `addParents` / `removeParents` query parameters (see [`DriveClient::move_file`]).
#[derive(Debug, Clone, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct FilePatch {
    /// New display name.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    /// New description.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    /// New MIME type.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mime_type: Option<String>,
    /// Move to (`true`) or out of (`false`) the trash.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub trashed: Option<bool>,
}

/// Parameters for [`DriveClient::list_files`].
#[derive(Debug, Clone, Default)]
pub struct ListParams {
    /// Drive search expression, e.g. `name = 'report.pdf' and trashed = false`.
    /// Reference: <https://developers.google.com/workspace/drive/api/guides/search-files>
    pub q: Option<String>,
    /// 1..=1000; the API default is 100.
    pub page_size: Option<u32>,
    /// Continuation token from [`FileList::next_page_token`].
    pub page_token: Option<String>,
    /// e.g. `modifiedTime desc,name`.
    pub order_by: Option<String>,
    /// Override the `fields` projection; defaults to a projection matching [`DriveFile`].
    pub fields: Option<String>,
}

impl ListParams {
    /// Shorthand for params carrying only a `q` search expression.
    pub fn query(q: impl Into<String>) -> Self {
        Self {
            q: Some(q.into()),
            ..Self::default()
        }
    }
}

/// Builder for [`DriveClient`].
pub struct DriveClientBuilder {
    auth: Authenticator,
    api_base: String,
    upload_base: String,
    supports_all_drives: bool,
    max_retries: u32,
    http: Option<reqwest::Client>,
}

impl DriveClientBuilder {
    /// Override the metadata endpoint base (tests, proxies).
    pub fn api_base(mut self, base: impl Into<String>) -> Self {
        self.api_base = base.into();
        self
    }

    /// Override the upload endpoint base (tests, proxies).
    pub fn upload_base(mut self, base: impl Into<String>) -> Self {
        self.upload_base = base.into();
        self
    }

    /// Set both shared-drive flags (`supportsAllDrives`,
    /// `includeItemsFromAllDrives`) on every request. Off by default,
    /// matching the API default.
    pub fn supports_all_drives(mut self, enabled: bool) -> Self {
        self.supports_all_drives = enabled;
        self
    }

    /// Retries for transient failures (HTTP 408/429/5xx, connect/timeout).
    pub fn max_retries(mut self, retries: u32) -> Self {
        self.max_retries = retries;
        self
    }

    /// Supply a preconfigured `reqwest::Client` (proxies, timeouts, pools).
    pub fn http_client(mut self, client: reqwest::Client) -> Self {
        self.http = Some(client);
        self
    }

    /// Finalize the configuration into a ready [`DriveClient`].
    pub fn build(self) -> DriveClient {
        DriveClient {
            http: self.http.unwrap_or_default(),
            auth: self.auth,
            api_base: trim_trailing_slash(self.api_base),
            upload_base: trim_trailing_slash(self.upload_base),
            supports_all_drives: self.supports_all_drives,
            max_retries: self.max_retries,
        }
    }
}

fn trim_trailing_slash(mut s: String) -> String {
    while s.ends_with('/') {
        s.pop();
    }
    s
}

/// Async client for reading from and writing into Google Drive.
pub struct DriveClient {
    http: reqwest::Client,
    auth: Authenticator,
    api_base: String,
    upload_base: String,
    supports_all_drives: bool,
    max_retries: u32,
}

enum ProbeResult {
    /// Bytes `0..offset` are committed server-side; resume from `offset`.
    Committed(u64),
    /// The upload already finalized; the file resource is returned.
    Done(Box<DriveFile>),
}

impl DriveClient {
    /// Client with default Google endpoints and 3 retries.
    pub fn new(auth: Authenticator) -> Self {
        Self::builder(auth).build()
    }

    /// Start a [`DriveClientBuilder`] for non-default configuration.
    pub fn builder(auth: Authenticator) -> DriveClientBuilder {
        DriveClientBuilder {
            auth,
            api_base: DEFAULT_API_BASE.to_string(),
            upload_base: DEFAULT_UPLOAD_BASE.to_string(),
            supports_all_drives: false,
            max_retries: 3,
            http: None,
        }
    }

    fn common_params(&self, listing: bool) -> Vec<(&'static str, String)> {
        let mut params = Vec::new();
        if self.supports_all_drives {
            params.push(("supportsAllDrives", "true".to_string()));
            if listing {
                params.push(("includeItemsFromAllDrives", "true".to_string()));
            }
        }
        params
    }

    /// Build → send with bearer auth and bounded retries on transient failures.
    async fn send_with_retry<F>(&self, mut build: F) -> Result<reqwest::Response>
    where
        F: FnMut(&reqwest::Client) -> reqwest::RequestBuilder,
    {
        let mut attempt: u32 = 0;
        loop {
            let token = self.auth.access_token(&self.http).await?;
            let request = build(&self.http).bearer_auth(&token);
            match request.send().await {
                Ok(resp) => {
                    let status = resp.status().as_u16();
                    if is_retryable_status(status) && attempt < self.max_retries {
                        let delay = retry_delay(attempt, resp.headers().get(RETRY_AFTER));
                        tokio::time::sleep(delay).await;
                        attempt += 1;
                        continue;
                    }
                    return Ok(resp);
                }
                Err(err) => {
                    if attempt < self.max_retries && (err.is_connect() || err.is_timeout()) {
                        tokio::time::sleep(retry_delay(attempt, None)).await;
                        attempt += 1;
                        continue;
                    }
                    return Err(err.into());
                }
            }
        }
    }

    /// Map non-success responses to [`DriveError::Api`].
    async fn check(resp: reqwest::Response) -> Result<reqwest::Response> {
        if resp.status().is_success() {
            return Ok(resp);
        }
        Err(Self::api_error(resp).await)
    }

    async fn api_error(resp: reqwest::Response) -> DriveError {
        let status = resp.status().as_u16();
        let body = resp.text().await.unwrap_or_default();
        let message = serde_json::from_str::<ApiErrorEnvelope>(&body)
            .map(|env| env.error.message)
            .unwrap_or_else(|_| {
                let mut b = body;
                b.truncate(600);
                b
            });
        DriveError::Api { status, message }
    }

    // ------------------------------------------------------------------
    // Read side
    // ------------------------------------------------------------------

    /// One page of `files.list`.
    pub async fn list_files(&self, params: &ListParams) -> Result<FileList> {
        let url = format!("{}/files", self.api_base);
        let mut query = self.common_params(true);
        if let Some(q) = &params.q {
            query.push(("q", q.clone()));
        }
        if let Some(size) = params.page_size {
            query.push(("pageSize", size.to_string()));
        }
        if let Some(token) = &params.page_token {
            query.push(("pageToken", token.clone()));
        }
        if let Some(order) = &params.order_by {
            query.push(("orderBy", order.clone()));
        }
        query.push((
            "fields",
            params.fields.clone().unwrap_or_else(default_list_fields),
        ));
        let resp = self
            .send_with_retry(|c| c.get(&url).query(&query))
            .await?;
        Ok(Self::check(resp).await?.json().await?)
    }

    /// Follow `nextPageToken` until exhausted (hard cap: 1000 pages).
    pub async fn list_all(&self, q: Option<&str>) -> Result<Vec<DriveFile>> {
        let mut params = ListParams {
            q: q.map(str::to_string),
            page_size: Some(1000),
            ..ListParams::default()
        };
        let mut out = Vec::new();
        for _ in 0..1000 {
            let page = self.list_files(&params).await?;
            out.extend(page.files);
            match page.next_page_token {
                Some(token) => params.page_token = Some(token),
                None => return Ok(out),
            }
        }
        Ok(out)
    }

    /// `files.get` (metadata only).
    pub async fn get_metadata(&self, file_id: &str) -> Result<DriveFile> {
        let url = format!("{}/files/{}", self.api_base, file_id);
        let mut query = self.common_params(false);
        query.push(("fields", FILE_FIELDS.to_string()));
        let resp = self
            .send_with_retry(|c| c.get(&url).query(&query))
            .await?;
        Ok(Self::check(resp).await?.json().await?)
    }

    /// Download binary content (`files.get` with `alt=media`) into memory.
    ///
    /// Google Workspace documents (Docs/Sheets/Slides) have no binary content
    /// and must be exported instead — see [`DriveClient::export_bytes`].
    pub async fn download_bytes(&self, file_id: &str) -> Result<Bytes> {
        let resp = self.download_response(file_id).await?;
        Ok(resp.bytes().await?)
    }

    /// Stream a download to a local file without buffering it in memory.
    pub async fn download_to_path(&self, file_id: &str, path: impl AsRef<Path>) -> Result<u64> {
        let resp = self.download_response(file_id).await?;
        let mut stream = resp.bytes_stream();
        let mut file = tokio::fs::File::create(path).await?;
        let mut written: u64 = 0;
        while let Some(chunk) = stream.next().await {
            let chunk = chunk?;
            file.write_all(&chunk).await?;
            written += chunk.len() as u64;
        }
        file.flush().await?;
        Ok(written)
    }

    async fn download_response(&self, file_id: &str) -> Result<reqwest::Response> {
        let url = format!("{}/files/{}", self.api_base, file_id);
        let mut query = self.common_params(false);
        query.push(("alt", "media".to_string()));
        let resp = self
            .send_with_retry(|c| c.get(&url).query(&query))
            .await?;
        Self::check(resp).await
    }

    /// Export a Google Workspace document to `mime_type`
    /// (`files.export`; the API caps exported content at 10 MB).
    pub async fn export_bytes(&self, file_id: &str, mime_type: &str) -> Result<Bytes> {
        let url = format!("{}/files/{}/export", self.api_base, file_id);
        let query = [("mimeType", mime_type.to_string())];
        let resp = self
            .send_with_retry(|c| c.get(&url).query(&query))
            .await?;
        Ok(Self::check(resp).await?.bytes().await?)
    }

    // ------------------------------------------------------------------
    // Write side
    // ------------------------------------------------------------------

    /// Create a folder (`files.create`, metadata-only, folder MIME type).
    pub async fn create_folder(&self, name: &str, parent: Option<&str>) -> Result<DriveFile> {
        let mut meta = UploadMetadata::named(name).mime("application/vnd.google-apps.folder");
        if let Some(p) = parent {
            meta = meta.parent(p);
        }
        let url = format!("{}/files", self.api_base);
        let mut query = self.common_params(false);
        query.push(("fields", FILE_FIELDS.to_string()));
        let resp = self
            .send_with_retry(|c| c.post(&url).query(&query).json(&meta))
            .await?;
        Ok(Self::check(resp).await?.json().await?)
    }

    /// Create a file, choosing the transfer mode by size:
    /// multipart for payloads ≤ [`MULTIPART_MAX_BYTES`], resumable otherwise.
    pub async fn upload_bytes(
        &self,
        meta: &UploadMetadata,
        content_type: &str,
        data: Bytes,
    ) -> Result<DriveFile> {
        if data.len() <= MULTIPART_MAX_BYTES {
            self.upload_multipart(meta, content_type, data).await
        } else {
            let total = data.len() as u64;
            let cursor = std::io::Cursor::new(data);
            self.upload_resumable(meta, content_type, cursor, total, DEFAULT_CHUNK_SIZE)
                .await
        }
    }

    /// Create a file from a local path via the resumable protocol.
    pub async fn upload_path(
        &self,
        path: impl AsRef<Path>,
        meta: &UploadMetadata,
        content_type: &str,
    ) -> Result<DriveFile> {
        let file = tokio::fs::File::open(&path).await?;
        let total = file.metadata().await?.len();
        self.upload_resumable(meta, content_type, file, total, DEFAULT_CHUNK_SIZE)
            .await
    }

    /// Single-request `uploadType=multipart` create (metadata + content).
    /// Errors with [`DriveError::InvalidInput`] above [`MULTIPART_MAX_BYTES`].
    pub async fn upload_multipart(
        &self,
        meta: &UploadMetadata,
        content_type: &str,
        data: Bytes,
    ) -> Result<DriveFile> {
        if data.len() > MULTIPART_MAX_BYTES {
            return Err(DriveError::InvalidInput(format!(
                "multipart uploads are limited to {MULTIPART_MAX_BYTES} bytes; use upload_bytes/upload_resumable"
            )));
        }
        let meta_json = serde_json::to_vec(meta)?;
        let boundary = generate_boundary();
        let body = Bytes::from(build_multipart_related(
            &boundary,
            &meta_json,
            content_type,
            &data,
        ));
        let header_value = format!("multipart/related; boundary={boundary}");
        let url = format!("{}/files", self.upload_base);
        let mut query = self.common_params(false);
        query.push(("uploadType", "multipart".to_string()));
        query.push(("fields", FILE_FIELDS.to_string()));
        let resp = self
            .send_with_retry(|c| {
                c.post(&url)
                    .query(&query)
                    .header(CONTENT_TYPE, &header_value)
                    .body(body.clone())
            })
            .await?;
        Ok(Self::check(resp).await?.json().await?)
    }

    /// Replace the binary content of an existing file
    /// (`files.update` with `uploadType=media`).
    pub async fn update_content(
        &self,
        file_id: &str,
        content_type: &str,
        data: Bytes,
    ) -> Result<DriveFile> {
        let url = format!("{}/files/{}", self.upload_base, file_id);
        let mut query = self.common_params(false);
        query.push(("uploadType", "media".to_string()));
        query.push(("fields", FILE_FIELDS.to_string()));
        let content_type = content_type.to_string();
        let resp = self
            .send_with_retry(|c| {
                c.patch(&url)
                    .query(&query)
                    .header(CONTENT_TYPE, &content_type)
                    .body(data.clone())
            })
            .await?;
        Ok(Self::check(resp).await?.json().await?)
    }

    /// Patch metadata (`files.update`, JSON body). Parents cannot be patched
    /// this way — use [`DriveClient::move_file`].
    pub async fn update_metadata(&self, file_id: &str, patch: &FilePatch) -> Result<DriveFile> {
        let url = format!("{}/files/{}", self.api_base, file_id);
        let mut query = self.common_params(false);
        query.push(("fields", FILE_FIELDS.to_string()));
        let resp = self
            .send_with_retry(|c| c.patch(&url).query(&query).json(patch))
            .await?;
        Ok(Self::check(resp).await?.json().await?)
    }

    /// Re-parent a file via the `addParents` / `removeParents` query parameters.
    pub async fn move_file(
        &self,
        file_id: &str,
        add_parent: Option<&str>,
        remove_parent: Option<&str>,
    ) -> Result<DriveFile> {
        if add_parent.is_none() && remove_parent.is_none() {
            return Err(DriveError::InvalidInput(
                "move_file requires add_parent and/or remove_parent".into(),
            ));
        }
        let url = format!("{}/files/{}", self.api_base, file_id);
        let mut query = self.common_params(false);
        if let Some(p) = add_parent {
            query.push(("addParents", p.to_string()));
        }
        if let Some(p) = remove_parent {
            query.push(("removeParents", p.to_string()));
        }
        query.push(("fields", FILE_FIELDS.to_string()));
        let resp = self
            .send_with_retry(|c| c.patch(&url).query(&query).json(&serde_json::json!({})))
            .await?;
        Ok(Self::check(resp).await?.json().await?)
    }

    /// Permanently delete a file (`files.delete`; bypasses the trash).
    pub async fn delete_file(&self, file_id: &str) -> Result<()> {
        let url = format!("{}/files/{}", self.api_base, file_id);
        let query = self.common_params(false);
        let resp = self
            .send_with_retry(|c| c.delete(&url).query(&query))
            .await?;
        Self::check(resp).await?;
        Ok(())
    }

    // ------------------------------------------------------------------
    // Resumable upload protocol
    // ------------------------------------------------------------------

    /// Create a file with `uploadType=resumable`, streaming `total_len` bytes
    /// from `reader` in chunks. `chunk_size` is rounded up to a multiple of
    /// [`CHUNK_GRANULE`] (256 KiB), as the protocol requires for every chunk
    /// except the last. Interrupted chunks are retried by probing the session
    /// for the committed offset and resuming, per the documented procedure.
    pub async fn upload_resumable<R>(
        &self,
        meta: &UploadMetadata,
        content_type: &str,
        mut reader: R,
        total_len: u64,
        chunk_size: usize,
    ) -> Result<DriveFile>
    where
        R: AsyncRead + AsyncSeek + Unpin,
    {
        let chunk_size = round_up_to_granule(chunk_size);
        let session = self
            .initiate_resumable(meta, content_type, total_len)
            .await?;

        if total_len == 0 {
            return match self.probe_session(&session, 0).await? {
                ProbeResult::Done(file) => Ok(*file),
                ProbeResult::Committed(_) => Err(DriveError::ResumableProtocol(
                    "empty upload did not finalize".into(),
                )),
            };
        }

        let mut buffer = vec![0u8; chunk_size];
        let mut offset: u64 = 0;
        let mut stalls: u32 = 0;

        while offset < total_len {
            let this_len = std::cmp::min(chunk_size as u64, total_len - offset) as usize;
            reader.seek(SeekFrom::Start(offset)).await?;
            reader.read_exact(&mut buffer[..this_len]).await?;
            let range_header = format!(
                "bytes {}-{}/{}",
                offset,
                offset + this_len as u64 - 1,
                total_len
            );
            let body = Bytes::copy_from_slice(&buffer[..this_len]);

            let outcome = self
                .http
                .put(&session)
                .header(CONTENT_LENGTH, this_len)
                .header(CONTENT_RANGE, &range_header)
                .body(body)
                .send()
                .await;

            let next_offset = match outcome {
                Ok(resp) if resp.status().as_u16() == 308 => {
                    parse_range_end(resp.headers().get(RANGE))
                        .map(|end| end + 1)
                        .unwrap_or(0)
                }
                Ok(resp) if resp.status().is_success() => {
                    return Ok(resp.json().await?);
                }
                Ok(resp) if is_retryable_status(resp.status().as_u16()) => {
                    let delay = retry_delay(stalls, resp.headers().get(RETRY_AFTER));
                    tokio::time::sleep(delay).await;
                    match self.probe_session(&session, total_len).await? {
                        ProbeResult::Done(file) => return Ok(*file),
                        ProbeResult::Committed(committed) => committed,
                    }
                }
                Ok(resp) => return Err(Self::api_error(resp).await),
                Err(err) if err.is_connect() || err.is_timeout() || err.is_body() => {
                    tokio::time::sleep(retry_delay(stalls, None)).await;
                    match self.probe_session(&session, total_len).await? {
                        ProbeResult::Done(file) => return Ok(*file),
                        ProbeResult::Committed(committed) => committed,
                    }
                }
                Err(err) => return Err(err.into()),
            };

            if next_offset > offset {
                offset = next_offset;
                stalls = 0;
            } else {
                stalls += 1;
                if stalls > self.max_retries {
                    return Err(DriveError::ResumableProtocol(format!(
                        "no progress past offset {offset} after {stalls} attempts"
                    )));
                }
                offset = next_offset.min(offset);
            }
        }

        // All bytes sent but no 200/201 observed (e.g. final 308 raced a drop):
        // ask the session for the terminal state.
        match self.probe_session(&session, total_len).await? {
            ProbeResult::Done(file) => Ok(*file),
            ProbeResult::Committed(committed) => Err(DriveError::ResumableProtocol(format!(
                "session reports only {committed}/{total_len} bytes committed after final chunk"
            ))),
        }
    }

    async fn initiate_resumable(
        &self,
        meta: &UploadMetadata,
        content_type: &str,
        total_len: u64,
    ) -> Result<String> {
        let url = format!("{}/files", self.upload_base);
        let mut query = self.common_params(false);
        query.push(("uploadType", "resumable".to_string()));
        query.push(("fields", FILE_FIELDS.to_string()));
        let meta_json = Bytes::from(serde_json::to_vec(meta)?);
        let content_type = content_type.to_string();
        let total = total_len.to_string();
        let resp = self
            .send_with_retry(|c| {
                c.post(&url)
                    .query(&query)
                    .header(CONTENT_TYPE, "application/json; charset=UTF-8")
                    .header("X-Upload-Content-Type", &content_type)
                    .header("X-Upload-Content-Length", &total)
                    .body(meta_json.clone())
            })
            .await?;
        let resp = Self::check(resp).await?;
        resp.headers()
            .get(LOCATION)
            .and_then(|v| v.to_str().ok())
            .map(str::to_string)
            .ok_or_else(|| {
                DriveError::ResumableProtocol(
                    "initiation response is missing the Location header".into(),
                )
            })
    }

    /// Ask the session how many bytes are committed
    /// (`PUT` with `Content-Range: bytes */total` and an empty body).
    async fn probe_session(&self, session: &str, total_len: u64) -> Result<ProbeResult> {
        let resp = self
            .http
            .put(session)
            .header(CONTENT_LENGTH, 0)
            .header(CONTENT_RANGE, format!("bytes */{total_len}"))
            .send()
            .await?;
        let status = resp.status().as_u16();
        if status == 308 {
            let committed = parse_range_end(resp.headers().get(RANGE))
                .map(|end| end + 1)
                .unwrap_or(0);
            Ok(ProbeResult::Committed(committed))
        } else if resp.status().is_success() {
            Ok(ProbeResult::Done(Box::new(resp.json().await?)))
        } else {
            Err(Self::api_error(resp).await)
        }
    }
}

// ----------------------------------------------------------------------
// Helpers
// ----------------------------------------------------------------------

fn is_retryable_status(status: u16) -> bool {
    matches!(status, 408 | 429 | 500 | 502 | 503 | 504)
}

fn retry_delay(attempt: u32, retry_after: Option<&HeaderValue>) -> Duration {
    if let Some(seconds) = retry_after
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.trim().parse::<u64>().ok())
    {
        return Duration::from_secs(seconds.min(30));
    }
    let millis = 250u64.saturating_mul(1u64 << attempt.min(5));
    Duration::from_millis(millis.min(8_000))
}

/// Parse the end offset out of `Range: bytes=0-<end>`.
fn parse_range_end(header: Option<&HeaderValue>) -> Option<u64> {
    let value = header?.to_str().ok()?;
    let spec = value.trim().strip_prefix("bytes=")?;
    let (_, end) = spec.split_once('-')?;
    end.trim().parse().ok()
}

fn round_up_to_granule(size: usize) -> usize {
    let size = size.max(CHUNK_GRANULE);
    size.div_ceil(CHUNK_GRANULE) * CHUNK_GRANULE
}

fn generate_boundary() -> String {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    format!("gdrive_rw_{:x}_{:x}", nanos, std::process::id())
}

/// Assemble a `multipart/related` body: JSON metadata part + content part.
fn build_multipart_related(
    boundary: &str,
    meta_json: &[u8],
    content_type: &str,
    data: &[u8],
) -> Vec<u8> {
    let mut body = Vec::with_capacity(meta_json.len() + data.len() + 256);
    body.extend_from_slice(
        format!("--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n").as_bytes(),
    );
    body.extend_from_slice(meta_json);
    body.extend_from_slice(
        format!("\r\n--{boundary}\r\nContent-Type: {content_type}\r\n\r\n").as_bytes(),
    );
    body.extend_from_slice(data);
    body.extend_from_slice(format!("\r\n--{boundary}--\r\n").as_bytes());
    body
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn range_end_parses() {
        let hv = HeaderValue::from_static("bytes=0-262143");
        assert_eq!(parse_range_end(Some(&hv)), Some(262_143));
        let bad = HeaderValue::from_static("garbage");
        assert_eq!(parse_range_end(Some(&bad)), None);
        assert_eq!(parse_range_end(None), None);
    }

    #[test]
    fn chunk_rounding_respects_granule() {
        assert_eq!(round_up_to_granule(1), CHUNK_GRANULE);
        assert_eq!(round_up_to_granule(CHUNK_GRANULE), CHUNK_GRANULE);
        assert_eq!(round_up_to_granule(CHUNK_GRANULE + 1), 2 * CHUNK_GRANULE);
        assert_eq!(round_up_to_granule(DEFAULT_CHUNK_SIZE), DEFAULT_CHUNK_SIZE);
    }

    #[test]
    fn query_escaping_matches_drive_rules() {
        assert_eq!(escape_query_value("it's"), "it\\'s");
        assert_eq!(escape_query_value("a\\b"), "a\\\\b");
        assert_eq!(escape_query_value("plain"), "plain");
    }

    #[test]
    fn multipart_body_layout() {
        let body = build_multipart_related("B", br#"{"name":"x"}"#, "text/plain", b"hello");
        let text = String::from_utf8(body).unwrap();
        assert!(text.starts_with("--B\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"));
        assert!(text.contains("{\"name\":\"x\"}\r\n--B\r\nContent-Type: text/plain\r\n\r\nhello"));
        assert!(text.ends_with("\r\n--B--\r\n"));
    }

    #[test]
    fn retry_delay_honors_retry_after() {
        let hv = HeaderValue::from_static("2");
        assert_eq!(retry_delay(0, Some(&hv)), Duration::from_secs(2));
        assert_eq!(retry_delay(0, None), Duration::from_millis(250));
        assert_eq!(retry_delay(3, None), Duration::from_millis(2000));
    }
}
