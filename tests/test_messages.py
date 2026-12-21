"""Tests for notifications and messages."""

from unittest.mock import Mock

import pytest

from worsaga.messages import (
    _sender,
    get_messages,
    get_notifications,
    get_notifications_without_forum_posts,
    is_forum_notification,
    normalize_messages,
    normalize_notifications,
)


def test_normalize_notifications_sorts_and_cleans():
    result = normalize_notifications({
        "notifications": [
            {
                "id": 1,
                "subject": "Older",
                "fullmessagehtml": "<p>Old</p>",
                "timecreated": 10,
                "read": 1,
            },
            {
                "id": 2,
                "subject": "Newer",
                "fullmessagehtml": "<p>New</p>",
                "timecreated": 20,
                "read": 0,
                "userfromfullname": "Tutor",
            },
        ],
    })
    assert [row["id"] for row in result] == [2, 1]
    assert result[0]["body_preview"] == "New"
    assert result[0]["read"] is False
    assert result[0]["sender"] == "Tutor"


def test_normalize_messages_accepts_list_payload():
    result = normalize_messages([
        {
            "messageid": "m1",
            "smallmessage": "Hello",
            "fullmessage": "Body",
            "timecreated": 10,
            "fromfullname": "Tutor",
        },
    ])
    assert result[0]["id"] == "m1"
    assert result[0]["type"] == "message"
    assert result[0]["subject"] == "Hello"


def test_get_notifications_filters_unread_locally():
    client = Mock()
    client.get_popup_notifications.return_value = {
        "notifications": [
            {"id": 1, "subject": "Read", "read": 1},
            {"id": 2, "subject": "Unread", "read": 0},
        ],
    }
    result = get_notifications(client, unread_only=True)
    assert [row["subject"] for row in result] == ["Unread"]


def test_sender_prefers_full_name():
    assert _sender({"userfromfullname": "Dr Avery Demo"}) == "Dr Avery Demo"
    assert _sender({"fromfullname": "Prof Riley Sample"}) == "Prof Riley Sample"
    assert _sender({"userfrom": {"fullname": "Nested Name"}}) == "Nested Name"


def test_sender_falls_back_to_user_id_label_when_name_absent():
    # message_popup_get_popup_notifications on many instances returns only a
    # numeric useridfrom and no name field, which left the Sender column
    # blank (Issue 3). Fall back to a "User <id>" label rather than "".
    assert _sender({"useridfrom": 4242}) == "User 4242"
    assert _sender({"userfromid": 77}) == "User 77"


def test_sender_omitted_when_nothing_identifies_the_sender():
    assert _sender({}) == ""
    # A zero/negative id is not a real user and must not become "User 0".
    assert _sender({"useridfrom": 0}) == ""


def test_notification_sender_uses_userfromfullname_when_present():
    # A realistic popup payload where the sender's name IS populated.
    result = normalize_notifications({
        "notifications": [
            {"id": 1, "subject": "Assignment due", "useridfrom": 55,
             "userfromfullname": "Course Team", "timecreated": 30},
        ],
    })
    assert result[0]["sender"] == "Course Team"


def test_notification_sender_falls_back_to_user_id_label():
    # A realistic popup payload where ONLY the numeric useridfrom is present.
    result = normalize_notifications({
        "notifications": [
            {"id": 2, "subject": "New material", "useridfrom": 4242,
             "timecreated": 20},
        ],
    })
    assert result[0]["sender"] == "User 4242"


def test_get_messages_filters_since_locally():
    client = Mock()
    client.get_messages.return_value = {
        "messages": [
            {"id": 1, "smallmessage": "Old", "timecreated": 10},
            {"id": 2, "smallmessage": "New", "timecreated": 100},
        ],
    }
    result = get_messages(client, since_days=1)
    # The exact cutoff depends on current time, so a very old fixture is filtered.
    assert result == []


# ── Forum posts that arrive as notifications ─────────────────────


