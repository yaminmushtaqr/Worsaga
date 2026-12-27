"""Text extraction from course material files and HTML stripping.


Supports PDF, PPTX, DOCX, and TXT. All operations work on in-memory
bytes — no temp files, no disk writes.

PDF extraction requires PyMuPDF (``pip install pymupdf``). PPTX and
DOCX are parsed via the stdlib ``zipfile`` + ``xml.etree`` — no
third-party dependency needed.

All functions are read-only. Nothing is written to Moodle or disk.
"""

from __future__ import annotations

import html as _html_mod
import io
import re
import unicodedata
import zipfile
from pathlib import PurePosixPath
from types import ModuleType
from xml.etree import ElementTree as ET

# Re-exported: this is where the stripper lived first, and callers import
# it from here.
from worsaga.controls import strip_control_sequences
from worsaga.redact import (
    DISCARDED_STREAM,
    cut_to_leave,
    discarding_prints,
    fit_to_leave,
)


# ── Constants ────────────────────────────────────────────────────

MAX_TEXT_PER_FILE = 120_000  # max chars returned per file
MAX_PDF_PAGES = 150  # pages beyond this are not extracted

#: Which reading of a file this is. Raised when the same bytes come to give
#: different text in a way worth fetching an indexed file again for. 2: the
#: cleaning stopped removing figures, short words, table rows and repeated
#: lines, and Word's tabs, minus signs and equations are read. Not raised
#: for the rows of tables: their words were there before, but for a cell
#: that said only "Confidential" or the like, and a search is not made much
#: better by fetching every Word and PowerPoint file again.
TEXT_VERSION = 2

# Supported extensions in download priority order (lower = preferred).
# Legacy binary formats (.ppt, .doc) have no extractor and are therefore
# not supported — listing them here would let unextractable files consume
# the summary pipeline's download budget.
FILE_PRIORITY: dict[str, int] = {
    ".pdf": 0,
    ".pptx": 1,
    ".docx": 2,
    ".txt": 3,
}

SUPPORTED_EXTENSIONS = frozenset(FILE_PRIORITY)

# ── OOXML archive safety budgets ─────────────────────────────────
#
# PPTX/DOCX are ZIP archives; a small download can decompress into a
# huge XML payload (zip bomb). Parsing is bounded by these budgets and
# aborted with a structured warning when exceeded.

MAX_PPTX_SLIDES = 300
_MAX_ARCHIVE_MEMBERS = 10_000
_MAX_XML_MEMBER_BYTES = 20 * 1024 * 1024
_MAX_TOTAL_XML_BYTES = 100 * 1024 * 1024


class _OoxmlLimitError(Exception):
    """Raised when an OOXML archive exceeds a safety budget."""


def _read_xml_member(zf: zipfile.ZipFile, name: str, state: dict) -> bytes:
    """Read one XML member with per-member and cumulative size caps.

    ``state`` carries the running ``total`` of decompressed bytes for
    the archive. Reads are capped on actual decompressed output, not on
    the (spoofable) sizes declared in the archive directory.
    """
    with zf.open(name) as member:
        data = member.read(_MAX_XML_MEMBER_BYTES + 1)
    if len(data) > _MAX_XML_MEMBER_BYTES:
        raise _OoxmlLimitError(
            "Archive member expands beyond the safety limit; "
            "extraction stopped."
        )
    state["total"] = state.get("total", 0) + len(data)
    if state["total"] > _MAX_TOTAL_XML_BYTES:
        raise _OoxmlLimitError(
            "Archive expands beyond the total safety limit; "
            "extraction stopped."
        )
    return data


# ── HTML stripping ───────────────────────────────────────────────

def strip_html(text: str) -> str:
    """Remove HTML tags and decode entities."""
    # No tag begins after the last ">", and looking for the end of one from
    # every "<" there would take the square of their number.
    tagged, close, rest = text.rpartition(">")
    text = re.sub(r"<[^>]+>", " ", tagged + close) + rest
    text = _html_mod.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


# ── Boilerplate detection ────────────────────────────────────────

#: A line that is nothing but a rule or a row of dots. A few asterisks are
#: not one: in a regression table they are a significance level.
_DECORATION_RE = re.compile(r"[=\-_~#]{3,}|[.\-_=~#\s]{4,}|\*{6,}")

#: The signs a table of effects is filled in with.
_SIGNS = frozenset("+-\u2212\u00b1 ")

#: A bullet glyph a PDF put on a line of its own, its text on the next. A
#: dash is not among them: alone in a table's column it says nil.
_LONE_BULLETS = frozenset("\u2022\u25e6\u25aa\u2023\uf0b7\uf0a7\uf0d8")

#: A line that says only which page this is. Not "p. 45", which is as
#: often where to find something, in a column of a reading list. At the
#: foot of a page that is taken for the page's number if it counts up
#: (:func:`_page_number`).
_PAGE_MARKER_RE = re.compile(
    r"(?:page|slide)\s*\d+(?:\s*(?:of|/)\s*\d+)?", re.IGNORECASE,
)

#: Notices and template prompts, matched as whole lines. A sentence that
#: merely uses one of the words ("Copyright protects expression", "the duty
#: to keep confidential information") is what a course is about, and so is
#: a paragraph, which a Word file gives as one line, that ends in one.
_NOTICE_RE = re.compile(
    r"\u00a9.{0,200}"
    r"|copyright\s*(?:\u00a9|\(c\)|(?:19|20)\d{2}\b).{0,200}"
    r"|.{0,100}\u00a9\s*(?:19|20)\d{2}(?:\s*[-\u2013]\s*\d{2,4})?\.?"
    r"|(?:.{0,100}[.,;:)\d]\s*)?all rights reserved\.?"
    r"|(?:strictly\s+)?(?:private\s+(?:and|&)\s+)?confidential\.?"
    r"|(?:confidential[\s:,.\-\u2013]*)?(?:please\s+)?"
    r"do not (?:copy or )?(?:re)?distribute\.?"
    r"|click (?:icon )?to (?:edit|add)(?: the)?(?: master)?"
    r"(?: (?:sub)?(?:title|text|notes?|pictures?|outline))?"
    r"(?: text)?(?: styles?| format)?\.?"
    r"|insert title(?: here)?"
    r"|\[?placeholder(?: text)?\]?",
    re.IGNORECASE,
)

#: The last slide of a deck.
_CLOSING_RE = re.compile(
    r"any\s+questions?\??|questions?\?|thank\s+you!?|thanks!?|the\s+end|"
    r"q\s*&\s*a|end\s+of\s+(?:lecture|session|slides?)|"
    r"see\s+you\s+next\s+week!?",
    re.IGNORECASE,
)


def _is_a_row(line: str) -> bool:
    """Whether *line* is a table's row as it is written: "| Sales |  | 100 |"."""
    return line.startswith("| ") and line.endswith(" |") and " | " in line[2:-2]


def _says_nothing(line: str) -> bool:
    """Whether a stripped, non-empty *line* carries no content at all."""
    # The cells of a table's row are set apart, and dashes in them say nil.
    cells = "\t" in line or _is_a_row(line)
    if line in _LONE_BULLETS or (
        not cells and _DECORATION_RE.fullmatch(line)
    ):
        return True
    if (
        _PAGE_MARKER_RE.fullmatch(line)
        or _NOTICE_RE.fullmatch(line)
        or _CLOSING_RE.fullmatch(line)
    ):
        return True
    # A run of punctuation long enough to be a mangled glyph run. Shorter
    # ones, and any line with a symbol beyond ASCII in it, may be an
    # operator a PDF put on a line of its own, or a row of ticks.
    return (
        len(line) > 8
        and not cells
        and not any(
            c.isalnum()
            or (ord(c) > 127 and unicodedata.category(c) in ("Sm", "So"))
            for c in line
        )
        and not ("+" in line and _SIGNS.issuperset(line))
    )


