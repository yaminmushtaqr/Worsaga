"""The control-sequence stripper as a module of its own, and its helpers."""

import ast
import html
import time
from pathlib import Path

import pytest

import worsaga.controls as controls
from worsaga.controls import (
    MAX_STRING_PAYLOAD,
    cut_text,
    encodable_text,
    split_unfinished,
    strip_control_sequences,
)

ESC = "\x1b"
BEL = "\x07"
SCOTLAND = "\U0001F3F4\U000E0067\U000E0062\U000E0073\U000E0063\U000E0074\U000E007F"


def _tagged(text):
    return "".join(chr(0xE0000 + ord(ch)) for ch in text)


def _obeyed(text):
    """True if *text* holds anything the stripper exists to remove."""
    text = text.replace(SCOTLAND, "")
    return any(
        (ord(ch) < 0x20 and ch not in "\t\n")
        or 0x7F <= ord(ch) <= 0x9F
        or 0x202A <= ord(ch) <= 0x202E
        or 0x2066 <= ord(ch) <= 0x206F
        or 0xE0000 <= ord(ch) <= 0xE007F
        for ch in text
    )


class TestHome:
    def test_it_imports_nothing_else_from_worsaga(self):
        # The redaction module and the stores need it, and neither may
        # come to depend on the extractor to get it.
        tree = ast.parse(Path(controls.__file__).read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name.partition(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").partition(".")[0])
        assert imported == {"__future__", "html", "re"}

    @pytest.mark.parametrize("text", [
        "Q&amp;A", "&#65;", "&#0000065;", "&#x41;", "&#9999999;", "&#99999999999;",
        "&#0;", "&#000", "&#1114111;", "&#1114112;", "&#128;", "&lt;b&gt;", "& b",
        "&#;", "&#a", "&#650000000000", "AT&T", "&notit;", "a &#8211; b",
    ])
    def test_a_character_is_what_it_stands_for(self, text):
        assert controls.unescape(text) == html.unescape(text)

    @pytest.mark.parametrize(("text", "said"), [
        ("&#" + "9" * 5_000 + ";", "\ufffd"), ("&#" + "0" * 5_000 + "65;", "A"),
        ("&#" + "0" * 5_000 + ";", "\ufffd"),
    ], ids=["nines", "zeros in front", "zeros"])
    def test_a_number_of_any_length_is_read(self, text, said):
        """Python refuses to read one of more than 4,300 digits."""
        from worsaga.extraction import strip_html
        from worsaga.models import clean_text

        assert controls.unescape(text) == strip_html(text) == said
        assert clean_text(f"a{text}b") == f"a{said}b"

    def test_the_old_import_path_still_works(self):
        from worsaga.extraction import strip_control_sequences as from_extraction

        assert from_extraction is strip_control_sequences


class TestStringSequences:
    def test_an_unterminated_c1_introducer_loses_only_itself(self):
        # It used to take everything up to the next terminator on the
        # line, which belonged to a different sequence.
        text = "\x9d0;unterminated keep this \x9d0;title\x07end"
        assert strip_control_sequences(text) == "0;unterminated keep this end"
        seven_bit = f"{ESC}]0;unterminated keep this {ESC}]0;title{BEL}end"
        assert strip_control_sequences(seven_bit) == "0;unterminated keep this end"

    @pytest.mark.parametrize("introducer", ["\x90", "\x98", "\x9d", "\x9e", "\x9f"])
    def test_a_payload_stops_at_the_next_introducer(self, introducer):
        text = f"\x9dfirst {introducer}second\x9c after"
        assert strip_control_sequences(text) == "first  after"

    @pytest.mark.parametrize(
        ("opener", "closer"),
        [(ESC + "]", BEL), (ESC + "]", ESC + "\\"), ("\x9d", "\x9c"), ("\x90", BEL)],
    )
    def test_a_sequence_at_the_bound_goes_whole(self, opener, closer):
        text = f"a{opener}{'x' * MAX_STRING_PAYLOAD}{closer}b"
        assert strip_control_sequences(text) == "ab"

    @pytest.mark.parametrize(
        ("opener", "closer"),
        [(ESC + "]", BEL), (ESC + "]", ESC + "\\"), ("\x9d", "\x9c"), ("\x90", BEL)],
    )
    def test_a_longer_one_keeps_its_payload_as_plain_text(self, opener, closer):
        # Decided, not overlooked: past the bound a sequence is treated as
        # unterminated, so a stray introducer costs itself and no more.
        payload = "52;c;" + "A" * MAX_STRING_PAYLOAD
        cleaned = strip_control_sequences(f"a{opener}{payload}{closer}b")
        assert cleaned == f"a{payload}b"
        assert not _obeyed(cleaned)

    def test_a_sequence_does_not_reach_across_a_line(self):
        assert strip_control_sequences(f"{ESC}]0;one\ntwo{BEL}three") == (
            "0;one\ntwothree"
        )

    def test_a_payload_stops_at_an_eight_bit_csi(self):
        # A CSI starts a sequence of its own, in either spelling; the
        # eight-bit one let the string run on and took "keep" and "red".
        assert strip_control_sequences("\x9dkeep\x9b31mred\x07end") == "keepredend"
        assert strip_control_sequences(f"{ESC}]keep{ESC}[31mred{BEL}end") == (
            "keepredend"
        )

    @pytest.mark.parametrize(
        "separator", ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x1f", "\x85",
                      "\u2028", "\u2029"],
    )
    @pytest.mark.parametrize("opener", [ESC + "]", "\x9d", "\x90"])
    def test_a_sequence_does_not_reach_across_any_line_break(self, opener, separator):
        # Every character that becomes a line break here ends a payload,
        # as a newline does, so text on the next line is not taken.
        cleaned = strip_control_sequences(f"{opener}0;one{separator}kept text{BEL}end")
        assert cleaned.endswith("\nkept textend"), repr(cleaned)
        assert not _obeyed(cleaned)

    @pytest.mark.parametrize("separator", ["\u2028", "\x85", "\x9b"])
    def test_an_unfinished_sequence_ends_where_a_finished_one_would(self, separator):
        # What is held back for the next write is never more than a
        # finished sequence could have covered.
        text = f"a{ESC}]0;one{separator}two"
        complete, held = split_unfinished(text)
        assert held == ""
        assert complete == text


class TestCarriageReturns:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("a\r\nb", "a\nb"),
            ("a\rb", "a\nb"),
            ("a\r\r\nb", "a\n\nb"),
            ("a\n\rb", "a\n\nb"),
            ("\r", "\n"),
            ("a\r\n", "a\n"),
        ],
    )
    def test_every_carriage_return_becomes_a_newline(self, text, expected):
        assert strip_control_sequences(text) == expected

    def test_a_document_with_windows_line_endings_is_cheap(self):
        text = ("word " * 20 + "\r\n") * 6_000
        started = time.perf_counter()
        cleaned = strip_control_sequences(text)
        assert time.perf_counter() - started < 0.5
        assert "\r" not in cleaned and cleaned.count("\n") == 6_000


