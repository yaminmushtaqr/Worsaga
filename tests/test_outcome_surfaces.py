"""CLI and MCP behaviour for sync outcomes, rate limits, and the lock.

These are the surfaces an unattended caller actually branches on: the
exit code of ``worsaga sync``, the ``outcome`` field on the MCP payload,
and the one-line messages a human reads on stderr.
"""

import email.message
import json
import urllib.error

import pytest
from unittest.mock import patch

from worsaga import cli as cli_module
from worsaga import syncstate
from worsaga.cli import main
from worsaga.client import (
    DOWNLOAD_ERROR_CODES,
    DownloadError,
    MoodleClient,
    MoodleRateLimitedError,
    MoodleRequestError,
    MoodleResponseError,
)
from worsaga.config import MoodleConfig

SITE = "https://moodle.example.edu"


def _result(outcome, **extra):
    payload = {
        "site": SITE,
        "synced_at": 1_800_000_000,
        "outcome": outcome,
        "categories": {
            name: {"synced": outcome in ("success", "partial"), "items": 0,
                   "new": 0, "updated": 0, "adopted": 0, "baseline": False}
            for name in ("deadlines", "files", "grades", "forums")
        },
        "changes": [],
        "warnings": [],
        "cache_path": "/tmp/cache.db",
    }
    payload.update(extra)
    return payload


class TestCliSyncExitCode:
    def test_success_exits_zero(self, capsys, tmp_path, monkeypatch):
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cache.db"))
        main(["--demo", "sync", "-q"])
        assert "Synced" in capsys.readouterr().out

    def test_total_failure_exits_one(self, capsys):
        failed = _result("failed", warnings=["courses: network down"],
                         failure_class="network")
        with patch.object(cli_module, "run_sync", return_value=failed):
            with pytest.raises(SystemExit) as exc:
                main(["--demo", "sync", "-q"])
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "the sync failed" in err
        assert "network down" in err

    def test_a_refused_write_does_not_blame_the_connection(self, capsys):
        """A store this build will not write into fetched everything fine.

        Both this and a total fetch failure write nothing and exit 1, so
        they used to print the same headline — which sends somebody whose
        network and token are working off to check their network and
        token. The remedy is in the warning; the headline must not
        contradict it.
        """
        refused = _result(
            "failed",
            warnings=["nothing was written to the local cache: it was "
                      "written by a newer Worsaga"],
            write_refused=True,
        )
        with patch.object(cli_module, "run_sync", return_value=refused):
            with pytest.raises(SystemExit) as exc:
                main(["--demo", "sync", "-q"])
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "could not be saved" in err
        assert "newer Worsaga" in err
        # The claim that would be false here, in the words it would use.
        assert "nothing could be fetched" not in err

    def test_partial_still_exits_zero(self, capsys):
        partial = _result("partial", warnings=["forums: unavailable"])
        partial["categories"]["forums"]["synced"] = False
        with patch.object(cli_module, "run_sync", return_value=partial):
            main(["--demo", "sync"])
        captured = capsys.readouterr()
        assert "Synced" in captured.out
        # Partial output keeps reporting its warnings exactly as before.
        assert "forums: unavailable" in captured.err

    def test_skipped_exits_zero_with_a_clear_line(self, capsys):
        skipped = _result(
            "skipped", warnings=["another Worsaga sync is already running"],
            skipped_reason="sync_in_progress",
        )
        with patch.object(cli_module, "run_sync", return_value=skipped):
            main(["--demo", "sync"])
        out = capsys.readouterr().out
        assert "Sync skipped" in out
        assert "already running" in out

    def test_json_mode_carries_the_outcome_and_the_exit_code(self, capsys):
        failed = _result("failed", warnings=["courses: network down"])
        with patch.object(cli_module, "run_sync", return_value=failed):
            with pytest.raises(SystemExit) as exc:
                main(["--demo", "--json", "sync"])
        assert exc.value.code == 1
        payload = json.loads(capsys.readouterr().out)
        # Machine callers get both signals and they agree.
        assert payload["outcome"] == "failed"

    def test_circuit_refusal_explains_itself(self, capsys):
        blocked = _result(
            "failed",
            warnings=["circuit open: fix credentials then run 'worsaga sync' "
                      "manually (3 consecutive authentication failures; no "
                      "request was made)"],
            circuit_open=True,
            failure_class="auth",
        )
        with patch.object(cli_module, "run_sync", return_value=blocked):
            with pytest.raises(SystemExit) as exc:
                main(["--demo", "sync"])
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "circuit open" in err
        assert "Fix the credentials" in err

    def test_service_disabled_circuit_does_not_blame_the_credentials(
        self, capsys,
    ):
        """A site with web services off is not a credentials problem.

        Telling the user to fix a token that was never rejected sends
        them to reset something that will not help, and a manual sync is
        not the way out of this one either: it would fail identically.
        """
        blocked = _result(
            "failed",
            warnings=["circuit open: this site has not enabled web-service "
                      "access, so unattended syncing has stopped (3 "
                      "consecutive failures; no request was made)"],
            circuit_open=True,
            failure_class="service_disabled",
        )
        with patch.object(cli_module, "run_sync", return_value=blocked):
            with pytest.raises(SystemExit) as exc:
                main(["--demo", "sync", "--unattended"])
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "has not enabled web-service access" in err
        assert "institution's decision" in err
        # The word never appears: not as advice, not as a diagnosis.
        assert "credential" not in err.lower()
        # And no suggestion that running it by hand would clear it.
        assert "yourself" not in err.lower()

    def test_unattended_flag_is_forwarded(self):
        seen = {}

        def _fake(client, **kwargs):
            seen.update(kwargs)
            return _result("success")

        with patch.object(cli_module, "run_sync", _fake):
            main(["--demo", "sync", "-q", "--unattended"])
        assert seen["unattended"] is True

    def test_foreground_sync_is_not_unattended(self):
        seen = {}

        def _fake(client, **kwargs):
            seen.update(kwargs)
            return _result("success")

        with patch.object(cli_module, "run_sync", _fake):
            main(["--demo", "sync", "-q"])
        assert seen["unattended"] is False


