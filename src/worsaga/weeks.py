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

Some names give it only beside the others. "3 Quizzes" is the third section
of a course that numbers them "1 Prices", "2 Trade", and three quizzes in one
that calls them "Week 1", "Week 2". :func:`section_weeks` reads a name by
itself, and :func:`course_weeks` the names of a course together.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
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


# ── Days, months and times ───────────────────────────────────────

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
_DASH = r"[-\u2013\u2014]"

#: The month a day is followed by: "5 October", "5-Oct", "5 de octubre". The
#: French and Swedish March only in lower case: "4 Mars" is a planet.
_OF_A_MONTH = (
    rf"(?:\s+(?:(?:de|of)\s+)?|[\-/])(?:{_MONTHS}|(?-i:mars))\b"
)
_DAY = rf"(?:0?[1-9]|[12]\d|3[01]){_ORDINAL}?(?!\w)"
_DAY_OR_TWO = rf"{_DAY}(?:[-\u2013]{_DAY})?"
_TO_A_DAY = r"\s+(?:to|until|till|through|au|bis|al?|hasta|tot)\s+"

#: Days listed together: "4 and 5", "4, 5 and 6", "4, 5, et 6". Not "5, 10",
#: which may be a week and a day.
_LISTED_DAYS = (
    rf"{_DAY_OR_TWO}(?:\s*,\s*{_DAY_OR_TWO})*"
    rf"\s*,?\s*(?:(?:and|et|und|y|e|en|og|och)\b|&)\s*{_DAY_OR_TWO}"
)
_NUMERIC_DATE = r"\d{1,2}(?:\.\d{1,2}\.|/\d{1,2}/|-\d{1,2}-)\d{2,4}\b"

#: "10:00", and not the colon of "Week 3:10 October - 16 October".
_HOUR_AND_MINUTES = (
    rf"\d{{1,2}}:(?!{_DAY}{_OF_A_MONTH}(?!\s+\d{{1,2}}{_ORDINAL}?\b))"
    r"[0-5]\d(?!\d)"
)

#: A time of day: "9am", "9.30 pm", "3 o'clock", "10:00", "10.00".
_CLOCK = r"\d{1,2}(?:[:.][0-5]\d)?"
_HALF_OF_THE_DAY = r"\s*(?:[ap]\.?m\b|o['\u2019]?\s?clock\b)"
_TIME = (
    rf"(?:{_CLOCK}{_HALF_OF_THE_DAY}|{_HOUR_AND_MINUTES}|\d{{1,2}}\.00\b"
    # From one to another, with the minutes of both: however it is spaced.
    rf"|\d{{1,2}}(?:\.[0-5][05]|:[0-5]\d)\s*{_DASH}\s*\d{{1,2}}[.:][0-5]\d"
    rf"(?:{_HALF_OF_THE_DAY}|\b))"
)


def _from_one_to_another(until: str) -> str:
    """Two times with *until* between them: "7 to 9 pm", "9.30-10.30"."""
    return (
        rf"(?:{_CLOCK}{until}(?:{_CLOCK}{_HALF_OF_THE_DAY}|\d{{1,2}}:[0-5]\d(?!\d))"
        rf"|\d{{1,2}}\.(?:15|30|45){until}\d{{1,2}}\.[0-5]\d\b)"
    )


_CLOSE_UNTIL = rf"(?:{_DASH}|\s+(?:to|until|till)\s+)"
_ANY_UNTIL = rf"\s*(?:{_DASH}|(?:to|until|till)\b)\s*"

#: One date, or days that plainly belong together, or a time.
_DATE_OR_TIME = (
    rf"(?:{_NUMERIC_DATE}"
    rf"|(?:{_DAY}(?:(?:{_DASH}|{_TO_A_DAY}){_DAY})?){_OF_A_MONTH}"
    rf"|{_TIME}|{_from_one_to_another(_CLOSE_UNTIL)})"
)

