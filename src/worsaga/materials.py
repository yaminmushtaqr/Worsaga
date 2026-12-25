"""Course content traversal, material discovery, and authenticated download.

Navigates Moodle course sections/modules and extracts structured,
agent-friendly metadata for downloadable files and resources.
Provides selection helpers and an authenticated download path that
keeps tokens out of returned metadata.

All operations are read-only — no Moodle writes.
"""

from __future__ import annotations

import hashlib
import os
import re
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING

from worsaga.cache import sanitize_key, without_link_revision
from worsaga.client import DownloadError
from worsaga.config import default_downloads_dir
from worsaga.extraction import (
    MAX_TEXT_PER_FILE,
    SUPPORTED_EXTENSIONS,
    extract_file_structured,
    routing_extension,
)
from worsaga.models import (
    clean_text,
    course_module_file_record,
    course_module_record,
    course_section_record,
)
from worsaga.redact import (
    MAX_SERVER_TEXT_CHARS,
    decoded_readings,
    fit_to_leave,
    redact_server_text,
    redact_url,
)
from worsaga.secureio import (
    ensure_private_dir,
    open_new_private_file,
    open_private_temp,
)

if TYPE_CHECKING:
    from worsaga.client import MoodleClient


class MaterialSelectionError(ValueError):
    """Raised when material selection fails (no match or ambiguous).

    Attributes
    ----------
    candidates : list[dict]
        Matching material records (empty if nothing matched).
    code : str
        ``no_materials`` (there was nothing to choose from),
        ``material_not_found`` (nothing by that name, or no such index)
        or ``material_ambiguous`` (several, and no index given).
    """

    def __init__(
        self, message: str, candidates: list[dict] | None = None,
        *, code: str = "material_not_found",
    ):
        super().__init__(message)
        self.candidates = candidates or []
        self.code = code


class FileRecordError(ValueError):
    """A course's contents listed a file record Moodle did not send intact."""


def _named(value: object) -> bool:
    """Return True when *value* is text with something in it besides spaces.

    A file record's type, and a file's name, said as "" say no more than
    leaving them out does.
    """
    return isinstance(value, str) and bool(value.strip())


# ── Week / section matching ──────────────────────────────────────

_WEEK_PATTERNS = [
    re.compile(r"\bweek\s*0*(\d+)\b", re.IGNORECASE),
    re.compile(r"\bwk\s*0*(\d+)\b", re.IGNORECASE),
    re.compile(r"\btopic\s*0*(\d+)\b", re.IGNORECASE),
    re.compile(r"\bsession\s*0*(\d+)\b", re.IGNORECASE),
    re.compile(r"\blecture\s*0*(\d+)\b", re.IGNORECASE),
]


#: A section that holds several weeks: "Weeks 3-5", "Week 3/4", "Weeks 3
#: and 4". After the singular a spaced dash is not a range, because it is
#: how a title is set off ("Week 3 - 4 theories of the firm").
_WEEK_RANGE_RE = re.compile(
    r"\bweeks\s*0*(\d{1,2})\s*(-|\u2013|to|&|and|/|,)\s*0*(\d{1,2})\b"
    r"|\b(?:week|wk)\s*0*(\d{1,2})(-|\u2013|/|\s*&\s*|\s+and\s+)0*(\d{1,2})\b",
    re.IGNORECASE,
)

#: What joins two weeks named one by one, rather than the ends of a range.
_WEEK_LIST_JOINS = frozenset({"&", "and", "/", ","})


def extract_week_number(section_name: str) -> int | None:
    """Extract a week/topic number from a section name, or None."""
    for pattern in _WEEK_PATTERNS:
        m = pattern.search(section_name)
        if m:
            return int(m.group(1))
    return None


def names_week(section_name: str, week: int) -> bool:
    """Return True when *section_name* says it is about *week*.

    The first number the name gives as a week, topic, session or lecture,
    or any week of the several it says it holds.
    """
    if extract_week_number(section_name) == week:
        return True
    found = _WEEK_RANGE_RE.search(section_name)
    if found is None:
        return False
    first, join, last = (found.group(i) or found.group(i + 3) for i in (1, 2, 3))
    if join.strip().lower() in _WEEK_LIST_JOINS:
        return week in (int(first), int(last))
    return int(first) <= week <= int(last)


def shown_name(item: dict) -> str:
    """Return a section's or module's name as its course page shows it.

    Moodle's web service sends names as HTML: "Supply & demand" arrives
    as ``Supply &amp; demand``. Listed as sent, the name on the screen was
    not the name in the course, and neither spelling found the other.
    """
    return clean_text(item.get("name"))


def name_contains(item: dict, needle: str) -> bool:
    """Whether a section's or module's name holds *needle*, in any case.

    Asked of the name as it is shown, and of the name as Moodle sent it,
    so a query copied from either is found.
    """
    needle = needle.lower()
    return (
        needle in shown_name(item).lower()
        or needle in str(item.get("name") or "").lower()
    )


def match_section(section: dict, query: int | str) -> bool:
    """Test whether *section* matches a week-like query.

    Parameters
    ----------
    section : dict
        A Moodle section dict (from ``core_course_get_contents``).
    query : int | str
        * ``int`` or numeric ``str`` — matches a week/topic number extracted
          from the section name.
        * non-numeric ``str`` — case-insensitive substring match on the
          section name.

    Notes
    -----
    For numeric queries we intentionally do *not* match Moodle's raw
    ``section`` index. In real courses those indices often represent layout
    order rather than teaching week, which can make ``week=1`` pull unrelated
    sections like "Using Generative AI" simply because they sit in slot 1.
    """
    if isinstance(query, str):
        stripped = query.strip()
        if not stripped:
            return False
        try:
            query = int(stripped)
        except ValueError:
            return name_contains(section, stripped)

    return names_week(shown_name(section), query)


# ── Material record builder ──────────────────────────────────────