def is_boilerplate(line: str, *, aggressive: bool = False) -> bool:
    """Return True if *line* is boilerplate.

    By default only a line that says nothing is flagged: a page marker, a
    copyright or confidentiality notice, a decorative rule, a template
    prompt, the "Any questions?" of a last slide, a run of punctuation.
    Everything else is kept, because it is somebody's course content and
    a reader cannot tell that it is missing. In particular a line of
    figures is kept, and so is a short word, a table row, a year and a
    formula: the default used to drop all of those as noise, which left a
    cash-flow table with its row labels and without its figures.

    With ``aggressive=True`` anything that would make a poor summary
    bullet is flagged as well: figures, short words, table rows, links,
    title-slide lines, headings, captions, sources and references. Only
    the summary-bullet pipeline uses this tier. What it returns is a
    selection, never a document's text.
    """
    line = line.strip()
    if not line or _says_nothing(line):
        return True
    if not aggressive:
        return False
    return _is_poor_bullet(line)


def _is_poor_bullet(line: str) -> bool:
    """Whether a stripped *line* is one a summary should not pick."""
    if len(line) < 3:
        return True
    if line.isdigit():
        return True
    if "\u00a9" in line or "copyright" in line.lower():
        return True
    if re.match(r"^(page|slide|p\.?)\s*\d+$", line, re.IGNORECASE):
        return True
    if re.match(r"^[=\-_*#]{3,}$", line):
        return True
    # Single short word (unless plausible acronym >5 chars)
    if " " not in line and len(line) < 6 and not line.isupper():
        return True
    # Table-like noise
    if line.count("|") >= 3 or line.count("\t") >= 3:
        return True
    if re.match(r"^[\d\s.,/%$\xa3\u20ac\-+]+$", line):
        return True
    # URLs and email addresses
    if re.match(r"^https?://", line):
        return True
    if "@" in line and "." in line and " " not in line:
        return True
    # Decorative lines
    if re.match(r"^[.\-_=*~#\s]{4,}$", line):
        return True
    # Common slide boilerplate
    _boiler_kw = (
        "all rights reserved", "confidential", "do not distribute",
        "click to edit", "insert title", "placeholder",
    )
    if any(kw in line.lower() for kw in _boiler_kw):
        return True

    lower = line.lower().strip()

    # End-of-slide / end-of-deck lines
    if re.match(
        r"^(questions?\??|any\s+questions?\??|thank\s+you!?|thanks!?|"
        r"the\s+end|q\s*&\s*a|end\s+of\s+(lecture|session|slides?)|"
        r"see\s+you\s+next\s+week!?)$",
        lower,
    ):
        return True

    # Professor / speaker name lines (short, starts with title)
    if (
        re.match(r"^(prof\.?|professor|dr\.?|mr\.?|ms\.?|mrs\.?)\s+\w+", lower)
        and len(line) < 50
    ):
        return True

    # Academic term / date header lines
    if re.match(
        r"^(autumn|spring|summer|winter|michaelmas|lent|hilary|trinity)"
        r"\s+(term|semester)",
        lower,
    ):
        return True
    if re.match(r"^(at|wt|st|mt|lt|ht)\s+20\d{2}", lower):
        return True
    # Bare year or term-year lines: "2025", "2025-26", "AT 2025/26"
    if re.match(r"^20\d{2}[\s/\-]*\d{0,2}$", lower):
        return True

    # Course-code-only lines: "ECON101", "ECON101_2526"
    if re.match(r"^[A-Z]{2,5}\d{3,4}[\w]*$", line.strip()) and len(line) < 25:
        return True

    # Department / institution boilerplate
    if re.match(
        r"^(department\s+of|school\s+of|faculty\s+of|institute\s+of)\b",
        lower,
    ):
        return True

    # Schedule/date-time lines: "Thursday, 16th October 12-1.30 pm"
    if re.match(
        r"^(monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
        r"[,\s]+\d{1,2}(st|nd|rd|th)?\s+\w+\s+\d",
        lower,
    ):
        return True

    # Standalone month names (schedule/timeline fragments)
    if re.match(
        r"^(january|february|march|april|may|june|july|august|"
        r"september|october|november|december)\s*:?\s*$",
        lower,
    ):
        return True

    # Assessment / quiz prompt markers.
    if re.match(r'^\(?multiple\s+choice\)?', lower):
        return True

    # Consent / ToS / survey-logistics / platform-admin lines
    if re.search(
        r'\b(?:in accordance with|terms of service|terms and conditions|'
        r'privacy policy|processed in accordance|commercially sensitive)\b',
        lower,
    ):
        return True
    if re.search(r'\bsurvey\b', lower) and re.search(r'\bconsent\b', lower):
        return True

    # Garbled extraction artifacts (very low alphabetic ratio)
    if len(line) > 15:
        alpha_count = sum(1 for c in line if c.isalpha())
        if alpha_count / len(line) < 0.35:
            return True

    # Slide structural elements (headings that are not content)
    if re.match(
        r"^(outline|agenda|overview|contents|today['\u2019]?s?\s+plan|"
        r"learning\s+objectives?|objectives?|goals?\s+for\s+today|"
        r"road\s*map|structure|plan|recap|key\s+takeaways?|"
        r"what\s+we\s+cover(ed)?|in\s+this\s+lecture)[\s:.\-]*$",
        lower,
    ):
        return True

    # Slide / outline week headings: "Week 8: Power...", "Lecture 4 - ..."
    if re.match(
        r'^(week|lecture|seminar|session|topic)\s+\d+\s*[:\-\u2013].{0,80}$',
        lower,
    ):
        return True

    # Attribution lines: "— Author" or "– Source, Year"
    if re.match(r'^[\u2014\u2013\-]\s+[A-Z]', line) and len(line) < 60:
        return True
    # Source/reference citation markers
    if re.match(
        r'^(source|ref|reference|adapted from|based on|cited in)\s*:',
        lower,
    ):
        return True

    # Reading list / reference section headers
    if re.match(
        r'^(required|recommended|further|additional|suggested|key|essential)\s+'
        r'(readings?|references?|texts?|materials?|bibliography|sources?)'
        r'\s*:?\s*$',
        lower,
    ):
        return True

    # Figure/table/chart caption lines
    if re.match(r'^(figure|fig\.?|table|chart|diagram|exhibit)\s+\d', lower):
        return True

    # Standalone numbered citation markers: [1], [2,3]
    if re.match(r'^\[[\d,\s]+\]\s*$', line.strip()):
        return True

    # Academic bibliography/reference entry (APA, Harvard style)
    # "Author, A. B., ... (YYYY). Title..."
    if (re.search(r'[A-Z]\w{1,60},\s+[A-Z]\.', line) and
            re.search(r'\((?:19|20)\d{2}\w?\)', line) and
            len(re.findall(r'\b[A-Z]\.', line)) >= 2):
        return True

    if "pp." in lower and ("edition" in lower or "vol" in lower or "press" in lower):
        return True
    if re.match(r"^\(\d{4}\)\s+[\"'\u201c\u2018]", line):
        return True
    if "doi.org" in lower or "et al." in lower:
        return True

    # Chapter / reading-list citation entries.
    if re.match(r'^\(?(?:19|20)\d{2}\)?\s*[:.\-]?\s*["“]?chapter\s+\d+', lower):
        return True

    return False


#: How a verdict goes on to say why: "- see chapter 2", "because prices matter".
_WHY = r"(?:\s*[:\u2013\u2014].*|\s+-.*|\s+(?:because|since|if|unless)\b.*)"
#: What a table of statements says of each, and perhaps why. Not "Right. Let us
#: begin", "False positive", or "F. Scott Fitzgerald".
_VERDICT_RE = re.compile(
    r"\W*(?:true|false|yes|no|correct|incorrect|wrong|valid|invalid|agree"
    rf"|disagree)(?:\W*|\s*[.,;()!].*|{_WHY})"
    rf"|\W*(?:right|[tfyn])\W*|\W*[tf]{_WHY}",
    re.IGNORECASE,
)
#: One only for the cell beside it: "F (see chapter 2)", "F. See chapter 2."
#: By itself "F (force)" is a term.
_VERDICT_BESIDE_RE = re.compile(r"\W*[tf]\s*[.(].{0,100}", re.IGNORECASE)

