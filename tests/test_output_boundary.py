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
    cut_to_leave,
    redact_payload,
    remember_secret,
)

from mcp_client import MODERN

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


# ── A structured document is printed as it was rendered ──────────


class _AwkwardNamesClient(DemoMoodleClient):
    """Course names whose credential parameter sits next to a JSON escape."""

    def get_courses(self):
        courses = super().get_courses()
        courses[0]["fullname"] = 'x?to\x00ken=hello" end'
        courses[1]["fullname"] = "a?token=x\nrest of the name"
        return courses


class TestStructuredDocuments:
    def test_a_document_written_as_structured_output_is_left_as_it_was(self):
        document = json.dumps(
            {"a": f"token={REDACTED}\nrest", "b": f'x?token={REDACTED}" end'},
            indent=2,
        )
        sink = io.StringIO()
        stream = RedactingStream(sink)
        with stream.structured_output():
            stream.write(document)
            stream.write("\n")
        stream.flush()
        assert sink.getvalue() == document + "\n"
        assert json.loads(sink.getvalue())["a"] == f"token={REDACTED}\nrest"

    def test_a_registered_secret_is_still_replaced_inside_one(self):
        remember_secret(TOKEN_LIKE)
        sink = io.StringIO()
        stream = RedactingStream(sink)
        with stream.structured_output():
            stream.write(json.dumps({"name": f"notes {TOKEN_LIKE}"}))
        stream.flush()
        assert json.loads(sink.getvalue()) == {"name": f"notes {REDACTED}"}

    def test_what_is_written_either_side_of_one_gets_every_rule(self):
        sink = io.StringIO()
        stream = RedactingStream(sink)
        stream.write(f"before token=abc {ESC}[2J")
        with stream.structured_output():
            stream.write('{"a": "b"}\n')
        stream.write(f"after token=def {ESC}]0;owned{BEL}\n")
        stream.flush()
        assert sink.getvalue() == (
            f"before token={REDACTED} "
            '{"a": "b"}\n'
            f"after token={REDACTED} \n"
        )

    def test_json_from_a_command_parses_and_keeps_the_text_after_a_value(
        self, capsys,
    ):
        with patch.object(cli, "DemoMoodleClient", _AwkwardNamesClient):
            main(["--demo", "--json", "courses"])
        names = [course["fullname"] for course in json.loads(capsys.readouterr().out)]
        assert names[:2] == [
            f'x?token={REDACTED}" end',
            f"a?token={REDACTED} rest of the name",
        ]

    @pytest.mark.parametrize(
        "argv", [["courses", "--raw"], ["contents", "ECON101", "--raw"]],
    )
    def test_a_key_the_site_chose_is_cleaned_like_a_value(self, argv, capsys):
        # A raw listing is Moodle's own reply, so its keys are the site's
        # text as much as its values are.
        key = f"week{ESC}[2J\u202e"

        class KeyedClient(DemoMoodleClient):
            def get_courses(self):
                return [{**course, key: 1} for course in super().get_courses()]

            def get_course_contents(self, course_id):
                return [
                    {**section, key: 1}
                    for section in super().get_course_contents(course_id)
                ]

        with patch.object(cli, "DemoMoodleClient", KeyedClient):
            main(["--demo", "--json", *argv])
        listing = json.loads(capsys.readouterr().out)
        assert "week" in listing[0]
        assert _obeyed(listing) == [], listing[0]

    def test_yaml_from_a_command_parses_and_keeps_the_text_after_a_value(
        self, capsys,
    ):
        yaml = pytest.importorskip("yaml")
        with patch.object(cli, "DemoMoodleClient", _AwkwardNamesClient):
            main(["--demo", "--yaml", "courses"])
        names = [
            course["fullname"]
            for course in yaml.safe_load(capsys.readouterr().out)
        ]
        assert names[:2] == [
            f'x?token={REDACTED}" end',
            f"a?token={REDACTED} rest of the name",
        ]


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

    @pytest.mark.parametrize("block", ["own_styling", "structured_output"])
    def test_every_rule_resumes_even_if_the_last_write_of_the_block_fails(
        self, block,
    ):
        # What the block wrote with no line break after it is held, and
        # pushed out on the way out: a reader that has gone away makes
        # that write fail, and something that carries on writing to the
        # stream afterwards must not be writing in the block's mode.
        class Unplugged(io.StringIO):
            unplugged = False

            def write(self, text):
                if self.unplugged:
                    raise BrokenPipeError("the reader went away")
                return super().write(text)

        sink = Unplugged()
        stream = RedactingStream(sink)
        with pytest.raises(BrokenPipeError):
            with getattr(stream, block)():
                stream.write("no line break yet")
                sink.unplugged = True
        sink.unplugged = False
        stream.write(f"after token=abc {ESC}[31mx\n")
        stream.flush()
        assert sink.getvalue() == f"after token={REDACTED} x\n"

    @pytest.mark.parametrize("force_ansi", [True, False])
    def test_the_banner_keeps_its_colour(self, monkeypatch, force_ansi):
        sink = io.StringIO()
        stream = RedactingStream(sink)
        monkeypatch.setattr("sys.stdout", stream)
        monkeypatch.setenv("FORCE_COLOR", "1")
        monkeypatch.delenv("NO_COLOR", raising=False)
        # Rich writes no colour to a terminal that says it has none, even
        # with FORCE_COLOR, so the test brings its own.
        monkeypatch.setenv("TERM", "xterm-256color")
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
    """The demo course site with a control sequence in every free-text field.

    Not in a field that says what kind of thing an entry is: a file entry
    whose ``type`` is no longer "file" is not a file at all, and every
    file of the week dropped out of what the sweep reached.
    """

    def _planted(self, value):
        if isinstance(value, dict):
            planted = {}
            for key, inner in value.items():
                if key == "type" and "fileurl" in value:
                    planted[key] = inner
                elif isinstance(inner, str) and key in _TEXT_FIELDS:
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


