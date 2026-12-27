"""Shared course-identifier resolution for the CLI and MCP surfaces.

A course argument may be a raw integer id, a digit-string, an exact
short-code (case-insensitive), or an unambiguous short-code prefix. Both
the CLI (``worsaga grades ECON101``) and the MCP tools
(``get_grades("ECON101")``) resolve it through :func:`resolve_course_id`
so the matching rules stay identical across surfaces.

The two failure modes are raised as exceptions so each surface can present
them in its own idiom — the CLI as a human ``Error:`` line, the MCP tools
as a structured ``{"error", "error_code"}`` dict:

- :class:`CourseResolutionError` — no enrolled course matched the query
  (:class:`CourseNotMatchedError` when a short code matched none).
- :class:`CourseAmbiguousError` — a prefix matched more than one course
  (a subclass of :class:`CourseResolutionError`, carrying the matched
  course dicts as ``candidates`` for a structured candidate list).
"""

from __future__ import annotations

from typing import Any

from worsaga.redact import cut_to_leave, fit_to_leave


def shown_course_code(shortname: object) -> str:
    """Return a course short code spelt as every listing shows it.

    The one spelling for what a person or an agent is shown and for what
    the resolver compares, because the two drifting apart is how a code
    copied off the screen came back "not found", or selected a different
    course that really had that name. It is the code made fit to be shown
    (:func:`worsaga.redact.fit_to_leave`: redacted, stripped of control
    sequences, redacted again), with every run of whitespace - including
    the line break a carriage return becomes - read as one space and none
    at either end. A table cell shows a line break as a space, so a code
    holding one and a code holding a space are shown identically; this
    makes them identical here too, and two courses that end up under one
    spelling are then reported as ambiguous rather than one of them being
    picked.
    """
    return " ".join(fit_to_leave(str(shortname or "")).split())


def numeric_course_id(raw: object) -> int | None:
    """Return *raw* as a course id when it is written as one, else None.

    An ``int``, or a string of nothing but the digits 0-9 (space around
    them aside), which is what every surface documents. ``int()`` takes
    more: a sign, underscores between digits and other scripts' digits,
    so ``123_45`` was course 12345 to it, and a course whose short code
    that was lost to a course with that id. A ``bool`` is never an id.
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    text = str(raw).strip()
    if text.isascii() and text.isdigit():
        return int(text)
    return None


def course_label(client: Any, course_id: int | str) -> str:
    """Return what a message calls *course_id*: its short code, or the id.

    The code as a listing shows it, which is what most people typed and
    what every other message uses. It comes from the course list this
    client has already read; a client that keeps none, or a course with
    no code, leaves the id. A long one is cut, being there to be read.
    """
    listed = getattr(client, "listed_course_code", None)
    code = listed(course_id) if callable(listed) else ""
    shown = shown_course_code(code) if isinstance(code, str) else ""
    return cut_to_leave(shown, 100, marker="...") or str(course_id)


class CourseResolutionError(ValueError):
    """Raised when a course identifier cannot be resolved to one course."""


class CourseNotMatchedError(CourseResolutionError):
    """Raised when a course short code matches no enrolled course.

    Its message lists every enrolled course's code, which is what a
    person at a terminal wants next. A surface that bounds what it sends
    says something shorter: the list grows with the enrolment. *query*
    is the code as a listing shows it.
    """

    def __init__(self, query: str, message: str):
        self.query = query
        super().__init__(message)


class CourseAmbiguousError(CourseResolutionError):
    """Raised when a non-numeric course query matches more than one course.

    Subclasses :class:`CourseResolutionError` so callers that only care
    about "could not resolve" keep working, while callers that want to
    offer the alternatives can read :attr:`candidates` (the matched raw
    course dicts) and :attr:`query` (the original argument).
    """

    def __init__(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        message: str | None = None,
    ):
        self.query = query
        self.candidates = candidates
        if message is None:
            shortnames = ", ".join(
                sorted(_shown_code(c) or "?" for c in candidates)
            )
            message = (
                f"'{shown_course_code(query)}' is ambiguous - matches: "
                f"{shortnames}"
            )
        super().__init__(message)


def _shown_code(course: dict[str, Any]) -> str:
    """Return a course's short code as every listing shows it."""
    return shown_course_code(course.get("shortname", ""))


def _prefix_base(shortname: str) -> str:
    """Return the code stem before the first ``_`` or ``-`` separator.

    ``ECON101_2526`` and ``PSY110-2526`` both stem to their bare course
    code, so a bare code resolves the current-year offering.
    """
    for sep in ("_", "-"):
        if sep in shortname:
            return shortname.split(sep, 1)[0]
    return shortname


