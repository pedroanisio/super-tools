# Vaults — Flask webapp

Part of [super-tools](../README.md).

A small Flask app to **CRUDL document vaults** and upload files into them
(PDF, EPUB, TXT, HTML, Markdown, DOC/DOCX, and more).

## Features

- **C**reate / **R**ead / **U**pdate / **D**elete / **L**ist vaults
- Per-vault file upload (multiple at once), download, in-browser view, delete
- File metadata (name, type, size, timestamp) in SQLite
- Uploaded files stored on disk under an instance folder
- Upload size limit + supported-extension allowlist
- **Run any super-tool on a vault file** via the `super_tools` code API —
  results (stdout/stderr + artifacts) are captured, browsable, and can be
  saved straight back into the vault

## Tooling integration

The app imports the repo's `super_tools` package
([../super_tools/](../super_tools/)):

- `discover_tools()` populates a per-file tool dropdown (everything in
  [../bin/](../bin/)).
- Selecting a tool runs it via `run_tool()`, passing the file's on-disk path as
  the final positional argument (extra flags you type go before it).
- The tool's run-stamped artifacts (under `storage/runs/out/<tool>/<run-id>/`)
  are collected into the run record. Each run has a detail page showing
  `argv`, exit status, stdout, stderr, and every artifact — view / download /
  **Save to vault**.
- The repo `.env` is loaded for the child process, so tools needing API keys
  (Claude, Brave, …) work. Artifact serving is path-guarded to the runs folder.

Example: upload a PDF → run `pdf-to-text` → the extracted `.txt` appears as an
artifact → *Save to vault* to keep it alongside the source.

## Layout

```text
frontend/
├── app.py            # routes + app factory (create_app)
├── db.py             # SQLite persistence layer
├── templates/        # Jinja2 templates
├── static/style.css  # styling
└── storage/          # SQLite db + uploads (gitignored, created at runtime)
```

## Run

From the **repo root** (so the `frontend` package imports resolve):

<!-- readme-example: skip: installs packages and starts a long-running server -->
```sh
pip install -r frontend/requirements.txt
python -m frontend.app
# or:
flask --app frontend.app run
```

Then open http://127.0.0.1:5000.

Debug mode is off by default. It enables the Werkzeug interactive debugger,
which runs arbitrary code for anyone who can reach the port, so turn it on only
for a loopback-bound development server: `VAULTS_DEBUG=1 python -m frontend.app`
(or `flask --app frontend.app run --debug` with the flask CLI, which does not
read `VAULTS_DEBUG`).

## Configuration (env vars)

| Variable           | Default            | Purpose                          |
|--------------------|--------------------|----------------------------------|
| `VAULTS_INSTANCE`  | `frontend/storage` | Folder for the db + uploads      |
| `VAULTS_MAX_MB`    | `64`               | Max upload size (MB)             |
| `VAULTS_TOOL_TIMEOUT` | `300`           | Per-run tool timeout (seconds)   |
| `SECRET_KEY`       | `dev-change-me`    | Flask session secret             |
| `PORT`             | `5000`             | Port (when run via `__main__`)   |
| `VAULTS_DEBUG`     | off                | Debug mode (when run via `__main__`): `1`/`true`/`yes`/`on` or `0`/`false`/`no`/`off`, case-insensitive; empty means off; any other value exits with an error |

## Notes

- Files are stored under random UUID names; the original filename is kept in
  the database and restored on download.
- Deleting a vault cascades to its file rows (SQLite `ON DELETE CASCADE`) and
  unlinks the files from disk.
- Set a real `SECRET_KEY` before any non-local use.
