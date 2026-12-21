"""One sync at a time per origin: an interprocess lock beside the cache.

``worsaga watch`` runs a sync every few minutes. ``worsaga auto-sync``
registers another one with the platform scheduler. A user runs ``worsaga
sync`` by hand while both are installed, and an agent calls ``sync_now``
at the same moment. Nothing in that picture is unusual, and on a large
enrolment two of them overlapping means every course, every forum, and
every gradebook fetched twice concurrently — the exact load spike the rate
coordinator exists to prevent, arriving from a second process where a
per-process limiter cannot see it.

The cache's ``BEGIN IMMEDIATE`` transaction already stops the *writes*
from interleaving, but it does so at the end, after both runs have paid
for the whole fetch. This lock is taken at the start instead, so the
second run finds out before it makes a single request and returns a
structured ``skipped`` result.

Mechanics, deliberately minimal:

- The lock is an ``O_EXCL`` file beside the cache, named for the site so
  two Moodles (or two ``WORSAGA_CACHE_PATH`` values) never block each
  other. Creation is the acquisition — no separate check-then-create race,
  and ``O_EXCL`` is the sole arbiter of who owns it.
- The key is deliberately the **origin**, not the per-account scope every
  other local store is keyed by (:mod:`worsaga.principal`). Two reasons,
  and they point the same way. It must be knowable *before* the first
  request, and an account is not: identity is verified by the first fetch,
  which is the thing this lock is taken to prevent duplicating. And what
  it protects is somebody else's server, not one account's data from
  another's — two accounts syncing one Moodle at once is exactly the
  double load the lock exists to stop, whoever they belong to. So they
  take turns. The lock file holds no course data and no identity beyond
  the origin, so sharing one leaks nothing between them.
- It holds the owning process id, the time it was taken, and a random
  **ownership token**. Nothing deletes a lock file whose token is not its
  own: a process that was displaced (its lock judged stale and recovered
  by somebody else) must never go on to delete its successor's lock, which
  is how two syncs end up running at once. Nor is anything deleted that
  is not a lock record at all, however old: overrides can give a lock's
  name to somebody's file, and then the lock cannot be had until it is
  moved.
- **Staleness** is judged from liveness first and time second. Where the
  standard library can answer safely — ``os.kill(pid, 0)`` on POSIX, which
  signals nothing and merely reports whether the pid exists — a *live*
  owner keeps its lock however long its sync takes, and a *dead* one loses
  it immediately. On Windows there is no equivalent (``os.kill`` there
  *terminates* the target) and Worsaga takes no dependency on ``psutil``,
  so a Windows lock is only ever recovered on age: :data:`LOCK_TTL_SECONDS`
  since the owner was last heard from. Long syncs stay heard-from through
  :meth:`SyncLock.touch`, which the collection phase calls at each
  category boundary. The known cost of the POSIX rule is pid reuse: a
  recycled pid can keep a dead lock alive. Two hours of a genuinely
  crashed sync is the price, and it is bounded on the platform where
  liveness cannot be checked at all.
- Release deletes the file in a ``finally``, after checking the token. A
  process killed between acquire and release leaves the file behind; the
  liveness check (POSIX) or the TTL (Windows) is what cleans it up.
- A lock file that **cannot be created** — the directory is missing and
  cannot be made, or is read-only — is handled by who is asking. A sync a
  person started warns and runs unlocked, exactly as Worsaga did before
  the lock existed. A run nobody is watching (a ``watch`` cycle, the
  scheduled auto-sync) is skipped with ``skipped_reason``
  ``lock_unavailable`` instead: the directory is just as broken on the
  next cycle and for the other unattended process, so "run unlocked"
  there means overlapping on every cycle, which is what the lock is for.

The lock guards *this machine*. Two machines syncing the same account into
their own caches are independent by design.
"""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import secrets
import stat
import time
from hashlib import sha256
from pathlib import Path
from typing import Any

from worsaga.secureio import (
    PRIVATE_FILE_MODE,
    ensure_private_dir,
    open_new_private_file,
)

