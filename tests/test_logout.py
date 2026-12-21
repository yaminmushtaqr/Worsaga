"""Tests for ``worsaga logout``: the stored token goes, and nothing else.

``conftest.py`` points Worsaga's own config file into ``tmp_path`` and
sets ``WORSAGA_TOKEN`` in the environment. Most tests here remove that
variable first, because a token the environment supplies is the one
thing a logout cannot remove, and has tests of its own below.
"""

import json
import os
from pathlib import Path

import pytest

from worsaga import autosync, config, purge, secureio
from worsaga import client as client_module
from worsaga.cache import CacheStore, default_cache_path
from worsaga.cli import main
from worsaga.config import default_downloads_dir
from worsaga.principal import scope_key

SITE = "https://moodle.test.invalid"
STORED_TOKEN = "stored-token-for-logout-tests"
TOKEN_PAGE = f"{SITE}/user/managetoken.php"


@pytest.fixture(autouse=True)
def no_real_scheduler(tmp_path, monkeypatch):
    """Keep the auto-sync record and the scheduler query off this machine."""
    monkeypatch.setattr(
        autosync, "autosync_record_path", lambda: tmp_path / "autosync.json",
    )
    monkeypatch.setattr(
        autosync, "autosync_status", lambda: {"state": "absent"},
    )


@pytest.fixture
def stored(monkeypatch):
    """Worsaga's own config file, holding a token, with none in the environment."""
    monkeypatch.delenv("WORSAGA_TOKEN")
    path = Path(config.DEFAULT_CONFIG_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(
        {"url": SITE, "token": STORED_TOKEN, "userid": 42}, indent=2,
    ))
    return path


def _run(argv, capsys):
    code = 0
    try:
        main(argv)
    except SystemExit as exc:
        code = exc.code or 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _external_file(tmp_path, *, token=True):
    """A credentials file somewhere Worsaga did not put it."""
    path = tmp_path / "elsewhere" / "credentials.json"
    path.parent.mkdir()
    content = {"url": "https://other.test.invalid", "userid": 9}
    if token:
        content["token"] = "somebody-elses-token-value"
    path.write_text(json.dumps(content))
    return path


