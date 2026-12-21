"""Tests for course content traversal and material discovery."""

import re
import urllib.parse

import pytest

from worsaga.config import MoodleConfig
from worsaga.materials import (
    _sanitize_filename,
    _token_free_url_key,
    build_course_contents,
    extract_materials,
    extract_week_number,
    get_section_materials,
    match_section,
    search_course_content,
)


# ── Fixtures: realistic Moodle section data ──────────────────────


def _make_file(filename, mimetype="application/pdf", size=1024, ftype="file"):
    return {
        "type": ftype,
        "filename": filename,
        "fileurl": f"https://moodle.example.com/pluginfile.php/0/{filename}",
        "filesize": size,
        "mimetype": mimetype,
        "timemodified": 1700000000,
    }


SAMPLE_SECTIONS = [
    {
        "id": 100,
        "name": "General",
        "section": 0,
        "modules": [
            {
                "id": 1001,
                "name": "Course Handbook",
                "modname": "resource",
                "url": "https://moodle.example.com/mod/resource/view.php?id=1001",
                "contents": [_make_file("handbook.pdf", size=5000)],
            },
            {
                "id": 1002,
                "name": "Useful Links",
                "modname": "url",
                "url": "https://moodle.example.com/mod/url/view.php?id=1002",
                # no contents array — this is a URL module
            },
        ],
    },
    {
        "id": 101,
        "name": "Week 1: Introduction to Economics",
        "section": 1,
        "modules": [
            {
                "id": 1010,
                "name": "Lecture Slides",
                "modname": "resource",
                "url": "https://moodle.example.com/mod/resource/view.php?id=1010",
                "contents": [
                    _make_file("week1_slides.pdf", size=2048000),
                ],
            },
            {
                "id": 1011,
                "name": "Seminar Notes",
                "modname": "resource",
                "url": "https://moodle.example.com/mod/resource/view.php?id=1011",
                "contents": [
                    _make_file("week1_seminar.pdf", size=512000),
                ],
            },
            {
                "id": 1012,
                "name": "Weekly Quiz",
                "modname": "quiz",
                "url": "https://moodle.example.com/mod/quiz/view.php?id=1012",
                # quiz modules typically have no contents
            },
        ],
    },
    {
        "id": 102,
        "name": "Week 2: Supply and Demand",
        "section": 2,
        "modules": [
            {
                "id": 1020,
                "name": "Lecture Slides",
                "modname": "resource",
                "url": "https://moodle.example.com/mod/resource/view.php?id=1020",
                "contents": [
                    _make_file("week2_slides.pdf", size=3000000),
                    _make_file("week2_extra.pdf", size=100000),
                ],
            },
            {
                "id": 1021,
                "name": "Supplementary Reading",
                "modname": "folder",
                "url": "https://moodle.example.com/mod/folder/view.php?id=1021",
                "contents": [
                    _make_file("reading1.pdf"),
                    _make_file("reading2.pdf"),
                ],
            },
        ],
    },
    {
        "id": 103,
        "name": "Week 10: Revision",
        "section": 10,
        "modules": [
            {
                "id": 1030,
                "name": "Revision Pack",
                "modname": "resource",
                "contents": [_make_file("revision.pdf")],
            },
        ],
    },
]

COURSE_ID = 42


# ── extract_week_number ──────────────────────────────────────────


class TestExtractWeekNumber:
    @pytest.mark.parametrize(
        "name, expected",
        [
            ("Week 1: Introduction", 1),
            ("Week 01 - Lecture notes", 1),
            ("week 12", 12),
            ("Wk 3", 3),
            ("wk3", 3),
            ("Topic 5: Markets", 5),
            ("Session 7", 7),
            ("Lecture 4 slides", 4),
            ("Week 10: Revision", 10),
        ],
    )
    def test_extracts_number(self, name, expected):
        assert extract_week_number(name) == expected

    @pytest.mark.parametrize(
        "name",
        [
            "General",
            "Course Information",
            "",
            "Assessment Overview",
        ],
    )
    def test_returns_none_for_no_match(self, name):
        assert extract_week_number(name) is None


