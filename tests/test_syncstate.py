"""Tests for sync outcome truthfulness, failure classes, and the circuit."""

import json
import logging
import os
import urllib.error

import pytest
from unittest.mock import patch

from worsaga import cli as cli_module
from worsaga import syncstate
from worsaga.cache import CacheStore
from worsaga.cli import main
from worsaga.client import (
    DownloadError,
    MoodleRateLimitedError,
    MoodleRequestError,
    MoodleWriteAttemptError,
)
from worsaga.sync import run_sync, sync_outcome
from worsaga.synclock import SKIPPED_BUSY
from worsaga.syncstate import (
    circuit_state,
    classify_failure,
    read_site_state,
    record_outcome,
    worst_failure_class,
)

SITE = "https://moodle.example.edu"


def _categories(**synced):
    return {
        name: {"synced": flag, "items": 0, "new": 0, "updated": 0,
               "adopted": 0, "baseline": False}
        for name, flag in synced.items()
    }


class _FakeClient:
    """A client whose per-category fetches can be told to fail."""

    base_url = SITE
    is_demo = False

    def __init__(self, *, courses=None, fail=None):
        self._courses = courses if courses is not None else [
            {"id": 101, "shortname": "ECON101", "fullname": "Economics"},
        ]
        self._fail = fail

    def get_courses(self):
        if isinstance(self._fail, BaseException):
            raise self._fail
        return list(self._courses)

    def enrolled_course_ids(self):
        return frozenset(int(c["id"]) for c in self._courses)

    @property
    def verified_userid(self):
        return 4242

    def get_assignments_by_courses(self, course_ids):
        return {"courses": []}

    def get_quizzes(self, course_ids=None):
        return {"quizzes": []}

    def get_course_contents(self, course_id):
        return []

    def get_user_grade_items(self, course_id):
        return {"usergrades": []}

    def get_forums_by_courses(self, course_ids):
        return {"forums": []}

    def _get_forum_discussions(self, forum_id):
        return {"discussions": []}


# ── The outcome rule ───────────────────────────────────────────────


class TestSyncOutcome:
    def test_all_synced_is_success(self):
        assert sync_outcome(_categories(a=True, b=True)) == "success"

    def test_some_synced_is_partial(self):
        assert sync_outcome(_categories(a=True, b=False)) == "partial"

    def test_none_synced_is_failed(self):
        assert sync_outcome(_categories(a=False, b=False)) == "failed"

    def test_no_categories_at_all_is_failed(self):
        assert sync_outcome({}) == "failed"


class TestRunSyncOutcome:
    def test_successful_run_reports_success(self, tmp_path):
        result = run_sync(_FakeClient(), cache_path=tmp_path / "cache.db")
        assert result["outcome"] == "success"
        assert "failure_class" not in result

    def test_zero_categories_is_a_failed_run(self, tmp_path):
        client = _FakeClient(fail=OSError("network down"))
        result = run_sync(client, cache_path=tmp_path / "cache.db")
        assert result["outcome"] == "failed"
        assert result["failure_class"] == "network"
        # The defect this fixes: an empty change list from a run that
        # fetched nothing used to be indistinguishable from a clean run.
        assert result["changes"] == []
        assert all(
            not stats["synced"] for stats in result["categories"].values()
        )

    def test_partial_run_reports_partial(self, tmp_path):
        client = _FakeClient()
        with patch.object(
            type(client), "get_forums_by_courses",
            side_effect=OSError("forums unavailable"),
        ):
            result = run_sync(client, cache_path=tmp_path / "cache.db")
        assert result["outcome"] == "partial"
        assert any("forums" in w for w in result["warnings"])

    def test_failed_run_does_not_advance_the_last_sync_time(self, tmp_path):
        cache_path = tmp_path / "cache.db"
        run_sync(_FakeClient(), cache_path=cache_path, now=1_700_000_000)
        with CacheStore(cache_path) as cache:
            after_success = cache.last_sync_at(SITE)

        run_sync(
            _FakeClient(fail=OSError("network down")),
            cache_path=cache_path, now=1_700_009_999,
        )
        with CacheStore(cache_path) as cache:
            after_failure = cache.last_sync_at(SITE)
        # "Last synced 3 seconds ago" must never describe a run that
        # fetched nothing at all.
        assert after_failure == after_success

    def test_every_gradebook_failing_is_not_a_synced_category(self, tmp_path):
        rejected = MoodleRequestError("Invalid token", errorcode="invalidtoken")

        class _NoGradebooks(_FakeClient):
            def get_user_grade_items(self, course_id):
                raise rejected

        result = run_sync(_NoGradebooks(), cache_path=tmp_path / "cache.db")
        # collect_grades tolerates per-course failures, so it returned an
        # empty list happily. An empty list is only ever "no grades" when
        # some course could actually have supplied them.
        assert result["categories"]["grades"]["synced"] is False
        assert any("no gradebook could be read" in w for w in result["warnings"])

    def test_every_gradebook_failing_on_auth_opens_the_circuit(self, tmp_path):
        rejected = MoodleRequestError("Invalid token", errorcode="invalidtoken")

        class _NoGradebooks(_FakeClient):
            def get_user_grade_items(self, course_id):
                raise rejected

            def get_course_contents(self, course_id):
                raise rejected

            def get_forums_by_courses(self, course_ids):
                raise rejected

            def get_assignments_by_courses(self, course_ids):
                raise rejected

            def get_quizzes(self, course_ids=None):
                raise rejected

        result = run_sync(_NoGradebooks(), cache_path=tmp_path / "cache.db")
        assert result["outcome"] == "failed"
        assert result["failure_class"] == "auth"
        assert circuit_state(SITE) is not None

    def test_one_failing_gradebook_of_three_is_still_partial_coverage(
        self, tmp_path,
    ):
        class _OneBadGradebook(_FakeClient):
            def __init__(self):
                super().__init__(courses=[
                    {"id": 101, "shortname": "ECON101"},
                    {"id": 102, "shortname": "CS210"},
                    {"id": 103, "shortname": "PSY110"},
                ])

            def get_user_grade_items(self, course_id):
                if course_id == 102:
                    raise RuntimeError("Cannot view grades")
                return {"usergrades": []}

        result = run_sync(_OneBadGradebook(), cache_path=tmp_path / "cache.db")
        # Unchanged behaviour: partial gradebook coverage is still a
        # synced category with a warning naming the course.
        assert result["categories"]["grades"]["synced"] is True
        assert result["outcome"] == "success"
        assert any("CS210" in w for w in result["warnings"])

    def test_no_enrolled_courses_at_all_is_still_a_success(self, tmp_path):
        result = run_sync(
            _FakeClient(courses=[]), cache_path=tmp_path / "cache.db",
        )
        # A genuinely empty Moodle is an empty sync, not a failed one.
        assert result["outcome"] == "success"
        assert result["categories"]["grades"]["synced"] is True

    def test_files_and_forums_fan_outs_are_strict(self, tmp_path):
        class _OneBadCourse(_FakeClient):
            def __init__(self):
                super().__init__(courses=[
                    {"id": 101, "shortname": "ECON101"},
                    {"id": 102, "shortname": "CS210"},
                ])

            def get_course_contents(self, course_id):
                if course_id == 102:
                    raise RuntimeError("no access")
                return []

        result = run_sync(_OneBadCourse(), cache_path=tmp_path / "cache.db")
        # No swallowed-every-unit edge to guard here: one failed course
        # propagates and the whole category is skipped.
        assert result["categories"]["files"]["synced"] is False
        assert result["outcome"] == "partial"

    def test_principal_suppressed_run_is_failed(self, tmp_path):
        cache_path = tmp_path / "cache.db"
        # A cache already bound to an account, and a run that verified no
        # identity of its own because nothing could be fetched.
        with CacheStore(cache_path) as cache:
            cache.begin_immediate()
            assert cache.bind_principal(SITE, 111)
            cache.commit()

        class _Unverified(_FakeClient):
            @property
            def verified_userid(self):
                return None

        result = run_sync(
            _Unverified(fail=OSError("network down")), cache_path=cache_path,
        )
        # This is the run that used to look identical to a clean sync
        # with nothing new: no rows written, no changes, and (before)
        # no way at all for a caller to tell.
        assert result["outcome"] == "failed"
        assert any("local cache" in w for w in result["warnings"])
        assert result["changes"] == []


# ── Failure classification ─────────────────────────────────────────


