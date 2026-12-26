"""Owner-only file and directory primitives for Worsaga's local state.

Everything Worsaga keeps on disk is either a secret (the credentials
file) or personal academic material (the sync cache, the full-text
index, downloaded course files, study packs, the auto-sync record). This
module is the single place that decides how such a file or directory
comes into existence, so no caller has to repeat the permission dance —
and so there is exactly one implementation to audit.

The rules:

- **Owner-only from birth, not from a later chmod.** Files are created
  with their final mode in the ``os.open`` call itself. A ``chmod``
  after the fact leaves a window in which a freshly created file is
  readable by every other local user, and leaves any sidecar the writer
  creates in the meantime (an SQLite rollback journal, for instance)
  untouched.
- **Atomic replacement.** :func:`write_private_file` writes a private
  sibling temp file and ``os.replace``s it over the destination, so the
  destination always holds either the old content or the new content and
  never a mixture, and a concurrent reader never sees a partial file.
  The temp file is fsynced and the containing directory is fsynced where
  the platform allows it, but this is durability on a best-effort basis,
  not a guarantee that a power failure preserves the new content.
- **No writing through a symbolic link.** The destination is inspected
  with ``lstat`` and refused unless it is absent or a regular file, and
  the temp file is created with ``O_EXCL`` (plus ``O_NOFOLLOW`` where
  the platform has it). ``os.replace`` renames over the link itself
  rather than following it, so even a link planted between the check
  and the rename cannot redirect the write. The refusal covers the final
  path component only: the *parent* directories are trusted, because a
  local user who can replace a component of your own home directory has
  already won, and defending it would mean an ``openat``/``O_DIRECTORY``
  descent that buys nothing on a personal machine.
- **Existing directories are left exactly as they are.** Only
  directories this function actually creates get the private mode; a
  directory the user has already set up (and possibly shared on
  purpose) is never chmod-ed underneath them.

On Windows POSIX modes do not exist. ``os.open`` honours nothing of its
mode but the read-only bit, and ``os.mkdir`` only the one value 0o700,
and only on current Python releases, which give such a folder a list
naming its owner rather than the account that runs Worsaga. Left alone,
a new file would take whatever access its folder passes down, and a
folder can pass down a great deal: read access for every user of the
machine on a folder made at a drive's root, or for a group some other
program added to the profile. Tightening a file after creating it is not
enough either, because Windows checks access when a handle is opened and
a handle opened in between keeps what it was given.

So every file and directory these helpers create is created *with* an
access list of its own, by ``CreateFileW`` and ``CreateDirectoryW``: full
control for the account running Worsaga, for SYSTEM and for the
Administrators group (which Windows itself relies on), and for nobody
else, with nothing inherited from the folder above. A directory passes
the same list down, so what is later created inside one Worsaga made (an
SQLite journal, a temporary file) is private from the start. An existing
database an older Worsaga wrote is given the same list when it is opened,
with its previous one put back if that fails. The limits, each reported
on stderr once per process for each folder and problem (a folder Worsaga
creates and the files it then writes there are reported separately), and
none of them an error:

- a drive with no Windows permissions at all (FAT, exFAT, some network
  shares) cannot be given any, and files there are readable by anyone
  who can use the drive;
- a change Windows refuses leaves an existing file as it was;
- a list that would shut the running process out of its own file — a
  sandbox that grants access through an extra group is the usual cause
  — is replaced at once by what the file had before: its folder's
  permissions for a new file, its previous list for an existing one;
- SQLite creates a database's journal itself, beside it, with only what
  the folder passes on: private in a folder Worsaga created, and said
  once for an existing folder that passes access on to others.

What is never done is leave something the running process cannot open:
when the previous permissions cannot be put back, or do not let the
process in either, the new file or folder is removed again and the write
fails with :class:`SecureWriteError`.

Atomicity and the symlink refusal apply on every platform.

The module also owns :func:`child_env`, the environment handed to
Worsaga's own subprocesses: a child that never needs the API token
should never be able to read it out of its own environment.
"""

from __future__ import annotations

import functools
import hashlib
import os
import re
import secrets
import stat
import sys
from pathlib import Path

#: Mode for every file Worsaga creates: read/write for the owner only.
PRIVATE_FILE_MODE = 0o600

#: Mode for every directory Worsaga creates: owner-only, and not
#: listable by anyone else (a directory listing of downloaded material
#: is itself a disclosure of what someone studies).
PRIVATE_DIR_MODE = 0o700

#: Environment variables carrying Worsaga's own secret material. They are
#: stripped from every child process environment: schedulers and desktop
#: notifiers need the ordinary environment but never the API token, and a
#: process environment is readable by other processes on some systems.
SECRET_ENV_VARS = ("WORSAGA_TOKEN",)

#: Exclusive creation, never following a final symlink, never translating
#: newlines (``O_BINARY`` matters on Windows, where the C runtime would
#: otherwise open the descriptor in text mode).
_CREATE_FLAGS = (
    os.O_CREAT
    | os.O_EXCL
    | os.O_WRONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_BINARY", 0)
)

#: Attempts to find an unused temp name before giving up. Names carry 12
#: random hex characters, so a single collision is already improbable.
_TEMP_ATTEMPTS = 8


class SecureWriteError(OSError):
    """Raised when a destination cannot be written safely.

    Subclasses :class:`OSError` so the CLI's existing top-level handler
    reports it as a one-line ``Error:`` instead of a traceback.
    """


