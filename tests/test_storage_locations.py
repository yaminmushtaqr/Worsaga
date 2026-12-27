"""``worsaga config`` and ``worsaga doctor`` show every place data is kept.

Both print the same inventory: each location, whether anything is there,
how big it is, the variable that overrides it, and the command that
removes it. These tests read it through the commands themselves.
"""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from worsaga import autosync, config, purge
from worsaga.cache import CacheStore, default_cache_path
from worsaga.cli import main
from worsaga.config import default_downloads_dir, default_state_dir
from worsaga.principal import scope_key
from worsaga.textindex import default_index_path

SITE = "https://moodle.test.invalid"

EVERY_LOCATION = [
    "config", "feedback_key", "cache", "cache_demo", "index", "index_demo",
    "downloads", "state", "autosync",
]


@pytest.fixture(autouse=True)
def autosync_on_this_test_only(tmp_path, monkeypatch):
    """Point the auto-sync record into the test, and forbid the scheduler."""
    monkeypatch.setattr(
        autosync, "autosync_record_path", lambda: tmp_path / "autosync.json",
    )
    monkeypatch.setattr(
        autosync, "autosync_status",
        lambda: pytest.fail("listing locations asked the scheduler"),
    )


def _run(argv, capsys):
    code = 0
    try:
        main(argv)
    except SystemExit as exc:
        code = exc.code or 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _locations(capsys, argv=("config",)):
    _, out, _ = _run(["--json", *argv], capsys)
    return {entry["name"]: entry for entry in json.loads(out)["locations"]}


def _fill_cache():
    scope = scope_key(SITE, 42)
    with CacheStore() as store:
        store.begin_immediate()
        store.bind_principal(scope, 42)
        store.upsert_item(scope, "files", "k", "fp", {"title": "t"}, now=1)
        store.commit()


