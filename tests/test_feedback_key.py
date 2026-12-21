"""The cache's feedback digests are keyed, and the key is kept apart from it.

Worsaga stores a short digest of each grade's feedback text so that a
feedback-only edit is still a detected change. A plain digest lets anyone
who can read the cache confirm a guess at the words and see which grades
share one, so the digest is an HMAC under a key kept with the
configuration, never in the cache. These tests cover where the key lives,
what a cache written before the key existed turns into, what losing the
key costs, what demo mode uses, and how the key is listed and removed.

``conftest.py`` points the config file into ``tmp_path`` and blocks the
operating system's credential store; the store tests here use the
suite's in-memory stand-in only.
"""

import errno
import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from worsaga import autosync, config, credstore, synclock
from worsaga.cache import (
    FEEDBACK_KEYED_META_KEY,
    FEEDBACK_UNKEYED_THROUGH_META_KEY,
    CacheStore,
)
from worsaga.cli import main
from worsaga.demo import DEMO_BASE_URL, DEMO_USERID, DemoMoodleClient
from worsaga.grademeta import (
    DEMO_FEEDBACK_KEY,
    GRADE_FINGERPRINT_VERSION,
    feedback_digest,
    feedback_hash,
    fingerprint_version,
    scrub_feedback,
    unkeyed_grade_fingerprint,
)
from worsaga.grades import normalize_grade_items
from worsaga.principal import scope_key
from worsaga.redact import redact_text
from worsaga.sync import run_sync

SITE = "https://moodle.example.edu"
USERID = 7
SCOPE = scope_key(SITE, USERID)
NOW = int(time.time())
CURRENT = f"v{GRADE_FINGERPRINT_VERSION}:"

FIRST = "Good structure, tighten the conclusion."
SECOND = "See me about question 3."


class _Gradebook:
    """One course, three grade items: two with feedback, one without."""

    base_url = SITE
    is_demo = False

    def __init__(self):
        self.items = {9: ("70.00", FIRST), 10: ("55.00", ""), 11: ("81.00", SECOND)}

    def get_courses(self):
        return [{"id": 101, "shortname": "ECON101", "fullname": "Economics"}]

    def enrolled_course_ids(self):
        return frozenset({101})

    @property
    def verified_userid(self):
        return USERID

    def get_user_grade_items(self, course_id):
        return {"usergrades": [{"gradeitems": [
            {"id": item_id, "itemname": f"Problem Set {item_id}",
             "gradeformatted": grade, "percentageformatted": f"{grade} %",
             "grademin": 0, "grademax": 100, "feedback": text}
            for item_id, (grade, text) in self.items.items()
        ]}]}


@pytest.fixture
def cache_path(tmp_path):
    return tmp_path / "cache.db"


@pytest.fixture(autouse=True)
def no_real_scheduler(tmp_path, monkeypatch):
    monkeypatch.setattr(
        autosync, "autosync_record_path", lambda: tmp_path / "autosync.json",
    )
    monkeypatch.setattr(autosync, "autosync_status", lambda: {"state": "absent"})


def _sync(client, cache_path):
    return run_sync(client, cache_path=cache_path, categories="grades")


def _rows(cache_path):
    with CacheStore(cache_path) as cache:
        return cache.get_items(SCOPE, "grades")


def _raw(cache_path, query, *args):
    conn = sqlite3.connect(cache_path)
    try:
        return conn.execute(query, args).fetchall()
    finally:
        conn.close()


def _updated_items(result):
    return sorted(
        change["item_key"] for change in result["changes"]
        if change["kind"] == "grade_updated"
    )


def _previous_release_cache(cache_path, client, *, stale_item=False):
    """Seed a cache exactly as the release before the key left one.

    That release prepared each grade by replacing its feedback with
    ``feedback_present`` and the plain digest (what :func:`scrub_feedback`
    still does), fingerprinted it with the same fields under a ``v2:``
    tag, recorded change events carrying the same plain digests, and had
    no keying pass, so its caches carry no keying marker. *stale_item*
    adds a row for an item Moodle no longer returns (a course the user
    has left), which no later sync will ever fetch again.
    """
    records = normalize_grade_items(
        client.get_user_grade_items(101), course_id=101, course_shortname="ECON101",
    )
    if stale_item:
        records.append({
            **records[0], "course_id": 202, "item_id": 5,
            "item_name": "Left course essay", "feedback": "An old comment.",
        })
    with CacheStore(cache_path) as cache:
        cache.bind_principal(SCOPE, USERID)
        for record in records:
            prepared = scrub_feedback(record)
            cache.upsert_item(
                SCOPE, "grades", f"{record['course_id']}:{record['item_id']}",
                unkeyed_grade_fingerprint(prepared), prepared, now=NOW - 7200,
            )
        cache.set_category_state(SCOPE, "grades", now=NOW - 7200, coverage=[101])
        view = {"grade_display": "62.00", "percentage": "62.00 %",
                "status": "graded", "feedback_present": True}
        cache.record_change(SCOPE, "grades", "101:9", {
            "kind": "grade_updated", "title": "Problem Set 9",
            "course_id": 101, "course_shortname": "ECON101",
            "before": {**view, "feedback_hash": feedback_digest("Provisional.")},
            "after": {**view, "grade_display": "70.00",
                      "feedback_hash": feedback_digest(FIRST)},
            "detected_at": NOW - 7200,
        }, now=NOW - 7200)
        cache.commit()
    _raw_delete_marker(cache_path)


def _raw_delete_marker(cache_path):
    """Take the keying pass's records out, as a cache from before it had none.

    The marker, and where the events it converted end: this build writes
    both when it creates a store, and that release wrote neither.
    """
    conn = sqlite3.connect(cache_path, isolation_level=None)
    try:
        conn.execute(
            "DELETE FROM meta WHERE key IN (?, ?)",
            (FEEDBACK_KEYED_META_KEY, FEEDBACK_UNKEYED_THROUGH_META_KEY),
        )
    finally:
        conn.close()


def _plain_digests(cache_path):
    """Every plain feedback digest still anywhere in the cache file's rows."""
    texts = (FIRST, SECOND, "Provisional.", "An old comment.")
    plain = {feedback_digest(text) for text in texts}
    dump = json.dumps(
        _raw(cache_path, "SELECT fingerprint, payload FROM items")
        + _raw(cache_path, "SELECT detail, '' FROM changes")
    )
    return sorted(digest for digest in plain if digest in dump)


# ── The digest itself ──────────────────────────────────────────────


