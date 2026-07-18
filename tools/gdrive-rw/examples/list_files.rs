//! List the 20 most recently modified files visible to the credential.
//!
//! Usage:
//!   GDRIVE_SA_KEY=/path/to/service-account.json cargo run --example list_files
//!
//! Note: a service account sees *its own* Drive plus anything shared with
//! its `client_email`. An empty listing usually means nothing has been
//! shared with the service account yet (see README, "Auth setup").

use gdrive_rw::{Authenticator, DriveClient, ListParams, ServiceAccountKey};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let key_path = std::env::var("GDRIVE_SA_KEY")
        .map_err(|_| "set GDRIVE_SA_KEY to the path of a service-account JSON key file")?;
    let key = ServiceAccountKey::from_file(&key_path).await?;
    println!("authenticating as {}", key.client_email);

    let client = DriveClient::new(Authenticator::service_account(key));

    let mut params = ListParams::query("trashed = false");
    params.page_size = Some(20);
    params.order_by = Some("modifiedTime desc".to_string());

    let page = client.list_files(&params).await?;
    if page.files.is_empty() {
        println!("no files visible to this credential");
    }
    for f in page.files {
        println!(
            "{:<44} {:<28} {:>12}  {}",
            f.id.as_deref().unwrap_or("-"),
            f.mime_type.as_deref().unwrap_or("-"),
            f.size.as_deref().unwrap_or("-"),
            f.name.as_deref().unwrap_or("-"),
        );
    }
    Ok(())
}
