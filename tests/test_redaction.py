"""The token never leaves: redaction at every Worsaga boundary.

Three kinds of test here.

The *unit* tests pin the primitive: which spellings of a secret are
matched, what a credential-bearing query parameter looks like, and how the
stream wrapper behaves when a value is split across two writes.

The *property sweep* drives every CLI command and every MCP tool against a
client that has woven the sentinel token into its responses — into URL
fields, into prose fields, and into the error messages a failure carries.
Injecting it is the point: a sweep that merely configures a token the demo
dataset never mentions proves nothing, because the assertion passes
whether or not any redaction happens at all.

The *regression* tests cover the specific paths that were found leaking:
a token read from standard input, a value split across writes, the binary
``.buffer`` beneath a text stream, a mapping *key*, an argument-validation
failure inside FastMCP, a logged exception, the traceback of an exception
nothing expected, and the storage boundary. And one that leaked nothing
but cost a file its name: a name struck in place, which every later pass
used to cut short.
"""

import asyncio
import io
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from worsaga import redact
from worsaga.materials import material_display_name
from worsaga.redact import (
    MAX_DECODE_PASSES,
    MAX_SERVER_TEXT_CHARS,
    REDACTED,
    RedactingBytesStream,
    RedactingStream,
    decoded_readings,
    fit_to_leave,
    install_log_redaction,
    known_secrets,
    redact_payload,
    redact_server_text,
    redact_text,
    redact_url,
    remember_secret,
    remove_log_redaction,
)

#: Distinctive enough that a substring match is meaningful, and long
#: enough to clear MIN_SECRET_LENGTH.
SENTINEL = "SENTINELtok3n-nEVER-print-me-42"

#: A second sentinel containing characters ``urlencode`` actually escapes,
#: so the encoded-spelling rules have something to bite on.
ESCAPED_SENTINEL = "abc+def/ghi=jkl mno~SENTINEL2"

#: A value shaped exactly like a Moodle token — thirty-two lowercase hex
#: characters — for the argv rule that keys on that shape. Assembled from
#: pieces rather than written out: ``scripts/audit_public_release.sh``
#: fails on any credential-shaped literal in a tracked file, which is
#: precisely what a real token looks like. Obviously synthetic either way.
HEX_SENTINEL = "dead" + "beef" * 6 + "cafe"

_PCT = re.compile(r"%[0-9A-Fa-f]{2}")

#: Repository root, for the tests that run a real child process.
_REPO_ROOT = Path(__file__).resolve().parents[1]


def _lower_escapes(text: str) -> str:
    return _PCT.sub(lambda match: match.group(0).lower(), text)


def _escaped(text: str, depth: int, *, upper: bool = False) -> str:
    """Return *text* percent-encoded *depth* times, every character escaped.

    The first layer escapes every character, including the ones nothing
    would normally escape (``%61`` for ``a``); each further layer escapes
    the escapes. Depth 0 is the text as it stands.
    """
    if depth <= 0:
        return text
    digits = "%{:02X}" if upper else "%{:02x}"
    spelled = "".join(digits.format(byte) for byte in text.encode())
    for _ in range(depth - 1):
        spelled = spelled.replace("%", "%25")
    return spelled


#: Depths the sweeps walk: as written, the layers the literal rules always
#: knew, and on past the bound the decoder stops at.
ENCODING_DEPTHS = tuple(range(MAX_DECODE_PASSES + 4))


def _gives_up(text: str, secret: str) -> bool:
    """Whether *text* yields *secret* under any amount of percent-decoding."""
    reading = str(text)
    for _ in range(64):
        if secret in reading:
            return True
        decoded = urllib.parse.unquote(reading)
        if decoded == reading:
            return False
        reading = decoded
    raise AssertionError("the text was still decoding after 64 passes")


@pytest.fixture
def armed():
    """Arm the redactor the way MoodleConfig does when a client is built."""
    remember_secret(SENTINEL)
    assert SENTINEL in known_secrets()
    return SENTINEL


# ── The primitive ─────────────────────────────────────────────────


class TestRedactText:
    def test_replaces_the_raw_secret(self, armed):
        assert redact_text(f"token is {SENTINEL}!") == f"token is {REDACTED}!"

    @pytest.mark.parametrize(
        "spelling",
        ["raw", "quote", "quote_lower", "quote_plus", "quote_plus_lower",
         "double", "double_lower"],
    )
    def test_replaces_every_encoded_spelling(self, spelling):
        remember_secret(ESCAPED_SENTINEL)
        quoted = urllib.parse.quote(ESCAPED_SENTINEL, safe="")
        forms = {
            "raw": ESCAPED_SENTINEL,
            "quote": quoted,
            "quote_lower": _lower_escapes(quoted),
            "quote_plus": urllib.parse.quote_plus(ESCAPED_SENTINEL),
            "quote_plus_lower": _lower_escapes(
                urllib.parse.quote_plus(ESCAPED_SENTINEL)
            ),
            "double": urllib.parse.quote(quoted, safe=""),
            "double_lower": _lower_escapes(
                urllib.parse.quote(quoted, safe="")
            ),
        }
        value = forms[spelling]
        cleaned = redact_text(f"leak {value} end")
        assert value not in cleaned
        assert REDACTED in cleaned

    @pytest.mark.parametrize("name", ["token", "wstoken", "access_token", "sesskey"])
    def test_strips_a_credential_parameter_whatever_its_value(self, name):
        url = f"https://moodle.example.edu/x.php?{name}=SOMEONEELSESVALUE&a=1"
        cleaned = redact_text(url)
        assert "SOMEONEELSESVALUE" not in cleaned
        assert f"{name}={REDACTED}" in cleaned
        assert "a=1" in cleaned

    def test_strips_an_encoded_parameter_nested_in_another_url(self):
        inner = "https%3A%2F%2Fmoodle.example.edu%2Ff.php%3Ftoken%3DHIDEME%26p%3D2"
        cleaned = redact_text(f"https://moodle.example.edu/go?next={inner}")
        assert "HIDEME" not in cleaned
        assert "%26p%3D2" in cleaned

    def test_strips_a_double_encoded_parameter(self):
        cleaned = redact_text("go?u=x%253Ftoken%253DHIDEME%2526p%253D2")
        assert "HIDEME" not in cleaned

    def test_strips_a_lowercase_encoded_parameter(self):
        cleaned = redact_text("go?u=x%3ftoken%3dHIDEME%26p%3d2")
        assert "HIDEME" not in cleaned
        assert "%26p%3d2" in cleaned

    def test_leaves_ordinary_text_alone(self, armed):
        text = "Week 3: elasticity and consumer surplus. See page 12."
        assert redact_text(text) == text

    def test_a_suffix_that_is_not_a_parameter_name_is_left_alone(self):
        assert redact_text("notatokenbutasuffix=keepme") == (
            "notatokenbutasuffix=keepme"
        )

    def test_a_long_identifier_run_does_not_take_quadratic_time(self):
        """An unbounded name prefix made this pattern explode.

        Every position in a long run of identifier characters expanded to
        the end of the run and backtracked hunting for the keyword, so a
        100 kB write — one page of extracted course text, or a base64
        blob — cost minutes of CPU at an output boundary that runs on
        every print.
        """
        import time

        blob = "x" * 200_000
        start = time.perf_counter()
        assert redact_text(blob) == blob
        assert time.perf_counter() - start < 2.0

    def test_a_long_prefix_before_a_real_parameter_still_matches(self):
        cleaned = redact_text("a" * 50_000 + "?wstoken=HIDEME&x=1")
        assert "HIDEME" not in cleaned
        assert cleaned.endswith(f"?wstoken={REDACTED}&x=1")

    def test_a_short_value_is_never_registered(self):
        assert remember_secret("abc") is False
        assert remember_secret("") is False
        assert remember_secret(None) is False

    def test_a_value_with_an_internal_line_break_is_never_registered(self):
        """No token spans a line, and the stream wrapper relies on that.

        Its newline shortcut — emit a completed line at once — is only
        sound while no registered secret can contain one, so the registry
        refuses such a value rather than leaving it to be noticed later.
        """
        assert remember_secret("first line\nsecond line here") is False
        assert remember_secret("carriage\rreturn value") is False
        assert known_secrets() == ()

    def test_surrounding_whitespace_is_stripped_not_refused(self):
        """A trailing newline is how a token normally arrives.

        Piped through ``--token-stdin``, read from a file, pasted into an
        environment variable: refusing those would leave a real credential
        unregistered for no security gain. The invariant the stream
        wrapper needs is only that no *registered* secret contains a line
        break, and stripping first gives exactly that.
        """
        assert remember_secret("\n  TOKENVALUE123 \n") is True
        assert known_secrets() == ("TOKENVALUE123",)
        assert redact_text("using TOKENVALUE123 now") == f"using {REDACTED} now"

    def test_a_secret_that_cannot_be_percent_encoded_still_registers(self):
        """Arming must not raise, because it happens before the boundary.

        ``os.environ`` and ``sys.argv`` are decoded with ``surrogateescape``,
        so a ``WORSAGA_TOKEN`` that is not valid text at all arrives as lone
        surrogates — and ``quote`` refuses to encode those. That raised out
        of ``remember_secret``, which the CLI calls while installing its
        output wrappers, so the failure printed against a bare stderr and
        carried the whole value in its exception object. The encoded
        spellings are simply skipped: a value that cannot be encoded cannot
        arrive encoded either.
        """
        redact.forget_secrets()
        unencodable = "\udcff" * 12
        assert remember_secret(unencodable) is True
        # No ``token=`` in the text, so this is the exact-secret rule
        # answering rather than the parameter rule.
        assert redact_text(f"got {unencodable} back") == f"got {REDACTED} back"

    def test_an_empty_configured_token_redacts_nothing(self):
        redact.forget_secrets()
        assert redact_text("plain text") == "plain text"


class TestRedactPayload:
    def test_walks_nested_containers(self, armed):
        payload = {
            "a": [{"b": ("x", f"?token={SENTINEL}")}],
            "n": 3,
            "none": None,
            "flag": True,
        }
        cleaned = redact_payload(payload)
        assert SENTINEL not in json.dumps(cleaned, default=str)
        assert cleaned["n"] == 3
        assert cleaned["none"] is None
        assert cleaned["flag"] is True

    def test_keeps_container_types(self, armed):
        cleaned = redact_payload({"t": ("a",), "s": {"b"}, "l": ["c"]})
        assert isinstance(cleaned["t"], tuple)
        assert isinstance(cleaned["s"], set)
        assert isinstance(cleaned["l"], list)

    def test_keys_are_left_alone_by_default(self, armed):
        """The storage boundary drops such a key instead of rewriting it."""
        cleaned = redact_payload({SENTINEL: "v"})
        assert SENTINEL in cleaned

    def test_keys_are_redacted_when_asked(self, armed):
        cleaned = redact_payload({SENTINEL: "v"}, redact_keys=True)
        assert SENTINEL not in json.dumps(cleaned)
        assert cleaned == {REDACTED: "v"}

    def test_nested_keys_are_redacted_too(self, armed):
        payload = {"outer": [{f"?wstoken={SENTINEL}": {"deep": "x"}}]}
        cleaned = redact_payload(payload, redact_keys=True)
        assert SENTINEL not in json.dumps(cleaned)