class TestCliRateLimitMessage:
    def test_top_level_handler_prints_one_plain_line(self, capsys):
        with patch.object(
            cli_module, "run_sync",
            side_effect=MoodleRateLimitedError("Moodle answered HTTP 429"),
        ):
            with pytest.raises(SystemExit) as exc:
                main(["--demo", "sync", "-q"])
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "the site is rate-limiting requests; try again later." in err
        # No suggestion to check credentials or configuration.
        assert "token" not in err.lower()


class TestCliWatchBackoff:
    def test_a_failed_cycle_prints_the_backoff_line(self, capsys):
        cycle = _result("failed", warnings=["courses: network down"])
        cycle.update({"cycle": 1, "ok": False, "consecutive_failures": 2,
                      "next_cycle_in": 1200, "backoff": True})

        def _fake_watch(client, **kwargs):
            kwargs["on_cycle"](cycle)
            return {"cycles": 1, "changes_total": 0, "failures": 1,
                    "skipped": 0, "consecutive_failures": 2,
                    "interval_seconds": 600}

        with patch.object(cli_module, "run_watch", _fake_watch):
            # Its only cycle failed, so the command itself has failed.
            with pytest.raises(SystemExit) as exc:
                main(["--demo", "watch", "--cycles", "1", "--no-notify"])
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "sync failed: courses: network down" in err
        assert "Backing off: next cycle in 1200s (2 consecutive failures)." in err

    def test_a_skipped_cycle_says_so(self, capsys):
        cycle = _result("skipped", warnings=["another sync is running"])
        cycle.update({"cycle": 1, "ok": True, "consecutive_failures": 0})

        def _fake_watch(client, **kwargs):
            kwargs["on_cycle"](cycle)
            return {"cycles": 1, "changes_total": 0, "failures": 0,
                    "skipped": 1, "consecutive_failures": 0,
                    "interval_seconds": 600}

        with patch.object(cli_module, "run_watch", _fake_watch):
            main(["--demo", "watch", "--cycles", "1", "--no-notify"])
        captured = capsys.readouterr()
        assert "skipped (another sync is already running)" in captured.out
        assert "1 skipped" in captured.err

    def test_quiet_suppresses_the_backoff_line(self, capsys):
        cycle = _result("failed")
        cycle.update({"cycle": 1, "ok": False, "consecutive_failures": 1,
                      "next_cycle_in": 1200, "backoff": True})

        def _fake_watch(client, **kwargs):
            kwargs["on_cycle"](cycle)
            return {"cycles": 1, "changes_total": 0, "failures": 1,
                    "skipped": 0, "consecutive_failures": 1,
                    "interval_seconds": 600}

        with patch.object(cli_module, "run_watch", _fake_watch):
            with pytest.raises(SystemExit) as exc:
                main(["--demo", "watch", "--cycles", "1", "--no-notify", "-q"])
        assert exc.value.code == 1
        assert "Backing off" not in capsys.readouterr().err

    def test_demo_watch_reports_a_real_outcome(self, capsys, tmp_path,
                                               monkeypatch):
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cache.db"))
        with patch("time.sleep"):
            main(["--demo", "--json", "watch", "--cycles", "1", "--no-notify"])
        payload = json.loads(capsys.readouterr().out.strip())
        assert payload["outcome"] == "success"
        assert payload["ok"] is True


