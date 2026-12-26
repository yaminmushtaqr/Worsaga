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
import unicodedata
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


# ── Months ───────────────────────────────────────────────────────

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

#: One way to read each number, so that a long list of them cannot be read
#: in very many.
_DIGITS = r"(?:0*[1-9]\d?|0+)(?!\w)"

#: A number after a label: "3", "03", "three", "III". Numerals only in
#: capitals, and neither those nor words as the start of a longer word.
#: "This week I will cover" is not week one.
_NUMBER = (
    rf"(?:{_DIGITS}"
    rf"|(?:{'|'.join(_WORDS)})(?!\w|-(?-i:[a-z]))"
    r"|(?!I\s+(?!of\b)(?-i:[a-z]))"
    rf"(?-i:{'|'.join(sorted(_ROMAN, key=len, reverse=True))})"
    r"(?!\w|-(?-i:[a-z])))"
)

#: What may stand between a label and its number.
_GAP = r"\s*(?:#|no\b\.?|number\b|[:.(\-\u2013\u2014])?\s*"

#: One day or several, and the month: "5-Oct", "4 to 6 October", "4, 5 and 6
#: October". Not "5, 10 October", which may be a week and a day.
_DAYS_OF_A_MONTH = (
    rf"\d{{1,2}}{_ORDINAL}?(?:(?:\s*,\s*\d{{1,2}}{_ORDINAL}?)*\s*(?:and\b|&)"
    rf"\s*\d{{1,2}}{_ORDINAL}?|\s*(?:[-\u2013\u2014]|to\b)\s*\d{{1,2}}{_ORDINAL}?)?"
    rf"(?:\s+|[\-/])(?:{_MONTHS})\b"
)

#: What joins the numbers of a list or the ends of a range. After "Weeks"
#: anything does. After the singular a spaced dash does not, because it is
#: how a title is set off ("Week 3 - 4 theories of the firm"), and a comma
#: only where the list is plainly one ("Week 3, 4 and 5"). Nor does it once
#: a list or range has begun: "Weeks 1-2 - 14 forces". It does where nothing
#: but the end of the list follows: "Week 3 - 5: Trade".
_SPACED_RANGE = (
    rf"\s+[-\u2013\u2014]\s+(?!{_DAYS_OF_A_MONTH})"
    rf"(?={_DIGITS}\s*(?:$|:(?!\d)|[,;()\[\]|]|(?:and\b|&)\s*{_DIGITS}"
    r"|[-\u2013\u2014]\s+(?!\d)))"
)
_ANY_JOIN = (
    r"(?:\s*(?:[-\u2013\u2014/&+]|,(?:\s*(?:and\b|&))?)\s*"
    r"|\s+(?:to|through|until|till|and)\s+)"
)
_TIGHT_JOIN = (
    rf"(?:{_SPACED_RANGE}|[-\u2013]|\s*[/&+]\s*"
    r"|\s+(?:to|through|until|till|and)\s+)"
)
_LIST_JOIN = (
    rf"(?:{_SPACED_RANGE}|[-\u2013\u2014]"
    r"|\s*[/&+]\s*|\s*,(?:\s*(?:and\b|&))?\s*"
    r"|\s+(?:to|through|until|till|and)\s+)"
)

#: And after such a range: "Week 3 - 5, 7 - 9", not "Week 3 - 5, 4 essays".
_AFTER_RANGE_JOIN = (
    rf"(?:{_TIGHT_JOIN}|\u2014|\s*,\s*(?:and\s+|&\s*)?(?={_DIGITS}\s*"
    r"(?:$|[,;:()\[\]|/&+\-\u2013\u2014]|(?:and|to|through|until|till)\b)))"
)

_RANGE_JOIN_RE = re.compile(
    r"[-\u2013\u2014]|to|through|until|till", re.IGNORECASE,
)

