#!/usr/bin/env python3
"""Self-test for gh-clone — run: python3 test_gh_clone.py

Fully offline: exercises the pure URL/list logic (validate_url, repo_parts,
load_urls) plus a --dry-run pass through main(). No network, no git clone.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import main as M  # noqa: E402

OK: list[tuple[str, bool]] = []


def check(name: str, cond: object) -> None:
    OK.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


def raises(fn) -> bool:
    try:
        fn()
        return False
    except Exception:
        return True


# ── validate_url ─────────────────────────────────────────────────────
for good in (
    "https://github.com/owner/repo",
    "https://github.com/owner/repo.git",
    "http://www.github.com/owner/repo/",
    "git@github.com:owner/repo.git",
):
    check(f"validate_url ok: {good}", M.validate_url(good) is None)

for bad in (
    "https://gitlab.com/owner/repo",
    "https://github.com/owner",
    "ftp://github.com/owner/repo",
    "not a url",
):
    check(f"validate_url rejects: {bad}", raises(lambda b=bad: M.validate_url(b)))

# ── repo_parts ───────────────────────────────────────────────────────
check("repo_parts https .git", M.repo_parts("https://github.com/o/r.git") == ("o", "r"))
check("repo_parts https trailing slash", M.repo_parts("https://github.com/o/r/") == ("o", "r"))
check("repo_parts ssh", M.repo_parts("git@github.com:o/r.git") == ("o", "r"))

# ── load_urls ────────────────────────────────────────────────────────
with tempfile.TemporaryDirectory() as _td:
    tmp = Path(_td)

    txt = tmp / "repos.txt"
    txt.write_text(
        "# a comment\n"
        "https://github.com/o/a\n"
        "\n"
        "https://github.com/o/b\n"
        "https://github.com/o/a\n",  # duplicate
        encoding="utf-8",
    )
    urls = M.load_urls(txt)
    check("load_urls txt: comments/blanks skipped, deduped",
          urls == ["https://github.com/o/a", "https://github.com/o/b"])

    jlist = tmp / "repos.json"
    jlist.write_text(json.dumps(["https://github.com/o/a", "https://github.com/o/b"]), encoding="utf-8")
    check("load_urls json array", M.load_urls(jlist) == ["https://github.com/o/a", "https://github.com/o/b"])

    jobj = tmp / "repos-obj.json"
    jobj.write_text(json.dumps({"repos": ["https://github.com/o/c"]}), encoding="utf-8")
    check("load_urls json {repos:[...]}", M.load_urls(jobj) == ["https://github.com/o/c"])

    jbad = tmp / "bad.json"
    jbad.write_text(json.dumps({"nope": 1}), encoding="utf-8")
    check("load_urls rejects wrong json shape", raises(lambda: M.load_urls(jbad)))

    check("load_urls missing file raises", raises(lambda: M.load_urls(tmp / "nope.txt")))

    # ── main() --dry-run: no network, no clone, exit 0, prints dest ──
    dest = tmp / "out"
    rc = M.main([str(txt), "-o", str(dest), "--dry-run"])
    check("main --dry-run exits 0", rc == 0)
    check("main --dry-run creates dest dir", dest.is_dir())
    check("main --dry-run clones nothing", not any(dest.rglob("*")))


n_fail = sum(1 for _, c in OK if not c)
print(f"\n{len(OK) - n_fail}/{len(OK)} passed")
sys.exit(1 if n_fail else 0)
