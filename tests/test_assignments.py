"""Tests for assignment status normalization and retrieval."""

from unittest.mock import Mock

import pytest

from worsaga.assignments import (
    get_assignment_status,
    get_assignments,
    normalize_assignment,
    normalize_assignments,
)
from worsaga.client import AssignmentNotFoundError, CourseNotFoundError


NOW = 1_700_000_000


def _assignment(**overrides):
    data = {
        "id": 10,
        "cmid": 99,
        "name": "Essay",
        "duedate": NOW + 86400,
        "cutoffdate": 0,
        "allowsubmissionsfromdate": 0,
    }
    data.update(overrides)
    return data


def test_normalize_assignment_submitted_status():
    record = normalize_assignment(
        _assignment(),
        course_id=1,
        course_shortname="ECON101",
        base_url="https://moodle.example.com",
        status_payload={
            "lastattempt": {"submission": {"status": "submitted"}},
            "feedback": {"grade": {"grade": "70"}},
        },
        now=NOW,
    )
    assert record["submitted"] is True
    assert record["submission_status"] == "submitted"
    assert record["graded"] is True
    assert record["feedback_available"] is True
    assert record["status"] == "graded"
    assert record["days_left"] == 1
    assert record["view_url"].endswith("/mod/assign/view.php?id=99")


def test_normalize_assignment_overdue_unsubmitted_is_missing():
    record = normalize_assignment(
        _assignment(duedate=NOW - 1),
        course_id=1,
        course_shortname="ECON101",
        status_payload={"lastattempt": {"submission": {"status": "new"}}},
        now=NOW,
    )
    assert record["submitted"] is False
    assert record["overdue"] is True
    assert record["status"] == "missing"


def test_normalize_assignment_future_unsubmitted_is_not_submitted():
    record = normalize_assignment(
        _assignment(duedate=NOW + 86400),
        course_id=1,
        course_shortname="ECON101",
        status_payload={"lastattempt": {"submission": {"status": "new"}}},
        now=NOW,
    )
    assert record["submitted"] is False
    assert record["overdue"] is False
    assert record["status"] == "not_submitted"


def test_normalize_assignment_no_due_date_is_not_overdue():
    record = normalize_assignment(
        _assignment(duedate=0),
        course_id=1,
        course_shortname="ECON101",
        status_payload={},
        now=NOW,
    )
    assert record["due_at"] is None
    assert record["days_left"] is None
    assert record["overdue"] is False


@pytest.mark.parametrize(("own", "group", "submitted", "status"), [
    # Another member handed the group's work in.
    ("new", "submitted", True, "submitted"),
    # Nobody has.
    ("new", "new", False, "missing"),
    # This member has done their part, and the group waits for the rest.
    ("submitted", "draft", True, "submitted"),
    (None, "submitted", True, "submitted"),
])
def test_a_groups_submission_is_every_members(own, group, submitted, status):
    attempt = {"teamsubmission": {"status": group}}
    if own is not None:
        attempt["submission"] = {"status": own}
    record = normalize_assignment(
        _assignment(duedate=1000), course_id=1, course_shortname="CS210",
        status_payload={"lastattempt": attempt}, now=2000,
    )
    assert record["submitted"] is submitted
    assert record["status"] == status


def test_normalize_assignments_handles_missing_keys():
    records = normalize_assignments(
        {"courses": [{"id": 1, "assignments": [{"id": 1, "name": "A"}]}]},
        course_map={1: "ECON101"},
        now=NOW,
    )
    assert len(records) == 1
    assert records[0]["name"] == "A"
    assert records[0]["course_shortname"] == "ECON101"


class FakeAssignmentClient:
    base_url = "https://moodle.example.com"

    def __init__(self):
        self.courses = [{"id": 1, "shortname": "ECON101"}]
        self.payload = {"courses": [{"id": 1, "assignments": [_assignment()]}]}
        self.statuses = {10: {"lastattempt": {"submission": {"status": "submitted"}}}}

    def get_courses(self):
        return self.courses

    def get_assignments_by_courses(self, course_ids):
        assert course_ids == [1]
        return self.payload

    def _get_assignment_submission_status(self, assignment_id):
        return self.statuses[assignment_id]


def test_get_assignments_fetches_statuses():
    records = get_assignments(FakeAssignmentClient(), course_id=1, now=NOW)
    assert len(records) == 1
    assert records[0]["submitted"] is True


def test_get_assignments_degrades_when_status_missing():
    client = FakeAssignmentClient()
    client._get_assignment_submission_status = Mock(
        side_effect=RuntimeError("no permission"),
    )
    records = get_assignments(client, course_id=1, now=NOW)
    assert len(records) == 1
    assert records[0]["submitted"] is None


def test_get_assignment_status_returns_one_record():
    record = get_assignment_status(FakeAssignmentClient(), course_id=1, assignment_id=10)
    assert record["id"] == 10


def test_get_assignment_status_raises_for_missing_assignment():
    with pytest.raises(ValueError, match="No assignment"):
        get_assignment_status(FakeAssignmentClient(), course_id=1, assignment_id=99)


