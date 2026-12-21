# Kiply: thin wrappers around the scripts. Nothing here does anything the scripts do not.
#
#   make help              this list
#   make install           ./install.sh       (ARGS="--no-gnome-extension --prefix DIR --yes" is passed through)
#   make dry-run           ./install.sh --dry-run: show what an install would do, change nothing
#   make uninstall         ./uninstall.sh     (keeps your config, tokens and tracked time)
#   make purge             ./uninstall.sh --purge-data (asks first; deletes ALL Kiply data)
#   make doctor            kiply doctor, from this checkout
#   make test              every test suite that needs neither a browser nor a GNOME session
#   make test-python       the Python suite only (about 2 minutes)
#   make test-install      installer / sandbox / CLI tests only
#   make verify-sandbox    print the transient-unit command that checks the daemon under its systemd hardening
#   make lint              syntax-check the shell scripts and the Python (and shellcheck when it is installed)
#
# "make install" changes your home directory and your user systemd, exactly like ./install.sh. Run "make dry-run"
# to see the plan. The test targets never touch any of it: every test runs against a temporary HOME with shimmed
# desktop tools.

SHELL := /bin/bash
.SHELLFLAGS := -euo pipefail -c
PYTHON ?= python3
ARGS ?=

.DEFAULT_GOAL := help
.PHONY: help install dry-run uninstall purge doctor test test-python test-install verify-sandbox lint

help:
	@sed -n '3,13p' $(firstword $(MAKEFILE_LIST)) | sed 's/^# \{0,1\}//'

install:
	./install.sh $(ARGS)

dry-run:
	./install.sh --dry-run $(ARGS)

uninstall:
	./uninstall.sh $(ARGS)

purge:
	./uninstall.sh --purge-data $(ARGS)

doctor:
	$(PYTHON) -B -m kiply doctor

test:
	tests/run_all.sh

test-python:
	$(PYTHON) -I -W error::ResourceWarning -m unittest discover -s tests

test-install:
	$(PYTHON) -I -W error::ResourceWarning -m unittest discover -s tests -p 'test_install.py'
	$(PYTHON) -I -W error::ResourceWarning -m unittest discover -s tests -p 'test_sandbox.py'
	$(PYTHON) -I -W error::ResourceWarning -m unittest discover -s tests -p 'test_cli.py'

# Prints the command only. To actually run the probe: packaging/verify-sandbox.sh --run
verify-sandbox:
	packaging/verify-sandbox.sh

lint:
	bash -n install.sh
	bash -n uninstall.sh
	bash -n tests/run_all.sh
	bash -n packaging/verify-sandbox.sh
	$(PYTHON) -B -c 'import ast, sys; [ast.parse(open(f, encoding="utf-8").read(), f) for f in sys.argv[1:]]' \
	  kiply/cli.py kiply/__main__.py packaging/kiplyinstall.py packaging/sandbox_probe.py
	@if command -v shellcheck >/dev/null 2>&1; then \
	  shellcheck -x -S warning install.sh uninstall.sh tests/run_all.sh packaging/verify-sandbox.sh; \
	else echo "shellcheck is not installed: skipped"; fi