def test_the_hostile_site_still_offers_its_files():
    # ... and every file of the week is still a file to discover, so the
    # commands that read files read the planted names, not only the one
    # file planted on its own.
    from worsaga.materials import get_section_materials
    from worsaga.sections import find_best_section, get_downloadable_files

    hostile, plain = HostileDemoClient(), DemoMoodleClient()
    for client in (hostile, plain):
        client.sections = client.get_course_contents(101)
    found = {
        name: len(get_section_materials(client.sections, 101, "3"))
        for name, client in (("hostile", hostile), ("plain", plain))
    }
    assert found["hostile"] == found["plain"] + 1
    section, _kind, _name = find_best_section(hostile.sections, 3)
    assert len(get_downloadable_files(section["modules"], max_files=None)) > 1


#: Every command that prints something a course site wrote. `setup` asks
#: questions and `auto-sync install` changes the machine's scheduler;
#: neither is run here, and each prints through the same stream as these.
#: `watch` runs one cycle, which on a fresh store is a baseline; the
#: changes a later cycle prints are swept below.
_COMMANDS = [
    ["courses"],
    ["courses", "--raw"],
    ["deadlines", "--days", "60"],
    ["contents", "ECON101"],
    ["contents", "ECON101", "--raw"],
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
    ["forum", "latest", "ECON101"],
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
    ["watch", "--cycles", "1", "--no-notify"],
    ["index", "ECON101"],
    ["search-text", "elasticity"],
    ["doctor"],
    ["contents", "NO-SUCH-COURSE"],
]


#: The commands above that are meant to fail, and the error code their
#: JSON carries. Every other one has to succeed.
_FAILING_COMMANDS = {
    ("summary", "ECON101", "--week", "no-such-week"): "week_not_found",
    ("contents", "NO-SUCH-COURSE"): "course_not_found",
}


def _run(argv, capsys, client_class=None):
    """Run a command against the hostile site; return its output and exit."""
    code = 0
    with patch.object(cli, "DemoMoodleClient", client_class or HostileDemoClient):
        try:
            main(["--demo", *argv])
        except SystemExit as exc:
            code = exc.code
    captured = capsys.readouterr()
    return captured.out, captured.err, code


def _with_output(argv, tmp_path):
    if argv[0] in ("download", "study-pack") and "--stdout" not in argv:
        return [*argv, "--output", str(tmp_path)]
    return argv


@pytest.mark.parametrize("argv", _COMMANDS, ids=[" ".join(c) for c in _COMMANDS])
def test_a_command_prints_nothing_a_terminal_would_obey(argv, capsys, tmp_path):
    out, err, code = _run(_with_output(argv, tmp_path), capsys)
    failing = tuple(argv) in _FAILING_COMMANDS
    assert code == (1 if failing else 0), (code, err[-300:])
    assert out or err
    assert _obeyed(out) == [], out[:300]
    assert _obeyed(err) == [], err[:300]


