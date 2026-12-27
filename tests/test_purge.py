"""Tests for ``worsaga purge``: what it lists, what it deletes, what it leaves.

Every store path is redirected into ``tmp_path`` by ``conftest.py``; the
fixture below does the same for the two things that file does not
cover, the auto-sync record and the scheduler query, so no test here
reads or asks about the machine it runs on.

The "current account" in these tests is the one ``conftest.py``
configures through the environment: ``SITE`` and user id ``MINE``.
"""

import errno
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from worsaga import autosync, config, notices, purge, synclock, syncstate
from worsaga import cache as cache_module
from worsaga.cache import CacheStore, default_cache_path
from worsaga.cli import main
from worsaga.config import default_downloads_dir, default_state_dir
from worsaga.demo import DEMO_BASE_URL, DEMO_USERID
from worsaga.principal import principal_meta_key, scope_key
from worsaga.synclock import SyncLock
from worsaga.textindex import TextIndexStore, default_index_path

SITE = "https://moodle.test.invalid"
MINE = 424242
THEIRS = 77
LEGACY_SITE = "https://old.test.invalid"

#: Shaped like a Moodle token, and built from pieces so no file holds one.
TOKEN_LIKE = "0123456789abcdef" * 2


@pytest.fixture(autouse=True)
def no_real_scheduler(tmp_path, monkeypatch):
    """Keep the auto-sync record and the scheduler query off this machine."""
    monkeypatch.setattr(
        autosync, "autosync_record_path", lambda: tmp_path / "autosync.json",
    )
    monkeypatch.setattr(
        autosync, "autosync_status", lambda: {"state": "absent"},
    )


# ── Seeding ───────────────────────────────────────────────────────


def _fill_cache(site, user, rows, *, path=None):
    """Give one account *rows* items, as many change events, and a run."""
    scope = scope_key(site, user)
    now = int(time.time())
    with CacheStore(path) as store:
        store.begin_immediate()
        store.bind_principal(scope, user)
        for number in range(rows):
            store.upsert_item(
                scope, "files", f"file:{number}", f"fp{number}",
                {"title": f"user {user} file {number}"}, now=now,
            )
            store.record_change(
                scope, "files", f"file:{number}",
                {"kind": "new_file", "title": f"user {user} file {number}"},
                now=now,
            )
        store.record_sync_run(scope, now - 5, now, {"outcome": "success"})
        store.commit()
    return scope


def _fill_index(site, user, documents, *, path=None):
    scope = scope_key(site, user)
    with TextIndexStore(path) as store:
        store.bind_principal(scope, user)
        for number in range(documents):
            store.upsert_document(
                scope, f"doc:{number}", f"fp{number}",
                {"course_id": 1, "file_name": f"user{user}-{number}.pdf"},
                [(1, f"elasticity notes of user {user}"), (2, "second page")],
            )
    return scope


def _quarantine_in_cache(rows=4, *, path=None):
    """Add rows under a bare site key with no stamp, as an old release left."""
    now = int(time.time())
    conn = sqlite3.connect(path or default_cache_path(), isolation_level=None)
    try:
        for number in range(rows):
            conn.execute(
                "INSERT INTO items VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (LEGACY_SITE, "files", f"old:{number}", "fp",
                 json.dumps({"title": "old"}), now, now, now),
            )
    finally:
        conn.close()


def _quarantine_in_index(*, path=None, site=LEGACY_SITE, key="old:1"):
    now = int(time.time())
    conn = sqlite3.connect(path or default_index_path(), isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO documents (site, doc_key, course_id, fingerprint,"
            " page_count, indexed_at) VALUES (?, ?, 1, 'fp', 1, ?)",
            (site, key, now),
        )
        doc_id = conn.execute(
            "SELECT id FROM documents WHERE site = ? AND doc_key = ?",
            (site, key),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO pages (text, doc_id, page) VALUES (?, ?, 1)",
            ("quarantined page text", doc_id),
        )
    finally:
        conn.close()


def _cache_rows(path=None):
    """Return ``{site key: item rows}`` straight from the file."""
    conn = sqlite3.connect(path or default_cache_path())
    try:
        return dict(conn.execute(
            "SELECT site, COUNT(*) FROM items GROUP BY site"
        ).fetchall())
    finally:
        conn.close()


def _index_rows(path=None):
    conn = sqlite3.connect(path or default_index_path())
    try:
        return dict(conn.execute(
            "SELECT site, COUNT(*) FROM documents GROUP BY site"
        ).fetchall())
    finally:
        conn.close()


def _seed_downloads():
    downloads = default_downloads_dir()
    (downloads / "ECON101" / "week3").mkdir(parents=True)
    (downloads / "ECON101" / "week3" / "slides.pdf").write_bytes(b"x" * 300)
    (downloads / "ECON101-week3-pack.md").write_text("# pack\n")
    (downloads / "notes.pdf.ab12cd.part").write_bytes(b"partial")
    return downloads


def _seed_state():
    state = default_state_dir()
    state.mkdir(parents=True, exist_ok=True)
    names = (
        "backpressure.json", "syncstate.json", "syncstate.lock",
        "notices.json", "notices.lock", "syncstate.json.0123456789ab.tmp",
    )
    hour_ago = time.time() - 3600
    for name in names:
        if name.endswith(".lock"):
            # What a writer that died leaves: its pid is gone, and nothing
            # has touched the file since.
            (state / name).write_text(json.dumps(
                {"pid": 0, "started_at": 1, "site": "x", "token": "gone"},
            ))
            os.utime(state / name, (hour_ago, hour_ago))
        else:
            (state / name).write_text("{}")
    # An unfinished write left by a writer that died, an hour ago.
    os.utime(state / names[-1], (hour_ago, hour_ago))
    return [state / name for name in names]


def _snapshot(root):
    """Return ``{relative path: bytes}`` for every file under *root*."""
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(Path(root).rglob("*")) if path.is_file()
    }


def _run(argv, capsys):
    """Run the CLI; return ``(exit code, stdout, stderr)``."""
    code = 0
    try:
        main(argv)
    except SystemExit as exc:
        code = exc.code or 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _run_json(argv, capsys):
    code, out, _ = _run(["--json", *argv], capsys)
    return code, json.loads(out)


def _target(result, name):
    return next(t for t in result["targets"] if t["name"] == name)


# ── The listing ───────────────────────────────────────────────────


class TestListingDeletesNothing:
    def _everything(self):
        _fill_cache(SITE, MINE, 3)
        _fill_index(SITE, MINE, 2)
        _seed_downloads()
        _seed_state()

    def test_no_flags_lists_what_each_flag_would_delete(self, tmp_path, capsys):
        self._everything()
        before = _snapshot(tmp_path)

        code, out, _ = _run(["purge"], capsys)

        assert code == 0
        assert _snapshot(tmp_path) == before
        for flag in ("--cache", "--index", "--downloads", "--state", "--config"):
            assert f"\n{flag}\n" in out
        assert str(default_cache_path()) in out
        assert str(default_downloads_dir()) in out
        assert "Nothing was deleted" in out
        assert "name what to remove and add --yes to the command you ran" in out

    def test_the_listing_counts_rows_and_documents_per_account(self, capsys):
        _fill_cache(SITE, MINE, 3)
        _fill_cache(SITE, THEIRS, 1)
        _fill_index(SITE, MINE, 2)

        code, result = _run_json(["purge"], capsys)

        assert code == 0
        cache = {
            (group["site"], group["user_id"]): group
            for group in _target(result, "cache")["contents"]
        }
        # Three items, three change events and one run each.
        assert cache[(SITE, MINE)]["rows"] == 7
        assert cache[(SITE, MINE)]["current"] is True
        assert cache[(SITE, THEIRS)]["rows"] == 3
        assert cache[(SITE, THEIRS)]["selected"] is False
        index = _target(result, "index")["contents"]
        assert [(g["rows"], g["pages"]) for g in index] == [(2, 4)]
        assert _target(result, "cache")["size_bytes"] > 0

    def test_a_selection_without_yes_is_still_a_dry_run(self, tmp_path, capsys):
        self._everything()
        before = _snapshot(tmp_path)

        code, out, _ = _run(["purge", "--cache", "--downloads"], capsys)

        assert code == 0
        assert _snapshot(tmp_path) == before
        assert "Dry run" in out
        assert "run the same command again with --yes added." in out
        assert "\n--index\n" not in out

    def test_the_plan_follows_the_actions_pattern(self, capsys):
        self._everything()

        _, result = _run_json(["purge", "--all"], capsys)

        assert result["dry_run"] is True
        assert result["selected"] is True
        assert result["selection"] == ["cache", "index", "downloads", "state"]
        verbs = {next(iter(action)) for action in result["actions"]}
        # The state directory is listed too: it holds nothing else.
        assert verbs == {"delete", "delete_tree", "remove_dir"}
        assert all("target" in action for action in result["actions"])
        deleted = {a["delete"] for a in result["actions"] if "delete" in a}
        assert str(default_cache_path()) in deleted
        assert str(default_index_path()) in deleted

    def test_listing_creates_nothing_where_nothing_was(self, tmp_path, capsys):
        code, out, _ = _run(["purge"], capsys)

        assert code == 0
        assert _snapshot(tmp_path) == {}
        assert not default_cache_path().exists()
        assert "nothing there" in out

    def test_listing_does_not_migrate_a_store_it_only_describes(self, capsys):
        """A store an older release wrote is counted as it is, not opened."""
        _fill_cache(SITE, MINE, 2)
        conn = sqlite3.connect(default_cache_path(), isolation_level=None)
        try:
            conn.execute("DELETE FROM meta WHERE key = 'store_scope_namespaced'")
        finally:
            conn.close()
        before = default_cache_path().read_bytes()

        _run(["purge"], capsys)

        assert default_cache_path().read_bytes() == before

    def test_yes_with_nothing_selected_is_an_error(self, tmp_path, capsys):
        self._everything()
        before = _snapshot(tmp_path)

        code, _, err = _run(["purge", "--yes"], capsys)

        assert code == 1
        assert "--yes needs something to delete" in err
        assert _snapshot(tmp_path) == before

    def test_an_abbreviated_yes_is_not_a_yes(self, tmp_path, capsys):
        self._everything()
        before = _snapshot(tmp_path)

        code, _, _ = _run(["purge", "--all", "--y"], capsys)

        assert code == 2
        assert _snapshot(tmp_path) == before

    def test_account_modifiers_need_a_store(self, capsys):
        code, _, err = _run(["purge", "--downloads", "--all-accounts"], capsys)

        assert code == 1
        assert "--cache, --index or --all" in err

    def test_a_plan_nothing_was_selected_for_cannot_be_run(self):
        with pytest.raises(ValueError, match="nothing was selected"):
            purge.run_purge(purge.preview_purge())

    def test_an_unknown_selection_is_refused(self):
        with pytest.raises(ValueError, match="unknown purge selection"):
            purge.preview_purge(["everything"])


# ── Whose rows ────────────────────────────────────────────────────


