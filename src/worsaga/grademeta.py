"""What the cache keeps about a grade instead of the instructor's words.

Worsaga stores ``feedback_present`` and a truncated ``feedback_hash`` in
place of feedback text, so a feedback-only edit is still a detected grade
change while the words themselves never reach the local database, the
recorded change events, or an agent replaying them.

The hash is **keyed**. A plain digest of the words is an oracle: anyone
who can read the cache file can hash a guess ("Good work", "See me") and
see whether it matches, and can see which grades share the same comment.
So the stored value is an HMAC, under a random key kept with the
configuration and never in the cache (:func:`worsaga.config.
load_feedback_key`). Without the key, the stored value says nothing about
the words; with it, change detection works exactly as before. Demo mode
uses :data:`DEMO_FEEDBACK_KEY`, a fixed public key: its grades are
fabricated, so there is nothing for a key to protect, and it never reads
or writes the real one.

The keyed value is an HMAC of the unkeyed digest earlier versions stored
(:func:`feedback_digest`), not of the words directly. That costs nothing
in secrecy — the inner digest is never stored, and without the key the
outer one reveals nothing about it — and it is what lets a cache written
before the key existed be converted in place, rows and recorded change
events alike, with no feedback text to hand: see
:func:`rekey_grade_row` and :func:`rekey_change_detail`, which the cache
runs once when it is opened. A row no sync will ever fetch again (a
course the user has left) is converted like any other, which a
conversion that waited for the next sync could never do.

Two very different callers have to agree on exactly what all this
means:

- :mod:`worsaga.sync`, which prepares and fingerprints every grade it
  collects, and
- :mod:`worsaga.cache`, which scrubs the rows an *older* Worsaga wrote
  before the swap from text to a digest — the one-time migration that
  runs when a cache built by 0.8.1 or earlier is first opened — and
  then keys every digest written before the key existed.

If those computed the hash or the fingerprint even slightly differently,
a migration would rewrite every row into a shape the next sync does not
recognise and report the whole gradebook as changed. So all of them
derive from this module and none owns a copy.

Nothing here imports the rest of Worsaga: ``sync`` imports ``cache``
already, and a shared definition that either of them owned would be a
cycle waiting to be written.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from typing import Any

#: Hex characters kept from the feedback digest. Sixty-four bits is far
#: more than change detection over one person's gradebook needs.
FEEDBACK_HASH_CHARS = 16

#: Bytes of randomness in a feedback key: 256 bits, from :mod:`secrets`.
FEEDBACK_KEY_BYTES = 32

#: The key demo mode uses. Public, and fixed so that a demo sync run
#: twice still compares its fabricated grades rather than reporting them
#: all again; the real key is never read or written by demo mode.
DEMO_FEEDBACK_KEY = b"worsaga demo mode: fabricated grades, nothing to protect"

#: The grade fields a stored fingerprint covers. ``feedback_hash`` stands
#: in for the instructor's words: a feedback-only edit still changes the
#: fingerprint, but neither the items table nor a change event ever holds
#: the text.
GRADE_FINGERPRINT_FIELDS = (
    "grade_display", "percentage", "status", "feedback_hash",
)

#: Version of the grade fingerprint shape. Bumped to 2 when the swap from
#: feedback text to a digest changed which fields are covered, and to 3
#: when the digest became keyed: in both cases what lets an existing
#: cache be recognised as older, rather than reported as every grade
#: having changed.
GRADE_FINGERPRINT_VERSION = 3

#: The version whose ``feedback_hash`` was the plain digest. Rows the
#: cache has not yet keyed (:func:`rekey_grade_row`) still carry it.
UNKEYED_GRADE_FINGERPRINT_VERSION = 2

#: The fields the fingerprint covered *before* the swap to a digest: the
#: same three stable fields and the feedback text itself. Kept here beside
#: the current list rather than in the migration that reads it, so the
#: shapes are described in one place and none can quietly drift.
LEGACY_GRADE_FINGERPRINT_FIELDS = (
    "grade_display", "percentage", "status", "feedback",
)

#: A whole SHA-256 hex digest, the body of every fingerprint shape.
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")

#: A version tag in front of a digest.
_TAG_RE = re.compile(r"v([0-9]+):")


def fingerprint_digest(payload: dict[str, Any], fields: tuple[str, ...]) -> str:
    """Return a stable hash over the change-relevant fields of *payload*."""
    data = {field: payload.get(field) for field in fields}
    text = json.dumps(data, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def tag_fingerprint(digest: str, version: int) -> str:
    """Return *digest* tagged with its shape *version*.

    Version 1 is the original bare hex digest, written exactly as it was
    so the categories that never changed shape do not all look modified.
    Anything later carries a ``v<n>:`` prefix, which is what lets a stored
    value be recognised as older rather than as different.
    """
    return digest if version <= 1 else f"v{version}:{digest}"


def fingerprint_version(value: Any) -> int | None:
    """Return the shape version of a stored fingerprint, or None.

    1 for a bare 64-character hex digest, ``n`` for one tagged ``v<n>:``
    in front of one, and None for anything else — empty, truncated, or
    not hex — which no version of Worsaga wrote and nothing can be
    reasoned about.
    """
    text = str(value or "")
    if _DIGEST_RE.fullmatch(text):
        return 1
    tag = _TAG_RE.match(text)
    if tag is None or not _DIGEST_RE.fullmatch(text[tag.end():]):
        return None
    return int(tag.group(1))


def new_feedback_key() -> str:
    """Return a fresh feedback key as the hex text it is stored as."""
    return secrets.token_hex(FEEDBACK_KEY_BYTES)


#: A stored key: exactly :data:`FEEDBACK_KEY_BYTES` bytes, as hex.
_KEY_HEX = re.compile(f"[0-9a-fA-F]{{{FEEDBACK_KEY_BYTES * 2}}}")


def parse_feedback_key(text: Any) -> bytes | None:
    """Return the key a stored hex text holds, or None if it holds none.

    Only exactly :data:`FEEDBACK_KEY_BYTES` bytes of hex count: anything
    else is a damaged or foreign value, and keying digests with it would
    make them no better than the unkeyed ones it was meant to replace.
    """
    value = str(text or "").strip()
    # Hex digits and nothing else: fromhex() reads past spaces, so a
    # length check alone let a value of a few bytes through.
    if not _KEY_HEX.fullmatch(value):
        return None
    return bytes.fromhex(value)


def feedback_digest(feedback: Any) -> str:
    """Return the plain digest of one grade item's feedback text.

    Empty for no feedback, otherwise the leading
    :data:`FEEDBACK_HASH_CHARS` of its SHA-256. Never stored on its own
    any more: it is the input :func:`feedback_hash` keys, and the value
    Worsaga stored before there was a key, which the cache's conversion
    keys in place.

    Total over every string, which strict UTF-8 is not: JSON decodes an
    escaped lone surrogate into a ``str`` that cannot be encoded, and a
    hash that raised on one would abort whatever was hashing — a sync, or
    the migration that scrubs stored feedback, which then retried and
    failed on every open. ``surrogatepass`` encodes those code points
    instead of refusing them, and is byte-for-byte strict UTF-8 for every
    string that has none, so no stored digest changes.
    """
    text = str(feedback or "")
    if not text:
        return ""
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
    return digest[:FEEDBACK_HASH_CHARS]


def key_digest(key: bytes, digest: str) -> str:
    """Return *digest* keyed with *key*: an HMAC-SHA256, truncated.

    Empty stays empty — "no feedback" is not a secret, and an empty
    value has to read the same whichever key wrote it.
    """
    if not digest:
        return ""
    mac = hmac.new(key, str(digest).encode("utf-8", "surrogatepass"), hashlib.sha256)
    return mac.hexdigest()[:FEEDBACK_HASH_CHARS]


def feedback_hash(feedback: Any, key: bytes) -> str:
    """Return the stored stand-in for one grade item's feedback text.

    Empty for no feedback, otherwise the keyed digest of its words. Two
    runs that see the same words with the same key produce the same
    value, so a feedback-only edit is still a detected grade change —
    without the words themselves ever reaching the cache, the change log,
    or a change event replayed to an agent, and without the stored value
    confirming a guess at them for anyone who does not hold the key.
    """
    return key_digest(key, feedback_digest(feedback))


def feedback_fields(payload: dict[str, Any], key: bytes) -> dict[str, Any]:
    """Return the two derived fields describing *payload*'s feedback."""
    text = str(payload.get("feedback") or "")
    return {
        "feedback_present": bool(text),
        "feedback_hash": feedback_hash(text, key),
    }


