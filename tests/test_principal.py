"""Tests for keying local stores by the Moodle account that filled them.

Covers the scope vocabulary, the shared reconciliation rules, and their
three call sites: the sync cache, the full-text index, and the auto-sync
record.
"""

import hashlib
import json
import logging
import sqlite3
import subprocess
from unittest.mock import patch

import pytest

from worsaga import autosync
from worsaga.autosync import install_autosync
from worsaga.cache import CacheStore, read_last_sync_at
from worsaga.client import DownloadError
from worsaga.demo import DEMO_USERID, DemoMoodleClient
from worsaga.principal import (
    SCOPE_SEPARATOR,
    PrincipalMismatchError,
    assert_principal,
    bind_principal,
    canonical_origin,
    is_scoped_key,
    known_principal,
    principal_meta_key,
    resolve_read_scope,
    scope_key,
    scope_origin,
    scope_principal,
    scopes_for_origin,
)
from worsaga.sync import get_recent_changes, run_sync
from worsaga.textindex import (
    TextIndexError,
    TextIndexStore,
    build_text_index,
    search_text_index,
)

SITE = "https://moodle.example.edu"
OTHER_SITE = "https://moodle.other.example"
DEMO_SITE = DemoMoodleClient().base_url
DEMO_SCOPE = scope_key(DEMO_SITE, DEMO_USERID)

#: Captured before any test patches it, so one test can put the real
#: implementation back and exercise it.
_REAL_LOCAL_BINDING = autosync._local_binding

#: The same, for tests that watch a store's statements go by and need a
#: second connection nothing is watching.
_REAL_CONNECT = sqlite3.connect


class _Principal:
    """Minimal client stand-in with a fixed verified identity."""

    def __init__(self, userid, base_url=SITE):
        self.userid = userid
        self.verified_userid = userid
        self.base_url = base_url


class _LateVerifyingClient(DemoMoodleClient):
    """Identity unknown until the first successful fetch.

    This is what the real client looks like when ``site_info`` fails once
    and a later call succeeds: reading the principal at the top of a run
    would see ``None``, reading it at write time sees the real id.
    """

    def __init__(self):
        super().__init__()
        self._verified = False

    @property
    def verified_userid(self):
        return DEMO_USERID if self._verified else None

    def get_courses(self):
        self._verified = True
        return super().get_courses()


class _NeverVerifiesClient(DemoMoodleClient):
    """Nothing was ever fetched, so no identity was ever established."""

    verified_userid = None


#: Text an older Worsaga stored in a grade row, used by the migration
#: tests to prove the scrub reached rows before they were re-keyed.
LEGACY_FEEDBACK = "Marked before any of this existed."


def seed_legacy_cache(path, *, site=SITE, principal=None, markers=()):
    """Write a cache exactly as a Worsaga before per-account keying left it.

    Bare site keys in all four tables, the account stamp (when there was
    one) under the bare site key too, and a grade row still carrying
    feedback text. Raw SQLite on purpose: opening a
    :class:`~worsaga.cache.CacheStore` would migrate it on the way in and
    leave nothing to test.
    """
    import sqlite3

    from worsaga.cache import _SCHEMA

    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.executescript(_SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
            ("schema_version", "1"),
        )
        if principal is not None:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (principal_meta_key(site), str(principal)),
            )
        for key, value in markers:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (key, value),
            )
        conn.execute(
            "INSERT INTO items (site, category, item_key, fingerprint,"
            " payload, first_seen_at, last_seen_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (site, "grades", "101:9", "a" * 64,
             json.dumps({"course_id": 101, "item_id": 9,
                         "feedback": LEGACY_FEEDBACK}),
             100, 100, 100),
        )
        conn.execute(
            "INSERT INTO changes (site, category, item_key, kind, detail,"
            " detected_at) VALUES (?, ?, ?, ?, ?, ?)",
            (site, "grades", "101:9", "grade_updated",
             json.dumps({"kind": "grade_updated", "title": "Problem Set 1"}),
             100),
        )
        conn.execute(
            "INSERT INTO category_syncs (site, category, last_synced_at,"
            " scope) VALUES (?, ?, ?, ?)",
            (site, "grades", 100, json.dumps([101])),
        )
        conn.execute(
            "INSERT INTO sync_runs (site, started_at, finished_at, summary)"
            " VALUES (?, ?, ?, ?)", (site, 90, 100, "{}"),
        )
    finally:
        conn.close()


def raw_site_keys(path, table="items"):
    """Return the distinct key values *table* holds, read outside the store."""
    import sqlite3

    conn = sqlite3.connect(path)
    try:
        return {
            row[0] for row in
            conn.execute(f"SELECT DISTINCT site FROM {table}").fetchall()
        }
    finally:
        conn.close()


class TestKnownPrincipal:
    def test_returns_an_already_verified_id(self):
        assert known_principal(_Principal(41)) == 41

    def test_none_client(self):
        assert known_principal(None) is None

    def test_stand_in_without_an_identity(self):
        class _Bare:
            base_url = SITE

        assert known_principal(_Bare()) is None

    def test_unusable_id_is_not_a_principal(self):
        assert known_principal(_Principal(0)) is None

    def test_makes_no_request_when_unknown(self):
        class _Unverified:
            verified_userid = None

            @property
            def userid(self):
                raise AssertionError("known_principal must not fetch")

        assert known_principal(_Unverified()) is None

    def test_demo_client_always_knows(self):
        assert known_principal(DemoMoodleClient()) == DEMO_USERID


class TestReconciliationRules:
    def _bind(self, stored, principal, **kwargs):
        return bind_principal(
            stored=stored, principal=principal, site=SITE,
            store_label="sync cache", store_path="/tmp/cache.db",
            remedy="Delete it.", **kwargs,
        )

    def test_unverified_principal_changes_nothing(self):
        assert self._bind(41, None) is None

    def test_unstamped_store_is_adopted(self):
        assert self._bind(None, 41) == 41

    def test_matching_stamp_is_left_alone(self):
        assert self._bind(41, 41) is None

    def test_mismatch_names_both_ids_and_the_remedy(self):
        with pytest.raises(PrincipalMismatchError) as exc:
            self._bind(41, 77)
        message = str(exc.value)
        assert "41" in message and "77" in message
        assert SITE in message
        assert "/tmp/cache.db" in message
        assert "Delete it." in message

    def test_empty_store_adoption_is_silent(self, caplog):
        with caplog.at_level(logging.WARNING):
            self._bind(None, 41, holds_data=False)
        assert caplog.records == []

    def test_legacy_store_adoption_is_announced(self, caplog):
        with caplog.at_level(logging.WARNING):
            self._bind(None, 41, holds_data=True)
        assert len(caplog.records) == 1
        assert "41" in caplog.records[0].getMessage()

    def test_read_check_ignores_an_unstamped_store(self):
        assert_principal(
            stored=None, principal=41, site=SITE, store_label="search index",
            store_path="/tmp/search.db", remedy="Delete it.",
        )

    def test_read_check_refuses_another_account(self):
        with pytest.raises(PrincipalMismatchError):
            assert_principal(
                stored=41, principal=77, site=SITE,
                store_label="search index", store_path="/tmp/search.db",
                remedy="Delete it.",
            )


class TestScopeKeys:
    """The vocabulary every store keys by."""

    def test_a_scope_names_an_origin_and_an_account(self):
        key = scope_key(SITE, 41)
        assert scope_origin(key) == SITE
        assert scope_principal(key) == 41
        assert is_scoped_key(key)

    def test_a_bare_site_names_no_account(self):
        assert scope_principal(SITE) is None
        assert not is_scoped_key(SITE)

    @pytest.mark.parametrize("spelling", [
        "https://Moodle.Example.EDU",
        "https://moodle.example.edu/",
        "https://moodle.example.edu:443",
        "HTTPS://MOODLE.EXAMPLE.EDU/",
        "https://moodle.example.edu#fragment",
    ])
    def test_one_moodle_spelled_several_ways_is_one_namespace(self, spelling):
        assert scope_key(spelling, 41) == scope_key(SITE, 41)

    def test_a_subpath_installation_is_its_own_namespace(self):
        """Two Moodles on one host are two Moodles, not one."""
        assert canonical_origin("https://x.edu/moodle") != canonical_origin(
            "https://x.edu/other"
        )
        assert canonical_origin("https://x.edu/moodle") == "https://x.edu/moodle"

    def test_credentials_in_the_url_never_reach_the_key(self):
        assert "secret" not in scope_key("https://me:secret@x.edu", 41)

    @pytest.mark.parametrize("value", ["", "   ", "not a url", "x.edu"])
    def test_canonicalising_anything_at_all_is_total(self, value):
        # Bare labels are what tests and hand-built keys use; the only
        # hard requirement is that the separator cannot appear in them.
        assert SCOPE_SEPARATOR not in canonical_origin(value)

    def test_a_non_ascii_digit_is_not_a_principal(self):
        """``int()`` would convert it to a number the key does not spell."""
        assert scope_principal(f"{SITE}{SCOPE_SEPARATOR}٣") is None

    def test_reads_use_a_verified_principal_exactly(self):
        keys = [scope_key(SITE, 41), scope_key(SITE, 77)]
        assert resolve_read_scope(keys, SITE, 77) == scope_key(SITE, 77)

    def test_an_account_with_nothing_stored_reads_its_own_emptiness(self):
        keys = [scope_key(SITE, 41)]
        assert resolve_read_scope(keys, SITE, 99) == scope_key(SITE, 99)

    def test_one_account_on_a_site_needs_no_identity(self):
        keys = [scope_key(SITE, 41), scope_key(OTHER_SITE, 77)]
        assert resolve_read_scope(keys, SITE, None) == scope_key(SITE, 41)

    def test_two_accounts_and_no_identity_is_not_a_guess(self):
        keys = [scope_key(SITE, 41), scope_key(SITE, 77)]
        assert resolve_read_scope(keys, SITE, None) is None

    def test_legacy_keys_are_never_a_candidate(self):
        assert scopes_for_origin([SITE, scope_key(SITE, 41)], SITE) == [
            scope_key(SITE, 41),
        ]
        assert resolve_read_scope([SITE], SITE, None) is None

    @pytest.mark.parametrize("spelling", [
        "https://moodle.example.edu.",          # fully qualified
        "https://moodle.example.edu./",
    ])
    def test_a_terminal_dot_is_the_same_host(self, spelling):
        assert scope_key(spelling, 41) == scope_key(SITE, 41)

    @pytest.mark.parametrize("spelling", [
        "https://[2001:0db8:0000:0000:0000:0000:0000:0001]",
        "https://[2001:DB8::1]",
        "https://[2001:db8:0:0:0:0:0:1]/",
    ])
    def test_ipv6_spellings_are_one_namespace(self, spelling):
        assert scope_key(spelling, 41) == scope_key("https://[2001:db8::1]", 41)

    def test_a_malformed_ipv6_literal_still_yields_a_key(self):
        """Canonicalising must never raise, whatever it is handed."""
        assert scope_key("https://[not:an:address:::]", 41)

    def test_unicode_and_punycode_hosts_stay_separate(self):
        """Documented, deliberate, and safe in the direction it fails.

        Splitting one Moodle into two namespaces orphans data behind a key
        nothing reads; it can never merge two accounts. Normalising here
        would mean taking on ``idna``'s own equivalences inside a function
        that must not raise, which is not a trade worth making for a
        spelling almost nobody changes.
        """
        assert canonical_origin("https://münster.edu") != canonical_origin(
            "https://xn--mnster-3ya.edu"
        )


class TestCacheBinding:
    def test_stamp_is_scope_keyed(self, tmp_path):
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.bind_principal(scope_key(SITE, 41), 41)
            store.bind_principal(scope_key(OTHER_SITE, 77), 77)
            store.commit()
        with CacheStore(path) as store:
            assert store.get_principal(scope_key(SITE, 41)) == 41
            assert store.get_principal(scope_key(OTHER_SITE, 77)) == 77

    def test_same_principal_round_trip(self, tmp_path):
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.bind_principal(scope_key(SITE, 41), 41)
            store.commit()
        with CacheStore(path) as store:
            store.bind_principal(scope_key(SITE, 41), 41)
            assert store.get_principal(scope_key(SITE, 41)) == 41

    def test_two_accounts_on_one_site_both_bind(self, tmp_path):
        """What used to be a refusal. They are different keys now."""
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            assert store.bind_principal(scope_key(SITE, 41), 41) is True
            assert store.bind_principal(scope_key(SITE, 77), 77) is True
            store.commit()
        with CacheStore(path) as store:
            assert store.get_principal(scope_key(SITE, 41)) == 41
            assert store.get_principal(scope_key(SITE, 77)) == 77

    def test_a_tampered_stamp_is_still_refused(self, tmp_path):
        """Only reachable by editing the file; nothing here can write it."""
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.begin_immediate()
            store._conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                (principal_meta_key(scope_key(SITE, 41)), "77"),
            )
            store.commit()
            with pytest.raises(PrincipalMismatchError) as exc:
                store.bind_principal(scope_key(SITE, 41), 41)
        assert str(path) in str(exc.value)
        assert "WORSAGA_CACHE_PATH" in str(exc.value)

    def test_stamp_lives_in_the_meta_table(self, tmp_path):
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.bind_principal(scope_key(SITE, 41), 41)
            store.commit()
            row = store._conn.execute(
                "SELECT value FROM meta WHERE key = ?",
                (principal_meta_key(scope_key(SITE, 41)),),
            ).fetchone()
        assert row[0] == "41"


