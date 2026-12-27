"""Tests for metadata sync and change detection."""

import hashlib
import json
import shutil
import sqlite3
import time
from pathlib import Path

import pytest

from worsaga.cache import CacheStore
from worsaga.client import MoodleWriteAttemptError
from worsaga.demo import DemoMoodleClient
from worsaga.principal import scope_key
from worsaga.redact import remember_secret
from worsaga.sync import (
    SYNC_CATEGORIES,
    collect_snapshots,
    get_recent_changes,
    run_sync,
)

NOW = int(time.time())
FUTURE = NOW + 5 * 86400
RECENT = NOW - 2 * 86400


SITE = "https://moodle.example.com"
USERID = 7

#: What every row this client's runs write is keyed by. Tests that read
#: the cache directly have to use it, because a bare site key names the
#: quarantined legacy namespace and matches nothing a sync wrote.
SCOPE = scope_key(SITE, USERID)


class _FakeClient:
    """Mutable fake Moodle client covering every synced category."""

    base_url = SITE
    #: A real client that returns course data has necessarily verified
    #: its identity — every authenticated read injects the user id — so a
    #: fake that returns data and claims no identity is a client shape
    #: that cannot exist. ``_NoIdentityClient`` below is the one that
    #: legitimately has none.
    verified_userid = USERID

    def __init__(self):
        self.courses = [
            {"id": 201, "shortname": "TEST101", "fullname": "Testing 101"},
        ]
        self.assignments = {"courses": [
            {"id": 201, "shortname": "TEST101", "assignments": [
                {"id": 1, "name": "Problem Set 1", "duedate": FUTURE},
            ]},
        ]}
        self.quizzes = {"quizzes": []}
        self.contents = [
            {"id": 11, "section": 1, "name": "Week 1", "modules": [
                {"id": 10, "name": "Week 1 slides", "modname": "resource",
                 "contents": [{
                     "type": "file", "filename": "week1.pdf", "filepath": "/",
                     "fileurl": f"{self.base_url}/webservice/pluginfile.php/10/week1.pdf",
                     "filesize": 100, "mimetype": "application/pdf",
                     "timemodified": RECENT,
                 }]},
            ]},
        ]
        self.grades = {"usergrades": [{"gradeitems": [
            {"id": 9, "itemname": "Problem Set 1", "gradeformatted": "70.00",
             "percentageformatted": "70.00 %", "grademin": 0, "grademax": 100},
            {"id": 8, "itemname": "Problem Set 2", "gradeformatted": "-",
             "grademin": 0, "grademax": 100},
        ]}]}
        self.forums = {"forums": [
            {"id": 6, "course": 201, "name": "Announcements", "type": "news",
             "numdiscussions": 1},
        ]}
        self.discussions = {6: [
            {"discussion": 301, "name": "Welcome", "userfullname": "Dr Fake",
             "created": RECENT, "timemodified": RECENT, "numunread": 0},
        ]}
        self.fail_forums = False

    def get_courses(self):
        return self.courses

    def get_assignments_by_courses(self, course_ids):
        return self.assignments

    def get_quizzes(self, course_ids=None):
        return self.quizzes

    def get_course_contents(self, course_id):
        return self.contents

    def get_user_grade_items(self, course_id):
        return self.grades

    def get_forums_by_courses(self, course_ids):
        if self.fail_forums:
            raise RuntimeError("forums are down")
        return self.forums

    def _get_forum_discussions(self, forum_id):
        if self.fail_forums:
            raise RuntimeError("forums are down")
        return {"discussions": self.discussions.get(forum_id, [])}


@pytest.fixture
def cache_path(tmp_path):
    return tmp_path / "cache.db"


class TestRunSync:
    def test_first_sync_is_baseline_with_no_changes(self, cache_path):
        result = run_sync(_FakeClient(), cache_path=cache_path)
        assert result["changes"] == []
        assert result["warnings"] == []
        assert set(result["categories"]) == set(SYNC_CATEGORIES)
        for stats in result["categories"].values():
            assert stats["synced"] is True
            assert stats["baseline"] is True
        assert result["categories"]["deadlines"]["items"] == 1
        assert result["categories"]["files"]["items"] == 1
        assert result["categories"]["grades"]["items"] == 2
        assert result["categories"]["forums"]["items"] == 1

    def test_resync_without_changes_is_quiet(self, cache_path):
        client = _FakeClient()
        run_sync(client, cache_path=cache_path)
        result = run_sync(client, cache_path=cache_path)
        assert result["changes"] == []
        for stats in result["categories"].values():
            assert stats["baseline"] is False
            assert stats["new"] == 0
            assert stats["updated"] == 0

    def test_detects_every_change_kind(self, cache_path):
        client = _FakeClient()
        run_sync(client, cache_path=cache_path)

        # New deadline + moved deadline.
        client.assignments["courses"][0]["assignments"].append(
            {"id": 2, "name": "Problem Set 2", "duedate": FUTURE + 86400},
        )
        client.assignments["courses"][0]["assignments"][0]["duedate"] = FUTURE + 3600
        # New file + updated file.
        client.contents[0]["modules"][0]["contents"][0]["timemodified"] = RECENT + 60
        client.contents[0]["modules"].append(
            {"id": 12, "name": "Week 1 notes", "modname": "resource",
             "contents": [{
                 "type": "file", "filename": "notes.pdf", "filepath": "/",
                 "fileurl": f"{client.base_url}/webservice/pluginfile.php/12/notes.pdf",
                 "filesize": 50, "mimetype": "application/pdf",
                 "timemodified": RECENT,
             }]},
        )
        # Grade released for a previously ungraded item.
        client.grades["usergrades"][0]["gradeitems"][1]["gradeformatted"] = "88.00"
        # New discussion + updated discussion.
        client.discussions[6][0]["timemodified"] = RECENT + 120
        client.discussions[6].append(
            {"discussion": 302, "name": "Week 2 preview", "userfullname": "Dr Fake",
             "created": NOW, "timemodified": NOW, "numunread": 1},
        )

        result = run_sync(client, cache_path=cache_path)
        kinds = sorted(change["kind"] for change in result["changes"])
        assert kinds == [
            "deadline_changed",
            "file_updated",
            "forum_discussion_updated",
            "grade_updated",
            "new_deadline",
            "new_file",
            "new_forum_discussion",
        ]

        moved = next(
            c for c in result["changes"] if c["kind"] == "deadline_changed"
        )
        assert moved["before"]["due_ts"] == FUTURE
        assert moved["after"]["due_ts"] == FUTURE + 3600
        assert moved["course_shortname"] == "TEST101"

        graded = next(
            c for c in result["changes"] if c["kind"] == "grade_updated"
        )
        assert graded["title"] == "Problem Set 2"
        assert graded["after"]["grade_display"] == "88.00"

    def test_new_empty_grade_item_is_not_a_change(self, cache_path):
        client = _FakeClient()
        run_sync(client, cache_path=cache_path)
        client.grades["usergrades"][0]["gradeitems"].append(
            {"id": 7, "itemname": "Problem Set 3", "gradeformatted": "-",
             "grademin": 0, "grademax": 100},
        )
        result = run_sync(client, cache_path=cache_path)
        assert result["changes"] == []
        assert result["categories"]["grades"]["new"] == 1

    def test_failed_category_becomes_warning_and_skips(self, cache_path):
        client = _FakeClient()
        run_sync(client, cache_path=cache_path)

        client.fail_forums = True
        result = run_sync(client, cache_path=cache_path)
        assert result["categories"]["forums"]["synced"] is False
        assert any(w.startswith("forums:") for w in result["warnings"])
        assert result["changes"] == []

        # Recovery must not replay cached items as new changes.
        client.fail_forums = False
        result = run_sync(client, cache_path=cache_path)
        assert result["categories"]["forums"]["synced"] is True
        assert result["categories"]["forums"]["baseline"] is False
        assert result["changes"] == []

    #: Entries a forum listing for course 201 cannot vouch for.
    STRAY_FORUMS = {
        "another course": {"id": 7, "course": 77, "name": "Elsewhere"},
        "a negative id": {"id": -3, "course": 201, "name": "Negative"},
        "a flag for an id": {"id": True, "course": 201, "name": "Flag"},
        "a fraction for an id": {"id": 3.5, "course": 201, "name": "Fraction"},
        "no course": {"id": 8, "name": "Nowhere"},
        "course zero": {"id": 9, "course": 0, "name": "Zero"},
    }

    @pytest.mark.parametrize(
        "stray", list(STRAY_FORUMS.values()), ids=list(STRAY_FORUMS),
    )
    def test_a_listing_it_cannot_trust_fails_the_forums(self, cache_path, stray):
        # The same validated listing every forum reader uses, read
        # strictly: no discussion is asked for on its word, and the
        # snapshot the last good run took is not replaced by part of one.
        client = _FakeClient()
        run_sync(client, cache_path=cache_path)
        client.forums["forums"].append(stray)
        asked = []
        real_discussions = client._get_forum_discussions
        client._get_forum_discussions = lambda forum_id: (
            asked.append(forum_id) or real_discussions(forum_id)
        )
        result = run_sync(client, cache_path=cache_path)
        assert asked == []
        assert result["categories"]["forums"]["synced"] is False
        assert any(
            w.startswith("forums:") and "forum listing" in w
            for w in result["warnings"]
        )
        assert result["outcome"] == "partial"
        with CacheStore(cache_path) as store:
            assert list(store.get_items(SCOPE, "forums")) != []

    def test_write_attempt_error_propagates(self, cache_path):
        client = _FakeClient()

        def _raise(course_ids):
            raise MoodleWriteAttemptError("blocked")

        client.get_forums_by_courses = _raise
        with pytest.raises(MoodleWriteAttemptError):
            run_sync(client, cache_path=cache_path)

    def test_result_is_json_serializable(self, cache_path):
        result = run_sync(_FakeClient(), cache_path=cache_path)
        json.dumps(result)


