"""Tests for ``scripts/audit_public_release.sh``.

The script is the release gate: it decides whether the artifacts about to
be uploaded are clean. Its ``--dist-only`` mode has exactly one caller in
anger, the publish workflow, which is the worst possible place to discover
a defect in it — so every mode is driven here, through bash, against a
throwaway git work tree and a synthetic ``dist/``.

The fixtures are not real distributions. The script checks that each
archive is laid out the way a build lays one out, reads its member list,
unpacks it and greps what comes out, so a one-member tar.gz and a
one-member zip exercise every path that matters, including the failure
paths a real build never produces: a truncated archive, bytes that belong
to no member, a member that is a link or is listed twice, a ``dist/`` still
holding an earlier version's files, and a ``dist/`` holding something that
is neither.

The work tree starts empty and each test tracks only what it needs. The
artifact tests track nothing at all, so the tracked-file scans find nothing
and the artifact handling is the only variable; the tracked-file tests plant
a few files and read the findings they produce.

A run costs about a second, most of it starting processes, so a test plants
everything one kind of scan should find and reads all of it from one run.
Cases get a run of their own where one failure would hide another.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import warnings
import zipfile
import zlib
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "audit_public_release.sh"


def _find_bash() -> str | None:
    """Return a bash that can read the script at the path used here.

    On Windows the ``bash`` on PATH is frequently WSL's, which cannot see
    a ``C:/...`` path at all, while Git Bash can. Each candidate is
    therefore probed with the exact path these tests will hand it rather
    than trusted for existing. On POSIX the first candidate answers.
    """
    candidates = []
    on_path = shutil.which("bash")
    if on_path:
        candidates.append(on_path)
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(variable)
        if root:
            candidates.append(str(Path(root) / "Git" / "bin" / "bash.exe"))
    for candidate in candidates:
        if not Path(candidate).exists():
            continue
        try:
            probe = subprocess.run(
                [candidate, "-c", 'test -f "$1"', "bash", SCRIPT.as_posix()],
                capture_output=True,
                timeout=60,
            )
        except OSError:  # pragma: no cover - depends on the local shells
            continue
        if probe.returncode == 0:
            return candidate
    return None


BASH = _find_bash() if SCRIPT.exists() else None
_MISSING = [name for name in ("git",) if shutil.which(name) is None]
if shutil.which("python") is None and shutil.which("python3") is None:
    _MISSING.append("python")

if not SCRIPT.exists():
    # scripts/ is deliberately not part of the sdist, so the suite has to
    # stay runnable from an unpacked one.
    _REASON = "the audit script is not present (scripts/ does not ship in the sdist)"
elif BASH is None:
    _REASON = "no bash that can run the audit script is available"
elif _MISSING:
    _REASON = "needs " + ", ".join(_MISSING) + " on PATH"
else:
    _REASON = ""

pytestmark = pytest.mark.skipif(bool(_REASON), reason=_REASON or "runnable")

PASSED = "Public release audit passed."

# A string of the shape the audit calls a credential: 32 lowercase hex
# characters. Assembled from pieces because the audit reads every tracked
# file, this one included, and a literal here would be a finding against
# the repository itself. The same goes for every other fixture below that
# has one of the shapes being scanned for.
CREDENTIAL = "".join(["dead", "beef"] * 4)
CREDENTIAL_LINE = f"auth_token = {CREDENTIAL}\n"
# Not a hex run, so nothing about hashes can be what excuses it.
TOKEN_LINE = "api" + "_token = Zq8Lm2Xw9Kp4\n"
PASSWORD = "pass" + "word = hunter2abc"
# The shape of a commit an action is pinned to.
PIN = CREDENTIAL + "dead" + "beef"
# A hostname of the shape the audit looks for, at a domain nobody has.
HOSTNAME = "moodle." + "fixture-only" + ".edu"
HOME = "/home/" + "someone" + "/"

# Phrases the two prose patterns look for. Assembled for the same reason,
# and used to pin the text/binary split from both sides: they must be
# caught in text and ignored in opaque bytes.
PROSE = "Prop" + "rietary. Obtain it with a deploy" + " key.\n"

# Wide encodings, with a byte-order mark ("utf-16", "utf-32") and without.
WIDE = ("utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "utf-32-be")

POSIX_NAMES = pytest.mark.skipif(
    os.name == "nt", reason="a file cannot be given this name on Windows",
)


def _can_symlink() -> bool:
    """Can this process create a symbolic link at all?

    On Windows it needs a privilege that is often absent, so the link
    cases are probed rather than assumed the way bash is above.
    """
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        (root / "target").write_text("x")
        try:
            os.symlink("target", root / "link")
        except (OSError, NotImplementedError):  # pragma: no cover - platform
            return False
        return (root / "link").is_symlink()


SYMLINKS = _can_symlink() if not _REASON else False


def _named_in_bytes(directory: Path, name: bytes, payload: bytes) -> bool:
    """Write *payload* to a file called *name*, which need not be text.

    False where there can be no such file. APFS and NTFS keep names as
    Unicode: one refuses a name that is not valid UTF-8, and other file
    systems of the kind store it as something else.
    """
    where = os.fsencode(directory)
    try:
        with open(os.path.join(where, name), "wb") as sink:
            sink.write(payload)
    except (OSError, ValueError):
        return False
    return name in os.listdir(where)


def _worktree(tmp_path: Path) -> Path:
    """Return an empty git work tree to run the script in."""
    worktree = tmp_path / "tree"
    subprocess.run(
        ["git", "init", "--quiet", str(worktree)], check=True, capture_output=True,
    )
    return worktree


def _track(worktree: Path, name: str, payload: bytes) -> Path:
    """Write *payload* to *name* and stage it, so git ls-files reports it."""
    path = worktree / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    subprocess.run(
        ["git", "add", "--", name], cwd=worktree, check=True, capture_output=True,
    )
    return path


def _binary(payload: str = "") -> bytes:
    """Bytes that read as a compiled or compressed file: NUL bytes and all."""
    return b"\x89BLOB\r\n\x00\x00" + payload.encode() + b"\x00\xff\xfe"


def _run(
    cwd: Path,
    *args: str,
    env: dict[str, str] | None = None,
    shims: Path | None = None,
):
    """Run the audit in *cwd*, as a CI job would: with nothing on stdin.

    *shims* is a directory of stand-in commands to put ahead of the real
    ones. It is put there from inside bash, because the bash found on
    Windows puts its own tools ahead of whatever PATH it was handed.
    """
    command = [str(BASH), SCRIPT.as_posix(), *args]
    if shims is not None:
        command = [
            str(BASH), "-c",
            'shims=$(cd "$1" && pwd) || exit 99; shift; '
            'PATH="$shims:$PATH" exec bash "$@"',
            "bash", shims.as_posix(), *command[1:],
        ]
    return subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        # A name is printed as the bytes it is, and those need not be text.
        errors="surrogateescape",
        stdin=subprocess.DEVNULL,
        env={**os.environ, **env} if env else None,
    )


def _shims(tmp_path: Path, **commands: str) -> Path:
    """Return a directory holding a stand-in for each named command.

    This is how a tool is made to fail half way: there is no other way to
    ask what the audit does when `find` stops on a read error, or when the
    interpreter dies, than to hand it one that does.
    """
    directory = tmp_path / "shims"
    directory.mkdir(parents=True)
    for name, body in commands.items():
        path = directory / name
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8", newline="\n")
        path.chmod(0o755)
    return directory


def _printed(result) -> str:
    """Everything a run wrote, which is everything a CI log would hold."""
    return result.stdout + result.stderr


def _dist(worktree: Path) -> Path:
    path = worktree / "dist"
    path.mkdir(exist_ok=True)
    return path


def _member(
    name: str,
    data: bytes = b"",
    kind: bytes = tarfile.REGTYPE,
    linkname: str = "",
) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    info.size = len(data)
    return info, data


PKG_INFO = ("demo-1.0/PKG-INFO", b"Name: demo\n")


def _tar(*members: tuple[tarfile.TarInfo, bytes]) -> bytes:
    """A tar stream holding exactly *members*, in that order."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:") as archive:
        for info, data in members:
            # Whatever the member claims to be: a directory that is given
            # bytes is written with them.
            archive.addfile(info, io.BytesIO(data) if data else None)
    return buffer.getvalue()


def _gzipped(stream: bytes, name: str = "demo-1.0.tar") -> bytes:
    """*stream* as one gzip member, named in its header as a build names it."""
    buffer = io.BytesIO()
    with gzip.GzipFile(filename=name, mode="wb", fileobj=buffer, mtime=0) as sink:
        sink.write(stream)
    return buffer.getvalue()


def _sdist_from(dist: Path, raw: bytes, name: str = "demo-1.0.tar.gz") -> Path:
    path = dist / name
    path.write_bytes(raw)
    return path


def _sdist_of(dist: Path, *members: tuple[tarfile.TarInfo, bytes]) -> Path:
    """Write an sdist holding exactly *members*, in that order."""
    return _sdist_from(dist, _gzipped(_tar(*members)))


def _sdist(
    dist: Path,
    name: str = "demo-1.0.tar.gz",
    extra: tuple[str, bytes] | None = None,
) -> Path:
    members = [_member(*PKG_INFO)]
    if extra is not None:
        members.append(_member(*extra))
    return _sdist_from(dist, _gzipped(_tar(*members)), name)


def _wheel(
    dist: Path,
    name: str = "demo-1.0-py3-none-any.whl",
    extra: tuple[str, bytes] | None = None,
) -> Path:
    path = dist / name
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("demo/__init__.py", "VERSION = '1.0'\n")
        if extra is not None:
            archive.writestr(extra[0], extra[1])
    return path


def _wheel_of(dist: Path, *entries: tuple[str, bytes, int | None]) -> Path:
    """Write a wheel holding exactly *entries*: (name, data, Unix mode).

    A mode is what makes a zip entry a link or a device: it sits in the
    upper half of the external attributes, which is where the tools that
    unpack on Unix look for it.
    """
    path = dist / "demo-1.0-py3-none-any.whl"
    with warnings.catch_warnings():
        # zipfile warns about a name written twice; here that is the point.
        warnings.simplefilter("ignore")
        with zipfile.ZipFile(path, "w") as archive:
            for name, data, mode in entries:
                info = zipfile.ZipInfo(name)
                if mode is not None:
                    info.create_system = 3
                    info.external_attr = mode << 16
                archive.writestr(info, data)
    return path


def _deflated(data: bytes) -> bytes:
    squeeze = zlib.compressobj(9, zlib.DEFLATED, -15)
    return squeeze.compress(data) + squeeze.flush()


