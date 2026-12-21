"""Tests for normalized Worsaga record factories."""

import pytest

from worsaga.models import (
    assignment_record,
    change_record,
    clean_text,
    course_module_file_record,
    course_module_record,
    course_record,
    course_section_record,
    forum_discussion_record,
    grade_record,
    notification_record,
    plain_text,
)

# A fixed UTC epoch: 2023-11-14T22:13:20+00:00.
_TS = 1_700_000_000
_TS_ISO = "2023-11-14T22:13:20+00:00"


def test_course_record_is_stable_compact_shape():
    record = course_record({
        "id": "42",
        "shortname": "ECON101",
        "fullname": "Economics",
        "visible": 1,
        # Bulky fields that must be dropped.
        "summary": "<p style='x'>lots of HTML</p>",
        "enrolledusercount": 214,
        "overviewfiles": [{"fileurl": "https://m/pluginfile.php/x?token=SECRET"}],
        "category": 2,
        "startdate": 1_725_148_800,
        "enddate": 1_744_675_200,
    })
    assert record == {
        "id": 42,
        "shortname": "ECON101",
        "fullname": "Economics",
        "category": 2,
        "start_at": 1_725_148_800,
        "end_at": 1_744_675_200,
    }
    # No token-bearing course image or HTML summary survives.
    assert "SECRET" not in str(record)
    assert "summary" not in record


def test_course_record_missing_schedule_fields_are_none():
    record = course_record({"id": 5, "shortname": "CS210", "fullname": "AI"})
    assert record["category"] is None
    assert record["start_at"] is None
    assert record["end_at"] is None


def test_course_contents_records_are_compact_and_token_free():
    section = course_section_record(
        section_id=1103,
        section_num=3,
        section_name="Week 3 - Elasticity",
        summary="<div><p style='font-size:2em'>Elasticity &amp; revenue.</p></div>",
        modules=[
            course_module_record(
                module_id=5103,
                module_name="<b>Week 3 slides</b>",
                module_type="resource",
                view_url="https://m/mod/resource/view.php?id=5103",
                files=[
                    course_module_file_record(
                        file_name="w3.pdf",
                        file_size="2048",
                        mime_type="application/pdf",
                        time_modified="1700000000",
                        dedupe_key="5103:w3.pdf:/|/pluginfile.php/5103/w3.pdf",
                    ),
                ],
            ),
        ],
    )
    # Summary is plain text (HTML stripped, entities decoded).
    assert section["summary"] == "Elasticity & revenue."
    assert "<" not in section["summary"]
    assert section["section_name"] == "Week 3 - Elasticity"
    module = section["modules"][0]
    assert module["module_name"] == "Week 3 slides"
    file_record = module["files"][0]
    assert file_record["file_size"] == 2048
    assert file_record["time_modified"] == 1700000000
    # No raw file_url / token anywhere.
    assert "file_url" not in file_record
    assert "token" not in str(section).lower()


def test_assignment_record_contains_expected_keys():
    record = assignment_record(
        course_id=1,
        course_shortname="ECON101",
        assignment={
            "id": "10",
            "cmid": "99",
            "name": "<b>Essay</b>",
            "duedate": "1700000000",
        },
        submitted=False,
        submission_status="new",
        overdue=True,
    )
    assert record["id"] == 10
    assert record["cmid"] == 99
    assert record["name"] == "Essay"
    assert record["submitted"] is False
    assert record["overdue"] is True
    assert "view_url" in record


def test_grade_record_cleans_html_and_keeps_status():
    record = grade_record(
        course_id=1,
        course_shortname="ECON101",
        item_id=7,
        item_name="<span>Midterm</span>",
        grade_display="85.0 %",
        graded=True,
        status="graded",
    )
    assert record["item_name"] == "Midterm"
    assert record["grade_display"] == "85.0 %"
    assert record["graded"] is True
    assert record["status"] == "graded"


