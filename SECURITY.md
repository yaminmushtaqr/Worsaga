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
   wherever Worsaga keeps it — the operating system's credential store,
   Worsaga's configuration file, or both — says which, and prints the
   address of the page in step 1 on the site the token was stored for
   (or, when that site can no longer be told, says to use the one you set
   it up for); it contacts nobody, which is why step 1 is still yours to
   do. If the
   token was supplied through `WORSAGA_TOKEN` or a credentials file of your
   own (`WORSAGA_CREDS_PATH`, `--creds-path`), Worsaga cannot remove it:
   `logout` says where it is and exits 1, and you remove it there — a shell
   profile, an MCP client's configuration, that file. The same goes for a
   configuration file that is a link or no longer parses: `logout` leaves
   it as it is rather than deleting it whole, and you edit or delete it
   yourself. `logout` also removes the key the cache's feedback digests are
   made with (see below), which is kept with the token. The cache, index and
   downloads hold course data rather than the token; `worsaga purge` lists
   them and `worsaga purge --all --yes` deletes the downloads, the state
   records and the current account's rows (another account's rows, and
   older rows no account can be shown to own, need `--all-accounts` and
   `--quarantined` as well). Feedback text you chose to keep with
   `--store-feedback` is in the cache, not the configuration, so `logout`
   leaves it and `purge --cache --yes` removes it. Every path is in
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
- **Where the token is kept.** With the optional `secure` extra installed
  (`pipx install "worsaga[mcp,secure]"` or `pip install "worsaga[secure]"`),
  `worsaga setup` keeps the token in the operating system's credential
  store — Windows Credential Manager, the macOS Keychain, or a Secret
  Service keyring on Linux — and the config file holds the site address,
  the user id and the name of the store entry, never the token (setup looks
  for the `keyring` package itself, however it was installed). Without it,
  the token is kept in the config file in
  **plain text**, and setup says so in as many words. **Anyone with access
  to your OS user account can read a plain-text token**, and so can any
  program you run. A token already in the file moves into the store with
  `worsaga setup --move-to-keyring`; `worsaga doctor` says where the token
  is, and warns when it is kept in two places. If the extra is installed
  but the store cannot be used (a locked keychain, a Linux session with no
  Secret Service, a `keyring` install that fails to load, or a backend the
  package itself would not recommend, the plain-text file backends of
  `keyrings.alt` among them), setup stops and asks rather than falling
  back to plain text on its own; any other third-party backend you select
  is trusted as the package presents it. Where the package chains several
  stores, the token goes to the first of them only, the one that was
  checked; if that one only reads (as some package-index helpers do),
  setup says so rather than hand the token to another. On Windows the
  entry is kept on this machine only, not roamed with the profile, unless
  you set `KEYRING_PROPERTY_PERSIST` yourself, and an entry that would
  last only until sign-out is rewritten when the token moves there.
- **Which site gets the token.** A token in the credential store is only
  ever sent to the site it was stored for: its entry is named for that
  site, so a config file whose address has been changed since is refused
  rather than given the token, and so is a `--url` or `WORSAGA_URL` naming
  another site. A token kept in plain text in the config file goes to the
  address written in that same file. Nothing else records which site it
  was issued for, so changing that address is your statement of where the
  token belongs; a `--url` or `WORSAGA_URL` naming a site other than the
  file's is still refused, and the token for that site has to be given
  explicitly. A site address that contains the token itself is refused by
  setup before anything is sent or saved.
- **What is never lost.** Setup and `--move-to-keyring` read what a
  credential store entry held before replacing it, and put it back if the
  write, the check that it reads back, or the config file write that
  follows fails. On macOS the `keyring` package replaces a Keychain item
  by deleting it before it adds the new one, so if adding the new token
  and putting the old one back both fail, no token is left in the store;
  setup says so, and the token has to be set up again. The config file
  names the entry setup wrote, so `logout` removes that entry, and
  reports it when it cannot be found rather than saying the token is
  gone. An error from the store about reading an entry never repeats what
  the store said, which could include the token.