@pytest.mark.parametrize("argv", _COMMANDS, ids=[" ".join(c) for c in _COMMANDS])
def test_a_commands_json_holds_nothing_a_terminal_would_obey(
    argv, capsys, tmp_path,
):
    out, err, code = _run(["--json", *_with_output(argv, tmp_path)], capsys)
    expected_error = _FAILING_COMMANDS.get(tuple(argv))
    assert code == (1 if expected_error else 0), (code, err[-300:])
    assert _obeyed(err) == [], err[:300]
    assert _obeyed(out) == [], out[:300]
    # Every one of them prints one JSON document, and it has to parse: a
    # string inside JSON reaches its reader with the escapes decoded,
    # which the stream that printed it never saw.
    document = json.loads(out)
    assert _obeyed(document) == [], out[:300]
    if expected_error:
        assert document["error_code"] == expected_error
    else:
        assert not (isinstance(document, dict) and "error" in document), out[:300]


class _EditedHostileDemoClient(HostileDemoClient):
    """The same hostile site a little later: renamed, regraded, added to."""

    def get_user_grade_items(self, course_id):
        payload = super().get_user_grade_items(course_id)
        for usergrade in payload.get("usergrades", []):
            for item in usergrade.get("gradeitems", []):
                item["gradeformatted"] = f"99.00{PLANT}"
        return payload

    def _get_forum_discussions(self, forum_id):
        discussions = super()._get_forum_discussions(forum_id)
        for discussion in discussions.get("discussions", []):
            discussion["name"] = f"Edited {discussion.get('name', '')}{PLANT}"
            discussion["timemodified"] = int(discussion.get("timemodified") or 0) + 60
        return discussions


@pytest.mark.parametrize("structured", [[], ["--json"]])
def test_the_changes_two_syncs_record_print_nothing_obeyed(
    structured, capsys, tmp_path,
):
    # One sync is a baseline and records nothing to replay; the second,
    # against the edited site, records the changes `changes` prints.
    assert _run(["sync"], capsys)[2] == 0
    assert _run(["sync"], capsys, _EditedHostileDemoClient)[2] == 0
    out, err, code = _run([*structured, "changes"], capsys)
    assert code == 0
    assert "Edited" in out
    assert _obeyed(out) == [] and _obeyed(err) == [], out[:300]
    if structured:
        document = json.loads(out)
        assert document["changes"] if isinstance(document, dict) else document
        assert _obeyed(document) == []


#: Text with a credential parameter next to what JSON escapes, followed
#: by everything the boundary removes.
_BESIDE_AN_ESCAPE = 'note?token=x" end'


class _RenamedHostileDemoClient(_EditedHostileDemoClient):
    """The edited site with every grade item renamed to that text."""

    def get_user_grade_items(self, course_id):
        payload = super().get_user_grade_items(course_id)
        for usergrade in payload.get("usergrades", []):
            for item in usergrade.get("gradeitems", []):
                item["itemname"] = f"Quiz {_BESIDE_AN_ESCAPE}{PLANT}"
        return payload


def _watch_once(mode, capsys, client_class):
    argv = [*([mode] if mode else []), "watch", "--cycles", "1", "--no-notify"]
    return _run(argv, capsys, client_class)


def _watched_cycles(mode, out):
    """The cycles a structured watch printed, read strictly.

    One JSON object per line, every line one, or one YAML document per
    cycle, each opened by its separator.
    """
    if mode == "--json":
        assert out.endswith("\n"), out[-300:]
        return [json.loads(line) for line in out.splitlines()]
    yaml = pytest.importorskip("yaml")
    assert out.startswith("---\n"), out[:300]
    return list(yaml.safe_load_all(out))


@pytest.mark.parametrize("mode", ["", "--json", "--yaml"])
def test_the_changes_a_watch_cycle_prints_are_clean_and_parse(mode, capsys):
    # One sync is the baseline; the watch cycle after it, against the
    # renamed site, finds the changes and prints them as it goes.
    assert _run(["sync"], capsys)[2] == 0
    out, err, code = _watch_once(mode, capsys, _RenamedHostileDemoClient)
    assert code == 0, err[-300:]
    assert _obeyed(out) == [] and _obeyed(err) == [], out[:300]
    struck = f'Quiz note?token={REDACTED}" end'
    if not mode:
        assert struck in out
        return
    cycles = _watched_cycles(mode, out)
    assert [cycle["cycle"] for cycle in cycles] == [1]
    assert _obeyed(cycles) == []
    titles = {change["title"] for change in cycles[0]["changes"]}
    assert struck in titles, sorted(titles)