def ensure_private_dir(
    path: str | Path, *, mode: int = PRIVATE_DIR_MODE,
) -> Path:
    """Create *path* (and missing parents) owner-only, and return it.

    Every directory this call creates is created *with* ``mode`` — not
    chmod-ed afterwards — including the intermediate ones, which
    ``Path.mkdir(parents=True)`` would otherwise create world-readable.
    Directories that already exist are returned untouched: they may be
    shared deliberately, and silently tightening someone's existing
    folder is not this function's business.
    """
    directory = Path(path)
    missing: list[Path] = []
    probe = directory
    while not probe.exists() and probe.parent != probe:
        missing.append(probe)
        probe = probe.parent
    for candidate in reversed(missing):
        try:
            _make_private_dir(candidate, mode)
        except FileExistsError:
            # Created concurrently between the probe and now.
            continue
    if not directory.is_dir():
        # Either the walk ran off the filesystem root or the path exists
        # as something else; let mkdir raise the accurate errno.
        directory.mkdir(mode=mode, parents=True, exist_ok=True)
    return directory


def open_new_private_file(
    path: str | Path, *, mode: int = PRIVATE_FILE_MODE,
) -> int:
    """Create *path* exclusively and return an open file descriptor.

    The caller owns the descriptor and must close it. ``FileExistsError``
    propagates unchanged so callers racing for a name (reserving a
    download destination, picking a temp name) can retry.

    On Windows the file is created with its own access list, so it is
    never under the folder's permissions, not even for the moment
    between creating it and writing to it (see the module docstring).
    """
    if _ON_WINDOWS:
        return _create_file_on_windows(Path(path), mode)
    return os.open(path, _CREATE_FLAGS, mode)


def _make_private_dir(path: Path, mode: int) -> None:
    """Create one directory owner-only; ``FileExistsError`` if it is there."""
    if _ON_WINDOWS:
        _create_dir_on_windows(path, mode)
        return
    os.mkdir(path, mode)


def ensure_private_file(
    path: str | Path, *, mode: int = PRIVATE_FILE_MODE,
) -> Path:
    """Make sure *path* exists as an owner-only regular file.

    Used for files a library creates and manages itself — an SQLite
    database, whose connection must open the path directly. Creating the
    file here first means SQLite finds an existing file and inherits its
    mode for the database *and* its rollback journal, rather than
    creating both world-readable and leaving a chmod to catch up.

    A destination that already exists as a symbolic link (or anything
    other than a regular file) raises :class:`SecureWriteError` — the
    caller is about to hand the path to SQLite, which *would* follow it,
    so quietly declining to chmod is not enough. A regular file is
    tightened to *mode* on a best-effort basis (a database written by an
    older Worsaga is still holding course data), and only that step is
    non-fatal: a filesystem without permissions is no reason to refuse to
    open the cache.

    On Windows SQLite creates the journal beside the database itself,
    with nothing but what the folder passes on to a new file. A folder
    this call creates passes on the private list, so the journal is
    private too; an existing folder that passes on access for anyone
    else is reported once per process (see
    :func:`_warn_if_folder_shares`), and the database is opened all the
    same.
    """
    target = Path(path)
    existed = target.parent.is_dir()
    ensure_private_dir(target.parent)
    if _ON_WINDOWS and existed:
        _warn_if_folder_shares(target)
    try:
        os.close(open_new_private_file(target, mode=mode))
        return target
    except FileExistsError:
        pass
    except OSError:
        # Windows reports EACCES rather than EEXIST when the path is an
        # existing directory. Let the destination check give the accurate
        # answer first; if it finds nothing wrong, the original error is
        # the real one.
        _refuse_unsafe_destination(target)
        raise
    _refuse_unsafe_destination(target)
    try:
        os.chmod(target, mode)
    except OSError:
        pass
    # The Windows counterpart of the chmod: a database an older Worsaga
    # wrote is still worth tightening, and one that cannot be is still
    # worth opening, so a failure is a warning, never an error.
    if _ON_WINDOWS:
        _tighten_existing(target)
    return target


def warn_if_journal_shared(database: str | Path) -> None:
    """Say once if SQLite's journal beside the existing *database* will not be private.

    :func:`ensure_private_file` says it for every database opened through
    it. This is for a writer that opens one already there without it (a
    purge removing some accounts' rows, which writes a journal as it
    deletes and rebuilds), so a folder passing access on to other
    accounts is reported there too. Windows only: elsewhere SQLite gives
    the journal the database's own mode.
    """
    if _ON_WINDOWS:
        _warn_if_folder_shares(Path(database))


def write_private_file(
    path: str | Path,
    data: bytes | str,
    *,
    mode: int = PRIVATE_FILE_MODE,
) -> Path:
    """Write *data* to *path* atomically, owner-only, and return the path.

    Text is encoded UTF-8 and written byte-for-byte (no newline
    translation, so a file written on Windows reads back identically
    everywhere). The bytes land in a private sibling temp file that is
    fsynced and then renamed over the destination, so the destination is
    either the old content or the new content and never a mixture.

    Raises :class:`SecureWriteError` if the destination exists as
    anything other than a regular file — a symlink there would otherwise
    redirect a credentials write to a location the user did not choose.
    """
    dest = Path(path)
    payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    _refuse_unsafe_destination(dest)
    ensure_private_dir(dest.parent)

    fd, tmp_path = _create_private_temp(dest, mode)
    try:
        try:
            handle = os.fdopen(fd, "wb")
        except BaseException:
            # fdopen did not take ownership of the descriptor, so this is
            # the only place left that can close it.
            os.close(fd)
            raise
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    _fsync_directory(dest.parent)
    return dest


def prepare_private_destination(path: str | Path) -> Path:
    """Check that :func:`write_private_file` can write *path*, ahead of time.

    For a caller with something to do first that is harder to undo than
    a refused write — putting a token in the credential store before the
    config file that names it. Refuses a destination that is a symbolic
    link or not a regular file, as the writer would, and creates the
    folder (owner-only) if it is missing. Writes nothing to *path*.
    """
    dest = Path(path)
    _refuse_unsafe_destination(dest)
    ensure_private_dir(dest.parent)
    return dest


