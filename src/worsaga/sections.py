"""Section matching and downloadable-file discovery.

Helpers for picking the most relevant Moodle section for a given
teaching week and extracting the downloadable files attached to it.

The pipeline consumers (CLI and the summary builder) both rely on
these to answer "which section is this week, and what files does it
have?" before any text extraction runs.

All operations are read-only.
"""

from __future__ import annotations

from pathlib import PurePosixPath

from worsaga.extraction import FILE_PRIORITY
from worsaga.materials import (
    listed_file_name,
    quoted_query,
    sections_matching_week,
    shown_name,
    week_number,
)
from worsaga.redact import cut_to_leave
from worsaga.weeks import (
    classify_section,
    closeness,
    score_section_match,
    section_weeks,
)


# ── Errors ───────────────────────────────────────────────────────


def week_not_found_message(week: int | str, course_label: str | int = "") -> str:
    """Return the canonical "no matching section" message for a week query.

    Shared by :class:`WeekNotFoundError` and the CLI so the human and
    structured surfaces phrase an unmatched week identically. ASCII only,
    so it stays safe on legacy console encodings.
    """
    location = f" in course {course_label}" if course_label != "" else ""
    return f"no section matching week '{quoted_query(week)}'{location}"


def week_heading(week: int | str, section_name: str) -> str:
    """Return the heading for the section found for *week*.

    The week and the section's name. The name alone when it says the week
    itself, as most do: "Week 3 - " in front of "Week 3 - Elasticity" read
    twice. The name alone, too, for a section asked for by its name, which
    is no week to put in front of anything.
    """
    number = week_number(week)
    if number is None:
        return section_name or str(week).strip()
    if not section_name:
        return f"Week {number}"
    given = section_weeks(section_name)
    if given is not None and given.weekly and number in given.numbers:
        return section_name
    return f"Week {number} - {section_name}"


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
        mod_title = shown_name(mod)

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

    The section is one of those every other command lists for that week
    (:func:`worsaga.materials.sections_matching_week`), so a week no
    section is for is not found here either. Another week's section used to
    be returned, or the one with the most files in it, and its notes came
    back under the heading of a week the course does not have.

    Among several, the week's own section comes before one numbered as
    something else (:func:`worsaga.weeks.closeness`), files or no files:
    an empty week is a valid answer. Between equals, one with files does.
    """
    number = week_number(week)
    matches = sections_matching_week(sections, week)
    if not matches:
        return (None, "general", "")

    def _rank(section: dict) -> tuple[int, bool, int]:
        files = len(get_downloadable_files(section.get("modules") or []))
        if number is None:
            return (0, files > 0, files)
        name = shown_name(section)
        score = score_section_match(name, number)[0]
        # One that gives no week is there for its place in the course.
        near = closeness(name, number) if score else 2
        return (near, files > 0, score)

    # The first of the best, as the course orders them.
    section = max(matches, key=_rank)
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
        name = shown_name(mod)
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