class TestConfigListsEveryLocation:
    def test_every_location_is_listed_in_a_fixed_order(self, capsys):
        _, out, _ = _run(["--json", "config"], capsys)

        payload = json.loads(out)
        assert [entry["name"] for entry in payload["locations"]] == EVERY_LOCATION
        for entry in payload["locations"]:
            assert Path(entry["path"]).is_absolute(), entry["name"]
            for key in ("label", "exists", "size_bytes", "env", "holds",
                        "remove_with", "files"):
                assert key in entry, (entry["name"], key)

    def test_the_answers_it_already_gave_are_still_there(self, capsys):
        _, out, _ = _run(["--json", "config"], capsys)

        payload = json.loads(out)
        for key in ("config_path", "config_dir", "downloads_dir", "cache_path",
                    "index_path", "state_dir", "found", "os"):
            assert key in payload, key

    def test_paths_are_the_ones_the_commands_write(self, tmp_path, capsys):
        found = _locations(capsys)

        assert Path(found["config"]["path"]) == Path(config.DEFAULT_CONFIG_PATH)
        assert Path(found["cache"]["path"]) == default_cache_path()
        assert Path(found["cache_demo"]["path"]) == tmp_path / "cache-demo.db"
        assert Path(found["index"]["path"]) == default_index_path()
        assert Path(found["index_demo"]["path"]) == tmp_path / "search-demo.db"
        assert Path(found["downloads"]["path"]) == default_downloads_dir()
        assert Path(found["state"]["path"]) == default_state_dir()
        assert Path(found["autosync"]["path"]) == tmp_path / "autosync.json"

    def test_each_names_the_variable_that_overrides_it(self, capsys):
        found = _locations(capsys)

        assert {name: entry["env"] for name, entry in found.items()} == {
            "config": "WORSAGA_CREDS_PATH",
            "feedback_key": None,
            "cache": "WORSAGA_CACHE_PATH",
            "cache_demo": "WORSAGA_CACHE_PATH",
            "index": "WORSAGA_INDEX_PATH",
            "index_demo": "WORSAGA_INDEX_PATH",
            "downloads": "WORSAGA_DOWNLOADS_DIR",
            "state": "WORSAGA_STATE_DIR",
            "autosync": None,
        }

    def test_each_names_the_command_that_removes_it(self, capsys):
        found = _locations(capsys)

        assert found["config"]["remove_with"] == "worsaga logout"
        assert found["cache"]["remove_with"] == "worsaga purge --cache"
        assert found["index_demo"]["remove_with"] == "worsaga purge --index"
        assert found["downloads"]["remove_with"] == "worsaga purge --downloads"
        assert found["state"]["remove_with"] == "worsaga purge --state"
        assert found["autosync"]["remove_with"] == "worsaga auto-sync remove"

    def test_nothing_is_there_before_anything_is_written(self, tmp_path, capsys):
        found = _locations(capsys)

        assert not any(entry["exists"] for entry in found.values())
        assert all(entry["size_bytes"] == 0 for entry in found.values())
        # Looking is not creating.
        assert list(tmp_path.iterdir()) == []

    def test_existence_and_size_follow_what_is_on_disk(self, capsys):
        _fill_cache()
        cache = default_cache_path()
        journal = cache.with_name(cache.name + "-journal")
        journal.write_bytes(b"x" * 10)
        downloads = default_downloads_dir()
        (downloads / "ECON101").mkdir(parents=True)
        (downloads / "ECON101" / "slides.pdf").write_bytes(b"x" * 300)
        (downloads / "pack.md").write_bytes(b"x" * 50)

        found = _locations(capsys)

        assert found["cache"]["exists"] is True
        assert found["cache"]["size_bytes"] == cache.stat().st_size + 10
        assert [Path(item["path"]).name for item in found["cache"]["files"]] == [
            "cache.db", "cache.db-journal",
        ]
        assert found["downloads"]["exists"] is True
        assert found["downloads"]["file_count"] == 2
        assert found["downloads"]["size_bytes"] == 350
        assert found["index"]["exists"] is False

    def test_the_state_directory_says_what_lives_in_it(self, capsys):
        state = default_state_dir()
        state.mkdir(parents=True)
        (state / "syncstate.json").write_text("{}")

        entry = _locations(capsys)["state"]

        files = {Path(item["path"]).name: item for item in entry["files"]}
        assert list(files) == [
            "backpressure.json", "syncstate.json", "syncstate.lock",
            "notices.json", "notices.lock",
        ]
        assert files["syncstate.json"]["exists"] is True
        assert files["backpressure.json"]["exists"] is False
        assert all(item["what"] for item in entry["files"])
        assert entry["exists"] is True
        assert entry["size_bytes"] == 2

    @pytest.mark.parametrize(("name", "variable"), [
        ("state", "WORSAGA_STATE_DIR"), ("downloads", "WORSAGA_DOWNLOADS_DIR"),
    ])
    def test_a_file_where_a_directory_goes_is_a_problem(
        self, tmp_path, monkeypatch, capsys, name, variable,
    ):
        target = tmp_path / "not-a-directory"
        target.write_text("a file\n")
        monkeypatch.setenv(variable, str(target))

        entry = _locations(capsys)[name]

        # There, and nothing Worsaga could measure.
        assert (entry["exists"], entry["measured"]) == (True, False)
        assert "exists and is not a directory" in entry["error"]
        _, out, _ = _run(["config"], capsys)
        assert out.count("not measured; override: " + variable) == 1

        monkeypatch.setenv(variable, str(tmp_path / "nothing-yet"))
        assert "error" not in _locations(capsys)[name]

    def test_a_credentials_file_of_the_users_is_listed_as_theirs(
        self, tmp_path, monkeypatch, capsys,
    ):
        theirs = tmp_path / "theirs.json"
        theirs.write_text(json.dumps({"url": SITE, "token": "their-own-token"}))
        monkeypatch.setenv("WORSAGA_CREDS_PATH", str(theirs))

        found = _locations(capsys)

        entry = found["credentials_file"]
        assert Path(entry["path"]) == theirs.resolve()
        assert entry["exists"] is True
        assert entry["remove_with"] == "edit or delete it yourself"
        # Worsaga's own is still listed: it is still a place it writes.
        assert "config" in found

    def test_a_credentials_file_named_on_the_command_line_is_listed(
        self, tmp_path, capsys,
    ):
        theirs = tmp_path / "theirs.json"
        theirs.write_text(json.dumps({"url": SITE}))

        _, out, _ = _run(
            ["--json", "--creds-path", str(theirs), "config"], capsys,
        )

        names = [entry["name"] for entry in json.loads(out)["locations"]]
        assert "credentials_file" in names

    def test_the_token_is_never_part_of_the_answer(self, monkeypatch, capsys):
        monkeypatch.delenv("WORSAGA_TOKEN")
        stored = Path(config.DEFAULT_CONFIG_PATH)
        stored.parent.mkdir(parents=True)
        stored.write_text(json.dumps(
            {"url": SITE, "token": "stored-token-never-shown"},
        ))

        _, as_json, _ = _run(["--json", "config"], capsys)
        _, as_text, _ = _run(["config"], capsys)

        assert "stored-token-never-shown" not in as_json + as_text
        assert json.loads(as_json)["locations"][0]["exists"] is True

    def test_a_downloads_override_that_is_not_worsagas_is_not_walked(
        self, tmp_path, monkeypatch, capsys,
    ):
        home = tmp_path / "home" / "student"
        home.mkdir(parents=True)
        (home / "thesis.docx").write_bytes(b"years of work")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        monkeypatch.setenv("WORSAGA_DOWNLOADS_DIR", str(home))
        monkeypatch.setattr(
            purge, "_scan_tree",
            lambda top: pytest.fail("walked a directory that is not Worsaga's"),
        )

        entry = _locations(capsys)["downloads"]

        assert entry["exists"] is True
        assert entry["measured"] is False
        assert "it is your home directory" in entry["note"]

    @pytest.mark.parametrize("platform, expected", [
        ("macos", [".plist"]),
        ("linux", [".service", ".timer"]),
        ("windows", []),
    ])
    def test_the_scheduler_files_of_each_platform_are_listed(
        self, platform, expected, monkeypatch, capsys,
    ):
        monkeypatch.setattr(autosync, "autosync_platform", lambda: platform)

        entry = _locations(capsys)["autosync"]

        names = [Path(item["path"]).name for item in entry["files"]]
        assert names[0] == "autosync.json"
        assert [Path(name).suffix for name in names[1:]] == expected

    def test_a_file_others_can_read_is_said_to_be(self, monkeypatch, capsys):
        _fill_cache()
        assert all(
            "others_can_read" not in entry
            for entry in _locations(capsys).values()
        )
        cache = str(default_cache_path())
        monkeypatch.setattr(
            purge.secureio, "others_can_read", lambda path: str(path) == cache,
        )
        shared = {
            name for name, entry in _locations(capsys).items()
            if entry.get("others_can_read")
        }
        assert shared == {"cache"}
        _, out, _ = _run(["config"], capsys)
        assert out.count("other accounts on this computer are allowed") == 1

    def test_human_output_shows_it_all(self, capsys):
        _fill_cache()

        code, out, _ = _run(["config"], capsys)

        assert code == 0
        assert "Stored on this machine:" in out
        for label in ("Config file:", "Sync cache:", "Demo sync cache:",
                      "Search index:", "Demo search index:", "Downloads:",
                      "State directory:", "Auto-sync record:"):
            assert label in out, label
        assert str(default_cache_path()) in out
        assert "override: WORSAGA_CACHE_PATH" in out
        assert "override: WORSAGA_STATE_DIR" in out
        assert "no override" in out
        assert "not there yet" in out
        assert "removed by: worsaga purge --cache" in out
        assert "- syncstate.json: not there" in out
        assert "'worsaga purge' lists what can be deleted" in out
        # The lines it has always printed are still the first thing there.
        assert out.startswith("Config file:") or out.startswith("No config file")