def _require_enrolled(
    client: Any,
    course_id: int,
    courses: list[dict[str, Any]] | None,
) -> int:
    """Return *course_id* only when it is one of the enrolled courses.

    A numeric id used to be trusted verbatim, so any id a caller supplied
    reached Moodle — including courses this account is not in. The enrolled
    set is memoised on the client, so a flow that already listed courses
    (or passed *courses* in) pays nothing for the check.
    """
    if courses is None:
        courses = client.get_courses()
    for course in courses:
        try:
            if int(course.get("id")) == course_id:
                return course_id
        except (TypeError, ValueError):
            continue
    raise CourseResolutionError(
        f"Course {course_id} not found (not enrolled or does not exist)."
    )


def resolve_course_id(
    client: Any,
    raw: int | str,
    *,
    courses: list[dict[str, Any]] | None = None,
) -> int:
    """Resolve *raw* to a Moodle course id.

    Resolution order, mirrored exactly by the CLI and the MCP tools:

    1. An ``int`` (or all-digit string) resolves to itself, but only after
       it is confirmed to be one of the enrolled courses.
    2. A case-insensitive **exact** short-code match wins.
    3. Otherwise an **unambiguous prefix** match on the short-code stem
       (the part before the first ``_``/``-``): the query equals the stem,
       is one of the ``/``-separated codes in the stem, or is a prefix of
       the stem no more than two characters shorter.

    Pass *courses* to resolve against an already-fetched course list rather
    than calling ``client.get_courses()`` again.

    Raises :class:`CourseAmbiguousError` when a prefix matches more than one
    course, or :class:`CourseResolutionError` when nothing matches.
    """
    # An integer id, or digits and nothing else (see numeric_course_id).
    numeric = numeric_course_id(raw)
    if numeric is not None:
        return _require_enrolled(client, numeric, courses)
    text = str(raw).strip()

    # Read the way a listing shows a code, so a code copied off the screen
    # or out of an earlier result - with its spacing, or as it was sent -
    # is the same code here.
    shown_query = shown_course_code(text)
    needle = shown_query.lower()
    if not needle:
        # Nothing but spaces and characters a listing strips. Compared as
        # it is, the empty string is the start of every code, and it was
        # taken as the prefix of any course whose stem is two characters
        # or fewer: a slip picked that course. Refused before the course
        # list is fetched, as the MCP tools refuse it.
        raise CourseResolutionError(
            "the course given is blank: it holds nothing but spaces or "
            "characters that do not show, so it names no course. Give a "
            "numeric course id or a short code ('worsaga courses' lists "
            "both)."
        )
    if courses is None:
        courses = client.get_courses()

    # 1. Exact short-code match (case-insensitive) always wins - unless
    # more than one course is shown under that code, which only happens
    # when two codes differ in nothing a listing shows. No choice between
    # them is right, so the caller is given both ids.
    exact: dict[Any, dict[str, Any]] = {}
    for course in courses:
        if _shown_code(course).lower() == needle:
            exact.setdefault(course["id"], course)
    if len(exact) == 1:
        return next(iter(exact))
    if len(exact) > 1:
        listed = ", ".join(
            f"{_shown_code(course)} (id {course_id})"
            for course_id, course in exact.items()
        )
        raise CourseAmbiguousError(
            text, list(exact.values()),
            f"'{shown_query}' is the short code of more than one course: "
            f"{listed}. Use the numeric id.",
        )

    # 2. Unambiguous prefix match against the short-code stem.
    prefix_matches: list[dict[str, Any]] = []
    for course in courses:
        shortname = _shown_code(course).lower()
        base = _prefix_base(shortname)
        if needle == base:
            prefix_matches.append(course)
        elif needle in base.split("/"):
            prefix_matches.append(course)
        elif base.startswith(needle) and len(base) - len(needle) <= 2:
            prefix_matches.append(course)

    seen: set[Any] = set()
    unique_matches: list[dict[str, Any]] = []
    for course in prefix_matches:
        if course["id"] not in seen:
            seen.add(course["id"])
            unique_matches.append(course)
    prefix_matches = unique_matches

    if len(prefix_matches) == 1:
        return prefix_matches[0]["id"]

    if len(prefix_matches) > 1:
        raise CourseAmbiguousError(text, prefix_matches)

    available = ", ".join(sorted(_shown_code(c) or "?" for c in courses))
    raise CourseNotMatchedError(
        shown_query,
        f"no enrolled course matching '{shown_query}'.\n"
        f"Available short-codes: {available}"
    )
