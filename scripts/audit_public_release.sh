#!/usr/bin/env bash
# Generic public-release audit for Worsaga.
#
# This script is public and must stay generic: it checks for credential
# shapes, private-file names, local machine paths, and non-public
# install/licence language. It must never embed project-specific private
# strings. It scans every tracked file, including itself; the pattern
# literals below are written so they do not match their own definitions,
# and the prose in this file avoids the words those patterns look for.
#
# Maintainers additionally run a private deny-list scan from a local,
# git-ignored pattern file; that list is intentionally not part of this
# script or this repository.
#
# Usage: scripts/audit_public_release.sh [--no-build | --dist-only]
#                                        [--manifest PATH]
#   --no-build      skip the artifact scan entirely
#   --dist-only     scan the artifacts already in dist/ instead of building
#                   fresh ones
#   --manifest PATH on a passing audit, write the sha256 of every file in
#                   dist/ to PATH, in sha256sum's own format
#
# The two mode options are mutually exclusive, the tracked-file scans run
# in every mode, and --manifest needs a mode that scans artifacts.
#
# --dist-only exists so a publishing pipeline can build once and audit the
# files it is about to upload. Building inside the audit means the audit can
# only ever vouch for its own copy, and the copy that reaches the index is a
# second, unscanned build.
#
# --manifest closes the other half of that. Digests printed into a log
# prove nothing unless something compares them, and a pipeline does other
# work -- an editable install, a test suite, arbitrary code from the tree --
# between the audit and the upload. The manifest is written only on a
# passing audit, so a caller that runs `sha256sum -c` against it immediately
# before uploading is checking the bytes this audit read against the bytes
# it is about to publish, and anything that touched dist/ in between fails
# there rather than reaching the index.
#
# Whichever mode scans artifacts, dist/ must hold exactly one sdist, exactly
# one wheel, and nothing else, and each of the two must extract to at least
# one file. A leftover from an earlier version would otherwise be scanned
# here and uploaded by a `twine upload dist/*`; an archive that cannot be
# read, or that holds nothing, would be scanned as an empty directory and
# reported as passing; and any other entry -- an archive in a third format,
# a directory, a hidden file -- is invisible to a check that counts only
# *.tar.gz and *.whl, while still being taken by anything that uploads the
# whole directory. A name that starts with a dot is always "anything else",
# whatever it ends in: the tools that take dist/* never see it, so it is not
# one of the two distributions being published.

set -u

# Every scan below is over bytes, so the locale is pinned to the one in
# which a byte is a character. Under a UTF-8 locale the text tools treat a
# byte that is not valid UTF-8 as no character at all: GNU grep lets
# neither a bracket expression nor a word boundary match beside one, so a
# credential touching such a byte is not found, and the BSD tools on macOS
# stop with "illegal byte sequence". What the audit finds must not depend
# on the terminal it happens to be run from.
export LC_ALL=C

USAGE="usage: $0 [--no-build | --dist-only] [--manifest PATH]"

# build      build fresh artifacts and scan those (the default)
# dist-only  scan whatever is already in dist/
# none       tracked files only
ARTIFACT_MODE=build
mode_chosen=0
MANIFEST=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --no-build | --dist-only)
            if [ "$mode_chosen" -eq 1 ]; then
                echo "$USAGE" >&2
                echo "  --no-build and --dist-only are mutually exclusive" >&2
                exit 2
            fi
            mode_chosen=1
            if [ "$1" = "--no-build" ]; then
                ARTIFACT_MODE=none
            else
                ARTIFACT_MODE=dist-only
            fi
            ;;
        --manifest)
            if [ -n "$MANIFEST" ]; then
                echo "$USAGE" >&2
                echo "  --manifest was given more than once" >&2
                exit 2
            fi
            if [ "$#" -lt 2 ] || [ -z "$2" ]; then
                echo "$USAGE" >&2
                echo "  --manifest needs a path to write" >&2
                exit 2
            fi
            MANIFEST="$2"
            shift
            ;;
        *)
            echo "$USAGE" >&2
            exit 2
            ;;
    esac
    shift
done

# Checked after the loop so the two options may be given in either order.
if [ -n "$MANIFEST" ] && [ "$ARTIFACT_MODE" = none ]; then
    echo "$USAGE" >&2
    echo "  --manifest has nothing to record with --no-build" >&2
    exit 2
fi

# The tracked-file scans are built on git ls-files; outside a work tree
# they would scan nothing and the audit would pass vacuously.
if ! git rev-parse --is-inside-work-tree > /dev/null 2>&1; then
    echo "AUDIT FAIL: not inside a git work tree; tracked-file scans cannot run." >&2
    exit 1
fi

if [ -n "$MANIFEST" ]; then
    # dist/ has to hold exactly the two distributions, and that is checked
    # long before the manifest is written -- so a manifest written into it
    # would be a third entry that no check ever saw and that every upload
    # of the whole directory would take.
    if python - "$MANIFEST" <<'PY'
import os
import sys

manifest = os.path.realpath(sys.argv[1])
dist = os.path.realpath("dist")
try:
    inside = os.path.commonpath([manifest, dist]) == dist
except ValueError:  # different drives: certainly not inside
    inside = False
sys.exit(0 if inside else 1)
PY
    then
        echo "$USAGE" >&2
        echo "  --manifest must not write inside dist/" >&2
        exit 2
    fi
    # Cleared before any work, not left for the end. A run that fails
    # exits without writing one, and an earlier run's file sitting there
    # would be picked up by whatever verifies "the" manifest next -- which
    # is the whole point of the file, so a stale one is worse than none.
    if [ -e "$MANIFEST" ] && ! rm -f "$MANIFEST"; then
        echo "AUDIT FAIL: could not clear the earlier manifest at $MANIFEST" >&2
        exit 1
    fi