class TestAutoSyncStatusSurfacesOutcomes:
    def test_status_reports_the_failure_streak_and_circuit(
        self, capsys, monkeypatch,
    ):
        from worsaga import autosync

        syncstate.record_outcome(SITE, "failed", failure_class="auth", now=10)
        syncstate.record_outcome(SITE, "failed", failure_class="network", now=20)
        status = {
            "platform": "linux", "installed": True, "state": "installed",
            "method": "systemd-user", "record": None, "record_stale": False,
            "sync_state": syncstate.read_site_state(SITE),
        }
        with patch.object(autosync, "autosync_status", return_value=status):
            with patch.object(cli_module, "autosync_status", return_value=status):
                main(["auto-sync", "status"])
        captured = capsys.readouterr()
        assert "last outcome: failed" in captured.out
        # One rejection and one evening offline: two failed syncs, and a
        # circuit the rejection opened. Not two rejections.
        assert (
            "consecutive failures: 2 (circuit opened by auth)" in captured.out
        )
        assert "Scheduled syncs are paused" in captured.err

    def test_a_streak_with_no_open_circuit_names_its_class_bare(self, capsys):
        from worsaga import autosync

        syncstate.record_outcome(SITE, "failed", failure_class="network", now=10)
        status = {
            "platform": "linux", "installed": True, "state": "installed",
            "method": "systemd-user", "record": None, "record_stale": False,
            "sync_state": syncstate.read_site_state(SITE),
        }
        with patch.object(autosync, "autosync_status", return_value=status):
            with patch.object(cli_module, "autosync_status", return_value=status):
                main(["auto-sync", "status"])
        out = capsys.readouterr().out
        assert "consecutive failures: 1 (network)" in out
        assert "circuit opened" not in out

    def test_status_attaches_state_from_the_record_reader(self, tmp_path):
        from worsaga.autosync import _attach_last_sync

        syncstate.record_outcome(
            "https://moodle.test.invalid", "failed",
            failure_class="network", now=10,
        )
        result = {}
        _attach_last_sync(result)
        # The conftest fake site is what a client built here reports.
        assert result["sync_state"]["consecutive_failures"] == 1
        assert result["sync_state"]["failure_class"] == "network"


class TestMcpSyncNow:
    def test_payload_carries_the_outcome(self, monkeypatch, tmp_path):
        monkeypatch.setenv("WORSAGA_DEMO", "1")
        monkeypatch.setenv("WORSAGA_CACHE_PATH", str(tmp_path / "cache.db"))
        from worsaga import mcp_server

        monkeypatch.setattr(mcp_server._no_session, "client", None, raising=False)
        result = mcp_server.sync_now()
        assert result["outcome"] == "success"

    def test_a_busy_site_returns_a_structured_error(self, monkeypatch, tmp_path):
        from worsaga import mcp_server

        busy = {
            "site": SITE, "outcome": "skipped",
            "warnings": ["another Worsaga sync is already running for this "
                         "site (pid 4242, started 3s ago)"],
            "skipped_reason": "sync_in_progress",
            "categories": {}, "changes": [], "synced_at": 1,
        }
        with patch.object(mcp_server, "_run_sync", return_value=busy):
            with patch.object(mcp_server, "_get_client", return_value=object()):
                result = mcp_server.sync_now()
        assert result["error_code"] == "sync_in_progress"
        assert "already running" in result["error"]
        assert result["site"] == SITE

    def test_new_error_codes_are_documented(self):
        from worsaga.mcp_server import ERROR_CODES

        assert "sync_in_progress" in ERROR_CODES
        assert "rate_limited" in ERROR_CODES
        # The vocabulary stays a small closed set with no duplicates.
        assert len(ERROR_CODES) == len(set(ERROR_CODES))

    def test_every_download_code_reaches_the_agent_vocabulary(self):
        """A DownloadError code is republished by MCP, so it must be listed.

        ``ERROR_CODES`` calls itself the complete set an agent may branch
        on, and ``download_material`` puts ``DownloadError.code`` into it
        verbatim. Adding a code to the client and forgetting the server
        therefore breaks that promise silently — which is exactly what
        happened when the redirect policy introduced ``"redirect"``.
        """
        from worsaga.client import DOWNLOAD_ERROR_CODES
        from worsaga.mcp_server import ERROR_CODES

        missing = set(DOWNLOAD_ERROR_CODES) - set(ERROR_CODES)
        assert not missing, (
            f"DownloadError code(s) {sorted(missing)} are surfaced to agents "
            "but absent from mcp_server.ERROR_CODES"
        )


# ── The download-code vocabulary ───────────────────────────────────
#
# ``DOWNLOAD_ERROR_CODES`` is republished verbatim as part of the closed
# set an agent branches on, so "the declaration is the truth" has to be
# a checked property rather than a claim.
#
# It is checked twice below, from opposite ends, because neither half
# subsumes the other:
#
# - :meth:`test_each_declared_code_is_what_the_client_actually_raises`
#   drives all eight failure modes through ``download_file`` with a
#   scripted transport. It tests the real path, so no construction shape
#   can hide from it, and a code misspelled where it is raised fails
#   here.
# - :func:`_download_codes_in_source` reads the module, so a *ninth*
#   code introduced on a path nobody thought to script cannot slip past
#   for want of a scenario.
#
# The previous single test was source-reading only, and it lied: it
# matched ``DownloadError("literal", ...)`` alone and therefore saw
# three of the eight codes, missing every one assigned into a tuple and
# raised through ``DownloadError(*failure)`` — including ``"redirect"``,
# the code the declaration was introduced for. Its assertion was a
# subset check, which a scan that sees nothing at all satisfies. Both
# halves below assert *equality* with the declared set for exactly that
# reason.

DOWNLOAD_URL = f"{SITE}/pluginfile.php/123/notes.pdf"


class _Reply:
    """A ``_open_url`` result: context manager, headers, bounded read."""

    def __init__(self, body: bytes = b"ok", headers: dict | None = None):
        self.body = body
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=None):
        return self.body if size is None else self.body[:size]


