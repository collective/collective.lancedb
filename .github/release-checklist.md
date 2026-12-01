# Release checklist

The checks before a version is published. Copy this list for each version
and fill it in **outside the repository**: the outputs of the checks name
what they looked for, and must not reach a CI log, a pull request or a
commit. Any check left open stops the release.

Replace `<version>` with the version (for example `1.0.0b1`).

## 1. Content that must not be published

Checked on the working tree, every commit to be pushed, and **the unpacked
sdist and wheel that will be uploaded**.

- [ ] 1. Word list: `make check-forbidden WORDS=<list> ALLOW=<allow list>`
      (tree and history), and the commands below on each unpacked sdist and
      wheel. The script checks the files git lists, so the unpacked
      directory is made a git working tree first; `add -f` lists every
      file, also those a personal ignore file would leave out. For the
      sdist, `<directory>` is the directory inside the archive. The allow
      list names paths as they are in the unpacked directory. 0 matches.

      ```
      git -C <directory> init -q
      git -C <directory> add -A -f
      python3 scripts/check_forbidden.py --words <list> --allow <allow list> --root <directory>
      ```
- [ ] 2. Numbers: every number in the docs, the README, comments and tests is
      listed with its source (`docs/compat/`, `docs/bench/`, or a public
      URL). None without a source.
- [ ] 3. Text of earlier projects' documents: the comparison script finds no
      match of 8 words or more; the English docs were read chapter by
      chapter.
- [ ] 4. Secrets: gitleaks on the tree, the history, the unpacked sdist and
      wheel. 0 findings.
- [ ] 5. Reused files: each is listed with what was rewritten, and the word
      and text checks above covered it.
- [ ] 6. Language: no non-ASCII text outside the allowed places (listed).
- [ ] 7. Record and report: the results above are written into the filled-in
      checklist and reported; any open item stops the release.

## 2. Other checks

- [ ] 1. CI is green with and without the `vector` extra; every supported
      combination runs in CI.
      Plone 6.1 and 6.0 run only when CI is started by hand: start it
      (Actions, CI, "Run workflow") on the commit to be released, and check
      that all four combinations are green.
- [ ] 2. The evidence of the earlier gates is in `docs/` and their results
      are recorded.
- [ ] 3. `make ci-container` is green for every supported combination
      (`PLONE_SERIES`, `PYTHON_VERSION`), on the tagged commit, from an
      empty cache. Commit sha and CI run noted.
- [ ] 4. `make test-model` (not run in CI).
- [ ] 5. Distribution files, from a clean clone of the tag: `make dist`
      (builds with the pinned uv, then `scripts/check_dist.py` and
      `twine check --strict`): templates, ZCML, XML, DTML and translations
      are in both files; tests, probes, benchmarks, raw measurements,
      local notes, series environments and tools are not; the metadata has
      `License-Expression: GPL-2.0-only`, `License-File`,
      `Requires-Python` and the `vector` extra. **Write down the sha256 of
      both files.**
- [ ] 6. Install from the wheel: `make smoke-wheel WHEEL=dist/<wheel>
      PLONE_SERIES=<series> PYTHON_VERSION=<python>` for every supported
      combination, and once with `EXTRAS=vector` on Plone 6.2. The wheel
      (not an editable install) goes into an empty environment; each run
      checks that the package is imported from that environment's
      site-packages (not from `src/`), that Plone starts (the ZCML loads),
      installs the profile, builds the index, searches once, renders the
      status page (the templates are in the wheel) and uninstalls. The
      installed versions and the outputs are noted.
- [ ] 7. `tests/quality/test_dependency_ranges.py` is green; the fastembed
      range matches the documented one.
- [ ] 8. Docs tests are green; `twine check` renders the README; the README
      carries the beta notice.
- [ ] 9. `pyproject.toml` has the version `<version>`; `CHANGES.md` has its
      section; `news/` has no fragments left.
- [ ] 10. No open question that blocks the release.
- [ ] 11. The package name is still free on PyPI (checked again just before).
- [ ] 12. Profile version in `profiles/default/metadata.xml` noted. A
      profile changed since the last release has a higher version and an
      upgrade step with a test.
- [ ] 13. By hand, once, with the real model (not run in CI): a vector
      cache built with `build --provider cuda` on a real GPU (its output
      names the GPU provider), and a cache built with the real model taken
      through `export`, `import_file` on a site and a writer whose
      `vector.cache.state` becomes `active`.

## 3. Steps (people, not agents)

Agents run the checks above, `towncrier build` on the release branch,
`make dist` and `make smoke-wheel`. They never push, tag or upload:
`fullrelease`, `prerelease`, `release`, `postrelease`, `twine upload`,
`uv publish`, `gh release create`, creating or pushing a tag, pushing a
branch, uploading to TestPyPI. No credentials are kept where agents run.

1. On a branch `release/<version>`: set the version in `pyproject.toml`
   and run `make lock` (`dev/uv.lock` records it), run
   `towncrier build --yes --version <version>`, adjust README and docs,
   commit. Run the checks of sections 1 and 2 that do not need the tag.
   towncrier runs from the development project, at the repository root (`make sync` afterwards takes the release tools out again): `UV_PROJECT_ENVIRONMENT="$PWD/.venv" .tools/bin/uv run --project dev --extra release towncrier build --yes --version <version>`.
2. A maintainer pushes the branch and merges the pull request.
3. A maintainer tags the merge commit `<version>` and pushes the tag.
4. From a clean clone of the tag: `make dist`, `make smoke-wheel` for
   every combination, `make ci-container` for every combination; the CI
   run of that commit is green. Write down the commit, the run and the
   sha256 of both files.
5. The checklist is reviewed. If a check fails after the tag was pushed,
   the files of that tag are never uploaded: the tag stays, the fix goes
   in through a new pull request, and the next version starts again from
   step 1 (`CHANGES.md` notes the version that was not published).
6. A maintainer uploads **the two files that were checked**, after
   comparing their sha256.
7. After the upload: install `collective.lancedb==<version>` from PyPI into
   an empty environment with constraints, run `make smoke-wheel` on the
   downloaded wheel, and look at the PyPI page.
8. The next development version goes in through its own branch and pull
   request.