_NUMERAL = r"(?:(?=[xvi])x{0,3}(?:ix|iv|v?i{0,3}))"
#: What numbers a statement and names nothing: "2", "(ii)", "Q2", "Statement
#: 1.2", "Option A", "Question 1(b)".
_ENUMERATION_RE = re.compile(
    r"\W*(?:(?:question|statement|option|answer|choice|claim|item|exercise"
    r"|problem|part|example|case|step|number|no|q|ex)\b\W*"
    r"|(?:q|ex)(?=\d|[ivx]{2}))?"
    rf"(?:\d+(?:\.\d+)*\W*(?:[a-z]|{_NUMERAL})?|[a-z]\d{{0,2}}"
    rf"|{_NUMERAL}(?:\s*\([a-z]\))?)\W*",
    re.IGNORECASE,
)


def _is_a_verdict(entry: str) -> bool:
    return _VERDICT_RE.fullmatch(entry) is not None


def _definition(line: str) -> str:
    """Return the row of a glossary as "Term: what it means", else *line*.

    No other row makes a sentence. Its cells apart would: "Demand rises
    with the price" out of a row that ends in "False", or out of a numbered
    list of statements to judge, read as a fact.
    """
    if not _is_a_row(line):
        return line
    entries = line[2:-2].split(" | ")
    if len(entries) != 2:
        return line
    term, meaning = entries
    if (
        len(term) > 40 or len(meaning) <= max(len(term), 20)
        or sum(char.isalpha() for char in term) < 2
        or _is_a_verdict(term) or _ENUMERATION_RE.fullmatch(term)
    ):
        return line
    return f"{term}: {meaning}"


def clean_text(
    text: str,
    *,
    aggressive: bool = False,
    line_frequencies: dict[str, int] | None = None,
) -> str:
    """Remove boilerplate lines and normalize whitespace.

    The default removes only lines that say nothing
    (:func:`is_boilerplate`) and keeps every line of content, however
    often it appears. Pass ``aggressive=True`` for the summary-bullet
    pipeline's selection, which also strips figures, headings, captions
    and references, and every line that repeats.

    Repetition is no evidence on its own. The same figure stands twice in
    many tables, and so does the same row label; both copies used to be
    removed. A running header is told from content by where it sits on the
    page, which one string of text does not show, so it is removed where
    pages are known: :func:`extract_file_structured`.

    ``line_frequencies`` supplies precomputed lowercase-line counts for
    the aggressive tier's repeated-line rule. Per-page callers pass
    document-wide counts here — a header repeated on every slide would
    otherwise appear only once per cleaning call and survive.

    Terminal control sequences and the invisible characters that reorder
    or hide text are removed first (:func:`strip_control_sequences`), so
    no line is judged, counted, or returned with one in it - and with
    credentials redacted on both sides of that, for the reason
    :func:`worsaga.redact.fit_to_leave` gives.
    """
    lines = [_trimmed(line) for line in fit_to_leave(text).split("\n")]
    if aggressive:
        lines = [_definition(line) for line in lines]

    freq: dict[str, int] = {}
    if aggressive:
        if line_frequencies is not None:
            freq = line_frequencies
        else:
            for line in lines:
                if line:
                    freq[line.lower()] = freq.get(line.lower(), 0) + 1

    cleaned: list[str] = []
    for line in lines:
        if not line:
            if cleaned and cleaned[-1] != "":
                cleaned.append("")
            continue
        if is_boilerplate(line, aggressive=aggressive):
            continue
        # Suppress repeated lines: 3+ for any length, 2+ for short
        # lines (< 40 chars) that are almost always slide headers/footers.
        seen = freq.get(line.lower(), 0)
        if seen >= 3 or (seen >= 2 and len(line) < 40):
            continue
        cleaned.append(line)
    return "\n".join(cleaned).strip("\n")


#: How many pages have to agree before a line is taken for a running one.
_RUNNING_MIN_PAGES = 3

#: How many lines deep a page's running header or footer may be.
_RUNNING_MAX_DEPTH = 4

#: How many letters, at least, a running line has. "True" at the foot of
#: every page is five answers and not a footer, and a short footer that is
#: left in does no harm.
_RUNNING_MIN_LETTERS = 12

_ANSWER_RE = re.compile(r"\b(?:answers?|solutions?|correct)\b", re.IGNORECASE)

#: A page number standing alone at the foot of a page: "7", "7 / 40", "p. 7".
_PAGE_NUMBER_RE = re.compile(
    r"(?:pp?\.\s*)?(\d{1,4})(?:\s*(?:/|of)\s*(\d{1,4}))?", re.IGNORECASE,
)


def _page_number(
    line: str, index: int, pages: int,
) -> tuple[int, str] | None:
    """Return what *line* agrees with other pages on if it is a page number.

    That is how far it runs ahead of the page's position, and the total it
    gives, if any. Neither is a year, or anything as large as one: a
    timeline has a page for 1848 and the next for 1849, and one of months
    counts "01/2025", "02/2025". With a stroke it may be a fraction, and
    three answers can be 1/10, 2/10 and 3/10. So the total has to be the
    number the last of the *pages* comes to, or the count be well under
    way at the first, as in a part of a longer deck: "15 / 40".
    """
    match = _PAGE_NUMBER_RE.fullmatch(line)
    if match is None:
        return None
    number, total = int(match.group(1)), int(match.group(2) or 0)
    if not 0 < number < 1000 or total >= 1000 or 0 < total < number:
        return None
    ahead = number - index
    if "/" in line and total != ahead + pages - 1 and ahead < 10:
        return None
    return ahead, match.group(2) or ""


