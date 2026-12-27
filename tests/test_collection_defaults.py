"""Third-party-data collection defaults: what a sync gathers, and what it keeps.

Four invariants live here:

- an unattended run does not collect forums, a foreground one does, and
  ``--categories`` overrides both;
- nor does it collect files every time, unless they were named;
- a category nobody selected is not a category that failed — no change
  events, no tombstones, no effect on the outcome;
- instructor feedback text does not reach the cache unless it was asked
  for, and swapping the fingerprint to a hash does not make every
  existing grade look changed on the first run after the upgrade.
"""

import contextlib
import json
import sqlite3
import sys
import time
from collections import Counter

import pytest

from worsaga import notices
from worsaga.cache import CacheStore, read_category_synced_at
from worsaga.config import load_feedback_key
from worsaga.grademeta import GRADE_FINGERPRINT_VERSION, fingerprint_version
from worsaga.principal import scope_key
from worsaga.sync import (
    SYNC_CATEGORIES,
    UNATTENDED_PERIODS,
    UNATTENDED_SYNC_CATEGORIES,
    feedback_hash,
    parse_sync_categories,
    resolve_store_feedback,
    resolve_sync_categories,
    run_sync,
    sync_outcome,
    unattended_periods,
)

NOW = int(time.time())
FUTURE = NOW + 5 * 86400
RECENT = NOW - 2 * 86400

SITE = "https://moodle.example.edu"
USERID = 7

#: Every cached row is keyed by the account that collected it, so a
#: test reading the store directly names that account's scope. A bare
#: SITE is the quarantined legacy key and matches nothing.
SCOPE = scope_key(SITE, USERID)

#: How a grade fingerprint of the current shape starts.
CURRENT = f"v{GRADE_FINGERPRINT_VERSION}:"


class _FakeClient:
    """A client covering every category, with recorded per-category calls."""

    base_url = SITE
    is_demo = True  # keeps run_sync off the lock file and the state dir

    def __init__(self, *, feedback="Good structure, tighten the conclusion."):
        self.feedback = feedback
        # Mutable so a test can re-mark the item between two syncs.
        self.grade_display = "70.00"
        self.calls: list[str] = []
        self.courses = [
            {"id": 101, "shortname": "ECON101", "fullname": "Economics"},
        ]

    def get_courses(self):
        self.calls.append("courses")
        return self.courses

    def enrolled_course_ids(self):
        return frozenset({101})

    @property
    def verified_userid(self):
        return 7

    def get_assignments_by_courses(self, course_ids):
        self.calls.append("assignments")
        return {"courses": [{"id": 101, "shortname": "ECON101", "assignments": [
            {"id": 1, "name": "Problem Set 1", "duedate": FUTURE},
        ]}]}

    def get_quizzes(self, course_ids=None):
        self.calls.append("quizzes")
        return {"quizzes": []}

    def get_course_contents(self, course_id):
        self.calls.append("contents")
        return [{"id": 11, "section": 1, "name": "Week 1", "modules": [
            {"id": 10, "name": "Week 1 slides", "modname": "resource",
             "contents": [{
                 "type": "file", "filename": "week1.pdf", "filepath": "/",
                 "fileurl": f"{SITE}/webservice/pluginfile.php/10/week1.pdf",
                 "filesize": 100, "mimetype": "application/pdf",
                 "timemodified": RECENT,
             }]},
        ]}]

    def get_user_grade_items(self, course_id):
        self.calls.append("grades")
        return {"usergrades": [{"gradeitems": [
            {"id": 9, "itemname": "Problem Set 1",
             "gradeformatted": self.grade_display,
             "percentageformatted": "70.00 %", "grademin": 0, "grademax": 100,
             "feedback": self.feedback},
        ]}]}

    def get_forums_by_courses(self, course_ids):
        self.calls.append("forums")
        return {"forums": [
            {"id": 6, "course": 101, "name": "Announcements", "type": "news"},
        ]}

    def _get_forum_discussions(self, forum_id):
        self.calls.append("discussions")
        return {"discussions": [
            {"discussion": 301, "name": "Welcome", "userfullname": "Dr Fake",
             "created": RECENT, "timemodified": RECENT},
        ]}


@pytest.fixture
def cache_path(tmp_path):
    return tmp_path / "cache.db"


def _sync(client, cache_path, **kwargs):
    return run_sync(client, cache_path=cache_path, **kwargs)


# ── The selector ──────────────────────────────────────────────────


class TestParseSyncCategories:
    def test_accepts_a_comma_separated_list_in_canonical_order(self):
        assert parse_sync_categories("grades,deadlines") == (
            "deadlines", "grades",
        )

    def test_accepts_a_sequence(self):
        assert parse_sync_categories(["forums"]) == ("forums",)

    def test_is_case_insensitive_and_deduplicates(self):
        assert parse_sync_categories("GRADES, grades ,Grades") == ("grades",)

    def test_all_means_every_category(self):
        assert parse_sync_categories("all") == SYNC_CATEGORIES

    def test_unknown_name_names_the_valid_ones(self):
        with pytest.raises(ValueError) as excinfo:
            parse_sync_categories("forum")
        message = str(excinfo.value)
        assert "forum" in message
        for name in SYNC_CATEGORIES:
            assert name in message

    def test_empty_selection_is_refused(self):
        with pytest.raises(ValueError):
            parse_sync_categories("  ,  ")


