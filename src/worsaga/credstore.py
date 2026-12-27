"""The operating system's credential store, reached through ``keyring``.

Worsaga can keep the Moodle token in the store the operating system
provides for secrets — Windows Credential Manager, the macOS Keychain, or
a Secret Service keyring (GNOME Keyring, KWallet) on Linux — rather than
in its JSON config file. It does so through the third-party ``keyring``
package, which is an **optional** dependency: the ``secure`` extra
installs it (``pip install "worsaga[secure]"``), it is imported only when
it is needed, and nothing else in Worsaga requires it. Without it the
config file is where the token lives, as it always has been.

Everything that touches the package goes through this module, so there
is one place that decides four things.

**Whether there is a store to use.** Only a missing ``keyring`` package
means "not installed"; one that is there and fails to load (a dependency
of its own missing, say) is *unusable*, which is a different answer to
the user, because installing the extra asked for the token to be kept
out of plain text. The package can also load and still have nowhere
safe to put a secret: when it finds no real store it falls back to
backends that refuse every operation or keep nothing, and third-party
backends exist that keep secrets in a plain-text file. So one backend
is chosen — the first of a chain, when the package chains several —
and every read, write, check and removal goes to it directly, never
through the chain, which would pass a write that backend refuses on
to the next. It must be one the package itself recommends (its
``keyring.core.recommended`` test: a priority of at least 1), and none
in the chain may be a known plain-text one. On Windows that backend is
told to keep the entry on this machine rather than roam it with the
profile, and the setting is read back; an explicit
``KEYRING_PROPERTY_PERSIST`` is the user's choice and is reported, not
overridden.

**Which entry holds which token.** One entry per Moodle site and
account: the service name is ``worsaga:`` followed by sixteen hex
characters of the SHA-256 of the site's canonical address, and the user
name is ``user id`` and the Moodle user id. A digest rather than the
address, for two reasons: Windows Credential Manager compares names
without regard to case while a Moodle path may not, and an address can
carry anything, a pasted token included, into a name that is printed
without the token having been read. The config file records the exact
entry ``setup`` wrote, and only names of this shape are ever read,
written or removed.

**What is never lost.** Before an entry is replaced, what it holds is
read and registered; when the write or the check that it reads back
fails, or is interrupted, that is put back (some backends delete before
they add) and the restore is checked; a restore that fails while an
interruption goes on up is said on stderr. In Windows Credential
Manager the persistence an entry has is read from the entry rather than
assumed, one that cannot be read is never taken for the one wanted, a
rewrite is checked for it, and what is put back keeps the persistence
it had. Windows Credential Manager's backend copies an entry it is
about to replace to a second name; that copy is removed whichever way
the write ends, an interruption included, and said when it cannot be.

**What an error may say.** A token is registered with the output
redactor before it is handed to a backend, and the moment a backend
hands one back. A backend's exception is restated as
:class:`CredentialStoreError` after its handler has finished, so neither
the message nor the exception chain carries the original. A failure to
*read* names only the exception's type: the text of one could hold the
very token being read, before it could be registered. Other failures
quote the text, scrubbed of every registered secret. For the same
reason every log record made while a backend is asked anything is
withheld whole: a backend may log what it is about to hand back.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any

from worsaga.redact import (
    discarding_prints,
    redact_server_text,
    remember_secret,
    withholding_records,
)

#: Start of every service name Worsaga stores a token under.
SERVICE_PREFIX = "worsaga:"

#: What :func:`status` reports.
READY = "ready"
NOT_INSTALLED = "not_installed"
UNUSABLE = "unusable"

#: How long an entry lasts in Windows Credential Manager, as
#: :attr:`StoreStatus.persistence` says it.
SESSION = "session"
LOCAL_MACHINE = "local machine"
ENTERPRISE = "enterprise"

#: How the optional dependency is installed, for messages that say so.
INSTALL_HINT = (
    'install Worsaga\'s "secure" extra, for example '
    'pipx install --force "worsaga[mcp,secure]" or '
    'pip install "worsaga[secure]"'
)

#: Longest piece of a backend's own error message that is quoted back.
_MAX_QUOTED = 300

#: The package's own bar for a backend it would recommend
#: (``keyring.core.recommended``).
_RECOMMENDED_PRIORITY = 1

#: Backends known to keep what they are given in a file, in plain text.
_PLAIN_TEXT_BACKENDS = frozenset({
    "keyrings.alt.file.PlaintextKeyring",
    "keyrings.alt.pyfs.PlaintextKeyring",
})

#: Windows Credential Manager's persistence values, as the package's
#: Windows backend reads them back.
_PERSISTENCE_NAMES = {1: SESSION, 2: LOCAL_MACHINE, 3: ENTERPRISE}

_SERVICE_RE = re.compile(re.escape(SERVICE_PREFIX) + r"[0-9a-f]{16}")
_USERNAME_RE = re.compile(r"user id (?:0|[1-9][0-9]*)")


class CredentialStoreError(ValueError):
    """The credential store could not do what was asked.

    A :class:`ValueError`, because that is what
    :meth:`worsaga.config.MoodleConfig.load` raises for credentials it
    cannot resolve, and every caller of it — the CLI, the MCP server, a
    scheduled sync — already reports one of those cleanly. The message
    never carries the token, and the exception never carries a chain.
    """


@dataclass(frozen=True)
class StoreStatus:
    """Whether a credential store can be used here, and if not, why.

    *persistence* is how long Windows Credential Manager keeps an entry
    (:data:`SESSION`, :data:`LOCAL_MACHINE` or :data:`ENTERPRISE`), and
    empty for a store that has no such setting.
    """

    state: str
    backend: str = ""
    reason: str = ""
    persistence: str = ""

    @property
    def ready(self) -> bool:
        return self.state == READY

    def describe(self) -> str:
        """One line naming the store, or saying why there is none."""
        if self.ready:
            return f"the operating system's credential store ({self.backend})"
        return self.reason

    def persistence_note(self) -> str:
        """A sentence on an entry that does not simply stay on this machine."""
        if self.persistence == SESSION:
            return (
                f"{self.backend} is set to keep it only until you sign out of "
                "Windows (KEYRING_PROPERTY_PERSIST=session)."
            )
        if self.persistence == ENTERPRISE:
            return (
                f"{self.backend} is set to copy it to every machine your "
                "Windows profile roams to (KEYRING_PROPERTY_PERSIST=enterprise)."
            )
        return ""

    def as_dict(self) -> dict[str, str]:
        return {
            "state": self.state, "backend": self.backend,
            "reason": self.reason, "persistence": self.persistence,
        }


@dataclass(frozen=True)
class SavedToken:
    """What :func:`save_token` did, so that :func:`undo_save` can undo it.

    *previous* is what the entry held before, or None; *changed* is
    False when it already held the token and nothing was written.
    *notes* are lines worth telling the user. *previous_persistence* is
    how long Windows Credential Manager was keeping what the entry held
    (its own number for it; None for another store, or an empty entry),
    and *store* the backend that was written, which undoing uses again.
    """

    service: str
    username: str
    backend: str
    previous: str | None = field(default=None, repr=False)
    changed: bool = True
    notes: tuple[str, ...] = ()
    previous_persistence: int | None = None
    store: Any = field(default=None, repr=False, compare=False)


class _Unavailable(Exception):
    """Internal: no usable backend; carries what :func:`status` reports."""

    def __init__(self, state: str, reason: str):
        super().__init__(reason)
        self.state = state
        self.reason = reason


def entry_name(site: str, userid: int) -> tuple[str, str]:
    """Return the ``(service, user name)`` the token for *site* is kept under.

    *site* must already be the canonical address
    (:func:`worsaga.config.canonical_moodle_url`); this module does not
    import the config module, which imports it. *userid* is the Moodle
    user id as a whole number (``"42"`` and ``42`` are one account).
    """
    digest = hashlib.sha256(site.encode("utf-8")).hexdigest()[:16]
    return f"{SERVICE_PREFIX}{digest}", f"user id {int(userid or 0)}"


def key_entry_name(service: str, username: str) -> tuple[str, str]:
    """Return the entry the feedback key is kept under, beside a token's.

    The key that makes the cache's feedback digests unverifiable
    (:func:`worsaga.config.load_feedback_key`) is kept wherever the
    token is, and in the store that is an entry of its own: the same
    shape as the token's, so everything that guards a name Worsaga
    writes guards this one too, and named *after* the token's entry, so
    it is found from exactly what the config file records. Nothing needs
    recording twice, and a hand edit of the site or user id in the file
    loses the key no more than it loses the token.
    """
    digest = hashlib.sha256(
        f"feedback key\n{service}".encode("utf-8"),
    ).hexdigest()[:16]
    return f"{SERVICE_PREFIX}{digest}", username


def is_entry_name(service: object, username: object) -> bool:
    """Whether ``(service, username)`` is the shape of a name Worsaga writes."""
    return (
        isinstance(service, str) and isinstance(username, str)
        and _SERVICE_RE.fullmatch(service) is not None
        and _USERNAME_RE.fullmatch(username) is not None
    )


def same_entry(left: tuple[str, str], right: tuple[str, str]) -> bool:
    """Whether two entry names are one entry to a store that ignores case.

    Windows Credential Manager does, so this is the comparison made
    before anything is removed as "another" entry.
    """
    return (
        left[0].casefold() == right[0].casefold()
        and left[1].casefold() == right[1].casefold()
    )


@discarding_prints()
def _describe(exc: BaseException) -> str:
    """Name a backend's exception, with its message scrubbed and bounded."""
    name = type(exc).__name__
    text = redact_server_text(str(exc), withheld="(its message is not shown)")
    if not text:
        return name
    if len(text) > _MAX_QUOTED:
        text = text[:_MAX_QUOTED] + "..."
    return f"{name}: {text}"


