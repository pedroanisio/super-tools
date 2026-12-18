# super-tools — global checks.
#
# `make check` is THE gate and the default goal. It asserts every tool conforms
# to the super-tools concepts (embedded MANPAGE + --help, bin/ hygiene, kebab-case
# names, a launcher per multi-file tool, var/ purity), that every sub-README
# links back to the root README.md and that every relative Markdown link
# resolves, and runs every lint and test suite the gate covers: Python, shell,
# Rust and TypeScript lint; the repo unittest suite, the per-tool Python
# self-tests (tools/*/test_*.py; a tool with its own Makefile runs its own
# `make check` in its .venv), the Node suites and the Rust crate tests. The
# heavier per-tool pytest suites (tools/*/tests, `make test-tools`) are not part
# of it; `make check-all` runs the gate plus those.
#
# `make help` lists the targets. It reads them from the `## target: description`
# comment directly above each target, so that comment is the one place a target
# is described (tests/test_makefile_help.py fails on a phony target without one).
#
# The _ingest_bin/ landing zone is intentionally EXEMPT — it holds raw drops that
# have not been refactored into conforming tools yet (and is git-ignored).

SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c
.ONESHELL:
.SILENT:
.DEFAULT_GOAL := check
PY := $(CURDIR)/.venv/bin/python
MAKEFILE_PATH := $(lastword $(MAKEFILE_LIST))

.PHONY: check check-all conform lint test test-selftests test-node test-tools deps-test ts-deps android stmt-package stmt-vendor docs venv help

## check: the gate (default goal): conform + lint + test
check: conform lint test
	echo "✓ all checks passed"

## check-all: the gate + the heavier per-tool pytest suites (test-tools)
check-all: check test-tools

## venv: guard the other targets run first: fail unless .venv exists (./setup.sh creates it)
venv:
	test -x "$(PY)" || { echo "missing venv at $(PY) — run ./setup.sh (it creates .venv and installs requirements-dev.txt)"; exit 1; }

## conform: every tool is strict to the super-tools concepts (MANPAGE + --help, env vars and flags documented, bin/ hygiene, names, launchers, var/ purity), README.md is current, every sub-README links back to it, relative Markdown links resolve, every CHANGELOG.md is well formed and docstring coverage holds its floors
conform: venv
	echo "==> conform: MANPAGE + --help gate (st-man --check)"
	bin/st-man --check
	echo "==> conform: every env var a tool reads is in its ENVIRONMENT section (st-man --check-env)"
	bin/st-man --check-env
	echo "==> conform: every flag a tool defines is in its SYNOPSIS, OPTIONS or COMMANDS (st-man --check-flags)"
	bin/st-man --check-flags
	echo "==> conform: bin/ entries are executable and have a shebang"
	fail=0
	for f in bin/*; do
	  [ -x "$$f" ] || { echo "  not executable: $$f"; fail=1; }
	  head -1 "$$f" | grep -q '^#!' || { echo "  no shebang: $$f"; fail=1; }
	done
	[ $$fail -eq 0 ]
	echo "==> conform: tool names are lowercase kebab-case"
	fail=0
	for f in bin/*; do
	  n=$$(basename "$$f")
	  printf '%s' "$$n" | grep -qE '^[a-z0-9]+(-[a-z0-9]+)*$$' || { echo "  bad name: $$n"; fail=1; }
	done
	[ $$fail -eq 0 ]
	echo "==> conform: every multi-file tool (tools/<name>) has a bin/<name> launcher"
	fail=0
	for d in tools/*/; do
	  n=$$(basename "$$d")
	  [ -e "bin/$$n" ] || { echo "  missing launcher: bin/$$n (for $$d)"; fail=1; }
	done
	[ $$fail -eq 0 ]
	echo "==> conform: var/ purity (nothing committed under var/ except .gitignore)"
	tracked=$$(git ls-files var/ | grep -v '^var/\.gitignore$$' || true)
	[ -z "$$tracked" ] || { echo "  committed under var/: $$tracked"; exit 1; }
	echo "==> conform: README.md generated blocks are current (scripts/readme_sync.py --check)"
	$(PY) scripts/readme_sync.py --check
	echo "==> conform: every README below the root links back to README.md (scripts/md_links.py backlinks)"
	$(PY) scripts/md_links.py backlinks
	echo "==> conform: relative links in tracked Markdown resolve (scripts/md_links.py relative)"
	$(PY) scripts/md_links.py relative
	echo "==> conform: CHANGELOG.md sections are well formed, newest first, and match the manifest version (scripts/changelog_check.py)"
	$(PY) scripts/changelog_check.py
	echo "==> conform: docstring coverage per package at its floor (scripts/docstring_ratchet.py; floors in scripts/docstring_floors.json)"
	$(PY) scripts/docstring_ratchet.py
	echo "✓ conform"

