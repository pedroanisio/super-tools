use crate::error::{DriveError, Result};
use serde::{Deserialize, Serialize};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::sync::Mutex;

/// Google's OAuth 2.0 token endpoint.
/// Reference: <https://developers.google.com/identity/protocols/oauth2/service-account>
pub const DEFAULT_TOKEN_URI: &str = "https://oauth2.googleapis.com/token";

/// Full read/write access to all of the caller's Drive files.
pub const SCOPE_DRIVE: &str = "https://www.googleapis.com/auth/drive";
/// Access restricted to files created or opened with this app.
pub const SCOPE_DRIVE_FILE: &str = "https://www.googleapis.com/auth/drive.file";
/// Read-only access.
pub const SCOPE_DRIVE_READONLY: &str = "https://www.googleapis.com/auth/drive.readonly";

/// Refresh this long before the reported expiry, to absorb clock skew and latency.
const EXPIRY_SKEW: Duration = Duration::from_secs(60);
/// Assertion lifetime. Google caps service-account JWT lifetimes at 1 hour.
const JWT_LIFETIME_SECS: u64 = 3600;

/// The fields of a Google service-account JSON key file that this crate uses.
/// Create/download one from IAM & Admin → Service Accounts → Keys.
#[derive(Debug, Clone, Deserialize)]
pub struct ServiceAccountKey {
    /// The service account's e-mail identity (`...@...iam.gserviceaccount.com`).
    pub client_email: String,
    /// PEM-encoded RSA private key (`-----BEGIN PRIVATE KEY-----` ...).
    pub private_key: String,
    /// Key id; becomes the JWT `kid` header when present.
    #[serde(default)]
    pub private_key_id: Option<String>,
    /// Token endpoint; the key file normally carries `https://oauth2.googleapis.com/token`.
    #[serde(default)]
    pub token_uri: Option<String>,
}

impl ServiceAccountKey {
    /// Parse a key from the JSON text of the downloaded key file.
    pub fn from_json_str(json: &str) -> Result<Self> {
        Ok(serde_json::from_str(json)?)
    }

    /// Read and parse a key file from disk.
    pub async fn from_file(path: impl AsRef<std::path::Path>) -> Result<Self> {
        let data = tokio::fs::read_to_string(path).await?;
        Self::from_json_str(&data)
    }
}

enum Credential {
    /// RFC 7523 JWT-bearer grant signed with the service account's RSA key.
    ServiceAccount { key: ServiceAccountKey },
    /// Long-lived refresh token obtained elsewhere (installed-app / web flow).
    RefreshToken {
        client_id: String,
        client_secret: String,
        refresh_token: String,
    },
    /// Fixed bearer token; no refresh. Intended for tests and short scripts.
    Static { token: String },
}

/// Produces and caches OAuth 2.0 access tokens for [`crate::DriveClient`].
pub struct Authenticator {
    credential: Credential,
    token_uri: String,
    scope: String,
    /// Domain-wide delegation: impersonate this user (adds the `sub` claim).
    subject: Option<String>,
    cache: Mutex<Option<CachedToken>>,
}

struct CachedToken {
    token: String,
    expires_at: SystemTime,
}

#[derive(Deserialize)]
struct TokenResponse {
    access_token: String,
    #[serde(default)]
    expires_in: Option<u64>,
}

#[derive(Serialize)]
struct JwtClaims<'a> {
    iss: &'a str,
    scope: &'a str,
    aud: &'a str,
    iat: u64,
    exp: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    sub: Option<&'a str>,
}

impl Authenticator {
    /// Authenticate as a service account (server-to-server, no user consent).
    ///
    /// Default scope is [`SCOPE_DRIVE`]; narrow it with [`Authenticator::with_scope`].
    pub fn service_account(key: ServiceAccountKey) -> Self {
        let token_uri = key
            .token_uri
            .clone()
            .unwrap_or_else(|| DEFAULT_TOKEN_URI.to_string());
        Self {
            credential: Credential::ServiceAccount { key },
            token_uri,
            scope: SCOPE_DRIVE.to_string(),
            subject: None,
            cache: Mutex::new(None),
        }
    }

    /// Authenticate with an OAuth refresh token previously issued to a user.
    /// This crate does not run the interactive consent flow; obtain the
    /// refresh token with any standard OAuth tool and pass it here.
    pub fn refresh_token(
        client_id: impl Into<String>,
        client_secret: impl Into<String>,
        refresh_token: impl Into<String>,
    ) -> Self {
        Self {
            credential: Credential::RefreshToken {
                client_id: client_id.into(),
                client_secret: client_secret.into(),
                refresh_token: refresh_token.into(),
            },
            token_uri: DEFAULT_TOKEN_URI.to_string(),
            scope: SCOPE_DRIVE.to_string(),
            subject: None,
            cache: Mutex::new(None),
        }
    }

