"""An agent cannot have Worsaga save a file that acts when it is opened.

The MCP server saves course files because an agent asked, not because the
person did, so a program, a script, a shortcut, a macro-enabled Office
file or a disk image is refused unless the person running the server
allowed it in the server's environment. The command line is the person's
own request: it saves the file and says what kind of file it is.
"""

import inspect
from unittest.mock import patch

import pytest

from worsaga import cli, downloadpolicy, mcp_server
from worsaga.cli import main
from worsaga.demo import DemoMoodleClient

_PROGRAM = b"MZ\x90\x00 not really a program"

#: (file name, declared type, bytes) planted in week 3 of the demo course.
_PLANTED = [
    ("setup.exe", "application/x-msdownload", _PROGRAM),
    ("notes.docm", "application/vnd.ms-word.document.macroEnabled.12", b"PK"),
    ("helper.py", "text/x-python", b"print('hello')\n"),
    # Named like a document, declared as a program: either is enough.
    ("handout.pdf", "application/x-msdownload", _PROGRAM),
    # Named like a program behind a direction override and a colour code.
    ("lecture\u202e\x1b[0m.exe", "application/octet-stream", _PROGRAM),
    ("starter-code.zip", "application/zip", b"PK\x03\x04"),
    ("reading-list.txt", "text/plain", b"Chapter 3, sections 1 and 2.\n"),
]


class RiskyDemoClient(DemoMoodleClient):
    """The demo site with one of each kind of file in week 3."""

    def get_course_contents(self, course_id):
        sections = super().get_course_contents(course_id)
        for section in sections:
            if "Week 3" in section.get("name", ""):
                for number, (name, declared, data) in enumerate(_PLANTED):
                    section["modules"].append({
                        "id": 991000 + number, "name": f"Planted file {number}",
                        "modname": "resource",
                        "contents": [{
                            "type": "file", "filename": name,
                            "fileurl": f"{self.base_url}/pluginfile.php/r{number}",
                            "filesize": len(data), "timemodified": 1000,
                            "mimetype": declared,
                        }],
                    })
        return sections

    def download_file(self, fileurl, **kwargs):
        if "/pluginfile.php/r" in fileurl:
            return _PLANTED[int(fileurl.rsplit("/r", 1)[1])][2]
        return super().download_file(fileurl, **kwargs)


def _number(name):
    return next(n for n, planted in enumerate(_PLANTED) if planted[0] == name)


# ── The policy itself ────────────────────────────────────────────


