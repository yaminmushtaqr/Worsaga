# Security

Worsaga handles Moodle credentials and may access private course data.

## Reporting a vulnerability

Report security issues **privately**, through GitHub's private vulnerability
reporting: open the repository's **Security** tab and choose **Report a
vulnerability**. That opens a private thread visible only to the maintainer,
so a report can include enough detail to reproduce the problem without
publishing it first.

Please do not open a public GitHub issue for a security report, and in
particular never put tokens, credentials, private Moodle URLs, course data,
grades, messages, notifications, or downloaded materials in one — a public
issue cannot be un-published.

## Supported versions

Security fixes target the **latest release on PyPI**. Older versions are not
patched; if you are reporting against an older one, please check whether the
current release still has the problem.

## If you think your token has leaked

A Moodle web-service token is equivalent to your Moodle access. If one has
been exposed — committed to a repository, pasted into a chat or an issue,
left in a shell history, or read off a shared machine:

1. **Revoke it in Moodle first.** Profile → **Preferences** → **Security
   keys** → **Reset** on the relevant service. This is the only step that
   actually stops the token working; everything else is cleanup.
2. **Remove the local copies.** `worsaga logout` takes the token out of
   Worsaga's configuration file and prints the address of the page in step
   1; it contacts nobody, which is why step 1 is still yours to do. If the
   token was supplied through `WORSAGA_TOKEN` or a credentials file of your
   own (`WORSAGA_CREDS_PATH`, `--creds-path`), Worsaga cannot remove it:
   `logout` says where it is and exits 1, and you remove it there — a shell
   profile, an MCP client's configuration, that file. The cache, index and
   downloads hold course data rather than the token; `worsaga purge` lists
   them and `worsaga purge --all --yes` deletes them. Every path is in
   [What Worsaga stores](README.md#what-worsaga-stores) in the README, and
   `worsaga config` prints where each one is on your machine.
3. **Report it privately** — via the Security tab, as above — if you think
   Worsaga itself is at fault: if it wrote the token somewhere it should not
   have, printed it in output, or failed to redact it.
4. **Keep the report clean.** Never include the token itself, your Moodle
   URL, or course content in a public issue, and prefer a redacted
   reproduction even in a private report.

Bear in mind that backups, filesystem snapshots, and cloud file-sync clients
may still hold a copy of the configuration file after `worsaga logout`, or
after you delete it, and that neither is secure erasure of the disk. That is
why step 1 comes first: revoking the token is what makes those copies
worthless.

## Token safety

- Never commit your Moodle token.
- Treat your Moodle token like a password. Worsaga never asks for your
  university password itself — see
  [Worsaga never asks for your password](README.md#worsaga-never-asks-for-your-password).
- Credentials are stored in a local plaintext JSON config file, with
  owner-only file permissions where the OS supports them. **Anyone with
  access to your OS user account can read it.** OS-keychain storage may be
  offered later.
- Prefer the guided `worsaga setup` flow.
- Do not paste `worsaga --json` output publicly if it includes course, grade,
  message, material, or internal Moodle information.

## Supply chain

What stands between an upstream problem and a Worsaga release:

- **A lock that CI installs.** `uv.lock` pins every dependency, the `mcp`
  and `yaml` extras included, and the tests run on exactly those versions.
  A lock that no longer matches `pyproject.toml` fails the build instead
  of being quietly re-resolved. One job installs the newest versions the
  declared ranges allow, so that a breaking release upstream is seen early.
- **A weekly vulnerability audit** of both sets of versions — the locked
  ones and the newest allowed ones — against the OSV database. It also
  runs on any change to the dependencies, and a finding fails it.
- **Dependabot** proposes updates to the lock and to the pinned GitHub
  Actions once a week. Nothing is merged automatically.
- **CodeQL** analyses the Python source and the workflow files.
- **A secret scan** reads every commit that is pushed or proposed.
- **Workflows that can do little.** Third-party actions are pinned to
  commits, tokens are read-only unless a job has to write, and releases go
  to PyPI through trusted publishing, so there is no stored upload
  credential to steal.

The lock is what the project is tested with. An installation from PyPI
resolves its own versions inside the ranges `pyproject.toml` declares, so
keeping your own environment current is still worth doing — an advisory
against a dependency is fixed by upgrading that dependency, and does not
wait for a Worsaga release unless the declared range has to change.

## Scope

Worsaga is read-only against Moodle and writes only to local stores on your
own machine. Reports about accidental write-like behaviour, token leakage,
unsafe file downloads, path traversal, or unexpected exposure of private
course data are in scope.

Running Worsaga as a shared, multi-user, remote, or hosted service is
explicitly unsupported, and reports that depend on such a deployment are out
of scope — see [One machine, one user](README.md#one-machine-one-user).