class TestAccountSafety:
    def test_purging_one_account_leaves_the_other_intact(self, capsys):
        mine = _fill_cache(SITE, MINE, 3)
        theirs = _fill_cache(SITE, THEIRS, 2)
        _fill_index(SITE, MINE, 2)
        their_docs = _fill_index(SITE, THEIRS, 1)

        code, out, _ = _run(["purge", "--cache", "--index", "--yes"], capsys)

        assert code == 0
        assert _cache_rows() == {theirs: 2}
        assert _index_rows() == {their_docs: 1}
        with CacheStore() as store:
            assert len(store.get_changes(theirs, since_ts=0)) == 2
            assert store.get_changes(mine, since_ts=0) == []
            assert store.get_principal(theirs) == THEIRS
            assert store.get_principal(mine) is None
        with TextIndexStore() as store:
            assert store.search(their_docs, "elasticity")
        assert "another account" in out
        assert "--all-accounts" in out

    def test_quarantined_rows_stay_unless_asked_for(self, capsys):
        _fill_cache(SITE, MINE, 2)
        _quarantine_in_cache(4)
        _fill_index(SITE, MINE, 1)
        _quarantine_in_index()

        code, out, _ = _run(["purge", "--cache", "--index", "--yes"], capsys)

        assert code == 0
        assert _cache_rows() == {LEGACY_SITE: 4}
        assert _index_rows() == {LEGACY_SITE: 1}
        assert "--quarantined" in out

    def test_quarantined_removes_them_and_only_them(self, capsys):
        theirs = _fill_cache(SITE, THEIRS, 2)
        _quarantine_in_cache(4)
        their_docs = _fill_index(SITE, THEIRS, 1)
        _quarantine_in_index()

        code, result = _run_json(
            ["purge", "--cache", "--index", "--quarantined", "--yes"], capsys,
        )

        assert code == 0
        assert _cache_rows() == {theirs: 2}
        assert _index_rows() == {their_docs: 1}
        assert _target(result, "cache")["status"] == "purged"
        # No page of a removed document is left behind for nothing to find.
        conn = sqlite3.connect(default_index_path())
        try:
            orphans = conn.execute(
                "SELECT COUNT(*) FROM pages WHERE doc_id NOT IN"
                " (SELECT id FROM documents)"
            ).fetchone()[0]
        finally:
            conn.close()
        assert orphans == 0

    def test_a_store_with_nothing_else_in_it_is_deleted_as_a_file(self, capsys):
        _fill_cache(SITE, MINE, 3)
        _fill_index(SITE, MINE, 2)

        code, result = _run_json(["purge", "--cache", "--index", "--yes"], capsys)

        assert code == 0
        assert not default_cache_path().exists()
        assert not default_index_path().exists()
        assert _target(result, "cache")["status"] == "deleted"
        assert list(default_cache_path().parent.glob("cache.db*")) == []

    def test_all_accounts_leaves_the_quarantined_rows(self, capsys):
        """Every account is not every row: those need --quarantined."""
        _fill_cache(SITE, MINE, 1)
        _fill_cache(SITE, THEIRS, 1)
        _quarantine_in_cache(2)

        code, result = _run_json(
            ["purge", "--cache", "--all-accounts", "--yes"], capsys,
        )

        assert code == 0
        assert _cache_rows() == {LEGACY_SITE: 2}
        assert _target(result, "cache")["status"] == "purged"

    def test_all_accounts_and_quarantined_delete_the_whole_file(self, capsys):
        _fill_cache(SITE, MINE, 1)
        _fill_cache(SITE, THEIRS, 1)
        _quarantine_in_cache(2)

        code, _, _ = _run(
            ["purge", "--cache", "--all-accounts", "--quarantined", "--yes"],
            capsys,
        )

        assert code == 0
        assert not default_cache_path().exists()

    def test_demo_rows_in_a_real_store_do_not_keep_the_file(self, capsys):
        """Rows an older release's demo mode left in the real cache."""
        _fill_cache(SITE, MINE, 2)
        _fill_cache(DEMO_BASE_URL, DEMO_USERID, 2)

        code, out, _ = _run(["purge", "--cache", "--yes"], capsys)

        assert code == 0
        assert not default_cache_path().exists()
        assert "demo data" in out

    def test_another_accounts_store_is_left_exactly_as_it_was(self, capsys):
        theirs = _fill_cache(SITE, THEIRS, 2)

        code, result = _run_json(["purge", "--cache", "--yes"], capsys)

        assert code == 0
        assert _target(result, "cache")["status"] == "nothing"
        assert _cache_rows() == {theirs: 2}

    def test_without_a_user_id_the_only_account_is_the_current_one(
        self, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_USERID")
        _fill_cache(SITE, THEIRS, 2)

        code, _, _ = _run(["purge", "--cache", "--yes"], capsys)

        assert code == 0
        assert not default_cache_path().exists()

    def test_without_a_user_id_two_accounts_are_nobodys(
        self, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_USERID")
        mine = _fill_cache(SITE, MINE, 2)
        theirs = _fill_cache(SITE, THEIRS, 2)

        code, out, _ = _run(["purge", "--cache", "--yes"], capsys)

        assert code == 1
        assert _cache_rows() == {mine: 2, theirs: 2}
        assert "no telling which is the current one" in out

    def test_with_no_site_configured_nothing_is_guessed(
        self, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_URL")
        mine = _fill_cache(SITE, MINE, 2)

        code, out, _ = _run(["purge", "--cache", "--yes"], capsys)

        assert code == 1
        assert _cache_rows() == {mine: 2}
        assert "no Moodle site is configured" in out

    def test_the_account_can_be_named_on_the_command_line(
        self, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_URL")
        monkeypatch.delenv("WORSAGA_USERID")
        mine = _fill_cache(SITE, MINE, 2)
        _fill_cache(SITE, THEIRS, 2)

        code, _, _ = _run(
            ["--url", SITE, "--userid", str(THEIRS), "purge", "--cache", "--yes"],
            capsys,
        )

        assert code == 0
        assert _cache_rows() == {mine: 2}

    def test_rows_waiting_to_be_re_keyed_go_with_their_account(self, capsys):
        """A legacy key the store's own stamp gives to this account is its."""
        theirs = _fill_cache(SITE, THEIRS, 1)
        conn = sqlite3.connect(default_cache_path(), isolation_level=None)
        try:
            for number in range(3):
                conn.execute(
                    "INSERT INTO items VALUES (?, 'files', ?, 'fp', '{}', 1, 1, 1)",
                    (SITE, f"waiting:{number}"),
                )
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                (principal_meta_key(SITE), str(MINE)),
            )
        finally:
            conn.close()

        _, listing = _run_json(["purge", "--cache"], capsys)
        code, _, _ = _run(["purge", "--cache", "--yes"], capsys)

        mine = next(
            group for group in _target(listing, "cache")["contents"]
            if group["user_id"] == MINE
        )
        assert (mine["kind"], mine["rows"], mine["selected"]) == ("account", 3, True)
        assert code == 0
        assert _cache_rows() == {theirs: 1}

    def test_a_purge_works_for_an_account_that_has_logged_out(
        self, monkeypatch, capsys,
    ):
        """The token is not needed to know whose rows these are."""
        for name in ("WORSAGA_URL", "WORSAGA_TOKEN", "WORSAGA_USERID"):
            monkeypatch.delenv(name)
        from worsaga import config

        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"url": SITE, "userid": MINE}))
        _fill_cache(SITE, MINE, 2)
        theirs = _fill_cache(SITE, THEIRS, 1)

        code, _, _ = _run(["purge", "--cache", "--yes"], capsys)

        assert code == 0
        assert _cache_rows() == {theirs: 1}


class TestStoreAdditions:
    """The store-level pieces the purge is built from."""

    def test_row_counts_read_only_matches_the_open_store(self):
        _fill_cache(SITE, MINE, 3)
        _quarantine_in_cache(2)

        counted = cache_module.stored_row_counts()
        with CacheStore() as store:
            assert store.row_counts() == counted
        assert {entry["key"]: entry["rows"] for entry in counted} == {
            scope_key(SITE, MINE): 7, LEGACY_SITE: 2,
        }
        assert {entry["key"]: entry["principal"] for entry in counted} == {
            scope_key(SITE, MINE): MINE, LEGACY_SITE: None,
        }

    def test_counting_a_missing_store_creates_nothing(self):
        from worsaga import textindex

        assert cache_module.stored_row_counts() is None
        assert textindex.stored_row_counts() is None
        assert not default_cache_path().exists()
        assert not default_index_path().exists()

    def test_counting_a_file_that_is_not_a_database_says_so(self):
        default_cache_path().write_bytes(b"this is not a database" * 100)

        with pytest.raises(cache_module.StoreUnreadableError):
            cache_module.stored_row_counts()

    def test_an_account_with_a_stamp_and_no_rows_is_still_counted(self):
        scope = scope_key(SITE, MINE)
        with CacheStore() as store:
            store.begin_immediate()
            store.bind_principal(scope, MINE)
            store.commit()

        assert cache_module.stored_row_counts() == [
            {"key": scope, "rows": 0, "principal": MINE},
        ]

    def test_a_stamped_legacy_key_is_somebodys_and_is_not_swept(self):
        """Rows waiting to be re-keyed belong to the account the stamp names."""
        _fill_cache(SITE, MINE, 1)
        _quarantine_in_cache(2)
        conn = sqlite3.connect(default_cache_path(), isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO items VALUES (?, 'files', 'k', 'fp', '{}', 1, 1, 1)",
                ("https://waiting.test.invalid",),
            )
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                (principal_meta_key("https://waiting.test.invalid"), "5"),
            )
        finally:
            conn.close()
        # Reach past the store so opening it does not re-key the rows first.
        removed = _purge_unattributable_raw(default_cache_path())

        assert removed == 2
        rows = _cache_rows()
        assert rows["https://waiting.test.invalid"] == 1
        assert LEGACY_SITE not in rows

    def test_the_index_sweep_takes_the_pages_with_the_documents(self):
        their_docs = _fill_index(SITE, THEIRS, 1)
        _quarantine_in_index()

        with TextIndexStore() as store:
            assert store.purge_unattributable() == 1
            assert store.search(their_docs, "elasticity")

        conn = sqlite3.connect(default_index_path())
        try:
            texts = [row[0] for row in conn.execute("SELECT text FROM pages")]
        finally:
            conn.close()
        assert "quarantined page text" not in texts
        assert len(texts) == 2

    def test_a_newer_store_refuses_the_sweep_and_the_rebuild(self):
        _fill_cache(SITE, MINE, 1)
        _mark_newer(default_cache_path())

        with CacheStore() as store:
            assert store.refuses_writes
            with pytest.raises(cache_module.StoreRefusedError):
                store.purge_unattributable()
            with pytest.raises(cache_module.StoreRefusedError):
                store.vacuum()


def _purge_unattributable_raw(path):
    """Call the sweep on a store opened without running its migrations."""
    store = CacheStore.__new__(CacheStore)
    store.path = Path(path)
    store.refuses_writes = None
    store._conn = sqlite3.connect(path, isolation_level=None)
    try:
        return store.purge_unattributable()
    finally:
        store._conn.close()


def _mark_newer(path):
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    finally:
        conn.close()


# ── Credentials ───────────────────────────────────────────────────


class TestCredentialsAreNotPartOfAll:
    def _stored_config(self, monkeypatch):
        from worsaga import config

        monkeypatch.delenv("WORSAGA_TOKEN")
        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(
            {"url": SITE, "token": "stored-token-value", "userid": MINE},
        ))
        return path

    def test_all_leaves_the_stored_token_exactly_as_it_was(
        self, monkeypatch, capsys,
    ):
        path = self._stored_config(monkeypatch)
        before = path.read_bytes()
        _fill_cache(SITE, MINE, 2)
        _seed_downloads()
        _seed_state()

        code, result = _run_json(
            ["purge", "--all", "--all-accounts", "--quarantined", "--yes"],
            capsys,
        )

        assert code == 0
        assert path.read_bytes() == before
        assert "config" not in result["selection"]
        assert all(t["name"] != "config" for t in result["targets"])
        assert not default_cache_path().exists()

    def test_config_removes_the_token_and_keeps_the_site(
        self, monkeypatch, capsys,
    ):
        path = self._stored_config(monkeypatch)

        code, out, _ = _run(["purge", "--config", "--yes"], capsys)

        assert code == 0
        assert json.loads(path.read_text()) == {"url": SITE, "userid": MINE}
        assert "removed the stored token" in out
        assert f"{SITE}/user/managetoken.php" in out
        assert "stored-token-value" not in out

    def test_config_without_yes_only_says_what_it_would_do(
        self, monkeypatch, capsys,
    ):
        path = self._stored_config(monkeypatch)
        before = path.read_bytes()

        code, out, _ = _run(["purge", "--config"], capsys)

        assert code == 0
        assert path.read_bytes() == before
        assert "would remove the stored token" in out

    def test_config_cannot_remove_a_token_from_the_environment(self, capsys):
        code, out, err = _run(["purge", "--config", "--yes"], capsys)

        assert code == 1
        assert "WORSAGA_TOKEN" in out
        assert "could not be removed" in err


# ── Downloads ─────────────────────────────────────────────────────


