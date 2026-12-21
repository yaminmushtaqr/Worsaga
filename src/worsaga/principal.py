"""Key Worsaga's local stores by the Moodle account that filled them.

The sync cache, the full-text index, and the sync history all live at one
fixed per-user path. Keyed by site alone, that is fine until two Moodle
accounts share one OS account — a student who graduates and re-enrols, a
shared lab login, a personal and a staff token for the same site. Without
a per-account key, the second account's sync silently diffs against the
first account's baseline, and its search hits come back from the first
account's documents.

So every row is keyed by a **scope**: the pair of a canonical origin and
the *verified* principal (the user id the Moodle site itself reports, see
:attr:`worsaga.client.MoodleClient.userid`), written as one string by
:func:`scope_key`. Two accounts on one Moodle then hold two independent
sets of rows in the same file, neither able to see or overwrite the
other's, and switching accounts no longer means rebuilding or purging
anything.

Three rules follow from that, and they are the whole model:

- **Nothing is written outside a principal's scope.** A run that verified
  no identity at all — nothing was fetched, so there is nothing to
  attribute — writes nothing anywhere, not even into an empty store.
  There is no unattributed namespace to put it in.
- **Legacy rows are quarantined, never adopted by whoever logs in next.**
  A store written before this keying holds rows under the bare site key.
  The one-time migration (in each store) adopts those into a principal's
  scope *only* where the store's own recorded stamp says whose they are,
  which is the ordinary single-account upgrade — and, in the search
  index, only for courses no later build has rebuilt in full since (the
  migration may defer itself, and a course that a later run has already
  rebuilt and reconciled must not have its older documents merged back
  in). Anything left is quarantined: ignored by every query, and kept in
  the file until ``worsaga purge --cache --index --quarantined`` (or each
  store's ``purge_unattributable``) removes it; ``worsaga sync`` /
  ``worsaga index`` rebuild what the account needs alongside it.
- **A read needs a scope too.** With a verified principal the scope is
  exact. Without one, an offline read uses the single scope the store
  holds for that origin — the single-account case, which is unchanged —
  and reports nothing when there are several, because guessing which
  account is asking is precisely what this module exists to stop.

The principal is read at the moment of writing, never earlier; see
:func:`known_principal` for why that ordering is the load-bearing part.

**Scope, honestly stated.** This is isolation between *accounts*, not
between OS users. Two Moodle accounts under one OS login no longer see
each other's cached data through Worsaga, but the file is still one file
that the OS user owns and can read with any SQLite client. The OS user
boundary remains the real line, and this module does not pretend
otherwise.

**The offline multi-account read is the known gap.** ``worsaga changes``
and ``worsaga search-text`` promise to make no network request, so in a
fresh process they have no verified identity. With one account on an
origin that costs nothing. With two, neither can be attributed, so both
report nothing rather than showing one account's data to the other. A
command-line read never verifies an identity, so there the remedy is a
store of each account's own (``WORSAGA_CACHE_PATH``,
``WORSAGA_INDEX_PATH``) or removing every account's rows
(``--all-accounts``) and syncing again. In a warmed-up process — the MCP
server after a sync — the identity is already known and the read is
exact.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

#: Metadata key prefix for the stamp. Scope-qualified, so one store file
#: can legitimately hold demo data (a fixed demo principal) next to a
#: real site's data, and so a mismatch is only ever reported for the
#: same scope.
PRINCIPAL_META_PREFIX = "principal_userid:"

#: What joins the two halves of a scope key. ``#`` cannot survive
#: :func:`canonical_origin` (a URL fragment is dropped, and a bare label
#: is cut at the first one), so the separator can never occur in the
#: origin half and the split is unambiguous from the right.
SCOPE_SEPARATOR = "#u"

#: The principal half, matched in full. ``str.isdigit`` was the
#: alternative and it accepts non-ASCII digits, which ``int()`` then
#: converts to a *different* number than the key spells.
_PRINCIPAL_RE = re.compile(r"[0-9]+")

#: Ports that carry no information, so two spellings of one origin do not
#: become two namespaces.
_DEFAULT_PORTS = {"http": "80", "https": "443"}


class PrincipalMismatchError(RuntimeError):
    """Raised when a local store belongs to a different Moodle account."""


def canonical_origin(site: str) -> str:
    """Return the canonical spelling of *site* used as half of a scope key.

    Scheme and host are lowercased, a default port is dropped, and any
    query, fragment, or trailing slash goes — so
    ``https://Moodle.EXAMPLE.EDU``, ``https://moodle.example.edu:443`` and
    ``https://moodle.example.edu/`` are one namespace rather than three.
    Userinfo is dropped with the rest of the authority: a credential must
    never end up in a storage key.

    The **path is kept**. Moodle is very often installed under one
    (``https://example.edu/moodle``), and two installations on one host
    are two different Moodles with two different gradebooks; collapsing
    them to a bare origin would merge them.

    A single terminal dot on the host goes (``moodle.example.edu.`` is the
    fully qualified spelling of ``moodle.example.edu``, not another
    Moodle), and IPv6
    literals are compressed, so ``[2001:db8::1]`` and
    ``[2001:0db8:0000:0000:0000:0000:0000:0001]`` are one namespace.

    **Internationalised hosts are deliberately left alone.** A Unicode
    host and its punycode spelling produce different keys, which splits
    one Moodle into two namespaces for anyone who changes how they type
    it. That is a nuisance, and the direction is safe — splitting orphans
    data behind a key nothing reads, it can never merge two accounts —
    whereas normalising with ``idna`` brings its own equivalences and
    failure modes to a function that must never raise. Not worth it here.

    Total by construction: a value that is not a URL at all — a bare
    label, which is what tests and hand-built keys use — is returned
    stripped, minus anything from the first ``#``, because the scope
    separator must not be able to appear in this half.
    """
    text = str(site or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
        scheme_ok = bool(parts.scheme and parts.netloc)
    except ValueError:
        # ``urlsplit`` itself rejects a malformed bracketed host
        # (``https://[not:an:address]``), and this function is called on
        # keys read back out of the database as well as on configured
        # URLs — so it has to survive whatever is in there. Totality is
        # not decoration: a raise here would come out of an ordinary
        # store read.
        scheme_ok = False
    if not scheme_ok:
        return text.split("#", 1)[0].rstrip("/")
    scheme = parts.scheme.lower()
    try:
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        # A malformed authority (a non-numeric port). Nothing can be
        # canonicalised safely, so keep what was given, minus the parts
        # that would break the key.
        return text.split("#", 1)[0].rstrip("/")
    if ":" in host:  # IPv6 literals lose their brackets to .hostname
        try:
            host = ipaddress.IPv6Address(host).compressed
        except ValueError:
            pass  # a scoped or malformed literal; keep it as written
        host = f"[{host}]"
    elif host.endswith(".") and len(host) > 1:
        host = host[:-1]
    authority = host
    if port is not None and str(port) != _DEFAULT_PORTS.get(scheme, ""):
        authority = f"{host}:{port}"
    return f"{scheme}://{authority}{parts.path.rstrip('/')}"


def scope_key(site: str, principal: int) -> str:
    """Return the storage key for *principal*'s rows on *site*.

    One string rather than two columns on purpose: every store already
    keys its rows by a single site column, so the whole of Worsaga's
    per-account isolation is "write a different value into the column
    that was already there", with no schema change to migrate and no
    query that can forget to filter on the second half.
    """
    return f"{canonical_origin(site)}{SCOPE_SEPARATOR}{int(principal)}"


def scope_principal(key: str) -> int | None:
    """Return the principal a scope key names, or None if it names none.

    ``None`` is what a legacy (site-only) key answers, which is the same
    thing as "these rows are not attributable to an account".
    """
    _, separator, tail = str(key or "").rpartition(SCOPE_SEPARATOR)
    if not separator or not _PRINCIPAL_RE.fullmatch(tail):
        return None
    return int(tail)


def scope_origin(key: str) -> str:
    """Return the origin half of *key* (canonicalised if it is a bare site)."""
    head, separator, tail = str(key or "").rpartition(SCOPE_SEPARATOR)
    if separator and _PRINCIPAL_RE.fullmatch(tail):
        return head
    return canonical_origin(key)


def is_scoped_key(key: str) -> bool:
    """Whether *key* names an (origin, principal) scope rather than a site."""
    return scope_principal(key) is not None


def scopes_for_origin(keys: Iterable[str], site: str) -> list[str]:
    """Return the scope keys among *keys* that belong to *site*, sorted."""
    origin = canonical_origin(site)
    return sorted({
        str(key) for key in keys
        if is_scoped_key(str(key)) and scope_origin(str(key)) == origin
    })


def resolve_read_scope(
    keys: Iterable[str], site: str, principal: int | None,
) -> str | None:
    """Return the scope an offline read of *site* should look in.

    A verified *principal* answers it exactly, and does so even when that
    scope holds nothing — an account with no cached data must see an empty
    result, never somebody else's.

    Without one, the store's own contents decide: exactly one scope for
    this origin is unambiguous and is used, which is every single-account
    installation and therefore the overwhelming majority. Zero or several
    return ``None``, and the caller reports nothing. Picking one of
    several would mean handing one account's history to another on the
    strength of a guess.
    """
    if principal is not None:
        return scope_key(site, principal)
    candidates = scopes_for_origin(keys, site)
    return candidates[0] if len(candidates) == 1 else None


def read_candidates(
    keys: Iterable[str], stamps: Mapping[str, int | None],
) -> set[str]:
    """Return the account scopes an offline read has to choose between.

    Every scope among *keys*, plus the scope each **stamped legacy key**
    is waiting to become. *stamps* maps a key to the user id its account
    stamp names (``None`` for a stamp that names nobody).

    The keying migration may defer itself while the store stays writable.
    In that window one account's rows can still be sitting under the bare
    site key — stamped, not yet moved — when a second account writes a
    fresh scope beside them. Counted by scopes alone that store holds one
    account, so an unattributed read resolves to it and hands the second
    account's rows to whoever asked. The waiting rows cannot be *read*
    until they are moved, but they are evidence of another account, and
    evidence is all an ambiguity needs.

    A legacy key with no stamp contributes nothing: it names nobody, and
    the migration will quarantine it rather than give it to anyone.
    """
    candidates: set[str] = set()
    for key in keys:
        text = str(key)
        if is_scoped_key(text):
            candidates.add(text)
            continue
        owner = stamps.get(text)
        if owner is not None:
            candidates.add(scope_key(text, owner))
    return candidates


def report_quarantine(
    *, groups: int, store_label: str, store_path: str, rebuild: str,
) -> None:
    """Say, in one line, that some legacy rows could not be attributed.

    Deliberately one line and only when there is something to say. This
    fires on the first open after an upgrade, in front of whatever the
    user actually ran, and a paragraph about storage internals there
    would be noise they learn to scroll past.

    *rebuild* is the command that refills the store for this account, and
    it is the whole point of the message. Quarantine is not an edge case:
    a store written before 0.8.2 has rows and no account stamp at all, so
    **everything in it** is quarantined on the first open, and the person
    it happens to sees their search go empty or their change history
    vanish. Telling them the rows are "ignored by every query" without
    telling them how to get their data back is a diagnosis with no
    treatment.
    """
    if groups <= 0:
        return
    logger.warning(
        "Quarantined %d group(s) of older rows in the local %s at %s: they "
        "predate per-account storage and name no Moodle account, so no "
        "account may read them. Nothing was deleted, but this account sees "
        "none of it: run '%s' to rebuild what it needs.",
        groups, store_label, store_path, rebuild,
    )


def report_superseded(
    *, groups: int, store_label: str, store_path: str, rebuild: str,
) -> None:
    """Say that some legacy rows were left alone because they went stale.

    The other half of :func:`report_quarantine`, for rows that *do* name
    an account and still must not be adopted into it.

    The keying migration is allowed to defer itself — a contended write
    rolls back and retries on a later open — while the store stays
    writable. So a run in between can refill the account's scope straight
    from Moodle with the un-migrated rows still sitting beside it, and
    what the migration finds next time is two sets: one current and
    reconciled against the site, one a snapshot from before it. Merging
    them would put back exactly the material the newer run had already
    dropped. Leaving the older set where it is costs a rebuild of whatever
    it held and nothing else — no row is deleted, and nothing reads it —
    which is why the command that does that rebuild is the message.
    """
    if groups <= 0:
        return
    logger.warning(
        "Left %d group(s) of older rows in the local %s at %s where they "
        "are: this account's rows were rebuilt while those were still "
        "waiting to be re-keyed, so they are a stale copy, and merging them "
        "would bring back material the rebuild had already dropped. Nothing "
        "was deleted and nothing reads them: run '%s' if something is "
        "missing.",
        groups, store_label, store_path, rebuild,
    )


def principal_meta_key(scope: str) -> str:
    """Return the metadata key holding the stamp for *scope*."""
    return f"{PRINCIPAL_META_PREFIX}{scope}"


def scope_from_meta_key(key: str) -> str | None:
    """Return the scope a ``principal_userid:`` metadata key stamps.

    The inverse of :func:`principal_meta_key`, and the reason a store's
    idea of "which accounts are in here" cannot come from its data tables
    alone: an account that authenticated and then wrote nothing — a sync
    whose every category failed, an index build with nothing indexable —
    has a stamp and no rows. Left out, it is not a candidate, and a store
    holding two accounts looks like a store holding one, which is exactly
    when an unattributed read must refuse rather than resolve.
    """
    text = str(key or "")
    if not text.startswith(PRINCIPAL_META_PREFIX):
        return None
    return text[len(PRINCIPAL_META_PREFIX):]


def known_principal(client: Any) -> int | None:
    """Return an already-verified user id without making a request.

    This is the *only* way Worsaga obtains a principal, and it is read at
    the moment a store is written rather than earlier. Reading it early
    was a real hole: a transient ``site_info`` failure at the top of a
    sync returned ``None`` while later fetches went on to verify the
    client, so a full set of one account's data could be written into
    another account's store with no stamp to catch it.

    Read at write time the answer is trustworthy in both directions.
    Every authenticated read Worsaga makes injects the user id (the
    course list included), so a fetch that produced data has necessarily
    verified the identity; and ``None`` therefore means nothing was
    fetched at all. The demo client always knows its own. Because no
    request is ever made here, a command that promises to stay offline
    keeps that promise.
    """
    if client is None:
        return None
    try:
        userid = getattr(client, "verified_userid", None)
    except Exception:
        return None
    try:
        return int(userid) if userid else None
    except (TypeError, ValueError):
        return None


def bind_principal(
    *,
    stored: int | None,
    principal: int | None,
    site: str,
    store_label: str,
    store_path: str,
    remedy: str,
    holds_data: bool = False,
) -> int | None:
    """Return the principal to stamp on a write, or ``None`` to leave it.

    Raises :class:`PrincipalMismatchError` when *stored* names a
    different account for *site*. When the store is unstamped it is
    adopted; if it already held data for this key, one notice says so,
    once — the next touch finds the stamp and stays quiet.

    *site* is whatever the caller keys by. The sync cache and the search
    index pass a **scope key** (:func:`scope_key`), so the mismatch branch
    there is a consistency check on a stamp that should always agree with
    the key holding it, and the adoption notice never fires because a
    fresh scope is by definition empty. The auto-sync record, which is a
    single per-machine registration rather than a keyed store, still
    passes a bare site and still uses both branches.
    """
    if principal is None:
        return None
    if stored is None:
        if holds_data:
            logger.warning(
                "The local %s at %s already held data for %s from before "
                "Worsaga bound its stores to an account; it is now bound "
                "to Moodle user id %s.",
                store_label, store_path, site, principal,
            )
        return principal
    if stored != principal:
        raise PrincipalMismatchError(
            _mismatch_message(
                stored=stored,
                principal=principal,
                site=site,
                store_label=store_label,
                store_path=store_path,
                remedy=remedy,
            )
        )
    return None


def assert_principal(
    *,
    stored: int | None,
    principal: int | None,
    site: str,
    store_label: str,
    store_path: str,
    remedy: str,
) -> None:
    """Refuse a read against a store bound to a different account.

    Check-only: an unstamped store is not adopted here, because reads
    stay free of side effects. Adoption happens on the next write.
    """
    if principal is None or stored is None or stored == principal:
        return
    raise PrincipalMismatchError(
        _mismatch_message(
            stored=stored,
            principal=principal,
            site=site,
            store_label=store_label,
            store_path=store_path,
            remedy=remedy,
        )
    )


def _mismatch_message(
    *,
    stored: int,
    principal: int,
    site: str,
    store_label: str,
    store_path: str,
    remedy: str,
) -> str:
    return (
        f"BLOCKED: the local {store_label} at {store_path} holds data for "
        f"{site} collected as Moodle user id {stored}, but this token "
        f"authenticates as user id {principal}. Worsaga will not mix two "
        f"accounts in one local store. {remedy}"
    )


__all__ = [
    "PRINCIPAL_META_PREFIX",
    "SCOPE_SEPARATOR",
    "PrincipalMismatchError",
    "assert_principal",
    "bind_principal",
    "canonical_origin",
    "is_scoped_key",
    "known_principal",
    "principal_meta_key",
    "read_candidates",
    "report_quarantine",
    "report_superseded",
    "resolve_read_scope",
    "scope_from_meta_key",
    "scope_key",
    "scope_origin",
    "scope_principal",
    "scopes_for_origin",
]
