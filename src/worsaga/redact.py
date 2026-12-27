"""Token redaction at Worsaga's boundaries.

Worsaga holds one secret — the Moodle web-service token — and it travels
in more places than the credentials file. Moodle itself hands back URLs
with a ``token=`` query parameter (a notification ``contexturl``, a
calendar link), a plugin or a reverse proxy can echo a request back in an
error payload, and any of those strings goes on to be printed, logged,
returned to an agent, and pasted into a bug report.

This module is the single implementation of "do not let that value
leave", applied at every boundary where data crosses out of the process:

- the CLI's stdout/stderr (:class:`RedactingStream`),
- the MCP tool result, and any exception a tool call raises,
- every log record made while either of those is running
  (:func:`install_log_redaction`), and every one made while a credential
  store is asked for a secret, which is withheld whole
  (:func:`withholding_records`),
- the local SQLite cache (:func:`worsaga.cache.sanitize_payload`),
- the record factories that carry a Moodle-supplied URL through.

Two independent rules, because each catches what the other cannot:

1. **The configured token, wherever it appears.** Every
   :class:`~worsaga.config.MoodleConfig` registers its own token here
   when it is built, so the redactor is armed no matter where the
   credentials came from (argument, environment, file, standard input).
   Raw, percent-encoded, ``+``-encoded, and double-encoded spellings are
   all matched, in both upper- and lower-case escape forms, because the
   value passes through ``urlencode`` on the way out and can come back
   quoted once or twice by anything in between.
2. **Any ``token``-ish query parameter, whatever its value.** ``token``,
   ``wstoken``, ``access_token``, ``sesskey`` — with ``=`` written
   literally, as ``%3D`` (a URL nested in another URL's query), or as
   ``%253D`` (nested twice). This catches credentials Worsaga never
   configured: the ones Moodle mints into the links it returns.

Redaction is deliberately blunt. It can flatten an innocent
``token=value`` in extracted lecture text, which is the right way round:
a printed secret cannot be un-printed.

Text a server chose is read more than one way
---------------------------------------------
Both rules compare *spellings*, and a server is free to hand a secret
back in one that is on no list: every character percent-escaped whether
it needed it or not, and that escaped again. A Moodle token is thirty-two
hex characters, so it has exactly one literal spelling, and ``%61%62…``
matches nothing while being one decode away from the token.

So the short strings a server chooses and a message then repeats — a file
name, a declared content type, an error code and its text, a link — go
through :func:`redact_server_text`, which applies the two rules to the
text as written *and* to every reading :func:`decoded_readings` finds
beneath it. A match as written is replaced in place, as it always was. A
match that only appears once the text is decoded cannot be cut out of the
text as written, so the whole string is withheld; so is text still
changing when the decoder stops, because nothing can be promised about
it. The stream, log, tool-result and storage boundaries keep the literal
rules alone: they see whole documents of legitimately percent-encoded
prose, and withholding one of those for what it *might* decode to would
trade a leak nobody has shown for output nobody could use. So the deeper
reading happens where each such string first becomes text, which is also
the only place that still knows the string is a server's.

What the streamed form guarantees
---------------------------------
:class:`RedactingStream` redacts a stream arriving in arbitrary pieces,
and its result is identical to redacting the whole text at once **for a
single-line secret containing no parameter delimiter** — whitespace,
``&``, ``#``, or a quote. That covers every real credential: a Moodle
web-service token is 32 hexadecimal characters, and
:func:`remember_secret` refuses a value containing a line break outright.

For a *registered* secret that does contain a delimiter, the two rules
can interact at a buffer edge: the parameter rule collapses an unfinished
``name=value`` as soon as it is seen, which can remove the prefix the
exact-secret rule was going to match, so such a secret is reliably caught
only when it arrives within one buffered stretch. Stated rather than
hidden, and deliberately not designed around: making the holder track
parameter state would complicate the one piece of code that must never
be subtly wrong, to protect a value no Moodle issues.

The secret registry is process-local and holds nothing that is not
already in memory in a :class:`~worsaga.config.MoodleConfig`.

Who holds a secret, and for how long
------------------------------------
The registry and the logging hooks are process-wide, because every
boundary has to reach them. A process is not always one command, though:
the MCP server lives for a whole session, and a host can import Worsaga
as a library beside logging of its own. So both are owned by whatever
armed them, and given back when it ends.

A secret registered while an owner is open (:func:`own_secrets`) is held
by that owner and by every owner open around it, and it leaves the
registry when the last of them releases it - never while any of them is
still running. One registered where no owner can be seen is kept for the
life of the process, as every secret was before owners existed: nothing
can say when its user is done with it, and a secret kept too long only
redacts more.

:func:`install_log_redaction` returns a :class:`LogRedaction` handle,
and removing it takes off exactly what that installation put on. A
filter a host had in place before Worsaga ran is still in place after.
"""

from __future__ import annotations

import contextlib
import contextvars
import io
import logging
import re
import sys
import threading
import traceback
import urllib.parse
from collections.abc import Callable, Mapping
from typing import Any, Iterable, Iterator, Sequence

from worsaga.controls import (
    cut_point,
    encodable_text,
    split_unfinished,
    strip_control_sequences,
)

#: What a redacted value is replaced with. Says nothing about the
#: original — not its length, not a prefix — so a captured transcript
#: never narrows the search space for the secret.
REDACTED = "***"

#: Values shorter than this are never registered as secrets. A short
#: string would match ordinary prose and turn every output into noise,
#: and a token that short is not a Moodle token.
MIN_SECRET_LENGTH = 8

#: How much of a character stream is held back when a write does not end
#: at a line boundary, so a secret split across two ``write`` calls is
#: still matched (see :class:`_HoldingRedactor`).
#:
#: It bounds only how much of an *incomplete* occurrence can be waiting at
#: the end of the buffer, because the buffer is redacted before any of it
#: is emitted: a complete secret, and a ``token=`` value of any length at
#: all, is already replaced by the time the cut is chosen. What has to fit
#: in the hold is a partial secret (covered explicitly — the hold is never
#: smaller than the longest registered spelling plus one) or a half-written
#: parameter *name*, which :data:`_PARAM_PREFIX_MAX` bounds to a few dozen
#: characters. This number is the floor for both.
STREAM_HOLD_CHARS = 512

#: How many times :func:`decoded_readings` percent-decodes a string before
#: it stops. Honest nesting is shallow — a link carried in another link's
#: query is encoded twice, and three layers is already unusual — so eight
#: leaves real text far inside the bound while keeping the work per string
#: small and fixed. The number never has to be large enough to *read*
#: hostile input: text still changing at the bound is treated by every
#: caller as if it held a credential.
MAX_DECODE_PASSES = 8

#: The longest string :func:`redact_server_text` will read. It exists for
#: the *short* strings a server picks — a name, a content type, an error
#: message, a link — and reads each of them several times over, so its
#: work has to be bounded by something other than the size of a reply,
#: which may be megabytes. A real instance of any of those fields is a few
#: hundred characters. Past this length the text is withheld whole rather
#: than cut to fit: a cut can land in the middle of a credential and leave
#: the half that no rule recognises.
MAX_SERVER_TEXT_CHARS = 8192

#: Longest identifier prefix allowed before ``token``/``sesskey``. Bounded
#: on purpose, and not for tidiness: an unbounded ``[A-Za-z0-9_-]*`` makes
#: this pattern quadratic. On a long run of identifier characters — a
#: base64 blob, a minified line of extracted course text — every position
#: expands to the end of the run and backtracks looking for the keyword,
#: which turned a 100 kB write into minutes of CPU. Thirty-two characters
#: is far longer than any real parameter name that ends in "token".
_PARAM_PREFIX_MAX = 32

#: A credential-bearing query parameter and its value. The name is an
#: identifier ending in ``token`` or ``sesskey``; the separator is a
#: literal ``=`` or its once/twice percent-encoded forms; the value runs
#: to the next delimiter, encoded or not. The lookbehind starts the match
#: at a real identifier boundary rather than mid-word, which is both more
#: accurate and less work.
_PARAM_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])"
    rf"([A-Za-z0-9_-]{{0,{_PARAM_PREFIX_MAX}}}(?:token|sesskey))"
    r"(=|%3D|%253D)"
    r"([^\s\"'<>&#]*?)"
    r"(?=$|[\s\"'<>&#]|%26|%2526|%23|%2523)"
)

#: A parameter value that is already the marker with a plain file
#: extension after it, which the parameter rule leaves as it is. That is
#: how a listing shows a course file named like a parameter, struck in
#: place with its extension kept (``lexer_token=***.txt``), and without
#: this every later pass - the CLI's stream, the MCP result - read the
#: marker and the extension as the value and took the extension away.
#: Nothing in it can be a credential: the marker says nothing, and a
#: value this rule strikes becomes the marker alone, so a real value
#: never comes out in this shape. The extension is the shape a listing
#: keeps (a dot and up to ten letters or digits), and punctuation that
#: ends a sentence or a bracket may follow it, because a name is quoted
#: in prose: ``Downloading lexer_token=***.txt...``.
_STRUCK_NAME_RE = re.compile(
    re.escape(REDACTED) + r"\.[A-Za-z0-9]{1,10}[.,;:!?)\]]*"
)