def scrub_feedback(payload: dict[str, Any]) -> dict[str, Any]:
    """Return *payload* with feedback text replaced by presence and a digest.

    For the cache's one-time scrub of text an older Worsaga stored, which
    runs whether or not a key can be had: removing the words matters
    more than anything else here, and must never wait on a credential
    store. So the digest it writes is the plain one, the shape such a
    cache would have had a moment later anyway, and the keying pass that
    runs straight after it (:func:`rekey_grade_row`) keys it.
    """
    text = str(payload.get("feedback") or "")
    scrubbed = dict(payload)
    scrubbed.update(
        feedback_present=bool(text), feedback_hash=feedback_digest(text),
    )
    scrubbed.pop("feedback", None)
    return scrubbed


def grade_fingerprint(payload: dict[str, Any]) -> str:
    """Return the current-shape fingerprint for one prepared grade payload.

    The single definition of "what a grade row's fingerprint is", so a
    migration cannot write one the next sync would disagree with. The
    payload's ``feedback_hash`` is the keyed one, so the fingerprint says
    nothing about the words either.
    """
    return tag_fingerprint(
        fingerprint_digest(payload, GRADE_FINGERPRINT_FIELDS),
        GRADE_FINGERPRINT_VERSION,
    )


def unkeyed_grade_fingerprint(payload: dict[str, Any]) -> str:
    """Return the fingerprint a payload with a plain digest was stored with.

    The same fields as now, tagged with
    :data:`UNKEYED_GRADE_FINGERPRINT_VERSION`. The keying pass asks one
    question of it: was this row's fingerprint computed from exactly the
    payload stored beside it?
    """
    return tag_fingerprint(
        fingerprint_digest(payload, GRADE_FINGERPRINT_FIELDS),
        UNKEYED_GRADE_FINGERPRINT_VERSION,
    )