## lint: ruff error classes + python byte-compile + shell syntax + rust clippy + typescript (tsc)
lint: venv
	echo "==> lint: ruff error classes (E9 syntax, F63/F7/F82 logic)"
	if [ -x "$(CURDIR)/.venv/bin/ruff" ]; then
	  "$(CURDIR)/.venv/bin/ruff" check --select E9,F63,F7,F82 tools super_tools tests scripts
	else
	  echo "  FAIL: ruff not installed — run ./setup.sh (installs requirements-dev.txt)"; exit 1
	fi
	echo "==> lint: python byte-compile (syntax)"
	$(PY) -m compileall -q tools super_tools tests scripts
	echo "==> lint: shell syntax (bin/)"
	for f in bin/*; do sh -n "$$f"; done
	echo "==> lint: rust format (cargo fmt --check per crate)"
	fail=0
	for m in tools/*/Cargo.toml; do
	  [ -f "$$m" ] || continue
	  td=$$(dirname "$$m")
	  if out=$$( cargo fmt --check --manifest-path "$$m" 2>&1 ); then
	    echo "  OK   $$td"
	  else
	    echo "  FAIL $$td (cargo fmt --check — fix formatting; if rustfmt is missing, run rustup component add rustfmt)"
	    printf '%s\n' "$$out"; fail=1
	  fi
	done
	[ $$fail -eq 0 ]
	echo "==> lint: rust clippy (tools/*/Cargo.toml — each crate's own lint config)"
	fail=0
	if command -v cargo >/dev/null 2>&1; then
	  for m in tools/*/Cargo.toml; do
	    [ -f "$$m" ] || continue
	    td=$$(dirname "$$m")
	    if out=$$( cargo clippy --manifest-path "$$m" --all-targets --quiet 2>&1 ); then
	      if printf '%s' "$$out" | grep -q 'warning'; then
	        echo "  FAIL $$td (clippy warnings — fix the diagnostics below)"; printf '%s\n' "$$out"; fail=1
	      else
	        echo "  OK   $$td"
	      fi
	    else
	      echo "  FAIL $$td (clippy — fix the diagnostics below)"; printf '%s\n' "$$out"; fail=1
	    fi
	  done
	else
	  echo "  FAIL: cargo not installed — install Rust with cargo and the clippy component"; fail=1
	fi
	[ $$fail -eq 0 ]
	echo "==> lint: typescript (tools/*/tsconfig.json)"
	if command -v node >/dev/null 2>&1; then
	  fail=0
	  for c in tools/*/tsconfig.json; do
	    [ -f "$$c" ] || continue
	    td=$$(dirname "$$c")
	    if [ ! -x "$$td/node_modules/.bin/tsc" ]; then
	      echo "  FAIL $$td (no tsc: run npm ci --ignore-scripts --prefix $$td, or make ts-deps)"; fail=1; continue
	    fi
	    if out=$$( "$$td/node_modules/.bin/tsc" -p "$$td/tsconfig.json" 2>&1 ); then
	      echo "  OK   $$td"
	    else
	      echo "  FAIL $$td (tsc)"; printf '%s\n' "$$out"; fail=1
	    fi
	  done
	  [ $$fail -eq 0 ]
	else
	  echo "  FAIL: node not installed — install Node.js (including npm), then run make ts-deps"; exit 1
	fi
	echo "✓ lint"

## test: repo unittest suite + per-tool python self-tests + node suites + rust cargo test
# (output captured; shown only on failure, so a green run stays quiet)
test: venv
	echo "==> test: repo unittest suite (tests/)"
	if out=$$( $(PY) -m unittest discover -s tests -p 'test_*.py' 2>&1 ); then
	  printf '%s\n' "$$out" | grep -E '^(Ran |OK$$)' | sed 's/^/  /' || true
	else
	  printf '%s\n' "$$out"; exit 1
	fi
	$(MAKE) -s -f "$(MAKEFILE_PATH)" test-selftests
	$(MAKE) -s -f "$(MAKEFILE_PATH)" test-node
	echo "==> test: rust crates (tools/*/Cargo.toml)"
	if command -v cargo >/dev/null 2>&1; then
	  for m in tools/*/Cargo.toml; do
	    [ -f "$$m" ] || continue
	    td=$$(dirname "$$m")
	    if out=$$( cargo test --manifest-path "$$m" --quiet 2>&1 ); then
	      sum=$$(printf '%s\n' "$$out" | $(PY) scripts/cargo_test_summary.py) \
	        || { echo "  FAIL $$td (passed, but its cargo summary is unreadable)"; exit 1; }
	      echo "  PASS $$td$${sum:+ ($$sum)}"
	    else
	      echo "  FAIL $$td"; printf '%s\n' "$$out"; exit 1
	    fi
	  done
	else
	  echo "  SKIP: cargo not installed"
	fi
	echo "✓ test"

## test-selftests: the per-tool Python self-tests (tools/*/test_*.py); a tool with its own Makefile runs its own `make check` in its own .venv instead
test-selftests:
	echo "==> test: per-tool self-test scripts (tools/*/test_*.py)"
	for t in $$(find tools -maxdepth 2 -name 'test_*.py' | sort); do
	  td=$$(dirname "$$t")
	  [ -f "$$td/Makefile" ] && continue
	  if out=$$( cd "$$td" && "$(PY)" "$$(basename "$$t")" 2>&1 ); then
	    sum=$$(printf '%s\n' "$$out" | grep -oE '[0-9]+/[0-9]+ passed' | tail -1 || true)
	    echo "  PASS $$t $${sum:+($$sum)}"
	  else
	    echo "  FAIL $$t"; printf '%s\n' "$$out"; exit 1
	  fi
	done
	# A tool with its own Makefile has its own venv and dependencies; its gate runs its self-tests.
	for td in $$(find tools -maxdepth 2 -name 'test_*.py' -exec dirname {} \; | sort -u); do
	  [ -f "$$td/Makefile" ] || continue
	  if [ ! -x "$$td/.venv/bin/python" ]; then
	    echo "  SKIP $$td: no $$td/.venv (create it as $$td/README.md says, then make -C $$td check)"; continue
	  fi
	  if out=$$( $(MAKE) -s -C "$$td" check 2>&1 ); then
	    echo "  PASS $$td (make -C $$td check)"
	  else
	    echo "  FAIL $$td (make -C $$td check)"; printf '%s\n' "$$out"; exit 1
	  fi
	done

