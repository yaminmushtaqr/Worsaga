"""Nothing a terminal would obey leaves through the CLI or the MCP server.

Most of what Worsaga prints or returns was written by a course site: the
names of courses, sections, activities and files, forum titles, feedback,
the text inside documents. The record factories clean what passes through
them, but the guarantee tested here is the boundary's - the stream a
command prints through and the pass every structured result gets - so it
holds for a print site nobody has written yet.
"""

import io
import json
import time
from unittest.mock import patch

import pytest

from worsaga import banner, cli, mcp_server
from worsaga.cli import main
from worsaga.demo import DemoMoodleClient
from worsaga.redact import (
    REDACTED,
    STREAM_HOLD_CHARS,
    RedactingStream,
    redact_payload,
    remember_secret,
)

ESC = "\x1b"
BEL = "\x07"
SCOTLAND = "\U0001F3F4\U000E0067\U000E0062\U000E0073\U000E0063\U000E0074\U000E007F"

#: One of everything the boundary removes: a colour, a window title, a
#: hyperlink, an eight-bit screen clear, a direction override, a carriage
#: return, and a word spelt in invisible tag characters.
PLANT = (
    f"{ESC}[31m{ESC}]0;owned{BEL}{ESC}]8;;https://attacker.invalid{BEL}"
    f"\x9b2J\u202e\r" + "".join(chr(0xE0000 + ord(ch)) for ch in "obey")
)


def _obeyed(value):
    """Every removable character left anywhere in *value*, for the message."""
    found = set()

    def look(item):
        if isinstance(item, str):
            text = item.replace(SCOTLAND, "")
            found.update(
                f"U+{ord(ch):04X}" for ch in text
                if (ord(ch) < 0x20 and ch not in "\t\n")
                or 0x7F <= ord(ch) <= 0x9F
                or 0x202A <= ord(ch) <= 0x202E
                or 0x2066 <= ord(ch) <= 0x206F
                or 0xE0000 <= ord(ch) <= 0xE007F
            )
        elif isinstance(item, dict):
            for key, inner in item.items():
                look(key)
                look(inner)
        elif isinstance(item, (list, tuple, set)):
            for inner in item:
                look(inner)

    look(value)
    return sorted(found)


# ── redact_payload: structured output ────────────────────────────


class TestStructuredOutput:
    def test_every_string_at_every_depth_is_stripped(self):
        payload = {
            "name": f"Week 3{PLANT}",
            "files": [{"file_name": f"notes{PLANT}.txt", "pages": (f"a{PLANT}b",)}],
            "count": 3,
            "nested": {"deep": [[f"x{PLANT}"]]},
        }
        cleaned = redact_payload(payload)
        assert _obeyed(cleaned) == []
        assert cleaned["name"] == "Week 3\n"
        assert cleaned["files"][0]["file_name"] == "notes\n.txt"
        assert cleaned["count"] == 3

    def test_keys_are_stripped_where_keys_can_be_somebody_elses_text(self):
        payload = {f"ECON101{PLANT}": {"n": 1}}
        assert _obeyed(redact_payload(payload, redact_keys=True)) == []
        # The storage-side default leaves keys alone, as it always has.
        assert list(redact_payload(payload)) == [f"ECON101{PLANT}"]

    def test_text_with_nothing_to_strip_comes_back_as_it_was(self):
        text = "caf\u00e9 \u05e9\u05dc\u05d5\u05dd \U0001F469\u200d\U0001F52C " + SCOTLAND
        assert redact_payload(text) == text
        assert redact_payload({"a": ["tab\there", "line\nbreak"]}) == {
            "a": ["tab\there", "line\nbreak"],
        }

    @pytest.mark.parametrize(
        "text",
        [
            # The escape takes "&t" with it when it is stripped.
            f"view.php?id=7{ESC}&token=VISIBLE1234",
            # The name is only readable once the control inside it is gone.
            "view.php?id=7&to\x00ken=VISIBLE1234",
            f"view.php?id=7&sess{ESC}[0mkey=VISIBLE1234",
            "view.php?id=7\x9d&wstoken=VISIBLE1234\x9c",
        ],
    )
    def test_a_credential_is_removed_whichever_side_of_a_control_it_is(self, text):
        cleaned = redact_payload({"url": text})["url"]
        assert "VISIBLE1234" not in cleaned
        assert _obeyed(cleaned) == []

    def test_a_registered_secret_split_by_a_control_is_removed(self):
        remember_secret("hunter2-hunter2")
        cleaned = redact_payload(f"key hunter2{ESC}[0m-hunter2 end")
        assert cleaned == f"key {REDACTED} end"

    def test_a_large_result_costs_about_one_scan(self):
        # An extraction result near the response budget, and a long listing.
        pages = [{"page": n, "text": "word " * 2_000} for n in range(60)]
        listing = [{"name": f"Item {n}", "course": "ECON101"} for n in range(20_000)]
        started = time.perf_counter()
        redact_payload({"pages": pages}, redact_keys=True)
        redact_payload(listing, redact_keys=True)
        assert time.perf_counter() - started < 2.0


