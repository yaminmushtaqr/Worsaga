"""Per-site sync outcome history, and the credential circuit breaker.

A sync that fails is only interesting the first time. A sync that has
failed the same way for two days because the token was revoked is a
different thing entirely: nothing it does next will work, and every
unattended attempt is a pointless request against someone else's server —
often an authentication failure, which is exactly the kind a site's
security monitoring counts.

So each run records its outcome here:

- ``success`` / ``partial`` — the failure streak resets and any open
  circuit closes. **Any** successful sync closes it and nothing else
  does. Unattended runs are refused while it is open, so in practice that
  sync is a manual ``worsaga sync`` — the documented way back.
- ``failed`` — the streak grows and the failure is filed under one of five
  coarse classes (``auth``, ``network``, ``rate_limited``,
  ``service_disabled``, ``other``). A failure never *closes* the circuit:
  while it is open, a failure of a class that does not open one leaves it
  open and leaves the recorded class alone. A timeout says nothing about
  whether a rejected token has been fixed. A failure of the *other*
  class that opens one does replace the recorded class: the circuit stays
  open, and the latest reason to stay away is the one worth reporting.
- ``skipped`` — the run did not go: another process held the sync lock,
  or an unattended run could not create it at all. Neither a success nor
  a failure: the counters are left exactly as they were. The reason is
  kept (``skipped_reason``) until the next run that does go, because a
  scheduled sync has nobody to tell at the time and ``worsaga auto-sync
  status`` is where a person will look. It is also the one outcome that
  is not worth a risk to record: when another process is in the middle
  of writing this file, a skip is dropped rather than written around it.

Two of those classes open the **circuit**: unattended runs (watch cycles,
the scheduled auto-sync) then stop before touching the network and say
what the situation is. Foreground runs always attempt, because they are
the reset path — a user who has just fixed their token must be able to
prove it.

- ``auth`` — the credentials were rejected. The circuit opens on the
  **first** such sync, with no threshold: one rejection is almost always a
  revoked or expired token, retrying changes nothing until the user fixes
  it, and a run of failed authentications is exactly what a site's security
  monitoring counts. Waiting for a third one would only produce two more of
  them.
- ``service_disabled`` — the site does not offer web-service access at
  all. It opens the circuit for the opposite reason to ``auth``: not
  because it needs attention, but because there is none to give. Nothing
  the user does will change the answer, so a scheduled job that keeps
  asking is load nobody asked for. A manual sync is *not* the way out of
  this one; only the institution enabling the service is.

Everything else — a network outage, a rate limit — is temporary, and
retrying it is the right behaviour.

Because the two circuits call for different things, the explanation is
per-class (:data:`CIRCUIT_REMEDIES`, rendered by :func:`circuit_message`)
rather than one string: telling somebody to fix credentials that were
never rejected is worse than saying nothing.

**Keyed by origin, not by account.** Everything else Worsaga stores
locally is keyed per (origin, account) — see :mod:`worsaga.principal` —
and this is the one deliberate exception, for the same reason the sync
lock is: an unattended run consults the circuit *before* it makes a
request, so before any identity has been verified. It costs nothing in
practice. There is one scheduler registration per machine, bound to one
account, so the unattended runs this governs are single-account by
construction; and a foreground run ignores the circuit entirely, which is
what makes a manual sync the way back. A key written by an older Worsaga
under an uncanonicalised URL is simply never read again — a forgotten
failure count, which this module already treats as the recoverable
direction.

The state lives in one small owner-only JSON file in
:func:`worsaga.config.default_state_dir` (``WORSAGA_STATE_DIR`` relocates
it). Losing it costs a forgotten failure count and nothing else, and
every field is coerced on the way in — a hand-edited
``"consecutive_failures": "lots"`` must not crash an unattended run at
three in the morning. A file that is there and cannot be read, or is not
this record at all, is different: a reader takes it for "no history",
but nothing can be recorded in it either, so a rejected token would never
open the circuit. Unattended runs stop on it until it is fixed or
removed (:func:`state_problem`); a run somebody started goes ahead and
says the record is not kept.

Updates are read-modify-write over the whole file, which two processes can
lose to each other: a run skipped because another sync held the lock
writes its outcome *outside* that lock, and could otherwise resurrect a
circuit the other run had just cleared. So a short-lived file lock (plus a
process-local mutex) serialises the mutation, and the read happens inside
it so the merge is against current bytes. Nothing is written without that
lock while another process holds it. A run that went waits for it for up
to two seconds, far longer than anybody holds it. If it still cannot
have it, the holder is stuck, and writing anyway is what let a stalled
writer's stale snapshot land on top of a rejected token: the record is
left as the holder leaves it, and the outcome that was not written is
logged as a warning. That costs at most one more attempt by an unattended
run, which records its own outcome; it never costs a command its exit
status. A skipped run asks for the lock once, and gives its write up
when it cannot have it. Where no lock file can be made at all, nobody
holds one, and everybody writes; a skip then still gives its write up
if the file changed after it read it.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import stat
import threading
import time
import urllib.error
from pathlib import Path
from typing import Any

from worsaga.cache import _refuse_a_path_through_a_file
from worsaga.client import (
    DownloadError,
    MoodleRateLimitedError,
    MoodleRequestError,
    is_auth_error,
    is_service_disabled_error,
)
from worsaga.config import default_state_dir
from worsaga.secureio import write_private_file
from worsaga.synclock import SKIPPED_BUSY, SKIPPED_UNAVAILABLE, SyncLock

logger = logging.getLogger(__name__)

#: On-disk format version.
SYNC_STATE_VERSION = 1

#: The complete outcome vocabulary. ``skipped`` is not a sync result so
#: much as the absence of one — another process was already syncing.
OUTCOMES = ("success", "partial", "failed", "skipped")

#: Coarse failure classes. Deliberately few: enough to decide whether to
#: keep trying, not so many that the decision needs a lookup table.
FAILURE_CLASSES = (
    "auth", "network", "rate_limited", "service_disabled", "other",
)

#: Why a run can be ``skipped``; anything else read from disk is dropped.
SKIPPED_REASONS = (SKIPPED_BUSY, SKIPPED_UNAVAILABLE)

#: The classes that stop unattended runs. Everything else is temporary by
#: nature and worth retrying on the next cycle. ``service_disabled`` is
#: here for the opposite reason to ``auth``: not because it needs
#: attention, but because it will not change on its own, and a scheduled
#: job that keeps asking a site that has switched web services off is
#: load nobody asked for.
CIRCUIT_CLASSES = frozenset({"auth", "service_disabled"})

#: What to tell a user whose circuit is open, per class. A single
#: "fix credentials" line was fine while auth was the only way to get
#: here; it is actively misleading for a site that never offered web
#: services in the first place.
CIRCUIT_REMEDIES = {
    "auth": "circuit open: fix credentials then run 'worsaga sync' manually",
    "service_disabled": (
        "circuit open: this site has not enabled web-service access, so "
        "unattended syncing has stopped"
    ),
}

#: The historical single-string remedy, kept as the default for a class
#: that has no wording of its own.
CIRCUIT_REMEDY = CIRCUIT_REMEDIES["auth"]

#: Why the circuit is open, for a class whose remedy does not already say.
#: Stated apart from the count on purpose. The count is of failed syncs,
#: of any kind, since the last one that worked; the circuit stays open
#: through a timeout, so "two authentication failures" was said of one
#: rejected token and one evening without a network.
_CIRCUIT_REASON = {
    "auth": "Moodle rejected the credentials",
}


def classify_failure(exc: BaseException | None) -> str:
    """Return the coarse failure class for *exc*.

    ``rate_limited`` and ``auth`` are checked before the generic
    server-answer and transport cases, because both are subclasses of
    something broader and both change what the user should do next.
    """
    if exc is None:
        return "other"
    if isinstance(exc, MoodleRateLimitedError):
        return "rate_limited"
    if isinstance(exc, DownloadError):
        if exc.code == "rate_limited":
            return "rate_limited"
        if exc.code in ("auth", "network"):
            return exc.code
        return "other"
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in (401, 403):
            return "auth"
        if exc.code in (429, 503):
            return "rate_limited"
        return "network"
    if isinstance(exc, MoodleRequestError):
        if is_service_disabled_error(exc):
            return "service_disabled"
        return "auth" if is_auth_error(exc) else "other"
    if isinstance(exc, urllib.error.URLError):
        return "network"
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return "network"
    if is_auth_error(exc):
        return "auth"
    if isinstance(exc, OSError):
        return "network"
    return "other"


def worst_failure_class(classes: list[str]) -> str:
    """Return the class that should represent a run that failed several ways.

    Ordered by how much a user can do about it: a site that offers no
    web services at all is the end of the story and outranks everything,
    a rejected token is worth surfacing over a flaky network, and both
    over an unclassified error.
    """
    for candidate in ("service_disabled", "auth", "rate_limited", "network"):
        if candidate in classes:
            return candidate
    return "other"


#: How long a state-file lock may sit before it is assumed abandoned. The
#: critical section is a read, a dict update, and a write — milliseconds —
#: so anything older than this is a crashed process, not a slow one.
STATE_LOCK_TTL_SECONDS = 60

#: Attempts a run that went makes to take the state lock before it gives
#: up and leaves the record as it is: about two seconds, against a
#: critical section of milliseconds. Past that the holder is stuck or
#: dead (on Windows a dead holder's lock is only cleared by age, after
#: :data:`STATE_LOCK_TTL_SECONDS`), and a write made around it could be
#: overwritten by the holder's own as soon as it resumed.
_LOCK_ATTEMPTS = 200
_LOCK_RETRY_SECONDS = 0.01

#: Serialises mutations inside this process. The file lock covers other
#: processes; this covers the fan-out threads and the watch loop, which
#: the file lock alone would not (a second attempt from the same process
#: would simply see its own lock file).
_process_lock = threading.Lock()


def sync_state_path() -> Path:
    """Path of the per-site sync outcome record."""
    return default_state_dir() / "syncstate.json"


def state_lock_path(path: Path | None = None) -> Path:
    """Path of the short-lived lock guarding state mutations.

    Beside the state file it guards, *path* when given: a writer of
    another file waiting on the default file's lock was held up, and
    then not written, by a process that was never writing its file.
    """
    return (path or sync_state_path()).with_name("syncstate.lock")


class _Unreadable(Exception):
    """The state file is there, and what it records could not be had."""


#: What is wrong with a state file the private writer will not write.
_NOT_WRITTEN_THROUGH = (
    "is a symbolic link, or something else that is not a regular file, "
    "which the sync state is never written through"
)


def _load_sites(path: Path) -> dict[str, Any]:
    """Return every site's recorded state, ``{}`` when nothing is recorded.

    Nothing is recorded when there is no file, or a file holding nothing
    at all. One that could not be read, or that is not the record this
    writes, raises :class:`_Unreadable` saying which: what it holds is
    not known, which is not the same as there being nothing. So does a
    path that runs through a file instead of a folder, where nothing can
    ever be recorded, and whatever the private writer will not write
    over, a symbolic link above all: a reader would follow one to a good
    record, or to nothing, and the writer refuses it either way.

    That is looked at before anything is opened. Opening a pipe waits for
    a writer that may never come, so an unattended run would hang where it
    should have paused, and a link leads wherever it was pointed.
    """
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        # A folder not made yet, or one whose name a file has taken:
        # POSIX tells the two apart and Windows does not, so they are
        # told apart here, the same way on both.
        try:
            _refuse_a_path_through_a_file(path)
        except OSError as exc:
            reason = getattr(exc, "strerror", None) or str(exc)
            raise _Unreadable(f"could not be read ({reason})") from None
        return {}
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        raise _Unreadable(f"could not be read ({reason})") from None
    if not stat.S_ISREG(info.st_mode):
        raise _Unreadable(_NOT_WRITTEN_THROUGH)
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        # Removed since it was looked at: nothing is recorded now.
        return {}
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        raise _Unreadable(f"could not be read ({reason})") from None
    if not text.strip():
        return {}
    try:
        state = json.loads(text)
    except ValueError:
        raise _Unreadable("could not be read as JSON") from None
    # Every record this has written names its sites, none or many. One
    # that does not is somebody else's, or a hand edit gone wrong, and
    # taking it for an empty record would have the next update write
    # over whatever it does hold.
    sites = state.get("sites") if isinstance(state, dict) else None
    if not isinstance(sites, dict):
        raise _Unreadable("does not hold a record of sites")
    return sites


#: What to do about a state file that is there and cannot be used.
STATE_REMEDY = (
    "Fix or delete that file, or run 'worsaga purge --state --yes', to "
    "start the record again"
)


def state_problem(path: Path | None = None) -> str | None:
    """Say what is wrong with the state file, or None when it can be used.

    None when there is no file, one holding nothing at all, or the record
    this module writes. Otherwise the file and what is wrong with it. A
    reader takes such a file for a closed circuit, and nothing can be
    recorded in it (:func:`_update_site`), so a token the site has just
    rejected would never open one: an unattended run stops on this
    rather than go back with it every time (:func:`worsaga.sync.run_sync`).

    So does whatever the private writer will not write over, a symbolic
    link above all, which is looked at and never opened (:func:`_load_sites`).
    """
    destination = path or sync_state_path()
    try:
        _load_sites(destination)
    except _Unreadable as unread:
        return f"the sync state file {destination} {unread}"
    return None


def _read_all(path: Path | None = None) -> dict[str, Any]:
    """Return every site's recorded state; ``{}`` when none can be read.

    For a reader, which takes what cannot be read for nothing recorded:
    a circuit that cannot be read is closed, the direction that costs one
    sync attempt at worst. An update does not (:func:`_update_site`).
    """
    try:
        return _load_sites(path or sync_state_path())
    except _Unreadable:
        return {}


def _file_bytes(path: Path) -> bytes | None:
    """Return the state file's bytes, or None when it cannot be read.

    Only a regular file's, looked at first, for the reason
    :func:`_load_sites` gives.
    """
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        return path.read_bytes()
    except OSError:
        return None


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: a JSON number too large for a float reads back
        # as infinity, which int() refuses in a way of its own.
        return None


def _normalise(entry: Any) -> dict[str, Any]:
    """Return *entry* with every field coerced to a usable shape.

    This file is plain JSON in a directory the user owns, so it will
    occasionally be hand-edited, truncated, or written by a future
    version. Nothing read from it may reach ``int()`` or a format string
    unchecked: an unattended watch loop that crashes on a corrupt counter
    is worse than one that forgets the counter.

    Unusable fields are dropped rather than guessed at, and a dropped
    ``failure_class`` closes the circuit — the recoverable direction,
    since the worst case is one sync attempt that did not need to happen.
    """
    if not isinstance(entry, dict):
        return {}
    clean: dict[str, Any] = {}

    outcome = entry.get("last_outcome")
    if isinstance(outcome, str) and outcome in OUTCOMES:
        clean["last_outcome"] = outcome

    failures = _as_int(entry.get("consecutive_failures"))
    if failures is not None:
        clean["consecutive_failures"] = max(0, failures)

    failure_class = entry.get("failure_class")
    if failure_class in FAILURE_CLASSES:
        clean["failure_class"] = failure_class
    elif "failure_class" in entry:
        clean["failure_class"] = None

    if "circuit_open" in entry:
        clean["circuit_open"] = bool(entry.get("circuit_open"))

    if entry.get("skipped_reason") in SKIPPED_REASONS:
        clean["skipped_reason"] = entry["skipped_reason"]

    for field in ("last_run_at", "last_failure_at", "last_success_at"):
        stamp = _as_int(entry.get(field))
        if stamp is not None:
            clean[field] = stamp
    return clean


def read_site_state(site: str, *, path: Path | None = None) -> dict[str, Any]:
    """Return the recorded state for *site* (empty dict when unknown)."""
    return _normalise(_read_all(path).get(str(site)))


def circuit_state(site: str, *, path: Path | None = None) -> dict[str, Any] | None:
    """Return the site's state when its circuit is open, else ``None``."""
    entry = read_site_state(site, path=path)
    if entry.get("circuit_open") and entry.get("failure_class") in CIRCUIT_CLASSES:
        return entry
    return None


