# Release Process

Worsaga releases are published to PyPI.

## Pre-release checks

Run from a clean checkout:

```bash
git status --short
python -m pip install --upgrade build twine
pytest
rm -rf dist
python -m build
bash scripts/audit_public_release.sh --dist-only
python -m twine check dist/*
```

Build once, then audit and publish those files. `--dist-only` scans the
`dist/` that is already there instead of building its own copy, which is the
only way the audited artifacts and the published artifacts are provably the
same ones; the tracked-file scans run either way. Plain
`bash scripts/audit_public_release.sh` still builds first, for a check that
is not part of a release. The audit prints the sha256 of each artifact it
read, so a published file can be matched back to the run that cleared it.

**Clear `dist/` first**, as above. `python -m build` adds to that directory
rather than replacing it, so an earlier version's wheel or sdist survives
there, gets audited alongside the new one, and is uploaded by any command
that expands `dist/*`. The audit refuses a `dist/` holding anything other
than exactly one sdist and exactly one wheel, and refuses an archive it
cannot extract rather than scanning the empty directory that would leave.

Then run the MCP server out of the wheel itself, in a virtual environment
that has nothing else in it (`smoke-env/Scripts/` on Windows):

```bash
python -m venv smoke-env
smoke-env/bin/python -m pip install "$(ls dist/*.whl)[mcp]"
smoke-env/bin/worsaga --version
WORSAGA_DEMO=1 smoke-env/bin/python scripts/mcp_smoke.py
```

The test suite runs against `src/`, so it cannot catch a dependency that is
right in `pyproject.toml` and wrong in the built distribution — an import
failure there surfaces at the client's start-up, not in CI.

Inspect package contents:

```bash
tar -tzf dist/worsaga-*.tar.gz | sort
python -m zipfile --list dist/worsaga-*.whl
```

Confirm the source distribution and wheel do not include credentials, local
planning files, private deployment notes, or institution-specific data. The
audit script also unpacks and scans both built artifacts.

## Repository hygiene

If a private repository previously contained personal planning or private
release history, do not simply flip that repository public. Publish from a
fresh public repository or a clean public branch with only release-safe
history.

Ignoring a file prevents future commits, but it does not remove old content
from git history.

## Versioning

1. Update `pyproject.toml`.
2. Update `src/worsaga/__init__.py`.
3. Update `CHANGELOG.md`.
4. Commit the release.
5. Tag with `vX.Y.Z` only after all checks pass.

Published versions and release tags are immutable. Never move or reuse a tag
after its distributions reach PyPI: PyPI will not replace a filename that has
already been published. If history or release contents must change, increment
the package version and create a new tag.

## Publish via trusted publishing

The `publish.yml` workflow publishes tagged releases to PyPI using trusted
publishing. Configure the PyPI project to trust the GitHub repository,
environment, and workflow before running it.

To publish:

```bash
git tag vX.Y.Z
git push origin vX.Y.Z
```

The workflow builds the distributions once, then audits them, checks their
metadata, runs the tests, smoke-tests the wheel's MCP server, records their
sha256 digests, and publishes those same files.

## Manual fallback

Use a scoped PyPI API token only if trusted publishing is unavailable:

```bash
python -m twine upload dist/*
```

This uploads every distribution in `dist/`, so it publishes exactly what the
audit cleared only if `dist/` was cleared before the build. Run the
pre-release checks above first; the audit fails on a `dist/` that holds
anything else.

Never commit PyPI tokens.
