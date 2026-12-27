"""Remove what a terminal would obey from text somebody else wrote.

A course page, a file name, a forum post and the inside of a PDF are all
text Worsaga did not write. It is later printed to a terminal, handed to
an agent host and written into Markdown files, and none of those should
have to trust it. A terminal in particular obeys what it is sent: an
escape sequence can recolour or clear the screen, retitle the window, hide
what came before it, or attach a link to text that names a different
destination.

This module imports nothing else from Worsaga, on purpose: the record
factories, the extractor, the stores and the output boundary all need it,
and none of them should have to import another to get it.
"""

from __future__ import annotations

import html
import re

__all__ = [
    "MAX_STRING_PAYLOAD",
    "cut_point",
    "cut_text",
    "encodable_text",
    "split_unfinished",
    "strip_control_sequences",
    "unescape",
]

#: The longest payload a string sequence (OSC, DCS, SOS, PM, APC) may
#: carry and still be removed as one piece. See
#: :func:`strip_control_sequences` for what happens past it, and why there
#: is a bound at all.
MAX_STRING_PAYLOAD = 2048

#: A character given by its number, up to where that is larger than any.
_NUMBERED_RE = re.compile(r"&#0*([0-9]{1,8})[0-9]*")


def unescape(text: str) -> str:
    """Return *text* with ``&amp;`` and the like as what they stand for.

    :func:`html.unescape`, which fails over a number of several thousand
    digits, zeros in front of it included.
    """
    return html.unescape(_NUMBERED_RE.sub(r"&#\1", text))


# One search decides whether a text needs any work at all. Almost none
# does, and this runs over whole documents, so the common case is a single
# scan that allocates nothing. Every character the two patterns below act
# on is in this class (ESC is a C0 control, so every sequence is found
# through its first character; carriage returns are dealt with before the
# search, by plain replacement).
_SUSPECT_RE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u206f\ufeff"
    r"\U000e0000-\U000e007f]"
)

# The three subdivision flags Unicode lists as emoji: a black flag, the
# tag characters for "gbeng", "gbsct" or "gbwls", and a cancel tag. They
# are the one well-formed use of tag characters. Any other run of tag
# characters after a black flag has no glyph anywhere, so it is not a flag
# that would be lost but a place to hide text, and it is removed like tag
# characters anywhere else.
_FLAG = (
    r"\U0001f3f4\U000e0067\U000e0062"
    r"(?:\U000e0065\U000e006e\U000e0067"
    r"|\U000e0073\U000e0063\U000e0074"
    r"|\U000e0077\U000e006c\U000e0073)"
    r"\U000e007f"
)

# What opens a string sequence, in both spellings, and what its payload
# may hold. The payload stops at anything that ends a sequence, at the
# end of the line - every character that :data:`_LINE_BREAK_RE` below
# turns into one, not only the newline - and, which is what keeps the
# whole pattern linear, at anything that could *start* one, the eight-bit
# CSI included. A failed match therefore never reads past the next
# introducer, so no character is read twice however densely introducers
# are packed, and an unterminated introducer cannot swallow the text
# between it and some later, unrelated terminator.
_STRING_START = r"(?:\x1b[\]PX^_]|[\x90\x98\x9d-\x9f])"
_STRING_PAYLOAD = (
    r"[^\x07\x1b\x90\x98\x9b-\x9f\n\x0b\x0c\x1c-\x1f\x85\u2028\u2029]{0,%d}"
    % MAX_STRING_PAYLOAD
)

# What is removed outright. The alternatives are tried in this order at
# each position, so a whole sequence goes before its introducer can be
# taken for a stray control character.
_REMOVE_RE = re.compile(
    # Kept: the group is put back by the substitution.
    "(" + _FLAG + ")"
    # String sequences with their payload, when a terminator (BEL or ST)
    # closes them. An unterminated one loses only its introducer, below.
    "|" + _STRING_START + _STRING_PAYLOAD + r"(?:\x07|\x1b\\|\x9c)"
    # CSI: parameter bytes, intermediate bytes, one final byte.
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    # Every other escape sequence: ESC, intermediates, a final byte. This
    # is also the two-character spelling of a C1 control (ESC @ to ESC _).
    r"|\x1b[ -/]*[0-~]"
    # What is left one character at a time: C0 controls other than tab and
    # newline, DEL, C1 controls, the bidirectional embedding, override and
    # isolate characters, the deprecated format characters next to them,
    # the byte-order mark, and tag characters.
    r"|[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f\u202a-\u202e\u2066-\u206f\ufeff"
    r"\U000e0000-\U000e007f]"
)

# What becomes a newline instead: the controls and separators that mean
# "next line" (vertical tab, form feed, the four information separators,
# NEL, LINE SEPARATOR, PARAGRAPH SEPARATOR), so the words either side of
# one do not run together.
_LINE_BREAK_RE = re.compile(r"[\x0b\x0c\x1c-\x1f\x85\u2028\u2029]")