logger = logging.getLogger(__name__)

#: How long since the owner was last heard from before a lock is assumed
#: abandoned. Only consulted where process liveness cannot be checked
#: (Windows), so it is set well past any plausible sync: a first sync of a
#: very large enrolment over a slow link is the case that must never have
#: its lock stolen out from under it.
LOCK_TTL_SECONDS = 2 * 60 * 60


def lock_path(site: str, cache_path: str | Path) -> Path:
    """Return the lock file for *site* beside *cache_path*.

    Keyed by both: the cache path decides which store is being written,
    and the site digest keeps two accounts sharing one directory from
    blocking each other. The digest (not the URL) keeps the site out of a
    filename that other local users can list.
    """
    cache = Path(cache_path)
    digest = sha256(str(site).encode("utf-8")).hexdigest()[:16]
    return cache.with_name(f"{cache.name}.sync-{digest}.lock")


def _now() -> int:
    return int(time.time())


def _process_liveness_is_knowable() -> bool:
    """Whether this platform can be asked if a pid is running, safely."""
    return os.name == "posix"


def _process_is_gone(pid: int) -> bool:
    """Return True only when *pid* is provably not running.

    Conservative on purpose: "cannot tell" is never "gone", because
    deleting a live process's lock is how two syncs end up running
    together. Windows always answers "cannot tell" — see the module
    docstring.
    """
    if pid <= 0:
        return True
    if not _process_liveness_is_knowable():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        # The process exists and belongs to somebody else.
        return False
    except OSError as exc:
        return exc.errno == errno.ESRCH
    return False


#: Why :meth:`SyncLock.acquire` returned False, as reported in a skipped
#: sync's ``skipped_reason``.
SKIPPED_BUSY = "sync_in_progress"
SKIPPED_UNAVAILABLE = "lock_unavailable"

#: The keys a lock record is written with (:meth:`SyncLock._create`),
#: every one of them and no other. Every release has written these.
_RECORD_KEYS = frozenset({"pid", "started_at", "site", "token"})

#: Far more than a lock record ever holds. A bigger file under a lock's
#: name is something else, and is not read further.
_RECORD_MAX_BYTES = 4096

#: What is said of a file under a lock's name that is not a lock record.
_STRANGER = "it is not a lock Worsaga made, so it was left where it is"


def _is_record(record: object) -> bool:
    """Whether *record* is a lock record, as :meth:`SyncLock._create` writes one."""
    if not isinstance(record, dict) or set(record) != _RECORD_KEYS:
        return False
    return (
        all(
            isinstance(record[key], int) and not isinstance(record[key], bool)
            for key in ("pid", "started_at")
        )
        and isinstance(record["site"], str)
        and isinstance(record["token"], str)
    )