class TestTheStoredDigestNeedsTheKey:
    def test_a_guess_cannot_be_confirmed_without_the_key(self):
        one, two = b"1" * 32, b"2" * 32
        assert feedback_hash(FIRST, one) != feedback_digest(FIRST)
        assert feedback_hash(FIRST, one) != feedback_hash(FIRST, two)
        # Still a function of the words, which is what change detection needs.
        assert feedback_hash(FIRST, one) == feedback_hash(FIRST, one)
        assert feedback_hash(FIRST, one) != feedback_hash(SECOND, one)

    def test_it_is_an_hmac_sha256_under_the_key(self):
        """Worked out here with the standard library alone: the first
        sixteen hex digits of HMAC-SHA256, keyed, over the first sixteen
        of the words' SHA-256."""
        import hashlib
        import hmac

        key = bytes(range(32))
        plain = hashlib.sha256(FIRST.encode("utf-8")).hexdigest()[:16]
        expected = hmac.new(key, plain.encode("utf-8"), hashlib.sha256).hexdigest()[:16]

        assert feedback_hash(FIRST, key) == expected
        assert feedback_hash("", key) == ""

    def test_a_key_is_exactly_its_hex_and_nothing_else(self):
        from worsaga.grademeta import parse_feedback_key

        whole = "0f" * 32
        assert parse_feedback_key(whole) == bytes.fromhex(whole)
        assert parse_feedback_key(f"  {whole.upper()}\n") == bytes.fromhex(whole)
        # Sixty-four characters, of which four are hex: two bytes of key.
        assert parse_feedback_key("ab" + " " * 60 + "cd") is None
        assert parse_feedback_key("0f " * 21 + "0") is None

    def test_a_sync_stores_the_keyed_digest_and_no_plain_one(self, cache_path):
        _sync(_Gradebook(), cache_path)

        key = config.load_feedback_key()
        rows = _rows(cache_path)
        assert rows["101:9"]["payload"]["feedback_hash"] == feedback_hash(FIRST, key)
        assert rows["101:10"]["payload"]["feedback_hash"] == ""
        assert all(row["fingerprint"].startswith(CURRENT) for row in rows.values())
        assert _plain_digests(cache_path) == []


# ── Where the key lives ───────────────────────────────────────────


class TestTheKeyStaysInsideTheTest:
    """The suite's own guarantee: no test can make a key in the real place."""

    def test_even_after_a_test_undoes_its_patches(self, tmp_path, monkeypatch):
        import platformdirs

        real_dir = Path(platformdirs.user_config_dir("worsaga"))
        monkeypatch.undo()  # what several tests do part-way through

        path = config.feedback_key_path()
        lock = config.feedback_key_lock_path()
        for place in (path, lock):
            assert place.is_relative_to(tmp_path), place
            assert not place.is_relative_to(real_dir), place

        written = []
        locked = []
        real_write = config.write_private_file
        real_create = synclock.open_new_private_file

        def _checked(dest, *args, **kwargs):
            # Refused before anything is written, should the pin ever slip.
            assert Path(dest).is_relative_to(tmp_path), dest
            written.append(Path(dest))
            return real_write(dest, *args, **kwargs)

        def _checked_lock(dest, *args, **kwargs):
            assert Path(dest).is_relative_to(tmp_path), dest
            locked.append(Path(dest))
            return real_create(dest, *args, **kwargs)

        with pytest.MonkeyPatch.context() as guard:
            guard.setattr(config, "write_private_file", _checked)
            guard.setattr(synclock, "open_new_private_file", _checked_lock)
            config.load_feedback_key()

        # Written whole under a name of its own beside it, then put in place,
        # with the lock beside it held meanwhile and gone afterwards.
        assert [dest.parent for dest in written] == [path.parent]
        assert locked == [lock]
        assert path.is_file()
        assert not lock.exists()


