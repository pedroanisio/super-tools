-- Engine schema 1 -> 2: each revision's options gain a sorted tag list. Revisions written before
-- the upgrade read as untagged. Runs once, inside the opening connection's write transaction.
ALTER TABLE revision_options ADD COLUMN tags TEXT NOT NULL DEFAULT '[]'
    CHECK(json_valid(tags) AND json_type(tags)='array');
UPDATE engine_meta SET version=2 WHERE singleton=1;
