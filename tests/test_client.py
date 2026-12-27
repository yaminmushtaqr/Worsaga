"""Tests for the read-only Moodle client safeguards."""

import ast
import contextlib
import email.message
import http.client
import inspect
import io
import logging
import re
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest
from unittest.mock import patch

import json

from worsaga.client import (
    ALLOWED_FUNCTION_POLICIES,
    ALLOWED_FUNCTIONS,
    BLOCKED_PATTERNS,
    DOWNLOAD_ERROR_CODES,
    IDENTITY_PARAMS,
    MAX_DOWNLOAD_BYTES,
    MAX_REDIRECTS,
    SELF_SCOPED_PARAMS,
    SERVICE_DISABLED_MESSAGE,
    AssignmentNotFoundError,
    CourseNotFoundError,
    DownloadError,
    MoodleClient,
    MoodleParameterError,
    MoodleRedirectError,
    MoodleRequestError,
    MoodleResponseError,
    MoodleScopeError,
    MoodleServiceDisabledError,
    MoodleWriteAttemptError,
    _param_base_name,
    is_auth_error,
    is_service_disabled_error,
)
from worsaga.config import MoodleConfig
from worsaga.ratelimit import MAX_ATTEMPTS
from worsaga.redact import REDACTED, forget_secrets, secret_forms


@pytest.fixture()
def client():
    """Client with dummy credentials — never hits the network."""
    cfg = MoodleConfig(url="https://moodle.example.com", token="fake", userid=1)
    return MoodleClient(config=cfg)


class _FakeResponse:
    def __init__(self, payload: bytes, headers: dict | None = None):
        self.payload = payload
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self, size=None):
        if size is None:
            return self.payload
        return self.payload[:size]


def _dispatched_wsfunctions() -> set[str]:
    """Return every wsfunction literal actually dispatched by the client.

    Walks the client module's AST for ``self.call(...)`` / ``self._call(...)``
    and collects the first argument, so a name mentioned only in a docstring
    or a comment does not count as reachable.
    """
    import worsaga.client as client_module

    tree = ast.parse(inspect.getsource(client_module))
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr not in {"call", "_call"}:
            continue
        if not (isinstance(func.value, ast.Name) and func.value.id == "self"):
            continue
        if node.args and isinstance(node.args[0], ast.Constant):
            if isinstance(node.args[0].value, str):
                names.add(node.args[0].value)
    return names


class _FakeTransport:
    """A ``worsaga.client._open_url`` stand-in for wire-level client tests.

    Before the call under test the client verifies its user id against
    ``core_webservice_get_site_info`` and, for a course-scoped read, checks
    the enrolment list from ``core_enrol_get_users_courses`` — so a
    wire-level fake has to answer both. Every request is recorded in
    :attr:`calls`, letting a test assert exactly what did (and did not) go
    out.
    """

    def __init__(self, *, userid: int = 1, courses=(), payload: bytes = b"{}"):
        self.userid = userid
        self.courses = list(courses)
        self.payload = payload
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, req, timeout=30):
        params = urllib.parse.parse_qs(req.data.decode())
        wsfunction = (params.get("wsfunction") or [""])[0]
        self.calls.append((wsfunction, params))
        if wsfunction == "core_webservice_get_site_info":
            return _FakeResponse(json.dumps({"userid": self.userid}).encode())
        if wsfunction == "core_enrol_get_users_courses":
            # A list, as Moodle sends it, even for an account with no
            # courses: anything else is a reply the client refuses.
            return _FakeResponse(json.dumps(self.courses).encode())
        return _FakeResponse(self.payload)

    @property
    def functions(self) -> list[str]:
        return [name for name, _ in self.calls]

    def params_for(self, wsfunction: str) -> dict:
        """Return the last recorded request parameters for *wsfunction*."""
        for name, params in reversed(self.calls):
            if name == wsfunction:
                return params
        raise AssertionError(f"no {wsfunction} request was made")


#: What every request carries whatever it asks for.
_ENVELOPE = frozenset({"wstoken", "moodlewsrestformat", "wsfunction"})


def _feature_params(transport: _FakeTransport, wsfunction: str) -> dict:
    """Return what the last *wsfunction* request sent, less the envelope."""
    return {
        key: value for key, value in transport.params_for(wsfunction).items()
        if key not in _ENVELOPE
    }


class _RoutedTransport(_FakeTransport):
    """A fake transport that answers each function with its own payload."""

    def __init__(self, routes: dict, **kwargs):
        super().__init__(**kwargs)
        self.routes = routes

    def __call__(self, req, timeout=30):
        response = super().__call__(req, timeout)
        wsfunction = self.calls[-1][0]
        if wsfunction in self.routes:
            return _FakeResponse(json.dumps(self.routes[wsfunction]).encode())
        return response


# ── Allowlist enforcement ──────────────────────────────────────────


class TestAllowlist:
    def test_allowed_function_is_on_list(self):
        assert "core_enrol_get_users_courses" in ALLOWED_FUNCTIONS

    def test_allowed_functions_have_policy_metadata(self):
        assert set(ALLOWED_FUNCTIONS) == set(ALLOWED_FUNCTION_POLICIES)
        for fn, policy in ALLOWED_FUNCTION_POLICIES.items():
            assert policy["purpose"]
            assert policy["changes_user_state"] is False
            assert isinstance(policy["exposed"], bool), fn
            assert isinstance(policy["params"], frozenset), fn
            assert all(isinstance(name, str) for name in policy["params"]), fn
            # The scope keys have to name parameters the function can carry,
            # or the rule they express is unreachable.
            assert set(policy.get("course_params", ())) <= policy["params"], fn
            injects = policy.get("injects")
            if injects is not None:
                assert injects in policy["params"], fn
                assert injects in IDENTITY_PARAMS, fn

    def test_every_allowed_function_is_reachable_from_a_wrapper(self):
        """No dead entries: each allowlisted name is used by a client method.

        Matched against the module's AST, not its text: a name that only
        appears in a docstring or comment is not reachable, and an entry no
        wrapper calls is exactly the kind of unused capability the allowlist
        exists to keep off the wire.
        """
        dispatched = _dispatched_wsfunctions()
        for fn in ALLOWED_FUNCTIONS:
            assert fn in dispatched, (
                f"{fn} is never passed to self.call()/self._call()"
            )

    def test_reachability_ignores_names_that_only_appear_in_text(self):
        # Guards the guard: the AST scan must not be satisfied by prose.
        assert "core_enrol_get_enrolled_users" not in _dispatched_wsfunctions()

    def test_unknown_function_is_blocked(self, client):
        with pytest.raises(MoodleWriteAttemptError, match="not on the Moodle read-only allowlist"):
            client.call("totally_unknown_function")

    def test_every_allowed_function_is_lowercase(self):
        for fn in ALLOWED_FUNCTIONS:
            assert fn == fn.lower(), f"{fn} should be lowercase"

    def test_enrolled_users_is_not_allowlisted(self, client):
        """core_enrol_get_enrolled_users exposes third-party PII and must
        stay off the allowlist until a real feature needs it."""
        assert "core_enrol_get_enrolled_users" not in ALLOWED_FUNCTIONS
        with pytest.raises(MoodleWriteAttemptError):
            client.call("core_enrol_get_enrolled_users", courseid=1)

    def test_call_sends_user_agent(self, client):
        seen = {}
        transport = _FakeTransport()

        def _fake_urlopen(req, timeout=30):
            seen["ua"] = req.get_header("User-agent")
            return transport(req, timeout)

        with patch("worsaga.client._open_url", side_effect=_fake_urlopen):
            client.call("core_enrol_get_users_courses", userid=1)

        from worsaga import __version__
        assert seen["ua"] == (
            f"worsaga/{__version__} (+https://github.com/yaminmushtaqr/worsaga)"
        )

    def test_user_agent_identifies_version_and_project(self):
        """Bot etiquette: an admin seeing the traffic can identify the
        client and reach its maintainers."""
        from worsaga import __version__
        from worsaga.client import PROJECT_URL, _user_agent

        ua = _user_agent()
        assert ua.startswith(f"worsaga/{__version__} ")
        assert f"(+{PROJECT_URL})" in ua
        assert PROJECT_URL.startswith("https://")


# ── Blocked-pattern enforcement ────────────────────────────────────


class TestBlockedPatterns:
    """Verify that write-like function names are rejected
    even if somehow present on the allowlist."""

    WRITE_FUNCTIONS = [
        "mod_assign_submit_grading_form",
        "mod_assign_save_submission",
        "core_files_upload",
        "mod_forum_add_discussion_post",
        "core_message_send_instant_messages",
        "mod_quiz_start_attempt",
        "mod_quiz_process_attempt",
        "core_calendar_create_calendar_events",
        "core_calendar_delete_calendar_events",
        "core_course_update_courses",
        "core_user_update_users",
        "mod_assign_lock_submissions",
        "mod_assign_unlock_submissions",
        "mod_assign_grade_submission",
        "mod_forum_view_forum",
        "mod_forum_view_forum_discussion",
    ]

    @pytest.mark.parametrize("fn", WRITE_FUNCTIONS)
    def test_write_function_blocked(self, client, fn):
        with pytest.raises(MoodleWriteAttemptError, match="BLOCKED"):
            client.call(fn)

    def test_blocked_patterns_are_nonempty(self):
        assert len(BLOCKED_PATTERNS) > 0

    def test_no_allowed_function_matches_blocked_pattern(self):
        """Sanity check: none of the allowlisted functions should
        match any blocked pattern."""
        for fn in ALLOWED_FUNCTIONS:
            fn_lower = fn.lower()
            for pattern in BLOCKED_PATTERNS:
                assert pattern not in fn_lower, (
                    f"Allowed function '{fn}' matches blocked pattern '{pattern}'"
                )


# ── Self-scope enforcement ─────────────────────────────────────────


_SCOPED = sorted(SELF_SCOPED_PARAMS.items())


class TestSelfScope:
    """A call may only ever name the authenticated user.

    The convenience wrappers no longer accept a user id, but ``call()`` is
    public and forwards arbitrary parameters, so the guarantee has to hold
    at the dispatcher itself.
    """

    @pytest.mark.parametrize("wsfunction,param", _SCOPED)
    def test_other_user_refused_before_any_request(self, client, wsfunction, param):
        transport = _FakeTransport()
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(MoodleScopeError, match="not the authenticated user"):
                client.call(wsfunction, **{param: 99})
        # Only the client's own identity check went out; the named-user
        # request never did.
        assert transport.functions == ["core_webservice_get_site_info"]

    @pytest.mark.parametrize("wsfunction,param", _SCOPED)
    def test_omitted_identity_param_is_injected(self, client, wsfunction, param):
        transport = _FakeTransport()
        with patch("worsaga.client._open_url", side_effect=transport):
            client.call(wsfunction)
        assert transport.params_for(wsfunction)[param] == [str(transport.userid)]

    @pytest.mark.parametrize("wsfunction,param", _SCOPED)
    def test_own_userid_is_accepted(self, client, wsfunction, param):
        transport = _FakeTransport()
        with patch("worsaga.client._open_url", side_effect=transport):
            client.call(wsfunction, **{param: transport.userid})
        assert transport.params_for(wsfunction)[param] == [str(transport.userid)]

    def test_own_userid_accepted_as_string(self, client):
        # Moodle params travel as strings; the comparison must not reject
        # the authenticated user just because the caller passed "1".
        transport = _FakeTransport(courses=[{"id": 10}])
        with patch("worsaga.client._open_url", side_effect=transport):
            client.call(
                "gradereport_user_get_grade_items",
                courseid=10,
                userid=str(transport.userid),
            )
        params = transport.params_for("gradereport_user_get_grade_items")
        assert params["userid"] == [str(transport.userid)]

    def test_identity_param_refused_on_unmapped_function_too(self, client):
        # mod_assign_get_submission_status takes an optional userid on
        # current Moodle. Worsaga never sends one, so naming *anyone* there
        # is refused, with no request at all. The function is internal, so
        # call() refuses it by name before it looks at a parameter; the
        # parameter policy would refuse the userid on its own (see
        # TestParameterPolicy). Either way it is MoodleWriteAttemptError,
        # which no orchestrator swallows.
        transport = _FakeTransport()
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(MoodleWriteAttemptError, match="BLOCKED"):
                client.call(
                    "mod_assign_get_submission_status", assignid=1, userid=99,
                )
        assert transport.functions == []

    def test_useridfrom_filter_is_not_an_identity_claim(self, client):
        # useridfrom=0 means "any sender" and must stay untouched; only
        # useridto says whose mailbox is being read.
        transport = _FakeTransport()
        with patch("worsaga.client._open_url", side_effect=transport):
            client.call("core_message_get_messages", useridfrom=0)
        params = transport.params_for("core_message_get_messages")
        assert params["useridfrom"] == ["0"]
        assert params["useridto"] == [str(transport.userid)]

    def test_scope_error_is_not_swallowed_as_a_permission_warning(self):
        # Orchestrators re-raise MoodleWriteAttemptError rather than turning
        # it into a per-course "no access" warning; a scope violation needs
        # the same non-swallowable treatment.
        assert issubclass(MoodleScopeError, MoodleWriteAttemptError)

    def test_every_scoped_function_is_allowlisted(self):
        assert set(SELF_SCOPED_PARAMS) <= set(ALLOWED_FUNCTIONS)
        assert IDENTITY_PARAMS == {"userid", "useridto"}


# ── Config-based construction ──────────────────────────────────────


class TestClientConstruction:
    def test_client_from_config(self):
        cfg = MoodleConfig(url="https://example.com/moodle/", token="t", userid=42)
        c = MoodleClient(config=cfg)
        assert c.base_url == "https://example.com/moodle"  # trailing slash stripped
        assert c._config.userid == 42  # the configured hint


class TestVerifiedPrincipal:
    """The authenticated user id comes from the site, not from config.

    A configured ``WORSAGA_USERID`` is a hint. An elevated token plus a
    foreign id used to widen every self-scoped read; the site's own answer
    is now the only value that reaches the wire.
    """

    def _client(self, configured: int) -> MoodleClient:
        return MoodleClient(config=MoodleConfig(
            url="https://moodle.example.com", token="fake", userid=configured,
        ))

    def test_site_info_userid_wins_over_configured_hint(self, caplog):
        client = self._client(999)
        transport = _FakeTransport(userid=7, courses=[{"id": 10}])
        with patch("worsaga.client._open_url", side_effect=transport):
            with caplog.at_level("WARNING"):
                client.call("gradereport_user_get_grade_items", courseid=10)

        params = transport.params_for("gradereport_user_get_grade_items")
        assert params["userid"] == ["7"]
        # The mismatch is reported once, naming both values.
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "999" in warnings[0] and "7" in warnings[0]

    def test_configured_id_never_reaches_the_wire(self):
        client = self._client(999)
        transport = _FakeTransport(userid=7)
        with patch("worsaga.client._open_url", side_effect=transport):
            client.call("core_message_get_messages")
        assert transport.params_for("core_message_get_messages")["useridto"] == ["7"]

    def test_site_info_is_fetched_once_per_client(self):
        client = self._client(7)
        transport = _FakeTransport(userid=7)
        with patch("worsaga.client._open_url", side_effect=transport):
            client.call("core_message_get_messages")
            client.call("message_popup_get_popup_notifications")
            client.call("core_message_get_messages")
        assert transport.functions.count("core_webservice_get_site_info") == 1

    def test_site_info_memo_is_shared_with_the_connection_check(self):
        from worsaga.doctor import fetch_site_info

        client = self._client(7)
        transport = _FakeTransport(userid=7)
        with patch("worsaga.client._open_url", side_effect=transport):
            client.call("core_message_get_messages")
            assert fetch_site_info(client)["userid"] == 7
        assert transport.functions.count("core_webservice_get_site_info") == 1

    def test_matching_hint_warns_nothing(self, caplog):
        client = self._client(7)
        transport = _FakeTransport(userid=7)
        with patch("worsaga.client._open_url", side_effect=transport):
            with caplog.at_level("WARNING"):
                client.call("core_message_get_messages")
        assert [r for r in caplog.records if r.levelname == "WARNING"] == []

    def test_failed_verification_never_falls_back_to_the_hint(self):
        client = self._client(999)
        with patch(
            "worsaga.client._open_url",
            side_effect=urllib.error.URLError("connection refused"),
        ):
            with pytest.raises(urllib.error.URLError):
                client.call("core_message_get_messages")

    def test_site_without_a_user_id_is_refused_not_assumed(self):
        client = self._client(999)
        with patch(
            "worsaga.client._open_url", return_value=_FakeResponse(b"{}"),
        ):
            with pytest.raises(MoodleScopeError, match="did not report"):
                client.call("core_message_get_messages")

    def test_site_info_is_not_callable_through_the_public_call(self, client):
        # exposed: False -- reachable only through MoodleClient.site_info().
        with patch("worsaga.client._open_url") as mock_urlopen:
            with pytest.raises(
                MoodleWriteAttemptError, match="internal to Worsaga",
            ) as refused:
                client.call("core_webservice_get_site_info")
        mock_urlopen.assert_not_called()
        assert "Use MoodleClient.site_info()." in str(refused.value)

    def test_site_info_wrapper_still_works(self, client):
        transport = _FakeTransport(userid=7)
        with patch("worsaga.client._open_url", side_effect=transport):
            assert client.site_info() == {"userid": 7}

    def test_mutating_the_returned_site_info_cannot_poison_identity(self):
        # site_info() used to hand out the memo itself, so a caller could
        # rewrite the id every later request was scoped to.
        client = self._client(7)
        transport = _FakeTransport(userid=7)
        with patch("worsaga.client._open_url", side_effect=transport):
            info = client.site_info()
            info["userid"] = 999
            assert client.userid == 7
            client.get_messages()
            assert client.site_info()["userid"] == 7
        assert transport.params_for("core_message_get_messages")["useridto"] == ["7"]


class TestServerErrorTokenRedaction:
    """Moodle's own error text becomes a Worsaga error string, and that
    string is printed, logged, and pasted into bug reports."""

    # 32 chars like a real wstoken, but deliberately not hex-shaped, so
    # the release audit's credential scanner never mistakes it for one.
    TOKEN = "faketesttokenfaketesttoken000001"

    def _client(self) -> MoodleClient:
        return MoodleClient(config=MoodleConfig(
            url="https://moodle.example.com", token=self.TOKEN, userid=1,
        ))

    def _transport(self, message: str, errorcode: str = "invalidtoken"):
        payload = json.dumps({
            "exception": "moodle_exception",
            "errorcode": errorcode,
            "message": message,
        }).encode()

        def transport(req, timeout=30):
            params = urllib.parse.parse_qs(req.data.decode())
            if (params.get("wsfunction") or [""])[0] == \
                    "core_webservice_get_site_info":
                return _FakeResponse(json.dumps({"userid": 1}).encode())
            return _FakeResponse(payload)

        return transport

    def test_echoed_token_is_redacted_from_the_message(self):
        transport = self._transport(
            f"Invalid parameter: wstoken={self.TOKEN} was rejected"
        )
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(MoodleRequestError) as exc:
                self._client().get_courses()
        text = str(exc.value)
        assert self.TOKEN not in text
        assert "***" in text
        assert "was rejected" in text

    def test_urlencoded_token_is_redacted_too(self):
        # The token goes out through urlencode, so a server quoting the
        # request back can echo the percent-encoded form.
        token = "tok en+with/specials"
        encoded = urllib.parse.quote_plus(token)
        client = MoodleClient(config=MoodleConfig(
            url="https://moodle.example.com", token=token, userid=1,
        ))
        transport = self._transport(f"bad request: wstoken={encoded}")
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(MoodleRequestError) as exc:
                client.get_courses()
        assert encoded not in str(exc.value)
        assert "***" in str(exc.value)

    def test_errorcode_is_redacted_as_well(self):
        transport = self._transport("nope", errorcode=f"bad-{self.TOKEN}")
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(MoodleRequestError) as exc:
                self._client().get_courses()
        assert self.TOKEN not in exc.value.errorcode
        assert "***" in exc.value.errorcode

    def test_ordinary_errors_are_untouched(self):
        transport = self._transport("Invalid token - token not found")
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(MoodleRequestError) as exc:
                self._client().get_courses()
        assert str(exc.value) == (
            "Moodle API error: Invalid token - token not found"
        )

    def test_empty_token_does_not_redact_everything(self):
        client = MoodleClient(config=MoodleConfig(
            url="https://moodle.example.com", token="", userid=1,
        ))
        assert client._redact_token("plain message") == "plain message"


class TestParameterPolicy:
    """Only the parameters Worsaga sends for a function may go on the wire."""

    def test_array_index_suffix_is_stripped_for_matching(self):
        assert _param_base_name("courseids[0]") == "courseids"
        assert _param_base_name("events[courseids][3]") == "events[courseids]"
        assert _param_base_name("options[timestart]") == "options[timestart]"

    @pytest.mark.parametrize("wsfunction,params", [
        ("core_course_get_contents", {"courseid": 1, "options[0][name]": "x"}),
        ("core_message_get_messages", {"limitnum": 5, "currentuserid": 9}),
    ])
    def test_unknown_parameter_refused_before_any_request(
        self, client, wsfunction, params,
    ):
        with patch("worsaga.client._open_url") as mock_urlopen:
            with pytest.raises(MoodleParameterError, match="not part of what Worsaga"):
                client.call(wsfunction, **params)
        mock_urlopen.assert_not_called()

    @pytest.mark.parametrize("wsfunction,params", [
        ("mod_forum_get_forum_discussions", {"forumid": 1, "sortby": "id"}),
        ("mod_assign_get_submission_status", {"assignid": 1, "groupid": 3}),
    ])
    def test_unknown_parameter_refused_on_the_internal_path_too(
        self, client, wsfunction, params,
    ):
        # Not callable through call() at all, so the policy is exercised
        # the way the client's own wrappers reach them: being internal
        # exempts a function from nothing but the exposure rule.
        with patch("worsaga.client._open_url") as mock_urlopen:
            with pytest.raises(MoodleParameterError, match="not part of what Worsaga"):
                client._call(wsfunction, params, internal=True)
        mock_urlopen.assert_not_called()

    @pytest.mark.parametrize("value", [7, 99, "99"])
    def test_unlisted_identity_param_refused_with_no_network_at_all(
        self, client, value,
    ):
        """An identity param the policy omits needs no identity to judge.

        Worsaga never sends a userid to ``mod_assign_get_submission_status``,
        so the refusal is structural and must not cost even the site-info
        request that verifying an id would need. Driven on the internal
        path, the only one that reaches this function's parameter policy.
        """
        with patch("worsaga.client._open_url") as mock_urlopen:
            with pytest.raises(MoodleParameterError, match="BLOCKED"):
                client._call(
                    "mod_assign_get_submission_status",
                    {"assignid": 1, "userid": value},
                    internal=True,
                )
        mock_urlopen.assert_not_called()

    def test_mapped_identity_param_mismatch_still_verifies_first(self, client):
        # Where the policy *does* list the identity param, judging it needs
        # the verified id -- that one site-info call is the identity
        # mechanism, not the widened request.
        transport = _FakeTransport(userid=7)
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(MoodleScopeError):
                client.call(
                    "gradereport_user_get_grade_items", courseid=10, userid=99,
                )
        assert transport.functions == ["core_webservice_get_site_info"]

    def test_array_parameters_are_accepted(self, client):
        transport = _FakeTransport(courses=[{"id": 10}, {"id": 11}])
        with patch("worsaga.client._open_url", side_effect=transport):
            client.get_forums_by_courses([10, 11])
        params = transport.params_for("mod_forum_get_forums_by_courses")
        assert params["courseids[0]"] == ["10"]
        assert params["courseids[1]"] == ["11"]


