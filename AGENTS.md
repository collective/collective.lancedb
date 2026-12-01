# AGENTS.md

Guidance for anyone (people and coding agents) working in this repository.

## Purpose and scope

collective.lancedb is a Plone add-on that replaces the `SearchableText` index
of `portal_catalog` with an index backed by LanceDB. Plone's existing search
entry points (the search page, live search, collections, the REST `@search`
endpoint, other add-ons calling the catalog) keep working through the index
layer.

- Replaced: only the `SearchableText` index. The text index leaves the ZODB.
- Not replaced: authorization, paths, types and sorting stay in ZCatalog.
  Results are always checked again through the restricted catalog search.
- Included: keyword search with multilingual tokenizers, optional vector and
  hybrid search (extra `[vector]`, Plone 6.2 only), ZEO deployments with one
  writer.
- Out of scope: image search, automatic tagging, fuzzy search, GPU
  embedding inside Plone processes (the offline vector cache build may use
  a GPU), object storage, replacing ZCatalog as a whole.

## Commands

All commands go through `make`; run `make help` for the list.

| Command | What it does |
|---|---|
| `make install` | Create the environment (downloads the pinned uv into `.tools/` first) |
| `make test` | Run all tests (checks first that the right environment is active); tests marked `isolated` run in a pytest process of their own |
| `make test-fast` | Run all tests except those marked slow (local work; `make ci` runs all) |
| `make test-model` | Run the tests that load the real embedding model (not in `make ci`; downloads the model). Run it before raising `fastembed` and before a release |
| `make lint` | Check formatting and lint, without rewriting files |
| `make format` | Format the code (rewrites files) |
| `make typecheck` | Run mypy |
| `make lock` | Re-create `dev/uv.lock` from the Plone constraints |
| `make lock-check` | Check that `dev/uv.lock` matches the project files |
| `make cooldown-check` | Check that the 10-day rule comes from this repository alone |
| `make ci` | lint, lock-check, typecheck and test for one combination |
| `make dist` | Build the sdist and wheel of a clean checkout into `dist/` and check them |
| `make smoke-wheel WHEEL=<file>` | Install a wheel into an empty environment and run a site on it (`EXTRAS=vector` for the extra) |
| `make ci-container` | `ci` and `cooldown-check` in the CI image, from scratch |
| `make check-forbidden WORDS=<file> [ALLOW=<file>]` | Check for content that must not be published |
| `make clean` | Remove environments, build output and caches |

Select a combination with `PLONE_SERIES=6.0`, `6.1` or `6.2` (default). An
exact patch also works: `PLONE_VERSION=6.1.5`. `PYTHON_VERSION` overrides the
Python version of the combination.

## Supported combinations

| Plone | Python | Notes |
|---|---|---|
| 6.2 | 3.13 | Locked in `dev/uv.lock`; all tests, extra `[vector]` |
| 6.2 | 3.14 | Same lock and tests (`PYTHON_VERSION=3.14`); Python 3.14 is supported with Plone 6.2 only |
| 6.1 | 3.12 | Resolved afresh in `.series/<version>/` |
| 6.0 | 3.11 | Resolved afresh in `.series/<version>/`; test tools pinned in `series/pins-6.0.txt` |

Only combinations that run in CI are claimed as supported (classifiers,
README). Every CI run (pushes, pull requests, a run started by hand, the
release run) runs all four; the Plone 6.1 and 6.0 jobs take much longer
than the 6.2 ones. `make ci-container` runs all four. The combinations (`SUPPORTED_COMBINATIONS`), the Plone patch
and the default Python of each series are named in the `Makefile`; a test
checks that the CI jobs list the same combinations.

## Dependencies

- uv in project mode, with one lock file (`dev/uv.lock`, Plone 6.2). Do not
  use `uv pip`.
- The development project is `dev/pyproject.toml`: a uv workspace whose
  only member is this package. It holds the uv settings and the Plone
  constraints that mxdev writes (`dev/mx.ini`), so that the package's own
  `pyproject.toml`, which goes into the sdist, carries none of them. The
  `Makefile` runs uv with `--project dev`; the environment is `.venv` at the
  repository root. Run uv through `make`: a uv command run at the root
  without `--project dev` resolves without the Plone constraints.
- Locked versions change with `make lock` only. Dependabot updates the
  GitHub Actions, not the Python dependencies: most of them are pinned by
  the Plone constraints. The 6.0 and 6.1 series have no lock; every CI
  run resolves them afresh (compare resolved locks with
  `make series-diff`).
- `lancedb` and `pylance` are upgraded together, by hand, from the list of
  verified pairs.
- Releases younger than 10 days are not used (`exclude-newer = "10 days"` in
  `dev/pyproject.toml`). Do not rely on a personal uv configuration for this.
- The CI image is pinned by digest in the `Makefile` (`CI_IMAGE`) and in
  `.github/workflows/ci.yml`; a test checks that both match. Dependabot does
  not update it: look up the new digest of `buildpack-deps:trixie`, change
  both places, and run `make ci-container`.

## Git workflow

- Do not commit to `main` directly. Work on a branch named
  `<kind>/<short-english-description>`, for example `scaffold/dev-environment`.
- Commit in meaningful units, with English messages.
- The maintainer pushes and opens pull requests. Keep at most three stacked
  branches waiting for review.
- Run `make check-forbidden` (it also checks the history) before each commit.
- Releases: pushing a version tag runs `.github/workflows/release.yml`: it
  checks the tag, runs the CI of all four combinations, builds once,
  smoke-tests the files, publishes them to PyPI with Trusted Publishing and
  creates the signed GitHub release. Until the `pypi` environment has a
  required reviewer, pushing the tag publishes. Run every check that
  `.github/release-checklist.md` puts before the tag, and the checks after
  publishing on the uploaded files. Only the maintainer pushes version
  tags; agents never push tags, approve the `pypi` environment or start or
  re-run the release workflow.

## Language

Everything in the repository is written in English: code, comments,
docstrings, documentation and commit messages.

## What must not be committed

- Secrets: keys, tokens, credentials, `.env` files.
- Names of clients or sites that use this software, and measurements taken
  on their data. Measurements in this repository come from synthetic data or
  public benchmarks.
- Absolute paths of personal or mounted directories.
- Text copied from the documents of other projects.

`make check-forbidden` checks file contents, file paths and the history
(diffs, messages, author and committer identities, branch and tag names)
against a word list kept outside the repository, plus built-in checks for
absolute personal paths and non-ASCII text. Expected matches go to an allow
list (also outside the repository) with a reason. The output contains the
matched text: keep it out of CI logs, pull requests and commit messages.

## Code rules

- Quality gates are tests (`tests/quality/`): forbidden names in `src/`
  (`unrestrictedSearchResults`, `delete_unverified`), names reserved for one
  module, the modules that must not import Plone or an embedding library,
  every read of rows for a search checking the current body versions, the
  documentation matching the code, the dependency ranges matching the
  verified pairs, and the CI configuration matching the `Makefile`.
- Before a change, write the test that fails for the reason the change
  addresses; after adding a test, check that breaking the code makes it fail.
- Comments state the reason for the code, not its history. They do not
  cite design notes, reviews or tickets kept outside this repository: a
  comment must be readable on its own.
