"""Flask webapp for managing document vaults.

CRUDL over vaults plus per-vault file upload / download / delete. Uploaded
files (pdf, epub, txt, html, …) are stored on disk under an instance folder;
metadata lives in a SQLite database alongside them.

Run:
    python -m frontend.app          # from the repo root
    flask --app frontend.app run    # or via the flask CLI

Config via env:
    VAULTS_INSTANCE   directory for db + uploads   (default: frontend/storage)
    VAULTS_MAX_MB     max upload size in MB         (default: 64)
    SECRET_KEY        Flask session secret
    VAULTS_DEBUG      debug mode for `python -m frontend.app` (default: off;
                      1/true/yes/on or 0/false/no/off, see frontend/config.py)
    PORT              port for `python -m frontend.app` (default: 5000)
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from werkzeug.utils import secure_filename

from .config import ConfigError, run_options
from .db import Database
from . import tooling

# Extensions we advertise as supported. Upload is not hard-blocked on these,
# but anything outside the set is rejected to keep vaults to documents.
ALLOWED_EXTENSIONS = {
    "pdf", "epub", "txt", "html", "htm", "md", "rtf", "doc", "docx",
    "odt", "csv", "json", "xml", "pub", "mobi", "djvu",
}


def human_size(num: int) -> str:
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def allowed_file(filename: str) -> bool:
    return "." in filename and \
        filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def create_app() -> Flask:
    app = Flask(__name__)

    instance = Path(os.environ.get(
        "VAULTS_INSTANCE", Path(__file__).resolve().parent / "storage"
    ))
    uploads = instance / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    tool_out = instance / "runs"
    tool_out.mkdir(parents=True, exist_ok=True)

    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-change-me"),
        MAX_CONTENT_LENGTH=int(os.environ.get("VAULTS_MAX_MB", "64")) * 1024 * 1024,
        UPLOAD_DIR=uploads,
        TOOL_OUTPUT_DIR=tool_out,
        TOOL_TIMEOUT=float(os.environ.get("VAULTS_TOOL_TIMEOUT", "300")),
    )

    db = Database(instance / "vaults.db")
    app.jinja_env.filters["human_size"] = human_size
    app.jinja_env.filters["format_accept"] = lambda ext: f".{ext}"

    # ----- list / create -----------------------------------------------

    @app.get("/")
    def index():
        vaults = db.list_vaults()
        return render_template("index.html", vaults=vaults)

    @app.post("/vaults")
    def create_vault():
        name = (request.form.get("name") or "").strip()
        description = (request.form.get("description") or "").strip()
        if not name:
            flash("Vault name is required.", "error")
            return redirect(url_for("index"))
        vault_id = db.create_vault(name, description)
        flash(f"Vault “{name}” created.", "success")
        return redirect(url_for("view_vault", vault_id=vault_id))

    # ----- read --------------------------------------------------------

    @app.get("/vaults/<int:vault_id>")
    def view_vault(vault_id: int):
        vault = db.get_vault(vault_id)
        if vault is None:
            abort(404)
        files = db.list_files(vault_id)
        runs = db.list_runs(vault_id)
        return render_template(
            "vault.html", vault=vault, files=files, runs=runs,
            tools=tooling.list_tools(), allowed=sorted(ALLOWED_EXTENSIONS),
        )

    # ----- update ------------------------------------------------------

    @app.post("/vaults/<int:vault_id>/edit")
    def edit_vault(vault_id: int):
        if db.get_vault(vault_id) is None:
            abort(404)
        name = (request.form.get("name") or "").strip()
        description = (request.form.get("description") or "").strip()
        if not name:
            flash("Vault name is required.", "error")
            return redirect(url_for("view_vault", vault_id=vault_id))
        db.update_vault(vault_id, name, description)
        flash("Vault updated.", "success")
        return redirect(url_for("view_vault", vault_id=vault_id))

    # ----- delete ------------------------------------------------------

    @app.post("/vaults/<int:vault_id>/delete")
    def delete_vault(vault_id: int):
        if db.get_vault(vault_id) is None:
            abort(404)
        for row in db.delete_vault(vault_id):
            _unlink(app, row["stored_name"])
        flash("Vault deleted.", "success")
        return redirect(url_for("index"))

    # ----- file upload / download / delete -----------------------------

    @app.post("/vaults/<int:vault_id>/files")
    def upload_files(vault_id: int):
        if db.get_vault(vault_id) is None:
            abort(404)
        uploaded = request.files.getlist("files")
        saved, skipped = 0, []
        for storage in uploaded:
            if not storage or not storage.filename:
                continue
            if not allowed_file(storage.filename):
                skipped.append(storage.filename)
                continue
            original = secure_filename(storage.filename) or "upload"
            ext = original.rsplit(".", 1)[1].lower() if "." in original else "bin"
            stored_name = f"{uuid.uuid4().hex}.{ext}"
            dest = app.config["UPLOAD_DIR"] / stored_name
            storage.save(dest)
            db.add_file(
                vault_id=vault_id,
                original_name=original,
                stored_name=stored_name,
                content_type=storage.mimetype or "",
                size_bytes=dest.stat().st_size,
            )
            saved += 1
        if saved:
            flash(f"Uploaded {saved} file(s).", "success")
        if skipped:
            flash(f"Skipped unsupported: {', '.join(skipped)}", "error")
        if not saved and not skipped:
            flash("No files selected.", "error")
        return redirect(url_for("view_vault", vault_id=vault_id))

    @app.get("/files/<int:file_id>/download")
    def download_file(file_id: int):
        row = db.get_file(file_id)
        if row is None:
            abort(404)
        path = app.config["UPLOAD_DIR"] / row["stored_name"]
        if not path.exists():
            abort(404)
        return send_file(
            path, as_attachment=True, download_name=row["original_name"],
            mimetype=row["content_type"] or None,
        )

    @app.get("/files/<int:file_id>/view")
    def view_file(file_id: int):
        row = db.get_file(file_id)
        if row is None:
            abort(404)
        path = app.config["UPLOAD_DIR"] / row["stored_name"]
        if not path.exists():
            abort(404)
        return send_file(
            path, as_attachment=False, download_name=row["original_name"],
            mimetype=row["content_type"] or None,
        )

    @app.post("/files/<int:file_id>/delete")
    def delete_file(file_id: int):
        row = db.delete_file(file_id)
        if row is None:
            abort(404)
        _unlink(app, row["stored_name"])
        flash("File deleted.", "success")
        return redirect(url_for("view_vault", vault_id=row["vault_id"]))

    # ----- run super-tools on a vault file -----------------------------

    @app.post("/files/<int:file_id>/run")
    def run_tool_on_file(file_id: int):
        row = db.get_file(file_id)
        if row is None:
            abort(404)
        tool = (request.form.get("tool") or "").strip()
        extra_args = (request.form.get("args") or "").strip()
        vault_id = row["vault_id"]
        if tool not in tooling.tool_names():
            flash("Unknown tool.", "error")
            return redirect(url_for("view_vault", vault_id=vault_id))

        path = app.config["UPLOAD_DIR"] / row["stored_name"]
        if not path.exists():
            flash("Underlying file is missing on disk.", "error")
            return redirect(url_for("view_vault", vault_id=vault_id))

        st_var = app.config["TOOL_OUTPUT_DIR"]
        try:
            result = tooling.run_on_file(
                tool, path, extra_args, st_var=st_var,
                timeout=app.config["TOOL_TIMEOUT"],
            )
        except Exception as exc:  # timeout, spawn failure, etc.
            run_pk = db.record_run(
                vault_id=vault_id, file_id=file_id, file_name=row["original_name"],
                tool=tool, argv=extra_args, ok=False, exit_code=-1,
                st_run_id="", stdout="", stderr=f"{type(exc).__name__}: {exc}",
                artifacts=[],
            )
            flash(f"{tool} failed to run.", "error")
            return redirect(url_for("view_run", vault_id=vault_id, run_pk=run_pk))

        artifacts = tooling.artifacts_as_dicts(result, st_var=st_var)
        run_pk = db.record_run(
            vault_id=vault_id, file_id=file_id, file_name=row["original_name"],
            tool=tool, argv=" ".join(result.argv), ok=result.ok,
            exit_code=result.exit_code, st_run_id=result.run_id,
            stdout=result.stdout, stderr=result.stderr, artifacts=artifacts,
        )
        flash(
            f"{tool} {'succeeded' if result.ok else 'exited ' + str(result.exit_code)}"
            f" — {len(artifacts)} artifact(s).",
            "success" if result.ok else "error",
        )
        return redirect(url_for("view_run", vault_id=vault_id, run_pk=run_pk))

    @app.get("/vaults/<int:vault_id>/runs/<int:run_pk>")
    def view_run(vault_id: int, run_pk: int):
        run = db.get_run(run_pk)
        if run is None or run["vault_id"] != vault_id:
            abort(404)
        vault = db.get_vault(vault_id)
        artifacts = db.list_artifacts(run_pk)
        return render_template(
            "run.html", vault=vault, run=run, artifacts=artifacts,
        )

    @app.get("/artifacts/<int:artifact_id>/<any(view, download):mode>")
    def get_artifact(artifact_id: int, mode: str):
        art = db.get_artifact(artifact_id)
        if art is None:
            abort(404)
        path = tooling.safe_under(art["path"], app.config["TOOL_OUTPUT_DIR"])
        if path is None or not path.is_file():
            abort(404)
        return send_file(
            path, as_attachment=(mode == "download"),
            download_name=Path(art["name"]).name,
        )

    @app.post("/artifacts/<int:artifact_id>/save-to-vault")
    def save_artifact_to_vault(artifact_id: int):
        art = db.get_artifact(artifact_id)
        if art is None:
            abort(404)
        run = db.get_run(art["run_id"])
        if run is None:
            abort(404)
        vault_id = run["vault_id"]
        src = tooling.safe_under(art["path"], app.config["TOOL_OUTPUT_DIR"])
        if src is None or not src.is_file():
            flash("Artifact file is missing.", "error")
            return redirect(url_for("view_run", vault_id=vault_id, run_pk=run["id"]))

        original = secure_filename(Path(art["name"]).name) or "artifact"
        ext = original.rsplit(".", 1)[1].lower() if "." in original else "bin"
        stored_name = f"{uuid.uuid4().hex}.{ext}"
        dest = app.config["UPLOAD_DIR"] / stored_name
        dest.write_bytes(src.read_bytes())
        db.add_file(
            vault_id=vault_id, original_name=original, stored_name=stored_name,
            content_type="", size_bytes=dest.stat().st_size,
        )
        flash(f"Saved “{original}” into the vault.", "success")
        return redirect(url_for("view_vault", vault_id=vault_id))

    @app.errorhandler(413)
    def too_large(_err):
        limit = app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024)
        return render_template("error.html", code=413,
                               message=f"Upload exceeds {limit} MB limit."), 413

    @app.errorhandler(404)
    def not_found(_err):
        return render_template("error.html", code=404,
                               message="Not found."), 404

    return app


def _unlink(app: Flask, stored_name: str) -> None:
    try:
        (app.config["UPLOAD_DIR"] / stored_name).unlink(missing_ok=True)
    except OSError:
        pass


app = create_app()


if __name__ == "__main__":
    try:
        options = run_options(os.environ)
    except ConfigError as err:
        raise SystemExit(f"frontend: {err}") from None
    app.run(**options)