#: The same after a comma or a spaced dash, where a title may begin. There
#: "4 - 6 October" and "7 - 9 pm" are of one piece, and so are days that are
#: listed. In "Weeks 3, 4 and 5 - 10 October" the 5 is a week.
_DATE_OR_TIME_BY_ITSELF = (
    rf"(?:{_DATE_OR_TIME}"
    rf"|(?:{_LISTED_DAYS}|{_DAY}\s*{_DASH}\s*{_DAY}){_OF_A_MONTH}"
    rf"|{_from_one_to_another(_ANY_UNTIL)})"
)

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

#: What joins the numbers of a list or the ends of a range. After "Weeks"
#: anything does. After the singular a spaced dash does not, because it is
#: how a title is set off ("Week 3 - 4 theories of the firm"), and a comma
#: only where the list is plainly one ("Week 3, 4 and 5"). Nor does it once
#: a list or range has begun: "Weeks 1-2 - 14 forces". It does where nothing
#: but the end of the list follows: "Week 3 - 5: Trade". A title may begin
#: with a number of its own: "Week 3 - 5 - 3D models".
_SPACED_RANGE = (
    rf"\s+{_DASH}\s+"
    rf"(?={_DIGITS}\s*(?:$|:(?!\d)|[,;()\[\]|]|(?:and\b|&)\s*{_DIGITS}"
    rf"|{_DASH}\s+(?!{_DIGITS}\s*(?:$|[:,;()\[\]|]))))"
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

#: A comma, or a dash with space around it: what may set a title off as well
#: as join two numbers.
_MAY_SET_OFF_RE = re.compile(rf"\s*,\s*|\s+{_DASH}\s+")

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
#: "4 and 5 October", "10.10.2025", "10.10 - 16.10", or with a time, "10:00".
#: After a full stop the month has to be the end of it: "10. Oktober" is a
#: date and "3. August Comte" is a topic.
_DATE_RE = re.compile(
    rf"{_DATE_OR_TIME}|{_LISTED_DAYS}{_OF_A_MONTH}"
    rf"|\d{{1,2}}(?:{_ORDINAL}|\.)?\s*(?:{_DASH}|to\b|au\b|bis\b|al?\b)\s*"
    rf"\d{{1,2}}(?:{_ORDINAL}|\.)?\s*(?:de\s+)?(?:{_MONTHS}|(?-i:mars))\b"
    rf"|\d{{1,2}}\.\s*(?:{_MONTHS})\b(?=\.?\s*(?:$|\d|[-\u2013]|bis\b))",
    re.IGNORECASE,
)

#: Two days with their months in figures, "28.10 - 3.11", or two numbered
#: parts of a topic, "1.1 - 1.4": see :func:`_is_a_span_of_days`.
_TWO_DAYS_RE = re.compile(
    r"(\d{1,2})\.(\d{1,2})\.?\s*[-\u2013\u2014]\s*(\d{1,2})\.(\d{1,2})\b",
)

_DAYS_AFTER_A_LABEL = (
    rf"{_NUMERIC_DATE}|{_DAY}(?:{_DASH}|{_TO_A_DAY}){_DAY}{_OF_A_MONTH}"
)

#: What is a date even right after "week": "Week 14-20 October". Not "Week 2 -
#: 10 October", which gives both, and no time of day: "Week 3 PM group", "Week
#: 3 - 9am".
_DATE_AFTER_WEEK_RE = re.compile(
    rf"{_HOUR_AND_MINUTES}|{_DAYS_AFTER_A_LABEL}", re.IGNORECASE,
)

#: And after "lecture" or "seminar", which are given times: "Lecture 10:00",
#: "Seminar 2-4pm", "Lecture 9.30am". Not "Lecture 2 - 4pm", which numbers
#: the lecture first.
_DATE_AFTER_LABEL_RE = re.compile(
    rf"{_TIME}|{_DAYS_AFTER_A_LABEL}|{_from_one_to_another(_CLOSE_UNTIL)}",
    re.IGNORECASE,
)

#: What a list of weeks stops at: "Weeks 3 - 14 October".
_DATE_OR_TIME_RE = re.compile(_DATE_OR_TIME, re.IGNORECASE)
_DATE_OR_TIME_BY_ITSELF_RE = re.compile(_DATE_OR_TIME_BY_ITSELF, re.IGNORECASE)
_DAYS_AND_COMMAS_RE = re.compile(
    rf"{_DAY}(?:\s*,\s*{_DAY}){{2,}}{_OF_A_MONTH}", re.IGNORECASE,
)


def _is_a_date_or_time(name: str, at: int) -> bool:
    """Whether what stands at *at*, where a title may begin, is one whole.

    "4, 5, 6 October" as well, being three days in a row. "5, 10 October"
    may be a week and a day.
    """
    if _DATE_OR_TIME_BY_ITSELF_RE.match(name, at):
        return True
    found = _DAYS_AND_COMMAS_RE.match(name, at)
    days = [int(day) for day in re.findall(r"\d+", found.group())] if found else []
    return bool(days) and all(b - a == 1 for a, b in zip(days, days[1:]))


# ── Counts ───────────────────────────────────────────────────────

#: When something is for, or due: "for next week", "before the class", "each
#: Monday", "by 5 May". What follows it has to be the end of saying so.
_WHICH = r"(?:the|your|our|this|next|last|each|every|final|first|mid-?term)\s+"
_OCCASION = (
    rf"(?:{_WHICH})*"
    r"(?:weeks?|weekend|class(?:es)?|exams?|examinations?|lectures?|seminars?"
    r"|sessions?|tutorials?|workshops?|term|semester|year|month|day|test|quiz"
    r"|deadline|homework|submission|discussion|practice|revision|credit|home"
    r"|start|beginning|end|mid-?term|today|tomorrow"
    rf"|(?:mon|tues|wednes|thurs|fri|satur|sun)day|(?:{_MONTHS})|\d{{1,2}})\b"
    r"(?=\W*$|\s*[,.:;()\u2013\u2014-]|['\u2019]s\b"
    rf"|\s+(?:on|in|at|by|and|or|to|of|for|from|with|{_MONTHS}|\d)\b)"
)

#: What a number at the head of a name counts, rather than numbers, with
#: what follows saying so: "3 projects due", "2 problem sets left this week".
#: Not "3 Moving Left and Right", "3 Resources Available to Firms" or "3
#: Taxes Due to the State".
_WAITING_RE = re.compile(
    r"(?:[^\W\d_]+\s+){0,3}?(?P<things>[^\W\d_]+)\s+(?:(?:is|are)\s+)?"
    r"(?:(?:over)?due|remaining|available|left)\b"
    r"(?=\W*$|\s*[,.:;()\u2013\u2014-]"
    rf"|\s+(?:(?:on|by|in|at|before|until|after)\s+)?(?:{_OCCASION}|\d"
    r"|(?:soon|now|later|tonight|midnight|noon|midday)\b))",
    re.IGNORECASE,
)
#: "1 point per question", and not "3 GDP per capita".
_PER_RE = re.compile(
    r"(?P<things>(?:point|mark|question|credit|hour|minute|page|word|essay|quiz"
    r"|test|class|lecture|seminar|session|reading|article|exercise|problem"
    r"|assignment|slide|attempt|submission|post|video|chapter|task|file)"
    r"(?:z?es|s)?)\s+per\s+"
    r"(?:question|answer|week|day|hour|minute|month|term|semester|year|class"
    r"|lecture|seminar|session|topic|module|section|part|chapter|page|slide"
    r"|essay|exam|test|quiz|problem|exercise|reading|article|project|attempt"
    r"|submission|assignment|person|student|group)\b",
    re.IGNORECASE,
)
#: A measure: "3 hour exam", "2 x 1500 words", "10 Minute Quiz".
_MEASURE_RE = re.compile(
    r"(?:x|of|or|to|more|per|percent|points|pages|words"
    r"|(?:minute|hour|day|week|month|mark|credit)s?)\b"
    r"|(?:Minute|Hour)\s+[^\W\d_]",
)
_THINGS = (
    "question|essay|paper|article|reading|chapter|video|exercise|problem|quiz"
    "|test|task|part|assignment|resource|file|link|slide|note|session|seminar"
    "|lecture|class|worksheet|handout|document|project|podcast|deadline"
)
#: Or a thing a course is made of. Those can be its subject too ("3 classes
#: and objects", "3 Reading for Meaning"), so the words after them count.
_COUNTED_RE = re.compile(
    rf"(?P<things>(?:thing|way|tip|step|reason|{_THINGS})(?:z?es|s)?)\b",
    re.IGNORECASE,
)
#: Nothing but such things, "3 Quizzes" or "6 problem sets", or what is seldom
#: there for any reason but to be counted: "7 Tips for Essays".
_SEVERAL_RE = re.compile(
    r"(?:thing|way|tip|step|reason)s\b.*"
    rf"|(?:[^\W\d_]+\s+)?(?:{_THINGS}|set|workshop|tutorial)(?:z?es|s)\W*",
    re.IGNORECASE,
)
_COUNT_GOES_ON_RE = re.compile(
    r"\s+(?:(?:to|you|we|that|why|only)\b"
    # Not by itself: "1 Class discussion" is one thing.
    rf"|(?:(?:for|before|after|by|until|in|during|at)\s+|(?={_WHICH})){_OCCASION})",
    re.IGNORECASE,
)
_COUNT_GOES_ON_IN_LOWER_CASE_RE = re.compile(
    r"\s+(?:for|before|after|this|every|each|at)\b|\W*$",
)


def _is_a_count(number: int, rest: str) -> str | None:
    """Whether *number* counts what *rest* of the name says after it.

    Only where the words say so: a topic taken for a count is a week nobody
    can find. "plainly" for a deadline, a rate or a measure, and "likely"
    for a thing a course has several of, which the course may still have
    given that number.
    """
    if _MEASURE_RE.match(rest):
        return "plainly"
    for pattern in (_WAITING_RE, _PER_RE, _COUNTED_RE):
        found = pattern.match(rest)
        if found is None or not (
            number == 1 or re.search(r"[^su]s$", found["things"], re.IGNORECASE)
        ):
            # One of something, or several of it.
            continue
        if pattern is not _COUNTED_RE:
            return "plainly"
        after = rest[found.end():]
        if _COUNT_GOES_ON_RE.match(after) or (
            rest[0].islower() and _COUNT_GOES_ON_IN_LOWER_CASE_RE.match(after)
        ):
            return "likely"
    return None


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


#: A day and its month right after "week", which the week may be named for.
#: Not "Week 3 October 12", which gives the day after the month.
_DAY_AND_MONTH_RE = re.compile(
    rf"{_DAY}{_OF_A_MONTH}(?!\s+\d{{1,2}}{_ORDINAL}?\b)", re.IGNORECASE,
)

#: One day by itself at the head of a name: "3 March on Rome". Not the first
#: of several, nor one with its year.
_ONE_DAY_RE = re.compile(
    rf"{_DAY}{_OF_A_MONTH}(?!\s*(?:,|{_DASH}"
    r"|(?:to|until|till|through|au|bis|al?|hasta|tot|de|del|of)\b)?\s*\d)",
    re.IGNORECASE,
)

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
    # "Weeks" is of more than one, so what comes first after it belongs to
    # it however it is joined. From there on a comma may begin the title.
    expected = found["label"].lower() not in label.singular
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
            (ranged and between) or _DATE_OR_TIME_RE.match(name, at)
            or not expected
            and _MAY_SET_OFF_RE.fullmatch(more["join"] or "") is not None
            and _is_a_date_or_time(name, at)
        ):
            # The end of a range opens no other, and a date is no part of it.
            break
        expected = False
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
    given_for_dates = (
        _DATE_AFTER_WEEK_RE if label in _WEEK_LABELS else _DATE_AFTER_LABEL_RE
    )
    if given_for_dates.match(name, found.start("number")):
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


