"""What a command answers when there is little, or nothing, to show.

An empty table, a week that is not there and a misspelt word each look the
same from outside unless the command says which it was, and a program
reading ``--json`` has to be told as much as a person is.
"""

import io
import json
import re
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

from worsaga.cache import CacheStore
from worsaga.cli import main
from worsaga.client import (
    SERVICE_DISABLED_MESSAGE,
    CourseNotFoundError,
    MoodleRateLimitedError,
    MoodleRequestError,
    MoodleResponseError,
    MoodleServiceDisabledError,
)
from worsaga.demo import DEMO_BASE_URL, DEMO_USERID, DemoMoodleClient
from worsaga.principal import scope_key


def _run(argv, capsys, client=None):
    """Run a command; return its exit code, its output and its errors."""
    code = 0
    try:
        if client is None:
            main(argv)
        else:
            with patch("worsaga.cli._client", return_value=client):
                main(argv)
    except SystemExit as exc:
        code = exc.code or 0
    said = capsys.readouterr()
    return code, said.out, said.err


def _gradebook(*items, refused=()):
    client = MagicMock()
    client.get_courses.return_value = [
        {"id": 1, "shortname": "ECON101", "fullname": "Economics"},
        *({"id": cid, "shortname": f"CS{cid}", "fullname": "Closed"}
          for cid in refused),
    ]

    def _items(course_id):
        if course_id in refused:
            raise MoodleRequestError(
                "Moodle API error: you may not view these grades",
                errorcode="nopermissiontoviewgrades",
            )
        return {"usergrades": [{"gradeitems": list(items)}]}

    client.get_user_grade_items.side_effect = _items
    return client


BLANK = {"id": 8, "itemname": "Problem Set 2", "gradeformatted": ""}


def test_a_course_left_under_the_same_code_is_pointed_to_by_its_id(
    capsys, monkeypatch, tmp_path,
):
    from worsaga.textindex import TextIndexStore, demo_index_path

    monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "search.db"))
    scope = scope_key(DEMO_BASE_URL, DEMO_USERID)
    with TextIndexStore(demo_index_path()) as store:
        store.bind_principal(scope, DEMO_USERID)
        for cid, code, text in (
            (201, "BB202", "nothing here"), (202, "bb202", "gradient"),
            (203, "BB202", "gradient"), (204, "CC303", "gradient"),
        ):
            store.upsert_document(
                scope, f"{cid}:doc", "fp",
                {"course_id": cid, "course_shortname": code}, [(1, text)],
            )
    gone = {
        cid: {"shortname": code, "since": 1}
        for cid, code in ((201, "BB202"), (202, "bb202"), (204, "CC303"))
    }
    with patch.object(TextIndexStore, "unenrolled_courses", lambda *_: gone):
        search = ["--demo", "search-text", "gradient"]
        _, _, err = _run([*search, "--course", "BB202"], capsys)
        assert "--include-unenrolled --course 202 to see" in err
        _, _, err = _run([*search, "--course", "CC303"], capsys)
        assert "add --include-unenrolled to see" in err
        _, _, err = _run(search, capsys)
        assert "2 more" in err and "add --include-unenrolled to see" in err
        # Two courses left under one code and none taken now, and what is
        # searched for in the first of them.
        with TextIndexStore(demo_index_path()) as store:
            store._conn.execute("DELETE FROM documents WHERE course_id = 203")
        _, _, err = _run(
            ["--demo", "search-text", "nothing", "--course", "BB202"], capsys,
        )
        assert "--include-unenrolled --course 201 to see" in err