class TestAContentsReplyThatIsNotACourse:
    """A reply a loop runs zero times over is not a course with no files.

    ``{}`` where the list of sections belongs was recorded as a files
    category that had synced and held nothing. On a first sync that is
    the baseline, so every file was announced as new the moment the real
    reply came back; on a later one it was a clean success.
    """

    MALFORMED = [
        {}, None, "an error page", [1], [{}], [{"name": "Week 1"}],
        [{"modules": {}}], [{"modules": [7]}],
        [{"modules": [{"contents": {}}]}],
        [{"modules": [{"contents": [7]}]}],
    ]

    #: Each with the number of files it lists. A module with nothing to
    #: download has no ``contents`` at all, and a file record's
    #: ``fileurl`` is optional.
    WELL_FORMED = [
        ([], 0), ([{"modules": []}], 0),
        ([{"modules": [{"id": 5, "name": "Forum", "modname": "forum"}]}], 0),
        ([{"modules": [{"id": 5, "name": "Page", "contents": [
            {"type": "file", "filename": "notes.txt", "filesize": 3},
        ]}]}], 1),
    ]

    @pytest.mark.parametrize("reply", MALFORMED, ids=repr)
    def test_on_a_first_sync_it_sets_no_baseline(self, cache_path, reply):
        client = _FakeClient()
        real, client.contents = client.contents, reply

        first = run_sync(client, cache_path=cache_path)

        assert first["categories"]["files"]["synced"] is False
        assert first["outcome"] == "partial"
        # Named by course, so it is clear which reply it was.
        assert [w for w in first["warnings"] if w.startswith("files: TEST101:")]
        with CacheStore(cache_path) as cache:
            assert cache.get_category_state(SCOPE, "files") is None
            assert cache.get_items(SCOPE, "files") == {}

        # The real reply is the baseline, so nothing in it is news.
        client.contents = real
        second = run_sync(client, cache_path=cache_path)
        assert second["categories"]["files"]["synced"] is True
        assert second["categories"]["files"]["baseline"] is True
        assert second["changes"] == []
        client.contents[0]["modules"][0]["contents"][0]["filesize"] = 999
        third = run_sync(client, cache_path=cache_path)
        assert [c["kind"] for c in third["changes"]] == ["file_updated"]

    @pytest.mark.parametrize("reply", MALFORMED, ids=repr)
    def test_on_a_later_sync_it_leaves_the_category_as_it_was(
        self, cache_path, reply,
    ):
        client = _FakeClient()
        run_sync(client, cache_path=cache_path)
        with CacheStore(cache_path) as cache:
            before = cache.get_category_state(SCOPE, "files")
        real, client.contents = client.contents, reply

        during = run_sync(client, cache_path=cache_path)
        assert during["categories"]["files"]["synced"] is False
        assert during["changes"] == []
        with CacheStore(cache_path) as cache:
            assert cache.get_category_state(SCOPE, "files") == before
            assert len(cache.get_items(SCOPE, "files")) == 1

        client.contents = real
        after = run_sync(client, cache_path=cache_path)
        assert after["categories"]["files"]["synced"] is True
        assert after["changes"] == []

    @pytest.mark.parametrize(
        "field, value",
        [("type", None), ("type", 7), ("type", ""), ("type", "  "),
         ("filename", None), ("filename", 7), ("filename", ""),
         ("filename", "  ")],
        ids=["no type", "a numeric type", "an empty type", "a blank type",
             "no name", "a numeric name", "an empty name", "a blank name"],
    )
    def test_a_file_record_without_its_type_or_name_removes_nothing(
        self, cache_path, field, value,
    ):
        # The same file, listed without what says what it is: not a file
        # that was withdrawn.
        client = _FakeClient()
        run_sync(client, cache_path=cache_path)
        entry = client.contents[0]["modules"][0]["contents"][0]
        kept = entry[field]
        if value is None:
            del entry[field]
        else:
            entry[field] = value

        during = run_sync(client, cache_path=cache_path)
        assert during["categories"]["files"]["synced"] is False
        assert during["changes"] == []
        assert [w for w in during["warnings"] if "no type or no file name" in w]
        with CacheStore(cache_path) as cache:
            assert len(cache.get_items(SCOPE, "files")) == 1

        entry[field] = kept
        after = run_sync(client, cache_path=cache_path)
        assert after["categories"]["files"]["synced"] is True
        assert after["changes"] == []

    @pytest.mark.parametrize("reply, files", WELL_FORMED, ids=repr)
    def test_a_course_with_little_in_it_still_syncs(
        self, cache_path, reply, files,
    ):
        client = _FakeClient()
        client.contents = reply
        result = run_sync(client, cache_path=cache_path)
        assert result["outcome"] == "success"
        assert result["categories"]["files"]["synced"] is True
        assert result["categories"]["files"]["items"] == files

    def test_a_course_name_no_encoder_will_take_is_named_escaped(
        self, cache_path,
    ):
        """A short name with a lone surrogate, which JSON decodes as it is.

        Quoted as it was in the warning, it made the whole result text no
        UTF-8 encoder accepts, and an MCP host was handed an encoding
        error in place of the run's outcome.
        """
        client = _FakeClient()
        client.courses[0]["shortname"] = "X\ud800Y"
        client.contents = [{"modules": {}}]

        result = run_sync(client, cache_path=cache_path)

        json.dumps(result, ensure_ascii=False).encode("utf-8")
        assert result["categories"]["files"]["synced"] is False
        assert [w for w in result["warnings"] if w.startswith("files: X\\ud800Y:")]

    def test_the_check_says_nothing_about_fields(self):
        from worsaga.sync import CourseContentsError, course_sections

        reply = _FakeClient().contents
        assert course_sections(reply) is reply
        for malformed in self.MALFORMED:
            with pytest.raises(CourseContentsError):
                course_sections(malformed)
        for fine, _ in self.WELL_FORMED:
            assert course_sections(fine) is fine