class TestTheStoredTokenIsRemoved:
    def test_the_token_goes_and_the_site_stays(self, stored, capsys):
        code, out, err = _run(["logout"], capsys)

        assert code == 0
        assert json.loads(stored.read_text()) == {"url": SITE, "userid": 42}
        assert f"Removed the stored token from {stored}" in out
        assert "site address was kept" in out
        assert STORED_TOKEN not in out + err

    def test_it_says_the_token_still_works_and_where_to_revoke_it(
        self, stored, capsys,
    ):
        _, out, _ = _run(["logout"], capsys)

        assert "still works on the server until it is revoked" in out
        assert "Security keys" in out
        assert TOKEN_PAGE in out

    def test_the_revocation_page_keeps_a_site_in_a_subdirectory(
        self, stored, capsys,
    ):
        stored.write_text(json.dumps(
            {"url": "https://uni.test.invalid/moodle/", "token": STORED_TOKEN},
        ))

        _, out, _ = _run(["logout"], capsys)

        assert "https://uni.test.invalid/moodle/user/managetoken.php" in out

    def test_it_contacts_nobody(self, stored, monkeypatch, capsys):
        calls = []
        monkeypatch.setattr(
            client_module, "_open_url",
            lambda *args, **kwargs: calls.append(args) or pytest.fail("network"),
        )
        monkeypatch.setattr(
            client_module.MoodleClient, "__init__",
            lambda self, *args, **kwargs: pytest.fail("a client was built"),
        )

        code, out, _ = _run(["logout"], capsys)

        assert code == 0
        assert calls == []
        assert "nothing was sent to Moodle" in out

    def test_cached_data_is_left_alone_and_the_purge_is_named(
        self, stored, tmp_path, capsys,
    ):
        scope = scope_key(SITE, 42)
        with CacheStore() as store:
            store.begin_immediate()
            store.bind_principal(scope, 42)
            store.upsert_item(scope, "files", "k", "fp", {"title": "t"}, now=1)
            store.commit()
        downloads = default_downloads_dir()
        downloads.mkdir(parents=True)
        (downloads / "slides.pdf").write_bytes(b"a download")
        before = default_cache_path().read_bytes()

        _, out, _ = _run(["logout"], capsys)

        assert default_cache_path().read_bytes() == before
        assert (downloads / "slides.pdf").read_bytes() == b"a download"
        assert "were left alone" in out
        assert "worsaga purge --all --yes" in out

    def test_the_file_is_rewritten_through_the_private_atomic_writer(
        self, stored, monkeypatch, capsys,
    ):
        written = []
        real = secureio.write_private_file

        def spy(path, data, **kwargs):
            written.append((Path(path), data))
            return real(path, data, **kwargs)

        monkeypatch.setattr(config, "write_private_file", spy)

        _run(["logout"], capsys)

        assert [path for path, _ in written] == [stored]
        assert STORED_TOKEN not in written[0][1]
        # Renamed into place: no temporary sibling is left behind.
        assert [p.name for p in stored.parent.iterdir()] == [stored.name]

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permissions not on Windows")
    def test_the_rewritten_file_is_owner_only(self, stored, capsys):
        os.chmod(stored, 0o644)

        _run(["logout"], capsys)

        assert oct(stored.stat().st_mode & 0o777) == "0o600"

    def test_an_unfinished_write_of_the_config_goes_too(self, stored, capsys):
        """A crash mid-write leaves a sibling that may hold the token."""
        leftover = stored.with_name(stored.name + "." + "0a1b2c3d4e5f" + ".tmp")
        leftover.write_text(json.dumps({"token": STORED_TOKEN}))
        unrelated = stored.with_name("notes.txt")
        unrelated.write_text("not Worsaga's\n")

        code, out, _ = _run(["logout"], capsys)

        assert code == 0
        assert not leftover.exists()
        assert unrelated.exists()
        assert "unfinished write" in out

    def test_a_config_that_cannot_be_parsed_is_deleted(self, stored, capsys):
        """There is no rewriting it without its token, so it goes whole."""
        stored.write_text('{"url": "' + SITE + '", "token": "' + STORED_TOKEN)

        code, _, _ = _run(["logout"], capsys)

        assert code == 0
        assert not stored.exists()

    def test_nothing_stored_is_not_an_error(self, monkeypatch, capsys):
        monkeypatch.delenv("WORSAGA_TOKEN")

        code, out, _ = _run(["logout"], capsys)

        assert code == 0
        assert "nothing to remove" in out
        assert not Path(config.DEFAULT_CONFIG_PATH).exists()

    def test_a_second_logout_has_nothing_left_to_do(self, stored, capsys):
        _run(["logout"], capsys)
        after_first = stored.read_bytes()

        code, out, _ = _run(["logout"], capsys)

        assert code == 0
        assert "nothing to remove" in out
        assert stored.read_bytes() == after_first

    def test_a_file_that_cannot_be_rewritten_is_a_failure(
        self, stored, monkeypatch, capsys,
    ):
        def refuse(path, data, **kwargs):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(config, "write_private_file", refuse)
        monkeypatch.setattr(purge, "_ON_WINDOWS", False)

        code, _, err = _run(["logout"], capsys)

        assert code == 1
        assert "could not be removed" in err
        assert json.loads(stored.read_text())["token"] == STORED_TOKEN

    def test_json_output(self, stored, capsys):
        code, out, _ = _run(["--json", "logout"], capsys)

        result = json.loads(out)
        assert code == 0
        assert result["logged_out"] is True
        assert result["token_removed"] is True
        assert result["config_path"] == str(stored)
        assert result["site"] == SITE
        assert result["revoke_url"] == TOKEN_PAGE
        assert result["remaining"] == []
        assert STORED_TOKEN not in out