class TestGradesWithNoneToShow:
    def test_items_without_a_grade_are_counted(self, capsys):
        client = _gradebook(BLANK, {**BLANK, "id": 9}, refused=(2, 3))
        code, out, err = _run(["grades"], capsys, client)
        assert code == 0
        assert "2 grade item(s) are listed without one" in out
        assert "--all" in out
        assert "Skipped 2 course gradebook(s)" in err
        _, everything, _ = _run(["grades", "--all"], capsys, client)
        assert everything.count("Problem Set 2") == 2

    def test_an_empty_gradebook_is_still_empty(self, capsys):
        _, out, err = _run(["-q", "grades"], capsys, _gradebook())
        assert out.strip() == "No grade items found."
        assert err == ""

    @pytest.mark.parametrize("mode", [[], ["--json"]])
    def test_gradebooks_that_could_not_be_reached_are_not_refused(
        self, capsys, mode,
    ):
        client = _gradebook(BLANK, refused=(2,))
        read = client.get_user_grade_items.side_effect

        def _drops(course_id):
            if course_id == 3:
                raise TimeoutError("timed out")
            return read(course_id)

        client.get_courses.return_value.append(
            {"id": 3, "shortname": "CS3", "fullname": "Slow"},
        )
        client.get_user_grade_items.side_effect = _drops
        code, out, err = _run([*mode, "grades", "--all"], capsys, client)
        assert code == 0 and "Problem Set 2" in out
        assert "Skipped 1 course gradebook(s) that Moodle would not" in err
        assert "Could not read 1 course gradebook(s)" in err and "timed out" in err

    def test_no_gradebook_reached_is_a_failure(self, capsys):
        client = _gradebook(BLANK)
        client.get_user_grade_items.side_effect = TimeoutError("timed out")
        code, out, _ = _run(["--json", "grades"], capsys, client)
        assert code == 1
        assert json.loads(out)["error_code"] == "network"
        code, out, err = _run(["grades"], capsys, client)
        assert code == 1 and out == "" and "timed out" in err
        code, out, _ = _run(["--json", "grades", "--summary"], capsys, client)
        assert code == 1 and json.loads(out)["error_code"] == "network"

    @pytest.mark.parametrize(("failure", "error_code", "said"), [
        (MoodleResponseError("the reply was not JSON"), "moodle_error",
         "no gradebook could be read"),
        (MoodleRequestError("Moodle API error: x", errorcode="dmlreadexception"),
         "moodle_error", "no gradebook could be read"),
        (MoodleRequestError("Moodle API error: hidden", errorcode="nopermissions"),
         "moodle_error", "does not allow this account"),
        (MoodleRequestError(SERVICE_DISABLED_MESSAGE, errorcode="servicenotavailable"),
         "service_disabled", None),
    ])
    def test_what_kept_every_gradebook_back_is_said(
        self, capsys, failure, error_code, said,
    ):
        client = _gradebook(BLANK)
        client.get_user_grade_items.side_effect = failure
        for command in (["grades"], ["grades", "--summary"]):
            code, out, _ = _run(["--json", *command], capsys, client)
            answer = json.loads(out)
            assert (code, answer["error_code"]) == (1, error_code)
            if said:
                assert said in answer["error"]
            else:
                assert answer["error"] == SERVICE_DISABLED_MESSAGE

    @pytest.mark.parametrize("reply", [
        {"usergrades": None}, {}, [], None, {"usergrades": [None]},
        {"usergrades": [{"gradeitems": None}]}, {"usergrades": [{}]},
        {"usergrades": [{"gradeitems": [None]}]},
        # An item that does not say which one it is.
        {"usergrades": [{"gradeitems": [{}]}]},
        {"usergrades": [{"gradeitems": [{"graderaw": 71, "itemname": " "}]}]},
        *({"usergrades": [{"gradeitems": [item]}]} for item in (
            {"id": True}, {"id": 1.8}, {"id": -1}, {"id": 0}, {"id": "x"},
            {"id": "\u00b2"}, {"id": "7" * 19}, {"id": 10**18}, {"itemtype": 3},
            {"itemname": "<p>&nbsp;</p>"},
        )),
        {"usergrades": [{"gradeitems": [BLANK, {}]}]},
    ])
    def test_a_gradebook_that_is_not_one_is_not_an_empty_one(
        self, capsys, monkeypatch, reply,
    ):
        client = _gradebook()
        client.get_user_grade_items.side_effect = lambda cid: reply
        for command in (["grades"], ["grades", "--summary"]):
            code, out, _ = _run(["--json", *command], capsys, client)
            assert code == 1
            assert "no gradebook could be read" in json.loads(out)["error"]
        # The same through MCP, which answered with an empty list.
        mcp_server = pytest.importorskip("worsaga.mcp_server")
        monkeypatch.setattr(mcp_server, "_get_client", lambda: client)
        # Of one course by name as of all, and for the summary.
        for tool in (mcp_server.get_grades, mcp_server.get_grade_summary):
            for course in (None, 1):
                answer = tool(course)
                assert answer["error_code"] == "moodle_error"
                assert "no gradebook could be read" in answer["error"]

    @pytest.mark.parametrize("item", [
        {"id": 7}, {"id": "7"}, {"itemid": 7}, {"itemtype": "course"},
        {"itemname": "Essay"}, {"id": None, "itemid": 7},
    ])
    def test_an_item_that_says_which_it_is_is_one(self, capsys, item):
        code, out, _ = _run(
            ["--json", "grades", "--all"], capsys, _gradebook(item),
        )
        assert code == 0
        [record] = json.loads(out)
        assert record["item_id"] == (7 if 7 in item.values() or "7" in item.values()
                                     else None)

    @pytest.mark.parametrize("wrong", [True, 1.8, -1])
    def test_what_is_no_id_is_not_read_as_one(self, capsys, wrong):
        """``true`` is 1 to Python, and stood in for the grade that is."""
        code, out, _ = _run(
            ["--json", "grades", "--all"], capsys,
            _gradebook({"id": wrong, "itemname": "Essay"}),
        )
        assert code == 0
        assert [grade["item_id"] for grade in json.loads(out)] == [None]

    def test_a_reply_with_such_items_leaves_the_grades_there_were(self, tmp_path):
        from worsaga.cache import CacheStore
        from worsaga.sync import run_sync

        path = tmp_path / "cache.db"
        client = _gradebook({"id": 1, "itemname": "Essay", "gradeformatted": "84"})
        client.verified_userid = 42
        first = run_sync(client, cache_path=path, categories="grades", now=1000)
        assert first["categories"]["grades"]["synced"]
        client.get_user_grade_items.side_effect = lambda course: {
            "usergrades": [{"gradeitems": [{"id": True}]}],
        }
        second = run_sync(client, cache_path=path, categories="grades", now=2000)
        assert second["outcome"] == "failed" and second["changes"] == []
        with CacheStore(path) as cache:
            [(scope,)] = cache._conn.execute(
                "SELECT DISTINCT site FROM category_syncs",
            ).fetchall()
            grades = cache.get_items(scope, "grades")
        assert "Essay" in str(grades) and "84" in str(grades)

    @pytest.mark.parametrize("order", [(0, 1), (1, 0)])
    def test_the_sites_own_decision_is_what_is_said(self, capsys, order):
        """Whichever course answered with it: no other reason, and no
        trying again, comes before web services being switched off."""
        failures = [
            TimeoutError("timed out"),
            MoodleServiceDisabledError(errorcode="enablewsdescription"),
        ]
        client = _gradebook(BLANK)
        client.get_courses.return_value = [
            {"id": 1, "shortname": "ECON101"}, {"id": 2, "shortname": "CS210"},
        ]

        def fail(course_id):
            raise failures[order[course_id - 1]]

        client.get_user_grade_items.side_effect = fail
        code, out, _ = _run(["--json", "grades"], capsys, client)
        assert code == 1
        assert json.loads(out) == {
            "error": SERVICE_DISABLED_MESSAGE, "error_code": "service_disabled",
        }

    @pytest.mark.parametrize(("failure", "error_code", "said"), [
        (MoodleRequestError("Moodle API error: hidden", errorcode="nopermissions"),
         "moodle_error", "to view its gradebook in this course"),
        (MoodleRateLimitedError("asked to wait"), "rate_limited", "asked to wait"),
        (MoodleServiceDisabledError(errorcode="enablewsdescription"),
         "service_disabled", SERVICE_DISABLED_MESSAGE),
    ])
    def test_an_agent_is_told_why_for_one_course_too(
        self, monkeypatch, failure, error_code, said,
    ):
        """It got an exception's text and no code for the course it named,
        and an answer it could act on for all of them."""
        mcp_server = pytest.importorskip("worsaga.mcp_server")
        client = _gradebook(BLANK)
        client.get_user_grade_items.side_effect = failure
        monkeypatch.setattr(mcp_server, "_get_client", lambda: client)
        for tool in (mcp_server.get_grades, mcp_server.get_grade_summary):
            answer = tool(1)
            assert answer["error_code"] == error_code
            assert said in answer["error"]

    def test_a_course_that_is_gone_is_said_to_be(self, monkeypatch):
        """Withdrawn since the list of courses was read."""
        mcp_server = pytest.importorskip("worsaga.mcp_server")
        client = _gradebook(BLANK)
        client.get_user_grade_items.side_effect = CourseNotFoundError(1)
        monkeypatch.setattr(mcp_server, "_get_client", lambda: client)
        for tool in (mcp_server.get_grades, mcp_server.get_grade_summary):
            assert tool(1)["error_code"] == "course_not_found"

    @pytest.mark.parametrize("given", [
        1_700_000_000_000, 10**18, 10**30, 1e999, -10**13,
    ])
    def test_a_grade_with_no_date_for_its_date_is_still_a_grade(
        self, capsys, given,
    ):
        """In milliseconds, say. It ended the command, and every course's
        grades with it."""
        client = _gradebook({
            "id": 7, "itemname": "Essay", "gradeformatted": "71",
            "gradedategraded": given,
        })
        for command in (["--json", "grades"], ["grades"], ["grades", "--summary"]):
            code, out, err = _run(command, capsys, client)
            assert code == 0, err
        code, out, _ = _run(["--json", "grades"], capsys, client)
        [grade] = json.loads(out)
        assert (grade["item_name"], grade["graded_iso"]) == ("Essay", "")

    def test_a_course_that_can_be_read_is_still_answered_for(self, monkeypatch):
        mcp_server = pytest.importorskip("worsaga.mcp_server")
        client = _gradebook(BLANK, refused=(2,))
        monkeypatch.setattr(mcp_server, "_get_client", lambda: client)
        assert [grade["course_id"] for grade in mcp_server.get_grades()] == [1]

    def test_the_summary_says_what_it_leaves_out(self, capsys):
        _, out, err = _run(
            ["grades", "--summary"], capsys, _gradebook(BLANK, refused=(2,)),
        )
        assert "Grade items: 1" in out
        assert "Skipped 1 course gradebook(s)" in err


