"""Tests for retention windows, enrolment loss, and the index's format check.

What a sync records is kept for a window and then pruned, inside the
sync's own transaction and under its own account only. A course missing
from a complete course list is hidden at once and deleted one window
later unless the user keeps it. An index this SQLite cannot read says so
and how to rebuild it.
"""

import json
import sqlite3
import time
from unittest.mock import patch

import pytest

from worsaga.cache import (
    FORGOTTEN_CATEGORY_PREFIX,
    UNENROLLED_META_PREFIX,
    CacheStore,
)
from worsaga.principal import principal_meta_key, scope_key
from worsaga.sync import (
    KEEP_UNENROLLED_ENV,
    RETAIN_CHANGES_ENV,
    RETAIN_DISAPPEARED_ENV,
    get_recent_changes,
    resolve_retention,
    run_sync,
    unenrolled_courses,
)
from worsaga.synclock import SyncLock
from worsaga.textindex import (
    TextIndexStore,
    build_text_index,
    search_text_index,
)

SITE = "https://moodle.example.com"
USERID = 7
SCOPE = scope_key(SITE, USERID)
OTHER_SCOPE = scope_key(SITE, 8)

DAY = 86400
#: The runs' own clock. Far from the real one on purpose, so that nothing
#: here passes because a window happened to line up with today.
T0 = 1_800_000_000
RECENT = int(time.time()) - 2 * DAY
FUTURE = int(time.time()) + 5 * DAY


def _module(course_id, module_id, name):
    return {
        "id": module_id, "name": name, "modname": "resource",
        "contents": [{
            "type": "file", "filename": name, "filepath": "/",
            "fileurl": f"{SITE}/webservice/pluginfile.php/{course_id}/{name}",
            "filesize": 64, "mimetype": "text/plain", "timemodified": RECENT,
        }],
    }


class _Client:
    """Two courses whose files, grades and enrolment a test can change."""

    base_url = SITE
    verified_userid = USERID

    def __init__(self):
        self.courses = [
            {"id": 201, "shortname": "AA101", "fullname": "Course A"},
            {"id": 202, "shortname": "BB202", "fullname": "Course B"},
        ]
        self.files = {
            201: {"aa-notes.txt": b"Alpha covers gradient descent."},
            202: {"bb-notes.txt": b"Beta covers gradient boosting."},
        }
        self.grades = {
            201: [{"id": 91, "itemname": "AA quiz", "gradeformatted": "70.00",
                   "grademin": 0, "grademax": 100}],
            202: [{"id": 92, "itemname": "BB quiz", "gradeformatted": "60.00",
                   "grademin": 0, "grademax": 100}],
        }
        self.assignments = {
            201: [{"id": 1, "name": "AA essay", "duedate": FUTURE}],
            202: [{"id": 2, "name": "BB essay", "duedate": FUTURE}],
        }
        self.failing_gradebooks: set[int] = set()
        self.fail_contents = False
        self.fail_course_list = False
        #: When set, what the course list answers instead of the courses.
        self.course_list_reply = None

    def get_courses(self):
        if self.fail_course_list:
            raise RuntimeError("course list unavailable")
        if self.course_list_reply is not None:
            return self.course_list_reply
        return [dict(course) for course in self.courses]

    def get_assignments_by_courses(self, course_ids):
        return {"courses": [
            {"id": cid, "assignments": list(self.assignments.get(cid, []))}
            for cid in course_ids
        ]}

    def get_quizzes(self, course_ids=None):
        return {"quizzes": []}

    def get_course_contents(self, course_id):
        if self.fail_contents:
            raise RuntimeError("contents unavailable")
        names = sorted(self.files.get(course_id, {}))
        modules = [
            _module(course_id, 1000 * course_id + number, name)
            for number, name in enumerate(names)
        ]
        return [{"id": 1, "section": 1, "name": "Week 1", "modules": modules}]

    def get_user_grade_items(self, course_id):
        if course_id in self.failing_gradebooks:
            raise RuntimeError("gradebook unavailable")
        return {"usergrades": [{"gradeitems": [
            dict(item) for item in self.grades.get(course_id, [])
        ]}]}

    def get_forums_by_courses(self, course_ids):
        return {"forums": []}

    def _get_forum_discussions(self, forum_id):
        return {"discussions": []}

    def download_file(self, fileurl):
        course, name = fileurl.rsplit("/", 2)[-2:]
        return self.files[int(course)][name]

    def leave(self, course_id):
        self.courses = [c for c in self.courses if c["id"] != course_id]

    def rejoin(self, course_id, shortname):
        self.courses.append(
            {"id": course_id, "shortname": shortname, "fullname": shortname},
        )


