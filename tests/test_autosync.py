"""Tests for auto-sync scheduler registration (install/status/remove).

All scheduler subprocess calls are mocked — the test suite never
touches the real Task Scheduler, launchd, or systemd. The fixture in
``conftest.py`` sees to it for every other test file as well.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from worsaga import autosync
from worsaga.autosync import (
    DEFAULT_INTERVAL_MINUTES,
    MAX_INTERVAL_MINUTES,
    MIN_INTERVAL_MINUTES,
    WINDOWS_TASK_NAME,
    autosync_status,
    install_autosync,
    remove_autosync,
    sync_command,
)
from worsaga.cli import main

#: The real one. The suite's own fixture puts a stand-in in its place, so
#: that no test asks the machine's scheduler anything.
_REAL_RUN = autosync._run


def _ok(stdout=""):
    return subprocess.CompletedProcess(args=[], returncode=0,
                                       stdout=stdout, stderr="")


def _fail(stderr="denied", stdout=""):
    return subprocess.CompletedProcess(args=[], returncode=1,
                                       stdout=stdout, stderr=stderr)


@pytest.fixture(autouse=True)
def record_in_tmp(tmp_path, monkeypatch):
    """Keep the autosync.json record out of the real user data dir."""
    monkeypatch.setattr(
        autosync, "autosync_record_path",
        lambda: tmp_path / "autosync.json",
    )
    return tmp_path


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path, monkeypatch):
    """Keep status's last-sync lookup away from the real user cache."""
    monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cache.db"))


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    # Faking win32 on a POSIX host would send stdlib shutil.which down
    # its Windows-only _winapi path. Nothing on the Windows path needs a
    # lookup, so any that is made is a plain miss on every host.
    monkeypatch.setattr(autosync.shutil, "which", lambda name: None)


