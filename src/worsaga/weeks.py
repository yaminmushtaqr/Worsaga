"""Which teaching weeks a section's name says it is for.

Moodle has no field for it. A course page is a list of sections with names
a teacher typed, and the week is somewhere in the name: "Week 3: Markets",
"Weeks 3-5", "Lecture 3", "3. Markets", or nowhere at all. Everything that
takes a week (listing, downloading, indexing, summaries, the calendar)
reads the name through this module, so that no two of them disagree about
which section a week is.

The rule is that the name has to give the number *as* a week. The year of
an exam paper or the day of a date is not one, and a section that gives no
week is never offered as somebody's guess at it: its notes would come back
under the heading of a week they are not for.
"""

from __future__ import annotations

import re
from typing import NamedTuple

# Keywords for detecting special week types
READING_WEEK_KW = (
    "reading week", "reading period", "independent study",
    "self-study", "consolidation week",
)
EXAM_KW = ("exam", "examination", "final exam", "assessment period")
REVISION_KW = ("revision", "review week", "recap", "review session")


def _whole_words(keywords: tuple[str, ...]) -> re.Pattern[str]:
    # As words: "Worked examples" is not about an exam.
    return re.compile(
        rf"\b(?:{'|'.join(map(re.escape, keywords))})s?\b", re.IGNORECASE,
    )


_SPECIAL = (
    ("reading", _whole_words(READING_WEEK_KW)),
    ("exam", _whole_words(EXAM_KW)),
    ("revision", _whole_words(REVISION_KW)),
)


def classify_section(name: str) -> str:
    """Return the section type: 'reading', 'exam', 'revision', or 'normal'.

    Based on keyword matching against the section name.
    """
    for kind, words in _SPECIAL:
        if words.search(name):
            return kind
    return "normal"


# ── Numbers, and what joins them ─────────────────────────────────

_WORDS = (
    "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
    "ten", "eleven", "twelve",
)
_ROMAN = (
    "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII",
)
_SPELLED = {
    **{word: n for n, word in enumerate(_WORDS, 1)},
    **{numeral.lower(): n for n, numeral in enumerate(_ROMAN, 1)},
}

#: A number after a label: "3", "03", "three", "III". Numerals only in
#: capitals, and neither those nor words as the start of a longer word.
_NUMBER = (
    r"(?:0*\d{1,2}(?!\w)"
    rf"|(?:{'|'.join(_WORDS)})(?!\w|-(?-i:[a-z]))"
    rf"|(?-i:{'|'.join(sorted(_ROMAN, key=len, reverse=True))})"
    r"(?!\w|-(?-i:[a-z])))"
)

#: What may stand between a label and its number.
_GAP = r"\s*(?:#|no\b\.?|number\b|[:.(\-\u2013\u2014])?\s*"

#: What joins the numbers of a list or the ends of a range. After "Weeks"
#: anything does. After the singular a spaced dash does not, because it is
#: how a title is set off ("Week 3 - 4 theories of the firm"), and a comma
#: only where the list is plainly one ("Week 3, 4 and 5").
_ANY_JOIN = (
    r"(?:\s*(?:[-\u2013\u2014/&+]|,(?:\s*(?:and\b|&))?)\s*"
    r"|\s+(?:to|through|until|till|and)\s+)"
)
_TIGHT_JOIN = r"(?:[-\u2013]|\s*[/&+]\s*|\s+(?:to|through|until|till|and)\s+)"

_RANGE_JOIN_RE = re.compile(
    r"[-\u2013\u2014]|to|through|until|till", re.IGNORECASE,
)

#: A gap that is only punctuation, and lower-case words after the number:
#: "This week: 3 articles" counts articles.
_COUNT_RE = re.compile(r"\s*[:.(\-\u2013\u2014]\s*")


class _Label(NamedTuple):
    score: int
    singular: frozenset[str]
    start: re.Pattern[str]
    onward: re.Pattern[str]
    onward_plural: re.Pattern[str]


def _label(words: str, score: int, *, at_head: bool = False) -> _Label:
    start = r"^\W*" if at_head else r"\b"
    return _Label(
        score,
        frozenset(re.sub(r"\(\?:es\)\?|s\?", "", words).split("|")),
        re.compile(
            rf"{start}(?P<label>{words})(?P<gap>{_GAP})(?P<number>{_NUMBER})",
            re.IGNORECASE,
        ),
        # The label may be said again: "Week 2 and Week 3".
        *(
            re.compile(
                rf"(?P<join>{join})(?P<number>{_NUMBER})"
                rf"|(?P<join2>{_ANY_JOIN})(?:{words}){_GAP}(?P<number2>{_NUMBER})",
                re.IGNORECASE,
            )
            for join in (_TIGHT_JOIN, _ANY_JOIN)
        ),
    )


