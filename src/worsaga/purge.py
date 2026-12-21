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

**What a purge will and will not touch.** Only locations that are
Worsaga's own: the sync cache and the search index (each with its SQLite
sidecars, its demo-mode sibling, and the sync lock files beside the
cache), the downloads directory, and the small records in the state
directory. Never a directory chosen with ``--output``, never the working
directory, never the scheduler registration (``worsaga auto-sync
remove`` owns that, and a purge only says when one is installed), and
never the credentials unless ``--config`` asks for exactly that: a
cleanup sweep must not log anybody out.

**Whose data.** The cache and the index can each hold several Moodle
accounts' rows in one file (:mod:`worsaga.principal`). A purge acts on
the *current* account — the site and user id this machine is configured
for — plus the fabricated rows demo mode writes. Another account's rows
are counted, named and left alone, and so are the older rows no account
can read (the quarantined ones), until ``--quarantined`` or
``--all-accounts`` says otherwise. When nothing would be left in a file
it is deleted outright, sidecars and all, so the ordinary single-account
user gets a file that is gone rather than a database that is empty.

**What deletion means here.** Rows are deleted with SQLite's
``secure_delete`` on and the file is then rebuilt (``VACUUM``) so the
freed pages are handed back. That is space reclamation on a best-effort
basis. It is not secure erasure, and neither is deleting a file: the
filesystem, a snapshot, a backup or a file-sync client may keep the old
bytes, and nothing here can reach those.

**Nothing is half-removed on purpose.** A store's database file is
deleted before its sidecars, so the one failure that is common — the
file is open in another process, which Windows refuses outright — stops
the purge of that store before anything of it has gone. A sync holds a
lock beside the cache for as long as it runs; the purge takes the same
lock, so it never removes a cache a sync is in the middle of filling,
and a sync that starts meanwhile is skipped rather than writing into a
file that is being removed. Every failure is reported for the item it
happened to; none is raised past :func:`run_purge`.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import sqlite3
import stat
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from worsaga import autosync
from worsaga import cache as cache_store
from worsaga import config
from worsaga import credstore
from worsaga import notices, ratelimit, syncstate
from worsaga import textindex
from worsaga.demo import DEMO_BASE_URL, DEMO_USERID
from worsaga.principal import (
    canonical_origin,
    is_scoped_key,
    scope_key,
    scope_origin,
    scope_principal,
)
from worsaga.synclock import SyncLock, lock_path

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

#: What :func:`worsaga.secureio.write_private_file` names its temporary
#: sibling, after the destination's own name. One is left behind only by
#: a process that died mid-write, and it holds whatever was being
#: written — for the config file, the token.
_TEMP_SUFFIX_RE = r"\.[0-9a-f]{12}\.tmp"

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


def _size(path: Path) -> int | None:
    """Return the size of the file at *path*, or None if there is none."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return int(info.st_size)


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(str(_resolved(left))) == os.path.normcase(
        str(_resolved(right))
    )


def _holds(parent: Path, child: Path) -> bool:
    """Whether *child* is *parent* itself or somewhere beneath it."""
    outer = Path(os.path.normcase(str(_resolved(parent))))
    inner = Path(os.path.normcase(str(_resolved(child))))
    return inner == outer or outer in inner.parents


def _temp_leftovers(path: Path) -> list[Path]:
    """Return the abandoned temporary siblings of the file at *path*."""
    pattern = re.compile(re.escape(path.name) + _TEMP_SUFFIX_RE)
    try:
        names = os.listdir(path.parent)
    except OSError:
        return []
    return sorted(
        path.parent / name for name in names if pattern.fullmatch(name)
    )


def _sync_lock_files(store: Path) -> list[Path]:
    """Return the sync lock files that exist beside the cache at *store*."""
    prefix, suffix = f"{store.name}.sync-", ".lock"
    try:
        names = os.listdir(store.parent)
    except OSError:
        return []
    return sorted(
        store.parent / name for name in names
        if name.startswith(prefix) and name.endswith(suffix)
    )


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
    size = _size(path)
    return {
        "path": str(path),
        "what": what,
        "exists": size is not None,
        "size_bytes": size or 0,
    }


# ── Inventory ─────────────────────────────────────────────────────


def _store_files(store: Path, *, locks: bool) -> list[dict[str, Any]]:
    """Return a store's database file and everything that exists beside it."""
    files = [_file_entry(store, "SQLite database")]
    for suffix, what in _SQLITE_SIDECARS:
        sidecar = store.with_name(store.name + suffix)
        if _size(sidecar) is not None:
            files.append(_file_entry(sidecar, what))
    if locks:
        for lock in _sync_lock_files(store):
            files.append(_file_entry(lock, "sync lock (held while a sync runs)"))
    return files


def _state_files() -> list[dict[str, Any]]:
    """Return every record Worsaga keeps in the state directory."""
    records = (
        (ratelimit.backpressure_state_path(),
         "cooldown a site asked for, shared between processes", True),
        (syncstate.sync_state_path(),
         "last sync outcome, failure count and paused-sync state per site",
         True),
        (syncstate.state_lock_path(),
         "lock held while the sync state is written", False),
        (notices.notices_path(),
         "which sites have been shown the third-party-content notice", True),
        (notices.notices_lock_path(),
         "lock held while the notice record is written", False),
    )
    files: list[dict[str, Any]] = []
    for path, what, atomic in records:
        files.append(_file_entry(path, what))
        if atomic:
            for leftover in _temp_leftovers(path):
                files.append(_file_entry(
                    leftover, f"unfinished write of {path.name}",
                ))
    return files