#: Every beginning of a struck name, the empty one included: what one
#: looks like when a stream has delivered only part of it (see
#: :func:`_apply_rules`).
_STRUCK_NAME_START_RE = re.compile(
    rf"{re.escape(REDACTED[0])}{{0,{len(REDACTED)}}}"
    rf"|{re.escape(REDACTED)}\.[A-Za-z0-9]{{0,10}}[.,;:!?)\]]*"
)

#: A percent escape, for generating the lower-case spelling of an encoded
#: secret. ``urllib`` emits upper-case hex; PHP, some JavaScript, and
#: hand-written links emit lower-case.
_PCT_ESCAPE_RE = re.compile(r"%[0-9A-Fa-f]{2}")

_lock = threading.Lock()
#: secret -> every spelling of it that could appear in outgoing text.
_secrets: dict[str, tuple[str, ...]] = {}
#: secret -> the open owners holding it. A registered secret with no
#: entry here is registered only because it is pinned.
_holders: dict[str, set[SecretOwner]] = {}
#: Secrets registered where no owner could be seen, kept for the life of
#: the process.
_pinned: set[str] = set()
#: The innermost owner opened in this context, which a registration made
#: here is credited to (with every open owner around it).
_current_owner: contextvars.ContextVar[SecretOwner | None] = (
    contextvars.ContextVar("worsaga_secret_owner", default=None)
)


def _lowercase_escapes(text: str) -> str:
    """Return *text* with every ``%XX`` escape lower-cased."""
    return _PCT_ESCAPE_RE.sub(lambda match: match.group(0).lower(), text)


def _percent_encodings(secret: str) -> tuple[str, ...]:
    """Return the percent-encodings of *secret*, or none if it has none.

    ``quote`` encodes as UTF-8 and raises on a lone surrogate, and a lone
    surrogate is exactly what an undecodable byte in the environment or on
    the command line becomes — ``os.environ`` and ``sys.argv`` are decoded
    with ``surrogateescape``. So ``WORSAGA_TOKEN`` set to something that
    is not text at all used to raise out of :func:`remember_secret`, which
    is called while the CLI is arming its output boundary and therefore
    *before* that boundary exists: the failure printed against a bare
    stderr, and its exception object held the whole value.

    A value that cannot be encoded also cannot arrive percent-encoded, so
    there is nothing to catch here and nothing is lost by returning
    none — the raw spelling is registered either way, which is the one
    that would appear.
    """
    try:
        return (
            urllib.parse.quote(secret, safe=""),
            urllib.parse.quote_plus(secret),
        )
    except UnicodeError:
        return ()


def secret_forms(secret: str) -> tuple[str, ...]:
    """Return every spelling of *secret* that could reach an output stream.

    The raw value, the two percent-encodings ``urlencode`` produces, each
    of those encoded a second time (a Moodle link carried inside another
    link's query string), and the lower-case-escape spelling of all of
    them. Longest first, so a double-encoded form is replaced before the
    shorter spelling it contains.

    Public because it now has a second caller. The Moodle client's
    redirect policy has to answer "would this URL hand our token to
    another host?", which is the same question this module answers when it
    scrubs an output stream, and the two must not drift: a spelling one
    knows about and the other does not is exactly the gap a leak fits
    through. So there is one definition of what a secret looks like, and
    both read it.
    """
    forms = {secret}
    for encoded in _percent_encodings(secret):
        # Encoding an encoding cannot fail: the input is already ASCII.
        for form in (encoded, urllib.parse.quote(encoded, safe="")):
            forms.add(form)
            forms.add(_lowercase_escapes(form))
    return tuple(sorted(forms, key=len, reverse=True))


def remember_secret(value: Any) -> bool:
    """Register *value* as a secret to strip from every boundary.

    Returns whether it was registered. Empty, non-string, implausibly
    short (see :data:`MIN_SECRET_LENGTH`), and multi-line values are
    ignored rather than raising: this is called from a constructor and
    from argument parsing, and a configuration problem must surface as a
    configuration error, not as a crash inside the redactor.

    Precisely, in this order: **surrounding whitespace is stripped**, and
    what is left is refused if it contains a line break. Both halves are
    deliberate. A token arrives with a trailing newline constantly — read
    from a file, piped through ``--token-stdin``, pasted into an
    environment variable — and refusing those would leave a real
    credential unregistered for no gain at all, so they are trimmed and
    kept. An *internal* line break is another matter: no Moodle issues
    such a token, and accepting one would break the stream wrapper's
    newline shortcut, which is what lets a completed line be emitted
    immediately (see :class:`_HoldingRedactor`). Checking after the strip
    gives exactly the invariant that shortcut needs — no registered secret
    contains a line break — while keeping the everyday case working.

    The secret is held by the owner open in this context and by every
    owner open around it (:func:`own_secrets`), so it stays registered
    until the last of them is released. With no owner in sight it is kept
    for the life of the process. That covers a caller outside any command
    and a thread that did not inherit its starter's context, and it is
    the safe way round: a secret kept too long only redacts more.
    """
    if not isinstance(value, str):
        return False
    secret = value.strip()
    if len(secret) < MIN_SECRET_LENGTH:
        return False
    if "\n" in secret or "\r" in secret:
        return False
    with _lock:
        owners = _open_owners()
        if secret not in _secrets:
            _secrets[secret] = secret_forms(secret)
        if not owners:
            _pinned.add(secret)
        for owner in owners:
            owner._armed.add(secret)
            _holders.setdefault(secret, set()).add(owner)
    return True


def known_secrets() -> tuple[str, ...]:
    """Return the registered secrets (the raw values, longest first)."""
    with _lock:
        return tuple(sorted(_secrets, key=len, reverse=True))


def forget_secrets() -> None:
    """Drop every registered secret, whoever holds it. Tests and resets.

    An owner still open afterwards holds nothing until something is
    registered again, and releasing it later cannot take away a secret
    that somebody else has registered since.
    """
    with _lock:
        _secrets.clear()
        _holders.clear()
        _pinned.clear()


def _open_owners() -> list[SecretOwner]:
    """Return every open owner a registration made here is credited to.

    The innermost owner of this context and each open one around it.
    Called with :data:`_lock` held, so an owner cannot be released between
    being found open and being credited.
    """
    owners: list[SecretOwner] = []
    owner = _current_owner.get()
    while owner is not None:
        if owner._open:
            owners.append(owner)
        owner = owner._parent
    return owners


class SecretOwner:
    """Holds the secrets registered while it is open, then gives them back.

    One per command, server session, or library call that should leave no
    secret behind when it is done; opened by :func:`own_secrets`. It is
    the owner for the context that opened it and for every context copied
    from that one, which is how a coroutine, an ``asyncio`` task and a
    thread started through ``anyio`` or ``asyncio.to_thread`` all see it.
    A thread started any other way does not, and what it registers is
    kept for the life of the process (see :func:`remember_secret`).

    :meth:`release` gives back everything this owner holds. A secret
    leaves the registry only when nothing else holds it: not another
    owner that armed it too, not an owner open around this one, and not
    a registration made outside every owner. Releasing twice is
    harmless. Usable as a context manager. :meth:`step_down` ends it in
    this context and leaves it holding what it holds, for something it
    began that has not finished.
    """

    def __init__(self) -> None:
        self._parent = _current_owner.get()
        self._armed: set[str] = set()
        self._open = True
        self._token = _current_owner.set(self)

    def release(self) -> None:
        """Give back every secret this owner holds; end it in this context."""
        with _lock:
            if not self._open:
                return
            self._open = False
            for secret in self._armed:
                holders = _holders.get(secret)
                if holders is None:
                    continue
                holders.discard(self)
                if not holders:
                    del _holders[secret]
                    if secret not in _pinned:
                        _secrets.pop(secret, None)
            self._armed.clear()
        self.step_down()

    def step_down(self) -> None:
        """End it in this context: what is registered next is not its own."""
        # Only while this context names this owner: one released before an
        # owner opened inside it must leave that one in charge here, or
        # what is registered next would be credited to no owner at all.
        if _current_owner.get() is not self:
            return
        try:
            _current_owner.reset(self._token)
        except ValueError:
            # Released from a context other than the one that opened it.
            # That context still names this owner, which is harmless: a
            # released owner is passed over, and what it would have been
            # credited with goes to the owners around it, or is kept.
            pass

    def __enter__(self) -> SecretOwner:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


def own_secrets() -> SecretOwner:
    """Open an owner for what is registered from here on, in this context.

    For a command, a server session, or a library call that arms secrets
    and should not leave them behind. Release it with
    :meth:`SecretOwner.release`, or use it as a context manager. Owners
    nest: what is registered inside an inner one is held by the outer
    ones as well, so ending an inner one never takes a secret away from
    something still running around it.
    """
    return SecretOwner()


