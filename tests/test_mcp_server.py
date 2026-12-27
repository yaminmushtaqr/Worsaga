"""Tests for worsaga's MCP server tool surface.

Verifies that every tool returns native dict/list structures rather than
JSON-encoded strings, and that error shapes for ``download_material`` are
preserved as structured dicts.
"""

import inspect
import json
import time
from pathlib import Path

import pytest
from unittest.mock import patch

pytest.importorskip("mcp")

from worsaga import mcp_server  # noqa: E402

from mcp_client import (  # noqa: E402
    MODERN,
    SDK_LINE,
    call_through_a_client,
    introduced,
    send_as_it_is,
)
from worsaga.cache import cache_path_for  # noqa: E402
from worsaga.materials import MaterialSelectionError  # noqa: E402


class _FakeClient:
    """Minimal stand-in for MoodleClient used across MCP tool tests."""

    base_url = "https://moodle.example.com"

    def __init__(
        self,
        *,
        courses=None,
        contents=None,
        file_bytes=None,
        grade_payload=None,
        assignment_payload=None,
        assignment_status=None,
        forums_payload=None,
        discussions_payload=None,
        notifications_payload=None,
        messages_payload=None,
        calendar_payload=None,
    ):
        # 1 and 42 are the ids the tool tests pass, so the fake is enrolled
        # in both unless a test says otherwise: a course-scoped read is now
        # refused for any course that is not on the enrolment list.
        self._courses = courses if courses is not None else [
            {"id": 1, "shortname": "ECON101"},
            {"id": 42, "shortname": "CS210"},
        ]
        self._contents = contents or []
        self._file_bytes = file_bytes
        self._grade_payload = grade_payload or {"usergrades": []}
        self._assignment_payload = assignment_payload or {"courses": []}
        self._assignment_status = assignment_status or {}
        self._forums_payload = forums_payload or {"forums": []}
        self._discussions_payload = discussions_payload or {"discussions": []}
        self._notifications_payload = notifications_payload or {"notifications": []}
        self._messages_payload = messages_payload or {"messages": []}
        self._calendar_payload = calendar_payload or {"events": []}

    def get_courses(self):
        return self._courses

    def get_course_contents(self, course_id):
        return self._contents

    def download_file(self, fileurl, *, max_bytes=None):
        return self._file_bytes

    def get_user_grade_items(self, course_id):
        return self._grade_payload

    def get_assignments_by_courses(self, course_ids):
        return self._assignment_payload

    def _get_assignment_submission_status(self, assignment_id):
        return self._assignment_status.get(assignment_id, {})

    def get_forums_by_courses(self, course_ids):
        return self._forums_payload

    def _get_forum_discussions(self, forum_id):
        return self._discussions_payload

    def get_popup_notifications(self, unread_only=False):
        return self._notifications_payload

    def get_messages(self, since_time=None):
        return self._messages_payload

    def get_calendar_events(self, course_ids=None, timestart=None, timeend=None):
        return self._calendar_payload


@pytest.fixture(autouse=True)
def _reset_client_cache():
    """Drop the module-level client so tests patch cleanly."""
    mcp_server._no_session.client = None
    yield
    mcp_server._no_session.client = None


# ── Native structure returns (no json.dumps) ───────────────────────


class TestNativeReturns:
    def test_list_courses_returns_compact_records(self):
        client = _FakeClient(courses=[
            {
                "id": 1, "shortname": "ECON101", "fullname": "Econ",
                "category": 2, "startdate": 1_725_148_800,
                "enddate": 1_744_675_200,
                # Bulky raw fields that must not survive normalization.
                "summary": "<p style='x'>HTML summary</p>",
                "enrolledusercount": 214,
            },
        ])
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.list_courses()

        assert isinstance(result, list)
        assert result == [{
            "id": 1, "shortname": "ECON101", "fullname": "Econ",
            "category": 2, "start_at": 1_725_148_800, "end_at": 1_744_675_200,
        }]
        # HTML summary and enrolment counts are dropped.
        assert "summary" not in result[0]
        assert "enrolledusercount" not in result[0]

    def test_get_deadlines_returns_list(self):
        client = _FakeClient()
        with patch.object(mcp_server, "_get_client", return_value=client), \
             patch.object(
                 mcp_server, "get_upcoming_deadlines",
                 return_value=[{"name": "Essay", "days_left": 3}],
             ):
            result = mcp_server.get_deadlines(lookahead_days=7)

        assert isinstance(result, list)
        assert result == [{"name": "Essay", "days_left": 3}]

    def test_get_grades_returns_list(self):
        client = _FakeClient(
            courses=[{"id": 1, "shortname": "ECON101"}],
            grade_payload={
                "usergrades": [{
                    "gradeitems": [{"id": 1, "itemname": "Essay", "gradeformatted": "70"}],
                }],
            },
        )
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_grades()

        assert isinstance(result, list)
        assert result[0]["item_name"] == "Essay"

    def test_get_grade_summary_returns_dict(self):
        client = _FakeClient(
            courses=[{"id": 1, "shortname": "ECON101"}],
            grade_payload={
                "usergrades": [{
                    "gradeitems": [{"id": 1, "itemname": "Essay", "gradeformatted": "-"}],
                }],
            },
        )
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_grade_summary()

        assert isinstance(result, dict)
        assert result["status_counts"] == {"missing": 1}

    def test_grade_tools_expose_no_user_id_parameter(self):
        # Self-only by construction: an agent has no way to ask these tools
        # for another student's gradebook, whatever the token can do.
        for name in ("get_grades", "get_grade_summary"):
            params = inspect.signature(getattr(mcp_server, name)).parameters
            assert list(params) == ["course_id"], name

    def test_get_assignments_returns_list(self):
        client = _FakeClient(
            courses=[{"id": 1, "shortname": "ECON101"}],
            assignment_payload={
                "courses": [{
                    "id": 1,
                    "assignments": [{"id": 10, "cmid": 99, "name": "Essay"}],
                }],
            },
            assignment_status={10: {"lastattempt": {"submission": {"status": "submitted"}}}},
        )
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_assignments()

        assert isinstance(result, list)
        assert result[0]["name"] == "Essay"

    def test_get_assignment_status_returns_dict(self):
        client = _FakeClient(
            courses=[{"id": 1, "shortname": "ECON101"}],
            assignment_payload={
                "courses": [{
                    "id": 1,
                    "assignments": [{"id": 10, "cmid": 99, "name": "Essay"}],
                }],
            },
            assignment_status={10: {"lastattempt": {"submission": {"status": "submitted"}}}},
        )
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_assignment_status(1, 10)

        assert isinstance(result, dict)
        assert result["id"] == 10

    def test_get_course_forums_returns_list(self):
        client = _FakeClient(forums_payload={"forums": [{"id": 5, "course": 1, "name": "Announcements"}]})
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_course_forums(1)
        assert isinstance(result, list)
        assert result[0]["forum_id"] == 5

    def test_get_forum_discussions_returns_list(self):
        client = _FakeClient(
            forums_payload={"forums": [{"id": 5, "course": 1, "name": "Announcements"}]},
            discussions_payload={"discussions": [{"discussion": 9, "name": "Update"}]},
        )
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_forum_discussions(1)
        assert isinstance(result, list)
        assert result[0]["discussion_id"] == 9

    def test_get_latest_updates_returns_list(self):
        client = _FakeClient(
            courses=[{"id": 1, "shortname": "ECON101"}],
            forums_payload={"forums": [{"id": 5, "course": 1, "name": "Announcements"}]},
            discussions_payload={"discussions": [{"discussion": 9, "name": "Update", "timemodified": 9999999999}]},
        )
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_latest_updates(since_days=7)
        assert isinstance(result, list)
        assert result[0]["name"] == "Update"

    def test_get_notifications_returns_them_under_one_key(self):
        client = _FakeClient(notifications_payload={"notifications": [{"id": 1, "subject": "Notice"}]})
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_notifications()
        assert set(result) == {"notifications"}
        assert result["notifications"][0]["subject"] == "Notice"

    def test_get_messages_returns_list(self):
        client = _FakeClient(messages_payload={"messages": [{"id": 1, "smallmessage": "Hi"}]})
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_messages()
        assert isinstance(result, list)
        assert result[0]["subject"] == "Hi"

    def test_get_digest_returns_dict(self):
        client = _FakeClient()
        with patch.object(mcp_server, "_get_client", return_value=client), \
             patch.object(mcp_server, "_get_digest", return_value={"warnings": []}):
            result = mcp_server.get_digest()
        assert isinstance(result, dict)

    def test_get_calendar_events_returns_list(self):
        client = _FakeClient(calendar_payload={"events": [{"id": 1, "name": "Deadline"}]})
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_calendar_events()
        assert isinstance(result, list)
        assert result[0]["name"] == "Deadline"

    def test_get_calendar_events_accepts_week_filter(self):
        client = _FakeClient(
            contents=[{"name": "Week 3", "modules": []}],
            calendar_payload={
                "events": [
                    {"id": 1, "name": "Week 3 quiz"},
                    {"id": 2, "name": "Week 4 quiz"},
                ],
            },
        )
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_calendar_events(course_id=42, week="3")
        assert [row["id"] for row in result] == [1]

    def test_get_course_contents_returns_compact_sections(self):
        sections = [{
            "id": 1, "section": 1, "name": "Week 1",
            "summary": "<div><p style='x'>Intro &amp; setup.</p></div>",
            "modules": [{
                "id": 10, "name": "Lecture 1", "modname": "resource",
                "contents": [{
                    "type": "file", "filename": "w1.pdf",
                    "fileurl": "https://moodle.example.com/pluginfile.php/1/w1.pdf",
                    "filesize": 2048, "mimetype": "application/pdf",
                    "timemodified": 1700000000,
                }],
            }],
        }]
        client = _FakeClient(contents=sections)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_course_contents(42)

        assert isinstance(result, list)
        section = result[0]
        assert section["section_id"] == 1
        assert section["section_num"] == 1
        assert section["section_name"] == "Week 1"
        # Section summary is HTML-stripped plain text.
        assert section["summary"] == "Intro & setup."
        module = section["modules"][0]
        assert module["module_id"] == 10
        assert module["module_type"] == "resource"
        assert "view_url" in module
        file_record = module["files"][0]
        assert file_record["file_name"] == "w1.pdf"
        assert file_record["file_size"] == 2048
        assert "dedupe_key" in file_record
        # Raw authenticated URLs never appear.
        assert "file_url" not in file_record
        assert "fileurl" not in str(result).lower()

    def test_get_week_materials_returns_list(self):
        sections = [
            {
                "id": 1,
                "name": "Week 3",
                "section": 3,
                "modules": [
                    {
                        "id": 10,
                        "name": "Lecture 3",
                        "modname": "resource",
                        "contents": [
                            {
                                "type": "file",
                                "filename": "w3.pdf",
                                "fileurl": "https://moodle.example.com/pluginfile.php/1/w3.pdf",
                                "filesize": 2048,
                                "mimetype": "application/pdf",
                                "timemodified": 0,
                            },
                        ],
                    },
                ],
            },
        ]
        client = _FakeClient(contents=sections)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_week_materials(42, "3")

        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0]["file_name"] == "w3.pdf"
        assert result[0]["course_id"] == 42
        # Raw authenticated Moodle URLs stay out of MCP responses.
        assert "file_url" not in result[0]
        assert "view_url" in result[0]

    def test_search_course_content_returns_list(self):
        sections = [
            {
                "id": 1,
                "name": "Week 2: Regression",
                "section": 2,
                "modules": [
                    {"id": 5, "name": "Regression basics", "modname": "resource"},
                ],
            },
        ]
        client = _FakeClient(contents=sections)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.search_course_content(42, "regression")

        assert isinstance(result, list)
        assert any(r["module_id"] == 5 for r in result)

    def test_get_weekly_summary_returns_dict(self):
        # No modules → summary falls through to fallback bullets.
        sections = [{"id": 1, "name": "Week 1", "section": 1, "modules": []}]
        client = _FakeClient(contents=sections)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_weekly_summary(42, 1)

        assert isinstance(result, dict)
        for key in (
            "bullets", "method", "section_type",
            "file_count", "section_name", "week", "course_id", "formatted",
        ):
            assert key in result
        assert result["week"] == 1
        assert result["course_id"] == 42
        assert isinstance(result["bullets"], list)
        assert isinstance(result["formatted"], str)

    def test_get_weekly_summary_accepts_string_week_query(self):
        sections = [{"id": 1, "name": "Revision", "section": 9, "modules": []}]
        client = _FakeClient(contents=sections)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_weekly_summary(42, "revision")

        assert result["week"] == "revision"
        assert result["section_name"] == "Revision"


# ── Structured error shapes for download_material ────────────────


def _section_with_materials(*entries):
    """Build a section dict holding *entries* as file contents."""
    return [
        {
            "id": 1,
            "name": "Week 1",
            "section": 1,
            "modules": [
                {
                    "id": idx + 10,
                    "name": f"Module {idx}",
                    "modname": "resource",
                    "contents": [
                        {
                            "type": "file",
                            "filename": f"{name}.pdf",
                            "fileurl": f"https://moodle.example.com/{name}.pdf",
                            "filesize": 1024,
                            "mimetype": "application/pdf",
                            "timemodified": 0,
                        },
                    ],
                }
                for idx, name in enumerate(entries)
            ],
        },
    ]


class TestDownloadMaterialErrorShapes:
    def test_no_materials_returns_error_dict(self):
        client = _FakeClient(contents=[])
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.download_material(42, "99")

        assert isinstance(result, dict)
        assert result["error_code"] == "week_not_found"
        assert result["available_sections"] == []

    def test_a_missing_week_of_a_huge_course_is_a_bounded_answer(self):
        client = _FakeClient(contents=[
            {"id": n, "section": n, "name": f"{n:04d} " + "\u00e9" * 250,
             "modules": []}
            for n in range(520)
        ])
        with patch.object(mcp_server, "_get_client", return_value=client):
            for tool in (
                mcp_server.download_material, mcp_server.get_week_materials,
                mcp_server.extract_material, mcp_server.get_weekly_summary,
            ):
                result = tool(42, "nowhere")
                assert result["error_code"] == "week_not_found"
                assert mcp_server._size_as_sent(result) < 25_000
                assert result["available_sections"][0].startswith("0000")
                assert (
                    len(result["available_sections"])
                    + result["sections_omitted"] == 520
                )

    def test_a_missing_week_is_quoted_back_in_part(self):
        client = _FakeClient(contents=[
            {"id": 1, "section": 1, "name": "Week 1", "modules": []},
        ])
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.extract_material(42, "missing " * 18_000)
            empty = mcp_server.extract_material(42, " " * 140_000 + "Week 1")
        assert result["error_code"] == "week_not_found"
        assert empty["error_code"] == "no_materials"
        for answer in (result, empty):
            assert mcp_server._size_as_sent(answer) < 1_000

    def test_a_week_with_no_files_is_not_a_missing_week(self):
        client = _FakeClient(contents=[
            {"id": 1, "section": 1, "name": "Week 1", "modules": []},
        ])
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.download_material(42, "1")
            missing = mcp_server.download_material(42, "2")

        assert "No materials found for week '1'." in result["error"]
        assert result["error_code"] == "no_materials"
        assert result["candidates"] == []
        assert missing["error_code"] == "week_not_found"
        assert missing["available_sections"] == ["Week 1"]

    def test_each_way_of_not_choosing_a_file_has_its_code(self):
        client = _FakeClient(contents=_section_with_materials("notes_a", "notes_b"))
        with patch.object(mcp_server, "_get_client", return_value=client):
            codes = [
                mcp_server.download_material(42, "1", **chosen)["error_code"]
                for chosen in ({}, {"match": "nothing"}, {"index": 9})
            ]
        assert codes == [
            "material_ambiguous", "material_not_found", "material_not_found",
        ]
        assert set(codes) <= set(mcp_server.ERROR_CODES)

    def test_ambiguous_match_returns_candidate_list(self):
        sections = _section_with_materials("notes_a", "notes_b")
        client = _FakeClient(contents=sections)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.download_material(42, "1")

        assert isinstance(result, dict)
        assert "error" in result
        assert isinstance(result["candidates"], list)
        assert len(result["candidates"]) == 2
        # Candidate summaries must not carry any token-bearing file URLs.
        for c in result["candidates"]:
            assert "token" not in str(c).lower()
            assert c["file_name"].endswith(".pdf")
            assert "index" in c

    def test_selection_error_without_candidates(self):
        sections = _section_with_materials("notes_a")
        client = _FakeClient(contents=sections)

        def _raise_no_match(materials, *, match=None, index=None):
            raise MaterialSelectionError("No materials matching 'nope'.", [])

        with patch.object(mcp_server, "_get_client", return_value=client), \
             patch.object(mcp_server, "_select_material", side_effect=_raise_no_match):
            result = mcp_server.download_material(42, "1", match="nope")

        assert isinstance(result, dict)
        assert result["error"] == "No materials matching 'nope'."
        assert result["candidates"] == []

    def test_runtime_failure_returns_error_dict(self):
        sections = _section_with_materials("notes_a")
        client = _FakeClient(contents=sections, file_bytes=None)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.download_material(42, "1", index=0)

        assert isinstance(result, dict)
        assert "error" in result
        assert "Download failed" in result["error"]
        assert "candidates" not in result

    def test_successful_download_returns_plain_dict(self, tmp_path):
        sections = _section_with_materials("notes_a")
        client = _FakeClient(contents=sections, file_bytes=b"hello-bytes")
        with patch.object(mcp_server, "_get_client", return_value=client), \
             patch.object(
                 mcp_server, "default_downloads_dir", return_value=tmp_path,
             ):
            result = mcp_server.download_material(42, "1", index=0)

        assert isinstance(result, dict)
        assert result["file_name"] == "notes_a.pdf"
        assert result["bytes_written"] == len(b"hello-bytes")
        assert result["local_path"].endswith("notes_a.pdf")
        assert result["local_path"].startswith(str(tmp_path))
        # Token/authentication details must stay out of the return shape.
        assert "token" not in result
        assert "fileurl" not in result

    def test_relative_output_dir_stays_inside_downloads_root(self, tmp_path):
        sections = _section_with_materials("notes_a")
        client = _FakeClient(contents=sections, file_bytes=b"hello-bytes")
        with patch.object(mcp_server, "_get_client", return_value=client), \
             patch.object(
                 mcp_server, "default_downloads_dir", return_value=tmp_path,
             ):
            result = mcp_server.download_material(
                42, "1", index=0, output_dir="econ/week1",
            )

        assert "error" not in result
        assert (tmp_path / "econ" / "week1" / "notes_a.pdf").exists()

    def test_absolute_output_dir_rejected(self, tmp_path):
        sections = _section_with_materials("notes_a")
        client = _FakeClient(contents=sections, file_bytes=b"hello-bytes")
        outside = tmp_path / "outside"
        with patch.object(mcp_server, "_get_client", return_value=client), \
             patch.object(
                 mcp_server, "default_downloads_dir",
                 return_value=tmp_path / "root",
             ):
            result = mcp_server.download_material(
                42, "1", index=0, output_dir=str(outside),
            )

        assert result["error_code"] == "invalid_output_dir"
        assert not outside.exists()

    def test_traversal_output_dir_rejected(self, tmp_path):
        sections = _section_with_materials("notes_a")
        client = _FakeClient(contents=sections, file_bytes=b"hello-bytes")
        with patch.object(mcp_server, "_get_client", return_value=client), \
             patch.object(
                 mcp_server, "default_downloads_dir",
                 return_value=tmp_path / "root",
             ):
            result = mcp_server.download_material(
                42, "1", index=0, output_dir="../escape",
            )

        assert result["error_code"] == "invalid_output_dir"
        assert not (tmp_path / "escape").exists()


