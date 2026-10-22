---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5.5 via Claude Code (port of jira-cli 0.1.0)"
  date: "2026-10-20"
---

# jira-cli

Part of [super-tools](../../README.md).

## Disclaimer

> No statement or premise not backed by a real logical definition or verifiable reference should be taken for granted.

## What it does

A command line for Jira Cloud over REST API v3, and for Confluence Cloud over REST API v2 and v1. It covers:

- profiles and identity;
- projects, create screens and field discovery;
- JQL search;
- issue get, create, edit, delete, assign and workflow transitions;
- comments;
- issue links;
- a `confluence` command group that uses the same profile and token;
- a raw `api` escape hatch for any other JSON endpoint.

It uses only the Python standard library. Results are JSON on stdout, or a table with `--format table`. Errors are one JSON object on stderr; an HTTP failure reads `HTTP STATUS: ` followed by the messages from the response body, whichever of the Jira, Confluence v1 and Confluence v2 error shapes it uses, and a 429 also names `Retry-After` and, when Confluence sends it, `RateLimit-Reason`. `jira-cli --help` prints the manpage, and `jira-cli COMMAND --help` prints that command's options.

<!-- readme-example: cwd=repo -->
```sh
jira-cli --version
jira-cli issue create --help
```

## Setup

<!-- readme-example: skip: calls the Jira API (network and credentials) -->
```sh
jira-cli configure --url https://example.atlassian.net --email me@example.com --project KAN
read -rsp 'Jira API token: ' JIRA_API_TOKEN && export JIRA_API_TOKEN; printf '\n'
jira-cli whoami
```

The profile, stored in `~/.config/jira-cli/config.json`, keeps the URL, the email and the default project. The file honours `XDG_CONFIG_HOME`, and `--config` or `JIRA_CONFIG` override its path. The token is never stored. It comes from `JIRA_API_TOKEN`, or from a hidden prompt when stdin is a terminal. Get a token at <https://id.atlassian.com/manage-profile/security/api-tokens>. A scoped token needs the gateway URL `https://api.atlassian.com/ex/jira/<cloudId>` as `--url`.

Settings resolve in this order: command option, then environment variable (`JIRA_URL`, `JIRA_EMAIL`, `JIRA_PROJECT`, `CONFLUENCE_URL`), then the profile selected by `--profile` or `JIRA_PROFILE`. `ATLASSIAN_EMAIL` and `ATLASSIAN_API_TOKEN`, the names confluence-export reads, are used when `JIRA_EMAIL` or `JIRA_API_TOKEN` is unset. Global options work before the command, between its words, or at the end.

### Confluence

Confluence commands use the same account and token. With a classic token, Confluence lives on the Jira site URL. With a scoped token, the Jira gateway URL `https://api.atlassian.com/ex/jira/<cloudId>` maps to `https://api.atlassian.com/ex/confluence/<cloudId>`. To use another URL, set `--confluence-url`, `CONFLUENCE_URL` or the profile key `confluence_url` (via `configure --confluence-url`). Give the URL without `/wiki`.

<!-- readme-example: skip: calls the Confluence API (network and credentials) -->
```sh
jira-cli confluence whoami
```

`confluence permissions` manages content restrictions through the v2 `restriction-state` and `permissions` endpoints. `confluence space-permissions` reads over v2 and adds or removes over v1. A write that would remove your own access is rejected unless you pass `--allow-self-lockout` together with `--yes`.

`confluence folders`, `whiteboards`, `databases` and `smart-links` cover the v2 `/folders`, `/whiteboards`, `/databases` and `/embeds` groups: get, create, delete, children, ancestors and descendants. A v2 delete only moves the item to the trash. `--purge` permanently deletes a trashed item through v1 `DELETE /content/ID?status=trashed`, because a v2 delete of a trashed whiteboard returns 404. `list --space` runs the CQL search `type=folder and space="KEY"` (or the other type), so it shows only what the search index has picked up, and `children` uses `/direct-children`, which lists every content type with its `type`.

`confluence tasks complete` and `reopen` change the task through v2 `PUT /tasks/ID`, and Confluence records each change as a new version of the page that holds the task. `confluence groups add-member` and `remove-member` need site admin, and a change can take a few seconds to appear in `groups members`.

