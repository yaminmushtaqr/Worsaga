"""Local full-text search index over extracted course material text.

The index lives in the platform-native user data directory
(``platformdirs.user_data_dir("worsaga")/search.db``), separate from the
metadata cache. It stores per-page extracted *text* from supported
course materials (PDF, PPTX, DOCX, TXT) in a SQLite FTS5 table so
``worsaga search-text`` and the MCP ``search_text`` tool can answer
content queries locally, with no network access.

Building the index (``build_text_index``) fetches files through the
authenticated client in memory — nothing is written to disk except the
index database itself. Documents are fingerprinted by material identity
(name, size, modification time), so re-running the build only fetches
files that changed since the last run. Full-course builds also
reconcile deletions: documents whose material no longer appears in the
course are removed, but only for courses whose material list was
successfully enumerated in this run — a failed fetch is never mistaken
for an emptied course, and week-scoped builds never remove anything.

Token hygiene is a hard invariant at this storage boundary, exactly as
for the metadata cache: raw ``file_url`` values are never stored, the
only URL kept is the token-free ``view_url``, and every stored string
is passed through :func:`worsaga.cache.sanitize_payload` so embedded
``token=``-style values are redacted. On POSIX the database file is
created owner-only (0600) before SQLite opens it, so the index and its
journal are private from the first byte. Set ``WORSAGA_INDEX_PATH`` to
relocate the index (used by tests).

Indexed documents are keyed by the Moodle account that fetched them, not
by site alone: a document row's ``site`` column holds a **scope** (see
:func:`worsaga.principal.scope_key`), so two accounts on one Moodle each
search their own documents out of one index file. Opening the store runs
the one-time migration that moves site-keyed rows an older Worsaga wrote
into the scope of the account it recorded as their owner; documents it
cannot attribute are quarantined, matched by no search and counted in no
stats. So are documents it *can* attribute, for any course a build has
already rebuilt **in full** under the account's own key — the migration
is allowed to defer itself, and a course that a later build has rebuilt
and reconciled against Moodle must not have a pre-migration snapshot
merged back into it, or material the user removed comes back. Only for
those courses, though: a build that was filtered, ran out of its file
budget, lost a course to a failed fetch, or stopped halfway proves
nothing about the courses it did not finish, and their documents are
adopted as usual. See :meth:`TextIndexStore.record_course_rebuilt`, and
:mod:`worsaga.principal` for the rules and the one gap in them.

An index a newer Worsaga wrote is found exactly as it was left: the
version marker is read, through a read-only connection, before any table
is created, any option set or any permission tightened
(:func:`write_refusal` answers the same question without opening the
store, so a build can ask before it makes a request), nothing is written
into it, and searches keep working wherever the tables they need exist.
An index whose marker could not be read is not written to either.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable

import platformdirs

from worsaga.cache import (
    UNENROLLED_META_PREFIX,
    StoreUnreadableError,
    _abandon,
    _attributable_legacy_keys,
    _count_read_only,
    _is_missing_schema,
    _mutates,
    _offline_candidates,
    _open_for_removal,
    _open_read_only,
    _open_store,
    _principal_stamps,
    current_file_key,
    _read_snapshot,
    _reads,
    _statements,
    course_id_of,
    demo_routed_path,
    demo_sibling,
    encode_unenrolled,
    parse_unenrolled,
    sanitize_key,
    sanitize_payload,
    unreadable_remedy,
    storable_text,
    stored_schema_version,
)
from worsaga.client import DownloadError, MoodleWriteAttemptError
from worsaga.config import _absolute_override, _resolved
from worsaga.demo import DEMO_BASE_URL
from worsaga.extraction import (
    MAX_TEXT_PER_FILE,
    SUPPORTED_EXTENSIONS,
    TEXT_VERSION,
    extract_file_structured,
)
from worsaga.courses import (
    CourseAmbiguousError,
    CourseNotMatchedError,
    CourseResolutionError,
    numeric_course_id,
    resolve_course_id,
    shown_course_code,
)
from worsaga.materials import (
    FileRecordError,
    extract_materials,
    get_section_materials,
    sections_matching_week,
)
from worsaga.principal import (
    assert_principal,
    canonical_origin,
    is_scoped_key,
    known_principal,
    principal_meta_key,
    report_quarantine,
    report_superseded,
    resolve_read_scope,
    scope_key,
    scopes_for_origin,
)
from worsaga.principal import (
    bind_principal as _bind_principal,
)
from worsaga.sync import (
    CourseContentsError,
    complete_enrolment,
    course_sections,
    resolve_retention,
)
from worsaga.sections import week_not_found_message
from worsaga.syncstate import classify_failure, worst_failure_class

if TYPE_CHECKING:
    from worsaga.client import MoodleClient

logger = logging.getLogger(__name__)

_APP_NAME = "worsaga"
SCHEMA_VERSION = 1

#: What to tell a user whose stored stamp disagrees with the scope
#: holding it — a hand-edited or restored file, since nothing Worsaga
#: writes can produce that.
_INDEX_REMEDY = (
    "Delete that file and run 'worsaga index' again to rebuild it for this "
    "account, or set WORSAGA_INDEX_PATH to a separate path per account."
)

#: Marker for the per-account keying migration, and its revision.
SCOPE_MIGRATION_META_KEY = "store_scope_namespaced"
SCOPE_MIGRATION_VERSION = 1

#: What to tell a user whose documents were quarantined. An index built
#: before 0.8.2 carries no account stamp at all, so every document in it
#: goes dark at once — and "your search returns nothing now" needs to
#: arrive with the command that fixes it.
_INDEX_REBUILD = "worsaga index"

#: Why an index a newer Worsaga wrote takes no documents from this build,
#: and what to do about it. Formatted with the file's path.
_NEWER_SCHEMA_REFUSAL = (
    "the search index at {path} was written by a newer Worsaga than this "
    "one, and this build will not write documents into a format it has "
    "just admitted it cannot be sure it understands. Run the newer "
    "Worsaga, or set WORSAGA_INDEX_PATH to a separate path for this one."
)

#: What a read says when a newer Worsaga's index does not have the tables
#: this build reads. Formatted with the file's path.
_NEWER_SCHEMA_UNREADABLE = (
    "the search index at {path} was written by a newer Worsaga than this "
    "one and does not hold the tables this build reads, so there is "
    "nothing here it can search. Run the newer Worsaga, or set "
    "WORSAGA_INDEX_PATH to a separate path for this one."
)

#: What a caller is told when an index's version marker could not be
#: read at all. Formatted with the file's path and the reason given.
_UNREADABLE_INDEX = (
    "the search index at {path} could not be read ({reason}), so this "
    "build cannot tell which Worsaga wrote it and has not written to it. "
    "{remedy}"
)

#: Meta key prefix for the courses a build has rebuilt in full under one
#: scope while the keying migration was still waiting. The scope follows
#: the prefix; the value is a JSON list of course ids. See
#: :meth:`TextIndexStore.record_course_rebuilt`.
REBUILT_COURSES_META_PREFIX = "rebuilt_courses:"

#: Default cap on files fetched per build run. Unchanged files are
#: skipped without a fetch, so repeated runs make incremental progress
#: even when a single run cannot cover everything.
INDEX_MAX_FILES_PER_RUN = 100

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site TEXT NOT NULL,
    doc_key TEXT NOT NULL,
    course_id INTEGER NOT NULL,
    course_shortname TEXT NOT NULL DEFAULT '',
    section_name TEXT NOT NULL DEFAULT '',
    module_name TEXT NOT NULL DEFAULT '',
    file_name TEXT NOT NULL DEFAULT '',
    file_type TEXT NOT NULL DEFAULT '',
    view_url TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL,
    page_count INTEGER NOT NULL DEFAULT 0,
    indexed_at INTEGER NOT NULL,
    UNIQUE (site, doc_key)
);
CREATE TABLE IF NOT EXISTS extraction_failures (
    site TEXT NOT NULL,
    doc_key TEXT NOT NULL,
    course_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    version TEXT NOT NULL,
    failed_at INTEGER NOT NULL,
    PRIMARY KEY (site, doc_key)
);
"""

_FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS pages USING fts5(
    text,
    doc_id UNINDEXED,
    page UNINDEXED,
    tokenize = 'porter unicode61'
);
"""

#: Every table an index this build or an earlier one writes can hold: the
#: ordinary tables, the full-text table, and the shadow tables FTS5 keeps
#: for it. Anything else in the file was put there by something other
#: than Worsaga.
STORE_TABLES = frozenset(
    re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", _SCHEMA)
) | {"pages"} | {
    f"pages_{shadow}"
    for shadow in ("data", "idx", "content", "docsize", "config")
}


class TextIndexError(RuntimeError):
    """Raised when the full-text index cannot be created or queried.

    Also what an index a newer Worsaga wrote raises for anything this
    build must not or cannot do with it: a call that would change it, or
    a read of a table it does not have.
    """


class IndexUnreadableError(TextIndexError):
    """Raised when an index's version marker could not be read at all.

    The index's own spelling of
    :class:`worsaga.cache.StoreUnreadableError`: nothing is known about
    the file, so nothing is written to it.
    """


class IndexFormatError(TextIndexError):
    """Raised when this SQLite cannot read the index's full-text tables.

    What an SQLite older than 3.42 meets in an index a newer one built:
    from 3.42 on, the secure deletion this index turns on rewrites the
    full-text tables in a format older versions refuse. The message says
    so and how to rebuild, and names no file, so a tool result can pass
    it on as it is (see :func:`_fts_format_message`).
    """


#: How SQLite's full-text extension refuses a table in a format it does
#: not know. Reproduced with SQLite 3.36 reading an index 3.49 had
#: written with secure deletion on ("found 5, expected 4"), and with a
#: current SQLite reading a format newer than its own ("found 6, expected
#: 4 or 5"): the same error class, from the same check, either way.
_FTS_FORMAT_ERROR = "invalid fts5 file format"


def _is_fts_format_error(exc: BaseException) -> bool:
    """Whether *exc* is SQLite refusing the full-text tables' format."""
    return isinstance(exc, sqlite3.Error) and _FTS_FORMAT_ERROR in str(exc).lower()


def _fts_format_message() -> str:
    """Say what is wrong with an index this SQLite cannot read, and the fix.

    No path, deliberately: the MCP server passes an index's own message
    on to a host only when it names no place.
    """
    return (
        "the search index cannot be read by the SQLite this Python uses "
        f"(version {sqlite3.sqlite_version}): its full-text tables are in a "
        "newer format. An index built with SQLite 3.42 or later, where "
        "Worsaga turns on secure deletion, cannot be read by an older one. "
        "Nothing in it was changed. Delete it and build it again with this "
        "SQLite: run 'worsaga purge --index --yes', then 'worsaga index'. "
        "This SQLite cannot remove one account's documents and keep the "
        "rest either, so if the index also holds another account's, or "
        "older ones no account can read, the purge says which of "
        "--all-accounts and --quarantined to add."
    )


def write_refusal(path: str | Path | None = None) -> str | None:
    """Why the index at *path* would refuse a write, or None if it would not.

    Read-only and non-creating — see
    :func:`worsaga.cache.stored_schema_version` — so it can be asked
    before anything else is done. An index that does not exist yet
    refuses nothing: this build will create it. One whose marker could
    not be read refuses in words that say so, except where only opening
    it can tell; see :func:`worsaga.cache.write_refusal`.
    """
    index_path = Path(path) if path else default_index_path()
    try:
        version = stored_schema_version(index_path)
    except StoreUnreadableError as exc:
        if exc.needs_writable_open:
            return None
        return _UNREADABLE_INDEX.format(
            path=index_path, reason=exc.reason,
            remedy=unreadable_remedy(exc, "index"),
        )
    if version is not None and version > SCHEMA_VERSION:
        return _NEWER_SCHEMA_REFUSAL.format(path=index_path)
    return None