@pytest.fixture
def macos(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")


#: Where the source tree under test lives, for the child processes below.
_SRC = str(Path(autosync.__file__).resolve().parents[1])

#: Both branches of `sync_command`, whichever Python runs the suite: one
#: without `-P` and one with it.
PYTHONS = [
    pytest.param((3, 10, 14), id="python3.10"),
    pytest.param((3, 13, 5), id="python3.13"),
]


def _launcher(version):
    """What `sync_command` puts between the interpreter and `sync`."""
    if version >= (3, 11):
        return ["-P", "-m", "worsaga.cli"]
    return ["-c", autosync._SAFE_PATH_PROGRAM]


@pytest.fixture(params=PYTHONS)
def python_version(request, monkeypatch):
    """Run the test once as Python 3.10 would see it and once as 3.11+."""
    monkeypatch.setattr(sys, "version_info", request.param)
    return request.param


def test_the_schedulers_files_resolve_inside_the_test_directory(tmp_path):
    # conftest redirects them; a real agent written by a test would be
    # loaded by the developer's own launchd at their next login.
    plist = autosync._macos_plist_path()
    for path in (
        plist, autosync._replacement_path(plist), autosync._linux_unit_dir(),
    ):
        assert Path(path).resolve().is_relative_to(tmp_path.resolve())


class TestSyncCommand:
    def test_runs_this_interpreter_not_whatever_is_first_on_path(
        self, python_version,
    ):
        # Another copy earlier on PATH - a second virtualenv, an old pipx
        # install - must not be what the scheduler ends up running.
        with patch.object(autosync.shutil, "which",
                          return_value="C:\\other\\worsaga.exe") as which:
            command = sync_command()
        assert command == [
            sys.executable, *_launcher(python_version),
            "sync", "--quiet", "--unattended",
        ]
        assert "C:\\other\\worsaga.exe" not in command
        # Not consulted at all: PATH has no say in what gets registered.
        which.assert_not_called()

    def test_the_interpreter_is_named_by_an_absolute_path(self):
        # The scheduler's PATH is not the shell's, so a bare "python"
        # would be a different lookup at run time.
        assert os.path.isabs(sync_command()[0])

    @pytest.mark.parametrize("version", [(3, 11, 0), (3, 13, 5)])
    def test_safe_path_is_asked_for_where_python_has_it(
        self, monkeypatch, version,
    ):
        monkeypatch.setattr(sys, "version_info", version)
        assert sync_command()[:4] == [
            sys.executable, "-P", "-m", "worsaga.cli",
        ]

    def test_python_310_is_never_given_the_flag_it_does_not_have(
        self, monkeypatch,
    ):
        # -P arrived in 3.11; on 3.10 it is an unknown option and the
        # scheduled job would fail to start at all. Nor is it given a
        # bare `-m`, which searches the scheduler's working directory.
        monkeypatch.setattr(sys, "version_info", (3, 10, 14))
        with patch.object(autosync.shutil, "which") as which:
            command = sync_command()
        assert command == [
            sys.executable, "-c", autosync._SAFE_PATH_PROGRAM,
            "sync", "--quiet", "--unattended",
        ]
        assert "-P" not in command and "-m" not in command
        which.assert_not_called()

    def _in_a_directory_with_a_decoy(self, tmp_path, launcher):
        """Run *launcher* ``--version`` where a ``worsaga`` package sits."""
        decoy = tmp_path / "worsaga"
        decoy.mkdir(parents=True)
        (decoy / "__init__.py").write_text("", encoding="utf-8")
        (decoy / "cli.py").write_text(
            "print('decoy ran')\ndef main():\n    pass\n", encoding="utf-8",
        )
        env = {**os.environ, "PYTHONPATH": _SRC}
        env.pop("PYTHONSAFEPATH", None)
        return subprocess.run(
            [*launcher, "--version"], capture_output=True, text=True,
            timeout=60, cwd=tmp_path, env=env,
        )

    def test_the_program_for_310_keeps_a_package_in_the_working_directory_out(
        self, tmp_path,
    ):
        # Run on whatever Python this is: without -P, `-c` begins the
        # import path with the working directory on every version.
        proc = self._in_a_directory_with_a_decoy(
            tmp_path, [sys.executable, "-c", autosync._SAFE_PATH_PROGRAM],
        )
        assert proc.returncode == 0, proc.stderr
        assert "decoy ran" not in proc.stdout
        assert proc.stdout.startswith("worsaga ")

    def test_and_without_it_the_decoy_is_what_runs(self, tmp_path):
        # The control: the same directory, the plain forms.
        for where, plain in (
            ("module", [sys.executable, "-m", "worsaga.cli"]),
            ("program", [sys.executable, "-c",
                         "from worsaga.cli import main; main()"]),
        ):
            proc = self._in_a_directory_with_a_decoy(tmp_path / where, plain)
            assert "decoy ran" in proc.stdout, plain

    def test_the_program_survives_each_schedulers_quoting(self):
        program = autosync._SAFE_PATH_PROGRAM
        # Nothing any of the three would reinterpret.
        assert not set(program) & set('"%$\\<>&')
        command = ["/usr/bin/python3.10", "-c", program, "sync"]
        # systemd: one double-quoted item, read back as it was written.
        import shlex
        assert shlex.split(autosync._systemd_exec_start(command)) == command
        assert autosync._windows_task_command(command) == (
            f'/usr/bin/python3.10 -c "{program}" sync'
        )

    @pytest.mark.skipif(sys.platform != "win32", reason="a Windows command line")
    def test_the_windows_task_string_starts_worsaga(self, tmp_path):
        # The whole /TR string, started the way the scheduler starts it:
        # as one command line, split by the program that receives it.
        task = autosync._windows_task_command(
            [sys.executable, "-c", autosync._SAFE_PATH_PROGRAM, "--version"],
        )
        proc = subprocess.run(
            task, capture_output=True, text=True, timeout=60, cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": _SRC},
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.startswith("worsaga ")

    def test_the_command_starts_worsaga(self, tmp_path):
        # Run it, rather than trust its shape: everything up to the
        # subcommand, with --version in place of the sync. The child gets
        # the source tree by PYTHONPATH because this suite is not
        # necessarily installed.
        launcher = sync_command()[:-3]
        proc = subprocess.run(
            [*launcher, "--version"], capture_output=True, text=True,
            timeout=60, cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": _SRC},
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.startswith("worsaga ")

    @pytest.mark.skipif(
        sys.version_info < (3, 11), reason="-P needs Python 3.11",
    )
    def test_a_package_in_the_working_directory_is_not_run_instead(
        self, tmp_path,
    ):
        # The scheduler picks the working directory. `-m` alone would
        # import a `worsaga` found there ahead of the installed one.
        decoy = tmp_path / "worsaga"
        decoy.mkdir()
        (decoy / "__init__.py").write_text("", encoding="utf-8")
        (decoy / "cli.py").write_text(
            "print('decoy ran')\n", encoding="utf-8",
        )
        proc = subprocess.run(
            [*sync_command()[:-3], "--version"], capture_output=True,
            text=True, timeout=60, cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": _SRC},
        )
        assert "decoy ran" not in proc.stdout
        assert proc.stdout.startswith("worsaga ")

    def test_an_interpreter_that_cannot_name_itself_uses_the_launcher(
        self, monkeypatch,
    ):
        # The one case left for the PATH lookup: an embedded Python,
        # where sys.executable is empty and there is no module form.
        monkeypatch.setattr(sys, "executable", "")
        with patch.object(autosync.shutil, "which",
                          return_value="/usr/local/bin/worsaga"):
            assert sync_command() == [
                "/usr/local/bin/worsaga", "sync", "--quiet", "--unattended",
            ]
        with patch.object(autosync.shutil, "which", return_value=None):
            assert sync_command()[0] == "worsaga"

    def test_scheduled_run_is_marked_unattended(self):
        # The scheduled job must honour the credential circuit breaker;
        # a foreground 'worsaga sync' must not, because it is the reset.
        assert "--unattended" in sync_command()

    def test_never_contains_credentials(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_TOKEN", "supersecret")
        assert "supersecret" not in " ".join(sync_command())


class TestSubprocessEnvironment:
    """Scheduler children get the normal environment minus the token."""

    def _recorded_env(self, monkeypatch):
        recorded = {}

        def fake_run(args, **kwargs):
            recorded.update(kwargs)
            return _ok()

        monkeypatch.setattr(autosync.subprocess, "run", fake_run)
        _REAL_RUN(["schtasks", "/Query"])
        return recorded["env"]

    def test_token_is_stripped(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_TOKEN", "supersecret")
        env = self._recorded_env(monkeypatch)
        assert "WORSAGA_TOKEN" not in env
        assert "supersecret" not in "".join(env.values())

    def test_ordinary_environment_survives(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_TOKEN", "supersecret")
        monkeypatch.setenv("WORSAGA_URL", "https://moodle.example.edu")
        env = self._recorded_env(monkeypatch)
        # schtasks/launchctl/systemctl need these to run at all.
        for name in ("PATH", "SYSTEMROOT", "HOME", "USERPROFILE"):
            if name in os.environ:
                assert env[name] == os.environ[name]
        assert env["WORSAGA_URL"] == "https://moodle.example.edu"


class TestSchedulerOutput:
    """What a scheduler prints is read whatever bytes are in it."""

    #: Prints the bytes given to it in hexadecimal, and nothing else.
    _PRINTS = "import sys; sys.stdout.buffer.write(bytes.fromhex(sys.argv[1]))"

    def _said(self, raw):
        return _REAL_RUN([sys.executable, "-c", self._PRINTS, raw.hex()])

    def test_a_byte_that_means_nothing_stops_nothing(self):
        # A German Windows writes the status of a running task with byte
        # 0x81, which the code page Python reads a pipe in does not have.
        # Reading a task listing raised UnicodeDecodeError.
        said = self._said(
            b'"Ausgef\x81hrt"\n' + bytes(range(128, 256)) + b"\nend\n"
        )
        assert said.returncode == 0
        assert said.stdout.startswith('"Ausgef')
        assert said.stdout.endswith("end\n")

    @pytest.mark.skipif(os.name != "nt", reason="Windows' code pages")
    @pytest.mark.parametrize(("page", "raw"), [
        # A terminal set to UTF-8, the usual two of a German and a French
        # Windows, and a program with no console: the system's own.
        (65001, b"sp\xc3\xa9cifi\xc3\xa9"), (850, b"sp\x82cifi\x82"),
        (1252, b"sp\xe9cifi\xe9"), (0, None), (708, None),
    ])
    def test_windows_output_is_read_as_the_console_writes_it(
        self, monkeypatch, page, raw,
    ):
        import ctypes

        monkeypatch.setattr(
            ctypes.windll.kernel32, "GetConsoleOutputCP", lambda: page,
        )
        if raw is None:
            try:
                raw = "sp\u00e9cifi\u00e9".encode("oem")
            except UnicodeEncodeError:
                pytest.skip("the system's code page has no such letter")
        assert self._said(raw).stdout == "sp\u00e9cifi\u00e9"

    @pytest.mark.skipif(os.name != "nt", reason="schtasks")
    def test_schtasks_does_write_so(self):
        """Asked for something it has no such option for, it quotes it: no
        task is looked at. In a console of its own, set to each page."""
        program = (
            "import ctypes, sys\n"
            "from worsaga import autosync\n"
            "asked = '/\u00e9\u00df'\n"
            "for page in (65001, 850, 1252):\n"
            "    ctypes.windll.kernel32.SetConsoleOutputCP(page)\n"
            "    said = autosync._run(['schtasks', '/Query', asked])\n"
            "    if asked not in said.stderr + said.stdout:\n"
            "        sys.exit(ascii((page, said)))\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", program], capture_output=True, text=True,
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=120,
            env={**os.environ,
                 "PYTHONPATH": str(Path(autosync.__file__).parents[1])},
        )
        assert done.returncode == 0, done.stderr


class TestInstallWindows:
    def test_dry_run_executes_nothing(self, windows):
        def explode(args):
            raise AssertionError("dry run must not execute anything")

        with patch.object(autosync, "_run", explode):
            result = install_autosync(30, dry_run=True)
        assert result["dry_run"] is True
        assert result["installed"] is False
        run = result["actions"][0]["run"]
        assert run[:2] == ["schtasks", "/Create"]
        assert "/MO" in run and run[run.index("/MO") + 1] == "30"
        assert WINDOWS_TASK_NAME in run
        assert not autosync.autosync_record_path().exists()

    def test_real_install_writes_record(self, windows):
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            result = install_autosync(45)
        assert result["installed"] is True
        # The post-install health check re-queried the scheduler.
        assert result["verified"] is True
        record = json.loads(
            autosync.autosync_record_path().read_text(encoding="utf-8")
        )
        assert record["interval_minutes"] == 45
        assert record["method"] == "schtasks"
        assert record["command"] == result["command"]

    def test_failed_install_reports_error(self, windows):
        with patch.object(autosync, "_run", return_value=_fail("access denied")):
            result = install_autosync(30)
        assert result["installed"] is False
        assert result["error"] == "access denied"
        assert not autosync.autosync_record_path().exists()

    def test_interval_clamped(self, windows):
        with patch.object(autosync, "_run", return_value=_ok()):
            low = install_autosync(1)
            high = install_autosync(999999)
        assert low["interval_minutes"] == MIN_INTERVAL_MINUTES
        assert high["interval_minutes"] == MAX_INTERVAL_MINUTES

    def test_record_write_failure_is_structured(self, windows):
        # The scheduler entry is registered before the record write; a
        # failed os.replace must produce a structured result, never an
        # exception that hides an active job.
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)), \
             patch("worsaga.autosync.os.replace",
                   side_effect=PermissionError("Access is denied")):
            result = install_autosync(30)
        assert result["installed"] is True
        assert result["record_written"] is False
        assert "scheduler entry was registered" in result["record_error"]
        assert result["verified"] is True
        assert not autosync.autosync_record_path().exists()
        # The atomic writer cleaned up its temp file on failure.
        parent = autosync.autosync_record_path().parent
        assert not list(parent.glob("*.tmp"))

    def test_reinstall_write_failure_quarantines_old_record(self, windows):
        autosync._write_record({
            "interval_minutes": 15,
            "command": ["old"],
            "method": "schtasks",
        })
        record_path = autosync.autosync_record_path()
        old_bytes = record_path.read_bytes()
        real_replace = autosync.os.replace

        def fail_new_record(src, dst):
            if str(dst) == str(record_path):
                raise PermissionError("Access is denied")
            return real_replace(src, dst)

        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)), \
             patch("worsaga.autosync.os.replace",
                   side_effect=fail_new_record):
            result = install_autosync(30)

        assert result["installed"] is True
        assert result["verified"] is True
        assert result["record_written"] is False
        assert result["record_stale"] is True
        assert not record_path.exists()
        stale_path = autosync._stale_record_path()
        assert stale_path.read_bytes() == old_bytes
        assert not list(record_path.parent.glob("*.tmp"))

        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            status = autosync_status()
        assert status["installed"] is True
        assert status["record"] is None
        assert status["record_stale"] is True
        assert "invalidated" in status["record_error"]

    def test_reinstall_aborts_if_old_record_cannot_be_quarantined(
        self, windows,
    ):
        autosync._write_record({
            "interval_minutes": 15,
            "command": ["old"],
            "method": "schtasks",
        })
        record_path = autosync.autosync_record_path()
        old_bytes = record_path.read_bytes()

        with patch.object(autosync, "_run") as run, \
             patch("worsaga.autosync.os.replace",
                   side_effect=PermissionError("record is locked")):
            result = install_autosync(30)

        assert result["installed"] is False
        assert result["record_written"] is False
        assert result["record_stale"] is False
        assert "scheduler was not changed" in result["error"].lower()
        assert record_path.read_bytes() == old_bytes
        assert not autosync._stale_record_path().exists()
        run.assert_not_called()

    def test_successful_install_clears_quarantined_record(self, windows):
        stale_path = autosync._stale_record_path()
        stale_path.write_text('{"interval_minutes": 15}', encoding="utf-8")

        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            result = install_autosync(30)

        assert result["installed"] is True
        assert result["record_written"] is True
        assert result["record_stale"] is False
        assert not stale_path.exists()
        record = json.loads(
            autosync.autosync_record_path().read_text(encoding="utf-8")
        )
        assert record["interval_minutes"] == 30

    def test_record_write_success_reports_record_written(self, windows):
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            result = install_autosync(30)
        assert result["record_written"] is True
        assert "record_error" not in result

    def test_install_verification_failure_warns(self, windows):
        def flaky(args):
            if args[:2] == ["schtasks", "/Create"]:
                return _ok()
            return _fail("task vanished")

        with patch.object(autosync, "_run", side_effect=flaky):
            result = install_autosync(30)
        assert result["installed"] is True
        assert result["verified"] is False
        assert "not report the job" in result["warning"]

    def test_command_paths_with_spaces_are_quoted(self, windows):
        with patch.object(autosync, "sync_command",
                          return_value=["C:\\My Tools\\worsaga.exe",
                                        "sync", "--quiet"]):
            result = install_autosync(30, dry_run=True)
        run = result["actions"][0]["run"]
        task_command = run[run.index("/TR") + 1]
        assert task_command.startswith('"C:\\My Tools\\worsaga.exe"')


    def test_dry_run_shows_the_command_that_would_be_registered(
        self, windows, python_version,
    ):
        with patch.object(autosync.shutil, "which",
                          return_value="C:\\other\\worsaga.exe"):
            result = install_autosync(30, dry_run=True)
        run = result["actions"][0]["run"]
        task_command = run[run.index("/TR") + 1]
        assert result["command"] == sync_command()
        assert sys.executable in task_command
        launcher = _launcher(python_version)
        if launcher[0] == "-c":
            # The program is one argument of the task's command line.
            launcher = ["-c", f'"{launcher[1]}"']
        assert task_command.endswith(
            " ".join([*launcher, "sync", "--quiet", "--unattended"])
        )
        assert "other" not in task_command

    def test_no_random_delay_is_claimed_where_schtasks_has_none(self, windows):
        result = install_autosync(30, dry_run=True)
        # The switches this registers with cannot set one, so the result
        # says zero rather than implying a delay that is not there.
        assert result["jitter_seconds"] == 0
        assert "RandomDelay" not in json.dumps(result["actions"])

    def test_the_record_keeps_what_was_registered(self, windows):
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            install_autosync(30)
        record = json.loads(
            autosync.autosync_record_path().read_text(encoding="utf-8")
        )
        assert record["command"] == sync_command()
        assert record["jitter_seconds"] == 0


def _systemd_exec_start_argv(line):
    """Read an ``ExecStart=`` value back into argv, by systemd's rules.

    Written from systemd.service(5) ("Command lines"), systemd.syntax(7)
    and systemd.unit(5) ("Specifiers"), and from what config_parse_exec()
    does with the first word: a quote may only open a word and the word
    ends with it; backslash escapes are C-style inside quotes and out;
    "%%" is a percent sign and no other specifier is expected here;
    "$NAME" would be substituted unless the program carries the ":"
    prefix; and the program, once unquoted, may hold no quote of either
    kind, no backslash, none of the glob characters "*", "?" and "[" (as
    of systemd 261), no DEL and no control character, or the line is
    refused. Raises AssertionError for anything systemd would refuse or
    read differently. Nothing here imports Worsaga.
    """
    escapes = {"\\": "\\", '"': '"', "'": "'", "n": "\n", "t": "\t"}
    words, i = [], 0
    while i < len(line):
        if line[i] in " \t":
            i += 1
            continue
        word, quote = "", None
        if line[i] in "\"'":
            quote, i = line[i], i + 1
        while i < len(line):
            ch = line[i]
            if quote and ch == quote:
                i += 1
                assert i == len(line) or line[i] in " \t", line
                break
            if not quote and ch in " \t":
                break
            assert quote or ch not in "\"'", f"a quote inside a word: {line}"
            if ch == "\\":
                assert line[i + 1] in escapes, line
                word, i = word + escapes[line[i + 1]], i + 2
                continue
            word, i = word + ch, i + 1
        else:
            assert not quote, f"unbalanced quote: {line}"
        words.append(word)
    program = words[0]
    prefixes = set()
    while program and program[0] in "-@:+!":
        prefixes.add(program[0])
        program = program[1:]
    argv = [program, *words[1:]]
    for index, word in enumerate(argv):
        assert "%" not in word.replace("%%", ""), f"a specifier: {word}"
        word = word.replace("%%", "%")
        if ":" not in prefixes:
            assert "$" not in word, f"would be substituted: {word}"
        argv[index] = word
    program = argv[0]
    assert program.startswith("/"), program
    assert not any(
        ch in "\"'\\*?[\x7f" or ord(ch) < 32 for ch in program
    ), f"systemd refuses the program {program!r}"
    assert not any(
        ch == "\x7f" or ord(ch) < 32 for word in argv for ch in word
    ), f"a control character in {line!r}"
    return argv


class TestSystemdQuoting:
    """An interpreter's path, written so systemd reads it back unchanged.

    The rules are systemd's (systemd.syntax, systemd.unit and the command
    line section of systemd.service); nothing here runs systemd.
    """

    TAIL = "-P -m worsaga.cli sync --quiet --unattended"

    def _exec_start(self, interpreter):
        return autosync._systemd_exec_start([
            interpreter, "-P", "-m", "worsaga.cli",
            "sync", "--quiet", "--unattended",
        ])

    def test_an_ordinary_path_is_left_alone(self):
        line = self._exec_start("/home/user/.venv/bin/python")
        assert line == f"/home/user/.venv/bin/python {self.TAIL}"

    def test_a_space_is_quoted(self):
        line = self._exec_start("/home/user/My Study/bin/python")
        assert line == f'"/home/user/My Study/bin/python" {self.TAIL}'

    def test_a_percent_sign_is_doubled(self):
        # %h is the home directory to systemd, %b the boot id: a path
        # that held either was silently a different path.
        assert autosync._systemd_quote("/srv/proj%build/python") == (
            "/srv/proj%%build/python"
        )
        line = self._exec_start("/home/user/My Study %h/bin/python")
        assert line == f'"/home/user/My Study %%h/bin/python" {self.TAIL}'

    @pytest.mark.parametrize("interpreter", [
        "/home/o'brien/.venv/bin/python",
        '/srv/say "hi"/bin/python',
        "/srv/back\\slash/bin/python",
        "/home/user/[Fall]/bin/python",
        "/srv/what?/bin/python",
        "/srv/star*/bin/python",
    ])
    def test_an_interpreter_systemd_will_not_name_runs_through_env(
        self, interpreter,
    ):
        # Quoting is not enough for the program itself: systemd refuses
        # one whose path holds a quote of either kind, a backslash or a
        # glob character, however it is written. As an argument to env it
        # is fine.
        line = self._exec_start(interpreter)
        assert line.startswith("/usr/bin/env ")
        assert _systemd_exec_start_argv(line) == [
            "/usr/bin/env", interpreter, "-P", "-m", "worsaga.cli",
            "sync", "--quiet", "--unattended",
        ]

    def test_a_single_quote_is_kept_inside_double_quotes(self):
        line = self._exec_start("/home/o'brien/.venv/bin/python")
        assert line == (
            f'/usr/bin/env "/home/o\'brien/.venv/bin/python" {self.TAIL}'
        )

    def test_env_and_a_dollar_sign_together(self):
        # The prefix belongs to the program, which is env now.
        line = self._exec_start("/home/o'brien/$x/bin/python")
        assert line.startswith(":/usr/bin/env ")
        assert _systemd_exec_start_argv(line)[:2] == [
            "/usr/bin/env", "/home/o'brien/$x/bin/python",
        ]

    @pytest.mark.parametrize("interpreter", [
        # env would read the path as a variable to set.
        "/home/o'brien/a=b/bin/python",
        "/home/user/[a=b]/bin/python",
        # Nothing carries a control character through a unit file.
        "/home/user/new\nline/bin/python",
    ])
    def test_a_path_no_unit_can_run_is_refused(self, interpreter):
        with pytest.raises(ValueError, match="systemd"):
            self._exec_start(interpreter)

    @pytest.mark.parametrize("interpreter", [
        "/home/user/.venv/bin/python",
        "/home/user/My Study/bin/python",
        "/home/user/50% done/bin/python",
        "/home/user/dir$1/.venv/bin/python",
        "/home/user/my $HOME/bin/python",
        "/home/o'brien/.venv/bin/python",
        "/home/user/[Fall]/bin/python",
    ])
    def test_every_line_reads_back_as_the_command(self, interpreter):
        # The 3.10 program has "[" in it, which is fine in an argument:
        # only the program is held to the stricter rule.
        assert "[" in autosync._SAFE_PATH_PROGRAM
        command = [interpreter, "-c", autosync._SAFE_PATH_PROGRAM, "sync"]
        argv = _systemd_exec_start_argv(autosync._systemd_exec_start(command))
        if argv[0] == "/usr/bin/env":
            argv = argv[1:]
        assert argv == command

    def test_install_says_so_instead_of_writing_a_unit_systemd_refuses(
        self, linux, monkeypatch,
    ):
        monkeypatch.setattr(
            autosync, "sync_command",
            lambda: ["/home/o'brien/a=b/bin/python", "-P", "-m", "worsaga.cli"],
        )
        with patch.object(autosync.shutil, "which",
                          return_value="/usr/bin/systemctl"):
            result = install_autosync(30, dry_run=True)
        assert result["installed"] is False
        assert "systemd" in result["error"]
        assert not [a for a in result["actions"] if "write" in a]

    def test_a_double_quote_and_a_backslash_are_escaped(self):
        assert autosync._systemd_quote('a"b') == '"a\\"b"'
        assert autosync._systemd_quote("a\\b") == '"a\\\\b"'

    def test_a_dollar_sign_turns_substitution_off_for_the_line(self):
        # The documented escape is "$$", but the manual does not say what
        # that means in the program to execute, and that is where a "$"
        # is. The ":" prefix switches variable substitution off for the
        # whole command, so the text stays exactly what it was.
        line = self._exec_start("/home/user/dir$1/.venv/bin/python")
        assert line == f":/home/user/dir$1/.venv/bin/python {self.TAIL}"
        assert "$$" not in line

    def test_the_prefix_goes_inside_the_quotes(self):
        # config_parse_exec() unquotes the first word, then reads the
        # prefixes off the result, as the reader above does.
        line = self._exec_start("/home/user/my $HOME/bin/python")
        assert line == f'":/home/user/my $HOME/bin/python" {self.TAIL}'

    def test_no_prefix_without_a_dollar_sign(self):
        assert not self._exec_start("/usr/bin/python3").startswith(":")

    def test_the_unit_file_carries_the_quoted_line(self, linux, monkeypatch):
        monkeypatch.setattr(
            autosync, "sync_command",
            lambda: ["/home/user/50% done/python", "-m", "worsaga.cli"],
        )
        with patch.object(autosync.shutil, "which",
                          return_value="/usr/bin/systemctl"):
            result = install_autosync(30, dry_run=True)
        service = [a for a in result["actions"] if "write" in a][0]["content"]
        assert 'ExecStart="/home/user/50%% done/python" -m worsaga.cli' in service


class TestInstallMacos:
    def test_the_preview_lists_the_unload_a_real_install_performs(self, macos):
        result = install_autosync(30, dry_run=True)
        runs = [a["run"][:2] for a in result["actions"] if "run" in a]
        assert runs == [["launchctl", "unload"], ["launchctl", "load"]]

    def test_a_real_install_runs_exactly_what_the_preview_listed(
        self, macos, tmp_path, monkeypatch,
    ):
        plist = tmp_path / "LaunchAgents" / "com.worsaga.autosync.plist"
        monkeypatch.setattr(autosync, "_macos_plist_path", lambda: plist)
        planned = [
            a["run"] for a in install_autosync(30, dry_run=True)["actions"]
            if "run" in a
        ]
        launchctl = _QuietLaunchctl()
        with patch.object(autosync, "_run", side_effect=launchctl):
            result = install_autosync(30)
        assert result["installed"] is True
        # The listings in between only read; what changes launchd is
        # what the preview showed.
        changed = [argv for argv in launchctl.calls if argv[1] != "list"]
        assert changed == planned

    def test_no_random_delay_is_claimed_where_launchd_has_none(self, macos):
        result = install_autosync(30, dry_run=True)
        assert result["jitter_seconds"] == 0
        plist = result["actions"][0]["content"]
        assert "<key>StartInterval</key>" in plist
        assert "Random" not in plist

    def test_dry_run_plist_content(self, macos):
        with patch.object(autosync, "sync_command",
                          return_value=["/usr/local/bin/worsaga",
                                        "sync", "--quiet"]):
            result = install_autosync(30, dry_run=True)
        assert result["method"] == "launchd"
        write = result["actions"][0]
        assert write["write"].endswith("com.worsaga.autosync.plist")
        assert "<string>/usr/local/bin/worsaga</string>" in write["content"]
        assert "<integer>1800</integer>" in write["content"]

    def test_plist_content_is_escaped(self, macos):
        with patch.object(autosync, "sync_command",
                          return_value=["/tmp/<odd>&name", "sync", "--quiet"]):
            result = install_autosync(30, dry_run=True)
        content = result["actions"][0]["content"]
        assert "<odd>" not in content
        assert "&lt;odd&gt;&amp;name" in content


class TestAMacosInstallLaunchdRefused:
    """launchd loads every agent in LaunchAgents at login.

    A first install whose load failed reported that nothing was
    installed and left its plist there, so the job started at the next
    login anyway, with no record of it.
    """

    @pytest.fixture
    def plist(self, macos, tmp_path, monkeypatch):
        path = tmp_path / "LaunchAgents" / "com.worsaga.autosync.plist"
        monkeypatch.setattr(autosync, "_macos_plist_path", lambda: path)
        return path

    @staticmethod
    def _install(load):
        def run(argv, **kwargs):
            if argv[:2] == ["launchctl", "load"]:
                return load()
            if argv[:2] == ["launchctl", "list"]:
                return _ok("PID\tStatus\tLabel\n")
            # The unload ahead of it fails on a first install.
            return _fail("Could not find specified service")

        with patch.object(autosync, "_run", side_effect=run):
            return install_autosync(30)

    @staticmethod
    def _timed_out():
        raise subprocess.TimeoutExpired(["launchctl", "load"], 30)

    @pytest.mark.parametrize("ending", ["refused", "timed out"])
    def test_a_first_install_leaves_no_agent_behind(self, plist, ending):
        load = (
            (lambda: _fail("Load failed: 5: Input/output error"))
            if ending == "refused" else self._timed_out
        )
        result = self._install(load)
        assert result["installed"] is False
        assert result["error"]
        assert not plist.exists()

    def test_a_reinstall_leaves_the_agent_file_where_it_was(self, plist):
        plist.parent.mkdir(parents=True)
        plist.write_bytes(b"<plist/>\r\n")
        result = self._install(lambda: _fail("Load failed: 5: Input/output error"))
        assert result["installed"] is False
        assert plist.read_bytes() == b"<plist/>\r\n"

    def test_an_agent_file_that_will_not_go_is_reported(
        self, plist, monkeypatch,
    ):
        real_unlink = type(plist).unlink

        def _unlink(path, *args, **kwargs):
            if path == plist:
                raise PermissionError(13, "Permission denied")
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(type(plist), "unlink", _unlink)
        result = self._install(lambda: _fail("Load failed: 5: Input/output error"))
        assert result["installed"] is False
        assert "Input/output error" in result["error"]
        assert "launchd loads it at the next login" in result["error"]
        assert str(plist) in result["error"]


class _QuietLaunchctl:
    """launchctl as its manual describes it.

    The legacy ``load`` and ``unload`` exit 0 unless they were used
    wrongly, and print why they failed instead; ``list`` is what says
    whether a job is loaded. *loads* and *unloads* say, call by call,
    whether each one works (the last answer repeats).
    """

    def __init__(self, *, loaded=False, loads=(True,), unloads=(True,),
                 listing=True):
        self.loaded = loaded
        self.loads = list(loads)
        self.unloads = list(unloads)
        self.listing = listing
        self.calls = []

    @staticmethod
    def _next(answers):
        return answers.pop(0) if len(answers) > 1 else answers[0]

    def ran(self, verb):
        return [call for call in self.calls if call[1] == verb]

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        verb = argv[1]
        if verb == "list":
            if not self.listing:
                return _fail("Could not list services")
            rows = ["PID\tStatus\tLabel", "-\t0\tcom.example.other"]
            if self.loaded:
                rows.append(f"-\t0\t{autosync.MACOS_LABEL}")
            return _ok("\n".join(rows) + "\n")
        if verb == "load":
            if self._next(self.loads):
                self.loaded = True
                return _ok()
            return subprocess.CompletedProcess(
                argv, 0, "", "Load failed: 5: Input/output error\n",
            )
        if verb in ("unload", "remove"):
            if self._next(self.unloads):
                self.loaded = False
                return _ok()
            return subprocess.CompletedProcess(
                argv, 0, "", "Unload failed: 5: Input/output error\n",
            )
        raise AssertionError(f"unexpected launchctl call: {argv}")


def _unreadable_after_the_first_load(launchctl):
    """Run *launchctl*, whose listing cannot be read once: after its first load."""
    failed = []

    def run(argv, **kwargs):
        if argv[1] == "list" and not failed and launchctl.ran("load"):
            failed.append(argv)
            launchctl.calls.append(list(argv))
            return _fail("Could not list services")
        return launchctl(argv)

    return run


class TestMacosSuccessIsWhatLaunchdLists:
    """A zero exit from the legacy launchctl commands proves nothing."""

    #: What a working thirty-minute agent from an earlier install holds.
    PREVIOUS = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0">'
        b"<dict><key>StartInterval</key><integer>1800</integer></dict>"
        b"</plist>\n"
    )

    @pytest.fixture
    def plist(self, macos, tmp_path, monkeypatch):
        path = tmp_path / "LaunchAgents" / "com.worsaga.autosync.plist"
        monkeypatch.setattr(autosync, "_macos_plist_path", lambda: path)
        return path

    @pytest.fixture
    def previous(self, plist):
        plist.parent.mkdir(parents=True)
        plist.write_bytes(self.PREVIOUS)
        autosync._write_record({
            "interval_minutes": 30, "method": "launchd",
            "command": sync_command(),
        })
        return plist

    def test_a_first_install_launchd_does_not_list_leaves_nothing(self, plist):
        launchctl = _QuietLaunchctl(loads=[False])
        with patch.object(autosync, "_run", side_effect=launchctl):
            result = install_autosync(30)
        assert result["installed"] is False
        assert "Input/output error" in result["error"]
        assert "does not list" in result["error"]
        assert not plist.exists()
        assert not autosync.autosync_record_path().exists()
        assert launchctl.loaded is False

    def test_a_first_install_whose_listing_cannot_be_read_is_undone(
        self, plist,
    ):
        launchctl = _QuietLaunchctl(listing=False)
        with patch.object(autosync, "_run", side_effect=launchctl):
            result = install_autosync(30)
        assert result["installed"] is False
        assert "could not be read" in result["error"]
        assert not plist.exists()
        assert not autosync.autosync_record_path().exists()
        # Nothing is loaded while launchd cannot say the label is free,
        # and what may still hold it is said, not taken as gone.
        assert launchctl.ran("load") == []
        assert launchctl.loaded is False
        assert "keeps running" in result["error"]

    def test_a_first_install_left_loaded_is_reported_as_running(self, plist):
        # The load works, the listing after it cannot be read, and the
        # unload that undoes it is ignored: launchd still runs the job,
        # and the agent file and the record are gone.
        launchctl = _QuietLaunchctl(unloads=[True, False])
        run = _unreadable_after_the_first_load(launchctl)
        with patch.object(autosync, "_run", side_effect=run):
            result = install_autosync(30)
        assert result["installed"] is False
        assert launchctl.loaded is True
        assert not plist.exists()
        assert not autosync.autosync_record_path().exists()
        assert "still lists" in result["error"]
        assert "keeps running" in result["error"]
        assert "'worsaga auto-sync remove'" in result["error"]

    def test_a_listed_install_is_an_install(self, plist):
        launchctl = _QuietLaunchctl()
        with patch.object(autosync, "_run", side_effect=launchctl):
            result = install_autosync(30)
        assert result["installed"] is True
        assert result["verified"] is True
        assert "error" not in result
        assert plist.exists()
        assert autosync.autosync_record_path().exists()

    def test_a_refused_reinstall_puts_the_previous_agent_back(self, previous):
        # The thirty-minute agent is loaded; the sixty-minute one is not
        # taken; the thirty-minute one is loaded again from its own bytes.
        launchctl = _QuietLaunchctl(loaded=True, loads=[False, True])
        with patch.object(autosync, "_run", side_effect=launchctl):
            result = install_autosync(60)
            status = autosync_status()
        assert result["installed"] is False
        assert "Input/output error" in result["error"]
        assert "put back" in result["error"]
        assert "loaded again" in result["error"]
        assert previous.read_bytes() == self.PREVIOUS
        assert launchctl.loaded is True
        assert status["installed"] is True

    def test_a_previous_agent_launchd_will_not_reload_is_still_put_back(
        self, previous,
    ):
        launchctl = _QuietLaunchctl(loaded=True, loads=[False])
        with patch.object(autosync, "_run", side_effect=launchctl):
            result = install_autosync(60)
        assert result["installed"] is False
        assert previous.read_bytes() == self.PREVIOUS
        assert "next login" in result["error"]
        assert launchctl.loaded is False

    def test_an_old_agent_that_will_not_unload_is_not_taken_for_the_new(
        self, previous,
    ):
        # The thirty-minute agent stays loaded through the unload. A load
        # of the sixty-minute one would fail against it, and the listing
        # after that would name the old job's label as the new one's.
        launchctl = _QuietLaunchctl(loaded=True, unloads=[False], loads=[False])
        with patch.object(autosync, "_run", side_effect=launchctl):
            result = install_autosync(60)
        assert result["installed"] is False
        assert "verified" not in result
        assert result["record_stale"] is True
        assert not autosync.autosync_record_path().exists()
        assert launchctl.ran("load") == []
        assert "still lists" in result["error"]
        assert "Unload failed" in result["error"]
        # What runs is the old agent, from its own unchanged file.
        assert launchctl.loaded is True
        assert previous.read_bytes() == self.PREVIOUS
        assert "never unloaded" in result["error"]
        assert "loaded again" not in result["error"]

    def test_a_new_agent_that_will_not_unload_is_not_called_the_old_one(
        self, previous,
    ):
        # The sixty-minute agent loads, the listing after it cannot be
        # read, and the unload that undoes it is ignored. The label stays
        # listed, but the job behind it is the new one, not the old one
        # put back.
        launchctl = _QuietLaunchctl(loaded=True, unloads=[True, False])
        run = _unreadable_after_the_first_load(launchctl)
        with patch.object(autosync, "_run", side_effect=run):
            result = install_autosync(60)
        assert result["installed"] is False
        assert "loaded again" not in result["error"]
        assert "may be the new one" in result["error"]
        assert len(launchctl.ran("load")) == 1
        assert launchctl.loaded is True
        assert previous.read_bytes() == self.PREVIOUS

    def test_a_new_agent_file_that_cannot_be_written_stops_nothing(
        self, previous, monkeypatch,
    ):
        # A full disk or a read-only folder: the file is replaced in one
        # step or not at all, so the thirty-minute agent and its file are
        # untouched, and launchd has nothing to be asked.
        launchctl = _QuietLaunchctl(loaded=True)

        def _full(path, data):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(autosync, "_replace_file", _full)
        record_before = autosync.autosync_record_path().read_bytes()
        with patch.object(autosync, "_run", side_effect=launchctl):
            result = install_autosync(60)
            asked = list(launchctl.calls)
            status = autosync_status()
        assert result["installed"] is False
        assert "No space left on device" in result["error"]
        assert asked == []
        assert launchctl.loaded is True
        assert previous.read_bytes() == self.PREVIOUS
        assert "scheduler was not changed" in result["error"]
        assert "holds the new one" not in result["error"]
        # The thirty-minute job runs on, and so does what is known of it.
        assert result.get("record_stale", False) is False
        assert "record_error" not in result
        assert autosync.autosync_record_path().read_bytes() == record_before
        assert not autosync._stale_record_path().exists()
        assert status["record_stale"] is False
        assert status["record"]["interval_minutes"] == 30

    def test_a_record_that_cannot_be_put_back_is_still_called_stale(
        self, previous, monkeypatch,
    ):
        launchctl = _QuietLaunchctl(loaded=True)

        def _full(path, data):
            raise OSError(28, "No space left on device")

        real_replace = autosync.os.replace
        tried = []

        def _no_way_back(source, destination):
            if Path(destination) == autosync.autosync_record_path():
                tried.append((Path(source), Path(destination)))
                raise PermissionError(13, "Permission denied")
            return real_replace(source, destination)

        monkeypatch.setattr(autosync, "_replace_file", _full)
        monkeypatch.setattr(autosync.os, "replace", _no_way_back)
        with patch.object(autosync, "_run", side_effect=launchctl):
            result = install_autosync(60)
        # The way back was tried - the set-aside record over the live one -
        # and failed; only then is the record still called stale.
        assert tried == [
            (autosync._stale_record_path(), autosync.autosync_record_path()),
        ]
        assert result["installed"] is False
        assert result["record_stale"] is True
        assert "invalidated" in result["record_error"]
        assert autosync._stale_record_path().exists()

    def test_a_folder_that_cannot_be_made_stops_nothing(
        self, plist, monkeypatch,
    ):
        # A first install whose LaunchAgents folder cannot be made: a job
        # some other install left under the label keeps running.
        real_mkdir = type(plist).mkdir

        def _mkdir(path, *args, **kwargs):
            if path == plist.parent:
                raise PermissionError(13, "Permission denied")
            return real_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(type(plist), "mkdir", _mkdir)
        launchctl = _QuietLaunchctl(loaded=True)
        with patch.object(autosync, "_run", side_effect=launchctl):
            result = install_autosync(30)
        assert result["installed"] is False
        assert "scheduler was not changed" in result["error"]
        assert launchctl.calls == []
        assert launchctl.loaded is True

    @pytest.mark.parametrize("reload", ["refused", "accepted"])
    def test_a_rollback_it_cannot_see_is_not_called_loaded(
        self, previous, reload,
    ):
        # The sixty-minute agent is not taken. Undoing it, launchd's job
        # listing cannot be read, so whether the thirty-minute agent is
        # running again is not known, whatever its load said.
        launchctl = _QuietLaunchctl(loaded=True, loads=[False, True])

        def run(argv, **kwargs):
            if launchctl.ran("load") and argv[1] == "list":
                launchctl.calls.append(list(argv))
                return _fail("Could not list services")
            if launchctl.ran("load") and argv[1] == "load" and reload == "refused":
                launchctl.calls.append(list(argv))
                raise OSError(5, "Input/output error")
            return launchctl(argv)

        with patch.object(autosync, "_run", side_effect=run):
            result = install_autosync(60)
        assert result["installed"] is False
        assert len(launchctl.ran("load")) == 2
        assert previous.read_bytes() == self.PREVIOUS
        assert "put back unchanged" in result["error"]
        assert "loaded again" not in result["error"]
        assert "could not be read" in result["error"]
        assert "next login" in result["error"]

    def test_a_reinstall_that_times_out_puts_the_previous_agent_back(
        self, previous,
    ):
        launchctl = _QuietLaunchctl(loaded=True)

        def run(argv, **kwargs):
            if argv[1] == "load" and len(launchctl.calls) < 3:
                launchctl.calls.append(list(argv))
                raise subprocess.TimeoutExpired(argv, 30)
            return launchctl(argv)

        with patch.object(autosync, "_run", side_effect=run):
            result = install_autosync(60)
        assert result["installed"] is False
        assert previous.read_bytes() == self.PREVIOUS

    def test_a_removal_launchd_ignored_removes_nothing(self, previous):
        launchctl = _QuietLaunchctl(loaded=True, unloads=[False])
        with patch.object(autosync, "_run", side_effect=launchctl):
            result = remove_autosync()
        assert result["removed"] is False
        assert "still lists" in result["error"]
        assert "Input/output error" in result["error"]
        assert previous.read_bytes() == self.PREVIOUS
        assert autosync.autosync_record_path().exists()

    def test_a_removal_that_cannot_be_confirmed_removes_nothing(
        self, previous,
    ):
        launchctl = _QuietLaunchctl(loaded=True)
        listed = []

        def run(argv, **kwargs):
            # The listing works before the unload and not after it.
            if argv[1] == "list" and listed:
                launchctl.calls.append(list(argv))
                return _fail("Could not list services")
            if argv[1] == "list":
                listed.append(True)
            return launchctl(argv)

        with patch.object(autosync, "_run", side_effect=run):
            result = remove_autosync()
        assert result["removed"] is False
        assert "could not be read" in result["error"]
        assert previous.exists()
        assert autosync.autosync_record_path().exists()

    def test_a_removal_launchd_confirms_removes_everything(self, previous):
        launchctl = _QuietLaunchctl(loaded=True)
        with patch.object(autosync, "_run", side_effect=launchctl):
            result = remove_autosync()
        assert result["removed"] is True
        assert "error" not in result
        assert not previous.exists()
        assert not autosync.autosync_record_path().exists()


