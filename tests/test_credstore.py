"""Tests for the credential-store adapter, :mod:`worsaga.credstore`.

No test here reaches the store of the machine it runs on. The adapter's
one seam, ``_find_backend``, is replaced by ``conftest.py`` for every test;
the tests that exercise the real ``_find_backend`` give it a stand-in
``keyring`` module through ``sys.modules``, and the few that use the real
package set its backend to one of its own do-nothing ones for the length
of the test.
"""

import sys
import types

import pytest

from worsaga import credstore
from worsaga.credstore import CredentialStoreError
from worsaga.redact import known_secrets, redact_text

SITE = "https://moodle.test.invalid"
TOKEN = "store-token-" + "0123456789"
SERVICE = f"worsaga:{SITE}"
USER = "user id 42"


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


def _backend_class(priority, *, name="Stand-in", persist=False):
    attributes = {
        "priority": priority,
        "name": name,
        "get_password": lambda self, s, u: None,
        "set_password": lambda self, s, u, p: None,
        "delete_password": lambda self, s, u: None,
    }
    if persist:
        attributes["persist"] = "enterprise"
    return type("StandInKeyring", (), attributes)


class TestEntryNames:
    def test_one_entry_per_site_and_account(self):
        assert credstore.entry_name(SITE, 42) == (SERVICE, USER)

    def test_two_sites_never_share_an_entry(self):
        assert credstore.entry_name(SITE, 42) != credstore.entry_name(
            "https://other.test.invalid", 42,
        )

    def test_two_accounts_on_one_site_never_share_an_entry(self):
        assert credstore.entry_name(SITE, 42) != credstore.entry_name(SITE, 43)

    def test_an_unknown_user_id_is_zero(self):
        assert credstore.entry_name(SITE, None)[1] == "user id 0"


class TestWhetherAStoreIsUsable:
    def test_the_package_not_installed(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "keyring", None)
        monkeypatch.setattr(credstore, "_find_backend", _REAL_FIND_BACKEND)

        status = credstore.status()

        assert status.state == credstore.NOT_INSTALLED
        assert not status.ready
        assert "not installed" in status.reason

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

        credstore.status()

        assert backend.persist == "local machine"

    def test_a_persistence_the_user_chose_is_left_alone(self, monkeypatch):
        monkeypatch.setenv("KEYRING_PROPERTY_PERSIST", "session")
        backend = _backend_class(5, persist=True)()
        _fake_keyring(monkeypatch, backend)

        credstore.status()

        assert backend.persist == "enterprise"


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
            credstore.read_token(SITE, 42)


class TestReadingSavingDeleting:
    def test_a_token_saved_is_read_back(self, memory_store):
        credstore.save_token(SITE, 42, TOKEN)

        assert memory_store.entries == {(SERVICE, USER): TOKEN}
        assert credstore.read_token(SITE, 42) == TOKEN

    def test_saving_checks_the_token_reads_back(self, memory_store):
        credstore.save_token(SITE, 42, TOKEN)

        assert [call[0] for call in memory_store.calls] == ["set", "get"]

    def test_a_store_that_gives_back_something_else_keeps_nothing(
        self, memory_store, monkeypatch,
    ):
        def mangle(service, username, password):
            memory_store.entries[(service, username)] = password[:-3]

        monkeypatch.setattr(memory_store, "set_password", mangle)

        with pytest.raises(CredentialStoreError, match="did not give back"):
            credstore.save_token(SITE, 42, TOKEN)
        assert memory_store.entries == {}

    def test_nothing_there_reads_as_none(self, memory_store):
        assert credstore.read_token(SITE, 42) is None

    def test_a_token_read_is_registered_for_redaction(self, memory_store):
        memory_store.entries[(SERVICE, USER)] = TOKEN

        credstore.read_token(SITE, 42)

        assert TOKEN in known_secrets()
        assert TOKEN not in redact_text(f"the token is {TOKEN}")

    def test_a_token_saved_is_registered_before_the_store_sees_it(
        self, memory_store, monkeypatch,
    ):
        seen = []

        def spy(service, username, password):
            seen.append(password in known_secrets())

        monkeypatch.setattr(memory_store, "set_password", spy)
        monkeypatch.setattr(memory_store, "get_password", lambda s, u: TOKEN)

        credstore.save_token(SITE, 42, TOKEN)

        assert seen == [True]

    def test_deleting_removes_the_entry_and_says_so(self, memory_store):
        memory_store.entries[(SERVICE, USER)] = TOKEN
        memory_store.entries[("worsaga:https://other.test.invalid", USER)] = "x" * 12

        assert credstore.delete_token(SITE, 42) is True
        assert (SERVICE, USER) not in memory_store.entries
        assert len(memory_store.entries) == 1

    def test_deleting_nothing_is_false_not_an_error(self, memory_store):
        assert credstore.delete_token(SITE, 42) is False
        assert "delete" not in [call[0] for call in memory_store.calls]

    def test_an_entry_still_there_after_deleting_is_an_error(
        self, memory_store, monkeypatch,
    ):
        memory_store.entries[(SERVICE, USER)] = TOKEN
        monkeypatch.setattr(memory_store, "delete_password", lambda s, u: None)

        with pytest.raises(CredentialStoreError, match="still in"):
            credstore.delete_token(SITE, 42)

    def test_no_store_is_an_error_saying_why(self):
        with pytest.raises(CredentialStoreError, match="not installed"):
            credstore.save_token(SITE, 42, TOKEN)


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
            credstore.save_token(SITE, 42, TOKEN)

        error = caught.value
        assert TOKEN not in str(error)
        assert "RuntimeError" in str(error)
        assert error.__cause__ is None
        assert error.__context__ is None

    def test_a_read_failure_is_restated_without_a_chain(self, memory_store):
        memory_store.fail_on["get"] = OSError(1312, "A specified logon session does not exist")

        with pytest.raises(CredentialStoreError) as caught:
            credstore.read_token(SITE, 42)

        assert "logon session" in str(caught.value)
        assert caught.value.__context__ is None

    def test_a_delete_failure_is_scrubbed(self, memory_store):
        memory_store.entries[(SERVICE, USER)] = TOKEN
        memory_store.fail_on["delete"] = RuntimeError(f"locked: {TOKEN}")

        with pytest.raises(CredentialStoreError) as caught:
            credstore.delete_token(SITE, 42)

        assert TOKEN not in str(caught.value)
        assert caught.value.__context__ is None

    def test_a_backend_that_fails_to_be_chosen_is_restated_too(
        self, monkeypatch,
    ):
        _fake_keyring(monkeypatch, raises=RuntimeError("boom"))

        with pytest.raises(CredentialStoreError) as caught:
            credstore.read_token(SITE, 42)

        assert caught.value.__context__ is None
        assert "boom" in str(caught.value)

    def test_it_is_a_value_error_so_every_caller_already_reports_it(self):
        assert issubclass(CredentialStoreError, ValueError)
