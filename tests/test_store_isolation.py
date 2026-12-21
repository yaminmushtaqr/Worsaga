"""Every place Worsaga keeps something resolves inside the test's folder.

The five store locations are moved by environment variables, and conftest
sets them. The scheduler's own files and the record of an installed
scheduled sync are not moved by any variable, so conftest patches them;
this checks that it does, from a test file with no fixtures of its own.
"""

from pathlib import Path

from worsaga import autosync


def test_the_scheduled_sync_files_are_the_tests_own(tmp_path):
    plist = autosync._macos_plist_path()
    for path in (
        autosync.autosync_record_path(),
        autosync._stale_record_path(),
        plist,
        autosync._replacement_path(plist),
        autosync._linux_unit_dir(),
    ):
        assert Path(path).resolve().is_relative_to(tmp_path.resolve()), path
