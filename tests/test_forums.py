"""Tests for forums and updates."""

from unittest.mock import Mock, patch

import pytest

from worsaga.client import CourseNotFoundError, ForumNotFoundError
from worsaga.forums import (
    get_course_forums,
    get_forum_discussions,
    get_latest_updates,
    is_announcement_forum,
    normalize_forum_discussions,
    normalize_forums,
)


def test_is_announcement_forum_matches_common_names():
    assert is_announcement_forum("Announcements")
    assert is_announcement_forum("News Forum")
    assert not is_announcement_forum("Seminar chat")


def test_normalize_forums_sorts_announcements_first():
    result = normalize_forums(
        {
            "forums": [
                {"id": 2, "course": 1, "name": "Seminar", "type": "general"},
                {"id": 1, "course": 1, "name": "Announcements", "type": "news"},
            ],
        },
        course_id=1,
    )
    assert [forum["forum_id"] for forum in result] == [1, 2]
    assert result[0]["is_announcement"] is True


def test_moodles_own_announcements_forum_is_one_whatever_its_name():
    records = normalize_forums({"forums": [
        {"id": 1, "name": "Discussion", "type": "general"},
        {"id": 2, "name": "Messages from the course team", "type": "news"},
    ]}, course_id=1)
    assert [(r["forum_id"], r["is_announcement"]) for r in records] == [
        (2, True), (1, False),
    ]


def test_normalize_forums_accepts_raw_moodle_list_payload():
    result = normalize_forums(
        [{"id": 1, "course": 1, "name": "Announcements"}],
        course_id=1,
    )
    assert len(result) == 1
    assert result[0]["forum_id"] == 1


def test_normalize_forum_discussions_sorts_latest_first():
    result = normalize_forum_discussions(
        {
            "discussions": [
                {"discussion": 1, "name": "Old", "timemodified": 10},
                {"discussion": 2, "name": "New", "timemodified": 20, "numunread": 3},
            ],
        },
        course_id=1,
        forum_id=5,
        forum_name="Announcements",
        base_url="https://moodle.example.com",
    )
    assert [row["discussion_id"] for row in result] == [2, 1]
    assert result[0]["unread_count"] == 3
    assert result[0]["view_url"].endswith("discuss.php?d=2")


class FakeForumClient:
    base_url = "https://moodle.example.com"

    def __init__(self):
        self.courses = [{"id": 1, "shortname": "ECON101"}]

    def get_courses(self):
        return self.courses

    def get_forums_by_courses(self, course_ids):
        return {"forums": [{"id": 5, "course": 1, "name": "Announcements"}]}

    def _get_forum_discussions(self, forum_id):
        return {"discussions": [{"discussion": 9, "name": "Update", "timemodified": 1000}]}


def test_get_forum_discussions_degrades_on_forum_failure():
    client = FakeForumClient()
    client._get_forum_discussions = Mock(side_effect=RuntimeError("denied"))
    assert get_forum_discussions(client, 1) == []


def test_forum_outside_the_course_is_not_fabricated():
    """An unknown forum id used to become a placeholder forum record.

    The fabricated entry carried the caller's id straight through to
    ``mod_forum_get_forum_discussions``; the course's forum list is already
    in hand, so the id is now checked against it first.
    """
    client = FakeForumClient()
    client._get_forum_discussions = Mock(
        side_effect=AssertionError("must not fetch"),
    )
    with pytest.raises(ForumNotFoundError) as exc_info:
        get_forum_discussions(client, 1, forum_id=6666)
    assert exc_info.value.forum_id == 6666
    assert exc_info.value.course_id == 1


def test_latest_updates_refuses_a_non_enrolled_course():
    client = FakeForumClient()
    client.get_forums_by_courses = Mock(side_effect=AssertionError("must not fetch"))
    with pytest.raises(CourseNotFoundError):
        get_latest_updates(client, course_id=999999)


def test_get_latest_updates_filters_by_since_days():
    with patch("time.time", return_value=1000 + 86400):
        updates = get_latest_updates(FakeForumClient(), since_days=1)
    assert len(updates) == 1
    assert updates[0]["course_shortname"] == "ECON101"