def default_index_path() -> Path:
    """Return the index database path (``WORSAGA_INDEX_PATH`` overrides).

    The override must be an absolute path: the CLI and the MCP server read
    this variable from unrelated working directories, so a relative value
    would have ``worsaga index`` build one database and ``search_text``
    query another. A relative one is refused and reported; see
    :func:`worsaga.config._absolute_override`.
    """
    override = _absolute_override(
        "WORSAGA_INDEX_PATH", os.environ.get("WORSAGA_INDEX_PATH", ""),
    )
    if override is not None:
        return override
    # resolve() so every process derives the same absolute path, exactly
    # as the cache, downloads, and state defaults do.
    return _resolved(Path(platformdirs.user_data_dir(_APP_NAME)) / "search.db")


def demo_index_path(path: Path | None = None) -> Path:
    """Return the demo-mode sibling of *path* (the default index by default).

    Demo mode fabricates courses, files, and page text. Indexing it writes
    that text into a real SQLite database, and until now the database it
    wrote into was the user's own ``search.db`` — so trying the demo left
    fifteen invented documents sitting in the file their real searches use.
    Per-account keying already makes those rows invisible (they are filed
    under the demo origin, so no real account's search or coverage count
    can see them), but invisible is not the same as absent: it is still
    the user's file, and they did not ask for anything to be put in it.

    So demo mode gets its own file beside the real one. Deriving it rather
    than hardcoding a location keeps ``WORSAGA_INDEX_PATH`` meaningful —
    point the index somewhere and demo mode goes beside *that*.
    """
    return demo_sibling(default_index_path() if path is None else path)


def _resolved_index_path(
    path: str | Path | None, *, demo: bool,
) -> str | Path | None:
    """Pick the file a build or a search should use.

    An explicit *path* always wins: a caller naming a file has said that
    file is fine, and tests rely on that. Only the default is redirected.
    The rule is the cache's too; see
    :func:`worsaga.cache.demo_routed_path`.
    """
    return demo_routed_path(path, demo=demo, sibling=demo_index_path)


def fts_match_expression(query: str) -> str:
    """Convert a free-form user query into a safe FTS5 MATCH expression.

    Every whitespace-separated term is wrapped in double quotes (with
    embedded quotes doubled), so FTS5 operator characters in user input
    (``"``, ``*``, ``:``, ``-``, parentheses) can never produce a syntax
    error or query-syntax injection. Terms are implicitly ANDed.
    """
    terms = []
    for term in query.split():
        escaped = term.replace('"', '""')
        terms.append(f'"{escaped}"')
    return " ".join(terms)


def material_fingerprint(material: dict[str, Any]) -> str:
    """Return a stable content fingerprint for a material record.

    Based on identity and metadata only (never file bytes), so change
    detection works without downloading: a re-uploaded file changes
    ``time_modified``/``file_size`` and gets re-indexed.

    :data:`worsaga.extraction.TEXT_VERSION` is part of it, so that a file
    indexed by a version that read less of it is read again. Nothing else
    would ever do that, because the file itself has not changed.
    """
    parts = "|".join(
        str(material.get(field, ""))
        for field in ("dedupe_key", "file_name", "file_size", "time_modified")
    ) + f"|text:{TEXT_VERSION}"
    # surrogatepass, so a file name JSON decoded with a lone surrogate in
    # it is hashed rather than aborting the build; identical to strict
    # UTF-8 for every other name.
    return hashlib.sha256(parts.encode("utf-8", "surrogatepass")).hexdigest()