class TestResolveSyncCategories:
    def test_foreground_default_is_every_category(self):
        assert resolve_sync_categories() == SYNC_CATEGORIES

    def test_unattended_default_leaves_forums_alone(self):
        resolved = resolve_sync_categories(unattended=True)
        assert resolved == UNATTENDED_SYNC_CATEGORIES
        assert "forums" not in resolved

    def test_environment_sets_a_persistent_default(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_SYNC_CATEGORIES", "grades")
        assert resolve_sync_categories() == ("grades",)
        assert resolve_sync_categories(unattended=True) == ("grades",)

    def test_explicit_argument_beats_the_environment(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_SYNC_CATEGORIES", "grades")
        assert resolve_sync_categories("forums") == ("forums",)

    def test_a_bad_environment_value_is_loud(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_SYNC_CATEGORIES", "everything")
        with pytest.raises(ValueError):
            resolve_sync_categories()


class TestResolveStoreFeedback:
    def test_off_by_default(self):
        assert resolve_store_feedback() is False

    def test_environment_opt_in(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_SYNC_STORE_FEEDBACK", "1")
        assert resolve_store_feedback() is True

    def test_explicit_argument_wins(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_SYNC_STORE_FEEDBACK", "1")
        assert resolve_store_feedback(False) is False

    def test_a_non_truthy_value_stays_off(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_SYNC_STORE_FEEDBACK", "maybe")
        assert resolve_store_feedback() is False


# ── What a run actually collects ──────────────────────────────────


class TestUnattendedCollection:
    def test_unattended_run_makes_no_forum_request(self, cache_path):
        client = _FakeClient()
        result = _sync(client, cache_path, unattended=True)
        assert "forums" not in client.calls
        assert "discussions" not in client.calls
        assert result["selected_categories"] == list(
            UNATTENDED_SYNC_CATEGORIES
        )

    def test_foreground_run_still_collects_forums(self, cache_path):
        client = _FakeClient()
        result = _sync(client, cache_path)
        assert "forums" in client.calls
        assert result["categories"]["forums"]["synced"] is True

    def test_explicit_categories_opt_forums_back_in(self, cache_path):
        client = _FakeClient()
        result = _sync(
            client, cache_path, unattended=True, categories="forums,grades",
        )
        assert "forums" in client.calls
        assert result["selected_categories"] == ["grades", "forums"]
        assert result["categories"]["deadlines"]["selected"] is False

    def test_unknown_category_refuses_before_any_request(self, cache_path):
        client = _FakeClient()
        with pytest.raises(ValueError):
            _sync(client, cache_path, categories="forum")
        assert client.calls == []


class TestFilesAreNotCollectedEveryTime:
    """A course's files take a request of their own, every time."""

    PERIOD = UNATTENDED_PERIODS["files"]

    def _files_read(self, client):
        """Whether the last run asked for a course's files. Forgets the run."""
        asked = "contents" in client.calls
        client.calls.clear()
        return asked

    def _with_another_file(self, client):
        """What the course holds once somebody has added a file to it."""
        [section] = type(client).get_course_contents(client, 101)
        client.calls.clear()
        [first] = section["modules"]
        [entry] = first["contents"]
        added = {**first, "id": 20, "name": "Week 2 slides", "contents": [{
            **entry, "filename": "week2.pdf",
            "fileurl": f"{SITE}/webservice/pluginfile.php/20/week2.pdf",
        }]}

        def contents(course_id):
            client.calls.append("contents")
            return [{**section, "modules": [first, added]}]

        client.get_course_contents = contents

    def test_a_run_soon_after_leaves_them_and_says_until_when(self, cache_path):
        client = _FakeClient()
        _sync(client, cache_path, unattended=True, now=NOW)
        assert self._files_read(client)
        with CacheStore(cache_path) as cache:
            before = cache.get_items(SCOPE, "files")

        later = _sync(client, cache_path, unattended=True, now=NOW + 1800)

        assert not self._files_read(client)
        files = later["categories"]["files"]
        assert (files["selected"], files["synced"]) == (False, False)
        assert files["waits_until"] == NOW + self.PERIOD - 300
        assert later["selected_categories"] == ["deadlines", "grades"]
        assert later["outcome"] == "success"
        assert later["changes"] == [] and later["warnings"] == []
        with CacheStore(cache_path) as cache:
            assert cache.get_items(SCOPE, "files") == before
            state = cache.get_category_state(SCOPE, "files")
        assert state["last_synced_at"] == NOW

    @pytest.mark.parametrize(("after", "collected"), [
        # A scheduler's run a few minutes early is the one that was due.
        (UNATTENDED_PERIODS["files"] - 301, False),
        (UNATTENDED_PERIODS["files"] - 300, True),
        (UNATTENDED_PERIODS["files"], True),
        # A clock put back since: how long ago it was cannot be told.
        (-60, True),
    ])
    def test_when_they_are_due_again(self, cache_path, after, collected):
        client = _FakeClient()
        _sync(client, cache_path, unattended=True, now=NOW)
        self._files_read(client)
        result = _sync(client, cache_path, unattended=True, now=NOW + after)
        assert self._files_read(client) is collected
        files = result["categories"]["files"]
        assert files["synced"] is collected
        assert ("waits_until" in files) is not collected
        if not collected:
            # From the time it says on, and no earlier.
            for now, due in ((files["waits_until"] - 1, False),
                             (files["waits_until"], True)):
                _sync(client, cache_path, unattended=True, now=now)
                assert self._files_read(client) is due

    def test_what_was_added_meanwhile_is_reported_when_they_are(self, cache_path):
        client = _FakeClient()
        _sync(client, cache_path, unattended=True, now=NOW)
        self._with_another_file(client)
        assert _sync(
            client, cache_path, unattended=True, now=NOW + 1800,
        )["changes"] == []
        due = _sync(client, cache_path, unattended=True, now=NOW + self.PERIOD)
        assert [change["kind"] for change in due["changes"]] == ["new_file"]

    def test_a_foreground_run_always_collects_and_starts_the_wait_again(
        self, cache_path,
    ):
        client = _FakeClient()
        _sync(client, cache_path, unattended=True, now=NOW)
        self._files_read(client)
        _sync(client, cache_path, now=NOW + 3600)
        assert self._files_read(client)
        result = _sync(
            client, cache_path, unattended=True, now=NOW + self.PERIOD,
        )
        assert not self._files_read(client)
        assert result["categories"]["files"]["waits_until"] == (
            NOW + 3600 + self.PERIOD - 300
        )

    def test_named_they_are_collected_every_time(self, cache_path, monkeypatch):
        client = _FakeClient()
        for number in range(3):
            _sync(
                client, cache_path, unattended=True, now=NOW + number * 900,
                categories="files,grades",
            )
            assert self._files_read(client)
        monkeypatch.setenv("WORSAGA_SYNC_CATEGORIES", "deadlines,files,grades")
        assert unattended_periods() == {}
        _sync(client, cache_path, unattended=True, now=NOW + 3600)
        assert self._files_read(client)
        monkeypatch.delenv("WORSAGA_SYNC_CATEGORIES")
        assert unattended_periods() == UNATTENDED_PERIODS

    def test_a_run_that_could_not_read_them_is_not_one_that_did(self, cache_path):
        client = _FakeClient()

        def refuse(course_id):
            client.calls.append("contents")
            raise RuntimeError("not now")

        client.get_course_contents = refuse
        first = _sync(client, cache_path, unattended=True, now=NOW)
        assert first["outcome"] == "partial"
        self._files_read(client)
        del client.get_course_contents
        _sync(client, cache_path, unattended=True, now=NOW + 900)
        assert self._files_read(client)

    def test_another_accounts_do_not_stand_for_this_ones(self, cache_path):
        class Another(_FakeClient):
            verified_userid = USERID + 1

        _sync(_FakeClient(), cache_path, unattended=True, now=NOW)
        other = Another()
        _sync(other, cache_path, unattended=True, now=NOW + 900)
        assert self._files_read(other)

    def test_a_run_that_reached_nothing_waits_for_nothing(self, cache_path):
        client = _FakeClient()
        _sync(client, cache_path, unattended=True, now=NOW)

        def unreachable():
            raise RuntimeError("no route")

        client.get_courses = unreachable
        failed = _sync(client, cache_path, unattended=True, now=NOW + 900)
        assert failed["outcome"] == "failed"
        assert failed["selected_categories"] == list(UNATTENDED_SYNC_CATEGORIES)
        assert "waits_until" not in failed["categories"]["files"]

    def test_a_run_that_could_not_write_says_what_it_left(
        self, cache_path, monkeypatch,
    ):
        """And until when: without that, files it had left for later read
        as files somebody had asked it not to collect."""
        client = _FakeClient()
        _sync(client, cache_path, unattended=True, now=NOW)

        def full(self):
            raise sqlite3.OperationalError("database or disk is full")

        monkeypatch.setattr(CacheStore, "begin_immediate", full)
        failed = _sync(client, cache_path, unattended=True, now=NOW + 900)
        assert failed["outcome"] == "failed"
        files = failed["categories"]["files"]
        assert files["selected"] is False
        assert files["waits_until"] == NOW + self.PERIOD - 300
        assert "waits_until" not in failed["categories"]["grades"]

    @pytest.mark.parametrize("stored", [
        "'bad'", "''", "9e999", "X'00FF'",
        # Text that is not UTF-8: SQLite fails the whole row over it.
        "CAST(X'80' AS TEXT)",
    ])
    def test_a_time_that_cannot_be_read_is_no_time(self, cache_path, stored):
        """In a cache something damaged. They are collected, against the
        baseline there is, and the run ends as any other does."""
        client = _FakeClient()
        _sync(client, cache_path, unattended=True, now=NOW)
        self._files_read(client)
        with contextlib.closing(sqlite3.connect(cache_path)) as conn, conn:
            conn.execute(
                f"UPDATE category_syncs SET last_synced_at = {stored}"
                " WHERE category = 'files'",
            )
        assert read_category_synced_at(
            SITE, "files", cache_path, principal=USERID,
        ) is None
        self._with_another_file(client)
        result = _sync(client, cache_path, unattended=True, now=NOW + 900)
        assert self._files_read(client)
        assert result["outcome"] == "success"
        assert [change["kind"] for change in result["changes"]] == ["new_file"]

    @pytest.mark.parametrize(("options", "cycles", "collected", "says"), [
        # At the start, and with the run two hours on.
        ([], 9, 2, "every 900s, files at most every 2 hours (Ctrl+C"),
        ([], 8, 1, "every 900s, files at most every 2 hours (Ctrl+C"),
        # Every other time, which is then every three hours.
        (["--interval", "90m"], 5, 3, "every 5400s, files at most every 2 hours"),
        (["--interval", "3h"], 3, 3, "every 10800s (Ctrl+C"),
        (["--categories", "files"], 3, 3, "every 900s (Ctrl+C"),
        (["--categories", "grades"], 3, 0, "every 900s (Ctrl+C"),
    ])
    def test_a_watch_collects_them_when_they_are_due_and_says_so(
        self, monkeypatch, capsys, options, cycles, collected, says,
    ):
        from worsaga import cli
        from worsaga.demo import DemoMoodleClient

        asked = Counter()
        contents = DemoMoodleClient.get_course_contents

        def counted(self, course_id):
            asked[course_id] += 1
            return contents(self, course_id)

        monkeypatch.setattr(DemoMoodleClient, "get_course_contents", counted)
        clock = [float(NOW)]
        monkeypatch.setattr("time.time", lambda: clock[0])

        def sleep(seconds):
            clock[0] += seconds

        monkeypatch.setattr("worsaga.watch.time.sleep", sleep)
        cli.main([
            "--demo", "watch", "--cycles", str(cycles), "--no-notify", *options,
        ])
        courses = {course["id"] for course in DemoMoodleClient().get_courses()}
        assert asked == (Counter(dict.fromkeys(courses, collected)) if collected
                         else Counter())
        assert says in capsys.readouterr().err

    def test_the_command_line_says_when_they_are_due(self, capsys):
        from worsaga import cli

        for _ in range(2):
            cli.main(["--demo", "sync", "--unattended"])
        out = capsys.readouterr().out
        assert (
            "left for later: an unattended sync collects these at most every "
            "2 hours, next from "
        ) in out
        cli.main(["--demo", "sync"])
        assert "left for later" not in capsys.readouterr().out

    def test_an_agent_that_asks_for_a_sync_gets_one(self, monkeypatch):
        mcp_server = pytest.importorskip("worsaga.mcp_server")
        from worsaga.demo import DemoMoodleClient

        monkeypatch.setattr(mcp_server, "_get_client", DemoMoodleClient)
        for _ in range(2):
            assert mcp_server.sync_now()["categories"]["files"]["synced"] is True


class TestUnselectedIsNotUnsynced:
    def test_a_full_run_of_selected_categories_is_a_success(self, cache_path):
        result = _sync(
            _FakeClient(), cache_path, unattended=True,
        )
        assert result["outcome"] == "success"

    def test_unselected_categories_are_marked_not_selected(self, cache_path):
        result = _sync(_FakeClient(), cache_path, categories="grades")
        forums = result["categories"]["forums"]
        assert forums["selected"] is False
        assert forums["synced"] is False
        assert forums["items"] == 0

    def test_sync_outcome_ignores_unselected_entries(self):
        categories = {
            "grades": {"synced": True, "selected": True},
            "forums": {"synced": False, "selected": False},
        }
        assert sync_outcome(categories) == "success"

    def test_sync_outcome_still_reads_a_legacy_map(self):
        """A category map without ``selected`` behaves exactly as before."""
        assert sync_outcome({
            "grades": {"synced": True}, "forums": {"synced": False},
        }) == "partial"

    def test_deselecting_a_category_emits_no_change_events(self, cache_path):
        client = _FakeClient()
        _sync(client, cache_path)  # baseline, all four
        second = _sync(client, cache_path, categories="grades")
        assert second["changes"] == []
        assert second["outcome"] == "success"

    def test_deselecting_leaves_the_cached_rows_untouched(self, cache_path):
        client = _FakeClient()
        _sync(client, cache_path)
        with CacheStore(cache_path) as cache:
            before = cache.get_items(SCOPE, "forums")
            state_before = cache.get_category_state(SCOPE, "forums")

        _sync(client, cache_path, categories="grades")

        with CacheStore(cache_path) as cache:
            after = cache.get_items(SCOPE, "forums")
            state_after = cache.get_category_state(SCOPE, "forums")
        assert set(after) == set(before)
        assert state_after["last_synced_at"] == state_before["last_synced_at"]

    def test_reenabling_resumes_from_the_old_baseline(self, cache_path):
        """A category switched off and back on is not re-baselined.

        The whole point of leaving the rows alone: coming back must not
        report every existing discussion as new, and must not silently
        swallow one that really did appear.
        """
        client = _FakeClient()
        _sync(client, cache_path)
        _sync(client, cache_path, categories="grades")
        third = _sync(client, cache_path, categories="forums")
        assert third["categories"]["forums"]["baseline"] is False
        assert third["changes"] == []


# ── Grade feedback minimisation ───────────────────────────────────


def _cached_grades(cache_path):
    with CacheStore(cache_path) as cache:
        return cache.get_items(SCOPE, "grades")


class TestFeedbackMinimisation:
    def test_feedback_text_is_not_stored_by_default(self, cache_path):
        client = _FakeClient(feedback="See me about question 3, please.")
        _sync(client, cache_path)
        for row in _cached_grades(cache_path).values():
            assert "feedback" not in row["payload"]
            assert row["payload"]["feedback_present"] is True
            assert row["payload"]["feedback_hash"] == feedback_hash(
                "See me about question 3, please.", load_feedback_key(),
            )

    def test_the_text_never_appears_anywhere_in_the_cache_file(self, cache_path):
        secret = "You plagiarised the second paragraph."
        _sync(_FakeClient(feedback=secret), cache_path)
        assert secret.encode() not in cache_path.read_bytes()

    def test_opting_in_stores_the_text(self, cache_path):
        client = _FakeClient(feedback="Nicely argued.")
        _sync(client, cache_path, store_feedback=True)
        payloads = [row["payload"] for row in _cached_grades(cache_path).values()]
        assert any(row.get("feedback") == "Nicely argued." for row in payloads)

    def test_absent_feedback_hashes_to_empty(self, cache_path):
        _sync(_FakeClient(feedback=""), cache_path)
        for row in _cached_grades(cache_path).values():
            assert row["payload"]["feedback_present"] is False
            assert row["payload"]["feedback_hash"] == ""

    def test_a_feedback_edit_is_still_detected(self, cache_path):
        client = _FakeClient(feedback="First pass.")
        _sync(client, cache_path)
        client.feedback = "Revised after moderation."
        result = _sync(client, cache_path)
        kinds = [change["kind"] for change in result["changes"]]
        assert "grade_updated" in kinds

    def test_the_change_event_carries_no_feedback_text(self, cache_path):
        client = _FakeClient(feedback="First pass.")
        _sync(client, cache_path)
        client.feedback = "Do not quote me on this."
        result = _sync(client, cache_path)
        rendered = json.dumps(result["changes"])
        assert "Do not quote me" not in rendered
        assert "First pass" not in rendered
        change = result["changes"][0]
        assert "feedback_hash" in change["after"]
        assert change["after"]["feedback_present"] is True
        assert "feedback" not in change["after"]

    def test_opting_in_still_keeps_the_text_out_of_change_events(
        self, cache_path,
    ):
        """The opt-in widens what is *cached*, never what is replayed.

        Change events are the payload an agent reads back through
        ``get_changes``; keeping them uniformly text-free means no
        configuration can turn that surface into a feed of instructor
        comments.
        """
        client = _FakeClient(feedback="First pass.")
        _sync(client, cache_path, store_feedback=True)
        client.feedback = "Second pass, much better."
        result = _sync(client, cache_path, store_feedback=True)
        assert "Second pass" not in json.dumps(result["changes"])

    def test_switching_the_opt_in_on_does_not_look_like_a_change(
        self, cache_path,
    ):
        client = _FakeClient(feedback="Steady work.")
        _sync(client, cache_path)
        result = _sync(client, cache_path, store_feedback=True)
        assert result["changes"] == []


class TestFingerprintMigration:
    """The first sync after upgrading must not report every grade as changed."""

    def _write_legacy_rows(self, cache_path, client, *, fingerprint=None):
        """Seed the cache the way the pre-hash Worsaga would have.

        *fingerprint* overrides the stored value, so the same helper
        covers the shapes that are not legacy at all: a row written by a
        newer Worsaga, a truncated one, an empty one.
        """
        import hashlib

        from worsaga.grades import normalize_grade_items

        records = normalize_grade_items(
            client.get_user_grade_items(101),
            course_id=101, course_shortname="ECON101",
        )
        with CacheStore(cache_path) as cache:
            cache.bind_principal(SCOPE, USERID)
            for record in records:
                legacy_fields = (
                    "grade_display", "percentage", "status", "feedback",
                )
                data = {f: record.get(f) for f in legacy_fields}
                digest = hashlib.sha256(
                    json.dumps(data, sort_keys=True, default=str).encode()
                ).hexdigest()
                key = f"{record['course_id']}:{record['item_id']}"
                cache.upsert_item(
                    SCOPE, "grades", key,
                    digest if fingerprint is None else fingerprint,
                    record, now=NOW - 3600,
                )
            cache.set_category_state(
                SCOPE, "grades", now=NOW - 3600, coverage=[101],
            )
            cache.commit()

    def test_upgrading_reports_no_grade_changes(self, cache_path):
        client = _FakeClient(feedback="Well structured.")
        self._write_legacy_rows(cache_path, client)

        result = _sync(client, cache_path, categories="grades")

        stats = result["categories"]["grades"]
        assert result["changes"] == []
        assert stats["updated"] == 0
        assert stats["new"] == 0
        assert stats["migrated"] == 1
        assert stats["baseline"] is False

    def test_the_run_after_the_migration_detects_changes_normally(
        self, cache_path,
    ):
        client = _FakeClient(feedback="Well structured.")
        self._write_legacy_rows(cache_path, client)
        _sync(client, cache_path, categories="grades")

        client.feedback = "Rewritten after the resit."
        result = _sync(client, cache_path, categories="grades")
        assert [c["kind"] for c in result["changes"]] == ["grade_updated"]

    def test_migration_rewrites_the_stored_fingerprint(self, cache_path):
        client = _FakeClient()
        self._write_legacy_rows(cache_path, client)
        _sync(client, cache_path, categories="grades")
        for row in _cached_grades(cache_path).values():
            assert row["fingerprint"].startswith(CURRENT)

    def test_untouched_categories_keep_their_bare_fingerprints(self, cache_path):
        """Only grades changed shape; the others must not be re-tagged."""
        _sync(_FakeClient(), cache_path)
        with CacheStore(cache_path) as cache:
            rows = cache.get_items(SCOPE, "deadlines")
        assert rows
        for row in rows.values():
            assert not row["fingerprint"].startswith("v")

    def test_a_real_change_during_migration_is_still_reported(self, cache_path):
        """Migrating and changing are not alternatives.

        The dangerous version of this fix adopts every non-current
        fingerprint silently, which loses a grade that genuinely moved on
        the very run the user upgraded.
        """
        client = _FakeClient(feedback="Well structured.")
        self._write_legacy_rows(cache_path, client)

        # Moodle re-marks the item between the two runs.
        client.grade_display = "88.00"
        result = _sync(client, cache_path, categories="grades")

        stats = result["categories"]["grades"]
        assert [c["kind"] for c in result["changes"]] == ["grade_updated"]
        assert stats["migrated"] == 1
        assert stats["updated"] == 1
        change = result["changes"][0]
        assert change["before"]["grade_display"] == "70.00"
        assert change["after"]["grade_display"] == "88.00"

    def test_a_feedback_only_edit_during_migration_stays_silent(
        self, cache_path,
    ):
        """The one thing migration cannot judge is the field that moved.

        The old row holds the text and the new one holds a hash; they are
        not comparable, so a feedback-only edit on the migrating run is
        adopted rather than guessed at. It is caught on the next run.
        """
        client = _FakeClient(feedback="First pass.")
        self._write_legacy_rows(cache_path, client)
        client.feedback = "Rewritten entirely."

        first = _sync(client, cache_path, categories="grades")
        assert first["changes"] == []
        assert first["categories"]["grades"]["migrated"] == 1

        client.feedback = "Rewritten again."
        second = _sync(client, cache_path, categories="grades")
        assert [c["kind"] for c in second["changes"]] == ["grade_updated"]

    @pytest.mark.parametrize(
        "stored",
        ["", f"v{GRADE_FINGERPRINT_VERSION + 1}:deadbeef", "not-a-digest",
         "abc123", "V2:" + "0" * 64, CURRENT, CURRENT + "deadbeef",
         CURRENT + "A" * 64, f"v{GRADE_FINGERPRINT_VERSION + 1}:" + "a" * 64],
        ids=["empty", "newer-version", "corrupt", "truncated", "wrong-case",
             "tagged-empty", "tagged-truncated", "tagged-uppercase",
             "tagged-newer"],
    )
    def test_an_unrecognised_fingerprint_is_adopted_without_events(
        self, cache_path, stored,
    ):
        """Anything this build cannot reason about is adopted, never diffed.

        A row written by a *newer* Worsaga is the realistic case: the user
        downgraded, or two versions share a cache. Guessing would mean
        either a change storm or a fabricated diff.
        """
        client = _FakeClient()
        self._write_legacy_rows(cache_path, client, fingerprint=stored)
        # Change the grade too: an unknown shape must stay silent even
        # when the payload really did move, because nothing about the
        # stored fingerprint can be trusted to say so.
        client.grade_display = "99.00"

        result = _sync(client, cache_path, categories="grades")

        assert result["changes"] == []
        assert result["categories"]["grades"]["migrated"] == 1
        assert result["categories"]["grades"]["updated"] == 0

    def test_the_current_shape_must_be_a_whole_tagged_digest(self):
        """A ``v2:`` prefix alone used to be enough to call a row current.

        It made a corrupt or truncated value comparable to a real digest,
        which it can never equal — so the row was reported as a grade
        change nobody had made. Both recognised shapes are matched in
        full, and anything else is adopted quietly.
        """
        from worsaga.sync import _CATEGORIES

        spec = _CATEGORIES["grades"]
        newer = f"v{GRADE_FINGERPRINT_VERSION + 1}:"
        assert spec.fingerprint_state(CURRENT + "a" * 64) == "current"
        assert spec.fingerprint_state(CURRENT) == "unknown"
        assert spec.fingerprint_state(CURRENT + "deadbeef") == "unknown"
        assert spec.fingerprint_state(CURRENT + "A" * 64) == "unknown"
        assert spec.fingerprint_state(CURRENT + "a" * 65) == "unknown"
        assert spec.fingerprint_state(newer + "a" * 64) == "unknown"
        assert spec.fingerprint_state("a" * 64) == "legacy"

    def test_an_older_shape_is_legacy_only_when_whole(self):
        """The classifier, directly: a bare digest, or an older tag on one.

        A ``v2:`` row is one whose plain digest the cache could not key
        when it was opened; it is judged like any older row, never
        compared as if it were current and never guessed at when broken.
        """
        from worsaga.sync import _CATEGORIES

        spec = _CATEGORIES["grades"]
        assert spec.fingerprint_state(CURRENT + "a" * 64) == "current"
        assert spec.fingerprint_state("v2:" + "a" * 64) == "legacy"
        assert spec.fingerprint_state("v2:" + "a" * 63) == "unknown"
        assert spec.fingerprint_state("a" * 64) == "legacy"
        assert spec.fingerprint_state("a" * 63) == "unknown"
        assert spec.fingerprint_state("a" * 65) == "unknown"
        assert spec.fingerprint_state("A" * 64) == "unknown"
        assert spec.fingerprint_state("") == "unknown"
        assert spec.fingerprint_state(None) == "unknown"

    def test_a_v1_category_treats_every_stored_value_as_current(self):
        """Categories that never changed shape must not migrate anything."""
        from worsaga.sync import _CATEGORIES

        for name in ("deadlines", "forums"):
            spec = _CATEGORIES[name]
            assert spec.fingerprint_state("anything at all") == "current"


# ── Scrubbing feedback out of a cache that already has it ─────────


class TestStoredFeedbackScrub:
    """An existing cache is scrubbed on first open, not left as it was.

    Minimising what a *new* sync writes does nothing about the text
    already on disk: a grade row for an item that never appears in
    another snapshot is never rewritten, and every recorded change event
    keeps the before/after feedback it was recorded with — which
    ``worsaga changes`` replays for as long as the cache exists.
    """

    OLD_TEXT = "Your third paragraph is lifted from the set reading."
    EVENT_BEFORE = "Marked provisionally, pending moderation."
    EVENT_AFTER = "Confirmed after moderation - do not quote me."
    #: Marks residue an older Worsaga's deletes left in the file's free
    #: pages, which only the rebuild removes.
    SPILLED = "Left in the free pages until the rebuild runs."

    @pytest.fixture(autouse=True)
    def _a_feedback_key_exists(self):
        """As it does once any sync has run: only a sync makes one.

        An open is a read and never makes a key, so without one the
        digests the scrub writes would wait, unkeyed, for the next sync.
        """
        load_feedback_key()

    def _write_old_shape(
        self, cache_path, client, *, extra_rows=(), stored_feedback=None,
        markers=(),
    ):
        """Seed a cache exactly as a Worsaga that stored feedback left it.

        Written with raw SQLite on purpose: going through
        :class:`CacheStore` would run the scrub on the way in and there
        would be nothing left to migrate.

        *stored_feedback* replaces the text in the stored payload while
        the fingerprint is still computed from the live text, which is
        exactly what the old pipeline produced for a row the storage
        sanitizer edited on its way in. *markers* seeds ``meta`` rows, for
        the tests about what a marker value means.
        """
        import hashlib
        import sqlite3

        from worsaga.cache import _SCHEMA
        from worsaga.grades import normalize_grade_items

        records = normalize_grade_items(
            client.get_user_grade_items(101),
            course_id=101, course_shortname="ECON101",
        )
        conn = sqlite3.connect(cache_path, isolation_level=None)
        try:
            conn.executescript(_SCHEMA)
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                ("schema_version", "1"),
            )
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                (f"principal_userid:{SITE}", "7"),
            )
            for key, value in markers:
                # OR REPLACE so a test can override a marker the seed
                # already wrote, ``schema_version`` included.
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (key, value),
                )
            for record in records:
                old_fields = (
                    "grade_display", "percentage", "status", "feedback",
                )
                data = {field: record.get(field) for field in old_fields}
                digest = hashlib.sha256(
                    json.dumps(data, sort_keys=True, default=str).encode()
                ).hexdigest()
                stored = dict(record)
                if stored_feedback is not None:
                    stored["feedback"] = stored_feedback
                self._insert_item(
                    conn, "grades",
                    f"{record['course_id']}:{record['item_id']}",
                    digest, json.dumps(stored, sort_keys=True, default=str),
                )
            for category, item_key, fingerprint, payload in extra_rows:
                self._insert_item(
                    conn, category, item_key, fingerprint, payload,
                )
            conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES (?, ?, ?, ?, ?, ?)",
                (SITE, "grades", "101:9", "grade_updated", json.dumps({
                    "kind": "grade_updated",
                    "course_id": 101,
                    "course_shortname": "ECON101",
                    "title": "Problem Set 1",
                    "before": {"grade_display": "62.00", "percentage": "62.00 %",
                               "status": "graded", "feedback": self.EVENT_BEFORE},
                    "after": {"grade_display": "70.00", "percentage": "70.00 %",
                              "status": "graded", "feedback": self.EVENT_AFTER},
                    "detected_at": NOW - 3600,
                }, sort_keys=True), NOW - 3600),
            )
            conn.execute(
                "INSERT INTO category_syncs (site, category, last_synced_at,"
                " scope) VALUES (?, ?, ?, ?)",
                (SITE, "grades", NOW - 3600, json.dumps([101])),
            )
        finally:
            conn.close()

    def _insert_item(self, conn, category, item_key, fingerprint, payload):
        conn.execute(
            "INSERT INTO items (site, category, item_key, fingerprint,"
            " payload, first_seen_at, last_seen_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (SITE, category, item_key, fingerprint, payload,
             NOW - 3600, NOW - 3600, NOW - 3600),
        )

    def _plant_deleted_residue(self, cache_path):
        """Leave ``SPILLED`` in the file's free pages, then prove it is there.

        An insert-then-delete with ``secure_delete`` explicitly off is
        what a cache touched by an older Worsaga holds: freed pages that
        still carry the words. Explicit, because the pragma's default is
        a build choice — Debian and Ubuntu compile SQLite with it on and
        zero the record at delete time — and these tests must not depend
        on either default.
        """
        import sqlite3

        conn = sqlite3.connect(cache_path, isolation_level=None)
        try:
            conn.execute("PRAGMA secure_delete = OFF")
            self._insert_item(
                conn, "grades", "101:residue", "d" * 64,
                (self.SPILLED + " ") * 400,
            )
            conn.execute(
                "DELETE FROM items WHERE category = 'grades'"
                " AND item_key = '101:residue'"
            )
        finally:
            conn.close()
        assert self.SPILLED.encode() in cache_path.read_bytes()

    def _raw_rows(self, cache_path, category="grades"):
        import sqlite3

        conn = sqlite3.connect(cache_path)
        try:
            return conn.execute(
                "SELECT item_key, fingerprint, payload FROM items"
                " WHERE category = ?", (category,),
            ).fetchall()
        finally:
            conn.close()

    def test_the_text_is_gone_from_the_items_table(self, cache_path):
        client = _FakeClient(feedback=self.OLD_TEXT)
        self._write_old_shape(cache_path, client)

        with CacheStore(cache_path) as cache:
            rows = cache.get_items(SCOPE, "grades")

        assert rows
        for row in rows.values():
            assert "feedback" not in row["payload"]
            assert row["payload"]["feedback_present"] is True
            assert row["payload"]["feedback_hash"] == feedback_hash(
                self.OLD_TEXT, load_feedback_key(),
            )
            assert row["fingerprint"].startswith(CURRENT)

    def test_the_text_is_gone_from_the_change_history(self, cache_path):
        self._write_old_shape(cache_path, _FakeClient(feedback=self.OLD_TEXT))

        with CacheStore(cache_path) as cache:
            events = cache.get_changes(SCOPE, since_ts=0)

        rendered = json.dumps(events)
        assert self.EVENT_BEFORE not in rendered
        assert self.EVENT_AFTER not in rendered
        assert events[0]["after"]["feedback_present"] is True
        assert events[0]["after"]["feedback_hash"] == feedback_hash(
            self.EVENT_AFTER, load_feedback_key(),
        )
        assert "feedback" not in events[0]["before"]

    def test_the_words_are_gone_from_the_file_itself(self, cache_path):
        """Rewriting the rows is not enough on its own.

        SQLite leaves the old, longer record in the free space of its
        page, so without the rebuild that follows the scrub the words are
        still in the file for anything that reads it as bytes.
        """
        self._write_old_shape(cache_path, _FakeClient(feedback=self.OLD_TEXT))
        assert self.OLD_TEXT.encode() in cache_path.read_bytes()

        with CacheStore(cache_path):
            pass

        raw = cache_path.read_bytes()
        assert self.OLD_TEXT.encode() not in raw
        assert self.EVENT_AFTER.encode() not in raw

    def test_the_replayed_feed_carries_no_feedback_text(self, cache_path):
        from worsaga.sync import get_recent_changes

        self._write_old_shape(cache_path, _FakeClient(feedback=self.OLD_TEXT))
        events = get_recent_changes(SITE, cache_path=cache_path, since_days=30)
        assert events
        assert self.EVENT_AFTER not in json.dumps(events)

    def test_the_replay_drops_a_feedback_field_the_scrub_never_saw(
        self, cache_path,
    ):
        """Belt over the migration's braces, at the surface agents read.

        A detail that somehow still carries the field — written by a
        newer Worsaga, restored from a backup, edited by hand — must not
        reach a caller with the words in it.
        """
        import sqlite3

        from worsaga.sync import get_recent_changes

        self._write_old_shape(cache_path, _FakeClient(feedback=self.OLD_TEXT))
        with CacheStore(cache_path):
            pass  # migrate first, so only the replay guard can catch this

        conn = sqlite3.connect(cache_path, isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES (?, ?, ?, ?, ?, ?)",
                (SITE, "grades", "101:99", "grade_updated", json.dumps({
                    "kind": "grade_updated", "title": "Problem Set 2",
                    "before": {"grade_display": "60.00", "feedback": "planted"},
                    "after": {"grade_display": "70.00",
                              "feedback": "planted after the scrub"},
                    "detected_at": NOW,
                }), NOW),
            )
        finally:
            conn.close()

        events = get_recent_changes(SITE, cache_path=cache_path, since_days=30)
        rendered = json.dumps(events)
        assert "planted" not in rendered
        assert all("feedback" not in (e.get("after") or {}) for e in events)

    def test_a_feedback_only_edit_across_the_upgrade_is_caught_at_once(
        self, cache_path,
    ):
        """Re-fingerprinting is what makes the first sync a real comparison.

        The old row is rewritten into the current shape, so the next sync
        compares like with like instead of adopting a shape it cannot
        read — and an edit made between the two is reported then, not a
        sync later.
        """
        client = _FakeClient(feedback="Marked before the upgrade.")
        self._write_old_shape(cache_path, client)
        client.feedback = "Rewritten after the upgrade."

        result = _sync(client, cache_path, categories="grades")

        assert [c["kind"] for c in result["changes"]] == ["grade_updated"]
        assert result["categories"]["grades"]["migrated"] == 0
        assert result["categories"]["grades"]["updated"] == 1
        assert "Rewritten after" not in json.dumps(result["changes"])

    def test_an_unchanged_gradebook_reports_nothing_after_the_upgrade(
        self, cache_path,
    ):
        client = _FakeClient(feedback=self.OLD_TEXT)
        self._write_old_shape(cache_path, client)

        result = _sync(client, cache_path, categories="grades")

        assert result["changes"] == []
        assert result["categories"]["grades"]["migrated"] == 0
        assert result["categories"]["grades"]["updated"] == 0

    def test_opening_twice_scrubs_once(self, cache_path):
        """The marker is the point: a scrubbed cache is not scrubbed again."""
        self._write_old_shape(cache_path, _FakeClient(feedback=self.OLD_TEXT))
        with CacheStore(cache_path):
            pass

        # A row planted *after* the migration ran survives untouched,
        # which is only true if the second open did not repeat it.
        import sqlite3

        conn = sqlite3.connect(cache_path, isolation_level=None)
        try:
            self._insert_item(
                conn, "grades", "101:planted", "a" * 64,
                json.dumps({"feedback": "planted after the upgrade"}),
            )
        finally:
            conn.close()

        with CacheStore(cache_path):
            pass

        planted = dict(
            (key, (fingerprint, payload))
            for key, fingerprint, payload in self._raw_rows(cache_path)
        )["101:planted"]
        assert planted[0] == "a" * 64
        assert "planted after the upgrade" in planted[1]

    def test_the_opt_in_gets_the_text_back_without_a_change_storm(
        self, cache_path,
    ):
        """Someone who asked for the text keeps it — from the next sync on.

        The scrub is unconditional, because it is about what is already on
        disk rather than about what this run wants. ``--store-feedback``
        re-populates it on the next sync, and because the fingerprint
        covers the hash rather than the words, nothing looks changed.
        """
        client = _FakeClient(feedback="Steady work.")
        self._write_old_shape(cache_path, client)
        with CacheStore(cache_path):
            pass

        result = _sync(
            client, cache_path, categories="grades", store_feedback=True,
        )

        assert result["changes"] == []
        payloads = [row["payload"] for row in _cached_grades(cache_path).values()]
        assert any(row.get("feedback") == "Steady work." for row in payloads)

    def test_a_malformed_row_is_deleted_not_left_behind(self, cache_path):
        """Revision 2's whole point: the unreadable row goes.

        Revision 1 skipped it and still recorded itself as finished, on
        the reasoning that the next sync would overwrite it. For a grade
        row whose course the user has left there is no next sync, so the
        instructor's words stayed in the file for good — and a payload
        that fails to *parse* is still a payload full of text. Deleting it
        costs nothing: no query can return a row it cannot decode.
        """
        self._write_old_shape(
            cache_path, _FakeClient(feedback=self.OLD_TEXT),
            extra_rows=[(
                "grades", "101:broken", "a" * 64,
                '{not json: "' + self.OLD_TEXT + '"',
            )],
        )
        assert self.OLD_TEXT.encode() in cache_path.read_bytes()

        with CacheStore(cache_path):
            pass

        rows = dict(
            (key, (fingerprint, payload))
            for key, fingerprint, payload in self._raw_rows(cache_path)
        )
        # Everything around it was scrubbed in place, as before.
        assert self.OLD_TEXT not in rows["101:9"][1]
        assert rows["101:9"][0].startswith(CURRENT)
        # And the row that could not be scrubbed is gone, words with it.
        assert "101:broken" not in rows
        assert self.OLD_TEXT.encode() not in cache_path.read_bytes()

    @pytest.mark.parametrize("payload", [
        '[{"item_id": 9}]',      # a list
        '"just a string"',       # a string
        "42",                    # a number
        "null",                  # a JSON null, which decodes to None
    ], ids=["list", "string", "number", "null"])
    def test_a_readable_row_of_an_unfamiliar_shape_is_kept(
        self, cache_path, payload,
    ):
        """"Unreadable" has to mean unreadable, not unfamiliar.

        None of these can carry a ``feedback`` key, so there is nothing
        here for the scrub to remove and no privacy argument for removing
        it — and a shape this build does not recognise is as likely to be
        a later Worsaga's as it is to be corruption. Deleting them was
        destroying readable rows to tidy up a format disagreement.

        ``null`` is the one that shows why the decoder needs a sentinel:
        it parses perfectly and decodes to ``None``, which is also what a
        failed parse used to return.
        """
        self._write_old_shape(
            cache_path, _FakeClient(feedback=self.OLD_TEXT),
            extra_rows=[("grades", "101:odd", "a" * 64, payload)],
        )

        with CacheStore(cache_path):
            pass

        rows = dict(
            (key, (fingerprint, stored))
            for key, fingerprint, stored in self._raw_rows(cache_path)
        )
        assert rows["101:odd"] == ("a" * 64, payload)
        # The ordinary row beside it was still scrubbed.
        assert self.OLD_TEXT not in rows["101:9"][1]

    def test_an_unfamiliar_change_detail_is_kept(self, cache_path):
        import sqlite3

        self._write_old_shape(cache_path, _FakeClient(feedback=self.OLD_TEXT))
        conn = sqlite3.connect(cache_path, isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES (?, 'grades', '101:odd',"
                " 'grade_updated', ?, ?)",
                (SITE, '["a future shape"]', NOW - 3600),
            )
        finally:
            conn.close()

        with CacheStore(cache_path):
            pass

        conn = sqlite3.connect(cache_path)
        try:
            kept = dict(conn.execute(
                "SELECT item_key, detail FROM changes"
            ).fetchall())
        finally:
            conn.close()
        assert kept["101:odd"] == '["a future shape"]'

    def test_a_newer_schema_version_stops_the_destructive_pass(
        self, cache_path,
    ):
        """A forward-compatibility guard, not a special case for one format.

        Every rewrite this migration performs assumes the rows mean what
        this build thinks they mean. Against a store a later Worsaga
        wrote, that is exactly the assumption that is missing.
        """
        self._write_old_shape(
            cache_path, _FakeClient(feedback=self.OLD_TEXT),
            extra_rows=[(
                "grades", "101:broken", "a" * 64, "{not json at all",
            )],
            markers=[("schema_version", "99")],
        )
        before = sorted(key for key, _, _ in self._raw_rows(cache_path))

        with CacheStore(cache_path):
            pass

        assert sorted(key for key, _, _ in self._raw_rows(cache_path)) == before
        assert self._markers(cache_path) == (None, None)
        # Even the readable feedback is left alone: this build does not
        # rewrite payloads whose shape it cannot vouch for.
        assert self.OLD_TEXT.encode() in cache_path.read_bytes()

    def test_a_well_formed_row_is_scrubbed_in_place_never_deleted(
        self, cache_path,
    ):
        """Deletion is for rows that cannot be read, and only those.

        The counterweight to the test above: a readable row keeps its
        identity, its timestamps, and its place in the diff — it just
        loses the words.
        """
        self._write_old_shape(cache_path, _FakeClient(feedback=self.OLD_TEXT))
        before = {key for key, _, _ in self._raw_rows(cache_path)}

        with CacheStore(cache_path):
            pass

        assert {key for key, _, _ in self._raw_rows(cache_path)} == before
        with CacheStore(cache_path) as cache:
            rows = cache.get_items(SCOPE, "grades")
        assert rows
        assert all("feedback" not in row["payload"] for row in rows.values())

    def test_a_malformed_change_detail_is_deleted_too(self, cache_path):
        """The change history replays for as long as the cache lives.

        An event whose detail will not decode can never be replayed, so
        it is inert in exactly the way the item row is — and it carries
        the same before/after feedback text.
        """
        import sqlite3

        self._write_old_shape(cache_path, _FakeClient(feedback=self.OLD_TEXT))
        conn = sqlite3.connect(cache_path, isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES (?, ?, ?, ?, ?, ?)",
                (SITE, "grades", "101:broken", "grade_updated",
                 '{"after": {"feedback": "' + self.EVENT_AFTER,
                 NOW - 3600),
            )
        finally:
            conn.close()
        assert self.EVENT_AFTER.encode() in cache_path.read_bytes()

        with CacheStore(cache_path):
            pass

        conn = sqlite3.connect(cache_path)
        try:
            keys = [
                row[0] for row in
                conn.execute("SELECT item_key FROM changes").fetchall()
            ]
        finally:
            conn.close()
        assert "101:broken" not in keys
        assert "101:9" in keys
        assert self.EVENT_AFTER.encode() not in cache_path.read_bytes()

    def test_a_v1_marked_cache_reruns_the_scrub_exactly_once(self, cache_path):
        """The bump is what carries revision 2 to caches revision 1 touched.

        Those caches recorded themselves as scrubbed while still holding
        the rows revision 1 skipped, so nothing short of a rerun reaches
        them — and the rerun must happen once, not on every open forever.
        """
        from worsaga.cache import (
            FEEDBACK_RECLAIM_META_KEY,
            FEEDBACK_SCRUB_META_KEY,
        )

        self._write_old_shape(
            cache_path, _FakeClient(feedback=self.OLD_TEXT),
            extra_rows=[(
                "grades", "101:broken", "a" * 64,
                '{not json: "' + self.OLD_TEXT + '"',
            )],
            markers=[
                (FEEDBACK_SCRUB_META_KEY, "1"),
                (FEEDBACK_RECLAIM_META_KEY, "1"),
            ],
        )

        with CacheStore(cache_path):
            pass

        assert self._markers(cache_path) == ("2", "2")
        assert "101:broken" not in {
            key for key, _, _ in self._raw_rows(cache_path)
        }
        assert self.OLD_TEXT.encode() not in cache_path.read_bytes()

        # Once. A second open finds both markers current and rewrites
        # nothing at all, which the file's own bytes are the proof of.
        settled = cache_path.read_bytes()
        with CacheStore(cache_path):
            pass
        assert cache_path.read_bytes() == settled

    KEPT_TEXT = "Kept on purpose: the user synced with --store-feedback."

    def _kept_as_0_8_2_kept_it(self):
        """A grade row as 0.8.2 wrote it for a sync told to keep the words.

        Its preparation: the text, its presence, and the plain 16-character
        digest of it beside it, under a fingerprint tagged ``v2:`` over the
        digest, never the text. Computed here as 0.8.2 computed it.
        """
        import hashlib

        payload = {
            "course_id": 202, "course_shortname": "CS210", "item_id": 4,
            "item_name": "Lab report", "grade_display": "71.00",
            "percentage": "71.00 %", "status": "graded", "graded": True,
            "feedback": self.KEPT_TEXT, "feedback_present": True,
            "feedback_hash": hashlib.sha256(
                self.KEPT_TEXT.encode("utf-8"),
            ).hexdigest()[:16],
        }
        fields = ("grade_display", "percentage", "status", "feedback_hash")
        digest = hashlib.sha256(json.dumps(
            {field: payload.get(field) for field in fields},
            sort_keys=True, default=str,
        ).encode("utf-8")).hexdigest()
        return (
            "grades", "202:4", f"v2:{digest}",
            json.dumps(payload, sort_keys=True, default=str),
        )

    def test_words_a_0_8_2_sync_was_asked_to_keep_stay(self, cache_path):
        """Revision 2 reruns for the rows revision 1 skipped, not for these.

        After revision 1, 0.8.2 stored feedback only when the user asked
        it to, so a readable row of the digest's shape that carries the
        words is the user's choice. For a course they have left nothing
        would bring the words back. The rest of what the rerun is for
        still happens: an unreadable row goes, and so do the words left
        in rows of the older shape and in recorded events.
        """
        from worsaga.cache import (
            FEEDBACK_RECLAIM_META_KEY,
            FEEDBACK_SCRUB_META_KEY,
        )

        self._write_old_shape(
            cache_path, _FakeClient(feedback=self.OLD_TEXT),
            extra_rows=[
                self._kept_as_0_8_2_kept_it(),
                ("grades", "101:broken", "a" * 64,
                 '{not json: "' + self.OLD_TEXT + '"'),
            ],
            markers=[
                (FEEDBACK_SCRUB_META_KEY, "1"),
                (FEEDBACK_RECLAIM_META_KEY, "1"),
            ],
        )

        with CacheStore(cache_path):
            pass

        rows = {key: (fp, payload) for key, fp, payload in self._raw_rows(cache_path)}
        fingerprint, payload = rows["202:4"]
        assert json.loads(payload)["feedback"] == self.KEPT_TEXT
        # Keyed like any other row once the scrub has landed.
        assert fingerprint_version(fingerprint) == GRADE_FINGERPRINT_VERSION
        assert "101:broken" not in rows
        assert self.OLD_TEXT.encode() not in cache_path.read_bytes()
        assert self.EVENT_AFTER.encode() not in cache_path.read_bytes()
        assert self._markers(cache_path) == ("2", "2")

    def test_the_same_row_in_a_cache_never_scrubbed_loses_its_words(
        self, cache_path,
    ):
        """Guards the guard: nothing says who chose to keep these."""
        self._write_old_shape(
            cache_path, _FakeClient(feedback=self.OLD_TEXT),
            extra_rows=[self._kept_as_0_8_2_kept_it()],
        )

        with CacheStore(cache_path):
            pass

        assert self.KEPT_TEXT.encode() not in cache_path.read_bytes()

    def _markers(self, cache_path):
        import sqlite3

        from worsaga.cache import (
            FEEDBACK_RECLAIM_META_KEY,
            FEEDBACK_SCRUB_META_KEY,
        )

        conn = sqlite3.connect(cache_path)
        try:
            rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        finally:
            conn.close()
        return (
            rows.get(FEEDBACK_SCRUB_META_KEY),
            rows.get(FEEDBACK_RECLAIM_META_KEY),
        )

    def test_a_clean_cache_records_both_phases(self, cache_path):
        """Nothing to scrub means nothing to reclaim, and both are recorded.

        Otherwise a cache that never held any feedback would try to
        rebuild itself on every single open, forever.
        """
        with CacheStore(cache_path):
            pass
        assert self._markers(cache_path) == ("2", "2")

    def test_deletes_are_secure_on_every_build(self, cache_path):
        """The zeroing must not hang on the platform's compile flags.

        Debian and Ubuntu ship SQLite with ``secure_delete`` already on;
        the builds bundled on Windows and macOS usually leave it off. The
        store sets it explicitly, so freed content is zeroed everywhere.
        """
        with CacheStore(cache_path) as store:
            assert store._conn.execute(
                "PRAGMA secure_delete"
            ).fetchone()[0] == 1

    def test_a_scrubbed_cache_records_both_phases(self, cache_path):
        self._write_old_shape(cache_path, _FakeClient(feedback=self.OLD_TEXT))
        with CacheStore(cache_path):
            pass
        assert self._markers(cache_path) == ("2", "2")

    @pytest.mark.parametrize(
        "marker", ["yes", "", "1.0", "v1", "true"],
        ids=["word", "empty", "float", "tagged", "boolean"],
    )
    def test_a_marker_that_is_not_an_integer_reruns_the_scrub(
        self, cache_path, marker,
    ):
        """A marker nobody can read says nothing about what was done.

        Any non-empty value used to suppress the scrub outright, so one
        corrupt byte left the text on disk permanently. Rerunning is safe:
        the scrub is idempotent.
        """
        from worsaga.cache import FEEDBACK_SCRUB_META_KEY

        self._write_old_shape(
            cache_path, _FakeClient(feedback=self.OLD_TEXT),
            markers=[(FEEDBACK_SCRUB_META_KEY, marker)],
        )

        with CacheStore(cache_path):
            pass

        assert self.OLD_TEXT.encode() not in cache_path.read_bytes()
        assert self._markers(cache_path) == ("2", "2")

    def test_a_marker_from_a_newer_worsaga_is_left_alone(self, cache_path):
        """A build that knows more has been here; do not undo its work."""
        from worsaga.cache import FEEDBACK_SCRUB_META_KEY

        self._write_old_shape(
            cache_path, _FakeClient(feedback=self.OLD_TEXT),
            markers=[(FEEDBACK_SCRUB_META_KEY, "99")],
        )

        with CacheStore(cache_path):
            pass

        assert self._markers(cache_path) == ("99", None)
        rows = dict(
            (key, payload) for key, _, payload in self._raw_rows(cache_path)
        )
        assert self.OLD_TEXT in rows["101:9"]

    def test_an_older_marker_reruns_a_corrected_scrub(self, cache_path):
        """Version bump semantics: a later revision reaches old caches."""
        from worsaga.cache import FEEDBACK_SCRUB_META_KEY

        self._write_old_shape(
            cache_path, _FakeClient(feedback=self.OLD_TEXT),
            markers=[(FEEDBACK_SCRUB_META_KEY, "0")],
        )

        with CacheStore(cache_path):
            pass

        assert self._markers(cache_path) == ("2", "2")
        assert self.OLD_TEXT.encode() not in cache_path.read_bytes()

    def test_a_failed_rebuild_is_retried_on_the_next_open(
        self, cache_path, monkeypatch,
    ):
        """The two phases fail separately, so they are recorded separately.

        A single marker written before the rebuild would remember a
        reclaim that never happened, and the words would stay recoverable
        from the file's free space with nothing left to retry them.
        """
        import sqlite3

        self._write_old_shape(cache_path, _FakeClient(feedback=self.OLD_TEXT))
        self._plant_deleted_residue(cache_path)
        real_connect = sqlite3.connect

        class _RefusesToVacuum:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args):
                if sql.strip().upper().startswith("VACUUM"):
                    raise sqlite3.OperationalError("database or disk is full")
                return self._conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._conn, name)

        monkeypatch.setattr(
            sqlite3, "connect",
            lambda *a, **kw: _RefusesToVacuum(real_connect(*a, **kw)),
        )
        with CacheStore(cache_path) as store:
            rows = store.get_items(SCOPE, "grades")
        monkeypatch.undo()

        # Phase one landed: the rows no longer carry the text.
        assert all("feedback" not in row["payload"] for row in rows.values())
        assert self._markers(cache_path) == ("2", None)
        # Phase two did not: the words are still in the file's free space.
        assert self.SPILLED.encode() in cache_path.read_bytes()

        # The next open retries the rebuild alone, and finishes the job.
        with CacheStore(cache_path):
            pass
        assert self._markers(cache_path) == ("2", "2")
        assert self.SPILLED.encode() not in cache_path.read_bytes()

    def test_a_second_opener_does_not_declare_the_rebuild_done(
        self, cache_path, monkeypatch,
    ):
        """The interleaving that made an outstanding rebuild disappear.

        One process scrubs the rows and commits, and its rebuild fails.
        A second process — which looked at the markers *before* that
        commit — then takes the write lock, finds nothing left carrying
        feedback, and used to read that as "a clean cache, nothing to
        reclaim", setting both markers. The words stayed in free space
        with nothing left to retry them. The markers are re-read inside
        the transaction now, so only a transaction that finds no
        phase-one marker at all may claim a clean cache.
        """
        import sqlite3

        self._write_old_shape(cache_path, _FakeClient(feedback=self.OLD_TEXT))
        self._plant_deleted_residue(cache_path)
        real_connect = sqlite3.connect

        class _RefusesToVacuum:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args):
                if sql.strip().upper().startswith("VACUUM"):
                    raise sqlite3.OperationalError("database or disk is full")
                return self._conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._conn, name)

        # Opener A: scrubs, commits phase one, cannot rebuild.
        monkeypatch.setattr(
            sqlite3, "connect",
            lambda *a, **kw: _RefusesToVacuum(real_connect(*a, **kw)),
        )
        with CacheStore(cache_path):
            pass
        monkeypatch.undo()
        assert self._markers(cache_path) == ("2", None)

        # Opener B: sees an already-scrubbed cache with nothing to do, and
        # must not mistake that for a cache that never needed reclaiming.
        # Its own rebuild fails too, so the marker stays outstanding.
        monkeypatch.setattr(
            sqlite3, "connect",
            lambda *a, **kw: _RefusesToVacuum(real_connect(*a, **kw)),
        )
        with CacheStore(cache_path):
            pass
        monkeypatch.undo()
        assert self._markers(cache_path) == ("2", None)
        assert self.SPILLED.encode() in cache_path.read_bytes()

        # A third open, with a working rebuild, finishes the job.
        with CacheStore(cache_path):
            pass
        assert self._markers(cache_path) == ("2", "2")
        assert self.SPILLED.encode() not in cache_path.read_bytes()

    def test_a_pathological_row_neither_crashes_nor_holds_a_transaction(
        self, cache_path, monkeypatch,
    ):
        """Deeply nested JSON raises RecursionError, not a parse error.

        It is caught for the row rather than for the migration: the row is
        deleted, the open completes, everything else is scrubbed, and
        nothing is left holding a write transaction on the cache.

        The error is raised here for that one row, not provoked by nesting
        it. How deep is too deep depends on the interpreter, how it was
        built and the stack it was given: 4,000 levels parsed on one Linux
        Python and 100,000 on another, and a depth that parses tests
        nothing. The row is one that would otherwise be scrubbed and kept,
        so only the caught error can account for its being gone.
        """
        from worsaga import cache as cache_module

        too_deep = json.dumps({"feedback": "nested past the limit"})
        real_loads = json.loads
        refused = []

        def _loads(text, *args, **kwargs):
            raw = text if isinstance(text, str) else bytes(text).decode("utf-8")
            if raw == too_deep:
                refused.append(raw)
                raise RecursionError("maximum recursion depth exceeded")
            return real_loads(text, *args, **kwargs)

        self._write_old_shape(
            cache_path, _FakeClient(feedback=self.OLD_TEXT),
            extra_rows=[("grades", "101:deep", "a" * 64, too_deep)],
        )
        monkeypatch.setattr(cache_module.json, "loads", _loads)

        with CacheStore(cache_path) as store:
            assert store._conn.in_transaction is False

        assert refused
        rows = dict(
            (key, payload) for key, _, payload in self._raw_rows(cache_path)
        )
        assert self.OLD_TEXT not in rows["101:9"]
        assert "101:deep" not in rows

    def test_an_unexpected_failure_rolls_back_and_defers(
        self, cache_path, monkeypatch,
    ):
        """Anything the scrub raises must leave the cache openable."""
        from worsaga import cache as cache_module

        self._write_old_shape(cache_path, _FakeClient(feedback=self.OLD_TEXT))

        def _explode(payload):
            # Not one of the errors a malformed value raises: those cost
            # the row they came from, and the scrub carries on. This is
            # the other kind, which says nothing about any row.
            raise MemoryError()

        monkeypatch.setattr(cache_module, "scrub_feedback", _explode)
        with CacheStore(cache_path) as store:
            assert store._conn.in_transaction is False
        monkeypatch.undo()

        # Nothing was recorded, so the next open tries again and succeeds.
        assert self._markers(cache_path) == (None, None)
        with CacheStore(cache_path):
            pass
        assert self._markers(cache_path) == ("2", "2")
        assert self.OLD_TEXT.encode() not in cache_path.read_bytes()

    @pytest.mark.parametrize(
        "feedback",
        [
            "Strong argument ***but*** check the units in Q3.",
            "The marks below are REDACTED until moderation closes.",
            "See the rubric; token=... appears in the sample answer.",
        ],
        ids=["markdown-stars", "the-word-redacted", "looks-like-a-parameter"],
    )
    def test_honest_feedback_that_merely_looks_edited_still_migrates(
        self, cache_path, feedback,
    ):
        """Guessing from the text was wrong; the fingerprint is checked.

        Feedback containing Markdown emphasis, or the word REDACTED, or
        something shaped like a query parameter, is ordinary instructor
        writing. Treating it as sanitizer-edited demoted a clean row to
        the quiet adoption path and swallowed a real feedback edit made
        before the first post-upgrade sync.
        """
        client = _FakeClient(feedback=feedback)
        self._write_old_shape(cache_path, client)

        with CacheStore(cache_path) as cache:
            rows = cache.get_items(SCOPE, "grades")
        assert rows["101:9"]["fingerprint"].startswith(CURRENT)

        client.feedback = "Rewritten after moderation."
        result = _sync(client, cache_path, categories="grades")
        assert [c["kind"] for c in result["changes"]] == ["grade_updated"]

    def test_a_sanitised_row_keeps_its_legacy_fingerprint(self, cache_path):
        """Old caches stored feedback the *sanitizer* had already edited.

        Recomputing the legacy fingerprint over the stored payload is what
        detects it: the old pipeline hashed the record it fetched and
        stored a sanitized copy, so for an edited row the two no longer
        agree. Hashing those words produces a value the next sync — which
        hashes what Moodle actually says — can never match, so
        re-fingerprinting would announce a feedback change nobody made.
        Such a row keeps a legacy fingerprint and takes the sync's
        adoption path instead: not the plain one it had, which is a
        digest over the words, but that digest keyed, which keeps its
        shape and confirms nothing.
        """
        client = _FakeClient(feedback="See https://x/f.php?token=abcdef123456")
        self._write_old_shape(
            cache_path, client,
            stored_feedback="See https://x/f.php?token=REDACTED",
        )
        before = dict(
            (key, fingerprint)
            for key, fingerprint, _ in self._raw_rows(cache_path)
        )

        with CacheStore(cache_path) as cache:
            rows = cache.get_items(SCOPE, "grades")

        assert "feedback" not in rows["101:9"]["payload"]
        assert fingerprint_version(rows["101:9"]["fingerprint"]) == 1
        assert rows["101:9"]["fingerprint"] != before["101:9"]

    def test_a_sanitised_row_reports_no_change_on_the_next_sync(
        self, cache_path,
    ):
        client = _FakeClient(feedback="See https://x/f.php?token=abcdef123456")
        self._write_old_shape(
            cache_path, client,
            stored_feedback="See https://x/f.php?token=REDACTED",
        )

        result = _sync(client, cache_path, categories="grades")

        assert result["changes"] == []
        assert result["categories"]["grades"]["migrated"] == 1
        assert result["categories"]["grades"]["updated"] == 0

    def test_a_clean_row_still_gets_the_current_fingerprint(self, cache_path):
        """The exception is for edited text only, not for everything."""
        self._write_old_shape(cache_path, _FakeClient(feedback=self.OLD_TEXT))
        with CacheStore(cache_path) as cache:
            rows = cache.get_items(SCOPE, "grades")
        assert rows["101:9"]["fingerprint"].startswith(CURRENT)

    def test_other_categories_are_never_touched(self, cache_path):
        """Only grades changed shape, and only grades hold feedback."""
        payload = json.dumps(
            {"name": "Problem Set 1", "feedback": "not a grade row"},
            sort_keys=True,
        )
        self._write_old_shape(
            cache_path, _FakeClient(feedback=self.OLD_TEXT),
            extra_rows=[("deadlines", "assign:1", "b" * 64, payload)],
        )

        with CacheStore(cache_path):
            pass

        rows = self._raw_rows(cache_path, category="deadlines")
        assert rows == [("assign:1", "b" * 64, payload)]