def legacy_grade_fingerprint(payload: dict[str, Any]) -> str:
    """Return the pre-v2 fingerprint of *payload*: a bare digest, old fields.

    The migration uses this to ask one exact question of a stored row —
    *is the feedback text in this payload the text its fingerprint was
    computed from?* An older Worsaga fingerprinted the record it had
    fetched and then stored a **sanitized** copy of it, so for a row whose
    text the sanitizer edited the two no longer correspond, and hashing
    the stored words would produce a value the next sync can never match.
    Recomputing over the stored payload answers that in one comparison,
    with no guessing about what edited text looks like.
    """
    return tag_fingerprint(
        fingerprint_digest(payload, LEGACY_GRADE_FINGERPRINT_FIELDS), 1,
    )


def rekey_grade_row(
    fingerprint: Any, payload: dict[str, Any], key: bytes,
) -> tuple[dict[str, Any], Any] | None:
    """Return ``(payload, fingerprint)`` keyed with *key*, or None to keep it.

    For a grade row written before the digest was keyed, once the scrub
    has run. That leaves no feedback text in it, except in a row a 0.8.2
    sync was told to store the text in (``--store-feedback``), which
    keeps it: the text is left as it is, and only the digest beside it
    changes. The payload's digest is keyed in place. The fingerprint becomes the current shape when it can
    be *proved* to have been computed from this very payload — the
    ordinary case, which makes the next sync a straight comparison, so a
    feedback-only edit made across the upgrade is reported on the first
    sync afterwards and an untouched grade is not. Any other recognised
    older fingerprint (a bare one, or one that does not match its payload)
    is itself an unkeyed digest over the grade, so it is replaced by its
    own HMAC: still a bare digest, which the sync still treats as an older
    shape and judges on the fields whose meaning did not move.

    None for a row that is current already or was written by a newer
    Worsaga, and for one with nothing to key.
    """
    version = fingerprint_version(fingerprint)
    if version is not None and version >= GRADE_FINGERPRINT_VERSION:
        return None
    rekeyed = dict(payload)
    digest = payload.get("feedback_hash")
    if isinstance(digest, str) and digest:
        rekeyed["feedback_hash"] = key_digest(key, digest)
    if version == UNKEYED_GRADE_FINGERPRINT_VERSION and (
        fingerprint == unkeyed_grade_fingerprint(payload)
    ):
        return rekeyed, grade_fingerprint(rekeyed)
    if version is not None:
        mac = hmac.new(key, str(fingerprint).encode("utf-8"), hashlib.sha256)
        return rekeyed, mac.hexdigest()
    if rekeyed == payload:
        return None
    return rekeyed, fingerprint


def rekey_change_detail(
    detail: dict[str, Any], key: bytes,
) -> dict[str, Any] | None:
    """Return a recorded grade change with its digests keyed, or None.

    The digests live in the ``before``/``after`` diff views. Both sides
    are keyed with the same key, so an event still shows whether the
    feedback changed; what it no longer shows is anything a guess at the
    words could be checked against. None when there is nothing to key.
    """
    rekeyed = dict(detail)
    touched = False
    for side in ("before", "after"):
        view = detail.get(side)
        if not isinstance(view, dict):
            continue
        digest = view.get("feedback_hash")
        if isinstance(digest, str) and digest:
            rekeyed[side] = {**view, "feedback_hash": key_digest(key, digest)}
            touched = True
    return rekeyed if touched else None


__all__ = [
    "DEMO_FEEDBACK_KEY",
    "FEEDBACK_HASH_CHARS",
    "FEEDBACK_KEY_BYTES",
    "GRADE_FINGERPRINT_FIELDS",
    "GRADE_FINGERPRINT_VERSION",
    "LEGACY_GRADE_FINGERPRINT_FIELDS",
    "UNKEYED_GRADE_FINGERPRINT_VERSION",
    "feedback_digest",
    "feedback_fields",
    "feedback_hash",
    "fingerprint_digest",
    "fingerprint_version",
    "grade_fingerprint",
    "key_digest",
    "legacy_grade_fingerprint",
    "new_feedback_key",
    "parse_feedback_key",
    "rekey_change_detail",
    "rekey_grade_row",
    "scrub_feedback",
    "tag_fingerprint",
    "unkeyed_grade_fingerprint",
]