def child_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment for a child process with secrets removed.

    Everything else is kept: ``schtasks``, ``launchctl``, ``systemctl``,
    ``powershell``, and ``notify-send`` all need the ordinary
    environment (``PATH``, ``SystemRoot``, ``DISPLAY``,
    ``DBUS_SESSION_BUS_ADDRESS``) to work at all. Only the variables in
    :data:`SECRET_ENV_VARS` are dropped, because no Worsaga child process
    has any use for the Moodle token.
    """
    source = os.environ if env is None else env
    return {
        name: value
        for name, value in source.items()
        if name not in SECRET_ENV_VARS
    }


def _refuse_unsafe_destination(dest: Path) -> None:
    """Raise unless *dest* is absent or an ordinary regular file."""
    try:
        info = os.lstat(dest)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SecureWriteError(
            f"cannot inspect '{dest}' before writing it: {exc}"
        ) from exc
    if stat.S_ISLNK(info.st_mode):
        raise SecureWriteError(
            f"refusing to write '{dest}': it is a symbolic link, and "
            "following it would write Worsaga's private data to a "
            "location you did not choose. Remove the link (or point "
            "Worsaga at the real path) and try again."
        )
    if not stat.S_ISREG(info.st_mode):
        raise SecureWriteError(
            f"refusing to write '{dest}': it exists and is not a regular "
            "file."
        )


def _fsync_directory(directory: Path) -> None:
    """Best-effort fsync of the directory holding a just-renamed file.

    Without it the *rename* can still be lost to a power failure even
    though the file's own bytes reached the disk. Plenty of platforms
    refuse to open a directory this way — Windows has no equivalent at
    all, and some filesystems return EINVAL — so every failure is
    ignored: this is a durability improvement, never a correctness
    requirement, and the atomicity guarantee does not depend on it.
    """
    try:
        fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def open_private_temp(
    dest: str | Path, *, suffix: str = ".tmp", mode: int = PRIVATE_FILE_MODE,
) -> tuple[int, Path]:
    """Create a private temp file beside *dest*; return ``(fd, path)``.

    For a caller that writes the bytes itself and then renames the file
    over *dest*, as :func:`write_private_file` does: the name is
    ``<dest name>.<random>`` plus *suffix*, created exclusively by
    :func:`open_new_private_file`, so it is owner-only from the first
    moment on every platform. The caller owns the descriptor and the
    file, and removes the file if it does not rename it.
    """
    return _create_private_temp(Path(dest), mode, suffix=suffix)


def _create_private_temp(
    dest: Path, mode: int, *, suffix: str = ".tmp",
) -> tuple[int, Path]:
    """Create a private temp file beside *dest*; return ``(fd, path)``.

    A sibling (not the system temp directory) so the later
    ``os.replace`` stays on one filesystem and therefore stays atomic.
    """
    last_error: OSError | None = None
    for _ in range(_TEMP_ATTEMPTS):
        candidate = dest.with_name(f"{dest.name}.{secrets.token_hex(6)}{suffix}")
        try:
            return open_new_private_file(candidate, mode=mode), candidate
        except FileExistsError as exc:
            last_error = exc
            continue
    raise SecureWriteError(
        f"could not create a private temporary file next to '{dest}'"
    ) from last_error


# ── Windows access lists ──────────────────────────────────────────

#: Whether the access-list code runs at all. The platform, not ``os.name``,
#: and fixed at import: the Windows API is only there to call on Windows.
_ON_WINDOWS = sys.platform == "win32"

#: Problems already reported this process, so one FAT drive or one
#: unusual folder is one warning rather than one per file written there.
_reported_access_problems: set[str] = set()

#: Whether those warnings name the folder. Not while the MCP server serves
#: (:func:`worsaga.mcp_server.main`): its stderr is a host's log, which
#: names no place on this computer, and 'worsaga config' says where.
folder_in_warnings = True

_SE_FILE_OBJECT = 1
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000
_FILE_PERSISTENT_ACLS = 0x00000008
_ERROR_ACCESS_DENIED = 5
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_WRITE_DAC = 0x00040000
#: List, add a file, add a directory, delete a child: what a store
#: directory is used for.
_DIRECTORY_USE = 0x0001 | 0x0002 | 0x0004 | 0x0040
_SHARE_ALL = 0x1 | 0x2 | 0x4
#: What ``os.open`` shares a file it opens with: readers and writers.
_SHARE_READ_WRITE = 0x1 | 0x2
_CREATE_NEW = 1
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
#: Act on a final symbolic link itself rather than what it points at,
#: the counterpart of ``O_NOFOLLOW``.
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000

#: SYSTEM and the local Administrators group, by their SDDL names. Windows
#: services (backup, indexing, malware scanning) run as one or the other,
#: and both can take ownership of any file anyway, so leaving them out
#: would break things without keeping anything from them.
_ALWAYS_ALLOWED = ("SY", "BA")

#: The same two by number, for comparing with what a list says.
_ALWAYS_ALLOWED_SIDS = ("S-1-5-18", "S-1-5-32-544")


def _warn_unprotected(path: Path, problem: str, *, directory: bool) -> None:
    """Report *problem* for *path* (see :func:`_report_access_problem`)."""
    _report_access_problem(Path(path), problem, directory=directory)


def _no_permissions_here(path: Path) -> str | None:
    """Why a new *path* cannot be given a list at all, or None if it can.

    Asked before anything is created, so a drive without permissions, or
    a Windows API that will not load, costs nothing but the warning.
    """
    try:
        keeps, filesystem = _volume_keeps_permissions(path)
        if keeps:
            _account_sid()
    except Exception as exc:  # noqa: BLE001 - a missing API is not fatal
        return (
            "the Windows permission functions could not be used "
            f"({type(exc).__name__})"
        )
    if not keeps:
        return (
            f"it is on a {filesystem or 'drive'} volume, which has no "
            "Windows file permissions"
        )
    return None


def _private_sddl(*, directory: bool) -> str:
    """The private list: this account, SYSTEM, Administrators; nothing else.

    Only the account the process runs as, never the restricting SIDs of a
    restricted token: those can name broad groups (Everyone, for one),
    and an allow entry for them is an allow entry for every process in
    them. A restricted process that the list shuts out is caught by the
    usability check that follows every change.
    """
    inherit = "OICI" if directory else ""
    return "D:P" + "".join(
        f"(A;{inherit};FA;;;{sid})" for sid in (*_ALWAYS_ALLOWED, _account_sid())
    )


class _SecurityAttributes:
    """Build a ``SECURITY_ATTRIBUTES`` holding a converted descriptor."""

    def __init__(self, api, sddl: str):
        ctypes = api.ctypes
        self._api = api
        self.descriptor = ctypes.c_void_p()
        if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(self.descriptor), None,
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        self.value = api.SECURITY_ATTRIBUTES(
            ctypes.sizeof(api.SECURITY_ATTRIBUTES), self.descriptor, False,
        )

    def close(self) -> None:
        if self.descriptor:
            self._api.LocalFree(self.descriptor)
            self.descriptor = self._api.ctypes.c_void_p()


def _os_error(api, code: int, path: Path) -> OSError:
    """The ``OSError`` (subclass chosen by Windows error code) for *code*."""
    return OSError(0, api.FormatError(code).strip(), str(path), code)


def _prepare_private(path: Path, *, directory: bool):
    """``((api, attributes), None)`` to create *path* with, or ``(None, why not)``."""
    problem = _no_permissions_here(path)
    if problem:
        return None, problem
    try:
        api = _win32()
        return (api, _SecurityAttributes(api, _private_sddl(directory=directory))), None
    except Exception as exc:  # noqa: BLE001 - a missing API is not fatal
        return None, (
            "the Windows permission functions could not be used "
            f"({type(exc).__name__})"
        )


def _create_file_on_windows(path: Path, mode: int) -> int:
    """:func:`open_new_private_file` on Windows: private from creation."""
    prepared, problem = _prepare_private(path, directory=False)
    if prepared is None:
        fd = os.open(path, _CREATE_FLAGS, mode)
        _warn_unprotected(path, problem, directory=False)
        return fd
    api, attributes = prepared
    try:
        # Write access for the caller, and WRITE_DAC so that this handle
        # can put the folder's permissions back if the list turns out to
        # shut the process out: the creator gets what it asks for
        # whatever the new list says, and a fresh open by name does not.
        handle = api.CreateFileW(
            str(path), _GENERIC_WRITE | _WRITE_DAC, _SHARE_READ_WRITE,
            api.ctypes.byref(attributes.value), _CREATE_NEW,
            _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT, None,
        )
        failure = api.ctypes.get_last_error()
    finally:
        attributes.close()
    if handle is None or handle == api.INVALID_HANDLE:
        raise _os_error(api, failure, path)
    owned = True
    try:
        if not _still_usable(path, directory=False):
            _fall_back_to_folder(api, handle, path)
        fd = api.msvcrt.open_osfhandle(
            handle, os.O_WRONLY | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOINHERIT", 0),
        )
        owned = False
    finally:
        if owned:
            api.CloseHandle(handle)
            _remove_quietly(path)
    return fd


def _fall_back_to_folder(api, handle, path: Path) -> None:
    """Give a new file its folder's permissions, through its own handle.

    For a process the private list shuts out of its own file. That is
    what the file would have had without Worsaga, so it is said once and
    the write goes on, unless even that leaves the process unable to
    open the file by name, in which case it is no use to anybody and
    :class:`SecureWriteError` is raised (the caller removes it).
    """
    error = _set_dacl_on_handle(api, handle, "D:", protect=False)
    if error:
        raise SecureWriteError(
            f"could not create '{path}' so that this process can use it: "
            "the private permissions would have shut it out, and the "
            "folder's permissions could not be put back "
            f"({api.FormatError(error).strip()})"
        )
    if not _still_usable(path, directory=False):
        raise SecureWriteError(
            f"could not create '{path}' so that this process can use it: "
            "neither the private permissions nor the folder's own let it "
            "open the file again"
        )
    _warn_unprotected(
        path,
        "the private permissions would have shut this process out of it, "
        "so they were not kept",
        directory=False,
    )


def _create_dir_on_windows(path: Path, mode: int) -> None:
    """One directory of :func:`ensure_private_dir` on Windows."""
    prepared, problem = _prepare_private(path, directory=True)
    if prepared is None:
        os.mkdir(path, mode)
        _warn_unprotected(path, problem, directory=True)
        return
    api, attributes = prepared
    try:
        made = api.CreateDirectoryW(str(path), api.ctypes.byref(attributes.value))
        failure = api.ctypes.get_last_error()
    finally:
        attributes.close()
    if not made:
        raise _os_error(api, failure, path)
    if _still_usable(path, directory=True):
        return
    # No handle to fix it through, but the owner may always change the
    # list, and this process's account owns what it has just created.
    error = _set_dacl(path, "D:", protect=False)
    if not error and _still_usable(path, directory=True):
        _warn_unprotected(
            path,
            "the private permissions would have shut this process out of "
            "it, so they were not kept",
            directory=True,
        )
        return
    try:
        os.rmdir(path)
    except OSError:
        raise SecureWriteError(
            f"created the folder '{path}', but neither the private "
            "permissions nor the folder above's let this process use it, "
            "and it could not be removed again"
        ) from None
    raise SecureWriteError(
        f"could not create the folder '{path}' so that this process can "
        "use it: neither the private permissions nor the folder above's "
        "let it in"
    )


def _remove_quietly(path: Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _tighten_existing(path: Path) -> None:
    """Give an existing file the private list, keeping what it had on failure.

    Reported on stderr, never raised, unless the private list shut this
    process out and the previous one could not be put back, or was put
    back and still does not let it in: a file left that way is one the
    caller is about to fail to open, and an error that says why is better
    than that failure.
    """
    try:
        problem = _tighten_on_windows(path)
    except SecureWriteError:
        raise
    except Exception as exc:  # noqa: BLE001 - a missing API is not fatal
        problem = (
            "the Windows permission functions could not be used "
            f"({type(exc).__name__})"
        )
    if problem:
        _warn_unprotected(path, problem, directory=False)


def _tighten_on_windows(path: Path) -> str | None:
    """Apply the private list to an existing *path*; return a problem or None."""
    problem = _no_permissions_here(path)
    if problem:
        return problem
    if private_to_this_account(path):
        return None
    original = _dacl_text(path)
    if not original:
        return "its current permissions could not be read, so they were left as they are"
    error = _set_dacl(path, _private_sddl(directory=False), protect=True)
    if error:
        return (
            "Windows refused to change its permissions "
            f"({_win32().FormatError(error).strip()})"
        )
    try:
        usable = _still_usable(path, directory=False)
    except BaseException as exc:
        # The new list is kept only once it is known to let this process
        # in: whatever stopped the check, what was there goes back.
        if _set_dacl(path, original, protect=_is_protected(original)) and (
            isinstance(exc, Exception)
        ):
            raise SecureWriteError(
                f"checking the private permissions given to '{path}' failed, "
                "and its previous permissions could not be put back"
            ) from exc
        raise
    if usable:
        return None
    # Something about this process (a restricted token, an app container)
    # needs an entry the list just removed: put back exactly what was
    # there, and check that it worked.
    error = _set_dacl(path, original, protect=_is_protected(original))
    if error:
        raise SecureWriteError(
            f"the private permissions would have shut this process out of "
            f"'{path}', and its previous permissions could not be put back "
            f"({_win32().FormatError(error).strip()})"
        )
    try:
        restored = _still_usable(path, directory=False)
    except Exception:  # noqa: BLE001 - a restore not shown to work is not one
        restored = False
    if not restored:
        raise SecureWriteError(
            f"the private permissions would have shut this process out of "
            f"'{path}', and with its previous permissions put back it still "
            "cannot be opened"
        )
    return (
        "the private permissions would have shut this process out of it, "
        "so its previous permissions were put back"
    )


def _is_protected(sddl: str) -> bool:
    """Whether an SDDL access list blocks what its folder passes down."""
    return "P" in sddl[2:].split("(", 1)[0]


#: Who an entry a folder passes on may name and still leave a new file
#: private: CREATOR OWNER becomes the file's creator, and OWNER RIGHTS
#: applies to its owner, both the account running Worsaga.
_PASSED_ON_TO_THE_CREATOR = ("S-1-3-0", "S-1-3-4")


def _folder_shares_new_files(folder: Path) -> bool:
    """Whether a file created in *folder* would let anyone else in.

    From the entries the folder passes on to files (``OI``): any allow
    entry for an account other than this one, SYSTEM and Administrators
    (or the creator and owner they become) does, and so does a list that
    cannot be read entry by entry. A folder that passes nothing on gives
    a new file the creating process's own default list. False where
    nothing can be read at all: the volume's own warning covers that.
    """
    text = _dacl_text(folder)
    if not text or not text.startswith("D:"):
        return False
    parsed = _dacl_entries(text)
    if parsed is None:
        return True
    allowed = {*_ALWAYS_ALLOWED_SIDS, *_PASSED_ON_TO_THE_CREATOR, _account_sid()}
    for kind, flags, _rights, account in parsed[1]:
        if "OI" not in flags or kind == "D":
            continue
        if kind != "A" or _numeric_sid(account) not in allowed:
            return True
    return False


#: What a notice about this computer, not about a site, is recorded under.
_THIS_COMPUTER = "this-computer"


def _warn_if_folder_shares(database: Path) -> None:
    """Say once if SQLite's journal beside *database* will not be private.

    Once for each folder, on whichever command meets it first: this is
    asked every time a store is opened, and said every time it was on
    every line of a session. It is recorded with the other notices that
    are given once (:mod:`worsaga.notices`), and 'worsaga doctor' goes on
    saying which files other accounts can read.

    SQLite creates the journal itself, with no access list of its own, so
    it gets what the folder passes on: in a folder Worsaga did not create
    (an override pointing into one), that can be read access for other
    accounts, while the journal holds what is being written. A warning
    rather than a refusal: the folder was chosen, the database itself is
    private, and the journal exists only while a write is under way.
    """
    try:
        if _no_permissions_here(database) or not _folder_shares_new_files(
            database.parent,
        ):
            return
    except Exception:  # noqa: BLE001 - a question, never a failure
        return
    from worsaga.notices import give_once

    folder = os.path.normcase(os.path.abspath(database.parent))
    about = "shared_folder_" + hashlib.sha256(
        folder.encode("utf-8", "surrogatepass"),
    ).hexdigest()[:16]
    give_once(_THIS_COMPUTER, about, lambda _stream: _warn_unprotected(
        database,
        "SQLite creates the journal it keeps beside a database there itself, "
        "with only what the folder passes on, which lets other accounts in",
        directory=False,
    ))


def _report_access_problem(path: Path, problem: str, *, directory: bool) -> None:
    """Say once per folder and problem that what is there kept loose access.

    Named by folder: the file is often a temporary one about to be
    renamed, whose name would mean nothing to anyone reading this.
    """
    folder = path if directory else path.parent
    subject = (
        f"the folder '{folder}'" if directory
        else f"the files it writes in '{folder}'"
    )
    key = f"{subject}\0{problem}"
    if key in _reported_access_problems:
        return
    _reported_access_problems.add(key)
    consequence = (
        "It keeps the permissions of the folder above it" if directory
        else "They keep the permissions they would have had without Worsaga"
    )
    where = ""
    if not folder_in_warnings:
        # Reported once per folder all the same, as the key above says.
        subject = (
            "one of the folders it keeps files in" if directory
            else "the files it writes in one of its folders"
        )
        where = " Running 'worsaga config' in a terminal shows where they are."
    if sys.stderr is None:
        # print() would write to stdout, which for the MCP server is the
        # protocol.
        return
    print(
        f"Warning: Worsaga could not limit {subject} to your Windows "
        f"account: {problem}. {consequence}, so anyone allowed to read "
        f"there can read what Worsaga keeps in it.{where}",
        file=sys.stderr,
    )


@functools.lru_cache(maxsize=1)
def _win32():
    """Load the Windows API functions used here, with their signatures."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    pvoid = ctypes.c_void_p

    def sign(function, restype, *argtypes):
        function.restype = restype
        function.argtypes = list(argtypes)
        return function

    class _Api:
        pass

    class SECURITY_ATTRIBUTES(ctypes.Structure):  # noqa: N801 - the API's name
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", pvoid),
            ("bInheritHandle", wintypes.BOOL),
        ]

    api = _Api()
    api.ctypes = ctypes
    api.wintypes = wintypes
    api.msvcrt = msvcrt
    api.SECURITY_ATTRIBUTES = SECURITY_ATTRIBUTES
    api.INVALID_HANDLE = ctypes.c_void_p(-1).value
    api.FormatError = ctypes.FormatError
    api.GetCurrentProcess = sign(kernel32.GetCurrentProcess, wintypes.HANDLE)
    api.CloseHandle = sign(kernel32.CloseHandle, wintypes.BOOL, wintypes.HANDLE)
    api.LocalFree = sign(kernel32.LocalFree, pvoid, pvoid)
    api.CreateFileW = sign(
        kernel32.CreateFileW, wintypes.HANDLE, wintypes.LPCWSTR,
        wintypes.DWORD, wintypes.DWORD, pvoid, wintypes.DWORD,
        wintypes.DWORD, wintypes.HANDLE,
    )
    api.CreateDirectoryW = sign(
        kernel32.CreateDirectoryW, wintypes.BOOL, wintypes.LPCWSTR, pvoid,
    )
    api.ConvertStringSidToSidW = sign(
        advapi32.ConvertStringSidToSidW, wintypes.BOOL, wintypes.LPCWSTR,
        ctypes.POINTER(pvoid),
    )
    api.SetSecurityInfo = sign(
        advapi32.SetSecurityInfo, wintypes.DWORD, wintypes.HANDLE,
        ctypes.c_int, wintypes.DWORD, pvoid, pvoid, pvoid, pvoid,
    )
    api.GetVolumePathNameW = sign(
        kernel32.GetVolumePathNameW, wintypes.BOOL, wintypes.LPCWSTR,
        wintypes.LPWSTR, wintypes.DWORD,
    )
    api.GetVolumeInformationW = sign(
        kernel32.GetVolumeInformationW, wintypes.BOOL, wintypes.LPCWSTR,
        wintypes.LPWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR, wintypes.DWORD,
    )
    api.OpenProcessToken = sign(
        advapi32.OpenProcessToken, wintypes.BOOL, wintypes.HANDLE,
        wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
    )
    api.GetTokenInformation = sign(
        advapi32.GetTokenInformation, wintypes.BOOL, wintypes.HANDLE,
        ctypes.c_int, pvoid, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    )
    api.ConvertSidToStringSidW = sign(
        advapi32.ConvertSidToStringSidW, wintypes.BOOL, pvoid,
        ctypes.POINTER(wintypes.LPWSTR),
    )
    api.ConvertStringSecurityDescriptorToSecurityDescriptorW = sign(
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW,
        wintypes.BOOL, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.POINTER(pvoid), ctypes.POINTER(wintypes.ULONG),
    )
    api.ConvertSecurityDescriptorToStringSecurityDescriptorW = sign(
        advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW,
        wintypes.BOOL, pvoid, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(wintypes.ULONG),
    )
    api.GetSecurityDescriptorDacl = sign(
        advapi32.GetSecurityDescriptorDacl, wintypes.BOOL, pvoid,
        ctypes.POINTER(wintypes.BOOL), ctypes.POINTER(pvoid),
        ctypes.POINTER(wintypes.BOOL),
    )
    api.SetNamedSecurityInfoW = sign(
        advapi32.SetNamedSecurityInfoW, wintypes.DWORD, wintypes.LPWSTR,
        ctypes.c_int, wintypes.DWORD, pvoid, pvoid, pvoid, pvoid,
    )
    api.GetNamedSecurityInfoW = sign(
        advapi32.GetNamedSecurityInfoW, wintypes.DWORD, wintypes.LPCWSTR,
        ctypes.c_int, wintypes.DWORD, ctypes.POINTER(pvoid),
        ctypes.POINTER(pvoid), ctypes.POINTER(pvoid), ctypes.POINTER(pvoid),
        ctypes.POINTER(pvoid),
    )
    return api