@pytest.fixture
def cache_path(tmp_path):
    return tmp_path / "cache.db"


@pytest.fixture
def index_path(tmp_path):
    return tmp_path / "search.db"


def _sync(client, cache_path, at, **kwargs):
    kwargs.setdefault("index_path", cache_path.parent / "no-index.db")
    return run_sync(client, cache_path=cache_path, now=at, **kwargs)


def _events(cache_path, scope=SCOPE):
    with CacheStore(cache_path) as cache:
        return cache.get_changes(scope, since_ts=0)


def _item_keys(cache_path, category, scope=SCOPE):
    conn = sqlite3.connect(cache_path)
    try:
        return sorted(row[0] for row in conn.execute(
            "SELECT item_key FROM items WHERE site = ? AND category = ?",
            (scope, category),
        ))
    finally:
        conn.close()


def _rows_naming(cache_path, text, scope=SCOPE):
    """Count item and change rows under *scope* that mention *text*."""
    conn = sqlite3.connect(cache_path)
    try:
        items = conn.execute(
            "SELECT COUNT(*) FROM items WHERE site = ? AND payload LIKE ?",
            (scope, f"%{text}%"),
        ).fetchone()[0]
        changes = conn.execute(
            "SELECT COUNT(*) FROM changes WHERE site = ? AND detail LIKE ?",
            (scope, f"%{text}%"),
        ).fetchone()[0]
    finally:
        conn.close()
    return items, changes


class TestSettings:
    def test_defaults(self, monkeypatch):
        for name in (RETAIN_CHANGES_ENV, RETAIN_DISAPPEARED_ENV, KEEP_UNENROLLED_ENV):
            monkeypatch.delenv(name, raising=False)
        policy = resolve_retention()
        assert (policy["changes_days"], policy["disappeared_days"]) == (180, 90)
        assert policy["keep_unenrolled"] is False
        assert policy["problems"] == []
        assert set(policy["sources"].values()) == {"default"}

    def test_environment_overrides_and_zero(self, monkeypatch):
        monkeypatch.setenv(RETAIN_CHANGES_ENV, "0")
        monkeypatch.setenv(RETAIN_DISAPPEARED_ENV, "30")
        monkeypatch.setenv(KEEP_UNENROLLED_ENV, "yes")
        policy = resolve_retention()
        assert (policy["changes_days"], policy["disappeared_days"]) == (0, 30)
        assert policy["keep_unenrolled"] is True
        assert set(policy["sources"].values()) == {"environment"}

    @pytest.mark.parametrize("value", ["forever", "-1", "1.5", "99999"])
    def test_an_unusable_window_is_a_problem_that_does_not_quote_it(
        self, monkeypatch, value,
    ):
        monkeypatch.setenv(RETAIN_CHANGES_ENV, value)
        policy = resolve_retention()
        assert policy["changes_days"] is None
        assert len(policy["problems"]) == 1
        assert RETAIN_CHANGES_ENV in policy["problems"][0]
        assert value not in policy["problems"][0]

    def test_an_unreadable_keep_flag_reads_as_keep(self, monkeypatch):
        monkeypatch.setenv(KEEP_UNENROLLED_ENV, "please")
        policy = resolve_retention()
        assert policy["keep_unenrolled"] is True
        assert policy["problems"]