def _status(code: int, headers: dict | None = None) -> urllib.error.HTTPError:
    """A bodiless HTTP failure as the no-redirect opener delivers one."""
    carried = email.message.Message()
    for name, value in (headers or {}).items():
        carried[name] = value
    return urllib.error.HTTPError(DOWNLOAD_URL, code, "boom", carried, None)


class _Wire:
    """Replays a script of replies, repeating the last one indefinitely.

    Repeating matters for the rate-limit scenario, which has to meet the
    same refusal on every attempt. An empty script is an assertion
    failure, so a scenario that expects no request proves it.
    """

    def __init__(self, *script):
        self.script = list(script)
        self.urls: list[str] = []

    def __call__(self, req, timeout=30):
        self.urls.append(req.full_url)
        if not self.script:
            raise AssertionError(f"unexpected request to {req.full_url}")
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, BaseException):
            raise step
        return step


def _download_scenario(code: str):
    """Return ``(fileurl, wire script, kwargs)`` that provokes *code*.

    Raises rather than returning a default for a code it does not know,
    so adding a code to ``DOWNLOAD_ERROR_CODES`` without a way to
    reproduce it fails loudly instead of going untested.
    """
    if code == "invalid_url":
        # Not a Moodle file endpoint: refused before anything is sent.
        return f"{SITE}/mod/url/view.php?id=1", (), {}
    if code == "empty":
        return DOWNLOAD_URL, (_Reply(b""),), {}
    if code == "oversize":
        return DOWNLOAD_URL, (_Reply(b"abcdef"),), {"max_bytes": 3}
    if code == "auth":
        return DOWNLOAD_URL, (_status(403),), {}
    if code == "not_found":
        return DOWNLOAD_URL, (_status(404),), {}
    if code == "network":
        return DOWNLOAD_URL, (_status(500),), {}
    if code == "rate_limited":
        # Met on every attempt, so the retries run out. The suite's
        # coordinators sleep through a no-op, so nothing actually waits.
        return DOWNLOAD_URL, (_status(429, {"Retry-After": "1"}),), {}
    if code == "redirect":
        # A cross-host scheme downgrade: judged, and refused.
        return (
            DOWNLOAD_URL,
            (_status(302, {"Location": "http://files.example.net/x"}),),
            {},
        )
    raise AssertionError(
        f"no scenario reproduces DownloadError code {code!r}; add one "
        "rather than leaving a declared code undriven"
    )


def _download_codes_in_source() -> set[str]:
    """Return every code literal ``client.py`` can put in a DownloadError.

    Reads the three construction shapes the module actually uses, and
    **fails on a fourth** rather than quietly returning a short answer —
    which is precisely how the version this replaces came to see three
    codes out of eight while claiming to see them all:

    - ``DownloadError("literal", ...)``, a direct construction;
    - ``failure = ("literal", ...)`` raised later as
      ``DownloadError(*failure)`` — the shape the whole download failure
      table uses, deliberately built outside the ``except`` handler so
      no urllib error is attached as context;
    - ``failure = (exc.download_code, ...)``, the redirect path, where
      the code rides in on a ``MoodleRedirectError``. Resolved from the
      ``download_code=`` literals passed at the refusal sites plus the
      keyword-only default they fall back to.
    """
    import ast
    import inspect

    from worsaga import client as client_module

    tree = ast.parse(inspect.getsource(client_module))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]

    def _string(node) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        return None

    # Names splatted into a DownloadError: ``DownloadError(*failure)``.
    splatted = {
        arg.value.id
        for node in calls
        if isinstance(node.func, ast.Name) and node.func.id == "DownloadError"
        for arg in node.args
        if isinstance(arg, ast.Starred) and isinstance(arg.value, ast.Name)
    }

    # Every value ``MoodleRedirectError.download_code`` can hold: the
    # literals passed at the refusal sites, and the parameter defaults.
    redirect_codes = {
        _string(keyword.value)
        for node in calls
        for keyword in node.keywords
        if keyword.arg == "download_code" and _string(keyword.value) is not None
    }
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        spec = node.args
        defaults = dict(zip(
            [arg.arg for arg in spec.args][len(spec.args) - len(spec.defaults):],
            spec.defaults,
        ))
        defaults.update(dict(zip(
            [arg.arg for arg in spec.kwonlyargs], spec.kw_defaults,
        )))
        fallback = _string(defaults.get("download_code"))
        if fallback is not None:
            redirect_codes.add(fallback)

    codes: set[str] = set()
    unresolved: list[str] = []

    for node in calls:
        if not (isinstance(node.func, ast.Name) and node.func.id == "DownloadError"):
            continue
        if not node.args:
            unresolved.append("DownloadError() with no code argument")
            continue
        first = node.args[0]
        if isinstance(first, ast.Starred):
            continue  # Resolved through the assignment below.
        literal = _string(first)
        if literal is None:
            unresolved.append(f"DownloadError(<{type(first).__name__}>, ...)")
        else:
            codes.add(literal)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Tuple):
            continue
        if not any(
            isinstance(target, ast.Name) and target.id in splatted
            for target in node.targets
        ):
            continue
        if not node.value.elts:
            unresolved.append("an empty failure tuple")
            continue
        first = node.value.elts[0]
        literal = _string(first)
        if literal is not None:
            codes.add(literal)
        elif isinstance(first, ast.Attribute) and first.attr == "download_code":
            codes |= redirect_codes
        else:
            unresolved.append(
                f"failure tuple beginning with <{type(first).__name__}>"
            )

    assert not unresolved, (
        "this scan cannot see the code in: " + "; ".join(sorted(unresolved))
        + " — teach it that shape rather than letting it report a short "
        "answer, which is how it silently covered three codes of eight"
    )
    return codes


