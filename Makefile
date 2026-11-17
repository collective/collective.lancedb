### collective.lancedb development tasks
#
# Every target that needs the project environment depends on `sync`, and
# `sync` depends on `tools`, so all targets work from an empty checkout,
# an empty uv cache and no virtual environment.

SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help
MAKEFLAGS += --no-builtin-rules

# --- Supported combination (default: the series that keeps uv.lock) -------
PLONE_VERSION ?= 6.2.2
PLONE_SERIES := $(word 1,$(subst ., ,$(PLONE_VERSION))).$(word 2,$(subst ., ,$(PLONE_VERSION)))
LOCKED_SERIES := 6.2
# Python of each supported combination (override with PYTHON_VERSION=...).
PYTHON_6.2 := 3.13
PYTHON_6.1 := 3.12
PYTHON_6.0 := 3.11
PYTHON_VERSION ?= $(PYTHON_$(PLONE_SERIES))

# --- Pinned tools ----------------------------------------------------------
# uv is downloaded and checked against its sha256 so that local runs and CI
# use the same binary. Bump UV_VERSION and UV_SHA256 together (x86_64 Linux).
UV_VERSION := 0.13.7
UV_SHA256 := c5221ff41b7892bfc223543883600125f6a47fe845093e0f5bdff4f359196d83
MXDEV_VERSION := 5.4.1
TOOLS_DIR := .tools
UV := $(TOOLS_DIR)/bin/uv

ifeq ($(PYTHON_VERSION),)
$(error Plone $(PLONE_SERIES) is not a supported series)
endif

# The locked series uses the repository project and uv.lock. The other
# series get a generated project in .series/<PLONE_VERSION>/ that installs
# this package from the repository (editable path dependency) and is
# resolved against that series' constraints; see series/.
ifeq ($(PLONE_SERIES),$(LOCKED_SERIES))
SERIES_DIR :=
VENV := .venv
SYNC_EXTRAS := --extra test --extra vector
else
SERIES_DIR := .series/$(PLONE_VERSION)
VENV := $(SERIES_DIR)/.venv
endif
BIN := $(VENV)/bin

.PHONY: help
help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "%-16s %s\n", $$1, $$2}'

# --- Environment ------------------------------------------------------------

$(UV):
	@mkdir -p $(TOOLS_DIR)/bin
	@archive="$$(mktemp)"; \
	curl -LsSf -o "$$archive" "https://github.com/astral-sh/uv/releases/download/$(UV_VERSION)/uv-x86_64-unknown-linux-gnu.tar.gz"; \
	echo "$(UV_SHA256)  $$archive" | sha256sum -c - > /dev/null; \
	tar -xzf "$$archive" -C $(TOOLS_DIR)/bin --strip-components=1; \
	rm -f "$$archive"
	@$(UV) --version

.PHONY: tools
tools: $(UV) ## Download the pinned uv into .tools/

.PHONY: sync
ifeq ($(SERIES_DIR),)
sync: tools ## Create or update the environment (PLONE_VERSION selects the series)
	@$(UV) sync --locked --python $(PYTHON_VERSION) $(SYNC_EXTRAS)
