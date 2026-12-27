"""What a section's name gives as its week."""

import time

import pytest

from worsaga.materials import match_section, sections_matching_week
from worsaga.sections import find_best_section, week_heading
from worsaga.weeks import classify_section, section_weeks


def _weeks(name):
    given = section_weeks(name)
    return None if given is None else set(given.numbers)


def _files(name, *files):
    return {
        "name": name,
        "modules": [{
            "id": 1, "modname": "resource", "name": "Notes",
            "contents": [
                {"type": "file", "filename": file, "filesize": 1,
                 "fileurl": f"https://moodle.example.com/{file}"}
                for file in files
            ],
        }] if files else [],
    }


class TestSectionWeeks:
    @pytest.mark.parametrize("name", [
        "Week 2: Supply", "week2", "Wk 2", "Week 02", "Week Two", "Week II",
        "Week #2", "Week no. 2", "Week-2", "Week: 2", "W2", "W2 - Supply",
        "Lecture 2", "Seminar 2", "Session 2", "Class 2", "Topic 2",
        "Unit 2", "Module 2: Trade", "Chapter 2", "Part 2", "Part II",
        "2", "2. Supply", "2 - Supply", "2 Supply", "02 supply", "2) Supply",
        "Module 1 - Lecture 2", "Lecture 2 (Topic 5)", "Week 2 - 4 theories",
        "Week 2: 5 forces", "Week 2: recap of Week 1", "Week 2, 4 theories",
        "Week 2 (6 October)", "Week 2:10 October - 16 October",
        "2 supply", "2 introduction to trade", "2 demand and supply",
        "WEEK TWO", "2.1 - 2.4 Basics", "2 markets", "2 economics",
        "2 classes and objects", "2 files and directories",
        "2 Reading", "2 Reading for Meaning",
        "Week 2 - 4, 5 and 6 October", "Week 2 - 4 and 5-Oct",
        "Week 2 - 4 to 6 October",
        "2 Point Estimation", "2 tests of hypotheses",
        "2 analysis of trade", "Week \u0662", "Week \uff12", "\u0662. Supply", "2 - March on Rome", "2. August Comte",
        "Class 2 - 4 essays", "Reading Week 2", "Reading Week (2)",
        "Reading Week - 2", "Reading Period 2",
        "Week-2 supply and demand", "Week: 2 overview",
        "Lecture - 2 introduction", "Part II of the course", "W 2",
        "Week 2, 10:00 Tutorial", "Seminar 2, 14:00", "Week 2 - 10 October",
        "Week 2 October 14", "Weeks 2 - 14 October", "W.I.P.: Week 2",
    ])
    def test_one_week(self, name):
        assert _weeks(name) == {2}

    @pytest.mark.parametrize("name", [
        "Weeks 3-5", "Weeks 3 to 5", "Weeks 3 through 5", "Weeks 3\u20145",
        "Weeks 3 \u2013 5", "Week 3 to 5", "Week 3-5", "Weeks 3, 4 and 5",
        "Weeks 3, 4, and 5", "Weeks 3/4/5", "Week 3, 4 and 5",
        "Week 3, 4, 5: Trade", "Week 3 - Week 5", "Weeks three to five",
        "Wks 3-5", "Topics 3-5", "Lectures 3 - 5", "Classes 3 - 5",
        "Topic 9: Weeks 3-5",
        "Week 3 - 5", "Week 3 \u2013 5: Trade", "Week 3 - 5 (Trade)",
        "[Week 3 - 5]", "Week 3 - 5 | Trade", "Week 3 - 5, 8 essays",
        "Weeks 3 - 4, 5", "Weeks 3, 4 - 5",
        # What follows a range or a list is no part of it.
        "Weeks 3-5 - 14 October", "Weeks 3-5 - 14 to 27 October",
        "Weeks 3-5 - 7 forces", "Weeks 3, 4 and 5 - 10 October",
        "Weeks: 3 to 5", "Weeks 3 and 4-5",
        "Week 3 - 5, 10 October", "Week 3 - 5 - Lab sessions",
        "Week 3-5, 7 to 9 pm", "Week 3 - 5, 7pm",
    ])
    def test_several_weeks(self, name):
        assert _weeks(name) == {3, 4, 5}

    @pytest.mark.parametrize("name", [
        "Week 3 to 5 and 7", "Week 3 to 5 & 7", "Week 3 - Week 5 and 7",
        "Week 3-5, 7", "Weeks 3 - 5 and 7", "Week 3 - 5, 7", "Week 3 - 5 and 7",
    ])
    def test_a_range_and_one_more(self, name):
        assert _weeks(name) == {3, 4, 5, 7}
        assert _weeks("Week 3 - 5, 7 and 9") == {3, 4, 5, 7, 9}
        assert _weeks("Week 3 - 5, 7, and 9") == {3, 4, 5, 7, 9}

    @pytest.mark.parametrize("second", ["7-9", "7\u20149", "7 \u2013 9", "7 to 9"])
    @pytest.mark.parametrize("first", ["Week 3 - 5", "Week 3-5", "Weeks 3 to 5"])
    def test_two_ranges(self, first, second):
        assert _weeks(f"{first}, {second}") == {3, 4, 5, 7, 8, 9}
        assert _weeks(f"{first}, {second} - Lab sessions") == {3, 4, 5, 7, 8, 9}

    def test_two_that_are_not_a_range(self):
        for name in ("Week 3 / 5", "Week 3 & Week 5", "Week 3 and Week 5", "Weeks 3 & 5", "Week 3/5", "Weeks 3, 5"):
            assert _weeks(name) == {3, 5}

    @pytest.mark.parametrize("name", [
        "", "General", "Week commencing 10 October", "W/c 10 October",
        "This week: 3 articles to read", "Weekly 3 quizzes", "Class of 2025",
        "Topics: two views of trade", "Reading Week (6 articles)",
        "This week I will cover markets", "Before class I recommend a text",
        "WIX tutorial", "WII controller", "W.I.P.", "W. V. Quine", "W-2 forms",
        "Topic one-way ANOVA", "Part V-shaped recoveries", "Week 2025",
        # Dates
        "10 October - 16 October", "10-16 October", "10 to 16 October",
        "10.10.2025 - 16.10.2025", "10/10/2025", "10-Oct", "6th Oct seminar",
        "10 octobre - 16 octobre", "4 mars - 10 mars", "10. Oktober",
        "10 - 16 October", "10 \u2014 16 October", "10.10 - 16.10",
        "03.11 - 09.11", "1.10 \u2013 7.10", "10.10 - 12.10", "28.10 - 3.11",
        "01.09 - 30.11", "01.10 - 15.11", "1.9 - 30.11",
        "Lecture 10:00 October 5", "Lecture 10:15 October 5",
        "Lecture 10:15 October 5th", "3 assignments due",
        "3 resources for the final exam", "1 question per week",
        "3 Assignments Due", "1 question to answer", "1 step at a time",
        "1 part only", "3 readings", "3 Things You Should Know",
        "3 projects due", "3 worksheets available", "3 assignments are due",
        "3 Assignments Overdue", "3 Hours Remaining", "1 point per question",
        "Lecture 3 pm",
        "10 minute quiz", "3 hour exam", "3 readings before the class", "10:00 Tutorial", "Lecture 10:00",
        "Week 14-20 October", "Week 14 to 20 October", "Seminar 14/10/2025",
 "10. - 16. Oktober", "10 de octubre - 16 de octubre",
        # Counts, years, and the numbers of other things
        "2 x 1500 word essays", "5 things to know before you start",
        "Past exam papers 2025/26", "Mock exam 2", "Introduction, part 2",
    ])
    def test_no_week(self, name):
        assert section_weeks(name) is None

    @pytest.mark.parametrize("name", [
        "Weeks 1" + ", 2" * 20_000, "Week 1" + ", 2" * 20_000,
        "week " * 20_000, "Week" + " " * 50_000 + "x", "1" * 50_000,
        "Week 1" + ", 01" * 120 + " readings", "Week 1" + ", 000" * 95 + " x",
        "Weeks 1" + ", 0000001" * 50 + " readings",
    ], ids=["plural list", "singular list", "labels", "spaces", "digits",
            "padded list", "zeroes", "padded plural"])
    def test_a_name_of_any_length_is_read_at_once(self, name):
        started = time.perf_counter()
        section_weeks(name)
        assert time.perf_counter() - started < 1

    @pytest.mark.parametrize("name", [
        "WEEK S\u0130X", "week \u017fix", "WEE\u212a 6", "week f\u0131ve",
    ])
    def test_a_letter_that_only_looks_the_same_is_no_crash(self, name):
        assert _weeks(name) in ({5}, {6})

    def test_every_week_of_two_ranges(self):
        for label in ("Weeks", "Week"):
            assert _weeks(f"{label} 1 - 3, 5 - 7") == {1, 2, 3, 5, 6, 7}

    def test_an_example_is_not_an_exam(self):
        assert classify_section("Worked examples") == "normal"
        assert classify_section("Exams") == "exam"


