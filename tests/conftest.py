"""Suite-wide isolation from the developer's real Moodle account.

Worsaga resolves credentials from the environment and from a
platform-native config file, and its stores default to platform-native
data paths. Without this fixture a test run on a configured machine
reads the maintainer's real `config.json`, and any code path that
reaches `urlopen` sends their real token to their real Moodle site. That
is not hypothetical: it is exactly what an earlier revision of the
auto-sync account binding did, and the test suite is where it happened.

So every test gets, automatically:

- a fake site, token, and user id in the environment;
- `config`'s platform paths (and every module that imported
  `DEFAULT_CONFIG_PATH` by value) redirected into ``tmp_path``, and with
  them the cache's feedback key and the lock held while it is written,
  both kept beside the config file;
- cache, index, and operational-state paths redirected into ``tmp_path``;
- the auto-sync launchd agent and systemd unit directory redirected into
  ``tmp_path``, so a faked scheduler never pairs with a real agent file,
  and a stand-in for the scheduler itself: it has no Worsaga entry, and
  it fails a test that would change it;
- a `urlopen` *and* a client wire seam that raise instead of reaching the
  network;
- a fresh set of per-origin rate coordinators whose pacing sleeps do
  nothing, so wire-level tests neither wait 250 ms per request nor inherit
  a cooldown or a spent retry budget from the test before them;
- an empty output-redaction registry, so a token registered by one test
  cannot silently rewrite another test's expected output;
- an empty record of already-reported relative-override refusals, which
  are warned about once per process;
- no operating-system credential store. The ``keyring`` package may well
  be installed where the suite runs, and a test that reached it would
  read, write or delete entries in the developer's own Windows Credential
  Manager, Keychain or Secret Service. Worsaga reaches it only through
  ``credstore._find_backend``, which here reports the package as not
  installed; tests of the store install an in-memory one of their own.
  ``PYTHON_KEYRING_BACKEND`` names the package's null backend as well, so
  a child process, or anything calling the package directly, finds no
  store either.

All of it is made with a patch context of its own, so a test that calls
``monkeypatch.undo()`` to drop its own patches drops only those: the
isolation stays until the test is over.

Tests that legitimately fake transport patch the seam themselves and so
override the guard for their own scope; demo-mode tests never reach it.

Both names are blocked, and both are needed. `worsaga.client` no longer
calls `urlopen`: it opens every request through its own no-redirect opener
behind `_open_url`, so blocking `urlopen` alone would leave the client free
to reach the real network. `urlopen` stays blocked anyway, because it is
the name any *other* module (or a future one) would reach for.
"""

import subprocess
import sys
import types
import urllib.request
from pathlib import Path

import pytest

import worsaga as worsaga_package
from worsaga import autosync as autosync_module
from worsaga import cli as cli_module
from worsaga import client as client_module
from worsaga import config as config_module
from worsaga import credstore as credstore_module
from worsaga import ratelimit as ratelimit_module
from worsaga import redact as redact_module
from worsaga import secureio as secureio_module

#: Deliberately unroutable (RFC 6761 reserves ``.invalid``) and obviously
#: fake, so a value that escapes into an assertion message is recognisable.
FAKE_URL = "https://moodle.test.invalid"
FAKE_TOKEN = "fake-test-token-not-a-real-credential"
FAKE_USERID = "424242"


class MemoryCredentialStore:
    """An in-memory stand-in for the operating system's credential store.

    Shaped like a ``keyring`` backend (``get_password``, ``set_password``,
    ``delete_password``, a ``name`` and a positive ``priority``) without
    importing the package, so the tests that use it run whether or not it
    is installed. ``fail_on`` makes one operation raise what it names;
    ``calls`` records every operation, entry names included.
    """

    name = "in-memory test store"
    priority = 1

    def __init__(self):
        self.entries: dict[tuple[str, str], str] = {}
        self.fail_on: dict[str, BaseException] = {}
        self.calls: list[tuple[str, str, str]] = []

    def _record(self, operation, service, username):
        self.calls.append((operation, service, username))
        failure = self.fail_on.get(operation)
        if failure is not None:
            raise failure

    def get_password(self, service, username):
        self._record("get", service, username)
        return self.entries.get((service, username))

    def set_password(self, service, username, password):
        self._record("set", service, username)
        self.entries[(service, username)] = password

    def delete_password(self, service, username):
        self._record("delete", service, username)
        if (service, username) not in self.entries:
            raise LookupError("no such entry")
        del self.entries[(service, username)]


