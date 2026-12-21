"""Configuration loading for worsaga.

Resolution order:
1. Explicit constructor arguments
2. Environment variables (WORSAGA_URL, WORSAGA_TOKEN, WORSAGA_USERID)
3. JSON credentials file at WORSAGA_CREDS_PATH (env var) or default path

Default config file location:
- $WORSAGA_CREDS_PATH (if set)
- platformdirs.user_config_dir("worsaga")/config.json  (platform-native)

Where the stored token lives: a config file whose ``token_store`` entry
is ``"keyring"`` keeps its token in the operating system's credential
store (:mod:`worsaga.credstore`), in the entry its ``token_entry`` names
(the one ``setup`` wrote, worked out from the site address and user id
beside it), and that entry is read first; a ``token`` in the file itself
is the fallback, and the only place a token is kept when the optional
``keyring`` package is not installed.

A stored token, from either place, is only ever used for the site it was
stored for: a site address given on the command line or in
``WORSAGA_URL`` that names another site is refused rather than sent it.

The key the sync cache's feedback digests are made with
(:func:`load_feedback_key`) is kept with the configuration and never in
the cache: in the credential store, beside the token, when Worsaga's own
config file keeps the token there, and otherwise in ``feedback.key``
beside that file.

No secrets are hardcoded.
"""

from __future__ import annotations

import contextlib
import contextvars
import ipaddress
import json
import os
import stat
import sys
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import platformdirs

from worsaga import credstore
from worsaga.grademeta import new_feedback_key, parse_feedback_key
from worsaga.redact import (
    MIN_SECRET_LENGTH,
    decoded_readings,
    redact_server_text,
    remember_secret,
)
from worsaga.secureio import (
    SecureWriteError,
    prepare_private_destination,
    write_private_file,
)

_APP_NAME = "worsaga"
_PLATFORM_CONFIG_DIR = Path(platformdirs.user_config_dir(_APP_NAME))
_PLATFORM_CONFIG_PATH = _PLATFORM_CONFIG_DIR / "config.json"
DEFAULT_CONFIG_PATH = _PLATFORM_CONFIG_PATH

#: The config-file entry saying where the token is kept, and the one
#: value it has: the token is in the operating system's credential store,
#: not in the file.
TOKEN_STORE_FIELD = "token_store"
KEYRING = "keyring"

#: The config-file entry naming the credential-store entry ``setup``
#: wrote, as ``{"service": ..., "username": ...}``: never the token.
#: What ``logout`` removes, whatever the site and user id beside it say
#: by then.
TOKEN_ENTRY_FIELD = "token_entry"

#: What ``write_config`` and ``worsaga setup --save-to`` accept.
TOKEN_STORAGE_CHOICES = ("file", KEYRING)

#: The file the feedback key is kept in when the token is not in the
#: credential store: beside Worsaga's own config file.
FEEDBACK_KEY_FILE = "feedback.key"

#: How the feedback key is named in a message about the store entry
#: holding it.
FEEDBACK_KEY_WHAT = "feedback key"


#: ``(variable, value)`` pairs whose refusal has already been reported.
#: These helpers are called several times per command — ``worsaga config``
#: alone resolves four stores, and a sync resolves two of them per run — so
#: without this one mistyped variable reads like four separate problems.
#: Process-local and keyed by value, so correcting the variable and calling
#: again reports the new mistake.
_reported_overrides: set[tuple[str, str]] = set()


def _warn(text: str) -> None:
    """Print *text* on stderr, or nowhere when the process has none.

    ``print(file=None)`` writes to stdout, which for the MCP server is
    the protocol, and for a ``--json`` command is the answer.
    """
    if sys.stderr is not None:
        print(text, file=sys.stderr)


def _forget_override_warnings() -> None:
    """Clear the once-per-process record of reported refusals (tests)."""
    _reported_overrides.clear()


#: Set while locations are worked out only to be recognised in text
#: (:func:`overrides_unreported`).
_overrides_unreported: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "worsaga_overrides_unreported", default=False,
)


@contextlib.contextmanager
def overrides_unreported() -> Iterator[None]:
    """Report no refused override while the block works out locations.

    For a caller that works a store's location out only to recognise it
    in text, as the MCP server does to keep it out of what it logs: the
    refusal is a line printed on stderr, which that caller must not add.
    Nor is it marked as reported, so the command that does use the store
    still says it, once.
    """
    marker = _overrides_unreported.set(True)
    try:
        yield
    finally:
        _overrides_unreported.reset(marker)


def _absolute_override(env_name: str, value: str) -> Path | None:
    """Return the absolute path *value* names, or None to use the default.

    The shared rule for every ``WORSAGA_*`` variable that relocates a
    store. ``~`` is expanded, because a literal ``~`` directory is nobody's
    intent, and the answer is resolved, so callers never have to decide
    what a path means.

    A *relative* value is **refused**. Each of these is read by processes
    with unrelated working directories — the CLI's is the shell's, the MCP
    server's is whatever its host launched it from, a scheduled sync's is
    the scheduler's — so ``worsaga-state`` names as many different places
    as there are callers. That is not a cosmetic problem: the cooldown a
    site asked for, the credential circuit state, and the sync locks are
    all claimed to hold *machine-wide*, and they only do so while every
    process agrees on one file. Resolving a relative value against the
    current directory would make the wrong answer absolute rather than
    correct, so it is reported on stderr and the default location is used
    instead — wrong in an obvious way rather than a silent one.

    The warning is printed once per process for each ``(variable, value)``
    pair, so a command that resolves several stores does not repeat one
    mistake back several times.
    """
    raw = value.strip()
    if not raw:
        return None
    try:
        candidate = Path(raw).expanduser()
    except RuntimeError:
        # expanduser() raises when there is no home directory to expand
        # against, which makes a "~/..." value unusable rather than wrong.
        candidate = Path(raw)
    if not candidate.is_absolute():
        key = (env_name, raw)
        if key not in _reported_overrides and not _overrides_unreported.get():
            _reported_overrides.add(key)
            _warn(
                f"Warning: {env_name} must be an absolute path "
                f"(got '{raw}'); using the default location instead. "
                "Run 'worsaga config' to see where that is.",
            )
        return None
    return _resolved(candidate)


def default_downloads_dir() -> Path:
    """Platform-native directory where Worsaga saves downloaded materials.

    The single destination both surfaces use when no output directory was
    chosen: the MCP tools, so files never land in the server process's
    working directory, and ``worsaga download`` / ``worsaga study-pack``,
    so course material never lands in whatever directory the shell
    happened to be sitting in — frequently a git checkout, where the next
    ``git add -A`` publishes it.

    ``WORSAGA_DOWNLOADS_DIR`` relocates it, for anyone who wants course
    files somewhere they already back up (or deliberately do not). It must
    be absolute; see :func:`_absolute_override`. Not created until first
    use.
    """
    override = _absolute_override(
        "WORSAGA_DOWNLOADS_DIR",
        os.environ.get("WORSAGA_DOWNLOADS_DIR", ""),
    )
    if override is not None:
        return override
    return _resolved(Path(platformdirs.user_data_dir(_APP_NAME)) / "downloads")


def _resolved(directory: Path) -> Path:
    """Return *directory* resolved, falling back to it unchanged.

    ``resolve()`` reaches the filesystem and can fail on a path the OS
    declines to inspect. An unresolved absolute path is still a usable
    answer, and this is a directory name, not a security boundary.
    Python 3.10 to 3.12 raise RuntimeError, with the path in it, for a
    symbolic link that leads back to itself; later versions raise
    nothing there. It is the same answer either way.
    """
    try:
        return directory.resolve()
    except (OSError, RuntimeError):
        return directory


def default_state_dir() -> Path:
    """Directory for Worsaga's small operational state files.

    Home to the records processes leave for each other rather than for the
    user: the per-origin backpressure cooldown
    (:mod:`worsaga.ratelimit`) and the per-site sync outcome history
    (:mod:`worsaga.syncstate`). Distinct from the cache — losing any of it
    costs at most one over-eager request or one forgotten failure count.

    ``WORSAGA_STATE_DIR`` relocates it (used by tests, and by anyone
    keeping several accounts apart). It must be absolute — these are
    exactly the files one Worsaga process leaves for another to find, and
    a relative value would give each of them its own copy. Not created
    until first use.
    """
    override = _absolute_override(
        "WORSAGA_STATE_DIR", os.environ.get("WORSAGA_STATE_DIR", ""),
    )
    if override is not None:
        return override
    return _resolved(Path(platformdirs.user_data_dir(_APP_NAME)))


def _find_config_file(explicit: str | Path | None = None) -> Path | None:
    """Return the first config file that exists, or None."""
    if explicit:
        p = Path(explicit)
        return p if p.is_file() else None

    env_creds = os.environ.get("WORSAGA_CREDS_PATH", "")
    if env_creds:
        p = Path(env_creds)
        if p.is_file():
            return p

    if _PLATFORM_CONFIG_PATH.is_file():
        return _PLATFORM_CONFIG_PATH

    return None