class TestTheSectionForAWeek:
    @pytest.mark.parametrize(("names", "week", "expected"), [
        # The week in a name rules out what else is numbered in it.
        (["Week 1: Topic 1", "Week 3: Topic 2", "Week 4: Topic 3"], 2, None),
        (["Week 3 - Lecture 2", "Topic 2 (Week 4)"], 2, None),
        (["Topic 2: Weeks 3-4", "Topic 3: Weeks 5-6"], 3, "Topic 2: Weeks 3-4"),
        (["Weeks 3-4: Topic 2", "Weeks 5-6: Topic 3"], 3, "Weeks 3-4: Topic 2"),
        # And its own section comes before one that takes it in.
        (["Revision for the exam: weeks 1-10", "Week 7"], 7, "Week 7"),
        (["Revision for the exam: weeks 1-10", "Lecture 7"], 7, "Lecture 7"),
        (["Topic 5: Growth", "Week 5"], 5, "Week 5"),
        (["Term 1 (Weeks 1-10)", "Lecture 7: Markets"], 7, "Lecture 7: Markets"),
        (["Course overview: Weeks 1-10", "Week 7"], 7, "Week 7"),
        (["Term 1 (Weeks 1-10)", "Course information"], 7, "Term 1 (Weeks 1-10)"),
        # A place in the course is a guess at anything but these.
        (["Week 5", "Worked examples", "Week 7"], 6, None),
        (["Week 5", "Exam information", "Week 7"], 6, None),
        (["Weeks 4-5", "Reading Week", "Weeks 7-8"], 6, "Reading Week"),
        (["Week 5", "Reading Week", "Week 7", "Revision for the exam: Weeks 1-10"],
         6, "Reading Week"),
        (["Week 2 - 4 and 5 October", "Reading Week", "Week 4"], 3,
         "Reading Week"),
        (["Week 2", "Reading Week", "Week 4", "3 Assignments Due"], 3,
         "Reading Week"),
        (["Week 5", "Reading Week", "Week 7", "Lecture 6: Revision"], 6,
         "Lecture 6: Revision"),
        (["Term 1 (Weeks 1-10)", "Week 5", "Reading Week", "Week 7"], 6,
         "Reading Week"),
        (["Seminar 5", "Reading Week", "Seminar 7"], 6, "Reading Week"),
        (["Week-1: Introduction"], -1, None),
    ])
    @pytest.mark.parametrize("with_files", [True, False])
    def test_which_one_is_found(self, names, week, expected, with_files):
        # Files in every other section, or in none, change nothing.
        sections = [
            _files(name, *(["a.pdf"] if with_files and name != expected else []))
            for name in names
        ]
        assert (find_best_section(sections, week)[2] or None) == expected
        listed = [s["name"] for s in sections_matching_week(sections, week)]
        assert (expected in listed) if expected else listed == []

    def test_of_two_for_the_same_week_the_one_with_files(self):
        sections = [_files("Week 5"), _files("Week 5: seminar", "a.pdf")]
        assert find_best_section(sections, 5)[2] == "Week 5: seminar"

    def test_every_command_finds_what_a_summary_finds(self):
        for name in ("Seminar 2", "2. Supply", "Unit 2", "Week 1 and Week 2"):
            assert find_best_section([_files(name)], 2)[2] == name
            assert match_section(_files(name), 2)


@pytest.mark.parametrize(("week", "name", "heading"), [
    ("3", "Week 3 - Elasticity", "Week 3 - Elasticity"),
    (3, "Elasticity (week 3)", "Elasticity (week 3)"),
    ("4", "Weeks 3 - 5: Labs", "Weeks 3 - 5: Labs"),
    # Found for the week, and not saying so: by its number, or its place.
    ("3", "3. Elasticity", "Week 3 - 3. Elasticity"),
    ("6", "Reading Week", "Week 6 - Reading Week"),
    ("6", "", "Week 6"),
    # Asked for by name: there is no week to put in front of it.
    ("revision", "Revision and Exam Preparation", "Revision and Exam Preparation"),
])
def test_a_heading_says_the_week_once(week, name, heading):
    assert week_heading(week, name) == heading