def _zip(
    entries: list[tuple[str, bytes, dict]],
    *,
    before: bytes = b"",
    between: bytes = b"",
    comment: bytes = b"",
) -> bytes:
    """A zip file written by hand, so it can say what no writer would.

    Each entry is (name, the bytes stored for it, what its records claim).
    The claims default to the truth about a stored entry; any of method,
    crc, size, extra and comment can be given instead. *between* follows
    every entry, the last one included.
    """
    out = bytearray(before)
    directory = bytearray()
    for name, stored, claims in entries:
        raw = name.encode()
        extra = claims.get("extra", b"")
        note = claims.get("comment", b"")
        described = struct.pack(
            "<3H3L2H",
            claims.get("method", zipfile.ZIP_STORED), 0, 0,
            claims.get("crc", zlib.crc32(stored)),
            len(stored), claims.get("size", len(stored)),
            len(raw), len(extra),
        )
        directory += struct.pack("<4s3H", b"PK\x01\x02", 20, 20, 0) + described
        directory += struct.pack("<3H2L", len(note), 0, 0, 0, len(out))
        directory += raw + extra + note
        out += struct.pack("<4s2H", b"PK\x03\x04", 20, 0) + described
        out += raw + extra + stored + between
    out += directory + struct.pack(
        "<4s4H2LH", b"PK\x05\x06", 0, 0, len(entries), len(entries),
        len(directory), len(out), len(comment),
    )
    return bytes(out + comment)


def _wheel_from(dist: Path, raw: bytes) -> Path:
    path = dist / "demo-1.0-py3-none-any.whl"
    path.write_bytes(raw)
    return path


INIT_PY = ("demo/__init__.py", b"VERSION = '1.0'\n", None)
INIT = ("demo/__init__.py", b"VERSION = '1.0'\n", {})
REFUSED_SDIST = "AUDIT FAIL: the sdist holds what a distribution must not"
REFUSED_WHEEL = "AUDIT FAIL: the wheel holds what a distribution must not"
NOT_SHOWN = "     (not shown: this line holds one of the shapes being scanned for)"
NO_END_MARKER = "     its tar stream has no end marker after its last member"


def _truncate(path: Path) -> None:
    """Leave *path* looking like an archive and unreadable as one."""
    path.write_bytes(path.read_bytes()[:16] + b"\x00" * 8)