class _Reading(NamedTuple):
    """What a name gives by itself, and what the others may change of it."""

    weeks: SectionWeeks | None
    #: The number the name opens with where nothing but a space parts it from
    #: the words after it: how many of them there are, or the day of a month,
    #: as well as the section's own.
    bare: int | None = None
    #: Whether that would be a date: "5 March on Rome".
    dated: bool = False
    #: Whether it plainly counts something: "3 assignments due Friday".
    counted: bool = False
    #: Whether it may well: "3 Quizzes".
    several: bool = False
    #: The day, in "Week 10 October".
    day: int | None = None


def _read(name: str) -> _Reading:
    name = " ".join(
        name[:_MAX_NAME_CHARS].translate(_LOOKALIKES).replace("_", " ").split()
    )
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
            dated = labels is _WEEK_LABELS and _DAY_AND_MONTH_RE.match(
                name, found.start("number"),
            )
            return _Reading(
                SectionWeeks(frozenset(numbers), score, labels is _WEEK_LABELS),
                day=numbers[0] if dated else None,
            )
    leading = _LEADING_NUMBER_RE.match(name)
    if leading is None or _is_a_span_of_days(name):
        return _Reading(None)
    number = int(leading.group(1))
    rest = leading["rest"]
    if _DATE_RE.match(name):
        one_day = rest and _ONE_DAY_RE.match(name)
        return _Reading(None, bare=number if one_day else None, dated=True)
    counts = _is_a_count(number, rest) if rest else None
    return _Reading(
        None if counts else SectionWeeks(frozenset({number}), _LEADING_SCORE, False),
        bare=number if rest else None, counted=counts == "plainly",
        several=bool(rest) and number > 1 and _SEVERAL_RE.fullmatch(rest) is not None,
    )


