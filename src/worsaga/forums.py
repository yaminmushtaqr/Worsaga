"""Forum and update readers."""

from __future__ import annotations

import logging
import time
from typing import Any

from worsaga.assignments import _child_id
from worsaga.client import (
    CourseNotFoundError,
    ForumNotFoundError,
    MoodleClient,
    MoodleWriteAttemptError,
)
from worsaga.concurrency import ProgressCallback, run_parallel
from worsaga.models import as_bool, as_int, clean_text, forum_discussion_record

logger = logging.getLogger(__name__)

ANNOUNCEMENT_NAMES = {
    "announcements",
    "news forum",
    "general announcements",
    "course announcements",
}


def is_announcement_forum(name: str) -> bool:
    """Return True for common Moodle announcement forum names."""
    return clean_text(name).strip().lower() in ANNOUNCEMENT_NAMES


def normalize_forums(
    payload: dict[str, Any] | list[Any],
    *,
    course_id: int,
) -> list[dict[str, Any]]:
    """Normalize Moodle forum container payloads."""
    forums = payload.get("forums", []) if isinstance(payload, dict) else payload
    records: list[dict[str, Any]] = []
    for forum in forums if isinstance(forums, list) else []:
        if not isinstance(forum, dict):
            continue
        fid = as_int(forum.get("id"), 0) or 0
        name = clean_text(forum.get("name"))
        records.append({
            "course_id": as_int(forum.get("course"), course_id) or course_id,
            "forum_id": fid,
            "name": name,
            "type": str(forum.get("type") or ""),
            "intro": clean_text(forum.get("intro"), limit=180),
            "discussion_count": as_int(forum.get("numdiscussions")),
            # Moodle's own mark for it, whatever the course calls it.
            "is_announcement": (
                str(forum.get("type") or "").strip().lower() == "news"
                or is_announcement_forum(name)
            ),
        })
    records.sort(key=lambda r: (not r["is_announcement"], r["name"].lower(), r["forum_id"]))
    return records


class DiscussionListingError(ValueError):
    """A discussion reply that is not a listing of discussions."""


def _strict_discussions(payload: Any, forum_id: int) -> list[dict[str, Any]]:
    """Return the discussions *payload* lists, or raise if it lists none.

    A reply with no list of discussions in it (a warnings-only envelope,
    ``{}``, ``null``) is not a forum without discussions, and neither is
    a list whose entries have no id to tell them apart: the snapshot is
    keyed by that id, and every discussion without one would be the same
    discussion, numbered zero. The id is read as a forum's or an
    assignment's is (:func:`worsaga.assignments._child_id`).
    """
    discussions = payload.get("discussions") if isinstance(payload, dict) else None
    if not isinstance(discussions, list):
        raise DiscussionListingError(
            f"the reply for forum {forum_id} held no list of discussions, so "
            "it was not read as a forum with none"
        )
    unnamed = sum(
        1 for discussion in discussions
        if not isinstance(discussion, dict) or _child_id(
            discussion.get(
                "discussion", discussion.get("id", discussion.get("discussionid")),
            )
        ) is None
    )
    if unnamed:
        raise DiscussionListingError(
            f"the reply for forum {forum_id} listed {unnamed} "
            f"{'discussion' if unnamed == 1 else 'discussions'} without an id "
            "that names one, so no discussion was read from it"
        )
    return discussions


