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


#: The one request the forum reader makes for what people wrote: a
#: forum's discussions. What comes before it - the course list, and the
#: forums' names and descriptions - is not anybody's post.
_FORUM_POST_REQUEST = "_get_forum_discussions"


class _SaysSoBeforeForumPosts:
    """The client, calling *say_so* ahead of each request for forum posts.

    Everything else is the client's own. The forum reader needs the
    course list and then the courses' forums before it asks for a single
    discussion, and either can fail or come back empty; only the reader
    knows the moment that request begins, and this is how a caller is
    told at that moment and not on the way in. The reader makes those
    requests from several threads at once.
    """

    def __init__(self, client: Any, say_so: Callable[[], None]) -> None:
        self._client = client
        self._say_so = say_so

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._client, name)
        if name != _FORUM_POST_REQUEST:
            return attribute

        def _request(*args: Any, **kwargs: Any) -> Any:
            self._say_so()
            return attribute(*args, **kwargs)

        return _request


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
    before_protected_read: Callable[[], None] | None = None,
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

    *before_protected_read*, when given, is called immediately before
    each request for other people's writing - a forum's discussions, the
    notifications, the messages - and not before that. A caller with
    something to say once such a read begins says it there, and says
    nothing for a digest in which none did: a section that is withheld
    makes no request, and neither does the forum section when the course
    list or the forum list it starts from cannot be had or holds
    nothing, nor the notifications or the messages when the user id they
    are asked for by cannot be had. It is called once per request, and
    for the forum section from several threads at once, so a caller that
    means to act once keeps its own count under a lock.

    It is called as part of the read, so an exception it raises is that
    read's failure: the forum reader skips that forum, and the other two
    sections become a warning. A caller whose own step can fail for a
    reason that is no reason to skip the read handles that itself.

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

    def _reading_other_peoples_writing() -> None:
        if before_protected_read is None:
            return
        # Notifications and messages are asked for by user id, and a
        # real client looks that up from the site first, by a request of
        # its own that can fail. Looked up here, so that the caller is
        # told only once nothing stands between it and the read. A
        # client with no such lookup has nothing to settle.
        getattr(client, "userid", None)
        before_protected_read()

    def _updates() -> list[dict[str, Any]]:
        # Not on the way in: the reader may still have the course list
        # to fetch, and the forums to find, and without them it asks for
        # no discussion at all.
        reader = client if before_protected_read is None else (
            _SaysSoBeforeForumPosts(client, before_protected_read)
        )
        return get_latest_updates(reader, since_days=since_days, courses=courses)

    def _messages() -> list[dict[str, Any]]:
        _reading_other_peoples_writing()
        return get_messages(client, since_days=since_days)

    def _notifications() -> list[dict[str, Any]]:
        _reading_other_peoples_writing()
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
        ("updates", _updates),
        ("notifications", _notifications),
        ("messages", _messages),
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