class TestSyncGuard:
    def _cache(self, tmp_path):
        return tmp_path / "cache.db"

    def test_first_sync_stamps_the_cache(self, tmp_path):
        cache_path = self._cache(tmp_path)
        client = DemoMoodleClient()
        run_sync(client, cache_path=cache_path)
        with CacheStore(cache_path) as store:
            assert store.get_principal(DEMO_SCOPE) == DEMO_USERID

    def test_second_sync_by_the_same_account_succeeds(self, tmp_path):
        cache_path = self._cache(tmp_path)
        client = DemoMoodleClient()
        run_sync(client, cache_path=cache_path)
        result = run_sync(client, cache_path=cache_path)
        assert result["site"] == client.base_url

    def test_a_second_account_syncs_alongside_the_first(self, tmp_path):
        """The interim limitation, gone.

        Under site-only keying this raised and told the user to delete the
        cache. Both accounts now hold their own rows in one file.
        """
        cache_path = self._cache(tmp_path)
        run_sync(DemoMoodleClient(), cache_path=cache_path)

        class _Other(DemoMoodleClient):
            userid = 999
            verified_userid = 999

        result = run_sync(_Other(), cache_path=cache_path)

        assert result["outcome"] == "success"
        other_scope = scope_key(DEMO_SITE, 999)
        with CacheStore(cache_path) as store:
            assert store.get_principal(DEMO_SCOPE) == DEMO_USERID
            assert store.get_principal(other_scope) == 999
            assert store.last_sync_at(DEMO_SCOPE) is not None
            assert store.last_sync_at(other_scope) is not None

    def test_the_second_account_neither_sees_nor_destroys_the_first(
        self, tmp_path,
    ):
        cache_path = self._cache(tmp_path)
        run_sync(DemoMoodleClient(), cache_path=cache_path)
        with CacheStore(cache_path) as store:
            first_items = store.get_items(DEMO_SCOPE, "grades")
            first_synced = store.last_sync_at(DEMO_SCOPE)
        assert first_items

        class _Other(DemoMoodleClient):
            userid = 999
            verified_userid = 999

        run_sync(_Other(), cache_path=cache_path, now=first_synced + 500)

        with CacheStore(cache_path) as store:
            # Untouched, down to the row contents and the timestamp.
            assert store.get_items(DEMO_SCOPE, "grades") == first_items
            assert store.last_sync_at(DEMO_SCOPE) == first_synced
            # And the reads B makes are B's own.
            assert store.get_items(scope_key(DEMO_SITE, 999), "grades")

        # A read naming B gets B's history and never A's rows.
        b_changes = get_recent_changes(
            DEMO_SITE, cache_path=cache_path, since_days=3650, principal=999,
        )
        assert isinstance(b_changes, list)

    def test_a_second_account_baselines_rather_than_reporting_everything(
        self, tmp_path,
    ):
        """B must not diff against A's rows and call every grade new."""
        cache_path = self._cache(tmp_path)
        run_sync(DemoMoodleClient(), cache_path=cache_path)

        class _Other(DemoMoodleClient):
            userid = 999
            verified_userid = 999

        result = run_sync(_Other(), cache_path=cache_path)
        assert result["changes"] == []
        assert all(
            stats["baseline"] for stats in result["categories"].values()
            if stats["synced"]
        )

    def test_purging_one_account_leaves_the_other_intact(self, tmp_path):
        cache_path = self._cache(tmp_path)
        run_sync(DemoMoodleClient(), cache_path=cache_path)

        class _Other(DemoMoodleClient):
            userid = 999
            verified_userid = 999

        run_sync(_Other(), cache_path=cache_path)
        other_scope = scope_key(DEMO_SITE, 999)

        with CacheStore(cache_path) as store:
            kept = store.get_items(other_scope, "grades")
            removed = store.purge_scope(DEMO_SCOPE)

        assert removed > 0
        with CacheStore(cache_path) as store:
            assert store.get_items(DEMO_SCOPE, "grades") == {}
            assert store.get_principal(DEMO_SCOPE) is None
            assert store.get_items(other_scope, "grades") == kept
            assert store.get_principal(other_scope) == 999

    def test_identity_verified_late_still_decides_the_key(self, tmp_path):
        """The regression the write-time read exists for.

        The client's identity is unknown when the run starts and known by
        the time it writes. Read early it is ``None``, and this run's rows
        would land under no account at all — or, before per-account
        keying, in somebody else's. Read at write time it names the scope.
        """
        cache_path = self._cache(tmp_path)
        # Somebody else's rows are already in the file.
        with CacheStore(cache_path) as store:
            store.bind_principal(scope_key(DEMO_SITE, 999), 999)
            store.commit()

        client = _LateVerifyingClient()
        assert client.verified_userid is None
        result = run_sync(client, cache_path=cache_path)

        assert result["outcome"] == "success"
        with CacheStore(cache_path) as store:
            assert store.get_principal(DEMO_SCOPE) == DEMO_USERID
            assert store.last_sync_at(DEMO_SCOPE) is not None
            # Nothing was written under the other account's key.
            assert store.last_sync_at(scope_key(DEMO_SITE, 999)) is None

    def test_identity_verified_late_stamps_a_fresh_store(self, tmp_path):
        cache_path = self._cache(tmp_path)
        client = _LateVerifyingClient()
        result = run_sync(client, cache_path=cache_path)
        assert result["categories"]["grades"]["synced"] is True
        with CacheStore(cache_path) as store:
            assert store.get_principal(DEMO_SCOPE) == DEMO_USERID

    def test_unverified_run_writes_nothing_into_a_bound_cache(
        self, tmp_path, caplog,
    ):
        """A total outage must not crash, and must not write either."""
        cache_path = self._cache(tmp_path)
        run_sync(DemoMoodleClient(), cache_path=cache_path)
        with CacheStore(cache_path) as store:
            before = store.last_sync_at(DEMO_SCOPE)

        with caplog.at_level(logging.WARNING, logger="worsaga.sync"):
            result = run_sync(_NeverVerifiesClient(), cache_path=cache_path)

        assert all(
            not stats["synced"] for stats in result["categories"].values()
        )
        assert any(
            "could not be attributed" in warning
            for warning in result["warnings"]
        )
        assert any(
            "no rows and no run record were written" in rec.getMessage()
            for rec in caplog.records
        )
        with CacheStore(cache_path) as store:
            # No new run row, and the stamp is untouched.
            assert store.last_sync_at(DEMO_SCOPE) == before
            assert store.get_principal(DEMO_SCOPE) == DEMO_USERID

    def test_unverified_run_writes_nothing_into_an_empty_cache_either(
        self, tmp_path,
    ):
        """The rule tightened with the keying, and this is where it shows.

        An unstamped cache used to be adopted by whoever turned up, so a
        run that verified nothing could still fill it. There is no
        unattributed namespace to fill any more: no account, no key, no
        rows — however empty the file is.
        """
        cache_path = self._cache(tmp_path)
        result = run_sync(_NeverVerifiesClient(), cache_path=cache_path)
        assert result["outcome"] == "failed"
        assert all(
            not stats["synced"] for stats in result["categories"].values()
        )
        with CacheStore(cache_path) as store:
            assert store.known_scopes() == set()

    def test_offline_change_reads_find_the_only_account(self, tmp_path):
        cache_path = self._cache(tmp_path)
        client = DemoMoodleClient()
        run_sync(client, cache_path=cache_path)
        # No client, no identity — one account on this site, so reading
        # recorded changes still works exactly as it did.
        changes = get_recent_changes(
            client.base_url, cache_path=cache_path, since_days=3650,
        )
        assert isinstance(changes, list)

    def test_offline_change_reads_refuse_to_guess_between_two_accounts(
        self, tmp_path, caplog,
    ):
        cache_path = self._cache(tmp_path)
        run_sync(DemoMoodleClient(), cache_path=cache_path)

        class _Other(DemoMoodleClient):
            userid = 999
            verified_userid = 999

        run_sync(_Other(), cache_path=cache_path)

        with caplog.at_level(logging.WARNING, logger="worsaga.sync"):
            changes = get_recent_changes(
                DEMO_SITE, cache_path=cache_path, since_days=3650,
            )
        assert changes == []
        (said,) = [
            record.getMessage() for record in caplog.records
            if "more than one Moodle account" in record.getMessage()
        ]
        # Not a command that cannot help: a fresh read would be as unsure.
        assert "Run 'worsaga sync'" not in said
        assert "WORSAGA_CACHE_PATH" in said
        # Without --yes the purge only says what it would remove.
        assert "'worsaga purge --cache --all-accounts --yes'" in said

    def test_an_empty_cache_is_not_reported_as_ambiguous(
        self, tmp_path, caplog,
    ):
        """A first run must not look like a problem."""
        with caplog.at_level(logging.WARNING, logger="worsaga.sync"):
            assert get_recent_changes(
                SITE, cache_path=self._cache(tmp_path),
            ) == []
        assert caplog.records == []

    def test_bind_reports_whether_writing_may_proceed(self, tmp_path):
        path = tmp_path / "cache.db"
        scope = scope_key(SITE, 41)
        with CacheStore(path) as store:
            # No identity: nothing may be written, empty store or not.
            assert store.bind_principal(scope, None) is False
            assert store.bind_principal(scope, 41) is True
            store.commit()
        with CacheStore(path) as store:
            assert store.bind_principal(scope, 41) is True
            assert store.bind_principal(scope, None) is False


class TestIndexGuard:
    def test_build_stamps_the_index(self, tmp_path):
        index_path = tmp_path / "search.db"
        build_text_index(
            DemoMoodleClient(), index_path=index_path, max_files=2,
        )
        with TextIndexStore(index_path) as store:
            assert store.get_principal(DEMO_SCOPE) == DEMO_USERID

    def test_second_account_indexes_alongside_the_first(self, tmp_path):
        index_path = tmp_path / "search.db"
        build_text_index(
            DemoMoodleClient(), index_path=index_path, max_files=2,
        )
        with TextIndexStore(index_path) as store:
            first = store.stats(DEMO_SCOPE)["documents"]
        assert first > 0

        class _Other(DemoMoodleClient):
            userid = 999
            verified_userid = 999

        result = build_text_index(
            _Other(), index_path=index_path, max_files=2,
        )
        assert result["files_indexed"] > 0
        with TextIndexStore(index_path) as store:
            # Each account's coverage counts only its own documents.
            assert store.stats(DEMO_SCOPE)["documents"] == first
            assert store.stats(scope_key(DEMO_SITE, 999))["documents"] > 0

    def test_search_sees_only_the_named_accounts_documents(self, tmp_path):
        index_path = tmp_path / "search.db"
        client = DemoMoodleClient()
        build_text_index(client, index_path=index_path, max_files=2)

        mine = search_text_index(
            client.base_url, "the", index_path=index_path,
            principal=DEMO_USERID,
        )
        theirs = search_text_index(
            client.base_url, "the", index_path=index_path, principal=999,
        )
        assert mine["hits"]
        # Not an error any more — an honest empty index for that account.
        assert theirs["hits"] == []
        assert theirs["index"]["documents"] == 0

    def test_purging_one_account_leaves_the_others_documents(self, tmp_path):
        index_path = tmp_path / "search.db"
        build_text_index(
            DemoMoodleClient(), index_path=index_path, max_files=2,
        )

        class _Other(DemoMoodleClient):
            userid = 999
            verified_userid = 999

        build_text_index(_Other(), index_path=index_path, max_files=2)
        other_scope = scope_key(DEMO_SITE, 999)
        with TextIndexStore(index_path) as store:
            kept = store.stats(other_scope)["documents"]
            assert store.purge_scope(DEMO_SCOPE) > 0
        with TextIndexStore(index_path) as store:
            assert store.stats(DEMO_SCOPE)["documents"] == 0
            assert store.stats(other_scope)["documents"] == kept
        # And the purged account's pages are gone with its documents.
        assert search_text_index(
            DEMO_SITE, "the", index_path=index_path, principal=DEMO_USERID,
        )["hits"] == []

    def test_offline_search_finds_the_only_account(self, tmp_path):
        index_path = tmp_path / "search.db"
        client = DemoMoodleClient()
        build_text_index(client, index_path=index_path, max_files=2)
        result = search_text_index(
            client.base_url, "the", index_path=index_path,
        )
        assert result["site"] == client.base_url
        assert result["hits"]

    def test_offline_search_refuses_to_guess_between_two_accounts(
        self, tmp_path, caplog,
    ):
        index_path = tmp_path / "search.db"
        build_text_index(
            DemoMoodleClient(), index_path=index_path, max_files=2,
        )

        class _Other(DemoMoodleClient):
            userid = 999
            verified_userid = 999

        build_text_index(_Other(), index_path=index_path, max_files=2)

        with caplog.at_level(logging.WARNING, logger="worsaga.textindex"):
            result = search_text_index(
                DEMO_SITE, "the", index_path=index_path,
            )
        assert result["hits"] == []
        (said,) = [
            record.getMessage() for record in caplog.records
            if "more than one Moodle account" in record.getMessage()
        ]
        assert "Run 'worsaga index'" not in said
        assert "WORSAGA_INDEX_PATH" in said
        assert "'worsaga purge --index --all-accounts --yes'" in said

    def test_unverified_build_writes_nothing_into_a_bound_index(
        self, tmp_path, caplog,
    ):
        index_path = tmp_path / "search.db"
        build_text_index(
            DemoMoodleClient(), index_path=index_path, max_files=2,
        )
        with TextIndexStore(index_path) as store:
            before = store.stats(DEMO_SCOPE)["documents"]

        with caplog.at_level(logging.WARNING, logger="worsaga.textindex"):
            result = build_text_index(
                _NeverVerifiesClient(), index_path=index_path, max_files=2,
            )
        assert result["files_indexed"] == 0
        assert any(
            "every indexed document is filed under" in warning
            for warning in result["warnings"]
        )
        assert any(
            "nothing was indexed" in rec.getMessage()
            for rec in caplog.records
        )
        with TextIndexStore(index_path) as store:
            assert store.stats(DEMO_SCOPE)["documents"] == before
            assert store.get_principal(DEMO_SCOPE) == DEMO_USERID

    def test_identity_verified_late_still_decides_the_key(self, tmp_path):
        index_path = tmp_path / "search.db"
        with TextIndexStore(index_path) as store:
            store.bind_principal(scope_key(DEMO_SITE, 999), 999)
        result = build_text_index(
            _LateVerifyingClient(), index_path=index_path, max_files=2,
        )
        assert result["files_indexed"] > 0
        with TextIndexStore(index_path) as store:
            assert store.stats(DEMO_SCOPE)["documents"] > 0
            assert store.stats(scope_key(DEMO_SITE, 999))["documents"] == 0

    def test_search_does_not_adopt_an_unstamped_index(self, tmp_path):
        index_path = tmp_path / "search.db"
        with TextIndexStore(index_path):
            pass
        search_text_index(SITE, "anything", index_path=index_path, principal=41)
        with TextIndexStore(index_path) as store:
            assert store.get_principal(scope_key(SITE, 41)) is None


class TestLegacyNamespaceMigration:
    """Rows an older Worsaga keyed by site alone, on first open.

    Two outcomes and no third: adopted into the account the store itself
    recorded as their owner, or quarantined. Never handed to whoever
    happens to log in next.
    """

    def test_a_stamped_cache_is_adopted_into_that_accounts_scope(
        self, tmp_path,
    ):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)

        with CacheStore(path) as store:
            assert store.known_scopes() == {scope_key(SITE, 41)}
            assert store.get_items(scope_key(SITE, 41), "grades")
            assert store.last_sync_at(scope_key(SITE, 41)) == 100
            assert store.get_principal(scope_key(SITE, 41)) == 41
            assert store.quarantined_scopes() == []

    def test_every_table_moves_together(self, tmp_path):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        with CacheStore(path):
            pass
        expected = {scope_key(SITE, 41)}
        for table in ("items", "changes", "category_syncs", "sync_runs"):
            assert raw_site_keys(path, table) == expected, table

    def test_the_upgrade_is_seamless_for_the_account_that_owns_it(
        self, tmp_path,
    ):
        """No re-sync, no re-baseline, no change storm: the rows are theirs."""
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        with CacheStore(path) as store:
            state = store.get_category_state(scope_key(SITE, 41), "grades")
        assert state == {"last_synced_at": 100, "coverage": [101]}
        # And an offline read finds them without being told who is asking.
        assert get_recent_changes(SITE, cache_path=path, since_ts=0)

    def test_an_unstamped_cache_is_quarantined_not_adopted(self, tmp_path):
        """The mistake this whole change exists to prevent."""
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=None)

        with CacheStore(path) as store:
            assert store.quarantined_scopes() == [SITE]
            # Invisible to the account that opened it...
            assert store.read_scope(SITE, 41) == scope_key(SITE, 41)
            assert store.get_items(scope_key(SITE, 41), "grades") == {}
            # ...and to anybody else, and to a read with no identity.
            assert store.get_items(scope_key(SITE, 77), "grades") == {}
            assert store.read_scope(SITE, None) is None
        assert get_recent_changes(SITE, cache_path=path, since_days=3650) == []

    def test_quarantined_rows_survive_until_they_are_purged(self, tmp_path):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=None)
        # Two more opens, and a sync by somebody who turns up afterwards.
        with CacheStore(path):
            pass
        run_sync(_Principal(41), cache_path=path)
        assert SITE in raw_site_keys(path)

        with CacheStore(path) as store:
            assert store.purge_scope(SITE) > 0
        assert SITE not in raw_site_keys(path)

    def test_quarantine_is_reported_in_one_short_line(self, tmp_path, caplog):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=None)
        with caplog.at_level(logging.WARNING, logger="worsaga.principal"):
            with CacheStore(path):
                pass
        assert len(caplog.records) == 1
        message = caplog.records[0].getMessage()
        assert "\n" not in message
        assert "quarantin" in message.lower()

    def test_the_whole_of_a_pre_0_8_2_store_is_quarantined_at_once(
        self, tmp_path, caplog,
    ):
        """Not an edge case: the ordinary upgrade from before account stamps.

        Adoption keys off the stamp 0.8.2 introduced, so a store written by
        anything earlier has rows and nothing naming an owner — and every
        row in it goes dark on the first open. Quarantining is still right,
        because those rows genuinely are unattributable and adopting them
        is the thing this must never do. What the person needs is the
        command that gets their data back.
        """
        path = tmp_path / "cache.db"
        # Several Moodles' worth of history, none of it stamped: exactly
        # what a cache from before account binding looks like.
        seed_legacy_cache(path, site=SITE, principal=None)
        seed_legacy_cache(path, site=OTHER_SITE, principal=None)

        with caplog.at_level(logging.WARNING, logger="worsaga.principal"):
            with CacheStore(path):
                pass

        assert len(caplog.records) == 1
        message = caplog.records[0].getMessage()
        assert "worsaga sync" in message
        assert "Nothing was deleted" in message
        with CacheStore(path) as store:
            assert store.quarantined_scopes() == sorted([SITE, OTHER_SITE])
        assert get_recent_changes(SITE, cache_path=path, since_ts=0) == []

    def test_the_index_names_its_own_rebuild_command(self, tmp_path, caplog):
        """'worsaga sync' would not help somebody whose search went empty."""
        import sqlite3

        from worsaga.textindex import _SCHEMA

        path = tmp_path / "search.db"
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.executescript(_SCHEMA)
            conn.executescript(
                "CREATE VIRTUAL TABLE IF NOT EXISTS pages USING fts5("
                " text, doc_id UNINDEXED, page UNINDEXED,"
                " tokenize = 'porter unicode61');"
            )
            conn.execute(
                "INSERT INTO documents (site, doc_key, course_id,"
                " course_shortname, file_name, fingerprint, page_count,"
                " indexed_at) VALUES (?, '1:a', 1, 'ECON101', 'a.pdf',"
                " 'fp', 1, 100)", (SITE,),
            )
        finally:
            conn.close()

        with caplog.at_level(logging.WARNING, logger="worsaga.principal"):
            with TextIndexStore(path):
                pass

        assert len(caplog.records) == 1
        assert "worsaga index" in caplog.records[0].getMessage()

    def test_a_clean_upgrade_says_nothing(self, tmp_path, caplog):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        with caplog.at_level(logging.WARNING, logger="worsaga.principal"):
            with CacheStore(path):
                pass
        assert caplog.records == []

    def test_the_migration_is_idempotent(self, tmp_path):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        with CacheStore(path):
            pass
        settled = path.read_bytes()

        with CacheStore(path):
            pass
        # A second open is a no-op down to the bytes: nothing re-keyed,
        # nothing re-scrubbed, no rebuild.
        assert path.read_bytes() == settled
        assert raw_site_keys(path) == {scope_key(SITE, 41)}

    def test_a_row_written_after_the_migration_is_left_alone(self, tmp_path):
        """The marker is what stops a later open re-judging fresh rows."""
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        with CacheStore(path):
            pass
        with CacheStore(path) as store:
            store.begin_immediate()
            store.upsert_item(
                scope_key(SITE, 77), "grades", "1:1", "fp", {}, now=1,
            )
            store.commit()
        with CacheStore(path) as store:
            assert store.get_items(scope_key(SITE, 77), "grades")

    def test_two_moodles_migrate_independently(self, tmp_path):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, site=SITE, principal=41)
        seed_legacy_cache(path, site=OTHER_SITE, principal=None)

        with CacheStore(path) as store:
            assert store.get_items(scope_key(SITE, 41), "grades")
            assert store.quarantined_scopes() == [OTHER_SITE]
            assert store.quarantined_scopes(SITE) == []


