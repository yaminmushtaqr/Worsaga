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

Row keys are held to the same rule, because they are built from the same
server-chosen text: see :func:`sanitize_key`, which also keeps two keys
apart when what was removed from them was all that differed.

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
3. :meth:`CacheStore._key_stored_digests` keys the feedback digests an
   earlier Worsaga stored plain — in grade rows, in their fingerprints,
   and in recorded change events — with the key kept with the
   configuration (:func:`worsaga.config.load_feedback_key`), so that the
   cache no longer confirms a guess at an instructor's words. After the
   scrub, which may have just written such digests.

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
mean and a sync would be making that same guess. That is decided by
reading the version marker and nothing else, **before** this build
creates a table, records a version, tightens a permission or migrates a
row: see :func:`stored_schema_version`, which :func:`write_refusal` also
uses to answer the question without opening the store at all, so a sync
can ask before it makes a single request. A marker that could not be
read is not an answer in either direction: nothing is written and the
caller is told (:class:`StoreUnreadableError`). See :func:`_open_store`
for the order, and for the one failure only a writable open can cure.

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

import contextlib
import functools
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import time
from pathlib import Path, PurePath
from typing import Any, Callable, Iterator

import platformdirs

from worsaga.config import _absolute_override, _resolved, load_feedback_key
from worsaga.grademeta import (
    DEMO_FEEDBACK_KEY,
    GRADE_FINGERPRINT_VERSION,
    UNKEYED_GRADE_FINGERPRINT_VERSION,
    fingerprint_version,
    legacy_grade_fingerprint,
    rekey_change_detail,
    rekey_grade_row,
    scrub_feedback,
    unkeyed_grade_fingerprint,
)
from worsaga.principal import (
    bind_principal as _bind_principal,
)
from worsaga.principal import (
    canonical_origin,
    is_scoped_key,
    principal_meta_key,
    read_candidates,
    report_quarantine,
    resolve_read_scope,
    scope_from_meta_key,
    scope_key,
    scope_origin,
    scope_principal,
    scopes_for_origin,
)
from worsaga.redact import (
    MAX_SERVER_TEXT_CHARS,
    REDACTED,
    decoded_readings,
    redact_text,
)
from worsaga.secureio import (
    SecureWriteError,
    _refuse_unsafe_destination,
    ensure_private_file,
    warn_if_journal_shared,
)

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
#: deletes such a row instead. No query can show an unreadable row, but
#: the sync still compares its fingerprint, so deleting it costs that
#: grade its comparison: the next sync reports it again, unchanged (see
#: :meth:`CacheStore._scrub_feedback_from_items`). It is the only way to
#: make the text actually go. The rerun leaves the words a sync was
#: asked to keep after revision 1 had run: only the rows it skipped
#: were ever the reason for it.
FEEDBACK_SCRUB_VERSION = 2

#: Marker for the per-account keying migration, and its revision. Kept
#: apart from the scrub's markers because the two answer different
#: questions and a store can legitimately have had one and not the other.
SCOPE_MIGRATION_META_KEY = "store_scope_namespaced"
SCOPE_MIGRATION_VERSION = 1

#: Marker for the pass that keys the feedback digests stored before
#: there was a key (:meth:`CacheStore._key_stored_digests`), and its
#: revision. Written in the same transaction as the rows it covers, so it
#: never claims a pass that did not land; a value above this one is a
#: newer Worsaga's, whose work is left alone.
FEEDBACK_KEYED_META_KEY = "grades_feedback_keyed"
FEEDBACK_KEYED_VERSION = 1

#: The id of the last change event that was there before this build
#: first recorded one into a store whose digests are still waiting for
#: that pass. Every event this build records carries keyed digests, so
#: only events up to this one can hold plain ones; keying a later one
#: would key it twice. The pass sets it to 0 in the transaction that
#: records it done, as no event is left unkeyed then: a grade row's
#: fingerprint says whether it is keyed, an event's detail does not, so a
#: pass run again (its marker lost) would otherwise key every one again.
FEEDBACK_UNKEYED_THROUGH_META_KEY = "grades_feedback_unkeyed_through"

#: Tables whose ``site`` column holds a scope key, in the order the
#: migration and the purge walk them.
_SCOPED_TABLES = ("items", "changes", "category_syncs", "sync_runs")

#: Meta key prefix for the courses an account is no longer enrolled in,
#: one key per scope (the scope follows the prefix). The value is a JSON
#: object mapping each course id, as text, to ``{"shortname", "since"}``.
#: Shared with the search index, which keeps its own. See
#: :meth:`CacheStore.apply_enrolment`.
UNENROLLED_META_PREFIX = "unenrolled_courses:"

#: Category prefix of what retention keeps of an item it removed: a digest
#: of the item's key, filed under ``forgotten:<category>`` in ``items`` so
#: that the diff, which reads one category at a time, never sees it as an
#: item. See :meth:`CacheStore.prune_expired`.
FORGOTTEN_CATEGORY_PREFIX = "forgotten:"

#: Hex digits kept of a forgotten key's digest. Fewer than 32 on purpose:
#: a run of 32 is what every scrub here takes for a credential.
_FORGOTTEN_DIGEST_CHARS = 24

#: Seconds in a retention day.
_DAY = 86400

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

#: What ``PRAGMA encoding`` answers, against the codec that decodes it.
_SQLITE_TEXT_CODECS = {
    "UTF-8": "utf-8", "UTF-16le": "utf-16-le", "UTF-16be": "utf-16-be",
}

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

#: What a read says when a newer Worsaga's cache does not have the tables
#: this build reads. Formatted with the file's path.
_NEWER_SCHEMA_UNREADABLE = (
    "the sync cache at {path} was written by a newer Worsaga than this one "
    "and does not hold the tables this build reads, so there is nothing "
    "here it can show. Run the newer Worsaga, or set WORSAGA_CACHE_PATH to "
    "a separate path for this one."
)


#: What a caller is told when a cache's version marker could not be read
#: at all. Formatted with the file's path, the reason SQLite or the
#: operating system gave, and what to do about it
#: (:func:`unreadable_remedy`).
_UNREADABLE_STORE = (
    "the sync cache at {path} could not be read ({reason}), so this build "
    "cannot tell which Worsaga wrote it and has not written to it. {remedy}"
)

#: The two things there are to do about a store that could not be read.
#: Only the first is a reason to delete anything: a file nobody is
#: allowed to open, a folder that is a file, a lock that outlasted the
#: wait are all failures to *reach* the store, and it used to be called
#: damaged, with the advice to delete it, for every one of them.
_REMEDY_DAMAGED = (
    "The file is not a database this build can open. If it is a damaged "
    "store and not some other file, delete it and run 'worsaga {command}' "
    "to rebuild it."
)
_REMEDY_OUT_OF_REACH = (
    "If another Worsaga command is running, let it finish and try again; "
    "otherwise check that the file and the folder it is in are yours to "
    "read and write. This is a problem reaching the file, not with what "
    "it holds, so deleting it is not the fix."
)

#: SQLite's primary result codes for "the contents are wrong".
_SQLITE_CORRUPT = 11
_SQLITE_NOTADB = 26

#: How long a connection waits for another process's lock, in
#: milliseconds, before the statement fails. One number for the look at
#: the version marker and for the store's own connection.
_BUSY_TIMEOUT_MS = 10_000

#: SQLite's extended result code for the one read a read-only connection
#: cannot do and a writable one can: the file has a rollback journal
#: beside it from a writer that died, and only a connection allowed to
#: write may roll it back (``SQLITE_READONLY_ROLLBACK``, the primary code
#: 8 with 3 in the next byte).
_SQLITE_READONLY_ROLLBACK = 8 | (3 << 8)


class StoreRefusedError(RuntimeError):
    """Raised when a store a newer Worsaga wrote is asked for too much.

    Two things raise it: any call that would change such a store (the
    orchestration layers ask :func:`write_refusal` or ``refuses_writes``
    first and never get this far, so it is what a direct caller of a
    mutator sees), and a read that needs a table the newer format does
    not have. Reads of tables that *are* there go on working.
    """


class StoreCollisionError(StoreRefusedError):
    """Raised when demo mode's store is, by overrides, another location's file.

    A refusal of its own kind, because it is about neither a newer
    format nor a file that cannot be read: two locations are one file,
    and the message says which, by path. A caller that must not pass a
    path on answers it in its own words.
    """


class StoreUnreadableError(StoreRefusedError):
    """Raised when a store's version marker could not be read at all.

    Not a store with no marker, which is simply one nothing has
    initialised yet. Here the read itself failed — a lock that outlasted
    the wait, an I/O error, a file that is not a database — so nothing is
    known about the file, and "nothing is known" must never be taken for
    "safe to write into".

    ``reason`` is the failure in SQLite's or the operating system's own
    words. ``needs_writable_open`` marks the one failure a read-only look
    cannot get past and a writable connection can: a transaction a
    crashed process left half-finished, which SQLite rolls back for the
    first connection allowed to. See :func:`_open_store`.
    """

    def __init__(
        self, message: str, *, reason: str = "",
        needs_writable_open: bool = False, damaged: bool = False,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.needs_writable_open = needs_writable_open
        #: SQLite read the file and said its contents are not a database,
        #: as opposed to the file not being reachable at all.
        self.damaged = damaged


def _read_only_uri(path: PurePath) -> str:
    """Return the SQLite URI that opens *path* with ``mode=ro``.

    ``as_uri()`` percent-encodes ``#``, ``%``, spaces and the rest in
    exactly the encoding SQLite's URI parser decodes; a hand-built URI
    was cut short at ``#`` and silently created a new database. The one
    thing it gets wrong for SQLite is a UNC path, whose server it puts in
    the URI's authority (``file://server/share/cache.db``). SQLite
    accepts no authority but ``localhost`` and wants the whole UNC path
    in the path component, which is four slashes.
    """
    uri = path.as_uri()
    if not uri.startswith("file:///"):
        uri = "file:////" + uri[len("file://"):]
    return uri + "?mode=ro"


def _open_read_only(path: Path) -> sqlite3.Connection | None:
    """Open an existing database with ``mode=ro``; None if there is none.

    Never creates anything. Only a file that is not there answers None:
    a path that cannot be inspected, resolved or turned into a URI
    raises, as does one that exists and is not a regular file, because
    "could not look" is a different answer from "nothing there" and the
    callers that decide whether to write must not confuse the two.
    """
    try:
        info = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        _refuse_a_path_through_a_file(path)
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"'{path}' exists and is not a regular file")
    return sqlite3.connect(
        _read_only_uri(path.resolve()), uri=True,
        timeout=_BUSY_TIMEOUT_MS / 1000, isolation_level=None,
    )


def _refuse_a_path_through_a_file(path: Path) -> None:
    """Raise if *path* can never exist because a parent of it is a file.

    "Not there" has two meanings and only one of them is an answer. A
    store whose folder has not been made yet will be created by this
    build. A path that runs *through* a regular file — the folder's own
    name already taken by one — cannot be created by anybody, and the
    operating system reports the two alike (``NotADirectoryError`` on
    POSIX, and plain "path not found" on Windows). Read as "nothing
    there yet", it let a whole sync or build be fetched for a store that
    could not be opened to take it.

    The nearest parent that exists decides: a folder is fine, anything
    else is refused. A parent that cannot be inspected at all raises
    what the inspection raised.
    """
    for parent in Path(path).parents:
        try:
            info = os.stat(parent)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if not stat.S_ISDIR(info.st_mode):
            # Without the path: this becomes a store's ``reason``, which
            # is passed on where no path may go, and every message built
            # on it names the store already.
            raise NotADirectoryError(
                "a folder on the way to it is not a folder but a file, so "
                "nothing can be kept inside it"
            )
        return


def _stored_version(conn: sqlite3.Connection, key: str) -> int | None:
    """Return the integer stored under *key* in ``meta``, reading only.

    None means nothing has recorded one: no ``meta`` table (a database
    nothing has initialised yet), no such row, or a value that is not a
    number. That last one is deliberately not "newer": it means an old or
    hand-edited store, and standing the migrations down on it for ever
    would strand the privacy work they exist to do.

    A read that *fails* is not any of those and is not answered here: the
    ``sqlite3.Error`` is raised. A locked database, an I/O error and a
    file that is not a database used to come back as None too, which let
    a caller that could not see the marker go on to create tables in a
    store a newer Worsaga had written.
    """
    # Compared the way SQLite resolves a name, which is without regard to
    # case: a store whose table is spelled ``Meta`` answers the query
    # below, so it must not be taken here for a store with no table.
    if conn.execute(
        "SELECT 1 FROM sqlite_master"
        " WHERE type = 'table' AND name = 'meta' COLLATE NOCASE"
    ).fetchone() is None:
        return None
    row = conn.execute(
        "SELECT value FROM meta WHERE key = ?", (key,),
    ).fetchone()
    if row is None:
        return None
    try:
        return int(str(row[0]).strip())
    except (TypeError, ValueError):
        return None


def _needs_writable_open(exc: BaseException) -> bool:
    """Whether *exc* is SQLite saying only a writer can read this file.

    One condition, :data:`_SQLITE_READONLY_ROLLBACK`, and nothing else
    that happens to be about read-only things: a file the user may not
    write, a read-only folder, or an operating-system error whose path
    contains the words are all "could not look", and answering those
    with a writable open is the opposite of leaving the file alone.
    """
    if not isinstance(exc, sqlite3.Error):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code == _SQLITE_READONLY_ROLLBACK
    # Python 3.10 does not expose the code, so the message has to do: it
    # is SQLite's own, and the same for every read-only condition.
    return "readonly database" in str(exc).lower()


