"""Tests for ``worsaga logout``: the stored token goes, and nothing else.

``conftest.py`` points Worsaga's own config file into ``tmp_path`` and
sets ``WORSAGA_TOKEN`` in the environment. Most tests here remove that
variable first, because a token the environment supplies is the one
thing a logout cannot remove, and has tests of its own below.
"""

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from worsaga import autosync, config, credstore, purge, secureio
from worsaga import client as client_module
from worsaga.cache import CacheStore, default_cache_path
from worsaga.cli import main
from worsaga.config import default_downloads_dir
from worsaga.principal import scope_key
from worsaga.purge import ADDRESS_NOT_SHOWN
from worsaga.redact import REDACTED, decoded_readings
from worsaga.textindex import default_index_path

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

    def test_a_config_file_saved_with_a_byte_order_mark(self, stored, capsys):
        """Edited in Notepad, it is the same file, and the token still goes."""
        stored.write_bytes(b"\xef\xbb\xbf" + stored.read_bytes())

        code, out, err = _run(["logout"], capsys)

        assert code == 0
        assert json.loads(stored.read_text()) == {"url": SITE, "userid": 42}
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

    def test_a_config_that_cannot_be_parsed_is_refused_not_deleted(
        self, stored, capsys,
    ):
        """No rewriting it without its token, and no deleting the site with it."""
        stored.write_text('{"url": "' + SITE + '", "token": "' + STORED_TOKEN)
        before = stored.read_bytes()

        code, out, err = _run(["logout"], capsys)

        assert code == 1
        assert stored.read_bytes() == before
        assert "could not be read as a JSON object" in err
        assert "will not delete the whole file" in " ".join(err.split())
        # It may still hold a token that works, so where to revoke it is said.
        assert "still works on the server" in out
        assert STORED_TOKEN not in out + err

    def test_the_listing_says_a_config_that_cannot_be_parsed_is_refused(
        self, stored, capsys,
    ):
        stored.write_text("{not json")

        code, out, _ = _run(["purge", "--config"], capsys)

        assert code == 0
        assert "would NOT be removed" in out
        assert "could not be read as a JSON object" in out
        assert stored.read_text() == "{not json"

    def test_a_config_that_is_a_link_is_refused_not_followed(
        self, stored, tmp_path, capsys,
    ):
        target = tmp_path / "real-config.json"
        target.write_bytes(stored.read_bytes())
        stored.unlink()
        try:
            os.symlink(target, stored)
        except (OSError, NotImplementedError):
            pytest.skip("this platform will not create a symbolic link here")
        before = target.read_bytes()

        code, _, err = _run(["logout"], capsys)

        assert code == 1
        assert stored.is_symlink()
        assert target.read_bytes() == before
        assert "is a symbolic link" in err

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

    def test_another_file_in_use_with_no_token_is_still_not_a_logout(
        self, stored, tmp_path, monkeypatch, capsys,
    ):
        """Worsaga's own file still holds a token, and it is left: exit 1."""
        external = _external_file(tmp_path, token=False)
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(external))
        ours = stored.read_bytes()

        code, _, err = _run(["logout"], capsys)

        assert code == 1
        assert stored.read_bytes() == ours
        assert f"the credentials file in use, {external.resolve()}, holds no token" in err
        assert "It is not the one in use, so it was left alone" in err

    def test_another_file_in_use_and_no_token_anywhere_is_a_logout(
        self, tmp_path, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_TOKEN")
        external = _external_file(tmp_path, token=False)
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(external))

        code, out, _ = _run(["logout"], capsys)

        assert code == 0
        assert "nothing to remove" in out

    def test_a_named_file_that_is_not_there_is_still_the_only_one_read(
        self, stored, tmp_path, capsys,
    ):
        ours = stored.read_bytes()

        code, _, err = _run(
            ["--creds-path", str(tmp_path / "missing.json"), "logout"], capsys,
        )

        assert code == 1
        assert stored.read_bytes() == ours
        assert "is not there" in err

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


