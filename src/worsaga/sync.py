"""Metadata sync and change detection over the local cache.

``run_sync`` fetches metadata-only snapshots (deadlines, file metadata,
grades, forum discussions — never file contents), diffs them against the
local SQLite cache, and records change events: new deadlines, new files,
grade updates, and forum updates.

Correctness rules:

- The first successful sync of a category for an account establishes a
  baseline and emits no change events. Baseline state is recorded
  explicitly per (scope, category) — an empty category still finishes
  baselining. The *scope* is the Moodle origin together with the verified
  account, so a second account on the same Moodle baselines separately
  rather than diffing against the first account's rows; nothing is
  written for a run that verified no account at all, because there is no
  scope to write it under. See :mod:`worsaga.principal`.
- A failed category fetch is reported as a warning and the category is
  skipped (``synced: false``) — an errored fetch is never mistaken for
  an empty (or changed) Moodle. Deadline and forum fetches are strict
  for this reason (no partial degradation inside a snapshot).
- Grades tolerate per-course permission failures: the set of covered
  courses is recorded as the category's *scope*, and items from courses
  outside the previous scope are adopted silently instead of being
  reported as spurious changes.
- Items that disappear from Moodle are kept in the cache
  (``last_seen_at`` stops advancing) — removal events are out of scope —
  but not for ever: see "Retention" below.
- The diff/write phase runs inside a ``BEGIN IMMEDIATE`` transaction,
  so concurrent syncs serialize instead of recording duplicate events.
- Every run reports an ``outcome``: ``success`` (every *selected*
  category synced), ``partial`` (some did), ``failed`` (none did —
  including a run the cache took nothing from: one a newer Worsaga
  wrote, which is refused before a request is made, or one that could
  not be opened or written), or ``skipped`` (another process held the
  sync lock, so this run made no requests at all). Callers branch on that
  rather than inferring health from an empty change list: a sync that
  fetched nothing used to look exactly like a sync that found nothing new.
- A category the run did not *select* is not a category that failed.
  Unselected categories are reported with ``selected: false``, are left
  out of the outcome entirely, and have their cached rows, their category
  state, and their change history left exactly as they were — no
  tombstones, no "disappeared" events, no reset baseline. Re-enabling one
  later resumes the diff from where it stopped. The one exception is
  the change history's retention window, which is about age alone.
- One sync per *origin* at a time, enforced across processes by
  :mod:`worsaga.synclock`, so a ``watch`` loop and a scheduled run cannot
  fetch every course twice at once. Deliberately per origin and not per
  account, unlike everything else here: the lock has to be taken before
  the first request, which is before any identity has been verified, and
  it exists to keep two processes off one Moodle rather than to keep two
  accounts' data apart. Two accounts on one site therefore take turns —
  the conservative direction, and the one the server would choose.
- Unattended runs consult the circuit breaker in :mod:`worsaga.syncstate`
  first: once a sync has had its credentials rejected they stop before
  touching the network until a foreground sync succeeds.

What a run collects
-------------------
Three defaults sit here rather than at the surfaces, so
the CLI, the MCP server, ``watch``, and the scheduled auto-sync cannot
disagree about them:

- **Forums are not collected by an unattended run.** A forum discussion
  is other people's writing, and a scheduled job accumulating it in the
  background is a different proposition from a student opening
  ``worsaga updates``. ``deadlines``, ``files``, and ``grades`` are the
  unattended default; a foreground ``worsaga sync`` still collects all
  four. Either way ``--categories`` (``WORSAGA_SYNC_CATEGORIES``) decides.
- **Files are collected at most every two hours by an unattended run**
  (:data:`UNATTENDED_PERIODS`). They take one request for every course,
  each time, and change a few times a week. Categories named with
  ``--categories`` or ``WORSAGA_SYNC_CATEGORIES`` are collected on every
  run, and a foreground run collects what it selects, always.
- **Instructor feedback text is never persisted** unless it is explicitly
  asked for. The cache keeps ``feedback_present`` and a truncated, keyed
  ``feedback_hash`` so a feedback-only change is still detected, and the
  full text stays where it was always fine: the live ``worsaga grades``
  view, which fetches and prints it without storing anything. Text an
  earlier version already wrote is removed when the cache is opened —
  see :meth:`worsaga.cache.CacheStore._scrub_stored_feedback` — and so
  is the plain digest it was once replaced by (:mod:`worsaga.grademeta`).

Retention
---------
Nothing a sync records is kept for ever by default. At the end of a run
that synced anything, inside its write transaction and under its own
account only, the cache drops (see :func:`resolve_retention` for the
settings, and :meth:`worsaga.cache.CacheStore.prune_expired`):

- recorded changes, and the record of past runs, older than
  ``WORSAGA_RETAIN_CHANGES_DAYS`` (180);
- items that disappeared from Moodle more than
  ``WORSAGA_RETAIN_DISAPPEARED_DAYS`` (90) ago — only in a category this
  run synced, and only for a course this run actually read, because the
  diff reads every row of a category and a row of a course it did not
  read has not disappeared. A digest of the key is kept one window more,
  so an item that comes back is adopted, not announced as new;
- courses the account is no longer enrolled in. A course missing from a
  **complete** course list is marked at once, and hidden from
  ``changes`` and ``search-text`` from then on; its rows, its recorded
  changes and its indexed text go one disappeared-item window later,
  unless ``WORSAGA_KEEP_UNENROLLED_COURSES`` keeps them. A course that
  comes back before then is simply unmarked.

``0`` keeps a kind for ever. A failed or skipped run prunes nothing, and
``VACUUM`` is left to ``worsaga purge``.

Shared by the CLI (``worsaga sync`` / ``worsaga changes``) and the MCP
server (``sync_now`` / ``get_changes``). Tokens and authenticated URLs
never reach the cache — see :mod:`worsaga.cache`.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from worsaga.cache import (
    CacheStore,
    StoreRefusedError,
    StoreUnreadableError,
    cache_path_for,
    course_id_of,
    course_matcher,
    default_cache_path,
    demo_cache_path,
    demo_routed_path,
    forgotten_digest,
    is_demo_site,
    read_category_synced_at,
    sanitize_key,
    sanitize_payload,
    storable_text,
    write_refusal,
)
from worsaga.client import MoodleClient, MoodleWriteAttemptError
from worsaga.concurrency import ProgressCallback, run_parallel
from worsaga.config import FeedbackKeyError, load_feedback_key
from worsaga.deadlines import get_upcoming_deadlines
from worsaga.forums import listed_forums, normalize_forum_discussions
from worsaga.grademeta import (
    DEMO_FEEDBACK_KEY,
    FEEDBACK_HASH_CHARS,
    GRADE_FINGERPRINT_FIELDS,
    GRADE_FINGERPRINT_VERSION,
    feedback_fields,
    feedback_hash,
    fingerprint_digest,
    fingerprint_version,
    tag_fingerprint,
)
from worsaga.grades import collect_grades
from worsaga.materials import extract_materials, strip_file_urls
from worsaga.models import change_record, clean_text
from worsaga.principal import canonical_origin, known_principal, scope_key
from worsaga.synclock import SyncLock
from worsaga.syncstate import (
    STATE_REMEDY,
    circuit_message,
    circuit_state,
    classify_failure,
    record_outcome,
    state_problem,
    worst_failure_class,
)

logger = logging.getLogger(__name__)

SYNC_LOOKAHEAD_DAYS = 60

#: Every category a sync knows how to collect, in collection order.
SYNC_CATEGORIES = ("deadlines", "files", "grades", "forums")

#: What a run nobody is watching collects by default — a ``watch`` cycle
#: or the scheduled auto-sync. ``forums`` is deliberately absent: it is
#: the one category made of other people's writing, and quietly
#: accumulating it in the background is not a default anyone asked for.
#: Opt back in with ``--categories`` or ``WORSAGA_SYNC_CATEGORIES``.
UNATTENDED_SYNC_CATEGORIES = ("deadlines", "files", "grades")

#: How many seconds an unattended run leaves a category alone once it has
#: been collected, unless the category was named. A course's files take a
#: request of their own, the heaviest a sync makes, so with eight courses
#: this is 8 of the 20 requests a run makes, for something that changes a
#: few times a week.
UNATTENDED_PERIODS = {"files": 2 * 60 * 60}

#: A run this close to the end of a period counts as after it. A scheduler
#: starts a run a little early or late, and one that came a second early
#: would leave the category for a whole interval more.
_PERIOD_SLACK_SECONDS = 5 * 60

#: Persistent default for both foreground and unattended runs, overriding
#: the built-ins above. Comma-separated category names, or ``all``.
SYNC_CATEGORIES_ENV = "WORSAGA_SYNC_CATEGORIES"

#: Opt in to persisting full instructor feedback text in the local cache.
#: Off by default everywhere; see :func:`resolve_store_feedback`.
STORE_FEEDBACK_ENV = "WORSAGA_SYNC_STORE_FEEDBACK"

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})

#: How many days the change feed keeps a recorded change (and the record
#: of past runs), and how many days an item that disappeared from Moodle
#: is remembered. ``0`` keeps them for ever. Pruned at the end of every
#: sync that synced anything; see :func:`resolve_retention`.
RETAIN_CHANGES_ENV = "WORSAGA_RETAIN_CHANGES_DAYS"
RETAIN_DISAPPEARED_ENV = "WORSAGA_RETAIN_DISAPPEARED_DAYS"
DEFAULT_RETAIN_CHANGES_DAYS = 180
DEFAULT_RETAIN_DISAPPEARED_DAYS = 90

#: Opt in to keeping the cached data and indexed text of a course this
#: account is no longer enrolled in. Off by default: such a course is
#: hidden at once and deleted after the disappeared-item window.
KEEP_UNENROLLED_ENV = "WORSAGA_KEEP_UNENROLLED_COURSES"

#: A century. Anything longer is a typo, not a policy.
_MAX_RETAIN_DAYS = 36500


def _env_flag(name: str) -> bool:
    """Return whether environment variable *name* is set to a true value."""
    return os.environ.get(name, "").strip().lower() in _TRUE_VALUES


def _retention_days(name: str, default: int) -> tuple[int | None, str, str | None]:
    """Return ``(days, source, problem)`` for one retention variable.

    *days* is None when the value cannot be used. The message names the
    variable and not what it holds: whatever is in an environment
    variable is the user's to read, not a tool result's to repeat.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default, "default", None
    try:
        days = int(raw)
    except ValueError:
        days = -1
    if not 0 <= days <= _MAX_RETAIN_DAYS:
        return None, "environment", (
            f"{name} is not a whole number of days between 0 and "
            f"{_MAX_RETAIN_DAYS} (0 keeps everything)"
        )
    return days, "environment", None