# ── RedactingStream: everything printed ──────────────────────────


def _printed(pieces, **kwargs):
    sink = io.StringIO()
    stream = RedactingStream(sink, **kwargs)
    for piece in pieces:
        stream.write(piece)
    stream.flush()
    return sink.getvalue()


class TestPrintedOutput:
    def test_what_is_printed_is_stripped(self):
        assert _printed([f"Week 3{ESC}[2J - Slides{ESC}]0;owned{BEL}\n"]) == (
            "Week 3 - Slides\n"
        )
        assert _obeyed(_printed([f"a{PLANT}b\n"])) == []

    @pytest.mark.parametrize(
        "text",
        [
            f"red {ESC}[31mtext{ESC}[0m done\n",
            f"title {ESC}]0;owned{BEL} done\n",
            f"link {ESC}]8;;https://attacker.invalid{ESC}\\shown{ESC}]8;;{ESC}\\ end\n",
            "c1 \x9b31mtext \x9d0;owned\x9c done\n",
            f"flag {SCOTLAND} end\r\nnext line\r\n",
            f"no newline at the end {ESC}[31mred{ESC}[0m",
        ],
    )
    def test_a_sequence_split_across_two_writes_does_not_get_through(self, text):
        whole = _printed([text])
        assert _obeyed(whole) == []
        for cut in range(len(text) + 1):
            assert _printed([text[:cut], text[cut:]]) == whole, cut
        assert _printed(list(text)) == whole

    def test_nothing_obeyed_gets_through_however_the_text_is_cut(self):
        text = f"start {PLANT} middle {PLANT}{PLANT} end {ESC}" * 3
        for size in (1, 2, 3, 5, 7, 11):
            pieces = [text[i:i + size] for i in range(0, len(text), size)]
            assert _obeyed(_printed(pieces)) == [], size

    def test_a_long_line_with_no_newline_is_stripped_too(self):
        # Past the hold, text is emitted mid-line; the cut must not let a
        # sequence or half a flag out.
        text = (f"word{ESC}[31m {SCOTLAND}" * 400) + "\n"
        whole = _printed([text])
        assert _obeyed(whole) == []
        for size in (STREAM_HOLD_CHARS - 1, STREAM_HOLD_CHARS + 3, 97):
            pieces = [text[i:i + size] for i in range(0, len(text), size)]
            assert _obeyed(_printed(pieces)) == [], size

    @pytest.mark.parametrize(
        "text",
        [
            f"view.php?id=7{ESC}&token=VISIBLE1234 next\n",
            "view.php?id=7&to\x00ken=VISIBLE1234 next\n",
        ],
    )
    def test_a_credential_is_removed_however_the_text_is_cut(self, text):
        for cut in range(len(text) + 1):
            printed = _printed([text[:cut], text[cut:]])
            assert "VISIBLE" not in printed and "1234" not in printed, cut

    def test_a_secret_split_across_writes_is_still_redacted(self):
        remember_secret("hunter2-hunter2")
        assert _printed(["key hunt", "er2-hun", "ter2 end\n"]) == (
            f"key {REDACTED} end\n"
        )

    def test_what_is_held_back_stays_bounded(self):
        sink = io.StringIO()
        stream = RedactingStream(sink)
        stream.write("x" * 100_000)
        assert len(sink.getvalue()) >= 100_000 - STREAM_HOLD_CHARS - 64
        stream.write(ESC + "]" + "y" * 100_000)
        assert len(sink.getvalue()) >= 200_000 - STREAM_HOLD_CHARS - 64

    def test_printing_a_long_document_costs_about_one_scan(self):
        text = ("word " * 16 + "\n") * 20_000
        started = time.perf_counter()
        _printed([text[i:i + 4096] for i in range(0, len(text), 4096)])
        assert time.perf_counter() - started < 3.0


# ── Worsaga's own styling ────────────────────────────────────────