# ── extract_material tool ─────────────────────────────────────────


def _section_with_txt_material(name="notes", text_name=None):
    """Build a section holding one plain-text file material."""
    filename = text_name or f"{name}.txt"
    return [
        {
            "id": 1,
            "name": "Week 1",
            "section": 1,
            "modules": [
                {
                    "id": 10,
                    "name": "Module notes",
                    "modname": "resource",
                    "contents": [
                        {
                            "type": "file",
                            "filename": filename,
                            "fileurl": f"https://moodle.example.com/{filename}",
                            "filesize": 1024,
                            "mimetype": "text/plain",
                            "timemodified": 0,
                        },
                    ],
                },
            ],
        },
    ]


class TestExtractMaterialTool:
    def test_no_materials_returns_error_dict(self):
        client = _FakeClient(contents=[])
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.extract_material(42, "99")

        assert isinstance(result, dict)
        assert result["error_code"] == "week_not_found"
        assert result["available_sections"] == []

    def test_ambiguous_match_returns_candidate_list(self):
        sections = _section_with_materials("notes_a", "notes_b")
        client = _FakeClient(contents=sections)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.extract_material(42, "1")

        assert "error" in result
        assert len(result["candidates"]) == 2
        for c in result["candidates"]:
            assert "token" not in str(c).lower()
            assert "index" in c

    def test_fetch_failure_returns_error_code(self):
        sections = _section_with_txt_material()
        client = _FakeClient(contents=sections, file_bytes=None)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.extract_material(42, "1", index=0)

        assert "Download failed" in result["error"]
        assert result["error_code"] == "empty"
        assert "candidates" not in result

    def test_successful_extract_returns_pages(self):
        sections = _section_with_txt_material()
        text = b"Study content about market equilibrium and price adjustment."
        client = _FakeClient(contents=sections, file_bytes=text)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.extract_material(42, "1", index=0)

        assert result["filename"] == "notes.txt"
        assert result["file_type"] == "txt"
        assert result["page_count"] == 1
        assert "market equilibrium" in result["pages"][0]["text"]
        # Token/authentication details must stay out of the return shape.
        assert "file_url" not in result
        assert "token" not in str(result).lower()

    def test_nothing_written_to_disk(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        sections = _section_with_txt_material()
        client = _FakeClient(contents=sections, file_bytes=b"study text here")
        with patch.object(mcp_server, "_get_client", return_value=client):
            mcp_server.extract_material(42, "1", index=0)

        assert list(tmp_path.iterdir()) == []


# ── Registration invariants ───────────────────────────────────────


class TestRegistration:
    """Lock in that every exposed tool is declared with a non-string return type
    so MCP clients receive structured content, not JSON strings to re-parse."""

    TOOL_NAMES = (
        "list_courses",
        "get_deadlines",
        "get_grades",
        "get_grade_summary",
        "get_assignments",
        "get_assignment_status",
        "get_course_forums",
        "get_forum_discussions",
        "get_latest_updates",
        "get_notifications",
        "get_messages",
        "get_digest",
        "get_calendar_events",
        "get_course_contents",
        "get_week_materials",
        "search_course_content",
        "get_weekly_summary",
        "download_material",
        "extract_material",
    )

    @pytest.mark.parametrize("name", TOOL_NAMES)
    def test_tool_return_annotation_is_not_str(self, name):
        fn = getattr(mcp_server, name)
        annot = fn.__annotations__.get("return")
        assert annot is not None, f"{name} is missing a return annotation"
        assert annot is not str, (
            f"{name} returns str; MCP tools must return native dict/list."
        )

    @pytest.mark.parametrize("name", TOOL_NAMES)
    def test_tool_is_registered_exactly_when_its_capability_is(self, name):
        """Registration follows the capability profile, and nothing else.

        A tool with no capability is always registered; a gated one is
        registered if and only if its capability is active. The plain
        Python function stays importable either way — the profile
        controls the MCP surface, not this module's namespace.
        """
        gated_by = {
            tool_name: capability
            for capability, tool_names in mcp_server.MCP_CAPABILITIES.items()
            for tool_name in tool_names
        }
        capability = gated_by.get(name)
        expected = (
            capability is None or capability in mcp_server.ACTIVE_CAPABILITIES
        )
        assert (name in mcp_server.mcp._tool_manager._tools) is expected
        assert callable(getattr(mcp_server, name))


# ── Week-not-found structured errors (MCP) ─────────────────────────


def _econ_demo_course_id():
    from worsaga.demo import DemoMoodleClient

    for course in DemoMoodleClient().get_courses():
        if course.get("shortname") == "ECON101":
            return course["id"]
    raise AssertionError("demo dataset must include ECON101")


class TestWeekNotFoundMcp:
    """Nonsense/unmatched weeks must return an agent-branchable structured
    error, never a fabricated success payload. Empty-but-matched stays a
    valid success. Exercised against the built-in demo dataset."""

    NONSENSE = "qwertyuiop_not_a_real_week"

    def _demo_client(self):
        from worsaga.demo import DemoMoodleClient

        return DemoMoodleClient()

    def test_get_weekly_summary_unmatched_week(self):
        course_id = _econ_demo_course_id()
        with patch.object(mcp_server, "_get_client",
                          return_value=self._demo_client()):
            result = mcp_server.get_weekly_summary(course_id, self.NONSENSE)

        assert result["error_code"] == "week_not_found"
        assert self.NONSENSE in result["error"]
        assert any("Week 3" in n for n in result["available_sections"])
        # A fabricated summary would carry bullets/method; the error must not.
        assert "bullets" not in result
        assert "method" not in result

    def test_get_weekly_summary_empty_but_valid_week(self):
        course_id = _econ_demo_course_id()
        with patch.object(mcp_server, "_get_client",
                          return_value=self._demo_client()):
            result = mcp_server.get_weekly_summary(course_id, "revision")

        assert "error" not in result
        assert result["bullets"]
        assert "Revision" in result["section_name"]

    def test_export_study_pack_unmatched_week(self, tmp_path):
        course_id = _econ_demo_course_id()
        with patch.object(mcp_server, "_get_client",
                          return_value=self._demo_client()), \
             patch.object(mcp_server, "default_downloads_dir",
                          return_value=tmp_path):
            result = mcp_server.export_study_pack(course_id, self.NONSENSE)

        assert result["error_code"] == "week_not_found"
        assert self.NONSENSE in result["error"]
        assert "path" not in result
        # Nothing may be written for an unmatched week.
        assert list(tmp_path.iterdir()) == []

    def test_get_week_materials_unmatched_week(self):
        course_id = _econ_demo_course_id()
        with patch.object(mcp_server, "_get_client",
                          return_value=self._demo_client()):
            result = mcp_server.get_week_materials(course_id, self.NONSENSE)

        assert isinstance(result, dict)
        assert result["error_code"] == "week_not_found"
        assert any("Week 3" in n for n in result["available_sections"])
        # No token/URL leakage on the error path.
        assert "token" not in str(result).lower()
        assert "fileurl" not in str(result).lower()

    def test_get_week_materials_empty_but_valid_week(self):
        course_id = _econ_demo_course_id()
        with patch.object(mcp_server, "_get_client",
                          return_value=self._demo_client()):
            result = mcp_server.get_week_materials(course_id, "revision")

        # A matched section with no downloadable files is a valid empty list.
        assert isinstance(result, list)
        assert result == []

    def test_get_week_materials_valid_week_returns_list(self):
        course_id = _econ_demo_course_id()
        with patch.object(mcp_server, "_get_client",
                          return_value=self._demo_client()):
            result = mcp_server.get_week_materials(course_id, "3")

        assert isinstance(result, list)
        assert result
        assert any(m["file_name"].endswith(".pdf") for m in result)


# ── ISSUE 1: normalization/token hygiene for list/contents tools ──────

_LEAK_TOKEN = "wstoken_SUPERSECRET_deadbeef"


class TestListCoursesNoTokenLeak:
    """list_courses must normalise the raw payload — no HTML, no course
    image URL, and above all no embedded webservice token."""

    def _raw_courses(self):
        return [{
            "id": 1, "shortname": "ECON101", "fullname": "Economics",
            "category": 2, "startdate": 1_725_148_800, "enddate": 1_744_675_200,
            "enrolledusercount": 214,
            "summary": "<div style='x'><p>HTML <b>summary</b> body</p></div>",
            "summaryformat": 1,
            # On mobile-service Moodle the course image URL embeds the token.
            "overviewfiles": [{
                "filename": "course.jpg",
                "fileurl": (
                    "https://moodle.example.com/webservice/pluginfile.php/"
                    f"1/course/overviewfiles/0/course.jpg?token={_LEAK_TOKEN}"
                ),
            }],
        }]

    def test_no_token_or_html_in_list_courses(self):
        client = _FakeClient(courses=self._raw_courses())
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.list_courses()

        dumped = json.dumps(result)
        assert _LEAK_TOKEN not in dumped
        assert "token" not in dumped.lower()
        assert "pluginfile" not in dumped
        assert "<" not in dumped  # no HTML fragments
        assert result[0]["shortname"] == "ECON101"
        assert result[0]["start_at"] == 1_725_148_800
        assert "enrolledusercount" not in result[0]


class TestCourseContentsNoTokenLeak:
    """get_course_contents must route through the sanitize boundary: a
    token-bearing fileurl in the raw payload must never reach the output."""

    def _raw_sections(self):
        return [{
            "id": 1, "section": 1, "name": "Week 1",
            "summary": "<div style='color:red'><p>Read <b>ch. 1</b></p></div>",
            "modules": [{
                "id": 10, "name": "Lecture 1 slides", "modname": "resource",
                "description": "<p>slides</p>",
                "contents": [{
                    "type": "file", "filename": "w1.pdf",
                    "fileurl": (
                        "https://moodle.example.com/webservice/pluginfile.php/"
                        f"10/mod_resource/content/1/w1.pdf?token={_LEAK_TOKEN}"
                    ),
                    "filepath": "/", "filesize": 4096,
                    "mimetype": "application/pdf", "timemodified": 1700000000,
                }],
            }],
        }]

    def test_no_token_or_fileurl_in_course_contents(self):
        client = _FakeClient(contents=self._raw_sections())
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_course_contents(42)

        dumped = json.dumps(result)
        assert _LEAK_TOKEN not in dumped
        assert "token" not in dumped.lower()
        assert "file_url" not in dumped
        assert "fileurl" not in dumped.lower()
        assert "<" not in dumped  # section summary is stripped to plain text
        # The compact shape is still useful.
        section = result[0]
        assert section["summary"] == "Read ch. 1"
        assert section["modules"][0]["files"][0]["file_name"] == "w1.pdf"

    def test_course_contents_much_smaller_than_raw(self):
        raw = self._raw_sections()
        client = _FakeClient(contents=raw)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_course_contents(42)
        assert len(json.dumps(result)) < len(json.dumps(raw))


# ── ISSUE 2: course/assignment not-found structured errors (MCP) ──────


def _demo():
    from worsaga.demo import DemoMoodleClient

    return DemoMoodleClient()


class TestCourseNotFoundMcp:
    """Every tool taking a course/assignment id returns an agent-branchable
    structured error for a bad id, not an isError string of raw DB wording.
    Exercised against the demo dataset (course 999999 is not enrolled)."""

    BAD = 999999

    def _assert_course_not_found(self, result):
        assert isinstance(result, dict)
        assert result["error_code"] == "course_not_found"
        assert str(self.BAD) in result["error"]
        # Raw Moodle DB wording never surfaces; no token leakage.
        assert "data record" not in result["error"].lower()
        assert "token" not in str(result).lower()

    def test_get_course_contents_course_not_found(self):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            self._assert_course_not_found(mcp_server.get_course_contents(self.BAD))

    def test_get_grades_course_not_found(self):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            self._assert_course_not_found(mcp_server.get_grades(self.BAD))

    def test_get_grade_summary_course_not_found(self):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            self._assert_course_not_found(mcp_server.get_grade_summary(self.BAD))

    def test_get_week_materials_course_not_found(self):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            self._assert_course_not_found(
                mcp_server.get_week_materials(self.BAD, "3")
            )

    def test_search_course_content_course_not_found(self):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            self._assert_course_not_found(
                mcp_server.search_course_content(self.BAD, "regression")
            )

    def test_get_weekly_summary_course_not_found(self):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            self._assert_course_not_found(
                mcp_server.get_weekly_summary(self.BAD, "3")
            )

    def test_extract_material_course_not_found(self):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            self._assert_course_not_found(
                mcp_server.extract_material(self.BAD, "3")
            )

    def test_download_material_course_not_found(self, tmp_path):
        with patch.object(mcp_server, "_get_client", return_value=_demo()), \
             patch.object(mcp_server, "default_downloads_dir",
                          return_value=tmp_path):
            self._assert_course_not_found(
                mcp_server.download_material(self.BAD, "3")
            )

    def test_get_calendar_events_week_course_not_found(self):
        # Week filtering fetches course contents, which surfaces a bad
        # course id as course_not_found rather than raising.
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            self._assert_course_not_found(
                mcp_server.get_calendar_events(self.BAD, week="3")
            )

    def test_get_assignment_status_assignment_not_found(self):
        course_id = _econ_demo_course_id()
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            result = mcp_server.get_assignment_status(course_id, self.BAD)
        assert result["error_code"] == "assignment_not_found"
        assert str(self.BAD) in result["error"]

    def test_get_assignments_course_not_found(self):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            self._assert_course_not_found(mcp_server.get_assignments(self.BAD))

    def test_get_course_forums_course_not_found(self):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            self._assert_course_not_found(mcp_server.get_course_forums(self.BAD))

    def test_get_forum_discussions_course_not_found(self):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            self._assert_course_not_found(
                mcp_server.get_forum_discussions(self.BAD)
            )

    def test_get_latest_updates_course_not_found(self):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            self._assert_course_not_found(mcp_server.get_latest_updates(self.BAD))

    def test_forum_outside_the_course_is_forum_not_found(self):
        # A valid course with a forum id that is not one of its own: a
        # distinct code, not a fabricated placeholder forum.
        course_id = _econ_demo_course_id()
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            result = mcp_server.get_forum_discussions(course_id, forum_id=self.BAD)
        assert result["error_code"] == "forum_not_found"
        assert str(self.BAD) in result["error"]

    def test_error_codes_are_documented_vocabulary(self):
        assert "course_not_found" in mcp_server.ERROR_CODES
        assert "assignment_not_found" in mcp_server.ERROR_CODES
        assert "forum_not_found" in mcp_server.ERROR_CODES
        assert "week_not_found" in mcp_server.ERROR_CODES
        assert "principal_mismatch" in mcp_server.ERROR_CODES


class TestSecondAccountMcp:
    """Another account's data in the same store files is not an obstacle.

    It used to be: the stores were keyed by site, so a store stamped for
    somebody else refused every tool that touched it and told the user to
    delete the file. Now the rows are keyed per account, so this account
    simply works — and sees none of the other one's.
    """

    def _with_another_accounts_data(self, tmp_path, monkeypatch):
        """Fill the store files with a *different* account's rows."""
        from worsaga.cache import CacheStore
        from worsaga.principal import scope_key
        from worsaga.textindex import TextIndexStore, demo_index_path

        client = _demo()
        other = scope_key(client.base_url, 999)
        cache_path = tmp_path / "shared-cache.db"
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(cache_path))
        monkeypatch.setenv(
            "WORSAGA_INDEX_PATH", str(tmp_path / "shared-search.db"),
        )
        # The file this client's builds and searches use, which for the
        # demo site is the index's demo sibling.
        index_path = demo_index_path()
        # The file this client's own sync and replay use, so the other
        # account's rows really are beside its own.
        with CacheStore(cache_path_for(client.base_url)) as store:
            store.bind_principal(other, 999)
            store.record_change(
                other, "grades", "1:1",
                {"kind": "grade_updated", "title": "Not yours"},
                # Recent on purpose. Dated at the epoch it fell outside
                # every window ``get_changes`` can ask for, so the tests
                # below passed whether or not the scoping worked.
                now=int(time.time()),
            )
            store.commit()
        with TextIndexStore(index_path) as store:
            store.bind_principal(other, 999)
            store.upsert_document(
                other, "1:doc", "fp",
                {"course_id": 1, "file_name": "theirs.pdf"},
                [(1, "elasticity of demand, privately")],
            )
        return client, other

    def test_sync_now_succeeds_alongside_another_account(
        self, tmp_path, monkeypatch,
    ):
        client, _ = self._with_another_accounts_data(tmp_path, monkeypatch)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.sync_now()
        assert "error_code" not in result
        assert result["outcome"] == "success"

    def test_build_search_index_succeeds_alongside_another_account(
        self, tmp_path, monkeypatch,
    ):
        client, _ = self._with_another_accounts_data(tmp_path, monkeypatch)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.build_search_index(max_files=2)
        assert "error_code" not in result
        assert result["files_indexed"] > 0

    def test_search_text_never_returns_the_other_accounts_pages(
        self, tmp_path, monkeypatch,
    ):
        from worsaga.textindex import TextIndexStore, demo_index_path

        client, other = self._with_another_accounts_data(tmp_path, monkeypatch)
        # Their page is in the very file this search reads, so an empty
        # answer below is the scoping and not a different file.
        with TextIndexStore(demo_index_path()) as store:
            assert store.search(other, "privately")
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.search_text("privately")
        assert "error_code" not in result
        assert result["hits"] == []
        # Their document is not even counted as coverage for this account.
        assert result["index"]["documents"] == 0

    def test_get_changes_never_replays_the_other_accounts_history(
        self, tmp_path, monkeypatch,
    ):
        from worsaga.cache import CacheStore

        client, other = self._with_another_accounts_data(tmp_path, monkeypatch)
        # Prove the event is real and inside the window being asked for,
        # so an empty answer below is the scoping and not the clock.
        with CacheStore(cache_path_for(client.base_url)) as store:
            theirs = store.get_changes(other, since_ts=0)
        assert [event["title"] for event in theirs] == ["Not yours"]

        with patch.object(mcp_server, "_get_client", return_value=client):
            events = mcp_server.get_changes(since_days=365)
        assert all(event.get("title") != "Not yours" for event in events)

    def test_the_other_accounts_rows_survive_this_accounts_work(
        self, tmp_path, monkeypatch,
    ):
        from worsaga.cache import CacheStore

        client, other = self._with_another_accounts_data(tmp_path, monkeypatch)
        with patch.object(mcp_server, "_get_client", return_value=client):
            mcp_server.sync_now()
        with CacheStore(cache_path_for(client.base_url)) as store:
            kept = store.get_changes(other, since_ts=0)
        assert [event["title"] for event in kept] == ["Not yours"]

    def test_an_account_that_wrote_nothing_still_blocks_an_unattributed_read(
        self, tmp_path, monkeypatch,
    ):
        """Finding: a stamped-but-empty account was invisible to the resolver.

        Account B has rows. Account A authenticated and wrote nothing — a
        sync that verified its identity and then had every fetch fail.
        Counted only by rows, A does not exist, so a fresh unattributed
        ``get_changes`` sees one "unambiguous" candidate and replays B's
        private history to whoever asked. Counting stamps as well makes it
        two candidates, and two candidates is a refusal.
        """
        from worsaga.cache import CacheStore
        from worsaga.principal import scope_key

        client, other = self._with_another_accounts_data(tmp_path, monkeypatch)
        cache_path = cache_path_for(client.base_url)

        # This session's own account: verified, stamped, no rows at all.
        with CacheStore(cache_path) as store:
            store.begin_immediate()
            store.bind_principal(
                scope_key(client.base_url, client.verified_userid),
                client.verified_userid,
            )
            store.commit()

        class _Cold:
            """A fresh process: nothing verified yet, so no principal."""

            base_url = client.base_url
            verified_userid = None

        with patch.object(mcp_server, "_get_client", return_value=_Cold()):
            events = mcp_server.get_changes(since_days=3650)
        assert events == []

        # And with an identity, the read is exact rather than refused.
        with CacheStore(cache_path) as store:
            assert store.get_changes(other, since_ts=0)

    def test_a_tampered_stamp_is_still_a_structured_error(
        self, tmp_path, monkeypatch,
    ):
        """The mismatch path is not gone, just unreachable by accident.

        Nothing Worsaga writes can put one account's id on another
        account's scope — the scope is built from the id being stamped —
        so this is a file somebody edited or restored, and the tool must
        still say so rather than raise through the MCP boundary.
        """
        from worsaga.cache import CacheStore
        from worsaga.principal import principal_meta_key, scope_key

        client, _ = self._with_another_accounts_data(tmp_path, monkeypatch)
        mine = scope_key(client.base_url, client.verified_userid)
        with CacheStore(cache_path_for(client.base_url)) as store:
            store.begin_immediate()
            store._conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (principal_meta_key(mine), "999"),
            )
            store.commit()
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.sync_now()
        assert set(result) == {"error", "error_code"}
        assert result["error_code"] == "principal_mismatch"
        self._assert_names_neither_account_nor_file(result, tmp_path)

    def test_a_tampered_index_stamp_is_one_too(self, tmp_path, monkeypatch):
        from worsaga.principal import principal_meta_key, scope_key
        from worsaga.textindex import TextIndexStore, demo_index_path

        client = _demo()
        mine = scope_key(client.base_url, client.verified_userid)
        with TextIndexStore(demo_index_path()) as store:
            store.bind_principal(mine, client.verified_userid)
            store._conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (principal_meta_key(mine), "999"),
            )
        with patch.object(mcp_server, "_get_client", return_value=client):
            searched = mcp_server.search_text("elasticity")
            built = mcp_server.build_search_index(max_files=1)
        for result in (searched, built):
            assert set(result) == {"error", "error_code"}
            assert result["error_code"] == "principal_mismatch"
            self._assert_names_neither_account_nor_file(result, tmp_path)

    def _assert_names_neither_account_nor_file(self, result, tmp_path):
        """Which store and what to do, and nothing about whose or where.

        The other account's user id is somebody else's identifier, and the
        path is this user's home directory; neither is the host's to have.
        """
        message = result["error"]
        assert "different Moodle account" in message
        assert "'worsaga config'" in message
        assert not any(character.isdigit() for character in message)
        assert "/" not in message and "\\" not in message
        assert _names_no_local_path(result, tmp_path)