class TestClassifyFailure:
    def test_rate_limit(self):
        assert classify_failure(MoodleRateLimitedError("x")) == "rate_limited"

    def test_auth_errorcode(self):
        exc = MoodleRequestError("nope", errorcode="invalidtoken")
        assert classify_failure(exc) == "auth"

    def test_service_disabled_is_its_own_class(self):
        """A site with web services off is not a credentials problem.

        It used to be classified as ``auth``, which told the user to fix a
        token that was never rejected.
        """
        exc = MoodleRequestError("off", errorcode="servicenotavailable")
        assert classify_failure(exc) == "service_disabled"
        assert classify_failure(
            MoodleRequestError("off", errorcode="enablewsdescription")
        ) == "service_disabled"

    def test_http_401_is_auth(self):
        exc = urllib.error.HTTPError("u", 401, "no", None, None)
        assert classify_failure(exc) == "auth"

    def test_http_429_is_rate_limited(self):
        exc = urllib.error.HTTPError("u", 429, "slow", None, None)
        assert classify_failure(exc) == "rate_limited"

    def test_url_error_is_network(self):
        assert classify_failure(urllib.error.URLError("down")) == "network"

    def test_timeout_is_network(self):
        assert classify_failure(TimeoutError()) == "network"

    def test_download_error_codes_map_through(self):
        assert classify_failure(DownloadError("auth", "x")) == "auth"
        assert classify_failure(DownloadError("network", "x")) == "network"
        assert classify_failure(DownloadError("rate_limited", "x")) == "rate_limited"
        assert classify_failure(DownloadError("oversize", "x")) == "other"

    def test_unknown_is_other(self):
        assert classify_failure(ValueError("what")) == "other"
        assert classify_failure(None) == "other"

    def test_worst_class_prefers_the_actionable_one(self):
        assert worst_failure_class(["network", "auth"]) == "auth"
        assert worst_failure_class(["other", "rate_limited"]) == "rate_limited"
        assert worst_failure_class(["other", "network"]) == "network"
        assert worst_failure_class(["other"]) == "other"
        assert worst_failure_class([]) == "other"


# ── The recorded history ───────────────────────────────────────────


class TestRecordOutcome:
    def test_success_resets_the_streak(self):
        record_outcome(SITE, "failed", failure_class="network", now=10)
        record_outcome(SITE, "failed", failure_class="network", now=20)
        assert read_site_state(SITE)["consecutive_failures"] == 2
        state = record_outcome(SITE, "success", now=30)
        assert state["consecutive_failures"] == 0
        assert state["circuit_open"] is False
        assert state["last_success_at"] == 30

    def test_partial_also_resets(self):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        state = record_outcome(SITE, "partial", now=20)
        assert state["consecutive_failures"] == 0
        assert state["circuit_open"] is False

    def test_skipped_changes_neither_counter(self):
        record_outcome(SITE, "failed", failure_class="network", now=10)
        state = record_outcome(SITE, "skipped", now=20)
        # Another process was syncing: that says nothing about this site.
        assert state["consecutive_failures"] == 1
        assert state["last_outcome"] == "skipped"
        assert "last_success_at" not in state

    def test_auth_failure_opens_the_circuit(self):
        state = record_outcome(SITE, "failed", failure_class="auth", now=10)
        assert state["circuit_open"] is True
        assert circuit_state(SITE) is not None

    def test_network_failure_does_not_open_the_circuit(self):
        record_outcome(SITE, "failed", failure_class="network", now=10)
        # A flaky network is temporary; retrying it is right.
        assert circuit_state(SITE) is None

    def test_rate_limit_does_not_open_the_circuit(self):
        record_outcome(SITE, "failed", failure_class="rate_limited", now=10)
        assert circuit_state(SITE) is None

    @pytest.mark.parametrize("opened_by", ["auth", "service_disabled"])
    @pytest.mark.parametrize(
        "later", ["network", "rate_limited", "other", None, "gibberish"],
    )
    def test_a_failure_of_another_kind_leaves_an_open_circuit_open(
        self, opened_by, later,
    ):
        record_outcome(SITE, "failed", failure_class=opened_by, now=10)
        state = record_outcome(SITE, "failed", failure_class=later, now=20)
        # A timeout is no evidence that a rejected token was fixed. Closing
        # the circuit on it would send the next unattended run back to the
        # site with the credentials that were just refused.
        assert state["circuit_open"] is True
        assert state["failure_class"] == opened_by
        entry = circuit_state(SITE)
        assert entry is not None
        assert entry["failure_class"] == opened_by
        # It is still a failed run, and is counted and dated as one.
        assert entry["consecutive_failures"] == 2
        assert entry["last_failure_at"] == 20
        assert entry["last_outcome"] == "failed"

    def test_only_a_sync_that_worked_closes_an_open_circuit(self):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        for stamp, klass in enumerate(
            ["network", "other", "rate_limited", "network"], start=20,
        ):
            record_outcome(SITE, "failed", failure_class=klass, now=stamp)
            record_outcome(SITE, "skipped", now=stamp)
            assert circuit_state(SITE) is not None
        state = record_outcome(SITE, "success", now=99)
        assert state["circuit_open"] is False
        assert circuit_state(SITE) is None

    def test_a_second_circuit_class_replaces_the_first(self):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        state = record_outcome(
            SITE, "failed", failure_class="service_disabled", now=20,
        )
        # Still open, and now for the reason that is currently true: the
        # explanation shown to the user is worded from this class.
        assert state["circuit_open"] is True
        assert circuit_state(SITE)["failure_class"] == "service_disabled"

    def test_a_closed_circuit_still_records_the_latest_failure_class(self):
        record_outcome(SITE, "failed", failure_class="network", now=10)
        state = record_outcome(SITE, "failed", failure_class="other", now=20)
        assert state["failure_class"] == "other"
        assert state["circuit_open"] is False

    def test_state_is_per_site(self):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        assert circuit_state("https://other.example.edu") is None

    def test_state_survives_a_fresh_read(self):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        # A different process reads the same file with no shared memory.
        written = json.loads(
            syncstate.sync_state_path().read_text(encoding="utf-8")
        )
        assert written["sites"][SITE]["circuit_open"] is True
        assert written["version"] == syncstate.SYNC_STATE_VERSION

    @pytest.mark.parametrize("body", ["", "{bad", "[]", '{"sites": 4}'])
    def test_corrupt_state_reads_as_absent(self, body):
        path = syncstate.sync_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        assert read_site_state(SITE) == {}
        assert circuit_state(SITE) is None

    def _write_raw(self, entry):
        path = syncstate.sync_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"version": 1, "sites": {SITE: entry}}), encoding="utf-8",
        )

    @pytest.mark.parametrize("entry", [
        {"consecutive_failures": "corrupt", "circuit_open": True,
         "failure_class": "auth"},
        {"consecutive_failures": None, "failure_class": "nonsense",
         "circuit_open": "yes"},
        {"consecutive_failures": [], "last_outcome": 7,
         "last_run_at": "when"},
        {"last_outcome": "unknown-outcome"},
        "not even a dict",
        42,
    ])
    def test_corrupt_fields_never_crash_a_read(self, entry):
        # This file is plain JSON in a directory the user owns, so it will
        # be hand-edited. An unattended watch loop must degrade, not die.
        self._write_raw(entry)
        state = read_site_state(SITE)
        assert isinstance(state, dict)
        assert isinstance(state.get("consecutive_failures", 0), int)
        circuit_state(SITE)  # must not raise either

    def test_a_corrupt_counter_does_not_crash_the_circuit_message(self):
        self._write_raw({
            "consecutive_failures": "corrupt", "circuit_open": True,
            "failure_class": "auth",
        })
        entry = circuit_state(SITE)
        assert entry is not None
        # A counter nobody can read is left out, not reported as zero.
        assert syncstate.circuit_message(entry).endswith(
            "(Moodle rejected the credentials; no request was made)"
        )

    @pytest.mark.parametrize("field", [
        "consecutive_failures", "last_run_at", "last_failure_at",
    ])
    def test_a_number_too_large_for_a_float_is_left_out(self, field):
        # Hand-written JSON: 1e999 reads back as infinity, which int()
        # refuses with an error of its own.
        path = syncstate.sync_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '{"version": 1, "sites": {"' + SITE + '": {'
            f'"{field}": 1e999, "circuit_open": true, '
            '"failure_class": "auth"}}}',
            encoding="utf-8",
        )
        assert field not in read_site_state(SITE)
        entry = circuit_state(SITE)
        assert entry is not None
        assert syncstate.circuit_message(entry).startswith("circuit open")
        assert syncstate.circuit_message(
            {"consecutive_failures": float("inf"), "failure_class": "auth"}
        ).endswith("(Moodle rejected the credentials; no request was made)")
        # And the next run starts the count again rather than failing.
        state = record_outcome(SITE, "failed", failure_class="auth", now=50)
        assert state["consecutive_failures"] >= 1

    def test_a_corrupt_failure_class_closes_the_circuit(self):
        self._write_raw({"circuit_open": True, "failure_class": "gibberish"})
        # Fail open: the worst case is one attempted sync, whereas a
        # wrongly-open circuit silently stops syncing forever.
        assert circuit_state(SITE) is None

    @pytest.mark.parametrize("failures, klass, streak", [
        # A streak of one is the normal case, not the edge case: the
        # circuit opens on the first failure, so this exact wording is
        # what most users with an open circuit actually see.
        (1, "auth",
         "(Moodle rejected the credentials; 1 failed sync; no request "
         "was made)"),
        (2, "auth",
         "(Moodle rejected the credentials; 2 failed syncs in a row; no "
         "request was made)"),
        # The remedy for this class already says why, so only the count.
        (1, "service_disabled", "(1 failed sync; no request was made)"),
        (2, "service_disabled",
         "(2 failed syncs in a row; no request was made)"),
    ])
    def test_the_circuit_message_pluralises_the_streak(
        self, failures, klass, streak,
    ):
        message = syncstate.circuit_message(
            {"consecutive_failures": failures, "failure_class": klass}
        )
        assert streak in message
        if failures == 1:
            assert "1 consecutive" not in message
            assert "failures" not in message

    def test_a_corrupt_counter_recovers_on_the_next_write(self):
        self._write_raw({"consecutive_failures": "corrupt"})
        state = record_outcome(SITE, "failed", failure_class="network", now=99)
        assert state["consecutive_failures"] == 1