def _load_config_file(path: Path) -> dict:
    """Read a JSON config file and return its contents as a dict.

    As UTF-8, which is what JSON is and what Worsaga writes, whatever the
    system's own text encoding is; a byte-order mark in front, which
    Windows editors and PowerShell put there, is read past.
    """
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


_BAD_FILE_USERID = (
    "The 'userid' in the credentials file must be a whole number: the "
    "numeric Moodle user id. The value it holds is not repeated here."
)

_BAD_FILE_TOKEN = (
    "The 'token' in the credentials file must be text: the web-service "
    "token as it was issued, in quotes. The value it holds is not repeated "
    "here. Run 'worsaga setup' again to write it."
)

_BAD_FILE_URL = (
    "The 'url' in the credentials file must be text: the Moodle site "
    "address, in quotes. The value it holds is not repeated here. Run "
    "'worsaga setup' again to write it."
)


def points_to_store(creds: object) -> bool:
    """Whether a config file's contents say the token is in the store."""
    return isinstance(creds, dict) and creds.get(TOKEN_STORE_FIELD) == KEYRING


def whole_userid(value: object) -> int:
    """Return a Moodle user id as the whole number it is; 0 for none.

    ``"42"`` and ``42`` are one account, and a site's answer may give
    either, so every user id is made a number before it is written,
    compared, or made part of a credential-store entry's name. Raises
    ``ValueError``, without repeating the value, for anything else: a
    negative number, which no Moodle account has and no entry name may
    hold, and digits other than 0-9, which Python reads as a number and
    nothing else in Worsaga does.
    """
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise ValueError(_BAD_USERID)
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            return int(text)
    raise ValueError(_BAD_USERID)


_BAD_USERID = (
    "The Moodle user id must be a whole number. The value given is not "
    "repeated here."
)


def file_site_and_userid(creds: dict) -> tuple[str, int]:
    """Return the canonical site and the user id a config file names.

    The site in its canonical form, so a hand-edited trailing slash or an
    upper-case host still finds the entry ``setup`` wrote. Raises
    ``ValueError`` when the file names no usable site or user id, because
    without both there is no saying which entry is meant.
    """
    site = creds.get("url")
    if not isinstance(site, str) or not site.strip():
        raise ValueError(
            "The config file keeps its token in the operating system's "
            "credential store, but names no Moodle site to find it by. "
            "Run 'worsaga setup' again."
        )
    canonical = _require_site(site, "The config file's site address")
    try:
        userid = whole_userid(creds.get("userid", 0))
    except ValueError:
        userid = None
    if userid is None:
        raise ValueError(_BAD_FILE_USERID)
    return canonical, userid


def recorded_entry(creds: dict) -> tuple[str, str] | None:
    """The credential-store entry a config file records ``setup`` wrote.

    None for a file that records none. ``ValueError`` for a record that
    is not the name of an entry Worsaga writes: nothing is ever read
    from, or removed at, a name a hand edit made up.
    """
    record = creds.get(TOKEN_ENTRY_FIELD)
    if record is None:
        return None
    service = record.get("service") if isinstance(record, dict) else None
    username = record.get("username") if isinstance(record, dict) else None
    if not credstore.is_entry_name(service, username):
        raise ValueError(
            f"The config file's \"{TOKEN_ENTRY_FIELD}\" does not name an "
            "entry Worsaga writes in the operating system's credential "
            "store. Run 'worsaga setup' again."
        )
    return service, username


def token_entry(creds: dict) -> tuple[str, str]:
    """Return the ``(service, user name)`` a config file's token is kept under.

    The entry the file records ``setup`` wrote, when it records one, so
    that it is found (and removed) even after the site address or user id
    beside it is changed; else the one its site and user id name.
    Raises ``ValueError`` when neither can be worked out.
    """
    recorded = recorded_entry(creds)
    if recorded is not None:
        return recorded
    return credstore.entry_name(*file_site_and_userid(creds))


def _entry_to_read(creds: dict) -> tuple[str, str]:
    """The entry to take a token from: the one this file's site and user id name.

    A recorded entry that is not that one belonged to another site or
    account, and its token is not sent to this one.
    """
    derived = credstore.entry_name(*file_site_and_userid(creds))
    recorded = recorded_entry(creds)
    if recorded is not None and not credstore.same_entry(recorded, derived):
        raise ValueError(
            "The config file's site address or user id is not the one its "
            "token was stored for, so the token is not used. Run 'worsaga "
            "setup' again for this site and account ('worsaga logout' "
            "removes the token that was stored)."
        )
    return derived


def _stored_token(creds: dict, file_token: object) -> tuple[object, bool]:
    """Return the token a config file stands for: the store's, else its own.

    With it, whether it came from the store: until a token kept there has
    been read, nothing has registered it with the redactor.

    The credential store is asked only when the file says the token is
    there. A file that says nothing about it has never had a token put in
    the store by ``setup``, and asking anyway would make every plain
    configuration depend on the store answering — a locked keychain, a
    Linux session with no Secret Service, a scheduled run with no desktop
    to unlock one — for no gain.

    When the file says the store and also holds a token, the store's
    wins: it is where ``setup`` put the token, and a copy left in the file
    is a leftover (``worsaga doctor`` says when there are two). The file's
    copy is used only if the store cannot answer.
    """
    if not points_to_store(creds):
        return file_token, False
    service, user = _entry_to_read(creds)
    failure = None
    found = None
    try:
        found = credstore.read_token(service, user)
    except credstore.CredentialStoreError as exc:
        failure = str(exc)
    if found:
        return found, True
    if file_token:
        return file_token, False
    if failure is not None:
        raise ValueError(
            "The config file keeps the token in the operating system's "
            f"credential store, but it could not be read: {failure}. Set "
            "WORSAGA_TOKEN for this run, or run 'worsaga setup' again "
            "where the store can be reached."
        )
    raise ValueError(
        "The config file keeps the token in the operating system's "
        f"credential store, but there is no entry '{service}' for "
        f"'{user}' there. Run 'worsaga setup' again to store one."
    )


def _is_loopback_host(host: str) -> bool:
    """Return True only for a host that is genuinely this machine.

    ``localhost``, plus anything the stdlib parses as a loopback IP literal
    (127.0.0.0/8 and ``::1``). Name-shape tests are deliberately avoided: a
    ``startswith("127.")`` check accepts ``127.example.com`` and
    ``127.0.0.1.nip.io``, which are ordinary DNS names anyone can register
    and point at a server of their choosing.
    """
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


#: Stands in for a rejected URL that cannot be quoted back at all: one
#: that hides a credential behind percent-escapes, or one too long to
#: have been read for one. Worded to be true of both.
_URL_NOT_SHOWN = (
    "<not shown: too long to check, or it holds an encoded credential>"
)


def _quotable(url: str, *, secrets: tuple[str, ...] | None = None) -> str:
    """Return *url* as an error message or a ``repr`` may repeat it.

    A URL that is refused is quoted back so the user can see what was
    read, and the mistake that gets a URL refused is often a token in it:
    pasted into the wrong prompt, or written in as user-info. Registering
    the token first makes its literal spelling safe at the CLI's output
    boundary and nowhere else — not in the exception a library caller
    holds, and not for a spelling behind percent-escapes. So the URL goes
    through the scrub for server-chosen text before it becomes part of
    any message: a credential as written is struck out in place, and a
    URL hiding one deeper is not shown.
    """
    return redact_server_text(url, secrets=secrets, withheld=_URL_NOT_SHOWN)