class TestWhatIsRefused:
    @pytest.mark.parametrize(
        ("name", "kind"),
        [
            ("setup.exe", "program"), ("Installer.MSI", "program"),
            ("tool.jar", "program"), ("app.apk", "program"),
            ("run.bat", "script"), ("macro.vbs", "script"),
            ("profile.ps1", "script"), ("helper.py", "script"),
            ("open.command", "script"),
            ("course.lnk", "shortcut"), ("site.url", "shortcut"),
            ("launcher.desktop", "shortcut"),
            ("budget.xlsm", "macro"), ("deck.pptm", "macro"),
            ("notes.docm", "macro"),
            ("disk.iso", "disk_image"), ("installer.dmg", "disk_image"),
            # Read the way a desktop reads it: trailing dots and spaces
            # dropped, compatibility forms folded, hidden characters gone.
            ("notes.exe.", "program"), ("notes.exe ", "program"),
            ("notes\uff0eexe", "program"), ("notes.e\u200dxe", None),
            ("lecture\u202e\x1b[0m.exe", "program"),
            ("C:\\course\\setup.exe", "program"),
        ],
    )
    def test_a_file_is_judged_by_its_name(self, name, kind):
        assert downloadpolicy.risk_kind(name) == kind

    @pytest.mark.parametrize(
        "name",
        [
            "slides.pdf", "notes.docx", "deck.pptx", "data.xlsx",
            "notes.doc", "sheet.xls", "starter-code.zip", "data.tar.gz",
            "page.html", "figure.svg", "lab.sh", "Main.java", "README",
            "notes.txt", "exe",
        ],
    )
    def test_documents_archives_and_source_are_not_refused(self, name):
        assert downloadpolicy.risk_kind(name) is None

    @pytest.mark.parametrize(
        ("declared", "kind"),
        [
            ("application/x-msdownload", "program"),
            ("Application/X-MSDownload; charset=binary", "program"),
            ("application/vnd.ms-excel.sheet.macroEnabled.12", "macro"),
            ("application/x-apple-diskimage", "disk_image"),
            ("text/javascript", "script"),
            ("application/pdf", None),
            ("application/zip", None),
            ("", None),
        ],
    )
    def test_a_file_is_judged_by_its_declared_type(self, declared, kind):
        assert downloadpolicy.risk_kind("file.bin", declared_type=declared) == kind

    def test_either_the_name_or_the_type_is_enough(self):
        assert downloadpolicy.risk_kind(
            "handout.pdf", declared_type="application/x-msdownload",
        ) == "program"
        assert downloadpolicy.risk_kind(
            "setup.exe", declared_type="application/pdf",
        ) == "program"

    def test_only_the_one_value_lifts_the_default(self):
        refused = {"error", "error_code", "reason"}
        for value in ("", "1", "yes", "true", "allowed", "deny"):
            environ = {downloadpolicy.RISKY_DOWNLOADS_ENV: value}
            assert set(downloadpolicy.refusal("setup.exe", environ=environ)) == refused
        for value in ("allow", " Allow "):
            environ = {downloadpolicy.RISKY_DOWNLOADS_ENV: value}
            assert downloadpolicy.refusal("setup.exe", environ=environ) is None

    def test_a_name_is_redacted_before_it_is_stripped_in_both_messages(self):
        from worsaga.redact import remember_secret

        # Shaped like a token, assembled so no tracked file holds one.
        secret = "6d5c4b3a" + "29180f7e" + "6d5c4b3a" + "29180f7e"
        remember_secret(secret)
        # An escape followed by a hexadecimal digit is a whole escape
        # sequence: stripped first, the name kept 31 of the 32 characters.
        name = f"\x1b{secret}.exe"
        for message in (
            downloadpolicy.refusal(name, environ={})["error"],
            downloadpolicy.caution(name),
        ):
            assert secret[1:] not in message
            assert "is a program or an installer" in message

    def test_the_refusal_says_what_and_who_can_change_it(self):
        refused = downloadpolicy.refusal("setup.exe", environ={})
        assert refused["error_code"] == "download_refused"
        assert refused["reason"] == "program"
        assert "setup.exe" in refused["error"]
        assert downloadpolicy.RISKY_DOWNLOADS_ENV in refused["error"]
        assert refused["error_code"] in mcp_server.ERROR_CODES


# ── Through the MCP tools ────────────────────────────────────────


def _download(tmp_path, name, **kwargs):
    with patch.object(mcp_server, "_get_client", return_value=RiskyDemoClient()), \
         patch.object(mcp_server, "default_downloads_dir", return_value=tmp_path):
        return mcp_server.download_material(
            "ECON101", "3", index=_index_of(name), **kwargs,
        )


def _extract(name):
    with patch.object(mcp_server, "_get_client", return_value=RiskyDemoClient()):
        return mcp_server.extract_material("ECON101", "3", index=_index_of(name))


def _index_of(name):
    """The position the week's listing gives the planted file *name*."""
    from worsaga.materials import get_section_materials

    client = RiskyDemoClient()
    materials = get_section_materials(
        client.get_course_contents(101), 101, "3", base_url=client.base_url,
    )
    for index, material in enumerate(materials):
        if material["module_name"] == f"Planted file {_number(name)}":
            return index
    raise AssertionError(name)


