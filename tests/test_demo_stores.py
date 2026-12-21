"""Demo mode keeps its fabricated rows out of the user's real stores.

A demo sync writes invented courses, deadlines and grades into a real
SQLite database. These tests pin where that database is: a sibling of
the configured cache, never the cache itself, and the same file for
every demo reader and writer.

The paths are spelled out rather than taken from the helper under test,
so the tests say where the file has to be and not merely that two calls
to one function agree.
"""

import json
import sqlite3
import time

import pytest

from worsaga.cache import CacheStore
from worsaga.cli import main
from worsaga.demo import DEMO_BASE_URL, DemoMoodleClient
from worsaga.principal import scope_key
from worsaga.sync import get_recent_changes, last_sync_at, run_sync

REAL_SITE = "https://moodle.test.invalid"


@pytest.fixture
def real_cache(tmp_path):
    """Where conftest points ``WORSAGA_CACHE_PATH`` for every test."""
    return tmp_path / "cache.db"


@pytest.fixture
def demo_cache(tmp_path):
    return tmp_path / "cache-demo.db"


def _seed_real_cache(path):
    """Put one real account's recorded change in the real cache."""
    scope = scope_key(REAL_SITE, 42)
    with CacheStore(path) as store:
        store.bind_principal(scope, 42)
        store.record_change(
            scope, "files", "1:notes",
            {"kind": "new_file", "title": "Real notes"}, now=int(time.time()),
        )
    return scope


class TestDemoSyncWritesItsOwnFile:
    def test_a_demo_sync_never_creates_the_real_cache(
        self, real_cache, demo_cache,
    ):
        result = run_sync(DemoMoodleClient())

        assert result["outcome"] == "success"
        assert demo_cache.exists()
        assert not real_cache.exists()
        assert result["cache_path"] == str(demo_cache)

    def test_a_demo_sync_leaves_an_existing_real_cache_byte_for_byte(
        self, real_cache, demo_cache,
    ):
        _seed_real_cache(real_cache)
        before = real_cache.read_bytes()

        run_sync(DemoMoodleClient())
        get_recent_changes(DEMO_BASE_URL)

        assert real_cache.read_bytes() == before
        assert demo_cache.exists()

    def test_no_demo_row_reaches_the_real_cache(self, real_cache):
        _seed_real_cache(real_cache)
        run_sync(DemoMoodleClient())

        conn = sqlite3.connect(real_cache)
        try:
            sites = {row[0] for row in conn.execute("SELECT site FROM items")}
            sites |= {row[0] for row in conn.execute("SELECT site FROM sync_runs")}
        finally:
            conn.close()
        assert not any("demo" in site for site in sites)

    def test_an_explicit_path_still_wins(self, tmp_path, demo_cache):
        chosen = tmp_path / "chosen.db"
        result = run_sync(DemoMoodleClient(), cache_path=chosen)

        assert result["cache_path"] == str(chosen)
        assert chosen.exists()
        assert not demo_cache.exists()

    def test_the_sibling_follows_a_relocated_cache(self, tmp_path, monkeypatch):
        monkeypatch.setenv(
            "WORSAGA_CACHE_PATH", str(tmp_path / "deep" / "custom-name.sqlite"),
        )
        result = run_sync(DemoMoodleClient())

        assert result["cache_path"] == str(
            tmp_path / "deep" / "custom-name-demo.sqlite"
        )
        assert not (tmp_path / "deep" / "custom-name.sqlite").exists()

    def test_a_real_sites_reads_do_not_go_to_the_demo_file(
        self, real_cache, demo_cache,
    ):
        _seed_real_cache(real_cache)
        run_sync(DemoMoodleClient())

        events = get_recent_changes(REAL_SITE)

        assert [event["title"] for event in events] == ["Real notes"]


class _DemoOutage(DemoMoodleClient):
    """The demo client on a day when nothing can be fetched."""

    def get_courses(self):
        raise OSError("network down")


class _DemoNeverVerified(_DemoOutage):
    """And one that never learned which account it is."""

    verified_userid = None