def hold_apart(values: Iterable[Any]) -> SecretOwner:
    """Register *values* under an owner of their own, and return it open.

    For a registration that is only a guess, made to cover a stretch of
    a command rather than the whole of it: releasing the returned owner
    takes back every one of *values* that nothing else holds. That is the
    difference from :func:`own_secrets`, whose registrations are credited
    to every owner open around it as well and so outlive it by design.
    Here no other owner is credited, and the value stays registered past
    the release only if something else registered it too - the command
    itself, a host, or a registration made outside every owner.

    The owner is not left current: what this context registers next is
    credited exactly as it would have been without this call.
    """
    outer = _current_owner.set(None)
    try:
        owner = SecretOwner()
        for value in values:
            remember_secret(value)
    finally:
        _current_owner.reset(outer)
    return owner


def _forms(secrets: Iterable[str] | None) -> tuple[str, ...]:
    """Return the spellings to strip for *secrets* (registry when None)."""
    if secrets is None:
        with _lock:
            ordered = sorted(_secrets, key=len, reverse=True)
            return tuple(
                form for secret in ordered for form in _secrets[secret]
            )
    collected: list[str] = []
    for secret in secrets:
        if isinstance(secret, str) and len(secret.strip()) >= MIN_SECRET_LENGTH:
            collected.extend(secret_forms(secret.strip()))
    return tuple(sorted(set(collected), key=len, reverse=True))


def redact_text(text: str, *, secrets: Iterable[str] | None = None) -> str:
    """Return *text* with every known secret and token parameter removed.

    Exact secrets go first so that a value which happens to sit in a
    ``token=`` parameter is replaced by its own rule as well as by the
    parameter rule; the result is the same either way.
    """
    if not isinstance(text, str) or not text:
        return text
    return _strip(text, _forms(secrets))


def _strip(text: str, forms: Sequence[str]) -> str:
    """Apply both rules to *text*, given the spellings already worked out."""
    return _apply_rules(text, forms, arriving=False)[0]


def _apply_rules(
    text: str, forms: Sequence[str], *, arriving: bool,
) -> tuple[str, bool]:
    """Apply both rules to *text*; with *arriving*, as a stream's buffer.

    A buffer the stream holder redacts may stop part-way through a
    parameter value, and *arriving* says so. Two things follow:

    - a value at the very end that could still grow into a struck name -
      ``***``, ``***.t`` - is left as it is, for the next write, or the
      final drain, to decide with the rest of it in view;
    - the second item returned says whether the buffer ended in a value
      that *was* struck, which may be only the start of a real value
      (see :meth:`_HoldingRedactor._joined`).

    Without *arriving* the text is whole, and the second item is False.

    A registered secret is replaced by a stand-in while the parameter rule
    runs, and by the marker only after it. A struck name is kept because
    its marker was already in the text; one this pass has just written in
    place of a secret is not that, and ``token=<secret>.pdf`` is a value
    to strike whole, as it always was.
    """
    cleaned = text
    stand_in = ""
    for form in forms:
        if form and form in cleaned:
            stand_in = stand_in or _stand_in(text)
            cleaned = cleaned.replace(form, stand_in)
    keep_names = stand_in != REDACTED
    ends_struck = False

    def _strike(match: re.Match[str]) -> str:
        nonlocal ends_struck
        value = match.group(3)
        at_end = arriving and match.end() == len(match.string)
        if keep_names and (
            _STRUCK_NAME_RE.fullmatch(value)
            or (at_end and _STRUCK_NAME_START_RE.fullmatch(value))
        ):
            return match.group(0)
        if at_end:
            ends_struck = True
        return f"{match.group(1)}{match.group(2)}{REDACTED}"

    cleaned = _PARAM_RE.sub(_strike, cleaned)
    if stand_in and stand_in != REDACTED:
        cleaned = cleaned.replace(stand_in, REDACTED)
    return cleaned, ends_struck


def _stand_in(text: str) -> str:
    """Return a character *text* does not contain, to mark a replaced secret.

    From the private-use area, which no rule here gives a meaning: to the
    parameter pattern it is a character of a value, as the marker is. A
    text holding every one of them gets the marker itself, and
    :func:`_apply_rules` then keeps no struck name in it rather than risk
    keeping one it wrote.
    """
    for code in range(0xE000, 0xF900):
        char = chr(code)
        if char not in text:
            return char
    return REDACTED


def fit_to_leave(text: str, *, secrets: Iterable[str] | None = None) -> str:
    """Return *text* with no credential and nothing a terminal would obey.

    This is what the output boundary does to a string, as distinct from
    what the storage boundary does (:func:`redact_text` alone). Text that
    reaches the way out was written by a course site as often as by
    Worsaga, and whoever receives it - a terminal, an agent host, a log -
    should not have to trust it, so control sequences and the characters
    that reorder or hide text are removed here, whatever the code that
    built the text remembered to do.

    Redacted on both sides of the stripping, because the two interfere in
    both directions. An escape sequence is ``ESC`` plus the characters
    after it, so stripping first can take the ``&t`` of ``&token=`` and
    leave something no rule recognises with the value still attached; and
    a name with a control character inside it only becomes recognisable
    once that character has gone. Anything else that strips somebody
    else's text before it is shown, counted or kept calls this rather
    than :func:`~worsaga.controls.strip_control_sequences` on its own,
    for the same reason.

    What this protects against is an accident: a credential reflected
    into text by a server, an error or a log line. It does not try to
    reassemble a secret that somebody who already holds it has split on
    purpose across a control sequence.
    """
    cleaned = redact_text(text, secrets=secrets)
    stripped = strip_control_sequences(cleaned)
    if stripped is cleaned:
        return cleaned
    return redact_text(stripped, secrets=secrets)


def cut_to_leave(
    text: str,
    limit: int,
    *,
    marker: str = "",
    secrets: Iterable[str] | None = None,
) -> str:
    """Return *text* fit to leave, in at most *limit* characters.

    Every place that shortens somebody else's text to fit - a table
    column, a preview, an extraction budget, a response cap - cuts with
    this, because the order is the whole point. A registered secret is
    recognised only whole, so a cut made first can keep most of one where
    no later pass will ever match it: a file named after the token, cut
    to a 30-character column, printed 27 of its 32 characters. So the
    whole value is redacted first, then stripped of control sequences and
    redacted again (:func:`fit_to_leave`), and only then cut.

    The cut never ends part-way through the redaction marker, where a
    lone ``*`` or ``**`` would read as part of the text, nor part-way
    through a flag (:func:`worsaga.controls.cut_text`). Text that fits is
    returned whole. Otherwise *marker*, if given, is appended to show the
    loss and counts toward *limit*; a *limit* with no room for it gets a
    plain cut.

    A run of asterisks is read as markers from its start, three at a
    time, with whatever is left over at its end as ordinary characters:
    the text no longer says which of them a redaction put there, and this
    is the reading that moves the cut back by two characters at most. It
    is worked out once, from the characters either side of the cut, so a
    long run of literal asterisks costs one look along it.
    """
    fitted = fit_to_leave(str(text), secrets=secrets)
    if len(fitted) <= limit:
        return fitted
    if len(marker) >= limit:
        marker = ""
    end = cut_point(fitted, max(0, limit - len(marker)))
    return fitted[:_outside_a_marker(fitted, end)] + marker


def _outside_a_marker(text: str, end: int) -> int:
    """Return *end*, moved back to the start of a marker it would cut.

    The marker is one character repeated (:data:`REDACTED`), so a cut can
    only fall inside one where that character is on both sides of it.
    """
    char, size = REDACTED[0], len(REDACTED)
    if not 0 < end < len(text) or text[end - 1] != char or text[end] != char:
        return end
    start = end - 1
    while start and text[start - 1] == char:
        start -= 1
    stop = end + 1
    while stop < len(text) and text[stop] == char:
        stop += 1
    inside = (end - start) % size
    if inside and end - inside + size <= stop:
        return end - inside
    return end


def redact_payload(
    payload: Any,
    *,
    secrets: Iterable[str] | None = None,
    redact_keys: bool = False,
) -> Any:
    """Return *payload* with every string inside it made fit to leave.

    Dicts, lists, tuples, and sets are rebuilt; scalars other than strings
    are returned unchanged. A string is redacted and stripped of control
    sequences (:func:`fit_to_leave`): this is the output boundary for
    structured data, where a string inside JSON reaches its reader with
    the escapes decoded and no stream wrapper ever saw the characters.
    Half of a surrogate pair is written out as an escape
    (:func:`~worsaga.controls.encodable_text`): a PDF's broken font gives
    them, UTF-8 cannot hold one, and one in one name failed a whole answer.

    ``redact_keys`` also rewrites mapping *keys*. It is off by default,
    because at the storage boundary a key that names a secret is *dropped*
    rather than rewritten (:func:`worsaga.cache.sanitize_payload`) and
    rewriting one there would resurrect it. It is on at the MCP boundary
    and for the CLI's ``--json``/``--yaml`` output, where the payload can
    be assembled from server-supplied text - a raw listing is Moodle's
    reply as it came - and ``{"<token>": "..."}`` or a key carrying a
    control sequence would otherwise walk straight out. Two keys that
    redact to the same string collapse, last one winning — a mapping keyed
    by a credential is already pathological, and losing one of its entries
    is the recoverable direction.
    """
    if isinstance(payload, str):
        return encodable_text(fit_to_leave(payload, secrets=secrets))
    if isinstance(payload, dict):
        return {
            (
                encodable_text(fit_to_leave(key, secrets=secrets))
                if redact_keys and isinstance(key, str) else key
            ): redact_payload(
                value, secrets=secrets, redact_keys=redact_keys,
            )
            for key, value in payload.items()
        }
    if isinstance(payload, list):
        return [
            redact_payload(item, secrets=secrets, redact_keys=redact_keys)
            for item in payload
        ]
    if isinstance(payload, tuple):
        return tuple(
            redact_payload(item, secrets=secrets, redact_keys=redact_keys)
            for item in payload
        )
    if isinstance(payload, set):
        return {
            redact_payload(item, secrets=secrets, redact_keys=redact_keys)
            for item in payload
        }
    return payload