def section_weeks(name: str) -> SectionWeeks | None:
    """Return the weeks *name* gives by itself, or None if it gives none.

    A name that says "week" is held to it: "Week 3: Topic 2" is for week 3
    and not for week 2. Otherwise the first label with a number counts
    ("Lecture 5 (Topic 2)" is 5), and without one a number at the head of
    the name, unless it is a date or a count.
    """
    return _read(name).weeks


#: More weeks than this in one name are a term, not somebody's place in it.
_A_FEW_WEEKS = 4


#: The number that is next above or below a place, if there is one, and how
#: many sections on the way may be a week without saying so.
_Neighbour = tuple[int | None, int]


def _nearest(
    places: Sequence[frozenset[int]], between: Sequence[bool],
) -> list[tuple[_Neighbour, _Neighbour]]:
    """Return what is next above each place, and what is next below."""
    def down(
        places: Sequence[frozenset[int]], between: Sequence[bool],
        end: Callable[[frozenset[int]], int],
    ) -> list[_Neighbour]:
        found: list[_Neighbour] = []
        number, passed = None, 0
        for numbers, one in zip(places, between):
            found.append((number, passed))
            if numbers:
                number, passed = end(numbers), 0
            else:
                passed += one
        return found

    return list(zip(
        down(places, between, max), reversed(down(places[::-1], between[::-1], min)),
    ))