class TestDownloadCodeVocabulary:
    @pytest.mark.parametrize("expected", sorted(DOWNLOAD_ERROR_CODES))
    def test_each_declared_code_is_what_the_client_actually_raises(
        self, expected,
    ):
        """Every declared code, driven out of ``download_file`` for real.

        A code misspelled where it is raised no longer passes: this
        compares what the client produced against the declaration, on
        the real path, with no source text involved.
        """
        fileurl, script, kwargs = _download_scenario(expected)
        client = MoodleClient(
            config=MoodleConfig(url=SITE, token="scenario-token", userid=1),
        )
        wire = _Wire(*script)
        with patch("worsaga.client._open_url", side_effect=wire):
            with pytest.raises(DownloadError) as exc_info:
                client.download_file(fileurl, **kwargs)

        assert exc_info.value.code == expected
        assert exc_info.value.code in DOWNLOAD_ERROR_CODES
        if not script:
            assert wire.urls == [], "nothing should have gone on the wire"

    def test_the_source_declares_exactly_the_codes_it_can_raise(self):
        """And no ninth code hides on a path nobody scripted.

        Equality, not containment: a scan that goes blind to a
        construction shape fails here instead of reporting a subset that
        trivially passes.
        """
        codes = _download_codes_in_source()
        assert codes == set(DOWNLOAD_ERROR_CODES), (
            "client.py can raise DownloadError code(s) "
            f"{sorted(codes - set(DOWNLOAD_ERROR_CODES))} that are not "
            "declared, and declares "
            f"{sorted(set(DOWNLOAD_ERROR_CODES) - codes)} that it never raises"
        )


class _RateLimitedClient:
    """A client that meets HTTP 429 on every call it is asked to make."""

    base_url = SITE
    is_demo = False

    def __getattr__(self, name):
        def _fail(*args, **kwargs):
            raise MoodleRateLimitedError(
                "Moodle answered HTTP 429 (rate limited) and Worsaga gave up. "
                "The site is asking for fewer requests; try again later.",
                status=429,
            )
        return _fail


class TestMcpToolsReportRateLimiting:
    """``rate_limited`` is advertised, so every tool has to be able to say it.

    Before the shared registration wrapper only the two tools that
    happened to catch it could; the rest surfaced a FastMCP ``isError``
    string, which an agent cannot branch on.
    """

    @pytest.fixture()
    def limited(self):
        from worsaga import mcp_server

        with patch.object(
            mcp_server, "_get_client", return_value=_RateLimitedClient(),
        ):
            yield mcp_server

    def test_a_discovery_tool(self, limited):
        result = limited.list_courses()
        # Declared -> list[...], so the error arrives as a one-item list,
        # exactly as get_changes already did.
        assert isinstance(result, list)
        assert result[0]["error_code"] == "rate_limited"
        assert "try again later" in result[0]["error"]

    def test_a_course_scoped_tool(self, limited):
        result = limited.get_grades(101)
        assert isinstance(result, list)
        assert result[0]["error_code"] == "rate_limited"

    def test_a_dict_returning_tool(self, limited):
        result = limited.get_grade_summary(101)
        assert isinstance(result, dict)
        assert result["error_code"] == "rate_limited"

    def test_sync_now(self, limited):
        with patch.object(
            limited, "_run_sync",
            side_effect=MoodleRateLimitedError("slow down", status=429),
        ):
            result = limited.sync_now()
        assert result["error_code"] == "rate_limited"

    def test_no_tool_leaks_a_traceback(self, limited):
        checks = [
            lambda: limited.list_courses(),
            lambda: limited.get_deadlines(),
            lambda: limited.get_grades(101),
            lambda: limited.get_notifications(),
            lambda: limited.get_messages(),
            lambda: limited.get_latest_updates(),
        ]
        for call in checks:
            result = call()
            payload = result[0] if isinstance(result, list) else result
            assert payload["error_code"] == "rate_limited"
            assert "Traceback" not in payload["error"]

    def test_the_message_stays_token_free(self, limited):
        result = limited.list_courses()
        assert "fake-test-token-not-a-real-credential" not in result[0]["error"]

    def test_every_tool_is_registered_through_the_wrapper(self):
        import re
        from pathlib import Path

        from worsaga import mcp_server as server

        source = Path("src/worsaga/mcp_server.py").read_text(encoding="utf-8")
        # A tool added with a bare @mcp.tool() would silently opt out of
        # the whole contract — rate-limit shaping, redaction, and the
        # capability profile — so the shape is asserted, not assumed.
        assert "@mcp.tool()" not in source
        assert len(re.findall(r"^@tool\($", source, re.M)) == 26
        assert len(server.ALL_TOOLS) == 26


