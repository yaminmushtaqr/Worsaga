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
stats. So are documents it *can* attribute to an account whose scope a
build has already refilled — the migration is allowed to defer itself,
and a set that a later build has rebuilt and reconciled against Moodle
must not have a pre-migration snapshot merged back into it, or material
the user removed comes back. See :mod:`worsaga.principal` for the rules
and the one gap in them.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable

import platformdirs

from worsaga.cache import sanitize_payload
from worsaga.client import DownloadError, MoodleWriteAttemptError
from worsaga.config import _absolute_override
from worsaga.demo import DEMO_BASE_URL
from worsaga.extraction import (
    MAX_TEXT_PER_FILE,
    SUPPORTED_EXTENSIONS,
    extract_file_structured,
)
from worsaga.materials import extract_materials, get_section_materials
from worsaga.principal import (
    assert_principal,
    canonical_origin,
    is_scoped_key,
    known_principal,
    principal_meta_key,
    report_quarantine,
    report_superseded,
    resolve_read_scope,
    scope_from_meta_key,
    scope_key,
    scopes_for_origin,
)
from worsaga.principal import (
    bind_principal as _bind_principal,
)
from worsaga.secureio import ensure_private_file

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
"""

_FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS pages USING fts5(
    text,
    doc_id UNINDEXED,
    page UNINDEXED,
    tokenize = 'porter unicode61'
);
"""


class TextIndexError(RuntimeError):
    """Raised when the full-text index cannot be created or queried."""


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
    return (Path(platformdirs.user_data_dir(_APP_NAME)) / "search.db").resolve()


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
    index = default_index_path() if path is None else Path(path)
    return index.with_name(f"{index.stem}-demo{index.suffix}")


