#!/usr/bin/env python3
"""jira-cli — read and change Jira Cloud issues and Confluence Cloud content from the command line."""
# MANPAGE >>>
# NAME
#     jira-cli — read and change Jira Cloud issues and Confluence Cloud spaces, pages and comments over REST
# NEEDS
#     binary: python3; credential: Atlassian email and API token; service: Jira/Confluence Cloud.
# SYNOPSIS
#     jira-cli [GLOBAL OPTIONS] COMMAND [ARGS] [GLOBAL OPTIONS]
#     jira-cli configure [--profile NAME] --url URL --email EMAIL [--project KEY] [--confluence-url URL]
#                        [--config FILE]
#     jira-cli profiles | whoami
#     jira-cli projects list [--limit N] | get KEY | types | fields --type TYPE
#     jira-cli search JQL [--limit N] [--fields LIST]
#     jira-cli fields [--contains TEXT]
#     jira-cli users QUERY [--limit N]
#     jira-cli issue get KEY [--fields LIST]
#     jira-cli issue create [--type TYPE] [FIELD OPTIONS] [--apply | --dry-run]
#     jira-cli issue edit KEY [FIELD OPTIONS] [--apply | --dry-run]
#     jira-cli issue delete KEY [--subtasks] [--apply --yes | --dry-run]
#     jira-cli issue transitions KEY
#     jira-cli issue move KEY TRANSITION [--fields-file FILE] [--apply | --dry-run]
#     jira-cli issue assign KEY (--account-id ID | --unassign) [--apply | --dry-run]
#     jira-cli comments list KEY [--limit N]
#     jira-cli comments add KEY (--body TEXT | --body-file FILE) [--apply | --dry-run]
#     jira-cli comments edit KEY COMMENT_ID (--body TEXT | --body-file FILE) [--apply | --dry-run]
#     jira-cli comments delete KEY COMMENT_ID [--apply --yes | --dry-run]
#     jira-cli links types | list KEY
#     jira-cli links create SOURCE TARGET [--type TYPE] [--apply | --dry-run]
#     jira-cli links delete LINK_ID [--apply --yes | --dry-run]
#     jira-cli confluence whoami
#     jira-cli confluence longtask list [--limit N] | get TASK_ID [--wait SECONDS]
#     jira-cli confluence convert --from FORMAT --to FORMAT (--value TEXT | --value-file FILE)
#              [--wait SECONDS]
#     jira-cli confluence search CQL [--limit N] [--excerpt STRATEGY] [--include-archived-spaces]
#     jira-cli confluence users search CQL [--limit N]
#     jira-cli confluence users get ACCOUNT_ID
#     jira-cli confluence users bulk ACCOUNT_ID[,ACCOUNT_ID...]
#     jira-cli confluence groups list [--limit N]
#     jira-cli confluence groups members GROUP_ID [--limit N]
#     jira-cli confluence groups add-member|remove-member GROUP_ID --account-id ACCOUNT_ID
#     jira-cli confluence tasks list [--space SPACE] [--page ID] [--blogpost ID] [--assignee ACCOUNT_ID]
#              [--status incomplete|complete] [--limit N]
#     jira-cli confluence tasks get|complete|reopen TASK_ID
#     jira-cli confluence templates list [--space SPACE] [--blueprint] [--limit N]
#     jira-cli confluence templates get|delete TEMPLATE_ID
#     jira-cli confluence templates create --name NAME [--space SPACE] [--description TEXT]
#              (--body TEXT | --body-file FILE [--body-format plain|storage])
#     jira-cli confluence templates update TEMPLATE_ID [--name NAME] [--description TEXT]
#              [--body TEXT | --body-file FILE [--body-format plain|storage]]
#     jira-cli confluence watching|watch|unwatch content|space|label TARGET [--account-id ACCOUNT_ID]
#     jira-cli confluence states get|available|clear PAGE_ID [--draft]
#     jira-cli confluence states set PAGE_ID (--id N | --name NAME --color '#rrggbb') [--draft]
#     jira-cli confluence spaces list [--keys A,B] [--type TYPE] [--status STATUS] [--limit N]
#     jira-cli confluence spaces get SPACE
#     jira-cli confluence spaces create --key KEY --name NAME [--description TEXT] [--private]
#     jira-cli confluence spaces update SPACE [--name NAME] [--description TEXT] [--homepage PAGE_ID]
#     jira-cli confluence spaces delete SPACE [--wait SECONDS]
#     jira-cli confluence pages list [--space SPACE] [--title TEXT] [--status S1,S2] [--limit N]
#     jira-cli confluence pages get PAGE_ID [--body-format FORMAT] [--version N]
#              [--body-out FILE [--overwrite]]
#     jira-cli confluence pages children|ancestors|versions PAGE_ID [--limit N]
#     jira-cli confluence pages descendants PAGE_ID [--depth N] [--limit N]
#     jira-cli confluence pages version PAGE_ID NUMBER
#     jira-cli confluence pages create --space SPACE --title TITLE [--parent PAGE_ID] [--draft]
#              (--body TEXT | --body-file FILE [--body-format FORMAT] | --template TEMPLATE_ID)
#     jira-cli confluence pages update PAGE_ID [--title TITLE] [--message TEXT]
#              [--body TEXT | --body-file FILE [--body-format FORMAT]]
#     jira-cli confluence pages rename PAGE_ID TITLE
#     jira-cli confluence pages delete PAGE_ID [--purge]
#     jira-cli confluence pages move PAGE_ID --position before|after|append --target PAGE_ID
#     jira-cli confluence pages copy PAGE_ID (--destination-space SPACE | --destination-parent PAGE_ID |
#              --replace PAGE_ID) [--title TITLE] [--include PARTS]
#     jira-cli confluence pages copy-tree PAGE_ID --destination-parent PAGE_ID [--title-prefix TEXT]
#              [--title-search TEXT --title-replace TEXT] [--include PARTS] [--wait SECONDS]
#     jira-cli confluence pages archive PAGE_ID... [--wait SECONDS]
#     jira-cli confluence pages restore PAGE_ID
#     jira-cli confluence blogposts list [--space SPACE] [--title TITLE] [--status A,B] [--limit N]
#     jira-cli confluence blogposts get BLOGPOST_ID [--body-format FORMAT] [--version N]
#              [--body-out FILE [--overwrite]]
#     jira-cli confluence blogposts versions BLOGPOST_ID [--limit N]
#     jira-cli confluence blogposts version BLOGPOST_ID NUMBER
#     jira-cli confluence blogposts create --space SPACE --title TITLE [--draft]
#              (--body TEXT | --body-file FILE [--body-format FORMAT])
#     jira-cli confluence blogposts update BLOGPOST_ID [--title TITLE] [--message TEXT]
#              [--body TEXT | --body-file FILE [--body-format FORMAT]]
#     jira-cli confluence blogposts delete BLOGPOST_ID [--purge]
#     jira-cli confluence blogposts restore BLOGPOST_ID
#     jira-cli confluence comments list (PAGE_ID | --blogpost ID) [--kind footer|inline|all]
#              [--resolution S1,S2] [--limit N]
#     jira-cli confluence comments get COMMENT_ID [--body-format FORMAT]
#     jira-cli confluence comments replies COMMENT_ID [--limit N]
#     jira-cli confluence comments add (PAGE_ID | --blogpost ID | --reply-to COMMENT_ID)
#              [--inline --selection TEXT [--match-index N] [--match-count N]]
#              (--body TEXT | --body-file FILE [--body-format FORMAT])
#     jira-cli confluence comments edit COMMENT_ID [--message TEXT]
#              (--body TEXT | --body-file FILE [--body-format FORMAT])
#     jira-cli confluence comments resolve|reopen|delete COMMENT_ID
#     jira-cli confluence attachments list (PAGE_ID | --blogpost ID) [--media-type TYPE] [--filename NAME]
#              [--limit N]
#     jira-cli confluence attachments get ATTACHMENT_ID
#     jira-cli confluence attachments download ATTACHMENT_ID --out FILE [--version N] [--overwrite]
#     jira-cli confluence attachments upload (PAGE_ID | --blogpost ID) FILE [--comment TEXT] [--minor]
#              [--replace]
#     jira-cli confluence attachments update-data ATTACHMENT_ID FILE [--comment TEXT] [--minor]
#     jira-cli confluence attachments delete ATTACHMENT_ID [--purge]
#     jira-cli confluence labels list (PAGE_ID | --blogpost ID | --attachment ID)
#              [--prefix global|my|team|system] [--limit N]
#     jira-cli confluence labels add (PAGE_ID | --blogpost ID | --attachment ID) LABELS
#     jira-cli confluence labels remove (PAGE_ID | --blogpost ID | --attachment ID) LABEL
#     jira-cli confluence labels pages|blogposts LABEL [--space SPACE] [--limit N]
#     jira-cli confluence labels attachments LABEL [--limit N]
#     jira-cli confluence properties list ID [--on KIND] [--key KEY] [--limit N]
#     jira-cli confluence properties get|delete ID KEY [--on KIND]
#     jira-cli confluence properties set ID KEY (--value JSON | --value-file FILE) [--on KIND]
#              [--message TEXT]
#     jira-cli confluence permissions get CONTENT_ID [--on KIND]
#     jira-cli confluence permissions list CONTENT_ID [--on KIND] [--operation read|update]
#              [--user ACCOUNT_ID | --group GROUP_ID] [--limit N]
#     jira-cli confluence permissions state CONTENT_ID [OPEN|EDIT_RESTRICTED|VIEW_RESTRICTED] [--on KIND]
#              [--allow-self-lockout --yes]
#     jira-cli confluence permissions add|set CONTENT_ID --operation read|update
#              (--user ACCOUNT_ID | --group GROUP_ID)... [--on KIND] [--allow-self-lockout --yes]
#     jira-cli confluence permissions remove CONTENT_ID ((--user ACCOUNT_ID | --group GROUP_ID)
#              [--operation read|update] | --all) [--on KIND] [--allow-self-lockout]
#     jira-cli confluence space-permissions available|list [SPACE] [--limit N]
#     jira-cli confluence space-permissions add SPACE (--user ACCOUNT_ID | --group GROUP)
#              --operation KEY --target TARGET
#     jira-cli confluence space-permissions remove SPACE PERMISSION_ID
#     jira-cli confluence folders|whiteboards|databases|smart-links list --space SPACE [--limit N]
#     jira-cli confluence folders|whiteboards|databases|smart-links get|children|ancestors ID [--limit N]
#     jira-cli confluence folders|whiteboards|databases|smart-links descendants ID [--depth 1-10] [--limit N]
#     jira-cli confluence folders|whiteboards|databases create --space SPACE --title TITLE [--parent ID]
#     jira-cli confluence smart-links create --space SPACE --title TITLE --embed-url URL [--parent ID]
#     jira-cli confluence folders|whiteboards|databases|smart-links delete ID [--purge]
#     jira-cli api GET|POST|PUT|DELETE PATH [--api FAMILY] [--data-file FILE] [--apply [--yes] | --dry-run]
#     jira-cli --version
# DESCRIPTION
#     A Jira Cloud (REST API v3) and Confluence Cloud (REST API v2, and v1 where v2 has no equivalent)
#     client with no dependencies beyond the Python standard library. Results are JSON on
#     stdout (or a table with --format table); errors are one JSON object on stderr:
#     {"error": ..., "http_status": ..., "write_outcome_uncertain": ...}. For an HTTP failure, error is
#     "HTTP STATUS: " and the messages of the response body: Jira errorMessages and field errors,
#     Confluence v1 message (without the server's exception class) and data.errors, Confluence v2
#     errors[] as "code: title (detail)"; a body with none of these is shown as received.
#
#     Every write PREVIEWS by default: it prints the method, path and body it would send and changes
#     nothing. --apply sends it. Deletions (issue delete, comments delete, links delete, api DELETE) need
#     --apply and --yes. --dry-run selects the preview explicitly; it still authenticates and may read
#     metadata (create screens, transitions, link types) to build the request. Jira notifications and
#     automations run when a write is applied. A failed or timed-out write is never retried: inspect
#     Jira before running it again, since it may have happened.
#
#     Creation checks the fields against the project's create screen for the issue type: a required
#     field without a default that is not supplied, or a field that is not on the screen, stops it before
#     any write. A legacy Epic Name field is filled from the summary. Edits send only the fields given and
#     check them against the issue's edit screen; status changes go through issue move. Descriptions and
#     comments are plain text, converted to Atlassian Document Format one paragraph per line (Markdown
#     is not interpreted); give an ADF document in --fields-file or through api for rich text.
#
#     Reads that get 429, 502, 503 or 504 are retried up to 4 attempts, waiting Retry-After or 1, 2,
#     4 s; a Retry-After above 60 s is reported instead of waited for. A 429 error names Retry-After and,
#     when Confluence sends it, RateLimit-Reason. HTTPS is required, redirects are
#     refused (so credentials never leave the configured host), and the token is redacted from error
#     text. api paths stay relative to the base of their API family on the configured host.
#
#     Profiles keep url, email, default project and confluence_url in the config file; the token is
#     never stored. It comes from JIRA_API_TOKEN (else ATLASSIAN_API_TOKEN) or, on a terminal, a hidden
#     prompt. Precedence: option, then environment variable, then profile.
#
#     Confluence commands use the same account and token. Confluence lives on the Jira site URL, except
#     with a scoped token: a Jira gateway URL https://api.atlassian.com/ex/jira/<cloudId> maps to
#     https://api.atlassian.com/ex/confluence/<cloudId>. --confluence-url, CONFLUENCE_URL or the profile
#     confluence_url override the derived URL; give it without /wiki.
# COMMANDS
#     configure           save --url, --email, --project and --confluence-url into --profile (written
#                         immediately, mode 600)
#     profiles            print the config file
#     whoami              the authenticated account (GET /myself)
#     projects list       accessible projects; --limit N (default 0 = all)
#     projects get KEY    one project
#     projects types      issue types creatable in the default project
#     projects fields --type TYPE
#                         the create-screen fields for TYPE (name or id) in the default project
#     search JQL          issues matching JQL; --limit N (default 100, 0 = all pages);
#                         --fields LIST (default summary,status,issuetype,assignee,parent,labels)
#     fields              every field (system and custom) with its id; --contains TEXT filters by name
#     users QUERY         account ids matching QUERY; --limit N (default 50). Nothing is picked for you.
#     issue get KEY       one issue; --fields LIST (default *all)
#     issue create        a new issue of --type TYPE (default Task) in the default project
#     issue edit KEY      change only the fields given
#     issue delete KEY    --subtasks also deletes its subtasks (Jira refuses otherwise when it has any)
#     issue transitions KEY
#                         the transitions available now, with their fields
#     issue move KEY TRANSITION
#                         run an available transition (name or id); its required fields come from
#                         --fields-file
#     issue assign KEY    --account-id ID (exact; never guessed from a name) or --unassign
#     comments list KEY   --limit N (default 0 = all)
#     comments add KEY | edit KEY COMMENT_ID
#                         --body TEXT or --body-file FILE (- for stdin)
#     comments delete KEY COMMENT_ID
#     links types         the link types of the site
#     links list KEY      the links of one issue
#     links create SOURCE TARGET
#                         SOURCE <outward description of --type> TARGET; --type (default Blocks) is a link
#                         type name or id. The preview names the relationship, e.g. "A-1 blocks A-2".
#     links delete LINK_ID
#     confluence whoami   the authenticated Confluence account (GET /wiki/rest/api/user/current)
#     confluence longtask list
#                         long-running tasks (copy, archive, space delete); --limit N (default 0 = all).
#                         Table: id, name, status, percent, elapsed
#     confluence longtask get TASK_ID
#                         one task: percentageComplete, finished, successful, messages. --wait SECONDS
#                         (0 to 3600, default 0) polls every 2 s until it finishes, and fails (exit 1)
#                         when it is still running at the end or finished unsuccessfully
#     confluence search CQL
#                         content search over GET /wiki/rest/api/search (v2 has no search), following
#                         cursor links; --limit N results (default 100, 0 for all). --excerpt highlight|
#                         indexed|none|highlight_unescaped|indexed_unescaped; --include-archived-spaces adds
#                         archived spaces. CQL there no longer takes the user fields (user, user.fullname,
#                         user.accountid, user.userkey): such a query is refused before sending and pointed
#                         to users search. Table: id, type, title, space, modified
#     confluence users search CQL
#                         user search over GET /wiki/rest/api/search/user, paged by start and limit; takes
#                         only the user fields. --limit N users (default 100, 0 for all)
#     confluence users get|bulk
#                         get is GET /wiki/rest/api/user?accountId=ID. bulk is POST /wiki/api/v2/users-bulk
#                         with the comma-separated account ids, deduplicated, 100 per request; a read, so
#                         no --apply. Account ids are never looked up from names. Table: account_id,
#                         name, type, email, status
#     confluence groups   v1 /wiki/rest/api/group (list) and /group/ID/membersByGroupId (members),
#                         paged. add-member is POST /group/userByGroupId?groupId=ID {accountId};
#                         remove-member is DELETE with --apply --yes. Member changes need site admin,
#                         Confluence refuses them for app accounts, and they can take seconds to show
#     confluence tasks    inline tasks over v2 /wiki/api/v2/tasks with the storage body. list filters
#                         by --space, --page, --blogpost, --assignee and --status. complete and reopen
#                         PUT /tasks/ID {status}, which also adds a version to the page. Table: id,
#                         status, on, assignee, due, text
#     confluence templates
#                         v1 /wiki/rest/api/template. list reads /template/page (or /template/blueprint
#                         with --blueprint), global or for --space. create POSTs a page template with a
#                         storage body (plain text is converted; other formats are refused); without
#                         --space it is global and needs admin. update reads the template and PUTs it
#                         whole with the changes, because a partial PUT fails with HTTP 500; blueprints
#                         are refused. delete needs --apply --yes. Table: id, name, type, space,
#                         description
#     confluence watching|watch|unwatch
#                         GET, POST or DELETE /wiki/rest/api/user/watch/content/ID, /space/KEY or
#                         /label/NAME; a label must exist on some content. unwatch needs --apply --yes.
#                         The JSON content type the tool sends passes the XSRF check, so no
#                         X-Atlassian-Token header is needed
#     confluence states   v1 content states: get and clear use /content/ID/state?status=current (draft
#                         with --draft), available reads /content/ID/state/available, set PUTs {id} of an
#                         available state or {name, color} (which also saves a custom state for you).
#                         Each set or clear adds a page version; clear needs --apply --yes
#     confluence convert  convert a body with the v1 async converter (POST, then GET
#                         /wiki/rest/api/contentbody/convert/async/...). Not a write: it changes nothing
#                         and needs no --apply. --from atlas_doc_format|storage|editor; --to one of
#                         atlas_doc_format, editor, export_view, storage, styled_view, view. Supported:
#                         atlas_doc_format and storage to any other listed format, editor to storage;
#                         others fail before any request. --value TEXT or --value-file FILE (- for
#                         stdin) is the input, unchanged; ADF input must be a doc node. --wait SECONDS
#                         (0 to 3600, default 30) polls every 2 s; a result still pending at the end
#                         fails (exit 1) and stays available for 5 minutes
#     confluence spaces list
#                         spaces over v2 (GET /wiki/api/v2/spaces); --keys A,B, --type
#                         global|collaboration|knowledge_base|personal, --status current|archived,
#                         --limit N (default 0 = all)
#     confluence spaces get SPACE
#                         one space. SPACE is a space key, or a numeric space id (digits only); every
#                         command that takes a space resolves a key to its id with GET /spaces?keys=KEY
#     confluence spaces create
#                         POST /wiki/rest/api/space with --key and --name, and --description TEXT as
#                         plain text; --private creates a space only you can see (/space/_private)
#     confluence spaces update SPACE
#                         PUT /wiki/rest/api/space/KEY with only the given --name, --description and
#                         --homepage PAGE_ID
#     confluence spaces delete SPACE
#                         permanent deletion, not the trash (needs --apply --yes); Confluence runs it as
#                         a long task, and --wait SECONDS (0 to 3600, default 0) waits for it
#     confluence pages list
#                         pages of --space SPACE (GET /wiki/api/v2/spaces/ID/pages), or of every space
#                         (GET /pages); --title TEXT (exact title), --status current,archived,trashed,
#                         deleted, --limit N (default 0 = all)
#     confluence pages get PAGE_ID
#                         one page (GET /wiki/api/v2/pages/ID); --body-format storage|atlas_doc_format|
#                         view|export_view|styled_view|editor includes the body, --version N reads an
#                         older version. --body-out FILE writes only the body value (storage unless
#                         --body-format says otherwise) to FILE with mode 600, ready to edit and send
#                         back with pages update --body-file; it refuses an existing FILE without
#                         --overwrite
#     confluence pages children PAGE_ID
#                         direct children of any content type (GET /pages/ID/direct-children)
#     confluence pages descendants PAGE_ID
#                         descendants down to --depth N levels (1 to 10, Confluence default 2)
#     confluence pages ancestors PAGE_ID
#     confluence pages versions PAGE_ID
#     confluence pages version PAGE_ID NUMBER
#                         one version's number, author, date, message and minorEdit flag
#     confluence pages create
#                         POST /wiki/api/v2/pages in --space, under --parent PAGE_ID when given, as a
#                         draft with --draft; the body comes from the Confluence body options, or with
#                         --template from that template's storage body (template variables stay unfilled)
#     confluence pages update PAGE_ID
#                         reads the page, then PUT /wiki/api/v2/pages/ID with version.number = current + 1.
#                         --title, the body options and --message (version message) replace only what is
#                         given; the current title and storage body are kept otherwise. v2 has no
#                         minor-edit flag. HTTP 409 is never retried and is reported either as a version
#                         conflict (someone saved first; the error names the current version) or, when
#                         the version did not move, as a space that requires approval for published pages
#     confluence pages rename PAGE_ID TITLE
#                         PUT /wiki/api/v2/pages/ID/title, keeping the page status; 409 as for update
#     confluence pages delete PAGE_ID
#                         moves the page to the trash; --purge permanently deletes a page already in
#                         the trash. Both need --apply --yes
#     confluence pages move PAGE_ID
#                         PUT /wiki/rest/api/content/ID/move/POSITION/TARGET: append makes the page the
#                         last child of --target; before and after make it a sibling. Before or after a
#                         root page (no parent, like the space homepage) puts it at the top level of the
#                         space, outside the page tree; the preview warns and --apply then also needs --yes
#     confluence pages copy PAGE_ID
#                         POST /wiki/rest/api/content/ID/copy as a top-level page of --destination-space,
#                         a child of --destination-parent, or over the existing page --replace; --title
#                         names the copy. --include lists what else to copy, comma-separated from
#                         attachments, labels, permissions, properties and custom-contents; the parts
#                         not listed are not copied (without --include the server decides)
#     confluence pages copy-tree PAGE_ID
#                         POST /wiki/rest/api/content/ID/pagehierarchy/copy: copies the page and its
#                         descendants under --destination-parent as a long task. --title-prefix, and
#                         --title-search with --title-replace, rename the copies; --include as for copy,
#                         but parts not listed are never copied. --wait SECONDS polls the task
#     confluence pages archive PAGE_ID...
#                         POST /wiki/rest/api/content/archive for up to 300 distinct numeric ids, as a long
#                         task; --wait SECONDS polls it. Atlassian marks the endpoint Experimental; it needs
#                         a paid plan (Premium for more than one page) and the Archive permission on each
#                         page. List archived pages with pages list --status archived
#     confluence pages restore PAGE_ID
#                         PUT /wiki/api/v2/pages/ID with status current: puts a trashed or deleted page
#                         back, content unchanged. The API documents no restore for archived pages, so
#                         those are refused
#     confluence blogposts list|get|versions|version|create|update|delete|restore
#                         the pages commands of the same name over /wiki/api/v2/blogposts and
#                         /wiki/api/v2/spaces/ID/blogposts, with the same version and 409 handling.
#                         Blog posts have no parent, rename, tree, move, copy or archive; rename one with
#                         update --title. list --status takes current, trashed and deleted
#     confluence comments list
#                         footer then inline comments on a page (or --blogpost ID) over
#                         /wiki/api/v2/{pages|blogposts}/ID/{footer|inline}-comments, storage bodies;
#                         --kind narrows to one kind, --resolution open|reopened|resolved|dangling
#                         (comma-separated) needs --kind inline. Table: id, kind (footer, inline or
#                         reply), resolution (inline only), author, created, text (markup stripped)
#     confluence comments get|replies COMMENT_ID
#                         one comment (--body-format, default storage) or its replies; the kind is found
#                         by trying footer-comments, then inline-comments
#     confluence comments add
#                         a footer comment on a page or --blogpost, or a reply (--reply-to, which takes
#                         the parent's kind). --inline --selection TEXT anchors an inline comment to page
#                         text: --match-index N picks the zero-based occurrence, and the occurrence count
#                         Confluence requires is counted in the rendered page unless --match-count N
#                         gives it
#     confluence comments edit|resolve|reopen|delete COMMENT_ID
#                         edit replaces the body (version + 1, --message); resolve and reopen apply to
#                         inline comments only; 409 handling as for pages. delete needs --apply --yes
#     confluence attachments list|get
#                         attachments of a page (or --blogpost ID) over /wiki/api/v2/{pages|blogposts}/ID/
#                         attachments, filtered by --media-type and --filename, or one over
#                         /wiki/api/v2/attachments/ID. Table: id, title, media_type, bytes, version, comment
#     confluence attachments download ATTACHMENT_ID --out FILE
#                         streams GET /wiki/rest/api/content/PARENT/child/attachment/ID/download (the
#                         parent is read from the attachment) into FILE atomically with mode 600, following
#                         HTTPS redirects to media storage without credentials. --version N picks an older
#                         version; an existing FILE is replaced only with --overwrite. A read: no --apply
#     confluence attachments upload FILE
#                         POST /wiki/rest/api/content/ID/child/attachment as multipart/form-data with
#                         X-Atlassian-Token: nocheck. A file name already on the page is refused unless
#                         --replace, which PUTs and adds a new version. --comment is the version comment,
#                         --minor skips watcher notifications. The preview shows the file's name, size and
#                         media type, never its bytes
#     confluence attachments update-data ATTACHMENT_ID FILE
#                         POST .../child/attachment/ID/data: a new version from FILE; the attachment takes
#                         FILE's name
#     confluence attachments delete ATTACHMENT_ID
#                         DELETE /wiki/api/v2/attachments/ID moves it to the trash; --purge removes a trashed
#                         one. Needs --apply --yes
#     confluence labels list
#                         the labels on a page, --blogpost or --attachment over /wiki/api/v2/.../labels,
#                         optionally one --prefix. Table: id, prefix, name
#     confluence labels add LABELS
#                         POST /wiki/rest/api/content/ID/label with the comma-separated LABELS as global
#                         labels; labels already there stay. A label with whitespace is refused
#     confluence labels remove LABEL
#                         DELETE /wiki/rest/api/content/ID/label?name=LABEL, the form that keeps a '/' in
#                         the label. Archived content is refused first: Confluence does not remove labels
#                         from it. Needs --apply --yes
#     confluence labels pages|blogposts|attachments LABEL
#                         the content carrying LABEL over /wiki/api/v2/labels/ID/..., the label id read
#                         from GET /wiki/rest/api/label?name=LABEL; --space narrows pages and blog posts
#     confluence properties list|get|set|delete
#                         content properties over /wiki/api/v2/{KIND}/ID/properties. --on page (default),
#                         blogpost, attachment, comment, space (ID may be a key), whiteboard, database,
#                         folder or custom-content. get, set and delete find the property by KEY. set
#                         creates a missing key (POST) or replaces the value at the next version (PUT,
#                         --message); the value is JSON from --value or --value-file and is refused unless
#                         it parses. A 409 is reported as a version conflict. delete needs --apply --yes.
#                         Table: id, key, version, value
#     confluence permissions get|list|state
#                         direct restrictions over /wiki/api/v2/{KIND}/ID/restriction-state and
#                         .../permissions; --on page (default), blogpost, database, whiteboard or folder.
#                         get returns {state, permissions}; list filters by --operation and one --user or
#                         --group (table: operation, principal_type, principal_id, created); state reads
#                         the state, or sets OPEN, EDIT_RESTRICTED or VIEW_RESTRICTED with a PUT
#     confluence permissions add|set
#                         add (POST) grants --operation to each --user and --group and keeps the other
#                         principals; a principal holds one operation, so adding read to one that has
#                         update downgrades it. set (PUT) replaces every direct permission with the ones
#                         given
#     confluence permissions remove
#                         DELETE .../permissions for one --user or --group (only that --operation when
#                         given), or --all for every direct permission. Needs --apply --yes
#                         Confluence rejects a write that removes your own access unless
#                         --allow-self-lockout is given, and the tool requires --yes with it. The Free
#                         plan refuses permission writes
#     confluence space-permissions available|list
#                         GET /wiki/api/v2/space-permissions (the permissions the site defines) or
#                         /wiki/api/v2/spaces/ID/permissions (assignments; table: id, principal_type,
#                         principal_id, operation, target)
#     confluence space-permissions add|remove
#                         POST /wiki/rest/api/space/KEY/permission with one --user or --group (name or id)
#                         and an --operation/--target pair v1 documents: create and delete on page,
#                         blogpost, comment or attachment (delete also space), read, export, administer
#                         and restrict_content on space, archive on page; other pairs are refused before
#                         sending. remove is DELETE .../permission/ID with --apply --yes. Needs space
#                         admin; removing read space removes all of a principal's space permissions
#     confluence folders|whiteboards|databases|smart-links
#                         v2 /folders, /whiteboards, /databases and /embeds (smart links). get is GET .../ID;
#                         children, ancestors and descendants (--depth) are .../ID/direct-children,
#                         /ancestors and /descendants. create POSTs spaceId, title and parentId (default
#                         parent: the space homepage); smart links also need an http or https
#                         --embed-url. delete moves the item to the trash; --purge permanently deletes an
#                         item already in the trash through v1 DELETE /wiki/rest/api/content/ID?status=
#                         trashed. v2 cannot list these by space, so list is a v1 CQL search for
#                         type=folder|whiteboard|database|embed in the space (table: search columns)
#     api METHOD PATH     any JSON request, PATH relative to the base of --api FAMILY (query string
#                         allowed): jira (/rest/api/3, the default), confluence (/wiki/api/v2) or
#                         confluence-v1 (/wiki/rest/api). --data-file FILE is the JSON body (not for
#                         GET). Not paginated.
# OPTIONS
#     Global options are accepted before the command, between its words, or at the end:
#     --profile NAME      profile to use (default JIRA_PROFILE, else default)
#     --config FILE       config file (default JIRA_CONFIG, else $XDG_CONFIG_HOME/jira-cli/config.json)
#     --url URL           site base URL, e.g. https://example.atlassian.net; a scoped API token needs
#                         https://api.atlassian.com/ex/jira/<cloudId>
#     --email EMAIL       Atlassian account email (Basic auth user)
#     --project KEY       default project for projects types/fields and issue create
#     --confluence-url URL
#                         Confluence base URL without /wiki (default: derived from --url)
#     --format json|table output format (default json; table cuts cells at 100 characters)
#     --timeout SECONDS   per-request timeout (default 45)
#     --version           print the version and exit
#
#     Writes:
#     --apply             send the write (default: preview only)
#     --dry-run           preview only (the default, stated explicitly)
#     --yes               required with --apply for any deletion
#
#     Confluence body options (pages, blog posts, comments):
#     --body TEXT         plain text, one <p> per line, XML-escaped and sent as storage; Markdown and
#                         markup are not interpreted
#     --body-file FILE    UTF-8 file, or - for stdin, read in --body-format
#     --body-format plain|storage|atlas_doc_format|wiki
#                         format of --body-file (default plain, converted like --body); the others are
#                         sent unchanged, after checking that ADF is a doc node
#
#     Field options (issue create, issue edit):
#     --summary TEXT
#     --description TEXT | --description-file FILE
#                         plain text (FILE may be -); --description "" clears it
#     --fields-file FILE  JSON object of raw fields (no "fields" wrapper); the options above override
#                         the same keys
#     --parent KEY        parent epic, or parent issue of a subtask
#     --parent-field auto|parent|FIELD_ID
#                         field that carries --parent (default auto: parent, else the one legacy Epic Link)
#     --labels A,B | --clear-labels
#                         replace the whole label list (labels may not contain whitespace)
#     --priority NAME
#
#     Other command options: --limit, --fields, --type, --contains, --subtasks, --account-id, --unassign,
#     --body, --body-file, --fields-file (issue move), --api, --data-file, --wait, --from, --to, --value,
#     --value-file, --keys, --status, --key, --name, --private, --homepage, --description (spaces),
#     --space, --title, --version, --body-out, --overwrite, --depth, --parent, --draft, --message,
#     --purge, --position, --target, --destination-space, --destination-parent, --replace, --include,
#     --title-prefix, --title-search, --title-replace, --excerpt, --include-archived-spaces, --kind,
#     --resolution, --blogpost, --reply-to, --inline, --selection, --match-index, --match-count,
#     --media-type, --filename, --out, --comment, --minor, --replace, --attachment, --prefix, --on,
#     --user, --group, --operation, --all, --allow-self-lockout, --target, --embed-url, --page,
#     --assignee, --account-id, --template, --blueprint, --id and --color, as listed under COMMANDS.
# ENVIRONMENT
#     JIRA_API_TOKEN      the API token (https://id.atlassian.com/manage-profile/security/api-tokens);
#                         required when stdin is not a terminal, including --body-file -
#     ATLASSIAN_API_TOKEN the API token when JIRA_API_TOKEN is unset (the name confluence-export reads)
#     JIRA_URL, JIRA_EMAIL, JIRA_PROJECT
#                         override the profile's url, email and project
#     ATLASSIAN_EMAIL     the email when JIRA_EMAIL is unset
#     CONFLUENCE_URL      overrides the profile's confluence_url
#     JIRA_PROFILE        profile when --profile is not given
#     JIRA_CONFIG         config file when --config is not given
#     XDG_CONFIG_HOME     base of the default config path (default ~/.config)
#     ST_ROOT, ST_VAR, ST_RUN_ID — set by the launcher; not used.
# FILES
#     $XDG_CONFIG_HOME/jira-cli/config.json
#                         {"profiles": {"NAME": {"url": ..., "email": ..., "project": ...,
#                         "confluence_url": ...}}}
#     tools/jira-cli/examples/
#                         sample --fields-file, --description-file, --body-file and --data-file inputs:
#                         page-body.storage.html (--body-format storage), page-body.adf.json
#                         (--body-format atlas_doc_format) and space-permission.json (a v1 space
#                         permission for api POST /space/KEY/permission --api confluence-v1)
# EXIT STATUS
#     0 success or preview; 1 Jira or Confluence API, network or validation error (JSON on stderr); 2 invalid
#     arguments; 130 interrupted.
# EXAMPLES
#     jira-cli configure --url https://example.atlassian.net --email me@example.com --project KAN
#     read -rsp 'Jira API token: ' JIRA_API_TOKEN && export JIRA_API_TOKEN
#     jira-cli whoami
#     jira-cli search 'project = KAN AND statusCategory != Done ORDER BY priority DESC' --format table
#     jira-cli issue create --type Task --summary "Review the import" --parent KAN-4          # preview
#     jira-cli issue create --type Task --summary "Review the import" --parent KAN-4 --apply  # create
#     jira-cli issue move KAN-10 "Start work" --apply
#     jira-cli links create KAN-10 KAN-11 --type Blocks --apply
#     jira-cli api GET '/mypermissions?projectKey=KAN&permissions=CREATE_ISSUES'
#     jira-cli confluence pages list --space DOC --format table
#     jira-cli confluence pages create --space DOC --title Notes --parent 4 \
#         --body-file tools/jira-cli/examples/page-body.storage.html --body-format storage --apply
#     jira-cli confluence pages update 5 --body-file tools/jira-cli/examples/page-body.adf.json \
#         --body-format atlas_doc_format --message 'Rewrite intro' --apply
#     jira-cli confluence search 'type = page AND space = DOC AND text ~ "release"' --format table
#     jira-cli confluence attachments download att9 --out notes.pdf
# KEYWORDS
#     jira atlassian issue ticket tracker jql search epic comment transition workflow assign link api cli
#     confluence wiki space page blogpost cql attachment label restriction template
# SEE ALSO
#     confluence-export - st-man - https://developer.atlassian.com/cloud/jira/platform/rest/v3/ -
#     https://developer.atlassian.com/cloud/confluence/rest/v2/ -
#     https://developer.atlassian.com/cloud/confluence/rest/v1/
# MANPAGE <<<
from __future__ import annotations

from jira_cli.cli import main

if __name__ == '__main__':
    raise SystemExit(main())
