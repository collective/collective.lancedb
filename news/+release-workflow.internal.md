Pushing a version tag publishes the release from GitHub Actions
(`.github/workflows/release.yml`): the tag is checked, CI runs on all four
combinations, the files are built once, smoke-tested, published to PyPI
with Trusted Publishing and attached to a signed GitHub release.
