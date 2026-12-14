# Release checklist

The checks of a version. Copy this list for each version and fill it in
**outside the repository**: the outputs of the checks name what they looked
for, and must not reach a CI log, a pull request or a commit. Any check left
open stops the release.

Replace `<version>` with the version (for example `1.0.0b4`).

**Pushing the version tag publishes.** The tag starts
`.github/workflows/release.yml`, which checks the tag, runs CI on all four
combinations, builds the sdist and the wheel once, smoke-tests them,
publishes them to PyPI with Trusted Publishing and creates the signed GitHub
release. The `pypi` environment has no required reviewer yet, so nothing
stops the run after the push. Every check marked *before the tag* is done
first.

**The files checked before the tag are not the files published.** The
content checks of section 1 run before the tag on a build of the same
commit made locally, and after publishing on the two files taken from PyPI.
No check of section 1 runs on the published files before they are published:
the word list cannot run in CI. This weakens the earlier rule that the files
checked are byte for byte the files uploaded; the maintainer decided it.
Inside the release run, the files smoke-tested, published and released are
the build's files, compared by name and sha256.

## 1. Content that must not be published

*Before the tag*: on the commit to be tagged (the merge on `main`), on the
history to be published, and on the unpacked sdist and wheel built locally
from that commit with `make dist`. *After publishing*: items 1, 4 and 6
again, on the unpacked files downloaded from PyPI (section 3, step 6).

- [ ] 1. Word list: `make check-forbidden WORDS=<list> ALLOW=<allow list>`
      (tree and history), and the commands below on each unpacked sdist and
      wheel. The script checks the files git lists, so the unpacked
      directory is made a git working tree first; `add -f` lists every
      file, also those a personal ignore file would leave out. For the
      sdist, `<directory>` is the directory inside the archive. The allow
      list names paths as they are in the unpacked directory. 0 matches.
      The history is checked, not only the tree: history checked for an
      earlier release may be taken over, but every commit added since,
      with the changes of its merges and its messages and tag text, is
      checked.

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
      Every push and pull request runs all four combinations: check that
      the run of the commit to be tagged is green in all four. The release
      run runs them again.
- [ ] 2. The evidence of the earlier gates is in `docs/` and their results
      are recorded.
- [ ] 3. `make ci-container` is green for every supported combination
      (`PLONE_SERIES`, `PYTHON_VERSION`), on the commit to be tagged, from
      an empty cache. Commit sha noted.
- [ ] 4. `make test-model` (not run in CI).
- [ ] 5. Distribution files: before the tag, `make dist` from a clean clone
      of the commit to be tagged (builds with the pinned uv, then
      `scripts/check_dist.py` and `twine check --strict`): templates, ZCML,
      XML, DTML and translations are in both files; tests, probes,
      benchmarks, raw measurements, local notes, series environments and
      tools are not; the metadata has `License-Expression: GPL-2.0-only`,
      `License-File`, `Requires-Python` and the `vector` extra. In the
      release run, the build job runs the same `make dist` once: **write
      down the sha256 of both files from the run's summary.**
- [ ] 6. Install from the wheel: in the release run, the smoke job installs
      the built wheel (not an editable install) into an empty environment
      for every supported combination, and once with `EXTRAS=vector` on
      Plone 6.2; each run checks that the package is imported from that
      environment's site-packages (not from `src/`), that Plone starts (the
      ZCML loads), installs the profile, builds the index, searches once,
      renders the status page and uninstalls. Before the tag, `make
      smoke-wheel WHEEL=dist/<wheel>` on the local build is the earlier
      look at the same commit.
- [ ] 7. `tests/quality/test_dependency_ranges.py` is green; the fastembed
      range matches the documented one.
- [ ] 8. Docs tests are green; `twine check` renders the README; the README
      carries the beta notice.
- [ ] 9. `pyproject.toml` has the version `<version>`; `CHANGES.md` has its
      section; `news/` has no fragments left.
