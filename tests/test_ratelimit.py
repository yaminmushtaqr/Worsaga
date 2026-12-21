"""Tests for the per-origin rate coordinator and server backpressure.

Every timing dependency of :class:`~worsaga.ratelimit.OriginCoordinator`
is injected, so nothing here sleeps for real: sleeps are recorded, and the
"clock" is whatever the test hands over.
"""

import json
import threading

import pytest

from worsaga import ratelimit
from worsaga.ratelimit import (
    BACKOFF_CAP_SECONDS,
    DEFAULT_MAX_IN_FLIGHT,
    DEFAULT_MIN_GAP_SECONDS,
    MAX_ATTEMPTS,
    MAX_RETRY_AFTER_SECONDS,
    RETRY_BUDGET,
    OriginCoordinator,
    backoff_delay,
    coordinator_for,
    origin_of,
    parse_retry_after,
    resolve_max_in_flight,
    resolve_min_gap_seconds,
)

ORIGIN = "https://moodle.example.edu"


class FakeClock:
    """A monotonic clock that only moves when something sleeps."""

    def __init__(self, start: float = 1000.0):
        self.now = start
        self.sleeps: list[float] = []
        self._lock = threading.Lock()

    def monotonic(self) -> float:
        with self._lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            self.now += seconds


def _coordinator(clock=None, **kwargs) -> OriginCoordinator:
    clock = clock or FakeClock()
    kwargs.setdefault("sleep_fn", clock.sleep)
    kwargs.setdefault("monotonic", clock.monotonic)
    kwargs.setdefault("now_fn", lambda: 1_700_000_000.0)
    kwargs.setdefault("rng", lambda: 0.5)
    kwargs.setdefault("load_state", False)
    coordinator = OriginCoordinator(ORIGIN, **kwargs)
    coordinator.clock = clock  # type: ignore[attr-defined]
    return coordinator


# ── Origin identity ────────────────────────────────────────────────


class TestOrigin:
    @pytest.mark.parametrize("url,expected", [
        ("https://moodle.example.edu", "https://moodle.example.edu"),
        ("https://moodle.example.edu/moodle", "https://moodle.example.edu"),
        ("https://moodle.example.edu:443/x", "https://moodle.example.edu"),
        ("https://MOODLE.Example.EDU", "https://moodle.example.edu"),
        ("http://localhost:8080/m", "http://localhost:8080"),
        ("http://localhost:80", "http://localhost"),
    ])
    def test_origin_normalisation(self, url, expected):
        assert origin_of(url) == expected

    def test_paths_on_one_host_share_a_coordinator(self):
        first = coordinator_for("https://moodle.example.edu/moodle")
        second = coordinator_for("https://moodle.example.edu/other")
        # One server, one politeness budget - regardless of which client
        # object or which sub-path made the call.
        assert first is second

    def test_different_hosts_get_different_coordinators(self):
        assert coordinator_for("https://a.example.edu") is not coordinator_for(
            "https://b.example.edu"
        )


# ── Configuration is one-way ───────────────────────────────────────