class TestASchedulerThatFailsWithoutSayingWhy:
    """An empty reason is still a failure, and says which command failed."""

    @staticmethod
    def _silent(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "")

    def test_a_windows_install(self, windows):
        with patch.object(autosync, "_run", side_effect=self._silent):
            result = install_autosync(30)
        assert result["installed"] is False
        assert "schtasks /Create" in result["error"]
        assert "exit status 1" in result["error"]

    def test_a_windows_removal(self, windows):
        autosync._write_record({"interval_minutes": 30, "method": "schtasks"})

        def run(argv, **kwargs):
            if argv[:2] == ["schtasks", "/Query"]:
                return _ok(_TASK_ROW)
            return self._silent(argv)

        with patch.object(autosync, "_run", side_effect=run):
            result = remove_autosync()
        assert result["removed"] is False
        assert "schtasks /Delete" in result["error"]
        assert autosync.autosync_record_path().exists()

    def test_a_systemd_install_stops_at_a_failed_reload(
        self, linux, tmp_path, monkeypatch,
    ):
        monkeypatch.setattr(
            autosync, "_linux_unit_dir", lambda: tmp_path / "systemd" / "user",
        )
        monkeypatch.setattr(
            autosync.shutil, "which", lambda name: "/usr/bin/systemctl",
        )
        ran = []

        def run(argv, **kwargs):
            ran.append(list(argv))
            if argv[2] == "daemon-reload":
                return self._silent(argv)
            return _ok("LoadState=loaded\nActiveState=active")

        with patch.object(autosync, "_run", side_effect=run):
            result = install_autosync(30)
        assert result["installed"] is False
        assert "daemon-reload" in result["error"]
        assert not any("enable" in argv for argv in ran)
        assert not autosync.autosync_record_path().exists()

    def test_a_systemd_removal_reload_warning_says_what_failed(
        self, linux, tmp_path, monkeypatch,
    ):
        monkeypatch.setattr(
            autosync, "_linux_unit_dir", lambda: tmp_path / "systemd" / "user",
        )
        monkeypatch.setattr(
            autosync.shutil, "which", lambda name: "/usr/bin/systemctl",
        )

        def run(argv, **kwargs):
            if argv[2] == "daemon-reload":
                return self._silent(argv)
            return _ok("LoadState=not-found")

        with patch.object(autosync, "_run", side_effect=run):
            result = remove_autosync()
        assert "daemon-reload" in result["warning"]
        assert "exit status 1" in result["warning"]

    @pytest.mark.parametrize("structured", [[], ["--json"]])
    def test_the_command_line_exits_non_zero(self, windows, capsys, structured):
        with patch.object(autosync, "_run", side_effect=self._silent):
            with pytest.raises(SystemExit) as exc:
                main([*structured, "auto-sync", "install"])
        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert "schtasks /Create" in captured.out + captured.err

    def test_the_command_line_fails_on_an_empty_reason_too(self, capsys):
        fake = {"installed": False, "dry_run": False, "platform": "windows",
                "method": "schtasks", "interval_minutes": 30,
                "command": [], "actions": [], "error": ""}
        with patch("worsaga.cli.install_autosync", return_value=fake):
            with pytest.raises(SystemExit) as exc:
                main(["auto-sync", "install"])
        assert exc.value.code == 1
        assert "auto-sync install failed" in capsys.readouterr().err