def _sid_text(api, sid_pointer) -> str:
    """Return a SID as its ``S-1-...`` string."""
    text = api.wintypes.LPWSTR()
    if not api.ConvertSidToStringSidW(sid_pointer, api.ctypes.byref(text)):
        raise api.ctypes.WinError(api.ctypes.get_last_error())
    try:
        return text.value
    finally:
        api.LocalFree(text)


def _token_information(api, token, kind: int):
    """Return a buffer holding one ``GetTokenInformation`` answer."""
    needed = api.wintypes.DWORD()
    # Asked first for the size only, which "fails" by design; the second
    # call's answer is the one checked.
    api.GetTokenInformation(token, kind, None, 0, api.ctypes.byref(needed))
    buffer = api.ctypes.create_string_buffer(max(needed.value, 8))
    if not api.GetTokenInformation(
        token, kind, buffer, len(buffer), api.ctypes.byref(needed),
    ):
        raise api.ctypes.WinError(api.ctypes.get_last_error())
    return buffer


@functools.lru_cache(maxsize=1)
def _account_sid() -> str:
    """The SID of the account this process runs as.

    From the process token, not the owner a new file happens to get,
    which is the Administrators group for an elevated process on some
    systems and would lock the same user out of the file once they run
    unelevated.
    """
    api = _win32()
    ctypes = api.ctypes
    token = api.wintypes.HANDLE()
    if not api.OpenProcessToken(
        api.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        user = _token_information(api, token, _TOKEN_USER)
        # TOKEN_USER starts with the SID pointer.
        return _sid_text(api, ctypes.c_void_p.from_buffer(user).value)
    finally:
        api.CloseHandle(token)


@functools.lru_cache(maxsize=64)
def _numeric_sid(name: str) -> str | None:
    """*name* (``S-1-...`` or an SDDL alias such as ``SY``) as ``S-1-...``.

    Through Windows itself, because an access list names some accounts
    by alias — the local Administrator account is ``LA``, not a number —
    and a comparison made on the text would call that a stranger. None
    for a name Windows does not know.
    """
    if name.startswith("S-"):
        return name
    api = _win32()
    ctypes = api.ctypes
    sid = ctypes.c_void_p()
    if not api.ConvertStringSidToSidW(name, ctypes.byref(sid)):
        return None
    try:
        return _sid_text(api, sid)
    finally:
        api.LocalFree(sid)


@functools.lru_cache(maxsize=32)
def _volume_facts(root: str) -> tuple[bool, str]:
    """``(keeps permissions, file system name)`` for one volume root."""
    api = _win32()
    flags = api.wintypes.DWORD()
    name = api.ctypes.create_unicode_buffer(64)
    if not api.GetVolumeInformationW(
        root, None, 0, None, None, api.ctypes.byref(flags), name, len(name),
    ):
        # Not known to lack permissions, so try; a refusal is reported.
        return True, ""
    return bool(flags.value & _FILE_PERSISTENT_ACLS), name.value


def _volume_keeps_permissions(path: Path) -> tuple[bool, str]:
    """Whether the volume holding *path* stores access lists at all."""
    return _folder_volume(str(Path(path).parent))


@functools.lru_cache(maxsize=256)
def _folder_volume(folder: str) -> tuple[bool, str]:
    """:func:`_volume_keeps_permissions` for everything in *folder*.

    Cached per folder because finding the volume is the slow part of
    the whole exercise (milliseconds, against a fraction of one for the
    change itself), and Worsaga writes into a handful of folders.
    """
    api = _win32()
    root = api.ctypes.create_unicode_buffer(1024)
    if not api.GetVolumePathNameW(folder, root, len(root)):
        return True, ""
    return _volume_facts(root.value)


def _set_dacl(path: Path, sddl: str, *, protect: bool) -> int:
    """Replace *path*'s access list with the one *sddl* describes.

    Returns the Windows error code, 0 on success. With *protect* false the
    list is merged with what the parent passes down again, which with an
    empty list (``"D:"``) restores plain inheritance.
    """
    api = _win32()
    return _apply_dacl(
        api, sddl, protect,
        lambda dacl, mode: api.SetNamedSecurityInfoW(
            str(path), _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION | mode,
            None, None, dacl, None,
        ),
    )


def _set_dacl_on_handle(api, handle, sddl: str, *, protect: bool) -> int:
    """:func:`_set_dacl` through an open handle that holds ``WRITE_DAC``."""
    return _apply_dacl(
        api, sddl, protect,
        lambda dacl, mode: api.SetSecurityInfo(
            handle, _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION | mode,
            None, None, dacl, None,
        ),
    )


def _apply_dacl(api, sddl: str, protect: bool, setter) -> int:
    """Convert *sddl*, hand its access list to *setter*; return the error code."""
    ctypes = api.ctypes
    descriptor = ctypes.c_void_p()
    if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), None,
    ):
        return ctypes.get_last_error() or 1
    try:
        present = api.wintypes.BOOL()
        dacl = ctypes.c_void_p()
        defaulted = api.wintypes.BOOL()
        if not api.GetSecurityDescriptorDacl(
            descriptor, ctypes.byref(present), ctypes.byref(dacl),
            ctypes.byref(defaulted),
        ):
            return ctypes.get_last_error() or 1
        mode = (
            _PROTECTED_DACL_SECURITY_INFORMATION if protect
            else _UNPROTECTED_DACL_SECURITY_INFORMATION
        )
        return setter(dacl, mode)
    finally:
        api.LocalFree(descriptor)


