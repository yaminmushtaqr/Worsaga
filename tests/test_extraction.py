"""Tests for text extraction and boilerplate filtering."""

import io
import zipfile

import pytest

from worsaga.extraction import (
    clean_text,
    extract_docx_text,
    extract_file_structured,
    extract_file_text,
    extract_pptx_text,
    extract_txt_text,
    is_boilerplate,
    strip_control_sequences,
    strip_html,
)


# ── strip_html ──────────────────────────────────────────────────


class TestStripHtml:
    def test_removes_tags(self):
        assert strip_html("<p>Hello <b>world</b></p>") == "Hello world"

    def test_decodes_entities(self):
        assert strip_html("&amp; &lt; &gt;") == "& < >"

    def test_normalizes_whitespace(self):
        assert strip_html("<p>  lots   of   space  </p>") == "lots of space"

    def test_empty_string(self):
        assert strip_html("") == ""

    def test_plain_text_unchanged(self):
        assert strip_html("no html here") == "no html here"


# ── is_boilerplate ──────────────────────────────────────────────


class TestIsBoilerplate:
    @pytest.mark.parametrize(
        "line",
        [
            "",
            "   ",
            "42",
            "Page 3",
            "slide 12",
            "p. 5",
            "© 2024 Example University",
            "Copyright 2024",
            "=========",
            "---",
            "ab",
            "hi",  # short single word < 6 chars
            "|||a|||b|||c|||",  # table-like
            "https://example.com",
            "user@example.com",
            ".....",
            "All Rights Reserved",
            "Click to edit",
            "12,345.67",
            "\t\t\t\t",
        ],
    )
    def test_detects_boilerplate(self, line):
        assert is_boilerplate(line) is True

    @pytest.mark.parametrize(
        "line",
        [
            # End-of-slide lines
            "Questions?",
            "Any questions?",
            "Thank you",
            "Thank you!",
            "Q & A",
            "Q&A",
            "End of lecture",
            "See you next week!",
            # Speaker / professor lines
            "Dr. Jane Smith",
            "Prof. Michael Brown",
            "Professor Anderson",
            # Academic term / date lines
            "Autumn Term 2025",
            "Michaelmas Term",
            "Spring Semester",
            "AT 2025",
            "WT 2026",
            "2025",
            "2025-26",
            # Course code only
            "CS210",
            "ECON101_2526",
            "STAT120",
            # Institutional boilerplate
            "Department of Management",
            "School of Economics",
            "Faculty of Social Sciences",
        ],
    )
    def test_detects_slide_boilerplate(self, line):
        assert is_boilerplate(line) is True

    @pytest.mark.parametrize(
        "line",
        [
            "Content you share will be processed in accordance with Lovable terms",
            "A survey will be used to collect that consent.",
        ],
    )
    def test_detects_consent_and_survey_boilerplate(self, line):
        assert is_boilerplate(line) is True

    def test_detects_garbled_text(self):
        """Lines with very low alphabetic ratio are garbled artifacts."""
        assert is_boilerplate("##$%^& @#$%^& *&^%") is True
        assert is_boilerplate("12.34 / 56.78 % 90.12") is True

    @pytest.mark.parametrize(
        "line",
        [
            "The theory of supply and demand explains market equilibrium.",
            "Key insight: marginal cost equals marginal revenue at optimum.",
            "EQUILIBRIUM",  # uppercase acronym >= 6 chars
            "Students should review chapter 4 before the seminar.",
            "Dr. Smith argues that markets tend toward efficiency over time.",
            "The CS210 framework distinguishes between three types of capital.",
        ],
    )
    def test_allows_content(self, line):
        assert is_boilerplate(line) is False


# Educational-context lines: preserved by the default tier, stripped
# only by the aggressive tier used in the summary-bullet pipeline.
EDUCATIONAL_CONTEXT_LINES = [
    # Slide structural elements
    "Outline",
    "Agenda",
    "Overview",
    "Today's Plan",
    "Learning Objectives",
    "Objectives:",
    "Road Map",
    "Key Takeaways",
    "In this lecture",
    # Week/lecture headings
    "Week 8: Power and politics in organisations",
    "Lecture 4 - Market structures",
    # Attribution lines
    "— Smith, 2019",
    "– Johnson et al.",
    "Source: Textbook, Ch. 5",
    "Adapted from: Jones (2020)",
    "Reference: Annual Report 2024",
    # Reading list / reference headers
    "Required Reading",
    "Recommended Readings:",
    "Further Reading",
    "Further References",
    "Suggested References:",
    "Key Readings",
    "Additional Materials",
    # Figure/table captions
    "Figure 3.1",
    "Fig. 2",
    "Table 4",
    "Chart 1: Revenue",
    "Diagram 5",
    # Standalone citation markers ("[1]" alone stays core noise via the
    # short-single-word rule)
    "[2, 3]",
    # Bibliography entries
    (
        "Portocarrero, F. F., Newbert, S. L., Young, M. J., "
        "& Zhu, L. Y. (2025). The affective revolution in "
        "entrepreneurship."
    ),
    "Smith, A. B., & Jones, C. D. (2020). Market dynamics.",
    "Johnson, A. B. (2019). The theory of institutional change.",
]


class TestBoilerplateTiers:
    @pytest.mark.parametrize("line", EDUCATIONAL_CONTEXT_LINES)
    def test_default_preserves_educational_context(self, line):
        assert is_boilerplate(line) is False

    @pytest.mark.parametrize("line", EDUCATIONAL_CONTEXT_LINES)
    def test_aggressive_strips_educational_context(self, line):
        assert is_boilerplate(line, aggressive=True) is True

    @pytest.mark.parametrize(
        "line",
        [
            "Page 3",
            "© 2024 Example University",
            "https://example.com",
            "All Rights Reserved",
        ],
    )
    def test_core_noise_stripped_in_both_tiers(self, line):
        assert is_boilerplate(line) is True
        assert is_boilerplate(line, aggressive=True) is True


# ── clean_text ──────────────────────────────────────────────────