# ── The one-time notice ───────────────────────────────────────────


class TestThirdPartyNotice:
    def test_shown_once_then_recorded(self, tmp_path, capsys):
        path = tmp_path / "notices.json"
        assert notices.announce_third_party_collection(SITE, path=path) is True
        first = capsys.readouterr()
        assert "other people" in first.err
        assert first.out == ""

        assert notices.announce_third_party_collection(SITE, path=path) is False
        assert capsys.readouterr().err == ""

    def test_recorded_per_site(self, tmp_path, capsys):
        path = tmp_path / "notices.json"
        notices.announce_third_party_collection(SITE, path=path)
        capsys.readouterr()
        assert notices.announce_third_party_collection(
            "https://other.example.edu", path=path,
        ) is True

    def test_never_in_demo_mode(self, tmp_path, capsys):
        path = tmp_path / "notices.json"
        assert notices.announce_third_party_collection(
            SITE, is_demo=True, path=path,
        ) is False
        assert capsys.readouterr().err == ""
        assert not path.exists()

    def test_quiet_suppresses_without_consuming_it(self, tmp_path, capsys):
        """A notice skipped for silence is still owed, not spent."""
        path = tmp_path / "notices.json"
        assert notices.announce_third_party_collection(
            SITE, quiet=True, path=path,
        ) is False
        assert notices.notice_shown(SITE, path=path) is False
        assert notices.announce_third_party_collection(SITE, path=path) is True

    def test_the_text_is_ascii(self):
        notices.THIRD_PARTY_NOTICE.encode("ascii")

    def test_without_an_error_stream_nothing_goes_to_stdout(
        self, tmp_path, capsys, monkeypatch,
    ):
        """A process started with no stderr has ``sys.stderr`` of None,
        and ``print(file=None)`` writes to stdout: for the MCP server,
        the protocol stream. Not shown, so not recorded either."""
        path = tmp_path / "notices.json"
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stderr", None)
            shown = notices.announce_third_party_collection(SITE, path=path)
        assert shown is False
        assert capsys.readouterr().out == ""
        assert notices.notice_shown(SITE, path=path) is False

    def test_an_unwritable_record_does_not_raise(self, tmp_path, capsys):
        # A directory where the file should be: the write fails, the
        # notice is still shown, and nothing propagates.
        path = tmp_path / "notices.json"
        path.mkdir()
        assert notices.announce_third_party_collection(SITE, path=path) is True
        assert "other people" in capsys.readouterr().err

    def test_concurrent_announcers_print_exactly_once(self, tmp_path, capsys):
        """Two threads racing must not both show the notice.

        The check, the print, and the record are one critical section for
        this reason: without it both see "not yet shown", both print, and
        the loser's write can drop what the winner recorded.
        """
        import threading

        path = tmp_path / "notices.json"
        results: list[bool] = []
        barrier = threading.Barrier(4)

        def _announce():
            barrier.wait()
            results.append(
                notices.announce_third_party_collection(SITE, path=path)
            )

        threads = [threading.Thread(target=_announce) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert sum(results) == 1
        assert capsys.readouterr().err.count("other people") == 1

    def test_a_second_site_is_not_lost_to_a_concurrent_write(
        self, tmp_path, capsys,
    ):
        """Records for different sites must merge, not overwrite."""
        path = tmp_path / "notices.json"
        notices.announce_third_party_collection(SITE, path=path)
        notices.announce_third_party_collection(
            "https://other.example.edu", path=path,
        )
        capsys.readouterr()
        assert notices.notice_shown(SITE, path=path) is True
        assert notices.notice_shown(
            "https://other.example.edu", path=path,
        ) is True

    def test_a_contended_lock_shows_the_notice_but_records_nothing(
        self, tmp_path, capsys, monkeypatch,
    ):
        """Showing twice is cheap; a lost record un-says a notice.

        The unserialised read-modify-write used to run anyway, which can
        drop the entry another process has just written for a *different*
        site. Printing without recording is self-healing: this site is
        told again next time.
        """
        from worsaga.synclock import SyncLock

        path = tmp_path / "notices.json"
        other = "https://other.example.edu"
        notices.announce_third_party_collection(other, path=path)
        capsys.readouterr()

        monkeypatch.setattr(SyncLock, "acquire", lambda self: False)
        assert notices.announce_third_party_collection(SITE, path=path) is True
        assert "other people" in capsys.readouterr().err

        assert notices.notice_shown(SITE, path=path) is False
        assert notices.notice_shown(other, path=path) is True

    def test_the_lock_file_sits_beside_the_record(self, tmp_path):
        path = tmp_path / "notices.json"
        assert notices.notices_lock_path(path).parent == path.parent
        assert notices.notices_lock_path(path).name == "notices.lock"


class _LiveClient(_FakeClient):
    """The fake above as a live site, which takes the sync lock."""

    is_demo = False

    def __init__(self):
        super().__init__()
        self.forums_listed = [
            {"id": 6, "course": 101, "name": "Announcements", "type": "news"},
        ]

    def get_forums_by_courses(self, course_ids):
        self.calls.append("forums")
        return {"forums": self.forums_listed}

    @property
    def userid(self):
        # What notifications and messages are asked for by; here it
        # cannot be had, so neither is ever requested.
        raise RuntimeError("the site did not say who this is")


class TestTheCommandLineTellsAtTheFirstRead:
    """The notice is spent when shown, so it is shown when a read begins.

    sync, watch and digest showed it on the way in, before the sync lock
    was taken or any forum was found. A run that then read nothing - the
    lock held by another sync, no forum, no account - recorded it as
    given, and the next run that did read other people's writing went
    without it.
    """

    NOTICE = "other people"

    @pytest.fixture
    def client(self, monkeypatch):
        from worsaga import cli

        client = _LiveClient()
        monkeypatch.setattr(cli, "_client", lambda args: client)
        return client

    @staticmethod
    def _run(*argv):
        from worsaga.cli import main

        try:
            main(list(argv))
        except SystemExit as exc:
            return exc.code
        return 0

    @pytest.fixture
    def lock_held(self):
        """Another sync of this site, holding its lock."""
        from worsaga.principal import canonical_origin
        from worsaga.sync import _resolved_cache_path
        from worsaga.synclock import SyncLock

        holder = SyncLock(canonical_origin(SITE), _resolved_cache_path(None))
        assert holder.acquire()
        yield holder
        holder.release()

    def test_a_sync_skipped_for_the_lock_leaves_it_owed(
        self, client, lock_held, capsys,
    ):
        self._run("sync", "--categories", "forums")
        assert self.NOTICE not in capsys.readouterr().err
        assert notices.notice_shown(SITE) is False
        assert "discussions" not in client.calls

        lock_held.release()
        self._run("sync", "--categories", "forums")
        assert capsys.readouterr().err.count(self.NOTICE) == 1
        assert notices.notice_shown(SITE) is True
        assert client.calls.count("discussions") == 1

    def test_a_sync_that_finds_no_forum_leaves_it_owed(self, client, capsys):
        client.forums_listed = []
        self._run("sync", "--categories", "forums")
        assert self.NOTICE not in capsys.readouterr().err
        assert notices.notice_shown(SITE) is False

    def test_a_watch_whose_cycle_was_skipped_leaves_it_owed(
        self, client, lock_held, capsys,
    ):
        self._run(
            "watch", "--cycles", "1", "--no-notify", "--categories", "forums",
        )
        assert self.NOTICE not in capsys.readouterr().err
        assert notices.notice_shown(SITE) is False

        lock_held.release()
        self._run(
            "watch", "--cycles", "1", "--no-notify", "--categories", "forums",
        )
        assert capsys.readouterr().err.count(self.NOTICE) == 1

    def test_a_digest_that_read_nobodys_writing_leaves_it_owed(
        self, client, capsys,
    ):
        client.forums_listed = []
        self._run("digest")
        assert self.NOTICE not in capsys.readouterr().err
        assert notices.notice_shown(SITE) is False

        client.forums_listed = _LiveClient().forums_listed
        self._run("digest")
        assert capsys.readouterr().err.count(self.NOTICE) == 1
        assert "discussions" in client.calls

    @pytest.mark.parametrize(
        "argv",
        [
            ("forums", "CS210"),
            ("forum", "latest", "CS210"),
            ("updates", "CS210"),
            ("updates", "--since", "last week"),
            ("inbox", "--since", "last week"),
        ],
        ids=" ".join,
    )
    def test_a_command_refused_before_its_read_leaves_it_owed(
        self, client, capsys, argv,
    ):
        # A course this account is not in, or a window that is not one.
        assert self._run(*argv) == 1
        assert self.NOTICE not in capsys.readouterr().err
        assert notices.notice_shown(SITE) is False
        assert "discussions" not in client.calls

    @pytest.mark.parametrize("argv", [("notifications",), ("inbox",)], ids=" ".join)
    def test_an_account_that_cannot_be_had_leaves_it_owed(
        self, client, capsys, argv,
    ):
        # Asked for by user id, which this site would not give.
        assert self._run(*argv) == 1
        assert self.NOTICE not in capsys.readouterr().err
        assert notices.notice_shown(SITE) is False

    def test_a_course_without_forums_leaves_it_owed(self, client, capsys):
        client.forums_listed = []
        for argv in (("forum", "latest", "ECON101"), ("updates",)):
            assert self._run(*argv) == 0
        assert self.NOTICE not in capsys.readouterr().err
        assert notices.notice_shown(SITE) is False

    @pytest.mark.parametrize(
        "argv",
        [("forums", "ECON101"), ("forum", "latest", "ECON101"), ("updates",)],
        ids=" ".join,
    )
    def test_a_read_shows_it_once(self, client, capsys, argv):
        assert self._run(*argv) == 0
        assert capsys.readouterr().err.count(self.NOTICE) == 1
        assert notices.notice_shown(SITE) is True
        self._run(*argv)
        assert self.NOTICE not in capsys.readouterr().err

    @pytest.mark.parametrize(
        "argv, request_made",
        [(("notifications",), "notifications"), (("inbox",), "messages")],
        ids=["notifications", "inbox"],
    )
    def test_an_account_read_shows_it_once(
        self, monkeypatch, capsys, argv, request_made,
    ):
        from worsaga import cli

        client = _ReachableAccount()
        monkeypatch.setattr(cli, "_client", lambda args: client)
        assert self._run(*argv) == 0
        assert capsys.readouterr().err.count(self.NOTICE) == 1
        assert client.calls == ["userid", request_made]


class _ReachableAccount(_LiveClient):
    """A site that says who this is, with nothing in its inbox."""

    @property
    def userid(self):
        self.calls.append("userid")
        return 7

    def get_popup_notifications(self, unread_only=False):
        self.calls.append("notifications")
        return {"notifications": []}

    def get_messages(self, since_time=None):
        self.calls.append("messages")
        return {"messages": []}