def _resting(names: Sequence[str]) -> list[bool]:
    """Say which names are a reading or revision week's.

    Information about the exam is not a week.
    """
    return [classify_section(name) in ("reading", "revision") for name in names]


def _stood_for(
    places: Sequence[frozenset[int]], resting: Sequence[bool],
) -> dict[int, int]:
    """Return the week each reading or revision week is, by its place.

    A reading week is often called just that. Between the sections for week
    5 and week 7 it is week 6, whichever of them comes first, and the order
    of the course says so. Nothing less does: with only one neighbour, or
    two unnumbered special sections side by side, which week it is would be
    a guess.
    """
    found: dict[int, int] = {}
    last: frozenset[int] = frozenset()
    waiting: list[int] = []
    for at, numbers in enumerate(places):
        if numbers:
            if last and len(waiting) == 1:
                lower, upper = sorted((last, numbers), key=min)
                if max(lower) + 2 == min(upper):
                    found[waiting[0]] = max(lower) + 1
            last, waiting = numbers, []
        elif resting[at]:
            waiting.append(at)
    return found


def _rising(numbers: Sequence[int | None]) -> tuple[int, list[int]]:
    """Return how long the longest rising run is, and where its numbers stand.

    Down a page, that is how a course is numbered, and a number out of its
    turn is something else: the last of 1, 2, 3, 4, 2. The places are all
    those in some run as long as any, so of two alike side by side, both.
    """
    def ending(numbers: list[int]) -> list[int]:
        # For each, how long a run can be that ends with it.
        longest: dict[int, int] = {}
        lengths = []
        for number in numbers:
            length = 1 + max((n for k, n in longest.items() if k < number), default=0)
            longest[number] = max(length, longest.get(number, 0))
            lengths.append(length)
        return lengths

    at = [i for i, number in enumerate(numbers) if number is not None]
    given = [number for number in numbers if number is not None]
    up_to = ending(given)
    onward = ending([-number for number in reversed(given)])[::-1]
    longest = max(up_to, default=0)
    return longest, [
        i for i, one, other in zip(at, up_to, onward) if one + other - 1 == longest
    ]


