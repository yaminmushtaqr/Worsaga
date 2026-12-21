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
is one place that decides three things.

**Whether there is a store to use.** The package can be importable and
still have nowhere to put a secret. When it finds no real store — a
headless Linux session with no Secret Service running is the usual case
— it falls back to backends that refuse every operation or silently keep
nothing. A backend counts as usable only if the package itself would
recommend it (a priority above zero, the same test it applies when
chaining backends), so both of those, and a backend that raises while
being chosen, are reported as unusable along with the reason.

**Which entry holds which token.** One entry per Moodle site and
account: the service name is ``worsaga:`` followed by the site's
canonical address, and the user name is ``user id`` and the Moodle user
id. Two sites, or two accounts on one site, never share an entry, and
the site address and user id in the config file are all it takes to
find the entry again.

**What an error may say.** A token is registered with the output
redactor before it is handed to a backend, and the moment a backend
hands one back. A backend's exception is restated as
:class:`CredentialStoreError` after its handler has finished, so neither
the message nor the exception chain carries the original; the original's
text is scrubbed of every registered secret before it is quoted.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from worsaga.redact import redact_server_text, remember_secret

#: Start of every service name Worsaga stores a token under.
SERVICE_PREFIX = "worsaga:"

#: What :func:`status` reports.
READY = "ready"
NOT_INSTALLED = "not_installed"
UNUSABLE = "unusable"

#: How the optional dependency is installed, for messages that say so.
INSTALL_HINT = (
    'install Worsaga\'s "secure" extra, for example '
    'pipx install --force "worsaga[mcp,secure]" or '
    'pip install "worsaga[secure]"'
)

#: Longest piece of a backend's own error message that is quoted back.
_MAX_QUOTED = 300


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
    """Whether a credential store can be used here, and if not, why."""

    state: str
    backend: str = ""
    reason: str = ""

    @property
    def ready(self) -> bool:
        return self.state == READY

    def describe(self) -> str:
        """One line naming the store, or saying why there is none."""
        if self.ready:
            return f"the operating system's credential store ({self.backend})"
        return self.reason

    def as_dict(self) -> dict[str, str]:
        return {"state": self.state, "backend": self.backend, "reason": self.reason}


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
    import the config module, which imports it.
    """
    return f"{SERVICE_PREFIX}{site}", f"user id {int(userid or 0)}"


def _describe(exc: BaseException) -> str:
    """Name a backend's exception, with its message scrubbed and bounded."""
    name = type(exc).__name__
    text = redact_server_text(str(exc), withheld="(its message is not shown)")
    if not text:
        return name
    if len(text) > _MAX_QUOTED:
        text = text[:_MAX_QUOTED] + "..."
    return f"{name}: {text}"


def _backend_name(backend: Any) -> str:
    """A display name for *backend*, e.g. ``Windows WinVaultKeyring``."""
    try:
        name = getattr(type(backend), "name", "")
    except Exception:  # noqa: BLE001 - a display name is never worth failing
        name = ""
    return str(name or type(backend).__name__)


def _keep_on_this_machine(backend: Any) -> None:
    """Ask Windows Credential Manager not to roam the entry.

    The package's Windows backend stores credentials with enterprise
    persistence by default, which a roaming profile copies to every
    machine the user signs in to. Worsaga keeps its config file in
    ``AppData\\Local`` precisely so the token does not travel that way,
    and the token in the store should not either. A choice made through
    the package's own ``KEYRING_PROPERTY_PERSIST`` setting is left alone.
    """
    if os.environ.get("KEYRING_PROPERTY_PERSIST"):
        return
    if not hasattr(type(backend), "persist"):
        return
    try:
        backend.persist = "local machine"
    except Exception:  # noqa: BLE001 - roaming is a lesser problem than none
        pass


