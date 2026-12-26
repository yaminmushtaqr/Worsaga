"""Tests for watch mode (local sync loop with notifications)."""

import json
import subprocess

import pytest
from unittest.mock import patch

from worsaga import cli as cli_module
from worsaga import notify as notify_mod
from worsaga import synclock
from worsaga import syncstate
from worsaga import watch as watch_mod
from worsaga.cli import main
from worsaga.client import MoodleWriteAttemptError
from worsaga.demo import DemoMoodleClient
from worsaga.watch import (
    MIN_WATCH_INTERVAL,
    notification_text,
    run_watch,
    watch_failed,
)


def _change(kind="new_deadline", title="Problem Set 3", course="ECON101"):
    return {"kind": kind, "title": title, "course_shortname": course}


class TestNotificationText:
    """The default body is counts and course codes; titles are opt-in."""

    def test_single_change(self):
        title, body = notification_text([_change()])
        assert title == "Worsaga: 1 change"
        assert body == "1 in ECON101"

    def test_default_body_omits_change_titles(self):
        changes = [
            _change(title="Problem Set 3", course="ECON101"),
            _change(kind="grade_updated", title="Midterm: 72%", course="ECON101"),
            _change(kind="new_file", title="Lecture 4 slides", course="CS210"),
        ]
        title, body = notification_text(changes)
        assert title == "Worsaga: 3 changes"
        assert body == "2 in ECON101, 1 in CS210"
        for leaked in ("Problem Set 3", "Midterm", "72%", "Lecture 4 slides"):
            assert leaked not in body

    def test_counts_are_deterministic_and_capped(self):
        changes = (
            [_change(course="ECON101")] * 4
            + [_change(course="CS210")] * 3
            + [_change(course="PSY110")] * 2
            + [_change(course="STAT120")]
        )
        _, body = notification_text(changes)
        assert body == "4 in ECON101, 3 in CS210, 2 in PSY110, 1 in other courses"

    def test_change_without_course_is_bucketed_not_titled(self):
        _, body = notification_text([{"kind": "new_file", "title": "Secret"}])
        assert body == "1 in (no course)"
        assert "Secret" not in body

    def test_no_course_bucket_sorts_last_not_alphabetically(self):
        # It is a leftover, not a course. Sorting it by name would let a
        # parenthesis push it ahead of real course codes on a count tie.
        changes = (
            [_change(course="ECON101")] * 2
            + [{"kind": "new_file"}]
            + [_change(course="CS210")]
        )
        _, body = notification_text(changes)
        assert body == "2 in ECON101, 1 in CS210, 1 in (no course)"

    def test_no_course_bucket_sorts_last_even_when_it_is_the_biggest(self):
        changes = [{"kind": "new_file"}] * 5 + [_change(course="ECON101")]
        _, body = notification_text(changes)
        assert body == "1 in ECON101, 5 in (no course)"

    def test_details_restores_titles(self):
        title, body = notification_text([_change()], details=True)
        assert title == "Worsaga: 1 change"
        assert body == "ECON101: new deadline - Problem Set 3"

    def test_details_many_changes_truncated(self):
        changes = [_change(title=f"Item {i}") for i in range(5)]
        title, body = notification_text(changes, details=True)
        assert title == "Worsaga: 5 changes"
        lines = body.split("\n")
        assert len(lines) == 4
        assert lines[-1] == "...and 2 more"

    def test_details_untitled_change(self):
        _, body = notification_text([{"kind": "new_file"}], details=True)
        assert "(untitled)" in body

    def test_a_hidden_no_course_bucket_is_not_called_a_course(self):
        """"(no course)" is a leftover, not a course.

        It sorts last, so it is usually what falls off the end -- and
        summing it into "N in other courses" attributes those changes to
        courses they were never associated with. A bare count says only
        what is true.
        """
        changes = (
            [_change(course="ECON101")] * 4
            + [_change(course="CS210")] * 3
            + [_change(course="PSY110")] * 2
            + [_change(course="STAT120")]
            + [{"kind": "new_file"}]
        )
        _, body = notification_text(changes)
        assert body == "4 in ECON101, 3 in CS210, 2 in PSY110, 2 more"

    def test_a_hidden_tail_of_real_courses_still_names_them_as_courses(self):
        # The contrast: when everything hidden really is a course, the
        # more informative label is the accurate one and stays.
        changes = (
            [_change(course="ECON101")] * 4
            + [_change(course="CS210")] * 3
            + [_change(course="PSY110")] * 2
            + [_change(course="STAT120")]
        )
        _, body = notification_text(changes)
        assert body.endswith("1 in other courses")


class TestNotificationRedaction:
    """Detailed mode reproduces author-written titles, so the boundary
    redacts.

    A discussion title is free text somebody typed, and it can contain a
    link with a credential in it. That text leaves the process as
    subprocess argv, where the CLI's redacting stdout wrapper cannot
    reach it, so `send_notification` redacts it instead.
    """

    TITLE = "See https://site.example/x?token=abcdef1234567890"

    def _changes(self):
        return [_change(
            kind="new_discussion", title=self.TITLE, course="CS210",
        )]

    def _sync(self, changes):
        def fake(client, **kwargs):
            return {
                "site": "https://moodle.example.com",
                "synced_at": 1_800_000_000,
                "categories": {},
                "changes": changes,
                "warnings": [],
            }
        return fake

    def test_a_token_in_a_title_never_reaches_the_notifier(self):
        argv_seen = []

        def fake_run(args):
            argv_seen.append(list(args))
            return subprocess.CompletedProcess(
                args=list(args), returncode=0, stdout="", stderr="",
            )

        with patch.object(watch_mod, "run_sync", self._sync(self._changes())), \
             patch.object(notify_mod, "notification_backend",
                          return_value="linux-notify-send"), \
             patch.object(notify_mod, "_run", fake_run):
            summary = run_watch(
                object(), interval_seconds=600, max_cycles=1,
                notify_details=True, sleep_fn=lambda _seconds: None,
            )

        assert summary["changes_total"] == 1
        assert argv_seen, "the notification backend was never reached"
        joined = " ".join(argv_seen[0])
        assert "abcdef1234567890" not in joined
        assert "token=***" in joined
        # The rest of the title survives: stripping the credential is
        # the point, not suppressing what the user asked to see.
        assert "See https://site.example/x" in joined

    def test_the_default_body_carries_neither_the_title_nor_a_url(self):
        _title, body = notification_text(self._changes())
        assert body == "1 in CS210"
        for leaked in ("token", "http", "site.example", "abcdef"):
            assert leaked not in body