def _is_damage(exc: BaseException) -> bool:
    """Whether *exc* is SQLite saying the file's contents are wrong.

    Everything else that stops a store being read is a failure to reach
    it, and the two want opposite advice.
    """
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in (_SQLITE_CORRUPT, _SQLITE_NOTADB)
    # Python 3.10 does not expose the code; SQLite's two messages do.
    message = str(exc).lower()
    return "not a database" in message or "malformed" in message


def unreadable_remedy(exc: StoreUnreadableError, command: str) -> str:
    """Return what to do about *exc*; *command* is what rebuilds the store."""
    if exc.damaged:
        return _REMEDY_DAMAGED.format(command=command)
    return _REMEDY_OUT_OF_REACH


def stored_schema_version(path: str | Path) -> int | None:
    """Return the schema version recorded in the store at *path*, read-only.

    The one place either store learns which Worsaga wrote a file, and it
    is side-effect free by construction: the database is opened with
    SQLite's ``mode=ro`` and only ``meta`` is read, so asking the question
    cannot create a file, a table, or a journal. That matters twice over.
    A store that turns out to be newer must be found exactly as it was
    left, and the answer is wanted *before* work that should not happen
    at all against such a store — a network fan-out whose results would
    have nowhere to go.

    None for a store that is not there, or that records no version.
    Raises :class:`StoreUnreadableError` when the marker could not be
    read: that is not an answer, and no caller may treat it as one.

    Shared with :mod:`worsaga.textindex`, whose database keeps its
    version in the same table under the same key.
    """
    target = Path(path)
    try:
        conn = _open_read_only(target)
        if conn is None:
            return None
        try:
            return _stored_version(conn, "schema_version")
        finally:
            conn.close()
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        reason = str(exc) or type(exc).__name__
        raise StoreUnreadableError(
            f"the store at {target} could not be read: {reason}",
            reason=reason,
            needs_writable_open=_needs_writable_open(exc),
            damaged=_is_damage(exc),
        ) from exc


def _open_store(
    path: Path, known_version: int,
) -> tuple[sqlite3.Connection, bool]:
    """Open the store at *path* for this build: ``(connection, newer)``.

    Shared by both stores, and the order is the point of it.

    *newer* is a forward-compatibility guard, not a special case for any
    one format. Everything the migrations do is a rewrite — scrubbing a
    payload re-encodes it, deleting an unreadable one destroys it, the
    keying pass moves rows between keys — and so is every row a sync or
    an index build adds. All of it assumes the rows mean what this build
    thinks they mean, and against a store a later Worsaga wrote that
    assumption is exactly what is missing, so nothing is touched at all.

    The version marker is read first, through a read-only connection,
    **before** the file's permissions are tightened and before SQLite is
    given a connection that could write. A store a newer Worsaga wrote
    (*newer* is True) stays on a read-only connection for as long as it
    is open: it is found exactly as it was left, permissions and
    directory included, and no mistake further down can write to it.

    Otherwise the returned connection is writable and **inside a
    ``BEGIN IMMEDIATE`` transaction**, in which the marker has been read
    a second time. The caller creates its tables in that transaction and
    commits it, so a file swapped for a newer one between the first look
    and this one is still never written, and two processes cannot both
    initialise one new file.

    A marker that cannot be read raises :class:`StoreUnreadableError` and
    nothing is written, with one exception. A process that died inside a
    write leaves a journal behind, and SQLite will not let a read-only
    connection read past it: only a writable one may roll the unfinished
    transaction back. Refusing there would leave the store unusable for
    good after one crash, by this build or any other, so that single
    failure is answered by opening a writable connection and reading the
    marker under the write lock. Rolling back is SQLite restoring the
    last committed state, which every opener of the file is obliged to
    do; nothing of this build's is written until the marker has been
    read, and the permissions are left alone until then too.
    """
    try:
        _refuse_unsafe_destination(path)
    except SecureWriteError as exc:
        if not isinstance(exc.__cause__, NotADirectoryError):
            raise
        # A folder on the way to the store is a file. Windows reports
        # that as nothing there and the version read below names the
        # cause; POSIX refuses this look itself (``ENOTDIR``), so the same
        # store was unreadable on one platform and an unsafe destination
        # on the other. The read is left to answer for both, and should
        # the path have become reachable in between, the refusal stands.
        stored_schema_version(path)
        raise
    recovering = False
    try:
        version = stored_schema_version(path)
    except StoreUnreadableError as exc:
        if not exc.needs_writable_open:
            raise
        version, recovering = None, True
    if version is not None and version > known_version:
        return _read_only_connection(path), True
    if not recovering:
        # Owner-only, and created before SQLite opens it so the database
        # *and* the rollback journal SQLite derives from its mode are
        # private from the start; a chmod afterwards would have missed
        # the journal and left a readable window. (POSIX modes only; on
        # Windows the file inherits the profile directory's ACLs.)
        ensure_private_file(path)
    conn: sqlite3.Connection | None = None
    try:
        # Inside the guard with everything after it: a file that cannot
        # be opened at all is a store that could not be read, and says
        # so in the same words as one whose first statement failed.
        conn = sqlite3.connect(path, isolation_level=None)
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        # Zero freed content at delete and update time on every SQLite
        # build. Debian and Ubuntu compile theirs with this already on;
        # the builds bundled on Windows and macOS usually leave it off,
        # and what a scrub or a re-index frees must not linger in page
        # free space only on some platforms. Not retroactive: pages an
        # older Worsaga freed still need the scrub's file rebuild.
        conn.execute("PRAGMA secure_delete = ON")
        conn.execute("BEGIN IMMEDIATE")
        version = _stored_version(conn, "schema_version")
    except sqlite3.Error as exc:
        if conn is not None:
            _abandon(conn)
        reason = str(exc) or type(exc).__name__
        raise StoreUnreadableError(
            f"the store at {path} could not be read: {reason}", reason=reason,
            damaged=_is_damage(exc),
        ) from exc
    if version is not None and version > known_version:
        _abandon(conn)
        return _read_only_connection(path), True
    if recovering:
        try:
            ensure_private_file(path)
        except BaseException:
            # The connection holds the write lock by now; a caller that
            # never receives it cannot be the one to let go.
            _abandon(conn)
            raise
    return conn, False


def _read_only_connection(path: Path) -> sqlite3.Connection:
    """Return the connection a store that refuses writes is kept on."""
    try:
        conn = _open_read_only(path)
        if conn is None:
            raise FileNotFoundError(f"'{path}' is no longer there")
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        return conn
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        reason = str(exc) or type(exc).__name__
        raise StoreUnreadableError(
            f"the store at {path} could not be read: {reason}", reason=reason,
            damaged=_is_damage(exc),
        ) from exc


def _abandon(conn: sqlite3.Connection) -> None:
    """Roll back whatever *conn* has open and close it, raising nothing."""
    try:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    except sqlite3.Error:  # pragma: no cover - nothing left to do
        pass
    conn.close()


def write_refusal(path: str | Path | None = None) -> str | None:
    """Why the cache at *path* would refuse a write, or None if it would not.

    Read-only and non-creating (see :func:`stored_schema_version`), so a
    caller can ask before deciding to do anything else. A cache that does
    not exist yet refuses nothing: it will be created by this build.

    A cache whose marker could not be read refuses too, in words that say
    so: fetching for a store nobody could look at is the same wasted
    fan-out as fetching for one known to be newer. The exception is the
    one :func:`_open_store` makes, a store only a writable connection can
    read. That is not answerable from here, so nothing is refused and the
    store decides when it is opened.
    """
    cache_path = Path(path) if path else default_cache_path()
    try:
        version = stored_schema_version(cache_path)
    except StoreUnreadableError as exc:
        if exc.needs_writable_open:
            return None
        return _UNREADABLE_STORE.format(
            path=cache_path, reason=exc.reason,
            remedy=unreadable_remedy(exc, "sync"),
        )
    if version is not None and version > SCHEMA_VERSION:
        return _NEWER_SCHEMA_REFUSAL.format(path=cache_path)
    return None


def _mutates(method: Callable[..., Any]) -> Callable[..., Any]:
    """Refuse *method* outright on a store a newer Worsaga wrote.

    Shared by both stores: the instance says which exception is its own
    (``_refusal_error``), and ``refuses_writes`` is the message.
    """

    @functools.wraps(method)
    def guarded(self: Any, *args: Any, **kwargs: Any) -> Any:
        if self.refuses_writes is not None:
            raise self._refusal_error(self.refuses_writes)
        return method(self, *args, **kwargs)

    return guarded