def _decodings(text: str, *, plus: bool = False) -> Iterator[str | None]:
    """Yield each further decoding of *text*, one at a time.

    Not *text* itself: the first item is *text* decoded once. A final
    ``None`` means the text was still changing after
    :data:`MAX_DECODE_PASSES`. One reading is alive at a time, so a caller
    that only tests each of them never holds nine copies of its input.

    *plus* reads ``+`` as a space on every pass, the way a query string is
    read (:func:`urllib.parse.unquote_plus`).
    """
    decode = urllib.parse.unquote_plus if plus else urllib.parse.unquote
    current = text
    for _ in range(MAX_DECODE_PASSES):
        decoded = decode(current)
        if decoded == current:
            return
        yield decoded
        current = decoded
    if decode(current) != current:
        yield None


def decoded_readings(
    text: str, *, plus: bool = False,
) -> tuple[tuple[str, ...], bool]:
    """Return *text* as written and under each further percent-decoding.

    ``(readings, converged)``. The first reading is *text* itself and each
    one after it is the previous one unquoted once more, stopping at the
    first pass that changes nothing. *converged* says that such a pass was
    reached within :data:`MAX_DECODE_PASSES`; when it is False the last
    reading is still not the bottom, and a caller must treat the text as
    unread rather than as clean.

    *plus* takes the readings a query-string parser would: ``+`` is a
    space on every pass. It matters only for a secret that contains a
    space, which then has spellings — ``a+b%20c`` — that plain unquoting
    never turns back into it.

    The mirror of :func:`secret_forms`, needed for the same reason from
    the other side. ``secret_forms`` asks "how might this secret be
    written?", and for a real Moodle token — thirty-two hex characters —
    the answer is one spelling, because there is nothing in it that
    ``quote`` escapes. But text from a server may percent-encode
    characters that never needed it: ``%61%61…`` is a valid spelling of a
    token that matches no form at all, and it is exactly the shape a proxy
    or plugin reflecting a request back with aggressive encoding produces.
    So the text is read every way the far end might read it, rather than
    asking :func:`secret_forms` to enumerate spellings without end.

    Shared by everything that asks the question: the scrub for
    server-chosen text (:func:`redact_server_text`) and the Moodle
    client's redirect policy, which must *decide* on exactly the readings
    its refusal message is forbidden to print.
    """
    readings = [text]
    for reading in _decodings(text, plus=plus):
        if reading is None:
            return tuple(readings), False
        readings.append(reading)
    return tuple(readings), True


def redact_server_text(
    text: str,
    *,
    secrets: Iterable[str] | None = None,
    withheld: str = REDACTED,
) -> str:
    """Return server-chosen *text* safe to repeat, or *withheld*.

    For the short strings a server picks and Worsaga then quotes in a
    message or a record: a file name, a content type, an error code, a
    link. Three outcomes:

    - **Nothing found at any depth** — *text* comes back untouched,
      percent signs and all. Reading deeper is for *finding* a credential,
      never for rewriting what is shown: ``100%25.pdf`` is a file name.
    - **A match in the text as written** — replaced in place by
      :func:`redact_text`, exactly as before, so the rest of the string
      still says what it said.
    - **A match only in a decoded reading, or text still changing at the
      bound** — *withheld* is returned instead of any of it. There is no
      span of the text as written that corresponds to "the token" once it
      is three escapes deep and possibly escaped unevenly, and a string
      that will not settle is one nothing can be promised about.
    - **Text longer than** :data:`MAX_SERVER_TEXT_CHARS` — *withheld*,
      unread. This is for short strings, and the alternative to a bound is
      work proportional to whatever a server cares to send.

    The deeper readings are taken of the text *after* the literal pass, so
    a value that pass already replaced is not found a second time and
    mistaken for something only decoding reveals.

    When a secret in play contains a space, the readings a query-string
    parser would take are checked as well — ``+`` for the space, alone or
    mixed with ``%20`` — because those spell the secret too and plain
    unquoting never reaches it. No Moodle token has a space in it; the
    registry accepts values that do.

    *withheld* is the caller's, because what stands in for a missing piece
    depends on the piece: ``(file)`` for a name, an empty string for a
    link nobody should follow.

    *secrets* may be any iterable, a one-shot one included: it is read
    once, here, and the spellings worked out from it serve every pass.
    """
    if not isinstance(text, str) or not text:
        return text
    if len(text) > MAX_SERVER_TEXT_CHARS:
        return withheld
    forms = _forms(secrets)
    cleaned = _strip(text, forms)
    spaced = any(" " in form for form in forms)
    for plus in (False, True) if spaced else (False,):
        for reading in _decodings(cleaned, plus=plus):
            if reading is None or _strip(reading, forms) != reading:
                return withheld
    return cleaned


def redact_url(value: Any) -> str:
    """Return a Moodle-supplied URL with any credential parameter stripped.

    Used by the record factories for the ``view_url`` fields Moodle fills
    in itself (a notification ``contexturl``, a calendar event link),
    which are copied through verbatim and can carry a ``token=``.

    A link whose credential only shows once it is decoded — a parameter
    name written ``%74oken``, a value escaped three times over — cannot be
    repaired, so it comes back empty: these fields are optional, and no
    link is a better answer than one that carries a credential to
    whoever follows it.
    """
    return redact_server_text(str(value or ""), withheld="")


class _HoldingRedactor:
    """Redacts a character stream without ever emitting half a secret.

    A single ``print(f"...{token}")`` is one ``write``, but plenty of
    output is not: ``print("a", token)`` writes three times, and any
    formatter that streams its parts can split a value anywhere. Redacting
    each write in isolation would let ``SENTINEL`` written as ``SENT`` +
    ``INEL`` through untouched.

    So a tail is held back, and — this is the load-bearing part — the
    whole buffer is **redacted before it is cut**:

    - everything up to and including the last newline is safe to emit,
      because no match can span one (the parameter pattern excludes
      whitespace, and a Moodle token is a single line);
    - failing that, all but the last :data:`STREAM_HOLD_CHARS` characters
      go out and the rest waits for the next write.

    Cutting first and redacting the two halves separately is what this
    class used to do, and it leaked: a value straddling the cut was
    scanned as two fragments, neither of which matched, and the fragments
    reassembled in the reader's terminal. Redacting first makes the cut
    position irrelevant, because by then every complete occurrence has
    already collapsed to :data:`REDACTED` — and re-scanning the held tail
    on the next write is harmless, since redaction is idempotent on its
    own output (``***`` matches nothing, ``name=***AAAA`` collapses back
    to ``name=***``, and a struck name, ``name=***.txt``, is kept).

    What can still be mid-arrival at the cut is bounded by the hold: a
    partial secret is at most one spelling long, and a partial parameter
    *name* at most :data:`_PARAM_PREFIX_MAX` plus the keyword. A partial
    parameter *value* cannot straddle at all — the pattern's terminator
    accepts end-of-input, so an unfinished value has already been replaced,
    and the rest of it is replaced with it when it arrives (see
    :meth:`_joined` for the one shape that needs help to be). The one
    value left as it is at the end of a buffer is the start of a struck
    name (``name=***.t``), which holds nothing to hide and is decided
    whole once the rest of it is in.

    The held tail is bounded, so a caller streaming megabytes without a
    newline does not accumulate them here. :meth:`drain` returns whatever
    is left, and the stream wrappers call it on flush and close.
    """

    def __init__(self, secrets: Sequence[str] | None = None):
        self._secrets = None if secrets is None else tuple(secrets)
        self._pending = ""
        #: Whether what is held ends in a parameter value that was struck
        #: because the buffer ended inside it.
        self._value_open = False

    def _joined(self, text: str) -> str:
        """Return what is held with *text* after it, as the next buffer.

        A value struck because the buffer ended inside it may still be
        arriving: ``token=abc`` held as ``token=***``, and then ``.txt``.
        Joined as they stand, that reads as a struck name, which the
        parameter rule keeps - so the end of a real value would be printed
        that whole text would have hidden. One more marker character goes
        between the two. It reads as part of the value, so the value is
        still one match; four marker characters are no start of a struck
        name, so the rule cannot keep it; and the rule replaces it
        together with the rest of the value, so it is never emitted.
        """
        joint = REDACTED[0] if self._value_open else ""
        return f"{self._pending}{joint}{text}"

    def _redact(self, text: str, *, arriving: bool = True) -> str:
        """Redact a whole buffer, noting whether it ends in a struck value.

        *arriving* is False for the last of the text, when nothing more is
        coming and it is read as whole text is.
        """
        cleaned, self._value_open = _apply_rules(
            text, _forms(self._secrets), arriving=arriving,
        )
        return cleaned

    def _hold_size(self) -> int:
        longest = max(
            (len(form) for form in _forms(self._secrets)), default=0,
        )
        return max(STREAM_HOLD_CHARS, longest + 1)

    def _newline_is_a_boundary(self) -> bool:
        """Whether no secret in play can contain a line break.

        Always true for the registry: :func:`remember_secret` refuses a
        multi-line value. It is still checked rather than assumed, because
        a caller may pass its own *secrets* sequence to this class, and
        :func:`_forms` filters those on length alone — a secret spanning a
        line break would make the newline shortcut unsound.
        """
        return not any(
            "\n" in form or "\r" in form for form in _forms(self._secrets)
        )

    def feed(self, text: str) -> str:
        """Return the redacted text that is safe to emit now.

        Redaction runs on the whole buffer first and the cut is chosen on
        the *cleaned* text, so nothing that matched can be split by it.
        """
        cleaned = self._redact(self._joined(text))
        cut = 0
        if self._newline_is_a_boundary():
            cut = cleaned.rfind("\n") + 1
        hold = self._hold_size()
        if len(cleaned) - cut > hold:
            cut = len(cleaned) - hold
        self._pending = cleaned[cut:]
        self._value_open = self._value_open and bool(self._pending)
        return cleaned[:cut]

    def drain(self) -> str:
        """Return everything still held, redacted, and forget it.

        The held text has already been through :func:`redact_text` in
        :meth:`feed`; running it again costs nothing and keeps this method
        correct on its own terms rather than on its caller's.
        """
        pending, self._pending = self._pending, ""
        self._value_open = False
        return redact_text(pending, secrets=self._secrets) if pending else ""