def canonical_moodle_url(url: str) -> str:
    """Validate a Moodle base URL and return its canonical origin form.

    Accepts only a plain ``http(s)://host[:port][/path]`` site address:
    user-info, a query string, and a fragment are all rejected, because the
    base URL is the origin every request and download is checked against,
    not a link.

    HTTPS is required for every host that is not this machine. The token is
    sent with every API call and download, so plain HTTP would expose it;
    ``http://`` is permitted only for a genuinely local development
    instance (see :func:`_is_loopback_host`).

    Normalisation is deliberately minimal — the scheme and host are
    lowercased, an explicit default port (``:443`` for https, ``:80`` for
    http) is dropped, and a trailing slash is stripped. The path is
    otherwise preserved byte-for-byte: cache rows and sync history are keyed
    by this string, so an ordinary configured value such as
    ``https://moodle.university.example/moodle`` has to normalise to itself.
    """
    raw = str(url or "").strip()
    shown = _quotable(raw)
    # Both of the parser's own complaints are restated here, after their
    # handlers have finished, rather than re-raised from inside them: one
    # quotes the authority it rejected and the other the port, and an
    # exception raised within the handler would carry that text along as
    # its context however it was worded.
    try:
        parsed = urlsplit(raw)
    except ValueError:
        parsed = None
    if parsed is None:
        raise ValueError(
            f"Moodle URL is not a usable address (got '{shown}'). Use the "
            "address you open Moodle at in a browser, for example "
            "https://moodle.example.edu."
        )
    scheme = parsed.scheme.lower()

    if scheme not in {"http", "https"}:
        raise ValueError(
            f"Moodle URL must start with https:// (got '{shown}'). Use the "
            "address you open Moodle at in a browser, for example "
            "https://moodle.example.edu."
        )
    # ``is not None`` and a raw ``?``/``#`` scan, not truthiness: an empty
    # user-info, query, or fragment ('https://@example.com',
    # 'https://example.com?') is still not a plain site address, and a base
    # URL never legitimately carries either delimiter.
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(
            f"Moodle URL must not carry a user name or password (got "
            f"'{shown}'). Worsaga authenticates with the web-service token "
            "from your configuration, never with URL credentials."
        )
    if "?" in raw or "#" in raw:
        raise ValueError(
            f"Moodle URL must be a plain site address with no query string "
            f"or fragment (got '{shown}'). Use just the site root, for "
            "example https://moodle.example.edu."
        )
    port: int | None = None
    bad_port = False
    try:
        port = parsed.port
    except ValueError:
        bad_port = True
    if bad_port:
        raise ValueError(
            f"Moodle URL has an invalid port (got '{shown}')."
        )

    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError(
            f"Moodle URL must include a host name (got '{shown}'). Use the "
            "address you open Moodle at in a browser, for example "
            "https://moodle.example.edu."
        )
    if scheme == "http" and not _is_loopback_host(host):
        raise ValueError(
            f"Moodle URL must use https:// (got '{shown}'). The API token is "
            "sent with every request, so plain HTTP would expose it. "
            "http:// is allowed only for a Moodle running on this machine "
            "(localhost or a loopback IP address)."
        )

    # urlsplit strips the brackets from an IPv6 host; the netloc needs them
    # back or the rebuilt URL is unparseable.
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != (443 if scheme == "https" else 80):
        netloc = f"{netloc}:{port}"
    return urlunsplit((scheme, netloc, parsed.path.rstrip("/"), "", ""))


def _validate_moodle_url(url: str) -> None:
    """Raise ``ValueError`` unless *url* is an acceptable Moodle base URL."""
    canonical_moodle_url(url)


def _usable_site(url: str) -> bool:
    """Whether *url* is an acceptable Moodle base URL; says nothing more."""
    try:
        canonical_moodle_url(url)
    except ValueError:
        return False
    return True


def _require_site(url: str, source: str) -> str:
    """Return *url*'s canonical form, or refuse it without quoting any of it.

    For a site address judged while a token kept in the credential store
    is still unread: nothing has registered that token with the
    redactor, and a token pasted into the wrong place is the usual
    reason an address is refused, so the refusal :func:`canonical_moodle_url`
    makes, which quotes the address, could print it. *source* says which
    address is meant. The refusal is raised once the parser's own
    handler has finished, so it carries no trace of the first one.
    """
    if _usable_site(url):
        return canonical_moodle_url(url)
    raise ValueError(
        f"{source} is not a usable Moodle site address. It is not repeated "
        "here: a token pasted into the wrong place is the usual reason an "
        "address is refused, and the stored token has not been read yet, so "
        "nothing could strike it out. Use the address you open Moodle at in "
        "a browser, for example https://moodle.example.edu, and give the "
        "token separately."
    )


def _carries(url: str, token: str) -> bool:
    """Whether *url* holds *token*, as written or under any percent-decoding.

    In any letter case: a token with its letters changed is no less the
    token to anyone reading it. An address that will not stop decoding
    is one nothing can be said about, so it counts.
    """
    secret = token.strip().lower()
    if len(secret) < MIN_SECRET_LENGTH:
        return False
    readings, settled = decoded_readings(url)
    return not settled or any(secret in reading.lower() for reading in readings)


def refuse_token_in_url(url: object, token: object) -> None:
    """Raise ``ValueError`` when the site address holds the token itself.

    The address is stored beside the token, in the config file that is
    meant to hold no token once the token is in the credential store,
    and it is printed and sent where the token never is. Nothing is
    saved or moved for such an address, and the refusal never quotes it.

    Looked for in the address as written and as it reads once parsed
    (:func:`canonical_moodle_url`), which is the form that is stored and
    sent: parsing drops tabs and line breaks, so a token split by one
    passes the first look and is whole again in the second.
    """
    if not isinstance(url, str) or not isinstance(token, str):
        return
    readings = [url]
    if _usable_site(url):
        readings.append(canonical_moodle_url(url))
    if any(_carries(reading, token) for reading in readings):
        raise ValueError(
            "The Moodle site address contains the token itself, so nothing "
            "was saved. Use just the address you open Moodle at, for "
            "example https://moodle.example.edu, and give the token "
            "separately."
        )


#: The fields that go, or are rewritten, when the token is taken out of
#: the config file: a copy of it in one of them does not stay behind.
_TOKEN_FIELDS = frozenset({"token", TOKEN_STORE_FIELD, TOKEN_ENTRY_FIELD})


def text_holds_token(text: object, tokens: Iterable[object]) -> bool:
    """Whether *text* holds one of *tokens*, read every way it can be.

    As written and under every percent-decoding, in any letter case
    (:func:`_carries`), and, for a site address, as it reads once parsed
    too, which is how it is used. The one question behind the look for a
    copy left in a config file (:func:`fields_holding_token`) and behind
    withholding an address a command would otherwise print: the output
    redactor strikes the spellings a token is written in, and an address
    with one of its characters escaped, or its letters changed, is none
    of those and still the token to anyone who reads it.
    """
    if not isinstance(text, str):
        return False
    secrets = [
        token for token in tokens
        if isinstance(token, str) and len(token.strip()) >= MIN_SECRET_LENGTH
    ]
    if not secrets:
        return False
    readings = [text]
    if _usable_site(text):
        readings.append(canonical_moodle_url(text))
    return any(_carries(reading, token) for reading in readings for token in secrets)


def fields_holding_token(stored: dict, tokens: Iterable[object]) -> list[str]:
    """Name each other field of a config file that holds one of *tokens*.

    For a command about to take the token out of the file (``logout``,
    ``setup --move-to-keyring``), which keeps every other field as it is:
    a copy of the token pasted into one of them, the site address or a
    field a hand edit added, would still be on disk, and printed by the
    next command, after the token was reported gone. Every string at any
    depth is looked at, names included, as written and under every
    percent-decoding (:func:`_carries`), and a site address as it reads
    once parsed too, which is how it is used. A field whose own name
    holds the token is described without it.
    """
    secrets = [
        token for token in tokens
        if isinstance(token, str) and len(token.strip()) >= MIN_SECRET_LENGTH
    ]
    if not secrets:
        return []

    def holds(value: object) -> bool:
        if isinstance(value, str):
            return text_holds_token(value, secrets)
        if isinstance(value, dict):
            return any(holds(key) or holds(item) for key, item in value.items())
        if isinstance(value, (list, tuple)):
            return any(holds(item) for item in value)
        return False

    named: list[str] = []
    for key, value in stored.items():
        if key in _TOKEN_FIELDS:
            continue
        if holds(key):
            named.append("a field whose name holds it")
        elif holds(value):
            named.append(f'"{key}"')
    return named


def described_fields(named: list[str]) -> str:
    """``the "url" field``, or ``the "url" and "notes" fields``."""
    if len(named) == 1:
        return named[0] if not named[0].startswith('"') else f"the {named[0]} field"
    return "the fields " + ", ".join(named[:-1]) + f" and {named[-1]}"


def _holds_stored_token(creds: dict) -> bool:
    token = creds.get("token")
    return bool(isinstance(token, str) and token.strip()) or points_to_store(creds)


def _refuse_another_site(
    given: str, creds: dict, path: Path, *, from_environment: bool,
) -> None:
    """Refuse to pair a stored token with a site it was not stored for.

    A token in the config file, or in the credential store it points to,
    was stored for the site that file names; a site address given for
    this run (an argument, or ``WORSAGA_URL``) that is another site does
    not get it. The same site spelled differently is the same site. A
    file that names no site stored its token for none, and is left to
    the address given.

    For a file that keeps its token in the credential store, neither
    refusal quotes the address given: this runs before the store is
    read, so its token is not yet one the redactor knows, and the
    address may be where it was pasted. A token in the file itself has
    been registered by now, and is struck out of the address shown.
    """
    if not _holds_stored_token(creds):
        return
    stored = creds.get("url")
    if stored is None or (isinstance(stored, str) and not stored.strip()):
        return
    source = _site_source(from_environment)
    unread = points_to_store(creds)
    target = (
        _require_site(given, source) if unread else canonical_moodle_url(given)
    )
    same = (
        isinstance(stored, str) and _usable_site(stored)
        and canonical_moodle_url(stored) == target
    )
    if same:
        return
    named = (
        f"a site other than the one the token stored in {path} is for, and"
        if unread else
        f"{_quotable(target)}, but the token stored in {path} is for another "
        "site, and"
    )
    raise ValueError(
        f"{source} names {named} a stored token is only sent to the site it "
        "was stored for. Give the token for this site in WORSAGA_TOKEN (or "
        "with --token-stdin), or run 'worsaga setup' for it."
    )


