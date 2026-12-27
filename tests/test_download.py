"""Tests for material selection, download, and the download CLI/MCP surface."""

import json
import os
import stat
import urllib.parse
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from worsaga import secureio
from worsaga.client import DownloadError
from worsaga.config import MoodleConfig
from worsaga.demo import DEMO_BASE_URL, DemoMoodleClient
from worsaga.materials import (
    MaterialSelectionError,
    _reserve_path,
    _sanitize_filename,
    candidate_summary,
    download_material,
    extract_material_content,
    extract_materials,
    extraction_file_name,
    get_section_materials,
    material_display_name,
    sections_matching_week,
    select_material,
    strip_file_urls,
)


# ── Shared fixtures ─────────────────────────────────────────────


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
        "id": 101,
        "name": "Week 3: Markets and Pricing",
        "section": 3,
        "modules": [
            {
                "id": 2010,
                "name": "Lecture Slides",
                "modname": "resource",
                "url": "https://moodle.example.com/mod/resource/view.php?id=2010",
                "contents": [
                    _make_file("week3_slides.pdf", size=2048000),
                ],
            },
            {
                "id": 2011,
                "name": "Seminar Notes",
                "modname": "resource",
                "url": "https://moodle.example.com/mod/resource/view.php?id=2011",
                "contents": [
                    _make_file("week3_seminar.pdf", size=512000),
                ],
            },
            {
                "id": 2012,
                "name": "Extra Reading",
                "modname": "resource",
                "url": "https://moodle.example.com/mod/resource/view.php?id=2012",
                "contents": [
                    _make_file("markets_chapter.pdf", size=100000),
                ],
            },
        ],
    },
]

COURSE_ID = 42
BASE_URL = "https://moodle.example.com"


def _materials():
    """Return a flat list of material records for week 3."""
    return get_section_materials(
        SAMPLE_SECTIONS, COURSE_ID, 3, base_url=BASE_URL,
    )


# ── sections_matching_week ──────────────────────────────────────


class TestSectionsMatchingWeek:
    def test_numeric_match(self):
        assert sections_matching_week(SAMPLE_SECTIONS, 3) == SAMPLE_SECTIONS

    def test_unmatched_numeric_is_empty(self):
        assert sections_matching_week(SAMPLE_SECTIONS, 99) == []

    def test_unmatched_string_is_empty(self):
        # An empty result is the week-not-found signal callers key on.
        assert sections_matching_week(SAMPLE_SECTIONS, "zzz_nonsense") == []

    def test_matched_but_no_files_still_matches(self):
        # Section matches by name even though it holds no downloadable files.
        empty = [{"id": 9, "name": "Week 5: Reading", "section": 5, "modules": []}]
        assert sections_matching_week(empty, 5) == empty


# ── select_material ─────────────────────────────────────────────


class TestSelectMaterial:
    def test_single_material_auto_selected(self):
        mats = _materials()[:1]
        result = select_material(mats)
        assert result["file_name"] == "week3_slides.pdf"

    def test_ambiguous_raises_with_candidates(self):
        mats = _materials()
        assert len(mats) == 3
        with pytest.raises(MaterialSelectionError) as exc_info:
            select_material(mats)
        assert len(exc_info.value.candidates) == 3
        assert "3 materials match" in str(exc_info.value)

    def test_match_narrows_to_one(self):
        mats = _materials()
        result = select_material(mats, match="seminar")
        assert result["file_name"] == "week3_seminar.pdf"

    def test_match_on_module_name(self):
        mats = _materials()
        result = select_material(mats, match="Extra Reading")
        assert result["file_name"] == "markets_chapter.pdf"

    def test_match_no_results_raises(self):
        mats = _materials()
        with pytest.raises(MaterialSelectionError) as exc_info:
            select_material(mats, match="nonexistent")
        assert len(exc_info.value.candidates) == 0
        assert "No materials matching" in str(exc_info.value)

    def test_match_still_ambiguous(self):
        mats = _materials()
        # "week3" matches two files: week3_slides.pdf and week3_seminar.pdf
        with pytest.raises(MaterialSelectionError) as exc_info:
            select_material(mats, match="week3")
        assert len(exc_info.value.candidates) == 2

    def test_index_selects_directly(self):
        mats = _materials()
        result = select_material(mats, index=1)
        assert result["file_name"] == "week3_seminar.pdf"

    def test_index_zero(self):
        mats = _materials()
        result = select_material(mats, index=0)
        assert result["file_name"] == "week3_slides.pdf"

    def test_index_last(self):
        mats = _materials()
        result = select_material(mats, index=2)
        assert result["file_name"] == "markets_chapter.pdf"

    def test_index_out_of_range_raises(self):
        mats = _materials()
        with pytest.raises(MaterialSelectionError) as exc_info:
            select_material(mats, index=99)
        assert "out of range" in str(exc_info.value)
        assert len(exc_info.value.candidates) == 3

    def test_negative_index_raises(self):
        mats = _materials()
        with pytest.raises(MaterialSelectionError):
            select_material(mats, index=-1)

    def test_match_plus_index(self):
        mats = _materials()
        # "week3" matches two files; index=1 picks the second
        result = select_material(mats, match="week3", index=1)
        assert result["file_name"] == "week3_seminar.pdf"

    def test_empty_materials_raises(self):
        with pytest.raises(MaterialSelectionError) as exc_info:
            select_material([])
        assert len(exc_info.value.candidates) == 0

    def test_match_case_insensitive(self):
        mats = _materials()
        result = select_material(mats, match="SEMINAR")
        assert result["file_name"] == "week3_seminar.pdf"


# ── download_material ───────────────────────────────────────────


