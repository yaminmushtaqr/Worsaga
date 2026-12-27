"""Tests for the shared course-identifier resolver.

The matching *semantics* (exact short-code, unambiguous prefix, ambiguity,
not-found) are also exercised via the CLI re-export in
``tests/test_cli.py::TestResolveCourseId``; these focus on the shared
module's own surface — int passthrough, the structured ambiguity error, and
resolving against a pre-fetched course list.
"""

from unittest.mock import MagicMock

import pytest

from worsaga.courses import (
    course_label,
    CourseAmbiguousError,
    CourseResolutionError,
    resolve_course_id,
    shown_course_code,
)


def _client(courses):
    client = MagicMock()
    client.get_courses.return_value = courses
    return client


def test_integer_argument_resolves_when_enrolled():
    client = _client([{"id": 42, "shortname": "ECON101"}])
    assert resolve_course_id(client, 42) == 42


def test_digit_string_resolves_when_enrolled():
    client = _client([{"id": 42, "shortname": "ECON101"}])
    assert resolve_course_id(client, "42") == 42


def test_numeric_id_outside_enrolment_is_refused():
    # A numeric id used to be trusted verbatim and handed straight to
    # Moodle; it is now checked against the enrolment list first.
    client = _client([{"id": 10, "shortname": "ECON101"}])
    with pytest.raises(CourseResolutionError, match="not enrolled"):
        resolve_course_id(client, 999999)
    with pytest.raises(CourseResolutionError, match="not enrolled"):
        resolve_course_id(client, "999999")


@pytest.mark.parametrize(
    "written", ["123_45", "+12345", "\uff11\uff12\uff13\uff14\uff15"],
    ids=["underscore", "sign", "full-width digits"],
)
def test_only_digits_are_a_numeric_id(written):
    # int() reads each of these as 12345, and the account has a course
    # 12345, so the short code selected the wrong course.
    courses = [
        {"id": 11, "shortname": written},
        {"id": 12345, "shortname": "ECON101"},
    ]
    assert resolve_course_id(None, written, courses=courses) == 11


def test_digits_with_space_around_them_are_still_an_id():
    courses = [{"id": 42, "shortname": "ECON101"}]
    assert resolve_course_id(None, " 42 ", courses=courses) == 42


@pytest.mark.parametrize(
    ("given", "as_id", "as_code"),
    [("42", 42, None), ("123_45", None, "123_45"), ("+42", None, "+42")],
)
def test_offline_search_reads_an_id_by_the_same_rule(
    capsys, given, as_id, as_code,
):
    from unittest.mock import patch

    from worsaga.cli import main

    empty = {"hits": [], "index": {"documents": 0, "pages": 0, "courses": 0,
                                   "last_indexed_at": None}}
    with patch("worsaga.cli.search_text_index", return_value=empty) as search:
        main(["--json", "search-text", "supply", "--course", given])
    assert search.call_args.kwargs["course_id"] == as_id
    assert search.call_args.kwargs["course_shortname"] == as_code


def test_the_mcp_server_reads_an_id_by_the_same_rule():
    pytest.importorskip("mcp")
    from worsaga import mcp_server

    assert mcp_server._numeric_course_id("42") == 42
    assert mcp_server._numeric_course_id("123_45") is None
    assert mcp_server._means_all_courses("0") is True
    assert mcp_server._means_all_courses(" 00 ") is True
    assert mcp_server._means_all_courses("0_0") is False


def test_numeric_id_checked_against_prefetched_courses_without_fetch():
    client = _client([])
    courses = [{"id": 42, "shortname": "ECON101"}]
    assert resolve_course_id(client, 42, courses=courses) == 42
    client.get_courses.assert_not_called()


@pytest.mark.parametrize("blank", ["", "   ", "\t", " \n ", "\x1b[0m "])
def test_a_blank_course_names_no_course(blank):
    # Compared as it was, what is left of it - the empty string - is the
    # start of every code: it picked whichever course has a stem of two
    # characters or fewer.
    client = _client([
        {"id": 10, "shortname": "ECON101"},
        {"id": 77, "shortname": "AA-101"},
    ])
    with pytest.raises(CourseResolutionError, match="blank"):
        resolve_course_id(client, blank)
    client.get_courses.assert_not_called()


def test_the_command_refuses_a_blank_course_without_a_request(capsys):
    from unittest.mock import patch

    from worsaga import cli
    from worsaga.demo import DemoMoodleClient

    asked = []

    class _WithAShortStem(DemoMoodleClient):
        def get_courses(self):
            asked.append(True)
            return [
                *super().get_courses(),
                {"id": 777, "shortname": "AA-101", "fullname": "Short stem"},
            ]

    status = 0
    with patch.object(cli, "_client", lambda args: _WithAShortStem()):
        try:
            cli.main(["grades", "   "])
        except SystemExit as exc:
            status = exc.code
    assert status not in (0, None)
    assert "blank" in capsys.readouterr().err
    assert asked == []


def test_exact_shortcode_is_case_insensitive():
    client = _client([{"id": 10, "shortname": "ECON101", "fullname": "Economics"}])
    assert resolve_course_id(client, "econ101") == 10