fi

WORK=$(mktemp -d)
if [ -z "$WORK" ] || [ ! -d "$WORK" ]; then
    echo "AUDIT FAIL: could not create a temporary working directory." >&2
    exit 1
fi
trap 'rm -rf "$WORK"' EXIT

FAILURES=0

fail() {
    echo "AUDIT FAIL: $1" >&2
    FAILURES=$((FAILURES + 1))
}

# ── Patterns (generic only; written to not match themselves) ────────
# Non-public distribution language.
PAT_PRIVATE_DIST='git\+ssh[:]//|deploy[ -]key|private (Git|GitHub|package index|repository over SSH)'
# Closed licence language and non-SPDX licence refs. Lines tagged with an
# explicit "audit-allow" marker (generic filtering heuristics) are skipped.
PAT_CLOSED='[Pp]roprietar[y]|closed[-]source|LicenseRef[-]'
ALLOW_MARKED='audit[-]allow'
# Real-looking Moodle hostnames; example domains are filtered per scan.
PAT_MOODLE_HOST='moodle[.][a-z0-9-]+[.](ac[.][a-z]+|edu[a-z.]*|org|com|net)'
ALLOW_EXAMPLE_HOST='moodle[.]example[.]'
# Local absolute paths that identify a developer machine; the generic
# placeholder username "user" is allowed (used in test fixtures/docs).
PAT_LOCAL_PATH='[A-Z]:\\+Users\\+[A-Za-z]|/home/[a-z]+/|/Users/[a-z]+/'
ALLOW_PLACEHOLDER_PATH='/home/user/|/Users/user/'
# Obvious credential shapes: long hex tokens, key markers, inline secrets.
# The two ends of the hex run are spelled out rather than written as a word
# boundary. What a word boundary makes of a byte above 0x7f differs between
# grep builds even in the C locale -- one of them reads such a byte as a
# letter, so a token followed by a curly quote was not a match at all --
# while "not an ASCII letter, digit or underscore" means the same thing to
# every one of them.
PAT_CREDENTIALS='(^|[^A-Za-z0-9_])[a-f0-9]{32,}($|[^A-Za-z0-9_])|BEGIN (RSA|OPENSSH|EC|DSA) PRIVATE KEY|(api|access|auth)[_-]?token["'"'"']?[[:space:]]*[:=][[:space:]]*["'"'"']?[A-Za-z0-9]{8,}|password[[:space:]]*=[[:space:]]*[A-Za-z0-9]{6,}'
# Files where long hashes are expected and not credentials, plus GitHub
# Actions pinned by full commit SHA ("uses: owner/repo@<40-hex>").
HASH_FILE_ALLOW='(^|/)(uv[.]lock|poetry[.]lock|package-lock[.]json|.*[.]dist-info/RECORD)([:,]|$)|uses:[[:space:]]+[^[:space:]]+@[a-f0-9]{40}'
# Every shape whose match is itself the thing that must not be published.
# The two prose patterns are not here: a phrase about licensing is not a
# secret, and it is not what a file name is made of.
PAT_LEAK_SHAPES="$PAT_MOODLE_HOST|$PAT_LOCAL_PATH|$PAT_CREDENTIALS"
# Private planning / local-agent / secret files that must not be tracked
# or shipped (checked against file NAMES, not contents).
PRIVATE_FILE_NAMES='newplan[.]md|oldplan[.]md|plan-private[.]md|notes-private|settings[.]local[.]json|(^|/)[.]env($|[.])|[.]token$|[.]secret$|worsaga-creds[.]json'

# ── Enumeration and scanning ────────────────────────────────────────
#
# Paths travel NUL-delimited from producer to scanner, and every file is
# read whole before it is scanned. A newline-delimited list piped into
# `xargs grep` word-splits on whitespace, so a tracked file whose name
# contains a space became two paths that do not exist: grep's complaint
# went to /dev/null, `|| true` swallowed its status, and the file was never
# scanned at all while the audit reported passing. Nothing below discards
# an enumeration or read error either -- a file the audit cannot read is a
# finding, because the alternative is a file that quietly does not exist.
#
# Files that carry a NUL byte are scanned too, but not with every pattern.
# The three available positions:
#
#   - grep -I, which is what this used to do: a file carrying a NUL byte
#     is skipped outright, so anything pasted into one is never seen.
#   - Every pattern over every byte. This repository tracks a PNG and built
#     artifacts can carry compiled members. Two of the patterns below look
#     for ordinary English words and phrases about licensing and
#     distribution, which a vendored blob may carry for entirely innocent
#     reasons; a match there stops a release that has nothing wrong with
#     it. A false positive in a release gate is not free -- it is a release
#     that cannot ship.
#   - What this does. A file with a NUL byte is scanned with the
#     leak-shaped patterns only: a long lowercase-hex run, a PEM key
#     header, a token or secret assignment, a real hostname, a developer
#     machine path. None of those can plausibly fall out of compressed or
#     compiled bytes, so they cost nothing in false positives, and they are
#     the shapes that matter in a file nobody reads. The two prose patterns
#     stay text-only, which is the cost of the choice and is stated here
#     rather than hidden: a phrase about licensing buried in a binary
#     member is not caught. Every file treated this way is named in the
#     output, so the narrower pattern set is visible in the log instead of
#     being applied behind the maintainer's back.
#
# UTF-16 and UTF-32 are text that looks binary, and the distinction is not
# academic here: PowerShell's redirection operators write UTF-16 by
# default, as does "save as Unicode" in several Windows editors, so a note
# or an exported config can plausibly arrive in it. Every second byte of
# UTF-16 ASCII is a NUL, which classified such a file as binary -- and then
# none of the patterns could match, because between every two characters of
# the credential sat a byte that is not in any of them. Files whose bytes
# are wide text are therefore decoded and the decoded text is scanned with
# the full pattern set, in addition to the raw bytes. Detection is
# deliberately strict, by BOM or by the NUL cadence plus a decode that has
# to come out printable, because wide text gets the prose patterns and
# mistaking a compressed blob for text is the false positive that stops a
# release.
#
# Names are scanned as well as contents. A credential can be the file name,
# or the target of a symbolic link -- and a link's target is all git stores
# and all an artifact ships, so following it reads a file that was never
# the thing to look at. Links are recorded as "path -> target" and their
# targets scanned; they are not followed. Anything in an artifact that is
# not a regular file is a finding rather than a silent skip, which is what
# `find -type f` used to make it -- and it is found in the archive's own
# member list, before anything is unpacked, because what a link turns into
# on disk depends on what unpacks it and on where (see unpack.py below).
#
# A finding says where, and which pattern: the file, the line number, and
# the label of the scan that found it. It never prints the text that
# matched, nor the line that text was on. These patterns look for a
# credential, a real hostname and somebody's home directory, so what they
# match is precisely what must not be published -- and the log of a CI run
# on a public repository is published. An audit that prints the secret it
# found has leaked it in the act of catching it.
#
# The same holds for names, with one more step. A name is printed wherever
# it helps -- as the place of a finding, in the list of binary files, in an
# error -- so every such line goes through show_safely, which withholds any
# line that holds one of the leak shapes. A name that is itself the match
# is never printed at all; it is given by its position instead.