class TestPolitenessOnlyConfiguration:
    def test_defaults(self):
        assert DEFAULT_MIN_GAP_SECONDS == 0.25
        assert DEFAULT_MAX_IN_FLIGHT == 2
        assert resolve_min_gap_seconds() == DEFAULT_MIN_GAP_SECONDS
        assert resolve_max_in_flight() == DEFAULT_MAX_IN_FLIGHT

    def test_gap_may_be_raised_only(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_MIN_REQUEST_GAP_MS", "1000")
        assert resolve_min_gap_seconds() == 1.0
        # A smaller value is ignored: the knob does not turn that way.
        monkeypatch.setenv("WORSAGA_MIN_REQUEST_GAP_MS", "10")
        assert resolve_min_gap_seconds() == DEFAULT_MIN_GAP_SECONDS
        monkeypatch.setenv("WORSAGA_MIN_REQUEST_GAP_MS", "0")
        assert resolve_min_gap_seconds() == DEFAULT_MIN_GAP_SECONDS

    def test_gap_has_a_sanity_ceiling(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_MIN_REQUEST_GAP_MS", "999999999")
        assert resolve_min_gap_seconds() == ratelimit.MAX_MIN_GAP_SECONDS

    def test_in_flight_may_be_lowered_only(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_MAX_IN_FLIGHT", "1")
        assert resolve_max_in_flight() == 1
        monkeypatch.setenv("WORSAGA_MAX_IN_FLIGHT", "16")
        assert resolve_max_in_flight() == DEFAULT_MAX_IN_FLIGHT

    @pytest.mark.parametrize("value", ["0", "-1", "-999"])
    def test_non_positive_in_flight_falls_back_to_the_default(
        self, monkeypatch, value,
    ):
        monkeypatch.setenv("WORSAGA_MAX_IN_FLIGHT", value)
        # Refused rather than quietly read as 1: it means nothing, and a
        # user who wrote it meant something else.
        assert resolve_max_in_flight() == DEFAULT_MAX_IN_FLIGHT

    def test_unparseable_values_fall_back(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_MIN_REQUEST_GAP_MS", "soon")
        monkeypatch.setenv("WORSAGA_MAX_IN_FLIGHT", "many")
        assert resolve_min_gap_seconds() == DEFAULT_MIN_GAP_SECONDS
        assert resolve_max_in_flight() == DEFAULT_MAX_IN_FLIGHT

    @pytest.mark.parametrize("value", [
        "nan", "NaN", "-nan", "inf", "Infinity", "-inf", "1e999", "-1e999",
        "0", "-250", "-0.0", "garbage", "", "  ",
    ])
    def test_no_value_can_disable_the_gap(self, monkeypatch, value):
        # float('nan') parses fine and then makes every max() in the
        # scheduler return its other operand - a silent off switch.
        monkeypatch.setenv("WORSAGA_MIN_REQUEST_GAP_MS", value)
        gap = resolve_min_gap_seconds()
        assert gap == DEFAULT_MIN_GAP_SECONDS
        assert gap > 0

    @pytest.mark.parametrize("value", [
        "nan", "inf", "-inf", "1e999", "2.5", "garbage",
    ])
    def test_no_value_can_disable_the_in_flight_cap(self, monkeypatch, value):
        monkeypatch.setenv("WORSAGA_MAX_IN_FLIGHT", value)
        assert resolve_max_in_flight() == DEFAULT_MAX_IN_FLIGHT

    def test_a_refused_setting_is_reported(self, monkeypatch, caplog):
        monkeypatch.setenv("WORSAGA_MIN_REQUEST_GAP_MS", "nan")
        with caplog.at_level("WARNING", logger="worsaga.ratelimit"):
            resolve_min_gap_seconds()
        # A knob that silently does nothing is worse than no knob.
        assert "WORSAGA_MIN_REQUEST_GAP_MS" in caplog.text
        assert "nan" in caplog.text

    def test_a_nan_gap_cannot_poison_the_scheduler(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_MIN_REQUEST_GAP_MS", "nan")
        clock = FakeClock()
        coordinator = OriginCoordinator(
            ORIGIN, sleep_fn=clock.sleep, monotonic=clock.monotonic,
            load_state=False,
        )
        starts = []
        for _ in range(3):
            with coordinator.request_slot() as start:
                starts.append(start)
        assert [round(b - a, 6) for a, b in zip(starts, starts[1:])] == [
            DEFAULT_MIN_GAP_SECONDS, DEFAULT_MIN_GAP_SECONDS,
        ]

    def test_there_is_no_off_switch(self):
        # Nothing in the module reads an env var that could disable it.
        source = (ratelimit.__doc__ or "") + str(ratelimit.__file__)
        assert "WORSAGA_RATELIMIT_OFF" not in source
        assert resolve_min_gap_seconds() > 0


# ── Pacing ─────────────────────────────────────────────────────────


class TestMinimumGap:
    def test_first_request_does_not_wait(self):
        coordinator = _coordinator(min_gap=0.25)
        with coordinator.request_slot():
            pass
        assert coordinator.clock.sleeps == []

    def test_sequential_starts_are_one_gap_apart(self):
        clock = FakeClock()
        coordinator = _coordinator(clock, min_gap=0.25)
        starts = []
        for _ in range(5):
            with coordinator.request_slot() as start:
                starts.append(start)
        gaps = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
        assert gaps == [0.25, 0.25, 0.25, 0.25]
        assert coordinator.clock.sleeps == [0.25] * 4

    def test_an_idle_origin_pays_nothing(self):
        clock = FakeClock()
        coordinator = _coordinator(clock, min_gap=0.25)
        with coordinator.request_slot():
            pass
        clock.sleep(10)  # a long parse/cache phase between requests
        with coordinator.request_slot():
            pass
        # The second request was already more than a gap late.
        assert clock.sleeps == [10]


class TestConcurrentPacing:
    def test_threads_never_exceed_the_in_flight_cap_or_the_gap(self):
        """N threads, deterministic timeline, no real sleeping.

        The barrier is what makes the concurrency assertion mean
        something: workers only make progress in pairs, so if the
        semaphore allowed three at once the peak counter would see it.
        """
        workers = 6
        coordinator = _coordinator(min_gap=0.25, max_in_flight=2)
        paired = threading.Barrier(2, timeout=10)
        state_lock = threading.Lock()
        inside = 0
        peak = 0
        starts: list[float] = []

        def worker() -> None:
            nonlocal inside, peak
            with coordinator.request_slot() as start:
                with state_lock:
                    inside += 1
                    peak = max(peak, inside)
                    starts.append(start)
                paired.wait()
                with state_lock:
                    inside -= 1

        threads = [threading.Thread(target=worker) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        assert all(not thread.is_alive() for thread in threads)
        # Exactly two on the wire: the pairs proved two are allowed, the
        # peak proves a third never was.
        assert peak == 2
        # Every reserved start is at least one gap after the previous one,
        # no matter which thread claimed it.
        ordered = sorted(starts)
        assert len(ordered) == workers
        for earlier, later in zip(ordered, ordered[1:]):
            assert round(later - earlier, 6) >= 0.25

    def test_waiting_threads_do_not_convoy(self):
        """Reservations are handed out under the lock, then slept outside.

        Six threads waiting on one origin sleep toward six successive
        slots at the same time; a convoying implementation would make each
        wait for the whole queue ahead of it.
        """
        coordinator = _coordinator(min_gap=0.25, max_in_flight=6)
        started = threading.Barrier(6, timeout=10)
        reserved: list[float] = []
        lock = threading.Lock()

        def worker() -> None:
            started.wait()
            with coordinator.request_slot() as start:
                with lock:
                    reserved.append(start)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        ordered = sorted(reserved)
        # Six distinct successive slots, one gap apart - not six threads
        # each waiting behind the whole queue.
        assert len(set(ordered)) == 6
        assert round(ordered[-1] - ordered[0], 6) == pytest.approx(0.25 * 5)


# ── Retry-After ────────────────────────────────────────────────────


class TestParseRetryAfter:
    def test_delta_seconds(self):
        assert parse_retry_after("30", now_ts=1000.0) == 30.0

    def test_http_date(self):
        # 1970-01-01T00:01:00Z is 60 seconds after the epoch.
        value = "Thu, 01 Jan 1970 00:01:00 GMT"
        assert parse_retry_after(value, now_ts=0.0) == 60.0

    def test_http_date_in_the_past_is_floored_at_zero(self):
        # Clock skew must never produce a negative wait.
        value = "Thu, 01 Jan 1970 00:00:10 GMT"
        assert parse_retry_after(value, now_ts=9999.0) == 0.0

    def test_negative_delta_is_floored_at_zero(self):
        assert parse_retry_after("-5", now_ts=1000.0) == 0.0

    @pytest.mark.parametrize("value", [
        "", None, "soon", "tomorrow-ish", "1e999", "3 0", "30s",
    ])
    def test_unusable_values_return_none(self, value):
        assert parse_retry_after(value, now_ts=1000.0) is None

    @pytest.mark.parametrize("value", [
        "9" * 400,                       # a 400-digit delta
        "-" + "9" * 400,
        "  30  ",                        # whitespace padded
        "Mon, 01 Jan 0001 00:00:00 GMT",  # absurdly far in the past
        "Fri, 31 Dec 9999 23:59:59 GMT",  # absurdly far in the future
    ])
    def test_no_header_value_can_raise(self, value):
        # float(int("9"*400)) raises OverflowError; the clamp happens on
        # the integer, before any conversion, so nothing escapes to the
        # CLI as a traceback.
        parsed = parse_retry_after(value, now_ts=1_700_000_000.0)
        if parsed is not None:
            assert 0.0 <= parsed <= float(ratelimit._MAX_SANE_DELTA_SECONDS)

    def test_an_absurd_delta_still_ends_up_capped(self):
        coordinator = _coordinator()
        delay, source = coordinator.note_backpressure(retry_after="9" * 400)
        assert source == "retry-after"
        assert delay == MAX_RETRY_AFTER_SECONDS

    def test_an_unparseable_header_falls_back_to_backoff(self):
        coordinator = _coordinator(rng=lambda: 1.0)
        delay, source = coordinator.note_backpressure(
            retry_after="1e999", attempt=1,
        )
        assert source == "backoff"
        assert delay == ratelimit.BACKOFF_BASE_SECONDS

    def test_honoured_wait_is_capped(self):
        coordinator = _coordinator()
        delay, source = coordinator.note_backpressure(retry_after="86400")
        assert source == "retry-after"
        assert delay == MAX_RETRY_AFTER_SECONDS

    def test_both_forms_reach_the_cooldown(self):
        for value in ("45", "Thu, 01 Jan 1970 00:00:45 GMT"):
            coordinator = _coordinator(now_fn=lambda: 0.0)
            delay, source = coordinator.note_backpressure(retry_after=value)
            assert source == "retry-after"
            assert delay == 45.0
            assert coordinator.cooldown_remaining() == 45.0


class TestBackoff:
    def test_full_jitter_is_uniform_over_the_capped_window(self):
        assert backoff_delay(1, rng=lambda: 1.0) == 1.0
        assert backoff_delay(1, rng=lambda: 0.0) == 0.0
        assert backoff_delay(2, rng=lambda: 1.0) == 2.0
        assert backoff_delay(3, rng=lambda: 1.0) == 4.0
        assert backoff_delay(3, rng=lambda: 0.25) == 1.0

    def test_backoff_is_capped(self):
        assert backoff_delay(50, rng=lambda: 1.0) == BACKOFF_CAP_SECONDS

    def test_absent_retry_after_uses_jittered_backoff(self):
        coordinator = _coordinator(rng=lambda: 1.0)
        delay, source = coordinator.note_backpressure(attempt=2)
        assert source == "backoff"
        assert delay == 2.0


# ── Cooldowns hold the whole origin ────────────────────────────────


class TestCooldown:
    def test_other_requests_wait_out_the_cooldown(self):
        clock = FakeClock()
        coordinator = _coordinator(clock, min_gap=0.25)
        coordinator.note_backpressure(retry_after="30")
        assert coordinator.cooldown_remaining() == 30.0
        with coordinator.request_slot():
            pass
        # The next request to this origin sat out the server's wait
        # instead of piling in behind the one that was refused.
        assert clock.sleeps[0] == 30.0
        assert coordinator.cooldown_remaining() == 0.0

    def test_cooldown_only_ever_moves_later(self):
        coordinator = _coordinator()
        coordinator.note_backpressure(retry_after="60")
        coordinator.note_backpressure(retry_after="5")
        assert coordinator.cooldown_remaining() == 60.0


class TestCooldownIsRecheckedWhenTheSlotComesDue:
    """A refusal that lands while a request waits for its slot still counts.

    Two requests may be in flight, so one can be refused while the other
    has already reserved its start and is sleeping toward it. The sleeping
    one is the request under test here; the refusal is delivered from
    inside the injected sleep, which is exactly when it would arrive.
    """

    def _refused_during(self, clock, waits):
        """Return a sleep that records one refusal per entry in *waits*.

        Each sleep advances the fake clock and then, while entries remain,
        plays the part of the other in-flight request being told to back
        off for that many seconds.
        """
        pending = list(waits)
        holder: dict = {}

        def sleep(seconds: float) -> None:
            clock.sleep(seconds)
            if pending:
                holder["coordinator"].note_backpressure(
                    retry_after=str(pending.pop(0)),
                )

        return sleep, holder

    def _primed(self, waits, *, min_gap=0.25):
        clock = FakeClock()
        sleep, holder = self._refused_during(clock, waits)
        coordinator = _coordinator(clock, min_gap=min_gap, sleep_fn=sleep)
        holder["coordinator"] = coordinator
        # One request has just gone out, so the next start is a gap away
        # and the request under test has something to sleep toward.
        with coordinator.request_slot():
            pass
        assert clock.sleeps == []
        return coordinator, clock

    def test_a_cooldown_that_lands_during_the_wait_is_sat_out(self):
        coordinator, clock = self._primed([30])
        with coordinator.request_slot() as start:
            granted_at = clock.monotonic()
        # Slept the gap, was refused-by-proxy at 1000.25 for 30s, and sat
        # that out instead of going on the wire inside it.
        assert clock.sleeps == [0.25, 30.0]
        assert start == 1030.25
        assert granted_at == 1030.25
        assert coordinator.cooldown_remaining() == 0.0

    def test_a_cooldown_that_moves_again_is_sat_out_again(self):
        # One second look is not enough: the cooldown can be extended
        # while the request is sitting the first one out.
        coordinator, clock = self._primed([30, 60])
        with coordinator.request_slot() as start:
            pass
        assert clock.sleeps == [0.25, 30.0, 60.0]
        assert start == 1090.25
        assert coordinator.cooldown_remaining() == 0.0

    def test_a_cooldown_that_ends_before_the_slot_costs_nothing(self):
        # A ten-second gap, and a refusal halfway through it asking for
        # two: the reserved start already honours that wait, so the
        # request must not be pushed back a second time.
        clock = FakeClock()
        holder: dict = {}

        def sleep(seconds: float) -> None:
            clock.sleep(seconds / 2)
            holder["coordinator"].note_backpressure(retry_after="2")
            clock.sleep(seconds / 2)

        coordinator = _coordinator(clock, min_gap=10.0, sleep_fn=sleep)
        holder["coordinator"] = coordinator
        with coordinator.request_slot():
            pass
        with coordinator.request_slot() as start:
            pass
        assert clock.sleeps == [5.0, 5.0]
        assert start == 1010.0

    def test_the_request_behind_it_keeps_its_gap(self):
        coordinator, clock = self._primed([30])
        with coordinator.request_slot() as first:
            pass
        with coordinator.request_slot() as second:
            pass
        # Wherever the reservation it gave up went, the next request is
        # still a full gap behind the one that waited.
        assert round(second - first, 6) == 0.25

    def test_a_short_cooldown_costs_its_own_length_not_a_whole_gap(self):
        # The longest gap, and a one-second refusal landing just as the
        # reserved slot comes due. Nothing went out in that slot, so the
        # request belongs one second later, not a whole gap behind it.
        coordinator, clock = self._primed([1], min_gap=60.0)
        with coordinator.request_slot() as start:
            pass
        assert clock.sleeps == [60.0, 1.0]
        assert start == 1061.0
        # And the request after it is one gap behind that, not two.
        with coordinator.request_slot() as following:
            pass
        assert following == 1121.0

    def test_a_reservation_somebody_queued_behind_is_not_taken_back(self):
        # Another request has reserved the slot after this one. Handing
        # the given-up slot back would put this request's new start inside
        # that one's gap, so the later reservation stands.
        clock = FakeClock()
        holder: dict = {}
        behind: list[float] = []

        def sleep(seconds: float) -> None:
            clock.sleep(seconds)
            if not behind:
                behind.append(holder["coordinator"]._reserve()[0])
                holder["coordinator"].note_backpressure(retry_after="1")

        coordinator = _coordinator(clock, min_gap=60.0, sleep_fn=sleep)
        holder["coordinator"] = coordinator
        with coordinator.request_slot():
            pass
        with coordinator.request_slot() as start:
            pass
        assert behind == [1120.0]
        assert start == 1180.0
        assert start - behind[0] >= 60.0

    def test_an_interrupted_sit_out_gives_the_slot_back(self):
        clock = FakeClock()
        calls = {"n": 0}
        holder: dict = {}

        def sleep(seconds: float) -> None:
            calls["n"] += 1
            clock.sleep(seconds)
            if calls["n"] == 1:
                holder["coordinator"].note_backpressure(retry_after="30")
            else:
                raise KeyboardInterrupt

        coordinator = _coordinator(
            clock, min_gap=0.25, max_in_flight=1, sleep_fn=sleep,
        )
        holder["coordinator"] = coordinator
        with coordinator.request_slot():
            pass
        with pytest.raises(KeyboardInterrupt):
            coordinator.acquire()
        # A slot leaked here would deadlock every later request to the
        # origin. There is only one, so it is free only if it came back.
        assert coordinator._slots.acquire(blocking=False)
        coordinator._slots.release()


class TestAnotherProcessIsRefusedDuringTheWait:
    """A cooldown written by another Worsaga process while this one waits.

    Two coordinators stand for two processes: they share nothing but the
    state file. The one under test is waiting — for its slot, or out a
    cooldown of its own — when the other is told to back off, and must
    not go on the wire inside the wait the server asked for.
    """

    WALL = 1_700_000_000.0

    def _pair(self, tmp_path, *, min_gap, refusal, during_wait=1):
        """Return ``(waiting, other, clock, waited)``.

        Both run on one clock, wall time included, because the shared
        record holds a wall-clock deadline. *other* is refused for
        *refusal* seconds halfway through the *during_wait*-th time
        *waiting* sleeps.
        """
        clock = FakeClock()
        state = tmp_path / "backpressure.json"
        waited: list[float] = []
        holder: dict = {}

        def wall() -> float:
            return self.WALL + (clock.monotonic() - 1000.0)

        def sleep(seconds: float) -> None:
            waited.append(seconds)
            if len(waited) == during_wait:
                clock.sleep(seconds / 2)
                holder["other"].note_backpressure(retry_after=str(refusal))
                clock.sleep(seconds / 2)
            else:
                clock.sleep(seconds)

        shared = {"state_path": state, "load_state": True, "now_fn": wall}
        waiting = _coordinator(clock, min_gap=min_gap, sleep_fn=sleep, **shared)
        holder["other"] = _coordinator(clock, min_gap=min_gap, **shared)
        return waiting, holder["other"], clock, waited

    @pytest.mark.parametrize("min_gap", [0.25, 10.0])
    def test_a_request_waiting_for_its_slot_sits_it_out(self, tmp_path, min_gap):
        # At the ordinary gap the whole wait is shorter than the interval
        # between routine reads of the shared record, so a look that
        # honoured that interval would not happen at all.
        assert 0.25 < ratelimit.STATE_REFRESH_SECONDS < 10.0
        waiting, _, clock, waited = self._pair(
            tmp_path, min_gap=min_gap, refusal=60,
        )
        with waiting.request_slot():
            pass
        with waiting.request_slot() as start:
            granted_at = clock.monotonic()
        # Refused halfway through the gap, for sixty seconds from then.
        deadline = 1000.0 + min_gap / 2 + 60.0
        assert waited == [min_gap, 60.0 - min_gap / 2]
        assert start == granted_at == deadline

    def test_a_request_sitting_out_its_own_cooldown_sits_it_out(self, tmp_path):
        # A short cooldown of this process's own is running, so nothing
        # was read before the wait; the longer one the other process
        # recorded during it must still be found afterwards.
        waiting, _, clock, waited = self._pair(
            tmp_path, min_gap=0.25, refusal=60,
        )
        waiting.note_backpressure(retry_after="2")
        with waiting.request_slot() as start:
            pass
        assert waited == [2.0, 59.0]
        assert start == 1061.0

    def test_a_second_refusal_during_the_longer_wait_counts_too(self, tmp_path):
        waiting, other, clock, waited = self._pair(
            tmp_path, min_gap=0.25, refusal=60,
        )
        original = waiting._sleep

        def sleep(seconds: float) -> None:
            original(seconds)
            if len(waited) == 2:
                other.note_backpressure(retry_after="120")

        waiting._sleep = sleep
        with waiting.request_slot():
            pass
        with waiting.request_slot() as start:
            pass
        # Extended at the end of the first cooldown, for 120 s from then.
        assert start == 1000.125 + 60.0 + 120.0

    def test_an_unchanged_record_is_not_read_again(self, tmp_path, monkeypatch):
        # Looking after every wait must stay one stat: the record is only
        # parsed when it has changed.
        waiting, other, _, waited = self._pair(
            tmp_path, min_gap=0.25, refusal=60, during_wait=0,
        )
        # There is a record, and this process has read it and sat out the
        # cooldown in it.
        other.note_backpressure(retry_after="1")
        with waiting.request_slot():
            pass
        assert waited == [1.0]
        reads: list[int] = []
        looks: list[int] = []
        real_read = ratelimit._read_state
        real_look = waiting._state_fingerprint
        monkeypatch.setattr(
            ratelimit, "_read_state",
            lambda path: reads.append(1) or real_read(path),
        )
        monkeypatch.setattr(
            waiting, "_state_fingerprint",
            lambda: looks.append(1) or real_look(),
        )
        for _ in range(5):
            with waiting.request_slot():
                pass
        # Each of these waited out the gap and then looked at the record,
        # and not one of them had to parse it.
        assert waited[1:] == [0.25] * 5
        assert len(looks) == 5
        assert reads == []

    def test_a_rewrite_of_the_same_size_in_the_same_tick_is_still_seen(
        self, tmp_path,
    ):
        # Two writes of one length inside one tick of the file system's
        # clock: their size and modification time are the same, and only
        # the file itself (each write replaces it) tells them apart.
        import os

        waiting, other, clock, waited = self._pair(
            tmp_path, min_gap=0.25, refusal=60, during_wait=0,
        )
        state = tmp_path / "backpressure.json"
        other.note_backpressure(retry_after="0")
        with waiting.request_slot():
            pass
        before = state.stat()
        clock.sleep(1.5)
        other.note_backpressure(retry_after="60")
        after = state.stat()
        assert after.st_size == before.st_size
        os.utime(state, ns=(after.st_atime_ns, before.st_mtime_ns))
        with waiting.request_slot() as start:
            pass
        assert start == 1000.0 + 1.5 + 60.0

    def test_a_request_that_waited_for_its_slot_sits_it_out(self, tmp_path):
        # The only slot is in use; the next request waits for it, and
        # while it waits another process is refused. It is given the slot
        # soon after this process last looked at the record, well inside
        # the usual interval between looks, and with no gap left to wait.
        clock = FakeClock()
        shared = {
            "state_path": tmp_path / "backpressure.json",
            "load_state": True,
            "now_fn": lambda: self.WALL + (clock.monotonic() - 1000.0),
        }
        waiting = _coordinator(clock, min_gap=0.25, max_in_flight=1, **shared)
        other = _coordinator(clock, min_gap=0.25, **shared)
        blocked = threading.Event()

        class _Slots(threading.Semaphore):
            def acquire(self, blocking=True, timeout=None):
                if blocking and threading.current_thread() is not main:
                    if super().acquire(blocking=False):
                        return True
                    blocked.set()
                return super().acquire(blocking, timeout)

        main = threading.current_thread()
        waiting._slots = _Slots(1)
        assert waiting.acquire() == 1000.0
        granted: list[float] = []
        second = threading.Thread(
            target=lambda: granted.append(waiting.acquire()),
        )
        second.start()
        assert blocked.wait(10)
        other.note_backpressure(retry_after="60")
        clock.sleep(0.65)  # the request in flight takes this long
        waiting.release()
        second.join(10)
        assert not second.is_alive()
        waiting.release()
        # Sixty seconds after the refusal at 1000.0 (to within the wall
        # clock's rounding), not the moment the slot came free.
        assert granted == [pytest.approx(1060.0)]

    def test_a_look_in_progress_is_not_taken_for_one_that_finished(
        self, tmp_path, monkeypatch,
    ):
        # One request is part-way through reading a cooldown another
        # process recorded. A second request, arriving then, must not go
        # out on the strength of a look that has not finished: it waits
        # for what that look finds.
        clock = FakeClock()
        shared = {
            "state_path": tmp_path / "backpressure.json",
            "load_state": True,
            "now_fn": lambda: self.WALL + (clock.monotonic() - 1000.0),
        }
        waiting = _coordinator(clock, min_gap=0.25, **shared)
        other = _coordinator(clock, min_gap=0.25, **shared)
        other.note_backpressure(retry_after="60")
        reading, finish = threading.Event(), threading.Event()
        real_read = ratelimit._read_state

        def slow_read(path):
            if not reading.is_set():
                reading.set()
                finish.wait(10)
            return real_read(path)

        monkeypatch.setattr(ratelimit, "_read_state", slow_read)
        granted: list[float] = []

        def request():
            granted.append(waiting.acquire())

        first = threading.Thread(target=request)
        first.start()
        assert reading.wait(10)
        second = threading.Thread(target=request)
        second.start()
        # Given a moment, a second request that did not wait for the
        # first one's look would be granted inside the cooldown here.
        second.join(0.3)
        finish.set()
        first.join(10)
        second.join(10)
        assert len(granted) == 2
        assert min(granted) >= 1060.0

    def test_a_longer_cooldown_found_while_recording_ours_is_kept(
        self, tmp_path,
    ):
        # Refused for five seconds, this process writes that down and
        # finds another one already asked to wait a minute. The record
        # keeps the minute; so must this process, which has just read it.
        waiting, other, clock, waited = self._pair(
            tmp_path, min_gap=0.25, refusal=60, during_wait=0,
        )
        other.note_backpressure(retry_after="60")
        waiting.note_backpressure(retry_after="5")
        assert waiting.cooldown_remaining() == 60.0
        with waiting.request_slot() as start:
            pass
        assert start == 1060.0

    def test_a_longer_cooldown_written_just_after_ours_is_not_taken_as_read(
        self, tmp_path, monkeypatch,
    ):
        # Refused for five seconds, this process writes that down, and
        # before it looks at the file it wrote another process, refused
        # for a minute, replaces it. That look is at the other record,
        # and marking it read would hide the minute from every later look.
        waiting, other, clock, waited = self._pair(
            tmp_path, min_gap=0.25, refusal=60, during_wait=0,
        )
        real_write = ratelimit.write_private_file
        replaced: list[bool] = []

        def write_then_be_replaced(path, data):
            written = real_write(path, data)
            if not replaced:
                replaced.append(True)
                other.note_backpressure(retry_after="60")
            return written

        monkeypatch.setattr(
            ratelimit, "write_private_file", write_then_be_replaced,
        )
        waiting.note_backpressure(retry_after="5")
        assert replaced
        with waiting.request_slot() as start:
            pass
        assert waited == [60.0]
        assert start == 1060.0

    def test_its_own_record_is_not_read_back_as_news(
        self, tmp_path, monkeypatch,
    ):
        # The check above costs a comparison of what was written, not a
        # parse: the next look finds the file it already knows.
        waiting, _, _, waited = self._pair(
            tmp_path, min_gap=0.25, refusal=60, during_wait=0,
        )
        waiting.note_backpressure(retry_after="1")
        reads: list[int] = []
        real_read = ratelimit._read_state
        monkeypatch.setattr(
            ratelimit, "_read_state",
            lambda path: reads.append(1) or real_read(path),
        )
        with waiting.request_slot():
            pass
        assert waited == [1.0]
        assert reads == []


class TestRetryBudget:
    def test_budget_is_shared_and_bounded(self):
        coordinator = _coordinator()
        assert all(coordinator.take_retry_budget() for _ in range(RETRY_BUDGET))
        # The (budget + 1)th retry across the whole origin is refused, so
        # four workers meeting one limit cannot retry in lockstep.
        assert coordinator.take_retry_budget() is False

    def test_budget_recovers_after_the_window(self):
        clock = FakeClock()
        coordinator = _coordinator(clock)
        for _ in range(RETRY_BUDGET):
            coordinator.take_retry_budget()
        assert coordinator.take_retry_budget() is False
        clock.sleep(ratelimit.RETRY_BUDGET_WINDOW_SECONDS + 1)
        assert coordinator.take_retry_budget() is True


# ── Cross-process persistence ──────────────────────────────────────


class TestPersistedCooldown:
    def test_cooldown_is_written_for_other_processes(self, tmp_path):
        coordinator = _coordinator(now_fn=lambda: 1_700_000_000.0)
        coordinator.note_backpressure(retry_after="60")
        state = json.loads(
            ratelimit.backpressure_state_path().read_text(encoding="utf-8")
        )
        entry = state["origins"][ORIGIN]
        assert entry["until"] == 1_700_000_060.0
        assert entry["source"] == "retry-after"
        assert state["version"] == ratelimit.BACKPRESSURE_STATE_VERSION

    def test_a_fresh_coordinator_honours_a_recorded_cooldown(self):
        # Simulates a second process: one coordinator records, another
        # (built from scratch) reads it back and starts out in cooldown.
        writer = _coordinator(now_fn=lambda: 1_700_000_000.0)
        writer.note_backpressure(retry_after="60")

        clock = FakeClock()
        reader = OriginCoordinator(
            ORIGIN,
            min_gap=0.25,
            sleep_fn=clock.sleep,
            monotonic=clock.monotonic,
            now_fn=lambda: 1_700_000_010.0,
            rng=lambda: 0.5,
        )
        assert reader.cooldown_remaining() == 50.0
        with reader.request_slot():
            pass
        assert clock.sleeps[0] == 50.0

    def test_expired_state_is_ignored(self):
        writer = _coordinator(now_fn=lambda: 1_700_000_000.0)
        writer.note_backpressure(retry_after="10")
        reader = OriginCoordinator(
            ORIGIN, now_fn=lambda: 1_700_009_999.0, sleep_fn=lambda s: None,
        )
        assert reader.cooldown_remaining() == 0.0

    def test_a_hostile_far_future_cooldown_is_capped(self):
        ratelimit.backpressure_state_path().parent.mkdir(
            parents=True, exist_ok=True
        )
        ratelimit.backpressure_state_path().write_text(
            json.dumps({"version": 1, "origins": {
                ORIGIN: {"until": 9_999_999_999.0, "source": "retry-after"},
            }}),
            encoding="utf-8",
        )
        clock = FakeClock()
        reader = OriginCoordinator(
            ORIGIN,
            now_fn=lambda: 1_700_000_000.0,
            monotonic=clock.monotonic,
            sleep_fn=clock.sleep,
        )
        # A corrupt or malicious record cannot freeze the client for years.
        assert reader.cooldown_remaining() == MAX_RETRY_AFTER_SECONDS

    @pytest.mark.parametrize("body", ["", "{not json", "[]", '{"origins": 3}'])
    def test_corrupt_state_is_ignored(self, body):
        path = ratelimit.backpressure_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        reader = OriginCoordinator(ORIGIN, sleep_fn=lambda s: None)
        assert reader.cooldown_remaining() == 0.0

    #: Deadlines that are no number, as they read back from the file. The
    #: first is the record that made every request wait for ever.
    NOT_A_DEADLINE = {
        "the string NaN": '"NaN"',
        "a NaN literal": "NaN",
        "the string inf": '"inf"',
        "a number past a float": "1e999",
        "a whole number past a float": "1" + "0" * 400,
        "minus infinity": '"-Infinity"',
    }

    @pytest.mark.parametrize(
        "until", list(NOT_A_DEADLINE.values()), ids=list(NOT_A_DEADLINE),
    )
    def test_a_deadline_that_is_no_number_never_holds_a_request(self, until):
        path = ratelimit.backpressure_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '{"version": 1, "origins": {"%s": {"until": %s, '
            '"source": "retry-after"}}}' % (ORIGIN, until),
            encoding="utf-8",
        )

        class _Bounded(FakeClock):
            """Fails the test where a request would wait for ever."""

            def __init__(self):
                super().__init__()
                self.reads = 0

            def monotonic(self):
                self.reads += 1
                if self.reads > 1000:
                    raise AssertionError("the request was never granted")
                return super().monotonic()

        clock = _Bounded()
        reader = OriginCoordinator(
            ORIGIN, min_gap=0.25, now_fn=lambda: 1_700_000_000.0,
            monotonic=clock.monotonic, sleep_fn=clock.sleep,
        )
        assert reader.cooldown_remaining() == 0.0
        with reader.request_slot() as start:
            pass
        assert start == 1000.0
        assert clock.sleeps == []
        # Nor does it stop this process recording a refusal of its own,
        # which replaces the corrupt deadline rather than keeping it.
        reader.note_backpressure(retry_after="5")
        stored = json.loads(path.read_text(encoding="utf-8"))
        assert stored["origins"][ORIGIN]["until"] == 1_700_000_005.0
        assert reader.cooldown_remaining() == 5.0

    def test_missing_state_is_ignored(self):
        assert not ratelimit.backpressure_state_path().exists()
        reader = OriginCoordinator(ORIGIN, sleep_fn=lambda s: None)
        assert reader.cooldown_remaining() == 0.0

    def test_a_shorter_wait_never_shortens_a_stored_one(self):
        # Two processes: A is told to wait 100s, B is told 5s a moment
        # later. B's write must not release A - and every reader - early.
        writer = _coordinator(now_fn=lambda: 1_700_000_000.0)
        writer.note_backpressure(retry_after="100")
        stored = json.loads(
            ratelimit.backpressure_state_path().read_text(encoding="utf-8")
        )["origins"][ORIGIN]
        assert stored["until"] == 1_700_000_100.0

        other = OriginCoordinator(
            ORIGIN, sleep_fn=lambda s: None, now_fn=lambda: 1_700_000_010.0,
        )
        other.note_backpressure(retry_after="5")
        after = json.loads(
            ratelimit.backpressure_state_path().read_text(encoding="utf-8")
        )["origins"][ORIGIN]
        assert after["until"] == 1_700_000_100.0
        assert after["source"] == "retry-after"

    def test_a_longer_wait_does_replace_a_stored_one(self):
        writer = _coordinator(now_fn=lambda: 1_700_000_000.0)
        writer.note_backpressure(retry_after="5")
        other = OriginCoordinator(
            ORIGIN, sleep_fn=lambda s: None, now_fn=lambda: 1_700_000_001.0,
        )
        other.note_backpressure(retry_after="90")
        after = json.loads(
            ratelimit.backpressure_state_path().read_text(encoding="utf-8")
        )["origins"][ORIGIN]
        assert after["until"] == 1_700_000_091.0

    def test_an_expired_stored_deadline_does_not_win(self):
        writer = _coordinator(now_fn=lambda: 1_700_000_000.0)
        writer.note_backpressure(retry_after="30")
        # Long after that wait ended, a new short one is what applies.
        later = OriginCoordinator(
            ORIGIN, sleep_fn=lambda s: None, now_fn=lambda: 1_700_009_999.0,
        )
        later.note_backpressure(retry_after="10")
        after = json.loads(
            ratelimit.backpressure_state_path().read_text(encoding="utf-8")
        )["origins"][ORIGIN]
        assert after["until"] == 1_700_010_009.0

    def test_a_live_coordinator_picks_up_a_new_cooldown_on_acquire(self):
        # A long-lived watch loop must learn about a cooldown a CLI
        # process wrote after it started, not only at construction.
        clock = FakeClock()
        live = OriginCoordinator(
            ORIGIN, min_gap=0.0, sleep_fn=clock.sleep,
            monotonic=clock.monotonic, now_fn=lambda: 1_700_000_000.0,
        )
        assert live.cooldown_remaining() == 0.0

        writer = OriginCoordinator(
            ORIGIN, sleep_fn=lambda s: None, now_fn=lambda: 1_700_000_000.0,
            load_state=False,
        )
        writer.note_backpressure(retry_after="45")

        with live.request_slot():
            pass
        assert clock.sleeps == [45.0]

    def test_the_refresh_is_rate_limited(self, monkeypatch):
        clock = FakeClock()
        live = OriginCoordinator(
            ORIGIN, min_gap=0.0, sleep_fn=clock.sleep,
            monotonic=clock.monotonic, now_fn=lambda: 1_700_000_000.0,
        )
        stats = {"n": 0}
        real = live._state_fingerprint

        def counting():
            stats["n"] += 1
            return real()

        monkeypatch.setattr(live, "_state_fingerprint", counting)
        for _ in range(20):
            with live.request_slot():
                pass
        # A four-worker fan-out must not stat the state file per request.
        assert stats["n"] == 1

    def test_an_unchanged_file_is_not_reparsed(self, monkeypatch):
        clock = FakeClock()
        live = OriginCoordinator(
            ORIGIN, min_gap=0.0, sleep_fn=clock.sleep,
            monotonic=clock.monotonic, now_fn=lambda: 1_700_000_000.0,
        )
        parses = {"n": 0}
        real_read = ratelimit._read_state

        def counting(path):
            parses["n"] += 1
            return real_read(path)

        monkeypatch.setattr(ratelimit, "_read_state", counting)
        for _ in range(5):
            clock.sleep(ratelimit.STATE_REFRESH_SECONDS + 0.1)
            with live.request_slot():
                pass
        # The mtime/size stamp is unchanged, so nothing is re-parsed.
        assert parses["n"] == 0

    def test_expired_entries_are_pruned_on_write(self):
        path = ratelimit.backpressure_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"version": 1, "origins": {
                "https://old.example.edu": {"until": 1.0, "source": "backoff"},
                "https://live.example.edu": {
                    "until": 1_700_000_500.0, "source": "retry-after",
                },
            }}),
            encoding="utf-8",
        )
        coordinator = _coordinator(now_fn=lambda: 1_700_000_000.0)
        coordinator.note_backpressure(retry_after="30")
        origins = json.loads(path.read_text(encoding="utf-8"))["origins"]
        assert "https://old.example.edu" not in origins
        assert "https://live.example.edu" in origins
        assert ORIGIN in origins

    def test_state_file_is_owner_only(self):
        import os
        import stat

        coordinator = _coordinator()
        coordinator.note_backpressure(retry_after="30")
        path = ratelimit.backpressure_state_path()
        if os.name != "posix":
            pytest.skip("POSIX mode bits only")
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


class TestRegistry:
    def test_reset_clears_state_between_uses(self):
        first = coordinator_for(ORIGIN)
        first.note_backpressure(retry_after="60")
        ratelimit.for_testing_reset(sleep_fn=lambda s: None, load_state=False)
        second = coordinator_for(ORIGIN)
        assert second is not first
        assert second.cooldown_remaining() == 0.0

    def test_registered_coordinator_is_returned(self):
        coordinator = _coordinator()
        ratelimit.for_testing_register(coordinator)
        assert coordinator_for(f"{ORIGIN}/moodle") is coordinator


def test_max_attempts_is_small():
    # Three attempts total, not three retries per worker per request.
    assert MAX_ATTEMPTS == 3
