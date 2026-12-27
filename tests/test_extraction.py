"""Tests for text extraction and boilerplate filtering."""

import io
import os
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from worsaga import extraction
from worsaga.extraction import (
    _office_paragraphs,
    _without_running_lines,
    clean_text,
    extract_docx_text,
    extract_file_structured,
    extract_file_text,
    extract_pdf_text,
    extract_pptx_text,
    extract_txt_text,
    is_boilerplate,
    strip_control_sequences,
    strip_html,
)
from worsaga.summaries import build_summary

#: The namespaces of what Word and PowerPoint write.
_WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_DRAWING = "http://schemas.openxmlformats.org/drawingml/2006/main"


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


#: Lines that say nothing, whoever is reading.
EMPTY_LINES = [
    "",
    "   ",
    "\t\t\t\t",
    "=========",
    "---",
    ".....",
    "\u2022",
    "\uf0b7",
    "##$%^& @#$%^& *&^%",
    "Page 3",
    "slide 12",
    "Page 3 of 40",
    "© 2024 Example University",
    "Example University © 2024",
    "Copyright 2024",
    "Copyright (c) 2024 Example University",
    "All Rights Reserved",
    "Example University. All rights reserved.",
    "Confidential",
    "Strictly private and confidential",
    "Confidential - do not distribute",
    "Click to edit",
    "Click to edit Master title style",
    "Click to edit Master text styles",
    "Click to add title",
    "Click icon to add picture",
    "Insert title here",
    "Questions?",
    "Any questions?",
    "Thank you",
    "Thank you!",
    "Q & A",
    "Q&A",
    "End of lecture",
    "See you next week!",
]

#: Lines that make no summary bullet and are still what the document says.
#: Every one of these used to be deleted from extracted text.
KEPT_BUT_NO_BULLET = [
    # Figures
    "42",
    "12,345.67",
    "(310)",
    "-5%",
    "12.34 / 56.78 % 90.12",
    "NPV = -1,000 + 400/1.1 + 500/1.21",
    "2025",
    "2025-26",
    "USD1000",
    # Short words, variables, operators and nil
    "ab",
    "Cash",
    "P0",
    "=",
    "-",
    "\u2264",
    # Table rows
    "|||a|||b|||c|||",
    "Revenue\t1,250\t1,410\t1,520",
    # Links and addresses
    "https://example.com",
    "user@example.com",
    # Title-slide lines
    "Dr. Jane Smith",
    "Prof. Michael Brown",
    "Professor Anderson",
    "Autumn Term 2025",
    "Michaelmas Term",
    "Spring Semester",
    "AT 2025",
    "WT 2026",
    "CS210",
    "ECON101_2526",
    "STAT120",
    "Department of Management",
    "School of Economics",
    "Faculty of Social Sciences",
    "Thursday, 16th October 12-1.30 pm",
    "October",
    # Sentences that merely open with, or use, a word of those
    "At 2019 prices, real output fell by a tenth.",
    "School of thought: the classical economists",
    "Mr. Market offers a price every day",
    "Copyright protects expression, not ideas.",
    "The duty to keep confidential information",
    "Accounts are prepared in accordance with accounting standards.",
    "Content you share will be processed in accordance with Lovable terms",
    "A survey will be used to collect that consent.",
    "Multiple choice: which of these is a sunk cost",
]


class TestIsBoilerplate:
    @pytest.mark.parametrize("line", EMPTY_LINES)
    def test_a_line_that_says_nothing_goes_in_both_tiers(self, line):
        assert is_boilerplate(line) is True
        assert is_boilerplate(line, aggressive=True) is True

    @pytest.mark.parametrize("line", KEPT_BUT_NO_BULLET)
    def test_the_default_keeps_what_the_document_says(self, line):
        assert is_boilerplate(line) is False

    @pytest.mark.parametrize(
        "line",
        [
            line for line in KEPT_BUT_NO_BULLET
            # Kept by both: the summary may pick these.
            if line != "NPV = -1,000 + 400/1.1 + 500/1.21"
        ],
    )
    def test_the_summary_tier_still_passes_them_over(self, line):
        assert is_boilerplate(line, aggressive=True) is True

    def test_significance_stars_are_not_a_rule(self):
        for stars in ("*", "**", "***", "****"):
            assert is_boilerplate(stars) is False
        assert is_boilerplate("*" * 12) is True

    @pytest.mark.parametrize("line", [
        # Where to find something, in a column of its own.
        "p. 45", "p. 5",
        # Sentences that end or begin like a notice.
        "Creative Commons vs all rights reserved",
        "Click to add a calculated field, then type the formula",
        # Answers and ratings
        "\u2713 \u2713 \u2713 \u2713 \u2713", "\u25cf \u25cf \u25cf \u25cb \u25cb",
        "+ - + - + -", "+\t\u2212\t+\t\u2212\t+",
        # The cells of a row that say nil, and those of significance levels
        "-\t-\t-", "-\t-\t-\t-\t-\t-", "*\t**\t***",
        # A paragraph, which Word gives as one line
        "Under the 1952 convention, contracts commonly ended with all "
        "rights reserved.",
        "The history of the notice. " * 8 + "It then read \u00a9 1952",
    ])
    def test_a_line_that_only_looks_empty_is_kept(self, line):
        assert is_boilerplate(line) is False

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
        assert is_boilerplate(line, aggressive=True) is False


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
    # Standalone citation markers
    "[1]",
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


# ── clean_text ──────────────────────────────────────────────────


class TestCleanText:
    def test_removes_boilerplate_lines(self):
        text = "Important content here.\nPage 1\nAnother good line here.\n----"
        result = clean_text(text)
        assert "Important content here." in result
        assert "Another good line here." in result
        assert "Page 1" not in result
        assert "----" not in result

    def test_a_table_keeps_its_figures(self):
        """Labels without their figures read like a complete table."""
        text = (
            "Cash flow statement for the year\n"
            "Item\n2023\n2024\n"
            "Revenue\n1,250\n1,410\n"
            "Net cash\n310\n275\n"
            "NPV = -1,000 + 400/1.1 + 500/1.21 = -223.1"
        )
        assert clean_text(text) == text

    def test_a_figure_or_label_that_stands_twice_is_kept_twice(self):
        text = (
            "Opening balance\nTotal\n1,250\n0\n"
            "Closing balance\nTotal\n1,250\n0\n0"
        )
        assert clean_text(text) == text

    def test_collapses_blank_lines(self):
        text = "Line A\n\n\n\nLine B"
        result = clean_text(text)
        assert result == "Line A\n\nLine B"

    def test_empty_input(self):
        assert clean_text("") == ""

    def test_all_boilerplate(self):
        text = "Page 1\n====\n© 2024 Example University"
        assert clean_text(text) == ""

    def test_suppresses_repeated_headers(self):
        """The summary tier drops lines appearing 3+ times."""
        text = (
            "Lecture 3: Markets\n"
            "Supply creates its own demand.\n\n"
            "Lecture 3: Markets\n"
            "Equilibrium is where supply meets demand.\n\n"
            "Lecture 3: Markets\n"
            "Price signals coordinate economic activity."
        )
        result = clean_text(text, aggressive=True)
        assert "Lecture 3: Markets" not in result
        assert "Supply creates its own demand" in result
        assert "Equilibrium" in result
        assert "Price signals" in result

    def test_suppresses_short_lines_repeated_twice(self):
        """The summary tier drops short lines appearing twice."""
        text = (
            "Topic: Trade\n"
            "Countries benefit from specialisation and exchange.\n\n"
            "Topic: Trade\n"
            "Comparative advantage drives international trade patterns."
        )
        result = clean_text(text, aggressive=True)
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
        result = clean_text(text, aggressive=True)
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


