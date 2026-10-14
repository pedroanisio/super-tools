---
title: "gdrive-rw — read/write Google Drive from Rust"
version: 0.1.0
date: 2026-07-16
disclaimer: >
  No information in this document should be taken for granted. Any statement
  or premise not backed by an explicit logical definition or a verifiable
  reference (see the References section) may be invalid, erroneous, or a
  hallucination. Behavioral claims about Google's production API are backed
  by the cited official documentation and by mocked protocol tests, not by
  live calls from the build environment (see Verification). Validate against
  your own Google Cloud project before relying on this crate.
references_policy: >
  Facts about the Drive API protocol carry citations to Google's official
  documentation and to RFC 7523. Anything without a citation is a design
  choice of this crate, verifiable directly in the source.
---

# gdrive-rw

Part of [super-tools](../../README.md).

A small, auditable async Rust client for reading from and writing to
Google Drive (Drive API v3), built on `reqwest` + `rustls`.

## Should you use this or an existing crate?

Evaluate the established options first; calibrated comparison:

| Option | Nature | Trade-off |
|---|---|---|
| `google-drive3` + `yup-oauth2` | Auto-generated from Google's API spec; long-lived | Complete API surface, but generated code is verbose and harder to audit |
| `google-drive` (Oxide) | Hand-maintained client | Broad coverage; heavier dependency set |
| **`gdrive-rw` (this crate)** | Hand-written, ~1.3 kLOC | Small auditable surface covering the common read/write paths only |

If you need permissions management, revisions, comments, changes feeds, or
Team Drive administration, use `google-drive3`. This crate deliberately
covers only: list/search, metadata, download, export, folder creation,
multipart and resumable upload, content update, metadata patch, move,
delete.

## Auth setup

Two supported credentials (plus static tokens for tests):

**Service account** (server-to-server, no user consent):

1. Google Cloud console → IAM & Admin → Service Accounts → create → Keys →
   add JSON key. Enable the Drive API for the project.
2. **Critical caveat:** a service account is its own Google identity with
   its own (initially empty) Drive. It does *not* see your files. Either
   share a folder with the service account's `client_email` (Editor role),
   or use a shared drive, or configure domain-wide delegation and call
   `.with_subject("user@yourdomain.com")` to impersonate a Workspace user.
3. The crate then signs an RS256 JWT and exchanges it at the token endpoint
   using the `urn:ietf:params:oauth:grant-type:jwt-bearer` grant
   (RFC 7523; see References 4–5).

```rust
use gdrive_rw::{Authenticator, DriveClient, ServiceAccountKey};

let key = ServiceAccountKey::from_file("sa.json").await?;
let client = DriveClient::new(Authenticator::service_account(key));
```

**Refresh token** (act as a real user): obtain a refresh token once with any
standard OAuth tool (this crate does not run the interactive consent flow),
then:

```rust
let auth = Authenticator::refresh_token(client_id, client_secret, refresh_token);
let client = DriveClient::new(auth);
```

## Quickstart

```rust
use bytes::Bytes;
use gdrive_rw::{escape_query_value, ListParams, UploadMetadata};

// Write (≤ 5 MB goes multipart; larger goes resumable automatically)
let meta = UploadMetadata::named("report.csv").parent("FOLDER_ID");
let file = client.upload_bytes(&meta, "text/csv", Bytes::from(data)).await?;

// Read
let bytes = client.download_bytes(file.id.as_deref().unwrap()).await?;

// Large file from disk (resumable, chunked, interruption-safe)
let f = client.upload_path("backup.tar.gz", &meta, "application/gzip").await?;

// Search (values escaped per Drive query grammar)
let q = format!("name = '{}' and trashed = false", escape_query_value(name));
let page = client.list_files(&ListParams::query(q)).await?;

// Export a Google Doc to PDF
let pdf = client.export_bytes(doc_id, "application/pdf").await?;

// Update, move, delete
client.update_content(&id, "text/csv", Bytes::from(v2)).await?;
client.move_file(&id, Some("NEW_PARENT"), Some("OLD_PARENT")).await?;
client.delete_file(&id).await?;
```

Runnable programs: `examples/list_files.rs`, `examples/roundtrip.rs`
(both need `GDRIVE_SA_KEY` pointing at a key file; `roundtrip` also reads
an optional `GDRIVE_PARENT` folder id).

## Command-line tool

The crate ships a `gdrive-rw` binary (`src/bin/gdrive-rw.rs`). The repository
launcher `bin/gdrive-rw` runs `target/release/gdrive-rw`, building it with
`cargo build --release` first if it does not exist yet (it does not rebuild a
stale binary). `bin/gdrive-rw -h` or `--help` shows the manpage
(`st-man gdrive-rw`); the binary itself prints its usage for `-h`, `--help`
or `help`.

<!-- readme-example: skip: synopsis, not a command -->
```sh
gdrive-rw <command> [options]
```

Data (JSON metadata, downloaded or exported bytes, ids) goes to stdout;
diagnostics, including which credential was used, go to stderr. JSON is
pretty-printed.