def _still_usable(path: Path, *, directory: bool) -> bool:
    """Whether this process can still use *path* the way Worsaga does.

    Opened afresh by name, which is checked against the new list, rather
    than through a descriptor already open, which is not. Only a refusal
    counts against it: a sharing conflict with a handle somebody else
    holds says nothing about the list.
    """
    api = _win32()
    access = _DIRECTORY_USE if directory else _GENERIC_READ | _GENERIC_WRITE
    flags = _FILE_FLAG_BACKUP_SEMANTICS if directory else 0
    handle = api.CreateFileW(
        str(path), access, _SHARE_ALL, None, _OPEN_EXISTING, flags, None,
    )
    if handle is None or handle == api.INVALID_HANDLE:
        return api.ctypes.get_last_error() != _ERROR_ACCESS_DENIED
    api.CloseHandle(handle)
    return True


def _dacl_text(path: str | Path) -> str | None:
    """*path*'s access list as SDDL text, or None where there is none to read."""
    if not _ON_WINDOWS:
        return None
    try:
        api = _win32()
        ctypes = api.ctypes
        descriptor = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        if api.GetNamedSecurityInfoW(
            str(path), _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION,
            None, None, ctypes.byref(dacl), None, ctypes.byref(descriptor),
        ):
            return None
        try:
            text = api.wintypes.LPWSTR()
            if not api.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                descriptor, 1, _DACL_SECURITY_INFORMATION,
                ctypes.byref(text), None,
            ):
                return None
            try:
                return text.value
            finally:
                api.LocalFree(text)
        finally:
            api.LocalFree(descriptor)
    except Exception:  # noqa: BLE001 - a question, never a failure
        return None


