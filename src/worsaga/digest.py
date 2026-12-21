"""Live digest aggregation."""

from __future__ import annotations

from typing import Any, Callable, Mapping

from worsaga.assignments import get_assignments
from worsaga.client import MoodleClient, MoodleWriteAttemptError
from worsaga.concurrency import ProgressCallback
from worsaga.deadlines import get_upcoming_deadlines
from worsaga.forums import get_latest_updates
from worsaga.messages import (
    get_messages,
    get_notifications,
    get_notifications_without_forum_posts,
)

#: The digest's sections, in the order their sources run. The first two
#: are the user's own record; the other three read what other people
#: wrote.
DIGEST_SOURCES = ("deadlines", "assignments", "updates", "notifications", "messages")


def _safe_source(
    name: str,
    warnings: list[str],
    fn: Callable[[], Any],
    default: Any,
) -> Any:
    try:
        return fn()
    except MoodleWriteAttemptError:
        raise
    except Exception as exc:
        warnings.append(f"{name}: {exc}")
        return default


def get_digest(
    client: MoodleClient,
    *,
    since_days: int = 1,
    on_progress: ProgressCallback | None = None,
    withheld: Mapping[str, str] | None = None,
    forum_posts_withheld: str | None = None,
) -> dict[str, Any]:
    """Return a live digest; partial source failures become warnings.

    The five sources run in turn (each with its own internal per-course /
    per-forum concurrency, which is where the time goes). ``on_progress``
    (default silent) reports one completed source at a time so a caller can
    show liveness instead of a multi-second hang.

    A caller that may not be shown everything says so with the last two
    arguments; ``worsaga digest`` passes neither and its result is what
    it always was. *withheld* maps a section in :data:`DIGEST_SOURCES` to
    the reason it is not to be read: its source is not called at all, so
    no request is made for it, and its section is an empty list.
    *forum_posts_withheld*, when given, is the reason forum content is
    not to be shown: the notifications source then leaves out what the
    forum module sent (see
    :func:`worsaga.messages.get_notifications_without_forum_posts`).
    Either way the result gains a ``withheld`` entry mapping each
    affected section to its reason, with the number of notifications left
    out in front of theirs, so an empty section is never mistaken for a
    quiet week.

    The enrolled-course list is fetched **once** for the whole digest and
    handed to the three sources that need it. Each of them used to list the
    courses itself, so a digest opened with three identical
    ``core_enrol_get_users_courses`` requests for a list that has to be the
    same across the five sources anyway. A failure to list them is not
    fatal here: the sources fall back to their own lookup and report their
    own warnings, exactly as before.
    """
    warnings: list[str] = []
    not_read = {
        name: reason for name, reason in (withheld or {}).items()
        if name in DIGEST_SOURCES
    }
    left_out: dict[str, str] = dict(not_read)

    def _notifications() -> list[dict[str, Any]]:
        if forum_posts_withheld is None:
            return get_notifications(client)
        records, from_forums = get_notifications_without_forum_posts(client)
        if from_forums:
            left_out["notifications"] = (
                f"{from_forums} from the forum module left out: "
                f"{forum_posts_withheld}"
            )
        return records

    try:
        courses: list[dict[str, Any]] | None = client.get_courses()
    except Exception:
        courses = None
    sources: list[tuple[str, Callable[[], Any]]] = [
        ("deadlines",
         lambda: get_upcoming_deadlines(
             client, lookahead_days=max(1, since_days), courses=courses,
         )),
        ("assignments", lambda: get_assignments(client, courses=courses)),
        ("updates", lambda: get_latest_updates(
            client, since_days=since_days, courses=courses,
        )),
        ("notifications", _notifications),
        ("messages", lambda: get_messages(client, since_days=since_days)),
    ]
    collected: dict[str, Any] = {name: [] for name, _ in sources}
    to_read = [(name, fn) for name, fn in sources if name not in not_read]
    total = len(to_read)
    for index, (name, fn) in enumerate(to_read, start=1):
        collected[name] = _safe_source(name, warnings, fn, [])
        if on_progress is not None:
            on_progress(index, total, name)
    digest = {
        "since_days": since_days,
        "deadlines": collected["deadlines"],
        "assignments": collected["assignments"],
        "updates": collected["updates"],
        "notifications": collected["notifications"],
        "messages": collected["messages"],
        "warnings": warnings,
    }
    if left_out:
        digest["withheld"] = left_out
    return digest
