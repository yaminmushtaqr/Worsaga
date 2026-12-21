"""Canary tests for the suite's own isolation (see tests/conftest.py).

If any of these fail, the test suite can see the developer's real Moodle
credentials, and a bug in the code under test can transmit them. That has
happened once already, which is why these exist.
"""

import urllib.request

import pytest

from worsaga import cli as cli_module
from worsaga import config as config_module
from worsaga.cache import default_cache_path
from worsaga.config import MoodleConfig
from worsaga.textindex import default_index_path

from conftest import FAKE_TOKEN, FAKE_URL, FAKE_USERID


class TestCredentialIsolation:
    def test_load_sees_only_the_fake_environment(self):
        config = MoodleConfig.load()
        assert config.url == FAKE_URL
        assert config.token == FAKE_TOKEN
        assert config.userid == int(FAKE_USERID)

    def test_the_fake_site_is_unroutable(self):
        # RFC 6761 reserves .invalid, so even a leaked request goes nowhere.
        assert MoodleConfig.load().url.endswith(".invalid")

    def test_platform_config_path_is_inside_tmp(self, tmp_path):
        assert config_module._PLATFORM_CONFIG_PATH.is_relative_to(tmp_path)
        assert config_module._PLATFORM_CONFIG_DIR.is_relative_to(tmp_path)
        assert config_module.DEFAULT_CONFIG_PATH.is_relative_to(tmp_path)

    def test_modules_holding_a_copy_are_redirected_too(self, tmp_path):
        # cli imported DEFAULT_CONFIG_PATH by value; patching only the
        # definition would have left this one pointing at the real file.
        assert cli_module.DEFAULT_CONFIG_PATH.is_relative_to(tmp_path)

    def test_no_real_config_file_is_visible(self):
        assert not config_module._PLATFORM_CONFIG_PATH.exists()
        assert config_module._find_config_file() is None


class TestTheDevelopersSyncChoicesStayOutside:
    @pytest.mark.parametrize("name", [
        "WORSAGA_SYNC_CATEGORIES", "WORSAGA_SYNC_STORE_FEEDBACK",
    ])
    def test_none_reaches_a_test(self, name, monkeypatch):
        import os

        assert name not in os.environ
        monkeypatch.undo()  # what several tests do part-way through
        assert name not in os.environ


class TestStoreIsolation:
    def test_cache_and_index_default_into_tmp(self, tmp_path):
        assert default_cache_path().is_relative_to(tmp_path)
        assert default_index_path().is_relative_to(tmp_path)


class TestIsolationSurvivesATestsOwnUndo:
    """``monkeypatch.undo()`` in a test must drop that test's patches only.

    Several tests call it part-way through. When the isolation was made
    with the same fixture, every redirect below went with it, and the
    rest of such a test ran against the developer's real config
    directory, stores and credential store.
    """

    def test_every_location_stays_inside_the_test(self, tmp_path, monkeypatch):
        import os

        import worsaga
        from worsaga import credstore
        from worsaga.config import default_downloads_dir, default_state_dir

        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "moved.db"))
        monkeypatch.undo()

        # Plain values first, so that were the isolation gone, this fails
        # before anything below has so much as looked at a real path.
        for name, path in {
            "config dir": config_module._PLATFORM_CONFIG_DIR,
            "config path": config_module._PLATFORM_CONFIG_PATH,
            "config default": config_module.DEFAULT_CONFIG_PATH,
            "cli's copy": cli_module.DEFAULT_CONFIG_PATH,
            "package's copy": getattr(
                worsaga, "DEFAULT_CONFIG_PATH", config_module.DEFAULT_CONFIG_PATH,
            ),
            "feedback key": config_module.feedback_key_path(),
        }.items():
            assert path.is_relative_to(tmp_path), (name, path)
        for variable in ("WORSAGA_CACHE_PATH", "WORSAGA_INDEX_PATH",
                         "WORSAGA_STATE_DIR", "WORSAGA_DOWNLOADS_DIR"):
            assert os.environ.get(variable, "").startswith(str(tmp_path)), variable
        assert default_cache_path() == tmp_path / "cache.db"
        for name, path in {
            "index": default_index_path(),
            "state": default_state_dir(),
            "downloads": default_downloads_dir(),
        }.items():
            assert path.is_relative_to(tmp_path), (name, path)
        assert "WORSAGA_CREDS_PATH" not in os.environ
        assert os.environ["WORSAGA_TOKEN"] == FAKE_TOKEN
        assert credstore.status().state == credstore.NOT_INSTALLED
        assert os.environ["PYTHON_KEYRING_BACKEND"] == "keyring.backends.null.Keyring"
        with pytest.raises(AssertionError, match="unmocked network call"):
            urllib.request.urlopen("https://moodle.test.invalid")


class TestNetworkIsolation:
    def test_urlopen_is_blocked(self):
        with pytest.raises(AssertionError, match="unmocked network call"):
            urllib.request.urlopen("https://moodle.test.invalid")

    def test_the_client_wire_seam_is_blocked(self):
        # The client opens requests through its own no-redirect opener, not
        # through urlopen, so blocking urlopen alone would no longer stop
        # it. This is the name that actually reaches the network now.
        import worsaga.client as client_module

        with pytest.raises(AssertionError, match="unmocked network call"):
            client_module._open_url(
                urllib.request.Request("https://moodle.test.invalid"),
            )

    def test_a_real_client_call_cannot_reach_the_network(self):
        from worsaga.client import MoodleClient

        client = MoodleClient(MoodleConfig.load())
        with pytest.raises(AssertionError, match="unmocked network call"):
            client.site_info()