class TestEnrolmentScope:
    """Course-scoped reads never leave the enrolment set."""

    COURSES = [{"id": 10, "shortname": "ECON101"}]

    @pytest.mark.parametrize("method,args", [
        ("get_course_contents", (999999,)),
        ("get_user_grade_items", (999999,)),
        ("get_assignments", (999999,)),
        ("get_assignments_by_courses", ([999999],)),
        ("get_forums_by_courses", ([999999],)),
        ("get_quizzes", ([999999],)),
    ])
    def test_non_enrolled_course_never_reaches_moodle(self, client, method, args):
        transport = _FakeTransport(courses=self.COURSES)
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(CourseNotFoundError):
                getattr(client, method)(*args)
        # Only identity + enrolment discovery went out.
        assert set(transport.functions) <= {
            "core_webservice_get_site_info", "core_enrol_get_users_courses",
        }

    def test_calendar_by_course_is_scoped_too(self, client):
        transport = _FakeTransport(courses=self.COURSES)
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(CourseNotFoundError):
                client.get_calendar_events(course_ids=[999999])
        assert "core_calendar_get_calendar_events" not in transport.functions

    def test_enrolled_course_is_allowed_through(self, client):
        transport = _FakeTransport(courses=self.COURSES)
        with patch("worsaga.client._open_url", side_effect=transport):
            client.get_course_contents(10)
        assert transport.params_for("core_course_get_contents")["courseid"] == ["10"]

    def test_enrolment_set_is_fetched_once_for_many_reads(self, client):
        transport = _FakeTransport(courses=self.COURSES)
        with patch("worsaga.client._open_url", side_effect=transport):
            client.get_course_contents(10)
            client.get_user_grade_items(10)
            client.get_forums_by_courses([10])
        assert transport.functions.count("core_enrol_get_users_courses") == 1

    def test_listing_courses_refreshes_the_enrolment_memo(self, client):
        transport = _FakeTransport(courses=self.COURSES)
        with patch("worsaga.client._open_url", side_effect=transport):
            assert client.enrolled_course_ids() == frozenset({10})
            transport.courses = [{"id": 10}, {"id": 11}]
            client.get_courses()
            assert client.enrolled_course_ids() == frozenset({10, 11})
            client.get_course_contents(11)
        assert "core_course_get_contents" in transport.functions

    def test_a_courses_code_is_remembered_and_never_asked_for(self, client):
        transport = _FakeTransport(courses=[
            {"id": 10, "shortname": "ECON101"}, {"id": "11", "shortname": "CS210"},
            {"id": 12},
        ])
        with patch("worsaga.client._open_url", side_effect=transport):
            assert client.listed_course_code(10) == ""
            assert transport.functions == []
            client.get_courses()
            asked = list(transport.functions)
            assert client.listed_course_code(10) == "ECON101"
            assert client.listed_course_code("10") == "ECON101"
            assert client.listed_course_code(11) == "CS210"
            for unknown in (12, 99, "x", None):
                assert client.listed_course_code(unknown) == ""
            transport.courses = [{"id": 11, "shortname": "CS211"}]
            client.get_courses()
            assert client.listed_course_code(11) == "CS211"
            assert client.listed_course_code(10) == ""
        assert transport.functions == [*asked, "core_enrol_get_users_courses"]

    # Raw call() must be bound by the same rule as the wrappers: the
    # dispatcher, not the convenience layer, is where the guarantee lives.
    RAW_COURSE_CALLS = [
        ("core_course_get_contents", {"courseid": 999999}),
        ("gradereport_user_get_grade_items", {"courseid": 999999}),
        ("mod_assign_get_assignments", {"courseids[0]": 999999}),
        ("mod_forum_get_forums_by_courses", {"courseids[0]": 999999}),
        ("mod_quiz_get_quizzes_by_courses", {"courseids[0]": 999999}),
        ("core_calendar_get_calendar_events", {"events[courseids][0]": 999999}),
    ]

    @pytest.mark.parametrize("wsfunction,params", RAW_COURSE_CALLS)
    def test_raw_call_cannot_escape_the_enrolment_set(
        self, client, wsfunction, params,
    ):
        transport = _FakeTransport(courses=self.COURSES)
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(CourseNotFoundError):
                client.call(wsfunction, **params)
        assert wsfunction not in transport.functions

    @pytest.mark.parametrize("wsfunction,params", RAW_COURSE_CALLS)
    def test_raw_call_allows_an_enrolled_course(self, client, wsfunction, params):
        enrolled = {key: 10 for key in params}
        transport = _FakeTransport(courses=self.COURSES)
        with patch("worsaga.client._open_url", side_effect=transport):
            client.call(wsfunction, **enrolled)
        assert wsfunction in transport.functions

    def test_raw_call_checks_every_id_in_an_array_param(self, client):
        transport = _FakeTransport(courses=self.COURSES)
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(CourseNotFoundError):
                client.call(
                    "mod_forum_get_forums_by_courses",
                    **{"courseids[0]": 10, "courseids[1]": 999999},
                )
        assert "mod_forum_get_forums_by_courses" not in transport.functions

    def test_course_list_discovery_is_not_itself_course_scoped(self, client):
        # The function the enrolment set comes from must carry no course
        # parameter, or the check would recurse into itself.
        from worsaga.client import ALLOWED_FUNCTION_POLICIES

        policy = ALLOWED_FUNCTION_POLICIES["core_enrol_get_users_courses"]
        assert not policy.get("course_params")

    def test_concurrent_refresh_keeps_the_newer_enrolment_set(self, client):
        """A slow older refresh must never overwrite a newer one.

        Committing outside the lock let two refreshes land out of order, so
        a course revoked between them could be re-authorised by the stale
        answer arriving last.
        """
        started = threading.Event()
        release = threading.Event()
        guard = threading.Lock()
        state = {"active": 0, "peak": 0, "seen": 0}

        def transport(req, timeout=30):
            params = urllib.parse.parse_qs(req.data.decode())
            if params["wsfunction"] == ["core_webservice_get_site_info"]:
                return _FakeResponse(json.dumps({"userid": 1}).encode())
            with guard:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                first = state["seen"] == 0
                state["seen"] += 1
            if first:
                started.set()
                release.wait(5.0)
                body = json.dumps([{"id": 10}]).encode()  # older: 10 enrolled
            else:
                body = json.dumps([]).encode()            # newer: 10 revoked
            with guard:
                state["active"] -= 1
            return _FakeResponse(body)

        with patch("worsaga.client._open_url", side_effect=transport):
            slow = threading.Thread(target=client.get_courses)
            slow.start()
            assert started.wait(5.0)
            fast = threading.Thread(target=client.get_courses)
            fast.start()
            fast.join(0.2)
            assert fast.is_alive(), "the second refresh must wait for the first"
            release.set()
            slow.join(5.0)
            fast.join(5.0)

        assert state["peak"] == 1, "course-list refreshes must not overlap"
        assert client.enrolled_course_ids() == frozenset()


class TestChildObjectIds:
    """An assignment or forum id is never a caller's to choose.

    Course ids are checked against the enrolment set at the dispatcher.
    Nothing equivalent exists for the id of an object *inside* a course:
    telling which course an assignment or a forum belongs to takes a
    request of its own. So the two functions that take such an id are
    internal to the client, their wrappers are private, and the public way
    in is a feature function that lists a validated course's children and
    uses only the ids that listing returned.
    """

    CHILD_FUNCTIONS = [
        ("mod_assign_get_submission_status", "assignid"),
        ("mod_forum_get_forum_discussions", "forumid"),
    ]
    COURSES = [{"id": 10, "shortname": "ECON101"}]
    FORUMS = [{"id": 5, "course": 10, "name": "Announcements"}]
    DISCUSSIONS = {"discussions": [
        {"discussion": 9, "name": "Update", "timemodified": 1000},
    ]}
    ASSIGNMENTS = {"courses": [{"id": 10, "assignments": [
        {"id": 31, "course": 10, "name": "Essay", "duedate": 0},
    ]}]}
    SUBMITTED = {"lastattempt": {"submission": {"status": "submitted"}}}

    def _forum_transport(self):
        return _RoutedTransport({
            "mod_forum_get_forums_by_courses": self.FORUMS,
            "mod_forum_get_forum_discussions": self.DISCUSSIONS,
        }, courses=self.COURSES)

    def _assignment_transport(self):
        return _RoutedTransport({
            "mod_assign_get_assignments": self.ASSIGNMENTS,
            "mod_assign_get_submission_status": self.SUBMITTED,
        }, courses=self.COURSES)

    @pytest.mark.parametrize("wsfunction,param", CHILD_FUNCTIONS)
    def test_call_refuses_the_function_by_name(self, client, wsfunction, param):
        with patch("worsaga.client._open_url") as mock_urlopen:
            with pytest.raises(MoodleWriteAttemptError, match="internal to Worsaga"):
                client.call(wsfunction, **{param: 5})
        mock_urlopen.assert_not_called()

    @pytest.mark.parametrize("wsfunction, feature", [
        ("mod_assign_get_submission_status",
         "worsaga.assignments.get_assignment_status(client, course_id, "),
        ("mod_forum_get_forum_discussions",
         "worsaga.forums.get_forum_discussions(client, course_id, "),
    ])
    def test_the_refusal_names_the_function_that_takes_the_course(
        self, client, wsfunction, feature,
    ):
        # The client's own wrappers for these are private now. Told to
        # "use the method that wraps it", a caller would be sent to a
        # method it is not meant to call, and one that checks nothing.
        with pytest.raises(MoodleWriteAttemptError) as refused:
            client.call(wsfunction)
        message = str(refused.value)
        assert f"Use {feature}" in message
        assert "method that wraps it" not in message
        assert "._get_" not in message

    def test_every_function_call_refuses_says_what_to_use_instead(self):
        import importlib

        from worsaga.client import INTERNAL_FUNCTION_ALTERNATIVES

        internal = {
            name for name, policy in ALLOWED_FUNCTION_POLICIES.items()
            if not policy["exposed"]
        }
        assert set(INTERNAL_FUNCTION_ALTERNATIVES) == internal
        for wsfunction, instead in INTERNAL_FUNCTION_ALTERNATIVES.items():
            # The thing named exists, and is public all the way down.
            dotted = instead.split("(")[0]
            *path, name = dotted.split(".")
            assert not any(part.startswith("_") for part in [*path, name])
            owner = (
                MoodleClient if path == ["MoodleClient"]
                else importlib.import_module(".".join(path))
            )
            assert callable(getattr(owner, name)), (wsfunction, dotted)

    @pytest.mark.parametrize("name", [
        "get_assignment_submission_status", "get_forum_discussions",
    ])
    def test_neither_client_offers_a_public_method_that_takes_one(self, name):
        from worsaga.demo import DemoMoodleClient

        assert not hasattr(MoodleClient, name)
        # The demo client stands in for the real one on every surface, so
        # a public method left behind there would be a path the real one
        # does not have, and one the surfaces could come to depend on.
        assert not hasattr(DemoMoodleClient, name)
        assert callable(getattr(MoodleClient, f"_{name}"))
        assert callable(getattr(DemoMoodleClient, f"_{name}"))

    def test_no_exposed_function_takes_an_id_nothing_binds(self):
        """The rule, checked against the whole allowlist.

        A parameter that names an object by id is either a course id
        checked against the enrolment set, or the identity parameter filled
        in from the verified user. A function with any other is internal,
        so a new allowlist entry that takes a child id and is left exposed
        fails here.
        """
        for wsfunction, policy in ALLOWED_FUNCTION_POLICIES.items():
            if not policy["exposed"]:
                continue
            bound = set(policy.get("course_params", ()))
            bound.add(policy.get("injects"))
            loose = {
                name for name in policy["params"]
                if re.search(r"ids?(\]|$)", name) and name not in bound
            }
            assert not loose, (wsfunction, loose)

    def test_forum_discussions_are_reached_through_the_course(self, client):
        from worsaga.forums import get_forum_discussions

        transport = self._forum_transport()
        with patch("worsaga.client._open_url", side_effect=transport):
            records = get_forum_discussions(client, 10)
        assert [record["discussion_id"] for record in records] == [9]
        # The id that went out is the one the course's own listing returned.
        assert _feature_params(transport, "mod_forum_get_forums_by_courses") == {
            "courseids[0]": ["10"],
        }
        assert _feature_params(transport, "mod_forum_get_forum_discussions") == {
            "forumid": ["5"],
        }

    def test_a_forum_the_course_does_not_list_is_never_asked_about(self, client):
        from worsaga.client import ForumNotFoundError
        from worsaga.forums import get_forum_discussions

        transport = self._forum_transport()
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(ForumNotFoundError):
                get_forum_discussions(client, 10, forum_id=6666)
        assert "mod_forum_get_forum_discussions" not in transport.functions

    def test_a_course_this_user_is_not_in_reaches_no_forum_function(self, client):
        from worsaga.forums import get_forum_discussions

        transport = self._forum_transport()
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(CourseNotFoundError):
                get_forum_discussions(client, 77)
        assert not [name for name in transport.functions if "forum" in name]

    def test_recent_updates_are_reached_through_the_courses(self, client):
        from worsaga.forums import get_latest_updates

        transport = self._forum_transport()
        with patch("worsaga.client._open_url", side_effect=transport), \
             patch("worsaga.forums.time.time", return_value=1500):
            updates = get_latest_updates(client)
        assert [update["discussion_id"] for update in updates] == [9]
        assert _feature_params(transport, "mod_forum_get_forum_discussions") == {
            "forumid": ["5"],
        }

    def test_submission_status_is_reached_through_the_course(self, client):
        from worsaga.assignments import get_assignments

        transport = self._assignment_transport()
        with patch("worsaga.client._open_url", side_effect=transport):
            records = get_assignments(client, course_id=10)
        assert [(r["id"], r["submitted"]) for r in records] == [(31, True)]
        assert _feature_params(transport, "mod_assign_get_submission_status") == {
            "assignid": ["31"],
        }

    def test_an_assignment_the_course_does_not_list_is_never_asked_about(
        self, client,
    ):
        from worsaga.assignments import get_assignment_status

        transport = self._assignment_transport()
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(AssignmentNotFoundError):
                get_assignment_status(client, 10, 7401)
        asked = [
            params["assignid"] for name, params in transport.calls
            if name == "mod_assign_get_submission_status"
        ]
        assert asked == [["31"]]

    def test_the_sync_collects_forums_through_the_courses(self, client, tmp_path):
        # The sync has its own forum collection. Run against the real
        # client, so a method it calls that the client no longer has shows
        # up here and not only against a hand-written double.
        from worsaga.sync import run_sync

        transport = self._forum_transport()
        with patch("worsaga.client._open_url", side_effect=transport):
            result = run_sync(
                client, cache_path=tmp_path / "cache.db", categories="forums",
            )
        assert result["outcome"] == "success", result["warnings"]
        assert result["categories"]["forums"]["items"] == 1
        assert _feature_params(transport, "mod_forum_get_forum_discussions") == {
            "forumid": ["5"],
        }


class TestClientConvenienceMethods:
    def test_submission_status_wrapper_sends_only_the_assignment_id(self, client):
        transport = _FakeTransport()
        with patch("worsaga.client._open_url", side_effect=transport):
            client._get_assignment_submission_status(10)
        # One request, and no identity lookup ahead of it: the function is
        # sent no user id, so there is none to verify.
        assert transport.functions == ["mod_assign_get_submission_status"]
        assert _feature_params(transport, "mod_assign_get_submission_status") == {
            "assignid": ["10"],
        }

    def test_mod_assign_get_grades_is_not_allowlisted(self, client):
        # Removed in 0.6.0: the response can include other students'
        # grades for teacher-capable tokens and no feature needs it.
        from worsaga.client import ALLOWED_FUNCTIONS, MoodleWriteAttemptError

        assert "mod_assign_get_grades" not in ALLOWED_FUNCTIONS
        with pytest.raises(MoodleWriteAttemptError):
            client.call("mod_assign_get_grades", **{"assignmentids[0]": 10})

    def test_get_user_grade_items_leaves_identity_to_the_dispatcher(self, client):
        # The wrapper names only the course; call() fills in the verified
        # user id, so identity is resolved in exactly one place.
        with patch.object(client, "_require_enrolled"), \
             patch.object(client, "call", return_value={}) as mock_call:
            client.get_user_grade_items(10)
        mock_call.assert_called_once_with(
            "gradereport_user_get_grade_items",
            courseid=10,
        )

    def test_get_user_grade_items_is_self_only(self, client):
        # Removed in 0.8.2: the method takes no user-id parameter at all, so
        # it cannot be aimed at another student even with a token that
        # carries teacher capabilities.
        params = inspect.signature(MoodleClient.get_user_grade_items).parameters
        assert list(params) == ["self", "course_id"]
        with pytest.raises(TypeError):
            client.get_user_grade_items(10, 99)

    def test_get_user_grade_items_wire_params_carry_own_userid(self, client):
        # Guarded at the wire, not just the call() seam: the request body
        # always carries the site-verified userid.
        transport = _FakeTransport(userid=7, courses=[{"id": 10}])
        with patch("worsaga.client._open_url", side_effect=transport):
            client.get_user_grade_items(10)

        params = transport.params_for("gradereport_user_get_grade_items")
        assert params["courseid"] == ["10"]
        assert params["userid"] == ["7"]

    def test_core_course_get_courses_is_not_allowlisted(self, client):
        # Removed in 0.8.2: it reads course metadata by arbitrary id, so it
        # can describe courses this account is not enrolled in. Enrolment-
        # scoped discovery through core_enrol_get_users_courses is the
        # sanctioned path, and nothing called this.
        assert "core_course_get_courses" not in ALLOWED_FUNCTIONS
        with patch("worsaga.client._open_url") as mock_urlopen:
            with pytest.raises(MoodleWriteAttemptError):
                client.call("core_course_get_courses", **{"options[ids][0]": 5})
        mock_urlopen.assert_not_called()

    def test_core_grades_get_grades_is_not_allowlisted(self, client):
        # Removed in 0.8.2: it takes a userids list, so a teacher-capable
        # token could read other students' grades through it. The
        # authenticated user's own gradebook comes from
        # gradereport_user_get_grade_items.
        assert "core_grades_get_grades" not in ALLOWED_FUNCTIONS
        with patch("worsaga.client._open_url") as mock_urlopen:
            with pytest.raises(MoodleWriteAttemptError):
                client.call(
                    "core_grades_get_grades", courseid=10, **{"userids[0]": 99},
                )
        mock_urlopen.assert_not_called()

    def test_get_course_grades_is_gone(self, client):
        # The multi-user grade reader was deleted, not merely unused.
        assert not hasattr(client, "get_course_grades")

    def test_get_forums_by_courses(self, client):
        with patch.object(client, "_require_enrolled"), \
             patch.object(client, "call", return_value={}) as mock_call:
            assert client.get_forums_by_courses([10, 11]) == {}
        mock_call.assert_called_once_with(
            "mod_forum_get_forums_by_courses",
            **{"courseids[0]": 10, "courseids[1]": 11},
        )

    def test_get_forums_by_courses_wraps_moodle_list_payload(self, client):
        forum = {"id": 5, "course": 10, "name": "Announcements"}
        with patch.object(client, "_require_enrolled"), \
             patch.object(client, "call", return_value=[forum]):
            assert client.get_forums_by_courses([10]) == {"forums": [forum]}

    @pytest.mark.parametrize("reply", [None, 42, "error", True])
    def test_a_reply_that_is_no_listing_is_not_an_empty_one(self, client, reply):
        # Turned into an empty listing, it let a sync record an account
        # with no forums.
        from worsaga.forums import ForumListingError, listed_forums

        with patch.object(client, "_require_enrolled"), \
             patch.object(client, "call", return_value=reply):
            with pytest.raises(ForumListingError):
                listed_forums(client, [10], strict=True)

    def test_forum_discussions_wrapper_sends_only_the_forum_id(self, client):
        transport = _FakeTransport()
        with patch("worsaga.client._open_url", side_effect=transport):
            client._get_forum_discussions(5)
        assert transport.functions == ["mod_forum_get_forum_discussions"]
        assert _feature_params(transport, "mod_forum_get_forum_discussions") == {
            "forumid": ["5"],
        }

    def test_get_popup_notifications(self, client):
        # The mailbox owner is injected by call(), from the verified id.
        with patch.object(client, "call", return_value={}) as mock_call:
            client.get_popup_notifications(unread_only=True)
        mock_call.assert_called_once_with(
            "message_popup_get_popup_notifications",
            newestfirst=1,
            limit=100,
            offset=0,
        )

    def test_get_messages(self, client):
        with patch.object(client, "call", return_value={}) as mock_call:
            client.get_messages(since_time=123)
        assert mock_call.call_args.args == ("core_message_get_messages",)
        assert "currentuserid" not in mock_call.call_args.kwargs
        assert "timefrom" not in mock_call.call_args.kwargs
        assert mock_call.call_args.kwargs["useridfrom"] == 0
        assert mock_call.call_args.kwargs["read"] == 2

    @pytest.mark.parametrize("wsfunction,fetch", [
        ("message_popup_get_popup_notifications",
         lambda c: c.get_popup_notifications()),
        ("message_popup_get_popup_notifications",
         lambda c: c.get_popup_notifications(unread_only=True)),
        ("core_message_get_messages", lambda c: c.get_messages()),
        ("core_message_get_messages", lambda c: c.get_messages(since_time=123)),
    ])
    def test_mailbox_requests_send_exactly_what_the_policy_lists(
        self, client, wsfunction, fetch,
    ):
        """One request shape per function, whatever the caller asked for.

        Moodle gives the notification function no read-state filter and
        the message function no time filter, so neither argument has
        anything to add to the request; the callers filter what comes
        back. And the policy lists what is sent and nothing besides, so
        there is no spare parameter for a raw ``call()`` to use.
        """
        transport = _FakeTransport(userid=7)
        with patch("worsaga.client._open_url", side_effect=transport):
            fetch(client)
        sent = _feature_params(transport, wsfunction)
        assert set(sent) == ALLOWED_FUNCTION_POLICIES[wsfunction]["params"]
        assert transport.functions.count(wsfunction) == 1

    def test_mailbox_requests_ask_for_the_newest_hundred_and_no_more(self, client):
        transport = _FakeTransport(userid=7)
        with patch("worsaga.client._open_url", side_effect=transport):
            client.get_popup_notifications(unread_only=True)
            client.get_messages(since_time=123)
        notifications = _feature_params(
            transport, "message_popup_get_popup_notifications",
        )
        messages = _feature_params(transport, "core_message_get_messages")
        assert (notifications["newestfirst"], notifications["limit"],
                notifications["offset"]) == (["1"], ["100"], ["0"])
        assert (messages["newestfirst"], messages["limitnum"],
                messages["limitfrom"]) == (["1"], ["100"], ["0"])

    def test_get_messages_wire_params_carry_verified_userid(self, client):
        transport = _FakeTransport(userid=7)
        with patch("worsaga.client._open_url", side_effect=transport):
            client.get_messages()
        assert transport.params_for("core_message_get_messages")["useridto"] == ["7"]

    def test_get_calendar_events(self, client):
        with patch.object(client, "_require_enrolled"), \
             patch.object(client, "call", return_value={}) as mock_call:
            client.get_calendar_events(course_ids=[10], timestart=1, timeend=2)
        mock_call.assert_called_once_with(
            "core_calendar_get_calendar_events",
            **{
                "events[courseids][0]": 10,
                "options[timestart]": 1,
                "options[timeend]": 2,
            },
        )

    def test_get_action_events_by_timesort(self, client):
        with patch.object(client, "call", return_value={}) as mock_call:
            client.get_action_events_by_timesort(1, 2, limit=50)
        mock_call.assert_called_once_with(
            "core_calendar_get_action_events_by_timesort",
            timesortfrom=1,
            timesortto=2,
            limitnum=50,
        )