class TestInstallLinux:
    def test_no_systemd_is_structured_error(self, linux):
        with patch.object(autosync.shutil, "which", return_value=None):
            result = install_autosync(30)
        assert result["installed"] is False
        assert "cron" in result["error"]

    def test_the_cron_advice_reads_back_as_the_command(
        self, linux, python_version, monkeypatch,
    ):
        # cron gives the command to /bin/sh, which splits the 3.10
        # program at its semicolons unless it is quoted, and before that
        # turns a bare % into a new line.
        monkeypatch.setattr(sys, "executable", "/home/user/50% done/bin/python")
        with patch.object(autosync.shutil, "which", return_value=None):
            result = install_autosync(30)
        assert "/bin/sh" in result["error"]
        line = result["error"].split("): ", 1)[1]
        assert re.search(r"(?<!\\)%", line) is None
        assert shlex.split(line.replace("\\%", "%")) == sync_command()

    def test_dry_run_unit_content(self, linux):
        with patch.object(autosync.shutil, "which",
                          return_value="/usr/bin/systemctl"):
            result = install_autosync(20, dry_run=True)
        assert result["method"] == "systemd-user"
        writes = [a for a in result["actions"] if "write" in a]
        assert writes[0]["write"].endswith("worsaga-autosync.service")
        assert "ExecStart=" in writes[0]["content"]
        assert "OnUnitActiveSec=20min" in writes[1]["content"]
        runs = [a["run"] for a in result["actions"] if "run" in a]
        assert ["systemctl", "--user", "daemon-reload"] in runs

    def test_dry_run_timer_asks_for_a_random_delay(self, linux):
        with patch.object(autosync.shutil, "which",
                          return_value="/usr/bin/systemctl"):
            result = install_autosync(20, dry_run=True)
        timer = [a for a in result["actions"] if "write" in a][1]["content"]
        # In the [Timer] section, where systemd reads it, and a few
        # minutes: enough to spread a cohort, small beside the interval.
        section = timer.split("[Timer]")[1].split("[Install]")[0]
        assert "RandomizedDelaySec=300s" in section.splitlines()
        assert result["jitter_seconds"] == autosync.JITTER_SECONDS == 300
        assert autosync.JITTER_SECONDS < MIN_INTERVAL_MINUTES * 60

    def test_the_record_keeps_the_delay_that_was_registered(
        self, linux, tmp_path, monkeypatch,
    ):
        monkeypatch.setattr(
            autosync, "_linux_unit_dir", lambda: tmp_path / "systemd" / "user",
        )
        monkeypatch.setattr(
            autosync.shutil, "which", lambda name: "/usr/bin/systemctl",
        )
        with patch.object(
            autosync, "_run",
            return_value=_ok("LoadState=loaded\nActiveState=active"),
        ):
            result = install_autosync(30)
            status = autosync_status()
        assert result["installed"] is True
        written = (
            tmp_path / "systemd" / "user" / "worsaga-autosync.timer"
        ).read_text(encoding="utf-8")
        assert "RandomizedDelaySec=300s" in written
        record = json.loads(
            autosync.autosync_record_path().read_text(encoding="utf-8")
        )
        assert record["jitter_seconds"] == 300
        # What was just installed is, by definition, current.
        assert status["needs_reinstall"] is False
        assert "reinstall_reasons" not in status


_TASK_ROW = '"\\WorsagaAutoSync","21/07/2026 15:00:00","Ready"'
_OTHER_ROW = '"\\SomeOtherTask","21/07/2026 15:00:00","Ready"'


class TestStatus:
    """Absence requires machine-readable evidence, never a bare exit code."""

    def test_windows_installed(self, windows):
        listing = _OTHER_ROW + "\n" + _TASK_ROW
        with patch.object(autosync, "_run", return_value=_ok(listing)) as run:
            result = autosync_status()
        assert result["state"] == "installed"
        assert result["installed"] is True
        assert result["method"] == "schtasks"
        # Asked for by name, and the answer taken: a listing of every task
        # can take longer than this waits.
        assert [call[0][0] for call in run.call_args_list] == [[
            "schtasks", "/Query", "/FO", "CSV", "/NH",
            "/TN", "\\WorsagaAutoSync",
        ]]

    #: What Windows says for error 2 in three of its languages.
    _NO_SUCH_FILE = (
        "The system cannot find the file specified.",
        "Das System kann die angegebene Datei nicht finden.",
        "Le fichier sp\u00e9cifi\u00e9 est introuvable.",
    )

    @pytest.mark.parametrize("sentence", _NO_SUCH_FILE)
    @pytest.mark.parametrize("label", ["ERROR: ", "", "FEHLER: ", "ERREUR : ",
                                       "\u9519\u8bef\uff1a"])
    def test_windows_own_words_for_no_such_task_are_an_answer(
        self, windows, monkeypatch, sentence, label,
    ):
        monkeypatch.setattr(
            autosync, "_windows_error_text",
            lambda code: sentence if code == 2 else None,
        )
        with patch.object(
            autosync, "_run", return_value=_fail(f"{label}{sentence}\r\r\n"),
        ) as run:
            result = autosync_status()
        assert result["state"] == "absent"
        assert "error" not in result
        assert run.call_count == 1

    @pytest.mark.parametrize(
        ("listing", "state"),
        [(_ok('"\\SomeOtherTask","x","Ready"'), "absent"),
         (_ok('"\\WorsagaAutoSync","x","Ready"'), "installed"),
         (_fail("ERROR: Access is denied."), "unknown")],
        ids=["listed-without-it", "listed-with-it", "no-listing"],
    )
    def test_any_other_complaint_is_settled_by_the_full_listing(
        self, windows, monkeypatch, listing, state,
    ):
        monkeypatch.setattr(
            autosync, "_windows_error_text", lambda code: self._NO_SUCH_FILE[0],
        )

        def schtasks(argv):
            return _fail("ERROR: Access is denied.") if "/TN" in argv else listing

        with patch.object(autosync, "_run", side_effect=schtasks) as run:
            result = autosync_status()
        assert result["state"] == state
        assert run.call_count == 2
        assert ("denied" in result.get("error", "")) is (state == "unknown")

    @pytest.mark.parametrize("answer", [
        # The task, whatever else is said.
        _fail(f"ERROR: {_NO_SUCH_FILE[0]}\r\n", stdout=_TASK_ROW + "\n"),
        _fail(f"ERROR: {_NO_SUCH_FILE[0]}\r\nERROR: Access is denied.\r\n"),
        _fail(f"WARNING: a trigger is damaged.\r\nERROR: {_NO_SUCH_FILE[0]}\r\n"),
        # A row with not one space in it.
        _fail(f"ERROR: {_NO_SUCH_FILE[0]}\r\n",
              stdout='"\\WorsagaAutoSync","N/A","Disabled"\r\n'),
        _fail(f"{_NO_SUCH_FILE[0]}\r\n", stdout='"\\Other","N/A","Ready"\r\n'),
    ], ids=["with the task", "with another after it", "with another before it",
            "with the task in one word", "with another task"])
    def test_those_words_beside_others_prove_nothing(
        self, windows, monkeypatch, answer,
    ):
        """Taken for an absence, a removal would leave the task to run."""
        monkeypatch.setattr(
            autosync, "_windows_error_text", lambda code: self._NO_SUCH_FILE[0],
        )

        def schtasks(argv):
            return answer if "/TN" in argv else _ok(_TASK_ROW)

        with patch.object(autosync, "_run", side_effect=schtasks) as run:
            assert autosync_status()["state"] == "installed"
        assert run.call_count == 2

    def test_a_failure_with_nothing_to_compare_is_not_an_absence(
        self, windows, monkeypatch,
    ):
        # Off Windows there is no sentence to look for.
        monkeypatch.setattr(autosync, "_windows_error_text", lambda code: None)
        with patch.object(autosync, "_run", return_value=_fail("")):
            assert autosync_status()["state"] == "unknown"

    def test_a_scheduler_that_does_not_answer_is_asked_once(self, windows):
        def slow(argv):
            raise subprocess.TimeoutExpired(argv, 30)

        with patch.object(autosync, "_run", side_effect=slow) as run:
            result = autosync_status()
        assert result["state"] == "unknown"
        assert run.call_count == 1

    @pytest.mark.skipif(os.name != "nt", reason="Windows' own words")
    def test_windows_has_words_for_the_error(self):
        text = autosync._windows_error_text(2)
        assert text and text == " ".join(text.split())

    def test_windows_absent_from_successful_listing(self, windows):
        with patch.object(autosync, "_run", return_value=_ok(_OTHER_ROW)):
            result = autosync_status()
        assert result["state"] == "absent"
        assert result["installed"] is False
        assert "error" not in result

    def test_windows_similar_name_is_not_a_match(self, windows):
        listing = '"\\WorsagaAutoSync2","x","Ready"'
        with patch.object(autosync, "_run", return_value=_ok(listing)):
            result = autosync_status()
        assert result["state"] == "absent"

    def test_windows_query_failure_is_unknown(self, windows):
        with patch.object(autosync, "_run",
                          return_value=_fail("ERROR: Access is denied.")):
            result = autosync_status()
        assert result["state"] == "unknown"
        assert result["installed"] is False
        assert "denied" in result["error"]

    def test_includes_local_record(self, windows):
        autosync._write_record({"interval_minutes": 30, "command": ["x"]})
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            result = autosync_status()
        assert result["record"]["interval_minutes"] == 30

    def test_invalid_local_record_is_reported(self, windows):
        autosync.autosync_record_path().write_text("{not valid json")
        with patch.object(autosync, "_run", return_value=_ok(_OTHER_ROW)):
            result = autosync_status()
        assert result["record"] is None
        assert "invalid local auto-sync record" in result["record_error"]

    def test_unreadable_record_is_reported(self, windows):
        # An OSError (not just bad JSON) is also distinguishable from
        # absence — here the record path is a directory.
        autosync.autosync_record_path().mkdir()
        with patch.object(autosync, "_run", return_value=_ok(_OTHER_ROW)):
            result = autosync_status()
        assert result["record"] is None
        assert "cannot read local auto-sync record" in result["record_error"]

    def test_record_write_is_atomic(self, windows):
        # No .tmp residue and the record parses after a normal write.
        autosync._write_record({"interval_minutes": 30, "method": "schtasks"})
        parent = autosync.autosync_record_path().parent
        assert not list(parent.glob("*.tmp"))
        record, error = autosync._read_record_with_error()
        assert error is None
        assert record["interval_minutes"] == 30

    def test_status_never_writes(self, windows, record_in_tmp):
        with patch.object(autosync, "_run", return_value=_ok()):
            autosync_status()
        assert not (record_in_tmp / "autosync.json").exists()

    def test_macos_loaded_without_plist_is_installed(self, macos, tmp_path,
                                                     monkeypatch):
        # A job can survive plist deletion; the listing is authoritative.
        monkeypatch.setattr(
            autosync, "_macos_plist_path",
            lambda: tmp_path / "com.worsaga.autosync.plist",
        )
        listing = "123\t0\tcom.worsaga.autosync"
        with patch.object(autosync, "_run", return_value=_ok(listing)):
            result = autosync_status()
        assert result["state"] == "installed"
        assert result["plist_exists"] is False

    def test_macos_absent_from_successful_listing(self, macos, tmp_path,
                                                  monkeypatch):
        monkeypatch.setattr(
            autosync, "_macos_plist_path",
            lambda: tmp_path / "com.worsaga.autosync.plist",
        )
        listing = "456\t0\tcom.apple.something"
        with patch.object(autosync, "_run", return_value=_ok(listing)):
            result = autosync_status()
        assert result["state"] == "absent"

    def test_macos_listing_failure_is_unknown(self, macos, tmp_path,
                                              monkeypatch):
        monkeypatch.setattr(
            autosync, "_macos_plist_path",
            lambda: tmp_path / "com.worsaga.autosync.plist",
        )
        with patch.object(autosync, "_run",
                          return_value=_fail("Operation not permitted")):
            result = autosync_status()
        assert result["state"] == "unknown"
        assert "not permitted" in result["error"]

    def _linux_show(self, load_state, active_state="inactive"):
        return _ok(f"LoadState={load_state}\nActiveState={active_state}")

    def test_linux_loaded_but_inactive_is_installed(self, linux, monkeypatch):
        # is-active would misclassify an enabled-but-inactive timer.
        monkeypatch.setattr(autosync.shutil, "which",
                            lambda name: "/usr/bin/systemctl")
        with patch.object(autosync, "_run",
                          return_value=self._linux_show("loaded", "inactive")):
            result = autosync_status()
        assert result["state"] == "installed"
        assert result["timer_active"] is False

    def test_linux_active_timer(self, linux, monkeypatch):
        monkeypatch.setattr(autosync.shutil, "which",
                            lambda name: "/usr/bin/systemctl")
        with patch.object(autosync, "_run",
                          return_value=self._linux_show("loaded", "active")):
            result = autosync_status()
        assert result["state"] == "installed"
        assert result["timer_active"] is True

    def test_linux_not_found_is_absent(self, linux, monkeypatch):
        monkeypatch.setattr(autosync.shutil, "which",
                            lambda name: "/usr/bin/systemctl")
        with patch.object(autosync, "_run",
                          return_value=self._linux_show("not-found")):
            result = autosync_status()
        assert result["state"] == "absent"

    def test_linux_show_failure_is_unknown(self, linux, monkeypatch):
        monkeypatch.setattr(autosync.shutil, "which",
                            lambda name: "/usr/bin/systemctl")
        with patch.object(autosync, "_run",
                          return_value=_fail("Failed to connect to bus")):
            result = autosync_status()
        assert result["state"] == "unknown"
        assert "bus" in result["error"]

    def test_linux_missing_systemctl_is_unknown(self, linux, monkeypatch):
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        result = autosync_status()
        assert result["state"] == "unknown"
        assert result["method"] == "none"
        assert "systemctl not found" in result["error"]