class TestTheKeyFile:
    def test_made_once_beside_the_config_file_and_never_in_the_cache(
        self, cache_path,
    ):
        _sync(_Gradebook(), cache_path)
        path = config.feedback_key_path()
        text = path.read_text().strip()

        assert path.parent == Path(config.DEFAULT_CONFIG_PATH).parent
        assert len(text) == 64 and int(text, 16) >= 0
        assert config.load_feedback_key() == bytes.fromhex(text)
        assert text.encode() not in cache_path.read_bytes()

    def test_it_is_registered_for_redaction_when_read(self):
        value = "5e" * 32
        path = config.feedback_key_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value + "\n")
        assert value in redact_text(f"the key is {value} here")

        assert config.load_feedback_key() == bytes.fromhex(value)

        assert value not in redact_text(f"the key is {value} here")

    def test_a_damaged_key_is_replaced(self):
        path = config.feedback_key_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("not a key\n")

        key = config.load_feedback_key()

        assert len(key) == 32
        assert path.read_text().strip() == key.hex()

    @pytest.mark.parametrize(
        "found", ["none", "none, and no hard links", "a damaged key"],
    )
    def test_two_first_syncs_end_with_one_key(self, monkeypatch, found):
        """Another process put its key in place after this one looked and
        found none it could use: both use the one that landed, which stays.

        Making a key and replacing a damaged one are done under a lock,
        after looking again. Before, a filesystem with no hard links fell
        back to a rename, which everywhere but Windows replaces what is
        there, and a damaged key was replaced outright: each process went
        on with the key it wrote.
        """
        path = config.feedback_key_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if found == "a damaged key":
            path.write_text("not a key\n")
        if found == "none, and no hard links":
            def no_links(*_args, **_kwargs):
                raise PermissionError(errno.EPERM, "hard links not supported")

            monkeypatch.setattr(os, "link", no_links)
            # Rename as it is everywhere but Windows: it replaces.
            monkeypatch.setattr(os, "rename", os.replace)
        theirs = "5a" * 32
        real_read = config._read_key_file
        looks = []

        def another_sync_meanwhile(where):
            text = real_read(where)
            looks.append(text)
            if len(looks) == 1:
                # As the other process leaves it: whole, and in place.
                config.write_private_file(path, theirs + "\n")
            return text

        monkeypatch.setattr(config, "_read_key_file", another_sync_meanwhile)

        assert config.load_feedback_key() == bytes.fromhex(theirs)
        assert path.read_text().strip() == theirs
        assert sorted(p.name for p in path.parent.iterdir()) == [path.name]

    def test_a_key_being_written_elsewhere_is_waited_for(self, monkeypatch):
        path = config.feedback_key_path()
        lock = config.feedback_key_lock_path()
        theirs = "6b" * 32
        other = synclock.SyncLock("another sync", lock, path=lock, required=True)
        assert other.acquire()
        waits = []

        def the_other_one_finishes(_seconds):
            waits.append(_seconds)
            if len(waits) == 3:
                config.write_private_file(path, theirs + "\n")
                other.release()

        monkeypatch.setattr("time.sleep", the_other_one_finishes)

        assert config.load_feedback_key() == bytes.fromhex(theirs)
        assert len(waits) == 3
        assert path.read_text().strip() == theirs
        assert not lock.exists()

    def test_a_lock_that_is_never_let_go_makes_no_key_and_says_so(
        self, monkeypatch,
    ):
        path = config.feedback_key_path()
        lock = config.feedback_key_lock_path()
        other = synclock.SyncLock("another sync", lock, path=lock, required=True)
        assert other.acquire()
        monkeypatch.setattr("time.sleep", lambda _seconds: None)
        try:
            with pytest.raises(config.FeedbackKeyError, match=r"feedback\.key\.lock"):
                config.load_feedback_key()
            assert not path.exists()
        finally:
            other.release()

    def test_a_key_write_that_stops_part_way_leaves_what_logout_finds(
        self, monkeypatch,
    ):
        """The key is written whole under another name, then put in place.

        A process that stops in between leaves the key in that file, and
        the listing logout and purge work from has to name it. The write
        used to add a second temporary name to the first, which the
        listing did not know.
        """
        from worsaga import purge, secureio

        created = []
        real_create = secureio.open_new_private_file

        def recording(target, *args, **kwargs):
            created.append(Path(target))
            return real_create(target, *args, **kwargs)

        monkeypatch.setattr(secureio, "open_new_private_file", recording)
        key = config.load_feedback_key()
        monkeypatch.undo()

        assert created
        for name in created:
            name.write_text(key.hex() + "\n")  # what a stopped write leaves
        (entry,) = [
            location for location in purge.storage_locations()
            if location["name"] == "feedback_key"
        ]
        listed = {
            Path(item["path"]) for item in entry["files"] if item["exists"]
        }
        assert set(created) <= listed

    def test_a_config_file_that_cannot_be_read_makes_no_key(self):
        """It says whether the key is in the credential store or beside it,
        so no key is made, and none read, until it can be read."""
        owned = Path(config.DEFAULT_CONFIG_PATH)
        owned.parent.mkdir(parents=True, exist_ok=True)
        owned.write_text('{"url": "https://moodle.example.edu", "token_st')

        for create in (True, False):
            with pytest.raises(config.FeedbackKeyError, match="config file"):
                config.load_feedback_key(create=create)
        assert not config.feedback_key_path().exists()

    def test_a_credentials_file_where_the_key_goes_is_not_replaced(
        self, cache_path, monkeypatch,
    ):
        """WORSAGA_CREDS_PATH naming feedback.key beside the config file."""
        creds = config.feedback_key_path()
        creds.parent.mkdir(parents=True, exist_ok=True)
        creds.write_text(json.dumps({"url": SITE, "token": "t" * 32}))
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(creds))
        before = creds.read_bytes()

        result = _sync(_Gradebook(), cache_path)

        assert creds.read_bytes() == before
        assert result["categories"]["grades"]["synced"] is False
        assert any("same file" in warning for warning in result["warnings"])

    @pytest.mark.parametrize("named_by", ["environment", "argument"])
    @pytest.mark.parametrize(
        "command",
        [["sync"], ["watch", "--cycles", "1", "--no-notify"]],
        ids=["sync", "watch"],
    )
    def test_either_way_of_naming_that_file_leaves_it_alone(
        self, monkeypatch, capsys, named_by, command,
    ):
        """``--creds-path`` names the file in use as much as the variable does.

        The check that refuses to write a key over another location's file
        saw only the variable, so a credentials file named on the command
        line where the key goes was taken for a damaged key and replaced.
        """
        from worsaga import cli as cli_module

        class _Configured(_Gradebook):
            """The client the command builds, configuration and all."""

            def __init__(self, configuration):
                super().__init__()
                self._config = configuration

        creds = config.feedback_key_path()
        creds.parent.mkdir(parents=True, exist_ok=True)
        creds.write_text(json.dumps({"url": SITE, "token": "t" * 32}))
        before = creds.read_bytes()
        named = ["--creds-path", str(creds)]
        if named_by == "environment":
            monkeypatch.setenv("WORSAGA_CREDS_PATH", str(creds))
            named = []
        monkeypatch.setattr(cli_module, "MoodleClient", _Configured)
        monkeypatch.setattr("time.sleep", lambda _seconds: None)

        with pytest.raises(SystemExit):
            main(["--json", *named, *command, "--categories", "grades"])

        assert creds.read_bytes() == before
        assert "same file" in capsys.readouterr().out

    def test_a_configuration_keeps_the_file_it_was_told_to_read(self, tmp_path):
        """Which is how a run, or each watch cycle's fresh client, has it."""
        creds = tmp_path / "theirs.json"
        creds.write_text(json.dumps({"url": SITE, "token": "t" * 32}))

        named = config.MoodleConfig.load(creds_path=creds)
        unnamed = config.MoodleConfig.load()

        assert named.creds_path == str(creds)
        assert unnamed.creds_path is None
        assert named == config.MoodleConfig(
            url=named.url, token=named.token, userid=named.userid,
        )
        assert str(creds) not in repr(named)

    def test_a_key_that_cannot_be_read_is_said_not_replaced(self):
        path = config.feedback_key_path()
        path.mkdir(parents=True)  # a directory where the file should be

        with pytest.raises(config.FeedbackKeyError):
            config.load_feedback_key()
        assert path.is_dir()


class TestOnlyASyncMakesTheKey:
    """``collect_snapshots`` fetches; it is not a writer, and makes no key."""

    @pytest.mark.parametrize("courses", [True, False], ids=["grades", "no-courses"])
    def test_collecting_snapshots_makes_none(self, courses):
        from worsaga.sync import collect_snapshots

        client = _Gradebook()
        if not courses:
            client.get_courses = lambda: []
            client.enrolled_course_ids = lambda: frozenset()

        snapshots, _, warnings = collect_snapshots(client, categories=["grades"])

        assert not config.feedback_key_path().exists()
        if courses:
            assert snapshots["grades"] is None
            assert any("feedback key" in warning for warning in warnings)

    def test_collecting_snapshots_uses_the_key_a_sync_made(self):
        from worsaga.sync import collect_snapshots

        key = config.load_feedback_key()

        snapshots, _, _ = collect_snapshots(_Gradebook(), categories=["grades"])

        digests = {grade.get("feedback_hash") for grade in snapshots["grades"]}
        assert feedback_hash(FIRST, key) in digests