class TestDownloadFile:
    def test_download_file_reads_files_within_default_cap(self, client):
        payload = b"x" * (11 * 1024 * 1024)
        with patch("worsaga.client._open_url", return_value=_FakeResponse(payload)):
            data = client.download_file("https://moodle.example.com/pluginfile.php/123/file.pptx")
        assert data == payload
        assert len(data) == len(payload)

    def test_download_file_oversize_body_is_skipped_not_truncated(self, client):
        payload = b"abcdef"
        with patch("worsaga.client._open_url", return_value=_FakeResponse(payload)):
            with pytest.raises(DownloadError) as exc_info:
                client.download_file(
                    "https://moodle.example.com/pluginfile.php/123/file.txt",
                    max_bytes=3,
                )
        assert exc_info.value.code == "oversize"

    def test_download_file_oversize_content_length_precheck(self, client):
        response = _FakeResponse(b"", headers={"Content-Length": str(60 * 1024 * 1024)})
        with patch("worsaga.client._open_url", return_value=response):
            with pytest.raises(DownloadError) as exc_info:
                client.download_file(
                    "https://moodle.example.com/pluginfile.php/123/big.pdf",
                )
        assert exc_info.value.code == "oversize"

    def test_download_file_uncapped_when_explicitly_requested(self, client):
        payload = b"abcdef"
        with patch("worsaga.client._open_url", return_value=_FakeResponse(payload)):
            data = client.download_file(
                "https://moodle.example.com/pluginfile.php/123/file.txt",
                max_bytes=None,
            )
        assert data == payload

    def test_download_file_adds_token_only_to_moodle_file_url(self, client):
        seen = {}

        def _fake_urlopen(req, timeout=30):
            seen["url"] = req.full_url
            return _FakeResponse(b"ok")

        with patch("worsaga.client._open_url", side_effect=_fake_urlopen):
            data = client.download_file(
                "https://moodle.example.com/pluginfile.php/123/file.txt?forcedownload=1",
            )

        assert data == b"ok"
        assert "forcedownload=1" in seen["url"]
        assert "token=fake" in seen["url"]

    def test_download_file_sends_user_agent(self, client):
        seen = {}

        def _fake_urlopen(req, timeout=30):
            seen["ua"] = req.get_header("User-agent")
            return _FakeResponse(b"ok")

        with patch("worsaga.client._open_url", side_effect=_fake_urlopen):
            client.download_file(
                "https://moodle.example.com/pluginfile.php/123/file.txt",
            )

        from worsaga.client import _user_agent
        assert seen["ua"] == _user_agent()

    def test_download_file_rejects_external_host_before_tokenizing(self, client):
        with patch("worsaga.client._open_url") as mock_urlopen:
            with pytest.raises(DownloadError) as exc_info:
                client.download_file(
                    "https://evil.example.com/pluginfile.php/123/file.txt",
                )

        assert exc_info.value.code == "invalid_url"
        mock_urlopen.assert_not_called()

    def test_download_file_accepts_explicit_default_port(self, client):
        # The configured base URL is stored canonically (no :443), but a
        # Moodle instance may still emit file URLs carrying one; comparing
        # raw netlocs read that as a different origin.
        with patch("worsaga.client._open_url", return_value=_FakeResponse(b"ok")):
            data = client.download_file(
                "https://moodle.example.com:443/pluginfile.php/123/file.txt",
            )
        assert data == b"ok"

    def test_download_file_accepts_default_port_on_the_base_side(self):
        # The mirror case, for an http loopback instance.
        local = MoodleClient(config=MoodleConfig(
            url="http://localhost", token="fake", userid=1,
        ))
        with patch("worsaga.client._open_url", return_value=_FakeResponse(b"ok")):
            data = local.download_file(
                "http://localhost:80/pluginfile.php/123/file.txt",
            )
        assert data == b"ok"

    def test_download_file_still_rejects_a_genuinely_different_port(self, client):
        with patch("worsaga.client._open_url") as mock_urlopen:
            with pytest.raises(DownloadError) as exc_info:
                client.download_file(
                    "https://moodle.example.com:8443/pluginfile.php/123/file.txt",
                )
        assert exc_info.value.code == "invalid_url"
        mock_urlopen.assert_not_called()

    def test_download_file_rejects_non_file_moodle_url(self, client):
        with patch("worsaga.client._open_url") as mock_urlopen:
            with pytest.raises(DownloadError) as exc_info:
                client.download_file(
                    "https://moodle.example.com/mod/url/view.php?id=123",
                )

        assert exc_info.value.code == "invalid_url"
        mock_urlopen.assert_not_called()

    @pytest.mark.parametrize("status,code", [(401, "auth"), (403, "auth"), (404, "not_found"), (500, "network")])
    def test_download_file_categorizes_http_errors(self, client, status, code):
        error = urllib.error.HTTPError(
            "https://moodle.example.com/pluginfile.php/123/file.txt?token=fake",
            status, "boom", hdrs=None, fp=None,
        )
        with patch("worsaga.client._open_url", side_effect=error):
            with pytest.raises(DownloadError) as exc_info:
                client.download_file(
                    "https://moodle.example.com/pluginfile.php/123/file.txt",
                )
        assert exc_info.value.code == code
        # Redaction: no token, no URL in the message or the chained cause.
        assert "token=" not in str(exc_info.value)
        assert "pluginfile" not in str(exc_info.value)
        assert exc_info.value.__cause__ is None

    def test_download_file_categorizes_network_errors(self, client):
        with patch(
            "worsaga.client._open_url",
            side_effect=urllib.error.URLError("connection refused"),
        ):
            with pytest.raises(DownloadError) as exc_info:
                client.download_file(
                    "https://moodle.example.com/pluginfile.php/123/file.txt",
                )
        assert exc_info.value.code == "network"

    def test_download_file_empty_body_is_structured_error(self, client):
        with patch("worsaga.client._open_url", return_value=_FakeResponse(b"")):
            with pytest.raises(DownloadError) as exc_info:
                client.download_file(
                    "https://moodle.example.com/pluginfile.php/123/file.txt",
                )
        assert exc_info.value.code == "empty"

    @pytest.mark.parametrize("max_bytes", [MAX_DOWNLOAD_BYTES, None])
    def test_a_body_that_ends_before_its_announced_length_is_not_the_file(
        self, client, max_bytes,
    ):
        """A connection that closed early, read by ``http.client`` itself.

        A bounded read hands back whatever arrived, and it was returned as
        the file: unreadable to the extractor, and remembered by the
        index as a file that cannot be read.
        """
        raw = _http_reply(b"x" * 24, headers={"Content-Length": "346"})
        with patch("worsaga.client._open_url", return_value=_parsed(raw)):
            with pytest.raises(DownloadError) as exc_info:
                client.download_file(
                    "https://moodle.example.com/pluginfile.php/123/deck.pptx",
                    max_bytes=max_bytes,
                )
        assert exc_info.value.code == "network"

    def test_the_failure_says_how_much_arrived(self, client):
        raw = _http_reply(b"x" * 24, headers={"Content-Length": "346"})
        with patch("worsaga.client._open_url", return_value=_parsed(raw)):
            with pytest.raises(DownloadError, match="24 of the 346 bytes"):
                client.download_file(
                    "https://moodle.example.com/pluginfile.php/123/deck.pptx",
                )

    @pytest.mark.parametrize("headers,body,expected", [
        ({"Content-Length": "24"}, b"x" * 24, b"x" * 24),
        # Ended by the connection closing, as HTTP allows: nothing promised.
        ({}, b"x" * 24, b"x" * 24),
        # With a transfer coding the length is not the one to go by, and
        # http.client does not go by it either.
        (
            {"Transfer-Encoding": "chunked", "Content-Length": "999"},
            b"5\r\nhello\r\n0\r\n\r\n", b"hello",
        ),
    ], ids=["as announced", "no length", "chunked"])
    def test_a_body_that_kept_its_word_is_returned(
        self, client, headers, body, expected,
    ):
        raw = _http_reply(body, headers=headers)
        with patch("worsaga.client._open_url", return_value=_parsed(raw)):
            data = client.download_file(
                "https://moodle.example.com/pluginfile.php/123/deck.pptx",
            )
        assert data == expected

    def test_a_length_that_is_not_binding_does_not_decide_the_limit(
        self, client,
    ):
        """Chunked: the body is five bytes, whatever the header claims."""
        raw = _http_reply(
            b"5\r\nhello\r\n0\r\n\r\n",
            headers={"Transfer-Encoding": "chunked", "Content-Length": "999"},
        )
        with patch("worsaga.client._open_url", return_value=_parsed(raw)):
            data = client.download_file(
                "https://moodle.example.com/pluginfile.php/123/deck.pptx",
                max_bytes=8,
            )
        assert data == b"hello"

    def test_a_binding_length_over_the_limit_is_still_refused_unread(
        self, client,
    ):
        raw = _http_reply(b"x" * 24, headers={"Content-Length": "999"})
        with patch("worsaga.client._open_url", return_value=_parsed(raw)):
            with pytest.raises(DownloadError, match="999 bytes") as exc_info:
                client.download_file(
                    "https://moodle.example.com/pluginfile.php/123/deck.pptx",
                    max_bytes=8,
                )
        assert exc_info.value.code == "oversize"


def _http_reply(body: bytes, *, headers: dict) -> bytes:
    """Return an HTTP/1.1 200 reply as it would arrive on the wire."""
    head = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
    return f"HTTP/1.1 200 OK\r\n{head}\r\n".encode() + body


def _parsed(raw: bytes) -> http.client.HTTPResponse:
    """Return *raw* read by ``http.client``, as a socket would hand it over."""

    class _Socket:
        def makefile(self, mode, *args, **kwargs):
            return io.BytesIO(raw)

    response = http.client.HTTPResponse(_Socket())
    response.begin()
    return response


def _exception_response(*, errorcode: str, message: str) -> "_FakeResponse":
    """A _FakeResponse carrying a Moodle web-service exception payload."""
    payload = json.dumps({
        "exception": "dml_missing_record_exception",
        "errorcode": errorcode,
        "message": message,
    }).encode()
    return _FakeResponse(payload)


def _missing_record_transport(course_id: int, *, errorcode="invalidrecord",
                              message="Can't find data record in database "
                                      "table course.") -> _FakeTransport:
    """Transport where *course_id* is enrolled but Moodle reports it missing.

    The pre-network enrolment check now stops an id this account is not in,
    so the Moodle-error mapping below is only reachable for an enrolled
    course whose record the server nonetheless refuses.
    """
    payload = json.dumps({
        "exception": "dml_missing_record_exception",
        "errorcode": errorcode,
        "message": message,
    }).encode()
    return _FakeTransport(courses=[{"id": course_id}], payload=payload)


class TestDomainNotFoundErrors:
    """Moodle "record not found" failures become friendly, classifiable
    domain exceptions instead of raw DB wording."""

    def test_course_contents_missing_record_raises_course_not_found(self, client):
        transport = _missing_record_transport(999999)
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(CourseNotFoundError) as exc_info:
                client.get_course_contents(999999)
        assert exc_info.value.course_id == 999999
        assert "999999" in str(exc_info.value)
        assert "not enrolled or does not exist" in str(exc_info.value)
        # The raw Moodle DB wording is replaced, not surfaced.
        assert "data record" not in str(exc_info.value)

    def test_course_not_found_detected_by_errorcode_only(self, client):
        # A localised (non-English) message must still be classified via
        # the stable errorcode.
        transport = _missing_record_transport(
            42,
            errorcode="invalidcourseid",
            message="No se puede encontrar el registro",
        )
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(CourseNotFoundError):
                client.get_course_contents(42)

    def test_grade_items_missing_record_raises_course_not_found(self, client):
        transport = _missing_record_transport(555)
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(CourseNotFoundError) as exc_info:
                client.get_user_grade_items(555)
        assert exc_info.value.course_id == 555

    def test_submission_status_missing_record_raises_assignment_not_found(self, client):
        response = _exception_response(
            errorcode="invalidrecord",
            message="Can't find data record in database table assign.",
        )
        with patch("worsaga.client._open_url", return_value=response):
            with pytest.raises(AssignmentNotFoundError) as exc_info:
                client._get_assignment_submission_status(777)
        assert exc_info.value.assignment_id == 777
        # AssignmentNotFoundError stays a ValueError for backward compat.
        assert isinstance(exc_info.value, ValueError)

    def test_non_missing_record_moodle_error_stays_request_error(self, client):
        # An auth/permission failure must keep raising, not be swallowed as
        # a not-found domain error.
        response = _exception_response(
            errorcode="accessexception",
            message="Access control exception",
        )
        with patch("worsaga.client._open_url", return_value=response):
            with pytest.raises(MoodleRequestError) as exc_info:
                client.get_course_contents(1)
        assert not isinstance(exc_info.value, CourseNotFoundError)
        assert "Moodle API error" in str(exc_info.value)
        assert exc_info.value.errorcode == "accessexception"


class TestServiceDisabled:
    """A site that has switched web services off is its own answer.

    Not a rejected token — nothing the user does with their credentials
    changes it — and not an unreachable site. The message says so,
    attributes the decision to the institution, and stops there: Worsaga
    documents no way around it.
    """

    #: The two errorcodes Moodle raises: web services off site-wide, and
    #: the external service a token belongs to being disabled.
    PAYLOADS = ("enablewsdescription", "servicenotavailable")

    def _transport(self, errorcode: str):
        """Every call answers with the disabled-service exception payload."""
        payload = json.dumps({
            "exception": "moodle_exception",
            "errorcode": errorcode,
            "message": "Web services are not enabled on this site.",
        }).encode()

        def transport(req, timeout=30):
            return _FakeResponse(payload)

        return transport

    @pytest.mark.parametrize("errorcode", PAYLOADS)
    def test_client_raises_the_dedicated_error(self, client, errorcode):
        with patch("worsaga.client._open_url", side_effect=self._transport(errorcode)):
            with pytest.raises(MoodleServiceDisabledError) as exc_info:
                client.site_info()
        assert str(exc_info.value) == SERVICE_DISABLED_MESSAGE
        assert exc_info.value.errorcode == errorcode

    def test_message_is_respectful_and_offers_no_workaround(self):
        text = SERVICE_DISABLED_MESSAGE.lower()
        assert "institution's decision" in text
        assert "cannot be used" in text
        # ASCII only: this reaches Windows consoles.
        SERVICE_DISABLED_MESSAGE.encode("ascii")
        # Nothing in it may read as a route around the decision.
        for forbidden in (
            "instead", "workaround", "work around", "bypass", "scrap",
            "another way", "alternative", "try ", "however",
        ):
            assert forbidden not in text, forbidden

    def test_not_classified_as_an_auth_failure(self):
        from worsaga.syncstate import classify_failure

        for errorcode in self.PAYLOADS:
            exc = MoodleRequestError("off", errorcode=errorcode)
            assert is_service_disabled_error(exc)
            assert not is_auth_error(exc)
            assert classify_failure(exc) == "service_disabled"

    def test_a_real_auth_failure_is_still_auth(self):
        from worsaga.syncstate import classify_failure

        exc = MoodleRequestError("nope", errorcode="invalidtoken")
        assert not is_service_disabled_error(exc)
        assert is_auth_error(exc)
        assert classify_failure(exc) == "auth"

    def test_message_fallback_when_the_errorcode_is_missing(self):
        # A proxy that drops the errorcode still leaves English text.
        exc = MoodleRequestError("Web services are not enabled on this site.")
        assert is_service_disabled_error(exc)
        assert not is_auth_error(exc)

    def test_connection_check_reports_service_disabled(self, client):
        from worsaga.doctor import ConnectionCheckError, fetch_site_info

        with patch("worsaga.client._open_url",
                   side_effect=self._transport("enablewsdescription")):
            with pytest.raises(ConnectionCheckError) as exc_info:
                fetch_site_info(client)
        assert exc_info.value.code == "service_disabled"
        assert str(exc_info.value) == SERVICE_DISABLED_MESSAGE

    def test_mcp_get_connection_info_returns_the_structured_code(self, client):
        from worsaga import mcp_server

        with patch.object(mcp_server, "_get_client", return_value=client), \
             patch("worsaga.client._open_url",
                   side_effect=self._transport("servicenotavailable")):
            result = mcp_server.get_connection_info()
        assert result["error_code"] == "service_disabled"
        assert result["error"] == SERVICE_DISABLED_MESSAGE
        assert result["error_code"] in mcp_server.ERROR_CODES

    def test_cli_doctor_prints_the_message(self, capsys):
        from worsaga.cli import main

        with patch("worsaga.client._open_url",
                   side_effect=self._transport("enablewsdescription")):
            with pytest.raises(SystemExit) as exc_info:
                main(["doctor"])
        assert exc_info.value.code == 1
        out = capsys.readouterr().out
        assert SERVICE_DISABLED_MESSAGE in out
        assert "token" not in out.lower().replace("web-service", "")


# ── Redirect policy ────────────────────────────────────────────────
#
# urllib's default opener follows redirects silently. The client replaces
# it with one that follows nothing and judges each Location itself, so
# these tests drive the seam (``worsaga.client._open_url``) and assert on
# what each hop actually put on the wire.

#: A base64-shaped token. The ``+`` and ``/`` are the point: they are what
#: make the percent-encoded and double-encoded spellings differ from the
#: raw one, so the token-echo tests can tell the three apart. A hex token
#: encodes to itself and would make those tests agree by accident.
REDIRECT_TOKEN = "rEd1rect+Suite/Token0123456789ab"

MOODLE_FILE = "https://moodle.example.com/pluginfile.php/123/file.txt"

#: A presigned object-store URL of the shape a real Moodle site emits when
#: it offloads pluginfile.php. The query is a bearer credential in its own
#: right, which is why no refusal is allowed to reproduce it.
PRESIGNED_QUERY = (
    "X-Amz-Algorithm=AWS4-HMAC-SHA256"
    "&X-Amz-Credential=AKIAEXAMPLE%2F20260101%2Feu-west-1%2Fs3%2Faws4_request"
    "&X-Amz-Expires=900"
    "&X-Amz-Signature=9f8e7d6c5b4a39281706"
)


@pytest.fixture()
def redirect_client():
    """A client whose token is long enough to be worth echoing."""
    return MoodleClient(config=MoodleConfig(
        url="https://moodle.example.com", token=REDIRECT_TOKEN, userid=1,
    ))


def _redirect(status: int, location: str | None) -> urllib.error.HTTPError:
    """A 3xx as the no-redirect opener delivers it: an HTTPError + headers."""
    headers = email.message.Message()
    if location is not None:
        headers["Location"] = location
    return urllib.error.HTTPError(MOODLE_FILE, status, "redirect", headers, None)


class _HopTransport:
    """Replays a script of hops, recording exactly what each one sent.

    Each entry is either an exception to raise (a redirect) or a response
    to return. :attr:`urls` and :attr:`headers` are what the assertions are
    really about: which URL each hop requested, and which headers it
    carried while doing it.
    """

    def __init__(self, script):
        self.script = list(script)
        self.urls: list[str] = []
        self.headers: list[list[tuple[str, str]]] = []

    def __call__(self, req, timeout=30):
        self.urls.append(req.full_url)
        self.headers.append(sorted(req.header_items()))
        if not self.script:
            raise AssertionError(f"unexpected extra request to {req.full_url}")
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    def header_names(self, hop: int) -> list[str]:
        return sorted(name.lower() for name, _ in self.headers[hop])