def _named_for_days(read: Sequence[_Reading]) -> bool:
    """Whether "Week 10 October" is the week of the 10th in this course.

    It is where the next one is seven days later, or earlier in a course
    with the newest first.
    """
    days = [one.day for one in read if one.day is not None]
    steps = {abs(later - day) for day, later in zip(days, days[1:])}
    return 1 not in steps and not steps.isdisjoint({7, 21, 22, 23, 24})


def course_weeks(names: Sequence[str]) -> list[SectionWeeks | None]:
    """Return the weeks each section of a course gives, read together.

    *names* are the course's, in its order, the newest first or last. Each
    is read by itself (:func:`section_weeks`), and the others settle what
    that leaves open: a number with only a space after it. "3 Quizzes" is
    the third section of a course that numbers them "1 Prices", "2 Trade",
    and three quizzes in one that numbers them "Week 1", "Topic 1" or "1.".

    - In the first, a number in its turn is the section's, whatever the
      words go on to say. So is one that reads as a count or a date where it
      is the one missing: "3 things to know" after "2 Trade", "5 March on
      Rome" between 4 and 6.
    - In the second, it is a week where that week is missing and its
      neighbours are the right ones ("1 Supply", "2 Trade", "Week 3"), or
      right below the section it goes with ("Lecture 2", "2 Workshop").
    - Out of its turn, it is no week that another section or a reading week
      stands for. Nor is "3 Quizzes" in its turn, beside "3 Trade" or a
      reading week that can be the third.

    And "Week 10 October", which may be the tenth or the one that begins on
    the 10th, gives no week next to "Week 17 October".
    """
    read = [_read(name) for name in names]
    by_days = _named_for_days(read)
    given = [None if by_days and one.day is not None else one.weeks for one in read]
    # The numbers that say where in the course a section is. One of many
    # weeks says nothing of its place.
    labelled = [
        weeks.numbers if weeks and one.bare is None
        and len(weeks.numbers) <= _A_FEW_WEEKS else frozenset()
        for one, weeks in zip(read, given)
    ]
    bare = [one.bare if weeks else None for one, weeks in zip(read, given)]
    order = [min(numbers) if numbers else None for numbers in labelled]
    if len({number for number in order if number is not None}) < 2:
        order = bare
    if _rising([None if n is None else -n for n in order])[0] > _rising(order)[0]:
        # The newest first: read from the foot of the page up.
        settled = _settled(names[::-1], read[::-1], given[::-1], labelled[::-1])
        settled.reverse()
    else:
        settled = _settled(names, read, given, labelled)
    for at, number in enumerate(bare):
        if (
            number is not None and at and number in labelled[at - 1]
            and not read[at].several
        ):
            settled[at] = given[at]
    return settled