def test_notification_preview_is_compact_plain_text():
    body = "<p>" + ("word " * 80) + "</p>"
    record = notification_record(
        notification_id="n1",
        notification_type="notification",
        subject="Update",
        body=body,
    )
    assert record["subject"] == "Update"
    assert "<p>" not in record["body_preview"]
    assert record["body_preview"].endswith("...")


def test_grade_record_derives_iso_and_local_from_graded_at():
    record = grade_record(
        course_id=1,
        course_shortname="ECON101",
        item_id=7,
        item_name="Midterm",
        grade_display="85.0 %",
        graded=True,
        graded_at=_TS,
        status="graded",
    )
    # Epoch kept for machine use; ISO is deterministic UTC; local display
    # is non-empty (its exact value is timezone-dependent, like due_str).
    assert record["graded_at"] == _TS
    assert record["graded_iso"] == _TS_ISO
    assert record["graded_str"]


def test_grade_record_without_graded_at_has_empty_derived_fields():
    record = grade_record(
        course_id=1, course_shortname="ECON101", item_id=7, item_name="X",
    )
    assert record["graded_at"] is None
    assert record["graded_iso"] == ""
    assert record["graded_str"] == ""


def test_forum_discussion_record_derives_iso_and_local_timestamps():
    record = forum_discussion_record(
        course_id=1,
        forum_id=5,
        forum_name="Announcements",
        discussion_id=9,
        name="Week 3 moves rooms",
        created_at=_TS,
        modified_at=_TS,
    )
    # Epochs preserved for backward compat.
    assert record["created_at"] == _TS
    assert record["modified_at"] == _TS
    # ISO (UTC) is deterministic; local display strings are non-empty.
    assert record["created_iso"] == _TS_ISO
    assert record["modified_iso"] == _TS_ISO
    assert record["created_str"] and record["modified_str"]


def test_notification_record_derives_iso_and_local_created():
    record = notification_record(
        notification_id="n1",
        notification_type="notification",
        subject="Update",
        created_at=_TS,
    )
    assert record["created_at"] == _TS
    assert record["created_iso"] == _TS_ISO
    assert record["created_str"]


def test_notification_record_without_created_at_has_empty_derived_fields():
    record = notification_record(
        notification_id="n1", notification_type="message", subject="Hi",
    )
    assert record["created_at"] is None
    assert record["created_iso"] == ""
    assert record["created_str"] == ""


def test_clean_text_unescapes_and_collapses_whitespace():
    assert clean_text("A&nbsp; <b>B</b>\n C") == "A B C"


# ── Text nobody here wrote, on its way to a terminal ────────────

ESC = "\x1b"
BEL = "\x07"


