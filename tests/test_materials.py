"""Tests for course content traversal and material discovery."""

import copy
import json
import re
import urllib.parse
from unittest.mock import MagicMock

import pytest

from worsaga.client import DownloadError
from worsaga.config import MoodleConfig
from worsaga.demo import DEMO_BASE_URL, DemoMoodleClient
from worsaga.extraction import FILE_PRIORITY
from worsaga.materials import (
    _sanitize_filename,
    _token_free_url_key,
    build_course_contents,
    download_material,
    extract_material_content,
    extract_materials,
    get_section_materials,
    listed_raw_contents,
    match_section,
    search_course_content,
)
from worsaga.sections import get_downloadable_files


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


# ── match_section ────────────────────────────────────────────────


class TestAnActivityNamedAsMoodleSendsIt:
    def test_is_chosen_by_either_spelling(self):
        from worsaga.materials import extract_materials, select_material

        [material] = extract_materials([{
            "id": 1, "section": 1, "name": "Week 1", "modules": [{
                "id": 5, "modname": "resource", "name": "Q&amp;A",
                "contents": [{
                    "type": "file", "filename": "notes.pdf", "filesize": 1,
                    "fileurl": "https://moodle.example.com/pluginfile.php/1/n.pdf",
                }],
            }],
        }], 1)
        for asked in ("Q&A", "q&amp;a", "amp;", "notes"):
            assert select_material([material], match=asked) is material
        assert "amp;" not in repr(material)

    def test_a_spelling_moodle_did_not_send_finds_nothing_else(self):
        from worsaga.materials import extract_materials, select_material

        def _named(name, number):
            return {
                "id": number, "modname": "resource", "name": name,
                "contents": [{
                    "type": "file", "filename": f"{number}.pdf", "filesize": 1,
                    "fileurl": f"https://moodle.example.com/pluginfile.php/{number}",
                }],
            }

        questions, lab, coded = extract_materials([{
            "id": 1, "section": 1, "name": "Week 1", "modules": [
                _named("Q&A", 1), _named("Op Amp Lab", 2), _named("R&#38;D", 3),
            ],
        }], 1)
        assert select_material([questions, lab, coded], match="amp") is lab
        assert select_material([questions, lab, coded], match="r&#38;d") is coded
        assert select_material([questions, lab, coded], match="R&D") is coded

    def test_what_is_asked_for_is_not_taken_for_markup(self):
        from worsaga.materials import select_material

        named = [
            {"file_name": "a.pdf", "module_name": "List of exercises"},
            {"file_name": "b.pdf", "module_name": "List<T>"},
        ]
        assert select_material(named, match="List<T>", index=0) is named[1]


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

    @pytest.mark.parametrize(
        ("name", "weeks"),
        [
            ("Weeks 3-5: Trade", {3, 4, 5}),
            ("Weeks 3 to 5", {3, 4, 5}),
            ("Weeks 3 \u2013 4", {3, 4}),
            ("Weeks 3, 5", {3, 5}),
            ("Week 3-4", {3, 4}),
            ("Week 3/4: Growth", {3, 4}),
            ("Week 3 & 4", {3, 4}),
            ("Week 3 and 4", {3, 4}),
            # The dash sets off a title.
            ("Week 3 - 4 theories of the firm", {3}),
            ("Week 3: 5 forces", {3}),
        ],
    )
    def test_a_section_may_hold_several_weeks(self, name, weeks):
        section = {"name": name, "section": 1}
        assert {n for n in range(1, 13) if match_section(section, n)} == weeks

    def test_a_name_is_matched_as_the_course_page_shows_it(self):
        section = {"name": "Lists &amp; Trees", "section": 1}
        assert match_section(section, "lists & trees") is True
        assert match_section(section, "Lists &amp; Trees") is True
        assert match_section(section, "lists and trees") is False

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

    @pytest.mark.parametrize("size", ["42", None])
    def test_a_size_is_recorded_as_the_site_words_it(self, size):
        """What a sync and the index hold was recorded so. Worded another
        way, every such file would be news, and fetched again."""
        content = {**_make_file("notes.pdf"), "filesize": size}
        [record] = extract_materials([{
            "id": 1, "name": "Week 1", "section": 1, "modules": [
                {"id": 2, "name": "Notes", "modname": "resource",
                 "contents": [content]},
            ],
        }], COURSE_ID)
        assert record["file_size"] == size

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
        # A page routed by its fragment, with a query of its own there.
        "https://www.example.org#/reading?page=2&sort=new",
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
        (f"https://www.example.org?SessKey={KEY_SECRET}", "https://www.example.org"),
        (f"https://www.example.org?WSTOKEN={KEY_SECRET}", "https://www.example.org"),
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
        (f"https://moodle.example.com/a.pdf?Access_Token={KEY_SECRET}&v=2",
         "/a.pdf?v=2"),
        (f"https://moodle.example.com/a.pdf;token={KEY_SECRET}?v=2", "/a.pdf?v=2"),
    ])
    def test_a_credential_under_any_of_its_names_is_dropped_from_the_key(
        self, url, key,
    ):
        """Moodle's own four names, in any case, at any depth of escaping."""
        assert KEY_SECRET in _key_as_it_was(url) or ";" in url   # the premise
        assert _token_free_url_key(url) == key

    @pytest.mark.parametrize("url", [
        "https://moodle.example.com/mod/url/view.php?id=5&tokens=3",
        "https://moodle.example.com/mod/url/view.php?id=5&tokenise=1",
        "https://moodle.example.com/mod/url/view.php?key=abc&session=9",
        # Names that end in the word and are not Moodle's: how a paged
        # link says which page it is, and other services' own parameters.
        "https://www.example.org/list?pageToken=first",
        "https://www.example.org/list?nextPageToken=CAESBQ&max=50",
        "https://www.example.org/a.pdf?X-Api-Token=abc123&v=2",
        "https://www.example.org/a.pdf?X-Amz-Security-Token=abc123&v=2",
        "https://www.example.org/form?csrf_token=abc123",
        "https://www.example.org?pageToken=first",
        "https://www.example.org?" + "x" * 33 + "token=abc123",
    ])
    def test_a_name_that_only_resembles_one_is_kept(self, url):
        """Guards the guard: every other parameter is part of the link."""
        assert _token_free_url_key(url) == _key_as_it_was(url)

    def test_links_that_differ_in_such_a_parameter_are_both_listed(self):
        """Two pages of one list were one key, and the second vanished."""
        pages = [
            "https://www.example.org/list?pageToken=first",
            "https://www.example.org/list?pageToken=second",
        ]
        assert len({_token_free_url_key(page) for page in pages}) == 2
        sections = [{
            "id": 300, "name": "General", "section": 0,
            "modules": [{
                "id": 3001, "name": "Reading", "modname": "url",
                "contents": [
                    {**_make_file("list", ftype="url"), "fileurl": page}
                    for page in pages
                ],
            }],
        }]
        materials = extract_materials(sections, COURSE_ID)
        assert [m["file_url"] for m in materials] == pages

    #: A credential nobody registered. With one that is registered, the
    #: scrub for known secrets catches a link handed back whole, and the
    #: test passes for the wrong reason.
    STRANGER = "Zq7Wm2Xk9Lp4Vt6R"

    @pytest.mark.parametrize("url,front", [
        ("https://www.example.org?token={}", "https://www.example.org"),
        ("https://www.example.org?token%20={}", "https://www.example.org"),
        ("https://www.example.org?token+={}", "https://www.example.org"),
        ("https://www.example.org?+wstoken={}", "https://www.example.org"),
        ("https://www.example.org?to\tken={}", "https://www.example.org"),
        ("https://www.example.org?TOKEN={}", "https://www.example.org"),
        ("https://www.example.org?%2574oken%2520={}", "https://www.example.org"),
        ("https://www.example.org?" + "%25" * 9000 + "={}", "https://www.example.org"),
        ("https://reader:{}@www.example.org", "https://www.example.org"),
        ("https://reader:{}@exa\tmple.org", "https://example.org"),
        ("https://reader:{}\t@www.example.org", "https://www.example.org"),
        ("https://reader:{}\n@www.example.org:8443", "https://www.example.org:8443"),
        ("//reader:{}@www.example.org", "//www.example.org"),
        ("https://www.example.org;token%20={}", "https://www.example.org"),
        ("https://www.example.org;v=2;sesskey+={}", "https://www.example.org"),
        ("https://www.example.org#token%20={}", "https://www.example.org"),
        ("https://www.example.org#a=1&access_token+={}", "https://www.example.org"),
        # A fragment holding a query of its own, the way a page routed by
        # its fragment is linked.
        ("https://www.example.org#?token+={}", "https://www.example.org"),
        ("https://www.example.org#/callback?access_token%20={}",
         "https://www.example.org"),
        ("https://www.example.org#/a?b=1?sesskey+={}", "https://www.example.org"),
        ("?token%20={}", ""),
        (";token+={}", ""),
    ], ids=[
        "plain", "space after the name", "plus after the name",
        "plus before the name", "tab inside the name", "capitals",
        "escaped twice", "name too long to read", "user-info",
        "tab in the host", "tab in the user-info", "newline and a port",
        "no scheme", "after the host", "second after the host",
        "fragment", "second in the fragment", "query in the fragment",
        "query after a route", "second query in the fragment", "query alone",
        "path parameter alone",
    ])
    def test_what_was_left_out_is_never_handed_back(self, url, front):
        """Once a credential is left out, the link as given is not the key.

        The fallback used to ask the scrub whether the whole link was
        safe, and the scrub reads fewer spellings of a parameter name
        than the check that had just removed it.
        """
        link = url.format(self.STRANGER)
        key = _token_free_url_key(link)
        assert re.fullmatch(re.escape(front) + r"~[0-9a-f]{16}", key), key
        assert not _gives_up(key, self.STRANGER)
        assert _token_free_url_key(link) == key          # stable
        other = _token_free_url_key(url.format(self.STRANGER[::-1]))
        assert other != key                              # and still its own

    def test_a_parameter_name_too_long_to_read_is_not_decoded(self, monkeypatch):
        """It is counted as a credential unread, like the rest of the bound."""
        from worsaga import cache
        from worsaga.redact import MAX_SERVER_TEXT_CHARS

        lengths = []
        real = cache.decoded_readings

        def _watched(text, **options):
            lengths.append(len(text))
            return real(text, **options)

        monkeypatch.setattr(cache, "decoded_readings", _watched)
        name = "%25" * (MAX_SERVER_TEXT_CHARS + 1)
        key = _token_free_url_key(f"https://moodle.example.com/x?{name}=1&v=2")
        assert key == "/x?v=2"
        assert lengths and max(lengths) <= MAX_SERVER_TEXT_CHARS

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