def _build_material(
    course_id: int,
    section: dict,
    module: dict,
    file_info: dict | None = None,
    *,
    base_url: str = "",
) -> dict:
    """Build one structured material record.

    If *file_info* is provided the record describes a specific file
    inside a module's ``contents`` array.  Otherwise it describes the
    module itself (e.g. a URL resource with no file list).

    When *base_url* is given, a ``view_url`` key is added pointing to
    the human-readable Moodle page for the module.
    """
    module_id = module.get("id", 0)

    if file_info:
        file_name, dedupe_key = _listed_name_and_key(module_id, file_info)
        file_url = file_info.get("fileurl", "")
        file_size = file_info.get("filesize", 0)
        mime_type = file_info.get("mimetype", "")
        time_modified = file_info.get("timemodified", 0)
    else:
        file_name = ""
        file_url = module.get("url", "")
        file_size = 0
        mime_type = ""
        time_modified = module.get("added", 0)
        dedupe_key = _listed_key(
            f"{module_id}::{_token_free_url_key(file_url)}"
        )

    record = {
        "course_id": course_id,
        "section_id": section.get("id", 0),
        "section_name": shown_name(section),
        "section_num": section.get("section", 0),
        "module_id": module_id,
        "module_name": shown_name(module),
        "module_type": module.get("modname", ""),
        "file_name": file_name,
        "file_url": file_url,
        "file_size": file_size,
        "mime_type": mime_type,
        "time_modified": time_modified,
        "dedupe_key": dedupe_key,
    }

    if base_url:
        modname = module.get("modname", "")
        record["view_url"] = (
            f"{base_url}/mod/{modname}/view.php?id={module_id}"
        )

    site_name = file_info.get("filename") if file_info else None
    if isinstance(site_name, str) and site_name != file_name:
        # The listing withheld the name the site gave the file; keep it
        # beside the record for picking the file by, and nowhere else.
        record = _Material(record)
        record.site_names = (site_name,)
    return record


class _Material(dict):
    """A material record whose file goes by a name its listing withheld.

    A plain record in everything that is seen: the name the site gave
    the file is an attribute, not a key, so no listing, JSON output,
    cache row or ``repr`` carries it, and a listing's copy of the record
    (built key by key) does not keep it. :func:`select_material` reads
    it, so that someone who saw the file on the course page can still
    ask for it by that name.
    """

    __slots__ = ("site_names",)


#: The parameters whose value is a Moodle credential: the two its file
#: URLs take, and the two its own pages put in links.
_CREDENTIAL_NAMES = frozenset({"token", "wstoken", "access_token", "sesskey"})


def _names_a_credential(name: str) -> bool:
    """Whether a parameter called *name* is one of Moodle's credentials.

    One of :data:`_CREDENTIAL_NAMES` exactly, in any case. Not "any name
    ending in ``token``", which this once was: ``pageToken`` and
    ``nextToken`` are how a paginated link says which page it is, so two
    different links lost what told them apart, got one key, and the
    second was dropped from the listing. Every other parameter is part
    of the link. If its value is a credential all the same, that is
    struck where the key is printed and where it is stored, like any
    other text.

    The name is read at every depth of percent-encoding, because
    ``%74oken`` is the same parameter to whoever receives it. One still
    changing when the reader stops, or too long to be read at all, is
    counted as a credential: nothing can be said for it.
    """
    if len(name) > MAX_SERVER_TEXT_CHARS:
        return True
    readings, settled = decoded_readings(name, plus=True)
    return not settled or any(
        reading.strip().lower() in _CREDENTIAL_NAMES for reading in readings
    )


def _holds_a_named_credential(text: str) -> bool:
    """Whether any ``name=value`` piece of *text* is named as a credential.

    For the parts of a URL the query parser does not take apart: path
    parameters, a fragment, and whatever follows a ``;`` in an authority.
    A ``?`` begins a piece too, because a fragment can hold a query of
    its own: a page routed by its fragment reads ``#/callback?name=value``
    the way a server reads a query string, and without the split the
    name read here would be ``/callback?name``.
    """
    return any(
        _names_a_credential(piece.partition("=")[0])
        for piece in re.split(r"[&;?]", text)
        if "=" in piece
    )


def _opaque_url_key(raw: str) -> str:
    """Return a short stand-in for a URL no part of which can be kept.

    Derived from the URL, so the same link always gets the same key and
    two different links get different ones; not reversible, so the key
    says nothing about what the link held.
    """
    digest = hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()
    return f"~{digest[:16]}"


def _token_free_url_key(url: str) -> str:
    """Return a stable URL-derived key that carries no credential parameter.

    Normally the path and what is left of the query once every parameter
    :func:`_names_a_credential` recognises has been dropped. An ordinary
    link keeps exactly the key it has always had.

    A URL with neither — a link to a bare site root, which is an ordinary
    thing for a "URL" activity to point at — has to be keyed by something
    else. It used to be the URL as given, on the reasoning that there was
    nothing in it to strip. But "no path, and no query once the token is
    dropped" is also exactly what ``https://host?token=…`` looks like, so
    the one case that fell back to the raw URL was the one whose whole
    content was the credential — and this key is stored, compared across
    syncs, and replayed in change records.

    So the raw URL is kept only when it is safe as it stands: nothing
    was left out of it on the way here, it has no user-info, and the
    server-text scrub would not touch it. That is every ordinary root
    link, a fragment and all, byte for byte. Otherwise as much of the
    front of it as is safe is kept — the scheme and host, when they are
    — followed by :func:`_opaque_url_key`, so two links that differ only
    in what had to be left out are still two links.

    Once a credential has been left out, the URL as given is never the
    answer, whatever the scrub makes of it. The scrub looks for a
    narrower set of spellings than the reading that found the
    credential, so asking it whether the whole link was safe to hand
    back was asking the wrong judge: ``?token%20=…`` passed. What is
    kept then is put together from the parsed pieces instead.

    Never raises. This runs for every link in a course, and one a
    lecturer mistyped must not end the listing for all of them; the
    parser's own complaint is also the wrong thing to repeat, because it
    can quote the authority it rejected. A link that cannot be read at all
    gets the opaque key alone.
    """
    raw = str(url or "")
    try:
        return _url_key(raw)
    except ValueError:
        return _opaque_url_key(raw)