class TestABrokenConfigurationStillGetsAnAnswer:
    """One location that cannot be worked out costs that entry, not the list."""

    @pytest.mark.parametrize("argv", [("--json", "config")])
    def test_a_store_override_naming_a_drive_root(
        self, argv, tmp_path, monkeypatch, capsys,
    ):
        monkeypatch.setenv("WORSAGA_CACHE_PATH", tmp_path.anchor)

        code, out, _ = _run(list(argv), capsys)

        assert code == 0
        found = {entry["name"]: entry for entry in json.loads(out)["locations"]}
        assert list(found) == EVERY_LOCATION
        assert "error" in found["cache_demo"]
        assert "error" not in found["index"]

    def test_the_human_listing_names_the_problem(
        self, tmp_path, monkeypatch, capsys,
    ):
        monkeypatch.setenv("WORSAGA_CACHE_PATH", tmp_path.anchor)

        code, out, _ = _run(["config"], capsys)

        assert code == 0
        assert "problem: could not be worked out" in out
        assert "Search index:" in out

    def test_a_credentials_file_that_cannot_be_read(self, monkeypatch, capsys):
        monkeypatch.delenv("WORSAGA_TOKEN")
        stored = Path(config.DEFAULT_CONFIG_PATH)
        stored.parent.mkdir(parents=True)
        stored.write_text("{}")

        def unreadable(path):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(config, "_load_config_file", unreadable)

        code, out, _ = _run(["--json", "doctor"], capsys)

        payload = json.loads(out)
        assert code == 1
        assert payload["ok"] is False
        assert "Permission denied" in payload["error"]
        assert [e["name"] for e in payload["locations"]] == EVERY_LOCATION

    def test_a_credential_store_that_cannot_be_used(
        self, unusable_store, monkeypatch, capsys,
    ):
        monkeypatch.delenv("WORSAGA_TOKEN")
        stored = Path(config.DEFAULT_CONFIG_PATH)
        stored.parent.mkdir(parents=True)
        stored.write_text(json.dumps(
            {"url": SITE, "userid": 42, "token_store": "keyring"},
        ))

        _, config_out, _ = _run(["--json", "config"], capsys)
        code, doctor_out, _ = _run(["--json", "doctor"], capsys)
        listing_code, listing, _ = _run(["purge", "--config"], capsys)

        found = {e["name"]: e for e in json.loads(config_out)["locations"]}
        assert list(found) == EVERY_LOCATION
        assert "credential store" in found["config"]["note"]
        payload = json.loads(doctor_out)
        assert code == 1
        assert payload["ok"] is False
        assert [e["name"] for e in payload["locations"]] == EVERY_LOCATION
        assert listing_code == 0
        assert "cannot be reached" in " ".join(listing.split())

    def test_two_locations_that_are_one_file_are_named(
        self, tmp_path, monkeypatch, capsys,
    ):
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "cache-demo.db"))

        found = _locations(capsys)

        assert "are the same file" in found["index"]["error"]
        assert "are the same file" in found["cache_demo"]["error"]


