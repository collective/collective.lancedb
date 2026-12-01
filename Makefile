### collective.lancedb development tasks
#
# Every target that needs the project environment depends on `sync`, and
# `sync` depends on `tools`, so all targets work from an empty checkout,
# an empty uv cache and no virtual environment.

SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help
MAKEFLAGS += --no-builtin-rules

# --- Supported combinations ---------------------------------------------------
# The only place that names the Plone patch and Python of each supported
# series; CI passes PLONE_SERIES only. Patches follow the 10-day rule: the
# newest patch released at least 10 days ago.
PLONE_PATCH_6.2 := 6.2.2
PLONE_PATCH_6.1 := 6.1.5
PLONE_PATCH_6.0 := 6.0.15
PYTHON_6.2 := 3.13
PYTHON_6.1 := 3.12
PYTHON_6.0 := 3.11
LOCKED_SERIES := 6.2
# Every combination that CI runs and that is claimed as supported, as
# <series>/<python>; every CI run runs all of them. The first
# Python of a series is its default above; Python 3.14 is supported with
# Plone 6.2 only. A test checks that the CI jobs list exactly these.
SUPPORTED_COMBINATIONS := 6.2/3.13 6.2/3.14 6.1/3.12 6.0/3.11

# Select with PLONE_SERIES=6.1, or with an explicit PLONE_VERSION=6.1.5.
ifdef PLONE_VERSION
PLONE_SERIES := $(word 1,$(subst ., ,$(PLONE_VERSION))).$(word 2,$(subst ., ,$(PLONE_VERSION)))
else
PLONE_SERIES ?= $(LOCKED_SERIES)
PLONE_VERSION := $(PLONE_PATCH_$(PLONE_SERIES))
endif
PYTHON_VERSION ?= $(PYTHON_$(PLONE_SERIES))

# CI runs in this image (git, make, curl and CA certificates included;
# Python comes from uv). `make ci-container` uses the same digest, and a
# test checks that the workflow names the same image. Bump it by hand.
CI_IMAGE := buildpack-deps:trixie@sha256:188a9dfa5e813c917be00c3f474bc75488b62914305e13fa21dff1cfef2eb354

# --- Pinned tools ----------------------------------------------------------
# uv is downloaded and checked against its sha256 so that local runs and CI
# use the same binary. Bump UV_VERSION and UV_SHA256 together (x86_64 Linux).
UV_VERSION := 0.13.7
UV_SHA256 := c5221ff41b7892bfc223543883600125f6a47fe845093e0f5bdff4f359196d83
MXDEV_VERSION := 5.4.1
TOOLS_DIR := .tools
UV := $(TOOLS_DIR)/bin/uv

ifeq ($(PLONE_VERSION),)
$(error Plone $(PLONE_SERIES) is not a supported series)
endif
ifeq ($(PYTHON_VERSION),)
$(error Plone $(PLONE_SERIES) is not a supported series)
endif

# The locked series uses the development project in dev/ and its lock,
# dev/uv.lock: a uv workspace whose member is this package, with the Plone
# constraints in dev/pyproject.toml, so that the package's own
# pyproject.toml carries none (see dev/pyproject.toml). Its environment is
# .venv at the repository root. The other series get a generated project in
# .series/<PLONE_VERSION>/ that installs this package from the repository
# (editable path dependency) and is resolved against that series'
# constraints; see series/.
ifeq ($(PLONE_SERIES),$(LOCKED_SERIES))
SERIES_DIR :=
VENV := .venv
SYNC_EXTRAS := --extra test --extra vector
# The combinations that install the extra [vector] must be able to import
# the embedding library; otherwise their tests would be skipped unnoticed.
CHECK_ENV_REQUIRE := --require fastembed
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
sync: tools ## Create or update the environment (PLONE_SERIES or PLONE_VERSION selects the combination)
	@UV_PROJECT_ENVIRONMENT="$(CURDIR)/$(VENV)" $(UV) sync --project dev --locked --python $(PYTHON_VERSION) $(SYNC_EXTRAS)