def _url_key(raw: str) -> str:
    """:func:`_token_free_url_key`, for a URL the parser accepts."""
    parsed = urllib.parse.urlparse(raw)
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    wanted = [(key, value) for key, value in pairs if not _names_a_credential(key)]
    key = urllib.parse.urlunparse(
        ("", "", parsed.path, "", urllib.parse.urlencode(wanted), ""),
    )
    if key:
        return key

    host = parsed.netloc.rpartition("@")[2]
    left_out = (
        len(wanted) != len(pairs)
        or "@" in parsed.netloc
        or _holds_a_named_credential(parsed.params)
        or _holds_a_named_credential(parsed.fragment)
        or _holds_a_named_credential(host.partition(";")[2])
    )
    if left_out:
        # From the parsed pieces, never by cutting the raw text: the
        # parser drops a tab or a newline from an authority, and then
        # the authority it reports is not a substring of what was given.
        front = host.partition(";")[0]
        if front:
            front = f"{parsed.scheme}://{front}" if parsed.scheme else f"//{front}"
        candidates = (front, "")
    else:
        candidates = (raw, re.split(r"[;?#]", raw, maxsplit=1)[0], "")
    for kept in candidates:
        if redact_server_text(kept, withheld="") == kept:
            break
    if kept == raw and not left_out:
        return raw
    return f"{kept}{_opaque_url_key(raw)}"


def _dedupe_location_key(file_info: dict) -> str:
    """Return the file location component used for material dedupe.

    Where the file is, not which save of its activity the link came from
    (:func:`worsaga.cache.without_link_revision`).
    """
    file_url = without_link_revision(str(file_info.get("fileurl") or ""))
    filepath = file_info.get("filepath", "")
    return "|".join(
        part for part in (str(filepath or ""), _token_free_url_key(file_url))
        if part
    )


def _hides_a_credential(text: str) -> bool:
    """Whether *text* holds a credential that only shows once it is decoded.

    The one case nothing further out can mend. A credential spelled out
    as written is struck where it stands by whatever prints or stores
    the text, and the rest of the text survives. One behind
    percent-escapes has no span to strike, so the only safe thing to do
    with the text is not to hand it on, and that has to be decided here,
    where the text is still one known field and not part of a page of
    output.
    """
    return bool(text) and not redact_server_text(text, withheld="")


def _listed_key(key: str) -> str:
    """Return a ``dedupe_key`` as a record may carry it.

    As built, byte for byte, unless it hides a credential behind
    percent-escapes (:func:`_hides_a_credential`). Then it goes through
    :func:`worsaga.cache.sanitize_key`, the mapping the stores file rows
    under: the module id stays in front, the words after it are withheld,
    and a short digest of those words as built stands in for them, so
    two such files are still two. Prefixing that result with a course
    id, which is how the sync cache and the text index key a file, gives
    a string that mapping leaves alone, so what a listing shows is what
    the row is filed under.

    Every other key is left exactly as it was built, including one that
    shows a credential as written. Whatever prints or stores such a key
    strikes the credential where it stands — the stores with this same
    mapping, when they file the row under ``course:key`` — so there is
    nothing for a listing to mend. Cleaning it here as well would land
    on the same row, because the leading ids stay outside the digest,
    but a listing would show a digest where the key as built was enough.
    """
    return sanitize_key(key) if _hides_a_credential(key) else key


def listed_file_name(name: object) -> object:
    """Return a file name the server chose, as a listing may carry it.

    Replaced only when it hides a credential behind percent-escapes
    (:func:`_hides_a_credential`), by :func:`_repeatable_file_name`: the
    same name the file is saved under, which keeps a plain extension so
    the file is still recognised for what it is. Every other name, text
    or not, comes back exactly as given (:func:`_listed_name_and_key`
    says why).

    The one rule for every place a course file's name is listed: the
    material records and the course map, the files a summary or a study
    pack reads, and the raw course contents.
    """
    if isinstance(name, str) and _hides_a_credential(name):
        return _repeatable_file_name(name, fallback="download")
    return name


def listed_link(url: object) -> object:
    """Return a link the server chose, as a raw listing may carry it.

    Empty when it hides a credential behind percent-escapes, which is
    what :func:`worsaga.redact.redact_url` makes of such a link: there
    is no span of it to strike, and no link is a better answer than one
    that hands a credential to whoever follows it. A file's link holds
    its name, percent-encoded once more, so a name that had to be
    replaced is in its link too. Every other link comes back exactly as
    given, and a credential written out in it is struck where it is
    printed, like any other text.
    """
    if isinstance(url, str) and _hides_a_credential(url):
        return ""
    return url


def _listed_name_and_key(module_id: object, file_info: dict) -> tuple[object, str]:
    """Return a file's ``(file_name, dedupe_key)`` as a record may carry them.

    Both are text the server chose, and both leave here in every
    listing. The key is built from the name as the server gave it and
    then passed through :func:`_listed_key`, so a file whose name cannot
    be shown still has an identity of its own.

    The name goes through :func:`listed_file_name`, which replaces it
    only when it hides a credential behind percent-escapes. A name that
    merely shows something credential-shaped as written
    (``lexer_token=int.txt`` is a file name) is left exactly as built,
    for two reasons. There is nothing here to mend: whatever prints or
    stores the name strikes the credential where it stands, and the
    file saved and the text extracted under it keep their extension
    (:func:`_repeatable_file_name`). And the name as built is part of
    the fingerprint the search index compares a file by
    (:func:`worsaga.textindex.material_fingerprint`), so rewriting it
    here would make every such file already indexed look changed, to be
    downloaded and indexed again with nothing changed on the site.
    """
    name = file_info.get("filename", "")
    key = _listed_key(f"{module_id}:{name}:{_dedupe_location_key(file_info)}")
    return listed_file_name(name), key