class MemoryWindowsVault:
    """Windows Credential Manager's rules, kept in memory, for the real backend.

    One credential per target name, target names compared without regard
    to case, and each credential written with the persistence it was
    given. :meth:`backend` returns the ``keyring`` package's own
    ``WinVaultKeyring`` reading and writing here instead of the machine's
    Credential Manager, on any platform. ``fail_write`` and
    ``fail_delete`` name targets whose write or removal is refused.
    """

    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_SESSION = 1
    CRED_PERSIST_LOCAL_MACHINE = 2
    CRED_PERSIST_ENTERPRISE = 3

    def __init__(self):
        self.credentials: dict[str, dict] = {}
        self.fail_write: set[str] = set()
        self.fail_delete: set[str] = set()

    def held(self) -> dict[str, tuple[str, str, int]]:
        """``{target: (user name, secret, persistence)}``."""
        return {
            found["TargetName"]: (
                found["UserName"], found["CredentialBlob"], found["Persist"],
            )
            for found in self.credentials.values()
        }

    def backend(self, monkeypatch):
        windows = pytest.importorskip("keyring.backends.Windows")
        vault = self

        class CredError(Exception):
            def __init__(self, winerror, funcname):
                super().__init__(winerror, funcname, "Element not found.")
                self.winerror, self.funcname = winerror, funcname

        class Api:
            CRED_TYPE_GENERIC = vault.CRED_TYPE_GENERIC
            CRED_PERSIST_SESSION = vault.CRED_PERSIST_SESSION
            CRED_PERSIST_LOCAL_MACHINE = vault.CRED_PERSIST_LOCAL_MACHINE
            CRED_PERSIST_ENTERPRISE = vault.CRED_PERSIST_ENTERPRISE

            @staticmethod
            def CredRead(Type, TargetName):  # noqa: N802, N803 - the API's names
                found = vault.credentials.get(TargetName.casefold())
                if found is None:
                    raise CredError(1168, "CredRead")
                return {
                    **found,
                    "CredentialBlob": found["CredentialBlob"].encode("utf-16"),
                }

            @staticmethod
            def CredWrite(credential, flags):  # noqa: N802 - the API's name
                if credential["TargetName"].casefold() in vault.fail_write:
                    raise CredError(5, "CredWrite")
                vault.credentials[credential["TargetName"].casefold()] = {
                    key: credential[key] for key in (
                        "TargetName", "UserName", "CredentialBlob", "Persist",
                    )
                }

            @staticmethod
            def CredDelete(Type, TargetName):  # noqa: N802, N803 - the API's names
                if TargetName.casefold() in vault.fail_delete:
                    raise CredError(5, "CredDelete")
                if vault.credentials.pop(TargetName.casefold(), None) is None:
                    raise CredError(1168, "CredDelete")

        monkeypatch.setattr(windows, "win32cred", Api, raising=False)
        monkeypatch.setattr(
            windows, "pywintypes", types.SimpleNamespace(error=CredError),
            raising=False,
        )
        # The backend's priority raises when the module could not import
        # the Windows API, as on every other platform, and patching the
        # priority itself reads it first. With the API supplied above, the
        # module is told its imports worked and answers for itself.
        monkeypatch.setattr(windows, "missing_deps", False)
        return windows.WinVaultKeyring()


@pytest.fixture
def memory_vault():
    return MemoryWindowsVault()


#: The real backend lookup, captured at import, before any fixture
#: replaces it.
REAL_FIND_BACKEND = credstore_module._find_backend

#: Every credential store Worsaga asked anything, all run long, that no
#: test put there. Checked once the whole run is over, so a test that
#: reached a real store fails the run even if it passed, and whichever
#: test came first.
REAL_STORE_CALLS: list[str] = []

#: The directory the tests are in. A class defined in a module from here
#: is one the tests made.
_TESTS_DIR = Path(__file__).resolve().parent

#: The ``keyring`` package's Windows backend, which the tests run over an
#: in-memory API of their own (:class:`MemoryWindowsVault`).
_WINDOWS_BACKEND = "keyring.backends.Windows.WinVaultKeyring"


def _made_by_the_tests(kind: type) -> bool:
    """Whether the class *kind* is defined in a module of this directory."""
    module = sys.modules.get(getattr(kind, "__module__", None) or "")
    origin = getattr(module, "__file__", None)
    if not origin:
        return False
    try:
        return Path(origin).resolve().is_relative_to(_TESTS_DIR)
    except (OSError, ValueError):
        return False


def _a_test_double(backend: object) -> bool:
    """Whether *backend* is a store the tests made, not one a machine has.

    Named, not guessed: a class the tests define (here or in a test
    module), and the ``keyring`` package's own Windows backend while the
    Windows API it calls is one the tests define. Every other backend, the
    package's null one and any other package's included, is a store the
    tests did not make.
    """
    kind = type(backend)
    if _made_by_the_tests(kind):
        return True
    if f"{kind.__module__}.{kind.__qualname__}" == _WINDOWS_BACKEND:
        api = getattr(sys.modules[kind.__module__], "win32cred", None)
        return isinstance(api, type) and _made_by_the_tests(api)
    return False