class TextIndexStore:
    """SQLite FTS5-backed store for per-page material text.

    Writes for one document (delete stale pages, upsert the document
    row, insert fresh pages) are grouped in a single ``BEGIN IMMEDIATE``
    transaction so a crash mid-write can never leave a document row
    pointing at half-written pages.

    **Every method takes a scope key, not a site**, built from a verified
    principal by :func:`worsaga.principal.scope_key`. The store filters on
    it and nothing else, which is what keeps two accounts' documents
    apart; ``build_text_index`` owns the rule that no document is written
    without a verified identity. See the same note on
    :class:`worsaga.cache.CacheStore`, and the one there about a store a
    newer Worsaga wrote: opened untouched, ``refuses_writes`` set, every
    mutator raising :class:`TextIndexError`.
    """

    _refusal_error = TextIndexError
    _unreadable_refusal = _NEWER_SCHEMA_UNREADABLE

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else default_index_path()
        #: Why this store will not accept documents, or None when it
        #: will. Reads are unaffected — see :meth:`bind_principal`.
        self.refuses_writes: str | None = None
        # Indexed text is course data — owner-only, like the cache — and
        # :func:`worsaga.cache._open_store` sees to that, after it has
        # read the version marker and never before. Everything this
        # constructor does to a file is a write: two schema scripts, an
        # FTS5 option that is an INSERT, and the marker itself. All of it
        # used to run first, so an index a newer Worsaga had written was
        # given this build's tables and shadow tables and only then
        # declared off limits.
        try:
            self._conn, newer = _open_store(self.path, SCHEMA_VERSION)
        except StoreUnreadableError as exc:
            raise IndexUnreadableError(
                _UNREADABLE_INDEX.format(
                    path=self.path, reason=exc.reason,
                    remedy=unreadable_remedy(exc, "index"),
                )
            ) from exc
        # On every connection, a newer index's read-only one included:
        # a search compares short codes through it (see _match_filter).
        self._conn.create_function(_LISTED_CODE_SQL, 1, _listed_code)
        if newer:
            # Written by a newer Worsaga; its rows are not this build's to
            # move, and not this build's to add to either. The same guard
            # the cache applies, for the same reason.
            self.refuses_writes = _NEWER_SCHEMA_REFUSAL.format(path=self.path)
            logger.debug(
                "left %s alone: it was written by a newer Worsaga", self.path,
            )
            return
        try:
            # Still inside the transaction that read the marker, and
            # before anything is written: an index this SQLite cannot
            # read is left exactly as it was found.
            self._refuse_unreadable_fts()
            for statement in _statements(_SCHEMA):
                self._conn.execute(statement)
            try:
                for statement in _statements(_FTS_SCHEMA):
                    self._conn.execute(statement)
            except sqlite3.OperationalError as exc:
                raise TextIndexError(
                    "This Python's SQLite lacks the FTS5 extension, which "
                    "full-text search requires. Rebuild Python against a "
                    "SQLite with FTS5 enabled (the python.org builds have "
                    "it)."
                ) from exc
            # FTS5 removes deleted entries from its shadow tables lazily,
            # so without this a removed page's words stay recoverable
            # from the index structures the secure_delete pragma never
            # touches. Gated on the library version — the option landed
            # in SQLite 3.42 — rather than by swallowing the error,
            # because on a build that has it a failure here (a locked
            # database, say) must surface instead of quietly downgrading
            # deletes to the lazy behaviour. Persistent, and checked on
            # every open so an index created by an older Worsaga is
            # covered too — but only *set* where it is not already on.
            # Setting it again is a write however often it has been set:
            # it used to make every open of a current index, and so
            # every search, rewrite the index's configuration.
            if (
                sqlite3.sqlite_version_info >= (3, 42, 0)
                and not self._secure_delete_is_on()
            ):
                self._conn.execute(
                    "INSERT INTO pages(pages, rank)"
                    " VALUES ('secure-delete', 1)"
                )
            self._conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                ("schema_version", str(SCHEMA_VERSION)),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            _abandon(self._conn)
            raise
        self._namespace_legacy_documents()

    def _refuse_unreadable_fts(self) -> None:
        """Raise :class:`IndexFormatError` if this SQLite cannot read ``pages``.

        Opening touches nothing of the full-text table's contents, so an
        index in a format this SQLite does not know would open without
        complaint and fail at the first search, or at the first document
        a build writes, in SQLite's words ("run 'rebuild'"), which name a
        command nobody using Worsaga can run. One read that returns no
        rows finds out first, before any table is created or any option
        set: setting secure deletion is itself a write into the full-text
        table, and fails in those same words. Any other failure of that
        read is left to the operation that would have met it anyway, and
        a file with no full-text table yet has nothing to read. The
        caller closes the connection.
        """
        if not self._has_table("pages"):
            return
        try:
            self._conn.execute("SELECT 1 FROM pages LIMIT 0").fetchall()
        except sqlite3.Error as exc:
            if _is_fts_format_error(exc):
                raise IndexFormatError(_fts_format_message()) from exc
            logger.debug("the search index's full-text table: %s", exc)

    def _secure_delete_is_on(self) -> bool:
        """Whether this index already has FTS5's secure-delete option set.

        Read from the table's own stored configuration, which is where a
        persistent option lives; reading it changes nothing. Anything
        other than a clear yes — no such row, a value that is not 1, a
        read that fails — answers no, and the caller sets the option:
        the guarantee is that deleted text is removed, so the doubt goes
        to setting it once too often, never to leaving it off.
        """
        try:
            row = self._conn.execute(
                "SELECT v FROM pages_config WHERE k = 'secure-delete'"
            ).fetchone()
            return row is not None and int(row[0]) == 1
        except (sqlite3.Error, TypeError, ValueError):
            return False

    @classmethod
    def open_for_removal(cls, path: str | Path) -> TextIndexStore:
        """Open an existing index to delete documents from it, and nothing else.

        The index's :meth:`worsaga.cache.CacheStore.open_for_removal`: no
        table is created and the keying migration does not run. The one
        thing set, where this SQLite has it and the index does not, is
        FTS5's ``secure-delete`` option, which the ordinary constructor
        sets too: without it a removed page's words stay readable in the
        full-text structures, and removing them is the point. An index
        whose full-text table this SQLite cannot read raises
        :class:`IndexFormatError` before that, with nothing set.
        """
        store = cls.__new__(cls)
        store.path = Path(path)
        store.refuses_writes = None
        try:
            store._conn, newer = _open_for_removal(store.path, SCHEMA_VERSION)
        except StoreUnreadableError as exc:
            raise IndexUnreadableError(
                _UNREADABLE_INDEX.format(
                    path=store.path, reason=exc.reason,
                    remedy=unreadable_remedy(exc, "index"),
                )
            ) from exc
        if newer:
            store.refuses_writes = _NEWER_SCHEMA_REFUSAL.format(path=store.path)
            return store
        try:
            store._refuse_unreadable_fts()
            if (
                sqlite3.sqlite_version_info >= (3, 42, 0)
                and store._has_table("pages")
                and not store._secure_delete_is_on()
            ):
                store._conn.execute(
                    "INSERT INTO pages(pages, rank) VALUES ('secure-delete', 1)"
                )
        except BaseException:
            store._conn.close()
            raise
        return store

    def _has_table(self, name: str) -> bool:
        """Whether this file holds the table *name*.

        An index an older Worsaga wrote and nothing has opened since may
        lack a table added later, and a file opened for removal is not
        given one.
        """
        return self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone() is not None

    def __enter__(self) -> TextIndexStore:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self) -> None:
        # Closed whether or not the rollback works, as the cache's is: a
        # failed ROLLBACK must not leave the connection open, holding its
        # lock on the file. The rollback's own error still reaches the
        # caller.
        try:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
        finally:
            self._conn.close()

    def _rollback_quietly(self) -> None:
        """Undo the open transaction, if there still is one, raising nothing.

        For a write that failed: SQLite has already rolled back the
        transaction a full disk or an I/O error ends, and an unconditional
        ROLLBACK then raised "no transaction is active" over the failure
        that mattered.
        """
        try:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
        except sqlite3.Error:  # pragma: no cover - nothing left to do
            pass

    # ── Keying ────────────────────────────────────────────────────

    def _namespace_legacy_documents(self) -> None:
        """Move site-keyed documents into their account's scope, once.

        The same migration the sync cache runs, on the one table that
        needs it, and for the same reason: the recorded stamp is proof of
        whose documents these are, so a single-account index upgrades
        without re-fetching a byte, and an index with no stamp names
        nobody and must not be handed to whoever searches next.

        Failure is not fatal to opening the index — the marker stays
        unset and the next open retries — but it is *not* silent for
        searching: until the migration lands, the documents stay under
        keys no search builds, so an index that keeps failing to migrate
        looks empty rather than looking like somebody else's.
        """
        try:
            done = self._meta_version(SCOPE_MIGRATION_META_KEY)
        except sqlite3.Error as exc:  # pragma: no cover - unreadable meta
            logger.debug("could not read the index keying marker: %s", exc)
            return
        if done is not None and done >= SCOPE_MIGRATION_VERSION:
            return
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            done = self._meta_version(SCOPE_MIGRATION_META_KEY)
            if done is not None and done >= SCOPE_MIGRATION_VERSION:
                self._conn.execute("COMMIT")
                return
            adopted, quarantined, superseded = (
                self._namespace_documents_locked()
            )
            self._set_meta(SCOPE_MIGRATION_META_KEY, SCOPE_MIGRATION_VERSION)
            self._conn.execute("COMMIT")
        except Exception as exc:
            logger.debug("deferred the index keying migration: %s", exc)
            try:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover - nothing left to do
                pass
            return
        if adopted:
            logger.debug(
                "keyed %d site(s) of indexed documents to their account in %s",
                adopted, self.path,
            )
        report_quarantine(
            groups=quarantined,
            store_label="search index",
            store_path=str(self.path),
            rebuild=_INDEX_REBUILD,
        )
        report_superseded(
            groups=superseded,
            store_label="search index",
            store_path=str(self.path),
            rebuild=_INDEX_REBUILD,
        )

    def _namespace_documents_locked(self) -> tuple[int, int, int]:
        """Re-key every legacy site; returns the three verdict counts.

        ``(adopted, quarantined, superseded)``. A legacy site is *adopted*
        when the stamp says whose it is and all of its documents moved,
        *quarantined* when no stamp names anybody, and *superseded* when
        some of its documents were left behind because a build had
        already rebuilt their course — the case below.
        """
        adopted = quarantined = superseded = 0
        for legacy in sorted(self.known_scopes()):
            if is_scoped_key(legacy):
                continue
            principal = self.get_principal(legacy)
            if principal is None:
                quarantined += 1
                continue
            scope = scope_key(legacy, principal)
            # Both sides under the key a document is written with today,
            # before the two are compared: an older Worsaga stored keys
            # exactly as they were built, so the same file can be sitting
            # under a different key on each side, and the join below
            # would take it for two documents and keep both.
            self._scrub_keys_locked(legacy)
            self._scrub_keys_locked(scope)
            # Courses a build has rebuilt in full under the account's own
            # key, which can only have happened because this migration
            # deferred itself once (a contended write) while the index
            # stayed writable. For such a course the build enumerated the
            # material and reconciled deletions against what Moodle
            # actually offers, so its set is current and complete; the
            # legacy documents are the snapshot from before it, and the
            # difference between the two is precisely the material that
            # has since been withdrawn. Merging them puts a document the
            # user's own rebuild had already dropped back where a search
            # will find it — an index that un-deletes course material,
            # which is the worst thing a privacy-motivated store can do.
            #
            # So those stay where they are: read by nothing, deleted by
            # nothing, purgeable, and reported with the command that
            # rebuilds whatever they held.
            #
            # **Only** those. That the scope exists, is stamped, or holds
            # documents proves nothing about any other course: the stamp
            # is written before a build enumerates anything, and a build
            # can be limited to one course or one week, stop at its file
            # budget, lose a course to a failed fetch, or die halfway.
            # Treating any of those as a complete rebuild hid every
            # document the build never reached, with nothing left to
            # bring them back but re-downloading the lot.
            rebuilt = sorted(self._rebuilt_courses(scope))
            unbuilt = ""
            if rebuilt:
                unbuilt = (
                    " AND {course_id} NOT IN"
                    f" ({', '.join('?' for _ in rebuilt)})"
                )
            # Delete before updating, rather than ``UPDATE OR REPLACE``.
            # A document owns its pages through ``doc_id``, and REPLACE
            # would drop the row while leaving its pages behind as
            # unreachable text — the opposite of what a privacy-motivated
            # migration should do. Reached when two spellings of one
            # origin canonicalise together, and when a partial build
            # wrote some of a course before this ran. The one indexed
            # last stays, which after a partial build is the one already
            # in the scope; the other goes with its pages.
            for (doc_id,) in self._conn.execute(
                "SELECT CASE WHEN (legacy.indexed_at, legacy.id)"
                " > (kept.indexed_at, kept.id)"
                " THEN kept.id ELSE legacy.id END FROM documents legacy"
                " JOIN documents kept ON kept.site = ?"
                " AND kept.doc_key = legacy.doc_key"
                " WHERE legacy.site = ?"
                + unbuilt.format(course_id="legacy.course_id"),
                (scope, legacy, *rebuilt),
            ).fetchall():
                self._conn.execute(
                    "DELETE FROM pages WHERE doc_id = ?", (doc_id,),
                )
                self._conn.execute(
                    "DELETE FROM documents WHERE id = ?", (doc_id,),
                )
            self._conn.execute(
                "UPDATE documents SET site = ? WHERE site = ?"
                + unbuilt.format(course_id="course_id"),
                (scope, legacy, *rebuilt),
            )
            self._set_meta(principal_meta_key(scope), principal)
            if self.holds_site_data(legacy):
                # What is left is the stale copy of the rebuilt courses.
                # Its stamp stays with it: that is the only record of
                # whose documents these were.
                superseded += 1
                continue
            self._conn.execute(
                "DELETE FROM meta WHERE key = ?", (principal_meta_key(legacy),),
            )
            adopted += 1
        # Spent: the records exist to answer this one pass, and the marker
        # written straight after means it never runs again.
        for (key,) in self._conn.execute("SELECT key FROM meta").fetchall():
            if str(key).startswith(REBUILT_COURSES_META_PREFIX):
                self._conn.execute("DELETE FROM meta WHERE key = ?", (key,))
        return adopted, quarantined, superseded

    def _keying_is_pending(self) -> bool:
        """Whether the per-account keying pass has yet to run on this file."""
        done = self._meta_version(SCOPE_MIGRATION_META_KEY)
        return done is None or done < SCOPE_MIGRATION_VERSION

    def _rebuilt_courses(self, scope: str) -> set[int]:
        """Return the course ids recorded as rebuilt in full under *scope*."""
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?",
            (f"{REBUILT_COURSES_META_PREFIX}{scope}",),
        ).fetchone()
        if row is None:
            return set()
        try:
            recorded = json.loads(row[0])
        except (TypeError, ValueError, RecursionError):
            recorded = None
        # Exactly what :meth:`record_course_rebuilt` writes, or nothing.
        # This is the evidence that lets a course's older documents be
        # left behind, so anything else is no evidence and the documents
        # are adopted, as every other course's are. Read loosely, the
        # JSON string ``"12"`` was courses 1 and 2 and ``true`` was
        # course 1, neither of which anything had rebuilt.
        if not isinstance(recorded, list) or not all(
            isinstance(course_id, int) and not isinstance(course_id, bool)
            for course_id in recorded
        ):
            return set()
        return set(recorded)

    @_mutates
    def record_course_rebuilt(self, scope: str, course_id: int) -> None:
        """Record that a build has rebuilt *course_id* in full under *scope*.

        The evidence :meth:`_namespace_documents_locked` needs before it
        may leave a course's older documents behind as stale, and the
        caller's claim is a strong one: every indexable file the course
        offers is in the index under *scope* as of this build, and
        everything else was removed from it. :func:`build_text_index`
        makes it only for a whole-course build that fetched the course's
        contents, was not cut short by the file budget, and lost no file
        to a failed download.

        Recorded only while the keying pass is still waiting. Once it has
        run there are no legacy documents left for the answer to matter
        to, and an ordinary build writes nothing here.

        The record is a list read, added to and written back, so it is
        done under the write lock: two builds finishing different courses
        at once used to read the same list and each write it back with
        only their own course added. A build should not call this at all
        but :meth:`reconcile_course`, which makes the claim in the same
        transaction as the reconciliation the claim rests on.
        """
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._record_rebuilt_locked(scope, course_id)
            self._conn.execute("COMMIT")
        except BaseException:
            self._rollback_quietly()
            raise

    def _record_rebuilt_locked(self, scope: str, course_id: int) -> None:
        """:meth:`record_course_rebuilt` inside the caller's transaction."""
        if not self._keying_is_pending():
            return
        rebuilt = self._rebuilt_courses(scope) | {int(course_id)}
        self._set_meta(
            f"{REBUILT_COURSES_META_PREFIX}{scope}", json.dumps(sorted(rebuilt)),
        )

    def _meta_version(self, key: str) -> int | None:
        """Return *key* as an integer, or None if absent or not one."""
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

    @_reads
    def known_scopes(self) -> set[str]:
        """Return every key this index holds documents under **or stamped**.

        Includes accounts with a stamp and no documents — an index build
        that verified an identity and then found nothing indexable leaves
        exactly that. See :meth:`worsaga.cache.CacheStore.known_scopes`
        for why leaving them out lets an unattributed search resolve to
        somebody else's documents.
        """
        rows = self._conn.execute(
            "SELECT DISTINCT site FROM documents"
        ).fetchall()
        return {str(row[0]) for row in rows} | set(_principal_stamps(self._conn))

    @_reads
    def _read_candidates(self) -> set[str]:
        """Return the scopes an offline search has to choose between.

        See :func:`worsaga.cache._offline_candidates`: while the keying
        pass is still waiting, an account whose documents sit under a
        stamped legacy key counts. Keys, stamps and the migration's
        state come from one moment of the store.
        """
        return _offline_candidates(*_read_snapshot(
            self._conn, ("documents",),
            marker=SCOPE_MIGRATION_META_KEY, version=SCOPE_MIGRATION_VERSION,
        ))

    def scopes_for(self, site: str) -> list[str]:
        """Return the accounts' scopes this index holds for *site*."""
        return scopes_for_origin(self._read_candidates(), site)

    def read_scope(self, site: str, principal: int | None = None) -> str | None:
        """Return the scope an offline search of *site* should look in."""
        return resolve_read_scope(self._read_candidates(), site, principal)

    def quarantined_scopes(self, site: str | None = None) -> list[str]:
        """Return the legacy keys the migration did not adopt.

        Two reasons land here: no stamp names an owner, or an owner is
        named but a build had already rebuilt those documents' courses in
        full (see :meth:`_namespace_documents_locked`). Either way the
        documents are matched by no search, counted in no stats, and
        removed only by :meth:`purge_scope`.
        """
        origin = None if site is None else canonical_origin(site)
        return sorted(
            key for key in self.known_scopes()
            if not is_scoped_key(key)
            and (origin is None or canonical_origin(key) == origin)
        )

    @_mutates
    def purge_scope(self, scope: str) -> int:
        """Delete every document, page, and stamp under *scope*.

        Returns how many documents went. Pages are deleted through a
        subquery on ``documents``, **inside** the transaction that deletes
        the documents — never through a list of ids read beforehand. A
        document written between the read and the write would then be
        removed by the by-scope ``DELETE`` while its pages, which are not
        in the captured list, survived it. Those pages hold course text,
        no search can reach them once their document is gone, and no later
        purge can find them either: unreachable text that nothing can
        remove, which is the one outcome a purge must never produce.

        Documents still under a legacy key that the store's own stamp
        attributes to this same account go too, in the same transaction
        (:func:`worsaga.cache._attributable_legacy_keys`). They are this
        account's older documents: waiting to be filed under *scope*
        while the keying pass is deferred, or left behind by it as the
        stale copy of a course since rebuilt. The purge used to delete
        the record of which courses had been rebuilt and leave those
        documents where they were, so the pass then adopted every one of
        them and a purged account's text was searchable again.
        """
        removed = 0
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            keys = [scope, *_attributable_legacy_keys(
                _principal_stamps(self._conn), scope,
            )]
            for key in keys:
                removed += self._conn.execute(
                    "SELECT COUNT(*) FROM documents WHERE site = ?", (key,),
                ).fetchone()[0]
                self._conn.execute(
                    "DELETE FROM pages WHERE doc_id IN"
                    " (SELECT id FROM documents WHERE site = ?)", (key,),
                )
                self._conn.execute(
                    "DELETE FROM documents WHERE site = ?", (key,),
                )
                # Released indexes predate this table, and one opened
                # for removal is not given it.
                if self._has_table("extraction_failures"):
                    self._conn.execute(
                        "DELETE FROM extraction_failures WHERE site = ?",
                        (key,),
                    )
                self._conn.execute(
                    "DELETE FROM meta WHERE key IN (?, ?, ?)",
                    (
                        principal_meta_key(key),
                        f"{REBUILT_COURSES_META_PREFIX}{key}",
                        f"{UNENROLLED_META_PREFIX}{key}",
                    ),
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._rollback_quietly()
            raise
        return int(removed)

    @_reads
    def row_counts(self) -> list[dict[str, Any]]:
        """Count what this index holds for each account.

        See :func:`_document_counts` for the entries.
        """
        return _document_counts(self._conn)

    @_mutates
    def purge_unattributable(self) -> int:
        """Delete the documents under every key no stamp gives to anybody.

        Returns how many documents went; their pages go with them, inside
        the same transaction and through the same subquery
        :meth:`purge_scope` uses, for the reason given there. The index's
        :meth:`worsaga.cache.CacheStore.purge_unattributable`: a legacy
        key that carries a stamp is that account's older documents, and
        is left for :meth:`purge_scope` on that account.
        """
        removed = 0
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            stamps = _principal_stamps(self._conn)
            keys = {
                str(row[0]) for row in self._conn.execute(
                    "SELECT DISTINCT site FROM documents"
                ).fetchall()
            } | set(stamps)
            for key in sorted(keys):
                if is_scoped_key(key) or stamps.get(key) is not None:
                    continue
                removed += self._conn.execute(
                    "SELECT COUNT(*) FROM documents WHERE site = ?", (key,),
                ).fetchone()[0]
                self._conn.execute(
                    "DELETE FROM pages WHERE doc_id IN"
                    " (SELECT id FROM documents WHERE site = ?)", (key,),
                )
                self._conn.execute(
                    "DELETE FROM documents WHERE site = ?", (key,),
                )
                self._conn.execute(
                    "DELETE FROM meta WHERE key IN (?, ?, ?)",
                    (
                        principal_meta_key(key),
                        f"{REBUILT_COURSES_META_PREFIX}{key}",
                        f"{UNENROLLED_META_PREFIX}{key}",
                    ),
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._rollback_quietly()
            raise
        return int(removed)

    @_mutates
    def vacuum(self) -> None:
        """Rebuild the file so pages a purge freed are given back.

        Best-effort space reclamation, never secure erasure; see
        :meth:`worsaga.cache.CacheStore.vacuum`. Raises ``sqlite3.Error``
        when the rebuild cannot run.
        """
        self._conn.execute("VACUUM")

    @_mutates
    def scrub_keys(self, scope: str) -> int:
        """Move the documents under *scope* to the key they are written by now.

        Returns how many moved. The index's
        :meth:`worsaga.cache.CacheStore.scrub_keys`, and needed for the
        same reason with more at stake: every lookup sanitizes the key it
        is given (:func:`worsaga.cache.sanitize_key`), so a document an
        older Worsaga stored under a key that carried a credential is
        found by none of them. The file would look new and be downloaded
        again; then, being absent from the list of keys to keep, the copy
        already indexed would be deleted as withdrawn — and if the
        download had failed, that was the only copy.

        The build calls this before it looks anything up. A moved
        document keeps its id, so its pages stay its own. Of several that
        belong under one key the one indexed last stays, whichever key it
        is under, and the others go with their pages. One transaction: a
        key is never half-moved.
        """
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            moved = self._scrub_keys_locked(scope)
            self._conn.execute("COMMIT")
        except BaseException:
            self._rollback_quietly()
            raise
        return moved

    def _scrub_keys_locked(self, scope: str) -> int:
        """:meth:`scrub_keys` for a caller already inside a transaction."""
        moved = 0
        taken: set[str] = set()
        stale: list[tuple[int]] = []
        renamed: list[tuple[str, int]] = []
        # The newest of the copies that belong under one key stays, as in
        # :meth:`worsaga.cache.CacheStore.scrub_keys`.
        for doc_id, stored in self._conn.execute(
            "SELECT id, doc_key FROM documents WHERE site = ?"
            " ORDER BY indexed_at DESC, id DESC",
            (scope,),
        ).fetchall():
            clean = current_file_key(stored)
            moved += clean != stored
            if clean in taken:
                stale.append((doc_id,))
                continue
            taken.add(clean)
            if clean != stored:
                renamed.append((clean, doc_id))
        self._conn.executemany("DELETE FROM pages WHERE doc_id = ?", stale)
        self._conn.executemany("DELETE FROM documents WHERE id = ?", stale)
        self._conn.executemany(
            "UPDATE documents SET doc_key = ? WHERE id = ?", renamed,
        )
        return moved

    # ── Account binding ───────────────────────────────────────────

    @_reads
    def get_principal(self, scope: str) -> int | None:
        """Return the Moodle user id this index's *scope* documents came from."""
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
        """Return True if any document under *scope* is already indexed."""
        row = self._conn.execute(
            "SELECT 1 FROM documents WHERE site = ? LIMIT 1", (scope,),
        ).fetchone()
        return row is not None

    def bind_principal(self, scope: str, principal: int | None) -> bool:
        """Stamp *scope* with the authenticated account. May this run write?

        ``False`` — index nothing — when this run verified no identity.
        There is no unattributed namespace, so that holds for an empty
        index as much as for a full one. ``False`` too for an index a
        newer Worsaga wrote, for the reason
        :meth:`worsaga.cache.CacheStore.bind_principal` gives: a build
        that has just declined to re-key a format it cannot read has no
        business adding rows to it. A stamp disagreeing with the scope
        holding it raises; see that method again.
        """
        if principal is None or self.refuses_writes is not None:
            return False
        stamp = _bind_principal(
            stored=self.get_principal(scope),
            principal=principal,
            site=scope,
            store_label="search index",
            store_path=str(self.path),
            remedy=_INDEX_REMEDY,
        )
        if stamp is not None:
            self._conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (principal_meta_key(scope), str(stamp)),
            )
        return True

    def check_principal(self, scope: str | None, principal: int | None) -> None:
        """Refuse a read whose stamp disagrees with the scope holding it.

        Belt over the keying's braces: the scope is derived from the same
        principal being checked, so this can only fire on a file somebody
        edited or restored. Cheap enough to keep for that case.
        """
        if scope is None:
            return
        assert_principal(
            stored=self.get_principal(scope),
            principal=principal,
            site=scope,
            store_label="search index",
            store_path=str(self.path),
            remedy=_INDEX_REMEDY,
        )

    # ── Documents ─────────────────────────────────────────────────

    @_reads
    def get_fingerprint(self, scope: str, doc_key: str) -> str | None:
        """Return the stored fingerprint for a document, or None.

        Looked up by the key the document is *stored* under, which is the
        sanitized one; see :meth:`upsert_document`.
        """
        row = self._conn.execute(
            "SELECT fingerprint FROM documents WHERE site = ? AND doc_key = ?",
            (scope, sanitize_key(doc_key)),
        ).fetchone()
        return row[0] if row else None

    def extraction_failed_before(
        self, scope: str, doc_key: str, fingerprint: str,
    ) -> bool:
        """Whether this file, as it is now, already failed with this build.

        True when a failure is on record for the document with the same
        *fingerprint* and the running Worsaga's version. Either one
        changing is a reason to look again: the file was replaced, or
        the extractor that could not read it may have been.
        """
        row = self._conn.execute(
            "SELECT fingerprint, version FROM extraction_failures"
            " WHERE site = ? AND doc_key = ?",
            (scope, sanitize_key(doc_key)),
        ).fetchone()
        return row is not None and tuple(row) == (
            fingerprint, _running_version(),
        )

    @_mutates
    def record_extraction_failure(
        self,
        scope: str,
        doc_key: str,
        course_id: int,
        fingerprint: str,
        *,
        now: int | None = None,
    ) -> None:
        """Remember that this file's text could not be extracted.

        Under the document's key, with the file's *fingerprint*, the
        running version and the time, and none of its text. The key is
        the one the document itself is filed under, cleaned like every
        key (:func:`worsaga.cache.sanitize_key`) but still made of the
        module id, the file's name and where it sits on Moodle: the
        record says which file failed, not what was in it. The document
        the index already holds for the file, if it holds one, is not
        touched — an older copy that could be read is still the best
        there is.

        Without the record a file that cannot be read was downloaded
        again by every build, for the same result, and with a small file
        budget it used the budget up before any file behind it was
        reached. See :meth:`extraction_failed_before` for when it stops
        applying; a successful :meth:`upsert_document` removes it.
        """
        now = int(time.time()) if now is None else int(now)
        self._conn.execute(
            "INSERT INTO extraction_failures (site, doc_key, course_id,"
            " fingerprint, version, failed_at) VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (site, doc_key) DO UPDATE SET"
            " course_id = excluded.course_id,"
            " fingerprint = excluded.fingerprint,"
            " version = excluded.version,"
            " failed_at = excluded.failed_at",
            (
                scope, sanitize_key(doc_key), int(course_id), fingerprint,
                _running_version(), now,
            ),
        )

    @_mutates
    def upsert_document(
        self,
        scope: str,
        doc_key: str,
        fingerprint: str,
        meta: dict[str, Any],
        pages: list[tuple[int, str]],
        *,
        now: int | None = None,
    ) -> None:
        """Replace one document and its page texts atomically.

        *pages* is ``[(page_number, text), ...]``; empty texts are
        skipped. All stored strings are sanitized here so no caller can
        accidentally persist token-bearing values — the document key
        included, which is built from a server-chosen file name and URL
        path and so can carry a credential exactly as a stored string
        can (:func:`worsaga.cache.sanitize_key`; a key holding none is
        stored unchanged). They are also made storable
        (:func:`worsaga.cache.storable_text`): a name or a page holding
        a character SQLite will not bind used to raise out of the insert
        and take the rest of the build with it.
        """
        now = int(time.time()) if now is None else int(now)
        doc_key = sanitize_key(doc_key)
        clean = {
            key: storable_text(sanitize_payload(str(meta.get(key, ""))))
            for key in (
                "course_shortname", "section_name", "module_name",
                "file_name", "file_type", "view_url",
            )
        }
        stored_pages = [
            (page, storable_text(sanitize_payload(text)))
            for page, text in pages
            if text and text.strip()
        ]
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "INSERT INTO documents (site, doc_key, course_id,"
                " course_shortname, section_name, module_name, file_name,"
                " file_type, view_url, fingerprint, page_count, indexed_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (site, doc_key) DO UPDATE SET"
                " course_id = excluded.course_id,"
                " course_shortname = excluded.course_shortname,"
                " section_name = excluded.section_name,"
                " module_name = excluded.module_name,"
                " file_name = excluded.file_name,"
                " file_type = excluded.file_type,"
                " view_url = excluded.view_url,"
                " fingerprint = excluded.fingerprint,"
                " page_count = excluded.page_count,"
                " indexed_at = excluded.indexed_at",
                (
                    scope, doc_key, int(meta.get("course_id", 0)),
                    clean["course_shortname"], clean["section_name"],
                    clean["module_name"], clean["file_name"],
                    clean["file_type"], clean["view_url"],
                    fingerprint, len(stored_pages), now,
                ),
            )
            doc_id = self._conn.execute(
                "SELECT id FROM documents WHERE site = ? AND doc_key = ?",
                (scope, doc_key),
            ).fetchone()[0]
            self._conn.execute("DELETE FROM pages WHERE doc_id = ?", (doc_id,))
            self._conn.executemany(
                "INSERT INTO pages (text, doc_id, page) VALUES (?, ?, ?)",
                [(text, doc_id, page) for page, text in stored_pages],
            )
            # It could be read this time, so nothing is on record against it.
            self._conn.execute(
                "DELETE FROM extraction_failures"
                " WHERE site = ? AND doc_key = ?", (scope, doc_key),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            self._rollback_quietly()
            raise

    @_mutates
    def delete_missing(
        self, scope: str, course_id: int, keep_keys: set[str],
    ) -> int:
        """Delete a course's documents whose key is not in *keep_keys*.

        Used by full-course builds to reconcile files deleted or
        renamed on Moodle. Returns the number of documents removed
        (their pages are removed with them).

        *keep_keys* are sanitized as they would be on the way in, and
        compared with the keys as stored, so the two sides only agree
        once :meth:`scrub_keys` has moved whatever an earlier Worsaga
        stored under another key. The build runs that first.
        """
        return self.reconcile_course(scope, course_id, keep_keys)

    @_mutates
    def reconcile_course(
        self,
        scope: str,
        course_id: int,
        keep_keys: set[str],
        *,
        complete: bool = False,
    ) -> int:
        """Reconcile one course against *keep_keys*, and say so if *complete*.

        :meth:`delete_missing`, and — when the caller's build has every
        file the course offers in the index — the claim
        :meth:`record_course_rebuilt` makes, in **one** write
        transaction that also does the looking.

        The three used to be separate: list the course's documents,
        delete the stale ones, then record the course as rebuilt. A
        keying pass that landed in between adopted the course's older
        documents after the list had been made, so the withdrawn ones
        among them were never seen and never deleted, and the record
        arrived too late to have left them behind. Under one lock the
        pass comes either before — and what it adopted is in the list
        and reconciled — or after, and finds the record.

        Returns the number of documents removed.
        """
        keep = {sanitize_key(key) for key in keep_keys}
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            rows = self._conn.execute(
                "SELECT id, doc_key FROM documents"
                " WHERE site = ? AND course_id = ?",
                (scope, int(course_id)),
            ).fetchall()
            stale = [(doc_id,) for doc_id, doc_key in rows
                     if doc_key not in keep]
            self._conn.executemany(
                "DELETE FROM pages WHERE doc_id = ?", stale,
            )
            self._conn.executemany(
                "DELETE FROM documents WHERE id = ?", stale,
            )
            # A failure on record for a file the course no longer offers
            # is a record of nothing.
            gone = [
                (scope, doc_key) for (doc_key,) in self._conn.execute(
                    "SELECT doc_key FROM extraction_failures"
                    " WHERE site = ? AND course_id = ?",
                    (scope, int(course_id)),
                ).fetchall() if doc_key not in keep
            ]
            self._conn.executemany(
                "DELETE FROM extraction_failures"
                " WHERE site = ? AND doc_key = ?", gone,
            )
            if complete:
                self._record_rebuilt_locked(scope, course_id)
            self._conn.execute("COMMIT")
        except BaseException:
            self._rollback_quietly()
            raise
        return len(stale)

    # ── Search ────────────────────────────────────────────────────

    def search(
        self,
        scope: str | None,
        query: str,
        *,
        course_id: int | None = None,
        course_shortname: str | None = None,
        limit: int = 20,
        exclude_course_ids: tuple[int, ...] = (),
    ) -> list[dict[str, Any]]:
        """Return best-matching pages for *query*, most relevant first.

        Each hit carries course/section/file context, the 1-based
        ``page``, a bracket-highlighted ``snippet``, and a relevance
        ``score`` (higher is better).

        A ``None`` *scope* means the caller could not work out whose
        documents to search, and the answer is no hits — never every
        account's hits, which is what leaving the filter off would do.
        Documents of the courses in *exclude_course_ids* are not searched.
        """
        match = fts_match_expression(query)
        if not match or scope is None:
            return []
        where, params = self._match_filter(
            match, scope, course_id, course_shortname,
            exclude=exclude_course_ids,
        )
        sql = (
            "SELECT d.course_id, d.course_shortname, d.section_name,"
            " d.module_name, d.file_name, d.file_type, d.view_url,"
            " pages.page, snippet(pages, 0, '[', ']', ' ... ', 12),"
            " bm25(pages)"
            f" FROM pages JOIN documents d ON d.id = pages.doc_id{where}"
            " ORDER BY bm25(pages) LIMIT ?"
        )
        params.append(max(1, int(limit)))
        rows = self._run_search(sql, params)
        return [
            {
                "course_id": row[0],
                "course_shortname": row[1],
                "section_name": row[2],
                "module_name": row[3],
                "file_name": row[4],
                "file_type": row[5],
                "view_url": row[6],
                "page": row[7],
                "snippet": row[8],
                # bm25() returns lower-is-better negatives; flip so a
                # bigger score always means a better match.
                "score": round(-row[9], 4),
            }
            for row in rows
        ]

    def count_matches(
        self,
        scope: str | None,
        query: str,
        course_ids: tuple[int, ...],
        *,
        course_id: int | None = None,
        course_shortname: str | None = None,
    ) -> int:
        """Count the pages matching *query* in the courses *course_ids*.

        What a search that left those courses out did not show, so that
        it can say so.
        """
        match = fts_match_expression(query)
        if not match or scope is None or not course_ids:
            return 0
        where, params = self._match_filter(
            match, scope, course_id, course_shortname,
        )
        where += f" AND d.course_id IN ({', '.join('?' for _ in course_ids)})"
        params.extend(int(value) for value in course_ids)
        rows = self._run_search(
            "SELECT COUNT(*) FROM pages JOIN documents d"
            f" ON d.id = pages.doc_id{where}", params,
        )
        return int(rows[0][0]) if rows else 0

    @_reads
    def indexed_courses(self, scope: str | None) -> list[dict[str, Any]]:
        """Return the courses of *scope* this index holds documents of.

        One entry for each code a course's documents store, in id order:
        a course renamed since some of them were indexed has two. Nothing
        for a ``None`` *scope*.
        """
        if scope is None:
            return []
        rows = self._conn.execute(
            "SELECT DISTINCT course_id, course_shortname FROM documents"
            " WHERE site = ? ORDER BY course_id, course_shortname",
            (scope,),
        ).fetchall()
        return [
            {"id": int(course_id), "shortname": str(shortname or "")}
            for course_id, shortname in rows
        ]

    @staticmethod
    def _match_filter(
        match: str,
        scope: str,
        course_id: int | None,
        course_shortname: str | None,
        *,
        exclude: tuple[int, ...] = (),
    ) -> tuple[str, list[Any]]:
        """Return the WHERE clause and parameters every search shares."""
        where = " WHERE pages MATCH ? AND d.site = ?"
        params: list[Any] = [match, scope]
        if course_id is not None:
            where += " AND d.course_id = ?"
            params.append(int(course_id))
        if course_shortname:
            # Both sides as the course listing shows a code, so a code
            # copied off it finds documents stored with the site's own
            # spacing, by this build or an earlier one.
            where += f" AND {_LISTED_CODE_SQL}(d.course_shortname) = ?"
            params.append(_listed_code(course_shortname))
        if exclude:
            where += f" AND d.course_id NOT IN ({', '.join('?' for _ in exclude)})"
            params.extend(int(value) for value in exclude)
        return where, params

    def _run_search(self, sql: str, params: list[Any]) -> list[Any]:
        """Run a full-text query, turning SQLite's refusals into the index's."""
        try:
            return self._conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if _is_fts_format_error(exc):
                raise IndexFormatError(_fts_format_message()) from exc
            if self.refuses_writes is not None and _is_missing_schema(exc):
                raise TextIndexError(
                    self._unreadable_refusal.format(path=self.path)
                ) from exc
            raise TextIndexError(f"search failed: {exc}") from exc

    # ── Enrolment ─────────────────────────────────────────────────

    @_reads
    def unenrolled_courses(self, scope: str | None) -> dict[int, dict[str, Any]]:
        """Return the courses *scope*'s account is no longer enrolled in.

        The index's own record, in the cache's shape
        (:meth:`worsaga.cache.CacheStore.unenrolled_courses`).
        """
        if scope is None:
            return {}
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?",
            (f"{UNENROLLED_META_PREFIX}{scope}",),
        ).fetchone()
        return {} if row is None else parse_unenrolled(row[0])

    @_mutates
    def apply_enrolment(
        self,
        scope: str,
        enrolled: dict[int, str],
        *,
        now: int,
        disappeared_days: int,
        keep_unenrolled: bool,
    ) -> dict[str, Any]:
        """Mark and unmark courses against a complete course list, and expire.

        The index's :meth:`worsaga.cache.CacheStore.apply_enrolment`, with
        the expiry in the same transaction: a course this index holds
        documents (or a failure record) for that *enrolled* leaves out is
        marked as of *now*, a marked course back in it is unmarked, and a
        course marked more than *disappeared_days* ago (``0`` = never)
        loses its documents, their pages and its failure records, unless
        *keep_unenrolled*. *enrolled* must be complete; see
        :func:`worsaga.sync.complete_enrolment`.

        Returns ``unenrolled``, ``restored`` and ``deleted`` (courses) and
        ``documents_removed``.
        """
        now = int(now)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            marks = self.unenrolled_courses(scope)
            restored = [
                {"course_id": course_id,
                 "course_shortname": enrolled[course_id] or marks[course_id]["shortname"]}
                for course_id in sorted(marks) if course_id in enrolled
            ]
            for course in restored:
                del marks[course["course_id"]]
            known: dict[int, str] = {}
            for course_id, shortname in self._conn.execute(
                "SELECT DISTINCT course_id, course_shortname FROM documents"
                " WHERE site = ?", (scope,),
            ).fetchall():
                if course_id_of(course_id) is not None and not known.get(course_id):
                    known[int(course_id)] = str(shortname or "")
            if self._has_table("extraction_failures"):
                for (course_id,) in self._conn.execute(
                    "SELECT DISTINCT course_id FROM extraction_failures"
                    " WHERE site = ?", (scope,),
                ).fetchall():
                    if course_id_of(course_id) is not None:
                        known.setdefault(int(course_id), "")
            lost = []
            for course_id in sorted(known):
                if course_id in enrolled or course_id in marks:
                    continue
                marks[course_id] = {"shortname": known[course_id], "since": now}
                lost.append({
                    "course_id": course_id,
                    "course_shortname": known[course_id], "since": now,
                })
            deleted: list[dict[str, Any]] = []
            documents_removed = 0
            if disappeared_days > 0 and not keep_unenrolled:
                horizon = now - disappeared_days * 86400
                for course_id in sorted(marks):
                    if marks[course_id]["since"] > horizon:
                        continue
                    documents_removed += self._conn.execute(
                        "SELECT COUNT(*) FROM documents"
                        " WHERE site = ? AND course_id = ?", (scope, course_id),
                    ).fetchone()[0]
                    self._conn.execute(
                        "DELETE FROM pages WHERE doc_id IN (SELECT id FROM"
                        " documents WHERE site = ? AND course_id = ?)",
                        (scope, course_id),
                    )
                    self._conn.execute(
                        "DELETE FROM documents WHERE site = ? AND course_id = ?",
                        (scope, course_id),
                    )
                    if self._has_table("extraction_failures"):
                        self._conn.execute(
                            "DELETE FROM extraction_failures"
                            " WHERE site = ? AND course_id = ?",
                            (scope, course_id),
                        )
                    deleted.append({
                        "course_id": course_id,
                        "course_shortname": marks[course_id]["shortname"],
                    })
                for course in deleted:
                    del marks[course["course_id"]]
            if lost or restored or deleted:
                key = f"{UNENROLLED_META_PREFIX}{scope}"
                if marks:
                    self._set_meta(key, encode_unenrolled(marks))
                else:
                    self._conn.execute("DELETE FROM meta WHERE key = ?", (key,))
            self._conn.execute("COMMIT")
        except BaseException:
            self._rollback_quietly()
            raise
        return {
            "unenrolled": lost, "restored": restored, "deleted": deleted,
            "documents_removed": int(documents_removed),
        }

    # ── Stats ─────────────────────────────────────────────────────

    @_reads
    def stats(self, scope: str | None) -> dict[str, Any]:
        """Return index coverage under *scope* (documents, pages, courses).

        Counts only this account's documents, so "nothing indexed yet" is
        an honest answer for an account that has not indexed anything even
        when the file is full of somebody else's. A ``None`` scope counts
        nothing, for the reason :meth:`search` gives.
        """
        return _coverage(self._conn, scope)


