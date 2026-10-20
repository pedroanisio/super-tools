---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5.5 via Claude Code"
  date: "2026-10-14"
---

# gh-clone

Part of [super-tools](../../README.md).

Clones many GitHub repositories in parallel from a list file. The repositories
land in `<DIR>/<owner>/<repo>`.

The list is either TXT or JSON:

- TXT: one URL per line; `#` comments are allowed.
- JSON: a URL array, or an object with a `"repos"` array.

How each URL is handled:

- Only `https` and `git@` github.com URLs are accepted.
- Duplicate URLs are dropped.
- Each clone retries with backoff.
- A repository that is already present is skipped, or fast-forward pulled with
  `--update-existing`.

Progress goes to stderr, and the destination directory is printed on stdout.
Without `-o`, clones go under the git-ignored `var/out/gh-clone/<run-id>/`.

Stdlib Python plus the `git` binary.

<!-- readme-example: skip: needs repos.txt and repos.json and talks to the network -->
```sh
gh-clone repos.txt -o ~/src
gh-clone repos.json --depth 1 --workers 8
gh-clone repos.txt --update-existing -o ~/src
gh-clone repos.txt --dry-run
```

The other flags:

- `-w/--workers N` (default 4);
- `--depth N`;
- `--branch B`;
- `--retries N` (default 2);
- `--timeout S`, per git command (default 1800);
- `--log-file FILE`.

Exit status:

- 0: every repository was cloned, updated or skipped;
- 1: one or more failed;
- 2: usage error (bad option, missing argument, invalid value);
- 3: a bad input file (including an empty list), or git unavailable.

The manpage is the `MANPAGE` block in [main.py](main.py). Read it with
`gh-clone --help` or `st-man gh-clone`. The tests are in
[test_gh_clone.py](test_gh_clone.py).
