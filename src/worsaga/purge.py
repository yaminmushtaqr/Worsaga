"""Where Worsaga keeps things on this machine, and how to remove them.

Three commands share this module, because they have to agree:

- ``worsaga config`` and ``worsaga doctor`` print every location Worsaga
  writes (:func:`storage_locations`): the path as this machine and this
  environment resolve it, whether anything is there, how big it is, and
  which variable moves it.
- ``worsaga purge`` removes what those locations hold
  (:func:`preview_purge`, :func:`run_purge`).
- ``worsaga logout`` removes the stored token (:func:`logout`).

One inventory serves all three, so nothing can be listed that the purge
does not know how to remove, and nothing is removed that was never
listed.

**The rule every decision here follows.** No plausible mistake — a wrong
override, a copied command, an odd configuration, an old store — may make
a purge delete or empty anything other than what its preview named, and
every failure is reported as one. Where that cannot be shown, the purge
refuses and says why. So it is run against the preview, not instead of
it: each store is looked at again when it is about to change, and a
store that is not what the preview described is left alone.

**What a purge will and will not touch.** Only locations that are
Worsaga's own: the sync cache and the search index (each with its SQLite
sidecars, its demo-mode sibling, and the sync lock files beside the
cache), the downloads directory, and the small records in the state
directory. Never a directory chosen with ``--output``, never the working
directory or anything holding it, never the scheduler registration
(``worsaga auto-sync remove`` owns that, and a purge only says when one
is installed), and never the credentials — nor the key the cache's
feedback digests are made with, which is kept with them — unless
``--config`` asks for exactly that: a cleanup sweep must not log anybody
out. A file that is
not a Worsaga store — not SQLite at all, or a database holding tables
Worsaga never creates — is not removed whatever is asked, and neither is
anything two locations both claim. Nor is a database SQLite stops
reading before its tables show it is a store, wherever a variable has
sent the store; only in the folder Worsaga keeps it in is such a file a
damaged store of its own.

**Whose data.** The cache and the index can each hold several Moodle
accounts' rows in one file (:mod:`worsaga.principal`). A purge acts on
the *current* account — the site and user id this machine is configured
for, or with no user id the one account every store the purge covers
holds for that site, taken together — plus the fabricated rows demo
mode writes. A demo-mode purge removes those and nothing else, and
refuses a demo store that holds anything more. Another account's rows
stay until ``--all-accounts``, and the older rows no account can read
(the quarantined ones) until ``--quarantined``; both together are the
whole file. When nothing would be left in a file it is deleted outright,
sidecars and all, so the ordinary single-account user gets a file that
is gone rather than a database that is empty. A store is opened for this
as it is, without the one-time migrations an ordinary open runs, so the
rows removed are the rows the preview counted and no others.

**What deletion means here.** Rows are deleted with SQLite's
``secure_delete`` on and the file is then rebuilt (``VACUUM``) so the
freed pages are handed back. That is space reclamation on a best-effort
basis. It is not secure erasure, and neither is deleting a file: the
filesystem, a snapshot, a backup or a file-sync client may keep the old
bytes, and nothing here can reach those.

**Nothing is half-removed on purpose.** A store's database file is
deleted before its sidecars, so the one failure that is common — the
file is open in another process, which Windows refuses outright — stops
the purge of that store before anything of it has gone. POSIX lets a
file another process has open be deleted, so there the look for a
connection in the middle of a write (:func:`_in_use`) is what holds a
purge off, and an idle connection is not seen. A sync holds a lock
beside the cache for as long as it runs; the purge takes the same lock,
and refuses when it cannot, so it never removes a cache a sync is in the
middle of filling. An index build takes no such lock, so one in progress
should be stopped before the index is purged. Every failure is reported
for the item it happened to; none is raised past :func:`run_purge`.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import os
import re
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

import platformdirs

from worsaga import autosync
from worsaga import cache as cache_store
from worsaga import config
from worsaga import credstore
from worsaga import notices, ratelimit, secureio, syncstate
from worsaga import textindex
from worsaga.demo import DEMO_BASE_URL, DEMO_USERID
from worsaga.principal import (
    canonical_origin,
    is_scoped_key,
    scope_key,
    scope_origin,
    scope_principal,
)
from worsaga.redact import known_secrets, remember_secret
from worsaga.synclock import SKIPPED_UNAVAILABLE, SyncLock, lock_path

#: What ``--all`` selects, in the order it is listed and carried out.
#: Credentials are deliberately not in it.
ALL_SELECTIONS = ("cache", "index", "downloads", "state")

#: The one selection ``--all`` never includes: removing the stored token.
CONFIG_SELECTION = "config"

#: Every selection :func:`preview_purge` accepts.
SELECTIONS = (*ALL_SELECTIONS, CONFIG_SELECTION)

#: Where a Moodle user manages the tokens issued to them: the "Security
#: keys" page of their own site. Moodle serves it at this path on every
#: supported version; "Reset" there deletes the token.
MOODLE_TOKEN_PAGE = "/user/managetoken.php"

#: Suffixes SQLite puts after a database's full file name. The rollback
#: journal is the only one Worsaga's own connections create; the other
#: two appear if anything ever switched the file to write-ahead logging.
_SQLITE_SIDECARS = (
    ("-journal", "SQLite rollback journal"),
    ("-wal", "SQLite write-ahead log"),
    ("-shm", "SQLite shared-memory index"),
)

#: The first sixteen bytes of every SQLite database file.
_SQLITE_HEADER = b"SQLite format 3\x00"

#: What :func:`worsaga.secureio.write_private_file` names its temporary
#: sibling, after the destination's own name. One is left behind only by
#: a process that died mid-write, and it holds whatever was being
#: written — for the config file, the token.
_TEMP_SUFFIX_RE = r"\.[0-9a-f]{12}\.tmp"

#: What :func:`worsaga.synclock.lock_path` names a sync lock, after the
#: cache's own name: sixteen hex digits of the site's digest.
_SYNC_LOCK_SUFFIX_RE = r"\.sync-[0-9a-f]{16}\.lock"

#: How recently an unfinished write of a state record may have been
#: touched and still belong to a writer that is alive. A write takes
#: milliseconds; the state locks are judged stale after the same minute.
_WRITE_IN_PROGRESS_SECONDS = syncstate.STATE_LOCK_TTL_SECONDS

#: Windows error codes for "another process has this file open".
_WINDOWS_SHARING_ERRORS = (32, 33)

#: How long the look for another connection waits before a store is
#: reported as in use.
_PROBE_TIMEOUT_SECONDS = 2.0

#: Most failures quoted back for one directory tree; the count is always
#: exact.
_MAX_REPORTED_FAILURES = 10

#: Whether deletion follows Windows rules, where a file somebody has open
#: cannot be removed, rather than POSIX ones, where only the directory's
#: permissions decide. A name of its own so the wording for each can be
#: exercised on either.
_ON_WINDOWS = os.name == "nt"


# ── Small filesystem helpers ──────────────────────────────────────


def _lstat(path: Path) -> os.stat_result | None:
    """Return *path*'s own status, or None when nothing is there.

    Only absence is None. A path that could not be looked at — a folder
    that may not be listed, an I/O error — raises, because "could not
    look" is not "nothing there", and deciding what to delete on the
    second answer when the first was true is how a failure turns into a
    success.
    """
    try:
        return os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _size(path: Path) -> int | None:
    """Return the size of the file at *path*, or None if there is none."""
    info = _lstat(path)
    return None if info is None else int(info.st_size)


def _reason(exc: BaseException) -> str:
    """The system's own words for *exc*, without the path it repeats."""
    return getattr(exc, "strerror", None) or str(exc) or type(exc).__name__


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(str(_resolved(left))) == os.path.normcase(
        str(_resolved(right))
    )


def _holds(parent: Path, child: Path) -> bool:
    """Whether *child* is *parent* itself or somewhere beneath it, by name."""
    outer = Path(os.path.normcase(str(_resolved(parent))))
    inner = Path(os.path.normcase(str(_resolved(child))))
    return inner == outer or outer in inner.parents


def _identity(path: Path) -> tuple[int, int] | None:
    """The filesystem's own name for what *path* leads to, if it can say."""
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    if not info.st_ino:
        # Some filesystems report no file numbers at all, and two things
        # that both have none are not thereby the same thing.
        return None
    return int(info.st_dev), int(info.st_ino)


def _encloses(outer: Path, inner: Path) -> bool:
    """Whether *inner* is *outer* or somewhere beneath it.

    By name, and then by what the filesystem says the directories are:
    a home directory spelled in another case on a filesystem that
    ignores case, or reached through a link, is the same directory
    whatever its spelling, and only its identity says so.
    """
    if _holds(outer, inner):
        return True
    mark = _identity(outer)
    if mark is None:
        return False
    candidate = Path(os.path.abspath(inner))
    return any(
        _identity(step) == mark for step in (candidate, *candidate.parents)
    )


def _file_key(path: Path) -> tuple[Any, ...]:
    """What makes two paths the same file: identity, else the normal name."""
    mark = _identity(path)
    if mark is not None:
        return ("file", *mark)
    return ("name", os.path.normcase(str(_resolved(Path(os.path.abspath(path))))))


def _siblings(path: Path, suffix_re: str) -> list[Path]:
    """Return the files beside *path* named *path*'s name plus *suffix_re*.

    A folder that is not there holds none; one that could not be listed
    raises, for the reason :func:`_lstat` gives.
    """
    pattern = re.compile(re.escape(path.name) + suffix_re)
    try:
        names = os.listdir(path.parent)
    except (FileNotFoundError, NotADirectoryError):
        return []
    return sorted(
        path.parent / name for name in names if pattern.fullmatch(name)
    )


def _temp_leftovers(path: Path) -> list[Path]:
    """Return the abandoned temporary siblings of the file at *path*."""
    return _siblings(path, _TEMP_SUFFIX_RE)


def _sync_lock_files(store: Path) -> list[Path]:
    """Return the sync lock files that exist beside the cache at *store*.

    Only names the sync lock itself writes: a file beside the cache that
    merely begins and ends the same way is somebody else's.
    """
    return _siblings(store, _SYNC_LOCK_SUFFIX_RE)


def _why(exc: OSError) -> str:
    """Say why a file could not be removed, in words worth acting on."""
    in_use = (
        getattr(exc, "winerror", None) in _WINDOWS_SHARING_ERRORS
        or exc.errno in (errno.EBUSY, errno.ETXTBSY)
        # Windows reports an open file as a plain permission error when
        # the caller did not ask for the extended code.
        or (_ON_WINDOWS and isinstance(exc, PermissionError))
    )
    if in_use:
        return (
            "it is in use by another program (a running 'worsaga watch', "
            "a sync, an MCP server, or something that has the file open). "
            "Close it and run the purge again"
        )
    detail = exc.strerror or str(exc) or type(exc).__name__
    if isinstance(exc, PermissionError):
        return f"permission denied ({detail}); is its directory writable?"
    return detail


def _remove_file(path: Path) -> str | None:
    """Delete one file. None when it is gone afterwards, else why it is not."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return _why(exc)
    return None


def _file_entry(path: Path, what: str) -> dict[str, Any]:
    """Describe one file: whether it is there, its size, or why not known."""
    entry: dict[str, Any] = {
        "path": str(path), "what": what, "exists": False, "size_bytes": 0,
    }
    try:
        size = _size(path)
    except OSError as exc:
        entry.update(exists=True, error=f"could not be looked at: {_reason(exc)}")
        return entry
    entry.update(exists=size is not None, size_bytes=size or 0)
    return entry


# ── Credentials, read only to be kept out of the output ──────────


def _owned_config_path() -> Path:
    """The config file ``worsaga setup`` writes, and the only one it edits.

    Read from the module at call time, never imported by value: the test
    suite redirects it, and a copy taken at import would still name the
    real file.
    """
    return Path(config.DEFAULT_CONFIG_PATH)


def _active_credentials(
    creds_path: str | Path | None = None,
) -> tuple[Path | None, bool]:
    """Say which credentials file a run would read: ``(external, owned)``.

    *external* is the file in use that Worsaga did not write, if there
    is one. ``--creds-path`` or ``WORSAGA_CREDS_PATH`` can make Worsaga
    *read* credentials from anywhere; it never writes such a file, so it
    never edits or deletes one either. *owned* is whether Worsaga's own
    config file is the one in use. Both can be false: a ``--creds-path``
    that names nothing is still the only place a run would look.

    The same order :func:`worsaga.config._find_config_file` applies, kept
    in step with it because the question here is the one it cannot
    answer — not "which file", but "is the file that would be read ours
    to change".
    """
    owned = _owned_config_path()
    if creds_path:
        named = Path(creds_path)
    else:
        from_env = os.environ.get("WORSAGA_CREDS_PATH", "")
        named = Path(from_env) if from_env and Path(from_env).is_file() else None
    if named is None or _same_path(named, owned):
        return None, True
    return (_resolved(named) if named.is_file() else None), False


def _external_credentials_file(
    creds_path: str | Path | None = None,
) -> Path | None:
    """Return the credentials file in use that Worsaga did not write."""
    return _active_credentials(creds_path)[0]


def _read_stored(path: Path) -> dict[str, Any] | None:
    """Return a credentials file's contents, or None if it has none to give."""
    try:
        loaded = config._load_config_file(path)
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


#: A token written as JSON, for a file that will not parse as a whole.
_TOKEN_FIELD_RE = re.compile(r'"token"\s*:\s*"([^"\\\r\n]+)"')


class _Reach:
    """The tokens a command found within reach, and whether one escaped it.

    *tokens* is every token read: the environment's and each credentials
    file's, from the file or the credential store. *unread* is set when a
    file keeps its token in the store and the store could not hand it
    over - no entry to find it by, a store that cannot be reached, one
    that refused - so that nothing can say whether an address holds it
    (:func:`_withheld`). *owned_look* is what the store said about the
    entry for Worsaga's own config file (:func:`_store_look`), kept so
    that a logout's decision goes by the same answer instead of asking
    again; *external_look* the same for a credentials file in use that
    keeps its token in the store.
    """

    def __init__(self) -> None:
        self.tokens: list[str] = []
        self.unread = False
        self.owned_look: dict[str, Any] | None = None
        self.external_look: dict[str, Any] | None = None

    def add(self, token: object) -> None:
        if isinstance(token, str) and token.strip():
            self.tokens.append(token)


def _remember_stored_tokens(
    creds_path: str | Path | None = None, *, look_in_store: bool = False,
) -> _Reach:
    """Register every token a credentials file within reach holds.

    Before anything is listed or printed. A token reaches the output
    boundary's redactor when a configuration is loaded, and these
    commands mostly load none — a listing, a purge and a logout all work
    without a token — so without this a credentials file whose own name
    holds its token, or a site address with the token pasted into its
    path, would be printed back as written. A file that will not parse
    still has its ``"token"`` field looked for, since it is no less
    likely to hold one.

    *look_in_store* also reads a token a file keeps in the operating
    system's credential store, and the entry for Worsaga's own config
    file's site and user id even when the file no longer says the token
    is there: a logout removes that entry, so it is a token in reach. For
    the commands that act on the token there anyway (a purge, a logout);
    a listing of where things are does not ask the store anything.

    A credentials file that cannot even be looked at is passed over
    here: the listing says so on that file's own entry, and a purge or a
    logout refuses on it.

    Returns what was found (:class:`_Reach`), for a command that is about
    to print an address to check it against: registering a token makes
    the redactor strike the spellings it is written in, and an address
    can hold it in others.
    """
    reach = _Reach()
    reach.add(os.environ.get("WORSAGA_TOKEN", ""))
    try:
        external = _external_credentials_file(creds_path)
    except OSError:
        external = None
    owned = _owned_config_path()
    for path in (owned, external):
        if path is None:
            continue
        stored = _read_stored(path)
        if stored is not None:
            remember_secret(stored.get("token"))
            reach.add(stored.get("token"))
            if look_in_store and path is owned:
                reach.owned_look = _store_look(stored)
                _remember_store_token(reach.owned_look, reach)
            elif look_in_store and config.points_to_store(stored):
                reach.external_look = _store_look(stored, already=reach.owned_look)
                _remember_store_token(reach.external_look, reach)
            continue
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for found in _TOKEN_FIELD_RE.findall(text[:1_000_000]):
            remember_secret(found)
            reach.add(found)
    return reach


def remember_stored_tokens(creds_path: str | Path | None = None) -> None:
    """Register every token a credentials file within reach holds.

    For a command to call first, before it resolves a location: an
    override that is refused is quoted back in a warning, and a value
    with the token pasted into it would otherwise be printed as written.
    Reads no credential store.
    """
    _remember_stored_tokens(creds_path)


def _named_credentials(creds_path: str | Path | None) -> Path | None:
    """The credentials file a command was told to read, as it was named."""
    named = creds_path or os.environ.get("WORSAGA_CREDS_PATH", "")
    return Path(named) if named else None


def _read_problem(path: Path) -> str | None:
    """Why the credentials file at *path* could not be read, or None.

    Only a failure to read it: one that reads and does not parse is a
    problem with what is in it, which the token line describes, and one
    that could not be looked at at all says so in its own file's entry.
    """
    try:
        if _size(path) is None:
            return None
    except OSError:
        return None
    try:
        config._load_config_file(path)
    except OSError as exc:
        return f"could not be read: {_reason(exc)}"
    except ValueError:
        return None
    return None


def _remember_store_token(look: dict[str, Any], reach: _Reach) -> None:
    """Add the token the store handed over in *look* to *reach*.

    *reach* is marked unread when the file keeps its token there and it
    could not be had. A store that answers with no entry has said there
    is nothing, which is not unread, and neither is any answer about an
    entry the file does not point to: nothing says a token is there.
    """
    reach.add(look["found"])
    if look["pointed"] and (
        look["entry"] is None or not look["status"].ready or look["failure"]
    ):
        reach.unread = True


def _withheld(address: object, reach: _Reach) -> bool:
    """Whether *address* must not be shown: it holds a token, or may.

    Read the way the look for a copy left in the config file reads it
    (:func:`worsaga.config.text_holds_token`): as written, under every
    percent-decoding and in any letter case, against every token in
    *reach* and every secret this process has registered. And withheld
    unread when a token in reach could not be read, since nothing can then
    say whether the address holds it. Only an address is withheld; the
    account and everything else about it are still said.
    """
    if not isinstance(address, str) or not address.strip():
        return False
    if reach.unread:
        return True
    return config.text_holds_token(address, [*reach.tokens, *known_secrets()])


# ── Inventory ─────────────────────────────────────────────────────


def _store_files(store: Path, *, locks: bool) -> list[dict[str, Any]]:
    """Return a store's database file and everything that exists beside it."""
    files = [_file_entry(store, "SQLite database")]
    for suffix, what in _SQLITE_SIDECARS:
        sidecar = store.with_name(store.name + suffix)
        entry = _file_entry(sidecar, what)
        if entry["exists"]:
            files.append(entry)
    if locks:
        for lock in _sync_lock_files(store):
            files.append(_file_entry(lock, "sync lock (held while a sync runs)"))
    return files


def _state_records() -> tuple[tuple[Path, str, bool], ...]:
    """Each record in the state directory: path, what it is, atomic or not."""
    return (
        (ratelimit.backpressure_state_path(),
         "cooldown a site asked for, shared between processes", True),
        (syncstate.sync_state_path(),
         "last sync outcome, failure count and paused-sync state per site",
         True),
        (syncstate.state_lock_path(),
         "lock held while the sync state is written", False),
        (notices.notices_path(),
         "which sites, and which folders, a one-time notice was given for",
         True),
        (notices.notices_lock_path(),
         "lock held while the notice record is written", False),
    )


def _state_files() -> list[dict[str, Any]]:
    """Return every record Worsaga keeps in the state directory."""
    files: list[dict[str, Any]] = []
    for path, what, atomic in _state_records():
        files.append(_file_entry(path, what))
        if atomic:
            for leftover in _temp_leftovers(path):
                entry = _file_entry(leftover, f"unfinished write of {path.name}")
                entry["unfinished_write"] = True
                files.append(entry)
    return files


