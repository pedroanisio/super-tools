-- Versioned statement store, schema v1. SQLite 3.38+ with JSON support.
-- Initialize an empty database: sqlite3 statements.db < statement-store.sql
-- Rerunning this file on an existing v1 database preserves its data.
-- Priority 0 is highest, 4 is lowest. A NULL TTL gives an open-ended revision.

BEGIN IMMEDIATE;

-- One row is a complete revision. The permanent ID can be a caller-assigned
-- key such as 'delivery.editable-package'. The CLI exposes UTC times as RFC 3339.
CREATE TABLE IF NOT EXISTS statement_revisions (
    statement_id  TEXT    NOT NULL CHECK (trim(statement_id, char(9, 10, 11, 12, 13, 32)) <> ''),
    revision      INTEGER NOT NULL CHECK (revision >= 1),
    revised_at    INTEGER NOT NULL DEFAULT (unixepoch())
                          CHECK (revised_at BETWEEN 0 AND 253402300799),
    ttl_seconds   INTEGER,
    expires_at    INTEGER GENERATED ALWAYS AS (revised_at + ttl_seconds) VIRTUAL,
    statement     TEXT    NOT NULL CHECK (trim(statement, char(9, 10, 11, 12, 13, 32)) <> ''),
    owner_type    TEXT    NOT NULL CHECK (trim(owner_type, char(9, 10, 11, 12, 13, 32)) <> ''),
    owner_id      TEXT    NOT NULL CHECK (trim(owner_id, char(9, 10, 11, 12, 13, 32)) <> ''),
    category      TEXT    NOT NULL CHECK (trim(category, char(9, 10, 11, 12, 13, 32)) <> ''),
    priority      INTEGER NOT NULL DEFAULT 2 CHECK (priority BETWEEN 0 AND 4),
    evidence      TEXT    NOT NULL DEFAULT '[]'
                          CHECK (json_valid(evidence) AND json_type(evidence) = 'array'),
    conditionals  TEXT    NOT NULL DEFAULT '[]'
                          CHECK (json_valid(conditionals) AND json_type(conditionals) = 'array'),
    PRIMARY KEY (statement_id, revision),
    -- Keep the optional expiration within the last second of UTC year 9999.
    CHECK (ttl_seconds IS NULL OR ttl_seconds BETWEEN 1 AND 253402300799 - revised_at)
) STRICT, WITHOUT ROWID;

-- Create inserts revision 1. Revise inserts the caller's expected_revision + 1.
-- The check runs inside the write, so stale and concurrent writers cannot
-- both append to the same base revision. Revisions may share a timestamp.
CREATE TRIGGER IF NOT EXISTS statement_revision_sequence
BEFORE INSERT ON statement_revisions
BEGIN
    SELECT RAISE(ABORT, 'revision conflict: expected the next revision')
    WHERE NEW.revision <> (
        SELECT coalesce(max(revision), 0) + 1
        FROM statement_revisions
        WHERE statement_id = NEW.statement_id
    );
    SELECT RAISE(ABORT, 'revision timestamp precedes its predecessor')
    WHERE NEW.revised_at < (
        SELECT revised_at FROM statement_revisions
        WHERE statement_id = NEW.statement_id AND revision = NEW.revision - 1
    );
    SELECT RAISE(ABORT, 'revision timestamp is in the future')
    WHERE NEW.revised_at > unixepoch();
END;

-- CHECK validates the outer arrays first. This trigger then checks their
-- contents. The CLI implementation must compile each CEL expression against
-- ctx: map<string, dyn> and require a Boolean result before writing. The SQL
-- stores the source text for inspection and replay.
CREATE TRIGGER IF NOT EXISTS statement_revision_items
AFTER INSERT ON statement_revisions
BEGIN
    SELECT RAISE(ABORT, 'evidence item needs a text ref and an optional text locator')
    WHERE EXISTS (
        SELECT 1 FROM json_each(NEW.evidence) AS item
        WHERE CASE WHEN item.type = 'object' THEN
            json_type(item.value, '$.ref') IS NOT 'text'
            OR trim(json_extract(item.value, '$.ref'), char(9, 10, 11, 12, 13, 32)) = ''
            OR coalesce(json_type(item.value, '$.locator'), 'text') <> 'text'
        ELSE 1 END
    );
    SELECT RAISE(ABORT, 'each conditional must be a nonempty CEL source string')
    WHERE EXISTS (
        SELECT 1 FROM json_each(NEW.conditionals) AS item
        WHERE item.type <> 'text' OR trim(item.value, char(9, 10, 11, 12, 13, 32)) = ''
    );
END;

CREATE TRIGGER IF NOT EXISTS statement_revision_no_update
BEFORE UPDATE ON statement_revisions
BEGIN
    SELECT RAISE(ABORT, 'revisions are immutable: append a revision');
END;

CREATE TRIGGER IF NOT EXISTS statement_revision_no_delete
BEFORE DELETE ON statement_revisions
BEGIN
    SELECT RAISE(ABORT, 'revision history is retained');
END;

-- Resolve the latest revision BEFORE filtering on expiry, owner or category.
-- Otherwise, an expired or recategorized statement can surface an older version.
CREATE VIEW IF NOT EXISTS latest_statements AS
SELECT s.*
FROM statement_revisions AS s
WHERE NOT EXISTS (
    SELECT 1 FROM statement_revisions AS newer
    WHERE newer.statement_id = s.statement_id AND newer.revision > s.revision
);

CREATE VIEW IF NOT EXISTS unexpired_statements AS
SELECT * FROM latest_statements
WHERE expires_at IS NULL OR unixepoch() < expires_at;

COMMIT;

-- Parameterized write for a full snapshot. Pass expected_revision = 0 for
-- create, or the revision supplied by the caller for revise. Encode both
-- lists as JSON arrays and bind NULL for a revision without a deadline.
-- INSERT INTO statement_revisions (
--     statement_id, revision, statement, owner_type, owner_id,
--     category, priority, ttl_seconds, evidence, conditionals
-- ) VALUES (
--     :id, :expected_revision + 1, :statement, :owner_type, :owner_id,
--     :category, :priority, :ttl_seconds, :evidence, :conditionals
-- );
--
-- CLI read paths (use bound parameters):
-- get:     SELECT * FROM latest_statements WHERE statement_id = :id;
-- history: SELECT * FROM statement_revisions WHERE statement_id = :id ORDER BY revision;
-- list:    SELECT * FROM unexpired_statements ORDER BY priority, statement_id;
-- match:   start with list (optionally filtered by owner or category), then
--          evaluate conditionals against ctx in CEL. [] matches any context.
--          Return true matches in list order and report evaluation errors.
