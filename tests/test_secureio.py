"""Tests for the owner-only file and directory primitives.

POSIX modes cannot be observed on Windows, so the permission tests come
in pairs: one asserts the real mode on POSIX (skipped elsewhere), and one
asserts the mode Worsaga *asks* for by recording the ``os.open`` /
``os.mkdir`` arguments, which is checkable on every platform.
"""

import functools
import os
import re
import sqlite3
import stat
import subprocess
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

from worsaga import secureio
from worsaga.secureio import (
    PRIVATE_DIR_MODE,
    PRIVATE_FILE_MODE,
    SecureWriteError,
    child_env,
    ensure_private_dir,
    ensure_private_file,
    open_new_private_file,
    private_to_this_account,
    write_private_file,
)

posix_only = pytest.mark.skipif(
    os.name == "nt", reason="POSIX permissions are not applicable on Windows"
)
windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="Windows access lists exist only on Windows"
)


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


class _OpenRecorder:
    """Record the mode of every *creating* os.open the module performs.

    Non-creating opens are ignored: the directory fsync opens a directory
    read-only, where the mode argument is meaningless. The POSIX branch
    is the one recorded, on every platform: Windows creates its files
    through its own API, with an access list instead of a mode.
    """

    def __init__(self, monkeypatch, module=secureio):
        self.modes = []
        real_open = os.open

        def spy(path, flags, mode=0o777, **kwargs):
            if flags & os.O_CREAT:
                self.modes.append(mode)
            return real_open(path, flags, mode, **kwargs)

        monkeypatch.setattr(module.os, "open", spy)
        monkeypatch.setattr(secureio, "_ON_WINDOWS", False)


class TestWritePrivateFile:
    def test_writes_text_and_returns_path(self, tmp_path):
        dest = tmp_path / "sub" / "creds.json"
        result = write_private_file(dest, '{"a": 1}\n')
        assert result == dest
        assert dest.read_text(encoding="utf-8") == '{"a": 1}\n'

    def test_writes_bytes_verbatim(self, tmp_path):
        dest = tmp_path / "raw.bin"
        write_private_file(dest, b"\x00\x01\n\x02")
        assert dest.read_bytes() == b"\x00\x01\n\x02"

    def test_newlines_are_not_translated(self, tmp_path):
        # Windows regression guard: a descriptor opened in text mode
        # would turn every \n into \r\n and corrupt the byte stream.
        dest = tmp_path / "lines.txt"
        write_private_file(dest, "one\ntwo\n")
        assert dest.read_bytes() == b"one\ntwo\n"

    def test_replaces_existing_content_atomically(self, tmp_path):
        dest = tmp_path / "config.json"
        dest.write_text("old", encoding="utf-8")
        write_private_file(dest, "new")
        assert dest.read_text(encoding="utf-8") == "new"
        # No temp debris beside the destination.
        assert [p.name for p in tmp_path.iterdir()] == ["config.json"]

    def test_failed_write_leaves_no_temp_file(self, tmp_path, monkeypatch):
        dest = tmp_path / "config.json"
        dest.write_text("old", encoding="utf-8")
        monkeypatch.setattr(
            secureio.os, "replace",
            lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")),
        )
        with pytest.raises(PermissionError):
            write_private_file(dest, "new")
        assert dest.read_text(encoding="utf-8") == "old"
        assert [p.name for p in tmp_path.iterdir()] == ["config.json"]

    def test_requests_owner_only_mode(self, tmp_path, monkeypatch):
        recorder = _OpenRecorder(monkeypatch)
        write_private_file(tmp_path / "config.json", "x")
        assert recorder.modes == [PRIVATE_FILE_MODE]

    def test_fdopen_failure_closes_the_descriptor_and_cleans_up(
        self, tmp_path, monkeypatch,
    ):
        """fdopen does not take ownership when it raises, so the raw
        descriptor would leak for the life of the process."""
        closed = []
        real_close = os.close
        monkeypatch.setattr(
            secureio.os, "close",
            lambda fd: (closed.append(fd), real_close(fd))[1],
        )
        monkeypatch.setattr(
            secureio.os, "fdopen",
            lambda *a, **k: (_ for _ in ()).throw(OSError("no memory")),
        )
        dest = tmp_path / "config.json"
        with pytest.raises(OSError):
            write_private_file(dest, "x")
        assert len(closed) == 1
        # And no temp debris survives the failure.
        assert list(tmp_path.iterdir()) == []

    def test_directory_is_fsynced_after_the_rename(
        self, tmp_path, monkeypatch,
    ):
        """Durability of the rename itself, where the platform allows it."""
        synced = []
        real_fsync = os.fsync
        monkeypatch.setattr(
            secureio.os, "fsync",
            lambda fd: (synced.append(fd), real_fsync(fd))[1],
        )
        write_private_file(tmp_path / "config.json", "x")
        # Always the file; the directory too on platforms that permit it.
        assert len(synced) in (1, 2)

    def test_directory_fsync_never_raises(self, tmp_path, monkeypatch):
        """Windows cannot open a directory this way and some filesystems
        return EINVAL; neither may break a successful write."""
        secureio._fsync_directory(tmp_path / "does-not-exist")
        monkeypatch.setattr(
            secureio.os, "fsync",
            lambda fd: (_ for _ in ()).throw(OSError("EINVAL")),
        )
        secureio._fsync_directory(tmp_path)  # must not propagate

    @posix_only
    def test_file_is_owner_only_on_posix(self, tmp_path):
        dest = write_private_file(tmp_path / "config.json", "x")
        assert _mode(dest) == 0o600

    @posix_only
    def test_replacing_a_loose_file_tightens_it(self, tmp_path):
        # The atomic rename carries the temp file's private mode, so a
        # file left world-readable by an older release is fixed by the
        # next write without a separate chmod.
        dest = tmp_path / "config.json"
        dest.write_text("old", encoding="utf-8")
        dest.chmod(0o644)
        write_private_file(dest, "new")
        assert _mode(dest) == 0o600

    def test_refuses_a_symlink_destination(self, tmp_path):
        real = tmp_path / "elsewhere.json"
        real.write_text("original", encoding="utf-8")
        link = tmp_path / "config.json"
        try:
            link.symlink_to(real)
        except (OSError, NotImplementedError):
            pytest.skip("this environment cannot create symbolic links")
        with pytest.raises(SecureWriteError) as exc:
            write_private_file(link, "secret")
        assert "symbolic link" in str(exc.value)
        assert real.read_text(encoding="utf-8") == "original"

    def test_refuses_a_symlink_destination_via_lstat(
        self, tmp_path, monkeypatch,
    ):
        # Same branch without needing symlink privileges: lstat reports a
        # link, and nothing is written.
        dest = tmp_path / "config.json"
        real_lstat = os.lstat

        class _LinkStat:
            st_mode = stat.S_IFLNK | 0o777

        monkeypatch.setattr(
            secureio.os, "lstat",
            lambda path: _LinkStat() if str(path) == str(dest)
            else real_lstat(path),
        )
        with pytest.raises(SecureWriteError) as exc:
            write_private_file(dest, "secret")
        assert "symbolic link" in str(exc.value)
        assert not dest.exists()

    def test_refuses_a_directory_destination(self, tmp_path):
        dest = tmp_path / "config.json"
        dest.mkdir()
        with pytest.raises(SecureWriteError) as exc:
            write_private_file(dest, "secret")
        assert "not a regular file" in str(exc.value)

    def test_secure_write_error_is_an_oserror(self):
        # The CLI's top-level handler turns OSError into a one-line
        # 'Error:' instead of a traceback.
        assert issubclass(SecureWriteError, OSError)


