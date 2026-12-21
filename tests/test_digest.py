"""Tests for live digest aggregation."""

import json
import threading
import urllib.parse
from unittest.mock import patch

import pytest

from worsaga.demo import DemoMoodleClient
from worsaga.digest import get_digest


class FakeDigestClient:
    pass


class CountingClient(DemoMoodleClient):
    """Offline client that counts the reads each orchestrator makes."""

    def __init__(self):
        super().__init__()
        self.counts: dict[str, int] = {}

    def _count(self, name: str) -> None:
        self.counts[name] = self.counts.get(name, 0) + 1

    def get_courses(self):
        self._count("get_courses")
        return super().get_courses()

    def get_assignments_by_courses(self, course_ids):
        self._count("get_assignments_by_courses")
        return super().get_assignments_by_courses(course_ids)

    def get_forums_by_courses(self, course_ids):
        self._count("get_forums_by_courses")
        return super().get_forums_by_courses(course_ids)

    def get_quizzes(self, course_ids=None):
        self._count("get_quizzes")
        return super().get_quizzes(course_ids)

    def get_user_grade_items(self, course_id):
        self._count("get_user_grade_items")
        return super().get_user_grade_items(course_id)


class TestRequestReduction:
    def test_digest_lists_the_enrolled_courses_once(self):
        client = CountingClient()
        get_digest(client, since_days=1)
        # Deadlines, assignments, and updates each used to discover the
        # course list for themselves: three identical requests for a list
        # that has to be the same across all five sources anyway.
        assert client.counts["get_courses"] == 1

    def test_digest_still_covers_every_source(self):
        client = CountingClient()
        digest = get_digest(client, since_days=30)
        assert digest["warnings"] == []
        assert digest["deadlines"]
        assert digest["assignments"]
        # The shared list did not narrow what any source could see.
        assert client.counts["get_assignments_by_courses"] >= 1
        assert client.counts["get_forums_by_courses"] >= 1

    def test_sync_lists_the_enrolled_courses_once(self, tmp_path):
        from worsaga.sync import run_sync

        client = CountingClient()
        result = run_sync(client, cache_path=tmp_path / "cache.db")
        assert result["outcome"] == "success"
        # Course discovery, grades, files, and forums shared one list.
        assert client.counts["get_courses"] == 1

    def test_a_failed_course_list_falls_back_per_source(self):
        class _NoCourses(DemoMoodleClient):
            def get_courses(self):
                raise RuntimeError("course list unavailable")

        digest = get_digest(_NoCourses(), since_days=1)
        # Each source reports its own failure exactly as it did before.
        assert digest["deadlines"] == []
        assert any("course list unavailable" in w for w in digest["warnings"])

    @pytest.mark.parametrize("source", [
        "get_upcoming_deadlines", "get_assignments", "get_latest_updates",
    ])
    def test_each_course_taking_source_accepts_a_shared_list(self, source):
        import inspect

        import worsaga.digest as digest_module

        signature = inspect.signature(getattr(digest_module, source))
        assert "courses" in signature.parameters


def test_digest_combines_sources_and_warnings():
    with patch("worsaga.digest.get_upcoming_deadlines", return_value=[{"name": "Due"}]), \
         patch("worsaga.digest.get_assignments", side_effect=RuntimeError("assignments denied")), \
         patch("worsaga.digest.get_latest_updates", return_value=[{"name": "Announcement"}]), \
         patch("worsaga.digest.get_notifications", return_value=[]), \
         patch("worsaga.digest.get_messages", return_value=[{"subject": "Hi"}]):
        digest = get_digest(FakeDigestClient(), since_days=1)

    assert digest["deadlines"] == [{"name": "Due"}]
    assert digest["assignments"] == []
    assert digest["updates"] == [{"name": "Announcement"}]
    assert digest["messages"] == [{"subject": "Hi"}]
    assert digest["warnings"] == ["assignments: assignments denied"]


