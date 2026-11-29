# axt-ig-trade

Python client library for the IG trading platform.

## Development checks

Install the development dependencies and enable the local pre-commit checks:

```sh
uv sync --group dev
uv run prek install
```

The pre-commit hook formats Python files with Ruff, then runs the test suite,
Ruff checks, and `ty` before each commit. VS Code is configured to format Python
files with Ruff on save; install the recommended Ruff and Python extensions. Run
the same checks manually with `uv run prek run --all-files`. CI runs the checks
independently before building, so validation does not depend on local hooks.

## Publishing

Commits pushed to `main` are checked by
[`.github/workflows/publish.yml`](.github/workflows/publish.yml). Conventional
Commit messages determine whether a release is needed and the version bump:

- `fix: ...` bumps the patch version.
- `feat: ...` bumps the minor version.
- Include `BREAKING CHANGE: ...` in the commit body, or use `type!: ...`, to
  bump the major version.
- Other commit types do not trigger a release unless they include a breaking
  change.

To enable publishing without a PyPI API token, configure a trusted publisher in
the PyPI project's **Publishing** settings:

- Owner and repository: this GitHub repository
- Workflow name: `publish.yml`
- Environment: leave blank (the workflow does not use a GitHub environment)