def circuit_message(entry: dict[str, Any]) -> str:
    """Return the one-line explanation for an open circuit.

    Worded from the class that opened it, so a site with web services
    switched off is not described as an authentication problem the user
    could fix by re-issuing a token.
    """
    failures = _as_int(entry.get("consecutive_failures")) or 0
    klass = str(entry.get("failure_class") or "auth")
    remedy = CIRCUIT_REMEDIES.get(klass, CIRCUIT_REMEDY)
    details = []
    if klass in _CIRCUIT_REASON:
        details.append(_CIRCUIT_REASON[klass])
    # The circuit opens on the first failure, so a streak of one is the
    # normal message, not the edge case. A counter that cannot be read
    # is left out rather than reported as zero.
    if failures == 1:
        details.append("1 failed sync")
    elif failures > 1:
        details.append(f"{failures} failed syncs in a row")
    details.append("no request was made")
    return f"{remedy} ({'; '.join(details)})"


def record_outcome(
    site: str,
    outcome: str,
    *,
    failure_class: str | None = None,
    skipped_reason: str | None = None,
    now: int | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """Record one run's *outcome* for *site* and return the new state.

    *skipped_reason* says why a ``skipped`` run did not go. It is kept
    only while the latest outcome is ``skipped``: the next run that goes,
    whatever comes of it, replaces it.

    The read and the write happen inside one critical section, so a run
    that was skipped (and therefore wrote *outside* the sync lock) can
    never merge its outcome onto a snapshot another process has already
    superseded — which is how a cleared circuit came back open. That
    section is only as good as the file lock behind it, so nothing is
    written around a lock another process holds. A run that went waits
    for it far longer than anybody holds it; if it still cannot have it,
    its outcome is not written, and a warning says so (see the module
    docstring for why that is the safer loss). A skipped run carries
    nothing that must be kept: it asks for the lock once, and its outcome
    is not written when the lock is busy.

    Writing is best effort: this is an aid to unattended runs, never a
    precondition for one, so a read-only or full disk, or a lock nobody
    lets go of, must not turn a successful sync into a failed command.
    The returned dict is the state as computed, whether or not it reached
    disk.
    """
    timestamp = int(time.time()) if now is None else int(now)

    def _mutate(current: dict[str, Any]) -> dict[str, Any]:
        entry = dict(current)
        entry["last_outcome"] = outcome
        entry["last_run_at"] = timestamp
        entry.pop("skipped_reason", None)
        if outcome == "skipped" and skipped_reason in SKIPPED_REASONS:
            entry["skipped_reason"] = skipped_reason
        if outcome in ("success", "partial"):
            entry["consecutive_failures"] = 0
            entry["failure_class"] = None
            entry["circuit_open"] = False
            entry["last_success_at"] = timestamp
        elif outcome == "failed":
            resolved = (
                failure_class if failure_class in FAILURE_CLASSES else "other"
            )
            entry["consecutive_failures"] = (
                (_as_int(entry.get("consecutive_failures")) or 0) + 1
            )
            entry["last_failure_at"] = timestamp
            # Only a sync that worked closes the circuit. A failure of
            # another kind — the network was down when the user tried a
            # manual sync, the cache refused the write — is no evidence
            # that a rejected token has been fixed, and treating it as
            # such would send the next unattended run straight back to
            # the site with the same credentials. So an open circuit
            # keeps both its flag and its class, which is what every
            # reader of an open circuit acts on. The one failure that
            # does change the class is of the other kind that opens a
            # circuit: it is open either way, and for the newer reason.
            already_open = bool(
                entry.get("circuit_open")
                and entry.get("failure_class") in CIRCUIT_CLASSES
            )
            if resolved in CIRCUIT_CLASSES or not already_open:
                entry["failure_class"] = resolved
                entry["circuit_open"] = resolved in CIRCUIT_CLASSES
        # "skipped" leaves the counters alone: the run did not go, which
        # says nothing at all about whether this site is reachable, and
        # must not clear a real failure streak or touch the circuit.
        return entry

    described = (
        f"{outcome}: {failure_class}"
        if outcome == "failed" and failure_class else outcome
    )
    return _update_site(
        site, _mutate, path=path, needs_lock=outcome == "skipped",
        what=f"this sync's outcome ({described})",
    )


def clear_site(site: str, *, path: Path | None = None) -> None:
    """Forget everything recorded for *site* (used by tests and resets)."""
    _update_site(site, lambda current: None, path=path)


@contextlib.contextmanager
def _serialised(*, path: Path | None = None, patient: bool = True):
    """Hold the process mutex and, if it can be had, the file lock.

    The lock of the state file at *path*, the default one when omitted.

    A *patient* writer tries for the file lock :data:`_LOCK_ATTEMPTS`
    times; any other tries once. The body runs either way, since state
    this small is never worth failing a sync over; what it may do depends
    on what this yields.

    Yields whether this writer has the file to itself: True with the lock
    held, and True where no lock file can be made at all (nobody else has
    one either). False when another process held on to the lock through
    every attempt, or the lock could not be asked for: writing then could
    mean writing over somebody, and the caller does not write.
    """
    with _process_lock:
        lock = SyncLock(
            "worsaga-syncstate",
            path or sync_state_path(),
            path=state_lock_path(path),
            ttl_seconds=STATE_LOCK_TTL_SECONDS,
        )
        taken = False
        attempts = _LOCK_ATTEMPTS if patient else 1
        for attempt in range(attempts):
            try:
                taken = lock.acquire()
            except OSError as exc:
                logger.debug("could not take the sync state lock: %s", exc)
                break
            if taken:
                break
            if attempt < attempts - 1:
                time.sleep(_LOCK_RETRY_SECONDS)
        try:
            yield taken
        finally:
            if taken:
                lock.release()


def _update_site(
    site: str,
    mutate: Any,
    *,
    path: Path | None = None,
    needs_lock: bool = False,
    what: str = "an update to the sync state",
) -> dict[str, Any]:
    """Read, apply *mutate*, and write back, all inside the critical section.

    Nothing is written while another process holds the file lock: the
    state is computed from the file as it stands and returned, and the
    file is left as the holder leaves it. For an ordinary update, after
    the long wait :func:`_serialised` gives it, that is a warning naming
    *what* was not recorded.

    *needs_lock* marks an update that is not worth waiting for: it asks
    for the lock once, and is dropped quietly when another process has
    it, or wrote the file after this read it (possible only where no lock
    file can be made, so nobody holds one).

    A file that is there and could not be read, or is not the record, is
    left as it is: written over, every other site's state in it would be
    gone, an open circuit among them. The update is computed from nothing
    recorded and returned, and a warning names the file and says what was
    not recorded.
    """
    destination = path or sync_state_path()
    key = str(site)
    with _serialised(path=destination, patient=not needs_lock) as alone:
        # Taken before the read, so a write that lands between the two is
        # seen as a change rather than missed.
        before = _file_bytes(destination) if needs_lock else None
        # Read inside the lock: merging onto a snapshot taken before it
        # was held is exactly the lost update this exists to prevent.
        try:
            sites = dict(_load_sites(destination))
        except _Unreadable as unread:
            entry = mutate({})
            (logger.debug if needs_lock else logger.warning)(
                "%s was not recorded for %s: the sync state file %s %s, so "
                "it was left as it is rather than replaced by one that "
                "knows only this site. Unattended syncs do not run while "
                "it is so. %s.",
                what[:1].upper() + what[1:], site, destination, unread,
                STATE_REMEDY,
            )
            return entry or {}
        entry = mutate(_normalise(sites.get(key)))
        if not alone:
            # The holder read the file before this did and will write it
            # after: whatever this wrote now would either be lost under
            # its write or, worse, land on top of it.
            if needs_lock:
                logger.debug(
                    "not recording a skipped sync of %s: another process "
                    "is writing the sync state", site,
                )
            else:
                logger.warning(
                    "%s was not recorded for %s: another Worsaga process "
                    "has held the sync state lock (%s) for over two seconds, "
                    "so the record was left as that process leaves it "
                    "rather than written over. The next sync records its "
                    "own outcome.",
                    what[:1].upper() + what[1:], site,
                    state_lock_path(destination),
                )
            return entry or {}
        if needs_lock and _file_bytes(destination) != before:
            # Without a lock file nobody holds one, and another writer
            # can land between this read and this write. A skip has
            # nothing worth writing over that.
            logger.debug(
                "not recording a skipped sync of %s: another process is "
                "writing the sync state", site,
            )
            return entry or {}
        if entry is None:
            sites.pop(key, None)
        else:
            sites[key] = entry
        try:
            write_private_file(
                destination,
                json.dumps(
                    {"version": SYNC_STATE_VERSION, "sites": sites},
                    indent=2,
                    sort_keys=True,
                ) + "\n",
            )
        except (OSError, ValueError, TypeError) as exc:
            logger.debug("could not record sync state for %s: %s", site, exc)
    return entry or {}


__all__ = [
    "CIRCUIT_CLASSES",
    "CIRCUIT_REMEDY",
    "FAILURE_CLASSES",
    "OUTCOMES",
    "SKIPPED_REASONS",
    "STATE_LOCK_TTL_SECONDS",
    "STATE_REMEDY",
    "circuit_message",
    "circuit_state",
    "classify_failure",
    "clear_site",
    "read_site_state",
    "record_outcome",
    "state_lock_path",
    "state_problem",
    "sync_state_path",
    "worst_failure_class",
]