class TestEnsurePrivateDir:
    def test_creates_nested_directories(self, tmp_path):
        target = tmp_path / "a" / "b" / "c"
        assert ensure_private_dir(target) == target
        assert target.is_dir()

    def test_requests_owner_only_mode_for_every_level(
        self, tmp_path, monkeypatch,
    ):
        modes = []
        real_mkdir = os.mkdir
        monkeypatch.setattr(
            secureio.os, "mkdir",
            lambda path, mode=0o777, **kw: (
                modes.append(mode), real_mkdir(path, mode, **kw),
            )[1],
        )
        # The POSIX branch, on every platform (see _OpenRecorder).
        monkeypatch.setattr(secureio, "_ON_WINDOWS", False)
        ensure_private_dir(tmp_path / "a" / "b")
        # Both the intermediate and the leaf, not just the leaf, which is
        # all Path.mkdir(parents=True) would have applied the mode to.
        assert modes == [PRIVATE_DIR_MODE, PRIVATE_DIR_MODE]

    @posix_only
    def test_created_directories_are_owner_only_on_posix(self, tmp_path):
        target = ensure_private_dir(tmp_path / "a" / "b")
        assert _mode(target) == 0o700
        assert _mode(tmp_path / "a") == 0o700

    @posix_only
    def test_existing_directory_is_left_alone(self, tmp_path):
        existing = tmp_path / "shared"
        existing.mkdir()
        existing.chmod(0o755)
        ensure_private_dir(existing)
        assert _mode(existing) == 0o755

    def test_is_idempotent(self, tmp_path):
        target = tmp_path / "a" / "b"
        ensure_private_dir(target)
        assert ensure_private_dir(target) == target