class TestDownloads:
    def test_everything_in_the_downloads_directory_goes(self, capsys):
        downloads = _seed_downloads()

        code, result = _run_json(["purge", "--downloads", "--yes"], capsys)

        assert code == 0
        assert not downloads.exists()
        target = _target(result, "downloads")
        assert target["status"] == "deleted"
        assert target["partial_downloads"] == 1
        assert target["actions"][0]["files_deleted"] == 3

    def test_only_the_downloads_directory_is_touched(
        self, tmp_path, monkeypatch, capsys,
    ):
        """Not a directory chosen with --output, and not the working one."""
        _seed_downloads()
        chosen = tmp_path / "chosen-with-output"
        work = tmp_path / "work"
        for directory in (chosen, work):
            directory.mkdir()
            (directory / "slides.pdf").write_bytes(b"keep me")
            (directory / "pack.md").write_text("# keep me\n")
        monkeypatch.chdir(work)

        code, _, _ = _run(
            ["purge", "--all", "--all-accounts", "--yes"], capsys,
        )

        assert code == 0
        for directory in (chosen, work):
            assert sorted(p.name for p in directory.iterdir()) == [
                "pack.md", "slides.pdf",
            ]

    def _refused(self, capsys, *, reason):
        code, out, _ = _run(["purge", "--downloads", "--yes"], capsys)
        assert code == 1
        assert "NOT REMOVED" in out
        assert reason in out
        assert "WORSAGA_DOWNLOADS_DIR" in out

    def test_a_home_directory_is_refused(self, tmp_path, monkeypatch, capsys):
        home = tmp_path / "home" / "student"
        home.mkdir(parents=True)
        (home / "thesis.docx").write_bytes(b"years of work")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(home))

        self._refused(capsys, reason="it is your home directory")
        assert (home / "thesis.docx").read_bytes() == b"years of work"

    def test_a_directory_holding_the_home_directory_is_refused(
        self, tmp_path, monkeypatch, capsys,
    ):
        home = tmp_path / "home" / "student"
        home.mkdir(parents=True)
        (home / "thesis.docx").write_bytes(b"years of work")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(tmp_path / "home"))

        self._refused(capsys, reason="your home directory is inside it")
        assert (home / "thesis.docx").exists()

    def test_a_drive_root_is_refused(self):
        root = Path(Path.cwd().anchor)

        refusal = purge.downloads_refusal(root)

        assert refusal is not None
        assert "root of a drive or filesystem" in refusal

    @pytest.mark.parametrize("where", [".git", "projects/thesis/.git"])
    def test_a_directory_with_a_repository_in_it_is_refused(
        self, where, tmp_path, monkeypatch, capsys,
    ):
        target = tmp_path / "work-tree"
        (target / where).mkdir(parents=True)
        (target / where / "HEAD").write_text("ref: refs/heads/main\n")
        (target / "chapter.md").write_text("draft\n")
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(target))

        self._refused(capsys, reason="it contains a git repository")
        assert (target / where / "HEAD").exists()
        assert (target / "chapter.md").exists()

    def test_a_directory_that_also_holds_a_store_is_refused(
        self, tmp_path, monkeypatch, capsys,
    ):
        """--downloads did not ask for the cache to go."""
        shared = tmp_path / "everything-in-one-place"
        shared.mkdir()
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(shared / "cache.db"))
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(shared))
        _fill_cache(SITE, MINE, 1)
        (shared / "slides.pdf").write_bytes(b"a download")

        self._refused(capsys, reason="it also holds Worsaga's sync cache")
        assert default_cache_path().exists()
        assert (shared / "slides.pdf").exists()

    def test_a_refused_directory_is_named_in_the_listing_too(
        self, tmp_path, monkeypatch, capsys,
    ):
        target = tmp_path / "work-tree"
        (target / ".git").mkdir(parents=True)
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(target))

        code, out, _ = _run(["purge"], capsys)

        assert code == 0
        assert "would NOT be removed" in out
        assert "it contains a git repository" in out

    def test_a_path_that_is_a_file_is_not_a_downloads_directory(
        self, tmp_path, monkeypatch, capsys,
    ):
        target = tmp_path / "not-a-directory"
        target.write_text("a file\n")
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(target))

        code, out, _ = _run(["purge", "--downloads", "--yes"], capsys)

        assert code == 1
        assert target.read_text() == "a file\n"
        assert "is not a directory" in out

    def test_a_path_that_is_a_file_is_not_a_state_directory(
        self, tmp_path, monkeypatch, capsys,
    ):
        # Listed as "not there": the records looked for by name were not,
        # and nobody had looked at what they were to be in.
        target = tmp_path / "not-a-directory"
        target.write_text("a file\n")
        monkeypatch.setenv("WORSAGA_STATE_DIR", str(target))

        code, out, _ = _run(["purge", "--state"], capsys)
        assert code == 0
        assert "would NOT be removed" in out
        assert "is not a directory" in out
        assert "not there" not in out

        code, out, _ = _run(["purge", "--state", "--yes"], capsys)
        assert code == 1
        assert "is not a directory" in out
        assert target.read_text() == "a file\n"

    def test_a_place_that_cannot_be_looked_at_is_refused_and_not_a_crash(
        self, tmp_path, monkeypatch, capsys,
    ):
        folder = tmp_path / "state"
        folder.mkdir()
        monkeypatch.setenv("WORSAGA_STATE_DIR", str(folder))
        real = Path.is_dir

        def is_dir(self, **how):
            if self.name == "state":
                raise PermissionError(5, "Access is denied")
            return real(self, **how)

        monkeypatch.setattr(Path, "is_dir", is_dir)
        code, out, err = _run(["purge", "--state", "--index"], capsys)
        # Said of the one place, and the other is still answered for.
        assert code == 0 and err == ""
        assert "would NOT be removed" in out and "Access is denied" in out
        assert "Search index: " in out

    def test_a_link_out_of_the_directory_is_removed_not_followed(
        self, tmp_path, capsys,
    ):
        downloads = _seed_downloads()
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("not Worsaga's\n")
        try:
            os.symlink(outside, downloads / "shortcut", target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("this platform will not create a symbolic link here")

        code, _, _ = _run(["purge", "--downloads", "--yes"], capsys)

        assert code == 0
        assert not downloads.exists()
        assert (outside / "keep.txt").read_text() == "not Worsaga's\n"

    def test_a_file_that_will_not_go_is_reported_and_the_rest_go(
        self, monkeypatch, capsys,
    ):
        downloads = _seed_downloads()
        stuck = downloads / "ECON101" / "week3" / "slides.pdf"
        real_unlink = os.unlink

        def unlink(path, *args, **kwargs):
            if Path(path) == stuck:
                error = PermissionError(errno.EACCES, "Access is denied")
                error.winerror = 32
                raise error
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(purge.os, "unlink", unlink)

        code, result = _run_json(["purge", "--downloads", "--yes"], capsys)

        assert code == 1
        target = _target(result, "downloads")
        assert target["status"] == "failed"
        assert "1 item(s)" in target["error"]
        assert "in use by another program" in target["error"]
        assert stuck.exists()
        assert not (downloads / "ECON101-week3-pack.md").exists()


# ── Completeness ──────────────────────────────────────────────────


class TestCompleteness:
    def test_sidecars_and_lock_files_go_with_the_cache(self, capsys):
        _fill_cache(SITE, MINE, 1)
        cache = default_cache_path()
        litter = [
            cache.with_name(cache.name + suffix)
            for suffix in ("-journal", "-wal", "-shm")
        ]
        for path in litter:
            path.write_bytes(b"")
        # A lock a crashed sync left: nothing has touched it in a day.
        stale = cache.with_name(f"{cache.name}.sync-0123456789abcdef.lock")
        stale.write_text(json.dumps(
            {"pid": 0, "started_at": 1, "site": SITE, "token": "gone"},
        ))
        yesterday = time.time() - 86400
        os.utime(stale, (yesterday, yesterday))

        code, _, _ = _run(["purge", "--cache", "--all-accounts", "--yes"], capsys)

        assert code == 0
        assert list(cache.parent.glob("cache.db*")) == []

    def test_litter_beside_a_cache_that_is_gone_still_goes(self, capsys):
        cache = default_cache_path()
        journal = cache.with_name(cache.name + "-journal")
        journal.write_bytes(b"left by a crash")

        code, result = _run_json(["purge", "--cache", "--yes"], capsys)

        assert code == 0
        assert not journal.exists()
        assert _target(result, "cache")["status"] == "deleted"

    def test_state_records_and_their_leftovers_go(self, capsys):
        files = _seed_state()

        code, result = _run_json(["purge", "--state", "--yes"], capsys)

        assert code == 0
        assert not any(path.exists() for path in files)
        assert not default_state_dir().exists()
        actions = _target(result, "state")["actions"]
        assert len([a for a in actions if "delete" in a]) == len(files)
        # The directory goes because the preview listed it.
        assert [a["result"] for a in actions if "remove_dir" in a] == ["deleted"]

    def test_a_file_that_is_not_a_state_record_is_left_in_the_directory(
        self, capsys,
    ):
        _seed_state()
        other = default_state_dir() / "something-else.txt"
        other.write_text("not Worsaga's\n")

        code, _, _ = _run(["purge", "--state", "--yes"], capsys)

        assert code == 0
        assert [p.name for p in default_state_dir().iterdir()] == [other.name]

    def test_all_covers_every_selection_but_the_token(self, capsys):
        _fill_cache(SITE, MINE, 1)
        _fill_index(SITE, MINE, 1)
        _seed_downloads()
        _seed_state()

        code, result = _run_json(["purge", "--all", "--yes"], capsys)

        assert code == 0
        assert result["all_selects"] == ["cache", "index", "downloads", "state"]
        assert not default_cache_path().exists()
        assert not default_index_path().exists()
        assert not default_downloads_dir().exists()
        assert not default_state_dir().exists()

    def test_a_row_level_purge_rebuilds_the_file(self, capsys):
        scope = scope_key(SITE, MINE)
        _fill_cache(SITE, THEIRS, 1)
        with CacheStore() as store:
            store.begin_immediate()
            store.bind_principal(scope, MINE)
            for number in range(300):
                store.upsert_item(
                    scope, "files", f"big:{number}", "fp",
                    {"title": "x" * 2000}, now=1,
                )
            store.commit()
        before = default_cache_path().stat().st_size

        code, result = _run_json(["purge", "--cache", "--yes"], capsys)

        assert code == 0
        target = _target(result, "cache")
        assert target["status"] == "purged"
        vacuum = next(a for a in target["actions"] if "vacuum" in a)
        assert vacuum["result"] == "done"
        assert "not secure erasure" in vacuum["what"]
        assert default_cache_path().stat().st_size < before / 4

    def test_a_rebuild_that_fails_is_said_and_is_not_a_failed_purge(
        self, monkeypatch, capsys,
    ):
        mine = _fill_cache(SITE, MINE, 2)
        theirs = _fill_cache(SITE, THEIRS, 1)

        def vacuum(self):
            raise sqlite3.OperationalError("database or disk is full")

        monkeypatch.setattr(CacheStore, "vacuum", vacuum)

        code, out, _ = _run(["purge", "--cache", "--yes"], capsys)

        assert code == 0
        assert _cache_rows() == {theirs: 1}
        assert mine not in _cache_rows()
        assert "could not rebuild the file" in out
        assert "the rows are gone" in out

    def test_help_says_what_all_includes(self, capsys):
        code, out, _ = _run(["purge", "--help"], capsys)

        assert code == 0
        text = " ".join(out.split())
        assert "--all selects --cache, --index, --downloads and --state" in text
        assert "never includes the stored token" in text
        assert "not secure erasure" in text
        assert "-journal, -wal, -shm" in text


# ── Failure behaviour ─────────────────────────────────────────────


def _sharing_violation():
    """What Windows raises for a file another process has open."""
    error = PermissionError(
        errno.EACCES,
        "The process cannot access the file because it is being used by "
        "another process",
    )
    error.winerror = 32
    return error


def _refuse_unlink(monkeypatch, victim, make_error):
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if Path(path) == Path(victim):
            raise make_error()
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(purge.os, "unlink", unlink)


class TestAFileThatWillNotGo:
    def test_an_open_database_is_reported_and_nothing_of_it_is_removed(
        self, monkeypatch, capsys,
    ):
        """Windows behaviour, simulated so it is exercised everywhere."""
        _fill_cache(SITE, MINE, 1)
        cache = default_cache_path()
        journal = cache.with_name(cache.name + "-journal")
        journal.write_bytes(b"")
        _refuse_unlink(monkeypatch, cache, _sharing_violation)
        monkeypatch.setattr(purge, "_ON_WINDOWS", True)

        code, out, err = _run(
            ["purge", "--cache", "--all-accounts", "--yes"], capsys,
        )

        assert code == 1
        assert cache.exists()
        assert journal.exists(), "a sidecar went though its database did not"
        assert "NOT REMOVED" in out
        assert "in use by another program" in out
        assert "Nothing of it was removed" in out
        assert "Traceback" not in out + err
        assert "could not be removed" in err

    def test_a_directory_that_refuses_is_reported_in_its_own_words(
        self, monkeypatch, capsys,
    ):
        """POSIX behaviour: deletion is the directory's permission to give."""
        _fill_cache(SITE, MINE, 1)
        cache = default_cache_path()
        _refuse_unlink(
            monkeypatch, cache,
            lambda: PermissionError(errno.EACCES, "Permission denied"),
        )
        monkeypatch.setattr(purge, "_ON_WINDOWS", False)

        code, result = _run_json(
            ["purge", "--cache", "--all-accounts", "--yes"], capsys,
        )

        assert code == 1
        target = _target(result, "cache")
        assert target["status"] == "failed"
        assert "permission denied" in target["error"]
        assert "is its directory writable" in target["error"]
        assert cache.exists()

    def test_one_stuck_store_does_not_stop_the_others(
        self, monkeypatch, capsys,
    ):
        _fill_cache(SITE, MINE, 1)
        _fill_index(SITE, MINE, 1)
        _refuse_unlink(monkeypatch, default_cache_path(), _sharing_violation)

        code, result = _run_json(["purge", "--all", "--yes"], capsys)

        assert code == 1
        assert result["ok"] is False
        assert _target(result, "cache")["status"] == "failed"
        assert _target(result, "index")["status"] == "deleted"
        assert default_cache_path().exists()
        assert not default_index_path().exists()

    def test_a_sidecar_left_behind_is_named(self, monkeypatch, capsys):
        _fill_cache(SITE, MINE, 1)
        cache = default_cache_path()
        journal = cache.with_name(cache.name + "-journal")
        journal.write_bytes(b"")
        _refuse_unlink(monkeypatch, journal, _sharing_violation)

        code, result = _run_json(
            ["purge", "--cache", "--all-accounts", "--yes"], capsys,
        )

        assert code == 1
        target = _target(result, "cache")
        assert target["status"] == "failed"
        assert str(journal) in target["error"]
        # The database went, and with it the rows: said as two things.
        assert f"{cache} was deleted, but {journal}" in target["error"]
        assert "may still hold part of what the store held" in target["error"]
        assert [g["result"] for g in target["contents"]] == ["removed"]
        assert not cache.exists()

    @pytest.mark.skipif(
        sys.platform != "win32", reason="needs Windows file sharing rules",
    )
    def test_windows_will_not_delete_a_database_somebody_has_open(self, capsys):
        _fill_cache(SITE, MINE, 1)
        cache = default_cache_path()
        holder = sqlite3.connect(cache)
        try:
            holder.execute("SELECT COUNT(*) FROM meta").fetchone()
            code, out, _ = _run(
                ["purge", "--cache", "--all-accounts", "--yes"], capsys,
            )
        finally:
            holder.close()

        assert code == 1
        assert cache.exists()
        assert "in use by another program" in out

    @pytest.mark.skipif(
        sys.platform == "win32", reason="needs POSIX unlink semantics",
    )
    def test_posix_deletes_a_database_an_idle_connection_has_open(self, capsys):
        _fill_cache(SITE, MINE, 1)
        cache = default_cache_path()
        holder = sqlite3.connect(cache)
        try:
            holder.execute("SELECT COUNT(*) FROM meta").fetchone()
            code, _, _ = _run(
                ["purge", "--cache", "--all-accounts", "--yes"], capsys,
            )
        finally:
            holder.close()

        assert code == 0
        assert not cache.exists()

    def test_a_database_in_the_middle_of_a_write_is_busy(
        self, monkeypatch, capsys,
    ):
        """On every platform: nothing is unlinked from under a writer."""
        monkeypatch.setattr(purge, "_PROBE_TIMEOUT_SECONDS", 0.2)
        _fill_index(SITE, MINE, 1)
        index = default_index_path()
        writer = sqlite3.connect(index, isolation_level=None)
        try:
            writer.execute("BEGIN IMMEDIATE")
            code, result = _run_json(
                ["purge", "--index", "--all-accounts", "--yes"], capsys,
            )
        finally:
            writer.close()

        assert code == 1
        target = _target(result, "index")
        assert target["status"] == "busy"
        assert "reading or writing it right now" in target["error"]
        assert index.exists()

    def test_rows_are_not_purged_from_under_a_writer(self, monkeypatch, capsys):
        monkeypatch.setattr(cache_module, "_BUSY_TIMEOUT_MS", 200)
        mine = _fill_cache(SITE, MINE, 2)
        theirs = _fill_cache(SITE, THEIRS, 1)
        writer = sqlite3.connect(default_cache_path(), isolation_level=None)
        try:
            writer.execute("BEGIN IMMEDIATE")
            code, result = _run_json(["purge", "--cache", "--yes"], capsys)
        finally:
            writer.close()

        assert code == 1
        target = _target(result, "cache")
        assert target["status"] == "busy"
        assert "Nothing in it was touched" in target["error"]
        assert _cache_rows() == {mine: 2, theirs: 1}


class TestTheSyncLock:
    def test_a_running_sync_holds_the_purge_off(self, capsys):
        mine = _fill_cache(SITE, MINE, 2)
        sync = SyncLock(SITE, default_cache_path())
        assert sync.acquire()
        try:
            code, result = _run_json(["purge", "--cache", "--yes"], capsys)
        finally:
            sync.release()

        assert code == 1
        target = _target(result, "cache")
        assert target["status"] == "busy"
        assert "another Worsaga sync is already running" in target["error"]
        assert _cache_rows() == {mine: 2}

    def test_a_sync_of_another_site_holds_off_a_whole_file_purge(self, capsys):
        _fill_cache(SITE, MINE, 1)
        sync = SyncLock("https://other.test.invalid", default_cache_path())
        assert sync.acquire()
        try:
            code, _, _ = _run(
                ["purge", "--cache", "--all-accounts", "--yes"], capsys,
            )
        finally:
            sync.release()

        assert code == 1
        assert default_cache_path().exists()

    def test_a_sync_cannot_start_while_the_cache_is_being_purged(
        self, monkeypatch,
    ):
        _fill_cache(SITE, MINE, 1)
        _fill_cache(SITE, THEIRS, 1)
        seen = {}
        real_vacuum = CacheStore.vacuum

        def vacuum(self):
            # The purge is mid-flight here: a sync starting now must find
            # the lock taken.
            contender = SyncLock(SITE, default_cache_path())
            seen["sync_could_start"] = contender.acquire()
            if seen["sync_could_start"]:
                contender.release()
            return real_vacuum(self)

        monkeypatch.setattr(CacheStore, "vacuum", vacuum)
        preview = purge.preview_purge(
            ["cache"], account={"site": SITE, "user_id": MINE},
        )

        result = purge.run_purge(preview)

        assert result["ok"] is True
        assert seen == {"sync_could_start": False}

    def test_the_lock_is_given_back(self, capsys):
        _fill_cache(SITE, MINE, 1)
        _fill_cache(SITE, THEIRS, 1)

        _run(["purge", "--cache", "--yes"], capsys)

        assert list(default_cache_path().parent.glob("*.lock")) == []
        again = SyncLock(SITE, default_cache_path())
        assert again.acquire()
        again.release()


class TestStoresThisBuildCannotRead:
    def test_a_newer_store_is_refused_and_left_alone(self, capsys):
        _fill_cache(SITE, MINE, 2)
        _mark_newer(default_cache_path())
        before = default_cache_path().read_bytes()

        code, out, _ = _run(["purge", "--cache", "--yes"], capsys)

        assert code == 1
        assert default_cache_path().read_bytes() == before
        assert "written by a newer Worsaga" in out
        assert "--all-accounts" in out

    def test_all_accounts_removes_a_newer_store_as_a_file(self, capsys):
        _fill_cache(SITE, MINE, 2)
        _mark_newer(default_cache_path())

        code, _, _ = _run(["purge", "--cache", "--all-accounts", "--yes"], capsys)

        assert code == 0
        assert not default_cache_path().exists()

    def test_a_file_that_is_not_a_database_is_refused_by_default(self, capsys):
        default_index_path().write_bytes(b"this is not a database" * 100)
        before = default_index_path().read_bytes()

        code, out, _ = _run(["purge", "--index", "--yes"], capsys)

        assert code == 1
        assert default_index_path().read_bytes() == before
        assert "not a SQLite database at all" in out

    def test_all_accounts_does_not_remove_a_file_that_is_not_sqlite(
        self, capsys,
    ):
        """An override naming a document is a mistake, not a damaged store."""
        default_index_path().write_bytes(b"years of work, not a database" * 100)
        before = default_index_path().read_bytes()

        code, out, _ = _run(
            ["purge", "--index", "--all-accounts", "--quarantined", "--yes"],
            capsys,
        )

        assert code == 1
        assert default_index_path().read_bytes() == before
        assert "--all-accounts does not change that" in " ".join(out.split())

    @pytest.mark.parametrize("damage", ["schema", "crashed-write"])
    def test_a_file_a_variable_names_that_cannot_be_identified_stays(
        self, damage, capsys,
    ):
        """SQLite stopped before any table showed whose file this is.

        The variable may name anybody's database, so --all-accounts does
        not make it Worsaga's to remove.
        """
        path = default_index_path()
        beside = _damaged_before_identification(path, damage)
        before = {item: item.read_bytes() for item in [path, *beside]}

        _, listing = _run_json(
            ["purge", "--index", "--all-accounts", "--quarantined"], capsys,
        )
        code, out, _ = _run(
            ["purge", "--index", "--all-accounts", "--quarantined", "--yes"],
            capsys,
        )

        target = _target(listing, "index")
        assert target["removal"] is None
        assert target["actions"] == []
        assert code == 1
        assert {item: item.read_bytes() for item in before} == before
        said = " ".join(out.split())
        assert "not known to be one of Worsaga's stores" in said
        assert "WORSAGA_INDEX_PATH" in said

    @pytest.mark.parametrize("damage", ["schema", "crashed-write"])
    def test_a_damaged_store_where_worsaga_keeps_it_goes_with_a_warning(
        self, damage, tmp_path, monkeypatch, capsys,
    ):
        """Nothing but Worsaga puts a file there, so --all-accounts may remove it."""
        import platformdirs

        data = tmp_path / "data"
        data.mkdir()
        monkeypatch.setattr(platformdirs, "user_data_dir", lambda *a, **k: str(data))
        monkeypatch.delenv("WORSAGA_INDEX_PATH")
        path = default_index_path()
        assert path == (data / "search.db").resolve()
        beside = _damaged_before_identification(path, damage)

        refused, _, _ = _run(["purge", "--index", "--yes"], capsys)
        assert refused == 1 and path.exists()
        code, out, _ = _run(
            ["purge", "--index", "--all-accounts", "--yes"], capsys,
        )

        assert code == 0
        assert not path.exists()
        assert not any(item.exists() for item in beside)
        assert "whose data it holds could not be determined" in " ".join(out.split())

    @pytest.mark.parametrize("store", ["cache", "index"])
    def test_one_damaged_beyond_its_schema_is_damaged_too(self, store, capsys):
        """Its tables are listed and its version read; its rows are not.

        That is a damaged store of Worsaga's own, which --all-accounts
        removes whole, and not one that could not be reached at all.
        """
        if store == "cache":
            _fill_cache(SITE, MINE, 3)
            path = default_cache_path()
        else:
            _fill_index(SITE, MINE, 2)
            path = default_index_path()
        _damage_data_pages(path)
        before = path.read_bytes()

        code, out, _ = _run(["purge", f"--{store}", "--yes"], capsys)

        assert code == 1
        assert path.read_bytes() == before
        assert "--all-accounts removes the file whole" in " ".join(out.split())

        code, out, _ = _run(
            ["purge", f"--{store}", "--all-accounts", "--yes"], capsys,
        )

        assert code == 0
        assert not path.exists()
        assert "whose data it holds could not be determined" in " ".join(out.split())


def _damaged_before_identification(path, damage):
    """Leave at *path* a database SQLite stops reading before its tables.

    ``schema``: past its header nothing is a database. ``crashed-write``:
    somebody's notes, left by a process killed inside a write, so a
    read-only look meets a journal only a writer may roll back. Returns
    what is beside the file.
    """
    if damage == "schema":
        path.write_bytes(b"SQLite format 3\x00" + b"\xff" * 84 + b"damaged" * 500)
        return []
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE notes (body TEXT)")
        conn.execute("INSERT INTO notes VALUES ('chapter three')")
        conn.commit()
    finally:
        conn.close()
    script = (
        "import os, sqlite3, sys\n"
        "conn = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
        "conn.execute('PRAGMA cache_size = 5')\n"
        "conn.execute('BEGIN IMMEDIATE')\n"
        "conn.executemany('INSERT INTO notes VALUES (?)',"
        " [('a' * 500,)] * 2000)\n"
        "os._exit(0)\n"
    )
    subprocess.run([sys.executable, "-c", script, str(path)], check=True)
    journal = Path(f"{path}-journal")
    assert journal.exists()
    with pytest.raises(cache_module.StoreUnreadableError) as exc:
        purge._store_shape(path)
    assert exc.value.needs_writable_open
    return [journal]


def _damage_data_pages(path):
    """Overwrite the first page of every table and index Worsaga reads rows from.

    The schema, the version marker and the full-text table's own
    configuration (which describing its columns reads) stay readable; no
    row is.
    """
    conn = sqlite3.connect(path)
    try:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        roots = [
            root for (root,) in conn.execute(
                "SELECT rootpage FROM sqlite_master WHERE rootpage > 1"
                " AND tbl_name != 'meta' AND tbl_name NOT LIKE 'pages%'"
            )
        ]
    finally:
        conn.close()
    assert roots
    with open(path, "r+b") as handle:
        for root in roots:
            handle.seek((root - 1) * page_size)
            handle.write(b"\xff" * page_size)


class TestAStoreOverrideThatIsALink:
    """Overrides are resolved; the link is seen in the name that was given."""

    @pytest.mark.parametrize("variable, store, fill", [
        ("WORSAGA_INDEX_PATH", "index", lambda path: _fill_index(SITE, MINE, 1, path=path)),
        ("WORSAGA_CACHE_PATH", "cache", lambda path: _fill_cache(SITE, MINE, 1, path=path)),
    ])
    def test_it_is_refused_and_both_are_left(
        self, variable, store, fill, tmp_path, monkeypatch, capsys,
    ):
        real = tmp_path / "elsewhere" / "store.db"
        real.parent.mkdir()
        fill(real)
        link = tmp_path / "link.db"
        try:
            os.symlink(real, link)
        except (OSError, NotImplementedError):
            pytest.skip("this platform will not create a symbolic link here")
        monkeypatch.setenv(variable, str(link))
        before = real.read_bytes()

        code, out, _ = _run(
            ["purge", f"--{store}", "--all-accounts", "--yes"], capsys,
        )

        assert code == 1
        assert link.is_symlink()
        assert real.read_bytes() == before
        assert "is a symbolic link" in " ".join(out.split())


def _link_directory(real, link, kind):
    """Make *link* lead to the directory *real*: a symbolic link or a junction."""
    if kind == "junction":
        if sys.platform != "win32":
            pytest.skip("junctions are Windows's")
        import _winapi

        _winapi.CreateJunction(str(real), str(link))
        return
    try:
        os.symlink(real, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this platform will not create a symbolic link here")


class TestEveryLocationThatIsALink:
    """A downloads or state directory, or a store where it is by default,
    named by a link: the purge neither follows it nor removes it."""

    @pytest.mark.parametrize("kind", ["symlink", "junction"])
    def test_a_downloads_directory_is_not_emptied(
        self, kind, tmp_path, monkeypatch, capsys,
    ):
        real = tmp_path / "somebody's folder"
        real.mkdir()
        (real / "thesis.docx").write_bytes(b"years of work")
        link = tmp_path / "downloads-link"
        _link_directory(real, link, kind)
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(link))

        code, out, _ = _run(["purge", "--downloads", "--yes"], capsys)

        assert code == 1
        assert (real / "thesis.docx").read_bytes() == b"years of work"
        assert os.path.lexists(link)
        said = " ".join(out.split())
        assert f"refusing to empty {link}" in said
        assert "symbolic link" in said or "junction" in said

    @pytest.mark.parametrize("kind", ["symlink", "junction"])
    def test_a_state_directory_is_not_emptied(
        self, kind, tmp_path, monkeypatch, capsys,
    ):
        real = tmp_path / "state-elsewhere"
        monkeypatch.setenv("WORSAGA_STATE_DIR", str(real))
        records = _seed_state()
        link = tmp_path / "state-link"
        _link_directory(real, link, kind)
        monkeypatch.setenv("WORSAGA_STATE_DIR", str(link))
        before = _snapshot(real)

        code, out, _ = _run(["purge", "--state", "--yes"], capsys)

        assert code == 1
        assert _snapshot(real) == before and all(path.exists() for path in records)
        assert os.path.lexists(link)
        assert f"{link} is a" in " ".join(out.split())

    def test_a_store_where_it_is_by_default(self, tmp_path, monkeypatch, capsys):
        """No override to look at: the platform's own name for it is a link."""
        import platformdirs

        data = tmp_path / "data"
        data.mkdir()
        monkeypatch.setattr(platformdirs, "user_data_dir", lambda *a, **k: str(data))
        monkeypatch.delenv("WORSAGA_CACHE_PATH")
        real = tmp_path / "elsewhere.db"
        _fill_cache(SITE, MINE, 1, path=real)
        try:
            os.symlink(real, data / "cache.db")
        except (OSError, NotImplementedError):
            pytest.skip("this platform will not create a symbolic link here")
        assert default_cache_path() == real.resolve()
        before = real.read_bytes()

        code, out, _ = _run(
            ["purge", "--cache", "--all-accounts", "--yes"], capsys,
        )

        assert code == 1
        assert real.read_bytes() == before
        assert (data / "cache.db").is_symlink()
        assert "is a symbolic link" in " ".join(out.split())

    @pytest.mark.parametrize("kind", ["symlink", "junction"])
    def test_a_link_further_up_is_how_the_place_is_spelled(
        self, kind, tmp_path, monkeypatch, capsys,
    ):
        """macOS's /var is a link to /private/var: a parent is followed."""
        real = tmp_path / "real-parent"
        real.mkdir()
        spelled = tmp_path / "spelled-parent"
        _link_directory(real, spelled, kind)
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(spelled / "downloads"))
        downloads = _seed_downloads()

        code, _, _ = _run(["purge", "--downloads", "--yes"], capsys)

        assert code == 0
        assert not downloads.exists()
        assert not (real / "downloads").exists()
        assert real.is_dir() and os.path.lexists(spelled)


