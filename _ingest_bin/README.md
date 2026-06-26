# `_ingest_bin/` — the ingest landing zone

Drop raw scripts or files here when you want them to **become tools later** but
don't have time to conform them now. Think of it as an inbox: things land here,
then get refactored into proper [`bin/`](../bin/) + [`tools/`](../tools/) tools.

Contents are **git-ignored** (except this README and `.gitignore`), so an
unfinished drop can't contaminate the repo. Nothing here is "real" yet.

## Ingesting a drop into a tool

To turn `_ingest_bin/foo.py` into the tool `foo`:

1. Pick a `kebab-case` name (`foo`).
2. Move the implementation under `tools/foo/` and add a `bin/foo` launcher
   (fastest path: `st-new foo --type python|node|rust|shell` scaffolds the
   skeleton, then port the logic in).
3. Make it follow the repo conventions:
   - diagnostics → stderr via the logging convention (`ST_LOG_LEVEL`);
     the real result → stdout;
   - generated files → `var/` (e.g. `var/out/foo/<run-id>/`), never the CWD;
   - stamp output with the run id (`ST_RUN_ID`) so results are traceable.
4. Verify it runs, then **delete the original from `_ingest_bin/`**.

See the top-level [README](../README.md) for the full conventions.