# ── A store this build cannot use answers in the tool's own shape ──────


def _store_from_a_newer_worsaga(path):
    """A store file holding a later format: a version marker and one table
    this build has never heard of, and none of the tables it reads."""
    import sqlite3

    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE entries_v99 (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO meta VALUES ('schema_version', '99')")
    finally:
        conn.close()


def _file_digest(path):
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _one_separator(text):
    """*text* with every run of path separators written as one ``/``."""
    import re

    return re.sub(r"[\\/]+", "/", text)


def _leaves(value):
    """Every value in *value* that holds no others, however deep."""
    if isinstance(value, dict):
        for item in value.values():
            yield from _leaves(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _leaves(item)
    else:
        yield value


def _names_no_local_path(value, *roots):
    """Whether nothing in *value* spells a path under any of *roots*.

    Spelling is the whole difficulty. The same path is written with one
    backslash by ``str``, with two by the ``repr`` an operating-system
    error quotes its file name in, with four once that has been through
    ``json.dumps``, and with forward slashes elsewhere. So separators are
    compared as separators: every run of them, on both sides, counts as
    one. Each root is tried as given and resolved, since the two differ
    where the temporary directory sits behind a symbolic link.

    And ``json.dumps`` writes every character beyond ASCII as an escape,
    so a home directory named ``Zoë`` is not in its rendering as written.
    The value is rendered both ways and each root is looked for both
    ways, as written and as ``json.dumps`` escapes it.
    """
    renderings = {
        _one_separator(json.dumps(value, default=str, ensure_ascii=ascii_only))
        for ascii_only in (True, False)
    }
    spellings = {
        _one_separator(spelling)
        for root in roots for path in (root, root.resolve())
        for spelling in (str(path), json.dumps(str(path))[1:-1])
    }
    return not any(
        spelling in rendered for spelling in spellings for rendered in renderings
    )


def _denied(target, *args, **kwargs):
    """Refuse *target* the way the operating system does.

    A real ``PermissionError`` carrying the file name, so its text is the
    system's own rendering: the name in quotes, by ``repr``, which on
    Windows writes every backslash twice.
    """
    raise PermissionError(13, "Permission denied", str(target))


#: The default tools that open a store, with the variable that places the
#: store and the code they answer with when it cannot be used.
_STORE_TOOLS = [
    ("get_changes", {}, "WORSAGA_CACHE_PATH", "cache_unavailable"),
    ("search_text", {"query": "elasticity"}, "WORSAGA_INDEX_PATH",
     "index_unavailable"),
]

#: The two tools that write a store, the store each writes, and its code.
_STORE_WRITERS = [
    ("sync_now", {}, "cache", "cache_unavailable"),
    ("build_search_index", {"max_files": 1}, "index", "index_unavailable"),
]


class TestThePathCheckItself:
    """The assertion the tests below lean on has to see every spelling.

    It once compared a handful of fixed spellings, and passed results
    that carried the path in the one an operating-system error uses.
    """

    def test_it_sees_the_spelling_an_operating_system_error_uses(self, tmp_path):
        path = tmp_path / "cache.db"
        as_the_system_says_it = str(PermissionError(13, "Permission denied", str(path)))
        assert repr(str(path)) in as_the_system_says_it

        assert not _names_no_local_path(as_the_system_says_it, tmp_path)
        assert not _names_no_local_path({"warnings": [as_the_system_says_it]}, path)

    @pytest.mark.parametrize("spell", [
        str,
        lambda path: path.as_posix(),
        lambda path: str(path).replace("\\", "\\\\"),
        lambda path: json.dumps(json.dumps(str(path))),
    ])
    def test_it_sees_the_others(self, spell, tmp_path):
        assert not _names_no_local_path([f"at {spell(tmp_path / 'x.db')}"], tmp_path)

    def test_it_passes_what_names_no_place(self, tmp_path):
        assert _names_no_local_path(
            {"error": "Run 'worsaga config' to see where the file is."}, tmp_path,
        )

    def test_it_sees_a_home_directory_named_beyond_ascii(self, tmp_path):
        """``json.dumps`` writes every character beyond ASCII as an escape,
        so a root looked for only as it is written was never found, and a
        result naming it passed."""
        home = tmp_path / "Zo\u00eb"
        path = home / "tmp" / "cache.db"
        as_the_system_says_it = str(
            PermissionError(13, "Permission denied", str(path)),
        )

        assert not _names_no_local_path(as_the_system_says_it, home)
        assert not _names_no_local_path({"warnings": [f"at {path}"]}, home)
        assert not _names_no_local_path([path.as_posix()], home)
        assert _names_no_local_path(
            {"error": "Run 'worsaga config' to see where the file is."}, home,
        )


class _GradesWithFeedback:
    """A live-site client whose only gradebook item carries feedback.

    Live, not demo: demo mode digests feedback with a fixed key of its
    own and never reads the one kept with the configuration.
    """

    base_url = "https://moodle.test.invalid"
    verified_userid = 4242

    def get_courses(self):
        return [{"id": 201, "shortname": "ECON101", "fullname": "Economics"}]

    def get_user_grade_items(self, course_id):
        return {"usergrades": [{"gradeitems": [
            {"id": 9, "itemname": "Problem Set 1", "gradeformatted": "70.00",
             "grademin": 0, "grademax": 100, "feedback": "Well argued."},
        ]}]}

    def get_assignments_by_courses(self, course_ids):
        return {"courses": []}

    def get_quizzes(self, course_ids=None):
        return {"quizzes": []}


class TestConfigurationErrorsNameNoLocalFile:
    """A host is told what is wrong with the configuration, not where it is.

    The command line names the file, because the person reading it is the
    one who can open it. A host got the same sentence, with a path into
    the user's home directory in it.
    """

    @pytest.fixture
    def another_sites_token(self, monkeypatch):
        """A config file whose token is for a site other than WORSAGA_URL's."""
        from worsaga import config

        path = config.DEFAULT_CONFIG_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "url": "https://another.test.invalid",
            "token": "stored-token-for-another-site",
            "userid": 5,
        }), encoding="utf-8")
        monkeypatch.delenv("WORSAGA_TOKEN")
        monkeypatch.setattr(mcp_server._no_session, "client", None)
        return path

    def test_a_tool_says_why_and_not_where(self, another_sites_token, tmp_path):
        received = call_through_a_client(mcp_server, "list_courses")
        assert received.isError is True
        said = " ".join(
            getattr(part, "text", "") for part in received.content
        )
        assert "WORSAGA_URL names" in said
        assert "Worsaga's config file" in said
        assert _names_no_local_path(said, tmp_path)
        for answer in (mcp_server.get_connection_info(),
                       mcp_server.get_changes()[0]):
            assert answer["error_code"] == "auth"
            assert "WORSAGA_URL names" in answer["error"]
            assert _names_no_local_path(answer, tmp_path)

    def test_the_command_line_still_names_the_file(
        self, another_sites_token, capsys,
    ):
        from worsaga.cli import main

        with pytest.raises(SystemExit):
            main(["courses"])
        assert str(another_sites_token) in capsys.readouterr().err

    def test_one_raised_from_inside_a_tool_is_named_too(self, tmp_path):
        # The cache can need the key to read what it holds, and a failure
        # there leaves the tool as an error, through the wrapper every
        # tool goes through.
        from worsaga import config
        from worsaga.config import FeedbackKeyError

        def _refused(*args, **kwargs):
            raise FeedbackKeyError(
                f"the config file {config.DEFAULT_CONFIG_PATH} could not be "
                "read (Permission denied), so whether the feedback key is in "
                "the credential store or beside it is not known"
            )

        with patch.object(mcp_server, "_get_recent_changes", _refused), \
                patch.object(
                    mcp_server, "_get_client",
                    return_value=_GradesWithFeedback(),
                ):
            received = call_through_a_client(mcp_server, "get_changes")
        said = " ".join(getattr(part, "text", "") for part in received.content)
        assert received.isError is True
        assert "could not be read (Permission denied)" in said
        assert _names_no_local_path(said, tmp_path)

    @pytest.mark.parametrize(
        ("categories", "outcome"),
        [("grades", "failed"), ("grades,deadlines", "partial")],
    )
    def test_a_feedback_key_that_cannot_be_read_is_not_located(
        self, tmp_path, categories, outcome,
    ):
        from worsaga.config import feedback_key_path

        # A folder where the key file belongs: there, and not readable as
        # a file, on every platform.
        feedback_key_path().mkdir(parents=True)
        with patch.object(
            mcp_server, "_get_client", return_value=_GradesWithFeedback(),
        ):
            result = mcp_server.sync_now(categories=categories)
        assert result["outcome"] == outcome
        (said,) = [w for w in result["warnings"] if "feedback key" in w]
        assert said.startswith("grades: ")
        assert _names_no_local_path(result, tmp_path)