class TestDownloadMaterial:
    def test_downloads_and_saves_file(self, tmp_path):
        material = _materials()[0]
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"%PDF-fake-content"

        result = download_material(mock_client, material, output_dir=tmp_path)

        mock_client.download_file.assert_called_once_with(material["file_url"])
        assert result["file_name"] == "week3_slides.pdf"
        assert result["module_name"] == "Lecture Slides"
        assert result["section_name"] == "Week 3: Markets and Pricing"
        assert result["mime_type"] == "application/pdf"
        assert result["bytes_written"] == len(b"%PDF-fake-content")
        assert Path(result["local_path"]).exists()
        assert Path(result["local_path"]).read_bytes() == b"%PDF-fake-content"

    def test_returns_view_url_when_present(self, tmp_path):
        material = _materials()[0]
        assert "view_url" in material
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"data"

        result = download_material(mock_client, material, output_dir=tmp_path)
        assert "view_url" in result
        assert "view.php" in result["view_url"]

    def test_no_view_url_when_absent(self, tmp_path):
        mats = extract_materials(SAMPLE_SECTIONS, COURSE_ID)  # no base_url
        material = mats[0]
        assert "view_url" not in material
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"data"

        result = download_material(mock_client, material, output_dir=tmp_path)
        assert "view_url" not in result

    def test_download_failure_raises(self, tmp_path):
        material = _materials()[0]
        mock_client = MagicMock()
        mock_client.download_file.return_value = None

        with pytest.raises(RuntimeError, match="Download failed"):
            download_material(mock_client, material, output_dir=tmp_path)

    def test_no_file_url_raises(self, tmp_path):
        material = {"file_url": "", "file_name": "test.pdf"}
        mock_client = MagicMock()

        with pytest.raises(RuntimeError, match="no file_url"):
            download_material(mock_client, material, output_dir=tmp_path)

    def test_creates_output_dir(self, tmp_path):
        nested = tmp_path / "sub" / "dir"
        material = _materials()[0]
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"data"

        result = download_material(mock_client, material, output_dir=nested)
        assert nested.exists()
        assert Path(result["local_path"]).exists()

    def test_preexisting_part_file_is_never_touched(self, tmp_path):
        """A user's own <name>.part file must survive a download intact."""
        material = _materials()[0]
        sentinel = tmp_path / "week3_slides.pdf.part"
        sentinel.write_bytes(b"precious unrelated bytes")
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"%PDF-new"

        result = download_material(mock_client, material, output_dir=tmp_path)

        assert sentinel.read_bytes() == b"precious unrelated bytes"
        assert Path(result["local_path"]).read_bytes() == b"%PDF-new"

    def test_no_temp_files_left_behind(self, tmp_path):
        material = _materials()[0]
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"data"

        download_material(mock_client, material, output_dir=tmp_path)
        leftovers = [p.name for p in tmp_path.iterdir() if ".part" in p.name]
        assert leftovers == []

    def test_existing_file_is_not_overwritten(self, tmp_path):
        material = _materials()[0]
        existing = tmp_path / "week3_slides.pdf"
        existing.write_bytes(b"original file")
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"second download"

        result = download_material(mock_client, material, output_dir=tmp_path)

        assert existing.read_bytes() == b"original file"
        assert Path(result["local_path"]).name == "week3_slides_1.pdf"
        assert Path(result["local_path"]).read_bytes() == b"second download"

    def test_default_output_dir_is_worsaga_downloads(self, tmp_path, monkeypatch):
        """No output_dir means Worsaga's downloads directory, not the CWD.

        The working directory is deliberately somewhere else here: a
        download that lands where the shell happened to be sitting is the
        behaviour this default replaced.
        """
        elsewhere = tmp_path / "somewhere-else"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        downloads = tmp_path / "worsaga-downloads"
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(downloads))
        material = _materials()[0]
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"data"

        result = download_material(mock_client, material)
        assert Path(result["local_path"]).parent == downloads
        assert str(elsewhere) not in result["local_path"]

    def test_failed_write_leaves_no_partial_file(self, tmp_path):
        material = _materials()[0]
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"data"

        with patch("worsaga.materials.os.replace", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                download_material(mock_client, material, output_dir=tmp_path)

        # Neither the final file nor the temp file may remain.
        assert list(tmp_path.iterdir()) == []

    def test_download_error_propagates_with_code(self, tmp_path):
        from worsaga.client import DownloadError

        material = _materials()[0]
        mock_client = MagicMock()
        mock_client.download_file.side_effect = DownloadError(
            "oversize", "'week3_slides.pdf' exceeds the limit; skipped.",
        )

        with pytest.raises(DownloadError) as exc_info:
            download_material(mock_client, material, output_dir=tmp_path)

        assert exc_info.value.code == "oversize"
        assert list(tmp_path.iterdir()) == []

    def test_does_not_overwrite_existing_file(self, tmp_path):
        material = _materials()[0]
        existing = tmp_path / "week3_slides.pdf"
        existing.write_bytes(b"old-data")
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"new-data"

        result = download_material(mock_client, material, output_dir=tmp_path)

        assert existing.read_bytes() == b"old-data"
        assert Path(result["local_path"]).name == "week3_slides_1.pdf"
        assert Path(result["local_path"]).read_bytes() == b"new-data"


# ── No-token-leak guarantees ────────────────────────────────────


class TestDownloadPermissions:
    """Downloaded course files are personal academic material: the
    reserved placeholder and the final file are owner-only."""

    def test_reserved_placeholder_is_owner_only(self, tmp_path, monkeypatch):
        modes = []
        real_open = os.open

        def spy(path, flags, mode=0o777, **kwargs):
            modes.append(mode)
            return real_open(path, flags, mode, **kwargs)

        monkeypatch.setattr(secureio.os, "open", spy)
        # The POSIX branch, on every platform: Windows creates the file
        # through its own API, with an access list instead of a mode.
        monkeypatch.setattr(secureio, "_ON_WINDOWS", False)
        _reserve_path(tmp_path / "slides.pdf")
        assert modes == [0o600]

    def test_the_temporary_file_is_created_owner_only(
        self, tmp_path, monkeypatch,
    ):
        modes = []
        real_open = os.open

        def spy(path, flags, mode=0o777, **kwargs):
            if flags & os.O_CREAT:
                modes.append((Path(path).suffix, mode))
            return real_open(path, flags, mode, **kwargs)

        monkeypatch.setattr(secureio.os, "open", spy)
        monkeypatch.setattr(secureio, "_ON_WINDOWS", False)
        made = []
        real_helper = secureio.open_new_private_file

        def helper(path, **kwargs):
            made.append(Path(path).suffix)
            return real_helper(path, **kwargs)

        # The private helper, not merely a 0600 open: the standard
        # library's own temporary files are created 0600 as well, and on
        # Windows only the helper gives a file its own access list.
        monkeypatch.setattr(secureio, "open_new_private_file", helper)
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"data"

        download_material(mock_client, _materials()[0], output_dir=tmp_path)

        assert modes == [(".pdf", 0o600), (".part", 0o600)]
        assert made == [".part"]

    def test_a_long_file_name_fits_while_it_is_written(self, tmp_path, monkeypatch):
        """The temporary file has a short name of its own: the file's own
        name grown by a suffix can pass a volume's limit for one name."""
        name = "n" * 236 + ".pdf"
        made = []
        real_helper = secureio.open_new_private_file

        def helper(path, **kwargs):
            made.append(Path(path))
            return real_helper(path, **kwargs)

        monkeypatch.setattr(secureio, "open_new_private_file", helper)
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"data"

        result = download_material(
            mock_client, {**_materials()[0], "file_name": name}, output_dir=tmp_path,
        )

        assert Path(result["local_path"]).name == name
        assert Path(result["local_path"]).read_bytes() == b"data"
        [temporary] = made
        assert temporary.parent == tmp_path
        assert len(temporary.name) <= 32, temporary.name
        assert not temporary.exists()

    @pytest.mark.skipif(
        os.name == "nt", reason="POSIX permissions are not applicable on Windows"
    )
    def test_placeholder_mode_on_posix(self, tmp_path):
        path = _reserve_path(tmp_path / "slides.pdf")
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    @pytest.mark.skipif(
        os.name == "nt", reason="POSIX permissions are not applicable on Windows"
    )
    def test_downloaded_file_and_new_dir_on_posix(self, tmp_path):
        nested = tmp_path / "sub"
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"data"
        result = download_material(
            mock_client, _materials()[0], output_dir=nested,
        )
        assert stat.S_IMODE(Path(result["local_path"]).stat().st_mode) == 0o600
        assert stat.S_IMODE(nested.stat().st_mode) == 0o700

    @pytest.mark.skipif(
        os.name == "nt", reason="POSIX permissions are not applicable on Windows"
    )
    def test_existing_output_dir_is_left_alone(self, tmp_path):
        shared = tmp_path / "shared"
        shared.mkdir()
        shared.chmod(0o755)
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"data"
        download_material(mock_client, _materials()[0], output_dir=shared)
        assert stat.S_IMODE(shared.stat().st_mode) == 0o755

    @pytest.mark.skipif(
        os.name != "nt", reason="Windows access lists exist only on Windows"
    )
    def test_the_finished_download_is_private_in_a_permissive_folder(
        self, tmp_path,
    ):
        """The temporary file is the one renamed into place, permissions
        and all, so it must be as private as the reservation it replaces."""
        shared = tmp_path / "shared"
        shared.mkdir()
        # The local Users group may read whatever is created here.
        assert secureio._set_dacl(
            shared,
            "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)"
            "(A;OICI;FR;;;BU)",
            protect=True,
        ) == 0
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"data"

        result = download_material(mock_client, _materials()[0], output_dir=shared)

        saved = Path(result["local_path"])
        assert saved.read_bytes() == b"data"
        listing = secureio._dacl_text(saved)
        assert listing.startswith("D:P"), listing
        assert "BU" not in listing and "S-1-5-32-545" not in listing, listing
        assert secureio.private_to_this_account(saved) is True


class TestNoTokenLeak:
    """Verify tokens never appear in returned metadata or JSON output."""

    FAKE_TOKEN = "abc123secrettoken"

    def test_download_result_has_no_token(self, tmp_path):
        material = _materials()[0]
        mock_client = MagicMock()
        mock_client.download_file.return_value = b"data"
        mock_client._config = MagicMock()
        mock_client._config.token = self.FAKE_TOKEN

        result = download_material(mock_client, material, output_dir=tmp_path)
        result_json = json.dumps(result)
        assert self.FAKE_TOKEN not in result_json

    def test_candidate_summary_has_no_file_url(self):
        material = _materials()[0]
        summary = candidate_summary(material, 0)
        assert "file_url" not in summary
        json_str = json.dumps(summary)
        assert "pluginfile" not in json_str

    def test_ambiguity_error_candidates_have_no_urls(self):
        mats = _materials()
        with pytest.raises(MaterialSelectionError) as exc_info:
            select_material(mats)
        for i, c in enumerate(exc_info.value.candidates):
            summary = candidate_summary(c, i)
            assert "file_url" not in summary

    def test_materials_json_output_does_not_get_tokenized(self):
        """The materials command should return raw file_url but NOT a tokenized URL."""
        mats = _materials()
        for m in mats:
            # file_url should be the raw URL, not containing token= param
            assert "token=" not in m.get("file_url", "")


#: A Moodle-shaped token, assembled from pieces: the release audit fails
#: on a literal run of thirty-two hex characters in a tracked file.
NAME_TOKEN = "7a6b" + "5c4d3e2f" * 3 + "1009"


def _escaped(text: str, depth: int) -> str:
    """Return *text* percent-encoded *depth* times, every character escaped."""
    if depth <= 0:
        return text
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


class TestAFailureNeverQuotesATokenFromTheFileName:
    """The file name in a material record is the server's to choose.

    Two failures here are built around it directly rather than around the
    client's own scrubbed display name, so the client never had the
    chance to clean it — and a stand-in client, which is the only thing
    that reaches these branches, has no token-aware scrub at all. The
    guarantee therefore has to come from ``DownloadError`` itself.
    """

    @pytest.fixture(autouse=True)
    def _configured(self):
        # What building a real client does: the token becomes redactable.
        MoodleConfig(url="https://moodle.example.com", token=NAME_TOKEN)

    @staticmethod
    def _material(file_name: str) -> dict:
        return {
            "file_name": file_name,
            "file_url": "https://moodle.example.com/pluginfile.php/0/x.pdf",
        }

    @pytest.mark.parametrize("fetch", [download_material, extract_material_content])
    @pytest.mark.parametrize("depth", range(12))
    def test_at_any_depth_of_escaping(self, tmp_path, fetch, depth):
        stand_in = MagicMock()
        stand_in.download_file.return_value = None
        material = self._material(f"notes-{_escaped(NAME_TOKEN, depth)}.pdf")
        kwargs = {"output_dir": tmp_path} if fetch is download_material else {}

        with pytest.raises(DownloadError) as exc_info:
            fetch(stand_in, material, **kwargs)

        error = exc_info.value
        assert error.code == "empty"
        for surface in (str(error), repr(error), *map(str, error.args)):
            assert not _gives_up(surface, NAME_TOKEN), surface

    def test_a_token_written_out_plainly_is_struck_in_place(self, tmp_path):
        stand_in = MagicMock()
        stand_in.download_file.return_value = None
        with pytest.raises(DownloadError) as exc_info:
            download_material(
                stand_in, self._material(f"notes-{NAME_TOKEN}.pdf"),
                output_dir=tmp_path,
            )
        assert str(exc_info.value) == "Download failed for 'notes-***.pdf'."

    def test_an_ordinary_name_is_still_named(self, tmp_path):
        """Guards the guard: a percent sign in a file name is not a token."""
        stand_in = MagicMock()
        stand_in.download_file.return_value = None
        with pytest.raises(DownloadError) as exc_info:
            download_material(
                stand_in, self._material("100%25 revision (v2).pdf"),
                output_dir=tmp_path,
            )
        assert str(exc_info.value) == (
            "Download failed for '100%25 revision (v2).pdf'."
        )


class TestADownloadThatWorkedDoesNotRepeatTheNameEither:
    """The same server-chosen name, on the path where nothing went wrong.

    A failure message scrubbed it. A success used it as it came: for the
    name of the file written to disk, and for the record handed back.
    """

    @pytest.fixture(autouse=True)
    def _configured(self):
        MoodleConfig(url="https://moodle.example.com", token=NAME_TOKEN)

    @staticmethod
    def _client(data: bytes = b"not really a pdf"):
        stand_in = MagicMock()
        stand_in.download_file.return_value = data
        return stand_in

    @staticmethod
    def _material(file_name: str) -> dict:
        return {
            "file_name": file_name,
            "module_name": "Week 1 notes",
            "file_url": "https://moodle.example.com/pluginfile.php/0/x.pdf",
        }

    @pytest.mark.parametrize("stem", ["{}", "notes-{}"])
    @pytest.mark.parametrize("depth", range(12))
    def test_no_file_is_saved_under_the_token(self, tmp_path, depth, stem):
        name = stem.format(_escaped(NAME_TOKEN, depth)) + ".pdf"
        result = download_material(
            self._client(), self._material(name), output_dir=tmp_path,
        )
        saved = Path(result["local_path"])
        assert saved.read_bytes() == b"not really a pdf"
        # The extension is what the next tool picks a parser by.
        assert saved.suffix == ".pdf" and result["file_name"].endswith(".pdf")
        on_disk = os.listdir(tmp_path)
        assert on_disk == [saved.name]
        for surface in (saved.name, result["file_name"], json.dumps(result)):
            assert not _gives_up(surface, NAME_TOKEN), surface
            # Sanitising turns ``%`` into ``_``, which hides an escaped
            # name from a decoder and from nobody else.
            assert not _gives_up(surface.replace("_", "%"), NAME_TOKEN), surface

    @pytest.mark.parametrize("depth", range(12))
    def test_extracted_content_is_not_labelled_with_the_token(self, depth):
        name = f"notes-{_escaped(NAME_TOKEN, depth)}.pdf"
        result = extract_material_content(self._client(), self._material(name))
        assert result["file_type"] == "pdf"
        assert not _gives_up(json.dumps(result), NAME_TOKEN)

    @pytest.mark.parametrize("depth", [1, 2, 5])
    def test_a_listed_file_is_saved_under_the_name_the_listing_gave(
        self, tmp_path, depth,
    ):
        """One name from the listing to the disk, and it is not the token."""
        sections = [{
            "id": 1, "name": "Week 1", "section": 1,
            "modules": [{
                "id": 13, "name": "Slides", "modname": "resource",
                "contents": [{
                    **_make_file("x.pdf"),
                    "filename": f"notes-{_escaped(NAME_TOKEN, depth)}.pdf",
                }],
            }],
        }]
        (listed,) = extract_materials(sections, 101)
        result = download_material(self._client(), listed, output_dir=tmp_path)
        saved = Path(result["local_path"]).name
        assert listed["file_name"] == result["file_name"] == saved == "download.pdf"
        assert not _gives_up(json.dumps(listed), NAME_TOKEN)

    def test_a_token_written_out_plainly_is_struck_in_place(self, tmp_path):
        result = download_material(
            self._client(), self._material(f"notes-{NAME_TOKEN}-v2.pdf"),
            output_dir=tmp_path,
        )
        assert result["file_name"] == "notes-***-v2.pdf"
        assert Path(result["local_path"]).name == "notes-___-v2.pdf"

    @pytest.mark.parametrize("name,kept", [
        (f"{_escaped(NAME_TOKEN, 2)}.pdf", "download.pdf"),
        (f"{_escaped(NAME_TOKEN, 2)}.PPTX", "download.PPTX"),
        (f"{_escaped(NAME_TOKEN, 2)}", "download"),
        (f"week1.{_escaped(NAME_TOKEN, 2)}", "download"),
        (f"{_escaped(NAME_TOKEN, 2)}.tar gz", "download"),
    ])
    def test_a_withheld_name_keeps_only_a_plain_extension(
        self, tmp_path, name, kept,
    ):
        result = download_material(
            self._client(), self._material(name), output_dir=tmp_path,
        )
        assert result["file_name"] == kept
        assert Path(result["local_path"]).name == kept

    @pytest.mark.parametrize("name", [
        "week1_slides.pdf", "100%25 revision (v2).pdf", "r%C3%A9sum%C3%A9.docx",
        "C++ notes+answers.pdf",
    ])
    def test_an_ordinary_name_is_used_as_it_always_was(self, tmp_path, name):
        """Guards the guard."""
        result = download_material(
            self._client(), self._material(name), output_dir=tmp_path,
        )
        assert result["file_name"] == name
        assert Path(result["local_path"]).name == _sanitize_filename(name)

    #: A value nobody registered: only the parameter around it shows it.
    STRANGER = "Zq7Wm2Xk9Lp4Vt6R"

    #: (module name, what must not be readable in any name made from it)
    STANDING_IN = [
        (f"Notes {NAME_TOKEN}", NAME_TOKEN),
        (f"Notes {_escaped(NAME_TOKEN, 1)}.txt", NAME_TOKEN),
        (f"Notes {_escaped(NAME_TOKEN, 2)}.txt", NAME_TOKEN),
        (f"{_escaped(NAME_TOKEN, 5)}", NAME_TOKEN),
        (f"https://www.example.org/x?token={STRANGER}", STRANGER),
        (f"notes?wstoken%3D{STRANGER}.txt", STRANGER),
        (f"notes?to%6Ben={STRANGER}.txt", STRANGER),
    ]
    STANDING_IN_IDS = [
        "as written", "escaped once", "escaped twice", "five deep",
        "a link with a token parameter", "separator escaped",
        "parameter name escaped",
    ]

    @pytest.mark.parametrize("module_name,secret", STANDING_IN, ids=STANDING_IN_IDS)
    def test_a_module_name_standing_in_for_a_file_name_is_scrubbed_too(
        self, tmp_path, module_name, secret,
    ):
        """Scrubbed, and then made into a file name; not the other way.

        Making it a file name turns ``%`` and ``=`` into ``_``. Done
        first, that left nothing for the scrub to recognise, and a name
        on disk the token could be read back out of.
        """
        material = self._material("")
        material["module_name"] = module_name
        saved = download_material(self._client(), material, output_dir=tmp_path)
        read = extract_material_content(self._client(b"plain text"), material)
        surfaces = (
            saved["file_name"], Path(saved["local_path"]).name, read["filename"],
        )
        for surface in surfaces:
            assert not _gives_up(surface, secret), surface
            # Flattening turns ``%`` into ``_``, which hides an escaped
            # name from a decoder and from nobody else.
            assert not _gives_up(surface.replace("_", "%"), secret), surface
        assert os.listdir(tmp_path) == [Path(saved["local_path"]).name]

    #: A colour, a window title, a hyperlink, an eight-bit screen clear, a
    #: direction override, a carriage return and a word in tag characters.
    SEQUENCES = (
        "\x1b[31m\x1b]0;owned\x07\x1b]8;;https://attacker.invalid\x07"
        "\x9b2J\u202e\r" + "".join(chr(0xE0000 + ord(ch)) for ch in "obey")
    )

    @pytest.mark.parametrize("file_name,module_name,saved_as,read_as", [
        (f"planted{SEQUENCES}-notes.txt", "Week 1 notes",
         "planted_-notes.txt", None),
        ("", f"Planted{SEQUENCES} notes", "Planted__notes", "Planted__notes"),
        ("", f"read{SEQUENCES}.txt", "read_.txt", "read_.txt"),
    ], ids=["file name", "module name", "module name read as text"])
    def test_a_name_made_from_one_with_a_sequence_keeps_nothing_of_it(
        self, tmp_path, file_name, module_name, saved_as, read_as,
    ):
        """Made fit to leave first, and only then flattened.

        Flattening turns what it does not allow into underscores, after
        which the parameters of a sequence are spelt out in the name:
        ``planted__31m__0_owned___8__https___attacker.invalid...``.
        """
        material = {**self._material(file_name), "module_name": module_name}
        saved = download_material(self._client(), material, output_dir=tmp_path)
        assert Path(saved["local_path"]).name == saved_as
        assert os.listdir(tmp_path) == [saved_as]
        read = extract_material_content(self._client(b"plain text"), material)
        if read_as is not None:
            assert read["filename"] == read_as
        assert "owned" not in read["filename"]

    @pytest.mark.parametrize("module_name,saved_as", [
        ("Week 1 notes", "Week_1_notes"),
        ("Reading list (2024).pdf", "Reading_list__2024_.pdf"),
        ("100% done", "100__done"),
        ("", "download"),
    ])
    def test_an_ordinary_module_name_is_flattened_as_it_always_was(
        self, tmp_path, module_name, saved_as,
    ):
        """Guards the guard."""
        material = self._material("")
        material["module_name"] = module_name
        result = download_material(self._client(), material, output_dir=tmp_path)
        assert result["file_name"] == saved_as
        assert Path(result["local_path"]).name == saved_as

    @pytest.mark.parametrize("blank", ["", "   ", "\t"], ids=repr)
    def test_a_blank_file_name_is_named_after_its_module(self, tmp_path, blank):
        """Spaces say no more than nothing does. Taken for a name, three
        of them were saved as ``___``, and read as a file with no name."""
        material = {**self._material(blank), "module_name": "Week Three"}
        result = download_material(self._client(), material, output_dir=tmp_path)
        assert result["file_name"] == "Week_Three"
        assert os.listdir(tmp_path) == ["Week_Three"]
        assert extraction_file_name(material) == "Week_Three"
        # And what the progress line calls it is that module, not spaces.
        assert material_display_name(material).startswith("Week")
        assert material_display_name(material, fallback="material").startswith("Week")

    @pytest.mark.parametrize("name,listed,file_type", [
        ("token=answer.txt", "token=***.txt", "txt"),
        ("lexer_token=int.txt", "lexer_token=***.txt", "txt"),
        ("x%3Fwstoken%3Dabcdef.txt", "x%3Fwstoken%3D***.txt", "txt"),
        (f"notes-{NAME_TOKEN}.txt", "notes-***.txt", "txt"),
    ])
    def test_a_name_struck_in_place_keeps_its_extension(
        self, tmp_path, name, listed, file_type,
    ):
        """The value of a parameter runs to the end of the name.

        Striking it took the extension too, and a file a compilers course
        really has stopped being a text file: type "unknown", no pages.
        """
        text = b"Integer literals and their tokens."
        read = extract_material_content(self._client(text), self._material(name))
        assert read["filename"] == listed
        assert read["file_type"] == file_type
        assert read["pages"] and not read["warnings"]
        saved = download_material(
            self._client(text), self._material(name), output_dir=tmp_path,
        )
        assert saved["file_name"] == listed
        assert Path(saved["local_path"]).suffix == ".txt"

    @pytest.mark.parametrize("name,listed", [
        (f"token=abc.{_escaped(NAME_TOKEN, 2)}", "token=***"),
        ("token=answer.tar gz", "token=*** gz"),
        ("token=answer.p-d", "token=***"),
        ("token=answer", "token=***"),
    ], ids=["the hiding place", "not plain", "not plain either", "none"])
    def test_only_a_plain_extension_is_put_back(self, tmp_path, name, listed):
        result = download_material(
            self._client(), self._material(name), output_dir=tmp_path,
        )
        assert result["file_name"] == listed


class TestTheLinePrintedBeforeTheFetch:
    """``download`` and ``extract`` say what they are fetching, first.

    That line is written before the code that scrubs the name for the
    saved file and the result has run, and it quoted the name as the
    server sent it.
    """

    @pytest.fixture(autouse=True)
    def _configured(self):
        MoodleConfig(url="https://moodle.example.com", token=NAME_TOKEN)

    @staticmethod
    def _client(module_name: str, file_name: str = ""):
        client = MagicMock()
        client.base_url = "https://moodle.example.com"
        client.get_courses.return_value = [
            {"id": 42, "shortname": "ECON101", "fullname": "Economics 100"}
        ]
        client.get_course_contents.return_value = [{
            "id": 1, "name": "Week 1", "section": 1,
            "modules": [{
                "id": 13, "name": module_name, "modname": "resource",
                "contents": [{
                    **_make_file("x.txt", mimetype="text/plain"),
                    "filename": file_name,
                }],
            }],
        }]
        client.download_file.return_value = b"plain text"
        return client

    @staticmethod
    def _argv(command: str, tmp_path, *flags: str) -> list[str]:
        argv = [*flags, command, "42", "--week", "1"]
        return argv + (["--output", str(tmp_path)] if command == "download" else [])

    @pytest.mark.parametrize("flags", [(), ("--json",)], ids=["text", "json"])
    @pytest.mark.parametrize("command,line,field", [
        ("download", "Downloading download.txt...", "file_name"),
        ("extract", "Extracting material.txt...", "filename"),
    ])
    @pytest.mark.parametrize("depth", [1, 2, 4])
    def test_a_token_hidden_in_a_module_name_is_not_quoted(
        self, tmp_path, capsys, command, line, field, depth, flags,
    ):
        """The line names the file as the result will, and no other way."""
        from worsaga.cli import main

        client = self._client(f"notes-{_escaped(NAME_TOKEN, depth)}.txt")
        with patch("worsaga.cli._client", return_value=client):
            main(self._argv(command, tmp_path, *flags))
        captured = capsys.readouterr()
        assert line in captured.err
        assert not _gives_up(captured.err, NAME_TOKEN), captured.err
        assert not _gives_up(captured.err.replace("_", "%"), NAME_TOKEN)
        if flags:
            assert line.split()[1][:-3] == json.loads(captured.out)[field]

    @pytest.mark.parametrize("command,line", [
        ("download", "Downloading download.txt..."),
        ("extract", "Extracting material.txt..."),
    ])
    @pytest.mark.parametrize("depth", [1, 2, 4])
    def test_a_token_hidden_in_a_file_name_is_not_quoted(
        self, tmp_path, capsys, command, line, depth,
    ):
        """Given the name as the server sent it, not as a listing gives it.

        A listing replaces such a name already, so a record that came
        through one cannot show whether this line scrubs it as well. The
        line is printed from whatever record selection returns, and has
        to hold on its own.
        """
        from worsaga.cli import main

        as_sent = {
            "file_name": f"{_escaped(NAME_TOKEN, depth)}.txt",
            "module_name": "Slides",
            "file_url": "https://moodle.example.com/pluginfile.php/0/x.txt",
            "mime_type": "text/plain",
        }
        with patch("worsaga.cli._client", return_value=self._client("Slides")), \
             patch("worsaga.cli._select_week_material", return_value=as_sent):
            main(self._argv(command, tmp_path))
        captured = capsys.readouterr()
        assert line in captured.err
        assert not _gives_up(captured.out + captured.err, NAME_TOKEN)

    @pytest.mark.parametrize("module_name,file_name,shown", [
        ("Slides", "week1_slides.txt", "week1_slides.txt"),
        ("Week 1 notes", "", "Week 1 notes"),
        ("Slides", "100%25 done.txt", "100%25 done.txt"),
    ])
    def test_an_ordinary_name_is_announced_as_it_always_was(
        self, tmp_path, capsys, module_name, file_name, shown,
    ):
        """Guards the guard."""
        from worsaga.cli import main

        with patch(
            "worsaga.cli._client", return_value=self._client(module_name, file_name),
        ):
            main(self._argv("download", tmp_path))
        assert f"Downloading {shown}..." in capsys.readouterr().err


class TestWhatAProgressLineMayCallAMaterial:
    """The name printed before a download starts is read like any other."""

    @pytest.fixture(autouse=True)
    def _configured(self):
        MoodleConfig(url="https://moodle.example.com", token=NAME_TOKEN)

    @pytest.mark.parametrize("field", ["file_name", "module_name"])
    @pytest.mark.parametrize("depth", range(8))
    def test_it_never_holds_the_token(self, field, depth):
        material = {field: f"notes-{_escaped(NAME_TOKEN, depth)}.pdf"}
        shown = material_display_name(material)
        assert not _gives_up(shown, NAME_TOKEN)
        assert shown.endswith(".pdf")

    @pytest.mark.parametrize("material,shown", [
        ({"file_name": "week1_slides.pdf", "module_name": "Slides"}, "week1_slides.pdf"),
        ({"file_name": "", "module_name": "Week 1 notes"}, "Week 1 notes"),
        ({"file_name": "100%25 done.pdf"}, "100%25 done.pdf"),
        ({"file_name": "lexer_token=int.txt"}, "lexer_token=***.txt"),
        ({}, "download"),
    ])
    def test_an_ordinary_name_is_shown_as_it_is(self, material, shown):
        assert material_display_name(material) == shown


def _moodle_file_url(name: str, module_id: int = 13) -> str:
    """A file's link as Moodle builds it: its name, percent-encoded once more."""
    return (
        f"https://moodle.example.com/webservice/pluginfile.php/{module_id}"
        f"/mod_resource/content/1/{urllib.parse.quote(name)}"
    )


class TestAFileIsStillFoundByTheNameTheSiteGaveIt:
    """A listing withholds a name that hides a credential; asking by it works.

    That name is what somebody saw on the course page and typed into
    ``--match``. Once listings replaced it, asking for it found nothing,
    and the complaint quoted it back whole.
    """

    @pytest.fixture(autouse=True)
    def _configured(self):
        MoodleConfig(url="https://moodle.example.com", token=NAME_TOKEN)

    @staticmethod
    def _materials(name: str, address: str) -> list[dict]:
        sections = [{
            "id": 1, "name": "Week 1", "section": 1,
            "modules": [
                {
                    "id": 13, "name": "Handout", "modname": "resource",
                    "contents": [{
                        **_make_file("x.txt", mimetype="text/plain"),
                        "filename": name, "fileurl": address,
                    }],
                },
                {
                    "id": 14, "name": "Slides", "modname": "resource",
                    "contents": [_make_file("week1_slides.pdf")],
                },
            ],
        }]
        return extract_materials(sections, COURSE_ID)

    @pytest.mark.parametrize("linked", ["as Moodle links it", "unescaped"])
    @pytest.mark.parametrize("depth", [1, 2, 4])
    def test_the_name_or_part_of_it_still_picks_the_file(self, depth, linked):
        name = f"answers-{_escaped(NAME_TOKEN, depth)}.txt"
        address = (
            _moodle_file_url(name) if linked == "as Moodle links it"
            else f"https://moodle.example.com/pluginfile.php/0/{name}"
        )
        materials = self._materials(name, address)
        assert materials[0]["file_name"] == "download.txt"        # the premise
        for asked in (name, name.upper(), "answers-"):
            chosen = select_material(materials, match=asked)
            assert chosen["module_id"] == 13, asked
            assert chosen["file_name"] == "download.txt"
        assert select_material(materials, match="slides")["module_id"] == 14

    def test_an_ordinary_file_is_not_picked_by_its_link(self):
        """Guards the guard: only a name the listing withheld is read there."""
        materials = self._materials(
            "handout.txt", "https://moodle.example.com/pluginfile.php/0/elsewhere.txt",
        )
        with pytest.raises(MaterialSelectionError):
            select_material(materials, match="elsewhere")

    def test_a_link_naming_the_file_in_its_query_still_picks_it(self):
        """Moodle's other link form puts the path in ``?file=``, so the
        link's last path segment is ``pluginfile.php``."""
        name = f"answers-{_escaped(NAME_TOKEN, 2)}.txt"
        address = (
            "https://moodle.example.com/webservice/pluginfile.php?file="
            f"/13/mod_resource/content/1/{urllib.parse.quote(name)}"
        )
        materials = self._materials(name, address)

        assert select_material(materials, match=name)["module_id"] == 13
        assert select_material(materials, match="answers-")["module_id"] == 13

    def test_an_ordinary_file_is_not_picked_by_a_hidden_name_in_its_link(self):
        """Only the name the site gave the file, never one in its link."""
        hidden = f"answers-{_escaped(NAME_TOKEN, 2)}.txt"
        materials = self._materials(
            "handout.txt",
            f"https://moodle.example.com/pluginfile.php/0/{urllib.parse.quote(hidden)}",
        )

        with pytest.raises(MaterialSelectionError):
            select_material(materials, match="answers-")

    def test_the_name_kept_for_picking_is_never_shown_or_stored(self):
        name = f"answers-{_escaped(NAME_TOKEN, 2)}.txt"
        record = self._materials(name, _moodle_file_url("x.txt"))[0]

        for surface in (
            json.dumps(record), repr(record), str(record),
            json.dumps(strip_file_urls([record])), repr(dict(record)),
        ):
            assert name not in surface
            assert not _gives_up(surface, NAME_TOKEN), surface
        assert record == dict(record)

    @pytest.mark.parametrize("depth", [1, 2, 5])
    def test_a_name_that_matches_nothing_is_not_quoted_back(self, depth):
        materials = self._materials("handout.txt", _moodle_file_url("handout.txt"))
        with pytest.raises(MaterialSelectionError) as exc_info:
            select_material(
                materials, match=f"missing-{_escaped(NAME_TOKEN, depth)}.txt",
            )
        assert str(exc_info.value) == "No materials matching '***'."
        for surface in (str(exc_info.value), repr(exc_info.value)):
            assert not _gives_up(surface, NAME_TOKEN), surface

    @pytest.mark.parametrize("asked,quoted", [
        (f"missing-{NAME_TOKEN}.txt", "missing-***.txt"),
        ("100%25 done", "100%25 done"),
        ("nothing like this", "nothing like this"),
    ])
    def test_otherwise_what_was_asked_for_is_quoted_as_it_was(self, asked, quoted):
        materials = self._materials("handout.txt", _moodle_file_url("handout.txt"))
        with pytest.raises(MaterialSelectionError) as exc_info:
            select_material(materials, match=asked)
        assert str(exc_info.value) == f"No materials matching '{quoted}'."


class _HiddenNameDemoClient(DemoMoodleClient):
    """The demo site with one more file in ECON101's week 3.

    Its name hides the configured token behind two layers of
    percent-escapes, and its link is built from the name as Moodle
    builds one.
    """

    NAME = f"answers-{_escaped(NAME_TOKEN, 2)}.txt"
    ADDRESS = (
        f"{DEMO_BASE_URL}/webservice/pluginfile.php/990013/mod_resource/"
        f"content/1/{urllib.parse.quote(NAME)}"
    )
    BODY = b"Problem Set 3 answers: elasticity is the ratio of two changes."

    def get_course_contents(self, course_id):
        sections = super().get_course_contents(course_id)
        for section in sections:
            if section.get("name", "").startswith("Week 3"):
                section["modules"].append({
                    "id": 990013, "name": "Problem Set 3 key", "modname": "resource",
                    "contents": [{
                        "type": "file", "filename": self.NAME, "filepath": "/",
                        "fileurl": self.ADDRESS, "filesize": len(self.BODY),
                        "mimetype": "text/plain", "timemodified": 1000,
                    }],
                })
        return sections

    def download_file(self, fileurl, **kwargs):
        if fileurl == self.ADDRESS:
            return self.BODY
        return super().download_file(fileurl, **kwargs)


class TestAskingByTheWithheldNameOnEverySurface:
    """The same request through the command line and both MCP tools."""

    @pytest.fixture(autouse=True)
    def _configured(self):
        MoodleConfig(url="https://moodle.example.com", token=NAME_TOKEN)

    MISSING = f"missing-{_escaped(NAME_TOKEN, 2)}.txt"

    @pytest.mark.parametrize("flags", [(), ("--json",)], ids=["text", "json"])
    @pytest.mark.parametrize("command", ["download", "extract"])
    def test_the_command_line_finds_it(
        self, tmp_path, capsys, monkeypatch, command, flags,
    ):
        from worsaga import cli

        monkeypatch.setattr(cli, "DemoMoodleClient", _HiddenNameDemoClient)
        argv = [
            "--demo", *flags, command, "ECON101", "--week", "3",
            "--match", _HiddenNameDemoClient.NAME,
        ]
        if command == "download":
            argv += ["--output", str(tmp_path)]
        cli.main(argv)
        captured = capsys.readouterr()
        assert not _gives_up(captured.out + captured.err, NAME_TOKEN)
        if command == "download":
            saved = tmp_path / "download.txt"
            assert saved.read_bytes() == _HiddenNameDemoClient.BODY
        else:
            assert "ratio of two changes" in captured.out

    @pytest.mark.parametrize("flags", [(), ("--json",)], ids=["text", "json"])
    @pytest.mark.parametrize("command", ["download", "extract"])
    def test_the_command_line_does_not_quote_what_it_could_not_find(
        self, tmp_path, capsys, monkeypatch, command, flags,
    ):
        from worsaga import cli

        monkeypatch.setattr(cli, "DemoMoodleClient", _HiddenNameDemoClient)
        argv = [
            "--demo", *flags, command, "ECON101", "--week", "3",
            "--match", self.MISSING,
        ]
        if command == "download":
            argv += ["--output", str(tmp_path)]
        with pytest.raises(SystemExit) as exc_info:
            cli.main(argv)
        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert "No materials matching '***'." in captured.out + captured.err
        assert not _gives_up(captured.out + captured.err, NAME_TOKEN)

    @pytest.mark.parametrize("tool", ["download_material", "extract_material"])
    def test_the_mcp_tools_find_it(self, tmp_path, tool):
        from worsaga import mcp_server

        client = _HiddenNameDemoClient()
        with patch.object(mcp_server, "_get_client", return_value=client), \
             patch.object(mcp_server, "default_downloads_dir", return_value=tmp_path):
            found = getattr(mcp_server, tool)(
                "ECON101", "3", match=_HiddenNameDemoClient.NAME,
            )
            missing = getattr(mcp_server, tool)("ECON101", "3", match=self.MISSING)
        assert "error" not in found, found
        assert found.get("file_name", found.get("filename")) == "download.txt"
        assert missing["error"] == "No materials matching '***'."
        assert missing["candidates"] == []
        for result in (found, missing):
            assert not _gives_up(json.dumps(result), NAME_TOKEN)


# ── _sanitize_filename ──────────────────────────────────────────


class TestSanitizeFilename:
    def test_normal_filename_unchanged(self):
        assert _sanitize_filename("slides.pdf") == "slides.pdf"

    def test_spaces_replaced(self):
        assert _sanitize_filename("my file.pdf") == "my_file.pdf"

    def test_special_chars_replaced(self):
        result = _sanitize_filename("file@#$.pdf")
        assert "@" not in result
        assert "#" not in result
        assert "$" not in result
        assert result.endswith(".pdf")

    def test_preserves_hyphens_and_underscores(self):
        assert _sanitize_filename("my-file_v2.pdf") == "my-file_v2.pdf"


# ── candidate_summary ───────────────────────────────────────────


class TestCandidateSummary:
    def test_includes_expected_fields(self):
        material = {
            "file_name": "slides.pdf",
            "module_name": "Lecture",
            "section_name": "Week 1",
            "mime_type": "application/pdf",
            "file_size": 1024,
            "view_url": "https://example.com/view",
        }
        summary = candidate_summary(material, 2)
        assert summary["index"] == 2
        assert summary["file_name"] == "slides.pdf"
        assert summary["module_name"] == "Lecture"
        assert summary["section_name"] == "Week 1"
        assert summary["mime_type"] == "application/pdf"
        assert summary["file_size"] == 1024
        assert summary["view_url"] == "https://example.com/view"
        assert candidate_summary({**material, "file_size": "42"}, 2)["file_size"] == 42

    def test_excludes_file_url(self):
        material = {
            "file_name": "slides.pdf",
            "file_url": "https://moodle.example.com/pluginfile.php/123/slides.pdf",
        }
        summary = candidate_summary(material, 0)
        assert "file_url" not in summary


# ── CLI download command ────────────────────────────────────────


class TestCmdDownloadParser:
    def test_download_command_parses(self):
        from worsaga.cli import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["download", "ECON101", "--week", "3"])
        assert args.command == "download"
        assert args.course == "ECON101"
        assert args.week == "3"
        assert args.match is None
        assert args.index is None
        assert args.output is None

    def test_download_with_all_options(self):
        from worsaga.cli import _build_parser

        parser = _build_parser()
        args = parser.parse_args([
            "download", "42", "--week", "3",
            "--match", "slides", "--index", "0",
            "--output", "/tmp/downloads",
        ])
        assert args.course == "42"
        assert args.week == "3"
        assert args.match == "slides"
        assert args.index == 0
        assert args.output == "/tmp/downloads"