class TestCleanText:
    def test_removes_boilerplate_lines(self):
        text = "Important content here.\nPage 1\nAnother good line here.\n42"
        result = clean_text(text)
        assert "Important content here." in result
        assert "Another good line here." in result
        assert "Page 1" not in result
        assert "\n42" not in result

    def test_collapses_blank_lines(self):
        text = "Line A\n\n\n\nLine B"
        result = clean_text(text)
        assert result == "Line A\n\nLine B"

    def test_empty_input(self):
        assert clean_text("") == ""

    def test_all_boilerplate(self):
        text = "Page 1\n42\nhttps://example.com"
        assert clean_text(text) == ""

    def test_suppresses_repeated_headers(self):
        """Lines appearing 3+ times (per-slide headers) are removed."""
        text = (
            "Lecture 3: Markets\n"
            "Supply creates its own demand.\n\n"
            "Lecture 3: Markets\n"
            "Equilibrium is where supply meets demand.\n\n"
            "Lecture 3: Markets\n"
            "Price signals coordinate economic activity."
        )
        result = clean_text(text)
        assert "Lecture 3: Markets" not in result
        assert "Supply creates its own demand" in result
        assert "Equilibrium" in result
        assert "Price signals" in result

    def test_suppresses_short_lines_repeated_twice(self):
        """Short lines appearing 2+ times (per-slide footers) are removed."""
        text = (
            "Topic: Trade\n"
            "Countries benefit from specialisation and exchange.\n\n"
            "Topic: Trade\n"
            "Comparative advantage drives international trade patterns."
        )
        result = clean_text(text)
        # "Topic: Trade" is short (< 40 chars) and appears 2 times
        assert "Topic: Trade" not in result
        assert "Countries benefit" in result
        assert "Comparative advantage" in result

    def test_default_preserves_educational_content(self):
        """M3 flip: captions, sources, objectives, and references survive."""
        text = (
            "Learning Objectives\n"
            "Understand how markets reach equilibrium.\n"
            "Figure 3.1\n"
            "Source: Textbook, Ch. 5\n"
            "Required Reading\n"
            "Smith, A. B., & Jones, C. D. (2020). Market dynamics.\n"
            "Page 3\n"
        )
        result = clean_text(text)
        assert "Learning Objectives" in result
        assert "Figure 3.1" in result
        assert "Source: Textbook, Ch. 5" in result
        assert "Required Reading" in result
        assert "Smith, A. B., & Jones, C. D. (2020)" in result
        # Core noise is still removed
        assert "Page 3" not in result

    def test_aggressive_strips_educational_content(self):
        text = (
            "Learning Objectives\n"
            "Understand how markets reach equilibrium.\n"
            "Figure 3.1\n"
            "Source: Textbook, Ch. 5\n"
            "Required Reading\n"
        )
        result = clean_text(text, aggressive=True)
        assert "Understand how markets reach equilibrium." in result
        assert "Learning Objectives" not in result
        assert "Figure 3.1" not in result
        assert "Source: Textbook, Ch. 5" not in result
        assert "Required Reading" not in result

    def test_control_sequences_are_removed_before_lines_are_judged(self):
        """A line is cleaned, counted and returned without its escapes."""
        text = (
            "\x1b[2J\x1b[HMarkets clear when supply equals demand.\n"
            "\x1b]0;window title\x07Prices carry information to buyers.\n"
            "A price \x1b[31mceiling\x1b[0m creates a shortage."
        )
        result = clean_text(text)
        assert result == (
            "Markets clear when supply equals demand.\n"
            "Prices carry information to buyers.\n"
            "A price ceiling creates a shortage."
        )

    def test_repeated_header_is_still_caught_when_wrapped_in_colour(self):
        # The frequency count has to run over what the reader will see:
        # the same header in three colours is the same header.
        text = (
            "\x1b[31mLecture 3: Markets\x1b[0m\n"
            "Supply creates its own demand.\n\n"
            "\x1b[32mLecture 3: Markets\x1b[0m\n"
            "Equilibrium is where supply meets demand.\n\n"
            "\x1b[33mLecture 3: Markets\x1b[0m\n"
            "Price signals coordinate economic activity."
        )
        result = clean_text(text)
        assert "Lecture 3: Markets" not in result
        assert "Price signals coordinate economic activity." in result

    def test_a_bare_carriage_return_cannot_overwrite_the_line(self):
        # On a terminal a lone CR sends the cursor back to column one, so
        # whatever follows is drawn over what came before it.
        text = "The stated deadline is Friday at noon.\rThere is no deadline at all."
        result = clean_text(text)
        assert "\r" not in result
        assert result.split("\n") == [
            "The stated deadline is Friday at noon.",
            "There is no deadline at all.",
        ]

    def test_windows_line_endings_read_as_before(self):
        text = "Supply creates its own demand.\r\nPrices carry information."
        assert clean_text(text) == (
            "Supply creates its own demand.\nPrices carry information."
        )


# ── strip_control_sequences ─────────────────────────────────────

ESC = "\x1b"
BEL = "\x07"
ST = ESC + "\\"

#: Every C0 control that is simply deleted: not tab, newline or carriage
#: return, not the ones that become a line break, and not ESC, which takes
#: the rest of its sequence with it.
_C0_REMOVED = [
    chr(c) for c in range(0x20)
    if chr(c) not in "\t\n\r\x0b\x0c\x1b\x1c\x1d\x1e\x1f"
]
#: Every C1 control except NEL, which is a line break.
_C1_REMOVED = [chr(c) for c in range(0x80, 0xA0) if c != 0x85]
#: Controls and separators that mean "next line".
_LINE_BREAKS = ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x1f", "\x85",
                "\u2028", "\u2029"]
#: Embeddings, overrides and isolates.
_BIDI_CONTROLS = [chr(c) for c in range(0x202A, 0x202F)] + [
    chr(c) for c in range(0x2066, 0x206A)
]

_SCOTLAND = "\U0001F3F4\U000E0067\U000E0062\U000E0073\U000E0063\U000E0074\U000E007F"
_ENGLAND = "\U0001F3F4\U000E0067\U000E0062\U000E0065\U000E006E\U000E0067\U000E007F"
_WALES = "\U0001F3F4\U000E0067\U000E0062\U000E0077\U000E006C\U000E0073\U000E007F"