# ── Extraction helpers ───────────────────────────────────────────


def extract_materials(
    sections: list[dict],
    course_id: int,
    *,
    base_url: str = "",
    dedupe: bool = True,
    whole_course: bool = False,
) -> list[dict]:
    """Extract material records from Moodle course sections.

    Parameters
    ----------
    sections : list[dict]
        Raw sections from ``core_course_get_contents``.
    course_id : int
        Included in every record for cross-course context.
    base_url : str
        Moodle site root (e.g. ``https://moodle.example.com``).
        When provided, each record includes a ``view_url`` pointing
        to the human-readable module page.
    dedupe : bool
        Suppress duplicates sharing the same ``dedupe_key``.
    whole_course : bool
        The caller takes the records as everything the course holds, so
        a file it held before and does not find now was withdrawn: the
        search index and a sync. A file record with a blank name is then
        refused too (see Raises). Fetching one file names such a file
        after its module instead (:func:`download_material`).

    Returns
    -------
    list[dict]
        Material records in section order.

    Raises
    ------
    FileRecordError
        When a file record has no ``type`` or ``filename``, both of which
        Moodle's own reply definition requires of every one. Such a record
        was left out as though it were a kind of entry not read here, and
        a file left out of a course's listing reads as a file withdrawn:
        the search index deleted its copy and a sync recorded it removed.
        The whole course is refused instead, so nothing is decided from it.
        A blank type is refused the same way. With *whole_course*, so is a
        blank name on a record of type ``file``, which a file Moodle
        stores always has: the file read under a key without its name,
        the copy kept under its name was deleted as withdrawn. A link's
        or a page body's name is left as sent, because a link named in
        nothing but characters a file name cannot hold reaches here as
        ""; refusing it would refuse the course on every run.
    """
    materials: list[dict] = []
    seen: set[str] = set()

    for section in sections:
        for module in section.get("modules", []):
            contents = module.get("contents", [])

            if contents:
                for file_info in contents:
                    if not (
                        isinstance(file_info, dict)
                        and _named(file_info.get("type"))
                        and isinstance(file_info.get("filename"), str)
                        and (
                            not whole_course
                            or file_info["type"] != "file"
                            or _named(file_info["filename"])
                        )
                    ):
                        raise FileRecordError(
                            "the reply listed a file with no type or no file "
                            "name, so the course's contents were not read"
                        )
                    # Moodle contents can be type "file", "url", or "content".
                    # We want files and URL entries, not raw HTML bodies.
                    if file_info["type"] not in ("file", "url"):
                        continue

                    record = _build_material(
                        course_id, section, module, file_info,
                        base_url=base_url,
                    )

                    if dedupe and record["dedupe_key"] in seen:
                        continue
                    seen.add(record["dedupe_key"])
                    materials.append(record)

            elif module.get("modname", "") in ("url", "page"):
                # Module has no contents array but is itself a link or page.
                record = _build_material(
                    course_id, section, module,
                    base_url=base_url,
                )

                if dedupe and record["dedupe_key"] in seen:
                    continue
                seen.add(record["dedupe_key"])
                materials.append(record)

    return materials


def build_course_contents(
    sections: list[dict],
    course_id: int,
    *,
    base_url: str = "",
) -> list[dict]:
    """Build a compact, sanitized course-contents map from raw sections.

    Replaces the verbatim ``core_course_get_contents`` payload (full
    inline-styled HTML section summaries, per-file token-bearing
    ``fileurl`` values, and many unused Moodle fields) with a small
    agent-friendly shape: one record per section (id, number, name,
    HTML-stripped plain-text summary) holding one record per module (id,
    name, type, ``view_url``) with a ``files`` list of token-free file
    metadata. File ``dedupe_key`` values match those from
    :func:`extract_materials` / ``get_week_materials`` so the two surfaces
    cross-reference. Raw ``file_url`` values are never included.

    Parameters
    ----------
    sections : list[dict]
        Raw sections from ``core_course_get_contents``.
    course_id : int
        The course the sections belong to (accepted for symmetry with the
        other builders; not embedded per record).
    base_url : str
        Moodle site root. When provided, each module gets a ``view_url``
        pointing to its human-readable page.
    """
    del course_id  # accepted for a stable signature; not embedded per record
    result: list[dict] = []
    for section in sections:
        modules: list[dict] = []
        for module in section.get("modules", []):
            module_id = module.get("id", 0)
            files: list[dict] = []
            for file_info in module.get("contents", []):
                if file_info.get("type", "") != "file":
                    continue
                file_name, dedupe_key = _listed_name_and_key(
                    module_id, file_info,
                )
                files.append(
                    course_module_file_record(
                        file_name=file_name,
                        file_size=file_info.get("filesize", 0),
                        mime_type=file_info.get("mimetype", ""),
                        time_modified=file_info.get("timemodified", 0),
                        dedupe_key=dedupe_key,
                    )
                )
            modname = module.get("modname", "")
            view_url = (
                f"{base_url}/mod/{modname}/view.php?id={module_id}"
                if base_url else ""
            )
            modules.append(
                course_module_record(
                    module_id=module_id,
                    module_name=module.get("name", ""),
                    module_type=modname,
                    view_url=view_url,
                    files=files,
                )
            )
        result.append(
            course_section_record(
                section_id=section.get("id", 0),
                section_num=section.get("section", 0),
                section_name=section.get("name", ""),
                summary=section.get("summary", ""),
                modules=modules,
            )
        )
    return result


def sections_matching_week(sections: list[dict], week: int | str) -> list[dict]:
    """Return the sections whose name matches the *week* query.

    A week is considered "found" when at least one section matches. An
    empty result means the query matched no section at all, which callers
    treat as an explicit week-not-found failure — distinct from a matched
    section that merely has no downloadable files (a valid empty state).
    """
    return [s for s in sections if match_section(s, week)]