- [ ] 10. No open question that blocks the release.
- [ ] 11. The publishing rights on the existing PyPI project are in place
      (the trusted publisher of section 4), and `<version>` is not on PyPI
      yet (the release run's guard checks it again).
- [ ] 12. Profile version in `profiles/default/metadata.xml` noted. A
      profile changed since the last release has a higher version and an
      upgrade step with a test.
- [ ] 13. By hand, once, with the real model (not run in CI): a vector
      cache built with `build --provider cuda` on a real GPU (its output
      names the GPU provider), and a cache built with the real model taken
      through `export`, `import_file` on a site and a writer whose
      `vector.cache.state` becomes `active`.

## 3. Steps

Agents run the checks above, `towncrier build` on the release branch,
`make dist` and `make smoke-wheel`. They never push, tag or upload, and
never start, re-run or approve anything of the release workflow:
`fullrelease`, `prerelease`, `release`, `postrelease`, `twine upload`,
`uv publish`, `gh release create`, `gh release upload`, creating or pushing
a tag, pushing a branch, re-running a job of the release run, approving the
`pypi` environment, uploading to TestPyPI. No credentials are kept where
agents run.

1. On a branch `release/<version>`: run
   `VERSION=<version> make set-version` (the version in `pyproject.toml`,
   and the version that the README and the docs install) and `make lock`
   (`dev/uv.lock` records it), run
   `towncrier build --yes --version <version>`, adjust README and docs,
   commit. towncrier runs from the development project, at the repository
   root (`make sync` afterwards takes the release tools out again):
   `UV_PROJECT_ENVIRONMENT="$PWD/.venv" .tools/bin/uv run --project dev --extra release towncrier build --yes --version <version>`.
   Start the checks of sections 1 and 2 that are done before the tag.
2. A maintainer pushes the branch and merges the pull request.
3. On the merge commit on `main`, the commit to be tagged: finish every
   check done before the tag (a check made on the branch is taken over when
   the merge changed nothing it looked at). The checklist is reviewed.
4. A maintainer tags that commit `<version>` and pushes the tag. **This
   publishes**: no one approves the run.
5. Follow the release run (Actions, Release). The run of 1.0.0b4 took
   about 23 minutes from the tag to the GitHub release (run
   46664226686); the time depends on the run and on the queue of
   GitHub's runners. The version is on PyPI as soon as the
   publish job succeeds, even while github-release still runs or has
   failed. Write down the run URL and the sha256 of both files. If a job
   fails, see "When the release run fails" below. Do not start CI by hand
   on the version tag while the run goes on: it would share the run's
   concurrency group and one of the two would be cancelled.
6. After publishing: download the two files that
   `https://pypi.org/pypi/collective.lancedb/<version>/json` lists under
   `urls`, compare their sha256 with the run's summary, unpack them, and
   run on each the three commands of section 1, item 1 (`<directory>` is
   the unpacked directory), then items 4 and 6 of section 1. Install
   `collective.lancedb==<version>` from PyPI into an empty environment
   with constraints, run `make smoke-wheel` on the downloaded wheel, and
   look at the PyPI page. These checks do not wait for github-release.
7. The next development version goes in through its own branch and pull
   request (`VERSION=<next version>.dev0 make set-version`, then
   `make lock`).

Watch the repository's Actions and releases. A release run or an upload
that no maintainer started is yanked at once (see below).

### When the release run fails

Only "Re-run failed jobs" is used: it keeps the build's files. "Re-run all
jobs" builds again, and new files are never called the same files. If the
build's artifact is gone (expired or deleted), the version is not published
from a new build: the next version starts from step 1.

- guard, test, build or smoke failed: nothing is on PyPI. A passing
  failure (network) is re-run. A failure of the code, the version or the
  workflow: the tag stays, the fix goes in through a new pull request, and
  the next version starts from step 1 (`CHANGES.md` notes the version that
  was not published).
- publish failed: look at what PyPI has, with the names and sha256 of the
  run's summary:
  `.tools/bin/uv run --no-project --with packaging==26.3 python scripts/release.py pypi-state <version> <sdist> <sdist sha256> <wheel> <wheel sha256>`
  prints `none`, `partial`, `all` or `mismatch`; an answer of PyPI that
  it cannot read stops it, and is never taken as `none`.
  - `none`: re-run the failed jobs.
  - `partial` or `all`: stop; a maintainer decides. The publish action
    refuses a file that PyPI has already, so a re-run does not complete it.
    The missing file may be uploaded by hand only from the run's artifact,
    with its sha256 checked, and only if its attestation can be made as the
    publish job makes it; otherwise stop at that version and go on with
    the next one.
  - `mismatch`: a file on PyPI is not the build's file. Yank the version
    and go on with the next one. A different hash is never success.
- github-release failed: the version is on PyPI already. Before the
  release exists, re-run the failed jobs. If the release exists but lacks
  files, a maintainer adds them with `gh release upload` from the run's
  artifacts: `dist` (the two files) and `signing-artifacts-github-release`
  (the same two files with their `.sigstore.json` signatures, kept by the
  signing step before the release is created). Check the two files against
  the run's sha256 first. Re-running `gh release create` does not add
  them.

### When a check after publishing finds something

1. Yank the version on PyPI at once, with the reason. A version's file
   names are never used again.
2. A secret (a key, a token) is revoked and replaced at the same time:
   yanking does not take the files back.
3. The fix goes in through a pull request and is published as the next
   version; its `CHANGES.md` section names the yanked version and why.
4. Tell the maintainers and the people coordinating the work; if users are
   affected, say so in the GitHub release and in `CHANGES.md`.
5. Write down what was found, in which file and by which check, in the
   filled-in checklist. The matched text itself never goes into a CI log,
   a pull request or a commit.

## 4. PyPI trusted publisher

Set once by the PyPI project's owner (Publishing, add a GitHub publisher):

| Field | Value |
|---|---|
| Owner | `collective` |
| Repository name | `collective.lancedb` |
| Workflow name | `release.yml` |
| Environment name | `pypi` (never empty: only the job in that environment can publish) |

When the repository's administrators can, they add to the `pypi`
environment a required reviewer and "Deployment branches and tags" limited
to version tags, a ruleset that limits who may create version tags, and a
protection of `main`. The workflow and the trusted publisher stay as they
are; step 4 then waits for the approval.