class _HoldingCleaner(_HoldingRedactor):
    """A holding redactor that also strips control sequences.

    What a command prints is redacted, stripped, and redacted again, for
    the reason given in :func:`fit_to_leave`. The order decides what has
    to be held back, and in what form:

    - The first redaction is the parent's, unchanged: the whole buffer is
      redacted **before** it is cut, at the last newline or, failing
      that, a hold's length from the end. What is held is kept as it
      arrived, *not yet stripped*. Stripping it early would defeat the
      point of redacting first - a held ``ESC &t`` would be gone by the
      time the ``oken=...`` that follows it turned up.
    - What is about to be emitted is then stripped. A control sequence
      can arrive across two writes, like a secret. Every control
      character is removed wherever it stands, so nothing a terminal
      obeys gets through however the text is split, but stripping half a
      sequence would leave its parameters behind as visible litter. So
      the unfinished front of a sequence at the end of that text goes
      back into what is held, until the rest arrives or :meth:`drain`
      says nothing more is coming; :func:`worsaga.controls.split_unfinished`
      bounds how much that can be.
    - The stripped text is redacted again, for a credential whose name
      only became readable once a control character inside it had gone.

    The last step sees only the text being emitted, so one case is not
    covered, stated here rather than hidden: a credential of that hidden
    kind, in a run longer than the hold with no line break, could be cut
    in two with only the first part recognised. A cut in the middle of a
    line is therefore moved back to a nearby space where there is one,
    which a parameter cannot span. What remains needs a credential
    disguised with a control character inside its own name, in hundreds
    of characters with no space at all - text no Moodle produces and no
    course author can write, since they do not have the credential.

    ``keep_controls`` switches the stripping off, for the one caller that
    writes control sequences of its own (:meth:`RedactingStream.own_styling`).
    ``finished`` switches off the stripping and the parameter rule both,
    for a document every string of which has already been made fit to
    leave (:meth:`RedactingStream.structured_output`).
    """

    #: How far back from a mid-line cut a space is looked for.
    _SPACE_SEARCH = 256

    def __init__(self, secrets: Sequence[str] | None = None):
        super().__init__(secrets)
        self.keep_controls = False
        self.finished = False

    def _redact(self, text: str, *, arriving: bool = True) -> str:
        if not self.finished:
            return super()._redact(text, arriving=arriving)
        # The exact-secret rule alone, which only ever replaces the
        # secret's own characters.
        self._value_open = False
        for form in _forms(self._secrets):
            if form and form in text:
                text = text.replace(form, REDACTED)
        return text

    def _strip(self, text: str) -> str:
        stripped = strip_control_sequences(text)
        if stripped is text:
            return text
        return redact_text(stripped, secrets=self._secrets)

    def feed(self, text: str) -> str:
        buffer = self._redact(self._joined(text))
        cut = 0
        if self._newline_is_a_boundary():
            cut = buffer.rfind("\n") + 1
        hold = self._hold_size()
        if len(buffer) - cut > hold:
            cut = len(buffer) - hold
            space = buffer.rfind(" ", max(0, cut - self._SPACE_SEARCH), cut)
            if space != -1:
                cut = space + 1
        emit, self._pending = buffer[:cut], buffer[cut:]
        self._value_open = self._value_open and bool(self._pending)
        if self.keep_controls or self.finished:
            return emit
        emit, unfinished = split_unfinished(emit)
        self._pending = unfinished + self._pending
        return self._strip(emit)

    def drain(self) -> str:
        pending, self._pending = self._pending, ""
        if not pending:
            self._value_open = False
            return ""
        pending = self._redact(pending, arriving=False)
        if self.keep_controls or self.finished:
            return pending
        return self._strip(pending)


#: Attribute names that hand back the stream *underneath* a wrapper.
#: None of them is delegated, because each one is a way to write bytes
#: past the redactor: ``buffer`` and ``raw`` are answered with a wrapper
#: of their own, and ``detach`` — which returns the underlying stream and
#: invalidates the wrapper in the same move — is refused outright.
#:
#: ``__enter__`` is on the list because a text stream's returns *itself*,
#: so calling it by name unwrapped this. The ``with`` statement is not
#: affected either way: it looks dunders up on the type, where neither
#: wrapper defines one, so ``with sys.stdout:`` was a TypeError before
#: this and stays one.
#:
#: Kept as one set consulted by both wrappers' ``__getattr__`` so that the
#: rule is a list of names rather than a habit each class has to remember,
#: and so that the nested case (``sys.stdout.buffer.raw``) is covered by
#: the same line of code as the shallow one.
_UNWRAPPING_ATTRS = frozenset({"__enter__", "buffer", "detach", "raw"})


def _refuse_unwrapping(name: str) -> None:
    """Raise for an attribute that would return the underlying stream.

    ``AttributeError`` on purpose, and not something louder. It is what a
    stream that genuinely lacks the attribute raises, it is what
    ``hasattr`` is written to expect, and a caller feature-detecting
    ``detach`` therefore takes its own fallback path instead of dying.
    Anything else here would propagate straight out of a ``hasattr``.
    """
    raise AttributeError(
        f"{name!r} is not available on a redacting stream: it would hand "
        "back the stream underneath, which is what this wrapper exists to "
        "sit in front of"
    )