def get_section_materials(
    sections: list[dict],
    course_id: int,
    week: int | str,
    *,
    base_url: str = "",
    dedupe: bool = True,
) -> list[dict]:
    """Get materials for sections matching *week*.

    Combines :func:`sections_matching_week` filtering with
    :func:`extract_materials`.
    """
    matching = sections_matching_week(sections, week)
    return extract_materials(matching, course_id, base_url=base_url, dedupe=dedupe)


def search_course_content(
    sections: list[dict],
    query: str,
) -> list[dict]:
    """Search section and module names for *query* (case-insensitive).

    Returns lightweight module-level dicts with section context.
    Useful for agents that need to locate a topic without knowing the
    week number.
    """
    results: list[dict] = []
    seen_ids: set[int] = set()

    for section in sections:
        sec_name = shown_name(section)
        sec_hit = name_contains(section, query)

        for module in section.get("modules", []):
            mod_id = module.get("id", 0)

            if sec_hit or name_contains(module, query):
                if mod_id not in seen_ids:
                    seen_ids.add(mod_id)
                    results.append({
                        "section_name": sec_name,
                        "section_num": section.get("section", 0),
                        "module_id": mod_id,
                        "module_name": shown_name(module),
                        "module_type": module.get("modname", ""),
                        "module_url": redact_url(module.get("url", "")),
                    })

    return results


# ── Selection & download ────────────────────────────────────────


#: Names Win32 resolves to a device rather than a file, whatever the
#: directory. The reservation applies to the part before the first dot, so
#: ``con.pdf`` and ``COM7.txt`` are as reserved as ``CON`` — opening one
#: talks to a console or a serial port instead of creating a file.
_WINDOWS_RESERVED_STEMS = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{digit}" for digit in range(1, 10)}
    | {f"lpt{digit}" for digit in range(1, 10)}
)

#: Win32 also resolves the *superscript* spellings of the digits one, two,
#: and three in a device name: ``COM<superscript one>`` is ``COM1``, and it
#: is as reserved as it. Those characters survive the substitution above,
#: because Python's ``\w`` is Unicode-aware and treats them as word
#: characters, so a stem had to be folded to ASCII digits before being
#: tested rather than after.
#:
#: A translation table keyed by code point: the keys are integers and the
#: values ASCII, so this module holds no non-ASCII literal (see the runtime
#: string guard in the test suite). Only the *test* is folded — the name
#: keeps the character it came with and is neutralised by the prefix.
_SUPERSCRIPT_DIGITS = {0xB9: "1", 0xB2: "2", 0xB3: "3"}


def _sanitize_filename(name: str, *, fallback: str = "download") -> str:
    """Return *name* reduced to a filename that is safe on every platform.

    Everything outside word characters, dots, and hyphens becomes an
    underscore — which already disposes of separators, wildcards, colons,
    and spaces. Three further rules exist because Windows quietly
    disagrees with POSIX about what a filename is, and they are applied
    on **all** platforms: a study pack or a downloaded slide deck built
    on Linux is routinely copied to a Windows machine afterwards, and a
    name that only becomes dangerous on arrival is worse than one that
    was never generated.

    - **Trailing dots are stripped.** Win32 silently discards them, so
      ``report.`` and ``report`` are the same file there — enough for two
      distinct downloads to collide and for one to overwrite the other,
      which the collision-safe reservation in :func:`_reserve_path` could
      not see coming. (Trailing spaces are stripped for the same reason,
      by the substitution above, which has already turned them into
      underscores.)
    - **Reserved device stems are prefixed with an underscore.** ``CON``,
      ``PRN``, ``AUX``, ``NUL``, ``COM1``-``COM9``, and ``LPT1``-``LPT9``
      name devices, case-insensitively and with any extension attached —
      as do the superscript spellings of ``COM1``/``COM2``/``COM3`` and
      ``LPT1``/``LPT2``/``LPT3`` (see :data:`_SUPERSCRIPT_DIGITS`), which
      Win32 folds to the same devices and which survive the substitution
      above as ordinary word characters.
    - **The result is never empty.** ``""``, ``"..."``, and anything else
      that sanitises away to nothing returns *fallback*; an empty string
      would make ``directory / name`` resolve to the directory itself.

    Underscores are deliberately left alone, leading and trailing: they
    are legitimate filename characters and most of the ones here were put
    there by the substitution above.
    """
    # Keep alphanumerics, dots, hyphens, underscores
    cleaned = re.sub(r"[^\w.\-]", "_", str(name or ""))
    cleaned = cleaned.rstrip(".")
    if not cleaned:
        return fallback
    stem = cleaned.split(".", 1)[0].lower().translate(_SUPERSCRIPT_DIGITS)
    if stem in _WINDOWS_RESERVED_STEMS:
        cleaned = f"_{cleaned}"
    return cleaned


#: An extension plain enough to carry over when the rest of a name is
#: withheld: a dot and a few letters or digits.
_PLAIN_SUFFIX_RE = re.compile(r"\.[A-Za-z0-9]{1,10}")


def _repeatable_file_name(file_name: str, *, fallback: str) -> str:
    """Return a server-chosen file name that may be written and repeated.

    The name of a course file is the server's to choose, and it becomes
    two things here: the name of a file on disk, and a field of the
    record handed back. A failure message already scrubs it; a download
    that *worked* used it as it came, so a file named after the token was
    saved under the token, and one hiding it behind percent-escapes went
    out in the record past a boundary that reads literal spellings only.

    A credential in the name as written is struck out in place, and the
    rest of the name still says what it said. One that only shows when
    the name is decoded costs the whole name, which becomes *fallback*.

    Either way a plain extension is carried over, because the extension
    is what picks the parser for the file's contents. Striking a
    parameter's value takes everything up to the end of the name with
    it: ``lexer_token=int.txt``, which is a file a compilers course
    really has, came out as ``lexer_token=***`` and then would not
    extract.
    """
    name = str(file_name or "")
    cleaned = redact_server_text(name, withheld="")
    suffix = os.path.splitext(name)[1]
    if not (
        _PLAIN_SUFFIX_RE.fullmatch(suffix)
        and redact_server_text(suffix, withheld="") == suffix
    ):
        suffix = ""
    if not cleaned:
        return f"{fallback}{suffix}"
    if not cleaned.endswith(suffix):
        return f"{cleaned}{suffix}"
    return cleaned