_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_M = "http://schemas.openxmlformats.org/officeDocument/2006/math"
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


def _docx_from(body: str) -> bytes:
    """A DOCX whose document body is the given markup."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{_W}" xmlns:m="{_M}" xmlns:mc="{_MC}">'
            f"<w:body>{body}</w:body></w:document>",
        )
    return buf.getvalue()


def _equation_text(markup: str) -> str:
    return extract_docx_text(
        _docx_from(f"<w:p><m:oMath>{markup}</m:oMath></w:p>")
    )


def _run(text: str) -> str:
    return f"<m:r><m:rPr/><m:t>{text}</m:t></m:r>"


def _frac(top: str, bottom: str) -> str:
    return (
        f"<m:f><m:num>{_run(top)}</m:num><m:den>{_run(bottom)}</m:den></m:f>"
    )


def _power(base: str, power: str) -> str:
    return (
        f"<m:sSup><m:e>{_run(base)}</m:e><m:sup>{_run(power)}</m:sup></m:sSup>"
    )


def _root(degree: str, inside: str) -> str:
    deg = f"<m:deg>{_run(degree)}</m:deg>" if degree else "<m:deg/>"
    return f"<m:rad>{deg}<m:e>{_run(inside)}</m:e></m:rad>"


class TestWordKeepsWhatIsOnThePage:
    """What Word writes as an element is as much text as a run is."""

    def test_columns_set_with_tabs_stay_apart(self):
        # Run together these read as one number, 1,2501,410.
        body = (
            "<w:p><w:pPr><w:tabs><w:tab w:val='left' w:pos='720'/></w:tabs>"
            "</w:pPr><w:r><w:t>Revenue</w:t><w:tab/><w:t>1,250</w:t>"
            "<w:tab/><w:t>1,410</w:t></w:r></w:p>"
        )
        assert extract_docx_text(_docx_from(body)) == "Revenue\t1,250\t1,410"
        for clean in (False, True):
            pages = extract_file_structured(
                _docx_from(body), "notes.docx", clean=clean,
            )["pages"]
            assert pages[0]["text"] == "Revenue\t1,250\t1,410"

    def test_a_non_breaking_hyphen_is_a_minus_sign(self):
        body = (
            "<w:p><w:r><w:t>Growth </w:t><w:noBreakHyphen/><w:t>5%</w:t>"
            "<w:br/><w:t>in real terms</w:t></w:r></w:p>"
        )
        assert extract_docx_text(_docx_from(body)) == (
            "Growth -5%\nin real terms"
        )

    def test_a_text_box_is_read_once(self):
        box = "<w:p><w:r><w:t>In the box</w:t></w:r></w:p>"
        body = (
            "<w:p><w:r><w:t>Beside it</w:t><mc:AlternateContent>"
            f"<mc:Choice>{box}</mc:Choice><mc:Fallback>{box}</mc:Fallback>"
            "</mc:AlternateContent></w:r></w:p>"
        )
        assert extract_docx_text(_docx_from(body)) == "Beside it\nIn the box"

    def test_text_a_tracked_change_moved_is_read_where_it_went(self):
        body = (
            "<w:p><w:moveFrom><w:r><w:t>Moved line</w:t></w:r></w:moveFrom>"
            "</w:p><w:p><w:r><w:t>First</w:t></w:r></w:p>"
            "<w:p><w:moveTo><w:r><w:t>Moved line</w:t></w:r></w:moveTo></w:p>"
        )
        assert extract_docx_text(_docx_from(body)) == "First\nMoved line"

    @pytest.mark.parametrize(
        ("markup", "expected"),
        [
            # Run together, a fraction reads as a different number: 1001.05.
            (
                _run("NPV=") + "<m:f><m:num>" + _run("100")
                + "</m:num><m:den>" + _run("1.05") + "</m:den></m:f>",
                "NPV=100/1.05",
            ),
            (
                "<m:f><m:num>" + _run("D") + "</m:num><m:den>" + _run("r-g")
                + "</m:den></m:f>",
                "D/(r-g)",
            ),
            (
                "<m:sSup><m:e>" + _run("x") + "</m:e><m:sup>" + _run("2")
                + "</m:sup></m:sSup>",
                "x^2",
            ),
            (
                "<m:sSubSup><m:e>" + _run("x") + "</m:e><m:sub>" + _run("i")
                + "</m:sub><m:sup>" + _run("n+1") + "</m:sup></m:sSubSup>",
                "x_i^(n+1)",
            ),
            ("<m:rad><m:deg/><m:e>" + _run("2x") + "</m:e></m:rad>", "\u221a(2x)"),
            (
                "<m:nary><m:naryPr><m:chr m:val='\u2211'/></m:naryPr><m:sub>"
                + _run("i=1") + "</m:sub><m:sup>" + _run("n") + "</m:sup><m:e>"
                + _run("i") + "</m:e></m:nary>",
                "\u2211_(i=1)^n i",
            ),
            ("<m:d><m:e>" + _run("a+b") + "</m:e></m:d>", "(a+b)"),
            (
                "<m:d><m:dPr><m:begChr m:val='['/><m:endChr m:val=''/></m:dPr>"
                "<m:e>" + _run("a") + "</m:e></m:d>",
                "[a",
            ),
            (
                "<m:m><m:mr><m:e>" + _run("1") + "</m:e><m:e>" + _run("0")
                + "</m:e></m:mr><m:mr><m:e>" + _run("0") + "</m:e><m:e>"
                + _run("1") + "</m:e></m:mr></m:m>",
                "1, 0; 0, 1",
            ),
            (
                "<m:func><m:fName>" + _run("ln") + "</m:fName><m:e>"
                + _run("x") + "</m:e></m:func>",
                "ln x",
            ),
        ],
    )
    def test_an_equation_is_written_out_on_a_line(self, markup, expected):
        assert _equation_text(markup) == expected

    @pytest.mark.parametrize(
        ("markup", "expected"),
        [
            # Side by side these made one number, or another formula.
            (_run("y=2") + _frac("1", "3"), "y=2 1/3"),
            (_power("1.05", "2") + _run("100"), "1.05^2 100"),
            (_run("100") + _power("1.05", "2"), "100 1.05^2"),
            (_frac("1", "2") + _frac("3", "4"), "1/2 3/4"),
            (_frac("1", "2") + _run("x"), "1/2 x"),
            (_frac("1", "2x"), "1/(2x)"),
            (_frac("1", "1+r") + _run("(a+b)"), "1/(1+r) (a+b)"),
            (_power("e", "rt"), "e^(rt)"),
            (_power("e", "r") + _run("t"), "e^r t"),
            (_power("10", "-6"), "10^-6"),
            (_run("r-") + _frac("1", "2") + _power("\u03c3", "2"), "r-1/2 \u03c3^2"),
            (_power("(1+r)", "2"), "(1+r)^2"),
            # What looks different on the page is different in the text.
            (_power("2x", "2"), "(2x)^2"),
            (_run("2") + _power("x", "2"), "2 x^2"),
            (_power("ab", "2"), "(ab)^2"),
            (
                "<m:sSubSup><m:e>" + _run("ab") + "</m:e><m:sub/><m:sup>"
                + _run("2") + "</m:sup></m:sSubSup>",
                "(ab)^2",
            ),
            (
                "<m:sSubSup><m:e>" + _run("ab") + "</m:e><m:sub>" + _run("i")
                + "</m:sub><m:sup>" + _run("2") + "</m:sup></m:sSubSup>",
                "(ab)_i^2",
            ),
            (_root("3", "x"), "root(3, x)"),
            (_run("3") + _root("", "x"), "3\u221a(x)"),
            (
                "<m:d><m:e><m:f><m:fPr><m:type m:val='noBar'/></m:fPr><m:num>"
                + _run("n") + "</m:num><m:den>" + _run("k")
                + "</m:den></m:f></m:e></m:d>",
                "(n over k)",
            ),
            (
                "<m:sSub><m:e>" + _run("NPV") + "</m:e><m:sub>" + _run("t")
                + "</m:sub></m:sSub>",
                "NPV_t",
            ),
            (_power("(a)(b)", "2"), "((a)(b))^2"),
            (_run("a+") + _frac("b", "c") + _run("+d"), "a+b/c+d"),
            (
                "<m:f><m:num>" + _frac("1", "2") + _run("x") + "</m:num><m:den>"
                + _run("y") + "</m:den></m:f>",
                "(1/2 x)/y",
            ),
        ],
    )
    def test_an_equation_s_parts_do_not_run_into_each_other(
        self, markup, expected,
    ):
        assert _equation_text(markup) == expected

    def test_an_equation_does_not_run_into_the_words_beside_it(self):
        body = (
            "<w:p><w:r><w:t>Rate: 3</w:t></w:r><m:oMath>" + _frac("1", "2")
            + "</m:oMath><w:r><w:t>% a year</w:t></w:r></w:p>"
        )
        assert extract_docx_text(_docx_from(body)) == "Rate: 3 1/2% a year"

    def test_what_a_tracked_change_deleted_is_not_read(self):
        # Its minus sign was, in front of the figure that replaced it.
        body = (
            "<w:p><w:r><w:t>Growth was </w:t></w:r><w:del><w:r>"
            "<w:noBreakHyphen/><w:delText>3%</w:delText><w:tab/></w:r></w:del>"
            "<w:ins><w:r><w:t>5%</w:t></w:r></w:ins></w:p>"
        )
        assert extract_docx_text(_docx_from(body)) == "Growth was 5%"

    @pytest.mark.parametrize(("parts", "expected"), [
        (["10", "^6", " units"], "10^6 units"),
        (["10", "^-", "^6"], "10^-6"),
        (["1.05", "^3", "100"], "1.05^3 100"),
        (["e", "^rt"], "e^(rt)"),
        (["(1+r)", "^2"], "(1+r)^2"),
        (["the 1", "^st", " of May"], "the 1st of May"),
        (["the n", "^th", " term"], "the nth term"),
        (["grew.", "^1", " Then"], "grew.1 Then"),
        (["CO", "_2"], "CO2"),
    ])
    def test_a_superscript_is_told_from_the_figure_it_stands_on(
        self, parts, expected,
    ):
        kinds = {"^": ("superscript", "30000"), "_": ("subscript", "-25000")}
        word = slide = ""
        for part in parts:
            align, baseline = kinds.get(part[0], ("", ""))
            text = part[1:] if align else part
            word += (
                f"<w:r><w:rPr><w:vertAlign w:val='{align or 'baseline'}'/></w:rPr>"
                f"<w:t>{text}</w:t></w:r>"
            )
            slide += (
                f"<a:r><a:rPr baseline='{baseline or 0}'/><a:t>{text}</a:t></a:r>"
            )
        assert extract_docx_text(_docx_from(f"<w:p>{word}</w:p>")) == expected
        root = ET.fromstring(f"<a:p xmlns:a='{_A}'>{slide}</a:p>")
        assert _office_paragraphs(root) == [expected]

    @pytest.mark.parametrize(("font", "code", "shown"), [
        ("Symbol", "F0B3", "\u2265"), ("Symbol", "F062", "\u03b2"),
        ("Symbol", "F061", "\u03b1"), ("Symbol", "F07E", "\u223c"),
        ("Symbol", "F0B9", "\u2260"), ("Symbol", "F0BB", "\u2248"),
        ("Symbol", "F0CE", "\u2208"), ("Symbol", "F0DE", "\u21d2"),
        ("Symbol", "F0E5", "\u2211"), ("Symbol", "F0F2", "\u222b"),
        ("Symbol", "F0D6", "\u221a"), ("Symbol", "0053", "\u03a3"),
        ("Wingdings", "F0E0", "\u2192"), ("Wingdings", "F0FC", "\u2713"),
        ("Times New Roman", "2264", "\u2264"),
        # A character given as itself, whatever the font
        ("Symbol", "2264", "\u2264"), ("Symbol", "03B1", "\u03b1"),
        ("Wingdings", "2713", "\u2713"),
        # Shown as missing, not left out.
        ("Webdings", "F061", "\ufffd"), ("Symbol", "F0FF", "\ufffd"),
    ])
    def test_an_inserted_symbol_is_read(self, font, code, shown):
        body = (
            "<w:p><w:r><w:t xml:space='preserve'>p </w:t>"
            f"<w:sym w:font='{font}' w:char='{code}'/><w:t> 0.05</w:t></w:r></w:p>"
        )
        assert extract_docx_text(_docx_from(body)) == f"p {shown} 0.05"

    def test_a_row_or_cell_a_tracked_change_deleted_is_not_read(self):
        def cell(text, properties=""):
            return f"<w:tc>{properties}<w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:tc>"

        body = (
            "<w:tbl><w:tr><w:trPr><w:del/></w:trPr>" + cell("Old rate 7%")
            + "</w:tr><w:tr>" + cell("Rate 5%")
            + cell("gone", "<w:tcPr><w:cellDel/></w:tcPr>") + "</w:tr></w:tbl>"
        )
        assert extract_docx_text(_docx_from(body)) == "Rate 5%"

    @pytest.mark.parametrize("clean", [False, True])
    def test_an_empty_first_column_keeps_its_place(self, clean):
        body = "".join(
            f"<w:p><w:r>{row}</w:r></w:p>" for row in (
                "<w:tab/><w:t>2024</w:t><w:tab/><w:t>2025</w:t>",
                "<w:t>Rent</w:t><w:tab/><w:t>7</w:t><w:tab/><w:t>8</w:t>",
                "<w:tab/><w:tab/><w:t>5</w:t>",
                "<w:tab/><w:t>An indented paragraph.</w:t>",
            )
        )
        [page] = extract_file_structured(
            _docx_from(body), "notes.docx", clean=clean,
        )["pages"]
        text = "\t2024\t2025\nRent\t7\t8\n\t\t5\nAn indented paragraph."
        assert page["text"] == page["markdown"] == text

    @pytest.mark.parametrize("clean", [False, True])
    @pytest.mark.parametrize("cell", [
        "\t5\t", "\t5 kg\t", "\tn/a\t", "\t\t5 kg", "5 kg\t\t", "\t-5 kg",
        "\t\u20ac5 a head", "\t\tnone", "\t\u00bd kg", "\t\u2153 cup",
        "\t\u00b9\u2044\u2082 kg", "\t\u2075\u2044\u2081\u2086 in",
    ])
    def test_a_figure_keeps_the_empty_columns_beside_it(self, cell, clean):
        row = "".join(
            "<w:tab/>" if part == "\t" else f"<w:t>{part}</w:t>"
            for part in re.split("(\t)", cell) if part
        )
        body = (
            "<w:p><w:r><w:t>A</w:t><w:tab/><w:t>B</w:t><w:tab/><w:t>C</w:t></w:r></w:p>"
            f"<w:p><w:r>{row}</w:r></w:p>"
        )
        [page] = extract_file_structured(
            _docx_from(body), "notes.docx", clean=clean,
        )["pages"]
        assert page["text"] == page["markdown"] == f"A\tB\tC\n{cell}"

    def test_a_tab_to_the_margin_is_a_tab(self):
        body = "<w:p><w:r><w:t>A</w:t><w:ptab/><w:t>12</w:t></w:r></w:p>"
        assert extract_docx_text(_docx_from(body)) == "A\t12"

    def test_a_deeply_wrapped_text_box_is_read_once(self):
        box = "<w:p><w:r><w:t>Box</w:t></w:r></w:p>"
        body = (
            "<w:p>" + "<w:smartTag>" * 80 + "<mc:AlternateContent><mc:Choice>"
            + box + "</mc:Choice><mc:Fallback>" + box
            + "</mc:Fallback></mc:AlternateContent>" + "</w:smartTag>" * 80
            + "</w:p>"
        )
        assert extract_docx_text(_docx_from(body)) == "Box"

    def test_a_bracket_element_that_names_no_character_is_the_usual_one(self):
        assert _equation_text(
            "<m:d><m:dPr><m:begChr/></m:dPr><m:e>" + _run("x") + "</m:e></m:d>",
        ) == "(x)"

    def test_nested_indices_are_read_once_each(self, monkeypatch):
        from worsaga import extraction

        calls = []
        real = extraction._inline
        monkeypatch.setattr(
            extraction, "_inline",
            lambda element, depth=0: (calls.append(1), real(element, depth))[1],
        )
        nested = "<m:sSub><m:e>" + _run("x") + "</m:e><m:sub>"
        _equation_text(nested * 12 + _run("i") + "</m:sub></m:sSub>" * 12)
        assert len(calls) < 200

    def test_nothing_the_reader_marks_a_paragraph_with_is_left_in_it(self):
        body = "<w:p><w:r><w:t>a\ufdd0b\ufdd3c\ufdd4</w:t></w:r></w:p>"
        assert extract_docx_text(_docx_from(body)) == "abc"

    def test_markup_nested_beyond_reason_is_still_read(self):
        depth = 3000
        body = (
            "<w:p>" + "<w:smartTag>" * depth + "<w:r><w:t>Deep</w:t></w:r>"
            + "</w:smartTag>" * depth + "</w:p>"
        )
        assert extract_docx_text(_docx_from(body)) == "Deep"
        nested = "<m:sSup><m:e>" * 400 + _run("x") + "</m:e></m:sSup>" * 400
        assert "x" in _equation_text(nested)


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


def _needs_pymupdf():
    """Skip without PyMuPDF, under whichever of its names it is installed."""
    try:
        return extraction._pymupdf()
    except ImportError:
        pytest.skip("PyMuPDF is not installed")


class TestPdfReadingPrintsNothing:
    @pytest.mark.parametrize("reader", [
        "extract_pdf_text(data)", "extract_file_structured(data, 'notes.pdf')",
    ])
    @pytest.mark.parametrize("settings", [
        {}, {"PYMUPDF_USE_EXTRA": "0", "PYMUPDF_EXCEPTIONS_VERBOSE": "0"},
    ], ids=["as-installed", "with-settings-it-announces"])
    def test_whatever_the_file_is_like(self, reader, settings):
        """What the library prints goes where a command's answer goes.

        In a program of its own, where nothing but the one reader has
        touched the library: it is quiet once anything has told it to be,
        and it writes to the stdout there was when it was imported.
        """
        _needs_pymupdf()
        code = f"""if True:
            from worsaga.demo import _render_pdf
            from worsaga.extraction import extract_file_structured, extract_pdf_text
            good = _render_pdf([["Rent 1,250"], ["Longer line."]])
            for data in (
                good[: len(good) // 2], b"%PDF-1.7 no more", good,
                good.replace(b"endobj", b"endxxx"),
            ):
                said = {reader}
                if data is good:
                    assert "1,250" in str(said), said
            print("the answer")
        """
        done = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True,
            env={**os.environ, **settings,
                 "PYTHONPATH": str(Path(extraction.__file__).parents[1])},
            timeout=120, check=False,
        )
        assert (done.returncode, done.stdout.split("\n"), done.stderr) == (
            0, ["the answer", ""], "",
        )

    def test_a_damaged_file_says_so_and_a_sound_one_does_not(self):
        _needs_pymupdf()
        from worsaga.demo import _render_pdf

        good = _render_pdf([["Rental income 1,250", "Longer line."], ["Page two"]])
        assert extract_file_structured(good, "notes.pdf")["warnings"] == []
        for damaged in (good[: len(good) // 2], good[: good.rindex(b"xref")]):
            read = extract_file_structured(damaged, "notes.pdf")
            assert "1,250" in read["pages"][0]["text"]
            [warning] = read["warnings"]
            assert "damaged" in warning and "may be missing" in warning

    def test_a_page_that_could_not_be_read_is_not_a_blank_one(self):
        """The file is sound and what is on a page is not. The library
        reads such a page as one with nothing on it."""
        _needs_pymupdf()
        from worsaga.demo import _render_pdf

        good = _render_pdf([["Rental income 1,250"], ["Page two"]])
        read = extract_file_structured(
            good.replace(b"stream\n", b"stream!", 1), "notes.pdf",
        )
        first, second = read["pages"]
        assert first["text"] == ""
        [warning] = first["warnings"]
        assert "damaged" in warning
        assert (second["text"].strip(), second["warnings"]) == ("Page two", [])
        # Of a file with a hole in it as well, whose own warning is not
        # about any page.
        cut = extract_file_structured(good[: good.index(b"5 0 obj")], "notes.pdf")
        assert cut["warnings"] and all(page["warnings"] for page in cut["pages"])

    def test_a_page_with_all_its_text_and_a_slip_in_it_is_not_damaged(self):
        """Files with an operator nobody knows are common, and read well."""
        _needs_pymupdf()
        from worsaga.demo import _render_pdf

        good = _render_pdf([["Rental income 1,250"], ["Page two"]])
        for slip, text, damaged in ((b" Tj zz", "Rental income 1,250", False),
                                    (b" Xj", "", True)):
            [first, _] = extract_file_structured(
                good.replace(b" Tj", slip), "n.pdf",
            )["pages"]
            assert first["text"].strip() == text
            assert bool(first["warnings"]) is damaged, slip

    def test_damage_inside_what_is_compressed(self):
        """As most files are. The library reads a page up to where it broke
        and calls that the end of it, which was reported as all there is."""
        library = _needs_pymupdf()
        document = library.open()
        for _ in range(2):
            document.new_page().insert_text(
                (50, 60), [f"Line {n}: income {n * 37}" for n in range(40)],
            )
        good = document.tobytes(deflate=True)
        start, end = max(
            (found.span(1) for found in
             re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", good, re.S)),
            key=lambda span: span[1] - span[0],
        )
        middle = (start + end) // 2

        def damaged(at, by):
            [first, second] = extract_file_structured(
                good[:at] + by + good[at + len(by):], "notes.pdf",
            )["pages"]
            assert second["warnings"] == []
            return first["warnings"] != [], "Line 39" in first["text"]

        assert damaged(start, b"") == (False, True)
        assert damaged(start, b"zz")[0]
        assert damaged(middle, bytes(end - middle)) == (True, False)
        # Only its checksum is wrong, and all the text is there.
        assert damaged(end - 2, b"\0\0") == (False, True)

    def test_a_picture_does_not_stand_for_the_text_beside_it(self):
        """A page of text with a logo on it, and the text is gone."""
        library = _needs_pymupdf()
        document = library.open()
        picture = library.Pixmap(library.csRGB, library.IRect(0, 0, 5, 5))
        picture.clear_with(200)
        page = document.new_page()
        page.insert_text((50, 60), "Rental income 1,250")
        page.insert_image(library.Rect(0, 0, 20, 20), pixmap=picture)
        good = document.tobytes()
        assert good.count(b"TJ") == 1
        for data, text, damaged in ((good, "Rental income 1,250", False),
                                    (good.replace(b"TJ", b"XJ"), "", True)):
            [read] = extract_file_structured(data, "notes.pdf")["pages"]
            assert (read["text"].strip(), read["image_count"]) == (text, 1)
            assert bool(read["warnings"]) is damaged

    def test_a_blank_page_and_a_scan_are_not_damaged(self):
        library = _needs_pymupdf()
        document = library.open()
        document.new_page()
        picture = library.Pixmap(library.csRGB, library.IRect(0, 0, 8, 8))
        picture.clear_with(200)
        document.new_page().insert_image(library.Rect(0, 0, 100, 100), pixmap=picture)
        read = extract_file_structured(document.tobytes(), "scan.pdf")
        assert [page["warnings"] for page in read["pages"]] == [[], []]
        assert not any("damaged" in warning for warning in read["warnings"])

    def test_what_the_library_keeps_about_files_does_not_pile_up(self):
        library = _needs_pymupdf()
        from worsaga.demo import _render_pdf

        good = _render_pdf([["Rent 1,250"], ["Longer line."]])
        kept = []
        for _ in range(4):
            extract_pdf_text(good[: len(good) // 2])
            kept.append(len(library.TOOLS.mupdf_warnings(reset=0)))
        assert kept[-1] == kept[0]

    def test_a_version_with_only_the_old_name_is_found(self, monkeypatch):
        shown = []
        old = SimpleNamespace(TOOLS=SimpleNamespace(
            mupdf_display_errors=shown.append, mupdf_display_warnings=shown.append,
            reset_mupdf_warnings=lambda: None,
        ))
        monkeypatch.setitem(sys.modules, "pymupdf", None)
        monkeypatch.setitem(sys.modules, "fitz", old)
        assert extraction._pymupdf() is old
        assert shown == [False, False]
        monkeypatch.setitem(sys.modules, "fitz", None)
        assert extract_pdf_text(b"%PDF") == ""
        [warning] = extract_file_structured(b"%PDF", "notes.pdf")["warnings"]
        assert "PyMuPDF is not installed" in warning


def _docx(body):
    """A Word file with *body*, WordprocessingML, as its document."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("word/document.xml", (
            '<w:document xmlns:w="http://schemas.openxmlformats.org/'
            f'wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>'
        ))
    return out.getvalue()