# ── What a record carries: the name and the key ──────────────────


def _escaped(text: str, depth: int = 1) -> str:
    """Return *text* spelled in percent-escapes, *depth* layers deep."""
    spelled = "".join(f"%{byte:02x}" for byte in text.encode())
    for _ in range(depth - 1):
        spelled = spelled.replace("%", "%25")
    return spelled


def _gives_up(text: str, secret: str) -> bool:
    """Whether *text* yields *secret* under any amount of percent-decoding."""
    reading = str(text)
    for _ in range(64):
        if secret in reading:
            return True
        decoded = urllib.parse.unquote(reading)
        if decoded == reading:
            return False
        reading = decoded
    raise AssertionError("the text was still decoding after 64 passes")


#: Shaped like a token and nobody's: a file named after its own checksum.
CHECKSUM = "9e8d" + "7c6b5a49" * 3 + "3827"

#: Where every file in these tests is served from, so that the name is
#: the only thing that varies.
PLAIN_ADDRESS = "https://moodle.example.com/pluginfile.php/0/f.pdf"


def _course_with(*files: dict, links: tuple = ()) -> list[dict]:
    modules = [{
        "id": 7001, "name": "Handouts", "modname": "folder",
        "contents": list(files),
    }]
    modules += [
        {"id": 7100 + number, "name": "Reading", "modname": "url", "url": link}
        for number, link in enumerate(links)
    ]
    return [{"id": 700, "name": "Week 1", "section": 1, "modules": modules}]