@pytest.mark.parametrize(
    "item,expected",
    [
        ({"component": "mod_forum", "eventtype": "posts"}, True),
        ({"component": "mod_forum", "eventtype": "digests"}, True),
        ({"component": " MOD_Forum "}, True),
        ({"component": "mod_assign", "eventtype": "assign_notification"}, False),
        # Says nothing about where it came from: not ours to guess.
        ({"subject": "Re: Question 4"}, False),
        ({"component": ""}, False),
        ({"component": None}, False),
        ({"component": "mod_forumng"}, False),
        ("mod_forum", False),
        (None, False),
    ],
)
def test_a_forum_notification_is_one_that_names_the_forum_module(item, expected):
    assert is_forum_notification(item) is expected


def _mixed_notifications():
    return {"notifications": [
        {"id": 1, "component": "mod_assign", "subject": "Due soon",
         "timecreated": 10, "read": False},
        {"id": 2, "component": "mod_forum", "eventtype": "posts",
         "subject": "Re: Question 4", "fullmessage": "Has anyone solved it?",
         "userfromfullname": "A. Student", "timecreated": 20, "read": False},
        {"id": 3, "component": "mod_forum", "eventtype": "digests",
         "subject": "Forum digest", "timecreated": 30, "read": True},
        {"id": 4, "subject": "No origin given", "timecreated": 40, "read": False},
    ]}


def test_the_forum_modules_notifications_are_kept_apart_and_counted():
    client = Mock()
    client.get_popup_notifications.return_value = _mixed_notifications()

    records, from_forums = get_notifications_without_forum_posts(client)

    assert [row["id"] for row in records] == [4, 1]
    assert from_forums == 2
    client.get_popup_notifications.assert_called_once_with(unread_only=False)


def test_the_count_follows_the_unread_filter():
    """It is how many would otherwise have been in the list."""
    client = Mock()
    client.get_popup_notifications.return_value = _mixed_notifications()

    records, from_forums = get_notifications_without_forum_posts(
        client, unread_only=True,
    )

    assert [row["id"] for row in records] == [4, 1]
    assert from_forums == 1


@pytest.mark.parametrize("unread_only,expected", [(False, 2), (True, 1)])
def test_a_record_left_out_cannot_break_the_ones_that_are_kept(
    unread_only, expected,
):
    """A withheld record is counted, not built.

    Building one formats its timestamp, and Moodle can send one no
    calendar holds. That used to raise out of a read whose caller was
    never going to see the record.
    """
    payload = _mixed_notifications()
    for item in payload["notifications"]:
        if item.get("component") == "mod_forum":
            item["timecreated"] = 10 ** 18
    client = Mock()
    client.get_popup_notifications.return_value = payload

    records, from_forums = get_notifications_without_forum_posts(
        client, unread_only=unread_only,
    )

    assert [row["id"] for row in records] == [4, 1]
    assert from_forums == expected


def test_a_payload_that_is_a_bare_list_is_read_the_same_way():
    client = Mock()
    client.get_popup_notifications.return_value = (
        _mixed_notifications()["notifications"]
    )
    records, from_forums = get_notifications_without_forum_posts(client)
    assert [row["id"] for row in records] == [4, 1] and from_forums == 2


def test_the_plain_reader_still_returns_everything():
    client = Mock()
    client.get_popup_notifications.return_value = _mixed_notifications()
    assert [row["id"] for row in get_notifications(client)] == [4, 3, 2, 1]


class TestTheLimitIsSaidWhereTheFilterIsOffered:
    """Both filters run here, over the newest 100 Moodle returns.

    Neither function Moodle offers can be asked for unread notifications
    only, or for messages since a time, so what a surface promises has
    to stop at what can be kept.
    """

    def test_the_notifications_option(self, capsys):
        from worsaga.cli import main

        with pytest.raises(SystemExit):
            main(["notifications", "--help"])
        text = " ".join(capsys.readouterr().out.split())
        assert "Only request unread notifications" not in text
        assert "the newest 100 are fetched either way" in text
        assert "an unread one older than those 100 is not shown" in text

    def test_the_messages_tool(self):
        pytest.importorskip("mcp")
        from worsaga import mcp_server

        text = " ".join((mcp_server.get_messages.__doc__ or "").split())
        assert "every message Moodle will return" not in text
        assert "The newest 100 messages are fetched" in text
        assert "not every message there is" in text
