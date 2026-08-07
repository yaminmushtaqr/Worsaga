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


def _run(worktree: Path, *args: str):
    return subprocess.run(
        [str(BASH), SCRIPT.as_posix(), *args],
        cwd=worktree,
        capture_output=True,
        text=True,
    )


def _dist(worktree: Path) -> Path:
    path = worktree / "dist"
    path.mkdir(exist_ok=True)
    return path


def _sdist(dist: Path, name: str = "demo-1.0.tar.gz") -> Path:
    path = dist / name
    data = b"Name: demo\n"
    member = tarfile.TarInfo("demo-1.0/PKG-INFO")
    member.size = len(data)
    with tarfile.open(path, "w:gz") as archive:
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
        """No false positive, and the file is named rather than skipped."""
        worktree = _worktree(tmp_path)
        _track(worktree, "screenshot.bin", _binary("just some bytes"))

        result = _run(worktree, "--no-build")

        assert result.returncode == 0, result.stderr
        assert PASSED in result.stdout
        assert "read as binary in tracked files" in result.stdout
        assert "screenshot.bin" in result.stdout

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
        """A manifest says these bytes passed. A failed run must not leave one."""
        worktree = _worktree(tmp_path)
        dist = _dist(worktree)
        _sdist(dist)
        _wheel(dist)
        _wheel(dist, "demo-0.9-py3-none-any.whl")

        result = _run(worktree, "--dist-only", "--manifest", "digests.txt")

        assert result.returncode == 1
        assert not (worktree / "digests.txt").exists()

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