# ── Build orchestration ──────────────────────────────────────────


#: The SQL name :func:`_listed_code` is registered under on a connection.
_LISTED_CODE_SQL = "worsaga_listed_code"


def _listed_code(value: Any) -> str:
    """Return a short code as the course listing shows it, for comparing.

    The spelling the course lookup compares (:func:`worsaga.courses.
    shown_course_code`), in Python's lower case: SQLite's ``lower`` folds
    ASCII only.
    """
    return shown_course_code(value).lower()


def _supported(material: dict[str, Any]) -> bool:
    name = str(material.get("file_name", ""))
    return PurePosixPath(name).suffix.lower() in SUPPORTED_EXTENSIONS


def _fetchable(file_url: Any) -> bool:
    """Whether *file_url* is something a download could be asked for.

    Can be asked for, not will be: the client still refuses a link that
    does not lead to the site (``invalid_url``).
    """
    return isinstance(file_url, str) and bool(file_url.strip())


#: :class:`~worsaga.client.DownloadError` codes for a download refused
#: here, before any request left: by the client, for a link that does not
#: lead to the site, and by the MCP server's download policy. Neither is a
#: file fetched from anybody's Moodle, which is what the budget counts.
_REFUSED_BEFORE_ANY_REQUEST = frozenset({"invalid_url", "download_refused"})


