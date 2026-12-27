"""Grade retrieval and normalization."""

from __future__ import annotations

from collections import Counter
from typing import Any

from worsaga.client import (
    CourseNotFoundError,
    MoodleClient,
    MoodleRequestError,
    MoodleResponseError,
    MoodleWriteAttemptError,
)
from worsaga.concurrency import ProgressCallback, run_parallel
from worsaga.models import as_bool, as_float, as_int, clean_text, grade_record
from worsaga.syncstate import classify_failure


def _parse_percentage(item: dict[str, Any]) -> float | None:
    for key in ("percentageformatted", "percentage", "percent"):
        parsed = as_float(item.get(key))
        if parsed is not None:
            return parsed
    return None


def _parse_weight(item: dict[str, Any]) -> float | None:
    for key in ("weightformatted", "weight", "aggregationcoef2", "aggregationcoef"):
        parsed = as_float(item.get(key))
        if parsed is not None:
            return parsed
    return None


# The three helpers below pick a field as Moodle sent it. Each is cleaned
# once, by the record factory (:func:`worsaga.models.grade_record`):
# cleaning decodes entities, so a second pass reads a written "&lt;int&gt;"
# - by then "<int>" - as a tag and drops it.


def _range_text(item: dict[str, Any]) -> Any:
    direct = item.get("rangeformatted") or item.get("range")
    if direct:
        return direct
    minimum = item.get("grademin")
    maximum = item.get("grademax")
    if minimum not in (None, "") or maximum not in (None, ""):
        return f"{minimum or 0}-{maximum or ''}"
    return ""


def _grade_display(item: dict[str, Any]) -> Any:
    for key in ("gradeformatted", "grade_display", "grade", "graderaw"):
        value = item.get(key)
        if value not in (None, ""):
            return value
    return ""


def _grade_raw(item: dict[str, Any]) -> Any:
    return item.get("graderaw", item.get("grade", ""))


def _graded_at(item: dict[str, Any]) -> int | None:
    """Return the Unix epoch a grade was given, or None.

    Moodle's ``gradereport_user_get_grade_items`` reports this as
    ``gradedategraded`` on graded items; a couple of instances use
    ``gradedate`` / ``dategraded`` instead. A zero/absent value means "no
    grade date" and yields None so the derived ISO/display fields stay
    empty.
    """
    for key in ("gradedategraded", "gradedate", "dategraded"):
        ts = as_int(item.get(key))
        if ts:
            return ts
    return None


def _derive_status(
    item: dict[str, Any],
    grade_display: str,
    hidden: bool | None,
) -> tuple[str, bool]:
    excluded = as_bool(item.get("excluded"), False)
    contributes = as_bool(item.get("contributes_to_total"), None)
    if contributes is False:
        excluded = True

    lowered = grade_display.strip().lower()
    if hidden is True or lowered in {"hidden", "not released", "unreleased"}:
        return "unreleased", False
    if excluded:
        return "excluded", bool(grade_display)
    if lowered in {"-", "not graded", "not submitted"}:
        return "missing", False
    if not grade_display:
        return "unknown", False
    return "graded", True


def normalize_grade_items(
    payload: dict[str, Any],
    *,
    course_id: int,
    course_shortname: str = "",
) -> list[dict[str, Any]]:
    """Normalize Moodle grade report payloads into Worsaga grade records."""
    records: list[dict[str, Any]] = []
    usergrades = payload.get("usergrades", [])
    if not isinstance(usergrades, list):
        return records

    for usergrade in usergrades:
        items = usergrade.get("gradeitems", []) if isinstance(usergrade, dict) else []
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            item_name = (
                item.get("itemname")
                or item.get("name")
                or ("Course total" if item.get("itemtype") == "course" else "")
                or item.get("itemmodule")
                or item.get("itemtype")
                or "Grade item"
            )
            grade_display = _grade_display(item)
            hidden = as_bool(
                item.get("hidden", item.get("gradeishidden", item.get("ishidden"))),
                None,
            )
            # Judged on the grade as the record will show it.
            status, graded = _derive_status(
                item, clean_text(grade_display), hidden,
            )
            contributes = as_bool(item.get("contributes_to_total"), None)
            if contributes is None and item.get("excluded") not in (None, ""):
                contributes = not bool(as_bool(item.get("excluded"), False))

            records.append(
                grade_record(
                    course_id=course_id,
                    course_shortname=course_shortname,
                    item_id=_item_id(item),
                    item_name=str(item_name),
                    category=str(
                        item.get("categoryname")
                        or item.get("itemmodule")
                        or item.get("itemtype")
                        or ""
                    ),
                    grade_raw=_grade_raw(item),
                    grade_display=grade_display,
                    percentage=_parse_percentage(item),
                    weight=_parse_weight(item),
                    range_text=_range_text(item),
                    feedback=item.get("feedback") or item.get("feedbackformatted") or "",
                    graded=graded,
                    graded_at=_graded_at(item),
                    hidden=hidden,
                    contributes_to_total=contributes,
                    status=status,
                )
            )
    return records