# ── match_section ────────────────────────────────────────────────


class TestMatchSection:
    def test_int_does_not_match_plain_section_number_without_week_label(self):
        section = {"name": "General", "section": 0}
        assert match_section(section, 0) is False
        assert match_section(section, 1) is False

    def test_int_matches_extracted_week(self):
        section = {"name": "Week 1: Introduction", "section": 1}
        assert match_section(section, 1) is True

    def test_int_uses_week_label_not_raw_section_index(self):
        section = {"name": "Week 3: Markets", "section": 5}
        assert match_section(section, 3) is True
        assert match_section(section, 5) is False

    def test_numeric_query_ignores_unrelated_section_slot(self):
        section = {"name": "Using Generative AI", "section": 1}
        assert match_section(section, 1) is False
        assert match_section(section, "1") is False

    def test_string_numeric_treated_as_int(self):
        section = {"name": "Week 2: Supply", "section": 2}
        assert match_section(section, "2") is True

    def test_string_substring_match(self):
        section = {"name": "Week 1: Introduction to Economics", "section": 1}
        assert match_section(section, "Introduction") is True
        assert match_section(section, "introduction") is True  # case insensitive
        assert match_section(section, "Revision") is False

    def test_no_match(self):
        section = {"name": "General", "section": 0}
        assert match_section(section, 99) is False
        assert match_section(section, "Nonexistent") is False


# ── extract_materials ────────────────────────────────────────────


