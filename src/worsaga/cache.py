"""Local SQLite cache for synced Moodle metadata.

The cache lives in the platform-native user data directory
(``platformdirs.user_data_dir("worsaga")/cache.db``) and stores only
normalized metadata snapshots and detected change events. Rows are keyed
by **scope** — the canonical origin *and* the verified Moodle account
that collected them, as one string (see :func:`worsaga.principal.
scope_key`) — so demo-mode data never mixes with real course data, and
two accounts on one Moodle keep two independent sets of rows in one file
without either being able to read or overwrite the other's.

Token hygiene is a hard invariant at this storage boundary: payloads are
sanitized before every write —

- keys whose name contains ``token`` (``token``, ``wstoken``,
  ``access_token``, ...) and the keys ``file_url``/``fileurl``/``sesskey``
  are dropped recursively;
- string values go through :func:`worsaga.redact.redact_text`, the same
  rule the CLI and MCP output boundaries apply — the configured token in
  any of its encoded spellings, and any ``token``-ish query parameter
  whatever its value, with ``=`` written literally, as ``%3D``, or as
  ``%253D``;
- tuples and sets are converted to sanitized lists.

Opening a store also runs the one-time migrations the database has not
had yet, **in this order, and the order is load-bearing**:

1. :meth:`CacheStore._scrub_stored_feedback` removes instructor feedback
   text from grade rows and from recorded grade change events written
   before the sync stopped storing it. A privacy default that only
   applies to data collected *after* the upgrade would leave the text
   sitting in the cache of everybody who already had one, and the change
   history is replayed by ``worsaga changes`` indefinitely.
2. :meth:`CacheStore._namespace_legacy_rows` moves rows keyed by site
   alone into the scope of the account the store records as their owner,
   and quarantines the rest.

The scrub runs first so that it still sees every row where it was
written, under the key it was written with. Reversing the two would
carry unscrubbed text into a new namespace, or — worse — strand it in a
quarantined one that the scrub's own "the next sync overwrites it"
reasoning can never reach, because nothing ever syncs into a quarantined
scope.

Both migrations may fail and defer themselves to a later open, and the
store stays writable in between — a contended write must not stop an
ordinary sync. What that costs is that the keying pass can meet rows a
sync wrote under the new key *after* the legacy rows it is moving, so it
never overwrites what it finds: see :meth:`CacheStore._move_scope`. A
cache a newer Worsaga wrote is the one case where writing is refused
outright, because there the migrations stood down over what the rows
mean and a sync would be making that same guess — see
:meth:`CacheStore.bind_principal`.

On POSIX the cache file is created owner-only (0600) *before* SQLite
opens it, so the database and its rollback journal are private from the
first byte, matching the credential file treatment. Set
``WORSAGA_CACHE_PATH`` to relocate the cache (used by tests).

Reads that make no network request (``get_recent_changes``,
``read_last_sync_at``) have no verified identity to key on, so they
resolve a scope from what the store holds — see :mod:`worsaga.principal`
for that rule and its one honest gap.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

import platformdirs

from worsaga.config import _absolute_override
from worsaga.grademeta import (
    grade_fingerprint,
    legacy_grade_fingerprint,
    scrub_feedback,
)
from worsaga.principal import (
    bind_principal as _bind_principal,
)
from worsaga.principal import (
    canonical_origin,
    is_scoped_key,
    principal_meta_key,
    report_quarantine,
    resolve_read_scope,
    scope_from_meta_key,
    scope_key,
    scopes_for_origin,
)
from worsaga.redact import redact_text
from worsaga.secureio import ensure_private_file

logger = logging.getLogger(__name__)

_APP_NAME = "worsaga"
SCHEMA_VERSION = 1

#: Meta keys recording how far the one-time feedback scrub got, in two
#: phases, because the two halves of it can fail independently: the rows
#: are rewritten inside a transaction, and the free space they used to
#: occupy is reclaimed afterwards by ``VACUUM``, which is not
#: transactional and can fail on its own (a busy database, a full disk).
#: One marker for both would either claim a reclaim that never happened —
#: leaving the words recoverable from the file with nothing left to retry
#: — or redo the whole scrub to retry a rebuild.
FEEDBACK_SCRUB_META_KEY = "grades_feedback_scrubbed"
FEEDBACK_RECLAIM_META_KEY = "grades_feedback_reclaimed"

#: Revision of the scrub. Both markers hold it as an integer: a stored
#: value below this reruns the migration (a corrected revision must reach
#: caches the old one already touched), a value above it means a newer
#: Worsaga has been here and nothing is touched, and anything that is not
#: an integer at all is treated as never-run — the scrub is idempotent,
#: so rerunning it on a corrupt marker costs one pass and no risk.
#:
#: **2** because revision 1 skipped rows it could not decode or re-encode
#: while still recording itself as finished. For a row belonging to a
#: course the user has left, "the next sync overwrites it" is never true:
#: nothing syncs it again, so its feedback stayed live forever. Revision 2
#: deletes such a row instead. An unreadable row is inert — no query can
#: return it, no diff can use it — so deleting it costs nothing the
#: application had, and it is the only way to make the text actually go.
FEEDBACK_SCRUB_VERSION = 2

#: Marker for the per-account keying migration, and its revision. Kept
#: apart from the scrub's markers because the two answer different
#: questions and a store can legitimately have had one and not the other.
SCOPE_MIGRATION_META_KEY = "store_scope_namespaced"
SCOPE_MIGRATION_VERSION = 1

#: Tables whose ``site`` column holds a scope key, in the order the
#: migration and the purge walk them.
_SCOPED_TABLES = ("items", "changes", "category_syncs", "sync_runs")

#: What to tell a user whose rows were quarantined. Naming the command is
#: the whole message: a pre-0.8.2 store has no account stamp anywhere, so
#: every row in it is quarantined at once and the person sees an empty
#: change history with no idea what to do about it.
_CACHE_REBUILD = "worsaga sync"

#: Returned by :meth:`CacheStore._decode_row` for a column that will not
#: parse at all — distinct from ``None``, which is what a stored JSON
#: ``null`` legitimately decodes to. The difference decides whether a row
#: is deleted, so it cannot be carried by a value JSON can produce.
_UNREADABLE = object()

#: What to tell a user whose cache row stamp disagrees with the scope
#: holding it — a hand-edited or restored file, since nothing Worsaga
#: writes can produce it.
_CACHE_REMEDY = (
    "Delete that file and run 'worsaga sync' again to rebuild it for this "
    "account, or set WORSAGA_CACHE_PATH to a separate path per account."
)

#: Why a cache a newer Worsaga wrote takes no rows from this build, and
#: what to do about it. Formatted with the file's path.
_NEWER_SCHEMA_REFUSAL = (
    "the sync cache at {path} was written by a newer Worsaga than this one, "
    "and this build will not write rows into a format it has just admitted "
    "it cannot be sure it understands. Run the newer Worsaga, or set "
    "WORSAGA_CACHE_PATH to a separate path for this one."
)

# Keys that must never be persisted, at any nesting depth. Any key whose
# lowercased name *contains* "token" is dropped as well.
_BANNED_KEYS = {"file_url", "fileurl", "sesskey"}

# The column is still called ``site`` because renaming it would mean
# rebuilding four tables in every existing cache to gain nothing but a
# better word. It holds a **scope key** (origin + principal), and every
# query filters on it, which is what keeps two accounts apart.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
    site TEXT NOT NULL,
    category TEXT NOT NULL,
    item_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    payload TEXT NOT NULL,
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (site, category, item_key)
);
CREATE TABLE IF NOT EXISTS changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site TEXT NOT NULL,
    category TEXT NOT NULL,
    item_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    detected_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_changes_site_time
    ON changes (site, detected_at);
CREATE TABLE IF NOT EXISTS category_syncs (
    site TEXT NOT NULL,
    category TEXT NOT NULL,
    last_synced_at INTEGER NOT NULL,
    scope TEXT,
    PRIMARY KEY (site, category)
);
CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    finished_at INTEGER NOT NULL,
    summary TEXT NOT NULL
);
"""