@discarding_prints()
def _kind(exc: BaseException) -> str:
    """Name a backend's exception without a word of its message.

    For a failed read: the message of one may hold the token being read,
    which nothing has had a chance to register yet. The error number an
    operating-system error carries is kept, because it says what went
    wrong and cannot say anything else.
    """
    name = type(exc).__name__
    for attribute in ("winerror", "errno"):
        code = getattr(exc, attribute, None)
        if isinstance(code, int) and not isinstance(code, bool):
            return f"{name} {code}"
    return name


@discarding_prints()
def _backend_name(backend: Any) -> str:
    """A display name for *backend*, e.g. ``Windows WinVaultKeyring``."""
    try:
        name = getattr(type(backend), "name", "")
    except Exception:  # noqa: BLE001 - a display name is never worth failing
        name = ""
    return str(name or type(backend).__name__)


_NOT_A_CHAIN = object()


def _chained(backend: Any) -> list[Any] | None:
    """The backends a chaining backend passes requests to, in order.

    None for a backend that does not chain; an empty list for one that
    does and whose backends cannot be listed.
    """
    try:
        members = getattr(backend, "backends", _NOT_A_CHAIN)
    except Exception:  # noqa: BLE001 - a chain that will not say what it chains
        return []
    if members is _NOT_A_CHAIN:
        return None
    return list(members) if isinstance(members, (list, tuple)) else []