class RedactingStream:
    """A text stream that redacts everything written through it.

    Wraps ``sys.stdout``/``sys.stderr`` for the life of a CLI command so
    the guarantee is "the boundary redacts", not "every print site
    remembered to". It also removes terminal control sequences and the
    characters that reorder or hide text from what is printed, on the same
    principle: most of what a command prints was written by a course site,
    and no print site should have to remember that. Worsaga's own styling
    is written inside :meth:`own_styling`, which is the only way a control
    sequence gets through. Attribute access falls through to the wrapped
    stream,
    so ``isatty``, ``encoding``, and ``fileno`` behave as they did — which
    is what the banner, the progress reporter, and pytest's capture
    fixtures rely on.

    What does *not* fall through is anything that returns the stream
    underneath (:data:`_UNWRAPPING_ATTRS`). ``buffer`` and ``raw`` answer
    with a :class:`RedactingBytesStream`, at any depth — ``.buffer.raw``
    is a wrapper too, because an open delegation there was the same hole
    one level down. ``detach`` is refused: it returns the underlying
    stream and invalidates its wrapper in the same move, nothing in
    Worsaga calls it, and neither does anything Worsaga depends on.

    The binary wrapper redacts and does nothing else: control sequences
    are removed from what is written as *text*, through this class, and
    bytes written to ``buffer`` or ``raw`` go out otherwise as written.
    Bytes need not be text at all, so there is no reading of them in
    which a control sequence could be told from data, and nothing
    Worsaga prints is written as bytes.

    What this is not: a sandbox. Code that reaches for ``sys.__stdout__``,
    calls ``os.write`` on a file descriptor obtained through ``fileno``,
    or reads the private ``_stream`` attribute writes past this wrapper,
    and is meant to — ``fileno`` in particular has to keep working for
    the terminal detection the banner and the progress reporter do. The
    guarantee is that the module does not *offer* a way past itself, not
    that no way exists. Stated here for the same reason the facade split
    below is: a boundary whose limits are written down is one the next
    change can respect.

    That wrapper keeps redaction state of its own, so a secret written
    half through this stream and half through ``.buffer`` is matched by
    neither — the one split the holding redactor does not close.
    Reviewed and left that way: nothing writes a secret across both
    facades (Worsaga's output is text; the binary one exists to close the
    bypass above), and sharing a single byte-level state between two
    independently buffered streams is complication in the code that must
    never be subtly wrong. A regression test pins the behaviour, so the
    day some path does split a value across them, that test fails first.

    ``write`` reports the length of what the caller asked to write, not of
    what was written: a caller counting characters is tracking its own
    output, and neither redaction nor buffering is its business.
    """

    def __init__(self, stream: Any, *, secrets: Sequence[str] | None = None):
        self._stream = stream
        self._secrets = None if secrets is None else tuple(secrets)
        self._redactor = _HoldingCleaner(secrets)
        self._binary_wrappers: dict[str, RedactingBytesStream] = {}

    @contextlib.contextmanager
    def own_styling(self) -> Iterator[None]:
        """Let what is written inside the block keep its control sequences.

        For Worsaga's own styling - the banner's colour - and nothing
        else. The stream cannot tell a colour Worsaga chose from one a
        course page smuggled in by looking at it, and does not try: the
        code that emits the styling says so by writing it inside this
        block, and everything written outside one is stripped. What was
        written before the block is pushed out, stripped, on the way in,
        and what was written inside it is pushed out on the way back, so
        neither side's text is ever treated as the other's. Redaction
        applies inside the block as it does everywhere. Stripping resumes
        even when pushing that text out fails, a reader that went away
        for one: whatever writes next is not writing inside the block.
        """
        self._drain()
        self._redactor.keep_controls = True
        try:
            yield
        finally:
            try:
                self._drain()
            finally:
                self._redactor.keep_controls = False

    @contextlib.contextmanager
    def structured_output(self) -> Iterator[None]:
        """Print what is written inside the block as the document it is.

        For a JSON or YAML document rendered from a payload that
        :func:`redact_payload` has already been through: every string in
        it is redacted and stripped, and it holds nothing else that came
        from outside. Read again as text, a rendered document is a
        different thing from the strings it holds. A parameter's value
        runs to the next delimiter, and in JSON the next delimiter comes
        after the escapes that follow the value - a newline, the quotation
        mark that ends the string - so rewriting it took those escapes
        with it: text after the value was lost, the document stopped
        parsing, or a Markdown fence inside a string lost its closing line.

        So inside the block neither the parameter rule nor the stripping
        is applied. A registered secret is still replaced wherever it
        appears: that rule touches nothing but the secret's own
        characters, which for a real token are hexadecimal digits and
        never part of a document's structure. What was written before the
        block, and what is written after it, is treated as usual, exactly
        as for :meth:`own_styling`, even when pushing out what the block
        wrote fails.
        """
        self._drain()
        self._redactor.finished = True
        try:
            yield
        finally:
            try:
                self._drain()
            finally:
                self._redactor.finished = False

    @property
    def buffer(self) -> Any:
        return self._binary("buffer")

    @property
    def raw(self) -> Any:
        return self._binary("raw")

    def _binary(self, name: str) -> Any:
        """Return a redacting wrapper for the binary stream *name*.

        Cached per name rather than one wrapper for both: they are
        different streams at different depths, and a wrapper that held
        back part of a write for one of them must not be handed to the
        other.
        """
        underlying = getattr(self._stream, name, None)
        if underlying is None:
            raise AttributeError(name)
        wrapper = self._binary_wrappers.get(name)
        if wrapper is None:
            wrapper = RedactingBytesStream(underlying, secrets=self._secrets)
            self._binary_wrappers[name] = wrapper
        return wrapper

    def write(self, text: Any) -> int:
        if not isinstance(text, str):
            text = str(text)
        emit = self._redactor.feed(text)
        if emit:
            self._stream.write(emit)
        return len(text)

    def writelines(self, lines: Iterable[Any]) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        self._drain()
        self._stream.flush()

    def close(self) -> None:
        self._drain()
        self._stream.close()

    def _drain(self) -> None:
        """Push out anything the redactor is still holding."""
        for wrapper in self._binary_wrappers.values():
            wrapper.flush()
        rest = self._redactor.drain()
        if rest:
            self._stream.write(rest)

    def __getattr__(self, name: str) -> Any:
        # Only reached for attributes this class does not define — and for
        # ``buffer``/``raw`` when the properties above raise, since an
        # AttributeError out of a descriptor falls through to here.
        if name in _UNWRAPPING_ATTRS:
            _refuse_unwrapping(name)
        return getattr(self.__dict__["_stream"], name)


class RedactingBytesStream:
    """The binary half of :class:`RedactingStream`.

    Bytes are decoded with ``surrogateescape``, redacted, and re-encoded
    the same way, so anything that is not a match round-trips unchanged
    even when it is not valid UTF-8 at all. Holding works exactly as it
    does for text, so a secret split across two ``write`` calls is caught
    here too. Control sequences are not removed here; see
    :class:`RedactingStream` for why.

    Answers ``buffer``/``raw``/``detach`` exactly as the text wrapper
    does, which is what makes ``sys.stdout.buffer.raw`` a wrapper rather
    than a file object: this class sits one level down from the text
    facade, and delegating there would simply move the bypass instead of
    closing it.
    """

    def __init__(self, stream: Any, *, secrets: Sequence[str] | None = None):
        self._stream = stream
        self._secrets = None if secrets is None else tuple(secrets)
        self._redactor = _HoldingRedactor(secrets)
        self._binary_wrappers: dict[str, RedactingBytesStream] = {}

    @property
    def buffer(self) -> Any:
        return self._binary("buffer")

    @property
    def raw(self) -> Any:
        return self._binary("raw")

    def _binary(self, name: str) -> Any:
        underlying = getattr(self._stream, name, None)
        if underlying is None:
            raise AttributeError(name)
        wrapper = self._binary_wrappers.get(name)
        if wrapper is None:
            wrapper = RedactingBytesStream(underlying, secrets=self._secrets)
            self._binary_wrappers[name] = wrapper
        return wrapper

    def write(self, data: Any) -> int:
        if isinstance(data, str):
            raw = data.encode("utf-8", "surrogateescape")
        else:
            raw = bytes(data)
        emit = self._redactor.feed(raw.decode("utf-8", "surrogateescape"))
        if emit:
            self._stream.write(emit.encode("utf-8", "surrogateescape"))
        return len(raw)

    def writelines(self, lines: Iterable[Any]) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        for wrapper in self._binary_wrappers.values():
            wrapper.flush()
        rest = self._redactor.drain()
        if rest:
            self._stream.write(rest.encode("utf-8", "surrogateescape"))
        self._stream.flush()

    def close(self) -> None:
        self.flush()
        self._stream.close()

    def __getattr__(self, name: str) -> Any:
        if name in _UNWRAPPING_ATTRS:
            _refuse_unwrapping(name)
        return getattr(self.__dict__["_stream"], name)


#: The attributes every log record has from the start, and the two a
#: formatter gives it; any other attribute came from a call's ``extra``.
_RECORD_FIELDS = frozenset(
    logging.LogRecord("", logging.NOTSET, "", 0, "", (), None).__dict__,
) | {"message", "asctime"}

#: Set while a credential store is asked to read, write or remove a
#: secret (:func:`withholding_records`): every record made in this context
#: meanwhile is withheld whole.
_withholding: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "worsaga_withholding_records", default=False,
)


class _DiscardedStream(io.TextIOBase):
    """A stream that takes text and keeps none of it.

    The command line puts it in place of a missing stderr: ``print`` given
    ``file=None`` writes to stdout, which is the command's answer. A
    one-time notice treats it as no stream at all, so one dropped here is
    still owed (:func:`worsaga.notices.give_once`).
    """

    encoding = "utf-8"
    errors = "replace"

    def write(self, text: str) -> int:
        return len(text)

    def writable(self) -> bool:
        return True


#: The one there is.
DISCARDED_STREAM = _DiscardedStream()

#: How many blocks of :func:`discarding_prints` this context is inside.
#: Counted, and not set and put back: two that end in the order they began
#: in would put back "inside one", for good.
_discarding: contextvars.ContextVar[int] = contextvars.ContextVar(
    "worsaga_discarding", default=0,
)


#: Every way to read from a stream, of text or of bytes, or to take it away.
_READS = frozenset({
    "read", "read1", "readinto", "readinto1", "readall", "readline",
    "readlines", "peek", "detach",
})


def _nothing_to_read(*_: Any, **__: Any) -> Any:
    raise EOFError("nothing can be asked for here")