def _file(name, address: str = PLAIN_ADDRESS) -> dict:
    return {**_make_file("placeholder.pdf"), "filename": name, "fileurl": address}


class TestWhatARecordCarries:
    """A file's name and key are text the server chose, in every listing.

    A token written out in either is struck where the listing is printed
    or stored. One behind percent-escapes has no span to strike, and went
    out whole: in the name, and in the key built from the name.
    """

    @pytest.fixture(autouse=True)
    def configured(self):
        # What building a client does: the token becomes recognisable.
        MoodleConfig(url="https://moodle.example.com", token=KEY_SECRET)

    #: (name, what must not be readable in the record afterwards)
    HIDING = [
        (f"notes-{_escaped(KEY_SECRET)}.pdf", KEY_SECRET),
        (f"notes-{_escaped(KEY_SECRET, 3)}.pdf", KEY_SECRET),
        (f"{_escaped(KEY_SECRET, 7)}.pdf", KEY_SECRET),
        ("notes?to%6Ben=abcdef.pdf", "abcdef"),
        # Still changing when the decoder stops: nothing can be said for it.
        (f"notes-{_escaped('x', 12)}.pdf", "%25"),
    ]
    HIDING_IDS = [
        "escaped once", "three deep", "seven deep", "parameter name escaped",
        "never settles",
    ]

    @pytest.mark.parametrize("name,unreadable", HIDING, ids=HIDING_IDS)
    def test_a_name_hiding_a_credential_is_not_listed(self, name, unreadable):
        sections = _course_with(_file(name))
        (record,) = extract_materials(sections, COURSE_ID)
        # The name the file is saved under, extension and all: that is
        # what the search index and the extractors pick a parser by.
        assert record["file_name"] == "download.pdf"
        # The module's id stays in front of the tag, where the stores put
        # the course id in front of it in turn.
        module_id = sections[0]["modules"][0]["id"]
        assert re.fullmatch(rf"{module_id}:[0-9a-f]{{16}}~.+", record["dedupe_key"])
        for field in ("file_name", "dedupe_key"):
            assert not _gives_up(record[field], unreadable), field

    @pytest.mark.parametrize("name,unreadable", HIDING, ids=HIDING_IDS)
    def test_every_listing_gives_the_same_name_and_key(self, name, unreadable):
        """The week view and the course map must cross-reference."""
        sections = _course_with(_file(name))
        (record,) = extract_materials(sections, COURSE_ID)
        (in_week,) = get_section_materials(sections, COURSE_ID, 1)
        (in_map,) = build_course_contents(sections, COURSE_ID)[0]["modules"][0]["files"]
        for other in (in_week, in_map):
            assert other["file_name"] == record["file_name"]
            assert other["dedupe_key"] == record["dedupe_key"]
            assert not _gives_up(str(other), unreadable)

    @pytest.mark.parametrize("name,unreadable", HIDING, ids=HIDING_IDS)
    def test_the_key_listed_is_the_key_the_row_is_filed_under(
        self, name, unreadable,
    ):
        """A file's row is filed under ``course:key``, through the same call.

        If that call changed the result again, the key in a change record
        would be one no listing ever showed.
        """
        from worsaga.cache import sanitize_key

        (record,) = extract_materials(_course_with(_file(name)), COURSE_ID)
        filed = f"{COURSE_ID}:{record['dedupe_key']}"
        assert sanitize_key(filed) == filed

    def test_files_that_differ_only_in_what_is_hidden_stay_apart(self):
        """One name for all of them now, so the key is all that tells them apart."""
        names = [name for name, _ in self.HIDING]
        records = extract_materials(
            _course_with(*(_file(name) for name in names)), COURSE_ID,
        )
        assert [record["file_name"] for record in records] == (
            ["download.pdf"] * len(names)
        )
        assert len({record["dedupe_key"] for record in records}) == len(names)
        # And the same file is the same key the next time it is listed.
        again = extract_materials(
            _course_with(*(_file(name) for name in names)), COURSE_ID,
        )
        assert [r["dedupe_key"] for r in again] == [r["dedupe_key"] for r in records]

    @pytest.mark.parametrize("name,listed", [
        (f"{_escaped(KEY_SECRET, 2)}.PPTX", "download.PPTX"),
        (f"{_escaped(KEY_SECRET, 2)}.tar.gz", "download.gz"),
        (f"{_escaped(KEY_SECRET, 2)}", "download"),
        # An extension that is itself the hiding place is not kept.
        (f"notes.{_escaped(KEY_SECRET, 2)}", "download"),
        (f"{_escaped(KEY_SECRET, 2)}.p-d", "download"),
    ], ids=["capitals", "two extensions", "none", "the hiding place", "not plain"])
    def test_only_a_plain_extension_is_kept(self, name, listed):
        (record,) = extract_materials(_course_with(_file(name)), COURSE_ID)
        assert record["file_name"] == listed
        assert not _gives_up(str(record), KEY_SECRET)

    def test_a_credential_hidden_in_the_address_changes_only_the_key(self):
        """The name is fine; the key is built from the address as well."""
        address = (
            "https://moodle.example.com/pluginfile.php/0/"
            f"{_escaped(KEY_SECRET, 2)}.pdf"
        )
        link = f"https://www.example.org/read/{_escaped(KEY_SECRET, 2)}"
        sections = _course_with(_file("slides.pdf", address), links=(link,))
        records = extract_materials(sections, COURSE_ID)
        assert [record["file_name"] for record in records] == ["slides.pdf", ""]
        module_ids = [module["id"] for module in sections[0]["modules"]]
        for record, module_id in zip(records, module_ids, strict=True):
            assert re.fullmatch(
                rf"{module_id}:[0-9a-f]{{16}}~.+", record["dedupe_key"],
            )
            assert not _gives_up(record["dedupe_key"], KEY_SECRET)
        assert records[0]["dedupe_key"] != records[1]["dedupe_key"]

    @pytest.mark.parametrize("name", [
        "week1_slides.pdf",
        "100%25 done.pdf",
        "50% of the mark.pdf",
        "notes (v2) [final].pdf",
        "caf\u00e9 r\u00e9sum\u00e9.pdf",
        "odd\ud800name.pdf",
        # Credential-shaped as written, which is not the same as hiding
        # one: each of these is rewritten where it is printed or stored.
        "lexer_token=int.txt",
        "x%3Fwstoken%3Dabcdef.pdf",
        f"{CHECKSUM}.pdf",
        f"notes-{KEY_SECRET}-v2.pdf",
    ])
    def test_every_other_name_and_key_is_exactly_as_it_was_built(self, name):
        """Pinned, because the stores find a file's row by this text.

        They file it under ``course:key`` through one mapping. A key that
        shows a credential as written is left as built: cleaning it here
        would land on the same row, since the leading ids stay outside the
        digest, but it is struck wherever it is printed or stored, and a
        listing rewrites only what nothing further out can mend. The name
        is part of the fingerprint the search index compares a file by, so
        a name rewritten here would make every such file already indexed
        look changed.
        """
        sections = _course_with(_file(name))
        (record,) = extract_materials(sections, COURSE_ID)
        (in_map,) = build_course_contents(sections, COURSE_ID)[0]["modules"][0]["files"]
        for listed in (record, in_map):
            assert listed["file_name"] == name
            assert listed["dedupe_key"] == f"7001:{name}:/pluginfile.php/0/f.pdf"

    #: A value nobody registered, so only the shape of the parameter
    #: around it can give it away.
    STRAY = "LEAKEDVALUE"

    @pytest.mark.parametrize("link,as_built", [
        # A path parameter on a segment before the last, which the URL
        # parser leaves inside the path.
        (f"https://www.example.org/dir;token={STRAY}/doc.pdf", True),
        (f"https://www.example.org/dir;sesskey={STRAY}/doc.pdf", True),
        (f"https://www.example.org/dir;%2574oken={STRAY}/doc.pdf", False),
        # A parameter whose own ``=`` is escaped, which the query parser
        # reads as a name with no value.
        (f"https://www.example.org/a.pdf?v=2&%74oken%3D{STRAY}", True),
        (f"https://www.example.org/a.pdf?v=2&%2574oken%253D{STRAY}", False),
    ], ids=[
        "token on an earlier segment", "sesskey on an earlier segment",
        "its name escaped", "separator escaped", "separator escaped twice",
    ])
    def test_a_credential_the_link_key_kept_is_not_shown_or_filed(
        self, link, as_built,
    ):
        """What the link key lets through, the next step in line stops.

        Written out, the parameter is struck where the listing is
        printed and where its row is filed, like any other. Behind
        percent-escapes neither of those can see it, so the record
        itself must not carry it.
        """
        from worsaga.cache import sanitize_key
        from worsaga.materials import strip_file_urls
        from worsaga.redact import redact_payload

        (record,) = extract_materials(_course_with(links=(link,)), COURSE_ID)
        key = record["dedupe_key"]
        assert (self.STRAY in key) is as_built
        if not as_built:
            assert not _gives_up(key, self.STRAY)
        (shown,) = redact_payload(strip_file_urls([record]))
        assert not _gives_up(str(shown), self.STRAY)
        assert not _gives_up(sanitize_key(f"{COURSE_ID}:{key}"), self.STRAY)

    @pytest.mark.parametrize("name", [None, 7, 3.5, ["a"], {"a": 1}])
    def test_a_name_that_is_not_text_is_passed_over_by_the_scrub(self, name):
        from worsaga.materials import FileRecordError, listed_file_name

        # The raw listings show it as it came; nothing is struck from it.
        assert listed_file_name(name) == name
        # A file record is not read with one: Moodle requires a name of
        # every file it lists, so this one did not arrive intact.
        with pytest.raises(FileRecordError):
            extract_materials(_course_with(_file(name)), COURSE_ID)

    @pytest.mark.parametrize("kind", [None, 7, ["file"]], ids=repr)
    def test_a_record_with_no_type_is_not_passed_over(self, kind):
        from worsaga.materials import FileRecordError

        untyped = _file("notes.pdf")
        if kind is None:
            del untyped["type"]
        else:
            untyped["type"] = kind
        # Among well-formed files, it is still not left out quietly.
        course = _course_with(_file("a.pdf"), untyped, _file("b.pdf"))
        with pytest.raises(FileRecordError, match="no type"):
            extract_materials(course, COURSE_ID)

    def test_a_record_of_a_type_not_read_here_is_still_passed_over(self):
        body = {**_file("page.html"), "type": "content"}
        (record,) = extract_materials(
            _course_with(_file("a.pdf"), body), COURSE_ID,
        )
        assert record["file_name"] == "a.pdf"

    @pytest.mark.parametrize("whole_course", [True, False])
    @pytest.mark.parametrize("blank", ["", "   "], ids=repr)
    def test_a_blank_type_is_no_type(self, blank, whole_course):
        from worsaga.materials import FileRecordError

        entry = {**_file("notes.pdf"), "type": blank}
        with pytest.raises(FileRecordError, match="no type or no file"):
            extract_materials(
                _course_with(_file("a.pdf"), entry), COURSE_ID,
                whole_course=whole_course,
            )

    @pytest.mark.parametrize("blank", ["", "   "], ids=repr)
    def test_a_blank_file_name_is_no_name_to_a_whole_course_reader(self, blank):
        from worsaga.materials import FileRecordError

        entry = {**_file("notes.pdf"), "filename": blank}
        course = _course_with(_file("a.pdf"), entry)
        with pytest.raises(FileRecordError, match="no type or no file"):
            extract_materials(course, COURSE_ID, whole_course=True)
        # Fetching one file names it after its module instead.
        records = extract_materials(course, COURSE_ID)
        assert [record["file_name"] for record in records] == ["a.pdf", blank]

    def test_a_link_or_a_body_with_a_blank_name_is_still_read(self):
        """Only a stored file always has a name; a link's may come blank."""
        link = {**_file("ignored"), "type": "url", "filename": ""}
        body = {**_file("ignored"), "type": "content", "filename": ""}
        records = extract_materials(
            _course_with(_file("a.pdf"), link, body), COURSE_ID,
            whole_course=True,
        )
        assert [record["file_name"] for record in records] == ["a.pdf", ""]

    def test_a_very_long_name_is_not_read_and_not_listed(self):
        """Past the bound the scrub stops reading, so nothing vouches for it."""
        from worsaga.redact import MAX_SERVER_TEXT_CHARS

        name = "n" * (MAX_SERVER_TEXT_CHARS + 1) + ".pdf"
        (record,) = extract_materials(_course_with(_file(name)), COURSE_ID)
        assert record["file_name"] == "download.pdf"
        # A key is read whatever its length, and this one holds nothing.
        assert record["dedupe_key"] == f"7001:{name}:/pluginfile.php/0/f.pdf"