class TestTheStateDirectoryIsNeverWhereTheCommandRuns:
    def test_its_records_go_and_the_directory_stays(
        self, monkeypatch, capsys,
    ):
        """Linux and macOS would remove an empty working directory."""
        records = _seed_state()
        state = default_state_dir()
        monkeypatch.chdir(state)

        code, result = _run_json(["purge", "--state", "--yes"], capsys)

        assert code == 0
        assert not any(path.exists() for path in records)
        assert state.is_dir()
        target = _target(result, "state")
        assert target["status"] == "deleted"
        assert not any("remove_dir" in action for action in target["actions"])

    def test_entered_after_the_preview_it_still_stays(self, monkeypatch):
        """Looked at again right before it is removed, not only when listed."""
        records = _seed_state()
        state = default_state_dir()
        preview = purge.preview_purge(["state"])
        assert any(
            "remove_dir" in action for action in _target(preview, "state")["actions"]
        )
        monkeypatch.chdir(state)

        result = purge.run_purge(preview)

        assert not any(path.exists() for path in records)
        assert state.is_dir()
        target = _target(result, "state")
        assert target["status"] == "deleted", target.get("error")
        (action,) = [a for a in target["actions"] if "remove_dir" in a]
        assert action["result"] == "kept"
        assert "running" in action["note"]