@pytest.mark.parametrize("mode", ["", "--json", "--yaml"])
def test_a_failed_watch_cycle_prints_its_error_clean(mode, capsys):
    # A cycle that raised carries the exception's own words, which no
    # store has cleaned on the way.
    failure = RuntimeError(f"the site said {_BESIDE_AN_ESCAPE}{PLANT}")
    with patch("worsaga.watch.run_sync", side_effect=failure):
        out, err, code = _watch_once(mode, capsys, HostileDemoClient)
    assert code == 1, err[-300:]
    assert _obeyed(out) == [] and _obeyed(err) == [], (out[:300], err[-300:])
    struck = f'the site said note?token={REDACTED}" end'
    if not mode:
        assert struck in err
        return
    cycles = _watched_cycles(mode, out)
    assert [(cycle["cycle"], cycle["ok"]) for cycle in cycles] == [(1, False)]
    assert _obeyed(cycles) == []
    assert cycles[0]["error"].startswith(struck), cycles[0]["error"]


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
            # Both read what an earlier run stored, and a change is only
            # recorded by a second sync that finds something different.
            assert "error" not in mcp_server.sync_now()
            with patch.object(
                mcp_server, "_get_client", return_value=_EditedHostileDemoClient(),
            ):
                assert "error" not in mcp_server.sync_now()
            mcp_server.build_search_index(course_id="ECON101")
        result = getattr(mcp_server, tool)(**arguments)
    _assert_the_expected_shape(tool, _TOOL_ARGUMENTS[tool].index(arguments), result)
    assert _obeyed(result) == [], str(result)[:300]


#: The calls above that are meant to fail, and how: an error code, or a
#: selection error, which carries the candidates instead of a code.
_FAILING_CALLS = {
    ("get_weekly_summary", 1): "week_not_found",
    ("download_material", 1): "candidates",
    ("extract_material", 2): "course_not_found",
}


def _assert_the_expected_shape(tool, number, result):
    assert result not in (None, "", [], {})
    expected = _FAILING_CALLS.get((tool, number))
    if expected == "candidates":
        assert "error" in result and result["candidates"], result
    elif expected:
        assert result.get("error_code") == expected, result
    elif isinstance(result, dict):
        assert "error" not in result, str(result)[:300]
    elif isinstance(result, list):
        assert not any(
            isinstance(item, dict) and "error" in item for item in result
        ), str(result)[:300]
    if tool == "get_changes":
        # The regrading the second sync found (forum changes are withheld
        # from a server without the forums capability).
        assert any("99.00" in str(change) for change in result)


def test_a_tools_error_message_is_cleaned_like_its_result(monkeypatch):
    # On a server of its own: left on the module's, the probe is a tool too
    # many for every test after this one that counts them.
    monkeypatch.setattr(mcp_server, "mcp", mcp_server._new_server("probe"))
    monkeypatch.setattr(mcp_server, "ALL_TOOLS", list(mcp_server.ALL_TOOLS))

    @mcp_server.tool()
    def boundary_probe() -> dict:
        raise ValueError(f"no course named ECON101{PLANT}")

    with pytest.raises(RuntimeError) as exc_info:
        boundary_probe()
    assert _obeyed(str(exc_info.value)) == []
    assert "ECON101" in str(exc_info.value)


#: Tool names no tool has, which a call quotes back before any tool runs:
#: one with only something to strip, one with a credential as well.
_UNKNOWN_TOOLS = [f"no_such_tool{PLANT}", f"no_such_tool?token=x{PLANT}"]


@pytest.mark.parametrize("name", _UNKNOWN_TOOLS, ids=["controls", "and a token"])
def test_a_failure_before_any_tool_runs_is_cleaned_like_its_result(name):
    import asyncio

    with pytest.raises(Exception) as exc_info:
        asyncio.run(mcp_server.mcp.call_tool(name, {}))
    message = str(exc_info.value)
    assert "no_such_tool" in message
    assert _obeyed(message) == [], message
    assert "token=x" not in message


