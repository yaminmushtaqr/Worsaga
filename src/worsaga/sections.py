"""Section matching and downloadable-file discovery.

Helpers for picking the most relevant Moodle section for a given
teaching week and extracting the downloadable files attached to it.

The pipeline consumers (CLI and the summary builder) both rely on
these to answer "which section is this week, and what files does it
have?" before any text extraction runs.

All operations are read-only.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from worsaga.extraction import FILE_PRIORITY
from worsaga.materials import (
    extract_week_number,
    listed_file_name,
    name_contains,
    names_week,
    shown_name,
)
from worsaga.redact import cut_to_leave


# ── Errors ───────────────────────────────────────────────────────


def week_not_found_message(week: int | str, course_label: str | int = "") -> str:
    """Return the canonical "no matching section" message for a week query.

    Shared by :class:`WeekNotFoundError` and the CLI so the human and
    structured surfaces phrase an unmatched week identically. ASCII only,
    so it stays safe on legacy console encodings.
    """
    location = f" in course {course_label}" if course_label != "" else ""
    return f"no section matching week '{week}'{location}"


class WeekNotFoundError(ValueError):
    """Raised when a week query matches no section in a course.

    This is the explicit-failure signal for a genuinely unmatched week
    (nonsense input, or a week simply not present in the course). It is
    deliberately distinct from a section that *does* match but has no
    downloadable materials — that is a legitimate empty state and never
    raises.

    Subclasses :class:`ValueError` so the CLI's top-level handler turns
    an unhandled instance into a clean ``Error: ...`` exit rather than a
    traceback; every surface still catches it explicitly to add the
    available-section list.

    Attributes
    ----------
    week : int | str
        The offending week query.
    available_sections : list[str]
        Names of the sections actually present, to help the user recover.
    course_label : str
        Course id or shortname used in the message.
    """

    def __init__(
        self,
        week: int | str,
        *,
        available_sections: list[str] | None = None,
        course_label: str | int = "",
    ):
        self.week = week
        self.available_sections = available_sections or []
        self.course_label = str(course_label)
        super().__init__(week_not_found_message(week, course_label))


def section_names(sections: list[dict]) -> list[str]:
    """Return the non-empty section names, as shown, in course order.

    Used to build the ``available_sections`` recovery list shown when a
    week query matches nothing.
    """
    names: list[str] = []
    for section in sections:
        name = shown_name(section)
        if name:
            names.append(name)
    return names


# ── Constants ────────────────────────────────────────────────────

MAX_FILES_PER_SECTION = 5

# Keywords for detecting special week types
READING_WEEK_KW = (
    "reading week", "reading period", "independent study",
    "self-study", "consolidation week",
)
EXAM_KW = ("exam", "examination", "final exam", "assessment period")
REVISION_KW = ("revision", "review week", "recap", "review session")


# ── Section type detection ───────────────────────────────────────

def classify_section(name: str) -> str:
    """Return the section type: 'reading', 'exam', 'revision', or 'normal'.

    Based on keyword matching against the section name.
    """
    lower = name.lower().strip()
    if any(kw in lower for kw in READING_WEEK_KW):
        return "reading"
    if any(kw in lower for kw in EXAM_KW):
        return "exam"
    if any(kw in lower for kw in REVISION_KW):
        return "revision"
    return "normal"


# ── Section scoring ──────────────────────────────────────────────

_MONTHS = (
    "january|february|march|april|may|june|july|august|september|october|"
    "november|december|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec"
)

#: A section numbered at the head of its name: "7. Topic", "7 - Topic". Not
#: "10 October - 16 October", which is what Moodle calls the sections of a
#: course laid out by dates.
_LEADING_NUMBER_RE = re.compile(
    rf"0*(\d{{1,2}})(?!\d)(?!(?:st|nd|rd|th)?\s+(?:{_MONTHS})\b)[.\s\-:)]+",
    re.IGNORECASE,
)


def _leading_number(name: str) -> int | None:
    """Return the number a section's name opens with, or None."""
    found = _LEADING_NUMBER_RE.match(name.strip())
    return int(found.group(1)) if found else None


