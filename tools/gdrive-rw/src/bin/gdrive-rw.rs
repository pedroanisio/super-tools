//! CLI for gdrive-rw — read/write Google Drive (Drive API v3).
//!
//! Data (JSON metadata, downloaded/exported bytes, ids) goes to stdout;
//! diagnostics to stderr. Exit: 0 ok, 1 runtime/API error, 2 bad usage.
//! Credentials come from the environment (see USAGE / the MANPAGE).

use std::io::Write;
use std::path::Path;
use std::process::ExitCode;

use bytes::Bytes;
use gdrive_rw::{
    Authenticator, DriveClient, DriveError, FilePatch, ListParams, ServiceAccountKey,
    UploadMetadata,
};

const USAGE: &str = "\
gdrive-rw — read/write Google Drive (Drive API v3)

USAGE:
    gdrive-rw <command> [options]

COMMANDS:
    list [-q EXPR] [--all] [--page-size N] [--order-by S]     list/search files (JSON array)
    meta <file-id>                                            file metadata (JSON)
    download <file-id> [-o PATH]                              download content (stdout if no -o)
    export <file-id> --mime MIME [-o PATH]                    export a Google-native doc
    upload <local-path> [--name N] [--parent ID] [--mime M]   create a file (JSON)
    update <file-id> <local-path> [--mime M]                  replace file content (JSON)
    mkdir <name> [--parent ID]                                create a folder (JSON)
    mv <file-id> [--to NEW_PARENT] [--from OLD_PARENT]        re-parent a file (JSON)
    patch <file-id> [--name N] [--description D] [--mime M] [--trashed BOOL]   patch metadata (JSON)
    rm <file-id>                                              permanently delete

AUTH (via environment; first match wins):
    GDRIVE_SA_KEY=/path/to/service-account.json   service account (recommended)
    GDRIVE_SUBJECT=user@domain.com                impersonate via domain-wide delegation
  or a refresh token:
    GDRIVE_CLIENT_ID / GDRIVE_CLIENT_SECRET / GDRIVE_REFRESH_TOKEN
  or a fixed access token:
    GDRIVE_TOKEN=ya29....
";

enum Fail {
    Usage(String),
    Runtime(String),
}

fn rt(e: DriveError) -> Fail {
    Fail::Runtime(e.to_string())
}

fn need(it: &mut impl Iterator<Item = String>, flag: &str) -> Result<String, Fail> {
    it.next()
        .ok_or_else(|| Fail::Usage(format!("{flag} needs a value")))
}

fn print_json<T: serde::Serialize>(v: &T) -> Result<(), Fail> {
    let s = serde_json::to_string_pretty(v).map_err(|e| Fail::Runtime(e.to_string()))?;
    println!("{s}");
    Ok(())
}

/// Write bytes to `path` (and echo the path), or to stdout if `path` is None.
fn emit_bytes(bytes: &[u8], path: Option<&str>) -> Result<(), Fail> {
    match path {
        Some(p) => {
            std::fs::write(p, bytes).map_err(|e| Fail::Runtime(format!("writing {p}: {e}")))?;
            println!("{p}");
        }
        None => {
            std::io::stdout()
                .write_all(bytes)
                .map_err(|e| Fail::Runtime(e.to_string()))?;
        }
    }
    Ok(())
}

async fn build_client() -> Result<DriveClient, Fail> {
    if let Ok(path) = std::env::var("GDRIVE_SA_KEY") {
        let key = ServiceAccountKey::from_file(&path)
            .await
            .map_err(|e| Fail::Runtime(format!("loading GDRIVE_SA_KEY ({path}): {e}")))?;
        eprintln!("gdrive-rw: auth as service account {}", key.client_email);
        let mut auth = Authenticator::service_account(key);
        if let Ok(subject) = std::env::var("GDRIVE_SUBJECT") {
            auth = auth.with_subject(subject);
        }
        return Ok(DriveClient::new(auth));
    }
    if let (Ok(id), Ok(secret), Ok(token)) = (
        std::env::var("GDRIVE_CLIENT_ID"),
        std::env::var("GDRIVE_CLIENT_SECRET"),
        std::env::var("GDRIVE_REFRESH_TOKEN"),
    ) {
        eprintln!("gdrive-rw: auth via refresh token");
        return Ok(DriveClient::new(Authenticator::refresh_token(
            id, secret, token,
        )));
    }
    if let Ok(token) = std::env::var("GDRIVE_TOKEN") {
        eprintln!("gdrive-rw: auth via static token");
        return Ok(DriveClient::new(Authenticator::static_token(token)));
    }
    Err(Fail::Usage(
        "no credentials: set GDRIVE_SA_KEY, or \
         GDRIVE_CLIENT_ID/GDRIVE_CLIENT_SECRET/GDRIVE_REFRESH_TOKEN, or GDRIVE_TOKEN"
            .into(),
    ))
}

