"""Markdown study-pack export for a course week.

A study pack is a single self-contained Markdown document for one
teaching week: deterministic study notes, a materials overview, and the
full extracted per-page content of the section's supported files (up to
``MAX_PACK_FILES``; a larger section is included in listed order with
an explicit warning). It is built entirely from data fetched in memory
through the authenticated client — each file is downloaded once and
used for both the summary bullets and the content section.

Every pack opens with a provenance header (:func:`provenance_header`):
the Worsaga version that produced it, the site, course, and week it came
from, the UTC generation time, and a rights notice. A pack reproduces
somebody else's copyrighted teaching material verbatim, and it is a file
that gets kept, copied between machines, and forwarded — so the note
saying it is personal study material travels with it rather than living
only in the documentation of the tool that made it.

A pack is also **passive**. Nearly everything in it was written by
somebody else - the names a Moodle site chose, the text inside its files -
and a Markdown viewer will act on what it is given: fetch an image the
moment the file is opened, run a script, follow a ``javascript:`` link. So
none of that text is ever emitted as Markdown. Names, titles and notes are
escaped to render as the characters they are (:func:`markdown_literal`),
and page text sits in a code fence longer than any run of its fence
character inside it (:func:`fenced_block`), which it therefore cannot
close. The only Markdown in a pack is the pack's own: its header, its
headings, its table.

One thing is left as it is, in names and notes: an address written out in
the text. Viewers that follow GitHub's flavour of Markdown link a bare
``https://`` or ``http://`` address, anything beginning ``www.``, and an
e-mail address, without any markup to escape. Such a link goes to the
address that is shown and only when it is clicked, so nothing is fetched
or run by opening the pack, and the alternative - disguising the address
- would damage text a student may need to read. Inside a code fence none
of them is a link.

Credentials are removed from the text before it is escaped, and the
escaped text is then left in a form no later redaction pass matches: a
pass that rewrote a ``token=`` value after escaping took the escaping
backslash with it and turned the text after it back into markup.

``build_study_pack`` is the shared orchestrator used by the CLI
(``worsaga study-pack``) and the MCP server (``export_study_pack``).
The returned markdown and metadata contain **no tokens, no raw
``file_url`` values, and no authenticated URLs** — the entire response
(markdown, course names, bullets, file names, warnings) is passed
through :func:`worsaga.cache.sanitize_payload` as a belt-and-braces
redaction.

All operations are read-only. Nothing is written to Moodle.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from worsaga.cache import sanitize_payload
from worsaga.client import DownloadError
from worsaga.controls import encodable_text, strip_control_sequences
from worsaga.extraction import MAX_TEXT_PER_FILE, extract_file_structured
from worsaga.materials import _reserve_path, _sanitize_filename
from worsaga.models import clean_text, plain_text
from worsaga.redact import REDACTED, fit_to_leave, redact_text
from worsaga.secureio import ensure_private_dir, write_private_file
from worsaga.sections import (
    WeekNotFoundError,
    find_best_section,
    get_downloadable_files,
    section_names,
)
from worsaga.summaries import build_summary

if TYPE_CHECKING:
    from worsaga.client import MoodleClient

#: Hard cap on files downloaded per study pack.
MAX_PACK_FILES = 8


def _format_size(size: int) -> str:
    """Return a compact human-readable size."""
    size = int(size or 0)
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def _page_label(file_type: str) -> str:
    return "Slide" if file_type == "pptx" else "Page"


# ── Passive Markdown ─────────────────────────────────────────────

# The ASCII punctuation that is markup wherever it stands in a line:
# backslash escapes, code spans, emphasis, links and images, raw HTML and
# autolinks, headings, block quotes, table cells, strikethrough, maths, and
# the attribute lists some renderers accept in braces (which can carry an
# event handler). An ampersand only matters where it could begin a
# character reference, so "R&D" is escaped and "Supply & demand" is not.
#
# Parentheses and "!" are left alone on purpose. A link or an image needs
# its square brackets, and those are gone.
_MARKDOWN_MARKUP_RE = re.compile(r"[\\`*_{}\[\]<>#|~$]|&(?=[#A-Za-z])")

# What is markup only where a block can begin: a bullet or a rule ("-",
# "+"), a setext underline ("="), and the delimiter of a numbered item.
_MARKDOWN_BLOCK_START_RE = re.compile(r"^(?:(?=[-+=])|(\d{1,9})(?=[.)]))")


# The name of a credential parameter, where a separator follows it. The
# redactor rewrites "token=VALUE" wherever it finds it, taking the value up
# to the next delimiter - and an escaping backslash is not a delimiter. A
# backslash between the name and its separator is one, in effect: with it
# there the pattern has nothing to match, and "\=" still displays as "=".
_CREDENTIAL_NAME_RE = re.compile(r"(?i)(?:token|sesskey)(?=[=%])")

# The redaction marker, escaped: three asterisks that display as three
# asterisks rather than opening emphasis or drawing a rule.
_REDACTED_LITERAL = "".join("\\" + char for char in REDACTED)

# GitHub's renderer keeps a fence's length in eight bits, so a fence
# longer than this is read as this long, and a run of this many of its
# characters in the text closes it.
_MAX_FENCE = 255


def _shown(value: Any) -> str:
    """Return *value* as text that may be shown: no credential, no controls.

    Redacted on both sides of the stripping, because each can undo the
    other (see :func:`worsaga.models.plain_text`), and with any lone
    surrogate escaped, since a pack is written as UTF-8.
    """
    text = "" if value is None else str(value)
    text = redact_text(strip_control_sequences(redact_text(text)))
    return encodable_text(text)


def markdown_literal(value: Any, *, block_start: bool = False) -> str:
    """Return *value* as one line of Markdown that renders as itself.

    Credentials are redacted first. The text is then flattened to a single
    line, with control sequences removed: a line break is how text placed
    in a heading or a table cell would start a block of its own. Then
    every character Markdown would read as markup is backslash-escaped,
    which CommonMark defines for all ASCII punctuation, so the result
    displays as exactly the characters that went in and nothing in it is a
    tag, a link, an image, or emphasis.

    The result is also something no later redaction pass changes. A pack
    is redacted again as a whole, again when it is printed, and again on
    its way out of the MCP server, and a pass that rewrites part of an
    escaped line removes escapes with it. That is checked rather than
    assumed: text the redactor would still alter after all this is not
    shown at all.

    Pass ``block_start=True`` where the text opens a block (a list item),
    so that a leading ``-``, ``+``, ``=`` or ``1.`` is escaped too. Midway
    through a line those are ordinary characters and are left readable.

    A bare address stays a bare address (see the module docstring).
    """
    text = " ".join(_shown(value).split())
    text = _MARKDOWN_MARKUP_RE.sub(r"\\\g<0>", text)
    text = _CREDENTIAL_NAME_RE.sub(r"\g<0>\\", text)
    if block_start:
        text = _MARKDOWN_BLOCK_START_RE.sub(r"\1\\", text)
    if redact_text(text) != text:
        return _REDACTED_LITERAL
    return text


def _longest_run(text: str, char: str) -> int:
    """Return the length of the longest run of *char* in *text*."""
    return max(
        (len(run) for run in re.findall(re.escape(char) + "+", text)), default=0,
    )


def fenced_block(text: str) -> list[str]:
    """Return the lines of a code fence holding *text*, which cannot end it.

    Inside a fence nothing is markup: no HTML, no link, no image, no
    heading. The one thing that ends a fence is a line of at least as many
    of its own character as opened it, so the fence used here is one
    longer than the longest run of that character anywhere in *text* (and
    never shorter than three). No line of *text* can then be a closing
    fence, whatever it contains.

    A fence is made of backticks or of tildes, and whichever gives the
    shorter fence is used, backticks when it makes no difference. That
    matters past tidiness: a fence has a longest length a renderer will
    honour (:data:`_MAX_FENCE`), so a page holding a run of that many
    backticks cannot be fenced in backticks at all. If it holds as long a
    run of tildes as well, the runs of one of them are broken with a space
    every so often - the only case in which page text is altered, and
    there is no reading such a page would have survived anyway.

    The info string is the pack's own (``text``), so the content cannot
    choose a language for a viewer to highlight, render, or run.
    """
    text = _shown(text)
    backticks, tildes = _longest_run(text, "`"), _longest_run(text, "~")
    # Compared as fence lengths, which have a floor of three: a page with
    # two backticks and no tildes is as short either way.
    if max(3, backticks + 1) <= max(3, tildes + 1):
        char, longest = "`", backticks
    else:
        char, longest = "~", tildes
    if longest >= _MAX_FENCE:
        keep = _MAX_FENCE - 1
        text = re.sub(
            re.escape(char) + "{%d,}" % _MAX_FENCE,
            lambda run: " ".join(
                run.group()[start:start + keep]
                for start in range(0, len(run.group()), keep)
            ),
            text,
        )
        longest = keep
    fence = char * max(3, longest + 1)
    return [f"{fence}text", *text.split("\n"), fence]


def study_pack_filename(course_label: str, week: int | str) -> str:
    """Return a filesystem-safe study pack filename."""
    # Made fit to be shown first - redacted, stripped, redacted again. The
    # name sanitiser turns what it does not allow into underscores, after
    # which "?token=VALUE" is "_token_VALUE", which no rule recognises,
    # and the parameters of an escape sequence would be spelt out.
    week_part = _sanitize_filename(fit_to_leave(str(week)), fallback="week")
    course_part = _sanitize_filename(
        fit_to_leave(str(course_label)), fallback="course",
    )
    return f"{course_part}-week-{week_part}-study-pack.md"


#: The rights line every pack carries. A pack is a verbatim reproduction
#: of a week's course materials, and the one place a reader is guaranteed
#: to see it is the top of the file they are about to keep, copy, or send
#: to somebody else.
PACK_RIGHTS_NOTICE = (
    "Personal study material. Source materials retain their original "
    "rights; do not redistribute without permission."
)


def provenance_header(
    *,
    site_url: str,
    course_label: str,
    week: int | str,
    generated_at: int,
) -> list[str]:
    """Return the Markdown lines a study pack opens with.

    Says what produced the file (Worsaga, at a stated version), where the
    content came from (the Moodle site, the course, the week), when it was
    generated — UTC, ISO 8601, so a pack found on a shared machine a year
    later is still unambiguous — and what may be done with it.

    It comes before the title deliberately. A pack is normally read from
    the top, and the parts most likely to be excerpted are further down,
    so the rights notice goes where an excerpt has to start from.

    The three values are escaped (:func:`markdown_literal`): the course
    label is a name a Moodle site chose, and the week is whatever the
    caller asked for.
    """
    from worsaga import __version__

    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(generated_at))
    source = markdown_literal(site_url) or "an unrecorded Moodle site"
    return [
        f"> Generated by Worsaga {__version__} on {stamp}.",
        f"> Source: {source} - {markdown_literal(course_label)}, "
        f"week {markdown_literal(week)}.",
        f"> {PACK_RIGHTS_NOTICE}",
        "",
    ]


def build_study_pack(
    client: "MoodleClient",
    course_id: int,
    week: int | str,
    *,
    sections: list[dict] | None = None,
    max_files: int = MAX_PACK_FILES,
    on_file: Callable[[str], None] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Build a Markdown study pack for one course week.

    Parameters
    ----------
    client : MoodleClient
        Used to fetch course contents (when *sections* is None) and to
        download each selected file in memory.
    course_id : int
        The Moodle course ID.
    week : int | str
        Week number or a name query (e.g. ``"revision"``).
    sections : list[dict], optional
        Pre-fetched course sections (fetched when None).
    max_files : int
        Cap on files downloaded for the pack.
    on_file : callable, optional
        Invoked as ``on_file(filename)`` before each download, for CLI
        progress reporting.
    now : int, optional
        Unix timestamp for the generation date (defaults to wall time).

    Returns
    -------
    dict
        ``markdown`` plus ``course_id``, ``course_shortname``,
        ``course_fullname``, ``week``, ``section_name``,
        ``section_type``, ``summary_method``, ``bullets``, ``files``
        (name/size/pages per included file), ``generated_at`` (the Unix
        timestamp in the markdown's provenance header),
        ``suggested_filename``, and ``warnings``.

    Raises
    ------
    WeekNotFoundError
        When *week* matches no section in the course. A section that
        matches but has no downloadable materials is a valid empty state
        and yields a coherent pack without raising.
    """
    generated_at = int(time.time()) if now is None else int(now)

    course_shortname = ""
    course_fullname = ""
    for course in client.get_courses():
        if course.get("id") == course_id:
            course_shortname = str(course.get("shortname", ""))
            course_fullname = str(course.get("fullname", ""))
            break

    if sections is None:
        sections = client.get_course_contents(course_id)
    section, section_type, section_name = find_best_section(sections, week)
    if section is None:
        raise WeekNotFoundError(
            week,
            available_sections=[
                plain_text(name) for name in section_names(sections)
            ],
            course_label=plain_text(course_shortname) or str(course_id),
        )

    warnings: list[str] = []
    file_texts: list[tuple[str, str]] = []
    extracted: list[dict[str, Any]] = []

    files = []
    if section and section.get("modules"):
        # Enumerate everything supported (uncapped), then apply this
        # pack's cap loudly so the warning states the exact total.
        all_files = get_downloadable_files(
            section["modules"], max_files=None,
        )
        if len(all_files) > max_files:
            warnings.append(
                f"Including the first {max_files} of {len(all_files)} "
                "supported files in this section."
            )
        files = all_files[:max_files]
    for finfo in files:
        url = finfo.get("fileurl", "")
        name = finfo.get("filename", "")
        if not url or not name:
            continue
        # The name as it is shown: in the progress line, in warnings, and
        # in the returned metadata. Extraction is still handed the name
        # Moodle sent, and reports back under the same cleaned spelling.
        shown = plain_text(name)
        if on_file is not None:
            on_file(shown)
        try:
            data = client.download_file(url)
        except DownloadError as exc:
            warnings.append(f"Skipped {shown}: {exc}")
            continue
        if not data:
            warnings.append(f"Skipped {shown}: empty download")
            continue
        result = extract_file_structured(
            data, name, max_chars=MAX_TEXT_PER_FILE, clean=True,
        )
        result["file_size"] = finfo.get("filesize", 0)
        result["module_name"] = finfo.get("module_name", "")
        extracted.append(result)
        for warning in result.get("warnings", []):
            warnings.append(f"{shown}: {warning}")
        text = "\n".join(
            page.get("text", "") for page in result.get("pages", [])
        ).strip()
        if text:
            file_texts.append((name, text))

    summary = build_summary(file_texts, section_type=section_type)

    # Names as Moodle's web service sends them are HTML-flavoured: a bare
    # ampersand arrives as "&amp;" and a name can carry markup. They are
    # reduced to plain text first and escaped for Markdown second, so the
    # pack shows the name a student sees on the course page.
    course_label = clean_text(course_shortname) or str(course_id)
    title_week = f"Week {week}" if str(week).isdigit() else str(week).title()
    site_url = str(getattr(client, "base_url", "") or "")

    lines: list[str] = provenance_header(
        site_url=site_url,
        course_label=course_label,
        week=week,
        generated_at=generated_at,
    )
    # ASCII separator: --stdout prints this straight to a console, and a
    # Windows cp1252 terminal renders an em dash as a replacement
    # character.
    lines.append(
        f"# {markdown_literal(course_label)}: {markdown_literal(title_week)}"
        f" - {markdown_literal(clean_text(section_name)) or 'Untitled'}"
    )
    lines.append("")
    fullname_text = markdown_literal(clean_text(course_fullname))
    if fullname_text:
        lines.append(f'From the Moodle course "{fullname_text}".')
        lines.append("")
    lines.append("## Study notes")
    lines.append("")
    for bullet in summary["bullets"]:
        lines.append(f"- {markdown_literal(bullet, block_start=True)}")
    lines.append("")
    lines.append(f"_Notes built deterministically ({summary['method']})._")
    lines.append("")
    lines.append("## Materials")
    lines.append("")
    if extracted:
        lines.append("| File | Size | Pages |")
        lines.append("| --- | --- | --- |")
        for result in extracted:
            file_name = markdown_literal(result.get("filename", ""))
            lines.append(
                f"| {file_name} "
                f"| {_format_size(result.get('file_size', 0))} "
                f"| {len(result.get('pages', []))} |"
            )
    else:
        lines.append("_No downloadable materials in this section._")
    lines.append("")

    for result in extracted:
        pages = result.get("pages", [])
        if not any(str(page.get("text", "")).strip() for page in pages):
            continue
        heading = markdown_literal(result.get("filename", ""))
        lines.append(f"## {heading or 'Unnamed file'}")
        lines.append("")
        label = _page_label(str(result.get("file_type", "")))
        for page in pages:
            # The page's words as extracted, in a fence. Not the
            # extractor's Markdown rendering of them: that invents a
            # heading and list items out of the very text that must not
            # be able to introduce any.
            body = str(page.get("text") or "").strip()
            if not body:
                continue
            if len(pages) > 1:
                lines.append(f"### {label} {int(page.get('page', 0))}")
                lines.append("")
            lines.extend(fenced_block(body))
            lines.append("")

    markdown = "\n".join(lines).rstrip() + "\n"

    # Sanitize the whole response, not just the markdown: course names,
    # bullets, file names, and warnings all originate from Moodle data
    # and pass through the same redaction as the cache boundary.
    #
    # The metadata is not Markdown, so it is not escaped, but it is printed
    # and returned like any other record: no field leaves with a control
    # sequence in it, and none with a lone surrogate, which the MCP layer
    # cannot encode - it failed on one after the pack had been saved.
    return sanitize_payload({
        "course_id": course_id,
        "course_shortname": _field(course_shortname),
        "course_fullname": _field(course_fullname),
        "week": _field(week) if isinstance(week, str) else week,
        "section_name": _field(section_name),
        "section_type": section_type,
        "summary_method": summary["method"],
        "bullets": [_field(bullet) for bullet in summary["bullets"]],
        "files": [
            {
                "file_name": _field(result.get("filename", "")),
                "file_size": result.get("file_size", 0),
                "page_count": len(result.get("pages", [])),
            }
            for result in extracted
        ],
        "markdown": markdown,
        "generated_at": generated_at,
        "suggested_filename": study_pack_filename(course_label, week),
        "warnings": [_field(warning) for warning in warnings],
    })