def normalize_forum_discussions(
    payload: dict[str, Any],
    *,
    course_id: int,
    forum_id: int,
    forum_name: str = "",
    base_url: str = "",
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Normalize Moodle forum discussion payloads.

    *strict* raises :class:`DiscussionListingError` for a reply that is
    not a listing of discussions (see :func:`_strict_discussions`), for a
    snapshot that must not be taken from one. Otherwise such a reply, or
    the entries in it that are not discussions, read as nothing.
    """
    if strict:
        discussions = _strict_discussions(payload, forum_id)
    else:
        discussions = (
            payload.get("discussions", []) if isinstance(payload, dict) else []
        )
    records: list[dict[str, Any]] = []
    for discussion in discussions if isinstance(discussions, list) else []:
        if not isinstance(discussion, dict):
            continue
        discussion_id = as_int(
            discussion.get("discussion", discussion.get("id", discussion.get("discussionid"))),
            0,
        ) or 0
        modified = as_int(
            discussion.get("timemodified", discussion.get("modified", discussion.get("modifiedat")))
        )
        created = as_int(discussion.get("created", discussion.get("timecreated")))
        view_url = (
            f"{base_url}/mod/forum/discuss.php?d={discussion_id}"
            if base_url and discussion_id
            else ""
        )
        records.append(
            forum_discussion_record(
                course_id=course_id,
                forum_id=forum_id,
                forum_name=forum_name,
                discussion_id=discussion_id,
                name=discussion.get("name") or discussion.get("subject") or "",
                author=discussion.get("userfullname") or discussion.get("author") or "",
                created_at=created,
                modified_at=modified,
                unread_count=as_int(
                    discussion.get("numunread", discussion.get("unreadcount"))
                ),
                pinned=as_bool(discussion.get("pinned"), None),
                locked=as_bool(discussion.get("locked"), None),
                view_url=view_url,
            )
        )
    records.sort(key=lambda r: r["modified_at"] or r["created_at"] or 0, reverse=True)
    return records


class ForumListingError(ValueError):
    """A forum listing that named forums it could not vouch for."""


def listed_forums(
    client: MoodleClient,
    course_ids: list[int],
    *,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Ask for the forums of *course_ids*; return the ones the answer vouches for.

    Every reader of forum listings goes through here: the discussions
    request takes a forum id on trust, so the listing is the only thing
    that vouches for one. It vouches only for a forum it puts in one of
    *course_ids* - the courses asked about in this one call, not in some
    wider request it is part of - under ids that name a forum and a
    course. Both ids are read strictly from what Moodle sent, the way an
    assignment's are (:func:`worsaga.assignments._child_id`): ``true``,
    ``3.5``, a missing id, and zero or a negative name nothing, and are
    never read as 1, as 3, or as the course that was asked about.

    Any other entry is an inconsistent answer and is left out, with a
    warning. *strict* raises :class:`ForumListingError` instead, for a
    snapshot that must not be taken from part of an answer. So does a
    reply that holds no list of forums at all - ``{}``, a ``forums`` that
    is not a list, or no listing whatever: that is not an account with no
    forums, and a sync that took it for one recorded an empty baseline
    and then announced every discussion as new.
    """
    requested = {cid for cid in map(_child_id, course_ids) if cid}
    payload = client.get_forums_by_courses(list(course_ids))
    forums = payload.get("forums") if isinstance(payload, dict) else payload
    vouched: list[dict[str, Any]] = []
    refused = 0
    if not isinstance(forums, list):
        logger.warning("Moodle's forum listing was not a list of forums")
        forums, refused = [], 1
    for forum in forums:
        forum_id = parent = None
        if isinstance(forum, dict):
            forum_id = _child_id(forum.get("id"))
            parent = _child_id(forum.get("course"))
        if forum_id is not None and parent in requested:
            vouched.append({**forum, "id": forum_id, "course": parent})
            continue
        refused += 1
        logger.warning(
            "Moodle listed forum %r under course %r, which this request "
            "did not ask about or which names no forum; its discussions "
            "were not requested",
            forum.get("id") if isinstance(forum, dict) else forum,
            forum.get("course") if isinstance(forum, dict) else None,
        )
    if strict and refused:
        raise ForumListingError(
            f"the forum listing named {refused} "
            f"{'forum' if refused == 1 else 'forums'} in a course it was not "
            "asked about, or without an id that names one, so no forum "
            "was read from it"
        )
    return normalize_forums(vouched, course_id=0)


def get_course_forums(client: MoodleClient, course_id: int) -> list[dict[str, Any]]:
    """Return the forum containers a listing for *course_id* vouches for."""
    return listed_forums(client, [course_id])


def get_forum_discussions(
    client: MoodleClient,
    course_id: int,
    forum_id: int | None = None,
) -> list[dict[str, Any]]:
    """Return forum discussions for one forum or all course forums.

    A *forum_id* that is not one of the validated course's own forums
    raises :class:`ForumNotFoundError`. The course's forum list is already
    fetched here, so the check is free — and an unknown id is no longer
    fabricated into a placeholder forum whose id was then handed to Moodle.
    """
    forums = get_course_forums(client, course_id)
    if forum_id is not None:
        forums = [forum for forum in forums if forum["forum_id"] == forum_id]
        if not forums:
            raise ForumNotFoundError(forum_id, course_id=course_id)

    records: list[dict[str, Any]] = []
    for forum in forums:
        try:
            # An id from this course's own forum listing, never a caller's:
            # the client takes this one on trust.
            payload = client._get_forum_discussions(forum["forum_id"])
        except MoodleWriteAttemptError:
            raise
        except Exception as exc:
            logger.warning(
                "Moodle forum discussion fetch failed for forum %s: %s",
                forum["forum_id"],
                exc,
            )
            continue
        records.extend(
            normalize_forum_discussions(
                payload if isinstance(payload, dict) else {},
                course_id=course_id,
                forum_id=forum["forum_id"],
                forum_name=forum.get("name", ""),
                base_url=client.base_url,
            )
        )
    records.sort(key=lambda r: r["modified_at"] or r["created_at"] or 0, reverse=True)
    return records


def get_latest_updates(
    client: MoodleClient,
    course_id: int | None = None,
    *,
    since_days: int = 7,
    on_progress: ProgressCallback | None = None,
    courses: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return recent forum discussions across one or all courses.

    Forum containers are discovered in one batched call; each forum's
    discussions are then fetched concurrently (see
    :func:`worsaga.concurrency.run_parallel`), which is the slow part across
    many courses. Per-forum failures stay logged warnings and are skipped,
    and the final list is sorted newest-first, so output is deterministic
    regardless of completion order. ``on_progress`` (default silent) reports
    one completed forum at a time.

    *courses* reuses an enrolled-course list the caller already fetched
    (the digest does) instead of listing them again.
    """
    if courses is None:
        courses = client.get_courses()
    if course_id is not None:
        courses = [
            course for course in courses
            if as_int(course.get("id")) == course_id
        ]
        if not courses:
            raise CourseNotFoundError(course_id)
    cutoff = int(time.time()) - since_days * 86400
    course_ids = [
        cid for cid in (as_int(course.get("id"), 0) or 0 for course in courses)
        if cid
    ]
    course_names = {
        as_int(course.get("id"), 0) or 0: str(course.get("shortname") or course.get("id"))
        for course in courses
    }
    try:
        forums = listed_forums(client, course_ids)
    except MoodleWriteAttemptError:
        raise
    except Exception as exc:
        logger.warning("Moodle forum discovery failed for updates: %s", exc)
        forums = []
        for cid in course_ids:
            try:
                # Each answer is checked against its own question: one
                # course, not the whole list the failed call asked about.
                forums.extend(listed_forums(client, [cid]))
            except MoodleWriteAttemptError:
                raise
            except Exception as course_exc:
                logger.warning(
                    "Moodle forum discovery failed for course %s: %s",
                    cid,
                    course_exc,
                )

    def _fetch_forum(forum: dict[str, Any]) -> list[dict[str, Any]]:
        cid = as_int(forum.get("course_id"), 0) or 0
        try:
            # Likewise an id the course-scoped listing above returned.
            payload = client._get_forum_discussions(forum["forum_id"])
        except MoodleWriteAttemptError:
            raise
        except Exception as exc:
            logger.warning(
                "Moodle update fetch failed for forum %s: %s",
                forum.get("forum_id"),
                exc,
            )
            return []
        discussions = normalize_forum_discussions(
            payload if isinstance(payload, dict) else {},
            course_id=cid,
            forum_id=forum["forum_id"],
            forum_name=forum.get("name", ""),
            base_url=client.base_url,
        )
        recent: list[dict[str, Any]] = []
        for discussion in discussions:
            modified = discussion.get("modified_at") or discussion.get("created_at") or 0
            if modified >= cutoff:
                discussion = dict(discussion)
                discussion["course_shortname"] = course_names.get(cid, str(cid))
                recent.append(discussion)
        return recent

    updates: list[dict[str, Any]] = []
    for per_forum in run_parallel(
        forums,
        _fetch_forum,
        # Prefix the course short-code: most Moodle forums are all named
        # "Announcements", so the forum name alone tells the user nothing
        # about which course is being processed.
        label_fn=lambda f: (
            f"{course_names.get(as_int(f.get('course_id'), 0) or 0, '')}: "
            f"{clean_text(f.get('name')) or f.get('forum_id') or ''}"
        ).lstrip(": "),
        on_progress=on_progress,
    ):
        updates.extend(per_forum)
    updates.sort(key=lambda r: r["modified_at"] or r["created_at"] or 0, reverse=True)
    return updates