def _site_source(from_environment: bool) -> str:
    """How a message names a site address given for this run."""
    return "WORSAGA_URL" if from_environment else "The site address given"


@dataclass(frozen=True)
class MoodleConfig:
    url: str
    # repr=False plus the explicit __repr__ below: this object is held by
    # every client, so it appears in tracebacks, logging calls, and
    # debugger dumps. None of those may print the token.
    token: str = field(repr=False)
    userid: int = 0
    #: The credentials file this configuration was told to read
    #: (``--creds-path``), whether or not it held what was used; None when
    #: none was named, and ``WORSAGA_CREDS_PATH`` then says. Kept so that
    #: what a run with this configuration writes beside Worsaga's own
    #: config file can be checked against the file in use, which the
    #: variable alone does not name (:func:`load_feedback_key`). Not part
    #: of what makes two configurations the same account.
    creds_path: str | None = field(default=None, repr=False, compare=False)

    def __repr__(self) -> str:
        """Render the config with the token redacted.

        Deliberately says nothing about the token beyond its presence —
        not its length, not a prefix — so a captured traceback or an
        agent transcript never narrows the search space for the secret.
        """
        marker = "'***'" if self.token else "''"
        # The URL too, against this object's own token: a site address
        # is free to have the token in its path, and a ``repr`` is read
        # where no output boundary stands.
        shown = _quotable(self.url, secrets=(self.token,))
        return (
            f"MoodleConfig(url={shown!r}, token={marker}, "
            f"userid={self.userid!r})"
        )

    def __post_init__(self):
        # Arm the output-boundary redactor from the one place every token
        # arrives, whatever its source (argument, environment, or file).
        # Doing it here rather than at each boundary means a token can
        # never be in use without also being redactable.
        #
        # First, ahead of the URL check: a URL that fails validation is
        # quoted back in the error, and the mistake that puts a token
        # there — pasted into the wrong prompt, or written into the URL as
        # user-info — is exactly the one that error then reports. The
        # token has to be redactable before anything can raise.
        remember_secret(self.token)
        if self.url:
            # Frozen dataclass: normalise in place so every consumer keyed
            # on this string (cache rows, sync history, the download-origin
            # check) sees one canonical spelling of the site.
            object.__setattr__(self, "url", canonical_moodle_url(self.url))

    @classmethod
    def load(
        cls,
        *,
        url: str | None = None,
        token: str | None = None,
        userid: int | None = None,
        creds_path: str | Path | None = None,
    ) -> MoodleConfig:
        """Build config from explicit args > env vars > creds file."""
        env_url = os.environ.get("WORSAGA_URL", "")
        env_token = os.environ.get("WORSAGA_TOKEN", "")
        env_userid = os.environ.get("WORSAGA_USERID", "")

        resolved_url = url or env_url
        resolved_token = token or env_token
        # Registered the moment it is known, here and again below when it
        # comes from the file. ``__post_init__`` registers it too, but
        # this method can fail before an object is ever built, and what
        # it fails on is the other fields of the same configuration —
        # which is where a token pasted into the wrong one ends up.
        remember_secret(resolved_token)
        resolved_userid = userid
        # Neither user-id failure below repeats the value it could not
        # read, or leaves the conversion's own error — which quotes it —
        # attached to the one raised instead.
        if resolved_userid is None and env_userid:
            try:
                resolved_userid = int(env_userid)
            except ValueError:
                resolved_userid = None
            if resolved_userid is None:
                raise ValueError(
                    "WORSAGA_USERID must be a whole number: the numeric "
                    "Moodle user id. The value it holds is not repeated "
                    "here."
                )

        need_file_url = not resolved_url
        need_file_token = not resolved_token
        need_file_userid = resolved_userid is None
        # Whether a token kept in the credential store is still unread,
        # and so unknown to the redactor; None until the config file has
        # been looked at.
        store_unread: bool | None = None
        if need_file_url or need_file_token or need_file_userid:
            path = _find_config_file(creds_path)
            store_unread = False
            if path is not None:
                try:
                    creds = _load_config_file(path)
                    if not isinstance(creds, dict):
                        raise ValueError("credentials file must contain a JSON object")
                except (OSError, json.JSONDecodeError, ValueError):
                    if need_file_url or need_file_token:
                        raise
                    creds = {}

                store_unread = points_to_store(creds)
                # Whether or not it is the token this run uses: one that
                # WORSAGA_TOKEN shadows is no less a secret, and an
                # address refused below may be where it was pasted.
                remember_secret(creds.get("token"))
                if need_file_url:
                    resolved_url = creds.get("url", "")
                    if resolved_url is not None and not isinstance(resolved_url, str):
                        # A number or a list is no address, and every
                        # caller expects a refusal it can report, not a
                        # failure halfway through reading one.
                        raise ValueError(_BAD_FILE_URL)
                if need_file_token:
                    file_token = creds.get("token", "")
                    if file_token is not None and not isinstance(file_token, str):
                        # A list or a number holding the token is neither
                        # registered nor judged as a stored token below,
                        # and would still be sent: refused before any of
                        # it, whatever site it is paired with.
                        raise ValueError(_BAD_FILE_TOKEN)
                    if not need_file_url:
                        # Before the store is asked: a token that is not
                        # for this site is not even read.
                        _refuse_another_site(
                            resolved_url, creds, path,
                            from_environment=not url,
                        )
                    resolved_token, from_store = _stored_token(creds, file_token)
                    store_unread = store_unread and not from_store
                if need_file_userid:
                    try:
                        resolved_userid = int(creds.get("userid", 0) or 0)
                    except (TypeError, ValueError):
                        resolved_userid = (
                            None if need_file_url or need_file_token else 0
                        )
                    if resolved_userid is None:
                        raise ValueError(_BAD_FILE_USERID)

        if not resolved_url:
            raise ValueError(
                "Moodle URL not configured. Set WORSAGA_URL env var, "
                "pass url= to MoodleConfig.load(), or provide a creds file.\n"
                "Run 'worsaga setup' for guided configuration."
            )
        if not resolved_token:
            raise ValueError(
                "Moodle token not configured. Set WORSAGA_TOKEN env var, "
                "pass token= to MoodleConfig.load(), or provide a creds file.\n"
                "Run 'worsaga setup' for guided configuration."
            )
        if not _usable_site(resolved_url):
            # Refused below with the address quoted back, which is safe
            # only once every stored token is one the redactor knows.
            if store_unread is None:
                found = _find_config_file(creds_path)
                store_unread = found is not None and points_to_store(
                    read_config_quietly(found),
                )
            if store_unread:
                _require_site(
                    resolved_url,
                    "The config file's site address" if need_file_url
                    else _site_source(not url),
                )

        return cls(
            url=resolved_url.rstrip("/"),
            token=resolved_token,
            userid=resolved_userid or 0,
            creds_path=str(creds_path) if creds_path else None,
        )

    @staticmethod
    def write_config(
        url: str,
        token: str,
        userid: int = 0,
        path: Path | None = None,
        *,
        token_storage: str = "file",
        notes: list[str] | None = None,
    ) -> Path:
        """Write credentials to a JSON config file. Returns the path written.

        The file is created owner-only (0600) *at open*, written whole,
        and renamed into place, so there is never a moment where a
        readable, half-written, or previously world-readable credentials
        file exists on disk. A destination that is a symbolic link is
        refused rather than followed. See :mod:`worsaga.secureio` for the
        primitive and for what those guarantees mean on Windows, where
        POSIX modes do not apply and the file is given an access list of
        its own instead.

        *token_storage* says where the token goes. ``"file"`` (the
        default) puts it in the file. ``"keyring"`` puts it in the
        operating system's credential store under this site and user id,
        checks that it reads back, and only then writes the file, which
        then holds the site address, the user id, a note that the token
        is in the store and the name of the entry it is in. The
        destination is checked before the store is touched; if the store
        refuses, nothing is written and
        :class:`worsaga.credstore.CredentialStoreError` says why, and if
        the file then cannot be written, or the write is interrupted
        before the file is in place, the store is put back the way it
        was. A file that already says exactly what would be written (the
        same site and account, set up again) is not rewritten. Lines
        worth telling the user are appended to *notes*.

        The user id is made a whole number first (``"42"`` is 42), and a
        site address that holds the token itself is refused.
        """
        if token_storage not in TOKEN_STORAGE_CHOICES:
            raise ValueError(
                f"token_storage must be one of {', '.join(TOKEN_STORAGE_CHOICES)}"
            )
        # Registered before the URL is judged, for the reason
        # ``__post_init__`` gives: the refusal quotes the URL it was given.
        remember_secret(token)
        refuse_token_in_url(url, token)
        canonical_url = canonical_moodle_url(url)
        userid = whole_userid(userid)
        dest = Path(path or DEFAULT_CONFIG_PATH)
        if token_storage != KEYRING:
            payload = {"url": canonical_url, "token": token, "userid": userid}
            return write_private_file(dest, json.dumps(payload, indent=2) + "\n")
        prepare_private_destination(dest)
        service, username = credstore.entry_name(canonical_url, userid)
        payload = {
            "url": canonical_url,
            "userid": userid,
            TOKEN_STORE_FIELD: KEYRING,
            TOKEN_ENTRY_FIELD: {"service": service, "username": username},
        }
        # Made before the store is touched, so that nothing between the
        # store's write and the file's can fail without being undone.
        text = json.dumps(payload, indent=2) + "\n"
        # The same site and account set up again, with another token,
        # makes the same file. It is left as it is: rewriting it changes
        # nothing, and a rewrite that failed would find the file already
        # saying all it should and could not tell that from success.
        unchanged = _holds_text(dest, text)
        saved = credstore.save_token(service, username, token)
        if unchanged:
            if notes is not None:
                notes.extend(saved.notes)
            return dest
        failure = None
        try:
            written = write_private_file(dest, text)
        except BaseException as exc:
            # An interruption (Ctrl+C) as much as a refused write, unless
            # the file was already in place: it names the entry then.
            if _holds_text(dest, text):
                raise
            failure = exc
        if failure is not None:
            # A token in the store that no config file names is one no
            # command finds again: take it back out.
            undone = None
            try:
                credstore.undo_save(saved, token)
            except credstore.CredentialStoreError as exc:
                undone = str(exc)
            if undone is not None and isinstance(failure, Exception):
                raise OSError(
                    f"{dest} could not be written ({failure}), and the token "
                    f"just stored in {saved.backend} as '{service}' for "
                    f"'{username}' could not be taken back out: {undone}"
                )
            if undone is not None:
                _warn_interrupted(
                    f"the token just stored in {saved.backend} as "
                    f"'{service}' for '{username}' could not be taken back "
                    f"out: {undone}"
                )
            raise failure
        if notes is not None:
            notes.extend(saved.notes)
        return written