def test_ambiguous_prefix_raises_with_candidate_dicts():
    courses = [
        {"id": 30, "shortname": "CS210_2526", "fullname": "AI (2025/26)"},
        {"id": 31, "shortname": "CS210_2425", "fullname": "AI (2024/25)"},
    ]
    with pytest.raises(CourseAmbiguousError) as exc_info:
        resolve_course_id(_client(courses), "CS210")

    exc = exc_info.value
    # It is also a CourseResolutionError, so "could not resolve" callers work.
    assert isinstance(exc, CourseResolutionError)
    assert exc.query == "CS210"
    assert {c["id"] for c in exc.candidates} == {30, 31}
    assert "ambiguous" in str(exc)
    assert "CS210_2526" in str(exc) and "CS210_2425" in str(exc)


def test_unknown_name_raises_resolution_error_with_query():
    with pytest.raises(CourseResolutionError, match="no enrolled course"):
        resolve_course_id(_client([{"id": 1, "shortname": "ECON101"}]), "NOPE")


def test_accepts_prefetched_courses_without_calling_client():
    client = _client([])  # would return [] if fetched
    courses = [{"id": 7, "shortname": "PSY110", "fullname": "Psychology"}]
    assert resolve_course_id(client, "PSY110", courses=courses) == 7
    client.get_courses.assert_not_called()


# ── A code as it is shown ────────────────────────────────────────

_OVERRIDE = "\u202e"
_COLOUR = "\x1b[31m"


def _named(*pairs):
    return [{"id": cid, "shortname": name} for cid, name in pairs]


@pytest.mark.parametrize("hidden", [_OVERRIDE, _COLOUR, "\x9b0m", "\ufeff"])
def test_a_code_resolves_as_the_listing_shows_it(hidden):
    # The listing strips the code; the comparison used the raw spelling,
    # so what was on screen was reported as not found.
    courses = _named((7, f"AB{hidden}123"), (8, "CC303"))
    assert resolve_course_id(None, "AB123", courses=courses) == 7
    assert resolve_course_id(None, "ab123", courses=courses) == 7
    # A caller pasting back the raw spelling is understood too.
    assert resolve_course_id(None, f"AB{hidden}123", courses=courses) == 7


def test_two_courses_shown_under_one_code_are_ambiguous_with_their_ids():
    # It used to select the second course, the one really called AB123.
    courses = _named((7, f"AB{_OVERRIDE}123"), (9, "AB123"), (8, "CC303"))
    with pytest.raises(CourseAmbiguousError) as exc_info:
        resolve_course_id(None, "AB123", courses=courses)
    assert sorted(c["id"] for c in exc_info.value.candidates) == [7, 9]
    message = str(exc_info.value)
    assert "(id 7)" in message and "(id 9)" in message
    assert _OVERRIDE not in message
    # The numeric id still selects either of them.
    assert resolve_course_id(None, 7, courses=courses) == 7
    assert resolve_course_id(None, "9", courses=courses) == 9


def test_a_prefix_is_matched_against_the_shown_code():
    courses = _named((7, f"ECON{_COLOUR}101_2526"), (8, "CC303"))
    assert resolve_course_id(None, "ECON101", courses=courses) == 7


def test_messages_name_codes_without_control_sequences():
    courses = _named((7, f"ECON{_COLOUR}101_A"), (9, f"ECON101{_OVERRIDE}_B"))
    with pytest.raises(CourseAmbiguousError) as exc_info:
        resolve_course_id(None, "ECON101", courses=courses)
    assert "\x1b" not in str(exc_info.value) and _OVERRIDE not in str(exc_info.value)
    with pytest.raises(CourseResolutionError) as exc_info:
        resolve_course_id(None, "ZZ999", courses=courses)
    assert "\x1b" not in str(exc_info.value) and _OVERRIDE not in str(exc_info.value)
    assert "ECON101_A" in str(exc_info.value)


# ── One spelling for what is shown and what is matched ───────────

#: Shaped like a Moodle token, assembled so no tracked file holds one.
_SECRET = "3c2b1a09" + "f8e7d6c5" + "b4a39281" + "7f6e5d4c"


def test_codes_that_differ_only_in_line_breaks_are_ambiguous():
    # The listing shows both as "AB 123"; resolving that used to select
    # the second course, the one really spelt with a space.
    courses = _named((7, "AB\r123"), (9, "AB 123"), (8, "CC303"))
    with pytest.raises(CourseAmbiguousError) as exc_info:
        resolve_course_id(None, "AB 123", courses=courses)
    assert sorted(c["id"] for c in exc_info.value.candidates) == [7, 9]
    assert "(id 7)" in str(exc_info.value) and "(id 9)" in str(exc_info.value)


@pytest.mark.parametrize(
    ("shortname", "typed"),
    [
        ("\rAB123", "AB123"),
        ("AB123\t", "AB123"),
        ("AB \u2028 123", "AB 123"),
        ("AB  123", "AB 123"),
        ("A?token=CLASSVALUE", "A?token=***"),
    ],
)
def test_the_code_a_listing_shows_resolves(shortname, typed):
    from worsaga.courses import shown_course_code

    courses = _named((7, shortname), (8, "CC303"))
    assert shown_course_code(shortname) == typed
    assert resolve_course_id(None, typed, courses=courses) == 7