# ── Every other place a file's name or link is listed ────────────


class _HiddenNameDemoClient(DemoMoodleClient):
    """The demo site with a week of its own in ECON101, holding one file.

    The file's name hides the configured token behind two layers of
    percent-escapes, and its link is built from the name the way Moodle
    builds one, so the link holds the name too.
    """

    NAME = f"answers-{_escaped(KEY_SECRET, 2)}.txt"
    ADDRESS = (
        f"{DEMO_BASE_URL}/webservice/pluginfile.php/990021/mod_resource/"
        f"content/1/{urllib.parse.quote(NAME)}"
    )
    BODY = b"A market fails when a price leaves out a cost somebody else pays."

    def get_course_contents(self, course_id):
        sections = super().get_course_contents(course_id)
        if int(course_id) == 101:
            sections.append({
                "id": 990020, "name": "Week 6 - Market Failures", "section": 6,
                "summary": "", "modules": [{
                    "id": 990021, "name": "Problem Set 6 key",
                    "modname": "resource",
                    "url": f"{DEMO_BASE_URL}/mod/resource/view.php?id=990021",
                    "contents": [{
                        "type": "file", "filename": self.NAME, "filepath": "/",
                        "fileurl": self.ADDRESS, "filesize": len(self.BODY),
                        "mimetype": "text/plain", "timemodified": 1000,
                    }],
                }],
            })
        return sections

    def download_file(self, fileurl, **kwargs):
        if fileurl == self.ADDRESS:
            return self.BODY
        return super().download_file(fileurl, **kwargs)


