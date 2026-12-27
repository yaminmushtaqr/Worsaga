"""Tests for the local SQLite cache store."""

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from worsaga.cache import (
    CacheStore,
    default_cache_path,
    read_category_synced_at,
    read_last_sync_at,
    sanitize_payload,
)
from worsaga.principal import principal_meta_key, scope_key
from worsaga.redact import REDACTED, remember_secret

#: Shaped like a Moodle token, and assembled so the literal never appears
#: in this file.
CREDENTIAL = "0f1e2d3c" * 4


class TestDefaultCachePath:
    def test_env_override(self, monkeypatch, tmp_path):
        override = tmp_path / "custom" / "cache.db"
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(override))
        assert default_cache_path() == override

    def test_platform_default(self, monkeypatch):
        monkeypatch.delenv("WORSAGA_CACHE_PATH", raising=False)
        path = default_cache_path()
        assert path.name == "cache.db"
        assert "worsaga" in str(path).lower()


class TestReadLastSyncAt:
    SITE = "https://moodle.example.com"
    SCOPE = scope_key(SITE, 41)

    def test_missing_cache_returns_none_and_creates_nothing(self, tmp_path):
        path = tmp_path / "brand-new" / "cache.db"
        assert read_last_sync_at(self.SITE, path) is None
        assert not path.exists()
        assert not path.parent.exists()

    def test_reads_existing_value_per_site(self, tmp_path):
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.record_sync_run(self.SCOPE, 100, 200, {})
            store.record_sync_run(self.SCOPE, 300, 400, {})
        assert read_last_sync_at(self.SITE, path) == 400
        assert read_last_sync_at("https://other.example.com", path) is None

    def test_reads_the_named_accounts_value(self, tmp_path):
        """Two accounts on one Moodle keep two independent timestamps."""
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.record_sync_run(self.SCOPE, 100, 200, {})
            store.record_sync_run(scope_key(self.SITE, 77), 300, 400, {})
        assert read_last_sync_at(self.SITE, path, principal=41) == 200
        assert read_last_sync_at(self.SITE, path, principal=77) == 400
        # An account with nothing cached gets nothing, not the other's.
        assert read_last_sync_at(self.SITE, path, principal=99) is None
        # And with no identity at all, two candidates is not a guess.
        assert read_last_sync_at(self.SITE, path) is None

    def test_an_unmigrated_cache_is_read_under_its_old_key(self, tmp_path):
        """This reader is read-only, so it cannot migrate what it finds.

        Rows an older Worsaga wrote are still under the bare site key and
        have not been judged yet — pending, not quarantined — so the bare
        key is read directly until the migration has had its say.
        """
        import sqlite3

        from worsaga.cache import _SCHEMA

        path = tmp_path / "cache.db"
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.executescript(_SCHEMA)
            conn.execute(
                "INSERT INTO sync_runs (site, started_at, finished_at, summary)"
                " VALUES (?, ?, ?, ?)", (self.SITE, 100, 200, "{}"),
            )
        finally:
            conn.close()
        assert read_last_sync_at(self.SITE, path) == 200

    def test_read_only_never_modifies_the_file(self, tmp_path):
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.record_sync_run(self.SCOPE, 100, 200, {})
        before = path.read_bytes()
        read_last_sync_at(self.SITE, path)
        assert path.read_bytes() == before

    def test_a_categorys_own_time_is_read_the_same_way(self, tmp_path):
        path = tmp_path / "cache.db"
        assert read_category_synced_at(self.SITE, "files", path) is None
        assert not path.exists()
        with CacheStore(path) as store:
            store.set_category_state(self.SCOPE, "files", now=100)
            store.set_category_state(self.SCOPE, "grades", now=300)
        before = path.read_bytes()
        assert read_category_synced_at(self.SITE, "files", path) == 100
        assert read_category_synced_at(self.SITE, "grades", path) == 300
        assert read_category_synced_at(self.SITE, "forums", path) is None
        assert path.read_bytes() == before
        with CacheStore(path) as store:
            store.set_category_state(scope_key(self.SITE, 77), "files", now=500)
        assert read_category_synced_at(self.SITE, "files", path) is None
        assert read_category_synced_at(
            self.SITE, "files", path, principal=41,
        ) == 100
        assert read_category_synced_at(
            self.SITE, "files", path, principal=99,
        ) is None

    def test_an_account_with_a_stamp_and_no_run_is_still_an_account(
        self, tmp_path,
    ):
        """Two accounts, one of which has synced nothing yet.

        Counted by run history alone, account 77 does not exist and the
        cache holds one account — so 41's timestamp went to whoever asked.
        """
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.record_sync_run(self.SCOPE, 100, 200, {})
            assert store.bind_principal(scope_key(self.SITE, 77), 77)
        assert read_last_sync_at(self.SITE, path) is None
        assert read_last_sync_at(self.SITE, path, principal=41) == 200
        assert read_last_sync_at(self.SITE, path, principal=77) is None

    @pytest.mark.parametrize("table", ["items", "changes", "category_syncs"])
    def test_rows_in_any_table_make_an_account_a_candidate(
        self, tmp_path, table,
    ):
        other = scope_key(self.SITE, 77)
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.record_sync_run(self.SCOPE, 100, 200, {})
            if table == "items":
                store.upsert_item(other, "files", "k", "fp", {}, now=1)
            elif table == "changes":
                store.record_change(other, "files", "k", {"kind": "x"}, now=1)
            else:
                store.set_category_state(other, "files", now=1)
        assert read_last_sync_at(self.SITE, path) is None
        assert read_last_sync_at(self.SITE, path, principal=41) == 200

    def _unmigrated(self, path, runs, stamps=()):
        """A cache nothing has re-keyed yet: raw rows, no keying marker."""
        from worsaga.cache import _SCHEMA

        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.executescript(_SCHEMA)
            for key, finished_at in runs:
                conn.execute(
                    "INSERT INTO sync_runs (site, started_at, finished_at,"
                    " summary) VALUES (?, ?, ?, ?)",
                    (key, finished_at - 1, finished_at, "{}"),
                )
            for key, principal in stamps:
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?)",
                    (principal_meta_key(key), str(principal)),
                )
        finally:
            conn.close()

    def test_a_verified_account_reads_its_own_unmigrated_rows(self, tmp_path):
        """The migration would file these under account 41, so 41 reads them.

        Naming the account used to skip the legacy rows altogether: the
        scope it resolved to was not empty-handed, just empty.
        """
        path = tmp_path / "cache.db"
        self._unmigrated(path, [(self.SITE, 200)], [(self.SITE, 41)])
        assert read_last_sync_at(self.SITE, path, principal=41) == 200
        # Somebody else's stamp is not this account's history.
        assert read_last_sync_at(self.SITE, path, principal=77) is None
        assert read_last_sync_at(self.SITE, path) == 200

    def test_unstamped_unmigrated_rows_belong_to_no_named_account(
        self, tmp_path,
    ):
        """What the migration will quarantine, no verified account reads."""
        path = tmp_path / "cache.db"
        self._unmigrated(path, [(self.SITE, 200)])
        assert read_last_sync_at(self.SITE, path, principal=41) is None
        assert read_last_sync_at(self.SITE, path) == 200

    @pytest.mark.parametrize("stored", [
        "https://moodle.example.com/",
        "https://MOODLE.example.com",
        "https://moodle.example.com:443",
    ])
    @pytest.mark.parametrize("stamped", [True, False])
    def test_unmigrated_rows_are_matched_by_origin_not_by_spelling(
        self, tmp_path, stored, stamped,
    ):
        """An older Worsaga stored the site exactly as it was typed."""
        path = tmp_path / "cache.db"
        self._unmigrated(
            path, [(stored, 200)], [(stored, 41)] if stamped else [],
        )
        assert read_last_sync_at(self.SITE, path) == 200
        if stamped:
            assert read_last_sync_at(self.SITE, path, principal=41) == 200

    def test_a_second_account_beside_unmigrated_rows_is_two_accounts(
        self, tmp_path,
    ):
        """A deferred migration: 41's rows still waiting, 77 already synced.

        The waiting rows are not a scope yet, so the cache looked as if it
        held account 77 alone and an unattributed read took 77's answer.
        """
        path = tmp_path / "cache.db"
        self._unmigrated(
            path,
            [(self.SITE, 200), (scope_key(self.SITE, 77), 400)],
            [(self.SITE, 41), (scope_key(self.SITE, 77), 77)],
        )
        assert read_last_sync_at(self.SITE, path) is None
        assert read_last_sync_at(self.SITE, path, principal=41) == 200
        assert read_last_sync_at(self.SITE, path, principal=77) == 400

    def test_an_ambiguous_cache_does_not_fall_back_to_unstamped_rows(
        self, tmp_path,
    ):
        """Two accounts and some rows nobody owns is still two accounts.

        The fallback used to read the bare key whenever resolution came
        back empty — which it also does when the answer is "cannot tell".
        """
        path = tmp_path / "cache.db"
        self._unmigrated(
            path,
            [(self.SITE, 200), (scope_key(self.SITE, 41), 300),
             (scope_key(self.SITE, 77), 400)],
        )
        assert read_last_sync_at(self.SITE, path) is None

    def test_a_cache_from_a_newer_worsaga_without_today_s_tables(
        self, tmp_path,
    ):
        path = tmp_path / "cache.db"
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO meta VALUES ('schema_version', '99')")
        finally:
            conn.close()
        before = path.read_bytes()
        assert read_last_sync_at(self.SITE, path) is None
        assert path.read_bytes() == before

    def test_non_database_file_returns_none(self, tmp_path):
        path = tmp_path / "cache.db"
        path.write_text("not a database")
        assert read_last_sync_at(self.SITE, path) is None

    @pytest.mark.parametrize("name", [
        "cache#one.db",     # '#' truncates naive file: URIs
        "cache%20two.db",   # literal '%' must survive double-decoding
        "cache three.db",   # spaces
        "caché-ünïcode.db",
    ])
    def test_special_characters_in_path(self, tmp_path, name):
        path = tmp_path / name
        with CacheStore(path) as store:
            store.record_sync_run(self.SCOPE, 100, 200, {})
        before = sorted(p.name for p in tmp_path.iterdir())

        assert read_last_sync_at(self.SITE, path) == 200
        # Strictly read-only: no sibling database materialised out of a
        # mis-encoded URI (the '#' failure mode created one).
        assert sorted(p.name for p in tmp_path.iterdir()) == before


class TestSanitizePayload:
    def test_strips_banned_keys_recursively(self):
        payload = {
            "name": "ok",
            "token": "SECRET",
            "wstoken": "SECRET",
            "file_url": "https://moodle.example.com/pluginfile.php?token=SECRET",
            "nested": {
                "fileurl": "https://moodle.example.com/x?wstoken=SECRET",
                "keep": 1,
                "list": [{"token": "SECRET", "fine": True}],
            },
        }
        cleaned = sanitize_payload(payload)
        text = json.dumps(cleaned)
        assert "SECRET" not in text
        assert cleaned["name"] == "ok"
        assert cleaned["nested"]["keep"] == 1
        assert cleaned["nested"]["list"] == [{"fine": True}]

    def test_non_dict_values_pass_through(self):
        assert sanitize_payload([1, "a", None]) == [1, "a", None]
        assert sanitize_payload("text") == "text"

    def test_any_key_containing_token_is_dropped(self):
        cleaned = sanitize_payload({
            "access_token": "SECRET",
            "refreshToken": "SECRET",
            "sesskey": "SECRET",
            "kept": "ok",
        })
        assert cleaned == {"kept": "ok"}

    def test_token_values_inside_strings_are_redacted(self):
        cleaned = sanitize_payload({
            "url": "https://moodle.example/pluginfile.php?wstoken=SECRET_IN_VALUE&x=1",
            "note": "call with token=SECRET_IN_VALUE please",
            "oauth": "https://x.example/cb?access_token=SECRET_IN_VALUE",
        })
        text = json.dumps(cleaned)
        assert "SECRET_IN_VALUE" not in text
        # The marker is the shared one: storage and output must not
        # disagree about what a redacted value looks like.
        assert REDACTED in cleaned["url"]
        assert "&x=1" in cleaned["url"]

    def test_tuples_and_sets_are_walked(self):
        cleaned = sanitize_payload({
            "pair": ("keep", "url?token=SECRETVAL"),
            "bag": {"plain"},
        })
        assert cleaned["pair"] == ["keep", f"url?token={REDACTED}"]
        assert cleaned["bag"] == ["plain"]


