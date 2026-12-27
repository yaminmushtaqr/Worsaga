"""CLI entrypoint for worsaga.

Usage:
    worsaga courses              List enrolled courses
    worsaga deadlines [--days N] Show upcoming deadlines
    worsaga contents <id|code>   Show course sections & modules
    worsaga materials <id|code>  Discover downloadable materials
    worsaga download <id|code>   Download a material file
    worsaga extract <id|code>    Extract per-page text from a material
    worsaga grades [id|code]     Show grade items
    worsaga assignments [id|code] Show assignment statuses
    worsaga forums <id|code>     Show course forums
    worsaga updates [id|code]    Show recent forum updates
    worsaga notifications        Show Moodle notifications
    worsaga inbox                Show Moodle messages
    worsaga digest               Show a live study digest
    worsaga calendar [id|code]   Show calendar events
    worsaga summary <id|code>    Generate weekly study summary
    worsaga search <id|code> <q> Search course content by keyword
    worsaga index [id|code]      Build the local full-text search index
    worsaga search-text <q>      Search indexed material text (no network)
    worsaga study-pack <id|code> Export a Markdown study pack for a week
    worsaga sync                 Sync metadata to the local cache
    worsaga changes              Show changes detected by syncs
    worsaga watch                Foreground sync loop with notifications
    worsaga auto-sync <action>   Manage the scheduled background sync
    worsaga doctor               Check auth and connectivity
    worsaga config [path]        Show where everything is stored
    worsaga purge                Show, and with --yes delete, local data
    worsaga logout               Remove the stored Moodle token
    worsaga setup                Guided first-time configuration
    worsaga update               Show how to upgrade this copy

Demo mode (no credentials, no network):
    worsaga --demo courses
    worsaga --demo summary ECON101 --week 3
    (or set WORSAGA_DEMO=1)
"""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import getpass
import json
import os
import re
import sys
import threading
import traceback
import warnings
import urllib.error
from pathlib import Path
from typing import Callable

from worsaga.banner import print_banner, should_show_banner
from worsaga.assignments import get_assignments as get_assignments_data
from worsaga.calendar import get_calendar_events as get_calendar_events_data
from worsaga.client import (
    AssignmentNotFoundError,
    CourseNotFoundError,
    ForumNotFoundError,
    MoodleClient,
    MoodleRateLimitedError,
    MoodleRequestError,
    is_service_disabled_error,
)
from worsaga.courses import (
    CourseAmbiguousError,
    CourseResolutionError,  # noqa: F401  re-exported for backward compat / tests
    course_label,
    numeric_course_id,
    resolve_course_id as _resolve_course_id,
    shown_course_code,
)
from worsaga.models import as_int, clean_text
from worsaga import credstore, secureio
from worsaga.config import (
    DEFAULT_CONFIG_PATH,
    MoodleConfig,
    _PLATFORM_CONFIG_DIR,
    _find_config_file,
    canonical_moodle_url,
    default_downloads_dir,
    default_state_dir,
    describe_token,
    move_token_to_store,
    read_config_quietly,
    refuse_token_in_url,
    test_connection,
    tidy_store_entries,
    whole_userid,
)
from worsaga.cache import (
    CacheStore,
    cache_path_for,
    course_matcher,
    default_cache_path,
    demo_cache_path,
)

from worsaga.deadlines import get_upcoming_deadlines
from worsaga.demo import DemoMoodleClient, demo_mode_enabled
from worsaga.digest import _SaysSoBeforeForumPosts
from worsaga.digest import get_digest as get_digest_data
from worsaga.forums import get_course_forums as get_course_forums_data
from worsaga.forums import get_forum_discussions as get_forum_discussions_data
from worsaga.forums import get_latest_updates as get_latest_updates_data
from worsaga.grades import collect_grades as collect_grades_data
from worsaga.grades import get_grade_summary as build_grade_summary
from worsaga.grades import no_gradebook_read
from worsaga.client import DownloadError
from worsaga.extraction import MAX_TEXT_PER_FILE
from worsaga import downloadpolicy
from worsaga.materials import (
    MaterialSelectionError,
    download_material,
    extract_material_content,
    extract_materials,
    get_section_materials,
    listed_file_urls,
    listed_link,
    listed_raw_contents,
    listed_raw_courses,
    material_display_name,
    search_course_content,
    sections_matching_week,
    shown_name,
    select_material,
    strip_file_urls,
)
from worsaga.autosync import (
    DEFAULT_INTERVAL_MINUTES,
    MAX_INTERVAL_MINUTES,
    MIN_INTERVAL_MINUTES,
    autosync_status,
    install_autosync,
    preview_shell,
    remove_autosync,
    render_command,
)
from worsaga.notices import DISCARDED_STREAM, announce_third_party_collection
from worsaga.output import render_structured, truncate_cell, wants_structured
from worsaga.principal import known_principal
from worsaga.purge import (
    ALL_SELECTIONS,
    CONFIG_SELECTION,
    configured_account,
    preview_purge,
    remember_stored_tokens,
    run_purge,
    storage_locations,
)
from worsaga.purge import logout as remove_stored_credentials
from worsaga.purge import shown as shown_purge
from worsaga.redact import (
    LogRedaction,
    RedactingStream,
    SecretOwner,
    fit_to_leave,
    hold_apart,
    install_log_redaction,
    own_secrets,
    redact_payload,
    redact_text,
    remember_secret,
)
from worsaga.sections import (
    WeekNotFoundError,
    find_best_section,
    section_names,
    summarize_modules,
    week_heading,
    week_not_found_message,
)
from worsaga.synclock import SKIPPED_UNAVAILABLE
from worsaga.syncstate import classify_failure
from worsaga.watch import (
    DEFAULT_WATCH_INTERVAL,
    MIN_WATCH_INTERVAL,
    run_watch,
    watch_failed,
)
from worsaga.studypack import build_study_pack, write_study_pack
from worsaga.summaries import build_weekly_summary, format_bullets
from worsaga.textindex import (
    INDEX_MAX_FILES_PER_RUN,
    build_text_index,
    default_index_path,
    demo_index_path,
    search_text_index,
)
from worsaga.sync import (
    KEEP_UNENROLLED_ENV,
    RETAIN_CHANGES_ENV,
    RETAIN_DISAPPEARED_ENV,
    SYNC_CATEGORIES,
    SYNC_LOOKAHEAD_DAYS,
    UNATTENDED_PERIODS,
    UNATTENDED_SYNC_CATEGORIES,
    unattended_periods,
    get_recent_changes,
    parse_sync_categories,
    resolve_retention,
    resolve_sync_categories,
    run_sync,
)
from worsaga.messages import get_messages as get_messages_data
from worsaga.messages import get_notifications as get_notifications_data
from worsaga.time_utils import parse_interval, parse_since, timestamp_to_display


PUBLIC_INSTALL_SPEC = "worsaga[mcp]"

# ``CourseResolutionError`` and ``_resolve_course_id`` are re-exported from
# :mod:`worsaga.courses` (imported above) so the CLI and the MCP tools share
# one course-identifier resolver. They remain importable from this module for
# backward compatibility.


def _non_negative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be zero or a positive integer")
    return number


class _UserIdOption(argparse.Action):
    """Store ``--userid`` as a number, and beside it the text as typed.

    Every command but setup takes the number, refused by argparse's own
    words when it is none. Setup checks the text instead
    (:func:`_setup_userid`): ``int()`` also reads a sign, an underscore
    and digits other than 0-9, so ``-5``, ``4_2`` and ``٤٢`` all came
    out as numbers before setup could see what was typed.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        try:
            number = int(values)
        except ValueError:
            raise argparse.ArgumentError(
                self, f"invalid int value: {values!r}",
            ) from None
        setattr(namespace, self.dest, number)
        setattr(namespace, f"{self.dest}_typed", values)


def _sync_category_list(value: str) -> tuple[str, ...]:
    """Parse ``--categories`` at argument time, naming the valid values.

    Failing in argparse rather than inside the command means a typo costs
    a usage message and no requests, instead of a run that quietly
    collected the wrong thing.
    """
    try:
        return parse_sync_categories(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _build_parser() -> argparse.ArgumentParser:
    from worsaga.banner import _get_version

    parser = argparse.ArgumentParser(
        prog="worsaga",
        description=(
            "Open-source, local-first study toolkit for Moodle. Read-only "
            "against Moodle; writes only local files on this machine "
            "(config, cache, search index, downloads, study packs). "
            "Moodle is the only supported LMS today."
        ),
    )
    parser.add_argument(
        "-V", "--version", action="version",
        version=f"%(prog)s {_get_version()}",
    )
    parser.add_argument(
        "--json", action="store_true", help="Output machine-readable JSON"
    )
    parser.add_argument(
        "--yaml", action="store_true", help="Output machine-readable YAML"
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true",
        help="Suppress progress output on stderr",
    )
    # Top-level credential overrides — usable by any subcommand.
    parser.add_argument(
        "--url", default=None, metavar="URL",
        help="Moodle site URL (overrides config/env)",
    )
    parser.add_argument(
        "--token", default=None, metavar="TOKEN",
        help=(
            "DEPRECATED: Moodle API token on the command line, where shell "
            "history and process listings expose it. Prefer WORSAGA_TOKEN, "
            "a credentials file, or --token-stdin"
        ),
    )
    parser.add_argument(
        "--token-stdin", action="store_true",
        help="Read the Moodle API token from the first line of stdin",
    )
    parser.add_argument(
        "--userid", default=None, action=_UserIdOption, metavar="ID",
        help="Moodle user ID (overrides config/env)",
    )
    parser.add_argument(
        "--creds-path", default=None, metavar="PATH",
        help="Path to a JSON credentials file",
    )
    parser.add_argument(
        "--demo", action="store_true",
        help="Use built-in fake demo data (no credentials, no network)",
    )

    # Shared flags inherited by every subcommand so that --json and --quiet
    # work both before and after the subcommand name.  Using SUPPRESS avoids
    # overwriting a value already set by the top-level parser.
    _shared = argparse.ArgumentParser(add_help=False)
    _shared.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS,
        help="Output machine-readable JSON",
    )
    _shared.add_argument(
        "--yaml", action="store_true", default=argparse.SUPPRESS,
        help="Output machine-readable YAML",
    )
    _shared.add_argument(
        "-q", "--quiet", action="store_true", default=argparse.SUPPRESS,
        help="Suppress progress output on stderr",
    )
    _shared.add_argument(
        "--demo", action="store_true", default=argparse.SUPPRESS,
        help="Use built-in fake demo data (no credentials, no network)",
    )

    sub = parser.add_subparsers(dest="command")

    cs = sub.add_parser("courses", parents=[_shared], help="List enrolled courses")
    cs.add_argument(
        "--raw", action="store_true",
        help="With --json, output the raw Moodle API payload",
    )

    dl = sub.add_parser("deadlines", parents=[_shared], help="Show upcoming deadlines")
    dl.add_argument(
        "--days",
        type=_non_negative_int,
        default=14,
        help="Look-ahead window in days (default: 14)",
    )

    ct = sub.add_parser(
        "contents", parents=[_shared], help="Show course sections and modules",
    )
    ct.add_argument(
        "course",
        help="Moodle course ID (integer) or course short-code (e.g. ECON101)",
    )
    ct.add_argument(
        "--week",
        default=None,
        help="Filter to a specific teaching week (number or name substring)",
    )
    ct.add_argument(
        "--raw", action="store_true",
        help="With --json, output the raw Moodle API payload",
    )

    mt = sub.add_parser(
        "materials", parents=[_shared],
        help="List downloadable materials (use 'download' to fetch files)",
        description=(
            "List downloadable materials for a course (discovery only). "
            "To fetch a file, use 'worsaga download'.\n\n"
            "Raw Moodle file_url values are omitted from JSON output by\n"
            "default because they require token authentication; pass\n"
            "--include-file-urls if you explicitly need them for\n"
            "provenance. Never fetch a file_url directly - use\n"
            "'worsaga download' for authenticated retrieval."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mt.add_argument(
        "course",
        help="Moodle course ID (integer) or course short-code (e.g. ECON101)",
    )
    mt.add_argument(
        "--week",
        default=None,
        help="Filter to a specific teaching week (number or name substring)",
    )
    mt.add_argument(
        "--include-file-urls", action="store_true",
        help="Include raw Moodle file_url values in JSON output (provenance only)",
    )

    dn = sub.add_parser(
        "download", parents=[_shared],
        help="Download a material file (authenticated)",
        description=(
            "Download a material file using authenticated Moodle credentials. "
            "Use 'worsaga materials' first to discover available files, "
            "then pass --match or --index to select one. "
            "The Moodle token is never exposed in the output."
        ),
        epilog=(
            "Example workflow:\n"
            "  worsaga materials ECON101 --week 3          # discover files\n"
            "  worsaga download ECON101 --week 3 --index 0 # fetch one\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    dn.add_argument(
        "course",
        help="Moodle course ID (integer) or course short-code (e.g. ECON101)",
    )
    dn.add_argument(
        "--week", required=True,
        help="Teaching week number or name substring",
    )
    dn.add_argument(
        "--match", default=None,
        help="Substring filter on file/module name to narrow selection",
    )
    dn.add_argument(
        "--index", type=int, default=None,
        help="Zero-based index to pick from matching materials",
    )
    dn.add_argument(
        "--output", default=None, metavar="DIR",
        help=(
            "Directory to save the file. Default: Worsaga's own downloads "
            "directory (printed with 'worsaga config'). Pass '--output .' "
            "for the current directory"
        ),
    )

    ex = sub.add_parser(
        "extract", parents=[_shared],
        help="Extract per-page text from a material (nothing saved to disk)",
        description=(
            "Fetch a material into memory and extract structured per-page "
            "text; no file is written to disk (use 'worsaga download' to "
            "save the file itself). Light cleaning preserves educational "
            "content such as captions, learning objectives, and references "
            "by default."
        ),
        epilog=(
            "Example workflow:\n"
            "  worsaga materials ECON101 --week 3            # discover files\n"
            "  worsaga extract ECON101 --week 3 --match slides\n"
            "  worsaga --json extract ECON101 --week 3 --index 0\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ex.add_argument(
        "course",
        help="Moodle course ID (integer) or course short-code (e.g. ECON101)",
    )
    ex.add_argument(
        "--week", required=True,
        help="Teaching week number or name substring",
    )
    ex.add_argument(
        "--match", default=None,
        help="Substring filter on file/module name to narrow selection",
    )
    ex.add_argument(
        "--index", type=int, default=None,
        help="Zero-based index to pick from matching materials",
    )
    ex.add_argument(
        "--raw", action="store_true",
        help=(
            "Skip boilerplate cleaning. Terminal control sequences are "
            "removed from the text either way"
        ),
    )
    ex.add_argument(
        "--max-chars", type=_non_negative_int, default=None, metavar="N",
        help=(
            "Cap total extracted text at N characters "
            f"(default: {MAX_TEXT_PER_FILE}; 0 = no cap)"
        ),
    )

    gr = sub.add_parser("grades", parents=[_shared], help="Show grade items")
    gr.add_argument(
        "course",
        nargs="?",
        default=None,
        help="Optional Moodle course ID or course short-code",
    )
    gr.add_argument(
        "--missing",
        action="store_true",
        help="Only show missing/unreleased grade items",
    )
    gr.add_argument(
        "--all",
        action="store_true",
        help="Include unknown/blank gradebook placeholders",
    )
    gr.add_argument(
        "--summary",
        action="store_true",
        help="Show aggregate grade status counts",
    )

    ag = sub.add_parser("assignments", parents=[_shared], help="Show assignment statuses")
    ag.add_argument(
        "course",
        nargs="?",
        default=None,
        help="Optional Moodle course ID or course short-code",
    )
    ag.add_argument(
        "--due-soon",
        action="store_true",
        help="Only show assignments due within the look-ahead window",
    )
    ag.add_argument(
        "--days",
        type=_non_negative_int,
        default=14,
        help="Look-ahead window for --due-soon (default: 14)",
    )
    ag.add_argument(
        "--status",
        default=None,
        help="Filter by derived status, such as missing or submitted",
    )
    ag.add_argument(
        "--include-feedback",
        action="store_true",
        help=(
            "Deprecated no-op: grade/feedback fields always derive from "
            "your own submission status"
        ),
    )

    fm = sub.add_parser("forums", parents=[_shared], help="Show course forums")
    fm.add_argument(
        "course",
        help="Moodle course ID (integer) or course short-code",
    )

    fl = sub.add_parser("forum", parents=[_shared], help="Forum actions")
    fl.add_argument("action", choices=["latest"], help="Forum action")
    fl.add_argument(
        "course",
        help="Moodle course ID (integer) or course short-code",
    )

    up = sub.add_parser("updates", parents=[_shared], help="Show recent forum updates")
    up.add_argument(
        "course",
        nargs="?",
        default=None,
        help="Optional Moodle course ID or course short-code",
    )
    up.add_argument(
        "--since",
        default="7d",
        help="Lookback window like 7d, 24h, or YYYY-MM-DD",
    )

    nf = sub.add_parser("notifications", parents=[_shared], help="Show notifications")
    nf.add_argument(
        "--unread-only",
        action="store_true",
        help=(
            "Show only unread notifications. Moodle cannot be asked for "
            "those alone, so the newest 100 are fetched either way and "
            "the read ones among them are left out here; an unread one "
            "older than those 100 is not shown"
        ),
    )

    ib = sub.add_parser("inbox", parents=[_shared], help="Show inbox messages")
    ib.add_argument(
        "--since",
        default=None,
        help="Optional lookback window like 7d, 24h, or YYYY-MM-DD",
    )

    dg = sub.add_parser("digest", parents=[_shared], help="Show a live study digest")
    dg.add_argument(
        "--since",
        default="24h",
        help="Lookback window like 7d, 24h, or YYYY-MM-DD",
    )

    cal = sub.add_parser("calendar", parents=[_shared], help="Show calendar events")
    cal.add_argument(
        "course",
        nargs="?",
        default=None,
        help="Optional Moodle course ID or course short-code",
    )
    cal.add_argument(
        "--days",
        type=_non_negative_int,
        default=30,
        help="Look-ahead window in days (default: 30)",
    )
    cal.add_argument(
        "--week",
        default=None,
        help="Filter to a specific teaching week (number or name substring)",
    )

    sm = sub.add_parser(
        "summary", parents=[_shared], help="Generate weekly study summary",
    )
    sm.add_argument(
        "course",
        help="Moodle course ID (integer) or course short-code (e.g. ECON101)",
    )
    sm.add_argument(
        "--week",
        required=True,
        help="Teaching week number or name query (e.g. 3, revision, reading)",
    )

    sp = sub.add_parser("setup", parents=[_shared], help="Guided first-time configuration")
    sp.add_argument("--url", dest="setup_url", default=None, metavar="URL", help="Moodle site URL")
    sp.add_argument(
        "--token", dest="setup_token", default=None, metavar="TOKEN",
        help=(
            "DEPRECATED: Moodle API token on the command line, where shell "
            "history and process listings expose it. Prefer --token-stdin, "
            "WORSAGA_TOKEN, or the interactive prompt"
        ),
    )
    sp.add_argument(
        "--token-stdin", dest="setup_token_stdin", action="store_true",
        help=(
            "Read the Moodle API token from the first line of stdin "
            "(requires --url); the token never appears in the command line"
        ),
    )
    sp.add_argument("--userid", dest="setup_userid", default=None, action=_UserIdOption, metavar="ID", help="Moodle user ID")
    sp.add_argument(
        "--save-to", dest="setup_save_to",
        # None, not "auto", when it was not typed: --move-to-keyring
        # refuses it typed at all, and the default is worked out where it
        # is used.
        choices=("auto", "keyring", "file"), default=None,
        help=(
            "Where to keep the token. auto (the default): the operating "
            "system's credential store (Windows Credential Manager, macOS "
            "Keychain, Secret Service) when the 'secure' extra is installed "
            "and the store works, else the config file in plain text, said "
            "so. keyring: the store or nothing. file: the config file, in "
            "plain text, even when a store is available"
        ),
    )
    sp.add_argument(
        "--move-to-keyring", dest="setup_move_to_keyring", action="store_true",
        help=(
            "Move the token already in the config file into the operating "
            "system's credential store, then remove it from the file. Asks "
            "nothing and contacts nobody"
        ),
    )

    sr = sub.add_parser(
        "search", parents=[_shared], help="Search course content by keyword",
    )
    sr.add_argument(
        "course",
        help="Moodle course ID (integer) or course short-code (e.g. ECON101)",
    )
    sr.add_argument("query", help="Search keyword (case-insensitive)")

    ix = sub.add_parser(
        "index", parents=[_shared],
        help="Build or update the local full-text search index",
        description=(
            "Fetch supported course materials (PDF, PPTX, DOCX, TXT) in "
            "memory, extract their text, and store it page by page in a "
            "local SQLite full-text index. Files unchanged since the "
            "last run are skipped, so re-running is cheap, and "
            "full-course runs drop entries for files deleted on Moodle. "
            "Tokens and authenticated URLs are never stored."
        ),
    )
    ix.add_argument(
        "course", nargs="?", default=None,
        help="Moodle course ID or short-code (default: all courses)",
    )
    ix.add_argument(
        "--week", default=None,
        help="Only index sections matching this week number or name",
    )
    ix.add_argument(
        "--max-files", type=_non_negative_int, default=INDEX_MAX_FILES_PER_RUN,
        help=(
            "Cap on files fetched this run "
            f"(default: {INDEX_MAX_FILES_PER_RUN})"
        ),
    )

    st = sub.add_parser(
        "search-text", parents=[_shared],
        help="Full-text search over indexed material text (no network)",
        description=(
            "Search the local full-text index built by 'worsaga index'. "
            "Runs entirely offline against previously indexed material "
            "text and reports the course, file, and page of each hit."
        ),
    )
    st.add_argument("query", help="Search terms (matched with AND)")
    st.add_argument(
        "--course", default=None,
        help="Limit hits to one course (ID or short-code)",
    )
    st.add_argument(
        "--limit", type=_non_negative_int, default=20,
        help="Maximum hits to show (default: 20)",
    )
    st.add_argument(
        "--include-unenrolled", action="store_true",
        help=(
            "Also search courses you are no longer enrolled in, while "
            "their text is still kept (see 'worsaga config')"
        ),
    )

    sk = sub.add_parser(
        "study-pack", parents=[_shared],
        help="Export a Markdown study pack for a course week",
        description=(
            "Build a single Markdown document for one teaching week: "
            "study notes, a materials overview, and the extracted "
            "per-page content of every supported file in the section."
        ),
    )
    sk.add_argument(
        "course",
        help="Moodle course ID (integer) or course short-code (e.g. ECON101)",
    )
    sk.add_argument(
        "--week",
        required=True,
        help="Teaching week number or name query (e.g. 3, revision, reading)",
    )
    sk.add_argument(
        "--output", default=None, metavar="DIR",
        help=(
            "Directory to write the pack into. Default: Worsaga's own "
            "downloads directory (printed with 'worsaga config'). Pass "
            "'--output .' for the current directory"
        ),
    )
    sk.add_argument(
        "--stdout", action="store_true",
        help="Print the Markdown to stdout instead of writing a file",
    )

    sy = sub.add_parser(
        "sync", parents=[_shared],
        help="Sync metadata to the local cache and report changes",
        description=(
            "Fetch metadata-only snapshots (deadlines, file metadata, "
            "grades, forum discussions; never file contents) into the "
            "local SQLite cache and report what changed since the last "
            "sync. The first sync establishes a baseline and reports no "
            "changes. Tokens and authenticated URLs are never stored, and "
            "instructor feedback text is reduced to a hash unless "
            "--store-feedback says otherwise."
        ),
    )
    sy.add_argument(
        "--days",
        type=_non_negative_int,
        default=SYNC_LOOKAHEAD_DAYS,
        help=f"Deadline look-ahead window in days (default: {SYNC_LOOKAHEAD_DAYS})",
    )
    sy.add_argument(
        "--categories",
        type=_sync_category_list,
        default=None,
        metavar="LIST",
        help=(
            "Comma-separated categories to collect, or 'all' "
            f"({', '.join(SYNC_CATEGORIES)}). Default: all of them for a "
            "foreground sync, and "
            f"{','.join(UNATTENDED_SYNC_CATEGORIES)} for --unattended "
            "(forums are other people's writing, so a run nobody is "
            "watching leaves them alone), which collects files every 2 "
            "hours at most unless they are named. WORSAGA_SYNC_CATEGORIES "
            "sets a persistent default, and names them too"
        ),
    )
    sy.add_argument(
        "--store-feedback",
        action="store_true",
        help=(
            "Also keep the full text of instructor feedback in the local "
            "cache. Off by default: only whether feedback exists and a "
            "hash of it are stored, which is enough to detect a change "
            "without keeping the words. 'worsaga grades' always shows the "
            "full text - it reads it live"
        ),
    )
    sy.add_argument(
        "--unattended",
        action="store_true",
        help=(
            "Mark this run as one nobody is watching (used by the scheduled "
            "auto-sync). Such a run collects the narrower default set and "
            "stops before making any request while the credential circuit "
            "breaker is open; a normal foreground sync always tries, and a "
            "successful one closes the breaker."
        ),
    )

    ch = sub.add_parser(
        "changes", parents=[_shared],
        help="Show changes detected by previous syncs (no network)",
    )
    ch.add_argument(
        "--since",
        default="7d",
        help="Lookback window like 7d, 24h, or YYYY-MM-DD",
    )
    ch.add_argument(
        "--category",
        default=None,
        choices=list(SYNC_CATEGORIES),
        help="Only show changes from one category",
    )
    ch.add_argument(
        "--limit", type=_non_negative_int, default=500,
        help="Most changes to show, newest first (default: 500; 0 for all)",
    )
    ch.add_argument(
        "--include-unenrolled", action="store_true",
        help=(
            "Also show changes from courses you are no longer enrolled "
            "in, while they are still kept (see 'worsaga config')"
        ),
    )

    wt = sub.add_parser(
        "watch", parents=[_shared],
        help="Run a foreground sync loop with change notifications",
        description=(
            "Repeatedly run the metadata sync on a fixed interval, print "
            "detected changes, and raise a local desktop notification "
            "when something changed. Runs in the foreground; stop with "
            "Ctrl+C. For unattended background syncs use "
            "'worsaga auto-sync install' instead. Exit status: a watch "
            "that ends at its --cycles limit exits 1 when cycles failed "
            "and none succeeded, and 0 otherwise; a skipped cycle counts "
            "as neither. Stopping with Ctrl+C exits 0. Each cycle reads "
            "the saved credentials again before it starts, so a "
            "corrected credentials file is picked up without a restart. "
            "After Moodle rejects the credentials, cycles make no "
            "request until a 'worsaga sync' you run yourself succeeds "
            "with the corrected ones. A token given with --token, "
            "--token-stdin or WORSAGA_TOKEN cannot change while the "
            "watch runs; after a rejection that watch must be restarted."
        ),
    )
    wt.add_argument(
        "--interval", default=None, metavar="SPAN",
        help=(
            "Time between syncs like 15m, 900, or 1h "
            f"(default: 15m; minimum {MIN_WATCH_INTERVAL}s - lower values are "
            "clamped up with a warning)"
        ),
    )
    wt.add_argument(
        "--cycles", type=_non_negative_int, default=None,
        help=(
            "Stop after this many sync cycles (default: run until Ctrl+C). "
            "Exits 1 if cycles failed and none of them succeeded"
        ),
    )
    wt.add_argument(
        "--no-notify", action="store_true",
        help="Do not send desktop notifications",
    )
    wt.add_argument(
        "--notify-details", action="store_true",
        help=(
            "Include change titles in desktop notifications. Off by "
            "default: a notification appears over whatever is on screen, "
            "so it carries per-course counts only ('2 in ECON101, 1 in "
            "CS210'). Tokens, URLs, grades, and feedback are never "
            "included either way"
        ),
    )
    wt.add_argument(
        "--days", type=_non_negative_int, default=SYNC_LOOKAHEAD_DAYS,
        help=f"Deadline look-ahead window in days (default: {SYNC_LOOKAHEAD_DAYS})",
    )
    wt.add_argument(
        "--categories", type=_sync_category_list, default=None, metavar="LIST",
        help=(
            "Comma-separated categories each cycle collects, or 'all'. "
            f"Default: {','.join(UNATTENDED_SYNC_CATEGORIES)} - a watch "
            "loop is unattended, so it leaves forums alone unless asked, "
            "and collects files every 2 hours at most unless they are named"
        ),
    )
    wt.add_argument(
        "--store-feedback", action="store_true",
        help="Also keep the full text of instructor feedback in the cache",
    )

    au = sub.add_parser(
        "auto-sync", parents=[_shared],
        help="Manage the scheduled background sync (install/status/remove)",
        description=(
            "Register a periodic 'worsaga sync --quiet' with the "
            "platform scheduler (Task Scheduler on Windows, launchd on "
            "macOS, a systemd user timer on Linux), inspect it, or "
            "remove it. The job runs the Python that installed it, not "
            "whichever 'worsaga' is first on PATH. 'install --dry-run' "
            "shows exactly what would be executed or written without "
            "changing anything, and 'status' says when a registered job "
            "is no longer what an install would register."
        ),
    )
    au.add_argument(
        "action", choices=["install", "status", "remove"],
        help="What to do with the scheduled sync",
    )
    au.add_argument(
        "--interval", default=None, metavar="SPAN",
        help=(
            "Time between background syncs like 30m or 2h "
            f"(install only; default: {DEFAULT_INTERVAL_MINUTES}m; minimum "
            f"{MIN_INTERVAL_MINUTES}m - lower values are clamped up with a "
            "warning)"
        ),
    )
    au.add_argument(
        "--dry-run", action="store_true",
        help="Show what install/remove would do without doing it",
    )
    au.add_argument(
        "--force-local", action="store_true",
        help=(
            "remove only: delete Worsaga's local files (record, plist, "
            "unit files) without querying or changing the scheduler"
        ),
    )

    sub.add_parser(
        "doctor", parents=[_shared],
        help="Check auth and connectivity, and show where data is stored",
    )
    sub.add_parser(
        "update", parents=[_shared],
        help="Show how this copy was installed and how to upgrade it",
        description=(
            "Say how the running copy of Worsaga was installed and give the "
            "command that upgrades that copy. Nothing is run and nothing is "
            "fetched. Where the installation cannot be established, or no "
            "single command is safe to paste, it says so instead of "
            "guessing: with --json, upgrade_command is then null and "
            "upgrade_options lists labelled alternatives (each a label and "
            "a command), with the whole advice in upgrade_advice."
        ),
    )

    cfg = sub.add_parser(
        "config", parents=[_shared],
        help="Show where the config file and every local store are",
        description=(
            "Print every location Worsaga writes to on this machine: the "
            "config file, the sync cache, the search index, the downloads "
            "directory, the state directory and what lives in it, and the "
            "auto-sync record. Each is shown as it actually resolves here, "
            "with whether it exists, its size, the environment variable "
            "that overrides it, and the command that removes it."
        ),
    )
    cfg.add_argument(
        "action", nargs="?", default="path", choices=["path"],
        help="Config action (default: path)",
    )

    # No abbreviations: '--y' must never be read as '--yes' on the one
    # command that deletes things.
    pg = sub.add_parser(
        "purge", parents=[_shared], allow_abbrev=False,
        help="Show, and with --yes delete, what Worsaga stores locally",
        description=(
            "Delete what Worsaga keeps on this machine. On its own, "
            "'worsaga purge' deletes nothing: it lists what each flag "
            "would remove, with paths, sizes, and row or document counts "
            "per Moodle account, and exits. Deleting needs both a "
            "selection and --yes. --all selects --cache, --index, "
            "--downloads and --state; it never includes the stored token, "
            "which only --config or 'worsaga logout' removes. Only "
            "Worsaga's own locations are touched: never a directory chosen "
            "with --output outside the downloads directory, never the "
            "working directory, never a file that is not one of Worsaga's "
            "stores, and never the scheduled auto-sync (see 'worsaga "
            "auto-sync remove'). Anything that cannot be shown to be what "
            "the listing named is refused, and the command exits 1. When "
            "a store still holds another account's rows, the selected "
            "rows are deleted and the file is rebuilt with SQLite's "
            "VACUUM, which is best-effort space reclamation. Deleting "
            "here is not secure erasure, and backups, snapshots and "
            "file-sync folders may keep earlier copies. Stop an index "
            "build that is running before purging the index."
        ),
    )
    pg.add_argument(
        "--cache", action="store_true",
        help=(
            "The sync cache: this account's rows, plus demo-mode data and "
            "the demo cache beside it. The file itself, its SQLite "
            "sidecars (-journal, -wal, -shm) and the sync lock files go "
            "when nothing else is left in it"
        ),
    )
    pg.add_argument(
        "--index", action="store_true",
        help=(
            "The search index: this account's indexed documents, plus the "
            "demo index beside it. The file and its SQLite sidecars go "
            "when nothing else is left in it"
        ),
    )
    pg.add_argument(
        "--downloads", action="store_true",
        help=(
            "Everything in Worsaga's downloads directory: downloaded "
            "files, study packs, unfinished downloads, and anything saved "
            "into it with --output. Refused if WORSAGA_DOWNLOADS_DIR "
            "points at a home directory, the working directory, a drive "
            "root or mount point, a directory with a git repository in "
            "it, one holding any other file Worsaga keeps, or one it "
            "cannot read all of"
        ),
    )
    pg.add_argument(
        "--state", action="store_true",
        help=(
            "The small records in the state directory: a cooldown a site "
            "asked for, the per-site sync outcome and paused-sync state, "
            "the record of notices already shown, and their lock files"
        ),
    )
    pg.add_argument(
        "--all", action="store_true",
        help=(
            "--cache, --index, --downloads and --state together. Never "
            "the stored token"
        ),
    )
    pg.add_argument(
        "--config", action="store_true",
        help=(
            "The stored token (the same as 'worsaga logout'). Never part "
            "of --all"
        ),
    )
    pg.add_argument(
        "--quarantined", action="store_true",
        help=(
            "With --cache or --index: also remove the older rows no "
            "account can read (written before per-account storage, and "
            "kept quarantined until asked for). Only this flag removes "
            "them"
        ),
    )
    pg.add_argument(
        "--all-accounts", action="store_true",
        help=(
            "With --cache or --index: remove every account's rows, not "
            "only the current one's; with --quarantined as well, the "
            "whole file. A store this build cannot read is removed whole, "
            "with a warning that whose data it held could not be told. "
            "Without this, another account's rows are listed and left "
            "alone"
        ),
    )
    pg.add_argument(
        "--yes", action="store_true",
        help="Actually delete. Without it, purge only lists",
    )

    sub.add_parser(
        "logout", parents=[_shared],
        help="Remove the stored Moodle token from this machine",
        description=(
            "Remove the token from where Worsaga keeps it, the operating "
            "system's credential store or the config file (both, if both "
            "hold one), keeping the site "
            "address. Makes no request: the token goes on working on the "
            "server until you revoke it on your Moodle site's Security "
            "keys page, which this command prints the address of. A token "
            "supplied by WORSAGA_TOKEN, or by a credentials file Worsaga "
            "did not write, cannot be removed from here, and neither can "
            "one in a config file that is a link or does not parse; "
            "logout says so and exits 1. Cached data is left alone (see "
            "'worsaga purge')."
        ),
    )

    return parser


# ── Helpers ───────────────────────────────────────────────────────


def _demo_mode(args: argparse.Namespace) -> bool:
    """Return True when demo mode is requested via flag or environment."""
    return getattr(args, "demo", False) or demo_mode_enabled()


def _reads_a_console() -> bool:
    """Whether stdin is a Windows console, which is what a person types into.

    Only a console has a console mode. The NUL device answers ``isatty``
    with yes as well, and :func:`getpass.getpass` reads the console and
    not stdin, so taken at its word it would wait at the keyboard for a
    token that was meant to come from NUL.
    """
    try:
        import ctypes
        import msvcrt

        mode = ctypes.c_uint32()
        handle = msvcrt.get_osfhandle(sys.stdin.fileno())
        return bool(
            ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode))
        )
    except (AttributeError, ImportError, OSError, ValueError):
        return False


def _token_typed_at_a_terminal() -> bool:
    """Whether ``--token-stdin`` is reading what a person types, not a pipe."""
    if not _stdin_is_interactive():
        return False
    return sys.platform != "win32" or _reads_a_console()


def _read_hidden(prompt: str) -> str:
    """Read a line typed at a terminal with echo off, or raise.

    :func:`getpass.getpass` reads with echo on, after a
    :class:`getpass.GetPassWarning`, when it cannot turn echo off: stdin
    is not the console it hides input on, or the terminal will not take
    its settings. That warning is raised here instead, before anything is
    read, so nothing typed is ever shown.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt)


