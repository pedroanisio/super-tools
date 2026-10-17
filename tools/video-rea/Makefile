# Local quality gate; dependencies must already be installed in the tool venv.
SHELL := /bin/sh
PY := $(CURDIR)/.venv/bin/python
ROOT := $(abspath ../..)
.PHONY: check test
check:
	$(PY) -m ruff format --check .
	$(PY) -m ruff check .
	$(PY) -m mypy --ignore-missing-imports --follow-imports skip measure.py recreate.py verify.py mcx.py mcp_server.py orchestrate.py main.py
	$(MAKE) test
	cd $(ROOT) && $(PY) -m coverage report --data-file=generated/video-rea/coverage-data --include='*/measure.py' --fail-under=80
	cd $(ROOT) && $(PY) -m coverage report --data-file=generated/video-rea/coverage-data --include='*/recreate.py' --fail-under=80
	cd $(ROOT) && $(PY) -m coverage report --data-file=generated/video-rea/coverage-data --include='*/verify.py' --fail-under=80
	cd $(ROOT) && $(PY) -m coverage report --data-file=generated/video-rea/coverage-data --include='*/mcx.py' --fail-under=80
	cd $(ROOT) && $(PY) -m coverage report --data-file=generated/video-rea/coverage-data --include='*/mcp_server.py' --fail-under=80
	cd $(ROOT) && $(PY) -m coverage report --data-file=generated/video-rea/coverage-data --include='*/orchestrate.py' --fail-under=80
	cd $(ROOT) && $(PY) -m coverage report --data-file=generated/video-rea/coverage-data --include='*/main.py' --fail-under=60
	cd $(ROOT) && umask 077 && $(PY) -m coverage json --data-file=generated/video-rea/coverage-data -o generated/video-rea/coverage.json
	cd $(ROOT) && $(PY) -c "import json, sys; files=json.load(open('generated/video-rea/coverage.json'))['files']; bad=[name for name,floor in [('tools/video-rea/measure.py',.8),('tools/video-rea/recreate.py',.8),('tools/video-rea/verify.py',.8),('tools/video-rea/mcx.py',.8),('tools/video-rea/mcp_server.py',.8),('tools/video-rea/orchestrate.py',.8),('tools/video-rea/main.py',.6)] if files[name]['summary']['num_branches'] and files[name]['summary']['covered_branches']/files[name]['summary']['num_branches']<floor]; print('Branch coverage gates: '+('FAIL '+str(bad) if bad else 'PASS')); sys.exit(bool(bad))"
	sh -n $(ROOT)/bin/video-rea
	$(ROOT)/bin/st-man --check-env video-rea
	$(ROOT)/bin/st-man --check-flags video-rea

test:
	mkdir -p $(ROOT)/generated/video-rea
	chmod 700 $(ROOT)/generated/video-rea
	cd $(ROOT) && $(PY) -m coverage run --data-file=generated/video-rea/coverage-data --branch --source=tools/video-rea -m unittest discover -s tools/video-rea -v
	chmod 600 $(ROOT)/generated/video-rea/coverage-data
