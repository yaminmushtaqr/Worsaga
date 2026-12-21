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

On Windows POSIX modes do not exist: ``os.open`` and ``os.mkdir`` accept
the mode argument and honour nothing but the read-only bit. Left alone,
a new file would take whatever access its folder passes down, and a
folder can pass down a great deal: read access for every user of the
machine on a folder made at a drive's root, or for a group some other
program added to the profile. So every file and directory these helpers
create is given its own access list straight after it is created, before
a byte is written to it: full control for the account running Worsaga,
for SYSTEM and for the Administrators group (which Windows itself relies
on), and for nobody else, with nothing inherited from the folder above.
A directory passes the same list down, so what is later created inside
one Worsaga made (an SQLite journal, a temporary file) is private from
the start. Three limits, all reported once per process on stderr and
none of them an error:

- a drive with no Windows permissions at all (FAT, exFAT, some network
  shares) cannot be given any, and files there are readable by anyone
  who can use the drive;
- a change Windows refuses leaves the file with its folder's permissions;
- a list that would shut the running process out of its own file — a
  sandbox that grants access through an extra group is the usual cause
  — is undone at once, for the same result.

Atomicity and the symlink refusal apply on every platform.

The module also owns :func:`child_env`, the environment handed to
Worsaga's own subprocesses: a child that never needs the API token
should never be able to read it out of its own environment.
"""

from __future__ import annotations

import functools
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
            candidate.mkdir(mode=mode)
        except FileExistsError:
            # Created concurrently between the probe and now.
            continue
        _restrict_access(candidate, directory=True)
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

    On Windows the file's access list is replaced before the descriptor
    is handed back, so nothing the caller writes is ever under the
    folder's permissions (see the module docstring).
    """
    fd = os.open(path, _CREATE_FLAGS, mode)
    _restrict_access(Path(path), directory=False)
    return fd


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
    """
    target = Path(path)
    ensure_private_dir(target.parent)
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
    # The Windows counterpart of the chmod, and as quiet: a database an
    # older Worsaga wrote is still worth tightening, and one that cannot
    # be is still worth opening.
    _restrict_access(target, directory=False, report=False)
    return target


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


def _create_private_temp(dest: Path, mode: int) -> tuple[int, Path]:
    """Create a private temp file beside *dest*; return ``(fd, path)``.

    A sibling (not the system temp directory) so the later
    ``os.replace`` stays on one filesystem and therefore stays atomic.
    """
    last_error: OSError | None = None
    for _ in range(_TEMP_ATTEMPTS):
        candidate = dest.with_name(f"{dest.name}.{secrets.token_hex(6)}.tmp")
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

_SE_FILE_OBJECT = 1
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000
_FILE_PERSISTENT_ACLS = 0x00000008
_ERROR_ACCESS_DENIED = 5
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_TOKEN_RESTRICTED_SIDS = 11
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
#: List, add a file, add a directory, delete a child: what a store
#: directory is used for.
_DIRECTORY_USE = 0x0001 | 0x0002 | 0x0004 | 0x0040
_SHARE_ALL = 0x1 | 0x2 | 0x4
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000

#: SYSTEM and the local Administrators group, by their SDDL names. Windows
#: services (backup, indexing, malware scanning) run as one or the other,
#: and both can take ownership of any file anyway, so leaving them out
#: would break things without keeping anything from them.
_ALWAYS_ALLOWED = ("SY", "BA")


def _restrict_access(
    path: Path, *, directory: bool, report: bool = True,
) -> None:
    """Give *path* an access list of its own (Windows only; never raises).

    Full control for this account, SYSTEM and Administrators, nothing
    inherited; a directory passes the same list to what is created in it.
    Whatever goes wrong is reported once on stderr when *report* is set,
    and the file keeps the permissions it was created with.
    """
    if not _ON_WINDOWS:
        return
    try:
        problem = _restrict_on_windows(path, directory=directory)
    except Exception as exc:  # noqa: BLE001 - a missing API is not fatal
        problem = (
            "the Windows permission functions could not be used "
            f"({type(exc).__name__})"
        )
    if problem and report:
        _report_access_problem(Path(path), problem, directory=directory)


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
        else "They keep that folder's permissions"
    )
    print(
        f"Warning: Worsaga could not limit {subject} to your Windows "
        f"account: {problem}. {consequence}, so anyone allowed to read "
        "there can read what Worsaga keeps in it.",
        file=sys.stderr,
    )


def _restrict_on_windows(path: Path, *, directory: bool) -> str | None:
    """Apply the private access list to *path*; return a problem or None."""
    keeps, filesystem = _volume_keeps_permissions(path)
    if not keeps:
        return (
            f"it is on a {filesystem or 'drive'} volume, which has no "
            "Windows file permissions"
        )
    inherit = "OICI" if directory else ""
    aces = "".join(
        f"(A;{inherit};FA;;;{sid})"
        for sid in (*_ALWAYS_ALLOWED, *_account_sids())
    )
    error = _set_dacl(path, f"D:P{aces}", protect=True)
    if error:
        return (
            "Windows refused to change its permissions "
            f"({_win32().FormatError(error).strip()})"
        )
    if not _still_usable(path, directory=directory):
        # Something about this process (a restricted token, an app
        # container) needs an entry the list just removed. Putting the
        # inherited permissions back is the only way not to shut it out
        # of what it has just made.
        _set_dacl(path, "D:", protect=False)
        return (
            "the private permissions would have shut this process out of "
            "it, so they were not kept"
        )
    return None


@functools.lru_cache(maxsize=1)
def _win32():
    """Load the Windows API functions used here, with their signatures."""
    import ctypes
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

    api = _Api()
    api.ctypes = ctypes
    api.wintypes = wintypes
    api.FormatError = ctypes.FormatError
    api.GetCurrentProcess = sign(kernel32.GetCurrentProcess, wintypes.HANDLE)
    api.CloseHandle = sign(kernel32.CloseHandle, wintypes.BOOL, wintypes.HANDLE)
    api.LocalFree = sign(kernel32.LocalFree, pvoid, pvoid)
    api.CreateFileW = sign(
        kernel32.CreateFileW, wintypes.HANDLE, wintypes.LPCWSTR,
        wintypes.DWORD, wintypes.DWORD, pvoid, wintypes.DWORD,
        wintypes.DWORD, wintypes.HANDLE,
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
    api.GetTokenInformation(token, kind, None, 0, api.ctypes.byref(needed))
    buffer = api.ctypes.create_string_buffer(max(needed.value, 8))
    if not api.GetTokenInformation(
        token, kind, buffer, len(buffer), api.ctypes.byref(needed),
    ):
        raise api.ctypes.WinError(api.ctypes.get_last_error())
    return buffer


@functools.lru_cache(maxsize=1)
def _account_sids() -> tuple[str, ...]:
    """The SIDs this process's own access checks need, user first.

    The account the process runs as — from the process token, not the
    owner a new file happens to get, which is the Administrators group
    for an elevated process on some systems and would lock the same user
    out of the file once they run unelevated. Then any *restricting* SIDs:
    a restricted token (some sandboxes run programs with one) is only
    granted what both its user and those SIDs are granted.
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
        sids = [_sid_text(api, ctypes.c_void_p.from_buffer(user).value)]
        groups = _token_information(api, token, _TOKEN_RESTRICTED_SIDS)
        count = ctypes.c_uint32.from_buffer(groups).value
        # TOKEN_GROUPS: a count, then (SID pointer, attributes) pairs,
        # aligned to a pointer.
        width = ctypes.sizeof(ctypes.c_void_p)
        for index in range(count):
            offset = width + index * 2 * width
            pointer = ctypes.c_void_p.from_buffer(groups, offset).value
            sids.append(_sid_text(api, pointer))
    finally:
        api.CloseHandle(token)
    return tuple(dict.fromkeys(sids))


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
        return api.SetNamedSecurityInfoW(
            str(path), _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION | mode,
            None, None, dacl, None,
        )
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
    if handle is None or handle == api.ctypes.c_void_p(-1).value:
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


