"""Read-only Moodle API client.

This module is the ONLY permitted way to call the Moodle API.
Direct HTTP calls to Moodle bypassing this module are forbidden.

ENFORCEMENT: Any wsfunction not on the ALLOWED_FUNCTIONS allowlist will raise
MoodleWriteAttemptError before any network request is made. Any call that
names a user other than the authenticated one raises MoodleScopeError, any
call carrying a request parameter the function's policy does not list raises
MoodleParameterError, and any read aimed at a course the authenticated user
is not enrolled in raises CourseNotFoundError — all before any request is
made, and all in the dispatcher itself rather than in the wrappers, so a raw
``call()`` is bound by them too.

Child-object ids (an assignment id, a forum id) are the one scope rule the
dispatcher cannot enforce: it would have to fetch the parent course's object
list to judge them. They are checked by the orchestrators that already hold
that list (:mod:`worsaga.assignments`, :mod:`worsaga.forums`), which is the
path every CLI command and MCP tool takes.

Every request this module puts on the wire — web-service calls and file
downloads alike — goes out through :meth:`MoodleClient._issue`, which runs
it under the per-origin rate coordinator in :mod:`worsaga.ratelimit`: at
most two concurrent requests per site, at least 250 ms between request
starts, and a cooldown honoured across threads and processes when the site
answers 429 or 503. There is deliberately no second path to the network.

Redirects are not delegated to ``urllib``. Its default opener follows them
silently, which on the web-service path would quietly convert an
authenticated POST into a bodiless GET, and on the download path would
carry a token-bearing URL to whatever host a ``Location`` header named. So
this module opens every request through a no-redirect opener (see
:func:`_open_url`) and judges each ``Location`` itself: refused outright
for a web-service call, and for a download allowed only under the graded
policy in :meth:`MoodleClient._next_hop` — same-origin as written, and
cross-host only when the target is https, has no user-info, is not a
non-routable IP literal, and would not echo a credential. Nothing about a
refused target is ever reported beyond its origin — scheme, host and port
— and not even that when its authority failed validation.

Permitted: read-only data fetching only.
Forbidden: submitting assignments, opening quizzes, posting, uploading, or any
           action that creates or modifies data on Moodle.
"""

from __future__ import annotations

import copy
import http.client
import io
import ipaddress
import json
import logging
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, NoReturn

from worsaga.config import MoodleConfig
from worsaga.redact import (
    REDACTED,
    decoded_readings,
    redact_server_text,
    secret_forms,
)
from worsaga.ratelimit import (
    BACKPRESSURE_STATUSES,
    MAX_ATTEMPTS,
    OriginCoordinator,
    coordinator_for,
)

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────
# ALLOWLIST — only these read-only functions may be called.
# To add a new function, it must be demonstrably read-only and documented here.
#
# Every entry carries the same four keys:
#
# - ``purpose`` — why Worsaga needs it, in one line.
# - ``changes_user_state`` — always False; a True entry does not belong here.
# - ``exposed`` — False marks a function that is an internal mechanism of
#   :class:`MoodleClient` rather than part of its surface. Only this
#   module's own wrapper method may reach it; the public :meth:`
#   MoodleClient.call` refuses it like any un-allowlisted name.
#
#   That is also where a function belongs whose argument is the id of a
#   *child* object — an assignment, a forum. Course ids are checked against
#   the enrolment set (``course_params`` below); nothing equivalent exists
#   for a child id, because deciding which course an assignment or forum
#   belongs to takes a request of its own. So a caller-chosen child id
#   never reaches such a function: its wrapper is private, and the public
#   way in is a feature function that first lists the children of a course
#   it has validated and uses only the ids that listing returned.
# - ``params`` — the complete set of request parameter names Worsaga may
#   send for that function, derived from the wrapper that calls it. Anything
#   else is refused before the request is built, so no route through
#   ``call()`` can widen a request beyond what the feature needs. Moodle's
#   array arguments (``courseids[0]``, ``events[courseids][0]``) are listed
#   once under their base name; see :func:`_param_base_name`.
#
# Three optional keys carry the scope and data-class rules:
#
# - ``injects`` — the identity parameter filled in when a caller omits it
#   (see SELF_SCOPED_PARAMS below).
# - ``course_params`` — the parameters whose values are course ids. Every
#   such value is checked against the enrolment set before the request, so
#   course scope holds at the dispatcher and not only in the wrappers.
# - ``others_personal`` — True marks a function whose *response* carries
#   other people's personal content: their forum posts, their private
#   messages, notifications addressed to this user by staff or classmates.
#   It is a **privacy** marker, and it is deliberately narrow. It is what
#   the collection defaults and the MCP capability gating are checked
#   against (:data:`OTHERS_PERSONAL_FUNCTIONS`), so those two decisions
#   read from one machine-checkable list instead of two hand-maintained
#   ones, and a new allowlist entry that returns such content and forgets
#   the key fails that test.
#
#   Grade feedback is deliberately *not* marked: the gradebook is the
#   authenticated user's own record, read through a self-scoped function,
#   and withholding it from its owner would be absurd. The instructor's
#   words inside it are handled where they are actually a risk — see the
#   feedback minimisation in :mod:`worsaga.sync`.
#
#   Do not confuse this with the MCP layer's ``third_party`` tool label
#   (:data:`worsaga.mcp_server.THIRD_PARTY_TOOLS`), which answers a
#   different and broader question — "could this result contain free-form
#   prose somebody else wrote, and therefore a prompt-injection payload?"
#   — and so also covers section summaries, event descriptions, extracted
#   file text, and instructor feedback. Every function marked here is
#   necessarily covered there; the reverse is not true, and the tests
#   assert exactly that containment.
#
# ``injects`` and ``course_params`` are always a subset of ``params``;
# functions with none of the three omit them.
# ─────────────────────────────────────────────────────────────────
ALLOWED_FUNCTION_POLICIES = {
    "core_webservice_get_site_info": {
        "purpose": "connection check and authenticated user metadata",
        "changes_user_state": False,
        "exposed": False,
        "params": frozenset(),
    },
    "core_enrol_get_users_courses": {
        "purpose": "list courses visible to the authenticated user",
        "changes_user_state": False,
        "exposed": True,
        "params": frozenset({"userid"}),
        "injects": "userid",
    },
    # core_enrol_get_enrolled_users is deliberately NOT allowlisted: it
    # exposes third-party PII (other students' names and profiles) and no
    # current feature needs it. Re-add only alongside a real feature and
    # a privacy review.
    #
    # core_course_get_courses is deliberately NOT allowlisted: it reads
    # course metadata by arbitrary id, so it can describe courses this
    # account is not enrolled in. Enrolment-scoped discovery through
    # core_enrol_get_users_courses is the sanctioned path and is what
    # every feature already uses. Re-add only alongside a real feature and
    # a privacy review.
    "core_course_get_contents": {
        "purpose": "read course sections, modules, and material metadata",
        "changes_user_state": False,
        "exposed": True,
        "params": frozenset({"courseid"}),
        "course_params": frozenset({"courseid"}),
    },
    # core_course_get_updates_since and core_course_check_updates are
    # deliberately NOT allowlisted, although both are read-only. They look
    # like a cheap way to skip re-reading a course that has not changed,
    # and they cannot be used that way:
    #
    # - Each takes a single course, so a sync would trade every
    #   core_course_get_contents request for a check request, plus one more
    #   for each course that did change. The request count never falls.
    # - They judge a module only by when it, its files or its own records
    #   were last modified, and only modules the user can already open are
    #   asked. Material that is revealed rather than edited (a module or a
    #   section made visible, or a restriction lifted by a date or by the
    #   student's progress) changes none of those times, so its files would
    #   go unreported until a full read of the course found them.
    # - Both names contain "update", which BLOCKED_PATTERNS refuses for
    #   every function.
    #
    # Add them only for a feature that needs exactly what they answer (were
    # these modules modified since a given time), never as a stand-in for
    # reading a course's contents.
    "core_calendar_get_calendar_events": {
        "purpose": "read calendar events",
        "changes_user_state": False,
        "exposed": True,
        "params": frozenset({
            "events[courseids]", "options[timestart]", "options[timeend]",
        }),
        "course_params": frozenset({"events[courseids]"}),
    },
    "core_calendar_get_action_events_by_timesort": {
        "purpose": "read action-oriented calendar events by time window",
        "changes_user_state": False,
        "exposed": True,
        "params": frozenset({"timesortfrom", "timesortto", "limitnum"}),
    },
    "mod_assign_get_assignments": {
        "purpose": "read assignment definitions and due dates",
        "changes_user_state": False,
        "exposed": True,
        "params": frozenset({"courseids"}),
        "course_params": frozenset({"courseids"}),
    },
    "mod_assign_get_submission_status": {
        "purpose": "read authenticated user's assignment submission status",
        "changes_user_state": False,
        # Takes an assignment id that nothing here can bind to a course.
        # Reached only through worsaga.assignments, which takes its ids
        # from the course-scoped assignment listing.
        "exposed": False,
        # Current Moodle also accepts an optional userid here. Worsaga never
        # sends one — omitting it means "the token's own user" — so it is
        # not in the policy and a caller cannot add it.
        "params": frozenset({"assignid"}),
    },
    # mod_assign_get_grades is deliberately NOT allowlisted: its response
    # can include other students' grades for teacher-capable tokens, and
    # the authenticated user's own grades/feedback already come from
    # mod_assign_get_submission_status and gradereport_user_get_grade_items.
    # Re-add only alongside a real feature and a privacy review.
    "gradereport_user_get_grade_items": {
        "purpose": "read gradebook items for a user/course",
        "changes_user_state": False,
        "exposed": True,
        "params": frozenset({"courseid", "userid"}),
        "injects": "userid",
        "course_params": frozenset({"courseid"}),
    },
    # core_grades_get_grades is deliberately NOT allowlisted: it takes a
    # userids list, so a teacher-capable token could read other students'
    # grades through it. The authenticated user's own gradebook already
    # comes from gradereport_user_get_grade_items. Re-add only alongside a
    # real feature and a privacy review.
    "mod_forum_get_forums_by_courses": {
        "purpose": "read forum containers in courses",
        "changes_user_state": False,
        "exposed": True,
        "params": frozenset({"courseids"}),
        "course_params": frozenset({"courseids"}),
        "others_personal": True,
    },
    "mod_forum_get_forum_discussions": {
        "purpose": "read forum discussion metadata without marking views",
        "changes_user_state": False,
        # Takes a forum id that nothing here can bind to a course. Reached
        # only through worsaga.forums and the sync's forum collection, which
        # take their ids from the course-scoped forum listing.
        "exposed": False,
        "params": frozenset({"forumid"}),
        "others_personal": True,
    },
    "mod_quiz_get_quizzes_by_courses": {
        "purpose": "read quiz due dates for deadline aggregation",
        "changes_user_state": False,
        "exposed": True,
        "params": frozenset({"courseids"}),
        "course_params": frozenset({"courseids"}),
    },
    "message_popup_get_popup_notifications": {
        "purpose": "read popup notifications without marking them read",
        "changes_user_state": False,
        "exposed": True,
        "params": frozenset({"useridto", "newestfirst", "limit", "offset"}),
        "injects": "useridto",
        "others_personal": True,
    },
    "core_message_get_messages": {
        "purpose": "read messages visible to the authenticated user",
        "changes_user_state": False,
        "exposed": True,
        "params": frozenset({
            "useridto", "useridfrom", "type", "read", "newestfirst",
            "limitfrom", "limitnum",
        }),
        "injects": "useridto",
        "others_personal": True,
    },
}

ALLOWED_FUNCTIONS = frozenset(ALLOWED_FUNCTION_POLICIES)

#: What to use in place of a function that ``call()`` will not make
#: (``exposed: False``), keyed by that function. The refusal names it, so
#: every such function needs an entry and the entry has to be something a
#: caller can actually reach. For the two that take the id of an
#: assignment or a forum that is a feature function, not a client method:
#: only it knows the course, and so only it can check the id against the
#: courses the user is enrolled in before anything is asked of Moodle.
INTERNAL_FUNCTION_ALTERNATIVES: dict[str, str] = {
    "core_webservice_get_site_info": "MoodleClient.site_info()",
    "mod_assign_get_submission_status": (
        "worsaga.assignments.get_assignment_status(client, course_id, "
        "assignment_id), which takes the course and checks the "
        "assignment belongs to it"
    ),
    "mod_forum_get_forum_discussions": (
        "worsaga.forums.get_forum_discussions(client, course_id, "
        "forum_id), which takes the course and checks the forum belongs "
        "to it"
    ),
}

#: The allowlisted functions whose responses carry other people's
#: personal content. Derived from the policies so there is one place to
#: declare it and no second list to fall out of step — the collection
#: defaults (:mod:`worsaga.sync`) and the MCP capability profile
#: (:mod:`worsaga.mcp_server`) are tested against this set.
OTHERS_PERSONAL_FUNCTIONS = frozenset(
    wsfunction
    for wsfunction, policy in ALLOWED_FUNCTION_POLICIES.items()
    if policy.get("others_personal")
)

