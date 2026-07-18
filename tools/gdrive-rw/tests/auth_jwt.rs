//! Service-account flow test: a real RSA-2048 key signs the assertion, a
//! mock token endpoint receives the RFC 7523 JWT-bearer grant, and the
//! decoded JWT is checked claim by claim. Also verifies token caching
//! (one token round-trip for two API calls).

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine as _;
use rsa::pkcs8::{EncodePrivateKey, LineEnding};
use rsa::RsaPrivateKey;
use wiremock::matchers::{header, method, path};
use wiremock::{Mock, MockServer, ResponseTemplate};

use gdrive_rw::{Authenticator, DriveClient, ListParams, ServiceAccountKey, SCOPE_DRIVE};

/// Matcher: the form body carries the JWT-bearer grant type.
struct FormHasJwtBearerGrant;

impl wiremock::Match for FormHasJwtBearerGrant {
    fn matches(&self, request: &wiremock::Request) -> bool {
        let body = String::from_utf8_lossy(&request.body);
        body.contains("grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer")
            && body.contains("assertion=")
    }
}

#[tokio::test]
async fn service_account_signs_valid_jwt_and_caches_token() {
    // 1. A real RSA key (test-only; generated fresh each run).
    let private_key =
        RsaPrivateKey::new(&mut rand::thread_rng(), 2048).expect("RSA key generation");
    let pem = private_key
        .to_pkcs8_pem(LineEnding::LF)
        .expect("PKCS#8 PEM encoding");

    let server = MockServer::start().await;
    let token_uri = format!("{}/token", server.uri());

    // 2. Mock token endpoint: exactly one round-trip expected.
    Mock::given(method("POST"))
        .and(path("/token"))
        .and(FormHasJwtBearerGrant)
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
            "access_token": "at-123",
            "expires_in": 3600,
            "token_type": "Bearer"
        })))
        .expect(1)
        .mount(&server)
        .await;

    // 3. Drive endpoint: must carry the token issued above; two calls expected.
    Mock::given(method("GET"))
        .and(path("/drive/v3/files"))
        .and(header("authorization", "Bearer at-123"))
        .respond_with(
            ResponseTemplate::new(200).set_body_json(serde_json::json!({ "files": [] })),
        )
        .expect(2)
        .mount(&server)
        .await;

    let sa = ServiceAccountKey {
        client_email: "bot@example.iam.gserviceaccount.com".to_string(),
        private_key: pem.to_string(),
        private_key_id: Some("kid-1".to_string()),
        token_uri: Some(token_uri.clone()),
    };
    let auth = Authenticator::service_account(sa);
    let client = DriveClient::builder(auth)
        .api_base(format!("{}/drive/v3", server.uri()))
        .upload_base(format!("{}/upload/drive/v3", server.uri()))
        .build();

    // 4. Two API calls; the cached token must be reused for the second.
    let q = ListParams::query("trashed = false");
    client.list_files(&q).await.expect("first list call");
    client.list_files(&q).await.expect("second list call");

    // 5. Pull the recorded token request and verify the JWT end to end.
    let requests = server
        .received_requests()
        .await
        .expect("request recording enabled");
    let token_reqs: Vec<_> = requests
        .iter()
        .filter(|r| r.url.path() == "/token")
        .collect();
    assert_eq!(token_reqs.len(), 1, "token endpoint hit exactly once");

    let body = String::from_utf8(token_reqs[0].body.clone()).expect("utf-8 form body");
    let assertion = body
        .split('&')
        .find_map(|kv| kv.strip_prefix("assertion="))
        .expect("assertion parameter present");

    let parts: Vec<&str> = assertion.split('.').collect();
    assert_eq!(parts.len(), 3, "JWT must have header.claims.signature");

    let header_json: serde_json::Value =
        serde_json::from_slice(&URL_SAFE_NO_PAD.decode(parts[0]).expect("header b64"))
            .expect("header json");
    assert_eq!(header_json["alg"], "RS256");
    assert_eq!(header_json["kid"], "kid-1");

    let claims: serde_json::Value =
        serde_json::from_slice(&URL_SAFE_NO_PAD.decode(parts[1]).expect("claims b64"))
            .expect("claims json");
    assert_eq!(claims["iss"], "bot@example.iam.gserviceaccount.com");
    assert_eq!(claims["aud"], token_uri.as_str());
    assert_eq!(claims["scope"], SCOPE_DRIVE);
    let iat = claims["iat"].as_u64().expect("iat");
    let exp = claims["exp"].as_u64().expect("exp");
    assert!(exp > iat, "exp must be after iat");
    assert_eq!(exp - iat, 3600, "Google caps assertion lifetime at 1 h");
    assert!(claims.get("sub").is_none(), "no delegation requested");

    // Signature is 256 bytes for RSA-2048.
    let sig = URL_SAFE_NO_PAD.decode(parts[2]).expect("signature b64");
    assert_eq!(sig.len(), 256);
}

#[tokio::test]
async fn token_endpoint_error_is_reported_as_auth_error() {
    let private_key =
        RsaPrivateKey::new(&mut rand::thread_rng(), 2048).expect("RSA key generation");
    let pem = private_key
        .to_pkcs8_pem(LineEnding::LF)
        .expect("PKCS#8 PEM encoding");

    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/token"))
        .respond_with(ResponseTemplate::new(400).set_body_json(serde_json::json!({
            "error": "invalid_grant",
            "error_description": "Invalid JWT signature."
        })))
        .mount(&server)
        .await;

    let sa = ServiceAccountKey {
        client_email: "bot@example.iam.gserviceaccount.com".to_string(),
        private_key: pem.to_string(),
        private_key_id: None,
        token_uri: Some(format!("{}/token", server.uri())),
    };
    let client = DriveClient::builder(Authenticator::service_account(sa))
        .api_base(format!("{}/drive/v3", server.uri()))
        .build();

    let err = client
        .list_files(&ListParams::default())
        .await
        .unwrap_err();
    match err {
        gdrive_rw::DriveError::Auth(msg) => {
            assert!(msg.contains("400"), "status surfaced: {msg}");
            assert!(msg.contains("invalid_grant"), "body surfaced: {msg}");
        }
        other => panic!("expected Auth error, got: {other:?}"),
    }
}