class TestCmdDownloadExecution:
    """Test cmd_download with mocked client."""

    def _mock_client(self):
        client = MagicMock()
        client.base_url = "https://moodle.example.com"
        client.get_courses.return_value = [
            {"id": 42, "shortname": "ECON101", "fullname": "Economics 100"}
        ]
        client.get_course_contents.return_value = SAMPLE_SECTIONS
        client.download_file.return_value = b"%PDF-fake"
        return client

    @patch("worsaga.cli._client")
    def test_download_single_match_json(self, mock_client_fn, tmp_path, capsys):
        client = self._mock_client()
        mock_client_fn.return_value = client

        from worsaga.cli import main

        main([
            "--json", "download", "42", "--week", "3",
            "--match", "seminar", "--output", str(tmp_path),
        ])

        captured = capsys.readouterr()
        result = json.loads(captured.out)
        assert result["file_name"] == "week3_seminar.pdf"
        assert result["module_name"] == "Seminar Notes"
        assert "local_path" in result
        assert "token" not in captured.out.lower()

    @patch("worsaga.cli._client")
    def test_download_ambiguous_json(self, mock_client_fn, capsys):
        client = self._mock_client()
        mock_client_fn.return_value = client

        from worsaga.cli import main

        with pytest.raises(SystemExit) as exc_info:
            main(["--json", "download", "42", "--week", "3"])
        assert exc_info.value.code == 1

        captured = capsys.readouterr()
        result = json.loads(captured.out)
        assert "error" in result
        assert "candidates" in result
        assert len(result["candidates"]) == 3
        # Candidates should not contain file_url
        for c in result["candidates"]:
            assert "file_url" not in c

    @pytest.mark.parametrize("command", ["download", "extract"])
    @pytest.mark.parametrize("blank", ["   ", "\t"], ids=repr)
    def test_a_blank_file_name_is_listed_by_its_module(
        self, tmp_path, capsys, command, blank,
    ):
        """Neither of two chosen: the list a person picks from calls a file
        whose name is spaces alone after its module, as the line printed
        before a fetch does, rather than printing the spaces."""
        from worsaga.cli import main

        client = self._mock_client()
        client.get_course_contents.return_value = [{
            "id": 101, "name": "Week 3", "section": 3,
            "modules": [
                {
                    "id": 2010, "name": "Week Three.exe", "modname": "resource",
                    "contents": [{**_make_file("x.pdf"), "filename": blank}],
                },
                {
                    "id": 2011, "name": "Seminar Notes", "modname": "resource",
                    "contents": [_make_file("week3_seminar.pdf")],
                },
            ],
        }]
        argv = [command, "42", "--week", "3"]
        if command == "download":
            argv += ["--output", str(tmp_path)]

        with patch("worsaga.cli._client", return_value=client), \
             pytest.raises(SystemExit) as exc_info:
            main(argv)

        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert "  [0] Week Three.exe  (Week 3)\n" in err
        assert "  [1] week3_seminar.pdf  (Week 3)\n" in err

    @patch("worsaga.cli._client")
    def test_download_by_index_json(self, mock_client_fn, tmp_path, capsys):
        client = self._mock_client()
        mock_client_fn.return_value = client

        from worsaga.cli import main

        main([
            "--json", "download", "42", "--week", "3",
            "--index", "2", "--output", str(tmp_path),
        ])

        captured = capsys.readouterr()
        result = json.loads(captured.out)
        assert result["file_name"] == "markets_chapter.pdf"

    @patch("worsaga.cli._client")
    def test_download_no_materials_json(self, mock_client_fn, capsys):
        client = self._mock_client()
        client.get_course_contents.return_value = [
            {"id": 200, "name": "Week 99: Empty", "section": 99, "modules": []},
        ]
        mock_client_fn.return_value = client

        from worsaga.cli import main

        with pytest.raises(SystemExit) as exc_info:
            main(["--json", "download", "42", "--week", "99"])
        assert exc_info.value.code == 1

    @patch("worsaga.cli._client")
    def test_download_human_output(self, mock_client_fn, tmp_path, capsys):
        client = self._mock_client()
        mock_client_fn.return_value = client

        from worsaga.cli import main

        main([
            "download", "42", "--week", "3",
            "--match", "slides", "--output", str(tmp_path),
        ])

        captured = capsys.readouterr()
        assert "Saved:" in captured.out
        assert "week3_slides.pdf" in captured.out


