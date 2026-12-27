"""Normalized JSON-friendly Worsaga record factories."""

from __future__ import annotations

import html
import re
from typing import Any

from worsaga.controls import strip_control_sequences
from worsaga.courses import shown_course_code
from worsaga.redact import cut_to_leave, redact_text, redact_url
from worsaga.time_utils import timestamp_to_display, timestamp_to_iso


def as_int(value: Any, default: int | None = None) -> int | None:
    """Return *value* as an int when possible, otherwise *default*."""
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        # The last is what JSON's 1e999 gives, which reads as infinity.
        return default


def as_float(value: Any, default: float | None = None) -> float | None:
    """Return *value* as a float when possible, otherwise *default*."""
    if value is None or value == "":
        return default
    if isinstance(value, str):
        value = value.strip().replace("%", "")
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def as_bool(value: Any, default: bool | None = None) -> bool | None:
    """Return *value* as a bool when Moodle gives common bool-like values."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "y", "submitted", "complete"}:
            return True
        if lowered in {"0", "false", "no", "n", "not submitted", "new"}:
            return False
    return default


# Something shaped like a tag: "<", then a letter or one of the characters
# that open a closing tag, a comment or a declaration, then anything up to
# the next ">". Text that merely contains angle brackets ("x < y and z >
# 0") is not a tag and is left alone. The body cannot hold another "<", so
# an unmatched one is given up at the next and never rescans the rest of
# the string: a name made of nothing but "<" costs one pass, not one pass
# per character.
#
# An attribute value in quotes may hold either bracket, and is read the
# way HTML reads one: a quote opens a value only straight after "=", and
# runs to the matching quote, so `<a title="x < y">` is one tag. Each
# character of a body can be read only one way, and a quote is closed by
# the next quote of its kind, so this is still one pass however the
# brackets and quotes are arranged. A tag that does not read that way - a
# quote nothing closes - is taken by the plain pattern after it.
_QUOTED_TAG_RE = re.compile(
    r"""<[/!?A-Za-z](?:[^<>"'=]|=\s*"[^"]*"|=\s*'[^']*'|=)*>"""
)
_TAG_RE = re.compile(r"<[/!?A-Za-z][^<>]*>")


def _without_controls(text: str) -> str:
    """Strip control sequences without disturbing credential redaction.

    The two interfere in both directions. Stripping first can remove the
    characters a redaction rule keys on: an escape sequence is ``ESC``
    plus the characters after it, so one placed before ``&token=`` takes
    the ``&t`` with it and what is left no longer reads as a parameter.
    Redacting first alone would miss a name that only becomes readable
    once a control character inside it has gone. So: redact, strip, and
    redact again. Text with nothing to strip is returned untouched, and is
    redacted where everything else is, on its way out.
    """
    if strip_control_sequences(text) is text:
        return text
    return redact_text(strip_control_sequences(redact_text(text)))


def clean_text(value: Any, *, limit: int | None = None) -> str:
    """Return compact plain text from a Moodle string or HTML fragment.

    Tags are dropped, then entities are decoded, then terminal control
    sequences and the invisible characters that reorder or hide text are
    removed (:func:`worsaga.controls.strip_control_sequences`), and
    whitespace is collapsed last. Each step is where it is for a reason:

    - tags go before entities are decoded, because Moodle writes a literal
      ``<`` as ``&lt;``. Decoding first turned ``x &lt; y and z &gt; 0``
      into something that looked like one long tag, and the middle of the
      sentence was deleted with it;
    - controls go after decoding, because an entity can spell a character
      this has to remove;
    - the collapse is last, because a control that stood between two words
      leaves a break for it to tidy.

    With *limit*, text longer than that is cut to at most *limit*
    characters, ``...`` included, and redacted before the cut
    (:func:`worsaga.redact.cut_to_leave`): a secret cut in half is one no
    later pass can recognise.
    """
    text = _TAG_RE.sub(" ", _QUOTED_TAG_RE.sub(" ", str(value or "")))
    text = _without_controls(html.unescape(text))
    text = re.sub(r"\s+", " ", text).strip()
    if limit is not None and len(text) > limit:
        return cut_to_leave(text, limit, marker="...")
    return text


def plain_text(value: Any) -> str:
    """Return *value* as text a terminal will not obey, otherwise unchanged.

    For the fields :func:`clean_text` would damage: a course short code, a
    file name, a MIME type, a URL. They are compared, typed back and
    matched against what Moodle sent, so entities, markup and spacing are
    left exactly as they arrived. They are still somebody else's text on
    its way to a terminal or an agent host, though, so control sequences
    and the characters that reorder or hide text come out of them like
    anywhere else.
    """
    return _without_controls(str(value or ""))


def _link(value: Any) -> str:
    """Return a Moodle-supplied link with no credential and no controls.

    Redacted on both sides of the stripping, for the reason given in
    :func:`_without_controls`; here the redaction is the stricter one for
    links, which withholds a link it cannot make safe.
    """
    return redact_url(strip_control_sequences(redact_url(value)))


# Cap plain-text section summaries so a pathological inline-styled summary
# cannot dominate a compact course-contents response. Real summaries strip
# to a sentence or two; this is a guard, not the common case.
SECTION_SUMMARY_LIMIT = 500


def course_record(course: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Moodle course dict into a compact, agent-useful record.

    Keeps identity (``id``, ``shortname``, ``fullname``) plus a few
    schedule fields (``category``, ``start_at``, ``end_at``) and drops the
    bulky, agent-irrelevant fields the raw ``core_enrol_get_users_courses``
    payload carries — HTML ``summary``, ``enrolledusercount``, the course
    image, progress, and so on. No HTML and no token-bearing URLs survive.
    The short code is spelt as the resolver compares it
    (:func:`worsaga.courses.shown_course_code`), so a code taken from this
    record names the same course when an agent passes it back.
    """
    return {
        "id": as_int(course.get("id"), 0),
        "shortname": shown_course_code(course.get("shortname")),
        "fullname": clean_text(course.get("fullname")),
        "category": as_int(course.get("category")),
        "start_at": as_int(course.get("startdate")),
        "end_at": as_int(course.get("enddate")),
    }


def course_module_file_record(
    *,
    file_name: str,
    file_size: Any = 0,
    mime_type: str = "",
    time_modified: Any = 0,
    dedupe_key: str,
) -> dict[str, Any]:
    """Build a compact, token-free record for one file inside a module.

    Mirrors the file metadata ``get_week_materials`` exposes — name, size,
    type, modification time, and a token-free ``dedupe_key`` — but never a
    raw ``file_url``. Downloads always go through the authenticated path.
    """
    return {
        "file_name": plain_text(file_name),
        "file_size": as_int(file_size, 0),
        "mime_type": plain_text(mime_type),
        "time_modified": as_int(time_modified, 0),
        # Built around the file name, so it carries whatever the name did.
        "dedupe_key": plain_text(dedupe_key),
    }


def course_module_record(
    *,
    module_id: Any,
    module_name: str,
    module_type: str,
    view_url: str = "",
    files: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a compact module record for course-contents output.

    Carries the module identity (``module_id``, ``module_name``,
    ``module_type``), an optional human ``view_url``, and an optional
    ``files`` list of token-free file records. No raw ``file_url`` values.
    """
    record: dict[str, Any] = {
        "module_id": as_int(module_id, 0),
        "module_name": clean_text(module_name),
        "module_type": plain_text(module_type),
    }
    if view_url:
        record["view_url"] = plain_text(view_url)
    if files:
        record["files"] = files
    return record


def course_section_record(
    *,
    section_id: Any,
    section_num: Any,
    section_name: str,
    summary: str = "",
    modules: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a compact section record with an HTML-stripped summary.

    The Moodle section ``summary`` is often inline-styled HTML; it is
    reduced to plain text (capped at :data:`SECTION_SUMMARY_LIMIT`) so the
    response stays small and carries no markup or token-bearing URLs.
    """
    return {
        "section_id": as_int(section_id, 0),
        "section_num": as_int(section_num, 0),
        "section_name": clean_text(section_name),
        "summary": clean_text(summary, limit=SECTION_SUMMARY_LIMIT),
        "modules": modules or [],
    }


def assignment_record(
    *,
    course_id: int,
    course_shortname: str,
    assignment: dict[str, Any],
    submitted: bool | None = None,
    submission_status: str = "",
    late: bool | None = None,
    overdue: bool = False,
    graded: bool | None = None,
    feedback_available: bool | None = None,
    days_left: int | None = None,
    view_url: str = "",
) -> dict[str, Any]:
    """Build a normalized assignment record."""
    return {
        "course_id": course_id,
        "course_shortname": plain_text(course_shortname),
        "id": as_int(assignment.get("id"), 0),
        "cmid": as_int(assignment.get("cmid"), 0),
        "name": clean_text(assignment.get("name")),
        "due_at": as_int(assignment.get("duedate")),
        "cutoff_at": as_int(assignment.get("cutoffdate")),
        "allows_submissions_from": as_int(assignment.get("allowsubmissionsfromdate")),
        "submitted": submitted,
        "submission_status": plain_text(submission_status),
        "late": late,
        "overdue": overdue,
        "graded": graded,
        "feedback_available": feedback_available,
        "days_left": days_left,
        "view_url": _link(view_url),
    }


def grade_record(
    *,
    course_id: int,
    course_shortname: str,
    item_id: int | None,
    item_name: str,
    category: str = "",
    grade_raw: str = "",
    grade_display: str = "",
    percentage: float | None = None,
    weight: float | None = None,
    range_text: str = "",
    feedback: str = "",
    graded: bool = False,
    graded_at: int | None = None,
    hidden: bool | None = None,
    contributes_to_total: bool | None = None,
    status: str = "unknown",
) -> dict[str, Any]:
    """Build a normalized grade record.

    ``graded_at`` is the Unix epoch when the item was graded (Moodle's
    ``gradedategraded``), kept for machine use; ``graded_iso`` (UTC
    ISO-8601) and ``graded_str`` (local display) are derived from it,
    mirroring the ``due_*`` / ``start_*`` fields on deadlines and calendar
    events. All three are empty/``None`` when Moodle reports no grade date.
    """
    return {
        "course_id": course_id,
        "course_shortname": plain_text(course_shortname),
        "item_id": item_id,
        "item_name": clean_text(item_name),
        "category": clean_text(category),
        "grade_raw": clean_text(grade_raw),
        "grade_display": clean_text(grade_display),
        "percentage": percentage,
        "weight": weight,
        "range": clean_text(range_text),
        "feedback": clean_text(feedback),
        "graded": graded,
        "graded_at": graded_at,
        "graded_iso": timestamp_to_iso(graded_at),
        "graded_str": timestamp_to_display(graded_at),
        "hidden": hidden,
        "contributes_to_total": contributes_to_total,
        "status": status,
    }


def forum_discussion_record(
    *,
    course_id: int,
    forum_id: int,
    forum_name: str,
    discussion_id: int,
    name: str,
    author: str = "",
    created_at: int | None = None,
    modified_at: int | None = None,
    unread_count: int | None = None,
    pinned: bool | None = None,
    locked: bool | None = None,
    view_url: str = "",
) -> dict[str, Any]:
    """Build a normalized forum discussion record.

    The raw Unix epochs (``created_at``, ``modified_at``) are kept for
    machine use; ``created_iso`` / ``modified_iso`` (UTC ISO-8601) and
    ``created_str`` / ``modified_str`` (local display) are derived
    alongside them, mirroring the ``due_*`` / ``start_*`` fields on
    deadlines and calendar events.
    """
    return {
        "course_id": course_id,
        "forum_id": forum_id,
        "forum_name": clean_text(forum_name),
        "discussion_id": discussion_id,
        "name": clean_text(name),
        "author": clean_text(author),
        "created_at": created_at,
        "created_iso": timestamp_to_iso(created_at),
        "created_str": timestamp_to_display(created_at),
        "modified_at": modified_at,
        "modified_iso": timestamp_to_iso(modified_at),
        "modified_str": timestamp_to_display(modified_at),
        "unread_count": unread_count,
        "pinned": pinned,
        "locked": locked,
        "view_url": _link(view_url),
    }


def notification_record(
    *,
    notification_id: int | str,
    notification_type: str,
    subject: str,
    body: str = "",
    sender: str = "",
    course_id: int | None = None,
    created_at: int | None = None,
    read: bool | None = None,
    view_url: str = "",
) -> dict[str, Any]:
    """Build a normalized notification or message record.

    The raw Unix epoch (``created_at``) is kept for machine use;
    ``created_iso`` (UTC ISO-8601) and ``created_str`` (local display) are
    derived alongside it, mirroring the ``due_*`` / ``start_*`` fields on
    deadlines and calendar events.

    ``view_url`` is Moodle's own ``contexturl``, copied through from the
    notification payload, so it is one of the few fields that can arrive
    carrying a credential parameter. It is redacted here, at the record
    factory, rather than at each of the surfaces that print it.
    """
    return {
        # Moodle sends a number; a caller may pass whatever it was given.
        "id": (
            plain_text(notification_id)
            if isinstance(notification_id, str) else notification_id
        ),
        "type": plain_text(notification_type),
        "subject": clean_text(subject),
        "body_preview": clean_text(body, limit=180),
        "sender": clean_text(sender),
        "course_id": course_id,
        "created_at": created_at,
        "created_iso": timestamp_to_iso(created_at),
        "created_str": timestamp_to_display(created_at),
        "read": read,
        "view_url": _link(view_url),
    }


def change_record(
    *,
    kind: str,
    title: str,
    detected_at: int,
    course_id: int | None = None,
    course_shortname: str = "",
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a normalized change record."""
    return {
        "kind": kind,
        "course_id": course_id,
        "course_shortname": plain_text(course_shortname),
        "title": clean_text(title),
        "before": before,
        "after": after,
        "detected_at": detected_at,
    }
