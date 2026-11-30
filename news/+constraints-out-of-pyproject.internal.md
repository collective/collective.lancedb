The Plone constraints of development and CI moved from the package's
`pyproject.toml` to a development project in `dev/` (a uv workspace with
the package as its member), with the lock in `dev/uv.lock`. The
`pyproject.toml` of the sdist no longer carries uv settings, and
`make dist` checks that.