#: What ``index`` reports for an index this build cannot read at all.
_NO_STATS = {"documents": 0, "pages": 0, "courses": 0, "last_indexed_at": None}


def _coverage(conn: sqlite3.Connection, scope: str | None) -> dict[str, Any]:
    """Count the documents, pages and courses indexed under *scope*."""
    docs, pages, courses, last = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(page_count), 0),"
        " COUNT(DISTINCT course_id), MAX(indexed_at)"
        " FROM documents WHERE site = ?",
        (scope,),
    ).fetchone()
    return {
        "documents": int(docs),
        "pages": int(pages),
        "courses": int(courses),
        "last_indexed_at": int(last) if last is not None else None,
    }


def _document_counts(
    conn: sqlite3.Connection, tables: tuple[str, ...] = ("documents",),
) -> list[dict[str, Any]]:
    """Count the documents and pages indexed under each key.

    One entry per key that holds documents or carries an account stamp,
    sorted by key: ``key``, ``rows`` (documents), ``pages``, and
    ``principal`` — the user id the index's own stamp records for that
    key, or ``None`` when no stamp names anybody. The index's
    :func:`worsaga.cache._row_counts`, which is where the shape comes
    from.
    """
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    try:
        stamps = _principal_stamps(conn)
        counts: dict[str, tuple[int, int]] = {key: (0, 0) for key in stamps}
        for key, documents, pages in conn.execute(
            "SELECT site, COUNT(*), COALESCE(SUM(page_count), 0)"
            " FROM documents GROUP BY site"
        ).fetchall():
            counts[str(key)] = (int(documents), int(pages))
    finally:
        if own and conn.in_transaction:
            conn.execute("COMMIT")
    return [
        {
            "key": key, "rows": counts[key][0], "pages": counts[key][1],
            "principal": stamps.get(key),
        }
        for key in sorted(counts)
    ]