def _index_result(outcome, **extra):
    payload = {
        "site": SITE,
        "indexed_at": 1_800_000_000,
        "outcome": outcome,
        "write_refused": False,
        "courses": [],
        "courses_failed": 0,
        "files_indexed": 0,
        "files_unchanged": 0,
        "files_failed": 0,
        "files_removed": 0,
        "files_skipped_unsupported": 0,
        "pages_indexed": 0,
        "budget_exhausted": False,
        "index": {"documents": 0, "pages": 0, "courses": 0,
                  "last_indexed_at": None},
        "warnings": [],
        "index_path": "/tmp/search.db",
    }
    payload.update(extra)
    return payload


def _newer_index(path):
    """An index as a later Worsaga might leave it."""
    import sqlite3

    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO meta VALUES ('schema_version', '99')")
    finally:
        conn.close()


#: What listing the courses raises when it fails, in the types the real
#: client raises them: the transport's own errors, and Moodle's.
FETCH_FAILURES = [
    OSError("network down"),
    TimeoutError("timed out"),
    urllib.error.URLError("no route to host"),
    MoodleRateLimitedError("slow down", status=429),
    MoodleRequestError("Invalid token", errorcode="invalidtoken"),
    MoodleResponseError("the reply was not JSON"),
]


def _fail_course_lists(monkeypatch, failure):
    from worsaga.demo import DemoMoodleClient

    def _fails(self):
        raise failure

    monkeypatch.setattr(DemoMoodleClient, "get_courses", _fails)


def _count_course_lists(monkeypatch):
    """Record every time the demo client is asked for the course list."""
    from worsaga.demo import DemoMoodleClient

    real = DemoMoodleClient.get_courses
    asked = []

    def _counted(self):
        asked.append(True)
        return real(self)

    monkeypatch.setattr(DemoMoodleClient, "get_courses", _counted)
    return asked