def _course_targets(
    client: MoodleClient,
    course_id: int | None,
    courses: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return the enrolled course records this request covers.

    An id outside the enrolment list is a not-found failure, never a
    synthesised target: fabricating one used to send an unknown id to the
    gradebook endpoint and label whatever came back with the bare id.

    *courses* reuses an enrolled-course list the caller already has.
    """
    if courses is None:
        courses = client.get_courses()
    if course_id is None:
        return courses
    for course in courses:
        if as_int(course.get("id")) == course_id:
            return [course]
    raise CourseNotFoundError(course_id)


#: How the codes begin that Moodle answers with when the account may not
#: see a gradebook. Any other failure is not called a refusal.
_REFUSALS = (
    "nopermission", "notingroup", "accessdenied", "usernotenrolled",
    "notenrolled", "cannotview", "required_capability",
)


def _item_id(item: dict[str, Any]) -> int | None:
    """Return the id Moodle gave a grade item, or None for what is not one.

    Read as an int, ``true`` was item 1 and 1.8 was too, and took the place
    of the grade that had that id.
    """
    given = item.get("id") or item.get("itemid")
    if isinstance(given, str) and len(given) < 19 and given.isascii() and (
        given.isdigit()
    ):
        given = int(given)
    if isinstance(given, bool) or not isinstance(given, int):
        return None
    return given if 0 < given < 10**18 else None


def _is_a_grade_item(item: Any) -> bool:
    """Whether *item* says which grade item it is, by its id or in words.

    Moodle gives each one an id and a type. A grade with neither would be
    listed as "Grade item", and stand in the cache for no grade there is.
    """
    return isinstance(item, dict) and (_item_id(item) is not None or any(
        isinstance(item.get(key), str) and clean_text(item[key])
        for key in ("itemname", "name", "itemtype", "itemmodule")
    ))


def _is_a_gradebook(payload: Any) -> bool:
    """Whether Moodle's reply has the lists a gradebook is read from.

    Empty ones are a gradebook with nothing in it. Without them there is
    no telling, and "no grades" would be a guess: one a sync acts on, by
    forgetting the grades it holds for a course it takes to have none.
    """
    users = payload.get("usergrades") if isinstance(payload, dict) else None
    return isinstance(users, list) and all(
        isinstance(user, dict) and isinstance(user.get("gradeitems"), list)
        and all(_is_a_grade_item(item) for item in user["gradeitems"])
        for user in users
    )


def no_gradebook_read(result: dict[str, Any]) -> dict[str, Any] | None:
    """Return the error for a collection that read not one gradebook, or None.

    *result* is from :func:`collect_grades`. An empty list of grades would
    say that there are none. ``error`` and ``error_code``, for every
    surface that would otherwise show that list.
    """
    warnings = result.get("warnings") or []
    if not warnings or len(warnings) != result.get("courses"):
        return None
    # Of several reasons, first the one that is the site's own decision, for
    # every course there is, and then one that trying again may cure.
    first = min(warnings, key=lambda w: (
        w.get("failure_class") != "service_disabled", bool(w.get("refused")),
    ))
    message = str(first.get("message") or "")
    reason = first.get("failure_class")
    if reason != "service_disabled":
        # That one is a message of its own, and nothing is added to it.
        message = (
            "Moodle does not allow this account to view its gradebook in "
            f"{'any' if len(warnings) > 1 else 'this'} course: {message}"
            if first.get("refused")
            else f"no gradebook could be read: {message}"
        )
    return {
        "error": message,
        "error_code": "moodle_error" if reason == "other" else reason,
    }


def collect_grades(
    client: MoodleClient,
    course_id: int | None = None,
    *,
    on_progress: ProgressCallback | None = None,
    courses: list[dict[str, Any]] | None = None,
    raise_failure: bool = True,
) -> dict[str, Any]:
    """Return normalized grade records plus non-fatal warnings.

    The per-course gradebook fetch fans out concurrently (see
    :func:`worsaga.concurrency.run_parallel`); results are reassembled in
    course order, then sorted, so output is deterministic. Per-course
    permission failures stay non-fatal warnings attributed to their own
    course when *course_id* is not given; for a single named course the
    fetch error still propagates, unless *raise_failure* is False, and then
    it is a warning like any other (see :func:`no_gradebook_read`), but for
    the course not being there at all.
    ``on_progress`` (default silent) reports one completed course at a time.

    *courses* reuses an enrolled-course list the caller already fetched
    (a sync run does) instead of listing them again.
    """
    records: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    targets = _course_targets(client, course_id, courses)

    def _fetch_course(course: dict[str, Any]) -> dict[str, Any]:
        cid = as_int(course.get("id"), 0) or 0
        shortname = str(course.get("shortname") or cid)
        try:
            payload = client.get_user_grade_items(cid)
            if not _is_a_gradebook(payload):
                raise MoodleResponseError(
                    "Moodle sent a gradebook Worsaga cannot read.",
                )
            return {"records": normalize_grade_items(
                payload, course_id=cid, course_shortname=shortname,
            )}
        except MoodleWriteAttemptError:
            raise
        except Exception as exc:
            if course_id is not None and (
                raise_failure or isinstance(exc, CourseNotFoundError)
            ):
                raise
            return {"warning": {
                "course_id": cid,
                "course_shortname": shortname,
                "message": str(exc),
                # Carried alongside the human message so a caller that has
                # to decide what a run of failures *means* (see
                # :func:`worsaga.sync.collect_snapshots`) never has to
                # string-match a localised error.
                "failure_class": classify_failure(exc),
                # Whether Moodle itself said no, rather than nothing usable
                # having come back.
                "refused": isinstance(exc, MoodleRequestError) and str(
                    exc.errorcode or "",
                ).lower().startswith(_REFUSALS),
            }}

    for outcome in run_parallel(
        targets,
        _fetch_course,
        label_fn=lambda c: str(c.get("shortname") or c.get("id") or ""),
        on_progress=on_progress,
    ):
        if "records" in outcome:
            records.extend(outcome["records"])
        elif "warning" in outcome:
            warnings.append(outcome["warning"])
    records.sort(key=lambda r: (r["course_shortname"], r["item_name"], r["item_id"] or 0))
    return {"grades": records, "warnings": warnings, "courses": len(targets)}


def get_grades(client: MoodleClient, course_id: int | None = None) -> list[dict[str, Any]]:
    """Return normalized grade records for one course or all enrolled courses."""
    return collect_grades(client, course_id=course_id)["grades"]


def get_grade_summary(
    client: MoodleClient,
    course_id: int | None = None,
    *,
    on_progress: ProgressCallback | None = None,
    raise_failure: bool = True,
) -> dict[str, Any]:
    """Return aggregate grade status counts and course total entries."""
    result = collect_grades(
        client, course_id=course_id, on_progress=on_progress,
        raise_failure=raise_failure,
    )
    records = result["grades"]
    counts = Counter(record.get("status", "unknown") for record in records)
    totals = [
        record
        for record in records
        if record.get("item_name", "").strip().lower() in {"course total", "total"}
        or record.get("category", "").strip().lower() == "course"
    ]
    return {
        "course_id": course_id,
        "total_items": len(records),
        "status_counts": dict(sorted(counts.items())),
        "course_totals": totals,
        "warnings": result["warnings"],
        "courses": result["courses"],
    }