def _holds_text(path: Path, text: str) -> bool:
    """Whether *path* now holds exactly *text*: a write that went through."""
    try:
        return path.read_bytes() == text.encode("utf-8")
    except OSError:
        return False


def _warn_interrupted(problem: str) -> None:
    """Say on stderr what an interrupted write left behind.

    The interruption itself goes on up, and a handler that reports one
    says nothing about the credential store.
    """
    _warn(
        f"Warning: interrupted before the config file was written, and "
        f"{problem}",
    )


def remove_stored_token(
    path: Path | None = None, *, forget_store: bool = False,
) -> bool:
    """Take the token out of Worsaga's own config file. True if one went.

    The file is rewritten whole, without its ``token`` entry, through
    :func:`worsaga.secureio.write_private_file`: owner-only from the
    first byte and renamed into place, so there is never a moment where
    the file is half-written or holds anything but the old content or
    the new. The site address and user id stay, which is what lets a
    later ``worsaga setup`` or ``worsaga purge`` still know which site
    and account this machine was set up for.

    *forget_store* also drops the note that the token is in the
    credential store, and the name of the entry it was in, for a caller
    that has just removed it from there. Without it both stay, so a
    token the store still holds can be found again.

    A file this cannot rewrite is **left exactly as it is**. One that
    does not parse as a JSON object raises ``ValueError``, since there is
    no saying where in it the token is; one that is a symbolic link, or
    not a regular file at all, raises :class:`SecureWriteError` as the
    writer itself would. Deleting such a file instead would take the site
    address and user id with it, and deleting a link would leave the file
    it points at, token and all, while reporting the token gone.

    This removes the copy on this machine and nothing else. The old
    bytes are not overwritten in place, and the token goes on working on
    the server until it is revoked there; see ``worsaga logout``.

    Missing file, or no token in it: ``False``, and nothing is written.
    An ``OSError`` (a file that cannot be read, a destination that is a
    link, a rename the system refused) propagates, because a token that
    could not be removed must not be reported as removed.
    """
    dest = Path(path or DEFAULT_CONFIG_PATH)
    try:
        info = os.lstat(dest)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise SecureWriteError(
            f"{dest} is a symbolic link or not a regular file, so the token "
            "was not taken out of it and nothing was deleted"
        )
    try:
        stored = _load_config_file(dest)
    except FileNotFoundError:
        return False
    except ValueError:
        stored = None
    if not isinstance(stored, dict):
        raise ValueError(
            f"{dest} could not be read as a JSON object, so the token could "
            "not be taken out of it on its own; the file was left as it is"
        )
    token = stored.get("token")
    store_fields = {TOKEN_STORE_FIELD, TOKEN_ENTRY_FIELD}
    dropped = {"token", *store_fields} if forget_store else {"token"}
    if not token and not (forget_store and store_fields & set(stored)):
        return False
    # Before anything can raise: an error below names the file, and the
    # token must already be something the output boundary strikes out.
    remember_secret(token if isinstance(token, str) else None)
    kept = {key: value for key, value in stored.items() if key not in dropped}
    write_private_file(dest, json.dumps(kept, indent=2) + "\n")
    return bool(token)


def read_config_quietly(path: str | Path | None = None) -> dict | None:
    """Return a config file's contents, or None if it has none to give.

    A token the file holds is registered with the redactor, whatever the
    caller wanted the file for.
    """
    try:
        loaded = _load_config_file(Path(path or DEFAULT_CONFIG_PATH))
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    remember_secret(loaded.get("token"))
    return loaded


class FeedbackKeyError(ValueError):
    """The key the cache's feedback digests are made with could not be had.

    A :class:`ValueError` like every other configuration problem, so the
    sync reports it as a warning for the grades it could not compare
    rather than as a crash. The message never carries the key.
    """


def _key_config_path() -> Path:
    """Worsaga's own config file, which decides where the feedback key is.

    The one place the key's home is worked out from, read from the module
    at call time, so that wherever the config file is redirected (the
    test suite puts it in each test's own directory) the key goes too.
    """
    return Path(DEFAULT_CONFIG_PATH)


def feedback_key_path() -> Path:
    """The file the feedback key is kept in when it is not in the store.

    Beside Worsaga's own config file. ``WORSAGA_CREDS_PATH`` does not move
    it: that variable makes Worsaga *read* another credentials file, and
    the key is not a credential of any one of them but of this
    installation.
    """
    return _key_config_path().with_name(FEEDBACK_KEY_FILE)


def feedback_key_lock_path(key_path: Path | None = None) -> Path:
    """The lock held while the feedback key file is made or replaced.

    Beside the key file (*key_path*, :func:`feedback_key_path` when
    omitted), so wherever that goes, this goes too. It holds a process
    id, a time and a random ownership token, never the key, and is gone
    again once the write is over.
    """
    path = feedback_key_path() if key_path is None else Path(key_path)
    return path.with_name(f"{path.name}.lock")


def feedback_key_entry(stored: dict | None) -> tuple[str, str] | None:
    """The credential-store entry the feedback key is in, or None for the file.

    *stored* is Worsaga's own config file. The key goes where that file
    keeps the token: when the token is in the store, the key is too, in
    the entry named after the token's (:func:`worsaga.credstore.
    key_entry_name`), so a disk that holds no token holds no key either.
    A file that names no entry it could be found by keeps the key in the
    file instead, as it keeps its token nowhere a run could find.
    """
    if not points_to_store(stored):
        return None
    try:
        return credstore.key_entry_name(*token_entry(stored))
    except ValueError:
        return None


def describe_feedback_key() -> dict:
    """Say where the feedback key is kept, reading no secret and no store.

    ``kept_in`` is ``credential_store`` or ``file``; ``path`` is the key
    file (where the key is, or where a key moved into the store was), and
    ``entry`` the store entry when that is where it is.
    """
    entry = feedback_key_entry(read_config_quietly(_key_config_path()))
    return {
        "kept_in": "file" if entry is None else "credential_store",
        "path": str(feedback_key_path()),
        "entry": (
            None if entry is None
            else {"service": entry[0], "username": entry[1]}
        ),
    }


def _read_key_file(path: Path) -> str | None:
    """Return the key file's text, None when there is none; registered first."""
    failure = None
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        failure = getattr(exc, "strerror", None) or type(exc).__name__
    if failure is not None:
        raise FeedbackKeyError(
            f"the feedback key in {path} could not be read ({failure})"
        )
    remember_secret(text.strip())
    return text


#: How long a feedback-key lock may sit before it is taken for one left by
#: a process that stopped, where whether that process still runs cannot
#: be asked (Windows; elsewhere a stopped holder's lock goes at once).
#: Writing the key takes milliseconds.
_KEY_LOCK_TTL_SECONDS = 60

#: How often, and how far apart, a sync asks for that lock before it
#: makes no key on this run: about two seconds in all.
_KEY_LOCK_ATTEMPTS = 200
_KEY_LOCK_RETRY_SECONDS = 0.01


