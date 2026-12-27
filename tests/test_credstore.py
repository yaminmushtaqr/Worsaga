"""Tests for the credential-store adapter, :mod:`worsaga.credstore`.

No test here reaches the store of the machine it runs on. The adapter's
one seam, ``_find_backend``, is replaced by ``conftest.py`` for every test;
the tests that exercise the real ``_find_backend`` give it a stand-in
``keyring`` module through ``sys.modules``, and the few that use the real
package set its backend to one of its own do-nothing ones for the length
of the test.
"""

import contextlib
import importlib.abc
import importlib.util
import io
import os
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

from worsaga import credstore
from worsaga.credstore import CredentialStoreError
from worsaga.redact import DISCARDED_STREAM, discarding_prints, known_secrets, redact_text

from conftest import MemoryCredentialStore, ReadOnlyStore

SITE = "https://moodle.test.invalid"
TOKEN = "store-token-" + "0123456789"
OLD_TOKEN = "an-older-token-" + "0123456789"
SERVICE, USER = credstore.entry_name(SITE, 42)


#: The real function, captured at import, before any fixture replaces it.
_REAL_FIND_BACKEND = credstore._find_backend


def _fake_keyring(monkeypatch, backend=None, *, raises=None):
    """Install a stand-in ``keyring`` module whose get_keyring returns *backend*."""
    module = types.ModuleType("keyring")

    def get_keyring():
        if raises is not None:
            raise raises
        return backend

    module.get_keyring = get_keyring
    monkeypatch.setitem(sys.modules, "keyring", module)
    monkeypatch.setattr(credstore, "_find_backend", _REAL_FIND_BACKEND)
    return module


def _backend_class(
    priority, *, name="Stand-in", persist=False, module=__name__,
    class_name="StandInKeyring",
):
    attributes = {
        "__module__": module,
        "priority": priority,
        "name": name,
        "get_password": lambda self, s, u: None,
        "set_password": lambda self, s, u, p: None,
        "delete_password": lambda self, s, u: None,
    }
    if persist:
        attributes["persist"] = "enterprise"
    return type(class_name, (), attributes)


def _chain(*members):
    """A stand-in for the package's chainer: a priority of 10 over *members*."""
    return type("ChainerBackend", (), {
        "priority": 10, "name": "keyring ChainerBackend",
        "backends": list(members),
    })()


