"""Where the token is kept: the credential store, the config file, or both.

Every test runs against the in-memory store from ``conftest.py`` (or
none at all), never the store of the machine the suite runs on. The
config file is the one ``conftest.py`` redirects into ``tmp_path``.
"""

import builtins
import contextlib
import io
import json
import os
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

from worsaga import config, credstore, purge
from worsaga.cli import main
from worsaga.config import MoodleConfig
from worsaga.redact import decoded_readings, known_secrets

from conftest import ReadOnlyStore

SITE = "https://moodle.test.invalid"
OTHER_SITE = "https://other.test.invalid"
STORE_TOKEN = "token-kept-in-the-store-0001"
FILE_TOKEN = "token-kept-in-the-file-0002"
SERVICE, USER = credstore.entry_name(SITE, 42)
ENTRY = {"service": SERVICE, "username": USER}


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


@contextlib.contextmanager
def _chatty_backend(store, monkeypatch, *, raises=False):
    """Make *store* log what it reads before handing it back, as a backend may.

    Through a logger that reaches the root's handlers, and through one
    that does not propagate and has a handler of its own, in the message
    and in an ``extra`` field the latter's format shows. Yields the
    lines both handlers emitted.
    """
    import logging

    from worsaga.redact import remove_log_redaction

    real_get = store.get_password

    def chatty(service, username):
        value = real_get(service, username)
        logging.getLogger("keyring.backends.chatty").warning("returning %s", value)
        quiet.warning("returning %s", value, extra={"detail": value})
        if raises:
            raise RuntimeError("the keychain went away")
        return value

    lines = []

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append(self.format(record))

    root_keep = Keep()
    quiet_keep = Keep()
    quiet_keep.setFormatter(logging.Formatter("%(message)s [%(detail)s]"))
    quiet = logging.getLogger("keyring.backends.quiet")
    quiet.propagate = False
    quiet.addHandler(quiet_keep)
    logging.getLogger().addHandler(root_keep)
    monkeypatch.setattr(store, "get_password", chatty)
    try:
        yield lines
    finally:
        logging.getLogger().removeHandler(root_keep)
        quiet.removeHandler(quiet_keep)
        quiet.propagate = True
        remove_log_redaction()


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
        """In a fresh process the token being read is registered nowhere
        yet, so the backend's words are not repeated at all."""
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.fail_on["get"] = RuntimeError(
            f"keychain locked while holding {STORE_TOKEN}"
        )

        with pytest.raises(ValueError) as caught:
            MoodleConfig.load()

        assert STORE_TOKEN not in str(caught.value)
        assert "keychain locked" not in str(caught.value)
        assert "RuntimeError" in str(caught.value)
        assert caught.value.__context__ is None

    def test_doctor_json_never_shows_what_a_failing_backend_said(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.fail_on["get"] = RuntimeError(f"unreadable secret: {STORE_TOKEN}")

        code, out, err = _run(["--json", "doctor"], capsys)

        assert code == 1
        assert STORE_TOKEN not in out + err
        assert "could not read the entry" in out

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

    @pytest.mark.parametrize("raises", [False, True], ids=["returns", "raises"])
    def test_what_a_backend_logs_at_server_startup_is_withheld(
        self, memory_store, no_env_token, config_path, monkeypatch, raises,
    ):
        """The token is in the store alone, so nothing knows it yet.

        The backend logs the value it is about to hand back, or logs it
        and then fails, on a logger that reaches the root's handlers and
        on one with a handler of its own, in the message and in a field.
        """
        pytest.importorskip("mcp")
        import sys

        from worsaga import mcp_server

        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN
        monkeypatch.setattr(mcp_server.mcp, "run", lambda *args, **kwargs: None)
        monkeypatch.setattr(sys, "stderr", sys.stderr)

        with _chatty_backend(memory_store, monkeypatch, raises=raises) as logged:
            mcp_server.main()

        assert len(logged) >= 2                              # it did log
        assert not any(STORE_TOKEN in line for line in logged), logged

    @pytest.mark.parametrize("raises", [False, True], ids=["returns", "raises"])
    def test_what_a_backend_logs_during_a_command_is_withheld(
        self, memory_store, no_env_token, config_path, monkeypatch, capsys, raises,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        with _chatty_backend(memory_store, monkeypatch, raises=raises) as logged:
            _, out, err = _run(["--json", "doctor"], capsys)

        assert len(logged) >= 2
        assert not any(STORE_TOKEN in line for line in logged), logged
        assert STORE_TOKEN not in out + err


#: Shaped like a Moodle token, and assembled so no tracked file holds one.
HEX_TOKEN = "0a1b2c3d" * 4


class TestAFileTokenIsText:
    """A token field holding anything but text is refused, and not quoted.

    Such a value was neither registered with the redactor nor seen as a
    stored token by the check that keeps one to its own site, yet it was
    still handed to the client, which sent it.
    """

    @pytest.mark.parametrize(
        "held", [[HEX_TOKEN], {"token": HEX_TOKEN}, 10 ** 40],
        ids=["list", "object", "number"],
    )
    def test_it_is_refused_before_the_site_is_judged(
        self, no_env_token, config_path, held,
    ):
        _write(config_path, url=SITE, userid=42, token=held)

        with pytest.raises(ValueError) as caught:
            MoodleConfig.load(url=OTHER_SITE)

        message = str(caught.value)
        assert "'token'" in message and "must be text" in message
        assert HEX_TOKEN not in message and str(10 ** 40) not in message
        assert caught.value.__context__ is None

    def test_no_request_is_made_with_it(
        self, no_env_token, config_path, capsys, monkeypatch,
    ):
        from worsaga import client as client_module

        _write(config_path, url=SITE, userid=42, token=[HEX_TOKEN])
        sent = []

        def record(*args, **kwargs):
            sent.append(repr((args, kwargs)))
            raise OSError("stopped here")

        monkeypatch.setattr(client_module, "_open_url", record)

        code, out, err = _run(["--url", OTHER_SITE, "courses"], capsys)

        assert code != 0
        assert sent == []
        assert HEX_TOKEN not in out + err
        assert "must be text" in err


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
            "token_entry": ENTRY,
        }
        assert STORE_TOKEN not in config_path.read_text()
        assert memory_store.entries == {(SERVICE, USER): STORE_TOKEN}

    def test_a_destination_that_cannot_be_written_is_found_before_the_store(
        self, memory_store, config_path,
    ):
        config_path.mkdir()

        with pytest.raises(OSError):
            MoodleConfig.write_config(SITE, STORE_TOKEN, 42, token_storage="keyring")

        assert memory_store.calls == []

    def test_a_new_entry_is_taken_back_out_when_the_file_cannot_be_written(
        self, memory_store, config_path, monkeypatch,
    ):
        """An entry no config file names is a token no command finds."""
        def refuse(*args, **kwargs):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(config, "write_private_file", refuse)

        with pytest.raises(PermissionError):
            MoodleConfig.write_config(SITE, STORE_TOKEN, 42, token_storage="keyring")

        assert memory_store.entries == {}

    def test_a_replaced_entry_gets_its_token_back_when_the_file_cannot_be_written(
        self, memory_store, config_path, monkeypatch,
    ):
        memory_store.entries[(SERVICE, USER)] = FILE_TOKEN

        def refuse(*args, **kwargs):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(config, "write_private_file", refuse)

        with pytest.raises(PermissionError):
            MoodleConfig.write_config(SITE, STORE_TOKEN, 42, token_storage="keyring")

        assert memory_store.entries == {(SERVICE, USER): FILE_TOKEN}

    def test_a_config_that_already_says_it_all_is_not_rewritten(
        self, memory_store, config_path, monkeypatch,
    ):
        """The same site and account set up again makes the same file.

        Rewriting it and failing found the file already holding what it
        should, took that for the write having gone through, and reported
        the failure with the new token kept and the earlier one gone.
        """
        MoodleConfig.write_config(SITE, FILE_TOKEN, 42, token_storage="keyring")
        before = config_path.read_bytes()
        attempts = []

        def refuse(*args, **kwargs):
            attempts.append(args)
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(config, "write_private_file", refuse)

        MoodleConfig.write_config(SITE, STORE_TOKEN, 42, token_storage="keyring")

        assert attempts == []
        assert config_path.read_bytes() == before
        assert memory_store.entries == {(SERVICE, USER): STORE_TOKEN}

    def test_a_seeded_config_and_store_are_both_as_they_were_after_a_failure(
        self, memory_store, config_path, monkeypatch,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        before = config_path.read_bytes()
        memory_store.entries[(SERVICE, USER)] = "token-left-in-the-store-0003"
        _refuse_the_file(monkeypatch)

        with pytest.raises(PermissionError):
            MoodleConfig.write_config(SITE, STORE_TOKEN, 42, token_storage="keyring")

        assert config_path.read_bytes() == before
        assert memory_store.entries == {
            (SERVICE, USER): "token-left-in-the-store-0003",
        }

    def test_nothing_reaches_the_store_when_the_file_cannot_be_made(
        self, memory_store, config_path, monkeypatch,
    ):
        """What the file will say is worked out before the store changes."""
        def interrupted(*args, **kwargs):
            raise KeyboardInterrupt

        monkeypatch.setattr(config.json, "dumps", interrupted)

        with pytest.raises(KeyboardInterrupt):
            MoodleConfig.write_config(SITE, STORE_TOKEN, 42, token_storage="keyring")

        monkeypatch.undo()
        assert memory_store.entries == {}
        assert not config_path.exists()

    def test_a_user_id_given_as_text_is_written_as_a_number(
        self, memory_store, config_path,
    ):
        MoodleConfig.write_config(SITE, STORE_TOKEN, "42", token_storage="keyring")

        assert json.loads(config_path.read_text())["userid"] == 42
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
            "token_store": "keyring", "token_entry": ENTRY,
        }

    def _record(self, memory_store, monkeypatch, order):
        """Note every store read (and what it gave), write, and file write."""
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
        real_get = memory_store.get_password

        def get(service, username):
            value = real_get(service, username)
            order.append(f"read {value}")
            return value

        monkeypatch.setattr(memory_store, "get_password", get)

    def test_the_store_is_written_and_read_back_before_the_file_changes(
        self, memory_store, config_path, monkeypatch,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        order = []
        self._record(memory_store, monkeypatch, order)

        config.move_token_to_store()

        # The look at what is there, the write, the read that gives the
        # token back, and only then the file.
        assert order.index(f"read {FILE_TOKEN}") > order.index("store")
        assert order.index(f"read {FILE_TOKEN}") < order.index("file")
        assert order[-1] == "file"

    @pytest.mark.parametrize("write", ["wrong value", "nothing"])
    def test_a_read_back_that_fails_leaves_the_file_and_the_earlier_token(
        self, memory_store, config_path, monkeypatch, write,
    ):
        """An entry that already held something keeps it; the file is
        not touched."""
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        before = config_path.read_bytes()
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        real_set = memory_store.set_password

        def bad_write(service, username, password):
            """Fails for the new token; putting the earlier one back works."""
            if password == STORE_TOKEN:
                real_set(service, username, password)
            elif write == "wrong value":
                memory_store.entries[(service, username)] = password[:-3]
            else:
                memory_store.entries.pop((service, username), None)

        monkeypatch.setattr(memory_store, "set_password", bad_write)

        with pytest.raises(credstore.CredentialStoreError):
            config.move_token_to_store()

        assert config_path.read_bytes() == before
        assert memory_store.entries == {(SERVICE, USER): STORE_TOKEN}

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

    def test_a_file_that_cannot_be_rewritten_takes_the_store_copy_back_out(
        self, memory_store, config_path, monkeypatch,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)

        def refuse(*args, **kwargs):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(config, "write_private_file", refuse)

        with pytest.raises(OSError, match="nothing was moved"):
            config.move_token_to_store()

        assert memory_store.entries == {}
        assert json.loads(config_path.read_text())["token"] == FILE_TOKEN

    def test_a_store_that_forgets_at_sign_out_is_refused(
        self, memory_store, config_path, monkeypatch,
    ):
        """The file's copy would be gone, and the store's with the session."""
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        before = config_path.read_bytes()
        monkeypatch.setattr(
            credstore, "status",
            lambda: credstore.StoreStatus(
                credstore.READY, backend="in-memory test store",
                persistence=credstore.SESSION,
            ),
        )

        with pytest.raises(credstore.CredentialStoreError, match="sign out"):
            config.move_token_to_store()

        assert config_path.read_bytes() == before
        assert memory_store.entries == {}

    def test_a_site_address_holding_the_token_is_not_moved(
        self, memory_store, config_path,
    ):
        _write(config_path, url=f"{SITE}/{FILE_TOKEN}", userid=42, token=FILE_TOKEN)
        before = config_path.read_bytes()

        with pytest.raises(ValueError, match="contains the token") as caught:
            config.move_token_to_store()

        assert FILE_TOKEN not in str(caught.value)
        assert config_path.read_bytes() == before
        assert memory_store.calls == []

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

    def test_already_moved_is_said_only_when_the_store_gives_it_back(
        self, memory_store, config_path,
    ):
        """The marker says where the token was put, not that it is there."""
        _write(config_path, url=SITE, userid=42, token_store="keyring")

        with pytest.raises(ValueError, match="there is no token there"):
            config.move_token_to_store()

    def test_already_moved_is_not_said_without_a_usable_store(
        self, unusable_store, config_path,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")

        with pytest.raises(ValueError, match="cannot be used here"):
            config.move_token_to_store()

    def test_already_moved_is_not_said_for_another_sites_entry(
        self, memory_store, config_path,
    ):
        """The site in the file was edited after the move: the entry it
        records holds the other site's token, not one for this site."""
        other = credstore.entry_name(OTHER_SITE, 42)
        memory_store.entries[other] = STORE_TOKEN
        _write(
            config_path, url=SITE, userid=42, token_store="keyring",
            token_entry={"service": other[0], "username": other[1]},
        )

        with pytest.raises(ValueError, match="not the one its token was stored for"):
            config.move_token_to_store()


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
        old = credstore.entry_name("https://old.test.invalid", 7)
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

    @pytest.mark.parametrize("given", [
        ["--save-to", "auto"], ["--url="], ["--token="],
        ["--url=", "setup"], ["--token=", "setup"],
    ], ids=["save-to-auto", "url-empty", "token-empty",
            "top-url-empty", "top-token-empty"])
    def test_an_option_given_empty_or_as_its_default_is_still_given(
        self, memory_store, config_path, capsys, given,
    ):
        """Typed, an option is refused whatever its value: an empty
        --url or --token, or --save-to spelled as its default, is still
        something --move-to-keyring takes no part in."""
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        argv = (
            [*given, "--move-to-keyring"] if given[-1] == "setup"
            else ["setup", "--move-to-keyring", *given]
        )

        code, _, err = _run(argv, capsys)

        assert code == 1
        assert "takes no --url" in err
        assert memory_store.entries == {}

    def test_json(self, memory_store, config_path, capsys):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)

        code, out, _ = _run(["--json", "setup", "--move-to-keyring"], capsys)

        assert json.loads(out)["moved"] is True

    def test_a_moved_token_with_a_copy_left_in_the_file_is_not_called_moved(
        self, memory_store, config_path, capsys,
    ):
        """No "token" field is not the same as no token.

        The store gave the token back and the move was reported done, the
        file said to hold none, while another field of it held a copy -
        which logout then refused over.
        """
        _write(
            config_path, url=SITE, userid=42, token_store="keyring",
            token_entry=ENTRY, token_backup=STORE_TOKEN,
        )
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN
        before = config_path.read_bytes()

        code, out, err = _run(["setup", "--move-to-keyring"], capsys)

        assert code == 1
        assert "holds no token" not in out + err
        assert '"token_backup"' in err
        assert STORE_TOKEN not in out + err
        assert config_path.read_bytes() == before
        assert memory_store.entries == {(SERVICE, USER): STORE_TOKEN}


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

    @pytest.mark.parametrize("content, says, never", [
        ({"token_store": "keyring"}, "is kept in the operating system's "
         "credential store; no token", "and the API token"),
        ({"token": FILE_TOKEN}, "user id and the API token", "credential store"),
        ({}, "no API token", "credential store"),
    ])
    def test_the_listing_says_what_the_config_file_holds(
        self, no_env_token, config_path, capsys, content, says, never,
    ):
        """Not "the API token" for a file that no longer holds one."""
        _write(config_path, url=SITE, userid=42, **content)

        _, out, _ = _run(["--json", "config"], capsys)

        listed = next(
            entry for entry in json.loads(out)["locations"]
            if entry["name"] == "config"
        )
        assert says in listed["holds"]
        assert never not in listed["holds"]
        assert listed["files"][0]["what"] == listed["holds"]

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


# ── A stored token goes only to its own site ──────────────────────


class TestAStoredTokenGoesOnlyToItsSite:
    def test_another_site_on_the_command_line_is_refused(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        code, out, err = _run(["--url", OTHER_SITE, "courses"], capsys)

        assert code == 1
        assert "only sent to the site it was stored for" in err
        # Not even read: the token for another site is never in hand.
        assert memory_store.calls == []
        assert STORE_TOKEN not in out + err

    def test_another_site_in_the_environment_is_refused(
        self, memory_store, no_env_token, config_path, monkeypatch,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN
        monkeypatch.setenv("WORSAGA_URL", OTHER_SITE)

        with pytest.raises(ValueError, match="WORSAGA_URL names"):
            MoodleConfig.load()

    def test_the_file_copy_is_bound_to_its_site_too(
        self, no_env_token, config_path,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)

        with pytest.raises(ValueError, match="stored for"):
            MoodleConfig.load(url=OTHER_SITE)

    def test_the_same_site_spelled_differently_is_the_same_site(
        self, memory_store, no_env_token, config_path,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        loaded = MoodleConfig.load(url="https://MOODLE.test.invalid:443/")

        assert loaded.token == STORE_TOKEN

    def test_a_token_given_for_the_other_site_is_used_there(
        self, memory_store, no_env_token, config_path,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)

        loaded = MoodleConfig.load(url=OTHER_SITE, token=STORE_TOKEN)

        assert (loaded.url, loaded.token) == (OTHER_SITE, STORE_TOKEN)

    def test_a_recorded_entry_for_another_site_is_not_read(
        self, memory_store, no_env_token, config_path,
    ):
        """The file's site was edited after setup: its token stays put."""
        other = credstore.entry_name(OTHER_SITE, 42)
        memory_store.entries[other] = STORE_TOKEN
        _write(
            config_path, url=SITE, userid=42, token_store="keyring",
            token_entry={"service": other[0], "username": other[1]},
        )

        with pytest.raises(ValueError, match="not the one its token was stored for"):
            MoodleConfig.load()
        assert memory_store.calls == []


# ── A site address holding the token ──────────────────────────────


class TestASiteAddressHoldingTheToken:
    @pytest.mark.parametrize("spelling", ["as written", "escaped"])
    def test_setup_refuses_it_before_anything_is_sent_or_saved(
        self, memory_store, site_answers, config_path, capsys, spelling,
    ):
        hidden = FILE_TOKEN if spelling == "as written" else "".join(
            f"%{ord(c):02X}" for c in FILE_TOKEN
        )

        code, out, err = _run(
            ["setup", "--url", f"{SITE}/{hidden}", "--token", FILE_TOKEN],
            capsys,
        )

        assert code == 1
        assert "contains the token" in err
        site_answers.assert_not_called()
        assert not config_path.exists()
        assert memory_store.calls == []

    def test_config_never_prints_it_from_a_hand_edited_file(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        """'config' reads no secret, so nothing it prints may carry one."""
        _write(
            config_path, url=f"{SITE}/{STORE_TOKEN}", userid=42,
            token_store="keyring",
        )

        code, out, err = _run(["config"], capsys)
        _, json_out, _ = _run(["--json", "config"], capsys)

        assert code == 0
        assert STORE_TOKEN not in out + err + json_out

    @pytest.mark.parametrize("storage", ["keyring", "file"])
    def test_a_token_rebuilt_by_reading_the_address_is_refused(
        self, memory_store, config_path, storage,
    ):
        """Reading an address drops tabs and line breaks from it, so a
        token split by one passes a look at the address as written."""
        split = f"{SITE}/{STORE_TOKEN[:6]}\t{STORE_TOKEN[6:]}"

        with pytest.raises(ValueError, match="contains the token") as caught:
            MoodleConfig.write_config(split, STORE_TOKEN, 42, token_storage=storage)

        assert not _gives_away(str(caught.value), STORE_TOKEN)
        assert not config_path.exists()
        assert memory_store.calls == []

    def test_setup_refuses_a_split_one_before_anything_is_sent(
        self, memory_store, site_answers, config_path, capsys,
    ):
        split = f"{SITE}/{FILE_TOKEN[:6]}\n{FILE_TOKEN[6:]}"

        code, _, err = _run(["setup", "--url", split, "--token", FILE_TOKEN], capsys)

        assert code == 1
        assert "contains the token" in err
        site_answers.assert_not_called()
        assert not config_path.exists()


class TestMovingLeavesNoCopyBehind:
    """Moving takes out the token field and keeps the rest of the file."""

    @pytest.mark.parametrize(
        "extra",
        [{"token_backup": FILE_TOKEN},
         {"notes": [f"old one: {FILE_TOKEN.upper()}"]}],
        ids=["added-field", "nested-any-case"],
    )
    def test_a_copy_in_another_field_moves_nothing(
        self, memory_store, config_path, extra,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN, **extra)
        before = config_path.read_bytes()

        with pytest.raises(ValueError) as caught:
            config.move_token_to_store()

        message = str(caught.value)
        assert f'"{next(iter(extra))}"' in message
        assert "nothing was moved" in message
        assert not _gives_away(message, FILE_TOKEN)
        assert str(config_path) not in message
        assert memory_store.entries == {}
        assert config_path.read_bytes() == before

    def test_through_setup_it_is_said_and_nothing_changes(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        _write(
            config_path, url=SITE, userid=42, token=FILE_TOKEN,
            token_backup=FILE_TOKEN,
        )
        before = config_path.read_bytes()

        code, out, err = _run(["setup", "--move-to-keyring"], capsys)

        assert code != 0
        assert '"token_backup"' in out + err
        assert FILE_TOKEN not in out + err
        assert memory_store.entries == {}
        assert config_path.read_bytes() == before


def _gives_away(text, secret):
    """Whether *text* holds *secret*, as written or under any decoding."""
    readings, settled = decoded_readings(text)
    return not settled or any(secret.lower() in r.lower() for r in readings)


class TestATokenPastedWhereTheSiteGoes:
    """With the token in the credential store, nothing has read it when
    the site address is first judged, so nothing can strike it out of a
    message that quotes the address back."""

    @pytest.fixture
    def stored(self, memory_store, no_env_token, config_path):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN
        return memory_store

    def test_as_the_site_address(self, stored, capsys):
        code, out, err = _run(["--url", STORE_TOKEN, "courses"], capsys)

        assert code == 1
        assert "not a usable Moodle site address" in err
        assert not _gives_away(out + err, STORE_TOKEN)
        assert stored.calls == []

    def test_inside_the_address_of_another_site(self, stored, capsys):
        escaped = "".join(f"%{ord(c):02X}" for c in STORE_TOKEN)

        code, out, err = _run(
            ["--url", f"{OTHER_SITE}/{escaped}", "courses"], capsys,
        )

        assert code == 1
        assert "only sent to the site it was stored for" in err
        assert not _gives_away(out + err, STORE_TOKEN)
        assert stored.calls == []

    def test_while_the_token_in_use_comes_from_the_environment(
        self, stored, monkeypatch, capsys,
    ):
        """The store is never read in such a run, so never registered."""
        monkeypatch.setenv("WORSAGA_TOKEN", FILE_TOKEN)

        code, out, err = _run(["--url", STORE_TOKEN, "courses"], capsys)

        assert code == 1
        assert not _gives_away(out + err, STORE_TOKEN)

    def test_an_ordinary_mistake_is_still_quoted_back(
        self, no_env_token, config_path, capsys,
    ):
        """Nothing stored and unread: the address can be shown."""
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)

        code, _, err = _run(["--url", "moodle.test.invalid", "courses"], capsys)

        assert code == 1
        assert "moodle.test.invalid" in err

    @pytest.mark.parametrize("command", [
        ["courses"], ["config"], ["--json", "config"], ["doctor"],
    ])
    def test_as_user_info_in_a_hand_edited_file(
        self, memory_store, no_env_token, config_path, capsys, command,
    ):
        _write(
            config_path, url=f"https://{STORE_TOKEN}@moodle.test.invalid",
            userid=42, token_store="keyring",
        )
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        _, out, err = _run(command, capsys)

        assert not _gives_away(out + err, STORE_TOKEN)
        assert memory_store.calls == []


# ── setup never removes what it has just written ──────────────────


class TestSetupKeepsWhatItWrote:
    def test_a_user_id_the_site_gives_as_text_is_one_account(
        self, memory_store, config_path, capsys,
    ):
        with patch("worsaga.cli.test_connection", return_value={"userid": "42"}):
            _run(["setup", "--url", SITE, "--token", FILE_TOKEN], capsys)
            code, out, err = _run(
                ["setup", "--url", SITE, "--token", STORE_TOKEN], capsys,
            )

        assert code == 0, err
        assert memory_store.entries == {(SERVICE, USER): STORE_TOKEN}
        assert json.loads(config_path.read_text())["userid"] == 42
        assert "Removed an earlier token" not in out


class TestAStoreThatDeletesBeforeItAdds:
    def test_setup_says_when_no_token_is_left(
        self, memory_store, site_answers, config_path, capsys, monkeypatch,
    ):
        """The macOS backend removes an item before adding its replacement.

        When adding the new token and putting the old one back both fail,
        the store holds neither, and setup has to say so.
        """
        memory_store.entries[(SERVICE, USER)] = FILE_TOKEN

        def delete_then_fail(service, username, password):
            memory_store.entries.pop((service, username), None)
            raise RuntimeError("User interaction is not allowed")

        monkeypatch.setattr(memory_store, "set_password", delete_then_fail)

        code, out, err = _run(["setup", "--url", SITE, "--token", STORE_TOKEN], capsys)

        assert code != 0
        assert memory_store.entries == {}
        said = " ".join(err.split())
        assert "could not be put back" in said
        assert "no token is left" in said
        assert FILE_TOKEN not in out + err and STORE_TOKEN not in out + err


class TestWhatTheFileHeldIsAccountedFor:
    def test_setup_over_a_file_it_cannot_read_says_what_it_left(
        self, memory_store, site_answers, config_path, capsys,
    ):
        """Setup is how a broken config is mended, so it goes on, and says so.

        The file could not be read, so the entry it named could not be
        found and removed, and nothing said it was still there.
        """
        earlier = credstore.entry_name(OTHER_SITE, 7)
        memory_store.entries[earlier] = FILE_TOKEN
        config_path.write_text(json.dumps({
            "url": OTHER_SITE, "userid": 7, "token_store": "keyring",
            "token_entry": {"service": earlier[0], "username": earlier[1]},
        })[:-1] + ",}")

        code, out, err = _run(["setup", "--url", SITE, "--token", STORE_TOKEN], capsys)

        assert code == 0, err
        assert memory_store.entries[earlier] == FILE_TOKEN
        assert memory_store.entries[(SERVICE, USER)] == STORE_TOKEN
        said = " ".join(out.split())
        assert "could not be read" in said
        assert "left where it was" in said

    def test_a_readable_earlier_file_needs_no_such_word(
        self, memory_store, site_answers, config_path, capsys,
    ):
        """Guards the guard: a file setup could read is tidied as before."""
        _run(["setup", "--url", SITE, "--token", FILE_TOKEN], capsys)

        code, out, _ = _run(["setup", "--url", SITE, "--token", STORE_TOKEN], capsys)

        assert code == 0
        assert "could not be read" not in out

    def test_a_file_token_not_in_use_is_still_registered(
        self, monkeypatch, config_path, capsys,
    ):
        """Shadowed by the environment, and pasted where the site goes."""
        monkeypatch.setenv("WORSAGA_TOKEN", "token-from-the-environment")
        monkeypatch.delenv("WORSAGA_USERID")
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)

        with pytest.raises(ValueError) as caught:
            MoodleConfig.load(url=FILE_TOKEN)
        code, out, err = _run(["--url", FILE_TOKEN, "courses"], capsys)

        assert FILE_TOKEN not in str(caught.value)
        assert code != 0
        assert FILE_TOKEN not in out + err

    @pytest.mark.parametrize("look", [False, True], ids=["config", "doctor"])
    def test_an_entry_recorded_for_another_site_is_there_but_not_in_use(
        self, memory_store, no_env_token, config_path, look,
    ):
        """What a run would refuse is not the token in use."""
        _write(
            config_path, url=OTHER_SITE, userid=42, token_store="keyring",
            token_entry=ENTRY,
        )
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN
        with pytest.raises(ValueError, match="not the one its token was stored for"):
            MoodleConfig.load()

        report = config.describe_token(look=look)

        assert report["in_use"] == "none"
        assert report["where"].startswith("refused")
        assert report["copies"] == ["credential_store"]
        assert report["credential_store"]["entry"] == ENTRY

    def test_config_says_it_is_refused(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        _write(
            config_path, url=OTHER_SITE, userid=42, token_store="keyring",
            token_entry=ENTRY,
        )
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        _, out, _ = _run(["config"], capsys)

        token_line = next(line for line in out.splitlines() if line.startswith("Token:"))
        assert token_line.startswith("Token: refused:")
        assert STORE_TOKEN not in out


@pytest.fixture
def windows_vault(monkeypatch):
    """The package's own Windows backend, over an in-memory vault.

    Credential Manager's rules as the backend meets them: one credential
    per target name, target names compared without regard to case.
    """
    windows = pytest.importorskip("keyring.backends.Windows")
    vault = {}
    # Each credential's persistence, which the API always reads back.
    persistence = {}

    class CredError(Exception):
        def __init__(self, winerror, funcname):
            super().__init__(winerror, funcname, "Element not found.")
            self.winerror, self.funcname = winerror, funcname

    class FakeCred:
        CRED_TYPE_GENERIC = 1
        CRED_PERSIST_SESSION = 1
        CRED_PERSIST_LOCAL_MACHINE = 2
        CRED_PERSIST_ENTERPRISE = 3

        @staticmethod
        def CredRead(Type, TargetName):  # noqa: N802, N803 - the API's names
            found = vault.get(TargetName.casefold())
            if found is None:
                raise CredError(1168, "CredRead")
            return {
                "TargetName": found[0], "UserName": found[1],
                "CredentialBlob": found[2].encode("utf-16"),
                "Persist": persistence[TargetName.casefold()],
            }

        @staticmethod
        def CredWrite(credential, flags):  # noqa: N802 - the API's name
            vault[credential["TargetName"].casefold()] = (
                credential["TargetName"], credential["UserName"],
                credential["CredentialBlob"],
            )
            persistence[credential["TargetName"].casefold()] = credential["Persist"]

        @staticmethod
        def CredDelete(Type, TargetName):  # noqa: N802, N803 - the API's names
            persistence.pop(TargetName.casefold(), None)
            if vault.pop(TargetName.casefold(), None) is None:
                raise CredError(1168, "CredDelete")

    monkeypatch.setattr(windows, "win32cred", FakeCred, raising=False)
    monkeypatch.setattr(
        windows, "pywintypes", types.SimpleNamespace(error=CredError),
        raising=False,
    )
    backend = windows.WinVaultKeyring()
    monkeypatch.setattr(credstore, "_find_backend", lambda: backend)
    return vault


class TestWindowsCredentialManager:
    def test_rotating_the_token_leaves_no_earlier_copy(
        self, windows_vault, site_answers, config_path, capsys,
    ):
        """The backend moves a credential it replaces to a second name."""
        _run(["setup", "--url", SITE, "--token", FILE_TOKEN], capsys)
        code, _, err = _run(["setup", "--url", SITE, "--token", STORE_TOKEN], capsys)

        assert code == 0, err
        held = [blob for _, _, blob in windows_vault.values()]
        assert held == [STORE_TOKEN]

    def test_a_path_in_another_letter_case_keeps_the_new_entry(
        self, windows_vault, site_answers, config_path, no_env_token, capsys,
    ):
        _run(["setup", "--url", f"{SITE}/Study", "--token", FILE_TOKEN], capsys)
        code, _, err = _run(
            ["setup", "--url", f"{SITE}/study", "--token", STORE_TOKEN], capsys,
        )

        assert code == 0, err
        assert MoodleConfig.load().token == STORE_TOKEN
        assert [blob for _, _, blob in windows_vault.values()] == [STORE_TOKEN]

    def test_a_second_account_on_one_site_replaces_the_first_cleanly(
        self, windows_vault, config_path, no_env_token, capsys,
    ):
        """The backend moves the first account's credential aside to write
        the second; setup's clean-up and logout still find each."""
        with patch("worsaga.cli.test_connection", return_value={"userid": 42}):
            _run(["setup", "--url", SITE, "--token", FILE_TOKEN], capsys)
        previous = json.loads(config_path.read_text())
        with patch("worsaga.cli.test_connection", return_value={"userid": 43}):
            _run(["setup", "--url", SITE, "--token", STORE_TOKEN], capsys)

        # Setup replaces the configuration it found: 42's token goes.
        assert previous["userid"] == 42
        assert [blob for _, _, blob in windows_vault.values()] == [STORE_TOKEN]
        code, _, err = _run(["logout"], capsys)
        assert code == 0, err
        assert windows_vault == {}


@pytest.fixture
def vault(package_backend, memory_vault, monkeypatch):
    """Windows Credential Manager's rules in memory, behind the real backend.

    Found and judged the real way, so the backend is set to keep entries
    on this machine unless ``KEYRING_PROPERTY_PERSIST`` says otherwise;
    a test that wants another setting builds its own.
    """
    monkeypatch.delenv("KEYRING_PROPERTY_PERSIST", raising=False)
    package_backend(memory_vault.backend(monkeypatch))
    return memory_vault


def _hold(vault, token, persistence, *, service=SERVICE, user=USER):
    vault.credentials[service.casefold()] = {
        "TargetName": service, "UserName": user,
        "CredentialBlob": token, "Persist": persistence,
    }


SESSION, LOCAL_MACHINE = 1, 2
COPY = f"{USER}@{SERVICE}"


def _refuse_the_file(monkeypatch):
    def refuse(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(config, "write_private_file", refuse)


class TestWindowsPersistenceIsReadNotAssumed:
    def test_moving_rewrites_an_equal_token_kept_only_until_sign_out(
        self, vault, config_path,
    ):
        """Moving takes the file's copy away: the one left must last."""
        _hold(vault, FILE_TOKEN, SESSION)
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)

        result = config.move_token_to_store()

        assert result["moved"] is True
        assert vault.held() == {SERVICE: (USER, FILE_TOKEN, LOCAL_MACHINE)}
        assert "token" not in json.loads(config_path.read_text())

    def test_a_failed_setup_gives_back_the_persistence_the_token_had(
        self, monkeypatch, package_backend, memory_vault, config_path,
    ):
        """Not the session-only one the backend is now set to."""
        monkeypatch.setenv("KEYRING_PROPERTY_PERSIST", "session")
        package_backend(memory_vault.backend(monkeypatch))
        _hold(memory_vault, FILE_TOKEN, LOCAL_MACHINE)
        _refuse_the_file(monkeypatch)

        with pytest.raises(PermissionError):
            MoodleConfig.write_config(SITE, STORE_TOKEN, 42, token_storage="keyring")

        assert memory_vault.held() == {SERVICE: (USER, FILE_TOKEN, LOCAL_MACHINE)}

    def test_a_persistence_that_cannot_be_read_keeps_the_files_token(
        self, vault, config_path, monkeypatch,
    ):
        """Unreadable is not "this store has no such setting".

        The token reads back; only looking up how long the entry is kept
        fails. That was taken for the length wanted, and the move took
        away the one copy that outlasts a sign-out.
        """
        _hold(vault, FILE_TOKEN, SESSION)
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        before = config_path.read_bytes()
        backend = credstore._find_backend()
        real_resolve = backend._resolve_credential

        def reads(service, username):
            found = real_resolve(service, username)
            return found and found.value

        def unreadable(service, username):
            raise OSError(5, "Access is denied")

        monkeypatch.setattr(backend, "get_password", reads)
        monkeypatch.setattr(backend, "_resolve_credential", unreadable)

        with pytest.raises(credstore.CredentialStoreError, match="how long"):
            config.move_token_to_store()

        assert config_path.read_bytes() == before
        assert set(vault.held()) == {SERVICE}
        assert vault.held()[SERVICE][:2] == (USER, FILE_TOKEN)

    @pytest.mark.parametrize("vanishes", ["once", "every time"])
    def test_an_entry_gone_while_its_persistence_is_looked_up_is_not_kept(
        self, vault, config_path, monkeypatch, vanishes,
    ):
        """It was just read, so not finding it is not "no such setting".

        The entry held the token, and was gone by the time how long it is
        kept was asked: that read as a store with no persistence at all,
        which is taken for the one wanted, and the move took the file's
        copy away from an empty store. Wherever the token ends up, it is
        somewhere.
        """
        _hold(vault, FILE_TOKEN, LOCAL_MACHINE)
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        before = config_path.read_bytes()
        backend = credstore._find_backend()
        real_resolve = backend._resolve_credential
        looked = []

        def reads(service, username):
            found = real_resolve(service, username)
            return found and found.value

        def gone_by_now(service, username):
            if vanishes == "every time" or not looked:
                vault.credentials.clear()
            looked.append(service)
            return real_resolve(service, username)

        monkeypatch.setattr(backend, "get_password", reads)
        monkeypatch.setattr(backend, "_resolve_credential", gone_by_now)

        try:
            moved = config.move_token_to_store()["moved"]
        except credstore.CredentialStoreError:
            moved = False

        assert looked
        if moved:
            assert vault.held() == {SERVICE: (USER, FILE_TOKEN, LOCAL_MACHINE)}
        else:
            assert config_path.read_bytes() == before
        assert vanishes == "every time" or moved


class TestTheCopyWindowsMovesAside:
    def test_an_interruption_while_it_is_removed_puts_the_earlier_token_back(
        self, vault, monkeypatch,
    ):
        """The write went through; the tidying after it was cut short."""
        _hold(vault, FILE_TOKEN, LOCAL_MACHINE)
        backend = credstore._find_backend()
        real_get = backend.get_password
        interrupted = []

        def get(service, username):
            if service == COPY and not interrupted:
                interrupted.append(service)
                raise KeyboardInterrupt
            return real_get(service, username)

        monkeypatch.setattr(backend, "get_password", get)

        with pytest.raises(KeyboardInterrupt):
            credstore.save_token(SERVICE, USER, STORE_TOKEN)

        assert interrupted == [COPY]
        assert vault.held() == {SERVICE: (USER, FILE_TOKEN, LOCAL_MACHINE)}

    def test_is_removed_when_the_write_itself_fails(self, vault):
        """The backend moved the earlier token aside before it failed."""
        _hold(vault, FILE_TOKEN, LOCAL_MACHINE)
        vault.fail_write.add(SERVICE.casefold())

        with pytest.raises(credstore.CredentialStoreError, match="left as it was"):
            credstore.save_token(SERVICE, USER, STORE_TOKEN)

        assert vault.held() == {SERVICE: (USER, FILE_TOKEN, LOCAL_MACHINE)}

    def test_one_that_cannot_be_removed_after_putting_back_is_said(
        self, vault, monkeypatch, config_path,
    ):
        """Not "taken back out" while the new token is still there."""
        _hold(vault, FILE_TOKEN, LOCAL_MACHINE)
        vault.fail_delete.add(COPY.casefold())
        _refuse_the_file(monkeypatch)

        with pytest.raises(OSError) as caught:
            MoodleConfig.write_config(SITE, STORE_TOKEN, 42, token_storage="keyring")

        assert COPY in str(caught.value)
        assert "still in" in str(caught.value)
        assert STORE_TOKEN not in str(caught.value)
        assert vault.held()[SERVICE] == (USER, FILE_TOKEN, LOCAL_MACHINE)


class TestAChainStoresOnlyWhereItWasChecked:
    def test_moving_never_lands_in_a_store_set_to_forget_at_sign_out(
        self, monkeypatch, package_backend, memory_vault, config_path,
    ):
        """The chain's first store only reads; the vault behind it was
        never checked, and is set to keep entries until sign-out."""
        monkeypatch.setenv("KEYRING_PROPERTY_PERSIST", "session")
        package_backend(ReadOnlyStore(), memory_vault.backend(monkeypatch))
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        before = config_path.read_bytes()

        with pytest.raises(credstore.CredentialStoreError):
            config.move_token_to_store()

        assert memory_vault.held() == {}
        assert config_path.read_bytes() == before


class TestAnInterruptionBeforeTheFileIsWritten:
    """Ctrl+C is not a crash: the store is put back, then it goes on."""

    @staticmethod
    def _interrupt(monkeypatch, *, once_written=False):
        real = config.write_private_file

        def write(path, data, **kwargs):
            if once_written:
                real(path, data, **kwargs)
            raise KeyboardInterrupt

        monkeypatch.setattr(config, "write_private_file", write)

    def test_a_new_entry_is_taken_back_out(
        self, memory_store, config_path, monkeypatch,
    ):
        self._interrupt(monkeypatch)

        with pytest.raises(KeyboardInterrupt):
            MoodleConfig.write_config(SITE, STORE_TOKEN, 42, token_storage="keyring")

        assert memory_store.entries == {}

    def test_a_replaced_entry_gets_its_token_back(
        self, memory_store, config_path, monkeypatch,
    ):
        memory_store.entries[(SERVICE, USER)] = FILE_TOKEN
        self._interrupt(monkeypatch)

        with pytest.raises(KeyboardInterrupt):
            MoodleConfig.write_config(SITE, STORE_TOKEN, 42, token_storage="keyring")

        assert memory_store.entries == {(SERVICE, USER): FILE_TOKEN}

    def test_a_move_leaves_everything_where_it_was(
        self, memory_store, config_path, monkeypatch,
    ):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        before = config_path.read_bytes()
        self._interrupt(monkeypatch)

        with pytest.raises(KeyboardInterrupt):
            config.move_token_to_store()

        assert memory_store.entries == {}
        assert config_path.read_bytes() == before

    def test_a_move_cut_short_while_the_file_is_made_reaches_no_store(
        self, memory_store, config_path, monkeypatch,
    ):
        """What the file will say is worked out before the store changes."""
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        before = config_path.read_bytes()

        def interrupted(*args, **kwargs):
            raise KeyboardInterrupt

        monkeypatch.setattr(config.json, "dumps", interrupted)

        with pytest.raises(KeyboardInterrupt):
            config.move_token_to_store()

        monkeypatch.undo()
        assert memory_store.entries == {}
        assert config_path.read_bytes() == before

    def test_once_the_file_is_written_the_store_is_left_as_written(
        self, memory_store, config_path, monkeypatch,
    ):
        """Taking it back out then would leave the token nowhere."""
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        self._interrupt(monkeypatch, once_written=True)

        with pytest.raises(KeyboardInterrupt):
            config.move_token_to_store()

        assert memory_store.entries == {(SERVICE, USER): FILE_TOKEN}
        assert "token" not in json.loads(config_path.read_text())


# ── logout removes the entry setup wrote ──────────────────────────


class TestLogoutFindsTheEntrySetupWrote:
    def test_after_the_user_id_in_the_file_was_changed(
        self, memory_store, site_answers, config_path, no_env_token, capsys,
    ):
        _run(["setup", "--url", SITE, "--token", STORE_TOKEN], capsys)
        edited = json.loads(config_path.read_text())
        edited["userid"] = 43
        config_path.write_text(json.dumps(edited))

        code, out, err = _run(["logout"], capsys)

        assert code == 0, err
        assert memory_store.entries == {}
        assert "token_store" not in json.loads(config_path.read_text())

    def test_a_marked_entry_that_is_not_there_is_a_discrepancy(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        """Not "logged out": the store answering for the wrong backend,
        or an entry removed by hand, looks just the same."""
        _write(
            config_path, url=SITE, userid=42, token_store="keyring",
            token_entry=ENTRY,
        )

        code, out, err = _run(["logout"], capsys)

        assert code == 1
        assert "there is no such entry there" in err
        assert json.loads(config_path.read_text())["token_entry"] == ENTRY

    def test_a_made_up_entry_in_the_file_is_never_removed(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        memory_store.entries[("another-program", "admin")] = STORE_TOKEN
        _write(
            config_path, url=SITE, userid=42, token_store="keyring",
            token_entry={"service": "another-program", "username": "admin"},
        )

        code, _, _ = _run(["logout"], capsys)

        assert code == 1
        assert memory_store.entries == {("another-program", "admin"): STORE_TOKEN}


# ── demo mode ─────────────────────────────────────────────────────


@contextlib.contextmanager
def _reads_refused(path):
    """Record, and refuse, every read of the file at *path* in the block.

    A command that only reads the file leaves it exactly as it was, so
    comparing its bytes afterwards cannot tell; this can. Reads through
    the config module's loader and through ``open`` are both caught.
    """
    target = os.path.normcase(os.path.abspath(path))
    reads = []

    def named(file):
        return isinstance(file, (str, os.PathLike)) and (
            os.path.normcase(os.path.abspath(os.fspath(file))) == target
        )

    def refuse(how):
        reads.append(how)
        raise AssertionError(f"{path} was read ({how})")

    real_load = config._load_config_file

    def load(file):
        return refuse("the config loader") if named(file) else real_load(file)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(config, "_load_config_file", load)
        for owner in (builtins, io):
            def guarded(file, mode="r", *args, _real=owner.open, **kwargs):
                if named(file) and not any(flag in mode for flag in "wax+"):
                    refuse("open")
                return _real(file, mode, *args, **kwargs)

            patch.setattr(owner, "open", guarded)
        yield reads


def _probes_recorded(monkeypatch, store):
    """Count every time the credential store is looked for."""
    probes = []

    def find():
        probes.append(1)
        return store

    monkeypatch.setattr(credstore, "_find_backend", find)
    return probes


class TestDemoModeNeverTouchesRealCredentials:
    def test_setup_move_to_keyring(self, memory_store, config_path, capsys):
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        before = config_path.read_bytes()

        with _reads_refused(config_path) as reads:
            code, out, err = _run(["--demo", "setup", "--move-to-keyring"], capsys)

        assert code == 1
        assert "demo mode" in err
        assert reads == []
        assert config_path.read_bytes() == before
        assert memory_store.calls == []

    @pytest.mark.parametrize("argv", [
        ["--demo", "setup", "--url", SITE, "--token-stdin"],
        ["--demo", "--token-stdin", "setup", "--url", SITE],
    ], ids=["setup-flag", "top-level-flag"])
    def test_setup_leaves_standard_input_alone(
        self, memory_store, config_path, monkeypatch, capsys, argv,
    ):
        """The token piped in was read, and then thrown away with the
        refusal: a password manager had been asked for it for nothing."""
        waiting = io.StringIO(f"{STORE_TOKEN}\n")
        monkeypatch.setattr("sys.stdin", waiting)

        code, _, err = _run(argv, capsys)

        assert code == 1
        assert "demo mode uses no credentials" in err
        assert waiting.tell() == 0
        assert not config_path.exists()

    def test_purge_of_the_stored_token(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN
        before = config_path.read_bytes()

        with _reads_refused(config_path) as reads:
            _run(["--demo", "purge", "--config", "--yes"], capsys)
            _run(["--demo", "purge"], capsys)

        assert reads == []
        assert memory_store.calls == []
        assert config_path.read_bytes() == before

    @pytest.mark.parametrize("argv", [
        ["--demo", "doctor"], ["--demo", "--json", "doctor"],
        ["--demo", "config"], ["--demo", "--json", "config"],
    ])
    def test_diagnostics(
        self, memory_store, no_env_token, config_path, monkeypatch, capsys, argv,
    ):
        _write(
            config_path, url=SITE, userid=42, token=FILE_TOKEN,
            token_store="keyring",
        )
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN
        probes = _probes_recorded(monkeypatch, memory_store)

        with _reads_refused(config_path) as reads:
            code, out, err = _run(argv, capsys)

        assert code == 0, err
        assert reads == []
        assert probes == []
        assert memory_store.calls == []
        assert "demo" in out.lower()

    def test_mcp_server_startup(
        self, memory_store, no_env_token, config_path, monkeypatch,
    ):
        pytest.importorskip("mcp")
        from worsaga import mcp_server

        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN
        monkeypatch.setenv("WORSAGA_DEMO", "1")

        mcp_server._arm_redaction()

        assert memory_store.calls == []
        assert FILE_TOKEN not in known_secrets()


# ── doctor on a failed connection ─────────────────────────────────


class TestDoctorOnAFailedConnection:
    def test_a_rejected_token_comes_with_where_the_tokens_are(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        from worsaga.client import MoodleRequestError

        _write(
            config_path, url=SITE, userid=42, token=FILE_TOKEN,
            token_store="keyring",
        )
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN
        rejected = MoodleRequestError("Invalid token", errorcode="invalidtoken")

        with patch("worsaga.cli.test_connection", side_effect=rejected):
            code, out, _ = _run(["doctor"], capsys)

        assert code == 1
        assert "kept in two places" in out
        assert "differ" in out
        assert FILE_TOKEN not in out and STORE_TOKEN not in out

    def test_a_site_without_web_services_is_not_about_the_token(
        self, memory_store, no_env_token, config_path, capsys,
    ):
        from worsaga.client import MoodleServiceDisabledError

        _write(config_path, url=SITE, userid=42, token_store="keyring")
        memory_store.entries[(SERVICE, USER)] = STORE_TOKEN

        with patch(
            "worsaga.cli.test_connection",
            side_effect=MoodleServiceDisabledError(errorcode="enablewsdescription"),
        ):
            code, out, _ = _run(["doctor"], capsys)

        assert code == 1
        assert "Token:" not in out


def test_a_store_no_test_made_is_refused_and_recorded():
    """Guards the guard below: the package's own null store is not ours."""
    null = pytest.importorskip("keyring.backends.null")
    from conftest import REAL_STORE_CALLS

    before = len(REAL_STORE_CALLS)
    with pytest.raises(AssertionError, match="real credential store"):
        credstore._ask(null.Keyring(), "get_password", SERVICE, USER)
    assert REAL_STORE_CALLS[before:] == ["keyring.backends.null.Keyring"]
    del REAL_STORE_CALLS[before:]


def _class_from_elsewhere(tmp_path, source, name):
    """A class defined in a module of its own outside the tests, as an
    installed package's is."""
    import importlib.util

    module_name = f"elsewhere_{tmp_path.name}"
    path = tmp_path / f"{module_name}.py"
    path.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[module_name]
        raise
    return getattr(module, name), module_name


class TestTheGuardKnowsTheTestsOwnStores:
    """A store the tests made is one defined in the tests; every other
    one, from whatever package, is a machine's."""

    def test_a_backend_from_another_package_is_refused(self, tmp_path):
        from conftest import REAL_STORE_CALLS

        backend, module_name = _class_from_elsewhere(tmp_path, (
            "class VaultKeyring:\n"
            "    priority = 5\n"
            "    def get_password(self, service, username):\n"
            "        return None\n"
        ), "VaultKeyring")
        before = len(REAL_STORE_CALLS)
        try:
            with pytest.raises(AssertionError, match="real credential store"):
                credstore._ask(backend(), "get_password", SERVICE, USER)
            assert REAL_STORE_CALLS[before:] == [f"{module_name}.VaultKeyring"]
        finally:
            del REAL_STORE_CALLS[before:]
            sys.modules.pop(module_name, None)

    def test_a_store_of_the_tests_that_asks_another_is_refused(
        self, memory_store, monkeypatch,
    ):
        """The one that answers is what counts, and not the one asked."""
        null = pytest.importorskip("keyring.backends.null")
        from conftest import REAL_STORE_CALLS

        monkeypatch.setattr(memory_store, "get_password", null.Keyring().get_password)
        before = len(REAL_STORE_CALLS)
        with pytest.raises(AssertionError, match="real credential store"):
            credstore._ask(memory_store, "get_password", SERVICE, USER)
        assert REAL_STORE_CALLS[before:] == ["keyring.backends.null.Keyring"]
        del REAL_STORE_CALLS[before:]

    def test_the_method_checked_is_the_one_that_is_called(self, monkeypatch):
        """One that is another each time it is looked up."""
        null = pytest.importorskip("keyring.backends.null")
        from conftest import REAL_STORE_CALLS

        class Changing:
            looked_up = 0

            @property
            def get_password(self):
                self.looked_up += 1
                return (null.Keyring().get_password if self.looked_up > 1
                        else lambda *_: "of the tests")

        before = len(REAL_STORE_CALLS)
        store = Changing()
        assert credstore._ask(store, "get_password", SERVICE, USER) == "of the tests"
        assert store.looked_up == 1 and len(REAL_STORE_CALLS) == before

    def test_the_windows_backend_only_over_an_api_the_tests_made(
        self, tmp_path, monkeypatch, memory_vault,
    ):
        from conftest import REAL_STORE_CALLS

        backend = memory_vault.backend(monkeypatch)
        assert credstore._ask(backend, "get_password", SERVICE, USER) is None

        windows = sys.modules[type(backend).__module__]
        api, module_name = _class_from_elsewhere(tmp_path, (
            "class CredentialApi:\n"
            "    @staticmethod\n"
            "    def CredRead(Type, TargetName):\n"
            "        raise AssertionError('the API from elsewhere was reached')\n"
        ), "CredentialApi")
        monkeypatch.setattr(windows, "win32cred", api)
        before = len(REAL_STORE_CALLS)
        try:
            with pytest.raises(AssertionError, match="real credential store"):
                credstore._ask(backend, "get_password", SERVICE, USER)
            assert REAL_STORE_CALLS[before:] == [
                "keyring.backends.Windows.WinVaultKeyring",
            ]
        finally:
            del REAL_STORE_CALLS[before:]
            sys.modules.pop(module_name, None)

    def test_a_refusal_a_test_handled_still_fails_the_run(self, tmp_path):
        """Checked when the whole run is over, not by a test that may have
        run before the call it was meant to catch."""
        import subprocess

        pytest.importorskip("keyring.backends.null")
        tests = Path(__file__).resolve().parent
        source = tests.parent / "src"
        (tmp_path / "test_handled.py").write_text(
            "from keyring.backends import null\n"
            "from worsaga import credstore\n"
            "\n"
            "def test_handles_the_refusal():\n"
            "    try:\n"
            "        credstore._ask(null.Keyring(), 'get_password', 'svc', 'user')\n"
            "    except AssertionError:\n"
            "        pass\n",
            encoding="utf-8",
        )
        env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(source), str(tests)]),
        }

        run = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
             "-p", "conftest", "--basetemp", str(tmp_path / "inner"),
             "--rootdir", str(tmp_path), str(tmp_path / "test_handled.py")],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300,
        )

        said = run.stdout + run.stderr
        assert run.returncode != 0, said
        assert "1 passed" in said and "1 error" in said, said
        assert "keyring.backends.null.Keyring" in said, said


class TestAUserIdNoAccountHas:
    """A negative user id, or one in digits other than 0-9, names no
    account and no entry Worsaga writes. Setup refuses it before asking
    the site anything, rather than after, inside the credential store."""

    def test_setup_refuses_it_before_any_request(
        self, memory_store, site_answers, config_path, capsys,
    ):
        code, _, err = _run(
            ["setup", "--url", SITE, "--token", STORE_TOKEN, "--userid", "-5"],
            capsys,
        )

        assert code == 1
        assert "must be a whole number" in err
        assert "-5" not in err
        site_answers.assert_not_called()
        assert memory_store.entries == {}
        assert not config_path.exists()

    @pytest.mark.parametrize("typed", ["-5", "\u0664\u0662", "\u00b2"])
    def test_typed_at_the_prompt_it_is_refused_too(
        self, memory_store, site_answers, config_path, monkeypatch, capsys,
        typed,
    ):
        monkeypatch.setattr("worsaga.cli._stdin_is_interactive", lambda: True)
        replies = iter([SITE, typed])
        monkeypatch.setattr("builtins.input", lambda prompt="": next(replies))
        monkeypatch.setattr("getpass.getpass", lambda prompt="": FILE_TOKEN)

        code, _, err = _run(["setup"], capsys)

        assert code == 1
        assert "User ID must be a number of 0 or more" in err
        site_answers.assert_not_called()
        assert memory_store.entries == {}

    @pytest.mark.parametrize("before_setup", [False, True], ids=["setup-flag", "top-level-flag"])
    @pytest.mark.parametrize("typed", ["-5", "\u0664\u0662", "4_2"])
    def test_given_as_a_flag_it_is_checked_as_typed(
        self, memory_store, site_answers, config_path, capsys, typed,
        before_setup,
    ):
        # int() reads a sign, other scripts' digits and underscores as a
        # number, so argparse alone would have turned each of these into
        # an id before setup could look at it.
        flag = ["--userid", typed]
        rest = ["--url", SITE, "--token", STORE_TOKEN]
        argv = [*flag, "setup", *rest] if before_setup else ["setup", *rest, *flag]

        code, _, err = _run(argv, capsys)

        assert code == 1
        assert "must be a whole number" in err
        assert typed not in err
        site_answers.assert_not_called()
        assert memory_store.entries == {}
        assert not config_path.exists()

    @pytest.mark.parametrize("before_setup", [False, True], ids=["setup-flag", "top-level-flag"])
    @pytest.mark.parametrize("typed", ["-5", "\u0664\u0662"])
    def test_given_as_a_flag_to_guided_setup_it_is_refused_before_any_prompt(
        self, memory_store, site_answers, config_path, monkeypatch, capsys,
        typed, before_setup,
    ):
        monkeypatch.setattr("worsaga.cli._stdin_is_interactive", lambda: True)
        asked = []
        replies = iter([SITE, ""])

        def answer(prompt=""):
            asked.append(prompt)
            return next(replies)

        monkeypatch.setattr("builtins.input", answer)
        monkeypatch.setattr("getpass.getpass", lambda prompt="": FILE_TOKEN)
        flag = ["--userid", typed]
        argv = [*flag, "setup"] if before_setup else ["setup", *flag]

        code, _, err = _run(argv, capsys)

        assert code == 1
        assert "must be a whole number" in err
        assert asked == []
        site_answers.assert_not_called()
        assert memory_store.entries == {}
        assert not config_path.exists()

    @pytest.mark.parametrize("before_setup", [False, True], ids=["setup-flag", "top-level-flag"])
    def test_refused_before_the_token_is_read_from_standard_input(
        self, memory_store, site_answers, config_path, monkeypatch, capsys,
        before_setup,
    ):
        read = []
        monkeypatch.setattr(
            "worsaga.cli._read_token_from_stdin",
            lambda: read.append(True) or STORE_TOKEN,
        )
        flag = ["--userid", "-5"]
        rest = ["--url", SITE, "--token-stdin"]
        argv = [*flag, "setup", *rest] if before_setup else ["setup", *rest, *flag]

        code, _, err = _run(argv, capsys)

        assert code == 1
        assert "must be a whole number" in err
        assert read == []
        site_answers.assert_not_called()
        assert not config_path.exists()

    @pytest.mark.parametrize("before_setup", [False, True], ids=["setup-flag", "top-level-flag"])
    @pytest.mark.parametrize("typed", ["0_0", "0"])
    def test_moving_the_token_takes_no_user_id_not_even_zero(
        self, memory_store, config_path, monkeypatch, capsys, typed,
        before_setup,
    ):
        """0 is a number like any other here: given, it is refused, where
        the move once went ahead as though none had been given."""
        moved = []
        monkeypatch.setattr(
            "worsaga.cli.move_token_to_store", lambda: moved.append(True) or {},
        )
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)
        flag = ["--userid", typed]
        argv = (
            [*flag, "setup", "--move-to-keyring"] if before_setup
            else ["setup", "--move-to-keyring", *flag]
        )

        code, _, err = _run(argv, capsys)

        assert code == 1
        assert "must be a whole number" in err or "takes no" in err
        assert moved == []
        assert json.loads(config_path.read_text())["token"] == FILE_TOKEN

    @pytest.mark.parametrize(
        "argv",
        [
            ["setup", "--move-to-keyring", "--token-stdin"],
            ["--token-stdin", "setup", "--move-to-keyring"],
            ["setup", "--move-to-keyring", "--userid", "0", "--token-stdin"],
            ["--userid", "0", "setup", "--move-to-keyring", "--token-stdin"],
            ["setup", "--move-to-keyring", "--url", SITE, "--token-stdin"],
            ["--url", SITE, "setup", "--move-to-keyring", "--token-stdin"],
            ["setup", "--move-to-keyring", "--save-to", "file", "--token-stdin"],
        ],
        ids=[
            "token-stdin", "top-level-token-stdin", "userid-zero",
            "top-level-userid-zero", "url", "top-level-url", "save-to",
        ],
    )
    def test_moving_the_token_is_refused_before_standard_input_is_read(
        self, memory_store, config_path, monkeypatch, capsys, argv,
    ):
        """An option the move takes none of is refused first: a token piped
        in beside it was read, and then thrown away with the refusal."""
        read, moved = [], []
        monkeypatch.setattr(
            "worsaga.cli._read_token_from_stdin",
            lambda: read.append(True) or STORE_TOKEN,
        )
        monkeypatch.setattr(
            "worsaga.cli.move_token_to_store", lambda: moved.append(True) or {},
        )
        _write(config_path, url=SITE, userid=42, token=FILE_TOKEN)

        code, _, err = _run(argv, capsys)

        assert code == 1
        assert "--move-to-keyring moves the token already in the config file" in err
        assert read == []
        assert moved == []
        assert json.loads(config_path.read_text())["token"] == FILE_TOKEN

    @pytest.mark.parametrize(
        "argv",
        [
            ["setup", "--move-to-keyring", "--token", FILE_TOKEN],
            ["--token", FILE_TOKEN, "setup", "--move-to-keyring"],
            ["--demo", "setup", "--url", SITE, "--token", FILE_TOKEN],
            ["setup", "--url", SITE, "--token", FILE_TOKEN, "--userid", "0_0"],
        ],
        ids=["move", "move-top-level", "demo", "bad-user-id"],
    )
    def test_a_token_typed_in_the_open_is_warned_about_even_when_refused(
        self, memory_store, config_path, capsys, argv,
    ):
        """It is in the shell's history by then, whatever becomes of the
        command, and the warning came only after every refusal."""
        code, _, err = _run(argv, capsys)

        assert code == 1
        assert err.count("shell history and process listings can expose it") == 1
        assert err.index("Warning: --token") < err.index("Error: ")
        assert FILE_TOKEN not in err

    @pytest.mark.parametrize("argv", [
        ["setup", "--token", FILE_TOKEN, "--token-stdin"],
        ["setup", f"--token={FILE_TOKEN}", "--userid"],
        ["--token", FILE_TOKEN, "no-such-command"],
        ["--token", FILE_TOKEN, "--json", "--yaml", "courses"],
        ["--tok", FILE_TOKEN, "courses"],
    ], ids=["both", "no value", "no command", "two formats", "cut short"])
    def test_nor_by_a_line_that_cannot_be_read(self, config_path, capsys, argv):
        code, _, err = _run(argv, capsys)

        assert code == 2
        assert err.count("shell history and process listings can expose it") == 1
        assert err.startswith("Warning: --token")
        assert FILE_TOKEN not in err

    @pytest.mark.parametrize("argv", [
        ["--token-stdin", "no-such-command"],
        # A word to search for, after the end of the options.
        ["--demo", "search", "ECON101", "--", "--token"],
    ])
    def test_a_token_that_was_not_typed_is_not_warned_about(self, capsys, argv):
        _, _, err = _run(argv, capsys)
        assert "can expose it" not in err

    @pytest.mark.parametrize("before_setup", [False, True], ids=["setup-flag", "top-level-flag"])
    @pytest.mark.parametrize("given", ["7", "0"])
    def test_guided_setup_takes_the_flag_and_does_not_ask_again(
        self, memory_store, config_path, monkeypatch, capsys, before_setup,
        given,
    ):
        """The site reports another id; the one given is the one saved,
        0 included, before setup or after it."""
        monkeypatch.setattr("worsaga.cli._stdin_is_interactive", lambda: True)
        monkeypatch.setattr(
            "worsaga.cli.test_connection", lambda cfg: {"userid": 999},
        )
        asked = []
        replies = iter([SITE])

        def answer(prompt=""):
            asked.append(prompt)
            return next(replies)

        monkeypatch.setattr("builtins.input", answer)
        monkeypatch.setattr("getpass.getpass", lambda prompt="": STORE_TOKEN)
        flag = ["--userid", given]
        argv = [*flag, "setup"] if before_setup else ["setup", *flag]

        code, _, err = _run(argv, capsys)

        assert code == 0, err
        assert not any("User ID" in prompt for prompt in asked), asked
        assert json.loads(config_path.read_text())["userid"] == int(given)

    @pytest.mark.parametrize("before_setup", [False, True], ids=["setup-flag", "top-level-flag"])
    @pytest.mark.parametrize("given", ["7", "0"])
    def test_a_whole_number_given_as_a_flag_is_saved(
        self, memory_store, site_answers, config_path, capsys, before_setup,
        given,
    ):
        """The site reports 42; the one given is the one saved, 0 included."""
        flag = ["--userid", given]
        rest = ["--url", SITE, "--token", STORE_TOKEN]
        argv = [*flag, "setup", *rest] if before_setup else ["setup", *rest, *flag]

        code, _, err = _run(argv, capsys)

        assert code == 0, err
        saved = json.loads(config_path.read_text())
        assert saved["userid"] == int(given)
        assert type(saved["userid"]) is int

    @pytest.mark.parametrize(
        "first, second, saved",
        [("0", "7", 7), ("7", "0", 7), ("5", "7", 5)],
        ids=["zero-then-seven", "seven-then-zero", "both-given"],
    )
    def test_given_in_both_places_the_one_before_setup_is_taken_unless_zero(
        self, memory_store, site_answers, config_path, capsys, first, second,
        saved,
    ):
        """Guards the guard: as before, of two, the one before ``setup``
        is taken unless it is 0."""
        argv = [
            "--userid", first, "setup", "--url", SITE, "--token", STORE_TOKEN,
            "--userid", second,
        ]

        code, _, err = _run(argv, capsys)

        assert code == 0, err
        assert json.loads(config_path.read_text())["userid"] == saved

    def test_the_top_level_flag_still_reaches_other_commands_as_a_number(
        self, monkeypatch, capsys,
    ):
        seen = {}

        def load(**kwargs):
            seen.update(kwargs)
            raise ValueError("stop here")

        monkeypatch.setattr("worsaga.cli.MoodleConfig.load", load)

        _run(["--url", SITE, "--userid", "42", "courses"], capsys)

        assert seen["userid"] == 42
        assert type(seen["userid"]) is int

    def test_the_top_level_flag_still_refuses_what_is_no_number(self, capsys):
        code, _, err = _run(["--userid", "seven", "courses"], capsys)

        assert code == 2
        assert "argument --userid: invalid int value" in err

    def test_moving_a_token_says_what_is_wrong_with_the_file(
        self, memory_store, config_path, capsys,
    ):
        _write(config_path, url=SITE, userid=-5, token=FILE_TOKEN)
        before = config_path.read_bytes()

        code, _, err = _run(["setup", "--move-to-keyring"], capsys)

        assert code == 1
        assert "'userid' in the credentials file must be a whole number" in err
        assert "entry name" not in err
        assert memory_store.entries == {}
        assert config_path.read_bytes() == before

    @pytest.mark.parametrize("value", [-5, -5.0, "-5", "\u0664\u0662", "\u00b2", "4 2"])
    def test_whole_userid_takes_none_of_these(self, value):
        with pytest.raises(ValueError) as exc:
            config.whole_userid(value)
        assert "not repeated" in str(exc.value)

    @pytest.mark.parametrize("value, number", [
        (0, 0), (42, 42), (42.0, 42), ("42", 42), (" 42 ", 42), ("", 0), (None, 0),
    ])
    def test_whole_userid_still_takes_these(self, value, number):
        assert config.whole_userid(value) == number


def test_no_test_here_touched_the_real_store():
    """The guard itself: the seam is replaced for every test, and no test
    run before this one asked a store the tests did not make."""
    from conftest import REAL_STORE_CALLS

    with pytest.raises(credstore._Unavailable):
        credstore._find_backend()
    assert os.environ["PYTHON_KEYRING_BACKEND"] == "keyring.backends.null.Keyring"
    assert purge.credstore is credstore
    assert REAL_STORE_CALLS == []