class _Gate:
    """A standard stream, shut to a caller whose prints are discarded.

    What anybody else writes to it, on another thread meanwhile or after,
    goes through to the stream behind it. Shut, it also holds nothing to
    read: a library that asks a question where nobody will see it gets no
    answer rather than waiting for one, or taking a line of the MCP
    protocol for it. ``input`` at a real terminal does not come this way,
    and shows its question there.
    """

    def __init__(self, stream: Any) -> None:
        self.stream = stream
        self.users = 0

    def write(self, text: Any) -> int:
        return len(text) if _discarding.get() else self.stream.write(text)

    def writelines(self, lines: Iterable[Any]) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        if not _discarding.get():
            self.stream.flush()

    @property
    def buffer(self) -> Any:
        return _Gate(self.stream.buffer) if _discarding.get() else self.stream.buffer

    @property
    def raw(self) -> Any:
        return _Gate(self.stream.raw) if _discarding.get() else self.stream.raw

    def __iter__(self) -> _Gate:
        return self

    def __next__(self) -> Any:
        if _discarding.get():
            raise StopIteration
        return next(self.stream)

    def __getattr__(self, name: str) -> Any:
        if name in _READS and _discarding.get():
            return _nothing_to_read
        return getattr(self.__dict__["stream"], name)


def is_a_console(stream: Any) -> bool:
    """Whether *stream* is a Windows console, which is what a person types into.

    Only a console has a console mode. The NUL device answers ``isatty``
    with yes as well, and :func:`getpass.getpass` reads the console and not
    stdin, so taken at its word it would wait at the keyboard for something
    that was meant to come from NUL.
    """
    try:
        import ctypes
        import msvcrt

        # A copy of the library's own, whose argument types nobody has set.
        asked = ctypes.WinDLL("kernel32").GetConsoleMode
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno()))
        return bool(asked(handle, ctypes.byref(ctypes.c_uint32())))
    except (AttributeError, ImportError, OSError, ValueError):
        return False


_gates_lock = threading.Lock()


@contextlib.contextmanager
def discarding_prints() -> Iterator[None]:
    """Drop what this context prints while the block runs.

    For a call into a library that may print. Stdout is where a command's
    answer goes, and the MCP server's protocol: one line of somebody
    else's in front of a JSON document leaves something that is not JSON.
    Dropped rather than sent to stderr, and stderr is shut as well,
    because a credential store may print what it was asked for before
    anything has registered it.

    ``sys.stdout`` belongs to the whole process, and only this context's
    use of it is stopped (:class:`_Gate`). The gates go up with the first
    block that needs them and come down with the last.
    """
    _discarding.set(_discarding.get() + 1)
    passed: list[tuple[str, _Gate]] = []
    with _gates_lock:
        for name in ("stdout", "stderr", "stdin"):
            stream = getattr(sys, name)
            if stream is None:
                continue
            gate = stream if isinstance(stream, _Gate) else _Gate(stream)
            setattr(sys, name, gate)
            if name == "stdin" and sys.__stdin__ is stream and is_a_console(stream):
                # On Windows getpass asks at the console while these are the
                # same, whether anybody is there or not: started by another
                # program, it would wait for ever.
                sys.__stdin__ = gate  # type: ignore[assignment,misc]
            gate.users += 1
            passed.append((name, gate))
    try:
        yield
    finally:
        _discarding.set(max(0, _discarding.get() - 1))
        with _gates_lock:
            for name, gate in passed:
                gate.users -= 1
                if gate.users:
                    continue
                if getattr(sys, name) is gate:
                    setattr(sys, name, gate.stream)
                if name == "stdin" and sys.__stdin__ is gate:
                    sys.__stdin__ = gate.stream  # type: ignore[misc]


@contextlib.contextmanager
def withholding_records() -> Iterator[None]:
    """Withhold every log record made in this context while the block runs.

    For a call that can log a secret before anything could register it:
    a credential-store backend asked for a token may log the value it is
    about to return, or log it and then raise, and the redactor learns
    the value only once the call is over. A record made meanwhile, by any
    logger, keeps its level and its logger's name and says nothing else:
    its message, arguments, traceback, stack and ``extra`` fields are all
    replaced. Records other threads make meanwhile are cleaned as usual.

    The logging hooks are installed for the block (shared with any that
    are already in place, see :func:`install_log_redaction`), so this
    holds whether or not a command or a session has installed them.
    """
    handle = install_log_redaction()
    marker = _withholding.set(True)
    try:
        yield
    finally:
        _withholding.reset(marker)
        handle.remove()


class RedactingLogFilter(logging.Filter):
    """Redacts every log record, message and traceback alike.

    The stream wrappers cannot cover logging on their own. A handler that
    captured ``sys.stderr`` when it was constructed keeps writing to the
    real stream no matter what is installed afterwards — which is exactly
    what the MCP server's own ``RichHandler`` does, since FastMCP
    configures logging at import. Meanwhile the orchestrators log raw
    exception text (``sync fetch failed for %s: %s``), and a Moodle error
    payload quoting the request back is precisely how a token gets into
    one.

    Attached to a *handler* rather than a logger, so it applies to
    everything that handler emits, including records that propagated up
    from a child logger.

    A record is made fit to leave (:func:`fit_to_leave`) rather than only
    redacted, for the same reason the handlers are filtered at all: the
    message quotes what a server said, and a handler holding the original
    stream writes control sequences and direction overrides from it to the
    terminal as they came. The arguments, the message as interpolated from
    them, every field a call added through ``extra``, the formatted
    traceback and the stack are each cleaned. The exception itself is then
    taken off the record, because a handler that draws its traceback from
    the exception object - FastMCP's own does - would otherwise print it
    from there, past everything done here; the handler prints the cleaned
    traceback text instead. A record that cannot be cleaned is withheld.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        _clean_or_withhold(record)
        return True


#: Stands in for a log message that could not be cleaned. Says nothing
#: about what it replaced.
_RECORD_WITHHELD = "(log message withheld: it could not be redacted)"

#: Stands in for a log message made while a credential store was asked for
#: a secret (:func:`withholding_records`).
_RECORD_WITHHELD_ASKING = (
    "(log message withheld: it was made while the credential store was "
    "being read or written)"
)

#: Stands in for a withheld record's ``extra`` fields, which a formatter
#: may name and must still find.
_FIELD_WITHHELD = "(withheld)"


def _fit_value(value: Any) -> Any:
    """*value* as a log record may carry it: its text fit to leave.

    Text is made fit to leave. Anything else is left as it is unless the
    text it formats as holds something to strike, when that cleaned text
    stands in for it: a format such as ``%.24s`` shows only the start of
    what it is given, and a secret cut short there is one no later look
    at the message can recognise.

    Its text both ways: what ``str()`` gives, and what ``repr()`` gives,
    which a format asks for with ``%r`` and which can say far more - a
    decode error shows the bytes it could not decode only there. One that
    holds something to strike either way is not kept.
    """
    if isinstance(value, str):
        return fit_to_leave(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = str(value)
    cleaned = fit_to_leave(text)
    if cleaned != text:
        return cleaned
    shown = repr(value)
    return value if fit_to_leave(shown) == shown else cleaned


def _clean_record(record: logging.LogRecord) -> None:
    """Make *record* fit to leave, in place: what every log hook here does.

    The arguments before they are interpolated, so a format that shows
    part of one cannot cut a secret short of being recognised; the
    message as interpolated; every field ``extra`` gave it; the formatted
    traceback and the stack; then the exception itself comes off (see
    :class:`RedactingLogFilter`). Raises when the record cannot be
    formatted, for the caller to withhold it. A record made while records
    are withheld (:func:`withholding_records`) is withheld here. Running
    it on a record it has already cleaned changes nothing.
    """
    if _withholding.get():
        _withhold(record.__dict__, _RECORD_WITHHELD_ASKING)
        return
    args = record.args
    if isinstance(args, tuple):
        record.args = tuple(_fit_value(arg) for arg in args)
    elif isinstance(args, Mapping):
        record.args = {key: _fit_value(arg) for key, arg in args.items()}
    if not isinstance(record.msg, str):
        # An object logged as the message itself, as ``logger.error(exc)``
        # does. A format can show it as it is (``%(msg)r``) as well as the
        # text it interpolates to, and its representation can say more.
        record.msg = _fit_value(record.msg)
    message = record.getMessage()
    cleaned = fit_to_leave(message)
    if cleaned != message:
        record.msg = cleaned
        # The message is already interpolated; leaving the arguments
        # would interpolate it a second time.
        record.args = None
    fields = record.__dict__
    for name in [name for name in fields if name not in _RECORD_FIELDS]:
        dict.__setitem__(fields, name, _fit_value(fields[name]))
    if record.exc_info and not record.exc_text:
        record.exc_text = "".join(
            traceback.format_exception(*record.exc_info)
        )
    if record.exc_text:
        record.exc_text = fit_to_leave(record.exc_text)
        record.exc_info = None
    if getattr(record, "stack_info", None):
        record.stack_info = fit_to_leave(record.stack_info)


def _withhold(fields: dict[str, Any], text: str = _RECORD_WITHHELD) -> None:
    """Replace everything a record's attributes *fields* say with *text*."""
    for name in [name for name in fields if name not in _RECORD_FIELDS]:
        dict.__setitem__(fields, name, _FIELD_WITHHELD)
    for name, value in (
        ("msg", text), ("args", None), ("exc_info", None),
        ("exc_text", None), ("stack_info", None),
    ):
        dict.__setitem__(fields, name, value)