class _NoTokenError(Exception):
    """No token could be had from standard input; the message says why."""


def _read_token_from_stdin() -> str:
    """Return the first line of stdin as the API token.

    Works piped (``pass show moodle | worsaga setup --url ... --token-stdin``)
    and typed at a terminal. Nothing is ever echoed, printed, or placed in
    the process command line: typed at a terminal it is read with echo
    off (:func:`_read_hidden`), and where echo cannot be turned off it is
    not read at all. A line read from a terminal was shown on the screen
    as it was typed.
    """
    try:
        if _token_typed_at_a_terminal():
            try:
                line = _read_hidden("Moodle API token (not shown): ")
            except EOFError:
                line = ""
            except getpass.GetPassWarning:
                raise _NoTokenError(
                    "--token-stdin could not hide what is typed at "
                    "this terminal, so nothing was read. Pipe the token in "
                    "instead, for example from a password manager: "
                    "'<command that prints it> | worsaga ... --token-stdin'."
                ) from None
        else:
            line = sys.stdin.readline()
    except (OSError, ValueError) as exc:
        raise _NoTokenError(
            f"could not read the token from standard input: {exc}",
        ) from None
    # A leading BOM survives decoding when the producer wrote UTF-8 with a
    # signature (PowerShell redirection, some editors); it is not part of
    # the token and would make every request fail with an opaque
    # "invalid token" from Moodle.
    token = line.lstrip("\ufeff").strip()
    if not token:
        raise _NoTokenError(
            "--token-stdin was given but standard input contained no token.",
        )
    return token


def _warn_of_a_typed_token(argv: list[str]) -> None:
    """Say what ``--token VALUE`` on the command line costs.

    It still works, but an argument is visible in shell history and in any
    process listing on the machine, which a secret should never be. Said
    before the line is parsed, because the token has been typed by then,
    whatever becomes of the command.
    """
    if any(_abbreviates_a_token_flag(given.partition("=")[0]) for given in argv):
        print(
            "Warning: --token puts your Moodle token in the command line, "
            "where shell history and process listings can expose it. Use "
            "WORSAGA_TOKEN, a credentials file, or --token-stdin instead.",
            file=sys.stderr,
        )


def _check_token_options(
    args: argparse.Namespace, parser: argparse.ArgumentParser,
) -> None:
    """Refuse a token given twice, before anything is read or done."""
    from_stdin = (
        getattr(args, "token_stdin", False)
        or getattr(args, "setup_token_stdin", False)
    )
    # ``is not None``, not truthiness: ``--token ""`` is still the user
    # putting a token option on the command line, and it must be caught
    # as a conflict rather than silently letting stdin win.
    in_argv = any(
        getattr(args, name, None) is not None
        for name in ("token", "setup_token")
    )
    if from_stdin and in_argv:
        parser.error("--token and --token-stdin cannot be used together")
    args.token_from_stdin = bool(from_stdin)


def _apply_token_source(args: argparse.Namespace) -> None:
    """Resolve where the token comes from, before any command runs.

    ``--token-stdin`` (global or on ``setup``) is read here and lands on
    ``args.token``, so every downstream consumer keeps reading one
    attribute.
    """
    if args.token_from_stdin:
        try:
            args.token = _read_token_from_stdin()
        except _NoTokenError as exc:
            _end_failed(args, {"error": str(exc), "error_code": "configuration"})
    # Arm the output redactor from every command-line source, including
    # the stdin one. Config-supplied tokens register themselves when
    # MoodleConfig is built, but a token given here may never reach one —
    # a command that fails before it builds a client still prints an
    # error, and 'worsaga setup' writes the file without building one at
    # all. --token-stdin used to return before this loop, which left the
    # most private input path as the only one whose token could print.
    for name in ("token", "setup_token"):
        remember_secret(getattr(args, name, None))


def _client(args: argparse.Namespace) -> MoodleClient:
    """Build a MoodleClient, respecting top-level credential overrides.

    In demo mode, returns the offline fake-data client instead — no
    credentials, config, or network access required.
    """
    if _demo_mode(args):
        return DemoMoodleClient()
    try:
        config = MoodleConfig.load(
            url=args.url,
            token=args.token,
            userid=args.userid,
            creds_path=getattr(args, "creds_path", None),
        )
    except ValueError as exc:
        # The address, the token or the file they are in, rather than
        # anything typed after the command (:func:`_failure_code`).
        exc.failure_code = "configuration"
        raise
    return MoodleClient(config)


def _emit_data(args: argparse.Namespace, payload) -> bool:
    """Print JSON/YAML payload when requested, returning whether it did.

    The payload is made fit to leave as a structure, every string in it
    redacted and stripped of control sequences, before it is rendered:
    a string inside JSON reaches its reader with its escapes decoded,
    which a stream matching raw characters never sees. Keys too, as at
    the MCP boundary: a raw listing is Moodle's reply as it came, and a
    key in it is the site's text like any value.

    The rendered document is then printed as it is
    (:meth:`worsaga.redact.RedactingStream.structured_output`). The
    stream's text rules read a document as prose, and a credential
    parameter's value as running on to the next delimiter - past the
    JSON escapes after it - so applied a second time they broke the
    document they had nothing left to find in.
    """
    if not wants_structured(args):
        return False
    rendered = render_structured(
        redact_payload(payload, redact_keys=True),
        json_mode=getattr(args, "json", False),
        yaml_mode=getattr(args, "yaml", False),
    )
    # One document per answer: a failure after this is said on stderr.
    args.answered = True
    as_rendered = getattr(sys.stdout, "structured_output", None)
    with as_rendered() if callable(as_rendered) else contextlib.nullcontext():
        print(rendered)
    return True


def _announce_third_party(args: argparse.Namespace, client: MoodleClient) -> None:
    """Show the one-time third-party-content notice for this site.

    Called by every command that reads what other people wrote. Demo mode
    and ``-q`` suppress it; see :mod:`worsaga.notices`.
    """
    announce_third_party_collection(
        client.base_url,
        is_demo=_demo_mode(args),
        quiet=bool(getattr(args, "quiet", False)),
    )


def _before_protected_read(
    args: argparse.Namespace, client: MoodleClient,
) -> Callable[[], None]:
    """Return the step taken just before a request for others' writing.

    For the commands that may read none: sync and watch, which can be
    skipped for the lock or find no forum, and digest, whose readers can
    fail before they ask. The notice is spent when shown - recorded, and
    not shown again - so it is shown at the first such request and not
    on the way in, where a run that went on to read nothing recorded it
    as given. The MCP server's tools do the same.

    Shown once, under a lock: the forum reader asks from several threads
    at once, and no request begins before it is shown. A notice that
    cannot be printed is no reason to skip the read; it is not recorded
    then, and is tried again before the next one.
    """
    announced = False
    one_at_a_time = threading.Lock()

    def _before_reading() -> None:
        nonlocal announced
        with one_at_a_time:
            if announced:
                return
            try:
                _announce_third_party(args, client)
            except (OSError, ValueError):
                return
            announced = True

    return _before_reading


def _progress_reporter(args: argparse.Namespace):
    """Return a stderr per-item progress callback, or None.

    All-course fan-outs (digest, sync, assignments, updates, grades, watch)
    can take minutes on a real account; this prints one ``[k/N] label`` line
    per completed item to **stderr** so stdout stays a clean data channel.
    Suppressed in machine modes (``--json``/``--yaml``) and under
    ``-q/--quiet``, so the shared orchestrators (also used by the MCP server
    over stdio) never emit progress on a protocol stream.
    """
    if wants_structured(args) or getattr(args, "quiet", False):
        return None

    def _report(done: int, total: int, label: str) -> None:
        print(f"[{done}/{total}] {label}", file=sys.stderr, flush=True)

    return _report


def _failure_code(exc: Exception) -> str:
    """Return the ``error_code`` for an error that ends a command.

    The code a site's or a download's failure has at the MCP server where
    it has one there. What only a command line can get wrong is
    ``invalid_input``, a configuration that cannot be used
    ``configuration``, a refusal or a fault Moodle reports
    ``moodle_error``, a local file that cannot be read or written
    ``local_file``, and anything else ``failed``.
    """
    named = getattr(exc, "failure_code", None)
    if isinstance(named, str):
        return named
    if isinstance(exc, DownloadError):
        return exc.code
    if isinstance(exc, AssignmentNotFoundError):
        return "assignment_not_found"
    if isinstance(exc, ForumNotFoundError):
        return "forum_not_found"
    if isinstance(exc, ValueError):
        return "invalid_input"
    if isinstance(exc, OSError) and not isinstance(
        exc, (urllib.error.URLError, TimeoutError, ConnectionError),
    ):
        return "local_file"
    known = classify_failure(exc)
    if known != "other":
        return known
    return "moodle_error" if isinstance(exc, MoodleRequestError) else "failed"


def _fail(args: argparse.Namespace, message: str, exc: Exception) -> None:
    """End the command with *message*, as JSON or YAML where that was asked.

    On stderr as one line otherwise, and also once the command has printed
    its answer: a second document after it would make neither readable.
    """
    _end_failed(args, {"error": message, "error_code": _failure_code(exc)})


def _end_failed(args: argparse.Namespace, payload: dict) -> None:
    """Say *payload*'s error the way *args* asked for, and exit 1."""
    told = False
    if wants_structured(args) and not getattr(args, "answered", False):
        # Without the package for YAML there is no document to write, and
        # the error is still said.
        with contextlib.suppress(RuntimeError):
            told = _emit_data(args, payload)
    if not told:
        print(f"Error: {payload['error']}", file=sys.stderr)
        if payload.get("available_sections"):
            print("\nAvailable sections:", file=sys.stderr)
            for name in payload["available_sections"]:
                print(f"  - {name}", file=sys.stderr)
    sys.exit(1)


def _fail_course_error(args: argparse.Namespace, payload: dict) -> None:
    """Emit a course-resolution/not-found failure and exit 1.

    Human mode keeps the existing one-line ``Error:`` on stderr. In
    ``--json``/``--yaml`` mode the same agent-branchable dict the MCP tools
    return (``error_code`` ``course_not_found``/``course_ambiguous``, with
    ``candidates`` where applicable) goes to stdout, so machine callers get
    parseable output instead of an empty stream.
    """
    _end_failed(args, payload)


def _fail_week_not_found(
    args: argparse.Namespace,
    message: str,
    available_sections: list[str],
) -> None:
    """Emit a week-not-found error (structured or human) and exit 1.

    Shared by the week-scoped commands so a nonsense or unmatched week
    fails loudly and identically instead of fabricating output. In
    structured mode it emits an agent-branchable error dict; in human
    mode an ``Error:`` line plus the available section names.
    """
    _end_failed(args, {
        "error": message,
        "error_code": "week_not_found",
        "available_sections": available_sections,
    })


def _now_ts() -> int:
    """Return the time, in one place a test can move."""
    import time as _time

    return int(_time.time())


def _since_to_days(value: str | None, *, default_days: int) -> int:
    """Convert a --since expression into at least one whole day."""
    if value is None:
        return default_days
    import math
    import time as _time

    now = int(_time.time())
    since_ts = parse_since(value, now=now)
    if since_ts is None:
        return default_days
    return max(1, int(math.ceil((now - since_ts) / 86400)))


def _windows_wording() -> bool:
    """Whether to tell the user what a Windows user is told.

    One place for the decision, so a test can ask for either answer
    without changing ``os.name`` for the whole process, which also
    changes which kind of path ``Path`` builds on Python 3.10 and 3.11.
    """
    return os.name == "nt"


def _invocation_hint() -> str:
    """Return the command prefix most likely to work for the user."""
    if sys.argv and "worsaga" in sys.argv[0]:
        if "worsaga.cli" in sys.argv[0]:
            python = "py" if _windows_wording() else "python"
            return f"{python} -m worsaga.cli"
    return "worsaga"


def _same_place(left: Path, right: Path) -> bool:
    """Return True when two paths name the same place, however spelt."""
    try:
        return os.path.normcase(str(left.resolve())) == os.path.normcase(
            str(right.resolve())
        )
    except OSError:
        return False


def _metadata_text(distribution: object, name: str) -> str:
    """Return one metadata file of *distribution*, or an empty string."""
    try:
        return distribution.read_text(name) or ""  # type: ignore[attr-defined]
    except Exception:
        return ""


_UNSET: object = object()

#: What a pipx or uv tool environment may be called and still be written
#: into a command as it stands. Not starting with a hyphen, which the
#: command would read as an option.
_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _same_distribution(name: object) -> bool:
    """Whether *name* is Worsaga's, however an installer spelt it."""
    return isinstance(name, str) and re.sub(r"[-_.]+", "-", name).lower() == "worsaga"