class _ARefusedFileFirst:
    """One course: a file the policy refuses, listed before one it allows."""

    base_url = "https://moodle.test.invalid"
    verified_userid = 4242

    def __init__(self):
        self.downloads = []

    def get_courses(self):
        return [{"id": 201, "shortname": "ECON101", "fullname": "Economics"}]

    def get_course_contents(self, course_id):
        def module(module_id, name, mimetype):
            return {"id": module_id, "name": name, "modname": "resource",
                    "contents": [{
                        "type": "file", "filename": name, "filepath": "/",
                        "fileurl": f"{self.base_url}/pluginfile.php/{name}",
                        "filesize": 40, "mimetype": mimetype,
                        "timemodified": 1000,
                    }]}

        return [{"id": 10, "section": 1, "name": "Week 1", "modules": [
            module(100, "bad.txt", "application/x-msdownload"),
            module(101, "good.txt", "text/plain"),
        ]}]

    def download_file(self, fileurl):
        self.downloads.append(fileurl)
        return b"Elasticity measures how demand responds to price."


class TestAPolicyRefusalSpendsNoDownload:
    """A file refused before any request is made is not a file fetched.

    Charged to the budget, a refused file listed first took the only
    place a one-file build had, on every run, and the file after it was
    never reached: two builds, no downloads, "budget exhausted, run
    again".
    """

    def test_the_next_permitted_file_is_indexed(self):
        client = _ARefusedFileFirst()
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.build_search_index(max_files=1)
            found = mcp_server.search_text("elasticity")
        assert result["files_indexed"] == 1
        assert result["files_failed"] == 1
        assert result["budget_exhausted"] is False
        assert [w for w in result["warnings"] if "bad.txt" in w]
        assert [url.rsplit("/", 1)[-1] for url in client.downloads] == [
            "good.txt",
        ]
        assert [hit["file_name"] for hit in found["hits"]] == ["good.txt"]

    def test_a_link_refused_as_malformed_spends_nothing_either(self):
        from worsaga.client import DownloadError
        from worsaga.textindex import build_text_index

        client = _ARefusedFileFirst()
        fetch = client.download_file

        def download_file(fileurl):
            if fileurl.endswith("bad.txt"):
                raise DownloadError("invalid_url", "'bad.txt': not this site")
            return fetch(fileurl)

        client.download_file = download_file
        result = build_text_index(client, max_files=1)
        assert result["files_indexed"] == 1
        assert result["budget_exhausted"] is False