class _VerifiesButFetchesNothing(DemoMoodleClient):
    """Identity confirmed, every fetch down.

    ``site_info`` answered, so the account is verified and the store gets
    stamped; the course list then failed, so the run writes no rows at
    all. A real shape — a token that works against a site having an
    outage — and the one that leaves a scope with a stamp and nothing
    else.
    """

    def __init__(self, userid):
        super().__init__()
        self._userid = userid

    @property
    def verified_userid(self):
        return self._userid

    def get_courses(self):
        raise OSError("network down")


class TestStampedButEmptyScopes:
    """An account that wrote nothing is still an account in this store.

    Counted only by its rows it does not exist, and a store holding two
    accounts then looks like a store holding one — so an unattributed read
    finds a single "unambiguous" candidate and returns the *other*
    account's private rows. The cross-account read the keying exists to
    prevent, arriving through the resolver rather than around it.
    """

    def test_a_stamp_alone_makes_an_account_a_candidate(self, tmp_path):
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.bind_principal(scope_key(SITE, 41), 41)   # stamped, no rows
            store.bind_principal(scope_key(SITE, 77), 77)
            store.record_change(
                scope_key(SITE, 77), "grades", "1:1",
                {"kind": "grade_updated", "title": "B private"}, now=100,
            )
            store.commit()
        with CacheStore(path) as store:
            assert store.scopes_for(SITE) == [
                scope_key(SITE, 41), scope_key(SITE, 77),
            ]
            assert store.read_scope(SITE, None) is None

    def test_an_unattributed_read_refuses_rather_than_resolving(self, tmp_path):
        path = tmp_path / "cache.db"
        with CacheStore(path) as store:
            store.bind_principal(scope_key(SITE, 41), 41)
            store.bind_principal(scope_key(SITE, 77), 77)
            store.record_change(
                scope_key(SITE, 77), "grades", "1:1",
                {"kind": "grade_updated", "title": "B private"}, now=100,
            )
            store.commit()
        events = get_recent_changes(SITE, cache_path=path, since_ts=0)
        assert events == []

    def test_the_index_counts_a_stamped_but_empty_account_too(self, tmp_path):
        path = tmp_path / "search.db"
        with TextIndexStore(path) as store:
            store.bind_principal(scope_key(SITE, 41), 41)   # stamped, no docs
            store.bind_principal(scope_key(SITE, 77), 77)
            store.upsert_document(
                scope_key(SITE, 77), "1:doc", "fp",
                {"course_id": 1, "file_name": "theirs.pdf"},
                [(1, "elasticity of demand, privately")],
            )
        with TextIndexStore(path) as store:
            assert store.read_scope(SITE, None) is None
        result = search_text_index(SITE, "privately", index_path=path)
        assert result["hits"] == []

    def test_a_failed_sync_stamps_and_then_hides_the_other_account(
        self, tmp_path,
    ):
        """The whole thing through the sync surface, not the store API.

        Account A's run verifies its identity and then fails every fetch,
        which is what an outage looks like. Account B syncs normally. A
        fresh offline read afterwards has no identity and two accounts to
        choose between, so it must report nothing.
        """
        cache_path = tmp_path / "cache.db"
        run_sync(DemoMoodleClient(), cache_path=cache_path)

        failed = run_sync(
            _VerifiesButFetchesNothing(999), cache_path=cache_path,
        )
        assert failed["outcome"] == "failed"

        with CacheStore(cache_path) as store:
            # A wrote no rows, but it is stamped and therefore known.
            assert store.get_principal(scope_key(DEMO_SITE, 999)) == 999
            assert store.get_items(scope_key(DEMO_SITE, 999), "grades") == {}
            assert len(store.scopes_for(DEMO_SITE)) == 2

        assert get_recent_changes(
            DEMO_SITE, cache_path=cache_path, since_ts=0,
        ) == []
        # Naming an account still reads exactly that account.
        assert get_recent_changes(
            DEMO_SITE, cache_path=cache_path, since_ts=0,
            principal=DEMO_USERID,
        ) is not None

    def test_one_stamped_account_still_resolves_on_its_own(self, tmp_path):
        """The fix must not make the ordinary single-account case ambiguous."""
        cache_path = tmp_path / "cache.db"
        run_sync(DemoMoodleClient(), cache_path=cache_path)
        with CacheStore(cache_path) as store:
            assert store.read_scope(DEMO_SITE, None) == DEMO_SCOPE


class TestMigrationHoldsNothingOpen:
    """Handles and locks around the migration, which Windows is strict about.

    A migration that leaves a connection or a transaction open is invisible
    on POSIX and a hard failure on Windows, where the file cannot then be
    deleted or written by anybody else.
    """

    def test_the_file_can_be_deleted_after_migrating(self, tmp_path):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        with CacheStore(path):
            pass
        path.unlink()
        assert not path.exists()

    def test_the_file_can_be_deleted_after_purging(self, tmp_path):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=None)
        with CacheStore(path) as store:
            store.purge_scope(SITE)
        path.unlink()
        assert not path.exists()

    def test_the_read_only_reader_closes_its_handle(self, tmp_path):
        from worsaga.cache import read_last_sync_at

        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        assert read_last_sync_at(SITE, path) == 100
        # Every early return in that reader has to run its ``finally``.
        assert read_last_sync_at("https://nothing.invalid", path) is None
        path.unlink()
        assert not path.exists()

    def test_a_busy_database_defers_the_migration_without_failing(
        self, tmp_path, monkeypatch,
    ):
        """A contended write must not stop a cache from opening.

        The migration rolls back, leaves its marker unset, and holds no
        transaction — so the rows stay exactly where they were rather than
        half moved, and the next open retries the whole thing.
        """
        import sqlite3

        from worsaga.cache import CacheStore as _Store

        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)

        def _busy(self):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(_Store, "_namespace_rows_locked", _busy)
        with CacheStore(path) as store:
            assert store._conn.in_transaction is False
        monkeypatch.undo()

        # Nothing moved, and nothing was recorded as done.
        assert raw_site_keys(path) == {SITE}
        # The next unobstructed open finishes the job.
        with CacheStore(path):
            pass
        assert raw_site_keys(path) == {scope_key(SITE, 41)}

    def test_a_deferred_migration_hides_nothing_in_the_meantime(
        self, tmp_path, monkeypatch,
    ):
        """The failure direction is "invisible", never "somebody else's".

        Until the re-keying lands the rows are under a key no query
        builds, so a store that keeps failing to migrate reads as empty —
        not as another account's.
        """
        import sqlite3

        from worsaga.cache import CacheStore as _Store

        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)

        def _busy(self):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(_Store, "_namespace_rows_locked", _busy)
        with CacheStore(path) as store:
            assert store.get_items(scope_key(SITE, 41), "grades") == {}
            assert store.get_items(scope_key(SITE, 77), "grades") == {}


class TestScrubThenNamespaceOrdering:
    """The two migrations run in one open, and the order is load-bearing.

    The scrub has to see every row under the key it was written with. If
    the re-keying went first, a row it could not attribute would already
    be quarantined — and a quarantined scope is one nothing ever syncs
    into, so the scrub's own "the next sync overwrites it" reasoning would
    have nothing behind it.
    """

    def _markers(self, path):
        import sqlite3

        from worsaga.cache import (
            FEEDBACK_RECLAIM_META_KEY,
            FEEDBACK_SCRUB_META_KEY,
            SCOPE_MIGRATION_META_KEY,
        )

        conn = sqlite3.connect(path)
        try:
            rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        finally:
            conn.close()
        return (
            rows.get(FEEDBACK_SCRUB_META_KEY),
            rows.get(FEEDBACK_RECLAIM_META_KEY),
            rows.get(SCOPE_MIGRATION_META_KEY),
        )

    def test_a_v1_marked_store_does_both_in_one_open(self, tmp_path):
        from worsaga.cache import (
            FEEDBACK_RECLAIM_META_KEY,
            FEEDBACK_SCRUB_META_KEY,
        )

        path = tmp_path / "cache.db"
        seed_legacy_cache(
            path, principal=41,
            markers=[
                (FEEDBACK_SCRUB_META_KEY, "1"),
                (FEEDBACK_RECLAIM_META_KEY, "1"),
            ],
        )
        assert LEGACY_FEEDBACK.encode() in path.read_bytes()

        with CacheStore(path) as store:
            rows = store.get_items(scope_key(SITE, 41), "grades")

        # Scrubbed to revision 2 *and* re-keyed, in one open.
        assert self._markers(path) == ("2", "2", "1")
        assert rows and "feedback" not in rows["101:9"]["payload"]
        assert LEGACY_FEEDBACK.encode() not in path.read_bytes()
        assert raw_site_keys(path) == {scope_key(SITE, 41)}

    def test_the_scrub_runs_first_and_sees_the_legacy_keys(
        self, tmp_path, monkeypatch,
    ):
        """Order asserted twice over: by call sequence, and by evidence.

        The call sequence alone would not prove much — the scrub finds
        rows by category, so it would still 'work' second. What settles it
        is *which keys were in the table when it looked*: the bare site
        key means it ran before anything moved.
        """
        from worsaga.cache import CacheStore as _Store

        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)

        order = []
        real_scrub = _Store._scrub_feedback_from_items
        real_namespace = _Store._namespace_rows_locked

        def _scrub(self, *args):
            order.append((
                "scrub",
                {row[0] for row in self._conn.execute(
                    "SELECT DISTINCT site FROM items"
                ).fetchall()},
            ))
            return real_scrub(self, *args)

        def _namespace(self):
            order.append((
                "namespace",
                {row[0] for row in self._conn.execute(
                    "SELECT DISTINCT site FROM items"
                ).fetchall()},
            ))
            return real_namespace(self)

        monkeypatch.setattr(_Store, "_scrub_feedback_from_items", _scrub)
        monkeypatch.setattr(_Store, "_namespace_rows_locked", _namespace)
        with CacheStore(path):
            pass

        assert [phase for phase, _ in order] == ["scrub", "namespace"]
        # The scrub looked at rows still under the bare site key.
        assert order[0][1] == {SITE}
        # The re-keying then found the scrubbed rows there, and moved them.
        assert order[1][1] == {SITE}
        assert raw_site_keys(path) == {scope_key(SITE, 41)}

    def test_a_deferred_scrub_defers_the_namespacing_too(
        self, tmp_path, monkeypatch,
    ):
        """The ordering is a gate, not just a sequence.

        Running the scrub first buys nothing if the re-keying goes ahead
        when the scrub could not. Unscrubbed rows would be moved into an
        adopted namespace and the marker set behind them, so the store
        would read as migrated while still holding the text.
        """
        import sqlite3

        from worsaga.cache import CacheStore as _Store

        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)

        def _busy(self, *args):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(_Store, "_scrub_feedback_from_items", _busy)
        with CacheStore(path) as store:
            assert store._conn.in_transaction is False
        monkeypatch.undo()

        assert raw_site_keys(path) == {SITE}
        assert self._markers(path) == (None, None, None)
        # The text is still there, which is exactly why the rows must not
        # have moved: it is the scrub's job and it has not run yet.
        assert LEGACY_FEEDBACK.encode() in path.read_bytes()

        # The next open does both, in order, and finishes the job.
        with CacheStore(path):
            pass
        assert raw_site_keys(path) == {scope_key(SITE, 41)}
        assert self._markers(path) == ("2", "2", "1")
        assert LEGACY_FEEDBACK.encode() not in path.read_bytes()

    def test_a_failed_rebuild_does_not_hold_up_the_namespacing(
        self, tmp_path, monkeypatch,
    ):
        """Phase two is not part of the gate.

        The rows are scrubbed; only the file was not reclaimed, and that
        retries on its own. Blocking the re-keying on it would strand the
        keying migration behind an unrelated full disk.
        """
        import sqlite3

        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        real_connect = sqlite3.connect

        class _RefusesToVacuum:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args):
                if sql.strip().upper().startswith("VACUUM"):
                    raise sqlite3.OperationalError("disk is full")
                return self._conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._conn, name)

        monkeypatch.setattr(
            sqlite3, "connect",
            lambda *a, **kw: _RefusesToVacuum(real_connect(*a, **kw)),
        )
        with CacheStore(path):
            pass
        monkeypatch.undo()

        assert raw_site_keys(path) == {scope_key(SITE, 41)}
        assert self._markers(path) == ("2", None, "1")

    def test_a_newer_schema_is_left_entirely_alone(self, tmp_path):
        """Forward compatibility, applied to the whole file.

        Everything both migrations do is a rewrite, and every rewrite
        assumes the rows mean what this build thinks they mean. Against a
        store a later Worsaga wrote that assumption is the missing piece,
        so nothing is scrubbed, deleted, or re-keyed.
        """
        import sqlite3

        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(
                "UPDATE meta SET value = '99' WHERE key = 'schema_version'",
            )
        finally:
            conn.close()

        with CacheStore(path):
            pass

        assert raw_site_keys(path) == {SITE}
        assert self._markers(path) == (None, None, None)

    def _add_grade_row(self, path, item_key, payload_json):
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO items (site, category, item_key, fingerprint,"
                " payload, first_seen_at, last_seen_at, updated_at)"
                " VALUES (?, 'grades', ?, ?, ?, 100, 100, 100)",
                (SITE, item_key, "c" * 64, payload_json),
            )
        finally:
            conn.close()

    def _add_grade_event(self, path, detail_json):
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES (?, 'grades', '101:10', 'grade_updated',"
                " ?, 150)",
                (SITE, detail_json),
            )
        finally:
            conn.close()

    #: Valid JSON, and a string strict UTF-8 cannot encode: an escaped
    #: lone surrogate, which the decoder turns into one without complaint.
    UNENCODABLE = "Good effort \\ud83d overall"

    def test_feedback_utf8_cannot_encode_does_not_stall_both_migrations(
        self, tmp_path,
    ):
        """One odd grade row used to fail the scrub on every open, forever.

        The row decodes, so it was not treated as unreadable; hashing its
        feedback then raised, outside the per-row guard, and the handler
        rolled the whole scrub back. The keying migration is gated on the
        scrub, so that never ran either.
        """
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        self._add_grade_row(
            path, "101:10",
            '{"course_id": 101, "item_id": 10, "feedback": "%s"}'
            % self.UNENCODABLE,
        )
        self._add_grade_event(
            path,
            '{"kind": "grade_updated", "before": {"feedback": "%s"},'
            ' "after": {"feedback": "Fine."}}' % self.UNENCODABLE,
        )
        scope = scope_key(SITE, 41)

        with CacheStore(path) as store:
            rows = store.get_items(scope, "grades")
            events = store.get_changes(scope, since_ts=0)

        # Both migrations landed on the first open.
        assert self._markers(path) == ("2", "2", "1")
        assert raw_site_keys(path) == {scope}
        # The healthy row and the odd one are both scrubbed, and both kept.
        assert set(rows) == {"101:9", "101:10"}
        for row in rows.values():
            assert "feedback" not in row["payload"]
            assert row["payload"]["feedback_present"] is True
            assert len(row["payload"]["feedback_hash"]) == 16
        odd = [e for e in events if e.get("before")]
        assert len(odd) == 1
        assert "feedback" not in odd[0]["before"]
        assert "feedback" not in odd[0]["after"]
        assert b"Good effort" not in path.read_bytes()
        assert LEGACY_FEEDBACK.encode() not in path.read_bytes()

        # And a second open finds nothing left to do.
        with CacheStore(path):
            pass
        assert self._markers(path) == ("2", "2", "1")

    def test_a_row_that_cannot_be_processed_is_treated_as_unreadable(
        self, tmp_path, monkeypatch,
    ):
        """The rule for a readable row whose value will not process.

        Its text is in there and cannot be written back out without it, so
        the row goes — and only that row: the healthy one beside it is
        scrubbed and kept, and the migrations do not wait for it.
        """
        from worsaga import cache as cache_module

        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        self._add_grade_row(
            path, "101:10",
            '{"course_id": 101, "item_id": 10, "feedback": "Unprocessable."}',
        )
        self._add_grade_event(
            path,
            '{"kind": "grade_updated", "before": {"feedback": "Unprocessable."},'
            ' "after": {"feedback": "Unprocessable."}}',
        )
        real = cache_module.scrub_feedback

        def _chokes_on_one(payload):
            if payload.get("feedback") == "Unprocessable.":
                raise ValueError("no hash for this one")
            return real(payload)

        monkeypatch.setattr(cache_module, "scrub_feedback", _chokes_on_one)
        scope = scope_key(SITE, 41)
        with CacheStore(path) as store:
            rows = store.get_items(scope, "grades")
            events = store.get_changes(scope, since_ts=0)

        assert self._markers(path) == ("2", "2", "1")
        assert set(rows) == {"101:9"}
        assert "feedback" not in rows["101:9"]["payload"]
        assert [e["title"] for e in events] == ["Problem Set 1"]
        assert b"Unprocessable." not in path.read_bytes()

    def test_a_fault_that_is_not_about_the_row_deletes_nothing(
        self, tmp_path, monkeypatch,
    ):
        """Only a row's own shape may cost it its place.

        A failure that says nothing about the row — here, memory — rolls
        the scrub back with every row intact and both migrations waiting,
        and the next open does the whole job.
        """
        from worsaga import cache as cache_module

        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)

        def _out_of_memory(payload):
            raise MemoryError()

        monkeypatch.setattr(cache_module, "scrub_feedback", _out_of_memory)
        with CacheStore(path) as store:
            assert store._conn.in_transaction is False
        monkeypatch.undo()

        assert self._markers(path) == (None, None, None)
        assert raw_site_keys(path) == {SITE}
        assert LEGACY_FEEDBACK.encode() in path.read_bytes()

        with CacheStore(path) as store:
            rows = store.get_items(scope_key(SITE, 41), "grades")
        assert self._markers(path) == ("2", "2", "1")
        assert set(rows) == {"101:9"}

    def test_a_malformed_legacy_row_is_deleted_rather_than_quarantined(
        self, tmp_path,
    ):
        """Two rules meet here.

        An unreadable grade row belonging to a stamped account must be
        *deleted* by the scrub, not carried into that account's namespace
        still holding its bytes — and certainly not stranded in a
        quarantined one where no sync will ever come to replace it.
        """
        import sqlite3

        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO items (site, category, item_key, fingerprint,"
                " payload, first_seen_at, last_seen_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (SITE, "grades", "101:broken", "b" * 64,
                 '{not json: "' + LEGACY_FEEDBACK + " twice", 100, 100, 100),
            )
        finally:
            conn.close()

        with CacheStore(path):
            pass

        conn = sqlite3.connect(path)
        try:
            keys = {
                row[0] for row in
                conn.execute("SELECT item_key FROM items").fetchall()
            }
        finally:
            conn.close()
        assert keys == {"101:9"}
        assert LEGACY_FEEDBACK.encode() not in path.read_bytes()


