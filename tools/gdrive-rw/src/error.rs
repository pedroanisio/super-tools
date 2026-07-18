use thiserror::Error;

/// Unified error type for all `gdrive-rw` operations.
#[derive(Debug, Error)]
pub enum DriveError {
    /// Network / TLS / protocol-level failure from the HTTP client.
    #[error("HTTP transport error: {0}")]
    Transport(#[from] reqwest::Error),

    /// The Drive API answered with a non-success HTTP status.
    /// `message` is taken from the JSON error envelope when present,
    /// otherwise from the (truncated) raw body.
    #[error("Google API error (HTTP {status}): {message}")]
    Api {
        /// HTTP status code returned by the API.
        status: u16,
        /// Error message from the JSON envelope or the truncated raw body.
        message: String,
    },

    /// Failure while obtaining or refreshing an access token.
    #[error("authentication error: {0}")]
    Auth(String),

    /// Local filesystem / stream error.
    #[error("I/O error: {0}")]
    Io(#[from] std::io::Error),

    /// (De)serialization failure.
    #[error("JSON error: {0}")]
    Json(#[from] serde_json::Error),

    /// Caller-supplied input rejected before any request was sent.
    #[error("invalid input: {0}")]
    InvalidInput(String),

    /// The resumable-upload session violated the documented protocol
    /// (e.g. missing `Location` header, no progress after retries).
    #[error("resumable upload protocol error: {0}")]
    ResumableProtocol(String),
}

/// Crate-wide result alias.
pub type Result<T> = std::result::Result<T, DriveError>;