@pytest.fixture(autouse=True, scope="session")
def refuse_and_record_real_credential_stores():
    """Refuse, and note, every store Worsaga asks that no test put there.

    Every call Worsaga makes to a credential store goes through
    ``credstore._ask``, so this sees all of them, whichever test made
    them and whatever that test had patched. The isolation below is what
    keeps the real store out of reach; this is how a gap in it would be
    noticed rather than only by the store's owner. A refusal a test
    caught and went past is still noted, and the run fails when it ends.
    """
    asked = credstore_module._ask

    def guarded(backend, name, *args):
        # The one it is asked of, and the one that answers: a store of the
        # tests can be given a method of another. Looked up once, so the
        # method that is checked is the one that is called.
        def check(store):
            if not _a_test_double(store):
                kind = type(store)
                REAL_STORE_CALLS.append(f"{kind.__module__}.{kind.__qualname__}")
                raise AssertionError("a test reached a real credential store")

        check(backend)
        with redact_module.discarding_prints():
            method = getattr(backend, name)
        check(getattr(method, "__self__", backend))
        return asked(types.SimpleNamespace(**{name: method}), name, *args)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(credstore_module, "_ask", guarded)
        yield
    assert not REAL_STORE_CALLS, (
        "tests reached a real credential store: "
        + ", ".join(sorted(set(REAL_STORE_CALLS)))
    )


class ReadOnlyStore:
    """A store that reads and never writes, as package-index keyrings do.

    It refuses a write as not implemented, which is what the package's
    chainer takes as "ask the next store", and it ranks above Windows
    Credential Manager, as the real ones do.
    """

    name = "read-only index keyring"
    priority = 9

    def get_password(self, service, username):
        return None

    def set_password(self, service, username, password):
        raise NotImplementedError

    def delete_password(self, service, username):
        raise NotImplementedError


@pytest.fixture
def package_backend(monkeypatch):
    """Make the ``keyring`` package's choice *backend*, found the real way.

    ``install(backend)`` sets the package's current backend and puts the
    real ``credstore._find_backend`` back, so the backend is judged and
    used exactly as it would be on a machine. ``install(*members)`` with
    more than one makes it the package's own chainer over *members*.
    """
    pytest.importorskip("keyring")
    import keyring.backend
    import keyring.core
    from keyring.backends import chainer

    def install(*members):
        backend = members[0]
        if len(members) > 1:
            monkeypatch.setattr(
                keyring.backend, "get_all_keyring", lambda: list(members),
            )
            backend = chainer.ChainerBackend()
        monkeypatch.setattr(keyring.core, "_keyring_backend", backend)
        monkeypatch.setattr(credstore_module, "_find_backend", REAL_FIND_BACKEND)
        return backend

    return install


@pytest.fixture
def memory_store(monkeypatch):
    """Give Worsaga a usable credential store that lives in this test only."""
    store = MemoryCredentialStore()
    monkeypatch.setattr(credstore_module, "_find_backend", lambda: store)
    return store


@pytest.fixture
def unusable_store(monkeypatch):
    """The keyring package installed, with no store it can use."""
    def _unusable():
        raise credstore_module._Unavailable(
            credstore_module.UNUSABLE,
            "the keyring package is installed but found no credential "
            "store it can use here (it fell back to null Keyring, which "
            "keeps nothing)",
        )

    monkeypatch.setattr(credstore_module, "_find_backend", _unusable)


def _empty_scheduler(args):
    """Answer as a scheduler that is working and has no Worsaga entry.

    In place of :func:`worsaga.autosync._run`, so that no test asks the
    machine it runs on: what is registered there is the developer's, and
    listing every task on Windows can take longer than the program waits.
    A test about an entry fakes the one it wants. Anything but a question
    is refused, because a test must never change a real scheduler.
    """
    asked = [str(part) for part in args]
    said = {
        "schtasks /Query": '"\\SomeOtherTask","21/07/2026 15:00:00","Ready"\n',
        "launchctl list": "PID\tStatus\tLabel\n-\t0\tcom.example.other\n",
        "systemctl --user show": "LoadState=not-found\nActiveState=inactive\n",
    }
    for question, answer in said.items():
        words = question.split()
        if asked[:len(words)] == words:
            return subprocess.CompletedProcess(asked, 0, answer, "")
    raise AssertionError(f"unmocked scheduler command in test: {asked}")


@pytest.fixture(autouse=True)
def isolate_worsaga_environment(tmp_path):
    """Point every credential and store path at throwaway test state.

    Made through a patch context of its own, never through the
    ``monkeypatch`` fixture a test is handed. Several tests call
    ``monkeypatch.undo()`` part-way through to drop a patch of their own,
    and that reverts *everything* made with the shared fixture: when this
    isolation was made with it, the rest of each such test ran against
    the developer's real config directory, real stores and real
    credential store. Nothing a test undoes can reach these.
    """
    with pytest.MonkeyPatch.context() as pinned:
        yield from _isolated(tmp_path, pinned)


