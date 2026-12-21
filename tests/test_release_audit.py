"""Tests for ``scripts/audit_public_release.sh``.

The script is the release gate: it decides whether the artifacts about to
be uploaded are clean. Its ``--dist-only`` mode has exactly one caller in
anger, the publish workflow, which is the worst possible place to discover
a defect in it — so every mode is driven here, through bash, against a
throwaway git work tree and a synthetic ``dist/``.

The fixtures are not real distributions. The script only extracts the
archives and greps what comes out, so a one-member tar.gz and a one-member
zip exercise every path that matters, including the failure paths a real
build never produces: a truncated archive, a ``dist/`` still holding an
earlier version's files, and a ``dist/`` holding something that is neither.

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
import subprocess
import tarfile
import tempfile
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


def _tar_keeps_symlinks() -> bool:
    """Does the tar the script calls recreate a link member?

    The audit's "not a regular file" check can only be driven where the
    extraction produces one; a tar that refuses outright fails the audit
    one step earlier, for a different reason.
    """
    if shutil.which("tar") is None:  # pragma: no cover - platform
        return False
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        archive = root / "probe.tar.gz"
        with tarfile.open(archive, "w:gz") as handle:
            member = tarfile.TarInfo("probe/link")
            member.type = tarfile.SYMTYPE
            member.linkname = "elsewhere"
            handle.addfile(member)
        out = root / "out"
        out.mkdir()
        try:
            subprocess.run(
                ["tar", "-xzf", str(archive), "-C", str(out)],
                capture_output=True,
                timeout=60,
            )
        except OSError:  # pragma: no cover - platform
            return False
        return (out / "probe" / "link").is_symlink()


SYMLINKS = _can_symlink() if not _REASON else False
TAR_SYMLINKS = _tar_keeps_symlinks() if not _REASON else False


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

    @pytest.mark.skipif(
        not TAR_SYMLINKS, reason="tar here cannot recreate a link member",
    )
    def test_a_link_inside_an_artifact_is_reported_and_fails(self, tmp_path):
        """`find -type f` dropped it, so nothing scanned it and it passed."""
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _wheel(dist)
        path = dist / "demo-1.0.tar.gz"
        data = b"Name: demo\n"
        info = tarfile.TarInfo("demo-1.0/PKG-INFO")
        info.size = len(data)
        link = tarfile.TarInfo("demo-1.0/link")
        link.type = tarfile.SYMTYPE
        link.linkname = f"/opt/{CREDENTIAL}/secret"
        with tarfile.open(path, "w:gz") as archive:
            archive.addfile(info, io.BytesIO(data))
            archive.addfile(link)

        result = _run(worktree, "--dist-only")

        assert result.returncode == 1
        assert "not a regular file" in result.stderr
        assert "demo-1.0/link -> " in result.stderr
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


def _leak_in_tracked_text(worktree: Path) -> None:
    _track(
        worktree, "notes.txt",
        f"an ordinary line\nLEFTWORDS {CREDENTIAL_LINE.strip()} RIGHTWORDS\n".encode(),
    )


def _leak_in_tracked_binary(worktree: Path) -> None:
    _track(worktree, "blob.bin", _binary(CREDENTIAL_LINE))


def _leak_in_tracked_wide_text(worktree: Path) -> None:
    _track(worktree, "notes.txt", CREDENTIAL_LINE.encode("utf-16"))


def _leak_as_tracked_name(worktree: Path) -> None:
    _track(worktree, f"{CREDENTIAL}.py", b"nothing to see here\n")


def _leak_as_name_of_an_unreadable_file(worktree: Path) -> None:
    _track(worktree, f"{CREDENTIAL}.txt", b"ordinary\n").unlink()


def _leak_in_a_private_file_name(worktree: Path) -> None:
    _track(worktree, f"{CREDENTIAL}.secret", b"ordinary\n")


def _leak_in_sdist_member(worktree: Path) -> None:
    dist = _dist(worktree)
    _sdist(dist, extra=("demo-1.0/notes.txt", CREDENTIAL_LINE.encode()))
    _wheel(dist)


def _leak_in_binary_wheel_member(worktree: Path) -> None:
    dist = _dist(worktree)
    _sdist(dist)
    _wheel(dist, extra=("demo/blob.bin", _binary(CREDENTIAL_LINE)))


def _leak_as_wheel_member_name(worktree: Path) -> None:
    dist = _dist(worktree)
    _sdist(dist)
    _wheel(dist, extra=(f"demo/{CREDENTIAL}.py", b"nothing to see here\n"))


def _leak_as_stray_dist_entry(worktree: Path) -> None:
    dist = _dist(worktree)
    _sdist(dist)
    _wheel(dist)
    (dist / f"{CREDENTIAL}.zip").write_bytes(b"not an archive\n")


class TestFindingsDoNotRepeatWhatTheyFound:
    """A finding says where and which pattern, never what the text was.

    The patterns look for a credential, a hostname and a home directory,
    so the matched text is the thing that must not be published -- and the
    audit's output is a CI log on a public repository. It used to print
    the matching line, the matching bytes and the matching name, which
    leaks the secret in the act of catching it.
    """

    @pytest.mark.parametrize(
        ("plant", "mode", "label", "place"),
        [
            pytest.param(
                _leak_in_tracked_text, "--no-build",
                "credential-shaped string in tracked files",
                "     notes.txt:2",
                id="tracked-text",
            ),
            pytest.param(
                _leak_in_tracked_binary, "--no-build",
                "credential-shaped string in a tracked binary file",
                "     blob.bin",
                id="tracked-binary",
            ),
            pytest.param(
                _leak_in_tracked_wide_text, "--no-build",
                "credential-shaped string in a wide-encoded tracked file",
                "     notes.txt:1",
                id="tracked-wide-text",
            ),
            pytest.param(
                _leak_as_tracked_name, "--no-build",
                "credential-shaped string in a tracked name or link target",
                "     tracked name 1 (not shown: the name is the match; "
                "see it with: git ls-files | sed -n '1p')",
                id="tracked-name",
            ),
            pytest.param(
                _leak_as_name_of_an_unreadable_file, "--no-build",
                "could not read every tracked file",
                "     (not shown: this line holds one of the shapes being "
                "scanned for)",
                id="name-in-an-error",
            ),
            pytest.param(
                _leak_in_a_private_file_name, "--no-build",
                "private/local file tracked in git",
                "     (not shown: this line holds one of the shapes being "
                "scanned for)",
                id="name-in-a-list-of-names",
            ),
            pytest.param(
                _leak_in_sdist_member, "--dist-only",
                "credential-shaped string in built artifact",
                "     sdist/demo-1.0/notes.txt:1",
                id="artifact-text",
            ),
            pytest.param(
                _leak_in_binary_wheel_member, "--dist-only",
                "credential-shaped string in a binary file inside the built "
                "artifact",
                "     wheel/demo/blob.bin",
                id="artifact-binary",
            ),
            pytest.param(
                _leak_as_wheel_member_name, "--dist-only",
                "credential-shaped string in a name or link target inside "
                "the built artifact",
                "     a name inside the wheel (not shown: the name is the "
                "match)",
                id="artifact-name",
            ),
            pytest.param(
                _leak_as_stray_dist_entry, "--dist-only",
                "expected exactly one sdist and one wheel in dist/",
                "     (not shown: this line holds one of the shapes being "
                "scanned for)",
                id="dist-entry-name",
            ),
        ],
    )
    def test_the_place_is_printed_and_the_secret_is_not(
        self, tmp_path, plant, mode, label, place,
    ):
        worktree = _worktree(tmp_path)
        plant(worktree)

        result = _run(worktree, mode)

        assert result.returncode == 1
        assert label in result.stderr
        assert place in result.stderr.splitlines()
        assert CREDENTIAL not in _printed(result)
        # Nor the rest of the line it sat on.
        assert "RIGHTWORDS" not in _printed(result)
        assert PASSED not in result.stdout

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

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param(
                ("see \u201c" + CREDENTIAL + "\u201d here\n").encode(),
                id="curly-quotes",
            ),
            pytest.param(
                ("caf\u00e9" + CREDENTIAL + "\u00e9\n").encode(),
                id="accented-letters",
            ),
            pytest.param(
                b"\xff" + CREDENTIAL.encode() + b"\xfe\n", id="invalid-utf-8",
            ),
            pytest.param(
                ("caf\u00e9" + CREDENTIAL + "\u00e9\n").encode("latin-1"),
                id="latin-1",
            ),
        ],
    )
    @pytest.mark.parametrize("locale", [None, "C.UTF-8", "en_US.UTF-8"])
    def test_a_token_touching_other_bytes_is_still_caught(
        self, tmp_path, payload, locale,
    ):
        worktree = _worktree(tmp_path)
        _track(worktree, "notes.md", payload)

        result = _run(
            worktree, "--no-build",
            env={"LC_ALL": locale, "LANG": locale} if locale else None,
        )

        assert result.returncode == 1
        assert "credential-shaped string in tracked files" in result.stderr
        assert "     notes.md:1" in result.stderr.splitlines()

    @pytest.mark.parametrize("neighbour", ["Z", "_", "9g"])
    def test_a_hex_run_inside_a_longer_word_is_still_not_a_token(
        self, tmp_path, neighbour,
    ):
        """The ends are ASCII word boundaries, exactly as they were.

        Thirty-two hex characters in the middle of a longer identifier or
        an encoded blob are not a token, and flagging them would stop a
        release over nothing.
        """
        worktree = _worktree(tmp_path)
        _track(
            worktree, "notes.md",
            f"{neighbour}{CREDENTIAL}{neighbour[::-1]}\n".encode(),
        )

        result = _run(worktree, "--no-build")

        assert result.returncode == 0, result.stderr
        assert PASSED in result.stdout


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