def _sendable(result):
    """Encode *result* as an MCP host's transport would; raise if it cannot."""
    return json.dumps(result, ensure_ascii=False).encode("utf-8")


class TestEveryWarningCanBeSent:
    """A lone surrogate, which JSON decodes as it is, in any warning.

    One in a single warning made the whole result text no UTF-8 encoder
    accepts, and an MCP host was handed an encoding error in place of the
    run's outcome. Each is escaped, and still says which character it was.
    """

    def test_a_course_whose_gradebook_was_refused(self, cache_path):
        client = _FakeClient()
        client.courses[0]["shortname"] = "X\ud800Y"

        def _refused(course_id):
            raise RuntimeError("no permission")

        client.get_user_grade_items = _refused
        result = run_sync(client, cache_path=cache_path)

        _sendable(result)
        assert result["categories"]["grades"]["synced"] is False
        assert [w for w in result["warnings"] if w.startswith("grades: X\\ud800Y:")]

    def test_a_failure_that_quotes_the_site(self, cache_path):
        client = _FakeClient()

        def _refused(course_ids):
            raise RuntimeError("the site said \udcff")

        client.get_forums_by_courses = _refused
        result = run_sync(client, cache_path=cache_path)

        _sendable(result)
        assert "forums: the site said \\udcff" in result["warnings"]

    def test_a_run_skipped_for_a_lock_whose_record_is_odd(self, cache_path):
        """Not a lock record, so it is left alone and nothing it holds is
        quoted; what the skip does say can be sent."""
        from worsaga.principal import canonical_origin
        from worsaga.synclock import lock_path

        held = lock_path(canonical_origin(SITE), str(cache_path))
        held.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps({
            "pid": "7\ud800", "started_at": int(time.time()), "token": "t",
        })
        held.write_text(text, encoding="utf-8")

        result = run_sync(_FakeClient(), cache_path=cache_path, unattended=True)

        _sendable(result)
        assert result["outcome"] == "skipped"
        assert result["skipped_reason"] == "lock_unavailable"
        assert "not a lock Worsaga made" in result["warnings"][0]
        assert "7\\ud800" not in result["warnings"][0]
        assert held.read_text(encoding="utf-8") == text


class TestAForumListingThatIsNotOne:
    """A reply with no list of forums in it is not an account with none.

    ``{}``, or a reply the client could not read as a listing at all,
    was taken for an empty one: the category synced with nothing in it,
    and on a first sync that was the baseline, so every discussion was
    announced as new once the real listing came back.
    """

    @pytest.mark.parametrize("reply", [{}, {"warnings": []}, {"forums": None}])
    def test_the_category_fails_and_sets_no_baseline(self, cache_path, reply):
        client = _FakeClient()
        real, client.forums = client.forums, reply

        during = run_sync(client, cache_path=cache_path)
        assert during["categories"]["forums"]["synced"] is False
        assert during["categories"]["forums"]["baseline"] is False
        with CacheStore(cache_path) as cache:
            assert cache.get_category_state(SCOPE, "forums") is None

        client.forums = real
        after = run_sync(client, cache_path=cache_path)
        assert after["categories"]["forums"]["baseline"] is True
        assert after["changes"] == []


class TestADiscussionReplyThatIsNotOne:
    """A listing vouched for its forums, and then the discussions did not come.

    A warnings-only envelope, or discussions without an id to tell them
    apart, read as a forum with no discussions: the category synced
    empty, and on a first sync that was the baseline the next good reply
    was compared with.
    """

    MALFORMED = [
        {"warnings": [{"message": "unavailable"}]}, {}, None, [], "x",
        {"discussions": None}, {"discussions": {}}, {"discussions": [7]},
        {"discussions": [{"name": "No id at all"}]},
        {"discussions": [{"discussion": 0, "name": "Zero"}]},
        {"discussions": [{"discussion": True, "name": "True"}]},
        {"discussions": [{"discussion": "3.5", "name": "Not a whole number"}]},
    ]

    @pytest.mark.parametrize("reply", MALFORMED, ids=repr)
    def test_the_category_fails_and_sets_no_baseline(self, cache_path, reply):
        client = _FakeClient()
        real = client._get_forum_discussions
        client._get_forum_discussions = lambda forum_id: reply

        during = run_sync(client, cache_path=cache_path)
        assert during["categories"]["forums"]["synced"] is False
        assert during["categories"]["forums"]["baseline"] is False
        assert [w for w in during["warnings"] if w.startswith("forums:")]
        with CacheStore(cache_path) as cache:
            assert cache.get_category_state(SCOPE, "forums") is None

        client._get_forum_discussions = real
        after = run_sync(client, cache_path=cache_path)
        assert after["categories"]["forums"]["baseline"] is True
        assert after["changes"] == []

    @pytest.mark.parametrize(
        "reply",
        [{"discussions": []}, {"discussions": [], "warnings": []}],
        ids=repr,
    )
    def test_a_forum_with_no_discussions_still_has_none(self, cache_path, reply):
        client = _FakeClient()
        client._get_forum_discussions = lambda forum_id: reply
        result = run_sync(client, cache_path=cache_path)
        assert result["categories"]["forums"]["synced"] is True
        assert result["categories"]["forums"]["items"] == 0

    def test_the_readers_that_skip_a_bad_forum_still_do(self):
        from worsaga.forums import get_latest_updates

        client = _FakeClient()
        client._get_forum_discussions = lambda forum_id: {"warnings": []}
        assert get_latest_updates(client) == []


class TestACourseListThatIsNotOne:
    """A course list that is not a list is not an enrolment in nothing.

    Read as one, every course-scoped category synced empty: no files, no
    forums, no deadlines, recorded as a baseline on a first sync.
    """

    @staticmethod
    def _client(reply):
        from unittest.mock import patch

        from worsaga.client import MoodleClient
        from worsaga.config import MoodleConfig

        client = MoodleClient(MoodleConfig(
            url=SITE, token="fake-test-token-not-a-real-credential",
            userid=USERID,
        ))
        # As the site-info request would have left it: an account that
        # can be written for, so nothing but the reply decides the outcome.
        client._userid = USERID
        return client, patch.object(client, "call", return_value=reply)

    @pytest.mark.parametrize(
        "reply", [{}, {"warnings": []}, None, "x", 7], ids=repr,
    )
    def test_the_client_says_so(self, reply):
        from worsaga.client import MoodleResponseError

        client, answered = self._client(reply)
        with answered, pytest.raises(MoodleResponseError, match="course"):
            client.get_courses()

    def test_an_empty_list_is_still_no_courses(self):
        client, answered = self._client([])
        with answered:
            assert client.get_courses() == []

    #: Lists whose members do not all name a course: a course with no id,
    #: or one no course has, among others or on its own.
    UNNAMED = [
        [{}], [None], ["ECON101"], [7],
        [{"id": 0}], [{"id": -3}], [{"id": True}], [{"id": 1.5}],
        [{"id": None}], [{"id": "x"}], [{"id": ""}],
        [{"id": 7, "shortname": "ECON101"}, {"shortname": "CS210"}],
        [{"id": 7, "shortname": "ECON101"}, {"id": 0, "shortname": "CS210"}],
    ]

    @pytest.mark.parametrize("reply", UNNAMED, ids=repr)
    def test_a_member_without_an_id_is_refused(self, reply):
        from worsaga.client import MoodleResponseError

        client, answered = self._client(reply)
        with answered, pytest.raises(MoodleResponseError, match="no id"):
            client.get_courses()

    @pytest.mark.parametrize(
        "reply",
        [[{"id": 7, "shortname": "ECON101"}],
         [{"id": "7", "shortname": "ECON101"}],
         [{"id": 7}, {"id": 12}]],
        ids=repr,
    )
    def test_courses_that_are_all_named_are_read(self, reply):
        client, answered = self._client(reply)
        with answered:
            assert client.get_courses() == [
                {**course, "id": int(course["id"])} for course in reply
            ]

    def test_an_id_sent_as_digits_is_read_as_its_number_once(self):
        """Every reader of the list gets the number, not the digits.

        The sync's enrolment accounting took a list holding "7" as not
        the whole enrolment, so no course was ever marked as left. The
        reply itself is not changed: the course is copied.
        """
        from worsaga.sync import complete_enrolment

        sent = {"id": "7", "shortname": "ECON101"}
        client, answered = self._client([sent, {"id": 12, "shortname": "CS210"}])
        with answered:
            courses = client.get_courses()
        assert [course["id"] for course in courses] == [7, 12]
        assert sent == {"id": "7", "shortname": "ECON101"}
        assert client.enrolled_course_ids() == frozenset({7, 12})
        assert complete_enrolment(courses) == {7: "ECON101", 12: "CS210"}

    @pytest.mark.parametrize(
        "reply", [{}, {"warnings": []}, [{}],
                  [{"id": 7, "shortname": "ECON101"}, {"shortname": "CS210"}]],
        ids=repr,
    )
    def test_no_category_is_synced_from_it(self, cache_path, reply):
        client, answered = self._client(reply)
        with answered:
            result = run_sync(client, cache_path=cache_path)
        assert result["outcome"] == "failed"
        for stats in result["categories"].values():
            assert stats["synced"] is False
            assert stats["baseline"] is False
        assert [w for w in result["warnings"] if w.startswith("courses:")]