def _autosync_files() -> list[dict[str, Any]]:
    """Return the files a scheduled sync's installation leaves."""
    record = autosync.autosync_record_path()
    files = [
        _file_entry(record, "scheduled command line and install details"),
    ]
    stale = record.with_name(f"{record.name}.stale")
    if _size(stale) is not None:
        files.append(_file_entry(stale, "record set aside by a reinstall"))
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


def _scan_tree(top: Path) -> dict[str, Any]:
    """Measure a directory tree without following a link out of it."""
    found = {"files": 0, "bytes": 0, "partial": 0, "repository": None}
    for path, kind in _tree_entries(top, errors=[]):
        if path.name == ".git" and found["repository"] is None:
            found["repository"] = str(path.parent)
        if kind == "dir":
            continue
        found["files"] += 1
        found["bytes"] += _size(path) or 0
        if kind == "file" and path.suffix == ".part":
            found["partial"] += 1
    return found


def _is_link(entry: os.DirEntry) -> bool:
    """Whether *entry* leads somewhere else: a symlink or a junction.

    Such an entry is removed as itself and never entered. A Windows
    junction is not a symbolic link to ``is_symlink`` on every supported
    Python, and walking into one would delete whatever it points at.
    """
    if entry.is_symlink():
        return True
    try:
        info = entry.stat(follow_symlinks=False)
    except OSError:
        return False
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
    reports ``file_count`` instead of listing them.

    Read-only: nothing is created, opened for writing, or asked of the
    scheduler.
    """
    locations: list[dict[str, Any]] = []

    def _add(
        name: str, label: str, path: Path, *, env: str | None, holds: str,
        remove_with: str, files: list[dict[str, Any]], note: str = "",
        **extra: Any,
    ) -> None:
        entry: dict[str, Any] = {
            "name": name,
            "label": label,
            "path": str(path),
            "exists": any(item["exists"] for item in files) or path.is_dir(),
            "size_bytes": sum(item["size_bytes"] for item in files),
            "env": env,
            "holds": holds,
            "remove_with": remove_with,
            "files": files,
        }
        if note:
            entry["note"] = note
        entry.update(extra)
        locations.append(entry)

    owned = _owned_config_path()
    config_files = [_file_entry(owned, "Moodle URL, API token, user id")]
    for leftover in _temp_leftovers(owned):
        config_files.append(_file_entry(
            leftover, "unfinished write of the config file (may hold the token)",
        ))
    _add(
        "config", "Config file", owned, env="WORSAGA_CREDS_PATH",
        holds="Moodle site address, API token, user id",
        remove_with="worsaga logout",
        files=config_files,
        note=(
            "written by 'worsaga setup'. WORSAGA_CREDS_PATH or --creds-path "
            "makes Worsaga read another file instead, which it never writes"
        ),
    )
    external = _external_credentials_file(creds_path)
    if external is not None:
        _add(
            "credentials_file", "Credentials file (yours)", external,
            env="WORSAGA_CREDS_PATH",
            holds="Moodle site address, API token, user id",
            remove_with="edit or delete it yourself",
            files=[_file_entry(external, "credentials file Worsaga reads")],
            note="read, never written or removed, by Worsaga",
        )

    cache_path = cache_store.default_cache_path()
    index_path = textindex.default_index_path()
    stores = (
        ("cache", "Sync cache", cache_path, "WORSAGA_CACHE_PATH",
         "deadlines, file metadata, grades, forum discussion metadata, "
         "recorded changes", "worsaga purge --cache", True),
        ("cache_demo", "Demo sync cache", cache_store.demo_cache_path(),
         "WORSAGA_CACHE_PATH",
         "fabricated demo-mode rows only", "worsaga purge --cache", False),
        ("index", "Search index", index_path, "WORSAGA_INDEX_PATH",
         "extracted page text of course materials",
         "worsaga purge --index", False),
        ("index_demo", "Demo search index", textindex.demo_index_path(),
         "WORSAGA_INDEX_PATH",
         "fabricated demo-mode documents only", "worsaga purge --index",
         False),
    )
    for name, label, path, env, holds, remove_with, locks in stores:
        note = ""
        if name.endswith("_demo"):
            note = "always beside the real one, so it moves with it"
        _add(
            name, label, path, env=env, holds=holds, remove_with=remove_with,
            files=_store_files(path, locks=locks), note=note,
        )

    downloads = config.default_downloads_dir()
    there = downloads.is_dir()
    # Measuring means walking the whole tree. An override that names a
    # home directory or a drive is not walked to answer "where are
    # things": it is reported as not Worsaga's, which is the useful part.
    unsafe = (
        downloads_refusal(downloads, others=_other_locations())
        if there else None
    )
    tree = _scan_tree(downloads) if there and unsafe is None else None
    note = (
        "a download or study pack written with --output is wherever you "
        "sent it, and is yours to remove"
    )
    if unsafe is not None:
        note = f"not measured. 'worsaga purge --downloads' answers: {unsafe}"
    locations.append({
        "name": "downloads",
        "label": "Downloads",
        "path": str(downloads),
        "exists": there,
        "measured": tree is not None or not there,
        "size_bytes": tree["bytes"] if tree else 0,
        "file_count": tree["files"] if tree else 0,
        "env": "WORSAGA_DOWNLOADS_DIR",
        "holds": "downloaded course files and study packs",
        "remove_with": "worsaga purge --downloads",
        "files": [],
        "note": note,
    })

    _add(
        "state", "State directory", config.default_state_dir(),
        env="WORSAGA_STATE_DIR",
        holds="small records Worsaga's processes leave for each other",
        remove_with="worsaga purge --state",
        files=_state_files(),
    )
    _add(
        "autosync", "Auto-sync record", autosync.autosync_record_path(),
        env=None,
        holds="the scheduled sync's command line; never credentials",
        remove_with="worsaga auto-sync remove",
        files=_autosync_files(),
        note="has no override: it describes this machine's one scheduler entry",
    )
    return locations


# ── The current account ───────────────────────────────────────────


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
    to find anything out. A user id that is missing or not a number is
    ``None``; see :func:`_current_owner` for what that means.
    """
    if demo:
        return {"site": canonical_origin(DEMO_BASE_URL), "user_id": DEMO_USERID}
    stored: dict[str, Any] = {}
    path = config._find_config_file(creds_path)
    if path is not None:
        try:
            loaded = config._load_config_file(path)
        except (OSError, ValueError):
            loaded = None
        if isinstance(loaded, dict):
            stored = loaded
    site = url or os.environ.get("WORSAGA_URL", "") or stored.get("url") or ""
    if not isinstance(site, str) or not site.strip():
        return None
    chosen: Any = userid
    if chosen is None:
        chosen = os.environ.get("WORSAGA_USERID", "") or stored.get("userid")
    try:
        number = int(chosen) if chosen not in (None, "") else 0
    except (TypeError, ValueError):
        number = 0
    return {
        "site": canonical_origin(site),
        "user_id": number if number > 0 else None,
    }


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
    are nobody's, because choosing between them would be a guess about
    whose data to delete.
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