class TestOneOperationOneAnswer:
    """``logout`` and ``purge --config`` decide, refuse and advise alike."""

    def test_the_token_is_revoked_where_it_was_stored(
        self, stored, monkeypatch, capsys,
    ):
        monkeypatch.setenv("WORSAGA_URL", "https://elsewhere.test.invalid")
        original = stored.read_bytes()

        _, logout_out, _ = _run(["logout"], capsys)
        stored.write_bytes(original)
        _, purge_out, _ = _run(["purge", "--config", "--yes"], capsys)

        for out in (logout_out, purge_out):
            assert TOKEN_PAGE in out
            assert "elsewhere.test.invalid/user/managetoken.php" not in out

    def test_a_rewrite_that_fails_still_says_the_token_works(
        self, stored, monkeypatch, capsys,
    ):
        def refuse(path, data, **kwargs):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(config, "write_private_file", refuse)
        monkeypatch.setattr(purge, "_ON_WINDOWS", False)

        for argv in (["logout"], ["purge", "--config", "--yes"]):
            code, out, _ = _run(argv, capsys)
            assert code == 1, argv
            assert "still works on the server" in out, argv
            assert TOKEN_PAGE in out, argv

    def test_a_refused_purge_config_says_where_to_revoke_too(
        self, stored, tmp_path, monkeypatch, capsys,
    ):
        external = _external_file(tmp_path)
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(external))

        logout_code, logout_out, _ = _run(["logout"], capsys)
        purge_code, purge_out, _ = _run(["purge", "--config", "--yes"], capsys)

        assert logout_code == purge_code == 1
        for out in (logout_out, purge_out):
            assert "https://other.test.invalid/user/managetoken.php" in out

    def test_a_site_named_on_the_command_line_reaches_both(self, capsys):
        """The environment's token is used with the site given for the run."""
        school = "https://school.test.invalid"

        outputs = [
            _run(["--url", school, *argv], capsys)[1]
            for argv in (["logout"], ["purge", "--config", "--yes"])
        ]

        for out in outputs:
            assert f"{school}/user/managetoken.php" in out
            assert TOKEN_PAGE not in out

    def test_a_token_left_in_worsagas_file_is_revoked_on_its_own_site(
        self, stored, tmp_path, monkeypatch, capsys,
    ):
        """Another file is in use and holds none: the token at issue is ours."""
        monkeypatch.delenv("WORSAGA_URL")
        external = _external_file(tmp_path, token=False)
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(external))

        outputs = [
            _run(argv, capsys)[1]
            for argv in (["logout"], ["purge", "--config", "--yes"])
        ]

        for out in outputs:
            assert TOKEN_PAGE in out
            assert "other.test.invalid/user/managetoken.php" not in out

    @pytest.mark.parametrize("argv", [["logout"], ["purge", "--config", "--yes"]])
    def test_a_site_edited_after_setup_is_not_named(
        self, argv, memory_store, monkeypatch, capsys,
    ):
        """The entry was stored for the old site, which the file no longer says."""
        monkeypatch.delenv("WORSAGA_TOKEN")
        monkeypatch.delenv("WORSAGA_URL")
        service, user = credstore.entry_name(SITE, 42)
        memory_store.entries[(service, user)] = "token-stored-for-the-old-site"
        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "url": "https://renamed.test.invalid", "userid": 42,
            "token_store": "keyring",
            "token_entry": {"service": service, "username": user},
        }))

        code, out, _ = _run(argv, capsys)

        assert code == 0
        assert memory_store.entries == {}
        assert "renamed.test.invalid/user/managetoken.php" not in out
        assert "the Moodle site you set it up for" in out

    def test_the_old_site_is_named_when_it_is_given(
        self, memory_store, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_TOKEN")
        monkeypatch.delenv("WORSAGA_URL")
        service, user = credstore.entry_name(SITE, 42)
        memory_store.entries[(service, user)] = "token-stored-for-the-old-site"
        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "url": "https://renamed.test.invalid", "userid": 42,
            "token_store": "keyring",
            "token_entry": {"service": service, "username": user},
        }))

        _, out, _ = _run(["--url", SITE, "logout"], capsys)

        assert TOKEN_PAGE in out


class TestNoTokenIsPrinted:
    def test_a_credentials_file_named_after_its_token(
        self, tmp_path, monkeypatch, capsys,
    ):
        """The path is displayed everywhere; the token in it never is.

        Each command starts with nothing remembered, as it would in a
        process of its own: one that only passes because an earlier one
        registered the token proves nothing about itself.
        """
        from worsaga.redact import forget_secrets

        token = "0123456789abcdef" * 2
        monkeypatch.delenv("WORSAGA_TOKEN")
        creds = tmp_path / f"{token}.json"
        creds.write_text(json.dumps({"url": SITE, "token": token}))
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(creds))

        shown = []
        for argv in (
            ["--json", "config"], ["config"], ["--demo", "--json", "doctor"],
            ["logout"], ["--json", "logout"], ["purge", "--config"],
            ["purge", "--config", "--yes"],
        ):
            forget_secrets()
            _, out, err = _run(argv, capsys)
            shown.append(out + err)

        assert all(token not in text for text in shown)
        assert REDACTED in shown[0]


class TestTheTokenInTheCredentialStore:
    """The same rules when ``setup`` put the token in the system's store.

    Only the in-memory stand-in the suite provides is ever used here.
    """

    TOKEN = "0123456789abcdef" * 2

    def _pointing(self, monkeypatch, *, url=SITE):
        monkeypatch.delenv("WORSAGA_TOKEN")
        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(
            {"url": url, "userid": 42, "token_store": "keyring"},
        ))
        return path

    def _entry(self, url=SITE):
        return credstore.entry_name(config.canonical_moodle_url(url), 42)

    @pytest.mark.parametrize("argv", [["logout"], ["purge", "--config", "--yes"]])
    def test_both_remove_it_from_the_store_and_drop_the_note(
        self, argv, memory_store, monkeypatch, capsys,
    ):
        path = self._pointing(monkeypatch)
        memory_store.entries[self._entry()] = self.TOKEN

        code, out, err = _run(argv, capsys)

        assert code == 0
        assert memory_store.entries == {}
        assert json.loads(path.read_text()) == {"url": SITE, "userid": 42}
        assert TOKEN_PAGE in out
        assert self.TOKEN not in out + err

    @pytest.mark.parametrize("argv", [["logout"], ["purge", "--config", "--yes"]])
    def test_a_store_that_cannot_be_reached_fails_both_alike(
        self, argv, unusable_store, monkeypatch, capsys,
    ):
        path = self._pointing(monkeypatch)
        before = path.read_bytes()

        code, out, err = _run(argv, capsys)

        assert code == 1
        assert path.read_bytes() == before
        assert "cannot be reached" in " ".join((out + err).split())
        assert "still works on the server" in out
        # The store's token could not be read, so nothing says the address
        # beside it does not hold it: the page is described, not linked.
        assert TOKEN_PAGE not in out
        assert "profile menu > Preferences > Security keys" in out

    def test_a_token_only_the_store_holds_is_never_printed(
        self, memory_store, monkeypatch, capsys,
    ):
        """Each command starts with nothing remembered, as it would in a
        process of its own, and finds the token in the store itself."""
        from worsaga.redact import forget_secrets

        url = f"{SITE}/{self.TOKEN}"
        self._pointing(monkeypatch, url=url)
        memory_store.entries[self._entry(url)] = self.TOKEN

        shown = []
        for argv in (["purge", "--cache"], ["--json", "purge"], ["logout"]):
            forget_secrets()
            _, out, err = _run(argv, capsys)
            shown.append(out + err)

        assert "Current account:" in shown[0]
        assert all(self.TOKEN not in text for text in shown)
        # The address the token is pasted into is withheld whole, not
        # printed with the token struck out of it.
        assert "managetoken.php" not in shown[1] + shown[2]
        assert "profile menu > Preferences > Security keys" in shown[2]