def _plain_text(backend: Any) -> bool:
    """Whether *backend* is one known to keep secrets in plain text."""
    kind = type(backend)
    return (
        f"{kind.__module__}.{kind.__qualname__}" in _PLAIN_TEXT_BACKENDS
        or "plaintext" in kind.__name__.lower()
    )


@discarding_prints()
def _persistence(writer: Any) -> str:
    """How long *writer* keeps an entry, or "" for a store with no such setting."""
    if not hasattr(type(writer), "persist"):
        return ""
    try:
        value = writer.persist
    except Exception:  # noqa: BLE001 - unreadable is not one we know
        return "unknown"
    if isinstance(value, int) and not isinstance(value, bool):
        return _PERSISTENCE_NAMES.get(value, str(value))
    return str(value).replace("_", " ").strip().lower()


def _keep_on_this_machine(writer: Any) -> None:
    """Make Windows Credential Manager keep the entry here, and check it did.

    The package's Windows backend stores credentials with enterprise
    persistence by default, which a roaming profile copies to every
    machine the user signs in to. Worsaga keeps its config file in
    ``AppData\\Local`` precisely so the token does not travel that way,
    and the token in the store should not either. Set on the backend
    that writes — inside a chain, the chain's own setting reaches
    nothing — and read back, because a store that would roam the token
    without having been told to is not one to put it in. A choice made
    through the package's own ``KEYRING_PROPERTY_PERSIST`` setting is
    left alone, and reported wherever the store is named.
    """
    if not hasattr(type(writer), "persist"):
        return
    if os.environ.get("KEYRING_PROPERTY_PERSIST"):
        return
    try:
        writer.persist = LOCAL_MACHINE
    except Exception:  # noqa: BLE001 - checked below
        pass
    if _persistence(writer) != LOCAL_MACHINE:
        raise _Unavailable(
            UNUSABLE,
            f"{_backend_name(writer)} could not be set to keep the entry on "
            "this machine only, and would copy it to every machine your "
            "Windows profile roams to. Set KEYRING_PROPERTY_PERSIST="
            "enterprise to allow that",
        )