class TestEnsurePrivateFile:
    def test_creates_an_empty_file(self, tmp_path):
        path = ensure_private_file(tmp_path / "data" / "cache.db")
        assert path.is_file()
        assert path.read_bytes() == b""

    def test_keeps_existing_content(self, tmp_path):
        path = tmp_path / "cache.db"
        path.write_bytes(b"sqlite")
        ensure_private_file(path)
        assert path.read_bytes() == b"sqlite"

    def test_requests_owner_only_mode(self, tmp_path, monkeypatch):
        recorder = _OpenRecorder(monkeypatch)
        ensure_private_file(tmp_path / "cache.db")
        assert recorder.modes == [PRIVATE_FILE_MODE]

    @posix_only
    def test_new_file_is_owner_only_on_posix(self, tmp_path):
        path = ensure_private_file(tmp_path / "cache.db")
        assert _mode(path) == 0o600

    @posix_only
    def test_existing_loose_file_is_tightened(self, tmp_path):
        path = tmp_path / "cache.db"
        path.write_bytes(b"sqlite")
        path.chmod(0o644)
        ensure_private_file(path)
        assert _mode(path) == 0o600

    def test_existing_file_is_chmodded_to_owner_only(
        self, tmp_path, monkeypatch,
    ):
        # Platform-independent view of the tighten-on-open branch: what
        # matters is that 0600 is requested for the existing database.
        path = tmp_path / "cache.db"
        path.write_bytes(b"sqlite")
        calls = []
        monkeypatch.setattr(
            secureio.os, "chmod", lambda p, mode: calls.append((str(p), mode)),
        )
        ensure_private_file(path)
        assert calls == [(str(path), PRIVATE_FILE_MODE)]

    def test_refuses_a_symlinked_destination(self, tmp_path):
        """Declining to chmod is not enough: the caller hands this path
        to SQLite, which *would* follow the link."""
        real = tmp_path / "elsewhere.db"
        real.write_bytes(b"sqlite")
        link = tmp_path / "cache.db"
        try:
            link.symlink_to(real)
        except (OSError, NotImplementedError):
            pytest.skip("this environment cannot create symbolic links")
        with pytest.raises(SecureWriteError) as exc:
            ensure_private_file(link)
        assert "symbolic link" in str(exc.value)

    def test_refuses_a_symlinked_destination_via_lstat(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "cache.db"
        path.write_bytes(b"sqlite")
        chmods = []
        monkeypatch.setattr(
            secureio.os, "chmod", lambda p, mode: chmods.append(p),
        )

        class _LinkStat:
            st_mode = stat.S_IFLNK | 0o777

        monkeypatch.setattr(secureio.os, "lstat", lambda p: _LinkStat())
        with pytest.raises(SecureWriteError):
            ensure_private_file(path)
        assert chmods == []

    def test_refuses_a_directory_destination(self, tmp_path):
        path = tmp_path / "cache.db"
        path.mkdir()
        with pytest.raises(SecureWriteError) as exc:
            ensure_private_file(path)
        assert "not a regular file" in str(exc.value)

    def test_unchmodable_file_is_not_fatal(self, tmp_path, monkeypatch):
        path = tmp_path / "cache.db"
        path.write_bytes(b"sqlite")
        monkeypatch.setattr(
            secureio.os, "chmod",
            lambda *a, **k: (_ for _ in ()).throw(PermissionError("nope")),
        )
        assert ensure_private_file(path) == path


class TestOpenNewPrivateFile:
    def test_creates_exclusively(self, tmp_path):
        path = tmp_path / "placeholder"
        os.close(open_new_private_file(path))
        assert path.is_file()
        with pytest.raises(FileExistsError):
            open_new_private_file(path)

    @posix_only
    def test_placeholder_is_owner_only_on_posix(self, tmp_path):
        path = tmp_path / "placeholder"
        os.close(open_new_private_file(path))
        assert _mode(path) == 0o600


class TestCreateFlags:
    def test_creation_is_exclusive_and_write_only(self):
        flags = secureio._CREATE_FLAGS
        assert flags & os.O_CREAT
        assert flags & os.O_EXCL
        assert flags & os.O_WRONLY

    def test_uses_every_hardening_flag_the_platform_offers(self):
        flags = secureio._CREATE_FLAGS
        for name in ("O_NOFOLLOW", "O_BINARY"):
            available = getattr(os, name, None)
            if available:
                assert flags & available, f"{name} is available but unused"


class TestChildEnv:
    def test_drops_the_token(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_TOKEN", "supersecret")
        env = child_env()
        assert "WORSAGA_TOKEN" not in env
        assert "supersecret" not in "".join(env.values())

    def test_keeps_everything_else(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_TOKEN", "supersecret")
        monkeypatch.setenv("WORSAGA_URL", "https://moodle.example.edu")
        env = child_env()
        # Everything except the token survives verbatim. (Windows
        # normalizes environment names to upper case in os.environ, so
        # the comparison is made against os.environ's own keys.)
        expected = {
            name: value for name, value in os.environ.items()
            if name != "WORSAGA_TOKEN"
        }
        assert env == expected
        # Spot-check the variables a scheduler or notifier needs to run.
        for name in ("PATH", "SYSTEMROOT", "HOME", "USERPROFILE", "DISPLAY"):
            if name in expected:
                assert env[name] == expected[name]
        assert env["WORSAGA_URL"] == "https://moodle.example.edu"

    def test_accepts_an_explicit_mapping(self):
        env = child_env({"WORSAGA_TOKEN": "x", "PATH": "/usr/bin"})
        assert env == {"PATH": "/usr/bin"}

    def test_returns_a_copy(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_URL", "https://moodle.example.edu")
        env = child_env()
        env["WORSAGA_URL"] = "mutated"
        assert os.environ["WORSAGA_URL"] == "https://moodle.example.edu"


#: The well-known accounts an access list names by alias, by number. Any
#: other alias is a failure: these tests do not guess who an entry is for.
_WELL_KNOWN = {
    "SY": "S-1-5-18", "BA": "S-1-5-32-544", "BU": "S-1-5-32-545",
    "WD": "S-1-1-0",
    # OWNER RIGHTS: what Python's own os.mkdir(0o700) grants, and so what
    # the suite's temporary folders pass down.
    "OW": "S-1-3-4",
}
_SYSTEM, _ADMINISTRATORS, _USERS, _EVERYONE = (
    _WELL_KNOWN["SY"], _WELL_KNOWN["BA"], _WELL_KNOWN["BU"], _WELL_KNOWN["WD"],
)


def _system_tool(name):
    return str(Path(os.environ.get("SystemRoot", r"C:\Windows"), "System32", name))


@functools.lru_cache(maxsize=1)
def _this_user():
    """The account running the suite, by number, asked of Windows directly.

    Not from the module under test: a mistake in how it finds the account
    would otherwise be repeated in what the tests expect.
    """
    line = subprocess.run(
        [_system_tool("whoami.exe"), "/user", "/fo", "csv", "/nh"],
        capture_output=True, text=True, errors="replace", check=True,
    ).stdout.strip()
    sid = line.rsplit(",", 1)[-1].strip('"')
    assert sid.startswith("S-1-5-"), line
    return sid


@functools.lru_cache(maxsize=None)
def _account_named(alias):
    """The number behind an SDDL abbreviation, asked of Windows directly.

    Windows writes some accounts by abbreviation and not by number. The
    built-in Administrator is ``LA`` whatever it has been renamed to, and
    a suite run from that account, as hosted build machines do, meets it
    in every list this account is on. Its number differs from machine to
    machine, so it cannot be one of :data:`_WELL_KNOWN`. Not taken from
    the module under test, for the reason :func:`_this_user` gives.
    """
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.ConvertStringSidToSidW.argtypes = (
        wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
    )
    advapi32.ConvertSidToStringSidW.argtypes = (
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    )
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    sid, text = ctypes.c_void_p(), ctypes.c_void_p()
    assert advapi32.ConvertStringSidToSidW(alias, ctypes.byref(sid)), (
        f"account not understood: {alias}"
    )
    try:
        assert advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)), alias
        try:
            return ctypes.wstring_at(text.value)
        finally:
            kernel32.LocalFree(text)
    finally:
        kernel32.LocalFree(sid)


def _read_list(text):
    """``(flags, [(type, flags, rights, account number)])`` from SDDL text.

    Fails on anything it does not take apart completely: an entry it
    skipped is an entry it never checked.
    """
    assert text, "no access list was read"
    whole = re.fullmatch(r"D:([A-Z]*)((?:\([^()]*\))*)", text)
    assert whole, f"access list not understood: {text}"
    entries = []
    for body in re.findall(r"\(([^()]*)\)", whole.group(2)):
        fields = body.split(";")
        assert len(fields) == 6 and not fields[3] and not fields[4], (
            f"entry not understood: {body}"
        )
        account = fields[5]
        if not account.startswith("S-"):
            account = _WELL_KNOWN.get(account) or _account_named(account)
        entries.append((fields[0], fields[1], fields[2], account))
    return whole.group(1), entries


def _entries(path):
    return _read_list(secureio._dacl_text(path))


def _assert_private(path, *, inherit=""):
    """Exactly full control for SYSTEM, Administrators and this user."""
    flags, entries = _entries(path)
    assert "P" in flags, flags
    assert sorted(entries, key=lambda entry: entry[3]) == sorted(
        [("A", inherit, "FA", sid)
         for sid in (_SYSTEM, _ADMINISTRATORS, _this_user())],
        key=lambda entry: entry[3],
    )


def _make_permissive(folder):
    """Let the local Users group read whatever is created in *folder*.

    The case that matters: a folder whose list passes read access on to
    every account on the machine.
    """
    folder.mkdir(exist_ok=True)
    sddl = (
        f"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{_this_user()})"
        "(A;OICI;FR;;;BU)"
    )
    assert secureio._set_dacl(folder, sddl, protect=True) == 0
    return folder


@windows_only
class TestWindowsAccessLists:
    """Real access lists on a real NTFS volume: the suite's own tmp_path."""

    def test_the_reader_knows_the_built_in_administrator(self):
        """Written ``LA``, never by number: a hosted build runs as it."""
        _, [(_, _, _, account)] = _read_list("D:P(A;;FA;;;LA)")
        assert re.fullmatch(r"S-1-5-21-\d+-\d+-\d+-500", account)
        with pytest.raises(AssertionError, match="not understood"):
            _read_list("D:P(A;;FA;;;QQ)")

    def test_a_written_file_is_private_to_this_account(self, tmp_path):
        dest = write_private_file(tmp_path / "config.json", "x")

        assert private_to_this_account(dest) is True
        _assert_private(dest)

    def test_it_is_this_processs_user_not_the_files_owner(self, tmp_path):
        """An elevated process can own files as Administrators; the user
        must still be on the list, or they are shut out once unelevated."""
        dest = write_private_file(tmp_path / "config.json", "x")

        assert _this_user() in {entry[3] for entry in _entries(dest)[1]}

    def test_icacls_agrees(self, tmp_path):
        """The system's own tool, from the system directory, reads it the same.

        Saved as SDDL rather than listed, so the comparison is by account
        number and access mask, whatever language Windows speaks.
        """
        dest = write_private_file(tmp_path / "config.json", "x")
        saved = tmp_path / "saved.acl"

        subprocess.run(
            [_system_tool("icacls.exe"), str(dest), "/save", str(saved), "/q"],
            capture_output=True, check=True,
        )

        name, sddl = saved.read_bytes().decode("utf-16-le").splitlines()[:2]
        assert name == dest.name
        flags, entries = _read_list(sddl)
        assert "P" in flags
        assert sorted(entries, key=lambda entry: entry[3]) == sorted(
            [("A", "", "FA", sid)
             for sid in (_SYSTEM, _ADMINISTRATORS, _this_user())],
            key=lambda entry: entry[3],
        )

    def test_a_broad_restricting_sid_is_never_granted(
        self, tmp_path, monkeypatch,
    ):
        """A restricted token can carry Everyone among its restricting SIDs;
        an allow entry for it would be an allow entry for every account."""
        import ctypes

        api = secureio._win32()
        everyone = ctypes.c_void_p()
        assert api.ConvertStringSidToSidW(_EVERYONE, ctypes.byref(everyone))
        width = ctypes.sizeof(ctypes.c_void_p)
        groups = ctypes.create_string_buffer(3 * width)
        ctypes.c_uint32.from_buffer(groups).value = 1
        ctypes.c_void_p.from_buffer(groups, width).value = everyone.value
        real = secureio._token_information

        def with_everyone_restricting(api, token, kind):
            return groups if kind == 11 else real(api, token, kind)

        monkeypatch.setattr(secureio, "_token_information", with_everyone_restricting)
        secureio._account_sid.cache_clear()
        try:
            dest = write_private_file(tmp_path / "config.json", "x")
            folder = ensure_private_dir(tmp_path / "made")

            assert _EVERYONE not in {entry[3] for entry in _entries(dest)[1]}
            assert _EVERYONE not in {entry[3] for entry in _entries(folder)[1]}
            _assert_private(dest)
        finally:
            secureio._account_sid.cache_clear()
            api.LocalFree(everyone)

    def test_a_new_file_is_private_from_the_moment_it_exists(
        self, tmp_path, monkeypatch,
    ):
        """Tightened afterwards, a file is under its folder's list for a
        moment, and a handle opened then keeps what it was granted."""
        folder = _make_permissive(tmp_path / "shared")
        changed_after = []
        monkeypatch.setattr(
            secureio, "_set_dacl",
            lambda path, sddl, protect: changed_after.append(path) or 0,
        )

        fd = open_new_private_file(folder / "new.bin")
        try:
            # Before a byte is written, and with nothing changed since.
            _assert_private(folder / "new.bin")
        finally:
            os.close(fd)
        assert changed_after == []

    def test_a_new_folder_is_private_from_the_moment_it_exists(
        self, tmp_path, monkeypatch,
    ):
        folder = _make_permissive(tmp_path / "shared")
        changed_after = []
        monkeypatch.setattr(
            secureio, "_set_dacl",
            lambda path, sddl, protect: changed_after.append(path) or 0,
        )

        made = ensure_private_dir(folder / "a" / "b")

        _assert_private(folder / "a", inherit="OICI")
        _assert_private(made, inherit="OICI")
        assert changed_after == []

    def test_the_atomic_write_is_private_in_a_permissive_folder(self, tmp_path):
        folder = _make_permissive(tmp_path / "shared")

        dest = write_private_file(folder / "config.json", "x")

        _assert_private(dest)

    def test_the_owner_can_still_read_rewrite_and_delete_it(self, tmp_path):
        dest = write_private_file(tmp_path / "config.json", "first")
        write_private_file(dest, "second")

        assert dest.read_text(encoding="utf-8") == "second"
        dest.unlink()
        assert not dest.exists()

    def test_replacing_an_inheriting_file_is_still_atomic(self, tmp_path):
        dest = tmp_path / "config.json"
        dest.write_text("old", encoding="utf-8")
        assert private_to_this_account(dest) is False

        write_private_file(dest, "new")

        assert dest.read_text(encoding="utf-8") == "new"
        assert private_to_this_account(dest) is True
        assert [p.name for p in tmp_path.iterdir()] == ["config.json"]

    def test_a_new_file_is_private_before_anything_is_written(self, tmp_path):
        path = tmp_path / "placeholder"
        fd = open_new_private_file(path)
        try:
            assert private_to_this_account(path) is True
        finally:
            os.close(fd)

    def test_created_directories_are_private_and_pass_it_down(self, tmp_path):
        leaf = ensure_private_dir(tmp_path / "a" / "b")
        made_by_something_else = leaf / "journal"
        made_by_something_else.write_bytes(b"sqlite")

        assert private_to_this_account(tmp_path / "a") is True
        assert private_to_this_account(leaf) is True
        _assert_private(leaf, inherit="OICI")
        # Created by plain open(), not by Worsaga: private by inheritance.
        _, inherited = _entries(made_by_something_else)
        assert sorted(entry[3] for entry in inherited) == sorted(
            (_SYSTEM, _ADMINISTRATORS, _this_user())
        )
        assert all(
            kind == "A" and "ID" in flags and rights == "FA"
            for kind, flags, rights, _ in inherited
        )

    def test_an_existing_directory_is_left_alone(self, tmp_path):
        before = secureio._dacl_text(tmp_path)

        ensure_private_dir(tmp_path)
        write_private_file(tmp_path / "x.json", "x")

        assert secureio._dacl_text(tmp_path) == before

    def test_an_existing_database_is_tightened_quietly(self, tmp_path, capsys):
        path = tmp_path / "cache.db"
        path.write_bytes(b"sqlite")

        ensure_private_file(path)

        assert private_to_this_account(path) is True
        assert capsys.readouterr().err == ""

    def test_a_drive_without_permissions_is_a_warning_not_an_error(
        self, tmp_path, monkeypatch, capsys,
    ):
        monkeypatch.setattr(
            secureio, "_volume_keeps_permissions", lambda path: (False, "FAT32"),
        )

        first = write_private_file(tmp_path / "one.json", "x")
        write_private_file(tmp_path / "two.json", "y")

        assert first.read_text(encoding="utf-8") == "x"
        assert private_to_this_account(first) is False
        err = capsys.readouterr().err
        assert err.count("Warning:") == 1
        assert "FAT32 volume, which has no Windows file permissions" in err

    def test_a_refused_change_to_an_existing_file_is_a_warning(
        self, tmp_path, monkeypatch, capsys,
    ):
        path = tmp_path / "cache.db"
        path.write_bytes(b"sqlite")
        before = secureio._dacl_text(path)
        monkeypatch.setattr(secureio, "_set_dacl", lambda path, sddl, protect: 5)

        ensure_private_file(path)

        assert path.read_bytes() == b"sqlite"
        assert secureio._dacl_text(path) == before
        assert "Windows refused to change its permissions" in capsys.readouterr().err

    def test_a_list_that_would_shut_this_process_out_is_undone(
        self, tmp_path, monkeypatch, capsys,
    ):
        """A sandbox granting access through an extra group would lose it."""
        _shut_out_once(monkeypatch)

        dest = write_private_file(tmp_path / "config.json", "x")

        assert dest.read_text(encoding="utf-8") == "x"
        assert private_to_this_account(dest) is False
        # Back to exactly what inheritance gives a file in that folder
        # (Windows marks a list it re-inherited "AI"; the entries are what
        # count).
        flags, entries = _entries(dest)
        assert "P" not in flags
        assert entries == _entries(_inheriting_sibling(tmp_path))[1]
        assert "would have shut this process out" in capsys.readouterr().err

    def test_a_folder_that_would_shut_this_process_out_is_undone(
        self, tmp_path, monkeypatch, capsys,
    ):
        _shut_out_once(monkeypatch)

        made = ensure_private_dir(tmp_path / "made")

        assert private_to_this_account(made) is False
        (made / "x").write_bytes(b"x")
        assert "would have shut this process out" in capsys.readouterr().err

    def test_an_existing_files_own_list_is_what_is_put_back(
        self, tmp_path, monkeypatch, capsys,
    ):
        """Not plain inheritance: an explicit entry it had stays."""
        path = tmp_path / "cache.db"
        path.write_bytes(b"sqlite")
        sddl = f"D:(A;;FA;;;{_this_user()})(A;;FR;;;BU)"
        assert secureio._set_dacl(path, sddl, protect=False) == 0
        before = _entries(path)
        assert ("A", "", "FR", _USERS) in before[1]
        _shut_out_once(monkeypatch)

        ensure_private_file(path)

        assert _entries(path)[1] == before[1]
        assert "previous permissions were put back" in capsys.readouterr().err

    def test_a_failed_restore_is_an_error_not_a_success(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "cache.db"
        path.write_bytes(b"sqlite")
        real = secureio._set_dacl
        monkeypatch.setattr(
            secureio, "_set_dacl",
            lambda path, sddl, protect: (
                real(path, sddl, protect=protect) if protect else 5
            ),
        )
        monkeypatch.setattr(secureio, "_still_usable", lambda path, directory: False)

        with pytest.raises(SecureWriteError, match="could not be put back"):
            ensure_private_file(path)
        # The suite's own clean-up must still be able to remove it.
        monkeypatch.undo()
        assert real(path, "D:", protect=False) == 0

    def test_a_restore_that_still_shuts_this_process_out_is_an_error(
        self, tmp_path, monkeypatch,
    ):
        """Put back and checked, and the check still fails: not a warning.

        Returning normally hands the caller a file it has just been told
        it cannot open.
        """
        path = tmp_path / "cache.db"
        path.write_bytes(b"sqlite")
        before = _entries(path)
        monkeypatch.setattr(secureio, "_still_usable", lambda path, directory: False)

        with pytest.raises(SecureWriteError, match="still"):
            ensure_private_file(path)
        assert _entries(path)[1] == before[1]

    def test_a_check_that_fails_after_tightening_puts_the_list_back(
        self, tmp_path, monkeypatch, capsys,
    ):
        """An exception between the change and its check is no reason to keep it."""
        path = tmp_path / "cache.db"
        path.write_bytes(b"sqlite")
        sddl = f"D:(A;;FA;;;{_this_user()})(A;;FR;;;BU)"
        assert secureio._set_dacl(path, sddl, protect=False) == 0
        before = _entries(path)

        def broken(path, directory):
            raise OSError("the check itself failed")

        monkeypatch.setattr(secureio, "_still_usable", broken)

        ensure_private_file(path)

        assert _entries(path)[1] == before[1]
        assert "could not be used (OSError)" in capsys.readouterr().err

    def test_a_new_file_that_cannot_be_given_back_is_removed(
        self, tmp_path, monkeypatch,
    ):
        """Never a file this process cannot open, and never one published."""
        monkeypatch.setattr(secureio, "_still_usable", lambda path, directory: False)
        monkeypatch.setattr(
            secureio, "_set_dacl_on_handle",
            lambda api, handle, sddl, protect: 5,
        )

        with pytest.raises(SecureWriteError, match="could not be put back"):
            write_private_file(tmp_path / "config.json", "x")
        assert list(tmp_path.iterdir()) == []

    def test_a_missing_api_is_a_warning_not_an_error(
        self, tmp_path, monkeypatch, capsys,
    ):
        def unavailable():
            raise OSError("no such function")

        monkeypatch.setattr(secureio, "_account_sid", unavailable)

        dest = write_private_file(tmp_path / "config.json", "x")

        assert dest.read_text(encoding="utf-8") == "x"
        assert "could not be used (OSError)" in capsys.readouterr().err


def _shut_out_once(monkeypatch):
    """The first by-name check after a change says the process is shut out."""
    real = secureio._still_usable
    calls = []

    def first_refused(path, directory):
        calls.append(path)
        return len(calls) > 1 and real(path, directory=directory)

    monkeypatch.setattr(secureio, "_still_usable", first_refused)


def _inheriting_sibling(folder):
    """A file created in *folder* by plain open(): what inheritance gives."""
    sibling = folder / "inheriting.txt"
    sibling.write_text("x", encoding="utf-8")
    return sibling


@windows_only
class TestSQLitesOwnFiles:
    """SQLite makes a database's journal itself, beside it, with nothing
    but what the folder passes on to a new file."""

    @staticmethod
    def _journal_is_private(database):
        """Whether only SYSTEM, Administrators and this user may open the
        journal, read while a write holds it. Its entries are inherited
        from the folder, so it is the accounts that are compared."""
        conn = sqlite3.connect(database, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE t (x)")
            conn.execute("INSERT INTO t VALUES (1)")
            journal = Path(f"{database}-journal")
            assert journal.exists()
            _, entries = _entries(journal)
        finally:
            conn.execute("ROLLBACK")
            conn.close()
        allowed = {_SYSTEM, _ADMINISTRATORS, _this_user()}
        return bool(entries) and all(
            kind == "A" and account in allowed for kind, _, _, account in entries
        )

    def test_in_a_folder_worsaga_made_it_is_private(self, tmp_path, capsys):
        database = ensure_private_file(tmp_path / "made" / "cache.db")

        assert self._journal_is_private(database) is True
        assert capsys.readouterr().err == ""

    def test_a_folder_that_passes_more_on_is_said_once(self, tmp_path, capsys):
        shared = _make_permissive(tmp_path / "shared")

        database = ensure_private_file(shared / "cache.db")
        ensure_private_file(shared / "cache.db")
        ensure_private_file(shared / "search.db")

        err = capsys.readouterr().err
        assert err.count("Warning:") == 1, err
        assert "journal" in err and f"'{shared}'" in err
        # A warning, not a refusal: the database itself is still private,
        # and the journal is what the warning is about.
        assert private_to_this_account(database) is True
        assert self._journal_is_private(database) is False

        # Nor by the next command, which is another process.
        secureio._reported_access_problems.clear()
        ensure_private_file(shared / "cache.db")
        assert capsys.readouterr().err == ""
        # Another folder is another warning.
        ensure_private_file(_make_permissive(tmp_path / "other") / "cache.db")
        assert "'" + str(tmp_path / "other") + "'" in capsys.readouterr().err

    def test_who_can_read_a_file_is_told(self, tmp_path):
        shared = _make_permissive(tmp_path / "shared")
        loose = shared / "config.json"
        loose.write_text("{}", encoding="utf-8")
        assert secureio.others_can_read(loose) is True
        assert secureio.others_can_read(
            ensure_private_file(shared / "cache.db"),
        ) is False
        assert secureio.others_can_read(shared / "missing") is None

    def test_said_to_nobody_it_is_still_owed(self, tmp_path, monkeypatch, capsys):
        from worsaga import notices

        monkeypatch.setattr(secureio, "_folder_shares_new_files", lambda folder: True)
        monkeypatch.setattr(secureio, "_no_permissions_here", lambda path: None)
        with monkeypatch.context() as nobody:
            nobody.setattr("sys.stderr", notices.DISCARDED_STREAM)
            secureio._warn_if_folder_shares(tmp_path / "cache.db")
        # Nor is it recorded over what another process is writing.
        with monkeypatch.context() as contended:
            contended.setattr(notices.SyncLock, "acquire", lambda self: False)
            secureio._warn_if_folder_shares(tmp_path / "cache.db")
        assert "lets other accounts in" in " ".join(capsys.readouterr().err.split())
        secureio._reported_access_problems.clear()
        secureio._warn_if_folder_shares(tmp_path / "cache.db")
        assert "lets other accounts in" in " ".join(capsys.readouterr().err.split())
        secureio._reported_access_problems.clear()
        secureio._warn_if_folder_shares(tmp_path / "cache.db")
        assert capsys.readouterr().err == ""

    def test_a_folder_that_passes_on_nothing_more_is_not_said(
        self, tmp_path, capsys,
    ):
        ensure_private_file(tmp_path / "cache.db")

        assert capsys.readouterr().err == ""


class TestReadingAnAccessList:
    """Platform-independent: what counts as private, with the list stood in."""

    USER = "S-1-5-21-1-2-3-1001"

    @pytest.fixture(autouse=True)
    def stand_in(self, monkeypatch):
        monkeypatch.setattr(secureio, "_account_sid", lambda: self.USER)
        self.lists = {}
        monkeypatch.setattr(secureio, "_dacl_text", lambda path: self.lists[path])

    def _private(self, sddl):
        self.lists["x"] = sddl
        return private_to_this_account("x")

    def test_the_three_accounts_and_nobody_else(self):
        assert self._private(
            f"D:P(A;;FA;;;S-1-5-18)(A;;FA;;;S-1-5-32-544)(A;;FA;;;{self.USER})"
        ) is True

    def test_another_account_is_not_private(self):
        assert self._private(
            f"D:P(A;;FA;;;{self.USER})(A;;FR;;;S-1-5-32-545)"
        ) is False

    def test_an_entry_it_cannot_read_is_never_private(self):
        """A conditional grant to another group, beside a normal entry."""
        assert self._private(
            f"D:P(A;;FA;;;{self.USER})"
            '(XA;;FR;;;S-1-5-32-545;(@User.Title == "x"))'
        ) is False

    def test_an_object_entry_is_never_private(self):
        assert self._private(
            f"D:P(A;;FA;;;{self.USER})"
            "(OA;;FR;bf967aba-0de6-11d0-a285-00aa003049e2;;S-1-5-32-545)"
        ) is False

    def test_an_inheriting_list_is_not_private(self):
        assert self._private(f"D:(A;;FA;;;{self.USER})") is False


class TestTheWarningIsOncePerFolder:
    """Platform-independent: the reporting, with the Windows part stood in."""

    def test_one_warning_per_folder_and_problem(
        self, tmp_path, monkeypatch, capsys,
    ):
        monkeypatch.setattr(secureio, "_ON_WINDOWS", True)
        monkeypatch.setattr(
            secureio, "_volume_keeps_permissions", lambda path: (False, "FAT32"),
        )

        for name in ("a", "b", "c"):
            write_private_file(tmp_path / f"{name}.json", name)
        write_private_file(tmp_path / "elsewhere" / "d.json", "d")

        err = capsys.readouterr().err
        # Once for the files in tmp_path, however many; once for the new
        # folder itself, and once for the file written in it.
        assert err.count(f"the files it writes in '{tmp_path}'") == 1
        assert f"the folder '{tmp_path / 'elsewhere'}'" in err
        assert err.count("Warning:") == 3
        assert "FAT32 volume" in err
        # Named by folder: a temporary file's name means nothing to anyone.
        assert ".tmp" not in err

    def test_nothing_is_attempted_off_windows(self, tmp_path, monkeypatch):
        monkeypatch.setattr(secureio, "_ON_WINDOWS", False)
        for name in (
            "_create_file_on_windows", "_create_dir_on_windows",
            "_tighten_existing",
        ):
            monkeypatch.setattr(
                secureio, name,
                lambda *a, **k: pytest.fail("reached the Windows code"),
            )

        write_private_file(tmp_path / "a" / "x.json", "x")
        ensure_private_file(tmp_path / "a" / "cache.db")
        ensure_private_file(tmp_path / "a" / "cache.db")

    def test_the_question_has_no_answer_off_windows(self, tmp_path, monkeypatch):
        monkeypatch.setattr(secureio, "_ON_WINDOWS", False)
        path = tmp_path / "x"
        path.write_text("x")

        assert private_to_this_account(path) is None


class TestTheRightsOfAnAccessEntry:
    @pytest.mark.parametrize(("rights", "reads"), [
        # The two-letter names that are also numbers in base 16.
        ("FA", True), ("CC", True), ("DC", False), ("CCDCLC", True),
        ("FR", True), ("GA", True), ("GR", True), ("FW", False), ("FX", False),
        ("0x1200a9", True), ("0x1f01ff", True), ("0x100116", False),
        ("0x80000000", True), ("0x10000000", True), ("0x", False),
    ])
    def test_reading_is_among_them(self, rights, reads):
        assert secureio._grants_reading(rights) is reads

    def test_full_control_for_everybody_is_told(self, monkeypatch):
        monkeypatch.setattr(secureio, "_ON_WINDOWS", True)
        monkeypatch.setattr(secureio, "_account_sid", lambda: "S-1-5-21-1-2-3-4")
        monkeypatch.setattr(
            secureio, "_dacl_text",
            lambda path: "D:(A;ID;FA;;;S-1-5-21-1-2-3-4)(A;ID;FA;;;S-1-5-32-545)",
        )
        assert secureio.others_can_read("x") is True


class TestWhoCanReadAFileOnPosix:
    MINE, STAFF = 1000, 50

    @pytest.mark.parametrize(("file", "folders", "expected"), [
        ((MINE, 0o644), [(MINE, 0o755), (0, 0o755)], True),
        ((MINE, 0o600), [(MINE, 0o755), (0, 0o755)], False),
        ((STAFF, 0o640), [(STAFF, 0o750), (0, 0o755)], True),
        ((STAFF, 0o640), [(STAFF, 0o705), (0, 0o755)], False),
        # One group: in it the file is shut, outside it the folder is.
        ((STAFF, 0o604), [(STAFF, 0o750), (0, 0o755)], False),
        # Two: let in by the folder's, a stranger to the file's.
        ((MINE, 0o604), [(STAFF, 0o750), (0, 0o755)], True),
        # Open to all, below a folder nobody else can enter.
        ((MINE, 0o644), [(MINE, 0o700), (0, 0o755)], False),
        ((MINE, 0o644), [(MINE, 0o755), (MINE, 0o700), (0, 0o755)], False),
        # A home folder for a group with nobody else in it.
        ((MINE, 0o644), [(MINE, 0o750), (0, 0o755)], False),
        ((MINE, 0o640), [(0, 0o755)], False),
    ])
    def test_goes_by_the_file_and_every_folder_above_it(
        self, file, folders, expected,
    ):
        steps = [(*file, 0o4), *((*folder, 0o1) for folder in folders)]
        assert secureio._open_to_others(steps, alone_in=self.MINE) is expected

    @pytest.mark.parametrize(("group", "accounts", "alone"), [
        (("alice", []), [("alice", 1000, 1000)], True),
        (("alice", ["alice"]), [("alice", 1000, 1000), ("bob", 1001, 1001)], True),
        (("alice", ["bob"]), [("alice", 1000, 1000)], False),
        (("staff", []), [("alice", 1000, 1000)], False),
        # Bob's first group is Alice's, which the group does not list.
        (("alice", []), [("alice", 1000, 1000), ("bob", 1001, 1000)], False),
        # The accounts cannot be listed.
        (("alice", []), [], False),
        (("alice", []), None, False),
        # And are not asked for, for a group that is plainly shared: on a
        # large site that is a list of everybody there.
        (("staff", []), "never", False),
        (("alice", ["bob"]), "never", False),
    ])
    def test_whose_group_it_is(self, monkeypatch, group, accounts, alone):
        def _account(name, uid, gid):
            return SimpleNamespace(pw_name=name, pw_uid=uid, pw_gid=gid)

        def _everybody():
            if accounts is None:
                raise OSError("no listing")
            assert accounts != "never", "every account was listed"
            return [_account(*account) for account in accounts]

        monkeypatch.setitem(sys.modules, "pwd", SimpleNamespace(
            getpwuid=lambda uid: _account("alice", 1000, 1000),
            getpwall=_everybody,
        ))
        monkeypatch.setitem(sys.modules, "grp", SimpleNamespace(
            getgrgid=lambda gid: SimpleNamespace(gr_name=group[0], gr_mem=group[1]),
        ))
        monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
        assert secureio._own_group() == (1000 if alone else None)

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
    def test_reads_them_from_the_disk(self, tmp_path, monkeypatch):
        folder = tmp_path / "folder"
        folder.mkdir()
        file = folder / "config.json"
        file.write_text("{}", encoding="utf-8")
        folder.chmod(0o750)
        file.chmod(0o640)
        seen = []
        monkeypatch.setattr(
            secureio, "_open_to_others",
            lambda steps, alone_in: seen.append(steps) or True,
        )
        assert secureio.others_can_read(file) is True
        [steps] = seen
        assert [(m & 0o777, needed) for _, m, needed in steps[:2]] == [
            (0o640, 0o4), (0o750, 0o1),
        ]
        assert len(steps) == len(file.resolve().parents) + 1
        assert secureio.others_can_read(folder / "missing") is None
