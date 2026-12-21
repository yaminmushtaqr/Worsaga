# Release Process

Worsaga releases are published to PyPI.

## Pre-release checks

Run from the top of a clean checkout. The audit needs `git`, `bash` and
`python` (or `python3`) on `PATH`, and refuses to run from a subdirectory,
where it would only see that subtree:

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
archive in a third format, a directory and a hidden file all fail it. An
entry the audit does not recognise is an entry it never opened, and whether
an upload then takes it depends on the tool doing the uploading, which is
not something to leave to chance. A name that starts with a dot is a hidden
file whatever it ends in: `dist/.demo-1.0.tar.gz` is not the sdist, because
nothing that expands `dist/*` ever sees it. The two archives the count
found are the two that are unpacked and scanned, and each has to unpack to
at least one file of its own — the audit refuses an archive it cannot
extract, or one with nothing in it, rather than scanning the empty
directory that would leave. Their own file names are checked before
anything is hashed or printed, since those names are published as they are.

Add `--manifest PATH` if something downstream should check the artifacts
against what was audited. It writes the sha256 of every file in `dist/` in
`sha256sum`'s own format, and only on a passing audit, so `sha256sum -c
PATH` (`shasum -a 256 -c PATH` on macOS) immediately before an upload
compares the bytes that were cleared against the bytes about to be
published. Point it outside the checkout
(`--manifest "${TMPDIR:-/tmp}/dist-digests.txt"`) so the `git status
--short` above stays clean.

Anything already at `PATH` is deleted before the audit starts, so a failed
run cannot leave an earlier run's manifest for the next step to read as
current. `PATH` inside `dist/` is refused outright, by whatever route it
gets there: the one-sdist-one-wheel check has already run by the time the
manifest is written, so a manifest there would be a third entry nothing
ever inspected. That question is settled before the deletion, and if it
cannot be answered — the interpreter is missing or fails, or the path
cannot be followed — the audit stops without removing anything. It is
asked again just before the manifest is written, when the build has made
`dist/` and another spelling of it can be recognised.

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

The scans read what unpacks, so the audit first requires each archive to be
nothing but its members, laid out the way `python -m build` lays them out,
and refuses the whole archive otherwise. It does not try to make sense of
every way an archive can be put together; it asks for the plain shape and
turns the rest away:

- An sdist is one gzip stream, with no header field but the file name,
  holding one tar archive that ends at its end marker. A second stream or a
  second archive after the first would never be listed, let alone read.
- A wheel is its entries end to end, then its directory and end record: no
  archive or entry comment, no extra field, nothing before, between or
  after. Each entry's compressed bytes must end where its records say and
  inflate to the length and checksum they give, because a reader stops at
  the declared size and never sees what was stored past it.
- A member is a regular file or an empty directory, under a relative path
  of its own. A symbolic or hard link, a device, a FIFO or a sparse file is
  refused; so is a tar member with an extended header beyond the few a
  plain file needs, a name listed twice or twice but for letter case (the
  later member overwrites the earlier), an absolute path, a drive letter,
  a path that climbs out with `..`, and a name with a NUL or a line break
  in it. A tar member's name is checked as the tar reader returns it,
  which ends at the first NUL in the header; anything after that NUL is
  header bytes, scanned with the rest of what is left over (below).

It judges all of that from the archive's own records rather than from what
lands on disk, because the disk gives a different answer on each platform —
one `tar` recreates a link, another copies the target in its place or stops
because the target is missing, and unpacking a wheel writes a link entry
out as an ordinary file. Nothing is written until the whole list has
passed. The members are then written out by the audit itself, each to a
new file, and the files on disk are compared with the names in the list, so
a member that did not arrive under its own name fails the audit instead of
going unread. No `tar` or `unzip` is involved, so what an archive is judged
to hold does not depend on the platform the audit runs on.

What is left of an sdist once its members' bodies are set aside — the gzip
header, every field of each tar header, and the zero padding after each
body and after the end marker — is scanned for the leak-shaped patterns as
it stands. A wheel that has passed the checks above has nothing left over
to scan: every byte of it is a member's body, a member's name, or a fixed
field a few bytes long.

A tar header also records the account and group that built it. On Linux
and macOS those are the names of whoever ran the build, and they are
published with the sdist. The audit prints them and does not fail on them:
the build that reaches PyPI runs as the CI runner's account. If you build
a release by hand, read that line of the output.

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

Deciding that a file is prose is deliberately strict, and looking for a
token is not allowed to wait on it. A file that opens with a byte-order
mark is decoded as far as it goes and scanned for the leak-shaped patterns
even if it is cut off mid-character or is mostly not printable, and every
file with a NUL byte is scanned for them a second time with its NUL bytes
taken out.

Names are scanned as well as contents — a secret can be the file name — and
so are the targets of symbolic links, which are never followed: the target
string is the whole of what git stores and what an archive ships, so
reading through a link scans some other file and leaves the link itself
unexamined. A link's name and its target are two separate strings to the
scans, so a link called `.env` is still a file called `.env`. Inside an
artifact the names come from the archive's own list, directories included,
and a link there fails the audit outright; its target is not printed. A
tracked file whose name has a line break in it fails too, because names
are reported by line.

A few things are let through on purpose: an example hostname, the
placeholder home directory `/home/user/`, the commit an action is pinned
to, and the hashes in a lock file or a wheel's `RECORD`. Each excuses the
one value it matches and nothing else on the line, so a real hostname
beside an example one is still a finding, and so is a password in the
comment after a pinned action. The exception for hashes covers a bare hex
run in such a file; it is never applied to a name.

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

`uv.lock` records the project's own version, so step 1 leaves the lock out
of step with `pyproject.toml` until it is regenerated. Run `uv lock` after
changing the version and commit the lock with the release. CI installs with
`uv sync --locked`, which stops on a lock that is out of step rather than
re-resolving it, so a release commit that forgets this fails every test job
instead of being tested against something other than what the lock says.
The publishing workflow runs its tests the same way, so a tag on such a
commit publishes nothing. The same goes for any change to a dependency
range.

Published versions and release tags are immutable. Never move or reuse a tag
after its distributions reach PyPI: PyPI will not replace a filename that has
already been published. If history or release contents must change, increment
the package version and create a new tag.

## Repository settings the workflows rely on

These live in the repository's settings on GitHub, not in a file, so no
test and no workflow can check them:

- **Code scanning's default setup stays off.** `codeql.yml` is the advanced
  setup. With default setup switched on as well, GitHub refuses the results
  a workflow uploads. To move to default setup, delete `codeql.yml` first.
- **The dependency graph stays on**, as it is by default for a public
  repository. Without it `dependency-review.yml` fails on every pull
  request.
- **Dependabot alerts and security updates** are switched on in the
  settings. `.github/dependabot.yml` only schedules the weekly version
  updates, and its one-week delay applies to those alone.
- **Two jobs are not ones to require before merging.** "Latest dependency
  versions (not from uv.lock)" can fail because a release upstream broke
  something, whatever the pull request changed — but also because the
  change itself works with the locked versions and not with the newest
  ones, which are what somebody installing Worsaga gets. Read its failure
  before merging, and before tagging: the publishing workflow tests on the
  lock, but its smoke test installs the wheel's mcp extra afresh. "Dependency
  audit" runs only when the dependencies change, and a required check that
  never reports leaves a pull request waiting for ever.
- **Scheduled runs stop after 60 days without activity** in a public
  repository: the weekly audit and code scan are then switched off until
  they are re-enabled from the Actions tab.
- **Release tags are pushed one at a time.** GitHub starts no workflow
  for tags when more than three are pushed at once, which leaves a tag
  unscanned and unpublished. The secret scan runs on a tag's push beside
  the publishing workflow, which does not wait for it; the tagged commit
  is meant to be one main already has, where the scan has run.

Dependabot keeps the pinned actions and `uv.lock` current. It does not see
two versions that are written inside the workflows and raised by hand: the
uv version (`version:` in `ci.yml`, `dependency-audit.yml` and
`publish.yml`, which must agree), and the gitleaks version with its digest
in `secret-scan.yml`.

When the dependency audit fails, the workflow file lists the ways forward
in order: take the fixed version into the lock, change the declared range,
or — only where no fix exists yet — add an `--ignore-until-fixed` with the
reason beside it. uv stops honouring such an exception once the advisory
lists a fixed version it can read, and not before: an advisory whose
record never gains one keeps the exception in force however long ago the
fix was released. So every exception is looked at again before each
release, and taken out by hand once a fix is in the lock.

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

The audit writes a digest manifest, and the build job stores it as an
artifact in the very next step — before the editable install and the test
suite, which run code from the tree as the same user. The publish job
downloads that stored copy and the distributions, and checks one against
the other before it uploads anything; that is the check a release rests
on. The build job also compares `dist/` with its own copy of the manifest
just before uploading the distributions, which fails earlier and says why,
but proves less. Both checks compare membership as well as digests, so a
file that appeared in `dist/` after the audit fails there instead of being
published.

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