def _paragraph(text):
    return f"<w:p><w:r><w:t xml:space='preserve'>{text}</w:t></w:r></w:p>"


def _cell(*paragraphs, props=""):
    inside = "".join(map(_paragraph, paragraphs)) or "<w:p/>"
    return f"<w:tc>{props}{inside}</w:tc>"


def _table(*rows):
    return "<w:tbl><w:tblPr/>" + "".join(
        row if isinstance(row, str) else f"<w:tr>{''.join(row)}</w:tr>"
        for row in rows
    ) + "</w:tbl>"


def _lines(body, **how):
    how.setdefault("clean", True)
    return extract_file_text(_docx(body), "notes.docx", **how).split("\n")


class TestTables:
    """A cell with nothing in it is a column with nothing in it."""

    ACCOUNTS = _table(
        [_cell("Item"), _cell("2023"), _cell("2024")],
        [_cell("Sales"), _cell(), _cell("100")],
        [_cell("Cost"), _cell("50"), _cell()],
    )

    @pytest.mark.parametrize("clean", [True, False])
    def test_a_figure_stays_under_its_heading(self, clean):
        assert _lines(_paragraph("Accounts") + self.ACCOUNTS, clean=clean) == [
            "Accounts", "| Item | 2023 | 2024 |", "| Sales |  | 100 |",
            "| Cost | 50 |  |",
        ]

    def test_so_do_words_in_the_second_of_two_columns(self):
        """A tab in front of them would be an indent, and be dropped."""
        assert _lines(_table(
            [_cell("For"), _cell("Against")], [_cell(), _cell("slow")],
        )) == ["| For | Against |", "|  | slow |"]

    def test_the_markdown_has_them_too_and_no_heading_made_of_one(self):
        [page] = extract_file_structured(
            _docx(self.ACCOUNTS), "notes.docx",
        )["pages"]
        assert page["markdown"].split("\n")[:2] == [
            "| Item | 2023 | 2024 |", "| Sales |  | 100 |",
        ]

    def test_a_row_of_nils_says_something_and_an_empty_one_does_not(self):
        assert _lines(_table(
            [_cell("Tax"), _cell("5")], [_cell("-"), _cell("-")],
            [_cell(), _cell()], [_cell("Net"), _cell("7")],
        )) == ["| Tax | 5 |", "| - | - |", "| Net | 7 |"]

    def test_merged_cells_and_rows_that_start_late(self):
        spans = '<w:tcPr><w:gridSpan w:val="{}"/></w:tcPr>'
        assert _lines(_table(
            [_cell(), _cell("2024", "GBP m", props=spans.format(2)), _cell("Change")],
            '<w:tr><w:trPr><w:gridBefore w:val="2"/></w:trPr>'
            + _cell("North") + _cell("5") + "</w:tr>",
            [_cell("Total", props=spans.format("x")), _cell("9")],
        )) == [
            "|  | 2024 GBP m |  | Change |", "|  |  | North | 5 |", "| Total | 9 |",
        ]
        # No number a file gives makes a line without end.
        [line] = _lines(_table([
            _cell("a", props=spans.format("9" * 30)), _cell("b"),
        ]))
        assert line.count("|") < 70

    def test_rows_and_cells_inside_other_markup(self):
        held = "<w:sdt><w:sdtPr/><w:sdtContent>{}</w:sdtContent></w:sdt>"
        row = f"<w:tr>{held.format(_cell('Rate'))}{_cell()}{_cell('5%')}</w:tr>"
        assert _lines(_table(
            [_cell("Item"), _cell("Old"), _cell("New")], held.format(row),
            "<w:tr><w:trPr><w:del/></w:trPr>" + _cell("Gone") + _cell("7%") + "</w:tr>",
        )) == ["| Item | Old | New |", "| Rate |  | 5% |"]

    def test_what_only_lays_out_the_page_reads_as_before(self):
        passage = [f"Paragraph {n} of the left-hand column." for n in range(5)]
        for body, expected in (
            # A box, however many paragraphs are in it.
            (_table([_cell("Bring a pen.", "And a ruler.")]),
             ["Bring a pen.", "And a ruler."]),
            # One column of text beside an empty one.
            (_table([_cell(), _cell("Trade")], [_cell(), _cell("Growth")]),
             ["Trade", "Growth"]),
            # Whole passages side by side.
            (_table([_cell(*passage), _cell("On the right.")]),
             [*passage, "On the right."]),
            # And of one paragraph each. Beside a word, one explains it.
            (_table([_cell("Left. " * 40), _cell("Right. " * 40)]),
             [("Left. " * 40).strip(), ("Right. " * 40).strip()]),
            (_table([_cell("Demand"), _cell("Right. " * 40)]),
             [f"| Demand | {('Right. ' * 40).strip()} |"]),
        ):
            assert _lines(body) == expected

    def test_a_table_in_a_table(self):
        inner = "<w:tc>" + _table(
            [_cell("a"), _cell("b")], [_cell(), _cell("d")],
        ) + _paragraph("after it") + "</w:tc>"
        assert _lines(_table(
            f"<w:tr>{_cell('Outside')}{inner}</w:tr>", [_cell("x"), _cell("y")],
        )) == ["Outside", "| a | b |", "|  | d |", "after it", "| x | y |"]
        deep = _paragraph("deepest")
        for _ in range(1200):
            deep = _table(f"<w:tr>{_cell('a')}<w:tc>{deep}</w:tc></w:tr>")
        assert _lines(deep)[-1] == "| a | deepest |"

    def test_a_table_that_was_deleted_is_not_in_the_cell(self):
        gone = f"<w:del>{_table([_cell('a'), _cell('b')])}</w:del>"
        assert _lines(_table(
            f"<w:tr>{_cell('Rate')}<w:tc>{gone}{_paragraph('5%')}</w:tc></w:tr>",
        )) == ["| Rate | 5% |"]

    @pytest.mark.parametrize("office", ["w", "a"])
    def test_tables_in_tables_are_each_read_once(self, office):
        """Whichever program's they are. Looking in every cell for the other
        program's read all that was under it, again for each one around it:
        19 seconds for these, or none, as the hash of two names had it."""
        name = "{" + {"w": _WORD, "a": _DRAWING}[office] + "}"
        deep = ET.Element(f"{name}p")
        for _ in range(10_000):
            table = ET.Element(f"{name}tbl")
            row = ET.SubElement(table, f"{name}tr")
            ET.SubElement(row, f"{name}tc")
            ET.SubElement(row, f"{name}tc").append(deep)
            deep = table
        started = time.perf_counter()
        assert _office_paragraphs(deep) == []
        assert time.perf_counter() - started < 8

    def test_an_entry_is_never_taken_for_two(self):
        assert _lines(_table(
            [_cell("P(A | B)"), _cell("0.3")], [_cell("one\ttwo"), _cell("4")],
        )) == ["| P(A|B) | 0.3 |", "| one two | 4 |"]

    def test_a_summary_may_still_pick_a_definition(self):
        meaning = "How far demand moves when the price of a product changes."
        body = _table([_cell("Elasticity"), _cell(meaning)], [_cell("5"), _cell("7")])
        assert _lines(body) == [f"| Elasticity | {meaning} |", "| 5 | 7 |"]
        assert _lines(body, aggressive=True)[0] == f"Elasticity: {meaning}"

    #: What a summary picks when it stands by itself.
    CLAIM = (
        "Demand always rises with the price of a product because consumers "
        "prefer to pay more for identical goods."
    )

    @pytest.mark.parametrize("cells", [
        (CLAIM, "False"), ("False", CLAIM), (CLAIM, ""), ("1", CLAIM, "F"),
        ("1", CLAIM), ("Q2", CLAIM), ("Question 1", CLAIM), ("(ii)", CLAIM),
        ("Statement 2", CLAIM), ("Option A", CLAIM), ("Exercise 3b", CLAIM),
        ("Question 1.1", CLAIM), ("Question 1(ii)", CLAIM), ("Q. 1a", CLAIM),
        ("Part A2", CLAIM), (CLAIM, "(False)"), ("(False)", CLAIM),
        ("False - see chapter 2", CLAIM), ("F: see chapter 2", CLAIM),
        ("QII", CLAIM), ("QIV", CLAIM), ("ExIV", CLAIM), ("QII(a)", CLAIM),
        ("Invalid - see chapter 2", CLAIM), ("Invalid because of 2", CLAIM),
    ])
    def test_a_statement_is_not_taken_from_its_verdict(self, cells):
        """Apart from the cell that says it is false, it reads as a fact."""
        assert build_summary([("quiz.docx", self.CLAIM)])["bullets"] == [self.CLAIM]
        body = _table([_cell(cell) for cell in cells], [_cell("5"), _cell("7")])
        assert _lines(body)[0] == f"| {' | '.join(cells)} |"
        answer = build_summary([("quiz.docx", "\n".join(_lines(body)))])
        assert not any("Demand" in bullet for bullet in answer["bullets"])

    def test_nor_when_there_is_more_to_the_statement(self):
        """Long as it is, a row with a verdict in it is no page layout."""
        body = _table([_cell(self.CLAIM, "Explain in your own words."),
                       _cell("False.")])
        [row] = _lines(body)
        assert row.startswith("| Demand") and row.endswith("words. | False. |")
        answer = build_summary([("quiz.docx", row)])
        assert not any("Demand" in bullet for bullet in answer["bullets"])

    @pytest.mark.parametrize("verdict", [
        ("False", "Demand usually falls as the price rises."),
        ("False. Demand usually falls as the price rises.",),
        ("False - see chapter 2",), ("F - see chapter 2",), ("F: see chapter 2",),
        ("False because prices matter.",), ("F because prices matter",),
        ("False", "see chapter 2"), ("F", "See chapter 2"), ("Invalid", "Page 3"),
        ("False\nSee chapter 2.",), ("False\tSee chapter 2.",),
        ("F (see chapter 2)",), ("F. See chapter 2.",),
    ])
    def test_nor_when_the_verdict_says_why(self, verdict):
        body = _table([_cell(self.CLAIM, "Explain in your own words."),
                       _cell(*verdict)])
        [row] = _lines(body)
        assert row.startswith("| Demand always")
        assert f"| {' '.join(verdict[0].split())}" in row
        answer = build_summary([("quiz.docx", row)])
        assert not any("always" in bullet for bullet in answer["bullets"])

    @pytest.mark.parametrize("cell", [
        "No Country for Old Men " + "is a film. " * 20_000 + "and",
        "False " + "." * 200_000 + "x", "1" + "!" * 200_000 + "ab",
        "F. " + "Scott " * 40_000, "ACGT" * 50_000,
    ], ids=["a passage", "dots", "marks", "a name", "letters"])
    def test_a_long_cell_is_soon_told_from_a_verdict(self, cell):
        """On either side: beside a term it is looked at as its meaning."""
        cell = cell.strip()
        started = time.perf_counter()
        _lines(_table([_cell(cell), _cell("5")]), aggressive=True)
        _lines(_table([_cell("Elasticity"), _cell(cell)]), aggressive=True)
        assert time.perf_counter() - started < 5

    @pytest.mark.parametrize("term", [
        "Option", "MC", "Part-time work", "Civil law", "QA", "QE",
        "Right-wing parties", "Correct price", "Correct-price policies",
        "False positive", "True Value", "No Free Lunch theorem", "F. Fitzgerald",
        "T-bill", "Exit option", "QI", "False Positive Rate.", "T Cell Receptor.",
        "No Free Lunch theorem.", "F (force)", "Valid argument", "IQ", "IVF", "VC",
        "I/O", "IT",
    ])
    def test_a_term_that_looks_a_little_like_a_number_is_one(self, term):
        meaning = "The right to buy or sell something at a price agreed on today."
        body = _table([_cell(term), _cell(meaning)])
        assert _lines(body, aggressive=True) == [f"{term}: {meaning}"]

    def test_bars_around_one_thing_are_no_row(self):
        assert clean_text("| x + y |", aggressive=True) == "| x + y |"

    def test_a_line_of_nothing_but_bars_is_soon_read(self):
        """As a wide table is in a file of plain text, or half of one."""
        line = "| " * 30_000 + "x"
        started = time.perf_counter()
        assert clean_text(line) == line
        assert time.perf_counter() - started < 5

    def test_a_slides_table_is_read_the_same_way(self):
        def cell(text, props=""):
            run = f"<a:r><a:t>{text}</a:t></a:r>" if text else ""
            return f"<a:tc {props}><a:txBody><a:p>{run}</a:p></a:txBody></a:tc>"

        rows = "".join(f"<a:tr>{''.join(row)}</a:tr>" for row in (
            [cell("Item"), cell("2023"), cell("2024")],
            [cell("Sales"), cell(""), cell("100")],
        ))
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as zf:
            zf.writestr("ppt/slides/slide1.xml", (
                '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/'
                '2006/main" xmlns:p="http://schemas.openxmlformats.org/'
                'presentationml/2006/main"><p:graphicFrame>'
                f"<a:tbl>{rows}</a:tbl></p:graphicFrame></p:sld>"
            ))
        assert extract_file_text(out.getvalue(), "deck.pptx", clean=True) == (
            "| Item | 2023 | 2024 |\n| Sales |  | 100 |"
        )