class TestCliIndexExitCode:
    """``worsaga index`` used to print "Indexed" and exit 0 for all of these."""

    FAILURES = [
        ("write_refused", "could not be updated",
         "nothing was indexed: the search index was written by a newer "
         "Worsaga"),
        ("unverified_account", "could not be verified",
         "nothing was indexed: this run verified no Moodle account"),
        ("fetch_failed", "no course's contents could be fetched",
         "ECON101: contents fetch failed: network down"),
    ]

    @pytest.mark.parametrize("reason, headline, warning", FAILURES)
    def test_a_build_that_indexed_nothing_exits_one(
        self, capsys, reason, headline, warning,
    ):
        failed = _index_result(
            "failed", failure_reason=reason, warnings=[warning],
            write_refused=reason == "write_refused",
        )
        with patch.object(cli_module, "build_text_index", return_value=failed):
            with pytest.raises(SystemExit) as exc:
                main(["--demo", "index", "-q"])
        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert "Indexed" not in captured.out + captured.err
        assert captured.err.startswith("Error: ")
        assert headline in captured.err
        assert warning in captured.err

    def test_a_refused_index_does_not_blame_the_connection(self, capsys):
        failed = _index_result(
            "failed", failure_reason="write_refused", write_refused=True,
            warnings=["nothing was indexed: written by a newer Worsaga"],
        )
        with patch.object(cli_module, "build_text_index", return_value=failed):
            with pytest.raises(SystemExit):
                main(["--demo", "index", "-q"])
        err = capsys.readouterr().err
        assert "fetched" not in err and "verified" not in err

    @pytest.mark.parametrize("flag", ["--json", "--yaml"])
    @pytest.mark.parametrize("reason", [r for r, _, _ in FAILURES])
    def test_structured_modes_carry_the_outcome_and_the_exit_code(
        self, capsys, flag, reason,
    ):
        if flag == "--yaml":
            # An optional extra: without it the command explains how to
            # install it, which is not what this test is about.
            pytest.importorskip("yaml")
        failed = _index_result(
            "failed", failure_reason=reason,
            write_refused=reason == "write_refused",
        )
        with patch.object(cli_module, "build_text_index", return_value=failed):
            with pytest.raises(SystemExit) as exc:
                main(["--demo", flag, "index"])
        assert exc.value.code == 1
        out = capsys.readouterr().out
        if flag == "--json":
            payload = json.loads(out)
            assert payload["outcome"] == "failed"
            assert payload["failure_reason"] == reason
            assert payload["write_refused"] is (reason == "write_refused")
        else:
            assert "outcome: failed" in out
            assert f"failure_reason: {reason}" in out

    def test_success_exits_zero_and_says_indexed(self, capsys):
        with patch.object(
            cli_module, "build_text_index",
            return_value=_index_result("success"),
        ):
            main(["--demo", "index", "-q"])
        assert capsys.readouterr().out.startswith("Indexed ")

    def test_partial_exits_zero_and_does_not_claim_the_lot(self, capsys):
        partial = _index_result(
            "partial", courses_failed=2,
            warnings=["CS210: contents fetch failed: network down"],
        )
        with patch.object(cli_module, "build_text_index", return_value=partial):
            main(["--demo", "index", "-q"])
        captured = capsys.readouterr()
        assert captured.out.startswith("Partly indexed ")
        assert "2 course(s)" in captured.out
        assert "CS210: contents fetch failed" in captured.err

    def test_a_real_refused_build_end_to_end(self, capsys, tmp_path, monkeypatch):
        """Not patched: the real build, against a real newer index."""
        from worsaga.textindex import demo_index_path

        index = tmp_path / "search.db"
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(index))
        _newer_index(demo_index_path(index))

        with pytest.raises(SystemExit) as exc:
            main(["--demo", "index", "-q"])
        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "could not be updated" in captured.err
        assert "newer Worsaga" in captured.err

        with pytest.raises(SystemExit) as exc:
            main(["--demo", "--json", "index"])
        assert exc.value.code == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["outcome"] == "failed"
        assert payload["write_refused"] is True
        assert payload["failure_reason"] == "write_refused"

    def test_a_named_course_is_not_resolved_for_an_index_that_takes_nothing(
        self, capsys, tmp_path, monkeypatch,
    ):
        """Resolving the name is a request, and the answer is already no."""
        from worsaga.textindex import demo_index_path

        index = tmp_path / "search.db"
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(index))
        _newer_index(demo_index_path(index))
        asked = _count_course_lists(monkeypatch)

        with pytest.raises(SystemExit) as exc:
            main(["--demo", "index", "ECON101", "-q"])
        assert exc.value.code == 1
        assert "could not be updated" in capsys.readouterr().err
        assert asked == []

    def test_a_named_course_costs_one_course_list_not_two(
        self, capsys, tmp_path, monkeypatch,
    ):
        """The build resolves the name against the list it fetches anyway."""
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "search.db"))
        asked = _count_course_lists(monkeypatch)
        main(["--demo", "--json", "index", "ECON101"])
        payload = json.loads(capsys.readouterr().out)
        assert [c["course_shortname"] for c in payload["courses"]] == ["ECON101"]
        assert len(asked) == 1

    @pytest.mark.parametrize("course", [None, "ECON101", "101", "NOPE"])
    @pytest.mark.parametrize(
        "failure", FETCH_FAILURES, ids=lambda exc: type(exc).__name__,
    )
    def test_a_course_list_that_fails_is_the_same_outcome_named_or_not(
        self, capsys, tmp_path, monkeypatch, failure, course,
    ):
        """Naming a course used to move the failure outside the outcome.

        The name was resolved before the build, by a second request for
        the same list, so the structured output was empty and the exit
        was whatever the exception happened to produce.
        """
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "search.db"))
        _fail_course_lists(monkeypatch, failure)
        with pytest.raises(SystemExit) as exc:
            main(["--demo", "--json", "index"] + ([course] if course else []))
        assert exc.value.code == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["outcome"] == "failed"
        assert payload["failure_reason"] == "fetch_failed"
        assert payload["failure_class"] == syncstate.classify_failure(failure)
        assert payload["files_indexed"] == 0

    def test_a_course_nobody_is_enrolled_on_is_still_an_error(
        self, capsys, tmp_path, monkeypatch,
    ):
        index = tmp_path / "search.db"
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(index))
        with pytest.raises(SystemExit) as exc:
            main(["--demo", "--json", "index", "NOPE"])
        assert exc.value.code not in (0, None)
        payload = json.loads(capsys.readouterr().out)
        assert payload["error_code"] == "course_not_found"
        assert "no enrolled course matching 'NOPE'" in payload["error"]
        assert "outcome" not in payload
        # Before anything was opened or created for it.
        assert list(tmp_path.iterdir()) == []

    def test_a_course_that_could_be_two_is_still_asked_about(
        self, capsys, tmp_path, monkeypatch,
    ):
        from worsaga.demo import DemoMoodleClient

        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "search.db"))
        monkeypatch.setattr(DemoMoodleClient, "get_courses", lambda self: [
            {"id": 1, "shortname": "AA101_A", "fullname": "First"},
            {"id": 2, "shortname": "AA101_B", "fullname": "Second"},
        ])
        with pytest.raises(SystemExit) as exc:
            main(["--demo", "--json", "index", "AA101"])
        assert exc.value.code not in (0, None)
        payload = json.loads(capsys.readouterr().out)
        assert payload["error_code"] == "course_ambiguous"
        assert [c["shortname"] for c in payload["candidates"]] == [
            "AA101_A", "AA101_B",
        ]
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize("flag", ["--json", None])
    def test_a_course_list_that_cannot_be_fetched_is_an_outcome(
        self, capsys, tmp_path, monkeypatch, flag,
    ):
        """Structured output used to be empty: the failure was an exception."""
        from worsaga.demo import DemoMoodleClient

        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "search.db"))

        def _down(self):
            raise OSError("network down")

        monkeypatch.setattr(DemoMoodleClient, "get_courses", _down)
        argv = ["--demo", "index"] + ([flag] if flag else ["-q"])
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 1
        captured = capsys.readouterr()
        if flag:
            payload = json.loads(captured.out)
            assert payload["outcome"] == "failed"
            assert payload["failure_reason"] == "fetch_failed"
            assert payload["failure_class"] == "network"
        else:
            assert captured.err.startswith("Error: the index build failed")
            assert "courses: network down" in captured.err

    def test_a_named_course_is_still_resolved_for_an_ordinary_index(
        self, capsys, tmp_path, monkeypatch,
    ):
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "search.db"))
        main(["--demo", "--json", "index", "ECON101"])
        payload = json.loads(capsys.readouterr().out)
        assert payload["outcome"] == "success"
        assert [c["course_shortname"] for c in payload["courses"]] == ["ECON101"]