#: Moodle takes list arguments as ``courseids[0]``, ``courseids[1]``, ...
#: (and nested, as ``events[courseids][0]``). The parameter policy lists
#: each such argument once under its base name.
_ARRAY_INDEX = re.compile(r"\[\d+\]$")


def _param_base_name(name: str) -> str:
    """Return a request parameter's policy name, dropping an array index."""
    return _ARRAY_INDEX.sub("", name)


def _refuse_unknown_params(wsfunction: str, unknown: set[str]) -> None:
    """Raise :class:`MoodleParameterError` for any *unknown* parameter."""
    if not unknown:
        return
    raise MoodleParameterError(
        f"BLOCKED: '{wsfunction}' was called with parameter(s) "
        f"{', '.join(sorted(unknown))}, which are not part of what Worsaga "
        "sends for this function. This call has been prevented."
    )

# Belt-and-suspenders: block any function matching these patterns
# even if someone adds them to ALLOWED_FUNCTIONS accidentally.
BLOCKED_PATTERNS = [
    "submit", "save_submission", "upload", "post", "create", "update",
    "delete", "add_", "lock", "unlock", "grade_submission", "send",
    "attempt", "start_attempt", "process_attempt", "view_",
]

# ─────────────────────────────────────────────────────────────────
# SELF-SCOPE — an allowlisted function that names a user may only
# ever name the authenticated one.
# ─────────────────────────────────────────────────────────────────
#: Maps an allowlisted wsfunction to the request parameter naming the user
#: whose data comes back, read from each policy's ``injects`` key. The
#: parameter is injected when a caller omits it, so no route through
#: :meth:`MoodleClient.call` — wrapper method or raw call — can read another
#: person's grades, courses, or messages, even with a token carrying teacher
#: or admin capabilities. The value injected is the *verified* user id (see
#: :attr:`MoodleClient.userid`), never the configured hint.
#:
#: Only functions that accept the parameter on every supported Moodle
#: version are marked. Moodle rejects unexpected keys outright, so injecting
#: one that a given site's version does not accept would break an otherwise
#: working call; those functions are still covered by IDENTITY_PARAMS
#: validation below and by their own ``params`` policy.
SELF_SCOPED_PARAMS = {
    wsfunction: policy["injects"]
    for wsfunction, policy in ALLOWED_FUNCTION_POLICIES.items()
    if policy.get("injects")
}

#: Parameter names that identify whose data is being read. Checked on
#: *every* allowlisted call, so naming someone else is refused even on a
#: function that is not in the injection map above. Deliberately excludes
#: ``useridfrom``, which is a sender filter (0 means "anyone"), not a claim
#: about whose mailbox is being read.
IDENTITY_PARAMS = frozenset(SELF_SCOPED_PARAMS.values())


class MoodleWriteAttemptError(PermissionError):
    """Raised when code tries to call a non-read-only Moodle function."""


class MoodleScopeError(MoodleWriteAttemptError):
    """Raised when a call would request a user other than the authenticated one.

    Subclasses :class:`MoodleWriteAttemptError` deliberately. Both are
    pre-network refusals of a call the safety model forbids, and every
    orchestrator already re-raises ``MoodleWriteAttemptError`` instead of
    degrading it into a per-course "no access" warning. A scope violation
    is a bug or an attack, never a course this account cannot see, so it
    needs exactly that non-swallowable treatment — inherited here rather
    than taught to each orchestrator separately.
    """


class MoodleParameterError(MoodleWriteAttemptError):
    """Raised when a call carries a parameter the function's policy omits.

    Subclasses :class:`MoodleWriteAttemptError` for the same reason
    :class:`MoodleScopeError` does: it is a pre-network refusal of a call
    the safety model forbids, so it must reach the caller intact rather than
    being degraded into a per-course "no access" warning. An unlisted
    parameter is a bug or an attempt to widen a request, never a course
    this account cannot see.
    """


class MoodleRequestError(RuntimeError):
    """The Moodle server answered, and the answer was not usable data.

    The base of the server-answer failure family — an ``exception``
    payload (this class), a refusal to serve right now
    (:class:`MoodleRateLimitedError`), or a reply that is not a
    web-service response at all (:class:`MoodleResponseError`). All three
    are distinct from a local safety refusal
    (:class:`MoodleWriteAttemptError`, which never reaches the network)
    and from a transport failure (``urllib.error.URLError``), and all
    three are :class:`RuntimeError` subclasses, so the CLI's top-level
    handler renders them as a one-line ``Error:`` and the per-source
    degradation in :mod:`worsaga.digest` and :mod:`worsaga.sync` turns
    them into warnings rather than crashes.

    Carries Moodle's stable ``errorcode`` (localisation-independent)
    alongside the human message so callers can classify failures without
    string-matching a translated message. The ``str()`` form keeps the
    historical ``"Moodle API error: ..."`` wording.

    Both fields are built from text the *server* chose, so the client
    passes them through :meth:`MoodleClient._redact_token` first. Stock
    Moodle does not echo the ``wstoken`` in an exception payload, but a
    plugin, a reverse proxy, or a WAF that quotes the offending request
    can, and this message goes on to be printed, logged, and pasted into
    bug reports.
    """

    def __init__(self, message: str, *, errorcode: str = ""):
        super().__init__(message)
        self.errorcode = errorcode


class MoodleRateLimitedError(MoodleRequestError):
    """Moodle refused the request with HTTP 429/503 and retries ran out.

    Deliberately *not* part of the :class:`MoodleWriteAttemptError`
    family: being asked to slow down is an ordinary, temporary answer from
    a healthy server, not a safety violation. It therefore degrades to a
    warning wherever a fetch failure already does (a skipped sync
    category, a missing digest source) instead of aborting the run, and
    the CLI prints one plain line saying the site is rate-limiting.

    ``status`` is the HTTP status that caused it; ``retry_after`` is the
    last wait Worsaga applied, in seconds.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int = 0,
        retry_after: float | None = None,
    ):
        super().__init__(message, errorcode="ratelimited")
        self.status = status
        self.retry_after = retry_after


class MoodleResponseError(MoodleRequestError):
    """The reply was not a web-service response Worsaga can read.

    Covers an oversize body, a content type that is not JSON (a login
    page, a captive portal, a proxy error page), a body that does not
    parse as JSON, a reply that is not HTTP at all, and an exchange some
    part of which the standard library refused to parse — a URL, most
    often. Raised in place of letting a raw ``json.JSONDecodeError``,
    ``http.client.HTTPException`` or ``ValueError`` escape, so callers
    classify one error type instead of the internals of a parser.

    The message names only the declared content type and the size in
    bytes — **never** any part of the body, and never a parser's own
    complaint. A response body is attacker- or misconfiguration-controlled
    text that goes on to be printed, logged, and pasted into bug reports,
    and a parser's complaint is built around whatever it was given.
    """

    def __init__(self, message: str):
        super().__init__(message, errorcode="invalidresponse")


class MoodleRedirectError(MoodleRequestError):
    """Worsaga would not follow a redirect the site asked it to follow.

    Two shapes, both refusals:

    - **A web-service call was redirected at all.** Moodle's
      ``server.php`` does not redirect; one that does means a moved site,
      a captive portal, or a login wall standing in front of the API. It
      is refused rather than followed, and not only out of caution:
      ``urllib``'s own 302 handling turns a POST into a bodiless GET, so
      the "successful" reply would be to a request that no longer carried
      the call at all.
    - **A download redirect the graded policy refused** — a scheme
      downgrade, user-info in the target, a non-routable IP literal, a
      target that would echo a credential, a missing ``Location``, or more
      hops than the cap allows.

    ``target`` is the destination's origin — ``scheme://host[:port]``,
    from :func:`_redirect_origin_label` — and **nothing else**: never its
    path, its query, or its fragment. It is empty when there is no
    destination to name, and also when the destination's authority failed
    validation, because an authority that cannot be trusted is not one to
    repeat. That is the whole point of the type: a cross-host redirect
    target is routinely a presigned URL whose query *is* a temporary
    credential, a path is server-chosen text exactly as a query is, and
    this exception is printed, logged, and pasted into bug reports.

    ``download_code`` is the stable :class:`DownloadError` code this
    becomes on the download path: ``"redirect"`` for a destination that
    was judged and refused, ``"network"`` for a 3xx that was never a
    usable redirect in the first place — a broken server rather than a
    refused destination.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int = 0,
        target: str = "",
        download_code: str = "redirect",
    ):
        super().__init__(message, errorcode="redirect")
        self.status = status
        self.target = target
        self.download_code = download_code


class CourseNotFoundError(RuntimeError):
    """Raised when a course id is not enrolled or does not exist.

    Subclasses :class:`RuntimeError` so the CLI's top-level handler turns
    it into a clean ``Error: ...`` exit rather than a traceback, replacing
    the raw Moodle DB wording ("Can't find data record in database table
    course."). MCP tools catch it and return a structured
    ``{"error", "error_code": "course_not_found"}`` dict.
    """

    def __init__(self, course_id: int | str, message: str | None = None):
        self.course_id = course_id
        super().__init__(
            message
            or f"Course {course_id} not found (not enrolled or does not exist)."
        )


class AssignmentNotFoundError(ValueError):
    """Raised when an assignment id does not exist or is not accessible.

    Subclasses :class:`ValueError` (as the historical
    ``get_assignment_status`` failure did) so existing callers and the
    CLI's top-level handler are unaffected. MCP tools catch it and return
    a structured ``{"error", "error_code": "assignment_not_found"}`` dict.
    """

    def __init__(
        self,
        assignment_id: int | str,
        *,
        course_id: int | str | None = None,
        message: str | None = None,
    ):
        self.assignment_id = assignment_id
        self.course_id = course_id
        if message is None:
            if course_id is not None:
                message = (
                    f"No assignment {assignment_id} found in course {course_id}."
                )
            else:
                message = (
                    f"Assignment {assignment_id} not found "
                    "(does not exist or not accessible)."
                )
        super().__init__(message)


class ForumNotFoundError(ValueError):
    """Raised when a forum id is not one of the course's own forums.

    Subclasses :class:`ValueError` exactly as
    :class:`AssignmentNotFoundError` does, so the CLI's top-level handler
    turns it into a clean ``Error:`` exit; MCP tools catch it and return
    ``{"error", "error_code": "forum_not_found"}``. The course's forum list
    is already fetched on this path, so the membership check costs no extra
    request and an unknown forum id is never probed against the server.
    """

    def __init__(
        self,
        forum_id: int | str,
        *,
        course_id: int | str | None = None,
        message: str | None = None,
    ):
        self.forum_id = forum_id
        self.course_id = course_id
        if message is None:
            if course_id is not None:
                message = f"No forum {forum_id} found in course {course_id}."
            else:
                message = (
                    f"Forum {forum_id} not found "
                    "(does not exist or not accessible)."
                )
        super().__init__(message)


# Moodle "missing record" / invalid-id error signatures. Moodle localises
# the human message but keeps the errorcode stable, so match on both. These
# indicate the requested course/assignment/module simply does not exist for
# this user — distinct from auth failures, which must keep raising.
_NOT_FOUND_ERRORCODES = frozenset({
    "invalidrecord", "invalidrecordunknown", "invalidcourseid",
    "coursedoesnotexist", "invalidcourse", "invalidcoursemodule",
    "invalidassignment", "notenrolled",
})


# Moodle ``errorcode`` values that mean "the credentials were rejected"
# rather than "the server was unreachable" or "that record does not
# exist". Moodle localises the human message but keeps the errorcode
# stable, so classify on the code and fall back to the message.
AUTH_ERRORCODES = frozenset({
    "invalidtoken", "accessexception", "invalidlogin", "tokenexpired",
    "enrolmentrequired",
})


# Moodle ``errorcode`` values that mean the site does not offer
# web-service access at all — a configuration decision by whoever runs
# it, not a fault, not a rejected token, and not something a different
# request would get past. ``enablewsdescription`` is what Moodle raises
# when web services are switched off site-wide; ``servicenotavailable``
# when the external service a token belongs to (the mobile service, in
# practice) is disabled or not published to this user.
#
# These used to be classified as authentication failures, which told a
# student to check a token that was never the problem.
SERVICE_DISABLED_ERRORCODES = frozenset({
    "enablewsdescription", "servicenotavailable", "webservicesnotenabled",
})


#: What Worsaga says when a site does not offer web services. It states
#: the situation, attributes it to the institution — which is entitled to
#: make that call — and stops. No alternative route is suggested here or
#: anywhere else, because there is no version of "work around your
#: university's decision" that this project is willing to document.
SERVICE_DISABLED_MESSAGE = (
    "This Moodle site has not enabled web-service access. That is the "
    "institution's decision, and Worsaga cannot be used with it. If you "
    "believe the service should be available to you, ask your Moodle "
    "administrator."
)


class MoodleServiceDisabledError(MoodleRequestError):
    """The site answered, and its answer was "web services are off here".

    A distinct type rather than another auth failure, because every
    surface should say something different about it: nothing the user
    does with their token or their account will change the answer, and
    retrying is pointless rather than merely slow. The message is fixed
    (:data:`SERVICE_DISABLED_MESSAGE`) so no surface has to compose its
    own wording for a situation that calls for a careful one.
    """

    def __init__(self, *, errorcode: str = ""):
        super().__init__(SERVICE_DISABLED_MESSAGE, errorcode=errorcode)