- **File permissions.** The config file and every store Worsaga writes are
  owner-only: mode `0600` (directories `0700`) on Linux and macOS. On
  Windows, which has no such modes, each file and directory Worsaga creates
  — downloads and their temporary files included — is created with its
  own access list, in the same call that creates it: full control for
  your account, SYSTEM and Administrators, nothing inherited — so a folder
  that lets other users or groups read its contents does not pass that on,
  not even for a moment. Where Windows cannot apply one (a FAT or exFAT
  drive, some network shares) Worsaga prints a warning and the file keeps
  its folder's permissions; where the list would shut Worsaga's own
  process out (some sandboxes), what the file had before is put back and
  that is said too. One kind of file Worsaga does not create itself: the
  journal SQLite keeps beside the cache or the index while it writes,
  which takes whatever its folder passes on. In a folder Worsaga created,
  that is the private list; with `WORSAGA_CACHE_PATH` or
  `WORSAGA_INDEX_PATH` pointing into an existing folder that lets others
  read new files, the journal is readable to them while it exists, and
  Worsaga warns once when it opens a database there. The config file is
  in `%LOCALAPPDATA%\worsaga\worsaga\config.json`, inside your user
  profile. Files and folders written by older versions inherited the
  profile's permissions — which include any group another program has
  added to your profile — and keep them until Worsaga writes the file again
  (the config file, the state records) or opens it (the cache and the
  index). Downloaded files already on disk, and the folders themselves,
  keep what they inherited.
- **What redaction is for.** Worsaga removes the token, and anything shaped
  like a credential, from what it prints, logs and returns, so that an
  accidental reflection - Moodle echoing a link with the token in it, an
  error message, a log line - never reaches a terminal, a log or an agent.
  It does not try to defeat somebody who already holds the token and splits
  it on purpose, around a control sequence in a course title, say: they
  have nothing left to take.
- **What the cache keeps of instructor feedback.** Not the words, unless you
  ask for them with `--store-feedback`: whether there is feedback, and a
  sixteen-character digest of it, so that an edit still shows up as a
  grade change. The digest is an HMAC under a random 256-bit key kept with
  the configuration — `feedback.key` beside the config file, or the
  credential store beside the token when the token is kept there — and
  never in the cache, so reading the cache does not let anyone confirm a
  guess at what an instructor wrote. It does still show which grades share
  a comment: the same words under the same key give the same digest, which
  is what lets an edit show up.
  The key is registered with the output redactor wherever it is read, and
  `worsaga config` says where it is without printing it. Someone who can
  read both the cache and the key file can still check a guess; on Windows
  the config file and the cache share a folder, which is one reason to keep
  the token, and with it the key, in the credential store. Digests an older
  version stored without a key are keyed in place once there is a key: the
  first time the cache is opened after a sync that collects grades has made
  one. Until then they stay as they were.
- Prefer the guided `worsaga setup` flow.
- Do not paste `worsaga --json` output publicly if it includes course, grade,
  message, material, or internal Moodle information.

## Supply chain

What stands between an upstream problem and a Worsaga release:

- **A lock that CI installs.** `uv.lock` pins every dependency, the `mcp`,
  `secure` and `yaml` extras included, and the tests run on exactly those
  versions. A lock that no longer matches `pyproject.toml` fails the build
  instead of being quietly re-resolved. One job installs the newest
  versions the declared ranges allow, so that a breaking release upstream
  is seen early.
- **A weekly vulnerability audit** of both sets of versions — the locked
  ones and the newest allowed ones — against the OSV database. It also
  runs when the dependencies change on `main`, and on a pull request that
  changes them, which audits the locked versions only; a finding fails
  it.
- **Dependabot** proposes updates to every package in the lock, the
  dependencies of dependencies included, and to the pinned GitHub Actions
  once a week. Nothing is merged automatically.
- **CodeQL** analyses the Python source and the workflow files.
- **A secret scan** is configured for every push, to any branch or tag,
  and every pull request, and reads every commit each one adds or
  proposes. Whether it starts is up to GitHub's own rules: a push or pull
  request whose latest commit message asks to skip CI (`[skip ci]` and the
  like) starts no workflow, nor does a push of more than three tags at
  once, and a push runs the workflows of the commit it pushed, so a tag on
  a commit from before the scan was added is not scanned. The made-up
  tokens the tests have used are listed in the workflow, each by its
  commit, file and line; the list counts only where all of history is
  read, and only for commits `main` already has, so a change cannot use it
  to excuse what it brings.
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