class TestPdfPageCap:
    def test_pdf_extraction_stops_at_max_pages(self):
        _needs_pymupdf()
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
        data = b"Important content line here.\nPage 4\n42\nAnother good line here."
        result = extract_file_text(data, "notes.txt", clean=True)
        assert result == (
            "Important content line here.\n42\nAnother good line here."
        )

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
            "Lecture 3: Markets\nSupply creates its own demand.",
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
        _needs_pymupdf()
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
        _needs_pymupdf()
        from worsaga.demo import _render_pdf
        from worsaga.extraction import MAX_PDF_PAGES

        pages = [[f"page-{i}"] for i in range(MAX_PDF_PAGES + 5)]
        result = extract_file_structured(_render_pdf(pages), "big.pdf")
        assert len(result["pages"]) == MAX_PDF_PAGES
        assert any("first" in w and str(MAX_PDF_PAGES) in w
                   for w in result["warnings"])

    def test_invalid_pdf_warns(self):
        _needs_pymupdf()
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
        assert joined.count(header) == 1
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


# ── Running headers, footers and page numbers ───────────────────


def _cleaned_deck(slides: list[list[str]]) -> list[str]:
    result = extract_file_structured(
        _make_pptx(slides), "deck.pptx", clean=True,
    )
    return [page["text"] for page in result["pages"]]