# Sort a NUL-delimited list of paths -- read from stdin, relative to
# <root> -- into the lists the scans below run over. Writes, all named
# after <prefix>:
#
#   .text     NUL list of files that are text, for the full pattern set
#   .binary   NUL list of files that are opaque bytes, for the leak shapes
#   .decoded  NUL list of UTF-16/32 files decoded into .decoded.d/, which
#             get the full pattern set because they are text
#   .paths    one line per entry, in the order given: the path, or
#             "path -> target" for a symbolic link, for scanning names and
#             link targets
#   .wide     one line per decoded file, naming the encoding found
#   .links    one line per symbolic link, as "path -> target": the
#             target is scanned, the link is never followed
#
# Every path in every list is relative: to <root>, or to .decoded.d/ for
# the decoded copies. The scans change into that directory to read them.
# An absolute path would be printed as the place of a finding, and the
# absolute form of a temporary directory is a home-directory path on a
# Windows runner -- one of the shapes being scanned for, so it would be
# withheld from the very message it was meant to locate.
#
# Every regular file is read in full; a file that cannot be read is
# reported and makes this exit non-zero, so it fails the audit instead of
# dropping out of the scan.
#
# Done in Python, and with <root> passed as an argument rather than baked
# into the paths on stdin, because this also runs on Windows: there a POSIX
# shell and a native Python disagree about what an absolute POSIX path
# means, and only arguments are translated between them. Relative paths
# mean the same thing to both.
#
# It lives in a file rather than a heredoc because the path list arrives on
# stdin, and `python - <<'PY'` spends stdin on the program itself.
cat > "$WORK/classify.py" <<'PY'
import os
import sys

root, prefix = sys.argv[1], sys.argv[2]
decoded_root = f"{prefix}.decoded.d"
entries = [entry for entry in sys.stdin.buffer.read().split(b"\0") if entry]

# Byte-order marks, longest first: the UTF-32LE mark starts with the
# UTF-16LE one, so testing in the other order would truncate it.
BOMS = (
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)
# Without a mark the padding gives it away: UTF-16LE puts a NUL after each
# ASCII byte, UTF-16BE before it, and UTF-32 pads with three.
CADENCES = (
    ("utf-16-le", 2, (1,)),
    ("utf-16-be", 2, (0,)),
    ("utf-32-le", 4, (1, 2, 3)),
    ("utf-32-be", 4, (0, 1, 2)),
)


def decoded(blob, codec):
    """Return *blob* as text, or None if it is not text in *codec*.

    The second half of the test, and the reason it is this strict:
    decoded text is scanned with the patterns that look for ordinary
    English, so a compressed blob mistaken for text here is a release
    blocked for no reason.
    """
    try:
        text = blob.decode(codec)
    except (UnicodeDecodeError, LookupError, ValueError):
        return None
    if not text or "\0" in text:
        return None
    readable = sum(1 for ch in text if ch.isprintable() or ch in "\t\r\n")
    if readable < len(text) * 0.9:
        return None
    return text


def wide_text(blob):
    """Return (codec, text) if *blob* is UTF-16/32, else None."""
    for mark, codec in BOMS:
        if blob.startswith(mark):
            text = decoded(blob[len(mark):], codec)
            return (codec, text) if text is not None else None
    for codec, width, padding in CADENCES:
        units = len(blob) // width
        if units < 8 or len(blob) % width:
            continue
        padded = sum(
            1
            for start in range(0, len(blob), width)
            if all(blob[start + offset] == 0 for offset in padding)
        )
        if padded < units * 0.9:
            continue
        text = decoded(blob, codec)
        if text is not None:
            return codec, text
    return None


text = []
binary = []
decoded_files = []
paths = []
wide = []
links = []
errors = []