class TestCacheStore:
    def _store(self, tmp_path) -> CacheStore:
        return CacheStore(tmp_path / "cache.db")

    def test_creates_parent_directory(self, tmp_path):
        path = tmp_path / "deep" / "dir" / "cache.db"
        with CacheStore(path):
            pass
        assert path.is_file()

    def test_a_rollback_that_fails_still_closes_the_file(self, tmp_path):
        """A ROLLBACK that raises (a disk gone away) used to leave the
        connection open, holding its write lock on the file."""
        store = self._store(tmp_path)
        store.begin_immediate()
        connection = store._conn

        class _RollbackFails:
            in_transaction = True

            def execute(self, sql, *args):
                if sql == "ROLLBACK":
                    raise sqlite3.OperationalError("disk I/O error")
                return connection.execute(sql, *args)

            def close(self):
                connection.close()

        store._conn = _RollbackFails()
        with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
            store.close()
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")
        # And another writer can have the file at once.
        other = sqlite3.connect(tmp_path / "cache.db", timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
        finally:
            other.close()

    def test_upsert_and_get_items_roundtrip(self, tmp_path):
        with self._store(tmp_path) as store:
            store.upsert_item(
                "https://site", "files", "k1", "fp1",
                {"file_name": "a.pdf", "file_size": 10}, now=100,
            )
            store.commit()
            items = store.get_items("https://site", "files")
        assert items["k1"]["fingerprint"] == "fp1"
        assert items["k1"]["payload"]["file_name"] == "a.pdf"

    def test_items_isolated_by_site_and_category(self, tmp_path):
        with self._store(tmp_path) as store:
            store.upsert_item("site-a", "files", "k", "fp", {}, now=1)
            store.upsert_item("site-b", "files", "k", "fp", {}, now=1)
            store.upsert_item("site-a", "grades", "k", "fp", {}, now=1)
            store.commit()
            assert len(store.get_items("site-a", "files")) == 1
            assert len(store.get_items("site-b", "files")) == 1
            assert len(store.get_items("site-a", "grades")) == 1
            assert store.get_items("site-c", "files") == {}

    def test_upsert_sanitizes_payload(self, tmp_path):
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.upsert_item(
                "site", "files", "k1", "fp",
                {"file_name": "a.pdf", "file_url": "https://x?token=SECRETVALUE",
                 "wstoken": "SECRETVALUE"},
                now=100,
            )
            store.record_change(
                "site", "files", "k1",
                {"kind": "new_file", "after": {"fileurl": "x?token=SECRETVALUE"}},
                now=100,
            )
            store.record_sync_run(
                "site", 100, 101, {"token": "SECRETVALUE", "ok": True},
            )
            store.commit()
        raw = Path(path).read_bytes()
        assert b"SECRETVALUE" not in raw
        assert b"file_url" not in raw
        assert b"fileurl" not in raw
        assert b"wstoken" not in raw

    def test_change_recording_and_filters(self, tmp_path):
        with self._store(tmp_path) as store:
            store.record_change(
                "site", "deadlines", "assignment:1",
                {"kind": "new_deadline", "title": "PS3"}, now=100,
            )
            store.record_change(
                "site", "grades", "101:9",
                {"kind": "grade_updated", "title": "PS2"}, now=200,
            )
            store.commit()

            all_changes = store.get_changes("site")
            assert [c["kind"] for c in all_changes] == [
                "grade_updated", "new_deadline",
            ]
            assert all_changes[0]["category"] == "grades"
            assert all_changes[0]["item_key"] == "101:9"

            assert [
                c["kind"] for c in store.get_changes("site", category="deadlines")
            ] == ["new_deadline"]
            assert [
                c["kind"] for c in store.get_changes("site", since_ts=150)
            ] == ["grade_updated"]
            assert store.get_changes("other-site") == []

    def _feed_with_withheld_rows_on_top(self, store):
        """Three permitted events, then five newer ones in another category."""
        for when, (category, kind) in enumerate([
            ("deadlines", "new_deadline"),
            ("files", "new_file"),
            ("grades", "grade_updated"),
        ], start=100):
            store.record_change(
                "site", category, f"{category}:1", {"kind": kind}, now=when,
            )
        for when in range(200, 205):
            store.record_change(
                "site", "forums", f"forum:{when}",
                {"kind": "new_forum_discussion"}, now=when,
            )
        store.commit()

    def test_a_category_set_is_applied_before_the_limit(self, tmp_path):
        """Withheld rows must not be able to use the page up.

        The five newest rows are in a category the caller may not see. A
        limit of two taken first and filtered afterwards returns nothing
        at all, though three permitted events are sitting right behind
        them.
        """
        permitted = ("deadlines", "files", "grades")
        with self._store(tmp_path) as store:
            self._feed_with_withheld_rows_on_top(store)

            # The unfiltered page really is nothing but the withheld rows.
            assert {
                c["category"] for c in store.get_changes("site", limit=2)
            } == {"forums"}

            page = store.get_changes("site", categories=permitted, limit=2)
            assert [c["kind"] for c in page] == ["grade_updated", "new_file"]

            everything = store.get_changes("site", categories=permitted)
            assert [c["category"] for c in everything] == [
                "grades", "files", "deadlines",
            ]

    def test_a_category_set_accepts_any_collection(self, tmp_path):
        with self._store(tmp_path) as store:
            self._feed_with_withheld_rows_on_top(store)
            assert [
                c["category"] for c in
                store.get_changes("site", categories=frozenset({"files"}))
            ] == ["files"]

    def test_an_empty_category_set_selects_nothing(self, tmp_path):
        """Empty means "may see nothing", which is not "no filter"."""
        with self._store(tmp_path) as store:
            self._feed_with_withheld_rows_on_top(store)
            assert store.get_changes("site", categories=()) == []
            assert len(store.get_changes("site", categories=None)) == 8

    def test_a_category_outside_the_set_is_not_selected_by_name(self, tmp_path):
        """Asking for one category narrows the set; it cannot widen it."""
        with self._store(tmp_path) as store:
            self._feed_with_withheld_rows_on_top(store)
            assert store.get_changes(
                "site", category="forums", categories=("deadlines", "grades"),
            ) == []
            assert [
                c["kind"] for c in store.get_changes(
                    "site", category="grades",
                    categories=("deadlines", "grades"),
                )
            ] == ["grade_updated"]

    def _feed_with_unreadable_rows_on_top(self, store):
        """Two events, then three newer rows with no event in them."""
        store.record_change(
            "site", "deadlines", "d:1", {"kind": "new_deadline"}, now=100,
        )
        store.record_change(
            "site", "grades", "g:1", {"kind": "grade_updated"}, now=101,
        )
        for when, detail in enumerate(
            ["{not json", "[1, 2]", "null"], start=200,
        ):
            store._conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("site", "grades", f"g:{when}", "grade_updated", detail, when),
            )
        store.commit()

    def test_a_row_that_holds_no_event_does_not_count_towards_the_limit(
        self, tmp_path,
    ):
        """The newest rows cannot be replayed; the events behind them can.

        Taking the page first and dropping what will not decode answers a
        request for the latest event with nothing, though two events are
        recorded.
        """
        with self._store(tmp_path) as store:
            self._feed_with_unreadable_rows_on_top(store)

            assert [
                c["kind"] for c in store.get_changes("site", limit=1)
            ] == ["grade_updated"]
            assert [
                c["kind"] for c in store.get_changes("site", limit=2)
            ] == ["grade_updated", "new_deadline"]
            # Asking for more than there is ends when the rows do.
            assert len(store.get_changes("site", limit=50)) == 2

    def test_the_limit_still_holds_once_unreadable_rows_are_skipped(
        self, tmp_path,
    ):
        with self._store(tmp_path) as store:
            self._feed_with_unreadable_rows_on_top(store)
            for when in range(300, 305):
                store.record_change(
                    "site", "files", f"f:{when}", {"kind": "new_file"}, now=when,
                )
            store.commit()

            page = store.get_changes("site", limit=6)
            assert [c["kind"] for c in page] == ["new_file"] * 5 + ["grade_updated"]

    def test_skipping_unreadable_rows_keeps_the_category_filter(self, tmp_path):
        """Reading on past a bad row must not read into another category."""
        with self._store(tmp_path) as store:
            self._feed_with_unreadable_rows_on_top(store)

            assert [
                c["kind"] for c in store.get_changes(
                    "site", categories=("deadlines",), limit=1,
                )
            ] == ["new_deadline"]
            assert store.get_changes(
                "site", categories=("files",), limit=1,
            ) == []
            assert [
                c["kind"] for c in store.get_changes(
                    "site", category="grades", since_ts=50, limit=1,
                )
            ] == ["grade_updated"]

    @pytest.mark.parametrize("column", ["detail", "item_key", "category"])
    def test_a_value_that_is_not_text_does_not_end_the_read(
        self, column, tmp_path,
    ):
        """SQLite decodes a TEXT value as it fetches the row.

        One that is not valid UTF-8 fails there, before anything here
        can decide to skip it, so the newest row being damaged used to
        cost every event behind it.
        """
        values = {
            "category": "'grades'", "item_key": "'g:9'",
            "detail": "'{\"kind\": \"grade_updated\"}'",
        }
        values[column] = "CAST(X'80' AS TEXT)"
        with self._store(tmp_path) as store:
            self._feed_with_unreadable_rows_on_top(store)
            store._conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES ('site', {category}, {item_key},"
                " 'grade_updated', {detail}, 900)".format(**values),
            )
            store.commit()

            assert [
                c["kind"] for c in store.get_changes("site", limit=1)
            ] == ["grade_updated"]
            page = store.get_changes("site", limit=50)
            assert [c["item_key"] for c in page] == ["g:1", "d:1"]
            assert [c["category"] for c in page] == ["grades", "deadlines"]

    #: A lone surrogate, as an ordinary write stores it (``json.dumps``
    #: writes it as an escape, which reads back as the character) and as
    #: UTF-8 bytes that encode one (which ``json.loads`` accepts in bytes).
    LONE_SURROGATE_DETAILS = {
        "written as an escape": "'{\"kind\": \"new_discussion\", \"title\": \"Q\\ud800\"}'",
        "encoded in the bytes": (
            "CAST(X'" + '{"kind": "new_discussion", "title": "Q'.encode().hex()
            + "EDA080" + '"}'.encode().hex() + "' AS TEXT)"
        ),
    }

    @pytest.mark.parametrize("stored", sorted(LONE_SURROGATE_DETAILS))
    def test_an_event_that_holds_a_lone_surrogate_is_not_replayed(
        self, stored, tmp_path,
    ):
        """It decodes, and then no UTF-8 encoder will take it, so the tool
        result it went into could not be sent: having used up the limit,
        it took the events behind it down with it."""
        with self._store(tmp_path) as store:
            self._feed_with_unreadable_rows_on_top(store)
            store._conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES ('site', 'forums', 'f:9',"
                f" 'new_discussion', {self.LONE_SURROGATE_DETAILS[stored]}, 900)",
            )
            store.commit()

            assert [
                c["kind"] for c in store.get_changes("site", limit=1)
            ] == ["grade_updated"]
            page = store.get_changes("site", limit=50)
            assert [c["item_key"] for c in page] == ["g:1", "d:1"]
            json.dumps(page, ensure_ascii=False).encode("utf-8")

    def test_a_lone_surrogate_recorded_by_a_sync_is_skipped_on_replay(
        self, tmp_path,
    ):
        """The way one gets there: a title the site sent with one in it."""
        with self._store(tmp_path) as store:
            store.record_change(
                "site", "deadlines", "d:1", {"kind": "new_deadline"}, now=100,
            )
            store.record_change(
                "site", "forums", "f:1",
                {"kind": "new_discussion", "title": "Question\ud800"}, now=200,
            )
            store.commit()

            assert [
                c["kind"] for c in store.get_changes("site", limit=1)
            ] == ["new_deadline"]

    def test_an_event_with_ordinary_text_beyond_ascii_is_replayed(self, tmp_path):
        """Strict is not narrow: what UTF-8 encodes comes back as it went in."""
        with self._store(tmp_path) as store:
            store.record_change(
                "site", "forums", "f:1",
                {"kind": "new_discussion", "title": "Zo\u00eb \u2014 \U0001f600"},
                now=200,
            )
            store.commit()

            [event] = store.get_changes("site", limit=1)
        assert event["title"] == "Zo\u00eb \u2014 \U0001f600"

    def test_embedded_token_value_never_reaches_disk(self, tmp_path):
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.upsert_item(
                "site", "files", "k1", "fp",
                {"url": "https://moodle.example/x?wstoken=SECRETVALUE"},
                now=100,
            )
        assert b"SECRETVALUE" not in Path(path).read_bytes()

    def test_category_state_roundtrip(self, tmp_path):
        with self._store(tmp_path) as store:
            assert store.get_category_state("site", "grades") is None
            store.set_category_state("site", "grades", now=100, coverage=[2, 1])
            state = store.get_category_state("site", "grades")
            assert state == {"last_synced_at": 100, "coverage": [1, 2]}
            store.set_category_state("site", "grades", now=200, coverage=None)
            state = store.get_category_state("site", "grades")
            assert state == {"last_synced_at": 200, "coverage": None}
            assert store.get_category_state("other", "grades") is None

    def test_symlinked_cache_path_is_refused(self, tmp_path):
        """SQLite would follow the link and write course data wherever it
        points; the store refuses to open it at all."""
        from worsaga.secureio import SecureWriteError

        real = tmp_path / "elsewhere.db"
        real.write_bytes(b"")
        link = tmp_path / "cache.db"
        try:
            link.symlink_to(real)
        except (OSError, NotImplementedError):
            pytest.skip("this environment cannot create symbolic links")
        with pytest.raises(SecureWriteError) as exc:
            CacheStore(link)
        assert "symbolic link" in str(exc.value)

    def test_cache_file_is_owner_only_on_posix(self, tmp_path):
        import os
        import stat

        if os.name == "nt":
            pytest.skip("POSIX permissions are not applicable on Windows")
        path = tmp_path / "cache.db"
        with CacheStore(path):
            pass
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == 0o600

    def test_last_sync_at(self, tmp_path):
        with self._store(tmp_path) as store:
            assert store.last_sync_at("site") is None
            store.record_sync_run("site", 100, 110, {})
            store.record_sync_run("site", 200, 210, {})
            store.commit()
            assert store.last_sync_at("site") == 210
            assert store.last_sync_at("other") is None


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _tables(path):
    conn = sqlite3.connect(path)
    try:
        return sorted(
            row[0] for row in
            conn.execute("SELECT name FROM sqlite_master").fetchall()
        )
    finally:
        conn.close()