@pytest.mark.parametrize("name", _UNKNOWN_TOOLS, ids=["controls", "and a token"])
@pytest.mark.parametrize("protocol", ["legacy", MODERN])
def test_a_host_is_answered_the_same_way(name, protocol):
    from mcp_client import call_through_a_client

    result = call_through_a_client(mcp_server, name, protocol=protocol)
    assert result.isError
    text = " ".join(getattr(part, "text", "") for part in result.content)
    assert "no_such_tool" in text
    assert _obeyed(text) == [], text
    assert "token=x" not in text


# ── A cut never shows part of a secret ───────────────────────────

#: Shaped like a Moodle token: 32 lower-case hex characters. Assembled
#: from pieces so that no tracked file holds such a run.
TOKEN_LIKE = "0f1e2d3c" + "4b5a6978" + "8796a5b4" + "c3d2e1f0"


def _longest_piece(text, secret=TOKEN_LIKE):
    """The longest run of *secret*'s characters, in order, found in *text*."""
    longest = 0
    for start in range(len(secret)):
        for end in range(len(secret), start + longest, -1):
            if secret[start:end] in text:
                longest = end - start
                break
    return longest


class SecretNamedDemoClient(DemoMoodleClient):
    """The demo site with a file named after the configured token.

    A course site cannot know the token, so this is the accident rather
    than the attack: a file saved under a name that happens to be one, or
    pasted into a name. Either way the name is printed in a column too
    narrow for it.
    """

    #: Long enough to be halved by the extraction response cap, with the
    #: token straddling where the last halving falls (see the test).
    PAGE = "\u00e9" * 12_473 + TOKEN_LIKE + "\u00e9" * (100_000 - 12_505)

    def get_course_contents(self, course_id):
        sections = super().get_course_contents(course_id)
        for section in sections:
            if "Week 3" in section.get("name", ""):
                section["modules"].append({
                    "id": 990002, "name": "Elasticity handout",
                    "modname": "resource",
                    "contents": [{
                        "type": "file", "filename": f"{TOKEN_LIKE}.txt",
                        "fileurl": f"{self.base_url}/pluginfile.php/named.txt",
                        "filesize": len(self.PAGE), "timemodified": 1000,
                        "mimetype": "text/plain",
                    }],
                })
        return sections

    def download_file(self, fileurl, **kwargs):
        if fileurl.endswith("/named.txt"):
            return self.PAGE.encode()
        return super().download_file(fileurl, **kwargs)


class TestASecretIsRedactedBeforeItIsCut:
    def test_the_materials_table_does_not_print_most_of_the_token(
        self, monkeypatch, capsys,
    ):
        # The file column is 30 wide. Cut first, the name kept 27 of the
        # token's 32 characters and the stream, which recognises a secret
        # only whole, printed them.
        monkeypatch.setenv("WORSAGA_TOKEN", TOKEN_LIKE)
        with patch.object(cli, "DemoMoodleClient", SecretNamedDemoClient):
            main(["--demo", "materials", "ECON101", "--week", "3"])
        out = capsys.readouterr().out
        assert f"{REDACTED}.txt" in out
        assert _longest_piece(out) < 6, out

    def test_the_extraction_response_cap_does_not_keep_part_of_the_token(self):
        # Each "\u00e9" is six characters of JSON, so the cap halves the page
        # 100,000 -> 50,000 -> 25,000 -> 12,500 characters, and the last
        # cut falls 27 characters into the token.
        remember_secret(TOKEN_LIKE)
        client = SecretNamedDemoClient()
        with patch.object(mcp_server, "_get_client", return_value=client):
            result = mcp_server.extract_material(
                "ECON101", "3", match="handout", clean=False,
            )
        assert "error" not in result, result
        assert any("truncated" in warning for warning in result["warnings"])
        assert _longest_piece(json.dumps(result)) < 6

    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [(name, arguments) for name, calls in _TOOL_ARGUMENTS.items()
         for arguments in calls],
        ids=[f"{name}-{n}" for name, calls in _TOOL_ARGUMENTS.items()
             for n in range(len(calls))],
    )
    def test_no_tool_returns_part_of_the_token(self, tool, arguments, tmp_path):
        remember_secret(TOKEN_LIKE)
        # The file named after the token is in the module "Elasticity
        # handout"; a selector meant for the hostile site's planted file
        # would select nothing here, and the call would sweep an error.
        arguments = {
            key: "handout" if value == "planted" else value
            for key, value in arguments.items()
        }
        client = SecretNamedDemoClient()
        with patch.object(mcp_server, "_get_client", return_value=client), \
             patch.object(mcp_server, "default_downloads_dir", return_value=tmp_path):
            if tool in ("get_changes", "search_text"):
                mcp_server.sync_now()
                mcp_server.build_search_index(course_id="ECON101")
            result = getattr(mcp_server, tool)(**arguments)
        if tool in ("download_material", "extract_material") and "match" in arguments:
            assert "error" not in result, result
        assert _longest_piece(json.dumps(result, default=str)) < 6