class TestUnreadableStores:
    """The default tools that open a store, on one this build cannot use.

    The stores raise for that, in words written for the command line.
    Left to travel, the failure reached the client as FastMCP's
    ``isError`` string, which an agent cannot branch on, and its text
    named the file by its full path.
    """

    def _call(self, name, arguments):
        with patch.object(mcp_server, "_get_client", return_value=_FakeClient()):
            return getattr(mcp_server, name)(**arguments)

    def _only_error(self, result):
        """The error record, out of the list a list-returning tool wraps it in."""
        if isinstance(result, list):
            assert len(result) == 1
            result = result[0]
        return result

    def _assert_plain_refusal(self, error, path, *, code, says):
        assert set(error) == {"error", "error_code"}
        assert error["error_code"] == code
        assert code in mcp_server.ERROR_CODES
        message = error["error"]
        assert says in message
        assert "Traceback" not in message
        # It says where to look, and is not itself a place: no path of
        # any kind, the store's own included.
        assert "'worsaga config'" in message
        assert "/" not in message and "\\" not in message
        assert _names_no_local_path(error, path, path.parent)

    @pytest.mark.parametrize("name,arguments,variable,code", _STORE_TOOLS)
    def test_a_store_from_a_newer_worsaga_is_reported_and_left_alone(
        self, name, arguments, variable, code, tmp_path, monkeypatch,
    ):
        path = tmp_path / "newer.db"
        _store_from_a_newer_worsaga(path)
        monkeypatch.setenv(variable, str(path))
        digest = _file_digest(path)

        error = self._only_error(self._call(name, arguments))

        self._assert_plain_refusal(error, path, code=code, says="newer Worsaga")
        assert _file_digest(path) == digest

    @pytest.mark.parametrize("name,arguments,variable,code", _STORE_TOOLS)
    def test_a_file_that_is_not_a_database_is_reported(
        self, name, arguments, variable, code, tmp_path, monkeypatch,
    ):
        path = tmp_path / "damaged.db"
        path.write_bytes(b"this was a database once " * 400)
        monkeypatch.setenv(variable, str(path))
        digest = _file_digest(path)

        error = self._only_error(self._call(name, arguments))

        self._assert_plain_refusal(
            error, path, code=code, says="could not be opened",
        )
        assert _file_digest(path) == digest

    @pytest.mark.parametrize("name,arguments,variable,code", _STORE_TOOLS)
    def test_a_directory_where_the_store_should_be_is_reported(
        self, name, arguments, variable, code, tmp_path, monkeypatch,
    ):
        path = tmp_path / "a-folder.db"
        path.mkdir()
        monkeypatch.setenv(variable, str(path))

        error = self._only_error(self._call(name, arguments))

        self._assert_plain_refusal(
            error, path, code=code, says="could not be opened",
        )
        assert path.is_dir() and list(path.iterdir()) == []

    @pytest.mark.parametrize("name,arguments,variable,code", _STORE_TOOLS)
    def test_a_store_this_user_may_not_read_is_reported(
        self, name, arguments, variable, code, tmp_path, monkeypatch,
    ):
        path = tmp_path / "locked.db"
        monkeypatch.setenv(variable, str(path))

        # Both stores are opened through the one helper that makes the
        # file private first, and that is where a file this user may not
        # touch is refused.
        with patch("worsaga.cache.ensure_private_file", _denied):
            error = self._only_error(self._call(name, arguments))

        self._assert_plain_refusal(
            error, path, code=code, says="could not be opened",
        )

    @pytest.mark.parametrize("name,arguments,variable,code", _STORE_TOOLS)
    def test_the_answer_is_a_result_and_not_a_failed_call(
        self, name, arguments, variable, code, tmp_path, monkeypatch,
    ):
        """What a host receives, through a real client session."""
        path = tmp_path / "damaged.db"
        path.write_bytes(b"this was a database once " * 400)
        monkeypatch.setenv(variable, str(path))

        with patch.object(mcp_server, "_get_client", return_value=_FakeClient()):
            result = call_through_a_client(mcp_server, name, arguments)

        assert result.isError is False
        structured = result.structuredContent
        # A list-returning tool's structured content is wrapped once more.
        error = self._only_error(structured.get("result", structured))
        self._assert_plain_refusal(
            error, path, code=code, says="could not be opened",
        )
        assert _names_no_local_path(
            [block.text for block in result.content], path, path.parent,
        )

    def test_get_changes_still_replays_a_newer_cache_it_can_read(
        self, tmp_path, monkeypatch,
    ):
        """Refusing writes is not refusing reads: the tables are all there."""
        import sqlite3

        from worsaga.cache import CacheStore
        from worsaga.principal import scope_key

        client = _demo()
        monkeypatch.setenv(
            "WORSAGA_CACHE_PATH", str(tmp_path / "compatible-cache.db"),
        )
        # The file a replay for this client's site reads.
        path = cache_path_for(client.base_url)
        scope = scope_key(client.base_url, client.verified_userid)
        with CacheStore(path) as store:
            store.bind_principal(scope, client.verified_userid)
            store.record_change(
                scope, "files", "1:notes",
                {"kind": "new_file", "title": "Week 2 notes"},
                now=int(time.time()),
            )
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(
                "UPDATE meta SET value = '99' WHERE key = 'schema_version'",
            )
        finally:
            conn.close()

        with patch.object(mcp_server, "_get_client", return_value=client):
            events = mcp_server.get_changes()

        assert [event["title"] for event in events] == ["Week 2 notes"]

    def test_what_the_index_says_about_its_engine_is_passed_on(
        self, tmp_path, monkeypatch,
    ):
        """Only the index's account of the *file* is replaced.

        An SQLite without full-text search is a fact about this Python,
        and the index's sentence about it is the only one there is.
        """
        from worsaga.textindex import TextIndexError

        def _no_fts(*args, **kwargs):
            raise TextIndexError("This Python's SQLite lacks the FTS5 extension.")

        with patch.object(mcp_server, "_search_text_index", _no_fts):
            result = self._call("search_text", {"query": "elasticity"})

        assert result == {
            "error": "This Python's SQLite lacks the FTS5 extension.",
            "error_code": "index_unavailable",
        }

    def test_the_scheduled_sync_check_reads_past_a_cache_it_cannot_open(
        self, tmp_path, monkeypatch,
    ):
        """The third default tool that looks at a store, and it only looks."""
        import subprocess

        from worsaga import autosync

        path = tmp_path / "damaged.db"
        path.write_bytes(b"this was a database once " * 400)
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(path))
        digest = _file_digest(path)
        monkeypatch.setattr(
            autosync, "autosync_record_path", lambda: tmp_path / "autosync.json",
        )
        monkeypatch.setattr(
            autosync, "_run",
            lambda command: subprocess.CompletedProcess(command, 0, "", ""),
        )

        status = mcp_server.get_autosync_status()

        assert "error_code" not in status
        assert "last_sync_at" not in status
        assert _file_digest(path) == digest

    def test_a_sync_a_newer_cache_refuses_does_not_say_where_the_cache_is(
        self, tmp_path, monkeypatch,
    ):
        from worsaga.cache import demo_cache_path

        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "newer-cache.db"))
        # The file a demo sync writes: demo's own, beside the configured one.
        path = demo_cache_path()
        _store_from_a_newer_worsaga(path)

        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            result = mcp_server.sync_now()

        assert result["outcome"] == "failed" and result["write_refused"] is True
        assert "cache_path" not in result
        refusal = " ".join(result["warnings"])
        assert "newer Worsaga" in refusal and "'worsaga config'" in refusal
        assert _names_no_local_path(result, path, tmp_path)
        assert result["warnings"] == [mcp_server._store_message("cache", "newer")]

    def test_a_build_a_newer_index_refuses_does_not_say_where_the_index_is(
        self, tmp_path, monkeypatch,
    ):
        from worsaga.textindex import demo_index_path

        path = demo_index_path()
        _store_from_a_newer_worsaga(path)

        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            result = mcp_server.build_search_index(max_files=1)

        assert result["outcome"] == "failed"
        assert result["failure_reason"] == "write_refused"
        assert "index_path" not in result
        refusal = " ".join(result["warnings"])
        assert "newer Worsaga" in refusal and "'worsaga config'" in refusal
        assert _names_no_local_path(result, path, tmp_path)
        assert result["warnings"] == [mcp_server._store_message("index", "newer")]

    @staticmethod
    def _logged_in_a_session(monkeypatch, caplog, capsys, call, client=None):
        """What Worsaga logs, and what reaches stderr, while the server serves *call*.

        Through :func:`worsaga.mcp_server.main`, as a host starts it. The
        records of every logger under ``worsaga``, each with its traceback,
        and the server's stderr as a host captures it: a handler writing
        there, as a host's log is kept, and whatever is printed on it. The
        tools are given *client*, the demo's by default.
        """
        import logging
        import sys

        monkeypatch.setenv("WORSAGA_DEMO", "1")
        answers = []

        def _session():
            with patch.object(
                mcp_server, "_get_client", return_value=client or _demo(),
            ):
                answers.append(call())

        monkeypatch.setattr(mcp_server.mcp, "run", _session)
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            with caplog.at_level(logging.DEBUG, logger="worsaga"):
                caplog.clear()
                capsys.readouterr()
                mcp_server.main()
        finally:
            root.removeHandler(handler)
        (answer,) = answers
        logged = [
            record.getMessage() + (record.exc_text or "")
            for record in caplog.records
            if record.name == "worsaga" or record.name.startswith("worsaga.")
        ]
        return answer, logged, capsys.readouterr().err

    @pytest.mark.parametrize("store", ["cache", "index"])
    def test_what_the_server_logs_of_a_refusal_names_no_place_either(
        self, tmp_path, monkeypatch, caplog, capsys, store,
    ):
        """The run logged the store's own sentence, path and all, before
        the tool put fixed words in the result; a host keeps that log. A
        call made outside a session still logs it in full, as the command
        line does."""
        import logging

        from worsaga.cache import demo_cache_path
        from worsaga.textindex import demo_index_path

        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "newer-cache.db"))
        if store == "cache":
            path, call = demo_cache_path(), mcp_server.sync_now
            said = "Nothing was written to the local sync cache"
        else:
            path = demo_index_path()
            call = lambda: mcp_server.build_search_index(max_files=1)  # noqa: E731
            said = "Nothing was indexed"
        _store_from_a_newer_worsaga(path)

        answer, logged, stderr = self._logged_in_a_session(
            monkeypatch, caplog, capsys, call,
        )

        assert "error_code" in answer or answer["outcome"] == "failed"
        assert any(line.startswith(said) for line in logged), logged
        assert said in stderr
        assert _names_no_local_path([answer, logged, stderr], path, tmp_path)

        with caplog.at_level(logging.DEBUG, logger="worsaga"):
            caplog.clear()
            with patch.object(mcp_server, "_get_client", return_value=_demo()):
                call()
        outside = [record.getMessage() for record in caplog.records]
        assert not _names_no_local_path(outside, path)

    @pytest.mark.parametrize("place", ["/Shared Drive/cache.db", "/cache.db", "/db"])
    def test_a_store_moved_where_no_pattern_sees_a_path_is_not_logged(
        self, monkeypatch, place,
    ):
        """A path at the top of a drive, or under a folder with a space in
        its name, is no path to a pattern; the store's own file is known
        however it is spelt, and however short its name."""
        import logging
        from pathlib import Path

        monkeypatch.setattr(mcp_server, "default_cache_path", lambda: Path(place))
        record = logging.LogRecord(
            "worsaga.sync", logging.WARNING, __file__, 1,
            "Nothing was written to the local sync cache: %s",
            (f"the sync cache at {Path(place).as_posix()} was written by a "
             "newer Worsaga",), None,
        )

        mcp_server._no_local_path_in(record)

        said = record.getMessage()
        assert said.startswith("Nothing was written to the local sync cache: ")
        assert Path(place).as_posix() not in said
        assert "'worsaga sync'" in said

    def test_a_store_kept_under_the_config_folder_is_not_logged_in_part(
        self, monkeypatch,
    ):
        """The config folder is named in what is logged; a store kept under
        it was named in part, and the rest of its path - a name its owner
        chose - was left where no pattern sees a path."""
        import logging

        from worsaga import config

        place = config.DEFAULT_CONFIG_PATH.parent / "Work" / "PrivateCourse.db"
        monkeypatch.setattr(mcp_server, "default_cache_path", lambda: place)
        record = logging.LogRecord(
            "worsaga.principal", logging.WARNING, __file__, 1,
            "Quarantined %d group(s) of older rows in the local %s at %s",
            (1, "sync cache", str(place)), None,
        )

        mcp_server._no_local_path_in(record)

        said = record.getMessage()
        assert "PrivateCourse" not in said
        assert "'worsaga config'" in said

    def test_what_the_sync_lock_logs_names_no_place(
        self, tmp_path, monkeypatch, caplog, capsys,
    ):
        """A lock that cannot be made: a sync somebody asks for runs on
        without it, and says where it could not be made - in a terminal."""
        from worsaga import synclock

        def _refused(path, **kwargs):
            raise PermissionError(13, "Permission denied", str(path))

        monkeypatch.setattr(synclock, "open_new_private_file", _refused)
        lock = synclock.SyncLock("https://moodle.test.invalid", tmp_path / "cache.db")

        answer, logged, stderr = self._logged_in_a_session(
            monkeypatch, caplog, capsys, lock.acquire,
        )

        assert answer is True
        assert any(line.startswith("could not create the sync lock at") for line in logged), logged
        assert any("Permission denied" in line for line in logged), logged
        assert "could not create the sync lock at" in stderr
        assert _names_no_local_path([logged, stderr], tmp_path)

    def test_older_rows_set_aside_on_the_way_are_not_logged_with_their_store(
        self, tmp_path, monkeypatch, caplog, capsys,
    ):
        """The first open of a store an older Worsaga wrote sets its rows
        aside and says where - from the module that keys stores by account,
        which a list of the sync's own modules left out."""
        from test_principal import seed_legacy_cache

        from worsaga.cache import demo_cache_path

        path = demo_cache_path()
        seed_legacy_cache(path, principal=None)

        answer, logged, stderr = self._logged_in_a_session(
            monkeypatch, caplog, capsys, mcp_server.sync_now,
        )

        assert answer["outcome"] in ("success", "partial"), answer
        assert any(line.startswith("Quarantined 1 group(s)") for line in logged), logged
        assert "Quarantined 1 group(s)" in stderr
        assert _names_no_local_path([answer, logged, stderr], path, tmp_path)

    def test_a_held_sync_state_lock_is_not_logged_with_its_file(
        self, tmp_path, monkeypatch, caplog, capsys,
    ):
        """Another process holds the sync state's lock past the wait, and
        the outcome is not recorded: said, without where the lock is."""
        from worsaga import syncstate

        destination = syncstate.sync_state_path()
        holder = syncstate.SyncLock(
            "worsaga-syncstate", destination,
            path=syncstate.state_lock_path(destination),
            ttl_seconds=syncstate.STATE_LOCK_TTL_SECONDS,
        )
        assert holder.acquire() is True
        monkeypatch.setattr(syncstate, "_LOCK_ATTEMPTS", 2)
        try:
            answer, logged, stderr = self._logged_in_a_session(
                monkeypatch, caplog, capsys,
                lambda: syncstate.record_outcome(
                    "https://moodle.test.invalid", "success",
                ),
            )
        finally:
            holder.release()

        assert answer["last_outcome"] == "success"
        assert any("has held the sync state lock" in line for line in logged), logged
        assert "has held the sync state lock" in stderr
        assert _names_no_local_path([logged, stderr], tmp_path)

    def test_a_store_that_cannot_be_worked_out_fails_neither_the_sync_nor_its_log(
        self, tmp_path, monkeypatch, caplog, capsys,
    ):
        """Python 3.10 to 3.12 raise RuntimeError, quoting the path, for a
        store that is a link leading back to itself. The sync has already
        kept what it fetched; neither its result nor what it logs may then
        fail on, or quote, that store."""
        from worsaga import textindex
        from worsaga.demo import DemoMoodleClient

        class _ASite(DemoMoodleClient):
            """The demo's courses, synced as a real site's are."""

            is_demo = False

        looped = tmp_path / "search.db"

        def _loops():
            raise RuntimeError(f"Symlink loop from '{looped}'")

        monkeypatch.setattr(textindex, "default_index_path", _loops)
        monkeypatch.setattr(mcp_server, "default_index_path", _loops)

        answer, logged, stderr = self._logged_in_a_session(
            monkeypatch, caplog, capsys, mcp_server.sync_now, client=_ASite(),
        )

        assert answer["outcome"] in ("success", "partial"), answer
        assert any("RuntimeError" in str(each) for each in answer["warnings"])
        assert any(
            line.startswith("could not update the search index") for line in logged
        ), logged
        assert _names_no_local_path([answer, logged, stderr], tmp_path)

    def test_a_folder_whose_permissions_could_not_be_limited_is_not_named(
        self, tmp_path, monkeypatch, caplog, capsys,
    ):
        """Printed on stderr rather than logged, so no log hook sees it:
        the session words it without the folder. The command line names
        it, for the person who can open it."""
        from worsaga import secureio

        monkeypatch.setattr(secureio, "_reported_access_problems", set())

        def _loose():
            secureio._warn_unprotected(
                tmp_path / "cache.db", "the drive keeps no permissions",
                directory=False,
            )

        _, _, stderr = self._logged_in_a_session(monkeypatch, caplog, capsys, _loose)

        assert "could not limit the files it writes in one of its folders" in stderr
        assert "'worsaga config'" in stderr
        assert _names_no_local_path(stderr, tmp_path)

        monkeypatch.setattr(secureio, "_reported_access_problems", set())
        _loose()
        assert not _names_no_local_path(capsys.readouterr().err, tmp_path)

    def test_working_out_where_the_stores_are_prints_nothing(
        self, monkeypatch, caplog, capsys,
    ):
        """An override that is refused is reported by the command that
        uses it. Looked up to be recognised in what is logged, it was
        printed on the server's stderr - the value it was set to with it."""
        import logging

        from worsaga.textindex import default_index_path

        monkeypatch.setenv("WORSAGA_INDEX_PATH", "private-relative/some.db")
        warned = logging.getLogger("worsaga.sync")

        _, logged, stderr = self._logged_in_a_session(
            monkeypatch, caplog, capsys,
            lambda: warned.warning("sync fetch failed for %s: %s", "grades", "timed out"),
        )

        assert "sync fetch failed for grades: timed out" in stderr
        assert "private-relative" not in stderr + "".join(logged)
        # Not marked as said, either: what does use the index says it.
        default_index_path()
        assert "private-relative" in capsys.readouterr().err

    def test_where_the_stores_are_is_worked_out_once_a_session(
        self, monkeypatch, caplog, capsys,
    ):
        """Each value of each record is looked at for the stores' paths.
        Where the stores are is worked out once, as the session starts,
        and not again for every record; outside a session it is looked up
        each time, since an override may have changed since."""
        import logging

        looked_up = []
        real = mcp_server._looked_up_spellings

        def _counted():
            looked_up.append(True)
            return real()

        monkeypatch.setattr(mcp_server, "_looked_up_spellings", _counted)
        warned = logging.getLogger("worsaga.sync")

        def _several():
            for part in ("grades", "files", "forums"):
                warned.warning("sync fetch failed for %s: %s", part, "timed out")

        _, logged, _ = self._logged_in_a_session(monkeypatch, caplog, capsys, _several)

        assert [line for line in logged if line.startswith("sync fetch failed")] == [
            f"sync fetch failed for {part}: timed out"
            for part in ("grades", "files", "forums")
        ]
        assert len(looked_up) == 1

        looked_up.clear()
        for part in ("grades", "files"):
            mcp_server._no_local_path_in(logging.LogRecord(
                "worsaga.sync", logging.WARNING, __file__, 1,
                "sync fetch failed for %s", (part,), None,
            ))
        assert len(looked_up) == 2

    def test_where_worsaga_is_installed_is_not_in_a_record_either(
        self, tmp_path, monkeypatch, caplog, capsys,
    ):
        """A host's formatter may give each line the file that logged it.
        That is where Worsaga is installed, under the account of whoever
        installed it: a Worsaga module's record names its file only, while
        the server serves, and in full outside a session."""
        import logging
        import os
        import sys
        from pathlib import Path

        import worsaga
        from worsaga import principal

        installed = os.path.dirname(principal.__file__)
        assert installed == os.path.dirname(worsaga.__file__)

        def _quarantine():
            principal.report_quarantine(
                groups=1, store_label="sync cache",
                store_path=str(tmp_path / "cache.db"), rebuild="worsaga sync",
            )

        shown = logging.Formatter("%(pathname)s|%(filename)s|%(message)s")
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(shown)
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            _, _, stderr = self._logged_in_a_session(
                monkeypatch, caplog, capsys, _quarantine,
            )
            served = [
                record for record in caplog.records
                if record.name == "worsaga.principal"
            ]
            with caplog.at_level(logging.WARNING, logger="worsaga"):
                caplog.clear()
                _quarantine()
            unserved = [
                record for record in caplog.records
                if record.name == "worsaga.principal"
            ]
            capsys.readouterr()
        finally:
            root.removeHandler(handler)

        assert served and unserved
        for record in served:
            assert shown.format(record).startswith("principal.py|principal.py|")
        assert "principal.py|principal.py|Quarantined 1 group(s)" in stderr
        assert installed not in stderr
        assert installed.replace("\\", "/") not in stderr
        # The command line logs it in full, for the person who can open it.
        assert all(
            Path(record.pathname) == Path(principal.__file__) for record in unserved
        )

    @pytest.mark.parametrize("kind", ["damaged", "directory"])
    def test_a_sync_or_build_that_cannot_open_its_store_does_not_say_where(
        self, kind, tmp_path, monkeypatch,
    ):
        """The two tools that write a store report one they cannot read as
        the outcome of the run; what they report must not name the file."""
        from worsaga.cache import demo_cache_path
        from worsaga.textindex import demo_index_path

        monkeypatch.setenv(
            "WORSAGA_CACHE_PATH", str(tmp_path / "unusable-cache.db"),
        )
        for path in (demo_cache_path(), demo_index_path()):
            if kind == "damaged":
                path.write_bytes(b"this was a database once " * 400)
            else:
                path.mkdir()

        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            synced = mcp_server.sync_now()
            built = mcp_server.build_search_index(max_files=1)

        for result in (synced, built):
            assert result["outcome"] == "failed"
            assert result["write_refused"] is True
            assert not {"cache_path", "index_path"} & set(result)
            assert "'worsaga config'" in " ".join(result["warnings"])
            assert _names_no_local_path(result, tmp_path)

    def _write(self, name, arguments):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            return getattr(mcp_server, name)(**arguments)

    @pytest.mark.parametrize("name,arguments,store,code", _STORE_WRITERS)
    def test_a_refusal_in_the_systems_words_is_replaced_and_not_trimmed(
        self, name, arguments, store, code, tmp_path, monkeypatch,
    ):
        """The look at the store is refused by the operating system.

        The store reports that with its path and then the system's own
        sentence, which quotes the path again in another spelling. Taking
        the first spelling out left the second in the result.
        """
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cache.db"))

        with patch("worsaga.cache._open_read_only", _denied):
            result = self._write(name, arguments)

        assert result["outcome"] == "failed" and result["write_refused"] is True
        assert not {"cache_path", "index_path"} & set(result)
        assert _names_no_local_path(result, tmp_path)
        assert result["warnings"] == [
            mcp_server._store_message(store, "unopenable"),
        ]

    def _assert_refused_run(self, result, store, *roots):
        """A run the store took nothing from, said in this server's words."""
        assert result["outcome"] == "failed" and result["write_refused"] is True
        assert not {"cache_path", "index_path"} & set(result)
        assert result["warnings"] == [
            mcp_server._store_message(store, "unopenable"),
        ]
        assert _names_no_local_path(result, *roots)

    @pytest.mark.parametrize("name,arguments,store,code", _STORE_WRITERS)
    def test_a_store_that_cannot_be_created_is_an_answer(
        self, name, arguments, store, code, tmp_path, monkeypatch,
    ):
        """No store yet, and nowhere to put one: its folder is a file.

        The look before the run sees that a path through a file can never
        be created, so the run takes nothing - and says so without the
        path the store's own sentence quotes.
        """
        from worsaga.cache import demo_cache_path
        from worsaga.textindex import demo_index_path

        in_the_way = tmp_path / "not-a-folder"
        in_the_way.write_text("a file where the folder should be")
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(in_the_way / "cache.db"))
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(in_the_way / "search.db"))
        assert not demo_index_path().exists()
        assert not demo_cache_path().exists()

        answer = self._write(name, arguments)

        self._assert_refused_run(answer, store, in_the_way, tmp_path)
        assert in_the_way.read_text() == "a file where the folder should be"

    @pytest.mark.parametrize("name,arguments,store,code", _STORE_WRITERS)
    def test_a_folder_this_user_may_not_write_to_is_an_answer(
        self, name, arguments, store, code, tmp_path, monkeypatch,
    ):
        """No store yet, and creating one is refused.

        The look finds nothing against a store that is not there, so the
        failure comes from creating it, in the system's words with the
        path in them. The sync reports a run the cache took nothing from;
        the build, which raises it, an index that could not be opened or
        created.
        """
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cache.db"))

        with patch("worsaga.cache.ensure_private_file", _denied):
            answer = self._write(name, arguments)

        if name == "sync_now":
            self._assert_refused_run(answer, store, tmp_path)
        else:
            self._assert_plain_refusal(
                answer, tmp_path, code=code, says="could not be opened or created",
            )

    def test_an_index_that_fails_partway_through_a_build_is_not_called_untouched(
        self, tmp_path,
    ):
        """The index commits each document as it goes, so a build that
        fails at the second keeps the first. The answer said that nothing
        had been read from the index or written to it."""
        import sqlite3

        from worsaga.textindex import TextIndexStore

        written = []
        upsert = TextIndexStore.upsert_document

        def _the_second_finds_the_disk_full(store, *args, **kwargs):
            if written:
                raise sqlite3.OperationalError("database or disk is full")
            upsert(store, *args, **kwargs)
            written.append(args[1])

        with patch.object(
            TextIndexStore, "upsert_document", _the_second_finds_the_disk_full,
        ):
            answer = self._write(
                "build_search_index", {"course_id": "ECON101", "max_files": 5},
            )
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            kept = mcp_server.search_text("elasticity")

        assert len(written) == 1
        assert kept["index"]["documents"] == 1
        self._assert_plain_refusal(
            answer, tmp_path, code="index_unavailable",
            says="failed partway through",
        )
        assert "Nothing was read from it or written to it" not in answer["error"]

    @pytest.mark.parametrize("raised,problem", [
        ("unreadable", "unopenable"), ("newer", "newer"),
    ])
    def test_a_store_error_the_index_did_not_wrap_is_still_answered(
        self, raised, problem, tmp_path,
    ):
        """The index wraps the shared store layer's exceptions in its own.

        One that came through unwrapped was a failed call whose text was
        the store's sentence, path and all.
        """
        from worsaga.cache import StoreRefusedError, StoreUnreadableError

        path = tmp_path / "search.db"
        system = str(PermissionError(13, "Permission denied", str(path)))
        exc = (
            StoreUnreadableError(
                f"the store at {path} could not be read: {system}",
                reason=system,
            )
            if raised == "unreadable"
            else StoreRefusedError(f"the store at {path} is a newer format")
        )

        def _raise(*args, **kwargs):
            raise exc

        with patch.object(mcp_server, "_build_text_index", _raise), \
                patch.object(mcp_server, "_get_client", return_value=_demo()):
            error = mcp_server.build_search_index(max_files=1)

        assert error == mcp_server._store_problem("index", problem)
        assert _names_no_local_path(error, tmp_path)

    @pytest.mark.parametrize("name,arguments,store,code", _STORE_WRITERS)
    def test_a_refused_write_to_moodle_is_never_reworded(
        self, name, arguments, store, code,
    ):
        """It is a ``PermissionError`` by inheritance, and not about a file."""
        from worsaga.client import MoodleWriteAttemptError

        def _refuse(*args, **kwargs):
            raise MoodleWriteAttemptError("mod_forum_add_discussion is not read-only")

        seam = "_run_sync" if name == "sync_now" else "_build_text_index"
        with patch.object(mcp_server, seam, _refuse):
            with pytest.raises(MoodleWriteAttemptError):
                self._write(name, arguments)

    def test_a_locked_index_is_not_called_a_newer_one(self, tmp_path, monkeypatch):
        """A search and the look at the marker fail alike on a held lock.

        Asking only whether the index would refuse a write, and reading
        any yes as "a newer Worsaga wrote this", told the user to upgrade
        when the answer was to wait.
        """
        import sqlite3

        from worsaga.textindex import TextIndexError

        def _locked(*args, **kwargs):
            raise TextIndexError("search failed: database is locked")

        def _look(path):
            raise sqlite3.OperationalError("database is locked")

        with patch.object(mcp_server, "_search_text_index", _locked), \
             patch("worsaga.cache._open_read_only", _look):
            error = self._call("search_text", {"query": "elasticity"})

        self._assert_plain_refusal(
            error, tmp_path, code="index_unavailable", says="could not be opened",
        )
        assert "newer Worsaga" not in error["error"]

    def test_an_index_that_changed_after_it_failed_still_names_no_file(
        self, tmp_path, monkeypatch,
    ):
        """The failure was a newer index; by the look, the file is gone.

        The look then has nothing against the index, and the failure's
        own sentence - the only account left - quotes the path.
        """
        from worsaga.textindex import TextIndexError, demo_index_path

        path = demo_index_path()
        assert not path.exists()

        def _newer_then_gone(*args, **kwargs):
            raise TextIndexError(
                f"the search index at {path} was written by a newer Worsaga "
                "than this one and does not hold the tables this build reads."
            )

        with patch.object(mcp_server, "_search_text_index", _newer_then_gone), \
             patch.object(mcp_server, "_get_client", return_value=_demo()):
            error = mcp_server.search_text("elasticity")

        self._assert_plain_refusal(
            error, path, code="index_unavailable", says="could not be opened",
        )

    def test_a_working_sync_and_search_do_not_say_where_the_stores_are(
        self, tmp_path,
    ):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            synced = mcp_server.sync_now()
            built = mcp_server.build_search_index(max_files=1)
            found = mcp_server.search_text("elasticity")

        assert synced["outcome"] == "success"
        assert built["files_indexed"] == 1
        assert found["index"]["documents"] == 1
        for result in (synced, built, found):
            assert _names_no_local_path(result, tmp_path)
            assert not {"cache_path", "index_path"} & set(result)