class TestCutText:
    def test_short_text_is_returned_as_it_is(self):
        text = "short"
        assert cut_text(text, 10) is text
        assert cut_text(text, 5) is text

    def test_an_ordinary_cut_is_a_slice(self):
        assert cut_text("abcdefgh", 3) == "abc"
        assert cut_text("abcdefgh", 0) == ""
        assert cut_text("abcdefgh", -4) == ""

    def test_a_cut_inside_a_flag_leaves_a_plain_black_flag(self):
        text = f"ab{SCOTLAND}cd"
        for limit in range(3, 9):
            assert cut_text(text, limit) == "ab\U0001F3F4", limit
        assert cut_text(text, 9) == f"ab{SCOTLAND}"
        assert cut_text(text, 10) == f"ab{SCOTLAND}c"

    def test_whatever_is_cut_stays_stripped(self):
        text = strip_control_sequences(f"x{SCOTLAND}" * 40)
        for limit in range(len(text)):
            assert not _obeyed(cut_text(text, limit)), limit


class TestEncodableText:
    def test_ordinary_text_is_returned_as_it_is(self):
        text = "caf\u00e9 \U0001F3F4 \u05e9\u05dc\u05d5\u05dd"
        assert encodable_text(text) is text

    def test_a_lone_surrogate_is_escaped_not_dropped(self):
        cleaned = encodable_text("bad\ud800.txt")
        assert cleaned == "bad\\ud800.txt"
        cleaned.encode("utf-8")