class TestMcpBuildSearchIndex:
    def _server(self, monkeypatch, tmp_path):
        from worsaga import mcp_server
        from worsaga.demo import DemoMoodleClient

        index = tmp_path / "search.db"
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(index))
        monkeypatch.setattr(
            mcp_server, "_get_client", lambda: DemoMoodleClient(),
        )
        return mcp_server, index

    def test_the_payload_carries_the_outcome(self, monkeypatch, tmp_path):
        mcp_server, _ = self._server(monkeypatch, tmp_path)
        result = mcp_server.build_search_index(max_files=2)
        assert result["outcome"] == "success"
        assert result["write_refused"] is False

    def test_a_refused_index_is_a_structured_failure_not_a_quiet_success(
        self, monkeypatch, tmp_path,
    ):
        from worsaga.textindex import demo_index_path

        mcp_server, index = self._server(monkeypatch, tmp_path)
        _newer_index(demo_index_path(index))
        asked = _count_course_lists(monkeypatch)
        result = mcp_server.build_search_index(course_id="ECON101")

        assert result["outcome"] == "failed"
        assert result["failure_reason"] == "write_refused"
        assert result["write_refused"] is True
        assert result["files_indexed"] == 0
        assert [w for w in result["warnings"] if "newer Worsaga" in w]
        # Confirming the course is a request, and the answer is already no.
        assert asked == []

    def test_a_named_course_costs_one_course_list_not_two(
        self, monkeypatch, tmp_path,
    ):
        mcp_server, _ = self._server(monkeypatch, tmp_path)
        asked = _count_course_lists(monkeypatch)
        result = mcp_server.build_search_index(course_id="ECON101")
        assert [c["course_shortname"] for c in result["courses"]] == ["ECON101"]
        assert len(asked) == 1

    @pytest.mark.parametrize("course", [0, "", "ECON101", "101", 101, "NOPE"])
    @pytest.mark.parametrize(
        "failure", FETCH_FAILURES, ids=lambda exc: type(exc).__name__,
    )
    def test_a_course_list_that_fails_is_the_same_outcome_named_or_not(
        self, monkeypatch, tmp_path, failure, course,
    ):
        """It used to raise, or come back in some other error's shape."""
        mcp_server, _ = self._server(monkeypatch, tmp_path)
        _fail_course_lists(monkeypatch, failure)
        result = mcp_server.build_search_index(course_id=course)
        assert result["outcome"] == "failed"
        assert result["failure_reason"] == "fetch_failed"
        assert result["failure_class"] == syncstate.classify_failure(failure)
        assert "error_code" not in result

    def test_a_course_that_does_not_resolve_is_still_its_own_error(
        self, monkeypatch, tmp_path,
    ):
        from worsaga.demo import DemoMoodleClient

        mcp_server, _ = self._server(monkeypatch, tmp_path)
        missing = mcp_server.build_search_index(course_id="NOPE")
        assert missing["error_code"] == "course_not_found"
        assert "outcome" not in missing
        assert mcp_server.build_search_index(course_id=987654)[
            "error_code"
        ] == "course_not_found"

        monkeypatch.setattr(DemoMoodleClient, "get_courses", lambda self: [
            {"id": 1, "shortname": "AA101_A", "fullname": "First"},
            {"id": 2, "shortname": "AA101_B", "fullname": "Second"},
        ])
        unclear = mcp_server.build_search_index(course_id="AA101")
        assert unclear["error_code"] == "course_ambiguous"
        assert len(unclear["candidates"]) == 2

    def test_a_course_list_that_cannot_be_fetched_is_an_outcome(
        self, monkeypatch, tmp_path,
    ):
        from worsaga.demo import DemoMoodleClient

        mcp_server, _ = self._server(monkeypatch, tmp_path)

        def _limited(self):
            raise MoodleRateLimitedError("slow down", status=429)

        monkeypatch.setattr(DemoMoodleClient, "get_courses", _limited)
        result = mcp_server.build_search_index()
        assert result["outcome"] == "failed"
        assert result["failure_reason"] == "fetch_failed"
        assert result["failure_class"] == "rate_limited"
        assert [w for w in result["warnings"] if w.startswith("courses:")]

    def test_the_outcome_is_documented_for_the_agent(self):
        from worsaga import mcp_server

        doc = mcp_server.build_search_index.__doc__
        for word in ("outcome", "write_refused", "unverified_account",
                     "fetch_failed", "courses_failed"):
            assert word in doc