class TestTheKeyInTheCredentialStore:
    TOKEN = "0123456789abcdef" * 2

    def _pointing(self, monkeypatch):
        monkeypatch.delenv("WORSAGA_TOKEN")
        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(
            {"url": SITE, "userid": USERID, "token_store": "keyring"},
        ))
        token_entry = credstore.entry_name(SITE, USERID)
        return token_entry, credstore.key_entry_name(*token_entry)

    def test_it_is_kept_beside_the_token_and_not_on_disk(
        self, memory_store, monkeypatch,
    ):
        token_entry, key_entry = self._pointing(monkeypatch)
        memory_store.entries[token_entry] = self.TOKEN

        key = config.load_feedback_key()

        assert credstore.is_entry_name(*key_entry)
        assert key_entry != token_entry
        assert memory_store.entries[key_entry] == key.hex()
        assert not config.feedback_key_path().exists()
        assert config.load_feedback_key() == key

    def test_a_key_kept_in_the_file_moves_with_the_token(
        self, memory_store, monkeypatch,
    ):
        old = config.load_feedback_key()  # the file, before the move
        assert config.feedback_key_path().exists()
        token_entry, key_entry = self._pointing(monkeypatch)
        memory_store.entries[token_entry] = self.TOKEN

        assert config.load_feedback_key() == old
        assert memory_store.entries[key_entry] == old.hex()
        assert not config.feedback_key_path().exists()

    def test_a_key_another_sync_put_there_meanwhile_is_kept(
        self, memory_store, monkeypatch,
    ):
        """It is looked for again just before one is written."""
        token_entry, key_entry = self._pointing(monkeypatch)
        memory_store.entries[token_entry] = self.TOKEN
        theirs = "5a" * 32
        real_read = credstore.read_token
        looks = []

        def another_sync_in_between(service, username, *, what="token"):
            found = real_read(service, username, what=what)
            if what == config.FEEDBACK_KEY_WHAT:
                looks.append(found)
                if len(looks) == 1:
                    memory_store.entries[key_entry] = theirs
            return found

        monkeypatch.setattr(credstore, "read_token", another_sync_in_between)

        assert config.load_feedback_key() == bytes.fromhex(theirs)
        assert memory_store.entries[key_entry] == theirs

    def test_a_key_being_put_there_elsewhere_is_waited_for(
        self, memory_store, monkeypatch,
    ):
        """The store has no "only if absent", so the lock the file uses
        decides here too: a sync that finds another one writing waits for
        it and uses its key, rather than writing a second one over it."""
        token_entry, key_entry = self._pointing(monkeypatch)
        memory_store.entries[token_entry] = self.TOKEN
        theirs = "6b" * 32
        lock = config.feedback_key_lock_path()
        other = synclock.SyncLock("another sync", lock, path=lock, required=True)
        assert other.acquire()

        def the_other_one_finishes(_seconds):
            memory_store.entries[key_entry] = theirs
            other.release()

        monkeypatch.setattr("time.sleep", the_other_one_finishes)

        try:
            assert config.load_feedback_key() == bytes.fromhex(theirs)
        finally:
            other.release()
        assert memory_store.entries[key_entry] == theirs
        assert ("set", *key_entry) not in memory_store.calls

    def test_a_store_that_cannot_be_reached_is_said(
        self, unusable_store, monkeypatch,
    ):
        self._pointing(monkeypatch)

        with pytest.raises(config.FeedbackKeyError, match="credential store"):
            config.load_feedback_key()
        assert not config.feedback_key_path().exists()


# ── A cache written before there was a key ────────────────────────