def _uv_tool_requirements(receipt: Path) -> list[str] | None:
    """Return the packages uv's *receipt* says its tool environment holds.

    The tool itself and anything installed ``--with`` it, which is what
    ``uv tool upgrade`` rebuilds the environment from. ``None`` when the
    receipt cannot be read: missing, not TOML, not the shape uv writes,
    or read by a Python with no TOML parser in its standard library
    (3.10), which is not guessed at either.
    """
    try:
        import tomllib
    except ImportError:
        return None
    try:
        requirements = tomllib.loads(receipt.read_text(encoding="utf-8"))[
            "tool"
        ]["requirements"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(requirements, list):
        return None
    names = []
    for entry in requirements:
        if isinstance(entry, dict):
            entry = entry.get("name")
        elif isinstance(entry, str):
            # Older receipts write each one as a requirement string.
            entry = re.match(r"\s*([A-Za-z0-9._-]*)", entry).group(1)
        if not isinstance(entry, str) or not entry:
            return None
        names.append(entry)
    return names


def _install_dirs(environment: Path, *, described: bool) -> list[Path]:
    """Return the directories *environment* itself installs packages into.

    Not everything on ``sys.path``: a virtual environment created with
    ``--system-site-packages`` can import from its base interpreter, and a
    directory named in ``PYTHONPATH`` can hold a ``pip --target`` copy.
    Neither is installed *in* the environment, and upgrading "the
    environment" would leave either copy exactly as it was.

    The directories are the install scheme's ``purelib`` and ``platlib``
    and the site-packages directories ``site`` lists, which on some
    systems name more than the scheme does. Never the prefix itself: on
    Windows ``site`` lists it among the directories it reads, but nothing
    installs a package there, so a copy found in it was put there some
    other way.
    """
    import site
    import sysconfig

    if described:
        base = str(environment)
        scheme = sysconfig.get_paths(vars={
            "base": base, "platbase": base,
            "installed_base": base, "installed_platbase": base,
        })
        found = [
            scheme["purelib"], scheme["platlib"], *site.getsitepackages([base]),
        ]
        prefixes = [environment]
    else:
        in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
        found = (
            site.getsitepackages([sys.prefix, sys.exec_prefix])
            if in_venv else site.getsitepackages()
        )
        found += [sysconfig.get_path("purelib"), sysconfig.get_path("platlib")]
        prefixes = [Path(sys.prefix), Path(sys.exec_prefix)]
    return [
        Path(entry) for entry in found
        if entry and not any(_same_place(Path(entry), p) for p in prefixes)
    ]


def _editable_source(direct_url: str) -> Path | None:
    """Return the directory an editable install records, if it records one."""
    from urllib.parse import urlparse
    from urllib.request import url2pathname

    try:
        recorded = json.loads(direct_url)
        if recorded.get("dir_info", {}).get("editable") is not True:
            return None
        parsed = urlparse(recorded.get("url", ""))
    except (ValueError, AttributeError, TypeError):
        return None
    if parsed.scheme != "file" or not parsed.path:
        return None
    return Path(url2pathname(parsed.path))


def _is_checkouts_package(location: Path, checkout: Path) -> bool:
    """Whether *location* is the package directory of the project at *checkout*.

    Where an install of the project there loads the package from: its
    ``src`` directory or its top level. Being somewhere inside the
    checkout is not enough, since a checkout can hold another one (a
    worktree, a vendored copy) whose package is not the one installed.
    """
    return any(
        _same_place(location, checkout / Path(*layout))
        for layout in (("src", "worsaga"), ("worsaga",))
    )


def _is_source_tree(location: Path) -> bool:
    """Whether *location* sits in a project checkout rather than an install."""
    try:
        return any(
            (parent / "pyproject.toml").is_file()
            for parent in (location.parent, location.parent.parent)
        )
    except OSError:
        return False


def _detect_install(
    *,
    package_dir: Path | str | None = None,
    prefix: Path | str | None = None,
    base_prefix: Path | str | None = None,
    user_site: Path | str | None = None,
    distribution: object = _UNSET,
    externally_managed: bool | None = None,
) -> dict[str, str]:
    """Work out how the running copy of Worsaga was installed.

    ``worsaga update`` can only give advice that works if it knows which
    tool put this copy here: ``pipx upgrade`` fails for somebody who used
    pip, and a pip command run for somebody who used pipx installs a
    second copy beside the one they keep running. Advice that is wrong is
    worse than none, so every answer here needs positive evidence, and
    what cannot be established is ``unknown`` with the ``reason`` why.

    Nothing is executed and no installer is consulted. Each answer is read
    off the running interpreter or a file an installer leaves behind, and
    only the standard library is imported to do it, so this works in the
    barest environment the package can be installed into.

    The result's ``method`` is one of:

    - ``editable``: the installed metadata records a development install
      (``direct_url.json``, PEP 610) of the checkout that is running.
    - ``source``: the code that is running is not an installed
      distribution's - there is none, or the one there is describes a
      different copy - or it sits in a project checkout. There is no
      package here to upgrade.
    - ``pipx``: the copy is in an environment pipx manages, and pipx's own
      record (``pipx_metadata.json``) names Worsaga as its main package or
      as one injected into it (``injected`` is then ``yes``).
    - ``uv-tool``: the copy is in an environment ``uv tool install`` made,
      and uv's record of it (``uv-receipt.toml``) names Worsaga as the
      tool or as installed with it.
    - ``venv``: the copy is in any other virtual environment.
    - ``user``: the copy is in the per-user site-packages directory of an
      interpreter that is not a virtual environment's.
    - ``system``: the copy is in the interpreter's own site-packages.
    - ``unknown``: none of the above could be established.

    "In" an environment means in one of the directories that environment
    installs into (:func:`_install_dirs`), not merely importable from it.

    ``installer`` is what the metadata's ``INSTALLER`` file names (``pip``,
    ``uv``, ...) and is empty when there is no such file, which is allowed
    and proves nothing. ``environment`` is the interpreter's prefix,
    ``location`` the directory the running package was loaded from,
    ``tool`` the name pipx or uv knows the environment by (for pipx that
    includes any ``--suffix``), ``conda`` is ``yes`` for a conda
    environment and ``externally_managed`` is ``yes`` where the
    interpreter carries the marker that makes pip refuse to change it.
    ``ruled_out`` names, space-separated, the usual ways of upgrading
    (``pip``, ``pipx``, ``uv-tool``) that an ``unknown`` answer's evidence
    contradicts, so that they are not offered as guesses.

    The arguments exist so a test can describe an environment; called with
    none, this describes the one it is running in.
    """
    details = {
        "method": "unknown", "installer": "", "environment": "",
        "location": "", "tool": "", "injected": "", "conda": "",
        "externally_managed": "", "reason": "", "ruled_out": "",
    }
    try:
        import importlib.metadata
        import site
        import sysconfig

        location = Path(package_dir or Path(__file__).resolve().parent)
        environment = Path(sys.prefix if prefix is None else prefix)
        base = Path(
            getattr(sys, "base_prefix", sys.prefix)
            if base_prefix is None else base_prefix
        )
        if distribution is _UNSET:
            try:
                distribution = importlib.metadata.distribution("worsaga")
            except importlib.metadata.PackageNotFoundError:
                distribution = None
        if user_site is None:
            try:
                user_site = site.getusersitepackages()
            except Exception:
                user_site = None
        if externally_managed is None:
            stdlib = sysconfig.get_path("stdlib")
            externally_managed = bool(
                stdlib and Path(stdlib, "EXTERNALLY-MANAGED").is_file()
            )
        in_venv = not _same_place(environment, base)
        details.update(
            environment=str(environment),
            location=str(location),
            conda="yes" if (environment / "conda-meta").is_dir() else "",
            externally_managed=(
                "yes" if externally_managed and not in_venv else ""
            ),
        )

        if distribution is None:
            details["method"] = "source"
            return details

        source = _editable_source(_metadata_text(distribution, "direct_url.json"))
        installed_at = Path(distribution.locate_file("worsaga"))  # type: ignore[attr-defined]
        if source is not None:
            # An editable install's metadata says where its checkout is.
            # It is this install only if that checkout's package is the
            # one running: a second checkout on the path, or one inside
            # the recorded one, is not what was installed.
            details["method"] = (
                "editable" if _is_checkouts_package(location, source)
                else "source"
            )
            return details
        if not _same_place(installed_at, location):
            # An installed copy exists, but it is not the one running, so
            # what installed it says nothing about this one.
            details["method"] = "source"
            return details

        installer = _metadata_text(distribution, "INSTALLER").strip().lower()
        # Shown to the user, and written by whatever tool installed the
        # package: keep only what a tool's name is made of.
        details["installer"] = re.sub(r"[^a-z0-9._-]", "", installer)[:32]

        home = location.parent
        owned = any(
            _same_place(home, candidate)
            for candidate in _install_dirs(environment, described=prefix is not None)
        )
        if not owned:
            if (
                not in_venv and user_site
                and _same_place(home, Path(user_site))
            ):
                details["method"] = "user"
            elif _is_source_tree(location):
                details["method"] = "source"
            else:
                details["reason"] = (
                    f"This copy runs from {location}, which is not a "
                    f"directory the Python at {environment} installs into."
                )
                # pip for this Python would install a second copy beside
                # it, and a pipx or uv tool environment installs into its
                # own directories, which this is not one of.
                details["ruled_out"] = "pip pipx uv-tool"
            return details

        if (environment / "pipx_metadata.json").is_file():
            name = environment.name
            # pipx's environment, so neither pip nor uv is how it is
            # upgraded, and "pipx upgrade worsaga" names a different one
            # unless that is what this one is called.
            details["ruled_out"] = (
                "pip uv-tool" if name.lower() == "worsaga"
                else "pip pipx uv-tool"
            )
            try:
                recorded = json.loads(
                    (environment / "pipx_metadata.json").read_text(
                        encoding="utf-8"
                    )
                )
                main = recorded["main_package"]
                main_name = main["package"]
                expected = f"{main_name}{main.get('suffix') or ''}"
                injected = recorded.get("injected_packages") or {}
                injected_names = list(injected)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                details["reason"] = (
                    f"pipx manages the environment at {environment}, but "
                    "its record of what is installed there could not be read."
                )
                return details
            # A record that can be read and does not establish this copy
            # rules pipx out too: "pipx upgrade" upgrades what it records.
            details["ruled_out"] = "pip pipx uv-tool"
            if not _TOOL_NAME_RE.fullmatch(name):
                details["reason"] = (
                    f"pipx manages the environment at {environment}, "
                    "whose name could not be written into a command."
                )
            elif name.lower() != str(expected).lower():
                details["reason"] = (
                    f"pipx manages the environment at {environment}, but "
                    "its record does not match that environment's name."
                )
            elif _same_distribution(main_name):
                details.update(method="pipx", tool=name)
            elif any(_same_distribution(entry) for entry in injected_names):
                details.update(method="pipx", tool=name, injected="yes")
            else:
                details["reason"] = (
                    f"pipx manages the environment at {environment} for "
                    "another package, and has no record of Worsaga in it."
                )
        elif (environment / "uv-receipt.toml").is_file():
            name = environment.name
            # uv's tool environment, so neither pip nor pipx is how it is
            # upgraded, and "uv tool upgrade worsaga" names a different
            # one unless that is what this one is called.
            details["ruled_out"] = (
                "pip pipx" if name.lower() == "worsaga" else "pip pipx uv-tool"
            )
            requirements = _uv_tool_requirements(environment / "uv-receipt.toml")
            if requirements is None:
                details["reason"] = (
                    f"uv manages the tool environment at {environment}, but "
                    "its record of what is installed there could not be read."
                )
                return details
            # As for pipx: what uv records is what it upgrades, and it
            # rebuilds the environment from that record, leaving out
            # anything put there some other way.
            details["ruled_out"] = "pip pipx uv-tool"
            if not any(_same_distribution(entry) for entry in requirements):
                details["reason"] = (
                    f"uv manages the tool environment at {environment} for "
                    "another package, and has no record of Worsaga in it."
                )
            elif _TOOL_NAME_RE.fullmatch(name):
                details.update(method="uv-tool", tool=name)
            else:
                details["reason"] = (
                    f"uv manages the tool environment at {environment}, "
                    "whose name could not be written into a command."
                )
        elif in_venv:
            details["method"] = "venv"
        else:
            details["method"] = "system"
        return details
    except Exception:
        # Advice is all this is for. An environment odd enough to break
        # the detection gets the honest answer, not a traceback.
        details.update(
            method="unknown", installer="", tool="", injected="", ruled_out="",
        )
        return details


def _with_interpreter(
    python: str, before: str, after: str, *, os_name: str | None = None,
) -> tuple[str | None, list[dict[str, str]]]:
    """Write a command that names the interpreter *python*.

    Returns the command and, where no one spelling is safe, labelled
    spellings for particular shells instead. The interpreter is the one
    that is running: a bare ``python`` may not exist (it does not on a
    current macOS or Debian outside a virtual environment) or may be a
    different installation, and then the command upgrades the wrong copy
    or nothing.

    A path has to be quoted to be pasted, and how depends on the shell.
    Every POSIX shell reads single quotes the same way. cmd and PowerShell
    do not agree with each other, so on Windows a path that needs no
    quoting is used as it stands and one that does is given once for each.
    PowerShell ends a single-quoted string at any of five quotation marks,
    the typographic ones included, and reads each doubled as one of
    itself, so every one of them is doubled.

    A path that cannot be written safely at all yields nothing, and so
    does one the output would show differently: the command is printed
    through the same cleaning and redaction as everything else, which
    would turn a path holding a direction override or a ``token=`` into
    a command naming some other path.
    """
    if not python or re.search(r"[\x00-\x1f\x7f]", python):
        return None, []
    if fit_to_leave(python) != python:
        return None, []
    if (os_name or os.name) != "nt":
        import shlex

        return f"{before}{shlex.quote(python)}{after}", []
    if re.fullmatch(r"[A-Za-z0-9_.:\\/-]+", python):
        return f"{before}{python}{after}", []
    options = []
    quoted = "'" + re.sub(
        r"['\u2018\u2019\u201a\u201b]", lambda quote: quote.group() * 2, python,
    ) + "'"
    options.append({
        "label": "in PowerShell",
        # A quoted path at the start of a line is a string, not a command,
        # until the call operator says otherwise.
        "command": f"{before or '& '}{quoted}{after}",
    })
    if not re.search(r'[%"^!]', python):
        options.append({
            "label": "in cmd", "command": f'{before}"{python}"{after}',
        })
    return None, options


def _upgrade_advice(
    install: dict[str, str], *, python: str, os_name: str | None = None,
) -> dict:
    """Return the upgrade advice that fits how Worsaga was installed.

    *install* is :func:`_detect_install`'s answer and *python* the running
    interpreter; *os_name* stands in for ``os.name`` so a test can ask what
    another platform would be told. The result has ``installed`` (a
    sentence saying how this copy got here), ``how`` (what to do),
    ``command`` (the one command to
    run, or ``None`` where no single command is right), ``options``
    (labelled alternatives, each a ``label`` and a ``command``, when there
    is no single command but there are candidates) and ``notes``.

    A command is only given where it would upgrade this copy and is safe
    to paste as it stands. Otherwise the advice says what is known and
    stops there.
    """
    spec = PUBLIC_INSTALL_SPEC
    method = install.get("method", "unknown")
    installer = install.get("installer", "")
    environment = install.get("environment", "")
    tool = install.get("tool", "")
    advice: dict = {"installed": "", "how": "", "command": None,
                    "options": [], "notes": []}
    pip_command, pip_options = _with_interpreter(
        python, "", f' -m pip install --upgrade "{spec}"', os_name=os_name,
    )

    if method == "pipx" and install.get("injected"):
        advice["installed"] = (
            f"Installed with pipx, injected into its '{tool}' environment."
        )
        advice["how"] = (
            "To upgrade that environment and everything injected into it, run:"
        )
        advice["command"] = f"pipx upgrade --include-injected {tool}"
    elif method == "pipx":
        advice["installed"] = (
            "Installed with pipx." if tool.lower() == "worsaga"
            else f"Installed with pipx, as '{tool}'."
        )
        advice["how"] = "To upgrade, run:"
        advice["command"] = f"pipx upgrade {tool}"
    elif method == "uv-tool":
        advice["installed"] = (
            "Installed with uv tool." if tool.lower() == "worsaga"
            else f"Installed with uv tool, in its '{tool}' environment."
        )
        advice["how"] = "To upgrade, run:"
        advice["command"] = f"uv tool upgrade {tool}"
    elif method in ("venv", "user", "system"):
        kind = "conda environment" if install.get("conda") else "Python"
        if method == "venv":
            where = f"in the virtual environment at {environment}"
        elif method == "user":
            where = f"in your user site-packages, for the {kind} at {environment}"
            pip_command, pip_options = _with_interpreter(
                python, "", f' -m pip install --user --upgrade "{spec}"',
                os_name=os_name,
            )
        else:
            where = f"into the {kind} at {environment}"
        by = {"pip": "with pip", "uv": "with uv", "": ""}.get(
            installer, f"by {installer}",
        )
        advice["installed"] = (
            f"Installed {by}, {where}." if by
            else f"Installed {where}; its metadata does not say by which tool."
        )
        if install.get("externally_managed"):
            # pip refuses to change such an interpreter, by design, and
            # the way round that is not advice to hand out.
            advice["how"] = (
                "That Python is marked as managed by something else (the "
                "operating system's package manager, Homebrew, ...), and "
                "pip refuses to change an installation like that. Upgrade "
                "Worsaga with whatever manages it."
            )
            advice["options"] = [{
                "label": (
                    "or install a separate copy with pipx, which leaves "
                    "this one where it is"
                ),
                "command": f'pipx install "{spec}"',
            }]
        elif installer not in ("", "pip", "uv"):
            advice["how"] = (
                f"Upgrade it with {installer}; this command does not know "
                "that tool's commands."
            )
        else:
            if installer == "uv" and method != "user":
                # An environment uv filled may have no pip in it at all.
                advice["command"], advice["options"] = _with_interpreter(
                    python, "uv pip install --python ", f' --upgrade "{spec}"',
                    os_name=os_name,
                )
            else:
                advice["command"], advice["options"] = pip_command, pip_options
                if installer == "uv":
                    advice["notes"].append(
                        "This is pip's command: uv's would install into that "
                        "Python's own site-packages, beside this copy rather "
                        "than over it. It needs pip in that Python."
                    )
            lead = "To upgrade, run" if installer else "If that was pip, run"
            if advice["command"]:
                advice["how"] = f"{lead}:"
            elif advice["options"]:
                advice["how"] = (
                    f"{lead} one of these. The path of the Python that "
                    "runs this copy needs quoting, and how depends on the "
                    "shell:"
                )
            else:
                advice["how"] = (
                    f"Upgrade it with {installer or 'pip'}, using the "
                    "Python that runs this copy; its path could not be "
                    "written into a command safely."
                )
    elif method == "editable":
        advice["installed"] = (
            "Installed as a development (editable) install, running from "
            f"{install.get('location', '')}."
        )
        advice["how"] = (
            "To upgrade, update that checkout (for a git clone: git pull). "
            "The command runs the code there directly, so nothing needs "
            "reinstalling unless its dependencies changed."
        )
    elif method == "source":
        advice["installed"] = (
            "Not installed as a package: this copy is running from "
            f"{install.get('location', '')}."
        )
        advice["how"] = (
            "To upgrade, update those files the way you got them (for a "
            "git clone: git pull)."
        )
    else:
        advice["installed"] = (
            "Installed in a way this command could not determine."
        )
        if install.get("reason"):
            advice["notes"].append(install["reason"])
        # The usual ways, less each that what was found contradicts, and
        # pip on a Python that refuses it, as everywhere else here.
        ruled_out = set(install.get("ruled_out", "").split())
        if install.get("externally_managed"):
            ruled_out.add("pip")
        candidates = [
            ("pipx", "if that was pipx", "pipx upgrade worsaga"),
            ("uv-tool", "if that was uv tool", "uv tool upgrade worsaga"),
            ("pip", "if that was pip, into the Python that runs this copy",
             pip_command),
        ]
        advice["options"] = [
            {"label": label, "command": command}
            for way, label, command in candidates
            if command and way not in ruled_out
        ]
        if pip_command is None and "pip" not in ruled_out:
            # No one spelling of the interpreter's path is safe in every
            # shell, so pip is offered once for each that has one.
            advice["options"] += [
                {"label": f"{candidates[2][1]}, {option['label']}",
                 "command": option["command"]}
                for option in pip_options
            ]
        advice["how"] = (
            "Upgrade it with whichever tool you installed it with. The "
            "usual ones:" if advice["options"]
            else "Upgrade it with whichever tool you installed it with."
        )
    return advice


#: How wide a table's date column is: a date of another year, which is the
#: longest :func:`timestamp_to_display` writes.
DATE_WIDTH = len("Dec 31 2025 23:59 UTC+01:00")


def _display_timestamp(value) -> str:
    """Return a compact timestamp for human CLI tables."""
    try:
        return timestamp_to_display(value)
    except (TypeError, ValueError, OverflowError):
        return str(value or "")


def _print_setup_success(
    dest,
    *,
    storage: str = "file",
    status: credstore.StoreStatus | None = None,
    why_file: str = "",
    notes: list[str] | None = None,
    entry: tuple[str, str] | None = None,
) -> None:
    """Print post-setup success message with platform-aware guidance.

    Says where the token went. When that is the config file it says so in
    as many words — plain text, which file, and how to get the credential
    store instead — because a token in a file is a choice the user should
    see being made, never something that happened quietly.
    """
    cmd = _invocation_hint()
    print(f"\nConfig saved to {dest}")
    if storage == "keyring" and status is not None:
        where = (
            f" as '{entry[0]}' for '{entry[1]}'" if entry is not None else ""
        )
        print(
            f"Token saved in {status.describe()}{where}. The config file "
            "holds the site address and user id, and no token."
        )
        if status.persistence_note():
            print(status.persistence_note())
    else:
        print(
            "Token saved in that file, in plain text: any program running "
            "as your user account can read it."
        )
        if why_file:
            print(why_file)
    if not _windows_wording():
        print("Permissions set to owner-only (600).")
    elif secureio.private_to_this_account(dest):
        print(
            "Access is limited to your Windows account, SYSTEM and "
            "Administrators."
        )
    for note in notes or []:
        print(note)
    print()
    print("Setup complete! Try these next:")
    print(f"  {cmd} courses                    # list your enrolled courses")
    print(f"  {cmd} deadlines                  # check upcoming deadlines")
    print(f"  {cmd} contents <course> --week 1 # explore week content")
    print(f"  {cmd} materials <course> --week 1          # list available files")
    print(f"  {cmd} download <course> --week 1 --index 0 # download a file")
    print(f"  {cmd} summary <course> --week 1  # Study notes for a week")


# ── Normalizers ──────────────────────────────────────────────────


def _normalize_courses(courses: list[dict]) -> list[dict]:
    """Return a stable, minimal representation of enrolled courses.

    The short code is spelt as the resolver compares it
    (:func:`worsaga.courses.shown_course_code`), so a code taken from
    this listing names the same course when it is passed back.
    """
    return [
        {
            "id": c["id"],
            "shortname": shown_course_code(c.get("shortname", "")),
            "fullname": clean_text(c.get("fullname")),
        }
        for c in courses
    ]


def _normalize_contents(sections: list[dict]) -> list[dict]:
    """Return a stable, minimal representation of course sections.

    A module's link is listed by the rule every listing of the course
    uses (:func:`worsaga.materials.listed_link`), as the raw contents are.
    """
    result = []
    for s in sections:
        modules = []
        for m in s.get("modules", []):
            modules.append({
                "id": m.get("id"),
                "name": shown_name(m),
                "type": m.get("modname", ""),
                "url": listed_link(m.get("url", "")),
            })
        result.append({
            "section": s.get("section"),
            "name": shown_name(s),
            "modules": modules,
        })
    return result


# ── Commands ──────────────────────────────────────────────────────


def cmd_courses(args: argparse.Namespace) -> None:
    client = _client(args)
    courses = client.get_courses()
    payload = (
        listed_raw_courses(courses) if getattr(args, "raw", False)
        else _normalize_courses(courses)
    )
    if _emit_data(args, payload):
        return
    if not courses:
        print("No enrolled courses found.")
        return
    # The one table whose codes are there to be typed back, so they are
    # never cut: a code cut to fit named no course.
    codes = [shown_course_code(c.get("shortname", "")) for c in courses]
    width = max(20, *(len(code) for code in codes))
    print(f"{'ID':>8}  {'Short code':<{width}}  {'Full name'}")
    print(f"{'-' * 8}  {'-' * width}  {'-' * 40}")
    for c, code in zip(courses, codes, strict=True):
        print(f"{c['id']:>8}  {code:<{width}}  {clean_text(c.get('fullname'))}")


def cmd_deadlines(args: argparse.Namespace) -> None:
    client = _client(args)
    deadlines = get_upcoming_deadlines(client, lookahead_days=args.days)
    if _emit_data(args, deadlines):
        return
    if not deadlines:
        print(f"No deadlines in the next {args.days} days.")
        return
    print(f"{'Due':<{DATE_WIDTH}}  {'Days':>4}  {'Type':<12}  {'Course':<15}  {'Name'}")
    print(f"{'-' * DATE_WIDTH}  {'-' * 4}  {'-' * 12}  {'-' * 15}  {'-' * 30}")
    for d in deadlines:
        print(
            f"{d['due_str']:<{DATE_WIDTH}}  {d['days_left']:>4}  {d['type']:<12}  "
            f"{d['course']:<15}  {d['name']}"
        )


def cmd_grades(args: argparse.Namespace) -> None:
    client = _client(args)
    course_id = _resolve_course_id(client, args.course) if args.course else None

    if getattr(args, "summary", False):
        summary = build_grade_summary(
            client, course_id=course_id, on_progress=_progress_reporter(args),
        )
        _fail_without_gradebooks(args, summary)
        if _emit_data(args, summary):
            return
        print(f"Grade items: {summary['total_items']}")
        for status, count in summary["status_counts"].items():
            print(f"  {status}: {count}")
        _note_missing_gradebooks(summary.get("warnings") or [])
        return

    grade_result = collect_grades_data(
        client, course_id=course_id, on_progress=_progress_reporter(args),
    )
    grades = listed = grade_result["grades"]
    if getattr(args, "missing", False):
        grades = [
            grade for grade in grades
            if grade.get("status") in {"missing", "unreleased"}
        ]
    elif not getattr(args, "all", False):
        grades = [
            grade for grade in grades
            if grade.get("status") != "unknown"
        ]

    _fail_without_gradebooks(args, grade_result)
    warnings = grade_result.get("warnings") or []
    if _emit_data(args, grades):
        _note_missing_gradebooks(warnings)
        return
    if not grades:
        # "None found" was said of a gradebook full of items nobody has
        # marked yet, and of courses that would not show theirs.
        if not listed:
            print("No grade items found.")
        elif getattr(args, "missing", False):
            print(
                f"No missing or unreleased grades among {len(listed)} "
                "grade item(s)."
            )
        else:
            print(
                f"No grades yet: {len(listed)} grade item(s) are listed "
                "without one. Add --all to see them."
            )
        _note_missing_gradebooks(warnings)
        return

    print(
        f"{'Course':<15}  {'Item':<30}  {'Grade':<14}  "
        f"{'Percent':>8}  {'Weight':>8}  {'Status':<10}  {'Feedback'}"
    )
    print(
        f"{'-' * 15}  {'-' * 30}  {'-' * 14}  "
        f"{'-' * 8}  {'-' * 8}  {'-' * 10}  {'-' * 20}"
    )
    for grade in grades:
        percent = grade.get("percentage")
        weight = grade.get("weight")
        percent_text = "" if percent is None else f"{percent:g}"
        weight_text = "" if weight is None else f"{weight:g}"
        feedback = "yes" if grade.get("feedback") else ""
        print(
            f"{truncate_cell(grade['course_shortname'], 15):<15}  "
            f"{truncate_cell(grade['item_name'], 30):<30}  "
            f"{truncate_cell(grade['grade_display'], 14):<14}  "
            f"{percent_text:>8}  {weight_text:>8}  "
            f"{grade['status']:<10}  {feedback}"
        )
    _note_missing_gradebooks(warnings)


def _fail_without_gradebooks(args: argparse.Namespace, result: dict) -> None:
    """End the command where not one course's gradebook came back.

    An empty answer would say that there are no grades.
    """
    error = no_gradebook_read(result)
    if error is not None:
        _end_failed(args, error)


def _note_missing_gradebooks(warnings: list) -> None:
    """Say how many courses' grades are not in what was just printed."""
    unread = [w for w in warnings if not w.get("refused")]
    if len(warnings) > len(unread):
        print(
            f"Skipped {len(warnings) - len(unread)} course gradebook(s) "
            "that Moodle would not allow this account to view.",
            file=sys.stderr,
        )
    if unread:
        print(
            f"Could not read {len(unread)} course gradebook(s), so their "
            f"grades are missing here: {unread[0].get('message', '')}",
            file=sys.stderr,
        )


#: What ``assignments --status`` takes: the statuses Worsaga derives, and
#: Moodle's own for a submission.
_ASSIGNMENT_STATUSES = frozenset({
    "graded", "submitted", "missing", "not_submitted", "unknown",
    "new", "draft", "reopened",
})


def cmd_assignments(args: argparse.Namespace) -> None:
    client = _client(args)
    course_id = _resolve_course_id(client, args.course) if args.course else None
    assignments = get_assignments_data(
        client,
        course_id=course_id,
        include_feedback=getattr(args, "include_feedback", False),
        on_progress=_progress_reporter(args),
    )

    if getattr(args, "due_soon", False):
        assignments = [
            assignment for assignment in assignments
            if assignment.get("days_left") is not None
            and 0 <= assignment["days_left"] <= args.days
        ]

    if getattr(args, "status", None) is not None:
        wanted = args.status.strip().lower()
        known = _ASSIGNMENT_STATUSES | {
            str(assignment["submission_status"]).lower()
            for assignment in assignments if assignment.get("submission_status")
        }
        if wanted not in known:
            # Answered with an empty list, a misspelt status read as
            # nothing outstanding.
            raise ValueError(
                f"no assignment status is called '{wanted}': use one of "
                f"{', '.join(sorted(known))}."
            )
        assignments = [
            assignment for assignment in assignments
            if str(assignment.get("status", "")).lower() == wanted
            or str(assignment.get("submission_status", "")).lower() == wanted
        ]

    if _emit_data(args, assignments):
        return
    if not assignments:
        print("No assignments found.")
        return

    print(
        f"{'Due':<{DATE_WIDTH}}  {'Days':>4}  {'Course':<15}  "
        f"{'Status':<13}  {'Submitted':<9}  {'Name'}"
    )
    print(
        f"{'-' * DATE_WIDTH}  {'-' * 4}  {'-' * 15}  "
        f"{'-' * 13}  {'-' * 9}  {'-' * 30}"
    )
    for assignment in assignments:
        days = assignment.get("days_left")
        days_text = "" if days is None else str(days)
        submitted = assignment.get("submitted")
        submitted_text = "" if submitted is None else str(submitted).lower()
        print(
            f"{assignment.get('due_str', ''):<{DATE_WIDTH}}  "
            f"{days_text:>4}  "
            f"{truncate_cell(assignment['course_shortname'], 15):<15}  "
            f"{assignment['status']:<13}  "
            f"{submitted_text:<9}  "
            f"{assignment['name']}"
        )


def _reading_other_peoples_writing(
    args: argparse.Namespace, client: MoodleClient, *, by_account: bool = False,
) -> None:
    """Show the notice now: the command's request for others' writing is next.

    For the commands that make one such request, once everything before
    it is settled: their arguments, the course, and, *by_account*, the
    account. Notifications and messages are asked for by user id, which a
    real client looks up by a request of its own that can fail. A command
    that fails on any of those reads nothing, and the notice, spent when
    shown, is still owed. The MCP server's tools do the same.
    """
    if by_account:
        # A client with no such lookup has nothing to settle.
        getattr(client, "userid", None)
    _before_protected_read(args, client)()


def cmd_forums(args: argparse.Namespace) -> None:
    client = _client(args)
    course_id = _resolve_course_id(client, args.course)
    # The forum list is this command's one request, and what it reads is
    # the forums' names and the descriptions their authors wrote.
    _reading_other_peoples_writing(args, client)
    forums = get_course_forums_data(client, course_id)
    if _emit_data(args, forums):
        return
    if not forums:
        print("No forums found.")
        return
    print(f"{'Forum':<35}  {'Type':<12}  {'Discussions':>11}  {'Announcements'}")
    print(f"{'-' * 35}  {'-' * 12}  {'-' * 11}  {'-' * 13}")
    for forum in forums:
        count = forum.get("discussion_count")
        count_text = "" if count is None else str(count)
        ann = "yes" if forum.get("is_announcement") else ""
        print(
            f"{truncate_cell(forum['name'], 35):<35}  "
            f"{truncate_cell(forum['type'], 12):<12}  "
            f"{count_text:>11}  {ann}"
        )


def cmd_forum(args: argparse.Namespace) -> None:
    if args.action != "latest":
        raise ValueError(f"unknown forum action: {args.action}")
    client = _client(args)
    course_id = _resolve_course_id(client, args.course)
    # Told at the first request for a forum's discussions, which a course
    # without forums never makes.
    discussions = get_forum_discussions_data(
        _SaysSoBeforeForumPosts(client, _before_protected_read(args, client)),
        course_id,
    )
    if _emit_data(args, discussions):
        return
    if not discussions:
        print("No forum discussions found.")
        return
    print(f"{'Modified':<{DATE_WIDTH}}  {'Forum':<25}  {'Unread':>6}  {'Discussion'}")
    print(f"{'-' * DATE_WIDTH}  {'-' * 25}  {'-' * 6}  {'-' * 30}")
    for discussion in discussions:
        unread = discussion.get("unread_count")
        unread_text = "" if unread is None else str(unread)
        modified = _display_timestamp(
            discussion.get("modified_at") or discussion.get("created_at")
        )
        print(
            f"{modified:<{DATE_WIDTH}}  "
            f"{truncate_cell(discussion['forum_name'], 25):<25}  "
            f"{unread_text:>6}  {discussion['name']}"
        )


def cmd_updates(args: argparse.Namespace) -> None:
    since_days = _since_to_days(args.since, default_days=7)
    client = _client(args)
    course_id = _resolve_course_id(client, args.course) if args.course else None
    # Told at the first request for a forum's discussions: the course list
    # and the forums come first, and either can fail or come back empty.
    updates = get_latest_updates_data(
        _SaysSoBeforeForumPosts(client, _before_protected_read(args, client)),
        course_id=course_id, since_days=since_days,
        on_progress=_progress_reporter(args),
    )
    if _emit_data(args, updates):
        return
    if not updates:
        print(f"No updates in the last {since_days} day(s).")
        return
    print(f"{'Course':<15}  {'Forum':<25}  {'Updated':<{DATE_WIDTH}}  {'Discussion'}")
    print(f"{'-' * 15}  {'-' * 25}  {'-' * DATE_WIDTH}  {'-' * 30}")
    for update in updates:
        updated = _display_timestamp(
            update.get("modified_at") or update.get("created_at")
        )
        print(
            f"{truncate_cell(update.get('course_shortname', ''), 15):<15}  "
            f"{truncate_cell(update['forum_name'], 25):<25}  "
            f"{updated:<{DATE_WIDTH}}  "
            f"{update['name']}"
        )


def cmd_notifications(args: argparse.Namespace) -> None:
    client = _client(args)
    _reading_other_peoples_writing(args, client, by_account=True)
    notifications = get_notifications_data(
        client,
        unread_only=getattr(args, "unread_only", False),
    )
    if _emit_data(args, notifications):
        return
    if not notifications:
        print("No notifications found.")
        return
    print(f"{'Created':<{DATE_WIDTH}}  {'Read':<5}  {'Sender':<20}  {'Subject'}")
    print(f"{'-' * DATE_WIDTH}  {'-' * 5}  {'-' * 20}  {'-' * 30}")
    for notification in notifications:
        read = notification.get("read")
        read_text = "" if read is None else str(read).lower()
        created = _display_timestamp(notification.get("created_at"))
        print(
            f"{created:<{DATE_WIDTH}}  "
            f"{read_text:<5}  {truncate_cell(notification['sender'], 20):<20}  "
            f"{notification['subject']}"
        )


def cmd_inbox(args: argparse.Namespace) -> None:
    since_days = _since_to_days(args.since, default_days=0) if args.since else None
    client = _client(args)
    _reading_other_peoples_writing(args, client, by_account=True)
    messages = get_messages_data(client, since_days=since_days)
    if _emit_data(args, messages):
        return
    if not messages:
        print("No messages found.")
        return
    print(f"{'Created':<{DATE_WIDTH}}  {'Read':<5}  {'Sender':<20}  {'Subject'}")
    print(f"{'-' * DATE_WIDTH}  {'-' * 5}  {'-' * 20}  {'-' * 30}")
    for message in messages:
        read = message.get("read")
        read_text = "" if read is None else str(read).lower()
        created = _display_timestamp(message.get("created_at"))
        print(
            f"{created:<{DATE_WIDTH}}  "
            f"{read_text:<5}  {truncate_cell(message['sender'], 20):<20}  "
            f"{message['subject']}"
        )


def cmd_digest(args: argparse.Namespace) -> None:
    client = _client(args)
    since_days = _since_to_days(args.since, default_days=1)
    # The digest folds forum updates, notifications, and messages in with
    # the user's own deadlines and assignments: told at the first of
    # those requests, if one is made.
    digest = get_digest_data(
        client, since_days=since_days, on_progress=_progress_reporter(args),
        before_protected_read=_before_protected_read(args, client),
    )
    if _emit_data(args, digest):
        return
    print(f"Digest: last {since_days} day(s)")
    now = _now_ts()
    for key in ("deadlines", "assignments", "updates", "notifications", "messages"):
        items = digest.get(key, [])
        note = ""
        if key == "assignments" and items:
            # Every one of the enrolled courses', whenever it was due. A
            # due date only makes work late; the cut-off closes it, and
            # many assignments have none.
            missing = [
                item for item in items
                if item.get("submitted") is False and not item.get("graded")
                and (item.get("cutoff_at") or now) >= now
            ]
            late = sum(
                0 < (item.get("due_at") or 0) < now for item in missing
            )
            unknown = sum(
                item.get("submitted") is None and not item.get("graded")
                for item in items
            )
            note = f" ({len(missing) - late} still to hand in" + (
                f", {late} overdue" if late else ""
            ) + (f", {unknown} could not be checked" if unknown else "") + ")"
        print(f"{key}: {len(items)}{note}")
    if digest.get("warnings"):
        print("Warnings:")
        for warning in digest["warnings"]:
            print(f"  {warning}")


def cmd_calendar(args: argparse.Namespace) -> None:
    client = _client(args)
    course_id = _resolve_course_id(client, args.course) if args.course else None
    events = get_calendar_events_data(
        client,
        course_id=course_id,
        days=args.days,
        week=args.week,
    )
    if _emit_data(args, events):
        return
    if not events:
        if args.week is not None:
            print(f"No calendar events for week '{args.week}' in the next {args.days} days.")
        else:
            print(f"No calendar events in the next {args.days} days.")
        return
    print(f"{'Start':<{DATE_WIDTH}}  {'Type':<12}  {'Course':<8}  {'Name'}")
    print(f"{'-' * DATE_WIDTH}  {'-' * 12}  {'-' * 8}  {'-' * 30}")
    for event in events:
        course = "" if event.get("course_id") is None else str(event["course_id"])
        print(
            f"{event['start_str']:<{DATE_WIDTH}}  {truncate_cell(event['event_type'], 12):<12}  "
            f"{course:<8}  {event['name']}"
        )


def cmd_contents(args: argparse.Namespace) -> None:
    client = _client(args)
    course_id = _resolve_course_id(client, args.course)
    contents = client.get_course_contents(course_id)

    # Filter by week if requested
    if args.week is not None:
        available = section_names(contents)
        contents = sections_matching_week(contents, args.week)
        if not contents:
            _fail_week_not_found(
                args,
                week_not_found_message(
                    args.week, course_label(client, course_id),
                ),
                available,
            )

    payload = (
        listed_raw_contents(contents) if getattr(args, "raw", False)
        else _normalize_contents(contents)
    )
    if _emit_data(args, payload):
        return
    if not contents:
        print("No sections found.")
        return
    for section in contents:
        print(f"\n## {shown_name(section) or 'Untitled section'}")
        modules = section.get("modules", [])
        if not modules:
            print("   (empty)")
            continue
        for mod in modules:
            mod_type = mod.get("modname", "?")
            print(f"   [{mod_type}] {shown_name(mod) or '?'}")


def cmd_materials(args: argparse.Namespace) -> None:
    client = _client(args)
    course_id = _resolve_course_id(client, args.course)
    sections = client.get_course_contents(course_id)

    if args.week is not None:
        matched_sections = sections_matching_week(sections, args.week)
        if not matched_sections:
            # No section matches this week at all: an explicit failure,
            # not an empty listing (unmatched weeks used to be silent).
            _fail_week_not_found(
                args,
                week_not_found_message(
                    args.week, course_label(client, course_id),
                ),
                section_names(sections),
            )
        materials = extract_materials(
            matched_sections, course_id, base_url=client.base_url,
        )
    else:
        materials = extract_materials(sections, course_id, base_url=client.base_url)

    payload = (
        listed_file_urls(materials) if getattr(args, "include_file_urls", False)
        else strip_file_urls(materials)
    )
    if _emit_data(args, payload):
        return

    if not materials:
        # Reaching here with a week means a section matched but has no
        # files: a valid empty listing (exit 0), distinct from the
        # week-not-found failure handled above.
        if args.week is not None:
            print(
                f"No materials found for week {args.week} "
                "(section found, but it has no downloadable files)."
            )
        else:
            print("No materials found.")
        return

    print(
        f"{'Section':<30}  {'Module':<25}  {'Type':<10}  "
        f"{'File':<30}  {'Size':>10}"
    )
    print(
        f"{'-' * 30}  {'-' * 25}  {'-' * 10}  "
        f"{'-' * 30}  {'-' * 10}"
    )
    for m in materials:
        size = m["file_size"]
        size_str = (
            f"{size / 1_048_576:.1f} MB" if size >= 1_048_576
            else f"{size / 1024:.0f} KB" if size > 0
            else ""
        )
        # A name of spaces alone is a file's, and showed as an empty cell.
        file_display = m["file_name"] or "(link)"
        if not str(file_display).strip():
            file_display = "(unnamed)"
        print(
            f"{truncate_cell(m['section_name'], 30):<30}  "
            f"{truncate_cell(m['module_name'], 25):<25}  "
            f"{m['module_type']:<10}  {truncate_cell(file_display, 30):<30}  "
            f"{size_str:>10}"
        )


def _select_week_material(
    args: argparse.Namespace,
    client: MoodleClient,
    course_id: int,
) -> dict:
    """Discover materials for ``args.week`` and select exactly one.

    Shared by the ``download`` and ``extract`` commands. On no materials
    or an ambiguous/failed selection, emits the structured (or human)
    candidate error exactly like ``download`` always has and exits 1.
    """
    from worsaga.materials import candidate_summary

    sections = client.get_course_contents(course_id)

    if not sections_matching_week(sections, args.week):
        # No section matches this week: fail with the clear week-not-found
        # message (exit 1), the same signal both surfaces now use.
        _fail_week_not_found(
            args,
            week_not_found_message(args.week, course_label(client, course_id)),
            section_names(sections),
        )

    materials = get_section_materials(
        sections, course_id, args.week, base_url=client.base_url,
    )

    if not materials:
        # Section matched but holds no downloadable files. Download/extract
        # could not do their job, so this stays an exit-1 failure.
        msg = f"No materials found for week {args.week}."
        if wants_structured(args):
            _emit_data(args, {
                "error": msg, "error_code": "no_materials", "candidates": [],
            })
        else:
            print(msg, file=sys.stderr)
        sys.exit(1)

    try:
        return select_material(
            materials, match=getattr(args, "match", None),
            index=getattr(args, "index", None),
        )
    except MaterialSelectionError as exc:
        candidates = [
            candidate_summary(c, i)
            for i, c in enumerate(exc.candidates)
        ]
        if wants_structured(args):
            _emit_data(args, {
                "error": str(exc),
                "error_code": exc.code,
                "candidates": candidates,
            })
        else:
            print(f"Error: {exc}", file=sys.stderr)
            if candidates:
                print("\nAvailable materials:", file=sys.stderr)
                # Named as the line printed before a fetch names it: a file
                # name of spaces alone is called after its module, and one
                # with no name at all what this command calls it.
                unnamed = "material" if args.command == "extract" else "download"
                for c in candidates:
                    shown = material_display_name(c, fallback=unnamed)
                    print(
                        f"  [{c['index']}] {shown}  ({c['section_name']})",
                        file=sys.stderr,
                    )
        sys.exit(1)


def _git_worktree_root(path: Path) -> Path | None:
    """Return the working tree *path* sits in, or None.

    Walks *path* and its parents looking for a ``.git`` entry. The entry
    is accepted whether it is a directory (an ordinary clone) or a *file*
    (a linked worktree or a submodule, where ``.git`` holds a
    ``gitdir:`` pointer) — checking only for a directory would miss both
    and report a repository as safe.

    Purely advisory, and deliberately cheap: no ``git`` process is run,
    and any filesystem error along the way is treated as "not a
    repository" rather than propagated, because this answer only ever
    decides whether to print one warning line.
    """
    try:
        current = path.resolve()
    except OSError:
        return None
    for candidate in (current, *current.parents):
        try:
            if (candidate / ".git").exists():
                return candidate
        except OSError:
            return None
    return None


def _resolve_output_dir(args: argparse.Namespace) -> Path:
    """Return the directory a download or study pack should be written to.

    ``--output`` when given, and otherwise Worsaga's own downloads
    directory — the same one the MCP tools write into, so the two
    surfaces cannot drift apart. Always absolute, so what the command
    prints afterwards is a path the user can act on rather than something
    relative to a working directory they may already have left.
    """
    chosen = getattr(args, "output", None)
    directory = Path(chosen) if chosen else default_downloads_dir()
    try:
        return directory.resolve()
    except OSError:
        return directory


def _warn_if_inside_repository(args: argparse.Namespace, dest: Path) -> None:
    """Warn once on stderr when *dest* is inside a git working tree.

    Course materials are usually somebody else's copyrighted work, and a
    repository is a place whose whole purpose is to publish what is in
    it: one ``git add -A`` away from a lecture recording or a set of
    slides being pushed to a public remote. Worsaga cannot know whether
    that was intended, so it says so and continues — a refusal would be
    wrong for the many legitimate reasons to keep notes under version
    control.
    """
    if args.quiet:
        return
    root = _git_worktree_root(dest)
    if root is None:
        return
    where = (
        f"{dest} is a git repository"
        if root == dest
        else f"{dest} is inside the git repository at {root}"
    )
    print(
        f"Warning: {where}. Course materials are usually copyrighted; keep "
        "them out of commits.",
        file=sys.stderr,
    )


def cmd_download(args: argparse.Namespace) -> None:
    client = _client(args)
    course_id = _resolve_course_id(client, args.course)
    chosen = _select_week_material(args, client, course_id)
    dest_dir = _resolve_output_dir(args)
    _warn_if_inside_repository(args, dest_dir)

    if not args.quiet:
        print(
            f"Downloading {material_display_name(chosen)}...",
            file=sys.stderr,
        )

    try:
        result = download_material(client, chosen, output_dir=dest_dir)
    except DownloadError as exc:
        if wants_structured(args):
            _emit_data(args, {"error": str(exc), "error_code": exc.code})
        else:
            print(f"Error ({exc.code}): {exc}", file=sys.stderr)
        sys.exit(1)

    if not args.quiet:
        # Saved anyway: here the request is the person's own. But a file
        # picked by --index or --match is not always one they looked at
        # closely, so say once if it is a kind that acts when opened.
        caution = downloadpolicy.caution(
            material_display_name(chosen),
            chosen.get("file_name") or chosen.get("module_name") or "",
            Path(result["local_path"]).name,
            declared_type=chosen.get("mime_type", ""),
        )
        if caution:
            print(caution, file=sys.stderr)

    if _emit_data(args, result):
        return
    else:
        size = result["bytes_written"]
        size_str = (
            f"{size / 1_048_576:.1f} MB" if size >= 1_048_576
            else f"{size / 1024:.0f} KB" if size > 0
            else "0 B"
        )
        print(f"Saved: {result['local_path']} ({size_str})")


def cmd_extract(args: argparse.Namespace) -> None:
    client = _client(args)
    course_id = _resolve_course_id(client, args.course)
    chosen = _select_week_material(args, client, course_id)

    if not args.quiet:
        print(
            f"Extracting {material_display_name(chosen, fallback='material')}...",
            file=sys.stderr,
        )

    max_chars = args.max_chars if args.max_chars is not None else MAX_TEXT_PER_FILE
    try:
        result = extract_material_content(
            client, chosen, max_chars=max_chars, clean=not args.raw,
        )
    except DownloadError as exc:
        if wants_structured(args):
            _emit_data(args, {"error": str(exc), "error_code": exc.code})
        else:
            print(f"Error ({exc.code}): {exc}", file=sys.stderr)
        sys.exit(1)

    if _emit_data(args, result):
        return

    unit = "Slide" if result["file_type"] == "pptx" else "Page"
    # ASCII separators only: Windows consoles often use cp1252, where
    # box-drawing characters raise UnicodeEncodeError.
    print(f"# {result['filename']} - {result['section_name']}")
    for page in result["pages"]:
        print(f"\n--- {unit} {page['page']} ---")
        if page["markdown"]:
            print(page["markdown"])
        for page_warning in page["warnings"]:
            print(f"Warning ({unit.lower()} {page['page']}): {page_warning}",
                  file=sys.stderr)
    if not result["pages"]:
        print("(no extractable text)")
    for warning in result["warnings"]:
        print(f"Warning: {warning}", file=sys.stderr)


def cmd_summary(args: argparse.Namespace) -> None:
    client = _client(args)
    course_id = _resolve_course_id(client, args.course)
    sections = client.get_course_contents(course_id)
    week_query = args.week

    # Fail fast on a week that matches no section, before printing any
    # preamble or extracting anything, so a nonsense week errors instead
    # of fabricating a summary.
    section, _, section_name = find_best_section(sections, week_query)
    if section is None:
        _fail_week_not_found(
            args,
            week_not_found_message(week_query, course_label(client, course_id)),
            section_names(sections),
        )

    if not wants_structured(args):
        print(week_heading(week_query, section_name))
        if section and section.get("modules"):
            overview = summarize_modules(section["modules"])
            if overview:
                print(f"Materials: {overview}")
            print()

    def _on_extract(filename: str) -> None:
        if not wants_structured(args) and not args.quiet:
            print(f"  Extracting {filename}...", file=sys.stderr)

    result = build_weekly_summary(
        client, course_id, week_query,
        sections=sections,
        on_extract=_on_extract,
    )

    if _emit_data(args, result):
        return

    print(f"Study notes ({result['method']}):")
    print(format_bullets(result["bullets"]))
    for warning in result.get("warnings", []):
        print(f"Warning: {warning}", file=sys.stderr)


def cmd_search(args: argparse.Namespace) -> None:
    client = _client(args)
    course_id = _resolve_course_id(client, args.course)
    sections = client.get_course_contents(course_id)
    results = search_course_content(sections, args.query)

    if _emit_data(args, results):
        return

    if not results:
        print(f"No matches for '{args.query}'.")
        return

    print(f"{'Section':<30}  {'Module':<30}  {'Type':<12}")
    print(f"{'-' * 30}  {'-' * 30}  {'-' * 12}")
    for r in results:
        print(
            f"{truncate_cell(r['section_name'], 30):<30}  "
            f"{truncate_cell(r['module_name'], 30):<30}  "
            f"{r['module_type']:<12}"
        )


def _fail_index(result: dict) -> None:
    """Report an index build that indexed nothing and exit non-zero.

    The sibling of :func:`_fail_sync`, for the same reason: every count
    in such a result is zero, exactly as it is for a build that found
    nothing new, so "Indexed <site>" and exit 0 told a person and a
    scheduler alike that a build which never happened had gone fine. The
    headline says which kind of failure it was, because each sends the
    reader somewhere different; the detail is in the warnings below it.
    """
    reason = result.get("failure_reason")
    if reason == "write_refused":
        headline = (
            "the index could not be updated - nothing was written to the "
            "local search index."
        )
    elif reason == "unverified_account":
        headline = (
            "nothing was indexed - the Moodle account behind this run "
            "could not be verified."
        )
    elif reason == "week_not_found":
        headline = "nothing was indexed - no such week was found."
    else:
        headline = (
            "the index build failed - no course's contents could be "
            f"fetched from {result.get('site', 'Moodle')}."
        )
    print(f"Error: {headline}", file=sys.stderr)
    for warning in result.get("warnings") or []:
        print(f"  {warning}", file=sys.stderr)
    sys.exit(1)


def cmd_index(args: argparse.Namespace) -> None:
    client = _client(args)

    def _on_file(filename: str) -> None:
        if not wants_structured(args) and not args.quiet:
            print(f"  Indexing {filename}...", file=sys.stderr)

    # The course is handed over as it was typed. The build resolves it
    # against the course list it fetches anyway, after it has asked the
    # index whether it will take anything, so a named course costs no
    # request of its own and a list that cannot be fetched is the build's
    # outcome rather than an error raised on the way to it.
    result = build_text_index(
        client,
        course=args.course,
        week=args.week,
        max_files=args.max_files,
        on_file=_on_file,
    )

    outcome = result.get("outcome", "success")
    if _emit_data(args, result):
        # Structured mode has the outcome in the payload it just printed,
        # but the exit code has to agree with it.
        if outcome == "failed":
            sys.exit(1)
        return
    if outcome == "failed":
        _fail_index(result)

    if outcome == "partial":
        print(
            f"Partly indexed {result['site']} - "
            f"{result.get('courses_failed', 0)} course(s) could not be "
            "read (see warnings)"
        )
    else:
        print(f"Indexed {result['site']}")
    removed = result.get("files_removed", 0)
    removed_note = f", {removed} removed" if removed else ""
    print(
        f"  files: {result['files_indexed']} indexed, "
        f"{result['files_unchanged']} unchanged, "
        f"{result['files_failed']} failed, "
        f"{result['files_skipped_unsupported']} skipped (no extractor)"
        f"{removed_note}"
    )
    stats = result["index"]
    print(
        f"  index: {stats['documents']} files / {stats['pages']} pages "
        f"across {stats['courses']} course(s)"
    )
    print(f"  path:  {result['index_path']}")
    if result["budget_exhausted"]:
        print("\nFile budget reached - run 'worsaga index' again to continue.")
    for warning in result["warnings"]:
        print(f"Warning: {warning}", file=sys.stderr)


def cmd_search_text(args: argparse.Namespace) -> None:
    client = _client(args)
    course_id = None
    course_shortname = None
    if args.course is not None:
        # Resolve locally against the index (no network): digits are a
        # course ID, by the rule the course lookup uses, and anything
        # else matches the stored short-code.
        course_id = numeric_course_id(args.course)
        if course_id is None:
            course_shortname = args.course.strip()

    result = search_text_index(
        client.base_url,
        args.query,
        course_id=course_id,
        course_shortname=course_shortname,
        limit=args.limit,
        # Only an identity this process already verified; asking for one
        # would turn 'search-text' into a networked command.
        principal=known_principal(client),
        include_unenrolled=bool(getattr(args, "include_unenrolled", False)),
    )

    if _emit_data(args, result):
        return

    hits = result["hits"]
    hidden_in = result.get("hits_hidden_courses") or []
    read_as = shown_course_code((result.get("course") or {}).get("shortname", ""))
    if course_shortname and read_as and (
        read_as.casefold() != shown_course_code(course_shortname).casefold()
    ):
        # Only indexed courses are known here, so a code cut short can
        # name another course than the one it is the code of.
        print(
            f"Course: {read_as} (for '{shown_course_code(course_shortname)}')\n"
        )
    if not hits:
        if result["index"]["documents"] == 0:
            print(
                "Nothing indexed for this site yet. "
                "Run 'worsaga index' first."
            )
        elif result["course_indexed"] is False:
            print(
                f"Nothing of course {args.course.strip()} is in the search "
                f"index. 'worsaga index {args.course.strip()}' adds it."
            )
        else:
            print(f"No matches for '{args.query}'.")
        _note_unenrolled(
            result.get("unenrolled_courses"), result.get("hits_hidden"),
            by_id=hidden_in,
        )
        return

    print(f"{len(hits)} match(es) for '{args.query}':\n")
    for hit in hits:
        page_ref = f"p.{hit['page']}" if hit.get("page") else ""
        location = "  ".join(
            part for part in (
                hit.get("course_shortname", ""),
                hit.get("file_name", "") or hit.get("module_name", ""),
                page_ref,
            ) if part
        )
        print(location)
        snippet = " ".join(str(hit.get("snippet", "")).split())
        print(f"  {snippet}\n")
    _note_unenrolled(
        result.get("unenrolled_courses"), result.get("hits_hidden"),
        by_id=hidden_in,
    )


def _note_unenrolled(
    courses: list | None, hidden: int | None, *, by_id: list | None = None,
) -> None:
    """Say that matches or changes from courses the user has left were held back.

    Only when something was: a course that has vanished from a listing
    is worth a sentence, a course that would not have been in it anyway
    is not. *by_id* are the courses that have to be asked for by their id,
    because with them shown the code that was given names several.
    """
    if not courses or not hidden:
        return
    if by_id:
        print(
            f"{hidden} more from a course you are no longer enrolled in under "
            "the same code not shown; use --include-unenrolled --course "
            f"{' or '.join(map(str, by_id))} to see them.",
            file=sys.stderr,
        )
        return
    names = ", ".join(
        str(course.get("course_shortname") or course.get("course_id"))
        for course in courses
    )
    print(
        f"{hidden} more from courses you are no longer enrolled in ({names}) "
        "not shown; add --include-unenrolled to see them.",
        file=sys.stderr,
    )


def cmd_study_pack(args: argparse.Namespace) -> None:
    client = _client(args)
    course_id = _resolve_course_id(client, args.course)
    # --stdout writes nothing to disk, so it resolves no destination at
    # all: resolving one is what reports a refused WORSAGA_DOWNLOADS_DIR,
    # and a run that creates no file has nothing to warn anybody about.
    # Every other run resolves and warns *before* the fetches start, so a
    # pack heading somewhere unwanted can be interrupted before it costs a
    # week's worth of downloads.
    dest_dir: Path | None = None
    if not args.stdout:
        dest_dir = _resolve_output_dir(args)
        _warn_if_inside_repository(args, dest_dir)

    def _on_file(filename: str) -> None:
        if not wants_structured(args) and not args.quiet:
            print(f"  Extracting {filename}...", file=sys.stderr)

    try:
        result = build_study_pack(
            client, course_id, args.week, on_file=_on_file,
        )
    except WeekNotFoundError as exc:
        _fail_week_not_found(args, str(exc), exc.available_sections)

    if args.stdout:
        if _emit_data(args, result):
            return
        print(result["markdown"])
        for warning in result.get("warnings", []):
            print(f"Warning: {warning}", file=sys.stderr)
        return

    path = write_study_pack(
        result["markdown"],
        dest_dir,
        result["suggested_filename"],
    )
    # The markdown itself lives in the written file; keep the emitted
    # payload compact.
    payload = {key: value for key, value in result.items() if key != "markdown"}
    payload["path"] = str(path)

    if _emit_data(args, payload):
        return

    print(f"Study pack written to {path}")
    print(
        f"  {result['section_name'] or '(no section found)'} - "
        f"{len(result['files'])} file(s), "
        f"{sum(f['page_count'] for f in result['files'])} page(s), "
        f"notes: {result['summary_method']}"
    )
    for warning in result.get("warnings", []):
        print(f"Warning: {warning}", file=sys.stderr)


def _print_change_table(changes: list[dict]) -> None:
    print(f"{'Detected':<{DATE_WIDTH}}  {'Kind':<26}  {'Course':<12}  {'Title'}")
    print(f"{'-' * DATE_WIDTH}  {'-' * 26}  {'-' * 12}  {'-' * 30}")
    for change in changes:
        detected = _display_timestamp(change.get("detected_at"))
        print(
            f"{detected:<{DATE_WIDTH}}  "
            f"{truncate_cell(change.get('kind', ''), 26):<26}  "
            f"{truncate_cell(change.get('course_shortname', ''), 12):<12}  "
            f"{change.get('title', '')}"
        )


def _skip_detail(result: dict) -> str:
    """Return why a skipped sync was skipped, in the sync's own words."""
    warnings = result.get("warnings") or []
    return str(warnings[0]) if warnings else "the sync lock was not available"


def _fail_sync(result: dict) -> None:
    """Report a sync that fetched nothing and exit non-zero.

    A sync that could not read a single category is a failed command, not
    a quiet success with an empty change list — an unattended caller has
    no other way to tell the two apart, and the exit code is the one
    signal every scheduler already understands.
    """
    reason = result.get("warnings") or []
    if result.get("write_refused"):
        # The local store was what refused. It is asked before the first
        # request, so as a rule nothing was asked of Moodle at all; a
        # store that only refused once it was opened, after that look,
        # refused a sync that had already fetched. Saying "nothing could
        # be fetched" here would send the user to check a connection and
        # a token that were never tried, and the actual remedy — upgrade,
        # or point at a different store — is in the warning printed
        # immediately below.
        print(
            "Error: the sync could not be saved - nothing was written to "
            "the local cache.",
            file=sys.stderr,
        )
    elif result.get("state_unreadable"):
        # Stopped before the first request: the sync state file that
        # records whether the site turned away an earlier sync could not
        # be used. Nothing was tried, so nothing "could not be fetched";
        # the warning below says what to do.
        print(
            "Error: the sync was not run - unattended syncs are paused.",
            file=sys.stderr,
        )
    else:
        print(
            "Error: the sync failed - nothing could be fetched from "
            f"{result.get('site', 'Moodle')}.",
            file=sys.stderr,
        )
    for warning in reason:
        print(f"  {warning}", file=sys.stderr)
    if result.get("circuit_open"):
        if result.get("failure_class") == "service_disabled":
            # Deliberately does not offer a manual sync as the way out:
            # a manual run against a site with web services switched off
            # cannot succeed either, so telling the user to try one would
            # send them round the same loop.
            print(
                "  This Moodle site has not enabled web-service access, so "
                "unattended syncing has stopped. That is the institution's "
                "decision; syncing stays paused unless the site enables the "
                "service.",
                file=sys.stderr,
            )
        else:
            print(
                "  Moodle rejected the credentials, so unattended syncs are "
                "paused and this run made no request. Fix the credentials, "
                "then run 'worsaga sync' yourself to clear it.",
                file=sys.stderr,
            )
    sys.exit(1)


def cmd_sync(args: argparse.Namespace) -> None:
    client = _client(args)
    unattended = bool(getattr(args, "unattended", False))
    # Resolved here as well as inside run_sync so the notice can be
    # decided before the run starts. Both calls are pure and agree.
    selected = resolve_sync_categories(
        getattr(args, "categories", None), unattended=unattended,
    )
    if not args.quiet and not wants_structured(args):
        print("Syncing metadata (nothing is downloaded)...", file=sys.stderr)
    result = run_sync(
        # Told at the first request for a forum's discussions, not on the
        # way in: a run can end before it reads one - another sync holds
        # the lock, the course or forum list cannot be had, there is no
        # forum - and a notice shown then is recorded as given.
        _SaysSoBeforeForumPosts(client, _before_protected_read(args, client))
        if "forums" in selected else client,
        lookahead_days=args.days, on_progress=_progress_reporter(args),
        unattended=unattended,
        # As given, not as resolved: what was named is collected every time.
        categories=getattr(args, "categories", None),
        store_feedback=True if getattr(args, "store_feedback", False) else None,
    )
    outcome = result.get("outcome", "success")

    if _emit_data(args, result):
        # Structured mode has the outcome in the payload it just printed,
        # but the exit code has to agree with it.
        if outcome == "failed":
            sys.exit(1)
        return

    if outcome == "skipped":
        if result.get("skipped_reason") == SKIPPED_UNAVAILABLE:
            # Not "another sync is running": nothing is, and nothing will
            # be until the directory is fixed. On stderr, because it is
            # the one skip that needs somebody to do something.
            print(f"Sync skipped: {_skip_detail(result)}.", file=sys.stderr)
            return
        print(
            "Sync skipped: another Worsaga sync is already running for this "
            "site. Nothing was fetched twice."
        )
        return
    if outcome == "failed":
        _fail_sync(result)

    print(f"Synced {result['site']}")
    for name, stats in result["categories"].items():
        if not stats.get("selected", True):
            # Deliberately not collected. Said plainly so it never reads
            # as a category that failed: the cached rows for it are
            # untouched, not stale-and-pretending.
            if stats.get("waits_until"):
                print(
                    f"  {name:<10}  (left for later: an unattended sync "
                    f"collects these {_how_often(name)}, next from "
                    f"{_display_timestamp(stats['waits_until'])})"
                )
                continue
            print(f"  {name:<10}  (not selected - use --categories to include it)")
            continue
        if not stats["synced"]:
            print(f"  {name:<10}  (skipped - fetch failed, see warnings)")
            continue
        notes = []
        if stats["baseline"]:
            notes.append("baseline")
        if stats["new"]:
            notes.append(f"{stats['new']} new")
        if stats["updated"]:
            notes.append(f"{stats['updated']} updated")
        if stats["adopted"]:
            notes.append(
                f"{stats['adopted']} adopted (newly visible course, or "
                "back after retention removed it)"
            )
        if stats.get("migrated"):
            notes.append(
                f"{stats['migrated']} re-fingerprinted (storage format "
                "changed, not Moodle)"
            )
        note_text = f"  ({', '.join(notes)})" if notes else ""
        print(f"  {name:<10}  {stats['items']:>4} items{note_text}")

    changes = result["changes"]
    compared = [s["baseline"] for s in result["categories"].values() if s["synced"]]
    if any(compared):
        print("\nBaseline established - changes will be reported from the next sync.")
    if changes:
        print(f"\nChanges detected: {len(changes)}")
        _print_change_table(changes)
    elif not all(compared):
        # Not of a first sync: there is no last one to have changed since.
        print("\nNo changes since the last sync.")
    _print_sync_housekeeping(result)
    for warning in result["warnings"]:
        print(f"Warning: {warning}", file=sys.stderr)


def _how_often(category: str) -> str:
    """How often an unattended sync collects *category*, in words."""
    return f"at most every {UNATTENDED_PERIODS[category] // 3600} hours"


def _print_sync_housekeeping(result: dict) -> None:
    """Say what a sync did to the local copy, apart from the changes.

    Courses found missing from the enrolment, courses back in it, and
    what retention removed. None of it happened on Moodle, so none of it
    is printed as a change.
    """
    enrolment = result.get("enrolment") or {}
    lines = []
    for course in enrolment.get("restored") or []:
        lines.append(
            f"{course.get('course_shortname') or course.get('course_id')} is "
            "back in your enrolments; what was kept of it is shown again."
        )
    # Said on the run that finds the course gone, not on every run after.
    newly = {course.get("course_id") for course in enrolment.get("unenrolled") or []}
    for course in enrolment.get("no_longer_enrolled") or []:
        if course.get("course_id") not in newly:
            continue
        name = course.get("course_shortname") or course.get("course_id")
        if course.get("delete_after"):
            fate = (
                "its local copy will be deleted after "
                f"{_display_timestamp(course['delete_after'])} "
                f"(set {KEEP_UNENROLLED_ENV}=1 to keep it)"
            )
        else:
            fate = "its local copy is kept"
        lines.append(
            f"{name} is no longer among your enrolled courses: hidden from "
            f"'changes' and 'search-text'; {fate}."
        )
    for course in enrolment.get("deleted") or []:
        lines.append(
            f"{course.get('course_shortname') or course.get('course_id')}: "
            "the local copy of this course you left was deleted."
        )
    retention = result.get("retention") or {}
    removed = retention.get("removed") or {}
    counts = [
        (removed.get("changes", 0), "recorded change(s)"),
        (removed.get("disappeared_items", 0), "item(s) gone from Moodle"),
        (removed.get("unenrolled_items", 0)
         + removed.get("unenrolled_changes", 0), "row(s) of courses you left"),
        (removed.get("index_documents", 0), "indexed file(s) of courses you left"),
    ]
    said = [f"{count} {what}" for count, what in counts if count]
    if said:
        lines.append(
            "Retention removed " + ", ".join(said)
            + " older than the configured windows ('worsaga config')."
        )
    if lines:
        print()
        for line in lines:
            print(line)


def _changes_held_back(
    site: str, *, principal: int | None, since_ts: int, category: str | None,
) -> tuple[list[dict], int]:
    """The courses left, and how many recorded changes about them are held back.

    Both from one open of the cache, so the number is of the events about
    exactly the courses named beside it; and counted, every one in the
    window, not worked out as the difference between two reads that each
    stop at 500 events, which could say none were held back when some
    were, or a number below zero.
    """
    with CacheStore(cache_path_for(site)) as cache:
        scope = cache.read_scope(site, principal)
        marks = {} if scope is None else cache.unenrolled_courses(scope)
        if not marks:
            return [], 0
        hidden = cache.count_changes(
            scope, since_ts=since_ts, category=category,
            only=course_matcher(marks),
        )
    left = [
        {"course_id": course_id, "course_shortname": mark["shortname"]}
        for course_id, mark in sorted(marks.items())
    ]
    return left, hidden


def cmd_changes(args: argparse.Namespace) -> None:
    import time as _time

    client = _client(args)
    # Use the exact --since timestamp: "1h" must mean one hour, not a
    # whole day rounded up.
    since_ts = parse_since(args.since, now=int(_time.time()))
    if since_ts is None:
        since_ts = int(_time.time()) - 7 * 86400
    include = bool(getattr(args, "include_unenrolled", False))
    principal = known_principal(client)
    # One more than will be shown, to know whether there are more.
    limit = args.limit or sys.maxsize - 1
    changes = get_recent_changes(
        client.base_url,
        limit=limit + 1,
        since_ts=since_ts,
        category=args.category,
        # Only an identity this process already verified; asking for one
        # would turn 'changes' into a networked command. Offline that is
        # None, and the cache resolves the account from what it holds.
        principal=principal,
        include_unenrolled=include,
    )
    if len(changes) > limit:
        changes = changes[:limit]
        print(
            f"Showing the newest {limit}; older changes in this window were "
            "left out. Add --limit 0 to see all of them, or narrow --since "
            "or --category.",
            file=sys.stderr,
        )
    if _emit_data(args, changes):
        return
    left: list = []
    hidden = 0
    if not include:
        left, hidden = _changes_held_back(
            client.base_url, principal=principal, since_ts=since_ts,
            category=args.category,
        )
    if not changes:
        label = f" in category '{args.category}'" if args.category else ""
        print(
            f"No changes recorded{label} in the requested window "
            f"(--since {args.since}). Run 'worsaga sync' to check for new ones."
        )
        _note_unenrolled(left, hidden)
        return
    _print_change_table(changes)
    _note_unenrolled(left, hidden)


def _same_configuration(first, second) -> bool:
    """Whether two clients were built from the same site, token and user id.

    Compared on the configuration each was built from, which is never
    shown; a client without one is never taken for another.
    """
    mine = getattr(first, "_config", None)
    return mine is not None and mine == getattr(second, "_config", None)


def cmd_watch(args: argparse.Namespace) -> None:
    client = _client(args)
    # Clamp before announcing so the message matches actual behaviour.
    requested = parse_interval(args.interval, default=DEFAULT_WATCH_INTERVAL)
    interval = max(MIN_WATCH_INTERVAL, requested)
    structured = wants_structured(args)
    # A watch loop is unattended by definition, so it takes the narrower
    # default; --categories forums,... opts back in for every cycle.
    selected = resolve_sync_categories(
        getattr(args, "categories", None), unattended=True,
    )
    # Told at the first request for a forum's discussions in any cycle,
    # as a sync is (see cmd_sync), and once for the whole watch.
    say_so = _before_protected_read(args, client)

    def _reading(cycle_client: MoodleClient) -> MoodleClient:
        if "forums" not in selected:
            return cycle_client
        return _SaysSoBeforeForumPosts(cycle_client, say_so)

    if requested < MIN_WATCH_INTERVAL and not structured and not args.quiet:
        # A below-floor request is honoured but clamped; say so rather than
        # silently running at a different interval than was asked for.
        print(
            f"Warning: interval {args.interval} is below the minimum for "
            f"watch; using {MIN_WATCH_INTERVAL}s.",
            file=sys.stderr,
        )

    if not structured and not args.quiet:
        slower = "".join(
            f", {name} {_how_often(name)}"
            for name, period in unattended_periods(
                getattr(args, "categories", None),
            ).items() if period > interval
        )
        print(
            f"Watching {client.base_url} every {interval}s{slower} "
            "(Ctrl+C to stop)...",
            file=sys.stderr,
        )

    site = client.base_url
    # A token given on the command line or in the environment is fixed
    # for the life of this process: nothing the user corrects can reach
    # it. A credentials file is read again each time. Decided exactly as
    # the configuration decides where the token comes from: an empty
    # --token (an unset shell variable in a wrapper) is no token, and the
    # file is where it comes from then.
    token_is_fixed = bool(args.token or os.environ.get("WORSAGA_TOKEN"))
    # Whether a cycle of this watch has worked with the token it holds.
    token_has_worked = False
    in_use = client

    def _reload_client(previous: dict | None) -> MoodleClient:
        """Return the client for the configuration as it is now.

        Called before every cycle after the first. The way out of a
        rejected token is to fix the credentials and sync by hand; a
        watch left running must then use the corrected ones, not wake up
        and present the token Moodle rejected. It need not have seen the
        rejection to be holding that token: the scheduled job can be
        refused and the file fixed while it sleeps. *previous* is the
        cycle that put the credentials in question, or None.
        """
        nonlocal in_use
        if previous is None and token_is_fixed:
            # Nothing has put it in question, and nothing the user
            # corrects can reach it.
            return in_use
        outlived = previous is not None and (
            previous.get("failure_class") == "auth"
        ) and (
            # This watch presented the token and Moodle said no.
            not previous.get("circuit_open")
            # Or another process was told no after the token had worked
            # here. Whichever token that was, this one is from before the
            # rejection, and it is the same one far more often than not.
            # A circuit already open when the watch started is different:
            # the token may have been corrected since, so it gets its try.
            or token_has_worked
        )
        if token_is_fixed and outlived:
            raise ValueError(
                "Moodle rejected the credentials for this site while this "
                "watch was running, and the token it was started with "
                "(--token, --token-stdin or WORSAGA_TOKEN) cannot be "
                "corrected while it runs. Stop this watch and start it "
                "again with working credentials (no request was made)"
            )
        fresh = _client(args)
        if fresh.base_url != site:
            raise ValueError(
                f"the configured site changed from {site} to "
                f"{fresh.base_url} while this watch was running. Stop it "
                "and start a new one (no request was made)"
            )
        if _same_configuration(fresh, in_use):
            # Reading the credentials again cost nothing; a new client
            # would ask Moodle who it is all over again.
            return in_use
        in_use = fresh
        return fresh

    def _on_cycle_start(cycle: int) -> None:
        # A full-account sync can take minutes; announce the cycle so
        # watch never looks hung before its first output. Nothing is
        # fetched to decorate the line. This runs before the sync has
        # consulted the credential circuit or the sync lock, so a request
        # made here is one the cycle may be about to refuse to make: a
        # course count on this line used to cost a watch with a rejected
        # token one authentication failure per cycle, which is the thing
        # the circuit exists to stop. The count is on the first progress
        # line instead, from the list the sync fetches anyway.
        if structured or args.quiet:
            return
        print("Sync cycle started...", file=sys.stderr, flush=True)

    def _on_cycle(result: dict) -> None:
        nonlocal token_has_worked
        if result.get("outcome") in ("success", "partial"):
            token_has_worked = True
        if structured:
            # A clean stream contract: NDJSON (one compact object per
            # line) for JSON, explicit document separators for YAML. Made
            # fit to leave as a structure and printed as rendered, as
            # every other structured answer is (_emit_data): a cycle's
            # titles and a failed cycle's error are the site's text.
            clean = redact_payload(result, redact_keys=True)
            if getattr(args, "yaml", False):
                # Render before emitting the separator so a missing
                # PyYAML fails cleanly instead of leaving a stray "---".
                rendered = "---\n" + render_structured(clean, yaml_mode=True)
            else:
                rendered = json.dumps(clean, default=str)
            as_rendered = getattr(sys.stdout, "structured_output", None)
            with as_rendered() if callable(as_rendered) else contextlib.nullcontext():
                print(rendered, flush=True)
            # The stream has begun: a failure after this is not a line of it.
            args.answered = True
            return
        stamp = _display_timestamp(result.get("synced_at"))

        def _backoff_note() -> None:
            # One line, on stderr, only when the loop is actually slowing
            # down: a watcher that has been failing for an hour should say
            # so rather than looking like it is still polling normally.
            if not result.get("backoff") or args.quiet:
                return
            print(
                f"  Backing off: next cycle in {result['next_cycle_in']}s "
                f"({result.get('consecutive_failures', 0)} consecutive "
                "failures).",
                file=sys.stderr,
            )

        if not result.get("ok"):
            detail = result.get("error") or "; ".join(
                str(w) for w in result.get("warnings", [])
            ) or "nothing could be fetched"
            print(f"[{stamp}] sync failed: {detail}", file=sys.stderr)
            _backoff_note()
            return
        if result.get("outcome") == "skipped":
            if result.get("skipped_reason") == SKIPPED_UNAVAILABLE:
                # Said in full every cycle, quiet or not: it is the same
                # broken directory, or the same lock nobody can delete,
                # each time, and it stays that way until somebody reads
                # this.
                print(
                    f"[{stamp}] cycle {result['cycle']}: skipped (the sync "
                    "lock could not be taken)"
                )
                print(f"Warning: {_skip_detail(result)}.", file=sys.stderr)
                return
            print(
                f"[{stamp}] cycle {result['cycle']}: skipped (another sync "
                "is already running)"
            )
            return
        changes = result.get("changes", [])
        print(f"[{stamp}] cycle {result['cycle']}: {len(changes)} change(s)")
        if changes:
            _print_change_table(changes)
        notification = result.get("notification")
        if notification and not notification.get("sent") and not args.quiet:
            print(
                f"  (notification not sent: {notification.get('error', '')})",
                file=sys.stderr,
            )
        for warning in result.get("warnings", []):
            print(f"Warning: {warning}", file=sys.stderr)
        _backoff_note()

    try:
        summary = run_watch(
            _reading(client),
            interval_seconds=interval,
            max_cycles=args.cycles,
            notify=not args.no_notify,
            notify_details=getattr(args, "notify_details", False),
            lookahead_days=args.days,
            # As given, not as resolved: see cmd_sync.
            categories=getattr(args, "categories", None),
            store_feedback=(
                True if getattr(args, "store_feedback", False) else None
            ),
            on_cycle=_on_cycle,
            on_cycle_start=_on_cycle_start,
            on_progress=_progress_reporter(args),
            reload_client=None if _demo_mode(args) else (
                lambda previous: _reading(_reload_client(previous))
            ),
        )
    except KeyboardInterrupt:
        if not structured and not args.quiet:
            print("\nWatch stopped.", file=sys.stderr)
        return

    skipped = summary.get("skipped", 0)
    skipped_note = f", {skipped} skipped" if skipped else ""
    if not structured and not args.quiet:
        print(
            f"Watch finished: {summary['cycles']} cycle(s), "
            f"{summary['changes_total']} change(s), "
            f"{summary['failures']} failed cycle(s){skipped_note}.",
            file=sys.stderr,
        )
    if watch_failed(summary):
        # A watch that ran to its limit without one working cycle is a
        # failed command, for the same reason a sync that fetched nothing
        # is: the exit code is the only verdict a script or a scheduler
        # reads. Structured mode has already said so, cycle by cycle, in
        # the stream it printed; the line below is for people, and like
        # every other error it is not something --quiet hides.
        if not structured:
            print(
                "Error: no sync cycle succeeded "
                f"({summary['failures']} failed{skipped_note}).",
                file=sys.stderr,
            )
        sys.exit(1)


def _command_text(command) -> str:
    """Render a recorded or planned command for display, quoting intact.

    A record is read from disk and may hold anything; whatever is not a
    list of strings is shown for what it is rather than raising.
    """
    if (
        isinstance(command, list) and command
        and all(isinstance(p, str) for p in command)
    ):
        return render_command(command)
    return "(not recorded)" if not command else str(command)


def _print_shell_note() -> None:
    """Say which shell the commands printed next are written for."""
    print(f"  (commands are written for {preview_shell()})")


def cmd_autosync(args: argparse.Namespace) -> None:
    if args.force_local and args.action != "remove":
        raise ValueError("--force-local only applies to the 'remove' action")
    if args.action != "status" and _demo_mode(args):
        # The scheduled job is the real account's: it runs a real sync
        # with the real credentials long after this command is over, and
        # binding its record reads them. A demo uses no account, so it
        # neither registers nor removes one, and a dry run would read the
        # real configuration to preview it. Status only reads.
        raise ValueError(
            f"auto-sync {args.action} changes the real scheduled sync of "
            "the real Moodle account, and demo mode uses no account, so "
            "nothing was read or changed. Run it without --demo (and with "
            "WORSAGA_DEMO unset)."
        )
    if args.action == "status":
        result = autosync_status(demo=_demo_mode(args))
        if _emit_data(args, result):
            return
        labels = {"installed": "installed", "absent": "not installed",
                  "unknown": "state unknown"}
        state = labels.get(
            result.get("state", ""),
            "installed" if result["installed"] else "not installed",
        )
        if result.get("needs_reinstall"):
            # Registered is not the same as current: the headline must
            # not read as healthy for an entry that runs something else.
            state += ", needs reinstall"
        print(f"Auto-sync: {state} ({result.get('method', '?')})")
        record = result.get("record")
        if record:
            # Only an interval an install could have registered; anything
            # else in the file is somebody's edit, not the schedule.
            interval = record.get("interval_minutes")
            if (
                isinstance(interval, bool) or not isinstance(interval, int)
                or not MIN_INTERVAL_MINUTES <= interval <= MAX_INTERVAL_MINUTES
            ):
                interval = "?"
            print(f"  interval: {interval} min")
            # The delay as status read and compared it, not the raw
            # field: a corrupt one would be printed here, right above a
            # warning saying the entry has none.
            if result.get("jitter_seconds"):
                print(
                    f"  jitter:   up to {result['jitter_seconds']} s random "
                    "delay before each run"
                )
            _print_shell_note()
            print(f"  command:  {_command_text(record.get('command'))}")
            if result.get("expected_command"):
                print(
                    "  current:  "
                    f"{_command_text(result['expected_command'])}"
                )
        if result.get("last_sync_at"):
            print(
                "  last sync (manual or scheduled): "
                f"{_display_timestamp(result['last_sync_at'])}"
            )
            if result.get("files_synced_at"):
                # Not collected by every run, so that line is not about them.
                print(
                    "  files last collected: "
                    f"{_display_timestamp(result['files_synced_at'])}"
                )
        sync_state = result.get("sync_state") or {}
        if sync_state.get("last_outcome"):
            print(f"  last outcome: {sync_state['last_outcome']}")
        if (
            sync_state.get("last_outcome") == "skipped"
            and sync_state.get("skipped_reason") == SKIPPED_UNAVAILABLE
        ):
            # A scheduled run has nobody to tell when it is skipped, so
            # this is where a person finds out why nothing is arriving.
            # The record keeps the reason and not which of its two
            # causes it was, so both are named.
            print(
                "  The last unattended sync was skipped because it could "
                "not take its lock beside the local cache: either no lock "
                "file can be created in that directory, or a lock left "
                "there by a sync that is no longer running cannot be "
                "deleted. Unattended syncs stay skipped until that is put "
                "right ('worsaga config' shows where the cache is). A "
                "'worsaga sync' you start yourself does not wait for the "
                "lock, but it needs the same directory to write the cache.\n"
                "  This reason is here because the sync state could be "
                "written. When it cannot be, a skipped run leaves no "
                "record and this command keeps showing the outcome before "
                "it. The run printed its reason to its error output, which "
                "some schedulers keep in a log and others discard.",
                file=sys.stderr,
            )
        streak = int(sync_state.get("consecutive_failures") or 0)
        if streak:
            klass = sync_state.get("failure_class") or "other"
            # While the circuit is open the class is the one that opened
            # it, and the count is every failed sync since the last one
            # that worked, whatever each failed for. Shown bare, a
            # rejected token and a night without a network read as two
            # rejections.
            if sync_state.get("circuit_open"):
                klass = f"circuit opened by {klass}"
            print(f"  consecutive failures: {streak} ({klass})")
        if sync_state.get("circuit_open"):
            if sync_state.get("failure_class") == "service_disabled":
                print(
                    "  Scheduled syncs are paused: this Moodle site has not "
                    "enabled web-service access. That is the institution's "
                    "decision, and Worsaga cannot be used with it.",
                    file=sys.stderr,
                )
            else:
                print(
                    "  Scheduled syncs are paused because Moodle rejected "
                    "the credentials. Fix the credentials, then run "
                    "'worsaga sync' yourself to resume them.",
                    file=sys.stderr,
                )
        if result.get("reinstall_reasons"):
            for reason in result["reinstall_reasons"]:
                print(f"Warning: {reason}.", file=sys.stderr)
            # With the interval the entry has now. The bare command
            # registers the default, and would quietly turn a twelve-hour
            # schedule into a thirty-minute one.
            replace = " ".join(
                result.get("reinstall_command")
                or ["worsaga", "auto-sync", "install"]
            )
            print(
                f"  Run '{replace}' to replace the entry (add --dry-run to "
                "see what it would register first).",
                file=sys.stderr,
            )
        if result.get("error"):
            print(f"Warning: {result['error']}", file=sys.stderr)
        if result.get("record_error"):
            print(f"Warning: {result['record_error']}", file=sys.stderr)
        return

    if args.action == "install":
        seconds = parse_interval(
            args.interval, default=DEFAULT_INTERVAL_MINUTES * 60,
        )
        if (
            seconds < MIN_INTERVAL_MINUTES * 60
            and not wants_structured(args)
            and not args.quiet
        ):
            # Honoured but clamped up to the politeness floor; say so
            # instead of silently scheduling a slower sync than requested.
            print(
                f"Warning: interval {args.interval} is below the minimum "
                f"for auto-sync; using {MIN_INTERVAL_MINUTES} min.",
                file=sys.stderr,
            )
        result = install_autosync(
            max(1, seconds // 60), dry_run=args.dry_run,
        )
    else:
        result = remove_autosync(
            dry_run=args.dry_run, force_local=args.force_local,
        )

    # An error with no text in it is still an error: the scheduler can
    # fail without a word, and that used to be reported as success.
    failed = "error" in result
    if _emit_data(args, result):
        if failed:
            sys.exit(1)
        return

    label = "install" if args.action == "install" else "remove"
    if failed:
        reason = result["error"] or "the scheduler gave no reason"
        print(f"Error: auto-sync {label} failed: {reason}", file=sys.stderr)
        if result.get("record_error"):
            print(f"Warning: {result['record_error']}", file=sys.stderr)
        if result.get("record_cleanup_error"):
            print(
                f"Warning: {result['record_cleanup_error']}", file=sys.stderr,
            )
        sys.exit(1)

    suffix = " (dry run - nothing was changed)" if result["dry_run"] else ""
    if args.action == "install":
        jitter = result.get("jitter_seconds") or 0
        jitter_note = (
            f" plus a random delay of up to {jitter} s" if jitter else ""
        )
        print(
            f"Auto-sync {label}: {result['method']}, "
            f"every {result['interval_minutes']} min{jitter_note}{suffix}"
        )
        # What the scheduler will run, on every platform. Where the
        # entry is a file, the command is otherwise only inside it.
        _print_shell_note()
        print(f"  runs:   {_command_text(result.get('command'))}")
    else:
        print(f"Auto-sync {label}: {result['method']}{suffix}")
        if any("run" in action for action in result.get("actions", [])):
            _print_shell_note()
    for action in result.get("actions", []):
        if "run" in action:
            print(f"  run:    {render_command(action['run'])}")
        elif "write" in action:
            print(f"  write:  {action['write']}")
        elif "delete" in action:
            print(f"  delete: {action['delete']}")
    if result.get("warning"):
        print(f"Warning: {result['warning']}", file=sys.stderr)
    if result.get("record_error"):
        print(f"Warning: {result['record_error']}", file=sys.stderr)
    if result.get("record_cleanup_error"):
        print(f"Warning: {result['record_cleanup_error']}", file=sys.stderr)
    if not result["dry_run"]:
        done = "installed" if args.action == "install" else "removed"
        if args.action == "install" and result.get("verified"):
            done += " and verified with the scheduler"
        if result.get("scheduler_untouched"):
            print("Local auto-sync files removed; scheduler unchanged.")
        else:
            print(f"Auto-sync {done}.")


def _format_bytes(count: int) -> str:
    """Return a byte count the way a person reads one."""
    size = float(count)
    for unit in ("B", "kB", "MB", "GB"):
        if size < 1000 or unit == "GB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return f"{count} B"  # pragma: no cover - the loop always returns


def _print_locations(locations: list[dict]) -> None:
    """Print every place Worsaga stores something, one block per place.

    Shared by ``config`` and ``doctor``. Each block says where the thing
    is, whether it is there and how big, what moves it, and what removes
    it; a location made of several files lists them.
    """
    print("Stored on this machine:")
    for location in locations:
        print(f"  {location['label']}: {location['path']}")
        if not location["exists"]:
            size = "not there yet"
        elif location.get("measured") is False:
            size = "not measured"
        elif "file_count" in location:
            size = (
                f"{location['file_count']} file(s), "
                f"{_format_bytes(location['size_bytes'])}"
            )
        else:
            size = _format_bytes(location["size_bytes"])
        override = (
            f"override: {location['env']}" if location.get("env")
            else "no override"
        )
        print(f"      {size}; {override}; removed by: {location['remove_with']}")
        print(f"      holds: {location['holds']}")
        if location.get("others_can_read"):
            print(
                "      warning: other accounts on this computer are allowed "
                "to read it"
                + (
                    ". Running 'worsaga setup' again writes it afresh, for "
                    "you only"
                    if location["name"] == "config" else ""
                )
            )
        if location.get("note"):
            print(f"      note: {location['note']}")
        if location.get("error"):
            print(f"      problem: {location['error']}")
        files = location.get("files") or []
        # A location that is one file has already said everything; one
        # made of several names each, present or not.
        if len(files) > 1 or location["name"] == "state":
            for item in files:
                state = (
                    _format_bytes(item["size_bytes"]) if item["exists"]
                    else "not there"
                )
                print(
                    f"      - {Path(item['path']).name}: {state} "
                    f"({item['what']})"
                )


#: What a failed check says instead of the whole list. The reason for the
#: failure is the thing to read first, so the human output stays that
#: short and says where the list is; ``--json`` carries it in full.
_LOCATIONS_HINT = (
    "\nRun 'worsaga config' to see which config file and stores are in use."
)


def _retention_settings() -> dict:
    """Return the retention settings in effect, with the variable for each."""
    return {
        **resolve_retention(),
        "variables": {
            "changes_days": RETAIN_CHANGES_ENV,
            "disappeared_days": RETAIN_DISAPPEARED_ENV,
            "keep_unenrolled": KEEP_UNENROLLED_ENV,
        },
    }


def _print_retention(settings: dict) -> None:
    """Print how long the sync cache and the index keep what they keep.

    Shared by ``config`` and ``doctor``. Each line says the window, where
    it came from, and the variable that changes it.
    """
    sources = settings["sources"]
    names = settings["variables"]

    def _window(key: str, what: str) -> str:
        days = settings[key]
        if days is None:
            held = "not usable (see below)"
        elif days == 0:
            held = "kept for ever"
        else:
            held = f"{days} days"
        return (
            f"  {what:<20} {held} ({sources[key]}; {names[key]}, "
            "0 keeps them for ever)"
        )

    print("Retention (applied at the end of each sync that synced something):")
    print(_window("changes_days", "recorded changes:"))
    print(_window("disappeared_days", "disappeared items:"))
    if settings["keep_unenrolled"]:
        left = "hidden, and kept"
    elif not settings["disappeared_days"]:
        left = "hidden, and kept while disappeared items are"
    else:
        left = (
            "hidden at once, deleted after the disappeared-item window"
        )
    print(
        f"  {'courses you left:':<20} {left} ({sources['keep_unenrolled']}; "
        f"{names['keep_unenrolled']}=1 keeps them)"
    )
    for problem in settings["problems"]:
        print(f"  problem: {problem}; nothing is pruned until it is fixed")


def _print_token_report(report: dict) -> None:
    """Say where the token comes from — never what it is — and what to do."""
    print(f"Token: {report['where']}.")
    for note in report["notes"]:
        print(f"  note: {note}")


#: What demo-mode ``config`` and ``doctor`` say in place of the listing
#: of stores: the listing reads the config file to say what it holds.
_DEMO_LOCATIONS_NOTE = (
    "Demo mode reads nothing of your own configuration, so where Worsaga "
    "keeps things on this machine is not listed here: run 'worsaga config' "
    "without --demo for that."
)

#: What demo-mode ``config`` says about the token: it uses none, and
#: neither the config file nor the credential store is asked about one.
_DEMO_TOKEN_REPORT = {
    "in_use": "none",
    "where": "not used: demo mode needs no token, and reads none of yours",
    "notes": [],
}


def cmd_doctor(args: argparse.Namespace) -> None:
    retention = _retention_settings()
    if _demo_mode(args):
        # Before anything is looked at: demo mode reads neither the real
        # config file nor the credential store.
        info = DemoMoodleClient().site_info()
        if _emit_data(args, {
                "ok": True,
                "demo": True,
                "userid": info["userid"],
                "username": info["username"],
                "sitename": info["sitename"],
                "locations": [],
                "locations_note": _DEMO_LOCATIONS_NOTE,
                "retention": retention,
            }):
            return
        print("OK (demo mode - fake data, no network)")
        print(f"  User:   {info['username']} (id: {info['userid']})")
        print(f"  Site:   {info['sitename']}")
        print()
        print(_DEMO_LOCATIONS_NOTE)
        print()
        _print_retention(retention)
        return
    # Where things are is part of every answer this command gives, the
    # failures included: "which config file was that?" is the first
    # question a failed check raises.
    locations = storage_locations(
        creds_path=getattr(args, "creds_path", None),
    )

    # Where the token is kept, looked at in the store itself: a missing
    # entry, or a token kept in two places, is exactly what this command
    # is for finding. Never the token itself.
    token_report = describe_token(
        token=args.token, creds_path=getattr(args, "creds_path", None),
        look=True,
    )

    # Resolve config — report missing credentials as a diagnostic, not a crash.
    try:
        cfg = MoodleConfig.load(
            url=args.url,
            token=args.token,
            userid=args.userid,
            creds_path=getattr(args, "creds_path", None),
        )
    except (ValueError, OSError) as e:
        # A credentials file that cannot be read is a finding like any
        # other, and the answer stays the structured one.
        if wants_structured(args):
            _emit_data(args, {
                "ok": False, "error": str(e), "token": token_report,
                "locations": locations,
            })
        else:
            print(f"FAIL: {e}")
            _print_token_report(token_report)
            print(_LOCATIONS_HINT)
        sys.exit(1)

    try:
        info = test_connection(cfg)
    except Exception as e:
        if wants_structured(args):
            _emit_data(args, {
                "ok": False, "error": str(e), "token": token_report,
                "locations": locations,
            })
        else:
            print(f"FAIL: {e}")
            # Where the token is kept is often the explanation — a stale
            # one in the credential store beside a working one in the file
            # — except for a site that offers no web services, where a
            # mention of the token sends people to reissue one that was
            # never the problem. 'worsaga config' still says where it is.
            if not is_service_disabled_error(e):
                _print_token_report(token_report)
            print(_LOCATIONS_HINT)
        sys.exit(1)

    userid = info.get("userid", 0)
    sitename = info.get("sitename", "")
    username = info.get("username", "")

    if _emit_data(args, {
            "ok": True,
            "userid": userid,
            "username": username,
            "sitename": sitename,
            "token": token_report,
            "locations": locations,
            "retention": retention,
        }):
        return

    print("OK")
    if username:
        print(f"  User:   {username} (id: {userid})")
    elif userid:
        print(f"  User ID: {userid}")
    if sitename:
        print(f"  Site:   {sitename}")
    print()
    _print_token_report(token_report)
    print()
    _print_locations(locations)
    print()
    _print_retention(retention)


def _config_in_demo_mode(args: argparse.Namespace, os_name: str) -> None:
    """What ``config`` says in demo mode: the places a demo uses, only.

    Its own cache and index, beside the real ones, and the downloads
    directory a demo download is saved in. Nothing of the real
    configuration: the config file is not looked for, so whether there is
    one is not said, and the real config folder, cache, index and state
    directory, none of which a demo touches, are not named.
    """
    downloads_dir = default_downloads_dir()
    cache_path = demo_cache_path()
    index_path = demo_index_path()
    retention = _retention_settings()
    if _emit_data(args, {
            "demo": True,
            "downloads_dir": str(downloads_dir),
            "cache_path": str(cache_path),
            "index_path": str(index_path),
            "os": os_name,
            "token": dict(_DEMO_TOKEN_REPORT),
            "locations": [],
            "locations_note": _DEMO_LOCATIONS_NOTE,
            "retention": retention,
        }):
        return
    print("Demo mode: the demo's own stores, and where its downloads go.")
    print(f"Downloads:   {downloads_dir}")
    print(f"Cache:       {cache_path}")
    print(f"Index:       {index_path}")
    print(f"OS:          {os_name}")
    print()
    _print_token_report(_DEMO_TOKEN_REPORT)
    print()
    print(_DEMO_LOCATIONS_NOTE)
    print()
    _print_retention(retention)


def cmd_config(args: argparse.Namespace) -> None:
    import platform as _platform

    os_name = _platform.system().lower()  # "linux", "windows", "darwin"
    if _demo_mode(args):
        # Before anything is looked at: demo mode reads neither the real
        # config file nor the credential store, and names none of the
        # real configuration's places.
        _config_in_demo_mode(args, os_name)
        return
    creds_path = getattr(args, "creds_path", None)
    # Before any location is resolved: an override that is refused is
    # quoted back in a warning, and one holding a stored token would be
    # printed as written if the token were not yet known.
    remember_stored_tokens(creds_path)
    unknown = None
    try:
        found = _find_config_file(creds_path)
    except OSError as exc:
        # Neither found nor not found. The file's own entry in the
        # locations and the token line say so too.
        found, unknown = None, str(exc)
    if found is not None:
        # Display only - the file was located exactly as it always is.
        # A relative --creds-path or WORSAGA_CREDS_PATH still works,
        # because one process reads it, but printing it back unresolved
        # would name a different file to anyone reading the output from
        # somewhere else. This command exists to say where things are.
        try:
            found = found.resolve()
        except OSError:
            pass

    # Every store Worsaga writes, resolved as this machine and this
    # environment actually resolve it. A default location nobody can find
    # is a location nobody can clear out, and each of these can be moved
    # by an environment variable, so printing the *resolved* path is the
    # only answer that is true for the person asking.
    downloads_dir = default_downloads_dir()
    cache_path = default_cache_path()
    index_path = default_index_path()
    state_dir = default_state_dir()
    # The same places again, with what the one-line answers above leave
    # out: whether anything is there, how big it is, what moves it, the
    # files that sit beside it, and the ones no variable above names (the
    # demo-mode stores, the auto-sync record).
    locations = storage_locations(creds_path=creds_path)
    # Where the token is kept, as the configuration says it is. Reads no
    # secret: 'worsaga doctor' asks the store itself.
    token_report = describe_token(
        token=getattr(args, "token", None), creds_path=creds_path,
    )
    retention = _retention_settings()

    if _emit_data(args, {
            "config_path": str(found) if found else str(DEFAULT_CONFIG_PATH),
            "config_dir": str(_PLATFORM_CONFIG_DIR),
            "downloads_dir": str(downloads_dir),
            "cache_path": str(cache_path),
            "index_path": str(index_path),
            "state_dir": str(state_dir),
            "found": None if unknown else found is not None,
            "os": os_name,
            "token": token_report,
            "locations": locations,
            "retention": retention,
        }):
        return

    if found:
        print(f"Config file: {found}")
    elif unknown:
        print(f"Config file: could not be looked at ({unknown}).")
    else:
        print("No config file found.")
        print(f"Default path: {DEFAULT_CONFIG_PATH}")
    print(f"Config dir:  {_PLATFORM_CONFIG_DIR}")
    print(f"Downloads:   {downloads_dir}")
    print(f"Cache:       {cache_path}")
    print(f"Index:       {index_path}")
    print(f"State dir:   {state_dir}")
    print(f"OS:          {os_name}")
    print()
    _print_token_report(token_report)
    print()
    _print_locations(locations)
    print()
    _print_retention(retention)
    print(
        "\n'worsaga purge' lists what can be deleted; 'worsaga logout' "
        "removes the stored token."
    )


#: What each purge selection is called on the command line, in the order
#: the listing shows them.
_PURGE_FLAGS = tuple(f"--{name}" for name in (*ALL_SELECTIONS, CONFIG_SELECTION))


def _purge_owner(group: dict) -> str:
    """Name whose rows a line of a store's contents is about."""
    if group["kind"] == "quarantined":
        return "older data no account can read (quarantined)"
    who = f"{group['site']}, user id {group['user_id']}"
    if group.get("demo"):
        return f"demo data ({who})"
    if group.get("current"):
        return f"this account ({who})"
    return f"another account ({who})"


def _counted(number: int, unit: str) -> str:
    """Return ``3 rows`` / ``1 row`` for a plural *unit*."""
    return f"{number} {unit if number != 1 else unit[:-1]}"


def _purge_fate(group: dict, *, done: bool) -> str:
    """Say what happens to one owner's rows in a store, and why not if not.

    After a run, what actually became of this owner's rows: a failure
    part-way through a store leaves the owners already removed removed,
    and says so, rather than reporting the whole store's outcome for each.
    """
    if group["selected"]:
        if not done:
            return "would be removed"
        return "removed" if group.get("result") == "removed" else "NOT removed"
    if group.get("kept_by_demo_mode"):
        # No flag changes this: demo mode removes demo data only, from a
        # file that holds nothing else.
        return (
            "kept (the file holds more than demo data)" if group.get("demo")
            else "kept (not demo data)"
        )
    if group["kind"] == "quarantined":
        return "kept (add --quarantined to remove it)"
    return "kept (--all-accounts removes every account's rows)"


def _purge_action_line(
    action: dict, *, done: bool, with_error: bool = True,
) -> str:
    """Render one purge action: what would happen, or what did.

    *with_error* is off where the reason is about to be printed once for
    the whole item, so it is not said twice.
    """
    result = action.get("result")
    failed = (
        f" - FAILED: {action['error']}"
        if with_error and action.get("error") else ""
    )
    if "delete" in action:
        size = (
            f" ({_format_bytes(action['bytes'])})" if "bytes" in action else ""
        )
        if not done:
            return f"would delete: {action['delete']}{size}"
        if result == "not attempted":
            return f"not attempted: {action['delete']}"
        verb = "deleted" if result == "deleted" else "not deleted"
        return f"{verb}: {action['delete']}{failed}"
    if "vacuum" in action:
        if not done:
            return (
                "the rest of the file stays, and is rebuilt afterwards "
                "(VACUUM: best-effort space reclamation, not secure erasure)"
            )
        if result == "done":
            return (
                "rebuilt the file (VACUUM: best-effort space reclamation, "
                "not secure erasure)"
            )
        return (
            "could not rebuild the file to give the space back "
            f"({action.get('error', 'unknown error')}); the rows are gone"
        )
    if "delete_tree" in action:
        if not done:
            return (
                f"would delete everything in it: {action['files']} file(s), "
                f"{_format_bytes(action['bytes'])}"
            )
        return f"deleted {action.get('files_deleted', 0)} file(s)"
    if "remove_token" in action:
        if not done:
            return (
                f"would remove the stored token from {action['remove_token']} "
                "(the site address stays)"
            )
        if result == "removed":
            return (
                f"removed the stored token from {action['remove_token']} "
                "(the site address was kept)"
            )
        if result == "not attempted":
            return f"not attempted: the stored token in {action['remove_token']}"
        return f"not removed: the stored token in {action['remove_token']}{failed}"
    if "remove_key" in action:
        if not done:
            return f"would remove the feedback key from {action['remove_key']}"
        if result == "removed":
            return f"removed the feedback key from {action['remove_key']}"
        if result == "not attempted":
            return f"not attempted: the feedback key in {action['remove_key']}"
        return f"not removed: the feedback key in {action['remove_key']}{failed}"
    if "remove_dir" in action:
        if not done:
            return (
                f"would remove the directory itself, left empty: "
                f"{action['remove_dir']}"
            )
        if result == "deleted":
            return f"removed the directory itself: {action['remove_dir']}"
        if result == "kept":
            return f"kept the directory {action['remove_dir']}: {action['note']}"
        if result == "not attempted":
            return f"not attempted: the directory {action['remove_dir']}"
        return f"not removed: the directory {action['remove_dir']}{failed}"
    return json.dumps(action, default=str)  # pragma: no cover - unknown verb


def _print_purge(result: dict) -> None:
    """Print a purge preview or result, grouped by the flag that selects it.

    A preview ends by saying to run the same command again with ``--yes``
    added, and never with a command to copy. One rebuilt from the
    arguments cannot carry what decided the preview without being an
    argument — a variable set for that one command, the account worked
    out from what the stores hold — and a copy of it would act on
    whatever those are wherever it is run.
    """
    done = not result["dry_run"]
    if done:
        print("Purged." if result["ok"] else "Purge finished with problems.")
    elif result["selected"]:
        print("Dry run - nothing has been deleted. This is what would be:")
    else:
        print(
            "What 'worsaga purge' can delete, by flag. Nothing is deleted "
            "without --yes."
        )
    account = result.get("account")
    if result.get("demo_mode"):
        print("Demo mode: only demo's own cache and index are in reach.")
    elif result.get("account_error"):
        print(f"Current account: not known: {result['account_error']}.")
    elif account is None:
        print("Current account: none (no Moodle site is configured).")
    else:
        user = (
            f"user id {account['user_id']}" if account.get("user_id")
            else "user id not configured"
        )
        if account.get("inferred"):
            user += (
                " (not configured: the one account the stores hold for "
                "this site)"
            )
        site = account.get("site") or (
            "site address not shown (it holds the token, or a token that "
            "could not be read may be in it)"
        )
        print(f"Current account: {site}, {user}.")

    for flag in _PURGE_FLAGS:
        targets = [t for t in result["targets"] if t["flag"] == flag]
        if not targets:
            continue
        print(f"\n{flag}")
        for target in targets:
            if target["status"] == "skipped":
                print(f"  {target['label']}: {target.get('note', 'skipped')}")
                continue
            if not target["exists"]:
                size = "not there"
            elif target.get("measured") is False:
                size = "not measured"
            elif "file_count" in target:
                size = (
                    f"{target['file_count']} file(s), "
                    f"{_format_bytes(target['size_bytes'])}"
                )
                if target.get("partial_downloads"):
                    size += (
                        f", {target['partial_downloads']} of them unfinished "
                        "downloads"
                    )
            else:
                size = _format_bytes(target["size_bytes"])
            print(f"  {target['label']}: {target['path']} ({size})")
            for group in target.get("contents") or []:
                count = _counted(group["rows"], target["unit"])
                if "pages" in group:
                    count += f", {_counted(group['pages'], 'pages')}"
                fate = _purge_fate(group, done=done)
                print(f"      {_purge_owner(group)}: {count} - {fate}")
            if target.get("warning"):
                print(f"      warning: {target['warning']}")
            for action in target.get("actions") or []:
                # The lines above already say whose rows go.
                if "delete_rows" in action:
                    continue
                line = _purge_action_line(
                    action, done=done, with_error=target["kind"] != "store",
                )
                print(f"      {line}")
            status = target["status"]
            if status == "absent" and not target.get("actions"):
                print("      nothing there")
            elif status in ("refused", "busy", "failed"):
                verdict = "NOT REMOVED" if done else "would NOT be removed"
                print(f"      {verdict}: {target.get('error', status)}")
            elif status in ("nothing", "skipped"):
                print(f"      nothing to remove: {target.get('note', status)}")
            elif target.get("note"):
                print(f"      note: {target['note']}")
            if status == "planned":
                for source in target.get("remaining") or []:
                    print(
                        "      cannot be removed from here: "
                        f"{source['detail']}"
                    )

    print()
    for note in result.get("notes") or []:
        print(note)
    for warning in result.get("warnings") or []:
        print(f"Warning: {warning}.", file=sys.stderr)
    if done:
        return
    if result["selected"]:
        print(
            "Nothing was deleted. To delete the above, run the same command "
            "again with --yes added."
        )
    else:
        print(
            "--all means "
            + " ".join(f"--{name}" for name in ALL_SELECTIONS)
            + ". It never includes --config: only that flag, or 'worsaga "
            "logout', removes the stored token."
        )
        print(
            "Nothing was deleted. To delete, name what to remove and add "
            "--yes to the command you ran."
        )


def _print_revocation(result: dict) -> None:
    """Say that the token still works, and where its owner revokes it.

    Where is the Security keys page of the site the token was stored
    for. When that site cannot be named with confidence the page is
    described instead, on the site it was set up for, rather than
    another site's address given.
    """
    print(
        "\nThe token itself still works on the server until it is revoked "
        "there, and nothing was sent to Moodle. To revoke it, open your "
        "Moodle site's Security keys page while signed in and choose Reset "
        "for the service the token belongs to:"
    )
    if result["revoke_url"]:
        print(f"  {result['revoke_url']}")
    else:
        print(
            "  on the Moodle site you set it up for: profile menu > "
            "Preferences > Security keys"
        )


def _wants_revocation(result: dict) -> bool:
    """Whether a logout found a token to be revoked: removed, or still there.

    A removal that failed, and a refusal, leave a token that works as
    much as one that was removed does, so they get the same advice.
    """
    return bool(
        result.get("token_removed") or result.get("remaining")
        or result.get("token_stored")
    )


def _print_logout(result: dict) -> None:
    """Print what a logout did, where to revoke the token, and what stays."""
    if result.get("demo_mode"):
        note = result.get("note", "demo mode uses no credentials")
        print(f"{note[:1].upper()}{note[1:]}.")
        return
    for place in result.get("removed_from") or []:
        if place["place"] == "credential_store":
            print(
                f"Removed the stored token from {place['backend']} (the "
                f"operating system's credential store): '{place['service']}' "
                f"for '{place['username']}'."
            )
        else:
            print(
                f"Removed the stored token from {place['path']}. The site "
                "address was kept."
            )
    if not result["token_removed"] and (
        not result["remaining"] and not result.get("error")
    ):
        print("No stored token is in use: there was nothing to remove.")
    if result.get("note"):
        print(f"Note: {result['note']}.")
    if result["leftovers_removed"]:
        print(
            f"Removed {len(result['leftovers_removed'])} unfinished write(s) "
            "of the config file, which may have held the token."
        )
    for place in result.get("feedback_key_removed") or []:
        where = (
            f"{place['backend']} (the operating system's credential store)"
            if place["place"] == "credential_store" else place["path"]
        )
        print(
            f"Removed the key the sync cache's feedback digests are made "
            f"with from {where}. The next sync makes a new one, and reports "
            "the graded items with feedback in a cache kept until then as "
            "updated once."
        )
    if result.get("error"):
        print(
            "Error: Worsaga could not log this machine out completely: "
            f"{result['error']}",
            file=sys.stderr,
        )
    if _wants_revocation(result):
        _print_revocation(result)
    print(
        "\nCached course data, the search index and downloads were left "
        "alone. 'worsaga purge' lists them and 'worsaga purge --all --yes' "
        "deletes them."
    )


def cmd_purge(args: argparse.Namespace) -> None:
    demo = _demo_mode(args)
    creds_path = getattr(args, "creds_path", None)
    selection = [
        name for name in ALL_SELECTIONS if args.all or getattr(args, name)
    ]
    if args.config:
        selection.append(CONFIG_SELECTION)
    if (args.quarantined or args.all_accounts) and not (
        {"cache", "index"} & set(selection)
    ):
        raise ValueError(
            "--quarantined and --all-accounts say whose rows to remove from "
            "the cache and the index, so they need --cache, --index or --all."
        )
    if args.yes and not selection:
        raise ValueError(
            "--yes needs something to delete: add --cache, --index, "
            "--downloads, --state, --all or --config. Run 'worsaga purge' on "
            "its own to see what each would remove."
        )
    # Configuration only, and no token needed: a purge has to work for
    # somebody whose token is gone, and it asks Moodle nothing. An account
    # that cannot be worked out is not an error for the whole command —
    # --downloads does not need one — but every store holding a real
    # account's rows is then refused with the reason.
    account_error = None
    try:
        account = configured_account(
            url=args.url, userid=args.userid, creds_path=creds_path,
            demo=demo,
        )
    except ValueError as exc:
        account, account_error = None, str(exc)
    result = preview_purge(
        selection,
        account=account,
        account_error=account_error,
        quarantined=args.quarantined,
        all_accounts=args.all_accounts,
        demo=demo,
        creds_path=creds_path,
        url=args.url,
    )
    if args.yes:
        result = run_purge(result)
    # What the run went by is kept whole in *result*; what leaves is the
    # copy with any address that holds the token, or may, withheld.
    result = shown_purge(result)

    if _emit_data(args, result):
        if not result["ok"]:
            sys.exit(1)
        return
    _print_purge(result)
    for target in result["targets"]:
        if target.get("logout") and _wants_revocation(target["logout"]):
            _print_revocation(target["logout"])
    if not result["ok"]:
        failed = sum(
            1 for target in result["targets"]
            if target["status"] in ("refused", "busy", "failed")
        )
        print(
            f"Error: {failed} of the selected item(s) could not be removed; "
            "see NOT REMOVED above.",
            file=sys.stderr,
        )
        sys.exit(1)


def cmd_logout(args: argparse.Namespace) -> None:
    result = remove_stored_credentials(
        url=args.url,
        creds_path=getattr(args, "creds_path", None),
        demo=_demo_mode(args),
    )
    failed = bool(result.get("error"))
    if _emit_data(args, result):
        if failed:
            sys.exit(1)
        return
    _print_logout(result)
    if failed:
        sys.exit(1)


def _advice_sentence(advice: dict) -> str:
    """Return the whole of the upgrade advice as one line of text."""
    parts = [advice["installed"], *advice["notes"], advice["how"]]
    if advice["command"]:
        parts.append(advice["command"])
    parts.extend(
        f"{option['label']}: {option['command']};" for option in advice["options"]
    )
    return " ".join(part for part in parts if part).rstrip(";")


def cmd_update(args: argparse.Namespace) -> None:
    from worsaga import __version__

    current_version = __version__
    install = _detect_install()
    advice = _upgrade_advice(install, python=sys.executable)

    if _emit_data(args, {
            "current_version": current_version,
            "latest_version": None,
            "update_available": None,
            "source": "pypi",
            "install_spec": PUBLIC_INSTALL_SPEC,
            "install_method": install["method"],
            "installer": install["installer"],
            "environment": install["environment"],
            "python": sys.executable,
            # None where no single command is right: see upgrade_options
            # and upgrade_advice.
            "upgrade_command": advice["command"],
            "upgrade_options": advice["options"],
            "upgrade_advice": _advice_sentence(advice),
        }):
        return

    print(f"Current version: {current_version}")
    print("Release source: PyPI")
    print(advice["installed"])
    for note in advice["notes"]:
        print(note)
    print(f"\n{advice['how']}")
    if advice["command"]:
        print(f"  {advice['command']}")
    for option in advice["options"]:
        print(f"  {option['label']}:")
        print(f"    {option['command']}")
    print("\nThis command is a guide only. worsaga does not self-update in place.")


def _stdin_is_interactive() -> bool:
    """Return True only when stdin is a real interactive terminal.

    Guards the setup command's prompts: a non-TTY stdin (a pipe, a closed
    handle, ``/dev/null``, or CI) must produce clear guidance instead of
    an ``EOFError`` traceback. Any failure to inspect stdin is treated as
    non-interactive.
    """
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (ValueError, OSError, AttributeError):
        return False


def _setup_fail(*lines: str) -> None:
    """Print *lines* to stderr, the first as the error, and exit 1."""
    print(f"Error: {lines[0]}", file=sys.stderr)
    for line in lines[1:]:
        print(line, file=sys.stderr)
    sys.exit(1)


def _plaintext_consent(
    status: credstore.StoreStatus, *, interactive: bool,
) -> tuple[str, credstore.StoreStatus, str]:
    """Keep the token in the file only if the user says so, here and now.

    Reached when the ``keyring`` package is installed and the store it
    found cannot be used, or refused the token. Installing the ``secure``
    extra is a request to keep the token out of plain text; quietly
    writing it to the file anyway would defeat it, and a locked keychain
    or a missing Secret Service is a problem the user would want to hear
    about. So an interactive setup asks, and a non-interactive one stops
    unless ``--save-to file`` already said it. When the package is
    simply not installed there is nothing to defeat: setup keeps the
    token in the file and says so (see :func:`_setup_storage`).
    """
    problem = (
        "Worsaga cannot use the operating system's credential store: "
        f"{status.reason}."
    )
    if not interactive:
        _setup_fail(
            problem,
            "With the 'secure' extra installed, setup does not fall back to "
            "a plain-text token unless told to. Fix the credential store, "
            "or run setup again with --save-to file to keep the token "
            f"in plain text in {DEFAULT_CONFIG_PATH}.",
        )
    print(problem)
    try:
        answer = input(
            f"Keep the token in plain text in {DEFAULT_CONFIG_PATH} instead? "
            "[y/N] "
        ).strip().lower()
    except EOFError:
        # The same clean exit as the other prompts: stdin closed (or the
        # Windows NUL device, whose isatty() says otherwise).
        _setup_fail(
            "setup aborted (no input received). Provide credentials "
            "non-interactively with 'worsaga setup --url <URL> "
            "--token-stdin --save-to file'.",
        )
    except KeyboardInterrupt:
        print("Setup aborted.", file=sys.stderr)
        sys.exit(130)
    if answer not in ("y", "yes"):
        _setup_fail(
            "setup stopped, and nothing was saved. Fix the credential "
            "store and run 'worsaga setup' again, or run it with "
            "--save-to file.",
        )
    return "file", status, (
        "Kept in the file because you chose to: the credential store "
        "could not be used."
    )


def _setup_storage(
    args: argparse.Namespace, *, interactive: bool,
) -> tuple[str, credstore.StoreStatus, str]:
    """Decide where setup keeps the token, before anything is sent.

    Returns ``(storage, status, why_file)``: ``"keyring"`` or ``"file"``,
    what the credential store looked like, and for the file, the sentence
    that says why and how to do better.
    """
    asked = getattr(args, "setup_save_to", None) or "auto"
    status = credstore.status()
    if asked == "file":
        why = (
            "Kept in the file because --save-to file was given."
            if status.ready else ""
        )
        return "file", status, why
    if status.ready:
        return "keyring", status, ""
    if asked == "keyring":
        hint = (
            f" To get one, {credstore.INSTALL_HINT}."
            if status.state == credstore.NOT_INSTALLED else ""
        )
        _setup_fail(
            f"--save-to keyring was given, but {status.reason}.{hint}",
            "Nothing was saved.",
        )
    if status.state == credstore.NOT_INSTALLED:
        return "file", status, (
            "There is no credential store to use: the keyring package is "
            "not installed. To keep the token in the operating system's "
            f"credential store instead, {credstore.INSTALL_HINT}, then run "
            "'worsaga setup --move-to-keyring'."
        )
    return _plaintext_consent(status, interactive=interactive)


def _save_setup(
    args: argparse.Namespace,
    *,
    url: str,
    token: str,
    userid: int,
    storage: str,
    status: credstore.StoreStatus,
    why_file: str,
    interactive: bool,
) -> None:
    """Write the verified credentials where *storage* says, and report it."""
    previous = read_config_quietly()
    # A file that is there and cannot be read names no entry that can be
    # found and tidied. Setup goes on, since it is how such a file is
    # mended, and says what it could not account for.
    unreadable = previous is None and Path(DEFAULT_CONFIG_PATH).exists()
    failure = None
    store_notes: list[str] = []
    try:
        dest = MoodleConfig.write_config(
            url=url, token=token, userid=userid, token_storage=storage,
            notes=store_notes,
        )
    except credstore.CredentialStoreError as exc:
        failure = str(exc)
    if failure is not None:
        # The store looked usable and then refused the token: the same
        # choice as a store that is unusable from the start.
        if getattr(args, "setup_save_to", "auto") == "keyring":
            _setup_fail(
                f"the token could not be stored: {failure}.",
                "Nothing was saved.",
            )
        storage, status, why_file = _plaintext_consent(
            credstore.StoreStatus(
                credstore.UNUSABLE, backend=status.backend, reason=failure,
            ),
            interactive=interactive,
        )
        dest = MoodleConfig.write_config(
            url=url, token=token, userid=userid, token_storage=storage,
        )
    try:
        notes = store_notes + tidy_store_entries(
            previous, url=url, userid=userid, token_storage=storage,
        )
    except ValueError:
        notes = store_notes
    if unreadable:
        notes = [*notes, (
            "The earlier config file could not be read, so any credential-"
            "store entry it named was left where it was. If it named one you "
            "no longer use, remove it with your system's credential manager."
        )]
    entry = None
    if storage == "keyring":
        entry = credstore.entry_name(canonical_moodle_url(url), userid)
    _print_setup_success(
        dest, storage=storage, status=status, why_file=why_file,
        notes=notes, entry=entry,
    )


def _move_token(args: argparse.Namespace) -> None:
    """``worsaga setup --move-to-keyring``: the file's token into the store."""
    result = move_token_to_store()
    if _emit_data(args, result):
        return
    entry = f"'{result['service']}' for '{result['username']}'"
    if result.get("already"):
        print(
            f"The token is already kept in the credential store as {entry}; "
            f"{result['path']} holds no token. Nothing was moved."
        )
        return
    print(
        f"Moved the token into {result['backend']} (the operating system's "
        f"credential store) as {entry}, checked that it reads back, and "
        f"removed it from {result['path']}."
    )
    note = credstore.status().persistence_note()
    for line in [*result.get("notes", []), *([note] if note else [])]:
        print(line)
    print(
        "The old file's bytes are not overwritten in place, and backups or "
        "file-sync folders may still hold an earlier copy of it. Resetting "
        "the token on your Moodle site's Security keys page makes any such "
        "copy useless."
    )


def _site_userid(info: dict) -> int:
    """The user id a site reported, as a number; 0 when it gave none usable.

    ``"42"`` and ``42`` are one account: a string here once made setup
    remove the credential-store entry it had just written, as "another"
    account's.
    """
    try:
        return whole_userid(info.get("userid", 0))
    except ValueError:
        return 0


def _check_url_and_token(url: str, token: str) -> None:
    """Refuse, before anything is sent, a site address holding the token."""
    try:
        refuse_token_in_url(url, token)
    except ValueError as exc:
        _setup_fail(str(exc))


def _setup_userid(args: argparse.Namespace) -> int | None:
    """The user id setup was given by flag, checked as typed; None for none.

    Either ``--userid``, before ``setup`` or after it, as each was typed
    (:class:`_UserIdOption`): one that is not a whole number in the
    digits 0-9 ends setup here, before anything is asked or sent. Given
    in both places, the one before ``setup`` is taken first, unless it is
    0, as ever; given in one, it is the answer, 0 included, wherever it
    was typed - guided setup asks nothing once an id is given, and
    would otherwise save the site's instead.
    """
    given = []
    for dest in ("userid", "setup_userid"):
        typed = getattr(args, f"{dest}_typed", getattr(args, dest, None))
        if typed is None:
            given.append(None)
            continue
        try:
            given.append(whole_userid(typed))
        except ValueError as exc:
            _setup_fail(str(exc))
    before, after = given
    if before is None or after is None:
        return after if before is None else before
    return before or after


def _refuse_setup_in_demo_mode(args: argparse.Namespace) -> None:
    """End setup in demo mode, which has nothing to set up.

    Demo mode uses no credentials, and the real ones — the config file and
    the credential store — are not a demo's to read or change, the token
    moved by ``--move-to-keyring`` included. Nor is one waiting on standard
    input, so :func:`_main` asks before that is read.
    """
    if _demo_mode(args):
        _setup_fail(
            "setup configures a real Moodle account, and demo mode uses no "
            "credentials, so nothing was read or saved. Run 'worsaga setup' "
            "without --demo (and with WORSAGA_DEMO unset).",
        )


def _refuse_move_with_other_options(args: argparse.Namespace) -> None:
    """End setup when ``--move-to-keyring`` is given with an option it takes none of.

    Before the token is read from standard input (:func:`_main`): a token
    piped in beside it was read, and then thrown away with the refusal.
    """
    if not getattr(args, "setup_move_to_keyring", False):
        return
    # Whether each option was typed, not what it says: an empty --url or
    # --token, or --save-to spelled as its default, was still given.
    if (
        any(
            getattr(args, dest, None) is not None
            for dest in (
                "url", "setup_url", "token", "setup_token",
                "userid", "setup_userid", "setup_save_to",
            )
        )
        or getattr(args, "token_stdin", False)
        or getattr(args, "setup_token_stdin", False)
    ):
        _setup_fail(
            "--move-to-keyring moves the token already in the config file, "
            "so it takes no --url, --token, --token-stdin, --userid or "
            "--save-to.",
        )


def cmd_setup(args: argparse.Namespace) -> None:
    # Non-interactive mode: all required args provided on CLI
    setup_url = getattr(args, "url", None) or getattr(args, "setup_url", None)
    setup_token = getattr(args, "token", None) or getattr(args, "setup_token", None)
    # Given at all, 0 included: present, not true.
    userid_given = any(
        getattr(args, dest, None) is not None for dest in ("userid", "setup_userid")
    )

    _refuse_setup_in_demo_mode(args)

    if getattr(args, "setup_move_to_keyring", False):
        _refuse_move_with_other_options(args)
        _move_token(args)
        return

    # Checked as typed before either way of asking goes on: the guided
    # prompts would otherwise be answered, and the site asked, before a
    # user id no account has was refused.
    setup_userid = _setup_userid(args)

    # The setup subcommand has its own --url/--token/--userid that shadow
    # the top-level ones. argparse puts the subcommand's values on args
    # directly, but we also want to honour the top-level flags if the
    # subcommand's own weren't given.  The subcommand attrs are always
    # present (defaulting to None), so we just use what we have.

    if getattr(args, "token_from_stdin", False) and not setup_url:
        # The token has already been consumed from stdin, so the guided
        # prompts below can no longer read a URL from there.
        print(
            "Error: --token-stdin also needs --url, because the guided "
            "prompts cannot read from standard input once the token has "
            "been taken from it.",
            file=sys.stderr,
        )
        print(
            "  worsaga setup --url <MOODLE_URL> --token-stdin < token.txt",
            file=sys.stderr,
        )
        sys.exit(1)

    if setup_url and setup_token:
        # Fully non-interactive path. Where the token will go is settled
        # first: a store that cannot be used stops setup before a request
        # is made, rather than after.
        _check_url_and_token(setup_url, setup_token)
        storage, status, why_file = _setup_storage(args, interactive=False)
        print("worsaga setup (non-interactive)")
        print("=" * 40)
        print(f"\nVerifying connection to {setup_url}... ", end="", flush=True)
        try:
            cfg = MoodleConfig(url=setup_url.rstrip("/"), token=setup_token, userid=0)
            info = test_connection(cfg)
        except Exception as e:
            print("FAILED")
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

        detected_userid = _site_userid(info)
        if setup_userid is not None:
            userid = setup_userid
        elif detected_userid:
            userid = detected_userid
            print(f"OK (detected user ID: {userid})")
        else:
            userid = 0
            print("OK (user ID not detected - set manually if needed)")

        _save_setup(
            args, url=setup_url, token=setup_token, userid=userid,
            storage=storage, status=status, why_file=why_file,
            interactive=False,
        )
        return

    # Interactive fallback. Guard it: the guided prompts need a terminal,
    # so a non-TTY stdin (piped, redirected, closed, or CI) must exit with
    # guidance toward the non-interactive paths rather than crashing on an
    # EOFError. The existing config file is never touched on this path.
    if not _stdin_is_interactive():
        print(
            "Error: 'worsaga setup' needs an interactive terminal for its "
            "guided prompts, but stdin is not a TTY.",
            file=sys.stderr,
        )
        print("Configure non-interactively instead:", file=sys.stderr)
        print(
            "  worsaga setup --url <MOODLE_URL> --token-stdin [--userid <ID>]"
            "  (token piped in, never in the command line)",
            file=sys.stderr,
        )
        print(
            "  or set WORSAGA_URL and WORSAGA_TOKEN "
            "(optionally WORSAGA_USERID),",
            file=sys.stderr,
        )
        print(
            "  or point WORSAGA_CREDS_PATH at a JSON credentials file.",
            file=sys.stderr,
        )
        sys.exit(1)

    if should_show_banner(json_mode=getattr(args, "json", False), quiet=getattr(args, "quiet", False)):
        print_banner()
    print("worsaga setup")
    print("=" * 40)
    print()
    storage, status, why_file = _setup_storage(args, interactive=True)
    if storage == "keyring":
        print("This will save your Moodle site address and user id to:")
        print(f"  {DEFAULT_CONFIG_PATH}")
        print(f"and your API token in {status.describe()}.")
    else:
        print(
            "This will save your Moodle credentials, the API token "
            "included, in plain text to:"
        )
        print(f"  {DEFAULT_CONFIG_PATH}")
        if why_file:
            print(why_file)
    print()
    print("You need:")
    print("  1. Your Moodle site URL (e.g. https://moodle.example.ac.uk)")
    print("  2. A web-service token (see README for how to get one)")
    print()

    # Wrap the whole prompt sequence: a mid-prompt EOF (stdin closes) or
    # Ctrl-C must produce a clean one-line message, never a traceback.
    try:
        url = input("Moodle URL: ").strip()
        try:
            token = _read_hidden("API token: ").strip()
        except getpass.GetPassWarning:
            print(
                "Error: setup could not hide what is typed at this terminal, "
                "so the token was not asked for. Provide it without typing "
                "it here: '<command that prints it> | worsaga setup --url "
                "<URL> --token-stdin'.",
                file=sys.stderr,
            )
            sys.exit(1)
        # A user id given as a flag was checked above and is the answer,
        # taken as it is when setup asks nothing.
        userid_raw = (
            "" if userid_given
            else input("User ID (press Enter to auto-detect): ").strip()
        )
    except EOFError:
        # stdin reached EOF mid-prompt (piped, closed, or the Windows NUL
        # device, whose isatty() lies). Fail cleanly with a pointer to the
        # non-interactive path instead of a raw traceback.
        print(
            "Error: setup aborted (no input received). Provide credentials "
            "non-interactively with "
            "'worsaga setup --url <URL> --token-stdin'.",
            file=sys.stderr,
        )
        sys.exit(1)
    except KeyboardInterrupt:
        print("Setup aborted.", file=sys.stderr)
        sys.exit(130)

    if not url:
        print("Error: URL is required.", file=sys.stderr)
        sys.exit(1)

    if not token:
        print("Error: token is required.", file=sys.stderr)
        sys.exit(1)

    userid_override: int | None = setup_userid
    if userid_raw:
        try:
            userid_override = whole_userid(userid_raw)
        except ValueError:
            print(
                "Error: User ID must be a number of 0 or more, written in "
                "the digits 0-9.",
                file=sys.stderr,
            )
            sys.exit(1)

    _check_url_and_token(url, token)
    print("\nVerifying connection... ", end="", flush=True)
    try:
        cfg = MoodleConfig(url=url.rstrip("/"), token=token, userid=0)
        info = test_connection(cfg)
    except Exception as e:
        print("FAILED")
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    detected_userid = _site_userid(info)
    if userid_override is not None:
        userid = userid_override
    elif detected_userid:
        userid = detected_userid
        print(f"OK (detected user ID: {userid})")
    else:
        userid = 0
        print("OK (user ID not detected - set manually if needed)")

    _save_setup(
        args, url=url, token=token, userid=userid, storage=storage,
        status=status, why_file=why_file, interactive=True,
    )


# ── Main ──────────────────────────────────────────────────────────


def _reconfigure_streams() -> None:
    """Make stdout/stderr tolerate characters their encoding can't represent.

    Windows consoles and pipes often use legacy code pages (cp1252),
    where printing extracted course text — or any non-ASCII character —
    raises UnicodeEncodeError and kills the command. Substituting a
    replacement character is always preferable to crashing mid-output.

    Output that goes to a file or another program on Windows is UTF-8,
    which can hold every character: in the legacy code page the maths of
    a lecture came out as question marks, and no reader could tell. A
    console keeps its own encoding, and so does a process told which one
    to use (PYTHONIOENCODING).
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            if (
                sys.platform == "win32" and not stream.isatty()
                and not os.environ.get("PYTHONIOENCODING")
            ):
                stream.reconfigure(encoding="utf-8", errors="replace")
            else:
                stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            # Non-TextIOWrapper streams (test harnesses, exotic hosts)
            # simply keep their existing behaviour.
            pass


#: A command-line flag that takes a credential as its *next* argument:
#: ``--token``, and any other option whose name ends in ``token``
#: (``--setup-token``). Matched in full, so ``--token-stdin`` — which
#: takes no value — is not one of them.
#:
#: In any letter case, because the test in front of it is: the scan asks
#: whether the name contains "token" with the name lower-cased, and a
#: pattern that then insisted on lower case let ``--TOKEN SECRET`` through
#: both. Argparse matches option names exactly, so that spelling is always
#: an error — and the error quotes the value back.
_TOKEN_FLAG_RE = re.compile(r"--[A-Za-z0-9-]*token", re.IGNORECASE)

#: The shape of a Moodle web-service token: thirty-two lowercase
#: hexadecimal characters, which is what ``managetoken.php`` issues. No
#: subcommand this CLI defines — and no ordinary word — looks like that,
#: which is what makes it safe to register the item *after* a value-less
#: token flag when, and only when, it matches (see
#: :func:`_remember_argv_tokens`).
_MOODLE_TOKEN_RE = re.compile(r"[a-f0-9]{32}")

#: What the running command's line registered by its shape alone, for
#: :func:`_main` to settle once the line has parsed. Set by
#: :func:`main` around the command; a context variable so that commands a
#: host runs side by side each give back their own.
_ARGV_GUESSES: contextvars.ContextVar[SecretOwner | None] = (
    contextvars.ContextVar("worsaga_argv_guesses", default=None)
)


def _abbreviates_a_token_flag(name: str) -> bool:
    """Whether *name* is a shortened spelling of a token option.

    Argparse accepts any unambiguous prefix of a long option, and reports
    an ambiguous one by quoting it — value and all, when the value was
    attached with ``=``. Both token options begin ``--token``, so every
    prefix of that is either resolved to one of them or reported against
    both: ``--tok=SECRET`` contains no "token" for the scan to notice and
    is printed back whole. (A test holds the parser to the premise that
    no token option begins any other way.)

    In any letter case, for the reason :data:`_TOKEN_FLAG_RE` gives: a
    spelling argparse will not accept is the one it quotes.
    """
    return len(name) > 2 and "--token".startswith(name.lower())


def _token_shaped_parts(item: str) -> list[str]:
    """The parts of one command-line item shaped like a Moodle token.

    The item itself, what follows its first ``=``, and what is joined to a
    short option, each with the whitespace a paste brings along taken off.
    """
    parts = [item]
    if "=" in item:
        parts.append(item.split("=", 1)[1])
    if item.startswith("-") and not item.startswith("--"):
        parts.append(item[2:])
    return [
        part.strip() for part in parts if _MOODLE_TOKEN_RE.fullmatch(part.strip())
    ]


def _argv_shapes(argv: list[str] | None) -> list[str]:
    """Every part of the command line shaped like a Moodle token."""
    items = list(sys.argv[1:] if argv is None else argv)
    return [
        part
        for item in items if isinstance(item, str)
        for part in _token_shaped_parts(item)
    ]


#: The options whose value names a file or a folder, by where the parser
#: puts it. A value given to one of these, and nowhere else, is the one
#: thing shaped like a token that is given back once the command line
#: has parsed (:func:`_settle_argv_guesses`). A test holds every option
#: the parser describes as a path or a folder to this list.
_PATH_DESTS = frozenset({"creds_path", "output"})


def _texts(value: object) -> list[str]:
    """The text in one parsed value: a string, a path, or a list of them."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, os.PathLike):
        return [str(value)]
    if isinstance(value, (list, tuple)):
        return [text for member in value for text in _texts(member)]
    return []


def _settle_argv_guesses(
    argv: list[str] | None, args: argparse.Namespace, guesses: SecretOwner,
) -> None:
    """Keep what the line registered by its shape, unless a path was all it was.

    Called once the command line has parsed. A token pasted where an
    address, a course or any other text goes parses as well as the real
    thing would, and the command goes on to report it back: in the
    address it shows, in the error saying there is no such course. So
    each part registered by its shape alone stays registered for the
    whole command, now as the command's own, unless it was given to an
    option that names a file or a folder (:data:`_PATH_DESTS`) and to
    nothing else. That one is a folder named by a hash, far more often
    than not, and struck out of the output it would come back as a path
    nobody can open.
    """
    paths: list[str] = []
    others: list[str] = []
    for dest, value in vars(args).items():
        (paths if dest in _PATH_DESTS else others).extend(_texts(value))
    for guess in _argv_shapes(argv):
        a_path = any(guess in text for text in paths)
        if not a_path or any(guess in text for text in others):
            remember_secret(guess)
    guesses.release()


def _remember_argv_tokens(argv: list[str] | None) -> SecretOwner:
    """Register a token written on the command line, before parsing it.

    ``_apply_token_source`` registers ``--token`` too, but only after
    ``parse_args`` has *succeeded*. Argparse quotes what it could not
    parse — ``unrecognized arguments: --token SECRET``, ``invalid int
    value: 'SECRET'``, ``ignored explicit argument 'SECRET'`` — and writes
    it to stderr on its way to exiting, so every failing invocation
    printed the value the stream wrapper had not yet been told about.
    Reading argv directly needs no parser and cannot fail: an item that
    looks like a token option arms the redactor whether or not the rest of
    the command line makes sense.

    The two forms are treated differently, and deliberately so:

    - ``--NAME=VALUE`` registers ``VALUE`` whenever *NAME* contains
      "token" at all, value-less flags included. ``--token-stdin=SECRET``
      is always an error, and the value is precisely what argparse echoes
      back. Over-registering here can only make this process redact more
      of its own output. A *NAME* that merely abbreviates a token option
      (:func:`_abbreviates_a_token_flag`) counts as containing it, and so
      does no name at all: ``--=VALUE`` is the shortest prefix there is,
      argparse reports it as ambiguous between every long option, and
      the report quotes the value. Only with a value attached, though. A
      bare ``--`` is how a command line says its options have ended.
    - ``--NAME VALUE`` registers the next item for a flag whose name
      *ends* in "token", which is the shape of a flag that takes one —
      and, for any other token-named flag, only when the next item is
      shaped like a Moodle token (:data:`_MOODLE_TOKEN_RE`). Registering
      *whatever* follows a bare ``--token-stdin`` would register the
      *subcommand*, and then ``notifications`` would be struck out of
      every line this run printed.

    The second rule accepts flags this CLI does not define, and that is
    the intended trade rather than an oversight. Somebody typing
    ``--wstoken`` or ``--api-token`` has typed a credential after it far
    more often than not, and the command has already failed by the time
    it matters: the whole cost is one starred word in the error message of
    an invocation that exits 2. Restricting the rule to the two known
    flags would print a real token in exchange for tidier wording on a
    command that did not run.

    ``--token-stdin SECRET``, written with a space, is the case the shape
    test exists for. Argparse reports that value back as an unrecognised
    argument or an invalid subcommand choice, and nothing about its
    *position* distinguishes a pasted credential from a command name — so
    its *content* decides: thirty-two lowercase hex characters is a
    Moodle token and never a subcommand, and gets registered; anything
    else is left alone so a real command word survives into the error
    message. The residue is a secret of some other shape typed there —
    a token from a site that mints them differently, a password pasted by
    mistake — which still escapes into that one argparse line. Accepted:
    the alternative is guessing in the direction that corrupts the output
    of every ordinary run.

    Values too short to be a token are ignored by
    :func:`~worsaga.redact.remember_secret`, so an accidental match on
    something harmless costs nothing.

    Beside all of that, anything shaped like a Moodle token is registered
    wherever it stands: a whole item, the value after the first ``=`` of
    one, or the value joined to a short option (``-xVALUE``). A token
    pasted where something else was asked for (``--userid``, the command)
    is what argparse then reports as invalid, and quotes. Those are only
    guesses, though, and an ordinary value can have the same shape: a
    folder named by a hash or by a UUID without its hyphens, given to
    ``--output``. So they are held apart (:func:`~worsaga.redact.hold_apart`)
    and returned, for the caller to settle once the command line has
    parsed (:func:`_settle_argv_guesses`): one given only to an option
    that names a file or a folder is given back then, and every other
    stays for the whole command. What the rules above register
    beside a token-named option stays for the whole command, as do the
    token sources themselves - ``--token``, ``--token-stdin``,
    ``WORSAGA_TOKEN`` and the stored configuration - which register on
    their own as they are read.
    """
    items = list(sys.argv[1:] if argv is None else argv)
    guesses = hold_apart(_argv_shapes(items))
    for index, item in enumerate(items):
        if not isinstance(item, str) or not item.startswith("--"):
            continue
        name, separator, value = item.partition("=")
        token_named = (
            "token" in name.lower()
            or _abbreviates_a_token_flag(name)
            or (bool(separator) and name == "--")
        )
        if separator:
            if token_named:
                remember_secret(value)
            continue
        if not token_named or index + 1 >= len(items):
            continue
        following = items[index + 1]
        # The isinstance check is what keeps the "cannot fail" above true
        # for a host that calls ``main()`` with an argv of its own making:
        # ``fullmatch`` raises TypeError on anything that is not a string,
        # and it would raise it here, before the boundary is installed.
        if _TOKEN_FLAG_RE.fullmatch(name) or (
            isinstance(following, str) and _MOODLE_TOKEN_RE.fullmatch(following)
        ):
            remember_secret(following)
    return guesses


def _redact_streams(
    argv: list[str] | None = None,
) -> tuple[tuple, tuple, LogRedaction, SecretOwner]:
    """Wrap stdout/stderr so nothing leaves this process carrying a token.

    Returns ``(originals, wrappers, log_redaction, guesses)`` — the
    originals for the caller to restore, the wrappers so it can drain
    whatever they are still holding (see
    :class:`worsaga.redact._HoldingRedactor`), the handle that takes the
    logging hooks off again, and the owner of what *argv* registered only
    by its shape, to settle once parsing has succeeded
    (:func:`_settle_argv_guesses`). Installed for the
    whole command rather than at each print site, because "the boundary
    redacts" is a property that survives the next feature and "every
    print remembered to" is not.

    Also arms the redactor from ``WORSAGA_TOKEN`` and from *argv*, and
    installs the logging hooks — so a warning logged by an orchestrator
    (which reaches stderr through a handler, not through ``print``) and a
    parse failure quoting the command line back are covered by the same
    rule.

    A stream the process was started without is None (``pythonw.exe``,
    or a host that gave it none), and stays None, with None for its
    wrapper. There is nothing to redact on the way to no stream, and
    wrapped, it looked like a stream to everything that checks for one
    and failed at the first write or the drain: the command had worked
    and still ended in a crash.
    """
    remember_secret(os.environ.get("WORSAGA_TOKEN", ""))
    guesses = _remember_argv_tokens(argv)
    log_redaction = install_log_redaction()
    original = (sys.stdout, sys.stderr)
    wrappers = tuple(
        None if stream is None else RedactingStream(stream)
        for stream in original
    )
    sys.stdout, sys.stderr = wrappers
    if sys.stderr is None and sys.stdout is not None:
        # print(..., file=sys.stderr) with no stderr writes to stdout,
        # which is the answer: a --json command would print its progress
        # lines into its own JSON. What was meant for the missing stream
        # is dropped instead. Not a wrapper: nothing is held to drain.
        sys.stderr = DISCARDED_STREAM
    return original, wrappers, log_redaction, guesses


def _crash_report(exc: BaseException) -> str:
    """Return *exc*'s traceback as redacted text. Cannot raise, at all.

    "Cannot raise" is the whole specification, and it has to mean
    ``BaseException`` rather than ``Exception``. This runs while the
    original — token-bearing — exception is still being handled, so
    *anything* escaping here comes out carrying that exception as its
    ``__context__``, and the interpreter prints the pair to a stderr this
    module has already unwrapped. A Ctrl-C landing between two frames of
    the formatter is enough. That is precisely the hole this function
    exists to close, so it must not have a narrow version of itself
    inside it.

    Detail is what gets sacrificed instead. A formatter that cannot
    format (a broken ``__str__`` on a custom exception is the plausible
    way there) yields the exception's class name and nothing else, and a
    report that cannot be redacted is withheld rather than printed.

    The text is redacted here as well as by the stream it is written to.
    That is not distrust of the wrapper; it is that this string exists as
    a value before it is written, and a crash report is the one piece of
    output that must be safe to hand anywhere.
    """
    try:
        text = "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        )
    except BaseException:
        text = f"{type(exc).__name__}: (traceback could not be formatted)\n"
    try:
        return redact_text(text)
    except BaseException:  # pragma: no cover - redact_text does not raise
        return "(crash report withheld: it could not be redacted)\n"


#: Stands in for an interrupt message that could not be made safe. Says
#: nothing about what it replaced, which is the point of replacing it.
_INTERRUPT_WITHHELD = "(interrupt message withheld: it could not be redacted)"


def _disarm_interrupt(exc: BaseException) -> bool:
    """Strip from a Ctrl-C the two things the interpreter would print raw.

    Returns whether *exc* is now safe to re-raise unchanged, so the caller
    can fall back to a fresh interrupt when even this could not be done.

    An interrupt is the one exception this module deliberately does *not*
    turn into a ``SystemExit``, because Ctrl-C has to keep ending the
    process the way Ctrl-C ends it. That means the interpreter prints it,
    from a stderr the ``finally`` has already unwrapped, and it prints two
    things this module owns:

    - the interrupt's **own message**. The signal never sets one — a
      signal-delivered ``KeyboardInterrupt`` has empty ``args`` — but any
      library may ``raise KeyboardInterrupt("...")`` with text in it, and
      outside the region ``_main`` guards (parser construction, argument
      parsing, ``_apply_token_source``) that text went out verbatim.
    - the **chained exception**. This is the one that bites a real Ctrl-C:
      an interrupt raised while an ``except`` block is running carries
      that block's exception as ``__context__``, and the traceback printer
      walks the chain and prints it. A Ctrl-C landing while a Moodle error
      quoting an authenticated URL is being handled is not a contrived
      case — it is what "hit Ctrl-C because it is hanging" looks like.

    Done in place, and the caller re-raises with a bare ``raise``, because
    the requirement above is exact: an ordinary Ctrl-C must produce the
    output and the exit status it always did. Both operations are no-ops
    on one — empty ``args`` are left alone rather than replaced by an
    empty string, and there is no chain to cut — so its traceback comes
    out byte for byte as before. Building a replacement exception instead
    would append this function's caller to the traceback and re-root it,
    which is a visible change to the case that must not change.

    Clearing ``__context__`` rather than only setting
    ``__suppress_context__`` costs a debugger the chained exception, and
    buys not having to trust that every printer in every host honours a
    suppression flag. The redacted message survives, which is the part
    that says what happened.
    """
    try:
        if exc.args:
            exc.args = (fit_to_leave(str(exc)),)
        # Assigning ``__cause__`` sets ``__suppress_context__`` as a side
        # effect; ``__context__`` is cleared as well so the chain is gone
        # from the object, not merely unprinted.
        exc.__cause__ = None
        exc.__context__ = None
    except BaseException:  # pragma: no cover - needs a hostile subclass
        # Cannot raise, for the reason :func:`_crash_report` cannot: an
        # exception escaping here would be printed by the interpreter with
        # the interrupt attached as its context.
        return False
    return True


def _redacted_drain_message(exc: BaseException) -> str:
    """Describe a failed stream drain in text that carries no secret.

    Cannot raise, for the reason :func:`_crash_report` cannot. The class
    name is kept because it is the diagnosis and cannot itself be a
    credential; the message is redacted because it can be — a failing
    write reports what it was writing, and what this stream writes is
    whatever the command produced.
    """
    try:
        detail = fit_to_leave(f"{type(exc).__name__}: {exc}")
    except BaseException:  # pragma: no cover - needs a broken __str__
        detail = "(the failure could not be described)"
    return f"could not drain the redacting output stream: {detail}"


def _redacted_exit_message(code: object) -> str:
    """Render a non-integer ``SystemExit`` code as redacted text.

    Stripped of control sequences as well (:func:`worsaga.redact.fit_to_leave`),
    like an interrupt's message and a drain failure's: all three are
    printed by the interpreter after the original streams are back, past
    every wrapper.

    Substituting this for the code preserves the exit semantics exactly:
    the interpreter prints a code that is neither ``None`` nor an integer
    with ``str()`` and then exits 1, whatever type it was, so a string
    saying the same thing ends the process the same way.

    Cannot raise, for the reason :func:`_crash_report` cannot — whatever
    escaped would be printed by the interpreter, unwrapped.
    """
    try:
        return fit_to_leave(str(code))
    except BaseException:  # pragma: no cover - needs a broken __str__
        return "(exit message withheld: it could not be redacted)"


def main(argv: list[str] | None = None) -> None:
    """Run the CLI with every byte it prints passing through the redactor.

    The crash path is part of that guarantee and used not to be. An
    exception nobody expected — one carrying an authenticated URL in its
    message, say — used to propagate out of here, and by then the
    ``finally`` below had already put the *original* stderr back, so the
    interpreter's traceback printer wrote the token out verbatim.

    It is caught and reported here rather than by a ``sys.excepthook``,
    which was the other candidate: the hook only runs once the exception
    has left this function, which is after the ``finally`` would have
    restored it, so a hook would have to stay installed to be of any use.
    That is process-global state outliving the command, and ``main()`` is
    called many times over in one process by the test suite. Formatting
    inside the guarded region keeps the fix local to the command it
    belongs to.

    ``KeyboardInterrupt`` is re-raised as itself, so Ctrl-C keeps ending
    the process the way Ctrl-C ends it: ``_main`` already turns an
    interrupt inside a command into this codebase's 130, and one raised
    anywhere else stays a ``KeyboardInterrupt`` all the way out so the
    interpreter's own interrupt handling still sets the exit status. It
    gains no traceback it did not have before. What it loses first is any
    text and any chained exception it carries, because the interpreter
    prints both to the unwrapped stderr — see :func:`_disarm_interrupt`,
    which is a no-op on the ordinary interrupt the signal delivers.

    ``SystemExit`` is re-raised too, but not quite untouched, because it
    is the one ending whose text this module does *not* print. The
    interpreter prints a ``SystemExit`` code that is neither ``None`` nor
    an integer, and it does so after the ``finally`` has restored the
    unwrapped stderr — so ``sys.exit("...")`` carrying a token would go
    out raw. Nothing in this module ends that way today (every
    ``sys.exit`` here is integer-coded, and argparse's are too), but
    "the boundary redacts" is the property, not "every exit site
    remembered to", so a text-carrying code is rendered and redacted on
    its way past. ``None`` and integer codes carry no text and exit
    silently, with the status they came with.

    Either way what leaves is a *new* ``SystemExit``, raised at the very
    end, and not the one that arrived. Argparse ends a failed parse from
    inside the handler of its own error, so the exit it raises carries
    that error as its context — and the error quotes the argument it
    could not parse, which for a mistyped token option is the token. The
    printed line is redacted on its way through the stream; the exception
    object is not, and a host that calls ``main()`` and catches the exit
    holds it. A fresh exit raised after every handler has finished has no
    context to carry.

    The drain in the ``finally`` is the last thing that can escape, and
    it escapes latest of all: by then the wrappers are gone, so anything
    it raises is printed by the interpreter as it stands. It is caught
    whole, redacted while the boundary is still up, and re-raised as a
    plain ``RuntimeError`` — surfaced, because a stream that cannot be
    flushed is a real failure and swallowing it would trade a leak for a
    lie, and non-zero, because that is how it ended before. An interrupt
    is taken out of that catch first: Ctrl-C while output is flushing is
    still Ctrl-C, and calling it a drain failure would both misname it
    and end the process on 1 rather than on its own status.
    """
    _reconfigure_streams()
    # Everything this command registers is held for it, and given back
    # when it ends, so a host that runs many commands in one process does
    # not keep every token it has seen. A host's own secrets, and any it
    # registered around this call, are not this command's to give back.
    secrets = own_secrets()
    original_streams, wrappers, log_redaction, guesses = _redact_streams(argv)
    named_guesses = _ARGV_GUESSES.set(guesses)
    leaving: list[object] = []
    try:
        _main(argv)
    except SystemExit as exc:
        # Recorded, and raised once the ``finally`` below is done.
        code = exc.code
        leaving.append(
            code if code is None or isinstance(code, int)
            else _redacted_exit_message(code)
        )
    except KeyboardInterrupt as exc:
        if _disarm_interrupt(exc):
            raise
        raise KeyboardInterrupt(_INTERRUPT_WITHHELD) from None
    except BaseException as exc:
        # Written to the wrapper rather than to sys.stderr so it lands on
        # the redacting stream even if the command replaced sys.stderr.
        # With no error stream there is nowhere to write it.
        try:
            if wrappers[1] is not None:
                wrappers[1].write(_crash_report(exc))
        except BaseException:
            # BaseException, and nothing further attempted. The report is
            # already redacted, so a stream that will not take it will not
            # take a fallback either — and letting this escape would hand
            # the original exception back to the interpreter as context,
            # which is the whole thing being prevented.
            pass
        # Non-zero, and the same code an uncaught exception exited with
        # before. ``from None`` keeps the original off the interpreter's
        # printer; it stays reachable as ``__context__`` for a debugger.
        raise SystemExit(1) from None
    finally:
        # Runs on the normal path, on SystemExit from every sys.exit
        # below, on KeyboardInterrupt, and after the crash report above.
        # Draining first: the wrappers hold back a tail that could be half
        # a secret, and output the command produced must not be lost to
        # that.
        drain_failure: str | None = None
        try:
            for wrapper in wrappers:
                if wrapper is None:
                    # A stream the process never had: nothing was held.
                    continue
                try:
                    wrapper.flush()
                except (OSError, ValueError):
                    # A closed pipe or a detached stream: the expected way
                    # for this to fail, and nothing can be done about it.
                    pass
                except KeyboardInterrupt as exc:
                    # Ahead of the catch below, and it has to be. Ctrl-C
                    # while output is flushing is still Ctrl-C, and this
                    # is the one window where reporting it as a drain
                    # failure would be a lie *and* would end the process
                    # on 1 instead of on the interrupt's own status.
                    # Sanitized first, because it can carry text or a
                    # chain like any other, and the restore below still
                    # runs on the way past.
                    if _disarm_interrupt(exc):
                        raise
                    raise KeyboardInterrupt(_INTERRUPT_WITHHELD) from None
                except BaseException as exc:
                    # Anything else used to propagate from here — out of
                    # main(), past the restore below, to an interpreter
                    # that printed it against the bare stderr. What a
                    # failing write says is what it was trying to write.
                    #
                    # ``BaseException`` rather than ``Exception``, with the
                    # interrupt taken out above: what is left is every
                    # other way a flush can go wrong, including the ones
                    # that would arrive carrying whatever was already in
                    # flight as ``__context__``. An integer-coded
                    # ``SystemExit`` is never printed on its own, but it
                    # is printed when something else is chained in front
                    # of it, and so is the exception a command caught
                    # before calling ``sys.exit``.
                    #
                    # The first failure is the one reported, and the
                    # remaining wrappers are still drained: one broken
                    # stream must not cost the other its output.
                    if drain_failure is None:
                        drain_failure = _redacted_drain_message(exc)
        finally:
            # Unconditional, and that is the point. A drain that failed in
            # any other way used to skip this and leave both wrappers
            # installed for good: the next main() then wrapped the wrapper,
            # and the nesting accumulated for the life of the process. A
            # wrapper must never outlive the command that installed it in
            # a host that calls main() more than once — the test suite is
            # one, and so is any embedding agent.
            #
            # The secrets go last, once nothing of this command's is left
            # to print. Every text that still leaves after this point - the
            # exit code, the interrupt, the drain failure - was redacted
            # above, while they were registered.
            sys.stdout, sys.stderr = original_streams
            log_redaction.remove()
            _ARGV_GUESSES.reset(named_guesses)
            guesses.release()
            secrets.release()
        if drain_failure is not None:
            # After the restore, never instead of it. ``from None`` keeps
            # the printer off the chain behind this: the exception in
            # flight when the drain failed is already redacted or already
            # silent, but the one *it* was handling need not be either.
            raise RuntimeError(drain_failure) from None
    if leaving:
        raise SystemExit(leaving[0])


def _main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    _warn_of_a_typed_token(sys.argv[1:] if argv is None else argv)
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        # As parse_args says it, and what to do about the likeliest cause.
        early = [
            flag for flag in ("--url", "--token-stdin", "--userid", "--creds-path")
            if any(str(given).split("=", 1)[0] == flag for given in unknown)
        ]
        parser.error(
            f"unrecognized arguments: {' '.join(unknown)}" + (
                f"\n{' and '.join(early)} must come before the command: "
                f"worsaga {early[0]} ... {args.command or '<command>'}"
                if early else ""
            )
        )

    if getattr(args, "json", False) and getattr(args, "yaml", False):
        parser.error("--json and --yaml cannot be used together")

    _check_token_options(args, parser)
    if args.command == "setup":
        # Checked as typed before the token is read from standard input or
        # anything is asked: demo mode, which sets nothing up, ends setup
        # first, and so does a user id no account has, or an option
        # --move-to-keyring takes none of.
        _refuse_setup_in_demo_mode(args)
        _setup_userid(args)
        _refuse_move_with_other_options(args)
    _apply_token_source(args)
    # Every check that ends in a usage error has passed. What the line
    # registered by its shape alone is settled now: a folder named like a
    # token is given back, and anything else stays (see
    # :func:`_settle_argv_guesses`).
    guesses = _ARGV_GUESSES.get()
    if guesses is not None:
        _settle_argv_guesses(argv, args, guesses)

    if args.command is None:
        if should_show_banner(json_mode=args.json, quiet=args.quiet):
            print_banner()
        parser.print_help()
        sys.exit(0)

    dispatch = {
        "courses": cmd_courses,
        "deadlines": cmd_deadlines,
        "grades": cmd_grades,
        "assignments": cmd_assignments,
        "forums": cmd_forums,
        "forum": cmd_forum,
        "updates": cmd_updates,
        "notifications": cmd_notifications,
        "inbox": cmd_inbox,
        "digest": cmd_digest,
        "calendar": cmd_calendar,
        "contents": cmd_contents,
        "materials": cmd_materials,
        "download": cmd_download,
        "extract": cmd_extract,
        "summary": cmd_summary,
        "setup": cmd_setup,
        "search": cmd_search,
        "index": cmd_index,
        "search-text": cmd_search_text,
        "study-pack": cmd_study_pack,
        "sync": cmd_sync,
        "changes": cmd_changes,
        "watch": cmd_watch,
        "auto-sync": cmd_autosync,
        "doctor": cmd_doctor,
        "update": cmd_update,
        "config": cmd_config,
        "purge": cmd_purge,
        "logout": cmd_logout,
    }
    try:
        dispatch[args.command](args)
    except CourseAmbiguousError as e:
        # Spelt as the course listing spells them, so a code taken from
        # here names the course it did there.
        _fail_course_error(args, {
            "error": str(e),
            "error_code": "course_ambiguous",
            "candidates": [
                {
                    "id": as_int(c.get("id"), 0),
                    "shortname": shown_course_code(c.get("shortname")),
                    "fullname": clean_text(c.get("fullname")),
                }
                for c in e.candidates
            ],
        })
    except CourseResolutionError as e:
        _fail_course_error(args, {"error": str(e), "error_code": "course_not_found"})
    except CourseNotFoundError as e:
        _fail_course_error(args, {"error": str(e), "error_code": "course_not_found"})
    except ValueError as e:
        _fail(args, str(e), e)
    except KeyboardInterrupt:
        sys.exit(130)
    except MoodleRateLimitedError as e:
        # Ahead of the generic RuntimeError branch: this is not a bug and
        # not a broken configuration, so it gets its own plain sentence
        # and no suggestion to check anything.
        _fail(args, "the site is rate-limiting requests; try again later.", e)
    except urllib.error.HTTPError as e:
        _fail(args, f"HTTP {e.code}: {e.reason}", e)
    except urllib.error.URLError as e:
        _fail(args, f"network request failed: {getattr(e, 'reason', e)}", e)
    except (RuntimeError, OSError) as e:
        _fail(args, str(e), e)


if __name__ == "__main__":
    main()