#: A whole access list in SDDL: ``D:``, its flags, then entries with no
#: parentheses inside them. A conditional entry, which carries an
#: expression in parentheses, does not match, and so is not understood.
_DACL_RE = re.compile(r"D:(?P<flags>[A-Z]*)(?P<aces>(?:\([^()]*\))*)")


def _dacl_entries(text: str) -> tuple[str, list[tuple[str, str, str, str]]] | None:
    """``(flags, [(type, flags, rights, account), ...])``, or None.

    None for anything not read completely: a list this cannot take apart
    entry by entry is one nobody can say is private.
    """
    whole = _DACL_RE.fullmatch(text)
    if whole is None:
        return None
    entries = []
    for body in re.findall(r"\(([^()]*)\)", whole["aces"]):
        fields = body.split(";")
        if len(fields) != 6:
            return None
        kind, flags, rights, object_type, inherited_type, account = fields
        if object_type or inherited_type or not rights or not account:
            return None
        entries.append((kind, flags, rights, account))
    return whole["flags"], entries


def private_to_this_account(path: str | Path) -> bool | None:
    """Whether *path* is readable only as the helpers here leave it.

    On Windows: True when its access list is its own (nothing inherited),
    is read completely, and every entry is a plain allow entry for this
    account, SYSTEM or Administrators, compared by number. False when
    anyone else is let in, when it still inherits, or when any entry is
    of a kind this does not read. None where the question does not apply
    — another platform, a missing file, a drive with no permissions — so
    a caller never claims what it cannot check.
    """
    text = _dacl_text(path)
    if not text or not text.startswith("D:"):
        return None
    parsed = _dacl_entries(text)
    if parsed is None:
        return False
    flags, entries = parsed
    if "P" not in flags or not entries:
        return False
    try:
        allowed = {*_ALWAYS_ALLOWED_SIDS, _account_sid()}
        return all(
            kind == "A" and _numeric_sid(account) in allowed
            for kind, _, _, account in entries
        )
    except Exception:  # noqa: BLE001 - a question, never a failure
        return False


