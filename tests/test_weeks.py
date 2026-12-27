"""What a section's name gives as its week."""

import time

import pytest

from worsaga.materials import match_section, sections_matching_week
from worsaga.sections import find_best_section, week_heading
from worsaga.weeks import (
    classify_section,
    course_weeks,
    section_weeks,
)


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
        # A time of day after a week is not the end of a range of weeks.
        "Week 2 - 9am Tutorial", "Week 2 - 9 am Lecture 3", "Week 2 - 9.30am",
        "Week 2 - 9:30 to 10:30", "Week 2 PM group", "Seminar 2 - 4pm",
        "Week 2, 9.30am",
        # Nor are days that are listed, in any of these languages.
        "Week 2 - 4, 5, and 6 October", "Week 2 - 4, 5 et 6 octobre",
        "Week 2, 4, 5, and 6 October", "Week 2 - 4, 5, 6 October",
        "Week 2, 10 and 11 October", "Week 2, 10, 11 and 12 October",
        "2 Taxes Due to the State", "2.10 - 2.12 Integration", "2.10 to 2.15",
        "Week 2 - 4, 5 und 6 Oktober", "Week 2 - 4, 5 y 6 de octubre",
        "Week 2 - 4 - 6 October", "Week 2 - 5 - 11 October", "Week 2 - 14/10/2025",
        # Subjects that begin as a count does.
        "2 GDP per capita", "2 Earnings per Share", "2 Cost per Unit",
        "2 Moving Left and Right", "2 Factors Remaining Constant",
        "2 Resources Available to Firms", "2 Hours and Wages",
        "2 Taxes Due to the State", "2 Problems in Class Struggle",
        "2 Tests for Normality", "Week_2_Supply",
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
        "Week 3-5, 7 to 9:30 pm", "Week 3-5, 7:30pm", "Week 3-5, 7 - 9:00 pm",
        "Week 3-5, 9.30am", "Week 3-5, 7-Oct", "Week 3-5, 7 - 9 October",
        "Weeks 3-5 - 9am workshops", "Weeks 3, 4 and 5 - 9am",
        "Weeks 3 - 5, 10 and 11 October",
        # A title may begin with a number of its own.
        "Week 3 - 5 - 3D Modelling", "Week 3 - 5 - 7 forces",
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
        for title in ("Lab sessions", "3D Modelling", "19th-century art"):
            assert _weeks(f"{first}, {second} - {title}") == {3, 4, 5, 7, 8, 9}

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
        "4 and 5 October", "4, 5 and 6 October", "Week 14 to 20 October",
        # Times
        "3:30pm Tutorial", "3 pm Tutorial", "3pm", "9.30am Tutorial",
        "2-4pm Workshop", "2 to 4 pm Workshop", "10.00 - 11.00 Lecture",
        "3 o'clock class", "Lecture 9.30am", "Seminar 2-4pm",
        "Lecture 10.00-11.00", "Seminar 2 to 4 pm",
        # Counts, years, and the numbers of other things
        "3 Quizzes this week", "3 Assignments for next week",
        "3 Exercises before class", "3 problem sets due Friday",
        "3 Readings for the final exam", "2 essays left", "1 quiz",
        "1 assignment", "3 Hour Exam", "10 Minute Quiz", "2 marks per answer",
        "2 x 1500 word essays", "5 things to know before you start",
        "3 assignments due soon", "3 quizzes due at midnight",
        "3 attempts per quiz", "3 questions per quiz",
        "3 assignments due in 2 days", "3 quizzes due at 9pm",
        "3 quizzes tomorrow", "2 essays Friday", "3 Assignments Midterm",
        # From one time to another, however it is spaced
        "9.30 - 10.30 Lecture", "Lecture 9.30 - 10.30",
        "Lecture 9.30 \u2013 10.30 Workshop", "10.00 - 11.00 Lecture",
        "Lecture 9.30 - 10.30am", "Lecture 9.20 - 10.20", "11.10 - 12.00 Lecture",
        "Lecture 9.20 to 10.20", "9.15 - 9.45 Lecture",
        "Lecture 9.10 - 9.45am", "8.05 - 8.55 AM",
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

    @pytest.mark.parametrize(("name", "weeks"), [
        ("Week 3-5:10 October - 16 October", {3, 4, 5}),
        ("Week 3-5:10 de octubre", {3, 4, 5}), ("Week 3-5:10 mars", {3, 4, 5}),
        ("Week 3, 10:10 October 12", {3}),
        ("Week 3 - 5, 10 October", {3, 4, 5}),
        ("Weeks 3, 4 and 5 October", {3, 4}),
        ("Week 3, 4 and 5", {3, 4, 5}),
        ("Week 3, 4 and 5 - 10 October", {3, 4, 5}),
    ])
    def test_weeks_and_the_days_after_them(self, name, weeks):
        assert _weeks(name) == weeks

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

    @pytest.mark.parametrize(("names", "week", "expected"), [
        # In a course that says "week", what may be counted is one only where
        # no other section is.
        (["Week 2", "Reading Week", "Week 4", "3 Quizzes"], 3, ["Reading Week"]),
        (["Week 1", "Week 2", "3 Markets", "Week 4"], 3, ["3 Markets"]),
        (["Week 1", "Week 2", "3 Markets", "4 Trade", "Week 5"], 4, ["4 Trade"]),
        (["Week 1", "Week 2", "Week 3", "3 Quizzes"], 3, ["Week 3"]),
        (["5 Quizzes This Term", "Week 1", "Week 2"], 5, []),
        (["Week 1", "Week 2", "5 Quizzes This Term"], 5, []),
        (["Week 1", "3 Lectures", "Week 5"], 3, ["3 Lectures"]),
        # Unless the course numbers its sections so throughout.
        (["1 Listening", "2 Speaking", "3 Reading", "Week 3 tutorial"], 3,
         ["3 Reading", "Week 3 tutorial"]),
        (["Week 0: Induction", "1 Intro", "2 Prices", "3 Trade"], 3, ["3 Trade"]),
        (["Overview: Weeks 1-10", "1 Intro", "2 Prices", "3 Trade"], 3,
         ["Overview: Weeks 1-10", "3 Trade"]),
        # There its place says what its words do not.
        (["1 Intro", "2 Prices", "3 Things to Know", "4 Trade"], 3,
         ["3 Things to Know"]),
        (["8 Growth", "9 Trade", "10 Tips for the Exam"], 10,
         ["10 Tips for the Exam"]),
        (["1 Intro", "2 Prices", "3 things due", "3 Demand"], 3, ["3 Demand"]),
        (["1 Intro", "2 Prices", "10 Tips for the Exam"], 10, []),
        (["Lecture 1", "Lecture 2", "3 readings due"], 3, []),
        # What may be counted is something else out of its place, and where
        # the course numbers its sections another way and has that one.
        (["1 Prices", "2 Trade", "3 Growth", "4 Money", "2 Assignments"], 2,
         ["2 Trade"]),
        (["6 problem sets", "4 Money", "5 Rents", "6 Taxes", "7 Trade"], 6,
         ["6 Taxes"]),
        (["Topic 3: Rents", "Topic 4: Taxes", "Topic 5: Trade", "4 Assignments"],
         4, ["Topic 4: Taxes"]),
        (["3. Rents", "4. Taxes", "5. Trade", "4 Assignments"], 4, ["4. Taxes"]),
        # The second "2 Practice", the one in week 2.
        (["Week 1", "1 Theory", "2 Practice", "Week 2", "1 Theory", "2 Practice"],
         2, ["Week 2", "2 Practice"]),
        # Two alike side by side, where the words do not tell them apart.
        (["5 Rents", "6 Taxes", "7 Growth", "7 Trade", "8 Money"], 7,
         ["7 Growth", "7 Trade"]),
        (["5 Rents", "6 Taxes", "7 Tips for Essays", "7 Trade", "8 Money"], 7,
         ["7 Tips for Essays", "7 Trade"]),
        # What reads as a date may be a subject next to another.
        (["1 Prices", "2 Trade", "3 March on Rome", "4 Money"], 3,
         ["3 March on Rome"]),
        (["1 Prices", "2 Trade", "3 Growth", "4 March"], 4, []),
        (["4 October - 10 October", "11 October - 17 October"], 4, []),
        # A reading week in the place of a week is it, whatever else may be.
        (["Week 3", "4 Assignments", "Reading Week", "Week 5"], 4,
         ["Reading Week"]),
        (["1 Intro", "2 Supply", "3 Quizzes", "Reading Week", "4 Demand"], 3,
         ["3 Quizzes", "Reading Week"]),
        (["1 Intro", "2 Supply", "Reading Week", "4 Demand", "5 Trade",
          "3 Quizzes"], 3, ["Reading Week"]),
        (["Week 2", "3 Markets", "4 Assignments", "Reading Week", "Week 5"], 4,
         ["Reading Week"]),
        (["1 Intro", "2 Trade", "Reading Week", "Week 4", "5 Prices", "3 Quizzes"],
         3, ["Reading Week"]),
        (["1 Intro", "2 Supply", "3. Demand", "Reading Week", "4 Quizzes",
          "5 Trade", "6 Money"], 4, ["Reading Week", "4 Quizzes"]),
        (["1 Intro", "2 Supply", "Week 3: Seminar", "3 Quizzes", "4 Demand",
          "5 Trade"], 3, ["Week 3: Seminar"]),
        (["Week 1", "Week 2", "Week 3", "3 Quizzes Friday", "Week 4"], 3,
         ["Week 3"]),
        (["Week 2", "Reading Week", "Week 4", "3 Past Exams"], 3,
         ["Reading Week", "3 Past Exams"]),
        (["Week 2", "Reading Week", "Week 4", "3 Revision"], 3,
         ["Reading Week", "3 Revision"]),
        (["3 Revision", "Week 4", "Reading Week", "Week 2"], 3,
         ["3 Revision", "Reading Week"]),
        (["Week 2", "Reading Week", "Week 4", "Week 5", "1 Seminar", "3 Seminar",
          "5 Seminar"], 3, ["Reading Week", "3 Seminar"]),
        (["Lecture 5", "Reading Week", "Lecture 7", "Seminar 5", "Reading Week",
          "Seminar 7"], 6, ["Reading Week", "Reading Week"]),
        # Whatever is pinned to either end of the page.
        (["Week 5: Exam", "Week 2", "Reading Week", "Week 4", "Week 1: Syllabus"],
         3, ["Reading Week"]),
        (["Week 0: Induction", "Week 4", "Reading Week", "Week 2",
          "Week 5: Exam"], 3, ["Reading Week"]),
        # And no other week: not that of a number it is beside, nor one that
        # another section says it is, nor the fourth where the weeks go up.
        (["Week 2", "Reading Week", "Week 4", "3 Revision", "Week 6"], 5, []),
        (["Week 2", "Reading Week", "Week 4", "Week 5", "Week 3"], 3, ["Week 3"]),
        (["Week 2", "Reading Week", "Week 4", "3. Revision"], 3,
         ["Reading Week", "3. Revision"]),
        (["Week 1", "Week 2", "Week 3", "Week 5", "Reading Week",
          "Week 3: Recap"], 4, []),
        (["Week 1", "Week 2", "3 quizzes tomorrow", "Reading Week", "Week 4"], 3,
         ["Reading Week"]),
        # Where a subject is there first it is not: some courses count their
        # reading week and some do not.
        (["Week 3", "4 Trade", "Reading Week", "Week 5"], 4, ["4 Trade"]),
        (["1 Intro", "2 Supply", "3 Trade", "Reading Week", "4 Demand"], 3,
         ["3 Trade"]),
        (["1 Prices", "2 Trade", "Week 3: Seminar", "4 Money", "5 Rents",
          "3 Quizzes"], 3, ["Week 3: Seminar"]),
        (["10 Quizzes", "1 Prices", "2 Trade", "3 Growth", "4 Money"], 10, []),
        # With one of them numbered another way.
        (["1 Intro", "2 Supply", "3. Demand", "Reading Week",
          "4 things to know", "5 Trade", "6 Money"], 4,
         ["Reading Week", "4 things to know"]),
        (["1 Intro", "2 Supply", "3 Demand", "Part 2", "4 things to know",
          "5 Trade", "6 Money"], 4, ["4 things to know"]),
        (["Week 0: Welcome", "4 Money", "3 Growth", "2 Supply", "1 Intro"], 3,
         ["3 Growth"]),
        # Out of its turn, and the only one there is.
        (["1 Intro", "2 Supply", "4 Demand", "5 Trade", "3 Growth", "6 Money"], 3,
         ["3 Growth"]),
        (["2 Trade", "3 things due", "Reading Week", "4 Money", "5 Rents"], 3,
         ["Reading Week"]),
        (["Week 2", "3 Markets", "Reading Week", "Week 5"], 3, ["3 Markets"]),
        (["Week 2", "3 Markets", "Reading Week", "Week 5"], 4, ["Reading Week"]),
        # A section of many weeks says nothing of where in the course it is.
        (["Week 4", "Revision for the exam: weeks 1-10", "Reading Week", "Week 6"],
         5, ["Revision for the exam: weeks 1-10", "Reading Week"]),
        (["Week 4", "Revision: weeks 1-10", "Week 6"], 1, ["Revision: weeks 1-10"]),
        (["Week 4", "Revision: weeks 1-10", "Reading Week", "Week 6"], 5,
         ["Revision: weeks 1-10", "Reading Week"]),
        # The newest first is another order, and the same is asked of it.
        (["Week 4", "Week 3", "Week 2", "5 Markets"], 5, ["5 Markets"]),
        (["Week 4", "Week 3", "Week 2", "5 Quizzes"], 5, []),
        (["Week 4", "3 Markets", "Week 2", "3 Quizzes"], 3, ["3 Markets"]),
        (["Week 7", "Reading Week", "Week 5"], 6, ["Reading Week"]),
        (["4 Money", "3 Demand", "2 Supply", "1 Intro", "3 Quizzes"], 3,
         ["3 Demand"]),
        (["Week 4", "Week 3", "2 Trade", "1 Supply"], 1, ["1 Supply"]),
        # Weeks named for the day they begin on.
        (["Week 24 October", "Week 31 October", "Week 7 November"], 7, []),
        (["Week 10 October", "Week 17 October"], 10, []),
        (["Week 1 October", "Week 2 October", "Week 3 October"], 3,
         ["Week 3 October"]),
        (["Week 10 October"], 10, ["Week 10 October"]),
        (["General", "3 Markets", "Assessment"], 3, ["3 Markets"]),
        # Two sections of one week, side by side, are both for it.
        (["Week 2", "3 Supply", "3 Demand", "Week 4"], 3,
         ["3 Supply", "3 Demand"]),
        (["Week 1", "Week 2", "3 Markets", "3 Quizzes"], 3, ["3 Markets"]),
        # Numbered one way first and another way then: one settles the next.
        (["1 Supply", "2 Trade", "Week 3", "Week 4"], 1, ["1 Supply"]),
        (["1 Supply", "2 Trade", "Week 3", "Week 4"], 2, ["2 Trade"]),
        (["Topic 1", "Topic 2", "Topic 3", "4 Money", "5 Rents"], 5, ["5 Rents"]),
        # Nobody else is week 5, wherever it stands. Counted, it stands in order.
        (["5 Rents", "Week 1", "Week 2", "Week 3"], 5, ["5 Rents"]),
        (["5 Quizzes", "Week 1", "Week 2", "Week 3"], 5, []),
        (["Topic 1", "Topic 2", "Topic 3", "4 Workshops", "5 Rents"], 4,
         ["4 Workshops"]),
        (["Topic 1", "Topic 2", "Topic 3", "4 Workshops", "5 Rents"], 5,
         ["5 Rents"]),
        # Pinned to the top of a page with the newest first.
        (["Week 0: Welcome", "Week 5", "4 Money", "3 Growth", "2 Trade",
          "1 Intro"], 3, ["3 Growth"]),
        # Two lists, one after the other, however either is numbered.
        (["Lecture 1", "Lecture 2", "Lecture 3", "1 Seminar", "2 Seminar",
          "3 Seminar"], 2, ["Lecture 2", "2 Seminar"]),
        (["1 Prices", "2 Trade", "3 March on Rome", "4 Projects", "1 Class",
          "2 Class", "3 Class", "4 Class"], 4, ["4 Projects", "4 Class"]),
        (["Week 2", "Week 1", "2 Class", "1 Class"], 2, ["Week 2", "2 Class"]),
        (["Lecture 1", "Lecture 2", "Lecture 3", "1 Seminar", "2 Seminar",
          "3 Seminar", "Week 4: Exam"], 2, ["Lecture 2", "2 Seminar"]),
        (["Week 0: Welcome", "1 Seminar", "2 Seminar", "3 Seminar", "Lecture 1",
          "Lecture 2", "Lecture 3"], 2, ["2 Seminar", "Lecture 2"]),
        (["Lecture 1", "Lecture 2", "Lecture 3", "Lecture 4", "1 Seminar",
          "2 Seminar", "Overview (Weeks 1-4)", "3 Seminar", "4 Seminar"], 3,
         ["Lecture 3", "Overview (Weeks 1-4)", "3 Seminar"]),
        (["1 Prices", "Reading Week (2)", "3 Trade", "4 Money", "1 Class", "3 Class",
          "4 Class"], 1, ["1 Prices", "1 Class"]),
        (["1 Lectures", "2 Trade", "3 Money", "1 Class", "2 Class", "3 Class"], 1,
         ["1 Lectures", "1 Class"]),
        # The newest first, with the parts of the course pinned to its foot.
        (["5 Money", "4 Trade", "3 Demand", "2 Supply", "1 Intro",
          "Part 1: Syllabus", "Part 2: Assessment"], 4, ["4 Trade"]),
        (["Week 0: Welcome", "5 Rents", "4 March on Rome", "3 Growth", "2 Supply",
          "1 Intro", "Week 6: Exam"], 4, ["4 March on Rome"]),
        (["Week 0: Induction", "Week 5", "Week 4", "Reading Week", "Week 2",
          "Week 6: Exam"], 3, ["Reading Week"]),
        (["Week 0: Welcome", "4 Markets", "3 Quizzes", "2 Workshops", "1 Intro"],
         3, ["3 Quizzes"]),
        (["Week 0: Welcome", "4 Markets", "3 Quizzes", "2 Workshops", "1 Intro",
          "Week 5: Exam"], 2, ["2 Workshops"]),
        # A list of its own, whatever stands around it.
        (["1 Intro", "2 Trade", "Week 3", "Week 4", "1 Seminar", "2 Seminar",
          "3 Seminar", "4 Seminar", "Overview (Weeks 1-4)"], 3,
         ["Week 3", "3 Seminar", "Overview (Weeks 1-4)"]),
        (["Week 0: Induction", "3 Seminar", "2 Seminar", "1 Seminar", "Lecture 3",
          "Lecture 2", "Lecture 1"], 2, ["2 Seminar", "Lecture 2"]),
        (["Lecture 1", "Lecture 2", "Lecture 3", "1 Seminar", "2 Seminar",
          "3 Seminar", "Week 5: Exam"], 2, ["Lecture 2", "2 Seminar"]),
        # An overview does not say where the list has got to.
        (["1 Introduction", "Overview (Weeks 1-4)", "2 Projects", "3 Trade",
          "4 Growth"], 2, ["Overview (Weeks 1-4)", "2 Projects"]),
        (["1 Introduction", "2 Projects", "Overview (Weeks 1-4)", "3 Trade",
          "4 Growth"], 2, ["2 Projects", "Overview (Weeks 1-4)"]),
        (["Overview (Weeks 2-4)", "1 Intro", "2 Quizzes", "3 Projects",
          "4 Trade"], 3, ["Overview (Weeks 2-4)", "3 Projects"]),
        (["Module 1 (Weeks 1-4)", "1 March on Rome", "2 Trade", "3 Supply",
          "4 Markets"], 1, ["Module 1 (Weeks 1-4)", "1 March on Rome"]),
        # One of weeks that have no other section does.
        (["Weeks 1-2: Intro", "Reading Week", "Week 4"], 3, ["Reading Week"]),
        # Beside its own week, with another above it.
        (["Week 3", "3 Workshop", "2 Trade", "Week 1"], 3,
         ["Week 3", "3 Workshop"]),
        (["Week 1", "2 Workshop", "Week 2", "2 Tutorial", "Week 3"], 2,
         ["2 Workshop", "Week 2", "2 Tutorial"]),
        # A subject is for the week its number gives, also a second one, and
        # wherever it stands.
        (["Week 1", "3 Trade", "Week 5", "Week 6", "3 Revision"], 3,
         ["3 Trade", "3 Revision"]),
        (["Week 1", "Week 2", "3 Workshop", "Week 3", "Week 4", "3 Revision"], 3,
         ["3 Workshop", "Week 3", "3 Revision"]),
        # One of several weeks has room for each of them.
        (["Module 1 (Weeks 1-4)", "Week 1", "2 Trade", "Week 3", "Week 4"], 2,
         ["Module 1 (Weeks 1-4)", "2 Trade"]),
        (["Module 1 (Weeks 1-4)", "1 Supply", "2 Trade", "3 March on Rome",
          "4 Markets"], 3, ["Module 1 (Weeks 1-4)", "3 March on Rome"]),
        # Not a list of its own, but what every week has.
        (["Week 1", "1 Lecture", "2 Reading", "3 Notes", "Week 2", "1 Lecture",
          "2 Reading", "3 Notes", "Week 3", "1 Lecture", "2 Reading", "3 Notes"],
         2, ["Week 2", "2 Reading"]),
        # Only in those weeks, and only what goes on from 1.
        (["1 Intro", "2 Supply", "3 Growth", "Week 4", "1 Theory", "2 Practice",
          "Week 5", "1 Theory", "2 Practice"], 3, ["3 Growth"]),
        (["1 Intro", "2 Supply", "3 Growth", "Week 4", "1 Theory", "2 Practice",
          "Week 5", "1 Theory", "2 Practice"], 2, ["2 Supply"]),
        (["Week 1", "1 Theory", "2 Practice", "Week 2", "1 Theory", "2 Practice",
          "1 Seminar", "2 Seminar"], 2, ["Week 2", "2 Practice", "2 Seminar"]),
        (["Week 1", "1 Theory", "Week 2", "1 Theory", "3 Growth", "4 Trade"], 3,
         ["3 Growth"]),
        # And not two lists of the course, or what goes with a week.
        (["Week 0: Welcome", "1 Intro", "Week 1: Seminar", "1 Workshop",
          "2 Supply", "3 Demand"], 3, ["3 Demand"]),
        (["Week 0: Welcome", "1 Start", "Week 1: Supply", "1 Tutorial",
          "Week 2: Demand", "2 Tutorial"], 1,
         ["1 Start", "Week 1: Supply", "1 Tutorial"]),
        (["Lecture 1", "Lecture 2", "Lecture 3", "1 Seminar", "2 Seminar",
          "3 Seminar", "Lecture 4", "1 Lab", "2 Lab", "3 Lab"], 2,
         ["Lecture 2", "2 Seminar", "2 Lab"]),
        # Nor in the parts of a course, which number their weeks.
        (["Part 1: Lectures", "1 Supply", "2 Demand", "3 Markets",
          "Part 2: Seminars", "1 Supply seminar", "2 Demand seminar",
          "3 Markets seminar"], 3, ["3 Markets", "3 Markets seminar"]),
        # The last of a list, with another that begins at its second.
        (["1 Variables", "2 Functions", "3 Collections", "4 Exceptions",
          "5 Unit Tests", "2 Lab: Functions", "3 Lab: Collections"], 5,
         ["5 Unit Tests"]),
        # Also past a reading week that takes a number of its own.
        (["Topic 1", "Topic 2", "Topic 3", "Reading Week", "5 Rents", "6 Taxes"],
         5, ["5 Rents"]),
        (["Topic 1", "Topic 2", "Topic 3", "Reading Week", "5 Rents", "6 Taxes"],
         4, ["Reading Week"]),
        (["Topic 1", "Topic 2", "Topic 3", "Reading Week", "4 Rents", "5 Taxes"],
         4, ["4 Rents"]),
        # And past a title that reads as a date.
        (["Topic 1", "Topic 2", "Topic 3", "4 March on Rome", "5 Taxes"], 4,
         ["4 March on Rome"]),
        (["Topic 1", "Topic 2", "Topic 3", "4 March on Rome", "5 Taxes"], 5,
         ["5 Taxes"]),
        (["1 Supply", "2 March on Rome", "Lecture 3", "Lecture 4"], 2,
         ["2 March on Rome"]),
        (["Topic 1", "Topic 2", "Topic 3", "4 March on Rome"], 4, []),
        (["1 Trade", "2 Growth", "3 March on Rome"], 3, ["3 March on Rome"]),
        (["3 Trade", "2 March on Rome", "1 Intro"], 2, ["2 March on Rome"]),
        # Several of those in a row, and what may be counted after them. In a
        # course that numbers its sections another way they are two dates.
        (["2 Trade", "3 March on Rome", "4 May Fourth", "5 Growth"], 4,
         ["4 May Fourth"]),
        (["Week 2", "3 October lecture moved", "4 October lecture moved",
          "Week 5"], 3, []),
        (["1 Intro", "2 Trade", "3 October at 9am", "4 Money"], 3, []),
        (["1 Intro", "2 Trade", "3 October from 9 to 11", "4 Money"], 3, []),
        (["1 Supply", "2 Trade", "3 March on Rome", "4 Projects", "5 Workshops"],
         5, ["5 Workshops"]),
        (["Lecture 1", "Lecture 2", "Reading Week", "4 Workshops"], 4,
         ["4 Workshops"]),
        # Right below the section it goes with, numbered another way.
        (["Lecture 1: Intro", "Lecture 2: Supply", "2 Workshop",
          "Lecture 3: Trade"], 2, ["Lecture 2: Supply", "2 Workshop"]),
        (["Lecture 2: Supply", "2 Workshop", "Lecture 1: Intro", "1 Seminar"], 1,
         ["Lecture 1: Intro", "1 Seminar"]),
        (["Week 1", "1 Class discussion", "Week 2"], 1,
         ["Week 1", "1 Class discussion"]),
        (["Lecture 1", "1 Workshop", "1 Tutorial", "Lecture 2"], 1,
         ["Lecture 1", "1 Workshop", "1 Tutorial"]),
        (["Week 3", "2 Workshop", "Week 2", "Week 1"], 2,
         ["2 Workshop", "Week 2"]),
        (["Week 1", "Week 2", "Week 3", "3 Quizzes"], 3, ["Week 3"]),
        (["Week 1", "Week 2", "Week 3", "3 problem sets", "Week 4"], 3, ["Week 3"]),
        # A whole date, or the first of several days, is nobody's week.
        (["1 Intro", "2 Trade", "3 October - 9 October", "4 Money"], 3, []),
        (["1 Intro", "2 Trade", "3 October 2026", "4 Money"], 3, []),
        (["1 Intro", "2 Trade", "3 octobre au 9 octobre", "4 Money"], 3, []),
        (["1 Intro", "2 Trade", "3 de octubre de 2026", "4 Money"], 3, []),
        (["1 Intro", "2 Trade", "3 Oct. 2026", "4 Money"], 3, []),
        (["1 Intro", "2 Trade", "3 October and 4 October", "4 Money"], 3, []),
        (["1 Intro", "2 Trade", "3 October - October 9", "4 Money"], 3, []),
        (["Week 2", "3 Oct. - 9 Oct.", "Reading Week", "Week 4"], 3,
         ["Reading Week"]),
        (["1 Intro", "2 Trade", "3 October (2026)", "4 Money"], 3, []),
        (["1 Intro", "2 Trade", "3 October: no lecture", "4 Money"], 3, []),
        # And one further down is not.
        (["Week 1", "Week 2", "3 Markets", "Week 4", "3 Quizzes"], 3,
         ["3 Markets"]),
        (["Week 1", "Week 2", "3 Markets", "2 Readings", "Week 4"], 3,
         ["3 Markets"]),
        # What numbers most of the course is what says where a section is.
        (["Lecture 1", "Lecture 2", "3 Markets", "Lecture 4", "Week 5"], 3,
         ["3 Markets"]),
        # What plainly counts something is no week in any place.
        (["1 Prices", "2 Trade", "Reading Week", "3 assignments due Friday",
          "4 Markets"], 3, ["Reading Week"]),
        (["1 Prices", "2 Trade", "Reading Week", "3 hours per week",
          "4 Markets"], 3, ["Reading Week"]),
        (["1 Prices", "2 Trade", "3 hours per week", "4 Markets"], 3, []),
        (["1 Prices", "2 Trade", "3 essays due Friday", "4 Markets"], 3, []),
        (["Week 2", "3 students per group", "Week 4"], 3, []),
        (["Week 2", "3 Students per group", "Week 4"], 3, []),
        (["Week 2", "3 quizzes due Friday evening", "Week 4"], 3, []),
        (["Week 2", "3 worksheets available for download", "Week 4"], 3, []),
        (["Week 2", "3 essays left to submit", "Week 4"], 3, []),
        # In a course without capitals such words may be a title.
        (["1 markets", "2 earnings per share", "3 growth"], 2,
         ["2 earnings per share"]),
        (["1 markets", "2 taxes due to the state", "3 growth"], 2,
         ["2 taxes due to the state"]),
        (["1 The New Left", "2 The New Right"], 1, ["1 The New Left"]),
        (["1 the new left", "2 conservatism", "3 liberalism"], 1,
         ["1 the new left"]),
        (["1 Intro", "3 Assignments Due", "Week 4"], 3, []),
        (["1 Intro", "2 Natural Resources Remaining", "3 Trade"], 2,
         ["2 Natural Resources Remaining"]),
        # And what may be, one that nothing in the course leads to.
        (["Week 1", "Week 2", "Week 4", "3 Quizzes", "Week 5", "Week 6"], 3, []),
        (["Week 1", "Week 2", "Week 3", "5 Quizzes", "Week 4", "Week 6"], 5, []),
        (["Topic 1", "Topic 2", "Topic 3", "4 October holiday", "5 Quizzes"], 5,
         []),
        (["Week 1", "Week 2", "Week 3", "7 Tips for Essays"], 7, []),
        (["2 Quizzes", "Week 5", "Week 6", "Week 7"], 2, []),
        # The day after its month is no name of a week, seven days on or not.
        (["Week 2", "Week 3 October 12", "Week 4", "Week 9",
          "Week 10 November 30", "Week 11"], 3, ["Week 3 October 12"]),
        (["Week 2", "Week 3 October 12", "Week 4", "Week 9",
          "Week 10 November 30", "Week 11"], 10, ["Week 10 November 30"]),
        # Nor are two days a week apart that are in two months.
        (["1 Intro", "Week 2 October", "3 Trade", "4 Demand", "Week 9 December",
          "10 Revision"], 4, ["4 Demand"]),
        # Weeks named for days, the newest first.
        (["Week 24 November", "Week 17 November", "Week 10 November"], 17, []),
        (["Week 7 November", "Week 31 October"], 7, []),
        (["Week 24 juin", "Week 1 juillet"], 1, []),
        (["Week 29 December", "Week 5 January"], 5, []),
        (["Week 26 February", "Week 4 March"], 4, []),
        (["Week 26 February", "Week 5 March"], 5, []),
        (["Week 10 October", "Week 24 October"], 24, []),
        # Three weeks by the figures, and five months by the names.
        (["Week 1 September", "2 Supply", "3 Demand", "Week 22 February"], 3,
         ["3 Demand"]),
        (["Week 10 Jun", "Week 17 June"], 10, []),
        # Two numbers in no order do not make a course that numbers its
        # sections, and leave a course named by dates with no week 4.
        (["7 Tips for Essays", "4 Assignments", "Week 29 September",
          "Week 6 October", "Week 13 October"], 4, []),
    ])
    def test_names_are_read_beside_each_other(self, names, week, expected):
        sections = [_files(name, "a.pdf") for name in names]
        listed = [s["name"] for s in sections_matching_week(sections, week)]
        assert listed == expected
        best = find_best_section(sections, week)[2] or None
        assert (best in expected) if expected else best is None

    def test_a_part_is_for_the_week_it_is_in(self):
        """And not the one of the same name in another."""
        names = ["Week 1", "1 Theory", "2 Practice", "Week 2", "1 Theory",
                 "2 Practice", "Week 3", "1 Theory"]
        assert [
            sorted(weeks.numbers) if weeks else [] for weeks in course_weeks(names)
        ] == [[1], [1], [], [2], [], [2], [3], []]

    @pytest.mark.parametrize("months", [
        ("January", "Januar", "janvier", "enero", "gennaio", "januari"),
        ("February", "Feb", "f\u00e9vrier", "Februar", "febrero", "febbraio"),
        ("March", "Mar", "M\u00e4rz", "Maerz", "marzo", "maart"),
        ("April", "Apr", "avril", "abril", "aprile"),
        ("May", "Mai", "mayo", "maggio", "mei"),
        ("June", "Jun", "juin", "Juni", "junio", "giugno"),
        ("July", "Jul", "juillet", "Juli", "julio", "luglio"),
        ("August", "Aug", "ao\u00fbt", "agosto", "augustus"),
        ("September", "Sep", "Sept", "septembre", "septiembre", "settembre"),
        ("October", "Oct", "octobre", "Oktober", "Okt", "ottobre"),
        ("November", "Nov", "novembre", "noviembre"),
        ("December", "Dec", "d\u00e9cembre", "Dezember", "Dez", "diciembre", "dicembre"),
    ], ids=lambda months: months[0])
    def test_a_month_is_known_in_each_language(self, months):
        """By how it begins: two days a week apart name weeks for days."""
        for month in months:
            for other in months:
                names = [f"Week 10 {month}", f"Week 17 {other}"]
                assert course_weeks(names) == [None, None], names

    @pytest.mark.parametrize("course", [
        lambda n: [f"{i % 99 + 1} Markets" for i in range(n)],
        lambda n: [f"{i % 99 + 1} assignments due Friday" for i in range(n)]
        + [f"{i} Markets" for i in range(1, 60)],
        lambda n: [f"{i % 99 + 1} Markets" for i in range(n)]
        + [f"Week {i}" for i in range(1, 60)],
        # One settles the next, all the way up.
        lambda n: [f"{i} Markets" for i in range(1, 90)] + ["Week 90"] * n,
        lambda n: ["Reading Week"] * n + ["Week 1", "Week 3"],
        lambda n: [f"Week {i % 98 + 1}" if i % 2 else f"{i % 98 + 1} Markets"
                   for i in range(n)],
    ], ids=["numbered", "counts", "beside weeks", "one by one", "reading weeks",
            "in turn"])
    def test_a_course_takes_time_in_step_with_its_length(self, course):
        """Each section is looked at beside its neighbours. Looked for from
        every section anew, those took the square of the course's length: for
        four times as many sections, sixteen times as long."""
        def took(names):
            times = []
            for _ in range(2):
                started = time.process_time()
                course_weeks(names)
                times.append(time.process_time() - started)
            return min(times)

        assert took(course(4000)) < 8 * took(course(1000)) + 0.3

    @pytest.mark.parametrize(("names", "week", "best"), [
        # The week's own, before one numbered as something else.
        (["Topic 3", "Week 3"], 3, "Week 3"),
        (["3 Markets", "Week 3 tutorial"], 3, "Week 3 tutorial"),
        # Either, before one that takes the week in among others.
        (["Course readings: weeks 1-10", "Topic 3"], 3, "Topic 3"),
        (["Revision for the exam: weeks 1-10", "Weeks 3-4: Trade"], 3,
         "Weeks 3-4: Trade"),
        # The first of two that are alike.
        (["Week 2", "3 Supply", "3 Demand", "Week 4"], 3, "3 Supply"),
    ])
    def test_the_one_a_summary_takes(self, names, week, best):
        sections = [_files(name, "a.pdf") for name in names]
        assert find_best_section(sections, week)[2] == best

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
    # However it says so, and "weekend" does not.
    (3, "Wk 3 - Elasticity", "Wk 3 - Elasticity"),
    (3, "3 - Weekend workshop", "Week 3 - 3 - Weekend workshop"),
    (4, "Week 3 (moved from week 4)", "Week 4 - Week 3 (moved from week 4)"),
    ("6", "Reading Week", "Week 6 - Reading Week"),
    ("6", "", "Week 6"),
    # Asked for by name: there is no week to put in front of it.
    ("revision", "Revision and Exam Preparation", "Revision and Exam Preparation"),
])
def test_a_heading_says_the_week_once(week, name, heading):
    assert week_heading(week, name) == heading