class TestEveryOtherListingOfTheFile:
    """The paths that read a file's name and link from the course contents.

    Discovery replaces a name that hides a credential, and these never
    went through it: a summary and a study pack printed the name as
    progress and wrote it into the pack, and the two raw listings handed
    back the name and the link that holds it.
    """

    @pytest.fixture(autouse=True)
    def configured(self, monkeypatch):
        from worsaga import cli

        MoodleConfig(url="https://moodle.example.com", token=KEY_SECRET)
        monkeypatch.setattr(cli, "DemoMoodleClient", _HiddenNameDemoClient)

    @staticmethod
    def _run(capsys, *argv: str):
        from worsaga.cli import main

        main(["--demo", *argv])
        return capsys.readouterr()

    def test_the_files_a_summary_or_a_pack_reads_are_listed_by_the_same_rule(self):
        modules = _HiddenNameDemoClient().get_course_contents(101)[-1]["modules"]
        (listed,) = get_downloadable_files(modules)
        assert listed["filename"] == "download.txt"
        # Still fetched from where it is, and still read as text.
        assert listed["fileurl"] == _HiddenNameDemoClient.ADDRESS
        assert listed["priority"] == FILE_PRIORITY[".txt"]

    @pytest.mark.parametrize("argv", [
        ("summary", "ECON101", "--week", "6"),
        ("study-pack", "ECON101", "--week", "6", "--stdout"),
        ("--json", "study-pack", "ECON101", "--week", "6", "--stdout"),
    ], ids=["summary", "pack", "pack json"])
    def test_a_summary_and_a_pack_do_not_repeat_the_name(self, capsys, argv):
        captured = self._run(capsys, *argv)
        shown = captured.out + captured.err
        assert "download.txt" in shown
        assert not _gives_up(shown, KEY_SECRET), shown

    def test_the_raw_contents_hold_neither_the_name_nor_its_link(self, capsys):
        captured = self._run(capsys, "--json", "contents", "ECON101", "--raw")
        assert not _gives_up(captured.out + captured.err, KEY_SECRET)
        shown = json.loads(captured.out)
        (entry,) = shown[-1]["modules"][0]["contents"]
        assert entry["filename"] == "download.txt"
        assert entry["fileurl"] == ""
        # Everything else is the reply exactly as Moodle sent it.
        sent = _HiddenNameDemoClient().get_course_contents(101)
        assert shown[:-1] == sent[:-1]
        assert {**entry, "filename": "", "fileurl": ""} == {
            **sent[-1]["modules"][0]["contents"][0], "filename": "", "fileurl": "",
        }

    def test_the_links_given_on_request_do_not_hold_the_name(self, capsys):
        captured = self._run(
            capsys, "--json", "materials", "ECON101", "--include-file-urls",
        )
        assert not _gives_up(captured.out + captured.err, KEY_SECRET)
        records = json.loads(captured.out)
        (hidden,) = [r for r in records if r["module_id"] == 990021]
        assert hidden["file_url"] == "" and hidden["file_name"] == "download.txt"
        # Every other link is given exactly as before.
        others = [r for r in records if r["module_id"] != 990021]
        sent = {
            entry["fileurl"]
            for section in _HiddenNameDemoClient().get_course_contents(101)
            for module in section.get("modules", [])
            for entry in module.get("contents", [])
        }
        assert others and all(r["file_url"] in sent for r in others)

    def test_the_raw_contents_are_copied_and_odd_shapes_passed_on(self):
        sections = _HiddenNameDemoClient().get_course_contents(101)
        before = copy.deepcopy(sections)
        odd = ["not a section", {"name": "no modules"}, {"modules": ["x", {}]}]
        listed = listed_raw_contents(sections + odd)
        assert sections == before
        assert listed[-3:] == odd
        assert listed[-4]["modules"][0]["contents"][0]["filename"] == "download.txt"

    @pytest.mark.parametrize("structured", ["--json", "--yaml"])
    def test_the_contents_hold_no_module_link_hiding_the_credential(
        self, capsys, monkeypatch, structured,
    ):
        from worsaga import cli

        if structured == "--yaml":
            yaml = pytest.importorskip("yaml")
        monkeypatch.setattr(cli, "DemoMoodleClient", _HiddenLinkDemoClient)
        captured = self._run(capsys, structured, "contents", "ECON101")
        assert not _gives_up(captured.out + captured.err, KEY_SECRET)
        shown = (
            json.loads(captured.out) if structured == "--json"
            else yaml.safe_load(captured.out)
        )
        assert shown[-1]["modules"][0]["url"] == ""
        # Every other module's link is listed exactly as it was sent.
        sent = _HiddenLinkDemoClient().get_course_contents(101)
        assert [
            [module["url"] for module in section["modules"]] for section in shown[:-1]
        ] == [
            [module.get("url", "") for module in section["modules"]]
            for section in sent[:-1]
        ]

    def test_the_raw_courses_hold_neither_an_image_name_nor_its_links(
        self, capsys, monkeypatch,
    ):
        from worsaga import cli

        monkeypatch.setattr(cli, "DemoMoodleClient", _HiddenLinkDemoClient)
        captured = self._run(capsys, "--json", "courses", "--raw")
        assert not _gives_up(captured.out + captured.err, KEY_SECRET)
        shown = json.loads(captured.out)
        (image,) = shown[0]["overviewfiles"]
        assert image["filename"] == "download.txt"
        assert (image["fileurl"], shown[0]["courseimage"]) == ("", "")
        # Everything else is the reply exactly as Moodle sent it.
        sent = _HiddenLinkDemoClient().get_courses()
        assert shown[1:] == sent[1:]
        assert {**shown[0], "overviewfiles": [], "courseimage": ""} == {
            **sent[0], "overviewfiles": [], "courseimage": "",
        }
        assert {**image, "filename": "", "fileurl": ""} == {
            **sent[0]["overviewfiles"][0], "filename": "", "fileurl": "",
        }