#: A gap that sets the number off from the label, which "Week-2" does not.
_SET_OFF_RE = re.compile(
    r"\s*[:.(]\s*|\s+[-\u2013\u2014]\s*|[-\u2013\u2014]\s+",
)

#: Lower-case words running on from a number. Not those that join it to
#: another one.
_RUNS_ON_RE = re.compile(r"\s+(?!(?:to|through|until|till|and)\b)[a-z]")


class _Label(NamedTuple):
    score: int
    singular: frozenset[str]
    start: re.Pattern[str]
    onward: re.Pattern[str]
    onward_plural: re.Pattern[str]
    onward_list: re.Pattern[str]
    onward_range: re.Pattern[str]


def _label(
    words: str, score: int, *,
    at_head: bool = False, gap: str = _GAP, first: str = _NUMBER,
) -> _Label:
    start = r"^\W*" if at_head else r"\b"
    return _Label(
        score,
        frozenset(re.sub(r"\(\?:es\)\?|s\?", "", words).split("|")),
        re.compile(
            rf"{start}(?P<label>{words})(?P<gap>{gap})(?P<number>{first})",
            re.IGNORECASE,
        ),
        # The label may be said again: "Week 2 and Week 3".
        *(
            re.compile(
                rf"(?P<join>{join})(?P<number>{_NUMBER})"
                rf"|(?P<join2>{_ANY_JOIN})(?:{words}){_GAP}(?P<number2>{_NUMBER})",
                re.IGNORECASE,
            )
            for join in (_TIGHT_JOIN, _ANY_JOIN, _LIST_JOIN, _AFTER_RANGE_JOIN)
        ),
    )