def others_can_read(path: str | Path) -> bool | None:
    """Whether an account besides this one is allowed to read *path*.

    The administrators and the system are not counted: nothing here keeps
    a file from them. None where it cannot be told, so that nobody is
    warned about, or reassured by, an answer nothing was read for.
    """
    target = Path(path)
    if not _ON_WINDOWS:
        try:
            whole = target.resolve(strict=True)
            steps = [(whole.stat(), 0o4)]
            steps += [(folder.stat(), 0o1) for folder in whole.parents]
            return _open_to_others([
                (found.st_gid, found.st_mode, needed) for found, needed in steps
            ], alone_in=_own_group())
        except (OSError, RuntimeError):
            return None
    try:
        text = _dacl_text(target)
        parsed = _dacl_entries(text) if text and text.startswith("D:") else None
        if parsed is None:
            return None
        allowed = {
            *_ALWAYS_ALLOWED_SIDS, *_PASSED_ON_TO_THE_CREATOR, _account_sid(),
        }
        return any(
            kind == "A" and _grants_reading(rights)
            # An inherit-only entry is for what a folder will hold.
            and "IO" not in [flags[at:at + 2] for at in range(0, len(flags), 2)]
            and _numeric_sid(account) not in allowed
            for kind, flags, rights, account in parsed[1]
        )
    except Exception:  # noqa: BLE001 - a question, never a failure
        return None