class TestNeedsReinstall:
    """Registered is not the same as current.

    The scheduler runs what it was given until it is told otherwise, so
    an entry from an older Worsaga is not healthy just because it is
    listed. Status compares the record of what was registered with what
    an install from this process would register now.
    """

    def _status(self, record, listing=None):
        autosync._write_record(record)
        with patch.object(
            autosync, "_run",
            return_value=_ok(_TASK_ROW if listing is None else listing),
        ):
            return autosync_status()

    def test_an_entry_from_the_old_path_lookup_needs_reinstall(self, windows):
        old = ["C:\\bin\\worsaga.exe", "sync", "--quiet", "--unattended"]
        status = self._status({
            "interval_minutes": 30, "method": "schtasks", "command": old,
        })
        assert status["installed"] is True
        assert status["needs_reinstall"] is True
        assert status["expected_command"] == sync_command()
        (reason,) = status["reinstall_reasons"]
        assert "not the one this installation would register" in reason

    def test_an_entry_from_before_the_unattended_flag_needs_reinstall(
        self, windows,
    ):
        status = self._status({
            "interval_minutes": 30, "method": "schtasks",
            "command": [sys.executable, "-m", "worsaga.cli", "sync", "--quiet"],
        })
        assert status["needs_reinstall"] is True

    def test_a_current_entry_does_not(self, windows):
        status = self._status({
            "interval_minutes": 45, "method": "schtasks",
            "command": sync_command(), "jitter_seconds": 0,
        })
        assert status["needs_reinstall"] is False
        assert "reinstall_reasons" not in status
        assert "expected_command" not in status

    def test_the_interval_is_the_users_choice_not_a_difference(self, windows):
        for minutes in (15, 30, 720):
            status = self._status({
                "interval_minutes": minutes, "method": "schtasks",
                "command": sync_command(),
            })
            assert status["needs_reinstall"] is False

    def test_a_record_with_no_command_cannot_be_called_current(self, windows):
        status = self._status({"interval_minutes": 30, "method": "schtasks"})
        assert status["needs_reinstall"] is True

    def test_nothing_is_said_about_a_job_that_is_not_installed(self, windows):
        status = self._status(
            {"interval_minutes": 30, "command": ["old"]}, listing=_OTHER_ROW,
        )
        assert status["state"] == "absent"
        assert "needs_reinstall" not in status

    def test_nothing_is_said_when_the_scheduler_cannot_be_asked(self, windows):
        autosync._write_record({"interval_minutes": 30, "command": ["old"]})
        with patch.object(autosync, "_run", return_value=_fail("denied")):
            status = autosync_status()
        assert status["state"] == "unknown"
        assert "needs_reinstall" not in status

    def test_nothing_is_said_without_a_readable_record(self, windows):
        autosync.autosync_record_path().write_text("{not valid json")
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            status = autosync_status()
        assert status["installed"] is True
        assert "needs_reinstall" not in status
        assert "record_error" in status

    def _linux_status(self, record, monkeypatch):
        monkeypatch.setattr(
            autosync.shutil, "which", lambda name: "/usr/bin/systemctl",
        )
        autosync._write_record(record)
        with patch.object(
            autosync, "_run",
            return_value=_ok("LoadState=loaded\nActiveState=active"),
        ):
            return autosync_status()

    def test_a_timer_registered_without_the_delay_needs_reinstall(
        self, linux, monkeypatch,
    ):
        status = self._linux_status({
            "interval_minutes": 30, "method": "systemd-user",
            "command": sync_command(),
        }, monkeypatch)
        # Same rule as the command: the entry differs from what an
        # install would write now, so it is reported the same way.
        assert status["needs_reinstall"] is True
        (reason,) = status["reinstall_reasons"]
        assert "random start delay of up to 300 s" in reason

    def test_a_timer_registered_with_the_delay_does_not(
        self, linux, monkeypatch,
    ):
        status = self._linux_status({
            "interval_minutes": 30, "method": "systemd-user",
            "command": sync_command(), "jitter_seconds": 300,
        }, monkeypatch)
        assert status["needs_reinstall"] is False

    @pytest.mark.parametrize("value", ["lots", None, [], -5])
    def test_a_corrupt_delay_reads_as_none(self, linux, monkeypatch, value):
        status = self._linux_status({
            "interval_minutes": 30, "method": "systemd-user",
            "command": sync_command(), "jitter_seconds": value,
        }, monkeypatch)
        assert status["needs_reinstall"] is True

    def test_both_differences_are_both_reported(self, linux, monkeypatch):
        status = self._linux_status({
            "interval_minutes": 30, "method": "systemd-user",
            "command": ["/usr/local/bin/worsaga", "sync", "--quiet"],
        }, monkeypatch)
        assert len(status["reinstall_reasons"]) == 2

    @pytest.mark.parametrize("recorded", [
        "c:\\My Tools\\Python.exe",
        "C:/My Tools/python.exe",
        "C:\\My Tools\\.\\python.exe",
    ])
    def test_another_spelling_of_one_windows_path_is_the_same_command(
        self, windows, monkeypatch, recorded,
    ):
        # One file, as different shells report it. Called out of date, an
        # entry installed a minute ago asked to be reinstalled for ever.
        monkeypatch.setattr(sys, "executable", "C:\\My Tools\\python.exe")
        current = sync_command()
        status = self._status({
            "interval_minutes": 30, "method": "schtasks",
            "command": [recorded, *current[1:]],
        })
        assert status["needs_reinstall"] is False
        assert "expected_command" not in status

    def test_only_the_executable_is_compared_loosely(self, windows, monkeypatch):
        monkeypatch.setattr(sys, "executable", "C:\\My Tools\\python.exe")
        current = sync_command()
        for changed in (
            [current[0], "-p", *current[2:]],          # a flag in another case
            [*current[:-1], "--Unattended"],
            current[:-1],                              # one argument short
            "C:\\My Tools\\python.exe -P -m worsaga.cli",  # not a list
            [current[0], 7, *current[2:]],             # not all strings
        ):
            status = self._status({
                "interval_minutes": 30, "method": "schtasks", "command": changed,
            })
            assert status["needs_reinstall"] is True, changed

    def test_elsewhere_a_path_in_another_case_is_another_file(
        self, linux, monkeypatch,
    ):
        monkeypatch.setattr(sys, "executable", "/home/user/Venv/bin/python")
        current = sync_command()
        status = self._linux_status({
            "interval_minutes": 30, "method": "systemd-user",
            "jitter_seconds": 300,
            "command": ["/home/user/venv/bin/python", *current[1:]],
        }, monkeypatch)
        assert status["needs_reinstall"] is True

    def test_two_environments_on_one_base_python_are_not_the_same(
        self, linux, monkeypatch, tmp_path,
    ):
        # Normalised, never resolved: both interpreters may be links to
        # one base Python, and they are still two installations.
        base = tmp_path / "base-python"
        base.write_text("", encoding="utf-8")
        mine, other = tmp_path / "a" / "python", tmp_path / "b" / "python"
        for link in (mine, other):
            link.parent.mkdir()
            try:
                os.symlink(base, link)
            except (OSError, NotImplementedError):
                pytest.skip("this platform does not let the test create a link")
        monkeypatch.setattr(sys, "executable", str(mine))
        current = sync_command()
        status = self._linux_status({
            "interval_minutes": 30, "method": "systemd-user",
            "jitter_seconds": 300, "command": [str(other), *current[1:]],
        }, monkeypatch)
        assert status["needs_reinstall"] is True

    @pytest.mark.parametrize("minutes, expected", [
        (720, ["worsaga", "auto-sync", "install", "--interval", "720m"]),
        (30, ["worsaga", "auto-sync", "install", "--interval", "30m"]),
        # Nothing usable recorded: the interval is left for them to choose.
        ("often", ["worsaga", "auto-sync", "install"]),
        (None, ["worsaga", "auto-sync", "install"]),
        (1, ["worsaga", "auto-sync", "install"]),
        (10 ** 9, ["worsaga", "auto-sync", "install"]),
        (float("inf"), ["worsaga", "auto-sync", "install"]),
    ])
    def test_the_advice_keeps_the_interval_the_entry_has(
        self, windows, minutes, expected,
    ):
        status = self._status({
            "interval_minutes": minutes, "method": "schtasks",
            "command": ["C:\\bin\\worsaga.exe", "sync", "--quiet"],
        })
        assert status["needs_reinstall"] is True
        assert status["reinstall_command"] == expected

    def test_following_the_advice_registers_the_same_interval(
        self, windows, capsys,
    ):
        status = self._status({
            "interval_minutes": 720, "method": "schtasks",
            "command": ["C:\\bin\\worsaga.exe", "sync", "--quiet"],
        })
        capsys.readouterr()
        main(["--json", *status["reinstall_command"][1:], "--dry-run"])
        assert json.loads(capsys.readouterr().out)["interval_minutes"] == 720

    @pytest.mark.parametrize("value", [float("inf"), "lots", -5, [], None])
    def test_a_corrupt_delay_is_read_once_and_shown_as_it_was_read(
        self, linux, monkeypatch, capsys, value,
    ):
        monkeypatch.setattr(
            autosync.shutil, "which", lambda name: "/usr/bin/systemctl",
        )
        autosync._write_record({
            "interval_minutes": 30, "method": "systemd-user",
            "command": sync_command(), "jitter_seconds": value,
        })
        with patch.object(
            autosync, "_run",
            return_value=_ok("LoadState=loaded\nActiveState=active"),
        ):
            status = autosync_status()
            main(["auto-sync", "status"])
            # The removal preview reads the same record.
            assert autosync.remove_autosync(dry_run=True)["dry_run"] is True
        assert status["jitter_seconds"] == 0
        assert status["needs_reinstall"] is True
        captured = capsys.readouterr()
        # Not a delay printed above a warning that there is none.
        assert "jitter:" not in captured.out
        assert "without the random start delay" in captured.err

    @pytest.mark.parametrize("raw", ["1e999", "-1e999", "NaN", '"lots"', "-5"])
    @pytest.mark.parametrize("registered", [True, False])
    def test_status_json_carries_the_record_as_it_was_read(
        self, windows, capsys, raw, registered,
    ):
        # Hand-written: json cannot write 1e999, and reads it back as
        # infinity, which it then writes out as "Infinity" - not JSON.
        autosync.autosync_record_path().write_text(
            '{"interval_minutes": ' + raw + ', "method": "schtasks", '
            '"jitter_seconds": ' + raw + ', "installed_at": ' + raw + ', '
            '"command": ["worsaga", "sync", "--quiet"]}',
            encoding="utf-8",
        )

        def not_json(constant):
            raise ValueError(f"{constant} is not JSON")

        listing = _ok(_TASK_ROW if registered else "")
        with patch.object(autosync, "_run", return_value=listing):
            main(["--json", "auto-sync", "status"])
            payload = json.loads(
                capsys.readouterr().out, parse_constant=not_json,
            )
            main(["auto-sync", "status"])
        record = payload["record"]
        # The delay as status reads and compares it, whatever was there.
        assert record["jitter_seconds"] == 0
        if registered:
            assert payload["jitter_seconds"] == 0
        # Anything else JSON cannot carry is left out rather than sent.
        assert record["interval_minutes"] in (None, -5, "lots")
        assert "  interval: ? min" in capsys.readouterr().out

    def test_reinstalling_clears_it(self, windows):
        self._status({
            "interval_minutes": 30, "method": "schtasks",
            "command": ["C:\\bin\\worsaga.exe", "sync", "--quiet"],
        })
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            assert autosync_status()["needs_reinstall"] is True
            install_autosync(30)
            assert autosync_status()["needs_reinstall"] is False