def default_cache_path() -> Path:
    """Return the cache database path (``WORSAGA_CACHE_PATH`` overrides).

    The override must be an absolute path. The cache is guarded by
    interprocess sync locks named after this file, and a relative value
    would give a ``watch`` loop and a scheduled sync different files to
    lock — so a relative one is refused and reported; see
    :func:`worsaga.config._absolute_override`.
    """
    override = _absolute_override(
        "WORSAGA_CACHE_PATH", os.environ.get("WORSAGA_CACHE_PATH", ""),
    )
    if override is not None:
        return override
    # resolve() for the same reason the downloads and state defaults do
    # it: the sync locks are named after this path, and every process on
    # the machine must derive the same name.
    return (Path(platformdirs.user_data_dir(_APP_NAME)) / "cache.db").resolve()


def _is_banned_key(key: Any) -> bool:
    lowered = str(key).lower()
    return lowered in _BANNED_KEYS or "token" in lowered


def sanitize_payload(value: Any) -> Any:
    """Return *value* safe to persist: no token keys, no token values.

    Token-bearing keys are removed at every depth, and tuples and sets
    become sanitized lists so nothing bypasses the walk. String values go
    through :func:`worsaga.redact.redact_text`, the same definition of
    "what a secret looks like" that the CLI and MCP output boundaries use.

    Sharing it matters: this used to carry its own pattern, which matched
    only a literal ``token=value``. A percent-encoded ``token%3D...`` (a
    Moodle link nested inside another link's query) and the configured
    token appearing on its own both slipped past it and were written to
    disk — while the output boundary caught both. Storage and output now
    cannot disagree about what a secret is.

    Keys are dropped rather than rewritten, so ``redact_keys`` stays off:
    rewriting a key named after a token would put it back in the payload.
    """
    if isinstance(value, dict):
        return {
            key: sanitize_payload(item)
            for key, item in value.items()
            if not _is_banned_key(key)
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [sanitize_payload(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def read_last_sync_at(
    site: str,
    path: str | Path | None = None,
    *,
    principal: int | None = None,
) -> int | None:
    """Read the most recent sync finish time for *site*, read-only.

    Unlike opening a :class:`CacheStore` (which creates the directory,
    the database file, the schema, and runs the migrations as a side
    effect), this opens the existing database with SQLite's ``mode=ro``
    and returns ``None`` when the cache does not exist yet — status-style
    callers must never create state, and this one must not migrate
    either.

    Being read-only is what makes the fallback below necessary. A cache
    an older Worsaga wrote still has its rows under the bare site key and
    will not be namespaced until something opens it for writing. Those
    rows are *pending*, not quarantined — quarantine is a verdict the
    migration reaches, and it has not run yet — so while the marker is
    absent the bare key is read directly. Once the migration has run,
    only scopes are consulted and anything it left behind stays invisible
    here too.
    """
    cache_path = Path(path) if path else default_cache_path()
    if not cache_path.is_file():
        return None
    # as_uri() percent-encodes '#', '%', spaces, etc. and renders UNC
    # paths correctly — exactly the encoding SQLite's URI parser
    # decodes. Hand-built URIs truncated at '#' and silently created a
    # new database, breaking the read-only contract.
    try:
        uri = cache_path.resolve().as_uri() + "?mode=ro"
    except ValueError:
        return None
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return None
    try:
        keys = [
            str(row[0]) for row in
            conn.execute("SELECT DISTINCT site FROM sync_runs").fetchall()
        ]
        scope = resolve_read_scope(keys, site, principal)
        if scope is None and _migration_is_pending(conn):
            scope = site if site in keys else None
        if scope is None:
            return None
        row = conn.execute(
            "SELECT MAX(finished_at) FROM sync_runs WHERE site = ?", (scope,)
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return int(row[0]) if row and row[0] is not None else None


def _migration_is_pending(conn: sqlite3.Connection) -> bool:
    """Whether this database has not yet had the per-account keying pass."""
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (SCOPE_MIGRATION_META_KEY,),
        ).fetchone()
    except sqlite3.Error:
        return False
    if row is None:
        return True
    try:
        return int(str(row[0]).strip()) < SCOPE_MIGRATION_VERSION
    except (TypeError, ValueError):
        return True


class CacheStore:
    """SQLite-backed store for metadata snapshots and change events.

    Connections run in autocommit mode; callers group writes with
    :meth:`begin_immediate` + :meth:`commit`. ``BEGIN IMMEDIATE``
    serializes concurrent sync transactions so two processes can never
    diff against the same stale state and record duplicate events.

    **Every method takes a scope key, not a site.** Build one with
    :func:`worsaga.principal.scope_key` from a *verified* principal; the
    store treats it as opaque and simply filters on it, which is what
    keeps two accounts on one Moodle from seeing each other's rows. A
    caller that passes a bare site writes into the quarantined legacy
    namespace, where nothing will ever read it back — so the orchestration
    layer (``run_sync``) owns the rule that no row is written without a
    verified identity, and :meth:`bind_principal` is where that rule is
    checked.
    """

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else default_cache_path()
        # Cached metadata is course data — owner-only, like credentials.
        # Created before SQLite opens it so the database *and* the
        # rollback journal SQLite derives from its mode are private from
        # the start; a chmod afterwards would have missed the journal and
        # left a readable window. (POSIX modes only; on Windows the file
        # inherits the profile directory's ACLs.)
        ensure_private_file(self.path)
        self._conn = sqlite3.connect(self.path, isolation_level=None)
        self._conn.execute("PRAGMA busy_timeout = 10000")
        # Zero freed content at delete and update time on every SQLite
        # build. Debian and Ubuntu compile theirs with this already on;
        # the builds bundled on Windows and macOS usually leave it off,
        # and what the scrub below frees must not linger in page free
        # space only on some platforms. Not retroactive: pages an older
        # Worsaga freed still need the scrub's file rebuild.
        self._conn.execute("PRAGMA secure_delete = ON")
        self._conn.executescript(_SCHEMA)
        self._conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
            ("schema_version", str(SCHEMA_VERSION)),
        )
        #: Why this store will not accept rows, or None when it will.
        #: Reads are unaffected — see :meth:`bind_principal`.
        self.refuses_writes: str | None = None
        if self._schema_is_newer():
            # A build that knows more has written this file. Reading its
            # rows is one thing; rewriting them to a shape this code
            # invented is another, and neither migration below is worth
            # the risk of mangling a format it cannot read. Nor is an
            # ordinary sync: see :meth:`bind_principal`.
            self.refuses_writes = _NEWER_SCHEMA_REFUSAL.format(path=self.path)
            logger.debug(
                "left %s alone: it was written by a newer Worsaga", self.path,
            )
        elif self._scrub_stored_feedback():
            # Strictly second, and gated on the first, which is the point.
            # The scrub finds rows by category and payload shape, wherever
            # they are keyed, so it would still "work" after the move —
            # but a row it could not attribute would already be sitting in
            # a quarantined namespace, and a quarantined namespace is one
            # nothing ever syncs into again. The scrub's own justification
            # for leaving anything behind rests on a later sync arriving;
            # running it first, and only moving rows it has finished with,
            # is what keeps that true.
            self._namespace_legacy_rows()
        else:
            logger.debug(
                "deferred the keying migration for %s until the stored-"
                "feedback scrub lands", self.path,
            )

    def __enter__(self) -> CacheStore:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK")
        self._conn.close()

    # ── Transactions ──────────────────────────────────────────────

    def begin_immediate(self) -> None:
        """Open a write transaction now, blocking other writers."""
        self._conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("COMMIT")

    # ── One-time migrations ───────────────────────────────────────

    def _meta_version(self, key: str) -> int | None:
        """Return *key* as an integer, or None if absent or not one.

        "Not an integer" and "not there" are answered the same way on
        purpose: a marker nobody can read says nothing about what has
        been done to the database, and the migration it guards is safe to
        repeat.
        """
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,),
        ).fetchone()
        if row is None:
            return None
        try:
            return int(str(row[0]).strip())
        except (TypeError, ValueError):
            return None

    def _set_meta(self, key: str, value: Any) -> None:
        self._conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )

    def _schema_is_newer(self) -> bool:
        """Whether this database was written by a newer schema than we know.

        A forward-compatibility guard, not a special case for any one
        format. Everything the migrations do is a *rewrite* — scrubbing a
        payload re-encodes it, deleting an unreadable one destroys it, and
        the keying pass moves rows between keys — and all three assume the
        rows mean what this build thinks they mean. Against a store a
        later Worsaga wrote, that assumption is exactly what is missing,
        so nothing is touched at all. The same reasoning the scrub already
        applies to its own marker, applied to the whole file — and to the
        sync's own writes, which make the same assumption and are refused
        here too (:meth:`bind_principal`).

        An unreadable or absent value is *not* newer: it means an old or
        hand-edited store, and blocking migrations on it forever would
        strand the privacy work they exist to do.
        """
        try:
            version = self._meta_version("schema_version")
        except sqlite3.Error:  # pragma: no cover - unreadable meta
            return False
        return version is not None and version > SCHEMA_VERSION

    def _scrub_stored_feedback(self) -> bool:
        """Remove instructor feedback text left in rows written earlier.

        Returns whether the rows in this store are known to be scrubbed to
        at least :data:`FEEDBACK_SCRUB_VERSION` — which is what the keying
        migration is gated on, so a scrub that could not run does not let
        unscrubbed rows be moved into an adopted namespace behind it. A
        failed *rebuild* (phase two) still counts as scrubbed: the rows
        were rewritten, only the file was not reclaimed, and that is
        retried on its own.

        The sync stopped persisting feedback text, but that only governs
        what is written from then on. Two places keep the old text
        indefinitely without this:

        - a cached grade row for an item that never appears in another
          snapshot (a finished module, a course the user is no longer
          enrolled on) is never rewritten, so it keeps its text forever;
        - every recorded ``grade_updated`` event holds a before/after
          diff view that carried the feedback *field* when it was
          recorded, and ``worsaga changes`` replays that history to a
          person or an agent for as long as the cache exists.

        So both tables are scrubbed once, here, when a database that has
        not had it is opened. Grade rows are also re-fingerprinted to the
        current shape from the scrubbed payload, which is what makes the
        next sync a straight comparison: a feedback-only edit made across
        the upgrade is detected on the first sync afterwards rather than
        adopted as an unreadable older shape.

        **Two phases, two markers.** Rewriting the rows and reclaiming the
        space they used are separate promises that fail separately, so
        each records itself (see :data:`FEEDBACK_SCRUB_META_KEY`). Phase
        one is the row rewrite, and its marker is written *inside* the
        same transaction, so it can never claim a scrub that did not land.
        Phase two is ``VACUUM``, and its marker is written only after that
        succeeded — a rebuild that failed is retried on a later open,
        on its own, rather than being remembered as done. That matters
        because ``VACUUM`` here is not housekeeping: SQLite leaves the
        *old*, longer record in the free space of its page, so until the
        file is rebuilt the instructor's words are still in it, findable
        by anything that reads it as bytes.

        Nothing here may stop a cache from opening. Any failure — a busy
        database, an unreadable row, a full disk — rolls back, is logged
        at debug level, and leaves the markers saying what is genuinely
        still outstanding.

        It deliberately runs before :meth:`bind_principal`, so a cache
        that belongs to another account is scrubbed too. The migration
        only ever *deletes* somebody's text; it reads nothing out, writes
        nothing new, and doing it for a person whose account does not
        match this run is exactly what that person would want done with
        their gradebook comments.
        """
        try:
            scrubbed = self._meta_version(FEEDBACK_SCRUB_META_KEY)
            reclaimed = self._meta_version(FEEDBACK_RECLAIM_META_KEY)
        except sqlite3.Error as exc:  # pragma: no cover - unreadable meta
            logger.debug("could not read the cache migration markers: %s", exc)
            return False
        if scrubbed is not None and scrubbed > FEEDBACK_SCRUB_VERSION:
            # Written by a newer Worsaga. It knows things this build does
            # not; leave its work alone — and it has certainly scrubbed at
            # least as thoroughly as this build would.
            return True
        if scrubbed == FEEDBACK_SCRUB_VERSION:
            if reclaimed is None or reclaimed < FEEDBACK_SCRUB_VERSION:
                self._reclaim_scrubbed_space()
            return True
        return self._run_feedback_scrub()

    def _run_feedback_scrub(self) -> bool:
        """Phase one: rewrite the rows, in one transaction with its marker.

        The markers are read **again** here, inside the write lock. The
        check that sent us here was unlocked, and between the two another
        process may have scrubbed this cache and had its rebuild fail — in
        which case this transaction finds nothing left carrying feedback
        and must not read that as "a clean cache, nothing to reclaim".
        Doing so would record a reclaim nobody performed and leave the old
        records in free space with nothing left to retry them. Only a
        transaction that itself finds no phase-one marker *and* no
        feedback-bearing row may claim that.
        """
        items = events = dropped = 0
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            scrubbed = self._meta_version(FEEDBACK_SCRUB_META_KEY)
            reclaimed = self._meta_version(FEEDBACK_RECLAIM_META_KEY)
            if scrubbed is not None and scrubbed > FEEDBACK_SCRUB_VERSION:
                # A newer Worsaga got here while we were looking.
                self._conn.execute("COMMIT")
                return True
            first = scrubbed is None
            if scrubbed != FEEDBACK_SCRUB_VERSION:
                items, item_drops = self._scrub_feedback_from_items()
                events, event_drops = self._scrub_feedback_from_changes()
                dropped = item_drops + event_drops
                self._set_meta(FEEDBACK_SCRUB_META_KEY, FEEDBACK_SCRUB_VERSION)
                # Deletions count as work here as much as rewrites do:
                # both free pages, and free pages are exactly what phase
                # two exists to overwrite.
                if first and not (items or events or dropped):
                    # This transaction found an unscrubbed cache with
                    # nothing to scrub, so there is no free space holding
                    # anything: phase two is finished before it starts, and
                    # recording that keeps a clean cache from rebuilding
                    # itself on every open forever.
                    self._set_meta(
                        FEEDBACK_RECLAIM_META_KEY, FEEDBACK_SCRUB_VERSION,
                    )
                    self._conn.execute("COMMIT")
                    return True
            self._conn.execute("COMMIT")
        except Exception as exc:
            # Broad on purpose. A pathological row can raise things SQLite
            # never would (``RecursionError`` out of ``json``), and a
            # migration that let one of those escape would abort the
            # constructor with a transaction still open.
            logger.debug("deferred the stored-feedback scrub: %s", exc)
            self._rollback_quietly()
            return False
        if items or events or dropped:
            logger.debug(
                "removed stored feedback text from %d grade rows and %d "
                "change events in %s, and deleted %d unreadable row(s)",
                items, events, self.path, dropped,
            )
        if reclaimed is None or reclaimed < FEEDBACK_SCRUB_VERSION:
            self._reclaim_scrubbed_space()
        return True

    def _reclaim_scrubbed_space(self) -> None:
        """Phase two: rebuild the file, then record that it was rebuilt.

        Retried on a later open if it fails, which is why its marker is
        separate. If the rebuild succeeds and the marker write does not,
        the next open rebuilds an already-clean file: wasted work once,
        never a false claim.
        """
        try:
            self._conn.execute("VACUUM")
            self._set_meta(FEEDBACK_RECLAIM_META_KEY, FEEDBACK_SCRUB_VERSION)
        except Exception as exc:
            logger.debug(
                "could not rebuild %s after scrubbing; will retry on the "
                "next open: %s", self.path, exc,
            )

    def _rollback_quietly(self) -> None:
        try:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
        except sqlite3.Error:  # pragma: no cover - nothing left to do
            pass

    def _decode_row(self, stored: Any) -> Any:
        """Return one stored JSON column, or :data:`_UNREADABLE`.

        ``RecursionError`` is caught alongside the parse errors because
        deeply nested JSON raises it rather than a ``ValueError``, and one
        pathological row must cost that row, not the migration.

        The sentinel rather than ``None`` because the difference decides
        whether a row is destroyed, and ``None`` is a value JSON can
        legitimately produce: a column holding ``null`` parses perfectly
        and must not be mistaken for one that does not parse at all.
        """
        try:
            return json.loads(stored)
        except (TypeError, ValueError, RecursionError) as exc:
            logger.debug(
                "deleting an unreadable row during migration: %s", exc,
            )
            return _UNREADABLE

    def _encode_row(self, value: Any) -> str | None:
        """Return the JSON to store, or None when it will not encode."""
        try:
            return json.dumps(value, sort_keys=True, default=str)
        except (TypeError, ValueError, RecursionError) as exc:
            logger.debug(
                "deleting a row that would not re-encode: %s", exc,
            )
            return None

    def _scrub_feedback_from_items(self) -> tuple[int, int]:
        """Scrub cached grade payloads; returns ``(rewritten, deleted)``.

        Only the ``grades`` category, only rows that actually carry a
        ``feedback`` key, and only the payload and the fingerprint: the
        timestamps are left alone because nothing about the item changed
        in Moodle.

        **A row that cannot be read or rewritten is deleted.** Revision 1
        skipped it, on the reasoning that an unreadable row is already
        inert and the next sync overwrites it. The first half is true; the
        second is not, and it is not true precisely where it matters. A
        grade row for a course the user has left is never fetched again,
        so no later sync ever comes to overwrite it, and its bytes — an
        instructor's words, in a payload that merely fails to *parse* —
        sit in the file indefinitely. Deleting it takes nothing away from
        the application: no query can return a row it cannot decode, and
        no diff can compare one. A scrubbed payload that will not
        re-encode is the same case for the same reason: the words are in
        there and cannot be written back out without them.

        **A payload that decodes cleanly is never deleted, whatever shape
        it is.** "Unreadable" has to mean unreadable, not unfamiliar. A
        list, a string, a number, a JSON ``null`` — none of them can carry
        a ``feedback`` key, so there is nothing here to remove and no
        privacy argument for removing it, and a shape this build does not
        recognise is as likely to be a later Worsaga's as it is to be
        corruption. Destroying somebody's rows to tidy up a format
        disagreement is not a trade this migration gets to make.

        The fingerprint is rewritten to the current shape only when the
        stored payload can be *proved* to be the one its fingerprint was
        computed from. An older Worsaga fingerprinted the record it
        fetched and then stored a sanitized copy, so where the sanitizer
        edited the feedback the cached words are not the words Moodle
        sent, and a hash of them can never equal the hash the next sync
        computes from the live text — re-fingerprinting such a row would
        announce a feedback change nobody made. Recomputing the legacy
        fingerprint over the stored payload
        (:func:`worsaga.grademeta.legacy_grade_fingerprint`) settles it
        exactly: equal means faithful, and anything else keeps its stored
        fingerprint and takes the sync's existing migration path instead —
        adopted quietly, still judged on the fields that did not move.
        Guessing from the text itself was the alternative, and it
        mistook honest feedback containing ``***`` for an edited row.
        """
        rows = self._conn.execute(
            "SELECT site, item_key, fingerprint, payload FROM items"
            " WHERE category = 'grades'"
        ).fetchall()
        rewritten = deleted = 0
        for site, item_key, fingerprint, stored in rows:
            payload = self._decode_row(stored)
            if payload is _UNREADABLE:
                self._delete_item(site, item_key)
                deleted += 1
                continue
            if not isinstance(payload, dict) or "feedback" not in payload:
                # Readable, and carrying no feedback field — whether that
                # is an ordinary grade row that never had one or a shape
                # this build has never seen. Either way, nothing to do.
                continue
            faithful = fingerprint == legacy_grade_fingerprint(payload)
            scrubbed = scrub_feedback(payload)
            text = self._encode_row(scrubbed)
            if text is None:
                # The words are in there and cannot be written back out
                # without them. Removing the row is the only way to
                # remove the text.
                self._delete_item(site, item_key)
                deleted += 1
                continue
            self._conn.execute(
                "UPDATE items SET payload = ?, fingerprint = ?"
                " WHERE site = ? AND category = 'grades' AND item_key = ?",
                (
                    text,
                    grade_fingerprint(scrubbed) if faithful else fingerprint,
                    site,
                    item_key,
                ),
            )
            rewritten += 1
        return rewritten, deleted

    def _delete_item(self, site: str, item_key: str) -> None:
        self._conn.execute(
            "DELETE FROM items"
            " WHERE site = ? AND category = 'grades' AND item_key = ?",
            (site, item_key),
        )

    def _scrub_feedback_from_changes(self) -> tuple[int, int]:
        """Scrub recorded grade events; returns ``(rewritten, deleted)``.

        The feedback field lives inside the ``before``/``after`` diff
        views, and is replaced there by the same presence flag and hash a
        current event carries — so a replayed old event has the shape an
        agent reads today, minus the words.

        A detail that will not decode, or that will not re-encode once
        scrubbed, is deleted for the reason
        :meth:`_scrub_feedback_from_items` gives: the replay cannot show
        it, so nothing is lost but the words. One that decodes to
        something other than an event is left alone, for the reason that
        method gives too — it holds no feedback field, so there is nothing
        to remove and no case for removing it. Rows outside the grade
        categories are not examined at all: they never carried feedback,
        and deleting an unreadable one would be a change this migration
        has no business making.
        """
        rows = self._conn.execute(
            "SELECT id, detail FROM changes"
            " WHERE category = 'grades' OR kind = 'grade_updated'"
        ).fetchall()
        rewritten = deleted = 0
        for row_id, stored in rows:
            detail = self._decode_row(stored)
            if detail is _UNREADABLE:
                self._conn.execute(
                    "DELETE FROM changes WHERE id = ?", (row_id,),
                )
                deleted += 1
                continue
            if not isinstance(detail, dict):
                continue
            scrubbed = dict(detail)
            touched = False
            for side in ("before", "after"):
                view = scrubbed.get(side)
                if isinstance(view, dict) and "feedback" in view:
                    scrubbed[side] = scrub_feedback(view)
                    touched = True
            if not touched:
                continue
            text = self._encode_row(scrubbed)
            if text is None:
                self._conn.execute(
                    "DELETE FROM changes WHERE id = ?", (row_id,),
                )
                deleted += 1
                continue
            self._conn.execute(
                "UPDATE changes SET detail = ? WHERE id = ?", (text, row_id),
            )
            rewritten += 1
        return rewritten, deleted

    def _namespace_legacy_rows(self) -> None:
        """Move site-keyed rows into their account's scope, once.

        Runs after the feedback scrub (see the module docstring for why
        that order is not negotiable) and does one thing: for every bare
        site key still in the tables, ask the store who it recorded as
        that site's account, and rewrite the key to that account's scope.

        The stamp is the whole of the evidence, and it is good evidence:
        it was written by the account-binding guard from a *verified*
        principal, at the moment those rows were being written, and the
        guard refused every write that disagreed with it. So a store with
        a stamp is a store whose rows provably belong to one account —
        which is the ordinary single-account upgrade, and it is what makes
        that upgrade seamless: nothing is lost, nothing is re-synced,
        nothing is reported.

        Rows with no stamp cannot be attributed to anybody. They are left
        exactly where they are, under a key no query builds any more, and
        are therefore invisible to every account from here on. The
        alternative — handing them to whoever logs in next — is the
        specific mistake this whole change exists to stop: the second
        account would diff against the first account's baseline and read
        the first account's history as its own.

        Like the scrub, nothing here may stop a cache from opening. A
        failure rolls back, is logged at debug level, and leaves the
        marker unset so the next open tries again.
        """
        try:
            done = self._meta_version(SCOPE_MIGRATION_META_KEY)
        except sqlite3.Error as exc:  # pragma: no cover - unreadable meta
            logger.debug("could not read the cache keying marker: %s", exc)
            return
        if done is not None and done >= SCOPE_MIGRATION_VERSION:
            return
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            # Re-read under the write lock: another process may have run
            # the whole migration between the check above and this line.
            done = self._meta_version(SCOPE_MIGRATION_META_KEY)
            if done is not None and done >= SCOPE_MIGRATION_VERSION:
                self._conn.execute("COMMIT")
                return
            adopted, quarantined, dropped = self._namespace_rows_locked()
            self._set_meta(SCOPE_MIGRATION_META_KEY, SCOPE_MIGRATION_VERSION)
            self._conn.execute("COMMIT")
        except Exception as exc:
            logger.debug("deferred the cache keying migration: %s", exc)
            self._rollback_quietly()
            return
        if adopted:
            logger.debug(
                "keyed %d site(s) of cached rows to their account in %s, "
                "dropping %d legacy row(s) the account already held",
                adopted, self.path, dropped,
            )
        report_quarantine(
            groups=quarantined,
            store_label="sync cache",
            store_path=str(self.path),
            rebuild=_CACHE_REBUILD,
        )

    def _namespace_rows_locked(self) -> tuple[int, int, int]:
        """Rewrite every attributable legacy key. Returns the three counts.

        ``(adopted, quarantined, dropped)`` — sites re-keyed, sites nobody
        could be found for, and legacy rows discarded because the account
        already held that key.
        """
        adopted = quarantined = dropped = 0
        for legacy in sorted(self.known_scopes()):
            if is_scoped_key(legacy):
                continue
            principal = self.get_principal(legacy)
            if principal is None:
                quarantined += 1
                continue
            dropped += self._move_scope(
                legacy, scope_key(legacy, principal), principal,
            )
            adopted += 1
        return adopted, quarantined, dropped

    def _move_scope(self, legacy: str, scope: str, principal: int) -> int:
        """Rewrite one legacy key to *scope*, stamp included.

        Returns how many legacy rows were discarded on the way, because
        the scope already held a row under that primary key.

        A collision is possible at all because two spellings of one origin
        (``https://example.edu`` and ``https://example.edu/``, say)
        canonicalise together, so the second one migrated meets the first
        on ``(site, category, item_key)``. One of the two has to go, and
        none of these tables owns child rows, which is what makes
        discarding one safe here and not in the search index.

        **Which one goes is the whole of this method.** ``UPDATE OR
        REPLACE`` kept the row arriving from the legacy key, on the
        reasoning that a duplicate is the same account's data either way
        so either may win. That reasoning holds for the collision it was
        written for and fails completely for the other way one arises:
        this migration may *defer* itself (a contended write retries on a
        later open) while the store stays writable, so a sync in between
        writes fresh rows under the scope with the legacy rows still
        sitting beside them. Replacing then put the pre-migration value
        back over the value the user had just synced — a silent loss of
        the newer data, in the one table where "either may win" was never
        true.

        So the row already under the scope wins, always: ``UPDATE OR
        IGNORE`` moves what fits, and the sweep behind it deletes what did
        not. First-writer-wins costs the spelling collision nothing (both
        rows were defensible), and it is the difference between keeping
        and losing the user's current data in the deferred case.
        """
        dropped = 0
        for table in _SCOPED_TABLES:
            self._conn.execute(
                f"UPDATE OR IGNORE {table} SET site = ? WHERE site = ?",
                (scope, legacy),
            )
            # Whatever the update skipped is a duplicate of a row the
            # scope already has. It cannot be left under the legacy key:
            # the marker written straight after says this migration
            # finished, so nothing would ever come back for it, and
            # ``quarantined_scopes`` would report a key that names a
            # perfectly good account as unattributable.
            cursor = self._conn.execute(
                f"DELETE FROM {table} WHERE site = ?", (legacy,),
            )
            dropped += max(0, cursor.rowcount)
        self._conn.execute(
            "DELETE FROM meta WHERE key = ?", (principal_meta_key(legacy),),
        )
        self._set_meta(principal_meta_key(scope), principal)
        return dropped

    # ── Scopes ────────────────────────────────────────────────────

    def known_scopes(self) -> set[str]:
        """Return every key this cache holds rows under **or has stamped**.

        The stamps are not decoration here, they are half the answer. An
        account that authenticated and then wrote nothing — a sync whose
        every category failed, and every unattended run while a site is
        down — leaves a stamp and no rows. Counted only by its rows it
        would not exist, and a cache holding two accounts would look to
        :meth:`read_scope` like a cache holding one: unambiguous, resolve,
        and hand the *other* account's history to whoever asked. That is
        the cross-account read this whole keying exists to stop, arriving
        through the resolver instead of around it.
        """
        rows = self._conn.execute(
            " UNION ".join(
                f"SELECT site FROM {table}" for table in _SCOPED_TABLES
            )
        ).fetchall()
        scopes = {str(row[0]) for row in rows}
        # Filtered in Python rather than with LIKE: the prefix contains an
        # underscore, which LIKE reads as a wildcard, and meta is small.
        for (key,) in self._conn.execute("SELECT key FROM meta").fetchall():
            stamped = scope_from_meta_key(str(key))
            if stamped:
                scopes.add(stamped)
        return scopes

    def scopes_for(self, site: str) -> list[str]:
        """Return the accounts' scopes this cache holds for *site*."""
        return scopes_for_origin(self.known_scopes(), site)

    def read_scope(self, site: str, principal: int | None = None) -> str | None:
        """Return the scope an offline read of *site* should look in.

        See :func:`worsaga.principal.resolve_read_scope` for the rule.
        """
        return resolve_read_scope(self.known_scopes(), site, principal)

    def quarantined_scopes(self, site: str | None = None) -> list[str]:
        """Return the legacy keys the migration could not attribute.

        Restricted to *site* when given. These are readable by nothing and
        removable by :meth:`purge_scope`; they are listed rather than
        silently dropped because deleting somebody's data to tidy up a
        migration is not a decision a migration gets to make.
        """
        origin = None if site is None else canonical_origin(site)
        return sorted(
            key for key in self.known_scopes()
            if not is_scoped_key(key)
            and (origin is None or canonical_origin(key) == origin)
        )

    def purge_scope(self, scope: str) -> int:
        """Delete every row and the stamp under *scope*; returns the count.

        This is the "log out of this account" operation, and it is exactly
        as narrow as that: rows under any other scope — another account on
        the same Moodle, the same account on another one — are untouched,
        because they are keyed differently and this deletes by key.
        """
        removed = 0
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for table in _SCOPED_TABLES:
                cursor = self._conn.execute(
                    f"DELETE FROM {table} WHERE site = ?", (scope,),
                )
                removed += max(0, cursor.rowcount)
            self._conn.execute(
                "DELETE FROM meta WHERE key = ?", (principal_meta_key(scope),),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            self._rollback_quietly()
            raise
        return removed

    # ── Account binding ───────────────────────────────────────────

    def get_principal(self, scope: str) -> int | None:
        """Return the Moodle user id this cache's *scope* rows belong to."""
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?", (principal_meta_key(scope),),
        ).fetchone()
        if row is None:
            return None
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return None

    def holds_site_data(self, scope: str) -> bool:
        """Return True if any earlier sync recorded something under *scope*."""
        row = self._conn.execute(
            "SELECT 1 FROM category_syncs WHERE site = ?"
            " UNION ALL SELECT 1 FROM items WHERE site = ? LIMIT 1",
            (scope, scope),
        ).fetchone()
        return row is not None

    def bind_principal(self, scope: str, principal: int | None) -> bool:
        """Stamp *scope* with the authenticated account. May this run write?

        Called by the sync write path before it writes anything. Returns
        ``False`` — write nothing — when this run verified no identity at
        all, and that is now unconditional: there is no unattributed
        namespace to put such rows in, so an empty cache is no more
        writable than a full one. (Before per-account keying an unstamped
        cache was adopted by whoever turned up; that adoption is what the
        migration now does deliberately, from recorded evidence, instead
        of implicitly, from whoever ran next.)

        It also returns ``False`` for a cache a newer Worsaga wrote, which
        is where the second half of :meth:`_schema_is_newer` lands. That
        guard already stands both migrations down against such a file
        because every rewrite they do assumes the rows mean what this
        build thinks they mean — and :meth:`upsert_item` makes exactly the
        same assumption about exactly the same columns, on rows the newer
        build will read back. Declining to migrate a format and then
        writing into it was two answers to one question. Reads are left
        alone, because reading is the half that was never in doubt.

        A stamp that disagrees with the scope holding it raises
        :class:`~worsaga.principal.PrincipalMismatchError`. Nothing
        Worsaga writes can produce that — the scope is built from the same
        principal that gets stamped — so it means the file was edited or
        restored, and refusing is the only safe reading.
        """
        if principal is None or self.refuses_writes is not None:
            return False
        stamp = _bind_principal(
            stored=self.get_principal(scope),
            principal=principal,
            site=scope,
            store_label="sync cache",
            store_path=str(self.path),
            remedy=_CACHE_REMEDY,
        )
        if stamp is not None:
            self._conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (principal_meta_key(scope), str(stamp)),
            )
        return True

    # ── Items ─────────────────────────────────────────────────────

    def get_items(self, scope: str, category: str) -> dict[str, dict[str, Any]]:
        """Return cached items as ``{item_key: {fingerprint, payload}}``."""
        rows = self._conn.execute(
            "SELECT item_key, fingerprint, payload FROM items "
            "WHERE site = ? AND category = ?",
            (scope, category),
        ).fetchall()
        return {
            key: {"fingerprint": fingerprint, "payload": json.loads(payload)}
            for key, fingerprint, payload in rows
        }

    def upsert_item(
        self,
        scope: str,
        category: str,
        item_key: str,
        fingerprint: str,
        payload: dict[str, Any],
        *,
        now: int | None = None,
    ) -> None:
        """Insert or refresh one cached item (payload is sanitized here)."""
        now = int(time.time()) if now is None else int(now)
        text = json.dumps(sanitize_payload(payload), sort_keys=True, default=str)
        self._conn.execute(
            "INSERT INTO items (site, category, item_key, fingerprint, payload,"
            " first_seen_at, last_seen_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (site, category, item_key) DO UPDATE SET"
            " last_seen_at = excluded.last_seen_at,"
            " updated_at = CASE WHEN items.fingerprint = excluded.fingerprint"
            "   THEN items.updated_at ELSE excluded.updated_at END,"
            " fingerprint = excluded.fingerprint,"
            " payload = excluded.payload",
            (scope, category, item_key, fingerprint, text, now, now, now),
        )

    # ── Category sync state (baselines) ───────────────────────────

    def get_category_state(
        self, scope: str, category: str,
    ) -> dict[str, Any] | None:
        """Return sync state for a category, or None if never synced.

        The row's existence — not the presence of items — is what marks
        a category as baselined, so a legitimately empty first sync
        still finishes baselining.

        ``coverage`` is the set of course ids the last successful run of
        this category could actually read. It used to be called ``scope``,
        which now means the store key this row is filed under, and the two
        are unrelated: one is which courses were reachable, the other is
        whose cache this is.
        """
        row = self._conn.execute(
            "SELECT last_synced_at, scope FROM category_syncs"
            " WHERE site = ? AND category = ?",
            (scope, category),
        ).fetchone()
        if row is None:
            return None
        last_synced_at, coverage_text = row
        coverage = json.loads(coverage_text) if coverage_text else None
        return {"last_synced_at": int(last_synced_at), "coverage": coverage}

    def set_category_state(
        self,
        scope: str,
        category: str,
        *,
        now: int | None = None,
        coverage: list[Any] | None = None,
    ) -> None:
        """Record a successful category sync (and which courses it covered)."""
        now = int(time.time()) if now is None else int(now)
        coverage_text = None if coverage is None else json.dumps(sorted(coverage))
        self._conn.execute(
            "INSERT INTO category_syncs (site, category, last_synced_at, scope)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT (site, category) DO UPDATE SET"
            " last_synced_at = excluded.last_synced_at,"
            " scope = excluded.scope",
            (scope, category, now, coverage_text),
        )

    # ── Changes ───────────────────────────────────────────────────

    def record_change(
        self,
        scope: str,
        category: str,
        item_key: str,
        change: dict[str, Any],
        *,
        now: int | None = None,
    ) -> None:
        """Persist one change event (detail is sanitized here)."""
        now = int(time.time()) if now is None else int(now)
        detail = json.dumps(sanitize_payload(change), sort_keys=True, default=str)
        self._conn.execute(
            "INSERT INTO changes (site, category, item_key, kind, detail,"
            " detected_at) VALUES (?, ?, ?, ?, ?, ?)",
            (scope, category, item_key, str(change.get("kind", "")), detail, now),
        )

    def get_changes(
        self,
        scope: str,
        *,
        since_ts: int | None = None,
        category: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Return recorded change events, newest first."""
        query = "SELECT category, item_key, detail FROM changes WHERE site = ?"
        params: list[Any] = [scope]
        if since_ts is not None:
            query += " AND detected_at >= ?"
            params.append(int(since_ts))
        if category:
            query += " AND category = ?"
            params.append(category)
        query += " ORDER BY detected_at DESC, id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        rows = self._conn.execute(query, params).fetchall()
        results = []
        for row_category, item_key, detail in rows:
            change = json.loads(detail)
            change["category"] = row_category
            change["item_key"] = item_key
            results.append(change)
        return results

    # ── Sync runs ─────────────────────────────────────────────────

    def record_sync_run(
        self,
        scope: str,
        started_at: int,
        finished_at: int,
        summary: dict[str, Any],
    ) -> None:
        self._conn.execute(
            "INSERT INTO sync_runs (site, started_at, finished_at, summary)"
            " VALUES (?, ?, ?, ?)",
            (
                scope,
                int(started_at),
                int(finished_at),
                json.dumps(sanitize_payload(summary), sort_keys=True, default=str),
            ),
        )

    def last_sync_at(self, scope: str) -> int | None:
        row = self._conn.execute(
            "SELECT MAX(finished_at) FROM sync_runs WHERE site = ?", (scope,)
        ).fetchone()
        return int(row[0]) if row and row[0] is not None else None