class TestExtractMaterials:
    def test_extracts_files_from_resource_modules(self):
        materials = extract_materials(SAMPLE_SECTIONS, COURSE_ID)
        filenames = [m["file_name"] for m in materials]
        assert "handbook.pdf" in filenames
        assert "week1_slides.pdf" in filenames
        assert "week2_extra.pdf" in filenames

    def test_extracts_url_modules_without_contents(self):
        materials = extract_materials(SAMPLE_SECTIONS, COURSE_ID)
        url_records = [m for m in materials if m["module_name"] == "Useful Links"]
        assert len(url_records) == 1
        assert url_records[0]["module_type"] == "url"
        assert url_records[0]["file_name"] == ""

    def test_skips_non_file_content_types(self):
        """Content entries with type='content' (HTML body) should be skipped."""
        sections = [
            {
                "id": 200,
                "name": "Test",
                "section": 0,
                "modules": [
                    {
                        "id": 2001,
                        "name": "A Page",
                        "modname": "page",
                        "contents": [
                            {"type": "content", "filename": "index.html", "fileurl": ""},
                            _make_file("attachment.pdf"),
                        ],
                    },
                ],
            },
        ]
        materials = extract_materials(sections, COURSE_ID)
        assert len(materials) == 1
        assert materials[0]["file_name"] == "attachment.pdf"

    def test_record_structure(self):
        materials = extract_materials(SAMPLE_SECTIONS, COURSE_ID)
        rec = next(m for m in materials if m["file_name"] == "week1_slides.pdf")
        assert rec["course_id"] == COURSE_ID
        assert rec["section_name"] == "Week 1: Introduction to Economics"
        assert rec["section_num"] == 1
        assert rec["module_name"] == "Lecture Slides"
        assert rec["module_type"] == "resource"
        assert rec["file_size"] == 2048000
        assert rec["mime_type"] == "application/pdf"
        assert rec["dedupe_key"].startswith("1010:week1_slides.pdf:")
        assert "/pluginfile.php/0/week1_slides.pdf" in rec["dedupe_key"]

    def test_no_view_url_without_base_url(self):
        materials = extract_materials(SAMPLE_SECTIONS, COURSE_ID)
        assert "view_url" not in materials[0]

    def test_view_url_with_base_url(self):
        base = "https://moodle.example.com"
        materials = extract_materials(SAMPLE_SECTIONS, COURSE_ID, base_url=base)
        rec = next(m for m in materials if m["file_name"] == "week1_slides.pdf")
        assert rec["view_url"] == f"{base}/mod/resource/view.php?id=1010"

    def test_view_url_for_url_module(self):
        base = "https://moodle.example.com"
        materials = extract_materials(SAMPLE_SECTIONS, COURSE_ID, base_url=base)
        url_rec = next(m for m in materials if m["module_name"] == "Useful Links")
        assert url_rec["view_url"] == f"{base}/mod/url/view.php?id=1002"

    def test_dedupe_suppresses_duplicates(self):
        """Same module+filename appearing twice should be deduped."""
        dup_file = _make_file("dup.pdf")
        sections = [
            {
                "id": 300,
                "name": "Section A",
                "section": 0,
                "modules": [
                    {"id": 3001, "name": "File", "modname": "resource", "contents": [dup_file]},
                ],
            },
            {
                "id": 301,
                "name": "Section B",
                "section": 1,
                "modules": [
                    {"id": 3001, "name": "File", "modname": "resource", "contents": [dup_file]},
                ],
            },
        ]
        with_dedupe = extract_materials(sections, COURSE_ID, dedupe=True)
        without_dedupe = extract_materials(sections, COURSE_ID, dedupe=False)
        assert len(with_dedupe) == 1
        assert len(without_dedupe) == 2

    def test_dedupe_keeps_same_filename_at_different_urls(self):
        """Same module+filename can still represent distinct folder files."""
        sections = [
            {
                "id": 300,
                "name": "Section A",
                "section": 0,
                "modules": [
                    {
                        "id": 3001,
                        "name": "Folder",
                        "modname": "folder",
                        "contents": [
                            {
                                **_make_file("slides.pdf"),
                                "fileurl": "https://moodle.example.com/pluginfile.php/0/a/slides.pdf",
                            },
                            {
                                **_make_file("slides.pdf"),
                                "fileurl": "https://moodle.example.com/pluginfile.php/0/b/slides.pdf",
                            },
                        ],
                    },
                ],
            },
        ]

        materials = extract_materials(sections, COURSE_ID, dedupe=True)

        assert len(materials) == 2
        assert len({m["dedupe_key"] for m in materials}) == 2

    def test_empty_sections(self):
        assert extract_materials([], COURSE_ID) == []

    def test_section_with_no_modules(self):
        sections = [{"id": 400, "name": "Empty", "section": 0, "modules": []}]
        assert extract_materials(sections, COURSE_ID) == []

    def test_folder_module_with_multiple_files(self):
        materials = extract_materials(SAMPLE_SECTIONS, COURSE_ID)
        folder_files = [m for m in materials if m["module_id"] == 1021]
        assert len(folder_files) == 2
        assert {m["file_name"] for m in folder_files} == {"reading1.pdf", "reading2.pdf"}


# ── The key a material is stored and compared under ──────────────


#: A credential-shaped value, assembled from pieces: the release audit
#: fails on a literal run of thirty-two hex characters in a tracked file.
KEY_SECRET = "0f1e" + "2d3c4b5a" * 3 + "6978"


def _key_as_it_was(url: str) -> str:
    """The key exactly as it used to be computed — the yardstick.

    Kept here rather than trusted from memory, because these keys are
    stored: a row written under one key and looked up under another is a
    material that silently "disappeared" and "reappeared".
    """
    parsed = urllib.parse.urlparse(str(url or ""))
    query = urllib.parse.urlencode([
        (key, value)
        for key, value in urllib.parse.parse_qsl(
            parsed.query, keep_blank_values=True,
        )
        if key.lower() not in {"token", "wstoken"}
    ])
    return urllib.parse.urlunparse(
        ("", "", parsed.path, "", query, "")
    ) or str(url or "")