def _clean_or_withhold(record: logging.LogRecord) -> None:
    """Clean *record*, or withhold it whole when it cannot be cleaned."""
    try:
        _clean_record(record)
    except Exception:
        _withhold(record.__dict__)


class _CleaningRecordDict(dict):
    """A log record's attributes, cleaning each one ``extra`` adds.

    ``Logger.makeRecord`` gives a record the fields a call passed in
    ``extra`` after the record factory has returned it, assigning them to
    the record's ``__dict__`` one item at a time: the one part of making a
    record that no factory sees, and so the one that reached a handler of
    a logger that does not propagate as it was given. A record the factory
    makes carries this dict, so each such field is made fit to leave as it
    is added (withheld, while records are), whichever handler the record
    goes to. A field that cannot be cleaned withholds the whole record.
    Everything else reads and writes it as the plain dict it is.
    """

    __slots__ = ()

    def __setitem__(self, key: str, value: Any) -> None:
        if _withholding.get():
            value = _FIELD_WITHHELD
        else:
            try:
                value = _fit_value(value)
            except Exception:
                value = _FIELD_WITHHELD
                _withhold(self)
        super().__setitem__(key, value)


class _RecordFactory:
    """Cleans every log record as it is made, while anything holds it.

    The filters cover the handlers they are attached to, and a record that
    never reaches one of those - a named logger with ``propagate`` off and
    a handler of its own, configured by a host or a library - went out as
    it was logged. The factory is where every logger makes its records,
    whoever configured it and whenever its handler was added, so a record
    made here is clean before any handler sees it. That is why it is used
    rather than walking the handlers: a walk sees only the handlers that
    exist when it runs, and would have to put filters on, and take them
    off again, in loggers somebody else owns.

    It wraps the factory that was installed before it, so a host's own
    factory still makes the record. Once nothing holds it, it passes every
    record through as made: it may still be in the chain, under a factory
    installed after it, and taking it out from there is not this module's
    to do.

    A record whose cleaning fails is withheld rather than let through or
    left to break the call that logged it. So is one that what a holder
    asked for besides (see :func:`install_log_redaction`) fails on.
    """

    def __init__(self, previous: Any):
        self.previous = previous
        self.holders: set[LogRedaction] = set()

    def __call__(self, *args: Any, **kwargs: Any) -> logging.LogRecord:
        record = self.previous(*args, **kwargs)
        holders = list(self.holders)
        if holders:
            _clean_or_withhold(record)
            for holder in holders:
                if holder._also is None:
                    continue
                try:
                    holder._also(record)
                except Exception:
                    _withhold(record.__dict__)
            try:
                record.__dict__ = _CleaningRecordDict(record.__dict__)
            except (AttributeError, TypeError):
                # A record of a host's own kind that keeps no ordinary
                # attribute dict: its extra fields are cleaned by the
                # filters alone.
                pass
        return record


def _past_retired(factory: Any) -> Any:
    """Return *factory*, or what it wraps if it is one of ours that nothing holds.

    A factory of this module's that was left in the chain (see
    :class:`_RecordFactory`) is stepped over when the chain is next
    rebuilt, rather than kept there passing records through for good.
    """
    while isinstance(factory, _RecordFactory) and not factory.holders:
        factory = factory.previous
    return factory


class _Attachment:
    """A filter this module put on one target, and the handles relying on it."""

    __slots__ = ("holders", "log_filter", "target")

    def __init__(self, target: Any, log_filter: RedactingLogFilter):
        self.target = target
        self.log_filter = log_filter
        self.holders: set[LogRedaction] = set()


#: Guards the logging hooks below. The secret registry has its own lock.
_hooks_lock = threading.Lock()
#: Every filter this module has on a target, with who relies on it.
_attachments: list[_Attachment] = []
#: Every handle not yet removed.
_open_handles: set[LogRedaction] = set()

_log = logging.getLogger(__name__)


class LogRedaction:
    """What one :func:`install_log_redaction` put on, and the way to take it off.

    :meth:`remove` (or leaving a ``with`` block) takes off what this
    installation relies on and nothing else. A filter or a record factory
    another installation still holds stays until that one is removed too,
    and a filter somebody else put on was never this module's to take.
    Removing twice is harmless.
    """

    def __init__(
        self, also: Callable[[logging.LogRecord], None] | None = None,
    ) -> None:
        self._attachments: list[_Attachment] = []
        self._factory: _RecordFactory | None = None
        self._also = also

    def remove(self) -> None:
        """Detach what this installation put on, as far as nothing else holds it."""
        left_in_place = False
        with _hooks_lock:
            if self not in _open_handles:
                return
            _open_handles.discard(self)
            for attachment in self._attachments:
                attachment.holders.discard(self)
                if not attachment.holders:
                    attachment.target.removeFilter(attachment.log_filter)
                    if attachment in _attachments:
                        _attachments.remove(attachment)
            self._attachments = []
            factory, self._factory = self._factory, None
            if factory is not None:
                factory.holders.discard(self)
                if not factory.holders:
                    if logging.getLogRecordFactory() is factory:
                        logging.setLogRecordFactory(
                            _past_retired(factory.previous),
                        )
                    else:
                        left_in_place = True
        if left_in_place:
            _log.debug(
                "another log record factory was installed over the one "
                "that redacts; it was left in place and now passes records "
                "through unchanged",
            )

    def __enter__(self) -> LogRedaction:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.remove()


def _attachment_for(target: Any) -> _Attachment | None:
    """Return this module's live attachment on *target*, if it has one.

    One whose filter somebody has taken off the target since is forgotten,
    so the target is looked at afresh.
    """
    for attachment in _attachments:
        if attachment.target is target:
            if attachment.log_filter in getattr(target, "filters", []):
                return attachment
            _attachments.remove(attachment)
            return None
    return None


def install_log_redaction(
    also: Callable[[logging.LogRecord], None] | None = None,
) -> LogRedaction:
    """Redact every log record made until the returned handle is removed.

    Two hooks, and the handle holds both:

    - a log record factory (:class:`_RecordFactory`), which cleans every
      record any logger makes, whether or not it would reach a handler
      filtered here - a named logger that does not propagate, with a
      handler of its own, included;
    - :class:`RedactingLogFilter` on the root logger's handlers (FastMCP
      installs one at import), the root logger itself, and
      ``logging.lastResort`` - the handler that prints a warning when
      nothing else is configured, which is the CLI's normal case. These
      also catch a record made before the factory was installed, or by
      something that builds records without it.

    What is already there is shared rather than doubled: installing again
    while an earlier handle is held adds that handle as one more holder of
    the same filters and factory, so nothing is redacted twice and nothing
    comes off while either still needs it. A target that already carries a
    :class:`RedactingLogFilter` somebody else attached is left alone. It
    is covered, and it is not this module's to take off again.

    *also*, when given, is called with every record the factory makes
    while this handle is held, once the record is cleaned: whatever else
    the holder keeps out of what is logged, for as long as it holds it.
    A record it raises on is withheld.
    """
    handle = LogRedaction(also)
    root = logging.getLogger()
    targets: list[Any] = [root, *root.handlers]
    if logging.lastResort is not None:
        targets.append(logging.lastResort)
    with _hooks_lock:
        for target in targets:
            attachment = _attachment_for(target)
            if attachment is None:
                if any(
                    isinstance(existing, RedactingLogFilter)
                    for existing in getattr(target, "filters", [])
                ):
                    continue
                attachment = _Attachment(target, RedactingLogFilter())
                target.addFilter(attachment.log_filter)
                _attachments.append(attachment)
            attachment.holders.add(handle)
            handle._attachments.append(attachment)
        current = logging.getLogRecordFactory()
        if isinstance(current, _RecordFactory) and current.holders:
            factory = current
        else:
            factory = _RecordFactory(_past_retired(current))
            logging.setLogRecordFactory(factory)
        factory.holders.add(handle)
        handle._factory = factory
        _open_handles.add(handle)
    return handle


def remove_log_redaction(handle: LogRedaction | None = None) -> None:
    """Take off what *handle* put on; with no handle, all this module's hooks.

    With a handle this is :meth:`LogRedaction.remove`, and it is what the
    CLI and the MCP server use. Without one it is a reset, for tests:
    every handle not yet removed is removed. A filter somebody else
    attached is still never touched.
    """
    if handle is not None:
        handle.remove()
        return
    with _hooks_lock:
        handles = list(_open_handles)
    for each in handles:
        each.remove()


__all__ = [
    "MAX_DECODE_PASSES",
    "MAX_SERVER_TEXT_CHARS",
    "MIN_SECRET_LENGTH",
    "REDACTED",
    "STREAM_HOLD_CHARS",
    "LogRedaction",
    "RedactingBytesStream",
    "RedactingLogFilter",
    "RedactingStream",
    "SecretOwner",
    "decoded_readings",
    "fit_to_leave",
    "forget_secrets",
    "hold_apart",
    "install_log_redaction",
    "known_secrets",
    "own_secrets",
    "redact_payload",
    "redact_server_text",
    "redact_text",
    "redact_url",
    "remember_secret",
    "remove_log_redaction",
    "secret_forms",
    "withholding_records",
]