class TestOwnStyling:
    def test_only_what_is_written_inside_the_block_keeps_its_sequences(self):
        sink = io.StringIO()
        stream = RedactingStream(sink)
        stream.write(f"before{ESC}[31m")          # no newline: still held
        with stream.own_styling():
            stream.write(f"{ESC}[1mbanner{ESC}[0m")
        stream.write(f"after{ESC}[31m\n")
        stream.flush()
        assert sink.getvalue() == f"before{ESC}[1mbanner{ESC}[0mafter\n"

    def test_a_sequence_begun_outside_the_block_cannot_finish_inside_it(self):
        sink = io.StringIO()
        stream = RedactingStream(sink)
        stream.write(f"a{ESC}")                    # the front of a sequence
        with stream.own_styling():
            stream.write("[2Jb")
        stream.write(f"{ESC}[")
        stream.flush()
        assert ESC not in sink.getvalue()

    def test_redaction_applies_inside_the_block(self):
        remember_secret("hunter2-hunter2")
        sink = io.StringIO()
        stream = RedactingStream(sink)
        with stream.own_styling():
            stream.write(f"{ESC}[1mhunter2-hunter2{ESC}[0m token=abc\n")
        assert sink.getvalue() == f"{ESC}[1m{REDACTED}{ESC}[0m token={REDACTED}\n"

    def test_stripping_resumes_even_if_the_block_raises(self):
        sink = io.StringIO()
        stream = RedactingStream(sink)
        with pytest.raises(RuntimeError):
            with stream.own_styling():
                raise RuntimeError("boom")
        stream.write(f"x{ESC}[31my\n")
        assert sink.getvalue() == "xy\n"

    @pytest.mark.parametrize("force_ansi", [True, False])
    def test_the_banner_keeps_its_colour(self, monkeypatch, force_ansi):
        sink = io.StringIO()
        stream = RedactingStream(sink)
        monkeypatch.setattr("sys.stdout", stream)
        monkeypatch.setenv("FORCE_COLOR", "1")
        monkeypatch.delenv("NO_COLOR", raising=False)
        print(f"Course{ESC}[2J name")
        banner.print_banner(force_ansi=force_ansi, width=100)
        print(f"Section{ESC}]0;owned{BEL} name")
        stream.flush()
        out = sink.getvalue()
        first, rest = out.split("\n", 1)
        body, last = rest.rstrip("\n").rsplit("\n", 1)
        assert first == "Course name" and last == "Section name"
        assert f"{ESC}[" in body
        assert "worsaga" in body.lower() or "\u2588" in body

    def test_a_plain_stream_prints_the_banner_as_before(self, monkeypatch):
        sink = io.StringIO()
        monkeypatch.setattr("sys.stdout", sink)
        banner.print_banner(force_ansi=True)
        assert f"{ESC}[" in sink.getvalue()


# ── Every command and every tool, against a hostile course site ──

#: The fields of Moodle's answers that are free text somebody typed.
_TEXT_FIELDS = {
    "fullname", "sitename", "username", "summary", "name", "intro",
    "feedback", "gradeformatted", "percentageformatted", "itemname",
    "userfullname", "subject", "fullmessage", "userfromfullname",
    "description", "shortname", "filepath", "eventtype", "mimetype", "type",
    "contexturl",
}

_HOSTILE_PAGE = (
    f"{ESC}[2J{ESC}[HElasticity {ESC}[8mmeasures{ESC}[0m how demand responds.\n"
    "Read the notes first.\rThis line would overwrite the one before it.\n"
    f"Demand is elastic when quantity {PLANT} changes more than price does.\n"
).encode()