def _reads(method: Callable[..., Any]) -> Callable[..., Any]:
    """Turn a missing table in a newer store into the store's own refusal.

    A newer Worsaga's file is opened without creating this build's
    tables in it, so a read can meet a table that is simply not there.
    That is a statement about the format, not a database fault, and it
    should arrive as one. Only for a store that already refuses writes,
    and only for that complaint (:func:`_is_missing_schema`): anything
    else is a real fault and is left exactly as SQLite raised it.
    """

    @functools.wraps(method)
    def guarded(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return method(self, *args, **kwargs)
        except sqlite3.OperationalError as exc:
            if self.refuses_writes is None or not _is_missing_schema(exc):
                raise
            raise self._refusal_error(
                self._unreadable_refusal.format(path=self.path)
            ) from exc

    return guarded


def _is_missing_schema(exc: sqlite3.Error) -> bool:
    """Whether *exc* says a table or column this build reads is not there.

    The only ``OperationalError`` that is a statement about a newer
    store's format. A locked database, a full disk and a malformed query
    raise the same class, and calling those a format difference sends
    the reader off to upgrade over a fault that had nothing to do with
    it.
    """
    text = str(exc).lower()
    return "no such table" in text or "no such column" in text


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




def _statements(script: str) -> tuple[str, ...]:
    """Split a schema script into its statements.

    ``executescript`` commits whatever transaction is open before it
    runs, and the schema has to be created inside the one that read the
    version marker. None of these scripts holds a semicolon that is not
    a statement boundary.
    """
    return tuple(part.strip() for part in script.split(";") if part.strip())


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
    return _resolved(Path(platformdirs.user_data_dir(_APP_NAME)) / "cache.db")


def demo_sibling(path: str | Path) -> Path:
    """Return the demo-mode sibling of a store file.

    ``cache.db`` becomes ``cache-demo.db`` and ``search.db`` becomes
    ``search-demo.db``, in the same directory. One rule for both stores,
    so the place demo data goes can always be worked out from the place
    real data goes, and a relocated store takes its demo sibling with it.
    """
    store = Path(path)
    return store.with_name(f"{store.stem}-demo{store.suffix}")


def demo_cache_path(path: str | Path | None = None) -> Path:
    """Return the demo-mode sibling of *path* (the default cache by default).

    Demo mode fabricates courses, deadlines and grades, and a demo sync
    writes them into a real SQLite database. That database used to be the
    user's own ``cache.db``: the rows were filed under the demo site, so
    no real account could read them, but they were invented rows in a
    file their real syncs use, and opening that file to write them ran
    its one-time migrations as a side effect of trying the demo. Demo
    mode has its own file beside the real one instead, exactly as the
    search index does (:func:`worsaga.textindex.demo_index_path`).
    """
    return demo_sibling(default_cache_path() if path is None else path)


def demo_routed_path(
    path: str | Path | None, *, demo: bool, sibling: Callable[[], Path],
) -> str | Path | None:
    """Pick the file a run should use: the one named, or demo's own.

    Shared by the cache and the search index. An explicit *path* always
    wins: a caller naming a file has said that file is fine, and tests
    rely on that. Only the default is redirected, and only for demo
    mode, to whatever *sibling* answers.

    A sibling that overrides have made into another of Worsaga's files —
    ``WORSAGA_INDEX_PATH`` naming what is also the cache's demo sibling,
    say — is refused with :class:`StoreCollisionError` before anything
    opens it: demo mode must never write fabricated rows into a real
    store, nor have a demo purge remove one.
    """
    if path is not None or not demo:
        return path
    chosen = sibling()
    # Imported here: the inventory that knows every location imports this
    # module.
    from worsaga.purge import demo_store_refusal

    refusal = demo_store_refusal(chosen)
    if refusal is not None:
        raise StoreCollisionError(refusal)
    return chosen


def is_demo_site(site: str) -> bool:
    """Whether *site* is the fabricated demo site.

    For reads that are handed a site and no client. The demo origin is
    under ``.invalid``, which no real Moodle can be reached at, so a
    match can only be demo mode.
    """
    # Imported here: the demo module pulls in the whole client, which
    # this storage module otherwise has no need of.
    from worsaga.demo import DEMO_BASE_URL

    return canonical_origin(site) == canonical_origin(DEMO_BASE_URL)


def _is_demo_scope(key: str) -> bool:
    """Whether rows stored under *key* (a scope or a bare site) are demo rows."""
    try:
        return is_demo_site(scope_origin(key))
    except ValueError:
        return False


def cache_path_for(
    site: str, path: str | Path | None = None,
) -> str | Path | None:
    """Return the cache file a read or a write for *site* should use.

    *path* when one is given, demo's own file for the demo site, and
    otherwise ``None`` — which every consumer already reads as "the
    default cache". Every reader and writer goes through this (or
    through :func:`demo_routed_path` with a client's own word for it), so
    a demo sync and a demo read can never be looking at different files.
    """
    return demo_routed_path(
        path, demo=is_demo_site(site), sibling=demo_cache_path,
    )


def _is_banned_key(key: Any) -> bool:
    lowered = str(key).lower()
    return lowered in _BANNED_KEYS or "token" in lowered


def _holds_a_secret(key: Any) -> bool:
    """Whether a dictionary key is itself something redaction would change."""
    return isinstance(key, str) and redact_text(key) != key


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
    The same goes for a key that *is* a secret rather than being named
    after one — a record keyed by the token itself, which only a
    malformed reply produces. The walk used to look at names and never at
    what a key said, so such a key went to disk and into the result with
    every value under it carefully redacted. A key its own redaction
    would change is dropped with its value.
    """
    if isinstance(value, dict):
        return {
            key: sanitize_payload(item)
            for key, item in value.items()
            if not _is_banned_key(key) and not _holds_a_secret(key)
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [sanitize_payload(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


#: A bare run shaped like a Moodle token: exactly thirty-two lowercase
#: hex characters. Only ever applied to **keys**. A key is an identifier
#: nobody reads for its wording, so treating the shape as a credential
#: costs nothing a user sees, and it is the only way to catch a token
#: that is no longer the configured one — a key an older Worsaga stored
#: before the token was rotated holds a value no registry remembers.
_TOKEN_SHAPED_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")

#: How many hex characters of the digest tag a rewritten key. Sixty-four
#: bits: far past any chance of two keys in one store sharing a tag, and
#: short enough that the tag can never itself look like a token.
_KEY_TAG_CHARS = 16

#: What joins the tag to the text that follows it. Not a character an
#: identifier can hold, so no pattern applied to the text can reach back
#: across it into the tag.
_KEY_TAG_SEPARATOR = "~"

#: How many times the rules that clean a key are applied to each other's
#: output before the text is given up on and withheld. Each rule can
#: uncover something for the other, and every pass that changes anything
#: removes at least one thing, so real text settles in two or three.
_KEY_CLEAN_PASSES = 8

#: The numeric ids a key starts with: a course id, a module id, each
#: followed by a colon. They are what the stores put in front of a key
#: that was built somewhere else, so they are kept out of the tag
#: (:func:`sanitize_key`). Twenty digits is every 64-bit id and well
#: short of the thirty-two that make a run token-shaped, which is the
#: point of the bound: a run that long is never an id here.
_ID_PREFIX_RE = re.compile(r"(?:\d{1,20}:)+")


def storable_text(text: str) -> str:
    """Return *text* in a form SQLite will bind and a terminal will print.

    Unchanged unless it holds a lone surrogate — which JSON decodes
    without complaint and UTF-8 cannot encode, so SQLite refuses the
    value and one such file name aborted a whole run at the first write.
    The surrogate is escaped rather than dropped: what is stored still
    says which character was there.
    """
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-8", "backslashreplace").decode("utf-8")
    return text


def _key_tag(raw: str) -> str:
    """Return the short digest that carries *raw*'s identity."""
    digest = hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()
    return digest[:_KEY_TAG_CHARS]


def _shows_a_credential(text: str) -> bool:
    """Whether *text*, read as written, holds anything a key must not."""
    return redact_text(text) != text or bool(_TOKEN_SHAPED_RE.search(text))


def _key_text(text: str) -> str:
    """Return the part of a key that is safe to keep as words.

    *text* itself when nothing is found in it at any depth. Otherwise
    the text with what was found replaced — or, when a credential shows
    only once the text is percent-decoded, or the text is still changing
    at the decoding bound, nothing but the placeholder: there is no span
    of the text as written to cut out, the same reasoning as
    :func:`worsaga.redact.redact_server_text`.

    The two rules are applied until neither finds anything more, because
    each can uncover something for the other. The parameter rule only
    looks a bounded way back for a name, so ``token=`` behind a long hex
    run is not a parameter to it — until the hex run has been replaced,
    and then it is. Applied once each, that left the value in the key
    and, worse for a key, made cleaning the result a second time give a
    different answer: the row was written under one key and looked up
    under another, on every run. Text that has not settled within
    :data:`_KEY_CLEAN_PASSES` is withheld like text that will not decode.
    """
    cleaned = text
    for _ in range(_KEY_CLEAN_PASSES):
        again = _TOKEN_SHAPED_RE.sub(REDACTED, redact_text(cleaned))
        if again == cleaned:
            break
        cleaned = again
    else:
        return REDACTED
    readings, converged = decoded_readings(cleaned)
    if not converged or any(
        _shows_a_credential(reading) for reading in readings
    ):
        return REDACTED
    return cleaned


#: The number Moodle puts in the link of a file it serves for one of these
#: activities: a count of how often the activity was saved, not part of
#: where the file is. Only these four. In another activity's link the same
#: place holds the id of an entry, and two entries are two files.
_LINK_REVISION_RE = re.compile(
    r"(pluginfile\.php(?:\?(?:[^&|]*&)*?file=)?(/|%2F)\d+\2"
    r"mod_(?:resource|folder|page|imscp)\2content\2)\d+(?=\2)",
    re.IGNORECASE,
)


def without_link_revision(text: str) -> str:
    """Return a file's link, or a key built from one, without its revision.

    A teacher who opens a file activity and saves it again raises the
    number, and every link in it changes with nothing else about the file.
    Kept in the key, it made the file a new one: announced as added,
    fetched and indexed again, and a file that really was replaced was
    announced as new instead of updated.
    """
    return _LINK_REVISION_RE.sub(r"\g<1>-", text)


#: The parameters whose value is a Moodle credential: the two its file
#: links take, and the two its own pages put in links.
_LINK_CREDENTIAL_NAMES = frozenset({"token", "wstoken", "access_token", "sesskey"})

#: Where the link starts in a file's key, which is made of ids, a name, the
#: folder and the link: at one of the two scripts Moodle serves files by,
#: or behind the empty name of an entry that is only a link.
_LINK_IN_KEY_RE = re.compile(
    r"(?:pluginfile|draftfile)\.php(?=[/?])|(?<=\d::)", re.IGNORECASE,
)


def names_a_credential(name: str) -> bool:
    """Whether a parameter called *name* is one of Moodle's credentials.

    One of :data:`_LINK_CREDENTIAL_NAMES` exactly, in any case. Not "any name
    ending in ``token``", which this once was: ``pageToken`` and
    ``nextToken`` are how a paginated link says which page it is, so two
    different links lost what told them apart, got one key, and the
    second was dropped from the listing. Every other parameter is part
    of the link. If its value is a credential all the same, that is
    struck where the key is printed and where it is stored, like any
    other text.

    The name is read at every depth of percent-encoding, because
    ``%74oken`` is the same parameter to whoever receives it. One still
    changing when the reader stops, or too long to be read at all, is
    counted as a credential: nothing can be said for it.
    """
    if len(name) > MAX_SERVER_TEXT_CHARS:
        return True
    readings, settled = decoded_readings(name, plus=True)
    return not settled or any(
        reading.strip().lower() in _LINK_CREDENTIAL_NAMES for reading in readings
    )


def _without_link_credentials(key: str) -> str:
    """Return a file's key without the credential parameters of its link.

    Left out by the same rule as when a key is built
    (:mod:`worsaga.materials`). 0.8.2 knew two of the four names, and only
    spelt out.
    """
    starts = [found.start() for found in _LINK_IN_KEY_RE.finditer(key)]
    if not starts:
        return key
    at = starts[-1]
    path, asked, query = key[at:].partition("?")
    if not asked:
        return key
    kept = [
        part for part in query.split("&")
        if not names_a_credential(part.partition("=")[0])
    ]
    return key[:at] + path + ("?" + "&".join(kept) if kept else "")


def current_file_key(key: Any) -> str:
    """Return the key a stored file is filed under by this version.

    For the passes that move rows an earlier Worsaga wrote. A key built
    now has no revision in it (:mod:`worsaga.materials`), so this is
    :func:`sanitize_key` for every one of those. The revision goes first,
    as it does there: the digest in a key that had to be cleaned is taken
    over what is left, and taken over the revision too it named a file no
    listing has.
    """
    return sanitize_key(_without_link_credentials(without_link_revision(str(key))))


def sanitize_key(key: Any) -> str:
    """Return a row key safe to persist and to hand back.

    A key is not a payload, and used to be stored exactly as it was
    built. But it is built from the same server-chosen text the payload
    is — a file's key is its name and its URL path — so a token a server
    put in a file name went to disk in the key, into every change event
    recorded against it, and back out through the replay, past a payload
    sanitizer that never saw it.

    **A key that holds nothing comes back byte-identical**, which is
    every key in an ordinary store, percent signs and all (``100%25.pdf``
    is a file name). That is what keeps this from being a migration:
    every row is found under the same key afterwards and nothing is
    reported as new.

    **A key that had to change keeps its identity.** Redaction is
    many-to-one by design — two files named ``token=a.pdf`` and
    ``token=b.pdf`` read the same once the values are gone — and a key
    is what tells two rows apart, so the redacted words alone made
    different files one row. The result is therefore a short digest of
    the key as it was built — of what follows its leading ids; see
    below — then the words that are safe to keep
    (:func:`_key_text`): the digest carries the identity, the words are
    for whoever is reading a change feed. A digest of text holding a
    token confirms nothing about the token to anyone who does not
    already hold it, and it is the same on every run, so the row is
    found again.

    What counts as holding something: a registered secret or a
    credential-bearing parameter (:func:`worsaga.redact.redact_text`), a
    bare token-shaped run (:data:`_TOKEN_SHAPED_RE`), either of those at
    any depth of percent-decoding, and a lone surrogate — SQLite refuses
    to bind one, and a file name JSON decoded that way would otherwise
    abort a whole sync at the first write.

    Applying it twice changes nothing more, so a key read back from the
    store and one built from a live item pass through the same call:
    writes, lookups, reconciliation, the key-moving passes
    (:meth:`CacheStore.scrub_keys`) and the replay all use this one
    mapping. Every caller relies on that — a key is sanitized where it
    is built and again where it is stored — so it is checked rather than
    assumed: a result the mapping would change again is replaced by the
    tag and the placeholder, which it never does.

    **Leading numeric ids stay in front, outside the tag.** A key is
    built in stages: a file's own key where it is discovered, and a
    course id put in front of that where it is stored. With the digest
    taken over the whole key, a key cleaned before the id went on and
    the same key cleaned afterwards carried different tags, and the
    store could not tell they were one item. So the ids a key starts
    with (:data:`_ID_PREFIX_RE`) are set aside, the cleaning and the tag
    apply to what follows them, and the result is the ids, the tag of
    the remainder, and its safe words::

        sanitize_key(f"{n}:{key}") == f"{n}:" + sanitize_key(key)

    for any id ``n``, whatever *key* is — including one that begins with
    ids of its own, and one that needed a tag.

    An id is only set aside while nothing reaches into it
    (:func:`_ids_stand_apart`). A registered secret that is all digits,
    or one that runs across the join between the ids and what follows,
    would otherwise be left standing in front of the tag, so the last id
    is given up to the remainder and the key is cleaned again, down to
    no ids at all. A run of thirty-two digits is token-shaped and never
    an id in the first place.
    """
    raw = str(key)
    lead = _ID_PREFIX_RE.match(raw)
    ids = lead.group() if lead else ""
    while ids:
        rest = raw[len(ids):]
        if _ids_stand_apart(ids, rest):
            cleaned = ids + _cleaned_remainder(rest)
            # Read once more as a whole, which is what the next call
            # will do with it.
            if _key_text(cleaned) == cleaned:
                return cleaned
        # Drop the last id: ``"101:5:"`` becomes ``"101:"``, then ``""``.
        kept, colon, _ = ids[:-1].rpartition(":")
        ids = kept + colon
    return _cleaned_remainder(raw)


def _ids_stand_apart(ids: str, rest: str) -> bool:
    """Whether nothing redaction would replace reaches into *ids*.

    Asked of the key as built, with the ids and what follows them still
    joined, and of each percent-decoded reading of it: once the
    remainder has been cleaned and tagged on its own, a secret that ran
    across the join would have its two halves either side of the tag,
    both still there to read. A replacement that touched the ids leaves
    something other than the ids at the front.
    """
    readings, _ = decoded_readings(storable_text(ids + rest))
    return all(redact_text(reading).startswith(ids) for reading in readings)


def _cleaned_remainder(rest: str) -> str:
    """Return what follows a key's ids: itself, or its tag and safe words."""
    # Escaped before anything is looked for, so that what is looked at is
    # what will be stored.
    text = _key_text(storable_text(rest))
    if text == rest:
        return rest
    tagged = f"{_key_tag(rest)}{_KEY_TAG_SEPARATOR}{text}"
    if _key_text(tagged) != tagged:
        return f"{_key_tag(rest)}{_KEY_TAG_SEPARATOR}{REDACTED}"
    return tagged


def _decoded(stored: Any) -> Any:
    """Return one stored JSON column, or None when it will not decode.

    For readers, which must survive a row they cannot use. Not for the
    migrations: there the difference between a stored ``null`` and a
    column that does not parse decides whether a row is deleted, and
    :meth:`CacheStore._decode_row` keeps the two apart.
    """
    try:
        return json.loads(stored)
    except (TypeError, ValueError, RecursionError):
        return None


def _replayable(detail: Any) -> dict[str, Any] | None:
    """Return a stored change detail as an event, or None when it is not one.

    The detail arrives as bytes and is decoded strictly here. Handed the
    bytes, ``json.loads`` would decode them itself, and it lets through
    the bytes that encode a lone surrogate.

    A lone surrogate also arrives the ordinary way: ``json.dumps`` writes
    one as an escape, so a title a site sent with one in it is stored as
    ``\\ud800`` and reads back as the character. Nothing can encode that
    as UTF-8, so a tool result holding it cannot be sent, and the replay
    that had counted it towards its limit failed whole. An event that
    will not encode is treated as one that will not decode.
    """
    try:
        change = _decoded(detail.decode("utf-8"))
    except (AttributeError, UnicodeDecodeError):
        return None
    if not isinstance(change, dict):
        return None
    try:
        json.dumps(change, ensure_ascii=False).encode("utf-8")
    except (UnicodeEncodeError, RecursionError):
        return None
    return change


def forgotten_digest(item_key: str | bytes) -> str:
    """Return what retention keeps of an item key it removed.

    A truncated SHA-256 of the key as stored, and nothing else of the
    item: enough to recognise the key if the item comes back, not enough
    to read a file name or a title out of.
    """
    raw = item_key if isinstance(item_key, bytes) else str(item_key).encode(
        "utf-8", "surrogatepass",
    )
    return hashlib.sha256(raw).hexdigest()[:_FORGOTTEN_DIGEST_CHARS]


def course_id_of(value: Any) -> int | None:
    """Return *value* as a course id, or None when it is not one."""
    if isinstance(value, bool):
        return None
    try:
        course_id = int(value)
    except (TypeError, ValueError):
        return None
    return course_id if course_id > 0 else None


def parse_unenrolled(stored: Any) -> dict[int, dict[str, Any]]:
    """Return a stored unenrolled-course record as ``{id: {shortname, since}}``.

    An entry that does not have that shape is left out rather than
    guessed at, and a value that is not a record at all is no courses.
    Leaving a course out shows it again until the next sync marks it
    afresh; it never deletes anything sooner than it was due.
    """
    decoded = _decoded(stored)
    if not isinstance(decoded, dict):
        return {}
    marks: dict[int, dict[str, Any]] = {}
    for key, value in decoded.items():
        course_id = course_id_of(key)
        if course_id is None or not isinstance(value, dict):
            continue
        since = value.get("since")
        if isinstance(since, bool) or not isinstance(since, int):
            continue
        marks[course_id] = {
            "shortname": str(value.get("shortname") or ""), "since": since,
        }
    return marks


def encode_unenrolled(marks: dict[int, dict[str, Any]]) -> str:
    """Return *marks* as they are stored (see :func:`parse_unenrolled`)."""
    return json.dumps(sanitize_payload({
        str(course_id): {
            "shortname": storable_text(str(mark.get("shortname") or "")),
            "since": int(mark["since"]),
        }
        for course_id, mark in sorted(marks.items())
    }), sort_keys=True)


def course_matcher(
    marks: dict[int, dict[str, Any]],
) -> Callable[[Any, Any], bool]:
    """Return whether a ``(course_id, shortname)`` pair is one of *marks*.

    By id wherever there is one. A deadline carries only its course's
    short name, so a pair without an id is matched by that instead.
    """
    ids = set(marks)
    shortnames = {
        mark["shortname"] for mark in marks.values() if mark["shortname"]
    }

    def matches(course_id: Any, shortname: Any) -> bool:
        known = course_id_of(course_id)
        if known is not None:
            return known in ids
        return bool(shortname) and str(shortname) in shortnames

    return matches


def _stored_coverage(stored: Any) -> list[Any] | None:
    """Return a category's stored coverage: a list of course ids, or None.

    ``None`` is **full** coverage, and only the two things that have ever
    meant it read as it: the SQL ``NULL`` the store writes for a category
    with no per-course coverage, and a JSON ``null``. Everything else has
    to be a list whose members are ids — integers or strings, which is
    all a course id is — or it is an empty list.

    The empty string used to fall in with ``NULL``, so a damaged value
    was read as "every course was covered" and whatever the next sync
    found was announced as new. And only the outer list was checked, so
    ``[{}]`` reached the sync, which builds a set from the members and
    raised from inside its write transaction.
    """
    if stored is None:
        return None
    try:
        coverage = json.loads(stored)
    except (TypeError, ValueError, RecursionError):
        return []
    if coverage is None:
        return None
    if isinstance(coverage, list) and all(
        isinstance(member, (int, str)) and not isinstance(member, bool)
        for member in coverage
    ):
        return coverage
    return []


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

    The account is resolved exactly as every other offline read resolves
    it — from every table that holds rows *and* from the account stamps,
    see :meth:`CacheStore.known_scopes` — not from the run history alone.
    An account that authenticated and synced nothing has a stamp and no
    run, and counting only runs made a cache holding two accounts look
    like a cache holding one, so the other account's timestamp was
    reported to whoever asked.

    Being read-only is what makes the legacy-key handling necessary; see
    :func:`_last_sync_keys`.
    """
    return _read_time(
        site, path, principal, "SELECT MAX(finished_at) FROM sync_runs WHERE",
    )


def read_category_synced_at(
    site: str,
    category: str,
    path: str | Path | None = None,
    *,
    principal: int | None = None,
) -> int | None:
    """Read when *category* was last collected for an account, read-only.

    The time of the last run that synced it, and not of one that tried.
    Read as :func:`read_last_sync_at` reads the last run of all.
    """
    return _read_time(
        site, path, principal,
        "SELECT MAX(last_synced_at) FROM category_syncs WHERE category = ? AND",
        category,
    )


def _read_time(
    site: str, path: str | Path | None, principal: int | None,
    query: str, *values: Any,
) -> int | None:
    """Run *query*, which ends where the account's key goes, read-only."""
    # The demo site's history is in demo's own file; see
    # :func:`demo_cache_path`.
    path = cache_path_for(site, path)
    try:
        conn = _open_read_only(Path(path) if path else default_cache_path())
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return None
    if conn is None:
        return None
    try:
        keys = _last_sync_keys(conn, site, principal)
        if not keys:
            return None
        row = conn.execute(
            f"{query} site IN ({', '.join('?' for _ in keys)})",
            [*values, *keys],
        ).fetchone()
        return _stored_time(row[0]) if row else None
    except (sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        conn.close()


def _stored_time(value: Any) -> int | None:
    """Return a time as it was stored, or None for what is not one."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _last_sync_keys(
    conn: sqlite3.Connection, site: str, principal: int | None,
) -> list[str]:
    """Return the keys whose run history answers a read-only last-sync read.

    Always the scope the read resolves to, when it resolves to one. While
    the keying migration has not run, also the legacy keys that migration
    *would* file under that same account — a cache an older Worsaga wrote
    still has its rows under the bare site key, and nothing re-keys them
    until something opens the cache for writing. So the migration's own
    rule is applied here by reading instead of by moving:

    - a legacy key whose stamp names the account being read is that
      account's history, whether the account was named by a verified
      *principal* or was the only one the cache holds;
    - a legacy key no stamp attributes is read only when it is all the
      cache has for this site. Those rows are *pending*, not quarantined —
      quarantine is a verdict the migration reaches, and it has not run
      yet — so the upgrade does not blank the status line. With any
      attributable account present they are nobody's, exactly as they
      will be once the migration has run.

    Legacy keys are matched by canonical origin, the comparison the
    migration makes: an older Worsaga stored the site as it was typed, so
    ``https://example.edu/`` and ``https://EXAMPLE.edu`` are the same
    pending rows. Once the migration has run only scopes are consulted,
    and anything it left behind stays invisible here too.
    """
    known, stamps, pending = _read_snapshot(conn, _SCOPED_TABLES)
    candidates = _offline_candidates(known, stamps, pending)
    scope = resolve_read_scope(candidates, site, principal)
    keys = [] if scope is None else [scope]
    if not pending:
        return keys
    origin = canonical_origin(site)
    legacy = sorted(
        key for key in known
        if not is_scoped_key(key) and canonical_origin(key) == origin
    )
    if scope is not None:
        owner = scope_principal(scope)
        keys += [key for key in legacy if stamps.get(key) == owner]
    elif not scopes_for_origin(candidates, site):
        keys += [key for key in legacy if stamps.get(key) is None]
    return keys


def _known_scopes(conn: sqlite3.Connection) -> set[str]:
    """Return every key *conn*'s cache holds rows under or has stamped."""
    return _read_snapshot(conn, _SCOPED_TABLES)[0]


def _row_counts(
    conn: sqlite3.Connection, tables: tuple[str, ...],
) -> list[dict[str, Any]]:
    """Count the rows *tables* hold under each key, with whose they are.

    One entry per key that holds rows or carries an account stamp, sorted
    by key: ``key``, ``rows`` (across all of *tables*), and ``principal``
    — the user id the store's own stamp records for that key, or ``None``
    when no stamp names anybody. A stamped key with no rows is listed
    with a count of zero, for the reason :meth:`CacheStore.known_scopes`
    gives: it is still an account this store knows about.

    Read as one moment of the store, like :func:`_read_snapshot`.
    """
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    try:
        stamps = _principal_stamps(conn)
        counts: dict[str, int] = {key: 0 for key in stamps}
        for table in tables:
            for key, rows in conn.execute(
                f"SELECT site, COUNT(*) FROM {table} GROUP BY site"
            ).fetchall():
                counts[str(key)] = counts.get(str(key), 0) + int(rows)
    finally:
        if own and conn.in_transaction:
            conn.execute("COMMIT")
    return [
        {"key": key, "rows": counts[key], "principal": stamps.get(key)}
        for key in sorted(counts)
    ]


def stored_row_counts(
    path: str | Path | None = None,
) -> list[dict[str, Any]] | None:
    """Count what the cache at *path* holds for each account, read-only.

    For a caller that wants to say what is in a cache without changing
    it: the file is opened with SQLite's ``mode=ro``, so nothing is
    created, migrated or re-permissioned on the way to an answer. See
    :func:`_row_counts` for the entries. ``None`` when there is no cache
    there at all.

    Raises :class:`StoreUnreadableError` when the file is there and
    cannot be counted — it is not a database, a table this build reads is
    missing, or a crashed write has left it needing a writer first.
    "Nothing in it" and "could not look" are different answers.
    """
    target = Path(path) if path else default_cache_path()
    return _count_read_only(target, _SCOPED_TABLES, _row_counts)


#: Every table a cache this build or an earlier one writes can hold. No
#: release has ever dropped one, so a table outside this set was put there
#: by something other than Worsaga.
STORE_TABLES = frozenset(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", _SCHEMA))


def store_schema(path: str | Path) -> dict[str, Any] | None:
    """Say what the SQLite file at *path* is made of, read-only.

    ``{"objects": [...], "version": ...}``: the name of every table, view
    and trigger the file's schema holds, SQLite's own bookkeeping tables
    left out, and the schema version its ``meta`` table records (``None``
    when it records none). For a caller that has to tell one of Worsaga's
    stores from some other database before removing anything from it.
    Shared with the search index.

    ``None`` when there is no file. Raises :class:`StoreUnreadableError`
    when there is one and its schema cannot be read.
    """
    target = Path(path)
    try:
        conn = _open_read_only(target)
        if conn is None:
            return None
        try:
            objects = sorted(
                str(row[0]) for row in conn.execute(
                    "SELECT name FROM sqlite_master"
                    " WHERE type IN ('table', 'view', 'trigger')"
                    " AND name NOT LIKE 'sqlite!_%' ESCAPE '!'"
                )
            )
            return {
                "objects": objects,
                "version": _stored_version(conn, "schema_version"),
            }
        finally:
            conn.close()
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        reason = str(exc) or type(exc).__name__
        raise StoreUnreadableError(
            f"the store at {target} could not be read: {reason}",
            reason=reason,
            needs_writable_open=_needs_writable_open(exc),
            damaged=_is_damage(exc),
        ) from exc


def _open_for_removal(
    path: Path, known_version: int,
) -> tuple[sqlite3.Connection, bool]:
    """Open an existing store to remove rows from it: ``(connection, newer)``.

    Unlike :func:`_open_store`, nothing is created and nothing is
    migrated. The file has to be there already (``mode=rw`` never makes
    one), no table is added to it, its permissions are left as they are,
    and none of the one-time migrations runs, because each of them can
    delete or move rows, and a removal has to act on the rows it was
    shown and no others. The version marker is read first, read-only, and
    again under the write lock; a store a newer Worsaga wrote comes back
    on a read-only connection with *newer* True, exactly as
    :func:`_open_store` returns one.
    """
    _refuse_unsafe_destination(path)
    version = stored_schema_version(path)
    if version is None and not path.exists():
        raise StoreUnreadableError(
            f"the store at {path} is no longer there",
            reason="it is no longer there",
        )
    if version is not None and version > known_version:
        return _read_only_connection(path), True
    # Not opened through ensure_private_file, which is where a folder that
    # would give the journal this removal writes to other accounts is said.
    warn_if_journal_shared(path)
    conn: sqlite3.Connection | None = None
    try:
        uri = _read_only_uri(path.resolve())[: -len("mode=ro")] + "mode=rw"
        conn = sqlite3.connect(
            uri, uri=True, timeout=_BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
        )
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA secure_delete = ON")
        conn.execute("BEGIN IMMEDIATE")
        version = _stored_version(conn, "schema_version")
        conn.execute("COMMIT")
    except (OSError, ValueError, sqlite3.Error) as exc:
        if conn is not None:
            _abandon(conn)
        reason = str(exc) or type(exc).__name__
        raise StoreUnreadableError(
            f"the store at {path} could not be read: {reason}", reason=reason,
            damaged=_is_damage(exc),
        ) from exc
    if version is not None and version > known_version:
        conn.close()
        return _read_only_connection(path), True
    return conn, False


def _count_read_only(
    path: Path,
    tables: tuple[str, ...],
    count: Callable[[sqlite3.Connection, tuple[str, ...]], list[dict[str, Any]]],
) -> list[dict[str, Any]] | None:
    """Run *count* over a read-only connection to the store at *path*.

    Shared with the search index. A store that has never been
    initialised (a file with no tables in it) holds nothing, and says so
    rather than failing.
    """
    try:
        conn = _open_read_only(path)
        if conn is None:
            return None
        try:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = 'meta'"
            ).fetchone() is None:
                return []
            return count(conn, tables)
        finally:
            conn.close()
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        reason = str(exc) or type(exc).__name__
        raise StoreUnreadableError(
            f"the store at {path} could not be read: {reason}",
            reason=reason,
            needs_writable_open=_needs_writable_open(exc),
            damaged=_is_damage(exc),
        ) from exc


def _read_snapshot(
    conn: sqlite3.Connection,
    tables: tuple[str, ...],
    *,
    marker: str = SCOPE_MIGRATION_META_KEY,
    version: int = SCOPE_MIGRATION_VERSION,
) -> tuple[set[str], dict[str, int | None], bool]:
    """Return ``(keys, stamps, pending)`` as one moment of the store had them.

    Everything an offline read resolves an account from: every key the
    *tables* hold rows under or a stamp names, the stamps themselves, and
    whether the keying migration is still waiting. Shared by both stores.

    Read inside **one** transaction, because the three are only
    meaningful together. They used to be separate statements, and a
    migration that committed between them moved a stamp from a legacy
    key to its scope after the keys had been listed and before the
    stamps were: the legacy key was then in the list with no stamp
    against it, counted for nobody, and a store holding two accounts
    resolved to the other one.

    A caller already inside a transaction is reading one moment as it
    is, and is left in it.
    """
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    try:
        stamps = _principal_stamps(conn)
        rows = conn.execute(
            " UNION ".join(f"SELECT site FROM {table}" for table in tables)
        ).fetchall()
        pending = _migration_is_pending(conn, marker=marker, version=version)
    finally:
        if own and conn.in_transaction:
            conn.execute("COMMIT")
    return {str(row[0]) for row in rows} | set(stamps), stamps, pending


def _offline_candidates(
    known: set[str], stamps: dict[str, int | None], pending: bool,
) -> set[str]:
    """Return the account scopes an offline read has to choose between.

    :func:`worsaga.principal.read_candidates`, with one condition on it:
    a stamped legacy key stands for the account it is waiting to become
    only **while the keying migration is pending**. Once that has run,
    whatever is still under a legacy key was left there on purpose and
    is read by nothing, and a stamp kept with it is a record of whose it
    was, not an account with rows to read. Counting it for ever made a
    store with one account in it look like a store with two, and every
    offline read of it came back empty.
    """
    return read_candidates(known, stamps if pending else {})


def _principal_stamps(conn: sqlite3.Connection) -> dict[str, int | None]:
    """Return ``{key: user id}`` for every account stamp in ``meta``.

    The key is whatever the stamp was written against: a scope, or a bare
    site for a stamp an older Worsaga left. A stamp that does not hold a
    number maps to ``None`` — it still marks the key as known, it just
    names nobody.

    Filtered in Python rather than with LIKE: the prefix contains an
    underscore, which LIKE reads as a wildcard, and meta is small.
    """
    stamps: dict[str, int | None] = {}
    for key, value in conn.execute("SELECT key, value FROM meta").fetchall():
        stamped = scope_from_meta_key(str(key))
        if not stamped:
            continue
        try:
            stamps[stamped] = int(value)
        except (TypeError, ValueError):
            stamps[stamped] = None
    return stamps


def _migration_is_pending(
    conn: sqlite3.Connection,
    *,
    marker: str = SCOPE_MIGRATION_META_KEY,
    version: int = SCOPE_MIGRATION_VERSION,
) -> bool:
    """Whether this database has not yet had the per-account keying pass.

    A read that fails raises what SQLite raised. It used to answer "not
    pending", which is not a neutral thing to say: it is the answer that
    stops a stamped legacy key standing for its account
    (:func:`_offline_candidates`), so a store holding two accounts, read
    at a moment when this one row could not be, resolved to the other
    account's scope. Not knowing is not an answer either way.
    """
    row = conn.execute(
        "SELECT value FROM meta WHERE key = ?", (marker,),
    ).fetchone()
    if row is None:
        return True
    try:
        return int(str(row[0]).strip()) < version
    except (TypeError, ValueError):
        return True


def _attributable_legacy_keys(
    stamps: dict[str, int | None], scope: str,
) -> list[str]:
    """Return the legacy keys whose stamp names *scope*'s own account.

    The site-only keys of the same origin that an older Worsaga stamped
    with the same user id: rows the keying migration files under *scope*
    when it runs, and whatever it deliberately left behind afterwards.
    Either way they are that account's, by the store's own record.
    Nothing for a *scope* that is itself a legacy key.
    """
    owner = scope_principal(scope)
    if owner is None:
        return []
    origin = scope_origin(scope)
    return sorted(
        key for key, stamped in stamps.items()
        if stamped == owner and not is_scoped_key(key)
        and canonical_origin(key) == origin
    )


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

    A cache a newer Worsaga wrote is opened exactly as it was found: no
    table is created in it and nothing is migrated. ``refuses_writes``
    then holds the reason, every call that would change the file raises
    :class:`StoreRefusedError`, and reads work wherever the tables they
    need exist.
    """

    _refusal_error = StoreRefusedError
    _unreadable_refusal = _NEWER_SCHEMA_UNREADABLE

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else default_cache_path()
        #: Why this store will not accept rows, or None when it will.
        #: Reads are unaffected — see :meth:`bind_principal`.
        self.refuses_writes: str | None = None
        # Cached metadata is course data — owner-only, like credentials —
        # and :func:`_open_store` sees to that, but only after it has
        # read the version marker: a cache a newer Worsaga wrote is not
        # this build's to re-permission, let alone to give tables to.
        # The schema script and the version marker used to run first, so
        # such a cache was altered and only then declared off limits.
        try:
            self._conn, newer = _open_store(self.path, SCHEMA_VERSION)
        except StoreUnreadableError as exc:
            raise StoreUnreadableError(
                _UNREADABLE_STORE.format(
                    path=self.path, reason=exc.reason,
                    remedy=unreadable_remedy(exc, "sync"),
                ),
                reason=exc.reason, damaged=exc.damaged,
            ) from exc
        if newer:
            # A build that knows more has written this file. Reading its
            # rows is one thing; rewriting them to a shape this code
            # invented is another, and neither migration below is worth
            # the risk of mangling a format it cannot read. Nor is an
            # ordinary sync: see :meth:`bind_principal`.
            self.refuses_writes = _NEWER_SCHEMA_REFUSAL.format(path=self.path)
            logger.debug(
                "left %s alone: it was written by a newer Worsaga", self.path,
            )
            return
        try:
            # Still inside the transaction that read the marker.
            for statement in _statements(_SCHEMA):
                self._conn.execute(statement)
            self._conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                ("schema_version", str(SCHEMA_VERSION)),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            _abandon(self._conn)
            raise
        if self._scrub_stored_feedback():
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
            # After the scrub, which writes plain digests in place of the
            # text it removes; independent of the keying of rows by
            # account, which moves rows without reading what is in them.
            self._key_stored_digests()
        else:
            logger.debug(
                "deferred the keying migration for %s until the stored-"
                "feedback scrub lands", self.path,
            )

    @classmethod
    def open_for_removal(cls, path: str | Path) -> CacheStore:
        """Open an existing cache to delete rows from it, and do nothing else.

        For ``worsaga purge``. The ordinary constructor creates the schema
        and runs the one-time migrations, and those can delete or re-key
        rows of accounts the purge was told to keep; this opens the file
        as it is (see :func:`_open_for_removal`). ``refuses_writes`` is set
        for a cache a newer Worsaga wrote, as it is by the constructor.
        """
        store = cls.__new__(cls)
        store.path = Path(path)
        store.refuses_writes = None
        try:
            store._conn, newer = _open_for_removal(store.path, SCHEMA_VERSION)
        except StoreUnreadableError as exc:
            raise StoreUnreadableError(
                _UNREADABLE_STORE.format(
                    path=store.path, reason=exc.reason,
                    remedy=unreadable_remedy(exc, "sync"),
                ),
                reason=exc.reason, damaged=exc.damaged,
            ) from exc
        if newer:
            store.refuses_writes = _NEWER_SCHEMA_REFUSAL.format(path=store.path)
        return store

    def __enter__(self) -> CacheStore:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self) -> None:
        # Closed whether or not the rollback works: a failed ROLLBACK
        # (a disk that has gone away) used to leave the connection open,
        # holding its lock on the file. SQLite rolls back an unfinished
        # transaction when the connection closes in any case, and the
        # rollback's own error still reaches the caller.
        try:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
        finally:
            self._conn.close()

    # ── Transactions ──────────────────────────────────────────────

    @_mutates
    def begin_immediate(self) -> None:
        """Open a write transaction now, blocking other writers.

        Refused on a cache a newer Worsaga wrote, like every other call
        that exists only to write: a write lock on a file this build will
        not write into holds up the build that can.

        The pass that keys feedback digests stored before there was a key
        is tried again first, if it was put off when the store opened (a
        busy lock, say): a grade change recorded in this transaction takes
        its "before" side from a stored row, and that row is keyed by
        then, like the "after" side this build computes.
        """
        done = self._meta_version(FEEDBACK_KEYED_META_KEY)
        if done is None or done < FEEDBACK_KEYED_VERSION:
            self._key_stored_digests()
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
                items, item_drops = self._scrub_feedback_from_items(scrubbed)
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

    def _stored_text_codec(self) -> str:
        """Return the Python codec for the encoding this file stores text in.

        A column read as bytes comes back in the database's own encoding,
        which is UTF-8 for every file Worsaga creates and is still asked
        rather than assumed: a file something else created as UTF-16
        would otherwise have every one of its rows fail to decode, and a
        row that fails to decode is a row the scrub deletes.

        Which is also why there is no fallback. If the question cannot be
        asked, or the answer is not an encoding this build knows, this
        raises and the scrub is deferred whole: guessing UTF-8 for a
        UTF-16 file would delete every grade row in it as unreadable.
        """
        row = self._conn.execute("PRAGMA encoding").fetchone()
        name = str(row[0]) if row else ""
        if name not in _SQLITE_TEXT_CODECS:
            raise sqlite3.DatabaseError(
                f"the file's text encoding could not be established ({name!r})"
            )
        return _SQLITE_TEXT_CODECS[name]

    def _decode_row(self, stored: Any, codec: str = "utf-8") -> Any:
        """Return one stored JSON column, or :data:`_UNREADABLE`.

        ``RecursionError`` is caught alongside the parse errors because
        deeply nested JSON raises it rather than a ``ValueError``, and one
        pathological row must cost that row, not the migration.

        The sentinel rather than ``None`` because the difference decides
        whether a row is destroyed, and ``None`` is a value JSON can
        legitimately produce: a column holding ``null`` parses perfectly
        and must not be mistaken for one that does not parse at all.

        *stored* arrives as bytes in the file's own text encoding
        (*codec*, from :meth:`_stored_text_codec`): both scrub queries
        read their JSON column as a BLOB. SQLite hands a TEXT column to
        Python already decoded, and one that is not valid text — a
        damaged file, or a row something else wrote — raises from the
        fetch itself, before any row can be judged on its own. That
        rolled the whole scrub back on every open for the sake of one row
        it would have deleted. Decoded here instead, such a row is simply
        unreadable.
        """
        try:
            if isinstance(stored, bytes):
                # Strictly: bytes that are not text in the file's own
                # encoding are a column that will not parse, like any
                # other.
                stored = stored.decode(codec)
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

    def _scrub_feedback_from_items(
        self, previous: int | None = None,
    ) -> tuple[int, int]:
        """Scrub cached grade payloads; returns ``(rewritten, deleted)``.

        Only the ``grades`` category, only rows that actually carry a
        ``feedback`` key, and only the payload and the fingerprint: the
        timestamps are left alone because nothing about the item changed
        in Moodle.

        **Words a sync was asked to keep stay.** *previous* is the
        revision of the scrub this file has already had, if any. Every
        revision took the words out of every readable row it could, and
        from then on a sync stores them only when the user asked it to
        (``--store-feedback``, ``WORSAGA_SYNC_STORE_FEEDBACK``), in a row
        whose fingerprint is tagged with the digest's shape (version 2 or
        later), which no earlier Worsaga wrote. So after a scrub, such a
        row carrying feedback holds exactly what the user chose to keep,
        and rerunning the scrub to reach the rows an earlier revision
        skipped is no reason to take it: for a course the user has left
        no sync would ever bring the words back. Unreadable rows still go,
        and so do the words in a row of an older shape, which only a
        revision that could not rewrite it left there.

        **A row that cannot be read or rewritten is deleted.** Revision 1
        skipped it, on the reasoning that the next sync overwrites it.
        That is not true precisely where it matters. A grade row for a
        course the user has left is never fetched again, so no later
        sync ever comes to overwrite it, and its bytes — an instructor's
        words, in a payload that merely fails to *parse* — sit in the
        file indefinitely. Deleting it is not free: no query can show a
        row it cannot decode, but :meth:`get_items` still lists its key
        and fingerprint, and that is what the sync compares. With the row
        gone, the next sync of a course the user still takes finds the
        grade with nothing before it and reports it as updated although
        nothing changed. One repeated report is the price of the words
        actually going. A scrubbed payload that will not re-encode is
        the same case for the same reason: the words are in there and
        cannot be written back out without them.

        **A payload that decodes cleanly and carries no feedback is never
        deleted, whatever shape it is.** "Unreadable" has to mean
        unreadable, not unfamiliar. A list, a string, a number, a JSON
        ``null`` — none of them can carry a ``feedback`` key, so there is
        nothing here to remove and no privacy argument for removing it,
        and a shape this build does not recognise is as likely to be a
        later Worsaga's as it is to be corruption. Destroying somebody's
        rows to tidy up a format disagreement is not a trade this
        migration gets to make.

        That leaves exactly one readable row this method deletes: one
        that *does* carry feedback and cannot be scrubbed and written
        back — its feedback will not hash, or what is left will not
        encode (:meth:`_scrubbed_grade_row`). It decoded, so it is not
        "unreadable"; it is deleted for the same reason an unreadable
        row is, which is that the words are in it and there is no way to
        keep the row without keeping them.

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
            "SELECT site, item_key, fingerprint, CAST(payload AS BLOB)"
            " FROM items WHERE category = 'grades'"
        ).fetchall()
        codec = self._stored_text_codec()
        rewritten = deleted = 0
        for site, item_key, fingerprint, stored in rows:
            payload = self._decode_row(stored, codec)
            if payload is _UNREADABLE:
                self._delete_item(site, item_key)
                deleted += 1
                continue
            if not isinstance(payload, dict) or "feedback" not in payload:
                # Readable, and carrying no feedback field — whether that
                # is an ordinary grade row that never had one or a shape
                # this build has never seen. Either way, nothing to do.
                continue
            version = fingerprint_version(fingerprint)
            if previous is not None and previous >= 1 and (
                version is not None
                and version >= UNKEYED_GRADE_FINGERPRINT_VERSION
            ):
                # Written after an earlier scrub, by a sync told to keep
                # the words (see above). Only then: where that scrub never
                # landed - put off, and not run again before this upgrade -
                # nothing says the words were chosen, and they go too.
                continue
            replacement = self._scrubbed_grade_row(fingerprint, payload)
            if replacement is None:
                # The words are in there and cannot be written back out
                # without them. Removing the row is the only way to
                # remove the text.
                self._delete_item(site, item_key)
                deleted += 1
                continue
            self._conn.execute(
                "UPDATE items SET payload = ?, fingerprint = ?"
                " WHERE site = ? AND category = 'grades' AND item_key = ?",
                (*replacement, site, item_key),
            )
            rewritten += 1
        return rewritten, deleted

    def _scrubbed_grade_row(
        self, fingerprint: Any, payload: dict[str, Any],
    ) -> tuple[str, Any] | None:
        """Return ``(payload, fingerprint)`` to store for one grade row.

        ``None`` when the row cannot be turned into one. A payload can
        decode cleanly and still be impossible to process: feedback
        holding a lone surrogate, which JSON reads without complaint, used
        to raise out of the hash, past the encoder's guard and into the
        handler that rolls the whole scrub back. One such row then failed
        the scrub on every open, forever, and held the keying migration
        behind it. A row that cannot be processed is in the same position
        as a row that cannot be read — its text is there and cannot be
        written back out without it — so it gets the same answer.

        "Cannot be processed" means exactly what "cannot be read" means
        in :meth:`_decode_row`: the errors a value of the wrong shape
        raises. Anything else — memory, a fault nobody foresaw — is not a
        verdict on this row, and still rolls the whole scrub back to be
        tried again, because deleting grades over a failure that had
        nothing to do with them is the wrong direction to be wrong in.
        Only computation happens here, never a statement, so a database
        fault cannot be mistaken for a bad row either.
        """
        try:
            version = fingerprint_version(fingerprint)
            if version is not None and version >= GRADE_FINGERPRINT_VERSION:
                # Written with the key (a sync asked to keep the words),
                # so its digest is the keyed one already, and the keying
                # pass will not look at this row again. Only the words go:
                # digesting them afresh here would put a plain digest back
                # for good.
                kept = {
                    field: value for field, value in payload.items()
                    if field != "feedback"
                }
                text = self._encode_row(kept)
                return None if text is None else (text, fingerprint)
            faithful = fingerprint == legacy_grade_fingerprint(payload)
            scrubbed = scrub_feedback(payload)
            text = self._encode_row(scrubbed)
            if text is None:
                return None
            # The shape that goes with the plain digest the scrub writes,
            # which the keying pass right after it turns into the current
            # one (:meth:`_key_stored_digests`).
            return text, (
                unkeyed_grade_fingerprint(scrubbed) if faithful else fingerprint
            )
        except (TypeError, ValueError, RecursionError) as exc:
            logger.debug(
                "deleting a grade row that could not be scrubbed: %s", exc,
            )
            return None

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
            "SELECT id, CAST(detail AS BLOB) FROM changes"
            " WHERE category = 'grades' OR kind = 'grade_updated'"
        ).fetchall()
        codec = self._stored_text_codec()
        rewritten = deleted = 0
        for row_id, stored in rows:
            detail = self._decode_row(stored, codec)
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
            try:
                for side in ("before", "after"):
                    view = scrubbed.get(side)
                    if isinstance(view, dict) and "feedback" in view:
                        touched = True
                        scrubbed[side] = scrub_feedback(view)
                text = self._encode_row(scrubbed) if touched else None
            except (TypeError, ValueError, RecursionError) as exc:
                # Carries feedback and cannot be processed: the same case
                # as a detail that will not re-encode, and the same
                # answer. See :meth:`_scrubbed_grade_row`.
                logger.debug(
                    "deleting a change event that could not be scrubbed: %s",
                    exc,
                )
                text = None
            if not touched:
                continue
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

    def _feedback_scrubbed(self) -> bool:
        """Whether the stored-feedback scrub is recorded as having landed."""
        scrubbed = self._meta_version(FEEDBACK_SCRUB_META_KEY)
        return scrubbed is not None and scrubbed >= FEEDBACK_SCRUB_VERSION

    def _key_stored_digests(self) -> None:
        """Key the feedback digests an earlier Worsaga stored plain, once.

        Until the digest was keyed, ``feedback_hash`` was a plain SHA-256
        of the instructor's words, and so was every grade fingerprint
        computed over it: anyone able to read this file could confirm a
        guessed comment, and see which grades share one. Those values sit
        in three places, and all three are converted here, in one
        transaction with the marker that records it:

        - grade rows, whose digest is keyed in place, and whose
          fingerprint becomes the current shape when it can be proved to
          have been computed from that very payload — which is what lets
          the next sync compare exactly, so an untouched grade reports
          nothing and a feedback-only edit made across the upgrade is
          reported once (see :func:`worsaga.grademeta.rekey_grade_row`);
        - every older fingerprint that is a digest over the grade, which
          becomes its own HMAC and keeps its older shape;
        - recorded change events, whose before/after digests are keyed
          with the same key, so each still shows whether the feedback
          changed.

        A row no sync will ever fetch again (a course the user has left)
        is converted with everything else, which is why this runs here
        and not as the next sync meets each row.

        Rows filed under the demo site are keyed with demo mode's own
        public key, so a demo store never reaches for the real one; every
        other row with this installation's key — which is only ever
        *read* here, never made. Opening a cache is something every read
        does (``changes``, a search, the MCP server), and none of them may
        write into the configuration directory or the credential store;
        the key is made by a sync, which opens the cache after it has made
        one. The keys are had before the write lock is taken. With no key
        yet, or one that cannot be had — a credential store that cannot be
        reached — the whole pass is deferred to a later open, logged at
        debug level: the store stays usable, the digests stay as they were
        and confirm nothing new, and a sync in the meantime treats an
        unkeyed row as an older shape, judged on the fields that did not
        change meaning. Nothing here may stop a cache from opening.

        The stored-feedback scrub comes first, whoever asks for this pass,
        and it is put off too until that has landed: the scrub writes the
        plain digest of each text it takes out, and a pass recorded done
        before then would leave those plain for good.
        """
        try:
            done = self._meta_version(FEEDBACK_KEYED_META_KEY)
            if done is not None and done >= FEEDBACK_KEYED_VERSION:
                return
            if not self._feedback_scrubbed():
                logger.debug(
                    "deferred keying the stored feedback digests in %s until "
                    "the stored-feedback scrub lands", self.path,
                )
                return
            pending = self._unkeyed_digests()
        except Exception as exc:
            logger.debug("deferred keying the stored feedback digests: %s", exc)
            return
        keys: dict[bool, bytes] = {}

        def key_for(site: str) -> bytes:
            demo = _is_demo_scope(site)
            if demo not in keys:
                key = DEMO_FEEDBACK_KEY if demo else load_feedback_key(create=False)
                if key is None:
                    raise LookupError("no feedback key has been made yet")
                keys[demo] = key
            return keys[demo]

        rows = events = 0
        try:
            for _, _, site, _, _ in pending:
                key_for(site)
            self._conn.execute("BEGIN IMMEDIATE")
            done = self._meta_version(FEEDBACK_KEYED_META_KEY)
            if (
                done is not None and done >= FEEDBACK_KEYED_VERSION
            ) or not self._feedback_scrubbed():
                self._conn.execute("COMMIT")
                return
            # Looked at again under the lock: another process may have
            # written rows since, and what is converted is what is there.
            for kind, ident, site, fingerprint, value in self._unkeyed_digests():
                key = key_for(site)
                if kind == "change":
                    keyed = rekey_change_detail(value, key)
                    # None is "nothing to key", never a detail to store.
                    text = None if keyed is None else self._encode_row(keyed)
                    if text is None:
                        continue
                    self._conn.execute(
                        "UPDATE changes SET detail = ? WHERE id = ?",
                        (text, ident),
                    )
                    events += 1
                    continue
                rekeyed = rekey_grade_row(fingerprint, value, key)
                if rekeyed is None:
                    continue
                text = self._encode_row(rekeyed[0])
                if text is None:
                    continue
                self._conn.execute(
                    "UPDATE items SET payload = ?, fingerprint = ?"
                    " WHERE site = ? AND category = 'grades' AND item_key = ?",
                    (text, rekeyed[1], site, ident),
                )
                rows += 1
            # Every event there is now keyed, and every later one is
            # recorded keyed: none is left for a repeated pass to convert.
            self._set_meta(FEEDBACK_UNKEYED_THROUGH_META_KEY, 0)
            self._set_meta(FEEDBACK_KEYED_META_KEY, FEEDBACK_KEYED_VERSION)
            self._conn.execute("COMMIT")
        except Exception as exc:
            # Broad for the reason the scrub gives: nothing a pathological
            # row raises, and no credential store that will not answer,
            # may abort the constructor with a transaction still open.
            logger.debug("deferred keying the stored feedback digests: %s", exc)
            self._rollback_quietly()
            return
        if rows or events:
            logger.debug(
                "keyed the stored feedback digests of %d grade rows and %d "
                "change events in %s", rows, events, self.path,
            )

    def _unkeyed_digests(self) -> list[tuple[str, Any, str, Any, Any]]:
        """Return what :meth:`_key_stored_digests` has to convert.

        ``(kind, id, site, fingerprint, value)``: ``item`` rows by item
        key, with their decoded payload, and ``change`` events by row id,
        with their decoded detail. A grade row whose fingerprint is the
        current shape is keyed already, and one tagged with a later
        version is a newer Worsaga's; a value that will not decode is
        left alone, as there is nothing in it this pass can read. Read as
        bytes, for the reason :meth:`_decode_row` gives: one column that
        is not valid text must cost that row, not the pass.
        """
        codec = self._stored_text_codec()

        def decoded(stored: Any) -> Any:
            try:
                return _decoded(bytes(stored).decode(codec))
            except (TypeError, ValueError):
                return None

        found: list[tuple[str, Any, str, Any, Any]] = []
        for site, item_key, fingerprint, stored in self._conn.execute(
            "SELECT site, item_key, fingerprint, CAST(payload AS BLOB)"
            " FROM items WHERE category = 'grades'"
        ).fetchall():
            payload = decoded(stored)
            if not isinstance(payload, dict):
                continue
            version = fingerprint_version(fingerprint)
            if version is not None and version >= GRADE_FINGERPRINT_VERSION:
                continue
            if version is None and not payload.get("feedback_hash"):
                continue
            found.append(("item", item_key, site, fingerprint, payload))
        query = (
            "SELECT id, site, CAST(detail AS BLOB) FROM changes"
            " WHERE (category = 'grades' OR kind = 'grade_updated')"
        )
        params: tuple[Any, ...] = ()
        through = self._meta_version(FEEDBACK_UNKEYED_THROUGH_META_KEY)
        if through is not None:
            # Recorded since by this build, and keyed already.
            query += " AND id <= ?"
            params = (through,)
        for row_id, site, stored in self._conn.execute(query, params).fetchall():
            detail = decoded(stored)
            if not isinstance(detail, dict):
                continue
            if any(
                isinstance(view, dict)
                and isinstance(view.get("feedback_hash"), str)
                and view["feedback_hash"]
                for view in (detail.get("before"), detail.get("after"))
            ):
                found.append(("change", row_id, site, None, detail))
        return found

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

    @_reads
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
        return _known_scopes(self._conn)

    @_reads
    def _read_candidates(self) -> set[str]:
        """Return the scopes an offline read has to choose between.

        See :func:`_offline_candidates`: while the keying pass is still
        waiting, an account whose rows sit under a stamped legacy key
        counts, though nothing can be read from it until they are moved.
        Keys, stamps and the migration's state come from one moment of
        the store (:func:`_read_snapshot`).
        """
        return _offline_candidates(
            *_read_snapshot(self._conn, _SCOPED_TABLES),
        )

    def scopes_for(self, site: str) -> list[str]:
        """Return the accounts' scopes this cache holds for *site*."""
        return scopes_for_origin(self._read_candidates(), site)

    def read_scope(self, site: str, principal: int | None = None) -> str | None:
        """Return the scope an offline read of *site* should look in.

        See :func:`worsaga.principal.resolve_read_scope` for the rule.
        """
        return resolve_read_scope(self._read_candidates(), site, principal)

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

    @_mutates
    def purge_scope(self, scope: str) -> int:
        """Delete every row and the stamp under *scope*; returns the count.

        This is the "log out of this account" operation, and it is exactly
        as narrow as that: rows under any other scope — another account on
        the same Moodle, the same account on another one — are untouched,
        because they are keyed differently and this deletes by key.

        One thing does go with it: rows still under a legacy key that the
        store's own stamp attributes to this same account
        (:func:`_attributable_legacy_keys`). While the keying migration
        is deferred those are this account's rows that have simply not
        been moved yet, and left behind they would be filed under the
        scope the moment the migration ran — an account purged and then
        put back. Found and deleted inside the same transaction, so the
        migration cannot land between the two.

        Refused on a cache a newer Worsaga wrote. Deleting by a key this
        build constructed assumes the key still means what it meant, which
        is the one assumption that store has withdrawn.
        """
        removed = 0
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            keys = [scope, *_attributable_legacy_keys(
                _principal_stamps(self._conn), scope,
            )]
            for key in keys:
                for table in _SCOPED_TABLES:
                    cursor = self._conn.execute(
                        f"DELETE FROM {table} WHERE site = ?", (key,),
                    )
                    removed += max(0, cursor.rowcount)
                # The account's stamp, and its record of the courses it is
                # no longer enrolled in: a course list is that account's
                # data as much as its rows are.
                self._conn.execute(
                    "DELETE FROM meta WHERE key IN (?, ?)",
                    (principal_meta_key(key), UNENROLLED_META_PREFIX + key),
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._rollback_quietly()
            raise
        return removed

    @_reads
    def row_counts(self) -> list[dict[str, Any]]:
        """Count what this cache holds for each account. See :func:`_row_counts`."""
        return _row_counts(self._conn, _SCOPED_TABLES)

    @_mutates
    def purge_unattributable(self) -> int:
        """Delete the rows under every key no account stamp gives to anybody.

        Returns the count. These are the quarantined rows: written before
        per-account keying, under a bare site key, with nothing in the
        store to say whose they were. No query reads them, so the only
        thing removing them costs is the possibility of ever finding out.

        A legacy key that *does* carry a stamp is somebody's — that
        account's rows waiting to be re-keyed while the migration is
        deferred — and is left for :meth:`purge_scope` on that account.
        Deleting it here would be removing one account's data on another
        account's say-so, which is the thing the keying exists to stop.
        """
        removed = 0
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            stamps = _principal_stamps(self._conn)
            for key in sorted(_known_scopes(self._conn)):
                if is_scoped_key(key) or stamps.get(key) is not None:
                    continue
                for table in _SCOPED_TABLES:
                    cursor = self._conn.execute(
                        f"DELETE FROM {table} WHERE site = ?", (key,),
                    )
                    removed += max(0, cursor.rowcount)
                # A stamp that names nobody (not a number) goes with the
                # rows it failed to attribute, and so would any other
                # record kept under the same key.
                self._conn.execute(
                    "DELETE FROM meta WHERE key IN (?, ?)",
                    (principal_meta_key(key), UNENROLLED_META_PREFIX + key),
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._rollback_quietly()
            raise
        return removed

    @_mutates
    def vacuum(self) -> None:
        """Rebuild the file so pages a purge freed are given back.

        Best-effort space reclamation and nothing more. ``secure_delete``
        already zeroes freed content as it is deleted; this returns the
        emptied pages to the filesystem. Neither is secure erasure: what
        the filesystem, a snapshot or a backup kept of the old file is
        out of SQLite's reach. Raises ``sqlite3.Error`` when the rebuild
        cannot run (another connection is using the file, or the disk is
        full), and the rows are gone either way.
        """
        self._conn.execute("VACUUM")

    @_mutates
    def scrub_keys(self, scope: str) -> int:
        """Move the rows under *scope* to the key they are written by now.

        Returns how many keys were rewritten. Two things an earlier
        Worsaga left in a key are taken out: a credential, and the
        revision number in a file's link (:func:`without_link_revision`).
        Writing a key now passes it
        through :func:`sanitize_key`, but a row an earlier Worsaga stored
        is still under whatever its key held, and the next sync — which
        looks the item up by its sanitized key — would not find it: the
        item would be announced as new and the old row, credential and
        all, would stay in the file for good. So the sync calls this
        first, inside its own transaction, and the row moves to the key
        it would be written under today.

        Every key is read and nearly none is touched: a key that holds
        nothing is byte-identical after sanitizing and is skipped, which
        is every key in an ordinary cache. Several rows can belong under
        one key: a file saved again left a row for each revision, and an
        older installation that syncs in between adds its own. The one
        seen last is the one that stays, whichever key it is under.
        """
        def current(category: str, stored: str) -> str:
            return (
                current_file_key(stored) if category == "files"
                else sanitize_key(stored)
            )

        moved: set[tuple[str, str]] = set()
        taken: set[tuple[str, str]] = set()
        stale: list[tuple[str, str, str]] = []
        renamed: list[tuple[str, str, str, str]] = []
        for category, stored in self._conn.execute(
            "SELECT category, item_key FROM items WHERE site = ?"
            " ORDER BY last_seen_at DESC, updated_at DESC, rowid DESC",
            (scope,),
        ).fetchall():
            clean = current(category, stored)
            if clean != stored:
                moved.add((category, stored))
            if (category, clean) in taken:
                stale.append((scope, category, stored))
                continue
            taken.add((category, clean))
            if clean != stored:
                renamed.append((clean, scope, category, stored))
        where = " WHERE site = ? AND category = ? AND item_key = ?"
        self._conn.executemany("DELETE FROM items" + where, stale)
        self._conn.executemany("UPDATE items SET item_key = ?" + where, renamed)

        # By row, in one pass: this table has no index on the key, and
        # looking each one up in it took seconds on a full cache.
        rows = self._conn.execute(
            "SELECT rowid, category, item_key FROM changes WHERE site = ?",
            (scope,),
        ).fetchall()
        keys = {
            pair: current(*pair)
            for pair in {(category, stored) for _, category, stored in rows}
        }
        moved.update(pair for pair, clean in keys.items() if clean != pair[1])
        self._conn.executemany(
            "UPDATE changes SET item_key = ? WHERE rowid = ?",
            [
                (keys[category, stored], rowid)
                for rowid, category, stored in rows
                if keys[category, stored] != stored
            ],
        )
        return len(moved)

    # ── Account binding ───────────────────────────────────────────

    @_reads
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

    @_reads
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
        is where the second half of the version guard lands. That guard
        (:func:`_open_store`) already stands both migrations down against
        such a file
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

    @_reads
    def get_items(self, scope: str, category: str) -> dict[str, dict[str, Any]]:
        """Return cached items as ``{item_key: {fingerprint, payload}}``.

        A payload that will not decode comes back as ``None`` rather than
        raising. The row is still listed, because the sync diffs against
        this map and a row left out would be announced as a brand-new
        item; one unreadable payload must cost that row its "before"
        view, not every category its sync. The next sync of the item
        overwrites it. A payload that decodes is returned whatever shape
        it is.

        Keys go through :func:`sanitize_key` on the way out, as they do
        in the replay. In a cache a sync has written to that changes
        nothing (:meth:`scrub_keys` has already moved them), but a cache
        this build may only read — one a newer Worsaga wrote — can still
        hold a key exactly as an older one stored it, and a caller that
        prints what it is handed must not print that. Where a row under
        the raw key and a row under its clean key both exist, the clean
        one is returned: it is the one a sync wrote most recently.
        """
        rows = self._conn.execute(
            "SELECT item_key, fingerprint, payload FROM items "
            "WHERE site = ? AND category = ?",
            (scope, category),
        ).fetchall()
        items: dict[str, dict[str, Any]] = {}
        clean_rows: set[str] = set()
        for stored, fingerprint, payload in rows:
            key = sanitize_key(stored)
            if key in clean_rows:
                continue
            if key == stored:
                clean_rows.add(key)
            items[key] = {
                "fingerprint": fingerprint, "payload": _decoded(payload),
            }
        return items

    @_mutates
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
        """Insert or refresh one cached item.

        The payload **and the key** are sanitized here. The key is built
        from names a server chose, so it can carry a credential as easily
        as a payload string can; see :func:`sanitize_key`.
        """
        now = int(time.time()) if now is None else int(now)
        item_key = sanitize_key(item_key)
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

    @_reads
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

        A stored coverage that will not decode, or is not a list of
        course ids, is reported as an empty one: no course is known to
        have been covered. The sync then adopts what it finds quietly
        instead of announcing it, which is the direction every other
        "cannot tell" in the diff already takes, and the run rewrites the
        value on its way out. See :func:`_stored_coverage`.
        """
        # As the bytes they are: SQLite fails the row over text that is not
        # UTF-8, which is one more thing a damaged file can hold.
        row = self._conn.execute(
            "SELECT CAST(last_synced_at AS BLOB), CAST(scope AS BLOB)"
            " FROM category_syncs WHERE site = ? AND category = ?",
            (scope, category),
        ).fetchone()
        if row is None:
            return None
        last_synced_at, coverage_text = row
        return {
            "last_synced_at": _stored_time(last_synced_at),
            "coverage": _stored_coverage(coverage_text),
        }

    @_mutates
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

    @_mutates
    def record_change(
        self,
        scope: str,
        category: str,
        item_key: str,
        change: dict[str, Any],
        *,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Persist one change event (detail and key are sanitized here).

        Returns the event as it was stored. A sync reports that value and
        not the one it passed in: what is left out or redacted here would
        otherwise be in the live result and missing from every replay of
        the same event.
        """
        now = int(time.time()) if now is None else int(now)
        item_key = sanitize_key(item_key)
        done = self._meta_version(FEEDBACK_KEYED_META_KEY)
        if done is None or done < FEEDBACK_KEYED_VERSION:
            # The pass that keys older digests has not run here yet, and
            # this event's are keyed already: say where the older ones
            # end, once, so that the pass leaves this one alone.
            self._conn.execute(
                "INSERT OR IGNORE INTO meta (key, value)"
                " SELECT ?, COALESCE(MAX(id), 0) FROM changes",
                (FEEDBACK_UNKEYED_THROUGH_META_KEY,),
            )
            change = self._without_plain_before(scope, category, item_key, change)
        stored = sanitize_payload(change)
        detail = json.dumps(stored, sort_keys=True, default=str)
        self._conn.execute(
            "INSERT INTO changes (site, category, item_key, kind, detail,"
            " detected_at) VALUES (?, ?, ?, ?, ?, ?)",
            (scope, category, item_key, str(change.get("kind", "")), detail, now),
        )
        return stored

    def _without_plain_before(
        self, scope: str, category: str, item_key: str, change: dict[str, Any],
    ) -> dict[str, Any]:
        """A change recorded while older digests wait to be keyed, without a plain one.

        Its "after" side was computed by this build, with the key. Its
        "before" side is the stored row's, recorded before the row is
        replaced, and is a plain digest while that row's fingerprint is an
        older shape. The keying pass leaves events recorded from here on
        alone, so as not to key the "after" side twice, so a plain digest
        kept here would stay plain for good: it is left out instead. The
        event still says what else changed.
        """
        before = change.get("before")
        if not (isinstance(before, dict) and before.get("feedback_hash")):
            return change
        row = self._conn.execute(
            "SELECT fingerprint FROM items"
            " WHERE site = ? AND category = ? AND item_key = ?",
            (scope, category, item_key),
        ).fetchone()
        version = fingerprint_version(row[0]) if row is not None else None
        if version is not None and version >= GRADE_FINGERPRINT_VERSION:
            return change
        return {
            **change,
            "before": {
                field: value for field, value in before.items()
                if field != "feedback_hash"
            },
        }

    @_reads
    def get_changes(
        self,
        scope: str,
        *,
        since_ts: int | None = None,
        category: str | None = None,
        categories: tuple[str, ...] | frozenset[str] | None = None,
        limit: int = 500,
        hide: Callable[[Any, Any], bool] | None = None,
    ) -> list[dict[str, Any]]:
        """Return recorded change events, newest first.

        *hide*, when given, is asked about each event's course id and
        short name (see :func:`course_matcher`), and an event it answers
        yes for is left out the way an undecodable one is: before it can
        take a place in *limit*.

        *categories*, when given, is the complete set of categories the
        caller may be shown, and it is part of the query rather than a
        pass over its result. Rows outside it are never selected, so they
        cannot use up *limit*: filtering the page afterwards would let a
        run of withheld rows fill it and return little or nothing while
        permitted rows sat just beyond the cut. An empty set selects
        nothing, and ``None`` (the default) withholds nothing. *category*
        narrows within it.

        A stored detail that will not decode, that decodes to something
        other than an event, or whose event will not encode as UTF-8 (see
        :func:`_replayable`) is left out: there is no event in it to
        replay, and one such row must not take the whole history down
        with it. Nor does it count towards *limit*, which is a number of
        events and not of rows: the read goes on past it until that many
        events are in hand or the rows run out, so the newest row being
        unusable cannot turn "the latest event" into an empty answer.
        The key is passed through :func:`sanitize_key` on the way out as
        well as on the way in, so a row written before keys were scrubbed
        is not replayed with whatever its key held.

        The three columns are fetched as bytes and made into text here.
        SQLite hands a TEXT value back by decoding it, and one that is
        not valid UTF-8 fails that conversion while the row is being
        fetched - which is before this method has the row to skip, so a
        single such value ended the read for every event behind it.
        """
        wanted = max(1, int(limit))
        results: list[dict[str, Any]] = []
        # The read stops at the last event needed, and the cursor is let
        # go then: an unfinished SELECT keeps its read lock until it is.
        with contextlib.closing(self._recorded_events(
            scope, since_ts=since_ts, category=category, categories=categories,
        )) as events:
            for change in events:
                if hide is not None and hide(
                    change.get("course_id"), change.get("course_shortname"),
                ):
                    continue
                results.append(change)
                if len(results) >= wanted:
                    break
        return results

    @_reads
    def count_changes(
        self,
        scope: str,
        *,
        since_ts: int | None = None,
        category: str | None = None,
        only: Callable[[Any, Any], bool],
    ) -> int:
        """Count the recorded change events *only* answers yes for.

        Every one there is, with no *limit*: the number of events about
        the courses :func:`course_matcher` describes that
        :meth:`get_changes` hides, which used to be worked out as the
        difference between two capped reads, each in an open of its own.
        Counted as :meth:`get_changes` reads them, so an event it would
        leave out as no event is not counted either.
        """
        with contextlib.closing(self._recorded_events(
            scope, since_ts=since_ts, category=category, categories=None,
        )) as events:
            return sum(
                1 for change in events
                if only(change.get("course_id"), change.get("course_shortname"))
            )

    def _recorded_events(
        self,
        scope: str,
        *,
        since_ts: int | None,
        category: str | None,
        categories: tuple[str, ...] | frozenset[str] | None,
    ) -> Iterator[dict[str, Any]]:
        """Yield *scope*'s change events newest first, as :meth:`get_changes` reads them."""
        query = (
            "SELECT CAST(category AS BLOB), CAST(item_key AS BLOB),"
            " CAST(detail AS BLOB) FROM changes WHERE site = ?"
        )
        params: list[Any] = [scope]
        if since_ts is not None:
            query += " AND detected_at >= ?"
            params.append(int(since_ts))
        if category:
            query += " AND category = ?"
            params.append(category)
        if categories is not None:
            permitted = sorted({str(name) for name in categories})
            if not permitted:
                return
            query += f" AND category IN ({', '.join('?' for _ in permitted)})"
            params.extend(permitted)
        # No LIMIT in the statement: how many rows it takes to find *limit*
        # events is not known until they have been decoded.
        query += " ORDER BY detected_at DESC, id DESC"
        cursor = self._conn.execute(query, params)
        try:
            for stored_category, stored_key, detail in cursor:
                change = _replayable(detail)
                try:
                    row_category = stored_category.decode("utf-8")
                    item_key = stored_key.decode("utf-8")
                except (AttributeError, UnicodeDecodeError):
                    # A name or a key that is not text: no event either.
                    change = None
                if not isinstance(change, dict):
                    logger.debug("skipped a recorded change that is not an event")
                    continue
                change["category"] = row_category
                change["item_key"] = sanitize_key(item_key)
                yield change
        finally:
            cursor.close()

    # ── Sync runs ─────────────────────────────────────────────────

    @_mutates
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

    @_reads
    def last_sync_at(self, scope: str) -> int | None:
        row = self._conn.execute(
            "SELECT MAX(finished_at) FROM sync_runs WHERE site = ?", (scope,)
        ).fetchone()
        return int(row[0]) if row and row[0] is not None else None

    # ── Enrolment and retention ───────────────────────────────────
    #
    # Everything below works under one scope and is called by the sync
    # inside its own write transaction, after the diff, so the rows it
    # removes are never ones that run still had to read. Legacy keys are
    # never named here: quarantined rows go only through the purge.

    @_reads
    def unenrolled_courses(self, scope: str) -> dict[int, dict[str, Any]]:
        """Return the courses *scope*'s account is no longer enrolled in.

        ``{course_id: {"shortname", "since"}}``, *since* being when a sync
        first found the course missing from a complete course list.
        """
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?",
            (UNENROLLED_META_PREFIX + scope,),
        ).fetchone()
        return {} if row is None else parse_unenrolled(row[0])

    def _set_unenrolled(
        self, scope: str, marks: dict[int, dict[str, Any]],
    ) -> None:
        key = UNENROLLED_META_PREFIX + scope
        if marks:
            self._set_meta(key, encode_unenrolled(marks))
        else:
            self._conn.execute("DELETE FROM meta WHERE key = ?", (key,))

    def _item_courses(
        self,
        scope: str,
        course_of: Callable[[str, dict[str, Any]], tuple[Any, Any]],
        *,
        seen_before: int | None = None,
    ) -> list[tuple[int, str, bytes, int | None, str]]:
        """Return ``(rowid, category, key, course id, short name)`` per item.

        Every item row under *scope*, or only those last seen before
        *seen_before*; never what retention keeps of a forgotten one.
        The key and the payload are read as bytes, for the reason
        :meth:`get_changes` gives, and the row is named by its rowid: a
        key that is not text could not be bound back to find it. A row
        whose payload will not decode belongs to no known course.
        """
        query = (
            "SELECT rowid, category, CAST(item_key AS BLOB),"
            " CAST(payload AS BLOB) FROM items WHERE site = ?"
            " AND substr(category, 1, ?) != ?"
        )
        params: list[Any] = [
            scope, len(FORGOTTEN_CATEGORY_PREFIX), FORGOTTEN_CATEGORY_PREFIX,
        ]
        if seen_before is not None:
            query += " AND last_seen_at < ?"
            params.append(int(seen_before))
        found = []
        for rowid, category, key, payload in self._conn.execute(query, params):
            course_id, shortname = None, ""
            try:
                decoded = _decoded(bytes(payload).decode("utf-8"))
            except (TypeError, UnicodeDecodeError):
                decoded = None
            if isinstance(decoded, dict):
                try:
                    course_id, shortname = course_of(str(category), decoded)
                except (AttributeError, KeyError, TypeError, ValueError):
                    course_id, shortname = None, ""
            found.append((
                int(rowid), str(category), bytes(key or b""),
                course_id_of(course_id), str(shortname or ""),
            ))
        return found

    @_mutates
    def apply_enrolment(
        self,
        scope: str,
        enrolled: dict[int, str],
        *,
        now: int,
        course_of: Callable[[str, dict[str, Any]], tuple[Any, Any]],
    ) -> dict[str, list[dict[str, Any]]]:
        """Mark the courses that left *enrolled*, and unmark those back in it.

        *enrolled* is a **complete** course list (``{id: short name}``)
        the caller has just fetched; a partial or failed one must never
        reach here, because every course it leaves out is marked. A
        course is known to this store when an item row names it; one
        that is not in *enrolled* is marked as of *now*, and one already
        marked keeps the time it was first found missing. A marked course
        that is enrolled again is unmarked: its rows were never moved or
        copied, so it is restored as it was, not filed a second time.

        Returns ``{"unenrolled": [...], "restored": [...]}``, the courses
        this call marked and unmarked.
        """
        marks = self.unenrolled_courses(scope)
        restored = [
            {"course_id": course_id,
             "course_shortname": enrolled[course_id] or marks[course_id]["shortname"]}
            for course_id in sorted(marks) if course_id in enrolled
        ]
        for course in restored:
            del marks[course["course_id"]]
        known: dict[int, str] = {}
        for _, _, _, course_id, shortname in self._item_courses(scope, course_of):
            if course_id is not None and not known.get(course_id):
                known[course_id] = shortname
        lost = []
        for course_id in sorted(known):
            if course_id in enrolled or course_id in marks:
                continue
            marks[course_id] = {"shortname": known[course_id], "since": int(now)}
            lost.append({
                "course_id": course_id, "course_shortname": known[course_id],
                "since": int(now),
            })
        if lost or restored:
            self._set_unenrolled(scope, marks)
        return {"unenrolled": lost, "restored": restored}

    @_reads
    def forgotten_keys(self, scope: str, category: str) -> set[str]:
        """Return the digests retention kept of *category*'s removed items."""
        return {
            str(row[0]) for row in self._conn.execute(
                "SELECT item_key FROM items WHERE site = ? AND category = ?",
                (scope, FORGOTTEN_CATEGORY_PREFIX + category),
            ).fetchall()
        }

    @_mutates
    def drop_forgotten(self, scope: str, category: str, digest: str) -> None:
        """Forget that an item was forgotten: it is back."""
        self._conn.execute(
            "DELETE FROM items WHERE site = ? AND category = ? AND item_key = ?",
            (scope, FORGOTTEN_CATEGORY_PREFIX + category, digest),
        )

    def _forget(
        self, scope: str, rows: list[tuple[int, str, bytes]], now: int,
    ) -> int:
        """Replace each item row with the digest of its key; return the count.

        The payload, the fingerprint and the key itself go. What stays is
        the digest under ``forgotten:<category>`` with *now* as its
        time, which :meth:`prune_expired` removes one window later. Until
        then a sync that meets the key again adopts the item quietly
        instead of announcing something the account has seen before as
        new (see :func:`worsaga.sync.run_sync`).
        """
        for rowid, category, key in rows:
            self._conn.execute(
                "INSERT INTO items (site, category, item_key, fingerprint,"
                " payload, first_seen_at, last_seen_at, updated_at)"
                " VALUES (?, ?, ?, '', '{}', ?, ?, ?)"
                " ON CONFLICT (site, category, item_key) DO UPDATE SET"
                " last_seen_at = excluded.last_seen_at",
                (
                    scope, FORGOTTEN_CATEGORY_PREFIX + category,
                    forgotten_digest(key), now, now, now,
                ),
            )
            self._conn.execute("DELETE FROM items WHERE rowid = ?", (rowid,))
        return len(rows)

    def _delete_course_changes(
        self, scope: str, matches: Callable[[Any, Any], bool],
    ) -> int:
        """Delete *scope*'s recorded changes about the courses *matches* names."""
        doomed = []
        for change_id, detail in self._conn.execute(
            "SELECT id, CAST(detail AS BLOB) FROM changes WHERE site = ?",
            (scope,),
        ).fetchall():
            change = _replayable(detail)
            if change is not None and matches(
                change.get("course_id"), change.get("course_shortname"),
            ):
                doomed.append((change_id,))
        self._conn.executemany("DELETE FROM changes WHERE id = ?", doomed)
        return len(doomed)

    @_mutates
    def prune_expired(
        self,
        scope: str,
        *,
        now: int,
        changes_days: int,
        disappeared_days: int,
        keep_unenrolled: bool,
        covered: dict[str, Callable[[int | None], bool]],
        course_of: Callable[[str, dict[str, Any]], tuple[Any, Any]],
    ) -> dict[str, Any]:
        """Delete what has outlived its retention window under *scope*.

        Three windows, each ``0`` for "keep for ever":

        - **Recorded changes** older than *changes_days*, and the record of
          runs older than that, except the newest run, which is what
          "last synced" is read from. Neither is read by the diff.
        - **Disappeared items**: rows of a category in *covered* — the
          categories this run synced — last seen more than
          *disappeared_days* ago, so not seen by this run either. That is
          not enough on its own, because the diff reads every row of a
          category, not only the current ones: a row of a course this run
          did not read (a gradebook that failed, a course no longer in the
          enrolment) has not disappeared, it was not looked at. *covered*
          maps each category to whether a course id was read by this
          run; an item that names no id (a deadline) was. Rows of a course
          marked as unenrolled are left to the next rule.
        - **Unenrolled courses** marked more than *disappeared_days* ago:
          their items and their recorded changes, unless
          *keep_unenrolled*. The mark goes with them.

        A removed item leaves the digest of its key for one more
        *disappeared_days* (:meth:`_forget`), so that, should it come
        back, it is adopted rather than announced as new. Returns what
        was removed, by kind.
        """
        removed: dict[str, Any] = {
            "changes": 0, "sync_runs": 0, "disappeared_items": 0,
            "forgotten_keys": 0, "unenrolled_items": 0,
            "unenrolled_changes": 0, "unenrolled_courses": [],
        }
        now = int(now)
        if disappeared_days > 0:
            horizon = now - disappeared_days * _DAY
            marks = self.unenrolled_courses(scope)
            expired = {} if keep_unenrolled else {
                course_id: mark for course_id, mark in marks.items()
                if mark["since"] <= horizon
            }
            if expired:
                gone = course_matcher(expired)
                rows = [
                    (rowid, category, key)
                    for rowid, category, key, course_id, shortname
                    in self._item_courses(scope, course_of)
                    if gone(course_id, shortname)
                ]
                removed["unenrolled_items"] = self._forget(scope, rows, now)
                removed["unenrolled_changes"] = self._delete_course_changes(
                    scope, gone,
                )
                removed["unenrolled_courses"] = [
                    {"course_id": course_id,
                     "course_shortname": expired[course_id]["shortname"]}
                    for course_id in sorted(expired)
                ]
                for course_id in expired:
                    del marks[course_id]
                self._set_unenrolled(scope, marks)
            hidden = course_matcher(marks)
            stale = []
            for rowid, category, key, course_id, shortname in self._item_courses(
                scope, course_of, seen_before=horizon,
            ):
                read = covered.get(category)
                if read is None or hidden(course_id, shortname):
                    continue
                if course_id is None or read(course_id):
                    stale.append((rowid, category, key))
            removed["disappeared_items"] = self._forget(scope, stale, now)
            # Digests written just now carry *now*, so a digest goes one
            # window after the item it stands for did, never sooner.
            cursor = self._conn.execute(
                "DELETE FROM items WHERE site = ? AND substr(category, 1, ?) = ?"
                " AND last_seen_at < ?",
                (
                    scope, len(FORGOTTEN_CATEGORY_PREFIX),
                    FORGOTTEN_CATEGORY_PREFIX, horizon,
                ),
            )
            removed["forgotten_keys"] = max(0, cursor.rowcount)
        if changes_days > 0:
            horizon = now - changes_days * _DAY
            cursor = self._conn.execute(
                "DELETE FROM changes WHERE site = ? AND detected_at < ?",
                (scope, horizon),
            )
            removed["changes"] = max(0, cursor.rowcount)
            cursor = self._conn.execute(
                "DELETE FROM sync_runs WHERE site = ? AND finished_at < ?"
                " AND id != (SELECT id FROM sync_runs WHERE site = ?"
                " ORDER BY finished_at DESC, id DESC LIMIT 1)",
                (scope, horizon, scope),
            )
            removed["sync_runs"] = max(0, cursor.rowcount)
        return removed
