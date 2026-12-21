"""Configuration loading for worsaga.

Resolution order:
1. Explicit constructor arguments
2. Environment variables (WORSAGA_URL, WORSAGA_TOKEN, WORSAGA_USERID)
3. JSON credentials file at WORSAGA_CREDS_PATH (env var) or default path

Default config file location:
- $WORSAGA_CREDS_PATH (if set)
- platformdirs.user_config_dir("worsaga")/config.json  (platform-native)

No secrets are hardcoded.
"""

from __future__ import annotations

import ipaddress
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import platformdirs

from worsaga.redact import redact_server_text, remember_secret
from worsaga.secureio import write_private_file

_APP_NAME = "worsaga"
_PLATFORM_CONFIG_DIR = Path(platformdirs.user_config_dir(_APP_NAME))
_PLATFORM_CONFIG_PATH = _PLATFORM_CONFIG_DIR / "config.json"
DEFAULT_CONFIG_PATH = _PLATFORM_CONFIG_PATH


#: ``(variable, value)`` pairs whose refusal has already been reported.
#: These helpers are called several times per command — ``worsaga config``
#: alone resolves four stores, and a sync resolves two of them per run — so
#: without this one mistyped variable reads like four separate problems.
#: Process-local and keyed by value, so correcting the variable and calling
#: again reports the new mistake.
_reported_overrides: set[tuple[str, str]] = set()


def _forget_override_warnings() -> None:
    """Clear the once-per-process record of reported refusals (tests)."""
    _reported_overrides.clear()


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
        if key not in _reported_overrides:
            _reported_overrides.add(key)
            print(
                f"Warning: {env_name} must be an absolute path "
                f"(got '{raw}'); using the default location instead. "
                "Run 'worsaga config' to see where that is.",
                file=sys.stderr,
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
    """
    try:
        return directory.resolve()
    except OSError:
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
    """Read a JSON config file and return its contents as a dict."""
    with open(path) as f:
        return json.load(f)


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


@dataclass(frozen=True)
class MoodleConfig:
    url: str
    # repr=False plus the explicit __repr__ below: this object is held by
    # every client, so it appears in tracebacks, logging calls, and
    # debugger dumps. None of those may print the token.
    token: str = field(repr=False)
    userid: int = 0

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
        if need_file_url or need_file_token or need_file_userid:
            path = _find_config_file(creds_path)
            if path is not None:
                try:
                    creds = _load_config_file(path)
                    if not isinstance(creds, dict):
                        raise ValueError("credentials file must contain a JSON object")
                except (OSError, json.JSONDecodeError, ValueError):
                    if need_file_url or need_file_token:
                        raise
                    creds = {}

                if need_file_url:
                    resolved_url = creds.get("url", "")
                if need_file_token:
                    resolved_token = creds.get("token", "")
                    remember_secret(resolved_token)
                if need_file_userid:
                    try:
                        resolved_userid = int(creds.get("userid", 0) or 0)
                    except (TypeError, ValueError):
                        resolved_userid = (
                            None if need_file_url or need_file_token else 0
                        )
                    if resolved_userid is None:
                        raise ValueError(
                            "The 'userid' in the credentials file must be "
                            "a whole number: the numeric Moodle user id. "
                            "The value it holds is not repeated here."
                        )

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

        return cls(
            url=resolved_url.rstrip("/"),
            token=resolved_token,
            userid=resolved_userid or 0,
        )

    @staticmethod
    def write_config(
        url: str,
        token: str,
        userid: int = 0,
        path: Path | None = None,
    ) -> Path:
        """Write credentials to a JSON config file. Returns the path written.

        The file is created owner-only (0600) *at open*, written whole,
        and renamed into place, so there is never a moment where a
        readable, half-written, or previously world-readable credentials
        file exists on disk. A destination that is a symbolic link is
        refused rather than followed. See :mod:`worsaga.secureio` for the
        primitive and for what those guarantees mean on Windows, where
        POSIX modes do not apply and the file inherits the profile
        directory's ACLs.
        """
        # Registered before the URL is judged, for the reason
        # ``__post_init__`` gives: the refusal quotes the URL it was given.
        remember_secret(token)
        canonical_url = canonical_moodle_url(url)
        dest = path or DEFAULT_CONFIG_PATH
        payload = {"url": canonical_url, "token": token, "userid": userid}
        return write_private_file(
            dest, json.dumps(payload, indent=2) + "\n",
        )


def remove_stored_token(path: Path | None = None) -> bool:
    """Take the token out of Worsaga's own config file. True if one went.

    The file is rewritten whole, without its ``token`` entry, through
    :func:`worsaga.secureio.write_private_file`: owner-only from the
    first byte and renamed into place, so there is never a moment where
    the file is half-written or holds anything but the old content or
    the new. The site address and user id stay, which is what lets a
    later ``worsaga setup`` or ``worsaga purge`` still know which site
    and account this machine was set up for.

    A file that does not parse as a JSON object is **deleted** instead.
    It cannot be rewritten without its token, because there is no saying
    where in it the token is, and a logout that leaves it there has not
    logged anybody out.

    This removes the copy on this machine and nothing else. The old
    bytes are not overwritten in place, and the token goes on working on
    the server until it is revoked there; see ``worsaga logout``.

    Missing file, or no token in it: ``False``, and nothing is written.
    An ``OSError`` (a file that cannot be read, a destination that is a
    symbolic link, a rename the system refused) propagates, because a
    token that could not be removed must not be reported as removed.
    """
    dest = path or DEFAULT_CONFIG_PATH
    try:
        stored = _load_config_file(dest)
    except FileNotFoundError:
        return False
    except ValueError:
        stored = None
    if not isinstance(stored, dict):
        os.unlink(dest)
        return True
    token = stored.get("token")
    if not token:
        return False
    # Before anything can raise: an error below names the file, and the
    # token must already be something the output boundary strikes out.
    remember_secret(token if isinstance(token, str) else None)
    kept = {key: value for key, value in stored.items() if key != "token"}
    write_private_file(dest, json.dumps(kept, indent=2) + "\n")
    return True


def test_connection(config: MoodleConfig | None = None) -> dict:
    """Verify credentials by calling core_webservice_get_site_info.

    Returns the site info dict on success, raises on failure.
    """
    from worsaga.client import MoodleClient

    client = MoodleClient(config=config or MoodleConfig.load())
    return client.site_info()
