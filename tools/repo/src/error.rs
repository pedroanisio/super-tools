//! Typed errors for `repo`'s built-in operations.
//!
//! Built-in commands do filesystem and subprocess work whose failures were
//! previously signalled with `Result<(), ()>` (information-losing) or ad-hoc
//! `Result<_, String>` messages. [`RepoError`] gives those paths a single typed
//! error whose `Display` renders the same operator-facing message. Callers at
//! the command boundary print `{err}` on stderr and map to a non-zero exit code.

use std::path::Path;
use thiserror::Error;

/// An error from a built-in operation (filesystem, fix command, resource lookup).
#[derive(Debug, Error)]
pub enum RepoError {
    /// A filesystem operation failed; `context` names the attempted action and path.
    #[error("{context}: {source}")]
    Io {
        /// What was being attempted, e.g. `write /repo/.repo/skills.toml`.
        context: String,
        /// The underlying I/O error.
        #[source]
        source: std::io::Error,
    },

    /// A referenced resource was not recognized or does not exist.
    #[error("{0}")]
    NotFound(String),

    /// A resource already exists and would be overwritten.
    #[error("{0} already exists (not overwriting)")]
    AlreadyExists(String),

    /// A fix or subprocess command failed.
    #[error("{0}")]
    Command(String),
}

impl RepoError {
    /// Build an [`RepoError::Io`] annotating `path` with the attempted `action`
    /// (e.g. `RepoError::io("write", &path, err)`).
    #[must_use]
    pub fn io(action: &str, path: &Path, source: std::io::Error) -> Self {
        Self::Io {
            context: format!("{action} {}", path.display()),
            source,
        }
    }
}