class TestAStatusThatIsNotOne:
    def test_is_an_error_naming_the_ones_there_are(self, capsys):
        code, out, err = _run(
            ["--demo", "assignments", "--status", "bogus"], capsys,
        )
        assert code == 1 and out == ""
        assert "'bogus'" in err and "not_submitted" in err

    def test_a_blank_one_is_an_error_too(self, capsys):
        # Also where Moodle gave an assignment no status.
        with patch("worsaga.cli.get_assignments_data", return_value=[
            {"id": 1, "name": "Essay", "submission_status": None},
        ]):
            for blank in ("", "  "):
                code, out, err = _run(
                    ["--demo", "assignments", "--status", blank], capsys,
                )
                assert code == 1 and out == ""
                assert "no assignment status" in err

    def test_one_no_assignment_has_is_an_empty_answer(self, capsys):
        code, out, _ = _run(
            ["--demo", "assignments", "--status", "reopened"], capsys,
        )
        assert code == 0
        assert out.strip() == "No assignments found."


@pytest.mark.parametrize("command", [
    "deadlines", "assignments", "calendar", "sync", "watch",
])
def test_a_window_of_fewer_than_no_days_is_refused(command, capsys):
    code, _, err = _run(["--demo", command, "--days", "-3"], capsys)
    assert code == 2
    assert "zero or a positive integer" in err