class TestRemove:
    def test_dry_run_executes_nothing(self, windows):
        with patch.object(autosync, "_run", return_value=_ok()) as run:
            with patch.object(autosync, "autosync_status",
                              return_value={"installed": True,
                                            "state": "installed"}):
                result = remove_autosync(dry_run=True)
        assert result["removed"] is False
        assert result["actions"][0]["run"][:2] == ["schtasks", "/Delete"]
        run.assert_not_called()

    def test_remove_deletes_record(self, windows):
        autosync._write_record({"interval_minutes": 30})

        def by_command(args):
            if args[:2] == ["schtasks", "/Query"]:
                return _ok(_TASK_ROW)
            return _ok()

        with patch.object(autosync, "_run", side_effect=by_command):
            result = remove_autosync()
        assert result["removed"] is True
        assert result["was_installed"] is True
        assert not autosync.autosync_record_path().exists()

    def test_remove_when_absent_skips_delete(self, windows):
        # Authoritative absence: the listing succeeded without the task.
        with patch.object(autosync, "_run",
                          return_value=_ok(_OTHER_ROW)) as run:
            result = remove_autosync()
        assert result["removed"] is True
        assert result["was_installed"] is False
        assert all(
            call.args[0][:2] != ["schtasks", "/Delete"]
            for call in run.call_args_list
        )

    def test_remove_on_query_failure_aborts(self, windows):
        # Access-denied style nonzero exits are unknown, not absence.
        autosync._write_record({"interval_minutes": 30})
        with patch.object(autosync, "_run",
                          return_value=_fail("ERROR: Access is denied.")):
            result = remove_autosync()
        assert result["removed"] is False
        assert "cannot determine scheduler state" in result["error"]
        assert autosync.autosync_record_path().exists()


class TestRemoveStrictness:
    """A failed unload/disable must never be reported as a removal."""

    @pytest.fixture
    def plist(self, macos, tmp_path, monkeypatch):
        path = tmp_path / "com.worsaga.autosync.plist"
        path.write_text("<plist/>", encoding="utf-8")
        monkeypatch.setattr(autosync, "_macos_plist_path", lambda: path)
        return path

    @pytest.fixture
    def units(self, linux, tmp_path, monkeypatch):
        unit_dir = tmp_path / "systemd" / "user"
        unit_dir.mkdir(parents=True)
        (unit_dir / "worsaga-autosync.service").write_text("s")
        (unit_dir / "worsaga-autosync.timer").write_text("t")
        monkeypatch.setattr(autosync, "_linux_unit_dir", lambda: unit_dir)
        monkeypatch.setattr(autosync.shutil, "which",
                            lambda name: "/usr/bin/systemctl")
        return unit_dir

    def test_macos_failed_unload_keeps_everything(self, plist):
        autosync._write_record({"interval_minutes": 30})
        with patch.object(autosync, "autosync_status",
                          return_value={"installed": True,
                                        "state": "installed"}), \
             patch.object(autosync, "_run", return_value=_fail("busy")):
            result = remove_autosync()
        assert result["removed"] is False
        assert result["error"] == "busy"
        assert plist.exists()
        assert autosync.autosync_record_path().exists()

    def test_macos_unloaded_agent_skips_unload(self, plist):
        with patch.object(autosync, "autosync_status",
                          return_value={"installed": False,
                                        "state": "absent"}), \
             patch.object(autosync, "_run") as run:
            result = remove_autosync()
        assert result["removed"] is True
        assert not plist.exists()
        run.assert_not_called()

    def test_macos_loaded_without_plist_removes_by_label(
        self, macos, tmp_path, monkeypatch,
    ):
        # The plist is gone but the job is still loaded: stop by label.
        missing = tmp_path / "com.worsaga.autosync.plist"
        monkeypatch.setattr(autosync, "_macos_plist_path", lambda: missing)
        with patch.object(autosync, "autosync_status",
                          return_value={"installed": True,
                                        "state": "installed"}), \
             patch.object(autosync, "_run", return_value=_ok()) as run:
            result = remove_autosync()
        assert result["removed"] is True
        # Then the listing that confirms it is gone.
        assert run.call_args_list[0].args[0] == [
            "launchctl", "remove", "com.worsaga.autosync",
        ]

    def test_linux_failed_disable_keeps_everything(self, units):
        autosync._write_record({"interval_minutes": 30})
        with patch.object(autosync, "autosync_status",
                          return_value={"installed": True,
                                        "state": "installed"}), \
             patch.object(autosync, "_run", return_value=_fail("in use")):
            result = remove_autosync()
        assert result["removed"] is False
        assert result["error"] == "in use"
        assert (units / "worsaga-autosync.timer").exists()
        assert autosync.autosync_record_path().exists()

    def test_linux_daemon_reload_failure_warns(self, units):
        def flaky(args):
            if args[:3] == ["systemctl", "--user", "daemon-reload"]:
                return _fail("bus down")
            return _ok()

        with patch.object(autosync, "autosync_status",
                          return_value={"installed": True,
                                        "state": "installed"}), \
             patch.object(autosync, "_run", side_effect=flaky):
            result = remove_autosync()
        assert result["removed"] is True
        assert "daemon-reload" in result["warning"]
        assert not (units / "worsaga-autosync.timer").exists()

    def test_unknown_scheduler_state_aborts_macos_removal(self, plist):
        autosync._write_record({"interval_minutes": 30})
        unknown = {"installed": False, "state": "unknown",
                   "method": "launchd",
                   "error": "scheduler unavailable", "record": None}
        with patch.object(autosync, "autosync_status",
                          return_value=unknown), \
             patch.object(autosync, "_run") as run:
            result = remove_autosync()
        assert result["removed"] is False
        assert "cannot determine scheduler state" in result["error"]
        assert plist.exists()
        assert autosync.autosync_record_path().exists()
        run.assert_not_called()

    def test_unknown_scheduler_state_aborts_windows_removal(self, windows):
        autosync._write_record({"interval_minutes": 30})
        unknown = {"installed": False, "state": "unknown",
                   "method": "schtasks",
                   "error": "timed out", "record": None}
        with patch.object(autosync, "autosync_status",
                          return_value=unknown), \
             patch.object(autosync, "_run") as run:
            result = remove_autosync()
        assert result["removed"] is False
        assert "timed out" in result["error"]
        assert autosync.autosync_record_path().exists()
        run.assert_not_called()

    def test_unknown_state_dry_run_still_previews(self, windows):
        unknown = {"installed": False, "state": "unknown",
                   "method": "schtasks",
                   "error": "timed out", "record": None}
        with patch.object(autosync, "autosync_status",
                          return_value=unknown):
            result = remove_autosync(dry_run=True)
        assert result["removed"] is False
        assert "error" not in result
        assert result["actions"]

    def test_linux_no_systemctl_dry_run_keeps_record(self, linux, tmp_path,
                                                     monkeypatch):
        monkeypatch.setattr(autosync, "_linux_unit_dir",
                            lambda: tmp_path / "systemd" / "user")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        autosync._write_record({"interval_minutes": 30})
        result = remove_autosync(dry_run=True)
        assert result["removed"] is False
        assert autosync.autosync_record_path().exists()
        assert any("delete" in action for action in result["actions"])

    def test_linux_no_systemctl_removes_foreign_record(
        self, linux, tmp_path, monkeypatch,
    ):
        # A record from another platform's scheduler plus no unit files
        # is the provably clean case: record-only removal proceeds.
        monkeypatch.setattr(autosync, "_linux_unit_dir",
                            lambda: tmp_path / "systemd" / "user")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        autosync._write_record({"interval_minutes": 30, "method": "launchd"})
        result = remove_autosync()
        assert result["removed"] is True
        assert not autosync.autosync_record_path().exists()

    def test_linux_no_systemctl_removes_with_no_record_and_no_units(
        self, linux, tmp_path, monkeypatch,
    ):
        monkeypatch.setattr(autosync, "_linux_unit_dir",
                            lambda: tmp_path / "systemd" / "user")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        result = remove_autosync()
        assert result["removed"] is True

    def test_linux_no_systemctl_with_systemd_record_aborts(
        self, linux, tmp_path, monkeypatch,
    ):
        # Missing unit files do not prove the timer is gone (systemd can
        # keep a loaded timer until reload), so a systemd install record
        # forces fail-closed even with no unit files on disk.
        monkeypatch.setattr(autosync, "_linux_unit_dir",
                            lambda: tmp_path / "systemd" / "user")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        autosync._write_record(
            {"interval_minutes": 30, "method": "systemd-user"},
        )
        result = remove_autosync()
        assert result["removed"] is False
        assert "local record shows a systemd auto-sync" in result["error"]
        assert "--force-local" in result["error"]
        assert autosync.autosync_record_path().exists()

    def test_linux_no_systemctl_record_without_method_aborts(
        self, linux, tmp_path, monkeypatch,
    ):
        # Unreadable provenance is not proof of anything: fail closed.
        monkeypatch.setattr(autosync, "_linux_unit_dir",
                            lambda: tmp_path / "systemd" / "user")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        autosync._write_record({"interval_minutes": 30})
        result = remove_autosync()
        assert result["removed"] is False
        assert "unknown scheduler provenance" in result["error"]
        assert autosync.autosync_record_path().exists()

    def test_linux_no_systemctl_invalidated_record_aborts(
        self, linux, tmp_path, monkeypatch,
    ):
        monkeypatch.setattr(
            autosync, "_linux_unit_dir", lambda: tmp_path / "systemd" / "user",
        )
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        stale_path = autosync._stale_record_path()
        stale_path.write_text('{"method": "systemd-user"}', encoding="utf-8")

        result = remove_autosync()

        assert result["removed"] is False
        assert "metadata was invalidated" in result["error"]
        assert "--force-local" in result["error"]
        assert stale_path.exists()

    @pytest.mark.parametrize("contents", ["{not valid json", "[]"])
    def test_linux_no_systemctl_unreadable_record_aborts(
        self, linux, tmp_path, monkeypatch, contents,
    ):
        monkeypatch.setattr(
            autosync, "_linux_unit_dir", lambda: tmp_path / "systemd" / "user",
        )
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        record = autosync.autosync_record_path()
        record.write_text(contents)

        result = remove_autosync()

        assert result["removed"] is False
        assert "local auto-sync record is unreadable" in result["error"]
        assert "--force-local" in result["error"]
        assert record.read_text() == contents

    def test_linux_no_systemctl_with_unit_files_aborts(
        self, linux, tmp_path, monkeypatch,
    ):
        # Unit files exist but systemctl is gone: the timer may still be
        # registered, so fail closed.
        unit_dir = tmp_path / "systemd" / "user"
        unit_dir.mkdir(parents=True)
        (unit_dir / "worsaga-autosync.timer").write_text("t")
        monkeypatch.setattr(autosync, "_linux_unit_dir", lambda: unit_dir)
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        autosync._write_record({"interval_minutes": 30})
        result = remove_autosync()
        assert result["removed"] is False
        assert "unit files" in result["error"]
        assert autosync.autosync_record_path().exists()
        assert (unit_dir / "worsaga-autosync.timer").exists()


class TestForceLocal:
    """--force-local deletes Worsaga's files and never touches the scheduler."""

    def test_linux_deletes_local_files_without_any_query(
        self, linux, tmp_path, monkeypatch,
    ):
        unit_dir = tmp_path / "systemd" / "user"
        unit_dir.mkdir(parents=True)
        (unit_dir / "worsaga-autosync.service").write_text("s")
        (unit_dir / "worsaga-autosync.timer").write_text("t")
        monkeypatch.setattr(autosync, "_linux_unit_dir", lambda: unit_dir)
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        autosync._write_record(
            {"interval_minutes": 30, "method": "systemd-user"},
        )
        with patch.object(autosync, "autosync_status",
                          side_effect=AssertionError("must not query")), \
             patch.object(autosync, "_run",
                          side_effect=AssertionError("must not run")):
            result = remove_autosync(force_local=True)
        assert result["removed"] is True
        assert result["scheduler_untouched"] is True
        assert result["method"] == "local-only"
        assert "does not verify or change scheduler state" in result["warning"]
        assert "systemctl --user disable" in result["warning"]
        assert not (unit_dir / "worsaga-autosync.timer").exists()
        assert not (unit_dir / "worsaga-autosync.service").exists()
        assert not autosync.autosync_record_path().exists()

    def test_macos_deletes_plist_and_record(self, macos, tmp_path,
                                            monkeypatch):
        plist = tmp_path / "com.worsaga.autosync.plist"
        plist.write_text("<plist/>")
        monkeypatch.setattr(autosync, "_macos_plist_path", lambda: plist)
        autosync._write_record({"interval_minutes": 30, "method": "launchd"})
        with patch.object(autosync, "_run",
                          side_effect=AssertionError("must not run")):
            result = remove_autosync(force_local=True)
        assert result["removed"] is True
        assert not plist.exists()
        assert not autosync.autosync_record_path().exists()
        assert "launchctl remove" in result["warning"]

    def test_windows_deletes_record_only(self, windows):
        autosync._write_record({"interval_minutes": 30, "method": "schtasks"})
        autosync._stale_record_path().write_text("old", encoding="utf-8")
        with patch.object(autosync, "_run",
                          side_effect=AssertionError("must not run")):
            result = remove_autosync(force_local=True)
        assert result["removed"] is True
        assert not autosync.autosync_record_path().exists()
        assert not autosync._stale_record_path().exists()
        assert "schtasks /Delete" in result["warning"]

    def test_dry_run_deletes_nothing(self, windows):
        autosync._write_record({"interval_minutes": 30, "method": "schtasks"})
        result = remove_autosync(dry_run=True, force_local=True)
        assert result["removed"] is False
        assert autosync.autosync_record_path().exists()
        assert result["actions"]

    def test_undeletable_target_reports_instead_of_raising(self, windows):
        # A record path that cannot be unlinked (here: a directory) must
        # produce a structured error, not an unhandled OSError.
        autosync.autosync_record_path().mkdir()
        result = remove_autosync(force_local=True)
        assert result["removed"] is False
        assert "could not be deleted" in result["error"]
        assert autosync.autosync_record_path().exists()