    /// Use a fixed access token as-is (no refresh). Mainly for tests.
    pub fn static_token(token: impl Into<String>) -> Self {
        Self {
            credential: Credential::Static {
                token: token.into(),
            },
            token_uri: DEFAULT_TOKEN_URI.to_string(),
            scope: SCOPE_DRIVE.to_string(),
            subject: None,
            cache: Mutex::new(None),
        }
    }

    /// Replace the OAuth scope (service-account flow only affects the JWT;
    /// refresh-token scope is fixed at consent time by Google).
    pub fn with_scope(mut self, scope: impl Into<String>) -> Self {
        self.scope = scope.into();
        self
    }

    /// Override the token endpoint (tests, private endpoints).
    pub fn with_token_uri(mut self, uri: impl Into<String>) -> Self {
        self.token_uri = uri.into();
        self
    }

    /// Domain-wide delegation: act on behalf of `user_email`.
    /// Requires the delegation to be configured in the Workspace admin console.
    pub fn with_subject(mut self, user_email: impl Into<String>) -> Self {
        self.subject = Some(user_email.into());
        self
    }

    /// Return a valid access token, refreshing (and caching) as needed.
    pub(crate) async fn access_token(&self, http: &reqwest::Client) -> Result<String> {
        if let Credential::Static { token } = &self.credential {
            return Ok(token.clone());
        }
        {
            let guard = self.cache.lock().await;
            if let Some(cached) = guard.as_ref() {
                if SystemTime::now() + EXPIRY_SKEW < cached.expires_at {
                    return Ok(cached.token.clone());
                }
            }
        }
        let (token, ttl_secs) = self.fetch_token(http).await?;
        let mut guard = self.cache.lock().await;
        *guard = Some(CachedToken {
            token: token.clone(),
            expires_at: SystemTime::now() + Duration::from_secs(ttl_secs),
        });
        Ok(token)
    }

    async fn fetch_token(&self, http: &reqwest::Client) -> Result<(String, u64)> {
        match &self.credential {
            Credential::Static { token } => Ok((token.clone(), u64::from(u32::MAX))),
            Credential::ServiceAccount { key } => {
                let assertion = self.sign_assertion(key)?;
                let form = [
                    ("grant_type", "urn:ietf:params:oauth:grant-type:jwt-bearer"),
                    ("assertion", assertion.as_str()),
                ];
                let resp = http.post(&self.token_uri).form(&form).send().await?;
                Self::parse_token_response(resp).await
            }
            Credential::RefreshToken {
                client_id,
                client_secret,
                refresh_token,
            } => {
                let form = [
                    ("grant_type", "refresh_token"),
                    ("client_id", client_id.as_str()),
                    ("client_secret", client_secret.as_str()),
                    ("refresh_token", refresh_token.as_str()),
                ];
                let resp = http.post(&self.token_uri).form(&form).send().await?;
                Self::parse_token_response(resp).await
            }
        }
    }

    fn sign_assertion(&self, key: &ServiceAccountKey) -> Result<String> {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|_| DriveError::Auth("system clock is before the UNIX epoch".into()))?
            .as_secs();
        let claims = JwtClaims {
            iss: &key.client_email,
            scope: &self.scope,
            aud: &self.token_uri,
            iat: now,
            exp: now + JWT_LIFETIME_SECS,
            sub: self.subject.as_deref(),
        };
        let mut header = jsonwebtoken::Header::new(jsonwebtoken::Algorithm::RS256);
        header.kid = key.private_key_id.clone();
        let enc_key = jsonwebtoken::EncodingKey::from_rsa_pem(key.private_key.as_bytes())
            .map_err(|e| DriveError::Auth(format!("invalid service-account private key: {e}")))?;
        jsonwebtoken::encode(&header, &claims, &enc_key)
            .map_err(|e| DriveError::Auth(format!("failed to sign JWT assertion: {e}")))
    }

    async fn parse_token_response(resp: reqwest::Response) -> Result<(String, u64)> {
        let status = resp.status();
        let body = resp.text().await.unwrap_or_default();
        if !status.is_success() {
            let mut msg = body;
            msg.truncate(600);
            return Err(DriveError::Auth(format!(
                "token endpoint returned HTTP {}: {}",
                status.as_u16(),
                msg
            )));
        }
        let parsed: TokenResponse = serde_json::from_str(&body)
            .map_err(|e| DriveError::Auth(format!("malformed token response: {e}")))?;
        Ok((parsed.access_token, parsed.expires_in.unwrap_or(3600)))
    }
}