class TestOnlyTheListingsOwnForumsAreAskedAbout:
    """A forum id goes to Moodle on trust; the course's listing vouches for it.

    The listing was asked for the requested courses only. A forum it puts
    in any other course, or one without an id that can name a forum, is
    an inconsistent answer, and its discussions are not asked for.
    """

    FORUMS = [
        {"id": 5, "course": 1, "name": "Announcements"},
        {"id": 6, "course": 77, "name": "Elsewhere"},
        {"course": 1, "name": "No id"},
        {"id": 0, "course": 1, "name": "Zero"},
        {"id": -3, "course": 1, "name": "Negative"},
    ]

    def _client(self, forums):
        client = FakeForumClient()
        client.get_forums_by_courses = lambda course_ids: {"forums": forums}
        asked = []

        def discussions(forum_id):
            asked.append(forum_id)
            return {"discussions": []}

        client._get_forum_discussions = discussions
        return client, asked

    def test_one_course_s_discussions(self):
        client, asked = self._client(self.FORUMS)
        get_forum_discussions(client, 1)
        assert asked == [5]

    def test_a_forum_the_course_does_not_hold_is_not_found(self):
        client, asked = self._client(self.FORUMS)
        with pytest.raises(ForumNotFoundError):
            get_forum_discussions(client, 1, forum_id=6)
        assert asked == []

    def test_recent_updates(self):
        client, asked = self._client(self.FORUMS)
        with patch("time.time", return_value=1000 + 86400):
            get_latest_updates(client, since_days=1)
        assert asked == [5]

    def test_a_batched_listing_must_say_which_course(self):
        # Asked about two courses at once, a forum that does not say
        # which one it is in is vouched for by neither.
        client, asked = self._client([
            {"id": 5, "course": 1, "name": "Announcements"},
            {"id": 8, "name": "Somewhere"},
        ])
        client.courses = [
            {"id": 1, "shortname": "ECON101"}, {"id": 2, "shortname": "STAT120"},
        ]
        with patch("time.time", return_value=1000 + 86400):
            get_latest_updates(client, since_days=1)
        assert asked == [5]

    #: Entries whose ids name nothing as Moodle sent them. Read leniently,
    #: the first two became forums 1 and 3, and the course of the next
    #: five became the one course asked about.
    NOT_IDS = {
        "a flag for an id": {"id": True, "course": 1, "name": "Flag"},
        "a fraction for an id": {"id": 3.5, "course": 1, "name": "Fraction"},
        "a flag for a course": {"id": 7, "course": True, "name": "Flag"},
        "no course": {"id": 8, "name": "Nowhere"},
        "course zero": {"id": 9, "course": 0, "name": "Zero"},
        "a fraction for a course": {"id": 10, "course": 1.0, "name": "Fraction"},
        "a course that is not digits": {"id": 11, "course": "1a", "name": "Odd"},
        "a negative course": {"id": 12, "course": -1, "name": "Negative"},
        "not a forum at all": "Announcements",
    }

    @pytest.mark.parametrize("stray", list(NOT_IDS.values()), ids=list(NOT_IDS))
    def test_ids_are_read_as_moodle_sent_them(self, stray):
        listing = [{"id": 5, "course": 1, "name": "Announcements"}, stray]
        client, asked = self._client(listing)
        get_forum_discussions(client, 1)
        assert asked == [5]
        # Nor is it shown as one of the course's forums.
        client, _ = self._client(listing)
        assert [f["forum_id"] for f in get_course_forums(client, 1)] == [5]

    def test_each_course_s_own_answer_is_checked_against_that_course(self):
        # The batched call fails and each course is asked on its own. An
        # answer about course 1 that puts a forum in course 2 is as
        # inconsistent as any other, although course 2 is enrolled too.
        client, asked = self._client([])
        client.courses = [
            {"id": 1, "shortname": "ECON101"}, {"id": 2, "shortname": "STAT120"},
        ]

        def forums(course_ids):
            if course_ids == [1]:
                return {"forums": [
                    {"id": 5, "course": 1, "name": "Announcements"},
                    {"id": 6, "course": 2, "name": "Announcements"},
                ]}
            if course_ids == [2]:
                return {"forums": [{"id": 7, "course": 2, "name": "Seminar"}]}
            raise RuntimeError("the batched listing was refused")

        client.get_forums_by_courses = forums
        with patch("time.time", return_value=1000 + 86400):
            get_latest_updates(client, since_days=1)
        assert sorted(asked) == [5, 7]


def test_get_latest_updates_batches_forum_discovery():
    client = FakeForumClient()
    client.courses = [{"id": 1, "shortname": "ECON101"}, {"id": 2, "shortname": "STAT120"}]
    seen = []

    def _forums(course_ids):
        seen.append(course_ids)
        return {
            "forums": [
                {"id": 5, "course": 1, "name": "Announcements"},
                {"id": 6, "course": 2, "name": "Announcements"},
            ],
        }

    client.get_forums_by_courses = _forums
    with patch("time.time", return_value=1000 + 86400):
        updates = get_latest_updates(client, since_days=1)
    assert seen == [[1, 2]]
    assert len(updates) == 2