class TestTheStateDirectoryIsLookedAtAgainBeforeTheRun:
    @pytest.mark.parametrize("kind", ["symlink", "junction"])
    def test_one_that_has_become_a_link_is_not_followed(
        self, kind, tmp_path, monkeypatch,
    ):
        """The records the preview listed are reached through the directory's
        name: once that name is a link, they are somewhere else's."""
        state = tmp_path / "state-dir"
        monkeypatch.setenv("WORSAGA_STATE_DIR", str(state))
        _seed_state()
        preview = purge.preview_purge(["state"])
        assert _target(preview, "state")["status"] == "planned"
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "syncstate.json").write_text('{"kept": true}')
        state.rename(tmp_path / "state-moved")
        _link_directory(elsewhere, state, kind)
        before = _snapshot(elsewhere)

        result = purge.run_purge(preview)

        target = _target(result, "state")
        assert target["status"] == "refused"
        assert f"{state} has become a" in target["error"]
        assert _snapshot(elsewhere) == before
        assert os.path.lexists(state)
        assert all(
            action.get("result") == "not attempted"
            for action in target["actions"]
        )
        assert result["ok"] is False


@pytest.mark.skipif(
    sys.platform != "win32", reason="Windows access lists exist only on Windows",
)
class TestAJournalInASharedFolder:
    def test_is_said_before_rows_are_removed_from_a_store_there(
        self, tmp_path, monkeypatch, capsys,
    ):
        """SQLite writes a journal while it removes rows and rebuilds the
        file, with what the folder passes on, which here lets every local
        account read it."""
        from worsaga import secureio

        shared = tmp_path / "shared"
        shared.mkdir()
        account = secureio._account_sid()
        assert secureio._set_dacl(shared, (
            f"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{account})"
            "(A;OICI;FR;;;BU)"
        ), protect=True) == 0
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(shared / "cache.db"))
        _fill_cache(SITE, MINE, 1)
        theirs = _fill_cache(SITE, THEIRS, 1)
        # Said once a process, and the seeding above said it already.
        # And once for a folder, which is recorded.
        secureio._reported_access_problems.clear()
        notices.notices_path().unlink()
        capsys.readouterr()

        code, out, err = _run(["--json", "purge", "--cache", "--yes"], capsys)

        assert code == 0
        assert _target(json.loads(out), "cache")["status"] == "purged"
        assert _cache_rows() == {theirs: 1}
        assert "journal" in err and f"'{shared}'" in err


# ── Auto-sync ─────────────────────────────────────────────────────


class TestAScheduledSyncIsReportedNotRemoved:
    def test_an_installed_auto_sync_is_named_with_its_remedy(
        self, tmp_path, monkeypatch, capsys,
    ):
        record = tmp_path / "autosync.json"
        record.write_text(json.dumps({"interval_minutes": 30}))
        monkeypatch.setattr(
            autosync, "autosync_status", lambda: {"state": "installed"},
        )
        _fill_cache(SITE, MINE, 1)

        code, out, err = _run(["purge", "--all", "--yes"], capsys)

        assert code == 0
        assert "a scheduled auto-sync is installed" in err
        assert "worsaga auto-sync remove" in err
        assert record.exists(), "the purge removed the auto-sync record"

    def test_it_is_in_the_structured_result(self, monkeypatch, capsys):
        monkeypatch.setattr(
            autosync, "autosync_status", lambda: {"state": "installed"},
        )

        _, result = _run_json(["purge"], capsys)

        assert result["autosync"]["installed"] is True
        assert result["autosync"]["remove_with"] == "worsaga auto-sync remove"
        assert any("auto-sync" in warning for warning in result["warnings"])

    def test_a_scheduler_that_cannot_be_asked_is_not_read_as_absent(
        self, tmp_path, monkeypatch, capsys,
    ):
        (tmp_path / "autosync.json").write_text("{}")

        def status():
            raise RuntimeError("scheduler unavailable")

        monkeypatch.setattr(autosync, "autosync_status", status)

        code, _, err = _run(["purge", "--cache"], capsys)

        assert code == 0
        assert "could not be asked" in err
        assert "worsaga auto-sync status" in err

    def test_nothing_is_said_when_none_is_installed(self, capsys):
        _, _, err = _run(["purge", "--all"], capsys)

        assert "auto-sync" not in err

    def test_it_is_not_mentioned_for_a_selection_it_cannot_refill(
        self, monkeypatch, capsys,
    ):
        monkeypatch.setattr(
            autosync, "autosync_status", lambda: {"state": "installed"},
        )

        _, _, err = _run(["purge", "--downloads", "--index"], capsys)

        assert "auto-sync" not in err


# ── Demo mode ─────────────────────────────────────────────────────


class TestDemoMode:
    def _demo_stores(self):
        cache = cache_module.demo_cache_path()
        from worsaga.textindex import demo_index_path

        _fill_cache(DEMO_BASE_URL, DEMO_USERID, 2, path=cache)
        _fill_index(DEMO_BASE_URL, DEMO_USERID, 1, path=demo_index_path())
        return cache, demo_index_path()

    def test_a_real_purge_takes_the_demo_siblings_with_it(self, capsys):
        demo_cache, demo_index = self._demo_stores()
        _fill_cache(SITE, MINE, 1)

        code, out, _ = _run(["purge", "--cache", "--index", "--yes"], capsys)

        assert code == 0
        assert not demo_cache.exists()
        assert not demo_index.exists()
        assert str(demo_cache) in out

    def test_a_demo_purge_reaches_only_demos_own_stores(
        self, tmp_path, monkeypatch, capsys,
    ):
        from worsaga import config

        demo_cache, demo_index = self._demo_stores()
        mine = _fill_cache(SITE, MINE, 2)
        docs = _fill_index(SITE, MINE, 1)
        downloads = _seed_downloads()
        state = _seed_state()
        monkeypatch.delenv("WORSAGA_TOKEN")
        stored = Path(config.DEFAULT_CONFIG_PATH)
        stored.parent.mkdir(parents=True)
        stored.write_text(json.dumps({"url": SITE, "token": "stored-token"}))

        code, result = _run_json(
            ["--demo", "purge", "--all", "--config", "--all-accounts", "--yes"],
            capsys,
        )

        assert code == 0
        assert not demo_cache.exists()
        assert not demo_index.exists()
        assert _cache_rows() == {mine: 2}
        assert _index_rows() == {docs: 1}
        assert (downloads / "ECON101-week3-pack.md").exists()
        assert all(path.exists() for path in state)
        assert json.loads(stored.read_text())["token"] == "stored-token"
        assert {t["name"]: t["status"] for t in result["targets"]} == {
            "cache_demo": "deleted", "index_demo": "deleted",
            "downloads": "skipped", "state": "skipped", "config": "skipped",
        }