def _priority(backend: Any) -> float:
    priority = type(backend).priority
    if isinstance(priority, bool) or not isinstance(priority, (int, float)):
        raise TypeError("priority is not a number")
    return priority


@discarding_prints()
def _find_backend() -> Any:
    """Return the backend to use, or raise :class:`_Unavailable`.

    The one backend every read, write, check and removal goes to. When
    the package chains several stores, that is the first of the chain,
    used directly and never through the chain: the chain hands a write
    the first store refuses as not implemented (a store that only reads,
    as some package indexes' are) on to the next one, which nothing here
    has checked, so the store that was judged fit would not be the one
    that kept the token. A store that only reads therefore makes saving
    fail and say so, and a chain whose stores cannot be listed is one
    whose writer cannot be told, and is not used.

    The single seam the test suite replaces, so no test can reach the
    store of the machine it runs on.
    """
    failure = None
    try:
        import keyring
    except ModuleNotFoundError as exc:
        if exc.name == "keyring":
            raise _Unavailable(
                NOT_INSTALLED,
                "the keyring package is not installed, so there is no "
                "credential store to use",
            ) from None
        failure = (
            f"a package it needs ({exc.name or 'unnamed'}) is missing"
        )
    except Exception as exc:  # noqa: BLE001 - a broken install, its own way
        failure = _describe(exc)
    if failure is not None:
        raise _Unavailable(
            UNUSABLE,
            f"the keyring package is installed but could not be loaded: "
            f"{failure}",
        )
    try:
        backend = keyring.get_keyring()
        chained = _chained(backend)
        members = chained or [backend]
        priorities = [_priority(backend), *(_priority(m) for m in members)]
    except Exception as exc:  # noqa: BLE001 - any backend can fail its own way
        failure = _describe(exc)
    if failure is not None:
        raise _Unavailable(
            UNUSABLE,
            f"the keyring package is installed but could not choose a "
            f"credential store ({failure})",
        )
    writer = members[0]
    if priorities[0] <= 0 or priorities[1] <= 0:
        raise _Unavailable(
            UNUSABLE,
            "the keyring package is installed but found no credential "
            f"store it can use here (it fell back to "
            f"{_backend_name(writer)}, which keeps nothing)",
        )
    if chained == []:
        raise _Unavailable(
            UNUSABLE,
            f"the keyring package would use {_backend_name(backend)}, which "
            "passes the token on to other credential stores without saying "
            "which, so which one would keep it cannot be told",
        )
    plain = [m for m in (backend, *members) if _plain_text(m)]
    if plain:
        raise _Unavailable(
            UNUSABLE,
            f"the keyring package would use {_backend_name(plain[0])}, "
            "which keeps secrets in a file in plain text",
        )
    if priorities[1] < _RECOMMENDED_PRIORITY:
        raise _Unavailable(
            UNUSABLE,
            f"the keyring package would use {_backend_name(writer)}, which "
            "it does not itself recommend (its priority is below 1)",
        )
    _keep_on_this_machine(writer)
    return writer