class TestADemoSyncThatFetchesNothing:
    """The ways a sync ends without writing rows are demo-routed too.

    A run that fetched nothing ends early, before the cache is opened,
    when no account was verified; otherwise it still opens the cache to
    record the account. Both happen after the demo file has been chosen,
    and neither may open, create or name the real one.
    """

    def test_ending_before_the_cache_names_the_demo_file_and_opens_neither(
        self, real_cache, demo_cache,
    ):
        _seed_real_cache(real_cache)
        before = real_cache.read_bytes()

        result = run_sync(_DemoNeverVerified())

        assert result["outcome"] == "failed"
        assert result["cache_path"] == str(demo_cache)
        assert real_cache.read_bytes() == before
        # Nothing to file and nobody to file it under: no file is made.
        assert not demo_cache.exists()

    def test_recording_the_account_goes_to_the_demo_file(
        self, real_cache, demo_cache,
    ):
        result = run_sync(_DemoOutage())

        assert result["outcome"] == "failed"
        assert result["cache_path"] == str(demo_cache)
        assert demo_cache.exists()
        assert not real_cache.exists()

    def test_a_demo_file_that_cannot_be_opened_is_not_swapped_for_the_real_one(
        self, real_cache, demo_cache, monkeypatch,
    ):
        from worsaga import sync as sync_module

        _seed_real_cache(real_cache)
        before = real_cache.read_bytes()
        asked_for = []

        def refuse(path=None, *args, **kwargs):
            asked_for.append(str(path))
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(sync_module, "CacheStore", refuse)
        result = run_sync(_DemoOutage())

        assert asked_for == [str(demo_cache)]
        assert result["outcome"] == "failed"
        assert result["cache_path"] == str(demo_cache)
        assert real_cache.read_bytes() == before


class TestEveryDemoReaderAgrees:
    """What a demo sync wrote is what each demo read finds."""

    def _two_syncs(self):
        """A baseline and a later run that reports changes."""
        now = int(time.time())
        base = now - (now % 3600)
        run_sync(DemoMoodleClient(now=base))
        result = run_sync(DemoMoodleClient(now=base + 7200))
        assert result["changes"], "the demo dataset should have shifted"
        return result

    def test_the_change_replay_reads_what_the_sync_recorded(self, real_cache):
        result = self._two_syncs()

        events = get_recent_changes(DEMO_BASE_URL)

        assert len(events) == len(result["changes"])
        assert not real_cache.exists()

    def test_last_sync_at_reads_the_demo_file(self, real_cache):
        run_sync(DemoMoodleClient())

        assert last_sync_at(DEMO_BASE_URL) is not None
        assert not real_cache.exists()

    def test_the_read_only_last_sync_reads_the_demo_file(self, real_cache):
        """What ``auto-sync status`` shows as the last sync."""
        from worsaga.cache import read_last_sync_at

        run_sync(DemoMoodleClient())

        assert read_last_sync_at(DEMO_BASE_URL) is not None
        assert read_last_sync_at(REAL_SITE) is None
        assert not real_cache.exists()

    def test_a_watch_cycle_writes_the_demo_file(self, real_cache, demo_cache):
        from worsaga.watch import run_watch

        summary = run_watch(
            DemoMoodleClient(), max_cycles=1, notify=False,
            sleep_fn=lambda _seconds: None,
        )

        assert summary["cycles"] == 1
        assert demo_cache.exists()
        assert not real_cache.exists()

    def test_the_command_line_sync_and_changes_agree(
        self, real_cache, demo_cache, capsys,
    ):
        main(["--demo", "--json", "sync"])
        synced = json.loads(capsys.readouterr().out)
        main(["--demo", "--json", "changes"])
        replayed = json.loads(capsys.readouterr().out)

        assert synced["cache_path"] == str(demo_cache)
        assert isinstance(replayed, list)
        assert not real_cache.exists()

    def test_the_mcp_tools_agree(self, real_cache, demo_cache, monkeypatch):
        pytest.importorskip("mcp")
        from unittest.mock import patch

        from worsaga import mcp_server

        monkeypatch.setenv("WORSAGA_DEMO", "1")
        self._two_syncs()
        with patch.object(
            mcp_server, "_get_client", return_value=DemoMoodleClient(),
        ):
            events = mcp_server.get_changes(since_days=7)

        assert events, "get_changes should replay what the demo sync recorded"
        assert demo_cache.exists()
        assert not real_cache.exists()