def _resolved_index_path(
    path: str | Path | None, *, demo: bool,
) -> str | Path | None:
    """Pick the file a build or a search should use.

    An explicit *path* always wins: a caller naming a file has said that
    file is fine, and tests rely on that. Only the default is redirected.
    """
    if path is not None or not demo:
        return path
    return demo_index_path()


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
    """
    parts = "|".join(
        str(material.get(field, ""))
        for field in ("dedupe_key", "file_name", "file_size", "time_modified")
    )
    return hashlib.sha256(parts.encode("utf-8")).hexdigest()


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
    :class:`worsaga.cache.CacheStore`.
    """

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else default_index_path()
        # Indexed text is course data — owner-only, like the cache, and
        # created before SQLite opens the path so the database and its
        # journal are both private from the start. (POSIX modes only;
        # on Windows the file inherits the profile directory's ACLs.)
        ensure_private_file(self.path)
        self._conn = sqlite3.connect(self.path, isolation_level=None)
        self._conn.execute("PRAGMA busy_timeout = 10000")
        # Zero freed content at delete and update time on every SQLite
        # build — re-indexing deletes rows of course text, and those
        # words must not linger in page free space just because the
        # platform's SQLite defaults secure_delete off.
        self._conn.execute("PRAGMA secure_delete = ON")
        self._conn.executescript(_SCHEMA)
        try:
            self._conn.executescript(_FTS_SCHEMA)
        except sqlite3.OperationalError as exc:
            self._conn.close()
            raise TextIndexError(
                "This Python's SQLite lacks the FTS5 extension, which "
                "full-text search requires. Rebuild Python against a "
                "SQLite with FTS5 enabled (the python.org builds have it)."
            ) from exc
        # FTS5 removes deleted entries from its shadow tables lazily, so
        # without this a removed page's words stay recoverable from the
        # index structures the secure_delete pragma above never touches.
        # Gated on the library version — the option landed in SQLite
        # 3.42 — rather than by swallowing the error, because on a build
        # that has it a failure here (a locked database, say) must
        # surface instead of quietly downgrading deletes to the lazy
        # behaviour. Persistent, but set on every open so an index
        # created by an older Worsaga is covered too.
        if sqlite3.sqlite_version_info >= (3, 42, 0):
            try:
                self._conn.execute(
                    "INSERT INTO pages(pages, rank)"
                    " VALUES ('secure-delete', 1)"
                )
            except BaseException:
                self._conn.close()
                raise
        self._conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
            ("schema_version", str(SCHEMA_VERSION)),
        )
        #: Why this store will not accept documents, or None when it
        #: will. Reads are unaffected — see :meth:`bind_principal`.
        self.refuses_writes: str | None = None
        if self._schema_is_newer():
            # Written by a newer Worsaga; its rows are not this build's to
            # move, and not this build's to add to either. The same guard
            # the cache applies, for the same reason.
            self.refuses_writes = _NEWER_SCHEMA_REFUSAL.format(path=self.path)
            logger.debug(
                "left %s alone: it was written by a newer Worsaga", self.path,
            )
        else:
            self._namespace_legacy_documents()

    def __enter__(self) -> TextIndexStore:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK")
        self._conn.close()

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
        when the stamp says whose it is and the account's scope is not
        already filled, *quarantined* when no stamp names anybody, and
        *superseded* when a build got to that scope first — the case
        below.
        """
        adopted = quarantined = superseded = 0
        # Read once, before anything moves, and used for both the walk and
        # the occupancy test — so a scope *this* migration fills is not
        # then mistaken for one somebody else filled. Two spellings of one
        # origin land in the same scope, and the second must still merge
        # into the first.
        occupied = self.known_scopes()
        for legacy in sorted(occupied):
            if is_scoped_key(legacy):
                continue
            principal = self.get_principal(legacy)
            if principal is None:
                quarantined += 1
                continue
            scope = scope_key(legacy, principal)
            if scope in occupied:
                # A build has already been here under the account's own
                # key, which can only happen because this migration
                # deferred itself once (a contended write) while the index
                # stayed writable. That build enumerated the courses and
                # reconciled deletions against what Moodle actually
                # offers, so its set is current and complete; these
                # documents are the snapshot from before it, and the
                # difference between the two is precisely the material
                # that has since been withdrawn. Merging them puts a
                # document the user's own rebuild had already dropped back
                # where a search will find it — an index that un-deletes
                # course material, which is the worst thing a
                # privacy-motivated store can do.
                #
                # So they stay where they are: read by nothing, deleted by
                # nothing, purgeable, and reported with the command that
                # rebuilds whatever they held. Adopting them is the only
                # option ruled out, because it is the only one that lies.
                superseded += 1
                continue
            # Delete before updating, rather than ``UPDATE OR REPLACE``.
            # A document owns its pages through ``doc_id``, and REPLACE
            # would drop the row while leaving its pages behind as
            # unreachable text — the opposite of what a privacy-motivated
            # migration should do. Only reachable when two spellings of
            # one origin canonicalise together; the row already in the
            # scope wins, and the duplicate goes with its pages.
            for (doc_id,) in self._conn.execute(
                "SELECT legacy.id FROM documents legacy"
                " JOIN documents kept ON kept.site = ?"
                " AND kept.doc_key = legacy.doc_key"
                " WHERE legacy.site = ?",
                (scope, legacy),
            ).fetchall():
                self._conn.execute(
                    "DELETE FROM pages WHERE doc_id = ?", (doc_id,),
                )
                self._conn.execute(
                    "DELETE FROM documents WHERE id = ?", (doc_id,),
                )
            self._conn.execute(
                "UPDATE documents SET site = ? WHERE site = ?", (scope, legacy),
            )
            self._conn.execute(
                "DELETE FROM meta WHERE key = ?", (principal_meta_key(legacy),),
            )
            self._set_meta(principal_meta_key(scope), principal)
            adopted += 1
        return adopted, quarantined, superseded

    def _schema_is_newer(self) -> bool:
        """Whether a newer Worsaga's schema wrote this index.

        The same forward-compatibility guard
        :meth:`worsaga.cache.CacheStore._schema_is_newer` documents, on
        the same reasoning: re-keying rows and adding rows both assume the
        rows mean what this build thinks they mean, and against a file a
        later Worsaga wrote that is the assumption that is missing.
        """
        try:
            version = self._meta_version("schema_version")
        except sqlite3.Error:  # pragma: no cover - unreadable meta
            return False
        return version is not None and version > SCHEMA_VERSION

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
        scopes = {str(row[0]) for row in rows}
        for (key,) in self._conn.execute("SELECT key FROM meta").fetchall():
            stamped = scope_from_meta_key(str(key))
            if stamped:
                scopes.add(stamped)
        return scopes

    def scopes_for(self, site: str) -> list[str]:
        """Return the accounts' scopes this index holds for *site*."""
        return scopes_for_origin(self.known_scopes(), site)

    def read_scope(self, site: str, principal: int | None = None) -> str | None:
        """Return the scope an offline search of *site* should look in."""
        return resolve_read_scope(self.known_scopes(), site, principal)

    def quarantined_scopes(self, site: str | None = None) -> list[str]:
        """Return the legacy keys the migration did not adopt.

        Two reasons land here: no stamp names an owner, or an owner is
        named but a build had already refilled that account's scope (see
        :meth:`_namespace_documents_locked`). Either way the documents are
        matched by no search, counted in no stats, and removed only by
        :meth:`purge_scope`.
        """
        origin = None if site is None else canonical_origin(site)
        return sorted(
            key for key in self.known_scopes()
            if not is_scoped_key(key)
            and (origin is None or canonical_origin(key) == origin)
        )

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
        """
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            removed = self._conn.execute(
                "SELECT COUNT(*) FROM documents WHERE site = ?", (scope,),
            ).fetchone()[0]
            self._conn.execute(
                "DELETE FROM pages WHERE doc_id IN"
                " (SELECT id FROM documents WHERE site = ?)", (scope,),
            )
            self._conn.execute("DELETE FROM documents WHERE site = ?", (scope,))
            self._conn.execute(
                "DELETE FROM meta WHERE key = ?", (principal_meta_key(scope),),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        return int(removed)

    # ── Account binding ───────────────────────────────────────────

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

    def get_fingerprint(self, scope: str, doc_key: str) -> str | None:
        """Return the stored fingerprint for a document, or None."""
        row = self._conn.execute(
            "SELECT fingerprint FROM documents WHERE site = ? AND doc_key = ?",
            (scope, doc_key),
        ).fetchone()
        return row[0] if row else None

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
        accidentally persist token-bearing values.
        """
        now = int(time.time()) if now is None else int(now)
        clean = {
            key: sanitize_payload(str(meta.get(key, "")))
            for key in (
                "course_shortname", "section_name", "module_name",
                "file_name", "file_type", "view_url",
            )
        }
        stored_pages = [
            (page, sanitize_payload(text))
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
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    def delete_missing(
        self, scope: str, course_id: int, keep_keys: set[str],
    ) -> int:
        """Delete a course's documents whose key is not in *keep_keys*.

        Used by full-course builds to reconcile files deleted or
        renamed on Moodle. Returns the number of documents removed
        (their pages are removed with them).
        """
        rows = self._conn.execute(
            "SELECT id, doc_key FROM documents"
            " WHERE site = ? AND course_id = ?",
            (scope, int(course_id)),
        ).fetchall()
        stale = [(doc_id,) for doc_id, doc_key in rows
                 if doc_key not in keep_keys]
        if not stale:
            return 0
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.executemany(
                "DELETE FROM pages WHERE doc_id = ?", stale,
            )
            self._conn.executemany(
                "DELETE FROM documents WHERE id = ?", stale,
            )
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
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
    ) -> list[dict[str, Any]]:
        """Return best-matching pages for *query*, most relevant first.

        Each hit carries course/section/file context, the 1-based
        ``page``, a bracket-highlighted ``snippet``, and a relevance
        ``score`` (higher is better).

        A ``None`` *scope* means the caller could not work out whose
        documents to search, and the answer is no hits — never every
        account's hits, which is what leaving the filter off would do.
        """
        match = fts_match_expression(query)
        if not match or scope is None:
            return []
        sql = (
            "SELECT d.course_id, d.course_shortname, d.section_name,"
            " d.module_name, d.file_name, d.file_type, d.view_url,"
            " pages.page, snippet(pages, 0, '[', ']', ' ... ', 12),"
            " bm25(pages)"
            " FROM pages JOIN documents d ON d.id = pages.doc_id"
            " WHERE pages MATCH ? AND d.site = ?"
        )
        params: list[Any] = [match, scope]
        if course_id is not None:
            sql += " AND d.course_id = ?"
            params.append(int(course_id))
        if course_shortname:
            sql += " AND lower(d.course_shortname) = lower(?)"
            params.append(course_shortname)
        sql += " ORDER BY bm25(pages) LIMIT ?"
        params.append(max(1, int(limit)))
        try:
            rows = self._conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            raise TextIndexError(f"search failed: {exc}") from exc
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

    # ── Stats ─────────────────────────────────────────────────────

    def stats(self, scope: str | None) -> dict[str, Any]:
        """Return index coverage under *scope* (documents, pages, courses).

        Counts only this account's documents, so "nothing indexed yet" is
        an honest answer for an account that has not indexed anything even
        when the file is full of somebody else's. A ``None`` scope counts
        nothing, for the reason :meth:`search` gives.
        """
        docs, pages, courses, last = self._conn.execute(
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


# ── Build orchestration ──────────────────────────────────────────


def _supported(material: dict[str, Any]) -> bool:
    name = str(material.get("file_name", ""))
    return PurePosixPath(name).suffix.lower() in SUPPORTED_EXTENSIONS


def build_text_index(
    client: "MoodleClient",
    *,
    course_id: int | None = None,
    week: int | str | None = None,
    index_path: str | Path | None = None,
    max_files: int = INDEX_MAX_FILES_PER_RUN,
    now: int | None = None,
    on_file: Callable[[str], None] | None = None,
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
    """
    started_at = int(time.time()) if now is None else int(now)
    site = client.base_url
    warnings: list[str] = []
    # Fabricated documents never land in the user's real index; see
    # :func:`demo_index_path`.
    index_path = _resolved_index_path(
        index_path, demo=bool(getattr(client, "is_demo", False)),
    )

    courses = [
        course for course in client.get_courses()
        if course.get("id") and (course_id is None or course["id"] == course_id)
    ]
    if course_id is not None and not courses:
        raise ValueError(f"no enrolled course with id {course_id}")

    indexed = unchanged = failed = unsupported = removed = 0
    pages_indexed = 0
    budget_exhausted = False
    covered: list[dict[str, Any]] = []

    with TextIndexStore(index_path) as store:
        # Before the first document is written, and read here rather than
        # earlier: the course list above is an authenticated call that
        # injects the user id, so reaching this point with data means the
        # identity is verified. Everything below is written under this
        # account's scope, and there is no scope to write under without
        # one.
        principal = known_principal(client)
        scope = None if principal is None else scope_key(site, principal)
        if store.refuses_writes is not None:
            # Not the same thing as an unverified run, and not the same
            # remedy either — see the sibling branch in ``run_sync``.
            logger.warning(
                "Nothing was indexed: %s", store.refuses_writes,
            )
            warnings.append(f"nothing was indexed: {store.refuses_writes}")
            courses = []
        elif scope is None or not store.bind_principal(scope, principal):
            logger.warning(
                "The account behind this run was never verified, so the "
                "documents it fetched could not be attributed to anybody; "
                "nothing was indexed into %s.", store.path,
            )
            warnings.append(
                "nothing was indexed: this run verified no Moodle account, "
                "and every indexed document is filed under the account that "
                "fetched it"
            )
            courses = []
        for course in courses:
            cid = course["id"]
            shortname = str(course.get("shortname", ""))
            try:
                sections = client.get_course_contents(cid)
            except MoodleWriteAttemptError:
                # Safety invariant — never downgraded to a warning.
                raise
            except Exception as exc:
                warnings.append(f"{shortname or cid}: contents fetch failed: {exc}")
                continue
            if week is None:
                materials = extract_materials(
                    sections, cid, base_url=client.base_url,
                )
            else:
                materials = get_section_materials(
                    sections, cid, week, base_url=client.base_url,
                )
            covered.append({"course_id": cid, "course_shortname": shortname})

            # Every supported material enumerated this run — including
            # ones the fetch budget will skip — counts as still present
            # for deletion reconciliation.
            observed_keys = {
                f"{cid}:{material.get('dedupe_key', '')}"
                for material in materials
                if material.get("file_url") and _supported(material)
            }

            for material in materials:
                if not material.get("file_url") or not _supported(material):
                    unsupported += 1
                    continue
                doc_key = f"{cid}:{material.get('dedupe_key', '')}"
                fingerprint = material_fingerprint(material)
                if store.get_fingerprint(scope, doc_key) == fingerprint:
                    unchanged += 1
                    continue
                if indexed + failed >= max_files:
                    budget_exhausted = True
                    break

                file_name = str(material.get("file_name", ""))
                if on_file is not None:
                    on_file(file_name)
                try:
                    data = client.download_file(material["file_url"])
                except DownloadError as exc:
                    failed += 1
                    warnings.append(f"{shortname or cid}: {file_name}: {exc}")
                    continue
                if not data:
                    failed += 1
                    warnings.append(
                        f"{shortname or cid}: {file_name}: empty download"
                    )
                    continue

                result = extract_file_structured(
                    data, file_name, max_chars=MAX_TEXT_PER_FILE, clean=True,
                )
                pages = [
                    (page.get("page", 0), page.get("text", ""))
                    for page in result.get("pages", [])
                ]
                for warning in result.get("warnings", []):
                    warnings.append(f"{shortname or cid}: {file_name}: {warning}")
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
                removed += store.delete_missing(scope, cid, observed_keys)
            if budget_exhausted:
                break

        stats = store.stats(scope)
        resolved_path = str(store.path)

    if budget_exhausted:
        warnings.append(
            f"file budget reached ({max_files} fetches); run the index "
            "again to continue where this run stopped."
        )

    # Belt-and-braces: nothing here should carry tokens, but every
    # returned string passes through the same redaction as storage.
    return sanitize_payload({
        "site": site,
        "indexed_at": started_at,
        "courses": covered,
        "files_indexed": indexed,
        "files_unchanged": unchanged,
        "files_failed": failed,
        "files_removed": removed,
        "files_skipped_unsupported": unsupported,
        "pages_indexed": pages_indexed,
        "budget_exhausted": budget_exhausted,
        "index": stats,
        "warnings": warnings,
        "index_path": resolved_path,
    })


def search_text_index(
    site: str,
    query: str,
    *,
    course_id: int | None = None,
    course_shortname: str | None = None,
    limit: int = 20,
    index_path: str | Path | None = None,
    principal: int | None = None,
) -> dict[str, Any]:
    """Search the local index (no network) and return hits plus coverage.

    The ``index`` stats let callers distinguish "no match" from "nothing
    indexed yet" and prompt for a ``worsaga index`` run.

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
        if scope is None and len(store.scopes_for(site)) > 1:
            logger.warning(
                "The search index at %s holds documents for more than one "
                "Moodle account on %s and this search verified none of them, "
                "so it searched nothing rather than guess. Run 'worsaga "
                "index' (which authenticates) to search as that account.",
                store.path, site,
            )
        hits = store.search(
            scope, query,
            course_id=course_id,
            course_shortname=course_shortname,
            limit=limit,
        )
        stats = store.stats(scope)
        resolved_path = str(store.path)
    return sanitize_payload({
        "site": site,
        "query": query,
        "hits": hits,
        "index": stats,
        "index_path": resolved_path,
    })


__all__ = [
    "INDEX_MAX_FILES_PER_RUN",
    "TextIndexError",
    "TextIndexStore",
    "build_text_index",
    "default_index_path",
    "demo_index_path",
    "fts_match_expression",
    "material_fingerprint",
    "search_text_index",
]