OTHER_SITE = "https://other.example.edu"


class TestARecordThatCannotBeReadIsNotReplaced:
    """An update is made onto the record as it stands, or not at all.

    A missing file, an unreadable one and one that did not parse all read
    as "nothing recorded", and an update then wrote that nothing back
    with its own site in it: another site's open circuit was gone, and
    its next unattended run went back to Moodle with the token it had
    just been told was no good.
    """

    def _another_sites_open_circuit(self):
        record_outcome(OTHER_SITE, "failed", failure_class="auth", now=10)
        path = syncstate.sync_state_path()
        assert circuit_state(OTHER_SITE) is not None
        return path

    def test_a_read_that_fails_leaves_it_as_it_was(self, monkeypatch, caplog):
        path = self._another_sites_open_circuit()
        before = path.read_bytes()

        def refusing(file, *args, **kwargs):
            if str(file) == str(path):
                raise PermissionError(13, "Permission denied")
            return open(file, *args, **kwargs)

        monkeypatch.setattr(syncstate, "open", refusing, raising=False)
        with caplog.at_level("WARNING", logger="worsaga.syncstate"):
            state = record_outcome(SITE, "failed", failure_class="network", now=20)
        monkeypatch.delattr(syncstate, "open")

        assert path.read_bytes() == before
        assert circuit_state(OTHER_SITE) is not None
        assert state["last_outcome"] == "failed"
        assert "could not be read" in caplog.text
        assert "was not recorded" in caplog.text

    @pytest.mark.parametrize("tail", ["{bad", ",", "]"])
    def test_one_that_does_not_parse_is_left_as_it_was(self, caplog, tail):
        path = self._another_sites_open_circuit()
        path.write_bytes(path.read_bytes().rstrip() + tail.encode())
        before = path.read_bytes()

        with caplog.at_level("WARNING", logger="worsaga.syncstate"):
            record_outcome(SITE, "success", now=20)

        assert path.read_bytes() == before
        assert "was not recorded" in caplog.text

    @pytest.mark.parametrize("body", [
        '{"sites": 4}', "[]", "{}", '{"version": 1}',
        '{"version": 1, "site": {"other": {"circuit_open": true}}}',
    ], ids=["sites-a-number", "list", "empty-object", "no-sites", "misnamed"])
    def test_one_that_is_not_the_record_is_left_as_it_was(self, body):
        path = syncstate.sync_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")

        record_outcome(SITE, "failed", failure_class="auth", now=20)

        assert path.read_text(encoding="utf-8") == body

    @pytest.mark.parametrize("body", ["", "  \n"])
    def test_an_empty_file_has_nothing_to_lose(self, body):
        """Guards the guard: an update writes over a file holding nothing."""
        path = syncstate.sync_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")

        record_outcome(SITE, "failed", failure_class="auth", now=20)

        assert circuit_state(SITE) is not None