class TestTheMcpServer:
    @pytest.mark.parametrize(
        ("name", "reason"),
        [
            ("setup.exe", "program"), ("notes.docm", "macro"),
            ("helper.py", "script"), ("handout.pdf", "program"),
            ("lecture\u202e\x1b[0m.exe", "program"),
        ],
    )
    def test_a_file_that_acts_when_opened_is_not_saved(
        self, tmp_path, monkeypatch, name, reason,
    ):
        monkeypatch.delenv(downloadpolicy.RISKY_DOWNLOADS_ENV, raising=False)
        result = _download(tmp_path, name)
        assert result["error_code"] == "download_refused", result
        assert result["reason"] == reason
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize("name", ["starter-code.zip", "reading-list.txt"])
    def test_other_files_are_saved_as_before(self, tmp_path, monkeypatch, name):
        monkeypatch.delenv(downloadpolicy.RISKY_DOWNLOADS_ENV, raising=False)
        result = _download(tmp_path, name)
        assert "error" not in result, result
        assert (tmp_path / result["file_name"]).read_bytes() == (
            _PLANTED[_number(name)][2]
        )

    def test_the_person_running_the_server_can_allow_them(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.setenv(downloadpolicy.RISKY_DOWNLOADS_ENV, "allow")
        result = _download(tmp_path, "setup.exe")
        assert "error" not in result, result
        assert (tmp_path / "setup.exe").read_bytes() == _PROGRAM

    def test_an_agent_cannot_allow_them(self):
        # The override lives in the server's environment. No tool that
        # fetches a file takes an argument that could stand in for it.
        for tool in (mcp_server.download_material, mcp_server.extract_material):
            parameters = set(inspect.signature(tool).parameters)
            assert parameters <= {
                "course_id", "week", "match", "index", "output_dir",
                "max_chars", "clean", "include_markdown",
            }, parameters

    def test_extraction_refuses_a_file_it_would_otherwise_read(self, monkeypatch):
        monkeypatch.delenv(downloadpolicy.RISKY_DOWNLOADS_ENV, raising=False)
        # Named like a PDF, so the extractor would read it; declared a
        # program, so it is refused the same way a download is.
        result = _extract("handout.pdf")
        assert result["error_code"] == "download_refused", result
        assert result["reason"] == "program"

    def test_extraction_of_a_file_it_cannot_read_is_unchanged(self, monkeypatch):
        monkeypatch.delenv(downloadpolicy.RISKY_DOWNLOADS_ENV, raising=False)
        result = _extract("setup.exe")
        assert result.get("error_code") != "download_refused", result
        assert result["file_type"] == "exe"
        assert result["pages"] == []

    def test_extraction_of_a_document_is_unchanged(self, monkeypatch):
        monkeypatch.delenv(downloadpolicy.RISKY_DOWNLOADS_ENV, raising=False)
        result = _extract("reading-list.txt")
        assert "Chapter 3" in result["pages"][0]["text"]


# ── Through the command line ─────────────────────────────────────


class TestTheCommandLine:
    def _download(self, argv, capsys):
        with patch.object(cli, "DemoMoodleClient", RiskyDemoClient):
            main(["--demo", *argv])
        return capsys.readouterr()

    def test_it_saves_what_it_is_asked_for_and_says_what_it_is(
        self, tmp_path, capsys, monkeypatch,
    ):
        monkeypatch.delenv(downloadpolicy.RISKY_DOWNLOADS_ENV, raising=False)
        captured = self._download(
            ["download", "ECON101", "--week", "3",
             "--index", str(_index_of("setup.exe")), "--output", str(tmp_path)],
            capsys,
        )
        assert (tmp_path / "setup.exe").read_bytes() == _PROGRAM
        cautions = [
            line for line in captured.err.splitlines() if "program" in line
        ]
        assert len(cautions) == 1, captured.err
        assert "setup.exe" in cautions[0]
        assert "Saved:" in captured.out

    def test_json_output_is_unchanged_and_the_caution_goes_to_stderr(
        self, tmp_path, capsys,
    ):
        import json

        captured = self._download(
            ["--json", "download", "ECON101", "--week", "3",
             "--index", str(_index_of("notes.docm")), "--output", str(tmp_path)],
            capsys,
        )
        assert json.loads(captured.out)["file_name"] == "notes.docm"
        assert "macros" in captured.err

    def test_an_ordinary_file_gets_no_caution(self, tmp_path, capsys):
        captured = self._download(
            ["download", "ECON101", "--week", "3",
             "--index", str(_index_of("starter-code.zip")),
             "--output", str(tmp_path)],
            capsys,
        )
        assert "Caution" not in captured.err
        assert (tmp_path / "starter-code.zip").exists()