def stored_row_counts(
    path: str | Path | None = None,
) -> list[dict[str, Any]] | None:
    """Count what the index at *path* holds for each account, read-only.

    Nothing is created, migrated or re-permissioned. ``None`` when there
    is no index there; raises
    :class:`worsaga.cache.StoreUnreadableError` when there is one and it
    cannot be counted. See :func:`worsaga.cache.stored_row_counts`.
    """
    target = Path(path) if path else default_index_path()
    return _count_read_only(target, ("documents",), _document_counts)


def _coverage_without_opening(
    index_path: Path, scope: str | None,
) -> dict[str, Any]:
    """Return coverage for an index this build is not going to write to.

    Read through a read-only connection, never through the store: a
    build that has been refused must not create the file, tighten its
    permissions or initialise it on the way to reporting that it did
    nothing. Anything that cannot be read counts as nothing.
    """
    try:
        conn = _open_read_only(index_path)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return dict(_NO_STATS)
    if conn is None:
        return dict(_NO_STATS)
    try:
        return _coverage(conn, scope)
    except sqlite3.Error:
        return dict(_NO_STATS)
    finally:
        conn.close()


def _running_version() -> str:
    """Return the version of the Worsaga that is running."""
    from worsaga import __version__

    return str(__version__)


def _unreadable(result: dict[str, Any]) -> list[str]:
    """Return why an extraction result is a file that could not be read.

    Empty when it could. The extractor reports failure in two shapes and
    success with nothing to show in a third, and only the third is a
    document:

    - no pages and a reason — the file could not be opened as what its
      name says it is;
    - pages, every one of them empty, and a reason with one of them at
      least — it opened, and then a slide or page failed. A deck with one
      unparseable slide comes back like this, with nothing said at the top
      level, and used to be stored as an indexed file with no text. A page
      that is meant to be blank beside it does not make the text less
      gone;
    - anything else, including no pages and no reason, or empty pages
      nobody complained about (a scanned deck: its warning is about the
      file as a whole, not a page) — read, and this is what was in it.
    """
    pages = result.get("pages") or []
    if not pages:
        return [str(reason) for reason in result.get("warnings") or []]
    reasons: list[str] = []
    for page in pages:
        if str(page.get("text", "")).strip():
            return []
        reasons.extend(str(reason) for reason in page.get("warnings") or [])
    return list(dict.fromkeys(reasons))


def _unread_pages(result: dict[str, Any]) -> list[tuple[Any, list[str]]]:
    """Return the pages of a readable file that could not be read, with why.

    Failed in the sense :func:`_unreadable` uses for a page: no text, and
    a reason of its own. The file is still indexed when another page was
    read; these are what its index entry is without.
    """
    return [
        (page.get("page", number), [str(reason) for reason in page["warnings"]])
        for number, page in enumerate(result.get("pages") or [], 1)
        if page.get("warnings") and not str(page.get("text", "")).strip()
    ]


def _unread_pages_said(unread: list[tuple[Any, list[str]]], total: int) -> str:
    """Say which pages of an indexed file could not be read, and why."""
    shown = ", ".join(str(number) for number, _ in unread[:10])
    if len(unread) > 10:
        shown += f" and {len(unread) - 10} more"
    why = " ".join(dict.fromkeys(
        reason for _, reasons in unread for reason in reasons
    ))
    return (
        f"indexed without {len(unread)} of its {total} pages, which could "
        f"not be read (page{'s' if len(unread) > 1 else ''} {shown}): {why}"
    )