class TestChangeFeedRetention:
    def _history(self, client, cache_path):
        """One event at T0+1d and one at T0+100d."""
        _sync(client, cache_path, T0)
        client.files[201]["aa-week2.txt"] = b"week two"
        _sync(client, cache_path, T0 + DAY)
        client.files[201]["aa-week3.txt"] = b"week three"
        _sync(client, cache_path, T0 + 100 * DAY)
        assert len(_events(cache_path)) == 2

    def test_changes_older_than_the_window_go_and_younger_ones_stay(
        self, cache_path,
    ):
        client = _Client()
        self._history(client, cache_path)
        result = _sync(client, cache_path, T0 + 182 * DAY)
        assert result["retention"]["applied"] is True
        assert result["retention"]["removed"]["changes"] == 1
        assert [e["title"] for e in _events(cache_path)] == ["aa-week3.txt"]

    def test_pruning_is_reported_apart_from_the_changes(self, cache_path):
        client = _Client()
        self._history(client, cache_path)
        result = _sync(client, cache_path, T0 + 182 * DAY)
        # Nothing happened on Moodle; the removal is housekeeping.
        assert result["changes"] == []
        assert "kind" not in json.dumps(result["retention"])

    def test_zero_keeps_changes_for_ever(self, cache_path, monkeypatch):
        monkeypatch.setenv(RETAIN_CHANGES_ENV, "0")
        client = _Client()
        self._history(client, cache_path)
        result = _sync(client, cache_path, T0 + 5000 * DAY)
        assert result["retention"]["removed"]["changes"] == 0
        assert len(_events(cache_path)) == 2

    def test_old_run_records_go_but_the_newest_stays(self, cache_path):
        client = _Client()
        for day in (0, 1, 2):
            _sync(client, cache_path, T0 + day * DAY)
        _sync(client, cache_path, T0 + 400 * DAY)
        conn = sqlite3.connect(cache_path)
        try:
            runs = [row[0] for row in conn.execute(
                "SELECT finished_at FROM sync_runs WHERE site = ?", (SCOPE,),
            )]
        finally:
            conn.close()
        assert runs == [T0 + 400 * DAY]
        with CacheStore(cache_path) as cache:
            assert cache.last_sync_at(SCOPE) == T0 + 400 * DAY

    def test_other_accounts_and_quarantined_rows_are_never_touched(
        self, cache_path,
    ):
        client = _Client()
        _sync(client, cache_path, T0)
        conn = sqlite3.connect(cache_path)
        for key in (OTHER_SCOPE, SITE):
            conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES (?, 'files', 'k', 'new_file', '{}', ?)",
                (key, T0 - 1000 * DAY),
            )
        conn.commit()
        conn.close()
        result = _sync(client, cache_path, T0 + 400 * DAY)
        assert result["retention"]["applied"] is True
        conn = sqlite3.connect(cache_path)
        try:
            kept = sorted(row[0] for row in conn.execute(
                "SELECT site FROM changes WHERE site != ?", (SCOPE,),
            ))
        finally:
            conn.close()
        assert kept == sorted([OTHER_SCOPE, SITE])

    def test_a_failed_run_prunes_nothing(self, cache_path):
        client = _Client()
        self._history(client, cache_path)
        client.fail_course_list = True
        result = _sync(client, cache_path, T0 + 400 * DAY)
        assert result["outcome"] == "failed"
        assert result["retention"]["applied"] is False
        assert len(_events(cache_path)) == 2

    def test_a_skipped_run_prunes_nothing(self, cache_path):
        from worsaga.principal import canonical_origin

        client = _Client()
        self._history(client, cache_path)
        held = SyncLock(canonical_origin(SITE), str(cache_path))
        assert held.acquire()
        try:
            result = _sync(client, cache_path, T0 + 400 * DAY)
        finally:
            held.release()
        assert result["outcome"] == "skipped"
        assert len(_events(cache_path)) == 2

    def test_an_unusable_setting_prunes_nothing_and_says_why(
        self, cache_path, monkeypatch,
    ):
        client = _Client()
        self._history(client, cache_path)
        monkeypatch.setenv(RETAIN_CHANGES_ENV, "forever")
        result = _sync(client, cache_path, T0 + 400 * DAY)
        assert result["outcome"] == "success"
        assert result["retention"]["applied"] is False
        assert RETAIN_CHANGES_ENV in result["retention"]["reason"]
        assert len(_events(cache_path)) == 2