def score_section_match(name: str, week: int) -> tuple[int, str]:
    """Score how well a section name matches the target *week*.

    Returns ``(score, section_type)``.
    ``score > 0`` means a match; higher is better.
    ``section_type`` is one of ``'normal'``, ``'reading'``, ``'exam'``,
    ``'revision'``, or ``'general'``.

    The number has to be given *as* a week: after one of the words that
    label a section, or at the head of the name. A number that is merely
    in it (the year of an exam, the day of a deadline) names no week.
    """
    name_lower = name.lower().strip()
    stype = classify_section(name)

    # Check numbered heading patterns: "Week 7", "Lecture 7:", etc.
    score = 0
    priority_map = {
        "week": 100, "wk": 100, "lecture": 95, "seminar": 90,
        "session": 85, "class": 80, "topic": 75,
    }
    for keyword, base_score in priority_map.items():
        if re.search(rf"\b{keyword}\s*0*{week}\b", name_lower):
            score = base_score
            break
    else:
        if names_week(name, week):
            # One of the several weeks a section says it holds.
            score = 72
        else:
            # Leading section number: "7. Topic Name" or "7 - Topic Name"
            if _leading_number(name) == week:
                score = 70

    if stype != "normal":
        return (50 if score else 0, stype)
    return (score, "normal") if score else (0, "general")


# ── Downloadable file discovery ──────────────────────────────────

def get_downloadable_files(
    modules: list[dict],
    *,
    max_files: int | None = MAX_FILES_PER_SECTION,
) -> list[dict]:
    """Extract downloadable files from section modules, prioritised by type.

    Returns list of dicts with keys: ``filename``, ``fileurl``,
    ``filesize``, ``module_id``, ``module_name``, ``priority``.

    PDFs first, then PPTX, then other supported formats.
    Deduplicates by ``(fileurl, filename)``. ``max_files=None`` returns
    everything (callers that apply their own cap use this to count the
    real total first).

    ``filename`` is the name as every listing gives it
    (:func:`worsaga.materials.listed_file_name`): a summary prints it as
    progress and a study pack writes it into its Markdown, and a name
    hiding a credential behind percent-escapes is one neither of their
    later boundaries can see into. The extension is kept, so the file is
    still read by the right extractor.
    """
    files: list[dict] = []
    seen_keys: set[str] = set()

    for mod in modules:
        modname = mod.get("modname", "")
        if modname in ("label", "lti", "forum", "quiz"):
            continue

        mod_id = mod.get("id", 0)
        mod_title = (mod.get("name") or "").strip()

        for content in mod.get("contents", []):
            if content.get("type") != "file":
                continue

            fname = (content.get("filename") or "").strip()
            fileurl = (content.get("fileurl") or "").strip()
            if not fname or not fileurl:
                continue

            ext = PurePosixPath(fname).suffix.lower()
            if ext not in FILE_PRIORITY:
                continue

            key = f"{fileurl}|{fname.lower()}"
            if key in seen_keys:
                continue
            seen_keys.add(key)

            files.append({
                "filename": listed_file_name(fname),
                "fileurl": fileurl,
                "filesize": content.get("filesize", 0),
                "module_id": mod_id,
                "module_name": mod_title,
                "priority": FILE_PRIORITY[ext],
            })

    files.sort(key=lambda f: (f["priority"], f["module_id"]))
    return files if max_files is None else files[:max_files]


# ── Best-section finder ─────────────────────────────────────────

def _week_between(sections: list[dict], week: int) -> dict | None:
    """Return the special week that stands where *week* would, if one does.

    A reading week is often called just that. Between the sections for
    week 5 and week 7 it is week 6, and the order of the course says so.
    Nothing less does: with only one neighbour, or two unnumbered special
    sections side by side, which week it is would be a guess.
    """
    numbers: list[int | None] = []
    for section in sections:
        name = shown_name(section)
        number = extract_week_number(name)
        numbers.append(_leading_number(name) if number is None else number)
    found: list[dict] = []
    before: int | None = None
    for index, section in enumerate(sections):
        if numbers[index] is not None:
            before = numbers[index]
            continue
        after = next((n for n in numbers[index + 1:] if n is not None), None)
        if (
            before == week - 1 and after == week + 1
            and classify_section(shown_name(section)) != "normal"
        ):
            found.append(section)
    return found[0] if len(found) == 1 else None