class TestTheScrubJudgesEachRowOnItsOwn:
    """One row that is not text must cost that row, not the whole scrub.

    SQLite hands a TEXT column to Python already decoded, so a value that
    is not valid text raised from the fetch, before any row had been
    looked at. The scrub rolled back, deferred itself, and did the same
    on the next open: the feedback text it exists to remove stayed in the
    file, and the keying pass behind it never ran.
    """

    NOT_TEXT = b'{"feedback": "\xff\xfe", "course_id": 101}'

    def _add_rows_that_are_not_text(self, path):
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO items (site, category, item_key, fingerprint,"
                " payload, first_seen_at, last_seen_at, updated_at)"
                " VALUES (?, 'grades', '101:broken', ?, CAST(? AS TEXT),"
                " 100, 100, 100)",
                (SITE, "b" * 64, self.NOT_TEXT),
            )
            conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES (?, 'grades', '101:broken',"
                " 'grade_updated', CAST(? AS TEXT), 100)",
                (SITE, self.NOT_TEXT),
            )
        finally:
            conn.close()

    def _stored(self, path, sql):
        conn = sqlite3.connect(path)
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def test_it_is_deleted_and_the_rest_is_scrubbed(self, tmp_path):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        self._add_rows_that_are_not_text(path)
        assert LEGACY_FEEDBACK.encode() in path.read_bytes()

        with CacheStore(path) as cache:
            assert cache.read_scope(SITE) == scope_key(SITE, 41)

        assert LEGACY_FEEDBACK.encode() not in path.read_bytes()
        assert b"\xff\xfe" not in path.read_bytes()
        # The row that could be read is still there, under its account.
        assert self._stored(path, "SELECT site, item_key FROM items") == [
            (scope_key(SITE, 41), "101:9"),
        ]
        assert self._stored(path, "SELECT item_key FROM changes") == [
            ("101:9",),
        ]

    def test_a_file_in_another_text_encoding_loses_nothing(self, tmp_path):
        """Read as bytes, text arrives in the file's own encoding.

        Worsaga only ever creates UTF-8 files. One that something else
        created as UTF-16 must not have every row mistaken for damage.
        """
        path = tmp_path / "cache.db"
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute("PRAGMA encoding = 'UTF-16le'")
            conn.execute("CREATE TABLE made_first (x)")
            conn.execute("DROP TABLE made_first")
        finally:
            conn.close()
        seed_legacy_cache(path, principal=41)
        assert self._stored(path, "PRAGMA encoding") == [("UTF-16le",)]

        with CacheStore(path):
            pass

        rows = self._stored(path, "SELECT item_key, payload FROM items")
        assert [key for key, _ in rows] == ["101:9"]
        payload = json.loads(rows[0][1])
        assert payload["item_id"] == 9 and "feedback" not in payload
        assert self._stored(path, "SELECT COUNT(*) FROM changes") == [(1,)]

    @pytest.mark.parametrize("encoding", ["UTF-16le", "UTF-16be"])
    def test_an_encoding_that_cannot_be_asked_for_defers_the_scrub(
        self, tmp_path, monkeypatch, encoding,
    ):
        """Guessing UTF-8 there deleted every grade row as unreadable."""
        path = tmp_path / "cache.db"
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(f"PRAGMA encoding = '{encoding}'")
            conn.execute("CREATE TABLE made_first (x)")
            conn.execute("DROP TABLE made_first")
        finally:
            conn.close()
        seed_legacy_cache(path, principal=41)

        def _no_encoding_pragma(action, first, *rest):
            if action == sqlite3.SQLITE_PRAGMA and first == "encoding":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def _connect(*args, **kwargs):
            conn = _REAL_CONNECT(*args, **kwargs)
            conn.set_authorizer(_no_encoding_pragma)
            return conn

        with monkeypatch.context() as patched:
            patched.setattr(sqlite3, "connect", _connect)
            with CacheStore(path):
                pass

        # Nothing judged, nothing deleted, and nothing recorded as done.
        rows = self._stored(path, "SELECT item_key, payload FROM items")
        assert [key for key, _ in rows] == ["101:9"]
        assert json.loads(rows[0][1])["feedback"] == LEGACY_FEEDBACK
        assert self._stored(path, "SELECT COUNT(*) FROM changes") == [(1,)]
        assert self._stored(
            path, "SELECT COUNT(*) FROM meta WHERE key LIKE 'feedback%'",
        ) == [(0,)]

        # Asked again once it can be, and done then.
        with CacheStore(path):
            pass
        rows = self._stored(path, "SELECT item_key, payload FROM items")
        assert [key for key, _ in rows] == ["101:9"]
        assert "feedback" not in json.loads(rows[0][1])


class TestIndexNamespaceMigration:
    """The search index runs the same migration on its one table."""

    def _seed(self, path, *, site=SITE, principal=None):
        import sqlite3

        from worsaga.textindex import _SCHEMA

        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.executescript(_SCHEMA)
            conn.executescript(
                "CREATE VIRTUAL TABLE IF NOT EXISTS pages USING fts5("
                " text, doc_id UNINDEXED, page UNINDEXED,"
                " tokenize = 'porter unicode61');"
            )
            if principal is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (principal_meta_key(site), str(principal)),
                )
            conn.execute(
                "INSERT INTO documents (site, doc_key, course_id,"
                " course_shortname, file_name, fingerprint, page_count,"
                " indexed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (site, "101:one", 101, "ECON101", "week1.pdf", "fp", 1, 100),
            )
            doc_id = conn.execute(
                "SELECT id FROM documents WHERE site = ?", (site,),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO pages (text, doc_id, page) VALUES (?, ?, ?)",
                ("elasticity of demand", doc_id, 1),
            )
        finally:
            conn.close()

    def test_a_stamped_index_is_adopted(self, tmp_path):
        path = tmp_path / "search.db"
        self._seed(path, principal=41)
        with TextIndexStore(path) as store:
            assert store.stats(scope_key(SITE, 41))["documents"] == 1
            assert store.quarantined_scopes() == []
        result = search_text_index(
            SITE, "elasticity", index_path=path, principal=41,
        )
        assert result["hits"]

    def test_an_unstamped_index_is_quarantined(self, tmp_path):
        path = tmp_path / "search.db"
        self._seed(path, principal=None)
        with TextIndexStore(path) as store:
            assert store.quarantined_scopes() == [SITE]
            assert store.stats(scope_key(SITE, 41))["documents"] == 0
        for principal in (41, 77, None):
            assert search_text_index(
                SITE, "elasticity", index_path=path, principal=principal,
            )["hits"] == []

    def test_quarantined_documents_survive_until_purged(self, tmp_path):
        path = tmp_path / "search.db"
        self._seed(path, principal=None)
        with TextIndexStore(path):
            pass
        with TextIndexStore(path) as store:
            assert store.quarantined_scopes() == [SITE]
            assert store.purge_scope(SITE) == 1
        with TextIndexStore(path) as store:
            assert store.quarantined_scopes() == []
            assert store.known_scopes() == set()

    def test_the_index_migration_is_idempotent(self, tmp_path, monkeypatch):
        """Asserted on the migration itself, by counting its runs.

        The file's bytes would say the same thing now that opening a
        current index writes nothing, and are pinned where that is the
        point (``tests/test_textindex.py``). Here the claim is narrower
        and about cause: the pass ran once, and a second open did not
        run it again and find nothing to do.
        """
        from worsaga.textindex import TextIndexStore as _Store

        path = tmp_path / "search.db"
        self._seed(path, principal=41)

        runs = []
        real = _Store._namespace_documents_locked
        monkeypatch.setattr(
            _Store, "_namespace_documents_locked",
            lambda self: (runs.append(1), real(self))[1],
        )
        with TextIndexStore(path):
            pass
        assert len(runs) == 1

        with TextIndexStore(path):
            pass
        assert len(runs) == 1
        assert raw_site_keys(path, "documents") == {scope_key(SITE, 41)}


def defer_the_keying(monkeypatch, store_class, method):
    """Make one store's keying migration fail *inside* its guarded region.

    The failure has to land where a contended write lands — on the call
    the ``try`` block wraps — so the rollback, the unset marker, and the
    "carry on and open anyway" path are all the real ones. Patching the
    outer method instead would skip the ``try`` entirely and prove
    nothing about what a deferral does.
    """
    import sqlite3

    def _busy(self):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store_class, method, _busy)