class TestAReplayAHostCanReceive:
    """What ``get_changes`` hands a real client is something it can send."""

    def test_an_event_that_cannot_be_sent_does_not_cost_the_rest(
        self, tmp_path, monkeypatch,
    ):
        """A file name a site sent with a lone surrogate in it.

        A sync records it like any other, and the replay read it back as
        an event, counted it, and put it in a result no UTF-8 encoder
        would take: the host was answered with a failure in place of the
        event behind it.
        """
        from worsaga.cache import CacheStore
        from worsaga.principal import scope_key

        client = _demo()
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cache.db"))
        path = cache_path_for(client.base_url)
        scope = scope_key(client.base_url, client.verified_userid)
        now = int(time.time())
        with CacheStore(path) as store:
            store.bind_principal(scope, client.verified_userid)
            store.record_change(
                scope, "files", "1:notes",
                {"kind": "new_file", "title": "Week 2 notes"}, now=now - 60,
            )
            store.record_change(
                scope, "files", "1:odd",
                {"kind": "new_file", "title": "Week 3 \ud800 notes"}, now=now,
            )
            store.commit()

        with patch.object(mcp_server, "_get_client", return_value=client):
            result = call_through_a_client(
                mcp_server, "get_changes", {"limit": 1},
            )

        assert result.isError is False
        events = result.structuredContent["result"]
        assert [event["title"] for event in events] == ["Week 2 notes"]


class TestScheduledSyncStatusForAHost:
    """``get_autosync_status`` hands on a copy of what the command line
    prints, without the parts that are another account's or a path
    offered for nothing."""

    def _report(self, tmp_path, **changes):
        python = tmp_path / "venv" / "bin" / "python"
        report = {
            "platform": "macos",
            "installed": False,
            "state": "absent",
            "record": {
                "platform": "macos", "method": "launchd",
                "interval_minutes": 60, "jitter_seconds": 0,
                "command": [str(python), "-m", "worsaga.cli", "sync"],
                "installed_at": 1_700_000_000,
                "site": "https://moodle.test.invalid",
                "principal_userid": 999,
                "something_a_later_version_adds": str(tmp_path / "later"),
            },
            "record_stale": False,
            "method": "launchd",
            "plist": str(tmp_path / "LaunchAgents" / "worsaga.plist"),
            "plist_exists": False,
        }
        report.update(changes)
        return report

    def _status(self, report):
        with patch.object(mcp_server, "_autosync_status", lambda: report):
            return mcp_server.get_autosync_status()

    def test_with_nothing_registered_no_path_and_no_account_is_reported(
        self, tmp_path,
    ):
        report = self._report(tmp_path)

        status = self._status(report)

        assert status["installed"] is False and status["state"] == "absent"
        assert "plist" not in status and status["plist_exists"] is False
        assert status["record"] == {
            "platform": "macos", "method": "launchd", "interval_minutes": 60,
            "jitter_seconds": 0, "installed_at": 1_700_000_000,
            "site": "https://moodle.test.invalid",
        }
        assert "999" not in json.dumps(status)
        assert _names_no_local_path(status, tmp_path)
        # A copy: what the command line prints from is as it was.
        assert report["record"]["principal_userid"] == 999
        assert "plist" in report and "command" in report["record"]

    def test_a_scheduler_that_could_not_be_asked_counts_as_nothing_registered(
        self, tmp_path,
    ):
        status = self._status(self._report(tmp_path, state="unknown"))
        assert _names_no_local_path(status, tmp_path)
        assert "command" not in status["record"]

    def test_a_registered_job_reports_its_registration_and_not_its_account(
        self, tmp_path,
    ):
        report = self._report(tmp_path, installed=True, state="installed")

        status = self._status(report)

        assert status["record"]["command"] == report["record"]["command"]
        assert status["plist"] == report["plist"]
        assert "principal_userid" not in status["record"]
        # The account id, as a value of its own or written into one. The
        # paths are the test's own directory, whose name pytest numbers
        # and can hold the same digits, so they are taken out first.
        assert not any(
            leaf == 999
            or (isinstance(leaf, str) and "999" in leaf.replace(str(tmp_path), ""))
            for leaf in _leaves(status)
        )
        assert "something_a_later_version_adds" not in status["record"]

    @pytest.mark.parametrize("installed", [True, False])
    @pytest.mark.parametrize("stale,says", [
        (False, "could not be read"), (True, "set aside"),
    ])
    def test_a_record_that_could_not_be_read_is_not_named(
        self, installed, stale, says, tmp_path,
    ):
        record_file = tmp_path / "data" / "autosync.json"
        as_the_system_says_it = str(
            PermissionError(13, "Permission denied", str(record_file)),
        )
        report = self._report(
            tmp_path, record=None, record_stale=stale, installed=installed,
            state="installed" if installed else "absent",
            record_error=f"cannot read local auto-sync record: {as_the_system_says_it}",
        )
        del report["plist"]

        status = self._status(report)

        assert says in status["record_error"]
        assert "'worsaga auto-sync status'" in status["record_error"]
        assert _names_no_local_path(status, tmp_path)
        assert record_file.name not in json.dumps(status)

    def test_the_real_report_for_a_leftover_record(self, tmp_path, monkeypatch):
        """The scheduler lists no job; a record of one is still on disk."""
        import subprocess

        from worsaga import autosync

        record_file = tmp_path / "data" / "autosync.json"
        record_file.parent.mkdir()
        record_file.write_text(json.dumps({
            "platform": "windows", "method": "schtasks",
            "interval_minutes": 60, "jitter_seconds": 0,
            "command": [str(tmp_path / "python.exe"), "-m", "worsaga.cli", "sync"],
            "installed_at": 1_700_000_000,
            "site": "https://moodle.test.invalid",
            "principal_userid": 999,
        }))
        monkeypatch.setattr(autosync, "autosync_record_path", lambda: record_file)
        monkeypatch.setattr(
            autosync, "_run",
            lambda command: subprocess.CompletedProcess(command, 0, "", ""),
        )

        printed = autosync.autosync_status()
        status = mcp_server.get_autosync_status()

        assert status["installed"] is False
        assert status["record"]["interval_minutes"] == 60
        assert "999" not in json.dumps(status)
        assert _names_no_local_path(status, tmp_path)
        # The command line still reports all of it.
        assert printed["record"]["principal_userid"] == 999
        assert printed["record"]["command"][0] == str(tmp_path / "python.exe")

    def test_a_launchd_folder_that_cannot_be_entered(self, tmp_path, monkeypatch):
        """On macOS the report looks for the launchd file itself, and the
        look raises when the folder holding it may not be entered - before
        there is a report to copy, so the error went to the host whole,
        and it names the file under the user's home directory."""
        from worsaga import autosync

        launch_agents = tmp_path / "Library" / "LaunchAgents"

        class _BehindAFolderNobodyMayEnter:
            def __str__(self):
                return str(launch_agents / "worsaga.plist")

            def is_file(self):
                raise PermissionError(13, "Permission denied", str(self))

        monkeypatch.setattr(autosync, "autosync_platform", lambda: "macos")
        monkeypatch.setattr(
            autosync, "_macos_plist_path", _BehindAFolderNobodyMayEnter,
        )
        monkeypatch.setattr(
            autosync, "autosync_record_path", lambda: tmp_path / "none.json",
        )
        with pytest.raises(PermissionError):
            autosync.autosync_status()

        status = mcp_server.get_autosync_status()
        received = call_through_a_client(mcp_server, "get_autosync_status")

        assert received.isError is False
        for answer in (status, received.structuredContent):
            assert answer["state"] == "unknown"
            assert answer["installed"] is False
            assert "'worsaga auto-sync status'" in answer["error"]
        shown = [received.structuredContent, [b.text for b in received.content]]
        assert _names_no_local_path(shown, launch_agents, tmp_path)
        assert "worsaga.plist" not in json.dumps(shown)


class TestMissingConfiguration:
    """``get_changes`` makes no request, so it is often the first tool an
    unconfigured server is asked to run. Its answer is a result."""

    def _unconfigure(self, monkeypatch):
        for name in ("WORSAGA_URL", "WORSAGA_TOKEN", "WORSAGA_USERID"):
            monkeypatch.delenv(name, raising=False)

    def test_get_changes_answers_in_its_own_shape(self, monkeypatch, tmp_path):
        self._unconfigure(monkeypatch)

        result = mcp_server.get_changes()

        assert isinstance(result, list) and len(result) == 1
        assert set(result[0]) == {"error", "error_code"}
        assert result[0]["error_code"] == "auth"
        assert "not configured" in result[0]["error"]
        # Nothing was opened on the way to saying so.
        assert not (tmp_path / "cache.db").exists()

    def test_a_host_receives_it_as_a_result(self, monkeypatch):
        self._unconfigure(monkeypatch)

        result = call_through_a_client(mcp_server, "get_changes")

        assert result.isError is False
        assert result.structuredContent["result"][0]["error_code"] == "auth"

    def _an_unreadable_credentials_file(self, monkeypatch, tmp_path):
        """A credentials file that exists and that the system will not open."""
        from worsaga import config as config_module

        self._unconfigure(monkeypatch)
        path = tmp_path / "private" / "credentials.json"
        path.parent.mkdir()
        path.write_text("{}")
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(path))
        monkeypatch.setattr(config_module, "_load_config_file", _denied)
        return path

    def test_an_unreadable_credentials_file_is_the_same_kind_of_answer(
        self, monkeypatch, tmp_path,
    ):
        path = self._an_unreadable_credentials_file(monkeypatch, tmp_path)

        changes = mcp_server.get_changes()
        connection = mcp_server.get_connection_info()

        assert [set(record) for record in changes] == [{"error", "error_code"}]
        for record in (changes[0], connection):
            assert record["error_code"] == "auth"
            assert "credentials file could not be read" in record["error"]
            assert "'worsaga config'" in record["error"]
            assert _names_no_local_path(record, path.parent, tmp_path)
        assert not (tmp_path / "cache.db").exists()

    @pytest.mark.parametrize("name,arguments", [
        ("get_changes", {}),
        ("search_text", {"query": "elasticity"}),
        ("list_courses", {}),
        ("get_connection_info", {}),
    ])
    def test_a_host_is_never_told_where_that_file_is(
        self, name, arguments, monkeypatch, tmp_path,
    ):
        """Whatever shape the answer takes for the tool, it names no file."""
        path = self._an_unreadable_credentials_file(monkeypatch, tmp_path)

        result = call_through_a_client(mcp_server, name, arguments)

        received = [result.structuredContent, [b.text for b in result.content]]
        assert "credentials file could not be read" in json.dumps(received)
        assert _names_no_local_path(received, path.parent, tmp_path)
        assert path.name not in json.dumps(received)


# ── What the server says it is ─────────────────────────────────────────


class TestServerIdentity:
    def test_initialize_reports_worsagas_version_not_the_sdks(self):
        from importlib.metadata import version

        import worsaga

        assert introduced(mcp_server) == ("worsaga", worsaga.__version__)
        # The two differ, or this would pass with the bug in place.
        assert worsaga.__version__ != version("mcp")

    def test_an_sdk_without_the_attribute_costs_only_the_version(self):
        """Start-up must survive an SDK that keeps its version elsewhere."""

        class _NoLowLevelServer:
            pass

        class _LowLevelWithoutVersion:
            name = "worsaga"

        class _Wrapper:
            _mcp_server = _LowLevelWithoutVersion()

        assert mcp_server._report_own_version(_NoLowLevelServer()) is False
        assert mcp_server._report_own_version(_Wrapper()) is False
        # Nothing was invented on an object that never had it.
        assert not hasattr(_Wrapper._mcp_server, "version")

    def test_a_version_that_cannot_be_set_is_not_an_error(self):
        class _ReadOnlyVersion:
            @property
            def version(self):
                return None

        class _Wrapper:
            _mcp_server = _ReadOnlyVersion()

        assert mcp_server._report_own_version(_Wrapper()) is False

    def test_a_lookup_that_raises_is_not_an_error_either(self):
        """An attribute that became a property can raise anything at all,
        and looking for it is as much a part of start-up as setting it."""

        class _VersionRaises:
            @property
            def version(self):
                raise RuntimeError("not available before the server starts")

        class _Wrapper:
            _mcp_server = _VersionRaises()

        class _LowLevelRaises:
            @property
            def _mcp_server(self):
                raise RuntimeError("no low-level server yet")

        assert mcp_server._report_own_version(_Wrapper()) is False
        assert mcp_server._report_own_version(_LowLevelRaises()) is False


class TestAllCoursesSentinel:
    """``0`` means every course, and an agent sends it as ``"0"`` too."""

    def _offline_demo(self):
        from worsaga.demo import DemoMoodleClient

        class _Offline(DemoMoodleClient):
            def get_courses(self):
                raise AssertionError("the course list was fetched")

        return _Offline()

    @pytest.mark.parametrize("spelling", [0, "0", " 0 ", "00", "", None])
    def test_search_text_reads_every_spelling_as_all_courses_offline(
        self, spelling,
    ):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            mcp_server.build_search_index("ECON101", max_files=1)
        with patch.object(
            mcp_server, "_get_client", return_value=self._offline_demo(),
        ):
            result = mcp_server.search_text("elasticity", course_id=spelling)
        assert "error_code" not in result
        assert result["index"]["documents"] == 1

    def test_a_host_sending_the_string_gets_the_same_answer(self):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            mcp_server.build_search_index("ECON101", max_files=1)
        with patch.object(
            mcp_server, "_get_client", return_value=self._offline_demo(),
        ):
            result = call_through_a_client(
                mcp_server, "search_text",
                {"query": "elasticity", "course_id": "0"},
            )
        assert result.isError is False
        assert "error_code" not in result.structuredContent
        assert result.structuredContent["index"]["documents"] == 1

    def test_a_host_sending_null_gets_the_same_answer(self):
        """``None`` meant every course to the function, but the published
        type had no ``null`` in it, so a host's explicit null was refused
        by the argument check before the tool ran."""
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            mcp_server.build_search_index("ECON101", max_files=1)
        with patch.object(
            mcp_server, "_get_client", return_value=self._offline_demo(),
        ):
            result = call_through_a_client(
                mcp_server, "search_text",
                {"query": "elasticity", "course_id": None},
            )
        assert result.isError is False
        assert "error_code" not in result.structuredContent
        assert result.structuredContent["index"]["documents"] == 1

    def test_a_short_code_is_still_looked_up(self):
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            result = mcp_server.search_text("elasticity", course_id="NOPE999")
        assert result["error_code"] == "course_not_found"

    @pytest.mark.parametrize("blank", ["   ", " ", "\t", " \n "])
    def test_a_string_of_spaces_is_not_every_course(self, blank):
        """It was sent, it names nothing, and it must not widen the call.

        Nor is it handed on to be looked up: neither the build nor the
        index ever sees it.
        """
        handed = []

        def _build(client, *, course=None, week=None, max_files=0):
            handed.append(course)
            return {}

        def _must_not_run(*args, **kwargs):
            raise AssertionError("a blank course reached the index")

        with patch.object(mcp_server, "_get_client", return_value=_demo()), \
                patch.object(mcp_server, "_build_text_index", _build), \
                patch.object(mcp_server, "_search_text_index", _must_not_run):
            built = mcp_server.build_search_index(course_id=blank)
            found = mcp_server.search_text("elasticity", course_id=blank)

        assert handed == []
        assert built["error_code"] == "course_not_found"
        assert found["error_code"] == "course_not_found"

    def _with_a_two_letter_stem(self):
        """The demo, with ECON101 filed under a code whose stem is two letters.

        The stem is what comes before a code's first ``_`` or ``-``, and a
        name up to two characters shorter than a stem is a prefix of it.
        """
        client = _demo()
        # A copy: the demo's course list is one module-level list, shared
        # by every demo client in the process.
        client._data["courses"] = [dict(c) for c in client._data["courses"]]
        renamed = 0
        for course in client._data["courses"]:
            if course["shortname"] == "ECON101":
                course["shortname"] = "AA-101"
                renamed += 1
        assert renamed == 1
        return client

    @pytest.mark.parametrize("blank", ["   ", "\t", " \n ", "\u202e"])
    def test_a_blank_name_does_not_pick_a_course_with_a_two_letter_stem(
        self, blank,
    ):
        """What is left of it once spaces and hidden characters are gone is
        the empty string, which starts every code. The lookup took it as a
        prefix of ``AA-101``: the build indexed that course and the search
        searched it."""
        from worsaga.textindex import demo_index_path

        client = self._with_a_two_letter_stem()
        with patch.object(mcp_server, "_get_client", return_value=client):
            built = mcp_server.build_search_index(course_id=blank, max_files=2)
            found = mcp_server.search_text("elasticity", course_id=blank)

        assert built["error_code"] == "course_not_found"
        assert found["error_code"] == "course_not_found"
        assert not demo_index_path().exists()

    @pytest.mark.parametrize("blank", ["", "   ", "\u202e"])
    def test_no_course_taking_tool_reads_a_blank_name_as_a_course(self, blank):
        """The lookup every course-taking tool shares, which is where the
        empty name met the short stem; only the two index tools read
        ``""`` as every course, before it gets there."""
        client = self._with_a_two_letter_stem()
        with patch.object(mcp_server, "_get_client", return_value=client):
            answers = {
                "get_course_contents": mcp_server.get_course_contents(blank),
                "get_week_materials": mcp_server.get_week_materials(blank, "1"),
                "get_assignments": mcp_server.get_assignments(blank),
                "get_calendar_events": mcp_server.get_calendar_events(blank),
            }
        for name, answer in answers.items():
            assert isinstance(answer, dict), name
            assert answer["error_code"] == "course_not_found", name

    def test_the_two_letter_stem_still_answers_to_its_own_name(self):
        client = self._with_a_two_letter_stem()
        with patch.object(mcp_server, "_get_client", return_value=client):
            contents = mcp_server.get_course_contents("AA")
        assert isinstance(contents, list) and contents

    def test_spaces_reach_no_course_and_create_no_index(self, tmp_path):
        """The same with the build left in place: nothing is indexed."""
        from worsaga.textindex import demo_index_path

        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            result = mcp_server.build_search_index(course_id="   ", max_files=2)

        assert result["error_code"] == "course_not_found"
        assert not demo_index_path().exists()

    @pytest.mark.parametrize("spelling", [0, "0", " 0 ", ""])
    def test_build_search_index_reads_it_the_same_way(self, spelling):
        seen = {}

        def _capture(client, *, course=None, week=None, max_files=0):
            seen["course_id"] = course
            return {}

        with patch.object(mcp_server, "_build_text_index", _capture), \
                patch.object(
                    mcp_server, "_get_client",
                    return_value=self._offline_demo()):
            result = mcp_server.build_search_index(course_id=spelling)
        assert "error_code" not in result
        assert seen["course_id"] is None