def _scheduler_files() -> list[Path]:
    """Every file a scheduled sync's installation can leave, on any platform.

    Every platform's, not only this one's: the question asked of them is
    "is this inside a directory about to be emptied", and a launch agent
    folder is no less somebody else's on a machine that is not a Mac.
    """
    record = autosync.autosync_record_path()
    unit_dir = autosync._linux_unit_dir()
    return [
        record,
        record.with_name(f"{record.name}.stale"),
        autosync._macos_plist_path(),
        unit_dir / f"{autosync.LINUX_UNIT}.service",
        unit_dir / f"{autosync.LINUX_UNIT}.timer",
    ]


def _autosync_files() -> list[dict[str, Any]]:
    """Return the files a scheduled sync's installation leaves."""
    record = autosync.autosync_record_path()
    files = [
        _file_entry(record, "scheduled command line and install details"),
    ]
    stale = _file_entry(
        record.with_name(f"{record.name}.stale"), "record set aside by a reinstall",
    )
    if stale["exists"]:
        files.append(stale)
    for leftover in _temp_leftovers(record):
        files.append(_file_entry(leftover, f"unfinished write of {record.name}"))
    platform = autosync.autosync_platform()
    if platform == "macos":
        files.append(_file_entry(
            autosync._macos_plist_path(), "launchd agent for the scheduled sync",
        ))
    elif platform == "linux":
        unit_dir = autosync._linux_unit_dir()
        for suffix in ("service", "timer"):
            files.append(_file_entry(
                unit_dir / f"{autosync.LINUX_UNIT}.{suffix}",
                f"systemd user {suffix} for the scheduled sync",
            ))
    return files


def _inventory(
    creds_path: str | Path | None = None,
) -> list[tuple[str, str, Path]]:
    """Every file a Worsaga location names: ``(owner, what it is, path)``.

    *owner* is the location it belongs to, as the purge names it. Built to
    be compared: no two of these may be one file. A store whose place
    cannot be worked out at all (an override naming a drive root has no
    file name to put a sibling beside) is left out here and refused on
    its own target.
    """
    entries: list[tuple[str, str, Path]] = [
        ("config", "Worsaga's config file", _owned_config_path()),
        ("feedback_key", "the feedback key", config.feedback_key_path()),
        ("feedback_key", "the feedback key's lock", config.feedback_key_lock_path()),
    ]
    try:
        external = _external_credentials_file(creds_path)
    except OSError:
        # Said on that file's own entry; it costs the comparison nothing
        # else.
        external = None
    if external is not None:
        entries.append(
            ("credentials_file", "the credentials file in use", external),
        )
    stores = (
        ("cache", "the sync cache", cache_store.default_cache_path),
        ("cache_demo", "the demo sync cache", cache_store.demo_cache_path),
        ("index", "the search index", textindex.default_index_path),
        ("index_demo", "the demo search index", textindex.demo_index_path),
    )
    for owner, label, path_of in stores:
        try:
            path = path_of()
            sidecars = [
                (f"{label}'s {what.removeprefix('SQLite ')}",
                 path.with_name(path.name + suffix))
                for suffix, what in _SQLITE_SIDECARS
            ]
        except (OSError, ValueError):
            continue
        entries.append((owner, label, path))
        entries.extend((owner, what, sidecar) for what, sidecar in sidecars)
    for path, _, _ in _state_records():
        entries.append(("state", f"the state record {path.name}", path))
    entries.append(
        ("autosync", "the auto-sync record", autosync.autosync_record_path()),
    )
    return entries


def _collisions(
    entries: list[tuple[str, str, Path]],
) -> list[tuple[tuple[str, str, Path], tuple[str, str, Path]]]:
    """Return each pair of *entries* that are one file, by two names.

    The same file by identity where it exists — two spellings, a link, a
    hard link — and by its normalised name where it does not yet.
    """
    seen: dict[tuple[Any, ...], tuple[str, str, Path]] = {}
    found = []
    for entry in entries:
        key = _file_key(entry[2])
        first = seen.setdefault(key, entry)
        if first is not entry and first[0] != entry[0]:
            found.append((first, entry))
    return found


#: What two locations made into one file would do to each other, as the
#: sentence that says so puts it. That sentence quotes the file as an
#: override spelt it; a caller that must not pass the file on knows the
#: sentence by these words rather than by a path it may not recognise.
SAME_FILE_CONSEQUENCE = "so writing or removing either would reach the other"


def _collision_text(
    first: tuple[str, str, Path], second: tuple[str, str, Path],
) -> str:
    return (
        f"{first[1]} and {second[1]} are the same file ({second[2]}), "
        f"{SAME_FILE_CONSEQUENCE}. Nothing was touched. Point the variable "
        "that moved one of them at a place of its own"
    )


def _colliding_targets(
    creds_path: str | Path | None = None,
) -> dict[str, str]:
    """Map each location that shares a file with another to why that matters."""
    clashes: dict[str, str] = {}
    for first, second in _collisions(_inventory(creds_path)):
        text = _collision_text(first, second)
        clashes.setdefault(first[0], text)
        clashes.setdefault(second[0], text)
    return clashes


def demo_store_refusal(path: str | Path) -> str | None:
    """Why demo mode must not open the store at *path*, or None.

    Demo mode writes fabricated rows into a sibling of each real store,
    named after it. Overrides can make that sibling another location
    altogether — the real index, the config file — and then a demo sync
    would write into it and a demo purge would delete it. Asked before
    any demo-mode read or write of a store.
    """
    try:
        entries = _inventory()
        clashes = _collisions(entries)
    except (OSError, ValueError):
        return None
    key = _file_key(Path(path))
    for first, second in clashes:
        for side in (first, second):
            if side[0].endswith("_demo") and _file_key(side[2]) == key:
                return (
                    f"demo mode will not use {path}: "
                    f"{_collision_text(first, second)}"
                )
    return None


def _other_locations(
    creds_path: str | Path | None = None,
) -> list[tuple[str, Path]]:
    """Return every file Worsaga knows about outside the downloads tree."""
    others = [
        (what.removeprefix("the "), path)
        for _, what, path in _inventory(creds_path)
    ]
    others.extend(
        ("scheduled sync's files", path) for path in _scheduler_files()
    )
    return others


def _scan_tree(top: Path) -> dict[str, Any]:
    """Measure a directory tree without following a link out of it.

    Also what tells whether the tree is safe to empty: a git repository
    anywhere in it (in any case, since a filesystem that ignores case
    finds ``.GIT`` as readily), another filesystem mounted inside it, and
    any part that could not be read — an unread part has not been shown
    to hold neither.
    """
    found: dict[str, Any] = {
        "files": 0, "bytes": 0, "partial": 0, "repository": None,
        "mount": None, "unreadable": None,
    }
    errors: list[tuple[Path, OSError]] = []
    device = _identity(top)
    for path, kind in _tree_entries(top, errors=errors):
        if path.name.lower() == ".git" and found["repository"] is None:
            found["repository"] = str(path.parent)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append((path, exc))
            continue
        if kind == "dir":
            if (
                device is not None and found["mount"] is None
                and info.st_dev != device[0]
            ):
                found["mount"] = str(path)
            continue
        found["files"] += 1
        found["bytes"] += int(info.st_size)
        if kind == "file" and path.suffix == ".part":
            found["partial"] += 1
    if errors:
        where, exc = errors[0]
        found["unreadable"] = f"{where}: {_reason(exc)}"
    return found


def _is_link(entry: os.DirEntry) -> bool:
    """Whether *entry* leads somewhere else: a symlink or a junction.

    Such an entry is removed as itself and never entered. A Windows
    junction is not a symbolic link to ``is_symlink`` on every supported
    Python, and walking into one would delete whatever it points at. An
    entry that cannot be looked at is treated the same way: removing it
    as itself can only fail, and entering it might not be safe.
    """
    if entry.is_symlink():
        return True
    is_junction = getattr(entry, "is_junction", None)
    if is_junction is not None and is_junction():
        return True
    try:
        info = entry.stat(follow_symlinks=False)
    except OSError:
        return True
    return getattr(info, "st_reparse_tag", 0) == getattr(
        stat, "IO_REPARSE_TAG_MOUNT_POINT", -1,
    )


def _tree_entries(
    top: Path, *, errors: list[tuple[Path, OSError]],
) -> Iterator[tuple[Path, str]]:
    """Yield ``(path, kind)`` for everything under *top*, children first.

    *kind* is ``file``, ``link`` or ``dir``. A directory is yielded after
    its contents, so a caller deleting as it goes always meets it empty.
    A directory that cannot be listed is recorded in *errors* and
    skipped.
    """
    try:
        with os.scandir(top) as listing:
            entries = sorted(listing, key=lambda entry: entry.name)
    except OSError as exc:
        errors.append((top, exc))
        return
    for entry in entries:
        path = Path(entry.path)
        if _is_link(entry):
            yield path, "link"
        elif entry.is_dir(follow_symlinks=False):
            yield from _tree_entries(path, errors=errors)
            yield path, "dir"
        else:
            yield path, "file"


def storage_locations(
    *, creds_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return every place Worsaga keeps something on this machine.

    One entry per location, in a fixed order, whether or not anything is
    there yet: ``name``, ``label``, ``path`` (resolved exactly as the
    commands that write it resolve it), ``exists``, ``size_bytes``,
    ``env`` (the variable that relocates it, or ``None``), ``holds`` (a
    line on what it contains), ``remove_with`` (the command that removes
    it), and ``files`` (the individual files that make it up, each with
    its own ``exists`` and ``size_bytes``). A directory of downloads
    reports ``file_count`` instead of listing them. ``others_can_read``
    is there, and ``True``, when another account on this computer is
    allowed to read one of the files.

    A location that cannot be worked out or looked at — an override that
    names a drive root, a folder that may not be listed — carries an
    ``error`` and is otherwise reported as empty; so does one that is the
    same file as another location. One broken entry never costs the rest
    of the list.

    Read-only: nothing is created, opened for writing, or asked of the
    scheduler.
    """
    _remember_stored_tokens(creds_path)
    locations: list[dict[str, Any]] = []
    try:
        clashes = _colliding_targets(creds_path)
    except (OSError, ValueError):
        clashes = {}

    def _add(
        name: str, label: str, path_of: Any, *, env: str | None, holds: str,
        remove_with: str, files_of: Any, note: str = "", problem: str = "",
        folder: str = "", **extra: Any,
    ) -> None:
        entry: dict[str, Any] = {
            "name": name,
            "label": label,
            "path": "",
            "exists": False,
            "size_bytes": 0,
            "env": env,
            "holds": holds,
            "remove_with": remove_with,
            "files": [],
        }
        try:
            path = path_of()
            entry["path"] = str(path)
            files = files_of(path)
            entry["files"] = files
            entry["exists"] = (
                any(item["exists"] for item in files) or path.is_dir()
            )
            entry["size_bytes"] = sum(item["size_bytes"] for item in files)
            answers = [
                secureio.others_can_read(item["path"])
                for item in files if item["exists"]
            ]
            if any(answers):
                entry["others_can_read"] = True
            problems = [item["error"] for item in files if item.get("error")]
            other = _not_a_folder(path, folder) if folder else None
            if other is not None:
                entry["exists"], entry["measured"] = True, False
                problems.append(other)
        except (OSError, ValueError) as exc:
            problems = [f"could not be worked out or looked at: {exc}"]
        if problem:
            problems.append(problem)
        if name in clashes:
            problems.append(clashes[name])
        if note:
            entry["note"] = note
        if problems:
            entry["error"] = "; ".join(problems)
        entry.update(extra)
        locations.append(entry)

    owned = _owned_config_path()
    owned_holds = _config_holds(owned)

    def _config_files(path: Path) -> list[dict[str, Any]]:
        files = [_file_entry(path, owned_holds)]
        files.extend(
            _file_entry(
                leftover,
                "unfinished write of the config file (may hold the token)",
            )
            for leftover in _temp_leftovers(path)
        )
        return files

    _add(
        "config", "Config file", lambda: owned, env="WORSAGA_CREDS_PATH",
        holds=owned_holds,
        remove_with="worsaga logout",
        files_of=_config_files,
        note=(
            "written by 'worsaga setup'. WORSAGA_CREDS_PATH or --creds-path "
            "makes Worsaga read another file instead, which it never writes"
            + _store_note(owned)
        ),
        problem=_read_problem(owned) or "",
    )
    key_place = config.describe_feedback_key()
    key_what = "the key the sync cache's feedback digests are made with"

    def _key_files(path: Path) -> list[dict[str, Any]]:
        files = [_file_entry(path, key_what)]
        files.extend(
            _file_entry(leftover, "unfinished write of the feedback key")
            for leftover in _temp_leftovers(path)
        )
        return files

    key_note = (
        "beside the config file, never in the cache; made by the first "
        "sync that collects grades, and never printed"
    )
    if key_place["entry"] is not None:
        key_note = (
            "kept in the operating system's credential store beside the "
            f"token, as '{key_place['entry']['service']}' for "
            f"'{key_place['entry']['username']}', not in this file; a file "
            "here was left from before the token moved there, and goes on "
            "the next sync"
        )
    _add(
        "feedback_key", "Feedback key", config.feedback_key_path, env=None,
        holds=(
            f"{key_what}, so that reading the cache confirms no guess at "
            "an instructor's words"
        ),
        remove_with="worsaga logout",
        files_of=_key_files,
        note=key_note,
    )
    try:
        external = _external_credentials_file(creds_path)
        external_problem = _read_problem(external) if external else None
    except OSError as exc:
        # The file named could not even be looked at, so whether it is
        # there, or whose it is, is not known. It is still the one a run
        # would read, and that is the entry it gets.
        external = _named_credentials(creds_path)
        external_problem = f"could not be looked at: {_reason(exc)}"
    if external is not None:
        _add(
            "credentials_file", "Credentials file (yours)", lambda: external,
            env="WORSAGA_CREDS_PATH",
            holds="Moodle site address, API token, user id",
            remove_with="edit or delete it yourself",
            files_of=lambda path: [
                _file_entry(path, "credentials file Worsaga reads"),
            ],
            note="read, never written or removed, by Worsaga",
            problem=external_problem or "",
        )

    stores = (
        ("cache", "Sync cache", cache_store.default_cache_path,
         "WORSAGA_CACHE_PATH",
         "deadlines, file metadata, grades, forum discussion metadata, "
         "recorded changes, the courses you have left; pruned after each "
         "sync by the retention windows", "worsaga purge --cache", True),
        ("cache_demo", "Demo sync cache", cache_store.demo_cache_path,
         "WORSAGA_CACHE_PATH",
         "fabricated demo-mode rows only", "worsaga purge --cache", False),
        ("index", "Search index", textindex.default_index_path,
         "WORSAGA_INDEX_PATH",
         "extracted page text of course materials, and the courses you "
         "have left", "worsaga purge --index", False),
        ("index_demo", "Demo search index", textindex.demo_index_path,
         "WORSAGA_INDEX_PATH",
         "fabricated demo-mode documents only", "worsaga purge --index",
         False),
    )
    for name, label, path_of, env, holds, remove_with, locks in stores:
        note = ""
        if name.endswith("_demo"):
            note = "always beside the real one, so it moves with it"
        _add(
            name, label, path_of, env=env, holds=holds,
            remove_with=remove_with,
            files_of=lambda path, locks=locks: _store_files(path, locks=locks),
            note=note,
        )

    locations.append(_downloads_location(creds_path))

    _add(
        "state", "State directory", config.default_state_dir,
        env="WORSAGA_STATE_DIR",
        holds="small records Worsaga's processes leave for each other",
        remove_with="worsaga purge --state",
        files_of=lambda path: _state_files(),
        folder="state directory",
    )
    _add(
        "autosync", "Auto-sync record", autosync.autosync_record_path,
        env=None,
        holds="the scheduled sync's command line; never credentials",
        remove_with="worsaga auto-sync remove",
        files_of=lambda path: _autosync_files(),
        note="has no override: it describes this machine's one scheduler entry",
    )
    return locations


def _config_holds(path: Path) -> str:
    """Say what the config file holds, from the file itself; no secret read."""
    stored = _read_stored(path)
    if stored is None:
        return (
            "Moodle site address and user id, and the API token unless it "
            "is kept in the operating system's credential store"
        )
    token = stored.get("token")
    holds = isinstance(token, str) and bool(token.strip())
    if config.points_to_store(stored):
        if holds:
            return (
                "Moodle site address, user id and the API token, and a note "
                "that a token is also kept in the operating system's "
                "credential store"
            )
        return (
            "Moodle site address and user id, and a note that the API token "
            "is kept in the operating system's credential store; no token"
        )
    if holds:
        return "Moodle site address, user id and the API token"
    return "Moodle site address and user id; no API token"


def _store_note(owned: Path) -> str:
    """Say where the token is when the config file keeps it in the store.

    From the file alone: listing where things are never asks the store,
    which may be locked or may prompt. The entry's name is left to the
    token line of 'worsaga config', which says it beside where the token
    is used from.
    """
    stored = _read_stored(owned)
    if not config.points_to_store(stored):
        return ""
    if _store_entry_of(stored) is None:
        return (
            ". It says the token is in the operating system's credential "
            "store, but names no entry, site or user id to find it by"
        )
    return (
        ". The token itself is in the operating system's credential store, "
        "in the entry this file names; 'worsaga logout' removes it from there"
    )


def _downloads_location(creds_path: str | Path | None) -> dict[str, Any]:
    """The downloads directory's entry in :func:`storage_locations`."""
    entry: dict[str, Any] = {
        "name": "downloads",
        "label": "Downloads",
        "path": "",
        "exists": False,
        "measured": False,
        "size_bytes": 0,
        "file_count": 0,
        "env": "WORSAGA_DOWNLOADS_DIR",
        "holds": "downloaded course files and study packs",
        "remove_with": "worsaga purge --downloads",
        "files": [],
        "note": (
            "a download or study pack written with --output outside this "
            "directory is wherever you sent it, and is yours to remove"
        ),
    }
    try:
        downloads = config.default_downloads_dir()
        entry["path"] = str(downloads)
        there = downloads.is_dir()
        entry["exists"] = there
        # Measuring means walking the whole tree. An override that names a
        # home directory or a drive is not walked to answer "where are
        # things": it is reported as not Worsaga's, which is the useful
        # part.
        named = _given_link("downloads")
        if named is not None:
            unsafe: str | None = _linked_downloads(*named, downloads)
        elif there:
            unsafe = downloads_refusal(
                downloads, others=_other_locations(creds_path),
            )
        else:
            unsafe = None
        if unsafe is not None:
            entry["note"] = (
                f"not measured. 'worsaga purge --downloads' answers: {unsafe}"
            )
            return entry
        other = _not_a_folder(downloads, "downloads directory")
        if other is not None:
            entry["exists"] = True
            entry["error"] = other
            return entry
        tree = _scan_tree(downloads) if there else None
    except (OSError, ValueError) as exc:
        entry["error"] = f"could not be worked out or looked at: {exc}"
        return entry
    entry["measured"] = True
    if tree is not None:
        entry["size_bytes"] = tree["bytes"]
        entry["file_count"] = tree["files"]
        if tree["unreadable"]:
            entry["error"] = f"part of it could not be read: {tree['unreadable']}"
    return entry


# ── The current account ───────────────────────────────────────────


def _user_id(value: Any, source: str) -> int | None:
    """Read a user id somebody gave. None only where none was given.

    Absent, empty and ``0`` — the value Worsaga itself writes for "not
    known" — are "not given", and leave the account to be worked out
    from what a store holds. Anything else must be a whole number above
    zero. A malformed or negative id is somebody naming an account and
    getting it wrong, and treating it as unnamed would hand the choice
    to the store, which then picks whichever single account it holds.
    """
    if value is None or isinstance(value, bool):
        number: Any = None if value is None else "not a number"
    elif isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str):
        text = value.strip()
        try:
            number = int(text) if text else None
        except ValueError:
            number = "not a number"
    else:
        number = "not a number"
    if number is None or number == 0:
        return None
    if isinstance(number, int) and number > 0:
        return number
    raise ValueError(
        f"{source} is not a Moodle user id: it must be a whole number above "
        "0 (leave it unset to let Worsaga work the account out). The value "
        "it holds is not repeated here"
    )