class TestTokensThatAreNotWorsagasToRemove:
    def test_a_token_in_the_environment_cannot_be_removed(self, capsys):
        code, out, err = _run(["logout"], capsys)

        assert code == 1
        assert (
            "the token comes from the WORSAGA_TOKEN environment variable, "
            "which Worsaga cannot unset"
        ) in err
        assert os.environ["WORSAGA_TOKEN"]
        # Still worth saying where it is revoked: it is still in use.
        assert TOKEN_PAGE in out

    def test_the_stored_copy_still_goes_when_the_environment_has_another(
        self, stored, monkeypatch, capsys,
    ):
        monkeypatch.setenv("WORSAGA_TOKEN", "token-from-the-environment")

        code, out, err = _run(["logout"], capsys)

        assert code == 1
        assert "token" not in json.loads(stored.read_text())
        assert "Removed the stored token" in out
        assert "WORSAGA_TOKEN environment variable" in err

    def _refused_for(self, argv, external, stored, capsys):
        theirs = external.read_bytes()
        ours = stored.read_bytes()

        code, _, err = _run(argv, capsys)

        assert code == 1
        assert f"the token is in {external.resolve()}" in err
        assert "a credentials file Worsaga reads but did not create" in err
        assert external.read_bytes() == theirs
        # Not the file in use, so not the file the request was about.
        assert stored.read_bytes() == ours
        assert f"a token is also stored in {stored}" in err

    def test_a_credentials_file_named_by_the_environment_is_not_edited(
        self, stored, tmp_path, monkeypatch, capsys,
    ):
        external = _external_file(tmp_path)
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(external))

        self._refused_for(["logout"], external, stored, capsys)

    def test_a_credentials_file_named_on_the_command_line_is_not_edited(
        self, stored, tmp_path, capsys,
    ):
        external = _external_file(tmp_path)

        self._refused_for(
            ["--creds-path", str(external), "logout"], external, stored, capsys,
        )

    def test_another_file_with_no_token_leaves_nothing_in_use(
        self, stored, tmp_path, monkeypatch, capsys,
    ):
        external = _external_file(tmp_path, token=False)
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(external))
        ours = stored.read_bytes()

        code, out, _ = _run(["logout"], capsys)

        assert code == 0
        assert "nothing to remove" in out
        assert stored.read_bytes() == ours
        assert "It is not the one in use, so it was left alone" in out

    def test_a_named_file_that_is_not_there_is_still_the_only_one_read(
        self, stored, tmp_path, capsys,
    ):
        ours = stored.read_bytes()

        code, _, _ = _run(
            ["--creds-path", str(tmp_path / "missing.json"), "logout"], capsys,
        )

        assert code == 0
        assert stored.read_bytes() == ours

    def test_naming_worsagas_own_file_is_not_naming_somebody_elses(
        self, stored, monkeypatch, capsys,
    ):
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(stored))

        code, _, _ = _run(["logout"], capsys)

        assert code == 0
        assert "token" not in json.loads(stored.read_text())


class TestPurgeConfigIsTheSameOperation:
    def test_both_leave_the_same_file(self, stored, capsys):
        original = stored.read_bytes()
        _run(["logout"], capsys)
        after_logout = stored.read_bytes()
        stored.write_bytes(original)

        code, _, _ = _run(["purge", "--config", "--yes"], capsys)

        assert code == 0
        assert stored.read_bytes() == after_logout

    def test_both_refuse_the_same_credentials_file(
        self, stored, tmp_path, monkeypatch, capsys,
    ):
        external = _external_file(tmp_path)
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(external))
        theirs, ours = external.read_bytes(), stored.read_bytes()

        code, out, _ = _run(["purge", "--config", "--yes"], capsys)

        assert code == 1
        assert "a credentials file Worsaga reads but did not create" in out
        assert (external.read_bytes(), stored.read_bytes()) == (theirs, ours)

    def test_the_listing_says_what_cannot_be_removed(
        self, stored, monkeypatch, capsys,
    ):
        monkeypatch.setenv("WORSAGA_TOKEN", "token-from-the-environment")
        before = stored.read_bytes()

        code, out, _ = _run(["purge", "--config"], capsys)

        assert code == 0
        assert stored.read_bytes() == before
        assert "would remove the stored token" in out
        assert "cannot be removed from here" in out
        assert "WORSAGA_TOKEN" in out


class TestDemoMode:
    def test_a_demo_logout_reaches_no_credentials(self, stored, capsys):
        before = stored.read_bytes()

        code, out, _ = _run(["--demo", "logout"], capsys)

        assert code == 0
        assert stored.read_bytes() == before
        assert "Demo mode uses no credentials" in out
