//! Full write → read → update → delete round trip against real Google Drive.
//!
//! Usage:
//!   GDRIVE_SA_KEY=/path/to/sa.json [GDRIVE_PARENT=<folder-id>] \
//!       cargo run --example roundtrip
//!
//! With a service account, set GDRIVE_PARENT to a folder that was shared
//! (Editor role) with the service account's client_email; otherwise the file
//! lands in the service account's own, invisible-to-you Drive.

use bytes::Bytes;
use gdrive_rw::{Authenticator, DriveClient, ServiceAccountKey, UploadMetadata};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let key_path = std::env::var("GDRIVE_SA_KEY")
        .map_err(|_| "set GDRIVE_SA_KEY to the path of a service-account JSON key file")?;
    let key = ServiceAccountKey::from_file(&key_path).await?;
    let client = DriveClient::new(Authenticator::service_account(key));

    // 1. Write
    let mut meta = UploadMetadata::named("gdrive-rw-roundtrip.txt");
    if let Ok(parent) = std::env::var("GDRIVE_PARENT") {
        meta = meta.parent(parent);
    }
    let original = Bytes::from_static(b"round trip v1\n");
    let file = client
        .upload_bytes(&meta, "text/plain", original.clone())
        .await?;
    let id = file.id.clone().ok_or("upload returned no file id")?;
    println!("created  {id} ({})", file.name.as_deref().unwrap_or("?"));

    // 2. Read back and verify byte-for-byte
    let fetched = client.download_bytes(&id).await?;
    assert_eq!(fetched, original, "downloaded bytes differ from uploaded");
    println!("verified {} bytes", fetched.len());

    // 3. Update content in place
    let v2 = Bytes::from_static(b"round trip v2 - updated\n");
    client.update_content(&id, "text/plain", v2.clone()).await?;
    let fetched2 = client.download_bytes(&id).await?;
    assert_eq!(fetched2, v2, "updated bytes differ");
    println!("updated  {} bytes", fetched2.len());

    // 4. Clean up
    client.delete_file(&id).await?;
    println!("deleted  {id}");
    Ok(())
}