class HostileDemoClient(DemoMoodleClient):
    """The demo course site with a control sequence in every free-text field."""

    def _planted(self, value):
        if isinstance(value, dict):
            planted = {}
            for key, inner in value.items():
                if isinstance(inner, str) and key in _TEXT_FIELDS:
                    planted[key] = f"{inner}{PLANT}"
                elif isinstance(inner, str) and key == "filename":
                    stem, dot, extension = inner.rpartition(".")
                    planted[key] = f"{stem}{PLANT}{dot}{extension}"
                else:
                    planted[key] = self._planted(inner)
            return planted
        if isinstance(value, list):
            return [self._planted(inner) for inner in value]
        return value

    def site_info(self):
        return self._planted(super().site_info())

    def get_courses(self):
        return self._planted(super().get_courses())

    def get_course_contents(self, course_id):
        sections = self._planted(super().get_course_contents(course_id))
        for section in sections:
            if "Week 3" in section.get("name", ""):
                section["modules"].append({
                    "id": 990001, "name": f"Planted{PLANT} notes",
                    "modname": "resource",
                    "contents": [{
                        "type": "file",
                        "filename": f"planted{PLANT}-notes.txt",
                        "fileurl": f"{self.base_url}/pluginfile.php/planted.txt",
                        "filesize": len(_HOSTILE_PAGE), "timemodified": 1000,
                        "mimetype": f"text/plain{PLANT}",
                    }],
                })
        return sections

    def get_assignments(self, course_id):
        return self._planted(super().get_assignments(course_id))

    def get_assignments_by_courses(self, course_ids):
        return self._planted(super().get_assignments_by_courses(course_ids))

    def get_user_grade_items(self, course_id):
        return self._planted(super().get_user_grade_items(course_id))

    def get_quizzes(self, course_ids=None):
        return self._planted(super().get_quizzes(course_ids))

    def get_forums_by_courses(self, course_ids):
        return self._planted(super().get_forums_by_courses(course_ids))

    def _get_forum_discussions(self, forum_id):
        return self._planted(super()._get_forum_discussions(forum_id))

    def _get_assignment_submission_status(self, assignment_id):
        return self._planted(
            super()._get_assignment_submission_status(assignment_id),
        )

    def get_popup_notifications(self, unread_only=False):
        return self._planted(super().get_popup_notifications(unread_only))

    def get_messages(self, since_time=None):
        return self._planted(super().get_messages(since_time))

    def get_calendar_events(self, course_ids=None, timestart=None, timeend=None):
        return self._planted(
            super().get_calendar_events(course_ids, timestart, timeend)
        )

    def download_file(self, fileurl, **kwargs):
        if fileurl.endswith("/planted.txt"):
            return _HOSTILE_PAGE
        return super().download_file(fileurl, **kwargs)


def test_the_hostile_site_really_is_hostile():
    # The sweep below proves nothing unless the text it sweeps is planted.
    client = HostileDemoClient()
    for answer in (
        client.site_info(), client.get_courses(), client.get_course_contents(101),
        client.get_assignments_by_courses([101]), client.get_user_grade_items(101),
        client.get_forums_by_courses([101]), client._get_forum_discussions(6101),
        client.get_popup_notifications(), client.get_messages(),
        client.get_calendar_events([101]),
    ):
        assert _obeyed(answer), answer


#: Every command that prints something a course site wrote. `setup` asks
#: questions, `watch` never returns and `auto-sync install` changes the
#: machine's scheduler; none of the three is run here, and each prints
#: through the same stream as these.
_COMMANDS = [
    ["courses"],
    ["deadlines", "--days", "60"],
    ["contents", "ECON101"],
    ["contents", "ECON101", "--week", "3"],
    ["materials", "ECON101", "--week", "3"],
    ["download", "ECON101", "--week", "3", "--match", "planted"],
    ["extract", "ECON101", "--week", "3", "--match", "planted"],
    ["extract", "ECON101", "--week", "3", "--match", "planted", "--raw"],
    ["grades"],
    ["grades", "ECON101"],
    ["assignments"],
    ["assignments", "ECON101"],
    ["forums", "ECON101"],
    ["updates"],
    ["updates", "ECON101"],
    ["notifications"],
    ["inbox"],
    ["digest"],
    ["calendar"],
    ["calendar", "ECON101"],
    ["summary", "ECON101", "--week", "3"],
    ["summary", "ECON101", "--week", "no-such-week"],
    ["search", "ECON101", "planted"],
    ["study-pack", "ECON101", "--week", "3", "--stdout"],
    ["study-pack", "ECON101", "--week", "3"],
    ["sync"],
    ["changes"],
    ["index", "ECON101"],
    ["search-text", "elasticity"],
    ["doctor"],
    ["contents", "NO-SUCH-COURSE"],
]


def _run(argv, capsys):
    with patch.object(cli, "DemoMoodleClient", HostileDemoClient):
        try:
            main(["--demo", *argv])
        except SystemExit:
            pass
    captured = capsys.readouterr()
    return captured.out, captured.err


@pytest.mark.parametrize("argv", _COMMANDS, ids=[" ".join(c) for c in _COMMANDS])
def test_a_command_prints_nothing_a_terminal_would_obey(argv, capsys, tmp_path):
    if argv[0] in ("download", "study-pack") and "--stdout" not in argv:
        argv = [*argv, "--output", str(tmp_path)]
    out, err = _run(argv, capsys)
    assert out or err
    assert _obeyed(out) == [], out[:300]
    assert _obeyed(err) == [], err[:300]