os.chdir(root)
for entry in entries:
    relative = os.fsdecode(entry)
    if relative.startswith("./"):
        relative = relative[2:]

    # A link is its target, and the target string is the whole of what git
    # stores and what an archive ships. Reading through it would scan some
    # other file instead and leave the link itself unexamined.
    if os.path.islink(relative):
        try:
            target = os.readlink(relative)
        except OSError as error:
            errors.append(f"cannot read the link {relative}: {error}")
            # Still one line, so a position in .paths stays a position in
            # the list that was handed in.
            paths.append(relative)
            continue
        paths.append(f"{relative} -> {target}")
        links.append(f"{relative} -> {target}")
        continue
    paths.append(relative)
    # Anything left that is not a regular file cannot be scanned, and an
    # entry that was listed but never read must fail rather than pass.
    if not os.path.isfile(relative):
        errors.append(f"cannot read {relative}: not a regular file")
        continue
    try:
        with open(relative, "rb") as handle:
            blob = handle.read()
    except OSError as error:
        errors.append(f"cannot read {relative}: {error}")
        continue
    if b"\0" not in blob:
        text.append(os.fsencode(relative))
        continue
    binary.append(os.fsencode(relative))
    found = wide_text(blob)
    if found is None:
        continue
    codec, content = found
    copy = f"{decoded_root}/{relative}"
    os.makedirs(os.path.dirname(copy) or ".", exist_ok=True)
    with open(copy, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)
    decoded_files.append(os.fsencode(relative))
    wide.append(f"{relative} ({codec})")

for name, group in (
    ("text", text), ("binary", binary), ("decoded", decoded_files),
):
    with open(f"{prefix}.{name}", "wb") as handle:
        for path in group:
            handle.write(path + b"\0")
for name, lines in (
    ("paths", paths), ("wide", wide), ("links", links),
):
    with open(f"{prefix}.{name}", "w", encoding="utf-8", newline="\n") as handle:
        for line in lines:
            handle.write(line + "\n")
for message in errors:
    print(message, file=sys.stderr)
sys.exit(1 if errors else 0)
PY

# Unpack one distribution into a directory of its own -- after reading
# its member list and refusing anything a distribution has no business
# holding. Nothing is written until the whole list has been accepted.
#
# What is refused, and why each one is a member the scans would not see:
#
#   - A symbolic or hard link, a device, a FIFO: anything that is not a
#     regular file or a directory. A link is a name for some other file,
#     and unpacking it is where the platforms part company. One tar
#     creates the link; another, where links need a privilege, copies the
#     target in its place or stops because the target does not exist; and
#     unpacking a wheel turns a link entry into an ordinary file holding
#     the target's path. Whether the audit reported the link, scanned a
#     stand-in, or failed for an unrelated-looking reason depended on the
#     machine. Read from the member list, the answer is the same
#     everywhere, and it is the list an installer reads.
#   - A name listed twice, or two names that differ only in letter case.
#     The later one overwrites the earlier -- for the second kind, on any
#     file system that ignores case -- so the earlier member is in the
#     archive, is not on disk, and is never scanned.
#   - An absolute path, or one that climbs out with "..": it would be
#     written, if at all, somewhere the scans do not look.
#
# Then every member is written with a create-only open, so two members
# cannot land on one file whatever the file system makes of their names,
# and the files on disk are compared with the names in the list. A member
# that did not arrive under its own name -- a file system that could not
# hold the name, or held it as something else -- fails the audit, because
# the scans below read the disk and would otherwise pass over it.
#
# Exit status: 0 unpacked, 3 refused for what the archive holds, anything
# else could not be read. A complaint names the member and never a link's
# target; the caller shows each line through show_safely.
cat > "$WORK/unpack.py" <<'PY'
import gzip
import os
import shutil
import stat
import sys
import tarfile
import zipfile

kind, archive, destination = sys.argv[1], sys.argv[2], sys.argv[3]

REFUSED = 3
NOT_A_FILE = "a member that is neither a file nor a directory"
TAR_KINDS = {
    tarfile.SYMTYPE: "a symbolic link",
    tarfile.LNKTYPE: "a hard link",
    tarfile.CHRTYPE: "a character device",
    tarfile.BLKTYPE: "a block device",
    tarfile.FIFOTYPE: "a FIFO",
}
ZIP_KINDS = {
    stat.S_IFLNK: "a symbolic link",
    stat.S_IFCHR: "a character device",
    stat.S_IFBLK: "a block device",
    stat.S_IFIFO: "a FIFO",
}


def stop(status, lines):
    for line in lines:
        print(line, file=sys.stderr)
    sys.exit(status)


def tar_members(handle):
    """Yield (name, what is wrong with its kind, is a file, how to read it)."""
    for member in handle.getmembers():
        if member.type in (tarfile.REGTYPE, tarfile.AREGTYPE):
            yield member.name, None, True, lambda m=member: handle.extractfile(m)
        elif member.type == tarfile.DIRTYPE:
            yield member.name, None, False, None
        else:
            yield member.name, TAR_KINDS.get(member.type, NOT_A_FILE), False, None


def zip_members(handle):
    for info in handle.infolist():
        # The upper half of the external attributes is a Unix mode when
        # the archive was written on one, and that is where a link entry
        # says it is a link. Zero means no type was recorded.
        recorded = stat.S_IFMT(info.external_attr >> 16)
        if info.is_dir():
            wrong = None if recorded in (0, stat.S_IFDIR) else NOT_A_FILE
            if info.file_size:
                # Unpacking makes the directory and drops the bytes.
                wrong = "a directory entry that carries data"
            yield info.filename, wrong, False, None
        elif recorded in (0, stat.S_IFREG):
            yield info.filename, None, True, lambda i=info: handle.open(i)
        else:
            yield info.filename, ZIP_KINDS.get(recorded, NOT_A_FILE), False, None