class _BrokenKeyring(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Make ``import keyring`` fail the way a broken install does."""

    def __init__(self, error):
        self.error = error

    def find_spec(self, name, path=None, target=None):
        if name == "keyring":
            return importlib.util.spec_from_loader(name, self)
        return None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        raise self.error


class TestEntryNames:
    def test_one_entry_per_site_and_account(self):
        service, user = credstore.entry_name(SITE, 42)

        assert service.startswith("worsaga:")
        assert len(service) == len("worsaga:") + 16
        assert user == "user id 42"
        assert credstore.is_entry_name(service, user)

    def test_the_site_address_is_not_in_the_name(self):
        """A name is printed without the token having been read, and an
        address can carry anything, a pasted token included."""
        service, _ = credstore.entry_name(f"{SITE}/{TOKEN}", 42)

        assert TOKEN not in service
        assert "moodle.test.invalid" not in service

    def test_two_sites_never_share_an_entry(self):
        assert credstore.entry_name(SITE, 42) != credstore.entry_name(
            "https://other.test.invalid", 42,
        )

    def test_paths_differing_only_in_case_never_share_one_either(self):
        """Windows Credential Manager compares names without regard to
        case; a Moodle path may not."""
        upper = credstore.entry_name(f"{SITE}/Study", 42)
        lower = credstore.entry_name(f"{SITE}/study", 42)

        assert not credstore.same_entry(upper, lower)

    def test_two_accounts_on_one_site_never_share_an_entry(self):
        assert credstore.entry_name(SITE, 42) != credstore.entry_name(SITE, 43)

    def test_an_unknown_user_id_is_zero(self):
        assert credstore.entry_name(SITE, None)[1] == "user id 0"

    def test_a_user_id_written_as_text_is_the_same_account(self):
        assert credstore.entry_name(SITE, "42") == credstore.entry_name(SITE, 42)

    def test_the_same_entry_in_another_letter_case_is_the_same_entry(self):
        assert credstore.same_entry((SERVICE, USER), (SERVICE.upper(), USER.upper()))

    @pytest.mark.parametrize("name", [
        ("worsaga:https://moodle.test.invalid", "user id 42"),
        ("some-other-program", "user id 42"),
        (SERVICE, "admin"),
        (SERVICE, None),
    ])
    def test_only_names_of_worsagas_own_shape_are_its_entries(self, name):
        assert not credstore.is_entry_name(*name)


class TestWhetherAStoreIsUsable:
    def test_the_package_not_installed(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "keyring", None)
        monkeypatch.setattr(credstore, "_find_backend", _REAL_FIND_BACKEND)

        status = credstore.status()

        assert status.state == credstore.NOT_INSTALLED
        assert not status.ready
        assert "not installed" in status.reason

    @pytest.mark.parametrize("error", [
        ModuleNotFoundError("No module named 'jaraco'", name="jaraco"),
        ImportError("DLL load failed"),
        RuntimeError("something else entirely"),
    ])
    def test_an_installed_package_that_fails_to_load_is_unusable(
        self, monkeypatch, error,
    ):
        """Not "not installed": that answer writes plain text without
        asking, and installing the extra asked for the opposite."""
        monkeypatch.delitem(sys.modules, "keyring", raising=False)
        monkeypatch.setattr(sys, "meta_path", [_BrokenKeyring(error), *sys.meta_path])
        monkeypatch.setattr(credstore, "_find_backend", _REAL_FIND_BACKEND)

        status = credstore.status()

        assert status.state == credstore.UNUSABLE
        assert "could not be loaded" in status.reason

    @pytest.mark.parametrize("priority", [0, -1, 0.0])
    def test_a_backend_the_package_would_not_recommend_is_unusable(
        self, monkeypatch, priority,
    ):
        """keyring's fail (0) and null (-1) backends, and the empty chainer."""
        _fake_keyring(monkeypatch, _backend_class(priority, name="null Keyring")())

        status = credstore.status()

        assert status.state == credstore.UNUSABLE
        assert "keeps nothing" in status.reason
        assert "null Keyring" in status.reason

    def test_a_priority_below_the_packages_own_bar_is_unusable(self, monkeypatch):
        """keyring.core.recommended: a priority of at least 1."""
        _fake_keyring(monkeypatch, _backend_class(0.6, name="encrypted file")())

        status = credstore.status()

        assert status.state == credstore.UNUSABLE
        assert "does not itself recommend" in status.reason

    @pytest.mark.parametrize("priority", [0.5, 5])
    def test_a_plain_text_backend_is_unusable_whatever_it_claims(
        self, monkeypatch, priority,
    ):
        plain = _backend_class(
            priority, name="file PlaintextKeyring", module="keyrings.alt.file",
            class_name="PlaintextKeyring",
        )()
        _fake_keyring(monkeypatch, plain)

        status = credstore.status()

        assert status.state == credstore.UNUSABLE
        assert "plain text" in status.reason

    def test_a_plain_text_backend_inside_a_chain_is_unusable(self, monkeypatch):
        plain = _backend_class(
            0.5, name="file PlaintextKeyring", module="keyrings.alt.file",
            class_name="PlaintextKeyring",
        )()
        _fake_keyring(monkeypatch, _chain(_backend_class(5, name="Vault")(), plain))

        assert "plain text" in credstore.status().reason

    def test_a_chain_is_judged_by_the_backend_that_writes(self, monkeypatch):
        """The chain's priority is 10 whatever it chains."""
        _fake_keyring(monkeypatch, _chain(_backend_class(0.6, name="weak")()))

        status = credstore.status()

        assert status.state == credstore.UNUSABLE
        assert "weak" in status.reason

    def test_a_good_chain_is_named_by_its_writer(self, monkeypatch):
        _fake_keyring(monkeypatch, _chain(
            _backend_class(5, name="Windows Vault")(), _backend_class(3, name="b")(),
        ))

        status = credstore.status()

        assert status.ready
        assert status.backend == "Windows Vault"

    def test_a_backend_that_raises_while_being_chosen_is_unusable(
        self, monkeypatch,
    ):
        _fake_keyring(monkeypatch, raises=RuntimeError("no D-Bus session"))

        status = credstore.status()

        assert status.state == credstore.UNUSABLE
        assert "RuntimeError: no D-Bus session" in status.reason

    def test_a_priority_that_raises_is_unusable(self, monkeypatch):
        """The package's backends raise from ``priority`` when unsuitable."""

        class Unsuitable(type):
            @property
            def priority(cls):
                raise RuntimeError("Requires Windows and pywin32")

        _fake_keyring(monkeypatch, Unsuitable("Backend", (), {})())

        status = credstore.status()

        assert status.state == credstore.UNUSABLE
        assert "Requires Windows" in status.reason

    def test_a_priority_that_is_not_a_number_is_unusable(self, monkeypatch):
        _fake_keyring(monkeypatch, _backend_class("high")())

        assert credstore.status().state == credstore.UNUSABLE

    def test_a_recommended_backend_is_ready(self, monkeypatch):
        _fake_keyring(monkeypatch, _backend_class(5, name="Windows Vault")())

        status = credstore.status()

        assert status.ready
        assert status.backend == "Windows Vault"
        assert "Windows Vault" in status.describe()

    def test_windows_entries_are_kept_on_this_machine(self, monkeypatch):
        """Enterprise persistence roams with the profile; the config file
        is kept out of the roaming profile for the same reason."""
        monkeypatch.delenv("KEYRING_PROPERTY_PERSIST", raising=False)
        backend = _backend_class(5, persist=True)()
        _fake_keyring(monkeypatch, backend)

        status = credstore.status()

        assert backend.persist == "local machine"
        assert status.persistence == credstore.LOCAL_MACHINE
        assert status.persistence_note() == ""

    def test_inside_a_chain_it_is_the_writer_that_is_told(self, monkeypatch):
        monkeypatch.delenv("KEYRING_PROPERTY_PERSIST", raising=False)
        writer = _backend_class(5, persist=True, name="Windows Vault")()
        chain = _chain(writer, _backend_class(3, name="b")())
        _fake_keyring(monkeypatch, chain)

        assert credstore.status().ready
        assert writer.persist == "local machine"
        assert not hasattr(chain, "persist")

    def test_a_setting_that_does_not_take_makes_the_store_unusable(
        self, monkeypatch,
    ):
        """Checked by reading it back: a store that would roam the token
        without being told to is not one to put it in."""
        monkeypatch.delenv("KEYRING_PROPERTY_PERSIST", raising=False)

        class Stubborn:
            priority = 5
            name = "Windows Vault"
            persist = property(lambda self: 3, lambda self, value: None)

        _fake_keyring(monkeypatch, Stubborn())

        status = credstore.status()

        assert status.state == credstore.UNUSABLE
        assert "roams" in status.reason

    def test_a_persistence_the_user_chose_is_left_alone_and_said(
        self, monkeypatch,
    ):
        monkeypatch.setenv("KEYRING_PROPERTY_PERSIST", "session")
        backend = _backend_class(5, persist=True, name="Windows Vault")()
        backend.persist = "session"
        _fake_keyring(monkeypatch, backend)

        status = credstore.status()

        assert backend.persist == "session"
        assert status.persistence == credstore.SESSION
        assert "sign out" in status.persistence_note()


class TestTheRealPackagesPlaceholders:
    """The package's own fail and null backends, not stand-ins for them."""

    @pytest.fixture(autouse=True)
    def real_keyring(self, monkeypatch):
        pytest.importorskip("keyring")
        import keyring.core

        monkeypatch.setattr(credstore, "_find_backend", _REAL_FIND_BACKEND)
        return keyring

    @pytest.mark.parametrize("module_name", ["fail", "null"])
    def test_is_unusable(self, real_keyring, monkeypatch, module_name):
        import importlib

        placeholder = importlib.import_module(
            f"keyring.backends.{module_name}",
        ).Keyring()
        monkeypatch.setattr(real_keyring.core, "_keyring_backend", placeholder)

        status = credstore.status()

        assert status.state == credstore.UNUSABLE
        with pytest.raises(CredentialStoreError):
            credstore.read_token(SERVICE, USER)


class TestReadingSavingDeleting:
    def test_a_token_saved_is_read_back(self, memory_store):
        credstore.save_token(SERVICE, USER, TOKEN)

        assert memory_store.entries == {(SERVICE, USER): TOKEN}
        assert credstore.read_token(SERVICE, USER) == TOKEN

    def test_saving_reads_what_was_there_then_checks_the_token_reads_back(
        self, memory_store,
    ):
        credstore.save_token(SERVICE, USER, TOKEN)

        assert [call[0] for call in memory_store.calls] == ["get", "set", "get"]

    def test_a_store_that_gives_back_something_else_keeps_nothing(
        self, memory_store, monkeypatch,
    ):
        def mangle(service, username, password):
            memory_store.entries[(service, username)] = password[:-3]

        monkeypatch.setattr(memory_store, "set_password", mangle)

        with pytest.raises(CredentialStoreError, match="did not give back"):
            credstore.save_token(SERVICE, USER, TOKEN)
        assert memory_store.entries == {}

    def test_a_write_that_does_nothing_leaves_the_earlier_token(
        self, memory_store, monkeypatch,
    ):
        """Not deleted for reading back wrong: it is the one that works."""
        memory_store.entries[(SERVICE, USER)] = OLD_TOKEN
        monkeypatch.setattr(memory_store, "set_password", lambda s, u, p: None)

        with pytest.raises(CredentialStoreError, match="left as it was"):
            credstore.save_token(SERVICE, USER, TOKEN)
        assert memory_store.entries == {(SERVICE, USER): OLD_TOKEN}

    def test_a_backend_that_deletes_before_it_fails_to_add_is_put_back(
        self, memory_store, monkeypatch,
    ):
        """The macOS backend removes the old item before adding the new."""
        memory_store.entries[(SERVICE, USER)] = OLD_TOKEN
        real_set = memory_store.set_password
        attempts = []

        def delete_then_fail_once(service, username, password):
            attempts.append(password)
            memory_store.entries.pop((service, username), None)
            if len(attempts) == 1:
                raise RuntimeError("User interaction is not allowed")
            real_set(service, username, password)

        monkeypatch.setattr(memory_store, "set_password", delete_then_fail_once)

        with pytest.raises(CredentialStoreError, match="left as it was"):
            credstore.save_token(SERVICE, USER, TOKEN)
        assert memory_store.entries == {(SERVICE, USER): OLD_TOKEN}

    def test_an_earlier_token_that_cannot_be_put_back_is_said(
        self, memory_store, monkeypatch,
    ):
        memory_store.entries[(SERVICE, USER)] = OLD_TOKEN

        def delete_and_fail(service, username, password):
            memory_store.entries.pop((service, username), None)
            raise RuntimeError("locked")

        monkeypatch.setattr(memory_store, "set_password", delete_and_fail)

        with pytest.raises(CredentialStoreError) as caught:
            credstore.save_token(SERVICE, USER, TOKEN)
        assert "could not be put back" in str(caught.value)
        assert OLD_TOKEN not in str(caught.value)
        # Deleted before the add that failed, twice: nothing is left, and
        # that is said rather than left to be found later.
        assert memory_store.entries == {}
        assert "no token is left" in str(caught.value)

    def test_one_that_cannot_be_put_back_after_an_interruption_is_said_too(
        self, memory_store, monkeypatch, capsys,
    ):
        """Ctrl+C goes on up, and what it left behind is not kept quiet."""
        memory_store.entries[(SERVICE, USER)] = OLD_TOKEN
        attempts = []

        def delete_then_stop(service, username, password):
            attempts.append(password)
            memory_store.entries.pop((service, username), None)
            if len(attempts) == 1:
                raise KeyboardInterrupt
            raise RuntimeError("locked")

        monkeypatch.setattr(memory_store, "set_password", delete_then_stop)

        with pytest.raises(KeyboardInterrupt):
            credstore.save_token(SERVICE, USER, TOKEN)

        err = capsys.readouterr().err
        assert attempts == [TOKEN, OLD_TOKEN]
        assert "interrupted while storing the token" in err
        assert "could not be put back" in err
        assert OLD_TOKEN not in err and TOKEN not in err

    @pytest.mark.parametrize("stderr", ["none", "broken"])
    def test_that_warning_goes_nowhere_without_somewhere_to_go(
        self, memory_store, monkeypatch, capsys, stderr,
    ):
        """Not onto stdout, which is an MCP server's protocol, and not in
        place of the interruption when the stream refuses it."""
        memory_store.entries[(SERVICE, USER)] = OLD_TOKEN
        attempts = []

        def delete_then_stop(service, username, password):
            attempts.append(password)
            memory_store.entries.pop((service, username), None)
            if len(attempts) == 1:
                raise KeyboardInterrupt
            raise RuntimeError("locked")

        class _Refusing:
            def write(self, text):
                raise OSError(22, "Invalid argument")

            def flush(self):
                raise OSError(22, "Invalid argument")

        monkeypatch.setattr(memory_store, "set_password", delete_then_stop)
        monkeypatch.setattr("sys.stderr", None if stderr == "none" else _Refusing())

        with pytest.raises(KeyboardInterrupt):
            credstore.save_token(SERVICE, USER, TOKEN)

        monkeypatch.undo()
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize("raises", [False, True], ids=["returns", "raises"])
    def test_what_a_backend_logs_while_it_reads_is_withheld(
        self, memory_store, monkeypatch, raises,
    ):
        """Whether or not anything installed the logging hooks first.

        Nothing has registered the token until the read is over, and the
        backend logs it on the way: on a logger of its own that does not
        propagate, in the message, in its arguments and in a field.
        """
        import io
        import logging

        memory_store.entries[(SERVICE, USER)] = TOKEN
        real_get = memory_store.get_password
        sink = io.StringIO()
        handler = logging.StreamHandler(sink)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s %(detail)s"))
        logger = logging.getLogger("keyring.backends.own")
        logger.propagate = False
        logger.addHandler(handler)

        def chatty(service, username):
            value = real_get(service, username)
            logger.warning(f"found {value}: %.12s", value, extra={"detail": value})
            if raises:
                raise RuntimeError("gone")
            return value

        monkeypatch.setattr(memory_store, "get_password", chatty)
        factory = logging.getLogRecordFactory()
        try:
            if raises:
                with pytest.raises(CredentialStoreError):
                    credstore.read_token(SERVICE, USER)
            else:
                assert credstore.read_token(SERVICE, USER) == TOKEN
        finally:
            logger.removeHandler(handler)
            logger.propagate = True

        shown = sink.getvalue()
        assert shown.startswith("WARNING (log message withheld")
        assert TOKEN not in shown and TOKEN[:12] not in shown
        # And the hooks it put on for the read are off again.
        assert logging.getLogRecordFactory() is factory

    def test_the_same_token_again_writes_nothing(self, memory_store):
        memory_store.entries[(SERVICE, USER)] = TOKEN

        saved = credstore.save_token(SERVICE, USER, TOKEN)

        assert saved.changed is False
        assert "set" not in [call[0] for call in memory_store.calls]

    def test_undoing_a_new_entry_removes_it(self, memory_store):
        saved = credstore.save_token(SERVICE, USER, TOKEN)

        credstore.undo_save(saved, TOKEN)

        assert memory_store.entries == {}

    def test_undoing_a_replacement_puts_the_earlier_token_back(self, memory_store):
        memory_store.entries[(SERVICE, USER)] = OLD_TOKEN
        saved = credstore.save_token(SERVICE, USER, TOKEN)

        credstore.undo_save(saved, TOKEN)

        assert memory_store.entries == {(SERVICE, USER): OLD_TOKEN}

    def test_undoing_leaves_an_entry_someone_else_changed_since(self, memory_store):
        saved = credstore.save_token(SERVICE, USER, TOKEN)
        memory_store.entries[(SERVICE, USER)] = "changed-by-someone-" + "0123456789"

        with pytest.raises(CredentialStoreError, match="left alone"):
            credstore.undo_save(saved, TOKEN)
        assert (SERVICE, USER) in memory_store.entries

    def test_nothing_there_reads_as_none(self, memory_store):
        assert credstore.read_token(SERVICE, USER) is None

    def test_a_token_read_is_registered_for_redaction(self, memory_store):
        memory_store.entries[(SERVICE, USER)] = TOKEN

        credstore.read_token(SERVICE, USER)

        assert TOKEN in known_secrets()
        assert TOKEN not in redact_text(f"the token is {TOKEN}")

    def test_what_an_entry_held_before_is_registered_too(self, memory_store):
        memory_store.entries[(SERVICE, USER)] = OLD_TOKEN

        credstore.save_token(SERVICE, USER, TOKEN)

        assert OLD_TOKEN in known_secrets()

    def test_a_token_saved_is_registered_before_the_store_sees_it(
        self, memory_store, monkeypatch,
    ):
        seen = []
        reads = iter([None, TOKEN])

        def spy(service, username, password):
            seen.append(password in known_secrets())

        monkeypatch.setattr(memory_store, "set_password", spy)
        monkeypatch.setattr(memory_store, "get_password", lambda s, u: next(reads))

        credstore.save_token(SERVICE, USER, TOKEN)

        assert seen == [True]

    def test_deleting_removes_the_entry_and_says_so(self, memory_store):
        memory_store.entries[(SERVICE, USER)] = TOKEN
        other = credstore.entry_name("https://other.test.invalid", 42)
        memory_store.entries[other] = "x" * 12

        assert credstore.delete_token(SERVICE, USER) is True
        assert (SERVICE, USER) not in memory_store.entries
        assert len(memory_store.entries) == 1

    def test_deleting_nothing_is_false_not_an_error(self, memory_store):
        assert credstore.delete_token(SERVICE, USER) is False
        assert "delete" not in [call[0] for call in memory_store.calls]

    def test_an_entry_still_there_after_deleting_is_an_error(
        self, memory_store, monkeypatch,
    ):
        memory_store.entries[(SERVICE, USER)] = TOKEN
        monkeypatch.setattr(memory_store, "delete_password", lambda s, u: None)

        with pytest.raises(CredentialStoreError, match="still in"):
            credstore.delete_token(SERVICE, USER)

    def test_a_name_worsaga_does_not_write_is_never_touched(self, memory_store):
        """A hand-edited config file must not make logout delete another
        program's credential."""
        memory_store.entries[("another-program", "admin")] = TOKEN

        for call in (
            lambda: credstore.read_token("another-program", "admin"),
            lambda: credstore.delete_token("another-program", "admin"),
            lambda: credstore.save_token("another-program", "admin", TOKEN),
        ):
            with pytest.raises(CredentialStoreError, match="not one Worsaga writes"):
                call()
        assert memory_store.calls == []

    def test_no_store_is_an_error_saying_why(self):
        with pytest.raises(CredentialStoreError, match="not installed"):
            credstore.save_token(SERVICE, USER, TOKEN)


class _Weak(MemoryCredentialStore):
    """A store the package itself would not recommend."""

    name = "weak file keyring"
    priority = 0.5


class TestAChainIsWrittenOnlyWhereItWasChecked:
    """The package's own chainer hands a write its first store refuses as
    not implemented on to the next store, which nothing had checked."""

    def test_a_store_that_only_reads_is_not_passed_over(
        self, package_backend, memory_vault, monkeypatch,
    ):
        monkeypatch.delenv("KEYRING_PROPERTY_PERSIST", raising=False)
        package_backend(ReadOnlyStore(), memory_vault.backend(monkeypatch))

        assert credstore.status().backend == ReadOnlyStore.name
        with pytest.raises(CredentialStoreError, match="only reads entries") as caught:
            credstore.save_token(SERVICE, USER, TOKEN)

        assert memory_vault.held() == {}
        assert TOKEN not in str(caught.value)

    def test_nor_is_a_weaker_store_behind_it_written(self, package_backend):
        weak = _Weak()
        package_backend(ReadOnlyStore(), weak)

        with pytest.raises(CredentialStoreError):
            credstore.save_token(SERVICE, USER, TOKEN)

        assert weak.entries == {}

    def test_the_feedback_key_is_held_to_the_same_store(
        self, package_backend, memory_vault, monkeypatch,
    ):
        package_backend(ReadOnlyStore(), memory_vault.backend(monkeypatch))
        key_service, key_user = credstore.key_entry_name(SERVICE, USER)

        with pytest.raises(CredentialStoreError, match="feedback key"):
            credstore.save_token(
                key_service, key_user, "k" * 64, what="feedback key",
            )

        assert memory_vault.held() == {}

    def test_the_first_store_is_the_only_one_read_written_and_tidied(
        self, package_backend, memory_vault, monkeypatch,
    ):
        monkeypatch.delenv("KEYRING_PROPERTY_PERSIST", raising=False)
        other = MemoryCredentialStore()
        package_backend(memory_vault.backend(monkeypatch), other)

        credstore.save_token(SERVICE, USER, OLD_TOKEN)
        credstore.save_token(SERVICE, USER, TOKEN)
        key_service, key_user = credstore.key_entry_name(SERVICE, USER)
        credstore.save_token(key_service, key_user, "k" * 64, what="feedback key")

        local_machine = memory_vault.CRED_PERSIST_LOCAL_MACHINE
        assert memory_vault.held() == {
            SERVICE: (USER, TOKEN, local_machine),
            key_service: (key_user, "k" * 64, local_machine),
        }
        assert credstore.read_token(SERVICE, USER) == TOKEN
        assert other.calls == []

    def test_a_chain_that_cannot_say_what_it_chains_is_unusable(
        self, monkeypatch,
    ):
        class Opaque:
            priority = 10
            name = "opaque chain"

            @property
            def backends(self):
                raise RuntimeError("cannot list them")

            def set_password(self, service, username, password):
                raise AssertionError("written through")

        _fake_keyring(monkeypatch, Opaque())

        status = credstore.status()

        assert status.state == credstore.UNUSABLE
        assert "cannot be told" in status.reason


class TestARollbackNamesWhatWasBeingStored:
    def test_a_feedback_key_put_back_unchecked_is_not_called_a_token(
        self, memory_store, monkeypatch,
    ):
        """The write fails, the entry is cleared again, and the store
        then cannot be read to check that: what its error may hold is the
        feedback key, and the reason given says so."""
        reads = []
        real_get = memory_store.get_password

        def get(service, username):
            reads.append(username)
            if len(reads) > 1:
                raise RuntimeError("the store went away")
            return real_get(service, username)

        def refuse(service, username, password):
            raise RuntimeError("disk full")

        monkeypatch.setattr(memory_store, "get_password", get)
        monkeypatch.setattr(memory_store, "set_password", refuse)
        monkeypatch.setattr(memory_store, "delete_password", lambda s, u: None)
        key_service, key_user = credstore.key_entry_name(SERVICE, USER)

        with pytest.raises(CredentialStoreError) as exc:
            credstore.save_token(
                key_service, key_user, "k" * 64, what="feedback key",
            )

        said = str(exc.value)
        assert "and checking it failed" in said
        assert "could include the feedback key" in said
        assert "token" not in said


class TestAnInterruptedWrite:
    def test_what_was_there_is_put_back_before_it_goes_on(
        self, memory_store, monkeypatch,
    ):
        """Ctrl+C after a backend that deletes before it adds has deleted."""
        memory_store.entries[(SERVICE, USER)] = OLD_TOKEN
        real_set = memory_store.set_password
        attempts = []

        def delete_then_interrupt(service, username, password):
            attempts.append(password)
            if len(attempts) == 1:
                memory_store.entries.pop((service, username), None)
                raise KeyboardInterrupt
            real_set(service, username, password)

        monkeypatch.setattr(memory_store, "set_password", delete_then_interrupt)

        with pytest.raises(KeyboardInterrupt):
            credstore.save_token(SERVICE, USER, TOKEN)

        assert memory_store.entries == {(SERVICE, USER): OLD_TOKEN}

    def test_a_new_entry_is_taken_back_out(self, memory_store, monkeypatch):
        real_get = memory_store.get_password
        reads = []

        def interrupt_the_read_back(service, username):
            reads.append(1)
            if len(reads) == 2:
                raise KeyboardInterrupt
            return real_get(service, username)

        monkeypatch.setattr(memory_store, "get_password", interrupt_the_read_back)

        with pytest.raises(KeyboardInterrupt):
            credstore.save_token(SERVICE, USER, TOKEN)

        assert memory_store.entries == {}


class TestABackendsErrorNeverCarriesTheToken:
    """A backend is third-party code, and its exceptions say what they like."""

    @pytest.mark.parametrize("operation", ["set", "get"])
    def test_the_message_is_scrubbed_and_the_chain_dropped(
        self, memory_store, operation,
    ):
        memory_store.fail_on[operation] = RuntimeError(
            f"could not store secret {TOKEN!r} for {SERVICE}"
        )

        with pytest.raises(CredentialStoreError) as caught:
            credstore.save_token(SERVICE, USER, TOKEN)

        error = caught.value
        assert TOKEN not in str(error)
        assert "RuntimeError" in str(error)
        assert error.__cause__ is None
        assert error.__context__ is None

    def test_a_read_failure_repeats_nothing_the_backend_said(self, memory_store):
        """The token in it is the one being read: nothing has registered it."""
        memory_store.entries[(SERVICE, USER)] = TOKEN
        memory_store.fail_on["get"] = RuntimeError(f"unreadable secret: {TOKEN}")

        with pytest.raises(CredentialStoreError) as caught:
            credstore.read_token(SERVICE, USER)

        assert TOKEN not in str(caught.value)
        assert "unreadable secret" not in str(caught.value)
        assert "RuntimeError" in str(caught.value)
        assert TOKEN not in known_secrets()
        assert caught.value.__context__ is None

    def test_a_read_failure_keeps_the_systems_error_number(self, memory_store):
        memory_store.fail_on["get"] = OSError(1312, "A specified logon session does not exist")

        with pytest.raises(CredentialStoreError) as caught:
            credstore.read_token(SERVICE, USER)

        assert "OSError 1312" in str(caught.value)
        assert "logon session" not in str(caught.value)
        assert caught.value.__context__ is None

    def test_a_failed_check_that_the_token_reads_back_repeats_nothing(
        self, memory_store, monkeypatch,
    ):
        reads = []
        stored_secret = "a-third-secret-" + "0123456789"

        def read(service, username):
            reads.append(1)
            if len(reads) == 2:
                raise RuntimeError(f"read back {stored_secret}")
            return memory_store.entries.get((service, username))

        monkeypatch.setattr(memory_store, "get_password", read)

        with pytest.raises(CredentialStoreError) as caught:
            credstore.save_token(SERVICE, USER, TOKEN)

        assert stored_secret not in str(caught.value)

    def test_a_delete_failure_is_scrubbed(self, memory_store):
        memory_store.entries[(SERVICE, USER)] = TOKEN
        memory_store.fail_on["delete"] = RuntimeError(f"locked: {TOKEN}")

        with pytest.raises(CredentialStoreError) as caught:
            credstore.delete_token(SERVICE, USER)

        assert TOKEN not in str(caught.value)
        assert caught.value.__context__ is None

    def test_a_backend_that_fails_to_be_chosen_is_restated_too(
        self, monkeypatch,
    ):
        _fake_keyring(monkeypatch, raises=RuntimeError("boom"))

        with pytest.raises(CredentialStoreError) as caught:
            credstore.read_token(SERVICE, USER)

        assert caught.value.__context__ is None
        assert "boom" in str(caught.value)

    def test_it_is_a_value_error_so_every_caller_already_reports_it(self):
        assert issubclass(CredentialStoreError, ValueError)


class TestABackendThatPrints:
    """Stdout is a command's answer, and the MCP server's protocol."""

    def _noisy(self, monkeypatch):
        """A backend that says all it does, on both streams, and the list
        of what it was asked. Its properties speak too."""
        entries, asked = {}, []

        def said(what):
            asked.append(what)
            print(f"{what} {TOKEN}")
            print(f"{what} {TOKEN}", file=sys.stderr)

        class Kind(type):
            @property
            def name(cls):
                said("name")
                return "Noisy"

        class Noisy(metaclass=Kind):
            priority = 5

            @property
            def persist(self):
                said("persist")
                return "local machine"

            @persist.setter
            def persist(self, value):
                said("persist to")

            def __getattribute__(self, name):
                if name.endswith("_password"):
                    said(f"look up {name}")
                return object.__getattribute__(self, name)

            @staticmethod
            def _compound_name(username, service):
                said("compound name")
                return f"{username}@{service}"

            def get_password(self, service, username):
                said("get")
                return entries.get((service, username))

            def set_password(self, service, username, password):
                said("set")
                entries[service, username] = password

            def delete_password(self, service, username):
                said("delete")
                del entries[service, username]

        module = _fake_keyring(monkeypatch, Noisy())
        chosen = module.get_keyring

        def get_keyring():
            said("choose")
            return chosen()

        module.get_keyring = get_keyring
        return asked

    def test_none_of_it_is_in_front_of_an_answer(self, monkeypatch, capsys):
        asked = self._noisy(monkeypatch)
        assert credstore.status().ready
        credstore.save_token(SERVICE, USER, OLD_TOKEN)
        credstore.save_token(SERVICE, USER, TOKEN)
        assert credstore.read_token(SERVICE, USER) == TOKEN
        credstore.delete_token(SERVICE, USER)
        assert credstore.read_token(SERVICE, USER) is None
        print("the answer")
        assert capsys.readouterr() == ("the answer\n", "")
        assert {
            "choose", "name", "persist", "get", "set", "delete",
            "look up get_password", "look up set_password", "compound name",
        } <= set(asked)

    def test_nor_what_its_failure_says_as_it_is_looked_at(
        self, monkeypatch, capsys,
    ):
        """A failed read has registered no token to strike out."""
        looked_at = []

        class Talkative(OSError):
            @property
            def errno(self):
                looked_at.append("errno")
                print(f"errno {TOKEN}", file=sys.stderr)
                return 5

            def __str__(self):
                looked_at.append("str")
                print(f"str {TOKEN}")
                return "locked"

        def fail(self, *entry):
            raise Talkative

        backend = _backend_class(5)()
        _fake_keyring(monkeypatch, backend)
        monkeypatch.setattr(type(backend), "get_password", fail)
        with pytest.raises(CredentialStoreError, match="Talkative 5"):
            credstore.read_token(SERVICE, USER)
        monkeypatch.setattr(type(backend), "get_password", lambda *_: TOKEN)
        monkeypatch.setattr(type(backend), "delete_password", fail)
        with pytest.raises(CredentialStoreError, match="Talkative: locked"):
            credstore.delete_token(SERVICE, USER)
        assert set(looked_at) == {"errno", "str"}
        assert capsys.readouterr() == ("", "")

    def test_one_that_asks_where_nobody_can_answer_fails(self, monkeypatch):
        """Rather than waiting, or reading a line of what the program was
        given: a token on the way in, or the MCP protocol."""
        backend = _backend_class(5)()
        _fake_keyring(monkeypatch, backend)
        monkeypatch.setattr(
            type(backend), "get_password",
            lambda self, *entry: input("Unlock the store? "),
        )
        given = io.StringIO("a line that was not for it\n")
        monkeypatch.setattr(sys, "stdin", given)

        with pytest.raises(CredentialStoreError, match="could not read"):
            credstore.read_token(SERVICE, USER)

        assert sys.stdin is given
        assert given.readline() == "a line that was not for it\n"

    @pytest.mark.skipif(os.name != "nt", reason="Windows' getpass")
    def test_one_that_asks_a_console_with_nobody_at_it_fails_too(self):
        """Started by another program with a pipe for its input, and with a
        console all the same, which is where getpass looks."""
        program = (
            "import getpass, sys\n"
            "from worsaga.redact import discarding_prints\n"
            "assert sys.stdin is sys.__stdin__\n"
            "with discarding_prints():\n"
            "    try:\n"
            "        getpass.getpass('Unlock? ')\n"
            "    except EOFError:\n"
            "        said = 'told there is nobody'\n"
            "print(said, '-', sys.stdin.readline().strip())\n"
        )
        done = subprocess.run(
            [sys.executable, "-W", "ignore", "-c", program], input="not for it\n",
            capture_output=True, text=True, timeout=60,
            creationflags=subprocess.CREATE_NO_WINDOW,
            env={**os.environ, "PYTHONPATH": str(Path(credstore.__file__).parents[1])},
        )
        assert done.stdout == "told there is nobody - not for it\n", done.stderr


#: Asks two ways inside a block, types the answers into its own console,
#: and writes down what it was told and what the console showed.
_ASKS_AT_A_CONSOLE = '''
import ctypes, getpass, sys
from ctypes import wintypes
from worsaga.redact import discarding_prints

kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.GetStdHandle.restype = wintypes.HANDLE


def failed(*what):
    import traceback

    with open(sys.argv[1], "w", encoding="utf-8") as said:
        traceback.print_exception(*what, file=said)


sys.excepthook = failed


class Key(ctypes.Structure):
    _fields_ = [
        ("kind", wintypes.WORD), ("down", wintypes.BOOL),
        ("count", wintypes.WORD), ("key", wintypes.WORD),
        ("scan", wintypes.WORD), ("char", wintypes.WCHAR),
        ("state", wintypes.DWORD),
    ]


def typed(text):
    keys = (Key * len(text))(*(Key(1, True, 1, 0, 0, char, 0) for char in text))
    written = wintypes.DWORD()
    kernel.WriteConsoleInputW(
        wintypes.HANDLE(kernel.GetStdHandle(-10)), keys, len(text),
        ctypes.byref(written),
    )


with discarding_prints():
    print("dropped")
    typed("yes\\r")
    first = input("Unlock with input?")
    typed("yes\\r")
    second = getpass.getpass("Unlock with getpass?")

shown, read = ctypes.create_unicode_buffer(4000), wintypes.DWORD()
kernel.ReadConsoleOutputCharacterW(
    wintypes.HANDLE(kernel.GetStdHandle(-11)), shown, 3999, wintypes.DWORD(0),
    ctypes.byref(read),
)
with open(sys.argv[1], "w", encoding="utf-8") as said:
    said.write(f"{first} {second}|{shown.value}")
'''


class TestDiscardingPrints:
    def test_the_stream_is_put_back_however_the_block_ends(self, capsys):
        before = sys.stdout
        with pytest.raises(RuntimeError), discarding_prints():
            print("dropped")
            raise RuntimeError("gone")
        assert sys.stdout is before
        with discarding_prints(), discarding_prints():
            print("dropped")
            print("dropped", file=sys.stderr)
            sys.stdout.buffer.write(b"dropped")
            sys.stdout.writelines(["dropped"])
        print("kept")
        assert capsys.readouterr() == ("kept\n", "")

    def test_blocks_that_overlap_put_back_the_one_stream(self, capsys):
        """The first to begin is not always the last to end: put back by
        each for itself, the second would restore the first's nothing."""
        before = sys.stdout
        first, second = discarding_prints(), discarding_prints()
        first.__enter__()
        second.__enter__()
        first.__exit__(None, None, None)
        assert sys.stdout is not before
        second.__exit__(None, None, None)
        assert sys.stdout is before
        print("and nothing is dropped any more")
        assert "any more" in capsys.readouterr().out

    def test_only_its_own_prints_are_dropped(self, capsys):
        """The stream is the whole process's. What another thread printed
        while one was reading a PDF was lost."""
        inside, printed = threading.Event(), threading.Event()

        def another():
            inside.wait(10)
            print("theirs")
            printed.set()

        thread = threading.Thread(target=another)
        thread.start()
        with discarding_prints():
            print("dropped")
            inside.set()
            assert printed.wait(10)
            print("dropped")
        thread.join()
        assert capsys.readouterr().out == "theirs\n"

    def test_a_stream_put_there_inside_a_block_is_shut_too(self):
        theirs = io.StringIO()
        with discarding_prints(), contextlib.redirect_stdout(theirs):
            print("whoever put it there wants this")
            with discarding_prints():
                print("dropped")
        assert theirs.getvalue() == "whoever put it there wants this\n"

    def test_the_stream_of_a_block_that_began_and_ended_elsewhere(self):
        """One that overlaps another's redirection leaves a stream that
        works, and not one that takes everything for ever."""
        real, theirs = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(real):
            block, redirected = discarding_prints(), contextlib.redirect_stdout(theirs)
            block.__enter__()
            redirected.__enter__()
            block.__exit__(None, None, None)
            redirected.__exit__(None, None, None)
            print("kept")
            with discarding_prints():
                print("dropped")
            print("kept")
        assert real.getvalue() == "kept\nkept\n"

    @pytest.mark.parametrize("how", [
        lambda stream: stream.read(5), lambda stream: stream.readline(),
        lambda stream: stream.readlines(),
        lambda stream: stream.buffer.read(5), lambda stream: stream.buffer.read1(5),
        lambda stream: stream.buffer.readinto(bytearray(4)),
        lambda stream: stream.buffer.readinto1(bytearray(4)),
        lambda stream: stream.buffer.readline(), lambda stream: stream.buffer.peek(),
        lambda stream: stream.buffer.raw.read(5),
        lambda stream: stream.buffer.raw.readall(), lambda stream: stream.detach(),
    ])
    def test_nothing_is_read_of_what_is_not_for_it(self, monkeypatch, how):
        given = io.TextIOWrapper(io.BufferedReader(io.BytesIO(b"one\ntwo\n")))
        monkeypatch.setattr(sys, "stdin", given)
        with discarding_prints(), pytest.raises(EOFError):
            how(sys.stdin)
        assert sys.stdin.read() == "one\ntwo\n"

    def test_a_stream_is_gone_through_only_by_the_others(self, monkeypatch):
        monkeypatch.setattr(sys, "stdin", io.StringIO("one\ntwo\nthree\n"))
        lines = []

        def another():
            lines.append(next(sys.stdin))
            lines.extend(sys.stdin)

        with discarding_prints():
            assert list(sys.stdin) == [] and next(sys.stdin, None) is None
            thread = threading.Thread(target=another)
            thread.start()
            thread.join()
        assert lines == ["one\n", "two\n", "three\n"]

    def test_a_library_that_looks_at_the_stream_finds_one(self):
        with discarding_prints():
            assert sys.stdout.encoding and not sys.stdout.closed
            assert sys.stdout.fileno is not None
        for name in ("write", "writelines", "flush", "isatty", "encoding", "closed"):
            assert hasattr(DISCARDED_STREAM, name)

    @pytest.mark.skipif(os.name != "nt", reason="opens a console of its own")
    def test_a_question_at_a_terminal_is_shown_there(self, tmp_path):
        """A store that has to be unlocked asks at the terminal, and there
        the question is seen: in a console of its own, whose screen the
        program reads back."""
        said = tmp_path / "said.txt"
        program = tmp_path / "ask.py"
        program.write_text(_ASKS_AT_A_CONSOLE, encoding="utf-8")
        startup = subprocess.STARTUPINFO(
            dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE,
        )
        done = subprocess.run(
            [sys.executable, str(program), str(said)], timeout=60,
            creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=startup,
            env={**os.environ, "PYTHONPATH": str(Path(credstore.__file__).parents[1])},
        )
        assert done.returncode == 0, said.read_text(encoding="utf-8")
        answered, _, screen = said.read_text(encoding="utf-8").partition("|")
        assert answered == "yes yes"
        assert "Unlock with input?" in screen
        assert "Unlock with getpass?" in screen
        assert "dropped" not in screen

    def test_a_stream_put_there_meanwhile_is_left(self, monkeypatch):
        import io

        monkeypatch.setattr(sys, "stdout", sys.stdout)
        theirs = io.StringIO()
        with discarding_prints():
            sys.stdout = theirs
        assert sys.stdout is theirs