class TestACacheFromBeforeTheKey:
    def test_unchanged_grades_report_nothing(self, cache_path):
        client = _Gradebook()
        _previous_release_cache(cache_path, client)

        result = _sync(client, cache_path)

        assert result["outcome"] == "success"
        assert result["changes"] == []
        assert result["categories"]["grades"]["updated"] == 0

    def test_a_feedback_edit_made_across_the_upgrade_reports_that_grade_only(
        self, cache_path,
    ):
        client = _Gradebook()
        _previous_release_cache(cache_path, client)
        client.items[11] = ("81.00", "Rewritten after moderation.")

        result = _sync(client, cache_path)

        assert _updated_items(result) == ["101:11"]
        assert "Rewritten" not in json.dumps(result["changes"])

    def test_every_plain_digest_is_keyed_on_open(self, cache_path):
        """Rows no sync will fetch again and the change history included."""
        _previous_release_cache(cache_path, _Gradebook(), stale_item=True)
        assert _plain_digests(cache_path)
        config.load_feedback_key()  # made by a sync, the one writer of it

        with CacheStore(cache_path) as cache:
            rows = cache.get_items(SCOPE, "grades")
            events = cache.get_changes(SCOPE, since_ts=0)

        key = config.load_feedback_key()
        assert _plain_digests(cache_path) == []
        assert rows["202:5"]["payload"]["feedback_hash"] == feedback_hash(
            "An old comment.", key,
        )
        assert all(row["fingerprint"].startswith(CURRENT) for row in rows.values())
        assert events[0]["before"]["feedback_hash"] == feedback_hash("Provisional.", key)
        assert events[0]["after"]["feedback_hash"] == feedback_hash(FIRST, key)

    def test_a_read_makes_no_key_and_the_first_sync_keys_everything(
        self, cache_path, capsys,
    ):
        """Only a writer makes the key; a read leaves the digests for it."""
        _previous_release_cache(cache_path, _Gradebook(), stale_item=True)

        with CacheStore(cache_path) as cache:
            cache.get_changes(SCOPE, since_ts=0)
        for argv in (["config"], ["--json", "config"]):
            _run(argv, capsys)

        assert not config.feedback_key_path().exists()
        assert _plain_digests(cache_path)

        _sync(_Gradebook(), cache_path)

        assert config.feedback_key_path().exists()
        assert _plain_digests(cache_path) == []

    def test_a_sync_with_no_feedback_still_makes_the_key_for_older_digests(
        self, cache_path,
    ):
        client = _Gradebook()
        _previous_release_cache(cache_path, client, stale_item=True)
        client.items = {10: ("55.00", "")}

        _sync(client, cache_path)

        assert _plain_digests(cache_path) == []

    def test_the_pass_runs_once(self, cache_path):
        """A second pass would key the change history's digests again."""
        query = (
            "SELECT item_key, fingerprint, payload FROM items"
            " UNION ALL SELECT item_key, kind, detail FROM changes"
        )
        _previous_release_cache(cache_path, _Gradebook())
        config.load_feedback_key()
        with CacheStore(cache_path):
            pass
        first = _raw(cache_path, query)

        with CacheStore(cache_path):
            pass

        assert _raw(cache_path, query) == first

    def test_a_change_whose_digest_is_not_text_is_left_as_it_was(
        self, cache_path,
    ):
        """Nothing to key in it, so nothing is written over it."""
        _previous_release_cache(cache_path, _Gradebook())
        odd = json.dumps({"kind": "grade_updated", "after": {"feedback_hash": 123}})
        conn = sqlite3.connect(cache_path, isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES (?, 'grades', '101:12', 'grade_updated',"
                " ?, ?)", (SCOPE, odd, NOW),
            )
        finally:
            conn.close()
        config.load_feedback_key()

        with CacheStore(cache_path):
            pass

        assert _raw(
            cache_path, "SELECT detail FROM changes WHERE item_key = '101:12'",
        ) == [(odd,)]
        assert _plain_digests(cache_path) == []

    def test_an_event_recorded_while_the_pass_waited_is_keyed_once(
        self, cache_path, monkeypatch,
    ):
        """A sync that wrote while the pass could not run wrote keyed digests."""
        from worsaga import cache as cache_module

        _previous_release_cache(cache_path, _Gradebook())
        key = config.load_feedback_key()

        def _locked(**_):
            raise config.FeedbackKeyError("the store is locked")

        view = {"grade_display": "81.00", "percentage": "81.00 %",
                "status": "graded", "feedback_present": True}
        with monkeypatch.context() as patch:
            patch.setattr(cache_module, "load_feedback_key", _locked)
            with CacheStore(cache_path) as cache:
                cache.record_change(SCOPE, "grades", "101:11", {
                    "kind": "grade_updated", "title": "Problem Set 11",
                    "course_id": 101, "course_shortname": "ECON101",
                    "before": {**view, "feedback_hash": feedback_hash(SECOND, key)},
                    "after": {**view, "feedback_hash": feedback_hash(FIRST, key)},
                    "detected_at": NOW,
                }, now=NOW)

        with CacheStore(cache_path) as cache:
            events = {
                event["item_key"]: event
                for event in cache.get_changes(SCOPE, since_ts=0)
            }

        assert events["101:11"]["after"]["feedback_hash"] == feedback_hash(FIRST, key)
        # Its "before" came from a row still waiting to be keyed: plain,
        # and out of the pass's reach, so it was not kept.
        assert "feedback_hash" not in events["101:11"]["before"]
        # The event from before the key is keyed, once, as ever.
        assert events["101:9"]["after"]["feedback_hash"] == feedback_hash(FIRST, key)
        assert _plain_digests(cache_path) == []

    def test_a_sync_after_the_pass_was_put_off_records_both_sides_keyed(
        self, cache_path, monkeypatch,
    ):
        """The pass is tried again when the sync starts writing, so a grade
        whose number changed and whose feedback did not shows equal digests."""
        from worsaga import cache as cache_module

        client = _Gradebook()
        _previous_release_cache(cache_path, client)
        key = config.load_feedback_key()
        calls = []

        def busy_the_first_time(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise config.FeedbackKeyError("the store is busy")
            return config.load_feedback_key(**kwargs)

        monkeypatch.setattr(cache_module, "load_feedback_key", busy_the_first_time)
        client.items[9] = ("72.00", FIRST)

        result = _sync(client, cache_path)

        (change,) = [c for c in result["changes"] if c["item_key"] == "101:9"]
        with CacheStore(cache_path) as cache:
            (stored,) = [
                event for event in cache.get_changes(SCOPE, since_ts=NOW - 60)
                if event["item_key"] == "101:9"
            ]
        for event in (change, stored):
            assert event["before"]["feedback_hash"] == feedback_hash(FIRST, key)
            assert event["after"]["feedback_hash"] == feedback_hash(FIRST, key)
        assert _plain_digests(cache_path) == []
        assert len(calls) > 1  # it was put off at the open

    def test_a_sync_whose_pass_never_ran_returns_the_event_it_stored(
        self, cache_path, monkeypatch,
    ):
        """The open and the retry both fail, and the sync still writes.

        The recorded event leaves out the stored row's plain digest, which
        nothing would ever key. The result the sync hands back is that same
        event, not the one it had before storing it: a plain digest there
        would confirm a guess at the old words, and the replay of the same
        event would not show it.
        """
        from worsaga import cache as cache_module

        client = _Gradebook()
        _previous_release_cache(cache_path, client)
        key = config.load_feedback_key()
        calls = []

        def always_busy(**kwargs):
            calls.append(kwargs)
            raise config.FeedbackKeyError("the store is busy")

        monkeypatch.setattr(cache_module, "load_feedback_key", always_busy)
        client.items[9] = ("72.00", FIRST)

        result = _sync(client, cache_path)

        assert len(calls) >= 2  # at the open, and again at the write
        (change,) = [c for c in result["changes"] if c["item_key"] == "101:9"]
        with CacheStore(cache_path) as cache:
            (stored,) = [
                event for event in cache.get_changes(SCOPE, since_ts=NOW - 60)
                if event["item_key"] == "101:9"
            ]
        assert change["before"] == stored["before"]
        assert change["after"] == stored["after"]
        assert "feedback_hash" not in change["before"]
        assert change["after"]["feedback_hash"] == feedback_hash(FIRST, key)
        assert feedback_digest(FIRST) not in json.dumps(result)

    def test_a_key_that_cannot_be_had_defers_the_pass_and_opens_anyway(
        self, cache_path, monkeypatch,
    ):
        from worsaga import cache as cache_module

        _previous_release_cache(cache_path, _Gradebook())
        before = _raw(cache_path, "SELECT fingerprint, payload FROM items")

        def _locked(**_):
            raise config.FeedbackKeyError("the store is locked")

        monkeypatch.setattr(cache_module, "load_feedback_key", _locked)
        with CacheStore(cache_path) as cache:
            assert cache.get_items(SCOPE, "grades")

        assert _raw(cache_path, "SELECT fingerprint, payload FROM items") == before
        assert _raw(
            cache_path, "SELECT value FROM meta WHERE key = ?", FEEDBACK_KEYED_META_KEY,
        ) == []


class TestTheKeyingWaitsForTheScrub:
    def test_a_write_does_not_key_ahead_of_a_scrub_that_was_put_off(
        self, cache_path,
    ):
        """Whichever way the keying pass is reached, the scrub comes first.

        Opening put the pass off while the scrub could not run; the retry
        a write makes did not ask, keyed what it found and recorded the
        pass done. The scrub then wrote plain digests of the text it took
        out, which nothing would ever key.
        """
        from worsaga.cache import FEEDBACK_SCRUB_META_KEY

        config.load_feedback_key()
        with CacheStore(cache_path) as cache:
            cache.commit()
        view = {"grade_display": "62.00", "status": "graded"}
        conn = sqlite3.connect(cache_path, isolation_level=None)
        try:
            conn.execute(
                "DELETE FROM meta WHERE key IN (?, ?, ?)",
                (FEEDBACK_SCRUB_META_KEY, FEEDBACK_KEYED_META_KEY,
                 FEEDBACK_UNKEYED_THROUGH_META_KEY),
            )
            conn.execute(
                "INSERT INTO changes (site, category, item_key, kind, detail,"
                " detected_at) VALUES (?, 'grades', '101:9', 'grade_updated',"
                " ?, ?)",
                (SCOPE, json.dumps({
                    "kind": "grade_updated", "title": "Problem Set 9",
                    "before": {**view, "feedback": "Provisional."},
                    "after": {**view, "feedback": FIRST},
                }), NOW),
            )
        finally:
            conn.close()

        with pytest.MonkeyPatch.context() as busy:
            busy.setattr(CacheStore, "_run_feedback_scrub", lambda self: False)
            with CacheStore(cache_path) as cache:
                cache.begin_immediate()
                cache.commit()

        assert _raw(
            cache_path, "SELECT value FROM meta WHERE key = ?", FEEDBACK_KEYED_META_KEY,
        ) == []
        with CacheStore(cache_path):
            pass
        assert _plain_digests(cache_path) == []
        assert FIRST not in json.dumps(_raw(cache_path, "SELECT detail FROM changes"))


class TestTheScrubAndTheKeyingMarkersApart:
    """Each one-time pass is recorded on its own, and either record can be
    lost; neither pass run again may undo what the other did."""

    def _kept_words(self, cache_path):
        run_sync(
            _Gradebook(), cache_path=cache_path, categories="grades",
            store_feedback=True,
        )
        assert _rows(cache_path)["101:9"]["payload"]["feedback"] == FIRST
        return config.load_feedback_key()

    def _set_meta(self, cache_path, key, value):
        conn = sqlite3.connect(cache_path, isolation_level=None)
        try:
            conn.execute("UPDATE meta SET value = ? WHERE key = ?", (value, key))
        finally:
            conn.close()

    def test_scrubbing_again_keeps_the_keyed_digest(self, cache_path):
        from worsaga.cache import FEEDBACK_SCRUB_META_KEY

        key = self._kept_words(cache_path)
        self._set_meta(cache_path, FEEDBACK_SCRUB_META_KEY, "damaged")

        row = _rows(cache_path)["101:9"]

        assert "feedback" not in row["payload"]
        assert row["payload"]["feedback_hash"] == feedback_hash(FIRST, key)
        assert row["fingerprint"].startswith(CURRENT)
        assert _plain_digests(cache_path) == []

    def test_keying_again_leaves_a_keyed_row_alone(self, cache_path):
        self._kept_words(cache_path)
        self._set_meta(cache_path, FEEDBACK_KEYED_META_KEY, "damaged")
        query = "SELECT item_key, fingerprint, payload FROM items"
        before = _raw(cache_path, query)

        with CacheStore(cache_path):
            pass

        assert _raw(cache_path, query) == before

    @pytest.mark.parametrize("start", ["fresh", "upgraded"])
    def test_keying_again_leaves_the_recorded_changes_alone(
        self, cache_path, start,
    ):
        """A grade row's fingerprint says it is keyed; an event says nothing.

        The pass recorded where the events it converted end in the same
        transaction as its own marker, so a pass run again after that
        marker is lost keys no event a second time, whether the pass
        converted it or a later sync recorded it keyed.
        """
        client = _Gradebook()
        if start == "upgraded":
            _previous_release_cache(cache_path, client)
        _sync(client, cache_path)
        client.items[9] = ("72.00", "Regraded after the appeal.")
        result = _sync(client, cache_path)
        assert _updated_items(result) == ["101:9"]
        self._set_meta(cache_path, FEEDBACK_KEYED_META_KEY, "damaged")
        items = "SELECT item_key, fingerprint, payload FROM items ORDER BY item_key"
        changes = "SELECT id, item_key, detail FROM changes ORDER BY id"
        before = (_raw(cache_path, items), _raw(cache_path, changes))
        assert any("feedback_hash" in detail for _, _, detail in before[1])

        with CacheStore(cache_path):
            pass

        assert (_raw(cache_path, items), _raw(cache_path, changes)) == before
        assert _raw(
            cache_path, "SELECT value FROM meta WHERE key = ?", FEEDBACK_KEYED_META_KEY,
        ) != [("damaged",)]


# ── Losing the key ────────────────────────────────────────────────


class TestLosingTheKey:
    def test_costs_one_round_of_reports_for_grades_with_feedback(
        self, cache_path,
    ):
        client = _Gradebook()
        _sync(client, cache_path)
        config.feedback_key_path().unlink()

        lost = _sync(client, cache_path)
        after = _sync(client, cache_path)

        assert lost["outcome"] == "success"
        assert _updated_items(lost) == ["101:11", "101:9"]
        assert after["changes"] == []

    def test_a_key_that_cannot_be_had_skips_the_grades_and_says_why(
        self, cache_path, unusable_store, monkeypatch,
    ):
        client = _Gradebook()
        _sync(client, cache_path)
        before = _rows(cache_path)
        TestTheKeyInTheCredentialStore()._pointing(monkeypatch)

        result = run_sync(client, cache_path=cache_path, categories="grades")

        assert result["categories"]["grades"]["synced"] is False
        assert result["changes"] == []
        assert any("feedback key" in warning for warning in result["warnings"])
        assert _rows(cache_path) == before


# ── Demo mode ─────────────────────────────────────────────────────


class TestDemoMode:
    def test_uses_its_own_key_and_never_reaches_for_the_real_one(
        self, cache_path, monkeypatch,
    ):
        from worsaga import cache as cache_module
        from worsaga import sync as sync_module

        def _never(**_):
            raise AssertionError("demo mode reached for the real feedback key")

        monkeypatch.setattr(sync_module, "load_feedback_key", _never)
        monkeypatch.setattr(cache_module, "load_feedback_key", _never)

        first = run_sync(DemoMoodleClient(), cache_path=cache_path)
        second = run_sync(DemoMoodleClient(), cache_path=cache_path)

        assert first["outcome"] == second["outcome"] == "success"
        assert second["changes"] == []
        assert not config.feedback_key_path().exists()
        with CacheStore(cache_path) as cache:
            rows = cache.get_items(scope_key(DEMO_BASE_URL, DEMO_USERID), "grades")
        with_feedback = [r for r in rows.values() if r["payload"]["feedback_present"]]
        assert with_feedback
        demo_texts = [
            item.get("feedback") or ""
            for course in DemoMoodleClient().get_courses()
            for usergrade in DemoMoodleClient().get_user_grade_items(
                course["id"],
            ).get("usergrades", [])
            for item in usergrade.get("gradeitems", [])
        ]
        expected = {feedback_hash(text, DEMO_FEEDBACK_KEY) for text in demo_texts}
        for row in with_feedback:
            assert row["fingerprint"].startswith(CURRENT)
            assert row["payload"]["feedback_hash"] in expected

    def test_demo_rows_from_before_the_key_are_keyed_with_the_demo_key(
        self, cache_path, monkeypatch,
    ):
        from worsaga import cache as cache_module

        def _never(**_):
            raise AssertionError("demo rows reached for the real feedback key")

        monkeypatch.setattr(cache_module, "load_feedback_key", _never)
        demo_scope = scope_key(DEMO_BASE_URL, DEMO_USERID)
        prepared = scrub_feedback({"item_id": 1, "grade_display": "70.00",
                                   "feedback": FIRST})
        with CacheStore(cache_path) as cache:
            cache.bind_principal(demo_scope, DEMO_USERID)
            cache.upsert_item(
                demo_scope, "grades", "1:1",
                unkeyed_grade_fingerprint(prepared), prepared, now=NOW,
            )
            cache.commit()
        _raw_delete_marker(cache_path)

        with CacheStore(cache_path) as cache:
            row = cache.get_items(demo_scope, "grades")["1:1"]

        assert row["payload"]["feedback_hash"] == feedback_hash(FIRST, DEMO_FEEDBACK_KEY)
        assert row["fingerprint"].startswith(CURRENT)
        assert not config.feedback_key_path().exists()


# ── Listed, and removed with the configuration ────────────────────


def _run(argv, capsys):
    code = 0
    try:
        main(argv)
    except SystemExit as exc:
        code = exc.code or 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


class TestListedAndRemoved:
    def test_config_and_doctor_say_where_it_is_and_never_what(self, capsys):
        value = config.load_feedback_key().hex()

        shown = []
        for argv in (["--json", "config"], ["config"], ["--json", "doctor"]):
            _, out, err = _run(argv, capsys)
            shown.append(out + err)

        listed = [
            {item["name"]: item for item in json.loads(text)["locations"]}
            for text in (shown[0], shown[2])
        ]
        for found in listed:
            entry = found["feedback_key"]
            assert entry["path"] == str(config.feedback_key_path())
            assert entry["exists"] is True
            assert entry["remove_with"] == "worsaga logout"
        assert "Feedback key:" in shown[1]
        assert all(value not in text for text in shown)

    def test_the_listing_names_the_store_entry_when_it_is_kept_there(
        self, memory_store, monkeypatch, capsys,
    ):
        _, key_entry = TestTheKeyInTheCredentialStore()._pointing(monkeypatch)

        _, out, _ = _run(["config"], capsys)

        assert f"'{key_entry[0]}' for '{key_entry[1]}'" in " ".join(out.split())
        # A listing never asks the store anything: it may be locked, or prompt.
        assert memory_store.calls == []

    @pytest.mark.parametrize("argv", [["logout"], ["purge", "--config", "--yes"]])
    def test_logout_removes_the_key_file_with_the_token(
        self, argv, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_TOKEN")
        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"url": SITE, "token": "t" * 32, "userid": USERID}))
        value = config.load_feedback_key().hex()

        code, out, err = _run(argv, capsys)

        assert code == 0
        assert not config.feedback_key_path().exists()
        assert "feedback" in out
        assert value not in out + err

    @pytest.mark.parametrize("argv", [["logout"], ["purge", "--config", "--yes"]])
    def test_logout_removes_the_key_from_the_store_beside_the_token(
        self, argv, memory_store, monkeypatch, capsys,
    ):
        token_entry, key_entry = TestTheKeyInTheCredentialStore()._pointing(monkeypatch)
        memory_store.entries[token_entry] = TestTheKeyInTheCredentialStore.TOKEN
        value = config.load_feedback_key().hex()
        assert key_entry in memory_store.entries

        code, out, err = _run(argv, capsys)

        assert code == 0
        assert memory_store.entries == {}
        assert value not in out + err

    def test_purge_all_leaves_the_key_alone(self, cache_path, monkeypatch, capsys):
        """--all never touches the configuration, and the key is kept with it."""
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(cache_path))
        _sync(_Gradebook(), cache_path)
        value = config.feedback_key_path().read_text()

        code, _, _ = _run(["purge", "--all", "--all-accounts", "--yes"], capsys)

        assert code == 0
        assert not cache_path.exists()
        assert config.feedback_key_path().read_text() == value

    def test_setup_for_another_account_takes_the_old_key_entry_with_its_token(
        self, memory_store, monkeypatch,
    ):
        token_entry, key_entry = TestTheKeyInTheCredentialStore()._pointing(monkeypatch)
        memory_store.entries[token_entry] = TestTheKeyInTheCredentialStore.TOKEN
        config.load_feedback_key()
        previous = json.loads(Path(config.DEFAULT_CONFIG_PATH).read_text())

        config.tidy_store_entries(
            previous, url="https://other.test.invalid", userid=8,
            token_storage="keyring",
        )

        assert token_entry not in memory_store.entries
        assert key_entry not in memory_store.entries