class _HiddenLinkDemoClient(_HiddenNameDemoClient):
    """The same site, where the hidden name is in the links Moodle builds.

    The module's own link is the file's, as a URL resource's can be, and
    the first course's image is that file, listed by name and by link
    both, as a mobile-service Moodle lists a course image.
    """

    def get_course_contents(self, course_id):
        sections = super().get_course_contents(course_id)
        if int(course_id) == 101:
            sections[-1]["modules"][0]["url"] = self.ADDRESS
        return sections

    def get_courses(self):
        courses = super().get_courses()
        courses[0]["overviewfiles"] = [{
            "filename": self.NAME, "filepath": "/", "filesize": len(self.BODY),
            "fileurl": self.ADDRESS, "mimetype": "image/png", "timemodified": 1000,
        }]
        courses[0]["courseimage"] = self.ADDRESS
        return courses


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


# ── Names as the course page shows them ─────────────────────────


class TestShownNames:
    """Moodle's web service sends names as HTML: "&" arrives as "&amp;"."""

    SECTIONS = [{
        "id": 1, "section": 1, "name": "Week 1: Supply &amp; demand",
        "modules": [
            {
                "id": 10, "name": "Costs &amp; benefits &lt;b&gt;", "modname": "resource",
                "contents": [_make_file("a&amp;b.pdf")],
            },
            {
                "id": 11, "name": "Q&amp;A", "modname": "page",
                "url": "https://moodle.example.com/mod/page/view.php?id=11",
            },
        ],
    }]

    def test_material_records(self):
        records = extract_materials(self.SECTIONS, COURSE_ID)
        assert {r["section_name"] for r in records} == {"Week 1: Supply & demand"}
        assert [r["module_name"] for r in records] == ["Costs & benefits <b>", "Q&A"]
        # A file's name is not HTML and is left as the site gave it.
        assert records[0]["file_name"] == "a&amp;b.pdf"

    @pytest.mark.parametrize(
        ("query", "found"),
        [
            ("supply & demand", [10, 11]),
            ("supply &amp; demand", [10, 11]),
            ("costs & benefits", [10]),
            ("q&a", [11]),
            ("amp;", [10, 11]),
            ("nothing like it", []),
        ],
    )
    def test_search(self, query, found):
        hits = search_course_content(self.SECTIONS, query)
        assert [hit["module_id"] for hit in hits] == found
        for hit in hits:
            assert "&amp;" not in hit["section_name"] + hit["module_name"]


