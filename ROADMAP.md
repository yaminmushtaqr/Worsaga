# Worsaga Roadmap

This roadmap tracks public work for Worsaga. Private planning, credentials, and
local scratch files must stay out of the repository.

## Current baseline

Version `0.9.2` — see `CHANGELOG.md` for the security and data-handling
work of 0.9.0, and for the politeness, privacy-default and documentation
hardening of 0.8.2, on top of the feature set below.

Version `0.8.0` established:

- CLI and MCP server entrypoints.
- Read-only Moodle client with a hardcoded allowlist.
- Course discovery, deadlines, calendar events, contents, materials, downloads,
  weekly summaries, search, grades, assignments, forums, updates,
  notifications, inbox, digest, doctor, config, setup, and update commands.
- Structured JSON output.
- Optional YAML output.
- Token-safe authenticated downloads with conservative size, file-count, and
  page limits, structured download errors, and local-timezone display.
- Demo mode: the full CLI and MCP server without Moodle credentials, using
  clearly fake course data and generated fake PDFs, never contacting a real
  Moodle site.
- Per-page structured extraction (`worsaga extract`, `extract_material`)
  that preserves educational content (captions, objectives, references) by
  default.
- Unit tests with mocked Moodle payloads.

## New in 0.6.0: cache, sync, and changes

- Local SQLite cache in the platform-native user data directory.
- `worsaga sync` with metadata-only defaults.
- Change detection for new deadlines, new files, grade updates, and forum
  updates, with explicit per-category baselines.
- Tokens and authenticated URLs stay out of the cache.
- HTTPS-only Moodle URLs (localhost development excepted).

## New in 0.8.0: search, study exports, notifications, and auto-sync

- Local full-text index over course material text (SQLite FTS5), built
  in memory from authenticated fetches — `worsaga index`.
- `worsaga search-text`: offline, ranked full-text search with
  per-page snippets and course filtering.
- Markdown study-pack exports for a course week — `worsaga study-pack`.
- Watch mode for local sync loops — `worsaga watch`.
- Local notification backends where practical (Windows toast, macOS
  `osascript`, Linux `notify-send`), best effort and dependency-free.
- `worsaga auto-sync install`, `status`, and `remove`, with `--dry-run`
  previews of every scheduler change and evidence-based state checks.
- Tokens and authenticated URLs stay out of the index and the exports.

## New in 0.9.0: security and data handling

- `worsaga purge` lists everything Worsaga keeps on the machine and deletes
  only what it is told to; `worsaga logout` removes the stored token.
- Optional storage of the token in the operating system's credential store
  (the `secure` extra), with plain-text storage stated plainly when it is
  not used.
- Local stores kept per account, with retention limits for recorded
  changes, disappeared items and courses no longer enrolled in.
- Keyed feedback digests, private file permissions on Windows from
  creation, the token and terminal control sequences kept out of what
  Worsaga prints, stores and returns to an agent, and less of other
  people's writing kept on the machine.
- An MCP capability rule applied to every tool, and course files that act
  when opened refused to an agent unless the user allows them.
- Text extraction that keeps a document's figures, rows and equations,
  and one reading of a section's name as a teaching week for every command.

## New in 0.9.2: fewer requests, a closer reading of names and tables

- Unattended syncs that ask a Moodle for a course's files at most every two
  hours.
- Section names read beside the others of their course, with whole dates and
  times recognised for what they are.
- Rows of Word and PowerPoint tables that keep which cells are empty.
- The MCP server on both lines of the MCP SDK, 1.x and 2.x.

## Later: optional AI workflows

- Optional local study assistant workflows over cached data.
- Deterministic, non-LLM summaries always remain available.
- External model use is explicit and configurable, never a default.

## Exploring: future LMS support

Moodle is the only supported provider today. Future LMS support is being
explored; no other provider is supported or promised yet.

## Non-goals

- Submitting assignments.
- Posting forum replies.
- Uploading files.
- Marking resources as viewed.
- Fetching raw Moodle `file_url` values directly.
- Storing tokens in cache or logs.
- Any route around an institution's decision not to enable web services.
- Shared, multi-user, remote, or hosted deployment. Worsaga is one person
  on their own machine, reading their own account.