def is_service_disabled_error(exc: BaseException) -> bool:
    """Return True when *exc* means the site offers no web-service access.

    Checked before :func:`is_auth_error` everywhere the two could both
    match, since this is the more specific answer.
    """
    if isinstance(exc, MoodleServiceDisabledError):
        return True
    code = str(getattr(exc, "errorcode", "") or "").lower()
    if code in SERVICE_DISABLED_ERRORCODES:
        return True
    # Moodle localises the human text, so this only catches an English
    # site whose errorcode did not survive a proxy. It is a fallback, not
    # the classification.
    message = str(exc).lower()
    return (
        "web services are not enabled" in message
        or "web service is not available" in message
    )


def is_auth_error(exc: BaseException) -> bool:
    """Return True when *exc* means Moodle rejected the credentials.

    Shared by the connection check (:mod:`worsaga.doctor`) and the sync
    failure classifier (:mod:`worsaga.syncstate`), which have to agree:
    one reports "your token is not accepted", the other stops unattended
    syncing until somebody fixes it.

    A site with web services switched off is deliberately *not* an auth
    error — see :func:`is_service_disabled_error`.
    """
    if is_service_disabled_error(exc):
        return False
    code = str(getattr(exc, "errorcode", "") or "").lower()
    if code in AUTH_ERRORCODES:
        return True
    message = str(exc).lower()
    return "invalid token" in message or "invalidtoken" in message


def _is_missing_record_error(exc: BaseException) -> bool:
    """Return True when *exc* is a Moodle "record not found" style failure."""
    code = str(getattr(exc, "errorcode", "") or "").lower()
    if code in _NOT_FOUND_ERRORCODES:
        return True
    message = str(exc).lower()
    return (
        "can't find data record" in message
        or "cannot find data record" in message
        or "invalid course id" in message
    )


def _as_course_id(value: object) -> int:
    """Return *value* as a course id, or 0 when it is not one."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _listed_course_id(value: object) -> int | None:
    """Return *value* as the id a course list gives a course, or None.

    A positive whole number, as JSON carries it or as digits in a string,
    read as every other Moodle object's id is. Zero, a negative, a
    fraction, a bool and a missing id name no course.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value) or None
    return None


def _course_id_set(courses: list[dict]) -> frozenset[int]:
    """Return the non-zero course ids from a raw Moodle course list."""
    return frozenset(
        course_id
        for course_id in (_as_course_id(c.get("id")) for c in courses)
        if course_id
    )


# Conservative cap on any single file download. Files above this size are
# skipped with a structured error — never silently truncated.
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024

# Cap on a single *web-service* response body. These carry metadata only —
# course lists, assignment definitions, gradebook items — so 16 MiB is
# orders of magnitude above any legitimate payload while still bounding
# what a misbehaving or hostile endpoint can make this process allocate.
# File contents come through download_file, which keeps its own 50 MiB cap.
MAX_RESPONSE_BYTES = 16 * 1024 * 1024

# Content types a web-service reply may declare. Moodle sends
# application/json; a proxy or a hardened site sometimes relabels it
# text/plain, and some send nothing at all — both are accepted and settled
# by whether the body actually parses. Anything else (text/html from a
# login page or a captive portal, an XML error document) is refused
# outright: it cannot parse as JSON, and saying "the site returned HTML"
# is far more useful than "Expecting value: line 1 column 1".
_JSON_CONTENT_HINTS = ("json", "text/plain")


#: Every ``code`` a :class:`DownloadError` may carry, as data rather than
#: only as prose in a docstring. The MCP server republishes these verbatim
#: in the closed ``error_code`` vocabulary an agent branches on
#: (:data:`worsaga.mcp_server.ERROR_CODES`), so a code added here and
#: nowhere else would silently widen a set documented as complete. A test
#: reads the literals this module actually raises and holds both to it.
DOWNLOAD_ERROR_CODES = (
    "auth",
    "not_found",
    "network",
    "oversize",
    "invalid_url",
    "empty",
    "rate_limited",
    "redirect",
)


#: What a :class:`DownloadError` says when its message cannot be repeated
#: at all: a credential shows up in it only once it is percent-decoded, so
#: there is no span of the message to cut out, or it is too long to have
#: been read for one. The wording has to be true of both, because the
#: second is an ordinary long message with nothing in it. ``code`` still
#: classifies the failure; this stands in for the prose alone.
_WITHHELD_DOWNLOAD_DETAIL = (
    "The download failed. The detail is not reproduced here: it was too "
    "long to check, or it held an encoded credential."
)


class DownloadError(RuntimeError):
    """A categorized, token-free download failure.

    ``code`` is one of :data:`DOWNLOAD_ERROR_CODES`:

    - ``"auth"`` — Moodle rejected the credentials (HTTP 401/403).
    - ``"not_found"`` — the file does not exist (HTTP 404).
    - ``"network"`` — connection, timeout, a body that ended before the
      length the server announced, or other HTTP failure.
    - ``"oversize"`` — the file exceeds the download size limit.
    - ``"invalid_url"`` — the URL failed Moodle-origin validation.
    - ``"empty"`` — the server returned no data.
    - ``"rate_limited"`` — the site asked for fewer requests (HTTP
      429/503) and the retries allowed for one request ran out.
    - ``"redirect"`` — the site redirected the download somewhere Worsaga
      will not follow: a scheme downgrade, user-info in the target, a
      non-routable IP literal, a target that would echo a credential, or
      more hops than the cap allows. The message names the destination's
      origin only — never its path or its query — and not even that when
      the destination's authority failed validation.

    Messages never contain tokens or authenticated URLs — and that is
    made true where each untrusted piece becomes text, not at the CLI or
    MCP boundary further out. Every message this module builds is
    assembled around the display name from
    :func:`_download_display_name`, which is a *server*-chosen path tail
    and is scrubbed there; a redirect destination is reduced to its origin
    by :func:`_redirect_origin_label` before it is quoted.

    The constructor scrubs the finished message too, against every token
    this process has registered. That is what makes the promise the
    *class's* rather than this module's: the type is public and other
    code raises it (:mod:`worsaga.materials` builds two around a file name
    the server chose), so a guarantee that held only for messages
    assembled in this file was not the one written here. A caller holding
    the raw exception gets the same guarantee a CLI user does.
    """

    def __init__(self, code: str, message: str):
        super().__init__(
            redact_server_text(message, withheld=_WITHHELD_DOWNLOAD_DETAIL)
        )
        self.code = code


#: Advertised in the User-Agent so a Moodle administrator who sees the
#: traffic can identify the client and reach its maintainers. Must stay in
#: sync with the Repository URL in pyproject.toml.
PROJECT_URL = "https://github.com/yaminmushtaqr/worsaga"


def _user_agent() -> str:
    from worsaga import __version__

    return f"worsaga/{__version__} (+{PROJECT_URL})"


def _header_value(response: Any, name: str) -> str | None:
    """Return one header from a response (or HTTPError), or None."""
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    try:
        value = headers.get(name)
    except (AttributeError, TypeError):
        return None
    return None if value is None else str(value)


def _announced_length(response: Any) -> int | None:
    """Return the body length a response announced, where it is binding.

    ``Content-Length`` spelled in ASCII digits, and only when no
    ``Transfer-Encoding`` is declared: with one, the coding decides where
    the body ends and the length is not to be relied on. None otherwise.
    """
    if _header_value(response, "Transfer-Encoding") is not None:
        return None
    declared = (_header_value(response, "Content-Length") or "").strip()
    if not (declared.isascii() and declared.isdigit()):
        return None
    return int(declared)


def _close_quietly(response: Any) -> None:
    """Close a response body, ignoring anything that goes wrong.

    An :class:`urllib.error.HTTPError` is also an open response. In the
    retry loop several of them can pile up, so each is closed as soon as
    its headers have been read — but a synthetic one (no file object) must
    not turn a rate-limit into a crash.
    """
    if getattr(response, "fp", None) is None:
        return
    try:
        response.close()
    except (AttributeError, OSError, ValueError):
        pass


def _read_json_response(
    response: Any,
    wsfunction: str,
    *,
    scrub: Callable[[str], str] = redact_server_text,
) -> dict | list:
    """Read a bounded web-service reply and return the parsed JSON.

    Three ways this refuses, all as :class:`MoodleResponseError`:

    - the body exceeds :data:`MAX_RESPONSE_BYTES` (read as ``cap + 1``
      bytes and length-checked, so an unbounded or lying ``Content-Length``
      cannot make this allocate more than the cap either way);
    - the declared content type is not one a web-service reply uses;
    - the bytes do not parse as JSON.

    None of the messages quote the body — only its size and declared type.
    The declared type is itself a *server-chosen* string that two of those
    messages reproduce, so it goes through *scrub* before it is shown,
    exactly as the download path's display name does: a proxy or a WAF
    answering with a header built out of the request it refused is the
    same shape of leak from a different direction.

    Only what is *shown* is scrubbed. Whether the reply is JSON is decided
    on the type as the server declared it: a scrub that has to withhold
    the whole value would otherwise turn ``application/json; x=…`` into
    something that no longer says JSON, and a reply that parses perfectly
    well would be refused for what its header could not be allowed to
    print.
    """
    declared_type = (_header_value(response, "Content-Type") or "").strip()
    body = response.read(MAX_RESPONSE_BYTES + 1)
    if body is None:
        body = b""
    if len(body) > MAX_RESPONSE_BYTES:
        raise MoodleResponseError(
            f"Moodle's reply to '{wsfunction}' is larger than the "
            f"{MAX_RESPONSE_BYTES} byte limit for a web-service response, so "
            "it was discarded unread. Worsaga only ever requests metadata; a "
            "reply this size means the address is not a Moodle web-service "
            "endpoint."
        )

    lowered = declared_type.lower()
    if lowered and not any(hint in lowered for hint in _JSON_CONTENT_HINTS):
        raise MoodleResponseError(
            f"Moodle's reply to '{wsfunction}' declared content type "
            f"'{scrub(declared_type)}' ({len(body)} bytes), not JSON. A sign-in page "
            "or a proxy/captive-portal page is the usual cause; check the "
            "configured Moodle URL and that the token is still valid."
        )

    # Parsed inside the handler, refused after it. ``raise ... from None``
    # within the ``except`` block hid the parser's exception from a
    # traceback and did nothing else: it stayed reachable on
    # ``__context__``, and a ``JSONDecodeError`` keeps the whole document
    # it was given in ``doc`` — the very body this function promises is
    # never reproduced.
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError):
        pass
    declared = scrub(declared_type) if declared_type else "no content type"
    raise MoodleResponseError(
        f"Moodle's reply to '{wsfunction}' is not valid JSON "
        f"({len(body)} bytes, {declared}). The reply body is not "
        "reproduced here because it can contain anything."
    )


def _download_display_name(
    fileurl: str, *, scrub: Callable[..., str] = redact_server_text,
) -> str:
    """Return a token-free display name (URL path tail) for error text.

    The tail of a file URL's path is chosen by the **server**, and a
    Moodle can put a credential there: a file literally named after the
    token, or a tokenised file endpoint that carries one as a path
    segment. Dropping the query — which is all this used to do — leaves
    that untouched.

    It matters because this one string is the subject of every download
    failure message there is: each of the failures
    :meth:`MoodleClient.download_file` builds directly, the rate-limit
    refusal in :meth:`MoodleClient._issue_paced`, and the redirect
    refusal in :meth:`MoodleClient._refuse_redirect` — the last two
    because it is passed to :meth:`MoodleClient._issue` as *what*.
    :class:`DownloadError` promises its messages carry no token, and
    the CLI and MCP boundaries scrubbing them on the way out does not
    make that promise true — a caller using this module as the public
    Python API it is holds the raw exception and can log it.

    So the scrub happens here, where the untrusted value first becomes
    text, rather than at a boundary further out. *scrub* defaults to the
    process-wide registry (every :class:`~worsaga.config.MoodleConfig`
    registers its token when it is built); the client passes its own
    :meth:`MoodleClient._redact_token`, which knows this client's token
    whether or not anything registered it.

    The name is *shown* decoded once, which is what a person reading a
    URL expects — ``lecture%20notes.pdf`` is "lecture notes.pdf" — but it
    is *searched* at every depth. A tail written ``%2561%2562…`` decodes
    once to ``%61%62…``, which matches no spelling of anything and is a
    single decode away from the token. So *scrub* reads on down (see
    :func:`worsaga.redact.redact_server_text`): a credential in the name
    as shown is struck out in place, and one found only beneath it — or a
    name still changing when the reader stops — costs the whole name,
    which becomes ``(file)``. A name with nothing in it comes back
    exactly as it always did, so ``100%25.pdf`` is still "100%.pdf".

    A file URL the standard library will not parse has no tail to show,
    and its complaint is not worth repeating (it can quote the authority
    it rejected); that is ``(file)`` as well.
    """
    try:
        path = urllib.parse.urlparse(str(fileurl or "")).path
    except ValueError:
        return "(file)"
    tail = urllib.parse.unquote(path.rsplit("/", 1)[-1]) if path else ""
    return (scrub(tail, withheld="(file)") or "(file)") if tail else "(file)"