class TestTokenFreeUrlKey:
    @pytest.mark.parametrize("url", [
        "https://moodle.example.com/pluginfile.php/0/week1_slides.pdf",
        "https://moodle.example.com/pluginfile.php/0/a.pdf?forcedownload=1",
        "https://moodle.example.com/pluginfile.php/0/a.pdf?forcedownload=1"
        f"&token={KEY_SECRET}",
        f"https://moodle.example.com/pluginfile.php/0/a.pdf?wstoken={KEY_SECRET}",
        "https://moodle.example.com/mod/url/view.php?id=1002",
        "https://moodle.example.com/mod/page/view.php?id=7#section-2",
        "https://moodle.example.com/",
        f"https://moodle.example.com/?token={KEY_SECRET}",
        # A link to a bare site root: no path, no query, and the one
        # ordinary shape that takes the fallback.
        "https://www.example.org",
        "https://www.example.org:8443",
        "HTTPS://WWW.Example.ORG",
        "http://127.0.0.1:8000",
        "www.example.org",
        "/pluginfile.php/0/relative.pdf",
        "mailto:tutor@example.org",
        "",
        # Root links that differ only past the host. Each is its own
        # link, and was its own key.
        "https://www.example.org#chapter1",
        "https://www.example.org#chapter2",
        "https://www.example.org#",
        "https://www.example.org?",
        "https://www.example.org;v=2",
        "#top",
    ])
    def test_an_ordinary_url_keeps_the_key_it_always_had(self, url):
        assert _token_free_url_key(url) == _key_as_it_was(url)

    @pytest.fixture
    def configured(self):
        # What building a client does: the token becomes recognisable.
        MoodleConfig(url="https://moodle.example.com", token=KEY_SECRET)

    @pytest.mark.parametrize("url,front", [
        (f"https://www.example.org?token={KEY_SECRET}", "https://www.example.org"),
        (f"https://www.example.org?wstoken={KEY_SECRET}&token={KEY_SECRET}",
         "https://www.example.org"),
        (f"https://www.example.org?token={KEY_SECRET}#top",
         "https://www.example.org"),
        (f"https://www.example.org#access_token={KEY_SECRET}",
         "https://www.example.org"),
        (f"https://reader:{KEY_SECRET}@www.example.org",
         "https://www.example.org"),
        (f"https://{KEY_SECRET}@www.example.org:8443?token={KEY_SECRET}",
         "https://www.example.org:8443"),
        (f"?token={KEY_SECRET}", ""),
        (f"#{KEY_SECRET}", ""),
        # Path parameters, which the parser sets aside from the path.
        (f";token={KEY_SECRET}", ""),
        (f"https://www.example.org;token={KEY_SECRET}", "https://www.example.org"),
        (f"https://u;x:y@www.example.org;sesskey={KEY_SECRET}",
         "https://www.example.org"),
        # Names other than the two Moodle's own file URLs use.
        (f"https://www.example.org?access_token={KEY_SECRET}",
         "https://www.example.org"),
        (f"https://www.example.org?sesskey={KEY_SECRET}", "https://www.example.org"),
        (f"https://www.example.org?X-Api-Token={KEY_SECRET}",
         "https://www.example.org"),
        # And the same names behind percent-escapes.
        (f"https://www.example.org?%74oken={KEY_SECRET}", "https://www.example.org"),
        (f"https://www.example.org?%2574oken={KEY_SECRET}",
         "https://www.example.org"),
        (f"https://www.example.org?access_%2574oken={KEY_SECRET}",
         "https://www.example.org"),
        # A host that is the credential leaves nothing to keep at all.
        (f"https://{KEY_SECRET}.example.org?token=x", ""),
    ])
    def test_a_url_that_is_only_a_credential_is_not_its_own_key(
        self, configured, url, front,
    ):
        """No path, and no query once the token is dropped.

        That described a bare site root — and equally a root with nothing
        on it *but* a token, which is the case the raw-URL fallback handed
        back whole. What stands in for it is as much of the front of the
        link as is safe, and a tag derived from the whole of it.
        """
        assert KEY_SECRET in _key_as_it_was(url)        # the premise
        key = _token_free_url_key(url)
        assert re.fullmatch(re.escape(front) + r"~[0-9a-f]{16}", key), key
        assert KEY_SECRET not in urllib.parse.unquote(urllib.parse.unquote(key))
        assert _token_free_url_key(url) == key          # stable

    def test_links_that_differ_only_in_what_was_left_out_stay_apart(
        self, configured,
    ):
        """One key each, or one of them silently replaces the other."""
        links = [
            f"https://www.example.org?token={KEY_SECRET}",
            f"https://www.example.org?token={KEY_SECRET}#top",
            f"https://www.example.org?token={KEY_SECRET}#end",
            f"https://www.example.org#access_token={KEY_SECRET}",
            f"https://reader:{KEY_SECRET}@www.example.org",
            f"https://writer:{KEY_SECRET}@www.example.org",
            "https://www.example.org",
            "https://www.example.org#chapter1",
            "https://www.example.org#chapter2",
        ]
        assert len({_token_free_url_key(link) for link in links}) == len(links)

    @pytest.mark.parametrize("url,key", [
        (f"https://moodle.example.com/mod/url/view.php?id=5&access_token={KEY_SECRET}",
         "/mod/url/view.php?id=5"),
        (f"https://moodle.example.com/mod/url/view.php?sesskey={KEY_SECRET}&id=5",
         "/mod/url/view.php?id=5"),
        (f"https://moodle.example.com/mod/url/view.php?id=5&%2574oken={KEY_SECRET}",
         "/mod/url/view.php?id=5"),
        (f"https://moodle.example.com/mod/url/view.php?id=5&+wstoken={KEY_SECRET}",
         "/mod/url/view.php?id=5"),
        (f"https://moodle.example.com/a.pdf?X-Amz-Security-Token={KEY_SECRET}&v=2",
         "/a.pdf?v=2"),
        (f"https://moodle.example.com/a.pdf;token={KEY_SECRET}?v=2", "/a.pdf?v=2"),
    ])
    def test_a_credential_under_any_of_its_names_is_dropped_from_the_key(
        self, url, key,
    ):
        """The names the output boundary strips, at any depth of escaping."""
        assert KEY_SECRET in _key_as_it_was(url) or ";" in url   # the premise
        assert _token_free_url_key(url) == key

    @pytest.mark.parametrize("url", [
        "https://moodle.example.com/mod/url/view.php?id=5&tokens=3",
        "https://moodle.example.com/mod/url/view.php?id=5&tokenise=1",
        "https://moodle.example.com/mod/url/view.php?key=abc&session=9",
    ])
    def test_a_name_that_only_resembles_one_is_kept(self, url):
        """Guards the guard."""
        assert _token_free_url_key(url) == _key_as_it_was(url)

    #: Links the standard library will not parse, or cannot re-encode. The
    #: first is the one whose complaint quotes the authority, user-info
    #: and all.
    UNREADABLE = [
        f"https://reader:{KEY_SECRET}@cdn\u2100example.invalid/f",
        "http://[::1/notes",
        "https://moodle.example.com/x?\ud800=1&id=2",
        f"https://moodle.example.com/x?id=2&n\udcffme={KEY_SECRET}",
    ]

    @pytest.mark.parametrize("url", UNREADABLE)
    def test_a_link_that_cannot_be_read_gets_an_opaque_key(self, url):
        """Never an exception: one bad link is not the whole course's."""
        key = _token_free_url_key(url)
        assert re.fullmatch(r"~[0-9a-f]{16}", key), key
        assert _token_free_url_key(url) == key

    def test_unreadable_links_are_still_told_apart(self):
        keys = {_token_free_url_key(url) for url in self.UNREADABLE}
        assert len(keys) == len(self.UNREADABLE)

    @pytest.mark.parametrize("url", [None, 0, 12, 3.5, ["a"], {"a": 1}, b"x"])
    def test_a_value_that_is_not_text_is_keyed_without_complaint(self, url):
        assert isinstance(_token_free_url_key(url), str)

    def test_one_unreadable_link_does_not_end_the_listing(self):
        """Through both builders, among links that are perfectly fine."""
        sections = [{
            "id": 300, "name": "General", "section": 0,
            "modules": [
                {
                    "id": 3001, "name": "Mistyped link", "modname": "url",
                    "url": self.UNREADABLE[0],
                },
                {
                    "id": 3002, "name": "Handout", "modname": "resource",
                    "contents": [{
                        **_make_file("handout.pdf"),
                        "fileurl": self.UNREADABLE[1],
                    }],
                },
                {
                    "id": 3003, "name": "Reading list", "modname": "url",
                    "url": "https://www.example.org/reading",
                },
            ],
        }]
        materials = extract_materials(sections, COURSE_ID)
        assert [m["module_id"] for m in materials] == [3001, 3002, 3003]
        assert materials[2]["dedupe_key"] == "3003::/reading"
        contents = build_course_contents(sections, COURSE_ID)
        assert len(contents[0]["modules"]) == 3
        for key in [m["dedupe_key"] for m in materials]:
            assert KEY_SECRET not in key

    def test_no_stored_key_carries_the_token_of_a_root_link(self):
        """Through both builders, which is where the key is actually made."""
        sections = [{
            "id": 300, "name": "General", "section": 0,
            "modules": [
                {
                    "id": 3001, "name": "Reading list", "modname": "url",
                    "url": f"https://www.example.org?token={KEY_SECRET}",
                },
                {
                    "id": 3002, "name": "Handout", "modname": "resource",
                    "contents": [{
                        **_make_file("handout.pdf"),
                        "fileurl": f"https://files.example.org?token={KEY_SECRET}",
                    }],
                },
            ],
        }]
        keys = [m["dedupe_key"] for m in extract_materials(sections, COURSE_ID)]
        keys += [
            file["dedupe_key"]
            for section in build_course_contents(sections, COURSE_ID)
            for module in section["modules"]
            for file in module.get("files", [])
        ]
        assert len(keys) == 3
        assert re.fullmatch(r"3001::https://www\.example\.org~[0-9a-f]{16}", keys[0])
        assert re.fullmatch(
            r"3002:handout\.pdf:https://files\.example\.org~[0-9a-f]{16}", keys[1],
        )
        assert keys[2] == keys[1]
        assert KEY_SECRET not in "".join(keys)

    def test_two_root_links_in_one_module_still_get_two_keys(self):
        """Guards the guard: the fallback must still tell hosts apart."""
        assert _token_free_url_key("https://a.example.org") != (
            _token_free_url_key("https://b.example.org")
        )