class SyncLock:
    """An exclusive, interprocess lock over one site's sync.

    Also usable for any other short critical section that has to hold
    across processes: pass *path* to place the lock file yourself and
    *ttl_seconds* to set how long an unattended one may sit before it is
    treated as abandoned (see :mod:`worsaga.syncstate`).

    *required* decides what happens when the lock file cannot be created
    at all — a lock directory that is missing and cannot be made, is
    read-only, or is not a directory. By default that is a warning and the
    caller runs unlocked:
    a person who typed ``worsaga sync`` should not be stopped by a broken
    directory, and one extra sync started by hand is not the load this
    lock exists to prevent. ``required=True`` is for runs nobody is
    watching. There the broken directory is the same on every cycle, so
    "run unlocked" means a watch loop and a scheduled sync overlapping
    every time with nothing to stop them; :meth:`acquire` returns False
    instead and :attr:`skipped_reason` says why.
    """

    def __init__(
        self,
        site: str,
        cache_path: str | Path,
        *,
        path: str | Path | None = None,
        ttl_seconds: int | None = None,
        required: bool = False,
    ):
        self.site = str(site)
        self.path = Path(path) if path else lock_path(site, cache_path)
        self.ttl_seconds = (
            LOCK_TTL_SECONDS if ttl_seconds is None else int(ttl_seconds)
        )
        self.required = bool(required)
        self.holder: dict[str, Any] | None = None
        #: Why :meth:`acquire` last returned False: :data:`SKIPPED_BUSY`,
        #: :data:`SKIPPED_UNAVAILABLE`, or ``None`` when it has not.
        self.skipped_reason: str | None = None
        #: Proof of ownership. Nothing deletes a lock file carrying
        #: somebody else's token, so a process whose lock was recovered
        #: cannot delete the lock of whoever recovered it.
        self._token = secrets.token_hex(8)
        self._held = False
        self._unlocked = False
        self._create_error: OSError | None = None
        #: The lock is unavailable because an abandoned one is in the way
        #: and could not be removed, rather than because none can be made.
        self._abandoned_in_the_way = False
        #: The lock is unavailable because a file that is not a lock record
        #: has its name, and is left where it is (:meth:`_read_holder`).
        self._stranger_in_the_way = False

    @property
    def held(self) -> bool:
        return self._held

    def acquire(self) -> bool:
        """Take the lock, recovering a stale one; False when it is not had.

        False means one of two things, told apart by
        :attr:`skipped_reason`. The lock is busy: :attr:`holder` describes
        the process that owns it (as far as its lock file can be read), so
        the caller can say who is already syncing instead of just
        refusing. Or the lock file could not be created and this lock is
        *required*; :meth:`skip_message` words either one.

        Recovery never decides ownership — ``O_EXCL`` creation does. A
        stale file is removed (once, by whoever gets there first) and then
        every contender races to create; exactly one wins and the rest see
        ``FileExistsError`` and report a busy lock.

        An abandoned lock that cannot be removed is not a busy lock. No
        sync is running, and reporting one would have every run skipped
        for as long as the file stays, each blaming a process that does
        not exist. It is a lock that cannot be had, and is handled like
        one that cannot be created. So is a file under the lock's name
        that is not a lock record (:meth:`_read_holder`), once it is old
        enough to be no lock part-way through being written: it is never
        removed, however old, since overrides can give one name to a lock
        and to somebody's file, and its age says nothing about whose it
        is.
        """
        self.skipped_reason = None
        self._abandoned_in_the_way = False
        self._stranger_in_the_way = False
        outcome = self._create()
        if outcome != "exists":
            return self._settle(outcome)

        holder = self._read_holder()
        if not holder.get("whole") and not self._is_stale(holder):
            self.holder = holder
            return self._busy()
        if holder.get("stranger"):
            return self._settle(self._leave_stranger())

        logger.info(
            "Recovering an abandoned sync lock at %s (%s).",
            self.path, self._describe(holder),
        )
        removal = self._remove_abandoned(holder)
        if removal == "unavailable":
            return self._settle(removal)
        if removal == "replaced":
            self.holder = self._read_holder() or holder
            return self._busy()

        outcome = self._create()
        if outcome != "exists":
            return self._settle(outcome)
        # Somebody else won the race for the freed lock. That is a busy
        # lock, not an error.
        self.holder = self._read_holder()
        return self._busy()

    def release(self) -> None:
        """Delete the lock file, if it is still ours.

        A lock carrying a different token belongs to a process that
        recovered ours after judging it abandoned. Deleting it would hand
        a third process a lock the second one still believes it holds, so
        it is left alone and the situation is logged.
        """
        if self._unlocked:
            self._unlocked = False
            return
        if not self._held:
            return
        self._held = False
        current = self._read_holder()
        if not current:
            return
        if current.get("token") != self._token:
            logger.warning(
                "The sync lock at %s is no longer ours (%s); leaving it in "
                "place. This run was judged abandoned while it was still "
                "working.",
                self.path, self._describe(current),
            )
            return
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning(
                "could not remove the sync lock at %s: %s. The next sync "
                "recovers it once this process exits.",
                self.path, exc,
            )

    def touch(self) -> None:
        """Say the owner is still working, for platforms that judge on age.

        Called at each collection-phase boundary. Cheap (one ``utime``),
        best effort, and a no-op when the lock is not held.
        """
        if not self._held:
            return
        try:
            os.utime(self.path, None)
        except OSError as exc:
            logger.debug("could not refresh the sync lock timestamp: %s", exc)

    def _busy(self) -> bool:
        self.skipped_reason = SKIPPED_BUSY
        return False

    def _settle(self, outcome: str) -> bool:
        """Record the result of a create attempt that was not ``exists``."""
        if outcome == "created":
            self._held = True
            return True
        # "unavailable": the lock file could not be created at all, an
        # abandoned one could not be cleared out of its way, or something
        # that is not a lock has its name.
        if self._stranger_in_the_way:
            what = "take the sync lock"
            why = _STRANGER
        else:
            what = (
                "remove the abandoned sync lock" if self._abandoned_in_the_way
                else "create the sync lock"
            )
            why = self._error_text()
        if self.required:
            logger.warning(
                "could not %s at %s: %s. Not running without it.",
                what, self.path, why,
            )
            self.skipped_reason = SKIPPED_UNAVAILABLE
            return False
        # A directory that cannot be created or written is not a reason
        # to refuse a sync somebody asked for; log it and run unlocked,
        # exactly as Worsaga did before the lock existed.
        logger.warning(
            "could not %s at %s: %s. Running without it.",
            what, self.path, why,
        )
        self._unlocked = True
        return True

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.release()
        return False

    def busy_message(self) -> str:
        """Return the one-line reason a busy lock could not be taken."""
        return (
            "another Worsaga sync is already running for this site "
            f"({self._describe(self.holder)}); this run was skipped so the "
            "two do not fetch everything twice"
        )

    def unavailable_message(self) -> str:
        """Return the one-line reason a required lock could not be had.

        Names the directory and the error, because those are the two
        things the person reading it can do something about, and says what
        still works in the meantime — no more than that. The lock sits
        beside the cache, so the trouble that stops the lock being made
        may well stop the cache being written too; a sync started by hand
        gets past the missing lock, not past that.
        """
        if self._stranger_in_the_way:
            problem = (
                f"{self.path.name} in {self.path.parent} has the sync lock's "
                f"name, but {_STRANGER}"
            )
            remedy = (
                "Unattended syncs resume once it is moved out of the way, "
                "or deleted if it is a damaged lock"
            )
        elif self._abandoned_in_the_way:
            problem = (
                f"a sync lock left in {self.path.parent} by a sync that is "
                f"no longer running could not be removed "
                f"({self._error_text()})"
            )
            remedy = (
                f"Unattended syncs resume once {self.path.name} there can "
                "be deleted"
            )
        else:
            problem = (
                f"the sync lock could not be created in {self.path.parent} "
                f"({self._error_text()})"
            )
            remedy = (
                "Unattended syncs resume once that directory exists and "
                "can be written to"
            )
        return (
            f"{problem}, so this unattended run was skipped rather than "
            f"risk overlapping another sync. {remedy}. A 'worsaga sync' you "
            "start yourself does not wait for the lock: it warns and runs "
            "without it, provided the cache in that directory can still be "
            "written"
        )

    def skip_message(self) -> str:
        """Return the reason :meth:`acquire` returned False, either kind."""
        if self.skipped_reason == SKIPPED_UNAVAILABLE:
            return self.unavailable_message()
        return self.busy_message()

    # ── internals ──────────────────────────────────────────────────

    def _error_text(self) -> str:
        """Why the lock file could not be created, without its path.

        ``str()`` of an ``OSError`` repeats the file name, which every
        message here already gives; the system's own wording is the part
        worth reading.
        """
        error = self._create_error
        if error is None:
            return "unknown error"
        return error.strerror or str(error)

    def _create(self) -> str:
        """Try to create the lock. ``created`` / ``exists`` / ``unavailable``."""
        payload = json.dumps({
            "pid": os.getpid(),
            "started_at": _now(),
            "site": self.site,
            "token": self._token,
        }, sort_keys=True) + "\n"
        try:
            # On its own, so that a FileExistsError here is not read as
            # "the lock exists": it means the directory's path is taken
            # by something that is not a directory, and reporting that as
            # another sync running would have every run skipped, for
            # good, with nothing running at all.
            ensure_private_dir(self.path.parent)
        except OSError as exc:
            return self._unavailable(exc)
        try:
            fd = open_new_private_file(self.path, mode=PRIVATE_FILE_MODE)
        except FileExistsError:
            return "exists"
        except PermissionError as exc:
            # Windows refuses the exclusive create of an existing folder as
            # access denied, where POSIX says something is there. Told
            # apart here, so the folder is judged as POSIX has it judged
            # (:meth:`_read_holder`) and said to be in the way, not taken
            # for a directory that cannot be written.
            try:
                mode = os.lstat(self.path).st_mode
            except OSError:
                mode = None
            if mode is not None and not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                return "exists"
            return self._unavailable(exc)
        except OSError as exc:
            return self._unavailable(exc)
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except OSError as exc:
            # Not taken over by a file object, so still this one's to close.
            with contextlib.suppress(OSError):
                os.close(fd)
            return self._withdraw(exc)
        try:
            with handle:
                handle.write(payload)
        except OSError as exc:
            return self._withdraw(exc)
        return "created"

    def _withdraw(self, exc: OSError) -> str:
        """Remove the lock file just created and not written; unavailable.

        A record that names no owner and no token is not a lock this
        process holds. :meth:`release` would not remove a file without its
        token, nothing could tell that the owner had gone, and everything
        that wanted the lock was turned away as busy until it aged out.
        The file was created a moment ago by exclusive creation, so it is
        this process's to remove; left in place, the same age rule clears
        it in the end.
        """
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError as unlink_exc:
            logger.warning(
                "could not remove the unwritten sync lock at %s: %s. Syncs "
                "of this site are skipped as busy until it is older than "
                "%s seconds.",
                self.path, unlink_exc, self.ttl_seconds,
            )
        return self._unavailable(exc)

    def _unavailable(self, exc: OSError) -> str:
        """Note why the lock file cannot be created; see :meth:`_settle`."""
        self._create_error = exc
        self.holder = None
        return "unavailable"

    def _remove_abandoned(self, holder: dict[str, Any]) -> str:
        """Delete the abandoned lock described by *holder*.

        ``removed`` (or already gone), ``replaced`` when somebody else has
        taken the lock since it was judged, ``unavailable`` when the file
        is still the abandoned one and the filesystem will not let it go.
        The last two used to be one answer, and every caller read it as a
        sync in progress.

        Re-reads immediately before unlinking and only proceeds while the
        file is still the one that was judged abandoned. Without that,
        two contenders can both unlink — the second deleting the fresh
        lock the first has just created — and both end up believing they
        own it.
        """
        current = self._read_holder()
        if not current:
            if not self.path.is_symlink():
                return "removed"  # somebody else already cleared it
            # A link whose target is missing reads as "no file", but where
            # exclusive creation does not follow links it still holds the
            # name. It is nobody's lock, and leads to nothing anybody
            # keeps; remove the link itself.
        elif current.get("stranger"):
            # Something else since it was judged: never anybody's to remove.
            return self._leave_stranger()
        elif current.get("token") != holder.get("token"):
            return "replaced"  # not ours to remove
        try:
            self.path.unlink()
        except FileNotFoundError:
            return "removed"
        except OSError as exc:
            self._abandoned_in_the_way = True
            return self._unavailable(exc)
        return "removed"

    def _leave_stranger(self) -> str:
        """Leave a file that is not a lock record where it is; unavailable."""
        self._stranger_in_the_way = True
        self.holder = None
        return "unavailable"

    def _read_holder(self) -> dict[str, Any]:
        """Return the lock file's record; ``{}`` only when there is no file.

        Anything but a lock record (:func:`_is_record`) is marked
        ``unreadable`` and judged by the file's age, since it names no
        owner and no time. One that holds nothing at all is what a
        process stopped between making its lock and writing it leaves,
        and goes once it is abandoned. One that holds anything else is a
        ``stranger`` too, and is never removed (:meth:`acquire`):
        overrides can give a lock's name to somebody's file. Read whole
        and not a record (``whole``), it is not a lock part-way through
        being written either, which reads as part of one.
        """
        try:
            mode = os.lstat(self.path).st_mode
        except FileNotFoundError:
            return {}
        except OSError:
            mode = None
        if mode is not None and not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
            # A folder (or a device, a pipe) is never a lock part-way
            # through being written. POSIX refuses the exclusive create of
            # an existing folder as EEXIST, which made one read as a lock
            # somebody held; Windows refuses it as access denied. Either
            # way the lock cannot be had, and the thing is left alone.
            return {
                "unreadable": True, "stranger": True, "whole": True,
                "mtime": self._mtime(),
            }
        try:
            with open(self.path, "rb") as handle:
                data = handle.read(_RECORD_MAX_BYTES + 1)
        except FileNotFoundError:
            return {}
        except OSError:
            return {"unreadable": True, "stranger": True, "mtime": self._mtime()}
        if len(data) > _RECORD_MAX_BYTES:
            # Asked before whether it is blank: only the first bytes were
            # read, and a file bigger than any record holds more than a
            # stopped writer could have left, whatever those bytes are.
            return {
                "unreadable": True, "stranger": True, "whole": True,
                "mtime": self._mtime(),
            }
        if not data.strip(b" \t\r\n\0"):
            return {"unreadable": True, "mtime": self._mtime()}
        try:
            record = json.loads(data.decode("utf-8"))
        except ValueError:
            return {
                "unreadable": True, "stranger": True, "mtime": self._mtime(),
            }
        if isinstance(record, dict) and _is_record(record):
            return record
        return {
            "unreadable": True, "stranger": True, "whole": True,
            "mtime": self._mtime(),
        }

    def _mtime(self) -> int:
        try:
            return int(self.path.stat().st_mtime)
        except OSError:
            return 0

    def _last_alive(self, holder: dict[str, Any]) -> int:
        """When the owner was last known to be working.

        The later of the recorded start time and the file's modification
        time, so :meth:`touch` genuinely extends the life of a long sync
        rather than leaving it judged on when it began.
        """
        try:
            started = int(holder.get("started_at") or 0)
        except (TypeError, ValueError):
            started = 0
        return max(started, self._mtime())

    def _is_stale(self, holder: dict[str, Any]) -> bool:
        if not holder:
            # The file vanished between the failed create and the read.
            return True
        try:
            pid = int(holder.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid > 0:
            if _process_is_gone(pid):
                # Provably dead: no waiting, whatever the clock says.
                return True
            if _process_liveness_is_knowable():
                # Provably alive. A first sync of a huge enrolment over a
                # slow link may legitimately run for hours; its lock is
                # not up for grabs while it is still running.
                return False
        # Liveness cannot be established (Windows, or no usable pid), so
        # age is all there is to go on.
        last_alive = self._last_alive(holder)
        if not last_alive:
            # Undatable and unprobeable: nothing can ever judge it, so
            # treat it as abandoned rather than blocking forever.
            return True
        return _now() - last_alive > self.ttl_seconds

    def _describe(self, holder: dict[str, Any] | None) -> str:
        if not holder:
            return "owner unknown"
        if holder.get("unreadable"):
            return "unreadable lock file"
        pid = holder.get("pid")
        last_alive = self._last_alive(holder)
        age = max(0, _now() - last_alive) if last_alive else 0
        parts = []
        if pid:
            parts.append(f"pid {pid}")
        if last_alive:
            parts.append(f"active {age}s ago")
        return ", ".join(parts) or "owner unknown"


__all__ = [
    "LOCK_TTL_SECONDS",
    "SKIPPED_BUSY",
    "SKIPPED_UNAVAILABLE",
    "SyncLock",
    "lock_path",
]