class TestDemoModeRemovesOnlyFabricatedData:
    """Demo's sibling of a store may once have been the real store itself."""

    def _moved(self, tmp_path, monkeypatch, variable, fill):
        """Fill the store at ``*-demo.db``, then point the variable beside it."""
        area = tmp_path / "data"
        area.mkdir()
        former = area / "study-demo.db"
        monkeypatch.setenv(variable, str(former))
        fill()
        monkeypatch.setenv(variable, str(area / "study.db"))
        return former

    @pytest.mark.parametrize("extra", [[], ["--all-accounts"], [
        "--all-accounts", "--quarantined",
    ]])
    def test_a_former_real_cache_is_refused(
        self, extra, tmp_path, monkeypatch, capsys,
    ):
        former = self._moved(
            tmp_path, monkeypatch, "WORSAGA_CACHE_PATH",
            lambda: _fill_cache(SITE, MINE, 2),
        )
        before = former.read_bytes()

        code, out, _ = _run(["--demo", "purge", "--cache", *extra, "--yes"], capsys)

        assert code == 1
        assert former.read_bytes() == before
        assert "not demo mode's" in " ".join(out.split())
        # No flag is offered as the way to remove it.
        assert "rows - kept (not demo data)" in out

    def test_a_former_real_index_is_refused(self, tmp_path, monkeypatch, capsys):
        former = self._moved(
            tmp_path, monkeypatch, "WORSAGA_INDEX_PATH",
            lambda: _fill_index(SITE, MINE, 1),
        )
        before = former.read_bytes()

        code, out, _ = _run(
            ["--demo", "purge", "--index", "--all-accounts", "--yes"], capsys,
        )

        assert code == 1
        assert former.read_bytes() == before
        assert "not demo mode's" in " ".join(out.split())

    def test_rows_nobody_can_be_named_for_are_not_demos(self, capsys):
        cache = cache_module.demo_cache_path()
        _fill_cache(DEMO_BASE_URL, DEMO_USERID, 2, path=cache)
        _quarantine_in_cache(2, path=cache)
        before = cache.read_bytes()

        code, out, _ = _run(
            ["--demo", "purge", "--cache", "--quarantined", "--yes"], capsys,
        )

        assert code == 1
        assert cache.read_bytes() == before
        assert "not demo mode's" in " ".join(out.split())

    def test_a_sibling_whose_owners_cannot_be_told_is_refused(self, capsys):
        cache = cache_module.demo_cache_path()
        _fill_cache(DEMO_BASE_URL, DEMO_USERID, 2, path=cache)
        _mark_newer(cache)

        code, _, _ = _run(
            ["--demo", "purge", "--cache", "--all-accounts", "--yes"], capsys,
        )

        assert code == 1
        assert cache.exists()

    def test_demo_rows_alone_still_go(self, capsys):
        cache = cache_module.demo_cache_path()
        _fill_cache(DEMO_BASE_URL, DEMO_USERID, 2, path=cache)

        code, _, _ = _run(["--demo", "purge", "--cache", "--yes"], capsys)

        assert code == 0
        assert not cache.exists()


# ── What the preview says to do next ──────────────────────────────


def _command_lines(out):
    """Every line of *out* that is a ``worsaga`` command ready to be run."""
    return [
        line for line in out.splitlines()
        if line.strip().startswith("worsaga ") and "--yes" in line
    ]


class TestNoCommandIsWrittenOutToCopy:
    """A preview says to add --yes to what was run; it never rebuilds it.

    A command rebuilt from the arguments cannot carry what decided the
    preview without being one of them: a variable set for that one
    command, or the account the preview worked out from a store.
    """

    def test_an_override_set_for_one_command_is_not_dropped(
        self, tmp_path, monkeypatch, capsys,
    ):
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "temporary.db"))
        _fill_index(SITE, MINE, 1)

        code, out, _ = _run(["purge", "--index"], capsys)

        assert code == 0
        assert _command_lines(out) == []
        assert "run the same command again with --yes added." in out

    def test_an_account_worked_out_from_the_store_is_not_dropped(
        self, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_USERID")
        _fill_cache(SITE, THEIRS, 2)

        _, out, _ = _run(["purge", "--cache"], capsys)

        assert f"user id {THEIRS}" in out
        assert _command_lines(out) == []

    @pytest.mark.parametrize("argv", [
        ["purge"],
        ["purge", "--all", "--quarantined"],
        ["--demo", "purge"],
        ["--demo", "purge", "--cache"],
        ["--userid", str(THEIRS), "purge", "--cache"],
        ["--url", SITE, "purge", "--index", "--all-accounts"],
    ])
    def test_no_preview_writes_one_out(self, argv, capsys):
        _, out, _ = _run(argv, capsys)

        assert _command_lines(out) == []
        assert "--yes" in out

    def test_a_demo_preview_does_not_repeat_a_credentials_path(
        self, tmp_path, capsys,
    ):
        """Demo mode never reads that file, so never learns the token in its name."""
        creds = tmp_path / f"{TOKEN_LIKE}.json"
        creds.write_text(json.dumps({"url": SITE, "token": TOKEN_LIKE}))

        _, out, err = _run(
            ["--demo", "--creds-path", str(creds), "purge", "--cache"], capsys,
        )

        assert TOKEN_LIKE not in out + err

    def test_a_command_that_would_repeat_a_secret_is_not_written_out(
        self, capsys,
    ):
        token = os.environ["WORSAGA_TOKEN"]

        _, out, err = _run(["--url", f"{SITE}/{token}", "purge", "--cache"], capsys)

        assert "run the same command again with --yes added." in out
        assert "worsaga --url" not in out
        assert token not in out + err


# ── Downloads: more of what is not Worsaga's ──────────────────────


class TestDownloadsRefusesMore:
    def _refused(self, capsys, *, reason):
        code, out, _ = _run(["purge", "--downloads", "--yes"], capsys)
        assert code == 1
        assert "NOT REMOVED" in out
        assert reason in " ".join(out.split())

    def test_the_working_directory_is_refused(self, monkeypatch, capsys):
        downloads = _seed_downloads()
        before = _snapshot(downloads)
        monkeypatch.chdir(downloads)

        self._refused(
            capsys, reason="it is the directory this command is running in",
        )
        assert _snapshot(downloads) == before

    def test_a_directory_holding_the_working_directory_is_refused(
        self, monkeypatch, capsys,
    ):
        downloads = _seed_downloads()
        before = _snapshot(downloads)
        monkeypatch.chdir(downloads / "ECON101")

        self._refused(
            capsys,
            reason="the directory this command is running in is inside it",
        )
        assert _snapshot(downloads) == before

    def test_the_credentials_file_in_use_is_refused(self, monkeypatch, capsys):
        downloads = _seed_downloads()
        creds = downloads / "credentials.json"
        creds.write_text(json.dumps({"url": SITE, "userid": MINE}))
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(creds))

        self._refused(
            capsys, reason="it also holds Worsaga's credentials file in use",
        )
        assert creds.exists()

    def test_the_scheduled_syncs_folder_is_refused(self, monkeypatch, capsys):
        """A launch agent folder holds the job's file and other programs'."""
        agents = default_downloads_dir()
        agents.mkdir(parents=True)
        other = agents / "com.example.other-agent.plist"
        other.write_text("<plist/>")
        monkeypatch.setattr(
            autosync, "_macos_plist_path",
            lambda: agents / "com.worsaga.autosync.plist",
        )

        self._refused(capsys, reason="scheduled sync's files")
        assert other.exists()

    def test_a_mount_point_is_refused(self, monkeypatch, capsys):
        downloads = _seed_downloads()
        before = _snapshot(downloads)
        real = os.path.ismount
        monkeypatch.setattr(
            os.path, "ismount",
            lambda path: Path(path) == downloads or real(path),
        )

        self._refused(capsys, reason="it is a mount point")
        assert _snapshot(downloads) == before

    @pytest.mark.parametrize("name", [".GIT", ".Git"])
    def test_a_repository_in_any_letter_case_is_refused(self, name, capsys):
        downloads = _seed_downloads()
        (downloads / "thesis" / name).mkdir(parents=True)
        (downloads / "thesis" / name / "HEAD").write_text("ref: refs/heads/main\n")
        before = _snapshot(downloads)

        self._refused(capsys, reason="it contains a git repository")
        assert _snapshot(downloads) == before

    def test_a_part_that_cannot_be_read_is_refused(self, monkeypatch, capsys):
        """An unread subtree has not been shown to be safe to empty."""
        downloads = _seed_downloads()
        before = _snapshot(downloads)
        hidden = downloads / "ECON101"
        real_scandir = os.scandir

        def scandir(path="."):
            if Path(path) == hidden:
                raise PermissionError(errno.EACCES, "Access is denied")
            return real_scandir(path)

        with monkeypatch.context() as patch:
            patch.setattr(purge.os, "scandir", scandir)
            self._refused(capsys, reason="part of it could not be read")
        assert _snapshot(downloads) == before

    @pytest.mark.skipif(
        not os.path.exists(str(Path.home()).swapcase()),
        reason="needs a filesystem that ignores letter case",
    )
    def test_the_home_directory_is_known_whatever_its_spelling(
        self, tmp_path, monkeypatch, capsys,
    ):
        """Where names compare as spelled (macOS), identity still knows."""
        home = tmp_path / "home" / "student"
        home.mkdir(parents=True)
        (home / "thesis.docx").write_bytes(b"years of work")
        spelled = Path(str(home).swapcase())
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: spelled))
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(home))
        # Compare names exactly as written, as a case-preserving
        # filesystem that ignores case leaves them.
        monkeypatch.setattr(purge, "_resolved", lambda path: path)
        monkeypatch.setattr(
            purge, "_same_path", lambda left, right: str(left) == str(right),
        )
        monkeypatch.setattr(
            purge, "_holds",
            lambda parent, child: str(child) == str(parent)
            or str(parent) in [str(p) for p in Path(child).parents],
        )

        self._refused(capsys, reason="it is your home directory")
        assert (home / "thesis.docx").read_bytes() == b"years of work"

    @pytest.mark.parametrize("name", [".git", ".GIT"])
    def test_a_repositorys_own_git_folder_is_refused(
        self, name, tmp_path, monkeypatch, capsys,
    ):
        """Its objects and refs hold no ``.git`` of their own to find."""
        metadata = tmp_path / "thesis" / name
        (metadata / "refs" / "heads").mkdir(parents=True)
        (metadata / "HEAD").write_text("ref: refs/heads/main\n")
        (metadata / "refs" / "heads" / "main").write_text("0" * 40 + "\n")
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(metadata))
        before = _snapshot(metadata)

        self._refused(capsys, reason="git repository")
        assert _snapshot(metadata) == before

    def test_the_folder_itself_goes_only_as_a_listed_action(self, capsys):
        downloads = _seed_downloads()

        _, listing = _run_json(["purge", "--downloads"], capsys)
        code, _ = _run_json(["purge", "--downloads", "--yes"], capsys)

        removals = [
            action["remove_dir"] for action in _target(listing, "downloads")["actions"]
            if "remove_dir" in action
        ]
        assert removals == [str(downloads)]
        assert code == 0
        assert not downloads.exists()

    def test_a_folder_that_will_not_go_is_a_failure(
        self, tmp_path, monkeypatch, capsys,
    ):
        chosen = tmp_path / "course-files"
        chosen.mkdir()
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(chosen))
        real = os.rmdir

        def rmdir(path, *args, **kwargs):
            if Path(path) == chosen:
                raise PermissionError(errno.EACCES, "Access is denied")
            return real(path, *args, **kwargs)

        monkeypatch.setattr(purge.os, "rmdir", rmdir)

        code, out, _ = _run(["purge", "--downloads", "--yes"], capsys)

        assert code == 1
        assert chosen.is_dir()
        assert f"not removed: the directory {chosen}" in out

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows junctions")
    def test_a_junction_inside_is_removed_as_itself(self, tmp_path, capsys):
        import _winapi

        downloads = _seed_downloads()
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("not Worsaga's\n")
        _winapi.CreateJunction(str(outside), str(downloads / "junction"))

        code, _, _ = _run(["purge", "--downloads", "--yes"], capsys)

        assert code == 0
        assert not downloads.exists()
        assert (outside / "keep.txt").read_text() == "not Worsaga's\n"


# ── Two locations that are one file ───────────────────────────────


class TestLocationsThatCollide:
    def test_a_demo_sibling_that_is_the_real_cache_is_refused(
        self, tmp_path, monkeypatch, capsys,
    ):
        area = tmp_path / "study"
        area.mkdir()
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(area / "private-demo.db"))
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(area / "private.db"))
        _fill_cache(SITE, MINE, 2)
        before = (area / "private-demo.db").read_bytes()

        code, out, _ = _run(
            ["--demo", "purge", "--index", "--all-accounts", "--yes"], capsys,
        )

        assert code == 1
        assert (area / "private-demo.db").read_bytes() == before
        assert "are the same file" in " ".join(out.split())

    def test_a_cache_path_that_is_the_config_file_is_refused(
        self, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_TOKEN")
        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(
            {"url": SITE, "token": "stored-token-value", "userid": MINE},
        ))
        before = path.read_bytes()
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(path))

        code, out, _ = _run(
            ["purge", "--all", "--all-accounts", "--quarantined", "--yes"],
            capsys,
        )

        assert code == 1
        assert path.read_bytes() == before
        assert (
            "Worsaga's config file and the sync cache are the same file"
            in " ".join(out.split())
        )

    def test_a_hard_link_is_the_same_file_by_another_name(
        self, tmp_path, monkeypatch, capsys,
    ):
        _fill_cache(SITE, MINE, 1)
        alias = tmp_path / "index-alias.db"
        try:
            os.link(default_cache_path(), alias)
        except (OSError, NotImplementedError):
            pytest.skip("this filesystem will not make a hard link here")
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(alias))

        code, out, _ = _run(
            ["purge", "--index", "--all-accounts", "--quarantined", "--yes"],
            capsys,
        )

        assert code == 1
        assert alias.exists() and default_cache_path().exists()
        assert "the sync cache and the search index are the same file" in (
            " ".join(out.split())
        )

    def test_demo_mode_will_not_sync_into_a_real_store(
        self, tmp_path, monkeypatch, capsys,
    ):
        """The cache's demo sibling named as the real index: no demo write."""
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "c.db"))
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "c-demo.db"))
        _fill_index(SITE, MINE, 1)
        before = (tmp_path / "c-demo.db").read_bytes()

        code, _, err = _run(["--demo", "sync"], capsys)

        assert code == 1
        assert (tmp_path / "c-demo.db").read_bytes() == before
        assert "demo mode will not use" in err

    def test_a_demo_sync_whose_index_is_another_store_still_finishes(
        self, tmp_path, monkeypatch, capsys,
    ):
        """Demo's cache is a file of its own and the sync commits to it;
        demo's index is, by overrides, the real cache. The index step
        says so rather than failing a run that has already committed."""
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "s-demo.db"))
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "s.db"))

        code, out, _ = _run(["--json", "--demo", "sync"], capsys)

        assert code == 0
        result = json.loads(out)
        assert result["outcome"] == "success"
        assert any("search index" in warning for warning in result["warnings"])
        assert (tmp_path / "s-demo-demo.db").is_file()
        assert not (tmp_path / "s-demo.db").exists()

    def test_a_demo_sync_whose_index_has_no_place_still_finishes(
        self, tmp_path, monkeypatch, capsys,
    ):
        """An index override naming a drive root has no name to put
        demo's file beside."""
        monkeypatch.setenv("WORSAGA_INDEX_PATH", tmp_path.anchor)

        code, out, _ = _run(["--json", "--demo", "sync"], capsys)

        assert code == 0
        result = json.loads(out)
        assert result["outcome"] == "success"
        assert any("search index" in warning for warning in result["warnings"])