@contextlib.contextmanager
def _key_file_lock(path: Path) -> Iterator[None]:
    """Hold the lock under which the key file at *path* is made or replaced.

    Raises :class:`FeedbackKeyError`, with nothing written, when another
    process holds it through every attempt or it cannot be made at all:
    writing without it is how two processes end up with two keys.
    """
    # Imported here: the lock module is only needed by a writer.
    from worsaga.synclock import SKIPPED_UNAVAILABLE, SyncLock

    where = feedback_key_lock_path(path)
    lock = SyncLock(
        "worsaga-feedback-key", path, path=where,
        ttl_seconds=_KEY_LOCK_TTL_SECONDS, required=True,
    )
    taken = False
    for attempt in range(_KEY_LOCK_ATTEMPTS):
        try:
            taken = lock.acquire()
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            raise FeedbackKeyError(
                f"the lock {where} could not be taken ({reason}), so no "
                "feedback key was made"
            ) from None
        if taken or lock.skipped_reason == SKIPPED_UNAVAILABLE:
            break
        if attempt < _KEY_LOCK_ATTEMPTS - 1:
            time.sleep(_KEY_LOCK_RETRY_SECONDS)
    if not taken:
        if lock.skipped_reason == SKIPPED_UNAVAILABLE:
            raise FeedbackKeyError(
                f"the lock {where} could not be made, so no feedback key was "
                "made"
            )
        raise FeedbackKeyError(
            f"another Worsaga process holds {where} while it writes the "
            "feedback key, so this run made none; the next sync tries again. "
            "A lock left by a process that has stopped is cleared within a "
            "minute"
        )
    try:
        yield
    finally:
        lock.release()


def _file_feedback_key(path: Path, *, create: bool) -> bytes | None:
    """Return the key kept in *path*, making one there if it holds none.

    Without *create*, None instead of making one.

    The installation has one key, and two first syncs (of two sites, say,
    which hold no lock in common) can both find none, or both find the
    same damaged one. Each makes its key under a lock and looks again
    first, so the second finds the first one's key and uses it. The key
    is written whole under a name of its own beside *path* and then put
    in place (:func:`write_private_file`): a reader, which takes no lock,
    sees the old file or the new one, and a process that stops part-way
    leaves that one name, which logout finds.
    """
    key = parse_feedback_key(_read_key_file(path))
    if key is not None or not create:
        return key
    with _key_file_lock(path):
        key = parse_feedback_key(_read_key_file(path))
        if key is not None:
            return key
        # Missing or damaged. A damaged key is as good as a lost one, and
        # is replaced the same way: at the cost of one round of reports.
        fresh = new_feedback_key()
        remember_secret(fresh)
        failure = None
        try:
            write_private_file(path, fresh + "\n")
        except OSError as exc:
            failure = getattr(exc, "strerror", None) or str(exc)
        if failure is not None:
            raise FeedbackKeyError(
                f"a feedback key could not be written to {path} ({failure})"
            )
        key = parse_feedback_key(_read_key_file(path))
    if key is None:
        raise FeedbackKeyError(
            f"the feedback key written to {path} did not read back"
        )
    return key


def _store_feedback_key(
    entry: tuple[str, str], path: Path, *, create: bool,
) -> bytes | None:
    """Return the key kept in the store entry, putting one there if needed.

    A key still in the file — kept there before the token moved into the
    store — moves with it rather than being replaced, so moving the token
    costs no round of reports; the file copy is removed once the store
    holds it, and on every later look while it lingers, as long as it is
    a key file (:func:`_is_key_file`). Without *create*
    nothing is written, moved or removed: the store's key, else the
    file's, else None.
    """
    service, user = entry
    failure = None
    held = None
    try:
        held = credstore.read_token(service, user, what=FEEDBACK_KEY_WHAT)
    except credstore.CredentialStoreError as exc:
        failure = str(exc)
    if failure is not None:
        raise FeedbackKeyError(
            "the feedback key could not be read from the operating "
            f"system's credential store: {failure}"
        )
    key = parse_feedback_key(held)
    if not create:
        return key if key is not None else parse_feedback_key(_read_key_file(path))
    if key is None:
        text = _read_key_file(path)
        moving = text.strip() if parse_feedback_key(text) is not None else None
        value = moving or new_feedback_key()
        remember_secret(value)
        # Asked again under the lock the key file is written under, and
        # read back after: two first syncs (of two sites, which hold no
        # lock in common otherwise) can both have found none above, and
        # the store has no "only if absent" to settle which one writes.
        with _key_file_lock(path):
            try:
                landed = parse_feedback_key(
                    credstore.read_token(service, user, what=FEEDBACK_KEY_WHAT)
                )
                if landed is None:
                    credstore.save_token(
                        service, user, value, what=FEEDBACK_KEY_WHAT,
                    )
                    landed = parse_feedback_key(
                        credstore.read_token(service, user, what=FEEDBACK_KEY_WHAT)
                    )
            except credstore.CredentialStoreError as exc:
                failure = str(exc)
        if failure is not None:
            raise FeedbackKeyError(
                "the feedback key could not be kept in the operating "
                f"system's credential store: {failure}"
            )
        if landed is None:
            raise FeedbackKeyError(
                "the feedback key kept in the operating system's credential "
                "store did not read back"
            )
        key = landed
    if _is_key_file(path):
        try:
            path.unlink()
        except OSError:
            # Not removable now: the store's copy is the one used either
            # way, and this is tried again on the next look.
            pass
    return key


#: More than a key file ever holds: the key's hex and a line ending.
_KEY_FILE_MAX_BYTES = 1024


def _is_key_file(path: Path) -> bool:
    """Whether *path* is a regular file holding a feedback key, and only that.

    Asked before the file a key moved out of is deleted. Overrides can
    make this name another location's file (``WORSAGA_CACHE_PATH`` naming
    ``feedback.key`` beside the config file, say), and that file is not
    the key's, whatever it is called: a link, a directory, or anything
    that does not read as a key is left where it is. Nothing there, which
    is the ordinary case, is not a key file either.
    """
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _KEY_FILE_MAX_BYTES:
            return False
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return False
    if parse_feedback_key(text) is None:
        return False
    remember_secret(text.strip())
    return True


def load_feedback_key(
    *, create: bool = True, creds_path: str | Path | None = None,
) -> bytes | None:
    """Return this installation's feedback key, making it the first time.

    The key turns the digest of each grade's feedback text stored in the
    sync cache into an HMAC (:mod:`worsaga.grademeta`), so that someone
    who can read the cache cannot confirm a guess at what an instructor
    wrote. It is kept with the configuration, never in the cache
    (:func:`feedback_key_entry`), and registered with the output
    redactor whenever it is read or made.

    Only a writer makes one. A sync passes *create* (the default), and
    is the one thing that may put a key in the configuration directory
    or the credential store; anything that only opens the cache passes
    ``create=False`` and gets None when there is no key yet, with
    nothing written, moved or removed.

    One key per installation, not per account. Several accounts' rows can
    share one cache, and each account's commands run as the same user
    who can read every one of those rows, and the key, directly: a key
    per account would separate nothing that reader cannot already reach.

    Losing it (the file deleted, the store entry gone, another machine)
    costs one round of "updated" reports for the grades that have
    feedback, the first sync after a new key is made, and nothing else.
    Raises :class:`FeedbackKeyError` when the key can be neither read
    nor made — a credential store that cannot be reached, a key file
    that cannot be read or written — so a sync can say so rather than
    make a key it would have to discard. So it does for a config file
    that is there and cannot be read, since that file says which of the
    two places the key is in, and for a key file whose name overrides
    have made another location's file, which is not replaced or written.
    *creds_path* is the credentials file the run was told to read
    (:attr:`MoodleConfig.creds_path`): one of those overrides, which
    nothing else here can see.
    """
    owned = _key_config_path()
    try:
        stored = _load_config_file(owned)
    except FileNotFoundError:
        stored = None
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        raise FeedbackKeyError(
            f"the config file {owned} could not be read ({reason}), so "
            "whether the feedback key is in the credential store or beside "
            "it is not known"
        ) from None
    if stored is not None and not isinstance(stored, dict):
        raise FeedbackKeyError(
            f"the config file {owned} does not hold a JSON object, so whether "
            "the feedback key is in the credential store or beside it is "
            "not known"
        )
    entry = feedback_key_entry(stored)
    path = feedback_key_path()
    if create:
        # Wherever the key is kept, making it takes the lock beside the
        # key file, and may write that file.
        _refuse_a_shared_key_file(creds_path)
    if entry is None:
        return _file_feedback_key(path, create=create)
    return _store_feedback_key(entry, path, create=create)


def _refuse_a_shared_key_file(creds_path: str | Path | None = None) -> None:
    """Raise if the key file's name, or its lock's, is another location's file.

    ``--creds-path`` or ``WORSAGA_CREDS_PATH`` naming ``feedback.key``
    beside the config file, or a store moved there: a key written to that
    name would replace the credentials file, or the store, as a damaged
    key. Naming ``feedback.key.lock``, the lock taken while the key is
    made, in the file or in the credential store, would have that file
    taken for a lock. *creds_path* is the one named on the command line,
    which takes the variable's place exactly as it does when the file is
    read.
    """
    # Imported here: the inventory of every location imports this module.
    from worsaga.purge import _colliding_targets

    try:
        clash = _colliding_targets(creds_path).get("feedback_key")
    except (OSError, ValueError):
        clash = None
    if clash is not None:
        raise FeedbackKeyError(clash)


