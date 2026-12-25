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
from xml.etree import ElementTree as ET

# Re-exported: this is where the stripper lived first, and callers import
# it from here.
from worsaga.controls import strip_control_sequences
from worsaga.redact import cut_to_leave, fit_to_leave


# ── Constants ────────────────────────────────────────────────────

MAX_TEXT_PER_FILE = 120_000  # max chars returned per file
MAX_PDF_PAGES = 150  # pages beyond this are not extracted

#: Which reading of a file this is. Raised when the same bytes come to give
#: different text in a way worth fetching an indexed file again for. 2: the
#: cleaning stopped removing figures, short words, table rows and repeated
#: lines, and Word's tabs, minus signs and equations are read.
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
    text = re.sub(r"<[^>]+>", " ", text)
    text = _html_mod.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


# ── Boilerplate detection ────────────────────────────────────────

#: A line that is nothing but a rule or a row of dots. Three asterisks are
#: not one: in a regression table they are a significance level.
_DECORATION_RE = re.compile(r"[=\-_~#]{3,}|[.\-_=*~#\s]{4,}")

#: A bullet glyph a PDF put on a line of its own, its text on the next. A
#: dash is not among them: alone in a table's column it says nil.
_LONE_BULLETS = frozenset("\u2022\u25e6\u25aa\u2023\uf0b7\uf0a7\uf0d8")

#: A line that says only which page this is. ``P0`` is a price and ``p``
#: alone is a variable, so the abbreviation needs its full stop.
_PAGE_MARKER_RE = re.compile(
    r"(?:page|slide|p\.)\s*\d+(?:\s*(?:of|/)\s*\d+)?", re.IGNORECASE,
)

