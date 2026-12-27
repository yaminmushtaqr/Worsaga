"""Register, inspect, and remove a scheduled background sync.

``worsaga auto-sync install`` registers a periodic ``worsaga sync
--quiet`` with the platform's native scheduler; ``status`` inspects it
read-only; ``remove`` cleanly unregisters it. One mechanism per
platform:

- **Windows** — a Task Scheduler task (``schtasks``) named
  ``WorsagaAutoSync``.
- **macOS** — a launchd user LaunchAgent
  (``~/Library/LaunchAgents/com.worsaga.autosync.plist``).
- **Linux** — a systemd *user* service+timer pair
  (``worsaga-autosync.service`` / ``.timer``); systems without a user
  systemd get a structured "unsupported" result suggesting cron.

Every operation returns a structured dict and records an ``actions``
list of exactly what was (or, with ``dry_run=True``, would be) executed
or written, so agents and humans can review the change before and
after it happens. The scheduled command line contains **no
credentials** — the sync run loads configuration the way any other
invocation does — and all subprocess calls run without a shell and
with a timeout.

**Start-time jitter.** Everybody who schedules a sync of one Moodle should
not arrive in the same second, so the entry asks its scheduler for a
random delay where the scheduler has one to give
(:data:`JITTER_SECONDS`, see :func:`jitter_seconds`). That is systemd's
``RandomizedDelaySec``. The other two get none, because there is none to
ask for: ``launchd`` has no such key, and Task Scheduler has one
(``RandomDelay``) only in a task's XML definition, which the ``schtasks``
switches Worsaga registers with cannot set. Both already count each
machine's interval from its own load or install time rather than from
the clock, so a cohort is spread across the interval either way; a
Windows task does start on the minute.

Alongside the scheduler entry, install writes a small local metadata
record (``autosync.json`` in the user data directory) so ``status``
can report the intended interval and command without parsing
locale-dependent scheduler output. ``status`` also compares that record
with what an install would register *now* and says when they differ
(``needs_reinstall``): an entry registered by an older Worsaga, or by a
different installation, keeps running exactly what it was given.

The record is owner-only, records the authenticated user id when one is
known, and install refuses to overwrite a record belonging to a different
Moodle account (see :mod:`worsaga.principal`). Every scheduler subprocess
runs with the API token stripped from its environment (see
:func:`worsaga.secureio.child_env`).
"""

from __future__ import annotations

import codecs
import json
import math
import ntpath
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import platformdirs

from worsaga.principal import (
    PrincipalMismatchError,
    bind_principal,
    canonical_origin,
    known_principal,
)
from worsaga.secureio import child_env, write_private_file

_APP_NAME = "worsaga"

#: What to tell a user whose auto-sync record belongs to another account.
_RECORD_REMEDY = (
    "Run 'worsaga auto-sync remove' (or 'remove --force-local' if the "
    "scheduler cannot be queried) to clear it, then install again."
)

WINDOWS_TASK_NAME = "WorsagaAutoSync"
MACOS_LABEL = "com.worsaga.autosync"
LINUX_UNIT = "worsaga-autosync"

DEFAULT_INTERVAL_MINUTES = 30
#: schtasks /SC MINUTE accepts 1-1439; 15 is a politeness floor. A metadata
#: sync fans out over every enrolled course, so a shorter period buys no
#: freshness worth the load it puts on a shared Moodle instance.
MIN_INTERVAL_MINUTES = 15
MAX_INTERVAL_MINUTES = 1439

_SUBPROCESS_TIMEOUT = 30

#: Longest random delay added to each scheduled run, where the scheduler
#: can add one. A few minutes is plenty to spread a cohort out, and small
#: beside the shortest interval (:data:`MIN_INTERVAL_MINUTES`).
JITTER_SECONDS = 300

#: Scheduler mechanisms that can delay each run by a random amount.
_JITTER_METHODS = frozenset({"systemd-user"})

_MACOS_PLIST_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
 "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{label}</string>
    <key>ProgramArguments</key>
    <array>
{arguments}
    </array>
    <key>StartInterval</key>
    <integer>{interval_seconds}</integer>
    <key>RunAtLoad</key>
    <false/>
</dict>
</plist>
"""

_LINUX_SERVICE_TEMPLATE = """[Unit]
Description=Worsaga metadata sync

[Service]
Type=oneshot
ExecStart={exec_start}
"""

_LINUX_TIMER_TEMPLATE = """[Unit]
Description=Run the Worsaga metadata sync periodically

[Timer]
OnBootSec=5min
OnUnitActiveSec={interval_minutes}min
RandomizedDelaySec={jitter_seconds}s

[Install]
WantedBy=timers.target
"""


def autosync_platform() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def sync_command() -> list[str]:
    """Return the command the scheduler should run periodically.

    The interpreter running this process, asked for Worsaga by module
    name: ``<python> -m worsaga.cli sync --quiet --unattended``. That is
    the installation that is registering the job, named by an absolute
    path, so the job keeps running *this* Worsaga against the stores it
    was set up with.

    It used to be whatever ``worsaga`` came first on ``PATH``. A second
    copy earlier on the path — another virtualenv, an old pipx install —
    was then what the scheduler ran, silently and at a different version,
    against the same cache; and ``PATH`` when the scheduler fires is not
    ``PATH`` in the shell that ran the install.

    ``-P`` (Python 3.11 and later) stops ``-m`` from putting the working
    directory at the front of the import path. The scheduler chooses that
    directory, not the user, and a launcher script never looked there, so
    without it a ``worsaga`` package in the scheduler's working directory
    would be imported in place of the installed one.

    Python 3.10 has no ``-P``, so there the same interpreter is given a
    one-line program instead (:data:`_SAFE_PATH_PROGRAM`) that drops the
    working directory from the import path and then starts the CLI the
    way its launcher script does.

    The launcher on ``PATH`` is still used in one case: an interpreter
    that cannot name its own executable (``sys.executable`` is empty in
    some embedded Pythons), where there is no module form to write.

    Never contains credentials. ``--unattended`` marks the run as one
    nobody is watching, so it honours the credential circuit breaker
    instead of authenticating with a token a previous run already proved
    is rejected. A job registered by an older Worsaga keeps running the
    command it was given until it is reinstalled; ``status`` says so (see
    :func:`_reinstall_reasons`).
    """
    arguments = ["sync", "--quiet", "--unattended"]
    interpreter = sys.executable
    if not interpreter:
        return [shutil.which("worsaga") or "worsaga", *arguments]
    if sys.version_info >= (3, 11):
        return [interpreter, "-P", "-m", "worsaga.cli", *arguments]
    return [interpreter, "-c", _SAFE_PATH_PROGRAM, *arguments]


#: What a Python without ``-P`` is given in place of ``-m worsaga.cli``.
#: Under ``-c`` the import path begins with an empty entry, which means
#: whatever directory the process was started in; this removes it before
#: anything of Worsaga's is imported. A launcher script would do as well,
#: but there is no telling which interpreter a script found on disk
#: belongs to: script directories are shared between Python versions.
#: The text has no double quote, ``%`` or ``$`` in it because it has to
#: survive three schedulers' quoting.
_SAFE_PATH_PROGRAM = (
    "import sys; sys.path[:1] = [p for p in sys.path[:1] if p]; "
    "from worsaga.cli import main; main()"
)


def _same_command(recorded: Any, expected: list[str]) -> bool:
    """Whether *recorded* is the command *expected*, argument for argument.

    Every argument is compared exactly. The executable is too, except on
    Windows, where one file has many spellings — drive letter and name
    in either case, either slash — and which one ``sys.executable``
    reports depends on the shell that started Python. Comparing those as
    text called an entry installed a minute ago out of date.

    The paths are normalised, never resolved: two virtualenvs whose
    interpreters are links to one base Python are two installations, and
    resolving the links would call them the same.
    """
    if not isinstance(recorded, list) or len(recorded) != len(expected):
        return False
    if not recorded or not all(isinstance(part, str) for part in recorded):
        return False
    if recorded[1:] != expected[1:]:
        return False
    if sys.platform == "win32":
        return _windows_path_key(recorded[0]) == _windows_path_key(expected[0])
    return recorded[0] == expected[0]


def _windows_path_key(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path))


def jitter_seconds(method: str) -> int:
    """Return the random start delay an entry of *method* is given.

    Zero means the mechanism cannot add one, not that Worsaga chose
    none; see the module docstring for what each scheduler offers.
    """
    return JITTER_SECONDS if method in _JITTER_METHODS else 0


def _recorded_jitter(record: dict[str, Any]) -> int:
    """Return the jitter *record* says its entry was registered with.

    A record written before jitter existed has no such field, and its
    entry has none either, so absent reads as zero.
    """
    try:
        return max(0, int(record.get("jitter_seconds") or 0))
    except (TypeError, ValueError, OverflowError):
        # OverflowError: a JSON number too large for a float reads back
        # as infinity, which int() refuses in a way of its own.
        return 0


def _json_safe(value: Any) -> Any:
    """Return *value* with every number JSON has no spelling for as None.

    A record is read with Python's JSON reader, which takes ``1e999`` for
    infinity and accepts ``NaN``; written back out, those become
    ``Infinity`` and ``NaN``, which no strict JSON reader accepts.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