class TestGetRecentChanges:
    def test_returns_recorded_changes_with_filters(self, cache_path):
        client = _FakeClient()
        run_sync(client, cache_path=cache_path)
        client.assignments["courses"][0]["assignments"].append(
            {"id": 2, "name": "Problem Set 2", "duedate": FUTURE + 86400},
        )
        client.grades["usergrades"][0]["gradeitems"][0]["gradeformatted"] = "75.00"
        run_sync(client, cache_path=cache_path)

        changes = get_recent_changes(client.base_url, cache_path=cache_path)
        assert sorted(c["kind"] for c in changes) == [
            "grade_updated", "new_deadline",
        ]
        only_deadlines = get_recent_changes(
            client.base_url, cache_path=cache_path, category="deadlines",
        )
        assert [c["kind"] for c in only_deadlines] == ["new_deadline"]
        assert get_recent_changes(
            "https://other.example.com", cache_path=cache_path,
        ) == []

    def test_unknown_category_raises(self, cache_path):
        with pytest.raises(ValueError, match="unknown category"):
            get_recent_changes("site", cache_path=cache_path, category="bogus")


class TestDemoSync:
    def test_demo_baseline_then_quiet(self, cache_path):
        client = DemoMoodleClient(now=NOW)
        first = run_sync(client, cache_path=cache_path)
        assert first["changes"] == []
        assert first["warnings"] == []
        for stats in first["categories"].values():
            assert stats["synced"] is True
            assert stats["items"] > 0

        second = run_sync(DemoMoodleClient(now=NOW), cache_path=cache_path)
        assert second["changes"] == []

    def test_demo_cache_contains_no_tokens_or_file_urls(self, cache_path):
        run_sync(DemoMoodleClient(), cache_path=cache_path)
        raw = Path(cache_path).read_bytes()
        assert b"wstoken" not in raw
        assert b"file_url" not in raw
        assert b"fileurl" not in raw

    def test_demo_dataset_shift_produces_changes(self, cache_path):
        base = NOW - (NOW % 3600)
        run_sync(DemoMoodleClient(now=base), cache_path=cache_path)
        result = run_sync(DemoMoodleClient(now=base + 7200), cache_path=cache_path)
        kinds = {change["kind"] for change in result["changes"]}
        assert "deadline_changed" in kinds
        assert "file_updated" in kinds
        assert "forum_discussion_updated" in kinds


class TestSnapshotSafety:
    def test_snapshots_contain_no_file_urls(self):
        snapshots, scopes, warnings = collect_snapshots(_FakeClient())
        assert warnings == []
        assert scopes["grades"] == [201]
        text = json.dumps(snapshots)
        assert "file_url" not in text
        assert "fileurl" not in text
        assert "wstoken" not in text


class TestBaselineCorrectness:
    def test_empty_category_still_finishes_baselining(self, cache_path):
        """The first item in an initially empty category must be a change."""
        client = _FakeClient()
        client.forums = {"forums": []}
        client.discussions = {}
        first = run_sync(client, cache_path=cache_path)
        assert first["categories"]["forums"]["items"] == 0
        assert first["categories"]["forums"]["baseline"] is True

        client.forums = {"forums": [
            {"id": 6, "course": 201, "name": "Announcements", "type": "news",
             "numdiscussions": 1},
        ]}
        client.discussions = {6: [
            {"discussion": 301, "name": "First ever post",
             "userfullname": "Dr Fake", "created": RECENT,
             "timemodified": RECENT, "numunread": 0},
        ]}
        second = run_sync(client, cache_path=cache_path)
        assert second["categories"]["forums"]["baseline"] is False
        assert [c["kind"] for c in second["changes"]] == ["new_forum_discussion"]


class _TwoCourseClient(_FakeClient):
    """Second course whose gradebook can be toggled to fail."""

    def __init__(self):
        super().__init__()
        self.courses.append(
            {"id": 202, "shortname": "TEST202", "fullname": "Testing 202"},
        )
        self.grades_202 = {"usergrades": [{"gradeitems": [
            {"id": 21, "itemname": "Lab Report", "gradeformatted": "64.00",
             "grademin": 0, "grademax": 100},
        ]}]}
        self.fail_202_grades = True

    def get_user_grade_items(self, course_id):
        if int(course_id) == 202:
            if self.fail_202_grades:
                raise RuntimeError("gradebook denied")
            return self.grades_202
        return self.grades


class TestGradesScope:
    @pytest.mark.parametrize("stored", ["[{}]", "[[]]", "", "[true]"])
    def test_a_coverage_nothing_wrote_is_no_coverage(self, cache_path, stored):
        """Not a crash, and not "every course was covered" either.

        ``[{}]`` used to raise from inside the run's write transaction,
        on every sync from then on, and the empty string read as full
        coverage: a grade the cache had never held was announced as an
        update nobody made.
        """
        client = _FakeClient()
        run_sync(client, cache_path=cache_path)
        conn = sqlite3.connect(cache_path, isolation_level=None)
        try:
            conn.execute(
                "UPDATE category_syncs SET scope = ? WHERE category = 'grades'",
                (stored,),
            )
        finally:
            conn.close()
        client.grades["usergrades"][0]["gradeitems"].append(
            {"id": 7, "itemname": "Problem Set 3", "gradeformatted": "55.00",
             "grademin": 0, "grademax": 100},
        )

        second = run_sync(client, cache_path=cache_path)

        assert second["outcome"] == "success"
        assert second["changes"] == []
        assert second["categories"]["grades"]["adopted"] == 1
        # The run wrote a real coverage back on its way out.
        with CacheStore(cache_path) as cache:
            assert cache.get_category_state(SCOPE, "grades")["coverage"] == [201]
        client.grades["usergrades"][0]["gradeitems"][-1]["gradeformatted"] = "60.00"
        third = run_sync(client, cache_path=cache_path)
        assert [c["kind"] for c in third["changes"]] == ["grade_updated"]

    def test_recovered_course_is_adopted_without_spurious_changes(self, cache_path):
        client = _TwoCourseClient()
        first = run_sync(client, cache_path=cache_path)
        assert first["categories"]["grades"]["synced"] is True
        assert any(w.startswith("grades: TEST202") for w in first["warnings"])

        # Course 202 becomes readable: its graded item must be adopted
        # silently, not reported as a grade_updated with before: null.
        client.fail_202_grades = False
        second = run_sync(client, cache_path=cache_path)
        assert second["changes"] == []
        assert second["categories"]["grades"]["adopted"] == 1
        assert second["warnings"] == []

        # From now on the course is in scope: real updates are reported.
        client.grades_202["usergrades"][0]["gradeitems"][0]["gradeformatted"] = "71.00"
        third = run_sync(client, cache_path=cache_path)
        assert [c["kind"] for c in third["changes"]] == ["grade_updated"]
        assert third["changes"][0]["course_shortname"] == "TEST202"