class TestDistOnly:
    def test_passes_over_the_artifacts_already_there(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        # Built as on Linux or macOS, where a tar header records who made
        # it. That is published with the sdist, so the run says so; it is
        # not a finding, or no release built by a CI account could pass.
        info, data = _member(*PKG_INFO)
        info.uname, info.gname = "builder", "staff"
        sdist, wheel = _sdist_of(dist, (info, data)), _wheel(dist)
        before = (sdist.read_bytes(), wheel.read_bytes())

        result = _run(worktree, "--dist-only")

        assert result.returncode == 0, result.stderr
        assert PASSED in result.stdout
        # Nothing was rebuilt: no build was attempted, the digests in the
        # log are of the planted files, and the files are unchanged.
        assert "Building artifacts" not in result.stdout
        for payload in before:
            assert hashlib.sha256(payload).hexdigest() in result.stdout
        assert (sdist.read_bytes(), wheel.read_bytes()) == before
        lines = result.stdout.splitlines()
        noted = lines.index(
            "-- account names recorded in the sdist's tar headers, and "
            "published with it:"
        )
        assert lines[noted + 1:noted + 3] == ["     builder", "     staff"]

    def test_fails_without_a_dist_directory(self, tmp_path):
        result = _run(_worktree(tmp_path), "--dist-only")

        assert result.returncode == 1
        assert "no dist/ directory" in result.stderr
        assert PASSED not in result.stdout

    def test_fails_on_an_empty_dist_directory(self, tmp_path):
        worktree = _worktree(tmp_path)
        _dist(worktree)

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "expected exactly one sdist and one wheel" in result.stderr
        assert PASSED not in result.stdout

    @pytest.mark.parametrize(
        ("listed", "status", "said"),
        [
            # The listing itself gave up after the two distributions.
            pytest.param(
                "", 1, "AUDIT FAIL: could not list everything in dist/",
                id="the-listing-failed",
            ),
            # The listing is all there but for the mark that ends its last
            # entry, which is how a list looks to a loop that has stopped
            # reading it early: the loop ends, and that is all.
            pytest.param(
                "dist/leftover.zip", 0,
                "AUDIT FAIL: could not read the listing of dist/ to its end",
                id="the-listing-was-read-short",
            ),
        ],
    )
    def test_a_listing_of_dist_that_stopped_half_way_is_not_a_short_directory(
        self, tmp_path, listed, status, said,
    ):
        """The inventory's own failure used to be thrown away.

        So a listing that stopped after the two distributions counted as a
        directory holding exactly those two, and whatever else was in it
        was never looked at and never mentioned.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist)
        (dist / "leftover.zip").write_bytes(b"from an earlier release\n")
        shims = _shims(
            tmp_path,
            find='if [ "$1" = dist ]; then\n'
            "    printf 'dist/demo-1.0.tar.gz\\0dist/demo-1.0-py3-none-any.whl\\0"
            f"{listed}'\n"
            f"    exit {status}\n"
            "fi\n"
            'exec /usr/bin/find "$@"\n',
        )

        result = _run(worktree, "--dist-only", shims=shims)

        assert result.returncode == 1
        assert said in result.stderr.splitlines()
        assert PASSED not in result.stdout


def _empty_sdist(dist: Path) -> None:
    _sdist_of(dist)


def _sdist_of_directories(dist: Path) -> None:
    _sdist_of(dist, _member("demo-1.0/src", kind=tarfile.DIRTYPE))


def _empty_wheel(dist: Path) -> None:
    zipfile.ZipFile(dist / "demo-1.0-py3-none-any.whl", "w").close()


def _wheel_of_directories(dist: Path) -> None:
    with zipfile.ZipFile(dist / "demo-1.0-py3-none-any.whl", "w") as archive:
        archive.writestr("demo/", b"")


class TestEmptyArtifacts:
    """Each archive has to unpack to something, on its own account.

    An archive with nothing in it gives the scans nothing to find, which
    reads exactly like a clean one. Emptiness used to be asked of the two
    archives together, so an empty sdist was covered for by the wheel
    beside it and the pair passed.
    """

    @pytest.mark.parametrize(
        ("plant", "other", "named"),
        [
            pytest.param(_empty_sdist, _wheel, "sdist", id="empty-sdist"),
            pytest.param(
                _sdist_of_directories, _wheel, "sdist", id="directories-only-sdist",
            ),
            pytest.param(_empty_wheel, _sdist, "wheel", id="empty-wheel"),
            pytest.param(
                _wheel_of_directories, _sdist, "wheel", id="directories-only-wheel",
            ),
        ],
    )
    def test_an_empty_archive_fails_beside_a_real_one(
        self, tmp_path, plant, other, named,
    ):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        plant(dist)
        other(dist)

        result = _run(worktree, "--dist-only", "--manifest", "digests.txt")

        assert result.returncode == 1
        assert f"the {named} unpacked to no files at all" in result.stderr
        assert not (worktree / "digests.txt").exists()
        assert PASSED not in result.stdout


class TestUnreadableArtifacts:
    """A truncated archive must fail the audit, not be skipped.

    Unchecked, the extraction leaves an empty directory and the content
    scans below it find nothing — the run then reports a passing audit
    having inspected none of what it is about to publish.
    """

    def test_truncated_archives_fail(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _truncate(_sdist(dist))
        _truncate(_wheel(dist))

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "AUDIT FAIL: could not extract the sdist" in result.stderr
        assert "AUDIT FAIL: could not extract the wheel" in result.stderr
        assert PASSED not in result.stdout

    def test_a_member_whose_bytes_are_damaged_fails(self, tmp_path):
        """The list reads cleanly; the member does not match its checksum."""
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        marker = b"VERSION = '1.0'\n"
        wheel = _wheel_of(dist, INIT_PY)
        raw = wheel.read_bytes()
        assert raw.count(marker) == 1
        wheel.write_bytes(raw.replace(marker, marker.replace(b"1.0", b"9.9")))

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "AUDIT FAIL: could not extract the wheel" in result.stderr
        assert PASSED not in result.stdout


class TestTrackedFileScan:
    """The scan the whole privacy discipline rests on must reach every file.

    It used to pipe a newline-delimited list into ``xargs grep``, which
    word-splits on whitespace: a name with a space in it became two paths
    that do not exist, grep's complaint went to /dev/null and its status
    was discarded, so the file was never scanned and the audit passed.
    """

    def test_a_name_the_shell_could_misread_is_scanned_like_any_other(
        self, tmp_path,
    ):
        """A space splits a word; a lone dash means "read standard input".

        grep takes an operand of "-" as stdin even after "--", so a
        tracked file of that name was never opened. In a CI job stdin is
        empty, and an empty stdin has no credential in it.
        """
        worktree = _worktree(tmp_path)
        for name in ("private notes.txt", "plainfile.txt", "-", "-e"):
            _track(worktree, name, CREDENTIAL_LINE.encode())

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        assert "credential-shaped string in tracked files" in result.stderr
        lines = result.stderr.splitlines()
        for name in ("private notes.txt", "plainfile.txt", "-", "-e"):
            assert f"     {name}:1" in lines
        assert PASSED not in result.stdout

    def test_only_the_whole_repository_is_audited(self, tmp_path):
        """From a subdirectory, git lists that subtree and nothing else.

        The audit then read the subtree, found it clean and said so,
        without a word about the rest of the repository.
        """
        worktree = _worktree(tmp_path)
        _track(worktree, "notes.txt", CREDENTIAL_LINE.encode())
        _track(worktree, "docs/guide.md", b"ordinary\n")

        result = _run(worktree / "docs", "--no-build")

        assert result.returncode == 1
        assert "run this from the top of the repository" in result.stderr
        assert PASSED not in result.stdout

    def test_no_scan_runs_over_lists_that_were_never_written(self, tmp_path):
        """If the files cannot be sorted into lists, that is the finding.

        The scans used to carry on regardless, over list files that did
        not exist. A missing list reads as an empty one, an empty list is
        a clean scan, and the shell's complaint about each one put the
        path of the temporary directory into the log.
        """
        worktree = _worktree(tmp_path)
        _track(worktree, "notes.txt", CREDENTIAL_LINE.encode())
        shims = _shims(
            tmp_path,
            python='case "$1" in */classify.py) exit 9 ;; esac\n'
            f'exec "{Path(sys.executable).as_posix()}" "$@"\n',
        )

        result = _run(worktree, "--no-build", shims=shims)

        assert result.returncode == 1
        assert result.stderr.splitlines() == [
            "AUDIT FAIL: could not read and list every tracked file",
            "Public release audit FAILED with 1 finding(s).",
        ]

    def test_a_list_of_files_cut_short_is_not_a_shorter_list(self, tmp_path):
        """The scans take the names of the files to open from a list.

        To the loop that reads it, a list that stops before its end looks
        exactly like one that has ended: the loop finishes, and whatever
        it had not got to is never opened. Nothing said so. Here the list
        of text files loses the mark that ends its last name, and that
        name is the file with the credential in it.
        """
        worktree = _worktree(tmp_path)
        _track(worktree, "a.txt", b"ordinary\n")
        _track(worktree, "z.txt", CREDENTIAL_LINE.encode())
        cut = tmp_path / "cut.py"
        cut.write_text(
            "import sys\n"
            "with open(sys.argv[1], 'rb') as source:\n"
            "    listed = source.read()\n"
            "assert listed.endswith(b'z.txt\\0')\n"
            "with open(sys.argv[1], 'wb') as sink:\n"
            "    sink.write(listed[:-1])\n",
            encoding="utf-8",
        )
        python = Path(sys.executable).as_posix()
        shims = _shims(
            tmp_path,
            python='case "$1" in */classify.py)\n'
            f'    "{python}" "$@" || exit\n'
            f'    exec "{python}" "{cut.as_posix()}" "$3.text" ;;\n'
            "esac\n"
            f'exec "{python}" "$@"\n',
        )

        result = _run(worktree, "--no-build", shims=shims)

        assert result.returncode == 1
        assert (
            "AUDIT FAIL: could not read the list of files to scan for: "
            "credential-shaped string in tracked files"
        ) in result.stderr.splitlines()
        assert PASSED not in result.stdout

    def test_a_name_that_is_not_text_is_still_read(self, tmp_path):
        """A file name is bytes, and need not be valid in any encoding.

        Writing such a name into a list as text stopped the program that
        sorts the files, half way through its lists.

        Only where there can be such a file. Some file systems keep names
        as Unicode and will not take this one; what the audit makes of the
        name without the file is the next test, which runs everywhere.
        """
        worktree = _worktree(tmp_path)
        _track(worktree, "plain.txt", CREDENTIAL_LINE.encode())
        name = b"caf\xe9-" + CREDENTIAL.encode() + b".txt"
        if not _named_in_bytes(worktree, name, b"ordinary\n"):
            pytest.skip("this file system has no file of that name")
        subprocess.run(
            [b"git", b"add", b"--", name], cwd=worktree, check=True,
            capture_output=True,
        )

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        assert "Traceback" not in result.stderr
        lines = result.stderr.splitlines()
        assert "AUDIT FAIL: credential-shaped string in a tracked name" in lines
        assert "AUDIT FAIL: credential-shaped string in tracked files" in lines
        assert "     plain.txt:1" in lines
        assert "could not read" not in result.stderr
        assert CREDENTIAL not in _printed(result)

    def test_a_name_with_no_file_to_read_fails_in_so_many_words(self, tmp_path):
        """git can list a name there is no file for, or can be none for.

        It is in the index, so it is in the repository that gets pushed,
        and it cannot be opened here to be read. That is a finding. It
        used to be a traceback, with the scans after it running over
        whatever lists had been written by then.

        The name is put straight into the index, so this asks nothing of
        the file system and runs on all of them. On Windows the first
        entry cannot even be named, and is given by its position.
        Elsewhere it is a file that is not there, like the second, and
        the complaint about such a file has its name in it.

        Each name here is a credential with something before it that the
        stream the complaint is written to might have no way to write:
        a byte that is not text, and a letter no Windows code page has.
        Either used to be spelled out as a backslash, a letter and some
        hex digits, which ran on into the credential and made of it a
        longer word that is not one. The complaint was let through,
        credential and all.
        """
        worktree = _worktree(tmp_path)
        _track(worktree, "plain.txt", CREDENTIAL_LINE.encode())
        blob = subprocess.run(
            ["git", "hash-object", "-w", "plain.txt"],
            cwd=worktree, check=True, capture_output=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "update-index", "--index-info"],
            cwd=worktree, check=True, capture_output=True,
            input=b"".join(
                b"100644 " + blob + b"\t" + before + CREDENTIAL.encode() + b".txt\n"
                for before in (b"caf\xe9", "\u0141".encode())
            ),
        )

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        assert "Traceback" not in result.stderr
        lines = result.stderr.splitlines()
        failed = lines.index("AUDIT FAIL: could not read and list every tracked file")
        first = (
            "     entry 1 has a name that cannot be read here" if os.name == "nt"
            else NOT_SHOWN
        )
        assert lines[failed - 2:failed] == [first, NOT_SHOWN]
        named = lines.index("AUDIT FAIL: credential-shaped string in a tracked name")
        # git lists plain.txt between the two.
        assert lines[named - 1].startswith("     tracked name 3 ")
        assert lines[named - 2].startswith("     tracked name 1 ") == (os.name != "nt")
        # The files that can be read still are.
        assert "     plain.txt:1" in lines
        assert CREDENTIAL not in _printed(result)

    @POSIX_NAMES
    def test_a_line_break_in_a_name_does_not_shift_the_names_after_it(
        self, tmp_path,
    ):
        """Names are reported by their position in git's own listing.

        A name with a line break in it took two lines of the audit's list,
        so every name after it was reported one place too far down.
        """
        worktree = _worktree(tmp_path)
        _track(worktree, "a\nb.txt", b"ordinary\n")
        _track(worktree, f"z-{CREDENTIAL}.py", b"ordinary\n")

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        assert (
            "     entry 1 has a line break in its name and cannot be "
            "reported by line"
        ) in lines
        assert "AUDIT FAIL: could not read and list every tracked file" in lines
        assert any(line.startswith("     tracked name 2 ") for line in lines)
        assert CREDENTIAL not in _printed(result)


class TestExceptions:
    """An exception excuses one value, not the line it happens to be on.

    The audit lets a few things through on purpose: an example hostname, a
    placeholder home directory, the commit an action is pinned to, the
    hashes in a lock file. Each used to be tested against the whole
    matching line, so an example hostname excused a real one written
    beside it, and a pinned action excused a password in the comment
    after it. The exception for lock files was also applied to names, so
    a path that merely ended in a lock file's name was excused whatever
    else was in it.
    """

    def test_a_value_beside_an_excused_one_is_still_found(self, tmp_path):
        worktree = _worktree(tmp_path)
        _track(
            worktree, "hosts.md",
            f"see moodle.example.edu and {HOSTNAME} for details\n".encode(),
        )
        _track(
            worktree, "paths.md",
            f"/home/user/project or {HOME}project\n".encode(),
        )
        _track(
            worktree, "ci.yml",
            (
                f"      - uses: actions/checkout@{PIN}  # {PASSWORD}\n"
                # Straight after the pin, with one space between them.
                f"      - uses: actions/checkout@{PIN} {CREDENTIAL}\n"
                # A longer run of hex after the @ is not a commit.
                f"      - uses: actions/checkout@{PIN}{CREDENTIAL}\n"
            ).encode(),
        )
        _track(
            worktree, "uv.lock",
            (TOKEN_LINE + f'hash = "sha256:{CREDENTIAL * 2}"\n').encode(),
        )
        _track(worktree, f"vendor/{CREDENTIAL}/uv.lock", b"ordinary\n")

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        for label, places in [
            ("non-example Moodle hostname in tracked files", ["hosts.md:1"]),
            ("local absolute path in tracked files", ["paths.md:1"]),
            (
                "credential-shaped string in tracked files",
                ["ci.yml:1", "ci.yml:2", "ci.yml:3", "uv.lock:1"],
            ),
        ]:
            start = lines.index(f"AUDIT FAIL: {label}")
            found = lines[start - len(places):start]
            assert found == [f"     {place}" for place in places]
        assert "AUDIT FAIL: credential-shaped string in a tracked name" in lines
        assert PASSED not in result.stdout

    def test_the_excused_values_are_still_excused(self, tmp_path):
        """The other side: on their own, none of them is a finding."""
        worktree = _worktree(tmp_path)
        _track(worktree, "hosts.md", b"see moodle.example.edu for details\n")
        _track(worktree, "paths.md", b"/home/user/project and /Users/user/x\n")
        _track(
            worktree, "ci.yml",
            f"      - uses: actions/checkout@{PIN}  # v7\n".encode(),
        )
        _track(
            worktree, "uv.lock", f'hash = "sha256:{CREDENTIAL * 2}"\n'.encode(),
        )

        result = _run(worktree, "--no-build")

        assert result.returncode == 0, result.stderr
        assert PASSED in result.stdout


class TestBinaryFiles:
    """Files carrying a NUL byte are scanned, with a narrower pattern set.

    ``grep -I`` skipped them outright, so anything pasted into one was
    never seen. Scanning every byte with every pattern is the other
    extreme: the licence and distribution patterns look for ordinary
    English, which a blob can carry innocently, and a false positive here
    is a release that cannot ship. Both halves of that trade-off are
    asserted -- the leak shapes are caught (among the findings checked in
    TestFindingsDoNotRepeatWhatTheyFound), and an innocent blob passes.
    """

    def test_an_innocent_tracked_binary_file_still_passes(self, tmp_path):
        """No false positive, and the file is named rather than skipped.

        The payloads carry both phrases the prose patterns look for. That
        is the point: those patterns are deliberately not applied to
        opaque bytes, and a fixture of harmless filler would pass whether
        or not that stayed true. This fails the moment someone widens the
        binary scan to the full set -- or widens it for a file that only
        opens like wide text: the second file has a byte-order mark and
        one byte too many, so it is scanned for the leak shapes as far as
        it decodes, and for nothing else.
        """
        worktree = _worktree(tmp_path)
        _track(worktree, "screenshot.bin", _binary(PROSE))
        _track(
            worktree, "marked.bin",
            b"\xff\xfe" + PROSE.encode("utf-16-le") + b"\x0a",
        )

        result = _run(worktree, "--no-build")

        assert result.returncode == 0, result.stderr
        assert PASSED in result.stdout
        lines = result.stdout.splitlines()
        listed = lines.index("-- read as binary in tracked files (leak shapes only):")
        assert lines[listed + 1:listed + 3] == [
            "     marked.bin", "     screenshot.bin",
        ]
        assert (
            "     marked.bin (utf-16-le, not cleanly: leak shapes only)" in lines
        )
        assert not any("screenshot.bin (" in line for line in lines)

    def test_the_same_prose_in_a_text_file_is_caught(self, tmp_path):
        """The other side of the split: in text, the prose patterns fire."""
        worktree = _worktree(tmp_path)
        _track(worktree, "notes.md", PROSE.encode())

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        assert "closed licence language in tracked files" in result.stderr
        assert "non-public distribution language in tracked files" in result.stderr


class TestWideEncodings:
    """UTF-16/32 is text that reads as binary, and the gap was total.

    Every second byte of UTF-16 ASCII is a NUL, so such a file was
    classified binary - and then none of the patterns could match, because
    a byte none of them accept sat between every two characters of the
    credential. This is not exotic on this project's own platform:
    PowerShell redirection writes UTF-16 by default.
    """

    def test_a_credential_survives_every_encoding(self, tmp_path):
        """Decoded wide text is text, so it is held to the full set.

        That is what separates it from the binary path, where the two
        prose patterns are deliberately not applied.
        """
        worktree = _worktree(tmp_path)
        for codec in WIDE:
            _track(worktree, f"notes-{codec}.txt", CREDENTIAL_LINE.encode(codec))
        _track(worktree, "licence.txt", PROSE.encode("utf-16"))

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        assert (
            "AUDIT FAIL: credential-shaped string in a wide-encoded tracked file"
            in lines
        )
        assert (
            "AUDIT FAIL: closed licence language in a wide-encoded tracked file"
            in lines
        )
        assert "     licence.txt:1" in lines
        assert "-- decoded as wide text and scanned in tracked files:" \
            in result.stdout.splitlines()
        for codec in WIDE:
            assert f"     notes-{codec}.txt:1" in lines
            assert f"notes-{codec}.txt (" in result.stdout
        assert CREDENTIAL not in _printed(result)
        assert PASSED not in result.stdout

    def test_wide_text_that_is_not_quite_right_is_still_scanned(self, tmp_path):
        """Deciding a file is prose is strict; looking for a token is not.

        A wide file with one byte too many does not decode, and one with
        too much in it that is not printable is not taken for text. Either
        way it used to be scanned only as bytes, where a NUL sits between
        every two characters of anything written in it.
        """
        worktree = _worktree(tmp_path)
        # Marked, and cut off mid-character. The letter after the token is
        # one whose own bytes read as an ASCII letter, so taking the NULs
        # out does not uncover this one: it has to be decoded.
        _track(
            worktree, "marked.txt",
            b"\xff\xfe" + (CREDENTIAL + "\u0141\n").encode("utf-16-le") + b"\x0a",
        )
        # Marked, whole, and mostly control characters.
        _track(
            worktree, "noisy.txt",
            b"\xff\xfe" + (CREDENTIAL_LINE + "\x01" * 60).encode("utf-16-le"),
        )
        # No mark and an odd length: nothing says what this is.
        _track(
            worktree, "unmarked.txt", CREDENTIAL_LINE.encode("utf-16-le") + b"\x0a",
        )

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        decoded = lines.index(
            "AUDIT FAIL: credential-shaped string in a wide-encoded tracked file"
        )
        assert lines[decoded - 2:decoded] == ["     marked.txt:1", "     noisy.txt:1"]
        stripped = lines.index(
            "AUDIT FAIL: credential-shaped string in a tracked binary file, "
            "read without its NUL bytes"
        )
        assert lines[stripped - 2:stripped] == ["     noisy.txt", "     unmarked.txt"]
        assert "     marked.txt" not in lines
        assert CREDENTIAL not in _printed(result)
        assert PASSED not in result.stdout


class TestNamesAndLinks:
    """A path is content too, and a link is only ever its target.

    Names were matched against the private-file list and nothing else, so
    a secret used as a file name went in unnoticed. Links were opened
    through to whatever they pointed at, which scans some other file and
    leaves unexamined the one string git and an archive actually carry.
    """

    @pytest.mark.skipif(not SYMLINKS, reason="cannot create symbolic links here")
    def test_a_tracked_link_is_read_as_a_name_and_as_a_target(self, tmp_path):
        """The link text is what git stores, so it is what must be read.

        The file the first link points at is really there, with nothing
        in it worth finding: following the link reads that, and reports
        the repository clean. The second link has a name that must not be
        tracked. Its name and target used to be scanned as one string,
        "name -> target", and a name with something written after it no
        longer ends the way the rule for names expects.
        """
        worktree = _worktree(tmp_path)
        (worktree / f"{CREDENTIAL}.txt").write_bytes(b"harmless\n")
        _track(worktree, "settings", b"harmless\n")
        os.symlink(f"{CREDENTIAL}.txt", worktree / "alias.txt")
        os.symlink("settings", worktree / ".env")
        subprocess.run(
            ["git", "add", "--", "alias.txt", ".env"],
            cwd=worktree, check=True, capture_output=True,
        )

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        target = lines.index(
            "AUDIT FAIL: credential-shaped string in a tracked link target"
        )
        assert lines[target - 1] == (
            "     the target of a tracked link (not shown: the target is the match)"
        )
        named = lines.index("AUDIT FAIL: private/local file tracked in git")
        assert lines[named - 1] == "     .env"
        # Shown in the list of links, except the one whose target is the
        # match.
        assert "     .env -> settings" in result.stdout.splitlines()
        assert "alias.txt -> " not in _printed(result)
        assert CREDENTIAL not in _printed(result)
        assert PASSED not in result.stdout


class TestFindingsDoNotRepeatWhatTheyFound:
    """A finding says where and which pattern, never what the text was.

    The patterns look for a credential, a hostname and a home directory,
    so the matched text is the thing that must not be published -- and the
    audit's output is a CI log on a public repository. It used to print
    the matching line, the matching bytes and the matching name, which
    leaks the secret in the act of catching it.

    Each test plants the same credential everywhere one kind of scan
    looks, because the property is about the whole of what a run prints:
    one place that still echoes it is enough to publish it.
    """

    def test_tracked_findings_give_the_place_and_not_the_secret(self, tmp_path):
        worktree = _worktree(tmp_path)
        _track(
            worktree, "notes.txt",
            f"an ordinary line\nLEFTWORDS {CREDENTIAL_LINE.strip()} RIGHTWORDS\n"
            .encode(),
        )
        _track(worktree, "blob.bin", _binary(CREDENTIAL_LINE))
        # As a name: of a file, of one that cannot be read (so the name
        # is in an error message), and of one whose name is refused for
        # its ending (so it is in a list of names).
        _track(worktree, f"{CREDENTIAL}.py", b"nothing to see here\n")
        _track(worktree, f"{CREDENTIAL}.txt", b"ordinary\n").unlink()
        _track(worktree, f"{CREDENTIAL}.secret", b"ordinary\n")
        # And a file that cannot be read whose name is nothing special.
        _track(worktree, "vanished.txt", b"ordinary\n").unlink()

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        for label, above in [
            ("credential-shaped string in tracked files", ["     notes.txt:2"]),
            ("credential-shaped string in a tracked binary file", ["     blob.bin"]),
            # git lists blob.bin first and then the three named for the
            # credential, so they are names 2, 3 and 4.
            (
                "credential-shaped string in a tracked name",
                [
                    f"     tracked name {place} (not shown: the name is the "
                    f"match; see it with: git ls-files | sed -n '{place}p')"
                    for place in (2, 3, 4)
                ],
            ),
            # Each of the two lists of names withholds its own line: one
            # line that is not shown must not be able to stand for both.
            (
                "could not read and list every tracked file",
                [NOT_SHOWN, "     cannot read vanished.txt: not a regular file"],
            ),
            ("private/local file tracked in git", [NOT_SHOWN]),
        ]:
            at = lines.index(f"AUDIT FAIL: {label}")
            assert lines[at - len(above):at] == above
        assert CREDENTIAL not in _printed(result)
        # Nor the rest of the line it sat on.
        assert "RIGHTWORDS" not in _printed(result)
        assert PASSED not in result.stdout

    def test_artifact_findings_give_the_place_and_not_the_secret(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist_of(
            dist,
            _member(*PKG_INFO),
            _member("demo-1.0/notes.txt", CREDENTIAL_LINE.encode()),
            # A directory is never unpacked as a file, so its name has to
            # be read from the archive's own list.
            _member(f"demo-1.0/{CREDENTIAL}", kind=tarfile.DIRTYPE),
        )
        _wheel_of(
            dist,
            INIT_PY,
            ("demo/blob.bin", _binary(CREDENTIAL_LINE), None),
            ("demo/wide.txt", CREDENTIAL_LINE.encode("utf-16"), None),
            (f"demo/{CREDENTIAL}.py", b"nothing to see here\n", None),
        )

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        # The place is relative to the archive, not a path into the
        # temporary directory it was unpacked in.
        for label, place in [
            (
                "credential-shaped string in built artifact",
                "     sdist/demo-1.0/notes.txt:1",
            ),
            (
                "credential-shaped string in a binary file inside the built "
                "artifact",
                "     wheel/demo/blob.bin",
            ),
            (
                "credential-shaped string in a wide-encoded file inside the "
                "built artifact",
                "     wheel/demo/wide.txt:1",
            ),
            (
                "credential-shaped string in a name inside the built artifact",
                "     a name inside the sdist (not shown: the name is the match)",
            ),
            (
                "credential-shaped string in a name inside the built artifact",
                "     a name inside the wheel (not shown: the name is the match)",
            ),
        ]:
            assert f"AUDIT FAIL: {label}" in lines
            assert place in lines
        assert CREDENTIAL not in _printed(result)
        assert PASSED not in result.stdout

    def test_what_is_beside_a_secret_in_a_name_does_not_get_it_printed(
        self, tmp_path,
    ):
        """A line is checked as the bytes that will be printed, no others.

        Two ways the check and the printing came apart, both in names
        taken from an archive.

        A byte that is not valid text was written out as an escape: a
        backslash, a letter and four hex digits. Written straight before
        a credential, those ran on into it and made one longer word that
        is not a credential, so the name was not a finding and any line
        it was printed on was let through.

        And a NUL byte in the middle of a credential keeps the search
        from seeing one, while the loop that prints the line drops the
        NUL and puts the two halves back together.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        beside = "caf\udce9" + CREDENTIAL
        halved = CREDENTIAL[:16] + "\0" + CREDENTIAL[16:]
        # The account and group that built the archive are names too, and
        # an extended header can say anything at all for them.
        built = _member(*PKG_INFO)
        built[0].uname = beside
        built[0].pax_headers = {"gname": halved}
        folder = _member(f"demo-1.0/{beside}", kind=tarfile.DIRTYPE)
        folder[0].pax_headers = {"uname": "two\rlines"}
        _sdist_of(dist, built, folder)
        _wheel_from(
            dist,
            _zip([INIT, (f"demo/{halved}.py", b"harmless\n", {"comment": b"noted"})]),
        )

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert CREDENTIAL not in _printed(result)
        lines = result.stderr.splitlines()
        # Each archive has one complaint with the name in it: about the
        # folder in the sdist, and about the wheel entry and its comment.
        refused = lines.index(REFUSED_SDIST)
        assert NOT_SHOWN in lines[:refused]
        assert lines[refused + 1:lines.index(REFUSED_WHEEL)] == [
            NOT_SHOWN, "     a member whose name holds a NUL or a line break",
        ]
        named = lines.index(
            "AUDIT FAIL: credential-shaped string in a name inside the built artifact"
        )
        assert lines[named - 1] == (
            "     a name inside the sdist (not shown: the name is the match)"
        )
        shown = result.stdout.splitlines()
        owners = shown.index(
            "-- account names recorded in the sdist's tar headers, and "
            "published with it:"
        )
        assert shown[owners + 1:owners + 4] == [
            NOT_SHOWN,
            f"     {CREDENTIAL[:16]}?{CREDENTIAL[16:]}",
            "     two?lines",
        ]

    def test_a_name_in_dist_that_holds_a_secret_is_not_printed(self, tmp_path):
        """Not as a leftover, and not as the distribution itself.

        The names of the two distributions are published as they are, and
        printed beside their digests, so they are checked before either.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist)
        (dist / f"{CREDENTIAL}.zip").write_bytes(b"not an archive\n")

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "expected exactly one sdist and one wheel" in result.stderr
        assert NOT_SHOWN in result.stderr.splitlines()
        assert CREDENTIAL not in _printed(result)

        (dist / f"{CREDENTIAL}.zip").unlink()
        (dist / "demo-1.0.tar.gz").rename(dist / f"demo-{CREDENTIAL}.tar.gz")

        result = _run(worktree, "--dist-only", "--manifest", "digests.txt")

        assert result.returncode == 1
        assert (
            "AUDIT FAIL: a distribution's own file name holds one of the "
            "shapes being scanned for (not shown)"
        ) in result.stderr.splitlines()
        assert CREDENTIAL not in _printed(result)
        assert not (worktree / "digests.txt").exists()

    def test_nothing_is_shown_if_it_cannot_be_checked_first(self, tmp_path):
        """A name is printed only after it has been looked at.

        Part of the look was a pipeline whose failure nothing noticed.
        When it failed, no line was marked as holding anything, and every
        line was printed as it stood. So first the tool the lines are
        taken in through is broken, then the search itself, and either
        way nothing at all may be shown.

        Nor if the search worked and its answer could not be read back.
        The list of lines to withhold is read by a loop, and a loop that
        reads nothing, or stops early, leaves every line it did not hear
        about looking safe. So the search says it found something and
        its list is empty; then its list comes back as one line with no
        end, the last thing a reading that stopped early would see.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist)
        (dist / f"{CREDENTIAL}.zip").write_bytes(b"not an archive\n")
        unchecked = (
            "     (not shown: these lines could not be checked for what they hold)"
        )

        result = _run(
            worktree, "--dist-only",
            shims=_shims(
                tmp_path / "one",
                tr='case "$*" in "-d \\\\0") exit 1 ;; esac\n'
                'exec /usr/bin/tr "$@"\n',
            ),
        )

        assert result.returncode == 1
        assert "expected exactly one sdist and one wheel" in result.stderr
        assert CREDENTIAL not in _printed(result)
        assert unchecked in result.stderr.splitlines()
        assert NOT_SHOWN not in result.stderr.splitlines()

        result = _run(
            worktree, "--dist-only",
            shims=_shims(
                tmp_path / "two",
                grep='case "$*" in *show.in*) exit 2 ;; esac\n'
                'exec /usr/bin/grep "$@"\n',
            ),
        )

        assert result.returncode == 1
        assert CREDENTIAL not in _printed(result)
        assert unchecked in result.stderr.splitlines()
        assert NOT_SHOWN not in result.stderr.splitlines()

        for name, answer in [
            ("three", '/usr/bin/grep "$@" > /dev/null; exit'),
            ("four", '/usr/bin/grep "$@" | /usr/bin/tr -d "\\n"; exit 0'),
        ]:
            result = _run(
                worktree, "--dist-only",
                shims=_shims(
                    tmp_path / name,
                    grep=f'case "$*" in *show.in*) {answer} ;; esac\n'
                    'exec /usr/bin/grep "$@"\n',
                ),
            )

            assert result.returncode == 1, name
            assert CREDENTIAL not in _printed(result), name
            assert unchecked in result.stderr.splitlines(), name

    @POSIX_NAMES
    def test_a_colon_in_the_file_name_does_not_let_the_line_through(
        self, tmp_path,
    ):
        """grep prints file:line:text, and a colon in the name blurs that.

        A line that will not come apart cleanly is counted and not shown;
        printing it whole would print the text after the name.
        """
        worktree = _worktree(tmp_path)
        _track(worktree, "odd:name.txt", CREDENTIAL_LINE.encode())

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        assert "credential-shaped string in tracked files" in result.stderr
        assert "(and 1 more, in a file whose name" in result.stderr
        assert CREDENTIAL not in _printed(result)