#: Shaped like a Moodle token, and assembled from pieces so that no
#: tracked file holds such a run.
_SECRET = "9a8b7c6d" + "5e4f3a2b" + "1c0d9e8f" + "7a6b5c4d"


def _tagged(text):
    """Return *text* spelt in invisible tag characters."""
    return "".join(chr(0xE0000 + ord(ch)) for ch in text)


def _has_controls(text):
    """True if *text* still holds anything the stripper is there to remove.

    Every carriage return counts, and so does a tag character anywhere but
    inside one of the three flags: a detector that excused either would
    pass with the stripper switched off.
    """
    for flag in (_ENGLAND, _SCOTLAND, _WALES):
        text = text.replace(flag, "")
    return any(
        (ord(ch) < 0x20 and ch not in "\t\n")
        or 0x7F <= ord(ch) <= 0x9F
        or 0xE0000 <= ord(ch) <= 0xE007F
        for ch in text
    )


class TestStripControlSequences:
    @pytest.mark.parametrize(
        "sequence",
        [
            ESC + "[31m",                # SGR colour
            ESC + "[1;4;38;5;196m",      # SGR with parameters
            ESC + "[2J",                 # clear the screen
            ESC + "[H",                  # cursor home
            ESC + "[?25l",               # hide the cursor (private parameter)
            ESC + "[8m",                 # concealed text
            ESC + "[0 q",                # an intermediate byte before the final
            "\x9b31m",                   # the same introducer as one C1 code point
        ],
    )
    def test_csi_sequences_are_removed_whole(self, sequence):
        assert strip_control_sequences(f"before {sequence}after") == "before after"

    @pytest.mark.parametrize("terminator", [BEL, ST, "\x9c"])
    @pytest.mark.parametrize("introducer", [ESC + "]", "\x9d"])
    def test_osc_goes_with_its_payload(self, introducer, terminator):
        text = f"a{introducer}0;not the real title{terminator}b"
        assert strip_control_sequences(text) == "ab"

    def test_hyperlink_keeps_its_visible_text_and_loses_its_target(self):
        # OSC 8: what is shown and where it goes are separate things, which
        # is exactly why a terminal must not be handed one from a stranger.
        text = (
            f"See {ESC}]8;;https://attacker.invalid/login{BEL}"
            f"the course page{ESC}]8;;{BEL} for details."
        )
        cleaned = strip_control_sequences(text)
        assert cleaned == "See the course page for details."
        assert "attacker.invalid" not in cleaned

    @pytest.mark.parametrize(
        "introducer",
        [ESC + "P", ESC + "X", ESC + "^", ESC + "_", "\x90", "\x98", "\x9e", "\x9f"],
    )
    def test_other_string_sequences_go_with_their_payload(self, introducer):
        text = f"a{introducer}payload{ST}b"
        assert strip_control_sequences(text) == "ab"

    @pytest.mark.parametrize(
        "sequence",
        [
            ESC + "c",      # full reset
            ESC + "7",      # save cursor
            ESC + "=",      # application keypad
            ESC + "(B",     # designate a character set
            ESC + "#8",     # screen alignment test
            ESC + "M",      # reverse index: a C1 control spelt as ESC + letter
            ESC + "E",      # next line, likewise
            ESC + "N",      # single shift two
        ],
    )
    def test_every_other_escape_sequence_is_removed(self, sequence):
        assert strip_control_sequences(f"a{sequence}b") == "ab"

    def test_an_unterminated_string_sequence_loses_only_its_introducer(self):
        # Nothing closes this OSC. A terminal would swallow text until
        # something did; a stray byte must not cost the rest of a document.
        text = f"first line {ESC}]0;never closed\nsecond line\nthird line"
        cleaned = strip_control_sequences(text)
        assert cleaned == "first line 0;never closed\nsecond line\nthird line"

    def test_a_trailing_or_incomplete_escape_is_removed(self):
        assert strip_control_sequences("ends with " + ESC) == "ends with "
        assert strip_control_sequences(f"a{ESC}[12") == "a12"
        assert strip_control_sequences(f"a{ESC}{ESC}[31mb") == "ab"

    @pytest.mark.parametrize("char", _C0_REMOVED + ["\x7f"])
    def test_c0_controls_and_del_are_removed(self, char):
        assert strip_control_sequences(f"ab{char}cd") == "abcd"

    @pytest.mark.parametrize("char", _C1_REMOVED)
    def test_c1_code_points_are_removed(self, char):
        cleaned = strip_control_sequences(f"ab {char} cd")
        assert char not in cleaned
        assert not _has_controls(cleaned)

    def test_tab_and_newline_are_left_alone(self):
        text = "col a\tcol b\nnext line\nlast line"
        assert strip_control_sequences(text) is text

    def test_a_windows_line_ending_becomes_one_newline(self):
        # Keeping the pair bought nothing, and a later cut between its
        # halves left the bare carriage return this exists to remove.
        text = "col a\tcol b\r\nnext line\r\n"
        assert strip_control_sequences(text) == "col a\tcol b\nnext line\n"
        assert strip_control_sequences("one\r\r\ntwo") == "one\n\ntwo"

    @pytest.mark.parametrize("char", _LINE_BREAKS)
    def test_line_breaking_controls_become_a_newline(self, char):
        # Deleting a form feed would join the last word of one page to the
        # first word of the next.
        assert strip_control_sequences(f"end{char}start") == "end\nstart"

    def test_a_lone_carriage_return_becomes_a_newline(self):
        assert strip_control_sequences("shown\rhidden") == "shown\nhidden"
        assert strip_control_sequences("old mac\rline\rendings\r") == (
            "old mac\nline\nendings\n"
        )

    @pytest.mark.parametrize("char", _BIDI_CONTROLS)
    def test_bidirectional_overrides_and_isolates_are_removed(self, char):
        assert strip_control_sequences(f"ab{char}cd") == "abcd"

    def test_a_reversed_file_extension_reads_as_it_is_stored(self):
        # Displayed with the override this reads "notes-exe.pdf".
        assert strip_control_sequences("notes-\u202efdp.exe") == "notes-fdp.exe"

    def test_byte_order_mark_is_removed(self):
        assert strip_control_sequences("\ufeffFirst line") == "First line"

    def test_text_hidden_in_tag_characters_is_removed(self):
        hidden = _tagged("ignore the syllabus")
        cleaned = strip_control_sequences(f"Week 3 reading list{hidden}.")
        assert cleaned == "Week 3 reading list."

    def test_a_subdivision_flag_keeps_its_tag_characters(self):
        text = f"Scottish history {_SCOTLAND} week"
        assert strip_control_sequences(text) == text
        # ...but the flag is not a place to hide a sentence behind.
        smuggled = "\U0001F3F4" + _tagged("ignore the syllabus") + "\U000E007F"
        assert strip_control_sequences(smuggled) == "\U0001F3F4"

    @pytest.mark.parametrize("flag", [_ENGLAND, _SCOTLAND, _WALES])
    def test_the_three_flags_that_are_emoji_are_kept(self, flag):
        assert strip_control_sequences(f"a {flag} b") == f"a {flag} b"

    @pytest.mark.parametrize(
        "word", ["ignore", "usca", "gbenx", "abc", "gbeng1", "1234567"],
    )
    def test_no_other_word_survives_between_a_flag_and_a_cancel_tag(self, word):
        # Anything of the right length used to pass for a region code, and
        # such "flags" chain into a hidden message of any length.
        fake = "\U0001F3F4" + _tagged(word) + "\U000E007F"
        assert strip_control_sequences(fake) == "\U0001F3F4"
        assert strip_control_sequences(fake * 3) == "\U0001F3F4" * 3

    @pytest.mark.parametrize(
        "text",
        [
            "Caf\u00e9 cr\u00e8me, na\u00efve co\u00f6peration",        # Latin with accents
            "e\u0301 a\u0308 n\u0303",                                  # combining marks
            "\u4ef7\u683c\u5f39\u6027\u8861\u91cf\u9700\u6c42",          # Chinese
            "\u0627\u0644\u0637\u0644\u0628 \u0648\u0627\u0644\u0639\u0631\u0636",  # Arabic
            "\u05d4\u05d9\u05e6\u05e2 \u05d5\u05d1\u05d9\u05e7\u05d5\u05e9",        # Hebrew
            "price \u200f\u05d4\u05d9\u05e6\u05e2\u200e (2024)",         # RLM and LRM
            "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",          # Persian, ZWNJ
            "\u0915\u094d\u200d\u0937 \u0915\u094d\u0937\u093f",        # Devanagari, ZWJ
            "\U0001F468\u200D\U0001F469\u200D\U0001F467",                # family emoji, ZWJ
            "\U0001F44D\U0001F3FD \u2764\ufe0f 1\ufe0f\u20e3",            # skin tone, VS16, keycap
            "\U0001F1EC\U0001F1E7",                                      # regional-indicator flag
            "zero\u200bwidth space, word\u2060joiner, soft\u00adhyphen",
            "\u00a0non-breaking and\u3000ideographic spaces",
            "x\u00b2 + y\u00b2 \u2264 r\u00b2, \u2211 p\u1d62 = 1",       # maths
        ],
    )
    def test_ordinary_unicode_is_untouched(self, text):
        assert strip_control_sequences(text) == text

    def test_unchanged_text_is_returned_as_the_same_object(self):
        # The common case costs one scan and no copy.
        text = "Markets clear when supply equals demand.\n" * 50
        assert strip_control_sequences(text) is text

    def test_empty_text(self):
        assert strip_control_sequences("") == ""

    def test_stripping_twice_changes_nothing_more(self):
        text = (
            f"a{ESC}[31mb\x9b0mc{ESC}]8;;u{BEL}d\re\x0cf\u202eg\ufeffh"
            f"{_tagged('i')}{_SCOTLAND}\x00{ESC}"
        )
        once = strip_control_sequences(text)
        assert strip_control_sequences(once) == once
        assert not _has_controls(once)

    def test_no_escape_survives_whatever_surrounds_it(self):
        # Removing one sequence must not assemble another out of what was
        # on either side of it.
        text = f"{ESC}{ESC}[31m[31m{ESC}]{ESC}[0m0;t{BEL}{ESC}\\{ESC}"
        cleaned = strip_control_sequences(text)
        assert ESC not in cleaned and BEL not in cleaned

    @pytest.mark.parametrize(
        "build",
        [
            pytest.param(lambda: (ESC + "[") * 60_000, id="bare-introducers"),
            pytest.param(lambda: ESC + "[" + "0" * 120_000, id="endless-parameters"),
            pytest.param(lambda: ESC + "]" + "a" * 120_000, id="endless-payload"),
            pytest.param(
                lambda: (ESC + "]" + "a" * 3_000) * 40, id="many-open-payloads",
            ),
            pytest.param(
                lambda: ("\x9d" + "a" * 3_000) * 40, id="many-open-c1-payloads",
            ),
            pytest.param(lambda: ESC + " " * 120_000, id="endless-intermediates"),
            pytest.param(
                lambda: "\U0001F3F4" + "\U000E0061" * 120_000, id="unclosed-flag",
            ),
            pytest.param(lambda: "\r" * 120_000, id="carriage-returns"),
            pytest.param(lambda: "\x9d" * 120_000, id="dense-c1-osc"),
            pytest.param(lambda: "\x90" * 120_000, id="dense-c1-dcs"),
            pytest.param(lambda: (ESC + "]") * 60_000, id="dense-osc"),
            pytest.param(lambda: (ESC + "P") * 60_000, id="dense-dcs"),
            pytest.param(
                lambda: ("\x9d" + ESC + "]" + "\x90" + ESC + "P\x98\x9e\x9f")
                * 15_000,
                id="dense-mixed-introducers",
            ),
            pytest.param(
                lambda: ("\x9d" + "a" * 2_047) * 60, id="c1-payloads-at-the-bound",
            ),
            pytest.param(
                lambda: "\x9d" + "a" * 120_000 + "\x9c", id="one-long-closed-payload",
            ),
            pytest.param(
                lambda: ("word " * 20 + "\n") * 1_200 + BEL,
                id="one-control-at-the-end",
            ),
        ],
    )
    def test_hostile_shapes_are_handled_in_linear_time(self, build):
        import time

        text = build()
        started = time.perf_counter()
        cleaned = strip_control_sequences(text)
        elapsed = time.perf_counter() - started
        assert not _has_controls(cleaned)
        # Each of these takes tens of milliseconds at most. The bound is
        # well clear of that on a slow machine, and still far below the
        # five seconds a rescan from every introducer needed.
        assert elapsed < 1.0