def _mark(
    groups: list[dict[str, Any]],
    *,
    account: dict[str, Any] | None,
    quarantined: bool,
    all_accounts: bool,
) -> list[dict[str, Any]]:
    """Say, for each owner in a store, whether this purge removes it."""
    current = _current_owner(groups, account)
    for group in groups:
        owner = (
            None if group["kind"] == "quarantined"
            else (group["site"], group["user_id"])
        )
        group["current"] = owner is not None and owner == current
        group["demo"] = owner is not None and owner[0] == _DEMO_ORIGIN
        if group["kind"] == "quarantined":
            group["selected"] = bool(quarantined or all_accounts)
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
        if group["kind"] == "quarantined":
            lines.append(
                f"{group['rows']} older {unit} no account can read stay "
                "(add --quarantined to remove them)"
            )
        else:
            lines.append(
                f"{group['rows']} {unit} of another account stay: "
                f"{group['site']}, user id {group['user_id']} (add "
                "--all-accounts to remove the whole file)"
            )
    return lines


#: Per store: its label, what it counts, and the functions that read,
#: open and judge it. ``demo`` names the sibling that holds demo data.
_STORES: dict[str, dict[str, Any]] = {
    "cache": {
        "label": "Sync cache",
        "unit": "rows",
        "path": cache_store.default_cache_path,
        "demo_path": cache_store.demo_cache_path,
        "counts": cache_store.stored_row_counts,
        "refusal": cache_store.write_refusal,
        "open": cache_store.CacheStore,
        "locks": True,
    },
    "index": {
        "label": "Search index",
        "unit": "documents",
        "path": textindex.default_index_path,
        "demo_path": textindex.demo_index_path,
        "counts": textindex.stored_row_counts,
        "refusal": textindex.write_refusal,
        "open": textindex.TextIndexStore,
        "locks": False,
    },
}


def _store_target(
    kind: str, path: Path, *, demo_file: bool, options: dict[str, Any],
) -> dict[str, Any]:
    """Describe one store file and what the purge would do to it.

    Read-only: the store is counted through a read-only connection, so a
    listing never creates, migrates or re-permissions the file it is
    describing.
    """
    spec = _STORES[kind]
    files = _store_files(path, locks=spec["locks"])
    label = f"Demo {spec['label'].lower()}" if demo_file else spec["label"]
    target: dict[str, Any] = {
        "name": f"{kind}_demo" if demo_file else kind,
        "flag": f"--{kind}",
        "kind": "store",
        "store": kind,
        "label": label,
        "path": str(path),
        "exists": files[0]["exists"],
        "size_bytes": sum(item["size_bytes"] for item in files),
        "unit": spec["unit"],
        "contents": [],
        "kept": [],
        "actions": [],
        "status": "planned",
    }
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
        if not whole_file:
            target["status"] = "absent"
        return target

    unreadable = None
    try:
        counts = spec["counts"](path) or []
    except cache_store.StoreUnreadableError as exc:
        counts, unreadable = [], exc.reason or str(exc)
    groups = _mark(
        _groups(counts),
        account=options["account"],
        quarantined=options["quarantined"],
        all_accounts=options["all_accounts"],
    )
    target["contents"] = groups
    if options["all_accounts"]:
        target["actions"] = whole_file
        return target

    refusal = unreadable and (
        f"its contents could not be read ({unreadable}), so there is no "
        "telling whose rows are in it"
    )
    if refusal is None:
        newer = spec["refusal"](path)
        if newer is not None:
            refusal = newer
    if refusal is not None:
        target["status"] = "refused"
        target["error"] = (
            f"{refusal}. Nothing in it was touched. --all-accounts removes "
            "the file whole, whatever it holds."
        )
        return target

    selected = [group for group in groups if group["selected"]]
    remaining = [group for group in groups if not group["selected"]]
    target["kept"] = _kept_lines(groups, spec["unit"])
    if not remaining:
        target["actions"] = whole_file
    elif selected:
        for group in selected:
            target["actions"].append(_row_action(path, group, spec["unit"]))
        target["actions"].append({
            "vacuum": str(path),
            "what": "best-effort space reclamation, not secure erasure",
        })
    else:
        _leave_alone(target, options["account"], groups)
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