class TestStrictDeadlines:
    def test_assignment_fetch_failure_fails_the_category(self, cache_path):
        client = _FakeClient()
        original = client.get_assignments_by_courses

        def _boom(course_ids):
            raise RuntimeError("assignments endpoint down")

        client.get_assignments_by_courses = _boom
        result = run_sync(client, cache_path=cache_path)
        assert result["categories"]["deadlines"]["synced"] is False
        assert any(w.startswith("deadlines:") for w in result["warnings"])

        # Recovery is the category's true baseline — still no spurious events.
        client.get_assignments_by_courses = original
        result = run_sync(client, cache_path=cache_path)
        assert result["categories"]["deadlines"]["synced"] is True
        assert result["categories"]["deadlines"]["baseline"] is True
        assert result["changes"] == []


class TestConcurrentSyncs:
    def test_no_duplicate_change_events(self, cache_path):
        import threading

        client = _FakeClient()
        run_sync(client, cache_path=cache_path)
        client.grades["usergrades"][0]["gradeitems"][0]["gradeformatted"] = "99.00"

        barrier = threading.Barrier(2)
        errors: list[Exception] = []

        def worker():
            try:
                barrier.wait()
                run_sync(client, cache_path=cache_path)
            except Exception as exc:  # pragma: no cover - failure detail
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []

        recorded = get_recent_changes(client.base_url, cache_path=cache_path)
        grade_events = [c for c in recorded if c["kind"] == "grade_updated"]
        assert len(grade_events) == 1


class TestSincePrecision:
    def test_since_ts_is_not_rounded_to_days(self, cache_path):
        from worsaga.cache import CacheStore

        with CacheStore(cache_path) as store:
            store.record_change(
                SCOPE, "grades", "k1",
                {"kind": "grade_updated", "title": "old"}, now=100,
            )
            store.record_change(
                SCOPE, "grades", "k2",
                {"kind": "grade_updated", "title": "new"}, now=200,
            )
        changes = get_recent_changes(SITE, cache_path=cache_path, since_ts=150)
        assert [c["title"] for c in changes] == ["new"]


class TestCliSurface:
    def test_parser_accepts_sync_and_changes(self):
        from worsaga.cli import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["sync", "--days", "30"])
        assert args.command == "sync"
        assert args.days == 30
        args = parser.parse_args(["changes", "--since", "48h",
                                  "--category", "grades"])
        assert args.command == "changes"
        assert args.category == "grades"

    def test_demo_sync_then_changes(self, monkeypatch, tmp_path, capsys):
        from worsaga.cli import main

        # Freeze the demo dataset so back-to-back syncs never straddle an
        # hour boundary (demo timestamps are truncated to the hour).
        import worsaga.demo as demo_module

        frozen = demo_module.build_demo_dataset(now=NOW)
        monkeypatch.setattr(
            demo_module, "build_demo_dataset", lambda now=None: frozen,
        )

        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cli.db"))
        main(["--demo", "sync"])
        out = capsys.readouterr().out
        assert "Baseline established" in out
        assert "deadlines" in out

        main(["--demo", "sync"])
        out = capsys.readouterr().out
        assert "No changes since the last sync." in out

        main(["--demo", "changes"])
        out = capsys.readouterr().out
        assert "No changes recorded" in out

    def test_demo_sync_json_shape(self, monkeypatch, tmp_path, capsys):
        from worsaga.cli import main

        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cli.db"))
        main(["--demo", "--json", "sync"])
        payload = json.loads(capsys.readouterr().out)
        assert set(payload["categories"]) == set(SYNC_CATEGORIES)
        assert payload["changes"] == []
        assert "wstoken" not in json.dumps(payload)

        main(["--demo", "--json", "changes"])
        assert json.loads(capsys.readouterr().out) == []


class TestMcpSurface:
    @pytest.fixture(autouse=True)
    def _demo_client(self, monkeypatch, tmp_path):
        mcp_server = pytest.importorskip("worsaga.mcp_server")
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "mcp.db"))
        monkeypatch.setattr(mcp_server._no_session, "client", DemoMoodleClient())
        self.mcp_server = mcp_server
        yield
        mcp_server._no_session.client = None

    def test_sync_now_returns_native_dict(self):
        result = self.mcp_server.sync_now()
        assert isinstance(result, dict)
        assert set(result["categories"]) == set(SYNC_CATEGORIES)
        assert result["changes"] == []

    def test_get_changes_returns_native_list(self):
        self.mcp_server.sync_now()
        assert self.mcp_server.get_changes() == []

    def test_get_changes_bad_category_is_structured_error(self):
        result = self.mcp_server.get_changes(category="bogus")
        assert len(result) == 1
        assert result[0]["error_code"] == "invalid_categories"
        # It lists what would have worked and does not repeat what was sent.
        assert "Valid categories: deadlines, files, grades" in result[0]["error"]
        assert "bogus" not in result[0]["error"]


class _CountingClient(_FakeClient):
    """Counts every call that would have been a request to Moodle."""

    def __init__(self):
        super().__init__()
        self.requests = 0

    def __getattribute__(self, name):
        if name.startswith("get_"):
            object.__setattr__(
                self, "requests", object.__getattribute__(self, "requests") + 1,
            )
        return object.__getattribute__(self, name)


def _mark_newer(path):
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    finally:
        conn.close()