class TestRedactingStream:
    def _sink(self):
        return io.StringIO()

    def test_redacts_on_write(self, armed):
        sink = self._sink()
        stream = RedactingStream(sink)
        stream.write(f"the token is {SENTINEL}\n")
        assert SENTINEL not in sink.getvalue()
        assert REDACTED in sink.getvalue()

    @pytest.mark.parametrize("split", [1, 5, 10, 20, 30])
    def test_a_secret_split_across_writes_is_still_caught(self, armed, split):
        """print('a', token) is three writes, not one."""
        sink = self._sink()
        stream = RedactingStream(sink)
        stream.write("prefix ")
        stream.write(SENTINEL[:split])
        stream.write(SENTINEL[split:])
        stream.write("\n")
        stream.flush()
        assert SENTINEL not in sink.getvalue()
        assert sink.getvalue() == f"prefix {REDACTED}\n"

    def test_a_secret_split_one_character_at_a_time(self, armed):
        sink = self._sink()
        stream = RedactingStream(sink)
        for char in SENTINEL:
            stream.write(char)
        stream.flush()
        assert SENTINEL not in sink.getvalue()

    def test_held_text_is_not_lost(self, armed):
        """Whatever is held back must still arrive, on flush at the latest."""
        sink = self._sink()
        stream = RedactingStream(sink)
        stream.write("no newline here")
        stream.flush()
        assert sink.getvalue() == "no newline here"

    def test_output_is_not_delayed_past_a_line(self, armed):
        """A completed line goes out immediately; watch streams NDJSON."""
        sink = self._sink()
        stream = RedactingStream(sink)
        stream.write('{"cycle": 1}\n')
        assert sink.getvalue() == '{"cycle": 1}\n'

    def test_the_held_tail_stays_bounded(self, armed):
        sink = self._sink()
        stream = RedactingStream(sink)
        stream.write("x" * 100_000)
        assert len(sink.getvalue()) >= 100_000 - redact.STREAM_HOLD_CHARS - 64

    def test_a_value_longer_than_the_hold_does_not_survive_the_cut(self, armed):
        """The bounded hold used to be a hole, not just a bound.

        One write of a ``token=`` parameter whose value is longer than
        :data:`redact.STREAM_HOLD_CHARS` was cut before it was scanned:
        the head matched and printed ``access_token=***``, and the tail —
        the last 512 characters of the raw value — went out on the next
        flush as ordinary text.
        """
        value = "A" * 600
        sink = self._sink()
        stream = RedactingStream(sink)
        stream.write(f"?access_token={value}")
        stream.flush()
        output = sink.getvalue()
        assert "A" * 10 not in output
        assert output == f"?access_token={REDACTED}"

    def test_a_secret_is_not_split_by_the_overflow_cut(self, armed):
        """The same hole, reassembling a *registered* secret in the output.

        A secret followed by enough characters to overflow the hold put
        the front of it in the emitted head and the rest in the tail. The
        two fragments arrive contiguously, so the complete token appears
        in the reader's terminal even though neither half matched.
        """
        sink = self._sink()
        stream = RedactingStream(sink)
        stream.write(SENTINEL + "z" * 500)
        stream.flush()
        output = sink.getvalue()
        assert SENTINEL not in output
        for start in range(len(SENTINEL) - 10 + 1):
            assert SENTINEL[start:start + 10] not in output
        assert output == REDACTED + "z" * 500

    def test_a_parameter_name_split_across_writes_is_still_caught(self, armed):
        sink = self._sink()
        stream = RedactingStream(sink)
        stream.write("?access_tok")
        stream.write("en=SECRETVALUE12345&x=1\n")
        assert "SECRETVALUE" not in sink.getvalue()
        assert sink.getvalue() == f"?access_token={REDACTED}&x=1\n"

    def test_streamed_output_equals_one_shot_for_a_real_token(self):
        """The guarantee, stated as an equality and checked exhaustively.

        A Moodle web-service token is 32 characters on one line with no
        parameter delimiter. For such a secret the streamed result is the
        one-shot result, however the writes happen to be chopped up. (The
        fixture keeps the length and shape but is deliberately not
        hex-shaped, so the release audit's credential scanner never
        mistakes it for a real token.)
        """
        token = "faketokenfaketokenfaketoken00001"
        remember_secret(token)
        text = (
            "GET https://moodle.example.edu/webservice/rest/server.php"
            f"?wstoken={token}&wsfunction=core_webservice_get_site_info\n"
            f"retrying with {token}\n"
        )
        expected = redact_text(text)
        assert token not in expected
        for size in range(1, len(text) + 1):
            sink = self._sink()
            stream = RedactingStream(sink)
            for start in range(0, len(text), size):
                stream.write(text[start:start + size])
            stream.flush()
            assert sink.getvalue() == expected, f"chunk size {size}"

    def test_rescanning_already_redacted_text_changes_nothing(self, armed):
        """The held tail is scanned again on the next write.

        That is only safe because redaction is idempotent on its own
        output: ``***`` matches nothing, and a re-scanned ``name=***``
        collapses to itself rather than growing.
        """
        text = f"a {REDACTED} b ?wstoken={REDACTED} c\n"
        assert redact_text(text) == text
        sink = self._sink()
        stream = RedactingStream(sink)
        for char in text:
            stream.write(char)
        stream.flush()
        assert sink.getvalue() == text

    def test_reports_the_length_the_caller_wrote(self, armed):
        text = f"x{SENTINEL}"
        assert RedactingStream(self._sink()).write(text) == len(text)

    def test_delegates_unknown_attributes(self):
        class _Sink:
            encoding = "utf-8"

            def isatty(self):
                return False

        stream = RedactingStream(_Sink())
        assert stream.encoding == "utf-8"
        assert stream.isatty() is False

    def test_still_delegates_what_its_callers_actually_need(self, tmp_path):
        """A guard on the denial below: it must not close the front door.

        ``isatty`` is how the banner decides whether to draw and how rich
        decides whether it is on a terminal; ``fileno`` is how terminal
        width is measured and how pytest's capture machinery recognises
        the stream; ``encoding`` and ``name`` are read by both. Delegating
        those is the whole reason attribute access falls through at all.
        """
        real = (tmp_path / "delegated.txt").open("w", encoding="utf-8")
        try:
            stream = RedactingStream(real)
            assert stream.isatty() is False
            assert stream.fileno() == real.fileno()
            assert stream.encoding == real.encoding
            assert stream.name == real.name
            assert stream.writable() is True
        finally:
            real.close()

    @pytest.mark.parametrize(
        "handle",
        [lambda stream: stream.buffer, lambda stream: stream.buffer.raw],
        ids=["buffer", "buffer.raw"],
    )
    def test_no_handle_it_hands_out_writes_past_it(self, armed, tmp_path,
                                                   handle):
        """Whatever the wrapper returns must redact too, at any depth.

        ``.buffer`` was wrapped from the start and ``.buffer.raw`` was
        not: the binary wrapper delegated unknown attributes straight
        through, so one more dot reached the real file object and wrote
        the token to it verbatim. Driven against a genuine file rather
        than a stand-in, because the chain being tested — TextIOWrapper,
        BufferedWriter, FileIO — is the one ``sys.stdout`` actually has.
        """
        path = tmp_path / "handles.txt"
        real = path.open("w", encoding="utf-8")
        try:
            stream = RedactingStream(real)
            target = handle(stream)
            assert isinstance(target, redact.RedactingBytesStream)
            target.write(f"through it: {SENTINEL}\n".encode())
            target.flush()
            stream.flush()
        finally:
            real.close()

        written = path.read_text(encoding="utf-8")
        assert SENTINEL not in written
        assert REDACTED in written

    def test_the_stream_underneath_is_never_handed_back(self, tmp_path):
        """Every attribute that would unwrap this is answered, not passed on.

        ``buffer`` and ``raw`` come back wrapped, on the binary facade as
        well as the text one. ``detach`` — which returns the stream
        underneath *and* invalidates its wrapper in the same move — is
        refused, with AttributeError deliberately, so a caller
        feature-detecting it with ``hasattr`` takes its fallback path
        rather than dying on an exception it never expected. Nothing in
        the package or in anything it depends on calls it.
        """
        real = (tmp_path / "underlying.txt").open("w", encoding="utf-8")
        try:
            stream = RedactingStream(real)
            binary = stream.buffer
            assert binary is not real.buffer
            assert isinstance(binary, redact.RedactingBytesStream)

            nested = binary.raw
            assert nested is not real.buffer.raw
            assert isinstance(nested, redact.RedactingBytesStream)

            assert not hasattr(stream, "detach")
            assert not hasattr(binary, "detach")
            # A text stream has no ``raw`` of its own; asking must not
            # fall through to the wrapped object either.
            assert not hasattr(stream, "raw")
            # ``__enter__`` on a text stream returns the stream itself,
            # so calling it by name unwrapped this. ``with`` never
            # reached it — dunders are looked up on the type, and neither
            # wrapper defines one — and still does not.
            assert not hasattr(stream, "__enter__")
            # Python 3.11 raises TypeError for an object that is not a
            # context manager; 3.10 raised AttributeError.
            with pytest.raises((TypeError, AttributeError)):
                with stream:
                    pass
        finally:
            real.close()

    def test_it_no_longer_offers_the_stream_it_wraps(self, tmp_path):
        """``raw_stream`` returned the real file, and had no callers at all.

        It contradicted the paragraph above it — ``buffer`` and ``raw``
        were withheld because handing out the underlying stream is a
        documented way past the wrapper, and this handed it out by name.
        Deleted rather than blocked: nothing in the package or the suite
        ever asked for it.
        """
        real = (tmp_path / "no-raw-stream.txt").open("w", encoding="utf-8")
        try:
            assert not hasattr(RedactingStream(real), "raw_stream")
        finally:
            real.close()

    def test_the_binary_buffer_is_wrapped_not_handed_over(self, armed):
        """.buffer used to be a documented way straight past the wrapper."""
        raw = io.BytesIO()

        class _Text:
            buffer = raw

            def write(self, text):
                return len(text)

            def flush(self):
                pass

        stream = RedactingStream(_Text())
        assert stream.buffer is not raw
        stream.buffer.write(f"leaking {SENTINEL}\n".encode())
        stream.buffer.flush()
        assert SENTINEL.encode() not in raw.getvalue()
        assert REDACTED.encode() in raw.getvalue()

    def test_the_binary_buffer_survives_a_split(self, armed):
        raw = io.BytesIO()

        class _Text:
            buffer = raw

            def flush(self):
                pass

        stream = RedactingStream(_Text())
        stream.buffer.write(SENTINEL[:8].encode())
        stream.buffer.write(SENTINEL[8:].encode())
        stream.buffer.flush()
        assert SENTINEL.encode() not in raw.getvalue()

    def test_the_binary_buffer_passes_arbitrary_bytes_through(self, armed):
        raw = io.BytesIO()

        class _Text:
            buffer = raw

            def flush(self):
                pass

        payload = b"\xff\xfe binary \x00 bytes\n"
        stream = RedactingStream(_Text())
        stream.buffer.write(payload)
        stream.buffer.flush()
        assert raw.getvalue() == payload

    def test_a_secret_split_across_the_two_facades_is_a_documented_non_goal(
        self, armed,
    ):
        """Each facade redacts its own writes. They do not share a machine.

        The two tests above prove the property that matters: a secret is
        caught however it is split *within* the text facade, and however
        it is split *within* the binary one. What the two do not share is
        a single byte-level state, so half a secret written as text and
        half as bytes reaches the reader whole — which is what this pins.

        Reviewed and deliberately not built. Nothing writes a secret
        across both: Worsaga's own output is text, and the binary facade
        exists only because ``.buffer`` was otherwise a documented way
        straight past the wrapper. Sharing state between them means
        ordering two independently buffered streams inside the one piece
        of code that must never be subtly wrong, to close a split no
        reachable path produces. If some path ever does produce one, this
        test is what has to change first — and by then the trade has an
        actual caller to be judged against.
        """
        raw = io.BytesIO()

        class _Text:
            buffer = raw

            def write(self, text):
                return raw.write(text.encode())

            def flush(self):
                pass

        stream = RedactingStream(_Text())
        stream.write(SENTINEL[:10])
        stream.flush()
        stream.buffer.write(SENTINEL[10:].encode())
        stream.buffer.flush()
        # Neither half matched anything on its own, so the sink holds the
        # value entire. Current, deliberate behaviour — not an aspiration.
        assert raw.getvalue() == SENTINEL.encode()


class TestLogRedaction:
    def _capture(self):
        """Attach a StringIO handler to the root logger, filtered."""
        sink = io.StringIO()
        handler = logging.StreamHandler(sink)
        handler.setLevel(logging.DEBUG)
        root = logging.getLogger()
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        install_log_redaction()
        return sink, handler

    def _release(self, handler):
        remove_log_redaction()
        logging.getLogger().removeHandler(handler)

    def test_a_logged_message_is_redacted(self, armed):
        sink, handler = self._capture()
        try:
            logging.getLogger("worsaga.sync").warning(
                "sync fetch failed for %s: %s", "grades",
                f"wstoken={SENTINEL} rejected",
            )
        finally:
            self._release(handler)
        assert SENTINEL not in sink.getvalue()
        assert REDACTED in sink.getvalue()

    def test_a_logged_traceback_is_redacted(self, armed):
        sink, handler = self._capture()
        try:
            try:
                raise RuntimeError(f"upstream said wstoken={SENTINEL}")
            except RuntimeError:
                logging.getLogger("worsaga.sync").exception("fetch failed")
        finally:
            self._release(handler)
        assert SENTINEL not in sink.getvalue()

    def test_an_ordinary_message_is_untouched(self):
        sink, handler = self._capture()
        try:
            logging.getLogger("worsaga.sync").warning("nothing secret here")
        finally:
            self._release(handler)
        assert "nothing secret here" in sink.getvalue()

    def test_what_a_holder_asks_for_besides_runs_while_it_holds(self):
        """On every record made, once cleaned. A record it fails on is
        withheld rather than let through, and once the handle is removed
        it is asked about nothing."""
        seen = []

        def also(record):
            seen.append(record.getMessage())
            if "refuse" in record.getMessage():
                raise ValueError("cannot be looked at")

        sink = io.StringIO()
        handler = logging.StreamHandler(sink)
        logging.getLogger().addHandler(handler)
        handle = install_log_redaction(also=also)
        logger = logging.getLogger("worsaga.sync")
        try:
            logger.warning("looked at")
            logger.warning("refuse this one")
        finally:
            handle.remove()
            logging.getLogger().removeHandler(handler)
        logger.warning("after")

        assert seen == ["looked at", "refuse this one"]
        assert "looked at" in sink.getvalue()
        assert "refuse this one" not in sink.getvalue()
        assert "withheld" in sink.getvalue()

    def test_installing_twice_does_not_double_filter(self, armed):
        sink, handler = self._capture()
        try:
            install_log_redaction()
            filters = [
                f for f in handler.filters
                if isinstance(f, redact.RedactingLogFilter)
            ]
            assert len(filters) <= 1
            logging.getLogger("worsaga").warning("plain")
        finally:
            self._release(handler)
        assert sink.getvalue().count("plain") == 1


# ── Text a server chose, read more than one way ───────────────────


class TestDecodedReadings:
    def test_plain_text_has_one_reading(self):
        assert decoded_readings("lecture-04.pdf") == (("lecture-04.pdf",), True)

    def test_each_layer_is_its_own_reading(self):
        readings, converged = decoded_readings("a%252520b")
        assert readings == ("a%252520b", "a%2520b", "a%20b", "a b")
        assert converged is True

    def test_a_percent_sign_that_is_not_an_escape_settles_at_once(self):
        assert decoded_readings("100% done") == (("100% done",), True)
        assert decoded_readings("100%25 done") == (
            ("100%25 done", "100% done"), True,
        )

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_the_bound_is_exactly_the_number_of_layers_read(self, depth):
        readings, converged = decoded_readings(_escaped("x y", depth))
        assert converged is (depth <= MAX_DECODE_PASSES)
        assert len(readings) == min(depth, MAX_DECODE_PASSES) + 1
        if converged:
            assert readings[-1] == "x y"

    def test_the_work_is_bounded_whatever_the_input(self):
        # A megabyte of escapes nested past the bound costs a fixed number
        # of passes over it, not one per layer.
        import time

        blob = _escaped("ab", MAX_DECODE_PASSES + 30) * 2_000
        start = time.perf_counter()
        readings, converged = decoded_readings(blob)
        assert time.perf_counter() - start < 5.0
        assert converged is False
        assert len(readings) == MAX_DECODE_PASSES + 1


class TestTheReadingsAQueryParserTakes:
    """``decoded_readings(plus=True)``: ``+`` is a space on every pass."""

    def test_each_pass_reads_a_plus_as_a_space(self):
        readings, converged = decoded_readings("a%2Bb+c%2520d", plus=True)
        assert converged is True
        assert readings == ("a%2Bb+c%2520d", "a+b c%20d", "a b c d")

    def test_the_default_leaves_a_plus_alone(self):
        assert decoded_readings("a+b") == (("a+b",), True)
        assert decoded_readings("a+b", plus=True) == (("a+b", "a b"), True)

    def test_the_bound_is_the_same_one(self):
        deep = _escaped("x y", MAX_DECODE_PASSES + 1)
        assert decoded_readings(deep, plus=True)[1] is False
        settled = _escaped("x y", MAX_DECODE_PASSES)
        assert decoded_readings(settled, plus=True)[1] is True