class TestACredentialsFileThatCannotBeLookedAt:
    """Finding the file and reading it can each fail; neither costs the answer."""

    @pytest.fixture
    def named(self, tmp_path, monkeypatch):
        monkeypatch.delenv("WORSAGA_TOKEN")
        path = tmp_path / "creds.json"
        path.write_text(json.dumps({"url": SITE, "userid": 42}))
        return path

    def _payload(self, capsys, argv):
        code, out, _ = _run(argv, capsys)
        return code, json.loads(out)

    @pytest.mark.parametrize("command", ["config", "doctor"])
    def test_a_file_that_cannot_be_found_out_about(
        self, command, named, monkeypatch, capsys,
    ):
        real = Path.is_file

        def is_file(self, *args, **kwargs):
            if self == named:
                raise PermissionError(13, "Permission denied")
            return real(self, *args, **kwargs)

        monkeypatch.setattr(Path, "is_file", is_file)

        _, payload = self._payload(
            capsys, ["--json", "--creds-path", str(named), command],
        )

        names = [entry["name"] for entry in payload["locations"]]
        assert names == [*EVERY_LOCATION[:2], "credentials_file", *EVERY_LOCATION[2:]]
        entry = {e["name"]: e for e in payload["locations"]}["credentials_file"]
        assert "Permission denied" in entry["error"]
        assert payload["token"]["in_use"] == "unknown"

    def test_a_file_that_cannot_be_opened(self, named, monkeypatch, capsys):
        real = config._load_config_file

        def load(path):
            if Path(path) == named:
                raise PermissionError(13, "Permission denied")
            return real(path)

        monkeypatch.setattr(config, "_load_config_file", load)

        code, payload = self._payload(
            capsys, ["--json", "--creds-path", str(named), "config"],
        )

        assert code == 0
        entry = {e["name"]: e for e in payload["locations"]}["credentials_file"]
        assert "Permission denied" in entry["error"]
        assert payload["token"]["in_use"] == "unknown"
        assert payload["token"]["file_holds_token"] is None


class TestSecretsAreKnownBeforeAnythingWarns:
    @pytest.mark.parametrize("argv", [
        ["config"], ["--json", "config"], ["doctor"], ["purge"], ["logout"],
    ])
    def test_a_relative_override_holding_the_token(
        self, argv, monkeypatch, capsys,
    ):
        """The override is refused with a warning that quotes it."""
        from worsaga.redact import forget_secrets

        token = "0123456789abcdef" * 2
        monkeypatch.delenv("WORSAGA_TOKEN")
        stored = Path(config.DEFAULT_CONFIG_PATH)
        stored.parent.mkdir(parents=True)
        stored.write_text(json.dumps({"url": SITE, "token": token, "userid": 42}))
        monkeypatch.setenv("WORSAGA_INDEX_PATH", f"stores/{token}.db")
        config._forget_override_warnings()
        forget_secrets()

        _, out, err = _run(argv, capsys)

        assert "must be an absolute path" in err
        assert token not in out + err