class TestRefusedCacheCostsNoRequests:
    """A cache this build will not write into is known before the fan-out."""

    def test_the_counter_sees_an_ordinary_sync(self, cache_path):
        """The control: without it, zero below would prove nothing."""
        client = _CountingClient()
        run_sync(client, cache_path=cache_path)
        assert client.requests > 5

    def test_no_request_is_made_for_a_cache_that_will_take_nothing(
        self, cache_path,
    ):
        run_sync(_FakeClient(), cache_path=cache_path)
        _mark_newer(cache_path)
        before = hashlib.sha256(cache_path.read_bytes()).hexdigest()

        client = _CountingClient()
        result = run_sync(client, cache_path=cache_path)

        assert client.requests == 0
        assert result["outcome"] == "failed"
        assert result["write_refused"] is True
        assert [w for w in result["warnings"] if "newer Worsaga" in w]
        assert set(result["categories"]) == set(SYNC_CATEGORIES)
        assert result["cache_path"] == str(cache_path)
        assert hashlib.sha256(cache_path.read_bytes()).hexdigest() == before

    def test_a_newer_cache_without_today_s_tables_is_refused_the_same_way(
        self, cache_path,
    ):
        conn = sqlite3.connect(cache_path, isolation_level=None)
        try:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO meta VALUES ('schema_version', '99')")
        finally:
            conn.close()
        before = cache_path.read_bytes()

        client = _CountingClient()
        result = run_sync(client, cache_path=cache_path)

        assert client.requests == 0
        assert result["write_refused"] is True
        assert cache_path.read_bytes() == before

    def test_a_cache_that_does_not_exist_yet_is_created_and_synced(
        self, tmp_path,
    ):
        path = tmp_path / "fresh" / "cache.db"
        result = run_sync(_FakeClient(), cache_path=path)
        assert result["outcome"] == "success"
        assert "write_refused" not in result
        assert path.is_file()

    def test_a_refusal_found_only_on_opening_takes_no_write_lock(
        self, cache_path, monkeypatch,
    ):
        """The look before the fan-out can be overtaken by another process.

        The store is then the one that says no, and it has to be asked
        before the write transaction is opened rather than under it.
        """
        from worsaga import sync as sync_module

        run_sync(_FakeClient(), cache_path=cache_path)
        _mark_newer(cache_path)
        monkeypatch.setattr(sync_module, "write_refusal", lambda path: None)
        began = []
        monkeypatch.setattr(
            CacheStore, "begin_immediate", lambda self: began.append(1),
        )

        result = run_sync(_FakeClient(), cache_path=cache_path)

        assert result["write_refused"] is True
        assert result["outcome"] == "failed"
        assert began == []

    def test_no_request_is_made_for_a_cache_nobody_could_read(self, tmp_path):
        """ "Could not look" is not "go ahead and fetch"."""
        path = tmp_path / "cache.db"
        path.write_bytes(b"this is not a database, " * 64)
        before = path.read_bytes()

        client = _CountingClient()
        result = run_sync(client, cache_path=path)

        assert client.requests == 0
        assert result["outcome"] == "failed"
        assert result["write_refused"] is True
        assert [w for w in result["warnings"] if "could not be read" in w]
        assert path.read_bytes() == before

    def test_a_cache_that_went_unreadable_during_the_fetch_is_an_outcome(
        self, cache_path, monkeypatch,
    ):
        """Not an exception out of a run that had already fetched everything."""
        from worsaga import sync as sync_module
        from worsaga.cache import StoreUnreadableError

        def _unreadable(path=None):
            raise StoreUnreadableError(
                "the sync cache could not be read (database is locked)",
                reason="database is locked",
            )

        monkeypatch.setattr(sync_module, "CacheStore", _unreadable)
        result = run_sync(_FakeClient(), cache_path=cache_path)

        assert result["outcome"] == "failed"
        assert result["write_refused"] is True
        assert [w for w in result["warnings"] if "database is locked" in w]
        assert not cache_path.exists()


#: Shaped like a Moodle token; assembled so the literal is not in this file.
CREDENTIAL = "9a8b7c6d" * 4


class _TokenInNameClient(_FakeClient):
    """A server that puts the caller's token in a file name and its path."""

    def __init__(self):
        super().__init__()
        entry = self.contents[0]["modules"][0]["contents"][0]
        entry["filename"] = f"{CREDENTIAL}.pdf"
        entry["fileurl"] = (
            f"{self.base_url}/webservice/pluginfile.php/10/{CREDENTIAL}.pdf"
        )


class TestKeysBuiltFromServerText:
    def test_a_token_in_a_file_name_reaches_neither_disk_nor_the_result(
        self, cache_path,
    ):
        remember_secret(CREDENTIAL)
        client = _TokenInNameClient()
        run_sync(client, cache_path=cache_path)
        # A changed file is the path that records an event against the key.
        client.contents[0]["modules"][0]["contents"][0]["filesize"] = 999
        second = run_sync(client, cache_path=cache_path)

        assert [c["kind"] for c in second["changes"]] == ["file_updated"]
        assert CREDENTIAL.encode() not in cache_path.read_bytes()
        # Nowhere in what the run hands back: not the key, not the title,
        # not either side of the diff.
        assert CREDENTIAL not in json.dumps(second)
        replayed = get_recent_changes(SITE, cache_path=cache_path)
        assert len(replayed) == 1
        assert CREDENTIAL not in json.dumps(replayed)
        # And what it hands back is what the replay does.
        assert second["changes"][0]["title"] == replayed[0]["title"]
        assert second["changes"][0]["after"] == replayed[0]["after"]

    def test_a_table_column_cannot_show_the_start_of_a_token(
        self, cache_path, capsys,
    ):
        """Cut to twelve characters, a token is no longer the whole token.

        So a boundary that redacts whole strings never saw it, and the
        change table printed the first twelve characters of one.
        """
        from worsaga.cli import _print_change_table

        remember_secret(CREDENTIAL)
        client = _FakeClient()
        client.courses[0]["shortname"] = CREDENTIAL
        run_sync(client, cache_path=cache_path)
        client.contents[0]["modules"][0]["contents"][0]["filesize"] = 999
        second = run_sync(client, cache_path=cache_path)

        assert [c["kind"] for c in second["changes"]] == ["file_updated"]
        assert CREDENTIAL[:12] not in json.dumps(second)
        _print_change_table(second["changes"])
        assert CREDENTIAL[:12] not in capsys.readouterr().out

    def test_a_warning_that_quotes_a_token_is_sanitized_too(self, cache_path):
        remember_secret(CREDENTIAL)
        client = _FakeClient()

        def _fail(course_ids):
            raise RuntimeError(f"refused: wstoken={CREDENTIAL}")

        client.get_forums_by_courses = _fail
        result = run_sync(client, cache_path=cache_path)
        assert result["outcome"] == "partial"
        assert [w for w in result["warnings"] if w.startswith("forums:")]
        assert CREDENTIAL not in json.dumps(result)

    def test_fingerprints_are_still_taken_from_what_moodle_sent(
        self, cache_path,
    ):
        """Sanitizing the result must not reach back into the comparison.

        In either direction. What did not change is not a change, and two
        module names that read the same once redacted are still two
        names: fingerprinted after sanitizing, the edit between them
        would have gone unreported.
        """
        remember_secret(CREDENTIAL)
        client = _TokenInNameClient()
        module = client.contents[0]["modules"][0]
        module["name"] = "Slides wstoken=first"
        run_sync(client, cache_path=cache_path)
        for _ in range(2):
            again = run_sync(client, cache_path=cache_path)
            assert again["changes"] == []
            assert again["categories"]["files"]["updated"] == 0

        module["name"] = "Slides wstoken=second"
        edited = run_sync(client, cache_path=cache_path)
        assert [c["kind"] for c in edited["changes"]] == ["file_updated"]
        assert edited["categories"]["files"]["updated"] == 1
        shown = json.dumps(edited)
        assert "first" not in shown and "second" not in shown

    def test_the_item_is_found_again_under_its_scrubbed_key(self, cache_path):
        """Looked up raw, it would be missed and reported as new every run."""
        remember_secret(CREDENTIAL)
        client = _TokenInNameClient()
        run_sync(client, cache_path=cache_path)
        again = run_sync(client, cache_path=cache_path)
        assert again["changes"] == []
        assert again["categories"]["files"]["new"] == 0
        with CacheStore(cache_path) as cache:
            assert len(cache.get_items(SCOPE, "files")) == 1

    def test_a_row_an_earlier_version_stored_raw_is_not_announced_as_new(
        self, cache_path,
    ):
        """The upgrade path: the key on disk still holds the token."""
        client = _TokenInNameClient()
        remember_secret(CREDENTIAL)
        run_sync(client, cache_path=cache_path)
        self._restore_the_key_as_built(cache_path)
        assert CREDENTIAL.encode() in cache_path.read_bytes()

        result = run_sync(client, cache_path=cache_path)

        assert result["changes"] == []
        assert result["categories"]["files"]["new"] == 0
        assert CREDENTIAL.encode() not in cache_path.read_bytes()
        with CacheStore(cache_path) as cache:
            assert len(cache.get_items(SCOPE, "files")) == 1

    RAW_KEY = (
        f"201:10:{CREDENTIAL}.pdf:/|/webservice/pluginfile.php/10/"
        f"{CREDENTIAL}.pdf"
    )

    def _restore_the_key_as_built(self, cache_path):
        """Put the file's row back under the key an earlier Worsaga used."""
        conn = sqlite3.connect(cache_path, isolation_level=None)
        try:
            changed = conn.execute(
                "UPDATE items SET item_key = ? WHERE category = 'files'",
                (self.RAW_KEY,),
            ).rowcount
        finally:
            conn.close()
        assert changed == 1

    def test_a_rotated_token_in_a_stored_key_is_moved_not_announced(
        self, cache_path,
    ):
        """The token in the key is no longer the one this run knows."""
        client = _TokenInNameClient()
        run_sync(client, cache_path=cache_path)
        self._restore_the_key_as_built(cache_path)

        # Nothing registered: the old token is in no registry any more.
        result = run_sync(client, cache_path=cache_path)

        assert result["changes"] == []
        assert result["categories"]["files"]["new"] == 0
        with CacheStore(cache_path) as cache:
            (key,) = cache.get_items(SCOPE, "files")
        assert CREDENTIAL not in key
        # And on disk, not only in what a read hands back: a read cleans
        # keys on the way out, so it would say this of a row nobody moved.
        assert self._keys_on_disk(cache_path) == [key]

    def _keys_on_disk(self, cache_path):
        conn = sqlite3.connect(cache_path)
        try:
            return [row[0] for row in conn.execute(
                "SELECT item_key FROM items WHERE category = 'files'"
            ).fetchall()]
        finally:
            conn.close()

    def test_a_name_two_rules_meet_in_is_not_new_on_every_sync(
        self, cache_path,
    ):
        """A hex run with a parameter behind it: cleaned once where the
        key is built and once where it is stored, and the two differed."""
        client = _FakeClient()
        entry = client.contents[0]["modules"][0]["contents"][0]
        entry["filename"] = "a" * 32 + "_token=x.pdf"
        entry["fileurl"] = f"{SITE}/webservice/pluginfile.php/10/notes.pdf"
        run_sync(client, cache_path=cache_path)
        for _ in range(2):
            again = run_sync(client, cache_path=cache_path)
            assert again["changes"] == []
            assert again["categories"]["files"]["new"] == 0
        assert len(self._keys_on_disk(cache_path)) == 1

    def test_files_whose_names_only_look_like_a_parameter_stay_apart(
        self, cache_path,
    ):
        """One folder, two files; they used to share a row and a key.

        The second overwrote the first, and every sync after that
        compared one file with the other's fingerprint and reported an
        update nobody had made.
        """
        client = _FakeClient()
        module = client.contents[0]["modules"][0]
        module["contents"] = [
            {"type": "file", "filename": f"lexer_token={kind}", "filepath": path,
             "fileurl": f"{SITE}/webservice/pluginfile.php/10/{kind}",
             "filesize": size, "mimetype": "application/pdf",
             "timemodified": RECENT}
            for kind, path, size in (
                ("int.pdf", "/week1/", 100), ("str.pptx", "/week2/", 200),
            )
        ]
        first = run_sync(client, cache_path=cache_path)
        assert first["categories"]["files"]["items"] == 2
        with CacheStore(cache_path) as cache:
            assert len(cache.get_items(SCOPE, "files")) == 2

        for _ in range(2):
            again = run_sync(client, cache_path=cache_path)
            assert again["changes"] == []
            assert again["categories"]["files"]["updated"] == 0

    def test_ordinary_keys_are_exactly_what_they_were(self, cache_path):
        """Pinned, because changing one re-reports every item in a cache."""
        run_sync(_FakeClient(), cache_path=cache_path)
        with CacheStore(cache_path) as cache:
            keys = {
                name: sorted(cache.get_items(SCOPE, name))
                for name in SYNC_CATEGORIES
            }
        assert keys == {
            "deadlines": ["assignment:1"],
            "files": [
                "201:10:week1.pdf:/|/webservice/pluginfile.php/10/week1.pdf",
            ],
            "grades": ["201:8", "201:9"],
            "forums": ["6:301"],
        }

    def test_a_file_name_sqlite_cannot_bind_does_not_fail_the_sync(
        self, cache_path,
    ):
        client = _FakeClient()
        entry = client.contents[0]["modules"][0]["contents"][0]
        entry["filename"] = json.loads('"odd\\ud800name.pdf"')
        for _ in range(2):
            result = run_sync(client, cache_path=cache_path)
            assert result["outcome"] == "success"
            assert result["changes"] == []