def _store_failure(status: credstore.StoreStatus) -> str:
    """Say why the store cannot be used, and for a missing one, the cure."""
    if status.state == credstore.NOT_INSTALLED:
        return f"{status.reason}. To use one, {credstore.INSTALL_HINT}"
    return status.reason


def move_token_to_store(path: Path | None = None) -> dict:
    """Move the token from Worsaga's own config file into the credential store.

    Opt-in (``worsaga setup --move-to-keyring``), and ordered so that the user
    is never without a copy: the token is written to the store and read
    back first, and only then is the file rewritten without it — with the
    same owner-only atomic rewrite as every other write of that file —
    and with a note that the token is in the store. Nothing is sent to
    Moodle.

    Returns ``{"moved", "path", "backend", "service", "username",
    "notes"}``; ``moved`` is False (and ``already`` True) for a file whose
    token is already in the store, which is said only once the store has
    given that token back. Raises ``ValueError`` (a
    :class:`~worsaga.credstore.CredentialStoreError` among them) when
    there is nothing to move or nowhere to move it — a store set to
    forget its entries at sign-out among them — with the file untouched,
    and ``OSError`` when the file could not be rewritten: the store is
    then put back the way it was, and the error says if it could not be.
    An interruption (Ctrl+C) before the rewritten file is in place puts
    the store back the same way and then goes on up.
    """
    dest = Path(path or DEFAULT_CONFIG_PATH)
    if not dest.is_file():
        raise ValueError(
            f"There is no config file at {dest} to move a token from. Run "
            "'worsaga setup' first."
        )
    stored = read_config_quietly(dest)
    if stored is None:
        raise ValueError(
            f"{dest} is not a config file Worsaga can read, so nothing was "
            "moved. Run 'worsaga setup' again."
        )
    token = stored.get("token")
    status = credstore.status()
    result: dict = {
        "moved": False,
        "path": str(dest),
        "backend": status.backend,
        "service": "",
        "username": "",
        "notes": [],
    }
    if not isinstance(token, str) or not token.strip():
        if points_to_store(stored):
            return _already_moved(dest, stored, status, result)
        raise ValueError(f"There is no token in {dest} to move.")
    remember_secret(token)
    refuse_token_in_url(stored.get("url"), token)
    left = fields_holding_token(stored, [token])
    if left:
        raise ValueError(
            f"The config file also holds the token in {described_fields(left)}, "
            "and moving it would leave that copy in plain text, so nothing was "
            "moved. Take the token out of there yourself, then run 'worsaga "
            "setup --move-to-keyring' again."
        )
    service, user = _entry_to_read(stored)
    result["service"], result["username"] = service, user
    if not status.ready:
        raise credstore.CredentialStoreError(
            f"The token was left in {dest}: {_store_failure(status)}."
        )
    if status.persistence == credstore.SESSION:
        raise credstore.CredentialStoreError(
            f"The token was left in {dest}: {status.persistence_note()} "
            "Moving it there would lose it at sign-out."
        )
    in_store = credstore.read_token(service, user)
    if in_store is not None and in_store != token and points_to_store(stored):
        raise ValueError(
            f"{status.backend} already holds a different token for this "
            "site and account, and that is the one in use; the copy in "
            f"{dest} is ignored. Nothing was moved. To keep the one in use, "
            f"delete the \"token\" entry from {dest} yourself; to replace "
            "both, run 'worsaga setup' again."
        )
    prepare_private_destination(dest)
    kept = {key: value for key, value in stored.items() if key != "token"}
    kept[TOKEN_STORE_FIELD] = KEYRING
    kept[TOKEN_ENTRY_FIELD] = {"service": service, "username": user}
    # Made before the store is touched, so that nothing between the
    # store's write and the file's can fail without being undone.
    text = json.dumps(kept, indent=2) + "\n"
    saved = credstore.save_token(service, user, token)
    failure = None
    interrupted = None
    try:
        write_private_file(dest, text)
    except BaseException as exc:
        # An interruption (Ctrl+C) is put back like any failure, unless
        # the file without the token is already in place, when the
        # store's copy is the only one there is.
        if _holds_text(dest, text):
            raise
        if isinstance(exc, Exception):
            failure = str(exc)
        else:
            interrupted = exc
    if interrupted is not None:
        undone = None
        try:
            credstore.undo_save(saved, token)
        except credstore.CredentialStoreError as exc:
            undone = str(exc)
        if undone is not None:
            _warn_interrupted(
                f"the token is in both {status.backend} and {dest}: {undone}"
            )
        raise interrupted
    if failure is not None:
        undone = None
        try:
            credstore.undo_save(saved, token)
        except credstore.CredentialStoreError as exc:
            undone = str(exc)
        if undone is None:
            raise OSError(
                f"{dest} could not be rewritten without the token "
                f"({failure}), so it was taken back out of {status.backend}: "
                "nothing was moved, and the token is still in the file."
            )
        raise OSError(
            f"The token is now in {status.backend}, but {dest} could not be "
            f"rewritten without it ({failure}), and {undone}, so both hold "
            "the same token. Run 'worsaga setup --move-to-keyring' again to "
            "finish."
        )
    result["moved"] = True
    result["notes"] = list(saved.notes)
    return result


def _already_moved(
    dest: Path, stored: dict, status: credstore.StoreStatus, result: dict,
) -> dict:
    """The answer for a file that holds no token and points to the store.

    "Already moved" only once a usable store has given a token back from
    the entry the file names, and only when that entry is the one for
    the site and account the file names now: a marker alone says where
    the token was put, not that it is still there, and an entry recorded
    before the site was edited holds another site's token.
    """
    service, user = _entry_to_read(stored)
    result.update(service=service, username=user)
    if not status.ready:
        raise credstore.CredentialStoreError(
            f"{dest} says the token is in the operating system's credential "
            f"store, which cannot be used here: {_store_failure(status)}."
        )
    held = credstore.read_token(service, user)
    if not held:
        raise ValueError(
            f"{dest} says the token is in {status.backend} as '{service}' for "
            f"'{user}', but there is no token there, so there is nothing to "
            "move. Run 'worsaga setup' again to store one."
        )
    # No "token" field is not the same as no token: a copy in another
    # field is the plain-text copy the move was for, and the answer below
    # says the file holds none.
    left = fields_holding_token(stored, [held])
    if left:
        raise ValueError(
            f"The token is in {status.backend}, but the config file also "
            f"holds it in {described_fields(left)}, in plain text. Nothing was "
            "changed. Take the token out of there yourself, then run "
            "'worsaga setup --move-to-keyring' again."
        )
    result["already"] = True
    return result


def tidy_store_entries(
    previous: dict | None,
    *,
    url: str,
    userid: int,
    token_storage: str,
) -> list[str]:
    """Remove the store entries a newly written configuration left behind.

    Called by ``setup`` once the new configuration is safely written.
    Re-running setup has always replaced the stored token, and with the
    credential store involved there can be a copy the new file no longer
    points at: the previous configuration's entry, when it was for
    another site or account, and this site and account's own entry when
    the token has just been put in the file instead. Each is removed, so
    no token is left where no command will find it again. An entry that
    is the one just written — compared by name, user id made a number
    and letter case ignored, as Windows Credential Manager compares them
    — is never among them. Returns one line per thing worth telling the
    user; never raises.
    """
    site = canonical_moodle_url(url)
    written = credstore.entry_name(site, whole_userid(userid))
    candidates: list[tuple[str, str]] = []
    pointed = points_to_store(previous)
    if pointed:
        try:
            old = token_entry(previous)
        except ValueError:
            old = None
        if old is not None and (
            token_storage == "file" or not credstore.same_entry(old, written)
        ):
            candidates.append(old)
    if token_storage == "file" and not any(
        credstore.same_entry(entry, written) for entry in candidates
    ):
        candidates.append(written)
    if not candidates:
        return []
    status = credstore.status()
    notes: list[str] = []
    if not status.ready:
        if pointed:
            service, user = candidates[0]
            notes.append(
                "The previous configuration kept its token in the "
                f"credential store as '{service}' for '{user}', which cannot "
                f"be reached here ({status.reason}). Remove that entry with "
                "your system's credential manager."
            )
        return notes
    for entry in candidates:
        service, user = entry
        # The feedback key kept beside it is named after it, so once the
        # token's entry is gone nothing would find the key again. A new
        # one is made the next time one is needed, at the cost of one
        # round of reports for the grades that have feedback.
        key_service, key_user = credstore.key_entry_name(*entry)
        try:
            credstore.delete_token(key_service, key_user, what=FEEDBACK_KEY_WHAT)
        except credstore.CredentialStoreError as exc:
            notes.append(
                f"An earlier feedback key is still in {status.backend} as "
                f"'{key_service}' for '{key_user}' and could not be removed "
                f"({exc}). Remove it with your system's credential manager."
            )
        try:
            removed = credstore.delete_token(*entry)
        except credstore.CredentialStoreError as exc:
            notes.append(
                f"An earlier token is still in {status.backend} as "
                f"'{service}' for '{user}' and could not be removed ({exc}). "
                "Remove it with your system's credential manager."
            )
            continue
        if removed:
            notes.append(
                f"Removed an earlier token from {status.backend} "
                f"('{service}' for '{user}'). It still works on the server "
                "until it is reset there."
            )
    return notes