class TestLastSyncReporting:
    def test_status_includes_cache_last_sync(self, windows, tmp_path,
                                             monkeypatch):
        from worsaga.demo import DemoMoodleClient
        from worsaga.sync import run_sync

        cache = tmp_path / "cache.db"
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(cache))
        monkeypatch.setenv("WORSAGA_DEMO", "1")
        # No path given: the sync and the status line each work out where
        # demo's cache is, and have to agree.
        run_sync(DemoMoodleClient())

        with patch.object(autosync, "_run", return_value=_ok()):
            result = autosync_status()
        assert result["last_sync_at"] > 0

    def test_status_says_how_old_the_files_are_when_a_run_left_them(
        self, windows, monkeypatch, capsys,
    ):
        """A scheduled run does not collect them every time, so the time of
        the last sync is not theirs."""
        from worsaga.demo import DemoMoodleClient
        from worsaga.sync import run_sync

        monkeypatch.setenv("WORSAGA_DEMO", "1")
        now = 1_790_000_000
        for later in (0, 180, 3600):
            run_sync(DemoMoodleClient(), unattended=True, now=now + later)
            status = autosync_status()
            assert status["last_sync_at"] == now + later
            assert status["files_synced_at"] == now
            main(["auto-sync", "status"])
            out = capsys.readouterr().out
            assert out.count("files last collected: ") == 1
            # Three minutes on as well, when it was said nowhere.
            assert (
                out.split("scheduled): ")[1].split("\n")[0]
                == out.split("collected: ")[1].split("\n")[0]
            ) is (later == 0)

    @pytest.mark.parametrize(("sync", "files"), [
        (1_790_000_000, 10**18), (None, 1_790_000_000), (1_790_000_000, None),
    ])
    def test_status_says_what_it_knows_of_a_damaged_cache(
        self, windows, monkeypatch, capsys, sync, files,
    ):
        """One time does not depend on the other, and a number that is no
        date is shown as the number it is."""
        monkeypatch.setenv("WORSAGA_DEMO", "1")
        monkeypatch.setattr(
            "worsaga.cache.read_last_sync_at", lambda *_, **__: sync,
        )
        monkeypatch.setattr(
            "worsaga.cache.read_category_synced_at", lambda *_, **__: files,
        )
        status = autosync_status()
        assert (status.get("last_sync_at"), status.get("files_synced_at")) == (
            sync, files,
        )
        main(["auto-sync", "status"])
        out = capsys.readouterr().out
        assert ("last sync (manual" in out) is (sync is not None)
        assert ("files last collected: " in out) is (files is not None)
        assert ("1000000000000000000" in out) is (files == 10**18)

    def test_status_without_site_omits_last_sync(self, windows, monkeypatch):
        monkeypatch.delenv("WORSAGA_DEMO", raising=False)
        with patch.object(autosync, "_run", return_value=_ok()), \
             patch("worsaga.config.MoodleConfig.load",
                   side_effect=RuntimeError("no config")):
            result = autosync_status()
        assert "last_sync_at" not in result

    def test_status_never_creates_the_cache(self, windows, tmp_path,
                                            monkeypatch):
        cache = tmp_path / "brand-new" / "cache.db"
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(cache))
        monkeypatch.setenv("WORSAGA_DEMO", "1")
        with patch.object(autosync, "_run", return_value=_ok()):
            result = autosync_status()
        assert "last_sync_at" not in result
        assert not cache.exists()
        assert not cache.parent.exists()


def _lines_after(out, prefix):
    """Return what follows *prefix* on each line of *out* that starts so."""
    return [
        line[len(prefix):] for line in out.splitlines()
        if line.startswith(prefix)
    ]


def _crt_split(text):
    """Split a Windows command line's arguments as the C runtime does.

    The rules every program built on the Microsoft C runtime (schtasks,
    python) applies to its command line: blanks separate arguments
    outside double quotes; 2n backslashes before a quote are n
    backslashes and the quote opens or closes; 2n+1 are n and a literal
    quote; other backslashes are themselves.
    """
    args, i, n = [], 0, len(text)
    while i < n:
        while i < n and text[i] in " \t":
            i += 1
        if i >= n:
            break
        arg, quoted = [], False
        while i < n and (quoted or text[i] not in " \t"):
            if text[i] == "\\":
                j = i
                while j < n and text[j] == "\\":
                    j += 1
                if j < n and text[j] == '"':
                    arg.append("\\" * ((j - i) // 2))
                    if (j - i) % 2:
                        arg.append('"')
                        j += 1
                    i = j
                else:
                    arg.append(text[i:j])
                    i = j
            elif text[i] == '"':
                quoted = not quoted
                i += 1
            else:
                arg.append(text[i])
                i += 1
        args.append("".join(arg))
    return args


_PS_QUOTES = "'\u2018\u2019\u201a\u201b"


def _ps_literal(text, i):
    """Read the single-quoted PowerShell string at *text[i]*: (value, end)."""
    assert text[i] in _PS_QUOTES, text[i:]
    value, i = [], i + 1
    while True:
        ch = text[i]
        if ch in _PS_QUOTES:
            if i + 1 < len(text) and text[i + 1] == ch:
                value.append(ch)
                i += 2
                continue
            return "".join(value), i + 1
        value.append(ch)
        i += 1


def _powershell_argv(line):
    """Read a preview line back into argv, as PowerShell would run it.

    Only the forms Worsaga writes are accepted: plain words, with the
    program either a plain word too or single-quoted after the call
    operator; or Start-Process with the program and the whole argument
    string single-quoted, which the program then splits by the C
    runtime's rules. A plain word is held to what both 5.1 and 7 pass on
    untouched.
    """
    def plain(word):
        assert re.fullmatch(r"[A-Za-z0-9_/=+.-]+", word), word
        assert not (word.startswith("-") and "." in word), word
        return word

    prefix = "Start-Process -NoNewWindow -Wait -FilePath "
    if line.startswith("& "):
        program, end = _ps_literal(line, 2)
        return [program, *(plain(word) for word in line[end:].split())]
    if not line.startswith(prefix):
        return [plain(word) for word in line.split()]
    program, end = _ps_literal(line, len(prefix))
    assert line[end:].startswith(" -ArgumentList "), line
    arguments, end = _ps_literal(line, end + len(" -ArgumentList "))
    assert end == len(line), line
    return [program, *_crt_split(arguments)]


#: Odd arguments a Windows preview has to carry, beside the real ones.
_AWKWARD = [
    "it's", "a\u2019b", "$HOME", "`x", "a;b", "@x", "#y", "(z)", "a&b", "",
    "tr\\ail\\", 'q"uote', "-a.b", "%PATH%",
]


class TestWindowsPreviewsReadBackInPowerShell:
    """Each Windows preview, read back into the arguments it stands for."""

    def _cases(self):
        program = autosync._SAFE_PATH_PROGRAM
        cases = [_AWKWARD]
        for interpreter in ("C:\\Python313\\python.exe",
                            "C:\\My Tools\\python.exe",
                            "C:\\100%PATH%\\python.exe"):
            for launcher in (["-P", "-m", "worsaga.cli"], ["-c", program]):
                scheduled = [interpreter, *launcher, "sync", "--quiet",
                             "--unattended"]
                cases.append(scheduled[1:])
                cases.append([
                    "/Create", "/F", "/SC", "MINUTE", "/MO", "30",
                    "/TN", WINDOWS_TASK_NAME,
                    "/TR", autosync._windows_task_command(scheduled),
                ])
        return cases

    def test_each_reads_back_by_the_rules_it_is_written_to(self, windows):
        for rest in self._cases():
            argv = ["C:\\My Tools\\prog.exe", *rest]
            assert _powershell_argv(autosync.render_command(argv)) == argv

    @pytest.mark.skipif(
        sys.platform != "win32", reason="runs Windows PowerShell"
    )
    @pytest.mark.parametrize("shell", ["powershell", "pwsh"])
    def test_each_reaches_the_program_as_those_arguments(
        self, tmp_path, shell,
    ):
        # Not the parser above: PowerShell itself runs every line, and a
        # small program writes down the arguments it was given.
        executable = shutil.which(shell)
        if executable is None:
            pytest.skip(f"{shell} is not installed")
        (tmp_path / "argv_dump.py").write_text(
            "import json, sys\n"
            "with open(sys.argv[1], 'w', encoding='utf-8') as out:\n"
            "    json.dump(sys.argv[2:], out)\n",
            encoding="utf-8",
        )
        cases = self._cases()
        script = tmp_path / "previews.ps1"
        script.write_text("".join(
            autosync.render_command(
                [sys.executable, "argv_dump.py", f"case{index}.json", *rest]
            ) + "\n"
            for index, rest in enumerate(cases)
        ), encoding="utf-8-sig")
        proc = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive",
             "-ExecutionPolicy", "Bypass", "-File", str(script)],
            capture_output=True, text=True, timeout=120, cwd=tmp_path,
        )
        assert proc.returncode == 0, proc.stderr
        for index, rest in enumerate(cases):
            got = json.loads(
                (tmp_path / f"case{index}.json").read_text(encoding="utf-8")
            )
            assert got == rest, (index, autosync.render_command(rest))