_ACE_RE = re.compile(r"\(([^;()]*);[^;()]*;[^;()]*;[^;()]*;[^;()]*;([^;()]*)\)")


def private_to_this_account(path: str | Path) -> bool | None:
    """Whether *path* is readable only as the helpers here leave it.

    On Windows: True when its access list is its own (nothing inherited)
    and every entry allows this account, SYSTEM or Administrators. False
    when anyone else is let in, or when it still inherits. None where the
    question does not apply — another platform, a missing file, a drive
    with no permissions — so a caller never claims what it cannot check.
    """
    text = _dacl_text(path)
    if not text or not text.startswith("D:"):
        return None
    flags = text[2:].split("(", 1)[0]
    if "P" not in flags:
        return False
    allowed = {*_ALWAYS_ALLOWED, *_account_sids()}
    entries = _ACE_RE.findall(text)
    return bool(entries) and all(
        kind == "A" and sid in allowed for kind, sid in entries
    )


__all__ = [
    "PRIVATE_DIR_MODE",
    "PRIVATE_FILE_MODE",
    "SECRET_ENV_VARS",
    "SecureWriteError",
    "child_env",
    "ensure_private_dir",
    "ensure_private_file",
    "open_new_private_file",
    "private_to_this_account",
    "write_private_file",
]