def _same_file(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _unknown_token(
    *, token: str | None, creds_path: str | Path | None, failure: OSError,
) -> dict:
    """:func:`describe_token`'s answer for a credentials file nobody could read.

    A token given for the run, or in the environment, is still the one
    in use, and is said to be; only what the file holds is unknown.
    """
    named = (
        creds_path or os.environ.get("WORSAGA_CREDS_PATH", "")
        or DEFAULT_CONFIG_PATH
    )
    reason = failure.strerror or str(failure) or type(failure).__name__
    unread = f"the credentials file {named} could not be read ({reason})"
    notes: list[str] = []
    if token:
        in_use, where = "command_line", "given on the command line"
    elif os.environ.get("WORSAGA_TOKEN", ""):
        in_use = "environment"
        where = "taken from the WORSAGA_TOKEN environment variable"
    else:
        in_use, where = "unknown", f"not known: {unread}"
    if in_use != "unknown":
        notes.append(
            f"Whether a token is also stored is not known: {unread}."
        )
    return {
        "in_use": in_use,
        "where": where,
        "config_file": str(named),
        "file_holds_token": None,
        "file_points_to_store": None,
        "credential_store": {
            "state": "", "backend": "", "reason": "", "persistence": "",
            "entry": None, "holds_token": None,
        },
        "copies": [],
        "notes": notes,
    }


def describe_token(
    *,
    token: str | None = None,
    creds_path: str | Path | None = None,
    look: bool = False,
) -> dict:
    """Say where the token a run would use is kept, without showing it.

    For ``worsaga config`` (``look`` false: what the configuration says,
    reading no secret) and ``worsaga doctor`` (``look`` true: the store
    is asked, so a missing entry, or a token kept in two places, is found
    and said). Follows :meth:`MoodleConfig.load`'s order: a token on the
    command line, then ``WORSAGA_TOKEN``, then the config file in use and
    the store it points to.

    Returns ``in_use`` (``command_line``, ``environment``,
    ``credential_store``, ``config_file``, ``credentials_file``, ``none``
    or ``unknown``), ``where`` (a sentence), ``config_file``,
    ``file_holds_token``, ``file_points_to_store``, ``credential_store``
    (the store's state, its entry for this configuration and, when
    looked at, whether it holds a token), ``copies`` (every place a
    stored token is) and ``notes`` (what is worth doing about it). An
    entry the file names that a run would refuse to read (recorded for
    another site or account) is among the copies, and never in use.

    A credentials file that cannot be looked at or opened leaves where
    the token is kept unknown, and that is the answer (``in_use``
    ``unknown``, ``file_holds_token`` ``None``): a file nobody could read
    has not been found to hold no token.
    """
    try:
        path = _find_config_file(creds_path)
        stored = _load_config_file(path) if path is not None else None
    except OSError as exc:
        return _unknown_token(token=token, creds_path=creds_path, failure=exc)
    except ValueError:
        stored = None
    if not isinstance(stored, dict):
        stored = None
    owned = path is not None and _same_file(Path(path), Path(DEFAULT_CONFIG_PATH))
    file_token = (stored or {}).get("token")
    holds = isinstance(file_token, str) and bool(file_token.strip())
    if holds:
        remember_secret(file_token)
    points = points_to_store(stored)
    status = credstore.status() if path is not None else None
    store: dict = status.as_dict() if status is not None else {
        "state": "", "backend": "", "reason": "", "persistence": "",
    }
    store.update(entry=None, holds_token=None)
    notes: list[str] = []
    label = (
        f"the config file {path}" if owned
        else f"your credentials file {path}"
    )

    entry = None
    # An entry the file names that a run would refuse to read: there, and
    # said to be, but not the token in use.
    refused = False
    if stored is not None and (points or (look and holds)):
        try:
            entry = (
                token_entry(stored) if points
                else credstore.entry_name(*file_site_and_userid(stored))
            )
            if points:
                # A recorded entry for another site or account is named,
                # so it can be removed, and said not to be the one used.
                _entry_to_read(stored)
        except ValueError as exc:
            if points:
                notes.append(str(exc))
                refused = entry is not None
    in_store = None
    if entry is not None:
        service, user = entry
        store["entry"] = {"service": service, "username": user}
        if look and status is not None and status.ready:
            try:
                in_store = credstore.read_token(*entry)
                store["holds_token"] = in_store is not None
            except credstore.CredentialStoreError as exc:
                store["error"] = str(exc)
                notes.append(f"The credential store could not be read: {exc}.")

    copies: list[str] = []
    if points and entry is not None and (
        in_store is not None or (not look and status and status.ready)
    ):
        copies.append("credential_store")
    if "credential_store" in copies and status.persistence_note():
        notes.append(status.persistence_note())
    if holds:
        copies.append("config_file" if owned else "credentials_file")

    if token:
        in_use, where = "command_line", "given on the command line"
    elif os.environ.get("WORSAGA_TOKEN", ""):
        in_use = "environment"
        where = "taken from the WORSAGA_TOKEN environment variable"
    elif path is None:
        in_use, where = "none", "not configured: there is no config file"
    elif refused:
        in_use = "none"
        where = (
            f"refused: {label} names an entry in the operating system's "
            "credential store that a run would not use"
        )
    elif "credential_store" in copies:
        in_use = "credential_store"
        entry_text = store["entry"]
        where = (
            f"kept in {status.describe()} as '{entry_text['service']}' for "
            f"'{entry_text['username']}'"
        )
        if not look:
            where += f", as {label} says"
    elif holds:
        in_use = "config_file" if owned else "credentials_file"
        where = f"kept in plain text in {label}"
    elif points:
        in_use = "none"
        where = (
            f"missing: {label} says it is in the operating system's "
            "credential store, and it cannot be had from there"
        )
    else:
        in_use, where = "none", f"not configured: {label} holds no token"

    if points and status is not None and not status.ready:
        notes.append(
            f"{label[:1].upper()}{label[1:]} says the token is in the "
            "operating system's credential store, which cannot be used "
            f"here: {_store_failure(status)}."
            + (" The copy in the file is used instead." if holds else "")
        )
    elif points and look and store["holds_token"] is False:
        notes.append(
            f"{label[:1].upper()}{label[1:]} says the token is in "
            f"{status.backend}, but there is no entry for it there"
            + (", so the copy in the file is used." if holds else
               ". Run 'worsaga setup' again to store one.")
        )
    if points and holds and in_store is not None:
        same = in_store == file_token
        notes.append(
            f"The token is kept in two places: {status.backend} and "
            f"{label}. The credential store's is the one used, and the two "
            + ("are the same; 'worsaga setup --move-to-keyring' removes the copy "
               "in the file." if same else
               "differ. Run 'worsaga setup' again to replace both with one, "
               "or delete the \"token\" entry from the file yourself.")
        )
    elif points and holds and not look and status is not None and status.ready:
        notes.append(
            f"A token is in both {status.backend} and {label}; the credential "
            "store's is the one used. 'worsaga doctor' says whether they "
            "are the same."
        )
    if holds and not points:
        if not owned:
            notes.append(
                f"The token is in plain text in {label}, which Worsaga reads "
                "but never edits."
            )
        elif status is not None and status.ready:
            notes.append(
                "The token is in plain text in the config file. "
                f"{status.backend} is available here: 'worsaga setup "
                "--move-to-keyring' moves the token into it."
            )
        elif status is not None and status.state == credstore.NOT_INSTALLED:
            notes.append(
                "The token is in plain text in the config file. To keep it "
                "in the operating system's credential store instead, "
                f"{credstore.INSTALL_HINT}, then run 'worsaga setup "
                "--move-to-keyring'."
            )
        elif status is not None:
            notes.append(
                "The token is in plain text in the config file, and the "
                f"credential store cannot be used here: {status.reason}."
            )
        if look and owned and in_store is not None:
            notes.append(
                "Another token for this site and account is also in "
                f"{status.backend}, where nothing reads it. 'worsaga setup "
                "--move-to-keyring' replaces it with the one in use; 'worsaga "
                "logout' removes both."
            )
    if in_use in ("command_line", "environment") and copies:
        notes.append(
            "That takes precedence, so the token stored on this machine is "
            "not the one being used."
        )

    return {
        "in_use": in_use,
        "where": where,
        "config_file": str(path) if path is not None else None,
        "file_holds_token": holds,
        "file_points_to_store": points,
        "credential_store": store,
        "copies": copies,
        "notes": notes,
    }


def test_connection(config: MoodleConfig | None = None) -> dict:
    """Verify credentials by calling core_webservice_get_site_info.

    Returns the site info dict on success, raises on failure.
    """
    from worsaga.client import MoodleClient

    client = MoodleClient(config=config or MoodleConfig.load())
    return client.site_info()