def _field(value: Any) -> str:
    """Return *value* as a field of a pack's metadata: shown, and writable."""
    return encodable_text(plain_text(value))


def write_study_pack(
    markdown: str,
    dest_dir: str | Path,
    filename: str,
) -> Path:
    """Write *markdown* into *dest_dir* and return the path.

    The destination name is collision-safe: an existing file is never
    overwritten — a numeric suffix is added instead. Content is always
    written UTF-8 so packs are portable regardless of the platform's
    legacy default encoding. The reserved file is owner-only from
    creation (a study pack contains a week's course material verbatim),
    and a directory created here is owner-only too.

    The reservation claims the *name*; the content then goes through
    :func:`worsaga.secureio.write_private_file`, which refuses a
    destination that is no longer a regular file and replaces it by
    rename. Reopening the reserved path by name to write into it would
    have followed a symbolic link swapped in after the reservation.
    """
    # Made writable before anything is reserved. A name Moodle sent can
    # hold a lone surrogate, which cannot be encoded, and finding that out
    # after the reservation left an empty file behind.
    markdown = encodable_text(markdown)
    dest = Path(dest_dir)
    ensure_private_dir(dest)
    path = _reserve_path(
        dest / _sanitize_filename(filename, fallback="study-pack.md")
    )
    try:
        write_private_file(path, markdown)
    except BaseException:
        # Whatever went wrong, the reservation is not a study pack.
        path.unlink(missing_ok=True)
        raise
    return path


__all__ = [
    "MAX_PACK_FILES",
    "PACK_RIGHTS_NOTICE",
    "build_study_pack",
    "fenced_block",
    "markdown_literal",
    "provenance_header",
    "study_pack_filename",
    "write_study_pack",
]