class TestNoCopyIsLeftBehind:
    """A logout that would leave the token in another field removes nothing.

    The file is rewritten without its token and keeps every other field,
    so a copy pasted into one of them was reported removed, and then
    printed by the next command, which had nothing left to register it.
    """

    TOKEN = "0123456789abcdef" * 2

    def _owned(self, monkeypatch, content):
        monkeypatch.delenv("WORSAGA_TOKEN")
        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(content, indent=2))
        return path

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("url", f"{SITE}/{TOKEN}"),
            # The first character escaped: the same token to anything
            # that decodes the address.
            ("url", f"{SITE}/%30{TOKEN[1:]}"),
            ("token_backup", TOKEN),
            ("notes", {"pasted": [f"keep {TOKEN.upper()} safe"]}),
        ],
        ids=["site-address", "percent-escaped", "added-field", "nested-any-case"],
    )
    @pytest.mark.parametrize("argv", [["--json", "logout"], ["purge", "--config", "--yes"]])
    def test_a_copy_in_another_field_refuses_the_logout(
        self, monkeypatch, capsys, argv, field, value,
    ):
        content = {"url": SITE, "token": self.TOKEN, "userid": 42, field: value}
        path = self._owned(monkeypatch, content)
        before = path.read_bytes()

        code, out, err = _run(argv, capsys)

        assert code != 0
        assert path.read_bytes() == before
        shown = (out + err).replace('\\"', '"')
        assert f'"{field}"' in shown
        assert "nothing was removed" in shown
        assert self.TOKEN not in out + err
        assert self.TOKEN.upper() not in out + err

    def test_a_copy_of_the_stores_token_refuses_it_too(
        self, memory_store, monkeypatch, capsys,
    ):
        service, user = credstore.entry_name(SITE, 42)
        path = self._owned(monkeypatch, {
            "url": SITE, "userid": 42, "token_store": "keyring",
            "token_entry": {"service": service, "username": user},
            "token_backup": self.TOKEN,
        })
        memory_store.entries[(service, user)] = self.TOKEN
        before = path.read_bytes()

        code, out, err = _run(["--json", "logout"], capsys)

        assert code != 0
        assert memory_store.entries == {(service, user): self.TOKEN}
        assert path.read_bytes() == before
        assert '"token_backup"' in out.replace('\\"', '"')
        assert self.TOKEN not in out + err

    def test_a_field_without_the_token_is_kept_as_ever(self, monkeypatch, capsys):
        """Guards the guard: only a copy of the token stops a logout."""
        path = self._owned(monkeypatch, {
            "url": SITE, "token": self.TOKEN, "userid": 42,
            "note": "set up for the spring term",
        })

        code, _, _ = _run(["logout"], capsys)

        assert code == 0
        assert json.loads(path.read_text()) == {
            "url": SITE, "userid": 42, "note": "set up for the spring term",
        }


def _as_read(text):
    """*text* every way somebody reading it could take it.

    As printed, under every percent-decoding, in any letter case: the
    readings the check for a copy left behind takes, and so the ones in
    which nothing it found may be shown.
    """
    readings, _ = decoded_readings(text)
    return "\n".join(readings).casefold()