class TestACourseAskedForById:
    """A message calls a course by its code, however it was asked for."""

    @pytest.mark.parametrize("command", [
        "contents", "materials", "summary", "download", "extract", "study-pack",
    ])
    def test_a_week_it_does_not_have(self, command, capsys):
        for flags in ([], ["--json"]):
            code, out, err = _run(
                ["--demo", *flags, command, "101", "--week", "99"], capsys,
            )
            assert code == 1
            assert "no section matching week '99' in course ECON101" in out + err

    @pytest.mark.parametrize("tool", [
        "get_week_materials", "get_weekly_summary", "download_material",
        "extract_material", "export_study_pack",
    ])
    def test_a_week_it_does_not_have_through_mcp(self, tool, monkeypatch):
        mcp_server = pytest.importorskip("worsaga.mcp_server")
        monkeypatch.setattr(mcp_server, "_get_client", DemoMoodleClient)
        answer = getattr(mcp_server, tool)(course_id=101, week="99")
        assert answer["error"] == "no section matching week '99' in course ECON101"
        assert answer["error_code"] == "week_not_found"


class TestAFileWithNoName:
    """Spaces are a name to Moodle, and nothing at all to a reader."""

    def _client(self, *modules):
        client = MagicMock()
        client.base_url = "https://moodle.example.com"
        client.get_courses.return_value = [
            {"id": 1, "shortname": "ECON101", "fullname": "Economics"},
        ]
        client.get_course_contents.return_value = [
            {"id": 5, "section": 3, "name": "Week 3", "modules": list(modules)},
        ]
        return client

    def _module(self, number, name, file_name):
        return {
            "id": number, "name": name, "modname": "resource",
            "contents": [{
                "type": "file", "filename": file_name, "filesize": 2048,
                "fileurl": "https://moodle.example.com/webservice/pluginfile.php"
                           f"/{number}/mod_resource/content/1/f{number}",
            }],
        }

    def test_the_materials_table_does_not_leave_the_cell_empty(self, capsys):
        client = self._client(
            self._module(11, "Handout", "   "),
            {"id": 12, "name": "Further reading", "modname": "url",
             "url": "https://moodle.example.com/mod/url/view.php?id=12"},
        )
        code, out, _ = _run(["materials", "ECON101"], capsys, client)
        assert code == 0
        rows = {line.split("  ")[1].strip() or line: line for line in out.splitlines()}
        handout = next(line for line in rows.values() if "Handout" in line)
        link = next(line for line in rows.values() if "Further reading" in line)
        assert "(unnamed)" in handout
        assert "(link)" in link

    @pytest.mark.parametrize(
        ("command", "called"), [("download", "download"), ("extract", "material")],
    )
    def test_a_choice_calls_it_what_the_command_will(self, command, called, capsys):
        client = self._client(
            self._module(11, "  ", " "), self._module(12, "Notes", "notes.pdf"),
        )
        code, _, err = _run([command, "ECON101", "--week", "3"], capsys, client)
        assert code == 1
        assert f"[0] {called}  (Week 3)" in err
        assert "[1] notes.pdf  (Week 3)" in err