def strip_control_sequences(text: str) -> str:
    """Return *text* with nothing in it that a terminal would obey.

    Removed: ANSI escape sequences (CSI, OSC and the other string
    sequences with their payloads, and every remaining ``ESC`` form), the
    C0 and C1 control characters - C1 both as single code points and as
    ``ESC`` plus a letter - and DEL. Tab and newline are left as they are.
    The other line-breaking controls become a newline, and so does every
    carriage return: ``CRLF`` becomes one newline and a carriage return on
    its own becomes one too. On a terminal a bare carriage return sends
    the cursor back to the start of the line for the next text to
    overwrite what was just shown, and keeping the ``CRLF`` pair bought
    nothing while leaving a bare one behind wherever a later cut fell
    between its halves.

    A string sequence is removed whole when its terminator arrives within
    :data:`MAX_STRING_PAYLOAD` characters, on the same line, before
    anything that starts another sequence. Otherwise it is treated as
    unterminated: its introducer goes (and its terminator, when one turns
    up later), and the payload stays behind as the ordinary, inert text it
    then is. The bound is deliberate. A stray C1 character in mis-decoded
    text is far more common than a real sequence that long, and it should
    cost that one character rather than everything up to the next
    character that happens to be a terminator.

    Also removed are the invisible characters that make text *display*
    differently from how it is stored:

    - the bidirectional embedding, override and isolate characters
      (U+202A-U+202E, U+2066-U+2069), and the deprecated format characters
      beside them (U+206A-U+206F). They are how ``exe.txt`` is made to
      read as ``txt.exe`` and how a line is made to show one thing and
      contain another. Ordinary right-to-left text does not need them: the
      bidirectional algorithm orders Arabic and Hebrew on its own, and the
      directional *marks* (U+200E, U+200F, U+061C), which can nudge a
      neighbouring punctuation mark but cannot reorder a run, are kept.
    - tag characters (U+E0000-U+E007F), which render as nothing and can
      spell out text a person never sees but a language model reads -
      except in the flags of England, Scotland and Wales, the only tag
      sequences that are emoji.
    - the byte-order mark, which has no meaning inside a text.

    The zero-width joiner and non-joiner are deliberately **kept**: emoji
    sequences are built with the first, and Persian and several Indic
    scripts are misspelt without them. So are the zero-width space, the
    word joiner and the soft hyphen, which affect where a line may break
    and nothing else, along with combining marks and variation selectors.

    Text that needs no change is returned as the same object after one
    scan, which is what makes this affordable over a whole document. The
    work is linear in the length of the text whatever it contains.
    """
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    if _SUSPECT_RE.search(text) is None:
        return text
    return _LINE_BREAK_RE.sub("\n", _REMOVE_RE.sub(r"\1", text))


def cut_text(text: str, limit: int) -> str:
    """Return at most *limit* characters of stripped *text*.

    A plain slice can end in the middle of a flag, leaving the black flag
    followed by tag characters with nothing to close them - exactly the
    invisible text :func:`strip_control_sequences` removes. The cut here
    backs up over them, so what is left is a plain black flag. Nothing
    else that survives stripping is more than one character long in a way
    a cut could turn into something a terminal obeys.
    """
    end = cut_point(text, limit)
    return text if end == len(text) else text[:end]


def cut_point(text: str, limit: int) -> int:
    """Return where :func:`cut_text` cuts *text*, without cutting it.

    For a caller that has more to check before it cuts, so that working
    out the place costs nothing but the characters it looks at.
    """
    if limit <= 0:
        return 0
    if len(text) <= limit:
        return len(text)
    end = limit
    # A cancel tag (U+E007F) closes a flag, so a piece ending in one is
    # whole; any other trailing tag character is the front of a cut flag.
    while end and 0xE0000 <= ord(text[end - 1]) < 0xE007F:
        end -= 1
    return end


def encodable_text(text: str) -> str:
    """Return *text* in a form that can be written as UTF-8.

    Unchanged unless it holds a lone surrogate, which JSON decodes without
    complaint and UTF-8 cannot encode. The surrogate is escaped rather
    than dropped, the same way the stores keep such text: what is written
    still says which character was there.
    """
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-8", "backslashreplace").decode("utf-8")
    return text


# The front of a sequence that has not finished arriving, anchored at the
# end of what has been written so far: a string sequence still waiting for
# its terminator (possibly holding the ESC of an ``ESC \`` terminator), a
# CSI sequence without its final byte, a bare ESC with or without
# intermediates, the front of a flag, or a carriage return whose newline
# may be in the next write.
_UNFINISHED_RE = re.compile(
    "(?:" + _STRING_START + _STRING_PAYLOAD + r"\x1b?"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*"
    r"|\x1b[ -/]*"
    r"|\U0001f3f4[\U000e0061-\U000e007a]{0,5}"
    r"|\r"
    r")\Z"
)

# Nothing longer than this can be waiting: a two-character introducer, a
# full payload and half a terminator. CSI parameters have no bound of
# their own, so a longer run of them is simply stripped as it stands.
_UNFINISHED_WINDOW = MAX_STRING_PAYLOAD + 8


def split_unfinished(text: str) -> tuple[str, str]:
    """Split *text* into what is complete and an unfinished sequence's front.

    For text that arrives in pieces. ``print`` and every formatter that
    streams its parts can split a string anywhere, so a sequence may begin
    in one write and end in the next. Stripping each write on its own
    never lets a control character through - every one of them is removed
    wherever it stands - but it would leave the sequence's parameters
    behind as visible litter and turn a ``CRLF`` split across two writes
    into two line breaks. A caller holds the second part back, unstripped,
    and puts it in front of whatever is written next.

    The second part is empty unless *text* ends inside a sequence, and is
    never longer than a sequence may be (:data:`MAX_STRING_PAYLOAD` and a
    few characters), so a stream that never finishes one does not make its
    caller accumulate it.
    """
    unfinished = _UNFINISHED_RE.search(text[-_UNFINISHED_WINDOW:])
    if unfinished is None:
        return text, ""
    cut = len(text) - len(unfinished.group())
    return text[:cut], text[cut:]