def _shown_record(record: dict[str, Any]) -> dict[str, Any]:
    """Return *record* as status reports it.

    The delay is the one status read and compared (see
    :func:`_recorded_jitter`), so a caller of ``--json`` sees the value
    the verdict rests on, not the text somebody typed; and nothing in it
    is a number JSON cannot carry.
    """
    shown = _json_safe(record)
    if "jitter_seconds" in record:
        shown["jitter_seconds"] = _recorded_jitter(record)
    return shown


def _reinstall_reasons(record: dict[str, Any], method: str) -> list[str]:
    """Return why the registered entry is not what an install would write.

    The scheduler keeps running whatever it was given. An entry from an
    older Worsaga, or from another installation on this machine, is
    therefore not "installed and healthy" just because it is registered:
    it may launch a different copy, or lack what a new entry has. Each
    reason is one difference between the record of what was registered
    and what :func:`install_autosync` would register from this process.

    Compared against the local record, which is what Worsaga knows about
    the entry without parsing scheduler output. The interval is the
    user's choice and is never a reason.
    """
    reasons: list[str] = []
    if not _same_command(record.get("command"), sync_command()):
        reasons.append(
            "the scheduled command is not the one this installation would "
            "register, so the job may be running a different copy of "
            "Worsaga"
        )
    expected_jitter = jitter_seconds(method)
    if _recorded_jitter(record) != expected_jitter:
        reasons.append(
            f"the entry was registered without the random start delay of "
            f"up to {expected_jitter} s that a new one gets"
            if expected_jitter else
            "the entry was registered with a random start delay that a "
            "new one would not have"
        )
    return reasons


def _reinstall_command(record: dict[str, Any]) -> list[str]:
    """Return the command that replaces the entry and keeps its interval.

    A bare ``auto-sync install`` registers the default interval. Told to
    run that, somebody who had chosen twelve hours would be syncing every
    thirty minutes without having asked to. A recorded interval that
    cannot be read or is out of range is left for them to choose.
    """
    command = ["worsaga", "auto-sync", "install"]
    try:
        minutes = int(record.get("interval_minutes"))
    except (TypeError, ValueError, OverflowError):
        return command
    if MIN_INTERVAL_MINUTES <= minutes <= MAX_INTERVAL_MINUTES:
        command += ["--interval", f"{minutes}m"]
    return command


def autosync_record_path() -> Path:
    """Path of the local install metadata record."""
    return Path(platformdirs.user_data_dir(_APP_NAME)) / "autosync.json"


def _stale_record_path() -> Path:
    """Path used to quarantine metadata from an earlier installation."""
    path = autosync_record_path()
    return path.with_name(f"{path.name}.stale")


def _read_record_with_error() -> tuple[dict[str, Any] | None, str | None]:
    """Return the local record and any read/validation error.

    A missing file is a known-absent record and returns ``(None, None)``.
    Every other read or validation failure remains distinguishable from
    absence so scheduler removal can fail closed instead of discarding the
    only evidence that a background job may still be registered.
    """
    try:
        with open(autosync_record_path(), encoding="utf-8") as f:
            record = json.load(f)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"cannot read local auto-sync record: {exc}"
    except ValueError as exc:
        return None, f"invalid local auto-sync record: {exc}"
    if not isinstance(record, dict):
        return None, "invalid local auto-sync record: expected a JSON object"
    return record, None


def _write_record(record: dict[str, Any]) -> None:
    """Write the record atomically, owner-only (temp file + rename).

    A crash mid-write must never leave a truncated record: an
    unreadable record makes scheduler removal fail closed until the
    user reaches for ``--force-local``.
    """
    write_private_file(
        autosync_record_path(),
        json.dumps(record, indent=2, sort_keys=True) + "\n",
    )


def _stage_existing_record() -> tuple[bool, str | None]:
    """Quarantine the current record before changing the scheduler.

    Reinstalling replaces an existing scheduler entry. Moving its metadata
    aside first ensures a later record-write failure cannot leave the old
    interval and command looking current. The move is atomic and happens
    before any scheduler mutation; if it cannot be completed, installation
    aborts while the old scheduler and record are still untouched.
    """
    path = autosync_record_path()
    try:
        record_stat = path.lstat()
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        return False, str(exc)
    if not stat.S_ISREG(record_stat.st_mode):
        return False, "the record path is not a regular file"
    try:
        os.replace(path, _stale_record_path())
    except FileNotFoundError:
        # Another process removed it after lstat; there is nothing stale.
        return False, None
    except OSError as exc:
        return False, str(exc)
    return True, None


def _unstage_record() -> bool:
    """Put back the record :func:`_stage_existing_record` moved aside.

    For a reinstall that stopped before the scheduler was asked anything:
    the entry it would have replaced is still the one registered, and the
    record says what it is. False when it could not be put back, which
    leaves it marked stale, as before.
    """
    try:
        os.replace(_stale_record_path(), autosync_record_path())
    except OSError:
        return False
    return True


def _local_client(demo: bool = False) -> Any | None:
    """Build the configured (or demo) client, or None if that fails.

    Configuration only — building a client makes no network request.
    Used for the two things this module wants to know about the local
    account without going online: which site it is, and whether an
    identity has already been verified in this process. *demo* is the
    command line's ``--demo``, which the environment does not carry.
    """
    try:
        from worsaga.client import MoodleClient
        from worsaga.config import MoodleConfig
        from worsaga.demo import DemoMoodleClient, demo_mode_enabled

        if demo or demo_mode_enabled():
            return DemoMoodleClient()
        return MoodleClient(MoodleConfig.load())
    except Exception:
        return None


def _local_binding() -> tuple[int | None, str]:
    """Return ``(known user id, site)`` for the local account, offline.

    Deliberately uses :func:`worsaga.principal.known_principal` rather
    than forcing verification: registering a scheduled job must keep
    working with no network and with credentials that are not set up
    yet, so the record is bound opportunistically. The record holds no
    account data of its own — the guards that carry weight are on the
    cache and the index, which do.
    """
    client = _local_client()
    if client is None:
        return None, ""
    try:
        return known_principal(client), str(client.base_url)
    except Exception:
        return None, ""


def _record_principal(record: dict[str, Any] | None) -> int | None:
    """Return the Moodle user id stamped on *record*, if any."""
    if not record:
        return None
    try:
        return int(record.get("principal_userid") or 0) or None
    except (TypeError, ValueError):
        return None


def _binding_fields(principal: int | None, site: str) -> dict[str, Any]:
    """Return the record fields describing an account binding.

    The site is recorded whenever it is known — it comes from
    configuration and costs no network access — so a later install can
    tell "same Moodle, other account" (a conflict) from "different
    Moodle entirely" (a stale binding to discard).
    """
    fields: dict[str, Any] = {}
    if site:
        fields["site"] = site
    if principal is not None:
        fields["principal_userid"] = int(principal)
    return fields