def _request_header_literals() -> list[list[str]]:
    """Return the header names of every ``Request(...)`` the client builds.

    Read off the module's AST rather than its text, so a header named only
    in a docstring does not count and one built for real cannot hide.
    """
    import worsaga.client as client_module

    tree = ast.parse(inspect.getsource(client_module))
    built: list[list[str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name != "Request":
            continue
        for keyword in node.keywords:
            if keyword.arg == "headers" and isinstance(keyword.value, ast.Dict):
                built.append([
                    key.value for key in keyword.value.keys
                    if isinstance(key, ast.Constant)
                ])
    return built


class TestRedirectsFollowed:
    def test_same_origin_redirect_is_followed_verbatim(self, redirect_client):
        # A token echoed back to the origin that issued it is where the
        # token already belongs, so the Location is used exactly as written.
        moved = (
            "https://moodle.example.com/pluginfile.php/123/moved.txt"
            f"?token={urllib.parse.quote(REDIRECT_TOKEN, safe='')}"
            "&forcedownload=1"
        )
        transport = _HopTransport([_redirect(302, moved), _FakeResponse(b"payload")])
        with patch("worsaga.client._open_url", side_effect=transport):
            data = redirect_client.download_file(MOODLE_FILE)

        assert data == b"payload"
        assert len(transport.urls) == 2
        assert transport.urls[1] == moved
        assert "token=" in transport.urls[1]
        assert "forcedownload=1" in transport.urls[1]

    def test_cross_host_https_redirect_keeps_the_presigned_signature(
        self, redirect_client,
    ):
        # The whole reason cross-host hops are allowed at all: a real site
        # offloading pluginfile.php to S3 or a CDN. Tidying the query would
        # invalidate the signature and break every such site.
        presigned = (
            f"https://files.cdn-example.net/bucket/123/file.txt?{PRESIGNED_QUERY}"
        )
        transport = _HopTransport([
            _redirect(302, presigned), _FakeResponse(b"cdn bytes"),
        ])
        with patch("worsaga.client._open_url", side_effect=transport):
            data = redirect_client.download_file(MOODLE_FILE)

        assert data == b"cdn bytes"
        assert transport.urls[1] == presigned
        assert "X-Amz-Signature=9f8e7d6c5b4a39281706" in transport.urls[1]

        # Nothing of Worsaga's goes to the other host: one header, and it
        # is the User-Agent. No token, no cookie, no Authorization.
        assert transport.header_names(1) == ["user-agent"]
        assert REDIRECT_TOKEN not in transport.urls[1]
        assert "token" not in transport.urls[1].lower()

    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    def test_every_redirect_status_is_recognised(self, redirect_client, status):
        moved = "https://moodle.example.com/pluginfile.php/123/moved.txt"
        transport = _HopTransport([_redirect(status, moved), _FakeResponse(b"ok")])
        with patch("worsaga.client._open_url", side_effect=transport):
            assert redirect_client.download_file(MOODLE_FILE) == b"ok"
        assert transport.urls[1] == moved

    def test_a_relative_location_resolves_against_the_current_hop(
        self, redirect_client,
    ):
        transport = _HopTransport([
            _redirect(302, "/pluginfile.php/123/elsewhere.txt"),
            _FakeResponse(b"ok"),
        ])
        with patch("worsaga.client._open_url", side_effect=transport):
            assert redirect_client.download_file(MOODLE_FILE) == b"ok"
        assert transport.urls[1] == (
            "https://moodle.example.com/pluginfile.php/123/elsewhere.txt"
        )

    def test_every_hop_takes_its_own_slot_under_the_base_origin(
        self, redirect_client,
    ):
        """Three hops are three requests, and the coordinator sees three.

        Also pins the conservative half of the rule: a hop that lands on a
        CDN is still paced by the *base* origin's coordinator, so one
        download cannot split itself across two rate budgets.
        """
        slots: list[str] = []
        origins: list[str] = []

        class _RecordingCoordinator:
            @contextlib.contextmanager
            def request_slot(self):
                slots.append("slot")
                yield 0.0

            def note_backpressure(self, **kwargs):
                raise AssertionError("no backpressure in this test")

            def take_retry_budget(self):
                raise AssertionError("no retry in this test")

        def _coordinator_for(url):
            origins.append(url)
            return _RecordingCoordinator()

        transport = _HopTransport([
            _redirect(302, f"https://files.cdn-example.net/b/f.txt?{PRESIGNED_QUERY}"),
            _FakeResponse(b"ok"),
        ])
        with patch("worsaga.client.coordinator_for", side_effect=_coordinator_for), \
             patch("worsaga.client._open_url", side_effect=transport):
            assert redirect_client.download_file(MOODLE_FILE) == b"ok"

        assert slots == ["slot", "slot"]
        assert origins == ["https://moodle.example.com"]


def _refused_download(client, location, *, status=302):
    """Drive one refused redirect and hand back the DownloadError."""
    transport = _HopTransport([_redirect(status, location)])
    with patch("worsaga.client._open_url", side_effect=transport):
        with pytest.raises(DownloadError) as exc_info:
            client.download_file(MOODLE_FILE)
    # Refused means refused: the destination was never requested.
    assert len(transport.urls) == 1
    return exc_info.value


class TestRedirectsRefused:
    _refused = staticmethod(_refused_download)

    @pytest.mark.parametrize("location", [
        "http://files.cdn-example.net/bucket/file.txt",
        "ftp://files.cdn-example.net/bucket/file.txt",
    ])
    def test_a_cross_host_scheme_that_is_not_https_is_refused(
        self, redirect_client, location,
    ):
        error = self._refused(redirect_client, location)
        assert error.code == "redirect"
        assert "not https" in str(error)

    def test_user_info_in_the_target_is_refused_and_never_reported(
        self, redirect_client,
    ):
        error = self._refused(
            redirect_client,
            "https://sneaky:hunter2@files.cdn-example.net/bucket/file.txt",
        )
        assert error.code == "redirect"
        assert "user-info" in str(error)
        # The credentials must not survive into the report either.
        assert "sneaky" not in str(error)
        assert "hunter2" not in str(error)

    @pytest.mark.parametrize("host", [
        "10.0.0.1",
        "169.254.169.254",
        "127.0.0.1",
        "192.168.1.1",
        "172.16.0.1",
        "[::1]",
        "[::ffff:127.0.0.1]",
        "0.0.0.0",
    ])
    def test_a_non_routable_ip_literal_target_is_refused(
        self, redirect_client, host,
    ):
        error = self._refused(redirect_client, f"https://{host}/bucket/file.txt")
        assert error.code == "redirect"
        assert "non-routable IP address" in str(error)

    def test_a_public_ip_literal_target_is_allowed(self, redirect_client):
        # Guards the guard: the IP rule must reject address *classes*, not
        # every literal, or it would be indistinguishable from "no literals".
        transport = _HopTransport([
            _redirect(302, "https://93.184.216.34/bucket/file.txt"),
            _FakeResponse(b"ok"),
        ])
        with patch("worsaga.client._open_url", side_effect=transport):
            assert redirect_client.download_file(MOODLE_FILE) == b"ok"

    def test_more_hops_than_the_cap_are_refused(self, redirect_client):
        chain = [
            _redirect(302, f"https://moodle.example.com/pluginfile.php/123/{n}.txt")
            for n in range(MAX_REDIRECTS + 1)
        ]
        transport = _HopTransport(chain)
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(DownloadError) as exc_info:
                redirect_client.download_file(MOODLE_FILE)

        assert exc_info.value.code == "redirect"
        assert f"more than {MAX_REDIRECTS} redirects" in str(exc_info.value)
        # The cap is on hops followed, so the original plus MAX_REDIRECTS.
        assert len(transport.urls) == MAX_REDIRECTS + 1

    @pytest.mark.parametrize("spelling", [
        REDIRECT_TOKEN,
        urllib.parse.quote(REDIRECT_TOKEN, safe=""),
        urllib.parse.quote(urllib.parse.quote(REDIRECT_TOKEN, safe=""), safe=""),
        urllib.parse.quote(REDIRECT_TOKEN, safe="").replace("%2B", "%2b").replace(
            "%2F", "%2f",
        ),
    ])
    def test_a_target_echoing_this_client_token_is_refused(
        self, redirect_client, spelling,
    ):
        """Raw, percent-encoded, double-encoded, lower-case-escape.

        Every spelling ``worsaga.redact.secret_forms`` knows, because that
        is the function this check reuses rather than re-deriving.
        """
        error = self._refused(
            redirect_client,
            f"https://files.cdn-example.net/bucket/file.txt?auth={spelling}",
        )
        assert error.code == "redirect"
        assert "echo an authentication credential" in str(error)
        assert REDIRECT_TOKEN not in str(error)

    @pytest.mark.parametrize("name", ["token", "wstoken", "WSTOKEN", "Token"])
    def test_a_target_carrying_a_credential_parameter_is_refused(
        self, redirect_client, name,
    ):
        # Somebody else's credential is still a credential: the parameter
        # name is refused whatever value it carries.
        error = self._refused(
            redirect_client,
            f"https://files.cdn-example.net/bucket/file.txt?{name}=notourtoken",
        )
        assert error.code == "redirect"
        assert "echo an authentication credential" in str(error)

    @pytest.mark.parametrize("query", [
        "id=1;wstoken=notourtoken", "id=1;token=notourtoken",
        "id=1&x=2;Token=notourtoken",
    ])
    def test_a_credential_parameter_after_a_semicolon_is_refused(
        self, redirect_client, query,
    ):
        # A semicolon separates parameters for many servers as an
        # ampersand does, so what follows one is a parameter of its own.
        error = self._refused(
            redirect_client, f"https://files.cdn-example.net/bucket/file.txt?{query}",
        )
        assert error.code == "redirect"
        assert "echo an authentication credential" in str(error)

    def test_a_redirect_without_a_location_is_a_network_failure(
        self, redirect_client,
    ):
        error = self._refused(redirect_client, None)
        # Not a destination Worsaga refused — a server that answered a
        # relocation without saying where. That is a broken reply.
        assert error.code == "network"
        assert "no Location header" in str(error)

    def test_the_refusal_never_reports_the_presigned_query(
        self, redirect_client, caplog,
    ):
        """The origin gets reported; the path and the query never do.

        A cross-host presigned URL's query *is* a temporary credential, and
        it is the kind the redactor deliberately cannot match — no
        token-ish parameter name, nothing token-shaped. So the check is
        that it was never built into any report in the first place: not the
        message, not the repr, not anything at WARNING or above. The path
        goes the same way, for the same reason: it is server-chosen text.
        """
        target = (
            f"http://files.cdn-example.net/bucket/123/file.txt?{PRESIGNED_QUERY}"
        )
        transport = _HopTransport([_redirect(302, target)])

        with caplog.at_level(logging.WARNING):
            with patch("worsaga.client._open_url", side_effect=transport):
                with pytest.raises(DownloadError) as exc_info:
                    redirect_client.download_file(MOODLE_FILE)

        error = exc_info.value
        assert error.code == "redirect"
        logged = "\n".join(
            record.getMessage() for record in caplog.records
            if record.levelno >= logging.WARNING
        )
        # A refused download has to be visible to whoever can fix the site.
        assert logged.strip()

        for surface in (str(error), repr(error), logged):
            assert " to http://files.cdn-example.net: " in surface
            for secret in (
                "X-Amz-Signature", "9f8e7d6c5b4a39281706",
                "X-Amz-Credential", "AKIAEXAMPLE",
                "X-Amz-Algorithm", "X-Amz-Expires", "?",
                "bucket", "/123",
            ):
                assert secret not in surface, (secret, surface)


class TestWebServiceRedirectsRefused:
    def test_a_web_service_post_answered_with_a_redirect_is_refused(
        self, redirect_client,
    ):
        # Following it would be worse than useless: urllib's own 302
        # handling turns the POST into a bodiless GET, so the "successful"
        # reply would answer a request that no longer carried the call.
        elsewhere = (
            "https://relocated.example.net:8443/webservice/rest/server.php"
            f"?wstoken={REDIRECT_TOKEN}&wsfunction=core_webservice_get_site_info"
        )
        transport = _HopTransport([_redirect(302, elsewhere)])
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(MoodleRedirectError) as exc_info:
                redirect_client.site_info()

        error = exc_info.value
        assert isinstance(error, MoodleRequestError)
        assert error.status == 302
        assert error.errorcode == "redirect"
        # Nothing was fetched from the destination.
        assert len(transport.urls) == 1

        message = str(error)
        assert "302" in message
        assert "core_webservice_get_site_info" in message
        # Sanitized: the origin (with its explicit port), and no more of
        # the destination than that — no path, no query.
        assert " to https://relocated.example.net:8443: " in message
        assert error.target == "https://relocated.example.net:8443"
        assert "server.php" not in message
        assert "wstoken" not in message
        assert REDIRECT_TOKEN not in message
        assert "?" not in message

    def test_a_same_origin_web_service_redirect_is_refused_too(
        self, redirect_client,
    ):
        # Same origin is not a licence on the API path: server.php does not
        # redirect, so one that does is a misconfiguration either way.
        transport = _HopTransport([
            _redirect(302, "https://moodle.example.com/login/index.php"),
        ])
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(MoodleRedirectError) as exc_info:
                redirect_client.site_info()
        assert "must not be redirected" in str(exc_info.value)
        assert len(transport.urls) == 1


class TestRedirectHopCredentials:
    def test_every_request_the_client_builds_carries_only_a_user_agent(self):
        """No Cookie, no Authorization, anywhere — checked structurally.

        A redirect hop is built fresh rather than copied from the request
        before it, so there is nothing to forget to strip; this asserts the
        stronger property that no header of that kind is constructed at all.
        """
        built = _request_header_literals()
        assert built, "the AST scan found no Request(headers=...) at all"
        for names in built:
            assert names == ["User-Agent"], names

    def test_the_client_has_no_cookie_jar(self):
        # urllib only keeps cookies if an HTTPCookieProcessor is installed,
        # and the module's opener is built by hand precisely so that the
        # handler list is something a reader can check.
        import worsaga.client as client_module

        handlers = client_module._NO_REDIRECT_OPENER.handlers
        assert not any(
            isinstance(handler, urllib.request.HTTPCookieProcessor)
            for handler in handlers
        )
        assert any(
            isinstance(handler, client_module._NoRedirectHandler)
            for handler in handlers
        )

    def test_the_opener_is_never_installed_globally(self):
        """``install_opener`` is never *called*, only explained.

        Matched against the AST rather than the source text, for the same
        reason the allowlist reachability scan is: the module names the
        function in a comment saying why it does not use it, and a text
        search cannot tell that apart from using it.
        """
        import worsaga.client as client_module

        tree = ast.parse(inspect.getsource(client_module))
        called = {
            node.func.attr if isinstance(node.func, ast.Attribute)
            else getattr(node.func, "id", "")
            for node in ast.walk(tree) if isinstance(node, ast.Call)
        }
        assert "install_opener" not in called


# ── Redirect policy: review-round hardening ────────────────────────
#
# Six holes found reviewing the policy above, each reproduced before it
# was fixed. The theme of most of them: the policy judged the URL as
# ``urlsplit`` parses it, while ``Request``/``http.client`` act on
# something else.

#: A real Moodle token shape - 32 hex characters. It gets its own fixture
#: because ``secret_forms`` collapses to a single spelling for it (there is
#: nothing in hex that ``quote`` escapes), which is exactly the case where
#: matching the forms alone is weakest. Assembled from pieces rather than
#: written out, following ``HEX_SENTINEL`` in ``tests/test_redaction.py``:
#: ``scripts/audit_public_release.sh`` scans every tracked file for
#: credential-shaped literals, and 32 lowercase hex characters is exactly
#: what it is looking for. Obviously synthetic either way.
HEX_TOKEN = "a1b2" + "c3d4e5f6" * 3 + "0718"


@pytest.fixture()
def hex_token_client():
    return MoodleClient(config=MoodleConfig(
        url="https://moodle.example.com", token=HEX_TOKEN, userid=1,
    ))


class TestEncodedAuthority:
    """``Request`` unquotes the authority; ``urlsplit`` does not.

    So a policy that reads the parsed hostname and a fetch that uses
    ``Request.host`` can be looking at two different hosts, and every
    address-class and user-info rule becomes bypassable by writing the
    authority percent-encoded.
    """

    @pytest.mark.parametrize("location,decodes_to", [
        ("https://127%2E0%2E0%2E1/x", "127.0.0.1"),
        ("https://169%2E254%2E169%2E254/latest/meta-data/", "169.254.169.254"),
        ("https://%5B%3A%3A1%5D/private", "[::1]"),
        ("https://user%40evil.example/path", "user@evil.example"),
        ("https://evil.example%2Ecom/x", "evil.example.com"),
        ("https://moodle.example.com%2Eevil.net/x", "moodle.example.com.evil.net"),
    ])
    def test_a_percent_encoded_authority_is_refused(
        self, redirect_client, location, decodes_to,
    ):
        # The premise: urllib really would connect somewhere else.
        assert urllib.request.Request(location).host == decodes_to
        error = _refused_download(redirect_client, location)
        assert error.code == "redirect"
        assert "percent-encoded" in str(error)

    def test_a_request_whose_authority_is_not_the_one_checked_is_refused(
        self, redirect_client,
    ):
        """The reconciliation, which closes the class rather than the cases.

        Refusing encoded authorities already stops every spelling known
        today, so the only way to reach this check is to disable the rule
        in front of it - which is precisely the situation it exists for: a
        spelling some future urllib decodes and this policy does not.
        """
        transport = _HopTransport([_redirect(302, "https://127%2E0%2E0%2E1/x")])
        with patch("worsaga.client._unsafe_authority", return_value=None), \
             patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(DownloadError) as exc_info:
                redirect_client.download_file(MOODLE_FILE)

        assert exc_info.value.code == "redirect"
        assert "not the one that was checked" in str(exc_info.value)
        assert len(transport.urls) == 1

    def test_the_reconciliation_passes_an_ordinary_target(self, redirect_client):
        # Guards the guard: it must compare authorities, not refuse them.
        presigned = f"https://files.cdn-example.net/b/f.txt?{PRESIGNED_QUERY}"
        transport = _HopTransport([_redirect(302, presigned), _FakeResponse(b"ok")])
        with patch("worsaga.client._open_url", side_effect=transport):
            assert redirect_client.download_file(MOODLE_FILE) == b"ok"
        assert transport.urls[1] == presigned


class TestSameOriginAuthority:
    """Same origin is not a licence to skip the *authority* rules.

    A Location whose user-info hides the real authority behind a matching
    hostname compares equal on origin, and used to be followed verbatim -
    with the token still in its query.
    """

    def test_a_same_origin_target_with_user_info_is_refused(self, redirect_client):
        sneaky = (
            "https://evil.example@moodle.example.com/pluginfile.php/1/f.txt"
            f"?token={urllib.parse.quote(REDIRECT_TOKEN, safe='')}"
        )
        # The premise: the origin comparison really does call this a match.
        from worsaga.client import _effective_origin

        assert (
            _effective_origin(urllib.parse.urlparse(sneaky))
            == _effective_origin(
                urllib.parse.urlparse("https://moodle.example.com")
            )
        )
        error = _refused_download(redirect_client, sneaky)
        assert error.code == "redirect"
        assert "user-info" in str(error)

    @pytest.mark.parametrize("location", [
        "https://moodle%2Eexample%2Ecom/pluginfile.php/1/f.txt",
        "https://moodle.example.com/bad path",
    ])
    def test_same_origin_targets_still_face_the_authority_rules(
        self, redirect_client, location,
    ):
        assert _refused_download(redirect_client, location).code == "redirect"

    def test_a_clean_same_origin_target_is_still_followed(self, redirect_client):
        # The authority rules must not cost the ordinary case.
        moved = "https://moodle.example.com/pluginfile.php/123/moved.txt"
        transport = _HopTransport([_redirect(302, moved), _FakeResponse(b"ok")])
        with patch("worsaga.client._open_url", side_effect=transport):
            assert redirect_client.download_file(MOODLE_FILE) == b"ok"
        assert transport.urls[1] == moved


class TestEncodedTokenEcho:
    def test_secret_forms_collapses_for_a_real_token_shape(self):
        # The premise of the test below, asserted rather than assumed: for
        # 32 hex characters there is exactly one spelling, so a substring
        # match against the forms cannot see an encoded echo on its own.
        assert len(secret_forms(HEX_TOKEN)) == 1

    @pytest.mark.parametrize("spelling", [
        HEX_TOKEN,
        "".join(f"%{ord(c):02x}" for c in HEX_TOKEN),
        "".join(f"%{ord(c):02X}" for c in HEX_TOKEN),
        "".join(f"%25{ord(c):02x}" for c in HEX_TOKEN),
    ])
    def test_an_encoded_token_spelling_is_still_refused(
        self, hex_token_client, spelling,
    ):
        """Raw, and encoded even where nothing needed encoding.

        This is the shape a proxy or plugin produces when it reflects the
        request URL back with aggressive encoding - the unintentional echo
        the rule exists for, rather than a crafted one.
        """
        error = _refused_download(
            hex_token_client,
            f"https://files.cdn-example.net/bucket/file.txt?auth={spelling}",
        )
        assert error.code == "redirect"
        assert "echo an authentication credential" in str(error)

    @pytest.mark.parametrize("name", ["%74oken", "wsTOKEN"])
    def test_an_encoded_credential_parameter_name_is_refused(
        self, hex_token_client, name,
    ):
        error = _refused_download(
            hex_token_client,
            f"https://files.cdn-example.net/bucket/file.txt?{name}=whatever",
        )
        assert error.code == "redirect"

    def test_a_clean_presigned_target_is_still_followed(self, hex_token_client):
        """The accept path, with the token shape that widened the check.

        A policy that refused everything would pass every rejection test in
        this file and break every Moodle site that offloads to a CDN.
        """
        presigned = f"https://files.cdn-example.net/bucket/123/file.txt?{PRESIGNED_QUERY}"
        transport = _HopTransport([_redirect(302, presigned), _FakeResponse(b"pdf")])
        with patch("worsaga.client._open_url", side_effect=transport):
            assert hex_token_client.download_file(MOODLE_FILE) == b"pdf"
        assert transport.urls[1] == presigned
        assert "X-Amz-Signature=9f8e7d6c5b4a39281706" in transport.urls[1]


class TestControlCharacterTargets:
    """``http.client`` raises ``InvalidURL`` quoting the path and query.

    On a cross-host hop that query is a presigned bearer credential, and
    the exception is neither an ``OSError`` nor a ``URLError``, so it used
    to escape ``download_file`` entirely. Both halves are fixed: the target
    is refused at policy time, and the boundary catches the exception
    anyway.
    """

    @pytest.mark.parametrize("bad", [" ", "\x00", "\x1f", "\x7f"])
    def test_a_target_with_control_characters_is_refused_and_sanitized(
        self, redirect_client, bad,
    ):
        error = _refused_download(
            redirect_client,
            f"https://files.cdn-example.net/bucket/x{bad}y?{PRESIGNED_QUERY}",
        )
        assert error.code == "redirect"                      # structured
        assert "control characters" in str(error)
        for secret in ("X-Amz-Signature", "9f8e7d6c5b4a39281706", "AKIAEXAMPLE"):
            assert secret not in str(error)                  # sanitized

    def test_an_invalid_url_from_the_transport_is_caught_and_sanitized(
        self, redirect_client,
    ):
        """The second half, proven with the policy out of the picture.

        Whatever reaches ``http.client``, its ``InvalidURL`` message quotes
        the request path and query. This asserts the guarantee holds
        independently of the policy half being complete.
        """
        boom = http.client.InvalidURL(
            f"URL can't contain control characters. '/x?{PRESIGNED_QUERY}'"
        )
        assert not isinstance(boom, OSError)
        assert not isinstance(boom, urllib.error.URLError)

        with patch("worsaga.client._open_url", side_effect=boom):
            with pytest.raises(DownloadError) as exc_info:
                redirect_client.download_file(MOODLE_FILE)

        error = exc_info.value
        assert error.code == "network"
        assert error.__context__ is None
        for secret in ("X-Amz-Signature", "9f8e7d6c5b4a39281706", "AKIAEXAMPLE"):
            assert secret not in str(error)


class TestNoBearerUrlOnTheExceptionChain:
    """``raise ... from None`` suppresses display, not the attribute.

    ``__context__`` still referenced the urllib error, and a urllib error
    from a cross-host hop holds the presigned URL. Nothing in Worsaga
    printed it, but this module promises those URLs do not survive.
    """

    def test_a_categorised_http_failure_carries_no_context(self, redirect_client):
        cdn = f"https://files.cdn-example.net/b/f.txt?{PRESIGNED_QUERY}"
        transport = _HopTransport([
            _redirect(302, cdn),
            urllib.error.HTTPError(cdn, 404, "gone", None, None),
        ])
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(DownloadError) as exc_info:
                redirect_client.download_file(MOODLE_FILE)

        error = exc_info.value
        assert error.code == "not_found"
        assert error.__cause__ is None
        assert error.__context__ is None
        assert "9f8e7d6c5b4a39281706" not in str(error)

    def test_a_refused_redirect_carries_no_context_either(self, redirect_client):
        error = _refused_download(
            redirect_client,
            f"http://files.cdn-example.net/b/f.txt?{PRESIGNED_QUERY}",
        )
        assert error.__cause__ is None
        assert error.__context__ is None

    def test_an_invalid_url_refusal_carries_no_context(self, redirect_client):
        with pytest.raises(DownloadError) as exc_info:
            redirect_client.download_file("https://evil.example.com/pluginfile.php/1/f")
        assert exc_info.value.code == "invalid_url"
        assert exc_info.value.__context__ is None


class TestEveryThreeHundredIsHandled:
    @pytest.mark.parametrize("status", [300, 301, 302, 303, 304, 305, 306, 307, 308])
    def test_the_web_service_path_refuses_every_3xx_structurally(
        self, redirect_client, status,
    ):
        # "Refuse redirects outright" has to mean every 3xx, not only the
        # five that relocate: a 300 may carry a Location too.
        transport = _HopTransport([
            _redirect(status, "https://elsewhere.example.net/webservice/rest/server.php"),
        ])
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(MoodleRedirectError) as exc_info:
                redirect_client.site_info()
        assert exc_info.value.status == status
        assert exc_info.value.errorcode == "redirect"
        assert len(transport.urls) == 1

    @pytest.mark.parametrize("status", [300, 304, 305, 306])
    def test_the_download_path_reports_a_non_relocation_3xx_as_network(
        self, redirect_client, status,
    ):
        error = _refused_download(
            redirect_client,
            "https://moodle.example.com/pluginfile.php/1/f.txt",
            status=status,
        )
        assert error.code == "network"
        assert "relocation statuses" in str(error)

    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    def test_the_download_path_still_follows_the_five_that_relocate(
        self, redirect_client, status,
    ):
        moved = "https://moodle.example.com/pluginfile.php/123/moved.txt"
        transport = _HopTransport([_redirect(status, moved), _FakeResponse(b"ok")])
        with patch("worsaga.client._open_url", side_effect=transport):
            assert redirect_client.download_file(MOODLE_FILE) == b"ok"

    def test_a_non_3xx_http_error_is_untouched(self, redirect_client):
        # The 3xx gate widened; it must not have swallowed anything else.
        transport = _HopTransport([
            urllib.error.HTTPError(MOODLE_FILE, 500, "boom", None, None),
        ])
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(DownloadError) as exc_info:
                redirect_client.download_file(MOODLE_FILE)
        assert exc_info.value.code == "network"
        assert "HTTP 500" in str(exc_info.value)


# ── A credential in the name the server chose ──────────────────────
#
# ``_download_display_name`` keeps the last segment of the URL path, and
# that segment is the *server's* to choose. Moodle's tokenised file
# endpoint carries a credential as a path segment, and a file named after
# a token needs no server bug at all — so the one string every download
# failure message is built around can be the token itself.


def _token_named_failure(code: str, name: str = HEX_TOKEN):
    """Return ``(fileurl, transport script, kwargs)`` provoking *code*.

    Every entry aims at a URL whose display name is *name* — the token
    itself unless a test says otherwise — so each of the eight declared
    codes gets its message built around a credential.
    """
    named_file = f"https://moodle.example.com/pluginfile.php/123/{name}"

    def http(status: int, headers: dict | None = None):
        carried = email.message.Message()
        for header, value in (headers or {}).items():
            carried[header] = value
        return urllib.error.HTTPError(
            MOODLE_FILE, status, "boom", carried, None,
        )

    scenarios = {
        # Refused before anything is sent — and the name is built anyway.
        "invalid_url": (
            f"https://moodle.example.com/mod/url/view.php/{name}", [], {},
        ),
        "empty": (named_file, [_FakeResponse(b"")], {}),
        "oversize": (
            named_file, [_FakeResponse(b"abcdef")], {"max_bytes": 3},
        ),
        "auth": (named_file, [http(403)], {}),
        "not_found": (named_file, [http(404)], {}),
        "network": (named_file, [urllib.error.URLError("refused")], {}),
        # Met on every attempt, so the retries run out.
        "rate_limited": (
            named_file,
            [http(429, {"Retry-After": "1"})] * MAX_ATTEMPTS,
            {},
        ),
        # A cross-host scheme downgrade: judged, and refused.
        "redirect": (
            named_file,
            [http(302, {"Location": "http://files.example.net/x"})],
            {},
        ),
    }
    assert code in scenarios, (
        f"no scenario reproduces DownloadError code {code!r} against a "
        "token-named file; add one rather than leaving the path unchecked"
    )
    return scenarios[code]


class TestATokenInTheDisplayNameNeverReachesTheMessage:
    """``DownloadError`` promises token-free messages; make it true here.

    The CLI and the MCP server both redact on the way out, so this was
    never a live user-visible leak. But ``DownloadError`` states the
    guarantee on its own terms, and ``MoodleClient`` is a public Python
    API: a caller that catches the exception and logs it gets whatever
    the message holds, with no boundary in between. So the untrusted
    piece is scrubbed where it becomes text.

    The registry is emptied immediately before each download, so nothing
    below can pass on the strength of a secret some other layer happened
    to register — only the client's own token can do the work.
    """

    @pytest.mark.parametrize("code", sorted(DOWNLOAD_ERROR_CODES))
    def test_no_download_failure_quotes_the_token(self, hex_token_client, code):
        fileurl, script, kwargs = _token_named_failure(code)
        # The premise: the name really is the credential.
        assert HEX_TOKEN in fileurl
        forget_secrets()

        transport = _HopTransport(script)
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(DownloadError) as exc_info:
                hex_token_client.download_file(fileurl, **kwargs)

        error = exc_info.value
        assert error.code == code
        message = str(error)
        assert HEX_TOKEN not in message, message
        assert not any(HEX_TOKEN in str(arg) for arg in error.args), error.args
        # Positive half: the name was there and was replaced, rather than
        # the message having quietly stopped naming the file at all.
        assert REDACTED in message, message

    def test_an_ordinary_filename_is_still_reported_as_written(
        self, hex_token_client,
    ):
        # Guards the guard: redaction must not flatten every name into
        # ``***``, or the failure stops telling anyone which file failed.
        forget_secrets()
        transport = _HopTransport([
            urllib.error.HTTPError(MOODLE_FILE, 404, "nf", None, None),
        ])
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(DownloadError) as exc_info:
                hex_token_client.download_file(
                    "https://moodle.example.com/pluginfile.php/123/lecture-04.pdf",
                )
        message = str(exc_info.value)
        assert "lecture-04.pdf" in message
        assert REDACTED not in message

    def test_a_credential_parameter_in_the_name_goes_too(self, hex_token_client):
        """The other redaction rule, reached through the same seam.

        A path segment can carry a credential belonging to somebody
        else — one this client was never configured with — written the
        way Moodle writes them into the links it returns. Catching that
        is the parameter rule's job, and it applies here because the
        scrub is the shared implementation rather than a bespoke compare
        against our own token.
        """
        forget_secrets()
        stranger = "wstoken%3Dnot-this-clients-credential"
        transport = _HopTransport([
            urllib.error.HTTPError(MOODLE_FILE, 404, "nf", None, None),
        ])
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(DownloadError) as exc_info:
                hex_token_client.download_file(
                    f"https://moodle.example.com/pluginfile.php/123/{stranger}",
                )
        message = str(exc_info.value)
        assert "not-this-clients-credential" not in message
        assert REDACTED in message


class TestServerChosenStringsInWebServiceMessages:
    """The same class of exposure on the web-service path.

    A reply's declared ``Content-Type`` is server-chosen text that two
    ``MoodleResponseError`` messages reproduce verbatim, and ``URLError``
    carries a ``reason`` urllib may have built around the request it was
    making. Neither is the download display name, and both are the same
    mistake: an untrusted string quoted into a message that promises not
    to carry a credential.
    """

    @pytest.mark.parametrize("content_type", [
        "text/html; boundary=" + HEX_TOKEN,
        "application/x-echo; wstoken=" + HEX_TOKEN,
    ])
    def test_a_declared_content_type_cannot_carry_the_token(
        self, hex_token_client, content_type,
    ):
        forget_secrets()
        response = _FakeResponse(
            b"<html>login</html>", headers={"Content-Type": content_type},
        )
        with patch("worsaga.client._open_url", return_value=response):
            with pytest.raises(MoodleResponseError) as exc_info:
                hex_token_client.site_info()
        message = str(exc_info.value)
        assert HEX_TOKEN not in message, message
        assert REDACTED in message

    def test_a_url_error_reason_cannot_carry_the_token(self, hex_token_client):
        forget_secrets()
        reason = f"tunnel to /pluginfile.php?token={HEX_TOKEN} failed"
        with patch(
            "worsaga.client._open_url",
            side_effect=urllib.error.URLError(reason),
        ):
            with pytest.raises(DownloadError) as exc_info:
                hex_token_client.download_file(MOODLE_FILE)
        message = str(exc_info.value)
        assert exc_info.value.code == "network"
        assert HEX_TOKEN not in message, message


# ── A credential that comes back percent-encoded ───────────────────
#
# Everything above scrubs the spellings a secret is known to have. A
# server can hand the token back in one that is not on any list: every
# character escaped whether it needed it or not (``%61`` for ``a``), and
# that escaped again, to any depth. Thirty-two hex characters have exactly
# one literal spelling, so a scrub that compares spellings sees nothing —
# and the reader decodes it in one step. The tests below walk the depths.


def _escaped(text: str, depth: int, *, upper: bool = False) -> str:
    """Return *text* percent-encoded *depth* times, every character escaped.

    The first layer escapes every character, including the ones nothing
    would normally escape; each further layer escapes the escapes. Depth 0
    is the text as it stands.
    """
    if depth <= 0:
        return text
    digits = "%{:02X}" if upper else "%{:02x}"
    spelled = "".join(digits.format(byte) for byte in text.encode())
    for _ in range(depth - 1):
        spelled = spelled.replace("%", "%25")
    return spelled


#: How deep the sweeps go: as written, the one and two layers the literal
#: scrub already knew, and on past the bound the decoder stops at — where
#: the only safe answer is to say nothing at all.
ENCODING_DEPTHS = tuple(range(12))


def _holds_token(text: str, token: str = HEX_TOKEN) -> bool:
    """Whether *text* gives up *token* under any amount of percent-decoding."""
    reading = str(text)
    for _ in range(64):
        if token in reading:
            return True
        decoded = urllib.parse.unquote(reading)
        if decoded == reading:
            return False
        reading = decoded
    raise AssertionError("the text was still decoding after 64 passes")


def _readable_text(error: BaseException, caplog=None) -> str:
    """Everything a caller holding *error*, or reading the log, can see."""
    parts = [str(error), repr(error)]
    parts.extend(str(arg) for arg in error.args)
    for attribute in ("target", "errorcode", "code"):
        parts.append(str(getattr(error, attribute, "")))
    if caplog is not None:
        parts.extend(record.getMessage() for record in caplog.records)
    return "\n".join(parts)


def _assert_nothing_chained(error: BaseException) -> None:
    """``raise ... from None`` hides the chain; this asserts there is none."""
    assert error.__cause__ is None
    assert error.__context__ is None


def _refused_api_call(client, location, *, status=302):
    """Drive one redirected web-service call and hand back the refusal."""
    transport = _HopTransport([_redirect(status, location)])
    with patch("worsaga.client._open_url", side_effect=transport):
        with pytest.raises(MoodleRedirectError) as exc_info:
            client.site_info()
    assert len(transport.urls) == 1
    return exc_info.value


def test_the_sweep_reaches_past_the_decoding_bound():
    """Guards the sweeps themselves against a bound raised past them."""
    from worsaga.redact import MAX_DECODE_PASSES

    assert max(ENCODING_DEPTHS) > MAX_DECODE_PASSES + 1


class TestAnEncodedTokenInTheDisplayName:
    """The name is decoded once for display; the token can be deeper.

    A name written ``%2561%2562…`` decodes once to ``%61%62…``, which
    matches no spelling of the token and is one more decode away from it.
    So the name is read at every depth, and one that holds the token at
    any of them — or is still changing when the reader gives up — is not
    reported at all.
    """

    @pytest.mark.parametrize("code", sorted(DOWNLOAD_ERROR_CODES))
    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_no_depth_of_encoding_reaches_a_download_failure(
        self, hex_token_client, caplog, code, depth,
    ):
        fileurl, script, kwargs = _token_named_failure(
            code, _escaped(HEX_TOKEN, depth),
        )
        forget_secrets()

        transport = _HopTransport(script)
        with caplog.at_level(logging.DEBUG):
            with patch("worsaga.client._open_url", side_effect=transport):
                with pytest.raises(DownloadError) as exc_info:
                    hex_token_client.download_file(fileurl, **kwargs)

        error = exc_info.value
        assert error.code == code
        assert not _holds_token(_readable_text(error, caplog))
        _assert_nothing_chained(error)

    def test_a_name_escaped_in_either_case_is_withheld(self, redirect_client):
        """``%6b`` and ``%6B`` are one byte, and both are read.

        Asked of a token with letters outside ``a``-``f`` in it. Every
        character of a hex-only one escapes to decimal digits alone, so
        its "two" spellings are a single string.
        """
        lower, upper = (
            _escaped(REDIRECT_TOKEN, 3, upper=flag) for flag in (False, True)
        )
        assert lower != upper                               # the premise
        for spelled in (lower, upper):
            fileurl, script, kwargs = _token_named_failure("not_found", spelled)
            forget_secrets()
            with patch(
                "worsaga.client._open_url", side_effect=_HopTransport(script),
            ):
                with pytest.raises(DownloadError) as exc_info:
                    redirect_client.download_file(fileurl, **kwargs)
            message = str(exc_info.value)
            assert not _holds_token(message, REDIRECT_TOKEN)
            assert "'(file)'" in message

    def test_a_token_escaped_unevenly_is_still_found(self, hex_token_client):
        """Half as written, half escaped three times: no one spelling."""
        half = len(HEX_TOKEN) // 2
        name = "notes-" + HEX_TOKEN[:half] + _escaped(HEX_TOKEN[half:], 3) + ".pdf"
        fileurl, script, kwargs = _token_named_failure("not_found", name)
        forget_secrets()
        with patch("worsaga.client._open_url", side_effect=_HopTransport(script)):
            with pytest.raises(DownloadError) as exc_info:
                hex_token_client.download_file(fileurl, **kwargs)
        message = str(exc_info.value)
        assert not _holds_token(message)
        assert "'(file)'" in message

    @pytest.mark.parametrize("written,shown", [
        ("100%25.pdf", "100%.pdf"),
        ("100%2525.pdf", "100%25.pdf"),
        ("lecture%20notes.pdf", "lecture notes.pdf"),
        ("50%25%20off%20%26%20more.pdf", "50% off & more.pdf"),
        ("q%26a%3Dweek%2B3.pdf", "q&a=week+3.pdf"),
        ("r%C3%A9sum%C3%A9.pdf", "r\u00e9sum\u00e9.pdf"),
        ("plain.pdf", "plain.pdf"),
    ])
    def test_an_ordinary_name_with_escapes_is_shown_decoded_once(
        self, hex_token_client, written, shown,
    ):
        """Guards the guard: a percent sign is not a credential.

        The name is still shown decoded exactly once, as it always was —
        reading deeper is for *finding* a token, never for display.
        """
        fileurl, script, kwargs = _token_named_failure("not_found", written)
        forget_secrets()
        with patch("worsaga.client._open_url", side_effect=_HopTransport(script)):
            with pytest.raises(DownloadError) as exc_info:
                hex_token_client.download_file(fileurl, **kwargs)
        message = str(exc_info.value)
        assert f"'{shown}'" in message, message
        assert REDACTED not in message
        assert "(file)" not in message

    def test_a_name_still_changing_at_the_bound_is_withheld(self):
        """Nothing was found — and nothing can be promised either."""
        from worsaga.client import _download_display_name

        harmless = "week 3 notes.pdf"
        deep = _escaped(harmless, max(ENCODING_DEPTHS))
        url = f"https://moodle.example.com/pluginfile.php/123/{deep}"
        assert _download_display_name(url) == "(file)"
        # The same name, a few layers down, is ordinary and is shown.
        shallow = _escaped(harmless, 3)
        url = f"https://moodle.example.com/pluginfile.php/123/{shallow}"
        assert _download_display_name(url) == _escaped(harmless, 2)


#: Where in a redirect target a credential can sit. ``{t}`` is the token in
#: whatever spelling the test is walking.
_TOKEN_PLACEMENTS = {
    "host label": "https://{t}.files.cdn-example.net/bucket/notes.pdf",
    "whole host": "https://{t}/bucket/notes.pdf",
    "user name": "https://{t}@files.cdn-example.net/bucket/notes.pdf",
    "password": "https://reader:{t}@files.cdn-example.net/bucket/notes.pdf",
    "port": "https://files.cdn-example.net:{t}/bucket/notes.pdf",
    "path, cleartext": "http://files.cdn-example.net/{t}/notes.pdf",
    "path, https": "https://files.cdn-example.net/{t}/notes.pdf",
    "query": "http://files.cdn-example.net/bucket/notes.pdf?sig={t}",
    "fragment": "http://files.cdn-example.net/bucket/notes.pdf#{t}",
    "own host, user name": (
        "https://{t}@moodle.example.com/pluginfile.php/1/notes.pdf"
    ),
}


class TestARefusedRedirectNamesItsOriginAndNothingElse:
    """What a refusal says about where the site tried to send the request.

    The scheme, host and port — and those only once the authority has
    been validated, because an authority that failed validation is one
    whose spelling cannot be trusted either. Never the path, the query or
    the fragment: a path is server-chosen text exactly as a query is, and
    a token escaped into one reads back in a single decode.
    """

    @pytest.mark.parametrize("placement", sorted(_TOKEN_PLACEMENTS))
    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_a_refused_download_never_reports_a_token_in_its_target(
        self, hex_token_client, caplog, placement, depth,
    ):
        location = _TOKEN_PLACEMENTS[placement].format(
            t=_escaped(HEX_TOKEN, depth),
        )
        forget_secrets()
        with caplog.at_level(logging.DEBUG):
            error = _refused_download(hex_token_client, location)
        text = _readable_text(error, caplog)
        assert not _holds_token(text), text
        assert "notes.pdf" not in text
        assert "bucket" not in text
        _assert_nothing_chained(error)

    @pytest.mark.parametrize("placement", sorted(_TOKEN_PLACEMENTS))
    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_a_refused_web_service_call_never_reports_one_either(
        self, hex_token_client, caplog, placement, depth,
    ):
        location = _TOKEN_PLACEMENTS[placement].format(
            t=_escaped(HEX_TOKEN, depth),
        )
        forget_secrets()
        with caplog.at_level(logging.DEBUG):
            error = _refused_api_call(hex_token_client, location)
        text = _readable_text(error, caplog)
        assert not _holds_token(text), text
        assert "notes.pdf" not in text
        assert "bucket" not in text
        _assert_nothing_chained(error)

    @pytest.mark.parametrize("location,origin", [
        ("http://files.cdn-example.net/bucket/objects/notes.pdf",
         "http://files.cdn-example.net"),
        ("http://files.cdn-example.net:8080/bucket/objects/notes.pdf?a=b#c",
         "http://files.cdn-example.net:8080"),
        ("https://[2001:db8::1]:8443/bucket/objects/notes.pdf",
         "https://[2001:db8::1]:8443"),
        ("https://10.0.0.1/bucket/objects/notes.pdf", "https://10.0.0.1"),
        ("HTTP://Files.CDN-Example.NET/bucket/objects/notes.pdf",
         "http://files.cdn-example.net"),
    ])
    def test_a_validated_target_is_reported_as_its_origin(
        self, redirect_client, caplog, location, origin,
    ):
        with caplog.at_level(logging.WARNING):
            error = _refused_download(redirect_client, location)
        assert error.code == "redirect"
        logged = "\n".join(record.getMessage() for record in caplog.records)
        for surface in (str(error), logged):
            assert f" to {origin}: " in surface, surface
            for piece in ("bucket", "objects", "notes.pdf", "a=b", "?", "#"):
                assert piece not in surface, (piece, surface)

    def test_the_target_attribute_is_the_origin_too(self, redirect_client):
        error = _refused_api_call(
            redirect_client,
            "https://login.example.net:8443/saml/start?SAMLRequest=abc#top",
        )
        assert error.target == "https://login.example.net:8443"
        assert " to https://login.example.net:8443: " in str(error)

    @pytest.mark.parametrize("location", [
        "https://files%2Ecdn-example%2Enet/bucket/notes.pdf",
        "https://reader:hunter2@files.cdn-example.net/bucket/notes.pdf",
        "https://files.cdn-example.net:99999/bucket/notes.pdf",
        "https://files.cdn-example.net:port/bucket/notes.pdf",
        "https://files.cdn-example.net/bucket/no tes.pdf",
        "gopher:files.cdn-example.net/bucket/notes.pdf",
    ])
    def test_a_target_that_failed_validation_is_not_named_at_all(
        self, redirect_client, caplog, location,
    ):
        """An authority that cannot be trusted is not one to repeat."""
        with caplog.at_level(logging.DEBUG):
            download = _refused_download(redirect_client, location)
            api = _refused_api_call(redirect_client, location)
        assert api.target == ""
        text = _readable_text(download, caplog) + _readable_text(api)
        for piece in ("cdn-example", "reader", "hunter2", "bucket", "notes",
                      "99999", "[::1", " to "):
            assert piece not in text, (piece, text)
        # Each is still a refusal somebody can act on.
        assert "did not follow the HTTP 302 answer" in str(download)
        assert "must not be redirected" in str(api)
        _assert_nothing_chained(download)
        _assert_nothing_chained(api)

    def test_a_host_that_would_be_transcoded_is_not_named(self, redirect_client):
        """Full-width digits fold to ASCII on the way to the resolver.

        So a host spelled with them is not the host that would be asked
        for, and no scrub that reads the spelling can vouch for it.
        """
        wide = "".join(chr(ord(c) + 0xFEE0) for c in HEX_TOKEN)
        assert wide.encode("idna").decode() == HEX_TOKEN     # the premise
        error = _refused_api_call(
            redirect_client, f"https://{wide}.cdn-example.net/x",
        )
        assert error.target == ""
        assert wide not in str(error)

    def test_a_token_as_a_plain_host_label_is_struck_from_the_origin(
        self, hex_token_client,
    ):
        forget_secrets()
        error = _refused_api_call(
            hex_token_client, f"https://{HEX_TOKEN}.cdn-example.net/x",
        )
        assert error.target == f"https://{REDACTED}.cdn-example.net"

    def test_the_hop_cap_refusal_names_the_origin_only(
        self, hex_token_client, caplog,
    ):
        """The one refusal a same-origin download can reach on its own."""
        forget_secrets()
        hidden = _escaped(HEX_TOKEN, 2)
        chain = [
            _redirect(
                302, f"https://moodle.example.com/pluginfile.php/{n}/{hidden}",
            )
            for n in range(MAX_REDIRECTS + 1)
        ]
        transport = _HopTransport(chain)
        with caplog.at_level(logging.DEBUG):
            with patch("worsaga.client._open_url", side_effect=transport):
                with pytest.raises(DownloadError) as exc_info:
                    hex_token_client.download_file(MOODLE_FILE)
        error = exc_info.value
        assert error.code == "redirect"
        assert " to https://moodle.example.com: " in str(error)
        assert not _holds_token(_readable_text(error, caplog))
        assert "pluginfile" not in str(error)

    def test_a_reconciliation_refusal_names_no_encoded_authority(
        self, hex_token_client, caplog,
    ):
        """The last refusal in the policy, with the validator out of the way.

        Reaching it means the authority rule in front of it was wrong
        about something — exactly when its verdict should not be what
        decides whether the authority gets printed.
        """
        forget_secrets()
        transport = _HopTransport([
            _redirect(302, "https://files%2Ecdn-example%2Enet/bucket/notes.pdf"),
        ])
        with caplog.at_level(logging.DEBUG):
            with patch("worsaga.client._unsafe_authority", return_value=None), \
                 patch("worsaga.client._open_url", side_effect=transport):
                with pytest.raises(DownloadError) as exc_info:
                    hex_token_client.download_file(MOODLE_FILE)
        error = exc_info.value
        assert "not the one that was checked" in str(error)
        text = _readable_text(error, caplog)
        for piece in ("cdn-example", "%2", "bucket", "notes", " to "):
            assert piece not in text, (piece, text)

    def test_a_reconciliation_refusal_names_no_plain_authority_either(
        self, hex_token_client, caplog, monkeypatch,
    ):
        """The same refusal, for a target every earlier rule was happy with.

        The encoded authority above is one the label refuses to print on
        its own account, so that test passes whether or not the refusal
        asks for a label. A plain host is the case that tells them apart.
        """
        monkeypatch.setattr(
            urllib.request, "Request", _request_that_misreads("files.cdn-example.net"),
        )
        with caplog.at_level(logging.DEBUG):
            error = _refused_download(
                hex_token_client,
                "https://files.cdn-example.net/bucket/notes.pdf",
            )
        assert error.code == "redirect"
        assert "not the one that was checked" in str(error)
        text = _readable_text(error, caplog)
        for piece in ("cdn-example", "elsewhere", "bucket", "notes", " to "):
            assert piece not in text, (piece, text)


def _request_that_misreads(authority: str):
    """A ``Request`` that takes *authority* for some other host.

    Stands in for a urllib that reads one spelling of an authority
    differently from ``urlsplit`` — the disagreement the reconciliation
    step exists for, and which no URL produces on demand today.
    """

    class _Misreading(urllib.request.Request):
        @property
        def host(self):
            return "elsewhere.example.net" if self._host == authority else self._host

        @host.setter
        def host(self, value):
            self._host = value

    return _Misreading


#: The characters a single Latin-1 header byte can deliver that fold into
#: plain ASCII on the way to the resolver. These, unlike the full-width
#: forms, arrive over a real socket: ``http.client`` decodes header bytes
#: as Latin-1.
_LATIN1_LOOKALIKES = {"a": "\u00aa", "1": "\u00b9", "2": "\u00b2", "3": "\u00b3"}


def _in_latin1_lookalikes(text: str) -> str:
    return "".join(_LATIN1_LOOKALIKES.get(char, char) for char in text)


def _in_full_width(text: str) -> str:
    return "".join(
        chr(ord(char) + 0xFEE0) if char.isalnum() else char for char in text
    )


def _with_a_soft_hyphen(text: str) -> str:
    half = len(text) // 2
    return text[:half] + "\u00ad" + text[half:]


class TestTheHostTheResolverWillUse:
    """A host is judged as the string the connection will be made to.

    The checks read a redirect target's host as it is written. The
    standard library does not connect to it as written: a host that is not
    ASCII is transcoded for the resolver, the TLS handshake and the
    ``Host`` header, and the operating system reads a number as an
    address in more spellings than one. Either way the string that was
    checked and the host that was asked for could differ.
    """

    @pytest.mark.parametrize(
        "respell",
        [_in_latin1_lookalikes, _in_full_width, _with_a_soft_hyphen],
    )
    def test_a_host_that_folds_into_the_token_is_never_requested(
        self, hex_token_client, caplog, respell,
    ):
        label = respell(HEX_TOKEN)
        assert label != HEX_TOKEN
        assert label.encode("idna").decode() == HEX_TOKEN   # the premise
        forget_secrets()
        with caplog.at_level(logging.DEBUG):
            error = _refused_download(
                hex_token_client, f"https://{label}.cdn-example.net/x",
            )
        assert error.code == "redirect"
        assert "not plain ASCII" in str(error)
        text = _readable_text(error, caplog)
        assert label not in text and " to " not in text
        _assert_nothing_chained(error)

    @pytest.mark.parametrize("address", ["127.0.0.1", "169.254.169.254", "10.0.0.1"])
    @pytest.mark.parametrize("respell", [_in_latin1_lookalikes, _in_full_width])
    def test_a_host_that_folds_into_a_private_address_is_never_requested(
        self, hex_token_client, respell, address,
    ):
        host = respell(address)
        assert host != address
        assert host.encode("idna").decode() == address      # the premise
        error = _refused_download(
            hex_token_client, f"https://{host}/latest/meta-data/",
        )
        assert error.code == "redirect"
        assert "not plain ASCII" in str(error)

    def test_a_site_configured_under_such_a_name_still_downloads(self):
        """Guards the guard: the configured host is not a new destination.

        Spelled exactly as it was configured, it is where every request
        already goes, so a relative redirect that stays on it is followed
        as it always was.
        """
        client = MoodleClient(config=MoodleConfig(
            url="https://caf\u00e9.example.com", token=HEX_TOKEN, userid=1,
        ))
        transport = _HopTransport([
            _redirect(302, "/pluginfile.php/1/moved.pdf"), _FakeResponse(b"ok"),
        ])
        with patch("worsaga.client._open_url", side_effect=transport):
            data = client.download_file(
                "https://caf\u00e9.example.com/pluginfile.php/1/a.pdf",
            )
        assert data == b"ok"
        assert transport.urls[1] == (
            "https://caf\u00e9.example.com/pluginfile.php/1/moved.pdf"
        )

    def test_another_host_under_such_a_name_is_still_refused(self):
        client = MoodleClient(config=MoodleConfig(
            url="https://caf\u00e9.example.com", token=HEX_TOKEN, userid=1,
        ))
        transport = _HopTransport([
            _redirect(302, "https://caf\u00e9.cdn-example.net/a.pdf"),
        ])
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(DownloadError) as exc_info:
                client.download_file(
                    "https://caf\u00e9.example.com/pluginfile.php/1/a.pdf",
                )
        assert "not plain ASCII" in str(exc_info.value)
        assert len(transport.urls) == 1

    @pytest.mark.parametrize("configured,location", [
        # The same name on another port is another origin, and on it the
        # address rules would be reading a spelling the resolver does not.
        ("https://caf\u00e9.example.com", "https://caf\u00e9.example.com:9443/x"),
        ("https://\u00b9\u00b27.0.0.\u00b9", "https://\u00b9\u00b27.0.0.\u00b9:8443/x"),
        ("https://caf\u00e9.example.com:8443", "https://caf\u00e9.example.com/x"),
        # A site configured in ASCII has no such name to be exempt under:
        # the Kelvin sign lower-cases to ``k``.
        ("https://moodle.example.uk", "https://moodle.example.u\u212a/pluginfile.php/1/a.pdf"),
        # And one that has is exempt under that spelling alone.
        ("https://caf\u00e9.kiosk.example.com",
         "https://caf\u00e9.\u212aiosk.example.com/pluginfile.php/1/a.pdf"),
        ("https://caf\u00e9.example.com", "https://caf\u00c9.example.com/x"),
        ("https://caf\u00e9.example.com", "https://cafe\u0301.example.com/x"),
    ], ids=[
        "another port", "another port, digits that fold", "the default port",
        "kelvin on an ASCII site", "kelvin beside the real name",
        "capital of a non-ASCII letter", "composed differently",
    ])
    def test_the_exemption_is_the_configured_authority_and_nothing_wider(
        self, configured, location,
    ):
        client = MoodleClient(config=MoodleConfig(
            url=configured, token=HEX_TOKEN, userid=1,
        ))
        transport = _HopTransport([_redirect(302, location)])
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(DownloadError) as exc_info:
                client.download_file(f"{configured}/pluginfile.php/1/a.pdf")
        assert exc_info.value.code == "redirect"
        assert "not plain ASCII" in str(exc_info.value)
        assert len(transport.urls) == 1

    @pytest.mark.parametrize("configured,location", [
        ("https://caf\u00e9.example.com", "https://caf\u00e9.example.com:443/moved.pdf"),
        ("https://caf\u00e9.example.com", "https://CAF\u00e9.Example.COM/moved.pdf"),
        ("https://caf\u00e9.example.com:8443", "https://caf\u00e9.example.com:8443/moved.pdf"),
    ], ids=["default port spelled out", "ASCII letters in capitals", "its own port"])
    def test_the_configured_authority_is_followed_however_it_is_cased(
        self, configured, location,
    ):
        """Guards the guard."""
        client = MoodleClient(config=MoodleConfig(
            url=configured, token=HEX_TOKEN, userid=1,
        ))
        transport = _HopTransport([_redirect(302, location), _FakeResponse(b"ok")])
        with patch("worsaga.client._open_url", side_effect=transport):
            data = client.download_file(f"{configured}/pluginfile.php/1/a.pdf")
        assert data == b"ok" and transport.urls[1] == location

    @pytest.mark.parametrize("host", [
        "2130706433", "017700000001", "0x7f000001",
        "127.1", "192.0.513", "0x7f.1", "0177.0.0.1", "1.1.1.0x1",
        "192.0.2.1.", "0x7f.0.0.1.",
    ])
    def test_a_number_the_resolver_reads_as_an_address_is_never_requested(
        self, hex_token_client, host,
    ):
        error = _refused_download(
            hex_token_client, f"https://{host}/latest/meta-data/",
        )
        assert error.code == "redirect"
        assert "not a name or a plain IP address" in str(error)

    @pytest.mark.parametrize("host", [
        "files.cdn-example.net", "files.cdn-example.net.",
        "s3.eu-west-1.cdn-example.net", "cdn7.example.net",
        "192.0.2.1.example.net", "0x7f.example.net", "93.184.216.34",
    ])
    def test_an_ordinary_name_or_public_address_is_still_followed(
        self, hex_token_client, host,
    ):
        """Guards the guard."""
        target = f"https://{host}/bucket/file.txt?{PRESIGNED_QUERY}"
        transport = _HopTransport([_redirect(302, target), _FakeResponse(b"ok")])
        with patch("worsaga.client._open_url", side_effect=transport):
            assert hex_token_client.download_file(MOODLE_FILE) == b"ok"
        assert transport.urls[1] == target

    @pytest.mark.parametrize(
        "respell",
        [str.upper, str.capitalize, lambda text: text[:16] + text[16:].upper()],
        ids=["upper", "first-letter", "second-half"],
    )
    def test_the_token_as_a_host_label_in_any_letter_case(
        self, hex_token_client, respell,
    ):
        """A host name means the same thing in capitals; so does the token."""
        label = respell(HEX_TOKEN)
        assert label != HEX_TOKEN and label.lower() == HEX_TOKEN
        forget_secrets()
        error = _refused_download(
            hex_token_client, f"https://{label}.cdn-example.net/file.pdf",
        )
        assert error.code == "redirect"
        assert "echo an authentication credential" in str(error)
        assert not _holds_token(str(error).lower())

    @pytest.mark.parametrize("target, selector", [
        ("https://files.cdn-example.net/f;?X-Amz-Signature=abc",
         "/f;?X-Amz-Signature=abc"),
        ("https://files.cdn-example.net/f?", "/f?"),
        ("https://files.cdn-example.net/a/./b/../c;v=1?X-Amz-Signature=abc",
         "/a/./b/../c;v=1?X-Amz-Signature=abc"),
        ("https://moodle.example.com/pluginfile.php/1/f;?forcedownload=1",
         "/pluginfile.php/1/f;?forcedownload=1"),
        ("HTTPS://files.cdn-example.net/f;?X-Amz-Signature=abc",
         "/f;?X-Amz-Signature=abc"),
    ])
    def test_an_absolute_target_is_requested_exactly_as_written(
        self, hex_token_client, target, selector,
    ):
        """Byte for byte on the wire, not only in the URL that was recorded.

        Joining an absolute target to the current URL re-assembles it from
        its parsed parts, and an empty ``;`` or ``?`` does not survive
        that — which matters when a signature was computed over it.
        """
        sent: list[urllib.request.Request] = []

        def _open(req, timeout=30):
            sent.append(req)
            if len(sent) == 1:
                raise _redirect(302, target)
            return _FakeResponse(b"ok")

        with patch("worsaga.client._open_url", side_effect=_open):
            assert hex_token_client.download_file(MOODLE_FILE) == b"ok"
        assert sent[1].full_url == target
        assert sent[1].selector == selector

    def test_a_relative_target_is_still_joined(self, hex_token_client):
        sent: list[urllib.request.Request] = []

        def _open(req, timeout=30):
            sent.append(req)
            if len(sent) == 1:
                raise _redirect(302, "../124/moved.txt?forcedownload=1")
            return _FakeResponse(b"ok")

        with patch("worsaga.client._open_url", side_effect=_open):
            assert hex_token_client.download_file(MOODLE_FILE) == b"ok"
        assert sent[1].full_url == (
            "https://moodle.example.com/pluginfile.php/124/moved.txt"
            "?forcedownload=1"
        )


class TestTheFirstRequestIsHeldToTheSameRules:
    """The request that carries the token, judged like every hop after it.

    The origin check compares the *parsed* host of a file URL, and the
    request is built from the authority as written. Anything the parser
    sets aside on the way to the host — user-info, most of all — was
    therefore approved without being looked at and then sent.
    """

    @pytest.mark.parametrize("authority", [
        HEX_TOKEN + "@moodle.example.com",
        "reader:hunter2-hunter2@moodle.example.com",
        "@moodle.example.com",
        "moodle.example.com:443@moodle.example.com",
    ])
    def test_user_info_ahead_of_the_right_host_is_refused_unsent(
        self, hex_token_client, authority,
    ):
        forget_secrets()
        with patch(
            "worsaga.client._open_url",
            side_effect=AssertionError("the request was sent"),
        ):
            with pytest.raises(DownloadError) as exc_info:
                hex_token_client.download_file(
                    f"https://{authority}/pluginfile.php/1/a.pdf",
                )
        error = exc_info.value
        assert error.code == "invalid_url"
        assert "user-info" in str(error)
        text = _readable_text(error)
        assert not _holds_token(text) and "hunter2" not in text
        _assert_nothing_chained(error)

    def test_a_request_that_would_use_another_authority_is_never_sent(
        self, hex_token_client, monkeypatch,
    ):
        monkeypatch.setattr(
            urllib.request, "Request", _request_that_misreads("moodle.example.com"),
        )
        with patch(
            "worsaga.client._open_url",
            side_effect=AssertionError("the request was sent"),
        ):
            with pytest.raises(DownloadError) as exc_info:
                hex_token_client.download_file(MOODLE_FILE)
        error = exc_info.value
        assert error.code == "invalid_url"
        assert "not the one that was checked" in str(error)
        assert not _holds_token(_readable_text(error))
        _assert_nothing_chained(error)

    @pytest.mark.parametrize("fileurl", [
        MOODLE_FILE,
        "https://moodle.example.com:443/pluginfile.php/123/file.txt",
        "https://MOODLE.example.com/pluginfile.php/123/file.txt?forcedownload=1",
        "/pluginfile.php/123/file.txt",
        "pluginfile.php/123/lecture%20notes.pdf",
    ])
    def test_an_ordinary_file_url_is_requested_as_before(
        self, hex_token_client, fileurl,
    ):
        """Guards the guard."""
        transport = _HopTransport([_FakeResponse(b"ok")])
        with patch("worsaga.client._open_url", side_effect=transport):
            assert hex_token_client.download_file(fileurl) == b"ok"
        sent = urllib.parse.urlsplit(transport.urls[0])
        assert sent.hostname == "moodle.example.com"
        assert ("token", HEX_TOKEN) in urllib.parse.parse_qsl(sent.query)


    @pytest.mark.parametrize("fileurl,query", [
        ("https://moodle.example.com/pluginfile.php?file=/folder/Week 1.pdf",
         [("file", "/folder/Week 1.pdf")]),
        ("https://moodle.example.com/pluginfile.php/1/a.pdf?name=lecture 1&v=2",
         [("name", "lecture 1"), ("v", "2")]),
        ("https://moodle.example.com/pluginfile.php/1/a.pdf#page 2", []),
        ("https://moodle.example.com/pluginfile.php/1/a.pdf?v=2#the last part",
         [("v", "2")]),
        ("/pluginfile.php?file=/folder/Week 1.pdf",
         [("file", "/folder/Week 1.pdf")]),
    ], ids=[
        "in a query value", "in one of two", "in the fragment",
        "in the fragment after a query", "relative",
    ])
    def test_a_space_that_is_never_sent_as_one_does_not_stop_the_download(
        self, hex_token_client, fileurl, query,
    ):
        """The query is encoded again before it is sent, as it always was,
        and the fragment is not sent. Only what goes out as written is
        read as written.
        """
        transport = _HopTransport([_FakeResponse(b"ok")])
        with patch("worsaga.client._open_url", side_effect=transport):
            assert hex_token_client.download_file(fileurl) == b"ok"
        (requested,) = transport.urls
        assert " " not in requested and "#" not in requested
        sent = urllib.parse.urlsplit(requested)
        assert sent.hostname == "moodle.example.com"
        assert urllib.parse.parse_qsl(sent.query) == [*query, ("token", HEX_TOKEN)]

    @pytest.mark.parametrize("fileurl", [
        "https://moodle.example.com/pluginfile.php/1/Week 1.pdf",
        "https://moodle.example.com/pluginfile.php/1/Week 1.pdf?v=2",
        "https://moodle.example.com/pluginfile.php/1/a.pdf;v 2?x=1",
        "https://moodle.exa mple.com/pluginfile.php/1/a.pdf",
        "https://moodle.example.com\t/pluginfile.php/1/a.pdf",
        "https://moodle.example.com/pluginfile.php/1/a\x7fb.pdf?file=ok",
    ], ids=[
        "space in the path", "and a query", "in a path parameter",
        "in the host", "tab in the host", "control character in the path",
    ])
    def test_what_goes_out_as_written_is_still_read_as_written(
        self, hex_token_client, fileurl,
    ):
        with patch(
            "worsaga.client._open_url",
            side_effect=AssertionError("the request was sent"),
        ):
            with pytest.raises(DownloadError) as exc_info:
                hex_token_client.download_file(fileurl)
        assert exc_info.value.code == "invalid_url"
        _assert_nothing_chained(exc_info.value)


class TestTheRedirectDecisionReadsEveryDepth:
    """The policy has to see what the report must not print.

    Refusing to *name* an encoded token is half of it. A cross-host target
    that carries one is refused outright, and that judgement used to stop
    two decodes down — one layer short of a token whose every character
    was escaped and then escaped twice more.
    """

    @pytest.mark.parametrize("depth", [d for d in ENCODING_DEPTHS if d])
    def test_the_letter_case_of_the_escapes_makes_no_difference(
        self, redirect_client, depth,
    ):
        lower, upper = (
            _escaped(REDIRECT_TOKEN, depth, upper=flag)
            for flag in (False, True)
        )
        assert lower != upper                               # the premise
        for spelled in (lower, upper):
            error = _refused_download(
                redirect_client,
                f"https://files.cdn-example.net/bucket/file.txt?auth={spelled}",
            )
            assert error.code == "redirect"
            assert not _holds_token(str(error), REDIRECT_TOKEN)

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_a_cross_host_target_echoing_the_token_is_never_requested(
        self, hex_token_client, depth,
    ):
        spelled = _escaped(HEX_TOKEN, depth)
        for location in (
            f"https://files.cdn-example.net/bucket/file.txt?auth={spelled}",
            f"https://files.cdn-example.net/bucket/{spelled}/file.txt",
            f"https://files.cdn-example.net/bucket/file.txt#{spelled}",
        ):
            # ``_refused_download`` asserts the destination was not fetched.
            error = _refused_download(hex_token_client, location)
            assert error.code == "redirect"
            assert not _holds_token(str(error))

    @pytest.mark.parametrize("upper", [False, True])
    @pytest.mark.parametrize("name", ["token", "wstoken"])
    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_an_escaped_credential_parameter_name_is_refused_at_any_depth(
        self, hex_token_client, name, depth, upper,
    ):
        if depth:
            # The premise of sweeping both cases: the name has letters
            # whose escapes are written differently in each.
            assert _escaped(name, depth) != _escaped(name, depth, upper=True)
        location = (
            "https://files.cdn-example.net/bucket/file.txt"
            f"?{_escaped(name, depth, upper=upper)}=somebody-elses"
        )
        assert _refused_download(hex_token_client, location).code == "redirect"

    @pytest.mark.parametrize("query", [
        # An escaped ``#`` in one value, ahead of an escaped name. Decoded
        # as a whole, the first becomes a fragment and hides the second.
        "x=%23&%2574oken=somebody-elses",
        "x=%2523&%252574oken=somebody-elses",
        "x=1%23y&a=2&ws%2574oken=somebody-elses",
        # A name the far end trims back into the one it was hiding.
        "a=1&+token=somebody-elses",
        "a=1&%20wstoken%20=somebody-elses",
    ])
    def test_a_credential_parameter_no_whole_url_decoding_finds(
        self, hex_token_client, query,
    ):
        error = _refused_download(
            hex_token_client,
            f"https://files.cdn-example.net/bucket/file.txt?{query}",
        )
        assert error.code == "redirect"
        assert "echo an authentication credential" in str(error)

    @pytest.mark.parametrize("query", [
        "%74oken%3Dsomebody-elses",
        "a=1&%2574oken%253Dsomebody-elses",
        "a%26token=somebody-elses",
    ])
    def test_a_name_that_decodes_to_more_than_a_name_is_read_in_pieces(
        self, hex_token_client, query,
    ):
        """Guards the change: these were refused before, and still are."""
        error = _refused_download(
            hex_token_client,
            f"https://files.cdn-example.net/bucket/file.txt?{query}",
        )
        assert "echo an authentication credential" in str(error)

    @pytest.mark.parametrize("extra", [
        # A download name, signed along with everything else, that
        # happens to contain ``&token=`` three escapes down.
        "&response-content-disposition=attachment%3B%20filename%3D"
        "%22week%252526token%25253Dnotes.pdf%22",
        # A return address carrying a parameter of that name for the
        # *other* site to read.
        "&next=" + urllib.parse.quote(
            "https://files.cdn-example.net/a?b=" + urllib.parse.quote(
                "https://files.cdn-example.net/c?token=theirs", safe="",
            ),
            safe="",
        ),
    ])
    def test_a_parameter_name_inside_a_signed_value_is_not_a_parameter(
        self, hex_token_client, extra,
    ):
        """A real object store was refused for what one of its values said."""
        presigned = (
            f"https://files.cdn-example.net/bucket/123/file.txt?{PRESIGNED_QUERY}"
            f"{extra}"
        )
        transport = _HopTransport([_redirect(302, presigned), _FakeResponse(b"pdf")])
        with patch("worsaga.client._open_url", side_effect=transport):
            assert hex_token_client.download_file(MOODLE_FILE) == b"pdf"
        assert transport.urls[1] == presigned

    @pytest.mark.parametrize("spelled", [
        "alpha+beta%20gamma+delta",
        "alpha%2Bbeta%2520gamma%2Bdelta",
    ])
    def test_a_token_with_a_space_in_it_is_found_behind_a_plus(self, spelled):
        """No Moodle issues one; the client takes whatever it is given."""
        client = MoodleClient(config=MoodleConfig(
            url="https://moodle.example.com",
            token="alpha beta gamma delta",
            userid=1,
        ))
        error = _refused_download(
            client, f"https://files.cdn-example.net/bucket/file.txt?k={spelled}",
        )
        assert "echo an authentication credential" in str(error)

    def test_a_target_still_changing_at_the_bound_is_refused_as_unreadable(
        self, hex_token_client,
    ):
        """No token in sight — and no way left to be sure of that."""
        deep = _escaped("an ordinary value", max(ENCODING_DEPTHS))
        error = _refused_download(
            hex_token_client,
            f"https://files.cdn-example.net/bucket/file.txt?note={deep}",
        )
        assert error.code == "redirect"
        assert "too deeply" in str(error)

    @pytest.mark.parametrize("query", [
        PRESIGNED_QUERY,
        # A download name inside the signed query, itself holding an
        # escaped percent sign: three honest layers.
        PRESIGNED_QUERY + "&response-content-disposition="
        "attachment%3B%20filename%3D%22100%252525%20notes.pdf%22",
        # A signed URL carrying another URL, which carries a third.
        PRESIGNED_QUERY + "&next=" + urllib.parse.quote(
            "https://files.cdn-example.net/a?b=" + urllib.parse.quote(
                "https://files.cdn-example.net/c?d=e%20f", safe="",
            ),
            safe="",
        ),
    ])
    def test_a_presigned_target_with_honest_nesting_is_followed_verbatim(
        self, hex_token_client, query,
    ):
        """Guards the guard: reading deeper must not cost a real CDN."""
        presigned = f"https://files.cdn-example.net/bucket/123/file.txt?{query}"
        transport = _HopTransport([_redirect(302, presigned), _FakeResponse(b"pdf")])
        with patch("worsaga.client._open_url", side_effect=transport):
            assert hex_token_client.download_file(MOODLE_FILE) == b"pdf"
        assert transport.urls[1] == presigned
        assert transport.header_names(1) == ["user-agent"]


def _through_urllibs_own_handlers(status: int, location: str):
    """An ``_open_url`` that hands a 3xx to the opener's real error chain.

    ``_HopTransport`` raises the finished ``HTTPError`` itself, which
    skips the step these tests are about: what urllib's redirect handler
    does with a ``Location`` *before* this module's policy is asked. This
    runs that step for real, with a synthetic response and no socket.
    """
    import worsaga.client as client_module

    def _open(req, timeout=30):
        headers = email.message.Message()
        headers["Location"] = location
        return client_module._NO_REDIRECT_OPENER.error(
            "http", req, io.BytesIO(b""), status, "Found", headers,
        )

    return _open


#: ``Location`` values urllib's stock redirect handler chokes on, each
#: quoting something on its way out. The second needs a character no
#: Latin-1 header can carry, so it is the least reachable of the three —
#: and the one whose message quotes the user-info.
_LOCATIONS_URLLIB_REJECTS = {
    "unclosed-ipv6": f"http://[::1/x?sig={HEX_TOKEN}&{PRESIGNED_QUERY}",
    "netloc-folds-to-a-delimiter": (
        f"https://reader:{HEX_TOKEN}@files\u2100cdn-example.net/x"
    ),
    "scheme-not-http": (
        f"gopher://reader:{HEX_TOKEN}@files.cdn-example.net/x?{PRESIGNED_QUERY}"
    ),
}


class TestUrllibNeverParsesALocationFirst:
    """Every 3xx reaches the policy as headers, not as a parsed URL.

    Declining to *build* the follow-up request is not enough to keep
    urllib out of it: its redirect handler parses ``Location`` before it
    asks whether to follow, and a target it cannot parse leaves as a bare
    ``ValueError`` — quoting the authority, user-info and all, in one
    spelling — that no caller of this client was written to expect.
    """

    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    @pytest.mark.parametrize("shape", sorted(_LOCATIONS_URLLIB_REJECTS))
    def test_the_opener_delivers_the_3xx_untouched(self, status, shape):
        import worsaga.client as client_module

        location = _LOCATIONS_URLLIB_REJECTS[shape]
        headers = email.message.Message()
        headers["Location"] = location
        req = urllib.request.Request(MOODLE_FILE)
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            client_module._NO_REDIRECT_OPENER.error(
                "http", req, io.BytesIO(b""), status, "Found", headers,
            )
        error = exc_info.value
        assert error.code == status
        assert error.headers["Location"] == location
        # Built by urllib's default handler around the *request*, and
        # saying nothing about where the reply pointed.
        assert error.url == MOODLE_FILE
        assert HEX_TOKEN not in str(error)

    def test_every_redirect_entry_point_urllib_defines_is_overridden(self):
        """Guards against a status a future urllib learns to follow."""
        import worsaga.client as client_module

        stock = urllib.request.HTTPRedirectHandler
        entry_points = sorted(
            name for name in dir(stock) if name.startswith("http_error_3")
        )
        assert "http_error_302" in entry_points
        for name in entry_points:
            ours = getattr(client_module._NoRedirectHandler, name)
            assert ours is not getattr(stock, name), name

    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    @pytest.mark.parametrize("shape", sorted(_LOCATIONS_URLLIB_REJECTS))
    def test_a_download_meets_the_policy_not_the_parser(
        self, hex_token_client, caplog, status, shape,
    ):
        forget_secrets()
        location = _LOCATIONS_URLLIB_REJECTS[shape]
        with caplog.at_level(logging.DEBUG):
            with patch(
                "worsaga.client._open_url",
                side_effect=_through_urllibs_own_handlers(status, location),
            ):
                with pytest.raises(DownloadError) as exc_info:
                    hex_token_client.download_file(MOODLE_FILE)
        error = exc_info.value
        assert error.code in {"redirect", "network"}
        text = _readable_text(error, caplog)
        assert not _holds_token(text), text
        for piece in ("reader", "X-Amz", "9f8e7d6c5b4a39281706", "[::1"):
            assert piece not in text, (piece, text)
        _assert_nothing_chained(error)

    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    @pytest.mark.parametrize("shape", sorted(_LOCATIONS_URLLIB_REJECTS))
    def test_a_web_service_call_meets_the_policy_not_the_parser(
        self, hex_token_client, caplog, status, shape,
    ):
        forget_secrets()
        location = _LOCATIONS_URLLIB_REJECTS[shape]
        with caplog.at_level(logging.DEBUG):
            with patch(
                "worsaga.client._open_url",
                side_effect=_through_urllibs_own_handlers(status, location),
            ):
                with pytest.raises(MoodleRedirectError) as exc_info:
                    hex_token_client.site_info()
        error = exc_info.value
        assert error.status == status
        text = _readable_text(error, caplog)
        assert not _holds_token(text), text
        for piece in ("reader", "X-Amz", "9f8e7d6c5b4a39281706", "[::1"):
            assert piece not in text, (piece, text)
        _assert_nothing_chained(error)

    def test_an_ordinary_redirect_still_works_through_the_real_handlers(
        self, hex_token_client,
    ):
        """Guards the guard, on the same seam the refusals were driven on."""
        presigned = f"https://files.cdn-example.net/bucket/f.txt?{PRESIGNED_QUERY}"
        first = _through_urllibs_own_handlers(302, presigned)
        calls: list[str] = []

        def _open(req, timeout=30):
            calls.append(req.full_url)
            if len(calls) == 1:
                return first(req, timeout)
            return _FakeResponse(b"cdn bytes")

        with patch("worsaga.client._open_url", side_effect=_open):
            assert hex_token_client.download_file(MOODLE_FILE) == b"cdn bytes"
        assert calls[1] == presigned

    def test_a_location_that_is_not_a_url_names_nothing_and_chains_nothing(
        self, redirect_client, caplog,
    ):
        """The parser's complaint about it stays behind, on both paths.

        The refusal used to be raised from inside the handler that caught
        the parser's ``ValueError``, which left that exception — and
        whatever it quoted — one attribute away on ``__context__``.
        """
        location = "http://reader:hunter2@[::1/bucket/notes.pdf"
        with pytest.raises(ValueError):
            urllib.parse.urljoin(MOODLE_FILE, location)     # the premise
        with caplog.at_level(logging.DEBUG):
            download = _refused_download(redirect_client, location)
            api = _refused_api_call(redirect_client, location)
        assert download.code == "network"
        assert api.target == ""
        text = _readable_text(download, caplog) + _readable_text(api)
        for piece in ("reader", "hunter2", "[::1", "bucket", " to "):
            assert piece not in text, (piece, text)
        assert "not a usable URL" in str(download)
        assert "not a usable URL" in str(api)
        _assert_nothing_chained(download)
        _assert_nothing_chained(api)


class TestAParserComplaintNeverLeavesTheClient:
    """The second half: whatever still raises ``ValueError``, it stays in.

    urllib and ``http.client`` raise it for things other than a redirect —
    a host that will not encode, a URL a later release parses differently
    — and the text is theirs, built around a URL this module promises not
    to repeat. Neither request path had an arm for it.
    """

    COMPLAINT = (
        "netloc 'reader:{token}@files.cdn-example.net' contains invalid "
        "characters under NFKC normalization"
    )

    def test_on_the_download_path(self, hex_token_client):
        forget_secrets()
        boom = ValueError(self.COMPLAINT.format(token=HEX_TOKEN))
        with patch("worsaga.client._open_url", side_effect=boom):
            with pytest.raises(DownloadError) as exc_info:
                hex_token_client.download_file(MOODLE_FILE)
        error = exc_info.value
        assert error.code == "network"
        assert not _holds_token(_readable_text(error))
        assert "reader" not in str(error)
        assert "file.txt" in str(error)
        _assert_nothing_chained(error)

    def test_on_the_web_service_path(self, hex_token_client):
        forget_secrets()
        boom = ValueError(self.COMPLAINT.format(token=HEX_TOKEN))
        with patch("worsaga.client._open_url", side_effect=boom):
            with pytest.raises(MoodleResponseError) as exc_info:
                hex_token_client.site_info()
        error = exc_info.value
        assert not _holds_token(_readable_text(error))
        assert "reader" not in str(error)
        assert "core_webservice_get_site_info" in str(error)
        _assert_nothing_chained(error)

    def test_a_host_that_will_not_encode_is_one_of_them(self, hex_token_client):
        """The real thing, not a stand-in: an over-long DNS label."""
        with pytest.raises(UnicodeError) as premise:
            ("a" * 70 + ".example").encode("idna")
        assert isinstance(premise.value, ValueError)
        with patch("worsaga.client._open_url", side_effect=premise.value):
            with pytest.raises(DownloadError) as exc_info:
                hex_token_client.download_file(MOODLE_FILE)
        assert exc_info.value.code == "network"
        assert "a" * 70 not in str(exc_info.value)
        _assert_nothing_chained(exc_info.value)

    def test_a_header_that_is_not_the_number_it_claims_is_another(
        self, hex_token_client,
    ):
        """No URL involved at all, and it used to end the download raw.

        A superscript two is a "digit" to ``str.isdigit`` and not a
        number to ``int`` — and it is one byte of Latin-1, so a server
        can put it in ``Content-Length``. It is no length the download
        goes by, for the size limit as for completeness, so nothing
        tries to read it as one; the bounded read judges the body.
        """
        response = _FakeResponse(b"data", headers={"Content-Length": "\u00b2"})
        with patch("worsaga.client._open_url", return_value=response):
            data = hex_token_client.download_file(MOODLE_FILE)
        assert data == b"data"

    def test_an_unparsable_file_url_has_a_name_and_a_category(
        self, hex_token_client,
    ):
        """The parser's own complaint quotes the authority; none of it shows."""
        forget_secrets()
        bad = f"https://reader:{HEX_TOKEN}@moodle\u2100example.com/pluginfile.php/1/f"
        with pytest.raises(ValueError, match="NFKC"):
            urllib.parse.urlparse(bad)        # the premise
        with pytest.raises(DownloadError) as exc_info:
            hex_token_client.download_file(bad)
        error = exc_info.value
        assert error.code == "invalid_url"
        assert not _holds_token(_readable_text(error))
        assert "reader" not in str(error)
        _assert_nothing_chained(error)

    def test_a_reply_that_is_not_json_leaves_no_body_on_the_chain(
        self, hex_token_client,
    ):
        """``from None`` hid the parser's exception; it still held the body.

        ``json.JSONDecodeError`` keeps the whole document it was given in
        ``doc``, and a reply that is not JSON is exactly the reply that
        can be anything — a proxy page quoting the request it refused.
        """
        forget_secrets()
        body = f"<html>refused: wstoken={HEX_TOKEN}</html>".encode()
        response = _FakeResponse(
            body, headers={"Content-Type": "application/json"},
        )
        with patch("worsaga.client._open_url", return_value=response):
            with pytest.raises(MoodleResponseError) as exc_info:
                hex_token_client.site_info()
        error = exc_info.value
        assert "not valid JSON" in str(error)
        assert not _holds_token(_readable_text(error))
        _assert_nothing_chained(error)


class TestAReplyThatIsNotHttpNeverLeavesAsItsOwnText:
    """``http.client`` raises with the server's own words in the message.

    ``BadStatusLine`` *is* the line the server sent and ``UnknownProtocol``
    the version it claimed. The download path already caught the family;
    a web-service call let it out raw — past every caller, none of which
    handles it, so the command ended in a traceback quoting the line.
    """

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    @pytest.mark.parametrize("build", [
        lambda text: http.client.BadStatusLine(f"HTTP/1.1 200 {text}"),
        lambda text: http.client.UnknownProtocol(f"HTTP/{text}"),
        lambda text: http.client.LineTooLong(f"header line {text}"),
        lambda text: http.client.IncompleteRead(text.encode(), 10),
    ], ids=["BadStatusLine", "UnknownProtocol", "LineTooLong", "IncompleteRead"])
    def test_a_web_service_call(self, hex_token_client, build, depth):
        forget_secrets()
        boom = build(_escaped(HEX_TOKEN, depth))
        assert not isinstance(boom, (OSError, ValueError))      # the premise
        with patch("worsaga.client._open_url", side_effect=boom):
            with pytest.raises(MoodleResponseError) as exc_info:
                hex_token_client.site_info()
        error = exc_info.value
        assert not _holds_token(_readable_text(error))
        assert "core_webservice_get_site_info" in str(error)
        assert "not usable HTTP" in str(error)
        _assert_nothing_chained(error)

    def test_a_hung_up_connection_is_still_a_connection_failure(
        self, hex_token_client,
    ):
        """Guards the guard: one member of the family is also an ``OSError``.

        Its text is fixed, and the sync history, the connection check and
        the CLI all classify it as the network failure it is. Catching it
        with the rest would have re-filed it as a bad reply.
        """
        boom = http.client.RemoteDisconnected(
            "Remote end closed connection without response",
        )
        with patch("worsaga.client._open_url", side_effect=boom):
            with pytest.raises(ConnectionResetError) as exc_info:
                hex_token_client.site_info()
        assert exc_info.value is boom


class TestServerChosenTextIsReadAtEveryDepth:
    """The other strings a server chooses and a message repeats.

    The declared content type, Moodle's own ``errorcode`` and ``message``,
    the transport's ``reason`` and an HTTP error's reason phrase all reach
    an exception message, and were scrubbed for the token's literal
    spellings only — or, the last of them, not at all.
    """

    @pytest.mark.parametrize("status", [400, 404, 500, 502])
    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_an_http_error_keeps_nothing_of_the_response(
        self, hex_token_client, depth, status,
    ):
        """The type and the code callers classify on, and nothing else.

        A web-service call does not convert an HTTP failure: callers
        branch on ``urllib.error.HTTPError`` and its ``code``. But the
        object urllib raises *is* the response. Scrubbing its message
        cleaned what it prints and left the server's own reason phrase,
        its headers, its body and the request URL hanging off it — for
        any caller that keeps the exception, or chains it.
        """
        forget_secrets()
        spelled = _escaped(HEX_TOKEN, depth)
        headers = email.message.Message()
        headers["X-Request-Echo"] = f"/server.php?wstoken={spelled}"
        headers["Location"] = f"https://files.cdn-example.net/x?{PRESIGNED_QUERY}"
        body = io.BytesIO(f"refused for {spelled}".encode())
        boom = urllib.error.HTTPError(
            f"{MOODLE_FILE}?token={spelled}", status, f"Refused {spelled}",
            headers, body,
        )
        with patch("worsaga.client._open_url", side_effect=boom):
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                hex_token_client.site_info()
        error = exc_info.value
        assert error is not boom
        assert type(error) is urllib.error.HTTPError
        assert error.code == status
        assert body.closed
        surfaces = [
            str(error), repr(error), str(error.reason), str(error.msg),
            str(error.url), str(error.filename), str(error.geturl()),
            str(error.headers), str(error.hdrs), repr(error.headers.items()),
            error.read().decode(), repr(error.fp), repr(vars(error)),
        ]
        for surface in surfaces:
            assert not _holds_token(surface), surface
            assert "X-Amz" not in surface, surface
        if depth == 0:
            assert str(error) == f"HTTP Error {status}: Refused {REDACTED}"
        _assert_nothing_chained(error)

    def test_the_connection_check_chains_nothing_of_the_response(
        self, hex_token_client,
    ):
        """The one caller that deliberately chains what it caught."""
        from worsaga.doctor import ConnectionCheckError, fetch_site_info

        forget_secrets()
        headers = email.message.Message()
        headers["X-Request-Echo"] = f"wstoken={HEX_TOKEN}"
        boom = urllib.error.HTTPError(
            MOODLE_FILE, 403, f"Forbidden {_escaped(HEX_TOKEN, 2)}",
            headers, io.BytesIO(HEX_TOKEN.encode()),
        )
        with patch("worsaga.client._open_url", side_effect=boom):
            with pytest.raises(ConnectionCheckError) as exc_info:
                fetch_site_info(hex_token_client)
        cause = exc_info.value.__cause__
        assert isinstance(cause, urllib.error.HTTPError) and cause is not boom
        assert cause.code == 403
        assert cause.read() == b"" and not cause.headers.items()
        assert not _holds_token(_readable_text(cause) + str(cause.reason))
        _assert_nothing_chained(cause)

    def test_a_rate_limit_still_reads_its_own_headers(
        self, hex_token_client, caplog,
    ):
        """Guards the guard: ``Retry-After`` is read before the swap.

        Judged by the wait it asked for. The status alone is the same
        whether or not the header was ever read.
        """
        headers = email.message.Message()
        headers["Retry-After"] = "7"
        script = [
            urllib.error.HTTPError(MOODLE_FILE, 429, "Slow down", headers, None)
            for _ in range(MAX_ATTEMPTS)
        ]
        with caplog.at_level(logging.WARNING, logger="worsaga.client"):
            with patch(
                "worsaga.client._open_url", side_effect=_HopTransport(script),
            ):
                with pytest.raises(MoodleRequestError) as exc_info:
                    hex_token_client.site_info()
        assert getattr(exc_info.value, "status", None) == 429
        assert exc_info.value.retry_after == 7
        waits = [
            record.getMessage() for record in caplog.records
            if "before attempt" in record.getMessage()
        ]
        assert waits and all("waiting 7.0s (retry-after)" in w for w in waits)

    @pytest.mark.parametrize("depth", [1, 2, 5])
    def test_the_wait_is_logged_against_the_origin_not_the_configured_url(
        self, caplog, depth,
    ):
        """A base URL may have a path, and the path is the server's to echo.

        Or the user's to get wrong: a token pasted where the site address
        was asked for is accepted as a path, and escaped it is past the
        filter every log line goes through.
        """
        client = MoodleClient(config=MoodleConfig(
            url=f"https://moodle.example.com/{_escaped(HEX_TOKEN, depth)}",
            token=HEX_TOKEN, userid=1,
        ))
        headers = email.message.Message()
        headers["Retry-After"] = "1"
        script = [
            urllib.error.HTTPError(MOODLE_FILE, 429, "Slow down", headers, None)
            for _ in range(MAX_ATTEMPTS)
        ]
        with caplog.at_level(logging.DEBUG):
            with patch(
                "worsaga.client._open_url", side_effect=_HopTransport(script),
            ):
                with pytest.raises(MoodleRequestError) as exc_info:
                    client.site_info()
        waits = [
            record.getMessage() for record in caplog.records
            if "before attempt" in record.getMessage()
        ]
        assert waits and all(
            w.startswith("https://moodle.example.com answered HTTP 429 for ")
            for w in waits
        )
        assert not _holds_token(_readable_text(exc_info.value, caplog))

    def test_an_ordinary_reason_phrase_is_left_alone(self, hex_token_client):
        boom = urllib.error.HTTPError(
            MOODLE_FILE, 503, "Service Unavailable (50%25 capacity)", None, None,
        )
        with patch("worsaga.client._open_url", side_effect=boom):
            with pytest.raises(MoodleRequestError):
                hex_token_client.site_info()        # 503 is rate limiting
        boom = urllib.error.HTTPError(
            MOODLE_FILE, 500, "Internal Server Error (50%25 capacity)", None, None,
        )
        with patch("worsaga.client._open_url", side_effect=boom):
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                hex_token_client.site_info()
        assert str(exc_info.value) == (
            "HTTP Error 500: Internal Server Error (50%25 capacity)"
        )

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_a_declared_content_type(self, hex_token_client, depth):
        forget_secrets()
        declared = "text/html; boundary=" + _escaped(HEX_TOKEN, depth)
        response = _FakeResponse(
            b"<html>login</html>", headers={"Content-Type": declared},
        )
        with patch("worsaga.client._open_url", return_value=response):
            with pytest.raises(MoodleResponseError) as exc_info:
                hex_token_client.site_info()
        assert not _holds_token(_readable_text(exc_info.value))
        _assert_nothing_chained(exc_info.value)

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_a_content_type_on_a_reply_that_is_not_json(
        self, hex_token_client, depth,
    ):
        forget_secrets()
        declared = "application/json; echo=" + _escaped(HEX_TOKEN, depth)
        response = _FakeResponse(
            b"not json at all", headers={"Content-Type": declared},
        )
        with patch("worsaga.client._open_url", return_value=response):
            with pytest.raises(MoodleResponseError) as exc_info:
                hex_token_client.site_info()
        assert not _holds_token(_readable_text(exc_info.value))
        # The parser's verdict, at every depth — not the earlier refusal
        # of a content type the scrub had made unrecognisable.
        assert "is not valid JSON" in str(exc_info.value)

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_a_valid_reply_is_accepted_whatever_its_content_type_hides(
        self, hex_token_client, depth,
    ):
        """What may be *shown* of a header does not decide what it *means*.

        The reply is JSON and says so. Classifying it on the scrubbed
        header refused it, because a header that has to be withheld whole
        no longer contains the word.
        """
        forget_secrets()
        declared = "application/json; echo=" + _escaped(HEX_TOKEN, depth)
        response = _FakeResponse(
            json.dumps({"userid": 42, "sitename": "Example"}).encode(),
            headers={"Content-Type": declared},
        )
        with patch("worsaga.client._open_url", return_value=response):
            assert hex_token_client.site_info()["userid"] == 42

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_moodles_errorcode_and_message(self, hex_token_client, depth):
        forget_secrets()
        spelled = _escaped(HEX_TOKEN, depth)
        payload = json.dumps({
            "exception": "moodle_exception",
            "errorcode": f"echo{spelled}",
            "message": f"Invalid parameter value detected ({spelled})",
        }).encode()
        with patch("worsaga.client._open_url", return_value=_FakeResponse(payload)):
            with pytest.raises(MoodleRequestError) as exc_info:
                hex_token_client.site_info()
        error = exc_info.value
        assert not _holds_token(_readable_text(error))
        assert str(error).startswith("Moodle API error: ")
        _assert_nothing_chained(error)

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_an_escaped_credential_parameter_in_a_message(
        self, hex_token_client, depth,
    ):
        """Somebody else's credential, with the *name* escaped as well."""
        forget_secrets()
        spelled = _escaped("wstoken=not-this-clients-credential", depth)
        payload = json.dumps({
            "exception": "moodle_exception",
            "errorcode": "invalidparameter",
            "message": f"request was /server.php?{spelled}",
        }).encode()
        with patch("worsaga.client._open_url", return_value=_FakeResponse(payload)):
            with pytest.raises(MoodleRequestError) as exc_info:
                hex_token_client.site_info()
        assert not _holds_token(
            _readable_text(exc_info.value), "not-this-clients-credential",
        )
        assert exc_info.value.errorcode == "invalidparameter"

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_a_transport_reason(self, hex_token_client, depth):
        forget_secrets()
        reason = f"tunnel to /pluginfile.php/{_escaped(HEX_TOKEN, depth)} failed"
        with patch(
            "worsaga.client._open_url",
            side_effect=urllib.error.URLError(reason),
        ):
            with pytest.raises(DownloadError) as exc_info:
                hex_token_client.download_file(MOODLE_FILE)
        error = exc_info.value
        assert error.code == "network"
        assert not _holds_token(_readable_text(error))
        _assert_nothing_chained(error)

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_a_transport_reason_on_a_web_service_call(
        self, hex_token_client, depth,
    ):
        """A proxy that refuses the tunnel writes this text itself."""
        forget_secrets()
        refusal = OSError(
            f"Tunnel connection failed: 502 Bad {_escaped(HEX_TOKEN, depth)}",
        )
        boom = urllib.error.URLError(refusal)
        with patch("worsaga.client._open_url", side_effect=boom):
            with pytest.raises(urllib.error.URLError) as exc_info:
                hex_token_client.site_info()
        error = exc_info.value
        assert error is not boom
        assert type(error) is urllib.error.URLError
        for surface in (str(error), repr(error), str(error.reason), repr(error.args)):
            assert not _holds_token(surface), surface
        if depth == 0:
            assert str(error.reason) == (
                f"Tunnel connection failed: 502 Bad {REDACTED}"
            )
        _assert_nothing_chained(error)

    @pytest.mark.parametrize("reason", [
        TimeoutError("timed out"),
        ConnectionRefusedError(111, "Connection refused"),
        OSError("Tunnel connection failed: 407 Proxy Authentication Required"),
        "Name or service not known",
    ], ids=["timeout", "refused", "plain-proxy-refusal", "text"])
    def test_an_ordinary_transport_failure_leaves_as_it_came(
        self, hex_token_client, reason,
    ):
        """Guards the guard: callers classify on the reason *object*."""
        boom = urllib.error.URLError(reason)
        with patch("worsaga.client._open_url", side_effect=boom):
            with pytest.raises(urllib.error.URLError) as exc_info:
                hex_token_client.site_info()
        assert exc_info.value is boom
        assert exc_info.value.reason is reason

    @pytest.mark.parametrize("said", [
        {}, {"message": ""}, {"message": "   "}, {"message": None},
        {"message": {"debuginfo": "a nested object"}},
        {"message": ["a", "list"]},
    ], ids=["absent", "empty", "blank", "null", "object", "list"])
    def test_an_error_without_a_message_does_not_print_the_reply(
        self, hex_token_client, said,
    ):
        """It used to stand in for the message, ``debuginfo`` and all."""
        forget_secrets()
        payload = json.dumps({
            "exception": "dml_read_exception",
            "errorcode": "dmlreadexception",
            "debuginfo": (
                "SELECT * FROM mdl_external_tokens WHERE token = "
                f"'{_escaped(HEX_TOKEN, 2)}' -- https://files.cdn-example.net"
                f"/x?{PRESIGNED_QUERY}"
            ),
            "stacktrace": "line 12 of /lib/dml/moodle_database.php",
            **said,
        }).encode()
        with patch("worsaga.client._open_url", return_value=_FakeResponse(payload)):
            with pytest.raises(MoodleRequestError) as exc_info:
                hex_token_client.site_info()
        error = exc_info.value
        assert str(error) == (
            "Moodle API error: the site gave no message with the error "
            "(error code 'dmlreadexception')"
        )
        assert error.errorcode == "dmlreadexception"
        text = _readable_text(error)
        for piece in ("debuginfo", "SELECT", "stacktrace", "X-Amz", "nested"):
            assert piece not in text, (piece, text)
        assert not _holds_token(text)

    def test_an_error_with_neither_message_nor_code_still_says_so(
        self, hex_token_client,
    ):
        payload = json.dumps({"exception": "x", "debuginfo": "secret"}).encode()
        with patch("worsaga.client._open_url", return_value=_FakeResponse(payload)):
            with pytest.raises(MoodleRequestError) as exc_info:
                hex_token_client.site_info()
        assert str(exc_info.value) == (
            "Moodle API error: the site gave no message with the error"
        )

    def test_a_message_too_long_to_read_is_withheld_whole(self, hex_token_client):
        """A reply may be megabytes; what is quoted from it may not."""
        from worsaga.redact import MAX_SERVER_TEXT_CHARS

        forget_secrets()
        half = len(HEX_TOKEN) // 2
        payload = json.dumps({
            "exception": "moodle_exception",
            "errorcode": "x" * (MAX_SERVER_TEXT_CHARS + 1),
            "message": "%25" * 400_000 + HEX_TOKEN,
        }).encode()
        with patch("worsaga.client._open_url", return_value=_FakeResponse(payload)):
            with pytest.raises(MoodleRequestError) as exc_info:
                hex_token_client.site_info()
        error = exc_info.value
        assert str(error) == f"Moodle API error: {REDACTED}"
        assert error.errorcode == REDACTED
        assert HEX_TOKEN[:half] not in _readable_text(error)

    @pytest.mark.parametrize("message", [
        "Invalid token - token not found",
        "Your quota is 100% used; 5%25 of it by one file",
        "Course or activity not accessible. (Not enrolled)",
        "see https://moodle.example.com/a%20b?next=%2Fmy%2F",
    ])
    def test_an_ordinary_message_is_repeated_as_written(
        self, hex_token_client, message,
    ):
        """Guards the guard: reading deeper is for finding, not rewriting."""
        forget_secrets()
        payload = json.dumps({
            "exception": "moodle_exception",
            "errorcode": "invalidtoken",
            "message": message,
        }).encode()
        with patch("worsaga.client._open_url", return_value=_FakeResponse(payload)):
            with pytest.raises(MoodleRequestError) as exc_info:
                hex_token_client.site_info()
        assert str(exc_info.value) == "Moodle API error: " + message
        assert exc_info.value.errorcode == "invalidtoken"


class TestADownloadErrorScrubsWhatItIsHanded:
    """The class makes the promise, so the class keeps it.

    Every message built in this module is assembled from pieces that were
    already scrubbed. A ``DownloadError`` raised from somewhere else is
    not, and the type's own docstring is what a caller reads.
    """

    @pytest.mark.parametrize("depth", ENCODING_DEPTHS)
    def test_a_token_in_the_message_at_any_depth(self, depth):
        MoodleConfig(url="https://moodle.example.com", token=HEX_TOKEN)
        error = DownloadError(
            "empty", f"Download failed for '{_escaped(HEX_TOKEN, depth)}'.",
        )
        assert error.code == "empty"
        assert not _holds_token(_readable_text(error))

    def test_a_literal_token_is_struck_in_place(self):
        MoodleConfig(url="https://moodle.example.com", token=HEX_TOKEN)
        error = DownloadError("empty", f"Download failed for '{HEX_TOKEN}'.")
        assert str(error) == f"Download failed for '{REDACTED}'."

    def test_an_ordinary_message_is_kept_as_written(self):
        MoodleConfig(url="https://moodle.example.com", token=HEX_TOKEN)
        message = "'100%25 final (v2).pdf' was not found on Moodle (HTTP 404)."
        assert str(DownloadError("not_found", message)) == message

    def test_what_stands_in_for_a_message_is_true_of_a_long_one_too(self):
        """A message past the bound is not read, so nothing is known of it.

        It used to be described as having carried an encoded credential,
        which an ordinary long message never did.
        """
        from worsaga.redact import MAX_SERVER_TEXT_CHARS

        MoodleConfig(url="https://moodle.example.com", token=HEX_TOKEN)
        long_one = str(DownloadError("network", "n" * (MAX_SERVER_TEXT_CHARS + 1)))
        hidden = str(DownloadError("network", f"'{_escaped(HEX_TOKEN, 2)}'"))
        assert long_one == hidden
        assert "too long to check, or it held an encoded credential" in long_one
        assert "because it carried" not in long_one


#: A hop that was *followed*, and then failed. Each of these is a way the
#: standard library reports that, built around the signed URL it was
#: asked for — as ``url``/``filename`` on the error, or quoted in its text.
_WAYS_A_HOP_FAILS = {
    "http-403": lambda url: urllib.error.HTTPError(
        url, 403, "Forbidden", email.message.Message(), io.BytesIO(b"denied"),
    ),
    "http-404": lambda url: urllib.error.HTTPError(
        url, 404, "Not Found", email.message.Message(), io.BytesIO(b""),
    ),
    "http-500": lambda url: urllib.error.HTTPError(
        url, 500, "Server Error", email.message.Message(), io.BytesIO(b""),
    ),
    "http-304": lambda url: urllib.error.HTTPError(
        url, 304, "Not Modified", email.message.Message(), io.BytesIO(b""),
    ),
    # A proxy that refuses the tunnel answers with a line of its own
    # choosing, and the standard library makes that line the reason.
    "tunnel-refused": lambda url: urllib.error.URLError(
        OSError(f"Tunnel connection failed: 403 Forbidden {url}"),
    ),
    "certificate": lambda url: urllib.error.URLError(
        ssl.SSLCertVerificationError(
            1,
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
            "Hostname mismatch, certificate is not valid for "
            f"'{urllib.parse.urlsplit(url).hostname}'. (_ssl.c:1000)",
        ),
    ),
    "unreachable": lambda url: urllib.error.URLError(
        OSError(
            11001,
            f"getaddrinfo failed for {urllib.parse.urlsplit(url).hostname}",
        ),
    ),
    "reason-in-words": lambda url: urllib.error.URLError(
        f"no handler could open {url}",
    ),
    "timeout": lambda url: TimeoutError(f"timed out reading {url}"),
    "reset": lambda url: ConnectionResetError(
        104, f"Connection reset by peer ({url})",
    ),
    "invalid-url": lambda url: http.client.InvalidURL(
        f"URL can't contain control characters. {url!r}",
    ),
    "bad-status-line": lambda url: http.client.BadStatusLine(f"GET {url}"),
    "unparsable": lambda url: ValueError(f"could not parse {url}"),
}


class TestAFailedHopLeavesNothingOfItsUrl:
    """A presigned URL is a credential Worsaga was handed to use once.

    When the hop it names fails, the standard library's error carries
    that URL — as an attribute, or in its message. None of it may reach
    the failure a caller sees, the log, or the chain behind either.
    """

    SIGNED = f"https://files.cdn-example.net/bucket/123/file.txt?{PRESIGNED_QUERY}"

    @pytest.mark.parametrize("way", sorted(_WAYS_A_HOP_FAILS))
    def test_no_failure_of_a_followed_hop_repeats_it(
        self, hex_token_client, caplog, way,
    ):
        transport = _HopTransport([
            _redirect(302, self.SIGNED), _WAYS_A_HOP_FAILS[way](self.SIGNED),
        ])
        with caplog.at_level(logging.DEBUG):
            with patch("worsaga.client._open_url", side_effect=transport):
                with pytest.raises(DownloadError) as exc_info:
                    hex_token_client.download_file(MOODLE_FILE)
        assert transport.urls[1] == self.SIGNED           # it was followed
        error = exc_info.value
        text = _readable_text(error, caplog)
        for piece in ("X-Amz", "9f8e7d6c5b4a39281706", "bucket", "cdn-example"):
            assert piece not in text, (piece, text)
        _assert_nothing_chained(error)

    @pytest.mark.parametrize("way", sorted(_WAYS_A_HOP_FAILS))
    def test_every_failure_in_the_table_is_built_around_the_address(self, way):
        """Guards the guard: one that names nothing proves nothing.

        The case for a host that cannot be reached used to ignore the
        address it was given, so it passed whatever became of the
        transport's own account of the failure.
        """
        failure = _WAYS_A_HOP_FAILS[way](self.SIGNED)
        carried = " ".join(str(part) for part in (
            failure, getattr(failure, "reason", ""),
            getattr(failure, "url", ""), *failure.args,
        ))
        assert "cdn-example" in carried, way

    @pytest.mark.parametrize(
        "way", ["tunnel-refused", "certificate", "unreachable", "reason-in-words"],
    )
    def test_a_followed_hop_that_cannot_be_reached_says_only_that(
        self, hex_token_client, way,
    ):
        transport = _HopTransport([
            _redirect(302, self.SIGNED), _WAYS_A_HOP_FAILS[way](self.SIGNED),
        ])
        with patch("worsaga.client._open_url", side_effect=transport):
            with pytest.raises(DownloadError) as exc_info:
                hex_token_client.download_file(MOODLE_FILE)
        assert exc_info.value.code == "network"
        assert str(exc_info.value) == (
            "network request failed for 'file.txt': the address the "
            "download was redirected to could not be reached"
        )

    def test_the_first_request_still_says_why_it_could_not_be_made(
        self, hex_token_client,
    ):
        """Guards the guard: this is how a mistyped site address is told
        from a network that is down, and it is the configured site's own.
        """
        boom = urllib.error.URLError(OSError(11001, "getaddrinfo failed"))
        with patch("worsaga.client._open_url", side_effect=boom):
            with pytest.raises(DownloadError) as exc_info:
                hex_token_client.download_file(MOODLE_FILE)
        assert exc_info.value.code == "network"
        assert "getaddrinfo failed" in str(exc_info.value)

    def test_a_hop_that_keeps_asking_for_patience(self, hex_token_client, caplog):
        headers = email.message.Message()
        headers["Retry-After"] = "1"
        script = [_redirect(302, self.SIGNED)] + [
            urllib.error.HTTPError(self.SIGNED, 429, "Slow down", headers, None)
            for _ in range(MAX_ATTEMPTS)
        ]
        with caplog.at_level(logging.DEBUG):
            with patch("worsaga.client._open_url", side_effect=_HopTransport(script)):
                with pytest.raises(DownloadError) as exc_info:
                    hex_token_client.download_file(MOODLE_FILE)
        error = exc_info.value
        assert error.code == "rate_limited"
        text = _readable_text(error, caplog)
        for piece in ("X-Amz", "9f8e7d6c5b4a39281706", "bucket", "cdn-example"):
            assert piece not in text, (piece, text)
        _assert_nothing_chained(error)