class TestTheKeyFileIsALocationLikeAnyOther:
    """An override can make the key file's name another location's file."""

    def _a_store_named_like_the_key(self):
        moved = config.feedback_key_path()
        moved.parent.mkdir(parents=True, exist_ok=True)
        with CacheStore(moved) as cache:
            cache.bind_principal(SCOPE, USERID)
            cache.commit()
        return moved

    @pytest.mark.parametrize("argv", [["logout"], ["purge", "--config", "--yes"]])
    def test_logout_refuses_and_deletes_neither(self, argv, monkeypatch, capsys):
        monkeypatch.delenv("WORSAGA_TOKEN")
        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"url": SITE, "token": "t" * 32, "userid": USERID}))
        moved = self._a_store_named_like_the_key()
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(moved))
        before = (path.read_bytes(), moved.read_bytes())

        code, out, err = _run(argv, capsys)

        assert code == 1
        assert (path.read_bytes(), moved.read_bytes()) == before
        assert "the feedback key and the sync cache are the same file" in (
            " ".join((out + err).split())
        )

    @pytest.mark.parametrize("backend", ["file", "store"])
    def test_credentials_named_like_the_keys_lock_are_refused_and_kept(
        self, backend, memory_store, monkeypatch,
    ):
        """--creds-path naming the lock the key is written under.

        Old enough for any lock of that name to be taken for one a stopped
        process left; it is a credentials file all the same, and wherever
        the key is kept, making it takes that lock first.
        """
        if backend == "store":
            token_entry, _ = TestTheKeyInTheCredentialStore()._pointing(monkeypatch)
            memory_store.entries[token_entry] = TestTheKeyInTheCredentialStore.TOKEN
        lock = config.feedback_key_lock_path()
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(json.dumps({"url": SITE, "token": "t" * 32, "userid": USERID}))
        old = time.time() - 3600
        os.utime(lock, (old, old))
        before = lock.read_bytes()

        with pytest.raises(config.FeedbackKeyError, match="the same file"):
            config.load_feedback_key(creds_path=lock)

        assert lock.read_bytes() == before
        assert config.load_feedback_key(create=False, creds_path=lock) is None

    def test_moving_the_key_into_the_store_leaves_a_file_that_is_no_key(
        self, memory_store, monkeypatch,
    ):
        token_entry, _ = TestTheKeyInTheCredentialStore()._pointing(monkeypatch)
        memory_store.entries[token_entry] = TestTheKeyInTheCredentialStore.TOKEN
        key = config.load_feedback_key()
        moved = self._a_store_named_like_the_key()
        before = moved.read_bytes()

        assert config.load_feedback_key() == key

        assert moved.read_bytes() == before