def _newer_cache(path, *, with_tables):
    """A cache as a later Worsaga might leave it: a version this build lacks.

    ``with_tables`` keeps today's tables (a compatible newer format);
    without them the file holds the version marker and one table this
    build has never heard of, which is the shape a real format change
    would have.
    """
    from worsaga.cache import _SCHEMA

    conn = sqlite3.connect(path, isolation_level=None)
    try:
        if with_tables:
            conn.executescript(_SCHEMA)
        else:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("CREATE TABLE entries_v99 (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO meta VALUES ('schema_version', '99')")
    finally:
        conn.close()


class TestNewerCacheIsLeftAsItWasFound:
    """Declining a format has to happen before touching it.

    The schema script and the version marker used to run ahead of the
    check, so a cache written by a later Worsaga was given this build's
    tables and then declared off limits.
    """

    SCOPE = scope_key("https://moodle.example.com", 41)

    @pytest.mark.parametrize("with_tables", [True, False])
    def test_opening_it_changes_nothing(self, tmp_path, with_tables):
        path = tmp_path / "cache.db"
        _newer_cache(path, with_tables=with_tables)
        digest, tables = _digest(path), _tables(path)

        with CacheStore(path) as store:
            assert store.refuses_writes is not None
            assert "newer Worsaga" in store.refuses_writes

        assert _tables(path) == tables
        assert _digest(path) == digest

    def test_the_preflight_answers_without_opening_the_store(self, tmp_path):
        from worsaga.cache import stored_schema_version, write_refusal

        path = tmp_path / "cache.db"
        _newer_cache(path, with_tables=False)
        digest = _digest(path)

        assert stored_schema_version(path) == 99
        assert "WORSAGA_CACHE_PATH" in write_refusal(path)
        assert _digest(path) == digest
        assert sorted(p.name for p in tmp_path.iterdir()) == ["cache.db"]

    def test_the_preflight_creates_no_cache_that_is_not_there(self, tmp_path):
        from worsaga.cache import stored_schema_version, write_refusal

        path = tmp_path / "not-yet" / "cache.db"
        assert stored_schema_version(path) is None
        assert write_refusal(path) is None
        assert not path.parent.exists()

    def test_a_cache_this_build_wrote_refuses_nothing(self, tmp_path):
        from worsaga.cache import SCHEMA_VERSION, stored_schema_version
        from worsaga.cache import write_refusal

        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            assert store.refuses_writes is None
        assert stored_schema_version(path) == SCHEMA_VERSION
        assert write_refusal(path) is None

    @pytest.mark.parametrize("value", ["", "soon", "1.5", None])
    def test_an_unreadable_version_is_not_a_newer_one(self, tmp_path, value):
        """An old or hand-edited store must still be migrated and written."""
        from worsaga.cache import write_refusal

        path = tmp_path / "cache.db"
        with CacheStore(path):
            pass
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            if value is None:
                conn.execute("DELETE FROM meta WHERE key = 'schema_version'")
            else:
                conn.execute(
                    "UPDATE meta SET value = ? WHERE key = 'schema_version'",
                    (value,),
                )
        finally:
            conn.close()
        assert write_refusal(path) is None
        with CacheStore(path) as store:
            assert store.refuses_writes is None

    @pytest.mark.parametrize("with_tables", [True, False])
    def test_every_mutator_refuses(self, tmp_path, with_tables):
        from worsaga.cache import StoreRefusedError

        path = tmp_path / "cache.db"
        _newer_cache(path, with_tables=with_tables)
        digest = _digest(path)

        with CacheStore(path) as store:
            calls = [
                lambda: store.begin_immediate(),
                lambda: store.upsert_item(self.SCOPE, "files", "k", "fp", {}),
                lambda: store.record_change(
                    self.SCOPE, "files", "k", {"kind": "new_file"},
                ),
                lambda: store.set_category_state(self.SCOPE, "files"),
                lambda: store.record_sync_run(self.SCOPE, 1, 2, {}),
                lambda: store.purge_scope(self.SCOPE),
                lambda: store.scrub_keys(self.SCOPE),
            ]
            for call in calls:
                with pytest.raises(StoreRefusedError) as exc:
                    call()
                assert "newer Worsaga" in str(exc.value)
            # Binding answers "no" rather than raising, as it always has.
            assert store.bind_principal(self.SCOPE, 41) is False
            assert store._conn.in_transaction is False

        assert _digest(path) == digest

    def test_reads_stay_open_where_the_tables_exist(self, tmp_path):
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.bind_principal(self.SCOPE, 41)
            store.upsert_item(self.SCOPE, "files", "k", "fp", {"n": 1}, now=5)
            store.record_change(
                self.SCOPE, "files", "k", {"kind": "new_file"}, now=5,
            )
            store.record_sync_run(self.SCOPE, 1, 2, {})
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(
                "UPDATE meta SET value = '99' WHERE key = 'schema_version'",
            )
        finally:
            conn.close()

        with CacheStore(path) as store:
            assert store.refuses_writes is not None
            assert store.get_items(self.SCOPE, "files")["k"]["payload"] == {
                "n": 1,
            }
            assert [e["kind"] for e in store.get_changes(self.SCOPE)] == [
                "new_file",
            ]
            assert store.last_sync_at(self.SCOPE) == 2
            assert store.read_scope("https://moodle.example.com") == self.SCOPE

    def test_a_read_of_a_missing_table_is_a_refusal_not_a_database_error(
        self, tmp_path,
    ):
        from worsaga.cache import StoreRefusedError

        path = tmp_path / "cache.db"
        _newer_cache(path, with_tables=False)
        with CacheStore(path) as store:
            reads = [
                lambda: store.known_scopes(),
                lambda: store.read_scope("https://moodle.example.com"),
                lambda: store.scopes_for("https://moodle.example.com"),
                lambda: store.get_items(self.SCOPE, "files"),
                lambda: store.get_changes(self.SCOPE),
                lambda: store.get_category_state(self.SCOPE, "files"),
                lambda: store.last_sync_at(self.SCOPE),
                lambda: store.holds_site_data(self.SCOPE),
            ]
            for read in reads:
                with pytest.raises(StoreRefusedError) as exc:
                    read()
                assert "newer Worsaga" in str(exc.value)
                assert isinstance(exc.value.__cause__, sqlite3.OperationalError)

    def test_a_missing_table_in_an_ordinary_cache_is_still_a_real_fault(
        self, tmp_path,
    ):
        """Only a store that declared itself newer gets the kinder answer."""
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store._conn.execute("DROP TABLE changes")
            with pytest.raises(sqlite3.OperationalError):
                store.get_changes(self.SCOPE)


def _fail_the_first_marker_read(monkeypatch):
    """Make one read of the version marker fail, on whichever connection.

    The read is refused by SQLite itself, through an authorizer, so the
    code under test meets a real ``sqlite3.Error`` from a real statement
    and every statement after it works. That is the shape of a lock that
    clears a moment later, without the waiting.
    """
    real = sqlite3.connect
    spent = []

    def authorizer(action, table, column, database, source):
        if (
            action == sqlite3.SQLITE_READ and table == "meta"
            and column == "value" and not spent
        ):
            spent.append(True)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def connect(*args, **kwargs):
        conn = real(*args, **kwargs)
        conn.set_authorizer(authorizer)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    return spent