class _Stripper:
    """The smallest caller of split_unfinished: strip a stream of pieces."""

    def __init__(self):
        self._held = ""

    def feed(self, text):
        complete, self._held = split_unfinished(self._held + text)
        return strip_control_sequences(complete)

    def drain(self):
        held, self._held = self._held, ""
        return strip_control_sequences(held)


class TestSplitUnfinished:
    @staticmethod
    def _through(pieces):
        stripper = _Stripper()
        return "".join(stripper.feed(piece) for piece in pieces) + stripper.drain()

    @pytest.mark.parametrize(
        "text", ["", "plain", "line\n", f"done {ESC}[0m", f"closed {ESC}]0;t{BEL}"],
    )
    def test_finished_text_is_all_complete(self, text):
        assert split_unfinished(text) == (text, "")

    @pytest.mark.parametrize(
        ("text", "front"),
        [
            (f"a{ESC}", ESC), (f"a{ESC}[3", f"{ESC}[3"), ("a\x9b3;", "\x9b3;"),
            (f"a{ESC}]0;ti", f"{ESC}]0;ti"), (f"a{ESC}]0;t{ESC}", f"{ESC}]0;t{ESC}"),
            ("a\x9d0;ti", "\x9d0;ti"), ("a\r", "\r"),
            ("a\U0001F3F4\U000E0067", "\U0001F3F4\U000E0067"),
        ],
    )
    def test_the_front_of_a_sequence_is_split_off(self, text, front):
        assert split_unfinished(text) == ("a", front)

    @pytest.mark.parametrize(
        "text",
        [
            f"red {ESC}[31mtext{ESC}[0m done\n",
            f"title {ESC}]0;owned{BEL} done\n",
            f"link {ESC}]8;;https://attacker.invalid{ESC}\\shown{ESC}]8;;{ESC}\\ end\n",
            "c1 \x9b31mtext \x9d0;owned\x9c done\n",
            f"flag {SCOTLAND} and hidden {_tagged('ignore')} end\n",
            "windows\r\nline\r\nendings\r\n",
            f"{ESC}{ESC}[31m[31m{ESC}]{ESC}[0m0;t{BEL}{ESC}\\{ESC}",
        ],
    )
    def test_a_sequence_split_anywhere_comes_out_as_if_it_were_whole(self, text):
        whole = strip_control_sequences(text)
        for cut in range(len(text) + 1):
            assert self._through([text[:cut], text[cut:]]) == whole, cut
        assert self._through(list(text)) == whole

    def test_nothing_obeyed_gets_through_however_it_is_split(self):
        text = (
            f"a{ESC}[2J{ESC}]0;t{BEL}b\x9b1mc\x9d52;c;xyz\x9cd\u202ee\rf"
            f"{_tagged('hidden')}{ESC}"
        )
        for size in (1, 2, 3, 5, 7):
            pieces = [text[i:i + size] for i in range(0, len(text), size)]
            assert not _obeyed(self._through(pieces)), size

    def test_what_is_held_back_is_bounded(self):
        stripper = _Stripper()
        emitted = stripper.feed(ESC + "]" + "a" * 50_000)
        # Past the bound the sequence is unterminated: it is not kept
        # waiting for a terminator that may never come.
        assert emitted == "a" * 50_000
        assert stripper.drain() == ""

    def test_an_unfinished_sequence_waits_for_the_rest(self):
        stripper = _Stripper()
        assert stripper.feed(f"shown{ESC}[3") == "shown"
        assert stripper.feed("1mred") == "red"
        assert stripper.feed(f"{ESC}]0;ti") == ""
        assert stripper.feed(f"tle{BEL}after") == "after"
        assert stripper.drain() == ""

    def test_drain_gives_up_what_never_finished(self):
        stripper = _Stripper()
        assert stripper.feed(f"shown{ESC}]0;never closed") == "shown"
        assert stripper.drain() == "0;never closed"
        assert stripper.drain() == ""

    def test_ordinary_writes_pass_straight_through(self):
        stripper = _Stripper()
        assert stripper.feed("plain text\n") == "plain text\n"
        assert stripper.feed("no newline") == "no newline"
        assert stripper.drain() == ""