def resolve_retention() -> dict[str, Any]:
    """Return the retention settings in effect.

    ``changes_days`` and ``disappeared_days`` (``0`` = keep for ever),
    ``keep_unenrolled``, where each came from (``sources``), and
    ``problems``: one line per variable that is set to something that
    cannot be used. A run with any problem prunes **nothing** and says
    why. Reading a mistyped "keep for ever" as the default window would
    delete what the user asked to keep, and there is no undoing that;
    refusing the whole sync over it would stop the data being kept up to
    date instead, which is not what the setting is about either.
    """
    changes, changes_from, changes_problem = _retention_days(
        RETAIN_CHANGES_ENV, DEFAULT_RETAIN_CHANGES_DAYS,
    )
    disappeared, disappeared_from, disappeared_problem = _retention_days(
        RETAIN_DISAPPEARED_ENV, DEFAULT_RETAIN_DISAPPEARED_DAYS,
    )
    keep_raw = os.environ.get(KEEP_UNENROLLED_ENV, "").strip().lower()
    keep_problem = None
    if keep_raw in _TRUE_VALUES:
        keep, keep_from = True, "environment"
    elif keep_raw in _FALSE_VALUES or not keep_raw:
        keep, keep_from = False, "environment" if keep_raw else "default"
    else:
        # Treated as asked-to-keep until it is fixed: the run prunes
        # nothing anyway, and this is the reading that deletes nothing.
        keep, keep_from = True, "environment"
        keep_problem = (
            f"{KEEP_UNENROLLED_ENV} is not one of 1, true, yes, on, 0, "
            "false, no, off"
        )
    return {
        "changes_days": changes,
        "disappeared_days": disappeared,
        "keep_unenrolled": keep,
        "sources": {
            "changes_days": changes_from,
            "disappeared_days": disappeared_from,
            "keep_unenrolled": keep_from,
        },
        "problems": [
            problem for problem in (
                changes_problem, disappeared_problem, keep_problem,
            ) if problem
        ],
    }


def parse_sync_categories(value: str | Sequence[str]) -> tuple[str, ...]:
    """Return the validated, canonically ordered categories *value* names.

    Accepts a comma-separated string (``"deadlines,grades"``), a sequence
    of names, or the literal ``all``. Names are case-insensitive and
    de-duplicated, and the result is always in :data:`SYNC_CATEGORIES`
    order so a selection reads the same however it was written.

    Raises :class:`ValueError` naming the valid categories for an unknown
    name or an empty selection. A privacy control that silently ignores
    what it was told is worse than one that refuses to start.
    """
    if not isinstance(value, str):
        value = ",".join(str(item) for item in value)
    text = value.strip()
    if text.lower() == "all":
        return SYNC_CATEGORIES
    names = [part.strip().lower() for part in text.split(",")]
    names = [name for name in names if name]
    valid = f"Valid categories: {', '.join(SYNC_CATEGORIES)} (or 'all')."
    if not names:
        raise ValueError(f"no sync categories were named. {valid}")
    unknown = [name for name in names if name not in SYNC_CATEGORIES]
    if unknown:
        raise ValueError(
            f"unknown sync category '{unknown[0]}'. {valid}"
        )
    chosen = set(names)
    return tuple(name for name in SYNC_CATEGORIES if name in chosen)


def resolve_sync_categories(
    categories: str | Sequence[str] | None = None,
    *,
    unattended: bool = False,
) -> tuple[str, ...]:
    """Return the categories a run should collect.

    Precedence: an explicit *categories* argument (the ``--categories``
    option, the MCP ``categories`` parameter), then
    ``WORSAGA_SYNC_CATEGORIES``, then the built-in default —
    :data:`UNATTENDED_SYNC_CATEGORIES` for a run nobody is watching and
    :data:`SYNC_CATEGORIES` for a foreground one.
    """
    if categories is not None:
        return parse_sync_categories(categories)
    from_env = os.environ.get(SYNC_CATEGORIES_ENV, "").strip()
    if from_env:
        return parse_sync_categories(from_env)
    return UNATTENDED_SYNC_CATEGORIES if unattended else SYNC_CATEGORIES


def unattended_periods(
    categories: str | Sequence[str] | None = None,
) -> dict[str, int]:
    """Return how long an unattended run waits between collecting each category.

    :data:`UNATTENDED_PERIODS`, or nothing where the categories were named,
    by the *categories* argument or in ``WORSAGA_SYNC_CATEGORIES``: what
    somebody asked for by name is what every run then collects.
    """
    if categories is not None or os.environ.get(SYNC_CATEGORIES_ENV, "").strip():
        return {}
    return dict(UNATTENDED_PERIODS)


def resolve_store_feedback(store_feedback: bool | None = None) -> bool:
    """Return whether this run may persist full instructor feedback text.

    ``False`` unless explicitly asked for, in every mode — foreground and
    unattended alike. The brief only requires unattended runs to minimise,
    but there is no run for which storing the text is *needed*: the live
    ``worsaga grades`` view fetches and prints it without the cache, and
    change detection works from the hash. So the opt-in
    (``--store-feedback`` / ``WORSAGA_SYNC_STORE_FEEDBACK``) is the only
    way the text reaches disk, and it is honoured wherever it is given —
    silently ignoring a setting the user deliberately turned on would be
    its own kind of surprise.
    """
    if store_feedback is not None:
        return bool(store_feedback)
    return _env_flag(STORE_FEEDBACK_ENV)


def _feedback_key(client: MoodleClient, *, make: bool = True) -> bytes:
    """Return the key this client's grades are digested with.

    Demo mode's own fixed key for the demo site: its grades are
    fabricated, and a demo run must never read or make the real key.
    Chosen by the site the rows are filed under, which is the rule the
    cache applies when it keys rows stored before there was a key
    (:meth:`worsaga.cache.CacheStore._key_stored_digests`): the two must
    pick the same key for the same rows, or every grade with feedback
    would look changed.

    The credentials file the client's configuration was told to read goes
    with it (:attr:`worsaga.config.MoodleConfig.creds_path`): a key is
    not written over that file when overrides have put it where the key
    goes, however it was named.
    """
    if is_demo_site(client.base_url):
        return DEMO_FEEDBACK_KEY
    # The client keeps its configuration to itself; one built some other
    # way (a test double, a host's own) names no file, and the variable
    # is then all there is to go by, as before.
    configuration = getattr(client, "_config", None)
    key = load_feedback_key(
        create=make, creds_path=getattr(configuration, "creds_path", None),
    )
    if key is None:
        raise FeedbackKeyError(
            "no feedback key has been made yet, and only a sync makes one"
        )
    return key


def _collect_keyed_grades(
    client: MoodleClient,
    *,
    courses: list[dict[str, Any]],
    on_progress: ProgressCallback | None,
    make_key: bool = True,
) -> dict[str, Any]:
    """Collect every gradebook, each item's feedback with its keyed digest.

    ``feedback_present`` and ``feedback_hash`` are worked out here, where
    the run still has its client and so knows which key is the right one,
    and the text is dropped later by :func:`_prepare_grade` unless the
    run was asked to keep it. A sync is the one thing that makes the key
    (:func:`worsaga.config.load_feedback_key`); a key needed for some
    item's feedback that cannot be had raises
    :class:`worsaga.config.FeedbackKeyError`, which the caller reports as
    a failed grades fetch: a warning that says why, the cached grades
    left exactly as they were, and the next run trying again — never a
    key made up for one run, whose digests the next run would see as a
    gradebook of changed feedback. Without *make_key* (a collector that
    only fetches) a key already made is used and none is made.
    """
    result = collect_grades(client, courses=courses, on_progress=on_progress)
    key: bytes | None = None
    for grade in result.get("grades") or []:
        if not str(grade.get("feedback") or ""):
            grade.update(feedback_present=False, feedback_hash="")
            continue
        if key is None:
            key = _feedback_key(client, make=make_key)
        grade.update(feedback_fields(grade, key))
    if key is None and make_key:
        # Nothing to digest this run, but the cache this run is about to
        # open may hold digests an earlier version made without a key,
        # and only a writer may make one for it to key them with. Not
        # having one is no reason to fail grades that need none.
        try:
            _feedback_key(client)
        except FeedbackKeyError:
            pass
    return result


def _prepare_grade(
    payload: dict[str, Any], *, store_feedback: bool,
) -> dict[str, Any]:
    """Return a grade payload as it is stored: text gone unless asked for.

    ``feedback_present`` and the keyed ``feedback_hash`` were added when
    the grade was collected (:func:`_collect_keyed_grades`), in *both*
    modes, so the fingerprint means the same thing whichever way a run
    was invoked: turning the opt-in on or off changes what is stored,
    never whether every grade suddenly looks changed. Text that arrives
    without its digest is refused rather than digested here, where there
    is no key, or stored without one.
    """
    prepared = dict(payload)
    if "feedback_hash" not in prepared:
        if str(prepared.get("feedback") or ""):
            raise ValueError(
                "grade feedback reached the cache without its keyed digest"
            )
        prepared.update(feedback_present=False, feedback_hash="")
    if not store_feedback:
        prepared.pop("feedback", None)
    return prepared


