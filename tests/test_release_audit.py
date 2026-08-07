"""Tests for ``scripts/audit_public_release.sh``.

The script is the release gate: it decides whether the artifacts about to
be uploaded are clean. Its ``--dist-only`` mode has exactly one caller in
anger, the publish workflow, which is the worst possible place to discover
a defect in it — so every mode is driven here, through bash, against a
throwaway git work tree and a synthetic ``dist/``.

The fixtures are not real distributions. The script only extracts the
archives and greps what comes out, so a one-member tar.gz and a one-member
zip exercise every path that matters, including the failure paths a real
build never produces: a truncated archive, and a ``dist/`` still holding an
earlier version's files.

An empty git repository is used deliberately. The tracked-file scans run in
every mode and are not what these tests are about; given nothing to list
they find nothing, which leaves the artifact handling as the only variable.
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


def _worktree(tmp_path: Path) -> Path:
    """Return an empty git work tree to run the script in."""
    subprocess.run(
        ["git", "init", "--quiet", str(tmp_path)], check=True, capture_output=True,
    )
    return tmp_path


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


def _wheel(dist: Path, name: str = "demo-1.0-py3-none-any.whl") -> Path:
    path = dist / name
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("demo/__init__.py", "VERSION = '1.0'\n")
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


class TestUnexpectedArtifactSet:
    """A dist/ that was never cleared holds an earlier version too.

    Scanning "whatever is there" audits that leftover into the release,
    and `twine upload dist/*` on the manual path publishes it.
    """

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