class TestDemoConfigNamesOnlyWhatDemoModeUses:
    """``--demo config`` answered with the real configuration's places.

    It did not read the config file's contents, but it looked for the
    file and said whether there was one, and named the real config
    folder, cache, index and state directory - none of which a demo uses.
    """

    @pytest.fixture
    def config_file_not_looked_for(self, monkeypatch):
        from worsaga import cli

        def _looked(*args, **kwargs):
            raise AssertionError("demo mode looked for the config file")

        monkeypatch.setattr(cli, "_find_config_file", _looked)

    @pytest.mark.parametrize("how", ["flag", "env"])
    def test_structured(self, capsys, monkeypatch, config_file_not_looked_for, how):
        from worsaga.cache import demo_cache_path
        from worsaga.textindex import demo_index_path

        if how == "env":
            monkeypatch.setenv("WORSAGA_DEMO", "1")
        argv = ["--json", "config"] if how == "env" else [
            "--demo", "--json", "config",
        ]
        code, out, _ = _run(argv, capsys)
        payload = json.loads(out)
        assert code == 0
        assert payload["demo"] is True
        assert payload["cache_path"] == str(demo_cache_path())
        assert payload["index_path"] == str(demo_index_path())
        assert payload["downloads_dir"] == str(default_downloads_dir())
        for real in ("config_path", "config_dir", "state_dir", "found"):
            assert real not in payload
        for real in (default_cache_path(), default_index_path(),
                     default_state_dir(), config.DEFAULT_CONFIG_PATH):
            assert str(real) not in out

    def test_human(self, capsys, config_file_not_looked_for):
        from worsaga.cache import demo_cache_path

        code, out, _ = _run(["--demo", "config"], capsys)
        assert code == 0
        assert str(demo_cache_path()) in out
        assert "Config file" not in out and "No config file" not in out
        for real in (default_cache_path(), default_state_dir(),
                     config.DEFAULT_CONFIG_PATH):
            assert str(real) not in out


class TestDoctorListsThemToo:
    def test_not_in_demo_mode(self, capsys):
        """The listing reads the config file, which demo mode never does."""
        code, out, _ = _run(["--demo", "--json", "doctor"], capsys)

        payload = json.loads(out)
        assert code == 0
        assert payload["locations"] == []
        assert "worsaga config" in payload["locations_note"]

    def test_not_in_demo_mode_human(self, capsys):
        code, out, _ = _run(["--demo", "doctor"], capsys)

        assert code == 0
        assert out.startswith("OK")
        assert "Stored on this machine:" not in out
        assert "without --demo" in out

    @patch("worsaga.cli.test_connection")
    def test_a_passing_check(self, connection, capsys):
        connection.return_value = {
            "userid": 42, "username": "student", "sitename": "A Moodle",
        }

        code, out, _ = _run(["--json", "doctor"], capsys)

        payload = json.loads(out)
        assert code == 0
        assert payload["ok"] is True
        assert [e["name"] for e in payload["locations"]] == EVERY_LOCATION

    @patch("worsaga.cli.test_connection")
    def test_a_passing_check_human(self, connection, capsys):
        connection.return_value = {
            "userid": 42, "username": "student", "sitename": "A Moodle",
        }

        _, out, _ = _run(["doctor"], capsys)

        assert out.startswith("OK")
        assert "Stored on this machine:" in out

    def test_a_failing_check_still_says_where_things_are(
        self, monkeypatch, capsys,
    ):
        """The first question a failure raises is which config that was."""
        monkeypatch.delenv("WORSAGA_TOKEN")

        code, out, _ = _run(["--json", "doctor"], capsys)

        payload = json.loads(out)
        assert code == 1
        assert payload["ok"] is False
        assert [e["name"] for e in payload["locations"]] == EVERY_LOCATION

    @patch("worsaga.cli.test_connection", side_effect=RuntimeError("refused"))
    def test_a_refused_connection_says_where_to_find_them(
        self, connection, capsys,
    ):
        """The reason comes first and alone; the list is one command away."""
        code, out, _ = _run(["doctor"], capsys)

        assert code == 1
        assert out.startswith("FAIL: refused")
        assert "Run 'worsaga config' to see which config file" in out
        assert "Stored on this machine:" not in out

    @patch("worsaga.cli.test_connection", side_effect=RuntimeError("refused"))
    def test_a_refused_connection_lists_them_as_json(self, connection, capsys):
        code, out, _ = _run(["--json", "doctor"], capsys)

        payload = json.loads(out)
        assert code == 1
        assert [e["name"] for e in payload["locations"]] == EVERY_LOCATION