def unpack(members):
    problems = []
    files = []
    exact = set()
    folded = set()
    for name, wrong, is_file, reader in members:
        # Both separators, on every platform: a backslash is a separator
        # to the file system this may be unpacked on next.
        parts = [part for part in name.replace("\\", "/").split("/")
                 if part not in ("", ".")]
        key = "/".join(parts)
        if wrong:
            problems.append(f"{name}: {wrong}, not a regular file")
        if not parts:
            # The archive's own root, listed as a directory, is nothing
            # to unpack. A file there has no name to be written under.
            if is_file:
                problems.append(f"{name}: a file with no name")
            continue
        if name.startswith(("/", "\\")) or (
            name[1:2] == ":" and name[0].isalpha()
        ):
            problems.append(f"{name}: an absolute path")
        elif ".." in parts:
            problems.append(f"{name}: a path that climbs out with ..")
        elif key in exact:
            problems.append(f"{name}: listed more than once")
        elif key.casefold() in folded:
            problems.append(
                f"{name}: the same name as another member but for letter case"
            )
        exact.add(key)
        folded.add(key.casefold())
        if is_file:
            files.append((key, reader))
    if problems:
        stop(REFUSED, problems)

    for key, reader in files:
        # Joined by hand: os.path.join would let a part that names a
        # drive throw away everything before it.
        target = destination + os.sep + key.replace("/", os.sep)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with reader() as source, open(target, "xb") as sink:
            shutil.copyfileobj(source, sink)

    arrived = set()
    for directory, _, names in os.walk(destination):
        for name in names:
            path = os.path.relpath(os.path.join(directory, name), destination)
            arrived.add(path.replace(os.sep, "/"))
    listed = {key for key, _ in files}
    if arrived != listed:
        stop(REFUSED, [
            f"{len(listed - arrived)} member(s) did not arrive on disk under "
            "their own names, so the scans would not have read them"
        ])


try:
    os.makedirs(destination, exist_ok=True)
    if kind == "sdist":
        # Read to the end first: the tar reader stops at the end-of-archive
        # marker, before the checksum that says the stream arrived whole.
        with gzip.open(archive) as stream:
            while stream.read(1 << 20):
                pass
        with tarfile.open(archive, "r:gz") as handle:
            unpack(tar_members(handle))
    else:
        with zipfile.ZipFile(archive) as handle:
            unpack(zip_members(handle))
except FileExistsError:
    stop(REFUSED, ["two members unpack to one file on this file system"])
except Exception as error:
    # Any failure at all fails the audit. The kind of failure is printed
    # and nothing else: the text of one can carry a member's name.
    stop(1, [f"not unpacked: {type(error).__name__}"])
PY

# Print the lines on stdin, indented, withholding any that would reveal
# what the audit exists to keep out of a log.
#
# Everything the audit prints about a file goes through here: the place of
# a finding, a list of names, another tool's complaint about a path. A line
# with one of the leak shapes in it is replaced whole rather than trimmed.
# Cutting out just the matched part leaves whatever the pattern did not
# reach -- the rest of a token that has a hyphen in it, say -- and the part
# of a secret a pattern happens not to match is still part of the secret.
show_safely() {
    local hits number line status
    cat > "$WORK/show.in"
    [ -s "$WORK/show.in" ] || return 0
    grep -naE -- "$PAT_LEAK_SHAPES" "$WORK/show.in" > "$WORK/show.hit" 2> /dev/null
    status=$?
    if [ "$status" -gt 1 ]; then
        echo "     (not shown: these lines could not be checked for what they hold)"
        return 0
    fi
    hits=" $(cut -d: -f1 "$WORK/show.hit" | tr '\n' ' ')"
    number=0
    while IFS= read -r line || [ -n "$line" ]; do
        number=$((number + 1))
        case "$hits" in
            *" $number "*)
                echo "     (not shown: this line holds one of the shapes being scanned for)"
                ;;
            *)
                printf '     %s\n' "$line"
                ;;
        esac
    done < "$WORK/show.in"
}

classify_paths() {
    local status
    python "$WORK/classify.py" "$1" "$2" 2> "$WORK/classify.err"
    status=$?
    # Its complaints name files, so they are shown the same careful way.
    show_safely < "$WORK/classify.err" >&2
    return "$status"
}

# Fill LIST_PATHS from the NUL-delimited list file "$1".
read_list() {
    LIST_PATHS=()
    while IFS= read -r -d '' entry; do
        LIST_PATHS+=("$entry")
    done < "$1"
}

# Reduce the matches in "$WORK/scan.out" to the ones the allow-list does
# not excuse, in "$WORK/scan.hit". The allow-list reads the whole matching
# line, exactly as grep printed it; that line is filtered and counted here
# and goes no further.
# Args: <label> <allow-regex, or empty>
keep_unallowed() {
    local status
    if [ -z "$2" ]; then
        cp "$WORK/scan.out" "$WORK/scan.hit"
        return 0
    fi
    grep -vaE -- "$2" "$WORK/scan.out" > "$WORK/scan.hit" 2> "$WORK/scan.err"
    status=$?
    if [ "$status" -gt 1 ] || [ -s "$WORK/scan.err" ]; then
        : > "$WORK/scan.hit"
        fail "could not apply the allow-list for: $1"
    fi
}

