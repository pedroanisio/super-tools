---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5.5 via Claude Code"
  date: "2026-10-15"
---

# confluence-export

Part of [super-tools](../../README.md).

## Disclaimer

> No statement or premise not backed by a real logical definition or verifiable reference should be taken for granted.

## What it does

Exports everything an Atlassian account can read on a Confluence Cloud site into local JSON files:

- spaces;
- pages and blog posts, with their bodies;
- labels;
- footer and inline comments, with their replies;
- attachments, both the metadata and the files.

It uses the REST API v2 and only the Python standard library.

<!-- readme-example: skip: calls the Confluence API (network and credentials) -->
```sh
export ATLASSIAN_EMAIL=me@example.com
export ATLASSIAN_API_TOKEN=...            # https://id.atlassian.com/manage-profile/security/api-tokens
confluence-export --site https://example.atlassian.net --out ~/exports/example-confluence
confluence-export --site https://example.atlassian.net --space ENG --max-items 5 --no-download   # trial run
```

The output directory is printed on stdout and a summary goes to stderr. `confluence-export --help` prints the manpage.

## Output

| Path | Holds |
|---|---|
| `manifest.json` | site, options, counts, start and end times, every error |
| `spaces.json` | the spaces exported |
| `<SPACE>/space.json` | one space |
| `<SPACE>/pages/<id>.json`, `<SPACE>/blogposts/<id>.json` | `content` (the API object with its body), `labels`, `attachments` (each with `localFile`), `footerComments` and `inlineComments` (each with `replies`), `export` (complete, time, options, errors) |
| `<SPACE>/attachments/<id>-<name>` | the attachment files |

Pages carry `parentId`, so the page tree can be rebuilt from the files. Directories are mode 700 and files are mode 600.

## Resuming

Run it again with the same `--out` to resume or refresh an export:

- A page or blog post is not fetched again when its version and status are unchanged and its last export was complete with the same options.
- An attachment already on disk with the API's file size is not downloaded again.
- An item whose export hit an error is marked incomplete and is retried on the next run.

## Failures

| What happens | What the tool does |
|---|---|
| 429, 5xx or a network failure | Retries up to 6 attempts. It waits for `Retry-After` (capped at 60 s), or else 2, 4, 8, 16 and 32 s. |
| An error on one item | Recorded in `manifest.json` and in the item's own `export.errors`. The run continues and exits 1. |
| Usage error (bad option, missing argument, invalid value) | Exits 2 before exporting. |
| Configuration failure, bad credentials (401) or a failed space listing | The run stops and exits 3. |
| A listing that repeats its cursor | The run stops with an error instead of looping. |
| A redirect to another host (attachment downloads go to Atlassian's media host) | Followed without the credentials. |

## Scoped API tokens

A scoped token has to go through Atlassian's API gateway. Pass the gateway URL as the site: `--site https://api.atlassian.com/ex/confluence/<cloudId>`. A site's cloud id is at `https://<site>/_edge/tenant_info`.

## Not exported

- page version history;
- whiteboards, databases and folders;
- space permissions.

## Tests

`python3 -m unittest test_confluence_export` runs the tests against an in-memory fake API. They need no network and no credentials.