class TestDeferredKeyingNeverClobbers:
    """A migration that ran late must not undo what happened meanwhile.

    The keying pass is allowed to defer itself, and the store stays
    writable while it waits. So the rows it eventually moves can be older
    than the rows already sitting under the account's key, and moving them
    is only safe if it never overwrites and never resurrects.
    """

    def _fresh_cache_row(self, path, scope, *, item_key="101:9"):
        with CacheStore(path) as cache:
            assert cache.bind_principal(scope, 41) is True
            cache.upsert_item(
                scope, "grades", item_key, "fresh-fingerprint",
                {"course_id": 101, "item_id": 9, "grade": "FRESH"}, now=900,
            )
            cache.set_category_state(scope, "grades", now=900, coverage=[101])

    def test_a_synced_row_survives_the_migration_that_arrives_after_it(
        self, tmp_path, monkeypatch,
    ):
        """The reported defect: the pre-migration value came back.

        Open one defers the re-keying and then syncs, so the fresh row is
        written under the account scope with the legacy row still beside
        it. Open two migrates. The row the user last synced has to be the
        row that is still there.
        """
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        scope = scope_key(SITE, 41)

        defer_the_keying(monkeypatch, CacheStore, "_namespace_rows_locked")
        self._fresh_cache_row(path, scope)
        monkeypatch.undo()

        # The two really are side by side before the migration runs.
        assert raw_site_keys(path) == {SITE, scope}

        with CacheStore(path) as cache:
            rows = cache.get_items(scope, "grades")
            state = cache.get_category_state(scope, "grades")
            assert cache.quarantined_scopes() == []

        assert rows["101:9"]["payload"]["grade"] == "FRESH"
        assert rows["101:9"]["fingerprint"] == "fresh-fingerprint"
        # The baseline the next sync diffs against is the fresh one too: a
        # stale coverage list re-reports every course it no longer names.
        assert state == {"last_synced_at": 900, "coverage": [101]}
        # And the legacy key is gone rather than left half-migrated.
        assert raw_site_keys(path) == {scope}

    def test_legacy_rows_the_account_lacks_still_arrive(
        self, tmp_path, monkeypatch,
    ):
        """Refusing to clobber is not refusing to migrate.

        Only the rows the scope already holds may be dropped. Everything
        else is what the migration exists to carry over, and a fix that
        threw the whole legacy set away would pass the test above while
        losing more data than the bug did.
        """
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        scope = scope_key(SITE, 41)

        defer_the_keying(monkeypatch, CacheStore, "_namespace_rows_locked")
        # A sync that wrote a *different* item under the account's key.
        self._fresh_cache_row(path, scope, item_key="101:99")
        monkeypatch.undo()

        with CacheStore(path) as cache:
            rows = cache.get_items(scope, "grades")
            events = cache.get_changes(scope, since_ts=0)

        assert set(rows) == {"101:9", "101:99"}
        assert rows["101:99"]["payload"]["grade"] == "FRESH"
        assert rows["101:9"]["payload"]["item_id"] == 9
        # The recorded history came across as well; nothing in ``changes``
        # can collide, so nothing in it may be dropped.
        assert [event["kind"] for event in events] == ["grade_updated"]

    def test_two_spellings_of_one_origin_still_collapse(self, tmp_path):
        """The collision ``UPDATE OR REPLACE`` was chosen for.

        Both keys are the same account's rows for the same Moodle, typed
        two ways. Either row is a defensible winner, so first-writer-wins
        is free here — but neither key may survive, and nothing may be
        reported as unattributable.
        """
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        seed_legacy_cache(path, site=SITE + "/", principal=41)
        assert raw_site_keys(path) == {SITE, SITE + "/"}

        with CacheStore(path) as cache:
            rows = cache.get_items(scope_key(SITE, 41), "grades")
            assert cache.quarantined_scopes() == []
            assert cache.known_scopes() == {scope_key(SITE, 41)}

        assert set(rows) == {"101:9"}
        assert raw_site_keys(path) == {scope_key(SITE, 41)}
        assert raw_site_keys(path, "category_syncs") == {scope_key(SITE, 41)}

    def test_withdrawn_material_is_not_resurrected_in_the_index(
        self, tmp_path, monkeypatch,
    ):
        """The index's version, and the worse one.

        A build under the account's own key enumerates the course and
        reconciles deletions against it, so its set is what the site
        actually offers. The un-migrated set is the snapshot from before,
        and the difference between them is the material that has since
        been withdrawn. Merging brings it back into search.
        """
        path = tmp_path / "search.db"
        self._seed_two_documents(path, principal=41)
        scope = scope_key(SITE, 41)

        defer_the_keying(
            monkeypatch, TextIndexStore, "_namespace_documents_locked",
        )
        with TextIndexStore(path) as store:
            assert store.bind_principal(scope, 41) is True
            store.upsert_document(
                scope, "101:kept", "fresh",
                {"course_id": 101, "course_shortname": "ECON101",
                 "file_name": "kept.pdf"},
                [(1, "elasticity of demand")], now=900,
            )
            # The full-course build's own deletion pass: the course no
            # longer offers 101:withdrawn, and this scope never had it.
            assert store.delete_missing(scope, 101, {"101:kept"}) == 0
            # And its claim, made only once the whole course is in: the
            # set under this scope is everything course 101 offers.
            store.record_course_rebuilt(scope, 101)
            assert store.search(scope, "retracted") == []
        monkeypatch.undo()

        with TextIndexStore(path) as store:
            assert store.quarantined_scopes() == [SITE]
            assert store.stats(scope)["documents"] == 1

        # The searchable answer, through the public entry point.
        assert search_text_index(
            SITE, "retracted", index_path=path, principal=41,
        )["hits"] == []
        assert search_text_index(
            SITE, "elasticity", index_path=path, principal=41,
        )["hits"]

        # Nothing was destroyed to achieve that: the older set is still
        # there, unreadable, and removable on request.
        with TextIndexStore(path) as store:
            assert store.purge_scope(SITE) == 2
        assert raw_site_keys(path, "documents") == {scope}

    def test_the_index_still_merges_two_spellings_of_one_origin(
        self, tmp_path,
    ):
        """The migration's own work is not evidence somebody beat it to it.

        Both spellings resolve to one scope, so the second one processed
        finds the scope full — of rows this very migration just put there.
        Treating that as "a build got here first" would strand half an
        ordinary upgrade.
        """
        path = tmp_path / "search.db"
        self._seed_two_documents(path, principal=41)
        self._seed_two_documents(path, site=SITE + "/", principal=41)
        scope = scope_key(SITE, 41)

        with TextIndexStore(path) as store:
            assert store.quarantined_scopes() == []
            assert store.stats(scope)["documents"] == 2
        assert raw_site_keys(path, "documents") == {scope}
        # The duplicate went with its pages, not without them: an orphan
        # page is course text no search reaches and no purge can find.
        assert self._orphan_pages(path) == 0

    @pytest.mark.parametrize("newer", ["first", "second", "in one second"])
    def test_of_two_spellings_the_copy_indexed_last_is_kept(self, tmp_path, newer):
        """Whichever of them is merged first, and whatever the revision."""
        import sqlite3

        path = tmp_path / "search.db"
        spellings = (SITE, SITE + ":443")
        for site in spellings:
            self._seed_two_documents(path, site=site, principal=41)
        conn = sqlite3.connect(path, isolation_level=None)
        for at, site in enumerate(spellings):
            latest = (newer == "first") == (at == 0)
            ((doc_id,),) = conn.execute(
                "SELECT id FROM documents WHERE site = ? AND doc_key = '101:kept'",
                (site,),
            ).fetchall()
            conn.execute(
                "UPDATE documents SET doc_key = ?, indexed_at = ? WHERE id = ?",
                (f"101:5:/pluginfile.php/9/mod_resource/content/{at}/a.pdf",
                 20 if latest or newer == "in one second" else 10, doc_id),
            )
            conn.execute(
                "UPDATE pages SET text = ? WHERE doc_id = ?",
                ("latest" if latest else "outdated", doc_id),
            )
        conn.close()
        scope = scope_key(SITE, 41)
        with TextIndexStore(path) as store:
            assert store.stats(scope)["documents"] == 2
            assert len(store.search(scope, "latest")) == 1
            assert store.search(scope, "outdated") == []
        assert self._orphan_pages(path) == 0

    def test_a_deferred_keying_still_lets_the_sync_write(self, tmp_path,
                                                        monkeypatch):
        """Deliberately *not* fail-closed, and this is the reason.

        The usual cause of a deferral is a contended write — a ``watch``
        loop and a manual sync meeting on one file. Refusing to write for
        that open would turn a transient lock into a failed sync, with no
        rows, a "failed" outcome and a warning about credentials, to
        protect against a merge that is now safe on its own.
        """
        path = tmp_path / "cache.db"
        defer_the_keying(monkeypatch, CacheStore, "_namespace_rows_locked")
        result = run_sync(DemoMoodleClient(), cache_path=path)
        monkeypatch.undo()

        assert result["outcome"] == "success"
        assert not [
            warning for warning in result["warnings"]
            if "nothing was written" in warning
        ]
        with CacheStore(path) as cache:
            assert cache.get_items(DEMO_SCOPE, "grades")

    def _seed_two_documents(self, path, *, site=SITE, principal=None):
        """An index holding one kept document and one later withdrawn."""
        import sqlite3

        from worsaga.textindex import _SCHEMA

        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.executescript(_SCHEMA)
            conn.executescript(
                "CREATE VIRTUAL TABLE IF NOT EXISTS pages USING fts5("
                " text, doc_id UNINDEXED, page UNINDEXED,"
                " tokenize = 'porter unicode61');"
            )
            conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                ("schema_version", "1"),
            )
            if principal is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (principal_meta_key(site), str(principal)),
                )
            for doc_key, text in (
                ("101:kept", "elasticity of demand"),
                ("101:withdrawn", "retracted exam solutions"),
            ):
                conn.execute(
                    "INSERT INTO documents (site, doc_key, course_id,"
                    " course_shortname, file_name, fingerprint, page_count,"
                    " indexed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (site, doc_key, 101, "ECON101", "week1.pdf", "old", 1, 100),
                )
                doc_id = conn.execute(
                    "SELECT id FROM documents WHERE site = ? AND doc_key = ?",
                    (site, doc_key),
                ).fetchone()[0]
                conn.execute(
                    "INSERT INTO pages (text, doc_id, page) VALUES (?, ?, ?)",
                    (text, doc_id, 1),
                )
        finally:
            conn.close()

    def _orphan_pages(self, path):
        import sqlite3

        conn = sqlite3.connect(path)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM pages WHERE doc_id NOT IN"
                " (SELECT id FROM documents)"
            ).fetchone()[0]
        finally:
            conn.close()


class TestNewerSchemaRefusesWrites:
    """A build that will not migrate a format will not write into it.

    The version guard stands both migrations down against a file a
    later Worsaga wrote, because every rewrite they do assumes the rows
    mean what this build thinks they mean. An ordinary sync makes that
    same assumption about the same columns, so it is refused too — while
    reads, the half that was never in doubt, still work.
    """

    def _mark_newer(self, path):
        import sqlite3

        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(
                "UPDATE meta SET value = '99' WHERE key = 'schema_version'",
            )
        finally:
            conn.close()

    def test_the_cache_refuses_to_bind_and_says_why(self, tmp_path):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        self._mark_newer(path)

        with CacheStore(path) as cache:
            assert cache.refuses_writes is not None
            assert "newer Worsaga" in cache.refuses_writes
            assert "WORSAGA_CACHE_PATH" in cache.refuses_writes
            assert cache.bind_principal(scope_key(SITE, 41), 41) is False

        # Refusing to write is not refusing to exist: the rows are still
        # readable, still un-migrated, and still nobody else's.
        assert raw_site_keys(path) == {SITE}

    def test_a_sync_against_a_newer_cache_writes_nothing(self, tmp_path):
        path = tmp_path / "cache.db"
        run_sync(DemoMoodleClient(), cache_path=path)
        with CacheStore(path) as cache:
            before = cache.get_items(DEMO_SCOPE, "grades")
        assert before
        self._mark_newer(path)

        result = run_sync(DemoMoodleClient(), cache_path=path)

        assert result["outcome"] == "failed"
        # The warning names the real problem. Sending somebody to check
        # their credentials when the answer is "run the newer build" is
        # the failure mode this branch exists to avoid.
        blocked = [
            warning for warning in result["warnings"]
            if "newer Worsaga" in warning
        ]
        assert len(blocked) == 1
        assert "no Moodle call succeeded" not in " ".join(result["warnings"])
        with CacheStore(path) as cache:
            assert cache.get_items(DEMO_SCOPE, "grades") == before

    def test_the_index_refuses_to_build_but_still_searches(self, tmp_path):
        path = tmp_path / "search.db"
        self._seed_indexed(path)
        self._mark_newer(path)

        with TextIndexStore(path) as store:
            assert store.refuses_writes is not None
            assert "WORSAGA_INDEX_PATH" in store.refuses_writes
            assert store.bind_principal(DEMO_SCOPE, DEMO_USERID) is False

        result = build_text_index(DemoMoodleClient(), index_path=path)
        assert result["files_indexed"] == 0
        assert [
            warning for warning in result["warnings"]
            if "newer Worsaga" in warning
        ]
        # Everything already in it is still searchable.
        assert search_text_index(
            DEMO_SITE, "photosynthesis", index_path=path,
            principal=DEMO_USERID,
        )["index"]["documents"] > 0

    def _seed_indexed(self, path):
        with TextIndexStore(path) as store:
            store.bind_principal(DEMO_SCOPE, DEMO_USERID)
            store.upsert_document(
                DEMO_SCOPE, "1:one", "fp",
                {"course_id": 1, "course_shortname": "BIO101",
                 "file_name": "week1.pdf"},
                [(1, "photosynthesis and respiration")], now=100,
            )


class TestAutosyncRecordGuard:
    """The record is bound opportunistically — install never goes online."""

    def _record(self):
        return json.loads(
            autosync.autosync_record_path().read_text(encoding="utf-8")
        )

    @pytest.fixture(autouse=True)
    def _isolated_record(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            autosync, "autosync_record_path",
            lambda: tmp_path / "autosync.json",
        )
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cache.db"))
        # No live or demo client: the local binding resolves to nothing
        # unless a test passes one explicitly.
        monkeypatch.setattr(autosync, "_local_binding", lambda: (None, ""))

    def _ok(self, stdout=""):
        return subprocess.CompletedProcess(
            args=[], returncode=0, stdout=stdout, stderr="",
        )

    def test_install_stamps_the_record(self, monkeypatch):
        monkeypatch.setattr(autosync.sys, "platform", "win32")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        with patch.object(
            autosync, "_run",
            return_value=self._ok(f'"\\{autosync.WINDOWS_TASK_NAME}"'),
        ):
            result = install_autosync(30, principal=41, site=SITE)
        assert result["installed"] is True
        record = self._record()
        assert record["principal_userid"] == 41
        assert record["site"] == SITE

    def test_same_account_reinstall_succeeds(self, monkeypatch):
        monkeypatch.setattr(autosync.sys, "platform", "win32")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        with patch.object(
            autosync, "_run",
            return_value=self._ok(f'"\\{autosync.WINDOWS_TASK_NAME}"'),
        ):
            install_autosync(30, principal=41, site=SITE)
            result = install_autosync(45, principal=41, site=SITE)
        assert result["installed"] is True
        assert self._record()["interval_minutes"] == 45

    def test_other_account_is_refused_and_changes_nothing(self, monkeypatch):
        monkeypatch.setattr(autosync.sys, "platform", "win32")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        with patch.object(
            autosync, "_run",
            return_value=self._ok(f'"\\{autosync.WINDOWS_TASK_NAME}"'),
        ):
            install_autosync(30, principal=41, site=SITE)

        def _explode(args):
            raise AssertionError("the scheduler must not be touched")

        with patch.object(autosync, "_run", _explode):
            result = install_autosync(45, principal=77, site=SITE)
        assert result["installed"] is False
        assert "41" in result["error"] and "77" in result["error"]
        assert self._record()["interval_minutes"] == 30

    def test_a_different_site_is_not_a_conflict(self, monkeypatch):
        monkeypatch.setattr(autosync.sys, "platform", "win32")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        with patch.object(
            autosync, "_run",
            return_value=self._ok(f'"\\{autosync.WINDOWS_TASK_NAME}"'),
        ):
            install_autosync(30, principal=41, site=SITE)
            result = install_autosync(30, principal=77, site=OTHER_SITE)
        assert result["installed"] is True
        assert self._record()["principal_userid"] == 77
        assert self._record()["site"] == OTHER_SITE

    @pytest.mark.parametrize("respelled", [
        SITE + "/",
        "https://MOODLE.example.edu",
        "https://moodle.example.edu:443",
    ])
    def test_one_moodle_spelled_two_ways_is_still_a_conflict(
        self, monkeypatch, respelled,
    ):
        """The record keeps the site as it was typed when it was written.

        Compared as raw strings, a trailing slash made the same Moodle
        look like another one, the binding was dropped as stale, and a
        second account took over the registration unchallenged.
        """
        monkeypatch.setattr(autosync.sys, "platform", "win32")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        with patch.object(
            autosync, "_run",
            return_value=self._ok(f'"\\{autosync.WINDOWS_TASK_NAME}"'),
        ):
            install_autosync(30, principal=41, site=respelled)

        def _explode(args):
            raise AssertionError("the scheduler must not be touched")

        with patch.object(autosync, "_run", _explode):
            result = install_autosync(45, principal=77, site=SITE)
        assert result["installed"] is False
        assert "41" in result["error"] and "77" in result["error"]
        assert self._record()["interval_minutes"] == 30

    @pytest.mark.parametrize("respelled", [
        SITE + "/", "https://MOODLE.example.edu",
    ])
    def test_a_respelled_site_keeps_its_binding_through_an_offline_install(
        self, monkeypatch, respelled,
    ):
        monkeypatch.setattr(autosync.sys, "platform", "win32")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        with patch.object(
            autosync, "_run",
            return_value=self._ok(f'"\\{autosync.WINDOWS_TASK_NAME}"'),
        ):
            install_autosync(30, principal=41, site=respelled)
            monkeypatch.setattr(
                autosync, "_local_binding", lambda: (None, SITE),
            )
            result = install_autosync(45)
        assert result["installed"] is True
        assert self._record()["principal_userid"] == 41

    def test_site_change_drops_a_stale_binding(self, monkeypatch):
        """Moving to another Moodle must not carry the old user id over."""
        monkeypatch.setattr(autosync.sys, "platform", "win32")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        with patch.object(
            autosync, "_run",
            return_value=self._ok(f'"\\{autosync.WINDOWS_TASK_NAME}"'),
        ):
            install_autosync(30, principal=41, site=SITE)
            # Same machine, new site, identity not verified this run.
            monkeypatch.setattr(
                autosync, "_local_binding", lambda: (None, OTHER_SITE),
            )
            result = install_autosync(45)
        assert result["installed"] is True
        record = self._record()
        assert record["site"] == OTHER_SITE
        assert "principal_userid" not in record

    def test_unverified_install_keeps_a_binding_for_the_same_site(
        self, monkeypatch,
    ):
        monkeypatch.setattr(autosync.sys, "platform", "win32")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        with patch.object(
            autosync, "_run",
            return_value=self._ok(f'"\\{autosync.WINDOWS_TASK_NAME}"'),
        ):
            install_autosync(30, principal=41, site=SITE)
            monkeypatch.setattr(
                autosync, "_local_binding", lambda: (None, SITE),
            )
            result = install_autosync(45)
        assert result["installed"] is True
        record = self._record()
        assert record["principal_userid"] == 41
        assert record["site"] == SITE

    def test_live_install_records_the_site_without_a_principal(
        self, monkeypatch,
    ):
        """The real no-network path: site known from config, id unknown."""
        monkeypatch.setattr(autosync.sys, "platform", "win32")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        monkeypatch.setattr(
            autosync, "_local_binding",
            lambda: (autosync.known_principal(_Principal(0)), SITE),
        )
        with patch.object(
            autosync, "_run",
            return_value=self._ok(f'"\\{autosync.WINDOWS_TASK_NAME}"'),
        ):
            result = install_autosync(30)
        assert result["installed"] is True
        record = self._record()
        assert record["site"] == SITE
        assert "principal_userid" not in record

    def test_live_install_stamps_when_identity_is_known(self, monkeypatch):
        monkeypatch.setattr(autosync.sys, "platform", "win32")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        client = DemoMoodleClient()
        # The real _local_binding, against a client that already knows its
        # own identity — what demo mode and a warmed-up live client both
        # look like. No network is involved in either.
        monkeypatch.setattr(autosync, "_local_binding", _REAL_LOCAL_BINDING)
        monkeypatch.setattr(autosync, "_local_client", lambda: client)
        with patch.object(
            autosync, "_run",
            return_value=self._ok(f'"\\{autosync.WINDOWS_TASK_NAME}"'),
        ):
            result = install_autosync(30)
        assert result["installed"] is True
        record = self._record()
        assert record["principal_userid"] == DEMO_USERID
        assert record["site"] == client.base_url

    def test_legacy_record_adoption_is_announced(self, monkeypatch, caplog):
        monkeypatch.setattr(autosync.sys, "platform", "win32")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)
        with patch.object(
            autosync, "_run",
            return_value=self._ok(f'"\\{autosync.WINDOWS_TASK_NAME}"'),
        ):
            install_autosync(30)
            assert "principal_userid" not in self._record()
            with caplog.at_level(
                logging.WARNING, logger="worsaga.principal",
            ):
                install_autosync(30, principal=41, site=SITE)
        notices = [
            record for record in caplog.records
            if "now bound to Moodle user id" in record.getMessage()
        ]
        assert len(notices) == 1
        assert self._record()["principal_userid"] == 41