class TestTheRunRemovesOnlyTheKeyThePreviewListed:
    """``purge --config --yes`` carries out its listing, key entries included."""

    def _config(self, entry, *, token=None):
        content = {
            "url": SITE, "userid": USERID, "token_store": "keyring",
            "token_entry": {"service": entry[0], "username": entry[1]},
        }
        if token:
            content["token"] = token
        path = Path(config.DEFAULT_CONFIG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(content))

    def test_a_key_made_after_the_preview_is_left_and_named(
        self, memory_store, monkeypatch, capsys,
    ):
        from worsaga import purge
        from worsaga.cli import _print_purge

        token_entry, key_entry = TestTheKeyInTheCredentialStore()._pointing(monkeypatch)
        memory_store.entries[token_entry] = TestTheKeyInTheCredentialStore.TOKEN
        preview = purge.preview_purge(["config"])
        config.load_feedback_key()  # a sync, in between

        result = purge.run_purge(preview)

        target = next(t for t in result["targets"] if t["name"] == "config")
        assert target["status"] == "refused"
        assert "it would also remove the feedback key from" in target["error"]
        assert token_entry in memory_store.entries
        assert key_entry in memory_store.entries
        _print_purge(result)
        out = " ".join(capsys.readouterr().out.split())
        assert "not attempted: the stored token in" in out
        assert "removed the stored token" not in out

    def test_another_accounts_key_is_not_taken_for_the_one_listed(
        self, memory_store, monkeypatch,
    ):
        from worsaga import purge

        monkeypatch.delenv("WORSAGA_TOKEN")
        mine = credstore.entry_name(SITE, USERID)
        theirs = credstore.entry_name(SITE, USERID + 1)
        for entry, digit in ((mine, "a"), (theirs, "b")):
            memory_store.entries[credstore.key_entry_name(*entry)] = digit * 64
        self._config(mine, token="plain-token-in-the-file")
        preview = purge.preview_purge(["config"])
        self._config(theirs, token="plain-token-in-the-file")

        result = purge.run_purge(preview)

        target = next(t for t in result["targets"] if t["name"] == "config")
        assert target["status"] == "refused"
        assert credstore.key_entry_name(*theirs) in memory_store.entries
        assert credstore.key_entry_name(*mine) in memory_store.entries