else
# Generated files are overwritten and the lock is re-resolved with
# --upgrade, so an earlier run in the same directory does not carry over.
sync: tools
	@mkdir -p $(SERIES_DIR)
	@# Hashes of the repository's own project files, compared at the end.
	@sha256sum pyproject.toml dev/pyproject.toml dev/uv.lock > $(SERIES_DIR)/root-files.sha256
	@# exclude-newer and required-version are copied from dev/pyproject.toml.
	@exclude_newer="$$(sed -n 's/^exclude-newer = "\(.*\)"$$/\1/p' dev/pyproject.toml)"; \
	required_version="$$(sed -n 's/^required-version = "\(.*\)"$$/\1/p' dev/pyproject.toml)"; \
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
	@sha256sum --check --quiet $(SERIES_DIR)/root-files.sha256 || { echo "the series setup changed pyproject.toml, dev/pyproject.toml or dev/uv.lock" >&2; exit 1; }
endif

.PHONY: install
install: sync ## Same as sync (no Zope instance is created)

# --- Dependencies -------------------------------------------------------------

.PHONY: lock
lock: tools ## Re-create dev/uv.lock from the Plone constraints (the only manual way to change versions)
	@echo "-c https://dist.plone.org/release/$(PLONE_VERSION)/constraints.txt" > dev/requirements.txt
	@cd dev && ../$(UV) tool run --from "mxdev[uv]==$(MXDEV_VERSION)" mxdev -c mx.ini
	@$(UV) lock --project dev

.PHONY: lock-check
ifeq ($(SERIES_DIR),)
lock-check: tools ## Fail if dev/uv.lock does not match the project files (other series: resolve afresh)
	@$(UV) lock --check --project dev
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
# Tests marked isolated leave much native memory behind (a large vector
# index is trained): they run in a pytest process of their own, so that
# the memory of one process stays that of the other tests. The second run
# fails when it collects nothing (exit status 5).
test: sync ## Run all tests (those marked isolated in a process of their own)
	@$(BIN)/python scripts/check_env.py $(PLONE_VERSION) $(CHECK_ENV_REQUIRE)
	@$(BIN)/pytest -m 'not isolated'
	@$(BIN)/pytest -m isolated

.PHONY: test-fast
test-fast: sync ## Run all tests except the slow ones (for local work; make ci runs all)
	@$(BIN)/python scripts/check_env.py $(PLONE_VERSION) $(CHECK_ENV_REQUIRE)
	@$(BIN)/pytest -m 'not slow'

# Not part of ci: the model is several hundred megabytes. Give
# FASTEMBED_CACHE_PATH a directory that stays; the model is downloaded there.
.PHONY: test-model
test-model: sync ## Run the tests that load the real embedding model (not in ci; downloads the model)
	@$(BIN)/python scripts/check_env.py $(PLONE_VERSION) $(CHECK_ENV_REQUIRE)
	@LANCEDB_TEST_MODEL=1 $(BIN)/pytest -m model

.PHONY: check-forbidden
check-forbidden: ## Check for content that must not be published (WORDS=<file> [ALLOW=<file>])
	@test -n "$(WORDS)" || { echo "WORDS=<word list> is required" >&2; exit 2; }
	@python3 scripts/check_forbidden.py --words "$(WORDS)" $(if $(ALLOW),--allow "$(ALLOW)") --history

# --- Distribution -------------------------------------------------------------

TWINE_VERSION := 6.1.0
# The compiler of the translations, as zope.i18n uses it (dev/uv.lock's version).
PYTHON_GETTEXT_VERSION := 5.0
GETTEXT_RUN = $(UV) run --quiet --isolated --no-project --with python-gettext==$(PYTHON_GETTEXT_VERSION) python

