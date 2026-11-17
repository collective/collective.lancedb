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
PYTHON_VERSION ?= 3.13
PLONE_SERIES := $(word 1,$(subst ., ,$(PLONE_VERSION))).$(word 2,$(subst ., ,$(PLONE_VERSION)))
LOCKED_SERIES := 6.2

# --- Pinned tools ----------------------------------------------------------
# uv is downloaded and checked against its sha256 so that local runs and CI
# use the same binary. Bump UV_VERSION and UV_SHA256 together (x86_64 Linux).
UV_VERSION := 0.13.7
UV_SHA256 := c5221ff41b7892bfc223543883600125f6a47fe845093e0f5bdff4f359196d83
MXDEV_VERSION := 5.4.1
TOOLS_DIR := .tools
UV := $(TOOLS_DIR)/bin/uv

ifeq ($(PLONE_SERIES),$(LOCKED_SERIES))
VENV := .venv
SYNC_EXTRAS := --extra test --extra vector
else
$(error Plone $(PLONE_SERIES) is not supported yet: only $(LOCKED_SERIES) is set up)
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
sync: tools ## Create or update the environment from the lock file
	@$(UV) sync --locked --python $(PYTHON_VERSION) $(SYNC_EXTRAS)

.PHONY: install
install: sync ## Same as sync (no Zope instance is created)

# --- Dependencies -------------------------------------------------------------

.PHONY: lock
lock: tools ## Re-create uv.lock from the Plone constraints (the only manual way to change versions)
	@echo "-c https://dist.plone.org/release/$(PLONE_VERSION)/constraints.txt" > requirements.txt
	@$(UV) tool run --from "mxdev[uv]==$(MXDEV_VERSION)" mxdev -c mx.ini
	@$(UV) lock

.PHONY: lock-check
lock-check: tools ## Fail if uv.lock does not match pyproject.toml
	@$(UV) lock --check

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
	@$(BIN)/python -c 'import importlib.metadata as m, sys; v = m.version("Products.CMFPlone"); sys.exit(0 if v == "$(PLONE_VERSION)" else f"environment has Products.CMFPlone {v}, expected $(PLONE_VERSION)")'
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