## test-node: the node suites (tools/*/test/*.test.ts and *.test.js); a failing suite prints node's failing-tests report
test-node:
	echo "==> test: node suites (tools/*/test/*.test.ts, *.test.js)"
	# Half the processors: a test file spawns node children of its own, so one file per processor runs about twice
	# as many busy processes as the machine has, and the suites' time limits then measure the machine, not the code.
	jobs=$$(( ( $$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2) + 1 ) / 2 ))
	suites=()
	for d in $$(find tools -maxdepth 2 -type d -name test | sort); do
	  [ -n "$$(ls "$$d"/*.test.ts "$$d"/*.test.js 2>/dev/null)" ] && suites+=("$$d")
	done
	[ $${#suites[@]} -gt 0 ] || exit 0
	command -v node >/dev/null || { echo "  FAIL: node is not installed"; exit 1; }
	# A tool's package.json engines.node is the Node its suite needs. Check every suite before running any, so an
	# old Node on PATH is named at once instead of surfacing as assertion failures after the long suites have run.
	have=$$(node --version)
	version='^v([0-9]+)\.([0-9]+)\.([0-9]+)'
	range='^>=([0-9]+)(\.([0-9]+))?(\.([0-9]+))?$$'
	[[ $$have =~ $$version ]] || { echo "  FAIL: cannot read the Node version from \"$$have\""; exit 1; }
	h1=$$((10#$${BASH_REMATCH[1]})) h2=$$((10#$${BASH_REMATCH[2]})) h3=$$((10#$${BASH_REMATCH[3]}))
	for d in "$${suites[@]}"; do
	  package="$$(dirname "$$d")/package.json"
	  [ -f "$$package" ] || continue
	  want=$$(node -p 'JSON.parse(require("fs").readFileSync(process.argv[1], "utf8")).engines?.node ?? ""' "$$package")
	  [ -n "$$want" ] || continue
	  if ! [[ $$want =~ $$range ]]; then
	    echo "  FAIL $$d: $$package engines.node is \"$$want\"; the gate reads only >=X[.Y[.Z]]"; exit 1
	  fi
	  w1=$$((10#$${BASH_REMATCH[1]})) w2=$$((10#$${BASH_REMATCH[3]:-0})) w3=$$((10#$${BASH_REMATCH[5]:-0}))
	  if (( h1 < w1 || (h1 == w1 && (h2 < w2 || (h2 == w2 && h3 < w3))) )); then
	    echo "  FAIL $$d: needs Node $$want ($$package engines.node), found $$have"; exit 1
	  fi
	done
	for d in "$${suites[@]}"; do
	  files=$$(ls "$$d"/*.test.ts "$$d"/*.test.js 2>/dev/null) || true
	  if out=$$( node --test --test-concurrency=$$jobs --test-reporter=spec --disable-warning=ExperimentalWarning $$files 2>&1 ); then
	    echo "  PASS $$d ($$(printf '%s\n' "$$out" | grep -oE '^ℹ pass [0-9]+' | grep -oE '[0-9]+') passed)"
	  else
	    echo "  FAIL $$d"
	    # node ends its output with a report of each failing test: location, message, diff, stack. Print that
	    # report; when node failed before writing one (a crash, a bad flag), print all of its output.
	    report=$$(printf '%s\n' "$$out" | sed -n '/^✖ failing tests:/,$$p')
	    printf '%s\n' "$${report:-$$out}"; exit 1
	  fi
	done

## test-tools: the README examples, then the heavier per-tool pytest suites (opt-in; run deps-test first, plus each tool's dev deps)
test-tools: venv
	echo "==> test-tools: README.md examples (tests/test_readme_examples.py; also part of make test)"
	$(PY) -m unittest tests.test_readme_examples
	echo "==> test-tools: per-tool pytest suites (tools/*/tests)"
	if ! $(PY) -c 'import pytest' >/dev/null 2>&1; then
	  echo "  SKIP: pytest not in .venv — run 'make deps-test' (plus each tool's requirements-dev)."
	  exit 0
	fi
	for d in tools/*/tests; do
	  [ -d "$$d" ] || continue
	  td=$$(dirname "$$d")
	  echo "  == pytest $$td"
	  ( cd "$$td" && "$(PY)" -m pytest -q )
	done
	echo "✓ test-tools"

## deps-test: install pytest into .venv (for test-tools)
deps-test:
	echo "==> installing pytest into .venv"
	VIRTUAL_ENV="$(CURDIR)/.venv" uv pip install pytest

## ts-deps: npm ci --ignore-scripts each tools/*/tsconfig.json project (installs the tsc that lint runs)
ts-deps:
	for c in tools/*/tsconfig.json; do
	  [ -f "$$c" ] || continue
	  td=$$(dirname "$$c")
	  echo "==> npm ci --ignore-scripts --prefix $$td"
	  npm ci --ignore-scripts --prefix "$$td"
	done

## android: test and build the govern remote Android app (debug APK); needs a JDK 17+ and an Android SDK (ANDROID_HOME)
android:
	test -n "$${ANDROID_HOME:-}" || test -f tools/govern/android/local.properties || { echo "set ANDROID_HOME to an Android SDK (platform 35), or write sdk.dir= in tools/govern/android/local.properties"; exit 1; }
	cd tools/govern/android && ./gradlew --no-daemon -q testDebugUnitTest assembleDebug
	echo "✓ android: tools/govern/android/app/build/outputs/apk/debug/app-debug.apk"

## stmt-package: build the standalone stmt archive and its SHA256SUMS in generated/stmt-package/ (Node alone runs it)
stmt-package:
	cd tools/stmt && node scripts/package.js --out ../../generated/stmt-package

## stmt-vendor: replace tools/stmt with a clean copy of github.com/pedroanisio/stmt at REF (default main); records the commit in tools/stmt/VENDORED.md
stmt-vendor:
	cache=var/stmt-upstream; ref="$${REF:-main}"
	if [ -d "$$cache/.git" ]; then git -C "$$cache" fetch -q origin; else git clone -q https://github.com/pedroanisio/stmt.git "$$cache"; fi
	git -C "$$cache" checkout -q --detach "$$(git -C "$$cache" rev-parse --verify -q "origin/$$ref" || git -C "$$cache" rev-parse --verify "$$ref")"
	commit=$$(git -C "$$cache" rev-parse HEAD)
	rsync -a --delete --exclude .git --exclude VENDORED.md "$$cache/" tools/stmt/
	printf '%s\n' '# Vendored: stmt' '' 'This directory is a copy of https://github.com/pedroanisio/stmt. Change it there, then run `make stmt-vendor REF=<ref>`;' 'an edit made here is overwritten by the next sync.' '' 'bin/stmt of this repository keeps its own copy of the manpage for st-man: when the manpage in tools/stmt/bin/stmt changes, carry the change over.' '' "Commit: $$commit" > tools/stmt/VENDORED.md
	echo "tools/stmt is stmt at $$commit"

## docs: regenerate README.md's generated blocks (tree, tool index, make targets)
docs: venv
	$(PY) scripts/readme_sync.py

## help: list these targets (read from the `## target:` comment above each one)
help:
	echo "super-tools make targets (default: check):"
	awk '/^## [a-z][a-z0-9-]*: / { sub(/^## /, ""); i = index($$0, ": "); printf "  make %-11s %s\n", substr($$0, 1, i - 1), substr($$0, i + 2) }' "$(MAKEFILE_PATH)"
