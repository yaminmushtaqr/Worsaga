"""Tests for an index whose full-text tables this SQLite cannot read.

From SQLite 3.42 the secure deletion the index turns on rewrites its
full-text tables, after the first deletion, in a format older versions
refuse. SQLite 3.36 reading such an index (written by 3.49) raises
"invalid fts5 file format (found 5, expected 4) - run 'rebuild'". The
running SQLite raises the same error, from the same check, for a format
newer than its own, which is how these tests provoke it.
"""

import sqlite3
from unittest.mock import patch

import pytest

from worsaga.textindex import (
    IndexFormatError,
    TextIndexStore,
    build_text_index,
    search_text_index,
)

SITE = "https://moodle.example.com"
USERID = 7


class _Client:
    """One course with one plain-text file."""

    base_url = SITE
    verified_userid = USERID

    def get_courses(self):
        return [{"id": 201, "shortname": "AA101", "fullname": "Course A"}]

    def get_course_contents(self, course_id):
        return [{"id": 1, "section": 1, "name": "Week 1", "modules": [{
            "id": 10, "name": "Notes", "modname": "resource",
            "contents": [{
                "type": "file", "filename": "aa-notes.txt", "filepath": "/",
                "fileurl": f"{SITE}/webservice/pluginfile.php/10/aa-notes.txt",
                "filesize": 30, "timemodified": 1000,
            }],
        }]}]

    def download_file(self, fileurl):
        return b"Alpha covers gradient descent."


def _break_fts_format(index_path):
    """Give the full-text tables a format version this SQLite does not know."""
    conn = sqlite3.connect(index_path)
    conn.execute("UPDATE pages_config SET v = 99 WHERE k = 'version'")
    conn.commit()
    conn.close()


@pytest.fixture
def broken(tmp_path):
    index_path = tmp_path / "search.db"
    result = build_text_index(_Client(), index_path=index_path)
    assert result["files_indexed"] == 1
    _break_fts_format(index_path)
    return index_path


def _check_message(text, index_path):
    assert "worsaga purge --index --yes" in text
    assert "'worsaga index'" in text
    assert sqlite3.sqlite_version in text
    # Nothing a tool result may not carry, and not SQLite's own advice,
    # which names a command nobody using Worsaga can run.
    assert str(index_path) not in text
    assert "/" not in text and "\\" not in text
    assert "rebuild'" not in text


def test_the_index_is_readable_until_its_format_is_not(tmp_path):
    index_path = tmp_path / "search.db"
    build_text_index(_Client(), index_path=index_path)
    found = search_text_index(SITE, "gradient", index_path=index_path)
    assert len(found["hits"]) == 1


def test_opening_says_what_happened_and_how_to_fix_it(broken):
    with pytest.raises(IndexFormatError) as caught:
        TextIndexStore(broken)
    _check_message(str(caught.value), broken)


def test_a_search_says_the_same(broken):
    with pytest.raises(IndexFormatError) as caught:
        search_text_index(SITE, "gradient", index_path=broken)
    _check_message(str(caught.value), broken)


def test_a_build_refuses_before_writing(broken):
    result = build_text_index(_Client(), index_path=broken)
    assert result["outcome"] == "failed"
    assert result["write_refused"] is True
    assert any("worsaga purge --index --yes" in w for w in result["warnings"])
    conn = sqlite3.connect(broken)
    try:
        assert conn.execute(
            "SELECT v FROM pages_config WHERE k = 'version'"
        ).fetchone()[0] == 99
    finally:
        conn.close()


def test_the_mcp_search_passes_the_words_and_no_path(broken, monkeypatch):
    from worsaga import mcp_server

    monkeypatch.setenv("WORSAGA_INDEX_PATH", str(broken))
    with patch.object(mcp_server, "_get_client", return_value=_Client()):
        result = mcp_server.search_text("gradient")
    assert result["error_code"] == "index_unavailable"
    _check_message(result["error"], broken)


def test_the_mcp_build_passes_the_words_and_no_path(broken, monkeypatch):
    # The version marker is fine, so a look at it finds nothing to say,
    # and the fixed sentence for a store that would not open said less.
    from worsaga import mcp_server

    monkeypatch.setenv("WORSAGA_INDEX_PATH", str(broken))
    with patch.object(mcp_server, "_get_client", return_value=_Client()):
        result = mcp_server.build_search_index()
    assert result["outcome"] == "failed"
    assert result["write_refused"] is True
    assert len(result["warnings"]) == 1
    _check_message(result["warnings"][0], broken)


def test_the_command_line_says_it_and_exits_one(broken, monkeypatch, capsys):
    from worsaga import cli

    monkeypatch.setenv("WORSAGA_INDEX_PATH", str(broken))
    monkeypatch.setattr(cli, "_client", lambda args: _Client())
    with pytest.raises(SystemExit) as stopped:
        cli.main(["search-text", "gradient"])
    assert stopped.value.code == 1
    assert "worsaga purge --index --yes" in capsys.readouterr().err