class TestBytesBesideACredential:
    """What sits next to a token must not decide whether it is found.

    The scans are over bytes. Under a UTF-8 locale grep would not match
    beside a byte that is not valid UTF-8, and a word boundary next to a
    byte above 0x7f meant different things to different grep builds, so
    a token in curly quotes or straight after an accented letter went
    unseen on some machines and not others.
    """

    NEIGHBOURS = {
        "curly-quotes.md": ("see \u201c" + CREDENTIAL + "\u201d here\n").encode(),
        "accented.md": ("caf\u00e9" + CREDENTIAL + "\u00e9\n").encode(),
        "invalid-utf-8.md": b"\xff" + CREDENTIAL.encode() + b"\xfe\n",
        "latin-1.md": ("caf\u00e9" + CREDENTIAL + "\u00e9\n").encode("latin-1"),
    }

    @pytest.mark.parametrize("locale", [None, "C.UTF-8", "en_US.UTF-8"])
    def test_a_token_touching_other_bytes_is_still_caught(self, tmp_path, locale):
        """Whatever the caller's locale is, the script scans in its own."""
        worktree = _worktree(tmp_path)
        for name, payload in self.NEIGHBOURS.items():
            _track(worktree, name, payload)

        result = _run(
            worktree, "--no-build",
            env={"LC_ALL": locale, "LANG": locale} if locale else None,
        )

        assert result.returncode == 1
        assert "credential-shaped string in tracked files" in result.stderr
        for name in self.NEIGHBOURS:
            assert f"     {name}:1" in result.stderr.splitlines()

    def test_a_hex_run_inside_a_longer_word_is_still_not_a_token(self, tmp_path):
        """The ends are ASCII word boundaries, exactly as they were.

        Thirty-two hex characters at the start, the end or the middle of
        a longer identifier are not a token, and flagging them would stop
        a release over nothing. Each line has an ordinary edge on one
        side -- the start or the end of the line -- so that the other
        side is the only thing keeping it from matching.
        """
        worktree = _worktree(tmp_path)
        _track(
            worktree, "notes.md",
            "".join(
                f"{before}{CREDENTIAL}{after}\n"
                for before, after in [("Z", ""), ("", "Z"), ("_", ""), ("", "_")]
            ).encode(),
        )

        result = _run(worktree, "--no-build")

        assert result.returncode == 0, result.stderr
        assert PASSED in result.stdout


