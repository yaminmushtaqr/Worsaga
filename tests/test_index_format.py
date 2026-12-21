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


def _raw(index_path, *statements):
    conn = sqlite3.connect(index_path, isolation_level=None)
    try:
        for statement in statements:
            conn.execute(statement)
    finally:
        conn.close()


@pytest.mark.parametrize("opener", [TextIndexStore, TextIndexStore.open_for_removal])
def test_an_index_without_secure_deletion_set_says_the_same(broken, opener):
    """Setting the option is a write into the full-text table, which
    this SQLite refuses in its own words; the format is asked first."""
    _raw(broken, "DELETE FROM pages_config WHERE k = 'secure-delete'")
    before = broken.read_bytes()

    with pytest.raises(IndexFormatError) as caught:
        opener(broken)

    _check_message(str(caught.value), broken)
    assert broken.read_bytes() == before


def test_opening_creates_nothing_in_an_index_it_cannot_read(broken):
    """"Nothing in it was changed" has to be true when it is said."""
    _raw(broken, "DROP TABLE extraction_failures")
    before = broken.read_bytes()

    with pytest.raises(IndexFormatError):
        TextIndexStore(broken)

    assert broken.read_bytes() == before
    conn = sqlite3.connect(broken)
    try:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'extraction_failures'"
        ).fetchone() is None
    finally:
        conn.close()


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


class TestTheAdvisedPurge:
    """'worsaga purge --index --yes' is what the message says to run."""

    @pytest.fixture(autouse=True)
    def _this_account(self, broken, monkeypatch, tmp_path):
        from worsaga import autosync

        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(broken))
        monkeypatch.setenv("WORSAGA_URL", SITE)
        monkeypatch.setenv("WORSAGA_USERID", str(USERID))
        monkeypatch.setattr(
            autosync, "autosync_record_path", lambda: tmp_path / "autosync.json",
        )
        monkeypatch.setattr(autosync, "autosync_status", lambda: {"state": "absent"})

    def _run(self, argv, capsys):
        from worsaga.cli import main

        code = 0
        try:
            main(argv)
        except SystemExit as exc:
            code = exc.code or 0
        return code, " ".join(capsys.readouterr().out.split())

    def test_it_removes_an_index_of_this_account_alone(self, broken, capsys):
        code, out = self._run(["purge", "--index", "--yes"], capsys)

        assert code == 0, out
        assert not broken.exists()

    @pytest.mark.parametrize("owner, flag", [
        ("nobody", "--quarantined"), ("another account", "--all-accounts"),
    ])
    def test_one_holding_more_says_what_to_add_and_changes_nothing(
        self, broken, owner, flag, capsys,
    ):
        """Keeping some documents means deleting the others' pages, which
        this SQLite cannot do; the listing says so, not SQLite mid-run."""
        from worsaga.principal import scope_key

        # An older document under a bare site no stamp names, or one
        # filed under another user id of this site.
        key = (
            "https://old.test.invalid" if owner == "nobody"
            else scope_key(SITE, USERID + 1)
        )
        _raw(broken, (
            "INSERT INTO documents (site, doc_key, course_id, fingerprint,"
            f" page_count, indexed_at) VALUES ('{key}', 'old:1', 1, 'fp', 0, 1)"
        ))
        before = broken.read_bytes()

        code, out = self._run(["purge", "--index"], capsys)
        assert code == 0
        assert f"Add {flag} to remove the whole file" in out

        code, out = self._run(["purge", "--index", "--yes"], capsys)
        assert code == 1
        assert broken.read_bytes() == before
        assert f"Add {flag} to remove the whole file" in out
        assert "rebuild'" not in out

        code, _ = self._run(["purge", "--index", flag, "--yes"], capsys)
        assert code == 0
        assert not broken.exists()


def test_the_command_line_says_it_and_exits_one(broken, monkeypatch, capsys):
    from worsaga import cli

    monkeypatch.setenv("WORSAGA_INDEX_PATH", str(broken))
    monkeypatch.setattr(cli, "_client", lambda args: _Client())
    with pytest.raises(SystemExit) as stopped:
        cli.main(["search-text", "gradient"])
    assert stopped.value.code == 1
    assert "worsaga purge --index --yes" in capsys.readouterr().err
