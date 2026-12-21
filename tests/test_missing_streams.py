"""Both entry points, run by a process that was given no standard streams.

``pythonw.exe`` starts Python with ``sys.stdout`` and ``sys.stderr`` of
None, and a host can start a process the same way. The command line and
the MCP server have to work there as they work anywhere else: nothing to
print to is not a failure, and what would have gone to the missing
stream must not fall through to stdout, which ``print(file=None)`` does,
and which for the MCP server is the protocol itself.
"""

import io
import json
import sys
from unittest.mock import patch

import pytest

from worsaga import cli, notices
from worsaga.demo import DemoMoodleClient


def _exit_code(argv):
    """Run the CLI; return the exit code it ended with (None for none)."""
    try:
        cli.main(argv)
    except SystemExit as exc:
        return exc.code
    return None


class TestTheCommandLine:
    def test_a_command_runs_without_an_error_stream(self, monkeypatch):
        monkeypatch.setattr(sys, "stderr", None)
        assert _exit_code(["--demo", "sync", "-q"]) in (None, 0)
        assert sys.stderr is None

    def test_a_command_runs_with_no_streams_at_all(self, monkeypatch):
        # Not quiet: the progress lines and the summary have nowhere to go.
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)
        assert _exit_code(["--demo", "sync"]) in (None, 0)
        assert _exit_code(["--demo", "--json", "courses"]) in (None, 0)
        assert sys.stdout is None and sys.stderr is None

    def test_stderr_text_does_not_land_in_the_json_answer(
        self, monkeypatch, capsys,
    ):
        """stdout is there, stderr is not: what was meant for stderr is
        dropped, not printed into the answer by print(file=None)."""
        monkeypatch.setattr(sys, "stderr", None)
        assert _exit_code(
            ["--demo", "--json", "download", "ECON101", "--week", "1"],
        ) in (None, 0)
        assert sys.stderr is None
        answer = json.loads(capsys.readouterr().out)
        assert answer

    def test_the_notice_is_not_spent_on_a_discarded_stream(
        self, monkeypatch, tmp_path,
    ):
        seen = {}

        def _announce(argv):
            seen["shown"] = notices.announce_third_party_collection(
                "https://moodle.example.invalid", path=tmp_path / "n.json",
            )

        monkeypatch.setattr(cli, "_main", _announce)
        monkeypatch.setattr(sys, "stderr", None)
        assert _exit_code(["courses"]) in (None, 0)
        assert seen["shown"] is False
        assert not (tmp_path / "n.json").exists()

    def test_a_crash_without_an_error_stream_still_ends_on_1(self, monkeypatch):
        """Not on a second failure about a stream it never had."""
        def _crash(argv):
            raise RuntimeError("the command failed")

        monkeypatch.setattr(cli, "_main", _crash)
        monkeypatch.setattr(sys, "stderr", None)
        assert _exit_code(["--demo", "courses"]) == 1
        assert sys.stderr is None


@pytest.fixture
def server():
    pytest.importorskip("mcp")
    from worsaga import mcp_server

    return mcp_server


class TestTheServer:
    def test_it_starts_and_serves_without_an_error_stream(
        self, server, monkeypatch, capsys,
    ):
        during = {}

        def _session():
            during["stderr"] = sys.stderr

        monkeypatch.setattr(server.mcp, "run", _session)
        monkeypatch.setattr(sys, "stderr", None)
        server.main()

        assert "stderr" in during
        assert during["stderr"] is None
        assert sys.stderr is None
        # The profile line is not printed anywhere else instead: stdout
        # is the protocol.
        assert capsys.readouterr().out == ""

    def test_without_an_error_stream_the_notice_is_neither_shown_nor_spent(
        self, server, monkeypatch, capsys,
    ):
        client = DemoMoodleClient()
        answered = {}

        def _session():
            with patch.object(server, "_get_client", return_value=client):
                answered["messages"] = server.get_messages(since_days=30)

        monkeypatch.setattr(server.mcp, "run", _session)
        monkeypatch.setattr(sys, "stderr", None)
        server.main()

        assert answered["messages"]
        assert notices.notice_shown(client.base_url) is False
        assert capsys.readouterr().out == ""

    def test_a_closed_error_stream_costs_only_the_profile_line(
        self, server, monkeypatch,
    ):
        closed = io.StringIO()
        closed.close()
        ran = []
        monkeypatch.setattr(server.mcp, "run", lambda: ran.append(True))
        monkeypatch.setattr(sys, "stderr", closed)
        server.main()
        assert ran == [True]
        assert sys.stderr is closed


class TestWarningsWithNoErrorStream:
    """A warning meant for stderr goes nowhere when there is no stderr.

    ``print(..., file=None)`` writes to stdout, and an MCP host that hands
    the server only its two protocol pipes would then read a warning line
    where it expects a JSON-RPC message.
    """

    def test_an_unknown_capability(self, server, monkeypatch, capsys):
        monkeypatch.setattr(sys, "stderr", None)
        assert server.resolve_capabilities("sync,not-a-capability") == {"sync"}
        assert capsys.readouterr().out == ""

    def test_a_relative_location_override(self, monkeypatch, capsys):
        from worsaga import config

        monkeypatch.setattr(sys, "stderr", None)
        monkeypatch.setattr(config, "_reported_overrides", set())
        assert config._absolute_override(
            "WORSAGA_CACHE_PATH", "relative/cache.db",
        ) is None
        assert capsys.readouterr().out == ""

    def test_a_windows_access_list_that_could_not_be_set(
        self, monkeypatch, capsys, tmp_path,
    ):
        from worsaga import secureio

        monkeypatch.setattr(sys, "stderr", None)
        monkeypatch.setattr(secureio, "_reported_access_problems", set())
        secureio._report_access_problem(
            tmp_path / "cache.db", "access denied", directory=False,
        )
        assert capsys.readouterr().out == ""

    def test_an_interrupted_config_write(self, monkeypatch, capsys):
        from worsaga import config

        monkeypatch.setattr(sys, "stderr", None)
        config._warn_interrupted("the credential store was put back")
        assert capsys.readouterr().out == ""
