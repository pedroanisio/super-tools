# super-tools — global checks.
#
# `make check` is THE gate. It asserts every tool conforms to the super-tools
# concepts (embedded MANPAGE + --help, bin/ hygiene, kebab-case names, a launcher
# per multi-file tool, var/ purity) and runs the lint + test suites.
#
#   make check        conform + lint + test            (default; the gate)
#   make conform      super-tools concept conformance
#   make lint         ruff error classes + py compile + shell syntax + rust clippy
#                     + typescript (tsc per tools/*/tsconfig.json)
#   make test         repo unittest suite + per-tool self-tests + rust cargo test
#   make test-tools   heavier per-tool pytest suites (needs their dev deps)
#   make check-all    check + test-tools
#   make deps-test    install pytest into .venv (for test-tools)
#   make ts-deps      npm ci --ignore-scripts each tools/*/tsconfig.json project (its tsc, for lint)
#   make help         this list
#
# The _ingest_bin/ landing zone is intentionally EXEMPT — it holds raw drops that
# have not been refactored into conforming tools yet (and is git-ignored).

SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c
.ONESHELL:
.SILENT:
.DEFAULT_GOAL := check
PY := $(CURDIR)/.venv/bin/python

.PHONY: check check-all conform lint test test-tools deps-test ts-deps venv help

## check: run the full gate
check: conform lint test
	echo "✓ all checks passed"

## check-all: gate + heavier per-tool pytest suites
check-all: check test-tools

venv:
	test -x "$(PY)" || { echo "missing venv at $(PY) — run ./setup.sh"; exit 1; }

## conform: assert every tool is strict to the super-tools concepts
conform: venv
	echo "==> conform: MANPAGE + --help gate (st-man --check)"
	bin/st-man --check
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
	echo "✓ conform"

## lint: ruff error classes + python byte-compile + shell syntax + rust clippy + typescript
lint: venv
	echo "==> lint: ruff error classes (E9 syntax, F63/F7/F82 logic)"
	if command -v ruff >/dev/null 2>&1; then
	  ruff check --select E9,F63,F7,F82 tools super_tools tests
	else
	  echo "  SKIP: ruff not installed"
	fi
	echo "==> lint: python byte-compile (syntax)"
	$(PY) -m compileall -q tools super_tools tests
	echo "==> lint: shell syntax (bin/)"
	for f in bin/*; do sh -n "$$f"; done
	echo "==> lint: rust clippy (tools/*/Cargo.toml — each crate's own lint config)"
	if command -v cargo >/dev/null 2>&1; then
	  for m in tools/*/Cargo.toml; do
	    [ -f "$$m" ] || continue
	    td=$$(dirname "$$m")
	    if out=$$( cargo clippy --manifest-path "$$m" --all-targets --quiet 2>&1 ); then
	      if printf '%s' "$$out" | grep -q 'warning'; then echo "  WARN $$td (clippy warnings)"; else echo "  OK   $$td"; fi
	    else
	      echo "  FAIL $$td (clippy)"; printf '%s\n' "$$out"; exit 1
	    fi
	  done
	else
	  echo "  SKIP: cargo not installed"
	fi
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
	  echo "  SKIP: node not installed"
	fi
	echo "✓ lint"

## test: repo unittest suite + per-tool self-test scripts
## (output captured; shown only on failure, so a green run stays quiet)
test: venv
	echo "==> test: repo unittest suite (tests/)"
	if out=$$( $(PY) -m unittest discover -s tests -p 'test_*.py' 2>&1 ); then
	  printf '%s\n' "$$out" | grep -E '^(Ran |OK$$)' | sed 's/^/  /' || true
	else
	  printf '%s\n' "$$out"; exit 1
	fi
	echo "==> test: per-tool self-test scripts (tools/*/test_*.py)"
	for t in $$(find tools -maxdepth 2 -name 'test_*.py' | sort); do
	  if out=$$( cd "$$(dirname "$$t")" && "$(PY)" "$$(basename "$$t")" 2>&1 ); then
	    sum=$$(printf '%s\n' "$$out" | grep -oE '[0-9]+/[0-9]+ passed' | tail -1 || true)
	    echo "  PASS $$t $${sum:+($$sum)}"
	  else
	    echo "  FAIL $$t"; printf '%s\n' "$$out"; exit 1
	  fi
	done
	echo "==> test: node suites (tools/*/test/*.test.ts)"
	for d in $$(find tools -maxdepth 2 -type d -name test | sort); do
	  ls "$$d"/*.test.ts >/dev/null 2>&1 || continue
	  if out=$$( node --test --disable-warning=ExperimentalWarning "$$d"/*.test.ts 2>&1 ); then
	    echo "  PASS $$d ($$(printf '%s\n' "$$out" | grep -oE '^ℹ pass [0-9]+' | grep -oE '[0-9]+') passed)"
	  else
	    echo "  FAIL $$d"; printf '%s\n' "$$out" | grep -E '^✖|Error' | head -40; exit 1
	  fi
	done
	echo "==> test: rust crates (tools/*/Cargo.toml)"
	if command -v cargo >/dev/null 2>&1; then
	  for m in tools/*/Cargo.toml; do
	    [ -f "$$m" ] || continue
	    td=$$(dirname "$$m")
	    if out=$$( cargo test --manifest-path "$$m" --quiet 2>&1 ); then
	      sum=$$(printf '%s\n' "$$out" | grep -oE '[0-9]+ passed' | paste -sd+ - | tr -d ' ' || true)
	      echo "  PASS $$td $${sum:+($$sum passed)}"
	    else
	      echo "  FAIL $$td"; printf '%s\n' "$$out"; exit 1
	    fi
	  done
	else
	  echo "  SKIP: cargo not installed"
	fi
	echo "✓ test"

## test-tools: per-tool pytest suites (opt-in; need each tool's dev deps)
test-tools: venv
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

## ts-deps: install the pinned devDependencies (tsc) of every tools/*/tsconfig.json project, for lint
ts-deps:
	for c in tools/*/tsconfig.json; do
	  [ -f "$$c" ] || continue
	  td=$$(dirname "$$c")
	  echo "==> npm ci --ignore-scripts --prefix $$td"
	  npm ci --ignore-scripts --prefix "$$td"
	done

## help: list targets
help:
	echo "super-tools checks:"
	echo "  make check       conform + lint + test   (default; the gate)"
	echo "  make conform     super-tools concept conformance"
	echo "  make lint        ruff errors + py compile + shell syntax + rust clippy + typescript"
	echo "  make test        repo unittest suite + per-tool self-tests + rust cargo test"
	echo "  make test-tools  heavier per-tool pytest suites (make deps-test first)"
	echo "  make check-all   check + test-tools"
	echo "  make ts-deps     npm ci each tools/*/tsconfig.json project (the tsc lint runs)"