def _record_binding(principal: int | None, site: str) -> dict[str, Any]:
    """Return the binding fields a rewritten record should carry.

    Raises :class:`worsaga.principal.PrincipalMismatchError` when the
    existing record was installed by a different Moodle account on the
    same site. An unreadable record is treated as unstamped: install
    already replaces it, and failing closed here would leave the user
    with no way to reinstall short of deleting the file by hand.

    Install rewrites the record wholesale, so a binding that still
    applies is carried forward when this run could not verify an
    identity — otherwise an offline reinstall would quietly unbind the
    record and let the next account adopt it. A binding recorded for a
    *different* site no longer applies to anything and is dropped rather
    than carried onto the new one.
    """
    record, _ = _read_record_with_error()
    stored = _record_principal(record)
    stored_site = str(record.get("site") or "") if record else ""
    # A record written against another Moodle describes an account this
    # install has nothing to do with: stale, not a conflict. A record with
    # no site at all predates site-stamping and is treated as this site's.
    #
    # "Another Moodle" is decided on the canonical origin, as it is for
    # every store. The record holds the site as it was typed at the time,
    # so a trailing slash, an explicit default port, or a capital letter
    # used to make one Moodle look like two — and the binding was dropped
    # as stale exactly when it was needed, letting a second account on
    # the same site take over the registration unchallenged.
    if (
        stored_site and site
        and canonical_origin(stored_site) != canonical_origin(site)
    ):
        stored = None
    if principal is None:
        return _binding_fields(stored, site or stored_site)
    bind_principal(
        stored=stored,
        principal=principal,
        site=site or "the configured site",
        store_label="auto-sync record",
        store_path=str(autosync_record_path()),
        remedy=_RECORD_REMEDY,
        holds_data=record is not None,
    )
    return _binding_fields(principal, site)


def _stale_record_state() -> tuple[bool, str | None]:
    """Return whether quarantined metadata exists, without mutating it."""
    try:
        _stale_record_path().stat()
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        # An uninspectable marker is still not proof of absence.
        return True, str(exc)
    return True, None


def _delete_record() -> None:
    autosync_record_path().unlink(missing_ok=True)
    _stale_record_path().unlink(missing_ok=True)