class _Category:
    """One synced category: how to key, fingerprint, and describe items."""

    def __init__(
        self,
        name: str,
        *,
        fingerprint_fields: tuple[str, ...],
        fingerprint_version: int = 1,
        migration_fields: tuple[str, ...] = (),
        extra_diff_fields: tuple[str, ...] = (),
        new_kind: str,
        updated_kind: str,
        key_fn: Callable[[dict[str, Any]], str],
        title_fn: Callable[[dict[str, Any]], str],
        course_fn: Callable[[dict[str, Any]], tuple[int | None, str]],
        scope_fn: Callable[[dict[str, Any]], Any] | None = None,
        new_item_is_change: Callable[[dict[str, Any]], bool] = lambda payload: True,
        prepare_fn: Callable[..., dict[str, Any]] | None = None,
        restate_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ):
        self.name = name
        self.fingerprint_fields = fingerprint_fields
        self.fingerprint_version = fingerprint_version
        self.migration_fields = migration_fields
        # Every fingerprinted field appears in before/after so no change
        # is opaque (e.g. a feedback-only grade change must be visible).
        self.diff_fields = fingerprint_fields + tuple(
            field for field in extra_diff_fields
            if field not in fingerprint_fields
        )
        self.new_kind = new_kind
        self.updated_kind = updated_kind
        self.key_fn = key_fn
        self.title_fn = title_fn
        self.course_fn = course_fn
        self.scope_fn = scope_fn
        self.new_item_is_change = new_item_is_change
        self.prepare_fn = prepare_fn
        self.restate_fn = restate_fn

    def restated(self, before: dict[str, Any] | None) -> dict[str, Any] | None:
        """Return a stored payload spelt the way this version spells it.

        For a field Worsaga has come to write differently while Moodle
        says the same. Compared as it was stored, every such item would
        be reported as updated on the first sync after upgrading. Only
        for a row an earlier version wrote (``legacy``): decoding a name
        twice makes another name of it, and a rename to that name would
        go unreported.
        """
        if before is None or self.restate_fn is None:
            return before
        return self.restate_fn(before)

    def prepare(
        self, payload: dict[str, Any], *, store_feedback: bool,
    ) -> dict[str, Any]:
        """Return the payload as it should be diffed, stored, and reported."""
        if self.prepare_fn is None:
            return payload
        return self.prepare_fn(payload, store_feedback=store_feedback)

    def fingerprint(self, payload: dict[str, Any]) -> str:
        """Return the stored fingerprint, tagged when the shape has moved on.

        Version 1 is the original bare hex digest, kept exactly as it was
        so the categories that never changed shape do not all look
        modified. A category that *has* changed which fields it
        fingerprints carries a ``v<n>:`` prefix, which is what lets
        :meth:`fingerprint_state` recognise a row written by an older
        Worsaga instead of reporting it as a change.

        The computation lives in :mod:`worsaga.grademeta` because the
        cache's one-time feedback scrub has to write exactly the same
        value for a grade row it rewrites.
        """
        return tag_fingerprint(
            fingerprint_digest(payload, self.fingerprint_fields),
            self.fingerprint_version,
        )

    def fingerprint_state(self, value: Any) -> str:
        """Classify a stored fingerprint: ``current``, ``legacy``, ``unknown``.

        Three states, not two, because "not the current shape" covers two
        very different situations. A **legacy** value is one this version
        knows how to reason about — the bare 64-character hex digest every
        Worsaga wrote before the shape was versioned — so its payload can
        be compared field by field to see whether anything *actually*
        changed. An **unknown** value (empty, truncated, or tagged with a
        version this build has never heard of, such as a row written by a
        newer Worsaga and then opened by an older one) cannot be reasoned
        about at all: it is adopted silently, because guessing would mean
        either a change storm or a fabricated diff.

        Legacy covers every *older* tagged shape too, not only the bare
        one: a grade row still tagged ``v2:`` is one whose digest the
        cache could not yet key when it was opened (see
        :func:`worsaga.grademeta.rekey_grade_row`), and it is judged on
        the fields whose meaning did not move like any other older row.

        Every recognised shape is matched in full. A ``v2:`` prefix on its
        own used to be enough to call a value current, so a truncated or
        corrupt row (``v2:``, ``v2:deadbeef``) was compared against a real
        digest, never matched it, and produced a change event for a grade
        nobody had touched — the exact fabricated diff the paragraph
        above says is not allowed.
        """
        version = fingerprint_version(value)
        if version == self.fingerprint_version:
            return "current"
        if self.fingerprint_version <= 1:
            # This category has never changed shape, so anything stored is
            # by definition the current shape.
            return "current"
        if version is not None and version < self.fingerprint_version:
            return "legacy"
        return "unknown"

    def migration_changed(
        self, before: dict[str, Any] | None, after: dict[str, Any],
    ) -> bool:
        """Whether a migrating item also changed in a way worth reporting.

        Compares only :attr:`migration_fields` — the fields whose meaning
        did not move between fingerprint versions. Migration and a real
        change are not mutually exclusive: a grade that went from 70 to 80
        on the same run that re-fingerprinted it is still news, and
        adopting the whole row silently would swallow it.
        """
        if not self.migration_fields or before is None:
            return False

        # Both as they are stored: a name with something like a credential
        # in it is kept without it, and differs from itself as sent.
        def kept(payload: dict[str, Any]) -> Any:
            return sanitize_payload(
                {field: payload.get(field) for field in self.migration_fields},
            )

        return kept(before) != kept(after)

    def diff_view(self, payload: dict[str, Any] | None) -> dict[str, Any] | None:
        if payload is None:
            return None
        return {field: payload.get(field) for field in self.diff_fields}