def _effective_origin(parsed: urllib.parse.ParseResult) -> tuple[str, str, int]:
    """Return ``(scheme, host, port)`` with a default port made explicit.

    The configured base URL is stored canonically, which drops an explicit
    ``:443``/``:80``, while a Moodle instance may still emit file URLs that
    carry one. Comparing raw netlocs would read that as a different origin
    and refuse the site's own downloads.
    """
    scheme = parsed.scheme.lower()
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, (parsed.hostname or "").lower(), port


# ─────────────────────────────────────────────────────────────────
# Redirect policy
#
# urllib follows redirects in the *opener*, not in the call, and its
# default opener follows them silently. Worsaga cannot afford that on
# either path it uses, so it opens everything through an opener that
# follows nothing and decides for itself. See the module docstring.
# ─────────────────────────────────────────────────────────────────

#: The 3xx statuses that mean "go here instead". Deliberately not the
#: whole 3xx range: 304 (not modified) and 305 (use proxy) are not
#: relocations, and are left to surface as ordinary HTTP failures.
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

#: How many redirects one download may follow. A site that offloads
#: ``pluginfile.php`` to an object store or a CDN normally spends one;
#: three leaves room for a bucket alias or a regional edge in front of it,
#: and stops a redirect loop from turning one download into unbounded
#: traffic against somebody else's host.
MAX_REDIRECTS = 3

#: The whole of what is said when a hop that was followed cannot be
#: reached. Fixed, because the transport's own account of the failure is
#: built around the address it was given, and that address is usually a
#: presigned one.
_FOLLOWED_HOP_UNREACHABLE = (
    "the address the download was redirected to could not be reached"
)

#: Query parameter names that carry a Moodle credential, whoever's it is.
_CREDENTIAL_PARAMS = frozenset({"token", "wstoken"})

#: Characters :mod:`http.client` refuses in a request URL — the C0 control
#: range, space, and DEL. Kept identical to its own
#: ``_contains_disallowed_url_pchar_re`` on purpose: a target carrying one
#: raises ``InvalidURL`` from inside the connection, and that exception's
#: message quotes the whole path and query. On a cross-host hop that is a
#: presigned bearer credential going to stderr. Matching the same set here
#: means the refusal happens while the destination is still sanitizable.
_DISALLOWED_URL_CHARS_RE = re.compile(r"[\x00-\x20\x7f]")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """A redirect handler that never looks at where a redirect points.

    Every ``http_error_30x`` entry point returns ``None`` — "not handled"
    — so the 3xx falls through to ``http_error_default`` and arrives as an
    :class:`urllib.error.HTTPError` that still carries the response
    headers, which is exactly what :meth:`MoodleClient._next_hop` needs in
    order to read ``Location`` and judge it before anything is fetched.

    Overriding :meth:`redirect_request` alone, which is all this used to
    do, is too late. The stock entry point parses ``Location`` *before* it
    asks whether to follow. A target it cannot parse leaves as a bare
    ``ValueError`` — one spelling of which quotes the authority, user-info
    included — and a scheme it does not like leaves as an ``HTTPError``
    whose message quotes the whole header. Either way the standard library
    had read a redirect target, judged it, and reported on it ahead of the
    only policy that is supposed to. So the entry points themselves are
    replaced, and the header reaches that policy as a string nobody has
    parsed.

    :meth:`redirect_request` still declines, for an entry point a later
    urllib might add: one this class does not know to replace would reach
    it, and must still not be followed.
    """

    def http_error_302(self, req, fp, code, msg, headers):
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = (
        http_error_302
    )

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


#: Built once, at import, and **never** installed globally.
#: ``urllib.request.install_opener`` would rewrite the redirect behaviour
#: of every other library sharing this process, which is not Worsaga's to
#: change; an opener held here binds the policy to this module alone.
_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def _open_url(req: urllib.request.Request, timeout: int = 30) -> Any:
    """Put one request on the wire, following nothing.

    The single seam between this module and the network: the one place the
    no-redirect opener is reached, and the one name a test replaces to
    fake transport. Every hop of a redirect chain comes back through here
    as its own call, so nothing reaches the network without passing the
    caller's own judgement first.
    """
    return _NO_REDIRECT_OPENER.open(req, timeout=timeout)


def _redirect_origin_label(url: str) -> str:
    """Return ``scheme://host[:port]`` for a redirect target, or ``""``.

    The only thing ever said about where a redirect pointed, and it is
    deliberately this little. The path, the query and the fragment are all
    text the *server* chose:

    - a cross-host target is routinely a presigned object-store or CDN
      URL whose *query is the credential* — an ``X-Amz-Signature`` and its
      expiry grant whoever holds them the read the redirect was offering,
      and carry no ``token``-ish name a redactor could recognise;
    - a path can carry Worsaga's own token percent-escaped to any depth,
      where no comparison of spellings finds it and one decode gives it
      back.

    The dependable defence against both is never to build them into the
    string, so reporting is reduced at construction rather than scrubbed
    afterwards.

    **Call this only for a target :func:`_unsafe_authority` has passed.**
    An authority that failed validation is one whose spelling cannot be
    trusted — a percent-encoded host is not the host that would be asked
    for, and user-info is a credential by definition — so the caller
    names no target at all in that case. This function still refuses the
    shapes it can see for itself, answering ``""`` rather than a label:
    an unparsable URL, a missing scheme or host, a ``%`` in the host, and
    anything that is not plain ASCII. The last is the same rule from
    another direction. A host spelled with, say, full-width digits is
    transcoded on its way to the resolver, so what would be printed is
    not what would be requested, and a scrub that reads spellings cannot
    vouch for it.

    The caller still passes the result through the token scrub, because a
    host label can *be* a token, written out plainly.
    """
    try:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return ""
    scheme = (parsed.scheme or "").lower()
    if not scheme or not host:
        return ""
    if "%" in host or not (scheme + host).isascii():
        return ""
    if ":" in host:
        # urlsplit strips the brackets from an IPv6 literal; without them
        # the port that follows cannot be told from the address.
        host = f"[{host}]"
    if port is not None:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def _ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Return *host* as an IP address, or ``None`` if it is a DNS name.

    Names are deliberately **not** resolved. A lookup here would make a
    security decision depend on an answer that can differ from the one the
    connection gets a moment later — the classic DNS-rebinding race — so
    it would buy the appearance of a guarantee and not the guarantee. The
    address rules below are therefore a best-effort defence against the
    literal forms of an SSRF target, and are documented as exactly that
    rather than dressed up as complete.
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


#: A host label that reads as a number: decimal, or ``0x`` hexadecimal.
#: (Octal is decimal digits with a leading zero, so it is covered.)
_NUMERIC_LABEL_RE = re.compile(r"0[xX][0-9A-Fa-f]*|[0-9]+")


def _is_an_address_in_disguise(host: str) -> bool:
    """Whether *host* would reach an address without being written as one.

    :func:`_ip_literal` recognises an address in its one canonical
    spelling, and the address-class rules run on what it returns. The
    operating system's resolver is more generous: it also reads
    ``2130706433``, ``0x7f.1``, ``0177.0.0.1`` and ``192.0.513`` as IPv4
    addresses, with the last number filling whatever bytes are left. To
    this module each of those is a DNS name it has no opinion about, and
    to the connection it is ``127.0.0.1`` or the like — so the check that
    refuses a loopback or metadata address never sees one.

    No public DNS name ends in a label that is a number, so a host whose
    last label is one is either a canonical address, which
    :func:`_ip_literal` has already taken, or one of these. The same goes
    for a host that contains a colon and is still not an IPv6 literal.
    """
    labels = host.split(".")
    if len(labels) > 1 and not labels[-1]:
        labels.pop()        # the root label a fully-qualified name ends in
    return ":" in host or bool(_NUMERIC_LABEL_RE.fullmatch(labels[-1]))