def _own_group() -> int | None:
    """The group made for this account alone, as many Linux systems do."""
    try:
        import grp
        import pwd

        account = pwd.getpwuid(os.getuid())
        group = grp.getgrgid(account.pw_gid)
        if group.gr_name != account.pw_name or (
            set(group.gr_mem) - {account.pw_name}
        ):
            return None
        # Somebody else can have it as their first group, which its own
        # list of members does not say. Where the accounts cannot be
        # listed, not even this one, nobody can say it has the group to
        # itself.
        first = {
            other.pw_uid for other in pwd.getpwall()
            if other.pw_gid == account.pw_gid
        }
    except (ImportError, KeyError, OSError):
        return None
    return account.pw_gid if first == {account.pw_uid} else None


def _open_to_others(
    steps: list[tuple[int, int, int]], *, alone_in: int | None = None,
) -> bool:
    """Whether somebody else can take every one of *steps* to a file.

    A step is the group and the mode of the file or of a folder above it,
    and the permission it takes: to read the one, to enter the others. An
    account goes by a group's permissions where it is in the group and by
    everybody's where it is not, and which groups the other accounts are
    in is not known. So for each group both are tried, for all the steps
    that belong to it at once. *alone_in* is a group with nobody else in
    it.
    """
    def passes(group: int, shift: int) -> bool:
        return all(
            mode >> shift & needed for owner, mode, needed in steps
            if owner == group
        )

    return all(
        passes(group, 0) or (group != alone_in and passes(group, 3))
        for group in {group for group, _mode, _needed in steps}
    )


def _grants_reading(rights: str) -> bool:
    """Whether an access entry's *rights* include reading a file's data.

    Written as a number, "0x1200a9", or as two-letter names run together.
    "FA", full access, is one of the names and not the number 0xFA.
    """
    if rights[:2].lower() == "0x":
        try:
            return bool(int(rights, 16) & (0x1 | _GENERIC_READ | 0x10000000))
        except ValueError:
            return False
    named = {rights[at:at + 2] for at in range(0, len(rights), 2)}
    return bool(named & {"FA", "FR", "GA", "GR", "CC"})


__all__ = [
    "PRIVATE_DIR_MODE",
    "PRIVATE_FILE_MODE",
    "SECRET_ENV_VARS",
    "SecureWriteError",
    "child_env",
    "ensure_private_dir",
    "ensure_private_file",
    "open_new_private_file",
    "open_private_temp",
    "others_can_read",
    "prepare_private_destination",
    "private_to_this_account",
    "write_private_file",
]