def _leave_alone(
    target: dict[str, Any],
    account: dict[str, Any] | None,
    groups: list[dict[str, Any]],
) -> None:
    """Record why a store that holds data has nothing this purge removes.

    Two different things. The store may simply hold nothing of the
    current account's, which is a purge with nothing to do. Or there may
    be no telling which account is the current one — no site configured,
    or several accounts for it and no user id — and then the request
    could not be carried out, and is reported as one that was not.
    """
    target["actions"] = []
    held = [
        group for group in groups
        if account is not None and group["kind"] == "account"
        and group["site"] == account["site"]
    ]
    if account is None:
        target["status"] = "refused"
        target["error"] = (
            "no Moodle site is configured, so there is no current account "
            "whose rows these could be. Nothing in it was touched. Pass "
            "--url and --userid to name the account, or --all-accounts to "
            "remove the whole file."
        )
    elif account.get("user_id") is None and len(held) > 1:
        target["status"] = "refused"
        target["error"] = (
            f"it holds more than one account for {account['site']} and no "
            "user id is configured, so there is no telling which is the "
            "current one. Nothing in it was touched. Pass --userid to name "
            "the account, or --all-accounts to remove the whole file."
        )
    else:
        target["status"] = "nothing"
        target["note"] = "it holds nothing for the current account"


# ── Downloads ─────────────────────────────────────────────────────


def downloads_refusal(
    path: Path, *, repository: str | None = None,
    others: Iterable[tuple[str, Path]] = (),
) -> str | None:
    """Why the downloads directory at *path* will not be emptied, or None.

    The purge deletes everything under this directory, so it has to be
    Worsaga's. The default always is. ``WORSAGA_DOWNLOADS_DIR`` can name
    anything, and a value that names something else is refused rather
    than emptied: a home directory, anything containing one, the root of
    a drive or filesystem, a directory with a git repository anywhere in
    it (Worsaga never creates one, so somebody else's work is in there),
    or a directory that also holds another of Worsaga's own stores,
    which ``--downloads`` did not ask to remove.
    """
    reason = None
    resolved = _resolved(path)
    if resolved.parent == resolved:
        reason = "it is the root of a drive or filesystem"
    if reason is None:
        try:
            home = _resolved(Path.home())
        except (RuntimeError, OSError):
            home = None
        if home is not None and _same_path(resolved, home):
            reason = "it is your home directory"
        elif home is not None and _holds(resolved, home):
            reason = "your home directory is inside it"
    if reason is None:
        for label, other in others:
            if _holds(resolved, other):
                reason = f"it also holds Worsaga's {label} ({other})"
                break
    if reason is None and repository is not None:
        reason = f"it contains a git repository ({repository})"
    if reason is None:
        return None
    return (
        f"refusing to empty {path}: {reason}. Worsaga only clears a "
        "downloads directory that is its own; WORSAGA_DOWNLOADS_DIR points "
        "this one somewhere it is not. Remove what you want gone from it "
        "yourself, or point the variable at a directory used for nothing "
        "else."
    )


def _other_locations() -> list[tuple[str, Path]]:
    """Return every Worsaga location that is not the downloads directory."""
    others = [
        ("config file", _owned_config_path()),
        ("sync cache", cache_store.default_cache_path()),
        ("demo sync cache", cache_store.demo_cache_path()),
        ("search index", textindex.default_index_path()),
        ("demo search index", textindex.demo_index_path()),
        ("auto-sync record", autosync.autosync_record_path()),
    ]
    others.extend(
        ("state records", Path(item["path"])) for item in _state_files()
    )
    return others


def _downloads_target() -> dict[str, Any]:
    path = config.default_downloads_dir()
    target: dict[str, Any] = {
        "name": "downloads",
        "flag": "--downloads",
        "kind": "tree",
        "label": "Downloads",
        "path": str(path),
        "exists": path.is_dir(),
        "size_bytes": 0,
        "file_count": 0,
        "partial_downloads": 0,
        "actions": [],
        "status": "planned",
    }
    if not target["exists"]:
        if os.path.lexists(path):
            target["status"] = "refused"
            target["error"] = (
                f"{path} exists and is not a directory, so it is not "
                "Worsaga's downloads directory. Nothing was touched."
            )
        else:
            target["status"] = "absent"
        return target
    # What can be told without walking the tree is told first, so a
    # directory that is plainly not Worsaga's is refused without reading
    # all of it.
    refusal = downloads_refusal(path, others=_other_locations())
    if refusal is None:
        tree = _scan_tree(path)
        target["size_bytes"] = tree["bytes"]
        target["file_count"] = tree["files"]
        target["partial_downloads"] = tree["partial"]
        refusal = downloads_refusal(path, repository=tree["repository"])
    else:
        target["measured"] = False
    if refusal is not None:
        target["status"] = "refused"
        target["error"] = refusal
        return target
    target["actions"] = [{
        "delete_tree": str(path),
        "what": "every downloaded file, study pack and unfinished download",
        "files": tree["files"],
        "bytes": tree["bytes"],
    }]
    return target


# ── State, and the token ──────────────────────────────────────────


def _state_target() -> dict[str, Any]:
    files = [item for item in _state_files() if item["exists"]]
    return {
        "name": "state",
        "flag": "--state",
        "kind": "files",
        "label": "State records",
        "path": str(config.default_state_dir()),
        "exists": bool(files),
        "size_bytes": sum(item["size_bytes"] for item in files),
        "actions": [
            {"delete": item["path"], "what": item["what"],
             "bytes": item["size_bytes"]}
            for item in files
        ],
        "status": "planned" if files else "absent",
        "note": (
            "removing these forgets a pause a site asked for and a pause on "
            "unattended syncs, so the next run starts as if neither had "
            "been recorded"
        ),
    }