class TestStoredRowsTheDiffCannotUse:
    """A stored row that is not a record must not fail the whole run."""

    FILE_KEY = "201:10:week1.pdf:/|/webservice/pluginfile.php/10/week1.pdf"

    @pytest.mark.parametrize("payload", ["{not json", "[1, 2]", '"text"', "7"])
    def test_a_changed_item_is_reported_without_a_before_view(
        self, cache_path, payload,
    ):
        run_sync(_FakeClient(), cache_path=cache_path)
        conn = sqlite3.connect(cache_path, isolation_level=None)
        try:
            conn.execute(
                "UPDATE items SET payload = ?, fingerprint = ?"
                " WHERE category = 'files' AND item_key = ?",
                (payload, "v2:" + "0" * 64, self.FILE_KEY),
            )
        finally:
            conn.close()

        result = run_sync(_FakeClient(), cache_path=cache_path)

        assert result["outcome"] == "success"
        (change,) = result["changes"]
        assert change["kind"] == "file_updated"
        assert change["before"] is None
        assert change["after"]["file_name"] == "week1.pdf"
        # And the run healed the row it could not read.
        with CacheStore(cache_path) as cache:
            stored = cache.get_items(SCOPE, "files")[self.FILE_KEY]
        assert stored["payload"]["file_name"] == "week1.pdf"

    def test_a_feedback_string_utf8_cannot_encode_does_not_fail_the_sync(
        self, cache_path,
    ):
        client = _FakeClient()
        client.grades["usergrades"][0]["gradeitems"][0]["feedback"] = (
            json.loads('"well done \\ud83d"')
        )
        result = run_sync(client, cache_path=cache_path)
        assert result["outcome"] == "success"
        assert result["categories"]["grades"]["synced"] is True