def status() -> StoreStatus:
    """Say whether a credential store can be used here. Reads no entry."""
    try:
        backend = _find_backend()
    except _Unavailable as missing:
        return StoreStatus(missing.state, reason=missing.reason)
    return StoreStatus(
        READY, backend=_backend_name(backend), persistence=_persistence(backend),
    )


def _require_backend() -> Any:
    """Return the backend, or raise :class:`CredentialStoreError` saying why."""
    reason = None
    try:
        return _find_backend()
    except _Unavailable as missing:
        reason = missing.reason
    raise CredentialStoreError(reason)


def _check_entry(service: str, username: str) -> None:
    """Refuse a name Worsaga does not write: it is not Worsaga's to touch.

    A config file is edited by hand at times, and the entry it names is
    then read, replaced or removed: only a name of Worsaga's own shape
    can ever be one of those.
    """
    if not is_entry_name(service, username):
        raise CredentialStoreError(
            "the config file names a credential-store entry that is not one "
            "Worsaga writes, so it was not touched"
        )


def _ask(backend: Any, name: str, *args: Any) -> Any:
    """Call *name* of the backend, withholding what it says meanwhile.

    A backend may log what it was given or is about to hand back, or log
    it and then raise, and a token it is reading is one nothing has
    registered until the call is over. So every record made while it
    runs is withheld whole (:func:`worsaga.redact.withholding_records`),
    whichever logger made it and wherever it was going, and what it
    prints, on stderr too, is dropped (:func:`worsaga.redact.
    discarding_prints`). One that asks for something where there is no
    terminal to ask at is told there is nothing to read, and fails.
    """
    with withholding_records(), discarding_prints():
        return getattr(backend, name)(*args)


def _read(
    backend: Any, service: str, username: str, *, what: str = "token",
) -> str | None:
    """Read one entry; register what it holds; restate a failure blind."""
    failure = None
    value = None
    try:
        value = _ask(backend, "get_password", service, username)
    except Exception as exc:  # noqa: BLE001 - restated below, without a chain
        failure = _kind(exc)
    if failure is not None:
        raise CredentialStoreError(
            f"{_backend_name(backend)} could not read the entry "
            f"({failure}; what it said is not repeated, since it could "
            f"include the {what})"
        )
    if value is None:
        return None
    if not isinstance(value, str):
        raise CredentialStoreError(
            f"{_backend_name(backend)} returned something other "
            "than text for the entry"
        )
    remember_secret(value)
    return value


def read_token(
    service: str, username: str, *, what: str = "token",
) -> str | None:
    """Return the token kept under this entry, or None if there is none.

    The value is registered with the redactor before it is returned.
    *what* names the secret in a message, for an entry that holds
    something other than the token (the feedback key).
    """
    _check_entry(service, username)
    return _read(_require_backend(), service, username, what=what)


