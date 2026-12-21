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
than exactly one sdist, exactly one wheel and nothing else — a stray
archive in a third format, a directory and a hidden file all fail it, since
an entry the audit does not recognise is an entry it never opened and the
upload takes it anyway. A name that starts with a dot is a hidden file
whatever it ends in: `dist/.demo-1.0.tar.gz` is not the sdist, because
nothing that expands `dist/*` ever sees it. The two archives the count
found are the two that are unpacked and scanned, and each has to unpack to
at least one file of its own — the audit refuses an archive it cannot
extract, or one with nothing in it, rather than scanning the empty
directory that would leave.

Add `--manifest PATH` if something downstream should check the artifacts
against what was audited. It writes the sha256 of every file in `dist/` in
`sha256sum`'s own format, and only on a passing audit, so `sha256sum -c
PATH` immediately before an upload compares the bytes that were cleared
against the bytes about to be published. Point it outside the checkout
(`--manifest "${TMPDIR:-/tmp}/dist-digests.txt"`) so the `git status
--short` above stays clean.

Anything already at `PATH` is deleted before the audit starts, so a failed
run cannot leave an earlier run's manifest for the next step to read as
current. `PATH` inside `dist/` is refused outright: the one-sdist-one-wheel
check has already run by the time the manifest is written, so a manifest
there would be a third entry nothing ever inspected and every upload of the
whole directory would take.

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

Before it unpacks either one it reads the archive's member list and refuses
the whole archive if the list holds anything the scans would not then read:
a symbolic or hard link, a device or a FIFO; a name listed twice, or two
names that differ only in letter case, where the later member overwrites
the earlier; an absolute path or one that climbs out with `..`. It does
this from the list rather than from what lands on disk because the disk
gives a different answer on each platform — one `tar` recreates a link,
another copies the target in its place or stops because the target is
missing, and unpacking a wheel writes a link entry out as an ordinary file.
The members are then written out by the audit itself, each to a new file,
and the files on disk are compared with the names in the list, so a member
that did not arrive under its own name fails the audit instead of going
unread. No `tar` or `unzip` is involved, so what a member list is judged to
hold does not depend on the platform the audit runs on.

Files carrying a NUL byte — the tracked screenshot, and any compiled member
of an artifact — are scanned too, but only for the leak-shaped patterns: a
long hex run, a key header, a token assignment, a real hostname, a local
machine path. The two patterns that look for ordinary English words about
licensing and distribution are not applied to them, because a blob can
carry such a word innocently and a false positive here is a release that
cannot ship. The audit names every file it read that way, so the narrower
treatment is visible in its output.

UTF-16 and UTF-32 files are the exception, and worth knowing about on
Windows: PowerShell's redirection operators write UTF-16 by default, so a
note or an exported config can arrive in it, and every second byte being a
NUL made such a file read as binary while putting a byte no pattern accepts
between every two characters of anything inside it. The audit detects wide
text, decodes it, and scans the result with the full pattern set, listing
what it decoded and in which encoding.

Names are scanned as well as contents — a secret can be the file name — and
so are the targets of symbolic links, which are never followed: the target
string is the whole of what git stores and what an archive ships, so
reading through a link scans some other file and leaves the link itself
unexamined. A link inside a built artifact fails the audit outright, since
a member that is not a regular file is a member nothing opened; its target
is not printed.

A finding says where and which pattern, and never what the text was. It
prints the file and the line number — just the file, for one read as binary
— under the name of the scan that found it, and neither the matching text
nor the line it sat on: what these patterns match is a credential, a real
hostname or a home directory, and the log of a CI run on a public
repository is published. The same care is taken with names. Any line the
audit would print that holds one of those shapes is withheld, and a name
that is itself the match is given by position instead: `tracked name 17`
is line 17 of `git ls-files`, so `git ls-files | sed -n '17p'` shows it in
a local checkout, and a member of an artifact is reported as being inside
the sdist or the wheel.

The scans are over bytes, in the `C` locale whatever the terminal is set
to, and the two ends of a long hex run are "not an ASCII letter, digit or
underscore". A token inside curly quotes, straight after an accented
letter, or beside bytes that are not valid UTF-8 is found like any other;
under a UTF-8 locale it was not, and which of those cases were missed
depended on the machine.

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
metadata, runs the tests, smoke-tests the wheel's MCP server, and publishes
those same files.

The audit writes a digest manifest, which is verified twice: at the end of
the build job, immediately before the upload, and again in the publish job
after the download, on the other runner. Both checks compare membership as
well as digests, so a file that appeared in `dist/` after the audit fails
there instead of being published. The steps in between — the editable
install and the test suite — run code from the tree, which is why a printed
digest that nothing compares is not enough.

A `workflow_dispatch` run against a tag publishes, exactly as a tag push
does; the publish job is gated on the ref being a tag, not on how the run
started. That is the way to get a release out when a tag push produces no
run. Dispatching against a branch runs the build job as a dry run and
stops.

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