def _settled(
    names: Sequence[str], read: Sequence[_Reading],
    given: Sequence[SectionWeeks | None], labelled: Sequence[frozenset[int]],
) -> list[SectionWeeks | None]:
    """:func:`course_weeks` for sections in the order they are taught in."""
    bare = [one.bare if weeks else None for one, weeks in zip(read, given)]
    length, rising = _rising(bare)
    # Numbered any other way, by the days a week begins on for one.
    others = sum(
        bool(numbers) or one.day is not None for one, numbers in zip(read, labelled)
    )
    own = length > max(1, others)
    if not own and not others:
        # Nothing to go by but the words.
        return list(given)
    resting = [
        rest and one.bare is None for one, rest in zip(read, _resting(names))
    ]
    # "8 March on Rome", which may be the week between 7 and 9.
    between = [
        rest or one.dated and one.bare is not None
        for one, rest in zip(read, resting)
    ]
    places = list(labelled)
    if own:
        places = [frozenset()] * len(names)
        for several in (False, True):
            # "3 Quizzes" after what is surely a section, or a reading week.
            taken = {
                *(number for numbers in places for number in numbers),
                *_stood_for(places, resting).values(),
            } if several else set()
            for at in rising:
                if read[at].several is several and bare[at] not in taken:
                    places[at] = frozenset({bare[at]})
        # And "3. Growth" among them, but not "Part 2" after the fourth.
        nearest = _nearest(places, between)
        for at, numbers in enumerate(labelled):
            (above, _), (below, _) = nearest[at]
            if numbers and (above is None or above < min(numbers)) and (
                below is None or max(numbers) < below
            ):
                places[at] = numbers
    settled = [
        weeks if places[at] or one.bare is None else None
        for at, (one, weeks) in enumerate(zip(read, given))
    ]
    known = {number for numbers in labelled for number in numbers}
    # What may count something comes after what does not, and after a reading
    # week that then has its place.
    for doubtful in (False, True):
        waiting = {
            at: one.bare for at, one in enumerate(read)
            if one.bare is not None and not places[at] and doubtful == (
                one.several or one.counted or given[at] is None and not one.dated
            )
            and (own or one.dated or given[at] is not None)
        }
        taken = known.union(*places)
        if doubtful:
            taken.update(_stood_for(places, resting).values())
        while True:
            # One settles the next: "2 Trade" from "Week 3", "1 Supply" from it.
            nearest = _nearest(places, between)
            fitting = {
                at: number for at, number in waiting.items()
                if number not in taken and _fits(read[at], number, *nearest[at], own=own)
            }
            if not fitting:
                break
            for at, number in fitting.items():
                del waiting[at]
                places[at] = frozenset({number})
                settled[at] = SectionWeeks(places[at], _LEADING_SCORE, False)
            if doubtful or own:
                taken.update(fitting.values())
    if own:
        # Out of its turn, and no other section's week: 1, 2, 4, 5, 3.
        taken = known.union(*places, _stood_for(places, resting).values())
        for at, one in enumerate(read):
            if one.bare is not None and not places[at] and not one.several and (
                one.bare not in taken
            ):
                settled[at] = given[at]
    return settled


def _fits(
    one: _Reading, number: int, above: _Neighbour, below: _Neighbour, *, own: bool,
) -> bool:
    """Whether *number* belongs between what is *above* it and *below* it."""
    before, after = above[0], below[0]
    if (before is not None and before >= number) or (
        after is not None and number >= after
    ):
        return False
    # Next to it, or with a section between them that can be the one missing.
    beside = sum(
        other is not None and abs(number - other) in ((1, 2) if passed == 1 else (1,))
        for other, passed in (above, below)
    )
    if one.counted or one.dated and not own:
        return beside == 2
    if own:
        # A date may well come last, after the sections.
        return beside > 0 and not (one.dated and after is None)
    return beside > 0 or after is not None and (before is not None or number == 1)


def names_week(section_name: str, week: int) -> bool:
    """Return True when *section_name* by itself says it is for *week*."""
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


def week_between(names: Sequence[str], week: int) -> int | None:
    """Return the place in *names* of the special week standing for *week*.

    See :func:`_stood_for`. None as well where two of them stand for it.
    """
    places = [
        weeks.numbers if weeks and len(weeks.numbers) <= _A_FEW_WEEKS else frozenset()
        for weeks in course_weeks(names)
    ]
    stood_for = _stood_for(places, _resting(names))
    found = [at for at, number in stood_for.items() if number == week]
    return found[0] if len(found) == 1 else None