def _find_backend() -> Any:
    """Return the backend to use, or raise :class:`_Unavailable`.

    The single seam the test suite replaces, so no test can reach the
    store of the machine it runs on.
    """
    try:
        import keyring
    except Exception:  # noqa: BLE001 - ImportError, or a broken install
        raise _Unavailable(
            NOT_INSTALLED,
            "the keyring package is not installed, so there is no "
            "credential store to use",
        ) from None
    failure = None
    try:
        backend = keyring.get_keyring()
        priority = type(backend).priority
    except Exception as exc:  # noqa: BLE001 - any backend can fail its own way
        failure = _describe(exc)
    if failure is not None:
        raise _Unavailable(
            UNUSABLE,
            f"the keyring package is installed but could not choose a "
            f"credential store ({failure})",
        )
    if not (isinstance(priority, (int, float)) and priority > 0):
        raise _Unavailable(
            UNUSABLE,
            "the keyring package is installed but found no credential "
            f"store it can use here (it fell back to "
            f"{_backend_name(backend)}, which keeps nothing)",
        )
    _keep_on_this_machine(backend)
    return backend


def status() -> StoreStatus:
    """Say whether a credential store can be used here. Reads no entry."""
    try:
        backend = _find_backend()
    except _Unavailable as missing:
        return StoreStatus(missing.state, reason=missing.reason)
    return StoreStatus(READY, backend=_backend_name(backend))


def _require_backend() -> Any:
    """Return the backend, or raise :class:`CredentialStoreError` saying why."""
    reason = None
    try:
        return _find_backend()
    except _Unavailable as missing:
        reason = missing.reason
    raise CredentialStoreError(reason)


def read_token(site: str, userid: int) -> str | None:
    """Return the token kept for *site* and *userid*, or None if there is none.

    The value is registered with the redactor before it is returned.
    """
    backend = _require_backend()
    service, user = entry_name(site, userid)
    failure = None
    value = None
    try:
        value = backend.get_password(service, user)
    except Exception as exc:  # noqa: BLE001 - restated below, without a chain
        failure = _describe(exc)
    if failure is not None:
        raise CredentialStoreError(
            f"could not read from {_backend_name(backend)}: {failure}"
        )
    if value is None:
        return None
    if not isinstance(value, str):
        raise CredentialStoreError(
            f"{_backend_name(backend)} returned something other than text "
            f"for {service}"
        )
    remember_secret(value)
    return value


def save_token(site: str, userid: int, token: str) -> None:
    """Store *token* for *site* and *userid*, and check that it reads back.

    Raises :class:`CredentialStoreError` unless the entry afterwards holds
    exactly *token*: an entry that cannot be read back is no place to
    keep the only copy of anything. An entry that reads back wrong is
    removed again where that is possible.
    """
    remember_secret(token)
    backend = _require_backend()
    service, user = entry_name(site, userid)
    failure = None
    readback = None
    try:
        backend.set_password(service, user, token)
        readback = backend.get_password(service, user)
    except Exception as exc:  # noqa: BLE001 - restated below, without a chain
        failure = _describe(exc)
    if failure is not None:
        raise CredentialStoreError(
            f"could not store the token in {_backend_name(backend)}: {failure}"
        )
    if readback != token:
        remember_secret(readback)
        try:
            backend.delete_password(service, user)
        except Exception:  # noqa: BLE001 - the error below says it all
            pass
        raise CredentialStoreError(
            f"{_backend_name(backend)} did not give back the token it was "
            "given, so it was not kept there"
        )


def delete_token(site: str, userid: int) -> bool:
    """Remove the token kept for *site* and *userid*. True if one was there.

    Looked up first, because backends disagree about what deleting a
    missing entry means, and checked afterwards, because a token reported
    removed must be gone.
    """
    existing = read_token(site, userid)
    if existing is None:
        return False
    backend = _require_backend()
    service, user = entry_name(site, userid)
    failure = None
    try:
        backend.delete_password(service, user)
        after = backend.get_password(service, user)
    except Exception as exc:  # noqa: BLE001 - restated below, without a chain
        failure = _describe(exc)
    if failure is not None:
        raise CredentialStoreError(
            f"could not remove the token from {_backend_name(backend)}: "
            f"{failure}"
        )
    if after is not None:
        remember_secret(after)
        raise CredentialStoreError(
            f"the token is still in {_backend_name(backend)} after it was "
            "removed"
        )
    return True


__all__ = [
    "INSTALL_HINT",
    "NOT_INSTALLED",
    "READY",
    "SERVICE_PREFIX",
    "UNUSABLE",
    "CredentialStoreError",
    "StoreStatus",
    "delete_token",
    "entry_name",
    "read_token",
    "save_token",
    "status",
]