class TestRedactServerText:
    """Literal matches are cut out; decoded-only matches cost the string."""

    def test_clean_text_comes_back_untouched(self, armed):
        for text in (
            "lecture-04.pdf", "100%25.pdf", "a%2520b", "text/html; charset=utf-8",
            "see https://moodle.example.edu/a%20b?next=%2Fmy%2F",
        ):
            assert redact_server_text(text) == text

    def test_a_literal_match_is_replaced_in_place(self, armed):
        assert redact_server_text(f"notes-{SENTINEL}.pdf") == (
            f"notes-{REDACTED}.pdf"
        )
        assert redact_server_text("x.php?wstoken=SOMEONEELSES&a=1") == (
            f"x.php?wstoken={REDACTED}&a=1"
        )

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_no_depth_of_escaping_survives(self, depth):
        remember_secret(HEX_SENTINEL)
        spelled = _escaped(HEX_SENTINEL, depth)
        cleaned = redact_server_text(f"notes-{spelled}.pdf")
        assert not _gives_up(cleaned, HEX_SENTINEL)
        if depth == 0:
            assert cleaned == f"notes-{REDACTED}.pdf"
        else:
            assert cleaned == REDACTED

    @pytest.mark.parametrize("depth", [d for d in ENCODING_DEPTHS if d])
    def test_the_letter_case_of_the_escapes_makes_no_difference(self, depth):
        """``%4e`` and ``%4E`` are one byte, and both are read.

        Not asked of a hex-only secret: every character of one escapes to
        decimal digits alone, so its two spellings are the same string
        and a sweep over them tests one input twice.
        """
        remember_secret(SENTINEL)
        lower, upper = (
            _escaped(SENTINEL, depth, upper=flag) for flag in (False, True)
        )
        assert lower != upper                               # the premise
        for spelled in (lower, upper):
            assert redact_server_text(f"notes-{spelled}.pdf") == REDACTED

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_a_secret_with_characters_that_really_are_escaped(self, depth):
        """The spellings ``urlencode`` produces, and every layer over them."""
        remember_secret(ESCAPED_SENTINEL)
        spelled = ESCAPED_SENTINEL
        for _ in range(depth):
            spelled = urllib.parse.quote(spelled, safe="")
        cleaned = redact_server_text(f"leak {spelled} end")
        assert not _gives_up(cleaned, ESCAPED_SENTINEL)

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_an_escaped_parameter_name_is_found_too(self, depth):
        spelled = _escaped("wstoken=SOMEONEELSESVALUE", depth)
        cleaned = redact_server_text(f"x.php?{spelled}&a=1")
        assert not _gives_up(cleaned, "SOMEONEELSESVALUE")

    def test_text_still_changing_at_the_bound_is_withheld(self):
        deep = _escaped("nothing secret here", MAX_DECODE_PASSES + 1)
        assert redact_server_text(deep) == REDACTED
        settled = _escaped("nothing secret here", MAX_DECODE_PASSES)
        assert redact_server_text(settled) == settled

    def test_the_caller_chooses_what_stands_in(self):
        remember_secret(HEX_SENTINEL)
        hidden = _escaped(HEX_SENTINEL, 3)
        assert redact_server_text(hidden, withheld="(file)") == "(file)"
        assert redact_server_text(hidden, withheld="") == ""

    def test_explicit_secrets_are_used_instead_of_the_registry(self):
        redact.forget_secrets()
        hidden = _escaped(HEX_SENTINEL, 3)
        assert redact_server_text(hidden) == hidden
        assert redact_server_text(hidden, secrets=(HEX_SENTINEL,)) == REDACTED

    def test_a_value_the_literal_pass_replaced_is_not_found_twice(self):
        """Idempotent on its own output, encoded delimiters and all.

        The deeper readings are taken of the text *after* the literal
        pass. Taken of the original they would find ``token=`` again one
        layer down and withhold a string that had already been repaired.
        """
        for text in (
            "x.php?token=abc%26next%3Dpage",
            "go?u=x%253Ftoken%253DHIDEME%2526p%253D2",
            "a.php?sesskey=abc123&returnurl=%2Fcourse%2Fview.php%3Fid%3D3",
        ):
            cleaned = redact_server_text(text)
            assert REDACTED in cleaned and cleaned != REDACTED, cleaned
            assert redact_server_text(cleaned) == cleaned

    def test_non_strings_and_empty_text_pass_through(self):
        assert redact_server_text("") == ""
        assert redact_server_text(None) is None

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    @pytest.mark.parametrize(
        "one_shot",
        [iter, lambda items: (item for item in items)],
        ids=["iterator", "generator"],
    )
    def test_secrets_handed_over_as_a_one_shot_iterable(self, one_shot, depth):
        """Read once, and still in force on the last reading.

        The signature takes any iterable. Reading it afresh for every
        pass found an iterator already spent by the second one — so the
        literal pass was armed and every deeper reading was not.
        """
        redact.forget_secrets()
        spelled = _escaped(HEX_SENTINEL, depth)
        cleaned = redact_server_text(
            f"notes-{spelled}.pdf", secrets=one_shot([HEX_SENTINEL]),
        )
        assert not _gives_up(cleaned, HEX_SENTINEL)

    def test_text_past_the_length_bound_is_withheld_unread(self, monkeypatch):
        """Withheld whole, and without a single decoding pass over it."""
        remember_secret(HEX_SENTINEL)

        def _must_not_decode(*args, **kwargs):
            raise AssertionError("text past the bound was decoded")

        text = "%" * (MAX_SERVER_TEXT_CHARS + 1)
        monkeypatch.setattr(urllib.parse, "unquote", _must_not_decode)
        assert redact_server_text(text) == REDACTED
        assert redact_server_text(text, withheld="(file)") == "(file)"
        # A megabyte of it costs no more than a kilobyte did.
        assert redact_server_text("%25" * 1_000_000, withheld="") == ""

    def test_a_secret_past_the_length_bound_is_not_cut_in_half(self):
        """The reason it is withheld rather than shortened to fit."""
        remember_secret(HEX_SENTINEL)
        half = len(HEX_SENTINEL) // 2
        text = "x" * (MAX_SERVER_TEXT_CHARS - half) + HEX_SENTINEL
        cleaned = redact_server_text(text)
        assert cleaned == REDACTED
        assert HEX_SENTINEL[:half] not in cleaned

    @pytest.mark.parametrize("filler", ["x", "%", "%2", "%zz", "\u00e9"])
    def test_text_at_the_length_bound_is_still_read(self, filler):
        """Dense with escapes that are not escapes, and still its own text."""
        text = (filler * MAX_SERVER_TEXT_CHARS)[:MAX_SERVER_TEXT_CHARS]
        assert len(text) == MAX_SERVER_TEXT_CHARS
        assert redact_server_text(text) == text

    def test_the_readings_are_taken_one_at_a_time(self, monkeypatch):
        """Nothing here needs every reading of its input held at once."""

        def _must_not_collect(*args, **kwargs):
            raise AssertionError("every reading was materialised")

        remember_secret(HEX_SENTINEL)
        monkeypatch.setattr(redact, "decoded_readings", _must_not_collect)
        assert redact_server_text(_escaped(HEX_SENTINEL, 5)) == REDACTED
        assert redact_server_text("a%252520b") == "a%252520b"

    @pytest.mark.parametrize("spelled", [
        "alpha+beta%20gamma+delta",
        "alpha%2Bbeta%2520gamma+delta",
        "alpha%252Bbeta+gamma%2Bdelta",
    ])
    def test_a_spaced_secret_spelled_with_a_plus(self, spelled):
        """``+`` is a space to whatever parses a query string."""
        secret = "alpha beta gamma delta"
        assert redact_server_text(spelled, secrets=(secret,)) == REDACTED
        remember_secret(secret)
        assert redact_server_text(f"x.php?k={spelled}&a=1") == REDACTED

    def test_a_secret_with_a_plus_and_a_space_in_either_spelling(self):
        remember_secret(ESCAPED_SENTINEL)
        for spelled in (
            urllib.parse.quote_plus(ESCAPED_SENTINEL, safe="/="),
            urllib.parse.quote_plus(ESCAPED_SENTINEL, safe="/=~"),
            urllib.parse.quote_plus(urllib.parse.quote_plus(ESCAPED_SENTINEL)),
        ):
            cleaned = redact_server_text(f"leak {spelled} end")
            assert "SENTINEL2" not in cleaned, (spelled, cleaned)

    def test_a_plus_in_ordinary_text_is_left_alone(self):
        """With a spaced secret registered, and without one."""
        for text in ("C++ notes+answers.pdf", "a+b%20c", "1+1=2"):
            assert redact_server_text(text) == text
        remember_secret("alpha beta gamma delta")
        for text in ("C++ notes+answers.pdf", "a+b%20c", "alpha+beta.pdf"):
            assert redact_server_text(text) == text


# ── The record-layer gaps this closed ─────────────────────────────


class TestRecordUrlFields:
    def test_notification_context_url_is_stripped(self):
        from worsaga.messages import normalize_notifications

        records = normalize_notifications({"notifications": [{
            "id": 1,
            "subject": "Assignment graded",
            "contexturl": (
                "https://moodle.example.edu/mod/assign/view.php"
                "?id=9&token=LEAKEDNOTIFTOKEN"
            ),
        }]})
        assert records[0]["view_url"].endswith(f"token={REDACTED}")
        assert "LEAKEDNOTIFTOKEN" not in records[0]["view_url"]

    def test_message_context_url_is_stripped(self):
        from worsaga.messages import normalize_messages

        records = normalize_messages({"messages": [{
            "id": 2, "smallmessage": "hi",
            "contexturl": "https://moodle.example.edu/m.php?wstoken=LEAKEDMSG1",
        }]})
        assert "LEAKEDMSG1" not in records[0]["view_url"]

    def test_calendar_event_url_is_stripped(self):
        from worsaga.calendar import normalize_calendar_events

        events = normalize_calendar_events({"events": [{
            "id": 3, "name": "Lecture", "timestart": 1_800_000_000,
            "url": "https://moodle.example.edu/cal.php?token=LEAKEDCALTOKEN",
        }]})
        assert "LEAKEDCALTOKEN" not in events[0]["view_url"]

    def test_forum_discussion_url_is_stripped(self):
        from worsaga.models import forum_discussion_record

        record = forum_discussion_record(
            course_id=1, forum_id=2, forum_name="Announcements",
            discussion_id=3, name="Welcome",
            view_url="https://moodle.example.edu/d.php?d=3&token=LEAKEDFORUM1",
        )
        assert "LEAKEDFORUM1" not in record["view_url"]

    def test_redact_url_handles_none(self):
        assert redact_url(None) == ""

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_a_link_whose_token_is_escaped_is_never_handed_on(self, depth):
        remember_secret(HEX_SENTINEL)
        spelled = _escaped(HEX_SENTINEL, depth)
        for link in (
            f"https://moodle.example.edu/mod/x/view.php?id=9&key={spelled}",
            f"https://moodle.example.edu/tokenpluginfile.php/{spelled}/1/f.pdf",
        ):
            assert not _gives_up(redact_url(link), HEX_SENTINEL)

    @pytest.mark.parametrize("depth", range(1, max(ENCODING_DEPTHS) + 1))
    def test_a_link_with_an_escaped_parameter_name_is_withheld(self, depth):
        """``%74oken=`` is ``token=`` to whoever follows the link."""
        spelled = _escaped("token", depth) + "=LEAKEDVIEWURL1"
        link = f"https://moodle.example.edu/cal.php?{spelled}"
        assert redact_url(link) == ""

    def test_a_withheld_link_reaches_no_record(self):
        from worsaga.calendar import normalize_calendar_events
        from worsaga.messages import normalize_notifications
        from worsaga.models import forum_discussion_record

        remember_secret(HEX_SENTINEL)
        hidden = _escaped(HEX_SENTINEL, 3)
        link = f"https://moodle.example.edu/go.php?next={hidden}"

        events = normalize_calendar_events({"events": [{
            "id": 3, "name": "Lecture", "timestart": 1_800_000_000, "url": link,
        }]})
        notes = normalize_notifications({"notifications": [{
            "id": 1, "subject": "Graded", "contexturl": link,
        }]})
        forum = forum_discussion_record(
            course_id=1, forum_id=2, forum_name="Announcements",
            discussion_id=3, name="Welcome", view_url=link,
        )
        for view_url in (
            events[0]["view_url"], notes[0]["view_url"], forum["view_url"],
        ):
            assert view_url == ""

    @pytest.mark.parametrize("link", [
        "https://moodle.example.edu/mod/assign/view.php?id=9",
        "https://moodle.example.edu/mod/resource/view.php?id=4&redirect=1",
        "https://moodle.example.edu/course/view.php?id=3#section-2",
        "https://moodle.example.edu/mod/url/view.php?id=7"
        "&returnurl=%2Fcourse%2Fview.php%3Fid%3D3%26notice%3D100%2525",
        "https://moodle.example.edu/user/files/100%25%20final.pdf",
    ])
    def test_an_ordinary_link_is_handed_on_exactly_as_written(self, link):
        """Guards the guard: escapes are how links are written."""
        remember_secret(HEX_SENTINEL)
        assert redact_url(link) == link


class TestClientErrorRedaction:
    def test_a_server_echo_of_the_token_is_stripped(self):
        from worsaga.client import MoodleClient
        from worsaga.config import MoodleConfig

        client = MoodleClient(
            MoodleConfig(url="https://moodle.example.edu", token=SENTINEL),
        )
        message = (
            f"Invalid request: wstoken={SENTINEL}&wsfunction=core_x "
            f"(also {urllib.parse.quote(SENTINEL, safe='')})"
        )
        cleaned = client._redact_token(message)
        assert SENTINEL not in cleaned
        assert urllib.parse.quote(SENTINEL, safe="") not in cleaned

    def test_building_a_config_arms_the_redactor(self):
        from worsaga.config import MoodleConfig

        redact.forget_secrets()
        MoodleConfig(url="https://moodle.example.edu", token=SENTINEL)
        assert SENTINEL not in redact_text(f"leak {SENTINEL}")


# ── The storage boundary shares the definition ────────────────────


class TestCacheParity:
    """Storage and output must agree on what a secret looks like."""

    @pytest.mark.parametrize(
        "value",
        [
            "https://m.example.edu/f.php?token=LEAKEDVALUE1",
            "https://m.example.edu/go?u=x%3Ftoken%3DLEAKEDVALUE1%26p%3D2",
            "https://m.example.edu/go?u=x%253Ftoken%253DLEAKEDVALUE1",
            "https://m.example.edu/f.php?wstoken=LEAKEDVALUE1&a=1",
        ],
        ids=["plain", "encoded", "double-encoded", "wstoken"],
    )
    def test_encoded_parameters_are_sanitized_too(self, value):
        from worsaga.cache import sanitize_payload

        assert "LEAKEDVALUE1" not in json.dumps(
            sanitize_payload({"url": value})
        )

    def test_the_configured_token_alone_is_sanitized(self, armed):
        from worsaga.cache import sanitize_payload

        cleaned = sanitize_payload({"note": f"see {SENTINEL} for details"})
        assert SENTINEL not in json.dumps(cleaned)

    def test_token_named_keys_are_still_dropped_not_rewritten(self, armed):
        from worsaga.cache import sanitize_payload

        cleaned = sanitize_payload({"wstoken": "v", "keep": 1})
        assert cleaned == {"keep": 1}

    def test_a_sync_writes_none_of_it_to_disk(self, tmp_path, armed):
        """End to end: through run_sync, into the cache file's bytes."""
        from worsaga.sync import run_sync

        cache_path = tmp_path / "cache.db"
        client = _LeakyDemoClient(SENTINEL)
        run_sync(client, cache_path=cache_path, categories="all")
        raw = cache_path.read_bytes()
        assert SENTINEL.encode() not in raw
        assert urllib.parse.quote(SENTINEL, safe="").encode() not in raw


# ── A client that leaks the sentinel everywhere it can ────────────

#: Response fields that carry free-form prose, where a leaked credential
#: would realistically be pasted by a person or echoed by a plugin.
_PROSE_KEYS = frozenset({
    "intro", "summary", "description", "subject", "smallmessage",
    "fullmessage", "fullmessagehtml", "feedback", "text", "message",
    "fullname", "name", "contexturlname",
})

#: Never injected into: Worsaga matches on these, and corrupting them
#: would make the sweep fail for a reason that is not redaction.
_STRUCTURAL_KEYS = frozenset({"shortname", "filename", "filepath"})


def _inject(value, sentinel, key=None):
    """Return *value* with the sentinel woven into every plausible field."""
    if isinstance(value, dict):
        return {k: _inject(v, sentinel, key=k) for k, v in value.items()}
    if isinstance(value, list):
        return [_inject(item, sentinel, key=key) for item in value]
    if not isinstance(value, str) or key in _STRUCTURAL_KEYS:
        return value
    if value.startswith("http"):
        separator = "&" if "?" in value else "?"
        return f"{value}{separator}token={sentinel}"
    if key in _PROSE_KEYS and value:
        return f"{value} (ref {sentinel})"
    return value


#: Every read method whose response is woven with the sentinel.
_LEAKY_METHODS = (
    "get_courses", "get_course_contents", "get_user_grade_items",
    "get_assignments_by_courses", "_get_assignment_submission_status",
    "get_quizzes", "get_forums_by_courses", "_get_forum_discussions",
    "get_popup_notifications", "get_messages", "get_calendar_events",
    "get_action_events_by_timesort", "site_info",
)


def _LeakyDemoClient(sentinel):  # noqa: N802 - reads as a constructor
    """A demo client whose every response carries the sentinel token.

    Without this the sweep asserts nothing: the demo dataset has no
    credentials in it, so "the token never appears" is true before any
    redaction runs. Here it appears in every URL, in every prose field,
    and therefore in anything built from them.
    """
    from collections import Counter

    from worsaga.demo import DemoMoodleClient

    client = DemoMoodleClient()
    #: How many times each wrapped method was asked, so a sweep can show
    #: that what it says it covered was read at all.
    client.reads = Counter()

    def _wrap(name, original):
        def _leaky(*args, **kwargs):
            client.reads[name] += 1
            return _inject(original(*args, **kwargs), sentinel)
        return _leaky

    wrapped = 0
    for name in _LEAKY_METHODS:
        original = getattr(client, name, None)
        if original is None:
            # The demo client mirrors the read subset the surfaces use, not
            # every wrapper on MoodleClient. Skipping is fine; the guard
            # test below asserts the injection actually landed somewhere.
            continue
        setattr(client, name, _wrap(name, original))
        wrapped += 1
    assert wrapped >= 10, "the leaky client wrapped almost nothing"
    return client


def test_the_leaky_client_really_leaks():
    """Guard the guard: a sweep against a clean client proves nothing."""
    redact.forget_secrets()
    client = _LeakyDemoClient(SENTINEL)
    assert SENTINEL in json.dumps(client.get_courses(), default=str)
    assert SENTINEL in json.dumps(client.get_course_contents(101), default=str)
    assert SENTINEL in json.dumps(client.get_popup_notifications(), default=str)


# ── Property sweep: every CLI command ─────────────────────────────

