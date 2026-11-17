# axt-ig-trade

Python client library for the IG trading platform.

## Publishing

Releases published on GitHub are built and uploaded to PyPI by
[`.github/workflows/publish.yml`](.github/workflows/publish.yml). Before each
release, update the package version in `pyproject.toml` to match the release
version.

To enable publishing without a PyPI API token, configure a trusted publisher in
the PyPI project's **Publishing** settings:

- Owner and repository: this GitHub repository
- Workflow name: `publish.yml`
- Environment: leave blank (the workflow does not use a GitHub environment)

The workflow also builds the distributions on pull requests and pushes to
`main` and version tags; only a published GitHub release is uploaded to PyPI.
