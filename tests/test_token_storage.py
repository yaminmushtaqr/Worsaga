"""Where the token is kept: the credential store, the config file, or both.

Every test runs against the in-memory store from ``conftest.py`` (or
none at all), never the store of the machine the suite runs on. The
config file is the one ``conftest.py`` redirects into ``tmp_path``.
"""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from worsaga import config, credstore, purge
from worsaga.cli import main
from worsaga.config import MoodleConfig
from worsaga.redact import known_secrets

SITE = "https://moodle.test.invalid"
STORE_TOKEN = "token-kept-in-the-store-0001"
FILE_TOKEN = "token-kept-in-the-file-0002"
SERVICE = f"worsaga:{SITE}"
USER = "user id 42"


@pytest.fixture
def no_env_token(monkeypatch):
    monkeypatch.delenv("WORSAGA_TOKEN")
    monkeypatch.delenv("WORSAGA_URL")
    monkeypatch.delenv("WORSAGA_USERID")


@pytest.fixture
def config_path():
    path = Path(config.DEFAULT_CONFIG_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _write(path, **content):
    path.write_text(json.dumps(content, indent=2))
    return path


def _run(argv, capsys, *, stdin_tty=None):
    code = 0
    try:
        main(argv)
    except SystemExit as exc:
        code = exc.code or 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


# ── Loading ───────────────────────────────────────────────────────


class TestLoadingFromTheStore:
    def test_a_file_pointing_to_the_store_gets_the_token_from_it(
        self, memory_store, no_env_token, config_path,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        loaded = MoodleConfig.load()

        assert loaded.token == STORE_TOKEN
        assert loaded.url == SITE
        assert loaded.userid == 42

    def test_the_token_from_the_store_is_registered_for_redaction(
        self, memory_store, no_env_token, config_path,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        MoodleConfig.load()

        assert STORE_TOKEN in known_secrets()

    def test_the_entry_is_found_from_the_configuration_alone(
        self, memory_store, no_env_token, config_path,
    ):
        """A hand-edited trailing slash or capitalised host still finds it."""
        _write(
            config_path, url="https://MOODLE.test.invalid/", userid=42,
            token_store="keyring",
        )
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        assert MoodleConfig.load().token == STORE_TOKEN

    def test_another_account_on_the_same_site_is_another_entry(
        self, memory_store, no_env_token, config_path,
    ):
        _write(config_path, url=SITE, userid=43, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        with pytest.raises(ValueError, match="no entry"):
            MoodleConfig.load()

    def test_the_environment_still_comes_first(
        self, memory_store, monkeypatch, config_path,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN
        monkeypatch.setenv("WORSAGA_TOKEN", "token-from-the-environment")

        assert MoodleConfig.load().token == "token-from-the-environment"
        # Not even asked: the token was already settled.
        assert memory_store.calls == []

    def test_an_argument_still_comes_first(
        self, memory_store, no_env_token, config_path,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        assert MoodleConfig.load(token="token-as-an-argument").token == (
            "token-as-an-argument"
        )

    def test_a_plain_file_never_asks_the_store(
        self, memory_store, no_env_token, config_path,
    ):
        """No marker, no lookup: a locked keychain cannot break a file
        configuration it has nothing to do with."""
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        assert MoodleConfig.load().token == FILE_TOKEN
        assert memory_store.calls == []

    def test_a_token_in_both_places_comes_from_the_store(
        self, memory_store, no_env_token, config_path,
    ):
        _write(
            config_path, url=SITE, userid=42, token=FILE_TOKEN,
            token_store="keyring",
        )
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        assert MoodleConfig.load().token == STORE_TOKEN

    def test_the_file_copy_is_used_when_the_store_cannot_answer(
        self, unusable_store, no_env_token, config_path,
    ):
        _write(
            config_path, url=SITE, userid=42, token=FILE_TOKEN,
            token_store="keyring",
        )

        assert MoodleConfig.load().token == FILE_TOKEN

    def test_no_store_and_no_copy_is_a_clear_error(
        self, unusable_store, no_env_token, config_path,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")

        with pytest.raises(ValueError) as caught:
            MoodleConfig.load()

        message = str(caught.value)
        assert "credential store" in message
        assert "could not be read" in message
        assert "WORSAGA_TOKEN" in message

    def test_a_backend_error_reaches_the_caller_without_the_token(
        self, memory_store, no_env_token, config_path,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.fail_on["get"] = RuntimeError(
            f"keychain locked while holding {FILE_TOKEN}"
        )
        # The file's own token is registered first, as it always was.
        config_path.write_text(json.dumps({
            "url": SITE, "userid": 42, "token_store": "keyring",
        }))

        with pytest.raises(ValueError) as caught:
            MoodleConfig.load()

        assert "keychain locked" in str(caught.value)
        assert caught.value.__context__ is None

    def test_the_mcp_server_reads_it_the_same_way(
        self, memory_store, no_env_token, config_path,
    ):
        """No change there: it loads through MoodleConfig.load()."""
        pytest.importorskip("mcp")
        from worsaga import mcp_server

        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        mcp_server._arm_redaction()

        assert STORE_TOKEN in known_secrets()


# ── Writing, moving, removing ─────────────────────────────────────


class TestWritingTheConfig:
    def test_keyring_storage_keeps_the_token_out_of_the_file(
        self, memory_store, config_path,
    ):
        MoodleConfig.write_config(
            SITE, STORE_TOKEN, 42, token_storage="keyring",
        )

        assert json.loads(config_path.read_text()) == {
            "url": SITE, "userid": 42, "token_store": "keyring",
        }
        assert STORE_TOKEN not in config_path.read_text()
        assert memory_store.entries == {(SERVICE, USER): STORE_TOKEN}

    def test_a_refusing_store_writes_nothing_at_all(
        self, memory_store, config_path,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        before = config_path.read_bytes()
        memory_store.fail_on["set"] = RuntimeError("no")

        with pytest.raises(credstore.CredentialStoreError):
            MoodleConfig.write_config(
                SITE, STORE_TOKEN, 42, token_storage="keyring",
            )

        assert config_path.read_bytes() == before

    def test_file_storage_is_unchanged(self, memory_store, config_path):
        MoodleConfig.write_config(SITE, FILE_TOKEN, 42)

        assert json.loads(config_path.read_text())["token"] == FILE_TOKEN
        assert memory_store.calls == []


class TestMovingTheToken:
    def test_the_token_moves_and_everything_else_stays(
        self, memory_store, config_path,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN, extra="kept")

        result = config.move_token_to_store()

        assert result["moved"] is True
        assert memory_store.entries == {(SERVICE, USER): FILE_TOKEN}
        assert json.loads(config_path.read_text()) == {
            "url": SITE, "userid": 42, "extra": "kept",
            "token_store": "keyring",
        }

    def test_the_store_is_written_and_read_back_before_the_file_changes(
        self, memory_store, config_path, monkeypatch,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        order = []
        real = config.write_private_file
        monkeypatch.setattr(
            config, "write_private_file",
            lambda *a, **k: (order.append("file"), real(*a, **k))[1],
        )
        real_set = memory_store.set_password
        monkeypatch.setattr(
            memory_store, "set_password",
            lambda *a: (order.append("store"), real_set(*a))[1],
        )

        config.move_token_to_store()

        assert order == ["store", "file"]

    def test_a_store_that_refuses_leaves_the_file_alone(
        self, memory_store, config_path,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        before = config_path.read_bytes()
        memory_store.fail_on["set"] = RuntimeError("Prompt dismissed")

        with pytest.raises(credstore.CredentialStoreError):
            config.move_token_to_store()

        assert config_path.read_bytes() == before

    def test_no_store_leaves_the_file_alone_and_says_how_to_get_one(
        self, config_path,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        before = config_path.read_bytes()

        with pytest.raises(ValueError) as caught:
            config.move_token_to_store()

        assert config_path.read_bytes() == before
        assert "secure" in str(caught.value)

    def test_a_file_that_cannot_be_rewritten_leaves_both_copies(
        self, memory_store, config_path, monkeypatch,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)

        def refuse(*args, **kwargs):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(config, "write_private_file", refuse)

        with pytest.raises(OSError, match="both hold the same token"):
            config.move_token_to_store()

        assert memory_store.entries == {(SERVICE, USER): FILE_TOKEN}
        assert json.loads(config_path.read_text())["token"] == FILE_TOKEN

    def test_a_different_token_already_in_use_is_not_overwritten(
        self, memory_store, config_path,
    ):
        _write(
            config_path, url=SITE, userid=42, token=FILE_TOKEN,
            token_store="keyring",
        )
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        with pytest.raises(ValueError, match="different token"):
            config.move_token_to_store()

        assert memory_store.entries[(SERVICE, USER)] == STORE_TOKEN

    def test_nothing_to_move_once_it_has_moved(self, memory_store, config_path):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        config.move_token_to_store()

        result = config.move_token_to_store()

        assert result["moved"] is False
        assert result["already"] is True


class TestRemovingTheFilesToken:
    def test_the_note_about_the_store_stays_unless_asked(self, config_path):
        _write(config_path, url=SITE, userid=42, token_store="keyring")

        assert config.remove_stored_token(config_path) is False
        assert json.loads(config_path.read_text())["token_store"] == "keyring"

    def test_forget_store_drops_the_note(self, config_path):
        _write(config_path, url=SITE, userid=42, token_store="keyring")

        config.remove_stored_token(config_path, forget_store=True)

        assert json.loads(config_path.read_text()) == {"url": SITE, "userid": 42}


# ── setup ─────────────────────────────────────────────────────────


@pytest.fixture
def site_answers():
    with patch("worsaga.cli.test_connection", return_value={"userid": 42}) as m:
        yield m


class TestSetupStoresInTheCredentialStore:
    def test_the_token_goes_to_the_store_and_not_the_file(
        self, memory_store, site_answers, config_path, capsys,
    ):
        code, out, err = _run(
            ["setup", "--url", SITE, "--token", STORE_TOKEN], capsys,
        )

        assert code == 0, err
        assert memory_store.entries == {(SERVICE, USER): STORE_TOKEN}
        assert "token" not in json.loads(config_path.read_text())
        assert "in-memory test store" in out
        assert f"'{SERVICE}' for '{USER}'" in out
        assert STORE_TOKEN not in out + err

    def test_a_previous_plain_text_token_does_not_survive_setup(
        self, memory_store, site_answers, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)

        _run(["setup", "--url", SITE, "--token", STORE_TOKEN], capsys)

        assert FILE_TOKEN not in config_path.read_text()

    def test_a_previous_accounts_entry_is_removed(
        self, memory_store, site_answers, config_path, capsys,
    ):
        """Setup has always replaced the stored token; an entry the new
        file no longer points at would be one nobody can find again."""
        old = ("worsaga:https://old.test.invalid", "user id 7")
        memory_store.entries[old] = "token-of-the-old-account"
        _write(
            config_path, url="https://old.test.invalid", userid=7,
            token_store="keyring",
        )

        _, out, _ = _run(["setup", "--url", SITE, "--token", STORE_TOKEN], capsys)

        assert old not in memory_store.entries
        assert "Removed an earlier token" in out


class TestSetupWithoutAStore:
    def test_not_installed_writes_the_file_and_says_so_plainly(
        self, site_answers, config_path, capsys,
    ):
        code, out, _ = _run(
            ["setup", "--url", SITE, "--token", FILE_TOKEN], capsys,
        )

        assert code == 0
        assert json.loads(config_path.read_text())["token"] == FILE_TOKEN
        assert "plain text" in out
        assert str(config_path) in out
        assert '"secure" extra' in out
        assert "--move-to-keyring" in out

    def test_an_unusable_store_stops_a_non_interactive_setup(
        self, unusable_store, site_answers, config_path, capsys,
    ):
        """The secure extra was installed to keep the token out of plain
        text; falling back without a word would defeat it."""
        code, out, err = _run(
            ["setup", "--url", SITE, "--token", FILE_TOKEN], capsys,
        )

        assert code == 1
        assert not config_path.exists()
        assert "--save-to file" in err
        # Stopped before a request was made.
        site_answers.assert_not_called()

    def test_token_storage_file_is_the_acknowledgement(
        self, unusable_store, site_answers, config_path, capsys,
    ):
        code, out, _ = _run(
            ["setup", "--url", SITE, "--token", FILE_TOKEN,
             "--save-to", "file"], capsys,
        )

        assert code == 0
        assert json.loads(config_path.read_text())["token"] == FILE_TOKEN
        assert "plain text" in out

    def test_token_storage_keyring_with_no_store_saves_nothing(
        self, site_answers, config_path, capsys,
    ):
        code, _, err = _run(
            ["setup", "--url", SITE, "--token", FILE_TOKEN,
             "--save-to", "keyring"], capsys,
        )

        assert code == 1
        assert not config_path.exists()
        assert "Nothing was saved" in err

    def test_a_store_that_refuses_the_token_stops_too(
        self, memory_store, site_answers, config_path, capsys,
    ):
        memory_store.fail_on["set"] = RuntimeError("User interaction is not allowed")

        code, _, err = _run(
            ["setup", "--url", SITE, "--token", FILE_TOKEN], capsys,
        )

        assert code == 1
        assert not config_path.exists()
        assert "User interaction is not allowed" in err
        assert FILE_TOKEN not in err

    def test_file_storage_with_a_store_available_clears_the_store_entry(
        self, memory_store, site_answers, config_path, capsys,
    ):
        memory_store.entries[(SERVICE, USER)] = "an-earlier-token-value"

        code, out, _ = _run(
            ["setup", "--url", SITE, "--token", FILE_TOKEN,
             "--save-to", "file"], capsys,
        )

        assert code == 0
        assert memory_store.entries == {}
        assert json.loads(config_path.read_text())["token"] == FILE_TOKEN
        assert "--save-to file was given" in out


class TestInteractiveSetupAsks:
    def _interactive(self, monkeypatch, answers):
        monkeypatch.setattr("worsaga.cli._stdin_is_interactive", lambda: True)
        replies = iter(answers)
        monkeypatch.setattr("builtins.input", lambda prompt="": next(replies))
        monkeypatch.setattr("getpass.getpass", lambda prompt="": FILE_TOKEN)

    def test_yes_keeps_the_token_in_the_file(
        self, unusable_store, site_answers, config_path, monkeypatch, capsys,
    ):
        self._interactive(monkeypatch, ["y", SITE, ""])

        code, out, _ = _run(["setup"], capsys)

        assert code == 0
        assert json.loads(config_path.read_text())["token"] == FILE_TOKEN
        assert "because you chose to" in out

    def test_anything_else_saves_nothing(
        self, unusable_store, site_answers, config_path, monkeypatch, capsys,
    ):
        self._interactive(monkeypatch, [""])

        code, _, err = _run(["setup"], capsys)

        assert code == 1
        assert not config_path.exists()
        assert "nothing was saved" in err
        site_answers.assert_not_called()

    def test_with_a_store_it_says_where_the_token_will_go(
        self, memory_store, site_answers, config_path, monkeypatch, capsys,
    ):
        self._interactive(monkeypatch, [SITE, ""])

        code, out, _ = _run(["setup"], capsys)

        assert code == 0
        assert "and your API token in the operating system's credential store" in out
        assert memory_store.entries == {(SERVICE, USER): FILE_TOKEN}


class TestSetupMoveToken:
    def test_moves_and_reports(self, memory_store, config_path, capsys):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)

        code, out, err = _run(["setup", "--move-to-keyring"], capsys)

        assert code == 0, err
        assert memory_store.entries == {(SERVICE, USER): FILE_TOKEN}
        assert "token" not in json.loads(config_path.read_text())
        assert "Moved the token" in out
        assert FILE_TOKEN not in out + err

    def test_contacts_nobody(self, memory_store, config_path, capsys):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        with patch("worsaga.cli.test_connection") as connection:
            _run(["setup", "--move-to-keyring"], capsys)
        connection.assert_not_called()

    def test_takes_no_other_setup_options(self, memory_store, config_path, capsys):
        code, _, err = _run(
            ["setup", "--move-to-keyring", "--url", SITE], capsys,
        )

        assert code == 1
        assert "takes no --url" in err

    def test_json(self, memory_store, config_path, capsys):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)

        code, out, _ = _run(["--json", "setup", "--move-to-keyring"], capsys)

        assert json.loads(out)["moved"] is True


# ── logout and purge --config ─────────────────────────────────────


class TestLogoutRemovesItFromWhereverItIs:
    def test_from_the_store(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        code, out, err = _run(["logout"], capsys)

        assert code == 0, err
        assert memory_store.entries == {}
        assert json.loads(config_path.read_text()) == {"url": SITE, "userid": 42}
        assert "Removed the stored token from in-memory test store" in out
        assert "still works on the server" in out
        assert STORE_TOKEN not in out + err

    def test_from_both_places_when_both_hold_one(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        _write(
            config_path, url=SITE, userid=42, token=FILE_TOKEN,
            token_store="keyring",
        )
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        code, out, _ = _run(["--json", "logout"], capsys)

        result = json.loads(out)
        assert code == 0
        assert [place["place"] for place in result["removed_from"]] == [
            "credential_store", "config_file",
        ]
        assert result["token_removed"] is True
        assert memory_store.entries == {}
        assert "token" not in json.loads(config_path.read_text())

    def test_a_copy_the_file_does_not_point_at_goes_too(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        memory_store.entries[(SERVICE, USER)] = "an-earlier-token-value"

        _run(["logout"], capsys)

        assert memory_store.entries == {}

    def test_another_accounts_entry_is_left_alone(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN
        other = (SERVICE, "user id 43")
        memory_store.entries[other] = "another-accounts-token"

        _run(["logout"], capsys)

        assert list(memory_store.entries) == [other]

    def test_an_unreachable_store_is_a_failure_and_the_note_stays(
        self, unusable_store, no_env_token, config_path, capsys,
    ):
        _write(
            config_path, url=SITE, userid=42, token=FILE_TOKEN,
            token_store="keyring",
        )

        code, out, err = _run(["logout"], capsys)

        assert code == 1
        assert "cannot be reached here" in err
        # The file's own copy goes; the note saying where the other is stays.
        assert json.loads(config_path.read_text()) == {
            "url": SITE, "userid": 42, "token_store": "keyring",
        }

    def test_a_store_that_refuses_is_a_failure(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN
        memory_store.fail_on["delete"] = RuntimeError(f"refused {STORE_TOKEN}")

        code, _, err = _run(["logout"], capsys)

        assert code == 1
        assert "could not be removed from the operating system's credential store" in err
        assert STORE_TOKEN not in err
        assert json.loads(config_path.read_text())["token_store"] == "keyring"


class TestPurgeConfigIsStillLogout:
    def test_the_listing_names_the_store(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        code, out, _ = _run(["purge", "--config"], capsys)

        assert code == 0
        assert "would remove the stored token from the operating system's credential store" in out
        assert memory_store.entries == {(SERVICE, USER): STORE_TOKEN}

    def test_it_removes_from_the_store(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        code, out, _ = _run(["purge", "--config", "--yes"], capsys)

        assert code == 0
        assert memory_store.entries == {}
        assert "removed the stored token from the operating system's credential store" in out
        assert "still works on the server" in out

    def test_an_unreachable_store_is_said_before_anything_runs(
        self, unusable_store, no_env_token, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")

        code, out, _ = _run(["purge", "--config"], capsys)

        assert "cannot be reached here" in out

    def test_a_file_pointing_elsewhere_names_the_store_entry(
        self, memory_store, no_env_token, tmp_path, monkeypatch, capsys,
    ):
        theirs = tmp_path / "theirs.json"
        theirs.write_text(json.dumps(
            {"url": SITE, "userid": 42, "token_store": "keyring"},
        ))
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(theirs))

        code, _, err = _run(["logout"], capsys)

        assert code == 1
        assert f"'{SERVICE}' for '{USER}'" in err


# ── config and doctor ─────────────────────────────────────────────


class TestWhereTheTokenIsSaid:
    def test_config_says_the_store_without_reading_it(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        code, out, _ = _run(["config"], capsys)

        assert code == 0
        assert "Token: kept in the operating system's credential store" in out
        assert "get" not in [call[0] for call in memory_store.calls]
        assert STORE_TOKEN not in out

    def test_config_says_plain_text_and_how_to_do_better(
        self, no_env_token, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)

        _, out, _ = _run(["config"], capsys)

        assert f"Token: kept in plain text in the config file {config_path}" in out
        assert '"secure" extra' in out
        assert FILE_TOKEN not in out

    def test_config_says_the_environment(self, config_path, capsys):
        _, out, _ = _run(["config"], capsys)

        assert "Token: taken from the WORSAGA_TOKEN environment variable" in out

    def test_config_json(self, memory_store, no_env_token, config_path, capsys):
        _write(config_path, url=SITE, userid=42, token_store="keyring")

        _, out, _ = _run(["--json", "config"], capsys)

        token = json.loads(out)["token"]
        assert token["in_use"] == "credential_store"
        assert token["credential_store"]["entry"] == {
            "service": SERVICE, "username": USER,
        }
        assert token["credential_store"]["holds_token"] is None

    @pytest.fixture
    def site_ok(self):
        with patch(
            "worsaga.cli.test_connection",
            return_value={"userid": 42, "username": "u", "sitename": "s"},
        ):
            yield

    def test_doctor_says_two_copies_and_that_they_are_the_same(
        self, memory_store, no_env_token, config_path, site_ok, capsys,
    ):
        _write(
            config_path, url=SITE, userid=42, token=STORE_TOKEN,
            token_store="keyring",
        )
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        code, out, _ = _run(["doctor"], capsys)

        assert code == 0
        assert "kept in two places" in out
        assert "are the same" in out
        assert STORE_TOKEN not in out

    def test_doctor_says_when_they_differ(
        self, memory_store, no_env_token, config_path, site_ok, capsys,
    ):
        _write(
            config_path, url=SITE, userid=42, token=FILE_TOKEN,
            token_store="keyring",
        )
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        _, out, _ = _run(["doctor"], capsys)

        assert "differ" in out
        assert FILE_TOKEN not in out and STORE_TOKEN not in out

    def test_doctor_says_a_missing_entry(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")

        code, out, _ = _run(["doctor"], capsys)

        assert code == 1
        assert "there is no entry for it there" in out

    def test_doctor_json_reports_the_copies(
        self, memory_store, no_env_token, config_path, site_ok, capsys,
    ):
        _write(
            config_path, url=SITE, userid=42, token=FILE_TOKEN,
            token_store="keyring",
        )
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        _, out, _ = _run(["--json", "doctor"], capsys)

        token = json.loads(out)["token"]
        assert token["copies"] == ["credential_store", "config_file"]
        assert token["credential_store"]["holds_token"] is True
        assert FILE_TOKEN not in out and STORE_TOKEN not in out

    def test_doctor_offers_the_move_when_a_store_is_there(
        self, memory_store, no_env_token, config_path, site_ok, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)

        _, out, _ = _run(["doctor"], capsys)

        assert "'worsaga setup --move-to-keyring' moves the token into it" in out

    def test_an_unusable_store_is_named_with_its_reason(
        self, unusable_store, no_env_token, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")

        _, out, _ = _run(["config"], capsys)

        assert "cannot be used here" in out
        assert "keeps nothing" in out


def test_no_test_here_touched_the_real_store():
    """The guard itself: the seam is replaced for every test."""
    with pytest.raises(credstore._Unavailable):
        credstore._find_backend()
    assert os.environ["PYTHON_KEYRING_BACKEND"] == "keyring.backends.null.Keyring"
    assert purge.credstore is credstore