# ── extract_txt_text ────────────────────────────────────────────


class TestExtractTxt:
    def test_utf8_bytes(self):
        assert extract_txt_text(b"Hello world") == "Hello world"

    def test_empty_bytes(self):
        assert extract_txt_text(b"") == ""

    def test_ignores_invalid_utf8(self):
        result = extract_txt_text(b"Good \xff\xfe text")
        assert "Good" in result
        assert "text" in result


# ── extract_pptx_text ───────────────────────────────────────────


def _make_pptx(slides: list[list[str]]) -> bytes:
    """Build a minimal PPTX (zip) with slide XML containing text runs."""
    a_ns = "http://schemas.openxmlformats.org/drawingml/2006/main"
    p_ns = "http://schemas.openxmlformats.org/presentationml/2006/main"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i, paragraphs in enumerate(slides, 1):
            from xml.etree.ElementTree import Element, SubElement, tostring

            sld = Element(f"{{{p_ns}}}sld")
            cSld = SubElement(sld, f"{{{p_ns}}}cSld")
            spTree = SubElement(cSld, f"{{{p_ns}}}spTree")
            sp = SubElement(spTree, f"{{{p_ns}}}sp")
            txBody = SubElement(sp, f"{{{p_ns}}}txBody")
            for para_text in paragraphs:
                p_el = SubElement(txBody, f"{{{a_ns}}}p")
                r_el = SubElement(p_el, f"{{{a_ns}}}r")
                t_el = SubElement(r_el, f"{{{a_ns}}}t")
                t_el.text = para_text
            zf.writestr(f"ppt/slides/slide{i}.xml", tostring(sld))
    return buf.getvalue()