# ── get_section_materials ────────────────────────────────────────


class TestGetSectionMaterials:
    def test_week_1_by_number(self):
        mats = get_section_materials(SAMPLE_SECTIONS, COURSE_ID, 1)
        assert all(m["section_num"] == 1 for m in mats)
        filenames = [m["file_name"] for m in mats]
        assert "week1_slides.pdf" in filenames
        assert "week1_seminar.pdf" in filenames

    def test_week_2_by_string(self):
        mats = get_section_materials(SAMPLE_SECTIONS, COURSE_ID, "2")
        assert all(m["section_num"] == 2 for m in mats)

    def test_by_name_substring(self):
        mats = get_section_materials(SAMPLE_SECTIONS, COURSE_ID, "Supply")
        assert len(mats) > 0
        assert all("Supply" in m["section_name"] for m in mats)

    def test_no_match_returns_empty(self):
        assert get_section_materials(SAMPLE_SECTIONS, COURSE_ID, 99) == []

    def test_week_10_does_not_match_week_1(self):
        """Ensure 'Week 10' is not confused with week 1."""
        mats_1 = get_section_materials(SAMPLE_SECTIONS, COURSE_ID, 1)
        mats_10 = get_section_materials(SAMPLE_SECTIONS, COURSE_ID, 10)
        names_1 = {m["section_name"] for m in mats_1}
        names_10 = {m["section_name"] for m in mats_10}
        assert "Week 10: Revision" not in names_1
        assert "Week 10: Revision" in names_10

    def test_base_url_propagated(self):
        base = "https://moodle.example.com"
        mats = get_section_materials(SAMPLE_SECTIONS, COURSE_ID, 1, base_url=base)
        assert all("view_url" in m for m in mats)