class TestErrorsInJson:
    @pytest.mark.parametrize(("argv", "error_code"), [
        (["--demo", "--json", "changes", "--since", "soon"], "invalid_input"),
        (["--demo", "--json", "updates", "--since", "soon"], "invalid_input"),
        (["--demo", "--json", "assignments", "--status", "bogus"], "invalid_input"),
        (["--json", "--url", "ftp://moodle.example.com", "courses"], "configuration"),
        (["--demo", "--json", "download", "ECON101", "--week", "3",
          "--match", "no such file"], "material_not_found"),
        (["--demo", "--json", "contents", "ECON101", "--week", "99"],
         "week_not_found"),
    ])
    def test_a_failure_is_one_json_document(
        self, argv, error_code, capsys, monkeypatch, tmp_path,
    ):
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(tmp_path / "none.json"))
        code, out, _ = _run(argv, capsys)
        assert code == 1
        answer = json.loads(out)
        assert answer["error_code"] == error_code
        assert answer["error"]

    def test_a_gradebook_moodle_refuses(self, capsys):
        code, out, _ = _run(
            ["--json", "grades", "CS2"], capsys, _gradebook(refused=(2,)),
        )
        assert code == 1
        answer = json.loads(out)
        assert answer["error_code"] == "moodle_error"
        assert "may not view these grades" in answer["error"]

    def test_no_token_on_standard_input(self, capsys, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        code, out, _ = _run(["--json", "--token-stdin", "courses"], capsys)
        assert code == 1
        answer = json.loads(out)
        assert answer["error_code"] == "configuration"
        assert "contained no token" in answer["error"]

    def test_yaml_is_asked_for_the_same_way(self, capsys):
        pytest.importorskip("yaml")
        code, out, _ = _run(
            ["--demo", "--yaml", "changes", "--since", "soon"], capsys,
        )
        assert code == 1
        assert "error_code: invalid_input" in out

    def test_yaml_without_the_package_for_it_says_how_to_get_it(
        self, capsys, monkeypatch,
    ):
        monkeypatch.setitem(sys.modules, "yaml", None)
        code, out, err = _run(["--demo", "--yaml", "courses"], capsys)
        assert code == 1 and out == ""
        assert err.count("Error:") == 1 and "yaml" in err.lower()
        for argv, said in (
            (["grades", "NOSUCH"], "NOSUCH"),
            (["search-text", "x", "--course", " "], "blank"),
        ):
            code, out, err = _run(["--demo", "--yaml", *argv], capsys)
            assert code == 1 and out == ""
            assert err.count("Error:") == 1 and said in err
            assert "Traceback" not in err

    def test_in_words_it_stays_one_line_on_stderr(self, capsys):
        code, out, err = _run(["--demo", "changes", "--since", "soon"], capsys)
        assert code == 1 and out == ""
        assert err.startswith("Error: --since must be like")

    def test_nothing_is_added_after_an_answer(self, capsys):
        """Two documents, one after the other, are no JSON at all."""
        def _answers_then_fails(args):
            from worsaga.cli import _emit_data

            _emit_data(args, {"ok": True})
            raise OSError("the disk went away")

        with patch("worsaga.cli.cmd_courses", _answers_then_fails):
            code, out, err = _run(["--demo", "--json", "courses"], capsys)
        assert code == 1
        assert json.loads(out) == {"ok": True}
        assert "the disk went away" in err


class TestAnOptionAfterTheCommand:
    def test_says_where_it_goes(self, capsys):
        code, _, err = _run(
            ["courses", "--url", "https://moodle.example.com"], capsys,
        )
        assert code == 2
        assert "unrecognized arguments: --url" in err
        assert "--url must come before the command" in err

    def test_another_unknown_one_is_refused_as_before(self, capsys):
        code, _, err = _run(["courses", "--colour"], capsys)
        assert code == 2
        assert "unrecognized arguments: --colour" in err
        assert "before the command" not in err


class TestTheIndex:
    def test_a_week_that_is_not_there(self, capsys):
        code, _, err = _run(
            ["--demo", "index", "ECON101", "--week", "99"], capsys,
        )
        assert code == 1
        assert "no such week was found" in err
        assert "week '99' in course ECON101" in err

    def test_a_search_of_a_course_that_is_not_in_it(self, capsys):
        assert _run(["--demo", "-q", "index", "ECON101"], capsys)[0] == 0

        code, out, _ = _run(
            ["--demo", "search-text", "elasticity", "--course", "econ101"],
            capsys,
        )
        assert code == 0 and "match(es)" in out
        code, _, err = _run(
            ["--demo", "search-text", "elasticity", "--course", "CS210"],
            capsys,
        )
        assert code == 1
        assert "no indexed course matching 'CS210'" in err
        assert "ECON101" in err
        code, out, _ = _run(
            ["--demo", "search-text", "elasticity", "--course", "999"],
            capsys,
        )
        assert code == 0
        assert "Nothing of course 999 is in the search index" in out


class TestSyncAndChanges:
    def test_a_first_sync_has_nothing_to_have_changed_since(self, capsys):
        _, first, _ = _run(["--demo", "-q", "sync"], capsys)
        assert "Baseline established" in first
        assert "since the last sync" not in first
        _, second, _ = _run(["--demo", "-q", "sync"], capsys)
        assert "Baseline established" not in second
        assert "No changes since the last sync." in second

    @pytest.fixture
    def six_changes(self, capsys):
        from worsaga.cache import demo_cache_path

        _run(["--demo", "-q", "sync"], capsys)
        now = int(time.time())
        with CacheStore(demo_cache_path()) as store:
            for number in range(6):
                store.record_change(
                    scope_key(DEMO_BASE_URL, DEMO_USERID),
                    "files", f"key-{number}",
                    {
                        "kind": "new_file", "category": "files",
                        "course_id": 101, "course_shortname": "ECON101",
                        "title": f"notes-{number}.pdf",
                        "detected_at": now - number,
                    },
                    now=now - number,
                )

    def test_a_list_cut_short_says_so(self, capsys, six_changes):
        _, out, err = _run(["--demo", "changes", "--limit", "4"], capsys)
        assert len(re.findall(r"notes-\d", out)) == 4
        assert "notes-0" in out and "notes-5" not in out
        assert "Showing the newest 4" in err and "--limit 0" in err

    @pytest.mark.parametrize("limit", ["6", "0"])
    def test_a_whole_list_does_not(self, capsys, limit, six_changes):
        _, out, err = _run(["--demo", "changes", "--limit", limit], capsys)
        assert len(re.findall(r"notes-\d", out)) == 6
        assert "Showing" not in err


def test_the_digest_says_how_many_assignments_are_open(capsys):
    now = int(time.time())
    digest = {
        "deadlines": [], "updates": [], "notifications": [], "messages": [],
        "assignments": [
            {"due_at": now + 86400, "submitted": False},
            {"due_at": None, "submitted": None},
            {"due_at": now + 86400, "submitted": True},
            {"due_at": now - 300 * 86400, "submitted": False},
        ],
    }
    with patch("worsaga.cli.get_digest_data", return_value=digest):
        _, out, _ = _run(["--demo", "digest"], capsys)
    assert (
        "assignments: 4 (1 still to hand in, 1 overdue, 1 could not be checked)"
    ) in out


def test_only_the_cut_off_closes_an_assignment(capsys):
    now = int(time.time())
    day = 86400
    digest = {
        "deadlines": [], "updates": [], "notifications": [], "messages": [],
        "assignments": [
            {"due_at": now - day, "cutoff_at": now + day, "submitted": False},
            {"due_at": now - 3 * day, "cutoff_at": now - day, "submitted": False},
            {"due_at": now - day, "cutoff_at": None, "submitted": False},
            {"due_at": None, "submitted": False},
            {"due_at": now - 3 * day, "cutoff_at": now - day, "submitted": None},
        ],
    }
    with patch("worsaga.cli.get_digest_data", return_value=digest):
        _, out, _ = _run(["--demo", "digest"], capsys)
    assert (
        "assignments: 5 (1 still to hand in, 2 overdue, 1 could not be checked)"
    ) in out