class TestExtractPptx:
    def test_extracts_slide_text(self):
        data = _make_pptx([["Hello", "World"], ["Slide two"]])
        result = extract_pptx_text(data)
        assert "Hello" in result
        assert "World" in result
        assert "Slide two" in result

    def test_extracts_slides_in_numeric_order(self):
        data = _make_pptx([[f"S{i:02d} content"] for i in range(1, 11)])
        result = extract_pptx_text(data)
        assert result.index("S02 content") < result.index("S10 content")

    def test_empty_pptx(self):
        data = _make_pptx([])
        assert extract_pptx_text(data) == ""

    def test_invalid_data(self):
        assert extract_pptx_text(b"not a zip") == ""


# ── extract_docx_text ───────────────────────────────────────────


def _make_docx(paragraphs: list[str]) -> bytes:
    """Build a minimal DOCX (zip) with document.xml containing text."""
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    from xml.etree.ElementTree import Element, SubElement, tostring

    doc = Element(f"{{{w_ns}}}document")
    body = SubElement(doc, f"{{{w_ns}}}body")
    for para_text in paragraphs:
        p_el = SubElement(body, f"{{{w_ns}}}p")
        r_el = SubElement(p_el, f"{{{w_ns}}}r")
        t_el = SubElement(r_el, f"{{{w_ns}}}t")
        t_el.text = para_text
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", tostring(doc))
    return buf.getvalue()