# ── search_course_content ────────────────────────────────────────


class TestSearchCourseContent:
    @pytest.mark.parametrize("url,shown", [
        ("https://www.example.org/reading?week=2",
         "https://www.example.org/reading?week=2"),
        ("https://www.example.org/a%20b?next=%2Fmy%2F",
         "https://www.example.org/a%20b?next=%2Fmy%2F"),
        (f"https://moodle.example.com/mod/url/view.php?id=5&token={KEY_SECRET}",
         "https://moodle.example.com/mod/url/view.php?id=5&token=***"),
        (f"https://moodle.example.com/mod/url/view.php?id=5&%74oken={KEY_SECRET}",
         ""),
        ("https://moodle.example.com/mod/url/view.php?next="
         + urllib.parse.quote(f"/x?wstoken={KEY_SECRET}", safe=""),
         "https://moodle.example.com/mod/url/view.php?next=%2Fx%3Fwstoken%3D***"),
        ("https://moodle.example.com/mod/url/view.php?next="
         + urllib.parse.quote(
             urllib.parse.quote(f"/x?ws%74oken={KEY_SECRET}", safe=""), safe="",
         ), ""),
    ])
    def test_a_module_link_is_scrubbed_like_every_other_link_field(
        self, url, shown,
    ):
        """Copied through as it came, while the other link fields were not."""
        sections = [{
            "id": 1, "name": "General", "section": 0,
            "modules": [{"id": 9, "name": "Reading", "modname": "url", "url": url}],
        }]
        (result,) = search_course_content(sections, "reading")
        assert result["module_url"] == shown

    def test_search_by_module_name(self):
        results = search_course_content(SAMPLE_SECTIONS, "Lecture Slides")
        assert len(results) == 2  # Week 1 + Week 2 both have "Lecture Slides"

    def test_search_by_section_name_returns_all_modules(self):
        results = search_course_content(SAMPLE_SECTIONS, "Introduction")
        # "Week 1: Introduction to Economics" matches — all its modules returned
        module_names = {r["module_name"] for r in results}
        assert "Lecture Slides" in module_names
        assert "Seminar Notes" in module_names
        assert "Weekly Quiz" in module_names

    def test_search_case_insensitive(self):
        results = search_course_content(SAMPLE_SECTIONS, "lecture slides")
        assert len(results) == 2

    def test_search_no_match(self):
        assert search_course_content(SAMPLE_SECTIONS, "Nonexistent") == []

    def test_search_deduplicates_module_ids(self):
        """A module matching both section and module name should appear once."""
        sections = [
            {
                "id": 500,
                "name": "Slides Overview",
                "section": 0,
                "modules": [
                    {"id": 5001, "name": "Slides Pack", "modname": "resource", "url": ""},
                ],
            },
        ]
        results = search_course_content(sections, "Slides")
        assert len(results) == 1

    def test_search_result_structure(self):
        results = search_course_content(SAMPLE_SECTIONS, "Handbook")
        assert len(results) == 1
        r = results[0]
        assert r["section_name"] == "General"
        assert r["section_num"] == 0
        assert r["module_id"] == 1001
        assert r["module_name"] == "Course Handbook"
        assert r["module_type"] == "resource"

    def test_empty_sections(self):
        assert search_course_content([], "anything") == []