`confluence templates update` reads the template and sends all of it back with the changes. Templates take storage bodies only. `confluence pages create --template ID` copies the template's storage body and leaves template variables unfilled. The watch endpoints pass the XSRF check because the tool sends a JSON content type. On a request without a content type, both `X-Atlassian-Token: nocheck` and `no-check` are accepted. `confluence states set --name --color` also saves the state among your custom states. Each state change adds a page version.

### Known Confluence API gaps

These are limits of the Confluence REST API, not of the tool:

- v2 has no search. `confluence search` uses v1 `/search`, whose CQL no longer takes the user fields (`user`, `user.fullname`, `user.accountid`, `user.userkey`); `confluence users search` uses `/search/user` for those.
- Archiving (`POST /wiki/rest/api/content/archive`, used by `confluence pages archive`) is marked Experimental. It needs a paid plan, Premium to archive more than one page per request, and the Archive permission on each page. The REST API documents no restore for archived pages; `confluence pages restore` returns trashed pages only.
- v2 has no write for space permissions, so `confluence space-permissions add` and `remove` use v1. On the Free plan, Confluence refuses both content restriction and space permission writes; only the reads work there.
- v2 lists neither folders nor the other container types in a space (CONFCLOUD-84275): `/spaces/ID/folders` returns 404 and `/folders?space-id=` returns 500. `/folders/ID/children` also returns 404.
- The page `/children` endpoints leave out folders, whiteboards, databases and smart links (CONFCLOUD-84803). `confluence pages children` uses `/direct-children`, which lists them with their `type`.
- A partial `PUT /template` fails with HTTP 500, and Confluence does not create or update blueprints over REST.
- The v1 content-state reference documents no call that removes a custom state.
- Group membership changes are refused for app accounts with `UserModificationNotAllowed`.

## Writes preview by default

Every write prints the method, path and body it would send, and changes nothing. `--apply` sends it. Every deletion also needs `--yes`.

<!-- readme-example: skip: calls the Jira API (network and credentials) -->
```sh
jira-cli issue create --type Task --summary "Review the import" --parent KAN-4           # preview
jira-cli issue create --type Task --summary "Review the import" --parent KAN-4 --apply   # creates it
jira-cli issue delete KAN-99 --apply --yes
```

`--dry-run` names the preview explicitly. It still authenticates, and it may read create screens, transitions or link types to build the request.

A write that fails or times out is never retried, because it may already have happened. The error says `"write_outcome_uncertain": true` when that is possible. Each `issue create --apply` creates a new issue.

## Commands

| Command | Purpose |
|---|---|
| `configure`, `profiles`, `whoami` | Connection settings and identity |
| `projects list/get/types/fields` | Projects, creatable issue types, create-screen fields |
| `search JQL` | JQL search (`--limit 0` for every page) |
| `fields --contains TEXT` | Find field ids, including custom fields |
| `users QUERY` | Find account ids; nothing is picked for you |
| `issue get/create/edit/delete` | Tasks, epics, bugs and other issue types |
| `issue transitions/move` | Inspect and run workflow transitions |
| `issue assign` | Assign an exact account id, or unassign |
| `comments list/add/edit/delete` | Issue comments |
| `links types/list/create/delete` | Dependencies and other link types |
| `confluence spaces`, `pages`, `blogposts` | Spaces; pages and blog posts: list, get, versions, create, update, rename, move, copy, archive, restore, delete |
| `confluence search`, `users`, `groups` | CQL content search, user search and lookup, groups and members |
| `confluence comments`, `attachments`, `labels`, `properties` | Footer and inline comments with replies, attachment upload and download, labels, content properties |
| `confluence permissions`, `space-permissions` | Content restrictions and space permissions |
| `confluence folders`, `whiteboards`, `databases`, `smart-links` | Container content types |
| `confluence tasks`, `templates`, `watching`/`watch`/`unwatch`, `states` | Inline tasks, page templates, watches, content states |
| `confluence convert`, `longtask`, `whoami` | Body format conversion, long-running tasks, identity |
| `api METHOD PATH [--api FAMILY]` | Any other JSON request to Jira REST v3 (default) or, with `--api confluence` or `--api confluence-v1`, Confluence REST v2 or v1 |