#: "Week 3", and "W3" where it opens the name.
_WEEK_LABELS = (
    _label(r"weeks?|wks?|reading period", 100),
    _label(r"w", 100, at_head=True),
)

#: The other things a course numbers its sections by.
_OTHER_LABELS = (
    _label(r"lectures?", 95),
    _label(r"seminars?", 90),
    _label(r"sessions?", 85),
    _label(r"class(?:es)?", 80),
    _label(r"topics?", 75),
)

#: What a course divides itself into more coarsely. These count only at
#: the head of a name and only where nothing above does: "Module 1 -
#: Lecture 2" is lecture 2.
_PART_LABELS = (
    _label(r"units?|modules?|chapters?|parts?", 73, at_head=True),
)

_LEADING_SCORE = 70

# ── Dates ────────────────────────────────────────────────────────

_MONTHS = (
    "january|february|march|april|may|june|july|august|september|october|"
    "november|december|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec|"
    r"janvier|f[e\u00e9]vrier|avril|mai|juin|juillet|ao[u\u00fb]t|septembre|"
    r"octobre|novembre|d[e\u00e9]cembre|"
    r"januar|februar|m(?:\u00e4|ae)rz|juni|juli|oktober|dezember|okt|dez|"
    "enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|"
    "noviembre|diciembre|gennaio|febbraio|aprile|maggio|giugno|luglio|"
    "settembre|ottobre|dicembre|januari|februari|maart|mei|augustus"
)

_ORDINAL = r"(?:st|nd|rd|th|er)"

#: A name that opens with a date, which is what Moodle calls the sections
#: of a course laid out by dates: "10 October - 16 October", "10-16 Oct",
#: "10-Oct", "10.10.2025", or with a time, "10:00". After a full stop the month has to be the end
#: of it: "10. Oktober" is a date and "3. August Comte" is a topic.
_DATE_RE = re.compile(
    r"\d{1,2}:\d{2}\b|"
    r"\d{1,2}(?P<by>[./\-])\d{1,2}(?P=by)\d{2,4}\b"
    rf"|\d{{1,2}}{_ORDINAL}?(?:\s+(?:de\s+)?|[\-/])(?:{_MONTHS}|(?-i:mars))\b"
    rf"|\d{{1,2}}(?:{_ORDINAL}|\.)?\s*(?:[-\u2013]|to\b|au\b|bis\b|al?\b)\s*"
    rf"\d{{1,2}}(?:{_ORDINAL}|\.)?\s*(?:de\s+)?(?:{_MONTHS}|(?-i:mars))\b"
    rf"|\d{{1,2}}\.\s*(?:{_MONTHS})\b(?=\.?\s*(?:$|\d|[-\u2013]|bis\b))",
    re.IGNORECASE,
)

#: A section numbered at the head of its name: "7. Topic", "7 - Topic", "7
#: Topic", or "7" and nothing else. With only a space, what follows must
#: not run on from it: "5 things to know before you start" is a count.
_LEADING_NUMBER_RE = re.compile(
    r"0*(\d{1,2})(?!\d)(?:\s*[.\-\u2013\u2014:)]|(?<=0\d)\s|\s+(?![a-z\d\s])|\s*$)"
)


# ── Reading a name ───────────────────────────────────────────────

class SectionWeeks(NamedTuple):
    """What a section's name gives as its week."""

    numbers: frozenset[int]
    #: How plainly it is given; higher is plainer.
    score: int
    #: Whether the name says "week", rather than "lecture" or "topic".
    weekly: bool


#: Three or more after the singular, set out as a list.
_LIST_GOES_ON_RE = re.compile(
    rf"(?:\s*,\s*{_NUMBER})+(?:\s*,?\s*(?:and\b|&)\s*{_NUMBER}|\s*(?=$|[:)|]))",
    re.IGNORECASE,
)

#: Moodle's own limit on a section's name is 255 characters.
_MAX_NAME_CHARS = 500


def _value(text: str) -> int:
    return int(text) if text.isdecimal() else _SPELLED[text.lower()]