def _isolated(tmp_path, pinned):
    pinned.setenv("WORSAGA_URL", FAKE_URL)
    pinned.setenv("WORSAGA_TOKEN", FAKE_TOKEN)
    pinned.setenv("WORSAGA_USERID", FAKE_USERID)
    pinned.delenv("WORSAGA_CREDS_PATH", raising=False)
    pinned.delenv("WORSAGA_DEMO", raising=False)

    config_dir = tmp_path / "worsaga-config"
    config_path = config_dir / "config.json"
    pinned.setattr(config_module, "_PLATFORM_CONFIG_DIR", config_dir)
    pinned.setattr(config_module, "_PLATFORM_CONFIG_PATH", config_path)
    # DEFAULT_CONFIG_PATH is imported by value elsewhere, so patching the
    # definition alone would leave those copies pointing at the real file.
    for module in (config_module, cli_module, worsaga_package):
        if hasattr(module, "DEFAULT_CONFIG_PATH"):
            pinned.setattr(module, "DEFAULT_CONFIG_PATH", config_path)

    pinned.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cache.db"))
    pinned.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "search.db"))
    pinned.setenv("WORSAGA_STATE_DIR", str(tmp_path / "state"))
    # Downloads and study packs default here now, so without this a test
    # that exercises the default destination writes real files into the
    # developer's own downloads directory — which is exactly what happened
    # the first time the default moved off the working directory.
    pinned.setenv("WORSAGA_DOWNLOADS_DIR", str(tmp_path / "downloads"))
    pinned.delenv("WORSAGA_MIN_REQUEST_GAP_MS", raising=False)
    pinned.delenv("WORSAGA_MAX_IN_FLIGHT", raising=False)
    # The developer's own default sync selection: a test of the built-in
    # default would otherwise check whatever their syncs collect. So too
    # their choice to keep feedback text, which tests of what a sync
    # stores by default would otherwise inherit.
    pinned.delenv("WORSAGA_SYNC_CATEGORIES", raising=False)
    pinned.delenv("WORSAGA_SYNC_STORE_FEEDBACK", raising=False)

    # The scheduler's own files, and the replacement written beside the
    # launchd agent while it is swapped in. With the scheduler faked and
    # these left alone, an install or removal under test would write or
    # delete a real agent or unit in the developer's home directory, which
    # the real scheduler loads at the next login.
    pinned.setattr(
        autosync_module, "_macos_plist_path",
        lambda: tmp_path / "LaunchAgents" / f"{autosync_module.MACOS_LABEL}.plist",
    )
    pinned.setattr(
        autosync_module, "_linux_unit_dir", lambda: tmp_path / "systemd-user",
    )
    # The record of an installed scheduled sync lives in the platform data
    # directory, which no environment variable moves. Unpatched, a test
    # that reads the status would read the developer's real record, and
    # one that installs through the faked scheduler would write it.
    pinned.setattr(
        autosync_module, "autosync_record_path",
        lambda: tmp_path / "autosync-data" / "autosync.json",
    )
    pinned.setattr(autosync_module, "_run", _empty_scheduler)

    # Coordinators live in a module-level registry, so without this a
    # cooldown or a spent retry budget from one test would be inherited by
    # the next. The no-op sleep keeps the real 250 ms pacing out of the
    # suite; tests that assert on pacing build their own coordinator with
    # their own clock.
    ratelimit_module.for_testing_reset(sleep_fn=lambda _seconds: None)

    # The redaction registry is module-level for the same reason the
    # coordinators are: it has to be reachable from every output
    # boundary. Cleared around each test so one test's token never
    # rewrites another's assertions.
    redact_module.forget_secrets()

    # A refused relative override is reported once per process, so without
    # this the second test to try the same bad value would see no warning
    # and fail for a reason that has nothing to do with what it tests.
    config_module._forget_override_warnings()

    def _no_credential_store():
        raise credstore_module._Unavailable(
            credstore_module.NOT_INSTALLED,
            "the keyring package is not installed, so there is no "
            "credential store to use",
        )

    pinned.setattr(credstore_module, "_find_backend", _no_credential_store)
    pinned.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")
    # A permission problem is reported once per process; one test's must
    # not silence the next test's.
    secureio_module._reported_access_problems.clear()

    def _blocked(*args, **kwargs):
        raise AssertionError("unmocked network call in test")

    pinned.setattr(urllib.request, "urlopen", _blocked)
    pinned.setattr(client_module, "_open_url", _blocked)
    yield
    ratelimit_module.for_testing_reset()
    redact_module.forget_secrets()
    config_module._forget_override_warnings()