class TestSanitizeFilename:
    """Names are made safe for Windows on every platform.

    A study pack built on Linux is routinely copied to a Windows machine
    afterwards, so a name that is only dangerous on arrival is worse than
    one that was never generated.
    """

    @pytest.mark.parametrize("name", [
        "lecture-1.pdf", "Week_3_Slides.pptx", "notes.tar.gz", "a.b.c",
        "_leading_underscore.txt", "trailing_underscore_.txt",
    ])
    def test_ordinary_names_are_unchanged(self, name):
        assert _sanitize_filename(name) == name

    @pytest.mark.parametrize("name,expected", [
        ("CON", "_CON"),
        ("con", "_con"),
        ("con.pdf", "_con.pdf"),
        ("CON.PDF", "_CON.PDF"),
        ("COM7.txt", "_COM7.txt"),
        ("lpt9", "_lpt9"),
        ("NUL.tar.gz", "_NUL.tar.gz"),
        ("aux", "_aux"),
        ("prn", "_prn"),
    ])
    def test_reserved_device_stems_are_neutralised(self, name, expected):
        # Reserved with any extension, and case-insensitively: opening
        # "con.pdf" on Windows talks to the console, not to a file.
        assert _sanitize_filename(name) == expected

    # Written as escapes rather than literals so this file stays ASCII
    # and reads identically whatever a reviewer's editor guesses.
    @pytest.mark.parametrize("name,expected", [
        ("COM\u00b9", "_COM\u00b9"),
        ("com\u00b2.pdf", "_com\u00b2.pdf"),
        ("LPT\u00b3.txt", "_LPT\u00b3.txt"),
        ("lpt\u00b9.tar.gz", "_lpt\u00b9.tar.gz"),
        ("Com\u00b3", "_Com\u00b3"),
    ])
    def test_superscript_device_stems_are_neutralised(self, name, expected):
        """Win32 folds superscript one/two/three to the ASCII digits.

        "COM<superscript one>" is COM1, and opening it talks to a serial
        port instead of creating a file. Those characters count as word
        characters to Python's regex, so they survive the substitution
        above and would otherwise walk past the reserved-name check.
        The prefix is what neutralises the name; the character itself is
        kept, because the name is still the name.
        """
        assert _sanitize_filename(name) == expected

    @pytest.mark.parametrize("name", [
        "connect.pdf", "console.txt", "com.txt", "com10.txt", "lpt0.txt",
        "nulls.csv",
        # A superscript anywhere but a device position is just a
        # character in a filename.
        "notes\u00b2.pdf", "x\u00b2-regression.pdf", "com1\u00b2.txt",
    ])
    def test_names_that_merely_start_like_a_device_are_left_alone(self, name):
        assert _sanitize_filename(name) == name

    @pytest.mark.parametrize("name,expected", [
        ("report.", "report"),
        ("report..", "report"),
        ("report .", "report_"),
        ("report. ", "report._"),
    ])
    def test_trailing_dots_are_stripped(self, name, expected):
        # Win32 discards trailing dots silently, so "report." and
        # "report" would be the same file there — a collision the
        # download reservation could not see coming.
        assert _sanitize_filename(name) == expected

    @pytest.mark.parametrize("name", ["", "...", ".", None])
    def test_never_returns_an_empty_string(self, name):
        # An empty name would make "directory / name" resolve to the
        # directory itself.
        assert _sanitize_filename(name) == "download"

    def test_fallback_is_per_call_site(self):
        assert _sanitize_filename("", fallback="week") == "week"
        assert _sanitize_filename("...", fallback="material") == "material"

    @pytest.mark.parametrize("name,expected", [
        ("../../etc/passwd", ".._.._etc_passwd"),
        ("a/b\\c", "a_b_c"),
        ("file:name?.txt", "file_name_.txt"),
        ("with spaces.pdf", "with_spaces.pdf"),
        ("   ", "___"),
    ])
    def test_separators_and_wildcards_still_become_underscores(
        self, name, expected,
    ):
        assert _sanitize_filename(name) == expected