else
# Generated files are overwritten and the lock is re-resolved with
# --upgrade, so an earlier run in the same directory does not carry over.
sync: tools
	@mkdir -p $(SERIES_DIR)
	@# Hashes of the repository's own project files, compared at the end.
	@sha256sum pyproject.toml uv.lock > $(SERIES_DIR)/root-files.sha256
	@# exclude-newer and required-version are copied from the repository's pyproject.toml.
	@exclude_newer="$$(sed -n 's/^exclude-newer = "\(.*\)"$$/\1/p' pyproject.toml)"; \
	required_version="$$(sed -n 's/^required-version = "\(.*\)"$$/\1/p' pyproject.toml)"; \
	test -n "$$exclude_newer" && test -n "$$required_version"; \
	sed -e "s/@EXCLUDE_NEWER@/$$exclude_newer/" -e "s/@REQUIRED_VERSION@/$$required_version/" \
		series/pyproject.toml.in > $(SERIES_DIR)/pyproject.toml
	@cp series/mx.ini.in $(SERIES_DIR)/mx.ini
	@echo "-c https://dist.plone.org/release/$(PLONE_VERSION)/constraints.txt" > $(SERIES_DIR)/requirements.txt
	@if [ -f series/pins-$(PLONE_SERIES).txt ]; then echo "-c ../../series/pins-$(PLONE_SERIES).txt" >> $(SERIES_DIR)/requirements.txt; fi
	@cd $(SERIES_DIR) && ../../$(UV) tool run --from "mxdev[uv]==$(MXDEV_VERSION)" mxdev -c mx.ini > /dev/null
	@# The environment is the project's default .venv, i.e. $(SERIES_DIR)/.venv.
	@cd $(SERIES_DIR) && ../../$(UV) lock --upgrade --python $(PYTHON_VERSION)
	@cd $(SERIES_DIR) && ../../$(UV) sync --locked --python $(PYTHON_VERSION)
	@cp $(SERIES_DIR)/uv.lock $(SERIES_DIR)/resolved-$(PLONE_VERSION).lock
	@# The series setup must not touch the repository's own project files.
	@sha256sum --check --quiet $(SERIES_DIR)/root-files.sha256 || { echo "the series setup changed pyproject.toml or uv.lock" >&2; exit 1; }
endif

.PHONY: install
install: sync ## Same as sync (no Zope instance is created)

# --- Dependencies -------------------------------------------------------------

.PHONY: lock
lock: tools ## Re-create uv.lock from the Plone constraints (the only manual way to change versions)
	@echo "-c https://dist.plone.org/release/$(PLONE_VERSION)/constraints.txt" > requirements.txt
	@$(UV) tool run --from "mxdev[uv]==$(MXDEV_VERSION)" mxdev -c mx.ini
	@$(UV) lock

.PHONY: lock-check
ifeq ($(SERIES_DIR),)
lock-check: tools ## Fail if uv.lock does not match pyproject.toml (other series: resolve afresh)
	@$(UV) lock --check
else
lock-check: sync
	@echo "resolved $(PLONE_VERSION): $(SERIES_DIR)/resolved-$(PLONE_VERSION).lock"
endif

.PHONY: series-diff
series-diff: ## Show version changes between two resolved locks (PREV=<file> [CUR=<file>])
	@test -n "$(PREV)" || { echo "PREV=<resolved lock> is required" >&2; exit 2; }
	@python3 -c 'import sys, tomllib; \
	load = lambda p: {x["name"]: x.get("version") for x in tomllib.load(open(p, "rb"))["package"]}; \
	a, b = load(sys.argv[1]), load(sys.argv[2]); \
	[print(f"{n}: {a.get(n)} -> {b.get(n)}") for n in sorted(a.keys() | b.keys()) if a.get(n) != b.get(n)]' \
	"$(PREV)" "$(or $(CUR),$(SERIES_DIR)/resolved-$(PLONE_VERSION).lock)"

# --- Quality ------------------------------------------------------------------

.PHONY: format
format: sync ## Format the code (rewrites files; local use)
	@$(BIN)/ruff check --select I --fix
	@$(BIN)/ruff format

.PHONY: lint
lint: sync ## Check formatting and lint without rewriting files
	@$(BIN)/ruff format --check
	@$(BIN)/ruff check --no-fix

.PHONY: typecheck
typecheck: sync ## Run mypy
	@$(BIN)/mypy

.PHONY: test
test: sync ## Run all tests
	@$(BIN)/python scripts/check_env.py $(PLONE_VERSION)
	@$(BIN)/pytest

.PHONY: check-forbidden
check-forbidden: ## Check for content that must not be published (WORDS=<file> [ALLOW=<file>])
	@test -n "$(WORDS)" || { echo "WORDS=<word list> is required" >&2; exit 2; }
	@python3 scripts/check_forbidden.py --words "$(WORDS)" $(if $(ALLOW),--allow "$(ALLOW)") --history

.PHONY: ci
ci: lint lock-check typecheck test ## Run what CI runs

.PHONY: clean
clean: ## Remove environments, build output and caches
	@rm -rf .venv .series build dist .mypy_cache .ruff_cache .pytest_cache .coverage htmlcov src/*.egg-info requirements.txt constraints-mxdev.txt requirements-mxdev.txt