fn one_positional(pos: &[String], cmd: &str, what: &str) -> Result<String, Fail> {
    match pos {
        [a] => Ok(a.clone()),
        [] => Err(Fail::Usage(format!("{cmd}: missing {what}"))),
        _ => Err(Fail::Usage(format!("{cmd}: too many arguments"))),
    }
}

async fn cmd_list(args: Vec<String>) -> Result<ExitCode, Fail> {
    let (mut q, mut all, mut page_size, mut order_by) = (None, false, None, None);
    let mut it = args.into_iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "-q" | "--query" => q = Some(need(&mut it, "-q")?),
            "--all" => all = true,
            "--page-size" => {
                page_size = Some(
                    need(&mut it, "--page-size")?
                        .parse()
                        .map_err(|_| Fail::Usage("--page-size needs a number".into()))?,
                )
            }
            "--order-by" => order_by = Some(need(&mut it, "--order-by")?),
            other => return Err(Fail::Usage(format!("list: unexpected argument {other}"))),
        }
    }
    let client = build_client().await?;
    if all {
        let files = client.list_all(q.as_deref()).await.map_err(rt)?;
        print_json(&files)?;
    } else {
        let params = ListParams {
            q,
            page_size,
            order_by,
            ..ListParams::default()
        };
        let page = client.list_files(&params).await.map_err(rt)?;
        print_json(&page.files)?;
    }
    Ok(ExitCode::SUCCESS)
}

async fn cmd_meta(args: Vec<String>) -> Result<ExitCode, Fail> {
    let id = one_positional(&args, "meta", "<file-id>")?;
    let file = build_client().await?.get_metadata(&id).await.map_err(rt)?;
    print_json(&file)?;
    Ok(ExitCode::SUCCESS)
}

async fn cmd_download(args: Vec<String>) -> Result<ExitCode, Fail> {
    let (mut pos, mut out) = (Vec::new(), None);
    let mut it = args.into_iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "-o" | "--output" => out = Some(need(&mut it, "-o")?),
            other => pos.push(other.to_string()),
        }
    }
    let id = one_positional(&pos, "download", "<file-id>")?;
    let bytes = build_client()
        .await?
        .download_bytes(&id)
        .await
        .map_err(rt)?;
    emit_bytes(bytes.as_ref(), out.as_deref())?;
    Ok(ExitCode::SUCCESS)
}

async fn cmd_export(args: Vec<String>) -> Result<ExitCode, Fail> {
    let (mut pos, mut mime, mut out) = (Vec::new(), None, None);
    let mut it = args.into_iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--mime" => mime = Some(need(&mut it, "--mime")?),
            "-o" | "--output" => out = Some(need(&mut it, "-o")?),
            other => pos.push(other.to_string()),
        }
    }
    let id = one_positional(&pos, "export", "<file-id>")?;
    let mime = mime.ok_or_else(|| Fail::Usage("export: --mime MIME is required".into()))?;
    let bytes = build_client()
        .await?
        .export_bytes(&id, &mime)
        .await
        .map_err(rt)?;
    emit_bytes(bytes.as_ref(), out.as_deref())?;
    Ok(ExitCode::SUCCESS)
}

async fn cmd_upload(args: Vec<String>) -> Result<ExitCode, Fail> {
    let (mut pos, mut name, mut parent, mut mime) = (Vec::new(), None, None, None);
    let mut it = args.into_iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--name" => name = Some(need(&mut it, "--name")?),
            "--parent" => parent = Some(need(&mut it, "--parent")?),
            "--mime" => mime = Some(need(&mut it, "--mime")?),
            other => pos.push(other.to_string()),
        }
    }
    let path = one_positional(&pos, "upload", "<local-path>")?;
    let name = name.unwrap_or_else(|| {
        Path::new(&path)
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("upload")
            .to_string()
    });
    let mime = mime.unwrap_or_else(|| "application/octet-stream".to_string());
    let mut meta = UploadMetadata::named(name);
    if let Some(p) = parent {
        meta = meta.parent(p);
    }
    let file = build_client()
        .await?
        .upload_path(&path, &meta, &mime)
        .await
        .map_err(rt)?;
    print_json(&file)?;
    Ok(ExitCode::SUCCESS)
}

