"""Notification and message readers."""

from __future__ import annotations

import time
from typing import Any

from worsaga.client import MoodleClient
from worsaga.models import as_bool, as_int, notification_record


def _sender(payload: dict[str, Any]) -> str:
    """Return a display name for a message/notification sender.

    Prefers the sender's full name. ``message_popup_get_popup_notifications``
    on many Moodle instances returns only a numeric ``useridfrom`` and no
    name field, which left the notifications "Sender" column blank; fall
    back to a ``User <id>`` label from ``useridfrom`` (or ``userfromid``) in
    that case, and finally to an empty string. A nested ``userfrom`` object
    (``{"fullname": ...}``) is also honoured.
    """
    userfrom = payload.get("userfrom")
    nested_name = userfrom.get("fullname") if isinstance(userfrom, dict) else None
    name = str(
        payload.get("userfromfullname")
        or payload.get("fromfullname")
        or nested_name
        or payload.get("sender")
        or (userfrom if isinstance(userfrom, str) else "")
        or ""
    ).strip()
    if name:
        return name
    for id_key in ("useridfrom", "userfromid"):
        uid = as_int(payload.get(id_key))
        if uid and uid > 0:
            return f"User {uid}"
    return ""


def normalize_notifications(payload: dict[str, Any] | list[Any]) -> list[dict[str, Any]]:
    """Normalize Moodle popup notification payloads."""
    notifications = payload.get("notifications", []) if isinstance(payload, dict) else payload
    records: list[dict[str, Any]] = []
    for item in notifications if isinstance(notifications, list) else []:
        if not isinstance(item, dict):
            continue
        records.append(
            notification_record(
                notification_id=item.get("id", item.get("notificationid", "")),
                notification_type=str(item.get("notificationtype") or item.get("type") or "notification"),
                subject=item.get("subject") or item.get("smallmessage") or "",
                body=item.get("fullmessagehtml") or item.get("fullmessage") or item.get("contexturlname") or "",
                sender=_sender(item),
                course_id=as_int(item.get("courseid")),
                created_at=as_int(item.get("timecreated", item.get("created"))),
                read=as_bool(item.get("read"), None),
                view_url=str(item.get("contexturl") or ""),
            )
        )
    records.sort(key=lambda r: r["created_at"] or 0, reverse=True)
    return records


def normalize_messages(payload: dict[str, Any] | list[Any]) -> list[dict[str, Any]]:
    """Normalize Moodle message payloads."""
    messages = payload.get("messages", []) if isinstance(payload, dict) else payload
    records: list[dict[str, Any]] = []
    for item in messages if isinstance(messages, list) else []:
        if not isinstance(item, dict):
            continue
        records.append(
            notification_record(
                notification_id=item.get("id", item.get("messageid", "")),
                notification_type="message",
                subject=item.get("subject") or item.get("smallmessage") or "Message",
                body=item.get("fullmessagehtml") or item.get("fullmessage") or item.get("text") or "",
                sender=_sender(item),
                course_id=as_int(item.get("courseid")),
                created_at=as_int(item.get("timecreated", item.get("created"))),
                read=as_bool(item.get("read"), None),
                view_url=str(item.get("contexturl") or ""),
            )
        )
    records.sort(key=lambda r: r["created_at"] or 0, reverse=True)
    return records


#: The component Moodle's forum module names on the notifications it
#: sends: one for a post in a discussion the user follows, or one digest
#: of several.
FORUM_NOTIFICATION_COMPONENT = "mod_forum"


def is_forum_notification(item: Any) -> bool:
    """Whether a raw popup notification says the forum module sent it.

    Moodle's popup payload names the ``component`` that generated each
    notification. For a forum post that is ``mod_forum``, and the record
    is the post in miniature: its subject, its author, the opening of its
    text, and a link to the discussion. That makes it forum content
    arriving by another door, which is why a caller may want it kept
    apart from a notification that an assignment is due.

    Only what the record itself says is used. One that names no
    component, or a different one, is not a forum post as far as anything
    in it can show, and is left with the rest.
    """
    if not isinstance(item, dict):
        return False
    component = str(item.get("component") or "").strip().lower()
    return component == FORUM_NOTIFICATION_COMPONENT


def _unread(records: list[dict[str, Any]], unread_only: bool) -> list[dict[str, Any]]:
    if not unread_only:
        return records
    return [record for record in records if record.get("read") is not True]


def get_notifications(client: MoodleClient, unread_only: bool = False) -> list[dict[str, Any]]:
    """Return popup notifications without marking them read.

    *unread_only* is applied here, to what came back: Moodle's function has
    no read-state filter to ask for. The newest 100 notifications are
    fetched either way, so an unread one older than those is not returned.
    """
    payload = client.get_popup_notifications(unread_only=unread_only)
    return _unread(normalize_notifications(payload), unread_only)


def get_notifications_without_forum_posts(
    client: MoodleClient, unread_only: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Return the notifications the forum module did not send, and how many it did.

    The same read as :func:`get_notifications`, for a caller that may be
    shown notifications but not forum content. The second value counts
    the records left out - after the same *unread_only* rule, so it is
    the number that would otherwise have been in the list - and nothing
    else about them is returned. See :func:`is_forum_notification` for
    how one is recognised.

    The records left out are counted and never built. Building one reads
    its timestamp, its sender and its text, and a record that cannot be
    built - a timestamp no calendar holds - raises. One the caller was
    never going to be shown must not cost them the ones they were.
    """
    payload = client.get_popup_notifications(unread_only=unread_only)
    items = payload.get("notifications", []) if isinstance(payload, dict) else payload
    items = items if isinstance(items, list) else []
    kept = [item for item in items if not is_forum_notification(item)]
    from_forums = sum(
        1 for item in items
        if is_forum_notification(item)
        # The whole of the unread rule, applied to the one field it reads.
        and not (unread_only and as_bool(item.get("read"), None) is True)
    )
    return _unread(normalize_notifications(kept), unread_only), from_forums


def get_messages(client: MoodleClient, since_days: int | None = None) -> list[dict[str, Any]]:
    """Return inbox messages without marking them read.

    *since_days* is applied here, to what came back: Moodle's function has
    no time filter to ask for. The newest 100 messages are fetched either
    way, so a window holding more than that returns only its newest 100.
    """
    since_time = None
    if since_days is not None:
        since_time = int(time.time()) - since_days * 86400
    payload = client.get_messages(since_time=since_time)
    records = normalize_messages(payload)
    if since_time is not None:
        records = [
            record for record in records
            if record.get("created_at") is not None and record["created_at"] >= since_time
        ]
    return records