class TestStateIsSerialised:
    def test_a_skipped_run_cannot_resurrect_a_cleared_circuit(self):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        assert circuit_state(SITE) is not None
        record_outcome(SITE, "success", now=20)
        # The lock-losing run writes its outcome last, merging onto bytes
        # it must re-read rather than a snapshot from before the clear.
        record_outcome(SITE, "skipped", now=30)
        assert circuit_state(SITE) is None
        assert read_site_state(SITE)["consecutive_failures"] == 0

    def test_the_read_happens_inside_the_critical_section(self, monkeypatch):
        seen = []
        real_read = syncstate._load_sites

        def _tracking(path=None):
            seen.append(syncstate.state_lock_path().exists())
            return real_read(path)

        monkeypatch.setattr(syncstate, "_load_sites", _tracking)
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        # A read taken before the lock is the lost-update bug itself.
        assert seen and all(seen)

    def test_the_state_lock_is_released(self):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        assert not syncstate.state_lock_path().exists()

    def test_a_held_state_lock_is_never_written_around(
        self, monkeypatch, caplog,
    ):
        from worsaga.synclock import SyncLock

        record_outcome(SITE, "success", now=1)
        path = syncstate.sync_state_path()
        before = path.read_bytes()
        holder = SyncLock(
            "worsaga-syncstate", syncstate.sync_state_path(),
            path=syncstate.state_lock_path(),
            ttl_seconds=syncstate.STATE_LOCK_TTL_SECONDS,
        )
        assert holder.acquire() is True
        monkeypatch.setattr(syncstate, "_LOCK_ATTEMPTS", 1)
        try:
            # State this small is never worth failing a sync over, and a
            # write made around the holder is one its own write can land
            # on: the caller is told what it asked, the file is left
            # alone, and the loss is said out loud.
            with caplog.at_level("WARNING", logger="worsaga.syncstate"):
                state = record_outcome(
                    SITE, "failed", failure_class="auth", now=2,
                )
        finally:
            holder.release()
        assert state["circuit_open"] is True
        assert path.read_bytes() == before
        assert any(
            "(failed: auth) was not recorded" in record.getMessage()
            for record in caplog.records
        )

    @staticmethod
    def _hold(state_file):
        from worsaga.synclock import SyncLock

        holder = SyncLock(
            "worsaga-syncstate", state_file,
            path=state_file.with_name("syncstate.lock"),
            ttl_seconds=syncstate.STATE_LOCK_TTL_SECONDS,
        )
        assert holder.acquire() is True
        return holder

    def test_a_state_file_of_its_own_is_not_held_up_by_the_default_one(
        self, tmp_path, monkeypatch,
    ):
        own = tmp_path / "elsewhere" / "syncstate.json"
        holder = self._hold(syncstate.sync_state_path())
        monkeypatch.setattr(syncstate, "_LOCK_ATTEMPTS", 1)
        try:
            record_outcome(SITE, "failed", failure_class="auth", now=2, path=own)
        finally:
            holder.release()
        assert read_site_state(SITE, path=own).get("circuit_open") is True

    def test_a_state_file_of_its_own_is_locked_beside_it(
        self, tmp_path, monkeypatch,
    ):
        own = tmp_path / "elsewhere" / "syncstate.json"
        holder = self._hold(own)
        assert holder.path.parent == own.parent
        monkeypatch.setattr(syncstate, "_LOCK_ATTEMPTS", 1)
        try:
            record_outcome(SITE, "failed", failure_class="auth", now=2, path=own)
        finally:
            holder.release()
        assert not own.exists()

    def test_concurrent_writes_to_two_sites_both_survive(self):
        import threading

        other = "https://moodle.other.example.edu"
        start = threading.Barrier(2, timeout=10)

        def _write(site, outcome, failure_class):
            start.wait()
            for _ in range(20):
                record_outcome(site, outcome, failure_class=failure_class)

        threads = [
            threading.Thread(target=_write, args=(SITE, "failed", "auth")),
            threading.Thread(target=_write, args=(other, "failed", "network")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert all(not thread.is_alive() for thread in threads)

        # Neither site erased the other.
        assert read_site_state(SITE)["consecutive_failures"] == 20
        assert read_site_state(other)["consecutive_failures"] == 20
        assert read_site_state(SITE)["failure_class"] == "auth"
        assert read_site_state(other)["failure_class"] == "network"

    def test_an_unwritable_state_file_never_fails_a_sync(self, monkeypatch):
        def _refuse(*args, **kwargs):
            raise OSError("read-only volume")

        monkeypatch.setattr(syncstate, "write_private_file", _refuse)
        # Best effort in both directions: the state is an aid, never a
        # precondition.
        assert record_outcome(SITE, "failed", failure_class="auth")["circuit_open"]


# ── The circuit in run_sync ────────────────────────────────────────


class TestCircuitBreaker:
    def test_unattended_run_stops_before_the_network(self, tmp_path):
        record_outcome(SITE, "failed", failure_class="auth", now=10)

        class _Exploding(_FakeClient):
            def get_courses(self):
                raise AssertionError("no request may be made")

        result = run_sync(
            _Exploding(), cache_path=tmp_path / "cache.db", unattended=True,
        )
        assert result["outcome"] == "failed"
        assert result["circuit_open"] is True
        assert "circuit open" in result["warnings"][0]
        assert "worsaga sync" in result["warnings"][0]

    def test_a_refused_run_creates_no_cache(self, tmp_path):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        cache_path = tmp_path / "cache.db"
        run_sync(_FakeClient(), cache_path=cache_path, unattended=True)
        # A run that is deliberately not happening must not bring the
        # store into existence as a side effect.
        assert not cache_path.exists()

    def test_foreground_run_always_attempts(self, tmp_path):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        result = run_sync(_FakeClient(), cache_path=tmp_path / "cache.db")
        assert result["outcome"] == "success"

    def test_a_successful_manual_sync_closes_the_circuit(self, tmp_path):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        assert circuit_state(SITE) is not None
        run_sync(_FakeClient(), cache_path=tmp_path / "cache.db")
        assert circuit_state(SITE) is None
        # And the unattended run works again afterwards.
        result = run_sync(
            _FakeClient(), cache_path=tmp_path / "cache.db", unattended=True,
        )
        assert result["outcome"] == "success"

    def test_a_failed_manual_sync_of_another_kind_keeps_it_open(self, tmp_path):
        rejected = MoodleRequestError("bad token", errorcode="invalidtoken")
        cache_path = tmp_path / "cache.db"
        run_sync(_FakeClient(fail=rejected), cache_path=cache_path)
        assert circuit_state(SITE) is not None

        # The user tries by hand while the network is down. The run is
        # attempted, because a foreground run always is, and it fails for
        # a reason that has nothing to do with the token.
        manual = run_sync(
            _FakeClient(fail=OSError("network down")), cache_path=cache_path,
        )
        assert manual["outcome"] == "failed"
        assert manual["failure_class"] == "network"

        class _Exploding(_FakeClient):
            def get_courses(self):
                raise AssertionError("no request may be made")

        # So the next unattended run is still refused before the network.
        result = run_sync(_Exploding(), cache_path=cache_path, unattended=True)
        assert result["outcome"] == "failed"
        assert result["circuit_open"] is True
        assert result["failure_class"] == "auth"
        assert "fix credentials" in result["warnings"][0]

    def test_a_refused_run_leaves_the_record_as_it_found_it(self, tmp_path):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        before = read_site_state(SITE)
        run_sync(_FakeClient(), cache_path=tmp_path / "cache.db", unattended=True)
        # A refusal is not an attempt: it neither lengthens the streak nor
        # touches the circuit.
        assert read_site_state(SITE) == before

    def test_repeated_auth_failures_open_it_through_run_sync(self, tmp_path):
        rejected = MoodleRequestError("bad token", errorcode="invalidtoken")
        result = run_sync(
            _FakeClient(fail=rejected), cache_path=tmp_path / "cache.db",
        )
        assert result["failure_class"] == "auth"
        assert circuit_state(SITE) is not None

    def test_demo_runs_leave_no_state_behind(self, tmp_path):
        class _Demo(_FakeClient):
            is_demo = True

        run_sync(_Demo(), cache_path=tmp_path / "cache.db")
        assert not syncstate.sync_state_path().exists()


class _NoRequests(_FakeClient):
    def get_courses(self):
        raise AssertionError("no request may be made")


class TestAStateFileThatCannotBeUsed:
    """A record that is there and cannot be had is not "nothing recorded".

    A reader takes it for a closed circuit, and nothing can be recorded
    in it, so a token the site has just rejected never opens the circuit
    and every scheduled run goes back with it. An unattended run does not
    go while it is there; a run somebody started does, and says the
    record is not being kept.
    """

    def _plant(self, body):
        path = syncstate.sync_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return path

    @pytest.mark.parametrize("body", [
        "{bad", "[]", "{}",
        '{"version": 1, "site": {"other": {"circuit_open": true}}}',
    ], ids=["not-json", "list", "empty-object", "misnamed"])
    def test_an_unattended_run_stops_before_the_network(self, tmp_path, body):
        path = self._plant(body)

        result = run_sync(
            _NoRequests(), cache_path=tmp_path / "cache.db", unattended=True,
        )

        assert result["outcome"] == "failed"
        assert result["state_unreadable"] is True
        warning = result["warnings"][0]
        assert str(path) in warning
        assert "worsaga purge --state --yes" in warning
        assert "no request" in warning
        assert path.read_text(encoding="utf-8") == body
        assert not (tmp_path / "cache.db").exists()

    def test_the_command_line_says_it_paused_not_that_it_fetched_nothing(
        self, tmp_path, monkeypatch, capsys,
    ):
        """A scheduled 'worsaga sync --unattended' made no request at all."""
        from worsaga import cli

        self._plant("{bad")
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cache.db"))
        monkeypatch.setattr(cli, "_client", lambda args: _NoRequests())

        with pytest.raises(SystemExit) as exc:
            cli.main(["sync", "--unattended"])

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "nothing could be fetched" not in err
        assert "paused" in err
        assert "worsaga purge --state --yes" in err

    def test_one_that_cannot_be_opened_stops_it_too(self, tmp_path, monkeypatch):
        path = self._plant('{"version": 1, "sites": {}}')

        def refusing(file, *args, **kwargs):
            if str(file) == str(path):
                raise PermissionError(13, "Permission denied")
            return open(file, *args, **kwargs)

        monkeypatch.setattr(syncstate, "open", refusing, raising=False)
        result = run_sync(
            _NoRequests(), cache_path=tmp_path / "cache.db", unattended=True,
        )
        monkeypatch.delattr(syncstate, "open")

        assert result["outcome"] == "failed"
        assert result["state_unreadable"] is True
        assert "could not be read" in result["warnings"][0]

    def test_a_run_somebody_started_goes_ahead_and_says_so(
        self, tmp_path, caplog,
    ):
        path = self._plant("{bad")

        with caplog.at_level("WARNING", logger="worsaga.syncstate"):
            result = run_sync(_FakeClient(), cache_path=tmp_path / "cache.db")

        assert result["outcome"] == "success"
        assert path.read_text(encoding="utf-8") == "{bad"
        assert str(path) in caplog.text
        assert "worsaga purge --state --yes" in caplog.text

    def test_unattended_runs_go_again_once_it_is_gone(self, tmp_path):
        path = self._plant("{bad")
        cache_path = tmp_path / "cache.db"
        assert run_sync(
            _NoRequests(), cache_path=cache_path, unattended=True,
        )["outcome"] == "failed"

        path.unlink()

        result = run_sync(_FakeClient(), cache_path=cache_path, unattended=True)
        assert result["outcome"] == "success"
        assert "state_unreadable" not in result

    @pytest.mark.parametrize("body", ["", "  \n", '{"version": 1, "sites": {}}'])
    def test_a_file_holding_nothing_or_the_record_is_no_reason_to_stop(
        self, tmp_path, body,
    ):
        """Guards the guard."""
        self._plant(body)
        result = run_sync(
            _FakeClient(), cache_path=tmp_path / "cache.db", unattended=True,
        )
        assert result["outcome"] == "success"

    @pytest.mark.parametrize("below", ["", "deeper"])
    def test_a_file_where_its_folder_should_be_is_a_problem(
        self, tmp_path, monkeypatch, below,
    ):
        blocker = tmp_path / "a-file"
        blocker.write_text("x", encoding="utf-8")
        state_dir = blocker / below if below else blocker
        monkeypatch.setenv("WORSAGA_STATE_DIR", str(state_dir))

        problem = syncstate.state_problem()

        assert problem is not None
        assert "not a folder but a file" in problem
        assert blocker.read_text(encoding="utf-8") == "x"

    @pytest.mark.parametrize("error", [
        NotADirectoryError(20, "Not a directory"),
        FileNotFoundError(2, "The system cannot find the path specified"),
    ], ids=["posix", "windows"])
    def test_each_system_s_way_of_saying_so_reads_the_same(
        self, tmp_path, monkeypatch, error,
    ):
        """What each system raises for a path through a file, either here."""
        blocker = tmp_path / "a-file"
        blocker.write_text("x", encoding="utf-8")
        monkeypatch.setenv("WORSAGA_STATE_DIR", str(blocker))
        path = syncstate.sync_state_path()
        real_lstat = os.lstat

        def looking(file, *args, **kwargs):
            if str(file) == str(path):
                raise error
            return real_lstat(file, *args, **kwargs)

        # Where the file is first looked at, which is before it is opened.
        monkeypatch.setattr(syncstate.os, "lstat", looking)
        try:
            problem = syncstate.state_problem()
        finally:
            monkeypatch.setattr(syncstate.os, "lstat", real_lstat)

        assert problem is not None
        assert "not a folder but a file" in problem

    def test_what_is_not_a_regular_file_is_never_opened(
        self, tmp_path, monkeypatch,
    ):
        """A pipe opened for reading waits for a writer that may never
        come; a folder stands in for one here, on every system. It is
        looked at and refused, by a reader and by a writer, unopened."""
        import pathlib

        path = syncstate.sync_state_path()
        path.mkdir(parents=True)
        opened = []
        real_open, real_read_bytes = open, pathlib.Path.read_bytes

        def opening(file, *args, **kwargs):
            if str(file) == str(path):
                opened.append(file)
            return real_open(file, *args, **kwargs)

        def reading(self):
            if str(self) == str(path):
                opened.append(self)
            return real_read_bytes(self)

        monkeypatch.setattr(syncstate, "open", opening, raising=False)
        monkeypatch.setattr(pathlib.Path, "read_bytes", reading)

        problem = syncstate.state_problem()
        circuit = syncstate.circuit_state(SITE)
        record_outcome(SITE, "skipped", skipped_reason=SKIPPED_BUSY)
        record_outcome(SITE, "failed", failure_class="auth")

        assert problem is not None and "not a regular file" in problem
        assert circuit is None
        assert opened == []
        assert path.is_dir()

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")
    def test_a_named_pipe_pauses_an_unattended_run_rather_than_hanging_it(
        self, tmp_path,
    ):
        import threading

        path = syncstate.sync_state_path()
        path.parent.mkdir(parents=True)
        os.mkfifo(path)
        problems = []
        look = threading.Thread(
            target=lambda: problems.append(syncstate.state_problem()), daemon=True,
        )
        look.start()
        look.join(timeout=10)

        assert not look.is_alive(), "the state file was opened, and waited on"
        assert problems and "not a regular file" in problems[0]

    def test_a_sync_somebody_starts_says_a_linked_file_was_not_written(
        self, tmp_path, caplog,
    ):
        """The link reads as a good record, and the writer refuses it: the
        run goes, and says its outcome was not recorded, as it says for a
        file that cannot be read."""
        target = self._link(tmp_path, to_a_record=True)
        before = target.read_bytes()

        with caplog.at_level(logging.WARNING, logger="worsaga.syncstate"):
            result = run_sync(_FakeClient(), cache_path=tmp_path / "cache.db")

        assert result["outcome"] == "success"
        said = [r.getMessage() for r in caplog.records if r.name == "worsaga.syncstate"]
        assert any(
            "was not recorded" in line and "symbolic link" in line for line in said
        ), said
        assert target.read_bytes() == before

    @staticmethod
    def _link(tmp_path, *, to_a_record):
        """``syncstate.json`` as a symbolic link, to a good record or nothing."""
        target = tmp_path / "elsewhere.json"
        if to_a_record:
            target.write_text('{"version": 1, "sites": {}}', encoding="utf-8")
        path = syncstate.sync_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.symlink_to(target)
        except (OSError, NotImplementedError):
            pytest.skip("this environment cannot create symbolic links")
        return target

    @pytest.mark.parametrize("to_a_record", [True, False], ids=["to-a-record", "dangling"])
    def test_a_link_in_its_place_is_one_nothing_can_be_recorded_in(
        self, tmp_path, to_a_record,
    ):
        # The private writer refuses a link, so a rejected token could
        # never be recorded through it, however well it reads.
        target = self._link(tmp_path, to_a_record=to_a_record)
        before = target.read_bytes() if to_a_record else None

        problem = syncstate.state_problem()
        result = run_sync(
            _NoRequests(), cache_path=tmp_path / "cache.db", unattended=True,
        )

        assert problem is not None
        assert "symbolic link" in problem
        assert result["outcome"] == "failed"
        assert result["state_unreadable"] is True
        if to_a_record:
            assert target.read_bytes() == before
        else:
            assert not target.exists()

    def test_a_link_made_while_the_lock_is_taken_stops_the_run_too(
        self, tmp_path, monkeypatch,
    ):
        """The look under the sync lock applies the same rule."""
        from worsaga import sync as sync_module

        real_acquire = sync_module.SyncLock.acquire
        state_lock = syncstate.state_lock_path()
        link = self._link

        def acquire(lock):
            if lock.path != state_lock and not syncstate.sync_state_path().is_symlink():
                link(tmp_path, to_a_record=True)
            return real_acquire(lock)

        monkeypatch.setattr(sync_module.SyncLock, "acquire", acquire)
        client = _CountingClient()

        result = run_sync(client, cache_path=tmp_path / "cache.db", unattended=True)

        assert result["outcome"] == "failed"
        assert result["state_unreadable"] is True
        assert client.course_fetches == 0

    def test_a_state_folder_not_made_yet_is_no_reason_to_stop(
        self, tmp_path, monkeypatch,
    ):
        """Guards the guard: the first sync on a machine finds no folder."""
        monkeypatch.setenv(
            "WORSAGA_STATE_DIR", str(tmp_path / "not-yet" / "made"),
        )
        assert syncstate.state_problem() is None
        result = run_sync(
            _FakeClient(), cache_path=tmp_path / "cache.db", unattended=True,
        )
        assert result["outcome"] == "success"
        assert read_site_state(SITE)["last_outcome"] == "success"

    def test_a_run_an_agent_asks_for_stops_too(self, tmp_path):
        path = self._plant("{bad")
        client = _CountingClient()

        result = run_sync(
            client, cache_path=tmp_path / "cache.db",
            pause_on_unusable_state=True,
        )

        assert result["outcome"] == "failed"
        assert result["state_unreadable"] is True
        assert client.course_fetches == 0
        assert path.read_text(encoding="utf-8") == "{bad"

    def test_an_agent_s_run_still_goes_through_an_open_circuit(self, tmp_path):
        """Guards the guard: a sync that works is what closes the circuit."""
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        client = _CountingClient()

        result = run_sync(
            client, cache_path=tmp_path / "cache.db",
            pause_on_unusable_state=True,
        )

        assert result["outcome"] == "success"
        assert client.course_fetches == 1
        assert circuit_state(SITE) is None

    def test_an_agent_s_run_reads_the_file_again_under_the_lock(
        self, tmp_path, monkeypatch,
    ):
        """Spoiled while the run takes the sync lock: it is seen there."""
        from worsaga import sync as sync_module

        real_acquire = sync_module.SyncLock.acquire
        state_lock = syncstate.state_lock_path()

        def acquire(self):
            if self.path != state_lock:
                state_file = syncstate.sync_state_path()
                state_file.parent.mkdir(parents=True, exist_ok=True)
                state_file.write_text("{bad", encoding="utf-8")
            return real_acquire(self)

        monkeypatch.setattr(sync_module.SyncLock, "acquire", acquire)
        client = _CountingClient()

        result = run_sync(
            client, cache_path=tmp_path / "cache.db",
            pause_on_unusable_state=True,
        )

        assert result["state_unreadable"] is True
        assert client.course_fetches == 0

    def test_a_watch_cycle_is_refused_the_same_way(self, tmp_path):
        from worsaga.watch import run_watch

        self._plant("{bad")
        seen = []
        summary = run_watch(
            _NoRequests(), cache_path=tmp_path / "cache.db",
            interval_seconds=60, max_cycles=1, on_cycle=seen.append,
            sleep_fn=lambda _seconds: None,
        )
        assert summary["failures"] == 1
        assert seen[0]["state_unreadable"] is True


# ── The lock in run_sync ───────────────────────────────────────────


class TestRunSyncLock:
    def test_a_second_run_is_skipped_not_duplicated(self, tmp_path):
        from worsaga.synclock import SyncLock

        cache_path = tmp_path / "cache.db"
        holder = SyncLock(SITE, cache_path)
        assert holder.acquire()
        try:
            class _Exploding(_FakeClient):
                def get_courses(self):
                    raise AssertionError("must not fetch while locked")

            result = run_sync(_Exploding(), cache_path=cache_path)
        finally:
            holder.release()

        assert result["outcome"] == "skipped"
        assert result["skipped_reason"] == "sync_in_progress"
        assert "already running" in result["warnings"][0]

    def test_a_skipped_run_does_not_disturb_the_failure_streak(self, tmp_path):
        from worsaga.synclock import SyncLock

        record_outcome(SITE, "failed", failure_class="network", now=10)
        cache_path = tmp_path / "cache.db"
        holder = SyncLock(SITE, cache_path)
        holder.acquire()
        try:
            run_sync(_FakeClient(), cache_path=cache_path)
        finally:
            holder.release()
        assert read_site_state(SITE)["consecutive_failures"] == 1

    def test_a_skip_remembers_why_until_a_run_goes(self, tmp_path):
        from worsaga.synclock import SyncLock

        cache_path = tmp_path / "cache.db"
        holder = SyncLock(SITE, cache_path)
        holder.acquire()
        try:
            run_sync(_FakeClient(), cache_path=cache_path)
        finally:
            holder.release()
        assert read_site_state(SITE)["skipped_reason"] == "sync_in_progress"
        run_sync(_FakeClient(), cache_path=cache_path)
        # The reason describes the latest run only; it must not outlive it.
        assert "skipped_reason" not in read_site_state(SITE)

    def test_the_lock_is_released_after_a_normal_run(self, tmp_path):
        from worsaga.synclock import lock_path

        cache_path = tmp_path / "cache.db"
        run_sync(_FakeClient(), cache_path=cache_path)
        assert not lock_path(SITE, cache_path).exists()

    def test_the_lock_is_released_when_the_run_raises(self, tmp_path):
        from worsaga.synclock import lock_path

        cache_path = tmp_path / "cache.db"

        class _Unsafe(_FakeClient):
            def get_courses(self):
                raise MoodleWriteAttemptError("blocked")

        with pytest.raises(MoodleWriteAttemptError):
            run_sync(_Unsafe(), cache_path=cache_path)
        # A lock left behind by an exception would block every later sync
        # for the whole TTL.
        assert not lock_path(SITE, cache_path).exists()

    def test_demo_runs_take_no_lock(self, tmp_path):
        from worsaga.synclock import lock_path

        class _Demo(_FakeClient):
            is_demo = True

        cache_path = tmp_path / "cache.db"
        run_sync(_Demo(), cache_path=cache_path)
        assert not lock_path(SITE, cache_path).exists()


class _CountingClient(_FakeClient):
    """Counts course-list fetches: the first request any sync makes."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.course_fetches = 0

    def get_courses(self):
        self.course_fetches += 1
        return super().get_courses()


@pytest.fixture()
def no_lock_files(monkeypatch):
    """The lock directory is broken: no lock file can be created in it."""
    from worsaga import synclock

    def _refuse(*args, **kwargs):
        raise PermissionError("read-only volume")

    monkeypatch.setattr(synclock, "open_new_private_file", _refuse)


class TestLockThatCannotBeCreated:
    """Who is asking decides: a person runs unlocked, a schedule skips.

    The state lock that guards ``syncstate.json`` is made of the same
    class and fails the same way under this fixture; it is advisory, so
    the outcome is still recorded, which is part of what these check.
    """

    def test_an_unattended_run_is_skipped_and_makes_no_request(
        self, tmp_path, no_lock_files,
    ):
        client = _CountingClient()
        cache_path = tmp_path / "cache.db"
        result = run_sync(client, cache_path=cache_path, unattended=True)
        assert result["outcome"] == "skipped"
        assert result["skipped_reason"] == "lock_unavailable"
        assert client.course_fetches == 0
        # A run that is not happening must not bring the store into being.
        assert not cache_path.exists()
        # The one warning is the reason, worded for somebody to act on.
        (reason,) = result["warnings"]
        assert str(tmp_path) in reason
        assert "read-only volume" in reason
        assert "unattended run was skipped" in reason
        assert "already running" not in reason

    def test_a_manual_run_warns_and_goes_ahead(
        self, tmp_path, no_lock_files, caplog,
    ):
        client = _CountingClient()
        with caplog.at_level("WARNING", logger="worsaga.synclock"):
            result = run_sync(client, cache_path=tmp_path / "cache.db")
        # A person at the keyboard is not blocked by a broken directory.
        assert result["outcome"] == "success"
        assert client.course_fetches == 1
        assert "Running without it" in caplog.text

    def test_the_skip_is_not_a_failure_and_opens_nothing(
        self, tmp_path, no_lock_files,
    ):
        record_outcome(SITE, "failed", failure_class="network", now=10)
        before = read_site_state(SITE)
        for _ in range(5):
            run_sync(
                _CountingClient(), cache_path=tmp_path / "cache.db",
                unattended=True,
            )
        state = read_site_state(SITE)
        assert state["last_outcome"] == "skipped"
        assert state["skipped_reason"] == "lock_unavailable"
        # However many cycles are skipped, the streak, the class and the
        # circuit are exactly where the last real run left them.
        assert state["consecutive_failures"] == before["consecutive_failures"]
        assert state["failure_class"] == before["failure_class"]
        assert state["circuit_open"] is False
        assert circuit_state(SITE) is None

    def test_an_open_circuit_is_answered_before_the_lock_is_tried(
        self, tmp_path, no_lock_files,
    ):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        result = run_sync(
            _CountingClient(), cache_path=tmp_path / "cache.db",
            unattended=True,
        )
        # The circuit is consulted first, so this run is refused by it
        # and never reaches the lock: a failed run, not a skipped one.
        assert result["outcome"] == "failed"
        assert result["circuit_open"] is True
        assert circuit_state(SITE) is not None

    @pytest.mark.parametrize("reason", ["lock_unavailable", "sync_in_progress"])
    def test_recording_a_skip_leaves_an_open_circuit_open(self, reason):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        state = record_outcome(SITE, "skipped", skipped_reason=reason, now=20)
        assert state["circuit_open"] is True
        assert state["failure_class"] == "auth"
        assert state["consecutive_failures"] == 1
        assert state["skipped_reason"] == reason
        assert circuit_state(SITE) is not None

    def test_an_unknown_reason_is_not_stored(self):
        state = record_outcome(
            SITE, "skipped", skipped_reason="because", now=10,
        )
        assert "skipped_reason" not in state
        assert "skipped_reason" not in read_site_state(SITE)

    def test_a_reason_is_only_kept_for_a_skipped_run(self):
        state = record_outcome(
            SITE, "failed", failure_class="network",
            skipped_reason="lock_unavailable", now=10,
        )
        assert "skipped_reason" not in state


class TestTheCircuitMessageCountsSyncsNotRejections:
    def test_a_timeout_after_a_rejection_is_not_a_second_rejection(self):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        record_outcome(SITE, "failed", failure_class="network", now=20)
        message = syncstate.circuit_message(circuit_state(SITE))
        # One token was rejected, once. Two syncs failed.
        assert "authentication failures" not in message
        assert "Moodle rejected the credentials; 2 failed syncs in a row" in message

    def test_the_other_circuit_class_replaces_the_recorded_one(self):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        state = record_outcome(
            SITE, "failed", failure_class="service_disabled", now=20,
        )
        # Open either way, and for the newer reason.
        assert state["circuit_open"] is True
        assert state["failure_class"] == "service_disabled"
        assert "web-service access" in syncstate.circuit_message(state)


class TestASkipIsNotWrittenOverAnotherWriter:
    """A skip is the one outcome not worth waiting for.

    It asks for the state lock once. A skipped run has nothing that must
    be kept, and written around the lock it can replace a decision the
    holder was in the middle of recording.
    """

    @pytest.fixture
    def busy_state_lock(self, monkeypatch):
        from worsaga.synclock import SyncLock

        holder = SyncLock(
            "worsaga-syncstate", syncstate.sync_state_path(),
            path=syncstate.state_lock_path(),
            ttl_seconds=syncstate.STATE_LOCK_TTL_SECONDS,
        )
        assert holder.acquire() is True
        monkeypatch.setattr(syncstate, "_LOCK_ATTEMPTS", 1)
        yield holder
        holder.release()

    def test_a_skip_is_dropped_while_the_lock_is_held(self, busy_state_lock):
        # The other process read an open circuit and is about to write
        # that it is closed. Whatever the skip writes here, it writes
        # from the same stale read.
        path = syncstate.sync_state_path()
        before = path.read_bytes() if path.exists() else None
        state = record_outcome(
            SITE, "skipped", skipped_reason="lock_unavailable", now=30,
        )
        after = path.read_bytes() if path.exists() else None
        assert after == before
        # Still computed for the caller, which is told what it asked.
        assert state["last_outcome"] == "skipped"

    def test_it_cannot_put_back_a_circuit_the_holder_just_closed(
        self, busy_state_lock, monkeypatch,
    ):
        path = syncstate.sync_state_path()
        # The two records, made while nobody holds the lock.
        busy_state_lock.release()
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        open_circuit = path.read_bytes()
        record_outcome(SITE, "success", now=20)
        closed_circuit = path.read_bytes()
        assert busy_state_lock.acquire() is True
        path.write_bytes(open_circuit)
        real_read = syncstate._load_sites

        def read_then_be_overtaken(target=None):
            stale = real_read(target)
            # The holder commits its success just after this read.
            path.write_bytes(closed_circuit)
            return stale

        monkeypatch.setattr(syncstate, "_load_sites", read_then_be_overtaken)
        record_outcome(SITE, "skipped", skipped_reason="sync_in_progress", now=30)
        monkeypatch.setattr(syncstate, "_load_sites", real_read)
        assert circuit_state(SITE) is None
        assert read_site_state(SITE)["last_outcome"] == "success"

    def test_a_skip_is_recorded_where_no_lock_can_be_made(self, no_lock_files):
        # Nobody else holds a lock there either, so there is no writer
        # to write over, and the reason is worth having.
        record_outcome(SITE, "skipped", skipped_reason="lock_unavailable", now=5)
        assert read_site_state(SITE)["skipped_reason"] == "lock_unavailable"


class TestARunThatWentIsNotWrittenOver:
    """The roles above, reversed: the skipped run is the one with the lock.

    It has taken the state lock, read the state, passed every check, and
    is about to replace the file when it stalls. The run that went cannot
    have the lock. Whatever it wrote without it, the skip's replacement
    would land on top of the moment it resumed.
    """

    @staticmethod
    def _outcomes_written(monkeypatch, pause=None):
        """Record the outcome each write carries; *pause* runs before one."""
        real_write = syncstate.write_private_file
        written: list[str] = []

        def write(path, data):
            if pause is not None:
                pause(json.loads(data)["sites"][SITE]["last_outcome"])
            written.append(json.loads(data)["sites"][SITE]["last_outcome"])
            return real_write(path, data)

        monkeypatch.setattr(syncstate, "write_private_file", write)
        return written

    def test_a_run_that_cannot_have_the_lock_writes_nothing_and_says_so(
        self, monkeypatch, caplog,
    ):
        import threading

        # The run that went gives up after a few attempts here; how long
        # it really waits is the next tests' subject.
        monkeypatch.setattr(syncstate, "_LOCK_ATTEMPTS", 3)
        monkeypatch.setattr(syncstate.time, "sleep", lambda seconds: None)
        record_outcome(SITE, "success", now=10)
        rejected: list[dict] = []

        def stall_before_replacing(outcome):
            if outcome != "skipped" or rejected:
                return
            # Another process: a process lock of its own, and the file
            # lock is held by the skip that is about to write.
            monkeypatch.setattr(syncstate, "_process_lock", threading.Lock())
            with caplog.at_level("WARNING", logger="worsaga.syncstate"):
                rejected.append(record_outcome(
                    SITE, "failed", failure_class="auth", now=20,
                ))

        written = self._outcomes_written(monkeypatch, stall_before_replacing)
        record_outcome(SITE, "skipped", skipped_reason="sync_in_progress", now=30)

        # Told what it asked, and the rejection was never put where the
        # skip's replacement would land on it a moment later.
        assert rejected and rejected[0]["circuit_open"] is True
        assert written == ["skipped"]
        assert any(
            "(failed: auth) was not recorded" in record.getMessage()
            for record in caplog.records
        )
        # The record is the one made under the lock.
        assert read_site_state(SITE)["last_outcome"] == "skipped"

    def test_a_run_that_waits_records_on_top_of_what_the_skip_wrote(
        self, monkeypatch,
    ):
        import threading

        record_outcome(SITE, "success", now=10)
        stalled, resume = threading.Event(), threading.Event()

        def stall_before_replacing(outcome):
            if outcome == "skipped":
                stalled.set()
                assert resume.wait(10)

        written = self._outcomes_written(monkeypatch, stall_before_replacing)
        skip = threading.Thread(target=lambda: record_outcome(
            SITE, "skipped", skipped_reason="sync_in_progress", now=30,
        ))
        skip.start()
        assert stalled.wait(10)
        waits: list[float] = []

        def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 5:
                # The skip resumes, writes, and lets go of the lock.
                resume.set()
                skip.join(10)

        monkeypatch.setattr(syncstate.time, "sleep", sleep)
        # Another process: a process lock of its own.
        monkeypatch.setattr(syncstate, "_process_lock", threading.Lock())
        try:
            record_outcome(SITE, "failed", failure_class="auth", now=20)
        finally:
            resume.set()
            skip.join(10)
        assert not skip.is_alive()
        assert len(waits) == 5
        # Read again under the lock, so the skip's write is merged into,
        # not lost and not written over with a snapshot from before it.
        assert written == ["skipped", "failed"]
        state = read_site_state(SITE)
        assert state["last_outcome"] == "failed"
        assert state["circuit_open"] is True
        assert "skipped_reason" not in state

    def test_a_run_that_went_waits_for_the_lock_instead_of_writing_around_it(
        self, monkeypatch,
    ):
        from worsaga.synclock import SyncLock

        holder = SyncLock(
            "worsaga-syncstate", syncstate.sync_state_path(),
            path=syncstate.state_lock_path(),
            ttl_seconds=syncstate.STATE_LOCK_TTL_SECONDS,
        )
        assert holder.acquire() is True
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            # Held through twenty retries: far longer than the critical
            # section ever takes, and longer than writers used to wait.
            if len(waits) == 20:
                holder.release()

        monkeypatch.setattr(syncstate.time, "sleep", sleep)
        lock_file = syncstate.state_lock_path()
        real_write = syncstate.write_private_file
        lock_at_write = []

        def write(path, data):
            lock_at_write.append(json.loads(lock_file.read_text("utf-8")))
            return real_write(path, data)

        monkeypatch.setattr(syncstate, "write_private_file", write)
        try:
            record_outcome(SITE, "failed", failure_class="auth", now=1)
        finally:
            holder.release()
        # Written once, under a lock of its own and not the holder's.
        (held,) = lock_at_write
        assert held["token"] != holder._token
        assert len(waits) == 20
        assert read_site_state(SITE)["circuit_open"] is True

    def test_a_skip_does_not_wait_for_the_lock(self, monkeypatch):
        from worsaga.synclock import SyncLock

        holder = SyncLock(
            "worsaga-syncstate", syncstate.sync_state_path(),
            path=syncstate.state_lock_path(),
            ttl_seconds=syncstate.STATE_LOCK_TTL_SECONDS,
        )
        assert holder.acquire() is True
        waits = []
        monkeypatch.setattr(syncstate.time, "sleep", waits.append)
        try:
            record_outcome(
                SITE, "skipped", skipped_reason="sync_in_progress", now=5,
            )
        finally:
            holder.release()
        # Nothing it would write is worth holding anybody up for.
        assert waits == []
        assert read_site_state(SITE) == {}


class TestARejectionIsRecordedWhateverTheCacheDoes:
    """What a run found out must reach the record even if the cache fails.

    The credential circuit is opened by the record of a failed run. A run
    whose token was rejected and whose cache then could not be opened used
    to leave as an exception, with no record, so the next unattended run
    presented the same token again.
    """

    REJECTED = MoodleRequestError("Invalid token", errorcode="invalidtoken")

    def _broken_cache(self, monkeypatch):
        from worsaga import sync as sync_module

        opened = []

        def refuse(path=None, *args, **kwargs):
            opened.append(path)
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(sync_module, "CacheStore", refuse)
        return opened

    def _never_verified(self):
        """A client whose token is rejected before it learns who it is.

        Which is what a revoked token looks like: the first call is the
        one that would have verified the account, and it fails.
        """
        class _NeverVerified(_FakeClient):
            verified_userid = None

        return _NeverVerified(fail=self.REJECTED)

    def test_a_rejected_token_opens_the_circuit_without_the_cache(
        self, tmp_path, monkeypatch,
    ):
        opened = self._broken_cache(monkeypatch)
        result = run_sync(
            self._never_verified(), cache_path=tmp_path / "cache.db",
        )
        assert result["outcome"] == "failed"
        assert result["failure_class"] == "auth"
        assert circuit_state(SITE) is not None
        # No account to file anything under, so nothing to open it for.
        assert opened == []

    def test_a_rejection_after_the_account_was_verified_is_recorded_too(
        self, tmp_path, monkeypatch,
    ):
        # The token was withdrawn partway: the account is known, every
        # fetch was refused. This run does go to the cache, to record
        # that the account exists, and the cache failing must not cost
        # the verdict.
        opened = self._broken_cache(monkeypatch)
        result = run_sync(
            _FakeClient(fail=self.REJECTED), cache_path=tmp_path / "cache.db",
        )
        assert len(opened) == 1
        assert result["outcome"] == "failed"
        assert result["failure_class"] == "auth"
        assert circuit_state(SITE) is not None

    def test_a_verified_account_that_fetched_nothing_is_still_recorded_in_the_cache(
        self, tmp_path,
    ):
        # Ending early for every run that fetched nothing would be
        # simpler, and would leave the cache not knowing this account
        # exists. A reader with no identity of its own relies on that to
        # tell one account's rows from the only rows there are.
        from worsaga.cache import CacheStore
        from worsaga.principal import scope_key

        cache_path = tmp_path / "cache.db"
        result = run_sync(
            _FakeClient(fail=OSError("network down")), cache_path=cache_path,
        )
        assert result["outcome"] == "failed"
        with CacheStore(cache_path) as store:
            assert store.get_principal(scope_key(SITE, 4242)) == 4242

    def test_the_next_unattended_run_makes_no_request(
        self, tmp_path, monkeypatch,
    ):
        self._broken_cache(monkeypatch)
        run_sync(_FakeClient(fail=self.REJECTED), cache_path=tmp_path / "cache.db")
        client = _CountingClient()
        result = run_sync(
            client, cache_path=tmp_path / "cache.db", unattended=True,
        )
        assert result["circuit_open"] is True
        assert client.course_fetches == 0

    def test_a_cache_that_will_not_open_is_a_failed_run_not_a_crash(
        self, tmp_path, monkeypatch,
    ):
        from worsaga.synclock import lock_path

        opened = self._broken_cache(monkeypatch)
        cache_path = tmp_path / "cache.db"
        result = run_sync(_FakeClient(), cache_path=cache_path)
        assert len(opened) == 1
        assert result["outcome"] == "failed"
        # Fetched, and could not be written: not a Moodle that was down.
        assert result["write_refused"] is True
        assert any(
            "the cache could not be opened (Permission denied)" in warning
            for warning in result["warnings"]
        )
        assert read_site_state(SITE)["last_outcome"] == "failed"
        assert not lock_path(SITE, cache_path).exists()

    def test_a_directory_that_is_really_broken(self, tmp_path):
        # Not a patched opener: the cache's directory is a file, so the
        # lock, the cache and anything else there all fail for real.
        blocker = tmp_path / "not-a-directory"
        blocker.write_text("x", encoding="utf-8")
        cache_path = blocker / "cache.db"

        unattended = _CountingClient()
        skipped = run_sync(unattended, cache_path=cache_path, unattended=True)
        assert skipped["outcome"] == "skipped"
        assert skipped["skipped_reason"] == "lock_unavailable"
        assert unattended.course_fetches == 0
        assert read_site_state(SITE)["skipped_reason"] == "lock_unavailable"

        # By hand it gets past the lock and is stopped by the cache, as
        # an outcome and a reason rather than an exception.
        manual = run_sync(_FakeClient(), cache_path=cache_path)
        assert manual["outcome"] == "failed"
        assert manual["write_refused"] is True
        assert read_site_state(SITE)["last_outcome"] == "failed"

    SERVICE_OFF = MoodleRequestError("off", errorcode="servicenotavailable")

    @pytest.fixture
    def a_full_disk(self, monkeypatch):
        """Every new SQLite connection may hold one page and no more.

        Creating the cache's tables needs more than that, so this is a
        disk that fills up while the schema is being written.
        """
        import sqlite3

        real_connect = sqlite3.connect

        def connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.execute("PRAGMA max_page_count = 1")
            return conn

        monkeypatch.setattr(sqlite3, "connect", connect)

    @pytest.fixture
    def a_writer_that_will_not_let_go(self, monkeypatch):
        """Another connection takes the write lock just before the sync does.

        It keeps it for longer than the (shortened) busy timeout, so the
        sync's own ``BEGIN IMMEDIATE`` is refused, the way it is when
        another process holds a write transaction open.
        """
        import sqlite3

        from worsaga import cache as cache_module

        monkeypatch.setattr(cache_module, "_BUSY_TIMEOUT_MS", 50)
        real_begin = CacheStore.begin_immediate
        holders = []

        def begin_immediate(self):
            holder = sqlite3.connect(self.path, isolation_level=None)
            holder.execute("BEGIN IMMEDIATE")
            holders.append(holder)
            return real_begin(self)

        monkeypatch.setattr(CacheStore, "begin_immediate", begin_immediate)
        yield
        for holder in holders:
            holder.execute("ROLLBACK")
            holder.close()

    @pytest.fixture
    def a_commit_that_fails(self, monkeypatch):
        import sqlite3

        def commit(self):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(CacheStore, "commit", commit)

    @pytest.mark.parametrize("rejection, klass", [
        (REJECTED, "auth"), (SERVICE_OFF, "service_disabled"),
    ])
    @pytest.mark.parametrize("failing", [
        "a_full_disk", "a_writer_that_will_not_let_go", "a_commit_that_fails",
    ])
    def test_a_storage_error_in_the_cache_does_not_lose_the_rejection(
        self, request, tmp_path, failing, rejection, klass,
    ):
        # The account was verified and every fetch was then refused, so
        # the run goes to the cache to record that the account exists.
        # The cache failing there, at any step, must still leave the
        # verdict where the next unattended run will read it.
        from worsaga.synclock import lock_path

        request.getfixturevalue(failing)
        cache_path = tmp_path / "cache.db"
        result = run_sync(_FakeClient(fail=rejection), cache_path=cache_path)
        assert result["outcome"] == "failed"
        assert result["failure_class"] == klass
        assert result["write_refused"] is True
        assert any(
            "nothing was written to the local cache" in warning
            for warning in result["warnings"]
        )
        state = read_site_state(SITE)
        assert state["circuit_open"] is True
        assert state["failure_class"] == klass
        assert circuit_state(SITE) is not None
        assert not lock_path(SITE, cache_path).exists()

    def test_what_a_failed_commit_left_is_rolled_back(
        self, tmp_path, a_commit_that_fails,
    ):
        from worsaga.principal import scope_key

        cache_path = tmp_path / "cache.db"
        run_sync(_FakeClient(fail=self.REJECTED), cache_path=cache_path)
        # The account was bound inside the transaction that did not
        # commit; the store must not have kept half of it.
        with CacheStore(cache_path) as store:
            assert store.get_principal(scope_key(SITE, 4242)) is None

    def test_a_store_that_will_not_close_after_its_commit_keeps_the_run(
        self, tmp_path, monkeypatch,
    ):
        import sqlite3

        real_close = CacheStore.close

        def close(self):
            real_close(self)
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(CacheStore, "close", close)
        result = run_sync(_FakeClient(), cache_path=tmp_path / "cache.db")
        # The rows were committed before the handle failed to close, so
        # this run synced, and it is recorded once, as that.
        assert result["outcome"] == "success"
        assert "write_refused" not in result
        state = read_site_state(SITE)
        assert state["last_outcome"] == "success"
        assert state["consecutive_failures"] == 0

    @pytest.mark.parametrize("cache_beside_state", [True, False],
                             ids=["shared-directory", "separate-cache"])
    def test_a_broken_state_directory_too_still_ends_in_an_outcome(
        self, tmp_path, monkeypatch, cache_beside_state,
    ):
        # Shared is the default layout: cache, lock and sync state in one
        # directory. Separate is a cache that can still be written, which
        # must not let an unattended run go where nothing can be recorded.
        blocker = tmp_path / "not-a-directory"
        blocker.write_text("x", encoding="utf-8")
        monkeypatch.setenv("WORSAGA_STATE_DIR", str(blocker))
        cache_path = (
            blocker / "cache.db" if cache_beside_state
            else tmp_path / "cache" / "cache.db"
        )
        client = _CountingClient()
        result = run_sync(client, cache_path=cache_path, unattended=True)
        assert result["outcome"] == "failed"
        assert result["state_unreadable"] is True
        assert client.course_fetches == 0
        assert "not a folder but a file" in result["warnings"][0]
        assert not cache_path.exists()
        # Nowhere to record it, which is why status cannot show it.
        assert read_site_state(SITE) == {}


class TestTheCircuitIsReadAgainUnderTheLock:
    def test_a_verdict_recorded_while_taking_the_lock_is_honoured(
        self, tmp_path, monkeypatch,
    ):
        # The sync that held the lock a moment ago was the one told the
        # token is no good: its record lands between this run's first
        # look at the circuit and its taking the lock.
        from worsaga import sync as sync_module
        from worsaga.synclock import lock_path

        real_acquire = sync_module.SyncLock.acquire
        state_lock = syncstate.state_lock_path()

        def acquire(self):
            # The state file's own lock is made of the same class.
            if self.path != state_lock:
                record_outcome(SITE, "failed", failure_class="auth", now=10)
            return real_acquire(self)

        monkeypatch.setattr(sync_module.SyncLock, "acquire", acquire)
        client = _CountingClient()
        cache_path = tmp_path / "cache.db"
        result = run_sync(client, cache_path=cache_path, unattended=True)
        assert result["outcome"] == "failed"
        assert result["circuit_open"] is True
        assert client.course_fetches == 0
        # Refused from inside the locked region, and the lock given back.
        assert not lock_path(SITE, cache_path).exists()
        # A refusal is not a run: the streak is the other sync's one.
        assert read_site_state(SITE)["consecutive_failures"] == 1

    def test_a_run_somebody_started_still_goes(self, tmp_path, monkeypatch):
        record_outcome(SITE, "failed", failure_class="auth", now=10)
        client = _CountingClient()
        result = run_sync(client, cache_path=tmp_path / "cache.db")
        assert result["outcome"] == "success"
        assert client.course_fetches == 1
        assert circuit_state(SITE) is None


class TestLockThatCannotBeCreatedAtTheCli:
    """What `worsaga sync` prints and returns, by hand and scheduled."""

    def _run(self, argv, client):
        with patch.object(cli_module, "_client", return_value=client):
            main(argv)

    def test_the_scheduled_command_is_skipped_and_says_what_to_fix(
        self, capsys, no_lock_files,
    ):
        client = _CountingClient()
        # Exactly what the scheduler runs. Skipped is not failed, so the
        # command returns normally; the reason is on stderr because it is
        # the one skip that needs somebody to do something.
        self._run(["sync", "--quiet", "--unattended"], client)
        captured = capsys.readouterr()
        assert client.course_fetches == 0
        assert "Sync skipped: the sync lock could not be created in" in captured.err
        assert "read-only volume" in captured.err
        assert "another Worsaga sync is already running" not in captured.out
        assert "Synced" not in captured.out

    def test_the_same_command_by_hand_runs(self, capsys, no_lock_files):
        client = _CountingClient()
        self._run(["sync", "--quiet"], client)
        captured = capsys.readouterr()
        assert client.course_fetches == 1
        assert f"Synced {SITE}" in captured.out
        assert "Sync skipped" not in captured.err

    def test_json_carries_the_reason(self, capsys, no_lock_files):
        self._run(["--json", "sync", "--unattended"], _CountingClient())
        payload = json.loads(capsys.readouterr().out)
        assert payload["outcome"] == "skipped"
        assert payload["skipped_reason"] == "lock_unavailable"
        assert "unattended run was skipped" in payload["warnings"][0]

    def test_a_busy_lock_keeps_its_own_wording(self, capsys, tmp_path):
        from worsaga.cache import default_cache_path
        from worsaga.synclock import SyncLock

        holder = SyncLock(SITE, default_cache_path())
        assert holder.acquire()
        try:
            self._run(["sync", "--unattended"], _CountingClient())
        finally:
            holder.release()
        captured = capsys.readouterr()
        assert "another Worsaga sync is already running" in captured.out
        assert "could not be created" not in captured.err