def _is_globally_routable(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """Whether an IP literal is a public internet address.

    Every class is named explicitly rather than trusting ``is_global``
    alone, because what ``is_global`` covers has changed between the
    Python versions this package supports. The v4 address embedded in a v6
    form is checked as well: ``::ffff:127.0.0.1`` is loopback in every
    sense that matters, and ``IPv6Address.is_loopback`` answers False for
    it.
    """
    candidates = [address]
    for attribute in ("ipv4_mapped", "sixtofour"):
        embedded = getattr(address, attribute, None)
        if embedded is not None:
            candidates.append(embedded)
    return all(
        candidate.is_global
        and not (
            candidate.is_loopback
            or candidate.is_private
            or candidate.is_link_local
            or candidate.is_reserved
            or candidate.is_multicast
            or candidate.is_unspecified
        )
        for candidate in candidates
    )


def _echoes_a_credential(
    url: str, readings: tuple[str, ...], token: str,
) -> bool:
    """Whether a redirect target would hand a credential to another host.

    *readings* is the target *url* as
    :func:`worsaga.redact.decoded_readings` returns it: as written, then
    under each further percent-decoding.

    Two independent rules, because they catch different mistakes:

    - a query parameter *named* ``token`` or ``wstoken``, whatever its
      value — a site or a proxy reflecting a credential parameter into the
      redirect it emits, regardless of whose credential it is;
    - this client's own token appearing anywhere in the target, in any of
      the spellings :func:`worsaga.redact.secret_forms` knows.

    The token rule runs against every reading of the whole target, not
    only the URL as written, because a percent-encoded spelling reaches
    the far end decoded either way — and against *all* of them rather
    than the first two, because a token escaped three times over is no
    further from the far end than one escaped twice. Whether the readings
    ever settled is the caller's question (:func:`_cross_host_refusal`);
    this judges what could be read. The host is compared once more in
    lower case: a host name means the same thing in any letter case, so
    the token written in capitals there is still the token, in the DNS
    query and the TLS handshake both.

    The name rule reads the query the way the far end will: split into
    fields *as written*, and only then each field's name decoded, to
    every depth. Decoding the whole target first and splitting what came
    out got this wrong in both directions. An escaped ``#`` in one value
    became a fragment delimiter and hid every parameter after it; and an
    escaped ``&token=`` deep inside a signed *value* — a download name, a
    return address — was taken for a parameter of its own, and a redirect
    to a real object store was refused for it.

    Either rule refuses the redirect outright. Stripping the offending
    parameter and following anyway was the obvious alternative and is
    worse: it turns a site's misconfiguration — or an injected
    ``Location`` — into a request Worsaga invented, aimed at a host that
    was already caught trying to take a credential.
    """
    forms = secret_forms(token) if token else ()
    for reading in readings:
        if any(form and form in reading for form in forms):
            return True
    try:
        target = urllib.parse.urlsplit(url)
        host = (target.hostname or "").lower()
    except ValueError:
        # Unreadable is not a target to reason about.
        return True
    if any(form and form.lower() in host for form in forms):
        return True
    # A semicolon separates fields for many servers as an ampersand does.
    for written in re.split(r"[&;]", target.query):
        # ``+`` read as a space and the edges trimmed, as the parsers at
        # the far end do. A name that decodes to something with a
        # delimiter of its own in it is judged piece by piece: no real
        # parameter name contains one, so nothing honest is lost.
        names, settled = decoded_readings(written.partition("=")[0], plus=True)
        if not settled:
            return True
        for name in names:
            if any(
                piece.strip().lower() in _CREDENTIAL_PARAMS
                for piece in re.split(r"[&=;]", name)
            ):
                return True
    return False


def _ascii_lowered(text: str) -> str:
    """Return *text* with its ASCII letters lower-cased and nothing else.

    ``str.lower`` folds across the ASCII boundary: the Kelvin sign
    becomes ``k``. For a comparison that exists to tell an ASCII host
    from one that only reads like it, that is the wrong tool.
    """
    return "".join(
        char.lower() if char.isascii() else char for char in text
    )


def _is_the_configured_authority(
    target: urllib.parse.SplitResult, port: int | None, known_site: str,
) -> bool:
    """Whether a non-ASCII authority is the configured site's own, exactly.

    Only a site that was itself configured under a non-ASCII name has
    one, and then it is that name, that scheme and that port: the origin
    every request this client makes already goes to. Anything else that
    is not plain ASCII is a different authority, whatever it folds to.
    """
    try:
        known = urllib.parse.urlsplit(known_site)
        known_port = known.port
    except ValueError:
        return False
    known_host = known.netloc
    if known_port is not None:
        known_host = known_host.rpartition(":")[0]
    if not known_host or known_host.isascii() or "@" in known_host:
        return False
    host = target.netloc if port is None else target.netloc.rpartition(":")[0]
    scheme = target.scheme.lower()
    if scheme != known.scheme.lower():
        return False
    if _ascii_lowered(host) != _ascii_lowered(known_host):
        return False
    default = 443 if scheme == "https" else 80
    return (default if port is None else port) == (
        default if known_port is None else known_port
    )


def _unsafe_authority(url: str, *, known_site: str = "") -> str | None:
    """Return why *url* must not be requested at all, or None.

    These rules hold for **every** hop, whatever origin it lands on,
    because they are about the request Worsaga would make rather than
    about the destination it would reach. Applying them only to cross-host
    hops was a real hole: a ``Location`` whose user-info hides the real
    authority behind a matching hostname
    (``https://elsewhere@moodle.example.org/…``) compares equal on origin
    and was followed with the token still in its query.

    The percent-escape rule is the load-bearing one.
    :class:`urllib.request.Request` **unquotes the authority** before
    :mod:`http.client` connects, so a policy that judges the URL as
    ``urlsplit`` parses it and a fetch that uses the decoded host are
    looking at two different hosts: ``https://127%2E0%2E0%2E1/`` passes an
    IP-literal check that never sees an IP literal. Every address-class
    and user-info rule here is bypassable that way. Refusing the whole
    shape is more durable than normalising it — no legitimate Moodle or
    CDN redirect needs an encoded authority, and the one arguable case, an
    IPv6 zone id, is link-local and refused on address class anyway.

    An authority that is not plain ASCII is the same problem by another
    route. The standard library transcodes such a host on its way to the
    resolver, the TLS handshake and the ``Host`` header, and the
    transcoding folds characters: a soft hyphen disappears, and
    superscript or full-width digits become ordinary ones. So a host
    spelled with them is one string to every rule here and a different
    host to the connection — the token rebuilt out of pieces no
    comparison matched, or ``127.0.0.1`` out of characters no address
    parser reads. A real internationalised host arrives in a redirect in
    its ASCII ``xn--`` form, so nothing honest needs the other spelling.
    The one exception is *known_site*, the configured base URL: when the
    site was itself configured under a non-ASCII name, that authority —
    the same scheme, the same spelling, the same port — is where every
    request this client makes already goes
    (:func:`_is_the_configured_authority`).
    """
    if _DISALLOWED_URL_CHARS_RE.search(url):
        # http.client raises InvalidURL on these, and its message quotes
        # the whole path and query — which on a cross-host hop is a
        # presigned bearer credential. Refused here so that never happens.
        return "the target contains control characters or spaces"
    try:
        target = urllib.parse.urlsplit(url)
        host = target.hostname
        port = target.port
    except ValueError:
        return "the target is not a usable URL"
    if "%" in target.netloc:
        return "the target's authority is percent-encoded"
    if "@" in target.netloc:
        return "the target carries user-info credentials"
    if not host:
        return "the target has no host"
    if port is not None and not 0 < port < 65536:
        return "the target has an invalid port"
    if not target.netloc.isascii() and not (
        known_site and _is_the_configured_authority(target, port, known_site)
    ):
        return "the target's host is not plain ASCII"
    return None


def _cross_host_refusal(url: str, token: str) -> str | None:
    """Return why *url* is an unsafe cross-host *destination*, or None.

    Only the rules that depend on where the hop lands. The rules about the
    request itself — encoded authority, user-info, control characters, a
    usable host and port — are :func:`_unsafe_authority`'s, and have
    already run for this hop whatever its origin. The returned reason is a
    fixed phrase and never quotes any part of the URL, so a caller can put
    it in a message without re-deriving what is safe to print.
    """
    try:
        target = urllib.parse.urlsplit(url)
        host = (target.hostname or "").lower()
    except ValueError:
        return "the target is not a usable URL"

    # https only. This rejects a downgrade to cleartext and, with it,
    # every non-HTTP scheme a Location could name.
    if target.scheme.lower() != "https":
        return "the target is not https"

    address = _ip_literal(host)
    if address is not None and not _is_globally_routable(address):
        return "the target is a non-routable IP address"
    if address is None and _is_an_address_in_disguise(host):
        return "the target's host is not a name or a plain IP address"

    readings, converged = decoded_readings(url)
    if converged and " " in token:
        # A token with a space in it is also spelled with ``+``, which
        # only the readings a query parser takes turn back into it.
        spaced, converged = decoded_readings(url, plus=True)
        readings += spaced[1:]
    if not converged:
        # Still changing after every pass the reader makes, so there is a
        # layer nobody has looked at — and "no credential was found" says
        # nothing about that layer. No real object store nests this deep.
        return (
            "the target is percent-encoded too deeply to be checked for a "
            "credential"
        )
    if _echoes_a_credential(url, readings, token):
        return "the target would echo an authentication credential"
    return None


class MoodleClient:
    """Read-only Moodle web-service client with enforced safeguards."""

    def __init__(self, config: MoodleConfig | None = None, **kwargs):
        """Create a client.

        Parameters
        ----------
        config : MoodleConfig, optional
            Pre-built config.  If omitted, ``MoodleConfig.load(**kwargs)``
            is called so you can pass ``url=``, ``token=``, ``creds_path=``
            etc. directly.
        """
        if config is None:
            config = MoodleConfig.load(**kwargs)
        self._config = config
        # The metadata fan-outs share one client across threads, so both
        # memos below are single-flight behind their own lock. The locks are
        # never held nested: identity resolution only ever calls site-info
        # (which carries no identity or course parameter), and the enrolment
        # memo only ever calls the course list.
        self._identity_lock = threading.Lock()
        self._site_info: dict | None = None
        self._userid: int | None = None
        self._enrolment_lock = threading.Lock()
        self._enrolled_ids: frozenset[int] | None = None
        self._listed_codes: dict[int, str] = {}

    @property
    def base_url(self) -> str:
        return self._config.url.rstrip("/")

    @property
    def userid(self) -> int:
        """The authenticated user's id, as the Moodle site itself reports it.

        Read from ``core_webservice_get_site_info`` the first time an
        identity-bearing value is needed, then memoised for the life of the
        client — at most one extra request per client instance (in practice
        one per command), the same call the official Moodle app makes at
        startup.

        A configured ``userid`` (constructor, ``WORSAGA_USERID``, or the
        credentials file) is only a hint. If it disagrees with the site, the
        site wins and one warning names both values; the configured value is
        never sent on the wire. A token whose real owner differs from the
        configured id therefore still reads only its own data. If site-info
        cannot be fetched the triggering call fails — there is no fallback
        to the unverified hint.
        """
        with self._identity_lock:
            if self._userid is None:
                # Captured at fetch time inside _site_info_locked, so the
                # value never depends on the payload staying unmodified.
                self._site_info_locked()
            if self._userid is None:
                raise MoodleScopeError(
                    "BLOCKED: Moodle did not report an authenticated user id "
                    "for this token, so Worsaga cannot establish whose data a "
                    "request would read. This call has been prevented."
                )
            return self._userid

    def _redact_token(self, text: str, *, withheld: str = REDACTED) -> str:
        """Replace this client's token with ``***`` in server-supplied text.

        Applied wherever a string the server chose becomes part of a
        message: a Moodle error payload, a declared content type, a file
        name, the reason a transport failure gives. Delegates to
        :func:`worsaga.redact.redact_server_text`, which applies the two
        rules the CLI and MCP output boundaries use, so all three agree on
        what a secret looks like: this client's token in any of its
        encoded spellings, *and* any ``token``-ish query parameter
        regardless of whose credential it is — a proxy quoting the request
        back can echo either.

        Those rules are run on the text as written and on every
        percent-decoded reading beneath it. A match as written is replaced
        in place; one that only decoding reveals cannot be cut out of the
        text as written, so the whole string becomes *withheld* instead.
        """
        return redact_server_text(
            text, secrets=(self._config.token,), withheld=withheld,
        )

    @property
    def verified_userid(self) -> int | None:
        """The verified user id if it is already known, else ``None``.

        Never makes a request — unlike :attr:`userid`, which fetches on
        first use. Read paths that promise not to contact Moodle (the
        local text search) use this to apply the account-binding check
        when the identity happens to be known already, and to skip it
        silently when it is not.
        """
        with self._identity_lock:
            return self._userid

    def site_info(self) -> dict:
        """Return a copy of this client's ``core_webservice_get_site_info``.

        Fetched at most once per client instance and shared between the
        identity check and the connection-info/doctor surfaces, so a client
        never makes the call twice. Failures are not memoised.

        The return value is a deep copy: the memoised payload is the client's
        own record of who it is authenticated as, and handing out a mutable
        reference to it would let a caller rewrite the identity used for
        every later request.
        """
        with self._identity_lock:
            return copy.deepcopy(self._site_info_locked())

    def _site_info_locked(self) -> dict:
        """Fetch-and-memoise site info. Caller must hold ``_identity_lock``."""
        if self._site_info is None:
            result = self._call("core_webservice_get_site_info", {}, internal=True)
            self._site_info = result if isinstance(result, dict) else {}
            self._capture_userid(self._site_info)
        return self._site_info

    def _capture_userid(self, info: dict) -> None:
        """Record the site's user id at fetch time, before it is exposed.

        Deliberately silent when the payload carries no usable id: the
        connection check reports a site fine without one, while any call
        that actually needs an identity raises from :attr:`userid`.
        """
        try:
            verified = int(info.get("userid") or 0)
        except (TypeError, ValueError):
            return
        if verified <= 0:
            return
        configured = self._config.userid
        if configured and configured != verified:
            logger.warning(
                "Configured Moodle user id %s does not match the "
                "authenticated user id %s reported by the site; using "
                "the site's value (%s).",
                configured, verified, verified,
            )
        self._userid = verified

    def enrolled_course_ids(self) -> frozenset[int]:
        """Return the ids of the courses the authenticated user is enrolled in.

        Memoised per client instance, and refreshed by every explicit
        :meth:`get_courses` call — so a long-running ``watch`` picks up a new
        enrolment on its next cycle, while the many course-scoped reads
        inside one command pay nothing for the check.
        """
        with self._enrolment_lock:
            if self._enrolled_ids is None:
                self._enrolled_ids = _course_id_set(self._fetch_courses())
            return self._enrolled_ids

    def listed_course_code(self, course_id: int | str) -> str:
        """Return the short code the last course list gave *course_id*, or "".

        For wording a message about a course (:func:`worsaga.courses.
        course_label`). From memory only: a message is no reason to ask
        the site again.
        """
        return self._listed_codes.get(_as_course_id(course_id), "")

    def _require_enrolled(self, *course_ids: int | str) -> None:
        """Refuse a course-scoped read aimed outside the enrolment set.

        Runs before the request is built, so a course id this account is not
        enrolled in never reaches Moodle — not as a speculative probe, and
        not as a fabricated local record either.
        """
        enrolled = self.enrolled_course_ids()
        for course_id in course_ids:
            if _as_course_id(course_id) not in enrolled:
                raise CourseNotFoundError(course_id)

    def _issue(
        self,
        req: urllib.request.Request,
        *,
        read_fn: Callable[[Any], Any],
        what: str,
        timeout: int = 30,
        follow_redirects: bool = False,
    ) -> Any:
        """Issue one logical request — and its redirects — under this
        origin's rate coordinator.

        The single place every request Worsaga makes goes through — the
        web-service dispatcher and :meth:`download_file` both — so the
        pacing, the two-in-flight ceiling, and the backpressure rules hold
        for all of them and cannot be forgotten at one call site.

        A 3xx arrives here as an :class:`urllib.error.HTTPError`, because
        the opener behind :func:`_open_url` follows nothing. Each one is
        handed to :meth:`_next_hop`, which either returns the request for
        the next hop or refuses. ``follow_redirects`` defaults to
        **False**: a call site gets the safe behaviour without asking for
        it, and only :meth:`download_file` — the one path where a redirect
        is a normal answer from a real Moodle site — opts in.

        Every hop is a full turn of this loop, so every hop takes its own
        paced slot rather than riding in on the first one's. That is
        deliberate politeness: three hops are three requests, and the
        coordinator should see them as three. They are all paced under the
        *base* origin's coordinator even when a hop lands on a CDN —
        conservative in the safe direction, and it keeps one download from
        splitting itself across two rate budgets.

        The hop counter is kept apart from the retry ``attempt`` counter
        in :meth:`_issue_paced`: a site that answers 429 twice and then
        redirects has spent no hops, and a chain of three redirects has
        spent no retries. Mixing them would let one budget silently
        consume the other.

        ``read_fn`` consumes the response *inside* the slot, so the slot is
        held for exactly as long as the wire is busy. Anything it raises
        propagates unchanged.
        """
        coordinator = coordinator_for(self.base_url)
        followed = 0
        while True:
            phrase: str | None = None
            unreachable = False
            try:
                return self._issue_paced(
                    req,
                    read_fn=read_fn,
                    what=what,
                    timeout=timeout,
                    coordinator=coordinator,
                )
            except urllib.error.HTTPError as exc:
                # Every 3xx, not only the five that relocate. The
                # web-service path must refuse them all structurally, and
                # the download path must report the rest as a broken reply
                # rather than letting a raw HTTPError out. _next_hop makes
                # that split; this only decides what it gets to see.
                status = exc.code
                if 300 <= status < 400:
                    location = _header_value(exc, "Location")
                else:
                    # The reason phrase is the first text a server gets
                    # to choose, and it is the whole of what this
                    # exception says when a caller prints it.
                    phrase = self._redact_token(str(exc.msg or ""))
                current_url = req.full_url
                _close_quietly(exc)
            except urllib.error.URLError:
                # The first request goes to the configured site, and what
                # the transport says of it is how a user tells a mistyped
                # address from a dead network: it leaves as it came.
                #
                # A hop that was *followed* goes wherever a redirect said,
                # which is usually a presigned address, and the transport
                # builds its complaint around what it was asked for. A
                # proxy refusing the tunnel answers with a line of its own
                # choosing and that line becomes the reason; a certificate
                # failure names the host. None of it is this client's to
                # repeat, so none of it is kept.
                if not followed:
                    raise
                unreachable = True
            # Deliberately *outside* the handler. Everything below can
            # raise, and inside an ``except`` block Python would attach the
            # HTTPError as the new exception's context — an object whose
            # ``url`` is the authenticated request URL, token and all.
            # Once the handler has exited there is no context to attach.
            if unreachable:
                raise urllib.error.URLError(_FOLLOWED_HOP_UNREACHABLE)
            if phrase is not None:
                # Any other status leaves as the type and the code every
                # caller classifies on — but as a new object. The one
                # urllib raised *is* the response: its headers, its body
                # through ``read()``, the unscrubbed phrase on ``fp`` and
                # the full request URL all hang off it, and a caller that
                # chains it carries them along. Cleaning its message
                # cleaned what it prints and left the rest attached.
                raise urllib.error.HTTPError(
                    self._redact_token(
                        _redirect_origin_label(current_url), withheld="",
                    ),
                    status,
                    phrase,
                    http.client.HTTPMessage(),
                    io.BytesIO(),
                )
            req = self._next_hop(
                current_url,
                location,
                status=status,
                what=what,
                followed=followed,
                follow_redirects=follow_redirects,
            )
            followed += 1

    def _issue_paced(
        self,
        req: urllib.request.Request,
        *,
        read_fn: Callable[[Any], Any],
        what: str,
        timeout: int,
        coordinator: OriginCoordinator,
    ) -> Any:
        """Put one hop on the wire, riding out the site's own backpressure.

        On HTTP 429/503 the coordinator records a cooldown for the *whole
        origin* (honouring ``Retry-After`` when the server sent one) and
        the request is retried by re-entering the slot, which sits that
        cooldown out. Retries stop at :data:`~worsaga.ratelimit.MAX_ATTEMPTS`
        attempts or when the origin's shared retry budget is spent —
        whichever comes first — and then raise
        :class:`MoodleRateLimitedError`. There is no tight retry: every
        retry waits.

        **A unit of the shared budget is spent only when it will actually
        fund a retry.** The attempt cap is checked first, so the attempt
        that gives up takes nothing: it was never going to retry, whatever
        the budget said. Spending it there was a real cost under fan-out —
        every worker meeting a hard limit charged the origin one retry
        nobody made, and the budget the next request found was smaller
        than the documented one.

        **The cooldown is installed before the in-flight slot is given
        back.** Releasing first left a window in which a queued worker
        could take the slot, see no cooldown, and go straight onto a wire
        the server had just asked to be left alone — precisely the
        stampede the coordinator exists to prevent. Everything that
        decides whether to *retry* (the shared budget, the attempt count,
        the wait itself) happens after the slot is released, so a
        backing-off request never occupies one.

        The coordinator is passed in rather than looked up, so every hop of
        a redirect chain is paced by the one the caller chose.
        """
        attempt = 0
        while True:
            attempt += 1
            with coordinator.request_slot():
                try:
                    with _open_url(req, timeout=timeout) as response:
                        return read_fn(response)
                except urllib.error.HTTPError as exc:
                    if exc.code not in BACKPRESSURE_STATUSES:
                        raise
                    status = exc.code
                    retry_after = _header_value(exc, "Retry-After")
                    _close_quietly(exc)
                    # Still inside the slot: the cooldown exists before any
                    # waiting worker can be admitted.
                    delay, source = coordinator.note_backpressure(
                        retry_after=retry_after, attempt=attempt,
                    )

            # Attempts first, and the budget only if a retry is still on
            # the table. Taking it unconditionally meant the attempt that
            # gives up — the one that will not retry whatever the budget
            # says — still spent a unit of the origin's shared allowance.
            # Under fan-out that drained it early and made later requests
            # fail sooner than the documented budget allows: N workers
            # each meeting a hard limit burned N retries nobody used.
            reason: str | None = None
            if attempt >= MAX_ATTEMPTS:
                reason = f"{attempt} attempt(s)"
            elif not coordinator.take_retry_budget():
                reason = "the shared retry budget for this site"
            if reason is not None:
                raise MoodleRateLimitedError(
                    f"Moodle answered HTTP {status} (rate limited) for "
                    f"{what} and Worsaga gave up after {reason}. The site "
                    "is asking for fewer requests; try again later.",
                    status=status,
                    retry_after=delay,
                ) from None
            # The origin, not the configured URL: a base URL may have a
            # path, and a path is where a token pasted into the wrong
            # prompt ends up, behind escapes no log filter reads.
            logger.warning(
                "%s answered HTTP %s for %s; waiting %.1fs (%s) before "
                "attempt %d of %d.",
                self._redact_token(
                    _redirect_origin_label(self.base_url), withheld="",
                ) or "The site",
                status, what, delay, source,
                attempt + 1, MAX_ATTEMPTS,
            )

    def _next_hop(
        self,
        current_url: str,
        location: str | None,
        *,
        status: int,
        what: str,
        followed: int,
        follow_redirects: bool,
    ) -> urllib.request.Request:
        """Judge one redirect and return the request for the next hop.

        The graded policy, in the order it is applied:

        1. A 3xx outside :data:`REDIRECT_STATUSES` on the download path —
           not a relocation at all, so a *network*-class failure.
        2. No ``Location`` (or one that is not a usable URL) — nothing to
           follow, and the same broken-reply treatment.
        3. ``follow_redirects`` is False — the web-service path, where
           **every** 3xx is a misconfiguration, not only the five that
           relocate. Refused with the status and the destination's
           origin, and nothing is fetched.
        4. More than :data:`MAX_REDIRECTS` hops — refused.
        5. :func:`_unsafe_authority`, for **every** hop whatever its
           origin: these are rules about the request Worsaga would make,
           and a same-origin target can carry a hostile authority just as
           easily as a cross-host one.
        6. **Same origin as the configured Moodle site** — followed
           exactly as the site wrote it, query and all. A token echoed
           back to the origin that issued it is where the token already
           belongs, and rewriting the URL would break the ordinary case of
           a site relocating its own file endpoint.
        7. **Any other host** — followed only if every condition in
           :func:`_cross_host_refusal` holds. When it is followed, the
           ``Location`` is used *verbatim*: an object store's presigned
           signature parameters are what make the URL work at all, and a
           client that tidied the query would break every Moodle site that
           offloads ``pluginfile.php`` to S3 or a CDN.
        8. Finally the built request is reconciled against what was
           judged, so the two can never be different hosts.

        What a refusal may say about the destination is settled once,
        ahead of every refusal from step 3 on: its origin, from
        :func:`_redirect_origin_label`, when :func:`_unsafe_authority`
        passed the target — and nothing at all when it did not. The
        verdict of step 5 is therefore taken before steps 3 and 4 are
        applied, though they still refuse first.

        The hop request is built fresh, carrying nothing but the
        User-Agent. Worsaga's token is never re-attached to a redirect
        target, and there is no cookie jar and no Authorization header
        anywhere in this client to forget to strip.
        """
        # A 3xx this client does not follow. Only reachable on the download
        # path: the web-service path refuses every 3xx below, whatever it
        # is. 300 with no choice made, 304 answering a conditional request
        # Worsaga never sends, 305, 306 — none is a relocation, so this is
        # a broken reply rather than a refused destination.
        if follow_redirects and status not in REDIRECT_STATUSES:
            self._refuse_redirect(
                what,
                status=status,
                target="",
                reason="it is not one of the relocation statuses Worsaga follows",
                download_code="network",
            )

        if not (location or "").strip():
            self._refuse_redirect(
                what,
                status=status,
                target="",
                reason="the reply carried no Location header",
                download_code="network",
            )

        # Joined inside the handler, refused after it. ``urlsplit``'s own
        # complaint can quote the authority it rejected, user-info and
        # all, and an exception raised from within the ``except`` block
        # would carry that ``ValueError`` along as its ``__context__``.
        #
        # A target that is already absolute is taken exactly as written
        # and only a relative one is joined: joining re-assembles the URL
        # from its parsed parts, which silently drops an empty ``;`` or
        # ``?`` — and on a presigned target the signature was computed
        # over the path that had it.
        target_url: str | None
        try:
            written = location.strip()
            parts = urllib.parse.urlsplit(written)
            if parts.scheme and parts.netloc:
                target_url = written
            else:
                target_url = urllib.parse.urljoin(current_url, written)
        except ValueError:
            target_url = None
        if target_url is None:
            self._refuse_redirect(
                what,
                status=status,
                target="",
                reason="the Location header is not a usable URL",
                download_code="network",
            )

        # Authority rules, for every hop. They are about the request
        # Worsaga would make, not about where it would land, so the
        # same-origin branch needs them just as much — see
        # :func:`_unsafe_authority` for the hole that left. Judged here,
        # ahead of the two refusals below that do not depend on it,
        # because the verdict also decides what any refusal may print.
        authority_problem = _unsafe_authority(
            target_url, known_site=self.base_url,
        )

        # The destination's origin, once, and only for an authority that
        # passed: nothing else about the target is allowed into a message
        # or a log line from now on. A target whose authority failed is
        # not named at all — its spelling is the thing that was refused.
        target = (
            self._redact_token(_redirect_origin_label(target_url), withheld="")
            if authority_problem is None
            else ""
        )

        if not follow_redirects:
            self._refuse_redirect(
                what,
                status=status,
                target=target,
                reason=(
                    "a web-service call must not be redirected, so the "
                    "configured Moodle URL is wrong or something is "
                    "standing in front of the API"
                ),
            )

        if followed >= MAX_REDIRECTS:
            self._refuse_redirect(
                what,
                status=status,
                target=target,
                reason=f"more than {MAX_REDIRECTS} redirects were followed",
            )

        if authority_problem is not None:
            self._refuse_redirect(
                what, status=status, target="", reason=authority_problem,
            )

        try:
            same_origin = _effective_origin(
                urllib.parse.urlparse(target_url)
            ) == _effective_origin(urllib.parse.urlparse(self.base_url))
        except ValueError:
            same_origin = False

        if not same_origin:
            refusal = _cross_host_refusal(target_url, self._config.token)
            if refusal is not None:
                self._refuse_redirect(
                    what, status=status, target=target, reason=refusal,
                )

        hop = urllib.request.Request(
            target_url, headers={"User-Agent": _user_agent()},
        )

        # Reconciliation. Everything above judged the URL as ``urlsplit``
        # reads it; what actually goes on the wire is ``Request.host``,
        # which urllib derives separately and unquotes. Refusing encoded
        # authorities already closes the gap that is known about, but this
        # closes the *class*: if the two ever disagree — because a future
        # urllib normalises something else, or because a spelling nobody
        # anticipated splits differently — the hop is refused rather than
        # fetched. "We judge exactly what we will fetch" becomes a property
        # the code enforces instead of a claim this docstring makes.
        #
        # No destination is named: reaching this line means the rules
        # above were wrong about this authority, so their verdict is not
        # what should decide that it is safe to print.
        if (hop.host or "") != urllib.parse.urlsplit(target_url).netloc:
            self._refuse_redirect(
                what,
                status=status,
                target="",
                reason=(
                    "the authority the request would use is not the one "
                    "that was checked"
                ),
            )
        return hop

    def _refuse_redirect(
        self,
        what: str,
        *,
        status: int,
        target: str,
        reason: str,
        download_code: str = "redirect",
    ) -> NoReturn:
        """Report and raise one sanitized redirect refusal.

        The single place a refusal becomes text, so the log line and the
        exception cannot drift apart and there is exactly one construction
        site to audit for what it may contain. *target* is the
        destination's origin from :func:`_redirect_origin_label` — or
        empty, when there is no destination that may be named — and
        *reason* is a fixed phrase that quotes no part of the URL.
        Together they are the whole of what is ever said about a
        destination Worsaga would not visit.

        Warned rather than kept silent: a site whose downloads are being
        refused needs the refusal to be visible to whoever can fix it, and
        a message built to be safe to paste is a message worth logging.
        """
        where = f" to {target}" if target else ""
        message = (
            f"Worsaga did not follow the HTTP {status} answer for "
            f"{what}{where}: {reason}."
        )
        logger.warning("%s", message)
        raise MoodleRedirectError(
            message, status=status, target=target, download_code=download_code,
        )

    def call(self, wsfunction: str, **params) -> dict | list:
        """Call a Moodle web-service function (read-only only).

        Raises MoodleWriteAttemptError if the function is not on the
        allowlist, matches a blocked pattern, or is internal to this client;
        MoodleParameterError if it carries a request parameter the function's
        policy does not list; MoodleScopeError if it names a user other than
        the authenticated one; and CourseNotFoundError if it names a course
        this user is not enrolled in. Every check runs before any request is
        built.
        """
        return self._call(wsfunction, params)

    def _call(
        self, wsfunction: str, params: dict, *, internal: bool = False,
    ) -> dict | list:
        """Run every safety check, then issue the request.

        The checks are ordered so a call that is structurally wrong costs no
        network at all: the parameter policy is settled first, and only then
        do the scope rules resolve the values they need. The one call that
        does go out ahead of a refusal is site-info, when a function's *own*
        identity parameter has to be compared against the authenticated user
        — that request is the identity mechanism itself, not the widened
        request being judged.
        """
        fn = wsfunction.lower()

        # 1. Blocked patterns first (belt-and-suspenders)
        for pattern in BLOCKED_PATTERNS:
            if pattern in fn:
                raise MoodleWriteAttemptError(
                    f"BLOCKED: '{wsfunction}' matches blocked pattern '{pattern}'. "
                    f"Moodle is read-only. This call has been prevented."
                )

        # 2. Allowlist
        policy = ALLOWED_FUNCTION_POLICIES.get(wsfunction)
        if policy is None:
            raise MoodleWriteAttemptError(
                f"BLOCKED: '{wsfunction}' is not on the Moodle read-only allowlist. "
                f"To add it, verify it is read-only and add it to ALLOWED_FUNCTIONS."
            )

        # 3. Exposure. A policy marked ``exposed: False`` is an internal
        # mechanism of this client, not part of the surface a caller drives.
        if not internal and not policy["exposed"]:
            instead = INTERNAL_FUNCTION_ALTERNATIVES.get(wsfunction)
            raise MoodleWriteAttemptError(
                f"BLOCKED: '{wsfunction}' is internal to Worsaga's Moodle "
                "client and is not callable through call()."
                + (f" Use {instead}." if instead else "")
            )

        # 4. Parameter policy. Only the arguments the wrapper for this
        # function actually needs may go on the wire — including identity
        # arguments the function accepts but Worsaga never sends, which are
        # refused here whatever value they carry, with no network touched.
        _refuse_unknown_params(wsfunction, {
            key for key in params
            if _param_base_name(key) not in policy["params"]
        })

        # 5. Self-scope. Checked against whatever the caller passed, then
        # filled in below when it was omitted, so the wire parameters always
        # name the authenticated user. The verified id is only resolved for
        # a function that carries an identity parameter — site-info carries
        # none, which is what keeps verification from re-entering itself.
        identity_keys = [key for key in params if key in IDENTITY_PARAMS]
        scoped_param = SELF_SCOPED_PARAMS.get(wsfunction)
        userid = self.userid if (identity_keys or scoped_param) else 0
        for key in identity_keys:
            if str(params[key]) != str(userid):
                raise MoodleScopeError(
                    f"BLOCKED: '{wsfunction}' was called with "
                    f"{key}={params[key]}, which is not the authenticated "
                    f"user ({userid}). Worsaga only ever reads the "
                    "authenticated user's own data. This call has been "
                    "prevented."
                )

        # 6. Course scope, at the dispatcher rather than only in the
        # wrappers, so a raw call() cannot aim a course-bearing function at a
        # course this user is not enrolled in. No recursion: the enrolment
        # list itself comes from a function with no course parameter.
        if not internal:
            course_params = policy.get("course_params")
            if course_params:
                self._require_enrolled(*(
                    value for key, value in params.items()
                    if _param_base_name(key) in course_params
                ))

        if scoped_param is not None:
            params.setdefault(scoped_param, userid)

        # 7. Make the request, paced by this origin's rate coordinator.
        params.update({
            "wstoken": self._config.token,
            "moodlewsrestformat": "json",
            "wsfunction": wsfunction,
        })
        data = urllib.parse.urlencode(params).encode()
        url = f"{self.base_url}/webservice/rest/server.php"
        req = urllib.request.Request(
            url, data=data, headers={"User-Agent": _user_agent()},
        )
        # Three families the standard library raises with text of its
        # own, built around what it was handed. Nothing above this method
        # expects the first two, so each used to leave as a bare exception
        # with that text intact:
        #
        # - ``http.client.HTTPException``: a reply that is not HTTP.
        #   ``BadStatusLine`` *is* the line the server sent, and
        #   ``UnknownProtocol`` the version it claimed.
        # - ``ValueError``: something in the exchange that would not parse
        #   or encode — a URL, most often, and one spelling of the
        #   complaint quotes its authority, user-info included.
        #
        # The third is one callers do expect and classify on, so it is
        # replaced only when it has to be:
        #
        # - ``urllib.error.URLError``, when its ``reason`` holds text a
        #   server wrote. A proxy refusing the tunnel answers with a
        #   status line of its own choosing, and that line is the reason.
        #   Only then: an ordinary reason is a socket or TLS error object
        #   callers classify on, and it leaves exactly as it came.
        #
        # Recorded in the handler and raised after it, so the original is
        # not carried along on ``__context__`` either.
        unusable: str | None = None
        unreachable: str | None = None
        try:
            result = self._issue(
                req,
                read_fn=lambda response: _read_json_response(
                    response, wsfunction, scrub=self._redact_token,
                ),
                what=wsfunction,
            )
        except urllib.error.HTTPError:
            # Already rebuilt, scrubbed, by :meth:`_issue`.
            raise
        except urllib.error.URLError as exc:
            reason = str(getattr(exc, "reason", ""))
            unreachable = self._redact_token(reason)
            if unreachable == reason:
                raise
        except http.client.HTTPException as exc:
            if isinstance(exc, OSError):
                # ``RemoteDisconnected`` is this *and* a connection reset.
                # It says, in fixed words, that the far end hung up, and
                # every caller already classifies it as the connection
                # failure it is.
                raise
            unusable = "the reply was not usable HTTP"
        except ValueError:
            unusable = "part of the exchange could not be parsed"
        if unusable is not None:
            raise MoodleResponseError(
                f"The request for '{wsfunction}' could not be completed: "
                f"{unusable}. The failure text is not reproduced here "
                "because it can quote what the server sent or the URL that "
                "was requested."
            )
        if unreachable is not None:
            raise urllib.error.URLError(unreachable)

        if isinstance(result, dict) and "exception" in result:
            errorcode = self._redact_token(str(result.get("errorcode") or ""))
            said = result.get("message")
            if isinstance(said, str) and said.strip():
                message = self._redact_token(said)
            else:
                # Never the reply itself in its place. The rest of an
                # error object is ``debuginfo``, a stack trace and whatever
                # else the site attaches, none of it written to be shown.
                message = "the site gave no message with the error"
                if errorcode:
                    message += f" (error code '{errorcode}')"
            if errorcode.lower() in SERVICE_DISABLED_ERRORCODES:
                # Raised as its own type here, at the one place Moodle's
                # errorcode is still in hand, so every surface downstream
                # gets the considered wording without re-deriving it from
                # a message the site may have localised.
                raise MoodleServiceDisabledError(errorcode=errorcode)
            raise MoodleRequestError(
                "Moodle API error: " + message, errorcode=errorcode,
            )

        return result

    # ── Convenience read-only methods ──────────────────────────────

    def get_courses(self) -> list[dict]:
        """Return all courses the authenticated user is enrolled in.

        Also refreshes the enrolment memo every course-scoped read is
        checked against, so a long-running loop that re-lists courses each
        cycle keeps its scope boundary current.

        The fetch and the commit happen under one lock. Committing outside it
        would let two concurrent refreshes land out of order and an older
        answer overwrite a newer one — which, for a course that had just been
        revoked, would re-authorise it.
        """
        with self._enrolment_lock:
            courses = self._fetch_courses()
            self._enrolled_ids = _course_id_set(courses)
            return courses

    def _fetch_courses(self) -> list[dict]:
        """Fetch the enrolled-course list; raise if the reply is not one.

        Moodle answers with a list, empty for an account with no courses.
        Anything else used to be read as that empty list, and then a sync
        recorded every course-scoped category as holding nothing, a
        baseline the next good reply was compared with, and every course
        was out of scope for the rest of the command.
        """
        result = self.call("core_enrol_get_users_courses")
        if not isinstance(result, list):
            raise MoodleResponseError(
                "Moodle's reply to 'core_enrol_get_users_courses' was not a "
                "list of courses, so it was not read as an enrolment in none."
            )
        # Every reader keys a course by its id and passes over one without
        # it, so a member with none was the same as no course at all: a
        # list of nothing but such members synced every category empty.
        unnamed = sum(
            1 for course in result
            if not isinstance(course, dict)
            or _listed_course_id(course.get("id")) is None
        )
        if unnamed:
            raise MoodleResponseError(
                "Moodle's reply to 'core_enrol_get_users_courses' listed "
                f"{unnamed} of its {len(result)} courses with no id that "
                "names a course, so the list was not read as complete."
            )
        # An id sent as digits is read here, once, as the number it names.
        # The index, the resolver and the sync's enrolment accounting all
        # compare a course's id with ``==`` against a number, and "7" is
        # not 7 to them: the course was listed and then not found, and the
        # list was not taken as the whole enrolment. A course so spelt is
        # copied rather than changed, so the reply itself is left as sent.
        courses = [
            course if isinstance(course["id"], int)
            else {**course, "id": _listed_course_id(course["id"])}
            for course in result
        ]
        self._listed_codes = {
            course["id"]: str(course.get("shortname") or "")
            for course in courses
        }
        return courses

    def get_assignments(self, course_id: int) -> dict:
        """Return assignments for a single course."""
        self._require_enrolled(course_id)
        return self.call("mod_assign_get_assignments", **{"courseids[0]": course_id})

    def get_assignments_by_courses(self, course_ids: list[int]) -> dict:
        """Return assignments for the given courses in one batched call.

        Uses the array form of ``mod_assign_get_assignments`` to avoid the
        N round-trips of calling :meth:`get_assignments` per course.
        """
        if not course_ids:
            return {"courses": []}
        self._require_enrolled(*course_ids)
        params = {f"courseids[{i}]": cid for i, cid in enumerate(course_ids)}
        return self.call("mod_assign_get_assignments", **params)

    def _get_assignment_submission_status(self, assignment_id: int) -> dict:
        """Return submission status for one assignment.

        Private, and *assignment_id* is taken on trust: it is not checked
        against anything here, because finding out which course an
        assignment belongs to would cost a request of its own. It must be
        an id a course-scoped listing returned
        (:meth:`get_assignments_by_courses`). That is what
        :func:`worsaga.assignments.get_assignments` does, and that function
        and :func:`worsaga.assignments.get_assignment_status` are the public
        way to this data. :meth:`call` refuses the function by name.

        Raises :class:`AssignmentNotFoundError` when Moodle reports the
        assignment id does not exist, so callers get a friendly,
        classifiable failure instead of raw DB wording.
        """
        try:
            return self._call(
                "mod_assign_get_submission_status",
                {"assignid": assignment_id},
                internal=True,
            )
        except MoodleRequestError as exc:
            if _is_missing_record_error(exc):
                raise AssignmentNotFoundError(assignment_id) from None
            raise

    def get_user_grade_items(self, course_id: int) -> dict:
        """Return the authenticated user's gradebook items for a course.

        Self-only by construction: there is no user-id parameter, so no
        caller can aim this at another student even with a token that
        carries teacher capabilities.

        Raises :class:`CourseNotFoundError` when the course is not one the
        authenticated user is enrolled in (checked before the request), or
        when Moodle reports the id does not exist for this user.
        """
        self._require_enrolled(course_id)
        try:
            return self.call(
                "gradereport_user_get_grade_items",
                courseid=course_id,
            )
        except MoodleRequestError as exc:
            if _is_missing_record_error(exc):
                raise CourseNotFoundError(course_id) from None
            raise

    def get_quizzes(self, course_ids: list[int] | None = None) -> dict:
        """Return quizzes for the given courses (or all enrolled courses)."""
        if course_ids is None:
            course_ids = [c["id"] for c in self.get_courses()]
        else:
            self._require_enrolled(*course_ids)
        params = {f"courseids[{i}]": cid for i, cid in enumerate(course_ids)}
        return self.call("mod_quiz_get_quizzes_by_courses", **params)

    def get_course_contents(self, course_id: int) -> list[dict]:
        """Return all sections (with modules) for a course.

        Raises :class:`CourseNotFoundError` when the course is not one the
        authenticated user is enrolled in (checked before the request), or
        when Moodle reports the id does not exist, so callers get a
        friendly, classifiable failure instead of raw DB wording.
        """
        self._require_enrolled(course_id)
        try:
            return self.call("core_course_get_contents", courseid=course_id)
        except MoodleRequestError as exc:
            if _is_missing_record_error(exc):
                raise CourseNotFoundError(course_id) from None
            raise

    def get_forums_by_courses(self, course_ids: list[int]) -> dict:
        """Return forums for the given courses.

        Moodle answers with a list, which is returned under ``forums``.
        Anything else is passed on as it came, never as an empty listing:
        whether it is one is for :func:`worsaga.forums.listed_forums` to
        judge, and ``null`` or a number is not.
        """
        if not course_ids:
            return {"forums": []}
        self._require_enrolled(*course_ids)
        params = {f"courseids[{i}]": cid for i, cid in enumerate(course_ids)}
        result = self.call("mod_forum_get_forums_by_courses", **params)
        if isinstance(result, dict):
            return result
        return {"forums": result}

    def _get_forum_discussions(self, forum_id: int) -> dict:
        """Return discussions for a forum without marking it viewed.

        Private, and *forum_id* is taken on trust: it is not checked
        against anything here, because finding out which course a forum
        belongs to would cost a request of its own. It must be an id a
        course-scoped listing returned (:meth:`get_forums_by_courses`).
        :func:`worsaga.forums.get_forum_discussions` and
        :func:`worsaga.forums.get_latest_updates` do exactly that and are
        the public way to this data. :meth:`call` refuses the function by
        name.
        """
        return self._call(
            "mod_forum_get_forum_discussions",
            {"forumid": forum_id},
            internal=True,
        )

    def get_popup_notifications(self, unread_only: bool = False) -> dict:
        """Return the newest popup notifications without marking them read.

        *unread_only* does not change the request. Moodle's function takes
        a recipient, an order, a limit and an offset and nothing else, so
        there is no read-state filter to send, and the caller filters what
        comes back (:func:`worsaga.messages.get_notifications`). The policy
        for the function lists exactly the four parameters sent here.
        """
        return self.call(
            "message_popup_get_popup_notifications",
            newestfirst=1,
            limit=100,
            offset=0,
        )

    def get_messages(self, since_time: int | None = None) -> dict:
        """Return the newest messages addressed to the authenticated user.

        *since_time* does not change the request. Moodle's function filters
        by recipient, sender, type and read state, orders and pages, and
        has no time parameter, so there is no cut-off to send, and the
        caller filters what comes back
        (:func:`worsaga.messages.get_messages`). The policy for the
        function lists exactly the seven parameters sent here.
        """
        params = {
            "useridfrom": 0,
            "type": "conversations",
            "read": 2,
            "newestfirst": 1,
            "limitfrom": 0,
            "limitnum": 100,
        }
        return self.call("core_message_get_messages", **params)

    def get_calendar_events(
        self,
        course_ids: list[int] | None = None,
        timestart: int | None = None,
        timeend: int | None = None,
    ) -> dict:
        """Return calendar events for courses and an optional time window."""
        params: dict[str, int] = {}
        if course_ids:
            self._require_enrolled(*course_ids)
            params.update({
                f"events[courseids][{i}]": cid
                for i, cid in enumerate(course_ids)
            })
        if timestart is not None:
            params["options[timestart]"] = timestart
        if timeend is not None:
            params["options[timeend]"] = timeend
        return self.call("core_calendar_get_calendar_events", **params)

    def get_action_events_by_timesort(
        self,
        timesort_from: int,
        timesort_to: int,
        limit: int = 100,
    ) -> dict:
        """Return action calendar events by timesort window."""
        return self.call(
            "core_calendar_get_action_events_by_timesort",
            timesortfrom=timesort_from,
            timesortto=timesort_to,
            limitnum=max(1, min(50, limit)),
        )

    def download_file(
        self, fileurl: str, *, max_bytes: int | None = MAX_DOWNLOAD_BYTES,
    ) -> bytes:
        """Download a file from a Moodle file URL (read-only GET).

        Appends the session token and returns raw bytes. This is a plain
        HTTP GET — not a web-service call — so the allowlist is not
        checked (there is no wsfunction involved).

        Downloads are capped at *max_bytes* (default
        :data:`MAX_DOWNLOAD_BYTES`); an oversize file is a structured
        failure, never a silently truncated result. Pass
        ``max_bytes=None`` only when an uncapped read is intended.

        This is the one path that follows redirects, because on a real
        Moodle site a redirect is an ordinary answer: plenty of them
        offload ``pluginfile.php`` to an object store or a CDN and reply
        with a 302 to a presigned URL. Up to :data:`MAX_REDIRECTS` hops are
        followed under the graded policy in :meth:`_next_hop` — every hop's
        authority checked whatever its origin, same-origin targets then
        taken as written, and cross-host targets only when https, not a
        non-routable IP literal, and carrying no credential echo. Anything
        else is refused, and the refusal names the destination's origin
        only — not its path, and not even the origin when the target's
        authority failed validation.

        Raises
        ------
        DownloadError
            With a stable ``code`` (``auth``, ``not_found``, ``network``,
            ``oversize``, ``invalid_url``, ``empty``, ``rate_limited``,
            ``redirect``). Error messages never contain tokens,
            authenticated URLs, or anything of a redirect target beyond
            its origin.
        """
        name = _download_display_name(fileurl, scrub=self._redact_token)
        invalid: str | None = None
        try:
            url = self._authenticated_file_url(fileurl)
        except ValueError as exc:
            invalid = str(exc)
        if invalid is not None:
            raise DownloadError("invalid_url", f"'{name}': {invalid}")

        req = urllib.request.Request(url, headers={"User-Agent": _user_agent()})

        def _whole(response, body: bytes) -> bytes:
            # A bounded read returns what arrived when the connection ends
            # early, and http.client does not compare it with the length
            # the server announced. A file cut short in transit is not a
            # file that cannot be read, and the index remembers the
            # second kind and stops fetching it, so this is a failed
            # download: the next attempt may well get all of it.
            announced = _announced_length(response)
            if announced is not None and len(body) < announced:
                raise DownloadError(
                    "network",
                    f"download of '{name}' was cut short: {len(body)} of "
                    f"the {announced} bytes the server announced arrived.",
                )
            return body

        def _read(response) -> bytes:
            if max_bytes is None:
                return _whole(response, response.read())
            # The same length the completeness check goes by: one that a
            # transfer coding overrides says nothing about the size, and
            # the bounded read below judges the body itself.
            announced = _announced_length(response)
            if announced is not None and announced > max_bytes:
                raise DownloadError(
                    "oversize",
                    f"'{name}' is {announced} bytes, over the "
                    f"{max_bytes} byte limit; skipped.",
                )
            chunk = response.read(max_bytes + 1)
            if len(chunk) > max_bytes:
                raise DownloadError(
                    "oversize",
                    f"'{name}' exceeds the {max_bytes} byte limit; "
                    "skipped (no partial file was written).",
                )
            return _whole(response, chunk)

        # Every failure below is *recorded* inside its handler and raised
        # after it, never from within. ``raise ... from None`` — which is
        # what this used to do — suppresses the *display* of the chained
        # exception and nothing else: ``__context__`` still holds the
        # urllib error, and a urllib error from a cross-host hop holds the
        # presigned URL, query and all. Traceback printing honours the
        # suppression, so nothing in Worsaga surfaced it, but the object
        # graph is reachable from any handler that walks it and this
        # module promises those URLs do not survive. Raising outside the
        # handler is the same pattern :meth:`_issue` already uses, and it
        # leaves ``__context__`` genuinely empty.
        failure: tuple[str, str] | None = None
        try:
            # Same rate coordinator as the web-service calls: a bulk
            # download is exactly the traffic a site notices, so it is
            # paced and bounded with everything else rather than running
            # beside the limiter.
            data = self._issue(
                req, read_fn=_read, what=f"'{name}'", follow_redirects=True,
            )
        except DownloadError:
            # Already this type and already sanitized: re-raised as-is, so
            # no new exception and no new context are created.
            raise
        except MoodleRedirectError as exc:
            # Already sanitized at construction: the origin at most, never
            # a path or a query. Passed through verbatim rather than
            # rebuilt, so there is no second place where a destination
            # becomes text.
            failure = (exc.download_code, str(exc))
        except MoodleRateLimitedError:
            failure = (
                "rate_limited",
                f"Moodle is rate-limiting requests, so '{name}' was not "
                "downloaded. Try again later.",
            )
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                failure = (
                    "auth",
                    f"Moodle refused the download of '{name}' "
                    f"(HTTP {exc.code}). The token may be invalid or expired.",
                )
            elif exc.code == 404:
                failure = (
                    "not_found", f"'{name}' was not found on Moodle (HTTP 404).",
                )
            else:
                failure = (
                    "network", f"download of '{name}' failed (HTTP {exc.code}).",
                )
        except http.client.HTTPException:
            # Not an OSError and not a URLError, so nothing below would
            # have caught it and it escaped this method entirely. That
            # matters because ``InvalidURL`` quotes the offending path and
            # query in its message — on a cross-host hop, a presigned
            # bearer credential printed to stderr. The policy refuses such
            # targets before they are requested; this is the second half,
            # which holds whether or not the first half is complete. The
            # exception's own text is deliberately not reproduced.
            failure = (
                "network",
                f"network request failed for '{name}': the server's reply "
                "was not usable HTTP. The failure text is not reproduced "
                "here because it can quote the request URL.",
            )
        except ValueError:
            # The standard library declining to parse or encode something
            # in the exchange: a redirect target some release of urllib
            # reads before this module's policy does, a host that will
            # not encode for the resolver, a header that is not the
            # number it should be. Like ``InvalidURL`` above, its message
            # is built around what it was given — one spelling quotes a
            # URL's authority, user-info included — and like it, nothing
            # here used to catch it. Caught for the category alone.
            failure = (
                "network",
                f"network request failed for '{name}': part of the "
                "exchange could not be parsed. The failure text is not "
                "reproduced here because it can quote the request URL.",
            )
        except urllib.error.URLError as exc:
            # ``reason`` is whatever the transport put there — a socket
            # error, an SSL failure, or an OSError a handler wrapped —
            # and urllib builds some of those around the request it was
            # making. Scrubbed for the same reason the display name is:
            # this message is the one thing that survives the handler.
            reason = self._redact_token(str(getattr(exc, "reason", exc)))
            failure = (
                "network", f"network request failed for '{name}': {reason}",
            )
        except (TimeoutError, OSError):
            failure = ("network", f"network request failed for '{name}'.")

        if failure is not None:
            raise DownloadError(*failure)

        if not data:
            raise DownloadError("empty", f"server returned no data for '{name}'.")
        return data

    def is_site_file(self, fileurl: str) -> bool:
        """Whether *fileurl* is one :meth:`download_file` would ask for."""
        try:
            self._authenticated_file_url(fileurl)
        except ValueError:
            return False
        return True

    def _authenticated_file_url(self, fileurl: str) -> str:
        """Return a Moodle-local pluginfile URL with this client's token.

        Moodle may expose arbitrary URL/page resources in course contents.
        Only pluginfile-style URLs from the configured Moodle origin should
        receive the token used for authenticated file downloads.
        """
        raw = str(fileurl or "").strip()
        if not raw:
            raise ValueError("file URL is empty")

        base = urllib.parse.urlparse(self.base_url)
        # Every ``ValueError`` this method raises is one of its own fixed
        # phrases, because the caller repeats the message to the user.
        # The parser's complaints are therefore swallowed and restated
        # after the handler: one of them quotes the authority it rejected,
        # user-info included, and another the port it could not read.
        target: urllib.parse.ParseResult | None
        candidate = raw
        try:
            target = urllib.parse.urlparse(candidate)
            if not target.scheme and not target.netloc:
                candidate = urllib.parse.urljoin(f"{self.base_url}/", raw)
                target = urllib.parse.urlparse(candidate)
        except ValueError:
            target = None
        if target is None:
            raise ValueError("file URL is not a usable URL")

        if target.scheme.lower() not in {"http", "https"}:
            raise ValueError("file URL must be HTTP(S)")
        target_origin: tuple[str, str, int] | None
        try:
            target_origin = _effective_origin(target)
        except ValueError:
            target_origin = None
        if target_origin is None:
            raise ValueError("file URL has an invalid port")
        base_origin = _effective_origin(base)
        if target_origin[0] != base_origin[0]:
            raise ValueError("file URL scheme does not match Moodle base URL")
        if target_origin[1:] != base_origin[1:]:
            raise ValueError("file URL host does not match Moodle base URL")

        base_path = base.path.rstrip("/")
        if base_path and not (
            target.path == base_path or target.path.startswith(f"{base_path}/")
        ):
            raise ValueError("file URL path is outside Moodle base path")

        path_parts = {part.lower() for part in target.path.split("/") if part}
        if not ({"pluginfile.php", "draftfile.php"} & path_parts):
            raise ValueError("file URL is not a Moodle file endpoint")

        # The rules every redirect hop is held to, for the one request
        # that carries the token. The origin comparison above reads the
        # *parsed* host, while the request is built from the authority as
        # written — so user-info in front of a matching host passed, and
        # was then sent along as part of the name to look up.
        #
        # Judged as each part is sent. The authority and the path go out
        # as written, so they are read as written. The query does not: it
        # is taken apart and encoded again just below, which is what has
        # always made a file URL with a space in a query value
        # (``?file=/folder/Week 1.pdf``) fetchable, so it is read after
        # that. And the fragment is never sent at all.
        as_written = re.split(r"[?#]", candidate, maxsplit=1)[0]
        problem = _unsafe_authority(as_written, known_site=self.base_url)
        if problem is not None:
            raise ValueError(problem.replace("the target", "file URL", 1))

        query = [
            (key, value)
            for key, value in urllib.parse.parse_qsl(
                target.query, keep_blank_values=True,
            )
            if key.lower() not in _CREDENTIAL_PARAMS
        ]
        query.append(("token", self._config.token))
        authenticated = urllib.parse.urlunparse(
            target._replace(query=urllib.parse.urlencode(query), fragment="")
        )
        if _DISALLOWED_URL_CHARS_RE.search(authenticated):
            raise ValueError("file URL contains control characters or spaces")

        # And the same reconciliation: the authority the request will use
        # has to be the one that was just judged, or nothing is sent.
        used: str | None
        try:
            used = urllib.request.Request(authenticated).host or ""
        except ValueError:
            used = None
        if used != target.netloc:
            raise ValueError(
                "file URL's authority is not the one that was checked"
            )
        return authenticated