.PHONY: dist
dist: tools ## Build the sdist and wheel of a clean checkout into dist/ and check them
	@test -z "$$(git status --porcelain)" || { echo "the tree has changes: build from a clean checkout" >&2; exit 2; }
	@test ! -e dist || { echo "dist/ exists: run make clean first" >&2; exit 2; }
	@$(GETTEXT_RUN) scripts/compile_mo.py
	@# The settings (10-day rule, uv version) are dev/pyproject.toml's.
	@$(UV) build --project dev --quiet --sdist --wheel --out-dir dist .
	@$(GETTEXT_RUN) scripts/check_dist.py dist/*.tar.gz dist/*.whl
	@$(UV) tool run --quiet --from twine==$(TWINE_VERSION) twine check --strict dist/*

# --- Release (the jobs of .github/workflows/release.yml) ---------------------
# scripts/release.py with the packaging of dev/uv.lock.
PACKAGING_VERSION := 26.3
RELEASE_RUN = $(UV) run --quiet --isolated --no-project --with packaging==$(PACKAGING_VERSION) python scripts/release.py

.PHONY: release-guard
# The values come from the environment and are read by the shell as "$$TAG":
# never as $(TAG), which would make them part of the recipe's shell text,
# and never on the make command line, where make expands them.
release-guard: tools ## (CI) Stop unless the version in TAG (environment) may be published
	@test -n "$${TAG:-}" || { echo "TAG=<version> is required in the environment" >&2; exit 2; }
	@$(RELEASE_RUN) guard "$$TAG"

.PHONY: release-notes
release-notes: tools ## (CI) Write the CHANGES.md section of TAG (environment) to notes/notes.md
	@test -n "$${TAG:-}" || { echo "TAG=<version> is required in the environment" >&2; exit 2; }
	@$(RELEASE_RUN) notes "$$TAG" --out notes

.PHONY: release-record
release-record: tools ## (CI) Record the names and sha256 of the files in dist/
	@$(RELEASE_RUN) record dist

.PHONY: release-verify
release-verify: tools ## (CI) Stop unless dist/ holds SDIST and WHEEL with SDIST_SHA256 and WHEEL_SHA256 (environment)
	@$(RELEASE_RUN) verify dist "$${SDIST:-}" "$${SDIST_SHA256:-}" "$${WHEEL:-}" "$${WHEEL_SHA256:-}"

.PHONY: set-version
set-version: tools ## Set VERSION (environment) in pyproject.toml and the README and docs that install it; then make lock
	@test -n "$${VERSION:-}" || { echo "VERSION=<version> is required in the environment" >&2; exit 2; }
	@$(RELEASE_RUN) set-version "$$VERSION"

.PHONY: smoke-wheel
smoke-wheel: tools ## Install WHEEL=<file> into an empty venv and run a site on it ([EXTRAS=vector])
	@test -n "$(WHEEL)" || { echo "WHEEL=<file> is required" >&2; exit 2; }
	@UV="$(CURDIR)/$(UV)" bash scripts/smoke_wheel.sh "$(WHEEL)" "$(PLONE_VERSION)" "$(PYTHON_VERSION)" "$(EXTRAS)"

.PHONY: ci
ci: lint lock-check typecheck test ## Run the checks of one combination (CI also runs cooldown-check)

# --- 10-day rule ----------------------------------------------------------------
# Checks that the rule takes effect from this repository alone. uv runs with
# an empty environment (env -i) and empty personal and system config
# directories; only PATH, the cache and data directories and the series
# selection are passed. UV_NO_CONFIG is not used: it would also skip this
# project's own settings. The expected span is derived from dev/pyproject.toml.
COOLDOWN_DIR := .series/cooldown-check

.PHONY: cooldown-check
cooldown-check: tools ## Check the 10-day rule with personal and system uv settings shut out
	@test ! -e /etc/uv/uv.toml || { echo "/etc/uv/uv.toml exists: run this in the CI image (make ci-container)" >&2; exit 1; }
	@mkdir -p $(COOLDOWN_DIR)/home $(COOLDOWN_DIR)/config $(COOLDOWN_DIR)/system-config $(COOLDOWN_DIR)/root/dev
	@env -i PATH="$$PATH" \
		HOME="$(CURDIR)/$(COOLDOWN_DIR)/home" \
		XDG_CONFIG_HOME="$(CURDIR)/$(COOLDOWN_DIR)/config" \
		XDG_CONFIG_DIRS="$(CURDIR)/$(COOLDOWN_DIR)/system-config" \
		XDG_CACHE_HOME="$${XDG_CACHE_HOME:-$$HOME/.cache}" \
		XDG_DATA_HOME="$${XDG_DATA_HOME:-$$HOME/.local/share}" \
		PLONE_VERSION="$(PLONE_VERSION)" PYTHON_VERSION="$(PYTHON_VERSION)" \
		$(MAKE) --no-print-directory cooldown-check-isolated

.PHONY: cooldown-check-isolated
cooldown-check-isolated:
	@if env | grep -q '^UV_'; then echo "UV_ variables are set" >&2; exit 1; fi
	@days="$$(sed -n 's/^exclude-newer = "\([0-9]*\) days"$$/\1/p' dev/pyproject.toml)"; \
	test -n "$$days"; \
	expected="exclude-newer-span = \"P$${days}D\""; \
	cp pyproject.toml README.md LICENSE $(COOLDOWN_DIR)/root/; \
	cp dev/pyproject.toml $(COOLDOWN_DIR)/root/dev/; \
	cp -R src $(COOLDOWN_DIR)/root/; \
	(cd $(COOLDOWN_DIR)/root && ../../../$(UV) lock --project dev --upgrade --quiet --python $(PYTHON_VERSION)); \
	grep -qxF "$$expected" $(COOLDOWN_DIR)/root/dev/uv.lock || { echo "root project: fresh lock lacks $$expected" >&2; exit 1; }; \
	echo "root project: fresh lock has $$expected"; \
	$(MAKE) --no-print-directory lock-check; \
	if [ -n "$(SERIES_DIR)" ]; then \
		grep -qxF "$$expected" $(SERIES_DIR)/resolved-$(PLONE_VERSION).lock || { echo "series $(PLONE_VERSION): lock lacks $$expected" >&2; exit 1; }; \
		echo "series $(PLONE_VERSION): fresh lock has $$expected"; \
	fi

# --- CI -------------------------------------------------------------------------

.PHONY: ci-setup
ci-setup: ## (CI) Let git work in a checkout owned by another user
	@git config --global --add safe.directory "$(CURDIR)"

.PHONY: ci-container
# The container starts from a fresh clone of HEAD with the files of the work
# tree copied over it (tracked and untracked, not ignored), so nothing from
# the local environments, caches or ignored files reaches it.
ci-container: ## Run ci and cooldown-check in the CI image, from scratch, on the current work tree
	@docker run --rm \
		-v "$(CURDIR):/src:ro" \
		-e PLONE_VERSION="$(PLONE_VERSION)" -e PYTHON_VERSION="$(PYTHON_VERSION)" \
		$(CI_IMAGE) \
		bash -euo pipefail -c '\
			git config --global --add safe.directory /src; \
			git config --global --add safe.directory /src/.git; \
			git clone --quiet /src /work; \
			git -C /src ls-files -z --cached --others --exclude-standard \
				| (cd /src && tar --null -T - -cf -) | tar -xf - -C /work; \
			cd /work && make ci cooldown-check'

# --- Version probes (docs/compat) ----------------------------------------------

PROBE ?=
PAIR ?= 0.41
S7_SERIES ?=

.PHONY: print-venv print-plone-version
print-venv: ## Print the environment directory of the selected combination
	@echo $(VENV)
print-plone-version: ## Print the Plone patch of the selected combination
	@echo $(PLONE_VERSION)

.PHONY: probe-container
probe-container: ## Run a version probe in the CI image (PROBE=s4 PAIR=0.41); results go to docs/compat/raw/
	@test -n "$(PROBE)" || { echo "PROBE=<name> is required" >&2; exit 2; }
	@mkdir -p docs/compat/raw
	@docker run --rm \
		-v "$(CURDIR):/src:ro" \
		-v "$(CURDIR)/docs/compat/raw:/out" \
		-e PROBE_RAW_DIR=/out -e HOST_IDS="$$(id -u):$$(id -g)" -e S7_SERIES="$(S7_SERIES)" -e ITEM="$(ITEM)" \
		$(CI_IMAGE) \
		bash -euo pipefail -c '\
			git config --global --add safe.directory /src; \
			git config --global --add safe.directory /src/.git; \
			git clone --quiet /src /work; \
			git -C /src ls-files -z --cached --others --exclude-standard \
				| (cd /src && tar --null -T - -cf -) | tar -xf - -C /work; \
			cd /work && make --no-print-directory tools > /dev/null; \
			trap "chown -R $$HOST_IDS /out" EXIT; \
			bash probes/run.sh $(PROBE) $(PAIR)'

.PHONY: clean
clean: ## Remove environments, build output and caches
	@rm -rf .venv .series .smoke build dist notes .mypy_cache .ruff_cache .pytest_cache .coverage htmlcov src/*.egg-info dev/requirements.txt dev/constraints-mxdev.txt dev/requirements-mxdev.txt
	@find src -name '*.mo' -path '*/LC_MESSAGES/*' -delete