class TestCliSurface:
    def test_status_json(self, capsys):
        fake = {"platform": "windows", "method": "schtasks",
                "installed": False, "record": None}
        with patch("worsaga.cli.autosync_status", return_value=fake):
            main(["--json", "auto-sync", "status"])
        payload = json.loads(capsys.readouterr().out)
        assert payload == fake

    def test_status_human(self, capsys):
        fake = {"platform": "windows", "method": "schtasks",
                "installed": True,
                "record": {"interval_minutes": 30,
                           "command": ["worsaga", "sync", "--quiet"]}}
        with patch("worsaga.cli.autosync_status", return_value=fake):
            main(["auto-sync", "status"])
        out = capsys.readouterr().out
        assert "installed (schtasks)" in out
        assert "30 min" in out

    def test_status_does_not_call_an_outdated_entry_healthy(
        self, windows, capsys,
    ):
        old = ["C:\\bin\\worsaga.exe", "sync", "--quiet", "--unattended"]
        autosync._write_record({
            "interval_minutes": 30, "method": "schtasks", "command": old,
        })
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            main(["auto-sync", "status"])
        captured = capsys.readouterr()
        assert "Auto-sync: installed, needs reinstall (schtasks)" in captured.out
        # Both commands, so the difference can be seen and not only told.
        (shown,) = _lines_after(captured.out, "  command:  ")
        assert _powershell_argv(shown) == old
        (current,) = _lines_after(captured.out, "  current:  ")
        assert _powershell_argv(current) == sync_command()
        assert "not the one this installation would register" in captured.err
        assert "worsaga auto-sync install" in captured.err

    def test_status_advice_names_the_interval_it_would_otherwise_reset(
        self, windows, capsys,
    ):
        autosync._write_record({
            "interval_minutes": 720, "method": "schtasks",
            "command": ["C:\\bin\\worsaga.exe", "sync", "--quiet"],
        })
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            main(["auto-sync", "status"])
        err = capsys.readouterr().err
        assert "Run 'worsaga auto-sync install --interval 720m' to replace" in err

    @pytest.mark.parametrize("platform_name", ["linux", "macos", "windows"])
    def test_install_dry_run_shows_the_scheduled_command_everywhere(
        self, request, capsys, platform_name,
    ):
        request.getfixturevalue(platform_name)
        with patch.object(autosync.shutil, "which",
                          return_value="/usr/bin/systemctl"):
            main(["auto-sync", "install", "--dry-run"])
        out = capsys.readouterr().out
        # Where the entry is a file, the command is otherwise only in it.
        assert f"  runs:   {autosync.render_command(sync_command())}" in out

    def test_a_command_with_a_space_in_it_is_shown_as_one_argument(
        self, windows, capsys, monkeypatch, python_version,
    ):
        monkeypatch.setattr(sys, "executable", "C:\\My Tools\\python.exe")
        main(["auto-sync", "install", "--dry-run"])
        out = capsys.readouterr().out
        assert "  (commands are written for PowerShell)" in out
        (runs,) = _lines_after(out, "  runs:   ")
        assert _powershell_argv(runs) == sync_command()
        # /TR takes the whole command as one argument, and shown without
        # its quotes it would read as eight.
        (create,) = _lines_after(out, "  run:    ")
        argv = _powershell_argv(create)
        assert argv[:2] == ["schtasks", "/Create"]
        assert argv[argv.index("/TR") + 1] == autosync._windows_task_command(
            sync_command()
        )

    @pytest.mark.parametrize("platform_name", ["linux", "macos"])
    def test_elsewhere_the_shell_named_is_a_posix_one(
        self, request, capsys, platform_name, python_version,
    ):
        request.getfixturevalue(platform_name)
        with patch.object(autosync.shutil, "which",
                          return_value="/usr/bin/systemctl"):
            main(["auto-sync", "install", "--dry-run"])
        out = capsys.readouterr().out
        assert "  (commands are written for a POSIX shell (sh, bash, zsh))" in out
        (runs,) = _lines_after(out, "  runs:   ")
        assert shlex.split(runs) == sync_command()
        for run in _lines_after(out, "  run:    "):
            assert shlex.split(run)[0] in ("launchctl", "systemctl")

    def test_status_names_the_shell_of_the_commands_it_shows(
        self, windows, capsys,
    ):
        old = ["C:\\My Tools\\worsaga.exe", "sync", "--quiet", "--unattended"]
        autosync._write_record({
            "interval_minutes": 30, "method": "schtasks", "command": old,
        })
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            main(["auto-sync", "status"])
        out = capsys.readouterr().out
        assert "  (commands are written for PowerShell)" in out
        (shown,) = _lines_after(out, "  command:  ")
        assert _powershell_argv(shown) == old
        (current,) = _lines_after(out, "  current:  ")
        assert _powershell_argv(current) == sync_command()

    def test_removal_names_the_shell_of_what_it_runs(self, windows, capsys):
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            main(["auto-sync", "remove", "--dry-run"])
        out = capsys.readouterr().out
        assert "  (commands are written for PowerShell)" in out
        (delete,) = _lines_after(out, "  run:    ")
        assert _powershell_argv(delete) == [
            "schtasks", "/Delete", "/F", "/TN", WINDOWS_TASK_NAME,
        ]

    def test_status_of_a_current_entry_reads_as_before(self, windows, capsys):
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            install_autosync(30)
            capsys.readouterr()
            main(["auto-sync", "status"])
        captured = capsys.readouterr()
        assert "Auto-sync: installed (schtasks)" in captured.out
        assert "needs reinstall" not in captured.out
        assert "current:" not in captured.out
        assert "auto-sync install" not in captured.err

    def test_status_json_says_whether_a_reinstall_is_needed(
        self, windows, capsys,
    ):
        autosync._write_record({
            "interval_minutes": 30, "method": "schtasks",
            "command": ["worsaga", "sync", "--quiet"],
        })
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            main(["--json", "auto-sync", "status"])
        payload = json.loads(capsys.readouterr().out)
        assert payload["needs_reinstall"] is True
        assert payload["expected_command"] == sync_command()
        assert payload["reinstall_reasons"]

    def test_status_shows_the_delay_an_entry_was_registered_with(self, capsys):
        fake = {"platform": "linux", "method": "systemd-user",
                "installed": True, "state": "installed",
                "needs_reinstall": False, "jitter_seconds": 300,
                "record": {"interval_minutes": 30, "jitter_seconds": 300,
                           "command": ["python", "-m", "worsaga.cli"]}}
        with patch("worsaga.cli.autosync_status", return_value=fake):
            main(["auto-sync", "status"])
        out = capsys.readouterr().out
        assert "jitter:   up to 300 s random delay before each run" in out

    def test_install_dry_run_shows_the_delay(self, linux, capsys):
        with patch.object(autosync.shutil, "which",
                          return_value="/usr/bin/systemctl"):
            main(["auto-sync", "install", "--dry-run", "--interval", "30m"])
        out = capsys.readouterr().out
        assert (
            "Auto-sync install: systemd-user, every 30 min plus a random "
            "delay of up to 300 s (dry run - nothing was changed)"
        ) in out

    def test_install_dry_run_claims_no_delay_on_windows(self, windows, capsys):
        main(["auto-sync", "install", "--dry-run", "--interval", "30m"])
        out = capsys.readouterr().out
        assert "Auto-sync install: schtasks, every 30 min (dry run" in out
        assert "random delay" not in out
        # And the command it would register is this interpreter's, shown
        # on its own and as the one argument schtasks is given.
        scheduled = autosync.render_command(sync_command())
        assert f"  runs:   {scheduled}" in out
        task = autosync._windows_task_command(sync_command())
        (create,) = _lines_after(out, "  run:    ")
        argv = _powershell_argv(create)
        assert argv[argv.index("/TR") + 1] == task

    def test_status_hides_quarantined_record_detail(
        self, windows, capsys,
    ):
        autosync._stale_record_path().write_text(
            '{"interval_minutes": 15, "command": ["old"]}',
            encoding="utf-8",
        )
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            main(["auto-sync", "status"])

        captured = capsys.readouterr()
        assert "installed (schtasks)" in captured.out
        assert "15 min" not in captured.out
        assert "old" not in captured.out
        assert "metadata was invalidated" in captured.err

    def test_status_explains_a_run_skipped_for_want_of_a_lock(self, capsys):
        # A scheduled run has nobody to tell, so status is where the
        # reason has to be found afterwards.
        fake = {"platform": "windows", "method": "schtasks",
                "installed": True, "state": "installed", "record": None,
                "sync_state": {"last_outcome": "skipped",
                               "skipped_reason": "lock_unavailable"}}
        with patch("worsaga.cli.autosync_status", return_value=fake):
            main(["auto-sync", "status"])
        captured = capsys.readouterr()
        err = " ".join(captured.err.split())
        assert "last outcome: skipped" in captured.out
        # Both causes, since the record does not say which it was: a
        # directory nothing can be created in, and an abandoned lock that
        # cannot be deleted from a directory that is otherwise fine.
        assert "no lock file can be created in that directory" in err
        assert "by a sync that is no longer running cannot be deleted" in err
        assert "worsaga config" in err
        # A sync started by hand gets past the missing lock, not past a
        # directory the cache cannot be written to either.
        assert "not stopped by this" not in err
        assert "needs the same directory to write the cache" in err
        # And the limit of this report: it shows what could be recorded,
        # and promises nothing about what a scheduler keeps.
        assert "a skipped run leaves no record" in err
        assert "scheduler's own log has the message" not in err
        assert "some schedulers keep in a log and others discard" in err

    def test_status_says_nothing_extra_for_an_ordinary_skip(self, capsys):
        fake = {"platform": "windows", "method": "schtasks",
                "installed": True, "state": "installed", "record": None,
                "sync_state": {"last_outcome": "skipped",
                               "skipped_reason": "sync_in_progress"}}
        with patch("worsaga.cli.autosync_status", return_value=fake):
            main(["auto-sync", "status"])
        captured = capsys.readouterr()
        assert "last outcome: skipped" in captured.out
        assert "could not be created" not in captured.err

    def test_status_reads_the_reason_a_real_skip_recorded(
        self, windows, capsys, tmp_path, monkeypatch,
    ):
        from worsaga import synclock
        from worsaga.sync import run_sync

        class _Client:
            base_url = "https://moodle.test.invalid"
            is_demo = False

            def get_courses(self):
                raise AssertionError("a skipped run makes no request")

        def _refuse(*args, **kwargs):
            raise PermissionError("read-only volume")

        with monkeypatch.context() as patcher:
            patcher.setattr(synclock, "open_new_private_file", _refuse)
            result = run_sync(
                _Client(), cache_path=tmp_path / "cache.db", unattended=True,
            )
        assert result["outcome"] == "skipped"

        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)):
            main(["auto-sync", "status"])
        captured = capsys.readouterr()
        assert "last outcome: skipped" in captured.out
        assert "could not take its lock" in captured.err

    def test_status_unknown_human(self, capsys):
        fake = {"platform": "windows", "method": "schtasks",
                "installed": False, "state": "unknown", "record": None,
                "error": "ERROR: Access is denied.",
                "record_error": "invalid local auto-sync record"}
        with patch("worsaga.cli.autosync_status", return_value=fake):
            main(["auto-sync", "status"])
        captured = capsys.readouterr()
        assert "state unknown (schtasks)" in captured.out
        assert "denied" in captured.err

    def test_install_dry_run_human(self, capsys):
        fake = {"installed": False, "dry_run": True, "platform": "windows",
                "method": "schtasks", "interval_minutes": 30,
                "command": ["worsaga", "sync", "--quiet"],
                "actions": [{"run": ["schtasks", "/Create"]}]}
        with patch("worsaga.cli.install_autosync", return_value=fake) as install:
            main(["auto-sync", "install", "--interval", "30m", "--dry-run"])
        out = capsys.readouterr().out
        assert "dry run" in out
        assert "run:    schtasks /Create" in out
        assert install.call_args == ((30,), {"dry_run": True})

    def test_install_below_floor_interval_warns(self, capsys):
        # Issue 1: a sub-floor interval is honoured but clamped to the
        # politeness floor (15 min), and the CLI says so on stderr instead
        # of silently scheduling a slower sync than requested.
        fake = {"installed": False, "dry_run": True, "platform": "windows",
                "method": "schtasks", "interval_minutes": MIN_INTERVAL_MINUTES,
                "command": ["worsaga", "sync", "--quiet"], "actions": []}
        with patch("worsaga.cli.install_autosync", return_value=fake) as install:
            main(["auto-sync", "install", "--dry-run", "--interval", "30s"])
        err = capsys.readouterr().err
        assert (
            "Warning: interval 30s is below the minimum for auto-sync; "
            f"using {MIN_INTERVAL_MINUTES} min."
        ) in err
        # 30s rounds down to sub-minute; install still receives >= 1 minute.
        assert install.call_args == ((1,), {"dry_run": True})

    def test_install_at_or_above_floor_does_not_warn(self, capsys):
        fake = {"installed": False, "dry_run": True, "platform": "windows",
                "method": "schtasks", "interval_minutes": 30,
                "command": ["worsaga", "sync", "--quiet"], "actions": []}
        with patch("worsaga.cli.install_autosync", return_value=fake):
            main(["auto-sync", "install", "--dry-run", "--interval", "30m"])
        assert "below the minimum" not in capsys.readouterr().err

    def test_install_error_exits_nonzero(self, capsys):
        fake = {"installed": False, "dry_run": False, "platform": "windows",
                "method": "schtasks", "interval_minutes": 30,
                "command": [], "actions": [], "error": "access denied",
                "record_error": "previous record was invalidated"}
        with patch("worsaga.cli.install_autosync", return_value=fake):
            with pytest.raises(SystemExit) as exc:
                main(["auto-sync", "install"])
        assert exc.value.code == 1
        stderr = capsys.readouterr().err
        assert "access denied" in stderr
        assert "previous record was invalidated" in stderr

    def test_install_record_failure_reaches_json_cli(self, windows, capsys):
        # End-to-end: forced os.replace failure must surface in the
        # --json payload (not just stderr), with exit code 0 — the
        # install itself succeeded and the job may be active.
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)), \
             patch("worsaga.autosync.os.replace",
                   side_effect=PermissionError("Access is denied")):
            main(["--json", "auto-sync", "install"])
        payload = json.loads(capsys.readouterr().out)
        assert payload["installed"] is True
        assert payload["record_written"] is False
        assert "scheduler entry was registered" in payload["record_error"]

    def test_install_record_failure_human_warns(self, windows, capsys):
        with patch.object(autosync, "_run", return_value=_ok(_TASK_ROW)), \
             patch("worsaga.autosync.os.replace",
                   side_effect=PermissionError("Access is denied")):
            main(["auto-sync", "install"])
        captured = capsys.readouterr()
        assert "scheduler entry was registered" in captured.err
        assert "Auto-sync installed and verified" in captured.out

    def test_force_local_flag_passes_through(self, capsys):
        fake = {"removed": True, "dry_run": False, "platform": "windows",
                "method": "local-only", "actions": [],
                "scheduler_untouched": True, "warning": "not verified"}
        with patch("worsaga.cli.remove_autosync", return_value=fake) as rm:
            main(["auto-sync", "remove", "--force-local"])
        assert rm.call_args.kwargs == {"dry_run": False, "force_local": True}
        out = capsys.readouterr().out
        assert "Local auto-sync files removed; scheduler unchanged." in out
        assert "Auto-sync removed." not in out

    def test_force_local_rejected_for_status(self, capsys):
        with pytest.raises(SystemExit) as exc:
            main(["auto-sync", "status", "--force-local"])
        assert exc.value.code == 1
        assert "only applies to the 'remove'" in capsys.readouterr().err

    def test_default_interval(self):
        fake = {"installed": False, "dry_run": True, "platform": "windows",
                "method": "schtasks",
                "interval_minutes": DEFAULT_INTERVAL_MINUTES,
                "command": [], "actions": []}
        with patch("worsaga.cli.install_autosync", return_value=fake) as install:
            main(["-q", "auto-sync", "install", "--dry-run"])
        assert install.call_args[0][0] == DEFAULT_INTERVAL_MINUTES


class TestDemoModeLeavesTheSchedulerAlone:
    """A demo has no account, and the scheduled job belongs to the real one.

    An install from demo mode registered a real sync of the configured
    account, and read its configuration to bind the record; a removal
    took the real entry away; and a dry run of either read the real
    configuration or asked the real scheduler. Status only reads, and
    keeps working.
    """

    @pytest.fixture
    def touched(self, windows, monkeypatch):
        """Every scheduler command and configuration load, in order."""
        from worsaga.config import MoodleConfig

        calls = []

        def run(argv, **kwargs):
            calls.append(list(argv))
            return _ok(_TASK_ROW)

        def load(*args, **kwargs):
            calls.append("MoodleConfig.load")
            raise AssertionError("demo mode read the real configuration")

        monkeypatch.setattr(autosync, "_run", run)
        monkeypatch.setattr(MoodleConfig, "load", staticmethod(load))
        return calls

    @staticmethod
    def _demo_argv(how, monkeypatch):
        if how == "env":
            monkeypatch.setenv("WORSAGA_DEMO", "1")
            return []
        return ["--demo"]

    @pytest.mark.parametrize("how", ["flag", "env"])
    @pytest.mark.parametrize("action", ["install", "remove"])
    @pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry-run"])
    def test_a_change_is_refused_before_anything_is_read(
        self, touched, monkeypatch, capsys, how, action, dry_run,
    ):
        autosync._write_record({
            "interval_minutes": 30, "method": "schtasks",
            "command": sync_command(),
        })
        before = autosync.autosync_record_path().read_bytes()
        argv = [
            *self._demo_argv(how, monkeypatch), "auto-sync", action,
            *(["--dry-run"] if dry_run else []),
        ]
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 1
        assert touched == []
        assert autosync.autosync_record_path().read_bytes() == before
        err = capsys.readouterr().err
        assert f"auto-sync {action}" in err
        assert "demo mode" in err
        assert "without --demo" in err

    @pytest.mark.parametrize("how", ["flag", "env"])
    def test_force_local_removal_is_refused_too(
        self, touched, monkeypatch, capsys, how,
    ):
        autosync._write_record({"interval_minutes": 30, "method": "schtasks"})
        argv = [*self._demo_argv(how, monkeypatch),
                "auto-sync", "remove", "--force-local"]
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 1
        assert touched == []
        assert autosync.autosync_record_path().exists()

    #: The site a real install was made for, which a demo must not repeat.
    REAL_SITE = "https://moodle.test.invalid"

    @pytest.fixture
    def real_record(self, tmp_path):
        """A real install's record, naming the site and the interpreter."""
        autosync._write_record({
            "interval_minutes": 30, "method": "schtasks",
            "command": [
                str(tmp_path / "real-python.exe"), "-m", "worsaga.cli", "sync",
            ],
            "site": self.REAL_SITE, "installed_at": 1_700_000_000,
        })

    @staticmethod
    def _spy_on_the_state_file(monkeypatch):
        """Every read of the sync state file, the real account's record.

        Its sites' outcomes are the real account's; demo mode keeps none,
        so a demo's status has nothing to look up in it.
        """
        from worsaga import syncstate

        reads = []
        real_load = syncstate._load_sites

        def _load(path):
            reads.append(path)
            return real_load(path)

        monkeypatch.setattr(syncstate, "_load_sites", _load)
        return reads

    @pytest.mark.parametrize("how", ["flag", "env"])
    @pytest.mark.parametrize("structured", [False, True], ids=["text", "json"])
    def test_status_reads_nothing_real(
        self, touched, real_record, tmp_path, monkeypatch, capsys, how,
        structured,
    ):
        # The scheduler and the record are the real account's: listed, they
        # put its site and its interpreter's path beside demo's last sync.
        from worsaga.demo import DemoMoodleClient
        from worsaga.sync import run_sync

        argv = self._demo_argv(how, monkeypatch)
        run_sync(DemoMoodleClient())
        state_reads = self._spy_on_the_state_file(monkeypatch)
        main([*(["--json"] if structured else []), *argv, "auto-sync", "status"])
        out = capsys.readouterr().out
        assert touched == []
        assert state_reads == []
        assert self.REAL_SITE not in out
        assert "real-python" not in out
        if structured:
            shown = json.loads(out)
            assert shown["installed"] is False
            assert shown["demo_mode"] is True
            assert shown["record"] is None
            assert "without --demo" in shown["note"]
            assert shown["last_sync_at"]
        else:
            assert "Auto-sync: not installed (demo)" in out
            assert "last sync (manual or scheduled)" in out

    def test_a_host_in_demo_mode_is_told_nothing_real(
        self, real_record, tmp_path, monkeypatch,
    ):
        """Through a real client session, on macOS, with a job installed."""
        from mcp_client import call_through_a_client
        from test_mcp_server import _names_no_local_path
        from worsaga import mcp_server

        def _tripwire(argv, **kwargs):
            raise AssertionError(f"demo mode asked the scheduler: {argv}")

        monkeypatch.setattr(autosync, "autosync_platform", lambda: "macos")
        monkeypatch.setattr(autosync, "_run", _tripwire)
        plist = autosync._macos_plist_path()
        plist.parent.mkdir(parents=True)
        plist.write_bytes(b"<plist/>\n")
        monkeypatch.setenv("WORSAGA_DEMO", "1")
        state_reads = self._spy_on_the_state_file(monkeypatch)

        received = call_through_a_client(mcp_server, "get_autosync_status")
        assert received.isError is False
        answer = received.structuredContent
        assert state_reads == []
        assert answer["installed"] is False
        assert answer["demo_mode"] is True
        assert answer["record"] is None
        assert "plist" not in answer
        shown = [answer, [block.text for block in received.content]]
        assert self.REAL_SITE not in json.dumps(shown)
        assert _names_no_local_path(shown, tmp_path)


class TestMcpSurface:
    def test_get_autosync_status(self):
        from worsaga import mcp_server

        fake = {"platform": "windows", "method": "schtasks",
                "installed": False, "record": None}
        with patch.object(mcp_server, "_autosync_status", return_value=fake):
            assert mcp_server.get_autosync_status() == fake