class TestRowsStillWaitingToBeKeyedAreAnAccountToo:
    """A deferred migration must not make two accounts look like one.

    While the keying pass waits, one account's rows sit under the bare
    site key — stamped, not yet moved — and a second account can write a
    fresh scope beside them. Those waiting rows are not a scope, so the
    store used to look as if it held the second account alone, and an
    unattributed read handed that account's rows to whoever asked.
    """

    def test_a_waiting_stamped_key_stands_in_as_its_scope(self):
        from worsaga.principal import read_candidates

        fresh = scope_key(SITE, 77)
        assert read_candidates(
            {SITE, fresh}, {SITE: 41, fresh: 77},
        ) == {scope_key(SITE, 41), fresh}

    def test_an_unstamped_legacy_key_is_nobody(self):
        from worsaga.principal import read_candidates

        fresh = scope_key(SITE, 77)
        assert read_candidates({SITE, fresh}, {fresh: 77}) == {fresh}
        assert read_candidates({SITE}, {SITE: None}) == set()

    def test_the_cache_refuses_to_guess_while_the_migration_waits(
        self, tmp_path, monkeypatch, caplog,
    ):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        other = scope_key(SITE, 77)
        defer_the_keying(monkeypatch, CacheStore, "_namespace_rows_locked")
        with CacheStore(path) as cache:
            assert cache.bind_principal(other, 77) is True
            cache.record_change(
                other, "grades", "101:1",
                {"kind": "grade_updated", "title": "Somebody else's"},
                now=500,
            )
            assert cache.read_scope(SITE) is None
            assert len(cache.scopes_for(SITE)) == 2

        with caplog.at_level(logging.WARNING, logger="worsaga.sync"):
            assert get_recent_changes(SITE, cache_path=path, since_ts=0) == []
        assert "more than one Moodle account" in caplog.text
        # Naming the account still answers exactly.
        named = get_recent_changes(
            SITE, cache_path=path, since_ts=0, principal=77,
        )
        assert [event["title"] for event in named] == ["Somebody else's"]

    def test_the_index_refuses_to_guess_while_the_migration_waits(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "search.db"
        TestIndexNamespaceMigration()._seed(path, principal=41)
        other = scope_key(SITE, 77)
        defer_the_keying(
            monkeypatch, TextIndexStore, "_namespace_documents_locked",
        )
        with TextIndexStore(path) as store:
            assert store.bind_principal(other, 77) is True
            store.upsert_document(
                other, "101:theirs", "fp",
                {"course_id": 101, "course_shortname": "ECON101",
                 "file_name": "theirs.pdf"},
                [(1, "comparative advantage")], now=500,
            )
            assert store.read_scope(SITE) is None

        assert search_text_index(
            SITE, "comparative", index_path=path,
        )["hits"] == []
        assert search_text_index(
            SITE, "comparative", index_path=path, principal=77,
        )["hits"]

    def test_one_waiting_account_alone_is_still_one_account(
        self, tmp_path, monkeypatch,
    ):
        """Nothing to guess between, and nothing readable yet either."""
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        defer_the_keying(monkeypatch, CacheStore, "_namespace_rows_locked")
        with CacheStore(path) as cache:
            assert cache.read_scope(SITE) == scope_key(SITE, 41)
        assert get_recent_changes(SITE, cache_path=path, since_ts=0) == []


def _another_opener(store_class, path, migration):
    """Return a call that lets a second process try the keying pass, now.

    A real store object on its own connection, running the real
    migration, and giving up at once if the database is locked — which
    is what the migration does anyway: it defers itself and the store
    opens regardless.
    """
    def _try():
        other = store_class.__new__(store_class)
        other.path = path
        other.refuses_writes = None
        other._is_another_process = True
        other._conn = _REAL_CONNECT(path, isolation_level=None, timeout=0)
        try:
            getattr(other, migration)()
        finally:
            other.close()

    return _try


def _at_statement(position, action, *, after=()):
    """Return a trace callback that runs *action* once, mid-way through.

    At the *position*-th statement the watched connection is about to
    run — counted from the first one, or from the statement after the
    last of the *after* markers, each of which has to go by in order.
    """
    waiting = list(after)
    state = {"count": 0, "fired": False}

    def _trace(statement):
        if state["fired"]:
            return
        if waiting:
            if waiting[0] in statement:
                waiting.pop(0)
            return
        state["count"] += 1
        if state["count"] == position:
            state["fired"] = True
            action()

    return _trace


class TestAKeyingPassThatLandsMidReadNeverPicksTheOtherAccount:
    """Keys, stamps and the pass's own state are one moment or nothing.

    Read in separate statements, a keying pass committing between them
    moved a stamp after the keys had been listed: the legacy key was in
    the list with nothing against it, counted for nobody, and a store
    holding two accounts answered with the second one's rows. Whenever
    the pass lands, the answer has to be the one it is before or after:
    two accounts, so nothing.
    """

    POSITIONS = range(1, 9)

    @pytest.mark.parametrize("position", POSITIONS)
    def test_the_cache(self, tmp_path, monkeypatch, position):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        other = scope_key(SITE, 77)
        with monkeypatch.context() as patched:
            defer_the_keying(patched, CacheStore, "_namespace_rows_locked")
            cache = CacheStore(path)
        with cache:
            assert cache.bind_principal(other, 77) is True
            cache.record_sync_run(other, 400, 500, {})
            assert cache.read_scope(SITE) is None
            cache._conn.set_trace_callback(_at_statement(
                position,
                _another_opener(CacheStore, path, "_namespace_legacy_rows"),
            ))
            assert cache.read_scope(SITE) is None

    @pytest.mark.parametrize("position", POSITIONS)
    def test_the_last_sync_time(self, tmp_path, monkeypatch, position):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        other = scope_key(SITE, 77)
        with monkeypatch.context() as patched:
            defer_the_keying(patched, CacheStore, "_namespace_rows_locked")
            with CacheStore(path) as cache:
                assert cache.bind_principal(other, 77) is True
                cache.record_sync_run(other, 400, 500, {})
        trace = _at_statement(
            position,
            _another_opener(CacheStore, path, "_namespace_legacy_rows"),
        )

        def _watched(*args, **kwargs):
            conn = _REAL_CONNECT(*args, **kwargs)
            conn.set_trace_callback(trace)
            return conn

        with monkeypatch.context() as patched:
            patched.setattr(sqlite3, "connect", _watched)
            assert read_last_sync_at(SITE, path) is None

    @pytest.mark.parametrize("position", POSITIONS)
    def test_the_index(self, tmp_path, monkeypatch, position):
        path = tmp_path / "search.db"
        TestIndexNamespaceMigration()._seed(path, principal=41)
        other = scope_key(SITE, 77)
        with monkeypatch.context() as patched:
            defer_the_keying(
                patched, TextIndexStore, "_namespace_documents_locked",
            )
            store = TextIndexStore(path)
        with store:
            assert store.bind_principal(other, 77) is True
            store.upsert_document(
                other, "101:theirs", "fp",
                {"course_id": 101, "file_name": "theirs.pdf"},
                [(1, "comparative advantage")], now=500,
            )
            assert store.read_scope(SITE) is None
            store._conn.set_trace_callback(_at_statement(
                position, _another_opener(
                    TextIndexStore, path, "_namespace_legacy_documents",
                ),
            ))
            assert store.read_scope(SITE) is None

    def test_the_pass_these_tests_interleave_is_the_real_one(self, tmp_path):
        """The control: left alone, the second opener does migrate."""
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        _another_opener(CacheStore, path, "_namespace_legacy_rows")()
        assert raw_site_keys(path) == {scope_key(SITE, 41)}


def _failing_the_keying_marker_read(monkeypatch):
    """Make reading the keying pass's own marker fail, and nothing else.

    A connection that raises SQLite's "locked" for that one statement,
    which is what a busy file gives a reader. Every other statement runs.
    """
    from worsaga import cache as cache_module
    from worsaga import textindex as index_module

    markers = {
        (cache_module.SCOPE_MIGRATION_META_KEY,),
        (index_module.SCOPE_MIGRATION_META_KEY,),
    }

    class _Connection(sqlite3.Connection):
        def execute(self, sql, parameters=(), /):
            if tuple(parameters) in markers:
                raise sqlite3.OperationalError("database is locked")
            return super().execute(sql, parameters)

    def _connect(*args, **kwargs):
        return _REAL_CONNECT(*args, factory=_Connection, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _connect)


class TestNotKnowingWhetherThePassRanIsNotAnAnswer:
    """ "Could not read the marker" used to be read as "the pass has run".

    Which is the answer that stops a waiting account's legacy key
    standing for it. With one account waiting under its stamp and a
    second already under its scope, a single failed read left the second
    as the only candidate, and its rows were handed to whoever asked.
    """

    def _two_accounts_one_waiting(self, path, store_class, method, monkeypatch):
        other = scope_key(SITE, 77)
        with monkeypatch.context() as patched:
            defer_the_keying(patched, store_class, method)
            with store_class(path) as store:
                assert store.bind_principal(other, 77) is True
                if store_class is CacheStore:
                    store.record_sync_run(other, 400, 500, {})
                else:
                    store.upsert_document(
                        other, "101:theirs", "fp",
                        {"course_id": 101, "file_name": "theirs.pdf"},
                        [(1, "comparative advantage")], now=500,
                    )
                assert store.read_scope(SITE) is None
        return other

    def test_the_cache_raises_rather_than_choosing(self, tmp_path, monkeypatch):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        self._two_accounts_one_waiting(
            path, CacheStore, "_namespace_rows_locked", monkeypatch,
        )
        defer_the_keying(monkeypatch, CacheStore, "_namespace_rows_locked")
        _failing_the_keying_marker_read(monkeypatch)
        with CacheStore(path) as cache:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                cache.read_scope(SITE)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                cache.scopes_for(SITE)

    def test_the_status_reader_says_unknown(self, tmp_path, monkeypatch):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        self._two_accounts_one_waiting(
            path, CacheStore, "_namespace_rows_locked", monkeypatch,
        )
        assert read_last_sync_at(SITE, path) is None
        _failing_the_keying_marker_read(monkeypatch)
        # Still nothing: and above all not the other account's 500.
        assert read_last_sync_at(SITE, path) is None

    def test_the_index_raises_rather_than_choosing(self, tmp_path, monkeypatch):
        path = tmp_path / "search.db"
        TestIndexNamespaceMigration()._seed(path, principal=41)
        self._two_accounts_one_waiting(
            path, TextIndexStore, "_namespace_documents_locked", monkeypatch,
        )
        defer_the_keying(
            monkeypatch, TextIndexStore, "_namespace_documents_locked",
        )
        _failing_the_keying_marker_read(monkeypatch)
        with TextIndexStore(path) as store:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                store.read_scope(SITE)

    def test_the_failure_these_tests_inject_is_only_that_read(
        self, tmp_path, monkeypatch,
    ):
        """The control: an ordinary store opens, writes and reads under it."""
        _failing_the_keying_marker_read(monkeypatch)
        scope = scope_key(SITE, 41)
        with CacheStore(tmp_path / "cache.db") as cache:
            assert cache.bind_principal(scope, 41) is True
            cache.record_sync_run(scope, 1, 2, {})
            assert cache.last_sync_at(scope) == 2


class TestAStampLeftBehindIsNotAnAccountForEver:
    """Only while the keying pass is waiting does a legacy stamp count.

    Afterwards whatever is still under a legacy key was left there on
    purpose and is read by nothing. Its stamp went on standing in for an
    account all the same, so a store with one account in it looked like
    a store with two and every offline read came back empty.
    """

    def test_the_index(self, tmp_path):
        path = tmp_path / "search.db"
        with TextIndexStore(path) as store:
            store.bind_principal(scope_key(SITE, 77), 77)
            store.upsert_document(
                scope_key(SITE, 77), "101:theirs", "fp",
                {"course_id": 101, "file_name": "theirs.pdf"},
                [(1, "comparative advantage")], now=500,
            )
        # The keying pass has run. What follows is what it leaves when a
        # course had been rebuilt in full: the older copy, stamp kept.
        TestIndexNamespaceMigration()._seed(path, principal=41)

        with TextIndexStore(path) as store:
            assert store.quarantined_scopes() == [SITE]
            assert store.scopes_for(SITE) == [scope_key(SITE, 77)]
            assert store.read_scope(SITE) == scope_key(SITE, 77)
        assert search_text_index(SITE, "comparative", index_path=path)["hits"]
        assert search_text_index(SITE, "elasticity", index_path=path)[
            "hits"
        ] == []

    def test_the_cache_and_its_last_sync_time(self, tmp_path):
        path = tmp_path / "cache.db"
        scope = scope_key(SITE, 77)
        with CacheStore(path) as cache:
            cache.bind_principal(scope, 77)
            cache.record_sync_run(scope, 400, 500, {})
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, '41')",
                (principal_meta_key(SITE),),
            )
            conn.execute(
                "INSERT INTO sync_runs (site, started_at, finished_at,"
                " summary) VALUES (?, 90, 100, '{}')", (SITE,),
            )
        finally:
            conn.close()

        with CacheStore(path) as cache:
            assert cache.scopes_for(SITE) == [scope]
            assert cache.read_scope(SITE) == scope
        assert read_last_sync_at(SITE, path) == 500