def _read_stored(path: Path) -> dict[str, Any] | None:
    """Return a credentials file's contents, or None if it has none to give."""
    try:
        loaded = config._load_config_file(path)
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _holds_token(path: Path) -> bool:
    """Whether the file at *path* may still hand Worsaga a token.

    A file that cannot be parsed counts: it is not known to be clean. So
    does one that points to a token in the credential store, which a run
    reading it would use.
    """
    if _size(path) is None:
        return False
    stored = _read_stored(path)
    return (
        stored is None
        or bool(stored.get("token"))
        or config.points_to_store(stored)
    )


def _store_label(backend: str) -> str:
    """Name the credential store in a sentence."""
    return f"the operating system's credential store ({backend})"


def _store_entry_of(stored: dict[str, Any] | None) -> tuple[str, int] | None:
    """The store entry a config file's token would be under, if it names one."""
    if stored is None:
        return None
    try:
        return config.store_entry(stored)
    except ValueError:
        return None


def _store_preview(
    stored: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Say what a logout would do in the credential store, changing nothing.

    ``(action, problem)``: the action when there is something to remove
    there, the reason when the configuration keeps its token there and
    the store cannot be reached. A file that does not point to the store
    is checked for an entry all the same, because a logout removes one
    from wherever Worsaga put it.
    """
    entry = _store_entry_of(stored)
    pointed = config.points_to_store(stored)
    if entry is None:
        if pointed:
            return None, (
                "the config file keeps its token in the operating system's "
                "credential store but names no site or user id to find it by"
            )
        return None, None
    service, user = credstore.entry_name(*entry)
    status = credstore.status()
    if not status.ready:
        if pointed:
            return None, (
                "the token is in the operating system's credential store as "
                f"'{service}' for '{user}', which cannot be reached here: "
                f"{status.reason}"
            )
        return None, None
    if not pointed:
        try:
            there = credstore.read_token(*entry) is not None
        except credstore.CredentialStoreError:
            there = False
        if not there:
            return None, None
    return {
        "remove_token": f"{_store_label(status.backend)} as '{service}' for '{user}'",
        "what": "the stored token, kept in the operating system's credential store",
    }, None


def _token_sources(
    creds_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return every place a token comes from that is not Worsaga's to edit.

    In the order :meth:`worsaga.config.MoodleConfig.load` would take one:
    the environment first, then a credentials file Worsaga reads and did
    not write. While either supplies a token, that is the token in use,
    and whatever Worsaga's own config file holds is not.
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
        if config.points_to_store(theirs) and not (theirs or {}).get("token"):
            where = (
                "'{}' for '{}'".format(*credstore.entry_name(*entry))
                if entry is not None else "an entry it does not name"
            )
            detail = (
                f"{external}, a credentials file Worsaga reads but did not "
                "create and will not edit, points to a token in the "
                f"operating system's credential store ({where}). Remove "
                "that entry with your system's credential manager, or the "
                "file, yourself"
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


def _shadowed_note(owned: Path) -> str:
    """Say that Worsaga's own config holds a token nothing is reading."""
    return (
        f"a token is also stored in {owned}. It is not the one in use, so "
        "it was left alone; 'worsaga logout' removes it once that file is "
        "the one being read"
    )


def _cannot_log_out(
    remaining: list[dict[str, Any]], *, shadowed: bool, owned: Path,
) -> str:
    """Word the refusal for a token Worsaga has no way to remove.

    *shadowed* adds that Worsaga's own config file holds a token too and
    was left alone, which is only so while another file is being read.
    """
    text = "; ".join(item["detail"] for item in remaining)
    if shadowed:
        text += f". Besides that, {_shadowed_note(owned)}"
    return text + "."


def _config_target(creds_path: str | Path | None = None) -> dict[str, Any]:
    owned = _owned_config_path()
    stored = _holds_token(owned)
    target: dict[str, Any] = {
        "name": "config",
        "flag": "--config",
        "kind": "token",
        "label": "Stored token",
        "path": str(owned),
        "exists": _size(owned) is not None,
        "size_bytes": _size(owned) or 0,
        "actions": [],
        "status": "planned",
        "note": "the same operation as 'worsaga logout'; never part of --all",
    }
    remaining = _token_sources(creds_path)
    if remaining:
        target["remaining"] = remaining
    if not _active_credentials(creds_path)[1]:
        # Another credentials file is the one being read, so Worsaga's
        # own is not what this request is about and is left alone.
        if remaining:
            target["status"] = "refused"
            target["error"] = _cannot_log_out(
                remaining, shadowed=stored, owned=owned,
            )
        else:
            target["status"] = "nothing"
            target["note"] = (
                _shadowed_note(owned) if stored
                else "the credentials file in use holds no token"
            )
        return target
    contents = _read_stored(owned)
    store_action, store_problem = _store_preview(contents)
    if store_action is not None:
        target["actions"].append(store_action)
    if stored and (contents is None or contents.get("token")):
        target["actions"].append({
            "remove_token": str(owned),
            "what": "the stored token; the site address stays",
        })
    target["actions"].extend(
        {"delete": str(path), "what": "unfinished write of the config file",
         "bytes": _size(path) or 0}
        for path in _temp_leftovers(owned)
    )
    if store_problem:
        # Said the way a token the environment supplies is said: in use,
        # and beyond what this run can remove.
        remaining = [*remaining, {
            "source": "credential_store", "detail": store_problem,
        }]
        target["remaining"] = remaining
    if remaining and not target["actions"]:
        target["status"] = "refused"
        target["error"] = _cannot_log_out(remaining, shadowed=False, owned=owned)
    elif not target["actions"]:
        target["status"] = "absent"
    return target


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
    return {
        "state": state,
        "installed": state == "installed",
        "record_path": str(record),
        "record_exists": _size(record) is not None,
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


def preview_purge(
    selection: Iterable[str] = (),
    *,
    account: dict[str, Any] | None = None,
    quarantined: bool = False,
    all_accounts: bool = False,
    demo: bool = False,
    creds_path: str | Path | None = None,
) -> dict[str, Any]:
    """Describe what a purge of *selection* would remove. Changes nothing.

    *selection* is any of :data:`SELECTIONS`. Empty means "show me
    everything": the preview then covers every selection, so the listing
    says what each flag would do, and ``selected`` is ``False`` to mark
    that nothing was actually chosen.

    The result follows the pattern of the ``auto-sync`` previews: a
    ``dry_run`` flag and an ``actions`` list of exactly what would be (or,
    from :func:`run_purge`, was) done. Each action is a dict with one
    verb key — ``delete`` (a file), ``delete_tree`` (a directory's
    contents), ``delete_rows`` (one account's rows in a store that keeps
    others), ``vacuum``, ``remove_token`` — and a ``target`` naming the
    entry of ``targets`` it belongs to. ``targets`` carries the detail a
    person wants first: each location, its size, what it holds per
    account, what stays and which flag would remove that.

    In demo mode only demo's own cache and index are in reach; the real
    downloads, state and token are reported as left alone.
    """
    chosen = tuple(name for name in SELECTIONS if name in set(selection))
    unknown = sorted(set(selection) - set(SELECTIONS))
    if unknown:
        raise ValueError(
            f"unknown purge selection: {', '.join(unknown)}. Valid: "
            f"{', '.join(SELECTIONS)}"
        )
    covered = chosen or SELECTIONS
    options = {
        "account": account,
        "quarantined": bool(quarantined),
        "all_accounts": bool(all_accounts),
    }
    targets: list[dict[str, Any]] = []
    for kind in ("cache", "index"):
        if kind not in covered:
            continue
        spec = _STORES[kind]
        if not demo:
            targets.append(_store_target(
                kind, spec["path"](), demo_file=False, options=options,
            ))
        targets.append(_store_target(
            kind, spec["demo_path"](), demo_file=True, options=options,
        ))
    builders: dict[str, Callable[[], dict[str, Any]]] = {
        "downloads": _downloads_target,
        "state": _state_target,
        CONFIG_SELECTION: lambda: _config_target(creds_path),
    }
    for name, build in builders.items():
        if name not in covered:
            continue
        target = build()
        if demo:
            target.update(status="skipped", note=_DEMO_SKIP, actions=[])
            target.pop("error", None)
        targets.append(target)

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
        "targets": targets,
        "actions": _flat_actions(targets),
        "warnings": warnings,
        "notes": [
            "Deleting here removes the copies on this machine. Backups, "
            "filesystem snapshots and file-sync folders may keep earlier "
            "copies, and nothing Worsaga does reaches those.",
        ],
    }
    if summary is not None:
        preview["autosync"] = summary
    return preview


def _flat_actions(targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {**action, "target": target["name"]}
        for target in targets
        for action in target.get("actions", [])
    ]


# ── Carrying it out ───────────────────────────────────────────────


#: Statuses that mean a target was asked for and not dealt with.
_FAILED_STATUSES = frozenset({"failed", "busy", "refused"})


def run_purge(
    preview: dict[str, Any], *, creds_path: str | Path | None = None,
) -> dict[str, Any]:
    """Carry out *preview* and return it, with what actually happened.

    The preview is the one :func:`preview_purge` built for an explicit
    selection; a preview nothing was selected for is refused, because "show
    me everything" must never become "delete everything". Each target
    ends with a ``status``:

    - ``deleted`` — its files are gone;
    - ``purged`` — the selected accounts' rows are gone and the rest of
      the store was kept (``actions`` says which, and whether the file
      was rebuilt afterwards);
    - ``absent`` / ``nothing`` — there was nothing there, or nothing in
      it this purge removes;
    - ``skipped`` — left alone on purpose (demo mode);
    - ``busy``, ``refused``, ``failed`` — not done, with ``error`` saying
      why. Any of these makes the result's ``ok`` False.

    Stores are decided again from the store itself, under the sync lock,
    rather than from the counts the preview was shown with: what matters is
    what is in the file at the moment it is changed. Nothing here
    raises for a file that could not be removed.
    """
    if not preview.get("selected"):
        raise ValueError(
            "nothing was selected to purge: name what to remove (--cache, "
            "--index, --downloads, --state, --all, or --config)"
        )
    options = {
        "account": preview.get("account"),
        "quarantined": bool(preview.get("quarantined")),
        "all_accounts": bool(preview.get("all_accounts")),
    }
    for target in preview["targets"]:
        if target["status"] != "planned":
            continue
        if target["kind"] == "store":
            _purge_store(target, options)
        elif target["kind"] == "tree":
            _purge_tree(target)
        elif target["kind"] == "token":
            _purge_token(target, creds_path, options["account"])
        else:
            _purge_files(target)
    for target in preview["targets"]:
        if target["name"] == "state" and target["status"] in ("deleted", "absent"):
            # The directory too, if it is now empty: Worsaga made it for
            # these records. ``rmdir`` only ever removes an empty one, so
            # a directory that still holds the cache, or anything of
            # anybody's, stays. Last, because by default it is also where
            # the stores were.
            with contextlib.suppress(OSError):
                os.rmdir(target["path"])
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
    failures: list[str] = []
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
            failures.append(f"{action['delete']} could not be deleted: {why}")
    target["actions"] = actions
    if failures:
        done = sum(1 for action in actions if action.get("result") == "deleted")
        target["status"] = "failed"
        target["error"] = failures[0] + (
            f". {done} file(s) beside it had already been removed"
            if done else ". Nothing of it was removed"
        ) + "."
    else:
        target["status"] = "deleted"


def _purge_files(target: dict[str, Any]) -> None:
    """Delete a flat list of files, each on its own."""
    failures = 0
    for action in target["actions"]:
        why = _remove_file(Path(action["delete"]))
        if why is None:
            action["result"] = "deleted"
        else:
            action["result"] = "failed"
            action["error"] = why
            failures += 1
    if failures:
        target["status"] = "failed"
        first = next(a for a in target["actions"] if a["result"] == "failed")
        target["error"] = (
            f"{failures} of {len(target['actions'])} file(s) could not be "
            f"deleted; first: {first['delete']}: {first['error']}."
        )
        return
    target["status"] = "deleted"


def _purge_tree(target: dict[str, Any]) -> None:
    """Empty the downloads directory, then remove it if that leaves it bare.

    Looked at again first: the preview may be minutes old, and what makes a
    directory not Worsaga's to empty can appear in that time.
    """
    top = Path(target["path"])
    fresh = _downloads_target()
    if fresh["status"] != "planned":
        target.update(
            status=fresh["status"], actions=[],
            **({"error": fresh["error"]} if "error" in fresh else {}),
        )
        return
    errors: list[tuple[Path, OSError]] = []
    failed: list[dict[str, str]] = []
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
            # A directory that still has something in it is not a second
            # failure: the file that would not go has already been named.
            if kind != "dir":
                failed.append({"path": str(path), "error": _why(exc)})
    failed.extend(
        {"path": str(path), "error": _why(exc)} for path, exc in errors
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
            f"({removed} were); first: {failed[0]['path']}: "
            f"{failed[0]['error']}."
        )
        return
    action["result"] = "deleted"
    target["status"] = "deleted"
    try:
        os.rmdir(top)
    except OSError:
        # Empty, and still there: it is somebody's working directory, or
        # a mount point. What was in it is gone, which was the request.
        target["note"] = "the empty directory itself was left in place"


def _purge_token(
    target: dict[str, Any], creds_path: str | Path | None,
    account: dict[str, Any] | None,
) -> None:
    """Remove the stored token; ``purge --config`` is ``logout``."""
    result = logout(
        url=(account or {}).get("site") or None, creds_path=creds_path,
    )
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
    target["actions"] = done
    target["logout"] = result
    if result.get("error"):
        target["status"] = "failed"
        target["error"] = result["error"]
    else:
        target["status"] = "deleted" if done else "nothing"


@contextlib.contextmanager
def _sync_locks(
    store: Path, account: dict[str, Any] | None,
) -> Iterator[str | None]:
    """Hold every sync lock beside the cache at *store* while it is purged.

    Yields ``None`` with the locks held, or the reason they could not be
    had — a sync is running — with none held. The lock for the
    configured site is taken whether or not its file exists yet, and so
    is every lock file already there, whichever site it is for: a purge
    may remove the whole file, and no sync of any site should be writing
    into it meanwhile. Releasing removes the lock files, which is also
    how a lock a crashed sync left behind gets cleared.
    """
    paths = set(_sync_lock_files(store))
    site = "" if account is None else str(account.get("site") or "")
    if site:
        paths.add(lock_path(site, store))
    held: list[SyncLock] = []
    busy = None
    for path in sorted(paths):
        lock = SyncLock(site or "worsaga-purge", store, path=path)
        if lock.acquire():
            held.append(lock)
            continue
        busy = (
            f"{lock.busy_message()}. If no Worsaga sync is running, the "
            f"lock at {path} was left by one that crashed: delete that "
            "file and run the purge again"
        )
        break
    if busy is not None:
        for lock in held:
            lock.release()
        held = []
    try:
        yield busy
    finally:
        for lock in held:
            lock.release()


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


def _purge_store(target: dict[str, Any], options: dict[str, Any]) -> None:
    """Purge one store file: the selected accounts' rows, or all of it."""
    spec = _STORES[target["store"]]
    path = Path(target["path"])
    if not spec["locks"]:
        _purge_store_locked(target, options, spec, path)
        return
    with _sync_locks(path, options["account"]) as busy:
        if busy is not None:
            target["status"] = "busy"
            target["error"] = busy + ". Nothing of it was removed."
            target["actions"] = []
            return
        _purge_store_locked(target, options, spec, path)


def _delete_store(target: dict[str, Any], spec: dict[str, Any], path: Path) -> None:
    """Delete a store's database, then what SQLite left beside it."""
    busy = _in_use(path) if _size(path) is not None else None
    if busy is not None:
        target["status"] = "busy"
        target["error"] = f"{path} was not deleted: {busy}."
        target["actions"] = []
        return
    # The sync locks are not in this list on purpose: this process holds
    # them, and releasing them is what removes them.
    files = [
        item for item in _store_files(path, locks=False) if item["exists"]
    ]
    _delete_actions(target, [
        {"delete": item["path"], "what": item["what"],
         "bytes": item["size_bytes"]}
        for item in files
    ])


def _purge_store_locked(
    target: dict[str, Any], options: dict[str, Any],
    spec: dict[str, Any], path: Path,
) -> None:
    if options["all_accounts"] or _size(path) is None:
        _delete_store(target, spec, path)
        return
    unit = spec["unit"]
    done: list[dict[str, Any]] = []
    selected: list[dict[str, Any]] = []
    delete_file = False
    try:
        with spec["open"](path) as store:
            if store.refuses_writes is not None:
                target["status"] = "refused"
                target["error"] = (
                    f"{store.refuses_writes} Nothing in it was touched. "
                    "--all-accounts removes the file whole, whatever it holds."
                )
                target["actions"] = []
                return
            groups = _mark(_groups(store.row_counts()), **options)
            target["contents"] = groups
            target["kept"] = _kept_lines(groups, unit)
            selected = [group for group in groups if group["selected"]]
            remaining = [group for group in groups if not group["selected"]]
            if not remaining:
                delete_file = True
            elif not selected:
                _leave_alone(target, options["account"], groups)
                return
            else:
                for group in selected:
                    action = _row_action(path, group, unit)
                    if group["kind"] == "quarantined":
                        action["rows"] = store.purge_unattributable()
                    else:
                        action["rows"] = store.purge_scope(
                            scope_key(group["site"], group["user_id"])
                        )
                    action["result"] = "deleted"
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
        target["status"] = "busy" if _is_lock_error(exc) else "failed"
        target["error"] = (
            f"{path} could not be changed: {exc}. "
            + ("Another Worsaga process is using it; let it finish and run "
               "the purge again. " if _is_lock_error(exc) else "")
            + (f"The rows of {len(done)} of {len(selected)} selected owners "
               "had already been removed; the rest are as they were."
               if done else "Its rows were left as they were.")
        )
        target["actions"] = done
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
        return
    if delete_file:
        _delete_store(target, spec, path)
        return
    target["actions"] = done
    target["status"] = "purged"
    target["size_bytes_after"] = _size(path) or 0


def _is_lock_error(exc: BaseException) -> bool:
    """Whether *exc* is SQLite saying another connection holds the file."""
    text = str(exc).lower()
    return "database is locked" in text or "database is busy" in text


# ── Logout ────────────────────────────────────────────────────────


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
    behind goes too, since it may hold the token. A token the config file
    says is in the store, when the store cannot be reached, is reported
    as not removed, and the file keeps saying where it is.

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
    and all, with a note saying so.

    The result carries ``revoke_url`` whenever a site is known: removing
    the local copy does not stop the token working, and only the site it
    belongs to can do that.
    """
    owned = _owned_config_path()
    result: dict[str, Any] = {
        "logged_out": False,
        "token_removed": False,
        "config_path": str(owned),
        "site": "",
        "revoke_url": "",
        "remaining": [],
        "removed_from": [],
        "leftovers_removed": [],
        "demo_mode": bool(demo),
    }
    if demo:
        # Demo mode has no credentials, and the real ones are not
        # something a demo command should reach.
        result["note"] = (
            "demo mode uses no credentials, so there is nothing to log out "
            "of. Run 'worsaga logout' without --demo to remove a stored "
            "token"
        )
        return result

    # Which site to revoke it at: the one named now, else the address
    # stored beside the token in the file being read (``setup`` writes
    # the two together), else the one the environment configures.
    external, owned_in_use = _active_credentials(creds_path)
    in_use = external if external is not None else (
        owned if owned_in_use else None
    )
    stored = _read_stored(in_use) if in_use is not None else None
    beside = (stored or {}).get("url")
    site = (
        url
        or (beside if isinstance(beside, str) else "")
        or os.environ.get("WORSAGA_URL", "")
    )
    result["revoke_url"] = token_page_url(site)
    result["site"] = (
        result["revoke_url"][: -len(MOODLE_TOKEN_PAGE)]
        if result["revoke_url"] else ""
    )

    result["remaining"] = _token_sources(creds_path)
    if not _active_credentials(creds_path)[1]:
        # The file being read is not Worsaga's. Worsaga's own is not what
        # a run reads here, and is left exactly as it is.
        shadowed = _holds_token(owned)
        if result["remaining"]:
            result["error"] = _cannot_log_out(
                result["remaining"], shadowed=shadowed, owned=owned,
            )
        else:
            result["logged_out"] = True
            if shadowed:
                result["note"] = _shadowed_note(owned)
        return result

    failures: list[str] = []
    removed_from: list[dict[str, Any]] = result["removed_from"]
    # The credential store first, and the note in the file that points
    # there only once the store no longer holds the token: a note dropped
    # ahead of a failed removal would leave a token nothing can find.
    store_cleared = True
    entry = _store_entry_of(stored)
    pointed = config.points_to_store(stored)
    if pointed and entry is None:
        store_cleared = False
        failures.append(
            f"{owned} keeps its token in the operating system's credential "
            "store but names no site or user id to find it by, so it could "
            "not be removed from there"
        )
    elif entry is not None:
        service, user = credstore.entry_name(*entry)
        status = credstore.status()
        if status.ready:
            failure = None
            removed = False
            try:
                removed = credstore.delete_token(*entry)
            except credstore.CredentialStoreError as exc:
                failure = str(exc)
            if failure is not None:
                store_cleared = False
                failures.append(
                    f"the token could not be removed from "
                    f"{_store_label(status.backend)}: {failure}"
                )
            elif removed:
                removed_from.append({
                    "place": "credential_store",
                    "backend": status.backend,
                    "service": service,
                    "username": user,
                })
        elif pointed:
            store_cleared = False
            failures.append(
                "the token is in the operating system's credential store as "
                f"'{service}' for '{user}', which cannot be reached here "
                f"({status.reason}), so it was not removed. Run 'worsaga "
                "logout' again where the store can be reached, or remove "
                "that entry with your system's credential manager"
            )
    try:
        if config.remove_stored_token(owned, forget_store=store_cleared):
            removed_from.append({"place": "config_file", "path": str(owned)})
    except OSError as exc:
        failures.append(
            f"the token could not be removed from {owned}: {_why(exc)}"
        )
    result["token_removed"] = bool(removed_from)
    for leftover in _temp_leftovers(owned):
        why = _remove_file(leftover)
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
    return result


__all__ = [
    "ALL_SELECTIONS",
    "CONFIG_SELECTION",
    "MOODLE_TOKEN_PAGE",
    "SELECTIONS",
    "autosync_summary",
    "configured_account",
    "downloads_refusal",
    "logout",
    "preview_purge",
    "run_purge",
    "storage_locations",
    "token_page_url",
]