#: "Week 3", and "W3" where it opens the name: with nothing between, and
#: in digits, or a W-2 form and W. V. Quine are weeks as well.
_WEEK_LABELS = (
    _label(r"weeks?|wks?|reading period", 100),
    _label(r"w", 100, at_head=True, gap=r"\s?", first=_DIGITS),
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

#: A name that opens with a date, which is what Moodle calls the sections
#: of a course laid out by dates: "10 October - 16 October", "10-16 Oct",
#: "10-Oct", "10.10.2025", "10.10 - 16.10", or with a time, "10:00". After
#: a full stop the month has to be the end of it: "10. Oktober" is a date
#: and "3. August Comte" is a topic.
_DATE_RE = re.compile(
    r"\d{1,2}:\d{2}\b"
    r"|\d{1,2}(?P<by>[./\-])\d{1,2}(?P=by)\d{2,4}\b"
    rf"|\d{{1,2}}{_ORDINAL}?(?:\s+(?:de\s+)?|[\-/])(?:{_MONTHS}|(?-i:mars))\b"
    rf"|\d{{1,2}}(?:{_ORDINAL}|\.)?\s*(?:[-\u2013\u2014]|to\b|au\b|bis\b|al?\b)\s*"
    rf"\d{{1,2}}(?:{_ORDINAL}|\.)?\s*(?:de\s+)?(?:{_MONTHS}|(?-i:mars))\b"
    rf"|\d{{1,2}}\.\s*(?:{_MONTHS})\b(?=\.?\s*(?:$|\d|[-\u2013]|bis\b))",
    re.IGNORECASE,
)

#: Two days with their months in figures, "28.10 - 3.11", or two numbered
#: parts of a topic, "1.1 - 1.4": see :func:`_is_a_span_of_days`.
_TWO_DAYS_RE = re.compile(
    r"(\d{1,2})\.(\d{1,2})\.?\s*[-\u2013\u2014]\s*(\d{1,2})\.(\d{1,2})\b",
)

#: What is a time or a date even right after a label: "Lecture 10:00",
#: "Seminar 14/10/2025", "Week 14-20 October". Not "Week 2 - 10 October",
#: which gives both.
_DATE_AFTER_LABEL_RE = re.compile(
    # "10:00", and not "Week 3:10 October - 16 October".
    rf"\d{{1,2}}:(?!(?:0?[1-9]|[12]\d|3[01]){_ORDINAL}?\s+(?:{_MONTHS})\b"
    rf"(?!\s+\d{{1,2}}{_ORDINAL}?\b))\d{{2}}\b"
    r"|\d{1,2}(?P<by>[./\-])\d{1,2}(?P=by)\d{2,4}\b"
    rf"|\d{{1,2}}(?:[-\u2013\u2014]|\s+to\s+)\d{{1,2}}{_ORDINAL}?\s+(?:{_MONTHS})\b"
    r"|\d{1,2}(?:\s*(?:[-\u2013\u2014]|to\b)\s*\d{1,2})?\s*[ap]\.?m\b",
    re.IGNORECASE,
)

#: A day and its month, which ends a list of weeks: "Weeks 3 - 14 October".
_DAY_OF_MONTH_RE = re.compile(
    rf"\d{{1,2}}{_ORDINAL}?\s+(?:{_MONTHS})\b", re.IGNORECASE,
)

#: What a number at the head of a name counts, rather than numbers: with
#: what follows it saying so ("projects due"), a measure, or a thing a
#: course is made of. Those can be its subject too ("3 classes and
#: objects", "3 Reading for Meaning"), so the words after them count.
_COUNT_SAID_RE = re.compile(
    r"[^\W\d_]+\s+(?:(?:is|are)\s+)?(?:(?:over)?due|remaining|available|left|per)\b",
    re.IGNORECASE,
)
_MEASURE_RE = re.compile(
    r"(?:x|of|or|to|more|per|percent|points|pages|words"
    r"|(?:minute|hour|day|week|month|mark|credit)s?)\b",
)
_COUNTED_RE = re.compile(
    r"(?P<one>thing|way|tip|step|reason|question|essay|paper|article|reading"
    r"|chapter|video|exercise|problem|quiz|test|task|part|assignment|resource"
    r"|file|link|slide|note|session|seminar|lecture|class)"
    r"(?P<many>z?es|s)?\b\s*(?P<next>[^\W\d_]*)",
    re.IGNORECASE,
)
_AFTER_A_COUNT = frozenset({"to", "you", "we", "that"})
_AFTER_A_COUNT_IN_LOWER_CASE = _AFTER_A_COUNT | {
    "for", "before", "after", "this", "every", "each", "at", "only",
}


def _is_a_count(number: int, rest: str) -> bool:
    """Whether *number* counts what *rest* of the name says after it."""
    if _COUNT_SAID_RE.match(rest) or _MEASURE_RE.match(rest):
        return True
    counted = _COUNTED_RE.match(rest)
    if counted is None or not (counted["many"] or number == 1):
        return False
    following = counted["next"].lower()
    if rest[0].isupper():
        return following in _AFTER_A_COUNT
    if not following:
        return bool(counted["many"]) and counted.end() == len(rest)
    return following in _AFTER_A_COUNT_IN_LOWER_CASE


#: A section numbered at the head of its name: "7. Topic", "7 - Topic", "7
#: Topic", or "7" and nothing else. With only a space, what follows must
#: not be what it counts: "5 things to know before you start", "10 minute
#: quiz". "2 markets" is a topic.
_LEADING_NUMBER_RE = re.compile(
    r"0*(\d{1,2})(?!\d)(?:\s*[.\-\u2013\u2014:)]|(?<=0\d)\s"
    r"|\s+(?P<rest>[^\d\s].*)|\s*$)"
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
    rf"(?:\s*,\s*{_NUMBER})+(?:\s*,?\s*(?:and\b|&)\s*{_NUMBER}|\s*(?=$|:(?!\d)|[)|]))",
    re.IGNORECASE,
)

#: The letters a pattern that ignores case takes for "i", "s" and "k", and
#: that lower() does not turn into them.
_LOOKALIKES = {0x130: "I", 0x131: "i", 0x17F: "s", 0x212A: "K"}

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
    if onward is label.onward_plural:
        onward = label.onward_list
    ranged = False
    while more is not None:
        which = "number" if more["number"] else "number2"
        between = _RANGE_JOIN_RE.fullmatch(
            (more["join"] or more["join2"]).strip(),
        ) is not None
        at = more.start(which)
        if (
            (ranged and between)
            or _DATE_AFTER_LABEL_RE.match(name, at)
            or _DAY_OF_MONTH_RE.match(name, at)
        ):
            # The end of a range opens no other, and a date is no part of it.
            break
        number = _value(more[which])
        if between:
            numbers.extend(range(numbers[-1] + 1, number))
        numbers.append(number)
        if between and onward is label.onward:
            onward = label.onward_range
        ranged = between
        more = onward.match(name, more.end())
    return numbers


def _counts_or_dates(name: str, label: _Label, found: re.Match[str]) -> bool:
    """Whether the number after a label is not that label's own.

    "This week: 3 articles" and "Topics: two views" count something, while
    "Week: 2 overview" opens a name with its week.
    """
    if _DATE_AFTER_LABEL_RE.match(name, found.start("number")):
        return True
    return (
        _SET_OFF_RE.fullmatch(found["gap"]) is not None
        and _RUNS_ON_RE.match(name, found.end()) is not None
        and (
            found["label"].lower() not in label.singular
            or bool(name[:found.start("label")].strip())
        )
    )


def _first_labelled(
    name: str, labels: tuple[_Label, ...],
) -> tuple[_Label, re.Match[str]] | None:
    """Return the label that comes first in *name* with a number after it."""
    best: tuple[_Label, re.Match[str]] | None = None
    for label in labels:
        for found in label.start.finditer(name):
            if _counts_or_dates(name, label, found):
                continue
            if best is None or found.start("label") < best[1].start("label"):
                best = (label, found)
            break
    return best


def _is_a_span_of_days(name: str) -> bool:
    """Whether *name* opens with two days that follow each other.

    Later in the same month, or earlier in the next one. Any later day
    where a part is written "09" or is past 12, which no part of a topic
    is.
    """
    found = _TWO_DAYS_RE.match(name)
    if found is None:
        return False
    day, month, last_day, last_month = map(int, found.groups())
    if not all(1 <= value <= 31 for value in (day, last_day)) or not all(
        1 <= value <= 12 for value in (month, last_month)
    ):
        return False
    if last_month == month:
        return last_day > day
    if last_month == month % 12 + 1 and last_day < day:
        return True
    return max(day, last_day) > 12 or any(
        part.startswith("0") for part in found.groups()
    )


def section_weeks(name: str) -> SectionWeeks | None:
    """Return the weeks *name* gives, or None if it gives none.

    A name that says "week" is held to it: "Week 3: Topic 2" is for week 3
    and not for week 2. Otherwise the first label with a number counts
    ("Lecture 5 (Topic 2)" is 5), and without one a number at the head of
    the name, unless it is a date or a count.
    """
    name = " ".join(name[:_MAX_NAME_CHARS].translate(_LOOKALIKES).split())
    if not name.isascii():
        # The digits of other scripts, and full-width ones.
        name = "".join(
            str(unicodedata.decimal(char)) if char.isdecimal() else char
            for char in name
        )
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
    if leading is None or _DATE_RE.match(name) or _is_a_span_of_days(name):
        return None
    number = int(leading.group(1))
    if leading["rest"] and _is_a_count(number, leading["rest"]):
        return None
    return SectionWeeks(frozenset({number}), _LEADING_SCORE, False)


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

    3 for a section that is that week's own, 2 for one numbered as
    something else, 1 for one that takes the week in among others ("Course
    readings: weeks 1-10"), 0 for a special one that does ("Revision for
    the exam: weeks 1-10").
    """
    weeks = section_weeks(name)
    if weeks is None or week not in weeks.numbers:
        return 0
    normal = classify_section(name) == "normal"
    if len(weeks.numbers) == 1:
        if weeks.weekly:
            return 3
        if normal:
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