class TestPurgingAnAccountTakesItsWaitingRowsToo:
    """A purge during a deferred keying pass used to be undone by it.

    The account's older rows were still under the bare site key, stamped
    and not yet moved. The purge deleted what was under the scope and
    left those, and the pass then filed every one of them under the
    scope it had just emptied.
    """

    def test_the_index(self, tmp_path, monkeypatch):
        path = tmp_path / "search.db"
        scope = scope_key(SITE, 41)
        _legacy_index(path)
        client = _CourseFilesClient()
        del client.files[101]["week2.txt"]
        with monkeypatch.context() as patched:
            defer_the_keying(
                patched, TextIndexStore, "_namespace_documents_locked",
            )
            build_text_index(client, index_path=path)
            with TextIndexStore(path) as store:
                # Two rebuilt under the scope, three older ones waiting.
                assert store.purge_scope(scope) == 5

        # The pass lands now, with nothing left for it to bring back.
        for word in ("elasticity", "marginal", "binary"):
            assert _hits(path, word) == []
        with TextIndexStore(path) as store:
            assert store.known_scopes() == set()
        conn = sqlite3.connect(path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0] == 0
        finally:
            conn.close()

    def test_documents_nobody_is_named_for_are_not_this_account_s_to_purge(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "search.db"
        _legacy_index(path, stamped=False)
        with TextIndexStore(path) as store:
            assert store.purge_scope(scope_key(SITE, 41)) == 0
            assert store.quarantined_scopes() == [SITE]
        assert raw_site_keys(path, "documents") == {SITE}

    def test_another_account_s_waiting_documents_are_left(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "search.db"
        _legacy_index(path)
        with monkeypatch.context() as patched:
            defer_the_keying(
                patched, TextIndexStore, "_namespace_documents_locked",
            )
            with TextIndexStore(path) as store:
                assert store.purge_scope(scope_key(SITE, 77)) == 0
                assert store.purge_scope(scope_key(OTHER_SITE, 41)) == 0
        assert _hits(path, "elasticity")

    def test_the_cache(self, tmp_path, monkeypatch):
        path = tmp_path / "cache.db"
        scope = scope_key(SITE, 41)
        seed_legacy_cache(path, principal=41)
        with monkeypatch.context() as patched:
            defer_the_keying(patched, CacheStore, "_namespace_rows_locked")
            with CacheStore(path) as cache:
                assert cache.bind_principal(scope, 41) is True
                cache.record_sync_run(scope, 400, 500, {})
                # One run under the scope, four older rows waiting.
                assert cache.purge_scope(scope) == 5

        with CacheStore(path) as cache:
            assert cache.known_scopes() == set()
        for table in ("items", "changes", "category_syncs", "sync_runs"):
            assert raw_site_keys(path, table) == set()
        assert get_recent_changes(
            SITE, cache_path=path, since_ts=0, principal=41,
        ) == []

    def test_the_cache_leaves_another_account_s_waiting_rows(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "cache.db"
        seed_legacy_cache(path, principal=41)
        with monkeypatch.context() as patched:
            defer_the_keying(patched, CacheStore, "_namespace_rows_locked")
            with CacheStore(path) as cache:
                assert cache.purge_scope(scope_key(SITE, 77)) == 0
        assert get_recent_changes(
            SITE, cache_path=path, since_ts=0, principal=41,
        )


class _CourseFilesClient:
    """An offline Moodle offering two courses of text files to index."""

    base_url = SITE

    def __init__(self, userid=41):
        self.verified_userid = userid
        self.files = {
            101: {
                "week1.txt": b"Elasticity of demand and supply.",
                "week2.txt": b"Marginal utility and indifference curves.",
            },
            102: {"lecture1.txt": b"Binary search trees and heaps."},
        }
        self.failing_courses = set()
        self.failing_files = set()
        self.crash_on = None
        self.requests = []

    def get_courses(self):
        self.requests.append("courses")
        return [
            {"id": 101, "shortname": "ECON101"},
            {"id": 102, "shortname": "CS210"},
        ]

    def get_course_contents(self, course_id):
        self.requests.append(f"contents:{course_id}")
        if course_id in self.failing_courses:
            raise OSError("network down")
        return [
            {"id": course_id * 10 + week, "section": week,
             "name": f"Week {week}",
             "modules": [{
                 "id": course_id * 100 + week, "name": name,
                 "modname": "resource",
                 "contents": [{
                     "type": "file", "filename": name, "filepath": "/",
                     "fileurl": f"{self.base_url}/pluginfile.php/{name}",
                     "filesize": len(data), "timemodified": 1000,
                 }],
             }]}
            for week, (name, data) in enumerate(
                sorted(self.files[course_id].items()), start=1,
            )
        ]

    def download_file(self, fileurl):
        name = fileurl.rsplit("/", 1)[-1]
        self.requests.append(f"download:{name}")
        if name == self.crash_on:
            raise RuntimeError("the process died here")
        if name in self.failing_files:
            raise DownloadError("http_error", f"could not fetch {name}")
        for files in self.files.values():
            if name in files:
                return files[name]
        raise AssertionError(f"unexpected download: {name}")


def _docx(text):
    """Return the bytes of a minimal DOCX whose body is *text*."""
    import io
    import zipfile

    body = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/'
        'wordprocessingml/2006/main"><w:body><w:p><w:r>'
        f"<w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", body)
    return buffer.getvalue()


def _legacy_index(path, *, stamped=True, client=None):
    """Build a real index, then put it back in the layout 0.8.2 left.

    Built by the real build so the document keys are exactly the ones a
    later build computes; then the rows go back under the bare site key,
    the stamp with them, and the keying marker is removed.
    """
    build_text_index(client or _CourseFilesClient(), index_path=path)
    scope = scope_key(SITE, 41)
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("UPDATE documents SET site = ? WHERE site = ?", (SITE, scope))
        conn.execute(
            "DELETE FROM meta WHERE key IN (?, 'store_scope_namespaced')",
            (principal_meta_key(scope),),
        )
        if stamped:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, '41')",
                (principal_meta_key(SITE),),
            )
    finally:
        conn.close()
    assert raw_site_keys(path, "documents") == {SITE}


def _hits(path, query, principal=41):
    return search_text_index(
        SITE, query, index_path=path, principal=principal,
    )["hits"]