class TestDefaultDestinationAndRepositoryWarning:
    """Where a CLI download lands, and when Worsaga says so.

    Downloads used to land in the working directory, which on a developer
    machine is frequently a git checkout — one ``git add -A`` away from
    publishing somebody else's copyrighted teaching material.
    """

    def _mock_client(self):
        client = MagicMock()
        client.base_url = "https://moodle.example.com"
        client.get_courses.return_value = [
            {"id": 42, "shortname": "ECON101", "fullname": "Economics 100"}
        ]
        client.get_course_contents.return_value = SAMPLE_SECTIONS
        client.download_file.return_value = b"%PDF-fake"
        return client

    @patch("worsaga.cli._client")
    def test_default_lands_in_the_downloads_dir_not_the_cwd(
        self, mock_client_fn, tmp_path, monkeypatch, capsys,
    ):
        from worsaga.cli import main

        mock_client_fn.return_value = self._mock_client()
        elsewhere = tmp_path / "cwd"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        downloads = tmp_path / "worsaga-downloads"
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(downloads))

        main(["--json", "download", "42", "--week", "3", "--match", "slides"])

        result = json.loads(capsys.readouterr().out)
        assert Path(result["local_path"]).parent == downloads
        assert list(elsewhere.iterdir()) == []

    @patch("worsaga.cli._client")
    def test_output_dot_still_writes_to_the_working_directory(
        self, mock_client_fn, tmp_path, monkeypatch, capsys,
    ):
        from worsaga.cli import main

        mock_client_fn.return_value = self._mock_client()
        monkeypatch.chdir(tmp_path)

        main([
            "--json", "download", "42", "--week", "3",
            "--match", "slides", "--output", ".",
        ])

        result = json.loads(capsys.readouterr().out)
        # Resolved to an absolute path, so what is printed is actionable.
        assert Path(result["local_path"]).parent == tmp_path.resolve()

    @patch("worsaga.cli._client")
    def test_human_output_states_the_full_resolved_destination(
        self, mock_client_fn, tmp_path, monkeypatch, capsys,
    ):
        from worsaga.cli import main

        mock_client_fn.return_value = self._mock_client()
        downloads = tmp_path / "worsaga-downloads"
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(downloads))

        main(["download", "42", "--week", "3", "--match", "slides"])

        out = capsys.readouterr().out
        assert "Saved:" in out
        # The whole point of moving the default: the user has to be able
        # to find the file afterwards.
        assert str(downloads) in out