def build_text_index(
    client: "MoodleClient",
    *,
    course_id: int | None = None,
    week: int | str | None = None,
    index_path: str | Path | None = None,
    max_files: int = INDEX_MAX_FILES_PER_RUN,
    now: int | None = None,
    on_file: Callable[[str], None] | None = None,
    course: int | str | None = None,
) -> dict[str, Any]:
    """Fetch, extract, and index material text for one or all courses.

    Files are fetched in memory through the authenticated client and
    their per-page text stored in the local FTS5 index. Materials whose
    fingerprint (name, size, modification time) is unchanged since the
    last build are skipped without a fetch. At most *max_files* files
    are fetched per run; when the budget runs out the run reports
    ``budget_exhausted`` and the next run resumes where this one
    stopped.

    Shared by the CLI (``worsaga index``) and the MCP server
    (``build_search_index``). Returns a summary dict — courses covered,
    per-outcome file counts, pages indexed, warnings, and the index
    path. **No tokens or authenticated URLs are stored or returned.**

    The summary carries an ``outcome``, on the pattern of
    :func:`worsaga.sync.run_sync`, because zero counts alone cannot tell
    a build that found nothing new from a build that did not happen:

    - ``success`` — no course that was tried failed (which includes
      finding nothing to index). Not the same as finished: with
      ``budget_exhausted`` set, the file budget stopped the run before
      the later files and courses were reached, and ``courses`` lists
      the ones this run did read;
    - ``partial`` — some courses' contents could not be fetched
      (``courses_failed`` says how many);
    - ``failed`` — nothing could be indexed at all, with a
      ``failure_reason``: ``write_refused`` (the index was written by a
      newer Worsaga, or could not be read; ``write_refused`` is also
      ``True``. The index is looked at before the first request, so one
      refused there cost none; one that only refused when it was opened,
      after that look, had its course list fetched first),
      ``unverified_account`` (no Moodle account was verified, so there
      is nobody to file documents
      under), ``week_not_found`` (no course that was read has a section
      for *week*), or ``fetch_failed`` (the course list could not be
      fetched, or every course's contents could not be). A ``fetch_failed``
      result also carries ``failure_class``, the coarse reason
      ``run_sync`` reports the same way: ``auth``, ``network``,
      ``rate_limited``, ``service_disabled`` or ``other``.

    A course whose contents reply is not a list of sections counts as a
    course that could not be fetched: it is not an empty course, and
    nothing indexed for it is removed.

    Individual files that fail to download or extract do not change the
    outcome; they are counted in ``files_failed`` and named in
    ``warnings``, so a build in which every file failed is still a
    ``success`` with nothing indexed. A file whose text could not be
    extracted is one of them: whatever the index already held for it is
    kept, and the failure is remembered against the file's fingerprint
    and this Worsaga's version
    (:meth:`TextIndexStore.record_extraction_failure`). Until one of
    those changes the file is not downloaded again; it is still counted
    as failed and named, in a warning that says it has not changed.

    *course* names one course the way a person would — an id, a short
    code, an unambiguous prefix — and is resolved here, against the
    course list this build fetches anyway, by the rules every other
    surface uses (:func:`worsaga.courses.resolve_course_id`, whose
    errors are raised unchanged). Resolved by the caller instead, the
    lookup was a second request for the same list and happened outside
    everything above: with the list unreachable, a build that named a
    course raised where one that named none returned ``fetch_failed``.
    *course_id* is for a caller that already holds a confirmed id.
    """
    started_at = int(time.time()) if now is None else int(now)
    site = client.base_url
    warnings: list[str] = []
    # Fabricated documents never land in the user's real index; see
    # :func:`demo_index_path`.
    index_path = _resolved_index_path(
        index_path, demo=bool(getattr(client, "is_demo", False)),
    )

    store_path = Path(index_path) if index_path else default_index_path()

    indexed = unchanged = failed = unsupported = removed = 0
    pages_indexed = courses_failed = 0
    budget_exhausted = False
    #: Whether a course read this run has the week asked for.
    week_found = False
    failure_reason: str | None = None
    failures: list[str] = []
    covered: list[dict[str, Any]] = []
    courses: list[dict[str, Any]] = []
    enrolment: dict[str, Any] = {"checked": False}

    def _summary(stats: dict[str, Any], resolved_path: str) -> dict[str, Any]:
        """Return the result, from wherever the build got to."""
        nonlocal failure_reason
        if budget_exhausted:
            warnings.append(
                f"file budget reached ({max_files} fetches); run the index "
                "again to continue where this run stopped."
            )
        if failure_reason is None and courses and courses_failed == len(courses):
            # Every course was tried and none could be read. The counts
            # are all zero, exactly as they are for a build with nothing
            # new.
            failure_reason = "fetch_failed"
        if (
            failure_reason is None and week is not None and not week_found
            and (covered or not courses)
        ):
            # Every course that could be read was looked at, and none has
            # such a section. "Indexed", with counts of zero, read as a
            # week with nothing in it. It is said of the week, and is why
            # the build failed, only when no course went unread.
            named = covered[0] if len(courses) == 1 else None
            warnings.append(week_not_found_message(
                week, (named["course_shortname"] or named["course_id"])
                if named else "",
            ))
            if not courses_failed:
                failure_reason = "week_not_found"
        if failure_reason is not None:
            outcome = "failed"
        else:
            outcome = "partial" if courses_failed else "success"
        summary: dict[str, Any] = {
            "site": site,
            "indexed_at": started_at,
            "outcome": outcome,
            # Whether the local store was what said no. Always present,
            # so a caller reads it rather than testing for it.
            "write_refused": failure_reason == "write_refused",
            "courses": covered,
            "courses_failed": courses_failed,
            "files_indexed": indexed,
            "files_unchanged": unchanged,
            "files_failed": failed,
            "files_removed": removed,
            "files_skipped_unsupported": unsupported,
            "pages_indexed": pages_indexed,
            "budget_exhausted": budget_exhausted,
            "index": stats,
            # Which courses this account has left, and what retention
            # removed of them; not something indexed or found on Moodle.
            "enrolment": enrolment,
            "warnings": warnings,
            "index_path": resolved_path,
        }
        if failure_reason is not None:
            summary["failure_reason"] = failure_reason
        if failure_reason == "fetch_failed":
            summary["failure_class"] = worst_failure_class(failures)
        # Belt-and-braces: nothing here should carry tokens, but every
        # returned string passes through the same redaction as storage.
        return sanitize_payload(summary)

    def _refused(why: str) -> dict[str, Any]:
        """Return the result of a build the index would take nothing from.

        Without opening the store. Opening is not a neutral act — it
        creates a file that is not there and initialises one that is —
        and a build that has been told no has no business doing either
        on its way to saying so.
        """
        nonlocal failure_reason
        # Not the same thing as an unverified run, and not the same
        # remedy either — see the sibling branch in ``run_sync``.
        logger.warning("Nothing was indexed: %s", why)
        warnings.append(f"nothing was indexed: {why}")
        failure_reason = "write_refused"
        principal = known_principal(client)
        scope = None if principal is None else scope_key(site, principal)
        return _summary(
            _coverage_without_opening(store_path, scope), str(store_path),
        )

    # Asked before the first request, from a read-only look at the version
    # marker. An index this build will not write into makes the course
    # list, every course's contents, and every download pointless, and
    # each of those is a request to somebody else's server.
    refusal = write_refusal(index_path)
    if refusal is not None:
        return _refused(refusal)

    try:
        enrolled = client.get_courses()
    except MoodleWriteAttemptError:
        # Safety invariant — never downgraded to a warning.
        raise
    except Exception as exc:
        # The same answer ``run_sync`` gives when it cannot list the
        # courses: an outcome a caller can branch on, not an exception
        # that leaves a structured caller with nothing to parse.
        logger.warning("index course discovery failed: %s", exc)
        warnings.append(f"courses: {exc}")
        failures.append(classify_failure(exc))
        failure_reason = "fetch_failed"
        principal = known_principal(client)
        scope = None if principal is None else scope_key(site, principal)
        return _summary(
            _coverage_without_opening(store_path, scope), str(store_path),
        )
    if course is not None:
        course_id = resolve_course_id(client, course, courses=enrolled)
    courses = [
        course for course in enrolled
        if course.get("id")
        and (course_id is None or course["id"] == course_id)
    ]
    if course_id is not None and not courses:
        raise ValueError(f"no enrolled course with id {course_id}")

    try:
        opened = TextIndexStore(index_path)
    except (IndexUnreadableError, IndexFormatError) as exc:
        # Readable a moment ago and not now, or never by this SQLite; the
        # courses were fetched for nothing, and nothing is written.
        return _refused(str(exc))
    with opened as store:
        # Before the first document is written, and read here rather than
        # earlier: the course list above is an authenticated call that
        # injects the user id, so reaching this point with data means the
        # identity is verified. Everything below is written under this
        # account's scope, and there is no scope to write under without
        # one.
        principal = known_principal(client)
        scope = None if principal is None else scope_key(site, principal)
        if store.refuses_writes is not None:
            # The store is the authority; the look above was overtaken by
            # another process, and the courses were fetched for nothing.
            logger.warning("Nothing was indexed: %s", store.refuses_writes)
            warnings.append(f"nothing was indexed: {store.refuses_writes}")
            failure_reason = "write_refused"
            courses = []
        else:
            # A keying pass that deferred itself when the store opened (a
            # contended write) gets one more try before this build writes
            # beside the documents it has not moved yet. Landing it now
            # means the build finds them under the account's key and
            # skips every unchanged file; left waiting, each of them is
            # fetched from Moodle a second time.
            store._namespace_legacy_documents()
            if scope is None or not store.bind_principal(scope, principal):
                logger.warning(
                    "The account behind this run was never verified, so the "
                    "documents it fetched could not be attributed to anybody; "
                    "nothing was indexed into %s.", store.path,
                )
                warnings.append(
                    "nothing was indexed: this run verified no Moodle "
                    "account, and every indexed document is filed under the "
                    "account that fetched it"
                )
                failure_reason = "unverified_account"
                courses = []
            else:
                # Documents an earlier Worsaga stored under a key that
                # carried a credential move to the key they would be
                # written under now, before anything is looked up or
                # reconciled by it.
                store.scrub_keys(scope)
                # The course list above is the whole enrolment, whatever
                # course this build was asked for, so it says which of
                # the courses indexed here this account has left.
                whole = complete_enrolment(enrolled)
                if whole is not None:
                    policy = resolve_retention()
                    enrolment = {"checked": True, **store.apply_enrolment(
                        scope, whole, now=started_at,
                        disappeared_days=(
                            0 if policy["problems"]
                            else policy["disappeared_days"]
                        ),
                        keep_unenrolled=policy["keep_unenrolled"],
                    )}
        fetches = 0
        for course in courses:
            cid = course["id"]
            # Printable, like every file name below: it goes into
            # warnings a terminal has to be able to show.
            shortname = storable_text(str(course.get("shortname", "")))
            try:
                sections = client.get_course_contents(cid)
            except MoodleWriteAttemptError:
                # Safety invariant — never downgraded to a warning.
                raise
            except Exception as exc:
                warnings.append(f"{shortname or cid}: contents fetch failed: {exc}")
                failures.append(classify_failure(exc))
                courses_failed += 1
                continue
            # A reply that is not shaped like a course's contents is a
            # fetch that failed, not a course with nothing in it. Read
            # as empty, it had every document indexed for the course
            # deleted as withdrawn — and, while a keying pass was
            # waiting, the course recorded as rebuilt in full on top of
            # that. A real empty course is still an empty course; see
            # :func:`worsaga.sync.course_sections`.
            materials = None
            unreadable = "the reply was not a list of course sections"
            try:
                course_sections(sections)
            except CourseContentsError as exc:
                logger.debug("course %s: %s", cid, exc)
            else:
                try:
                    if week is None:
                        materials = extract_materials(
                            sections, cid, base_url=client.base_url,
                            whole_course=True,
                        )
                    else:
                        materials = get_section_materials(
                            sections, cid, week, base_url=client.base_url,
                        )
                        week_found = week_found or bool(
                            sections_matching_week(sections, week),
                        )
                except FileRecordError as exc:
                    unreadable = str(exc)
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    logger.debug(
                        "course %s: contents could not be read: %s", cid, exc,
                    )
            if materials is None:
                warnings.append(
                    f"{shortname or cid}: contents fetch failed: {unreadable}"
                )
                failures.append("other")
                courses_failed += 1
                continue
            # Moodle sends a link with every file a user may download. A
            # file this index would hold, listed without one, is a reply
            # that did not arrive intact, not a file that went away: left
            # out of what was observed, its indexed copy was deleted below
            # as withdrawn. The course is not read from a reply like that.
            unlinked = next(
                (
                    material for material in materials
                    if _supported(material)
                    and not _fetchable(material.get("file_url"))
                ),
                None,
            )
            if unlinked is not None:
                warnings.append(
                    f"{shortname or cid}: contents fetch failed: the reply "
                    f"listed {storable_text(str(unlinked.get('file_name', '')))}"
                    " without a link to download it from"
                )
                failures.append("other")
                courses_failed += 1
                continue
            covered.append({"course_id": cid, "course_shortname": shortname})

            # Every supported material enumerated this run — including
            # ones the fetch budget will skip — counts as still present
            # for deletion reconciliation.
            observed_keys = {
                f"{cid}:{material.get('dedupe_key', '')}"
                for material in materials
                if material.get("file_url") and _supported(material)
            }
            # Whether every file this course offers is in the index once
            # the loop below ends. One failed download is enough to say
            # no: that file's older copy, if there is one, is still the
            # best the index has.
            course_complete = week is None

            for material in materials:
                if not material.get("file_url") or not _supported(material):
                    unsupported += 1
                    continue
                doc_key = f"{cid}:{material.get('dedupe_key', '')}"
                fingerprint = material_fingerprint(material)
                if store.get_fingerprint(scope, doc_key) == fingerprint:
                    unchanged += 1
                    continue
                file_name = str(material.get("file_name", ""))
                # For everything said about the file. A name SQLite will
                # not bind is one a terminal will not print either.
                shown_name = storable_text(file_name)
                if store.extraction_failed_before(scope, doc_key, fingerprint):
                    # The same bytes this same build could not read.
                    # Asking the server for them again would cost a
                    # download and a place in the budget for an answer
                    # already known. Still a failed file, and still not
                    # a finished course.
                    failed += 1
                    course_complete = False
                    warnings.append(
                        f"{shortname or cid}: {shown_name}: not fetched - it "
                        "has not changed since its text could not be "
                        "extracted"
                    )
                    continue
                if fetches >= max_files:
                    budget_exhausted = True
                    course_complete = False
                    break
                fetches += 1

                if on_file is not None:
                    on_file(shown_name)
                try:
                    data = client.download_file(material["file_url"])
                except DownloadError as exc:
                    if exc.code in _REFUSED_BEFORE_ANY_REQUEST:
                        # Nothing was fetched, so nothing is spent. Charged,
                        # a file refused on every run held the place of the
                        # one after it, run after run, and a build of one
                        # file never reached a file it could read.
                        fetches -= 1
                    failed += 1
                    course_complete = False
                    warnings.append(f"{shortname or cid}: {shown_name}: {exc}")
                    continue
                if not data:
                    failed += 1
                    course_complete = False
                    warnings.append(
                        f"{shortname or cid}: {shown_name}: empty download"
                    )
                    continue

                try:
                    result = extract_file_structured(
                        data, file_name, max_chars=MAX_TEXT_PER_FILE,
                        clean=True,
                    )
                except Exception as exc:
                    # One file's parser giving up in a way nobody
                    # foresaw (an XML declaration naming an encoding
                    # that does not exist raises ``LookupError``) is
                    # that file's failure, not the end of the build.
                    logger.debug("extraction of %r raised", shown_name,
                                 exc_info=True)
                    result = {"warnings": [
                        "text could not be extracted "
                        f"({type(exc).__name__})"
                    ]}
                pages = [
                    (page.get("page", 0), page.get("text", ""))
                    for page in result.get("pages") or []
                ]
                reasons = _unreadable(result)
                unread = [] if reasons else _unread_pages(result)
                for warning in dict.fromkeys([
                    *(result.get("warnings") or []), *reasons,
                    *([_unread_pages_said(unread, len(pages))] if unread else []),
                ]):
                    warnings.append(
                        f"{shortname or cid}: {shown_name}: {warning}"
                    )
                if reasons:
                    # A failed file, not an indexed one: storing it
                    # would replace whatever the index already held for
                    # it with nothing. What is recorded instead is only
                    # that it failed, so that the next build does not
                    # download the same bytes to find out again.
                    store.record_extraction_failure(
                        scope, doc_key, cid, fingerprint, now=started_at,
                    )
                    failed += 1
                    course_complete = False
                    continue
                store.upsert_document(
                    scope, doc_key, fingerprint,
                    {
                        "course_id": cid,
                        "course_shortname": shortname,
                        "section_name": material.get("section_name", ""),
                        "module_name": material.get("module_name", ""),
                        "file_name": file_name,
                        "file_type": result.get("file_type", ""),
                        "view_url": material.get("view_url", ""),
                    },
                    pages,
                    now=started_at,
                )
                indexed += 1
                pages_indexed += sum(1 for _, text in pages if text.strip())

            if week is None:
                # Full-course build: the material list above is the
                # complete truth for this course (even when the fetch
                # budget stopped mid-course), so anything indexed that
                # is no longer listed was deleted or renamed on Moodle.
                # Week-scoped builds see only a slice and never delete.
                #
                # *complete* is said only now, and only for this course:
                # its documents are current and complete, so an older
                # copy still waiting to be re-keyed is stale. Nothing is
                # claimed for a course this run filtered out, could not
                # fetch, or did not finish. Reconciled and recorded in
                # one transaction; see :meth:`reconcile_course`.
                removed += store.reconcile_course(
                    scope, cid, observed_keys, complete=course_complete,
                )
            if budget_exhausted:
                break

        try:
            stats = store.stats(scope)
        except TextIndexError:
            # Only an index this build has just declined to write into
            # can fail here, for want of a table a newer format dropped.
            stats = dict(_NO_STATS)
        resolved_path = str(store.path)

    return _summary(stats, resolved_path)