# ── What leaves after the streams are restored ───────────────────


class TestEndings:
    """An exit, an interrupt or a failed drain is printed by the interpreter.

    By then the original streams are back, so the text each carries has
    to be cleaned before it leaves, not on its way through a wrapper.
    """

    def test_an_exit_message_is_cleaned(self, monkeypatch):
        def _exit(argv):
            raise SystemExit(f"failed{ESC}[2J{ESC}]0;owned{BEL}\u202e token=abc")

        monkeypatch.setattr(cli, "_main", _exit)
        with pytest.raises(SystemExit) as excinfo:
            main(["courses"])
        message = str(excinfo.value.code)
        assert message.startswith("failed")
        assert "abc" not in message
        assert _obeyed(message) == [], repr(message)

    def test_an_interrupt_message_is_cleaned(self, monkeypatch):
        def _interrupt():
            raise KeyboardInterrupt(f"stopped{ESC}[2J\u202e here")

        monkeypatch.setattr(cli, "_build_parser", _interrupt)
        with pytest.raises(KeyboardInterrupt) as excinfo:
            main(["courses"])
        assert str(excinfo.value) == "stopped here"

    def test_a_drain_failure_is_described_cleanly(self):
        message = cli._redacted_drain_message(
            OSError(f"write failed{ESC}]0;owned{BEL}\u202e token=abc"),
        )
        assert "write failed" in message and "abc" not in message
        assert _obeyed(message) == [], repr(message)


def test_the_binary_facade_redacts_and_otherwise_passes_bytes_as_written():
    # Documented, not overlooked: what is written through .buffer need not
    # be text at all, and nothing Worsaga prints goes that way, so it is
    # redacted and otherwise left exactly as written.
    remember_secret(TOKEN_LIKE)
    raw = io.BytesIO()

    class _Text:
        buffer = raw

        def flush(self):
            pass

    stream = RedactingStream(_Text())
    stream.buffer.write(f"a{ESC}[".encode())
    stream.buffer.write(f"31m {TOKEN_LIKE}\n".encode())
    stream.buffer.flush()
    assert raw.getvalue() == f"a{ESC}[31m {REDACTED}\n".encode()


# ── Log records, through handlers bound before the boundary was ──


class _FailingAssignmentsClient(DemoMoodleClient):
    """The demo site, with an assignment fetch that fails in its own words."""

    def get_assignments_by_courses(self, course_ids):
        raise RuntimeError(f"server{ESC}[2J\u202eDetail token=abc")


@pytest.fixture
def _root_handler():
    """Attach a handler to the root logger and take it off again."""
    import logging

    attached = []

    def attach(handler):
        logging.getLogger().addHandler(handler)
        attached.append(handler)
        return handler

    yield attach
    for handler in attached:
        logging.getLogger().removeHandler(handler)