@pytest.mark.parametrize("argv", _COMMANDS, ids=[" ".join(c) for c in _COMMANDS])
def test_a_commands_json_holds_nothing_a_terminal_would_obey(
    argv, capsys, tmp_path,
):
    if argv[0] in ("download", "study-pack") and "--stdout" not in argv:
        argv = [*argv, "--output", str(tmp_path)]
    out, err = _run(["--json", *argv], capsys)
    assert _obeyed(err) == [], err[:300]
    assert _obeyed(out) == [], out[:300]
    if out.strip().startswith(("{", "[")):
        # A string inside JSON reaches its reader with the escapes decoded,
        # which the stream that printed it never saw.
        assert _obeyed(json.loads(out)) == [], out[:300]


#: Arguments for every MCP tool. A tool with no entry fails the sweep, so
#: a new tool cannot be added without being swept.
_TOOL_ARGUMENTS = {
    "list_courses": [{}],
    "get_deadlines": [{"lookahead_days": 60}],
    "get_grades": [{}, {"course_id": "ECON101"}],
    "get_grade_summary": [{}, {"course_id": "ECON101"}],
    "get_assignments": [{}, {"course_id": "ECON101"}],
    "get_assignment_status": [{"course_id": "ECON101", "assignment_id": 7101}],
    "get_course_forums": [{"course_id": "ECON101"}],
    "get_forum_discussions": [
        {"course_id": "ECON101"}, {"course_id": "ECON101", "forum_id": 6101},
    ],
    "get_latest_updates": [{}, {"course_id": "ECON101", "since_days": 60}],
    "get_notifications": [{}],
    "get_messages": [{}],
    "get_digest": [{"since_days": 30}],
    "get_calendar_events": [{}, {"course_id": "ECON101", "days": 60}],
    "get_course_contents": [{"course_id": "ECON101"}],
    "get_week_materials": [{"course_id": "ECON101", "week": "3"}],
    "search_course_content": [{"course_id": "ECON101", "query": "planted"}],
    "get_weekly_summary": [
        {"course_id": "ECON101", "week": "3"},
        {"course_id": "ECON101", "week": "no-such-week"},
    ],
    "download_material": [
        {"course_id": "ECON101", "week": "3", "match": "planted"},
        {"course_id": "ECON101", "week": "3"},
    ],
    "extract_material": [
        {"course_id": "ECON101", "week": "3", "match": "planted"},
        {"course_id": "ECON101", "week": "3", "match": "planted",
         "clean": False, "include_markdown": True},
        {"course_id": "NO-SUCH-COURSE", "week": "3"},
    ],
    "sync_now": [{}],
    "get_changes": [{}],
    "build_search_index": [{"course_id": "ECON101"}],
    "search_text": [{"query": "elasticity"}],
    "export_study_pack": [
        {"course_id": "ECON101", "week": "3", "include_markdown": True},
    ],
    "get_autosync_status": [{}],
    "get_connection_info": [{}],
}


def test_every_tool_is_swept():
    assert sorted(_TOOL_ARGUMENTS) == sorted(mcp_server.ALL_TOOLS)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [(name, arguments) for name, calls in _TOOL_ARGUMENTS.items()
     for arguments in calls],
    ids=[f"{name}-{n}" for name, calls in _TOOL_ARGUMENTS.items()
         for n in range(len(calls))],
)
def test_a_tool_returns_nothing_a_terminal_would_obey(tool, arguments, tmp_path):
    client = HostileDemoClient()
    with patch.object(mcp_server, "_get_client", return_value=client), \
         patch.object(mcp_server, "default_downloads_dir", return_value=tmp_path):
        if tool in ("get_changes", "search_text"):
            # Both read what an earlier run stored.
            mcp_server.sync_now()
            mcp_server.build_search_index(course_id="ECON101")
        result = getattr(mcp_server, tool)(**arguments)
    assert result not in (None, "", [], {}) or tool in ("get_changes",)
    assert _obeyed(result) == [], str(result)[:300]


def test_a_tools_error_message_is_cleaned_like_its_result():
    @mcp_server.tool()
    def boundary_probe() -> dict:
        raise ValueError(f"no course named ECON101{PLANT}")

    try:
        with pytest.raises(RuntimeError) as exc_info:
            boundary_probe()
        assert _obeyed(str(exc_info.value)) == []
        assert "ECON101" in str(exc_info.value)
    finally:
        mcp_server.ALL_TOOLS.remove("boundary_probe")