def _scheduler_encoding() -> str | None:
    """Return how what a scheduler program prints is decoded.

    ``schtasks`` writes in the output code page of the console it runs in,
    which is UTF-8 in a terminal set to that. Where this program has no
    console, Windows gives it one in the system's own ("oem"). Python reads
    a pipe in the other code page Windows has, where some bytes stand for
    nothing at all: on a German Windows the status of a task that is running
    holds one, and reading the list raised.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes

        page = ctypes.windll.kernel32.GetConsoleOutputCP()  # type: ignore[attr-defined]
        return codecs.lookup(f"cp{page}").name if page else "oem"
    except Exception:  # noqa: BLE001 - a code page Python has no codec for
        return "oem"


def _run(args: list[str]) -> subprocess.CompletedProcess:
    # env=: schedulers need the ordinary environment, but none of them
    # needs WORSAGA_TOKEN, so the child never gets a copy of it.
    # errors=: a listing names every task there is, and a byte that will
    # not decode is in somebody else's, so it stops nothing.
    return subprocess.run(
        args, capture_output=True, text=True, timeout=_SUBPROCESS_TIMEOUT,
        encoding=_scheduler_encoding(), errors="replace", env=child_env(),
    )


def _failure_text(proc: subprocess.CompletedProcess, operation: str) -> str:
    """Return why the scheduler command *operation* failed.

    What it printed, or, when it printed nothing, which command it was
    and how it ended. Schedulers do fail without a word, and an empty
    reason used to read as no error at all: the result carried no
    message and the command line reported success.
    """
    said = (proc.stderr or "").strip() or (proc.stdout or "").strip()
    return said or (
        f"'{operation}' failed with exit status {proc.returncode} and gave "
        "no reason"
    )


def _replacement_path(path: Path) -> Path:
    """Where the new contents of *path* are written before taking its place.

    A dot name without the ``.plist`` ending, so launchd, which loads
    every agent in the folder at login, never takes it for one.
    """
    return path.with_name(f".{path.name}.new")


def _replace_file(path: Path, data: bytes) -> None:
    """Put *data* at *path* in one step: the old file or the new, never half.

    The replacement is written beside *path* and renamed over it, so a
    failed write leaves the file that was there.
    """
    temporary = _replacement_path(path)
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _launchctl_said(proc: subprocess.CompletedProcess, operation: str) -> str:
    """Quote what the legacy *operation* printed, which is all it reports."""
    said = (proc.stderr or "").strip() or (proc.stdout or "").strip()
    return f"'{operation}' said: {said}" if said else f"'{operation}' said nothing"


def _left_loaded(state: str, listing_error: str | None) -> str:
    """Say what may still run after a first install was undone, or nothing.

    The agent file is gone by then and the record was never written, so
    a job launchd still holds runs with neither until it is stopped or
    the user logs out, and nothing else would mention it.
    """
    if state == "absent":
        return ""
    if state == "installed":
        seen = f"launchd still lists {MACOS_LABEL} after unloading it"
    else:
        seen = (
            f"whether launchd still holds a job under {MACOS_LABEL} cannot be "
            f"told, because its job listing could not be read ({listing_error})"
        )
    return (
        f"; {seen}, and such a job keeps running, with no agent file and no "
        "record, until 'worsaga auto-sync remove' stops it or you log out"
    )


def _restore_agent(
    plist_path: Path, previous: bytes | None, why: str, *, loaded_new: bool,
) -> str:
    """Undo a launchd install that did not take; return *why* with what is left.

    launchd loads every agent in that folder at login, so whatever the
    file holds after a failed install is what runs next. A first install
    leaves no file. A reinstall puts the previous agent back exactly as
    it was and loads it again, because its own unload went first.

    What launchd is running now is a separate question from what the
    file holds, and the legacy unload exits 0 whether or not it stopped
    anything, so only the listing after it says the label is free.
    *loaded_new* says whether the new agent may have been loaded; when
    it was not, a job still listed is the one loaded before the install.
    The previous agent is called loaded again only when the label was
    free before it was loaded and listed after: a new job that would
    not unload keeps the label listed too.
    """
    try:
        # The listing may have failed rather than said no, in which case
        # the new job could be loaded after all.
        _run(["launchctl", "unload", str(plist_path)])
    except (OSError, subprocess.TimeoutExpired):
        pass
    state, listing_error, _ = _macos_state()
    if previous is None:
        try:
            plist_path.unlink(missing_ok=True)
        except OSError as exc:
            return (
                f"{why}; the agent file written for it could not be removed "
                f"({exc}): launchd loads it at the next login unless "
                f"{plist_path} is deleted"
            ) + _left_loaded(state, listing_error)
        return why + _left_loaded(state, listing_error)
    try:
        _replace_file(plist_path, previous)
    except OSError as exc:
        return (
            f"{why}; the previous agent file could not be put back ({exc}), "
            f"so {plist_path} holds the new one, which launchd loads at the "
            "next login"
        )
    if state == "installed":
        # Loading would only fail against the job that holds the label.
        if loaded_new:
            return (
                f"{why}; the previous agent file was put back unchanged, but "
                f"launchd still lists {MACOS_LABEL} after unloading it, so "
                "the job running now may be the new one until 'worsaga "
                "auto-sync remove' stops it or you log out; the previous "
                "agent runs from the next login"
            )
        return (
            f"{why}; the agent loaded before this install was never "
            "unloaded, so it is still the one launchd runs, and its file "
            "was put back unchanged"
        )
    try:
        _run(["launchctl", "load", "-w", str(plist_path)])
    except (OSError, subprocess.TimeoutExpired):
        pass
    if state == "unknown":
        # Whatever the load said: the legacy load exits 0 when it fails,
        # and without the listing before it, one after it could be naming
        # a new job that would not unload.
        return (
            f"{why}; the previous agent file was put back unchanged, but "
            "whether launchd is running it, or anything, under "
            f"{MACOS_LABEL} cannot be told, because its job listing could "
            f"not be read ({listing_error}); the previous one runs from the "
            "next login"
        )
    after, after_error, _ = _macos_state()
    if after == "installed":
        return f"{why}; the previous agent was put back and is loaded again"
    if after == "unknown":
        return (
            f"{why}; the previous agent file was put back unchanged, but "
            "whether launchd loaded it cannot be told, because its job "
            f"listing could not be read ({after_error}); it runs again from "
            "the next login"
        )
    return (
        f"{why}; the previous agent file was put back unchanged, but launchd "
        "does not list it as loaded, so it runs again from the next login"
    )


def _clamp_interval(interval_minutes: int) -> int:
    return max(
        MIN_INTERVAL_MINUTES, min(MAX_INTERVAL_MINUTES, int(interval_minutes))
    )


def preview_shell() -> str:
    """Name the shell :func:`render_command` writes for on this platform."""
    if sys.platform == "win32":
        return "PowerShell"
    return "a POSIX shell (sh, bash, zsh)"


def render_command(argv: list[str]) -> str:
    """Render *argv* as one line for the shell :func:`preview_shell` names.

    For showing a person what will be run, in a form they can paste.
    Joined with bare spaces, an argument that holds a space of its own
    reads as several: the whole scheduled command is one argument to
    ``schtasks /TR``, and pasted back without its quotes it is not the
    command that was shown. Quoting for one shell is not quoting for
    another either, which is why the shell is named wherever a command
    is shown: the C runtime's rules that ``schtasks`` itself reads are
    not PowerShell's, which ends a word at a semicolon.
    """
    if sys.platform == "win32":
        return _powershell_command(argv)
    return shlex.join(argv)


#: An argument both Windows PowerShell 5.1 and PowerShell 7 hand to a
#: program exactly as written, unquoted. No dot after a leading dash:
#: 5.1 splits ``-a.b`` in two.
_POWERSHELL_WORD = re.compile(r"[A-Za-z0-9_/=+-]+|[A-Za-z0-9_][A-Za-z0-9_./=+-]*")

#: Every character PowerShell takes for a single quote: the ASCII one and
#: four typographic ones. Inside a single-quoted string each is written
#: twice. Named by code point, since none of them is text anybody reads.
_POWERSHELL_QUOTES = frozenset(map(chr, (0x27, 0x2018, 0x2019, 0x201A, 0x201B)))


def _powershell_literal(text: str) -> str:
    """Return *text* as a single-quoted PowerShell string, read literally."""
    doubled = "".join(
        ch * 2 if ch in _POWERSHELL_QUOTES else ch for ch in text
    )
    return f"'{doubled}'"


def _powershell_command(argv: list[str]) -> str:
    """Render *argv* as one PowerShell line, the same in 5.1 and in 7.

    A command whose arguments are all plain words is written as it is,
    with the call operator in front of a program that is not a plain
    word itself (a path, which may hold a space). Anything else is handed to
    ``Start-Process`` as one literal string, written by the C runtime's
    rules that the program splits its command line by. There is no
    shorter form both editions agree on: they pass an argument holding a
    double quote differently (7.3 escapes it, 5.1 does not), the
    stop-parsing token ``--%`` sidesteps that in 5.1 and not in 7, and it
    expands ``%NAME%`` in either.
    """
    first, *rest = argv
    if all(_POWERSHELL_WORD.fullmatch(part) for part in rest):
        if _POWERSHELL_WORD.fullmatch(first):
            return " ".join([first, *rest])
        return " ".join(["&", _powershell_literal(first), *rest])
    return (
        "Start-Process -NoNewWindow -Wait -FilePath "
        f"{_powershell_literal(first)} -ArgumentList "
        f"{_powershell_literal(subprocess.list2cmdline(rest))}"
    )


def render_crontab_command(argv: list[str]) -> str:
    """Render *argv* as the command of a crontab entry.

    cron hands the command to ``/bin/sh``, so it is quoted for that
    shell, and before that turns every ``%`` in it into a new line unless
    it is written ``\\%``. The 3.10 program has semicolons in it, which
    the shell would otherwise take for the ends of commands.
    """
    return shlex.join(argv).replace("%", "\\%")


def _windows_task_command(command: list[str]) -> str:
    """Render the /TR command string, quoting arguments with spaces."""
    return " ".join(
        f'"{part}"' if " " in part else part for part in command
    )


def _macos_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{MACOS_LABEL}.plist"


def _linux_unit_dir() -> Path:
    config_home = os.environ.get("XDG_CONFIG_HOME", "")
    base = Path(config_home) if config_home else Path.home() / ".config"
    return base / "systemd" / "user"


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


def _systemd_quote(part: str) -> str:
    """Quote one ExecStart argument for a systemd unit file.

    By the rules in systemd.syntax(7) and systemd.unit(5): a ``%`` begins
    a specifier wherever it stands, quoted or not, and is written ``%%``;
    an item holding whitespace or a quote of either kind is wrapped in
    double quotes, which may only open at the start of an item, with
    ``\\`` and ``"`` escaped inside. A single quote is literal there.

    ``$`` is not handled here, because it cannot be handled one item at a
    time: see :func:`_systemd_exec_start`.
    """
    text = part.replace("%", "%%")
    if any(ch in text for ch in " \t\"'\\"):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return text


#: DEL and the control characters: no line of a unit file can carry one,
#: in the program or in an argument.
_SYSTEMD_CONTROL = frozenset({"\x7f"} | {chr(code) for code in range(1, 32)})

#: What systemd refuses in the program to execute however it is quoted:
#: either quote, a backslash, the glob characters ``*``, ``?`` and ``[``,
#: and the control characters. The manual does not list them;
#: config_parse_exec() checks the unquoted program with string_is_safe(),
#: which in systemd 261 rejects all of these, the glob characters
#: included.
_SYSTEMD_UNSAFE_PROGRAM = frozenset("\"'\\*?[") | _SYSTEMD_CONTROL

#: The program a unit runs when the interpreter's own path is one systemd
#: will not take as a program. It is only an argument then, and an
#: argument may hold any of those once quoted.
_SYSTEMD_ENV = "/usr/bin/env"


def _systemd_exec_start(command: list[str]) -> str:
    """Render *command* as the value of ``ExecStart=``.

    systemd substitutes ``$NAME`` and ``${NAME}`` in a command line. The
    documented escape is ``$$``, but the manual also says the program to
    execute "may not be a variable", and does not say what ``$$`` means
    in that first item, which is the one place a ``$`` can turn up here
    (the interpreter's path). The documented way to have no substitution
    at all is the ``:`` prefix on the executable, so a command with a
    ``$`` anywhere gets that and its text is left exactly as it is. A
    program that has to be quoted carries the prefix inside the quotes:
    config_parse_exec() unquotes the first word and only then reads the
    prefixes off what it got (systemd 261).

    An interpreter path systemd will not take as the program (see
    :data:`_SYSTEMD_UNSAFE_PROGRAM`; an apostrophe in a home directory is
    the likely one, a ``[`` in a folder name the next) is started through
    ``/usr/bin/env`` instead, with the absolute path as env's first
    argument. Two paths cannot be written at all, and raise ValueError:
    one that still needs env and has an ``=`` in it, which env would take
    for a variable to set, and a command with a control character
    anywhere, which no line of a unit file can carry. That last check is
    on its own: the glob characters are refused only as the program, and
    an argument may hold them (Python 3.10's ``-c`` program does).
    """
    first, *rest = command
    if any(ch in _SYSTEMD_CONTROL for part in command for ch in part):
        raise ValueError(
            "the scheduled command contains a control character, which "
            "a systemd unit file cannot hold"
        )
    if any(ch in _SYSTEMD_UNSAFE_PROGRAM for ch in first):
        if "=" in first:
            raise ValueError(
                f"systemd will not run {first} as a program, and through "
                f"{_SYSTEMD_ENV} the '=' in it would be read as a variable "
                "to set. Install Worsaga in an environment whose path has "
                "no quote, backslash, '*', '?' or '[' in it"
            )
        command = [_SYSTEMD_ENV, first, *rest]
    if any("$" in part for part in command):
        command = [":" + command[0], *command[1:]]
    return " ".join(_systemd_quote(part) for part in command)


# ── Install ──────────────────────────────────────────────────────


def install_autosync(
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
    *,
    dry_run: bool = False,
    principal: int | None = None,
    site: str = "",
) -> dict[str, Any]:
    """Register the periodic background sync with the platform scheduler.

    With ``dry_run=True`` nothing is executed or written; the returned
    ``actions`` list shows exactly what a real install would do.

    *principal* and *site* bind the record to a Moodle account; when
    neither is given they are resolved locally with no network access
    (see :func:`_local_binding`). The site is recorded whenever it is
    configured; the user id only when this process has already verified
    one. An existing record installed by a *different* account for the
    same site makes this a structured failure that changes nothing;
    a record for a different site is discarded as stale. Installing
    without a verifiable identity (offline, no credentials yet) is still
    allowed and simply leaves the record without a user id.
    """
    interval_minutes = _clamp_interval(interval_minutes)
    platform = autosync_platform()
    command = sync_command()
    result: dict[str, Any] = {
        "installed": False,
        "dry_run": dry_run,
        "platform": platform,
        "interval_minutes": interval_minutes,
        # Zero until the branch below knows which mechanism it is using.
        "jitter_seconds": 0,
        "command": command,
        "actions": [],
    }

    if principal is None and not site:
        principal, site = _local_binding()
    # Checked before the scheduler is touched, in dry runs too: a dry run
    # that reported a clean plan for an install that cannot happen would
    # be worse than useless.
    try:
        binding = _record_binding(principal, site)
    except PrincipalMismatchError as exc:
        result["error"] = str(exc)
        return result

    record_staged = False

    def _prepare_record() -> bool:
        nonlocal record_staged
        record_staged, error = _stage_existing_record()
        if error:
            result["record_written"] = False
            result["record_stale"] = False
            result["error"] = (
                "cannot safely invalidate the existing local auto-sync "
                f"record before changing the scheduler: {error}. "
                "The scheduler was not changed."
            )
            return False
        return True

    def _mark_scheduler_failure(message: str) -> None:
        result["error"] = message
        stale_marker, _ = _stale_record_state()
        if record_staged or stale_marker:
            result["record_stale"] = True
            result["record_error"] = (
                "the previous local auto-sync record was invalidated before "
                "the reinstall; status will omit interval/command detail "
                "until a later successful install"
            )

    if platform == "windows":
        create = [
            "schtasks", "/Create", "/F",
            "/SC", "MINUTE", "/MO", str(interval_minutes),
            "/TN", WINDOWS_TASK_NAME,
            "/TR", _windows_task_command(command),
        ]
        result["method"] = "schtasks"
        result["actions"].append({"run": create})
        if not dry_run:
            if not _prepare_record():
                return result
            try:
                proc = _run(create)
            except (OSError, subprocess.TimeoutExpired) as exc:
                _mark_scheduler_failure(str(exc) or type(exc).__name__)
                return result
            if proc.returncode != 0:
                _mark_scheduler_failure(_failure_text(proc, "schtasks /Create"))
                return result

    elif platform == "macos":
        plist_path = _macos_plist_path()
        arguments = "\n".join(
            f"        <string>{_xml_escape(part)}</string>" for part in command
        )
        plist = _MACOS_PLIST_TEMPLATE.format(
            label=MACOS_LABEL,
            arguments=arguments,
            interval_seconds=interval_minutes * 60,
        )
        result["method"] = "launchd"
        result["actions"].append({"write": str(plist_path), "content": plist})
        # Listed because it is run: an agent already loaded under this
        # label is unloaded first. Its failure is expected on a first
        # install and is not an error.
        result["actions"].append(
            {"run": ["launchctl", "unload", str(plist_path)]}
        )
        result["actions"].append(
            {"run": ["launchctl", "load", "-w", str(plist_path)]}
        )
        if not dry_run:
            # Read before anything changes: a reinstall launchd does not
            # take puts this back exactly as it was.
            try:
                previous: bytes | None = plist_path.read_bytes()
            except FileNotFoundError:
                previous = None
            except OSError as exc:
                result["error"] = (
                    f"cannot read the existing agent file {plist_path}, which "
                    f"a failed reinstall would have to put back: {exc}. The "
                    "scheduler was not changed."
                )
                return result
            if not _prepare_record():
                return result

            def _launchd_failure(message: str, *, loaded_new: bool) -> None:
                _mark_scheduler_failure(
                    _restore_agent(
                        plist_path, previous, message, loaded_new=loaded_new,
                    )
                )

            try:
                plist_path.parent.mkdir(parents=True, exist_ok=True)
                _replace_file(plist_path, plist.encode("utf-8"))
            except OSError as exc:
                # The file is replaced in one step or not at all, and
                # launchd has not been asked anything yet: an agent loaded
                # before runs on from its own file. Undoing a later
                # failure unloads first, which here stopped a working
                # scheduled sync over a write that never happened. Its
                # record still describes it, so that goes back too.
                if record_staged and _unstage_record():
                    record_staged = False
                _mark_scheduler_failure(
                    f"{str(exc) or type(exc).__name__}; the new agent file "
                    "could not be written, so the scheduler was not changed"
                )
                return result
            try:
                # A stale agent with the same label must be unloaded first;
                # failure here just means nothing was loaded.
                unload = _run(["launchctl", "unload", str(plist_path)])
            except (OSError, subprocess.TimeoutExpired) as exc:
                _launchd_failure(str(exc) or type(exc).__name__, loaded_new=False)
                return result
            # The legacy unload exits 0 whether or not it stopped anything.
            # An agent still loaded under this label makes the load below
            # fail, and the listing after it would then name the old job as
            # though it were the new one: the new agent is loaded only once
            # launchd has stopped listing the label.
            state, listing_error, _ = _macos_state()
            if state != "absent":
                said = _launchctl_said(unload, "launchctl unload")
                if state == "installed":
                    why = (
                        f"launchd still lists {MACOS_LABEL} after unloading "
                        f"it ({said}), so the new agent was not loaded"
                    )
                else:
                    why = (
                        "cannot tell whether launchd still holds a job under "
                        f"{MACOS_LABEL}, because its job listing could not be "
                        f"read ({listing_error}), so the new agent was not "
                        "loaded"
                    )
                _launchd_failure(why, loaded_new=False)
                return result
            try:
                proc = _run(["launchctl", "load", "-w", str(plist_path)])
            except (OSError, subprocess.TimeoutExpired) as exc:
                _launchd_failure(str(exc) or type(exc).__name__, loaded_new=True)
                return result
            if proc.returncode != 0:
                _launchd_failure(
                    _failure_text(proc, "launchctl load"), loaded_new=True,
                )
                return result
            # The legacy load exits 0 whatever happened (its manual says
            # only improper usage makes it fail) and prints why it failed
            # instead, so only launchd's own listing says it worked.
            state, listing_error, _ = _macos_state()
            if state != "installed":
                said = _launchctl_said(proc, "launchctl load")
                if state == "absent":
                    why = (
                        f"launchd does not list {MACOS_LABEL} after loading "
                        f"it ({said})"
                    )
                else:
                    why = (
                        f"cannot tell whether launchd loaded {MACOS_LABEL}, "
                        "because its job listing could not be read "
                        f"({listing_error}); {said}"
                    )
                _launchd_failure(why, loaded_new=True)
                return result

    else:
        if not shutil.which("systemctl"):
            result["method"] = "none"
            result["error"] = (
                "no user systemd found; schedule it with cron instead. As "
                "the command of a crontab entry (cron runs it with /bin/sh, "
                "and a % there is written \\%): "
                f"{render_crontab_command(command)}"
            )
            return result
        unit_dir = _linux_unit_dir()
        service_path = unit_dir / f"{LINUX_UNIT}.service"
        timer_path = unit_dir / f"{LINUX_UNIT}.timer"
        result["method"] = "systemd-user"
        try:
            exec_start = _systemd_exec_start(command)
        except ValueError as exc:
            # Refused here, before anything is written: a unit systemd
            # will not load is a job that never runs, reported nowhere.
            result["error"] = str(exc)
            return result
        service = _LINUX_SERVICE_TEMPLATE.format(exec_start=exec_start)
        result["jitter_seconds"] = jitter_seconds(result["method"])
        timer = _LINUX_TIMER_TEMPLATE.format(
            interval_minutes=interval_minutes,
            jitter_seconds=result["jitter_seconds"],
        )
        enable = [
            "systemctl", "--user", "enable", "--now", f"{LINUX_UNIT}.timer",
        ]
        result["actions"].append(
            {"write": str(service_path), "content": service}
        )
        result["actions"].append({"write": str(timer_path), "content": timer})
        result["actions"].append({"run": ["systemctl", "--user", "daemon-reload"]})
        result["actions"].append({"run": enable})
        if not dry_run:
            if not _prepare_record():
                return result
            try:
                unit_dir.mkdir(parents=True, exist_ok=True)
                service_path.write_text(service, encoding="utf-8")
                timer_path.write_text(timer, encoding="utf-8")
                reload = _run(["systemctl", "--user", "daemon-reload"])
                # Without the reload systemd still holds the units it read
                # before: enabling would start the old timer, or none.
                proc = _run(enable) if reload.returncode == 0 else None
            except (OSError, subprocess.TimeoutExpired) as exc:
                _mark_scheduler_failure(str(exc) or type(exc).__name__)
                return result
            if proc is None:
                _mark_scheduler_failure(
                    "systemd did not reload its unit files, so the timer was "
                    "not enabled: "
                    + _failure_text(reload, "systemctl --user daemon-reload")
                )
                return result
            if proc.returncode != 0:
                _mark_scheduler_failure(
                    _failure_text(proc, "systemctl --user enable")
                )
                return result

    if not dry_run:
        # The scheduler entry is already registered at this point, so a
        # failed record write must never escape as an exception — the
        # caller would get no structured result while the job silently
        # stays active. A prior record was quarantined before the scheduler
        # mutation, so a failed rewrite cannot leave old metadata looking
        # current to subsequent status calls.
        result["installed"] = True
        record: dict[str, Any] = {
            "platform": platform,
            "method": result["method"],
            "interval_minutes": interval_minutes,
            "jitter_seconds": result["jitter_seconds"],
            "command": command,
            "installed_at": int(time.time()),
            **binding,
        }
        try:
            _write_record(record)
            result["record_written"] = True
            result["record_stale"] = False
            try:
                _stale_record_path().unlink(missing_ok=True)
            except OSError as exc:
                # The new record is authoritative, so a leftover quarantine
                # file is harmless but should still be visible to callers.
                result["record_cleanup_error"] = (
                    "the new local auto-sync record was written, but old "
                    f"quarantined metadata could not be deleted: {exc}"
                )
        except OSError as exc:
            result["record_written"] = False
            stale_marker, stale_error = _stale_record_state()
            result["record_stale"] = record_staged or stale_marker
            detail = (
                "the previous record was invalidated before registration"
                if result["record_stale"]
                else "no current local record is available"
            )
            result["record_error"] = (
                "the scheduler entry was registered, but the local "
                f"auto-sync record could not be written: {exc}. "
                f"Because {detail}, 'worsaga auto-sync status' will omit "
                "interval/command detail; scheduler state is still queried "
                "live."
            )
            if stale_error:
                result["record_error"] += (
                    " The invalidated record could not be inspected: "
                    f"{stale_error}."
                )
        # Schedulers can accept a registration without guaranteeing the
        # job will run (schtasks documents this explicitly), so re-query
        # immediately instead of trusting the create call alone.
        result["verified"] = bool(autosync_status().get("installed"))
        if not result["verified"]:
            result["warning"] = (
                "the scheduler does not report the job as registered "
                "after install; check it manually"
            )
    return result


# ── Status ───────────────────────────────────────────────────────


#: Windows' code for "The system cannot find the file specified", which is
#: how the Task Scheduler answers for a task it does not have.
_ERROR_FILE_NOT_FOUND = 2


def _windows_error_text(code: int) -> str | None:
    """Return Windows' own sentence for *code*, in this user's language.

    ``None`` where there is none to be had, which is every other platform.
    """
    try:
        import ctypes

        text = ctypes.FormatError(code)  # type: ignore[attr-defined]
    except Exception:
        return None
    return " ".join(text.split()) or None


def _says_no_such_task(proc: subprocess.CompletedProcess) -> bool:
    """Whether ``schtasks`` answered that the task it was asked for is absent.

    Its exit code is 1 for that and for every real failure, and its
    messages are translated. The sentence is Windows' own for the error,
    though, so it is compared with what Windows says for that error here.
    It has to be all there is, after a word like "ERROR:": a message that
    does not match, or that comes with another or with a task, proves
    nothing and is not read as an answer either way.
    """
    sentence = _windows_error_text(_ERROR_FILE_NOT_FOUND)
    if proc.returncode == 0 or sentence is None:
        return False
    said = " ".join(f"{proc.stdout or ''} {proc.stderr or ''}".split()).casefold()
    before, found, after = said.partition(sentence.casefold())
    return bool(found) and not after and (
        re.fullmatch(r"(?:[^\W\d_]+ ?[:\uff1a] ?)?", before) is not None
    )


def _windows_state() -> tuple[str, str | None, dict[str, Any]]:
    """Classify the Windows task state: by name, or from the full listing.

    The task is asked for by name first. Windows can take longer over a
    listing of every task than this waits for an answer (40 seconds, for
    under 300 of them, on one PC), and there the state was always unknown:
    status had nothing to say and remove refused to remove. One task takes
    about a second.

    ``schtasks /Query /TN`` exits nonzero both for "no such task" and
    for real failures (access denied), so the exit code decides nothing
    here. What does: the task's own row, by its exact quoted CSV path
    field; Windows' own sentence for a task that is not there
    (:func:`_says_no_such_task`); and, when the answer is neither, a
    *successful* full listing that has the row or does not.
    """
    listing = ["schtasks", "/Query", "/FO", "CSV", "/NH"]
    row = f'"\\{WINDOWS_TASK_NAME}"'
    try:
        proc = _run([*listing, "/TN", f"\\{WINDOWS_TASK_NAME}"])
        if proc.returncode == 0 and row in proc.stdout:
            return "installed", None, {}
        if _says_no_such_task(proc):
            return "absent", None, {}
        proc = _run(listing)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "unknown", str(exc), {}
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        return "unknown", detail or f"schtasks exit {proc.returncode}", {}
    return ("installed" if row in proc.stdout else "absent"), None, {}


def _macos_state() -> tuple[str, str | None, dict[str, Any]]:
    """Classify the launchd job state from the full job listing.

    Queried regardless of whether the plist file exists — a job can
    stay loaded after its plist is deleted. ``launchctl list`` prints
    the label as the last column, so membership is an exact token
    match, never exit-code guesswork.
    """
    try:
        proc = _run(["launchctl", "list"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "unknown", str(exc), {}
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        return "unknown", detail or f"launchctl exit {proc.returncode}", {}
    loaded = any(
        line.split()[-1] == MACOS_LABEL
        for line in proc.stdout.splitlines()
        if line.strip()
    )
    return ("installed" if loaded else "absent"), None, {}


def _linux_state() -> tuple[str, str | None, dict[str, Any]]:
    """Classify the systemd user timer via machine-readable properties.

    ``systemctl show`` reports fixed enum values: ``LoadState=loaded``
    (registered — including enabled-but-inactive or failed timers,
    which ``is-active`` would misclassify) vs ``not-found`` (proven
    absent). ``timer_active`` reports the live ActiveState separately.
    """
    try:
        proc = _run([
            "systemctl", "--user", "show", f"{LINUX_UNIT}.timer",
            "-p", "LoadState", "-p", "ActiveState",
        ])
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "unknown", str(exc), {}
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        return "unknown", detail or f"systemctl exit {proc.returncode}", {}
    props: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            props[key.strip()] = value.strip()
    load_state = props.get("LoadState", "")
    if load_state == "not-found":
        return "absent", None, {}
    if load_state in ("loaded", "masked"):
        return "installed", None, {
            "timer_active": props.get("ActiveState") == "active",
        }
    return "unknown", f"unexpected LoadState '{load_state or '?'}'", {}


#: What a demo's status says in place of the real scheduled sync.
_DEMO_STATUS_NOTE = (
    "Demo mode registers no scheduled sync and does not look at the real "
    "one; 'worsaga auto-sync status' without --demo, and with "
    "WORSAGA_DEMO unset, reports that."
)


def autosync_status(*, demo: bool = False) -> dict[str, Any]:
    """Report whether the background sync is registered (read-only).

    *demo* reads the last sync from demo mode's own cache, as a demo
    command does everywhere else.

    ``state`` is three-valued: ``"installed"`` (the scheduler
    affirmatively lists the job), ``"absent"`` (the scheduler answered
    and the job is not there), or ``"unknown"`` (the scheduler could
    not be queried — missing binary, permissions, timeouts). Absence is
    only ever concluded from evidence that says so — a successful full
    listing without the job, Windows' own words for a task it does not
    have, or ``LoadState=not-found`` — never from a bare nonzero exit
    code. ``installed`` is the boolean ``state == "installed"``.

    ``needs_reinstall`` is present when the job is installed and its
    record could be read. True means the entry is not what an install
    from this process would register: registered is not the same as
    current, and the scheduler never updates an entry by itself.
    ``reinstall_reasons`` lists how, ``reinstall_command`` is the command
    that replaces the entry at the interval it has now, and
    ``expected_command`` (when the command is what differs) is what a new
    entry would run. ``jitter_seconds`` is the recorded start delay, read
    the way it was compared.

    In demo mode (*demo*, or ``WORSAGA_DEMO``) neither the install record
    nor the scheduler is read: they are the real account's, and named
    its site, the interpreter's path and the launchd file beside demo's
    own last sync. Demo mode cannot register a sync, so none is reported,
    with ``demo_mode`` and a ``note`` that say why.
    """
    platform = autosync_platform()
    from worsaga.demo import demo_mode_enabled

    if demo or demo_mode_enabled():
        shown: dict[str, Any] = {
            "platform": platform,
            "installed": False,
            "state": "absent",
            "method": "demo",
            "record": None,
            "record_stale": False,
            "demo_mode": True,
            "note": _DEMO_STATUS_NOTE,
        }
        _attach_last_sync(shown, demo=True)
        return shown
    record, record_error = _read_record_with_error()
    stale_record = False
    stale_error = None
    if record is None:
        stale_record, stale_error = _stale_record_state()
    result: dict[str, Any] = {
        "platform": platform,
        "installed": False,
        "state": "unknown",
        "record": None if record is None else _shown_record(record),
        "record_stale": stale_record,
    }
    if stale_record:
        stale_message = (
            "local auto-sync metadata was invalidated during an incomplete "
            "install; interval/command detail is unavailable"
        )
        record_error = (
            f"{record_error}; {stale_message}" if record_error
            else stale_message
        )
    if stale_error:
        record_error = f"{record_error}: {stale_error}"
    if record_error:
        result["record_error"] = record_error

    if platform == "windows":
        result["method"] = "schtasks"
        state, error, extra = _windows_state()
    elif platform == "macos":
        result["method"] = "launchd"
        plist_path = _macos_plist_path()
        result["plist"] = str(plist_path)
        result["plist_exists"] = plist_path.is_file()
        state, error, extra = _macos_state()
    else:
        if not shutil.which("systemctl"):
            result["method"] = "none"
            result["error"] = "systemctl not found; cannot inspect user systemd"
            _attach_last_sync(result, demo=demo)
            return result
        result["method"] = "systemd-user"
        state, error, extra = _linux_state()

    result["state"] = state
    result["installed"] = state == "installed"
    if error:
        result["error"] = error
    result.update(extra)
    if result["installed"] and record is not None:
        # Only for an entry the scheduler really lists and Worsaga has a
        # record of: with either missing there is nothing to compare, and
        # the record errors above already say so.
        reasons = _reinstall_reasons(record, result["method"])
        # Read once, here, so what is shown is what was compared: a
        # corrupt field is not printed above a warning that contradicts it.
        result["jitter_seconds"] = _recorded_jitter(record)
        result["needs_reinstall"] = bool(reasons)
        if reasons:
            result["reinstall_reasons"] = reasons
            result["reinstall_command"] = _reinstall_command(record)
            expected = sync_command()
            if not _same_command(record.get("command"), expected):
                result["expected_command"] = expected
    _attach_last_sync(result, demo=demo)
    return result


def _attach_last_sync(result: dict[str, Any], *, demo: bool = False) -> None:
    """Attach the site's most recent sync time and outcome, read-only.

    The timestamp covers **any** sync — manual or scheduled; the cache
    records no provenance — so it shows the data is moving, not that
    the scheduler specifically ran. It only ever advances on a run that
    actually synced something, so it cannot report "just now" for a site
    that has been failing all day. ``files_synced_at`` is the same for
    files, which an unattended run does not collect every time.

    ``sync_state`` adds what the timestamp alone cannot show: the last
    outcome, how many runs have failed in a row, and whether a sync whose
    credentials were rejected has paused unattended syncing altogether.
    Both readers are non-creating (status must never bring state into
    existence as a side effect) and both are skipped silently when no
    site is configured.

    *demo* reads demo mode's own cache and nothing else: the sync state
    file is the real account's record, and demo mode keeps none in it.
    """
    try:
        from worsaga.cache import read_category_synced_at, read_last_sync_at
        from worsaga.syncstate import read_site_state

        client = _local_client(demo)
        if client is None:
            return
        # The timestamp is per account (every cached row is), so it is
        # read with whatever identity this process has already verified —
        # none, offline, which the cache resolves from what it holds. The
        # circuit-breaker record is per origin, because an unattended run
        # consults it before it has an identity at all.
        ts = read_last_sync_at(
            client.base_url, principal=known_principal(client),
        )
        if ts is not None:
            result["last_sync_at"] = ts
        # A scheduled run does not collect files every time, so the last
        # sync does not say how old they are.
        files = read_category_synced_at(
            client.base_url, "files", principal=known_principal(client),
        )
        if files is not None:
            result["files_synced_at"] = files
        if demo:
            return
        state = read_site_state(canonical_origin(client.base_url))
        if state:
            result["sync_state"] = state
    except Exception:
        pass


# ── Remove ───────────────────────────────────────────────────────


_MANUAL_REMOVE_HINTS = {
    "windows": f"schtasks /Delete /F /TN {WINDOWS_TASK_NAME}",
    "macos": f"launchctl remove {MACOS_LABEL}",
    "linux": f"systemctl --user disable --now {LINUX_UNIT}.timer",
}


def remove_autosync(
    *, dry_run: bool = False, force_local: bool = False,
) -> dict[str, Any]:
    """Unregister the background sync and delete its metadata record.

    Scheduler state is treated as three-valued: *installed*, *absent*
    (the scheduler answered and knows no such job), or *unknown* (the
    scheduler could not be queried at all). A real removal aborts
    without touching anything on *unknown* — deleting local state while
    a job may still be active would orphan it.

    ``force_local=True`` is the explicit escape hatch for machines
    where the scheduler cannot be queried but stale local state must
    go: it deletes only Worsaga's own files (metadata record, plist,
    unit files), never queries or changes the scheduler, and says so
    in the result.
    """
    platform = autosync_platform()
    result: dict[str, Any] = {
        "removed": False,
        "dry_run": dry_run,
        "platform": platform,
        "actions": [],
    }

    if force_local:
        result["method"] = "local-only"
        result["scheduler_untouched"] = True
        targets = [autosync_record_path(), _stale_record_path()]
        if platform == "macos":
            targets.insert(0, _macos_plist_path())
        elif platform == "linux":
            unit_dir = _linux_unit_dir()
            targets = [
                unit_dir / f"{LINUX_UNIT}.service",
                unit_dir / f"{LINUX_UNIT}.timer",
                autosync_record_path(),
                _stale_record_path(),
            ]
        for target in targets:
            result["actions"].append({"delete": str(target)})
        if not dry_run:
            # Deletion failures stay structured: report what could not
            # be removed instead of raising mid-cleanup.
            failures = []
            for target in targets:
                try:
                    Path(target).unlink(missing_ok=True)
                except OSError as exc:
                    failures.append(f"{target}: {exc}")
            if failures:
                result["error"] = (
                    "some local files could not be deleted: "
                    + "; ".join(failures)
                )
            else:
                result["removed"] = True
        result["warning"] = (
            "--force-local does not verify or change scheduler state. "
            "If the job is still registered, remove it manually: "
            f"{_MANUAL_REMOVE_HINTS[platform]}"
        )
        return result

    status = autosync_status()
    state = status.get("state", "unknown")
    # A real removal must know the scheduler's answer. "unknown" from a
    # real backend aborts before touching anything; the no-user-systemd
    # case (method "none") is decided in the Linux branch from local
    # unit-file evidence instead.
    if state == "unknown" and status.get("method") != "none" and not dry_run:
        result["method"] = status.get("method", "")
        result["error"] = (
            "cannot determine scheduler state, so nothing was removed"
            + (f": {status['error']}" if status.get("error") else "")
        )
        return result
    was_installed = state == "installed"

    if platform == "windows":
        delete = ["schtasks", "/Delete", "/F", "/TN", WINDOWS_TASK_NAME]
        result["method"] = "schtasks"
        result["actions"].append({"run": delete})
        if not dry_run and was_installed:
            proc = _run(delete)
            if proc.returncode != 0:
                result["error"] = _failure_text(proc, "schtasks /Delete")
                return result

    elif platform == "macos":
        plist_path = _macos_plist_path()
        # A job can stay loaded after its plist was deleted; stop it by
        # label in that case instead of skipping the unload entirely.
        stop_cmd = (
            ["launchctl", "unload", "-w", str(plist_path)]
            if plist_path.is_file()
            else ["launchctl", "remove", MACOS_LABEL]
        )
        result["method"] = "launchd"
        result["actions"].append({"run": stop_cmd})
        result["actions"].append({"delete": str(plist_path)})
        if not dry_run:
            if was_installed:
                # The agent is genuinely loaded: a failed stop means
                # the job is still active — report it and change
                # nothing, rather than deleting the plist and claiming
                # success while an orphaned job keeps running.
                stop = " ".join(stop_cmd[:2])
                proc = _run(stop_cmd)
                if proc.returncode != 0:
                    result["error"] = _failure_text(proc, stop)
                    return result
                # The legacy unload exits 0 whether or not it stopped
                # anything, so only the listing says the job is gone.
                # Until it does, the agent file stays (it is what loads
                # the job at login) and so does the record.
                state, listing_error, _ = _macos_state()
                if state != "absent":
                    said = (
                        (proc.stderr or "").strip()
                        or (proc.stdout or "").strip()
                    )
                    said = f"; '{stop}' said: {said}" if said else ""
                    result["error"] = (
                        f"launchd still lists {MACOS_LABEL} after '{stop}'"
                        f"{said}, so nothing was removed"
                        if state == "installed" else
                        f"cannot tell whether '{stop}' stopped {MACOS_LABEL}, "
                        "because launchd's job listing could not be read "
                        f"({listing_error}){said}, so nothing was removed"
                    )
                    return result
            plist_path.unlink(missing_ok=True)

    else:
        unit_dir = _linux_unit_dir()
        if not shutil.which("systemctl"):
            result["method"] = "none"
            result["actions"].append({"delete": str(autosync_record_path())})
            result["actions"].append({"delete": str(_stale_record_path())})
            units_exist = (
                (unit_dir / f"{LINUX_UNIT}.service").exists()
                or (unit_dir / f"{LINUX_UNIT}.timer").exists()
            )
            # Missing unit files do not prove the timer is gone: systemd
            # can keep a loaded timer until the manager reloads, and a
            # missing systemctl binary does not mean the user manager is
            # absent. If a systemd auto-sync was ever installed here
            # (per the local record) — or the record's provenance is
            # unreadable — fail closed. Record-only success is reserved
            # for the provably clean case: no unit files and no record
            # of a systemd install.
            record = status.get("record")
            record_error = status.get("record_error")
            record_method = (
                record.get("method") if record is not None else None
            )
            record_requires_abort = (
                record is not None
                and record_method not in ("schtasks", "launchd")
            )
            if (
                units_exist or record_requires_abort or record_error
            ) and not dry_run:
                if units_exist:
                    evidence = "worsaga-autosync unit files exist"
                elif status.get("record_stale"):
                    evidence = (
                        "local auto-sync metadata was invalidated during an "
                        "incomplete install"
                    )
                elif record_error:
                    evidence = "the local auto-sync record is unreadable"
                elif record_method == "systemd-user":
                    evidence = (
                        "the local record shows a systemd auto-sync was "
                        "installed"
                    )
                else:
                    evidence = (
                        "the local auto-sync record has unknown scheduler "
                        "provenance"
                    )
                result["error"] = (
                    f"systemctl not found but {evidence}"
                    + "; cannot prove the timer is stopped, so nothing was"
                    " removed. Use 'worsaga auto-sync remove --force-local'"
                    " to delete only Worsaga's local files."
                )
                return result
            if not dry_run:
                _delete_record()
                result["removed"] = True
                result["was_installed"] = was_installed
            return result
        disable = [
            "systemctl", "--user", "disable", "--now", f"{LINUX_UNIT}.timer",
        ]
        result["method"] = "systemd-user"
        result["actions"].append({"run": disable})
        result["actions"].append(
            {"delete": str(unit_dir / f"{LINUX_UNIT}.service")}
        )
        result["actions"].append(
            {"delete": str(unit_dir / f"{LINUX_UNIT}.timer")}
        )
        result["actions"].append({"run": ["systemctl", "--user", "daemon-reload"]})
        if not dry_run:
            if was_installed:
                # Same contract as macOS: never delete unit files while
                # the timer is still active.
                proc = _run(disable)
                if proc.returncode != 0:
                    result["error"] = _failure_text(
                        proc, "systemctl --user disable",
                    )
                    return result
            (unit_dir / f"{LINUX_UNIT}.service").unlink(missing_ok=True)
            (unit_dir / f"{LINUX_UNIT}.timer").unlink(missing_ok=True)
            reload_proc = _run(["systemctl", "--user", "daemon-reload"])
            if reload_proc.returncode != 0:
                result["warning"] = (
                    "unit files removed but 'systemctl --user "
                    "daemon-reload' failed: "
                    + _failure_text(
                        reload_proc, "systemctl --user daemon-reload",
                    )
                )

    if not dry_run:
        _delete_record()
        result["removed"] = True
        result["was_installed"] = was_installed
    return result


__all__ = [
    "DEFAULT_INTERVAL_MINUTES",
    "MIN_INTERVAL_MINUTES",
    "autosync_platform",
    "autosync_record_path",
    "autosync_status",
    "install_autosync",
    "jitter_seconds",
    "preview_shell",
    "render_command",
    "render_crontab_command",
    "remove_autosync",
    "sync_command",
]
