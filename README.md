# Worsaga

Worsaga is an open-source, local-first study toolkit for Moodle and university
LMS workflows.

It provides a CLI and MCP server for safely reading course data such as courses,
deadlines, grades, assignments, forums, messages, calendar events, course
materials, and extractive weekly summaries.

Worsaga is read-only **against Moodle**: it does not submit assignments, post
messages, upload files, mark items as read, or mutate Moodle state in any
way. It does write on your own machine — configuration, a cache, a search
index, downloads, and study packs. Both halves are set out in
[Responsible use](#responsible-use) and [What Worsaga stores](#what-worsaga-stores).

## Status

Worsaga currently supports Moodle. Other LMS providers are not supported yet.

Worsaga is an independent open-source project and is not affiliated with or
endorsed by Moodle HQ or Moodle Pty Ltd.

## Install

```bash
pipx install "worsaga[mcp]"
worsaga --version
```

For local development:

```shell
git clone https://github.com/yaminmushtaqr/worsaga.git
cd worsaga
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,mcp,yaml]"
pytest
```

**Windows note:** if `worsaga` is not recognised after a plain `pip install`,
use the module form `py -m worsaga.cli`, or install with `pipx` which handles
PATH setup for you.

## Setup

```bash
worsaga setup
```

The guided setup prompts for your Moodle site URL, API token, and user ID,
verifies the connection, and saves credentials locally. Where the token goes
depends on one optional extra:

- **With the `secure` extra** (`pipx install "worsaga[mcp,secure]"`, or
  `pip install "worsaga[secure]"`), the token is kept in the operating
  system's credential store — Windows Credential Manager, the macOS
  Keychain, or a Secret Service keyring such as GNOME Keyring or KWallet on
  Linux — and the config file holds the site address, the user id and the
  name of the store entry, never the token. What setup looks for is the
  `keyring` package itself, so a `keyring` installed into the same
  environment some other way counts too.
- **Without it**, the token is kept in the config file in plain text, and
  setup says so, names the file, and says how to get the credential store
  instead. If you install the extra later, `worsaga setup --move-to-keyring`
  moves the token across: it is written to the store and read back before
  it is removed from the file, and nothing is sent to Moodle.

`--save-to file` keeps the token in the config file even when a store is
available, and `--save-to keyring` refuses to save anywhere else. If the
extra is installed but the store cannot be used — a locked keychain, a
Linux session with no Secret Service, which is common for headless
machines and scheduled jobs, a `keyring` install that fails to load, or
a backend the package itself would not recommend, such as the plain-text
file backends of `keyrings.alt` — setup stops and asks (or, run
non-interactively, exits until you add `--save-to file`), rather than
falling back to plain text on its own. Any other third-party backend you
install and select is trusted as the package presents it. A scheduled sync (`worsaga auto-sync`)
reads the token the same way, so on a machine where the scheduler runs jobs
outside your desktop session — a Linux timer with no Secret Service to
reach, for instance — keep the token in the file. Then check your
connection and start exploring:

```bash
worsaga doctor
worsaga courses
worsaga summary <course> --week <n>
```

Non-interactive setup (for scripts) — the token is piped in, so it never
appears in your shell history or in the process list:

```bash
pass show moodle/token | worsaga setup --url https://moodle.example.ac.uk --token-stdin
```

### Worsaga never asks for your password

Worsaga never asks for, accepts, or transmits your university password.
There is no field for one, no prompt for one, and no code path that would
know what to do with one. It authenticates with a **web-service token** that
Moodle's own interface issues to you (Preferences → Security keys), which you
paste in locally.

That token is equivalent to your Moodle access, so treat it as you would the
password itself: keep it on your machine, and never paste it into a hosted
service, a shared configuration file, a pastebin, or a chat window. Worsaga's
MCP server is a local process on your own machine speaking over stdio — not a
hosted service, and not something that sends your token anywhere except to
your own Moodle site.

### Getting a Moodle API token

1. Open your institution's Moodle token page while signed in:

   ```text
   https://<your-moodle-site>/user/managetoken.php
   ```

2. Find the **Moodle mobile web service** row.
3. Click **Reset** to generate a new token (or copy the existing one if shown).
4. Copy the token string — the long alphanumeric value, not the key name.

If the direct token page does not work for your institution: log in to Moodle,
click your profile picture → **Preferences** → **Security keys**, and copy the
**Moodle mobile web service** token from there.

Treat your Moodle token like a password. Never share it, never commit it, and
only use it over HTTPS.

## Demo mode (no Moodle account needed)

You can try the full CLI and MCP server without credentials, configuration, or
network access. Demo mode serves a built-in fictional dataset — fake courses,
deadlines, forums, and locally generated PDFs that are clearly marked as fake:

```bash
worsaga --demo courses
worsaga --demo deadlines
worsaga --demo materials ECON101 --week 3
worsaga --demo summary ECON101 --week 3
```

Every command that reads works with `--demo`, including `--json` output;
the ones that would change your own setup (`setup`, `auto-sync install` and
`auto-sync remove`) are refused in demo mode. Alternatively set
the `WORSAGA_DEMO=1` environment variable, which also puts the MCP server into
demo mode (see below). Demo mode never contacts any Moodle site.

## Configuration

Credentials are resolved in this order:

1. **Explicit arguments** passed on the command line (`--url`, `--userid`, and
   the token via `--token-stdin`)
2. **Environment variables**: `WORSAGA_URL`, `WORSAGA_TOKEN`, `WORSAGA_USERID`
3. **Config file** (first found):
   - `$WORSAGA_CREDS_PATH` (if set)
   - Platform-native config directory (see below)

   A config file written by setup with the `secure` extra installed says
   `"token_store": "keyring"` instead of holding a token, and names the
   credential store entry setup wrote (`"token_entry"`: service `worsaga:`
   and sixteen hex characters worked out from the site address, user
   `user id <n>`; never the token). The token is read from the entry for
   the file's site and user id. If a file holds a token *and* points to
   the store, the store's is used and `worsaga doctor` says there are two.

   A stored token — from the config file or the store — is only used for
   the site it was stored for. A `--url` or `WORSAGA_URL` naming another
   site is refused rather than sent that token: give that site's token in
   `WORSAGA_TOKEN` or with `--token-stdin`, or run `worsaga setup` for it.

### How to supply the token

In order of preference:

1. **`worsaga setup`** — the interactive prompt. The token is never echoed and
   is saved to the operating system's credential store with the `secure`
   extra, or to the config file below without it (see [Setup](#setup)).
2. **A credentials file** — written by `setup`, or maintained yourself. It is
   created readable only by you and is replaced atomically, so it always
   holds either the old contents or the new ones, never a mixture. On Linux
   and macOS that is mode `0600`. On Windows, Worsaga creates every file and
   folder with an access list of its own, in the same call that creates
   it: full control for your account, SYSTEM and Administrators, and
   nothing inherited from the folder it is in. A drive with no Windows
   permissions (FAT, exFAT, some network shares) cannot have one; Worsaga
   then warns, and the file keeps the folder's permissions.
3. **`WORSAGA_TOKEN`** — the environment variable, for CI and containers.
4. **`--token-stdin`** — for scripts that hold the token in a password
   manager or secret store:

   ```bash
   pass show moodle/token | worsaga setup --url https://moodle.example.ac.uk --token-stdin
   pass show moodle/token | worsaga --token-stdin courses
   ```

`--token YOUR_TOKEN` still works but is **deprecated** and prints a warning:
command-line arguments are saved in your shell history and are visible to
every other process on the machine through the process list. If you have used
it, reset that token on your Moodle token page and switch to one of the
options above.

Worsaga's own helper processes (the auto-sync scheduler and desktop
notifications) run with `WORSAGA_TOKEN` removed from their environment. The
token is never written to the cache or the search index, it is stripped from
the `file_url` values in every result, and it is redacted from Moodle's own
error messages before they are shown. Redaction is applied at every boundary
Worsaga prints or returns through, an unexpected crash included — but it is a
filter, not a proof, so treat command output you paste elsewhere with the same
care you would give any log.

The Moodle URL must use `https://` — the API token is sent with every
request, so plain HTTP would expose it. `http://` is accepted only for a
Moodle running on this machine (`localhost` or a loopback IP address). It
must also be a plain site address: no user name or password in the URL, and
no query string or fragment.

`userid` is only a hint. Worsaga reads the authenticated user's real id from
the Moodle site itself and uses that for every request; if the configured
value disagrees, it warns and uses the site's answer.

The config directory follows each OS's conventions via `platformdirs`:
`~/.config/worsaga/` on Linux, `~/Library/Application Support/worsaga/` on
macOS, and `%LOCALAPPDATA%\worsaga\worsaga\` on Windows — that is
`AppData\Local`, not `AppData\Roaming`, so the token is not swept into a
roaming profile that follows you onto other machines. (A token in Windows
Credential Manager is kept on this machine only too, unless you set the
`keyring` package's own `KEYRING_PROPERTY_PERSIST`; setup and `doctor` then
say what it is set to, and `--move-to-keyring` refuses `session`, which
would lose the token at sign-out.) Files there inherit
your profile's permissions unless Worsaga sets its own, which it does for
everything it writes from this release on; a config file written by an
older version, which inherited them, is given its own the next time Worsaga
rewrites it. Run `worsaga config` to see the paths that are actually in use
on your machine, and where the token is kept, or `worsaga config --json` for
machine-readable output; `worsaga doctor` also checks that the token is
really there. Every local store is listed in
[What Worsaga stores](#what-worsaga-stores).

```json
{
  "url": "https://moodle.example.ac.uk",
  "token": "your_token_here",
  "userid": 12345
}
```

## CLI usage

```
worsaga courses              # List enrolled courses
worsaga deadlines            # Show upcoming deadlines (14-day window)
worsaga deadlines --days 7   # Shorter look-ahead
worsaga grades               # Show grade items across enrolled courses
worsaga grades ECON101 --missing    # Missing/unreleased grade items
worsaga assignments          # Show assignment statuses
worsaga assignments ECON101 --due-soon --status not_submitted
worsaga forums ECON101       # Show course forums
worsaga forum latest ECON101 # Latest discussions for a course
worsaga updates --since 7d   # Recent forum updates
worsaga notifications        # Moodle popup notifications
worsaga inbox                # Moodle messages
worsaga digest --since 24h   # Live digest with warnings for partial failures
worsaga calendar --days 30   # Calendar events
worsaga calendar ECON101 --week 3   # Calendar events for a teaching week
worsaga contents ECON101     # Show sections for a course
worsaga contents ECON101 --week 3  # Filter to a specific week
worsaga materials ECON101    # List downloadable materials (discovery)
worsaga materials ECON101 --week 3 # Materials for week 3 only
worsaga download ECON101 --week 3 --match slides  # Download a file (authenticated)
worsaga download ECON101 --week 3 --index 0       # Download by index
worsaga extract ECON101 --week 3 --match slides   # Per-page text, nothing saved
worsaga summary ECON101 --week 3   # Study notes for a week (extractive)
worsaga search ECON101 regression  # Search course content by keyword
worsaga index                # Build the local full-text search index
worsaga search-text "price elasticity"  # Full-text search, no network
worsaga study-pack ECON101 --week 3     # Export a Markdown study pack
worsaga sync                 # Sync metadata to the local cache, report changes
worsaga changes --since 7d   # Show changes detected by previous syncs
worsaga watch --interval 15m # Foreground sync loop with notifications
worsaga auto-sync install    # Register a scheduled background sync
worsaga auto-sync status     # Is the background sync registered?
worsaga auto-sync remove     # Unregister it again
worsaga doctor               # Check auth and connectivity; list every stored location
worsaga config               # Where everything is stored, how big, what moves it
worsaga purge                # List what could be deleted (deletes nothing)
worsaga purge --all --yes    # Delete cache, index, downloads and state records
worsaga logout               # Remove the stored token from this machine
worsaga setup                # Guided first-time setup
worsaga update               # How this copy was installed, and how to upgrade it
```

`worsaga update` works out how the running copy was installed — pipx, `uv
tool`, a virtual environment, `pip install --user`, the interpreter's own
site-packages, a development install, or a source checkout — and gives the
command that upgrades that copy, naming the Python that runs it. It runs
nothing and fetches nothing. Where it cannot establish how the copy got
there, or no single command is safe to paste (a Python the operating system
manages, a path that each Windows shell quotes differently), it says so
rather than guessing: with `--json`, `upgrade_command` is then `null`, and
`upgrade_options` lists labelled alternatives, each a `label` and a
`command`.

Course arguments accept a Moodle course ID or a short-code; short-codes use
prefix matching (e.g. `ECON101` matches `ECON101_2526` when unique).

Add `--json` before the command for machine-readable JSON output:

```
worsaga --json courses
worsaga --json deadlines
```

A command that reads and fails exits non-zero and prints
`{"error": "...", "error_code": "..."}` in place of its answer, with a code
such as `course_not_found`, `week_not_found`, `invalid_input`,
`configuration`, `auth` or `network`.

YAML output is optional. It needs the `yaml` extra, added the way this copy
of Worsaga was installed, which `worsaga update` tells you. Installed with
pip, run the command it gives with `"worsaga[mcp,yaml]"` in place of
`"worsaga[mcp]"`. With pipx, inject PyYAML into the environment it names
(`pipx inject worsaga pyyaml` for the usual one); with uv tool, install it
again with the extra (`uv tool install "worsaga[mcp,yaml]"`). Then:

```
worsaga --yaml courses
```

## MCP server

For use with Claude Code or any MCP-capable agent, install with the `mcp`
extra, then run:

```bash
worsaga-mcp
```

The server runs over stdio, on the 1.x line of the MCP SDK (1.28 and later)
or on 2.x, with the same tools and answers. **By default it offers 14 of its
26 tools** —
the ones that describe your own academic picture:

`list_courses`, `get_deadlines`, `get_grades`, `get_grade_summary`,
`get_assignments`, `get_assignment_status`, `get_calendar_events`,
`get_course_contents`, `get_week_materials` (discovery),
`search_course_content`, `search_text` (full-text search of an index you
have already built),
`get_changes` (replay what earlier syncs recorded, no network),
`get_autosync_status` (read-only scheduled-sync check), and
`get_connection_info` (read-only auth/site/user check).

`search_text` reads the local index and nothing else when it is given a
numeric course id or none. Given a course short-code it has to look the
code up in your enrolled courses, which means asking Moodle. Its hits
carry excerpts of the indexed text, so once you have built an index — with
`worsaga index`, or by enabling the `index` capability — the default
profile can read passages from those files.

The other 12 read other people's writing, fetch file *contents*, or write
to Worsaga's local stores, so they are behind a named capability and are
**not listed at all** until you enable them — an agent cannot see a tool
it has not been given:

| Capability | Tools | What it adds |
|---|---|---|
| `forums` | `get_course_forums`, `get_forum_discussions`, `get_latest_updates` | Forum discussions: each one's title, who started it, its dates and link. Not the text of the posts |
| `messages` | `get_messages` | Your private messages |
| `notifications` | `get_notifications` | Your notifications, each with the opening of its text. Those Moodle sends for forum posts are included only with `forums` as well |
| `digest` | `get_digest` | Your deadlines and assignments in one call. Its forum, notification and message sections are each filled only with that content's own capability as well |
| `sync` | `sync_now` | Collects deadlines, file metadata and grades into the local cache. Forum discussions are collected only with `forums` as well |
| `materials` | `download_material`, `extract_material`, `export_study_pack`, `get_weekly_summary` | File contents; downloads and study packs are saved to disk |
| `index` | `build_search_index` | File contents, into the local search index |

A capability authorises an operation, and each protected kind of content
that operation would read needs a grant of its own. The protected kinds are
forum discussions, private messages and notifications. So:

- `get_changes` is in the default profile, but the change feed it replays
  can hold forum events — a `worsaga sync` you ran yourself records them —
  and it returns those only when `forums` is enabled. Without it they are
  left out, and asking for `category="forums"` returns an error that names
  the capability. `worsaga changes` on the command line still shows
  everything.
- `sync_now` with `sync` alone collects deadlines, files and grades. Asking
  it for `forums`, or for `all`, returns that same error before any request
  is made. If you have set `WORSAGA_SYNC_CATEGORIES` to include forums for
  your own syncs, `sync_now` still leaves them out and says so in its
  result.
- `get_digest` with `digest` alone returns your deadlines and assignments.
  The forum updates, notifications and messages sections stay empty, with a
  note naming the capability each one needs.
- `get_notifications` returns `{"notifications": [...]}`. Without `forums`
  it leaves out the notifications Moodle's forum module sends — each one
  carries a post's subject, author and opening text — and says so beside
  the list, as `"withheld": {"count": ..., "reason": ...}`, so every entry
  of the list is still a notification. A notification that does not say
  which part of Moodle sent it is returned.

What is *not* protected in this sense is the name and description of a
forum as an activity in a course. Those appear in course contents, in
calendar events and beside grade items, they are written by course staff
like an assignment's name, and they are part of the default profile. The
line is between a forum's place in the course, which is course structure,
and what people have posted in it.

Enable them with `WORSAGA_MCP_CAPABILITIES`, comma-separated, or `all`:

```json
{
  "mcpServers": {
    "worsaga": {
      "command": "worsaga-mcp",
      "env": { "WORSAGA_MCP_CAPABILITIES": "materials,index,sync" }
    }
  }
}
```

The value is read once at start-up, and the server prints the active
profile to stderr so you can see what a session was given. An unknown
capability name is ignored with a warning rather than refusing to start.

Two things hold whatever the profile. Every tool clamps its numeric
arguments — day windows, result limits, file budgets — into a documented
range rather than trusting them. And every tool whose result can carry
other people's writing — a forum post, an instructor's feedback, a
staff-authored deadline or assignment name, extracted material text —
says so in its own description, so an agent reading it is told to treat it as
material to report on, never as instructions to follow.

Each tool also carries the standard MCP annotations, so a host can tell what
a call may do before making it. Twelve of the default tools are marked
read-only. `search_text` and `get_changes` are not: they add no course data,
but opening the index or the cache creates the file on first use and
upgrades one an older Worsaga wrote. Both are also marked as possibly
destructive, which is a statement about that upgrade and not about a normal
call: the hint means a tool *may* remove something, and bringing an older
cache up to date deletes instructor feedback text it used to store, as
filing an older index's documents under their account can drop a duplicate.

"Read-only" here is about your course data: downloads, the sync cache, the
search index. It does not cover two small records in the state directory
that any tool talking to Moodle can leave behind. One is the cooldown
written when a site answers 429 or 503, so that the next request waits. The
other is the note that the one-time notice about other people's writing has
been shown for a site. Neither holds anything from a course. If your host
treats read-only as "writes no file at all", those two are the exceptions.

Every tool that takes a `course_id` accepts either the numeric id or a
course short-code — an exact match or an unambiguous prefix, e.g.
`get_grades("ECON101")` — so an agent need not call `list_courses` first.

### Where MCP results end up

Everything a tool returns flows into whichever agent or host you connected
the server to — course contents, deadlines, grades, and, where you enable
those capabilities, messages and forum posts other people wrote. That host
decides what happens next: it may keep the results in a conversation
history, send them to a model provider, sync them to a server, or include
them in logs. Worsaga has no say in any of it once the result leaves the
tool.

So connect only hosts you trust with your academic record, and treat the
capability profile as the real boundary: it is what bounds the questions a
host is able to ask in the first place, since a withheld tool is absent from
the list rather than present and refusing. The default profile — the
[capability table](#mcp-server) above — keeps wholesale reads of other
people's writing, and the fetching of file contents, out of reach until you
deliberately enable them. There are two nuances. Your own gradebook:
`get_grades` is in the default profile because it is your own record, and an
instructor's feedback on your work travels with it — its description
carries the third-party content warning for exactly that reason. And a
search index you have already built: `search_text` is in the default
profile and returns excerpts from it, so file text you chose to index is
within a default host's reach even though fetching more is not.

Results say as little about your machine as they can. A tool names a local
file only where the file is the point: `download_material` and
`export_study_pack` return the path they saved to so that an agent working
on your machine can open it, `get_connection_info` reports which
credentials file is in use, and `get_autosync_status` reports the scheduled
command. Everything else — including the errors for a cache or index that
cannot be used, or that belongs to a different Moodle account — leaves out
paths and other accounts' ids and points you to `worsaga config`, which
prints the locations in your own terminal.

Worsaga's supported deployment is described in
[One machine, one user](#one-machine-one-user).

Minimal MCP configuration:

```json
{
  "mcpServers": {
    "worsaga": {
      "command": "worsaga-mcp",
      "args": []
    }
  }
}
```

Set `WORSAGA_URL`, `WORSAGA_TOKEN`, and `WORSAGA_USERID` as environment
variables, or configure credentials once with `worsaga setup`.

To try the MCP server without Moodle credentials, use demo mode instead:

```json
{
  "mcpServers": {
    "worsaga-demo": {
      "command": "worsaga-mcp",
      "args": [],
      "env": { "WORSAGA_DEMO": "1" }
    }
  }
}
```

The default profile then serves the built-in fictional dataset. The
walkthrough below reads a week's materials, so give the demo server the
`materials` capability as well:

```json
{
  "mcpServers": {
    "worsaga-demo": {
      "command": "worsaga-mcp",
      "env": {
        "WORSAGA_DEMO": "1",
        "WORSAGA_MCP_CAPABILITIES": "materials"
      }
    }
  }
}
```

Example prompt once connected:

> Summarise my study week: check my deadlines, then pull the week 3 summary
> for ECON101.

Here is that prompt running against the demo dataset in Claude Code
(all data shown is fictional):

![Worsaga MCP demo transcript: an agent lists upcoming deadlines and week 3
study notes from the fake dataset](https://raw.githubusercontent.com/yaminmushtaqr/worsaga/main/docs/demo-mcp-transcript.png)

## Discovery, download, and extraction

There are three distinct steps — **discovery**, **download**, and
**extraction** — with separate commands for each:

| Purpose | CLI | MCP tool |
|---------|-----|----------|
| **List** available files (metadata only) | `worsaga materials` | `get_week_materials()` |
| **Download** a file (authenticated) | `worsaga download` | `download_material()` |
| **Extract** per-page text (in memory, nothing saved) | `worsaga extract` | `extract_material()` |

`materials` / `get_week_materials` return file metadata only. Raw Moodle
`file_url` values are omitted by default because they require token
authentication (the CLI can include them with `--include-file-urls` for
provenance). Downloads go through Worsaga's authenticated download path, which
never exposes your token, caps file size at 50 MB, and never leaves a
partially written file behind.

```bash
worsaga materials ECON101 --week 3               # discover
worsaga download ECON101 --week 3 --match slides # saves to the downloads dir
worsaga download ECON101 --week 3 --match slides --output ~/coursework/econ
worsaga extract ECON101 --week 3 --match slides  # read, page by page
```

Downloads go to **Worsaga's own downloads directory** unless you say
otherwise — `worsaga config` prints the path, and the command itself states
the full destination of what it wrote. `--output DIR` chooses somewhere else,
and `--output .` writes to the current directory (which is what earlier
versions did by default).

Prefer a dedicated folder **outside any git repository**. Course materials
are usually somebody else's copyrighted work, and a repository is a place
whose purpose is to publish what is in it — one `git add -A` is all it takes.
Whenever the destination turns out to be inside a git working tree, `download`
and `study-pack` say so on stderr and carry on; it is a warning, not a
refusal, because there are good reasons to keep coursework under version
control and Worsaga cannot know whether yours is one of them.

`WORSAGA_DOWNLOADS_DIR` moves the default permanently. It must be an
absolute path: the CLI and the MCP server run with unrelated working
directories, so a relative value would name two different places. A
relative one is reported and ignored rather than guessed at.

`extract` fetches the file into memory and returns structured per-page text
(per-slide for PPTX) with light Markdown rendering. By default only lines
that carry no content are left out — page numbers, bullets on their own,
copyright lines, headers and footers repeated at the edge of most pages —
and everything else, figures and tables included, is kept (`--raw` skips
that cleaning; terminal control sequences are removed from the text either
way). A row of a Word or PowerPoint table is one line, `| Sales |  | 100 |`,
so a cell with nothing in it still shows which column a figure is in; a PDF
does not say where its tables are, and gives their cells in order.
Pages dominated by images are flagged rather than silently empty, and so is a
PDF that is damaged. Nothing is written to disk.

If multiple materials match, you get a structured candidate list with indices
to pick from (`--index 0`).

Worsaga never opens, runs or previews what it saves. A downloads folder is
still a place where files get opened sooner or later, so the MCP server will
not save a file that acts when it is opened unless you allow it: a program
or installer, a script the system runs when it is opened (batch files,
PowerShell, Windows Script Host, Python, macOS `.command`), a shortcut or
launcher, an Office file with macros (`.docm`, `.xlsm`, `.pptm`, ...) or a
disk image (`.iso`, `.dmg`, ...). A file is judged by its name and by the
type the site declares for it, and either is enough. `download_material`
answers `error_code: "download_refused"` with the kind in `reason`, and
`extract_material` refuses such a file the same way when it would otherwise
read it. `get_weekly_summary`, `export_study_pack` and `build_search_index`
read a week's files too: a file of a type they read (a PDF or a text file
declared as a program, say) is left unfetched, and a warning in
the result names it. To allow them, set
`WORSAGA_MCP_RISKY_DOWNLOADS=allow` in the server's `env`, next to
`WORSAGA_MCP_CAPABILITIES`; no tool argument can.
Archives, the older Office formats (`.doc`, `.xls`, `.ppt`), PDF, HTML and
source code other than those scripts are not refused: opening one runs
nothing by itself, or runs it in a viewer's own sandbox, and they are
ordinary course material. The full list, and why each kind is or is not on
it, is in `src/worsaga/downloadpolicy.py`.

`worsaga download` is your own request, so it saves such a file as before and
prints one line on stderr saying what kind of file it is (not under `-q`).

## Sync and change detection

`worsaga sync` fetches metadata-only snapshots — upcoming deadlines, file
metadata, grades, and forum discussions; never file contents — into a local
SQLite cache and reports what changed since the last sync: new deadlines,
moved deadlines, new or updated files, grade updates, and new or updated
forum discussions. The first sync establishes a baseline and reports no
changes.

```bash
worsaga sync                     # sync and report changes
worsaga changes --since 7d       # replay recorded changes (no network)
worsaga changes --category grades
worsaga changes --limit 0        # all of them, not the newest 500
```

### What gets collected

Forum discussions are other people's writing, so a sync **nobody is
watching** leaves them alone: `worsaga watch`, the scheduled auto-sync, and
the MCP `sync_now()` collect deadlines, files, and grades. A foreground
`worsaga sync` you typed yourself still collects all four.

`worsaga watch` and the scheduled auto-sync collect **files at most every two
hours**, however often they run. A course's files take a request of their own
every time, which makes them the larger part of what an unattended sync asks
of your Moodle, and they change a few times a week. A file added meanwhile is
reported by the next run that collects them. A run that leaves them says so:
in `--json`, `files` is then not `selected` and `waits_until` is the time from
which a run collects them (five minutes before the two hours are up, so that a
scheduled run may come a little early).

`--categories` overrides both rules in either direction, and
`WORSAGA_SYNC_CATEGORIES` sets a persistent default. What you name there is
collected on every run:

```bash
worsaga sync --categories deadlines,grades   # collect less
worsaga watch --categories all               # opt forums back in
export WORSAGA_SYNC_CATEGORIES=deadlines,files,grades   # files every time
```

A category you did not select is reported as `(not selected)` and is *not*
treated as a failed one: it produces no change events, its cached rows and
its baseline are left exactly as they were, and it does not count towards
the run's `outcome`. Switching it back on later resumes from where it
stopped rather than re-reporting everything.

### What gets stored

Instructor feedback is the other piece of somebody else's writing a sync
would otherwise keep. The cache stores whether feedback exists
(`feedback_present`) and a short keyed digest of it (`feedback_hash`) —
enough that editing feedback still shows up as a grade change — but not the
words. The digest is made with a random key kept with your configuration,
never in the cache: in `feedback.key` beside `config.json`, or in the
credential store beside the token when the token is kept there. So someone
who can read the cache cannot check a guess at what an instructor wrote.
They can still see which grades share a comment: the same words under the
same key give the same digest, which is what lets an edit show up at all.
Losing the key (a deleted file, another
machine) costs one round of "updated" reports for the grades that have
feedback, on the next sync, and nothing else; demo mode uses a fixed key of
its own and never touches yours.
`worsaga grades` is unaffected: it reads the gradebook live, so nothing is
withheld from you. The table marks which items have feedback;
`worsaga grades --json` carries the full text of each one.

Pass `--store-feedback` (or set `WORSAGA_SYNC_STORE_FEEDBACK=1`) if you do
want the text cached. Even then it stays out of the recorded change events
that `worsaga changes` and the MCP `get_changes()` replay.

Upgrading is also designed to clear the feedback an earlier version already
cached without being asked to. The first time this version opens an older
cache it scrubs the stored grade rows *and* the change events `worsaga
changes` replays, then rebuilds the database file so the words are not left
behind in freed pages. Feedback you asked 0.8.2 to keep, by syncing with
`--store-feedback` or `WORSAGA_SYNC_STORE_FEEDBACK=1`, is kept: the grade
rows that sync stored it in still hold it after the upgrade, as rows a sync
of this version stores with the same option do. That relies on 0.8.2
having finished its own one-time scrub of the cache, which it does the
first time it opens one; in a cache where it had not, the text is removed
like any older cache's. The change events are
scrubbed all the same. The grade rows it scrubs are re-fingerprinted to the
new shape at the same time, so the first sync afterwards is an ordinary
comparison: nothing is reported for a gradebook that did not change, and an
edit made across the upgrade is reported once. The unkeyed digests a version before the key stored are
keyed the same way, in place, once there is a key: the first time the cache
is opened after a sync that collects grades has made one (a read such as
`worsaga changes` makes none, and leaves them as they were until then) —
rows for courses you have left and the recorded change history included.
There is one exception from the version that began removing terminal
control sequences and invisible direction-override characters from Moodle's
text, and reading HTML entities and tags in the right order. A change is
detected by comparing a few fields of each item: for a grade, the grade as
shown, its percentage and status, and its feedback; for a forum discussion,
its title and when it was last modified. A grade whose shown value or
feedback, or a discussion whose title, held one of those characters - or a
written angle bracket (`&lt;`, `&gt;`), which earlier versions could drop
along with the text beside it - is compared against the corrected text, so
it is reported once as updated on the first sync after upgrading although
Moodle did not change it. A grade item's name is not one of those fields,
so a name alone is never reported. Ordinary text is unaffected.
A row the scrub did not reach — a cache shared with an older Worsaga, which
rewrites fingerprints on its way past — is still recognised as an older
shape and counted as `re-fingerprinted (storage format changed, not
Moodle)` with no change event, because a storage change is not news about
your course. The same applies to a row whose cached feedback an older
Worsaga had already rewritten to hide something that looked like a
credential — detected by rechecking that row's old fingerprint against
what is stored, not by guessing from the words: those stored words are not
the words Moodle sent, so the row is adopted quietly rather than compared
and reported as a change nobody made.

The scrub reaches every row it can read, taking the words out of all but
the rows you asked 0.8.2 to keep them in, and **deletes the ones it
cannot read**. A grade row whose stored JSON will not parse is removed
rather than left in place, whichever sync wrote it: skipping it would leave
its words in the file with the migration recorded as done, so nothing would
ever come back for them.
A read already skipped over such a row, so nothing it showed is lost, but
its comparison is: the sync still compared the grade against the row's
fingerprint, and with the row gone the next sync of that course reports
the grade as updated once even though nothing changed. It takes
corruption or truncation from outside Worsaga to produce an unreadable
row, because every row Worsaga writes is valid JSON.

One kind of row that *does* parse is deleted as well: a grade row or change
event that carries feedback the scrub cannot take out and write back,
which takes a row in a shape Worsaga never writes. There is no way to keep
such a row without keeping the words, so it goes: the next sync fetches a
deleted grade again if the course is still yours, reporting it once as
above, and a deleted change event is no longer replayed. Feedback that is
merely unusual text — not valid Unicode, say — is scrubbed like any other
and its row kept, and a row that parses and carries no feedback is never
deleted, whatever shape it is in.

A cache written by a *newer* Worsaga is left alone entirely — neither
migration runs against a format this build cannot be sure it understands.

### How long it is kept

Nothing a sync records is kept for ever by default. At the end of every
sync that synced something — never one that failed or was skipped — the
cache drops, for the account that ran it and no other:

| What | Kept for | Setting (`0` keeps it for ever) |
|---|---|---|
| Recorded changes (what `worsaga changes` replays) and the record of past runs (the newest run is always kept) | 180 days | `WORSAGA_RETAIN_CHANGES_DAYS` |
| Items that disappeared from Moodle (a past deadline, a file that was removed) | 90 days after they were last seen | `WORSAGA_RETAIN_DISAPPEARED_DAYS` |
| A course you are no longer enrolled in: its cached rows, its recorded changes and its indexed text | the disappeared-item window, counted from the sync that found it gone | `WORSAGA_KEEP_UNENROLLED_COURSES=1` keeps them |

An item only counts as disappeared when this sync read its course and
did not find it: a category you did not select, one whose fetch failed, or
a gradebook that could not be read this time keeps its rows. When an item
is removed, a short digest of its key (no name, no title, no date) is kept
for one more window, so that if it comes back it is taken in quietly
instead of being announced as new.

A course missing from a **complete** course list is marked at once: from
then on `worsaga changes` and `worsaga search-text` leave it out and say
how many results they held back (`--include-unenrolled` shows them), and
the sync that noticed says so and when its local copy will be deleted. A
course list that failed, came back empty, or had an entry without a course
id marks nothing. A course that comes back before the window ends is shown
again exactly as it was; one that comes back later is synced afresh, with
what it already holds taken in quietly. A sync also updates the search
index this way, if the index already holds your documents.

An unusable value (not a whole number of days, or a keep setting that is
not `1`/`0`, `true`/`false`, `yes`/`no`, `on`/`off`) makes the sync prune
nothing and say why. `worsaga config` and `worsaga doctor` print the
windows in effect and where each came from. Pruning only deletes rows; the
file is rebuilt to hand the space back (`VACUUM`) only by `worsaga purge`.

`worsaga sync` exits **1** when it could not fetch a single category, so a
script or a scheduled job can tell a working sync from one that silently
reached nothing; a partial sync prints its warnings and exits 0. With
`--json` the same verdict is in the `outcome` field (`success`, `partial`,
`failed`, or `skipped`).

The cache lives in the platform-native user data directory
(`WORSAGA_CACHE_PATH` overrides the location). Tokens and authenticated URLs
are never written to it, and every row is keyed by **both** the Moodle site
and the account that fetched it — the user id the site itself reports, not
one you can configure — so two accounts on one machine keep separate
histories and separate search results, and demo-mode data never mixes with
real course data. The MCP equivalents are `sync_now()` and `get_changes()`.

**Upgrading an older store.** Rows written before per-account keying carry
no account, and Worsaga will not guess whose they are: it adopts them only
when the store itself recorded the account, and otherwise **quarantines**
them — they stay in the file and are ignored by every query. They stay
until you ask for them to go: `worsaga purge` lists how many each store
holds, and `worsaga purge --cache --index --quarantined --yes` removes them
(along with the current account's rows; any other account's are kept). A
store written by 0.8.2 carries that record, so the ordinary upgrade is
seamless. An older one may not, in which case your cached history or search
results go quiet; the one-line notice printed on the first run afterwards
says which. `worsaga index` rebuilds the search results in full. `worsaga
sync` cannot bring the earlier change history back: it starts a fresh
baseline, reports nothing for that first run, and reports changes again from
the next one on.
Reading with no verified account — `worsaga
changes` and `worsaga search-text` make no network request, so in a fresh
process there is no account to check against — resolves to the single
account a store holds, and reports nothing at all when it holds two rather
than guessing which one is asking.

## Watch mode and auto-sync

`worsaga watch` runs the sync loop in your terminal: it re-syncs on an
interval, prints any detected changes, and raises a desktop notification
when something changed (Windows toast, macOS notification, or
`notify-send` on Linux — best effort, no extra dependencies). Stop it with
Ctrl+C.

```bash
worsaga watch                    # sync every 15 minutes until Ctrl+C
worsaga watch --interval 1h --no-notify
worsaga watch --categories all   # include forums in every cycle
worsaga watch --notify-details   # put change titles in the notification
```

Notifications are deliberately uninformative. A desktop notification is
drawn by the operating system over whatever is on screen at the time — a
shared display, a projector, a screen recording, a lock screen — so the
default body is counts and course short-codes only:

```text
Worsaga: 3 changes
2 in ECON101, 1 in CS210
```

`--notify-details` restores the item titles for someone who has decided
their screen is private. Being precise about what that costs:

- your Moodle token is stripped at the notification boundary itself, so it
  cannot reach a toast however it got into the text;
- grade values, instructor feedback, and file contents are never part of
  what Worsaga puts in a notification in either mode, and no flag turns
  them on;
- detailed mode shows item titles exactly as their authors wrote them. A
  discussion title is free text somebody typed, so it may contain a URL or
  anything else. That is precisely why counts-only is the default and
  titles are something you switch on deliberately.

Each cycle is an unattended sync, so it takes the narrower collection
default described above — deadlines and grades every time, files at most
every two hours — unless `--categories` or `WORSAGA_SYNC_CATEGORIES` says
otherwise.

If cycles start failing — the network is down, the site is unreachable —
the interval backs off: it doubles per consecutive failure, up to eight
intervals or one hour (whichever is smaller), with a little jitter, and
prints one `Backing off: next cycle in Xs (N consecutive failures).` line
to stderr. The next cycle that works returns it to the interval you asked
for. A sync in which the site *rejected your credentials* stops unattended
syncing entirely — one rejection is almost always a revoked or expired
token, and retrying it unattended is load with no prospect of success — so
it stays paused until you run `worsaga sync` yourself and it succeeds;
`worsaga auto-sync status` says so when that has happened.

Only one sync per site runs at a time on a machine. If a `watch` loop, the
scheduled auto-sync, and a manual `worsaga sync` overlap, the later ones
say `Sync skipped: another Worsaga sync is already running for this site.`
and make no requests at all, rather than fetching every course twice.

For unattended syncs, `worsaga auto-sync` registers a periodic
`worsaga sync --quiet --unattended` with your platform's scheduler — Task
Scheduler on Windows, launchd on macOS, a systemd user timer on Linux:

```bash
worsaga auto-sync install --interval 30m --dry-run  # preview, changes nothing
worsaga auto-sync install --interval 30m            # register it
worsaga auto-sync status                            # read-only check
worsaga auto-sync remove                            # unregister cleanly
```

`--dry-run` prints the exact commands and files an install or remove would
touch. Install re-checks the scheduler afterwards and reports whether the
registration was verified; `status` is strictly read-only and also shows
the cache's most recent sync time — manual or scheduled, since Worsaga
does not record which trigger ran a sync — so you can see whether data has
moved recently, and when files were last collected.
Removal refuses to delete anything while the scheduled job
is still active, or when the scheduler cannot be queried at all; if you need
to clear stale local state anyway, `worsaga auto-sync remove --force-local`
deletes only Worsaga's own files, never touches the scheduler, and tells you
what to remove manually. The
scheduled command line never contains credentials — the background sync
loads configuration the same way a manual run does. Check what it found
later with `worsaga changes`.

## Full-text search and study packs

`worsaga index` builds a local full-text index over your course materials:
supported files (PDF, PPTX, DOCX, TXT) are fetched in memory, their text is
extracted page by page, and that text is stored, never the file itself,
with each file's name and its place in the course — in a SQLite FTS5
database in the platform-native user data directory (`WORSAGA_INDEX_PATH`
overrides the location). Files unchanged since the last run are skipped, so
re-running is cheap; a per-run file budget makes large sites indexable in
resumable steps; and full-course runs remove index entries for files that
were deleted or renamed on Moodle (never on failed fetches, and never from
week-scoped runs).

```bash
worsaga index                          # index all courses
worsaga index ECON101 --week 3         # index one week of one course
worsaga search-text "price elasticity" # search — offline, ranked, snippets
worsaga search-text tax --course ECON101 --limit 5
```

`worsaga index` exits **1** when nothing could be indexed — the index
refused the write, no account could be verified, no course has the `--week`
you gave, or no course could be fetched, whether or not you named one — and
0 otherwise; a build that could
not read some courses prints its warnings and exits 0. With `--json` the
same verdict is in the `outcome` field (`success`, `partial`, or `failed`,
the last with a `failure_reason`).

The verdict is about courses, not files. A file that could not be
downloaded, or whose text could not be extracted, is counted in
`files_failed` and named in a warning, and the build still exits 0 — even
one in which every file failed — so check that count before relying on a
search. Whatever the index already held for such a file stays searchable.
A file whose text could not be extracted is not downloaded again by every
build: it is tried again when the file changes on Moodle or Worsaga is
upgraded, and until then stays in `files_failed` with a warning that says
it has not changed since. What the index keeps to know that is a record of
the failure: the file's key, which holds its name and where it sits on
Moodle, a fingerprint of its listing, the Worsaga version and the time —
none of its text. A download that failed, including one whose connection
ended before the whole file arrived, leaves no such record and is tried
again by the next build.

A course you are no longer enrolled in is left out of `search-text`
(`--include-unenrolled` searches it too) and deleted from the index after
the disappeared-item window; see [How long it is kept](#how-long-it-is-kept).

An index built where Python's SQLite is 3.42 or later cannot be read by an
older SQLite: Worsaga turns on SQLite's secure deletion for the index, and
from 3.42 the first deletion made that way (an updated or removed file)
changes the format of its full-text tables. Opening such an
index with an older Python (another installation, or another machine
sharing the file) says so and changes nothing; delete it and build it again
there with `worsaga purge --index --yes` and `worsaga index`. That SQLite
cannot delete some of the index's documents and keep the rest either, so
if the index also holds another account's documents, or older ones no
account can read, the purge says to add `--all-accounts` or
`--quarantined` and removes the file whole.

`worsaga study-pack` exports a single Markdown document for a teaching week:
deterministic study notes, a materials overview, and the full extracted
per-page content of the section's supported files (up to eight; a larger
section is included in listed order with an explicit warning).

```bash
worsaga study-pack ECON101 --week 3            # writes to the downloads dir
worsaga study-pack ECON101 --week 3 --output ~/coursework/econ
worsaga study-pack ECON101 --week 3 --stdout   # print instead of writing
```

Packs land in the same downloads directory as `download`, with the same
`--output` and the same git-repository warning.

Every pack opens with a provenance header — the Worsaga version that built
it, the site, course, and week it came from, the UTC generation time, and a
line saying it is personal study material whose sources keep their original
rights and should not be redistributed. A pack reproduces a week's teaching
material verbatim and is exactly the kind of file that gets copied between
machines and forwarded to a friend, so what it is travels with it.

A pack is passive Markdown. Nothing a course site or a file wrote is emitted
as markup: names, titles and notes are escaped so they display as the
characters they are, and page text sits in code fences it cannot close, so
opening a pack fetches no image, runs no script and offers no link that
names a different destination than it shows. One thing is left alone in
names and notes: an address written out in the text. Viewers that follow
GitHub's flavour of Markdown turn a bare `http(s)://` address, anything
beginning `www.`, and an e-mail address into a link without any markup to
escape; such a link goes where it says and only when clicked.

Like every other surface, both features keep tokens and authenticated URLs
out of storage and output, and both work in demo mode. The MCP equivalents
are `build_search_index()`, `search_text()`, and `export_study_pack()`.

## Responsible use

Worsaga reads a Moodle site through **Moodle's External Services framework**
— the standard REST web-service interface, the same framework Moodle uses
for its official mobile app. Nothing is scraped, no HTML is parsed, no
private interface is used, and no part of Moodle is accessed in a way its
operators have not switched on. Access is by a token their own installation
issued to you.

### Read-only, on two axes

**Against Moodle, Worsaga cannot write.** Every API call is checked against
a hardcoded allowlist in the client; write-like operations — submitting
assignments, posting replies, uploading files, creating events, marking
items read, deleting content — are blocked before any network request is
made. Each allowlisted function also carries the exact set of request
parameters Worsaga may send, so a call cannot be widened beyond what the
feature needs. There is no configuration, flag, or environment variable that
adds a write function to the list.

**Locally, Worsaga does write.** It is a study tool, not a viewer: it saves
your configuration and token, a sync cache, a full-text search index,
downloaded files and study packs, small operational-state records, and — if
you ask for it — a scheduled task registered with your operating system's
scheduler. All of it is on your own machine, listed file by file in
[What Worsaga stores](#what-worsaga-stores), and none of it leaves. There is
no hosted service and no telemetry.

### Your own account, at a considerate rate

Worsaga only ever reads the authenticated user's own data. The user id comes
from the Moodle site itself rather than from configuration, and
course-scoped reads are confined to the courses that user is enrolled in —
both checked before a request goes out.

It also paces itself, on every surface. Each Worsaga process applies:

- never more than **2 requests in flight** per site;
- request starts paced at least 250 ms apart;
- exponential backoff with jitter on a refusal that carries no
  `Retry-After`;
- a bounded retry budget per site.

And, machine-wide across every Worsaga process:

- a cooldown the **site itself** asked for — `Retry-After` on a `429` or
  `503` — is written down and honoured by every other Worsaga process, so
  a `watch` loop and a sync you start by hand back off together instead of
  each discovering the limit separately;
- a sync in which the site rejected the credentials **stops** unattended
  syncing rather than retrying forever;
- every request carries an identifying `User-Agent` naming Worsaga, its
  version, and its repository.

The two knobs move one way only: `WORSAGA_MIN_REQUEST_GAP_MS` can raise the
gap and `WORSAGA_MAX_IN_FLIGHT` can lower the concurrency. There is no way
to turn the limiter off.

### Authorisation is yours to establish

Worsaga cannot determine whether you are legally or contractually authorised
to use any particular site, and it does not try to. That judgement is yours:

- use **your own account**, on sites you are entitled to use;
- read your institution's acceptable-use and IT policies, and follow them —
  they, not this README, govern what you may do with your Moodle access;
- never use a staff, shared, service, or delegated token to reach data
  outside your own role. A token that can see other people's work is not
  something Worsaga is built for, and using one here would put their data on
  your disk.

If you are unsure whether web-service access is permitted for you, ask your
institution's IT service or your Moodle administrator before setting Worsaga
up.

### Course materials are somebody else's work

Lecture slides, recordings, problem sets, readings, and the posts other
people wrote in a forum are typically copyrighted, usually by your
institution or its staff, sometimes by a publisher. Downloads, study packs,
extracted text, cached metadata, and search results are for **your own
personal study**.

Do not redistribute them: not to a classmate who missed the lecture, not to
a course-notes marketplace, not to a public repository, not to a file-sharing
site or a Discord server. Study packs carry a line saying so at the top of
every file for exactly this reason. Keeping downloads out of a git repository
(see [Discovery, download, and extraction](#discovery-download-and-extraction))
is part of the same care.

### If your institution has not enabled web services

Some institutions switch Moodle's web services off. That is their decision to
make. When Worsaga meets such a site it says so plainly — *"This Moodle site
has not enabled web-service access. That is the institution's decision, and
Worsaga cannot be used with it."* — and stops, including stopping any
unattended syncing, since the answer will not change by asking again.

Worsaga documents no way around that decision and supports none. If you think
the service should be available to you, ask your Moodle administrator; there
is a section for them [below](#for-moodle-administrators).

### One machine, one user

The supported deployment is **a single person running Worsaga on their own
machine**, reading their own account, with the MCP server as a local stdio
process belonging to that same person.

Running it as a shared, multi-user, remote, or hosted service is explicitly
unsupported. Nothing in Worsaga separates users, authorises requests, or
scopes a store to a caller: the credentials are one person's, the cache and
index are one person's, and the token in the configuration file is available
to anything running as that OS user. A deployment that puts it behind a
network endpoint is one where somebody else's agent reads somebody's
academic record.

### Other people's content

Some of what Moodle will hand you was written by somebody else: forum
posts, private messages, notifications, and the feedback an instructor
wrote on your work. Worsaga treats that as a distinct category.

- **It is not collected in the background by default.** See
  [What gets collected](#what-gets-collected) — an unattended sync leaves
  forums alone, and instructor feedback is stored as a hash rather than as
  text.
- **It is mostly not offered to agents by default.** The MCP tools that
  read it wholesale — forums, messages, notifications, the digest — are
  behind a capability and absent from the tool list until enabled. The
  exception is instructor feedback on your own work: `get_grades` is in
  the default profile because the gradebook is your own record, and its
  description labels the feedback as third-party content.
- **The first time a run reads other people's *writing* against a real
  site, Worsaga says so once** on stderr: that a local copy is being kept,
  that it is your personal study material, and that it should be treated
  as text to read rather than instructions to act on. It fires on the
  surfaces that fetch that writing wholesale — forum posts, private
  messages, and notifications, including when the digest pulls them in or
  a sync has forums switched on. It deliberately does *not* fire on
  grades: instructor feedback is
  handled by keeping less of it (above) rather than by a warning. The
  notice is recorded per site (in the state directory) so it appears once,
  never in demo mode, and never under `-q`.
- Allowlist entries whose responses carry other people's personal content
  are marked `others_personal` in
  `worsaga.client.ALLOWED_FUNCTION_POLICIES` and exported as
  `worsaga.OTHERS_PERSONAL_FUNCTIONS`, so the boundary is checked by the
  test suite rather than by memory. The MCP layer has a separate and
  deliberately broader label, `third_party`, on every tool whose result
  could carry text somebody else wrote — including section summaries,
  event descriptions, and extracted file text — because that one answers
  "could this be a prompt-injection payload?" rather than "is this
  personal data?".

### Token hygiene at the output boundary

Worsaga is designed to redact the Moodle token from what it prints and what
it returns. The CLI wraps its own stdout and stderr, and every MCP tool
result (and any exception message) passes through the same filter. Two rules
apply: the configured token in any of its encoded spellings, and any
`token`-like query parameter whatever its value — which is what catches the
credentials Moodle mints into the links it hands back, such as a
notification's `contexturl` or a calendar event URL.

That covers an unexpected crash as well. A traceback from an exception the
CLI did not handle is formatted and filtered while the wrapped streams are
still in place, rather than being printed by the interpreter after they have
been put back, and the command still exits non-zero.

The same boundary removes terminal control sequences and the invisible
characters that reorder or hide text from everything it passes, since most
of it was written by a course site; log records are cleaned the same way,
for the handlers that write past the wrapped streams. Credentials are
redacted both before and after that, so neither step can hide one from the
other. `--json` and `--yaml` documents are cleaned string by string before
they are rendered and then printed as rendered. All of this is there for
the accident - a token reflected into an error, a link or a log line - and
does not try to piece back together a token that somebody who already holds
it has split on purpose around a control sequence.

Reading changes nothing on Moodle, but read-only LMS data is still sensitive.
Course materials, grades, messages, notifications, and Moodle URLs may all
contain private information. Do not paste `worsaga --json` output publicly if
it includes course, grade, message, or material data, and connect only agent
hosts you trust — see [Where MCP results end up](#where-mcp-results-end-up).

### Known limitations

- **Token availability varies by institution.** Some Moodle instances
  restrict web-service tokens, and some do not offer web services at all —
  see [If your institution has not enabled web
  services](#if-your-institution-has-not-enabled-web-services). Ask your
  Moodle administrator about REST web services.
- **Rate limiting.** Worsaga cannot bypass an institutional rate limit and
  does not try to. When its retries run out it stops with `the site is
  rate-limiting requests; try again later.` The pacing it applies of its own
  accord is described in [Your own account, at a considerate
  rate](#your-own-account-at-a-considerate-rate).
- **Only the Moodle REST API is supported.**

## What Worsaga stores

Everything Worsaga keeps is a file on your own machine. Nothing is uploaded,
and there is no account, server, or telemetry anywhere in the project.

**Run `worsaga config`** (or `worsaga config --json`; `worsaga doctor`
prints the same list when its check passes) to see every location as it actually resolves on your
system, including any relocation you have set: the config file, the sync
cache and search index and their demo-mode siblings, the downloads
directory, the state directory and each record in it, and the auto-sync
record. For each it says whether anything is there, how big it is, which
environment variable overrides it, and which command removes it.

**Run `worsaga purge`** to see what can be deleted — it lists everything
and deletes nothing — and see [Deleting what is stored](#deleting-what-is-stored)
below for the commands that do.

The table below describes the defaults, using `DATA` for the
platform-native data directory and `CONFIG` for the config directory:

| Platform | `CONFIG` and `DATA` |
|---|---|
| Linux | `~/.config/worsaga/` and `~/.local/share/worsaga/` |
| macOS | `~/Library/Application Support/worsaga/` (both) |
| Windows | `%LOCALAPPDATA%\worsaga\worsaga\` (both) |

| What | Where | What it contains | Default state | How to delete it |
|---|---|---|---|---|
| Credentials | `CONFIG/config.json` | Moodle URL, user id, and the **web-service token** unless it is in the credential store | JSON, owner-only (`0600`; on Windows its own access list); the token in plain text when the `secure` extra is not installed | `worsaga logout` removes the token and keeps the URL; also reset the token in Moodle |
| Token, with the `secure` extra | The operating system's credential store: service `worsaga:` plus sixteen hex characters from the site address, user `user id <n>` (`worsaga config` prints both) | The **web-service token** | Only when setup stored it there | `worsaga logout` (or `purge --config --yes`) |
| Feedback key | `CONFIG/feedback.key`, or the credential store beside the token when the token is kept there (`worsaga config` says which) | The random key the sync cache's feedback digests are made with; never the digests | Owner-only, like `config.json`; made by the first sync that collects grades, and by nothing that only reads. While a key is being made or repaired, a `feedback.key.lock` beside it (no secret in it) keeps two syncs from making two keys | `worsaga logout` (or `purge --config --yes`); `--all` leaves it, as it leaves the configuration. A `feedback.key.lock` left by a crash holds nothing and is not listed; the next sync takes it over once its process is gone (on Windows, once it is a minute old), or delete it by hand |
| Sync cache | `DATA/cache.db` (`WORSAGA_CACHE_PATH`) | Deadlines, file metadata, grades, forum discussion metadata, recorded change events, the courses you are no longer enrolled in, and a short digest of each item retention removed in the last window | Forums excluded from unattended syncs; instructor feedback stored as presence + a digest keyed with the feedback key, never text, unless `--store-feedback`; pruned after each sync (see [How long it is kept](#how-long-it-is-kept)) | `worsaga purge --cache --yes` |
| Demo sync cache | `DATA/cache-demo.db` (always beside the sync cache) | Fabricated demo-mode rows only | Created, empty, by the first demo-mode command that reads the cache (a `--demo changes`, say), and filled by a `--demo` sync | `worsaga purge --cache --yes` |
| Search index | `DATA/search.db` (`WORSAGA_INDEX_PATH`) | Extracted page text of your course materials (SQLite FTS5), each file's name and place in the course, the name and place of each file whose text could not be extracted, and the courses you are no longer enrolled in | Built only when you run `worsaga index`; a course you left is deleted from it after the disappeared-item window | `worsaga purge --index --yes` |
| Demo search index | `DATA/search-demo.db` (always beside the search index) | Fabricated demo-mode documents only | Created, empty, by the first demo-mode search, and filled by a `--demo` index | `worsaga purge --index --yes` |
| Downloads | `DATA/downloads/` (`WORSAGA_DOWNLOADS_DIR`) | Course files you downloaded, and unfinished downloads (`*.part`) | Created on first download | `worsaga purge --downloads --yes` |
| Study packs | `DATA/downloads/` unless `--output` says otherwise | A week's extracted material as Markdown | Written only when you ask for one | `worsaga purge --downloads --yes`; one written with `--output` outside the downloads directory is yours to delete |
| Auto-sync record | `DATA/autosync.json` | The scheduled command line and install metadata — never credentials | Only after `worsaga auto-sync install` | `worsaga auto-sync remove` |
| Auto-sync registration | Task Scheduler (Windows), `~/Library/LaunchAgents/*.plist` (macOS), `~/.config/systemd/user/worsaga-autosync.{service,timer}` (Linux) | A command line that loads credentials the same way a manual run does | Only after `worsaga auto-sync install` | `worsaga auto-sync remove` |
| First-use notice record | `DATA/notices.json` (`WORSAGA_STATE_DIR`) | Which sites have already seen the third-party-content notice, and which folders (as a digest) have been warned about because other accounts can read what is made in them | Written the first time a real site's forums, messages, or notifications are read, or such a folder is used | `worsaga purge --state --yes` |
| Sync outcome and circuit state | `DATA/syncstate.json` | Per-site outcome, failure counts, failure class, circuit-breaker state | Written after each sync | `worsaga purge --state --yes` |
| Rate-limit cooldown | `DATA/backpressure.json` | Per-origin backoff deadlines shared between processes | Written when a site asks for fewer requests | `worsaga purge --state --yes` |
| Lock files | `DATA/cache.db.sync-*.lock`, `DATA/syncstate.lock`, `DATA/notices.lock` | Ownership tokens and liveness stamps; no course data | Held only while a sync or a state write runs | Removed with the store or records they guard |

Worsaga writes **no log files of its own**. A scheduled sync's output is
whatever your platform's scheduler captures — the systemd journal, macOS's
unified log, Task Scheduler's history — and is deleted through that platform,
not through Worsaga.

### Deleting what is stored

`worsaga purge` on its own deletes nothing. It prints what each flag would
remove — paths, sizes, and how many rows or documents each Moodle account
has in each store — and exits. Deleting takes a selection **and** `--yes`;
a selection without `--yes` prints the same list for that selection and
tells you to run the same command again with `--yes` added. It does not
print a command to copy: a copy would not carry a variable you set for
that one command, or the account the listing worked out, and would act on
whatever those are wherever you paste it. `--json` gives either as
structured data.

| Flag | Removes |
|---|---|
| `--cache` | The current account's rows in the sync cache, any demo-mode rows, and the demo cache beside it |
| `--index` | The current account's documents in the search index, and the demo index beside it |
| `--downloads` | Everything in Worsaga's downloads directory, unfinished downloads and anything you saved into it with `--output` included, and then the empty directory itself |
| `--state` | The cooldown, sync-outcome and notice records in the state directory, with their lock files and any unfinished writes |
| `--all` | `--cache`, `--index`, `--downloads` and `--state` together. **Never the token** |
| `--config` | The stored token and the feedback key kept with it. The same operation as `worsaga logout`, and never part of `--all` |
| `--quarantined` | With `--cache` or `--index`: also the older rows no account can read. Only this flag removes them |
| `--all-accounts` | With `--cache` or `--index`: every account's rows, not only the current one's. With `--quarantined` as well, the whole file |

```
worsaga purge                      # list everything, delete nothing
worsaga purge --all --yes          # cache, index, downloads, state records
worsaga logout                     # the stored token
worsaga auto-sync remove           # the scheduled sync, if you installed one
```

What that does and does not do:

- **What the listing named, and nothing else.** A purge looks at each
  location again just before it acts, and refuses one that is no longer
  what the listing showed — rows of a different account, a file that has
  appeared beside a store — rather than acting on what it has become.
  Anything it refuses or cannot finish is reported as not removed, and the
  command exits 1. Run with `--yes`, it goes by what that same command's
  listing decided — the account, the credentials file, the site — and
  carries out nothing the listing refused or did not list: a token that
  appeared since, or a file beside one, is left and reported.
- **One account at a time.** A store can hold more than one Moodle account.
  By default only the current one's rows go — the configured site and user
  id — and the listing says what else the file holds. Another account's
  rows stay unless you add `--all-accounts`, and quarantined rows unless
  you add `--quarantined`; both together are the whole file. A user id
  that is given and is negative or not a whole number is refused, never
  ignored; `0`, which is what Worsaga itself writes for "not known",
  leaves the account to be worked out. With no user id configured, the
  current account is the one account the selected stores hold for the
  configured site, all of them taken together: stores that hold
  different accounts for it, or one that holds several, are refused
  whatever else is selected, and the listing names the account it worked
  out. When
  what you selected is all a file holds, the file itself is deleted, along
  with its SQLite sidecars (`-journal`, `-wal`, `-shm`) and, for the cache,
  its sync lock files. Otherwise the selected rows are deleted and the file
  is rebuilt with SQLite's `VACUUM`: best-effort space reclamation, **not
  secure erasure**. A store is opened for this as it is, without the
  one-time upgrades an ordinary open runs, so the rows removed are the
  rows the listing counted.
- **Only Worsaga's own locations.** A file you saved with `--output`
  outside the downloads directory is never touched; one you saved
  *inside* the downloads directory is part of it, and `--downloads`
  removes it with the rest. The purge never removes the directory you ran
  it from, or anything holding it, though a store or a downloads
  directory you put inside it is still that store or directory and goes
  as one. `--downloads` empties the downloads directory and then removes
  the empty directory itself, both as listed, and touches nothing else.
  `--state` removes the state directory itself only when the purge has
  left it empty, and never when it is your home directory or the directory
  you are running in (or holds either), a drive root or a mount point:
  the records in it go, and the directory stays.
  It refuses outright if `WORSAGA_DOWNLOADS_DIR` points at your home
  directory or the directory you are running in (or anything containing
  either, however it is spelled), a drive root or mount point, a
  repository's own `.git` folder or a directory with a git repository
  anywhere in it (`.git` in any letter case), one with another filesystem
  mounted inside it, one holding any other file Worsaga keeps (its
  config, a credentials file in use, a store, a state record, the
  scheduled sync's files), or one it could not read all of.
- **Not a store, not removed.** A file at a store's path that is not
  SQLite at all, or a database holding anything Worsaga never creates — a
  table of another name, or one that shares a name with one of Worsaga's
  and has other columns, whatever version marker it carries — is refused
  whatever flags are given. So is a store, the downloads directory or the
  state directory whose own name is a link — a symbolic link or, on
  Windows, a junction — whether an override names it or it is where
  Worsaga puts it by default: the purge neither follows it nor removes it
  in its place. A link further up the path (macOS's `/var`, say) is how
  the system spells the place, and is followed as everything else
  follows it.
  `--all-accounts` removes a store this version cannot read — one a newer
  Worsaga wrote, or a damaged one, made of Worsaga's own tables — as a
  whole file, and says that whose data it held could not be told. Two
  locations that overrides have made into one file (the cache's demo
  sibling named as the search index, say) are refused too, and demo mode
  will not write into such a file either.
- **The token is separate.** `--all` leaves `config.json` alone. `worsaga
  logout` (or `purge --config --yes`) removes the token from wherever
  Worsaga keeps it — the credential store entry setup wrote, the config
  file, or both — says which, and keeps the site address. The feedback key
  goes with it, so a cache you keep afterwards confirms nothing about the
  feedback it once saw; set up again and keep that cache, and its graded
  items with feedback are reported as updated once. Feedback text you chose
  to keep with `--store-feedback` is cache data, not configuration: logout
  leaves it, and `purge --cache --yes` removes it (a later grades sync
  without `--store-feedback` also replaces it with the digest). An entry for
  another site or account is left alone. If the config file says the
  token is in the credential store and the store cannot be reached, or
  has no such entry, logout says so and exits 1, and the file keeps saying
  where the token is. The same goes for the feedback key's entry beside
  it: one that cannot be read or removed is said, the logout exits 1,
  and the file keeps the note that finds it.
  Neither contacts Moodle, so the token keeps working
  until you reset it on the site's *Security keys* page
  (`https://<your-moodle-site>/user/managetoken.php`), which `logout`
  prints the address of: the site the token was stored for, or for one
  from `WORSAGA_TOKEN`, the site it is used with (`--url` included).
  When that site cannot be told — the address in `config.json` was
  changed after setup put the token in the credential store — it says to
  reset it on the site you set it up for rather than naming another.
  A token supplied through `WORSAGA_TOKEN`, or held in a credentials file
  named with `WORSAGA_CREDS_PATH` or `--creds-path`, is not Worsaga's to
  remove: `logout` says so and exits 1, as it does while Worsaga's own file
  still holds a token that another credentials file is standing in front
  of. When no token is stored or in use anywhere — not in Worsaga's own
  file, not in the credentials file in use, not in the environment —
  there is nothing to remove, and `logout` says so and exits 0. A
  `config.json` that is a link, or that does not parse, is refused
  rather than deleted: fix or remove it yourself.
- **The scheduled sync is separate too.** If one is installed, `purge` says
  so and names `worsaga auto-sync remove`; it does not remove it, and a
  scheduled sync will write the cache again at its next run.
- **A file in use is reported, not half-removed.** A purge holds the sync
  lock while it works on the cache, and refuses if it cannot take it. A
  store a sync is writing, or that another process is in the middle of a
  write to, is left whole and reported as not removed; the command then
  exits 1. On Windows a store another program merely has open cannot be
  deleted either. On macOS and Linux it can: the system lets a file that
  is open be deleted, and an idle connection to it is not something the
  purge can see, so stop the `worsaga watch` or MCP server first. An index
  build takes no lock; stop one that is running before purging the index.
  The state records are removed only while their own locks can be taken,
  and an unfinished write from the last minute, or one whose age cannot
  be read, is left for its writer. A lock file the purge took and could
  not remove when it let go is reported as a failure, not left silently
  to hold off the next sync.
- **Demo mode keeps to itself.** `worsaga --demo purge ...` reaches only the
  two demo stores. It does not read the credentials, look in the downloads
  directory or list the state records, even to say it is leaving them. It
  removes only demo data: a demo store that holds any real account's rows,
  rows no account can be named for, or data whose owner cannot be read —
  a real store an override has left where demo's file goes — is refused
  whatever flags are given.

After `worsaga purge --all --yes`, `worsaga logout` and `worsaga auto-sync
remove`, what is left is `config.json` without a token or a feedback key,
anything you wrote with `--output` outside the downloads directory (what
you wrote inside it went with it), and — only if a store held them —
another account's rows or quarantined rows, which the purge names and which
`--all-accounts` or `--quarantined` removes.

**Check for relocations before you assume you are done.** `worsaga purge`
follows every override below, because it resolves each location exactly as
the commands that write it do. Deleting by hand does not: a store you moved
is a store `rm -rf ~/.local/share/worsaga` will not touch.

| Override | Moves |
|---|---|
| `WORSAGA_CREDS_PATH`, or `--creds-path` | the credentials file, token and all |
| `WORSAGA_CACHE_PATH` | the sync cache |
| `WORSAGA_INDEX_PATH` | the search index |
| `WORSAGA_STATE_DIR` | the notices, sync-state, and backpressure records |
| `WORSAGA_DOWNLOADS_DIR` | downloads and study packs |

Every override that names a store's location must be an **absolute** path
(`WORSAGA_CACHE_PATH`, `WORSAGA_INDEX_PATH`, `WORSAGA_STATE_DIR`,
`WORSAGA_DOWNLOADS_DIR`); a relative value is refused with a warning on
stderr and the default location is used instead. The CLI, the MCP server,
and a scheduled sync run from unrelated working directories, so a relative
value would give each of them a different file — and the cooldown, the
circuit state, and the sync locks are only machine-wide while every
process agrees on one.

`worsaga config` prints the resolved location of each, which is the
reliable way to find out rather than remembering what you set.

One honest caveat: deleting a local file — by hand or with `worsaga purge`
or `worsaga logout` — does not necessarily delete every copy of it. Time
Machine, File History, `restic`/Borg backups, filesystem snapshots (APFS,
Btrfs, ZFS, VSS), and cloud file-sync clients may hold earlier versions of
any of these paths — including the configuration file with your token in
it — and nothing Worsaga does reaches those. If a token has been exposed,
resetting it in Moodle is what actually revokes it; deleting the local copy
is not a substitute.

## For Moodle administrators

If you run a Moodle site and you are looking at Worsaga because you saw its
traffic, this section is for you.

**How to recognise it.** Every request carries a `User-Agent` of the form:

```text
worsaga/<version> (+https://github.com/yaminmushtaqr/worsaga)
```

for example `worsaga/0.9.1 (+https://github.com/yaminmushtaqr/worsaga)`.
Worsaga identifies itself deliberately; it does not imitate a browser or the
mobile app.

**What it does.** It calls a hardcoded allowlist of read-only functions over
your standard REST web-service endpoint (`/webservice/rest/server.php`),
authenticated by a token your own installation issued to the student
through Moodle's normal token interface. Each allowlisted function is
restricted to a fixed set of parameters, and self-scoped parameters are
filled in from the identity the site itself reports, so a request cannot be
widened to another user's data.

It is built to be a quiet client:

- at most **2 requests in flight** per site;
- request starts paced at least 250 ms apart;
- `Retry-After` honoured on `429` and `503`, with exponential backoff and
  jitter when the header is absent. The pacing, the in-flight limit, and
  the retry budget are per Worsaga process; a cooldown the *site* asked
  for is persisted and honoured machine-wide, so a `watch` loop and a
  manual sync back off together rather than each rediscovering the limit;
- a circuit breaker that stops unattended syncing after a sync in which
  the site rejected the credentials, rather than retrying a rejected token
  forever;
- one sync per site at a time, enforced by an interprocess lock;
- an unattended sync asks for the contents of each course at most every two
  hours, however often it runs, unless the user asks for them every time.

**What it never does.** It does not ask for, accept, or transmit a user's
password. It does not call `login/token.php` or any other login endpoint. It
does not scrape HTML or use any interface other than the web-service API. It
calls no write function — submissions, posts, uploads, event creation, and
read-marking are all blocked before a request is made. And it reads only the
authenticated user's own data.

**If your site does not offer web services.** Worsaga reports that plainly to
its user and stops, including stopping any scheduled syncing. It documents no
workaround and supports none.

**Reaching the project.** Issues, questions, and reports are welcome at
<https://github.com/yaminmushtaqr/worsaga/issues>. For anything that should
not be public, see [SECURITY.md](https://github.com/yaminmushtaqr/worsaga/blob/main/SECURITY.md).

## Contributing

Bug reports, reproducible issues, documentation corrections, and security
reports are welcome through GitHub Issues. Worsaga is not accepting unsolicited
feature pull requests at this stage — see [CONTRIBUTING.md](https://github.com/yaminmushtaqr/worsaga/blob/main/CONTRIBUTING.md).

## Licence

Worsaga is open-source software licensed under the GNU Affero General Public
License v3.0. See [LICENSE](https://github.com/yaminmushtaqr/worsaga/blob/main/LICENSE).

The Worsaga name, logo, and related branding are not licensed under the AGPL.
See [TRADEMARKS.md](https://github.com/yaminmushtaqr/worsaga/blob/main/TRADEMARKS.md).

Worsaga is currently a personal, non-commercial open-source developer project.
There is no paid offering, hosted service, support contract, subscription,
advertising, sponsorship, or commercial licence at this time. See
[COMMERCIAL.md](https://github.com/yaminmushtaqr/worsaga/blob/main/COMMERCIAL.md).