<!-- readme-example: skip: calls the Jira API (network and credentials) -->
```sh
jira-cli search 'project = KAN AND statusCategory != Done ORDER BY priority DESC' --format table
jira-cli projects fields --type Task
jira-cli issue edit KAN-10 --labels backend,ready --description-file tools/jira-cli/examples/description.txt
jira-cli issue create --type Task --fields-file tools/jira-cli/examples/task-fields.json
jira-cli issue transitions KAN-10
jira-cli issue move KAN-10 "Start work" --apply
jira-cli comments add KAN-10 --body-file tools/jira-cli/examples/comment.txt --apply
jira-cli links create KAN-10 KAN-11 --type Blocks --apply      # KAN-10 blocks KAN-11
jira-cli api GET '/mypermissions?projectKey=KAN&permissions=CREATE_ISSUES'
jira-cli api GET '/spaces?limit=5' --api confluence
```

<!-- readme-example: skip: calls the Confluence API (network and credentials) -->
```sh
jira-cli confluence pages list --space DOC --format table
jira-cli confluence pages create --space DOC --title Notes --parent 4 \
  --body-file tools/jira-cli/examples/page-body.storage.html --body-format storage --apply
jira-cli confluence pages update 5 --body-file tools/jira-cli/examples/page-body.adf.json \
  --body-format atlas_doc_format --message 'Rewrite intro' --apply
jira-cli confluence search 'type = page AND space = DOC AND text ~ "release"' --format table
jira-cli confluence comments add 5 --body 'Looks good' --apply
jira-cli confluence attachments upload 5 notes.pdf --comment 'First draft' --apply
jira-cli api POST /space/DOC/permission --api confluence-v1 --data-file tools/jira-cli/examples/space-permission.json
```

`examples/` holds sample inputs for `--fields-file`, `--description-file`, `--body-file` and `--data-file`: Jira fields and text, a Confluence page body in storage format (`page-body.storage.html`) and in ADF (`page-body.adf.json`), and a v1 space permission (`space-permission.json`). A fields file is a bare fields object, with no `{"fields": ...}` wrapper. Explicit options override the same keys in the file.

## Issue fields

| What | How |
|---|---|
| Create | Fields are checked against the project's create screen. A required field without a default, or a field not on the screen, stops the command before any write. A legacy Epic Name field is filled from the summary. |
| Edit | Sends only the fields given, checked against the issue's edit screen. Status changes go through `issue move`. |
| Labels | `--labels` replaces the whole label list. `--clear-labels` empties it. |
| Text | Descriptions and comments are plain text, one paragraph per line. Markdown is not interpreted. For rich text, put an ADF document in `--fields-file` or send it with `api`. |
| Parent | `--parent` uses the `parent` field, or else the one legacy Epic Link field. Name another field with `--parent-field`. |

## Reliability and security

| What happens | What the tool does |
|---|---|
| A read gets 429, 502, 503 or 504 | Retries up to 4 attempts, waiting for `Retry-After` or 1, 2 and 4 s. A `Retry-After` above 60 s is reported instead of waited for. The JQL search POST counts as a read. |
| A write fails | Not retried. The error marks the outcome as uncertain on a 5xx, 408, 409 or network failure. |
| A redirect | Refused, so the credentials never reach another URL. Attachment downloads are the exception: they follow up to a few HTTPS redirects to media storage, sending the Authorization header only to the site itself. |
| A URL or `api` path | HTTPS only. Paths must be relative to their API family's base (`/rest/api/3`, `/wiki/api/v2` or `/wiki/rest/api`), with no host, traversal or fragment. |
| An error body | The token and the Authorization header are redacted. |

## Exit status

| Code | Meaning |
|---|---|
| 0 | Success or preview |
| 1 | API, network or validation error; JSON on stderr |
| 2 | Invalid arguments |
| 130 | Interrupted |

## Design decisions

- [ADR 0001: Confluence as a `confluence` command group inside jira-cli](docs/adr/0001-confluence-command-group.md)

## Tests

`python3 test_jira_cli.py` and `python3 test_confluence.py`, run from this directory, test the commands against a fake client and the transport against a patched opener. `python3 test_e2e.py` runs the real CLI over TLS against a local fake of the Jira and Confluence routes (`testdata/localhost.pem` is its self-signed test certificate): cursor pagination, a 409 version conflict, 429 with `Retry-After`, a download redirected to another host, and multipart upload parsing, with `time.sleep` mocked. None of them needs network or credentials. `make check` runs all three.