def _exactly_named(code: str, courses: list[dict[str, Any]]) -> set[int]:
    """Return the ids among *courses* listed under *code* itself."""
    wanted = _listed_code(code)
    return {
        course["id"] for course in courses
        if _listed_code(course["shortname"]) == wanted
    }


def _courses_named(code: str, courses: list[dict[str, Any]]) -> list[int]:
    """Return the ids among *courses* that *code* names, in id order.

    A code as a listing shows it first, digits included, and then by the
    rules :func:`worsaga.courses.resolve_course_id` has for a code cut
    short. No id for a code that names none.
    """
    exact = _exactly_named(code, courses)
    if exact or numeric_course_id(code) is not None:
        return sorted(exact)
    try:
        return [resolve_course_id(None, code, courses=courses)]
    except CourseAmbiguousError as exc:
        return sorted({course["id"] for course in exc.candidates})
    except CourseResolutionError:
        return []


def _ambiguous_code(
    code: str, indexed: list[dict[str, Any]], ids: list[int],
) -> CourseAmbiguousError:
    """Return the error for a *code* that names several indexed courses."""
    matched = {
        course["id"]: course for course in indexed if course["id"] in ids
    }
    named = ", ".join(
        f"{shown_course_code(course['shortname'])} (id {course['id']})"
        for course in matched.values()
    )
    return CourseAmbiguousError(
        code, list(matched.values()),
        f"'{shown_course_code(code)}' names more than one indexed course: "
        f"{named}. Use the numeric id.",
    )


def search_text_index(
    site: str,
    query: str,
    *,
    course_id: int | None = None,
    course_shortname: str | None = None,
    limit: int = 20,
    index_path: str | Path | None = None,
    principal: int | None = None,
    include_unenrolled: bool = False,
) -> dict[str, Any]:
    """Search the local index (no network) and return hits plus coverage.

    The ``index`` stats let callers distinguish "no match" from "nothing
    indexed yet" and prompt for a ``worsaga index`` run, and
    ``course_indexed`` does the same for the course asked about (``None``
    when none was), and ``course`` is that course as it is indexed, since
    a code cut short can name one the caller did not mean.
    *course_shortname* is read as every other command
    reads a course code; one that names no indexed course raises
    :class:`worsaga.courses.CourseNotMatchedError`, unless nothing at all
    is indexed.

    Courses the account is no longer enrolled in are not searched unless
    *include_unenrolled*. The result names them (``unenrolled_courses``)
    and counts the matching pages that were left out (``hits_hidden``),
    so a course that seems to have vanished from the results can be
    explained rather than wondered about.

    *principal* is the verified user id when the calling process already
    knows one (see :func:`worsaga.principal.known_principal`), and it
    names the scope searched exactly. Callers that cannot supply one
    without a network request must pass ``None`` — this function's
    contract is that it never contacts Moodle — and the scope is then
    resolved from the index itself: the single account's documents it
    holds for this site, or nothing when it holds several sets and cannot
    tell which is asking. Nothing is ever searched across accounts.

    A search of the demo site reads the demo index, so ``worsaga --demo
    search-text`` finds what ``worsaga --demo index`` built. The site is
    what decides, because this function has no client to ask and must not
    acquire one.
    """
    index_path = _resolved_index_path(
        index_path, demo=canonical_origin(site) == canonical_origin(DEMO_BASE_URL),
    )
    with TextIndexStore(index_path) as store:
        scope = store.read_scope(site, principal)
        store.check_principal(scope, principal)
        marks = store.unenrolled_courses(scope)
        hidden = () if include_unenrolled else tuple(sorted(marks))
        #: The courses left that were asked about, for the count of what
        #: was held back: all of them when no course was named.
        left = hidden
        indexed = store.indexed_courses(scope)
        named = course_shortname is not None and course_id is None
        if named:
            if not shown_course_code(course_shortname):
                # Nothing but spaces, which is also how a course without a
                # code is stored. Refused as every other command does.
                resolve_course_id(None, course_shortname, courses=[])
            # Read by the rules every other command reads a course by, but
            # against the courses indexed here, so that this stays a
            # search that contacts nobody. Only courses this search would
            # show are candidates first: a course left keeps its code
            # while its text waits out the window, and a course taken
            # since under that code is the one meant.
            # But a code that is one course's own is never read as the
            # start of another's, whichever of the two was left.
            current = [c for c in indexed if c["id"] not in hidden]
            gone = [c for c in indexed if c["id"] in hidden]
            exact = _exactly_named(course_shortname, indexed)
            if exact:
                shown_ids = sorted(exact - set(hidden))
                left = tuple(sorted(exact & set(hidden)))
            else:
                shown_ids = _courses_named(course_shortname, current)
                left = () if shown_ids else tuple(
                    _courses_named(course_shortname, gone),
                )
            if len(shown_ids) > 1:
                raise _ambiguous_code(course_shortname, indexed, shown_ids)
            if not shown_ids and not left and indexed:
                # Said, not answered with no matches: a search that looked
                # at nothing is not a search that found nothing.
                shown = shown_course_code(course_shortname)
                codes = ", ".join(sorted({
                    shown_course_code(course["shortname"]) or str(course["id"])
                    for course in indexed if course["id"] not in hidden
                }))
                raise CourseNotMatchedError(
                    shown,
                    f"no indexed course matching '{shown}'.\n"
                    f"Indexed short-codes: {codes or '(none)'}. 'worsaga "
                    "index' adds the text of a course that is not there yet.",
                )
            # Nothing is asked of the index for a code only courses left
            # carry: they are not searched, and are counted below.
            course_id = next(iter(shown_ids or left), None)
        elif course_id is not None:
            left = tuple(cid for cid in hidden if cid == course_id)
        #: Whether the index holds anything of the course asked about, so
        #: that "no match" and "never indexed" are two answers.
        # Under the code it was asked for by, where it has had several:
        # that very one, or else one it is the start of.
        searched = max(
            (course for course in indexed if course["id"] == course_id),
            key=lambda course: (
                len(_exactly_named(course_shortname, [course]))
                + len(_courses_named(course_shortname, [course]))
            ) if named else 0,
            default=None,
        )
        course_indexed = (
            searched is not None if named or course_id is not None else None
        )
        if scope is None and len(store.scopes_for(site)) > 1:
            logger.warning(
                "The search index at %s holds documents for more than one "
                "Moodle account on %s and this search verified none of them, "
                "so it searched nothing rather than guess. A search from the "
                "command line never verifies one, so keep each account's "
                "index in a file of its own (WORSAGA_INDEX_PATH), or remove "
                "every account's documents with 'worsaga purge --index "
                "--all-accounts --yes' and index again. Through the MCP "
                "server, a "
                "sync earlier in the same session verifies the account.",
                store.path, site,
            )
        hits = store.search(
            scope, query,
            course_id=course_id,
            limit=limit,
            exclude_course_ids=hidden,
        )
        hits_hidden = store.count_matches(scope, query, left)
        #: Which courses they are in, where the code asked for names several
        #: and so cannot be used to see them.
        hidden_in = [
            cid for cid in left
            if named and len({course_id, *left}) > 1
            and store.count_matches(scope, query, (cid,))
        ]
        stats = store.stats(scope)
        resolved_path = str(store.path)
    return sanitize_payload({
        "site": site,
        "query": query,
        "hits": hits,
        "hits_hidden": hits_hidden,
        "hits_hidden_courses": hidden_in,
        "course_indexed": course_indexed,
        "course": searched,
        "unenrolled_courses": [
            {"course_id": cid, "course_shortname": mark["shortname"],
             "since": mark["since"]}
            for cid, mark in sorted(marks.items())
        ],
        "index": stats,
        "index_path": resolved_path,
    })


__all__ = [
    "INDEX_MAX_FILES_PER_RUN",
    "IndexFormatError",
    "IndexUnreadableError",
    "TextIndexError",
    "TextIndexStore",
    "build_text_index",
    "default_index_path",
    "demo_index_path",
    "fts_match_expression",
    "material_fingerprint",
    "search_text_index",
    "stored_row_counts",
    "write_refusal",
]