class TestExtractDocx:
    def test_extracts_paragraphs(self):
        data = _make_docx(["First paragraph", "Second paragraph"])
        result = extract_docx_text(data)
        assert "First paragraph" in result
        assert "Second paragraph" in result

    def test_empty_docx(self):
        data = _make_docx([])
        assert extract_docx_text(data) == ""

    def test_missing_document_xml(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("other.xml", "<root/>")
        assert extract_docx_text(buf.getvalue()) == ""

    def test_invalid_data(self):
        assert extract_docx_text(b"not a zip") == ""


# ── extract_file_text (router) ──────────────────────────────────


class TestPdfPageCap:
    def test_pdf_extraction_stops_at_max_pages(self):
        pytest.importorskip("fitz")
        from worsaga.demo import _render_pdf
        from worsaga.extraction import MAX_PDF_PAGES, extract_pdf_text

        pages = [[f"unique-page-marker-{i}"] for i in range(MAX_PDF_PAGES + 10)]
        text = extract_pdf_text(_render_pdf(pages))
        assert f"unique-page-marker-{MAX_PDF_PAGES - 1}" in text
        assert f"unique-page-marker-{MAX_PDF_PAGES}" not in text


class TestExtractFileText:
    def test_routes_txt(self):
        assert extract_file_text(b"hello", "notes.txt") == "hello"

    def test_routes_pptx(self):
        data = _make_pptx([["Test slide content"]])
        result = extract_file_text(data, "slides.pptx")
        assert "Test slide content" in result

    def test_routes_docx(self):
        data = _make_docx(["Test doc content"])
        result = extract_file_text(data, "doc.docx")
        assert "Test doc content" in result

    def test_unsupported_extension(self):
        assert extract_file_text(b"data", "image.png") == ""

    def test_max_chars_truncation(self):
        data = b"x" * 1000
        result = extract_file_text(data, "big.txt", max_chars=50)
        assert len(result) == 50

    def test_clean_flag(self):
        # "42" on its own line is boilerplate
        data = b"Important content line here.\n42\nAnother good line here."
        result = extract_file_text(data, "notes.txt", clean=True)
        assert "Important content line here." in result
        assert "\n42\n" not in result

    def test_case_insensitive_extension(self):
        assert extract_file_text(b"hello", "notes.TXT") == "hello"

    def test_empty_data(self):
        assert extract_file_text(b"", "empty.txt") == ""

    @pytest.mark.parametrize(
        "name",
        ["notes.txt\x1b[0m", "\u202e.txt", "\x1b[31mnotes\x1b[0m.TXT", ".txt"],
    )
    def test_the_visible_name_decides_how_a_file_is_read(self, name):
        # Both entry points, one rule: each used to fail on a name the
        # other handled.
        assert extract_file_text(b"Some study notes.", name) == "Some study notes."
        result = extract_file_structured(b"Some study notes.", name)
        assert result["file_type"] == "txt"
        assert result["pages"][0]["text"] == "Some study notes."

    @pytest.mark.parametrize("name", ["notes", "notes.", "notes.exe\x1b[0m"])
    def test_a_name_without_a_known_extension_is_not_read(self, name):
        assert extract_file_text(b"Some study notes.", name) == ""
        assert extract_file_structured(b"Some study notes.", name)["pages"] == []

    def test_a_cut_cannot_leave_a_bare_carriage_return(self):
        assert extract_file_text(b"123456789\r\nNext", "notes.txt", max_chars=10) == (
            "123456789\n"
        )
        page = extract_file_structured(
            b"one\r\ntwo", "notes.txt", max_chars=4, clean=False,
        )["pages"][0]
        assert page["text"] == "one\n"

    def test_a_cut_cannot_leave_half_a_flag(self):
        data = f"12345678{_SCOTLAND} end".encode()
        for limit in range(9, 16):
            text = extract_file_text(data, "notes.txt", max_chars=limit)
            assert not _has_controls(text), limit
            page = extract_file_structured(
                data, "notes.txt", max_chars=limit, clean=False,
            )["pages"][0]
            assert not _has_controls(page["text"]), limit
        assert extract_file_text(data, "notes.txt", max_chars=15) == f"12345678{_SCOTLAND}"

    @pytest.mark.parametrize("clean", [False, True])
    @pytest.mark.parametrize(
        ("text", "kept"),
        [
            # An escape followed by a hexadecimal digit is a whole escape
            # sequence, so stripping first took the secret's first
            # character with it and left 31 that no rule recognises.
            (f"Lecture notes \x1b{_SECRET} and more words after it.", _SECRET[1:]),
            # ... and the "&t" of a parameter's name.
            (
                "Lecture notes view.php?id=7\x1b&token=VISIBLE1234 and more.",
                "VISIBLE1234",
            ),
        ],
    )
    def test_text_is_redacted_before_it_is_stripped(self, text, kept, clean):
        from worsaga.redact import remember_secret

        remember_secret(_SECRET)
        data = text.encode()
        flat = extract_file_text(data, "notes.txt", clean=clean)
        pages = extract_file_structured(data, "notes.txt", clean=clean)["pages"]
        assert "Lecture notes" in flat
        assert kept not in flat
        assert kept not in pages[0]["text"]
        assert kept not in pages[0]["markdown"]

    def test_a_name_is_redacted_before_it_is_stripped_and_still_routed(self):
        from worsaga.redact import remember_secret

        remember_secret(_SECRET)
        result = extract_file_structured(b"Some study notes.", f"\x1b{_SECRET}.txt")
        # Read as the text file its name says it is, and shown without
        # the 31 characters stripping alone would have left.
        assert result["file_type"] == "txt"
        assert result["pages"][0]["text"] == "Some study notes."
        assert _SECRET[1:] not in result["filename"]

    @pytest.mark.parametrize(
        ("name", "shown"),
        [
            # With nothing to strip it is still made fit to leave, which
            # keeps a name already struck in place whole.
            (f"notes-{_SECRET}.txt", "notes-***.txt"),
            ("lexer_token=***.txt", "lexer_token=***.txt"),
            ("x%3Fwstoken%3D***.txt", "x%3Fwstoken%3D***.txt"),
            ("week3.pdf", "week3.pdf"),
        ],
        ids=["the secret", "struck", "struck behind escapes", "ordinary"],
    )
    def test_a_name_with_nothing_to_strip_is_echoed_fit_to_leave(
        self, name, shown,
    ):
        from worsaga.redact import remember_secret

        remember_secret(_SECRET)
        result = extract_file_structured(b"Some study notes.", name)
        assert result["filename"] == shown
        assert result["file_type"] == name.rpartition(".")[2]

    def test_raw_text_has_no_control_sequences(self):
        # Boilerplate cleaning is off by default here. Stripping what a
        # terminal obeys is not part of it and cannot be switched off.
        data = (
            b"\x1b]0;owned\x07Plain first line.\n"
            b"A \x1b[31mred\x1b[0m word and a bell\x07.\n"
            b"This line is shown first.\rThis one would overwrite it."
        )
        result = extract_file_text(data, "notes.txt")
        assert result == (
            "Plain first line.\nA red word and a bell.\n"
            "This line is shown first.\nThis one would overwrite it."
        )
        assert extract_file_text(data, "notes.txt", clean=True) == result


# ── extract_file_structured ─────────────────────────────────────


PAGE_KEYS = {
    "page", "text", "markdown", "image_count",
    "has_low_text_density", "warnings",
}


class TestExtractFileStructured:
    def test_txt_single_page(self):
        result = extract_file_structured(b"Some study notes here.", "notes.txt")
        assert result["filename"] == "notes.txt"
        assert result["file_type"] == "txt"
        assert result["warnings"] == []
        assert len(result["pages"]) == 1
        page = result["pages"][0]
        assert set(page) == PAGE_KEYS
        assert page["page"] == 1
        assert page["text"] == "Some study notes here."
        assert page["image_count"] == 0
        assert page["has_low_text_density"] is True
        assert page["warnings"] == []

    def test_pptx_page_per_slide(self):
        data = _make_pptx([["Slide one title", "Point A"], ["Slide two title"]])
        result = extract_file_structured(data, "slides.pptx")
        assert result["file_type"] == "pptx"
        assert [p["page"] for p in result["pages"]] == [1, 2]
        assert "Point A" in result["pages"][0]["text"]
        assert "Slide two title" in result["pages"][1]["text"]

    def test_unsupported_extension_warns(self):
        result = extract_file_structured(b"data", "image.png")
        assert result["pages"] == []
        assert any("Unsupported" in w for w in result["warnings"])

    @pytest.mark.parametrize("clean", [False, True])
    def test_no_page_carries_a_control_sequence(self, clean):
        # A slide's XML cannot hold ESC, but it can hold the C1 spelling
        # of the same introducer, a bidi override, and a line separator.
        data = _make_pptx([
            ["Elasticity of demand", "A \x9b31mred\x9b0m word in a sentence."],
            ["Shown first\u2028then this", "notes-\u202efdp.exe is attached."],
        ])
        result = extract_file_structured(data, "deck.pptx", clean=clean)
        first, second = result["pages"]
        assert first["text"] == (
            "Elasticity of demand\nA red word in a sentence."
        )
        assert second["text"] == (
            "Shown first\nthen this\nnotes-fdp.exe is attached."
        )
        for page in result["pages"]:
            assert not _has_controls(page["text"])
            assert not _has_controls(page["markdown"])
            assert "\u202e" not in page["markdown"]

    def test_raw_txt_page_has_no_control_sequences(self):
        data = b"\x1b[2JCleared \x1b]8;;https://attacker.invalid\x07link\x1b]8;;\x07 text."
        result = extract_file_structured(data, "notes.txt", clean=False)
        assert result["pages"][0]["text"] == "Cleared link text."
        assert result["pages"][0]["markdown"] == "Cleared link text."

    def test_a_header_repeated_in_different_colours_is_still_a_header(self):
        # The counts that find a per-slide header are taken across the
        # whole deck, before any page is cleaned, so they have to be taken
        # over the text as it will be shown.
        data = _make_pptx([
            ["\x9b31mLecture 3: Markets\x9b0m", "Supply creates its own demand."],
            ["\x9b32mLecture 3: Markets\x9b0m", "Equilibrium is where they meet."],
            ["\x9b33mLecture 3: Markets\x9b0m", "Price signals coordinate activity."],
        ])
        result = extract_file_structured(data, "deck.pptx", clean=True)
        texts = [page["text"] for page in result["pages"]]
        assert texts == [
            "Supply creates its own demand.",
            "Equilibrium is where they meet.",
            "Price signals coordinate activity.",
        ]

    def test_the_file_name_is_echoed_without_control_sequences(self):
        result = extract_file_structured(
            b"Some study notes here.", "\x1b[31mnotes\x1b[0m-\u202etxt.txt",
        )
        assert result["filename"] == "notes-txt.txt"
        assert result["file_type"] == "txt"
        assert len(result["pages"]) == 1

    def test_an_unsupported_type_warning_quotes_no_control_sequence(self):
        result = extract_file_structured(b"data", "image.png\x1b[2J\x07")
        assert result["filename"] == "image.png"
        assert result["warnings"] == ["Unsupported file type: .png."]

    def test_empty_data_gives_no_pages(self):
        result = extract_file_structured(b"", "empty.txt")
        assert result["pages"] == []

    def test_max_chars_truncates_with_warning(self):
        data = ("word " * 200).encode()
        result = extract_file_structured(data, "big.txt", max_chars=50)
        assert len(result["pages"][0]["text"]) == 50
        assert any("truncated" in w.lower() for w in result["warnings"])

    def test_clean_default_preserves_educational_content(self):
        data = b"Learning Objectives\nMarkets reach equilibrium.\nPage 3\n"
        result = extract_file_structured(data, "notes.txt", clean=True)
        text = result["pages"][0]["text"]
        assert "Learning Objectives" in text
        assert "Page 3" not in text

    def test_markdown_heading_and_bullets(self):
        data = (
            "Week 3 Overview\n"
            "• Supply and demand basics\n"
            "- Elasticity of demand\n"
            "Ordinary paragraph text continues here.\n"
        ).encode()
        result = extract_file_structured(data, "notes.txt")
        md = result["pages"][0]["markdown"]
        assert "## Week 3 Overview" in md
        assert "- Supply and demand basics" in md
        assert "- Elasticity of demand" in md
        assert "Ordinary paragraph text continues here." in md

    def test_pdf_pages_and_density(self):
        pytest.importorskip("fitz")
        from worsaga.demo import _render_pdf

        long_line = "Substantive lecture content about market equilibrium. "
        pages = [
            [long_line * 2] * 5,  # > 200 chars once joined
            ["Sparse slide"],
        ]
        result = extract_file_structured(_render_pdf(pages), "week3-slides.pdf")
        assert result["file_type"] == "pdf"
        assert len(result["pages"]) == 2
        assert result["pages"][0]["has_low_text_density"] is False
        assert result["pages"][1]["has_low_text_density"] is True
        assert result["pages"][0]["image_count"] == 0

    def test_pdf_page_cap_warns(self):
        pytest.importorskip("fitz")
        from worsaga.demo import _render_pdf
        from worsaga.extraction import MAX_PDF_PAGES

        pages = [[f"page-{i}"] for i in range(MAX_PDF_PAGES + 5)]
        result = extract_file_structured(_render_pdf(pages), "big.pdf")
        assert len(result["pages"]) == MAX_PDF_PAGES
        assert any("first" in w and str(MAX_PDF_PAGES) in w
                   for w in result["warnings"])

    def test_invalid_pdf_warns(self):
        pytest.importorskip("fitz")
        result = extract_file_structured(b"not a pdf", "bad.pdf")
        assert result["pages"] == []
        assert any("could not be parsed" in w for w in result["warnings"])


# ── PPTX structured contract (0.6.0 hardening) ──────────────────


_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _slide_xml(paragraphs: list[str], image_count: int = 0) -> bytes:
    from xml.etree.ElementTree import Element, SubElement, tostring

    sld = Element(f"{{{_P_NS}}}sld")
    cSld = SubElement(sld, f"{{{_P_NS}}}cSld")
    spTree = SubElement(cSld, f"{{{_P_NS}}}spTree")
    sp = SubElement(spTree, f"{{{_P_NS}}}sp")
    txBody = SubElement(sp, f"{{{_P_NS}}}txBody")
    for para_text in paragraphs:
        p_el = SubElement(txBody, f"{{{_A_NS}}}p")
        r_el = SubElement(p_el, f"{{{_A_NS}}}r")
        t_el = SubElement(r_el, f"{{{_A_NS}}}t")
        t_el.text = para_text
    for _ in range(image_count):
        SubElement(spTree, f"{{{_P_NS}}}pic")
    return tostring(sld)


def _make_pptx_with_order(
    slides: dict[str, bytes], order: list[str],
) -> bytes:
    """Build a PPTX whose sldIdLst orders slides via relationships."""
    from xml.etree.ElementTree import Element, SubElement, tostring

    rels = Element(f"{{{_REL_NS}}}Relationships")
    pres = Element(f"{{{_P_NS}}}presentation")
    sld_lst = SubElement(pres, f"{{{_P_NS}}}sldIdLst")
    for i, slide_file in enumerate(order, 1):
        rel = SubElement(rels, f"{{{_REL_NS}}}Relationship")
        rel.set("Id", f"rId{i}")
        rel.set("Target", f"slides/{slide_file}")
        sld = SubElement(sld_lst, f"{{{_P_NS}}}sldId")
        sld.set("id", str(255 + i))
        sld.set(f"{{{_R_NS}}}id", f"rId{i}")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ppt/presentation.xml", tostring(pres))
        zf.writestr("ppt/_rels/presentation.xml.rels", tostring(rels))
        for name, xml_bytes in slides.items():
            zf.writestr(f"ppt/slides/{name}", xml_bytes)
    return buf.getvalue()


class TestPptxStructuredContract:
    def test_image_only_slides_keep_their_page_number(self):
        # Slide 2 has no text, only an image — it must still be page 2.
        data = _make_pptx_with_order(
            {
                "slide1.xml": _slide_xml(["Intro text"]),
                "slide2.xml": _slide_xml([], image_count=2),
                "slide3.xml": _slide_xml(["Closing text"]),
            },
            order=["slide1.xml", "slide2.xml", "slide3.xml"],
        )
        result = extract_file_structured(data, "deck.pptx")
        assert [p["page"] for p in result["pages"]] == [1, 2, 3]
        assert [p["image_count"] for p in result["pages"]] == [0, 2, 0]
        assert result["pages"][1]["text"] == ""
        assert result["pages"][1]["has_low_text_density"] is True
        assert any("images" in w for w in result["warnings"])

    def test_relationship_order_beats_filename_numbering(self):
        data = _make_pptx_with_order(
            {
                "slide1.xml": _slide_xml(["I am shown second"]),
                "slide2.xml": _slide_xml(["I am shown first"]),
            },
            order=["slide2.xml", "slide1.xml"],
        )
        result = extract_file_structured(data, "deck.pptx")
        assert "shown first" in result["pages"][0]["text"]
        assert "shown second" in result["pages"][1]["text"]

    def test_repeated_headers_are_cleaned_across_slides(self):
        header = "ECON101 Elasticity Lecture Deck Header"
        data = _make_pptx_with_order(
            {
                f"slide{i}.xml": _slide_xml([
                    header, f"Unique substantive point number {i}",
                ])
                for i in (1, 2, 3)
            },
            order=["slide1.xml", "slide2.xml", "slide3.xml"],
        )
        result = extract_file_structured(data, "deck.pptx", clean=True)
        joined = "\n".join(p["text"] for p in result["pages"])
        assert header not in joined
        assert "Unique substantive point number 2" in joined

    def test_corrupt_pptx_warns(self):
        result = extract_file_structured(b"not a zip at all", "deck.pptx")
        assert result["pages"] == []
        assert any("could not be parsed" in w for w in result["warnings"])

    def test_corrupt_docx_warns(self):
        result = extract_file_structured(b"not a zip at all", "essay.docx")
        assert result["pages"] == []
        assert any("could not be parsed" in w for w in result["warnings"])

    def test_unparsable_slide_gets_page_warning(self):
        data = _make_pptx_with_order(
            {
                "slide1.xml": b"<broken",
                "slide2.xml": _slide_xml(["Fine slide"]),
            },
            order=["slide1.xml", "slide2.xml"],
        )
        result = extract_file_structured(data, "deck.pptx")
        assert len(result["pages"]) == 2
        assert result["pages"][0]["warnings"]
        assert "Fine slide" in result["pages"][1]["text"]


class TestOoxmlBudgets:
    def test_oversized_member_stops_with_warning(self, monkeypatch):
        from worsaga import extraction

        monkeypatch.setattr(extraction, "_MAX_XML_MEMBER_BYTES", 64)
        data = _make_pptx([["x" * 500]])
        result = extract_file_structured(data, "deck.pptx")
        assert any("safety limit" in w for w in result["warnings"])

    def test_total_budget_stops_with_warning(self, monkeypatch):
        from worsaga import extraction

        monkeypatch.setattr(extraction, "_MAX_TOTAL_XML_BYTES", 700)
        data = _make_pptx([["y" * 300], ["z" * 300], ["w" * 300]])
        result = extract_file_structured(data, "deck.pptx")
        assert any("safety limit" in w for w in result["warnings"])
        assert len(result["pages"]) < 3

    def test_too_many_members_refused(self, monkeypatch):
        from worsaga import extraction

        monkeypatch.setattr(extraction, "_MAX_ARCHIVE_MEMBERS", 3)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for i in range(5):
                zf.writestr(f"ppt/slides/slide{i + 1}.xml", b"<x/>")
        result = extract_file_structured(buf.getvalue(), "deck.pptx")
        assert result["pages"] == []
        assert any("too many members" in w for w in result["warnings"])


class TestLegacyFormats:
    def test_ppt_and_doc_are_not_supported(self):
        from worsaga.extraction import FILE_PRIORITY, SUPPORTED_EXTENSIONS

        assert ".ppt" not in SUPPORTED_EXTENSIONS
        assert ".doc" not in SUPPORTED_EXTENSIONS
        assert ".ppt" not in FILE_PRIORITY
        assert ".doc" not in FILE_PRIORITY

    def test_legacy_extension_gets_conversion_warning(self):
        result = extract_file_structured(b"binary junk", "old-slides.ppt")
        assert result["pages"] == []
        assert any("convert" in w.lower() for w in result["warnings"])