@pytest.mark.parametrize(
    ("shortname", "hidden"),
    [
        # An escape followed by a hexadecimal digit is a whole escape
        # sequence: stripped before it was redacted, the code lost the
        # secret's first character and showed the other 31.
        (f"AB\x1b{_SECRET}", _SECRET[1:]),
        ("AB\x1b&token=OTHER999", "OTHER999"),
    ],
)
def test_a_code_is_redacted_before_it_is_stripped(shortname, hidden):
    from worsaga.redact import remember_secret

    remember_secret(_SECRET)
    courses = _named((7, shortname), (8, "CC303"))
    with pytest.raises(CourseResolutionError) as exc_info:
        resolve_course_id(None, "ZZ999", courses=courses)
    assert hidden not in str(exc_info.value)
    assert "CC303" in str(exc_info.value)
    # Both share the stem "AB", so the message lists both codes.
    with pytest.raises(CourseAmbiguousError) as exc_info:
        resolve_course_id(
            None, "AB", courses=_named((7, f"AB_{shortname}"), (9, "AB_2526")),
        )
    assert "AB_2526" in str(exc_info.value)
    assert hidden not in str(exc_info.value)

_AWKWARD_CODES = [(101, "\rAA101"), (102, "A?token=CLASSVALUE"), (103, "BB  202\t")]


def _awkward_client():
    from worsaga.demo import DemoMoodleClient

    class AwkwardCodes(DemoMoodleClient):
        def get_courses(self):
            courses = super().get_courses()
            names = dict(_AWKWARD_CODES)
            return [
                {**course, "shortname": names.get(course["id"], course["shortname"])}
                for course in courses
            ]

    return AwkwardCodes


def test_every_listing_shows_the_code_the_resolver_matches(capsys):
    import json
    from unittest.mock import patch

    from worsaga import cli, mcp_server

    client_class = _awkward_client()
    raw = client_class().get_courses()
    with patch.object(cli, "DemoMoodleClient", client_class):
        cli.main(["--demo", "--json", "courses"])
        listed = json.loads(capsys.readouterr().out)
        cli.main(["--demo", "courses"])
        table = capsys.readouterr().out
    with patch.object(mcp_server, "_get_client", return_value=client_class()):
        records = mcp_server.list_courses()
    expected = {101: "AA101", 102: "A?token=***", 103: "BB 202"}
    for source in (listed, records):
        shown = {course["id"]: course["shortname"] for course in source}
        for course_id, code in expected.items():
            assert shown[course_id] == code
            assert resolve_course_id(None, code, courses=raw) == course_id
    for code in expected.values():
        assert f"  {code} " in table


def test_an_ambiguous_codes_candidates_are_listed_as_the_listings_list_them(
    capsys,
):
    import json
    from unittest.mock import patch

    from worsaga import cli, mcp_server
    from worsaga.demo import DemoMoodleClient

    class TwoSpellings(DemoMoodleClient):
        # Both are listed as "AB 123", one spelt with a line break.
        def get_courses(self):
            courses = super().get_courses()
            courses[0].update(shortname="AB\r123", fullname="Intro\x1b[2J one")
            courses[1].update(shortname="AB 123", fullname="Intro\u202e two")
            return courses

    with patch.object(cli, "DemoMoodleClient", TwoSpellings):
        cli.main(["--demo", "--json", "courses"])
        listed = json.loads(capsys.readouterr().out)
        with pytest.raises(SystemExit):
            cli.main(["--demo", "--json", "contents", "AB 123"])
        from_the_cli = json.loads(capsys.readouterr().out)
    with patch.object(mcp_server, "_get_client", return_value=TwoSpellings()):
        records = mcp_server.list_courses()
        from_the_server = mcp_server.get_course_contents(course_id="AB 123")
    for answer, listing in ((from_the_cli, listed), (from_the_server, records)):
        assert answer["error_code"] == "course_ambiguous"
        expected = [
            {key: course[key] for key in ("id", "shortname", "fullname")}
            for course in listing if course["shortname"] == "AB 123"
        ]
        assert len(expected) == 2
        assert answer["candidates"] == expected


class TestCourseLabel:
    """What a message calls a course that was asked for by its id."""

    def _client(self, code):
        client = MagicMock()
        client.listed_course_code.return_value = code
        return client

    def test_the_code_as_a_listing_shows_it(self):
        client = self._client("  ECON101\x1b[31m ")
        assert course_label(client, 7) == shown_course_code("  ECON101\x1b[31m ")
        assert course_label(client, 7).strip() == "ECON101"
        client.listed_course_code.assert_called_with(7)

    @pytest.mark.parametrize("code", ["", "   ", None, 12])
    def test_the_id_when_there_is_no_code_to_show(self, code):
        assert course_label(self._client(code), 7) == "7"

    def test_the_id_from_a_client_that_keeps_no_codes(self):
        assert course_label(object(), 7) == "7"
        assert course_label(MagicMock(), "7") == "7"