class TestAFileActivitySavedAgain:
    """A teacher who opens a file activity and saves it raises the number
    in its files' links. Nothing about the files has changed."""

    @staticmethod
    def _link(client, revision, *, module="mod_resource", name="week1.pdf"):
        record = client.contents[0]["modules"][0]["contents"][0]
        record["fileurl"] = (
            f"{SITE}/webservice/pluginfile.php/55/{module}/content/"
            f"{revision}/{name}?forcedownload=1"
        )
        return record

    @staticmethod
    def _rows(cache_path):
        conn = sqlite3.connect(cache_path)
        try:
            return conn.execute(
                "SELECT item_key FROM items WHERE category = 'files'",
            ).fetchall()
        finally:
            conn.close()

    @pytest.mark.parametrize(
        "module", ["mod_resource", "mod_folder", "mod_page", "mod_imscp"],
    )
    def test_is_not_a_new_file(self, cache_path, module):
        client = _FakeClient()
        self._link(client, 3, module=module)
        run_sync(client, cache_path=cache_path)
        self._link(client, 4, module=module)
        assert run_sync(client, cache_path=cache_path)["changes"] == []

    def test_a_file_replaced_is_updated_not_new(self, cache_path):
        client = _FakeClient()
        self._link(client, 3)
        run_sync(client, cache_path=cache_path)
        self._link(client, 4)["filesize"] = 999
        changes = run_sync(client, cache_path=cache_path)["changes"]
        assert [change["kind"] for change in changes] == ["file_updated"]

    def test_rows_filed_with_the_number_are_the_same_files(
        self, cache_path, monkeypatch,
    ):
        """What an upgrade finds: one row for each time it was saved."""
        from worsaga import cache, materials

        client = _FakeClient()
        with monkeypatch.context() as before:
            before.setattr(materials, "without_link_revision", lambda text: text)
            before.setattr(cache, "without_link_revision", lambda text: text)
            self._link(client, 3)
            run_sync(client, cache_path=cache_path)
            time.sleep(1.1)
            self._link(client, 4)["filesize"] = 999
            assert [
                change["kind"]
                for change in run_sync(client, cache_path=cache_path)["changes"]
            ] == ["new_file"]
        assert len(self._rows(cache_path)) == 2

        self._link(client, 5)
        after = run_sync(client, cache_path=cache_path)
        # The newer of the two rows is the one the file is compared with.
        assert after["changes"] == []
        assert len(self._rows(cache_path)) == 1

    def test_two_entries_of_a_database_stay_two_files(self):
        from worsaga.cache import without_link_revision

        links = [
            f"{SITE}/pluginfile.php/55/mod_data/content/{entry}/photo.jpg"
            for entry in (7, 8)
        ]
        assert [without_link_revision(link) for link in links] == links

    @pytest.mark.parametrize("link", [
        "https://moodle.example.com/webservice/pluginfile.php/55/mod_resource/content/{}/2/notes.pdf",
        "https://moodle.example.com/pluginfile.php?file=%2F55%2Fmod_folder%2Fcontent%2F{}%2F2%2Fnotes.pdf",
        "https://moodle.example.com/pluginfile.php?file=/55/mod_page/content/{}/2/notes.pdf",
        "https://moodle.example.com/pluginfile.php?forcedownload=1&file=%2F55%2Fmod_folder%2Fcontent%2F{}%2F2%2Fnotes.pdf",
    ])
    def test_only_the_revision_goes(self, link):
        from worsaga.cache import without_link_revision

        assert (
            without_link_revision(link.format(3))
            == without_link_revision(link.format(41))
        )
        # A folder in the file's own path, also a number, stays.
        assert without_link_revision(link.format(3)) != without_link_revision(
            link.replace("2/notes", "9/notes").replace("2%2Fnotes", "9%2Fnotes")
            .format(3),
        )


    @pytest.mark.parametrize("query", [
        "token=abc123456789&file=", "forcedownload=1&file=",
        "file=", "token=abc123456789&forcedownload=1&file=",
    ])
    def test_a_link_that_names_its_file_in_the_query(self, cache_path, query):
        """The key as built and the key a stored one is moved to are one."""
        client = _FakeClient()
        record = client.contents[0]["modules"][0]["contents"][0]
        for revision in (3, 3, 4):
            record["fileurl"] = (
                f"{SITE}/webservice/pluginfile.php?{query}%2F55%2F"
                f"mod_resource%2Fcontent%2F{revision}%2Fweek1.pdf"
            )
            assert run_sync(client, cache_path=cache_path)["changes"] == []
        assert len(self._rows(cache_path)) == 1


    def test_a_link_activity_without_a_file_list(self, cache_path):
        client = _FakeClient()
        for revision in (3, 3, 4):
            client.contents[0]["modules"][0] = {
                "id": 42, "modname": "url", "name": "Handout",
                "url": f"{SITE}/pluginfile.php/55/mod_resource/content/"
                       f"{revision}/handout.pdf",
            }
            assert run_sync(client, cache_path=cache_path)["changes"] == []
        assert len(self._rows(cache_path)) == 1


class TestNamesSpeltDifferentlyByAnEarlierVersion:
    @pytest.mark.parametrize(("sent", "then"), [
        ("Intro to &lt;html&gt; tags", "Intro to tags"),
        ("HTML &amp;amp; entities", "HTML &amp; entities"),
    ])
    def test_a_name_this_version_stored_is_compared_as_it_is(
        self, cache_path, sent, then,
    ):
        """Decoded a second time it became the new name, and nothing was said."""
        client = _FakeClient()
        module = client.contents[0]["modules"][0]
        module["name"] = sent
        run_sync(client, cache_path=cache_path)
        module["name"] = then
        [change] = run_sync(client, cache_path=cache_path)["changes"]
        assert change["kind"] == "file_updated"
        assert change["before"]["module_name"] != change["after"]["module_name"]

    def test_what_an_update_says_the_name_was(self, cache_path):
        client = _FakeClient()
        module = client.contents[0]["modules"][0]
        module["name"] = "Intro to &lt;html&gt; tags"
        run_sync(client, cache_path=cache_path)
        module["contents"][0]["filesize"] = 999
        [change] = run_sync(client, cache_path=cache_path)["changes"]
        assert change["before"]["module_name"] == "Intro to <html> tags"

    def test_are_not_reported_as_updates(self, cache_path, monkeypatch):
        """"Q&amp;A" is kept as "Q&A" now, and Moodle changed nothing."""
        from worsaga import materials, sync

        client = _FakeClient()
        client.contents[0]["name"] = "Week 1 &amp; 2"
        client.contents[0]["modules"][0]["name"] = "Q&amp;A slides"
        with monkeypatch.context() as before:
            before.setattr(materials, "shown_name", lambda item: item.get("name"))
            before.setattr(sync._CATEGORIES["files"], "fingerprint_version", 1)
            run_sync(client, cache_path=cache_path)
        conn = sqlite3.connect(cache_path)
        assert "Q&amp;A" in conn.execute(
            "SELECT payload FROM items WHERE category = 'files'",
        ).fetchone()[0]
        conn.close()

        after = run_sync(client, cache_path=cache_path)
        assert after["changes"] == []
        assert after["categories"]["files"]["migrated"] == 1
        # And it is kept the new way from here on.
        assert run_sync(
            client, cache_path=cache_path,
        )["categories"]["files"]["migrated"] == 0

        client.contents[0]["modules"][0]["name"] = "Q&amp;A slides, week 2"
        renamed = run_sync(client, cache_path=cache_path)["changes"]
        assert [change["kind"] for change in renamed] == ["file_updated"]


    def test_a_file_replaced_before_the_upgrade_is_still_reported(
        self, cache_path, monkeypatch,
    ):
        from worsaga import materials, sync

        client = _FakeClient()
        module = client.contents[0]["modules"][0]
        module["name"] = "Q&amp;A slides"
        # Kept without what looks like a credential in it, which is not a
        # difference from the name Moodle sends.
        module["contents"][0]["filename"] = "lexer_token=int.pdf"
        with monkeypatch.context() as before:
            before.setattr(materials, "shown_name", lambda item: item.get("name"))
            before.setattr(sync._CATEGORIES["files"], "fingerprint_version", 1)
            run_sync(client, cache_path=cache_path)
            before.setattr(sync._CATEGORIES["files"], "fingerprint_version", 2)
            copy = shutil.copy(cache_path, f"{cache_path}.copy")
        assert run_sync(client, cache_path=copy)["changes"] == []
        module["contents"][0]["filesize"] = 999
        [change] = run_sync(client, cache_path=cache_path)["changes"]
        assert change["kind"] == "file_updated"
        assert change["before"]["module_name"] == "Q&A slides"


class TestWhatAFileChangeIsCalled:
    def test_the_text_of_a_page_goes_by_the_page(self, cache_path):
        client = _FakeClient()
        run_sync(client, cache_path=cache_path)
        client.contents[0]["modules"].append({
            "id": 12, "name": "Reading guidance", "modname": "page",
            "contents": [{
                "type": "file", "filename": "index.html", "filepath": "/",
                "fileurl": f"{SITE}/webservice/pluginfile.php/9/mod_page/content/index.html",
                "filesize": 10, "mimetype": "text/html", "timemodified": RECENT,
            }],
        })
        (change,) = run_sync(client, cache_path=cache_path)["changes"]
        assert change["title"] == "Reading guidance"