| Command | Arguments and flags | Output |
|---|---|---|
| `list` | `[-q`/`--query EXPR] [--all] [--page-size N] [--order-by S]` | JSON array of files. Without `--all`, one page only (the API's default page size unless `--page-size` is given). `--all` follows every page at page size 1000 and ignores `--page-size` and `--order-by`. `EXPR` uses the Drive search grammar. |
| `meta` | `<file-id>` | File metadata as JSON. |
| `download` | `<file-id> [-o`/`--output PATH]` | Raw bytes to stdout; with `-o`, writes `PATH` and prints the path. |
| `export` | `<file-id> --mime MIME [-o`/`--output PATH]` | Exports a Google-native file to `MIME` (required); output as for `download`. |
| `upload` | `<local-path> [--name N] [--parent ID] [--mime M]` | Creates a file and prints its JSON. `--name` defaults to the file's basename, `--mime` to `application/octet-stream`. Always uses the resumable protocol, whatever the size. |
| `update` | `<file-id> <local-path> [--mime M]` | Replaces the file's content in one `uploadType=media` request (the file is read into memory) and prints its JSON. `--mime` defaults to `application/octet-stream`. |
| `mkdir` | `<name> [--parent ID]` | Creates a folder and prints its JSON. |
| `mv` | `<file-id> [--to NEW_PARENT] [--from OLD_PARENT]` | Re-parents a file and prints its JSON. At least one of `--to` and `--from` is required. |
| `patch` | `<file-id> [--name N] [--description D] [--mime M] [--trashed true\|false]` | Patches metadata and prints the JSON. |
| `rm` | `<file-id>` | Permanently deletes the file (not a move to trash) and prints the id. |

### Credentials

The binary reads credentials from the environment. The first complete set
wins, in this order:

| Variable | Meaning |
|---|---|
| `GDRIVE_SA_KEY` | Path to a service-account JSON key. Checked first. |
| `GDRIVE_SUBJECT` | With `GDRIVE_SA_KEY` only: the Workspace user to impersonate through domain-wide delegation. |
| `GDRIVE_CLIENT_ID` | OAuth client id. Used only when all three refresh-token variables are set. |
| `GDRIVE_CLIENT_SECRET` | OAuth client secret. |
| `GDRIVE_REFRESH_TOKEN` | OAuth refresh token. |
| `GDRIVE_TOKEN` | A fixed access token, used when neither of the above is configured. It is not refreshed. |

With none of these set, the command fails as a usage error.

### Exit status

`0` on success; `1` on a runtime or API error (including an unreadable key
or local file); `2` on bad usage, missing credentials, or when run with no
arguments (usage goes to stderr).

## Protocol limits encoded in this crate

Definitions below are constraints of Google's protocol, not preferences
(References 1–3):

- Multipart (single-request) uploads: content ≤ **5 MB**
  (`MULTIPART_MAX_BYTES`); above that, `upload_bytes` switches to the
  resumable protocol automatically.
- Resumable chunks must be sized in multiples of **256 KiB** except the
  final chunk (`CHUNK_GRANULE`); requested chunk sizes are rounded up.
- Interrupted chunk transfers are recovered by querying the session with
  `Content-Range: bytes */TOTAL` and resuming from the committed offset
  reported back (HTTP 308 + `Range` header).
- Exports of Google-native files are capped by Google at 10 MB of exported
  content.
- Retries: HTTP 408/429/5xx and connect/timeout errors retry with
  exponential backoff, honoring `Retry-After` (cap 30 s), up to
  `max_retries` (default 3).

## Design notes

- `#![forbid(unsafe_code)]`; TLS via `rustls` (no OpenSSL linkage).
- API and upload base URLs are overridable on the builder — that is what
  makes the full HTTP protocol testable against a local mock server.
- Tokens are cached behind a `tokio::sync::Mutex` and refreshed 60 s before
  expiry.
- `supports_all_drives(true)` adds the shared-drive query parameters to
  every call.
- Toolchain note: the crate's own code targets `rust-version = 1.75`. On a
  current toolchain (≥ 1.85) dependencies resolve freshly with no action.
  The bundled `Cargo.lock` pins a few transitive crates (`quinn-proto`,
  `time`, `wiremock`, `hyper-rustls`, `indexmap`, `zeroize`, `base64ct`,
  `idna_adapter`, `cpufeatures`-adjacent) to versions whose manifests still
  parse under Cargo 1.75; delete the lockfile if you are on a modern
  toolchain and want the latest patch releases.

## Verification — what is and is not proven

Proven here (`cargo test`, offline):

- Unit tests: query escaping, chunk-size rounding, multipart body layout,
  `Range` header parsing, `Retry-After` handling.
- Mocked integration tests (wiremock): bearer headers and query parameters
  on list/download; multipart body carries both metadata JSON and content;
  resumable flow initiates a session, uploads 3 chunks, absorbs a mid-flow
  HTTP 503, probes the session, resumes at the committed offset, and
  finishes; token endpoint receives a well-formed RFC 7523 JWT-bearer grant
  whose decoded header/claims are asserted field by field; token caching
  (one token round-trip across two API calls); API errors surface status +
  message; transient 500s are retried.

**Not proven here:** behavior against Google's production endpoints. The
build environment for this crate has no network route to `googleapis.com`,
so no live call was made. The mocked flows follow the cited documentation,
but you should run `examples/roundtrip.rs` with your own credentials before
depending on the crate.

## Next steps (not implemented)

Permissions API, revisions, changes feed, `files.copy`, streaming download
as `AsyncRead`, and automatic shared-drive pagination beyond the 1000-page
guard in `list_all`.

## References

1. Upload file data (simple/multipart/resumable protocol, 5 MB rule,
   256 KiB chunk rule, 308 + `Range` recovery):
   <https://developers.google.com/workspace/drive/api/guides/manage-uploads>
2. Files resource / methods reference:
   <https://developers.google.com/workspace/drive/api/reference/rest/v3/files>
3. Search query grammar (escaping rules used by `escape_query_value`):
   <https://developers.google.com/workspace/drive/api/guides/search-files>
4. Service-account OAuth 2.0 flow (JWT claims, token endpoint, delegation):
   <https://developers.google.com/identity/protocols/oauth2/service-account>
5. RFC 7523 — JWT profile for OAuth 2.0 client authentication and
   authorization grants: <https://www.rfc-editor.org/rfc/rfc7523>

## License

MIT OR Apache-2.0.