# Grep helper over a classified list.
# Args: <root> <lines|bytes> <list-file> <label> <extended-regex> [<allow-regex>]
#
# "lines" is for text: a finding is reported as file:line. "bytes" is for
# files that carry a NUL byte, where a line means nothing; -o holds each
# match to the bytes that matched, so the allow-list judges those and not
# whatever else lies between two newlines of a blob, and a finding is
# reported as the file.
scan_list() {
    local root="$1" shape="$2" list="$3" label="$4" pattern="$5" allow="${6:-}"
    local flags where total offset status hidden
    if [ "$shape" = lines ]; then
        flags=-nHEa
        where='s/^([^:]+:[0-9]+):.*$/\1/p'
    else
        flags=-oHEa
        where='s/^([^:]+):.*$/\1/p'
    fi
    read_list "$list"
    total=${#LIST_PATHS[@]}
    [ "$total" -gt 0 ] || return 0
    # A hundred paths at a time. One grep over every path is simpler, but
    # an artifact carries a few hundred members and Windows refuses a
    # command line past about 32k characters -- and the entire point of
    # this function is that the scan actually runs. -H is why a batch of
    # one still prints the file name, so the allow-lists below see the
    # same shape of line however the batches fall.
    : > "$WORK/scan.out"
    offset=0
    while [ "$offset" -lt "$total" ]; do
        batch=("${LIST_PATHS[@]:offset:100}")
        (cd "$root" && grep "$flags" -- "$pattern" "${batch[@]}") \
            >> "$WORK/scan.out" 2> "$WORK/scan.err"
        status=$?
        # grep exits 0 on a match and 1 on none. Anything else, or
        # anything at all on its stderr, means some file was not scanned,
        # and a scan that did not happen must not read as a scan that
        # found nothing.
        if [ "$status" -gt 1 ] || [ -s "$WORK/scan.err" ]; then
            show_safely < "$WORK/scan.err" >&2
            fail "could not scan every file for: $label"
            return 0
        fi
        offset=$((offset + 100))
    done
    keep_unallowed "$label" "$allow"
    [ -s "$WORK/scan.hit" ] || return 0
    # The place only. A line that does not come apart as file:line prints
    # nothing rather than itself: the one way to get such a line is a
    # colon in the file name, and printing it whole would print the text
    # after it.
    sed -n -E "$where" "$WORK/scan.hit" > "$WORK/scan.where"
    hidden=$(($(wc -l < "$WORK/scan.hit") - $(wc -l < "$WORK/scan.where")))
    uniq "$WORK/scan.where" | show_safely >&2
    if [ "$hidden" -gt 0 ]; then
        echo "     (and $hidden more, in a file whose name cannot be told" \
            "apart from the text after it)" >&2
    fi
    fail "$label"
}

# The same patterns over the names themselves, and over link targets.
# Args: <list-prefix> <tracked|artifact> <label> <extended-regex> [<allow-regex>]
#
# A name that matches is the match, so it is not printed. It is given by
# where it is instead: for a tracked file its position in git's own
# listing, which anybody with the checkout can turn back into the name,
# and for an artifact member the archive it came out of.
scan_names() {
    local prefix="$1" kind="$2" label="$3" pattern="$4" allow="${5:-}"
    local status hit name
    grep -naE -- "$pattern" "$prefix.paths" > "$WORK/scan.out" 2> "$WORK/scan.err"
    status=$?
    if [ "$status" -gt 1 ] || [ -s "$WORK/scan.err" ]; then
        show_safely < "$WORK/scan.err" >&2
        fail "could not scan every name for: $label"
        return 0
    fi
    keep_unallowed "$label" "$allow"
    [ -s "$WORK/scan.hit" ] || return 0
    while IFS= read -r hit; do
        if [ "$kind" = tracked ]; then
            echo "     tracked name ${hit%%:*} (not shown: the name is the match;" \
                "see it with: git ls-files | sed -n '${hit%%:*}p')" >&2
        else
            name=${hit#*:}
            case "$name" in
                sdist/*) name="the sdist" ;;
                wheel/*) name="the wheel" ;;
                *) name="an artifact" ;;
            esac
            echo "     a name inside $name (not shown: the name is the match)" >&2
        fi
    done < "$WORK/scan.hit"
    fail "$label"
}

# Fail if any name the audit read matches a pattern that is about names
# alone. These are names that must not be there, not secrets, so they are
# printed -- through show_safely, like every other name.
# Args: <list-prefix> <extended-regex> <label>
refuse_names() {
    local status
    grep -aE -- "$2" "$1.paths" > "$WORK/names.hit" 2> "$WORK/scan.err"
    status=$?
    if [ "$status" -gt 1 ] || [ -s "$WORK/scan.err" ]; then
        show_safely < "$WORK/scan.err" >&2
        fail "could not check every name for: $3"
        return 0
    fi
    if [ -s "$WORK/names.hit" ]; then
        show_safely < "$WORK/names.hit" >&2
        fail "$3"
    fi
}

# The full pattern set over one list of text files.
# Args: <root> <list-file> <where, for labels>
scan_full() {
    scan_list "$1" lines "$2" "non-public distribution language in $3" \
        "$PAT_PRIVATE_DIST"
    scan_list "$1" lines "$2" "closed licence language in $3" \
        "$PAT_CLOSED" "$ALLOW_MARKED"
    scan_list "$1" lines "$2" "non-example Moodle hostname in $3" \
        "$PAT_MOODLE_HOST" "$ALLOW_EXAMPLE_HOST"
    scan_list "$1" lines "$2" "local absolute path in $3" \
        "$PAT_LOCAL_PATH" "$ALLOW_PLACEHOLDER_PATH"
    scan_list "$1" lines "$2" "credential-shaped string in $3" \
        "$PAT_CREDENTIALS" "$HASH_FILE_ALLOW"
}

# Run every scan over one classified set. The name checks read the same
# lists as the content scans, so a single enumeration feeds both and a file
# that could not be read has already failed the audit by the time either of
# them runs.
# Args: <list-prefix> <root> <tracked|artifact> <where> <where, binary>
#       <where, decoded> <where, names>
scan_classified() {
    local prefix="$1" root="$2" kind="$3"
    scan_full "$root" "$prefix.text" "$4"

    # The leak shapes only: what is applied to opaque bytes, and below to
    # the names and link targets. No prose, because neither is prose.
    if [ -s "$prefix.binary" ]; then
        echo "-- read as binary in $4 (leak shapes only):"
        tr '\0' '\n' < "$prefix.binary" | show_safely
    fi
    scan_list "$root" bytes "$prefix.binary" \
        "non-example Moodle hostname in $5" \
        "$PAT_MOODLE_HOST" "$ALLOW_EXAMPLE_HOST"
    scan_list "$root" bytes "$prefix.binary" "local absolute path in $5" \
        "$PAT_LOCAL_PATH" "$ALLOW_PLACEHOLDER_PATH"
    scan_list "$root" bytes "$prefix.binary" "credential-shaped string in $5" \
        "$PAT_CREDENTIALS" "$HASH_FILE_ALLOW"

    if [ -s "$prefix.wide" ]; then
        echo "-- decoded as wide text and scanned in full in $4:"
        show_safely < "$prefix.wide"
    fi
    scan_full "$prefix.decoded.d" "$prefix.decoded" "$6"

    # Names and link targets: a path is not prose, and the two prose
    # patterns would fire on an ordinary word in a filename.
    scan_names "$prefix" "$kind" "non-example Moodle hostname in $7" \
        "$PAT_MOODLE_HOST" "$ALLOW_EXAMPLE_HOST"
    scan_names "$prefix" "$kind" "local absolute path in $7" \
        "$PAT_LOCAL_PATH" "$ALLOW_PLACEHOLDER_PATH"
    scan_names "$prefix" "$kind" "credential-shaped string in $7" \
        "$PAT_CREDENTIALS" "$HASH_FILE_ALLOW"
}

# Print the sha256 of every file in a directory, in sha256sum's format, so
# the log names the exact bytes the audit read -- and so `sha256sum -c` can
# be pointed at the manifest later. Every file is listed rather than only
# the two expected shapes: the manifest is meant to be an inventory of the
# directory that is about to be uploaded, not of the parts of it the audit
# happened to like. Done in Python because the checksum command is spelled
# differently on Linux and macOS, and Python is already required here for
# the build and for unpacking.
artifact_digests() {
    python - "$1" <<'PY'
import hashlib
import pathlib
import sys

# The manifest is meant to be fed to `sha256sum -c`, which reads the line
# ending as part of the file name and then cannot open it. Python would
# write CRLF here on Windows.
sys.stdout.reconfigure(newline="\n")

directory = pathlib.Path(sys.argv[1])
for path in sorted(directory.iterdir(), key=lambda entry: entry.as_posix()):
    if not path.is_file():
        continue
    print(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.as_posix()}")
PY
}

# Does the directory "$1" hold anything at all that is not a directory?
#
# Asked of each archive's own directory, never of the two together. An
# archive that unpacks to nothing has nothing in it for the scans to find,
# so it reads exactly like a clean one -- and checked together, an empty
# sdist was covered for by the wheel beside it.
holds_files() {
    [ -n "$(find "$1" ! -type d | head -n 1)" ]
}

# Unpack one archive into a directory of its own, or fail the audit.
# Args: <sdist|wheel> <archive> <directory>
unpack_artifact() {
    local status
    python "$WORK/unpack.py" "$1" "$2" "$3" > /dev/null 2> "$WORK/unpack.err"
    status=$?
    show_safely < "$WORK/unpack.err" >&2
    if [ "$status" -eq 3 ]; then
        fail "$2 holds what a distribution must not"
    elif [ "$status" -ne 0 ]; then
        # An extraction that fails must fail the audit. Left unchecked,
        # the content scans run over an empty directory and the run
        # reports "audit passed" having inspected nothing.
        fail "could not extract $2"
    elif ! holds_files "$3"; then
        fail "$2 unpacked to no files at all"
    fi
}

echo "== Scanning tracked files =="

if ! git ls-files -z > "$WORK/tracked.raw"; then
    fail "could not list the tracked files"
fi
if ! classify_paths . "$WORK/tracked" < "$WORK/tracked.raw"; then
    fail "could not read every tracked file"
fi

scan_classified "$WORK/tracked" . tracked "tracked files" \
    "a tracked binary file" "a wide-encoded tracked file" \
    "a tracked name or link target"

# Tracked links are reported, not refused. A repository may legitimately
# track one; what matters is that its target string was scanned above
# rather than followed to some other file.
if [ -s "$WORK/tracked.links" ]; then
    echo "-- tracked links, scanned as their target text and not followed:"
    show_safely < "$WORK/tracked.links"
fi

refuse_names "$WORK/tracked" "$PRIVATE_FILE_NAMES" \
    "private/local file tracked in git"

# ── Artifact scan ───────────────────────────────────────────────────
if [ "$ARTIFACT_MODE" != "none" ]; then
    artifacts_ready=1
    if [ "$ARTIFACT_MODE" = "build" ]; then
        echo "== Building artifacts =="
        rm -rf dist
        if ! python -m build > /dev/null 2>&1; then
            fail "python -m build failed"
            artifacts_ready=0
        fi
    else
        echo "== Auditing the artifacts already in dist/ (not rebuilt) =="
        if [ ! -d dist ]; then
            fail "--dist-only: there is no dist/ directory to scan"
            artifacts_ready=0
        fi
    fi
    # Counted before anything is extracted or scanned, and over every
    # top-level entry rather than over *.tar.gz and *.whl. Counting only
    # the two expected shapes leaves every other entry invisible to the
    # count, the digests, the extraction and the scans, while the upload
    # still takes it: `twine upload dist/*` and an upload of the whole
    # directory both ship an archive in a third format that nothing here
    # ever opened. Symlinks are refused for the same reason -- what is
    # audited would not have to be what is read at upload time.
    #
    # The two paths found here are the ones unpacked and scanned below. They
    # used to be found a second time, by a dist/*.tar.gz and a dist/*.whl
    # glob, and a glob does not match a name that starts with a dot: a
    # dot-named archive was counted here as the sdist, hashed into the
    # manifest, and then never opened, so the audit passed having read one
    # distribution and vouched for two. One enumeration cannot disagree
    # with itself, and a dot-named entry is refused rather than adopted.
    if [ "$artifacts_ready" -eq 1 ]; then
        sdist_count=0
        wheel_count=0
        other_count=0
        others=""
        sdist=""
        wheel=""
        while IFS= read -r -d '' entry; do
            if [ -f "$entry" ] && [ ! -L "$entry" ]; then
                case "${entry##*/}" in
                    .*) ;;
                    *.tar.gz)
                        sdist_count=$((sdist_count + 1))
                        sdist="$entry"
                        continue
                        ;;
                    *.whl)
                        wheel_count=$((wheel_count + 1))
                        wheel="$entry"
                        continue
                        ;;
                esac
            fi
            other_count=$((other_count + 1))
            others="$others$entry"$'\n'
        done < <(find dist -mindepth 1 -maxdepth 1 -print0)
        if [ "$sdist_count" -ne 1 ] || [ "$wheel_count" -ne 1 ] \
            || [ "$other_count" -ne 0 ]; then
            echo "dist/ holds $sdist_count sdist(s) and $wheel_count wheel(s)," \
                "and $other_count entr(ies) that are neither" >&2
            if [ -n "$others" ]; then
                printf '%s' "$others" | show_safely >&2
            fi
            fail "expected exactly one sdist and one wheel in dist/, and nothing else"
            artifacts_ready=0
        fi
    fi
    if [ "$artifacts_ready" -eq 1 ]; then
        ARTIFACT_DIR="$WORK/artifacts"
        mkdir -p "$ARTIFACT_DIR"

        echo "== Artifact digests (sha256) =="
        # An artifact that cannot even be read is a finding: the scans
        # below would otherwise carry on over whatever did unpack.
        if ! artifact_digests dist > "$WORK/digests.txt"; then
            fail "could not hash the artifacts in dist/"
        fi
        cat "$WORK/digests.txt"

        echo "== Scanning sdist and wheel contents =="
        # One directory per archive. Co-extracting into a shared path lets
        # a later archive overwrite an earlier one's files, which is
        # exactly the difference an audit is supposed to see.
        unpack_artifact sdist "$sdist" "$ARTIFACT_DIR/sdist"
        unpack_artifact wheel "$wheel" "$ARTIFACT_DIR/wheel"

        # Everything that is not a directory, not just regular files:
        # `-type f` drops symbolic links and every other member kind on
        # the floor, and a member that is not scanned is the fail-open
        # this section exists to close.
        if ! (cd "$ARTIFACT_DIR" && find . ! -type d -print0) > "$WORK/artifact.raw"; then
            fail "could not enumerate the files unpacked from the artifacts"
        fi
        if ! classify_paths "$ARTIFACT_DIR" "$WORK/artifact" < "$WORK/artifact.raw"; then
            fail "could not read every file unpacked from the artifacts"
        fi

        # A distribution should hold regular files and nothing else. A
        # link, or anything else that cannot simply be read, is a member
        # the content scans above did not open. The unpacking refuses one
        # from the member list before it writes anything; this asks the
        # same question of what is actually on disk.
        if [ -s "$WORK/artifact.links" ]; then
            show_safely < "$WORK/artifact.links" >&2
            fail "symbolic link inside built artifact, which is not a regular file"
        fi

        refuse_names "$WORK/artifact" "$PRIVATE_FILE_NAMES" \
            "private/local file shipped inside built artifact"
        # Shell scripts (like this audit) must not ship in artifacts.
        refuse_names "$WORK/artifact" '[.]sh$' \
            "shell script shipped inside built artifact"

        scan_classified "$WORK/artifact" "$ARTIFACT_DIR" artifact \
            "built artifact" \
            "a binary file inside the built artifact" \
            "a wide-encoded file inside the built artifact" \
            "a name or link target inside the built artifact"
    fi
fi

if [ "$FAILURES" -gt 0 ]; then
    echo "Public release audit FAILED with $FAILURES finding(s)." >&2
    exit 1
fi
# Written last, and only here. A manifest is a statement that these exact
# bytes passed, so a run that did not pass must not leave one behind for a
# later step to verify against and believe.
if [ -n "$MANIFEST" ]; then
    if ! cp "$WORK/digests.txt" "$MANIFEST"; then
        echo "AUDIT FAIL: could not write the digest manifest to $MANIFEST" >&2
        exit 1
    fi
    echo "Digest manifest written to $MANIFEST"
fi
echo "Public release audit passed."