class TestWithheldSections:
    """A caller that may not be shown everything; the command line passes
    neither argument and is unaffected."""

    def _counting(self):
        class _Client(CountingClient):
            def __init__(self):
                super().__init__()
                # The forum reader asks for discussions on several threads.
                self._one_at_a_time = threading.Lock()

            def _get_forum_discussions(self, forum_id):
                with self._one_at_a_time:
                    self._count("get_forum_discussions")
                return super()._get_forum_discussions(forum_id)

            def get_popup_notifications(self, unread_only=False):
                self._count("get_popup_notifications")
                return super().get_popup_notifications(unread_only=unread_only)

            def get_messages(self, since_time=None):
                self._count("get_messages")
                return super().get_messages(since_time=since_time)

        return _Client()

    _READS = (
        "get_forums_by_courses", "get_forum_discussions",
        "get_popup_notifications", "get_messages",
    )

    def test_a_caller_is_told_before_each_read_of_other_peoples_writing(self):
        client = self._counting()
        told = []
        one_at_a_time = threading.Lock()

        def _told():
            with one_at_a_time:
                told.append(tuple(client.counts.get(name, 0) for name in self._READS))

        get_digest(client, since_days=30, before_protected_read=_told)

        discussions = client.counts["get_forum_discussions"]
        assert discussions >= 1
        # Once per request: each forum's discussions, the notifications,
        # the messages.
        assert len(told) == discussions + 2
        # The forum list was read before the first call, and is nobody's
        # post; no discussion had been asked for yet.
        assert told[0] == (1, 0, 0, 0)
        for forums, asked, notifications, messages in told[:discussions]:
            assert forums == 1 and asked < discussions
            assert notifications == messages == 0
        assert told[-2:] == [(1, discussions, 0, 0), (1, discussions, 1, 0)]

    def test_a_caller_is_not_told_of_a_read_that_never_starts(self):
        """Withheld sections, and a forum section with no course list."""
        told = []
        get_digest(
            self._counting(), since_days=30,
            withheld={"updates": "x", "notifications": "y", "messages": "z"},
            before_protected_read=lambda: told.append("read"),
        )
        assert told == []

        client = self._counting()

        def _unavailable():
            raise RuntimeError("the course list is unavailable")

        client.get_courses = _unavailable
        digest = get_digest(
            client, since_days=30,
            withheld={"notifications": "y", "messages": "z"},
            before_protected_read=lambda: told.append("read"),
        )
        assert told == []
        assert "get_forums_by_courses" not in client.counts
        assert [w for w in digest["warnings"] if w.startswith("updates:")]

    @pytest.mark.parametrize("forum_list", ["empty", "unavailable"])
    def test_nor_of_one_whose_forum_list_gives_it_no_forum(self, forum_list):
        """The courses are there; the forums are not, so no post is asked for."""
        client = self._counting()

        def _forums(course_ids):
            client._count("get_forums_by_courses")
            if forum_list == "unavailable":
                raise RuntimeError("the forum list is unavailable")
            return {"forums": []}

        client.get_forums_by_courses = _forums
        told = []
        digest = get_digest(
            client, since_days=30,
            withheld={"notifications": "y", "messages": "z"},
            before_protected_read=lambda: told.append("read"),
        )

        assert told == []
        assert client.counts["get_forums_by_courses"] >= 1
        assert "get_forum_discussions" not in client.counts
        assert digest["updates"] == []

    def test_the_default_result_has_the_keys_it_always_had(self):
        digest = get_digest(self._counting(), since_days=30)
        assert list(digest) == [
            "since_days", "deadlines", "assignments", "updates",
            "notifications", "messages", "warnings",
        ]
        assert digest["updates"] and digest["notifications"] and digest["messages"]

    def test_the_sections_are_the_declared_ones(self):
        from worsaga.digest import DIGEST_SOURCES

        digest = get_digest(self._counting(), since_days=1)
        assert tuple(
            key for key in digest if key not in ("since_days", "warnings")
        ) == DIGEST_SOURCES

    def test_a_withheld_section_is_empty_and_its_source_is_never_called(self):
        client = self._counting()
        seen = []

        digest = get_digest(
            client, since_days=30,
            withheld={
                "updates": "no forums here",
                "notifications": "no notifications here",
                "messages": "no messages here",
            },
            on_progress=lambda index, total, name: seen.append((index, total, name)),
        )

        assert digest["updates"] == []
        assert digest["notifications"] == []
        assert digest["messages"] == []
        assert digest["deadlines"] and digest["assignments"]
        assert digest["warnings"] == []
        assert digest["withheld"] == {
            "updates": "no forums here",
            "notifications": "no notifications here",
            "messages": "no messages here",
        }
        for read in (
            "get_forums_by_courses", "get_popup_notifications", "get_messages",
        ):
            assert read not in client.counts, read
        # Progress counts the sources that ran, so it still reaches the end.
        assert seen == [(1, 2, "deadlines"), (2, 2, "assignments")]

    def test_one_withheld_section_leaves_the_others_read(self):
        client = self._counting()
        digest = get_digest(
            client, since_days=30, withheld={"messages": "no messages here"},
        )
        assert digest["messages"] == []
        assert digest["updates"] and digest["notifications"]
        assert digest["withheld"] == {"messages": "no messages here"}
        assert "get_messages" not in client.counts

    def test_a_name_that_is_no_section_withholds_nothing(self):
        digest = get_digest(
            self._counting(), since_days=30, withheld={"rumours": "none"},
        )
        assert "withheld" not in digest

    def test_forum_posts_are_left_out_of_the_notifications_and_counted(self):
        class _Client(DemoMoodleClient):
            def get_popup_notifications(self, unread_only=False):
                return {"notifications": [
                    {"id": 1, "component": "mod_assign", "subject": "Due soon",
                     "timecreated": 10},
                    {"id": 2, "component": "mod_forum", "eventtype": "posts",
                     "subject": "Re: Question 4", "timecreated": 20,
                     "userfromfullname": "A. Student"},
                ]}

        digest = get_digest(
            _Client(), since_days=1, forum_posts_withheld="no forum posts here",
        )

        assert [row["subject"] for row in digest["notifications"]] == ["Due soon"]
        assert digest["withheld"] == {
            "notifications": "1 from the forum module left out: no forum posts here",
        }
        assert "Question 4" not in str(digest)

    def test_nothing_is_said_when_no_forum_post_was_there_to_leave_out(self):
        digest = get_digest(
            self._counting(), since_days=1,
            forum_posts_withheld="no forum posts here",
        )
        assert digest["notifications"]
        assert "withheld" not in digest