def _number(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@discarding_prints()
def _persist_setting(backend: Any) -> int | None:
    """The persistence *backend* writes with, in Windows' own numbers.

    None for a store with no such setting, or one that cannot be read.
    """
    if not hasattr(type(backend), "persist"):
        return None
    try:
        return _number(backend.persist)
    except Exception:  # noqa: BLE001 - unknown, then
        return None


#: What :func:`_entry_persistence` says of an entry in a store that keeps
#: entries for a set length of time, when how long this one is kept could
#: not be read. Never one of Windows' own numbers.
_UNREAD = -1


@discarding_prints()
def _entry_persistence(
    backend: Any, service: str, username: str, *, held: bool = False,
) -> int | None:
    """The persistence the entry itself has now, in Windows' own numbers.

    Read from the credential, found the way the package's Windows backend
    finds it to read the password: an entry written earlier (by hand, by
    another program, under another setting) keeps what it was written
    with, whatever the backend is set to now. None for a store with no
    such setting, and for no entry. :data:`_UNREAD` when the store has
    the setting and this entry's could not be read: that is not the same
    as a store without one, and is never taken for the persistence wanted.

    *held* says the entry was just read holding something. Not finding it
    then is not "no entry" but an entry gone while it was looked at, and
    is :data:`_UNREAD` too: taken for a store with no such setting, it
    passed as kept for as long as wanted, and a move took the file's copy
    away from a store that held nothing.
    """
    if _persist_setting(backend) is None:
        return None
    if not callable(getattr(type(backend), "_resolve_credential", None)):
        return _UNREAD
    try:
        found = _ask(backend, "_resolve_credential", service, username)
    except Exception:  # noqa: BLE001 - unknown, and said to be
        return _UNREAD
    if found is None:
        return _UNREAD if held else None
    persistence = _number(found.get("Persist")) if isinstance(found, dict) else None
    return _UNREAD if persistence is None else persistence


def _persistence_kept(
    backend: Any, service: str, username: str, wanted: int | None,
) -> bool:
    """Whether the entry, just read holding a token, has the persistence *wanted*."""
    if wanted is None:
        return True
    return _entry_persistence(backend, service, username, held=True) in (None, wanted)


@discarding_prints()
def _write(
    backend: Any, service: str, username: str, value: str,
    *, persistence: int | None = None,
) -> None:
    """Write one entry; with *persistence*, for this write only."""
    if persistence is None or _persist_setting(backend) is None:
        _ask(backend, "set_password", service, username, value)
        return
    setting = backend.persist
    backend.persist = persistence
    try:
        _ask(backend, "set_password", service, username, value)
    finally:
        backend.persist = setting


def _drop_displaced(
    backend: Any, service: str, username: str, value: str | None, *, whose: str,
) -> str | None:
    """Remove the copy of *value* a replacement left aside; None once gone.

    Windows Credential Manager holds one credential per service name, so
    the package's Windows backend moves an existing one aside, to
    ``<user name>@<service>``, before writing another under the name —
    the same user name included. Only a copy holding exactly *value* is
    removed. Otherwise a sentence saying where it still is, *whose*
    naming it.
    """
    if value is None:
        return None
    with discarding_prints():
        if not callable(getattr(type(backend), "_compound_name", None)):
            return None
    target = _ask(backend, "_compound_name", username, service)
    try:
        held = _ask(backend, "get_password", target, username)
        if held is None:
            return None
        remember_secret(held)
        if held != value:
            return None
        _ask(backend, "delete_password", target, username)
        if _ask(backend, "get_password", target, username) is None:
            return None
    except Exception:  # noqa: BLE001 - said below, without the backend's words
        pass
    return (
        f"{whose} is still in {_backend_name(backend)} as '{target}' for "
        f"'{username}', where nothing reads it. Remove it with your "
        "system's credential manager."
    )


def _and(sentence: str | None) -> str | None:
    """*sentence* as the tail of an error message, or None for none."""
    return None if sentence is None else f"and {sentence[:1].lower()}{sentence[1:]}"


def _warn(text: str) -> None:
    """Say *text* on stderr if there is one, as well as it can be said.

    Said while an interruption is on its way up. With no stderr,
    ``print()`` writes to stdout, which for the MCP server is the
    protocol; and a stream that refuses the write must not put its own
    error in the interruption's place.
    """
    if sys.stderr is None:
        return
    try:
        print(text, file=sys.stderr)
    except Exception:  # noqa: BLE001 - best effort, the interruption goes on
        pass


def _put_back(
    backend: Any, service: str, username: str, previous: str | None,
    *, written: str, persistence: int | None, label: str = "token",
) -> str | None:
    """Return the entry to *previous* (None: no entry). None if done, else why not.

    Called after a write that did not take, or did and must be undone.
    An entry that held nothing before is removed; one that held a token
    is given it back, with the persistence it had then (*persistence*,
    None where there is no such thing) rather than the one the store is
    set to now. Each is checked by reading the entry again. A copy the
    store moved aside on the way, of what the entry held when it was
    written over, is removed as well, on every path, and said when it
    cannot be: an early write that failed may already have moved the
    earlier token aside, and putting it back moves aside what was
    written.
    """
    try:
        current = _read(backend, service, username, what=label)
    except CredentialStoreError:
        current = written
    if current == previous and (
        previous is None
        or _persistence_kept(backend, service, username, persistence)
    ):
        return _and(_drop_displaced(
            backend, service, username, previous,
            whose=f"A copy of the earlier {label}",
        ))
    try:
        if previous is None:
            _ask(backend, "delete_password", service, username)
        else:
            _write(backend, service, username, previous, persistence=persistence)
        after = _read(backend, service, username, what=label)
    except CredentialStoreError as exc:
        return f"and checking it failed: {exc}"
    except Exception as exc:  # noqa: BLE001 - restated, without a chain
        failure = _describe(exc)
        # Read, not assumed: a store that deletes an entry before it adds
        # its replacement (the macOS Keychain's backend does) may now hold
        # nothing at all.
        try:
            after = _read(backend, service, username, what=label)
        except CredentialStoreError:
            after = written
    else:
        failure = None
    if after == previous:
        if previous is None:
            return None
        if not _persistence_kept(backend, service, username, persistence):
            return (
                f"and the {label} the entry held before was put back, but "
                "not with the persistence it had"
            )
        return _and(_drop_displaced(
            backend, service, username, written,
            whose=f"The {label} that was being stored",
        ))
    if previous is None:
        return (
            "and the entry it made could not be removed again"
            + (f" ({failure})" if failure else "")
            + f": remove '{service}' for '{username}' with your system's "
            "credential manager"
        )
    return (
        f"and the {label} the entry held before could not be put back"
        + (f" ({failure})" if failure else "")
        + (
            f": no {label} is left in {_backend_name(backend)} for this "
            "entry at all" if after is None else ""
        )
    )


def _store_and_check(
    backend: Any, service: str, username: str, token: str,
    *, label: str, wanted: int | None,
) -> str | None:
    """Write *token* and read it back: None when the entry holds it, else why not."""
    name = _backend_name(backend)
    try:
        _ask(backend, "set_password", service, username, token)
    except NotImplementedError:
        # How a store that only reads refuses; a chain would pass the
        # write on to the next store, which nothing here has checked.
        return (
            f"could not store the {label} in {name}: it only reads entries "
            "and keeps no new ones. It is the credential store the keyring "
            "package puts first here, and the only one Worsaga has checked, "
            f"so the {label} was not handed on to another. To use another "
            "store, name it in PYTHON_KEYRING_BACKEND for every Worsaga run"
        )
    except Exception as exc:  # noqa: BLE001 - restated, without a chain
        return f"could not store the {label} in {name}: {_describe(exc)}"
    try:
        readback = _read(backend, service, username, what=label)
    except CredentialStoreError as exc:
        return f"could not store the {label} in {name}: {exc}"
    if readback != token:
        return (
            f"{name} did not give back the {label} it was given, so it was "
            "not kept there"
        )
    if wanted is None:
        return None
    kept = _entry_persistence(backend, service, username, held=True)
    if kept == _UNREAD:
        return (
            f"{name} could not say how long it will keep the {label}, so it "
            "was not kept there"
        )
    if kept not in (None, wanted):
        return (
            f"{name} did not keep the {label} with the persistence it was "
            "set to, so it was not kept there"
        )
    return None


def save_token(
    service: str, username: str, token: str, *, what: str = "token",
) -> SavedToken:
    """Store *token* under this entry, and check that it reads back.

    Raises :class:`CredentialStoreError` unless the entry afterwards holds
    exactly *token*: an entry that cannot be read back is no place to
    keep the only copy of anything. What the entry held before is read
    first, and is what it holds again after any failure, an interruption
    included — never simply deleted. Returns a :class:`SavedToken` for
    :func:`undo_save`. *what* names the secret in a message, as for
    :func:`read_token`.

    In Windows Credential Manager the persistence the entry has is read
    too, not assumed: an entry that already holds *token* is written
    again when it is kept for another length of time than the backend is
    set to keep it (until sign-out, say, where the backend is set to keep
    it on this machine), and is checked afterwards like the token.
    """
    remember_secret(token)
    _check_entry(service, username)
    backend = _require_backend()
    name = _backend_name(backend)
    label = what
    previous = _read(backend, service, username, what=label)
    persistence = (
        None if previous is None
        else _entry_persistence(backend, service, username, held=True)
    )
    wanted = _persist_setting(backend)
    # An entry whose persistence could not be read is written again and
    # checked like any other, never taken to be kept as long as wanted;
    # and there is no saying what to give it back, so what goes back
    # gets what the store is set to.
    restore = None if persistence == _UNREAD else persistence
    if previous == token and persistence in (None, wanted):
        return SavedToken(
            service, username, name, previous, changed=False,
            previous_persistence=restore, store=backend,
        )
    try:
        failure = _store_and_check(
            backend, service, username, token, label=label, wanted=wanted,
        )
        note = None if failure is not None else _drop_displaced(
            backend, service, username, previous, whose=f"An earlier {label}",
        )
    except BaseException:
        # Interrupted part-way (Ctrl+C), the tidying after a write that
        # went through included: what was there goes back first, and
        # what could not be put back is said before the interruption
        # goes on up.
        problem = _put_back(
            backend, service, username, previous,
            written=token, persistence=restore, label=label,
        )
        if problem is not None:
            _warn(
                f"Warning: interrupted while storing the {label} in {name}, "
                f"{problem}",
            )
        raise
    if failure is None:
        return SavedToken(
            service, username, name, previous, notes=(note,) if note else (),
            previous_persistence=restore, store=backend,
        )
    problem = _put_back(
        backend, service, username, previous,
        written=token, persistence=restore, label=label,
    )
    if problem is None:
        raise CredentialStoreError(f"{failure}; the entry was left as it was")
    raise CredentialStoreError(f"{failure}, {problem}")


def undo_save(saved: SavedToken, token: str) -> None:
    """Put an entry back the way :func:`save_token` found it.

    For a write that must not stand — the config file that was to point
    to it could not be written. Only an entry that still holds *token*
    is changed: anything else has been changed since by someone else.
    The backend written is the one put back, and what the entry held is
    given back with the persistence it had. Raises
    :class:`CredentialStoreError` when it cannot be done, a copy left
    aside that could not be removed included.
    """
    if not saved.changed:
        return
    backend = saved.store if saved.store is not None else _require_backend()
    current = _read(backend, saved.service, saved.username)
    if current != token:
        raise CredentialStoreError(
            "the entry no longer holds the token that was stored there, so "
            "it was left alone"
        )
    problem = _put_back(
        backend, saved.service, saved.username, saved.previous,
        written=token, persistence=saved.previous_persistence,
    )
    if problem is not None:
        raise CredentialStoreError(f"the store was not returned to how it was, {problem}")


def delete_token(
    service: str, username: str, *, what: str = "token",
) -> bool:
    """Remove the token kept under this entry. True if one was there.

    Looked up first, because backends disagree about what deleting a
    missing entry means, and checked afterwards, because a token reported
    removed must be gone. *what* names the secret in a message, as for
    :func:`read_token`.
    """
    _check_entry(service, username)
    backend = _require_backend()
    name = _backend_name(backend)
    if _read(backend, service, username, what=what) is None:
        return False
    failure = None
    try:
        _ask(backend, "delete_password", service, username)
    except NotImplementedError:
        failure = "it only reads entries and removes none"
    except Exception as exc:  # noqa: BLE001 - restated below, without a chain
        failure = _describe(exc)
    if failure is not None:
        raise CredentialStoreError(
            f"could not remove the {what} from {name}: {failure}"
        )
    if _read(backend, service, username, what=what) is not None:
        raise CredentialStoreError(
            f"the {what} is still in {name} after it was removed"
        )
    return True


__all__ = [
    "ENTERPRISE",
    "INSTALL_HINT",
    "LOCAL_MACHINE",
    "NOT_INSTALLED",
    "READY",
    "SERVICE_PREFIX",
    "SESSION",
    "UNUSABLE",
    "CredentialStoreError",
    "SavedToken",
    "StoreStatus",
    "delete_token",
    "entry_name",
    "is_entry_name",
    "key_entry_name",
    "read_token",
    "same_entry",
    "save_token",
    "status",
    "undo_save",
]