#: Every subcommand the parser defines. ``setup`` appears twice because
#: its two token sources are different code paths, and one of them was
#: the path that leaked.
CLI_INVOCATIONS = [
    ["courses"],
    ["courses", "--json"],
    ["deadlines"],
    ["contents", "ECON101"],
    ["materials", "ECON101", "--week", "1"],
    ["download", "ECON101", "--week", "1", "--index", "0"],
    ["extract", "ECON101", "--week", "1", "--index", "0"],
    ["grades"],
    ["grades", "--json"],
    ["grades", "--summary"],
    ["assignments"],
    ["forums", "ECON101"],
    ["forum", "latest", "ECON101"],
    ["updates"],
    ["updates", "--json"],
    ["notifications"],
    ["notifications", "--json"],
    ["inbox"],
    ["inbox", "--json"],
    ["digest"],
    ["digest", "--json"],
    ["calendar"],
    ["calendar", "--json"],
    ["summary", "ECON101", "--week", "1"],
    ["search", "ECON101", "week"],
    ["index", "ECON101", "--week", "1"],
    ["search-text", "week"],
    ["study-pack", "ECON101", "--week", "1", "--stdout"],
    ["sync"],
    ["sync", "--json"],
    ["sync", "--categories", "grades"],
    ["sync", "--unattended"],
    ["changes"],
    ["watch", "--cycles", "1", "--no-notify"],
    ["auto-sync", "status"],
    ["doctor"],
    ["config", "path"],
    ["update"],
]


