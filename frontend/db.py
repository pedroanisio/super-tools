"""SQLite persistence layer for vaults and their files.

Single-file schema, no ORM. The database lives next to the uploaded files
under the instance directory so the whole app state is one movable folder.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS vaults (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    description TEXT    NOT NULL DEFAULT '',
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id      INTEGER NOT NULL REFERENCES vaults(id) ON DELETE CASCADE,
    original_name TEXT    NOT NULL,
    stored_name   TEXT    NOT NULL,
    content_type  TEXT    NOT NULL DEFAULT '',
    size_bytes    INTEGER NOT NULL DEFAULT 0,
    uploaded_at   TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_files_vault ON files(vault_id);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id    INTEGER NOT NULL REFERENCES vaults(id) ON DELETE CASCADE,
    file_id     INTEGER REFERENCES files(id) ON DELETE SET NULL,
    file_name   TEXT    NOT NULL DEFAULT '',
    tool        TEXT    NOT NULL,
    argv        TEXT    NOT NULL DEFAULT '',
    ok          INTEGER NOT NULL DEFAULT 0,
    exit_code   INTEGER NOT NULL DEFAULT 0,
    st_run_id   TEXT    NOT NULL DEFAULT '',
    stdout      TEXT    NOT NULL DEFAULT '',
    stderr      TEXT    NOT NULL DEFAULT '',
    created_at  TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_runs_vault ON runs(vault_id);

CREATE TABLE IF NOT EXISTS run_artifacts (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id   INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    path     TEXT    NOT NULL,
    name     TEXT    NOT NULL,
    kind     TEXT    NOT NULL DEFAULT 'file',
    role     TEXT    NOT NULL DEFAULT 'artifact'
);

CREATE INDEX IF NOT EXISTS idx_artifacts_run ON run_artifacts(run_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA)

    # ----- vaults -------------------------------------------------------

    def list_vaults(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT v.*,
                       COUNT(f.id)                AS file_count,
                       COALESCE(SUM(f.size_bytes), 0) AS total_bytes
                FROM vaults v
                LEFT JOIN files f ON f.vault_id = v.id
                GROUP BY v.id
                ORDER BY v.updated_at DESC
                """
            ).fetchall()

    def get_vault(self, vault_id: int) -> Optional[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM vaults WHERE id = ?", (vault_id,)
            ).fetchone()

    def create_vault(self, name: str, description: str = "") -> int:
        now = _now()
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO vaults (name, description, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (name, description, now, now),
            )
            return int(cur.lastrowid)

    def update_vault(self, vault_id: int, name: str, description: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE vaults SET name = ?, description = ?, updated_at = ? "
                "WHERE id = ?",
                (name, description, _now(), vault_id),
            )

    def touch_vault(self, vault_id: int) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE vaults SET updated_at = ? WHERE id = ?", (_now(), vault_id)
            )

    def delete_vault(self, vault_id: int) -> list[sqlite3.Row]:
        """Delete a vault, returning its file rows so callers can unlink them."""
        with self.connect() as conn:
            files = conn.execute(
                "SELECT * FROM files WHERE vault_id = ?", (vault_id,)
            ).fetchall()
            conn.execute("DELETE FROM vaults WHERE id = ?", (vault_id,))
            return files

    # ----- files --------------------------------------------------------

    def list_files(self, vault_id: int) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM files WHERE vault_id = ? ORDER BY uploaded_at DESC",
                (vault_id,),
            ).fetchall()

    def get_file(self, file_id: int) -> Optional[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM files WHERE id = ?", (file_id,)
            ).fetchone()

    def add_file(
        self,
        vault_id: int,
        original_name: str,
        stored_name: str,
        content_type: str,
        size_bytes: int,
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO files (vault_id, original_name, stored_name, "
                "content_type, size_bytes, uploaded_at) VALUES (?, ?, ?, ?, ?, ?)",
                (vault_id, original_name, stored_name, content_type,
                 size_bytes, _now()),
            )
            conn.execute(
                "UPDATE vaults SET updated_at = ? WHERE id = ?",
                (_now(), vault_id),
            )
            return int(cur.lastrowid)

    # ----- tool runs ----------------------------------------------------

    def record_run(
        self,
        *,
        vault_id: int,
        file_id: Optional[int],
        file_name: str,
        tool: str,
        argv: str,
        ok: bool,
        exit_code: int,
        st_run_id: str,
        stdout: str,
        stderr: str,
        artifacts: list[dict],
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO runs (vault_id, file_id, file_name, tool, argv, ok, "
                "exit_code, st_run_id, stdout, stderr, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (vault_id, file_id, file_name, tool, argv, int(ok), exit_code,
                 st_run_id, stdout, stderr, _now()),
            )
            run_pk = int(cur.lastrowid)
            for art in artifacts:
                conn.execute(
                    "INSERT INTO run_artifacts (run_id, path, name, kind, role) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (run_pk, art["path"], art["name"],
                     art.get("kind", "file"), art.get("role", "artifact")),
                )
            return run_pk

    def list_runs(self, vault_id: int) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM runs WHERE vault_id = ? ORDER BY created_at DESC",
                (vault_id,),
            ).fetchall()

    def get_run(self, run_pk: int) -> Optional[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM runs WHERE id = ?", (run_pk,)
            ).fetchone()

    def list_artifacts(self, run_pk: int) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM run_artifacts WHERE run_id = ? ORDER BY name",
                (run_pk,),
            ).fetchall()

    def get_artifact(self, artifact_id: int) -> Optional[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM run_artifacts WHERE id = ?", (artifact_id,)
            ).fetchone()

    def delete_file(self, file_id: int) -> Optional[sqlite3.Row]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM files WHERE id = ?", (file_id,)
            ).fetchone()
            if row is not None:
                conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
                conn.execute(
                    "UPDATE vaults SET updated_at = ? WHERE id = ?",
                    (_now(), row["vault_id"]),
                )
            return row
