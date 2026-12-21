"""Tests for ``scripts/audit_public_release.sh``.

The script is the release gate: it decides whether the artifacts about to
be uploaded are clean. Its ``--dist-only`` mode has exactly one caller in
anger, the publish workflow, which is the worst possible place to discover
a defect in it — so every mode is driven here, through bash, against a
throwaway git work tree and a synthetic ``dist/``.

The fixtures are not real distributions. The script only reads each
archive's member list, unpacks it and greps what comes out, so a one-member
tar.gz and a one-member zip exercise every path that matters, including the
failure paths a real build never produces: a truncated archive, a member
that is a link or is listed twice, a ``dist/`` still holding an earlier
version's files, and a ``dist/`` holding something that is neither.

The work tree starts empty and each test tracks only what it needs. The
artifact tests track nothing at all, so the tracked-file scans find nothing
and the artifact handling is the only variable; the tracked-file tests plant
one file and read the finding it produces.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import warnings
import zipfile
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
_MISSING = [name for name in ("git", "python") if shutil.which(name) is None]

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
# the repository itself.
CREDENTIAL = "".join(["dead", "beef"] * 4)
CREDENTIAL_LINE = f"auth_token = {CREDENTIAL}\n"

# Phrases the two prose patterns look for. Assembled for the same reason,
# and used to pin the text/binary split from both sides: they must be
# caught in text and ignored in opaque bytes.
PROSE = "Prop" + "rietary. Obtain it with a deploy" + " key.\n"

# Wide encodings, with a byte-order mark ("utf-16", "utf-32") and without.
WIDE = ("utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "utf-32-be")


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


def _worktree(tmp_path: Path) -> Path:
    """Return an empty git work tree to run the script in."""
    subprocess.run(
        ["git", "init", "--quiet", str(tmp_path)], check=True, capture_output=True,
    )
    return tmp_path


def _track(worktree: Path, name: str, payload: bytes) -> Path:
    """Write *payload* to *name* and stage it, so git ls-files reports it."""
    path = worktree / name
    path.write_bytes(payload)
    subprocess.run(
        ["git", "add", "--", name], cwd=worktree, check=True, capture_output=True,
    )
    return path


def _binary(payload: str = "") -> bytes:
    """Bytes that read as a compiled or compressed file: NUL bytes and all."""
    return b"\x89BLOB\r\n\x00\x00" + payload.encode() + b"\x00\xff\xfe"


def _run(worktree: Path, *args: str, env: dict[str, str] | None = None):
    return subprocess.run(
        [str(BASH), SCRIPT.as_posix(), *args],
        cwd=worktree,
        capture_output=True,
        text=True,
        env={**os.environ, **env} if env else None,
    )


def _printed(result) -> str:
    """Everything a run wrote, which is everything a CI log would hold."""
    return result.stdout + result.stderr


def _dist(worktree: Path) -> Path:
    path = worktree / "dist"
    path.mkdir(exist_ok=True)
    return path


def _sdist(
    dist: Path,
    name: str = "demo-1.0.tar.gz",
    extra: tuple[str, bytes] | None = None,
) -> Path:
    path = dist / name
    files = [("demo-1.0/PKG-INFO", b"Name: demo\n")]
    if extra is not None:
        files.append(extra)
    with tarfile.open(path, "w:gz") as archive:
        for member_name, data in files:
            member = tarfile.TarInfo(member_name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return path


def _wheel(
    dist: Path,
    name: str = "demo-1.0-py3-none-any.whl",
    extra: tuple[str, bytes] | None = None,
) -> Path:
    path = dist / name
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("demo/__init__.py", "VERSION = '1.0'\n")
        if extra is not None:
            archive.writestr(extra[0], extra[1])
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


def _sdist_of(dist: Path, *members: tuple[tarfile.TarInfo, bytes]) -> Path:
    """Write an sdist holding exactly *members*, in that order."""
    path = dist / "demo-1.0.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        for info, data in members:
            archive.addfile(info, io.BytesIO(data) if info.isreg() else None)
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


INIT_PY = ("demo/__init__.py", b"VERSION = '1.0'\n", None)
REFUSED = "holds what a distribution must not"


def _truncate(path: Path) -> None:
    """Leave *path* looking like an archive and unreadable as one."""
    path.write_bytes(path.read_bytes()[:16] + b"\x00" * 8)


class TestDistOnly:
    def test_passes_over_the_artifacts_already_there(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        sdist, wheel = _sdist(dist), _wheel(dist)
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


def _empty_sdist(dist: Path) -> None:
    tarfile.open(dist / "demo-1.0.tar.gz", "w:gz").close()


def _sdist_of_directories(dist: Path) -> None:
    member = tarfile.TarInfo("demo-1.0/src")
    member.type = tarfile.DIRTYPE
    with tarfile.open(dist / "demo-1.0.tar.gz", "w:gz") as archive:
        archive.addfile(member)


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
            pytest.param(_empty_sdist, _wheel, ".tar.gz", id="empty-sdist"),
            pytest.param(
                _sdist_of_directories, _wheel, ".tar.gz", id="directories-only-sdist",
            ),
            pytest.param(_empty_wheel, _sdist, ".whl", id="empty-wheel"),
            pytest.param(
                _wheel_of_directories, _sdist, ".whl", id="directories-only-wheel",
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
        assert f"{named} unpacked to no files at all" in result.stderr
        assert not (worktree / "digests.txt").exists()
        assert PASSED not in result.stdout


class TestUnreadableArtifacts:
    """A truncated archive must fail the audit, not be skipped.

    Unchecked, the extraction leaves an empty directory and the content
    scans below it find nothing — the run then reports a passing audit
    having inspected none of what it is about to publish.
    """

    def test_truncated_sdist_fails(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        sdist = _sdist(dist)
        _wheel(dist)
        _truncate(sdist)

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "could not extract" in result.stderr
        assert PASSED not in result.stdout

    def test_truncated_wheel_fails(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        wheel = _wheel(dist)
        _truncate(wheel)

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "could not extract" in result.stderr
        assert PASSED not in result.stdout


class TestTrackedFileScan:
    """The scan the whole privacy discipline rests on must reach every file.

    It used to pipe a newline-delimited list into ``xargs grep``, which
    word-splits on whitespace: a name with a space in it became two paths
    that do not exist, grep's complaint went to /dev/null and its status
    was discarded, so the file was never scanned and the audit passed.
    """

    def test_a_name_with_a_space_is_scanned_like_any_other(self, tmp_path):
        worktree = _worktree(tmp_path)
        _track(worktree, "private notes.txt", CREDENTIAL_LINE.encode())
        _track(worktree, "plainfile.txt", CREDENTIAL_LINE.encode())

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        assert "credential-shaped string in tracked files" in result.stderr
        # The plainly named file was always caught; the spaced one is the
        # regression, and both must be reported from the same scan.
        assert "plainfile.txt" in result.stderr
        assert "private notes.txt" in result.stderr
        assert PASSED not in result.stdout

    def test_a_tracked_file_that_cannot_be_read_fails(self, tmp_path):
        """A file the audit cannot open is a finding, not an absence.

        Tracked and then removed from the work tree: git still lists it,
        and the scan has nothing to read. Swallowing that error is how an
        unscannable file reads exactly like a clean one.
        """
        worktree = _worktree(tmp_path)
        _track(worktree, "vanished.txt", b"ordinary\n").unlink()

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        assert "cannot read vanished.txt" in result.stderr
        assert PASSED not in result.stdout


class TestBinaryFiles:
    """Files carrying a NUL byte are scanned, with a narrower pattern set.

    ``grep -I`` skipped them outright, so anything pasted into one was
    never seen. Scanning every byte with every pattern is the other
    extreme: the licence and distribution patterns look for ordinary
    English, which a blob can carry innocently, and a false positive here
    is a release that cannot ship. Both halves of that trade-off are
    asserted -- the leak shapes are caught, and an innocent blob passes.
    """

    def test_a_credential_in_a_tracked_binary_file_is_caught(self, tmp_path):
        worktree = _worktree(tmp_path)
        _track(worktree, "blob.bin", _binary(CREDENTIAL_LINE))

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        assert "credential-shaped string in a tracked binary file" in result.stderr
        assert "blob.bin" in result.stderr
        assert PASSED not in result.stdout

    def test_an_innocent_tracked_binary_file_still_passes(self, tmp_path):
        """No false positive, and the file is named rather than skipped.

        The payload carries both phrases the prose patterns look for.
        That is the point: those patterns are deliberately not applied to
        opaque bytes, and a fixture of harmless filler would pass whether
        or not that stayed true. This fails the moment someone widens the
        binary scan to the full set.
        """
        worktree = _worktree(tmp_path)
        _track(worktree, "screenshot.bin", _binary(PROSE))

        result = _run(worktree, "--no-build")

        assert result.returncode == 0, result.stderr
        assert PASSED in result.stdout
        assert "read as binary in tracked files" in result.stdout
        assert "screenshot.bin" in result.stdout
        assert "decoded as wide text" not in result.stdout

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

    @pytest.mark.parametrize("codec", WIDE)
    def test_a_credential_survives_the_encoding(self, tmp_path, codec):
        worktree = _worktree(tmp_path)
        _track(worktree, "notes.txt", CREDENTIAL_LINE.encode(codec))

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        assert "credential-shaped string in a wide-encoded tracked file" \
            in result.stderr
        assert "     notes.txt:1" in result.stderr.splitlines()
        assert CREDENTIAL not in _printed(result)
        assert "decoded as wide text" in result.stdout
        assert "notes.txt" in result.stdout
        assert PASSED not in result.stdout

    def test_decoded_text_gets_the_prose_patterns_too(self, tmp_path):
        """Decoded wide text is text, so it is held to the full set.

        This is what separates it from the binary path, where those two
        patterns are deliberately not applied.
        """
        worktree = _worktree(tmp_path)
        _track(worktree, "licence.txt", PROSE.encode("utf-16"))

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        assert "closed licence language in a wide-encoded tracked file" \
            in result.stderr
        assert PASSED not in result.stdout

    def test_a_wide_artifact_member_is_decoded_too(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist, extra=("demo/notes.txt", CREDENTIAL_LINE.encode("utf-16")))

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "credential-shaped string in a wide-encoded file" in result.stderr
        assert PASSED not in result.stdout


class TestNamesAndLinks:
    """A path is content too, and a link is only ever its target.

    Names were matched against the private-file list and nothing else, so
    a secret used as a file name went in unnoticed. Links were opened
    through to whatever they pointed at, which scans some other file and
    leaves unexamined the one string git and an archive actually carry.
    """

    def test_a_credential_in_a_tracked_name_is_caught(self, tmp_path):
        worktree = _worktree(tmp_path)
        (worktree / "src").mkdir()
        _track(worktree, f"src/{CREDENTIAL}.py", b"nothing to see here\n")

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        assert "credential-shaped string in a tracked name or link target" \
            in result.stderr
        assert PASSED not in result.stdout

    @pytest.mark.skipif(not SYMLINKS, reason="cannot create symbolic links here")
    def test_a_credential_in_a_tracked_link_target_is_caught(self, tmp_path):
        """The link text is what git stores, so it is what must be read.

        The target it points at is an ordinary file with nothing in it;
        following the link reads that and reports the repository clean.
        """
        worktree = _worktree(tmp_path)
        _track(worktree, "ordinary.txt", b"harmless\n")
        os.symlink(f"{CREDENTIAL}.txt", worktree / "alias.txt")
        subprocess.run(
            ["git", "add", "--", "alias.txt"],
            cwd=worktree, check=True, capture_output=True,
        )

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        assert "credential-shaped string in a tracked name or link target" \
            in result.stderr
        # The target is the match, so the link is given by its position
        # in git's listing and its line is withheld from the list of links.
        assert "tracked name 1 " in result.stderr
        assert "alias.txt -> " not in _printed(result)
        assert CREDENTIAL not in _printed(result)
        assert PASSED not in result.stdout

    def test_a_credential_in_an_artifact_member_name_is_caught(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist, extra=(f"demo/{CREDENTIAL}.py", b"nothing to see here\n"))

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "credential-shaped string in a name or link target inside" \
            in result.stderr
        assert PASSED not in result.stdout

    def test_a_credential_in_a_binary_artifact_member_is_caught(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist, extra=("demo/blob.bin", _binary(CREDENTIAL_LINE)))

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "credential-shaped string in a binary file" in result.stderr
        assert "blob.bin" in result.stderr
        assert PASSED not in result.stdout


NOT_SHOWN = "     (not shown: this line holds one of the shapes being scanned for)"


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
        _track(worktree, "wide.txt", CREDENTIAL_LINE.encode("utf-16"))
        # As a name: of a file, of one that cannot be read (so the name
        # is in an error message), and of one whose name is refused for
        # its ending (so it is in a list of names).
        _track(worktree, f"{CREDENTIAL}.py", b"nothing to see here\n")
        _track(worktree, f"{CREDENTIAL}.txt", b"ordinary\n").unlink()
        _track(worktree, f"{CREDENTIAL}.secret", b"ordinary\n")

        result = _run(worktree, "--no-build")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        for label, place in [
            ("credential-shaped string in tracked files", "     notes.txt:2"),
            ("credential-shaped string in a tracked binary file", "     blob.bin"),
            (
                "credential-shaped string in a wide-encoded tracked file",
                "     wide.txt:1",
            ),
            # git lists blob.bin first and then the three named for the
            # credential, so they are names 2, 3 and 4.
            (
                "credential-shaped string in a tracked name or link target",
                "     tracked name 2 (not shown: the name is the match; "
                "see it with: git ls-files | sed -n '2p')",
            ),
            ("could not read every tracked file", NOT_SHOWN),
            ("private/local file tracked in git", NOT_SHOWN),
        ]:
            assert f"AUDIT FAIL: {label}" in lines
            assert place in lines
        assert sum(line.startswith("     tracked name ") for line in lines) == 3
        assert CREDENTIAL not in _printed(result)
        # Nor the rest of the line it sat on.
        assert "RIGHTWORDS" not in _printed(result)
        assert PASSED not in result.stdout

    def test_artifact_findings_give_the_place_and_not_the_secret(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist, extra=("demo-1.0/notes.txt", CREDENTIAL_LINE.encode()))
        _wheel_of(
            dist,
            INIT_PY,
            ("demo/blob.bin", _binary(CREDENTIAL_LINE), None),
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
                "credential-shaped string in a name or link target inside "
                "the built artifact",
                "     a name inside the wheel (not shown: the name is the match)",
            ),
        ]:
            assert f"AUDIT FAIL: {label}" in lines
            assert place in lines
        assert CREDENTIAL not in _printed(result)
        assert PASSED not in result.stdout

    def test_an_entry_in_dist_named_for_a_secret_is_not_listed_by_name(
        self, tmp_path,
    ):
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

    @pytest.mark.skipif(
        os.name == "nt", reason="a file name cannot hold a colon on Windows",
    )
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

        Thirty-two hex characters in the middle of a longer identifier or
        an encoded blob are not a token, and flagging them would stop a
        release over nothing.
        """
        worktree = _worktree(tmp_path)
        _track(
            worktree, "notes.md",
            "".join(
                f"{before}{CREDENTIAL}{after}\n"
                for before, after in [("Z", "Z"), ("_", "_"), ("9g", "g9")]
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
            assert f"     demo-1.0/{name}: {what}, not a regular file" in lines
        assert f"AUDIT FAIL: dist/demo-1.0.tar.gz {REFUSED}" in lines
        # A link's target is never printed, and a member's name is shown
        # as carefully as any other name.
        assert NOT_SHOWN in lines
        assert CREDENTIAL not in _printed(result)
        assert not (worktree / "digests.txt").exists()
        assert PASSED not in result.stdout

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
            assert f"     demo/{name}: {what}, not a regular file" in lines
        assert "     demo/data/: a directory entry that carries data, " \
            "not a regular file" in lines
        assert f"AUDIT FAIL: dist/demo-1.0-py3-none-any.whl {REFUSED}" in lines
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
        assert f"AUDIT FAIL: dist/demo-1.0.tar.gz {REFUSED}" in lines
        assert f"AUDIT FAIL: dist/demo-1.0-py3-none-any.whl {REFUSED}" in lines
        assert CREDENTIAL not in _printed(result)
        assert PASSED not in result.stdout

    def test_a_path_that_leaves_the_archive_is_refused(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        leaving = {
            "/srv/notes.txt": "an absolute path",
            "D:/notes.txt": "an absolute path",
            "demo/../../notes.txt": "a path that climbs out with ..",
            "demo\\..\\..\\aside.txt": "a path that climbs out with ..",
        }
        _sdist_of(
            dist,
            _member(*PKG_INFO),
            *(_member(name, b"harmless\n") for name in leaving),
        )
        _wheel_of(dist, INIT_PY, *((name, b"harmless\n", None) for name in leaving))

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        lines = result.stderr.splitlines()
        for name, complaint in leaving.items():
            # Once for each archive. Writing a zip on Windows turns a
            # backslash into a slash, so that name may arrive either way.
            shown = {f"     {name}: {complaint}"}
            shown.add(next(iter(shown)).replace("\\", "/"))
            assert sum(line in shown for line in lines) == 2, (name, lines)
        assert f"AUDIT FAIL: dist/demo-1.0.tar.gz {REFUSED}" in lines
        assert f"AUDIT FAIL: dist/demo-1.0-py3-none-any.whl {REFUSED}" in lines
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
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel_of(
            dist, INIT_PY, ("demo/notes.txt:aside", CREDENTIAL_LINE.encode(), None),
        )

        result = _run(worktree, "--dist-only", "--manifest", "digests.txt")

        assert result.returncode == 1
        assert not (worktree / "digests.txt").exists()
        assert CREDENTIAL not in _printed(result)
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
        assert "could not extract dist/demo-1.0-py3-none-any.whl" in result.stderr
        assert PASSED not in result.stdout


def _plant_alternate_archive(dist: Path) -> None:
    with zipfile.ZipFile(dist / "demo-1.0-extra.zip", "w") as archive:
        archive.writestr("leak.txt", CREDENTIAL_LINE)


def _plant_egg(dist: Path) -> None:
    (dist / "demo-1.0-py3.10.egg").write_bytes(b"not a wheel\n")


def _plant_directory(dist: Path) -> None:
    (dist / "leftover").mkdir()


def _plant_hidden_file(dist: Path) -> None:
    (dist / ".build-notes").write_text("anything at all\n")


class TestUnexpectedArtifactSet:
    """A dist/ that was never cleared holds an earlier version too.

    Scanning "whatever is there" audits that leftover into the release,
    and `twine upload dist/*` on the manual path publishes it.
    """

    @pytest.mark.parametrize(
        "plant",
        [
            pytest.param(_plant_alternate_archive, id="alternate-format"),
            pytest.param(_plant_egg, id="egg"),
            pytest.param(_plant_directory, id="directory"),
            pytest.param(_plant_hidden_file, id="hidden-file"),
        ],
    )
    def test_anything_other_than_the_expected_pair_fails(self, tmp_path, plant):
        """Counting only *.tar.gz and *.whl leaves the rest invisible.

        Invisible to the count, the digests, the extraction and the
        scans -- but not to `upload-artifact path: dist/` or to
        `twine upload dist/*`, both of which take the whole directory.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist)
        plant(dist)

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "1 sdist(s) and 1 wheel(s)" in result.stderr
        assert "1 entr(ies) that are neither" in result.stderr
        assert "expected exactly one sdist and one wheel" in result.stderr
        assert PASSED not in result.stdout

    @pytest.mark.parametrize("hidden", ["sdist", "wheel"])
    def test_a_dot_named_archive_does_not_stand_in_for_the_real_one(
        self, tmp_path, hidden,
    ):
        """It was counted as the distribution and then never opened.

        The count matched a dot-named archive by its ending, and the scan
        looked for its archives with a glob, which skips a name that starts
        with a dot. So this dist/ counted as one sdist and one wheel, the
        hidden one was hashed into the manifest, and the audit passed
        having read only the other -- which is why the fixture carries a
        credential: nothing would have seen it.
        """
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        if hidden == "sdist":
            _sdist(
                dist, ".demo-1.0.tar.gz",
                extra=("demo-1.0/notes.txt", CREDENTIAL_LINE.encode()),
            )
            _wheel(dist)
            expected = "0 sdist(s) and 1 wheel(s)"
        else:
            _sdist(dist)
            _wheel(
                dist, ".demo-1.0-py3-none-any.whl",
                extra=("demo/notes.txt", CREDENTIAL_LINE.encode()),
            )
            expected = "1 sdist(s) and 0 wheel(s)"

        result = _run(worktree, "--dist-only", "--manifest", "digests.txt")

        assert result.returncode == 1
        assert expected in result.stderr
        assert "1 entr(ies) that are neither" in result.stderr
        assert "expected exactly one sdist and one wheel" in result.stderr
        assert not (worktree / "digests.txt").exists()
        assert PASSED not in result.stdout

    def test_second_wheel_fails(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist)
        _wheel(dist, "demo-0.9-py3-none-any.whl")

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "1 sdist(s) and 2 wheel(s)" in result.stderr
        assert "expected exactly one sdist and one wheel" in result.stderr
        assert PASSED not in result.stdout

    def test_second_sdist_fails(self, tmp_path):
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _sdist(dist, "demo-0.9.tar.gz")
        _wheel(dist)

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "2 sdist(s) and 1 wheel(s)" in result.stderr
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

    def test_a_manifest_with_no_artifact_scan_is_a_usage_error(self, tmp_path):
        result = _run(_worktree(tmp_path), "--no-build", "--manifest", "digests.txt")

        assert result.returncode == 2
        assert "nothing to record" in result.stderr
        assert not (tmp_path / "digests.txt").exists()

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