class TestRunningLines:
    def test_header_footer_and_page_number_go_after_the_first_page(self):
        slides = [
            ["Market structures", f"Point {word}", "Example University", str(n)]
            for n, word in enumerate(("one", "two", "three", "four"), 1)
        ]
        assert _cleaned_deck(slides) == [
            "Market structures\nPoint one\nExample University",
            "Point two", "Point three", "Point four",
        ]

    def test_page_numbers_may_start_anywhere_and_give_a_total(self):
        slides = [
            ["Title slide"],
            ["Demand curve", "15 / 40"],
            ["Supply curve", "16 / 40"],
            ["Equilibrium", "17 / 40"],
        ]
        assert _cleaned_deck(slides) == [
            "Title slide", "Demand curve", "Supply curve", "Equilibrium",
        ]

    def test_a_label_under_a_page_s_own_heading_stays_on_every_page(self):
        slides = [
            [f"Segment {letter}", "Revenue", figure, "Total assets", "900"]
            for letter, figure in (("A", "10"), ("B", "25"), ("C", "31"))
        ]
        assert _cleaned_deck(slides) == ["\n".join(slide) for slide in slides]

    @pytest.mark.parametrize("prefix", ["", "Answer: ", "The correct answer is "])
    def test_an_answer_at_the_foot_of_every_page_stays(self, prefix):
        slides = [
            [f"Statement {letter}", f"{prefix}{answer}"]
            for letter, answer in zip(
                "abcde", ("True", "False", "True", "True", "True"),
            )
        ]
        assert _cleaned_deck(slides) == ["\n".join(slide) for slide in slides]

    @pytest.mark.parametrize("foot", ["", "{}", "Page {}", "{}/3", "{} of 3"])
    @pytest.mark.parametrize("answer", ["{}/4", "{}/10", "{}/100", "{}"])
    def test_answers_that_count_up_with_the_pages_stay(self, foot, answer):
        if not foot and answer == "{}":
            pytest.skip("nothing tells these from page numbers")
        slides = [
            [f"Q{letter}", answer.format(n)] for n, letter in enumerate("abc", 1)
        ]
        numbered = [
            slide + ([foot.format(n)] if foot else [])
            for n, slide in enumerate(slides, 1)
        ]
        assert _cleaned_deck(numbered) == ["\n".join(slide) for slide in slides]

    def test_a_figure_in_a_column_is_not_a_page_number(self):
        pages = [f"Division {n}\n\t{at}\t" for at, n in enumerate("ABC", 1)]
        assert _without_running_lines(pages) == pages

    def test_the_same_answer_on_every_page_stays(self):
        slides = [
            [f"Question {letter}", "The correct answer is True"] for letter in "abc"
        ]
        assert _cleaned_deck(slides) == ["\n".join(slide) for slide in slides]

    def test_a_table_row_the_same_on_every_page_stays(self):
        for row in ("Net operating income\t500", "| Net operating income | 500 |"):
            for pages in (
                [f"Division {n}\n{row}" for n in "ABC"],
                [f"{row}\nDivision {n}" for n in "ABC"],
            ):
                assert _without_running_lines(pages) == pages

    def test_a_small_deck_s_page_count_goes(self):
        slides = [[f"Point {at}", f"{n}/3"] for n, at in enumerate("abc", 1)]
        assert _cleaned_deck(slides) == ["Point a", "Point b", "Point c"]

    def test_a_short_line_the_same_on_every_page_stays(self):
        slides = [[f"Question {letter}", "Not given"] for letter in "abcd"]
        assert _cleaned_deck(slides) == ["\n".join(slide) for slide in slides]

    def test_an_abbreviated_page_number_goes_from_the_foot(self):
        slides = [[f"Point {letter}", f"p. {n}"] for n, letter in enumerate("abc", 7)]
        assert _cleaned_deck(slides) == ["Point a", "Point b", "Point c"]

    def test_a_unit_or_a_year_at_the_head_of_every_page_stays(self):
        slides = [["2024", "$m", f"Division {n}", "15"] for n in "ABC"]
        assert _cleaned_deck(slides) == ["\n".join(slide) for slide in slides]

    @pytest.mark.parametrize("feet", [
        ("01/2025", "02/2025", "03/2025"), ("1848", "1849", "1850"),
        ("4/3", "5/3", "6/3"),
    ])
    def test_a_date_or_a_fraction_at_the_foot_is_not_a_page_number(self, feet):
        slides = [[f"Point {at}", foot] for at, foot in zip("abc", feet)]
        assert _cleaned_deck(slides) == ["\n".join(slide) for slide in slides]

    def test_a_page_number_in_capitals_goes(self):
        slides = [[f"Point {at}", f"{n} OF 3"] for n, at in enumerate("abc", 1)]
        assert _cleaned_deck(slides) == ["Point a", "Point b", "Point c"]

    def test_the_years_of_a_timeline_are_not_page_numbers(self):
        slides = [[f"Event {n}", str(2018 + n)] for n in range(4)]
        assert _cleaned_deck(slides) == ["\n".join(slide) for slide in slides]

    def test_the_number_of_a_question_at_the_head_of_a_page_stays(self):
        slides = [
            [str(n), "Example examination", f"Explain model {name}."]
            for n, name in enumerate(("one", "two", "three"), 1)
        ]
        assert _cleaned_deck(slides) == [
            "1\nExample examination\nExplain model one.",
            "2\nExplain model two.",
            "3\nExplain model three.",
        ]

    def test_figures_that_do_not_count_with_the_pages_stay(self):
        slides = [["Sales", "7"], ["Costs", "9"], ["Profit", "4"]]
        assert _cleaned_deck(slides) == ["Sales\n7", "Costs\n9", "Profit\n4"]

    def test_two_pages_agreeing_is_not_enough(self):
        slides = [["Worked example", "First part"], ["Worked example", "1"]]
        assert _cleaned_deck(slides) == ["\n".join(slide) for slide in slides]

    def test_a_title_on_less_than_half_the_pages_stays(self):
        slides = [["Worked example", f"Step {n}"] for n in "abc"] + [
            [f"Slide {n}", f"Text {n}"] for n in "defg"
        ]
        assert _cleaned_deck(slides) == ["\n".join(slide) for slide in slides]

    def test_the_note_under_a_table_keeps_its_star_in_markdown(self):
        result = extract_file_structured(
            b"Table 4\n1,250\n*p < 0.05", "notes.txt", clean=True,
        )
        assert result["pages"][0]["markdown"] == "## Table 4\n1,250\n*p < 0.05"

    def test_a_figure_is_not_made_a_heading(self):
        result = extract_file_structured(b"1,250\nRevenue", "notes.txt")
        assert result["pages"][0]["markdown"] == "1,250\nRevenue"
