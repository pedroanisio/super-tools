---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5.5 via Claude Code"
  date: "2026-10-22"
status: accepted
---

# ADR 0001: Confluence as a `confluence` command group inside jira-cli

Part of [jira-cli](../../README.md).

## Context

Atlassian Cloud sites serve Jira and Confluence from the same host and accept the same account email and API token for both. Before this change, jira-cli could not reach Confluence: the client prefixed every path with `/rest/api/3` and refused anything else. The only Confluence tool in the repository, [confluence-export](../../../confluence-export/README.md), reads a site into local JSON and never writes.

Confluence spreads its operations across two REST APIs, according to the published OpenAPI specifications (`openapi-v2.v3.json` and `swagger.v3.json` at `dac-static.atlassian.com/cloud/confluence/`):

- **REST v2**, under `/wiki/api/v2`, covers pages, blog posts, spaces (read and create), comments, attachments (read and delete), labels (read), versions, content properties, folders, whiteboards, databases, smart links, inline tasks and content permissions. It uses cursor pagination.
- **REST v1**, under `/wiki/rest/api`, is the only API with CQL search, attachment upload, adding and removing labels, page move and copy, archive, space update and delete, templates, watches, content states, groups, long-running tasks and body conversion.

## Decision

1. **Command group.** Confluence commands are a `confluence` command group in jira-cli, for example `jira-cli confluence pages get 123`. The group reuses the existing profiles, credentials, preview-then-`--apply` writes, `--yes` deletions, JSON or table output and error JSON. The name follows the product name, and every Atlassian document uses it.
2. **One client, three API families.** The HTTP client picks one of three base paths per request: `jira` (`/rest/api/3`), `confluence` (`/wiki/api/v2`) and `confluence-v1` (`/wiki/rest/api`). The safety rules apply to every family: HTTPS only, credentials never follow a redirect, writes are never retried, and the token is redacted from errors.
3. **Confluence base URL.** With a classic token, Confluence lives on the Jira site URL. With a scoped token, Atlassian's gateway serves each product under its own prefix, so a Jira gateway URL `https://api.atlassian.com/ex/jira/<cloudId>` maps to `https://api.atlassian.com/ex/confluence/<cloudId>`. That is the same cloud ID, because the ID names the site. A `confluence_url` profile key, the `--confluence-url` option and `CONFLUENCE_URL` override the derived URL.
4. **Credential names.** Besides `JIRA_EMAIL` and `JIRA_API_TOKEN`, jira-cli accepts `ATLASSIAN_EMAIL` and `ATLASSIAN_API_TOKEN`, the names confluence-export reads, so one environment serves both tools. The `JIRA_` names win when both are set.
5. **Bodies.** `--body TEXT` is plain text: it becomes one storage-format paragraph per line, XML-escaped, matching the plain-text rule jira-cli already applies to Jira descriptions and comments. `--body-file FILE --body-format storage|atlas_doc_format|wiki` sends the file unchanged in that representation. An ADF file must parse as a `doc` node before anything is sent. Markdown is not interpreted.
6. **Attachment downloads.** A download may redirect to Atlassian's media service. The client follows at most five redirects, and it sends the `Authorization` header only to the configured origin, which is the rule confluence-export applies. No other request follows a redirect.
7. **Long-running work.** Operations that return a Confluence long-running task (hierarchy copy, archive, space delete, async body conversion) print the task by default. `--wait SECONDS` polls it under a bound that the code owns.
8. **confluence-export stays separate.** It keeps its own client. Its job is resumable bulk export with incremental re-runs, and every repository tool is a self-contained directory under `tools/<name>` with its own `bin/<name>` launcher, so a shared client would need a package both tools import. That package is not part of this decision.

## Alternatives considered

- **A separate `confluence-cli` tool.** Rejected. It would duplicate the profile, credential, redirect, retry, preview and error-reporting code, and the two copies would drift. Users would also configure the same site twice.
- **Adding writes to confluence-export.** Rejected. The tool's contract is read-only, resumable export. Interactive writes with per-command previews do not fit its single-run, whole-site model.
- **Renaming jira-cli to an `atlassian-cli`.** Rejected for now. The rename breaks every existing script and profile path (`~/.config/jira-cli/config.json`) and adds nothing a command group lacks. It can be revisited if more Atlassian products are added.
- **Reusing the Jira commands' names at the top level** (for example `jira-cli pages ...`). Rejected. Names such as `comments`, `search`, `labels` and `users` already exist for Jira and would become ambiguous.
- **Converting Markdown to storage format.** Rejected. A correct converter is a large surface for the standard library alone. Confluence's own conversion API (`confluence convert`) covers storage, ADF and editor formats instead.

## Consequences

- Every Confluence command is documented in the jira-cli manpage and README, alongside the Jira commands.
- A few operations need REST v1. Atlassian has said it removes a v1 endpoint only six months after a v2 replacement exists, so each v1 call is isolated behind the `confluence-v1` family and can move to v2 when a replacement ships.
- Confluence API gaps, such as no unarchive endpoint and no folder listing per space, are documented, not worked around.