def find_best_section(
    sections: list[dict],
    week: int | str,
) -> tuple[dict | None, str, str]:
    """Find the Moodle section for the given *week*.

    Returns ``(section, section_type, section_name)``, the name as the
    course page shows it.

    ``section_type`` is one of ``'normal'``, ``'reading'``, ``'exam'``,
    ``'revision'``, or ``'general'`` (nothing found).

    *week* may be an ``int``, a numeric string (``"3"``), or a name
    substring (``"revision"``).  Numeric values use scored matching;
    non-numeric strings fall back to case-insensitive substring search.

    Only a section that says it is that week is returned, or a special
    week that stands between its neighbours (:func:`_week_between`).
    Another week's section used to be, or the one with the most files in
    it, and its notes came back under the heading of a week the course
    does not have. A section that matches and has no files is returned as
    it is: an empty week is a valid answer, and another week's files are
    not.
    """
    # Normalise: try to treat as int for the numeric path.
    week_int: int | None = None
    if isinstance(week, int):
        week_int = week
    else:
        try:
            week_int = int(str(week).strip())
        except (ValueError, TypeError):
            pass

    matches: list[tuple[int, dict]] = []
    if week_int is None:
        needle = str(week).strip()
        if needle:
            matches = [(0, s) for s in sections if name_contains(s, needle)]
    else:
        for section in sections:
            score, _ = score_section_match(shown_name(section), week_int)
            if score > 0:
                matches.append((score, section))
        if not matches:
            between = _week_between(sections, week_int)
            if between is not None:
                matches.append((0, between))
    if not matches:
        return (None, "general", "")

    def _rank(match: tuple[int, dict]) -> tuple[bool, int, int]:
        score, section = match
        files = len(get_downloadable_files(section.get("modules") or []))
        return (files > 0, score, files if week_int is None else 0)

    # The first of the best, as the course orders them.
    _, section = max(matches, key=_rank)
    name = shown_name(section)
    return (section, classify_section(name), name)


# ── Module-level overview ────────────────────────────────────────

def summarize_modules(modules: list[dict]) -> str:
    """Build a concise overview string from a section's modules.

    Groups by type: slides/lectures, readings/cases, exercises/quizzes.
    Returns a short pipe-separated summary string.
    """
    slides: list[str] = []
    readings: list[str] = []
    exercises: list[str] = []

    for mod in modules:
        modname = mod.get("modname", "")
        name = mod.get("name", "").strip()
        if not name:
            continue
        if modname in ("label", "lti", "forum"):
            continue

        name_lower = name.lower()

        if any(kw in name_lower for kw in (
            "slide", "lecture", "deck", "presentation", "whiteboard",
        )):
            slides.append(name)
        elif any(kw in name_lower for kw in (
            "case", "reading", "chapter", "article", "note",
        )):
            readings.append(name)
        elif modname == "quiz" or any(kw in name_lower for kw in (
            "exercise", "quiz", "problem set", "problem_set",
        )):
            exercises.append(name)
        elif modname == "resource":
            readings.append(name)
        elif modname == "folder":
            slides.append(name)
        elif modname == "url":
            readings.append(name)

    parts: list[str] = []
    if slides:
        short = [_overview_name(s) for s in slides[:3]]
        parts.append("Slides: " + ", ".join(short))
    if readings:
        short = [_overview_name(r) for r in readings[:3]]
        extra = len(readings) - 3
        label = "Readings: " + ", ".join(short)
        if extra > 0:
            label += f" (+{extra} more)"
        parts.append(label)
    if exercises:
        parts.append(
            "Exercises: " + ", ".join(_overview_name(e) for e in exercises[:2])
        )

    return " | ".join(parts) if parts else ""


def _overview_name(name: str) -> str:
    """Return a module's name shortened for the overview line.

    Redacted before it is cut, never after
    (:func:`worsaga.redact.cut_to_leave`). A registered secret is
    recognised only whole, so a name cut first could end part-way
    through one, and the rest of the way out would print that part.
    """
    return cut_to_leave(name, 50)