class TestDisappearedItems:
    def _gone_since_t0(self, client, cache_path):
        """aa-old.txt is seen at T0 and gone from T0+1d."""
        client.files[201]["aa-old.txt"] = b"old handout"
        _sync(client, cache_path, T0)
        del client.files[201]["aa-old.txt"]
        _sync(client, cache_path, T0 + DAY)

    def _has_old_file(self, cache_path):
        return any("aa-old.txt" in key for key in _item_keys(cache_path, "files"))

    def test_an_item_gone_longer_than_the_window_is_removed(self, cache_path):
        client = _Client()
        self._gone_since_t0(client, cache_path)
        result = _sync(client, cache_path, T0 + 80 * DAY)
        assert result["retention"]["removed"]["disappeared_items"] == 0
        assert self._has_old_file(cache_path)
        result = _sync(client, cache_path, T0 + 92 * DAY)
        assert result["retention"]["removed"]["disappeared_items"] == 1
        assert not self._has_old_file(cache_path)
        # What stays is a digest: nothing of the name, the size or the time.
        forgotten = _item_keys(cache_path, FORGOTTEN_CATEGORY_PREFIX + "files")
        assert len(forgotten) == 1 and "aa-old" not in forgotten[0]
        assert _rows_naming(cache_path, "aa-old") == (0, 0)

    def test_an_item_that_comes_back_after_removal_is_not_new(self, cache_path):
        client = _Client()
        self._gone_since_t0(client, cache_path)
        _sync(client, cache_path, T0 + 92 * DAY)
        client.files[201]["aa-old.txt"] = b"old handout"
        result = _sync(client, cache_path, T0 + 93 * DAY)
        assert result["changes"] == []
        assert result["categories"]["files"]["new"] == 0
        assert result["categories"]["files"]["adopted"] == 1
        # The item is an item again, and its digest is gone with it.
        assert self._has_old_file(cache_path)
        assert _item_keys(cache_path, FORGOTTEN_CATEGORY_PREFIX + "files") == []

    def test_the_digest_goes_one_window_after_the_item(self, cache_path):
        client = _Client()
        self._gone_since_t0(client, cache_path)
        _sync(client, cache_path, T0 + 92 * DAY)
        result = _sync(client, cache_path, T0 + 183 * DAY)
        assert result["retention"]["removed"]["forgotten_keys"] == 1
        assert _item_keys(cache_path, FORGOTTEN_CATEGORY_PREFIX + "files") == []
        # Gone for two windows: nothing at all is kept, so it is new.
        client.files[201]["aa-old.txt"] = b"old handout"
        result = _sync(client, cache_path, T0 + 184 * DAY)
        assert [c["kind"] for c in result["changes"]] == ["new_file"]

    def test_rows_of_a_category_this_run_did_not_sync_are_kept(
        self, cache_path,
    ):
        client = _Client()
        self._gone_since_t0(client, cache_path)
        result = _sync(
            client, cache_path, T0 + 200 * DAY, categories=["deadlines"],
        )
        assert result["retention"]["removed"]["disappeared_items"] == 0
        assert self._has_old_file(cache_path)
        client.fail_contents = True
        result = _sync(client, cache_path, T0 + 201 * DAY)
        assert result["categories"]["files"]["synced"] is False
        assert result["retention"]["removed"]["disappeared_items"] == 0
        assert self._has_old_file(cache_path)

    def test_grades_of_a_course_whose_gradebook_failed_are_kept(
        self, cache_path,
    ):
        client = _Client()
        _sync(client, cache_path, T0)
        client.failing_gradebooks = {202}
        result = _sync(client, cache_path, T0 + 200 * DAY)
        assert result["outcome"] == "success"
        assert result["retention"]["removed"]["disappeared_items"] == 0
        assert "202:92" in _item_keys(cache_path, "grades")
        # The row was needed: the gradebook comes back with a new grade,
        # and that is a change only because the old row was still there.
        client.failing_gradebooks = set()
        client.grades[202][0]["gradeformatted"] = "85.00"
        result = _sync(client, cache_path, T0 + 201 * DAY)
        assert [c["kind"] for c in result["changes"]] == ["grade_updated"]

    def test_zero_keeps_disappeared_items_for_ever(self, cache_path, monkeypatch):
        monkeypatch.setenv(RETAIN_DISAPPEARED_ENV, "0")
        client = _Client()
        self._gone_since_t0(client, cache_path)
        result = _sync(client, cache_path, T0 + 5000 * DAY)
        assert result["retention"]["removed"]["disappeared_items"] == 0
        assert self._has_old_file(cache_path)

    def test_nothing_is_called_disappeared_without_a_complete_course_list(
        self, cache_path,
    ):
        client = _Client()
        self._gone_since_t0(client, cache_path)
        # One entry without an id: the list cannot be taken as whole, so
        # this run cannot say which courses it read.
        client.course_list_reply = [*client.get_courses(), {"shortname": "CC303"}]
        result = _sync(client, cache_path, T0 + 200 * DAY)
        assert result["retention"]["removed"]["disappeared_items"] == 0
        assert self._has_old_file(cache_path)