@pytest.fixture
def leaky_cli(monkeypatch, tmp_path):
    """Point the CLI at the leaking client, with the token configured."""
    from worsaga import cli

    monkeypatch.setenv("WORSAGA_TOKEN", SENTINEL)
    monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "search.db"))
    monkeypatch.setenv("WORSAGA_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    client = _LeakyDemoClient(SENTINEL)
    monkeypatch.setattr(cli, "_client", lambda args: client)
    return cli


@pytest.mark.parametrize(
    "argv", CLI_INVOCATIONS, ids=lambda a: "_".join(a).replace("--", ""),
)
def test_no_cli_command_prints_the_token(argv, capsys, leaky_cli):
    try:
        leaky_cli.main(["--demo", *argv])
    except SystemExit as exc:  # a non-zero exit is still output to inspect
        assert exc.code in (0, 1, None)

    captured = capsys.readouterr()
    assert SENTINEL not in captured.out
    assert SENTINEL not in captured.err


def test_setup_does_not_print_a_token_given_as_an_argument(
    capsys, monkeypatch, tmp_path,
):
    from worsaga import cli

    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        cli.main([
            "setup", "--url", "https://moodle.example.edu",
            "--token", SENTINEL,
        ])
    captured = capsys.readouterr()
    assert SENTINEL not in captured.out
    assert SENTINEL not in captured.err


def test_setup_does_not_print_a_token_read_from_stdin(
    capsys, monkeypatch, tmp_path,
):
    """The stdin path used to return before the redactor was armed."""
    from worsaga import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{SENTINEL}\n"))
    with pytest.raises(SystemExit):
        cli.main([
            "setup", "--url", "https://moodle.example.edu", "--token-stdin",
        ])
    captured = capsys.readouterr()
    assert SENTINEL not in captured.out
    assert SENTINEL not in captured.err


def test_a_token_read_from_stdin_arms_the_redactor(monkeypatch):
    """The precise regression: --token-stdin must register the value."""
    import argparse

    from worsaga import cli

    redact.forget_secrets()
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{SENTINEL}\n"))
    args = argparse.Namespace(token=None, token_stdin=True)
    cli._check_token_options(args, argparse.ArgumentParser())
    cli._apply_token_source(args)
    assert args.token == SENTINEL
    assert SENTINEL in known_secrets()


def test_a_stdin_token_is_redacted_from_a_command_that_prints_it(
    capsys, monkeypatch,
):
    """End to end for the same gap, through a command body that leaks."""
    from worsaga import cli

    redact.forget_secrets()
    monkeypatch.delenv("WORSAGA_TOKEN", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{SENTINEL}\n"))

    def _leaky(args):
        print(f"stdout leak {args.token}")

    monkeypatch.setattr(cli, "cmd_courses", _leaky)
    cli.main(["--demo", "--token-stdin", "courses"])
    captured = capsys.readouterr()
    assert SENTINEL not in captured.out
    assert REDACTED in captured.out


def test_the_cli_redacts_a_token_a_command_manages_to_print(
    capsys, monkeypatch,
):
    from worsaga import cli

    monkeypatch.setenv("WORSAGA_TOKEN", SENTINEL)

    def _leaky(args):
        import sys as _sys

        print(f"stdout leak {SENTINEL}")
        print(f"stderr leak ?wstoken={SENTINEL}", file=_sys.stderr)

    monkeypatch.setattr(cli, "cmd_courses", _leaky)
    cli.main(["--demo", "courses"])
    captured = capsys.readouterr()
    assert SENTINEL not in captured.out
    assert SENTINEL not in captured.err
    assert REDACTED in captured.out


def test_the_cli_redacts_a_logged_token(capsys, monkeypatch):
    """A warning logged by an orchestrator goes through a handler, not print."""
    from worsaga import cli

    monkeypatch.setenv("WORSAGA_TOKEN", SENTINEL)

    def _leaky(args):
        logging.getLogger("worsaga.sync").warning(
            "sync fetch failed for %s: %s", "grades",
            f"wstoken={SENTINEL} rejected",
        )

    monkeypatch.setattr(cli, "cmd_courses", _leaky)
    cli.main(["--demo", "courses"])
    captured = capsys.readouterr()
    assert SENTINEL not in captured.err


def test_the_cli_restores_the_streams_afterwards(monkeypatch):
    import sys

    from worsaga import cli

    before = (sys.stdout, sys.stderr)
    cli.main(["--demo", "config", "path"])
    assert (sys.stdout, sys.stderr) == before


def test_a_failing_command_still_restores_the_streams(monkeypatch):
    import sys

    from worsaga import cli

    def _boom(args):
        raise RuntimeError("nope")

    monkeypatch.setattr(cli, "cmd_courses", _boom)
    before = (sys.stdout, sys.stderr)
    with pytest.raises(SystemExit):
        cli.main(["--demo", "courses"])
    assert (sys.stdout, sys.stderr) == before


# ── The crash path ────────────────────────────────────────────────
#
# An exception ``_main`` does not name used to leave ``main()`` entirely.
# By then the ``finally`` had restored the real stderr, so the
# interpreter's own traceback printer — which knows nothing about any of
# this — wrote the exception's message out verbatim. A message quoting an
# authenticated URL is exactly how a token gets into one.


class UnexpectedFailure(Exception):
    """An exception class ``_main``'s except chain does not name."""


def _crashing_command(message):
    def _boom(args):
        raise UnexpectedFailure(message)

    return _boom


def test_an_unexpected_exception_prints_a_redacted_traceback(
    capsys, monkeypatch,
):
    from worsaga import cli

    monkeypatch.setenv("WORSAGA_TOKEN", SENTINEL)
    monkeypatch.setattr(cli, "cmd_courses", _crashing_command(
        f"upstream failure for /pluginfile.php?token={SENTINEL}",
    ))
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--demo", "courses"])

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert SENTINEL not in captured.err
    assert SENTINEL not in captured.out
    # Reported, not swallowed: the diagnosis a bug report needs survives,
    # minus the one value that must not.
    assert "Traceback" in captured.err
    assert "UnexpectedFailure" in captured.err
    assert REDACTED in captured.err


def test_a_crashing_command_still_restores_the_streams(monkeypatch):
    import sys

    from worsaga import cli

    monkeypatch.setattr(cli, "cmd_courses", _crashing_command("boom"))
    before = (sys.stdout, sys.stderr)
    with pytest.raises(SystemExit):
        cli.main(["--demo", "courses"])
    assert (sys.stdout, sys.stderr) == before


def test_a_crash_leaves_the_next_command_untouched(capsys):
    """No process-global state, because a host calls main() repeatedly.

    This is why the report is formatted inside the guarded region rather
    than by a ``sys.excepthook``: a hook only runs once the exception has
    left ``main()``, which is after the ``finally`` restores the streams,
    so it would have to stay installed to be of any use — and then it
    would outlive the command that installed it.
    """
    from worsaga import cli

    # A context of its own: the suite-wide isolation fixture shares this
    # test's ``monkeypatch``, so undoing that one would take the fake
    # credentials and the blocked urlopen down with the patch under test.
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(cli, "cmd_courses", _crashing_command("boom"))
        with pytest.raises(SystemExit):
            cli.main(["--demo", "courses"])
    capsys.readouterr()

    cli.main(["--demo", "courses"])
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "ECON101" in captured.out


def test_a_deliberate_exit_is_not_turned_into_a_traceback(capsys, monkeypatch):
    """Every sys.exit in the CLI has already printed its own message."""
    from worsaga import cli

    def _exit(argv):
        print("Error: something the CLI knows how to say", file=sys.stderr)
        sys.exit(3)

    monkeypatch.setattr(cli, "_main", _exit)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--demo", "courses"])

    assert excinfo.value.code == 3
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "something the CLI knows how to say" in captured.err


def test_ctrl_c_keeps_its_own_ending(capsys, monkeypatch):
    """Ctrl-C is the user's answer, not a crash, and gains no traceback.

    ``_main`` turns an interrupt inside a command into the 130 exit this
    codebase uses. One raised anywhere else — while the parser is
    building, say — stays a KeyboardInterrupt all the way out, so the
    interpreter's own interrupt handling still sets the exit status.

    A guard, not a regression: this passes before the redaction below
    existed and has to keep passing after it, which is the whole point of
    it. The interrupt the signal delivers carries no message and nothing
    behind it, so every step taken on the way past has to be a no-op on
    this one — same object, still bare, so the interpreter renders it the
    way it always has.
    """
    from worsaga import cli

    raised = KeyboardInterrupt()

    def _interrupt(argv):
        raise raised

    monkeypatch.setattr(cli, "_main", _interrupt)
    with pytest.raises(KeyboardInterrupt) as excinfo:
        cli.main(["--demo", "courses"])
    assert excinfo.value is raised
    assert excinfo.value.args == ()
    assert str(excinfo.value) == ""
    assert "Traceback" not in capsys.readouterr().err


# ── An interrupt that carries something ───────────────────────────
#
# The interrupt is the one ending this module hands back to the
# interpreter as an interrupt, so Ctrl-C keeps ending the process the way
# Ctrl-C ends it. That means the interpreter prints it — with a traceback,
# unlike SystemExit, and against the stderr the ``finally`` has already
# unwrapped. Two things it prints belong to this boundary: the interrupt's
# own message, and the exception chained behind it.


def test_an_interrupt_carrying_text_is_redacted(monkeypatch):
    """A ``KeyboardInterrupt("...")`` is not what the signal raises.

    It is what a library raises, and outside the region ``_main`` guards —
    parser construction, argument parsing, ``_apply_token_source`` — its
    message used to go out verbatim. Inside a command it never leaked,
    because ``_main`` catches the interrupt and exits 130; a test aimed
    there proves nothing at all.
    """
    from worsaga import cli

    monkeypatch.setenv("WORSAGA_TOKEN", SENTINEL)

    def _interrupt():
        raise KeyboardInterrupt(
            f"interrupted at startup /server.php?wstoken={SENTINEL}",
        )

    monkeypatch.setattr(cli, "_build_parser", _interrupt)
    with pytest.raises(KeyboardInterrupt) as excinfo:
        cli.main(["--demo", "courses"])

    assert SENTINEL not in str(excinfo.value)
    assert REDACTED in str(excinfo.value)
    # Still an interrupt, so the interpreter still ends the process the
    # way it ends one. Only the text changed.
    assert "interrupted at startup" in str(excinfo.value)


def test_an_interrupt_drops_the_exception_chained_behind_it(monkeypatch):
    """The shape a real Ctrl-C takes, and the one that bites.

    The signal raises a *bare* interrupt — no message to redact. But an
    interrupt raised while an ``except`` block is running carries that
    block's exception as ``__context__``, and the traceback printer walks
    the chain and prints it. "Hit Ctrl-C because it is hanging" while a
    Moodle error quoting an authenticated URL is being handled is exactly
    that shape, and the message printed was the handled exception's, not
    the interrupt's.
    """
    from worsaga import cli

    monkeypatch.setenv("WORSAGA_TOKEN", SENTINEL)

    def _interrupt():
        try:
            raise RuntimeError(f"reading /server.php?wstoken={SENTINEL}")
        except RuntimeError:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_build_parser", _interrupt)
    with pytest.raises(KeyboardInterrupt) as excinfo:
        cli.main(["--demo", "courses"])

    assert excinfo.value.args == ()
    assert excinfo.value.__context__ is None
    assert excinfo.value.__cause__ is None


# ── The other endings ─────────────────────────────────────────────
#
# A SystemExit is the one ending whose text this module does not print:
# the interpreter prints a non-integer code itself, after the streams are
# back. So ``sys.exit("...")`` — idiomatic Python, and not how any exit in
# this CLI is written today — walked its message straight past the
# boundary. The property is "the boundary redacts", not "every exit site
# remembered to".


@pytest.mark.parametrize(
    "code",
    [f"fatal: /server.php?wstoken={SENTINEL}", [f"wstoken={SENTINEL}"]],
    ids=["string", "some-other-object"],
)
def test_an_exit_code_carrying_text_is_redacted(code, monkeypatch):
    from worsaga import cli

    monkeypatch.setenv("WORSAGA_TOKEN", SENTINEL)

    def _exit(argv):
        raise SystemExit(code)

    monkeypatch.setattr(cli, "_main", _exit)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--demo", "courses"])

    printed = excinfo.value.code
    # A string in place of the original: the interpreter renders a
    # non-integer code with str() and exits 1 either way, so the status is
    # what it always was and only the text changed.
    assert isinstance(printed, str)
    assert SENTINEL not in printed
    assert REDACTED in printed


@pytest.mark.parametrize("code", [None, 0, 1, 2, 130])
def test_an_exit_code_carrying_no_text_leaves_with_the_same_status(
    code, monkeypatch,
):
    """None exits 0 silently, an int exits with itself, silently.

    Guarding the fix above against the obvious regression: argparse ends
    every failure this way — it prints through the wrapper and then exits
    with a bare integer — and so does ``--help``.
    """
    from worsaga import cli

    raised = SystemExit(code)

    def _exit(argv):
        raise raised

    monkeypatch.setattr(cli, "_main", _exit)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--demo", "courses"])
    assert type(excinfo.value) is SystemExit
    assert excinfo.value.code == code
    assert type(excinfo.value.code) is type(code)


def _everything_chained(error: BaseException) -> list[BaseException]:
    """Every exception reachable from *error* through its chain."""
    found: list[BaseException] = []
    queue = [error.__cause__, error.__context__]
    while queue:
        link = queue.pop()
        if link is None or link in found:
            continue
        found.append(link)
        queue.extend([link.__cause__, link.__context__])
    return found


@pytest.mark.parametrize(
    "argv",
    [
        ["--TOKEN", SENTINEL, "sync"],
        [f"--tok={SENTINEL}", "sync"],
        ["sync", "--days", SENTINEL],
        [f"--token-stdin={SENTINEL}", "sync"],
    ],
    ids=["unknown-flag", "ambiguous-prefix", "invalid-int",
         "value-less-flag-given-a-value"],
)
def test_a_failed_parse_leaves_no_parser_error_on_the_exit(
    capsys, monkeypatch, argv,
):
    """The printed line was clean; the exception object was not.

    Argparse exits from inside the handler of its own error, so the exit
    carried that error — quoting the argument — as its context, and
    ``main()`` re-raised it as it stood. A host that calls ``main()`` and
    catches the exit was holding the token.
    """
    from worsaga import cli

    redact.forget_secrets()
    monkeypatch.delenv("WORSAGA_TOKEN", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(argv)
    assert excinfo.value.code == 2
    chained = _everything_chained(excinfo.value)
    assert chained == []
    capsys.readouterr()


def test_a_text_carrying_exit_leaves_nothing_chained_either(monkeypatch):
    from worsaga import cli

    def _exit(argv):
        try:
            raise ValueError(f"could not use {SENTINEL}")
        except ValueError:
            sys.exit(f"failed with {SENTINEL}")

    redact.remember_secret(SENTINEL)
    monkeypatch.setattr(cli, "_main", _exit)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--demo", "courses"])
    assert excinfo.value.code == f"failed with {REDACTED}"
    assert _everything_chained(excinfo.value) == []


#: Every way to cut ``--token`` and ``--token-stdin`` short, and the same
#: in capitals — which argparse does not accept, and so quotes.
_SHORTENED_TOKEN_FLAGS = sorted(
    (
        {flag[:cut] for flag in ("--token", "--token-stdin")
         for cut in range(3, len(flag))}
        | {flag[:cut].upper() for flag in ("--token", "--token-stdin")
           for cut in range(3, len(flag))}
    )
    # The one spelling that is simply right, and would run the command.
    # Taken from the whole set: ``--token-stdin`` cut short is ``--token``
    # too, and without the brackets only the capitals lost it.
    - {"--token"}
)


def test_the_sweep_holds_no_spelling_that_is_simply_right():
    assert "--token" not in _SHORTENED_TOKEN_FLAGS
    assert "--token-stdin" not in _SHORTENED_TOKEN_FLAGS
    assert {"--t", "--tok", "--toke", "--token-s", "--TOKEN"} <= set(
        _SHORTENED_TOKEN_FLAGS
    )


@pytest.mark.parametrize("flag", _SHORTENED_TOKEN_FLAGS)
def test_a_token_after_a_shortened_flag_is_not_echoed(
    capsys, monkeypatch, flag,
):
    """Argparse resolves a prefix of an option, or reports it by quoting it.

    ``--tok=SECRET`` is ambiguous between the two token options, and the
    complaint names the whole argument. The scan looked for the word
    "token", which a shortened spelling of it does not contain.
    """
    from worsaga import cli

    # Every one of these is a command line argparse turns away. None may
    # get as far as running the command, which a correct spelling would.
    ran = []
    monkeypatch.setattr(cli, "cmd_sync", ran.append)
    redact.forget_secrets()
    monkeypatch.delenv("WORSAGA_TOKEN", raising=False)
    for argv in ([f"{flag}={SENTINEL}", "sync"], [flag, HEX_SENTINEL, "sync"]):
        with pytest.raises(SystemExit) as excinfo:
            cli.main(["--demo", *argv])
        assert excinfo.value.code == 2 and not ran, argv
        captured = capsys.readouterr()
        for secret in (SENTINEL, HEX_SENTINEL):
            assert secret not in captured.out, (argv, captured.out)
            assert secret not in captured.err, (argv, captured.err)
        redact.forget_secrets()


@pytest.mark.parametrize("value", [SENTINEL, HEX_SENTINEL])
def test_a_token_attached_to_no_name_at_all_is_not_echoed(
    capsys, monkeypatch, value,
):
    """``--=VALUE`` is the shortest prefix argparse will try to resolve.

    It matches every long option, so it is reported as ambiguous, and the
    report quotes the argument. A name of two dashes was too short for
    the scan to count as an abbreviation of anything.
    """
    from worsaga import cli

    ran = []
    monkeypatch.setattr(cli, "cmd_courses", ran.append)
    redact.forget_secrets()
    monkeypatch.delenv("WORSAGA_TOKEN", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--demo", f"--={value}", "courses"])
    assert excinfo.value.code == 2 and not ran
    captured = capsys.readouterr()
    assert "ambiguous option" in captured.err                # the premise
    assert value not in captured.out and value not in captured.err


def test_two_dashes_alone_still_end_the_options():
    """Guards the guard: a bare ``--`` names nothing and registers nothing.

    Shown after the command, where every supported Python agrees on what
    it does. Before the command, ``--demo -- courses`` parses on 3.12 and
    later only: earlier versions hand the ``--`` on to the choice of
    command, which refuses it.
    """
    from worsaga import cli

    redact.forget_secrets()
    # Not shaped like a Moodle token, which registers wherever it stands.
    cli._remember_argv_tokens(["--demo", "contents", "--", SENTINEL])
    cli._remember_argv_tokens(["--", "courses"])
    assert known_secrets() == ()
    args = cli._build_parser().parse_args(
        ["--demo", "contents", "--", "-course_name"],
    )
    assert args.command == "contents" and args.demo
    # Read as a course, not as an option: the two dashes ended them.
    assert args.course == "-course_name"


def test_every_token_option_begins_the_way_the_scan_expects():
    """The premise of the prefix rule, checked against the real parser.

    The scan recognises a shortened token option as a prefix of
    ``--token``. An option named some other way would have prefixes it
    cannot see, so adding one has to fail here first.
    """
    import argparse

    from worsaga import cli

    seen: set[str] = set()
    parsers = [cli._build_parser()]
    while parsers:
        parser = parsers.pop()
        for action in parser._actions:
            seen.update(action.option_strings)
            if isinstance(action, argparse._SubParsersAction):
                parsers.extend(action.choices.values())
    named = {option for option in seen if "token" in option.lower()}
    assert {"--token", "--token-stdin"} <= named
    assert all(option.startswith("--token") for option in named), named
    # And nothing else shares a prefix with them: a third option beginning
    # "--to" would not change what the scan registers, but it would change
    # which shortened spellings argparse resolves.
    assert not [
        option for option in seen - named if option.startswith("--to")
    ]


@pytest.mark.parametrize("flag", ["--t", "--to", "--timeout", "--json", "--"])
def test_an_ordinary_word_after_a_short_flag_is_not_registered(flag):
    """Guards the guard: only a token-shaped value follows a prefix in."""
    from worsaga import cli

    redact.forget_secrets()
    cli._remember_argv_tokens([flag, "notifications"])
    assert known_secrets() == ()


def test_help_still_exits_zero(capsys):
    from worsaga import cli

    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--help"])
    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    assert "usage: worsaga" in captured.out
    assert REDACTED not in captured.out


def test_a_formatter_failure_does_not_resurrect_the_original(
    capsys, monkeypatch,
):
    """Anything escaping the report brings the original back as context.

    The report is built while the token-bearing exception is still being
    handled. An exception raised in there — a Ctrl-C between two frames
    of the formatter is enough — propagates with that exception attached
    as ``__context__``, and the interpreter prints the pair to the stderr
    the ``finally`` has just unwrapped. Which is the hole, reopened from
    inside the fix for it. So the fallbacks catch ``BaseException``.
    """
    from worsaga import cli

    class _BrokenTraceback:
        @staticmethod
        def format_exception(*args, **kwargs):
            raise KeyboardInterrupt

    monkeypatch.setenv("WORSAGA_TOKEN", SENTINEL)
    monkeypatch.setattr(cli, "traceback", _BrokenTraceback)
    monkeypatch.setattr(cli, "cmd_courses", _crashing_command(
        f"upstream failure for /pluginfile.php?token={SENTINEL}",
    ))
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--demo", "courses"])

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert SENTINEL not in captured.err
    assert "UnexpectedFailure" in captured.err
    assert "could not be formatted" in captured.err


def test_a_write_failure_during_the_report_still_exits_non_zero(
    capsys, monkeypatch,
):
    """Same class, one layer out: the report cannot be handed over."""
    from worsaga import cli

    def _explode(exc):
        raise KeyboardInterrupt

    monkeypatch.setenv("WORSAGA_TOKEN", SENTINEL)
    monkeypatch.setattr(cli, "_crash_report", _explode)
    monkeypatch.setattr(cli, "cmd_courses", _crashing_command(
        f"upstream failure for /pluginfile.php?token={SENTINEL}",
    ))
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--demo", "courses"])

    assert excinfo.value.code == 1
    assert SENTINEL not in capsys.readouterr().err


def test_a_failed_drain_still_restores_the_streams(capsys, monkeypatch):
    """Cleanup is unconditional, or the process stops redacting for good.

    The drain is allowed to fail — a stdout that cannot be written is a
    real failure and the exception surfaces. What must not depend on it
    is putting the original streams back and taking the log filter off:
    a wrapper left installed outlives the command, and the *next* main()
    wraps the wrapper, nesting for the life of the process.

    What the failure says is the part that leaked. This test used to raise
    a token-free ``RuntimeError``, which is why it passed while a failing
    write reported the authenticated URL it was failing to write — the
    exception left ``main()`` *after* the restore below, so the
    interpreter printed it against the bare stderr. It carries the token
    now, and the assertion is that the failure still surfaces, still
    non-zero, and no longer carrying it.
    """
    from worsaga import cli
    from worsaga.redact import RedactingStream

    armed = []

    class _FlakyStream(RedactingStream):
        def flush(self):
            if armed:
                armed.clear()
                raise RuntimeError(
                    f"drain failed for /pluginfile.php?token={SENTINEL}",
                )
            super().flush()

    def _arm(args):
        print("what the command produced")
        armed.append(True)

    monkeypatch.setenv("WORSAGA_TOKEN", SENTINEL)
    before = (sys.stdout, sys.stderr)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(cli, "RedactingStream", _FlakyStream)
        patched.setattr(cli, "cmd_courses", _arm)
        with pytest.raises(RuntimeError) as excinfo:
            cli.main(["--demo", "courses"])

    # Surfaced, not swallowed: silently dropping a failed flush would
    # trade a leak for a lie about what reached the terminal.
    assert SENTINEL not in str(excinfo.value)
    assert REDACTED in str(excinfo.value)
    assert "drain failed for" in str(excinfo.value)
    # Nothing behind it either, so the printer never walks to whatever the
    # command was handling when the drain gave way.
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__ is True

    assert (sys.stdout, sys.stderr) == before
    assert not isinstance(sys.stdout, RedactingStream)
    assert not isinstance(sys.stderr, RedactingStream)
    assert not any(
        isinstance(existing, redact.RedactingLogFilter)
        for existing in logging.getLogger().filters
    )
    capsys.readouterr()

    cli.main(["--demo", "courses"])
    assert "ECON101" in capsys.readouterr().out


def test_an_interrupt_during_the_drain_keeps_its_own_ending(capsys):
    """Ctrl-C while output is flushing is still Ctrl-C.

    The drain catches ``BaseException`` so that a failure there cannot
    reach the interpreter carrying whatever was in flight. Catching the
    interrupt with it turned a Ctrl-C landing in this one window into a
    ``RuntimeError`` about a drain that did not really fail, ending the
    process on 1 instead of on the interrupt's own status. The other
    Ctrl-C tests interrupt parser construction, so none of them enters
    this window.
    """
    from worsaga import cli
    from worsaga.redact import RedactingStream

    class _InterruptedStream(RedactingStream):
        def flush(self):
            raise KeyboardInterrupt

    before = (sys.stdout, sys.stderr)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(cli, "RedactingStream", _InterruptedStream)
        with pytest.raises(KeyboardInterrupt) as excinfo:
            cli.main(["--demo", "courses"])

    assert excinfo.value.args == ()
    # Cleanup is still unconditional, interrupt or not.
    assert (sys.stdout, sys.stderr) == before
    assert not any(
        isinstance(existing, redact.RedactingLogFilter)
        for existing in logging.getLogger().filters
    )
    capsys.readouterr()

    cli.main(["--demo", "courses"])
    assert "ECON101" in capsys.readouterr().out


def test_one_failed_drain_does_not_cost_the_other_stream_its_output(capsys):
    """A broken stdout must not swallow what stderr was still holding.

    The wrappers hold back a tail that has no newline on it yet, and the
    drain is what pushes it out. A stdout whose flush blew up used to end
    the loop then and there, so stderr's tail — a warning, half an error
    message — was never emitted at all.
    """
    from worsaga import cli
    from worsaga.redact import RedactingStream

    built = []

    class _FlakyFirstStream(RedactingStream):
        def __init__(self, stream, **kwargs):
            super().__init__(stream, **kwargs)
            built.append(self)

        def flush(self):
            if built and built[0] is self:
                raise RuntimeError("stdout is gone")
            super().flush()

    def _partial(args):
        print("stderr tail with no newline", end="", file=sys.stderr)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(cli, "RedactingStream", _FlakyFirstStream)
        patched.setattr(cli, "cmd_courses", _partial)
        with pytest.raises(RuntimeError):
            cli.main(["--demo", "courses"])

    assert "stderr tail with no newline" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["sync", "--token", SENTINEL],
        ["--token", SENTINEL, "sync", "--days", SENTINEL],
        [f"--token={SENTINEL}", "sync", "--days", "not-a-number"],
        [f"--token-stdin={SENTINEL}", "sync"],
        [f"--setup-token={SENTINEL}", "sync"],
        ["--wstoken", SENTINEL, "sync"],
        ["--TOKEN", SENTINEL, "sync"],
        ["sync", "--Setup-Token", SENTINEL],
        [f"--TOKEN={SENTINEL}", "sync"],
    ],
    ids=["unrecognized-argument", "invalid-int", "joined-form",
         "value-less-flag-given-a-value", "unknown-joined-flag",
         "invented-token-flag", "upper-case-flag", "mixed-case-flag",
         "upper-case-joined-flag"],
)
def test_a_token_in_a_failing_command_line_is_not_echoed(
    capsys, monkeypatch, argv,
):
    """Argparse quotes what it could not parse — including the token.

    ``_apply_token_source`` registers ``--token`` only after a successful
    parse, so every *failing* invocation printed the value: "unrecognized
    arguments: --token SECRET", "invalid int value: 'SECRET'". argv is
    now scanned before the parser runs.

    ``--wstoken`` is in the list deliberately: a flag Worsaga does not
    define, whose value the user plainly meant as a credential. The scan
    covers it, and the price is one starred word in the error message of a
    command that was never going to run.
    """
    from worsaga import cli

    redact.forget_secrets()
    monkeypatch.delenv("WORSAGA_TOKEN", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(argv)
    assert excinfo.value.code != 0
    captured = capsys.readouterr()
    assert SENTINEL not in captured.out
    assert SENTINEL not in captured.err


def test_the_argv_scan_ignores_flags_that_take_no_value(monkeypatch):
    """``--token-stdin`` names no secret; the item after it is a command.

    Registering it would strike the *subcommand* out of everything this
    run printed — which is why the separated form is restricted to flags
    that genuinely take a value (or, since the shape rule below, to a
    value that could not be a command name), and the joined form is not.
    """
    from worsaga import cli

    redact.forget_secrets()
    cli._remember_argv_tokens(["--token-stdin", "notifications"])
    assert known_secrets() == ()


@pytest.mark.parametrize(
    "flag",
    ["--token", "--TOKEN", "--Token", "--setup-token", "--SETUP-TOKEN",
     "--WsToken"],
)
def test_the_argv_scan_reads_a_flag_name_in_any_letter_case(flag):
    """One question, asked the same way twice.

    The scan first asks whether the name mentions a token at all, with
    the name lower-cased, and then whether it is shaped like a flag that
    takes one. The second test was case-sensitive, so ``--TOKEN SECRET``
    passed the first, failed the second, and — not being token-shaped —
    was never registered. Argparse matches option names exactly, which
    makes that spelling an error every time, and the error quotes the
    value.
    """
    from worsaga import cli

    redact.forget_secrets()
    cli._remember_argv_tokens([flag, SENTINEL, "sync"])
    assert known_secrets() == (SENTINEL,)


@pytest.mark.parametrize("flag", ["--token-stdin", "--TOKEN-STDIN"])
def test_a_value_less_flag_stays_value_less_in_any_letter_case(flag):
    """The other half: the widening must not reach the subcommand."""
    from worsaga import cli

    redact.forget_secrets()
    cli._remember_argv_tokens([flag, "notifications"])
    assert known_secrets() == ()


def test_the_argv_scan_survives_an_argument_that_is_not_a_string():
    """The scan promises it cannot fail; an argv is not always strings.

    ``main()`` takes a list, and nothing obliges a host embedding Worsaga
    to fill it with strings. The shape test that decides whether the item
    after a value-less flag is a token is a regex, and a regex raises
    TypeError on anything else — here, before the output wrappers exist,
    so the failure would print against a bare stderr.
    """
    from worsaga import cli

    redact.forget_secrets()
    cli._remember_argv_tokens(["--token-stdin", 12345])
    assert known_secrets() == ()


@pytest.mark.parametrize(
    "following",
    [HEX_SENTINEL, HEX_SENTINEL.upper(), "notifications", "search-text",
     "not-a-token-at-all"],
    ids=["moodle-shaped", "upper-case-hex", "subcommand", "hyphenated-command",
         "ordinary-word"],
)
def test_only_a_token_shaped_value_after_a_value_less_flag_registers(
    following,
):
    """The narrowing: content decides where position cannot.

    ``--token-stdin SECRET`` is an error whose value argparse echoes back,
    and nothing about the *position* separates a pasted credential from a
    command name. Thirty-two lowercase hex characters is what
    ``managetoken.php`` issues and is not any command word, so that shape
    — and only that shape — arms the redactor. Upper-case hex is left out
    on purpose: Moodle does not mint it, and every character class the
    rule accepts is one more way to strike a real word out of real output.
    """
    from worsaga import cli

    redact.forget_secrets()
    cli._remember_argv_tokens(["--token-stdin", following])
    expected = (following,) if following == HEX_SENTINEL else ()
    assert known_secrets() == expected


def test_a_token_shaped_value_after_token_stdin_is_not_echoed(capsys):
    """End to end through the parse failure that used to print it."""
    from worsaga import cli

    redact.forget_secrets()
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--token-stdin", HEX_SENTINEL])
    assert excinfo.value.code != 0
    captured = capsys.readouterr()
    assert HEX_SENTINEL not in captured.out
    assert HEX_SENTINEL not in captured.err
    assert REDACTED in captured.err
    # The other half of the trade, in the same output: every real command
    # name argparse lists is still spelled out.
    assert "notifications" in captured.err


@pytest.mark.parametrize(
    "argv",
    [
        ["--userid", HEX_SENTINEL, "courses"],
        [f"--userid={HEX_SENTINEL}", "courses"],
        ["deadlines", "--days", HEX_SENTINEL],
        [f"-x{HEX_SENTINEL}", "courses"],
        [f"-q{HEX_SENTINEL}", "courses"],
        [HEX_SENTINEL],
        ["courses", "--", HEX_SENTINEL],
        [f"--userid= {HEX_SENTINEL}\n", "courses"],
    ],
    ids=["another-option", "another-option-joined", "a-number-option",
         "unknown-short-option-joined", "value-less-short-option-joined",
         "where-the-command-goes", "after-the-options-end", "pasted-with-spaces"],
)
def test_a_token_given_to_any_other_option_is_not_echoed(capsys, monkeypatch, argv):
    """Pasted where something else was asked for, and quoted back by argparse.

    The scan registered a value only beside an option named for a token.
    A Moodle token anywhere else on a failing command line went into the
    error message as typed. Now anything shaped like one is registered
    before parsing, whole or as the value after ``=`` or a short option.
    """
    from worsaga import cli

    redact.forget_secrets()
    monkeypatch.delenv("WORSAGA_TOKEN", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(argv)
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert REDACTED in captured.err                    # argparse did quote it
    assert HEX_SENTINEL not in captured.out + captured.err
    assert _everything_chained(excinfo.value) == []


def test_a_command_word_and_an_ordinary_value_are_not_registered():
    """Guards the guard: only the shape of a Moodle token registers."""
    from worsaga import cli

    redact.forget_secrets()
    cli._remember_argv_tokens([
        "--userid", "42", "search-text", "--course", "ECON101",
        f"--query={HEX_SENTINEL.upper()}", HEX_SENTINEL + "0", "-q",
    ])
    assert known_secrets() == ()


_DOWNLOAD_INTO = [
    "--demo", "--json", "download", "ECON101", "--week", "1", "--index", "0",
]


def test_a_folder_shaped_like_a_token_comes_back_whole_from_a_download(
    capsys, monkeypatch, tmp_path,
):
    """Shape alone guards a parse error, not the run that parsed.

    A folder named by a hash, or by a UUID without its hyphens, has the
    shape of a Moodle token. Registered for the whole command, it was
    struck from the path a successful download reported, and the caller
    was handed a path that named nowhere.
    """
    from worsaga import cli

    redact.forget_secrets()
    monkeypatch.delenv("WORSAGA_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    cli.main([*_DOWNLOAD_INTO, "--output", HEX_SENTINEL])
    captured = capsys.readouterr()
    local_path = json.loads(captured.out)["local_path"]
    assert HEX_SENTINEL in local_path
    assert REDACTED not in captured.out
    assert Path(local_path).is_file()
    assert Path(local_path).parent == tmp_path / HEX_SENTINEL
    assert known_secrets() == ()


def test_the_same_value_is_still_struck_when_the_parse_fails_on_it(
    capsys, monkeypatch, tmp_path,
):
    """The other side of that line: argparse quotes it, so it is a guess kept."""
    from worsaga import cli

    redact.forget_secrets()
    monkeypatch.delenv("WORSAGA_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        cli.main([*_DOWNLOAD_INTO, HEX_SENTINEL])
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert "unrecognized arguments" in captured.err
    assert REDACTED in captured.err
    assert HEX_SENTINEL not in captured.out + captured.err
    assert _everything_chained(excinfo.value) == []
    assert not (tmp_path / HEX_SENTINEL).exists()


@pytest.mark.parametrize("source", ["environment", "option"])
def test_a_token_given_as_one_stays_struck_after_the_parse(
    capsys, monkeypatch, tmp_path, source,
):
    """Releasing the guesses gives back nothing a token source registered."""
    from worsaga import cli

    redact.forget_secrets()
    monkeypatch.chdir(tmp_path)
    given: list[str] = []
    if source == "environment":
        monkeypatch.setenv("WORSAGA_TOKEN", HEX_SENTINEL)
    else:
        monkeypatch.delenv("WORSAGA_TOKEN", raising=False)
        given = ["--token", HEX_SENTINEL]
    cli.main([*given, *_DOWNLOAD_INTO, "--output", HEX_SENTINEL])
    captured = capsys.readouterr()
    assert HEX_SENTINEL not in captured.out + captured.err
    assert REDACTED in json.loads(captured.out)["local_path"]


def test_a_token_pasted_as_the_address_stays_struck_after_the_parse(
    capsys, monkeypatch,
):
    """A token where the site's address goes parses, and is reported back.

    Only a value given to an option that names a file or folder is given
    back once the line has parsed. An address is not one: purge reports
    the one it was given, and so does every error about it.
    """
    from worsaga import cli

    redact.forget_secrets()
    for name in ("WORSAGA_URL", "WORSAGA_TOKEN", "WORSAGA_USERID"):
        monkeypatch.delenv(name, raising=False)
    cli.main(["--json", "--url", HEX_SENTINEL, "purge", "--config"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert HEX_SENTINEL not in captured.out + captured.err
    assert result["targets"]
    assert known_secrets() == ()


def test_a_token_pasted_as_the_course_stays_struck_after_the_parse(capsys):
    """Any course name parses; the error saying there is no such course
    quotes it."""
    from worsaga import cli

    redact.forget_secrets()
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--demo", "contents", HEX_SENTINEL])
    assert excinfo.value.code != 0
    captured = capsys.readouterr()
    assert HEX_SENTINEL not in captured.out + captured.err
    assert REDACTED in captured.out + captured.err


def test_a_folder_shaped_like_a_token_is_struck_when_it_is_also_the_address(
    capsys, monkeypatch, tmp_path,
):
    """Given back only when a path is the one place it was given."""
    from worsaga import cli

    redact.forget_secrets()
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        cli.main([
            "--url", HEX_SENTINEL, "--json", "download", "ECON101", "--week",
            "1", "--index", "0", "--output", HEX_SENTINEL,
        ])
    captured = capsys.readouterr()
    assert HEX_SENTINEL not in captured.out + captured.err


def test_every_option_naming_a_file_or_folder_is_one_given_back():
    """The list of path options is the parser's, and nothing more.

    An option missing from it keeps a hash-named folder struck out; an
    option on it that is not a path would hand a pasted token back.
    """
    import argparse

    from worsaga import cli

    named: dict[str, set[str]] = {}
    pending = [cli._build_parser()]
    while pending:
        parser = pending.pop()
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                pending.extend(action.choices.values())
            elif action.option_strings and action.nargs != 0:
                named.setdefault(action.dest, set()).add(str(action.metavar))
    paths = {
        dest for dest, metavars in named.items()
        if metavars & {"PATH", "DIR", "FILE"}
    }
    assert paths == set(cli._PATH_DESTS)
    assert all(named[dest] <= {"PATH", "DIR", "FILE"} for dest in paths)


def test_a_credentials_file_shaped_like_a_token_comes_back_whole(
    capsys, monkeypatch, tmp_path,
):
    """--creds-path names a file, so it is given back like --output."""
    from worsaga import cli

    redact.forget_secrets()
    for name in ("WORSAGA_URL", "WORSAGA_TOKEN", "WORSAGA_USERID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / HEX_SENTINEL).write_text(json.dumps({
        "url": "https://moodle.example.edu", "userid": 7,
    }), encoding="utf-8")
    cli.main(["--json", "--creds-path", HEX_SENTINEL, "config"])
    captured = capsys.readouterr()
    found = json.loads(captured.out)["config_path"]
    assert Path(found) == (tmp_path / HEX_SENTINEL).resolve()
    assert REDACTED not in captured.out
    assert known_secrets() == ()


def test_a_stdin_run_redacts_the_token_and_nothing_else(capsys, monkeypatch):
    """The other half of that trade, end to end through a real command."""
    from worsaga import cli

    redact.forget_secrets()
    monkeypatch.delenv("WORSAGA_TOKEN", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{SENTINEL}\n"))
    cli.main(["--demo", "--token-stdin", "notifications"])
    captured = capsys.readouterr()
    assert SENTINEL not in captured.out
    assert REDACTED not in captured.out
    assert "notifications" not in known_secrets()


def test_output_held_by_the_wrapper_is_not_lost_at_exit(capsys, monkeypatch):
    """A command whose last line has no newline must still be printed."""
    from worsaga import cli

    def _partial(args):
        print("tail with no newline", end="")

    monkeypatch.setattr(cli, "cmd_courses", _partial)
    cli.main(["--demo", "courses"])
    assert "tail with no newline" in capsys.readouterr().out


# ── The same guarantees in a real process ─────────────────────────
#
# Everything above runs inside pytest, where ``sys.stdout``/``sys.stderr``
# are already capture objects and the process never actually ends. The
# crash path is precisely where those differences matter: what leaked was
# the interpreter's own traceback printer writing to a stderr that
# ``main()``'s ``finally`` had just restored. So these three drive real
# children, wrapper install and restore included.


def _child_env(tmp_path, **overrides):
    """An environment for a child that escapes the isolation fixture.

    Every path and credential the child could resolve is pinned here. An
    *empty* creds file rather than an unset ``WORSAGA_CREDS_PATH``,
    because unset falls through to the developer's real ``config.json``.
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_REPO_ROOT / "src")
    for var in ("WORSAGA_URL", "WORSAGA_TOKEN", "WORSAGA_USERID",
                "WORSAGA_DEMO"):
        env.pop(var, None)
    creds = tmp_path / "empty-config.json"
    creds.write_text("{}")
    env["WORSAGA_CREDS_PATH"] = str(creds)
    env["WORSAGA_CACHE_PATH"] = str(tmp_path / "cache.db")
    env["WORSAGA_INDEX_PATH"] = str(tmp_path / "search.db")
    env["WORSAGA_STATE_DIR"] = str(tmp_path / "state")
    env["WORSAGA_DOWNLOADS_DIR"] = str(tmp_path / "downloads")
    env.update(overrides)
    return env


def _run_child(args, tmp_path, **env_overrides):
    return subprocess.run(
        [sys.executable, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        cwd=str(_REPO_ROOT),
        env=_child_env(tmp_path, **env_overrides),
        timeout=60,
    )


#: Drives the real ``main()`` into an exception nothing expects, with the
#: configured token woven into its message the way a urllib error carrying
#: an authenticated URL would carry it.
_CRASH_DRIVER = '''\
import os

from worsaga import cli


class UnexpectedFailure(Exception):
    """Deliberately outside _main's except chain."""


def _boom(args):
    raise UnexpectedFailure(
        "upstream failure for https://moodle.example.edu"
        "/webservice/pluginfile.php?token=" + os.environ["WORSAGA_TOKEN"]
    )


cli.cmd_courses = _boom
cli.main(["--demo", "courses"])
'''


def test_a_real_process_redacts_an_unexpected_traceback(tmp_path):
    """The gap itself: a crash used to print the token to a bare stderr.

    Injected from a driver script rather than through a hook in the CLI:
    a production switch that makes Worsaga crash on demand would be a
    worse thing to own than this file.
    """
    driver = tmp_path / "crash_driver.py"
    driver.write_text(_CRASH_DRIVER)
    proc = _run_child([str(driver)], tmp_path, WORSAGA_TOKEN=SENTINEL)

    assert proc.returncode != 0
    assert SENTINEL not in proc.stderr
    assert SENTINEL not in proc.stdout
    assert "Traceback" in proc.stderr
    assert "UnexpectedFailure" in proc.stderr
    assert REDACTED in proc.stderr


#: Ends the command the way ``sys.exit("message")`` does — the form whose
#: text only the interpreter ever prints, and only after main() has put
#: the unwrapped stderr back.
_EXIT_DRIVER = '''\
import os
import sys

from worsaga import cli


def _bail(args):
    sys.exit(
        "fatal: could not reach https://moodle.example.edu"
        "/webservice/rest/server.php?wstoken=" + os.environ["WORSAGA_TOKEN"]
    )


cli.cmd_courses = _bail
cli.main(["--demo", "courses"])
'''

#: The same shape with an integer code, which the interpreter exits on
#: without printing anything at all.
_SILENT_EXIT_DRIVER = '''\
import sys

from worsaga import cli


def _bail(args):
    sys.exit(7)


cli.cmd_courses = _bail
cli.main(["--demo", "courses"])
'''


def test_a_real_process_redacts_a_text_carrying_exit_code(tmp_path):
    """Only a real interpreter prints a SystemExit code, so only it shows this."""
    driver = tmp_path / "exit_driver.py"
    driver.write_text(_EXIT_DRIVER)
    proc = _run_child([str(driver)], tmp_path, WORSAGA_TOKEN=SENTINEL)

    # Exactly what an unredacted run did: the message on stderr, status 1.
    assert proc.returncode == 1
    assert SENTINEL not in proc.stderr
    assert SENTINEL not in proc.stdout
    assert "fatal: could not reach" in proc.stderr
    assert REDACTED in proc.stderr


def test_a_real_process_exits_silently_on_an_integer_code(tmp_path):
    """The other half: an int code still exits with itself, saying nothing."""
    driver = tmp_path / "silent_exit_driver.py"
    driver.write_text(_SILENT_EXIT_DRIVER)
    proc = _run_child([str(driver)], tmp_path, WORSAGA_TOKEN=SENTINEL)

    assert proc.returncode == 7
    assert proc.stderr == ""
    assert proc.stdout == ""


def test_a_real_process_redacts_a_token_shaped_argument(tmp_path):
    """``worsaga --token-stdin <32 hex>``: argparse echoes what it rejects."""
    proc = _run_child(
        ["-m", "worsaga.cli", "--token-stdin", HEX_SENTINEL], tmp_path,
    )

    assert proc.returncode != 0
    assert HEX_SENTINEL not in proc.stderr
    assert HEX_SENTINEL not in proc.stdout
    assert REDACTED in proc.stderr


#: Interrupts the run where ``_main``'s own handler does not reach.
#:
#: This is the trap. An interrupt raised *inside* a command never leaked:
#: ``_main`` catches it and exits 130, and a test aimed there comes back
#: clean while the hole is wide open. Parser construction is outside that
#: guard, and so are argument parsing and ``_apply_token_source``.
#:
#: ``{body}`` is what the replaced ``_build_parser`` does.
_INTERRUPT_DRIVER = '''\
import os

from worsaga import cli


def _interrupted():
{body}


cli._build_parser = _interrupted
cli.main(["--demo", "courses"])
'''

#: A KeyboardInterrupt with a message of its own. Not what the signal
#: raises — what a library raises.
_INTERRUPT_WITH_TEXT = '''\
    raise KeyboardInterrupt(
        "interrupted at startup https://moodle.example.edu"
        "/webservice/rest/server.php?token=" + os.environ["WORSAGA_TOKEN"]
    )'''

#: What a real Ctrl-C looks like when it lands inside an ``except`` block:
#: no message of its own, and the handled exception behind it as
#: ``__context__``, which the traceback printer walks to and prints.
_INTERRUPT_WITH_CONTEXT = '''\
    try:
        raise RuntimeError(
            "reading credentials from https://moodle.example.edu"
            "/webservice/rest/server.php?token=" + os.environ["WORSAGA_TOKEN"]
        )
    except RuntimeError:
        raise KeyboardInterrupt'''

#: An ordinary Ctrl-C: nothing to redact, nothing chained behind it.
_INTERRUPT_BARE = "    raise KeyboardInterrupt"


def _run_interrupt_child(body, tmp_path, **env_overrides):
    driver = tmp_path / "interrupt_driver.py"
    driver.write_text(_INTERRUPT_DRIVER.format(body=body))
    return _run_child([str(driver)], tmp_path, **env_overrides)


def test_a_real_process_redacts_a_text_carrying_interrupt(tmp_path):
    """``KeyboardInterrupt`` was the one ending re-raised untouched."""
    proc = _run_interrupt_child(
        _INTERRUPT_WITH_TEXT, tmp_path, WORSAGA_TOKEN=SENTINEL,
    )

    assert proc.returncode != 0
    assert SENTINEL not in proc.stderr
    assert SENTINEL not in proc.stdout
    # Reported, not swallowed, and still an interrupt: the message says
    # where the run stopped, minus the one value that must not go out.
    assert "interrupted at startup" in proc.stderr
    assert REDACTED in proc.stderr
    assert "KeyboardInterrupt" in proc.stderr


def test_a_real_process_cuts_the_chain_behind_an_interrupt(tmp_path):
    """The bare interrupt leaked too, through what was chained to it.

    Nothing about the interrupt itself carries a token here. The token is
    in the exception it was raised while handling, which the interpreter
    prints above it under "During handling of the above exception".
    """
    proc = _run_interrupt_child(
        _INTERRUPT_WITH_CONTEXT, tmp_path, WORSAGA_TOKEN=SENTINEL,
    )

    assert proc.returncode != 0
    assert SENTINEL not in proc.stderr
    assert SENTINEL not in proc.stdout
    assert "During handling of the above exception" not in proc.stderr
    assert "RuntimeError" not in proc.stderr
    assert proc.stderr.rstrip().endswith("KeyboardInterrupt")


def test_a_real_process_ends_an_ordinary_interrupt_as_it_always_did(tmp_path):
    """The case users actually hit, and the one that must not change.

    A guard rather than a regression — it passed before any of the above
    existed. Ctrl-C delivers a bare ``KeyboardInterrupt``: no message to
    redact, nothing chained behind it, so every step taken on the way past
    is a no-op and the interpreter's own interrupt handling still ends the
    process. Nothing starred out, nothing added.
    """
    proc = _run_interrupt_child(_INTERRUPT_BARE, tmp_path)

    assert proc.returncode != 0
    assert REDACTED not in proc.stderr
    assert REDACTED not in proc.stdout
    assert "During handling of the above exception" not in proc.stderr
    # The exception line the interpreter prints for an interrupt with
    # nothing in it: the type on its own, no colon, no message.
    assert proc.stderr.rstrip().endswith("\nKeyboardInterrupt")
    # And it is the interpreter's own ending for an uncaught interrupt,
    # not a SystemExit wearing its name. Compared against a child that
    # does nothing else rather than written out as a number: POSIX
    # re-raises SIGINT, Windows exits STATUS_CONTROL_C_EXIT, and each
    # reports it differently again.
    bare = _run_child(["-c", "raise KeyboardInterrupt"], tmp_path)
    assert proc.returncode == bare.returncode


#: Breaks the drain in the ``finally``, which runs after every ending
#: there is and reports what it could not write — which is whatever the
#: command produced.
_DRAIN_DRIVER = '''\
import os

from worsaga import cli
from worsaga.redact import RedactingStream


class _FlakyStream(RedactingStream):
    def flush(self):
        raise RuntimeError(
            "disk error writing https://moodle.example.edu"
            "/webservice/pluginfile.php?token=" + os.environ["WORSAGA_TOKEN"]
        )


cli.RedactingStream = _FlakyStream
cli.main(["--demo", "courses"])
'''


def test_a_real_process_redacts_a_failed_drain(tmp_path):
    """The last thing that can escape, and it escapes latest of all.

    The drain runs inside the ``finally``, and its inner ``finally`` has
    already put the unwrapped streams back by the time anything it raised
    left ``main()`` — so the interpreter printed that exception exactly as
    it stood. Only ``OSError`` and ``ValueError`` were ever expected there.
    """
    driver = tmp_path / "drain_driver.py"
    driver.write_text(_DRAIN_DRIVER)
    proc = _run_child([str(driver)], tmp_path, WORSAGA_TOKEN=SENTINEL)

    assert SENTINEL not in proc.stderr
    assert SENTINEL not in proc.stdout
    # Still a failure, still loud, still non-zero: a stream that cannot be
    # flushed is a real fault, and swallowing it would trade a leak for a
    # lie about what reached the terminal.
    assert proc.returncode != 0
    assert "disk error writing" in proc.stderr
    assert REDACTED in proc.stderr
    # And the streams were restored on the way out, so the command's own
    # output — written before the drain gave way — is still there.
    assert "ECON101" in proc.stdout


#: A Ctrl-C arriving in the one window the other interrupt tests miss:
#: while the wrappers are being drained, after the command has finished.
_DRAIN_INTERRUPT_DRIVER = '''\
from worsaga import cli
from worsaga.redact import RedactingStream


class _InterruptedStream(RedactingStream):
    def flush(self):
        raise KeyboardInterrupt


cli.RedactingStream = _InterruptedStream
cli.main(["--demo", "courses"])
'''


def test_a_real_process_ends_a_drain_interrupt_as_an_interrupt(tmp_path):
    """The status is the point, and only a real process has one.

    Caught by the drain's ``BaseException`` handler, a Ctrl-C here came
    out as a ``RuntimeError`` about a drain failure that never happened,
    and the process exited 1 rather than on the interrupt's own status —
    a user who pressed Ctrl-C while output was flushing got a spurious
    crash. Compared against a child that does nothing but raise one,
    rather than against a written-out number.
    """
    driver = tmp_path / "drain_interrupt_driver.py"
    driver.write_text(_DRAIN_INTERRUPT_DRIVER)
    proc = _run_child([str(driver)], tmp_path)
    bare = _run_child(["-c", "raise KeyboardInterrupt"], tmp_path)

    assert proc.returncode == bare.returncode
    assert "RuntimeError" not in proc.stderr
    assert "could not drain" not in proc.stderr
    assert proc.stderr.rstrip().endswith("\nKeyboardInterrupt")
    # The command's own output still made it out before the interrupt.
    assert "ECON101" in proc.stdout


def test_a_real_process_leaves_a_subcommand_word_alone(tmp_path):
    """The trade the shape rule protects, in the output that shows it.

    ``--token-stdin notifications`` is a perfectly ordinary invocation
    with a stray flag; the failure here is the stray flag. Argparse prints
    the whole list of command names on its way out, and every one of them
    has to still be readable — which is what registering the item after a
    value-less flag unconditionally would have destroyed.
    """
    proc = _run_child(
        ["-m", "worsaga.cli", "--token-stdin", "notifications", "--nope"],
        tmp_path,
    )

    assert proc.returncode != 0
    assert "notifications" in proc.stderr
    assert REDACTED not in proc.stderr
    assert REDACTED not in proc.stdout


# ── Property sweep: every MCP tool ────────────────────────────────


@pytest.fixture
def leaky_mcp(monkeypatch, tmp_path):
    """The MCP module served by the leaking client, writes in tmp_path.

    With every capability granted. The sweep is of what each tool can
    hand back, and under the default profile the tools that read other
    people's writing answer without reading it: the sync is refused, the
    digest leaves three sections empty, and the replay has nothing to
    replay.
    """
    pytest.importorskip("mcp")
    from worsaga import mcp_server

    monkeypatch.setattr(
        mcp_server, "ACTIVE_CAPABILITIES", frozenset(mcp_server.MCP_CAPABILITIES),
    )
    remember_secret(SENTINEL)
    monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "search.db"))
    monkeypatch.setenv("WORSAGA_STATE_DIR", str(tmp_path / "state"))
    client = _LeakyDemoClient(SENTINEL)
    monkeypatch.setattr(mcp_server, "_get_client", lambda: client)
    monkeypatch.setattr(
        mcp_server, "default_downloads_dir", lambda: tmp_path / "downloads",
    )
    monkeypatch.setattr(
        mcp_server, "announce_third_party_collection", lambda *a, **k: False,
    )
    return mcp_server


def _mcp_calls(server):
    """Every tool, gated or not, with arguments the demo dataset satisfies."""
    course = next(
        c["id"] for c in server.list_courses() if c["shortname"] == "ECON101"
    )
    assignments = server.get_assignments(course)
    assignment_id = assignments[0]["id"] if assignments else 0
    return {
        "list_courses": lambda: server.list_courses(),
        "get_deadlines": lambda: server.get_deadlines(),
        "get_grades": lambda: server.get_grades(),
        "get_grade_summary": lambda: server.get_grade_summary(),
        "get_assignments": lambda: server.get_assignments(),
        "get_assignment_status": lambda: server.get_assignment_status(
            course, assignment_id,
        ),
        "get_course_forums": lambda: server.get_course_forums(course),
        "get_forum_discussions": lambda: server.get_forum_discussions(course),
        "get_latest_updates": lambda: server.get_latest_updates(),
        "get_notifications": lambda: server.get_notifications(),
        "get_messages": lambda: server.get_messages(),
        "get_digest": lambda: server.get_digest(),
        "get_calendar_events": lambda: server.get_calendar_events(),
        "get_course_contents": lambda: server.get_course_contents(course),
        "get_week_materials": lambda: server.get_week_materials(course, "1"),
        "search_course_content": lambda: server.search_course_content(
            course, "week",
        ),
        "get_weekly_summary": lambda: server.get_weekly_summary(course, "1"),
        "download_material": lambda: server.download_material(
            course, "1", index=0,
        ),
        "extract_material": lambda: server.extract_material(
            course, "1", index=0,
        ),
        "sync_now": lambda: server.sync_now(categories="all"),
        "get_changes": lambda: server.get_changes(),
        "build_search_index": lambda: server.build_search_index(course, "1"),
        "search_text": lambda: server.search_text("week"),
        "export_study_pack": lambda: server.export_study_pack(course, "1"),
        "get_autosync_status": lambda: server.get_autosync_status(),
        "get_connection_info": lambda: server.get_connection_info(),
    }


def test_the_sweep_covers_every_mcp_tool(leaky_mcp):
    assert set(_mcp_calls(leaky_mcp)) == set(leaky_mcp.ALL_TOOLS)


def _an_error(result):
    """Whether a tool answered with an error instead of what it was asked for.

    An error carries ``error``: alone, with an ``error_code``, or with the
    ``candidates`` a material selection that found nothing lists. Or it
    is a run whose ``outcome`` is ``failed``. The one answer that carries
    ``error`` as part of what was asked for is the scheduled-sync check,
    which reports a scheduler it could not ask as ``state`` ``unknown``
    and says why there.
    """
    records = result if isinstance(result, list) else [result]
    return any(
        isinstance(record, dict) and (
            ("error" in record and "state" not in record)
            or "error_code" in record
            or record.get("outcome") == "failed"
        )
        for record in records
    )


@pytest.mark.parametrize("answer", [
    {"error": "No materials found for week '99'.", "candidates": []},
    {"error": "2 files match.", "candidates": [{"index": 0}, {"index": 1}]},
    {"error": "no such course", "error_code": "course_not_found"},
    [{"error": "slow down", "error_code": "rate_limited"}],
    {"error": "a bare refusal"},
    {"outcome": "failed", "warnings": []},
])
def test_the_sweep_knows_an_error_when_it_sees_one(answer):
    assert _an_error(answer)


@pytest.mark.parametrize("answer", [
    {"platform": "linux", "installed": False, "state": "unknown",
     "error": "systemctl not found; cannot inspect user systemd"},
    {"outcome": "success", "warnings": ["one course could not be read"]},
    {"notifications": []},
    [],
])
def test_and_an_answer_when_it_sees_one(answer):
    assert not _an_error(answer)


def test_the_sweep_knows_a_material_selection_that_found_nothing(leaky_mcp):
    """What the two material tools really answer for a week with none."""
    course = next(
        c["id"] for c in leaky_mcp.list_courses() if c["shortname"] == "ECON101"
    )
    for answer in (
        leaky_mcp.download_material(course, "99", index=0),
        leaky_mcp.extract_material(course, "99", index=0),
    ):
        assert _an_error(answer), answer


def test_no_mcp_tool_returns_the_token(leaky_mcp):
    from collections import Counter

    client = leaky_mcp._get_client()
    # A first sync is the baseline and records no change. One discussion
    # posted after it is a change the sweep's own sync records, so the
    # replay below has events - forum ones among them - to hand back.
    assert leaky_mcp.sync_now(categories="all")["outcome"] == "success"
    client._data["discussions"][6101].append({
        "discussion": 399, "name": "A question after the baseline",
        "userfullname": "Demo Student", "created": int(time.time()),
        "timemodified": int(time.time()), "numunread": 1,
    })

    answered, read_by = {}, {}
    for name, call in _mcp_calls(leaky_mcp).items():
        before = Counter(client.reads)
        result = call()
        read_by[name] = client.reads - before
        rendered = json.dumps(result, default=str)
        assert SENTINEL not in rendered, name
        # An error answers without reading: a sweep through refusals
        # asserts nothing about what the tool hands back when it works.
        assert not _an_error(result), (name, rendered[:400])
        answered[name] = result

    # The sources other people write were read, by the tools that gather
    # them in one call as well as by their own.
    for source in ("_get_forum_discussions", "get_popup_notifications", "get_messages"):
        assert read_by["get_digest"][source] > 0, source
    assert read_by["sync_now"]["_get_forum_discussions"] > 0
    assert answered["sync_now"]["categories"]["forums"]["synced"] is True
    assert "withheld" not in answered["get_digest"]
    assert answered["get_digest"]["updates"] and answered["get_digest"]["messages"]
    assert answered["get_notifications"]["notifications"]
    assert "forums" in {event["category"] for event in answered["get_changes"]}


def test_an_mcp_result_is_redacted_however_deeply_nested(leaky_mcp):
    from unittest.mock import patch

    leaky = {"a": [{"b": {"c": f"https://x/f.php?token={SENTINEL}"}}]}
    with patch.object(leaky_mcp, "_autosync_status", return_value=leaky):
        result = leaky_mcp.get_autosync_status()
    assert SENTINEL not in json.dumps(result)
    assert result["a"][0]["b"]["c"].endswith(REDACTED)


def test_an_mcp_result_key_is_redacted(leaky_mcp):
    """A mapping key used to walk straight out."""
    from unittest.mock import patch

    with patch.object(
        leaky_mcp, "_autosync_status", return_value={SENTINEL: "value"},
    ):
        result = leaky_mcp.get_autosync_status()
    assert SENTINEL not in json.dumps(result)
    assert result == {REDACTED: "value"}


def test_an_mcp_exception_message_is_redacted(leaky_mcp):
    from unittest.mock import patch

    def _boom():
        raise RuntimeError(f"upstream rejected wstoken={SENTINEL}")

    with patch.object(leaky_mcp, "_autosync_status", side_effect=_boom):
        with pytest.raises(RuntimeError) as excinfo:
            leaky_mcp.get_autosync_status()
    assert SENTINEL not in str(excinfo.value)
    assert REDACTED in str(excinfo.value)


def test_an_ordinary_exception_keeps_its_type(leaky_mcp):
    from unittest.mock import patch

    with patch.object(
        leaky_mcp, "_autosync_status", side_effect=KeyError("nope"),
    ):
        with pytest.raises(KeyError):
            leaky_mcp.get_autosync_status()


def test_an_argument_validation_failure_is_redacted(leaky_mcp):
    """The SDK validates *before* the tool body, so the wrapper never sees it.

    A token passed where an int belongs comes back as a ToolError quoting
    the offending ``input_value`` — which is the token.
    """
    with pytest.raises(Exception) as excinfo:
        asyncio.run(
            leaky_mcp.mcp.call_tool(
                "get_deadlines", {"lookahead_days": SENTINEL},
            )
        )
    message = str(excinfo.value)
    assert SENTINEL not in message
    # Struck where it is quoted. The SDK's 2.x line quotes nothing.
    assert REDACTED in message or "input_value" not in message


def test_a_fresh_server_is_armed_before_the_first_call(monkeypatch):
    """The registry used to be armed only by the first tool body.

    Argument validation runs *before* any tool body, so on a server that
    had not answered a call yet there was nothing registered to strip: a
    token pasted into a mistyped argument came back verbatim in the
    ToolError. Start-up arms it instead.
    """
    pytest.importorskip("mcp")
    from worsaga import mcp_server

    redact.forget_secrets()
    monkeypatch.setenv("WORSAGA_DEMO", "1")
    monkeypatch.setenv("WORSAGA_TOKEN", SENTINEL)
    assert known_secrets() == ()

    mcp_server._arm_redaction()
    assert SENTINEL in known_secrets()

    with pytest.raises(Exception) as excinfo:
        asyncio.run(
            mcp_server.mcp.call_tool(
                "get_deadlines", {"lookahead_days": SENTINEL},
            )
        )
    message = str(excinfo.value)
    assert SENTINEL not in message
    # Struck where it is quoted. The SDK's 2.x line quotes nothing.
    assert REDACTED in message or "input_value" not in message


def test_arming_an_unconfigured_server_does_not_raise(monkeypatch):
    """No credentials is a normal way to start; it must not stop the server."""
    pytest.importorskip("mcp")
    from worsaga import mcp_server

    redact.forget_secrets()
    monkeypatch.delenv("WORSAGA_TOKEN", raising=False)
    monkeypatch.delenv("WORSAGA_URL", raising=False)
    mcp_server._arm_redaction()
    assert known_secrets() == ()


@pytest.mark.parametrize(
    "creds",
    [
        {"url": "http://not-https.example.edu", "token": SENTINEL, "userid": 7},
        {"url": "https://moodle.example.edu", "token": SENTINEL,
         "userid": "not-a-number"},
        {"url": "", "token": SENTINEL},
    ],
    ids=["invalid-url", "invalid-userid", "missing-url"],
)
def test_a_malformed_config_still_arms_the_token(monkeypatch, tmp_path, creds):
    """The token is real even when the rest of the file is not.

    ``MoodleConfig.load`` validates as it goes, so a bad URL or user id
    raises before anything registers — and that file's owner is exactly
    who then sees a startup error quoting their settings back. The raw
    JSON is read for the token first, so a configuration mistake cannot
    cost the redactor its secret.
    """
    pytest.importorskip("mcp")
    from worsaga import mcp_server

    redact.forget_secrets()
    for name in ("WORSAGA_TOKEN", "WORSAGA_URL", "WORSAGA_USERID"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "creds.json"
    path.write_text(json.dumps(creds), encoding="utf-8")
    monkeypatch.setenv("WORSAGA_CREDS_PATH", str(path))

    mcp_server._arm_redaction()

    assert SENTINEL in known_secrets()


@pytest.mark.parametrize(
    "contents", ["not json at all", "[]", ""], ids=["garbage", "list", "empty"],
)
def test_an_unusable_config_file_arms_nothing_and_raises_nothing(
    monkeypatch, tmp_path, contents,
):
    pytest.importorskip("mcp")
    from worsaga import mcp_server

    redact.forget_secrets()
    for name in ("WORSAGA_TOKEN", "WORSAGA_URL", "WORSAGA_USERID"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "creds.json"
    path.write_text(contents, encoding="utf-8")
    monkeypatch.setenv("WORSAGA_CREDS_PATH", str(path))

    mcp_server._arm_redaction()

    assert known_secrets() == ()


def test_a_valid_call_through_the_server_still_works(leaky_mcp):
    """The override must not change the success path."""
    result = asyncio.run(
        leaky_mcp.mcp.call_tool("get_deadlines", {"lookahead_days": 7})
    )
    assert SENTINEL not in json.dumps(result, default=str)


def test_a_rate_limit_error_stays_token_free(leaky_mcp):
    from unittest.mock import patch

    from worsaga.client import MoodleRateLimitedError

    def _limited():
        raise MoodleRateLimitedError(
            f"slow down (wstoken={SENTINEL})", status=429,
        )

    with patch.object(leaky_mcp, "_autosync_status", side_effect=_limited):
        result = leaky_mcp.get_autosync_status()
    assert result["error_code"] == "rate_limited"
    assert SENTINEL not in result["error"]


# ── A name cut for a column is redacted first ────────────────────


def _longest_piece(text: str, secret: str = HEX_SENTINEL) -> int:
    """The longest run of *secret*'s characters, in order, found in *text*."""
    longest = 0
    for start in range(len(secret)):
        for end in range(len(secret), start + longest, -1):
            if secret[start:end] in text:
                longest = end - start
                break
    return longest


def _secret_in_names_client():
    """The demo site with the token in a module's name and an event's type.

    Each sits where a line of human output cuts it. The module's name has
    twenty characters before the token, so the summary's overview line
    (fifty characters a name) and the search table (thirty) both end
    inside it; the event's type is a column twelve wide.
    """
    from worsaga.demo import DemoMoodleClient

    class _Client(DemoMoodleClient):
        MODULE = "Week 3 slides, part " + HEX_SENTINEL

        def get_course_contents(self, course_id):
            sections = super().get_course_contents(course_id)
            for section in sections:
                if section.get("name", "").startswith("Week 3"):
                    section["modules"].append({
                        "id": 990031, "name": self.MODULE, "modname": "resource",
                    })
            return sections

        def get_calendar_events(self, course_ids=None, timestart=None, timeend=None):
            payload = super().get_calendar_events(course_ids, timestart, timeend)
            payload["events"].append({
                "id": 690, "courseid": 101, "name": "Week 3 problem class",
                "description": "", "eventtype": HEX_SENTINEL,
                "timestart": int(time.time()) + 86400, "timeduration": 0,
            })
            return payload

    return _Client


class TestACutColumnNeverShowsPartOfTheToken:
    """The overview line, and the search, calendar and change tables.

    Each cut a name to its width and left redaction to the way out, where
    the stream recognises a secret only whole: what a cut kept of the
    token was printed.
    """

    @pytest.fixture(autouse=True)
    def _site(self, monkeypatch):
        from worsaga import cli

        remember_secret(HEX_SENTINEL)
        monkeypatch.setattr(cli, "DemoMoodleClient", _secret_in_names_client())

    @staticmethod
    def _printed(capsys, *argv: str) -> str:
        from worsaga.cli import main

        main(["--demo", *argv])
        captured = capsys.readouterr()
        return captured.out + captured.err

    def test_the_summary_overview_line(self, capsys):
        printed = self._printed(capsys, "summary", "ECON101", "--week", "3")
        assert f"Week 3 slides, part {REDACTED}" in printed
        assert _longest_piece(printed) < 6, printed

    def test_the_search_table(self, capsys):
        printed = self._printed(capsys, "search", "ECON101", "slides, part")
        assert f"Week 3 slides, part {REDACTED}" in printed
        assert _longest_piece(printed) < 6, printed

    def test_the_calendar_table(self, capsys):
        printed = self._printed(capsys, "calendar", "ECON101")
        assert "Week 3 problem class" in printed
        assert _longest_piece(printed) < 6, printed

    def test_the_change_table(self, capsys, monkeypatch):
        from worsaga import cli

        change = {
            "detected_at": int(time.time()), "kind": "new_file",
            "course_shortname": HEX_SENTINEL, "title": "Week 3 slides",
        }
        monkeypatch.setattr(cli, "get_recent_changes", lambda *a, **k: [change])
        printed = self._printed(capsys, "changes")
        assert "Week 3 slides" in printed
        assert _longest_piece(printed) < 6, printed

    def test_an_ordinary_name_is_cut_where_it_always_was(self):
        """Guards the guard: the overview line still keeps fifty characters."""
        from worsaga.sections import summarize_modules

        name = "Lecture slides " + "x" * 60
        overview = summarize_modules([{"name": name, "modname": "resource"}])
        assert overview == f"Slides: {name[:50]}"


# ── A file name struck in place, and every later pass ─────────────

#: Names a listing is given, and the name it shows for each.
LISTED = [
    ("lexer_token=int.txt", "lexer_token=***.txt"),
    ("token=answer.txt", "token=***.txt"),
    ("x%3Fwstoken%3Dabcdef.txt", "x%3Fwstoken%3D***.txt"),
    (f"notes-{HEX_SENTINEL}.txt", "notes-***.txt"),
    ("week1_slides.pdf", "week1_slides.pdf"),
]

#: Names and links as they come, credential-shaped or not.
CORPUS = [
    *(raw for raw, _ in LISTED),
    *(shown for _, shown in LISTED),
    "token=abc.txt",
    "see token=abc.txt and more",
    "token=***.",
    "token=***.tar.gz",
    "token=***.abcdefghijk",
    "sesskey=***.p-d",
    f"token=***.{HEX_SENTINEL}",
    "100%25 done.pdf",
    f"https://moodle.example.edu/webservice/pluginfile.php/1/a.pdf?token={HEX_SENTINEL}",
    f"https://moodle.example.edu/pluginfile.php/1/a.pdf?token={HEX_SENTINEL}.pdf&x=1",
    "https://moodle.example.edu/x.php?wstoken=SOMEONEELSE&a=1",
    "https://moodle.example.edu/go?next=https%3A%2F%2Fmoodle.example.edu"
    "%2Ff.php%3Ftoken%3DHIDEME%26p%3D2",
    "go?u=x%253Ftoken%253DHIDEME%2526p%253D2",
    "https://moodle.example.edu/pluginfile.php/1/lexer_token=int.txt?forcedownload=1",
    "https://moodle.example.edu/mod/resource/view.php?id=7&sesskey=abc123XYZ0#top",
    "a\x1b[31m token=red\x1b[0m.txt",
]

#: Every later pass a struck name meets on its way out.
PASSES = {
    "redact_text": redact_text,
    "fit_to_leave": fit_to_leave,
    "redact_server_text": redact_server_text,
    "redact_payload": redact_payload,
}


def _streamed(*pieces: str) -> str:
    sink = io.StringIO()
    stream = RedactingStream(sink)
    for piece in pieces:
        stream.write(piece)
    stream.flush()
    return sink.getvalue()


def _streamed_bytes(*pieces: str) -> str:
    sink = io.BytesIO()
    stream = RedactingBytesStream(sink)
    for piece in pieces:
        stream.write(piece.encode())
    stream.flush()
    return sink.getvalue().decode()


class TestRedactingAgainChangesNothing:
    @pytest.fixture(autouse=True)
    def _armed(self):
        remember_secret(HEX_SENTINEL)

    @pytest.mark.parametrize("name", list(PASSES))
    @pytest.mark.parametrize("text", CORPUS)
    def test_redacting_twice_is_redacting_once(self, name, text):
        once = PASSES[name](text)
        assert PASSES[name](once) == once
        assert HEX_SENTINEL not in once

    @pytest.mark.parametrize("raw,shown", LISTED)
    def test_the_listing_shows_a_struck_name_with_its_extension(self, raw, shown):
        assert material_display_name({"file_name": raw}) == shown

    @pytest.mark.parametrize("name", list(PASSES))
    @pytest.mark.parametrize("raw,shown", LISTED)
    def test_a_struck_name_survives_every_later_pass(self, name, raw, shown):
        assert PASSES[name](shown) == shown

    @pytest.mark.parametrize("line", [
        "Downloading {}...\n",
        "saved ({}), and {}.\n",
        "{}\n",
    ])
    @pytest.mark.parametrize("raw,shown", LISTED)
    def test_a_struck_name_survives_the_streams(self, raw, shown, line):
        """Quoted in prose, with the punctuation a sentence puts after it."""
        text = line.format(shown, shown)
        assert _streamed(text) == text
        assert _streamed_bytes(text) == text

    @pytest.mark.parametrize("text,once", [
        ("token=abc.txt", "token=***"),
        ("see token=abc.txt now", "see token=*** now"),
        ("token=answer.tar.gz", "token=***"),
        (f"token={HEX_SENTINEL}.pdf", "token=***"),
        (f"token=***.{HEX_SENTINEL}", "token=***"),
        ("token=***.", "token=***"),
        ("token=***.abcdefghijk", "token=***"),
        ("sesskey=***.p-d", "sesskey=***"),
        ("token=****.txt", "token=***"),
        ("token=abc.txt...", "token=***"),
        ("token=***.txt.pdf", "token=***"),
    ])
    def test_a_real_value_is_struck_whole_as_it_always_was(self, text, once):
        """Only the marker the text already held, and a plain extension.

        A value this rule strikes becomes the marker alone, so nothing it
        strikes can come out looking like a struck name - and a secret
        replaced in the same pass, with an extension after it, is still a
        value to strike whole.
        """
        assert redact_text(text) == once

    @pytest.mark.parametrize("text", [
        "see token=abc.txt now\n",
        "see lexer_token=***.txt now\n",
        "Extracting lexer_token=***.txt...\n",
        "Extracting token=abc.txt...\n",
        "end token=abc.txt",
        "end lexer_token=***.txt",
        "x%3Fwstoken%3D***.txt rest\n",
        f"u?token={HEX_SENTINEL}.pdf x",
        "token=***. rest\n",
        "token=*abc.txt",
        "a token= b\n",
    ])
    def test_split_anywhere_a_value_reads_as_it_would_whole(self, text):
        """However a value arrives, the stream decides it as one piece.

        ``token=abc`` then ``.txt`` must not read as a struck name, and
        ``lexer_token=*`` then ``**.txt`` must not lose its extension.
        """
        whole = fit_to_leave(text)
        for cut in range(len(text) + 1):
            head, tail = text[:cut], text[cut:]
            assert _streamed(head, tail) == whole, cut
            assert _streamed(head, "", tail) == whole, cut
            assert _streamed_bytes(head, tail) == redact_text(text), cut


# ── A struck name at the CLI's and the MCP server's surfaces ──────


def _client_offering(file_name: str):
    client = MagicMock()
    client.base_url = "https://moodle.example.com"
    client.get_courses.return_value = [
        {"id": 42, "shortname": "ECON101", "fullname": "Economics 100"},
    ]
    client.get_course_contents.return_value = [{
        "id": 1, "name": "Week 1", "section": 1,
        "modules": [{
            "id": 13, "name": "Lexer notes", "modname": "resource",
            "contents": [{
                "type": "file",
                "filename": file_name,
                "fileurl": "https://moodle.example.com/pluginfile.php/0/x.txt",
                "filesize": 10,
                "mimetype": "text/plain",
                "timemodified": 1700000000,
            }],
        }],
    }]
    client.download_file.return_value = b"Integer literals and their tokens."
    return client


class TestAStruckNameAtTheSurfaces:
    def test_the_cli_prints_it_with_its_extension(self, capsys):
        from worsaga.cli import main

        client = _client_offering("lexer_token=int.txt")
        with patch("worsaga.cli._client", return_value=client):
            main(["--json", "extract", "42", "--week", "1"])
        captured = capsys.readouterr()
        assert "Extracting lexer_token=***.txt..." in captured.err
        assert json.loads(captured.out)["filename"] == "lexer_token=***.txt"

    def test_the_mcp_result_carries_it_with_its_extension(self, monkeypatch):
        pytest.importorskip("mcp")
        from worsaga import mcp_server

        client = _client_offering("lexer_token=int.txt")
        monkeypatch.setattr(mcp_server, "_get_client", lambda: client)
        result = mcp_server.extract_material(42, "1", index=0)
        assert result["filename"] == "lexer_token=***.txt"