def _numbers_after(name: str, label: _Label, found: re.Match[str]) -> list[int]:
    """Return every number the list or range that *found* opens stands for."""
    numbers = [_value(found["number"])]
    onward = label.onward
    if (
        found["label"].lower() not in label.singular
        or _LIST_GOES_ON_RE.match(name, found.end())
    ):
        onward = label.onward_plural
    more = onward.match(name, found.end())
    while more is not None:
        number = _value(more["number"] or more["number2"])
        if _RANGE_JOIN_RE.fullmatch((more["join"] or more["join2"]).strip()):
            numbers.extend(range(numbers[-1] + 1, number))
        numbers.append(number)
        more = onward.match(name, more.end())
    return numbers


def _first_labelled(
    name: str, labels: tuple[_Label, ...],
) -> tuple[_Label, re.Match[str]] | None:
    """Return the label that comes first in *name* with a number after it."""
    best: tuple[_Label, re.Match[str]] | None = None
    for label in labels:
        for found in label.start.finditer(name):
            if _COUNT_RE.fullmatch(found["gap"]) and re.match(
                r"\s+[a-z]", name[found.end():],
            ):
                continue
            if best is None or found.start("label") < best[1].start("label"):
                best = (label, found)
            break
    return best


def section_weeks(name: str) -> SectionWeeks | None:
    """Return the weeks *name* gives, or None if it gives none.

    A name that says "week" is held to it: "Week 3: Topic 2" is for week 3
    and not for week 2. Otherwise the first label with a number counts
    ("Lecture 5 (Topic 2)" is 5), and without one a number at the head of
    the name, unless it is a date or a count.
    """
    name = " ".join(name[:_MAX_NAME_CHARS].split())
    for labels in (_WEEK_LABELS, _OTHER_LABELS, _PART_LABELS):
        given = _first_labelled(name, labels)
        if given is not None:
            label, found = given
            numbers = _numbers_after(name, label, found)
            # One of several is a little less than the only one.
            score = label.score - (2 if len(numbers) > 1 else 0)
            return SectionWeeks(
                frozenset(numbers), score, labels is _WEEK_LABELS,
            )
    leading = _LEADING_NUMBER_RE.match(name)
    if leading is None or _DATE_RE.match(name):
        return None
    return SectionWeeks(
        frozenset({int(leading.group(1))}), _LEADING_SCORE, False,
    )


def names_week(section_name: str, week: int) -> bool:
    """Return True when *section_name* says it is for *week*."""
    weeks = section_weeks(section_name)
    return weeks is not None and week in weeks.numbers


def score_section_match(name: str, week: int) -> tuple[int, str]:
    """Score how well a section name matches the target *week*.

    Returns ``(score, section_type)``.
    ``score > 0`` means a match; higher is better.
    ``section_type`` is one of ``'normal'``, ``'reading'``, ``'exam'``,
    ``'revision'``, or ``'general'``.
    """
    weeks = section_weeks(name)
    kind = classify_section(name)
    matched = weeks is not None and week in weeks.numbers
    if kind != "normal":
        return (50 if matched else 0, kind)
    return (weeks.score, "normal") if matched else (0, "general")


def closeness(name: str, week: int) -> int:
    """Rank a matching name against the others a course has for *week*.

    2 for a section that is that week's own, 1 for one numbered as
    something else, 0 for a special one that merely takes the week in
    ("Revision for the exam: weeks 1-10").
    """
    weeks = section_weeks(name)
    if weeks is None or week not in weeks.numbers:
        return 0
    normal = classify_section(name) == "normal"
    if weeks.weekly and (normal or len(weeks.numbers) == 1):
        return 2
    return 1 if normal else 0


def week_between(names: list[str], week: int) -> int | None:
    """Return the place in *names* of the special week standing for *week*.

    A reading week is often called just that. Between the sections for
    week 5 and week 7 it is week 6, and the order of the course says so.
    Nothing less does: with only one neighbour, or two unnumbered special
    sections side by side, which week it is would be a guess. Only a
    reading or revision week: information about the exam is not a week.
    """
    given = [section_weeks(name) for name in names]
    found: list[int] = []
    before: int | None = None
    for place, name in enumerate(names):
        here = given[place]
        if here is not None:
            before = max(here.numbers)
            continue
        after = next(
            (min(later.numbers) for later in given[place + 1:] if later), None,
        )
        if (
            before == week - 1 and after == week + 1
            and classify_section(name) in ("reading", "revision")
        ):
            found.append(place)
    return found[0] if len(found) == 1 else None