class TestEnrolmentLoss:
    def _history(self, client, cache_path):
        """Both courses at T0, and one recorded change for BB202 at T0+1d."""
        _sync(client, cache_path, T0)
        client.files[202]["bb-week2.txt"] = b"week two of B"
        result = _sync(client, cache_path, T0 + DAY)
        assert [c["course_shortname"] for c in result["changes"]] == ["BB202"]

    def test_a_course_missing_from_a_complete_list_is_marked_and_hidden(
        self, cache_path,
    ):
        client = _Client()
        self._history(client, cache_path)
        client.leave(202)
        result = _sync(client, cache_path, T0 + 2 * DAY)
        assert result["enrolment"]["unenrolled"] == [{
            "course_id": 202, "course_shortname": "BB202",
            "since": T0 + 2 * DAY,
        }]
        assert result["enrolment"]["no_longer_enrolled"][0]["delete_after"] == (
            T0 + 92 * DAY
        )
        # Hidden from the change listing by default, there on request.
        assert get_recent_changes(SITE, cache_path=cache_path, since_ts=0) == []
        shown = get_recent_changes(
            SITE, cache_path=cache_path, since_ts=0, include_unenrolled=True,
        )
        assert [c["course_shortname"] for c in shown] == ["BB202"]
        assert [c["course_shortname"] for c in unenrolled_courses(
            SITE, cache_path=cache_path,
        )] == ["BB202"]

    @pytest.mark.parametrize("reply", [
        [],
        [{"id": 201, "shortname": "AA101"}, {"shortname": "BB202"}],
    ])
    def test_a_list_that_cannot_be_taken_as_whole_marks_nothing(
        self, cache_path, reply,
    ):
        client = _Client()
        self._history(client, cache_path)
        client.course_list_reply = reply
        result = _sync(client, cache_path, T0 + 2 * DAY)
        assert result["enrolment"] == {"checked": False}
        assert unenrolled_courses(SITE, cache_path=cache_path) == []

    def test_a_failed_course_list_marks_nothing(self, cache_path):
        client = _Client()
        self._history(client, cache_path)
        client.fail_course_list = True
        _sync(client, cache_path, T0 + 2 * DAY)
        assert unenrolled_courses(SITE, cache_path=cache_path) == []

    def test_a_course_that_comes_back_is_restored_not_duplicated(
        self, cache_path,
    ):
        client = _Client()
        self._history(client, cache_path)
        before = {
            category: _item_keys(cache_path, category)
            for category in ("deadlines", "files", "grades")
        }
        client.leave(202)
        _sync(client, cache_path, T0 + 2 * DAY)
        client.rejoin(202, "BB202")
        result = _sync(client, cache_path, T0 + 10 * DAY)
        assert result["enrolment"]["restored"] == [
            {"course_id": 202, "course_shortname": "BB202"},
        ]
        assert result["changes"] == []
        assert {
            category: _item_keys(cache_path, category)
            for category in ("deadlines", "files", "grades")
        } == before
        assert len(get_recent_changes(SITE, cache_path=cache_path, since_ts=0)) == 1

    def test_retention_deletes_a_course_left_longer_than_the_window(
        self, cache_path,
    ):
        client = _Client()
        self._history(client, cache_path)
        client.leave(202)
        _sync(client, cache_path, T0 + 2 * DAY)
        result = _sync(client, cache_path, T0 + 91 * DAY)
        assert result["enrolment"]["deleted"] == []
        assert _rows_naming(cache_path, "BB202") != (0, 0)
        result = _sync(client, cache_path, T0 + 92 * DAY)
        assert result["enrolment"]["deleted"] == [
            {"course_id": 202, "course_shortname": "BB202"},
        ]
        assert result["retention"]["removed"]["unenrolled_changes"] == 1
        # Files, grades, and the deadline that names it only by short name.
        assert result["retention"]["removed"]["unenrolled_items"] == 4
        assert _rows_naming(cache_path, "BB202") == (0, 0)
        assert unenrolled_courses(SITE, cache_path=cache_path) == []
        # The course still enrolled lost nothing.
        assert _rows_naming(cache_path, "AA101")[0] == 3

    def test_keeping_courses_you_left(self, cache_path, monkeypatch):
        monkeypatch.setenv(KEEP_UNENROLLED_ENV, "1")
        client = _Client()
        self._history(client, cache_path)
        client.leave(202)
        _sync(client, cache_path, T0 + 2 * DAY)
        result = _sync(client, cache_path, T0 + 400 * DAY)
        assert result["enrolment"]["deleted"] == []
        assert result["retention"]["removed"]["disappeared_items"] == 0
        assert result["enrolment"]["no_longer_enrolled"][0]["delete_after"] is None
        assert _rows_naming(cache_path, "BB202")[0] == 4
        # Kept, and still hidden.
        assert get_recent_changes(SITE, cache_path=cache_path, since_ts=0) == []

    def test_a_course_back_after_deletion_is_adopted_not_announced(
        self, cache_path,
    ):
        client = _Client()
        self._history(client, cache_path)
        client.leave(202)
        _sync(client, cache_path, T0 + 2 * DAY)
        _sync(client, cache_path, T0 + 92 * DAY)
        client.rejoin(202, "BB202")
        result = _sync(client, cache_path, T0 + 95 * DAY)
        assert result["changes"] == []

    def test_marks_are_per_account(self, cache_path):
        client = _Client()
        self._history(client, cache_path)
        client.leave(202)
        _sync(client, cache_path, T0 + 2 * DAY)
        with CacheStore(cache_path) as cache:
            assert cache.unenrolled_courses(OTHER_SCOPE) == {}
            assert set(cache.unenrolled_courses(SCOPE)) == {202}