class TestGitWorktreeDetection:
    def test_plain_directory_is_not_a_worktree(self, tmp_path):
        from worsaga.cli import _git_worktree_root

        assert _git_worktree_root(tmp_path) is None

    def test_directory_with_a_git_directory(self, tmp_path):
        from worsaga.cli import _git_worktree_root

        (tmp_path / ".git").mkdir()
        nested = tmp_path / "downloads" / "econ"
        nested.mkdir(parents=True)
        assert _git_worktree_root(nested) == tmp_path.resolve()

    def test_git_file_counts_too(self, tmp_path):
        """A linked worktree or submodule has .git as a *file*."""
        from worsaga.cli import _git_worktree_root

        (tmp_path / ".git").write_text("gitdir: ../.git/worktrees/x\n")
        assert _git_worktree_root(tmp_path) == tmp_path.resolve()


class TestRepositoryWarningSurface:
    def _mock_client(self):
        client = MagicMock()
        client.base_url = "https://moodle.example.com"
        client.get_courses.return_value = [
            {"id": 42, "shortname": "ECON101", "fullname": "Economics 100"}
        ]
        client.get_course_contents.return_value = SAMPLE_SECTIONS
        client.download_file.return_value = b"%PDF-fake"
        return client

    @patch("worsaga.cli._client")
    def test_warns_when_the_destination_is_the_repository_root(
        self, mock_client_fn, tmp_path, capsys,
    ):
        from worsaga.cli import main

        mock_client_fn.return_value = self._mock_client()
        (tmp_path / ".git").mkdir()

        main([
            "download", "42", "--week", "3", "--match", "slides",
            "--output", str(tmp_path),
        ])

        err = capsys.readouterr().err
        assert "is a git repository" in err
        assert "copyrighted" in err
        # A warning, never a refusal.
        assert (tmp_path / "week3_slides.pdf").exists()

    @patch("worsaga.cli._client")
    def test_warns_when_the_destination_is_nested_in_a_repository(
        self, mock_client_fn, tmp_path, capsys,
    ):
        from worsaga.cli import main

        mock_client_fn.return_value = self._mock_client()
        (tmp_path / ".git").mkdir()
        nested = tmp_path / "downloads" / "econ"

        main([
            "download", "42", "--week", "3", "--match", "slides",
            "--output", str(nested),
        ])

        err = capsys.readouterr().err
        # Names the repository root, not just the destination, so the user
        # can see which checkout they are about to add the file to.
        assert f"inside the git repository at {tmp_path.resolve()}" in err
        assert (nested / "week3_slides.pdf").exists()

    @patch("worsaga.cli._client")
    def test_no_warning_outside_a_repository(
        self, mock_client_fn, tmp_path, capsys,
    ):
        from worsaga.cli import main

        mock_client_fn.return_value = self._mock_client()

        main([
            "download", "42", "--week", "3", "--match", "slides",
            "--output", str(tmp_path),
        ])

        assert "git repository" not in capsys.readouterr().err

    @patch("worsaga.cli._client")
    def test_quiet_suppresses_the_warning(
        self, mock_client_fn, tmp_path, capsys,
    ):
        from worsaga.cli import main

        mock_client_fn.return_value = self._mock_client()
        (tmp_path / ".git").mkdir()

        main([
            "download", "42", "--week", "3", "--match", "slides",
            "--output", str(tmp_path), "-q",
        ])

        assert "git repository" not in capsys.readouterr().err