class TestAKeyEntryALogoutCouldNotRemove:
    """Its entry is found from the config file's note, so the note stays."""

    @pytest.mark.parametrize("argv", [["logout"], ["purge", "--config", "--yes"]])
    @pytest.mark.parametrize("operation", ["read", "delete"])
    def test_keeps_the_note_that_finds_it_and_says_so(
        self, operation, argv, memory_store, monkeypatch, capsys,
    ):
        token_entry, key_entry = TestTheKeyInTheCredentialStore()._pointing(monkeypatch)
        memory_store.entries[token_entry] = TestTheKeyInTheCredentialStore.TOKEN
        config.load_feedback_key()
        assert key_entry in memory_store.entries
        real = getattr(credstore, f"{operation}_token")

        def refuses_the_key(service, username, *, what="token"):
            if what == config.FEEDBACK_KEY_WHAT:
                raise credstore.CredentialStoreError("the store said no")
            return real(service, username, what=what)

        monkeypatch.setattr(credstore, f"{operation}_token", refuses_the_key)

        code, out, err = _run(argv, capsys)

        assert code == 1
        assert key_entry in memory_store.entries
        assert token_entry not in memory_store.entries  # what could go, went
        kept = json.loads(Path(config.DEFAULT_CONFIG_PATH).read_text())
        assert kept["token_store"] == "keyring"
        assert "feedback key" in " ".join((out + err).split())


def test_a_bare_fingerprint_the_pass_keys_stays_an_older_shape():
    """An older fingerprint is itself a digest over the grade; it is keyed too."""
    from worsaga.grademeta import rekey_grade_row

    payload = {"grade_display": "70.00", "feedback_hash": feedback_digest(FIRST)}
    bare = "a" * 64

    rekeyed, fingerprint = rekey_grade_row(bare, payload, b"k" * 32)

    assert fingerprint_version(fingerprint) == 1
    assert fingerprint != bare
    assert rekeyed["feedback_hash"] == feedback_hash(FIRST, b"k" * 32)