#: Notices and template prompts, matched as whole lines. A sentence that
#: merely uses one of the words ("Copyright protects expression", "the duty
#: to keep confidential information") is what a course is about.
_NOTICE_RE = re.compile(
    r"\u00a9.*"
    r"|copyright\s*(?:\u00a9|\(c\)|(?:19|20)\d{2}\b).*"
    r"|.*\u00a9\s*(?:19|20)\d{2}(?:\s*[-\u2013]\s*\d{2,4})?\.?"
    r"|.*\ball rights reserved\.?"
    r"|(?:strictly\s+)?(?:private\s+(?:and|&)\s+)?confidential\.?"
    r"|(?:confidential[\s:,.\-\u2013]*)?(?:please\s+)?"
    r"do not (?:copy or )?(?:re)?distribute\.?"
    r"|click to (?:edit|add)\b.{0,60}"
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


def _says_nothing(line: str) -> bool:
    """Whether a stripped, non-empty *line* carries no content at all."""
    if line in _LONE_BULLETS or _DECORATION_RE.fullmatch(line):
        return True
    if (
        _PAGE_MARKER_RE.fullmatch(line)
        or _NOTICE_RE.fullmatch(line)
        or _CLOSING_RE.fullmatch(line)
    ):
        return True
    # A run of punctuation long enough to be a mangled glyph run. Shorter
    # ones, and any line with a mathematical symbol beyond ASCII in it, may
    # be an operator a PDF put on a line of its own.
    return len(line) > 8 and not any(
        c.isalnum() or (ord(c) > 127 and unicodedata.category(c) == "Sm")
        for c in line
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
    if (re.search(r'[A-Z]\w+,\s+[A-Z]\.', line) and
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
    lines = [line.strip() for line in fit_to_leave(text).split("\n")]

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
    return "\n".join(cleaned).strip()


#: How many pages have to agree before a line is taken for a running one.
_RUNNING_MIN_PAGES = 3

#: How many lines deep a page's running header or footer may be.
_RUNNING_MAX_DEPTH = 4

#: A page number standing alone at the foot of a page: "7", "7 / 40".
_PAGE_NUMBER_RE = re.compile(r"(\d{1,4})(?:\s*(?:/|of)\s*(\d{1,4}))?")


def _page_number(line: str, index: int) -> tuple[int, str] | None:
    """Return what *line* agrees with other pages on if it is a page number.

    That is how far it runs ahead of the page's position, and the total it
    gives, if any. A year is not read as one: a timeline has a page for
    2019 and the next for 2020.
    """
    match = _PAGE_NUMBER_RE.fullmatch(line)
    if match is None or 1900 <= int(match.group(1)) < 2100:
        return None
    return int(match.group(1)) - index, match.group(2) or ""


def _without_running_lines(pages: list[str]) -> list[str]:
    """Return *pages* without their running headers, footers, page numbers.

    A line is a running one when more than half of the pages that have any
    text, and at least three, have it in the same place: first or last,
    once the running lines further out are gone. It is kept on the first
    page that has it, so a deck's title is still in its text and a line
    this rule misjudges is still there to read. A line with fewer than
    four letters in it is never one, so a year, a figure or a unit at the
    head of every page stays on every page.

    A page number is recognised by counting up with the pages, and taken
    out only at the foot. At the head of a page the same thing can be the
    number of a question, so there it stays and only the lines below it
    are looked at.
    """
    split = [
        [line.strip() for line in page.split("\n") if line.strip()]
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
        for _ in range(_RUNNING_MAX_DEPTH):
            words: dict[str, list[int]] = {}
            numbers: dict[tuple[int, str], list[int]] = {}
            for index, (lines, edge) in enumerate(zip(split, bounds)):
                # What the line-by-line cleaning takes out anyway must not
                # stand in front of the running line behind it.
                while edge[0] < edge[1] and _says_nothing(
                    lines[edge[1] - 1 if at_foot else edge[0]]
                ):
                    edge[1 if at_foot else 0] += -1 if at_foot else 1
                first, last = edge
                if first >= last:
                    continue
                line = lines[last - 1 if at_foot else first]
                number = _page_number(line, index)
                if number is not None:
                    numbers.setdefault(number, []).append(index)
                elif sum(c.isalpha() for c in line) >= 4:
                    words.setdefault(line.lower(), []).append(index)
            running = [
                (key, on) for key, on in words.items() if len(on) >= needed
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

def extract_pdf_text(data: bytes) -> str:
    """Extract text from PDF bytes using PyMuPDF (fitz).

    Returns empty string if PyMuPDF is not installed or extraction fails.
    """
    try:
        import fitz  # type: ignore[import-untyped]
    except ImportError:
        return ""
    try:
        doc = fitz.open(stream=data, filetype="pdf")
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

#: Parts of a paragraph that are not its text: formatting (where a Word
#: ``tab`` is a tab *stop*), text a tracked change moved away, and the
#: second copy of a text box or equation kept for older readers.
_NOT_TEXT = frozenset({
    f"{_WML_NS}pPr", f"{_WML_NS}rPr", f"{_DML_NS}pPr", f"{_DML_NS}rPr",
    f"{_WML_NS}moveFrom", f"{_COMPAT_NS}Fallback",
})

#: How deep a paragraph's markup is followed before the rest of it is read
#: as plain runs. Real documents nest a couple of dozen elements.
_MAX_INLINE_DEPTH = 80


def _office_paragraphs(root: ET.Element) -> list[str]:
    """Return the text of each non-empty paragraph under *root*, in order.

    A paragraph inside another one (a text box) is a paragraph of its own
    and not part of the one it is anchored in.
    """
    found: list[str] = []
    waiting = [root]
    while waiting:
        element = waiting.pop()
        if element.tag in _NOT_TEXT:
            continue
        if element.tag in _PARAGRAPHS:
            text = "".join(_inline(child) for child in element).strip()
            if text:
                found.append(text)
        waiting.extend(reversed(element))
    return found


def _inline(element: ET.Element, depth: int = 0) -> str:
    """Return the text one element of a paragraph puts on the page.

    A tab, a line break and a non-breaking hyphen are elements of their
    own in Word, not characters of a run. Reading only the runs joined the
    columns of a tabbed table into one number and took the minus sign off
    a figure.
    """
    tag = element.tag
    if tag in _TEXT_RUNS:
        return element.text or ""
    if tag in _LINE_BREAKS:
        return "\n"
    if tag == f"{_WML_NS}tab":
        return "\t"
    if tag == f"{_WML_NS}noBreakHyphen":
        return "-"
    if tag in _NOT_TEXT or tag in _PARAGRAPHS:
        return ""
    if depth >= _MAX_INLINE_DEPTH:
        return " ".join(
            run.text for run in element.iter()
            if run.tag in _TEXT_RUNS and run.text
        )
    if str(tag).startswith(_MATH_NS):
        return _equation(element, depth + 1)
    return "".join(_inline(child, depth + 1) for child in element)


def _equation(element: ET.Element, depth: int) -> str:
    """Return one Office Math element written on a line.

    Only the shapes whose meaning is in the layout are spelled out. Run
    together, the numerator and denominator of 100/1.05 read "1001.05".
    """
    def part(name: str) -> str:
        found = element.find(f"{_MATH_NS}{name}")
        return "" if found is None else _inline(found, depth).strip()

    def grouped(text: str) -> str:
        plain = text.replace(".", "").replace(",", "")
        return text if not text or plain.isalnum() else f"({text})"

    def character(name: str, default: str) -> str:
        found = element.find(f"{_MATH_NS}{shape}Pr/{_MATH_NS}{name}")
        if found is None:
            return default
        return found.get(f"{_MATH_NS}val") or ""

    def scripts() -> str:
        lower, upper = part("sub"), part("sup")
        return (
            (f"_{grouped(lower)}" if lower else "")
            + (f"^{grouped(upper)}" if upper else "")
        )

    shape = element.tag[len(_MATH_NS):]
    if shape.endswith("Pr"):
        return ""
    if shape == "f":
        return f"{grouped(part('num'))}/{grouped(part('den'))}"
    if shape in ("sSub", "sSup", "sSubSup"):
        return f"{grouped(part('e'))}{scripts()}"
    if shape == "sPre":
        return f"{scripts()}{grouped(part('e'))}"
    if shape == "rad":
        return f"{part('deg')}\u221a({part('e')})"
    if shape == "nary":
        return f"{character('chr', chr(0x222B))}{scripts()} {part('e')}"
    if shape in ("limLow", "limUpp"):
        mark = "_" if shape == "limLow" else "^"
        return f"{part('e')}{mark}{grouped(part('lim'))}"
    if shape == "func":
        return f"{part('fName')} {part('e')}"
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
        return "; ".join(
            ", ".join(
                _inline(cell, depth).strip()
                for cell in row.findall(f"{_MATH_NS}e")
            )
            for row in element.findall(f"{_MATH_NS}mr")
        )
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
    passes through unchanged — no structure is invented.
    """
    out: list[str] = []
    seen_content = False
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            out.append("")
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
    return "\n".join(out).strip()


def _pdf_structured_pages(data: bytes) -> tuple[list[dict], list[str]]:
    """Extract raw per-page records from PDF bytes via PyMuPDF.

    Returns ``(pages, warnings)`` where each page is an interim dict
    with ``text``, ``image_count``, and ``warnings`` keys.
    """
    try:
        import fitz  # type: ignore[import-untyped]
    except ImportError:
        return [], ["PDF extraction unavailable: PyMuPDF is not installed."]
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception:
        return [], ["PDF could not be parsed."]
    warnings: list[str] = []
    if doc.page_count > MAX_PDF_PAGES:
        warnings.append(
            f"Only the first {MAX_PDF_PAGES} of {doc.page_count} pages "
            "were extracted."
        )
    pages: list[dict] = []
    for page_index, page in enumerate(doc):
        if page_index >= MAX_PDF_PAGES:
            break
        try:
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
        pages.append({"text": text, "image_count": image_count, "warnings": []})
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
    # where every page has it at its head or foot; the aggressive tier
    # takes out whatever repeats, wherever it stands.
    line_frequencies: dict[str, int] | None = None
    if clean and len(raw_pages) > 1:
        if aggressive:
            line_frequencies = {}
            for raw in raw_pages:
                for raw_line in raw["text"].split("\n"):
                    key = raw_line.strip().lower()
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
        text = raw["text"].strip()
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