class _Reply:
    """What the client's transport hands back: one JSON body."""

    def __init__(self, body):
        self._body = json.dumps(body).encode()
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self, size=None):
        return self._body if size is None else self._body[:size]


class TestTheUserIdComesBeforeTheNotice:
    """Notifications and messages are asked for by user id, and a real
    client looks that up from the site first, by a request of its own
    that can fail. A caller told before that lookup was told of a read
    that never started."""

    def _digest(self, *, site_answers):
        from worsaga.client import MoodleClient
        from worsaga.config import MoodleConfig

        asked, told = [], []

        def _transport(request, timeout=30):
            wsfunction = urllib.parse.parse_qs(request.data.decode())["wsfunction"][0]
            asked.append(wsfunction)
            if wsfunction == "core_webservice_get_site_info":
                return _Reply(site_answers)
            return _Reply({"notifications": [], "messages": []})

        class _CoursesKnownWithoutAsking(MoodleClient):
            # Listing the courses asks by user id too, which would settle
            # the account before the digest's own lookup and hide whether
            # that lookup comes before the notice. A list had without
            # asking leaves the account for the digest to settle.
            def _fetch_courses(self):
                return []

        client = _CoursesKnownWithoutAsking(config=MoodleConfig(
            url="https://moodle.example.com", token="fake", userid=1,
        ))
        with patch("worsaga.client._open_url", side_effect=_transport):
            digest = get_digest(
                client, since_days=1, withheld={"updates": "not here"},
                before_protected_read=lambda: told.append(list(asked)),
            )
        return digest, asked, told

    def test_a_site_that_will_not_say_who_is_asking_reads_none_of_it(self):
        digest, asked, told = self._digest(site_answers={
            "exception": "moodle_exception", "errorcode": "unavailable",
            "message": "The site is not answering for now",
        })

        assert told == []
        assert "message_popup_get_popup_notifications" not in asked
        assert "core_message_get_messages" not in asked
        assert [
            w.split(":")[0] for w in digest["warnings"]
            if w.startswith(("notifications:", "messages:"))
        ] == ["notifications", "messages"]

    def test_once_it_has_said_the_caller_is_told_just_before_each_request(self):
        _, asked, told = self._digest(site_answers={"userid": 1})

        # Nothing before the notifications asked who this is.
        assert asked.index("core_webservice_get_site_info") == (
            asked.index("message_popup_get_popup_notifications") - 1
        )
        reads = [
            asked.index("message_popup_get_popup_notifications"),
            asked.index("core_message_get_messages"),
        ]
        assert [len(before) for before in told] == reads
        assert all("core_webservice_get_site_info" in before for before in told)