def _strings(value):
    """Yield every string anywhere inside a record."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _assert_inert(record):
    """Assert no string in *record* holds a control or a bidi override."""
    for text in _strings(record):
        for ch in text:
            code = ord(ch)
            assert not (code < 0x20 and ch not in "\t\n"), (text, ch)
            assert not 0x7F <= code <= 0x9F, (text, ch)
            assert not 0x202A <= code <= 0x202E, (text, ch)
            assert not 0x2066 <= code <= 0x2069, (text, ch)


#: One of everything: a colour, a screen clear, a window title, a C1
#: introducer, a bare control, a bidi override, an isolate.
_HOSTILE = (
    f"{ESC}[31m{ESC}[2J{ESC}]0;owned{BEL}\x9b1m\x00\x08\u202e\u2066"
)


def test_clean_text_removes_terminal_control_sequences():
    assert clean_text(f"Essay {ESC}[31m1{ESC}[0m due") == "Essay 1 due"
    assert clean_text(f"{ESC}]0;new window title{BEL}Week 3") == "Week 3"
    assert clean_text(f"{ESC}[2J{ESC}[HWeek 3") == "Week 3"
    assert clean_text("Week\x9b31m 3\x9b0m") == "Week 3"
    assert clean_text(f"Week 3{ESC}c") == "Week 3"


def test_clean_text_keeps_a_hyperlinks_text_and_drops_its_target():
    text = (
        f"{ESC}]8;;https://attacker.invalid/login{ESC}\\Course page"
        f"{ESC}]8;;{ESC}\\"
    )
    assert clean_text(text) == "Course page"


def test_clean_text_removes_bare_controls_without_joining_lines():
    # A control inside a word is simply gone; one that stood for a line
    # break still separates the words either side of it.
    assert clean_text("Pro\x00blem\x08 set\x7f 4") == "Problem set 4"
    assert clean_text("Problem set 4\x0cAnswers") == "Problem set 4 Answers"
    assert clean_text("Problem set 4\rAnswers\r\nNotes\tHere") == (
        "Problem set 4 Answers Notes Here"
    )


def test_clean_text_removes_bidi_overrides_however_they_are_spelt():
    # Shown with the override, the name reads "report-exe.pdf".
    assert clean_text("report-\u202efdp.exe") == "report-fdp.exe"
    # The entity is decoded first, so it cannot carry one past the check.
    assert clean_text("report-&#x202e;fdp.exe") == "report-fdp.exe"
    assert clean_text("a\u2066b\u2069c") == "abc"


def test_clean_text_leaves_ordinary_unicode_alone():
    for text in (
        "Caf\u00e9 cr\u00e8me",
        "\u7ecf\u6d4e\u5b66 101",
        "\u0627\u0644\u0627\u0642\u062a\u0635\u0627\u062f",
        "\u05db\u05dc\u05db\u05dc\u05d4 \u200f(2024)",
        "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",
        "\U0001F468\u200D\U0001F469\u200D\U0001F467 \U0001F44D\U0001F3FD",
        "e\u0301 n\u0303",
    ):
        assert clean_text(text) == text


def test_clean_text_limit_counts_what_is_left_after_stripping():
    # Twelve visible characters; the escapes must not eat into the limit.
    text = f"{ESC}[31m" * 40 + "Week 3 notes"
    assert clean_text(text, limit=12) == "Week 3 notes"


def test_plain_text_strips_controls_and_changes_nothing_else():
    assert plain_text("ECON101") == "ECON101"
    assert plain_text(None) == ""
    # Entities, markup and spacing stay: these fields are matched against
    # what Moodle sent, not rewritten for display.
    assert plain_text("A&amp;B  <b>c</b>") == "A&amp;B  <b>c</b>"
    assert plain_text(f"ECON{ESC}[8m101{ESC}[0m") == "ECON101"
    assert plain_text("week3-\u202efdp.exe") == "week3-fdp.exe"


def test_course_record_carries_no_control_sequences():
    record = course_record({
        "id": 42,
        "shortname": f"ECON101{_HOSTILE}",
        "fullname": f"Economics{_HOSTILE} 101",
    })
    _assert_inert(record)
    assert record["shortname"] == "ECON101"
    assert record["fullname"] == "Economics 101"


def test_course_contents_records_carry_no_control_sequences():
    section = course_section_record(
        section_id=1,
        section_num=3,
        section_name=f"Week 3{_HOSTILE}",
        summary=f"Elasticity{_HOSTILE}",
        modules=[
            course_module_record(
                module_id=7,
                module_name=f"Slides{_HOSTILE}",
                module_type=f"resource{_HOSTILE}",
                view_url=f"https://moodle.example.com/mod/resource/view.php{_HOSTILE}",
                files=[
                    course_module_file_record(
                        file_name=f"week3{_HOSTILE}.pdf",
                        mime_type=f"application/pdf{_HOSTILE}",
                        dedupe_key=f"7:week3{_HOSTILE}.pdf:/pluginfile.php/7",
                    ),
                ],
            ),
        ],
    )
    _assert_inert(section)
    module = section["modules"][0]
    assert module["module_type"] == "resource"
    assert module["view_url"] == "https://moodle.example.com/mod/resource/view.php"
    assert module["files"][0]["file_name"] == "week3.pdf"
    assert module["files"][0]["mime_type"] == "application/pdf"
    # The key is built around the file name, so it is the same key for the
    # same file however the name was dressed up.
    assert module["files"][0]["dedupe_key"] == "7:week3.pdf:/pluginfile.php/7"


def test_every_other_record_carries_no_control_sequences():
    records = [
        assignment_record(
            course_id=1,
            course_shortname=f"ECON101{_HOSTILE}",
            assignment={"id": 1, "name": f"Essay{_HOSTILE}"},
            submission_status=f"submitted{_HOSTILE}",
            view_url=f"https://moodle.example.com/mod/assign/view.php{_HOSTILE}",
        ),
        grade_record(
            course_id=1,
            course_shortname=f"ECON101{_HOSTILE}",
            item_id=1,
            item_name=f"Quiz{_HOSTILE}",
            category=f"Coursework{_HOSTILE}",
            grade_raw=f"7{_HOSTILE}",
            grade_display=f"7.00{_HOSTILE}",
            range_text=f"0-10{_HOSTILE}",
            feedback=f"Good{_HOSTILE}",
        ),
        forum_discussion_record(
            course_id=1,
            forum_id=2,
            forum_name=f"News{_HOSTILE}",
            discussion_id=3,
            name=f"Welcome{_HOSTILE}",
            author=f"A Lecturer{_HOSTILE}",
            view_url=f"https://moodle.example.com/mod/forum/discuss.php{_HOSTILE}",
        ),
        notification_record(
            notification_id=1,
            notification_type=f"notification{_HOSTILE}",
            subject=f"Graded{_HOSTILE}",
            body=f"Your work was graded{_HOSTILE}",
            sender=f"A Lecturer{_HOSTILE}",
            view_url=f"https://moodle.example.com/message/index.php{_HOSTILE}",
        ),
        change_record(
            kind="grade",
            title=f"Quiz graded{_HOSTILE}",
            detected_at=_TS,
            course_shortname=f"ECON101{_HOSTILE}",
        ),
    ]
    for record in records:
        _assert_inert(record)
    assert records[0]["course_shortname"] == "ECON101"
    assert records[0]["submission_status"] == "submitted"
    assert records[1]["course_shortname"] == "ECON101"
    assert records[3]["type"] == "notification"
    assert records[4]["course_shortname"] == "ECON101"


def test_view_url_is_stripped_before_it_is_checked_for_a_credential():
    # A control character in the middle of the parameter name hides it
    # from the credential check. Stripping afterwards would put the name
    # back together with the value still attached.
    record = notification_record(
        notification_id=1,
        notification_type="notification",
        subject="Graded",
        view_url="https://moodle.example.com/x.php?id=1&to\x00ken=SECRETVALUE1234",
    )
    assert "SECRETVALUE1234" not in record["view_url"]
    _assert_inert(record)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Theorem x &lt; y and z &gt; 0", "Theorem x < y and z > 0"),
        ("Week 1 - std::vector&lt;int&gt;", "Week 1 - std::vector<int>"),
        ("a &lt;b&gt; c", "a <b> c"),
        ("if x < y and y > z", "if x < y and y > z"),
        ("3 < 4", "3 < 4"),
        ("<p>Hello <b>there</b></p>", "Hello there"),
        ("<br/>line<br />two", "line two"),
        ("<!-- note -->kept", "kept"),
        ("&lt;script&gt;alert(1)&lt;/script&gt;", "<script>alert(1)</script>"),
        ("AT&amp;T &amp;amp; co", "AT&T &amp; co"),
        # An attribute value may hold either bracket inside its quotes.
        ('This is <a title="x < y">Link</a> here', "This is Link here"),
        ("This is <a title='x > y'>Link</a> here", "This is Link here"),
        ('<img alt="a > b" src="c">caption', "caption"),
        # A quote nothing closes does not keep the tag.
        ("<a href=x'y>Link</a> here", "Link here"),
    ],
)
def test_clean_text_drops_real_tags_and_keeps_written_angle_brackets(raw, expected):
    # Moodle writes a literal "<" as "&lt;". Decoding before the tags were
    # dropped made the middle of such a sentence look like one long tag.
    assert clean_text(raw) == expected


def test_clean_text_still_removes_a_control_an_entity_spells():
    assert clean_text("exe&#x202e;txt.pdf and &#8238;more&#xfeff;") == (
        "exetxt.pdf and more"
    )


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(lambda: "<" * 40_000, id="brackets"),
        pytest.param(lambda: "<a" * 20_000, id="open-tags"),
        pytest.param(lambda: "< " * 20_000, id="spaced-brackets"),
        pytest.param(lambda: "<a href=" * 5_000 + ">", id="one-closer-at-the-end"),
        pytest.param(lambda: '<a title="' * 10_000, id="open-quotes"),
        pytest.param(lambda: "<a '" + '<a "' * 10_000, id="mixed-open-quotes"),
        pytest.param(lambda: '<a title="x<a ' * 10_000 + '"', id="quoted-brackets"),
    ],
)
def test_clean_text_reads_unclosed_brackets_in_one_pass(build):
    import time

    text = build()
    started = time.perf_counter()
    clean_text(text)
    # Milliseconds. Rescanning from every "<" took two seconds for the
    # first of these.
    assert time.perf_counter() - started < 0.5


def test_clean_text_limit_cannot_cut_a_flag_in_half():
    scotland = (
        "\U0001F3F4\U000E0067\U000E0062\U000E0073\U000E0063\U000E0074\U000E007F"
    )
    for limit in range(8, 20):
        cut = clean_text(f"1234567 {scotland} and more text", limit=limit)
        assert not any(0xE0000 <= ord(ch) <= 0xE007F for ch in cut.replace(scotland, ""))


@pytest.mark.parametrize("parameter", ["token", "wstoken", "sesskey"])
@pytest.mark.parametrize(
    "link",
    [
        # An escape sequence takes the characters after ESC with it: here
        # the "&t" (or "&s") that made the parameter recognisable.
        "https://moodle.example.com/view.php?id=7\x1b&{p}=VISIBLE1234",
        # A control inside the name hides it until it is stripped.
        "https://moodle.example.com/view.php?id=7&{hidden}=VISIBLE1234",
        "https://moodle.example.com/view.php?id=7&{p}=VISIBLE1234\x1b[0m",
        "https://moodle.example.com/view.php?id=7\x9d&{p}=VISIBLE1234\x9c",
    ],
)
def test_a_link_keeps_no_credential_whichever_way_controls_are_placed(
    parameter, link,
):
    hidden = parameter[:2] + "\x00" + parameter[2:]
    url = link.format(p=parameter, hidden=hidden)
    for record in (
        assignment_record(
            course_id=1, course_shortname="AA101",
            assignment={"id": 1, "name": "PS1"}, view_url=url,
        ),
        forum_discussion_record(
            course_id=1, forum_id=2, forum_name="News", discussion_id=3,
            name="Hello", view_url=url,
        ),
        notification_record(
            notification_id=5, notification_type="notification", subject="Hi",
            view_url=url,
        ),
    ):
        assert "VISIBLE1234" not in record["view_url"]
        _assert_inert(record)


@pytest.mark.parametrize(
    "text",
    [
        "see ?id=7\x1b&token=VISIBLE1234 for the file",
        "see ?id=7&to\x00ken=VISIBLE1234 for the file",
    ],
)
def test_a_name_keeps_no_credential_that_stripping_would_have_hidden(text):
    assert "VISIBLE1234" not in plain_text(text)
    assert "VISIBLE1234" not in clean_text(text)


def test_text_with_nothing_to_strip_is_not_redacted_by_the_factory():
    # Redaction belongs to the way out. The factory only steps in where
    # its own stripping would otherwise get in the redactor's way.
    text = "download.php?token=abc"
    assert plain_text(text) == text


def test_a_notification_id_given_as_text_is_stripped():
    record = notification_record(
        notification_id="17\x1b[31m", notification_type="notification",
        subject="Hi",
    )
    assert record["id"] == "17"
    assert notification_record(
        notification_id=17, notification_type="notification", subject="Hi",
    )["id"] == 17