# ── A file that is not one of Worsaga's stores ────────────────────


class TestAFileThatIsNotAWorsagaStore:
    def _photos(self, path):
        conn = sqlite3.connect(path)
        try:
            conn.execute("CREATE TABLE photos (name TEXT)")
            conn.executemany(
                "INSERT INTO photos VALUES (?)",
                [("beach.jpg",), ("graduation.jpg",)],
            )
            conn.commit()
        finally:
            conn.close()

    @pytest.mark.parametrize("extra", [[], ["--all-accounts", "--quarantined"]])
    def test_a_database_with_other_tables_is_never_removed(self, extra, capsys):
        self._photos(default_cache_path())
        before = default_cache_path().read_bytes()

        code, out, _ = _run(["purge", "--cache", *extra, "--yes"], capsys)

        assert code == 1
        assert default_cache_path().read_bytes() == before
        assert "tables Worsaga never creates (photos)" in " ".join(out.split())

    def test_an_empty_database_is_a_store_with_nothing_in_it(self, capsys):
        sqlite3.connect(default_index_path()).close()

        code, _, _ = _run(["purge", "--index", "--yes"], capsys)

        assert code == 0
        assert not default_index_path().exists()

    @pytest.mark.parametrize("extra", [
        [], ["--all-accounts"], ["--all-accounts", "--quarantined"],
    ])
    def test_a_table_that_only_shares_a_name_is_not_worsagas(
        self, extra, capsys,
    ):
        """Somebody's notes, with an override pointing the index at them."""
        conn = sqlite3.connect(default_index_path())
        try:
            conn.execute("CREATE TABLE documents (title TEXT, body TEXT)")
            conn.execute(
                "INSERT INTO documents VALUES ('thesis', 'chapter three')",
            )
            conn.commit()
        finally:
            conn.close()
        before = default_index_path().read_bytes()

        code, out, _ = _run(["purge", "--index", *extra, "--yes"], capsys)

        assert code == 1
        assert default_index_path().read_bytes() == before
        assert "not shaped like Worsaga's" in " ".join(out.split())

    @pytest.mark.parametrize("marker", [None, "1", "99"])
    @pytest.mark.parametrize("extra", [
        [], ["--all-accounts"], ["--all-accounts", "--quarantined"],
    ])
    def test_a_notes_database_with_a_common_pages_table_is_not_the_index(
        self, extra, marker, capsys,
    ):
        """Pages of somebody's notes, shaped as anybody would shape them.

        The search index's full-text table has these three columns too,
        but nothing about them is Worsaga's alone: only its own table of
        documents shows a file is the index, with or without a version
        marker beside it.
        """
        conn = sqlite3.connect(default_index_path())
        try:
            conn.execute(
                "CREATE TABLE pages (doc_id INTEGER, page INTEGER, text TEXT)"
            )
            conn.execute("INSERT INTO pages VALUES (1, 1, 'lecture notes')")
            if marker is not None:
                conn.execute(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
                )
                conn.execute(
                    "INSERT INTO meta VALUES ('schema_version', ?)", (marker,),
                )
            conn.commit()
        finally:
            conn.close()
        before = default_index_path().read_bytes()

        _, listing = _run_json(["purge", "--index", *extra], capsys)
        code, out, _ = _run(["purge", "--index", *extra, "--yes"], capsys)

        target = _target(listing, "index")
        assert target["removal"] is None
        assert target["actions"] == []
        assert code == 1
        assert default_index_path().read_bytes() == before
        assert "not known to be one of Worsaga's stores" in " ".join(out.split())

    @pytest.mark.parametrize("extra", [[], ["--all-accounts", "--quarantined"]])
    def test_a_log_of_runs_alone_is_not_the_cache(self, extra, capsys):
        """Another tool's record of its runs, under the cache's name for one."""
        conn = sqlite3.connect(default_cache_path())
        try:
            conn.execute(
                "CREATE TABLE sync_runs (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " site TEXT NOT NULL, started_at INTEGER NOT NULL,"
                " finished_at INTEGER NOT NULL, summary TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO sync_runs (site, started_at, finished_at, summary)"
                " VALUES ('photos', 1, 2, 'ok')"
            )
            conn.commit()
        finally:
            conn.close()
        before = default_cache_path().read_bytes()

        _, listing = _run_json(["purge", "--cache", *extra], capsys)
        code, _, _ = _run(["purge", "--cache", *extra, "--yes"], capsys)

        assert _target(listing, "cache")["removal"] is None
        assert code == 1
        assert default_cache_path().read_bytes() == before

    def test_a_version_marker_does_not_make_other_tables_worsagas(
        self, capsys,
    ):
        conn = sqlite3.connect(default_cache_path())
        try:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("INSERT INTO meta VALUES ('schema_version', '99')")
            conn.commit()
        finally:
            conn.close()
        self._photos(default_cache_path())
        before = default_cache_path().read_bytes()

        code, out, _ = _run(
            ["purge", "--cache", "--all-accounts", "--quarantined", "--yes"],
            capsys,
        )

        assert code == 1
        assert default_cache_path().read_bytes() == before
        assert "tables Worsaga never creates (photos)" in " ".join(out.split())

    def test_a_version_marker_alone_is_not_a_store(self, capsys):
        """No table Worsaga keeps anything in, whatever the marker says."""
        conn = sqlite3.connect(default_cache_path())
        try:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("INSERT INTO meta VALUES ('schema_version', '99')")
            conn.commit()
        finally:
            conn.close()
        before = default_cache_path().read_bytes()

        code, _, _ = _run(
            ["purge", "--cache", "--all-accounts", "--quarantined", "--yes"],
            capsys,
        )

        assert code == 1
        assert default_cache_path().read_bytes() == before

    def test_worsagas_own_tables_without_their_marker_are_a_damaged_store(
        self, capsys,
    ):
        """The tables are Worsaga's, column for column: --all-accounts may go."""
        _fill_index(SITE, MINE, 1)
        conn = sqlite3.connect(default_index_path(), isolation_level=None)
        try:
            conn.execute("DROP TABLE meta")
        finally:
            conn.close()

        refused, _, _ = _run(["purge", "--index", "--yes"], capsys)
        code, out, _ = _run(
            ["purge", "--index", "--all-accounts", "--yes"], capsys,
        )

        assert refused == 1
        assert code == 0
        assert not default_index_path().exists()
        assert "whose data it holds could not be determined" in " ".join(out.split())


# ── The rows the preview counted, and no others ───────────────────