def material_display_name(material: dict, *, fallback: str = "download") -> str:
    """Return what a progress line may call *material*.

    Its file name, or the module's name when it has none - a name of
    spaces alone is none, as the file is saved and read under the
    module's then (:func:`_named`) - through the same scrub the saved
    file and the returned record get (:func:`_repeatable_file_name`),
    with the same *fallback* for a name that cannot be shown. A line
    printed before the download starts is still a line somebody reads,
    and it used to quote the name exactly as the server sent it.
    """
    name = next(
        (
            each for each in (material.get("file_name"), material.get("module_name"))
            if _named(each)
        ),
        "",
    )
    return _repeatable_file_name(name, fallback=fallback)


def _available_path(path: Path) -> Path:
    """Return a non-existing path by adding a numeric suffix if needed."""
    if not path.exists():
        return path

    stem = path.stem or "download"
    suffix = path.suffix
    parent = path.parent
    counter = 1
    while True:
        candidate = parent / f"{stem}_{counter}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def _reserve_path(path: Path) -> Path:
    """Atomically claim a non-existing destination path.

    Creates the chosen path with ``O_EXCL`` (an empty placeholder that
    the caller later overwrites via ``os.replace``), so two concurrent
    downloads can never both pick the same final name and silently
    overwrite each other.

    The placeholder is created owner-only. Course files and study packs
    are personal academic material, and the placeholder is what a study
    pack is written *into* — before this, the default 0o777 mode left
    both readable (and executable) by every other local user whose umask
    allowed it.
    """
    while True:
        candidate = _available_path(path)
        try:
            fd = open_new_private_file(candidate)
        except FileExistsError:
            continue
        os.close(fd)
        return candidate


def _withheld_names(material: dict) -> tuple[str, ...]:
    """Return the name a file goes by on the site, if its listing withheld it.

    A name that hides a credential is replaced in every listing
    (:func:`listed_file_name`), and with it went the way a person picks
    that file out: by the name they saw on the course page. That name is
    kept from discovery, where the site gave it, beside the record and
    out of its keys (:class:`_Material`), for :func:`select_material` to
    compare against and for nothing else; it is never returned, quoted
    or kept. Not read back out of the file's link: Moodle builds links
    in more than one shape, and a link can carry a name that is not the
    file's.

    Only a name the listing replaced is offered, so every other file is
    matched by its listed names alone, as it always was.
    """
    return getattr(material, "site_names", ())


def select_material(
    materials: list[dict],
    *,
    match: str | None = None,
    index: int | None = None,
) -> dict:
    """Select a single material from a list.

    Parameters
    ----------
    materials : list[dict]
        Material records from :func:`extract_materials` or
        :func:`get_section_materials`.
    match : str, optional
        Case-insensitive substring filter applied to ``file_name`` and
        ``module_name``, and to the name a file has on the site when
        its listing had to withhold it (:func:`_withheld_names`).
        Narrows the candidates before selection.
    index : int, optional
        Zero-based index into the (possibly filtered) list.  When
        provided, selects exactly that entry.

    Returns
    -------
    dict
        A single material record.

    Raises
    ------
    MaterialSelectionError
        If no materials match, or if multiple match without an *index*
        to disambiguate.  The exception's ``.candidates`` attribute
        holds the matching records so callers can present them.
    """
    if not materials:
        raise MaterialSelectionError(
            "No materials available.", [], code="no_materials",
        )

    candidates = materials
    if match:
        needle = match.lower()
        candidates = [
            m for m in candidates
            if needle in m.get("file_name", "").lower()
            or needle in m.get("module_name", "").lower()
            or any(needle in name.lower() for name in _withheld_names(m))
        ]

    if not candidates:
        # What was asked for is quoted back, and it can be the very name
        # a listing withheld: someone who saw it on the course page and
        # typed it in.
        raise MaterialSelectionError(
            f"No materials matching '{redact_server_text(match)}'.",
            [],
        )

    if index is not None:
        if index < 0 or index >= len(candidates):
            raise MaterialSelectionError(
                f"Index {index} out of range (0-{len(candidates) - 1}).",
                candidates,
            )
        return candidates[index]

    if len(candidates) == 1:
        return candidates[0]

    # Multiple matches — ambiguous
    raise MaterialSelectionError(
        f"{len(candidates)} materials match. Use --index to select one, "
        f"or --match to narrow results.",
        candidates,
        code="material_ambiguous",
    )


def strip_file_urls(materials: list[dict]) -> list[dict]:
    """Return copies of material records without raw ``file_url`` values.

    Raw Moodle file URLs require token authentication and are kept out
    of default user-facing JSON and MCP responses. Downloads always go
    through the authenticated download path instead.
    """
    return [
        {key: value for key, value in material.items() if key != "file_url"}
        for material in materials
    ]


def listed_file_urls(materials: list[dict]) -> list[dict]:
    """Return copies of material records with each ``file_url`` as listed.

    For a listing that hands the raw links back on request. A link that
    hides a credential is emptied (:func:`listed_link`); a file whose
    name had to be replaced holds that name in its link, so without this
    the opt-in link gave back what the name was withheld for.
    """
    return [
        {
            key: listed_link(value) if key == "file_url" else value
            for key, value in material.items()
        }
        for material in materials
    ]


#: The fields of Moodle's raw course contents that the listings treat as
#: a file name or a link, by where they sit: on a module, and on one of
#: the entries in its ``contents``.
_RAW_MODULE_FIELDS = {"url": listed_link}
_RAW_FILE_FIELDS = {"filename": listed_file_name, "fileurl": listed_link}