class TestLogRecords:
    def test_a_handler_holding_the_original_stderr_gets_nothing_obeyed(
        self, _root_handler, capsys,
    ):
        import logging

        sink = io.StringIO()
        # Bound before main() wraps the streams, so the wrapper never sees
        # what it writes: only the filter on the record stands between.
        _root_handler(logging.StreamHandler(sink))
        with patch.object(cli, "DemoMoodleClient", _FailingAssignmentsClient):
            main(["--demo", "deadlines", "--days", "60"])
        capsys.readouterr()
        logged = sink.getvalue()
        assert "assignment fetch failed" in logged
        assert "serverDetail" in logged
        assert "abc" not in logged
        assert _obeyed(logged) == [], logged

    def test_a_rich_handler_bound_before_the_server_gets_nothing_obeyed(
        self, _root_handler,
    ):
        import logging

        from rich.console import Console
        from rich.logging import RichHandler

        from worsaga.redact import install_log_redaction, remove_log_redaction

        sink = io.StringIO()
        # Configured the way FastMCP configures its own, rich tracebacks
        # included: those are drawn from the exception itself.
        _root_handler(RichHandler(
            console=Console(file=sink, width=400, force_terminal=False),
            show_time=False, show_path=False, rich_tracebacks=True,
        ))
        install_log_redaction()
        try:
            with patch.object(
                mcp_server, "_get_client", return_value=_FailingAssignmentsClient(),
            ):
                mcp_server.get_deadlines(lookahead_days=60)
            try:
                raise RuntimeError(f"raised{ESC}]0;owned{BEL}Detail token=abc")
            except RuntimeError:
                logging.getLogger("worsaga.probe").warning("failed", exc_info=True)
        finally:
            remove_log_redaction()
        logged = sink.getvalue()
        assert "serverDetail" in logged
        assert "raisedDetail" in logged
        assert "abc" not in logged
        assert _obeyed(logged) == [], logged

    def test_a_traceback_and_stack_are_cleaned_as_well(self):
        import logging

        from worsaga.redact import RedactingLogFilter

        try:
            raise RuntimeError(f"failed{ESC}]0;owned{BEL} token=abc")
        except RuntimeError:
            record = logging.LogRecord(
                "worsaga", logging.WARNING, __file__, 1,
                "fetch failed: %s", (f"x{ESC}[2Jy",), exc_info=True,
            )
            import sys

            record.exc_info = sys.exc_info()
        record.stack_info = f"Stack (most recent call last):\n  a{ESC}[31mb"
        assert RedactingLogFilter().filter(record)
        formatted = logging.Formatter().format(record)
        assert "fetch failed: xy" in formatted
        assert "failed token=***" in formatted
        assert "ab" in formatted
        assert _obeyed(formatted) == [], formatted


class EscapedSecretDemoClient(DemoMoodleClient):
    """The demo site with a file whose text puts an escape before the token.

    ``ESC`` followed by a hexadecimal digit is a complete escape sequence,
    so stripping before redacting took the token's first character and
    left thirty-one that nothing recognised any more.
    """

    PAGE = (
        "Elasticity measures how strongly demand responds to price.\n"
        f"Copied with the link to the file: \x1b{TOKEN_LIKE} and more.\n"
        "Demand is elastic when quantity changes more than price does.\n"
    )

    def get_course_contents(self, course_id):
        sections = super().get_course_contents(course_id)
        for section in sections:
            if "Week 3" in section.get("name", ""):
                section["modules"].append({
                    "id": 990003, "name": "Escaped handout",
                    "modname": "resource",
                    "contents": [{
                        "type": "file", "filename": "escaped-handout.txt",
                        "fileurl": f"{self.base_url}/pluginfile.php/escaped.txt",
                        "filesize": len(self.PAGE), "timemodified": 1000,
                        "mimetype": "text/plain",
                    }],
                })
        return sections

    def download_file(self, fileurl, **kwargs):
        if fileurl.endswith("/escaped.txt"):
            return self.PAGE.encode()
        return super().download_file(fileurl, **kwargs)


class TestExtractedTextIsRedactedBeforeItIsStripped:
    @pytest.mark.parametrize("structured", [[], ["--json"]])
    @pytest.mark.parametrize(
        "argv",
        [
            ["extract", "ECON101", "--week", "3", "--match", "escaped"],
            ["extract", "ECON101", "--week", "3", "--match", "escaped", "--raw"],
            ["summary", "ECON101", "--week", "3"],
            ["study-pack", "ECON101", "--week", "3", "--stdout"],
        ],
    )
    def test_no_command_prints_most_of_the_token(self, argv, structured, capsys):
        remember_secret(TOKEN_LIKE)
        with patch.object(cli, "DemoMoodleClient", EscapedSecretDemoClient):
            main(["--demo", *structured, *argv])
        captured = capsys.readouterr()
        assert "Elasticity" in captured.out or "elastic" in captured.out
        assert _longest_piece(captured.out + captured.err) < 6

    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            ("extract_material", {"match": "escaped", "clean": False}),
            ("extract_material", {"match": "escaped"}),
            ("get_weekly_summary", {}),
            ("export_study_pack", {"include_markdown": True}),
        ],
    )
    def test_no_tool_returns_most_of_the_token(self, tool, arguments, tmp_path):
        remember_secret(TOKEN_LIKE)
        client = EscapedSecretDemoClient()
        with patch.object(mcp_server, "_get_client", return_value=client), \
             patch.object(mcp_server, "default_downloads_dir", return_value=tmp_path):
            result = getattr(mcp_server, tool)("ECON101", "3", **arguments)
        assert "error" not in result, result
        assert _longest_piece(json.dumps(result)) < 6


