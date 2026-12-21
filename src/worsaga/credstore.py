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
backends exist that keep secrets in a plain-text file. So the backend
that would actually write — the first one of a chain, when the package
chains several — must be one the package itself recommends (its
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
fails, that is put back (some backends delete before they add) and the
restore is checked. Windows Credential Manager's backend copies an
entry it is about to replace to a second name; once the replacement is
in place and reads back, that copy is removed too.

**What an error may say.** A token is registered with the output
redactor before it is handed to a backend, and the moment a backend
hands one back. A backend's exception is restated as
:class:`CredentialStoreError` after its handler has finished, so neither
the message nor the exception chain carries the original. A failure to
*read* names only the exception's type: the text of one could hold the
very token being read, before it could be registered. Other failures
quote the text, scrubbed of every registered secret.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from typing import Any

from worsaga.redact import redact_server_text, remember_secret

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
    *notes* are lines worth telling the user.
    """

    service: str
    username: str
    backend: str
    previous: str | None = field(default=None, repr=False)
    changed: bool = True
    notes: tuple[str, ...] = ()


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


def _describe(exc: BaseException) -> str:
    """Name a backend's exception, with its message scrubbed and bounded."""
    name = type(exc).__name__
    text = redact_server_text(str(exc), withheld="(its message is not shown)")
    if not text:
        return name
    if len(text) > _MAX_QUOTED:
        text = text[:_MAX_QUOTED] + "..."
    return f"{name}: {text}"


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


def _backend_name(backend: Any) -> str:
    """A display name for *backend*, e.g. ``Windows WinVaultKeyring``."""
    try:
        name = getattr(type(backend), "name", "")
    except Exception:  # noqa: BLE001 - a display name is never worth failing
        name = ""
    return str(name or type(backend).__name__)


def _chained(backend: Any) -> list[Any]:
    """The backends a chaining backend passes requests to, in order; else []."""
    try:
        members = getattr(backend, "backends", None)
    except Exception:  # noqa: BLE001 - not a chain, then
        return []
    return list(members) if isinstance(members, (list, tuple)) else []


def _writer(backend: Any) -> Any:
    """The backend that writes an entry: the first of a chain, or itself."""
    members = _chained(backend)
    return members[0] if members else backend


def _plain_text(backend: Any) -> bool:
    """Whether *backend* is one known to keep secrets in plain text."""
    kind = type(backend)
    return (
        f"{kind.__module__}.{kind.__qualname__}" in _PLAIN_TEXT_BACKENDS
        or "plaintext" in kind.__name__.lower()
    )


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


def _find_backend() -> Any:
    """Return the backend to use, or raise :class:`_Unavailable`.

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
        members = _chained(backend) or [backend]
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
    return backend


def status() -> StoreStatus:
    """Say whether a credential store can be used here. Reads no entry."""
    try:
        backend = _find_backend()
    except _Unavailable as missing:
        return StoreStatus(missing.state, reason=missing.reason)
    writer = _writer(backend)
    return StoreStatus(
        READY, backend=_backend_name(writer), persistence=_persistence(writer),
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


def _read(
    backend: Any, service: str, username: str, *, what: str = "token",
) -> str | None:
    """Read one entry; register what it holds; restate a failure blind."""
    failure = None
    value = None
    try:
        value = backend.get_password(service, username)
    except Exception as exc:  # noqa: BLE001 - restated below, without a chain
        failure = _kind(exc)
    if failure is not None:
        raise CredentialStoreError(
            f"{_backend_name(_writer(backend))} could not read the entry "
            f"({failure}; what it said is not repeated, since it could "
            f"include the {what})"
        )
    if value is None:
        return None
    if not isinstance(value, str):
        raise CredentialStoreError(
            f"{_backend_name(_writer(backend))} returned something other "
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


def _displaced(backend: Any, service: str, username: str) -> tuple[Any, str] | None:
    """Where the backend keeps the copy it makes of an entry it replaces.

    Windows Credential Manager holds one credential per service name, so
    the package's Windows backend moves an existing one aside, to
    ``<user name>@<service>``, before writing another under the name —
    the same user name included. ``(writer, that name)``, or None for a
    backend that keeps no such copy.
    """
    writer = _writer(backend)
    compound = getattr(type(writer), "_compound_name", None)
    if not callable(compound):
        return None
    return writer, compound(username, service)


def _drop_displaced(
    backend: Any, service: str, username: str, value: str | None,
) -> tuple[str, ...]:
    """Remove the copy of *value* a replacement left aside; notes if it stayed."""
    if value is None:
        return ()
    found = _displaced(backend, service, username)
    if found is None:
        return ()
    writer, target = found
    try:
        held = writer.get_password(target, username)
        if held is None:
            return ()
        remember_secret(held)
        if held != value:
            return ()
        writer.delete_password(target, username)
        if writer.get_password(target, username) is None:
            return ()
    except Exception:  # noqa: BLE001 - said below, without the backend's words
        pass
    return (
        f"An earlier token is still in {_backend_name(writer)} as "
        f"'{target}' for '{username}', where nothing reads it. Remove it "
        "with your system's credential manager.",
    )


def _put_back(
    backend: Any, service: str, username: str, previous: str | None,
    *, written: str,
) -> str | None:
    """Return the entry to *previous* (None: no entry). None if done, else why not.

    Called after a write that did not take, or did and must be undone.
    An entry that held nothing before is removed; one that held a token
    is given it back. Each is checked by reading the entry again.
    """
    try:
        current = _read(backend, service, username)
    except CredentialStoreError:
        current = written
    if current == previous:
        return None
    try:
        if previous is None:
            backend.delete_password(service, username)
        else:
            backend.set_password(service, username, previous)
        after = _read(backend, service, username)
    except CredentialStoreError as exc:
        return f"and checking it failed: {exc}"
    except Exception as exc:  # noqa: BLE001 - restated, without a chain
        after = written
        failure = _describe(exc)
    else:
        failure = None
    if after == previous:
        if previous is not None:
            _drop_displaced(backend, service, username, written)
        return None
    if previous is None:
        return (
            "and the entry it made could not be removed again"
            + (f" ({failure})" if failure else "")
            + f": remove '{service}' for '{username}' with your system's "
            "credential manager"
        )
    return (
        "and the token the entry held before could not be put back"
        + (f" ({failure})" if failure else "")
    )


def save_token(
    service: str, username: str, token: str, *, what: str = "token",
) -> SavedToken:
    """Store *token* under this entry, and check that it reads back.

    Raises :class:`CredentialStoreError` unless the entry afterwards holds
    exactly *token*: an entry that cannot be read back is no place to
    keep the only copy of anything. What the entry held before is read
    first, and is what it holds again after any failure — never simply
    deleted. Returns a :class:`SavedToken` for :func:`undo_save`. *what*
    names the secret in a message, as for :func:`read_token`.
    """
    remember_secret(token)
    _check_entry(service, username)
    backend = _require_backend()
    name = _backend_name(_writer(backend))
    label = what
    previous = _read(backend, service, username, what=label)
    if previous == token:
        return SavedToken(service, username, name, previous, changed=False)
    failure = None
    try:
        backend.set_password(service, username, token)
    except Exception as exc:  # noqa: BLE001 - restated below, without a chain
        failure = _describe(exc)
    readback = None
    if failure is None:
        try:
            readback = _read(backend, service, username, what=label)
        except CredentialStoreError as exc:
            failure = str(exc)
    if failure is None and readback == token:
        notes = _drop_displaced(backend, service, username, previous)
        return SavedToken(service, username, name, previous, notes=notes)
    what = (
        f"could not store the {label} in {name}: {failure}" if failure
        else f"{name} did not give back the {label} it was given, so it was "
             "not kept there"
    )
    problem = _put_back(backend, service, username, previous, written=token)
    if problem is None:
        raise CredentialStoreError(f"{what}; the entry was left as it was")
    raise CredentialStoreError(f"{what}, {problem}")


def undo_save(saved: SavedToken, token: str) -> None:
    """Put an entry back the way :func:`save_token` found it.

    For a write that must not stand — the config file that was to point
    to it could not be written. Only an entry that still holds *token*
    is changed: anything else has been changed since by someone else.
    Raises :class:`CredentialStoreError` when it cannot be done.
    """
    if not saved.changed:
        return
    backend = _require_backend()
    current = _read(backend, saved.service, saved.username)
    if current != token:
        raise CredentialStoreError(
            "the entry no longer holds the token that was stored there, so "
            "it was left alone"
        )
    problem = _put_back(
        backend, saved.service, saved.username, saved.previous, written=token,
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
    name = _backend_name(_writer(backend))
    if _read(backend, service, username, what=what) is None:
        return False
    failure = None
    try:
        backend.delete_password(service, username)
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