def _crash_inside_a_write(path, statement):
    """Leave *path* as a process killed inside a write transaction does.

    Enough is written to spill SQLite's page cache into the file, so the
    journal left behind is one the next opener has to roll back.
    """
    script = (
        "import os, sqlite3, sys\n"
        "conn = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
        "conn.execute('PRAGMA cache_size = 5')\n"
        "conn.execute('BEGIN IMMEDIATE')\n"
        "conn.execute('CREATE TABLE filler (x TEXT)')\n"
        "conn.executemany('INSERT INTO filler VALUES (?)',"
        " [('a' * 500,)] * 2000)\n"
        "conn.execute(sys.argv[2])\n"
        "os._exit(0)\n"
    )
    subprocess.run(
        [sys.executable, "-c", script, str(path), statement], check=True,
    )
    assert Path(f"{path}-journal").exists()


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class TestAMarkerThatCouldNotBeReadIsNotAnAnswer:
    """ "Could not look" used to be read as "nothing newer here".

    Every failure to read the version marker came back as "no version",
    which is what an uninitialised file answers, so a store a newer
    Worsaga had written was given this build's tables whenever the read
    happened to fail.
    """

    SCOPE = scope_key("https://moodle.example.com", 41)

    def test_a_failed_read_does_not_open_the_cache_for_writing(
        self, tmp_path, monkeypatch,
    ):
        from worsaga.cache import StoreRefusedError, StoreUnreadableError

        path = tmp_path / "cache.db"
        _newer_cache(path, with_tables=False)
        digest, tables = _digest(path), _tables(path)

        spent = _fail_the_first_marker_read(monkeypatch)
        with pytest.raises(StoreUnreadableError) as exc:
            CacheStore(path)
        monkeypatch.undo()

        assert spent, "the read was never attempted"
        assert isinstance(exc.value, StoreRefusedError)
        assert "could not be read" in str(exc.value)
        assert str(path) in str(exc.value)
        assert _tables(path) == tables
        assert _digest(path) == digest

    def test_the_preflight_refuses_instead_of_waving_the_run_through(
        self, tmp_path, monkeypatch,
    ):
        from worsaga.cache import write_refusal

        path = tmp_path / "cache.db"
        _newer_cache(path, with_tables=False)
        _fail_the_first_marker_read(monkeypatch)
        refusal = write_refusal(path)
        assert refusal is not None and "could not be read" in refusal
        # The failure was the one read; nothing is wrong with the file.
        assert "newer Worsaga" in write_refusal(path)

    def test_a_file_that_is_not_a_database_refuses(self, tmp_path):
        from worsaga.cache import StoreUnreadableError, write_refusal

        path = tmp_path / "cache.db"
        path.write_bytes(b"this is not a database, " * 64)
        before = path.read_bytes()

        assert "could not be read" in write_refusal(path)
        with pytest.raises(StoreUnreadableError):
            CacheStore(path)
        assert path.read_bytes() == before
        assert sorted(p.name for p in tmp_path.iterdir()) == ["cache.db"]

    def test_something_that_is_not_a_file_is_not_a_cache_that_is_not_there(
        self, tmp_path,
    ):
        from worsaga.cache import (
            StoreUnreadableError,
            stored_schema_version,
            write_refusal,
        )

        path = tmp_path / "cache.db"
        path.mkdir()
        with pytest.raises(StoreUnreadableError):
            stored_schema_version(path)
        assert "could not be read" in write_refusal(path)

    def test_a_path_that_cannot_be_inspected_refuses(
        self, tmp_path, monkeypatch,
    ):
        from worsaga.cache import write_refusal

        path = tmp_path / "cache.db"
        real = os.stat

        def _stat(target, *args, **kwargs):
            if Path(target) == path:
                raise PermissionError(13, "Permission denied", str(target))
            return real(target, *args, **kwargs)

        monkeypatch.setattr(os, "stat", _stat)
        refusal = write_refusal(path)
        assert refusal is not None and "Permission denied" in refusal

    def test_a_status_read_of_such_a_cache_still_just_says_unknown(
        self, tmp_path,
    ):
        path = tmp_path / "cache.db"
        path.mkdir()
        assert read_last_sync_at("https://moodle.example.com", path) is None

    @pytest.mark.parametrize("below", ["cache.db", "deeper/still/cache.db"])
    def test_a_path_that_runs_through_a_file_refuses(self, tmp_path, below):
        """A parent that is a file is not a folder nobody has made yet.

        The operating system reports the two alike, and read as "nothing
        there yet" a whole sync was fetched for a cache that could never
        be opened to take it.
        """
        from worsaga.cache import (
            StoreUnreadableError,
            stored_schema_version,
            write_refusal,
        )

        (tmp_path / "taken").write_text("a file, where a folder would go")
        path = tmp_path / "taken" / below
        with pytest.raises(StoreUnreadableError):
            stored_schema_version(path)
        refusal = write_refusal(path)
        assert refusal is not None and "not a folder" in refusal
        with pytest.raises(StoreUnreadableError):
            CacheStore(path)
        assert (tmp_path / "taken").read_text() == (
            "a file, where a folder would go"
        )
        assert read_last_sync_at("https://moodle.example.com", path) is None

    def test_the_reason_for_a_path_through_a_file_names_no_path(self, tmp_path):
        """The reason is passed on where a path may not go; the message has one."""
        from worsaga.cache import StoreUnreadableError, stored_schema_version

        (tmp_path / "taken").write_text("a file, where a folder would go")
        path = tmp_path / "taken" / "cache.db"

        with pytest.raises(StoreUnreadableError) as raised:
            stored_schema_version(path)

        assert "not a folder" in raised.value.reason
        assert "taken" not in raised.value.reason
        assert str(tmp_path) not in raised.value.reason
        assert str(path) in str(raised.value)

    @staticmethod
    def _destination_look_fails(monkeypatch, path, error):
        """Make the look at *path* itself fail, and nothing else."""
        real = os.lstat

        def _lstat(target, *args, **kwargs):
            if Path(target) == path:
                raise error
            return real(target, *args, **kwargs)

        monkeypatch.setattr(os, "lstat", _lstat)

    def test_a_path_through_a_file_is_unreadable_where_the_look_fails(
        self, tmp_path, monkeypatch,
    ):
        """What Linux and macOS do, wherever this runs.

        There the look at the destination fails with ``ENOTDIR`` before
        the marker is read, and the store was refused as an unsafe
        destination instead of one nobody can reach.
        """
        from worsaga.cache import StoreUnreadableError

        (tmp_path / "taken").write_text("a file, where a folder would go")
        path = tmp_path / "taken" / "cache.db"
        self._destination_look_fails(
            monkeypatch, path, NotADirectoryError(20, "Not a directory"),
        )
        with pytest.raises(StoreUnreadableError) as raised:
            CacheStore(path)
        assert "not a folder" in str(raised.value)
        assert raised.value.damaged is False
        assert (tmp_path / "taken").read_text() == (
            "a file, where a folder would go"
        )

    @pytest.mark.parametrize("error", [
        PermissionError(13, "Permission denied"),
        NotADirectoryError(20, "Not a directory"),
    ], ids=["denied", "nothing in the way"])
    def test_every_other_failed_look_is_still_refused(
        self, tmp_path, monkeypatch, error,
    ):
        """Only a path that really runs through a file is answered so."""
        from worsaga.secureio import SecureWriteError

        path = tmp_path / "cache.db"
        self._destination_look_fails(monkeypatch, path, error)
        with pytest.raises(SecureWriteError):
            CacheStore(path)
        assert not path.exists()

    @pytest.mark.parametrize("failure", [
        PermissionError(13, "Permission denied"),
        sqlite3.OperationalError("database is locked"),
        sqlite3.OperationalError("unable to open database file"),
        OSError(5, "Input/output error"),
    ], ids=lambda exc: str(exc))
    def test_a_file_nobody_could_reach_is_not_called_damaged(
        self, tmp_path, monkeypatch, failure,
    ):
        """Deleting the cache does nothing for a folder you cannot read.

        Every failure to read the marker used to end in the same advice:
        the file is damaged, delete it.
        """
        from worsaga import cache as cache_module
        from worsaga.cache import StoreUnreadableError, write_refusal

        path = tmp_path / "cache.db"
        with CacheStore(path):
            pass

        def _fails(target):
            raise failure

        monkeypatch.setattr(cache_module, "_open_read_only", _fails)
        refusal = write_refusal(path)
        assert "could not be read" in refusal
        assert "damaged" not in refusal and "delete it and" not in refusal
        assert "not the fix" in refusal
        with pytest.raises(StoreUnreadableError) as raised:
            CacheStore(path)
        assert raised.value.damaged is False
        assert "delete it and" not in str(raised.value)

    def test_a_path_through_a_file_is_not_called_damaged(self, tmp_path):
        from worsaga.cache import write_refusal

        (tmp_path / "taken").write_text("a file, where a folder would go")
        refusal = write_refusal(tmp_path / "taken" / "cache.db")
        assert "delete it and" not in refusal

    @pytest.mark.parametrize("contents", [
        b"this is not a database, " * 64,
    ])
    def test_a_file_that_is_not_a_database_is_the_one_to_delete(
        self, tmp_path, contents,
    ):
        from worsaga.cache import StoreUnreadableError, write_refusal

        path = tmp_path / "cache.db"
        path.write_bytes(contents)
        refusal = write_refusal(path)
        assert "delete it and run 'worsaga sync'" in refusal
        with pytest.raises(StoreUnreadableError) as raised:
            CacheStore(path)
        assert raised.value.damaged is True
        assert "delete it and run 'worsaga sync'" in str(raised.value)
        assert path.read_bytes() == contents

    def test_a_folder_nobody_has_made_yet_refuses_nothing(self, tmp_path):
        from worsaga.cache import stored_schema_version, write_refusal

        path = tmp_path / "not" / "made" / "yet" / "cache.db"
        assert stored_schema_version(path) is None
        assert write_refusal(path) is None
        with CacheStore(path) as store:
            assert store.refuses_writes is None
        assert path.exists()

    @pytest.mark.parametrize("spelling", ["Meta", "META", "mEtA"])
    def test_a_marker_table_spelled_in_another_case_is_still_read(
        self, tmp_path, spelling,
    ):
        """SQLite resolves names without regard to case; the look must too.

        Compared exactly, a newer store whose table is spelled ``Meta``
        read as a store with no marker at all, passed both checks, and
        was given this build's tables.
        """
        from worsaga.cache import stored_schema_version, write_refusal

        path = tmp_path / "cache.db"
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(
                f"CREATE TABLE {spelling}"
                " (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            conn.execute(
                f"INSERT INTO {spelling} VALUES ('schema_version', '99')"
            )
        finally:
            conn.close()
        before = _digest(path)

        assert stored_schema_version(path) == 99
        assert "newer Worsaga" in write_refusal(path)
        with CacheStore(path) as store:
            assert store.refuses_writes is not None
        assert _tables(path)[0] == spelling
        assert len(_tables(path)) <= 2  # the table and its index
        assert _digest(path) == before

    def test_a_file_that_will_not_open_is_a_cache_that_could_not_be_read(
        self, tmp_path, monkeypatch,
    ):
        """The open itself used to sit outside the guard and escape raw."""
        from worsaga.cache import StoreUnreadableError

        path = tmp_path / "cache.db"
        real = sqlite3.connect

        def _connect(target, *args, **kwargs):
            if not kwargs.get("uri"):
                raise sqlite3.OperationalError("unable to open database file")
            return real(target, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", _connect)
        with pytest.raises(StoreUnreadableError, match="unable to open"):
            CacheStore(path)

    def test_a_failed_recovery_does_not_keep_the_write_lock(
        self, tmp_path, monkeypatch,
    ):
        """Raised after the lock was taken, with nobody left to release it."""
        from worsaga import cache as cache_module

        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.record_sync_run(self.SCOPE, 1, 2, {})
        _crash_inside_a_write(path, "INSERT INTO filler VALUES ('last')")

        def _fails(target, *args, **kwargs):
            raise OSError("the permission step failed")

        monkeypatch.setattr(cache_module, "ensure_private_file", _fails)
        with pytest.raises(OSError, match="permission step") as failed:
            CacheStore(path)
        # While the failure is still being looked at, and so is every
        # frame that led to it.
        assert failed.value is not None
        other = sqlite3.connect(path, isolation_level=None, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
        finally:
            other.close()

    def test_only_a_journal_left_behind_is_answered_by_a_writable_open(self):
        """Not every read-only error, and not words in somebody's path."""
        from worsaga.cache import _needs_writable_open

        def _sqlite(code):
            exc = sqlite3.OperationalError(
                "attempt to write a readonly database",
            )
            if code is not None:
                exc.sqlite_errorcode = code
            return exc

        assert _needs_writable_open(_sqlite(8 | (3 << 8))) is True
        # The plain code, a moved file, a folder that cannot be written.
        for code in (8, 8 | (4 << 8), 8 | (6 << 8)):
            assert _needs_writable_open(_sqlite(code)) is False
        # An interpreter that does not say which: SQLite's own message.
        assert _needs_writable_open(_sqlite(None)) is True
        assert _needs_writable_open(PermissionError(
            13, "Permission denied", "/srv/readonly database/cache.db",
        )) is False
        assert _needs_writable_open(OSError("readonly database")) is False

    def test_a_file_swapped_in_after_the_first_look_is_not_written(
        self, tmp_path, monkeypatch,
    ):
        """The marker is read again under the lock that guards creation."""
        from worsaga import cache as cache_module

        path = tmp_path / "cache.db"
        real = cache_module.ensure_private_file

        def _swap(target, *args, **kwargs):
            # After the look that found nothing there, before the store's
            # own connection: another Worsaga creates the file first.
            _newer_cache(target, with_tables=False)
            return real(target, *args, **kwargs)

        monkeypatch.setattr(cache_module, "ensure_private_file", _swap)
        with CacheStore(path) as store:
            assert store.refuses_writes is not None
            with pytest.raises(sqlite3.OperationalError):
                store._conn.execute("CREATE TABLE intruder (x)")
        assert "items" not in _tables(path)
        assert "intruder" not in _tables(path)

    def test_a_file_swapped_in_after_tightening_keeps_its_permissions(
        self, tmp_path, monkeypatch,
    ):
        """Nothing after the locked look may touch a newer file's mode.

        (A file that appears *before* the permission step is tightened to
        owner-only with every other file at this path, which is the one
        change a newer store can see; see the test above.)
        """
        from worsaga import cache as cache_module

        path = tmp_path / "cache.db"
        real = sqlite3.connect
        swapped = []
        tightened = []
        tighten = cache_module.ensure_private_file

        def _connect(target, *args, **kwargs):
            if not kwargs.get("uri") and not swapped:
                swapped.append(True)
                os.remove(target)
                _newer_cache(target, with_tables=False)
                os.chmod(target, 0o644)
            return real(target, *args, **kwargs)

        def _tighten(target, *args, **kwargs):
            # Where the modes mean nothing (Windows) the call is still
            # the thing that must not happen, so the call is what counts.
            tightened.append(bool(swapped))
            return tighten(target, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", _connect)
        monkeypatch.setattr(cache_module, "ensure_private_file", _tighten)
        mode = None
        try:
            with CacheStore(path) as store:
                mode = _mode(path)
                assert store.refuses_writes is not None
        finally:
            monkeypatch.undo()
        assert swapped
        # Once before the swap, for the file this build was creating, and
        # never again for the one that took its place.
        assert tightened == [False]
        assert _mode(path) == mode
        if os.name != "nt":
            assert mode == 0o644
        assert "items" not in _tables(path)

    def test_a_crashed_write_does_not_lock_the_cache_out_for_good(
        self, tmp_path,
    ):
        """One failure a read-only look cannot get past, and a writer can.

        Refusing here would be refusing for ever: nothing but a writable
        open rolls the journal back, and every open starts with the look.
        """
        from worsaga.cache import (
            StoreUnreadableError,
            stored_schema_version,
            write_refusal,
        )

        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.record_sync_run(self.SCOPE, 1, 2, {})
        _crash_inside_a_write(
            path, "UPDATE meta SET value = '99' WHERE key = 'schema_version'",
        )
        with pytest.raises(StoreUnreadableError) as exc:
            stored_schema_version(path)
        assert exc.value.needs_writable_open

        assert write_refusal(path) is None
        with CacheStore(path) as store:
            assert store.refuses_writes is None
            assert store.last_sync_at(self.SCOPE) == 2
        assert "filler" not in _tables(path)
        assert not Path(f"{path}-journal").exists()
        assert write_refusal(path) is None

    def test_a_newer_cache_that_crashed_is_recovered_and_still_refused(
        self, tmp_path,
    ):
        path = tmp_path / "cache.db"
        _newer_cache(path, with_tables=False)
        tables = _tables(path)
        _crash_inside_a_write(
            path, "UPDATE meta SET value = '1' WHERE key = 'schema_version'",
        )

        with CacheStore(path) as store:
            assert store.refuses_writes is not None
            assert "newer Worsaga" in store.refuses_writes
        assert _tables(path) == tables

    def test_a_locked_cache_is_not_blamed_on_its_format(
        self, tmp_path, monkeypatch,
    ):
        """Only a missing table is a statement about a newer format."""
        from worsaga import cache as cache_module
        from worsaga.cache import StoreRefusedError

        path = tmp_path / "cache.db"
        _newer_cache(path, with_tables=True)
        monkeypatch.setattr(cache_module, "_BUSY_TIMEOUT_MS", 0)
        with CacheStore(path) as store:
            holder = sqlite3.connect(path, isolation_level=None, timeout=0)
            try:
                holder.execute("BEGIN EXCLUSIVE")
                with pytest.raises(sqlite3.OperationalError) as exc:
                    store.get_items(self.SCOPE, "files")
            finally:
                holder.close()
            assert not isinstance(exc.value, StoreRefusedError)
            assert "locked" in str(exc.value)
            # And the read works again once the other process is done.
            assert store.get_items(self.SCOPE, "files") == {}


class TestANewerCacheIsNotTouchedBeforeItIsRead:
    """The file was re-permissioned and opened for writing, then checked."""

    def test_its_permissions_are_left_as_they_were(self, tmp_path):
        path = tmp_path / "cache.db"
        _newer_cache(path, with_tables=True)
        os.chmod(path, stat.S_IREAD)
        mode = _mode(path)
        try:
            with CacheStore(path) as store:
                assert store.refuses_writes is not None
                assert store.known_scopes() == set()
            assert _mode(path) == mode
        finally:
            os.chmod(path, stat.S_IREAD | stat.S_IWRITE)

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
    @pytest.mark.parametrize("mode", [0o644, 0o640, 0o400])
    def test_every_permission_bit_survives(self, tmp_path, mode):
        path = tmp_path / "cache.db"
        _newer_cache(path, with_tables=False)
        os.chmod(path, mode)
        directory = _mode(tmp_path)
        with CacheStore(path) as store:
            assert store.refuses_writes is not None
        assert _mode(path) == mode
        assert _mode(tmp_path) == directory

    @pytest.mark.parametrize("with_tables", [True, False])
    def test_nothing_appears_beside_it(self, tmp_path, with_tables):
        path = tmp_path / "cache.db"
        _newer_cache(path, with_tables=with_tables)
        with CacheStore(path) as store:
            assert store.bind_principal(scope_key("https://m.invalid", 4), 4) is False
            assert sorted(p.name for p in tmp_path.iterdir()) == ["cache.db"]
        assert sorted(p.name for p in tmp_path.iterdir()) == ["cache.db"]

    def test_it_is_held_on_a_connection_that_cannot_write(self, tmp_path):
        path = tmp_path / "cache.db"
        _newer_cache(path, with_tables=True)
        digest = _digest(path)
        with CacheStore(path) as store:
            with pytest.raises(sqlite3.OperationalError) as exc:
                store._conn.execute("INSERT INTO meta VALUES ('k', 'v')")
            assert "readonly" in str(exc.value)
        assert _digest(path) == digest

    def test_an_ordinary_cache_is_still_tightened_and_writable(self, tmp_path):
        path = tmp_path / "cache.db"
        with CacheStore(path):
            pass
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE | stat.S_IRGRP | stat.S_IROTH)
        with CacheStore(path) as store:
            assert store.refuses_writes is None
            store.record_sync_run("scope", 1, 2, {})
        if os.name != "nt":
            assert _mode(path) == 0o600


class TestOpeningACurrentCacheWritesNothing:
    def test_a_second_open_changes_nothing_on_disk(self, tmp_path):
        """Pinned: a status read opens the cache, and must not be a write."""
        path = tmp_path / "cache.db"
        scope = scope_key("https://moodle.example.com", 41)
        with CacheStore(path) as store:
            store.bind_principal(scope, 41)
            store.upsert_item(scope, "files", "k", "fp", {"n": 1}, now=5)
            store.record_sync_run(scope, 1, 2, {})
        digest = _digest(path)
        for _ in range(3):
            with CacheStore(path) as store:
                assert store.last_sync_at(scope) == 2
            assert _digest(path) == digest


class TestTheReadOnlyLookFindsTheFile:
    # Pure paths, so that every platform checks the Windows and POSIX
    # spellings. Python 3.14 deprecates as_uri() on a pure path; the
    # stores only ever pass a resolved, concrete one.
    @pytest.mark.filterwarnings(
        "ignore:.*as_uri.*:DeprecationWarning",
    )
    @pytest.mark.parametrize("path, uri", [
        (PureWindowsPath(r"\\server\share\dir\cache.db"),
         "file:////server/share/dir/cache.db?mode=ro"),
        (PureWindowsPath(r"C:\data\cache.db"),
         "file:///C:/data/cache.db?mode=ro"),
        (PurePosixPath("/var/data/cache#1 a.db"),
         "file:///var/data/cache%231%20a.db?mode=ro"),
    ])
    def test_the_uri_sqlite_is_given(self, path, uri):
        """A UNC server went into the authority, which SQLite refuses."""
        from worsaga.cache import _read_only_uri

        assert _read_only_uri(path) == uri

    @pytest.mark.skipif(os.name != "nt", reason="UNC paths are a Windows thing")
    def test_a_real_unc_path_is_read(self, tmp_path):
        from worsaga.cache import stored_schema_version, write_refusal

        path = tmp_path / "cache.db"
        _newer_cache(path, with_tables=False)
        local = path.resolve()
        unc = Path(f"\\\\127.0.0.1\\{local.drive[0]}$" + str(local)[2:])
        try:
            reachable = unc.is_file()
        except OSError:
            reachable = False
        if not reachable:
            pytest.skip("this machine does not expose an administrative share")
        assert stored_schema_version(unc) == 99
        assert "newer Worsaga" in write_refusal(unc)


class TestRowKeysAreSanitized:
    """A key is built from server-chosen text, exactly as a payload is."""

    SCOPE = scope_key("https://moodle.example.com", 41)
    TOKEN_KEY = (
        f"201:10:{CREDENTIAL}.pdf:/|/webservice/pluginfile.php/10/"
        f"{CREDENTIAL}.pdf"
    )

    @pytest.mark.parametrize("key", [
        "assignment:1",
        "quiz:Week 3 quiz",
        "201:9",
        "201:Problem Set 1",
        "6:301",
        "201:10:week1.pdf:/|/webservice/pluginfile.php/10/week1.pdf",
        "201:10:notes (final).pdf:/sub dir/|/pluginfile.php/10/a%20b.pdf"
        "?forcedownload=1",
        "201:12::/mod/url/view.php?id=12",
        "201:13:caf\u00e9 \u2014 r\u00e9sum\u00e9.pdf:/",
        # A percent sign is a character in a file name, not an invitation
        # to rewrite it: reading deeper is for finding, never for editing.
        "201:10:100%25.pdf:/|/pluginfile.php/10/100%2525.pdf",
        "201:10:50% off.pdf:/|/pluginfile.php/10/50%25%20off.pdf",
        # Hex, but not the shape of a token: too short, too long, mixed.
        "201:10:" + "ab12" * 7 + ".pdf:/",
        "201:10:" + "ab12" * 16 + ".pdf:/",
        "201:10:" + "AB12" * 8 + ".pdf:/",
        "",
    ])
    def test_an_ordinary_key_comes_out_byte_identical(self, key):
        """Or every item in an existing cache would be reported as new."""
        from worsaga.cache import sanitize_key

        remember_secret(CREDENTIAL)
        assert sanitize_key(key) == key

    def test_a_token_in_a_key_never_reaches_disk_or_the_replay(self, tmp_path):
        remember_secret(CREDENTIAL)
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.upsert_item(
                self.SCOPE, "files", self.TOKEN_KEY, "fp",
                {"file_name": "notes"}, now=100,
            )
            store.record_change(
                self.SCOPE, "files", self.TOKEN_KEY,
                {"kind": "new_file", "title": "notes"}, now=100,
            )
            items = store.get_items(self.SCOPE, "files")
            events = store.get_changes(self.SCOPE)

        assert CREDENTIAL.encode() not in path.read_bytes()
        assert CREDENTIAL not in json.dumps([sorted(items), events])
        # Scrubbed, not dropped: the row is still there under one key.
        assert len(items) == 1 and len(events) == 1
        assert events[0]["item_key"] == next(iter(items))

    def test_a_credential_parameter_is_scrubbed_with_no_token_registered(
        self, tmp_path,
    ):
        key = "201:12::/mod/url/view.php?id=12&sesskey=SESSIONSECRET"
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.upsert_item(self.SCOPE, "files", key, "fp", {}, now=100)
            (stored,) = store.get_items(self.SCOPE, "files")
        assert b"SESSIONSECRET" not in path.read_bytes()
        assert stored.startswith("201:12:")
        assert stored.endswith(
            f"~:/mod/url/view.php?id=12&sesskey={REDACTED}"
        )

    def test_the_same_item_keeps_one_row_across_writes(self, tmp_path):
        """Sanitizing is stable, so a second write updates the first."""
        remember_secret(CREDENTIAL)
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            for stamp in (100, 200):
                store.upsert_item(
                    self.SCOPE, "files", self.TOKEN_KEY, "fp", {}, now=stamp,
                )
            assert len(store.get_items(self.SCOPE, "files")) == 1

    def _stored_raw(self, path):
        """Rows as an earlier Worsaga left them: the key exactly as built."""
        with CacheStore(path) as store:
            store.bind_principal(self.SCOPE, 41)
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO items (site, category, item_key, fingerprint,"
                " payload, first_seen_at, last_seen_at, updated_at)"
                " VALUES (?, 'files', ?, 'old-fp', '{\"n\": 1}', 50, 50, 50)",
                (self.SCOPE, self.TOKEN_KEY),
            )
            conn.execute(
                "INSERT INTO items (site, category, item_key, fingerprint,"
                " payload, first_seen_at, last_seen_at, updated_at)"
                " VALUES (?, 'files', 'plain', 'plain-fp', '{}', 50, 50, 50)",
                (self.SCOPE,),
            )
            conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES (?, 'files', ?, 'new_file',"
                " '{\"kind\": \"new_file\"}', 50)",
                (self.SCOPE, self.TOKEN_KEY),
            )
        finally:
            conn.close()
        assert CREDENTIAL.encode() in path.read_bytes()

    def test_the_replay_scrubs_a_key_stored_before_keys_were_scrubbed(
        self, tmp_path,
    ):
        remember_secret(CREDENTIAL)
        path = tmp_path / "cache.db"
        self._stored_raw(path)
        with CacheStore(path) as store:
            events = store.get_changes(self.SCOPE)
        assert len(events) == 1
        assert CREDENTIAL not in json.dumps(events)

    def test_stored_rows_move_to_the_key_they_would_be_written_under(
        self, tmp_path,
    ):
        from worsaga.cache import sanitize_key

        remember_secret(CREDENTIAL)
        path = tmp_path / "cache.db"
        self._stored_raw(path)

        with CacheStore(path) as store:
            assert store.scrub_keys(self.SCOPE) == 1
            items = store.get_items(self.SCOPE, "files")
            # Idempotent: there is nothing left for a second pass.
            assert store.scrub_keys(self.SCOPE) == 0

        clean = sanitize_key(self.TOKEN_KEY)
        assert set(items) == {clean, "plain"}
        # The same row, not a new one: its history came with it.
        assert items[clean]["fingerprint"] == "old-fp"
        assert items["plain"]["fingerprint"] == "plain-fp"
        assert CREDENTIAL.encode() not in path.read_bytes()

    def test_the_row_already_under_the_clean_key_wins(self, tmp_path):
        from worsaga.cache import sanitize_key

        remember_secret(CREDENTIAL)
        path = tmp_path / "cache.db"
        self._stored_raw(path)
        clean = sanitize_key(self.TOKEN_KEY)
        with CacheStore(path) as store:
            store.upsert_item(self.SCOPE, "files", clean, "new-fp", {}, now=90)
            assert store.scrub_keys(self.SCOPE) == 1
            items = store.get_items(self.SCOPE, "files")
        assert items[clean]["fingerprint"] == "new-fp"
        assert set(items) == {clean, "plain"}

    LINK = "55:https://moodle.example.com/pluginfile.php/9/mod_resource/content/{}/{}"

    def test_the_row_seen_last_wins_whichever_key_it_is_under(self, tmp_path):
        # An older installation synced after this one had, and filed the
        # file by its revision again: the row under today's key is stale.
        with CacheStore(tmp_path / "cache.db") as store:
            for revision, fingerprint, now in (
                (1, "oldest", 1), ("-", "older", 2), (2, "newest", 3),
            ):
                store.upsert_item(
                    self.SCOPE, "files", self.LINK.format(revision, "a.pdf"),
                    fingerprint, {}, now=now,
                )
            assert store.scrub_keys(self.SCOPE) == 2
            items = store.get_items(self.SCOPE, "files")
        assert {key: row["fingerprint"] for key, row in items.items()} == {
            self.LINK.format("-", "a.pdf"): "newest",
        }

    @pytest.mark.parametrize(
        "name", ["lexer_token=int.pdf", "0123456789abcdef" * 2 + ".pdf"],
    )
    def test_a_key_that_needs_a_digest_moves_to_the_one_built_today(self, name):
        from worsaga.cache import (
            current_file_key,
            sanitize_key,
            without_link_revision,
        )

        stored = self.LINK.format(7, name)
        built = sanitize_key(without_link_revision(stored))
        assert built != without_link_revision(stored)
        assert current_file_key(stored) == built
        assert current_file_key(built) == built

    def test_a_full_change_history_is_moved_in_one_pass(self, tmp_path):
        with CacheStore(tmp_path / "cache.db") as store:
            store._conn.executemany(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES (?, 'files', ?, 'new_file', '{}', 1)",
                [
                    (self.SCOPE, self.LINK.format(3, f"{n % 1500}.pdf"))
                    for n in range(3000)
                ],
            )
            statements = []
            store._conn.set_trace_callback(statements.append)
            assert store.scrub_keys(self.SCOPE) == 1500
            store._conn.set_trace_callback(None)
            by_key = [s for s in statements if s.startswith("UPDATE changes")]
            assert all("rowid = " in s for s in by_key) and len(by_key) == 3000
            keys = {row[0] for row in store._conn.execute(
                "SELECT item_key FROM changes",
            )}
        assert self.LINK.format("-", "7.pdf") in keys and len(keys) == 1500

    def test_a_key_sqlite_cannot_bind_is_made_storable(self, tmp_path):
        """A lone surrogate, which JSON decodes and SQLite refuses."""
        from worsaga.cache import sanitize_key

        key = json.loads('"201:10:odd\\ud800name.pdf:/"')
        assert sanitize_key(key) == sanitize_key(sanitize_key(key))
        with CacheStore(tmp_path / "cache.db") as store:
            store.upsert_item(self.SCOPE, "files", key, "fp", {}, now=1)
            store.upsert_item(self.SCOPE, "files", key, "fp", {}, now=2)
            assert len(store.get_items(self.SCOPE, "files")) == 1


def _percent_encoded(text, times=1):
    """Return *text* with every character escaped, *times* deep."""
    for _ in range(times):
        text = "".join(f"%{byte:02X}" for byte in text.encode())
    return text


def _escaped_deep(passes):
    """Return text that takes *passes* decodings to stop changing."""
    return "%" + "25" * (passes - 1) + "41"


#: Keys of every kind the cleaning treats differently: ones it leaves
#: alone, ones it tags, ones it withholds, ones that start with ids of
#: their own, and ones whose leading digits are not ids at all.
_KEYS_OF_EVERY_KIND = [
    "", "~", ":", "notes.pdf", "100%25.pdf:/", "week 1/notes.pdf",
    "10:notes.pdf:/", "201:10:notes.pdf:/|/pluginfile.php/10/a.pdf",
    "token=", "lexer_token=int.pdf", "10:lexer_token=int.pdf:/week1/",
    "201:10:a.pdf:/|/x?wstoken%3Dabc%26next=1",
    "12::/mod/url/view.php?id=12&sesskey=SESSIONSECRET",
    f"{CREDENTIAL}.txt:/files/{CREDENTIAL}.txt",
    f"7:{CREDENTIAL}.txt",
    _percent_encoded(CREDENTIAL) + ".pdf:/",
    "10:" + _percent_encoded(CREDENTIAL, 3) + ".pdf:/sub/",
    _escaped_deep(12) + ".pdf",
    "odd\ud800name.pdf", "5:odd\ud800name.pdf",
    "a" * 32 + "_token=x.pdf:/0",
    "10:" + "ab12" * 8 + "_sesskey=abc123.pdf:/|x",
    "a" * 32 + "_" + "b" * 32 + "_token=x.pdf",
    # Digits that are not an id: too long, or not followed by a colon.
    "12345678" * 4 + ":notes.pdf",
    "9" * 21 + ":token=a.pdf",
    "2024 notes.pdf", "007", "3:",
    # A key that is already the result of cleaning one.
    "0a1b2c3d4e5f6071~" + REDACTED, "10:0a1b2c3d4e5f6071~token=" + REDACTED,
]

#: Zero, small ids, the largest 64-bit id, and the longest run of digits
#: that is still an id.
_IDS_TO_PUT_IN_FRONT = [0, 7, 101, 2**63 - 1, int("9" * 20)]


class TestIdsInFrontOfAKeyStayOutsideTheTag:
    """A key is built in stages, and has to be one key at every stage.

    A file's own key is built where the file is discovered; the stores
    put a course id in front of it. With the tag a digest of the whole
    key, cleaning before the id went on and cleaning after gave two
    different tags for one item, and the store took them for two.
    """

    @pytest.mark.parametrize("n", _IDS_TO_PUT_IN_FRONT)
    @pytest.mark.parametrize("key", _KEYS_OF_EVERY_KIND, ids=ascii)
    def test_an_id_goes_in_front_the_same_before_cleaning_or_after(
        self, key, n,
    ):
        from worsaga.cache import sanitize_key

        remember_secret(CREDENTIAL)
        assert sanitize_key(f"{n}:{key}") == f"{n}:" + sanitize_key(key)
        # And so a key cleaned where it was built, then given its id and
        # cleaned again where it is stored, is the key cleaned once.
        assert sanitize_key(f"{n}:" + sanitize_key(key)) == sanitize_key(
            f"{n}:{key}",
        )

    @pytest.mark.parametrize("key", _KEYS_OF_EVERY_KIND, ids=ascii)
    def test_cleaning_twice_changes_nothing_more(self, key):
        from worsaga.cache import sanitize_key

        remember_secret(CREDENTIAL)
        for built in (key, f"7:{key}", f"201:10:{key}"):
            once = sanitize_key(built)
            assert sanitize_key(once) == once
            assert CREDENTIAL not in once

    def test_a_key_cleaned_before_its_id_went_on_is_the_same_row(
        self, tmp_path,
    ):
        """What the property is for: the store sees one item, not two."""
        from worsaga.cache import sanitize_key

        scope = scope_key("https://moodle.example.com", 41)
        built = "10:lexer_token=int.pdf:/week1/"
        early = f"201:{sanitize_key(built)}"
        late = f"201:{built}"
        assert early != late
        with CacheStore(tmp_path / "cache.db") as store:
            store.upsert_item(scope, "files", early, "one", {}, now=1)
            store.upsert_item(scope, "files", late, "two", {}, now=2)
            items = store.get_items(scope, "files")
            assert store.scrub_keys(scope) == 0
        assert list(items) == [sanitize_key(late)]
        assert items[sanitize_key(late)]["fingerprint"] == "two"

    def test_two_ids_in_front_are_one_id_twice(self):
        from worsaga.cache import sanitize_key

        key = "lexer_token=int.pdf:/week1/"
        inner = sanitize_key(f"10:{key}")
        assert inner == "10:" + sanitize_key(key)
        assert sanitize_key(f"201:10:{key}") == "201:" + inner

    def test_the_same_file_under_two_courses_is_still_two_keys(self):
        """The tag is of what follows the ids; the ids are still the key."""
        from worsaga.cache import sanitize_key

        first = sanitize_key("201:10:lexer_token=int.pdf")
        second = sanitize_key("202:10:lexer_token=int.pdf")
        assert first != second
        assert first[len("201:"):] == second[len("202:"):]

    def test_a_run_of_thirty_two_digits_is_never_an_id(self):
        """All digits is a valid token shape, and too long for an id."""
        from worsaga.cache import _KEY_TAG_SEPARATOR, sanitize_key

        run = "12345678" * 4
        alone = sanitize_key(f"{run}:notes.pdf")
        assert run not in alone
        tag, _, shown = alone.partition(_KEY_TAG_SEPARATOR)
        assert len(tag) == 16 and shown == f"{REDACTED}:notes.pdf"

        behind = sanitize_key(f"7:{run}:notes.pdf")
        assert run not in behind
        assert behind == "7:" + alone

    @pytest.mark.parametrize("digits, is_an_id", [(20, True), (21, False)])
    def test_an_id_is_at_most_twenty_digits(self, digits, is_an_id):
        from worsaga.cache import sanitize_key

        key = "9" * digits + ":lexer_token=int.pdf"
        cleaned = sanitize_key(key)
        assert cleaned.startswith("9" * digits + ":") is is_an_id
        assert cleaned.endswith(f"lexer_token={REDACTED}")

    def test_an_id_that_is_a_registered_secret_is_not_set_aside(self):
        from worsaga.cache import sanitize_key

        secret = "4455667788"
        assert remember_secret(secret)
        cleaned = sanitize_key(f"{secret}:10:notes.pdf")
        assert secret not in cleaned
        assert sanitize_key(cleaned) == cleaned
        # An id in front of it that is nobody's secret still stands.
        behind = sanitize_key(f"7:{secret}:notes.pdf")
        assert secret not in behind
        assert behind == "7:" + sanitize_key(f"{secret}:notes.pdf")

    @pytest.mark.parametrize("key", [
        "201:10:hunter2x.pdf",
        "201:10:%68unter2x.pdf",
        "201:10:hunter2x_token=abc.pdf",
        "201:10:%68unter2x_token=abc.pdf",
    ], ids=[
        "as written", "partly escaped", "beside a parameter",
        "partly escaped beside a parameter",
    ])
    def test_a_secret_that_runs_across_the_join_is_not_left_in_two_halves(
        self, key,
    ):
        """Half in the ids and half behind the tag is still all of it."""
        from urllib.parse import unquote

        from worsaga.cache import sanitize_key

        assert remember_secret("10:hunter2x")
        cleaned = sanitize_key(key)
        assert "hunter2x" not in unquote(cleaned)
        # The id the secret did not reach is still set aside.
        assert cleaned.startswith("201:")
        assert not cleaned.startswith("201:10:")
        assert sanitize_key(cleaned) == cleaned

    def test_ids_are_given_up_if_the_whole_would_still_change(
        self, monkeypatch,
    ):
        """What comes back is read once more as a whole, not trusted.

        The next call will read it that way, so a result that reading
        would change is not a result. The rules here are stood in for by
        one that objects to a key starting with a particular id and to
        nothing else, which no part of the key shows on its own.
        """
        from worsaga import cache as cache_module
        from worsaga.cache import _KEY_TAG_SEPARATOR, sanitize_key

        monkeypatch.setattr(
            cache_module, "_key_text",
            lambda text: "!" + text if text.startswith("201:") else text,
        )
        cleaned = sanitize_key("201:10:notes.pdf")
        tag, _, shown = cleaned.partition(_KEY_TAG_SEPARATOR)
        assert len(tag) == 16 and shown == "!201:10:notes.pdf"
        assert sanitize_key("202:10:notes.pdf") == "202:10:notes.pdf"


class TestAKeyThatChangedKeepsItsIdentity:
    """Redacted words are many-to-one; a key has to tell two rows apart.

    The words alone used to be the key, so two files whose names differed
    only in what was redacted became one row: one overwrote the other,
    and the survivor was reported as changed on every sync after.
    """

    SCOPE = scope_key("https://moodle.example.com", 41)
    FOLDER_FILES = (
        "201:10:lexer_token=int.pdf:/week1/|/pluginfile.php/10/a.pdf",
        "201:10:lexer_token=str.pptx:/week2/|/pluginfile.php/10/b.pptx",
    )

    def test_two_ordinary_files_stay_two_rows(self, tmp_path):
        """No secret anywhere: the names only look like a parameter."""
        from worsaga.cache import sanitize_key

        first, second = (sanitize_key(key) for key in self.FOLDER_FILES)
        assert first != second
        with CacheStore(tmp_path / "cache.db") as store:
            for key, mark in zip(self.FOLDER_FILES, ("one", "two")):
                store.upsert_item(self.SCOPE, "files", key, mark, {}, now=1)
            items = store.get_items(self.SCOPE, "files")
        assert set(items) == {first, second}
        assert items[first]["fingerprint"] == "one"
        assert items[second]["fingerprint"] == "two"

    def test_two_keys_that_differ_only_in_a_secret_stay_two(self):
        from worsaga.cache import sanitize_key

        other = "4b3a2f1e" * 4
        remember_secret(CREDENTIAL)
        remember_secret(other)
        first = sanitize_key(f"201:10:{CREDENTIAL}.pdf:/")
        second = sanitize_key(f"201:10:{other}.pdf:/")
        assert first != second
        assert first.split("~", 1)[1] == second.split("~", 1)[1]

    def test_an_escaped_surrogate_is_not_its_own_literal_spelling(self):
        from worsaga.cache import sanitize_key

        actual = json.loads('"201:10:odd\\ud800name.pdf:/"')
        literal = "201:10:odd\\ud800name.pdf:/"
        assert sanitize_key(literal) == literal
        assert sanitize_key(actual) != literal
        assert sanitize_key(actual).startswith("201:10:")
        assert sanitize_key(actual).endswith("~odd\\ud800name.pdf:/")

    def test_the_tag_is_a_digest_of_what_follows_the_ids(self):
        """Pinned: a different tag tomorrow re-reports every such row."""
        from worsaga.cache import sanitize_key

        key = self.FOLDER_FILES[0]
        assert key.startswith("201:10:lexer_token=")
        tag = hashlib.sha256(
            key[len("201:10:"):].encode(),
        ).hexdigest()[:16]
        assert sanitize_key(key) == f"201:10:{tag}~lexer_token={REDACTED}"

    @pytest.mark.parametrize("key", [
        FOLDER_FILES[0],
        f"1:7:{CREDENTIAL}.txt:/files/{CREDENTIAL}.txt",
        "201:12::/mod/url/view.php?id=12&sesskey=SESSIONSECRET",
        "201:10:a.pdf:/|/x?wstoken%3Dabc%26next=1",
        "201:10:" + _percent_encoded(CREDENTIAL) + ".pdf:/",
        "201:10:" + _percent_encoded(CREDENTIAL, 3) + ".pdf:/",
        "201:10:a.pdf:/|/x?to%6Ben=abcdef",
        "201:10:" + _escaped_deep(3) + ".pdf",
        "201:10:" + _escaped_deep(12) + ".pdf",
        "\ud800" + "ab12" * 7,
        "odd\ud800name.pdf",
        "token=",
        "~",
        # One rule uncovering something for the other: with the hex run
        # in front of it the name is too long to be a parameter's, and
        # with the run replaced it is one.
        "201:10:" + "a" * 32 + "_token=x.pdf:/0",
        "201:10:" + "a" * 32 + "wstoken=foo.txt:/0",
        "201:10:" + "ab12" * 8 + "_sesskey=abc123.pdf:/|x",
        "201:10:" + "a" * 32 + "_" + "b" * 32 + "_token=x.pdf",
        "201:10:" + "a" * 32 + "_token=" + "c" * 32 + ".pdf",
        "201:10:" + "a" * 32 + "_to%6Ben=x.pdf",
    ], ids=[
        "parameter-shaped name", "bare token", "sesskey", "encoded separator",
        "token escaped once", "token escaped three deep",
        "parameter name escaped", "settles", "never settles",
        "surrogate beside hex", "surrogate", "empty value", "separator",
        "parameter behind a hex run", "wstoken behind a hex run",
        "sesskey behind a hex run", "parameter behind two hex runs",
        "hex value behind a hex run", "escaped parameter behind a hex run",
    ])
    def test_sanitizing_twice_changes_nothing_more(self, key):
        """A key read back from the store goes through the same call."""
        from worsaga.cache import _KEY_TAG_SEPARATOR, sanitize_key

        remember_secret(CREDENTIAL)
        once = sanitize_key(key)
        assert sanitize_key(once) == once
        assert sanitize_key(sanitize_key(once)) == once
        # One tag at most: a second would be a second identity.
        assert once.count(_KEY_TAG_SEPARATOR) == key.count(
            _KEY_TAG_SEPARATOR,
        ) + (once != key)

    @pytest.mark.parametrize("name", ["_token", "wstoken", "_sesskey"])
    def test_a_parameter_behind_a_hex_run_does_not_keep_its_value(self, name):
        """The value used to survive the first pass and go to disk."""
        from worsaga.cache import _KEY_TAG_SEPARATOR, sanitize_key

        key = "201:10:" + "a" * 32 + f"{name}=keepsake.pdf:/0"
        cleaned = sanitize_key(key)
        assert "keepsake" not in cleaned
        assert "a" * 32 not in cleaned
        # Settled, not given up on: what was never secret is still there.
        shown = cleaned.split(_KEY_TAG_SEPARATOR, 1)[1]
        assert cleaned.startswith("201:10:")
        assert shown.startswith(REDACTED) and shown.endswith(f"={REDACTED}")
        assert name.lstrip("_") in shown

    def test_a_result_cleaning_would_change_again_is_withheld(
        self, monkeypatch,
    ):
        """The mapping is checked for being stable, not trusted to be.

        Every caller cleans a key where it is built and again where it is
        stored. Should the rules ever disagree with themselves about some
        text, the key is the tag and the placeholder, which they never
        change, rather than a row nothing can find again.
        """
        from worsaga import cache as cache_module
        from worsaga.cache import _KEY_TAG_SEPARATOR, sanitize_key

        monkeypatch.setattr(
            cache_module, "_key_text", lambda text: text.replace("x", "yx", 1),
        )
        unsettled = sanitize_key("201:10:x.pdf")
        assert unsettled.startswith("201:10:")
        tag, _, shown = unsettled[len("201:10:"):].partition(
            _KEY_TAG_SEPARATOR,
        )
        assert len(tag) == 16 and shown == REDACTED
        monkeypatch.undo()
        assert sanitize_key(unsettled) == unsettled

    def test_a_file_named_that_way_is_one_row_however_often_it_is_seen(
        self, tmp_path,
    ):
        """Written under one key and looked up under another, it was new
        on every run."""
        from worsaga.cache import sanitize_key

        key = "201:10:" + "a" * 32 + "_token=x.pdf:/0"
        with CacheStore(tmp_path / "cache.db") as store:
            for now in (1, 2, 3):
                found = store.get_items(self.SCOPE, "files").get(
                    sanitize_key(key),
                )
                assert (found is None) == (now == 1)
                store.upsert_item(self.SCOPE, "files", key, "fp", {}, now=now)
            assert len(store.get_items(self.SCOPE, "files")) == 1
            assert store.scrub_keys(self.SCOPE) == 0

    def test_a_dictionary_key_that_is_a_secret_is_dropped(self):
        """Names were checked; what a key *said* never was."""
        from worsaga.cache import sanitize_payload

        remember_secret(CREDENTIAL)
        payload = {
            "module_name": {CREDENTIAL: "oops"},
            "nested": [{f"see {CREDENTIAL}": 1, "kept": 2}],
            "wstoken=abc": 3,
            "100%25.pdf": 4,
        }
        cleaned = sanitize_payload(payload)
        assert cleaned == {
            "module_name": {}, "nested": [{"kept": 2}], "100%25.pdf": 4,
        }
        assert CREDENTIAL not in json.dumps(cleaned)

    def test_a_token_nobody_registered_is_still_not_stored(self, tmp_path):
        """A rotated token: the registry only knows the current one."""
        from worsaga.cache import sanitize_key

        old_key = f"1:7:{CREDENTIAL}.txt:/files/{CREDENTIAL}.txt"
        clean = sanitize_key(old_key)
        assert CREDENTIAL not in clean
        assert clean.startswith("1:7:")
        assert clean.endswith(f"~{REDACTED}.txt:/files/{REDACTED}.txt")

        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.bind_principal(self.SCOPE, 41)
            store.commit()
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO items (site, category, item_key, fingerprint,"
                " payload, first_seen_at, last_seen_at, updated_at)"
                " VALUES (?, 'files', ?, 'old-fp', '{}', 50, 50, 50)",
                (self.SCOPE, old_key),
            )
            conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES (?, 'files', ?, 'new_file',"
                " '{\"kind\": \"new_file\"}', 50)",
                (self.SCOPE, old_key),
            )
        finally:
            conn.close()

        with CacheStore(path) as store:
            # The replay, before anything has moved the row.
            assert CREDENTIAL not in json.dumps(store.get_changes(self.SCOPE))
            assert CREDENTIAL not in json.dumps(
                sorted(store.get_items(self.SCOPE, "files")),
            )
            assert store.scrub_keys(self.SCOPE) == 1
            items = store.get_items(self.SCOPE, "files")
        # Moved, not re-announced: the row and its history are the same.
        assert items[clean]["fingerprint"] == "old-fp"
        assert CREDENTIAL.encode() not in path.read_bytes()

    @pytest.mark.parametrize("depth", [1, 2, 3])
    def test_a_token_that_only_shows_once_decoded_is_withheld(self, depth):
        """No span of the text as written is "the token" three escapes deep."""
        from urllib.parse import unquote

        from worsaga.cache import sanitize_key

        remember_secret(CREDENTIAL)
        key = f"201:10:{_percent_encoded(CREDENTIAL, depth)}.pdf:/sub/"
        clean = sanitize_key(key)
        assert clean.startswith("201:10:")
        tag, _, shown = clean[len("201:10:"):].partition("~")
        assert shown == REDACTED
        assert len(tag) == 16
        reading = clean
        for _ in range(depth + 2):
            assert CREDENTIAL not in reading
            reading = unquote(reading)

    def test_a_decoded_token_nobody_registered_is_withheld_too(self):
        from worsaga.cache import sanitize_key

        clean = sanitize_key(f"201:10:{_percent_encoded(CREDENTIAL)}.pdf:/")
        assert clean.partition("~")[2] == REDACTED

    def test_a_parameter_that_only_shows_once_decoded_is_withheld(self):
        from worsaga.cache import sanitize_key

        clean = sanitize_key("201:10:a.pdf:/|/x?to%6Ben=abcdef")
        assert "abcdef" not in clean
        assert clean.partition("~")[2] == REDACTED

    def test_text_still_changing_at_the_bound_is_withheld(self):
        from worsaga.cache import sanitize_key
        from worsaga.redact import MAX_DECODE_PASSES

        settles = "201:10:" + _escaped_deep(MAX_DECODE_PASSES) + ".pdf"
        assert sanitize_key(settles) == settles
        never = "201:10:" + _escaped_deep(MAX_DECODE_PASSES + 2) + ".pdf"
        assert sanitize_key(never).partition("~")[2] == REDACTED

    def test_two_withheld_keys_are_still_two_rows(self, tmp_path):
        from worsaga.cache import sanitize_key

        remember_secret(CREDENTIAL)
        keys = [
            f"201:10:{_percent_encoded(CREDENTIAL)}.pdf:/week{n}/"
            for n in (1, 2)
        ]
        assert len({sanitize_key(key) for key in keys}) == 2
        with CacheStore(tmp_path / "cache.db") as store:
            for key in keys:
                store.upsert_item(self.SCOPE, "files", key, "fp", {}, now=1)
            assert len(store.get_items(self.SCOPE, "files")) == 2

    def _newer_cache_with_a_raw_key(
        self, path, *, and_its_clean_twin=False, starts="1",
    ):
        from worsaga.cache import sanitize_key

        raw = f"{starts}:7:{CREDENTIAL}.txt:/files/{CREDENTIAL}.txt"
        with CacheStore(path) as store:
            store.bind_principal(self.SCOPE, 41)
            if and_its_clean_twin:
                store.upsert_item(self.SCOPE, "files", raw, "newer", {}, now=9)
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO items (site, category, item_key, fingerprint,"
                " payload, first_seen_at, last_seen_at, updated_at)"
                " VALUES (?, 'files', ?, 'older', '{}', 5, 5, 5)",
                (self.SCOPE, raw),
            )
            conn.execute(
                "UPDATE meta SET value = '99' WHERE key = 'schema_version'",
            )
        finally:
            conn.close()
        return sanitize_key(raw)

    def test_keys_leave_a_store_this_build_may_only_read_sanitized(
        self, tmp_path,
    ):
        """Nothing can move the rows there, so the read has to do it."""
        path = tmp_path / "cache.db"
        clean = self._newer_cache_with_a_raw_key(path)
        with CacheStore(path) as store:
            assert store.refuses_writes is not None
            items = store.get_items(self.SCOPE, "files")
        assert list(items) == [clean]
        assert CREDENTIAL not in json.dumps(sorted(items))

    @pytest.mark.parametrize("starts", ["!", "z"])
    def test_the_row_under_the_clean_key_is_the_one_returned(
        self, tmp_path, starts,
    ):
        """Whichever of the two the store happens to hand over last.

        A clean key opens with hex digits, so one raw key here sorts
        before its clean twin and the other after it.
        """
        path = tmp_path / "cache.db"
        clean = self._newer_cache_with_a_raw_key(
            path, and_its_clean_twin=True, starts=starts,
        )
        with CacheStore(path) as store:
            items = store.get_items(self.SCOPE, "files")
        assert {key: row["fingerprint"] for key, row in items.items()} == {
            clean: "newer",
        }


class TestReadersSurviveRowsTheyCannotUse:
    """One odd row must cost that row, not the read."""

    SCOPE = scope_key("https://moodle.example.com", 41)

    def _raw(self, path, statement, *params):
        with CacheStore(path):
            pass
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(statement, params)
        finally:
            conn.close()

    @pytest.mark.parametrize("detail", [
        "[1, 2, 3]", '"just a string"', "42", "null", "{not json",
    ])
    def test_a_detail_that_is_not_an_event_is_left_out_of_the_replay(
        self, tmp_path, detail,
    ):
        path = tmp_path / "cache.db"
        self._raw(
            path,
            "INSERT INTO changes (site, category, item_key, kind, detail,"
            " detected_at) VALUES (?, 'files', 'odd', 'new_file', ?, 100)",
            self.SCOPE, detail,
        )
        with CacheStore(path) as store:
            store.record_change(
                self.SCOPE, "files", "k", {"kind": "new_file"}, now=200,
            )
            events = store.get_changes(self.SCOPE)
        assert [event["item_key"] for event in events] == ["k"]

    @pytest.mark.parametrize("payload, expected", [
        ("{not json", None),
        ("[1, 2]", [1, 2]),
        ('"text"', "text"),
        ("null", None),
    ])
    def test_an_item_that_is_not_a_record_is_still_listed(
        self, tmp_path, payload, expected,
    ):
        path = tmp_path / "cache.db"
        self._raw(
            path,
            "INSERT INTO items (site, category, item_key, fingerprint,"
            " payload, first_seen_at, last_seen_at, updated_at)"
            " VALUES (?, 'files', 'odd', 'fp', ?, 1, 1, 1)",
            self.SCOPE, payload,
        )
        with CacheStore(path) as store:
            items = store.get_items(self.SCOPE, "files")
        assert items == {"odd": {"fingerprint": "fp", "payload": expected}}

    @pytest.mark.parametrize("coverage", [
        "{not json", "7", '{"a": 1}', '"x"',
        # A list, but not of course ids: the sync builds a set from the
        # members, and these either cannot go in one or are not ids.
        "[{}]", "[[]]", "[1, {}]", "[null]", "[true]", "[1.5]",
        # Not SQL NULL and not JSON null, so not "everything was covered".
        "", " ",
    ])
    def test_a_coverage_that_is_not_a_list_covers_nothing(
        self, tmp_path, coverage,
    ):
        path = tmp_path / "cache.db"
        self._raw(
            path,
            "INSERT INTO category_syncs (site, category, last_synced_at,"
            " scope) VALUES (?, 'grades', 100, ?)",
            self.SCOPE, coverage,
        )
        with CacheStore(path) as store:
            state = store.get_category_state(self.SCOPE, "grades")
        assert state == {"last_synced_at": 100, "coverage": []}

    def test_nor_does_one_that_is_not_text(self, tmp_path):
        """SQLite fails the whole row over a column of text that is not UTF-8."""
        path = tmp_path / "cache.db"
        self._raw(
            path,
            "INSERT INTO category_syncs (site, category, last_synced_at,"
            " scope) VALUES (?, 'grades', 100, CAST(? AS TEXT))",
            self.SCOPE, b"\x80[1]",
        )
        with CacheStore(path) as store:
            state = store.get_category_state(self.SCOPE, "grades")
        assert state == {"last_synced_at": 100, "coverage": []}

    @pytest.mark.parametrize("coverage, expected", [
        ("[2, 1]", [2, 1]), ("[]", []), ("null", None), (None, None),
        ('["201", 202]', ["201", 202]),
    ])
    def test_a_coverage_that_is_one_reads_as_it_always_did(
        self, tmp_path, coverage, expected,
    ):
        path = tmp_path / "cache.db"
        self._raw(
            path,
            "INSERT INTO category_syncs (site, category, last_synced_at,"
            " scope) VALUES (?, 'grades', 100, ?)",
            self.SCOPE, coverage,
        )
        with CacheStore(path) as store:
            state = store.get_category_state(self.SCOPE, "grades")
        assert state == {"last_synced_at": 100, "coverage": expected}