def _credentials_for_account(path: Path) -> dict[str, Any]:
    """Read the credentials file the account is configured in, or say why not."""
    try:
        loaded = config._load_config_file(path)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"the credentials file {path} could not be read "
            f"({_reason(exc)}), so the account this machine is set up for "
            "is not known"
        ) from None
    if not isinstance(loaded, dict):
        raise ValueError(
            f"the credentials file {path} does not hold a JSON object, so "
            "the account this machine is set up for is not known"
        )
    return loaded


def configured_account(
    *,
    url: str | None = None,
    userid: int | None = None,
    creds_path: str | Path | None = None,
    demo: bool = False,
) -> dict[str, Any] | None:
    """Return the site and user id this machine is set up for, offline.

    ``{"site": <canonical origin>, "user_id": <int or None>}``, or
    ``None`` when no site is configured at all. Resolved the way
    :meth:`worsaga.config.MoodleConfig.load` resolves it — arguments,
    then the environment, then the credentials file — except that
    **no token is needed**: a purge has to work for somebody who has
    just logged out, or whose token was revoked, and it makes no request
    to find anything out. A user id that is not set is ``None``; see
    :func:`_current_owner` for what that means.

    Raises ``ValueError`` for a user id that was given and is not one,
    and for a credentials file that was needed and could not be read:
    both leave the current account unknown, and a purge must not guess.
    Demo mode reads nothing: its account is the demo one.
    """
    if demo:
        return {"site": canonical_origin(DEMO_BASE_URL), "user_id": DEMO_USERID}
    site: Any = url or os.environ.get("WORSAGA_URL", "")
    chosen: int | None = None
    need_user = False
    if userid is not None:
        chosen = _user_id(userid, "--userid")
    elif os.environ.get("WORSAGA_USERID", ""):
        chosen = _user_id(os.environ["WORSAGA_USERID"], "WORSAGA_USERID")
    else:
        need_user = True
    if not site or need_user:
        try:
            path = config._find_config_file(creds_path)
        except OSError as exc:
            named = _named_credentials(creds_path) or _owned_config_path()
            raise ValueError(
                f"the credentials file {named} could not be looked at "
                f"({_reason(exc)}), so the account this machine is set up "
                "for is not known"
            ) from None
        if path is not None:
            stored = _credentials_for_account(path)
            if not site:
                site = stored.get("url") or ""
                if not isinstance(site, str):
                    raise ValueError(
                        f"the 'url' in {path} is not a site address, so the "
                        "account this machine is set up for is not known"
                    )
            if need_user:
                chosen = _user_id(stored.get("userid"), f"the 'userid' in {path}")
    if not isinstance(site, str) or not site.strip():
        return None
    return {"site": canonical_origin(site), "user_id": chosen}


# ── What a store holds, and for whom ──────────────────────────────

_DEMO_ORIGIN = canonical_origin(DEMO_BASE_URL)