class TestCutToLeave:
    def test_a_secret_is_redacted_before_the_cut(self):
        text = f"Lecture {TOKEN_LIKE} slides"
        for limit in range(1, len(text) + 1):
            cut = cut_to_leave(text, limit, secrets=[TOKEN_LIKE])
            assert len(cut) <= limit
            assert _longest_piece(cut) < 6, (limit, cut)

    def test_the_cut_never_ends_inside_the_marker(self):
        fitted = f"ab {REDACTED} cd"
        for limit in range(1, 12):
            cut = cut_to_leave(f"ab {TOKEN_LIKE} cd", limit, secrets=[TOKEN_LIKE])
            assert fitted.startswith(cut)
            # Either the whole marker or none of it.
            assert cut.count("*") in (0, len(REDACTED)), (limit, cut)

    def test_the_cut_never_ends_inside_a_flag(self):
        text = f"ab {SCOTLAND} cd"
        for limit in range(1, len(text) + 1):
            cut = cut_to_leave(text, limit)
            assert _obeyed(cut) == [], (limit, cut)

    @pytest.mark.parametrize("lead", ["", "\U0001F600", "notes "])
    def test_a_run_of_asterisks_is_cut_once_and_kept(self, lead):
        # Every overlapping "***" used to count as a marker, so the cut
        # backed up three characters at a time, copying the text each
        # time, all the way to the start of the run.
        text = lead + "*" * 400_000
        started = time.perf_counter()
        cut = cut_to_leave(text, 200_000)
        assert time.perf_counter() - started < 1.0
        assert text.startswith(cut)
        assert 200_000 - len(REDACTED) < len(cut) <= 200_000

    @pytest.mark.parametrize(
        ("text", "limit", "expected"),
        [
            (f"ab {REDACTED} cd", 4, "ab "),
            (f"ab {REDACTED} cd", 5, "ab "),
            (f"ab {REDACTED} cd", 6, f"ab {REDACTED}"),
            # Two markers side by side are two markers.
            (f"ab {REDACTED}{REDACTED} cd", 7, f"ab {REDACTED}"),
            (f"ab {REDACTED}{REDACTED} cd", 9, f"ab {REDACTED}{REDACTED}"),
            # A lone asterisk after a marker is a character of its own.
            (f"ab {REDACTED}* cd", 7, f"ab {REDACTED}*"),
        ],
    )
    def test_the_cut_backs_up_only_out_of_a_marker(self, text, limit, expected):
        assert cut_to_leave(text, limit) == expected

    def test_the_marker_counts_toward_the_limit(self):
        assert cut_to_leave("abcdefgh", 6, marker="...") == "abc..."
        assert cut_to_leave("abcdefgh", 8, marker="...") == "abcdefgh"
        # No room for the marker: a plain cut.
        assert cut_to_leave("abcdefgh", 3, marker="...") == "abc"

    def test_text_that_fits_after_redaction_is_not_marked_as_cut(self):
        text = f"{TOKEN_LIKE}.pdf"
        assert cut_to_leave(text, 30, marker="...", secrets=[TOKEN_LIKE]) == (
            f"{REDACTED}.pdf"
        )

    def test_a_preview_is_redacted_before_it_is_cut(self):
        from worsaga.models import clean_text

        remember_secret(TOKEN_LIKE)
        # The token straddles the 180-character preview limit.
        body = "x" * 160 + " " + TOKEN_LIKE + " and the rest of the message"
        preview = clean_text(body, limit=180)
        assert len(preview) <= 180 and preview.endswith("...")
        assert _longest_piece(preview) < 6, preview

    def test_an_extraction_budget_is_applied_after_redaction(self):
        from worsaga.extraction import extract_file_structured, extract_file_text

        remember_secret(TOKEN_LIKE)
        data = ("word " * 20 + TOKEN_LIKE + " and more words after it").encode()
        # The budget falls 27 characters into the token.
        budget = len("word " * 20) + 27
        flat = extract_file_text(data, "notes.txt", max_chars=budget, clean=False)
        pages = extract_file_structured(data, "notes.txt", max_chars=budget, clean=False)
        assert _longest_piece(flat) < 6, flat
        assert _longest_piece(json.dumps(pages)) < 6, pages