class TestPurgeKnowsTheRecords:
    def test_purging_an_account_removes_its_course_record_and_no_other(
        self, cache_path,
    ):
        client = _Client()
        _sync(client, cache_path, T0)
        client.leave(202)
        _sync(client, cache_path, T0 + DAY)
        conn = sqlite3.connect(cache_path)
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, '{}')",
            (UNENROLLED_META_PREFIX + OTHER_SCOPE,),
        )
        conn.commit()
        conn.close()
        with CacheStore.open_for_removal(cache_path) as cache:
            cache.purge_scope(SCOPE)
        conn = sqlite3.connect(cache_path)
        try:
            keys = {row[0] for row in conn.execute("SELECT key FROM meta")}
        finally:
            conn.close()
        assert UNENROLLED_META_PREFIX + SCOPE not in keys
        assert UNENROLLED_META_PREFIX + OTHER_SCOPE in keys

    def test_purging_an_account_from_the_index_removes_its_course_record(
        self, cache_path, index_path,
    ):
        client = _Client()
        build_text_index(client, index_path=index_path, now=T0)
        client.leave(202)
        build_text_index(client, index_path=index_path, now=T0 + DAY)
        with TextIndexStore(index_path) as store:
            assert set(store.unenrolled_courses(SCOPE)) == {202}
        with TextIndexStore.open_for_removal(index_path) as store:
            store.purge_scope(SCOPE)
        conn = sqlite3.connect(index_path)
        try:
            keys = {row[0] for row in conn.execute("SELECT key FROM meta")}
        finally:
            conn.close()
        assert UNENROLLED_META_PREFIX + SCOPE not in keys
        assert principal_meta_key(SCOPE) not in keys