# ── ISSUE 3: extract_material response is deterministically bounded ────


def _section_with_big_txt(char_count):
    text = "\n".join(
        f"unique economics note number {i} on supply demand and elasticity"
        for i in range(char_count // 60 + 1)
    )
    return _section_with_txt_material(text_name="big.txt"), text.encode()


class TestExtractMaterialBounding:
    def test_markdown_omitted_by_default(self):
        sections = _section_with_txt_material()
        client = _FakeClient(contents=sections, file_bytes=b"Short study note.")
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.extract_material(42, "1", index=0)
        assert result["pages"]
        assert "markdown" not in result["pages"][0]
        assert result["pages"][0]["text"]

    def test_markdown_included_on_request(self):
        sections = _section_with_txt_material()
        client = _FakeClient(contents=sections, file_bytes=b"Short study note.")
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.extract_material(
                42, "1", index=0, include_markdown=True,
            )
        assert "markdown" in result["pages"][0]

    def test_response_bounded_default(self):
        sections, blob = _section_with_big_txt(400_000)
        client = _FakeClient(contents=sections, file_bytes=blob)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.extract_material(42, "1", index=0)
        assert len(json.dumps(result)) <= mcp_server.MAX_EXTRACT_RESPONSE_CHARS
        # No markdown duplication on the default path.
        assert all("markdown" not in p for p in result["pages"])

    def test_response_bounded_with_markdown(self):
        sections, blob = _section_with_big_txt(400_000)
        client = _FakeClient(contents=sections, file_bytes=blob)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.extract_material(
                42, "1", index=0, include_markdown=True,
            )
        dumped = json.dumps(result)
        assert len(dumped) <= mcp_server.MAX_EXTRACT_RESPONSE_CHARS
        assert _LEAK_TOKEN not in dumped

    def test_oversize_response_warns_about_truncation(self):
        sections, blob = _section_with_big_txt(400_000)
        client = _FakeClient(contents=sections, file_bytes=blob)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.extract_material(
                42, "1", index=0, include_markdown=True,
            )
        assert len(json.dumps(result)) <= mcp_server.MAX_EXTRACT_RESPONSE_CHARS
        assert any("truncated" in w.lower() for w in result["warnings"])

    def test_the_bound_holds_for_the_result_as_it_is_sent(self):
        # Each empty "token=" gains a three-character marker when the
        # result is redacted on its way out. Measured before that, a
        # result well inside the bound left the server far outside it.
        sections = _section_with_txt_material()
        sections[0]["modules"][0]["name"] = "token= " * 9_000
        client = _FakeClient(
            contents=sections,
            file_bytes=("study note " * 5_500).encode(),
        )
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.extract_material(42, "1", index=0)
        assert len(json.dumps(result)) <= mcp_server.MAX_EXTRACT_RESPONSE_CHARS
        assert any("truncated" in w.lower() for w in result["warnings"])

    def test_the_warning_that_says_so_fits_inside_the_bound(self):
        # Shedding the last page's Markdown brings the result just under
        # the bound - not far enough under for the warning added after.
        cap = mcp_server.MAX_EXTRACT_RESPONSE_CHARS
        result = {
            "filename": "notes.txt", "warnings": [],
            "pages": [
                {"page": 1, "text": "a", "markdown": ""},
                {"page": 2, "text": "b", "markdown": "m" * 100},
            ],
        }
        result["pages"][0]["text"] = "a" * (
            cap + 10 - len(json.dumps(result)) + 1
        )
        assert len(json.dumps(result)) == cap + 10
        bounded = mcp_server._bound_extract_response(result, include_markdown=True)
        assert len(json.dumps(bounded)) <= cap
        assert any("truncated" in w.lower() for w in bounded["warnings"])

    def test_the_advice_names_only_what_can_be_asked_for(self):
        # There is no page to ask for: the tool takes a material, not a
        # page of one.
        sections, blob = _section_with_big_txt(400_000)
        client = _FakeClient(contents=sections, file_bytes=blob)
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.extract_material(
                42, "1", index=0, include_markdown=True,
            )
        assert len(json.dumps(result, indent=2)) <= (
            mcp_server.MAX_EXTRACT_RESPONSE_CHARS
        )
        (advice,) = [w for w in result["warnings"] if "MCP limit" in w]
        assert "page" not in advice.replace("pages", "")
        assert "download_material" in advice
        import inspect

        parameters = inspect.signature(mcp_server.extract_material).parameters
        for named in ("match", "index"):
            assert named in advice and named in parameters

    def test_a_result_still_over_after_its_text_is_gone_is_cut_to_fit(self):
        # Hundreds of pages, each nearly empty and each with a long warning
        # of its own: emptying the text is not enough.
        cap = mcp_server.MAX_EXTRACT_RESPONSE_CHARS
        said = "Slide could not be parsed: " + "an unreadable shape; " * 24
        result = {"filename": "deck.pptx", "warnings": [], "pages": [
            {"page": n, "text": "x", "warnings": [said]}
            for n in range(1, 301)
        ]}
        assert len(json.dumps(result)) > cap
        bounded = mcp_server._bound_extract_response(result, include_markdown=False)
        assert len(json.dumps(bounded)) <= cap
        assert bounded["pages"][0]["page"] == 1
        assert any("truncated" in w.lower() for w in bounded["warnings"])

    @staticmethod
    def _one_folder_of(count):
        return [{"id": 1, "name": "Week 1", "section": 1, "modules": [{
            "id": 10, "name": "Readings", "modname": "folder",
            "contents": [
                {"type": "file", "filename": f"reading-{n:04d}.pdf",
                 "filepath": "/", "fileurl": f"https://moodle.example.com/r{n}",
                 "filesize": 1024, "mimetype": "application/pdf",
                 "timemodified": 0}
                for n in range(count)
            ],
        }]}]

    @pytest.mark.parametrize("tool", ["extract_material", "download_material"])
    def test_a_long_candidate_list_is_bounded_and_says_so(self, tool):
        client = _FakeClient(contents=self._one_folder_of(1_000))
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = getattr(mcp_server, tool)(42, "1")
        # As a host receives it: indented, which for a list of short
        # records is a fifth longer than written compactly.
        sent = json.dumps(result, indent=2)
        assert len(sent) <= mcp_server.MAX_EXTRACT_RESPONSE_CHARS
        # In this tool's own terms: it has no --index or --match.
        assert "--" not in result["error"]
        assert "Pass index" in result["error"]
        listed = result["candidates"]
        assert 0 < len(listed) < 1_000
        assert result["candidates_omitted"] == 1_000 - len(listed)
        # The start of the list, so every index shown is still the one
        # to pass.
        assert [c["index"] for c in listed] == list(range(len(listed)))
        assert f"{result['candidates_omitted']} more" in result["error"]

    def test_a_short_candidate_list_is_whole(self):
        client = _FakeClient(contents=self._one_folder_of(3))
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.extract_material(42, "1")
        assert len(result["candidates"]) == 3
        assert "candidates_omitted" not in result


# ── Course-argument resolution: int|str short-codes (MCP) ─────────────


class TestCourseArgResolution:
    """Course-taking tools accept a numeric id *or* a course short-code
    (exact match or unambiguous prefix), returning structured errors for
    unknown and ambiguous names — so an agent need not call list_courses
    first."""

    def _courses(self):
        return [
            {"id": 10, "shortname": "ECON101", "fullname": "Economics"},
            {"id": 20, "shortname": "PSY110", "fullname": "Psychology"},
        ]

    def _grade_payload(self):
        return {"usergrades": [{"courseid": 10, "gradeitems": [
            {"id": 1, "itemname": "Essay", "gradeformatted": "70.00",
             "percentageformatted": "70.0 %"},
        ]}]}

    def test_shortname_digit_and_numeric_id_are_identical(self):
        client = _FakeClient(
            courses=self._courses(), grade_payload=self._grade_payload(),
        )
        with patch.object(mcp_server, "_get_client", return_value=client):
            by_name = mcp_server.get_grades("ECON101")
            by_id = mcp_server.get_grades(10)
            by_digit = mcp_server.get_grades("10")
        assert by_name == by_id == by_digit
        assert by_name and by_name[0]["item_name"] == "Essay"

    def test_shortname_is_case_insensitive(self):
        client = _FakeClient(
            courses=self._courses(), grade_payload=self._grade_payload(),
        )
        with patch.object(mcp_server, "_get_client", return_value=client):
            assert mcp_server.get_grades("econ101") == mcp_server.get_grades(10)

    def test_unknown_name_returns_course_not_found(self):
        client = _FakeClient(courses=self._courses())
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_grades("NOTACOURSE")
        assert result["error_code"] == "course_not_found"
        assert "NOTACOURSE" in result["error"]
        assert "token" not in str(result).lower()

    def test_ambiguous_prefix_returns_candidate_list(self):
        courses = [
            {"id": 30, "shortname": "CS210_2526", "fullname": "AI 25/26"},
            {"id": 31, "shortname": "CS210_2425", "fullname": "AI 24/25"},
        ]
        with patch.object(mcp_server, "_get_client",
                          return_value=_FakeClient(courses=courses)):
            result = mcp_server.get_grades("CS210")
        assert result["error_code"] == "course_ambiguous"
        assert {c["id"] for c in result["candidates"]} == {30, 31}
        assert all(
            {"id", "shortname", "fullname"} <= set(c)
            for c in result["candidates"]
        )
        assert "ambiguous" in result["error"]

    def test_none_still_means_all_courses(self):
        client = _FakeClient(
            courses=self._courses(), grade_payload=self._grade_payload(),
        )
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.get_grades()
        assert isinstance(result, list)

    def test_resolution_shared_across_tools(self):
        client = _FakeClient(
            courses=self._courses(),
            forums_payload={"forums": [
                {"id": 5, "course": 10, "name": "Announcements"}]},
        )
        with patch.object(mcp_server, "_get_client", return_value=client):
            by_name = mcp_server.get_course_forums("ECON101")
            by_id = mcp_server.get_course_forums(10)
        assert by_name == by_id
        assert by_name and by_name[0]["forum_id"] == 5

    def test_ambiguous_code_is_documented_vocabulary(self):
        assert "course_ambiguous" in mcp_server.ERROR_CODES


# ── get_connection_info: read-only auth/site/user check (MCP) ──────────


class TestGetConnectionInfo:
    """A cheap, read-only "am I connected?" tool: correct compact shape,
    demo flag honoured, no token in the output, and auth/network failures
    surfaced as structured error dicts."""

    def test_demo_shape_and_no_token_word(self, monkeypatch):
        monkeypatch.setenv("WORSAGA_DEMO", "1")
        with patch.object(mcp_server, "_get_client", return_value=_demo()):
            result = mcp_server.get_connection_info()
        assert result["authenticated"] is True
        assert result["demo_mode"] is True
        assert result["config_source"] == "demo"
        assert result["config_path"] is None
        assert result["user_id"] == 7
        assert result["user_display_name"] == "Demo Student"
        assert result["site_url"] == "https://moodle.demo.invalid"
        assert result["worsaga_version"]
        # No token, and no webservice path, in the base site URL.
        assert "token" not in json.dumps(result).lower()
        assert "webservice" not in result["site_url"]

    def test_no_secret_token_leaks_from_live_client(self, monkeypatch):
        monkeypatch.delenv("WORSAGA_DEMO", raising=False)

        class _TokenClient:
            is_demo = False
            base_url = "https://moodle.example.com"
            _token = _LEAK_TOKEN  # secret that must never surface

            def site_info(self):
                return {
                    "sitename": "Example University", "userid": 5,
                    "fullname": "Jane Doe", "username": "jdoe",
                    "siteurl": "https://moodle.example.com",
                }

        with patch.object(mcp_server, "_get_client", return_value=_TokenClient()):
            result = mcp_server.get_connection_info()
        assert _LEAK_TOKEN not in json.dumps(result)
        assert result["authenticated"] is True
        assert result["demo_mode"] is False
        assert result["user_display_name"] == "Jane Doe"
        assert result["config_source"] in {"env", "file", "unset"}

    def test_auth_failure_returns_auth_error_code(self, monkeypatch):
        monkeypatch.delenv("WORSAGA_DEMO", raising=False)
        from worsaga.client import MoodleRequestError

        class _AuthFail:
            base_url = "https://moodle.example.com"

            def site_info(self):
                raise MoodleRequestError(
                    "Moodle API error: Invalid token supplied",
                    errorcode="invalidtoken",
                )

        with patch.object(mcp_server, "_get_client", return_value=_AuthFail()):
            result = mcp_server.get_connection_info()
        assert result["error_code"] == "auth"
        assert _LEAK_TOKEN not in json.dumps(result)

    def test_network_failure_returns_network_error_code(self, monkeypatch):
        monkeypatch.delenv("WORSAGA_DEMO", raising=False)
        import urllib.error

        class _NetFail:
            base_url = "https://moodle.example.com"

            def site_info(self):
                raise urllib.error.URLError("connection timed out")

        with patch.object(mcp_server, "_get_client", return_value=_NetFail()):
            result = mcp_server.get_connection_info()
        assert result["error_code"] == "network"

    def test_missing_config_returns_auth_error_code(self, monkeypatch):
        monkeypatch.delenv("WORSAGA_DEMO", raising=False)

        def _raise():
            raise ValueError("Moodle URL not configured. Run 'worsaga setup'.")

        with patch.object(mcp_server, "_get_client", side_effect=_raise):
            result = mcp_server.get_connection_info()
        assert result["error_code"] == "auth"
        assert "configured" in result["error"]


def test_module_docstring_lists_the_default_profile():
    """The docstring's default-profile list must match the tools that have
    no capability, so the documented surface never drifts from the real one.

    Asserted against the capability map rather than the live registry:
    the registry depends on ``WORSAGA_MCP_CAPABILITIES`` in the
    environment the suite happens to run in, and this invariant does not.
    """
    import re

    gated = {
        name
        for names in mcp_server.MCP_CAPABILITIES.values()
        for name in names
    }
    default_profile = {
        name for name in mcp_server.ALL_TOOLS if name not in gated
    }
    listed = set(re.findall(r"^ {4}- (\w+)$", mcp_server.__doc__ or "", re.M))
    assert listed == default_profile
    assert "get_connection_info" in default_profile
    assert len(mcp_server.ALL_TOOLS) == 26
    assert len(default_profile) == 14


# ── The same server on both lines of the SDK ───────────────────────────


class TestWhatTheSdkIsHanded:
    """The 2.x line hides an error's words and runs tools side by side."""

    @pytest.fixture
    def probe(self, monkeypatch):
        """Register tools on a server of the test's own, and call them."""
        monkeypatch.setattr(mcp_server, "mcp", mcp_server._new_server("probe"))
        monkeypatch.setattr(mcp_server, "ALL_TOOLS", list(mcp_server.ALL_TOOLS))
        return lambda fn: mcp_server.tool()(fn)

    @pytest.mark.parametrize("protocol", ["legacy", MODERN])
    def test_a_failure_says_what_was_wrong(self, probe, protocol):
        """All a client was told on the 2.x line was "Error executing tool"."""
        def without_a_configuration() -> dict:
            raise ValueError("No Moodle configuration found. Run 'worsaga setup'.")

        kept = probe(without_a_configuration)
        answer = call_through_a_client(
            mcp_server, "without_a_configuration", protocol=protocol,
        )
        assert answer.isError
        [said] = answer.content
        assert "Run 'worsaga setup'." in said.text
        # Python that calls the function gets its own exception, as before.
        with pytest.raises(ValueError, match="worsaga setup"):
            kept()

    @pytest.mark.parametrize("protocol", ["legacy", MODERN])
    def test_what_it_says_is_still_cleaned(self, probe, protocol):
        from worsaga.redact import remember_secret

        secret = "0f1e2d3c" * 4
        remember_secret(secret)

        def quoting_the_token() -> dict:
            raise ValueError(f"no reply to ?wstoken={secret}\x1b[31m")

        probe(quoting_the_token)
        answer = call_through_a_client(
            mcp_server, "quoting_the_token", protocol=protocol,
        )
        assert answer.isError
        assert "no reply to" in answer.content[0].text
        assert secret not in str(answer) and "\x1b" not in answer.content[0].text

    def test_no_two_tools_run_at_once(self, probe):
        """The client, the stores and the module's state are shared."""
        import threading
        import time

        import anyio

        running, most = [], []

        def busy() -> dict:
            running.append(threading.get_ident())
            most.append(len(running))
            time.sleep(0.05)
            running.pop()
            return {}

        probe(busy)

        async def _all_at_once():
            async with anyio.create_task_group() as group:
                for _ in range(5):
                    group.start_soon(mcp_server.mcp.call_tool, "busy", {})

        anyio.run(_all_at_once)
        assert most == [1] * 5

    def test_a_call_nobody_waits_for_never_starts(self):
        """One given up on in the queue ran all the same when its turn came,
        and so did every one behind it after the host had gone: a download,
        an index build, a sync. The one under way is finished."""
        import threading

        import anyio

        ran, finished = [], []
        begun, let_go = threading.Event(), threading.Event()

        def slow(number):
            ran.append(number)
            begun.set()
            let_go.wait(20)
            finished.append(number)
            return number

        served = mcp_server._served(slow)

        async def _a_host():
            async with anyio.create_task_group() as calls:
                calls.start_soon(served, 1)
                while not begun.is_set():
                    await anyio.sleep(0.01)
                # Nothing else is held up while it runs.
                with anyio.move_on_after(0.05) as given_up:
                    await served(2)
                assert given_up.cancelled_caught
                calls.start_soon(served, 3)
                calls.start_soon(served, 4)
                await anyio.sleep(0.05)
                assert (ran, finished) == ([1], [])
                # The host goes, with one under way and two waiting.
                let_go.set()
                calls.cancel_scope.cancel()

        anyio.run(_a_host)
        assert (ran, finished) == ([1], [1])

        async def _the_next_one():
            return await served(5)

        assert anyio.run(_the_next_one) == 5

    def test_a_call_cancelled_while_it_runs_costs_nothing_else(self, probe):
        """The host is told at once. The work is finished, and the 1.x line
        then answered a second time, which ended the whole session."""
        import threading

        import anyio

        begun, let_go = threading.Event(), threading.Event()
        ran = []

        def slow(number: int) -> dict:
            ran.append(number)
            begun.set()
            let_go.wait(20)
            return {"number": number}

        probe(slow)

        async def _talk(send, receive):
            def call(number):
                return send(id=number, method="tools/call", params={
                    "name": "slow", "arguments": {"number": number},
                })

            answered = {}

            async def until(number):
                with anyio.fail_after(20):
                    while number not in answered:
                        message = await receive()
                        answered[message.get("id")] = "error" not in message

            await call(1)
            while not begun.is_set():
                await anyio.sleep(0.01)
            await send(method="notifications/cancelled", params={"requestId": 1})
            # Messages are taken in turn: with this answered, that is known.
            await send(id=2, method="ping")
            await until(2)
            let_go.set()
            await call(3)
            await until(3)
            return answered

        answered = send_as_it_is(mcp_server, _talk)
        assert answered[2] and answered[3] and not answered.get(1)
        assert ran == [1, 3]

    def test_a_task_that_is_cancelled_outright_leaves_the_tool_its_turn(self):
        """As ``asyncio`` does it, past every scope: the task is gone while
        its thread works, and the next tool waits for the thread."""
        import asyncio
        import threading

        running, most = [], []
        begun, let_go = threading.Event(), threading.Event()

        def busy():
            running.append(1)
            most.append(len(running))
            begun.set()
            let_go.wait(20)
            running.pop()

        served = mcp_server._served(busy)

        async def _a_host():
            first = asyncio.create_task(served())
            while not begun.is_set():
                await asyncio.sleep(0.01)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            second = asyncio.create_task(served())
            # And one that is given up on meanwhile does not run after all.
            third = asyncio.create_task(served())
            await asyncio.sleep(0.15)
            second.cancel()
            await asyncio.sleep(0.15)
            let_go.set()
            await third

        asyncio.run(_a_host())
        assert most == [1, 1]
        assert not mcp_server._at_work.locked()

    def test_a_call_cancelled_as_it_is_about_to_begin_lets_go(self):
        """Between its turn and its thread. Kept, no tool would run again."""
        import anyio
        from anyio.to_thread import current_default_thread_limiter

        ran, had_its_turn = [], []
        served = mcp_server._served(lambda: ran.append(1))

        async def _a_host():
            # Every thread there may be is taken, so it waits for one.
            threads = current_default_thread_limiter()
            threads.total_tokens = 1
            await threads.acquire_on_behalf_of("somebody else")
            async with anyio.create_task_group() as calls:
                calls.start_soon(served)
                with anyio.move_on_after(20):
                    while not mcp_server._at_work.locked():
                        await anyio.sleep(0.01)
                    had_its_turn.append(1)
                calls.cancel_scope.cancel()

        anyio.run(_a_host)
        assert had_its_turn and not ran
        assert not mcp_server._at_work.locked()
        anyio.run(served)
        assert ran == [1]

    def test_a_session_leaves_pythons_warnings_as_they_were(self, monkeypatch):
        """The 1.x line notes the warnings of each request, and two at once
        do not put them back in order."""
        import warnings

        def run():
            warnings.showwarning = lambda *_: None
            warnings.simplefilter("ignore")

        before = warnings.showwarning, list(warnings.filters)
        monkeypatch.setenv("WORSAGA_DEMO", "1")
        monkeypatch.setattr(mcp_server.mcp, "run", run)
        mcp_server.main()
        assert (warnings.showwarning, list(warnings.filters)) == before

    def test_a_session_waits_for_its_last_tool_before_it_forgets(
        self, monkeypatch,
    ):
        """What a tool logs is cleaned of the session's secrets, so they are
        kept until it is done."""
        import threading

        from worsaga.redact import known_secrets, remember_secret

        secret = "0f1e2d3c" * 4
        kept = []

        def finish():
            kept.append(secret in known_secrets())
            mcp_server._at_work.release()

        def run():
            remember_secret(secret)
            mcp_server._at_work.acquire()
            threading.Timer(0.3, finish).start()

        monkeypatch.setenv("WORSAGA_DEMO", "1")
        monkeypatch.setattr(mcp_server.mcp, "run", run)
        mcp_server.main()
        assert kept == [True] and secret not in known_secrets()

    def test_a_tool_that_outlives_its_session_is_cleaned_up_after(
        self, monkeypatch, caplog,
    ):
        """What it logs stays cleaned for as long as it is at work, and no
        longer. A session begun in the meantime keeps its own secrets."""
        import logging

        from worsaga import redact
        from worsaga.redact import known_secrets, remember_secret

        first, second = "0f1e2d3c" * 4, "4b5a6978" * 4
        held = redact._current_owner.get(), logging.getLogRecordFactory()

        def says(secret):
            with caplog.at_level(logging.INFO):
                logging.getLogger("a.library").info("signed in with %s", secret)
            assert "signed in with" in caplog.text and secret not in caplog.text

        def soon(is_so):
            until = time.monotonic() + 20
            while not is_so():
                assert time.monotonic() < until
                time.sleep(0.01)

        def in_a_session(*steps):
            monkeypatch.setattr(
                mcp_server.mcp, "run", lambda: [step() for step in steps],
            )
            started = time.perf_counter()
            mcp_server.main()
            assert time.perf_counter() - started < 5
            assert redact._current_owner.get() is held[0]

        monkeypatch.setenv("WORSAGA_DEMO", "1")
        monkeypatch.setattr(mcp_server, "_LAST_TOOL_SECONDS", 0.05)
        try:
            in_a_session(
                lambda: remember_secret(first), mcp_server._at_work.acquire,
            )
            assert first in known_secrets()
            says(first)
            # The tool is done while another session is on.
            in_a_session(
                lambda: remember_secret(second), mcp_server._at_work.release,
                lambda: soon(lambda: first not in known_secrets()),
                lambda: says(second),
            )
        finally:
            if mcp_server._at_work.locked():
                mcp_server._at_work.release()
        assert not {first, second} & set(known_secrets())
        assert logging.getLogRecordFactory() is held[1]

    @pytest.mark.parametrize("late", ["to sign in", "signing in"])
    def test_a_tool_that_outlives_its_session_shares_no_client(
        self, monkeypatch, late,
    ):
        """Its own is made with the credentials of its session, and the next
        session's with others. Once a session is over none is made for it: what
        is found by then may be those others."""
        import contextvars
        import threading

        made, begun, let_go = [], threading.Event(), threading.Event()

        def sign_in():
            client = object()
            made.append(client)
            if late == "signing in" and len(made) == 1:
                begun.set()
                let_go.wait(20)
            return client

        got = []

        def work():
            if late == "to sign in":
                begun.set()
                let_go.wait(20)
            for _ in range(2):
                try:
                    got.append(mcp_server._get_client())
                except ValueError as exc:
                    got.append(str(exc))

        tools = []

        def first():
            # A tool's thread is given the context of its session.
            context = contextvars.copy_context()
            tools.append(threading.Thread(target=context.run, args=(work,)))
            tools[0].start()
            assert begun.wait(20)

        def second():
            own = [mcp_server._get_client()]
            let_go.set()
            tools[0].join(20)
            own.append(mcp_server._get_client())
            assert own[0] is own[1] and got[0] == got[1]
            assert own[0] is not got[0]
            assert ("is over" in str(got[0])) == (late == "to sign in")

        monkeypatch.setenv("WORSAGA_DEMO", "1")
        monkeypatch.setattr(mcp_server, "DemoMoodleClient", sign_in)
        before = mcp_server._no_session.client
        for run in (first, second):
            monkeypatch.setattr(mcp_server.mcp, "run", run)
            mcp_server.main()
            assert mcp_server._no_session.client is before
        assert len(made) == (1 if late == "to sign in" else 2)

    def test_a_session_has_its_own_turn(self, monkeypatch):
        """One that is broken off for good leaves its tool in the middle, and
        nobody gives its turn back."""
        import asyncio
        import threading

        ran = []
        begun, let_go = threading.Event(), threading.Event()

        def tool():
            ran.append(1)
            begun.set()
            let_go.wait(20)

        served = mcp_server._served(tool)
        loop = asyncio.new_event_loop()
        left = []

        def broken_off():
            async def _until_it_is_at_work():
                left.append(asyncio.ensure_future(served()))
                while not begun.is_set():
                    await asyncio.sleep(0.01)

            loop.run_until_complete(_until_it_is_at_work())
            let_go.set()
            while mcp_server._at_work.locked():
                time.sleep(0.01)

        def the_next():
            asyncio.run(asyncio.wait_for(served(), 20))

        monkeypatch.setenv("WORSAGA_DEMO", "1")
        try:
            for run in (broken_off, the_next):
                monkeypatch.setattr(mcp_server.mcp, "run", run)
                mcp_server.main()
            assert ran == [1, 1]
        finally:
            loop.run_until_complete(asyncio.wait(left))
            loop.close()

    def test_the_tools_of_a_session_share_one_client(self, monkeypatch):
        """Through the SDK, which runs each in a thread of its own."""
        made = []

        class Client(mcp_server.DemoMoodleClient):
            def __init__(self):
                super().__init__()
                made.append(self)

        def run():
            for _ in range(3):
                assert not call_through_a_client(mcp_server, "list_courses").isError

        monkeypatch.setenv("WORSAGA_DEMO", "1")
        monkeypatch.setattr(mcp_server, "DemoMoodleClient", Client)
        monkeypatch.setattr(mcp_server.mcp, "run", run)
        mcp_server.main()
        assert len(made) == 1

    @pytest.mark.parametrize("protocol", ["legacy", MODERN])
    def test_a_failure_of_the_sdks_own_is_said_and_not_traced(
        self, probe, protocol, caplog,
    ):
        """After the tool is done, making its answer into a reply. The 2.x
        line logged a traceback, which is made of this machine's paths, and
        told the client only the tool's name."""
        class Unsayable:
            def __str__(self):
                raise RuntimeError("there are no words for it")

        def unanswerable() -> dict:
            return {"answer": Unsayable()}

        probe(unanswerable)
        with caplog.at_level(0):
            answer = call_through_a_client(
                mcp_server, "unanswerable", protocol=protocol,
            )
        assert answer.isError
        said = answer.content[0].text
        assert "unanswerable" in said
        assert said.split("unanswerable", 1)[1].strip(" :.")
        assert not [record for record in caplog.records if record.exc_info]
        assert str(Path(mcp_server.__file__).parent) not in caplog.text + said

    def test_only_a_server_that_takes_no_version_is_made_without(
        self, monkeypatch,
    ):
        """Any ``TypeError`` was read as that, and the server made again."""
        made = []

        class Broken:
            def __init__(self, name, version=None):
                made.append(version)
                raise TypeError("something else entirely")

        monkeypatch.setattr(mcp_server, "_SdkServer", Broken)
        monkeypatch.setattr(mcp_server, "RedactingServer", Broken)
        with pytest.raises(TypeError, match="something else"):
            mcp_server._new_server("probe")
        assert made == [mcp_server.__version__]

    def test_a_tool_that_failed_does_not_hold_up_the_next(self, probe):
        def failing() -> dict:
            raise ValueError("no")

        probe(failing)
        for _ in range(2):
            assert call_through_a_client(mcp_server, "failing").isError

    @pytest.mark.skipif(SDK_LINE == 1, reason="the 1.x line has no tracing")
    def test_nothing_traces_what_is_called(self):
        """With a tracer set up in the process, every call would be sent to
        it, its failure included."""
        from mcp.server.mcpserver import MCPServer

        def names(server):
            return {type(each).__name__ for each in server.middleware}

        assert "OpenTelemetryMiddleware" in names(MCPServer("as it comes"))
        assert not any("Telemetry" in name for name in names(mcp_server.mcp))

    @pytest.mark.skipif(SDK_LINE == 1, reason="the 1.x line does not speak it")
    @pytest.mark.parametrize(("name", "arguments"), [
        ("list_courses", {}),
        ("get_week_materials", {"course_id": "ECON101", "week": "3"}),
        ("get_week_materials", {"course_id": "ECON101", "week": "99"}),
        ("get_grade_summary", {}),
        ("get_connection_info", {}),
    ])
    def test_a_newer_host_is_told_what_an_older_one_is(
        self, monkeypatch, name, arguments,
    ):
        from worsaga.demo import DemoMoodleClient

        monkeypatch.setattr(mcp_server, "_get_client", DemoMoodleClient)
        older = call_through_a_client(mcp_server, name, arguments)
        newer = call_through_a_client(
            mcp_server, name, arguments, protocol=MODERN,
        )
        assert [b.text for b in newer.content] == [b.text for b in older.content]
        assert newer.isError is older.isError is False
        assert newer.structuredContent == older.structuredContent