def test_non_enrolled_course_is_not_fabricated_into_a_target():
    """An unknown course id used to become a synthetic target.

    ``_course_targets`` returned ``{"id": <id>, "shortname": str(<id>)}``,
    which sent the unknown id to Moodle and, on a permissive server, showed
    a record for a course this account is not in.
    """
    client = FakeAssignmentClient()
    client.get_assignments_by_courses = Mock(
        side_effect=AssertionError("must not reach Moodle"),
    )
    with pytest.raises(CourseNotFoundError) as exc_info:
        get_assignments(client, course_id=999999, now=NOW)
    assert exc_info.value.course_id == 999999


def test_assignment_outside_the_course_never_reaches_submission_status():
    """Child-object scope: only the course's own assignment ids are probed."""
    client = FakeAssignmentClient()
    seen = []
    client._get_assignment_submission_status = lambda aid: (
        seen.append(aid) or client.statuses.get(aid, {})
    )
    with pytest.raises(AssignmentNotFoundError):
        get_assignment_status(client, course_id=1, assignment_id=7401)
    assert seen == [10]  # the course's own assignment, and nothing else


class TestOnlyTheListingsOwnAssignmentsAreAskedAbout:
    """An assignment id goes to Moodle on trust; the listing vouches for it.

    The listing was asked for the requested courses only, so it can only
    vouch for an assignment it puts in one of them, with an id that can
    name one. A server that answers with anything else is inconsistent,
    and nothing it said about that entry is asked about in turn, nor
    returned as one of the course's assignments.
    """

    def _client(self, payload):
        client = FakeAssignmentClient()
        client.payload = payload
        asked = []
        client._get_assignment_submission_status = lambda aid: (
            asked.append(aid) or client.statuses.get(aid, {})
        )
        return client, asked

    def _asked(self, payload):
        """Return ``(status requests made, ids of the records returned)``."""
        client, asked = self._client(payload)
        records = get_assignments(client, course_id=1, now=NOW)
        return asked, [record["id"] for record in records]

    def test_one_listed_under_a_course_nobody_asked_about(self):
        asked, returned = self._asked({"courses": [
            {"id": 1, "assignments": [_assignment()]},
            {"id": 77, "assignments": [_assignment(id=31)]},
        ]})
        assert asked == returned == [10]

    def test_one_that_says_it_belongs_to_another_course(self):
        asked, returned = self._asked({"courses": [{"id": 1, "assignments": [
            _assignment(course=1),
            _assignment(id=31, course=77),
        ]}]})
        assert asked == returned == [10]

    @pytest.mark.parametrize("child_id", [0, -5, None, "x", True, 3.5, "12a"])
    def test_one_whose_id_names_nothing(self, child_id):
        bad = _assignment()
        if child_id is None:
            del bad["id"]
        else:
            bad["id"] = child_id
        asked, returned = self._asked({"courses": [{"id": 1, "assignments": [
            bad, _assignment(id=31),
        ]}]})
        assert asked == returned == [31]

    def test_a_listing_without_a_course_id_vouches_for_nothing(self):
        asked, returned = self._asked({"courses": [
            {"assignments": [_assignment()]},
            "not a course",
            {"id": 1, "assignments": ["not an assignment", _assignment(id=31)]},
        ]})
        assert asked == returned == [31]

    def test_an_id_given_as_digits_is_still_one(self):
        asked, returned = self._asked({"courses": [{"id": "1", "assignments": [
            _assignment(id="31", course="1"),
        ]}]})
        assert asked == returned == [31]

    def test_one_listed_under_one_requested_course_naming_another(self):
        # Both courses were asked about at once. An entry under course 1
        # that says it is course 2's contradicts itself, and was returned
        # as course 1's.
        client, asked = self._client({"courses": [
            {"id": 1, "assignments": [
                _assignment(course=1), _assignment(id=31, course=2),
            ]},
            {"id": 2, "assignments": [_assignment(id=32, course=2)]},
        ]})
        client.courses = [
            {"id": 1, "shortname": "ECON101"}, {"id": 2, "shortname": "STAT120"},
        ]
        client.get_assignments_by_courses = lambda course_ids: client.payload
        records = get_assignments(client, now=NOW)
        assert sorted(asked) == [10, 32]
        assert sorted(
            (record["course_id"], record["id"]) for record in records
        ) == [(1, 10), (2, 32)]

    def test_one_status_is_never_another_course_s_assignment(self):
        # Asked about assignment 32 of course 1, a listing that puts 32
        # in course 77 has not said course 1 has one.
        client, asked = self._client({"courses": [
            {"id": 77, "assignments": [_assignment(id=32, course=77)]},
            {"id": 1, "assignments": [_assignment(id=31, course=1)]},
        ]})
        with pytest.raises(AssignmentNotFoundError):
            get_assignment_status(client, course_id=1, assignment_id=32)
        assert asked == [31]


def test_include_feedback_is_a_noop_without_broad_grade_fetch():
    """include_feedback must not require (or trigger) mod_assign_get_grades.

    The broad grade fetch was removed in 0.6.0: feedback derives from the
    per-user submission status only. FakeAssignmentClient deliberately has
    no get_assignment_grades method, so any reintroduced call would fail.
    """
    records = get_assignments(
        FakeAssignmentClient(), course_id=1, include_feedback=True, now=NOW,
    )
    assert len(records) == 1
    assert records[0]["submitted"] is True