class TestRunWatch:
    def _fake_sync(self, changes_per_cycle):
        results = iter(changes_per_cycle)

        def fake(client, **kwargs):
            return {
                "site": "https://moodle.example.com",
                "synced_at": 1_800_000_000,
                "categories": {},
                "changes": next(results),
                "warnings": [],
            }
        return fake

    def test_cycles_and_sleeps(self):
        sleeps = []
        with patch.object(watch_mod, "run_sync", self._fake_sync([[], [], []])):
            summary = run_watch(
                object(), interval_seconds=600, max_cycles=3,
                sleep_fn=sleeps.append,
            )
        assert summary["cycles"] == 3
        # No sleep after the final cycle.
        assert sleeps == [600, 600]

    def test_interval_clamped_to_minimum(self):
        sleeps = []
        with patch.object(watch_mod, "run_sync", self._fake_sync([[], []])):
            summary = run_watch(
                object(), interval_seconds=1, max_cycles=2,
                sleep_fn=sleeps.append,
            )
        assert summary["interval_seconds"] == MIN_WATCH_INTERVAL
        assert sleeps == [MIN_WATCH_INTERVAL]

    def test_notifies_only_on_changes(self):
        sent = []

        def fake_notify(title, body):
            sent.append((title, body))
            return {"sent": True, "backend": "test"}

        with patch.object(
            watch_mod, "run_sync",
            self._fake_sync([[], [_change()], []]),
        ):
            summary = run_watch(
                object(), max_cycles=3, sleep_fn=lambda s: None,
                notify_fn=fake_notify,
            )
        assert summary["changes_total"] == 1
        assert len(sent) == 1
        assert sent[0][0] == "Worsaga: 1 change"

    def _capture_notification(self, **kwargs) -> tuple[str, str]:
        """Run one cycle with one change and return the notification sent."""
        sent = []

        def fake_notify(title, body):
            sent.append((title, body))
            return {"sent": True, "backend": "test"}

        with patch.object(watch_mod, "run_sync", self._fake_sync([[_change()]])):
            run_watch(
                object(), max_cycles=1, sleep_fn=lambda s: None,
                notify_fn=fake_notify, **kwargs,
            )
        assert len(sent) == 1
        return sent[0]

    def test_notification_body_omits_titles_by_default(self):
        _title, body = self._capture_notification()
        assert body == "1 in ECON101"
        assert "Problem Set 3" not in body

    def test_notify_details_restores_titles(self):
        _title, body = self._capture_notification(notify_details=True)
        assert body == "ECON101: new deadline - Problem Set 3"

    def test_notify_disabled(self):
        def explode(title, body):
            raise AssertionError("must not notify")

        with patch.object(watch_mod, "run_sync", self._fake_sync([[_change()]])):
            run_watch(
                object(), max_cycles=1, notify=False,
                sleep_fn=lambda s: None, notify_fn=explode,
            )

    def test_failed_cycle_continues(self):
        calls = {"n": 0}

        def flaky(client, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("network down")
            return {"synced_at": 1, "changes": [], "warnings": [],
                    "categories": {}, "site": "s"}

        seen = []
        with patch.object(watch_mod, "run_sync", flaky):
            summary = run_watch(
                object(), max_cycles=2, sleep_fn=lambda s: None,
                on_cycle=seen.append,
            )
        assert summary["failures"] == 1
        assert summary["cycles"] == 2
        assert seen[0]["ok"] is False
        assert "network down" in seen[0]["error"]
        # Failed cycles still carry a display timestamp.
        assert seen[0]["synced_at"] > 0
        assert seen[1]["ok"] is True

    def test_zero_cycles_runs_nothing(self):
        def explode(client, **kwargs):
            raise AssertionError("must not sync")

        with patch.object(watch_mod, "run_sync", explode):
            summary = run_watch(
                object(), max_cycles=0, sleep_fn=lambda s: None,
            )
        assert summary["cycles"] == 0
        assert summary["changes_total"] == 0

    def test_write_attempt_error_propagates(self):
        def bad(client, **kwargs):
            raise MoodleWriteAttemptError("blocked write")

        with patch.object(watch_mod, "run_sync", bad):
            with pytest.raises(MoodleWriteAttemptError):
                run_watch(object(), max_cycles=1, sleep_fn=lambda s: None)

    def test_cycles_are_marked_unattended(self):
        seen = {}

        def fake(client, **kwargs):
            seen.update(kwargs)
            return {"outcome": "success", "changes": [], "warnings": [],
                    "categories": {}, "synced_at": 1, "site": "s"}

        with patch.object(watch_mod, "run_sync", fake):
            run_watch(object(), max_cycles=1, sleep_fn=lambda s: None)
        # Watch cycles honour the credential circuit breaker; a
        # foreground sync does not, because it is the reset path.
        assert seen["unattended"] is True


def _outcome_sync(outcomes):
    """A run_sync stand-in returning the given outcomes in turn."""
    values = iter(outcomes)

    def fake(client, **kwargs):
        outcome = next(values)
        return {
            "site": "https://moodle.example.com",
            "synced_at": 1_800_000_000,
            "categories": {},
            "changes": [],
            "warnings": ["nothing could be fetched"],
            "outcome": outcome,
        }
    return fake


class TestOutcomeDrivenCycles:
    def test_a_failed_outcome_is_not_an_ok_cycle(self):
        seen = []
        with patch.object(watch_mod, "run_sync", _outcome_sync(["failed"])):
            summary = run_watch(
                object(), max_cycles=1, sleep_fn=lambda s: None,
                on_cycle=seen.append,
            )
        # The known defect: run_sync returned normally, so the cycle used
        # to be reported ok=True with an empty change list.
        assert seen[0]["ok"] is False
        assert seen[0]["outcome"] == "failed"
        assert summary["failures"] == 1

    def test_a_partial_outcome_is_an_ok_cycle(self):
        seen = []
        with patch.object(watch_mod, "run_sync", _outcome_sync(["partial"])):
            summary = run_watch(
                object(), max_cycles=1, sleep_fn=lambda s: None,
                on_cycle=seen.append,
            )
        assert seen[0]["ok"] is True
        assert summary["failures"] == 0

    def test_a_skipped_outcome_is_neither(self):
        seen = []
        with patch.object(watch_mod, "run_sync", _outcome_sync(["skipped"])):
            summary = run_watch(
                object(), max_cycles=1, sleep_fn=lambda s: None,
                on_cycle=seen.append,
            )
        assert seen[0]["ok"] is True
        assert summary["failures"] == 0
        assert summary["skipped"] == 1

    def test_a_skipped_cycle_does_not_reset_a_failure_streak(self):
        # Intended contract, not an oversight: a skipped cycle means
        # another process held the sync lock, which says nothing about
        # whether the site is reachable. Clearing the streak on it would
        # drop the backoff and resume hammering a site that is still
        # broken; counting it as a failure would blame this loop for
        # somebody else's lock. It does neither.
        seen = []
        with patch.object(
            watch_mod, "run_sync",
            _outcome_sync(["failed", "skipped", "failed"]),
        ):
            run_watch(
                object(), max_cycles=3, sleep_fn=lambda s: None,
                on_cycle=seen.append, rng=lambda: 0.5,
            )
        assert [c["consecutive_failures"] for c in seen] == [1, 1, 2]


class TestTheLoopsOwnVerdict:
    """Every cycle is counted once, and the counts decide the verdict."""

    def _summary(self, outcomes):
        with patch.object(watch_mod, "run_sync", _outcome_sync(outcomes)):
            return run_watch(
                object(), max_cycles=len(outcomes), sleep_fn=lambda s: None,
                rng=lambda: 0.5,
            )

    def test_each_cycle_is_exactly_one_of_three_things(self):
        summary = self._summary(
            ["success", "failed", "skipped", "partial", "failed"],
        )
        assert summary["succeeded"] == 2
        assert summary["failures"] == 2
        assert summary["skipped"] == 1
        assert (
            summary["succeeded"] + summary["failures"] + summary["skipped"]
            == summary["cycles"] == 5
        )

    @pytest.mark.parametrize("outcomes, failed", [
        (["failed"], True),
        (["failed", "failed", "failed"], True),
        # Nothing was synced by the run, and something did go wrong.
        (["failed", "skipped"], True),
        (["skipped", "failed"], True),
        # One working cycle anywhere is a watch that reached the site.
        (["failed", "success"], False),
        (["success", "failed", "failed"], False),
        (["failed", "partial"], False),
        (["success"], False),
        # Skipped is neither, here as everywhere: a run of nothing but
        # skips is not a failure, exactly as one skipped sync is not.
        (["skipped"], False),
        (["skipped", "skipped"], False),
    ])
    def test_failed_means_something_failed_and_nothing_worked(
        self, outcomes, failed,
    ):
        assert watch_failed(self._summary(outcomes)) is failed

    def test_a_watch_that_ran_no_cycles_did_not_fail(self):
        with patch.object(watch_mod, "run_sync", _outcome_sync([])):
            summary = run_watch(object(), max_cycles=0)
        assert summary["succeeded"] == 0
        assert watch_failed(summary) is False

    def test_a_raised_cycle_counts_as_a_failure_for_the_verdict(self):
        def boom(client, **kwargs):
            raise OSError("network down")

        with patch.object(watch_mod, "run_sync", boom):
            summary = run_watch(
                object(), max_cycles=2, sleep_fn=lambda s: None,
                rng=lambda: 0.5,
            )
        assert watch_failed(summary) is True


class TestBackoff:
    def test_no_failures_keeps_the_base_interval(self):
        assert watch_mod.backoff_seconds(600, 0, rng=lambda: 0.5) == 600

    def test_interval_doubles_per_consecutive_failure(self):
        # rng 0.5 is the middle of the jitter band: no adjustment.
        assert watch_mod.backoff_seconds(600, 1, rng=lambda: 0.5) == 1200
        assert watch_mod.backoff_seconds(600, 2, rng=lambda: 0.5) == 2400
        assert watch_mod.backoff_seconds(600, 3, rng=lambda: 0.5) == 3600

    def test_capped_at_eight_intervals_or_an_hour(self):
        # 300s base: eight intervals (2400s) binds before the hour cap.
        assert watch_mod.backoff_seconds(300, 20, rng=lambda: 0.5) == 2400
        # 900s base: the hour cap binds before eight intervals (7200s).
        assert watch_mod.backoff_seconds(900, 20, rng=lambda: 0.5) == 3600
        assert watch_mod.backoff_seconds(900, 20, rng=lambda: 1.0) <= 3600 * 1.1

    def test_jitter_is_ten_percent_either_way(self):
        assert watch_mod.backoff_seconds(600, 1, rng=lambda: 0.0) == 1080
        assert watch_mod.backoff_seconds(600, 1, rng=lambda: 1.0) == 1320

    def test_never_shorter_than_the_base_interval(self):
        assert watch_mod.backoff_seconds(600, 1, rng=lambda: 0.0) >= 600

    def test_the_loop_backs_off_then_resets(self):
        sleeps = []
        with patch.object(
            watch_mod, "run_sync",
            _outcome_sync(["failed", "failed", "success", "failed"]),
        ):
            run_watch(
                object(), interval_seconds=600, max_cycles=4,
                sleep_fn=sleeps.append, rng=lambda: 0.5,
            )
        # 2x, 4x, back to the base interval after the success.
        assert sleeps == [1200, 2400, 600]

    def test_the_backoff_is_visible_on_the_cycle_result(self):
        seen = []
        with patch.object(watch_mod, "run_sync", _outcome_sync(["failed", "failed"])):
            run_watch(
                object(), interval_seconds=600, max_cycles=2,
                sleep_fn=lambda s: None, on_cycle=seen.append,
                rng=lambda: 0.5,
            )
        assert seen[0]["backoff"] is True
        assert seen[0]["next_cycle_in"] == 1200
        assert seen[0]["consecutive_failures"] == 1
        # The last cycle has no next one to describe.
        assert "next_cycle_in" not in seen[1]

    def test_a_raised_cycle_also_backs_off(self):
        sleeps = []

        def boom(client, **kwargs):
            raise OSError("network down")

        with patch.object(watch_mod, "run_sync", boom):
            summary = run_watch(
                object(), interval_seconds=600, max_cycles=2,
                sleep_fn=sleeps.append, rng=lambda: 0.5,
            )
        assert sleeps == [1200]
        assert summary["failures"] == 2
        assert summary["consecutive_failures"] == 2


SITE = "https://moodle.example.edu"


class _OfflineClient:
    """A non-demo client that answers from memory and counts what it is asked.

    Demo mode takes no lock and consults no circuit, so the paths that
    decide whether an unattended cycle may go at all need a client that is
    not the demo one. ``course_fetches`` counts the course-list request,
    which is the first thing any sync asks for.
    """

    base_url = SITE
    is_demo = False

    def __init__(self):
        self.course_fetches = 0

    def get_courses(self):
        self.course_fetches += 1
        return [{"id": 101, "shortname": "ECON101", "fullname": "Economics"}]

    def enrolled_course_ids(self):
        return frozenset({101})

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


@pytest.fixture()
def no_lock_files(monkeypatch):
    """The lock directory is broken: no lock file can be created in it."""
    def _refuse(*args, **kwargs):
        raise PermissionError("read-only volume")

    monkeypatch.setattr(synclock, "open_new_private_file", _refuse)


class TestCyclesThatCannotTakeTheLock:
    """A broken lock directory skips unattended cycles; it does not fail them."""

    def test_every_cycle_is_skipped_and_none_makes_a_request(
        self, tmp_path, no_lock_files,
    ):
        client = _OfflineClient()
        seen, sleeps = [], []
        summary = run_watch(
            client, interval_seconds=600, max_cycles=3, notify=False,
            cache_path=tmp_path / "cache.db", sleep_fn=sleeps.append,
            on_cycle=seen.append, rng=lambda: 0.5,
        )
        assert client.course_fetches == 0
        assert [c["outcome"] for c in seen] == ["skipped"] * 3
        assert {c["skipped_reason"] for c in seen} == {"lock_unavailable"}
        assert summary["skipped"] == 3
        # Not failures: nothing was attempted, so the loop neither counts
        # them nor backs off, and it keeps the interval it was given.
        assert summary["failures"] == 0
        assert summary["consecutive_failures"] == 0
        assert sleeps == [600, 600]
        assert all(c["backoff"] is False for c in seen[:-1])
        # And nothing was opened that a later run would have to close.
        assert syncstate.circuit_state(SITE) is None
        assert syncstate.read_site_state(SITE)["last_outcome"] == "skipped"

    def test_a_working_lock_lets_the_same_loop_sync(self, tmp_path):
        # The control: same client, same loop, lock directory intact.
        client = _OfflineClient()
        summary = run_watch(
            client, max_cycles=1, notify=False,
            cache_path=tmp_path / "cache.db", sleep_fn=lambda s: None,
        )
        assert client.course_fetches == 1
        assert summary["skipped"] == 0
        # A sync that went and failed would satisfy the two lines above.
        assert summary["succeeded"] == 1
        assert summary["failures"] == 0

    def test_a_directory_that_is_really_broken_skips_every_cycle(self, tmp_path):
        # Not a patched opener: the cache's directory is a file.
        blocker = tmp_path / "not-a-directory"
        blocker.write_text("x", encoding="utf-8")
        client = _OfflineClient()
        seen = []
        summary = run_watch(
            client, max_cycles=2, notify=False,
            cache_path=blocker / "cache.db", sleep_fn=lambda s: None,
            on_cycle=seen.append,
        )
        assert client.course_fetches == 0
        assert summary["skipped"] == 2 and summary["failures"] == 0
        assert {c["skipped_reason"] for c in seen} == {"lock_unavailable"}

    def test_the_cli_says_why_each_cycle_was_skipped(
        self, capsys, no_lock_files,
    ):
        client = _OfflineClient()
        with patch.object(cli_module, "_client", return_value=client), \
             patch("time.sleep"):
            main(["watch", "--cycles", "2", "--no-notify"])
        captured = capsys.readouterr()
        assert client.course_fetches == 0
        assert captured.out.count(
            "skipped (the sync lock could not be taken)"
        ) == 2
        # The reason, in full, where a person will see it: what failed,
        # where, and what still works.
        assert "Warning: the sync lock could not be created in" in captured.err
        assert "read-only volume" in captured.err
        assert "unattended run was skipped" in captured.err
        assert "another sync is already running" not in captured.out
        assert "2 skipped" in captured.err

    def test_quiet_still_says_why(self, capsys, no_lock_files):
        with patch.object(cli_module, "_client",
                          return_value=_OfflineClient()), \
             patch("time.sleep"):
            main(["watch", "--cycles", "1", "--no-notify", "-q"])
        captured = capsys.readouterr()
        assert "skipped (the sync lock could not be taken)" in captured.out
        assert "Warning: the sync lock could not be created in" in captured.err

    def test_json_carries_the_reason(self, capsys, no_lock_files):
        with patch.object(cli_module, "_client",
                          return_value=_OfflineClient()), \
             patch("time.sleep"):
            main(["--json", "watch", "--cycles", "1", "--no-notify"])
        captured = capsys.readouterr()
        doc = json.loads(captured.out.strip())
        assert doc["outcome"] == "skipped"
        assert doc["skipped_reason"] == "lock_unavailable"
        assert doc["ok"] is True
        assert "unattended run was skipped" in doc["warnings"][0]


class TestTheAnnouncementAsksMoodleNothing:
    """Human mode prints a line before each cycle. It must cost no request.

    The line is printed before the sync decides whether the cycle may go
    at all, so anything fetched to decorate it is fetched even when the
    answer is no. These run the real command in its default, chatty mode
    with a client that counts what it is asked.
    """

    def _watch(self, client, *argv, exits=0):
        """Run the command and hold it to the exit status it should have."""
        status = 0
        with patch.object(cli_module, "_client", return_value=client), \
             patch("time.sleep"):
            try:
                main(["watch", "--no-notify", *argv])
            except SystemExit as exc:
                status = exc.code
        assert status == exits

    def test_an_open_circuit_means_no_request_at_all(self, capsys):
        syncstate.record_outcome(SITE, "failed", failure_class="auth", now=10)
        client = _OfflineClient()
        self._watch(client, "--cycles", "3", exits=1)
        captured = capsys.readouterr()
        # A watch with a rejected token used to make one request per
        # cycle just to print a course count.
        assert client.course_fetches == 0
        assert captured.err.count("Sync cycle started...") == 3
        assert captured.err.count("circuit open") == 3

    def test_a_busy_lock_means_no_request_at_all(self, capsys):
        from worsaga.cache import default_cache_path

        holder = synclock.SyncLock(SITE, default_cache_path())
        assert holder.acquire()
        client = _OfflineClient()
        try:
            self._watch(client, "--cycles", "2")
        finally:
            holder.release()
        captured = capsys.readouterr()
        assert client.course_fetches == 0
        assert captured.out.count(
            "skipped (another sync is already running)"
        ) == 2

    def test_a_lock_that_cannot_be_created_means_no_request_at_all(
        self, capsys, no_lock_files,
    ):
        client = _OfflineClient()
        self._watch(client, "--cycles", "2")
        capsys.readouterr()
        assert client.course_fetches == 0

    def test_a_cycle_that_goes_asks_for_the_course_list_once(self, capsys):
        client = _OfflineClient()
        self._watch(client, "--cycles", "2")
        captured = capsys.readouterr()
        # Once per cycle, by the sync - not a second time for the line.
        assert client.course_fetches == 2
        assert captured.out.count("0 change(s)") == 2

    def test_the_line_survives_a_site_that_cannot_be_reached(self, capsys):
        class _Unreachable(_OfflineClient):
            def get_courses(self):
                self.course_fetches += 1
                raise OSError("network down")

        client = _Unreachable()
        self._watch(client, "--cycles", "1", exits=1)
        captured = capsys.readouterr()
        assert "Sync cycle started..." in captured.err
        assert client.course_fetches == 1
        assert "sync failed" in captured.err


class TestARefusalIsSaidOnceInARealProcess:
    """The circuit's explanation, counted where logging is not captured.

    Inside pytest a logged warning goes to pytest. In a real process it
    goes to stderr, beside the line the command prints itself, and the
    refusal used to be logged as one: every refused cycle said it twice.
    """

    def _run(self, tmp_path, *argv):
        import os
        import sys
        from pathlib import Path

        # Open the circuit where the child will look for it; it then
        # refuses before any request, so this needs no network.
        syncstate.record_outcome(SITE, "failed", failure_class="auth", now=10)
        source = str(Path(watch_mod.__file__).resolve().parents[1])
        return subprocess.run(
            [sys.executable, "-m", "worsaga.cli", *argv],
            capture_output=True, text=True, timeout=120, cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": source, "WORSAGA_URL": SITE},
        )

    def test_a_refused_watch_cycle_explains_itself_once(self, tmp_path):
        proc = self._run(tmp_path, "watch", "--cycles", "1", "--no-notify")
        assert proc.returncode == 1, proc.stderr
        assert proc.stderr.count("circuit open") == 1
        assert proc.stderr.count("no request was made") == 1

    def test_the_json_stream_has_nothing_beside_it(self, tmp_path):
        proc = self._run(
            tmp_path, "--json", "watch", "--cycles", "1", "--no-notify",
        )
        assert proc.returncode == 1
        assert json.loads(proc.stdout)["circuit_open"] is True
        assert "circuit open" not in proc.stderr


class TestCredentialsAreReadAgainAfterARejection:
    """A watch left running must not undo the fix for a rejected token.

    The way out of an open circuit is to correct the credentials and run
    ``worsaga sync`` by hand. A watch that kept the client it started
    with would then wake, present the old token, be rejected, and open
    the circuit again, pausing the repaired scheduled job with it.
    """

    def _rejected_client(self):
        from worsaga.client import MoodleRequestError

        class _Rejected(_OfflineClient):
            def get_courses(self):
                self.course_fetches += 1
                raise MoodleRequestError(
                    "Invalid token", errorcode="invalidtoken",
                )

        return _Rejected()

    def test_the_loop_uses_a_fresh_client_after_a_rejection(self, tmp_path):
        old, new = self._rejected_client(), _OfflineClient()
        asked = []

        def reload(previous):
            asked.append(previous.get("failure_class"))
            # The user has fixed the credentials and synced by hand.
            syncstate.record_outcome(SITE, "success")
            return new

        seen = []
        summary = run_watch(
            old, max_cycles=2, notify=False, cache_path=tmp_path / "cache.db",
            sleep_fn=lambda s: None, on_cycle=seen.append, reload_client=reload,
        )
        assert [c["outcome"] for c in seen] == ["failed", "success"]
        assert asked == ["auth"]
        # The rejected token was presented once, and never again.
        assert old.course_fetches == 1
        assert new.course_fetches == 1
        assert summary["succeeded"] == 1
        assert syncstate.circuit_state(SITE) is None

    def test_without_a_reload_the_old_token_goes_out_again(self, tmp_path):
        # What the loop did before, and still does when it is given no
        # way to rebuild its client: the harm the reload exists to stop.
        old = self._rejected_client()

        def fix_by_hand(wait):
            syncstate.record_outcome(SITE, "success")

        run_watch(
            old, max_cycles=2, notify=False, cache_path=tmp_path / "cache.db",
            sleep_fn=fix_by_hand,
        )
        assert old.course_fetches == 2
        assert syncstate.circuit_state(SITE) is not None

    def test_a_cycle_refused_by_the_circuit_also_reloads(self, tmp_path):
        syncstate.record_outcome(SITE, "failed", failure_class="auth", now=10)
        clients = [_OfflineClient(), _OfflineClient(), _OfflineClient()]
        handed = iter(clients[1:])
        run_watch(
            clients[0], max_cycles=3, notify=False,
            cache_path=tmp_path / "cache.db", sleep_fn=lambda s: None,
            reload_client=lambda previous: next(handed),
        )
        # Refused every time, so nobody was asked anything, but each
        # later cycle went to the trouble of looking again.
        assert [c.course_fetches for c in clients] == [0, 0, 0]
        assert next(handed, None) is None

    def test_a_reload_that_fails_is_a_failed_cycle_with_no_request(
        self, tmp_path,
    ):
        old = self._rejected_client()

        def reload(previous):
            raise ValueError("Moodle token not configured")

        seen = []
        summary = run_watch(
            old, max_cycles=3, notify=False, cache_path=tmp_path / "cache.db",
            sleep_fn=lambda s: None, on_cycle=seen.append, reload_client=reload,
        )
        assert old.course_fetches == 1
        assert [c["outcome"] for c in seen] == ["failed"] * 3
        assert seen[1]["error"] == seen[2]["error"] == "Moodle token not configured"
        assert summary["failures"] == 3

    def test_a_working_watch_still_reads_the_credentials_before_each_cycle(
        self, tmp_path,
    ):
        # Nothing it saw put them in question, but a rejection it never
        # saw can have been met and fixed while it slept: another process
        # was refused, the user corrected the file and synced by hand.
        clients = [_OfflineClient() for _ in range(3)]
        handed = iter(clients[1:])
        asked = []

        def reload(previous):
            asked.append(previous)
            return next(handed)

        summary = run_watch(
            clients[0], max_cycles=3, notify=False,
            cache_path=tmp_path / "cache.db", sleep_fn=lambda s: None,
            reload_client=reload,
        )
        assert summary["succeeded"] == 3
        assert asked == [None, None]
        assert [c.course_fetches for c in clients] == [1, 1, 1]

    def test_a_network_failure_does_not_put_the_credentials_in_question(
        self, tmp_path,
    ):
        class _Down(_OfflineClient):
            def get_courses(self):
                self.course_fetches += 1
                raise OSError("network down")

        asked = []
        client = _Down()

        def reload(previous):
            asked.append(previous)
            return client

        run_watch(
            client, max_cycles=2, notify=False,
            cache_path=tmp_path / "cache.db", sleep_fn=lambda s: None,
            reload_client=reload,
        )
        # A timeout says nothing about the token.
        assert asked == [None]
        assert client.course_fetches == 2

    # ── through the command ──

    def _cli(self, clients, *argv, sleep=None, before=()):
        """Run ``watch`` with ``_client`` handing out *clients* in turn.

        *before* goes ahead of the command, where the global options are.
        """
        handed = iter(clients)
        status = 0
        with patch.object(cli_module, "_client", lambda args: next(handed)), \
             patch("time.sleep", sleep or (lambda s: None)):
            try:
                main([*before, "watch", "--no-notify", "-q", *argv])
            except SystemExit as exc:
                status = exc.code
        return status

    def test_the_command_picks_up_a_corrected_credentials_file(
        self, capsys, monkeypatch,
    ):
        monkeypatch.delenv("WORSAGA_TOKEN", raising=False)
        old, new = self._rejected_client(), _OfflineClient()
        status = self._cli(
            [old, new], "--cycles", "2",
            sleep=lambda s: syncstate.record_outcome(SITE, "success"),
        )
        assert status == 0
        assert (old.course_fetches, new.course_fetches) == (1, 1)
        assert syncstate.circuit_state(SITE) is None

    def test_an_empty_token_option_still_reads_the_credentials_file_again(
        self, capsys, monkeypatch,
    ):
        # A wrapper passing --token "$UNSET" gives an empty token, which
        # the configuration skips for the credentials file. That file is
        # where the token comes from, and correcting it must reach the
        # watch as it does without the option.
        monkeypatch.delenv("WORSAGA_TOKEN", raising=False)
        old, new = self._rejected_client(), _OfflineClient()
        status = self._cli(
            [old, new], "--cycles", "2", before=("--token", ""),
            sleep=lambda s: syncstate.record_outcome(SITE, "success"),
        )
        assert status == 0
        assert (old.course_fetches, new.course_fetches) == (1, 1)
        assert "Stop this watch" not in capsys.readouterr().err

    def test_a_token_from_the_environment_is_not_presented_twice(
        self, capsys, monkeypatch,
    ):
        # Nothing the user corrects can reach a token fixed at start-up,
        # so after Moodle rejects it this watch stops asking, and says
        # what to do, even once a manual sync has closed the circuit.
        monkeypatch.setenv("WORSAGA_TOKEN", "fixed-at-startup")
        old, never = self._rejected_client(), _OfflineClient()
        status = self._cli(
            [old, never, never], "--cycles", "3",
            sleep=lambda s: syncstate.record_outcome(SITE, "success"),
        )
        assert status == 1
        assert (old.course_fetches, never.course_fetches) == (1, 0)
        err = capsys.readouterr().err
        assert err.count("Stop this watch and start it again") == 2
        assert "no request was made" in err
        # And the circuit the manual sync closed has stayed closed.
        assert syncstate.circuit_state(SITE) is None

    def test_a_token_that_worked_before_the_rejection_is_not_presented_after(
        self, capsys, monkeypatch,
    ):
        # The scheduled job, not this watch, is the one Moodle said no
        # to. The watch only ever sees the circuit. Its token is still
        # the one from before, so once a manual sync closes the circuit
        # it must not be the thing that opens it again.
        monkeypatch.setenv("WORSAGA_TOKEN", "fixed-at-startup")
        events = iter([
            lambda: syncstate.record_outcome(SITE, "failed", failure_class="auth"),
            lambda: syncstate.record_outcome(SITE, "success"),
        ])
        client = _OfflineClient()
        status = self._cli(
            [client, client, client], "--cycles", "3",
            sleep=lambda s: next(events)(),
        )
        assert status == 0                      # the first cycle worked
        assert client.course_fetches == 1
        assert "Stop this watch and start it again" in capsys.readouterr().err
        assert syncstate.circuit_state(SITE) is None

    def test_a_circuit_opened_before_the_watch_started_does_not_condemn_its_token(
        self, capsys, monkeypatch,
    ):
        # The new token is already in the environment; the circuit is
        # still open from the old one. Once a manual sync closes it this
        # watch must simply carry on.
        monkeypatch.setenv("WORSAGA_TOKEN", "the-corrected-one")
        syncstate.record_outcome(SITE, "failed", failure_class="auth", now=10)
        first, second = _OfflineClient(), _OfflineClient()
        status = self._cli(
            [first, second], "--cycles", "2",
            sleep=lambda s: syncstate.record_outcome(SITE, "success"),
        )
        assert status == 0
        assert (first.course_fetches, second.course_fetches) == (0, 1)

    def test_a_rejection_this_watch_never_saw_does_not_reopen_the_circuit(
        self, capsys, monkeypatch,
    ):
        # The watch syncs and sleeps. Meanwhile the scheduled job is told
        # the token is no good, the user corrects the credentials file and
        # runs 'worsaga sync' by hand, and the circuit closes again. The
        # watch wakes to a closed circuit and a last cycle that worked:
        # nothing it saw put its token in question, and that token is the
        # one Moodle has just refused.
        monkeypatch.delenv("WORSAGA_TOKEN", raising=False)
        from worsaga.client import MoodleRequestError

        class _RevokedWhileAsleep(_OfflineClient):
            def get_courses(self):
                if self.course_fetches:
                    self.course_fetches += 1
                    raise MoodleRequestError(
                        "Invalid token", errorcode="invalidtoken",
                    )
                return super().get_courses()

        def fixed_by_hand(wait):
            syncstate.record_outcome(SITE, "failed", failure_class="auth")
            syncstate.record_outcome(SITE, "success")

        old, new = _RevokedWhileAsleep(), _OfflineClient()
        status = self._cli([old, new], "--cycles", "2", sleep=fixed_by_hand)
        assert status == 0
        assert (old.course_fetches, new.course_fetches) == (1, 1)
        assert syncstate.circuit_state(SITE) is None

    def test_unchanged_credentials_keep_the_client_that_knows_who_it_is(
        self, capsys, monkeypatch,
    ):
        # Reading the file again is free; building a new client is not,
        # since a new one asks Moodle who it is all over again.
        monkeypatch.delenv("WORSAGA_TOKEN", raising=False)

        class _Configured(_OfflineClient):
            def __init__(self):
                super().__init__()
                self._config = ("https://moodle.example.edu", "same-token")

        first, second, third = _Configured(), _Configured(), _Configured()
        status = self._cli([first, second, third], "--cycles", "3")
        assert status == 0
        assert first.course_fetches == 3
        assert second.course_fetches == third.course_fetches == 0

    def test_a_token_fixed_at_start_up_is_not_read_again_for_nothing(
        self, capsys, monkeypatch,
    ):
        # Nothing the user corrects can reach it, so with nothing in
        # question there is nothing to read; a second build would fail.
        monkeypatch.setenv("WORSAGA_TOKEN", "fixed-at-startup")
        client = _OfflineClient()
        status = self._cli([client], "--cycles", "3")
        assert status == 0
        assert client.course_fetches == 3

    def test_a_site_that_changed_under_the_watch_is_not_followed(
        self, capsys, monkeypatch,
    ):
        monkeypatch.delenv("WORSAGA_TOKEN", raising=False)

        class _Elsewhere(_OfflineClient):
            base_url = "https://moodle.other.example.edu"

        old, other = self._rejected_client(), _Elsewhere()
        status = self._cli([old, other], "--cycles", "2")
        assert status == 1
        assert other.course_fetches == 0
        assert "the configured site changed from" in capsys.readouterr().err


class TestExitStatus:
    """A bounded watch that reached nothing must not exit 0."""

    @pytest.fixture(autouse=True)
    def _no_sleep(self):
        with patch("time.sleep"):
            yield

    def _run(self, outcomes, *argv):
        """Run the command over *outcomes*; return its exit status."""
        with patch.object(watch_mod, "run_sync", _outcome_sync(outcomes)):
            try:
                main([*argv, "watch", "--cycles", str(len(outcomes)),
                      "--no-notify"])
            except SystemExit as exc:
                return exc.code
        return 0

    def test_every_cycle_failed_exits_one(self, capsys):
        assert self._run(["failed", "failed"], "--demo") == 1
        err = capsys.readouterr().err
        # The summary still says what happened, and the error says what
        # it amounts to.
        assert "Watch finished: 2 cycle(s), 0 change(s), 2 failed cycle(s)." in err
        assert "Error: no sync cycle succeeded (2 failed)." in err

    def test_one_working_cycle_exits_zero(self, capsys):
        assert self._run(["failed", "success", "failed"], "--demo") == 0
        err = capsys.readouterr().err
        assert "2 failed cycle(s)" in err
        assert "Error:" not in err

    def test_a_watch_that_only_skipped_exits_zero(self, capsys):
        # The same answer `worsaga sync` gives for a skipped run.
        assert self._run(["skipped", "skipped"], "--demo") == 0
        err = capsys.readouterr().err
        assert "0 failed cycle(s), 2 skipped." in err
        assert "Error:" not in err

    def test_failures_and_skips_with_nothing_synced_exit_one(self, capsys):
        assert self._run(["skipped", "failed"], "--demo") == 1
        assert (
            "Error: no sync cycle succeeded (1 failed, 1 skipped)."
            in capsys.readouterr().err
        )

    def test_quiet_keeps_the_error_and_the_status(self, capsys):
        assert self._run(["failed"], "--demo", "-q") == 1
        err = capsys.readouterr().err
        # --quiet drops the summary, not the fact that the command failed.
        assert "Watch finished" not in err
        assert "Error: no sync cycle succeeded (1 failed)." in err

    def test_json_agrees_with_the_status_and_stays_a_clean_stream(self, capsys):
        assert self._run(["failed", "failed"], "--demo", "--json") == 1
        captured = capsys.readouterr()
        docs = [json.loads(line) for line in captured.out.splitlines() if line]
        # One document per cycle and nothing else on stdout; each one
        # already says what the exit status says.
        assert [doc["ok"] for doc in docs] == [False, False]
        assert [doc["outcome"] for doc in docs] == ["failed", "failed"]
        assert "Error:" not in captured.err

    def test_json_with_a_working_cycle_exits_zero(self, capsys):
        assert self._run(["failed", "success"], "--demo", "--json") == 0
        docs = [
            json.loads(line)
            for line in capsys.readouterr().out.splitlines() if line
        ]
        assert [doc["ok"] for doc in docs] == [False, True]

    def test_yaml_agrees_with_the_status(self, capsys):
        pytest.importorskip("yaml")
        assert self._run(["failed"], "--demo", "--yaml") == 1
        captured = capsys.readouterr()
        assert captured.out.count("---") == 1
        assert "Error:" not in captured.err

    def test_ctrl_c_is_still_a_clean_stop(self, capsys):
        # Interrupted in the wait after a failed cycle. Stopping a watch
        # by hand is how a watch normally ends, so it stays exit 0 and
        # says nothing about failure.
        with patch("time.sleep", side_effect=KeyboardInterrupt):
            assert self._run(["failed", "failed", "failed"], "--demo") == 0
        err = capsys.readouterr().err
        assert "Watch stopped." in err
        assert "Error:" not in err

    def test_a_watch_refused_by_the_circuit_exits_one_without_a_request(
        self, capsys,
    ):
        # The whole path, nothing patched but the client: a rejected
        # token, a bounded watch, no request, and a truthful status.
        syncstate.record_outcome(SITE, "failed", failure_class="auth", now=10)
        client = _OfflineClient()
        with patch.object(cli_module, "_client", return_value=client):
            with pytest.raises(SystemExit) as exc:
                main(["watch", "--cycles", "2", "--no-notify"])
        assert exc.value.code == 1
        assert client.course_fetches == 0
        err = capsys.readouterr().err
        assert "Error: no sync cycle succeeded (2 failed)." in err

    def test_a_demo_watch_still_exits_zero(self, capsys, tmp_path, monkeypatch):
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cache.db"))
        main(["--demo", "watch", "--cycles", "2", "--no-notify", "-q"])
        assert "cycle 2:" in capsys.readouterr().out


class TestCliSurface:
    @pytest.fixture(autouse=True)
    def _cache(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cache.db"))

    @pytest.fixture(autouse=True)
    def _no_sleep(self):
        # run_watch resolves time.sleep at call time, so this keeps
        # multi-cycle CLI tests instant.
        with patch("time.sleep"):
            yield

    def test_watch_one_cycle_demo(self, capsys):
        main(["--demo", "watch", "--cycles", "1", "--no-notify", "-q"])
        out = capsys.readouterr().out
        assert "cycle 1:" in out

    def test_watch_json_is_ndjson(self, capsys):
        main(["--demo", "--json", "watch", "--cycles", "2", "--no-notify",
              "--interval", "5m"])
        lines = [
            line for line in capsys.readouterr().out.splitlines() if line
        ]
        # Stream contract: exactly one compact JSON object per line.
        assert len(lines) == 2
        docs = [json.loads(line) for line in lines]
        assert docs[0]["cycle"] == 1
        assert docs[1]["cycle"] == 2

    def test_watch_yaml_uses_document_separators(self, capsys):
        yaml = pytest.importorskip("yaml")
        main(["--demo", "--yaml", "watch", "--cycles", "2", "--no-notify"])
        out = capsys.readouterr().out
        assert out.count("---") == 2
        docs = [doc for doc in yaml.safe_load_all(out) if doc is not None]
        assert [doc["cycle"] for doc in docs] == [1, 2]

    def test_watch_yaml_missing_pyyaml_leaves_no_stray_separator(
        self, capsys,
    ):
        with patch("worsaga.cli.render_structured",
                   side_effect=RuntimeError("PyYAML required")):
            with pytest.raises(SystemExit) as exc:
                main(["--demo", "--yaml", "watch", "--cycles", "1",
                      "--no-notify"])
        assert exc.value.code == 1
        captured = capsys.readouterr()
        # Render-before-separator: a failed render emits nothing at all.
        assert "---" not in captured.out
        assert "PyYAML" in captured.err
        assert "Traceback" not in captured.err

    def test_a_failure_after_the_first_cycle_is_not_put_in_the_stream(
        self, capsys,
    ):
        from worsaga.watch import run_watch

        def _then_fails(*args, **kwargs):
            run_watch(*args, **{**kwargs, "max_cycles": 1})
            raise ValueError("the configured site changed")

        with patch("worsaga.cli.run_watch", side_effect=_then_fails):
            with pytest.raises(SystemExit) as exc:
                main(["--demo", "--json", "watch", "--cycles", "2",
                      "--no-notify"])
        assert exc.value.code == 1
        captured = capsys.readouterr()
        [line] = captured.out.splitlines()
        assert json.loads(line)["cycle"] == 1
        assert "the configured site changed" in captured.err

    def test_watch_zero_cycles_cli(self, capsys):
        main(["--demo", "watch", "--cycles", "0", "--no-notify"])
        captured = capsys.readouterr()
        assert "cycle 1:" not in captured.out
        assert "0 cycle(s)" in captured.err

    def test_announced_interval_matches_clamp(self, capsys):
        main(["--demo", "watch", "--cycles", "1", "--no-notify",
              "--interval", "1s"])
        err = capsys.readouterr().err
        assert f"every {MIN_WATCH_INTERVAL}s" in err

    def test_below_floor_interval_warns(self, capsys):
        # Issue 1: a below-floor watch interval is clamped up, with a
        # one-line stderr warning stating requested vs applied value.
        main(["--demo", "watch", "--cycles", "1", "--no-notify",
              "--interval", "30s"])
        err = capsys.readouterr().err
        assert (
            "Warning: interval 30s is below the minimum for watch; "
            f"using {MIN_WATCH_INTERVAL}s."
        ) in err

    def test_announces_cycle_start(self, capsys):
        # A full-account sync can take minutes; watch announces the cycle
        # so it never looks hung. The course count is on the progress
        # lines that follow, from the list the sync itself fetched.
        main(["--demo", "watch", "--cycles", "1", "--no-notify"])
        err = capsys.readouterr().err
        assert "Sync cycle started..." in err
        assert err.index("Sync cycle started...") < err.index("[1/4] ")

    def test_progress_on_stderr_not_stdout(self, capsys):
        main(["--demo", "watch", "--cycles", "1", "--no-notify"])
        captured = capsys.readouterr()
        # Per-course progress is on stderr; stdout stays a clean data channel.
        assert "[" in captured.err and "]" in captured.err
        assert "files:" in captured.err
        assert "Sync cycle started" not in captured.out
        assert "files:" not in captured.out

    def test_quiet_suppresses_cycle_start_and_progress(self, capsys):
        main(["--demo", "watch", "--cycles", "1", "--no-notify", "-q"])
        captured = capsys.readouterr()
        assert "Sync cycle started" not in captured.err
        assert "files:" not in captured.err
        # The per-cycle result line still reaches stdout.
        assert "cycle 1:" in captured.out

    def test_watch_reports_summary(self, capsys):
        main(["--demo", "watch", "--cycles", "1", "--no-notify"])
        err = capsys.readouterr().err
        assert "Watch finished: 1 cycle(s)" in err

    def test_demo_watch_makes_no_network_calls(self, capsys):
        # The demo test-suite guard (test_demo.py) blocks sockets; here
        # we simply exercise two full cycles offline.
        client = DemoMoodleClient()
        assert client.get_courses()
        main(["--demo", "watch", "--cycles", "2", "--no-notify",
              "--interval", "300", "-q"])
        assert "cycle 2:" in capsys.readouterr().out