# ── Links listed among the files ────────────────────────────────


class TestLinksAreNotFiles:
    def _link(self, filename: str, url: str) -> dict:
        module = {
            "id": 20, "name": "Reading: trade &amp; growth", "modname": "url",
            "contents": [{
                "type": "url", "filename": filename, "fileurl": url,
                "filesize": 0, "timemodified": 0,
            }],
        }
        sections = [{"id": 1, "section": 1, "name": "Week 1", "modules": [module]}]
        return extract_materials(
            sections, COURSE_ID, base_url="https://moodle.example.com",
        )[0]

    def _client(self):
        client = MagicMock()
        client.download_file.side_effect = DownloadError(
            "invalid_url", "'abc123': the link does not lead to the site",
        )
        return client

    @pytest.mark.parametrize("filename", ["Notes (part 1.2)", "paper.pdf"])
    @pytest.mark.parametrize("act", [download_material, extract_material_content])
    def test_the_activity_is_named_and_its_page_given(self, act, filename):
        link = self._link(filename, "https://files.invalid/s/abc123")
        with pytest.raises(DownloadError) as caught:
            act(self._client(), link)
        assert caught.value.code == "invalid_url"
        said = str(caught.value)
        assert said.startswith("'Reading: trade & growth' is a link")
        assert "https://moodle.example.com/mod/url/view.php?id=20" in said
        assert "abc123" not in said

    def test_a_link_to_a_file_on_the_same_site_still_downloads(self, tmp_path):
        link = self._link(
            "paper.txt",
            "https://moodle.example.com/webservice/pluginfile.php/1/x/paper.txt",
        )
        client = MagicMock()
        client.download_file.return_value = b"Some text to read."
        assert download_material(client, link, output_dir=tmp_path)[
            "bytes_written"
        ] == 18
        pages = extract_material_content(client, link)["pages"]
        assert pages[0]["text"] == "Some text to read."

    def test_a_refused_file_keeps_its_own_message(self):
        link = {**self._link("paper.pdf", "https://x.invalid/a"), "module_type": "resource"}
        with pytest.raises(DownloadError, match="does not lead to the site"):
            download_material(self._client(), link)