class TestIndexEnrolment:
    def _indexed(self, client, index_path):
        result = build_text_index(client, index_path=index_path, now=T0)
        assert result["files_indexed"] == 2
        found = search_text_index(SITE, "gradient", index_path=index_path)
        assert len(found["hits"]) == 2

    def test_a_sync_hides_a_course_left_from_the_search(
        self, cache_path, index_path,
    ):
        client = _Client()
        self._indexed(client, index_path)
        _sync(client, cache_path, T0, index_path=index_path)
        client.leave(202)
        result = _sync(client, cache_path, T0 + DAY, index_path=index_path)
        assert result["enrolment"]["index_checked"] is True
        found = search_text_index(SITE, "gradient", index_path=index_path)
        assert [hit["course_shortname"] for hit in found["hits"]] == ["AA101"]
        assert found["hits_hidden"] == 1
        assert [c["course_shortname"] for c in found["unenrolled_courses"]] == [
            "BB202",
        ]
        everything = search_text_index(
            SITE, "gradient", index_path=index_path, include_unenrolled=True,
        )
        assert len(everything["hits"]) == 2
        assert everything["hits_hidden"] == 0

    def test_a_code_is_one_course_when_its_namesake_is_hidden(self, index_path):
        """A code left behind by a course left is not a second course.

        Inside the window the course left keeps its text, hidden, and a
        course taken since under the same code was refused as ambiguous
        when searched by that code, though only one of them is shown.
        """
        from worsaga.courses import CourseAmbiguousError

        client = _Client()
        self._indexed(client, index_path)
        client.leave(202)
        build_text_index(client, index_path=index_path, now=T0 + DAY)
        client.rejoin(203, "BB202")
        client.files[203] = {"bb-new.txt": b"Beta now covers gradient clipping."}
        build_text_index(client, index_path=index_path, now=T0 + 2 * DAY)

        found = search_text_index(
            SITE, "gradient", index_path=index_path, course_shortname="BB202",
        )
        assert [hit["course_id"] for hit in found["hits"]] == [203]
        # The page left out from the course no longer taken is still said.
        assert found["hits_hidden"] == 1
        assert [c["course_id"] for c in found["unenrolled_courses"]] == [202]
        # Shown together, the two are two courses under one code again.
        with pytest.raises(CourseAmbiguousError, match="id 202.*id 203"):
            search_text_index(
                SITE, "gradient", index_path=index_path,
                course_shortname="BB202", include_unenrolled=True,
            )

    @pytest.mark.parametrize(("left", "current"), [
        ("ECON101", "ECON101A"), ("ECON101A", "ECON101"),
    ])
    def test_a_course_s_own_code_is_never_the_start_of_another_s(
        self, index_path, left, current,
    ):
        """Whether courses left are shown must not change which one is meant."""
        with TextIndexStore(index_path) as store:
            for cid, code in ((1, left), (2, current)):
                store.upsert_document(
                    SCOPE, f"{cid}:doc", "fp",
                    {"course_id": cid, "course_shortname": code},
                    [(1, "gradient descent")],
                )
            store.bind_principal(SCOPE, USERID)

        def _search(hidden, **asked):
            with patch.object(
                TextIndexStore, "unenrolled_courses", lambda self, scope: hidden,
            ):
                return search_text_index(
                    SITE, "gradient", index_path=index_path, principal=USERID,
                    course_shortname="ECON101", **asked,
                )

        wanted = 1 if left == "ECON101" else 2
        gone = {1: {"shortname": left, "since": T0}}
        found = _search(gone)
        assert [h["course_id"] for h in found["hits"]] == ([] if wanted == 1 else [2])
        # What is counted as held back is what the option would show.
        assert found["hits_hidden"] == (1 if wanted == 1 else 0)
        shown = _search(gone, include_unenrolled=True)
        assert [h["course_id"] for h in shown["hits"]] == [wanted]
        assert shown["course"]["shortname"] == "ECON101"

    def test_a_code_only_hidden_courses_carry_finds_their_pages_hidden(
        self, index_path,
    ):
        client = _Client()
        self._indexed(client, index_path)
        client.leave(202)
        build_text_index(client, index_path=index_path, now=T0 + DAY)
        found = search_text_index(
            SITE, "gradient", index_path=index_path, course_shortname="BB202",
        )
        assert found["hits"] == []
        assert found["hits_hidden"] == 1

    def test_a_sync_deletes_the_text_after_the_window(
        self, cache_path, index_path,
    ):
        client = _Client()
        self._indexed(client, index_path)
        client.leave(202)
        _sync(client, cache_path, T0 + DAY, index_path=index_path)
        result = _sync(client, cache_path, T0 + 92 * DAY, index_path=index_path)
        assert result["retention"]["removed"]["index_documents"] == 1
        with TextIndexStore(index_path) as store:
            assert store.stats(SCOPE)["documents"] == 1
            assert store.unenrolled_courses(SCOPE) == {}
        found = search_text_index(
            SITE, "boosting", index_path=index_path, include_unenrolled=True,
        )
        assert found["hits"] == []

    def test_an_index_build_marks_and_expires_on_its_own(self, index_path):
        client = _Client()
        self._indexed(client, index_path)
        client.leave(202)
        result = build_text_index(client, index_path=index_path, now=T0 + DAY)
        assert [c["course_id"] for c in result["enrolment"]["unenrolled"]] == [202]
        result = build_text_index(
            client, index_path=index_path, now=T0 + 92 * DAY,
        )
        assert result["enrolment"]["documents_removed"] == 1
        client.rejoin(202, "BB202")
        result = build_text_index(
            client, index_path=index_path, now=T0 + 93 * DAY,
        )
        assert result["files_indexed"] == 1

    def test_a_sync_creates_no_index_and_stamps_none(
        self, cache_path, index_path,
    ):
        client = _Client()
        client.leave(202)
        _sync(client, cache_path, T0, index_path=index_path)
        assert not index_path.exists()
        # An index holding only another account's documents is not this
        # account's to mark.
        with TextIndexStore(index_path) as store:
            store.bind_principal(OTHER_SCOPE, 8)
            store.upsert_document(
                OTHER_SCOPE, "202:x", "f", {"course_id": 202}, [(1, "text")],
            )
        result = _sync(client, cache_path, T0 + DAY, index_path=index_path)
        assert "index_checked" not in result["enrolment"]
        with TextIndexStore(index_path) as store:
            assert store.get_principal(SCOPE) is None
            assert store.unenrolled_courses(OTHER_SCOPE) == {}