class TestTheStoreIsPurgedAsThePreviewCountedIt:
    def test_a_store_waiting_for_its_migrations_is_not_migrated_first(
        self, capsys,
    ):
        """The scrub would delete the unreadable quarantined row; it stays."""
        _fill_cache(SITE, MINE, 1)
        conn = sqlite3.connect(default_cache_path(), isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO items VALUES (?, 'grades', 'g:1', 'fp',"
                " '{not json', 1, 1, 1)", (LEGACY_SITE,),
            )
            conn.execute(
                "DELETE FROM meta WHERE key IN"
                " ('grades_feedback_scrubbed', 'grades_feedback_reclaimed')"
            )
        finally:
            conn.close()

        _, listing = _run_json(["purge", "--cache"], capsys)
        code, result = _run_json(["purge", "--cache", "--yes"], capsys)

        kept = [
            group["kind"] for group in _target(listing, "cache")["contents"]
            if not group["selected"]
        ]
        assert kept == ["quarantined"]
        assert code == 0
        assert _target(result, "cache")["status"] == "purged"
        assert _cache_rows() == {LEGACY_SITE: 1}

    def test_an_index_a_release_wrote_is_purged_as_it_is(self, capsys):
        """Nothing is created in it, not even a table later builds add."""
        _fill_index(SITE, MINE, 1)
        theirs = _fill_index(SITE, THEIRS, 1)
        conn = sqlite3.connect(default_index_path(), isolation_level=None)
        try:
            conn.execute("DROP TABLE extraction_failures")
        finally:
            conn.close()

        code, _ = _run_json(["purge", "--index", "--yes"], capsys)

        assert code == 0
        assert _index_rows() == {theirs: 1}
        conn = sqlite3.connect(default_index_path())
        try:
            tables = {
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        finally:
            conn.close()
        assert "extraction_failures" not in tables


# ── Which account is the current one ──────────────────────────────


class TestWhichAccountIsCurrent:
    @pytest.mark.parametrize("argv, env", [
        (["--userid", "-1"], None),
        ([], "oops"),
        ([], "-5"),
    ])
    def test_a_user_id_that_is_not_one_is_refused(
        self, argv, env, monkeypatch, capsys,
    ):
        if env is None:
            monkeypatch.delenv("WORSAGA_USERID")
        else:
            monkeypatch.setenv("WORSAGA_USERID", env)
        theirs = _fill_cache(SITE, THEIRS, 2)

        code, out, _ = _run([*argv, "purge", "--cache", "--yes"], capsys)

        assert code == 1
        assert _cache_rows() == {theirs: 2}
        assert "is not a Moodle user id" in " ".join(out.split())

    def test_a_user_id_in_the_config_file_that_is_not_one_is_refused(
        self, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_USERID")
        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"url": SITE, "userid": "seven"}))
        theirs = _fill_cache(SITE, THEIRS, 2)

        code, out, _ = _run(["purge", "--cache", "--yes"], capsys)

        assert code == 1
        assert _cache_rows() == {theirs: 2}
        assert "the 'userid' in" in out

    @pytest.mark.parametrize("extra", [[], ["--quarantined"]])
    def test_two_accounts_and_no_user_id_refuse_whatever_else_is_there(
        self, extra, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_USERID")
        _fill_cache(SITE, MINE, 1)
        _fill_cache(SITE, THEIRS, 1)
        _fill_cache(DEMO_BASE_URL, DEMO_USERID, 1)
        _quarantine_in_cache(2)
        before = _cache_rows()

        code, result = _run_json(["purge", "--cache", *extra, "--yes"], capsys)

        assert code == 1
        assert _target(result, "cache")["status"] == "refused"
        assert _cache_rows() == before

    def test_a_store_that_now_names_another_account_is_refused(self):
        """The account the preview inferred is the one the run acts on."""
        _fill_cache(SITE, THEIRS, 2)
        preview = purge.preview_purge(
            ["cache"], account={"site": SITE, "user_id": None},
        )
        chosen = [
            group["user_id"] for group in _target(preview, "cache")["contents"]
            if group["selected"]
        ]
        with CacheStore() as store:
            store.purge_scope(scope_key(SITE, THEIRS))
        other = _fill_cache(SITE, 88, 2)

        result = purge.run_purge(preview)

        assert chosen == [THEIRS]
        assert result["ok"] is False
        target = _target(result, "cache")
        assert target["status"] == "refused"
        assert "not what the preview showed" in target["error"]
        assert _cache_rows() == {other: 2}


class TestOneCurrentAccountPerPurge:
    """With no user id configured, every store a purge covers has to agree."""

    def test_two_stores_that_name_two_accounts_are_both_refused(
        self, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_USERID")
        in_cache = _fill_cache(SITE, MINE, 2)
        in_index = _fill_index(SITE, THEIRS, 1)

        code, result = _run_json(["purge", "--cache", "--index", "--yes"], capsys)

        assert code == 1
        assert _cache_rows() == {in_cache: 2}
        assert _index_rows() == {in_index: 1}
        for name in ("cache", "index"):
            target = _target(result, name)
            assert target["status"] == "refused", name
            assert "more than one account" in target["error"], name
            # Neither is "this account" when the stores disagree.
            assert not any(group["current"] for group in target["contents"])

    def test_all_accounts_is_still_every_account(self, monkeypatch, capsys):
        monkeypatch.delenv("WORSAGA_USERID")
        _fill_cache(SITE, MINE, 2)
        _fill_index(SITE, THEIRS, 1)

        code, _ = _run_json(
            ["purge", "--cache", "--index", "--all-accounts", "--yes"], capsys,
        )

        assert code == 0
        assert not default_cache_path().exists()
        assert not default_index_path().exists()

    def test_one_account_across_the_stores_is_the_current_one(
        self, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_USERID")
        _fill_cache(SITE, MINE, 2)
        _fill_index(SITE, MINE, 1)

        _, listing = _run_json(["purge", "--cache", "--index"], capsys)
        code, _ = _run_json(["purge", "--cache", "--index", "--yes"], capsys)

        assert listing["account"]["user_id"] == MINE
        assert listing["account"]["inferred"] is True
        assert code == 0
        assert not default_cache_path().exists()
        assert not default_index_path().exists()

    def test_a_store_holding_another_site_does_not_disagree(
        self, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_USERID")
        mine = _fill_cache(SITE, MINE, 2)
        theirs = _fill_cache(LEGACY_SITE, THEIRS, 1)
        _fill_index(SITE, MINE, 1)

        code, _ = _run_json(["purge", "--cache", "--index", "--yes"], capsys)

        assert code == 0
        assert _cache_rows() == {theirs: 1}
        assert mine not in _cache_rows()
        assert not default_index_path().exists()


class TestTheRunIsThePreview:
    """``run_purge`` carries out what the preview planned, and nothing else."""

    def _owned(self, monkeypatch, token="stored-token-of-this-machine"):
        monkeypatch.delenv("WORSAGA_TOKEN")
        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        content = {"url": SITE, "userid": MINE}
        if token:
            content["token"] = token
        path.write_text(json.dumps(content))
        return path

    def test_a_refused_token_removal_stays_refused(
        self, tmp_path, monkeypatch,
    ):
        """The preview read another credentials file; the run must not forget it."""
        owned = self._owned(monkeypatch)
        external = tmp_path / "theirs.json"
        external.write_text(json.dumps(
            {"url": SITE, "token": "a-different-token-value", "userid": MINE},
        ))
        before = owned.read_bytes()

        preview = purge.preview_purge(["config"], creds_path=external)
        result = purge.run_purge(preview)

        assert _target(preview, "config")["status"] == "refused"
        assert result["ok"] is False
        assert _target(result, "config")["status"] == "refused"
        assert owned.read_bytes() == before

    def test_a_token_that_appeared_after_the_preview_is_left(
        self, monkeypatch,
    ):
        owned = self._owned(monkeypatch, token=None)
        preview = purge.preview_purge(["config"])
        owned.write_text(json.dumps(
            {"url": SITE, "userid": MINE, "token": "arrived-after-the-preview"},
        ))

        result = purge.run_purge(preview)

        assert _target(preview, "config")["actions"] == []
        assert json.loads(owned.read_text())["token"] == "arrived-after-the-preview"
        assert _target(result, "config")["actions"] == []

    def test_a_file_the_preview_did_not_list_is_not_removed(self, monkeypatch):
        owned = self._owned(monkeypatch)
        preview = purge.preview_purge(["config"])
        leftover = owned.with_name(owned.name + ".0a1b2c3d4e5f.tmp")
        leftover.write_text("{}")

        result = purge.run_purge(preview)

        target = _target(result, "config")
        assert target["status"] == "refused"
        assert "not what the preview showed" in target["error"]
        assert leftover.exists()
        assert json.loads(owned.read_text())["token"] == (
            "stored-token-of-this-machine"
        )

    def test_the_run_takes_no_credentials_of_its_own(self, tmp_path):
        preview = purge.preview_purge(["cache"])

        with pytest.raises(TypeError):
            purge.run_purge(preview, creds_path=tmp_path / "other.json")


# ── Locks, and files somebody may be writing ──────────────────────


class TestLocksAndLiveFiles:
    def test_a_sync_lock_that_cannot_be_taken_stops_the_purge(
        self, monkeypatch, capsys,
    ):
        mine = _fill_cache(SITE, MINE, 2)

        def refuse(*args, **kwargs):
            raise PermissionError(errno.EACCES, "Permission denied")

        with monkeypatch.context() as patch:
            patch.setattr(synclock, "open_new_private_file", refuse)
            code, result = _run_json(["purge", "--cache", "--yes"], capsys)

        assert code == 1
        target = _target(result, "cache")
        assert target["status"] == "refused"
        assert "could not be created" in target["error"]
        assert _cache_rows() == {mine: 2}

    @pytest.mark.parametrize("text", [
        json.dumps({"url": SITE, "userid": 7}), " " * 4097 + "years of notes",
    ], ids=["somebody's-json", "larger-than-any-lock"])
    def test_a_file_under_the_state_lock_s_name_is_said_to_be_that(
        self, capsys, text,
    ):
        """Not a lock that could not be created for an unknown reason."""
        files = _seed_state()
        lock = syncstate.state_lock_path()
        lock.write_text(text, encoding="utf-8")
        old = time.time() - 3600
        os.utime(lock, (old, old))

        code, result = _run_json(["purge", "--state", "--yes"], capsys)

        assert code == 1
        target = _target(result, "state")
        assert target["status"] == "refused"
        assert "is not a lock Worsaga made" in target["error"]
        assert "unknown error" not in target["error"]
        assert lock.read_text(encoding="utf-8") == text
        assert all(path.exists() for path in files)

    def test_a_state_lock_a_live_writer_holds_stops_the_state_purge(
        self, capsys,
    ):
        files = _seed_state()
        writer = SyncLock(
            "worsaga-syncstate", syncstate.sync_state_path(),
            path=syncstate.state_lock_path(),
            ttl_seconds=syncstate.STATE_LOCK_TTL_SECONDS,
        )
        assert writer.acquire()
        try:
            code, result = _run_json(["purge", "--state", "--yes"], capsys)
        finally:
            writer.release()

        assert code == 1
        assert _target(result, "state")["status"] == "busy"
        assert all(path.exists() for path in files if path.suffix != ".lock")

    def test_an_unfinished_write_from_the_last_minute_is_left_alone(
        self, capsys,
    ):
        state = default_state_dir()
        state.mkdir(parents=True)
        (state / "syncstate.json").write_text("{}")
        young = state / "syncstate.json.0123456789ab.tmp"
        young.write_text("{}")

        code, result = _run_json(["purge", "--state", "--yes"], capsys)

        assert code == 1
        assert _target(result, "state")["status"] == "busy"
        assert young.exists()
        assert (state / "syncstate.json").exists()

    def test_a_directory_the_preview_did_not_list_stays(
        self, tmp_path, monkeypatch, capsys,
    ):
        chosen = tmp_path / "an-empty-directory-of-mine"
        chosen.mkdir()
        monkeypatch.setenv("WORSAGA_STATE_DIR", str(chosen))

        code, result = _run_json(["purge", "--state", "--yes"], capsys)

        assert code == 0
        assert _target(result, "state")["status"] == "absent"
        assert chosen.is_dir()

    def test_a_file_that_only_looks_like_a_sync_lock_is_left_alone(
        self, capsys,
    ):
        _fill_cache(SITE, MINE, 1)
        cache = default_cache_path()
        theirs = cache.with_name(f"{cache.name}.sync-thesis.lock")
        theirs.write_text("chapter three\n")
        week_ago = time.time() - 7 * 86400
        os.utime(theirs, (week_ago, week_ago))

        code, result = _run_json(["purge", "--cache", "--yes"], capsys)

        assert code == 0
        assert theirs.read_text() == "chapter three\n"
        assert theirs.name not in json.dumps(result)

    def test_a_lock_the_purge_took_and_could_not_let_go_is_a_failure(
        self, monkeypatch, capsys,
    ):
        """The lock file was not there to list; it is there afterwards."""
        _fill_cache(SITE, MINE, 1)
        real = Path.unlink

        def unlink(self, *args, **kwargs):
            if self.name.endswith(".lock"):
                raise PermissionError(errno.EACCES, "Access is denied")
            return real(self, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", unlink)
            code, result = _run_json(["purge", "--cache", "--yes"], capsys)

        target = _target(result, "cache")
        assert code == 1
        assert target["status"] == "failed"
        assert ".sync-" in target["error"]
        assert not default_cache_path().exists()

    def test_the_state_locks_the_purge_took_are_checked_too(
        self, monkeypatch, capsys,
    ):
        state = default_state_dir()
        state.mkdir(parents=True)
        (state / "syncstate.json").write_text("{}")
        real = Path.unlink

        def unlink(self, *args, **kwargs):
            if self.name == "notices.lock":
                raise PermissionError(errno.EACCES, "Access is denied")
            return real(self, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", unlink)
            code, result = _run_json(["purge", "--state", "--yes"], capsys)

        assert code == 1
        assert _target(result, "state")["status"] == "failed"
        assert "notices.lock" in _target(result, "state")["error"]

    def test_an_unfinished_write_whose_age_cannot_be_told_is_left(
        self, monkeypatch,
    ):
        state = default_state_dir()
        state.mkdir(parents=True)
        leftover = state / "syncstate.json.0123456789ab.tmp"
        leftover.write_text("{}")
        hour_ago = time.time() - 3600
        os.utime(leftover, (hour_ago, hour_ago))
        preview = purge.preview_purge(["state"])
        planned = _target(preview, "state")["status"]
        real = os.lstat

        def lstat(path, *args, **kwargs):
            if Path(path) == leftover:
                raise PermissionError(errno.EACCES, "Access is denied")
            return real(path, *args, **kwargs)

        monkeypatch.setattr(purge.os, "lstat", lstat)

        result = purge.run_purge(preview)

        assert planned == "planned"
        assert result["ok"] is False
        assert "could not be looked at" in _target(result, "state")["error"]
        assert leftover.exists()


# ── Failures are reported as failures ─────────────────────────────


class TestFailuresAreFailures:
    def test_each_owner_is_reported_as_it_ended(self, monkeypatch, capsys):
        _fill_cache(SITE, MINE, 1)
        _fill_cache(SITE, THEIRS, 1)
        _quarantine_in_cache(2)

        def broken(self):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(CacheStore, "purge_unattributable", broken)

        code, out, _ = _run(
            ["purge", "--cache", "--quarantined", "--yes"], capsys,
        )

        assert code == 1
        assert f"this account ({SITE}, user id {MINE}): 3 rows - removed" in out
        assert (
            "older data no account can read (quarantined): 2 rows - NOT removed"
            in out
        )

    def test_a_store_that_could_not_be_looked_at_is_not_absent(
        self, monkeypatch, capsys,
    ):
        _fill_cache(SITE, MINE, 1)
        cache = default_cache_path()
        real = os.lstat

        def lstat(path, *args, **kwargs):
            if Path(path) == cache:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(purge.os, "lstat", lstat)
            code, result = _run_json(["purge", "--cache", "--yes"], capsys)

        assert code == 1
        assert _target(result, "cache")["status"] == "refused"
        assert "Permission denied" in _target(result, "cache")["error"]
        assert cache.exists()

    def test_a_subdirectory_that_would_not_go_is_reported(
        self, monkeypatch, capsys,
    ):
        downloads = _seed_downloads()
        stuck = downloads / "ECON101" / "week3"
        real = os.rmdir

        def rmdir(path, *args, **kwargs):
            if Path(path) == stuck:
                raise PermissionError(errno.EACCES, "Access is denied")
            return real(path, *args, **kwargs)

        monkeypatch.setattr(purge.os, "rmdir", rmdir)

        code, result = _run_json(["purge", "--downloads", "--yes"], capsys)

        assert code == 1
        target = _target(result, "downloads")
        assert target["status"] == "failed"
        assert str(stuck) in target["error"]
        assert stuck.is_dir()


# ── No token is printed ───────────────────────────────────────────


class TestNoTokenIsPrinted:
    def test_a_token_pasted_into_the_site_address(self, monkeypatch, capsys):
        monkeypatch.delenv("WORSAGA_TOKEN")
        monkeypatch.delenv("WORSAGA_URL")
        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(
            {"url": f"{SITE}/{TOKEN_LIKE}", "token": TOKEN_LIKE, "userid": MINE},
        ))

        _, out, err = _run(["purge"], capsys)
        _, as_json, _ = _run(["--json", "purge", "--config"], capsys)

        assert "Current account:" in out
        assert TOKEN_LIKE not in out + err + as_json
        # Withheld whole rather than printed with the token struck out: an
        # address can hold it in spellings nothing strikes.
        assert "site address not shown" in out
        assert json.loads(as_json)["account"]["site"] is None


# ── The selection ─────────────────────────────────────────────────


def test_a_selection_given_once_is_read_once():
    preview = purge.preview_purge(iter(["cache", "index"]))

    assert preview["selection"] == ["cache", "index"]