class TestTheDemoFlagReachesNothingReal:
    """``--demo`` on the command line, with ``WORSAGA_DEMO`` unset."""

    def test_auto_sync_status_reads_the_demo_cache(
        self, tmp_path, real_cache, monkeypatch, capsys,
    ):
        from worsaga import autosync

        run_sync(DemoMoodleClient())
        monkeypatch.setattr(
            autosync, "autosync_record_path", lambda: tmp_path / "autosync.json",
        )
        monkeypatch.setattr(autosync, "autosync_platform", lambda: "linux")
        monkeypatch.setattr(autosync.shutil, "which", lambda name: None)

        main(["--demo", "--json", "auto-sync", "status"])
        status = json.loads(capsys.readouterr().out)

        assert status.get("last_sync_at")
        assert not real_cache.exists()

    def test_a_demo_purge_reads_no_credentials_and_walks_no_downloads(
        self, tmp_path, monkeypatch, capsys,
    ):
        from worsaga import config, purge

        external = tmp_path / "elsewhere" / "credentials.json"
        external.parent.mkdir()
        external.write_text(json.dumps({"url": REAL_SITE, "token": "t" * 24}))
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(external))
        downloads = tmp_path / "downloads"
        downloads.mkdir()
        (downloads / "slides.pdf").write_bytes(b"a download")

        def read(path):
            raise AssertionError(f"a demo purge read {path}")

        def walk(top):
            raise AssertionError(f"a demo purge walked {top}")

        monkeypatch.setattr(config, "_load_config_file", read)
        monkeypatch.setattr(purge, "_scan_tree", walk)

        main(["--demo", "--json", "purge", "--all", "--config"])
        out = capsys.readouterr().out

        assert "elsewhere" not in out
        assert str(downloads) not in out
        statuses = {t["name"]: t["status"] for t in json.loads(out)["targets"]}
        assert statuses["config"] == statuses["downloads"] == "skipped"


class TestTheMcpToolsAnswerACollisionInTheirOwnWords:
    """A demo store that overrides made into a real one: refused, path-free."""

    @pytest.mark.parametrize("tool, arguments, store", [
        ("sync_now", {}, "cache"),
        ("get_changes", {}, "cache"),
        ("build_search_index", {"max_files": 1}, "index"),
        ("search_text", {"query": "elasticity"}, "index"),
    ])
    def test_a_demo_store_that_is_also_a_real_one(
        self, tool, arguments, store, tmp_path, monkeypatch,
    ):
        pytest.importorskip("mcp")
        from unittest.mock import patch

        from worsaga import mcp_server

        # Demo's sibling of one store is the other, real, store.
        if store == "cache":
            monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "c.db"))
            monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "c-demo.db"))
        else:
            monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "s.db"))
            monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "s-demo.db"))
        monkeypatch.setenv("WORSAGA_DEMO", "1")

        with patch.object(
            mcp_server, "_get_client", return_value=DemoMoodleClient(),
        ):
            answer = getattr(mcp_server, tool)(**arguments)

        if isinstance(answer, list):
            answer = answer[0]
        assert answer == mcp_server._store_problem(store, "unopenable")
        assert str(tmp_path) not in json.dumps(answer)
        assert not list(tmp_path.glob("*.db"))


class TestOneRuleForBothStores:
    def test_the_cache_and_the_index_derive_their_sibling_the_same_way(
        self, tmp_path,
    ):
        from worsaga.cache import demo_cache_path, demo_sibling
        from worsaga.textindex import demo_index_path

        store = tmp_path / "deep" / "store.db"
        assert demo_cache_path(store) == tmp_path / "deep" / "store-demo.db"
        assert demo_index_path(store) == demo_sibling(store)

    def test_the_default_siblings_sit_beside_the_configured_stores(
        self, tmp_path,
    ):
        from worsaga.cache import demo_cache_path
        from worsaga.textindex import demo_index_path

        assert demo_cache_path() == tmp_path / "cache-demo.db"
        assert demo_index_path() == tmp_path / "search-demo.db"

    def test_only_the_demo_site_is_routed(self):
        from worsaga.cache import cache_path_for, is_demo_site

        assert is_demo_site(DEMO_BASE_URL)
        assert is_demo_site(DEMO_BASE_URL.upper() + "/")
        assert not is_demo_site(REAL_SITE)
        assert cache_path_for(REAL_SITE) is None
        assert cache_path_for(DEMO_BASE_URL, "explicit.db") == "explicit.db"