class TestOnlyAFinishedCourseSupersedesItsOlderDocuments:
    """What a build did not finish, it says nothing about.

    A build that runs while the keying migration is still waiting writes
    under the account's own key, beside the older documents that have not
    been moved yet. For a course it rebuilt in full, those older documents
    are a stale copy and must stay out of search. For everything else they
    are all the index has, and hiding them — on the strength of a scope
    that merely exists — threw away documents nothing had replaced.

    Every test here withdraws ``week2.txt`` from ECON101 before the build,
    so "stale" has something to mean: that text must never come back for a
    course that was rebuilt in full.
    """

    def _deferred_build(self, path, monkeypatch, *, dies=None, **build):
        """Run one build while the keying pass cannot land; then let it.

        Returns the build's result. A build that raises fails the test,
        unless the test says the build is meant to die and with what
        (*dies*, matched against the message): a builder that crashed
        for some other reason must not go on to satisfy assertions about
        what a finished one left behind.
        """
        _legacy_index(path)
        client = build.pop("client", None) or _CourseFilesClient()
        del client.files[101]["week2.txt"]
        defer_the_keying(
            monkeypatch, TextIndexStore, "_namespace_documents_locked",
        )
        try:
            if dies is not None:
                with pytest.raises(RuntimeError, match=dies):
                    build_text_index(client, index_path=path, **build)
                return None
            result = build_text_index(client, index_path=path, **build)
        finally:
            monkeypatch.undo()
        assert isinstance(result, dict) and "outcome" in result
        return result

    def test_a_course_filter_leaves_the_other_course_searchable(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "search.db"
        result = self._deferred_build(path, monkeypatch, course_id=101)

        assert result["outcome"] == "success"
        assert [c["course_shortname"] for c in result["courses"]] == ["ECON101"]
        # CS210 was never looked at: its documents are adopted, not hidden.
        assert _hits(path, "binary")
        # ECON101 was rebuilt in full: current text in, withdrawn text out.
        assert _hits(path, "elasticity")
        assert _hits(path, "marginal") == []
        with TextIndexStore(path) as store:
            assert store.quarantined_scopes() == [SITE]
            assert store.stats(scope_key(SITE, 41))["documents"] == 2

    def test_a_week_filter_proves_nothing_about_any_course(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "search.db"
        result = self._deferred_build(
            path, monkeypatch, course_id=101, week=1,
        )

        assert result["outcome"] == "success"
        assert _hits(path, "binary")
        assert _hits(path, "elasticity")
        # Not reconciled yet, exactly as after an ordinary upgrade...
        assert _hits(path, "marginal")
        with TextIndexStore(path) as store:
            assert store.quarantined_scopes() == []
            assert store.stats(scope_key(SITE, 41))["documents"] == 3

        # ...and the next whole-course build is what removes it.
        client = _CourseFilesClient()
        del client.files[101]["week2.txt"]
        result = build_text_index(client, index_path=path)
        assert result["files_removed"] == 1
        assert _hits(path, "marginal") == []

    def test_a_file_that_could_not_be_read_leaves_its_course_unfinished(
        self, tmp_path, monkeypatch,
    ):
        """Stored as an empty document, it made the course look complete.

        The older, readable copy was then left behind as stale, and what
        replaced it in search was nothing.
        """
        path = tmp_path / "search.db"
        client = _CourseFilesClient()
        client.files[101]["notes.docx"] = _docx("Scarcity and opportunity cost.")
        _legacy_index(path, client=client)
        del client.files[101]["week2.txt"]
        client.files[101]["notes.docx"] = b"truncated in transit"
        defer_the_keying(
            monkeypatch, TextIndexStore, "_namespace_documents_locked",
        )
        result = build_text_index(client, index_path=path)
        monkeypatch.undo()

        assert result["files_failed"] == 1
        assert result["outcome"] == "success"
        # ECON101 was not finished, so its older documents are adopted:
        # the copy that could be read is still the one search finds.
        assert _hits(path, "scarcity")
        assert _hits(path, "elasticity")
        # CS210 was, and is untouched by any of this.
        assert _hits(path, "binary")

    def test_a_failure_that_is_only_remembered_still_leaves_it_unfinished(
        self, tmp_path, monkeypatch,
    ):
        """Not downloading the file again is not the same as having it."""
        path = tmp_path / "search.db"
        client = _CourseFilesClient()
        client.files[101]["notes.docx"] = _docx("Scarcity and opportunity cost.")
        _legacy_index(path, client=client)
        client.files[101]["notes.docx"] = b"truncated in transit"
        defer_the_keying(
            monkeypatch, TextIndexStore, "_namespace_documents_locked",
        )
        build_text_index(client, index_path=path)
        client.requests.clear()
        again = build_text_index(client, index_path=path)
        monkeypatch.undo()

        assert again["files_failed"] == 1
        assert "download:notes.docx" not in client.requests
        # Adopted, because ECON101 was never recorded as rebuilt in full.
        assert _hits(path, "scarcity")
        assert _hits(path, "elasticity")

    @pytest.mark.parametrize("position", range(1, 13))
    def test_a_pass_landing_mid_reconciliation_brings_nothing_back(
        self, tmp_path, monkeypatch, position,
    ):
        """Looking, deleting and saying "rebuilt" are one step or none.

        Another opener tries the keying pass at each statement after
        the build has written and committed ECON101's one remaining
        file. Whichever side of the reconciliation it lands on, the
        withdrawn file's text stays out of search.
        """
        path = tmp_path / "search.db"
        _legacy_index(path)
        client = _CourseFilesClient()
        del client.files[101]["week2.txt"]
        real = TextIndexStore._namespace_documents_locked

        def _busy_for_this_process(self):
            if getattr(self, "_is_another_process", False):
                return real(self)
            raise sqlite3.OperationalError("database is locked")

        trace = _at_statement(
            position,
            _another_opener(
                TextIndexStore, path, "_namespace_legacy_documents",
            ),
            after=("INSERT INTO documents", "COMMIT"),
        )

        def _watched(*args, **kwargs):
            conn = _REAL_CONNECT(*args, **kwargs)
            conn.set_trace_callback(trace)
            return conn

        with monkeypatch.context() as patched:
            patched.setattr(
                TextIndexStore, "_namespace_documents_locked",
                _busy_for_this_process,
            )
            patched.setattr(sqlite3, "connect", _watched)
            result = build_text_index(client, index_path=path, course_id=101)

        assert result["outcome"] == "success"
        assert _hits(path, "marginal") == []
        assert _hits(path, "elasticity")
        assert _hits(path, "binary")

    @pytest.mark.parametrize("recorded", [
        '"101"', "true", "101", '{"101": 1}', "[true]", "[101.0]",
        '["101"]', '[101, "102"]', "[[101]]", "null", "not json", "",
    ])
    def test_a_record_that_is_not_a_list_of_course_ids_is_no_record(
        self, tmp_path, recorded,
    ):
        """It decides which documents are left behind, so it is read strictly."""
        path = tmp_path / "search.db"
        scope = scope_key(SITE, 41)
        with TextIndexStore(path) as store:
            store._set_meta(f"rebuilt_courses:{scope}", recorded)
            assert store._rebuilt_courses(scope) == set()
            store._set_meta(f"rebuilt_courses:{scope}", "[101, 102]")
            assert store._rebuilt_courses(scope) == {101, 102}

    def test_a_malformed_record_hides_no_course(self, tmp_path, monkeypatch):
        """The JSON string "11" used to read as course 1, twice over."""
        path = tmp_path / "search.db"
        scope = scope_key(SITE, 41)
        TestIndexNamespaceMigration()._seed(path, principal=41)
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute("UPDATE documents SET course_id = 1")
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                (f"rebuilt_courses:{scope}", '"11"'),
            )
        finally:
            conn.close()
        with TextIndexStore(path) as store:
            assert store.quarantined_scopes() == []
            assert store.stats(scope)["documents"] == 1

    def test_two_builds_finishing_at_once_both_keep_their_claim(
        self, tmp_path, monkeypatch,
    ):
        """The record is read, added to and written back under one lock."""
        path = tmp_path / "search.db"
        scope = scope_key(SITE, 41)
        _legacy_index(path)
        with monkeypatch.context() as patched:
            defer_the_keying(
                patched, TextIndexStore, "_namespace_documents_locked",
            )
            first = TextIndexStore(path)
            second = TextIndexStore(path)
        turns = []

        def _the_other_build():
            # Between the first build reading the record and writing it.
            try:
                second.record_course_rebuilt(scope, 102)
                turns.append("recorded")
            except sqlite3.OperationalError:
                turns.append("locked out")

        with first, second:
            second._conn.execute("PRAGMA busy_timeout = 0")
            first._conn.set_trace_callback(_at_statement(
                2, _the_other_build, after=("SELECT value FROM meta",),
            ))
            first.record_course_rebuilt(scope, 101)
            first._conn.set_trace_callback(None)
            assert turns, "the second build never got its turn"
            if turns == ["locked out"]:
                # Which, with a real wait instead of none, is "went second".
                second.record_course_rebuilt(scope, 102)
            assert first._rebuilt_courses(scope) == {101, 102}

    def test_a_build_that_ran_out_of_budget_hides_nothing_it_did_not_fetch(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "search.db"
        client = _CourseFilesClient()
        # Keep both ECON101 files on offer so the budget stops mid-course.
        _legacy_index(path)
        defer_the_keying(
            monkeypatch, TextIndexStore, "_namespace_documents_locked",
        )
        result = build_text_index(client, index_path=path, max_files=1)
        monkeypatch.undo()

        assert result["budget_exhausted"] is True
        assert result["files_indexed"] == 1
        for query in ("elasticity", "marginal", "binary"):
            assert _hits(path, query), query
        with TextIndexStore(path) as store:
            assert store.quarantined_scopes() == []

    def test_a_course_whose_fetch_failed_keeps_its_older_documents(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "search.db"
        client = _CourseFilesClient()
        client.failing_courses = {102}
        result = self._deferred_build(path, monkeypatch, client=client)

        assert result["outcome"] == "partial"
        assert _hits(path, "binary")
        assert _hits(path, "elasticity")
        assert _hits(path, "marginal") == []

    def test_a_course_with_a_failed_download_keeps_its_older_documents(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "search.db"
        client = _CourseFilesClient()
        client.failing_files = {"week1.txt"}
        result = self._deferred_build(path, monkeypatch, client=client)

        assert result["files_failed"] == 1
        # The only copy of week1 the index has is the older one.
        assert _hits(path, "elasticity")
        assert _hits(path, "binary")

    def test_a_build_that_died_halfway_covers_only_what_it_finished(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "search.db"
        client = _CourseFilesClient()
        client.crash_on = "lecture1.txt"
        self._deferred_build(
            path, monkeypatch, client=client, dies="the process died here",
        )

        assert _hits(path, "binary")
        assert _hits(path, "elasticity")
        assert _hits(path, "marginal") == []

    def test_a_stamp_and_nothing_else_supersedes_nothing(
        self, tmp_path, monkeypatch,
    ):
        """A build that got as far as binding the account, and no further."""
        path = tmp_path / "search.db"
        _legacy_index(path)
        defer_the_keying(
            monkeypatch, TextIndexStore, "_namespace_documents_locked",
        )
        with TextIndexStore(path) as store:
            assert store.bind_principal(scope_key(SITE, 41), 41) is True
        monkeypatch.undo()

        for query in ("elasticity", "marginal", "binary"):
            assert _hits(path, query), query
        with TextIndexStore(path) as store:
            assert store.quarantined_scopes() == []

    def test_a_whole_build_still_keeps_withdrawn_material_out(
        self, tmp_path, monkeypatch,
    ):
        """The case the supersession rule exists for, through a real build."""
        path = tmp_path / "search.db"
        result = self._deferred_build(path, monkeypatch)

        assert result["outcome"] == "success"
        assert _hits(path, "marginal") == []
        assert _hits(path, "elasticity") and _hits(path, "binary")
        with TextIndexStore(path) as store:
            assert store.quarantined_scopes() == [SITE]
            # The older copy is still there, unread, and removable.
            assert store.purge_scope(SITE) == 3

    def test_the_evidence_is_spent_once_the_migration_has_run(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "search.db"
        self._deferred_build(path, monkeypatch)

        def _records():
            conn = sqlite3.connect(path)
            try:
                return [
                    key for (key,) in conn.execute("SELECT key FROM meta")
                    if key.startswith("rebuilt_courses:")
                ]
            finally:
                conn.close()

        assert len(_records()) == 1
        with TextIndexStore(path):
            pass
        assert _records() == []
        # An ordinary build, with nothing waiting, records nothing.
        build_text_index(_CourseFilesClient(), index_path=path)
        assert _records() == []

    def test_a_keying_pass_that_was_only_delayed_lands_before_the_build(
        self, tmp_path, monkeypatch,
    ):
        """The build retries it rather than fetching every file again.

        A deferral is usually a contended write that has cleared by the
        time a build is ready to write. Left waiting, the build finds
        nothing under the account's key and downloads the whole index a
        second time from somebody else's server.
        """
        path = tmp_path / "search.db"
        _legacy_index(path)
        real = TextIndexStore._namespace_documents_locked
        attempts = []

        def _busy_once(self):
            attempts.append(1)
            if len(attempts) == 1:
                raise sqlite3.OperationalError("database is locked")
            return real(self)

        monkeypatch.setattr(
            TextIndexStore, "_namespace_documents_locked", _busy_once,
        )
        client = _CourseFilesClient()
        result = build_text_index(client, index_path=path)

        assert len(attempts) == 2
        assert result["files_unchanged"] == 3
        assert result["files_indexed"] == 0
        assert not [r for r in client.requests if r.startswith("download:")]
        assert raw_site_keys(path, "documents") == {scope_key(SITE, 41)}


class TestTheKeyingPassComparesKeysAsTheyAreWrittenNow:
    """An older index stored document keys exactly as they were built.

    A build since then stores the same file under a sanitized key. Joined
    as they stood, the older document and its replacement looked like two
    different files, and the keying pass kept both.
    """

    #: Shaped like a Moodle token; assembled so the literal is not here.
    NAME = "6c5b4a39" * 4 + ".txt"

    def test_one_file_is_one_document_after_the_pass(
        self, tmp_path, monkeypatch,
    ):
        from worsaga.cache import sanitize_key
        from worsaga.redact import remember_secret

        remember_secret(self.NAME[:32])
        path = tmp_path / "search.db"
        client = _CourseFilesClient()
        client.files[102] = {self.NAME: b"Binary search trees and heaps."}
        build_text_index(client, index_path=path)
        scope = scope_key(SITE, 41)
        raw_key = f"102:10201:{self.NAME}:/|/pluginfile.php/{self.NAME}"
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            # Back to the layout 0.8.2 left: the bare site key, its stamp,
            # no keying marker, and this one document under its raw key.
            assert conn.execute(
                "UPDATE documents SET doc_key = ? WHERE doc_key = ?",
                (raw_key, sanitize_key(raw_key)),
            ).rowcount == 1
            conn.execute(
                "UPDATE documents SET site = ? WHERE site = ?", (SITE, scope),
            )
            conn.execute(
                "DELETE FROM meta WHERE key IN (?, 'store_scope_namespaced')",
                (principal_meta_key(scope),),
            )
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, '41')",
                (principal_meta_key(SITE),),
            )
        finally:
            conn.close()

        # A week-scoped build while the pass cannot land: it writes the
        # file again under the account's key and proves nothing about
        # the course, so the older documents are adopted, not left.
        defer_the_keying(
            monkeypatch, TextIndexStore, "_namespace_documents_locked",
        )
        result = build_text_index(
            client, index_path=path, course_id=102, week=1,
        )
        monkeypatch.undo()
        assert result["files_indexed"] == 1

        hits = _hits(path, "binary")
        assert len(hits) == 1
        with TextIndexStore(path) as store:
            assert store.quarantined_scopes() == []
            assert store.stats(scope)["documents"] == 3
        assert self.NAME[:32].encode() not in path.read_bytes()


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestEveryIndexLayout:
    """Reads and builds against each shape of index a user can have."""

    def _newer(self, path, *, with_tables):
        if with_tables:
            build_text_index(_CourseFilesClient(), index_path=path)
            conn = sqlite3.connect(path, isolation_level=None)
            try:
                conn.execute(
                    "UPDATE meta SET value = '99' WHERE key = 'schema_version'",
                )
            finally:
                conn.close()
            return
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("CREATE TABLE segments_v99 (id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO meta VALUES ('schema_version', '99')")
        finally:
            conn.close()

    def test_an_index_that_does_not_exist_yet(self, tmp_path):
        path = tmp_path / "not-yet" / "search.db"
        client = _CourseFilesClient()
        result = build_text_index(client, index_path=path)
        assert result["outcome"] == "success"
        assert result["write_refused"] is False
        assert result["files_indexed"] == 3
        assert _hits(path, "binary", principal=None)

    def test_an_index_0_8_2_wrote_is_adopted_and_nothing_is_refetched(
        self, tmp_path,
    ):
        path = tmp_path / "search.db"
        _legacy_index(path)
        # Offline, with no account named: the single owner is found.
        assert _hits(path, "binary", principal=None)
        client = _CourseFilesClient()
        result = build_text_index(client, index_path=path)
        assert result["outcome"] == "success"
        assert (result["files_unchanged"], result["files_indexed"]) == (3, 0)
        assert not [r for r in client.requests if r.startswith("download:")]

    def test_an_index_with_no_account_stamp_is_quarantined_and_rebuilt(
        self, tmp_path,
    ):
        path = tmp_path / "search.db"
        _legacy_index(path, stamped=False)
        for principal in (None, 41, 77):
            assert _hits(path, "binary", principal=principal) == []
        result = build_text_index(_CourseFilesClient(), index_path=path)
        assert result["outcome"] == "success"
        assert result["files_indexed"] == 3
        assert _hits(path, "binary")
        with TextIndexStore(path) as store:
            assert store.quarantined_scopes() == [SITE]

    def test_an_index_whose_migration_is_waiting_still_builds_and_searches(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "search.db"
        _legacy_index(path)
        defer_the_keying(
            monkeypatch, TextIndexStore, "_namespace_documents_locked",
        )
        # Waiting rows are under a key no search builds: empty, not wrong.
        assert _hits(path, "binary") == []
        result = build_text_index(_CourseFilesClient(), index_path=path)
        assert result["outcome"] == "success"
        assert result["files_indexed"] == 3
        assert _hits(path, "binary")

    @pytest.mark.parametrize("with_tables", [True, False])
    def test_an_index_from_a_newer_worsaga_is_opened_and_left_alone(
        self, tmp_path, with_tables,
    ):
        path = tmp_path / "search.db"
        self._newer(path, with_tables=with_tables)
        digest = _digest(path)

        with TextIndexStore(path) as store:
            assert "newer Worsaga" in store.refuses_writes
            for call in (
                lambda: store.upsert_document(
                    scope_key(SITE, 41), "k", "fp", {}, [(1, "text")],
                ),
                lambda: store.delete_missing(scope_key(SITE, 41), 101, set()),
                lambda: store.purge_scope(scope_key(SITE, 41)),
                lambda: store.record_course_rebuilt(scope_key(SITE, 41), 101),
            ):
                with pytest.raises(TextIndexError) as exc:
                    call()
                assert "newer Worsaga" in str(exc.value)
            assert store.bind_principal(scope_key(SITE, 41), 41) is False

        assert _digest(path) == digest

    @pytest.mark.parametrize("with_tables", [True, False])
    def test_a_build_against_a_newer_index_makes_no_request(
        self, tmp_path, with_tables,
    ):
        path = tmp_path / "search.db"
        self._newer(path, with_tables=with_tables)
        digest = _digest(path)

        client = _CourseFilesClient()
        # An unknown course would be a ValueError once the course list had
        # been fetched; it must not get that far.
        result = build_text_index(client, course_id=999, index_path=path)

        assert client.requests == []
        assert result["outcome"] == "failed"
        assert result["failure_reason"] == "write_refused"
        assert result["write_refused"] is True
        assert result["files_indexed"] == 0
        assert [w for w in result["warnings"] if "newer Worsaga" in w]
        assert _digest(path) == digest

    def test_a_newer_index_with_today_s_tables_still_searches(self, tmp_path):
        path = tmp_path / "search.db"
        self._newer(path, with_tables=True)
        digest = _digest(path)
        assert _hits(path, "binary")
        assert _hits(path, "binary", principal=None)
        assert _digest(path) == digest

    def test_a_newer_index_without_them_says_so_instead_of_crashing(
        self, tmp_path,
    ):
        path = tmp_path / "search.db"
        self._newer(path, with_tables=False)
        digest = _digest(path)
        with pytest.raises(TextIndexError) as exc:
            search_text_index(SITE, "binary", index_path=path)
        assert "newer Worsaga" in str(exc.value)
        assert "WORSAGA_INDEX_PATH" in str(exc.value)
        assert _digest(path) == digest


class TestEveryCacheLayout:
    """Reads and syncs against each shape of cache a user can have."""

    def _synced(self, path):
        result = run_sync(DemoMoodleClient(), cache_path=path)
        assert result["outcome"] == "success"
        return result["synced_at"]

    def _as_legacy(self, path, *, stamped):
        """Put a cache this build wrote back in the layout 0.8.2 left."""
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            for table in ("items", "changes", "category_syncs", "sync_runs"):
                conn.execute(
                    f"UPDATE {table} SET site = ? WHERE site = ?",
                    (DEMO_SITE, DEMO_SCOPE),
                )
            conn.execute(
                "DELETE FROM meta WHERE key IN (?, 'store_scope_namespaced')",
                (principal_meta_key(DEMO_SCOPE),),
            )
            if stamped:
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?)",
                    (principal_meta_key(DEMO_SITE), str(DEMO_USERID)),
                )
            conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES (?, 'files', 'k', 'new_file', ?, ?)",
                (DEMO_SITE, json.dumps({"kind": "new_file", "title": "Old"}),
                 1_700_000_000),
            )
        finally:
            conn.close()

    def _titles(self, path, principal=None):
        return [
            event.get("title") for event in get_recent_changes(
                DEMO_SITE, cache_path=path, since_ts=0, principal=principal,
            )
        ]

    def test_a_cache_that_does_not_exist_yet(self, tmp_path):
        path = tmp_path / "not-yet" / "cache.db"
        assert read_last_sync_at(DEMO_SITE, path) is None
        assert not path.parent.exists()
        synced_at = self._synced(path)
        assert read_last_sync_at(DEMO_SITE, path) >= synced_at
        assert self._titles(path) == []

    def test_a_cache_0_8_2_wrote_is_adopted_without_a_new_baseline(
        self, tmp_path,
    ):
        path = tmp_path / "cache.db"
        synced_at = self._synced(path)
        self._as_legacy(path, stamped=True)

        # Read-only, before anything has re-keyed it.
        assert read_last_sync_at(DEMO_SITE, path) >= synced_at
        assert read_last_sync_at(
            DEMO_SITE, path, principal=DEMO_USERID,
        ) >= synced_at
        assert read_last_sync_at(DEMO_SITE, path, principal=77) is None

        assert self._titles(path) == ["Old"]
        result = run_sync(DemoMoodleClient(), cache_path=path)
        assert result["outcome"] == "success"
        assert result["changes"] == []
        assert not any(
            stats["baseline"] for stats in result["categories"].values()
        )

    def test_a_cache_with_no_account_stamp_is_quarantined_and_resynced(
        self, tmp_path,
    ):
        path = tmp_path / "cache.db"
        synced_at = self._synced(path)
        self._as_legacy(path, stamped=False)

        # Not judged yet, and all the cache has: the status line survives
        # the upgrade until something opens the cache for writing.
        assert read_last_sync_at(DEMO_SITE, path) >= synced_at
        assert read_last_sync_at(
            DEMO_SITE, path, principal=DEMO_USERID,
        ) is None

        assert self._titles(path) == []
        assert self._titles(path, principal=DEMO_USERID) == []
        assert read_last_sync_at(DEMO_SITE, path) is None
        result = run_sync(DemoMoodleClient(), cache_path=path)
        assert result["outcome"] == "success"
        assert all(
            stats["baseline"] for stats in result["categories"].values()
        )
        with CacheStore(path) as cache:
            assert cache.quarantined_scopes() == [DEMO_SITE]

    def test_a_cache_whose_migration_is_waiting_still_syncs_then_merges(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "cache.db"
        self._synced(path)
        self._as_legacy(path, stamped=True)

        defer_the_keying(monkeypatch, CacheStore, "_namespace_rows_locked")
        assert self._titles(path) == []
        result = run_sync(DemoMoodleClient(), cache_path=path)
        assert result["outcome"] == "success"
        assert raw_site_keys(path) == {DEMO_SITE, DEMO_SCOPE}
        monkeypatch.undo()

        assert self._titles(path) == ["Old"]
        assert raw_site_keys(path) == {DEMO_SCOPE}
        with CacheStore(path) as cache:
            assert cache.quarantined_scopes() == []

    def test_a_cache_from_a_newer_worsaga_with_today_s_tables(self, tmp_path):
        path = tmp_path / "cache.db"
        synced_at = self._synced(path)
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute(
                "UPDATE meta SET value = '99' WHERE key = 'schema_version'",
            )
        finally:
            conn.close()
        digest = _digest(path)

        assert self._titles(path) == []
        assert read_last_sync_at(DEMO_SITE, path) >= synced_at
        result = run_sync(DemoMoodleClient(), cache_path=path)
        assert (result["outcome"], result["write_refused"]) == ("failed", True)
        assert _digest(path) == digest

    def test_a_cache_from_a_newer_worsaga_without_them(self, tmp_path):
        from worsaga.cache import StoreRefusedError

        path = tmp_path / "cache.db"
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("CREATE TABLE entries_v99 (id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO meta VALUES ('schema_version', '99')")
        finally:
            conn.close()
        digest = _digest(path)

        assert read_last_sync_at(DEMO_SITE, path) is None
        with pytest.raises(StoreRefusedError) as exc:
            get_recent_changes(DEMO_SITE, cache_path=path, since_ts=0)
        assert "newer Worsaga" in str(exc.value)
        result = run_sync(DemoMoodleClient(), cache_path=path)
        assert (result["outcome"], result["write_refused"]) == ("failed", True)
        assert _digest(path) == digest