class TestWhatTheChecksFindIsNotPrinted:
    """An address that holds the token, or may, is withheld, not shown.

    The check for a copy left behind reads an address under every
    percent-decoding and in any letter case, and refuses the logout. The
    redactor strikes the spellings a token is written in, so an address
    with one of its characters escaped, or its letters changed, was then
    printed whole: as the site, as the page to revoke the token on, and as
    the current account. And a token the credential store could not hand
    over was never registered at all, so an address holding it went out
    as it was given.
    """

    TOKEN = "0123456789abcdef" * 2

    def _owned(self, monkeypatch, content):
        """Worsaga's own config file, and nothing in the environment."""
        for name in ("WORSAGA_TOKEN", "WORSAGA_URL", "WORSAGA_USERID"):
            monkeypatch.delenv(name)
        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(content, indent=2))
        return path

    @pytest.mark.parametrize(
        "address",
        [
            # An interior letter escaped: no run of the address as written
            # is the token, and it decodes to exactly the token.
            f"{SITE}/{TOKEN[:10]}%61{TOKEN[11:]}",
            f"{SITE}/{TOKEN.upper()}",
        ],
        ids=["interior-escape", "upper-case"],
    )
    @pytest.mark.parametrize(
        "argv",
        [
            ["logout"], ["--json", "logout"], ["purge", "--config", "--yes"],
            ["--json", "purge", "--config", "--yes"], ["--json", "purge"],
            ["purge", "--cache"],
        ],
    )
    def test_an_address_holding_the_token_is_withheld(
        self, monkeypatch, capsys, argv, address,
    ):
        path = self._owned(
            monkeypatch, {"url": address, "token": self.TOKEN, "userid": 42},
        )
        before = path.read_bytes()

        _, out, err = _run(argv, capsys)

        assert self.TOKEN not in _as_read(out + err)
        assert path.read_bytes() == before

    @pytest.mark.parametrize(
        "argv",
        [
            ["purge", "--config"], ["--json", "purge", "--config"],
            ["--json", "purge", "--cache"], ["purge", "--cache"], ["logout"],
            ["--json", "logout"],
        ],
    )
    def test_an_address_that_could_not_be_checked_is_withheld(
        self, unusable_store, monkeypatch, capsys, argv,
    ):
        """With the store out of reach its token is not known, and nor is
        whether an address given beside it holds it."""
        path = self._owned(
            monkeypatch, {"url": SITE, "userid": 42, "token_store": "keyring"},
        )
        before = path.read_bytes()

        _, out, err = _run(["--url", f"{SITE}/{self.TOKEN}", *argv], capsys)

        assert self.TOKEN not in _as_read(out + err)
        assert path.read_bytes() == before

    @pytest.mark.parametrize(
        "extra",
        [{}, {"token_backup": TOKEN}, "elsewhere"],
        ids=["plain", "copy-refused", "file-not-in-use"],
    )
    @pytest.mark.parametrize(
        "argv",
        [
            ["purge", "--config"], ["--json", "purge", "--config"],
            ["--json", "purge", "--config", "--yes"], ["logout"],
            ["--json", "logout"], ["--json", "purge", "--index"],
            ["purge", "--cache"], ["--json", "purge", "--state", "--yes"],
            ["--json", "purge"],
        ],
    )
    def test_a_token_only_the_logouts_own_look_finds_is_withheld_too(
        self, memory_store, monkeypatch, capsys, tmp_path, argv, extra,
    ):
        """The file names the site and the account and no longer says the
        token is in the store, but an entry for them is still there. The
        logout's own look in the store finds it; the address given beside
        it, with one letter escaped, is checked against it before it is
        shown, whether the logout goes ahead or is refused, and whatever
        the purge removes: the address is repeated either way."""
        content = {"url": SITE, "userid": 42}
        given = []
        if extra == "elsewhere":
            # Another credentials file is the one in use, so Worsaga's own
            # is left as it is, and so is its entry.
            other = tmp_path / "other.json"
            other.write_text(json.dumps({"url": SITE, "userid": 42}))
            given = ["--creds-path", str(other)]
        else:
            content.update(extra)
        self._owned(monkeypatch, content)
        memory_store.entries[credstore.entry_name(SITE, 42)] = self.TOKEN
        address = f"{SITE}/{self.TOKEN[:10]}%61{self.TOKEN[11:]}"

        _, out, err = _run(["--url", address, *given, *argv], capsys)

        assert self.TOKEN not in _as_read(out + err)

    @pytest.mark.parametrize("pointed", [False, True], ids=["unpointed", "pointed"])
    @pytest.mark.parametrize("argv, decisions", [
        (["--json", "purge", "--config"], 1), (["--json", "purge"], 1),
        (["--json", "purge", "--index"], 1), (["--json", "logout"], 1),
        (["--json", "purge", "--config", "--yes"], 2),
    ])
    def test_the_entry_is_asked_for_once_per_decision(
        self, memory_store, monkeypatch, capsys, argv, decisions, pointed,
    ):
        """The look that screens addresses is the one the logout goes by.

        A run decides again what it removes, and asks again for that. The
        removal's own reads, before and after it, are the removal's.
        """
        content = {"url": SITE, "userid": 42}
        if pointed:
            content["token_store"] = "keyring"
        self._owned(monkeypatch, content)
        entry = credstore.entry_name(SITE, 42)
        memory_store.entries[entry] = self.TOKEN

        _run(argv, capsys)

        calls = memory_store.calls
        removal = None
        if ("delete", *entry) in calls:
            # The removal looks just before it removes, and after.
            removal = calls.index(("delete", *entry)) - 1
            assert calls[removal] == ("get", *entry)
        asked = [call for call in calls[:removal] if call == ("get", *entry)]
        assert len(asked) == decisions

    def test_an_entry_left_for_a_file_not_in_use_is_not_a_logout(
        self, memory_store, monkeypatch, capsys, tmp_path,
    ):
        """Another credentials file is in use and holds no token, and
        Worsaga's own no longer says its token is in the store, where an
        entry for its site and user id still is. Nothing here removes it,
        so the logout says where it is and does not say it logged out."""
        self._owned(monkeypatch, {"url": SITE, "userid": 42})
        entry = credstore.entry_name(SITE, 42)
        memory_store.entries[entry] = self.TOKEN
        other = tmp_path / "other.json"
        other.write_text(json.dumps({"url": SITE, "userid": 42}))

        code, out, err = _run(
            ["--creds-path", str(other), "--json", "logout"], capsys,
        )

        assert code == 1
        result = json.loads(out)
        assert result["logged_out"] is False
        assert result["refused"] is True
        assert result["token_stored"] is True
        assert f"'{entry[0]}' for '{entry[1]}'" in result["error"]
        assert "It is not the one in use, so it was left alone" in result["error"]
        assert memory_store.entries == {entry: self.TOKEN}
        assert self.TOKEN not in out + err

    @pytest.mark.parametrize("json_flag", [["--json"], []], ids=["json", "text"])
    def test_that_entry_is_revoked_on_its_own_site(
        self, memory_store, monkeypatch, capsys, tmp_path, json_flag,
    ):
        """The file in use names another site and holds no token. The
        only token found is the entry for Worsaga's own file, and that is
        the one revoked: on the site it was stored for, not on the site
        of a file that holds nothing."""
        self._owned(monkeypatch, {"url": SITE, "userid": 42})
        memory_store.entries[credstore.entry_name(SITE, 42)] = self.TOKEN
        other = tmp_path / "other.json"
        other.write_text(json.dumps({"url": "https://other.test.invalid", "userid": 9}))

        code, out, _ = _run(["--creds-path", str(other), *json_flag, "logout"], capsys)

        assert code == 1
        if json_flag:
            assert json.loads(out)["revoke_url"] == TOKEN_PAGE
        assert TOKEN_PAGE in out
        assert "other.test.invalid/user/managetoken.php" not in out

    def test_an_entry_whose_site_is_not_known_names_no_page(
        self, memory_store, monkeypatch, capsys, tmp_path,
    ):
        """Worsaga's own file records an entry made for another site than
        the one it now gives, and no site named for the run is that one:
        no page is named, rather than either file's site."""
        service, user = credstore.entry_name(SITE, 42)
        self._owned(monkeypatch, {
            "url": "https://renamed.test.invalid", "userid": 42,
            "token_entry": {"service": service, "username": user},
        })
        memory_store.entries[(service, user)] = self.TOKEN
        other = tmp_path / "other.json"
        other.write_text(json.dumps({"url": "https://other.test.invalid", "userid": 9}))

        code, out, _ = _run(
            ["--creds-path", str(other), "--json", "logout"], capsys,
        )

        assert code == 1
        assert json.loads(out)["revoke_url"] == ""
        assert "managetoken.php" not in out

    def test_an_entry_worsagas_own_file_leads_to_is_revoked_on_its_site(
        self, memory_store, monkeypatch, capsys,
    ):
        """In use, and with no token named in it: the entry for its site
        and user id is what the logout removes, whatever site the run was
        given."""
        self._owned(monkeypatch, {"url": SITE, "userid": 42})
        entry = credstore.entry_name(SITE, 42)
        memory_store.entries[entry] = self.TOKEN

        code, out, _ = _run(
            ["--url", "https://school.test.invalid", "--json", "logout"], capsys,
        )

        assert code == 0
        assert memory_store.entries == {}
        assert json.loads(out)["revoke_url"] == TOKEN_PAGE

    @pytest.mark.parametrize(
        "pointer", [{}, {"token_store": "keyring"}], ids=["unmarked", "pointing"],
    )
    def test_one_entry_two_files_name_is_asked_for_once_and_described_once(
        self, memory_store, monkeypatch, capsys, tmp_path, pointer,
    ):
        """The file in use keeps its token in the entry Worsaga's own file
        leads to as well, whether or not Worsaga's own says the token is
        there. One entry, one question to the store, and it is not then
        also called a token that is not in use."""
        self._owned(monkeypatch, {"url": SITE, "userid": 42, **pointer})
        entry = credstore.entry_name(SITE, 42)
        memory_store.entries[entry] = self.TOKEN
        other = tmp_path / "other.json"
        other.write_text(json.dumps(
            {"url": SITE, "userid": 42, "token_store": "keyring"},
        ))

        code, out, err = _run(
            ["--creds-path", str(other), "--json", "logout"], capsys,
        )

        assert code == 1
        result = json.loads(out)
        assert memory_store.calls.count(("get", *entry)) == 1
        assert "points to a token in the operating system's credential store" in result["error"]
        assert "not the one in use" not in result["error"]
        assert result["revoke_url"] == TOKEN_PAGE
        assert memory_store.entries == {entry: self.TOKEN}
        assert self.TOKEN not in out + err

    def test_removing_the_file_alone_is_not_offered_for_a_store_entry(
        self, memory_store, monkeypatch, capsys, tmp_path,
    ):
        """The file in use only points to the store. Deleting that file
        alone leaves the token in the store, and Worsaga's own file leads
        the next run straight back to it: the entry has to go."""
        self._owned(
            monkeypatch,
            {"url": SITE, "userid": 42, "token_store": "keyring"},
        )
        entry = credstore.entry_name(SITE, 42)
        memory_store.entries[entry] = self.TOKEN
        other = tmp_path / "other.json"
        other.write_text(json.dumps(
            {"url": SITE, "userid": 42, "token_store": "keyring"},
        ))

        code, out, _ = _run(
            ["--creds-path", str(other), "--json", "logout"], capsys,
        )

        assert code == 1
        error = json.loads(out)["error"]
        assert "credential manager, or the file" not in error
        assert "Remove that entry" in error

    def test_a_copy_written_in_worsagas_own_file_is_still_a_second_token(
        self, memory_store, monkeypatch, capsys, tmp_path,
    ):
        """Guards the guard: a pointer to the shared entry is no second
        token, a token written beside it is."""
        copy = "fedcba9876543210" * 2
        self._owned(monkeypatch, {
            "url": SITE, "userid": 42, "token_store": "keyring", "token": copy,
        })
        entry = credstore.entry_name(SITE, 42)
        memory_store.entries[entry] = self.TOKEN
        other = tmp_path / "other.json"
        other.write_text(json.dumps(
            {"url": SITE, "userid": 42, "token_store": "keyring"},
        ))

        code, out, err = _run(
            ["--creds-path", str(other), "--json", "logout"], capsys,
        )

        assert code == 1
        assert "It is not the one in use, so it was left alone" in json.loads(out)["error"]
        assert copy not in out + err

    def test_the_only_token_found_is_revoked_where_it_was_stored(
        self, memory_store, monkeypatch, capsys, tmp_path,
    ):
        """The file in use says its token is in the store, and the store,
        asked, has nothing in that entry. The token logout found is the
        one Worsaga's own file leads to, and that site is the one named,
        not the site of a file that holds nothing."""
        self._owned(monkeypatch, {"url": SITE, "userid": 42})
        memory_store.entries[credstore.entry_name(SITE, 42)] = self.TOKEN
        other = tmp_path / "other.json"
        other.write_text(json.dumps({
            "url": "https://other.test.invalid", "userid": 9,
            "token_store": "keyring",
        }))

        code, out, _ = _run(
            ["--creds-path", str(other), "--json", "logout"], capsys,
        )

        assert code == 1
        assert json.loads(out)["revoke_url"] == TOKEN_PAGE
        assert "other.test.invalid/user/managetoken.php" not in out

    @staticmethod
    def _logout_answer(out, argv):
        """The logout's answer, from ``logout`` or ``purge --config``."""
        result = json.loads(out)
        if argv[1] == "purge":
            target = next(t for t in result["targets"] if t["name"] == "config")
            result = target["logout"]
        return result

    @pytest.mark.parametrize(
        "argv",
        [["--json", "logout"], ["--json", "purge", "--config", "--yes"]],
        ids=["logout", "purge-config"],
    )
    def test_a_copy_beside_a_shared_entry_does_not_hide_that_entry(
        self, memory_store, monkeypatch, capsys, tmp_path, argv,
    ):
        """The file in use keeps its token in the entry Worsaga's own file
        leads to, and a copy of a token in itself besides. A run uses the
        store's, so the advice names that entry as well as the copy:
        deleting the copy alone leaves the token in use where it is."""
        self._owned(monkeypatch, {"url": SITE, "userid": 42, "token_store": "keyring"})
        entry = credstore.entry_name(SITE, 42)
        memory_store.entries[entry] = self.TOKEN
        copy = "fedcba9876543210" * 2
        other = tmp_path / "other.json"
        other.write_text(json.dumps({
            "url": SITE, "userid": 42, "token_store": "keyring", "token": copy,
        }))

        code, out, err = _run(["--creds-path", str(other), *argv], capsys)

        assert code == 1
        result = self._logout_answer(out, argv)
        error = " ".join(result["error"].split())
        # The entry in use, said once, and the copy in the file.
        assert error.count(f"'{entry[0]}' for '{entry[1]}'") == 1
        assert "uses before the file's own copy" in error
        assert 'the "token" entry' in error
        assert "not the one in use" not in error
        assert result["revoke_url"] == TOKEN_PAGE
        assert memory_store.entries == {entry: self.TOKEN}
        assert self.TOKEN not in out + err
        assert copy not in out + err

    @pytest.mark.parametrize(
        "argv",
        [["--json", "logout"], ["--json", "purge", "--config", "--yes"]],
        ids=["logout", "purge-config"],
    )
    def test_an_entry_the_store_says_is_empty_is_not_one_to_remove(
        self, memory_store, monkeypatch, capsys, tmp_path, argv,
    ):
        """The file in use points to an entry the store, asked, has
        nothing in. The advice says so, rather than telling the user to
        remove a token that is not there; the logout is still refused,
        since the file is not Worsaga's to edit."""
        self._owned(monkeypatch, {"url": SITE, "userid": 42})
        memory_store.entries[credstore.entry_name(SITE, 42)] = self.TOKEN
        other = tmp_path / "other.json"
        other.write_text(json.dumps({
            "url": "https://other.test.invalid", "userid": 9,
            "token_store": "keyring",
        }))
        theirs = credstore.entry_name("https://other.test.invalid", 9)

        code, out, err = _run(["--creds-path", str(other), *argv], capsys)

        assert code == 1
        result = self._logout_answer(out, argv)
        error = " ".join(result["error"].split())
        assert f"'{theirs[0]}' for '{theirs[1]}'" in error
        assert "has no token in that entry" in error
        assert "Remove that entry" not in error
        assert result["refused"] is True
        assert result["revoke_url"] == TOKEN_PAGE
        assert self.TOKEN not in out + err

    @pytest.mark.parametrize(
        "argv",
        [["--json", "logout"], ["--json", "purge", "--config", "--yes"]],
        ids=["logout", "purge-config"],
    )
    def test_an_empty_entry_in_worsagas_own_file_is_not_the_site_named(
        self, memory_store, monkeypatch, capsys, argv,
    ):
        """Worsaga's own file, the one in use, points to an entry for one
        site that the store has nothing in, while the environment gives
        the token and the site a run uses. That token is the one at issue,
        and its site is the one named, not the site of an empty entry."""
        self._owned(monkeypatch, {
            "url": "https://other.test.invalid", "userid": 9,
            "token_store": "keyring",
        })
        monkeypatch.setenv("WORSAGA_URL", SITE)
        monkeypatch.setenv("WORSAGA_TOKEN", self.TOKEN)
        assert config.MoodleConfig.load().url == SITE

        code, out, err = _run(argv, capsys)

        assert code == 1
        result = self._logout_answer(out, argv)
        assert result["revoke_url"] == TOKEN_PAGE
        assert "other.test.invalid/user/managetoken.php" not in out
        assert "WORSAGA_TOKEN" in result["error"]
        assert self.TOKEN not in out + err

    @pytest.mark.parametrize(
        "argv",
        [["--json", "logout"], ["--json", "purge", "--config", "--yes"]],
        ids=["logout", "purge-config"],
    )
    def test_with_no_other_token_the_empty_entrys_own_site_is_named(
        self, memory_store, monkeypatch, capsys, argv,
    ):
        """Guards the guard: with nothing in the environment's token
        either, no token is in use, and the one the entry once held was
        stored for the file's own site - not the site the environment
        names."""
        self._owned(monkeypatch, {"url": SITE, "userid": 42, "token_store": "keyring"})
        monkeypatch.setenv("WORSAGA_URL", "https://other.test.invalid")

        code, out, _ = _run(argv, capsys)

        assert code == 1
        assert self._logout_answer(out, argv)["revoke_url"] == TOKEN_PAGE
        assert "other.test.invalid/user/managetoken.php" not in out

    @pytest.mark.parametrize(
        "argv",
        [["--json", "logout"], ["--json", "purge", "--config", "--yes"]],
        ids=["logout", "purge-config"],
    )
    def test_nor_is_another_site_named_for_a_file_of_the_users(
        self, memory_store, monkeypatch, capsys, tmp_path, argv,
    ):
        """The same for a credentials file Worsaga did not write: with no
        token anywhere, the one its empty entry once held is the one there
        is to revoke, and not on the site the environment names."""
        other = tmp_path / "other.json"
        other.write_text(json.dumps({
            "url": SITE, "userid": 42, "token_store": "keyring",
        }))
        monkeypatch.delenv("WORSAGA_TOKEN")
        monkeypatch.setenv("WORSAGA_URL", "https://other.test.invalid")

        code, out, _ = _run(["--creds-path", str(other), *argv], capsys)

        assert code == 1
        assert self._logout_answer(out, argv)["revoke_url"] == TOKEN_PAGE
        assert "other.test.invalid/user/managetoken.php" not in out

    @pytest.mark.parametrize(
        "argv",
        [["--json", "logout"], ["--json", "purge", "--config", "--yes"]],
        ids=["logout", "purge-config"],
    )
    def test_nor_is_worsagas_own_site_when_its_entry_is_empty_as_well(
        self, memory_store, monkeypatch, capsys, tmp_path, argv,
    ):
        """Two files, two sites, and nothing in either's entry: the file in
        use is the one that says where a token would be revoked."""
        self._owned(monkeypatch, {
            "url": "https://other.test.invalid", "userid": 9,
            "token_store": "keyring",
        })
        monkeypatch.delenv("WORSAGA_URL", raising=False)
        used = tmp_path / "used.json"
        used.write_text(json.dumps({
            "url": SITE, "userid": 42, "token_store": "keyring",
        }))

        _, out, _ = _run(["--creds-path", str(used), *argv], capsys)

        assert self._logout_answer(out, argv)["revoke_url"] == TOKEN_PAGE

        # Guards the guard: with a token in the entry of Worsaga's own, it
        # is the one there is to revoke.
        memory_store.entries[
            credstore.entry_name("https://other.test.invalid", 9)
        ] = self.TOKEN
        _, out, _ = _run(["--creds-path", str(used), *argv], capsys)
        assert "other.test.invalid" in self._logout_answer(out, argv)["revoke_url"]

    def test_a_config_pointing_to_an_empty_entry_holds_no_token(
        self, memory_store, monkeypatch, capsys, tmp_path,
    ):
        """Worsaga's own file, behind another in use, points to an entry
        the store was asked about and has nothing in. The logout said a
        token was also stored there."""
        self._owned(monkeypatch, {
            "url": SITE, "userid": 42, "token_store": "keyring",
        })
        other = tmp_path / "other.json"
        other.write_text(json.dumps({"url": SITE, "userid": 9}))
        argv = ["--creds-path", str(other), "--json", "logout"]

        code, out, _ = _run(argv, capsys)

        assert code == 0
        result = json.loads(out)
        assert result["token_stored"] is False
        assert "also stored" not in out

        # Guards the guard: with a token in that entry, there is one.
        memory_store.entries[credstore.entry_name(SITE, 42)] = self.TOKEN
        code, out, _ = _run(argv, capsys)
        assert code == 1
        assert json.loads(out)["token_stored"] is True
        assert "also stored" in out

    @pytest.mark.parametrize(
        "argv",
        [["--json", "logout"], ["--json", "purge", "--config", "--yes"]],
        ids=["logout", "purge-config"],
    )
    def test_a_token_written_in_a_file_pointing_to_an_empty_entry_is_still_its_own(
        self, memory_store, monkeypatch, capsys, argv,
    ):
        """Guards the guard: a file that points to an empty entry and holds
        a token itself is still where the token at issue was stored, and
        that site is the one named."""
        self._owned(monkeypatch, {
            "url": SITE, "userid": 9, "token_store": "keyring",
            "token": "fedcba9876543210" * 2,
        })
        monkeypatch.setenv("WORSAGA_URL", "https://other.test.invalid")
        monkeypatch.setenv("WORSAGA_TOKEN", self.TOKEN)

        _, out, _ = _run(argv, capsys)

        assert self._logout_answer(out, argv)["revoke_url"] == TOKEN_PAGE
        assert "other.test.invalid/user/managetoken.php" not in out

    @pytest.mark.parametrize(
        "argv",
        [["--json", "logout"], ["--json", "purge", "--config", "--yes"]],
        ids=["logout", "purge-config"],
    )
    def test_a_store_that_cannot_say_leaves_both_named(
        self, unusable_store, monkeypatch, capsys, tmp_path, argv,
    ):
        """Guards the guard: with the store out of reach, the entry the
        file in use points to may hold the token a run uses, and is named
        beside the copy the file holds."""
        self._owned(monkeypatch, {"url": SITE, "userid": 42})
        other = tmp_path / "other.json"
        other.write_text(json.dumps({
            "url": SITE, "userid": 42, "token_store": "keyring",
            "token": "fedcba9876543210" * 2,
        }))
        entry = credstore.entry_name(SITE, 42)

        code, out, _ = _run(["--creds-path", str(other), *argv], capsys)

        assert code == 1
        error = " ".join(self._logout_answer(out, argv)["error"].split())
        assert f"'{entry[0]}' for '{entry[1]}'" in error
        assert 'the "token" entry' in error

    @pytest.mark.parametrize(
        "argv",
        [
            ["--json", "purge", "--index"], ["purge", "--index"],
            ["--json", "purge", "--index", "--yes"],
            ["--json", "purge", "--index", "--all-accounts"],
            ["--json", "purge", "--cache", "--index", "--all-accounts", "--yes"],
        ],
    )
    def test_an_address_a_store_repeats_is_withheld_with_the_account(
        self, monkeypatch, capsys, argv,
    ):
        """Every place the result names the site: each account's rows,
        what stays, what is done, and why not, as well as the account."""
        from worsaga.textindex import TextIndexStore

        address = f"{SITE}/{self.TOKEN[:10]}%61{self.TOKEN[11:]}"
        monkeypatch.setenv("WORSAGA_URL", address)
        monkeypatch.setenv("WORSAGA_TOKEN", self.TOKEN)
        monkeypatch.setenv("WORSAGA_USERID", "42")
        for user in (42, 77):
            with CacheStore() as cache:
                scope = scope_key(address, user)
                cache.begin_immediate()
                cache.bind_principal(scope, user)
                cache.upsert_item(
                    scope, "files", "file:1", "fp", {"title": "notes"},
                    now=int(time.time()),
                )
                cache.commit()
            with TextIndexStore() as store:
                scope = scope_key(address, user)
                store.bind_principal(scope, user)
                store.upsert_document(
                    scope, "doc:1", "fp1", {"course_id": 1, "file_name": "a.pdf"},
                    [(1, "elasticity")],
                )

        _, out, err = _run(argv, capsys)

        # The other account is still described, only not its address.
        assert "user id 77" in out + err or '"user_id": 77' in out
        assert ADDRESS_NOT_SHOWN in out + err
        assert self.TOKEN not in _as_read(out + err)

    def test_the_run_still_goes_by_the_address_it_withholds(
        self, monkeypatch, capsys,
    ):
        """Guards the guard: only what is shown changes, not what is done."""
        from worsaga.textindex import TextIndexStore

        address = f"{SITE}/{self.TOKEN[:10]}%61{self.TOKEN[11:]}"
        monkeypatch.setenv("WORSAGA_URL", address)
        monkeypatch.setenv("WORSAGA_TOKEN", self.TOKEN)
        monkeypatch.setenv("WORSAGA_USERID", "42")
        for user in (42, 77):
            with TextIndexStore() as store:
                scope = scope_key(address, user)
                store.bind_principal(scope, user)
                store.upsert_document(
                    scope, "doc:1", "fp1", {"course_id": 1, "file_name": "a.pdf"},
                    [(1, "elasticity")],
                )

        code, out, _ = _run(["--json", "purge", "--index", "--yes"], capsys)

        assert code == 0
        result = json.loads(out)
        groups = result["targets"][0]["contents"]
        assert [group["result"] for group in groups if group["selected"]] == [
            "removed",
        ]
        conn = sqlite3.connect(default_index_path())
        try:
            left = {
                row[0] for row in conn.execute("SELECT site FROM documents")
            }
        finally:
            conn.close()
        assert left == {scope_key(address, 77)}

    def test_a_withheld_site_still_leaves_the_account_and_the_advice(
        self, unusable_store, monkeypatch, capsys,
    ):
        """Guards the guard: what is withheld is the address, and only that."""
        self._owned(
            monkeypatch, {"url": SITE, "userid": 42, "token_store": "keyring"},
        )

        _, out, _ = _run(["purge", "--cache", "--config", "--yes"], capsys)

        assert "Current account:" in out
        assert "user id 42" in out
        assert SITE not in out
        assert "profile menu > Preferences > Security keys" in out

    def test_a_clean_address_is_shown_when_the_store_answers(
        self, memory_store, monkeypatch, capsys,
    ):
        """Guards the guard: an address that was checked is shown as ever."""
        self._owned(
            monkeypatch, {"url": SITE, "userid": 42, "token_store": "keyring"},
        )
        memory_store.entries[credstore.entry_name(SITE, 42)] = self.TOKEN

        _, out, _ = _run(["purge", "--cache", "--config", "--yes"], capsys)

        assert f"Current account: {SITE}, user id 42." in out
        assert TOKEN_PAGE in out

    def test_a_copy_is_found_with_the_token_the_preview_read(
        self, memory_store, monkeypatch, capsys,
    ):
        """The look for a copy left behind does not ask the store again.

        It asked, and a failure was taken for "nothing to compare with":
        a store that answered the first looks and then failed let the
        logout remove the store's token and keep the copy in the file.
        """
        service, user = credstore.entry_name(SITE, 42)
        path = self._owned(monkeypatch, {
            "url": SITE, "userid": 42, "token_store": "keyring",
            "token_entry": {"service": service, "username": user},
            "token_backup": self.TOKEN,
        })
        memory_store.entries[(service, user)] = self.TOKEN
        before = path.read_bytes()
        answered = []
        real_get = memory_store.get_password

        def answers_twice(service, username):
            answered.append(username)
            if len(answered) > 2:
                raise RuntimeError("the store went away")
            return real_get(service, username)

        monkeypatch.setattr(memory_store, "get_password", answers_twice)

        code, out, err = _run(["--json", "logout"], capsys)

        assert code != 0
        result = json.loads(out)
        assert result["logged_out"] is False
        assert result["refused"] is True
        assert '"token_backup"' in result["error"]
        assert memory_store.entries == {(service, user): self.TOKEN}
        assert path.read_bytes() == before
        assert self.TOKEN not in out + err


class TestDemoMode:
    def test_a_demo_logout_reaches_no_credentials(self, stored, capsys):
        before = stored.read_bytes()

        code, out, _ = _run(["--demo", "logout"], capsys)

        assert code == 0
        assert stored.read_bytes() == before
        assert "Demo mode uses no credentials" in out