def _with_listed_fields(item: object, rules: dict) -> object:
    """Return a copy of *item* with each field in *rules* passed through it."""
    if not isinstance(item, dict):
        return item
    return {
        key: rules[key](value) if key in rules else value
        for key, value in item.items()
    }


def listed_raw_contents(sections: list) -> list:
    """Return Moodle's course contents as a raw listing may show them.

    The reply as Moodle sent it, with one change: every file name and
    link in it goes through the rule the other listings use
    (:func:`listed_file_name`, :func:`listed_link`). Asking for the raw
    reply asks for its shape, not for a credential every other listing
    of the same course withholds. Copied, never changed in place, and
    anything not shaped like a section, a module or a file entry is
    passed on as it is.
    """
    listed = []
    for section in sections:
        modules = section.get("modules") if isinstance(section, dict) else None
        if not isinstance(modules, list):
            listed.append(section)
            continue
        listed_modules = []
        for module in modules:
            module = _with_listed_fields(module, _RAW_MODULE_FIELDS)
            contents = module.get("contents") if isinstance(module, dict) else None
            if isinstance(contents, list):
                module["contents"] = [
                    _with_listed_fields(entry, _RAW_FILE_FIELDS)
                    for entry in contents
                ]
            listed_modules.append(module)
        listed.append({**section, "modules": listed_modules})
    return listed


#: The links a raw course listing carries: the course image, and the file
#: entries it is listed by.
_RAW_COURSE_FIELDS = {"courseimage": listed_link}


def listed_raw_courses(courses: list) -> list:
    """Return Moodle's enrolled-course list as a raw listing may show it.

    :func:`listed_raw_contents` for the course list: the reply as Moodle
    sent it, with the course image's link and the names and links of its
    ``overviewfiles`` passed through the same rule. A mobile-service
    Moodle builds those links with the token in them. Copied, never
    changed in place, and anything not shaped like a course or a file
    entry is passed on as it is.
    """
    listed = []
    for course in courses:
        course = _with_listed_fields(course, _RAW_COURSE_FIELDS)
        files = course.get("overviewfiles") if isinstance(course, dict) else None
        if isinstance(files, list):
            course["overviewfiles"] = [
                _with_listed_fields(entry, _RAW_FILE_FIELDS) for entry in files
            ]
        listed.append(course)
    return listed


def candidate_summary(material: dict, index: int) -> dict:
    """Return a token-free summary of a material for candidate lists.

    *index* is the caller's position for the material in its candidate
    list (used so UI/JSON output can reference a specific entry by
    number). No token-bearing fields (``file_url`` in particular) are
    included in the returned dict.
    """
    return {
        "index": index,
        "file_name": material.get("file_name", ""),
        "module_name": material.get("module_name", ""),
        "section_name": material.get("section_name", ""),
        "mime_type": material.get("mime_type", ""),
        "file_size": material.get("file_size", 0),
        "view_url": material.get("view_url", ""),
    }