class TestCommandLine:
    def test_config_shows_the_retention_in_effect(self, capsys, monkeypatch):
        monkeypatch.setenv(RETAIN_DISAPPEARED_ENV, "30")
        from worsaga.cli import main

        main(["config"])
        out = capsys.readouterr().out
        assert "Retention (applied at the end of each sync" in out
        assert f"180 days (default; {RETAIN_CHANGES_ENV}" in out
        assert f"30 days (environment; {RETAIN_DISAPPEARED_ENV}" in out
        assert f"{KEEP_UNENROLLED_ENV}=1 keeps them" in out

    def test_config_json_carries_the_settings(self, capsys, monkeypatch):
        monkeypatch.setenv(KEEP_UNENROLLED_ENV, "on")
        from worsaga.cli import main

        main(["config", "--json"])
        retention = json.loads(capsys.readouterr().out)["retention"]
        assert retention["changes_days"] == 180
        assert retention["keep_unenrolled"] is True
        assert retention["variables"]["keep_unenrolled"] == KEEP_UNENROLLED_ENV

    def test_an_unusable_value_is_shown_as_a_problem(self, capsys, monkeypatch):
        monkeypatch.setenv(RETAIN_CHANGES_ENV, "soon")
        from worsaga.cli import main

        main(["--demo", "doctor"])
        out = capsys.readouterr().out
        assert "recorded changes:    not usable" in out
        assert "nothing is pruned until it is fixed" in out

    def test_a_course_left_is_said_once_then_hidden_until_asked_for(
        self, capsys, monkeypatch,
    ):
        from worsaga.cli import main
        from worsaga.demo import DemoMoodleClient

        main(["--demo", "sync"])
        contents = DemoMoodleClient.get_course_contents

        def with_a_new_file(self, course_id):
            sections = contents(self, course_id)
            if int(course_id) == 101:
                sections[0]["modules"].append(_module(101, 99901, "econ-extra.txt"))
            return sections

        monkeypatch.setattr(DemoMoodleClient, "get_course_contents", with_a_new_file)
        main(["--demo", "sync"])
        courses = DemoMoodleClient.get_courses
        monkeypatch.setattr(
            DemoMoodleClient, "get_courses",
            lambda self: [c for c in courses(self) if c["id"] != 101],
        )
        capsys.readouterr()
        main(["--demo", "sync"])
        out = capsys.readouterr().out
        assert "ECON101 is no longer among your enrolled courses" in out
        assert f"set {KEEP_UNENROLLED_ENV}=1 to keep it" in out
        main(["--demo", "sync"])
        assert "no longer among" not in capsys.readouterr().out

        main(["--demo", "changes", "--since", "3650d"])
        shown = capsys.readouterr()
        assert "econ-extra.txt" not in shown.out
        assert "1 more from courses you are no longer enrolled in (ECON101)" in shown.err
        main(["--demo", "changes", "--since", "3650d", "--include-unenrolled"])
        shown = capsys.readouterr()
        assert "econ-extra.txt" in shown.out
        assert "no longer enrolled" not in shown.err

    def test_every_change_held_back_is_counted(self, capsys, monkeypatch):
        """More events in the window than one read returns, the newest of
        them about a course left: every one of those is counted."""
        from worsaga.cache import demo_cache_path
        from worsaga.cli import main
        from worsaga.demo import DEMO_BASE_URL, DEMO_USERID, DemoMoodleClient

        main(["--demo", "sync"])
        courses = DemoMoodleClient.get_courses
        monkeypatch.setattr(
            DemoMoodleClient, "get_courses",
            lambda self: [c for c in courses(self) if c["id"] != 101],
        )
        main(["--demo", "sync"])
        demo_scope = scope_key(DEMO_BASE_URL, DEMO_USERID)
        staying = next(c for c in courses(DemoMoodleClient()) if c["id"] != 101)
        already = sum(
            1 for event in get_recent_changes(
                DEMO_BASE_URL, since_days=1, limit=100_000,
                include_unenrolled=True,
            ) if event.get("course_id") == 101
        )
        now = int(time.time())
        with CacheStore(demo_cache_path()) as cache:
            cache.begin_immediate()
            for number in range(500):
                cache.record_change(demo_scope, "files", f"kept:{number}", {
                    "kind": "new_file", "title": f"file {number}",
                    "course_id": staying["id"],
                    "course_shortname": staying["shortname"],
                }, now=now)
            for number in range(5):
                cache.record_change(demo_scope, "files", f"left:{number}", {
                    "kind": "new_file", "title": f"left {number}",
                    "course_id": 101, "course_shortname": "ECON101",
                }, now=now + 1)
            cache.commit()
        capsys.readouterr()

        main(["--demo", "changes", "--since", "1d"])

        assert (
            f"{already + 5} more from courses you are no longer enrolled in "
            "(ECON101)"
        ) in capsys.readouterr().err


def _break_fts_format(index_path):
    """Give the index's full-text tables a format this SQLite does not know.

    See tests/test_index_format.py for why this is the error an older
    SQLite raises for an index a newer one wrote.
    """
    conn = sqlite3.connect(index_path)
    conn.execute("UPDATE pages_config SET v = 99 WHERE k = 'version'")
    conn.commit()
    conn.close()


def test_a_sync_says_the_index_needs_rebuilding_without_naming_it(
    cache_path, index_path,
):
    client = _Client()
    build_text_index(client, index_path=index_path, now=T0)
    _break_fts_format(index_path)
    client.leave(202)
    result = _sync(client, cache_path, T0 + DAY, index_path=index_path)
    assert result["outcome"] == "success"
    warning = next(w for w in result["warnings"] if "search index" in w)
    assert "worsaga purge --index --yes" in warning
    assert str(index_path) not in warning
    assert "/" not in warning and "\\" not in warning