class TestWhatAnArchiveMayHold:
    """The member list is read, and judged, before anything is unpacked.

    A distribution holds regular files, once each, under relative paths.
    Anything else is a member the scans would not read, and how it used to
    come out depended on what did the unpacking: one tar recreated a link,
    another copied the link's target in its place or stopped because the
    target was missing, and unpacking a wheel turned a link entry into an
    ordinary file. The list says the same thing on every platform.
    """

    def test_sdist_members_that_are_not_files_are_refused(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        odd = {
            "link-to-nothing": (
                tarfile.SYMTYPE, f"/opt/{CREDENTIAL}/secret", "a symbolic link",
            ),
            # A link whose target is right there. Where links need a
            # privilege, tar copied the target in its place, and nothing
            # on disk said the member had ever been a link.
            "link-to-a-sibling": (tarfile.SYMTYPE, "PKG-INFO", "a symbolic link"),
            "hard-link": (tarfile.LNKTYPE, "demo-1.0/PKG-INFO", "a hard link"),
            "fifo": (tarfile.FIFOTYPE, "", "a FIFO"),
            "character-device": (tarfile.CHRTYPE, "", "a character device"),
            "block-device": (tarfile.BLKTYPE, "", "a block device"),
            # Its body is a map of where the bytes go, not the bytes.
            "sparse": (tarfile.GNUTYPE_SPARSE, "", "a sparse file"),
        }
        _sdist_of(
            dist,
            _member(*PKG_INFO),
            *(
                _member(f"demo-1.0/{name}", kind=kind, linkname=target)
                for name, (kind, target, _) in odd.items()
            ),
            # And one whose own name is the secret.
            _member(f"demo-1.0/{CREDENTIAL}", kind=tarfile.SYMTYPE, linkname="x"),
        )
        _wheel(dist)

        result = _run(worktree, "--dist-only", "--manifest", "digests.txt")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        for name, (_, _, what) in odd.items():
            assert f"     demo-1.0/{name}: {what}, not a plain file" in lines
        assert REFUSED_SDIST in lines
        # A link's target is never printed, and a member's name is shown
        # as carefully as any other name.
        assert NOT_SHOWN in lines
        assert CREDENTIAL not in _printed(result)
        assert not (worktree / "digests.txt").exists()
        assert PASSED not in result.stdout

    def test_nothing_is_unpacked_from_an_archive_that_is_refused(self, tmp_path):
        """Not the members that are fine, and not before the refusal.

        The file beside the link holds a credential. Had anything been
        written out before the list was judged, that file would be on
        disk, and the scan of what was unpacked would report it.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist_of(
            dist,
            _member(*PKG_INFO),
            _member("demo-1.0/notes.txt", CREDENTIAL_LINE.encode()),
            _member("demo-1.0/alias", kind=tarfile.SYMTYPE, linkname="notes.txt"),
        )
        _wheel(dist)

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert result.stderr.splitlines() == [
            "     demo-1.0/alias: a symbolic link, not a plain file",
            REFUSED_SDIST,
            "Public release audit FAILED with 1 finding(s).",
        ]

    def test_wheel_members_that_are_not_files_are_refused(self, tmp_path):
        """Unpacking a wheel wrote a link entry out as an ordinary file.

        The file held the target's path as its text, so nothing on disk
        said it had ever been a link and the audit passed. A directory
        entry that carries bytes is the same kind of member: unpacking
        makes the directory and throws the bytes away.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        odd = {
            "link": (stat.S_IFLNK | 0o777, "a symbolic link"),
            "fifo": (stat.S_IFIFO | 0o644, "a FIFO"),
            "character-device": (stat.S_IFCHR | 0o644, "a character device"),
        }
        _wheel_of(
            dist,
            INIT_PY,
            *((f"demo/{name}", b"__init__.py", mode) for name, (mode, _) in odd.items()),
            ("demo/data/", CREDENTIAL_LINE.encode(), None),
        )

        result = _run(worktree, "--dist-only", "--manifest", "digests.txt")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        for name, (_, what) in odd.items():
            assert f"     demo/{name}: {what}, not a plain file" in lines
        assert "     demo/data/: a directory entry that carries data" in lines
        assert REFUSED_WHEEL in lines
        assert CREDENTIAL not in _printed(result)
        assert not (worktree / "digests.txt").exists()
        assert PASSED not in result.stdout

    def test_a_name_listed_twice_is_refused(self, tmp_path):
        """The later member overwrites the earlier, which is never scanned.

        So the credential goes in the first of each pair and the second
        is harmless: unpacked the old way, only the harmless one was left
        on disk -- for the names that differ in case, on any file system
        that ignores it.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        pairs = [("notes.txt", "notes.txt"), ("Readme.txt", "readme.txt")]
        _sdist_of(
            dist,
            _member(*PKG_INFO),
            *(
                _member(f"demo-1.0/{name}", data)
                for first, second in pairs
                for name, data in [
                    (first, CREDENTIAL_LINE.encode()), (second, b"harmless\n"),
                ]
            ),
        )
        _wheel_of(
            dist,
            INIT_PY,
            *(
                (f"demo/{name}", data, None)
                for first, second in pairs
                for name, data in [
                    (first, CREDENTIAL_LINE.encode()), (second, b"harmless\n"),
                ]
            ),
        )

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        for where in ("demo-1.0", "demo"):
            assert f"     {where}/notes.txt: listed more than once" in lines
            assert (
                f"     {where}/readme.txt: the same name as another member "
                "but for letter case"
            ) in lines
        assert REFUSED_SDIST in lines
        assert REFUSED_WHEEL in lines
        assert CREDENTIAL not in _printed(result)
        assert PASSED not in result.stdout

    def test_a_name_that_is_not_a_path_inside_the_archive_is_refused(
        self, tmp_path,
    ):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        leaving = {
            "/srv/notes.txt": "an absolute path",
            "D:/notes.txt": "an absolute path",
            # The same two again, behind a part that means "here".
            "./D:/aside.txt": "an absolute path",
            "demo/../../notes.txt": "a path that climbs out with ..",
            "demo\\..\\..\\aside.txt": "a path that climbs out with ..",
        }
        _sdist_of(
            dist,
            _member(*PKG_INFO),
            *(_member(name, b"harmless\n") for name in leaving),
            # What is read back for a directory called "/" is no name.
            _member("/", kind=tarfile.DIRTYPE),
            _member("demo-1.0/two\nlines.txt", b"harmless\n"),
        )
        # The part of this name after the NUL is dropped by whatever
        # unpacks it, and published all the same.
        hidden = ("demo/a.py\0" + CREDENTIAL, b"harmless\n", {})
        _wheel_from(
            dist, _zip([INIT, *((name, b"harmless\n", {}) for name in leaving), hidden]),
        )

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        for name, complaint in leaving.items():
            # Once for each archive.
            assert lines.count(f"     {name}: {complaint}") == 2, (name, lines)
        assert "     a member with no name at all" in lines
        assert lines.count("     a member whose name holds a NUL or a line break") == 2
        assert REFUSED_SDIST in lines
        assert REFUSED_WHEEL in lines
        assert CREDENTIAL not in _printed(result)
        assert PASSED not in result.stdout

    def test_the_archive_root_listed_as_a_directory_is_not_a_problem(
        self, tmp_path,
    ):
        """`tar -C dir .` lists "./" first, and that is an ordinary archive."""
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist_of(
            dist,
            _member("./", kind=tarfile.DIRTYPE),
            _member("./demo-1.0", kind=tarfile.DIRTYPE),
            _member("./demo-1.0/PKG-INFO", b"Name: demo\n"),
        )
        _wheel(dist)

        result = _run(worktree, "--dist-only")

        assert result.returncode == 0, result.stderr
        assert PASSED in result.stdout

    def test_a_member_that_cannot_be_read_back_by_name_fails(self, tmp_path):
        """What the scans read is the disk, so a member has to be on it.

        A colon in a name is an ordinary character on one file system and
        the start of a hidden stream on another, where the bytes would be
        written and then be nowhere a directory listing shows. Either the
        member is unpacked and its credential is found, or it did not
        arrive under its own name and that is the finding; what must not
        happen is a pass.

        Which of the two happens is fixed by the platform, so each is
        asserted where it happens. Nothing that gets past the checks on
        the member list fails to arrive on a file system that keeps names
        as it is given them, so there the comparison has nothing to say.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel_of(
            dist, INIT_PY, ("demo/notes.txt:aside", CREDENTIAL_LINE.encode(), None),
        )

        result = _run(worktree, "--dist-only", "--manifest", "digests.txt")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        if os.name == "nt":
            assert (
                "     what is on disk is not what the archive lists: 1 "
                "member(s) did not arrive under their own names and 1 "
                "file(s) are there unlisted"
            ) in lines
            assert REFUSED_WHEEL in lines
        else:
            assert "AUDIT FAIL: credential-shaped string in built artifact" in lines
            assert REFUSED_WHEEL not in lines
        assert not (worktree / "digests.txt").exists()
        assert CREDENTIAL not in _printed(result)
        assert PASSED not in result.stdout

    def test_a_member_that_never_arrives_fails_on_any_file_system(self, tmp_path):
        """The disk is compared with the list everywhere, not only on Windows.

        Where names are kept as given, nothing that passes the checks on
        the member list fails to arrive, so a member's bytes are sent
        nowhere here as it is written, the way a file system that maps one
        name onto another would send them somewhere else. That member is
        the one with the credential in it: without the comparison it is
        never read, and the run passes.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel_of(dist, INIT_PY, ("demo/lost.py", CREDENTIAL_LINE.encode(), None))
        lose = tmp_path / "lose.py"
        lose.write_text(
            "import builtins, os, runpy, sys\n"
            "opened = builtins.open\n"
            "def lose(file, mode='r', *args, **kwargs):\n"
            "    if mode == 'xb' and os.path.basename(file) == 'lost.py':\n"
            "        return opened(os.devnull, 'wb')\n"
            "    return opened(file, mode, *args, **kwargs)\n"
            "builtins.open = lose\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n",
            encoding="utf-8",
        )
        python = Path(sys.executable).as_posix()
        shims = _shims(
            tmp_path,
            python='case "$1" in */unpack.py)\n'
            f'    exec "{python}" "{lose.as_posix()}" "$@" ;;\n'
            "esac\n"
            f'exec "{python}" "$@"\n',
        )

        result = _run(
            worktree, "--dist-only", "--manifest", "digests.txt", shims=shims,
        )

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        assert lines[lines.index(REFUSED_WHEEL) - 1] == (
            "     what is on disk is not what the archive lists: 1 "
            "member(s) did not arrive under their own names and 0 "
            "file(s) are there unlisted"
        )
        assert not (worktree / "digests.txt").exists()
        assert PASSED not in result.stdout


def _second_compressed_stream() -> bytes:
    hidden = _tar(_member("demo-1.0/notes.txt", CREDENTIAL_LINE.encode()))
    return _gzipped(_tar(_member(*PKG_INFO))) + _gzipped(hidden)


def _second_archive_after_the_end() -> bytes:
    hidden = _tar(_member("demo-1.0/notes.txt", CREDENTIAL_LINE.encode()))
    return _gzipped(_tar(_member(*PKG_INFO)) + hidden)


def _gzip_comment() -> bytes:
    raw = _gzipped(_tar(_member(*PKG_INFO)))
    named = raw.index(b"\0", 10) + 1
    return (
        raw[:3] + bytes([raw[3] | 0x10]) + raw[4:named]
        + CREDENTIAL.encode() + b"\0" + raw[named:]
    )


def _damaged_checksum() -> bytes:
    raw = _gzipped(_tar(_member(*PKG_INFO)))
    return raw[:-8] + bytes(byte ^ 0xFF for byte in raw[-8:-4]) + raw[-4:]


# A tar archive ends in two blocks of zeros. One member here is a header
# block and one block of body, so the marker starts 1024 bytes in.
def _no_end_marker() -> bytes:
    return _gzipped(_tar(_member(*PKG_INFO))[:1024])


def _half_an_end_marker() -> bytes:
    return _gzipped(_tar(_member(*PKG_INFO))[:1536])


def _member_longer_than_what_is_left() -> bytes:
    """A header that promises two blocks of body, and one block after it."""
    return _gzipped(_tar(_member("demo-1.0/PKG-INFO", b"Name: demo\n" * 60))[:1024])


def _global_header(where: int) -> bytes:
    """An extended header for every member after it, *where* bytes in.

    It holds a comment, which no build writes. Put before a member, it
    becomes part of that member's own extended header; put after the
    last one, there is no member for it to become part of.
    """
    records = b"21 comment=free text\n"
    note = tarfile.TarInfo("pax_global_header")
    note.type = tarfile.XGLTYPE
    note.size = len(records)
    block = note.tobuf(tarfile.USTAR_FORMAT) + records.ljust(512, b"\0")
    stream = _tar(_member(*PKG_INFO))
    return _gzipped(stream[:where] + block + stream[where:])


class TestBytesThatAreNotAMember:
    """Everything in a distribution is published; only members were read.

    The audit unpacks an archive and scans what lands on disk. Anything
    else in the file -- a second stream after the first, a comment, an
    extension record, bytes between two entries or past the end of one --
    was uploaded without being looked at. A build writes none of those, so
    an archive that has one is refused, and what is left over in an sdist
    once its members' bodies are set aside is scanned as it stands.
    """

    @pytest.mark.parametrize(
        ("build", "said"),
        [
            pytest.param(
                _second_compressed_stream,
                "     bytes follow the one compressed stream an sdist is",
                id="second-compressed-stream",
            ),
            pytest.param(
                _second_archive_after_the_end,
                "     its tar stream does not end where its member list does: "
                "something other than padding follows the last member read",
                id="second-archive-after-the-end-marker",
            ),
            pytest.param(
                _gzip_comment,
                "     its gzip header carries fields a build does not write",
                id="comment-in-the-gzip-header",
            ),
            # The stream reads to its end and only then fails to add up:
            # a reader that stops at the tar's end marker never gets there.
            pytest.param(
                _damaged_checksum, "     not unpacked: error", id="damaged-checksum",
            ),
            # Cut off cleanly after a member, there is nothing left over
            # to object to -- and nothing to say the archive was whole.
            pytest.param(_no_end_marker, NO_END_MARKER, id="no-end-marker"),
            pytest.param(
                _half_an_end_marker, NO_END_MARKER, id="half-an-end-marker",
            ),
            # Cut off inside a member, it is the reader that stops: this
            # one never passed, and is here so that it never does.
            pytest.param(
                _member_longer_than_what_is_left, "     not unpacked: ReadError",
                id="member-longer-than-what-is-left",
            ),
            # A header for the members after it is held to the same few
            # records as a member's own. After the last member the reader
            # stops at it, for want of a member to apply it to.
            pytest.param(
                lambda: _global_header(0),
                "     demo-1.0/PKG-INFO: under an extended header a build does "
                "not write, not a plain file",
                id="global-header-before-a-member",
            ),
            pytest.param(
                lambda: _global_header(1024), "     not unpacked: ReadError",
                id="global-header-after-the-last-member",
            ),
        ],
    )
    def test_an_sdist_is_one_stream_holding_one_archive(self, tmp_path, build, said):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist_from(dist, build())
        _wheel(dist)

        result = _run(worktree, "--dist-only", "--manifest", "digests.txt")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        assert said in lines
        assert (REFUSED_SDIST in lines) != (
            "AUDIT FAIL: could not extract the sdist" in lines
        )
        assert CREDENTIAL not in _printed(result)
        assert not (worktree / "digests.txt").exists()
        assert PASSED not in result.stdout

    def test_an_sdist_member_is_a_plain_file_and_nothing_more(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        noted = _member("demo-1.0/noted.txt", b"harmless\n")
        noted[0].pax_headers = {"comment": "left here by hand"}
        _sdist_of(
            dist,
            _member(*PKG_INFO),
            noted,
            # A directory with a body. The reader does not skip it, takes
            # it for the next header, cannot make sense of it and stops
            # there without a word -- so the member after it is not in
            # the list at all.
            _member("demo-1.0/data", CREDENTIAL_LINE.encode(), kind=tarfile.DIRTYPE),
            _member("demo-1.0/later.txt", CREDENTIAL_LINE.encode()),
        )
        _wheel(dist)

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        refused = lines.index(REFUSED_SDIST)
        assert lines[refused - 3:refused] == [
            "     its tar stream does not end where its member list does: "
            "something other than padding follows the last member read",
            "     demo-1.0/noted.txt: under an extended header a build does "
            "not write, not a plain file",
            "     demo-1.0/data: a directory that carries data, not a plain file",
        ]
        assert CREDENTIAL not in _printed(result)
        assert PASSED not in result.stdout

    def test_what_an_sdist_holds_outside_its_members_is_scanned(self, tmp_path):
        """A plain archive in every respect, so only the scan can object.

        The gzip header names the file that was compressed. A tar header
        has a field for a link's target whatever kind of member it
        describes, and for an ordinary file nothing reads it.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        stream = _tar(
            _member(*PKG_INFO),
            _member("demo-1.0/notes.txt", b"harmless\n", linkname=CREDENTIAL),
        )
        _sdist_from(dist, _gzipped(stream, name=f"{CREDENTIAL}.tar"))
        _wheel(dist)

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert result.stderr.splitlines() == [
            "     sdist.gzip-header",
            "     sdist.tar-outside-members",
            "AUDIT FAIL: credential-shaped string in the sdist's bytes "
            "outside its members",
            "Public release audit FAILED with 1 finding(s).",
        ]
        assert CREDENTIAL not in _printed(result)

    def test_a_wheel_entry_is_exactly_what_its_records_say(self, tmp_path):
        """A reader stops at the size it was told and looks no further."""
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        plain = b"harmless\n"
        honest = {"method": zipfile.ZIP_DEFLATED, "crc": zlib.crc32(plain), "size": 9}
        _wheel_from(
            dist,
            _zip([
                INIT,
                # More in the compressed bytes than the stream that ends
                # inside them.
                (
                    "demo/padded.py",
                    _deflated(plain) + CREDENTIAL_LINE.encode(),
                    honest,
                ),
                # A stream that goes on past the length it declares, with
                # the checksum of all of it: only the length is wrong.
                (
                    "demo/long.py",
                    _deflated(plain + CREDENTIAL_LINE.encode()),
                    {**honest, "crc": zlib.crc32(plain + CREDENTIAL_LINE.encode())},
                ),
                # The length it declares, and a checksum that is not of it.
                (
                    "demo/miscounted.py",
                    _deflated(plain),
                    {**honest, "crc": zlib.crc32(b"something else\n")},
                ),
                ("demo/noted.py", plain, {"comment": CREDENTIAL.encode()}),
                (
                    "demo/extra.py", plain,
                    {"extra": struct.pack("<HH", 0xCAFE, 32) + CREDENTIAL.encode()},
                ),
            ]),
        )

        result = _run(worktree, "--dist-only", "--manifest", "digests.txt")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        # One entry for each way of being wrong, so that no comparison
        # can be taken away with another still catching its entry.
        for name in ("padded", "long", "miscounted"):
            assert (
                f"     demo/{name}.py: its compressed bytes do not end where "
                "its record says"
            ) in lines
        for name in ("noted", "extra"):
            assert (
                f"     demo/{name}.py: its two records disagree, or carry a "
                "comment, an extra field or a flag that a build does not write"
            ) in lines
        assert REFUSED_WHEEL in lines
        assert CREDENTIAL not in _printed(result)
        assert not (worktree / "digests.txt").exists()
        assert PASSED not in result.stdout

    @pytest.mark.parametrize(
        ("build", "said"),
        [
            pytest.param(
                lambda: _zip([INIT], before=CREDENTIAL_LINE.encode()),
                "     demo/__init__.py: it does not start where the entry "
                "before it ends",
                id="before-the-first-entry",
            ),
            pytest.param(
                lambda: _zip(
                    [INIT, ("demo/other.py", b"harmless\n", {})],
                    between=CREDENTIAL_LINE.encode(),
                ),
                "     demo/other.py: it does not start where the entry "
                "before it ends",
                id="between-two-entries",
            ),
            pytest.param(
                lambda: _zip([INIT]) + CREDENTIAL_LINE.encode(),
                "     its directory does not start where the last entry ends, "
                "or something follows the end record",
                id="after-the-end-record",
            ),
            pytest.param(
                lambda: _zip([INIT], comment=CREDENTIAL.encode()),
                "     the archive carries a comment",
                id="archive-comment",
            ),
        ],
    )
    def test_a_wheel_is_its_entries_end_to_end(self, tmp_path, build, said):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel_from(dist, build())

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        assert said in lines
        assert REFUSED_WHEEL in lines
        assert CREDENTIAL not in _printed(result)
        assert PASSED not in result.stdout


class TestUnexpectedArtifactSet:
    """A dist/ that was never cleared holds an earlier version too.

    Scanning "whatever is there" audits that leftover into the release,
    and `twine upload dist/*` on the manual path publishes it.
    """

    def test_anything_other_than_the_expected_pair_fails(self, tmp_path):
        """Counting only *.tar.gz and *.whl leaves the rest invisible.

        Invisible to the count, the digests, the extraction and the
        scans -- but not to `twine upload dist/*`, nor to anything else
        that takes the whole directory. Four kinds of leftover, and the
        count says each one was seen.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist)
        with zipfile.ZipFile(dist / "demo-1.0-extra.zip", "w") as archive:
            archive.writestr("leak.txt", CREDENTIAL_LINE)
        (dist / "demo-1.0-py3.10.egg").write_bytes(b"not a wheel\n")
        (dist / "leftover").mkdir()
        (dist / ".build-notes").write_text("anything at all\n")

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "1 sdist(s) and 1 wheel(s)" in result.stderr
        assert "4 entr(ies) that are neither" in result.stderr
        assert "expected exactly one sdist and one wheel" in result.stderr
        assert PASSED not in result.stdout

    def test_a_dot_named_archive_does_not_stand_in_for_a_real_one(self, tmp_path):
        """It was counted as the distribution and then never opened.

        The count matched a dot-named archive by its ending, and the scan
        looked for its archives with a glob, which skips a name that starts
        with a dot. So this dist/ counted as one sdist and one wheel, both
        were hashed into the manifest, and the audit passed having opened
        neither -- which is why the fixtures carry a credential: nothing
        would have seen it.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(
            dist, ".demo-1.0.tar.gz",
            extra=("demo-1.0/notes.txt", CREDENTIAL_LINE.encode()),
        )
        _wheel(
            dist, ".demo-1.0-py3-none-any.whl",
            extra=("demo/notes.txt", CREDENTIAL_LINE.encode()),
        )

        result = _run(worktree, "--dist-only", "--manifest", "digests.txt")

        assert result.returncode == 1
        assert "0 sdist(s) and 0 wheel(s)" in result.stderr
        assert "2 entr(ies) that are neither" in result.stderr
        assert "expected exactly one sdist and one wheel" in result.stderr
        assert not (worktree / "digests.txt").exists()
        assert PASSED not in result.stdout

    def test_a_second_sdist_fails(self, tmp_path):
        """Beside one wheel, so that the count of wheels has nothing to say.

        With a second wheel as well, the count of sdists could go unasked
        and the run would fail all the same. A second wheel beside one
        sdist is the failing audit among the tests of the manifest.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _sdist(dist, "demo-0.9.tar.gz")
        _wheel(dist)

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "2 sdist(s) and 1 wheel(s)" in result.stderr
        assert "expected exactly one sdist and one wheel" in result.stderr
        assert PASSED not in result.stdout


class TestOtherModes:
    def test_no_build_skips_the_artifact_scan(self, tmp_path):
        """--no-build is not --dist-only: it inspects no artifact at all."""
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _truncate(_sdist(dist))

        result = _run(worktree, "--no-build")

        assert result.returncode == 0, result.stderr
        assert PASSED in result.stdout
        assert "Scanning tracked files" in result.stdout
        assert "sdist and wheel contents" not in result.stdout

    def test_default_mode_rebuilds_instead_of_scanning_what_is_there(
        self, tmp_path,
    ):
        """The default mode still clears dist/ and builds its own.

        There is no project in the work tree, so the build fails — which is
        the point: it proves the default mode reached the build rather than
        auditing the planted files, and that a failed build is a finding.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        sdist, wheel = _sdist(dist), _wheel(dist)

        result = _run(worktree)

        assert result.returncode == 1
        assert "Building artifacts" in result.stdout
        assert "python -m build failed" in result.stderr
        assert not sdist.exists() and not wheel.exists()


def _another_way_in(link: Path, directory: Path) -> bool:
    """Make *link* a second path to *directory*; say whether that worked."""
    try:
        os.symlink(directory, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        return False
    # A junction needs no privilege, and is a second path all the same.
    made = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(directory)],
        capture_output=True,
    )
    return made.returncode == 0