async fn cmd_update(args: Vec<String>) -> Result<ExitCode, Fail> {
    let (mut pos, mut mime) = (Vec::new(), None);
    let mut it = args.into_iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--mime" => mime = Some(need(&mut it, "--mime")?),
            other => pos.push(other.to_string()),
        }
    }
    let (id, path) = match pos.as_slice() {
        [id, path] => (id.clone(), path.clone()),
        _ => return Err(Fail::Usage("update: needs <file-id> <local-path>".into())),
    };
    let data = tokio::fs::read(&path)
        .await
        .map_err(|e| Fail::Runtime(format!("reading {path}: {e}")))?;
    let mime = mime.unwrap_or_else(|| "application/octet-stream".to_string());
    let file = build_client()
        .await?
        .update_content(&id, &mime, Bytes::from(data))
        .await
        .map_err(rt)?;
    print_json(&file)?;
    Ok(ExitCode::SUCCESS)
}

async fn cmd_mkdir(args: Vec<String>) -> Result<ExitCode, Fail> {
    let (mut pos, mut parent) = (Vec::new(), None);
    let mut it = args.into_iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--parent" => parent = Some(need(&mut it, "--parent")?),
            other => pos.push(other.to_string()),
        }
    }
    let name = one_positional(&pos, "mkdir", "<name>")?;
    let file = build_client()
        .await?
        .create_folder(&name, parent.as_deref())
        .await
        .map_err(rt)?;
    print_json(&file)?;
    Ok(ExitCode::SUCCESS)
}

async fn cmd_mv(args: Vec<String>) -> Result<ExitCode, Fail> {
    let (mut pos, mut to, mut from) = (Vec::new(), None, None);
    let mut it = args.into_iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--to" => to = Some(need(&mut it, "--to")?),
            "--from" => from = Some(need(&mut it, "--from")?),
            other => pos.push(other.to_string()),
        }
    }
    let id = one_positional(&pos, "mv", "<file-id>")?;
    if to.is_none() && from.is_none() {
        return Err(Fail::Usage("mv: needs --to and/or --from".into()));
    }
    let file = build_client()
        .await?
        .move_file(&id, to.as_deref(), from.as_deref())
        .await
        .map_err(rt)?;
    print_json(&file)?;
    Ok(ExitCode::SUCCESS)
}

async fn cmd_patch(args: Vec<String>) -> Result<ExitCode, Fail> {
    let mut pos = Vec::new();
    let mut patch = FilePatch::default();
    let mut it = args.into_iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--name" => patch.name = Some(need(&mut it, "--name")?),
            "--description" => patch.description = Some(need(&mut it, "--description")?),
            "--mime" => patch.mime_type = Some(need(&mut it, "--mime")?),
            "--trashed" => {
                let v = need(&mut it, "--trashed")?;
                patch.trashed = Some(
                    v.parse()
                        .map_err(|_| Fail::Usage("--trashed needs true|false".into()))?,
                );
            }
            other => pos.push(other.to_string()),
        }
    }
    let id = one_positional(&pos, "patch", "<file-id>")?;
    let file = build_client()
        .await?
        .update_metadata(&id, &patch)
        .await
        .map_err(rt)?;
    print_json(&file)?;
    Ok(ExitCode::SUCCESS)
}

async fn cmd_rm(args: Vec<String>) -> Result<ExitCode, Fail> {
    let id = one_positional(&args, "rm", "<file-id>")?;
    build_client().await?.delete_file(&id).await.map_err(rt)?;
    println!("{id}"); // data: the id we deleted
    Ok(ExitCode::SUCCESS)
}

async fn run(mut args: std::vec::IntoIter<String>) -> Result<ExitCode, Fail> {
    let cmd = match args.next() {
        None => {
            eprint!("{USAGE}");
            return Ok(ExitCode::from(2));
        }
        Some(c) if c == "-h" || c == "--help" || c == "help" => {
            print!("{USAGE}");
            return Ok(ExitCode::SUCCESS);
        }
        Some(c) => c,
    };
    let rest: Vec<String> = args.collect();
    match cmd.as_str() {
        "list" => cmd_list(rest).await,
        "meta" => cmd_meta(rest).await,
        "download" => cmd_download(rest).await,
        "export" => cmd_export(rest).await,
        "upload" => cmd_upload(rest).await,
        "update" => cmd_update(rest).await,
        "mkdir" => cmd_mkdir(rest).await,
        "mv" => cmd_mv(rest).await,
        "patch" => cmd_patch(rest).await,
        "rm" => cmd_rm(rest).await,
        other => Err(Fail::Usage(format!("unknown command: {other}"))),
    }
}

#[tokio::main]
async fn main() -> ExitCode {
    let args = std::env::args().skip(1).collect::<Vec<_>>().into_iter();
    match run(args).await {
        Ok(code) => code,
        Err(Fail::Usage(m)) => {
            eprintln!("gdrive-rw: {m}\n\n{USAGE}");
            ExitCode::from(2)
        }
        Err(Fail::Runtime(m)) => {
            eprintln!("gdrive-rw: error: {m}");
            ExitCode::from(1)
        }
    }
}