def _groups(counts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold a store's per-key counts into one entry per owner.

    An owner is an account — a scope key, or a legacy key whose stamp
    names the account it is waiting to be filed under — or nobody: the
    legacy keys no stamp attributes, which are the quarantined rows.
    """
    folded: dict[tuple[str, int] | None, dict[str, Any]] = {}
    for entry in counts:
        key = str(entry["key"])
        if is_scoped_key(key):
            owner: tuple[str, int] | None = (
                scope_origin(key), int(scope_principal(key) or 0),
            )
        elif entry.get("principal") is not None:
            owner = (canonical_origin(key), int(entry["principal"]))
        else:
            owner = None
        group = folded.setdefault(owner, {
            "kind": "quarantined" if owner is None else "account",
            "site": "" if owner is None else owner[0],
            "user_id": None if owner is None else owner[1],
            "rows": 0,
            "keys": 0,
        })
        group["rows"] += int(entry.get("rows") or 0)
        group["keys"] += 1
        if "pages" in entry:
            group["pages"] = group.get("pages", 0) + int(entry["pages"] or 0)
    return [
        folded[owner] for owner in sorted(
            folded, key=lambda owner: (owner is None, owner or ("", 0)),
        )
    ]


def _current_owner(
    groups: list[dict[str, Any]], account: dict[str, Any] | None,
) -> tuple[str, int] | None:
    """Return whose rows in this store count as the current account's.

    The configured site and user id, when both are known. A user id is
    often not configured at all (credentials from the environment need
    none), and then the store answers as it answers every offline read:
    the one account it holds for that site is the account, and several
    are nobody's (:func:`_account_problem` refuses that case).
    """
    if account is None:
        return None
    site = account["site"]
    if account.get("user_id") is not None:
        return site, int(account["user_id"])
    held = [
        group for group in groups
        if group["kind"] == "account" and group["site"] == site
    ]
    if len(held) == 1:
        return site, int(held[0]["user_id"])
    return None


def _account_problem(
    groups: list[dict[str, Any]],
    account: dict[str, Any] | None,
    account_error: str | None,
    conflict: str | None = None,
) -> str | None:
    """Why this store's current account cannot be told, or None.

    Asked whatever else is selected. A store holding real accounts' rows
    where the current one cannot be named is a request that cannot be
    carried out, and removing the demo rows or the quarantined ones
    beside it while reporting success would hide that. *conflict* says
    why the stores this purge covers, taken together, name no one
    account (:func:`_one_account`); every store holding the site's rows
    is then refused, not only the one that happens to hold two.
    """
    real = [
        group for group in groups
        if group["kind"] == "account" and group["site"] != _DEMO_ORIGIN
    ]
    if not real:
        return None
    remedy = (
        "Nothing in it was touched. Pass --url and --userid to name the "
        "account, or --all-accounts to remove every account's rows."
    )
    if account_error:
        return f"the current account could not be worked out: {account_error}. {remedy}"
    if account is None:
        return (
            "no Moodle site is configured, so there is no current account "
            f"whose rows these could be. {remedy}"
        )
    held = [group for group in real if group["site"] == account["site"]]
    if conflict and held:
        return f"{conflict}. {remedy}"
    if account.get("user_id") is None and len(held) > 1:
        return (
            f"it holds more than one account for {account['site']} and no "
            "user id is configured, so there is no telling which is the "
            f"current one. {remedy}"
        )
    return None


def _mark(
    groups: list[dict[str, Any]],
    *,
    account: dict[str, Any] | None,
    quarantined: bool,
    all_accounts: bool,
    conflict: bool = False,
) -> list[dict[str, Any]]:
    """Say, for each owner in a store, whether this purge removes it.

    ``--all-accounts`` is every account; the rows no account can read are
    a separate choice, ``--quarantined``, whatever else is asked. With a
    *conflict* between the stores (:func:`_one_account`) no account is
    the current one, in this store or any other.
    """
    current = None if conflict else _current_owner(groups, account)
    for group in groups:
        owner = (
            None if group["kind"] == "quarantined"
            else (group["site"], group["user_id"])
        )
        group["current"] = owner is not None and owner == current
        group["demo"] = owner is not None and owner[0] == _DEMO_ORIGIN
        if group["kind"] == "quarantined":
            group["selected"] = bool(quarantined)
        else:
            group["selected"] = bool(
                all_accounts or group["current"] or group["demo"]
            )
    return groups


def _kept_lines(groups: list[dict[str, Any]], unit: str) -> list[str]:
    """Describe what a purge leaves in a store, and what would remove it."""
    lines = []
    for group in groups:
        if group["selected"]:
            continue
        if group.get("kept_by_demo_mode"):
            lines.append(
                f"{group['rows']} {unit} stay: demo mode removes demo data "
                "only, and from a file that holds nothing else"
            )
        elif group["kind"] == "quarantined":
            lines.append(
                f"{group['rows']} older {unit} no account can read stay "
                "(add --quarantined to remove them)"
            )
        else:
            lines.append(
                f"{group['rows']} {unit} of another account stay: "
                f"{group['site']}, user id {group['user_id']} (add "
                "--all-accounts to remove every account's rows)"
            )
    return lines


#: Per store: its label, what it counts, and the functions that read,
#: open and judge it.
_STORES: dict[str, dict[str, Any]] = {
    "cache": {
        "label": "Sync cache",
        "unit": "rows",
        "path": cache_store.default_cache_path,
        "demo_path": cache_store.demo_cache_path,
        "variable": "WORSAGA_CACHE_PATH",
        "counts": cache_store.stored_row_counts,
        "refusal": cache_store.write_refusal,
        "open": cache_store.CacheStore.open_for_removal,
        "tables": cache_store.STORE_TABLES,
        "schema": (cache_store._SCHEMA,),
        "version": cache_store.SCHEMA_VERSION,
        "locks": True,
    },
    "index": {
        "label": "Search index",
        "unit": "documents",
        "path": textindex.default_index_path,
        "demo_path": textindex.demo_index_path,
        "variable": "WORSAGA_INDEX_PATH",
        "counts": textindex.stored_row_counts,
        "refusal": textindex.write_refusal,
        "open": textindex.TextIndexStore.open_for_removal,
        "tables": textindex.STORE_TABLES,
        "schema": (textindex._SCHEMA, textindex._FTS_SCHEMA),
        "version": textindex.SCHEMA_VERSION,
        "locks": False,
    },
}


@functools.lru_cache(maxsize=None)
def _own_columns(kind: str) -> dict[str, frozenset[str] | None]:
    """Each table a store of *kind* is made of, and the columns it has.

    Taken from the schema this build creates, built in a database of its
    own in memory, so it cannot drift from what a store holds. No
    release has added a column to any of these tables or taken one
    away, so a table of the same name with other columns was made by
    something else. The tables SQLite keeps behind the full-text table
    are its own business and are known by name alone (``None``); one
    this SQLite cannot build has no columns that are Worsaga's.
    """
    spec = _STORES[kind]
    built: dict[str, frozenset[str]] = {}
    conn = sqlite3.connect(":memory:")
    try:
        for script in spec["schema"]:
            try:
                conn.executescript(script)
            except sqlite3.Error:
                continue
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall():
            built[name] = frozenset(
                row[0] for row in conn.execute(
                    "SELECT name FROM pragma_table_info(?)", (name,),
                )
            )
    finally:
        conn.close()
    shadows = {name for name in spec["tables"] if name.startswith("pages_")}
    return {
        name: None if name in shadows else built.get(name, frozenset())
        for name in spec["tables"]
    }


def _store_shape(path: Path) -> dict[str, Any] | None:
    """Say what the SQLite file at *path* is made of, read-only.

    ``{"objects": {name: (type, columns)}, "version": ...}``: every table,
    view and trigger its schema holds, SQLite's own bookkeeping left out,
    each table with its column names, and the version its ``meta`` table
    records. ``None`` when there is no file; ``StoreUnreadableError``
    when there is one and this could not be read from it.

    A full-text table in a format this SQLite does not know cannot even
    say what its columns are. Its columns are then ``None``, and
    ``text_unreadable`` says why: whose documents the index holds is
    still read from its other tables, which is what decides how it may
    be purged (:func:`_store_target`).
    """
    text_unreadable = None
    try:
        conn = cache_store._open_read_only(path)
        if conn is None:
            return None
        try:
            objects: dict[str, tuple[str, frozenset[str] | None]] = {}
            for kind, name in conn.execute(
                "SELECT type, name FROM sqlite_master"
                " WHERE type IN ('table', 'view', 'trigger')"
                " AND name NOT LIKE 'sqlite!_%' ESCAPE '!'"
            ).fetchall():
                columns: frozenset[str] | None = frozenset()
                if kind == "table":
                    try:
                        columns = frozenset(
                            str(row[0]) for row in conn.execute(
                                "SELECT name FROM pragma_table_info(?)", (name,),
                            )
                        )
                    except sqlite3.Error as exc:
                        if not textindex._is_fts_format_error(exc):
                            raise
                        columns, text_unreadable = None, str(exc)
                objects[str(name)] = (str(kind), columns)
            version = cache_store._stored_version(conn, "schema_version")
        finally:
            conn.close()
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        reason = str(exc) or type(exc).__name__
        raise cache_store.StoreUnreadableError(
            f"the store at {path} could not be read: {reason}",
            reason=reason,
            needs_writable_open=cache_store._needs_writable_open(exc),
            damaged=cache_store._is_damage(exc),
        ) from exc
    return {
        "objects": objects, "version": version,
        "text_unreadable": text_unreadable,
    }


def _not_its_own(
    kind: str, objects: dict[str, tuple[str, frozenset[str] | None]],
) -> str | None:
    """Say what in a database Worsaga did not make, or None if nothing.

    Every object has to be one of the tables a store of *kind* is made
    of, column for column. A table that only shares a name with one —
    ``documents`` in somebody's notes — is not Worsaga's, and neither is
    a view or a trigger, which Worsaga never creates. A full-text table
    whose columns this SQLite cannot read is known by its name, as its
    shadow tables are, but only beside the index's own table of
    documents, shaped as Worsaga makes it: a full-text table called
    ``pages`` is anybody's to make, and one whose columns cannot be read
    was never compared with anything.
    """
    own = _own_columns(kind)
    strangers = [
        name for name, (otype, _) in objects.items()
        if otype != "table" or name not in own
    ]
    documents = objects.get("documents")
    indexed = (
        kind == "index" and documents is not None
        and documents == ("table", own.get("documents"))
    )
    unread = [
        name for name, (otype, columns) in objects.items()
        if otype == "table" and name in own and own[name] is not None
        and columns is None and not indexed
    ]
    misshapen = [
        name for name, (otype, columns) in objects.items()
        if otype == "table" and name in own
        and own[name] is not None and columns is not None
        and columns != own[name]
    ]
    parts = []
    if strangers:
        shown = ", ".join(strangers[:5]) + (", ..." if len(strangers) > 5 else "")
        parts.append(f"it holds tables Worsaga never creates ({shown})")
    if misshapen:
        shown = ", ".join(misshapen[:5]) + (", ..." if len(misshapen) > 5 else "")
        one = len(misshapen) == 1
        parts.append(
            f"its {shown} {'table is' if one else 'tables are'} not shaped "
            f"like Worsaga's: {'it has' if one else 'they have'} other columns"
        )
    if unread:
        shown = ", ".join(unread[:5])
        parts.append(
            f"this SQLite cannot read its full-text table {shown}, and "
            "nothing beside it is the search index's own table of documents"
        )
    return "; ".join(parts) or None


#: The table that shows a database is a store of each kind: the one it
#: keeps its own record in, whose columns nothing else would choose.
#: Every release has made it, together with the rest of the store's
#: tables, so no store is without it. The other tables are no evidence
#: on their own: a table of settings is anybody's, ``pages(doc_id, page,
#: text)`` is how anybody's notes might be kept, and a log of runs with
#: a site and a summary could be any tool's.
_EVIDENCE = {"cache": "items", "index": "documents"}


def _compared(
    kind: str, objects: dict[str, tuple[str, frozenset[str] | None]],
) -> bool:
    """Whether the table that shows a file is a store of *kind* is there.

    It has to be the store's own record (:data:`_EVIDENCE`), column for
    column. Without it, nothing in the file shows it is a store, whatever
    its tables are called and however they are shaped.
    """
    name = _EVIDENCE[kind]
    own = _own_columns(kind).get(name)
    return own is not None and objects.get(name) == ("table", own)


def _survey(path: Path, kind: str) -> dict[str, Any]:
    """Say what the file at a store's path is, reading nothing but that.

    ``state`` is one of:

    - ``empty`` — a database with nothing in it, or a file of no bytes;
    - ``readable`` — a Worsaga store this build can count (``counts``);
    - ``newer`` / ``unreadable`` — Worsaga's, or damaged past telling,
      and either way whose rows it holds cannot be counted;
    - ``foreign`` — not a Worsaga store at all: a link, a directory, a
      file that is not SQLite, or a database holding anything Worsaga
      does not create;
    - ``unreachable`` / ``busy`` — it could not be looked at.

    What a database holds is judged before what its version marker
    says: a marker is one row anybody's table of that name can hold,
    and a file is taken for a store at all, readable or not, only on the
    evidence of the store's own record, column for column
    (:func:`_compared`). An ``unreadable`` file says whether that
    evidence was seen (``identified``): SQLite can fail before its
    tables are listed, on a damaged schema or a transaction a crash left
    half-finished, and then nothing shows whose file it is.
    """
    spec = _STORES[kind]
    identified = False
    info = _lstat(path)
    if info is None:
        return {"state": "unreachable", "reason": "it is no longer there"}
    if stat.S_ISLNK(info.st_mode):
        return {
            "state": "foreign",
            "reason": "it is a symbolic link, and Worsaga neither follows a "
                      "link to a store nor removes one in its place",
        }
    if not stat.S_ISREG(info.st_mode):
        return {"state": "foreign", "reason": "it is not a regular file"}
    if info.st_size == 0:
        return {"state": "empty"}
    try:
        with open(path, "rb") as handle:
            header = handle.read(len(_SQLITE_HEADER))
    except OSError as exc:
        return {"state": "unreachable", "reason": _reason(exc)}
    if header != _SQLITE_HEADER:
        return {
            "state": "foreign",
            "reason": "it is not a SQLite database at all, so it is not one "
                      "of Worsaga's stores",
        }
    try:
        shape = _store_shape(path)
        if shape is None:
            return {"state": "unreachable", "reason": "it is no longer there"}
        objects = shape["objects"]
        version = shape["version"]
        newer = version is not None and version > spec["version"]
        strange = _not_its_own(kind, objects)
        if strange is not None:
            return {
                "state": "foreign",
                "reason": strange + (
                    ", so it is not known to be one of Worsaga's stores, "
                    "whatever its version marker says. If a newer Worsaga "
                    "did write it, that version can purge it"
                    if newer else ", so it is not one of Worsaga's stores"
                ),
            }
        if not objects:
            return {"state": "empty"}
        if set(objects) == {"meta"}:
            # A table of settings, which anybody's database may have, and
            # none of the tables Worsaga keeps its data in: nothing shows
            # the file is a store, whatever the settings say.
            return {
                "state": "foreign",
                "reason": "it holds none of the tables Worsaga keeps its "
                          "data in, only a table of settings, so it is not "
                          "known to be one of Worsaga's stores",
            }
        if not _compared(kind, objects):
            return {
                "state": "foreign",
                "reason": f"it has no {_EVIDENCE[kind]} table shaped as "
                          f"Worsaga's {spec['label'].lower()} makes it, and "
                          "what else it holds could be anybody's, so it is "
                          "not known to be one of Worsaga's stores",
            }
        identified = True
        if newer:
            return {
                "state": "newer",
                "reason": spec["refusal"](path) or (
                    f"{path} was written by a newer Worsaga than this one"
                ),
            }
        if "meta" not in objects:
            return {
                "state": "unreadable", "identified": True,
                "reason": "it has Worsaga's tables but no record of which "
                          "Worsaga wrote it",
            }
        counts = spec["counts"](path) or []
    except cache_store.StoreUnreadableError as exc:
        reason = exc.reason or str(exc)
        if _is_lock_error(exc):
            return {"state": "busy", "reason": reason}
        if exc.damaged or exc.needs_writable_open:
            return {
                "state": "unreadable", "identified": identified,
                "reason": reason,
            }
        return {"state": "unreachable", "reason": reason}
    # A full-text table this SQLite cannot read still leaves whose
    # documents these are known, and no page of theirs can be deleted
    # one by one: such an index can only go as a whole file.
    return {
        "state": "readable", "counts": counts,
        "text_unreadable": shape["text_unreadable"],
    }


def _new_store_target(
    kind: str, path: Path | None, *, demo_file: bool,
) -> dict[str, Any]:
    """A store's entry in a preview, before anything is known about it."""
    spec = _STORES[kind]
    return {
        "name": f"{kind}_demo" if demo_file else kind,
        "flag": f"--{kind}",
        "kind": "store",
        "store": kind,
        "label": f"Demo {spec['label'].lower()}" if demo_file else spec["label"],
        "path": "" if path is None else str(path),
        "exists": False,
        "size_bytes": 0,
        "unit": spec["unit"],
        "contents": [],
        "kept": [],
        "actions": [],
        "status": "planned",
        "removal": None,
    }


def _data_dir() -> Path:
    """Where the stores, the downloads and the state live by default.

    As the platform names it, before anything resolves it.
    """
    return Path(platformdirs.user_data_dir(config._APP_NAME))


#: Each location a purge deletes or empties: the variable that moves it,
#: and where it is otherwise, both as named, before anything resolves
#: them (:func:`worsaga.config.default_state_dir` and the others resolve
#: both the same way).
_NAMED_LOCATIONS: dict[str, tuple[str, Any]] = {
    "cache": ("WORSAGA_CACHE_PATH", lambda: _data_dir() / "cache.db"),
    "index": ("WORSAGA_INDEX_PATH", lambda: _data_dir() / "search.db"),
    "downloads": ("WORSAGA_DOWNLOADS_DIR", lambda: _data_dir() / "downloads"),
    "state": ("WORSAGA_STATE_DIR", _data_dir),
}


def _where_worsaga_keeps_it(kind: str, path: Path, *, demo_file: bool) -> bool:
    """Whether *path* is the store's own place rather than one it was sent to.

    That is where the platform puts it when no variable moves it, or
    demo mode's file beside that, resolved as the store's own path is.
    """
    try:
        own = _NAMED_LOCATIONS[kind][1]().resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    if demo_file:
        own = cache_store.demo_sibling(own)
    return os.path.normcase(str(own)) == os.path.normcase(str(path))


def _given_link(name: str) -> tuple[Path, str] | None:
    """The location *name* as named, and what link it is, if it is one.

    Every location is resolved before it is used, which is what lets two
    of them be told apart and is wrong for this one question: resolved,
    a link is what it leads to, and that is a regular file or directory.
    So the name as given — the override, or where the platform puts it
    when there is none — is looked at too, without following it: a
    symbolic link, or a Windows junction or mount point, which follow the
    same way and which ``is_symlink`` does not report on every supported
    Python. Only the last component is: a parent that is a link (macOS's
    ``/var``, say) is how the system spells a place, and is followed as
    everything else follows it. ``(path, "a symbolic link")`` or
    ``(path, "a junction")``, else None.
    """
    variable, default = _NAMED_LOCATIONS[name]
    raw = os.environ.get(variable, "").strip()
    given: Path | None = None
    if raw:
        try:
            given = Path(raw).expanduser()
        except RuntimeError:
            given = Path(raw)
        if not given.is_absolute():
            # Refused for being relative, so the default is used.
            given = None
    try:
        given = given or default()
        info = os.lstat(given)
    except (OSError, ValueError):
        return None
    if stat.S_ISLNK(info.st_mode):
        return given, "a symbolic link"
    if getattr(info, "st_reparse_tag", 0) == getattr(
        stat, "IO_REPARSE_TAG_MOUNT_POINT", -1,
    ):
        return given, "a junction"
    return None


def _store_target(
    kind: str, path: Path, *, demo_file: bool, options: dict[str, Any],
) -> dict[str, Any]:
    """Describe one store file and what the purge would do to it.

    Read-only: the store is looked at through a read-only connection, so a
    listing never creates, migrates or re-permissions the file it is
    describing. ``removal`` says what is to happen — ``whole_file`` (the file
    and what is beside it), ``litter`` (no database, but what a crash left
    beside one), or ``rows`` (the selected owners' rows) — and is what
    :func:`run_purge` checks the store against before it acts.
    """
    spec = _STORES[kind]
    target = _new_store_target(kind, path, demo_file=demo_file)
    try:
        files = _store_files(path, locks=spec["locks"])
    except (OSError, ValueError) as exc:
        return _refused(target, (
            f"{path} and what is beside it could not be looked at "
            f"({_reason(exc)}). Nothing was touched."
        ))
    target["exists"] = files[0]["exists"]
    target["size_bytes"] = sum(item["size_bytes"] for item in files)
    problems = [f"{item['path']} {item['error']}" for item in files if item.get("error")]
    if problems:
        return _refused(target, f"{problems[0]}. Nothing was touched.")
    present = [item for item in files if item["exists"]]
    whole_file = [
        {"delete": item["path"], "what": item["what"],
         "bytes": item["size_bytes"]}
        for item in present
    ]
    if not files[0]["exists"]:
        # No database. Anything still beside it — a journal a crash left,
        # a lock nobody released — is Worsaga's litter and goes.
        target["actions"] = whole_file
        if whole_file:
            target["removal"] = "litter"
        else:
            target["status"] = "absent"
        return target

    survey = _survey(path, kind)
    state = survey["state"]
    if state == "busy":
        target.update(status="busy", error=(
            f"{path} is in use by another Worsaga process "
            f"({survey['reason']}). Let it finish and run the purge again. "
            "Nothing in it was touched."
        ))
        return target
    if state in ("foreign", "unreachable"):
        return _refused(target, (
            f"{path} was not touched: {survey['reason']}. Worsaga removes "
            "only a store it can tell is its own, and --all-accounts does "
            "not change that. Point the variable that moved it somewhere "
            "else, or remove the file yourself if you are sure what it is."
        ))
    demo_only = bool(options.get("demo"))
    if (
        state == "unreadable" and not survey.get("identified")
        and not _where_worsaga_keeps_it(kind, path, demo_file=demo_file)
    ):
        # Nothing showed the file is a store before SQLite stopped
        # reading it. Where Worsaga keeps a store unprompted, a damaged
        # file is a damaged store; anywhere a variable sent it, the file
        # there may be anybody's.
        return _refused(target, (
            f"{path} was not touched: its contents could not be read "
            f"({survey['reason']}) before anything in it showed that it is "
            f"a {spec['label'].lower()}, so it is not known to be one of "
            "Worsaga's stores. Worsaga removes only a store it can tell is "
            "its own, and --all-accounts does not change that outside the "
            f"folder Worsaga keeps it in. Point {spec['variable']} somewhere "
            "else, or remove the file yourself if you are sure what it is."
        ))
    if state in ("newer", "unreadable"):
        what = (
            survey["reason"] if state == "newer"
            else f"its contents could not be read ({survey['reason']})"
        )
        if demo_only:
            return _refused(target, (
                f"{what}, so whose data it holds cannot be told, and demo "
                f"mode removes only what demo mode wrote. {_NOT_DEMOS}"
            ))
        if options["all_accounts"]:
            target["removal"] = "whole_file"
            target["actions"] = whole_file
            target["warning"] = (
                f"{what}, so whose data it holds could not be determined. "
                "--all-accounts removes the whole file regardless"
            )
            return target
        return _refused(target, (
            f"{what}, so there is no telling whose rows are in it. Nothing "
            "in it was touched. --all-accounts removes the file whole, "
            "whatever it holds."
        ))
    if state == "empty":
        target["removal"] = "whole_file"
        target["actions"] = whole_file
        return target

    groups = _groups(survey["counts"])
    problem = _account_problem(
        groups, options["account"], options.get("account_error"),
        options.get("account_conflict"),
    )
    groups = _mark(
        groups,
        account=options["account"],
        quarantined=options["quarantined"],
        all_accounts=options["all_accounts"],
        conflict=bool(options.get("account_conflict")),
    )
    target["contents"] = groups
    target["kept"] = _kept_lines(groups, spec["unit"])
    strangers = [
        (group["kind"], group["site"], group["user_id"] or 0)
        for group in groups if not group.get("demo")
    ]
    if demo_only and strangers:
        # Demo's sibling is named after the real store, so a real store
        # that used to have that name — before an override moved the
        # real one beside it — is what a demo purge would find there.
        for group in groups:
            group["selected"] = False
            group["kept_by_demo_mode"] = True
        target["kept"] = _kept_lines(groups, spec["unit"])
        return _refused(target, (
            f"{path} holds data that is not demo mode's "
            f"({_owners_text(sorted(strangers))}), and demo mode removes "
            f"only what demo mode wrote. {_NOT_DEMOS}"
        ))
    if problem is not None and not options["all_accounts"]:
        for group in groups:
            group["selected"] = False
        return _refused(target, problem)
    selected = [group for group in groups if group["selected"]]
    remaining = [group for group in groups if not group["selected"]]
    if not remaining:
        target["removal"] = "whole_file"
        target["actions"] = whole_file
    elif selected and survey.get("text_unreadable"):
        # Refused here, so that the listing says it, rather than met as
        # SQLite's own error part-way through the run.
        needed = sorted({
            "--quarantined" if group["kind"] == "quarantined"
            else "--all-accounts"
            for group in remaining
        })
        for group in groups:
            group["selected"] = False
        return _refused(target, (
            f"this SQLite (version {sqlite3.sqlite_version}) cannot read its "
            "full-text tables, which are in a newer format, so it cannot "
            "remove some of its documents and keep the rest. Nothing in it "
            f"was touched. Add {' and '.join(needed)} to remove the whole "
            "file, then run 'worsaga index' to build it again."
        ))
    elif selected:
        target["removal"] = "rows"
        for group in selected:
            target["actions"].append(_row_action(path, group, spec["unit"]))
        target["actions"].append({
            "vacuum": str(path),
            "what": "best-effort space reclamation, not secure erasure",
        })
    else:
        target["status"] = "nothing"
        target["note"] = "it holds nothing for the current account"
    return target


def _not_a_folder(path: Path, what: str) -> str | None:
    """Say that something else is where *what*, a folder, goes, or None.

    A file there reads as a folder with nothing in it, to whatever only
    asks for the files it knows by name.
    """
    if path.is_dir() or not os.path.lexists(path):
        return None
    return f"{path} exists and is not a directory, so it is not Worsaga's {what}"


def _refused(target: dict[str, Any], why: str) -> dict[str, Any]:
    target.update(status="refused", error=why, actions=[], removal=None)
    return target


def _row_action(
    path: Path, group: dict[str, Any], unit: str,
) -> dict[str, Any]:
    action: dict[str, Any] = {
        "delete_rows": str(path),
        "what": (
            f"older {unit} no account can read"
            if group["kind"] == "quarantined"
            else f"{unit} of {group['site']}, user id {group['user_id']}"
        ),
        "rows": group["rows"],
    }
    if group["kind"] == "account":
        action["site"] = group["site"]
        action["user_id"] = group["user_id"]
    return action


# ── Downloads ─────────────────────────────────────────────────────


def downloads_refusal(
    path: Path, *, repository: str | None = None,
    others: Iterable[tuple[str, Path]] = (),
    unreadable: str | None = None, mount: str | None = None,
) -> str | None:
    """Why the downloads directory at *path* will not be emptied, or None.

    The purge deletes everything under this directory, so it has to be
    Worsaga's. The default always is. ``WORSAGA_DOWNLOADS_DIR`` can name
    anything, and a value that names something else is refused rather
    than emptied: the root of a drive or filesystem or any mount point,
    a home directory or anything containing one, the directory the
    command is running in or anything containing it, a directory that
    holds a file Worsaga keeps somewhere else (its config, a credentials
    file in use, a store or its sidecars, a state record, the scheduled
    sync's files), a repository's own ``.git`` folder or a directory with
    a git repository anywhere in it (Worsaga never creates one, so
    somebody else's work is in there), one
    with another filesystem mounted inside it, and one whose every part
    could not be read, since an unread part has not been shown to be
    none of those. Home and working directories are compared by what the
    filesystem says they are, not by how they are spelled.
    """
    reason = None
    resolved = _resolved(path)
    if resolved.parent == resolved:
        reason = "it is the root of a drive or filesystem"
    elif os.path.ismount(resolved):
        reason = "it is a mount point, the root of a filesystem of its own"
    elif ".git" in (path.name.lower(), resolved.name.lower()):
        # A repository's own folder holds its objects and refs and no
        # ``.git`` of its own, so the look for one inside finds nothing.
        reason = "it is a git repository's own folder"
    if reason is None:
        try:
            home: Path | None = Path.home()
        except (RuntimeError, OSError):
            home = None
        if home is not None and _encloses(resolved, home):
            reason = (
                "it is your home directory" if _encloses(home, resolved)
                else "your home directory is inside it"
            )
    if reason is None:
        try:
            here: Path | None = Path.cwd()
        except OSError:
            here = None
        if here is not None and _encloses(resolved, here):
            reason = (
                "it is the directory this command is running in"
                if _encloses(here, resolved)
                else "the directory this command is running in is inside it"
            )
    if reason is None:
        for label, other in others:
            if _encloses(resolved, other):
                reason = f"it also holds Worsaga's {label} ({other})"
                break
    if reason is None and repository is not None:
        reason = f"it contains a git repository ({repository})"
    if reason is None and mount is not None:
        reason = f"another filesystem is mounted inside it ({mount})"
    if reason is None and unreadable is not None:
        reason = (
            f"part of it could not be read ({unreadable}), so it has not "
            "been shown to hold nothing that is not Worsaga's"
        )
    if reason is None:
        return None
    return (
        f"refusing to empty {path}: {reason}. Worsaga only clears a "
        "downloads directory that is its own; WORSAGA_DOWNLOADS_DIR points "
        "this one somewhere it is not. Remove what you want gone from it "
        "yourself, or point the variable at a directory used for nothing "
        "else."
    )


def _linked_downloads(link: Path, what: str, path: Path) -> str:
    """Why the downloads directory named by a link is not emptied."""
    return (
        f"refusing to empty {link}: it is {what} (to {path}). Worsaga only "
        "clears a downloads directory that is its own, and neither follows a "
        "link to one nor removes the link in its place. Point "
        "WORSAGA_DOWNLOADS_DIR at the directory itself, or remove what you "
        "want gone from it yourself."
    )


def _downloads_target(creds_path: str | Path | None = None) -> dict[str, Any]:
    target: dict[str, Any] = {
        "name": "downloads",
        "flag": "--downloads",
        "kind": "tree",
        "label": "Downloads",
        "path": "",
        "exists": False,
        "size_bytes": 0,
        "file_count": 0,
        "partial_downloads": 0,
        "actions": [],
        "status": "planned",
    }
    try:
        path = config.default_downloads_dir()
        target["path"] = str(path)
        named = _given_link("downloads")
        if named is not None:
            target.update(path=str(named[0]), exists=True, measured=False)
            return _refused(target, _linked_downloads(*named, path))
        other = _not_a_folder(path, "downloads directory")
        if other is not None:
            target["exists"] = True
            target["measured"] = False
            return _refused(target, f"{other}. Nothing was touched.")
        target["exists"] = path.is_dir()
        if not target["exists"]:
            target["status"] = "absent"
            return target
        # What can be told without walking the tree is told first, so a
        # directory that is plainly not Worsaga's is refused without
        # reading all of it.
        refusal = downloads_refusal(path, others=_other_locations(creds_path))
        if refusal is not None:
            target["measured"] = False
            return _refused(target, refusal)
        tree = _scan_tree(path)
    except (OSError, ValueError) as exc:
        return _refused(target, (
            f"the downloads directory could not be looked at ({exc}). "
            "Nothing was touched."
        ))
    target["size_bytes"] = tree["bytes"]
    target["file_count"] = tree["files"]
    target["partial_downloads"] = tree["partial"]
    refusal = downloads_refusal(
        path, repository=tree["repository"], mount=tree["mount"],
        unreadable=tree["unreadable"],
    )
    if refusal is not None:
        return _refused(target, refusal)
    target["actions"] = [{
        "delete_tree": str(path),
        "what": (
            "every downloaded file, study pack and unfinished download, and "
            "anything else saved inside it"
        ),
        "files": tree["files"],
        "bytes": tree["bytes"],
    }, {
        "remove_dir": str(path),
        "what": "the downloads directory itself, which this leaves empty",
    }]
    return target


# ── State ─────────────────────────────────────────────────────────


def _state_target() -> dict[str, Any]:
    directory = config.default_state_dir()
    target: dict[str, Any] = {
        "name": "state",
        "flag": "--state",
        "kind": "files",
        "label": "State records",
        "path": str(directory),
        "exists": False,
        "size_bytes": 0,
        "actions": [],
        "status": "planned",
        "note": (
            "removing these forgets a pause a site asked for and a pause on "
            "unattended syncs, so the next run starts as if neither had "
            "been recorded"
        ),
    }
    named = _given_link("state")
    if named is not None:
        link, what = named
        target.update(path=str(link), exists=True)
        return _refused(target, (
            f"{link} is {what} (to {directory}), and Worsaga neither follows "
            "a link to its state directory nor removes one in its place. "
            "Nothing was touched. Point WORSAGA_STATE_DIR at the directory "
            "itself."
        ))
    try:
        other = _not_a_folder(directory, "state directory")
        if other is not None:
            target["exists"] = True
            target["measured"] = False
            return _refused(target, f"{other}. Nothing was touched.")
        files = [item for item in _state_files() if item["exists"]]
    except OSError as exc:
        return _refused(target, (
            f"{directory} could not be listed ({_reason(exc)}). Nothing was "
            "touched."
        ))
    target["exists"] = bool(files)
    target["size_bytes"] = sum(item["size_bytes"] for item in files)
    problems = [f"{item['path']} {item['error']}" for item in files if item.get("error")]
    if problems:
        return _refused(target, f"{problems[0]}. Nothing was touched.")
    target["actions"] = [
        {"delete": item["path"], "what": item["what"],
         "bytes": item["size_bytes"],
         **({"unfinished_write": True} if item.get("unfinished_write") else {})}
        for item in files
    ]
    if not files:
        target["status"] = "absent"
        return target
    writing = _write_in_progress(target["actions"])
    if writing is not None:
        status, why = writing
        target.update(status=status, error=why, actions=[])
    return target


def _write_in_progress(
    actions: list[dict[str, Any]],
) -> tuple[str, str] | None:
    """Say which unfinished write may belong to a writer still at it, or None.

    A state write is a temporary file renamed into place, so one that is
    still there is either abandoned or in the middle of being written.
    Only its age tells them apart, and a young one is left for its
    writer: deleting it from under a live process would make that
    process's rename fail. One whose age could not be read has not been
    shown to be abandoned, and is left too. ``(status, why)`` when one
    is, for the target to take.
    """
    now = time.time()
    for action in actions:
        if not action.get("unfinished_write"):
            continue
        try:
            info = _lstat(Path(action["delete"]))
        except OSError as exc:
            return "refused", (
                f"{action['delete']} could not be looked at ({_reason(exc)}), "
                "so whether a Worsaga process is still writing it is not "
                "known. Nothing was touched"
            )
        if info is not None and now - info.st_mtime < _WRITE_IN_PROGRESS_SECONDS:
            return "busy", (
                f"{action['delete']} is being written by another Worsaga "
                "process right now. Nothing was touched; run the purge again "
                "in a minute"
            )
    return None


def _kept_however_empty(directory: Path) -> bool:
    """Whether *directory* is one a purge never removes, empty or not.

    The root of a drive or filesystem, a mount point, a home directory or
    anything holding one, and the directory the command is running in or
    anything holding it, each compared by what the filesystem says it is
    (:func:`_encloses`). ``WORSAGA_STATE_DIR`` can name any of them, and
    Linux and macOS let an empty working directory be removed from under
    the shell that is in it.
    """
    resolved = _resolved(directory)
    if resolved.parent == resolved or os.path.ismount(resolved):
        return True
    for place in (Path.home, Path.cwd):
        try:
            here = place()
        except (RuntimeError, OSError):
            continue
        if _encloses(resolved, here):
            return True
    return False


def _state_dir_action(
    target: dict[str, Any], targets: list[dict[str, Any]],
) -> None:
    """List the state directory itself, if this purge leaves it empty.

    Only then, and only as a listed action: a directory is removed when
    the preview said it would be. Everything in it has to be on the way
    out already — a state record, or a store or a downloads directory
    this same purge removes whole — and nothing else may be there. Nor
    may it be a directory no purge removes however empty it is
    (:func:`_kept_however_empty`); its records go all the same.
    """
    if target["status"] != "planned":
        return
    directory = Path(target["path"])
    if _kept_however_empty(directory):
        return
    try:
        names = os.listdir(directory)
    except OSError:
        return
    going = set()
    for each in targets:
        if each["status"] != "planned":
            continue
        for action in each.get("actions") or []:
            for key in ("delete", "delete_tree", "remove_dir"):
                if key in action:
                    going.add(os.path.normcase(str(Path(action[key]))))
    if all(os.path.normcase(str(directory / name)) in going for name in names):
        target["actions"].append({
            "remove_dir": str(directory),
            "what": "the state directory itself, which this leaves empty",
        })


# ── The token ─────────────────────────────────────────────────────


def _holds_token(path: Path) -> bool:
    """Whether the file at *path* may still hand Worsaga a token.

    A file that cannot be parsed, or looked at, counts: it is not known
    to be clean. So does one that points to a token in the credential
    store, which a run reading it would use.
    """
    try:
        if _size(path) is None:
            return False
    except OSError:
        return True
    stored = _read_stored(path)
    return (
        stored is None
        or bool(stored.get("token"))
        or config.points_to_store(stored)
    )


def _store_label(backend: str) -> str:
    """Name the credential store in a sentence."""
    return f"the operating system's credential store ({backend})"


def _store_entry_of(stored: dict[str, Any] | None) -> tuple[str, str] | None:
    """The store entry a config file's token would be under, if it names one.

    ``(service, user name)``: the entry the file records ``setup`` wrote,
    else the one its site and user id name.
    """
    if stored is None:
        return None
    try:
        return config.token_entry(stored)
    except ValueError:
        return None


def _store_look(
    stored: dict[str, Any] | None, *, already: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ask the credential store, once, for the entry a config file leads to.

    The entry it records, or the one its site and user id name, whether
    or not the file says the token is there: a logout removes one from
    wherever Worsaga put it. ``found`` is the token, ``failure`` why it
    could not be read, ``status`` the store's (None when there is no
    entry to ask for). A token read is registered with the output
    redactor before anything can print it.

    *already* is what the store said for another file: when that file
    leads to the same entry, its answer is this one's too, and the store
    is not asked twice about one entry.
    """
    look: dict[str, Any] = {
        "stored": stored,
        "entry": _store_entry_of(stored),
        "pointed": config.points_to_store(stored),
        "status": None,
        "found": None,
        "failure": None,
    }
    if look["entry"] is None:
        return look
    if (
        already is not None and already["entry"] is not None
        and credstore.same_entry(already["entry"], look["entry"])
    ):
        look.update(
            status=already["status"], found=already["found"],
            failure=already["failure"],
        )
        return look
    look["status"] = credstore.status()
    if not look["status"].ready:
        return look
    try:
        look["found"] = credstore.read_token(*look["entry"])
    except credstore.CredentialStoreError as exc:
        look["failure"] = str(exc)
    remember_secret(look["found"])
    return look


def _store_preview(
    look: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Say what a logout would do in the credential store, changing nothing.

    From what the store said (:func:`_store_look`). ``(action, problem,
    token)``: the action when there is something to remove there, the
    reason when the configuration keeps its token there and the store
    cannot be reached, and the token the action would remove. A file
    that does not point to the store is checked for an entry all the
    same, because a logout removes one from wherever Worsaga put it.

    The token is returned for the look for a copy left in the file
    (:func:`_copy_left_behind`), which compares with this value rather
    than asking the store again: a second read that failed was taken for
    "nothing to compare with", and the store's token went while the copy
    stayed. It is for that look only, and goes into nothing the decision
    returns.
    """
    entry = look["entry"]
    pointed = look["pointed"]
    if entry is None:
        if pointed:
            return None, (
                "the config file keeps its token in the operating system's "
                "credential store but names no entry, site or user id to "
                "find it by"
            ), None
        return None, None, None
    service, user = entry
    status = look["status"]
    if not status.ready:
        if pointed:
            return None, (
                "the token is in the operating system's credential store as "
                f"'{service}' for '{user}', which cannot be reached here: "
                f"{status.reason}"
            ), None
        return None, None, None
    found, failure = look["found"], look["failure"]
    if not pointed and found is None:
        return None, None, None
    if found is None:
        # Said, not taken for "already clear": a store that answers for
        # another backend, or an entry removed by hand, looks the same,
        # and the note in the file is what finds the token again.
        return None, (
            f"the config file says the token is in {_store_label(status.backend)} "
            f"as '{service}' for '{user}', but "
            + (f"that entry could not be read ({failure})" if failure
               else "there is no such entry there")
            + ". Nothing is removed from the store, and the config file "
            "keeps saying where the token was. If it was removed already, "
            "run 'worsaga setup' again, or delete the config file"
        ), None
    return {
        "remove_token": f"{_store_label(status.backend)} as '{service}' for '{user}'",
        "what": "the stored token, kept in the operating system's credential store",
    }, None, found


def _feedback_key_actions(
    stored: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Say what a logout would remove of the feedback key, changing nothing.

    The key the sync cache's feedback digests are made with is kept with
    the configuration (:func:`worsaga.config.load_feedback_key`), so it
    goes with the stored token: the key file and any unfinished write of
    it, and the credential-store entry beside the token's when the
    config keeps the token there. With the key gone, the digests left in
    a cache that is kept confirm nothing to anyone; the cost is one round
    of "updated" reports for grades with feedback if this machine is set
    up again and keeps that cache. Read here, so it is registered with
    the output redactor before anything can print it.

    ``(actions, problems)``: *problems* are what could not be looked at,
    each as an entry of a logout's ``remaining``. A key that could not be
    looked for is not a key known to be gone, and the logout says so;
    one in the credential store keeps the config file's note of where it
    is (see :func:`_carry_out_logout`).
    """
    actions: list[dict[str, Any]] = []
    problems: list[dict[str, Any]] = []
    path = config.feedback_key_path()
    try:
        for candidate in (path, *_temp_leftovers(path)):
            size = _size(candidate)
            if size is not None:
                actions.append({
                    "delete": str(candidate),
                    "what": (
                        "the key the sync cache's feedback digests are made with"
                        if candidate == path else
                        "unfinished write of the feedback key"
                    ),
                    "bytes": size,
                })
    except OSError as exc:
        problems.append({"source": "feedback_key", "detail": (
            f"the feedback key at {path}, or an unfinished write of it, could "
            f"not be looked at ({_reason(exc)}), so whether it is still there "
            "is not known"
        )})
    entry = config.feedback_key_entry(stored)
    if entry is None:
        return actions, problems
    status = credstore.status()
    if not status.ready:
        # Already said: the token's entry beside it cannot be reached
        # either (:func:`_store_preview`).
        return actions, problems
    try:
        found = credstore.read_token(*entry, what=config.FEEDBACK_KEY_WHAT)
    except credstore.CredentialStoreError as exc:
        found = None
        problems.append({"source": "credential_store", "detail": (
            f"the feedback key's entry in {_store_label(status.backend)}, "
            f"'{entry[0]}' for '{entry[1]}', could not be read ({exc}), so it "
            "is not removed, and the config file keeps saying where it is"
        )})
    remember_secret(found)
    if found is not None:
        actions.append({
            "remove_key": f"{_store_label(status.backend)} as '{entry[0]}' for '{entry[1]}'",
            "what": (
                "the key the sync cache's feedback digests are made with, "
                "kept beside the token"
            ),
            "service": entry[0],
            "username": entry[1],
            "backend": status.backend,
        })
    return actions, problems


def _token_sources(
    creds_path: str | Path | None = None,
    *, theirs_look: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return every place a token comes from that is not Worsaga's to edit.

    In the order :meth:`worsaga.config.MoodleConfig.load` would take one:
    the environment first, then a credentials file Worsaga reads and did
    not write. While either supplies a token, that is the token in use,
    and whatever Worsaga's own config file holds is not.

    A credentials file that points to the credential store and holds a
    token of its own as well is described with both: a run uses the
    store's whenever the store has one, so deleting the copy alone
    leaves the token in use where it is. *theirs_look* is what the store
    said about that file's entry (:func:`_store_look`), when it was
    asked: an entry it has nothing in is said to be empty, not called a
    token to remove, and leaves the file's own copy as the one in use.
    """
    remaining: list[dict[str, Any]] = []
    if os.environ.get("WORSAGA_TOKEN", ""):
        remaining.append({
            "source": "environment",
            "name": "WORSAGA_TOKEN",
            "detail": (
                "the token comes from the WORSAGA_TOKEN environment "
                "variable, which Worsaga cannot unset. Remove it wherever "
                "it is set: your shell profile, or the configuration of "
                "the program that starts Worsaga"
            ),
        })
    external = _external_credentials_file(creds_path)
    if external is not None and _holds_token(external):
        theirs = _read_stored(external)
        entry = _store_entry_of(theirs)
        where = (
            "'{}' for '{}'".format(*entry)
            if entry is not None else "an entry it does not name"
        )
        pointed = config.points_to_store(theirs)
        copy = bool((theirs or {}).get("token"))
        empty = pointed and _holds_nothing(theirs_look)
        theirs_text = (
            f"{external}, a credentials file Worsaga reads but did not "
            "create and will not edit,"
        )
        if pointed and empty and not copy:
            detail = (
                f"{theirs_text} points to a token in the operating system's "
                f"credential store ({where}), but the store has no token in "
                "that entry, so there is none there to remove. Delete the "
                "file yourself if it is no longer wanted"
            )
        elif pointed and not empty and copy:
            detail = (
                f"{theirs_text} points to a token in the operating system's "
                f"credential store ({where}), which a run reading this file "
                "uses before the file's own copy, and holds a token of its "
                "own in its \"token\" entry as well. Remove both yourself: "
                "that entry with your system's credential manager, and the "
                "\"token\" entry from the file, or the file"
            )
        elif pointed and not copy:
            # Deleting the file alone would leave the token in the store,
            # where Worsaga's own config file can lead the next run
            # straight back to it.
            detail = (
                f"{theirs_text} points to a token in the operating system's "
                f"credential store ({where}). Remove that entry yourself "
                "with your system's credential manager; deleting the file "
                "alone leaves the token in the store. Delete the file too "
                "if it is no longer wanted"
            )
        else:
            detail = (
                f"the token is in {external}, a credentials file Worsaga "
                "reads but did not create and will not edit. Delete the "
                "\"token\" entry from it, or the file, yourself"
            )
        remaining.append({
            "source": "credentials_file",
            "path": str(external),
            "detail": detail,
        })
    return remaining


def _shadowed_note(
    owned: Path, *, in_file: bool = True, in_store: str | None = None,
) -> str:
    """Say that a token kept for Worsaga's own config is one nothing reads.

    In the file itself (*in_file*), or in the store entry *in_store*
    names, which a logout removes with it although the file no longer
    says the token is there.
    """
    if in_file and in_store:
        return (
            f"a token is also stored in {owned}, and another for its site "
            f"and user id in {in_store}. Neither is the one in use, so both "
            "were left alone; 'worsaga logout' removes them once that file "
            "is the one being read"
        )
    if in_store:
        return (
            f"a token for the site and user id in {owned} is also stored in "
            f"{in_store}. It is not the one in use, so it was left alone; "
            "'worsaga logout' removes it once that file is the one being read"
        )
    return (
        f"a token is also stored in {owned}. It is not the one in use, so "
        "it was left alone; 'worsaga logout' removes it once that file is "
        "the one being read"
    )


def _config_problem(owned: Path) -> str | None:
    """Why the token cannot be taken out of Worsaga's own config, or None.

    The token is removed by rewriting the file without it. That needs a
    regular file holding a JSON object: a link would be rewritten in
    place of what it points at, and a file that does not parse cannot be
    rewritten without the token, because there is no saying where in it
    the token is. Neither is deleted instead — the address and user id
    beside the token would go with it, and a link's removal leaves the
    file it points at, token and all.
    """
    try:
        info = _lstat(owned)
    except OSError as exc:
        return f"{owned} could not be looked at ({_reason(exc)})"
    if info is None:
        return None
    if stat.S_ISLNK(info.st_mode):
        return (
            f"{owned} is a symbolic link. Worsaga rewrites only the regular "
            "file it wrote, and neither follows a link nor removes one in "
            "its place. Remove the token from the file it points at yourself"
        )
    if not stat.S_ISREG(info.st_mode):
        return f"{owned} is not a regular file, so there is no token in it to remove"
    try:
        loaded = config._load_config_file(owned)
    except ValueError:
        loaded = None
    except OSError as exc:
        return f"{owned} could not be read ({_reason(exc)})"
    if not isinstance(loaded, dict):
        return (
            f"{owned} could not be read as a JSON object, so the token cannot "
            "be taken out of it on its own, and Worsaga will not delete the "
            "whole file for it. It may still hold the token: fix the file, "
            "or delete it yourself"
        )
    return None


def _site_text(stored: dict[str, Any]) -> str:
    site = stored.get("url")
    return site if isinstance(site, str) else ""


def _keeps_a_token(stored: dict[str, Any]) -> bool:
    """Whether a credentials file holds a token, or points to one in the store."""
    return bool(stored.get("token")) or config.points_to_store(stored)


def _stored_for(stored: dict[str, Any], url: str | None) -> str:
    """The site a stored token was stored for, or ``""`` when that is not known.

    The address setup wrote beside it. A token in the credential store is
    in an entry named after the site it was stored for, so a file that
    records that entry, and now gives another address, has had its
    address changed since: the site the entry was made for is then known
    only if it is one named for this run, and is left unnamed otherwise
    rather than guessed.
    """
    beside = _site_text(stored)
    from_env = os.environ.get("WORSAGA_URL", "")
    if not config.points_to_store(stored):
        return beside or url or from_env
    try:
        recorded = config.recorded_entry(stored)
    except ValueError:
        return ""
    if recorded is None:
        return beside
    return _entry_site(recorded, stored, url)


def _entry_site(
    entry: tuple[str, str], stored: dict[str, Any], url: str | None,
) -> str:
    """The site a credential-store entry was made for, or ``""``.

    An entry's name is made from its site, so of the sites known here -
    the address beside it in *stored*, then one named for this run - the
    one that makes the same name is the site it was made for. None
    other is guessed.
    """
    for site in (_site_text(stored), url or "", os.environ.get("WORSAGA_URL", "")):
        try:
            service, _ = credstore.entry_name(config.canonical_moodle_url(site), 0)
        except ValueError:
            continue
        if service.casefold() == entry[0].casefold():
            return site
    return ""


def _in_use_from_the_store(
    external: Path | None, entry: tuple[str, str] | None,
) -> bool:
    """Whether the file in use, not Worsaga's, keeps its token in *entry*."""
    if external is None or entry is None:
        return False
    theirs = _read_stored(external)
    if not config.points_to_store(theirs):
        return False
    in_use = _store_entry_of(theirs)
    return in_use is not None and credstore.same_entry(in_use, entry)


def _holds_nothing(look: dict[str, Any] | None) -> bool:
    """Whether the store, asked about *look*'s entry, said there is no token.

    It answered, and the entry was empty: not a store that could not be
    reached or would not say, which may still hold one.
    """
    return (
        look is not None and look["entry"] is not None
        and look["status"] is not None and look["status"].ready
        and look["failure"] is None and look["found"] is None
    )


def _revocation_site(
    *, url: str | None, external: Path | None, owned: Path | None,
    shadowed: Path, found: tuple[str, str] | None = None,
    in_use_empty: bool = False, shadowed_empty: bool = False,
) -> str:
    """The site on whose Security keys page the token at issue can be revoked.

    ``""`` when there is none to name. A logout revokes nothing itself:
    it removes what it stores and names that page, where the user can.
    The token in the file in use when it holds one: that is the one a
    logout removes, or refuses to. Else a token from the environment,
    used with the site named for the run, or the one the file in use
    gives. Else a token Worsaga's own file still holds behind another
    file in use. Each stored token is revoked on the site it was stored
    for (:func:`_stored_for`), and never on the site of a file that does
    not hold it. *owned* is Worsaga's own file when it is the one in use;
    *shadowed* is that file whichever is.

    *found* is the credential-store entry Worsaga's own file leads to,
    when the store handed over a token from it although the file does
    not say the token is there. That token is held for the file as much
    as one it names, and is revoked on the site its entry was made for
    (:func:`_entry_site`), or on none that can be named.

    *in_use_empty* says that the file in use, Worsaga's own or another,
    keeps its token in the store, and the store, asked, has none in its
    entry (:func:`_holds_nothing`): that file holds no token, whatever it
    says, unless it holds one itself, and the token at issue is another
    one - the environment's, or one Worsaga's own file holds behind
    another file in use. With neither, the site the empty entry was made
    for is still the one to name. A store that could not say is no such
    answer. *shadowed_empty* says the same of Worsaga's own file where
    another is in use.
    """
    named = url or os.environ.get("WORSAGA_URL", "")
    in_use = owned if owned is not None else external
    stored = (_read_stored(in_use) if in_use is not None else None) or {}
    holds_nothing = in_use_empty and not stored.get("token") and (
        owned is None or bool(os.environ.get("WORSAGA_TOKEN", ""))
    )
    if _keeps_a_token(stored) and not holds_nothing:
        return _stored_for(stored, url)
    if owned is not None and found is not None:
        return _entry_site(found, stored, url)
    if owned is not None or os.environ.get("WORSAGA_TOKEN", ""):
        return named or _site_text(stored)
    behind = _read_stored(shadowed) or {}
    if _keeps_a_token(behind) and (behind.get("token") or not shadowed_empty):
        return _stored_for(behind, url)
    if found is not None:
        return _entry_site(found, behind, url)
    if holds_nothing:
        return _stored_for(stored, url)
    return named or _site_text(stored)


def _copy_left_behind(
    stored: dict[str, Any], store_token: str | None,
) -> str | None:
    """Why taking the token out would leave a copy of it in the file, or None.

    A logout rewrites the file without its token and the note pointing to
    the store, and keeps every other field: a copy of the token in one of
    them (the site address, a field added by hand) would be reported
    removed and printed by the next command. The tokens are the file's
    own and, when the store holds one for this configuration, the
    store's, as :func:`_store_preview` read it. Names the field, not the
    file.
    """
    tokens: list[object] = [stored.get("token"), store_token]
    named = config.fields_holding_token(stored, tokens)
    if not named:
        return None
    return (
        f"the config file also holds the token in {config.described_fields(named)}, "
        "and taking the token out would leave that copy where it is, so "
        "nothing was removed. Take the token out of there yourself, then run "
        "'worsaga logout' again."
    )


def _logout_decision(
    *, url: str | None = None, creds_path: str | Path | None = None,
    reach: _Reach | None = None,
) -> dict[str, Any]:
    """Work out what a logout would do, changing nothing.

    The one decision behind both ``worsaga logout`` and ``worsaga purge
    --config``, so the two cannot disagree about what is removed, what is
    refused, or where the token is revoked. ``refusal`` is set when there
    is nothing this request can do and a token is still stored or in use
    somewhere; ``remove_token`` and ``leftovers`` are what it would do
    otherwise.

    *reach* is what the command found when it registered the tokens in
    reach (:func:`_remember_stored_tokens`), looked for here when it is
    not given. The site and the page to revoke the token on are left
    empty when the address holds a token, or a token that could not be
    read may be in it (:func:`_withheld`): the advice then describes the
    page instead, as it does for a site that cannot be named.
    """
    if reach is None:
        reach = _remember_stored_tokens(creds_path, look_in_store=True)
    owned = _owned_config_path()
    decision: dict[str, Any] = {
        "config_path": str(owned),
        "remaining": [],
        "remove_token": False,
        "store_action": None,
        "leftovers": [],
        "key_actions": [],
        "key_entry_unknown": False,
        "refusal": None,
        "note": None,
        "token_stored": False,
        "site": "",
        "revoke_url": "",
    }
    try:
        external, owned_in_use = _active_credentials(creds_path)
        # What the store said for the file in use, when it was asked about
        # that file as it still is: kept from the look the tokens were
        # gathered by, not asked again.
        theirs_look = reach.external_look
        if theirs_look is not None and (
            external is None or theirs_look["stored"] != _read_stored(external)
        ):
            theirs_look = None
        remaining = _token_sources(creds_path, theirs_look=theirs_look)
    except OSError as exc:
        # Which file a run would read is the first thing a logout has to
        # know, and it is not known: nothing can be said to be clear.
        named = _named_credentials(creds_path) or owned
        decision.update(token_stored=True, refusal=(
            f"the credentials file {named} could not be looked at "
            f"({_reason(exc)}), so which token a run would use, and where "
            "it is kept, is not known. Nothing was removed."
        ))
        return decision
    decision["remaining"] = remaining
    decision["token_stored"] = bool(remaining)
    # The store is asked before the address is settled, whichever way the
    # decision goes from here. An entry left for a site and account the
    # file no longer says are in the store is found only by this look,
    # and the token in it is in reach as much as any other: an address
    # can hold it in a spelling the redactor does not strike.
    stored = _read_stored(owned) or {}
    look = reach.owned_look
    if look is None or look["stored"] != stored:
        # Not asked while the tokens were gathered, or about a file that
        # has changed since: this is the one question the store is asked.
        look = _store_look(stored)
    store_action, store_problem, store_token = _store_preview(look)
    reach.add(store_token)
    site = _revocation_site(
        url=url, external=external, owned=owned if owned_in_use else None,
        shadowed=owned, found=look["entry"] if store_token is not None else None,
        in_use_empty=_holds_nothing(look if owned_in_use else theirs_look),
        shadowed_empty=not owned_in_use and _holds_nothing(look),
    )
    if _withheld(site, reach):
        site = ""
    decision["revoke_url"] = token_page_url(site) if site else ""
    decision["site"] = (
        decision["revoke_url"][: -len(MOODLE_TOKEN_PAGE)] if decision["revoke_url"] else ""
    )

    try:
        clashes = _colliding_targets(creds_path)
    except (OSError, ValueError):
        clashes = {}
    # Both files a logout deletes or rewrites: either one being another
    # location's file as well would reach that location.
    clash = clashes.get("config") or clashes.get("feedback_key")
    if clash is not None:
        decision["refusal"] = clash
        decision["token_stored"] = True
        return decision

    if not owned_in_use:
        # The file being read is not Worsaga's. Worsaga's own is not what
        # a run reads here, and is left exactly as it is — so a token in
        # it is still on this machine, and that is said. So is one the
        # store still holds for it when the file no longer says so: the
        # look above found it, and nothing here removes it either -
        # unless the file in use keeps its token in that same entry,
        # which is then the token in use, said where that file is. So
        # is a pointer Worsaga's own file has to that entry: one token,
        # not a second. A copy written in the file itself is still one,
        # and a pointer to an entry the store says is empty is none.
        shares_the_entry = _in_use_from_the_store(external, look["entry"])
        in_file = _holds_token(owned) and not (
            config.points_to_store(stored) and not stored.get("token")
            and (shares_the_entry or _holds_nothing(look))
        )
        in_store = (
            store_action["remove_token"]
            if store_action is not None and not config.points_to_store(stored)
            and not shares_the_entry
            else None
        )
        shadowed = in_file or in_store is not None
        decision["token_stored"] = decision["token_stored"] or shadowed
        if shadowed:
            note = _shadowed_note(owned, in_file=in_file, in_store=in_store)
        if remaining:
            text = "; ".join(item["detail"] for item in remaining)
            if shadowed:
                text += f". Besides that, {note}"
            decision["refusal"] = text + "."
        elif shadowed:
            in_use_text = (
                f"the credentials file in use, {external}, holds no token"
                if external is not None
                else f"the credentials file named, {creds_path}, is not there"
            )
            decision["refusal"] = f"{in_use_text}, but {note}."
        else:
            decision["note"] = "the credentials file in use holds no token"
        return decision

    problem = _config_problem(owned)
    if problem is not None:
        decision["refusal"] = problem + "."
        decision["token_stored"] = True
        return decision
    holds = bool(stored.get("token"))
    left_behind = _copy_left_behind(stored, store_token)
    if left_behind is not None:
        decision.update(refusal=left_behind, token_stored=True)
        return decision
    decision["remove_token"] = holds
    decision["store_action"] = store_action
    decision["token_stored"] = (
        decision["token_stored"] or holds or store_action is not None
        or config.points_to_store(stored)
    )
    try:
        decision["leftovers"] = [str(path) for path in _temp_leftovers(owned)]
    except OSError as exc:
        decision["refusal"] = (
            f"the folder holding {owned} could not be listed "
            f"({_reason(exc)}), so an unfinished write of it, which may "
            "hold the token, could not be looked for."
        )
        return decision
    if decision["leftovers"]:
        decision["token_stored"] = True
    decision["key_actions"], key_problems = _feedback_key_actions(stored)
    decision["key_entry_unknown"] = any(
        problem["source"] == "credential_store" for problem in key_problems
    )
    if store_problem:
        # Said the way a token the environment supplies is said: in use,
        # and beyond what this run can remove.
        remaining = [*remaining, {
            "source": "credential_store", "detail": store_problem,
        }]
    if store_problem or key_problems:
        remaining = [*remaining, *key_problems]
        decision["remaining"] = remaining
    if remaining and not (
        holds or decision["leftovers"] or store_action or decision["key_actions"]
    ):
        decision["refusal"] = "; ".join(item["detail"] for item in remaining) + "."
    return decision


def _token_actions(decision: dict[str, Any]) -> list[dict[str, Any]]:
    """What a logout *decision* would remove, as the actions of a preview."""
    actions: list[dict[str, Any]] = []
    if decision["store_action"] is not None:
        actions.append(dict(decision["store_action"]))
    if decision["remove_token"]:
        actions.append({
            "remove_token": decision["config_path"],
            "what": "the stored token; the site address stays",
        })
    actions.extend(
        {"delete": path, "what": "unfinished write of the config file",
         "bytes": _size_or_zero(Path(path))}
        for path in decision["leftovers"]
    )
    actions.extend(
        {key: value for key, value in action.items()
         if key not in ("service", "username", "backend")}
        for action in decision.get("key_actions") or []
    )
    return actions


#: Every verb a token target's actions are made of, as :func:`_action_key`
#: tells them apart.
_TOKEN_VERBS = ("remove_token", "remove_key", "delete", "delete_tree", "remove_dir")


def _action_key(action: dict[str, Any]) -> tuple[str, str]:
    """What makes two actions the same one: the verb and what it acts on.

    An action with no verb known here is never the same as another, so
    one the preview did not list cannot be taken for one it did.
    """
    for verb in _TOKEN_VERBS:
        if verb in action:
            return verb, os.path.normcase(str(action[verb]))
    return "unknown", repr(sorted(action.items()))


def _action_text(action: dict[str, Any]) -> str:
    """Name what one of a logout's actions removes, for a sentence."""
    if "remove_key" in action:
        return f"the feedback key from {action['remove_key']}"
    if "remove_token" in action:
        return f"the stored token from {action['remove_token']}"
    for verb in _TOKEN_VERBS:
        if verb in action:
            return str(action[verb])
    return action.get("what") or "something it did not list"


def _config_target(
    creds_path: str | Path | None = None, url: str | None = None,
    reach: _Reach | None = None,
) -> dict[str, Any]:
    owned = _owned_config_path()
    try:
        size = _size(owned)
    except OSError:
        size = 0
    target: dict[str, Any] = {
        "name": "config",
        "flag": "--config",
        "kind": "token",
        "label": "Stored token",
        "path": str(owned),
        "exists": size is not None,
        "size_bytes": size or 0,
        "actions": [],
        "status": "planned",
        "note": "the same operation as 'worsaga logout'; never part of --all",
    }
    decision = _logout_decision(url=url, creds_path=creds_path, reach=reach)
    # Kept with the target, so that a run that does nothing — the preview
    # refused, or found nothing — still says where the token is revoked.
    target.update(
        token_stored=decision["token_stored"], site=decision["site"],
        revoke_url=decision["revoke_url"],
    )
    if decision["remaining"]:
        target["remaining"] = decision["remaining"]
    if decision["refusal"]:
        return _refused(target, decision["refusal"])
    target["actions"] = _token_actions(decision)
    if not target["actions"]:
        if decision["note"]:
            target["status"] = "nothing"
            target["note"] = decision["note"]
        else:
            target["status"] = "absent"
    return target


def _size_or_zero(path: Path) -> int:
    try:
        return _size(path) or 0
    except OSError:
        return 0


# ── Previewing ────────────────────────────────────────────────────


def autosync_summary() -> dict[str, Any]:
    """Say whether a scheduled sync is installed, without changing it.

    A scheduled sync re-creates the cache on its next run, so a purge
    reports one. It never removes one: that is ``worsaga auto-sync
    remove``, which knows how to ask the scheduler.
    """
    record = autosync.autosync_record_path()
    try:
        status = autosync.autosync_status()
    except Exception as exc:  # the scheduler query must never fail a purge
        status = {"state": "unknown", "error": str(exc)}
    state = str(status.get("state") or "unknown")
    try:
        record_exists = _size(record) is not None
    except OSError:
        record_exists = True
    return {
        "state": state,
        "installed": state == "installed",
        "record_path": str(record),
        "record_exists": record_exists,
        "remove_with": "worsaga auto-sync remove",
    }


def _autosync_warning(summary: dict[str, Any]) -> str | None:
    if summary["installed"]:
        return (
            "a scheduled auto-sync is installed and will re-create the sync "
            "cache and the state records on its next run. Remove it with "
            "'worsaga auto-sync remove' if the data is to stay gone"
        )
    if summary["state"] == "unknown" and summary["record_exists"]:
        return (
            "an auto-sync record exists but the scheduler could not be "
            "asked whether the job is still registered. If it is, it will "
            "re-create the sync cache on its next run: check with 'worsaga "
            "auto-sync status' and remove it with 'worsaga auto-sync remove'"
        )
    return None


_DEMO_SKIP = (
    "left alone in demo mode: demo mode has only its own cache and index, "
    "and this is the real one. Run the purge without --demo to remove it"
)

#: The end of every refusal of a demo store holding more than demo data.
_NOT_DEMOS = (
    "--all-accounts and --quarantined do not change that. Nothing in it "
    "was touched: it may be a real store, left where demo's file goes by "
    "an override that has since moved the real one. Run the purge "
    "without --demo to see it for what it is."
)

#: The selections demo mode never reaches, as a skipped target describes
#: each: ``(flag name, kind, label)``.
_DEMO_SKIPPED = {
    "downloads": ("tree", "Downloads"),
    "state": ("files", "State records"),
    CONFIG_SELECTION: ("token", "Stored token"),
}


def _skipped_in_demo(name: str) -> dict[str, Any]:
    """A target demo mode leaves alone, built without looking at it.

    Demo mode does not read the real credentials, walk the real
    downloads or list the real state records even to say it is skipping
    them, so nothing about them reaches its output.
    """
    kind, label = _DEMO_SKIPPED[name]
    return {
        "name": name, "flag": f"--{name}", "kind": kind, "label": label,
        "path": "", "exists": False, "size_bytes": 0, "actions": [],
        "status": "skipped", "note": _DEMO_SKIP,
    }


def _store_target_for(
    kind: str, *, demo_file: bool, options: dict[str, Any],
) -> dict[str, Any]:
    """:func:`_store_target` for the configured path, or why there is none.

    A store whose name is a link, whether an override gave it or it is
    the default, is refused as a link here, by that name, before it is
    described as the file the link leads to (:func:`_given_link`).
    """
    spec = _STORES[kind]
    try:
        path = spec["demo_path"]() if demo_file else spec["path"]()
    except (OSError, ValueError) as exc:
        return _refused(_new_store_target(kind, None, demo_file=demo_file), (
            f"where it is could not be worked out ({exc}). Nothing was "
            "touched."
        ))
    named = None if demo_file else _given_link(kind)
    if named is not None:
        link, what = named
        target = _new_store_target(kind, link, demo_file=demo_file)
        target["exists"] = True
        return _refused(target, (
            f"{link} is {what} (to {path}), and Worsaga neither follows a "
            "link to a store nor removes one in its place. Nothing was "
            f"touched. Point {spec['variable']} at the file itself."
        ))
    return _store_target(kind, path, demo_file=demo_file, options=options)


def _one_account(
    account: dict[str, Any] | None, covered: Iterable[str],
) -> tuple[dict[str, Any] | None, str | None]:
    """Settle the current account once, across every store *covered*.

    ``(account, conflict)``. Only a configured site with no user id needs
    this: each store then answers with the one account it holds for the
    site, and two stores could each name a different one in one purge.
    So the accounts every store holds for the site are taken together.
    One account is the current one, for every store, and is named in
    *account* as worked out (``inferred``). More than one is *conflict*,
    and every store holding the site's rows is refused unless all
    accounts are asked for.
    """
    if account is None or account.get("user_id") is not None:
        return account, None
    site = account["site"]
    held: dict[int, list[str]] = {}
    for kind in ("cache", "index"):
        if kind not in covered:
            continue
        spec = _STORES[kind]
        for path_of, label in (
            (spec["path"], spec["label"].lower()),
            (spec["demo_path"], f"demo {spec['label'].lower()}"),
        ):
            try:
                path = path_of()
                survey = _survey(path, kind) if _lstat(path) else None
            except (OSError, ValueError):
                continue
            if survey is None or survey["state"] != "readable":
                continue
            for group in _groups(survey["counts"]):
                if group["kind"] == "account" and group["site"] == site:
                    held.setdefault(int(group["user_id"]), []).append(label)
    if len(held) == 1:
        (user_id,) = held
        return {**account, "user_id": user_id, "inferred": True}, None
    if len(held) > 1:
        where = "; ".join(
            f"user id {user_id} in the {' and the '.join(labels)}"
            for user_id, labels in sorted(held.items())
        )
        return account, (
            f"the stores this purge covers hold more than one account for "
            f"{site} ({where}) and no user id is configured, so there is no "
            "telling which is the current one"
        )
    return account, None


def preview_purge(
    selection: Iterable[str] = (),
    *,
    account: dict[str, Any] | None = None,
    account_error: str | None = None,
    quarantined: bool = False,
    all_accounts: bool = False,
    demo: bool = False,
    creds_path: str | Path | None = None,
    url: str | None = None,
) -> dict[str, Any]:
    """Describe what a purge of *selection* would remove. Changes nothing.

    *selection* is any of :data:`SELECTIONS`, read once. Empty means "show
    me everything": the preview then covers every selection, so the
    listing says what each flag would do, and ``selected`` is ``False``
    to mark that nothing was actually chosen.

    *account* is the current account (:func:`configured_account`);
    *account_error* says why it could not be worked out, and then a store
    holding any real account's rows is refused unless ``all_accounts``.
    An account with no user id is settled here, once, for every store
    (:func:`_one_account`), and the preview carries the result.

    *creds_path* and *url* are the credentials file and the site named
    for this command. The preview keeps both, with every other decision
    it made, and :func:`run_purge` takes them from it and from nowhere
    else.

    The result follows the pattern of the ``auto-sync`` previews: a
    ``dry_run`` flag and an ``actions`` list of exactly what would be (or,
    from :func:`run_purge`, was) done. Each action is a dict with one
    verb key — ``delete`` (a file), ``delete_tree`` (a directory's
    contents), ``delete_rows`` (one account's rows in a store that keeps
    others), ``vacuum``, ``remove_token``, ``remove_key`` (the feedback
    key's credential-store entry), ``remove_dir`` — and a
    ``target`` naming the entry of ``targets`` it belongs to. ``targets``
    carries the detail a person wants first: each location, its size,
    what it holds per account, what stays and which flag would remove
    that.

    In demo mode only demo's own cache and index are in reach; the real
    downloads, state and token are reported as left alone, without being
    looked at.
    """
    requested = list(selection)
    unknown = sorted(set(requested) - set(SELECTIONS))
    if unknown:
        raise ValueError(
            f"unknown purge selection: {', '.join(unknown)}. Valid: "
            f"{', '.join(SELECTIONS)}"
        )
    chosen = tuple(name for name in SELECTIONS if name in requested)
    covered = chosen or SELECTIONS
    conflict = None
    reach = None
    if demo:
        # Demo mode reads no credentials, so it has none to carry.
        creds_path = url = None
    else:
        reach = _remember_stored_tokens(creds_path, look_in_store=True)
        if not account_error:
            account, conflict = _one_account(account, covered)
    options = {
        "account": account,
        "account_error": account_error,
        "account_conflict": conflict,
        "quarantined": bool(quarantined),
        "all_accounts": bool(all_accounts),
        "demo": bool(demo),
    }
    try:
        clashes = _colliding_targets(None if demo else creds_path)
    except (OSError, ValueError):
        # A location that cannot be worked out says so on its own target.
        clashes = {}
    targets: list[dict[str, Any]] = []
    for kind in ("cache", "index"):
        if kind not in covered:
            continue
        for demo_file in ((True,) if demo else (False, True)):
            targets.append(_with_clash(
                _store_target_for(kind, demo_file=demo_file, options=options),
                clashes,
            ))
    if demo:
        targets.extend(
            _skipped_in_demo(name) for name in _DEMO_SKIPPED if name in covered
        )
    else:
        if "downloads" in covered:
            targets.append(_downloads_target(creds_path))
        if "state" in covered:
            targets.append(_with_clash(_state_target(), clashes))
        if CONFIG_SELECTION in covered:
            targets.append(_config_target(creds_path, url, reach))
        for target in targets:
            if target["name"] == "state":
                _state_dir_action(target, targets)

    warnings: list[str] = []
    summary = None
    if not demo and ({"cache", "state"} & set(covered)):
        summary = autosync_summary()
        warning = _autosync_warning(summary)
        if warning:
            warnings.append(warning)

    preview: dict[str, Any] = {
        "dry_run": True,
        "ok": True,
        "selected": bool(chosen),
        "selection": list(chosen),
        "all_selects": list(ALL_SELECTIONS),
        "quarantined": bool(quarantined),
        "all_accounts": bool(all_accounts),
        "demo_mode": bool(demo),
        "account": account,
        "creds_path": str(creds_path) if creds_path else None,
        "url": url or None,
        "targets": targets,
        "actions": _flat_actions(targets),
        "warnings": warnings,
        "notes": [
            "Deleting here removes the copies on this machine. Backups, "
            "filesystem snapshots and file-sync folders may keep earlier "
            "copies, and nothing Worsaga does reaches those.",
        ],
    }
    if account_error:
        preview["account_error"] = account_error
    if conflict:
        preview["account_conflict"] = conflict
    if summary is not None:
        preview["autosync"] = summary
    if reach is not None:
        withheld = [
            name for name, address in (
                ("account.site", (account or {}).get("site")), ("url", url),
            )
            if _withheld(address, reach)
        ]
        if withheld:
            preview["withheld"] = withheld
        hidden = sorted(
            {address for address in _addresses(preview) if _withheld(address, reach)},
            key=len, reverse=True,
        )
        if hidden:
            preview["withheld_addresses"] = hidden
    return preview


#: What stands in for a withheld address wherever a result repeats it.
ADDRESS_NOT_SHOWN = "site address not shown"


def _addresses(result: dict[str, Any]) -> set[str]:
    """Every site address *result* names in a field of its own.

    The account's and the one given for the command, the site and page a
    token target names for revoking it, and the site of each account
    whose rows a store holds. Sentences elsewhere in the result - what
    stays, why not, what was done - repeat these, and nothing else.
    """
    found: list[object] = [(result.get("account") or {}).get("site"), result.get("url")]
    for target in result.get("targets") or []:
        found.extend((target.get("site"), target.get("revoke_url")))
        found.extend(group.get("site") for group in target.get("contents") or [])
    return {value for value in found if isinstance(value, str) and value.strip()}


def _hiding(value: Any, hidden: list[str]) -> Any:
    """*value* with every one of *hidden* replaced, at any depth, in a copy."""
    if isinstance(value, dict):
        return {key: _hiding(item, hidden) for key, item in value.items()}
    if isinstance(value, list):
        return [_hiding(item, hidden) for item in value]
    if isinstance(value, str):
        for address in hidden:
            value = value.replace(address, ADDRESS_NOT_SHOWN)
    return value


def shown(result: dict[str, Any]) -> dict[str, Any]:
    """*result* as it may be printed or handed on.

    A purge's preview keeps the account and the site it was made for
    exactly as they are, because the run goes by them and by nothing else
    (:func:`run_purge`), and so does each store's record of whose rows it
    holds. One of them that holds a token, or may - a token the
    credential store could not hand over is one nothing can rule out
    (:func:`_withheld`) - is listed in ``withheld_addresses``. Here it is
    replaced by :data:`ADDRESS_NOT_SHOWN` wherever the result repeats it:
    each account's rows, what stays, what was done and why not. The
    account's own site and the address given for the command, when they
    are such an address, are named in ``withheld`` and come out as None.
    The account itself, its user id and everything else are said as ever.
    *result* is not changed.
    """
    withheld = result.get("withheld") or ()
    hidden = list(result.get("withheld_addresses") or ())
    if not withheld and not hidden:
        return result
    out = _hiding(result, hidden) if hidden else dict(result)
    out.pop("withheld_addresses", None)
    if "account.site" in withheld and isinstance(out.get("account"), dict):
        out["account"] = {**out["account"], "site": None}
    if "url" in withheld:
        out["url"] = None
    return out


def _with_clash(target: dict[str, Any], clashes: dict[str, str]) -> dict[str, Any]:
    """Refuse *target* if one of its files is also another location's."""
    if target["name"] in clashes and target["status"] != "skipped":
        _refused(target, clashes[target["name"]] + ".")
        for group in target.get("contents") or []:
            group["selected"] = False
    return target


def _flat_actions(targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {**action, "target": target["name"]}
        for target in targets
        for action in target.get("actions", [])
    ]


# ── Carrying it out ───────────────────────────────────────────────


#: Statuses that mean a target was asked for and not dealt with.
_FAILED_STATUSES = frozenset({"failed", "busy", "refused"})


def run_purge(preview: dict[str, Any]) -> dict[str, Any]:
    """Carry out *preview* and return it, with what actually happened.

    The preview is the one :func:`preview_purge` built for an explicit
    selection; a preview nothing was selected for is refused, because "show
    me everything" must never become "delete everything". Everything the
    run goes by is the preview's — the account, the credentials file and
    the site it read, every refusal — so nothing it is told afterwards
    can make it act on something else; a target the preview did not plan
    is not carried out. Each target ends with a ``status``:

    - ``deleted`` — its files are gone;
    - ``purged`` — the selected accounts' rows are gone and the rest of
      the store was kept (``actions`` says which, and whether the file
      was rebuilt afterwards);
    - ``absent`` / ``nothing`` — there was nothing there, or nothing in
      it this purge removes;
    - ``skipped`` — left alone on purpose (demo mode);
    - ``busy``, ``refused``, ``failed`` — not done, or not all done, with
      ``error`` saying why. Any of these makes the result's ``ok`` False.

    Each store's owners carry a ``result`` too: what actually became of
    their rows, which a failure part-way through does not undo.

    Every target is checked against the store, directory or file as it is
    now, under the same locks the writers take, and one that is no
    longer what the preview described is refused rather than carried out
    on what it has become. Nothing here raises for a file that could not
    be removed.
    """
    if not preview.get("selected"):
        raise ValueError(
            "nothing was selected to purge: name what to remove (--cache, "
            "--index, --downloads, --state, --all, or --config)"
        )
    options = {
        "account": preview.get("account"),
        "account_error": preview.get("account_error"),
        "account_conflict": preview.get("account_conflict"),
        "quarantined": bool(preview.get("quarantined")),
        "all_accounts": bool(preview.get("all_accounts")),
        "demo": bool(preview.get("demo_mode")),
    }
    creds_path = preview.get("creds_path")
    for target in preview["targets"]:
        if target["kind"] == "token":
            if target["status"] != "skipped":
                _purge_token(target, url=preview.get("url"), creds_path=creds_path)
            continue
        if target["status"] != "planned":
            for group in target.get("contents") or []:
                if group.get("selected"):
                    group["result"] = "not removed"
            continue
        if target["kind"] == "store":
            _purge_store(target, options)
        elif target["kind"] == "tree":
            _purge_tree(target, creds_path)
        else:
            _purge_state(target)
    for target in preview["targets"]:
        for action in target.get("actions") or []:
            if "remove_dir" in action:
                _remove_listed_dir(target, action)
    preview["dry_run"] = False
    preview["actions"] = _flat_actions(preview["targets"])
    preview["ok"] = not any(
        target["status"] in _FAILED_STATUSES for target in preview["targets"]
    )
    return preview


def _delete_actions(
    target: dict[str, Any], actions: list[dict[str, Any]],
) -> None:
    """Delete the files *actions* name, in order, stopping at a failure.

    Order is the caller's and it matters: a store lists its database
    first, so a file another process holds open fails before anything
    of that store has been removed.
    """
    failures: list[tuple[dict[str, Any], str]] = []
    for action in actions:
        if failures:
            action["result"] = "not attempted"
            continue
        why = _remove_file(Path(action["delete"]))
        if why is None:
            action["result"] = "deleted"
        else:
            action["result"] = "failed"
            action["error"] = why
            failures.append((action, why))
    if not failures:
        target["status"] = "deleted"
        return
    action, why = failures[0]
    target["status"] = "failed"
    first = actions[0] if actions else None
    if (
        first is not None and first is not action
        and first.get("what") == "SQLite database"
        and first.get("result") == "deleted"
    ):
        # The database is gone, so its rows are; what is left is a file
        # SQLite kept beside it, which can hold pages of the old contents.
        target["error"] = (
            f"{first['delete']} was deleted, but {action['delete']} beside "
            f"it could not be: {why}. It may still hold part of what the "
            "store held; delete it once nothing has it open, or run the "
            "purge again."
        )
        return
    done = sum(1 for each in actions if each.get("result") == "deleted")
    target["error"] = (
        f"{action['delete']} could not be deleted: {why}"
        + (
            f". {done} file(s) beside it had already been removed"
            if done else ". Nothing of it was removed"
        ) + "."
    )


def _remove_listed_dir(target: dict[str, Any], action: dict[str, Any]) -> None:
    """Remove a directory the preview listed, if it is empty now.

    Only after everything in the same target went: a directory whose
    contents were not all removed is not attempted. One that has gained
    something since is kept and said to be. Reported removed only once
    it is seen to be gone.
    """
    if target["status"] != "deleted":
        action["result"] = "not attempted"
        return
    path = action["remove_dir"]
    if target["name"] == "state":
        # Asked again now, not only when the preview listed it: the command
        # may since have been moved into it, or the name made a link.
        kept = _state_dir_kept(Path(path))
        if kept is not None:
            action["result"] = "kept"
            action["note"] = kept
            return
    try:
        os.rmdir(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
            action["result"] = "kept"
            action["note"] = "something else is in it now, so it stays"
            return
        action["result"] = "failed"
        action["error"] = _why(exc)
        target["status"] = "failed"
        target["error"] = f"{path} could not be removed: {action['error']}."
        return
    if os.path.lexists(path):
        action["result"] = "failed"
        action["error"] = "it is still there"
        target["status"] = "failed"
        target["error"] = f"{path} could not be removed: it is still there."
        return
    action["result"] = "deleted"


def _state_dir_now_a_link() -> str | None:
    """Say so if the state directory's name has become a link since the preview.

    The records the preview listed are reached through that name, so
    once it leads somewhere else they are somebody else's files. The
    preview refuses a link; this is the same check, made again under the
    locks, right before anything is removed.
    """
    named = _given_link("state")
    if named is None:
        return None
    link, what = named
    return (
        f"{link} has become {what} since the preview, and Worsaga neither "
        "follows a link to its state directory nor removes one in its "
        "place. Nothing was touched."
    )


def _state_dir_kept(directory: Path) -> str | None:
    """Why the emptied state directory is to stay after all, or None.

    The protections the preview applied before listing it
    (:func:`_kept_however_empty`, :func:`_given_link`), asked again right
    before it is removed.
    """
    if _given_link("state") is not None:
        return (
            "it has become a link since the preview, and a link in its "
            "place is not removed"
        )
    if _kept_however_empty(directory):
        return (
            "it is a directory no purge removes (a drive or filesystem root, "
            "a mount point, a home directory, or where this command is "
            "running, or one holding them), so it stays"
        )
    return None


def _purge_state(target: dict[str, Any]) -> None:
    """Delete the state records, holding the locks their writers take.

    A writer that holds its lock is a live one, so the purge waits for
    nothing and refuses instead; the lock files themselves go when the
    purge lets go of them. A temporary file written in the last minute
    may still be a writer's, and is left with everything else.
    """
    locks = (
        SyncLock(
            "worsaga-syncstate", syncstate.sync_state_path(),
            path=syncstate.state_lock_path(),
            ttl_seconds=syncstate.STATE_LOCK_TTL_SECONDS, required=True,
        ),
        SyncLock(
            "worsaga-notices", notices.notices_path(),
            path=notices.notices_lock_path(),
            ttl_seconds=notices.NOTICE_LOCK_TTL_SECONDS, required=True,
        ),
    )
    lock_files = {os.path.normcase(str(lock.path)) for lock in locks}
    files = [action for action in target["actions"] if "delete" in action]
    held: list[SyncLock] = []
    stuck: list[str] = []
    try:
        for lock in locks:
            if lock.acquire():
                held.append(lock)
                continue
            if lock.skipped_reason == SKIPPED_UNAVAILABLE and (
                lock._stranger_in_the_way
            ):
                target.update(status="refused", error=(
                    f"{lock.path} has the name of the lock its writers take, "
                    "but is not a lock Worsaga made, so it was left where it "
                    "is, and the state records are not removed without that "
                    "lock. Nothing was touched. Move that file out of the "
                    "way, or delete it if it is a damaged lock."
                ))
            elif lock.skipped_reason == SKIPPED_UNAVAILABLE:
                target.update(status="refused", error=(
                    f"the lock at {lock.path} could not be created "
                    f"({lock._error_text()}), and the state records are not "
                    "removed without it. Nothing was touched."
                ))
            else:
                target.update(status="busy", error=(
                    f"another Worsaga process is writing its state right now "
                    f"(it holds {lock.path}). Nothing was touched; run the "
                    "purge again once it has finished. If no Worsaga process "
                    "is running, that lock was left by one that crashed: "
                    "delete it and run the purge again."
                ))
            _not_attempted(target)
            return
        linked = _state_dir_now_a_link()
        if linked is not None:
            target.update(status="refused", error=linked)
            _not_attempted(target)
            return
        writing = _write_in_progress(files)
        if writing is not None:
            status, why = writing
            target.update(status=status, error=why + ".")
            _not_attempted(target)
            return
        failures = 0
        for action in files:
            if os.path.normcase(str(Path(action["delete"]))) in lock_files:
                continue  # ours now: letting go removes it
            why = _remove_file(Path(action["delete"]))
            action["result"] = "deleted" if why is None else "failed"
            if why is not None:
                action["error"] = why
                failures += 1
    finally:
        stuck = _let_go(held)
        if stuck and target["status"] in ("busy", "refused"):
            target["error"] += f" Also, {_stuck_text(stuck)}."
    for action in files:
        if os.path.normcase(str(Path(action["delete"]))) not in lock_files:
            continue
        if os.path.lexists(action["delete"]):
            action["result"] = "failed"
            action["error"] = "it is still there after the lock was let go"
            failures += 1
        else:
            action["result"] = "deleted"
    problems = []
    if failures:
        first = next(a for a in files if a.get("result") == "failed")
        problems.append(
            f"{failures} of {len(files)} file(s) could not be deleted; "
            f"first: {first['delete']}: {first['error']}."
        )
    if stuck:
        # A lock the purge took and could not let go of, whether or not
        # the preview listed its file: it holds off every writer of the
        # state until it is judged abandoned.
        problems.append(f"{_stuck_text(stuck)}.")
    if problems:
        target.update(status="failed", error=" ".join(problems))
        return
    target["status"] = "deleted"


def _not_attempted(target: dict[str, Any]) -> None:
    for action in target.get("actions") or []:
        action.setdefault("result", "not attempted")


def _purge_tree(
    target: dict[str, Any], creds_path: str | Path | None = None,
) -> None:
    """Empty the downloads directory.

    Looked at again first: the preview may be minutes old, and what makes a
    directory not Worsaga's to empty can appear in that time. Afterwards
    the directory is looked at once more, so a subdirectory that would
    not go is reported, not taken for gone. The directory itself goes
    afterwards as the action the preview listed for it, with the same
    check that it is gone as any other directory a purge removes.
    """
    top = Path(target["path"])
    fresh = _downloads_target(creds_path)
    if fresh["path"] != target["path"]:
        _refused(target, (
            f"the downloads directory is now {fresh['path'] or 'unknown'}, "
            f"not {target['path']} as the preview showed. Nothing was "
            "touched; run the purge again."
        ))
        return
    if fresh["status"] != "planned":
        target.update(
            status=fresh["status"], actions=[],
            **({"error": fresh["error"]} if "error" in fresh else {}),
        )
        return
    errors: list[tuple[Path, OSError]] = []
    failed: list[dict[str, str]] = []
    dir_errors: dict[str, str] = {}
    removed = 0
    for path, kind in _tree_entries(top, errors=errors):
        try:
            if kind == "dir":
                os.rmdir(path)
                continue
            try:
                os.unlink(path)
            except OSError:
                if kind != "link":
                    raise
                # A link to a directory is removed as a directory on
                # Windows, and only ever as itself.
                os.rmdir(path)
            removed += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            if kind == "dir":
                # Usually because something in it would not go, and that
                # has been named already; checked once the walk is over.
                dir_errors[str(path)] = _why(exc)
            else:
                failed.append({"path": str(path), "error": _why(exc)})
    failed.extend(
        {"path": str(path), "error": _why(exc)} for path, exc in errors
    )
    if not failed:
        # A directory that refused to go with nothing left in it is a
        # failure of its own; one holding a failure is not a second one.
        for path, why in sorted(dir_errors.items()):
            try:
                empty = not os.listdir(path)
            except OSError:
                continue
            if empty:
                failed.append({"path": path, "error": why})
    if not failed:
        try:
            left = sorted(entry.path for entry in os.scandir(top))
        except FileNotFoundError:
            left = []
        except OSError as exc:
            left = []
            failed.append({"path": str(top), "error": _why(exc)})
        failed.extend(
            {"path": path, "error": "it is still there"} for path in left
        )
    action = target["actions"][0]
    action["files_deleted"] = removed
    if failed:
        action["result"] = "failed"
        action["failed"] = failed[:_MAX_REPORTED_FAILURES]
        action["failed_count"] = len(failed)
        target["status"] = "failed"
        target["error"] = (
            f"{len(failed)} item(s) in {top} could not be deleted "
            f"({removed} file(s) were); first: {failed[0]['path']}: "
            f"{failed[0]['error']}."
        )
        return
    action["result"] = "deleted"
    target["status"] = "deleted"


def _unrun_logout(target: dict[str, Any]) -> dict[str, Any]:
    """What a logout the preview did not plan says: nothing removed, and why.

    So that a ``purge --config`` that does nothing — refused, or with
    nothing to remove — still gives a logout's answer, revocation advice
    included, without a logout being carried out.
    """
    result = _new_logout_result()
    result.update(
        refused=target["status"] == "refused",
        token_stored=bool(target.get("token_stored")),
        config_path=target["path"],
        site=target.get("site", ""),
        revoke_url=target.get("revoke_url", ""),
        remaining=list(target.get("remaining") or []),
    )
    if target.get("error"):
        result["error"] = target["error"]
    return result


def _purge_token(
    target: dict[str, Any], *, url: str | None,
    creds_path: str | Path | None,
) -> None:
    """Remove the stored token as the preview planned; ``purge --config`` is ``logout``.

    A token removal the preview refused stays refused, and one it found
    nothing to do for does nothing: the run does not ask again and act
    on the new answer. One it planned is decided again — the same
    decision as ``logout`` makes, from the credentials file and site the
    preview was made for — and carried out only if it removes nothing
    the preview did not list.
    """
    if target["status"] != "planned":
        target["logout"] = _unrun_logout(target)
        return
    decision = _logout_decision(url=url, creds_path=creds_path)
    listed = {_action_key(action) for action in target["actions"]}
    unlisted = [
        action for action in _token_actions(decision)
        if _action_key(action) not in listed
    ]
    if decision["refusal"] or unlisted:
        why = decision["refusal"] or (
            f"it would also remove {_action_text(unlisted[0])}"
        )
        target.update(status="refused", error=(
            f"the stored token is not what the preview showed: "
            f"{why.rstrip('.')}. Nothing was removed; run the purge again to "
            "see what it would remove now."
        ))
        _not_attempted(target)
        target["logout"] = _unrun_logout(target)
        return
    result = _new_logout_result()
    _carry_out_logout(decision, result)
    done = []
    for place in result.get("removed_from") or []:
        if place["place"] == "credential_store":
            done.append({
                "remove_token": (
                    f"{_store_label(place['backend'])} as "
                    f"'{place['service']}' for '{place['username']}'"
                ),
                "result": "removed",
                "what": (
                    "the stored token, kept in the operating system's "
                    "credential store"
                ),
            })
        else:
            done.append({
                "remove_token": place["path"], "result": "removed",
                "what": "the stored token; the site address stays",
            })
    done.extend(
        {"delete": path, "result": "deleted",
         "what": "unfinished write of the config file"}
        for path in result["leftovers_removed"]
    )
    for place in result.get("feedback_key_removed") or []:
        if place["place"] == "credential_store":
            done.append({
                "remove_key": (
                    f"{_store_label(place['backend'])} as "
                    f"'{place['service']}' for '{place['username']}'"
                ),
                "result": "removed",
                "what": "the key the sync cache's feedback digests are made with",
            })
        else:
            done.append({
                "delete": place["path"], "result": "deleted",
                "what": "the key the sync cache's feedback digests are made with",
            })
    target["actions"] = done
    target["logout"] = result
    if result.get("refused"):
        target.update(status="refused", error=result["error"])
    elif result.get("error"):
        target.update(status="failed", error=result["error"])
    else:
        target["status"] = "deleted" if done else "nothing"
        target.pop("error", None)
        if result.get("note"):
            target["note"] = result["note"]


def _let_go(locks: Iterable[SyncLock]) -> list[str]:
    """Release *locks*; return the lock files this process left behind.

    Letting go is what removes a lock file, and a release that cannot
    remove it only logs that. So each is looked at afterwards: still
    there with this process's own mark in it, or with no mark that can
    be read, it was not let go. One carrying another process's mark is
    that process's, which took the lock since.
    """
    stuck = []
    for lock in locks:
        lock.release()
        holder = lock._read_holder()
        if holder and (
            holder.get("unreadable") or holder.get("token") == lock._token
        ):
            stuck.append(str(lock.path))
    return stuck


def _stuck_text(stuck: list[str]) -> str:
    return (
        f"{stuck[0]} is still there after the purge let go of it"
        + (f", and {len(stuck) - 1} more lock file(s)" if len(stuck) > 1 else "")
        + ". Nothing else is holding it; delete it once no Worsaga command is "
        "running"
    )


@contextlib.contextmanager
def _sync_locks(
    store: Path, account: dict[str, Any] | None, stuck: list[str],
) -> Iterator[tuple[str, str] | None]:
    """Hold every sync lock beside the cache at *store* while it is purged.

    Yields ``None`` with the locks held, or ``(status, why)`` with none
    held: ``busy`` when a sync is running, ``refused`` when a lock could
    not be taken at all — the purge never changes a cache it does not
    hold the locks of. Taken for the configured site, for every site the
    store holds rows of, and for every lock file already there, whichever
    site it is for: a purge may remove the whole file, and no sync of any
    site should be writing into it meanwhile. Releasing removes the lock
    files, which is also how a lock a crashed sync left behind gets
    cleared; one that a release left behind is added to *stuck*.
    """
    try:
        paths = set(_sync_lock_files(store))
    except OSError as exc:
        yield ("refused", (
            f"the sync locks beside {store} could not be listed "
            f"({_reason(exc)})"
        ))
        return
    sites = set()
    if account is not None and account.get("site"):
        sites.add(str(account["site"]))
    try:
        for entry in cache_store.stored_row_counts(store) or []:
            key = str(entry["key"])
            sites.add(scope_origin(key) if is_scoped_key(key) else canonical_origin(key))
    except cache_store.StoreUnreadableError:
        pass
    paths.update(lock_path(site, store) for site in sites if site)
    held: list[SyncLock] = []
    problem: tuple[str, str] | None = None
    for path in sorted(paths):
        lock = SyncLock("worsaga-purge", store, path=path, required=True)
        if lock.acquire():
            held.append(lock)
            continue
        if lock.skipped_reason == SKIPPED_UNAVAILABLE:
            problem = ("refused", (
                f"the sync lock at {path} could not be created "
                f"({lock._error_text()}), and the purge does not change the "
                "cache without holding it"
            ))
        else:
            problem = ("busy", (
                f"{lock.busy_message()}. If no Worsaga sync is running, the "
                f"lock at {path} was left by one that crashed: delete that "
                "file and run the purge again"
            ))
        break
    if problem is not None:
        stuck.extend(_let_go(held))
        held = []
    try:
        yield problem
    finally:
        stuck.extend(_let_go(held))


def _in_use(path: Path) -> str | None:
    """Say whether another connection is inside a transaction on *path*.

    Asked just before a store's file is deleted. On Windows an open
    handle makes the deletion itself fail, which is the dependable
    signal; elsewhere a file can be unlinked from under a writer, and
    this look is what notices one that is mid-write. It cannot see a
    connection that is open and idle, so it narrows that window rather
    than closing it. A file that is not a database, or cannot be opened,
    is nobody's transaction and is not reported here.
    """
    try:
        conn = sqlite3.connect(
            path, timeout=_PROBE_TIMEOUT_SECONDS, isolation_level=None,
        )
    except sqlite3.Error:
        return None
    try:
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as exc:
        if _is_lock_error(exc):
            return (
                "another Worsaga process is reading or writing it right "
                "now. Let it finish and run the purge again"
            )
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return None


def _selected_owners(target: dict[str, Any]) -> list[tuple[Any, ...]]:
    return sorted(
        (group["kind"], group["site"], group["user_id"] or 0)
        for group in target.get("contents") or [] if group.get("selected")
    )


def _owners_text(owners: list[tuple[Any, ...]]) -> str:
    if not owners:
        return "nobody's"
    return "; ".join(
        "older rows no account can read" if kind == "quarantined"
        else f"{site}, user id {user}"
        for kind, site, user in owners
    )


def _what_changed(
    preview: dict[str, Any], fresh: dict[str, Any],
) -> str | None:
    """Say how a store differs from what its preview showed, or None.

    What matters is what would be removed: the same kind of removal, the same
    owners' rows, and for a whole-file removal no file beside the store
    that the preview did not list. Counts may move — the current account
    syncing in between is still the current account — but whose rows go
    may not.
    """
    if fresh["status"] != "planned":
        return fresh.get("error") or fresh.get("note") or f"it is now {fresh['status']}"
    if fresh["removal"] != preview["removal"]:
        words = {
            "whole_file": "removed as a whole file",
            "rows": "purged row by row, with other rows kept",
            "litter": "cleared of what a crash left beside it",
        }
        return (
            f"it would now be {words.get(fresh['removal'], fresh['removal'])}, "
            f"not {words.get(preview['removal'], preview['removal'])} as the "
            "preview said"
        )
    before, now = _selected_owners(preview), _selected_owners(fresh)
    if before != now:
        return (
            f"the rows it would remove now are {_owners_text(now)}, not "
            f"{_owners_text(before)} as the preview said"
        )
    listed = {
        os.path.normcase(action["delete"]) for action in preview["actions"]
        if "delete" in action
    }
    extra = [
        action["delete"] for action in fresh["actions"]
        if "delete" in action and "sync lock" not in action["what"]
        and os.path.normcase(action["delete"]) not in listed
    ]
    if extra:
        return f"{extra[0]} is beside it now and was not in the preview"
    return None


def _purge_store(target: dict[str, Any], options: dict[str, Any]) -> None:
    """Purge one store file: the selected owners' rows, or all of it."""
    spec = _STORES[target["store"]]
    path = Path(target["path"])
    if not spec["locks"]:
        _purge_store_checked(target, options, path)
        return
    stuck: list[str] = []
    with _sync_locks(path, options["account"], stuck) as problem:
        if problem is not None:
            status, why = problem
            target.update(status=status, error=f"{why}. Nothing of it was removed.")
            _mark_owners(target, "not removed")
            _not_attempted(target)
        else:
            _purge_store_checked(target, options, path)
    if stuck:
        # Not in the preview, most of them: the purge made them by taking
        # the locks. A lock left behind holds off every sync until it is
        # judged abandoned, so it is not a success.
        if target["status"] in ("deleted", "purged"):
            target.update(status="failed", error=_stuck_text(stuck) + ".")
        else:
            target["error"] = f"{target.get('error', '')} Also, {_stuck_text(stuck)}.".strip()
    if problem is not None:
        return
    # The lock files the preview listed went when the locks were let go.
    for action in target["actions"]:
        if "delete" not in action or "sync lock" not in action.get("what", ""):
            continue
        if action.get("result") == "not attempted":
            continue
        if os.path.lexists(action["delete"]):
            action["result"] = "failed"
            action["error"] = "it is still there after the lock was let go"
            if target["status"] == "deleted":
                target["status"] = "failed"
                target["error"] = (
                    f"{action['delete']} beside the store could not be "
                    "removed: it is still there."
                )
        else:
            action["result"] = "deleted"


def _mark_owners(target: dict[str, Any], result: str) -> None:
    for group in target.get("contents") or []:
        if group.get("selected"):
            group.setdefault("result", result)


def _purge_store_checked(
    target: dict[str, Any], options: dict[str, Any], path: Path,
) -> None:
    """Look at the store again, and carry out the preview only if it still fits."""
    fresh = _store_target(
        target["store"], path, demo_file=target["name"].endswith("_demo"),
        options=options,
    )
    changed = _what_changed(target, fresh)
    if changed is not None:
        status = "busy" if fresh["status"] == "busy" else "refused"
        target.update(status=status, error=(
            f"{path} is not what the preview showed: {changed}. Nothing in "
            "it was touched; run the purge again to see what it would "
            "remove now."
        ))
        _mark_owners(target, "not removed")
        _not_attempted(target)
        return
    if target["removal"] == "rows":
        _purge_rows(target, path)
    else:
        _delete_store(target, path)


def _delete_store(target: dict[str, Any], path: Path) -> None:
    """Delete a store's database, then what SQLite left beside it.

    Exactly the files the preview listed. The sync locks among them are
    left to the lock holder: this process holds them, and letting go is
    what removes them.
    """
    try:
        busy = _in_use(path) if _size(path) is not None else None
    except OSError:
        busy = None
    if busy is not None:
        target["status"] = "busy"
        target["error"] = f"{path} was not deleted: {busy}."
        _mark_owners(target, "not removed")
        _not_attempted(target)
        return
    files = [
        action for action in target["actions"]
        if "delete" in action and "sync lock" not in action.get("what", "")
    ]
    _delete_actions(target, files)
    database = next(
        (action for action in files if action.get("what") == "SQLite database"),
        None,
    )
    gone = database is None or database.get("result") == "deleted"
    _mark_owners(target, "removed" if gone else "not removed")


def _purge_rows(target: dict[str, Any], path: Path) -> None:
    """Delete the selected owners' rows from a store that keeps others.

    The store is opened as it is (:meth:`~worsaga.cache.CacheStore.open_for_removal`),
    and each owner's rows are found the way the preview counted them:
    an account by its scope and the legacy keys its own stamp gives it,
    the quarantined rows by having no stamp at all.
    """
    spec = _STORES[target["store"]]
    unit = spec["unit"]
    selected = [group for group in target["contents"] if group["selected"]]
    done: list[dict[str, Any]] = []
    try:
        with spec["open"](path) as store:
            if store.refuses_writes is not None:
                target.update(status="refused", error=(
                    f"{store.refuses_writes} Nothing in it was touched. "
                    "--all-accounts removes the file whole, whatever it holds."
                ), actions=[])
                _mark_owners(target, "not removed")
                return
            for group in selected:
                action = _row_action(path, group, unit)
                if group["kind"] == "quarantined":
                    action["rows"] = store.purge_unattributable()
                else:
                    action["rows"] = store.purge_scope(
                        scope_key(group["site"], group["user_id"])
                    )
                action["result"] = "deleted"
                group["result"] = "removed"
                done.append(action)
            vacuum: dict[str, Any] = {
                "vacuum": str(path),
                "what": "best-effort space reclamation, not secure erasure",
            }
            try:
                store.vacuum()
                vacuum["result"] = "done"
            except sqlite3.Error as exc:
                # The rows are gone either way; only the space they
                # used was not handed back.
                vacuum["result"] = "failed"
                vacuum["error"] = str(exc)
            done.append(vacuum)
    except sqlite3.Error as exc:
        # Each owner's rows go in a transaction of their own, so a stop
        # here leaves whole owners removed and whole owners kept, never
        # part of one. Say which, rather than "nothing" or "everything".
        locked = _is_lock_error(exc)
        target["status"] = "busy" if locked else "failed"
        target["error"] = (
            f"{path} could not be changed: {exc}. "
            + ("Another Worsaga process is using it; let it finish and run "
               "the purge again. " if locked else "")
            + (f"The rows of {len(done)} of {len(selected)} selected owners "
               "had already been removed; the rest are as they were."
               if done else "Its rows were left as they were.")
        )
        target["actions"] = done
        _mark_owners(target, "not removed")
        return
    except (RuntimeError, OSError) as exc:
        # The store's own refusal to be opened: held by another process,
        # unreadable, or not a file it will write through.
        if _is_lock_error(exc):
            target["status"] = "busy"
            target["error"] = (
                f"{path} is in use by another Worsaga process (the "
                "database is locked). Let it finish and run the purge "
                "again. Nothing in it was touched."
            )
        else:
            target["status"] = "refused"
            target["error"] = (
                f"{exc} Nothing in it was touched. --all-accounts removes "
                "the file whole, whatever it holds."
            )
        target["actions"] = []
        _mark_owners(target, "not removed")
        return
    target["actions"] = done
    target["status"] = "purged"
    target["size_bytes_after"] = _size_or_zero(path)


def _is_lock_error(exc: BaseException) -> bool:
    """Whether *exc* is SQLite saying another connection holds the file."""
    text = str(exc).lower()
    return "database is locked" in text or "database is busy" in text


# ── Logout ────────────────────────────────────────────────────────


def _remove_feedback_key(
    action: dict[str, Any], removed: list[dict[str, Any]],
) -> str | None:
    """Carry out one of :func:`_feedback_key_actions`; None, or why it failed."""
    if "delete" in action:
        why = _remove_file(Path(action["delete"]))
        if why is not None:
            return f"{action['delete']} ({action['what']}) could not be deleted: {why}"
        removed.append({"place": "file", "path": action["delete"]})
        return None
    service, user = action["service"], action["username"]
    try:
        gone = credstore.delete_token(service, user, what=config.FEEDBACK_KEY_WHAT)
    except credstore.CredentialStoreError as exc:
        return (
            f"the feedback key could not be removed from "
            f"{_store_label(action['backend'])} as '{service}' for '{user}': {exc}"
        )
    if gone:
        removed.append({
            "place": "credential_store", "backend": action["backend"],
            "service": service, "username": user,
        })
    return None


def token_page_url(site: str) -> str:
    """Return the address of *site*'s "Security keys" page, or ``""``.

    The page where a Moodle user sees the tokens issued to them and
    resets one. Built from the configured site address and nothing else;
    no request is made to find out whether it is there.
    """
    try:
        base = config.canonical_moodle_url(site)
    except ValueError:
        return ""
    return f"{base}{MOODLE_TOKEN_PAGE}"


def logout(
    *,
    url: str | None = None,
    creds_path: str | Path | None = None,
    demo: bool = False,
) -> dict[str, Any]:
    """Remove the token this machine is using. Makes no request.

    The token is removed from wherever ``worsaga setup`` put it, and from
    both places if both hold one: the operating system's credential
    store, under the site and user id the config file names, and the
    config file itself (see :func:`worsaga.config.remove_stored_token`);
    the site address stays. ``removed_from`` lists each place a token
    went from. Any unfinished write of the config file a crash left
    behind goes too, since it may hold the token, and so does the key the
    sync cache's feedback digests are made with, which is kept with the
    configuration (``feedback_key_removed``; see
    :func:`_feedback_key_actions` for why). A token the config file
    says is in the store, when the store cannot be reached, is reported
    as not removed, and the file keeps saying where it is. A config file
    that is a link, or that does not parse, is refused rather than
    deleted whole.

    Two places a token can come from are not Worsaga's to change: the
    ``WORSAGA_TOKEN`` environment variable, and a credentials file named
    by ``WORSAGA_CREDS_PATH`` or ``--creds-path`` that Worsaga reads and
    never writes. A token either supplies cannot be removed from here,
    so the result says exactly that — ``remaining`` lists each,
    ``error`` is set, ``logged_out`` is False.

    Which file is changed follows which file is in use. With no other
    credentials file named, Worsaga's own is the one a run reads, and
    its token is removed even when the environment supplies another:
    the stored copy is the part of the request that can be done. When
    another credentials file is the one being read, Worsaga's own is
    not what the request is about and is left exactly as it is, token
    and all — which is a token still on this machine, so that is an
    error too.

    ``refused`` is True when nothing could be done at all, as opposed to
    something failing part-way. ``token_stored`` says whether a token was
    stored or in use anywhere when it started, which is when the token
    is worth revoking; ``revoke_url`` is where: the Security keys page of
    the site that token was stored for, and empty when that site cannot
    be named with confidence (an address edited since a token was put in
    the credential store, say), when the advice is to revoke it on the
    site it was set up for. Removing the local copy does not stop it
    working, and only the site it belongs to can do that.
    """
    result = _new_logout_result(demo=demo)
    if demo:
        # Demo mode has no credentials, and the real ones are not
        # something a demo command should reach.
        result["note"] = (
            "demo mode uses no credentials, so there is nothing to log out "
            "of. Run 'worsaga logout' without --demo to remove a stored "
            "token"
        )
        return result

    reach = _remember_stored_tokens(creds_path, look_in_store=True)
    _carry_out_logout(
        _logout_decision(url=url, creds_path=creds_path, reach=reach), result,
    )
    return result


def _new_logout_result(*, demo: bool = False) -> dict[str, Any]:
    """A logout's answer before anything has been done."""
    return {
        "logged_out": False,
        "token_removed": False,
        "refused": False,
        "token_stored": False,
        "config_path": str(_owned_config_path()),
        "site": "",
        "revoke_url": "",
        "remaining": [],
        "removed_from": [],
        "leftovers_removed": [],
        "feedback_key_removed": [],
        "demo_mode": bool(demo),
    }


def _carry_out_logout(decision: dict[str, Any], result: dict[str, Any]) -> None:
    """Do what a logout *decision* says, and record it in *result*.

    Nothing the decision does not name: the token in Worsaga's own file
    when it holds one, the credential store's entry when the decision
    found one there, and the unfinished writes it listed.
    """
    owned = Path(decision["config_path"])
    result.update(
        site=decision["site"], revoke_url=decision["revoke_url"],
        remaining=decision["remaining"], token_stored=decision["token_stored"],
    )
    if decision["refusal"]:
        result["error"] = decision["refusal"]
        result["refused"] = True
        return
    if decision["note"]:
        result["note"] = decision["note"]

    failures: list[str] = []
    removed_from: list[dict[str, Any]] = result["removed_from"]
    # The feedback key before the token: its store entry is found from
    # the note in the config file that the token's removal drops, and a
    # key nothing can find is a secret left behind. So an entry that
    # could not be read, or not removed, keeps the note, as the token's
    # own entry does below.
    key_kept = bool(decision.get("key_entry_unknown"))
    for action in decision["key_actions"]:
        failure = _remove_feedback_key(action, result["feedback_key_removed"])
        if failure is not None:
            failures.append(failure)
            key_kept = key_kept or "remove_key" in action
    # The credential store first, and the note in the file that points
    # there only once the store no longer holds the token: a note dropped
    # ahead of a failed removal would leave a token nothing can find. A
    # store that cannot be reached, or an entry the file does not name,
    # is already among the decision's ``remaining``.
    stored = _read_stored(owned) or {}
    entry = _store_entry_of(stored)
    pointed = config.points_to_store(stored)
    store_cleared = True
    if entry is not None and decision["store_action"] is not None:
        status = credstore.status()
        service, user = entry
        try:
            removed = credstore.delete_token(*entry)
        except credstore.CredentialStoreError as exc:
            store_cleared = False
            failures.append(
                f"the token could not be removed from "
                f"{_store_label(status.backend)}: {exc}"
            )
        else:
            if removed:
                removed_from.append({
                    "place": "credential_store",
                    "backend": status.backend,
                    "service": service,
                    "username": user,
                })
            elif pointed:
                # Gone between the look and the removal: not proof that
                # the token is nowhere, so the note stays and it is said.
                store_cleared = False
                failures.append(
                    f"the entry '{service}' for '{user}' was no longer in "
                    f"{_store_label(status.backend)} when it was to be "
                    "removed, so the config file still says where the token was"
                )
    elif pointed:
        store_cleared = False
    # The file is rewritten for the token the decision found in it, or to
    # drop the note pointing at store entries just removed; for nothing
    # else, so a token that arrived since the decision is not taken.
    forget = store_cleared and not key_kept
    try:
        if (decision["remove_token"] or (pointed and forget)) and (
            config.remove_stored_token(owned, forget_store=forget)
        ):
            removed_from.append({"place": "config_file", "path": str(owned)})
    except (OSError, ValueError) as exc:
        failures.append(
            f"the token could not be removed from {owned}: "
            + (_why(exc) if isinstance(exc, OSError) else str(exc))
        )
    result["token_removed"] = bool(removed_from)
    for leftover in decision["leftovers"]:
        why = _remove_file(Path(leftover))
        if why is None:
            result["leftovers_removed"].append(str(leftover))
        else:
            failures.append(
                f"{leftover} (an unfinished write of the config file, which "
                f"may hold the token) could not be deleted: {why}"
            )
    # What could be removed has been. A token the environment supplies
    # is still in use, and that is said rather than left for the next
    # command to reveal.
    failures.extend(item["detail"] for item in result["remaining"])
    if failures:
        result["error"] = "; ".join(failures) + "."
    else:
        result["logged_out"] = True


__all__ = [
    "ALL_SELECTIONS",
    "CONFIG_SELECTION",
    "MOODLE_TOKEN_PAGE",
    "SELECTIONS",
    "autosync_summary",
    "configured_account",
    "demo_store_refusal",
    "downloads_refusal",
    "logout",
    "preview_purge",
    "remember_stored_tokens",
    "run_purge",
    "shown",
    "storage_locations",
    "token_page_url",
]