def _restate_file(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a stored file with its names as a course page shows them.

    They used to be kept as Moodle sends them, with "&" as "&amp;".
    """
    return {
        **payload,
        **{
            field: clean_text(payload[field])
            for field in ("module_name", "section_name")
            if isinstance(payload.get(field), str)
        },
    }


def _file_title(payload: dict[str, Any]) -> str:
    """Return what a change to a file is called.

    Its name, except where Moodle made the name up: the text of a page or
    a book chapter is a file called ``index.html``, whichever one it is,
    and a link's is made from its address. Those go by their activity.
    """
    file_name = str(payload.get("file_name") or "")
    module_name = str(payload.get("module_name") or "")
    if file_name.lower() == "index.html" or payload.get("module_type") == "url":
        return module_name or file_name
    return file_name or module_name


_FILE_FIELDS = ("file_name", "module_name", "file_size", "time_modified")

_CATEGORIES = {
    "deadlines": _Category(
        "deadlines",
        fingerprint_fields=("name", "course", "type", "due_ts"),
        extra_diff_fields=("due_iso",),
        new_kind="new_deadline",
        updated_kind="deadline_changed",
        key_fn=lambda d: f"{d.get('type')}:{d.get('id') or d.get('name')}",
        title_fn=lambda d: str(d.get("name", "")),
        course_fn=lambda d: (None, str(d.get("course", ""))),
    ),
    "files": _Category(
        "files",
        fingerprint_fields=_FILE_FIELDS,
        # 2: the names decoded, as a course page shows them. Every field
        # still means what it did, so all of them are compared.
        fingerprint_version=2,
        migration_fields=_FILE_FIELDS,
        extra_diff_fields=("section_name",),
        new_kind="new_file",
        updated_kind="file_updated",
        key_fn=lambda m: f"{m.get('course_id')}:{m.get('dedupe_key')}",
        title_fn=_file_title,
        restate_fn=_restate_file,
        course_fn=lambda m: (m.get("course_id"), str(m.get("course_shortname", ""))),
    ),
    "grades": _Category(
        "grades",
        # ``feedback_hash`` stands in for the instructor's words: a
        # feedback-only edit still changes the fingerprint, but neither the
        # items table nor a change event ever holds the text, and the
        # digest is keyed so it confirms no guess at it either. Bumping the
        # version is what stops each shape change from reporting every
        # grade in an existing cache as updated exactly once. Both come
        # from worsaga.grademeta, which the cache migrations read as well.
        fingerprint_fields=GRADE_FINGERPRINT_FIELDS,
        fingerprint_version=GRADE_FINGERPRINT_VERSION,
        # The fields whose meaning is identical either side of a shape
        # change, so a migrating row can still be judged. Deliberately
        # excludes anything feedback-derived: an old row has the text, or
        # a digest under no key or another one, which are not comparable
        # and would make every migration look like a change.
        migration_fields=(
            "grade_display", "percentage", "status", "graded", "graded_at",
        ),
        extra_diff_fields=("feedback_present",),
        prepare_fn=_prepare_grade,
        new_kind="grade_updated",
        updated_kind="grade_updated",
        key_fn=lambda g: f"{g.get('course_id')}:{g.get('item_id') or g.get('item_name')}",
        title_fn=lambda g: str(g.get("item_name", "")),
        course_fn=lambda g: (g.get("course_id"), str(g.get("course_shortname", ""))),
        scope_fn=lambda g: g.get("course_id"),
        # A brand-new gradebook item only counts as a "grade update" when
        # it actually carries a grade; empty placeholders are just cached.
        new_item_is_change=lambda g: bool(g.get("graded")),
    ),
    "forums": _Category(
        "forums",
        fingerprint_fields=("name", "modified_at"),
        extra_diff_fields=("author",),
        new_kind="new_forum_discussion",
        updated_kind="forum_discussion_updated",
        key_fn=lambda f: f"{f.get('forum_id')}:{f.get('discussion_id')}",
        title_fn=lambda f: str(f.get("name", "")),
        course_fn=lambda f: (f.get("course_id"), str(f.get("course_shortname", ""))),
    ),
}


def _course_of(category: str, payload: dict[str, Any]) -> tuple[Any, str]:
    """Return ``(course id, short name)`` for a stored item of *category*.

    A deadline carries no course id, only the short name; the store
    matches such an item by that.
    """
    spec = _CATEGORIES.get(category)
    if spec is None:
        return None, ""
    return spec.course_fn(payload)


class _CourseListRecorder:
    """The client as the collection sees it, keeping the course list it got.

    The collection fetches the enrolled-course list once and does not
    hand it back. The enrolment check needs that very list, not a
    second request that might answer differently, so the one call is
    watched instead: every other attribute is the client's own.
    """

    def __init__(self, client: Any) -> None:
        self._client = client
        #: The last list ``get_courses`` returned, or None if it never did.
        self.courses: Any = None

    def get_courses(self) -> Any:
        courses = self._client.get_courses()
        self.courses = courses
        return courses

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def complete_enrolment(courses: Any) -> dict[int, str] | None:
    """Return a fetched course list as ``{id: short name}`` if it is whole.

    None when it cannot be taken as the complete enrolment: not a list,
    an entry that is not a course with a positive id, or no courses at
    all. Every course missing from a list taken as complete is marked as
    no longer enrolled, so the doubt goes to marking nothing. An empty
    list is the one a real account can produce too (every course left
    at once), but it is also what a reply that was not a list at all
    looks like once the client has normalised it, and the two cannot be
    told apart from here.
    """
    if not isinstance(courses, list) or not courses:
        return None
    enrolled: dict[int, str] = {}
    for course in courses:
        if not isinstance(course, dict):
            return None
        course_id = course.get("id")
        if isinstance(course_id, bool) or not isinstance(course_id, int):
            return None
        if course_id <= 0:
            return None
        enrolled[course_id] = storable_text(str(course.get("shortname") or ""))
    return enrolled


def _safe_fetch(
    name: str,
    warnings: list[str],
    fn: Callable[[], Any],
    failures: list[str] | None = None,
) -> Any:
    """Run one category fetch; a failure becomes a warning, not a crash.

    Returns None on failure so the category is skipped entirely — an
    errored fetch must never look like an empty (or changed) Moodle. When
    *failures* is given, the exception's coarse class
    (:func:`worsaga.syncstate.classify_failure`) is appended to it — the
    warning text is for the user, the class is what decides whether an
    unattended loop should keep trying.
    """
    try:
        return fn()
    except MoodleWriteAttemptError:
        raise
    except Exception as exc:
        logger.warning("sync fetch failed for %s: %s", name, exc)
        warnings.append(f"{name}: {exc}")
        if failures is not None:
            failures.append(classify_failure(exc))
        return None


class CourseContentsError(ValueError):
    """A course-contents reply that does not have the shape of one."""


def course_sections(reply: Any) -> list[dict[str, Any]]:
    """Return *reply* if it is shaped like a course's contents; raise if not.

    What Moodle's ``core_course_get_contents`` returns is a list of
    sections, each with a ``modules`` list, each module with — where it
    has files — a ``contents`` list of file records. Moodle's own return
    definition makes ``modules`` required and validates its replies
    against it, so a section without one did not come from that function
    intact; ``contents`` is left out for a module that has none, and a
    file record's ``fileurl`` is optional. That is exactly what is
    checked here and nothing more: containers are the containers they
    should be, ``modules`` is there, and nothing is said about fields.

    It matters because every reader of this reply walks it with
    ``.get(..., [])`` and a loop, and a loop over the wrong kind of thing
    — ``{}`` for the reply, a dict for ``modules`` — runs zero times
    without complaint. The course then reads as empty: the index deleted
    every document it held for it, and a sync recorded a files category
    with nothing in it, so that every file was announced as new once the
    real reply came back. An error page, a truncated body and a proxy's
    placeholder all decode to shapes like that. A course that really is
    empty (``[]``, or sections whose ``modules`` are ``[]``) still is.

    Shared by the sync and the index build, so the two cannot disagree
    about what a course's contents are.
    """
    if not isinstance(reply, list):
        raise CourseContentsError("the reply was not a list of course sections")
    for section in reply:
        modules = section.get("modules") if isinstance(section, dict) else None
        if not isinstance(modules, list):
            raise CourseContentsError(
                "the reply was not a list of course sections"
            )
        for module in modules:
            if not isinstance(module, dict):
                raise CourseContentsError(
                    "a section's modules were not a list of modules"
                )
            if "contents" not in module:
                continue
            contents = module["contents"]
            if not isinstance(contents, list) or not all(
                isinstance(entry, dict) for entry in contents
            ):
                raise CourseContentsError(
                    "a module's contents were not a list of files"
                )
    return reply


def _fetch_file_metadata(
    client: MoodleClient,
    *,
    courses: list[dict[str, Any]] | None = None,
    on_progress: ProgressCallback | None = None,
) -> list[dict[str, Any]]:
    """Return token-free material metadata across all enrolled courses.

    The per-course ``get_course_contents`` fetch fans out concurrently and
    the results are reassembled in course order. As with the sequential
    version, a per-course failure propagates (this snapshot is strict — an
    errored fetch must never look like an empty Moodle); the caller's
    :func:`_safe_fetch` turns it into a skipped category.

    *courses* reuses the enrolled-course list the run already fetched;
    omitting it falls back to fetching one.
    """
    if courses is None:
        courses = client.get_courses()
    courses = [c for c in courses if c.get("id")]

    def _fetch_course(course: dict[str, Any]) -> list[dict[str, Any]]:
        course_id = course.get("id")
        try:
            sections = course_sections(client.get_course_contents(course_id))
        except CourseContentsError as exc:
            # Strict like every other failure here: the category is
            # skipped, never recorded as a course with no files in it.
            # The name is escaped as the index build escapes it: one
            # holding a lone surrogate made the whole result unencodable.
            named = storable_text(str(course.get("shortname") or course_id))
            raise CourseContentsError(f"{named}: {exc}") from None
        materials = strip_file_urls(
            extract_materials(
                sections, course_id, base_url=client.base_url,
                whole_course=True,
            )
        )
        for material in materials:
            material["course_shortname"] = str(course.get("shortname", ""))
        return materials

    records: list[dict[str, Any]] = []
    for per_course in run_parallel(
        courses,
        _fetch_course,
        label_fn=lambda c: str(c.get("shortname") or c.get("id") or ""),
        on_progress=on_progress,
    ):
        records.extend(per_course)
    return records


def _fetch_forum_discussions(
    client: MoodleClient,
    *,
    courses: list[dict[str, Any]] | None = None,
    on_progress: ProgressCallback | None = None,
) -> list[dict[str, Any]]:
    """Return all forum discussions across enrolled courses.

    Unlike :func:`worsaga.forums.get_latest_updates`, per-forum failures
    propagate: for change detection an errored fetch must never be
    mistaken for a Moodle with no forum activity. The per-forum fetch fans
    out concurrently with results reassembled in forum order.

    The forums come from the same validated listing every forum reader
    uses (:func:`worsaga.forums.listed_forums`), read strictly: a listing
    that names a forum it cannot vouch for fails the category. Left out
    instead, its forum's discussions would be missing from a snapshot
    that replaces the last good one.

    *courses* reuses the enrolled-course list the run already fetched;
    omitting it falls back to fetching one.
    """
    if courses is None:
        courses = client.get_courses()
    course_ids = [c["id"] for c in courses if c.get("id")]
    course_names = {
        c["id"]: str(c.get("shortname") or c["id"]) for c in courses if c.get("id")
    }
    forums = listed_forums(client, course_ids, strict=True)

    def _fetch_forum(forum: dict[str, Any]) -> list[dict[str, Any]]:
        course_id = forum.get("course_id") or 0
        # Strict, as the listing is: a reply with no discussions in it
        # fails the category rather than recording a forum with none.
        discussions = normalize_forum_discussions(
            client._get_forum_discussions(forum["forum_id"]),
            course_id=course_id,
            forum_id=forum["forum_id"],
            forum_name=forum.get("name", ""),
            base_url=client.base_url,
            strict=True,
        )
        for discussion in discussions:
            discussion["course_shortname"] = course_names.get(
                course_id, str(course_id)
            )
        return discussions

    records: list[dict[str, Any]] = []
    for per_forum in run_parallel(
        forums,
        _fetch_forum,
        label_fn=lambda f: str(f.get("name") or f.get("forum_id") or ""),
        on_progress=on_progress,
    ):
        records.extend(per_forum)
    return records


def collect_snapshots(
    client: MoodleClient,
    *,
    lookahead_days: int = SYNC_LOOKAHEAD_DAYS,
    on_progress: ProgressCallback | None = None,
    categories: Sequence[str] | None = None,
) -> tuple[
    dict[str, list[dict[str, Any]] | None],
    dict[str, list[Any] | None],
    list[str],
]:
    """Fetch the metadata-only snapshot for every selected sync category.

    Returns ``(snapshots, scopes, warnings)``. A category whose fetch
    failed is ``None`` in *snapshots* with a matching entry in
    *warnings*; a category that was not selected is **absent** from
    *snapshots* altogether, because ``None`` already means "tried and
    failed" and the two must never be confused. *categories* defaults to
    all of them.

    ``scopes`` records per-category coverage where partial success is
    tolerated (grades: the course ids whose gradebooks were actually
    readable); ``None`` scope means full coverage.

    ``on_progress`` (default silent) receives per-course/per-forum progress
    from the grades, files, and forums fan-outs, each label prefixed with
    its phase (e.g. ``files: ECON101``).

    Fetching writes nothing: grades' feedback is digested with the key a
    sync made, and with none made yet the grades fetch is reported as
    failed, saying why, rather than a key being made here
    (:func:`worsaga.config.load_feedback_key`).
    """
    snapshots, scopes, warnings, _ = _collect_snapshots(
        client, lookahead_days=lookahead_days, on_progress=on_progress,
        categories=categories,
    )
    return snapshots, scopes, warnings


def _collect_snapshots(
    client: MoodleClient,
    *,
    lookahead_days: int = SYNC_LOOKAHEAD_DAYS,
    on_progress: ProgressCallback | None = None,
    heartbeat: Callable[[], None] | None = None,
    categories: Sequence[str] | None = None,
    make_key: bool = False,
    leave_out: Callable[[], Iterable[str]] | None = None,
) -> tuple[
    dict[str, list[dict[str, Any]] | None],
    dict[str, list[Any] | None],
    list[str],
    list[str],
]:
    """:func:`collect_snapshots` plus the coarse class of each failure.

    The extra element is what lets :func:`run_sync` say *why* a run
    failed (``auth``, ``network``, ``rate_limited``, ``other``) rather
    than only that it did. Kept separate so the public three-value
    signature callers already destructure stays exactly as it was.

    The enrolled-course list is fetched **once** here and handed to every
    fan-out that needs it. Previously each of course discovery, files, and
    forums asked for it again — three identical requests per run, plus a
    fourth from the grades collector — for a list that must be consistent
    within one run anyway. Fetching it here also keeps the client's
    enrolment memo refreshed once per run, which is what bounds the scope
    checks for the rest of the run.

    ``heartbeat`` (when given) is called at each category boundary. It is
    how :class:`worsaga.synclock.SyncLock` says the owner is still working
    on a platform that can only judge abandonment by age.

    An unselected category costs nothing here: its fetch is not attempted,
    so no request is made for it and it contributes no warning and no
    failure class.

    ``leave_out`` (when given) is asked, once the course list is in and the
    account behind it is therefore known, which of the selected categories
    this run leaves for a later one. They are then unselected ones.
    """
    selected = tuple(
        SYNC_CATEGORIES if categories is None else categories
    )
    warnings: list[str] = []
    failures: list[str] = []
    scopes: dict[str, list[Any] | None] = {name: None for name in selected}

    def _phase(name: str) -> ProgressCallback | None:
        if on_progress is None:
            return None
        return lambda done, total, label: on_progress(
            done, total, f"{name}: {label}"
        )

    def _beat() -> None:
        if heartbeat is not None:
            heartbeat()

    try:
        courses = client.get_courses()
    except MoodleWriteAttemptError:
        raise
    except Exception as exc:
        logger.warning("sync course discovery failed: %s", exc)
        warnings.append(f"courses: {exc}")
        failures.append(classify_failure(exc))
        return (
            {name: None for name in selected}, scopes, warnings, failures,
        )

    course_ids = [c["id"] for c in courses if c.get("id")]
    if leave_out is not None:
        later = set(leave_out())
        selected = tuple(name for name in selected if name not in later)
        scopes = {name: None for name in selected}
    _beat()

    grades_result = _safe_fetch(
        "grades", warnings,
        lambda: _collect_keyed_grades(
            client, courses=courses, on_progress=_phase("grades"),
            make_key=make_key,
        ),
        failures,
    ) if "grades" in selected else None
    grades_snapshot: list[dict[str, Any]] | None = None
    if grades_result is not None:
        grades_snapshot = grades_result["grades"]
        grade_warnings = grades_result.get("warnings", [])
        failed_course_ids = set()
        for grade_warning in grade_warnings:
            failed_course_ids.add(grade_warning.get("course_id"))
            warnings.append(
                f"grades: {grade_warning.get('course_shortname', '?')}: "
                f"{grade_warning.get('message', '')}"
            )
        covered = [cid for cid in course_ids if cid not in failed_course_ids]
        if course_ids and not covered:
            # Grades is the one category that tolerates per-course
            # failures, and that tolerance has an edge: when *every*
            # gradebook fails, the collector still returns successfully
            # with an empty list. Recording that as a synced category
            # would report a run that read nothing as a success, reset the
            # failure streak, and close the credential circuit — which is
            # exactly what a revoked token looks like from here. An empty
            # result is only ever "no grades" when there was at least one
            # course it could have come from.
            grades_snapshot = None
            failures.append(worst_failure_class([
                str(grade_warning.get("failure_class") or "other")
                for grade_warning in grade_warnings
            ]))
            warnings.append(
                f"grades: no gradebook could be read for any of the "
                f"{len(course_ids)} enrolled course(s), so the category was "
                "skipped rather than recorded as empty"
            )
        else:
            scopes["grades"] = covered
    _beat()

    deadlines_snapshot = _safe_fetch(
        "deadlines", warnings,
        lambda: get_upcoming_deadlines(
            client, lookahead_days=lookahead_days, strict=True,
            courses=courses,
        ),
        failures,
    ) if "deadlines" in selected else None
    _beat()
    files_snapshot = _safe_fetch(
        "files", warnings,
        lambda: _fetch_file_metadata(
            client, courses=courses, on_progress=_phase("files"),
        ),
        failures,
    ) if "files" in selected else None
    _beat()
    forums_snapshot = _safe_fetch(
        "forums", warnings,
        lambda: _fetch_forum_discussions(
            client, courses=courses, on_progress=_phase("forums"),
        ),
        failures,
    ) if "forums" in selected else None
    _beat()

    # files and forums are deliberately strict inside their fan-outs: one
    # failed course or forum propagates and lands the whole category in
    # _safe_fetch as None. There is no "swallowed every unit" edge to
    # guard there the way there is for grades.
    #
    # Keyed on the selection, not on SYNC_CATEGORIES: an unselected
    # category must be absent rather than None, or the caller would read
    # "not collected" as "collection failed".
    collected: dict[str, list[dict[str, Any]] | None] = {
        "deadlines": deadlines_snapshot,
        "files": files_snapshot,
        "grades": grades_snapshot,
        "forums": forums_snapshot,
    }
    snapshots = {name: collected[name] for name in SYNC_CATEGORIES
                 if name in selected}
    return snapshots, scopes, warnings, failures


def sync_outcome(categories: dict[str, Any]) -> str:
    """Return ``success`` / ``partial`` / ``failed`` for a category map.

    The one rule the rest of Worsaga branches on: every category synced is
    a success, some is partial, none is a failure. A run that fetched
    nothing must never be reported the same way as a run that found
    nothing new.

    Only *selected* categories count. A category the run deliberately did
    not collect is not evidence about whether the site was reachable, so
    counting it would turn every minimised run into a permanent
    ``partial`` — a warning on every run, an outcome nobody can act on,
    and eventually one that is ignored. Entries without
    a ``selected`` key are treated as selected, so a category map from an
    older Worsaga (or a hand-built one in a test) reads exactly as before.
    """
    considered = [
        stats for stats in categories.values() if stats.get("selected", True)
    ]
    if not considered:
        return "failed"
    synced = sum(1 for stats in considered if stats.get("synced"))
    if synced == len(considered):
        return "success"
    return "partial" if synced else "failed"


def _empty_categories(
    categories: Sequence[str] = SYNC_CATEGORIES,
) -> dict[str, Any]:
    """Return the per-category stats for a run that collected nothing."""
    selected = set(categories)
    return {
        name: {"synced": False, "selected": name in selected, "items": 0,
               "new": 0, "updated": 0, "adopted": 0, "migrated": 0,
               "baseline": False}
        for name in SYNC_CATEGORIES
    }


def _resolved_cache_path(cache_path: str | Path | None) -> str:
    """Return the cache path as text without creating anything.

    The refusal paths below report where the cache *would* be; opening a
    :class:`~worsaga.cache.CacheStore` to find out would create the
    database, the directory, and the schema as a side effect of a run that
    is deliberately not happening.
    """
    return str(Path(cache_path) if cache_path else default_cache_path())


def _no_run_result(
    site: str,
    *,
    started_at: int,
    cache_path: str | Path | None,
    outcome: str,
    warning: str,
    categories: Sequence[str] = SYNC_CATEGORIES,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the result shape for a run that did not (or could not) go."""
    result: dict[str, Any] = {
        "site": site,
        "synced_at": started_at,
        "outcome": outcome,
        "categories": _empty_categories(categories),
        "selected_categories": list(categories),
        "changes": [],
        "warnings": [warning],
        "cache_path": _resolved_cache_path(cache_path),
    }
    if extra:
        result.update(extra)
    cleaned = sanitize_payload(result)
    _sendable_warnings(cleaned)
    return cleaned


def run_sync(
    client: MoodleClient,
    *,
    cache_path: str | Path | None = None,
    lookahead_days: int = SYNC_LOOKAHEAD_DAYS,
    now: int | None = None,
    on_progress: ProgressCallback | None = None,
    unattended: bool = False,
    categories: str | Sequence[str] | None = None,
    store_feedback: bool | None = None,
    index_path: str | Path | None = None,
    pause_on_unusable_state: bool = False,
) -> dict[str, Any]:
    """Sync metadata into the local cache and return detected changes.

    A run that synced anything ends by applying retention to this
    account's rows (:func:`resolve_retention`) and by checking the
    course list it fetched against what the cache holds: a course no
    longer in a complete list is marked as unenrolled, in the cache and
    in the search index at *index_path* (the default one when omitted)
    if that already holds this account's documents. The result reports
    both under ``retention`` and ``enrolment``, apart from ``changes``:
    neither is something that happened on Moodle.

    ``on_progress`` (default silent) is forwarded to the per-course /
    per-forum snapshot fan-outs so callers can show live progress while the
    network-bound fetch phase runs; the diff/write phase against the cache
    stays single-threaded.

    ``unattended=True`` marks a run nobody is watching — a ``watch`` cycle
    or the scheduled auto-sync. Those consult the credential circuit
    breaker first and refuse to touch the network while it is open,
    *and* collect the narrower :data:`UNATTENDED_SYNC_CATEGORIES` by
    default, some of them not every time (:func:`unattended_periods`): one
    left for a later run is reported as not selected, with the time it is
    due again in ``waits_until``. Foreground runs always attempt, because a
    successful one is what closes the circuit.

    ``pause_on_unusable_state=True`` stops a foreground run where an
    unattended one stops for a sync state file that cannot be used
    (``state_unreadable``), and for nothing else: an open circuit does
    not stop it. For a run an agent asks for, which may be asked for
    again and again with nobody watching, and with nothing able to record
    a rejected token nothing would ever turn it away.

    ``categories`` overrides that default either way — a comma-separated
    string or a sequence of names, validated by
    :func:`parse_sync_categories`. ``store_feedback`` overrides
    ``WORSAGA_SYNC_STORE_FEEDBACK``; see :func:`resolve_store_feedback`.

    The result always carries an ``outcome``: ``success``, ``partial``,
    ``failed``, or ``skipped`` (another process was already syncing this
    site), plus ``selected_categories``. ``skipped`` and circuit-refused
    runs make no requests at all.
    """
    started_at = int(time.time()) if now is None else int(now)
    site = client.base_url
    # The lock and the circuit breaker are both consulted before the first
    # request, so neither can be keyed by an account nobody has verified
    # yet. Both are keyed by the canonical origin instead — see the module
    # docstring for the lock, and :mod:`worsaga.syncstate` for why an
    # unattended run is single-account by construction anyway.
    origin = canonical_origin(site)
    # Resolved before anything else: an unusable selection is a
    # configuration error, and one that has to surface before a run makes
    # requests it may not have been allowed to make.
    selected = resolve_sync_categories(categories, unattended=unattended)
    periods = unattended_periods(categories) if unattended else {}
    keep_feedback = resolve_store_feedback(store_feedback)
    # Demo mode is offline and single-purpose: no lock file, no
    # cross-process state, nothing left behind on the user's machine.
    is_demo = bool(getattr(client, "is_demo", False))
    # Fabricated rows never land in the user's real cache; see
    # :func:`worsaga.cache.demo_cache_path`.
    cache_path = demo_routed_path(
        cache_path, demo=is_demo, sibling=demo_cache_path,
    )

    def _refused_by_circuit() -> dict[str, Any] | None:
        """Return the refusal for an open circuit, or None to go ahead.

        Also for a state file that is there and cannot be used. Read as
        no circuit, and with nothing recordable in it, it would let every
        unattended run go back to the site with a token it had rejected.
        """
        if not (unattended or pause_on_unusable_state) or is_demo:
            return None
        problem = state_problem()
        if problem is not None:
            message = (
                f"unattended syncs are paused, and this run made no request: "
                f"{problem}, so whether the site turned away an earlier sync "
                f"cannot be told. {STATE_REMEDY}; a 'worsaga sync' you start "
                "yourself still runs"
            )
            # The result says where the file is; this line, which an MCP
            # host may show among the server's logs, does not.
            logger.info(
                "Skipping the sync of %s: the sync state file cannot be "
                "used, so no request was made", site,
            )
            return _no_run_result(
                site,
                started_at=started_at,
                cache_path=cache_path,
                outcome="failed",
                warning=message,
                categories=selected,
                extra={"state_unreadable": True},
            )
        if not unattended:
            return None
        blocked = circuit_state(origin)
        if blocked is None:
            return None
        # Not a warning: the result carries the same sentence, and every
        # surface prints a result's warnings. Logged at that level too, a
        # watch said it twice a cycle.
        logger.info(
            "Skipping the unattended sync of %s: %s",
            site, circuit_message(blocked),
        )
        return _no_run_result(
            site,
            started_at=started_at,
            cache_path=cache_path,
            outcome="failed",
            warning=circuit_message(blocked),
            categories=selected,
            extra={
                "circuit_open": True,
                "failure_class": str(blocked.get("failure_class") or "auth"),
            },
        )

    refusal = _refused_by_circuit()
    if refusal is not None:
        return refusal

    # A run nobody is watching must hold the lock to go: where the lock
    # file cannot even be created, it is skipped rather than run unlocked
    # alongside whatever else is unattended on this machine. A run a
    # person started warns and carries on.
    lock = None if is_demo else SyncLock(
        origin, _resolved_cache_path(cache_path), required=unattended,
    )
    if lock is not None and not lock.acquire():
        logger.info("Sync of %s skipped: %s", site, lock.skip_message())
        result = _no_run_result(
            site,
            started_at=started_at,
            cache_path=cache_path,
            outcome="skipped",
            warning=lock.skip_message(),
            categories=selected,
            extra={"skipped_reason": lock.skipped_reason},
        )
        record_outcome(
            origin, "skipped", now=started_at,
            skipped_reason=lock.skipped_reason,
        )
        return result

    try:
        # Asked again now that the lock is held. The sync that held it a
        # moment ago may be the one that was just told the token is no
        # good, and its verdict was not there to read the first time.
        refusal = _refused_by_circuit()
        if refusal is not None:
            return refusal
        return _run_sync_locked(
            client,
            site=site,
            origin=origin,
            started_at=started_at,
            cache_path=cache_path,
            lookahead_days=lookahead_days,
            now=now,
            on_progress=on_progress,
            is_demo=is_demo,
            heartbeat=None if lock is None else lock.touch,
            selected=selected,
            periods=periods,
            store_feedback=keep_feedback,
            index_path=index_path,
        )
    finally:
        # Always, including on MoodleWriteAttemptError and KeyboardInterrupt:
        # a lock left behind by an exception would block every later sync
        # until the TTL expired.
        if lock is not None:
            lock.release()


def _run_sync_locked(
    client: MoodleClient,
    *,
    site: str,
    origin: str,
    started_at: int,
    cache_path: str | Path | None,
    lookahead_days: int,
    now: int | None,
    on_progress: ProgressCallback | None,
    is_demo: bool,
    heartbeat: Callable[[], None] | None = None,
    selected: Sequence[str] = SYNC_CATEGORIES,
    periods: Mapping[str, int] | None = None,
    store_feedback: bool = False,
    index_path: str | Path | None = None,
) -> dict[str, Any]:
    """Collect, diff, and write one sync run. The lock is already held."""
    warnings: list[str] = []
    failures: list[str] = []
    policy = resolve_retention()
    retention: dict[str, Any] = {
        "changes_days": policy["changes_days"],
        "disappeared_days": policy["disappeared_days"],
        "keep_unenrolled": policy["keep_unenrolled"],
        "applied": False,
    }
    enrolment: dict[str, Any] = {"checked": False}
    #: What this run leaves for a later one, and from when that one takes it.
    waits_until: dict[str, int] = {}

    def _finish(result: dict[str, Any]) -> dict[str, Any]:
        """Attach the outcome, record it for later runs, and return it."""
        outcome = sync_outcome(result["categories"])
        result["outcome"] = outcome
        if outcome == "failed":
            result["failure_class"] = worst_failure_class(failures)
        if not is_demo:
            record_outcome(
                origin, outcome,
                failure_class=result.get("failure_class"),
                now=started_at,
            )
        # Sanitised here, where the result is made, and after every
        # fingerprint has been computed from the fetched values. The
        # change events are built from what Moodle sent, and this
        # function is called by more than the two surfaces that redact
        # their own output: a watch loop's callbacks, and any caller of
        # the package. A boundary that redacts whole strings also comes
        # too late for one that has already been cut short for a table
        # column. What is returned now matches what was stored and what
        # the replay hands back.
        cleaned = sanitize_payload(result)
        _leave_out_unsendable_changes(cleaned)
        _sendable_warnings(cleaned)
        return cleaned

    def _nothing_written(path: str, *, refused: bool) -> dict[str, Any]:
        """Return the result of a run that wrote no rows at all.

        Every category is unsynced here, so this is "failed" — which is
        the point: a run that wrote nothing used to be indistinguishable
        from a completely successful one that happened to find nothing.
        """
        categories = _empty_categories(selected)
        for name, until in waits_until.items():
            categories[name]["waits_until"] = until
        return _finish({
            "site": site,
            "synced_at": started_at,
            "categories": categories,
            "selected_categories": list(selected),
            "changes": [],
            "warnings": warnings,
            "cache_path": path,
            "retention": retention,
            "enrolment": enrolment,
            # Which of the two it was, for anything that reports this
            # run in its own words. Both write nothing and both are
            # "failed", but only one of them failed to *fetch*: a
            # store this build declines to write into is not a Moodle
            # that could not be reached, and a caller that says
            # otherwise sends the user to check a connection that is
            # fine.
            "write_refused": refused,
        })

    def _refused(refusal: str, path: str) -> dict[str, Any]:
        # Not the words for an unverified run: a cache a newer Worsaga
        # wrote is not a run that failed to authenticate, and telling
        # somebody to check their credentials when the answer is
        # "upgrade" wastes their evening.
        logger.warning(
            "Nothing was written to the local sync cache: %s", refusal,
        )
        warnings.append(f"nothing was written to the local cache: {refusal}")
        return _nothing_written(path, refused=True)

    # Asked before the fan-out, and without opening the cache: the answer
    # comes from a read-only look at the version marker. A cache this
    # build will not write into makes every request below pointless, and
    # each of them is a request to somebody else's server — a sync of a
    # few courses is a dozen or more.
    refusal = write_refusal(cache_path)
    if refusal is not None:
        return _refused(refusal, _resolved_cache_path(cache_path))

    def _not_due_yet() -> Iterable[str]:
        """Work out what this run leaves for a later one, and until when."""
        for name, period in (periods or {}).items():
            last = read_category_synced_at(
                site, name, cache_path, principal=known_principal(client),
            )
            # A time ahead of this run's is a clock put back since, and
            # says nothing about how long ago that was.
            if last is None or last > started_at:
                continue
            due = last + period - _PERIOD_SLACK_SECONDS
            if started_at < due:
                waits_until[name] = due
        if not set(selected) - set(waits_until):
            # A run that would collect nothing has nothing to wait for.
            waits_until.clear()
        return waits_until

    listed = _CourseListRecorder(client)
    snapshots, scopes, warnings, failures = _collect_snapshots(
        listed, lookahead_days=lookahead_days, on_progress=on_progress,
        heartbeat=heartbeat, categories=selected, make_key=True,
        leave_out=_not_due_yet if periods else None,
    )
    selected = [name for name in selected if name not in waits_until]
    enrolled = complete_enrolment(listed.courses)

    def _unattributed(path: str) -> dict[str, Any]:
        logger.warning(
            "Nothing could be fetched from %s this run, so the account "
            "behind it was never verified. Every cached row is filed "
            "under the account that collected it, so no rows and no run "
            "record were written to %s. Check the connection and "
            "credentials and sync again.",
            site, path,
        )
        warnings.append(
            "nothing was written to the local cache: no Moodle call "
            "succeeded, so this run could not be attributed to any "
            "account"
        )
        return _nothing_written(path, refused=False)

    if (
        selected
        and all(snapshots.get(name) is None for name in selected)
        and known_principal(client) is None
    ):
        # No call succeeded, so there is no account to file anything
        # under and nothing for the cache to do: the run ends here
        # without opening it. What it has to say must be recorded
        # whatever state the cache is in, a rejected token above all,
        # which is what keeps the next unattended run from presenting it
        # again. Left to the cache, a directory that had gone read-only
        # turned that verdict into an exception and the circuit never
        # opened.
        #
        # A run that did verify its account and then fetched nothing
        # carries on: the cache still has to learn that this account
        # exists, or a later reader with no identity of its own could
        # take another account's rows for the only ones there are.
        return _unattributed(_resolved_cache_path(cache_path))

    categories: dict[str, Any] = {}
    changes: list[dict[str, Any]] = []

    try:
        opened = CacheStore(cache_path)
    except StoreUnreadableError as exc:
        # Readable when the run started and not now. Everything was
        # fetched and none of it can be written, which is the same
        # answer as a cache that refuses, in the cache's own words.
        return _refused(str(exc), _resolved_cache_path(cache_path))
    except _STORAGE_ERRORS as exc:
        # The file or its directory cannot be created or opened at all,
        # or the store's tables could not be made in it (a disk that
        # filled up while they were written). The same answer again, and
        # for the same reason it has to be an answer rather than an
        # exception: the run still has an outcome, and everything that
        # acts on outcomes reads it from the record.
        return _refused(
            f"the cache could not be opened ({_storage_error_text(exc)})",
            _resolved_cache_path(cache_path),
        )

    def _write_rows(cache: CacheStore) -> dict[str, Any] | None:
        """Diff and write this run in one transaction, and commit it.

        Returns the finished result of a run that ends without writing,
        or None once the rows are committed.
        """
        # Asked again of the store itself, which is the authority (the
        # look above can be overtaken by another process), and asked
        # before the write lock rather than under it: a transaction on a
        # file this run will not write into only holds up the build that
        # can.
        if cache.refuses_writes is not None:
            return _refused(cache.refuses_writes, str(cache.path))
        # Serialize the diff/write phase: a concurrent sync waits here
        # and then diffs against the committed state instead of racing
        # this one and double-recording the same events.
        cache.begin_immediate()
        # First statement in the transaction, and the principal is read
        # here rather than before the fan-out: every authenticated read
        # injects the user id, so a collection that produced anything has
        # already verified the client. That principal *is* the key this
        # run writes under — no principal, no key, nothing written, and
        # that holds for an empty cache as much as for a full one.
        principal = known_principal(client)
        scope = None if principal is None else scope_key(site, principal)
        if scope is None or not cache.bind_principal(scope, principal):
            return _unattributed(str(cache.path))
        # Rows an earlier Worsaga stored under a key that carried a
        # credential move to the key they would be written under now,
        # before anything is looked up by it.
        cache.scrub_keys(scope)
        for name in SYNC_CATEGORIES:
            if name not in snapshots:
                # Not selected. Nothing is fetched, diffed, written, or
                # expired: the cached rows, the category state, and the
                # change history stay exactly as the last run that did
                # collect this category left them, so re-enabling it later
                # resumes from that baseline rather than re-reporting
                # everything.
                categories[name] = {"synced": False, "selected": False,
                                    "items": 0, "new": 0, "updated": 0,
                                    "adopted": 0, "migrated": 0,
                                    "baseline": False}
                if name in waits_until:
                    categories[name]["waits_until"] = waits_until[name]
                continue
            snapshot = snapshots[name]
            if snapshot is None:
                categories[name] = {"synced": False, "selected": True,
                                    "items": 0, "new": 0, "updated": 0,
                                    "adopted": 0, "migrated": 0,
                                    "baseline": False}
                continue

            spec = _CATEGORIES[name]
            prior_state = cache.get_category_state(scope, name)
            baseline = prior_state is None
            prior_coverage = (
                None if prior_state is None else prior_state["coverage"]
            )
            prior_coverage_set = (
                None if prior_coverage is None else set(prior_coverage)
            )
            prior = cache.get_items(scope, name)
            # Items retention removed while they were gone from Moodle,
            # by the digest of their key. One that is back is not new.
            forgotten = cache.forgotten_keys(scope, name)
            new_count = updated_count = adopted_count = migrated_count = 0

            for raw_payload in snapshot:
                payload = spec.prepare(
                    raw_payload, store_feedback=store_feedback,
                )
                # The key the store will file this under, which is what
                # the lookup has to use as well: a key holding a
                # credential is stored without it, and looking it up raw
                # would miss the row on every run and report it as new.
                item_key = sanitize_key(spec.key_fn(payload))
                fingerprint = spec.fingerprint(payload)
                old = prior.get(item_key)
                returning = False
                if old is None and forgotten:
                    digest = forgotten_digest(item_key)
                    if digest in forgotten:
                        forgotten.discard(digest)
                        cache.drop_forgotten(scope, name, digest)
                        returning = True

                change: dict[str, Any] | None = None
                if old is None and not baseline:
                    in_prior_coverage = (
                        prior_coverage_set is None
                        or spec.scope_fn is None
                        or spec.scope_fn(payload) in prior_coverage_set
                    )
                    if returning:
                        # Seen by an earlier run, gone for longer than the
                        # disappeared-item window, and back. What it was
                        # like before is not kept, so nothing can be said
                        # about how it changed; calling it new would be
                        # wrong. It is taken in quietly, as an item of a
                        # course the last run could not read is.
                        adopted_count += 1
                    elif in_prior_coverage:
                        new_count += 1
                        if spec.new_item_is_change(payload):
                            change = _build_change(
                                spec, spec.new_kind, payload,
                                before=None, detected_at=started_at,
                            )
                    else:
                        # The item's course was not covered by the last
                        # successful sync — adopt it silently instead of
                        # reporting a spurious change.
                        adopted_count += 1
                elif old is not None and old["fingerprint"] != fingerprint:
                    state = spec.fingerprint_state(old["fingerprint"])
                    before = _stored_record(old)
                    if state == "legacy":
                        before = spec.restated(before)
                    if state == "current":
                        updated_count += 1
                        change = _build_change(
                            spec, spec.updated_kind, payload,
                            before=before,
                            detected_at=started_at,
                        )
                    elif state == "legacy":
                        # The row was written by a Worsaga that
                        # fingerprinted different fields, so the two hashes
                        # are not comparable and the difference between
                        # them says nothing about Moodle. Adopt the new
                        # shape rather than announcing that every grade
                        # changed the day the user upgraded — a report like
                        # that teaches people to ignore reports.
                        #
                        # But adopt it *without* going blind: the fields
                        # that mean the same thing either side of the
                        # change are still comparable, so a grade that
                        # really did move is reported on this run as well.
                        # Migration and a real change are not alternatives.
                        migrated_count += 1
                        if spec.migration_changed(before, payload):
                            updated_count += 1
                            change = _build_change(
                                spec, spec.updated_kind, payload,
                                before=before,
                                detected_at=started_at,
                            )
                    else:
                        # Empty, truncated, or tagged with a version this
                        # build does not know (a row written by a newer
                        # Worsaga). Nothing about it can be compared, so it
                        # is adopted quietly and noted for a debug log
                        # rather than turned into a diff nobody can trust.
                        migrated_count += 1
                        logger.debug(
                            "adopting an unrecognised %s fingerprint for %s "
                            "on %s without reporting a change",
                            name, item_key, site,
                        )

                if change is not None:
                    # Reported as stored: the store may leave out a digest
                    # it cannot key, and a replay of this event must show
                    # what this run showed.
                    stored = cache.record_change(
                        scope, name, item_key, change, now=started_at,
                    )
                    changes.append({**stored, "category": name, "item_key": item_key})

                cache.upsert_item(
                    scope, name, item_key, fingerprint, payload, now=started_at,
                )

            cache.set_category_state(
                scope, name, now=started_at, coverage=scopes.get(name),
            )
            categories[name] = {
                "synced": True,
                "selected": True,
                "items": len(snapshot),
                "new": new_count,
                "updated": updated_count,
                "adopted": adopted_count,
                "migrated": migrated_count,
                "baseline": baseline,
            }

        finished_at = int(time.time()) if now is None else int(now)
        outcome = sync_outcome(categories)
        # A run that synced nothing does not advance "last synced at".
        # ``sync_runs`` is the only source for that timestamp, and a
        # totally failed run left no rows and no category state behind
        # either, so recording it would tell every status surface the data
        # is fresh at the exact moment it stopped being fresh.
        if outcome != "failed":
            cache.record_sync_run(scope, started_at, finished_at, {
                "categories": categories,
                "selected_categories": list(selected),
                "changes": len(changes),
                "warnings": warnings,
                "outcome": outcome,
            })
            # Last, in the same transaction: every row the diff needed has
            # been read by now, and a run that fails to commit prunes
            # nothing either.
            # Reported only once the commit has landed: a run whose write
            # is rolled back removed nothing, whatever this worked out.
            written["scope"] = scope
            written["retention"], written["enrolment"] = _apply_retention(
                cache, scope, now=started_at, policy=policy,
                enrolled=enrolled, scopes=scopes,
                synced=[
                    name for name, stats in categories.items()
                    if stats.get("synced")
                ],
            )
        cache.commit()
        return None

    written: dict[str, Any] = {}

    ended: dict[str, Any] | None = None
    committed = False
    try:
        with opened as cache:
            ended = _write_rows(cache)
            committed = ended is None
    except _STORAGE_ERRORS as exc:
        if ended is None and not committed:
            # A full disk, a write lock another process would not give
            # up, a commit that failed: whatever the transaction held was
            # rolled back as the store closed, and the run is answered
            # like any other that wrote nothing. What it found out about
            # the credentials is in *failures*, and reaches the record
            # through this answer as it would have through a clean one.
            return _refused(
                f"the cache could not be written ({_storage_error_text(exc)})",
                str(opened.path),
            )
        # Only closing the store failed, after the run was settled: its
        # rows are committed, or it ended before writing and has already
        # been recorded. Neither is undone by a handle that would not
        # close.
        logger.warning(
            "could not close the local sync cache at %s: %s",
            opened.path, _storage_error_text(exc),
        )
    if ended is not None:
        return ended
    if "retention" in written:
        retention.update(written["retention"])
        enrolment.update(written["enrolment"])
        _update_index_enrolment(
            client, site=site, scope=written["scope"], now=started_at,
            policy=policy, enrolled=enrolled, index_path=index_path,
            retention=retention, enrolment=enrolment, warnings=warnings,
        )

    return _finish({
        "site": site,
        "synced_at": started_at,
        "categories": categories,
        "selected_categories": list(selected),
        "changes": changes,
        "warnings": warnings,
        "cache_path": str(opened.path),
        "retention": retention,
        "enrolment": enrolment,
    })


def _apply_retention(
    cache: CacheStore,
    scope: str,
    *,
    now: int,
    policy: dict[str, Any],
    enrolled: dict[int, str] | None,
    scopes: dict[str, list[Any] | None],
    synced: list[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Check the enrolment and prune *scope*, inside the run's transaction.

    Returns the ``retention`` and ``enrolment`` reports. Nothing is
    pruned while a retention setting is unusable (see
    :func:`resolve_retention`). Only the change history is pruned when
    the course list this run fetched cannot be taken as complete
    (:func:`complete_enrolment`): without it there is no telling which
    courses were read, so no row can be called disappeared, and no
    unenrolled course can be said to be still gone.
    """
    enrolment: dict[str, Any] = {"checked": False}
    if enrolled is not None:
        enrolment = {"checked": True, **cache.apply_enrolment(
            scope, enrolled, now=now, course_of=_course_of,
        )}
    if policy["problems"]:
        retention = {
            "applied": False,
            "reason": "; ".join(policy["problems"]) + ", so nothing was pruned",
        }
    else:
        covered: dict[str, Callable[[int | None], bool]] = {}
        if enrolled is not None:
            for name in synced:
                # Grades is read course by course and tolerates a course
                # that fails; every other category fails whole, so what
                # it covered is the course list itself.
                coverage = scopes.get(name) if name == "grades" else None
                ids = set(enrolled) if coverage is None else {
                    course_id for course_id in (
                        course_id_of(value) for value in coverage
                    ) if course_id is not None
                }
                covered[name] = ids.__contains__
        removed = cache.prune_expired(
            scope, now=now,
            changes_days=policy["changes_days"],
            disappeared_days=(
                policy["disappeared_days"] if enrolled is not None else 0
            ),
            keep_unenrolled=policy["keep_unenrolled"],
            covered=covered, course_of=_course_of,
        )
        retention = {"applied": True, "removed": removed}
    if enrolled is not None:
        enrolment["no_longer_enrolled"] = _unenrolled_report(
            cache.unenrolled_courses(scope), policy,
        )
        enrolment["deleted"] = (
            retention.get("removed", {}).get("unenrolled_courses", [])
        )
    return retention, enrolment


def _unenrolled_report(
    marks: dict[int, dict[str, Any]], policy: dict[str, Any],
) -> list[dict[str, Any]]:
    """Describe each unenrolled course, with when retention will delete it."""
    days = policy["disappeared_days"]
    keep = policy["keep_unenrolled"] or not days or policy["problems"]
    return [
        {
            "course_id": course_id,
            "course_shortname": mark["shortname"],
            "since": mark["since"],
            "delete_after": None if keep else mark["since"] + days * 86400,
        }
        for course_id, mark in sorted(marks.items())
    ]


def _update_index_enrolment(
    client: Any,
    *,
    site: str,
    scope: str,
    now: int,
    policy: dict[str, Any],
    enrolled: dict[int, str] | None,
    index_path: str | Path | None,
    retention: dict[str, Any],
    enrolment: dict[str, Any],
    warnings: list[str],
) -> None:
    """Carry this run's course list over to the search index, if it has one.

    The index holds the course text itself, and it is rebuilt only when
    somebody runs ``worsaga index``; a scheduled sync is what notices
    that a course is gone. So the sync applies the same check to the
    index (:meth:`worsaga.textindex.TextIndexStore.apply_enrolment`) — but
    only to an index that exists and already holds this account's
    documents: a sync does not create an index, or stamp one for an
    account that never built it.

    Never fails the run. What it says about a failure names no file and
    quotes no store's sentence, because sync results are handed to MCP
    hosts as they are.
    """
    if enrolled is None:
        return
    from worsaga.textindex import (
        IndexFormatError,
        TextIndexStore,
        _resolved_index_path,
        default_index_path,
    )

    try:
        # Where the index is can fail to be worked out too (demo's file
        # being, by overrides, another location's), and that is no more
        # a reason to fail a run whose cache has committed than an index
        # that will not open.
        resolved = _resolved_index_path(
            index_path, demo=bool(getattr(client, "is_demo", False)),
        )
        path = Path(resolved) if resolved else default_index_path()
        if not path.is_file():
            return
        with TextIndexStore(path) as store:
            if store.refuses_writes is not None:
                return
            if store.get_principal(scope) is None:
                return
            report = store.apply_enrolment(
                scope, enrolled, now=now,
                disappeared_days=(
                    0 if policy["problems"] else policy["disappeared_days"]
                ),
                keep_unenrolled=policy["keep_unenrolled"],
            )
    except IndexFormatError as exc:
        warnings.append(f"the search index was not updated: {exc}")
        return
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        logger.debug("could not update the search index's courses", exc_info=True)
        warnings.append(
            "the search index could not be opened to update which courses "
            f"are still enrolled ({type(exc).__name__}); 'worsaga index' "
            "will do it"
        )
        return
    enrolment["index_checked"] = True
    if retention.get("applied"):
        retention.setdefault("removed", {})["index_documents"] = report[
            "documents_removed"
        ]


def _leave_out_unsendable_changes(result: dict[str, Any]) -> None:
    """Drop from *result* the change events no UTF-8 encoder will take.

    A title a site sent with a lone surrogate in it, which JSON decodes
    without complaint, is recorded like any other event, and the replay
    already leaves such an event out (:func:`worsaga.cache._replayable`):
    nothing can send it. In the run's own answer it made the whole result
    unsendable, so a sync that had worked reached an MCP host as a
    failure. It is left out here as well, and a warning says so.
    """
    changes = result.get("changes")
    if not isinstance(changes, list):
        return
    kept = []
    for change in changes:
        try:
            json.dumps(change, ensure_ascii=False).encode("utf-8")
        except (UnicodeEncodeError, RecursionError, TypeError, ValueError):
            continue
        kept.append(change)
    left_out = len(changes) - len(kept)
    if not left_out:
        return
    result["changes"] = kept
    one = left_out == 1
    result.setdefault("warnings", []).append(
        f"{left_out} change {'event was' if one else 'events were'} left "
        f"out of this answer because the site sent text in "
        f"{'it' if one else 'them'} that cannot be encoded as UTF-8; the "
        f"cache keeps {'it' if one else 'them'}, and the change history "
        f"leaves {'it' if one else 'them'} out too"
    )


def _sendable_warnings(result: dict[str, Any]) -> None:
    """Escape what no UTF-8 encoder will take in *result*'s warnings.

    A warning quotes what it is about: a course's short name, the reason
    a gradebook was refused, the text of an exception, a lock file's
    record. Any of those can hold a lone surrogate, which JSON decodes
    without complaint, and one of them in one warning made the whole
    result unsendable, so a host was handed an encoding error in place
    of the run's outcome. Escaped as a course name in a warning already
    is (:func:`worsaga.cache.storable_text`): the warning still says
    which character was there.
    """
    warnings = result.get("warnings")
    if isinstance(warnings, list):
        result["warnings"] = [storable_text(str(w)) for w in warnings]


#: What the cache phase of a sync can fail with that is the store's
#: trouble rather than a bug: SQLite's own errors, the operating system's,
#: and a store that refuses to be written.
_STORAGE_ERRORS = (sqlite3.Error, OSError, StoreRefusedError)


def _storage_error_text(exc: BaseException) -> str:
    """Return a storage failure in the words of whoever reported it.

    ``str()`` of an ``OSError`` repeats the file name, which every message
    built from this already gives; the system's own wording is the part
    worth reading.
    """
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    return str(exc) or type(exc).__name__


def _stored_record(old: dict[str, Any]) -> dict[str, Any] | None:
    """Return a cached row's payload when it is a record, else ``None``.

    The diff reads fields off it, and the cache hands back whatever a row
    decodes to — ``None`` for one that would not decode, and any JSON
    value for one that did. Something that is not a record has no fields
    to compare, so the change is reported with no "before" view rather
    than raising out of the write transaction and failing the whole run.
    """
    payload = old.get("payload")
    return payload if isinstance(payload, dict) else None


def _build_change(
    spec: _Category,
    kind: str,
    payload: dict[str, Any],
    *,
    before: dict[str, Any] | None,
    detected_at: int,
) -> dict[str, Any]:
    course_id, course_shortname = spec.course_fn(payload)
    return change_record(
        kind=kind,
        title=spec.title_fn(payload),
        detected_at=detected_at,
        course_id=course_id,
        course_shortname=course_shortname,
        before=spec.diff_view(before),
        after=spec.diff_view(payload),
    )


def _without_feedback_text(change: dict[str, Any]) -> dict[str, Any]:
    """Return *change* with any feedback text dropped from its diff views.

    Belt over the migration's braces. Recorded events are written without
    feedback text and the cache scrubs the ones an older Worsaga wrote,
    but this is the surface an agent reads, and it is worth one dict
    comprehension to make "a change event never carries the words" true of
    the replay itself rather than only of everything that writes to it.
    """
    cleaned = dict(change)
    for side in ("before", "after"):
        view = cleaned.get(side)
        if isinstance(view, dict) and "feedback" in view:
            cleaned[side] = {
                field: value for field, value in view.items()
                if field != "feedback"
            }
    return cleaned


def get_recent_changes(
    site: str,
    *,
    cache_path: str | Path | None = None,
    since_days: int = 7,
    since_ts: int | None = None,
    category: str | None = None,
    categories: tuple[str, ...] | frozenset[str] | None = None,
    limit: int = 500,
    principal: int | None = None,
    include_unenrolled: bool = False,
) -> list[dict[str, Any]]:
    """Return change events recorded by previous syncs, newest first.

    ``since_ts`` (a Unix timestamp) takes precedence over ``since_days``
    so callers with sub-day windows are not rounded up to whole days.

    Events about a course the account is no longer enrolled in are left
    out unless *include_unenrolled*; see :func:`unenrolled_courses` for
    the list, which is how a caller says what it left out.

    *categories*, when given, is every category the caller may be shown.
    It goes to the store, which never selects a row outside it, so an
    event that is withheld cannot use up a place in *limit* either.
    ``None`` (the default, and what ``worsaga changes`` passes) withholds
    nothing; *category* narrows within it. The MCP server passes the
    categories its capability profile includes.

    Events belong to the account that recorded them. *principal* — a user
    id this process has **already** verified, never a fetched or
    configured one — names that account exactly. Without it the account is
    resolved from the cache: the single one it holds for this site, which
    is the ordinary case and behaves exactly as before, or nothing at all
    when it holds several and this call cannot say which is asking. See
    :mod:`worsaga.principal`.

    Reads the local cache and makes no request. Opening the cache can
    still *write* to it: the first open of a database an older Worsaga
    wrote runs the one-time migrations (see
    :class:`worsaga.cache.CacheStore`), which remove text and re-key rows
    rather than collecting anything.
    """
    if category is not None and category not in SYNC_CATEGORIES:
        raise ValueError(
            f"unknown category '{category}'. "
            f"Valid categories: {', '.join(SYNC_CATEGORIES)}"
        )
    if since_ts is None:
        since_ts = int(time.time()) - max(0, since_days) * 86400
    # The demo site's history is in demo's own file, where a demo sync
    # put it.
    with CacheStore(cache_path_for(site, cache_path)) as cache:
        scope = cache.read_scope(site, principal)
        if scope is None:
            _warn_if_ambiguous(cache, site)
            return []
        marks = {} if include_unenrolled else cache.unenrolled_courses(scope)
        events = cache.get_changes(
            scope, since_ts=int(since_ts), category=category,
            categories=categories, limit=limit,
            hide=course_matcher(marks) if marks else None,
        )
    return [_without_feedback_text(event) for event in events]


def unenrolled_courses(
    site: str,
    *,
    cache_path: str | Path | None = None,
    principal: int | None = None,
) -> list[dict[str, Any]]:
    """Return the courses the cache records this account has left.

    Each with ``course_id``, ``course_shortname``, ``since`` and
    ``delete_after`` (None while they are kept). The account is resolved
    as :func:`get_recent_changes` resolves it, and nothing is fetched.
    """
    with CacheStore(cache_path_for(site, cache_path)) as cache:
        scope = cache.read_scope(site, principal)
        marks = {} if scope is None else cache.unenrolled_courses(scope)
    return _unenrolled_report(marks, resolve_retention())


def _warn_if_ambiguous(cache: CacheStore, site: str) -> None:
    """Say why an offline read found nothing, when the reason is ambiguity.

    Only when there genuinely is more than one account's history in the
    cache for this site. An empty cache is not ambiguous, and saying
    anything about it would turn a normal first run into a warning.
    """
    if len(cache.scopes_for(site)) > 1:
        logger.warning(
            "The local cache holds changes for more than one Moodle account "
            "on %s and this read verified none of them, so it reported "
            "nothing rather than guess whose history to show. A read from "
            "the command line never verifies one, so keep each account's "
            "cache in a file of its own (WORSAGA_CACHE_PATH), or remove "
            "every account's rows with 'worsaga purge --cache --all-accounts "
            "--yes' "
            "and sync again. Through the MCP server, a sync earlier in the "
            "same session verifies the account.", site,
        )


def last_sync_at(
    site: str,
    *,
    cache_path: str | Path | None = None,
    principal: int | None = None,
) -> int | None:
    """Return the finish time of *principal*'s most recent sync of *site*.

    Resolves the account the same way :func:`get_recent_changes` does.
    """
    with CacheStore(cache_path_for(site, cache_path)) as cache:
        scope = cache.read_scope(site, principal)
        return None if scope is None else cache.last_sync_at(scope)


__all__ = [
    "DEFAULT_RETAIN_CHANGES_DAYS",
    "DEFAULT_RETAIN_DISAPPEARED_DAYS",
    "FEEDBACK_HASH_CHARS",
    "KEEP_UNENROLLED_ENV",
    "RETAIN_CHANGES_ENV",
    "RETAIN_DISAPPEARED_ENV",
    "STORE_FEEDBACK_ENV",
    "SYNC_CATEGORIES",
    "SYNC_CATEGORIES_ENV",
    "SYNC_LOOKAHEAD_DAYS",
    "UNATTENDED_SYNC_CATEGORIES",
    "collect_snapshots",
    "complete_enrolment",
    "default_cache_path",
    "feedback_hash",
    "get_recent_changes",
    "last_sync_at",
    "parse_sync_categories",
    "resolve_retention",
    "resolve_store_feedback",
    "resolve_sync_categories",
    "run_sync",
    "sync_outcome",
    "unenrolled_courses",
]