def _without_running_lines(pages: list[str]) -> list[str]:
    """Return *pages* without their running headers, footers, page numbers.

    A line is a running one when more than half of the pages that have any
    text, and at least three, have it in the same place: first or last,
    once the running lines further out are gone. It is kept on the first
    page that has it, so a deck's title is still in its text and a line
    this rule misjudges is still there to read. A single word is never
    one, nor is a line of few letters, so a year, a figure, a unit or an
    answer in the same place on every page stays on every page. Nor is
    one that other pages have with a different last word, which is a form
    filled in: "Correct answer: true", "Correct answer: false". A line
    that calls itself an answer is kept whatever the others say, and so is
    the row of a table.

    A page number is recognised by counting up with the pages, and taken
    out only at the foot, and only one: figures above it that count up as
    well are the page's own, also above a "Page 3". At the head of a page the same thing can be the
    number of a question, so there it stays and only the lines below it
    are looked at.
    """
    split = [
        # With the tabs of a row: a figure in a column is no page number.
        [_trimmed(line) for line in page.split("\n") if line.strip()]
        for page in pages
    ]
    with_text = sum(1 for lines in split if lines)
    needed = max(_RUNNING_MIN_PAGES, with_text // 2 + 1)
    if with_text < needed:
        return pages
    bounds = [[0, len(lines)] for lines in split]
    kept: list[set[int]] = [set() for _ in split]
    for at_foot in (False, True):
        seen: set[str] = set()
        numbered = False
        marked: set[int] = set()
        for _ in range(_RUNNING_MAX_DEPTH):
            words: dict[str, list[int]] = {}
            numbers: dict[tuple[int, str], list[int]] = {}
            for index, (lines, edge) in enumerate(zip(split, bounds)):
                # What the line-by-line cleaning takes out anyway must not
                # stand in front of the running line behind it.
                while edge[0] < edge[1] and _says_nothing(
                    outer := lines[edge[1] - 1 if at_foot else edge[0]]
                ):
                    if _PAGE_MARKER_RE.fullmatch(outer):
                        marked.add(index)
                    edge[1 if at_foot else 0] += -1 if at_foot else 1
                first, last = edge
                if first >= last:
                    continue
                line = lines[last - 1 if at_foot else first]
                number = _page_number(line, index, len(pages))
                if number is not None:
                    if not numbered and index not in marked:
                        numbers.setdefault(number, []).append(index)
                elif (
                    " " in line and "\t" not in line
                    and not _is_a_row(line)
                    and sum(c.isalpha() for c in line) >= _RUNNING_MIN_LETTERS
                    and _ANSWER_RE.search(line) is None
                ):
                    words.setdefault(line.lower(), []).append(index)
            endings: dict[str, int] = {}
            for key in words:
                stem = key.rsplit(None, 1)[0]
                endings[stem] = endings.get(stem, 0) + 1
            running = [
                (key, on) for key, on in words.items()
                if len(on) >= needed and endings[key.rsplit(None, 1)[0]] == 1
            ]
            counted = [on for on in numbers.values() if len(on) >= needed]
            if not running and not counted:
                break
            for key, on in running:
                for index in on:
                    first, last = bounds[index]
                    place = last - 1 if at_foot else first
                    if key not in seen:
                        seen.add(key)
                        kept[index].add(place)
                    bounds[index][1 if at_foot else 0] += -1 if at_foot else 1
            numbered = numbered or bool(counted)
            for on in counted:
                for index in on:
                    if at_foot:
                        bounds[index][1] -= 1
                    else:
                        place = bounds[index][0]
                        kept[index].add(place)
                        bounds[index][0] += 1

    result: list[str] = []
    for page, lines, (first, last), stays in zip(pages, split, bounds, kept):
        if (first, last) == (0, len(lines)):
            result.append(page)
            continue
        # Cut from the page as it stands, so blank lines between
        # paragraphs survive in what is left.
        body: list[str] = []
        place = -1
        for raw_line in page.split("\n"):
            if raw_line.strip():
                place += 1
                if not first <= place < last and place not in stays:
                    continue
            body.append(raw_line)
        result.append("\n".join(body))
    return result


# ── Per-format extractors ────────────────────────────────────────

def _pymupdf() -> ModuleType:
    """Return PyMuPDF, told to print nothing. ImportError without it.

    It prints to stdout, where a command's answer goes, and the MCP
    protocol: a line for each fault in a damaged file, and as it is
    imported, one for some of its own settings and for its old name,
    ``fitz``. Either in front of a JSON document leaves something that is
    not JSON. What is wrong with a file is said by the readers' own
    warnings.

    What it has kept about the last document is cleared, because it
    keeps it for as long as the process runs.
    """
    # Imported with nothing to print to, and it keeps the stdout it was
    # imported with.
    with discarding_prints():
        try:
            import pymupdf  # type: ignore[import-untyped]
        except ImportError:
            # The only name it had before 1.24.3.
            import fitz as pymupdf  # type: ignore[import-untyped,no-redef]
        # Newer versions, imported by something else before.
        for name in ("set_messages", "set_log"):
            send_to = getattr(pymupdf, name, None)
            if send_to is not None:
                send_to(stream=DISCARDED_STREAM)
        pymupdf.TOOLS.mupdf_display_errors(False)
        pymupdf.TOOLS.mupdf_display_warnings(False)
        pymupdf.TOOLS.reset_mupdf_warnings()
    return pymupdf


def extract_pdf_text(data: bytes) -> str:
    """Extract text from PDF bytes using PyMuPDF.

    Returns empty string if PyMuPDF is not installed or extraction fails.
    """
    try:
        pymupdf = _pymupdf()
    except ImportError:
        return ""
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
        pages: list[str] = []
        for page_index, page in enumerate(doc):
            if page_index >= MAX_PDF_PAGES:
                break
            text = page.get_text()
            if text.strip():
                pages.append(text.strip())
        doc.close()
        return "\n\n".join(pages)
    except Exception:
        return ""


_PML_NS = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_DML_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_WML_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_REL_ATTR_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"


_MATH_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
_COMPAT_NS = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"

_PARAGRAPHS = frozenset({f"{_WML_NS}p", f"{_DML_NS}p"})
_TEXT_RUNS = frozenset({f"{_WML_NS}t", f"{_DML_NS}t", f"{_MATH_NS}t"})
_LINE_BREAKS = frozenset({f"{_WML_NS}br", f"{_WML_NS}cr", f"{_DML_NS}br"})

_TABS = frozenset({f"{_WML_NS}tab", f"{_WML_NS}ptab"})
_RUNS = frozenset({f"{_WML_NS}r", f"{_DML_NS}r"})

#: Parts of a paragraph that are not its text: formatting (where a Word
#: ``tab`` is a tab *stop*), what a tracked change deleted or moved away,
#: and the second copy of a text box or equation kept for older readers.
_NOT_TEXT = frozenset({
    f"{_WML_NS}pPr", f"{_WML_NS}rPr", f"{_DML_NS}pPr", f"{_DML_NS}rPr",
    f"{_WML_NS}del", f"{_WML_NS}moveFrom", f"{_COMPAT_NS}Fallback",
})

#: Marks put around parts of a paragraph while it is read, and gone from
#: what is returned (:func:`_settled`). Unicode sets these aside for use
#: inside a program; any in the document itself are dropped.
_OPEN, _SHUT, _FRACTION_END, _RAISED, _LOWERED = (
    "\ufdd0", "\ufdd1", "\ufdd2", "\ufdd3", "\ufdd4",
)
_NO_MARKS = dict.fromkeys(map(ord, "\ufdd0\ufdd1\ufdd2\ufdd3\ufdd4"))
_RAISED_RE = re.compile("\ufdd3([^\ufdd3\ufdd4]*)\ufdd4")
_MARKS_RE = re.compile("[\ufdd0-\ufdd4]+")

#: Raised text that is not a power: "1st", "nth", a trade mark.
_RAISED_WORDS = frozenset({
    "st", "nd", "rd", "th", "er", "\u00e8me", "tm", "sm", "\u2122", "\u00ae",
})

#: What the Symbol font shows for the codes a document gives it, from the
#: space and from code 0xA0. Word's Insert > Symbol writes one of these in
#: an element of its own.
_SYMBOL_FONT = {
    0x20 + at: char for at, char in enumerate(
        " !\u2200#\u2203%&\u220b()\u2217+,\u2212./0123456789:;<=>?"
        "\u2245\u0391\u0392\u03a7\u0394\u0395\u03a6\u0393\u0397\u0399\u03d1"
        "\u039a\u039b\u039c\u039d\u039f\u03a0\u0398\u03a1\u03a3\u03a4\u03a5"
        "\u03c2\u03a9\u039e\u03a8\u0396[\u2234]\u22a5_"
        "\u203e\u03b1\u03b2\u03c7\u03b4\u03b5\u03c6\u03b3\u03b7\u03b9\u03d5"
        "\u03ba\u03bb\u03bc\u03bd\u03bf\u03c0\u03b8\u03c1\u03c3\u03c4\u03c5"
        "\u03d6\u03c9\u03be\u03c8\u03b6{|}\u223c"
    )
} | {
    0xA0 + at: char for at, char in enumerate(
        "\u20ac\u03d2\u2032\u2264\u2044\u221e\u0192\u2663\u2666\u2665\u2660"
        "\u2194\u2190\u2191\u2192\u2193"
        "\u00b0\u00b1\u2033\u2265\u00d7\u221d\u2202\u2022\u00f7\u2260\u2261"
        "\u2248\u2026|\u2014\u21b5"
        "\u2135\u2111\u211c\u2118\u2297\u2295\u2205\u2229\u222a\u2283\u2287"
        "\u2284\u2282\u2286\u2208\u2209"
        "\u2220\u2207\u00ae\u00a9\u2122\u220f\u221a\u22c5\u00ac\u2227\u2228"
        "\u21d4\u21d0\u21d1\u21d2\u21d3"
        "\u25ca\u27e8\u00ae\u00a9\u2122\u2211"
    )
} | {0xF1: "\u27e9", 0xF2: "\u222b"}

#: The signs of the Wingdings font that say something.
_WINGDINGS = {
    0x4A: "\u263a", 0x4C: "\u2639", 0x6C: "\u25cf", 0x6E: "\u25a0",
    0xA7: "\u25aa", 0xA8: "\u25fb", 0xD8: "\u27a2", 0xDF: "\u2190",
    0xE0: "\u2192", 0xE1: "\u2191", 0xE2: "\u2193", 0xE8: "\u2794",
    0xFB: "\u2717", 0xFC: "\u2713", 0xFD: "\u2612", 0xFE: "\u2611",
}

_TABLES = frozenset({f"{_WML_NS}tbl", f"{_DML_NS}tbl"})
_ROWS = frozenset({f"{_WML_NS}tr", f"{_DML_NS}tr"})
_CELLS = frozenset({f"{_WML_NS}tc", f"{_DML_NS}tc"})

#: What one entry of a table holds at most, where it is of more than one
#: paragraph: "2024" over "GBP m". A cell with more in it is a piece of the
#: page, laid out with a table.
_ENTRY_MAX_PARAGRAPHS = 3
_ENTRY_MAX_CHARS = 100

#: And from how long a single paragraph is a passage of text. One in a row
#: explains the entry beside it. Two are columns of a page.
_PASSAGE_CHARS = 200

#: As many columns as Word lets a table have.
_MAX_COLUMNS = 63

#: How deep a paragraph's markup is followed before the rest of it is read
#: as plain runs. Real documents nest a couple of dozen elements.
_MAX_INLINE_DEPTH = 80


def _office_paragraphs(root: ET.Element) -> list[str]:
    """Return the text of each non-empty paragraph under *root*, in order.

    A paragraph inside another one (a text box) is a paragraph of its own
    and not part of the one it is anchored in. A row of a table is one line
    (:func:`_rows`).
    """
    found: list[str] = []
    waiting: list[ET.Element | str] = [root]
    while waiting:
        element = waiting.pop()
        if isinstance(element, str):
            found.append(element)
            continue
        if element.tag in _NOT_TEXT or _is_deleted_cell(element):
            continue
        if element.tag in _TABLES:
            rows = _rows(element)
            if rows is not None:
                waiting.extend(reversed(rows))
                continue
        if element.tag in _PARAGRAPHS:
            text = _settled("".join(_inline(child) for child in element))
            if text:
                found.append(text)
        waiting.extend(reversed(element))
    return found


def _rows(table: ET.Element) -> list[ET.Element | str] | None:
    """Return a table's rows as lines, or None for one that is only layout.

    With each cell a line of its own, one with nothing in it left no trace,
    and the figure after it stood under the heading of another column. So a
    row is written "| Sales |  | 100 |", as Markdown writes one: tabs would
    not do, because one tab in front of words is an indent
    (:func:`_trimmed`).

    A table none of whose rows says two things is a box, or a way to place
    text on the page. So is a row of whole passages, or with a table in it:
    it comes back as the element it is, for its paragraphs to be read.
    """
    rows = [(row, _entries(row)) for row in _parts(table, _ROWS)]
    if not any(entries and len(list(filter(None, entries))) > 1 for _, entries in rows):
        return None
    return [
        row if entries is None else f"| {' | '.join(entries)} |"
        for row, entries in rows if entries is None or any(entries)
    ]


def _parts(element: ET.Element, wanted: frozenset[str]) -> list[ET.Element]:
    """Return the rows of a table, the cells of a row, or a cell's tables.

    In order, through whatever stands around them, a content control for
    one, and not from a table inside a cell. What a tracked change deleted
    is not there.
    """
    found: list[ET.Element] = []
    waiting = list(reversed(element))
    while waiting:
        inner = waiting.pop()
        if inner.tag in _NOT_TEXT or _is_deleted_cell(inner):
            continue
        if inner.tag in wanted:
            found.append(inner)
        elif inner.tag not in _TABLES:
            waiting.extend(reversed(inner))
    return found


def _entries(row: ET.Element) -> list[str] | None:
    """Return what each column of a table's row says, or None for layout.

    A cell that spans columns has its words in the first of them. A row that
    says of something whether it is true is one, however long that is: apart,
    a false statement reads as a fact.
    """
    laid_out = judged = False
    entries = [""] * _columns(row, "trPr", "gridBefore", 0)
    for cell in _parts(row, _CELLS):
        if _parts(cell, _TABLES):
            return None
        said = _office_paragraphs(cell)
        # Nothing but the row itself sets " | " between two words.
        entry = re.sub(r"\s*\|\s*", "|", " ".join(" ".join(said).split()))
        laid_out = laid_out or len(said) > 1 and (
            len(said) > _ENTRY_MAX_PARAGRAPHS or len(entry) > _ENTRY_MAX_CHARS
        )
        # A verdict may have a line of its own, whatever ends that.
        first = re.split(r"[\t\n]", said[0].strip(), maxsplit=1)[0] if said else ""
        judged = judged or any(map(_is_a_verdict, (entry, first))) or (
            _VERDICT_BESIDE_RE.fullmatch(entry) is not None
        )
        entries.append(entry)
        entries.extend([""] * (_columns(cell, "tcPr", "gridSpan", 1) - 1))
    laid_out = laid_out or (
        sum(len(entry) >= _PASSAGE_CHARS for entry in entries) > 1
    )
    return None if laid_out and not judged else entries


def _columns(element: ET.Element, properties: str, name: str, default: int) -> int:
    """Return how many columns a property of a Word row or cell gives."""
    found = element.find(f"{_WML_NS}{properties}/{_WML_NS}{name}")
    given = "" if found is None else found.get(f"{_WML_NS}val") or ""
    if not (given.isascii() and given.isdigit()):
        return default
    return max(default, min(int(given[:4]), _MAX_COLUMNS))


def _is_deleted_cell(element: ET.Element) -> bool:
    """Whether a tracked change deleted this table row or cell.

    Said in its properties, while the text in it is left as it was.
    """
    if element.tag == f"{_WML_NS}tr":
        return element.find(f"{_WML_NS}trPr/{_WML_NS}del") is not None
    if element.tag == f"{_WML_NS}tc":
        return element.find(f"{_WML_NS}tcPr/{_WML_NS}cellDel") is not None
    return False


def _opens_with_a_figure(text: str) -> bool:
    """Whether *text* opens with a figure, behind a sign or currency or not.

    A fraction is one, set as one character or with small digits.
    """
    for char in text[:5]:
        if char.isnumeric():
            return True
        if char.isalnum():
            return False
    return False


def _trimmed(text: str) -> str:
    """Return *text* without the space around it, save for empty columns.

    A tab beside a row set out with tabs, or beside a figure ("5", "5 kg",
    "$5"), is a column with nothing in it. Without it the figure stood
    under the heading of another one. One tab in front of words is an
    indent; more than one, or one behind them as well, is not.
    """
    bare = text.strip()
    if "\t" not in text or not bare:
        return bare
    at = text.index(bare)
    front = text[:at].rpartition("\n")[2].count("\t")
    behind = text[at + len(bare):].partition("\n")[0].count("\t")
    if (
        "\t" in bare or front + behind > 1
        or _opens_with_a_figure(bare)
        or not any(char.isalpha() for char in bare)
    ):
        return "\t" * front + bare + "\t" * behind
    return bare


def _inline(element: ET.Element, depth: int = 0) -> str:
    """Return the text one element of a paragraph puts on the page.

    A tab, a line break and a non-breaking hyphen are elements of their
    own in Word, not characters of a run. Reading only the runs joined the
    columns of a tabbed table into one number and took the minus sign off
    a figure.
    """
    tag = element.tag
    if tag in _TEXT_RUNS:
        return (element.text or "").translate(_NO_MARKS)
    if tag in _LINE_BREAKS:
        return "\n"
    if tag in _TABS:
        return "\t"
    if tag == f"{_WML_NS}noBreakHyphen":
        return "-"
    if tag == f"{_WML_NS}sym":
        return _symbol(element)
    if tag in _NOT_TEXT or tag in _PARAGRAPHS:
        return ""
    if depth >= _MAX_INLINE_DEPTH:
        return _plain_runs(element)
    if str(tag).startswith(_MATH_NS):
        return _equation(element, depth + 1)
    text = "".join(_inline(child, depth + 1) for child in element)
    if text and tag in _RUNS and _is_raised(element):
        return f"{_RAISED}{text.translate(_NO_MARKS)}{_LOWERED}"
    return text


def _plain_runs(element: ET.Element) -> str:
    """Return the runs under *element*, however deep, and only those."""
    found: list[str] = []
    waiting = [element]
    while waiting:
        inner = waiting.pop()
        if inner.tag in _NOT_TEXT or inner.tag in _PARAGRAPHS:
            continue
        if inner.tag in _TEXT_RUNS and inner.text:
            found.append(inner.text.translate(_NO_MARKS))
        waiting.extend(reversed(inner))
    return " ".join(found)


def _is_raised(run: ET.Element) -> bool:
    """Whether a run is formatted as a superscript."""
    word = run.find(f"{_WML_NS}rPr/{_WML_NS}vertAlign")
    if word is not None:
        return word.get(f"{_WML_NS}val") == "superscript"
    slide = run.find(f"{_DML_NS}rPr")
    baseline = "" if slide is None else slide.get("baseline") or ""
    return baseline.rstrip("%").isdecimal() and int(baseline.rstrip("%")) > 0


def _symbol(element: ET.Element) -> str:
    """Return the character a Word symbol element puts on the page.

    One this has no character for is shown as missing: left out, "p > 0.05"
    and "p < 0.05" read the same.
    """
    font = (element.get(f"{_WML_NS}font") or "").strip().lower()
    try:
        code = int(element.get(f"{_WML_NS}char") or "", 16)
    except ValueError:
        return ""
    if 0xF000 <= code <= 0xF0FF or (
        code <= 0xFF and font in ("symbol", "wingdings")
    ):
        shown = {"symbol": _SYMBOL_FONT, "wingdings": _WINGDINGS}.get(font, {})
        return shown.get(code & 0xFF, "\ufffd")
    if not 0x20 <= code <= 0x10FFFF or 0xD800 <= code <= 0xDFFF:
        return ""
    return chr(code).translate(_NO_MARKS)


def _settled(text: str) -> str:
    """Return a paragraph's text with the marks in it acted on.

    A fraction, a power or a root is written between marks, because
    whether it needs setting off depends on what stands beside it. Without
    a space, two times a third read "21/3" and three and a half per cent
    "31/2%". Text only formatted as a superscript gets its "^" here, where
    the runs Word cut it into are whole again: 10, "-" and "6" are 10^-6.
    """
    text = text.replace(_LOWERED + _RAISED, "")

    def raised(match: re.Match[str]) -> str:
        inside = match.group(1)
        power = inside.strip()
        before = text[match.start() - 1:match.start()]
        if (
            not power or power.lower() in _RAISED_WORDS
            or not (before.isalnum() or before in (")", "]", _SHUT))
        ):
            return inside
        after = inside[len(inside.rstrip()):]
        return f"{_OPEN}^{_grouped(power, signed=True)}{_SHUT}{after}"

    text = _RAISED_RE.sub(raised, text)

    def beside(match: re.Match[str]) -> str:
        before = text[match.start() - 1:match.start()]
        after = text[match.end():match.end() + 1]
        if _FRACTION_END in match.group():
            # What follows a fraction reads as more of its lower half.
            apart = after.isalnum() or after in ("(", "\u221a")
        else:
            apart = before.isalnum() and after.isalnum()
        return " " if before and after and apart else ""

    return _trimmed(_MARKS_RE.sub(beside, text))


def _grouped(text: str, *, loose: bool = False, signed: bool = False) -> str:
    """Return part of an equation, in brackets unless it is one thing.

    One thing is a number or a single letter. "1/2x" would be a half of x
    as well as one over 2x. *loose* lets a word through, where what
    follows cannot be taken for a part of it; *signed* a signed number.
    """
    plain = text.translate(_NO_MARKS)
    if not plain or (loose and plain.replace(".", "").isalnum()):
        return plain
    if re.fullmatch(r"[\d.,]+", plain[1:] if signed and plain[0] in "+-\u2212" else plain):
        return plain
    if all(unicodedata.combining(char) for char in plain[1:]):
        return plain
    if plain[0] == "(" and plain[-1] == ")":
        depth = 0
        for at, char in enumerate(plain):
            depth += (char == "(") - (char == ")")
            if not depth:
                if at == len(plain) - 1:
                    return text
                break
    return f"({text})"


def _equation(element: ET.Element, depth: int) -> str:
    """Return one Office Math element written on a line.

    Only the shapes whose meaning is in the layout are spelled out. Run
    together, the numerator and denominator of 100/1.05 read "1001.05".
    What is spelled out is put between marks, for :func:`_settled`.
    """
    def part(name: str) -> str:
        found = element.find(f"{_MATH_NS}{name}")
        return "" if found is None else _inline(found, depth).strip()

    def character(name: str, default: str) -> str:
        found = element.find(f"{_MATH_NS}{shape}Pr/{_MATH_NS}{name}")
        if found is None:
            return default
        return found.get(f"{_MATH_NS}val", default)

    def scripts(lower: str, upper: str) -> str:
        return (
            (f"_{_grouped(lower, loose=True)}" if lower else "")
            + (f"^{_grouped(upper, signed=True)}" if upper else "")
        )

    def marked(text: str, end: str = _SHUT) -> str:
        return f"{_OPEN}{text}{end}"

    shape = element.tag[len(_MATH_NS):]
    if shape.endswith("Pr"):
        return ""
    if shape == "f":
        over = _grouped(part("num"), loose=True)
        if character("type", "") == "noBar":
            # One above the other and no line between: n choose k.
            return marked(f"{over} over {_grouped(part('den'), loose=True)}")
        return marked(f"{over}/{_grouped(part('den'))}", _FRACTION_END)
    if shape in ("sSub", "sSup", "sSubSup"):
        # (2x)^2 is not 2x^2. A word with an index is one name: NPV_t.
        base, lower, upper = part("e"), part("sub"), part("sup")
        name = lower and not upper and base.translate(_NO_MARKS).isalpha()
        return marked(f"{_grouped(base, loose=bool(name))}{scripts(lower, upper)}")
    if shape == "sPre":
        return marked(scripts(part("sub"), part("sup"))) + marked(_grouped(part("e"), loose=True))
    if shape == "rad":
        # Not a 3 in front, which is three times the square root.
        degree = part("deg")
        return marked(
            f"root({degree}, {part('e')})" if degree
            else f"\u221a({part('e')})"
        )
    if shape == "nary":
        sign = character("chr", chr(0x222B))
        return marked(f"{sign}{scripts(part('sub'), part('sup'))} {part('e')}")
    if shape in ("limLow", "limUpp"):
        mark = "_" if shape == "limLow" else "^"
        return marked(f"{part('e')}{mark}{_grouped(part('lim'), loose=True)}")
    if shape == "func":
        return marked(f"{part('fName')} {part('e')}")
    if shape in ("acc", "bar"):
        default = chr(0x0302 if shape == "acc" else 0x0305)
        return f"{part('e')}{character('chr', default)}"
    if shape == "d":
        inside = character("sepChr", "|").join(
            _inline(child, depth).strip()
            for child in element.findall(f"{_MATH_NS}e")
        )
        return f"{character('begChr', '(')}{inside}{character('endChr', ')')}"
    if shape == "m":
        return marked("; ".join(
            ", ".join(
                _inline(cell, depth).strip()
                for cell in row.findall(f"{_MATH_NS}e")
            )
            for row in element.findall(f"{_MATH_NS}mr")
        ))
    if shape == "eqArr":
        return "\n".join(
            _inline(child, depth).strip()
            for child in element.findall(f"{_MATH_NS}e")
        )
    return "".join(_inline(child, depth) for child in element)


def _pptx_slide_sort_key(name: str) -> tuple[int, str]:
    """Sort PowerPoint slide XML paths by slide number."""
    match = re.search(r"/slide(\d+)\.xml$", name)
    if match:
        return (int(match.group(1)), name)
    return (0, name)


def _pptx_slide_order(zf: zipfile.ZipFile, state: dict) -> list[str]:
    """Return slide XML paths in true presentation order.

    Slide order comes from ``presentation.xml``'s ``sldIdLst`` resolved
    through the relationship table — slides can be reordered in an
    editor without renaming their XML parts, so ``slideN.xml`` numbering
    is only a fallback.
    """
    names = set(zf.namelist())
    fallback = sorted(
        (
            n for n in names
            if n.startswith("ppt/slides/slide") and n.endswith(".xml")
        ),
        key=_pptx_slide_sort_key,
    )
    try:
        presentation = ET.fromstring(
            _read_xml_member(zf, "ppt/presentation.xml", state)
        )
        relationships = ET.fromstring(
            _read_xml_member(zf, "ppt/_rels/presentation.xml.rels", state)
        )
    except (KeyError, ET.ParseError, _OoxmlLimitError):
        return fallback

    id_to_target: dict[str, str] = {}
    for relationship in relationships.iter(f"{_PKG_REL_NS}Relationship"):
        target = str(relationship.get("Target") or "")
        normalized = (
            target.lstrip("/") if target.startswith("/")
            else str(PurePosixPath("ppt") / target)
        )
        id_to_target[str(relationship.get("Id") or "")] = normalized

    ordered: list[str] = []
    for slide_id in presentation.iter(f"{_PML_NS}sldId"):
        target = id_to_target.get(str(slide_id.get(f"{_REL_ATTR_NS}id") or ""))
        if target and target in names:
            ordered.append(target)
    return ordered or fallback


def _pptx_structured(data: bytes) -> tuple[list[dict], list[str]]:
    """Extract raw per-slide records from PPTX bytes.

    Every slide produces a page record — image-only and empty slides
    are kept (with their real ``image_count``) so page numbers match
    the deck. Parse failures and safety-budget hits become structured
    warnings, never silent empties.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError, ValueError):
        return [], ["PPTX could not be parsed."]
    warnings: list[str] = []
    pages: list[dict] = []
    with archive as zf:
        if len(zf.namelist()) > _MAX_ARCHIVE_MEMBERS:
            return [], [
                "PPTX archive has too many members to process safely."
            ]
        state: dict = {"total": 0}
        slide_names = _pptx_slide_order(zf, state)
        if len(slide_names) > MAX_PPTX_SLIDES:
            warnings.append(
                f"Only the first {MAX_PPTX_SLIDES} of {len(slide_names)} "
                "slides were extracted."
            )
        for slide_name in slide_names[:MAX_PPTX_SLIDES]:
            try:
                xml_bytes = _read_xml_member(zf, slide_name, state)
            except KeyError:
                pages.append({
                    "text": "", "image_count": 0,
                    "warnings": ["Slide data is missing from the archive."],
                })
                continue
            except _OoxmlLimitError as exc:
                warnings.append(str(exc))
                break
            try:
                root = ET.fromstring(xml_bytes)
            except ET.ParseError:
                pages.append({
                    "text": "", "image_count": 0,
                    "warnings": ["Slide could not be parsed."],
                })
                continue
            paragraphs = _office_paragraphs(root)
            image_count = sum(1 for _ in root.iter(f"{_PML_NS}pic"))
            pages.append({
                "text": "\n".join(paragraphs),
                "image_count": image_count,
                "warnings": [],
            })
    return pages, warnings


def _pptx_slide_texts(data: bytes) -> list[str]:
    """Return per-slide text from PPTX bytes (non-empty slides only)."""
    pages, _ = _pptx_structured(data)
    return [page["text"] for page in pages if page["text"].strip()]


def extract_pptx_text(data: bytes) -> str:
    """Extract text from PPTX bytes via zipfile + slide XML parsing."""
    return "\n\n".join(_pptx_slide_texts(data))


def _docx_structured(data: bytes) -> tuple[list[dict], list[str]]:
    """Extract the document body from DOCX bytes as one page record."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError, ValueError):
        return [], ["DOCX could not be parsed."]
    with archive as zf:
        if len(zf.namelist()) > _MAX_ARCHIVE_MEMBERS:
            return [], [
                "DOCX archive has too many members to process safely."
            ]
        if "word/document.xml" not in zf.namelist():
            return [], ["DOCX has no document body."]
        try:
            xml_bytes = _read_xml_member(zf, "word/document.xml", {"total": 0})
        except _OoxmlLimitError as exc:
            return [], [str(exc)]
        try:
            root = ET.fromstring(xml_bytes)
        except ET.ParseError:
            return [], ["DOCX could not be parsed."]
        text = "\n".join(_office_paragraphs(root))
    if not text:
        return [], []
    return [{"text": text, "image_count": 0, "warnings": []}], []


def extract_docx_text(data: bytes) -> str:
    """Extract text from DOCX bytes via document.xml parsing."""
    pages, _ = _docx_structured(data)
    return pages[0]["text"] if pages else ""


def extract_txt_text(data: bytes) -> str:
    """Decode plain-text bytes to a string."""
    try:
        return data.decode("utf-8", errors="ignore")
    except Exception:
        return ""


# ── Unified router ───────────────────────────────────────────────

_EXTRACTORS: dict[str, callable] = {
    ".pdf": extract_pdf_text,
    ".pptx": extract_pptx_text,
    ".docx": extract_docx_text,
    ".txt": extract_txt_text,
}


def routing_extension(filename: str) -> str:
    """Return the lower-case extension that decides how *filename* is read.

    One rule for every entry point, taken from the name as it is shown
    rather than as it was sent: a name dressed up with a control sequence
    or a direction override (``notes.txt`` followed by a colour reset, or
    an override in front of ``.txt``) is read as the file its visible name
    says it is. The extension is whatever follows the last dot, so a name
    that is nothing but an extension still has one.
    """
    name = PurePosixPath(strip_control_sequences(str(filename))).name
    _stem, dot, extension = name.rpartition(".")
    if not dot or not extension:
        return ""
    return "." + extension.lower()


def extract_file_text(
    data: bytes,
    filename: str,
    *,
    max_chars: int = MAX_TEXT_PER_FILE,
    clean: bool = False,
    aggressive: bool = False,
) -> str:
    """Route to the correct extractor based on file extension.

    Parameters
    ----------
    data : bytes
        Raw file content.
    filename : str
        Used to determine format by extension.
    max_chars : int
        Truncate output to this many characters.
    clean : bool
        If True, run :func:`clean_text` to strip boilerplate. The
        default cleaning removes only lines that say nothing.
    aggressive : bool
        With ``clean=True``, also strip figures, short lines, captions,
        headings, references and repeats (summary-pipeline tier).

    Returns empty string for unsupported formats or extraction failure.
    """
    extractor = _EXTRACTORS.get(routing_extension(filename))
    if extractor is None:
        return ""
    text = extractor(data)
    if not text:
        return ""
    # Not part of boilerplate cleaning, which a caller may switch off:
    # "give me the raw text" asks for the document's words, not for its
    # author's instructions to the reader's terminal. Redacted on both
    # sides of the stripping, and before anything else reads the text
    # (see :func:`worsaga.redact.fit_to_leave`).
    text = fit_to_leave(text)
    if clean:
        text = clean_text(text, aggressive=aggressive)
    # Cut with the helper that redacts the whole text first: a secret cut
    # in half is one nothing further out can recognise.
    return cut_to_leave(text, max_chars) if max_chars else text


# ── Structured per-page extraction ───────────────────────────────
#
# Backend-agnostic page shape: every backend (PyMuPDF today, possibly
# Docling or a vision model later) must produce the same page dicts,
# so callers never depend on the extraction library.

LOW_TEXT_DENSITY_CHARS = 200  # pages with less text than this are flagged

IMAGE_WARNING = (
    "Some pages contain images or diagrams that may not be fully interpreted."
)


def _page_markdown(text: str) -> str:
    """Render extracted page text as light, deterministic Markdown.

    The first short heading-like line becomes an ``##`` heading and
    bullet-marker lines become Markdown list items. Everything else
    passes through unchanged — no structure is invented, and a row set out
    with tabs keeps them, the ones around it included. So does the row of a
    table, which is written as Markdown writes one.
    """
    out: list[str] = []
    seen_content = False
    for raw_line in text.split("\n"):
        line = _trimmed(raw_line)
        if not line:
            out.append("")
            continue
        if "\t" in line or _is_a_row(line):
            seen_content = True
            out.append(line)
            continue
        if (
            not seen_content
            and len(line) <= 80
            and any(c.isalpha() for c in line)
            and not line.endswith((".", ":", ";", ","))
        ):
            out.append(f"## {line}")
            seen_content = True
            continue
        seen_content = True
        # Not an asterisk: "*p < 0.05" is the note under a table, and
        # "* point" is a Markdown list item as it stands.
        bullet = re.match(r"^[•◦▪‣·]\s*(.+)$", line)
        if bullet is None:
            bullet = re.match(r"^[\-–]\s+(.+)$", line)
        if bullet:
            out.append(f"- {bullet.group(1)}")
        else:
            out.append(line)
    return "\n".join(out).strip("\n")


#: What MuPDF says of a page when it leaves something out.
_LEFT_OUT_RE = re.compile(
    r"ignoring rest of page|content stream|non-page object"
    r"|treating as end of file|premature end of data",
    re.IGNORECASE,
)
#: And of one with anything wrong in it: a bad checksum, an operator nobody
#: knows. Many are, with all their text there, so this says something only
#: where there is none.
_PERHAPS_LEFT_OUT_RE = re.compile(r"\berror\b|may not be correct", re.IGNORECASE)
_PAGE_DAMAGED = "The page is damaged, so some of its text may be missing."


def _pdf_structured_pages(data: bytes) -> tuple[list[dict], list[str]]:
    """Extract raw per-page records from PDF bytes via PyMuPDF.

    Returns ``(pages, warnings)`` where each page is an interim dict
    with ``text``, ``image_count``, and ``warnings`` keys.
    """
    try:
        pymupdf = _pymupdf()
    except ImportError:
        return [], ["PDF extraction unavailable: PyMuPDF is not installed."]
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:
        return [], ["PDF could not be parsed."]
    warnings: list[str] = []
    if doc.page_count > MAX_PDF_PAGES:
        warnings.append(
            f"Only the first {MAX_PDF_PAGES} of {doc.page_count} pages "
            "were extracted."
        )
    repaired = bool(getattr(doc, "is_repaired", False))
    if repaired:
        # A file cut short opens, with whatever could be found in it.
        warnings.append(
            "The PDF is damaged and was repaired to be read, so some of its "
            "pages or text may be missing."
        )
    pages: list[dict] = []
    for page_index in range(min(doc.page_count, MAX_PDF_PAGES)):
        pymupdf.TOOLS.reset_mupdf_warnings()
        try:
            page = doc[page_index]
            text = page.get_text()
        except Exception:
            pages.append({
                "text": "",
                "image_count": 0,
                "warnings": ["Text extraction failed for this page."],
            })
            continue
        try:
            image_count = len(page.get_images(full=True))
        except Exception:
            image_count = 0
        said = pymupdf.TOOLS.mupdf_warnings()
        lost = _LEFT_OUT_RE.search(said) or not text.strip() and (
            _PERHAPS_LEFT_OUT_RE.search(said)
            # A scan has no text either, and has its picture.
            or repaired and not image_count
        )
        pages.append({
            "text": text, "image_count": image_count,
            "warnings": [_PAGE_DAMAGED] if lost else [],
        })
    doc.close()
    return pages, warnings


def extract_file_structured(
    data: bytes,
    filename: str,
    *,
    max_chars: int = MAX_TEXT_PER_FILE,
    clean: bool = False,
    aggressive: bool = False,
) -> dict:
    """Extract per-page structured content from a course material file.

    Returns a dict of the shape::

        {
          "filename": "week3-slides.pdf",
          "file_type": "pdf",
          "pages": [
            {
              "page": 1,
              "text": "...",
              "markdown": "...",
              "image_count": 2,
              "has_low_text_density": false,
              "warnings": []
            }
          ],
          "warnings": []
        }

    PDFs produce one entry per page, PPTX one per slide, DOCX/TXT a
    single entry. ``max_chars`` caps the total text across pages;
    cleaning follows the same light default as :func:`extract_file_text`.
    Unsupported formats and extraction failures are reported through
    the top-level ``warnings`` list, never as exceptions.
    """
    # Which extractor reads the file is decided on the name as it was
    # given (routing_extension strips it for that purpose and nothing
    # else). The name is also echoed back and its extension quoted in a
    # warning, and those are made fit to be shown separately: redacted
    # on both sides of the stripping, or an escape in the name could take
    # the first character of a secret and leave the rest where nothing
    # recognises it. A name a listing struck in place, extension kept
    # (``lexer_token=***.txt``), comes through that whole.
    ext = routing_extension(filename)
    shown = fit_to_leave(str(filename))
    shown_ext = ext if ext in _EXTRACTORS else routing_extension(shown)
    result: dict = {
        "filename": shown,
        "file_type": shown_ext.lstrip(".") or "unknown",
        "pages": [],
        "warnings": [],
    }
    if ext not in _EXTRACTORS:
        if shown_ext in {".ppt", ".doc"}:
            result["warnings"].append(
                f"Legacy format {shown_ext} is not supported; "
                f"convert the file to {shown_ext}x."
            )
        else:
            result["warnings"].append(
                f"Unsupported file type: {shown_ext or 'no extension'}."
            )
        return result

    if ext == ".pdf":
        raw_pages, doc_warnings = _pdf_structured_pages(data)
    elif ext == ".pptx":
        raw_pages, doc_warnings = _pptx_structured(data)
    elif ext == ".docx":
        raw_pages, doc_warnings = _docx_structured(data)
    else:
        text = _EXTRACTORS[ext](data)
        raw_pages = (
            [{"text": text, "image_count": 0, "warnings": []}] if text else []
        )
        doc_warnings = []
    result["warnings"].extend(doc_warnings)

    # Before anything else reads the text, and whether or not boilerplate
    # cleaning was asked for: the raw view of a document is still printed
    # to a terminal. Redacted on both sides of the stripping (see
    # :func:`worsaga.redact.fit_to_leave`), and doing it here means the
    # header counts and the budget below are taken over what the reader
    # will see.
    for raw in raw_pages:
        raw["text"] = fit_to_leave(raw["text"])

    # Repeated headers/footers recur across pages, so what repeats has to
    # be judged over the whole document. The default takes a line out only
    # where most pages have it at their head or foot; the aggressive tier
    # takes out whatever repeats, wherever it stands.
    line_frequencies: dict[str, int] | None = None
    if clean and len(raw_pages) > 1:
        if aggressive:
            line_frequencies = {}
            for raw in raw_pages:
                for raw_line in raw["text"].split("\n"):
                    key = _definition(raw_line.strip()).lower()
                    if key:
                        line_frequencies[key] = line_frequencies.get(key, 0) + 1
        else:
            for raw, text in zip(
                raw_pages,
                _without_running_lines([raw["text"] for raw in raw_pages]),
            ):
                raw["text"] = text

    budget = max_chars if max_chars and max_chars > 0 else None
    truncated = False
    for number, raw in enumerate(raw_pages, 1):
        text = raw["text"].strip(" \r\n")
        if clean:
            text = clean_text(
                text, aggressive=aggressive, line_frequencies=line_frequencies,
            )
        if budget is not None:
            if budget <= 0:
                truncated = True
                break
            if len(text) > budget:
                text = cut_to_leave(text, budget)
                truncated = True
            budget -= len(text)
        result["pages"].append({
            "page": number,
            "text": text,
            "markdown": _page_markdown(text),
            "image_count": raw["image_count"],
            "has_low_text_density": len(text) < LOW_TEXT_DENSITY_CHARS,
            "warnings": raw["warnings"],
        })
    if truncated:
        result["warnings"].append(
            f"Output truncated at {max_chars} characters."
        )
    if any(p["image_count"] for p in result["pages"]):
        result["warnings"].append(IMAGE_WARNING)
    return result