def download_material(
    client: "MoodleClient",
    material: dict,
    *,
    output_dir: str | Path | None = None,
) -> dict:
    """Download a material file using the authenticated client.

    Uses :meth:`MoodleClient.download_file` so the token is appended
    internally and never exposed in the returned metadata.

    Parameters
    ----------
    client : MoodleClient
        Authenticated client instance.
    material : dict
        A material record (from :func:`extract_materials` etc.).
    output_dir : str or Path, optional
        Directory to save the file. Defaults to
        :func:`worsaga.config.default_downloads_dir` — Worsaga's own
        downloads directory, not the process's working directory, so a
        library caller cannot scatter course files across whichever
        directory it happened to be started from.

    Returns
    -------
    dict
        Metadata about the downloaded file — ``local_path``,
        ``file_name``, ``module_name``, ``section_name``,
        ``mime_type``, ``file_size``, ``bytes_written``, and
        ``view_url`` (if available).  **No tokens or authenticated
        URLs are included.**

    Raises
    ------
    DownloadError
        Categorized failure (auth, not_found, network, oversize,
        invalid_url, empty) with a token-free message. Oversize files
        are skipped entirely — no partial file is ever written.
    """
    file_url = material.get("file_url", "")
    if not file_url:
        raise DownloadError(
            "invalid_url", "Material has no file_url - cannot download.",
        )

    # Scrubbed once, before the name becomes a path or a field of the
    # result, and before anything else is done to it. A module's name
    # standing in for a file name (URL-type modules may lack one) is then
    # made fit to leave and flattened into something a file can be
    # called, in that order: flattening turns ``%`` and ``=`` into ``_``,
    # after which an escaped token is no longer anything the scrub can
    # read, and still is to anyone who puts the ``%`` back. A name of
    # spaces alone is no name (:func:`_named`), and is stood in for too.
    file_name = material.get("file_name", "")
    if _named(file_name):
        file_name = _repeatable_file_name(file_name, fallback="download")
    else:
        file_name = _sanitize_filename(fit_to_leave(_repeatable_file_name(
            material.get("module_name", ""), fallback="download",
        )))

    data = _fetch_material(client, material)
    if data is None:
        # Defensive: the real client raises, but stand-ins may return None.
        raise DownloadError("empty", f"Download failed for '{file_name}'.")

    dest_dir = Path(output_dir) if output_dir else default_downloads_dir()
    # Only directories this call has to create are made owner-only; an
    # existing destination the user chose is left exactly as it is.
    ensure_private_dir(dest_dir)
    # Made fit to leave before it is flattened, as a study pack's name is:
    # flattening turns a control sequence's parameters into word
    # characters, which no later pass can tell from the name.
    dest_path = _reserve_path(dest_dir / _sanitize_filename(fit_to_leave(file_name)))

    # Write to a uniquely named temp file and rename over the reserved
    # destination: a crash mid-write can never leave a plausible-looking
    # partial download, and concurrent downloads can never share (or
    # truncate) each other's temp file or final name. The temp file is
    # the one that becomes the download, permissions and all, so it is
    # created owner-only like the reservation it replaces. Its name is a
    # short random one of its own in the same folder, not the file's
    # name with more added: a long name would then pass the limit a
    # volume puts on one name (255 characters on NTFS and most others).
    try:
        fd, tmp_path = open_private_temp(dest_dir / "download", suffix=".part")
    except OSError:
        dest_path.unlink(missing_ok=True)  # remove the empty placeholder
        raise
    try:
        with os.fdopen(fd, "wb") as tmp_file:
            tmp_file.write(data)
        os.replace(tmp_path, dest_path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        dest_path.unlink(missing_ok=True)  # remove the empty placeholder
        raise

    result = {
        "local_path": str(dest_path),
        "file_name": file_name,
        "module_name": material.get("module_name", ""),
        "section_name": material.get("section_name", ""),
        "mime_type": material.get("mime_type", ""),
        "file_size": material.get("file_size", 0),
        "bytes_written": len(data),
    }
    if material.get("view_url"):
        result["view_url"] = material["view_url"]
    return result


def _is_link(material: dict) -> bool:
    """Whether *material* is a link somebody added, not a file.

    A "URL" activity is listed with the files because a link can lead to
    one kept on the same Moodle, and then it downloads like any other.
    """
    return material.get("module_type") == "url"


def _not_a_file(material: dict) -> DownloadError:
    """Return the error for a link that does not lead to a file here.

    It names the activity, which is what the course page shows. The entry
    has a file name too, but Moodle makes that up from the link's name or
    its address, and quoting it told nobody which item was meant.
    """
    name = fit_to_leave(_repeatable_file_name(
        str(material.get("module_name") or ""), fallback="this item",
    ))
    page = material.get("view_url")
    where = f" Open it from its page: {page}" if page else ""
    return DownloadError(
        "invalid_url",
        f"'{name}' is a link to a web page or another site, not a file on "
        f"this Moodle.{where}",
    )


def _fetch_material(client: "MoodleClient", material: dict) -> bytes | None:
    """Download what *material* points to, saying so when it is no file."""
    try:
        return client.download_file(material["file_url"])
    except DownloadError as exc:
        if exc.code == "invalid_url" and _is_link(material):
            raise _not_a_file(material) from None
        raise


def extraction_file_name(material: dict) -> str:
    """Return the name :func:`extract_material_content` reads *material* as.

    The extractor is picked by this name's extension
    (:func:`worsaga.extraction.routing_extension`), so anything that
    judges whether a file would be read - the MCP server's download
    policy - asks here, and what is judged is what is read. Its file
    name, scrubbed once (:func:`_repeatable_file_name`). A module's name
    standing in for a missing one is scrubbed, made fit to leave and
    flattened, as in :func:`download_material`, which drops a trailing
    dot: ``read.txt.`` is read as text although, as shown, it has no
    extension at all.
    """
    file_name = material.get("file_name", "")
    if _named(file_name):
        return _repeatable_file_name(file_name, fallback="material")
    return _sanitize_filename(
        fit_to_leave(_repeatable_file_name(
            material.get("module_name", ""), fallback="material",
        )),
        fallback="material",
    )


def extract_material_content(
    client: "MoodleClient",
    material: dict,
    *,
    max_chars: int = MAX_TEXT_PER_FILE,
    clean: bool = True,
    aggressive: bool = False,
) -> dict:
    """Fetch a material into memory and extract per-page structured text.

    Downloads the file through the authenticated client (token never
    exposed) and runs :func:`worsaga.extraction.extract_file_structured`
    on the bytes. Nothing is written to disk — use
    :func:`download_material` to save the file itself. A file whose name
    (:func:`extraction_file_name`) no extractor reads is not fetched at
    all, and the result says it is not supported, as it always did.

    Parameters
    ----------
    client : MoodleClient
        Authenticated client instance.
    material : dict
        A material record (from :func:`extract_materials` etc.).
    max_chars : int
        Cap on total extracted text across pages (0 = no cap).
    clean : bool
        Strip boilerplate lines. The default light tier preserves
        educational content — captions, objectives, references.
    aggressive : bool
        With ``clean=True``, also strip captions, source lines, and
        structural headings (the summary-bullet tier).

    Returns
    -------
    dict
        The :func:`extract_file_structured` result — ``filename``,
        ``file_type``, ``pages``, ``warnings`` — plus ``course_id``,
        ``section_name``, ``module_name``, ``mime_type``, ``file_size``,
        ``page_count``, and ``view_url`` (if available). **No tokens or
        authenticated URLs are included.**

    Raises
    ------
    DownloadError
        Categorized fetch failure (auth, not_found, network, oversize,
        invalid_url, empty) with a token-free message.
    """
    file_url = material.get("file_url", "")
    if not file_url:
        raise DownloadError(
            "invalid_url", "Material has no file_url - cannot extract.",
        )

    file_name = extraction_file_name(material)
    if routing_extension(file_name) not in SUPPORTED_EXTENSIONS:
        if _is_link(material):
            raise _not_a_file(material)
        # The extractor turns such a file away on its name alone, so it
        # is not fetched: the bytes, up to the download limit, would be
        # thrown away unread.
        data = b""
    else:
        data = _fetch_material(client, material)
    if data is None:
        # Defensive: the real client raises, but stand-ins may return None.
        raise DownloadError("empty", f"Download failed for '{file_name}'.")

    result = extract_file_structured(
        data, file_name,
        max_chars=max_chars, clean=clean, aggressive=aggressive,
    )
    result["course_id"] = material.get("course_id", 0)
    result["section_name"] = material.get("section_name", "")
    result["module_name"] = material.get("module_name", "")
    result["mime_type"] = material.get("mime_type", "")
    result["file_size"] = material.get("file_size", 0)
    result["page_count"] = len(result["pages"])
    if material.get("view_url"):
        result["view_url"] = material["view_url"]
    return result