def _ignores_case(directory: Path) -> bool:
    """Does the file system under *directory* take DIST and dist for one name?"""
    probe = directory / "CaseProbe"
    probe.mkdir()
    try:
        return (directory / "caseprobe").exists()
    finally:
        probe.rmdir()


class TestDigestManifest:
    """Digests in a log prove nothing; a manifest is what gets compared.

    The publishing pipeline audits, then installs and runs the test suite
    -- arbitrary code from the tree -- and only then uploads. The manifest
    is what lets the step before the upload check that the bytes it is
    about to publish are the bytes the audit read.
    """

    def test_the_manifest_is_what_sha256sum_would_check(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        sdist, wheel = _sdist(dist), _wheel(dist)

        result = _run(worktree, "--dist-only", "--manifest", "digests.txt")

        assert result.returncode == 0, result.stderr
        assert PASSED in result.stdout
        manifest = worktree / "digests.txt"
        assert manifest.exists()
        raw = manifest.read_bytes()
        # sha256sum reads the line ending as part of the file name, so a
        # CRLF manifest is one it cannot check a single file against.
        assert b"\r\n" not in raw
        assert set(raw.decode().splitlines()) == {
            f"{hashlib.sha256(path.read_bytes()).hexdigest()}  dist/{path.name}"
            for path in (sdist, wheel)
        }

    def test_a_failing_audit_leaves_no_manifest(self, tmp_path):
        """A manifest says these bytes passed. A failed run must not leave one.

        Seeded with an earlier run's file, because "does not write one" is
        not the property that matters. Whatever verifies the manifest next
        reads whatever is at that path, so a stale one that survives a
        failed audit is worse than none at all: it describes bytes that
        are no longer there and still looks authoritative.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist)
        _wheel(dist, "demo-0.9-py3-none-any.whl")
        stale = worktree / "digests.txt"
        stale.write_text("0" * 64 + "  dist/from-an-older-run.whl\n")

        result = _run(worktree, "--dist-only", "--manifest", "digests.txt")

        assert result.returncode == 1
        assert not stale.exists()

    def test_a_manifest_inside_dist_is_a_usage_error(self, tmp_path):
        """dist/ is certified to hold two files, before the manifest exists.

        Writing one into it afterwards adds a third entry that no check
        ever saw, and every upload of the whole directory takes it.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist)

        result = _run(worktree, "--dist-only", "--manifest", "dist/digests.txt")

        assert result.returncode == 2
        assert "must not write inside dist/" in result.stderr
        assert not (dist / "digests.txt").exists()

    def test_a_manifest_inside_dist_by_another_path_is_one_too(self, tmp_path):
        """Where a path leads is what counts, not how it is spelled."""
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist)
        if not _another_way_in(worktree / "elsewhere", dist):
            pytest.skip("cannot make a second path to a directory here")

        result = _run(
            worktree, "--dist-only", "--manifest", "elsewhere/digests.txt",
        )

        assert result.returncode == 2
        assert "must not write inside dist/" in result.stderr
        assert not (dist / "digests.txt").exists()

    @pytest.mark.skipif(not SYMLINKS, reason="cannot create symbolic links here")
    def test_a_manifest_path_is_read_the_way_the_system_reads_it(self, tmp_path):
        """A link is followed first, and ".." is taken from where it led.

        Taking ".." out of the spelling first judges a directory the path
        never goes near: here that reading is other/dist/, which does not
        exist, while the path the system follows ends at the sdist. The
        file at the manifest's path is deleted before the run starts.

        The second path is a link whose target is not there yet, inside
        dist/. Where a copy writes through such a link, that is where the
        manifest would land.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        sdist = _sdist(dist)
        _wheel(dist)
        before = sdist.read_bytes()
        (worktree / "src").mkdir()
        (worktree / "other").mkdir()
        os.symlink(
            os.path.join("..", "src"), worktree / "other" / "jump",
            target_is_directory=True,
        )
        os.symlink(os.path.join("dist", "digests.txt"), worktree / "later.txt")

        for manifest in ("other/jump/../dist/demo-1.0.tar.gz", "later.txt"):
            result = _run(worktree, "--dist-only", "--manifest", manifest)

            assert sdist.exists() and sdist.read_bytes() == before, manifest
            assert result.returncode == 2, manifest
            assert "must not write inside dist/" in result.stderr
            assert "Scanning tracked files" not in result.stdout
            assert sorted(path.name for path in dist.iterdir()) == [
                "demo-1.0-py3-none-any.whl", "demo-1.0.tar.gz",
            ]

    @pytest.mark.skipif(not SYMLINKS, reason="cannot create symbolic links here")
    def test_a_link_to_nowhere_is_cleared_like_any_earlier_manifest(
        self, tmp_path,
    ):
        """Whatever is at the path goes, whether or not it leads anywhere.

        A link whose target does not exist is not "there" to a test for
        existence, so it was left in place -- and the manifest was then
        written through it to wherever it pointed, or could not be
        written at all.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist)
        manifest = worktree / "digests.txt"
        os.symlink("nowhere.txt", manifest)

        result = _run(worktree, "--dist-only", "--manifest", "digests.txt")

        assert result.returncode == 0, result.stderr
        assert manifest.is_file() and not manifest.is_symlink()
        assert not (worktree / "nowhere.txt").exists()

    @pytest.mark.skipif(not SYMLINKS, reason="cannot create symbolic links here")
    def test_a_path_that_cannot_be_followed_is_not_taken_for_outside(
        self, tmp_path,
    ):
        """An error is not an answer to "is this inside dist/".

        Only "nothing is there" means the path leads nowhere yet. Any
        other failure to look used to be read the same way, as outside.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist)
        os.symlink("loop", worktree / "loop")

        result = _run(worktree, "--dist-only", "--manifest", "loop/digests.txt")

        assert result.returncode == 1
        assert "could not tell whether the manifest path is inside dist/" \
            in result.stderr
        assert "Scanning tracked files" not in result.stdout

    @pytest.mark.parametrize(
        ("manifest", "second_way_in"),
        [
            # The same directory under another spelling, where the file
            # system takes the two for one name.
            pytest.param("DIST/digests.txt", False, id="another-spelling"),
            pytest.param("elsewhere/digests.txt", True, id="a-link-made-meanwhile"),
        ],
    )
    def test_the_manifest_path_is_judged_again_once_dist_exists(
        self, tmp_path, manifest, second_way_in,
    ):
        """Before the build there may be no dist/ to compare a path with.

        The default mode removes dist/ and builds it afresh, so the
        question asked before any work cannot always be answered then: a
        directory that is not there has no identity. It is asked again
        when the manifest is about to be written.

        The build here is a stand-in that leaves a plain pair in dist/
        and, for the second case, a link to it that was not there when
        the run began.
        """
        if second_way_in and not SYMLINKS:
            pytest.skip("cannot create symbolic links here")
        if not second_way_in and not _ignores_case(tmp_path):
            pytest.skip("DIST and dist are two names on this file system")
        worktree = _worktree(tmp_path)
        built = tmp_path / "built"
        built.mkdir()
        _sdist(built)
        _wheel(built)
        build = tmp_path / "build.py"
        build.write_text(
            "import os, shutil, sys\n"
            'shutil.copytree(sys.argv[1], "dist")\n'
            + (
                'os.symlink("dist", "elsewhere", target_is_directory=True)\n'
                if second_way_in else ""
            ),
            encoding="utf-8",
        )
        python = Path(sys.executable).as_posix()
        shims = _shims(
            tmp_path,
            python='case "$*" in "-m build")\n'
            f'    exec "{python}" "{build.as_posix()}" "{built.as_posix()}" ;;\n'
            "esac\n"
            f'exec "{python}" "$@"\n',
        )

        result = _run(worktree, "--manifest", manifest, shims=shims)

        assert not (worktree / "dist" / "digests.txt").exists()
        assert result.returncode == 2
        assert "must not write inside dist/" in result.stderr
        assert PASSED not in result.stdout

    def test_nothing_is_removed_when_the_manifest_path_cannot_be_judged(
        self, tmp_path,
    ):
        """Whatever is at the manifest's path is deleted before the run.

        So "is that path inside dist/" has to be answered first, and it
        was asked of a program whose every failure read as "no": with the
        interpreter missing or broken, the path was taken to be outside
        and the file at it was removed. Here that file is the sdist.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        sdist = _sdist(dist)
        _wheel(dist)
        before = sdist.read_bytes()
        shims = _shims(tmp_path, python="exit 7\n", python3="exit 7\n")

        result = _run(
            worktree, "--dist-only", "--manifest", "dist/demo-1.0.tar.gz",
            shims=shims,
        )

        assert sdist.exists() and sdist.read_bytes() == before
        assert result.returncode == 1
        assert "could not tell whether the manifest path is inside dist/" \
            in result.stderr
        assert "Scanning tracked files" not in result.stdout

    def test_a_manifest_with_no_artifact_scan_is_a_usage_error(self, tmp_path):
        worktree = _worktree(tmp_path)

        result = _run(worktree, "--no-build", "--manifest", "digests.txt")

        assert result.returncode == 2
        assert "nothing to record" in result.stderr
        assert not (worktree / "digests.txt").exists()

    def test_a_manifest_without_a_path_is_a_usage_error(self, tmp_path):
        result = _run(_worktree(tmp_path), "--dist-only", "--manifest")

        assert result.returncode == 2
        assert "--manifest needs a path" in result.stderr


class TestOptionHandling:
    def test_unknown_option_is_a_usage_error(self, tmp_path):
        result = _run(_worktree(tmp_path), "--nope")

        assert result.returncode == 2
        assert "usage:" in result.stderr
        assert "Scanning tracked files" not in result.stdout

    @pytest.mark.parametrize(
        "options",
        [
            ("--no-build", "--dist-only"),
            ("--dist-only", "--no-build"),
            ("--dist-only", "--dist-only"),
        ],
    )
    def test_conflicting_mode_options_are_a_usage_error(self, tmp_path, options):
        """Last-one-wins would silently pick a mode the caller did not ask for."""
        result = _run(_worktree(tmp_path), *options)

        assert result.returncode == 2
        assert "mutually exclusive" in result.stderr
        assert "Scanning tracked files" not in result.stdout
