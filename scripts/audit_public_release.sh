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
# in every mode, and --manifest needs a mode that scans artifacts. Run it
# from the top of the repository, with git and python (or python3) on PATH.
#
# The rule throughout: whatever this cannot read, or cannot make sense of,
# fails the audit. It is here to stop a maintainer publishing a private
# string by accident, so it does not try to understand every way a file can
# be put together; it asks for the plain shapes this project's own build
# and git produce and refuses the rest.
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
#
# Each of the two must also be nothing but its members: one compressed
# stream holding one tar archive, or zip entries laid end to end, with no
# comment and no stray bytes anywhere. The only extension records let
# through are the tar ones a plain file can need -- a long name, a large
# size, a precise time, an owner -- and a zip entry may carry none. The
# scans read what unpacks, so anything in the file that does not unpack
# would be published unread (see unpack.py below).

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
# they would scan nothing and the audit would pass vacuously. The answer is
# read, not just the exit status: inside the .git directory the command
# succeeds and says "false".
#
# And it has to be the top of the work tree. git ls-files lists what is
# under the current directory, so from a subdirectory the audit would read
# that subtree, report it clean and say nothing about the rest of the
# repository. The second line of the answer is the path from the top down
# to here, which is empty at the top.
case "$(git rev-parse --is-inside-work-tree --show-prefix 2> /dev/null)" in
    true) ;;
    true*)
        echo "AUDIT FAIL: run this from the top of the repository;" \
            "from a subdirectory only that subtree would be scanned." >&2
        exit 1
        ;;
    *)
        echo "AUDIT FAIL: not inside a git work tree; tracked-file scans cannot run." >&2
        exit 1
        ;;
esac

# One interpreter, found once. Where only python3 exists, a bare "python"
# is "command not found" -- and a check written as "if python ...; then
# refuse" reads a missing interpreter as permission to carry on.
PYTHON=""
for candidate in python python3; do
    if command -v "$candidate" > /dev/null 2>&1; then
        PYTHON="$candidate"
        break
    fi
done
if [ -z "$PYTHON" ]; then
    echo "AUDIT FAIL: neither python nor python3 is on PATH." >&2
    exit 1
fi

# Stop the run unless the manifest path is known to lie outside dist/.
# Args: <what has not been done yet, to finish the message with>
#
# dist/ has to hold exactly the two distributions, and that is checked
# long before the manifest is written -- so a manifest written into it
# would be a third entry that no check ever saw and that every upload of
# the whole directory would take. And whatever is at the path is deleted
# before the run starts, which inside dist/ is a distribution.
#
# The path is read three ways, because that is how many ways it is used.
# The system follows a link where it stands and takes ".." from where the
# link led, so the path is walked in that order: taking ".." out of the
# spelling first judges a directory the path never goes near. Followed to
# its end, it is where a copy lands, since a copy writes through a link in
# the last place. Followed as far as its directory, it is the entry a
# removal takes away, link or not. And the spelling alone, with ".." taken
# out of it, is what a tool that reads paths the other way round would use.
#
# Each directory above each of the three is then compared with dist/, by
# name and by identity. The name is all there is to go on while dist/ does
# not exist yet; identity is what sees through another spelling on a volume
# that ignores case, or a second path to the same directory.
#
# "Inside" has an exit status of its own. Anything that is neither answer
# stops the run: only "nothing is there" means a path leads nowhere yet,
# and any other failure to look is a question left open, not a "no".
keep_manifest_out_of_dist() {
    local status
    "$PYTHON" - "$MANIFEST" <<'PY'
import os
import sys


def followed(path):
    """Return *path* as the system reads it, links before "..".

    Step by step, and not by the library call that resolves a whole path
    at once: on Windows that call takes ".." out of the spelling first,
    while the shell this runs under follows the link first.
    """
    drive, rest = os.path.splitdrive(os.path.join(os.getcwd(), path))
    here = drive + os.sep
    for part in rest.replace(os.altsep or os.sep, os.sep).split(os.sep):
        if part == "..":
            here = os.path.dirname(here)
        elif part not in ("", "."):
            here = os.path.realpath(os.path.join(here, part))
    return here


def above(path):
    """Yield *path* and every directory it is in, innermost first."""
    while True:
        yield path
        parent = os.path.dirname(path)
        if parent == path:
            return
        path = parent


def is_dist(path, names):
    if os.path.normcase(path) in names:
        return True
    try:
        return os.path.samefile(path, "dist")
    except (FileNotFoundError, NotADirectoryError):
        # One of the two is not there, so they are not the same place.
        # No other error is caught: it would not be an answer.
        return False


try:
    given = sys.argv[1]
    readings = {
        followed(given),
        os.path.join(
            followed(os.path.dirname(given) or "."), os.path.basename(given)
        ),
        os.path.abspath(given),
    }
    names = {
        os.path.normcase(path)
        for path in (followed("dist"), os.path.abspath("dist"))
    }
    inside = any(
        is_dist(place, names) for reading in readings for place in above(reading)
    )
except Exception as error:
    # The kind of failure and nothing else: its text carries the path.
    print(f"     {type(error).__name__}", file=sys.stderr)
    sys.exit(1)
sys.exit(3 if inside else 0)
PY
    status=$?
    if [ "$status" -eq 3 ]; then
        echo "$USAGE" >&2
        echo "  --manifest must not write inside dist/" >&2
        exit 2
    elif [ "$status" -ne 0 ]; then
        echo "AUDIT FAIL: could not tell whether the manifest path is inside" \
            "dist/; $1." >&2
        exit 1
    fi
}

if [ -n "$MANIFEST" ]; then
    # Asked before anything is removed: the next thing done with this path
    # is deleting whatever is at it.
    keep_manifest_out_of_dist "nothing was removed"
    # Cleared before any work, not left for the end. A run that fails
    # exits without writing one, and an earlier run's file sitting there
    # would be picked up by whatever verifies "the" manifest next -- which
    # is the whole point of the file, so a stale one is worse than none.
    #
    # A link whose target is missing does not "exist" and is cleared all
    # the same: the manifest would otherwise be written through it, to
    # wherever it points, or not be written at all.
    if { [ -e "$MANIFEST" ] || [ -L "$MANIFEST" ]; } && ! rm -f "$MANIFEST"; then
        echo "AUDIT FAIL: could not clear the earlier manifest." >&2
        exit 1
    fi
fi

WORK=$(mktemp -d)
if [ -z "$WORK" ] || [ ! -d "$WORK" ]; then
    echo "AUDIT FAIL: could not create a temporary working directory." >&2
    exit 1
fi
trap 'rm -rf "$WORK"' EXIT
# Absolute, whatever TMPDIR was: the helpers below change directory.
WORK=$(cd "$WORK" && pwd)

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
#
# The exceptions below this point are for the three leak shapes, and each
# one excuses a matched value, never the line it is on. They are applied to
# records of the form "file:line:match", where the match is the text the
# pattern matched and nothing else, and each is anchored to the end of the
# record. An exception that read the whole line let a harmless value excuse
# a harmful one beside it: an example hostname next to a real one, or a
# pinned action's commit next to a password in a comment.
#
# Real-looking Moodle hostnames; example domains are excused.
PAT_MOODLE_HOST='moodle[.][a-z0-9-]+[.](ac[.][a-z]+|edu[a-z.]*|org|com|net)'
ALLOW_EXAMPLE_HOST=':moodle[.]example[.][a-z0-9.-]+$'
# Local absolute paths that identify a developer machine; the generic
# placeholder username "user" is excused (used in test fixtures/docs).
PAT_LOCAL_PATH='[A-Z]:\\+Users\\+[A-Za-z]|/home/[a-z]+/|/Users/[a-z]+/'
ALLOW_PLACEHOLDER_PATH=':(/home/user/|/Users/user/)$'
# Obvious credential shapes: long hex tokens, key markers, inline secrets.
# The two ends of the hex run are spelled out rather than written as a word
# boundary. What a word boundary makes of a byte above 0x7f differs between
# grep builds even in the C locale -- one of them reads such a byte as a
# letter, so a token followed by a curly quote was not a match at all --
# while "not an ASCII letter, digit or underscore" means the same thing to
# every one of them.
PAT_CREDENTIALS='(^|[^A-Za-z0-9_])[a-f0-9]{32,}($|[^A-Za-z0-9_])|BEGIN (RSA|OPENSSH|EC|DSA) PRIVATE KEY|(api|access|auth)[_-]?token["'"'"']?[[:space:]]*[:=][[:space:]]*["'"'"']?[A-Za-z0-9]{8,}|password[[:space:]]*=[[:space:]]*[A-Za-z0-9]{6,}'
# A GitHub Action pinned by full commit ("uses: owner/repo@<40-hex>") is a
# long hex run that is meant to be there. It is matched as one value, pin
# and all, so that it can be excused as that value: scanning for it first
# keeps the commit from being reported as a bare hex run, and leaves
# anything else on the line to be matched, and reported, in its own right.
# It runs to the end of the hex and takes nothing after it -- a match that
# swallowed the next character would swallow the left edge of a token
# written straight after the pin -- and the exception below then asks for
# forty characters exactly, so a longer run is not a commit and not excused.
PAT_PINNED_ACTION='uses:[[:space:]]+[^[:space:]]+@[a-f0-9]{40,}'
# Excused credential shapes, in file contents only: a pinned action, and a
# bare hex run in a file whose business is hashes. A token assignment in a
# lock file is not a hash, and neither exception is ever applied to a name
# or a link target -- a path that merely ends in "uv.lock" proves nothing
# about a hex run earlier in it.
ALLOW_HASHES='(^|/)(uv[.]lock|poetry[.]lock|package-lock[.]json|[^/:]*[.]dist-info/RECORD):[0-9]+:[^A-Za-z0-9_]?[a-f0-9]{32,}[^A-Za-z0-9_]?$|:[0-9]+:uses:[[:space:]]+[^[:space:]@]+@[a-f0-9]{40}$'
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
# the full pattern set, in addition to the raw bytes. Deciding that a file
# is prose is deliberately strict, by BOM or by the NUL cadence plus a
# decode that has to come out printable, because wide text gets the prose
# patterns and mistaking a compressed blob for text is the false positive
# that stops a release.
#
# The leak shapes do not wait on that decision. Every file with a NUL byte
# is scanned for them a second time with its NUL bytes removed, and a file
# that opens with a byte-order mark is decoded and scanned for them however
# badly it decodes. A wide file with one byte too many, or too much in it
# that is not printable, is still a file somebody may have pasted a token
# into.
#
# Names are scanned as well as contents. A credential can be the file name,
# or the target of a symbolic link -- and a link's target is all git stores
# and all an artifact ships, so following it reads a file that was never
# the thing to look at. A link's name and its target are scanned as two
# separate strings; the link is not followed. Anything in an artifact that is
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
#   .salvaged NUL list of files that carry a byte-order mark but do not
#             decode cleanly, decoded into .decoded.d/ as far as they go,
#             for the leak shapes
#   .stripped NUL list of the same opaque files copied into .stripped.d/
#             with every NUL byte removed, for the leak shapes again
#   .paths    one line per entry, in the order given: its name, for
#             scanning names
#   .targets  one line per symbolic link: its target, which is scanned
#             and never followed
#   .wide     one line per decoded file, naming the encoding found
#   .links    one line per symbolic link, as "path -> target", for display
#
# Every path in every list is relative: to <root>, or to .decoded.d/ for
# the decoded copies. The scans change into that directory to read them.
# An absolute path would be printed as the place of a finding, and the
# absolute form of a temporary directory is a home-directory path on a
# Windows runner -- one of the shapes being scanned for, so it would be
# withheld from the very message it was meant to locate.
#
# Every regular file is read in full; a file that cannot be read, or whose
# name cannot be listed on a line of its own, is reported and makes this
# exit 4, so it fails the audit instead of dropping out of the scan.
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
# A complaint about a file has the file's name in it, and goes out as the
# bytes the name is. Left to itself the stream spells a byte that is not
# valid text as an escape -- a backslash, a letter and four hex digits --
# and those run on into a token written straight after them. That makes
# one longer word, which is not a token, and the line is printed whole.
sys.stderr.reconfigure(encoding="utf-8", errors="surrogateescape")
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
    """Return (codec, text, whether it reads as prose), or None.

    A byte-order mark is the file saying what it is, so a file that has
    one is always decoded and its text always scanned for the leak shapes
    -- with replacement characters where it does not decode, and without
    a trailing unit that was cut short. One stray byte at the end used to
    be enough to have the whole file scanned only as bytes that could not
    match. Whether the text is clean enough for the prose patterns is the
    separate, strict question.
    """
    for mark, codec in BOMS:
        if blob.startswith(mark):
            body = blob[len(mark):]
            text = decoded(body, codec)
            if text is not None:
                return codec, text, True
            width = 4 if "32" in codec else 2
            body = body[:len(body) - len(body) % width]
            return codec, body.decode(codec, errors="replace"), False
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
            return codec, text, True
    return None


text = []
binary = []
decoded_files = []
salvaged = []
stripped = []
paths = []
targets = []
wide = []
links = []
errors = []


def line(value):
    """*value* as one line of a list that is read a line at a time."""
    return value.replace("\r", "?").replace("\n", "?")


os.chdir(root)
for entry in entries:
    try:
        relative = os.fsdecode(entry)
    except UnicodeDecodeError:
        # Only where the file system's names are Unicode to begin with: a
        # name that is not UTF-8 cannot be a file there.
        paths.append("?")
        errors.append(f"entry {len(paths)} has a name that cannot be read here")
        continue
    if relative.startswith("./"):
        relative = relative[2:]
    # One line per entry, whatever happens to it below, so a position in
    # .paths is a position in the list that was handed in.
    paths.append(line(relative))
    if relative != line(relative):
        # The lists of names are read a line at a time, so this one would
        # be read as two names that do not exist. The name is not printed:
        # there is no telling what the second line of it would say.
        errors.append(
            f"entry {len(paths)} has a line break in its name and cannot be "
            "reported by line"
        )
        continue

    # A link is its target, and the target string is the whole of what git
    # stores and what an archive ships. Reading through it would scan some
    # other file instead and leave the link itself unexamined. The name
    # and the target are kept apart: glued together, a link called ".env"
    # stopped ending in ".env" as far as the name rules could tell.
    if os.path.islink(relative):
        try:
            target = os.readlink(relative)
        except OSError as error:
            errors.append(f"cannot read the link {relative}: {error}")
            continue
        targets.append(line(target))
        links.append(line(f"{relative} -> {target}"))
        continue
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
    # The same bytes with every NUL taken out, for the leak shapes. That is
    # what wide text is to a byte scan -- ASCII with NULs between the
    # letters -- and it asks nothing of the file: no byte-order mark, no
    # even length, no share of it that has to be printable. The decoding
    # below declines an unmarked file for any of those reasons, and a file
    # it declined used to be scanned only as bytes that could not match.
    copy = f"{prefix}.stripped.d/{relative}"
    os.makedirs(os.path.dirname(copy) or ".", exist_ok=True)
    with open(copy, "wb") as handle:
        handle.write(blob.replace(b"\0", b""))
    stripped.append(os.fsencode(relative))
    found = wide_text(blob)
    if found is None:
        continue
    codec, content, prose = found
    copy = f"{decoded_root}/{relative}"
    os.makedirs(os.path.dirname(copy) or ".", exist_ok=True)
    with open(copy, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)
    if prose:
        decoded_files.append(os.fsencode(relative))
        wide.append(f"{relative} ({codec})")
    else:
        salvaged.append(os.fsencode(relative))
        wide.append(f"{relative} ({codec}, not cleanly: leak shapes only)")

for name, group in (
    ("text", text), ("binary", binary), ("decoded", decoded_files),
    ("salvaged", salvaged), ("stripped", stripped),
):
    with open(f"{prefix}.{name}", "wb") as handle:
        for path in group:
            handle.write(path + b"\0")
# A name need not be valid UTF-8. It was read as bytes and is written back
# as the same bytes, which is all a byte scan needs of it.
for name, lines in (
    ("paths", paths), ("targets", targets), ("wide", wide), ("links", links),
):
    with open(
        f"{prefix}.{name}", "w", encoding="utf-8",
        errors="surrogateescape", newline="\n",
    ) as handle:
        for entry in lines:
            handle.write(entry + "\n")

for message in errors:
    print(message, file=sys.stderr)
# 4, not 1: the lists are written and the scans can run over them. Any
# other failure is this program dying before it wrote them.
sys.exit(4 if errors else 0)
PY

# Unpack one distribution into a directory of its own -- after checking
# that it is the plain thing a build writes, and nothing more.
#
# The audit reads a distribution through its members: it unpacks them and
# scans what lands on disk. So anything in the file that is not a member's
# body, and any member that does not land as itself, is published without
# being read. This does not try to parse every such thing. It requires the
# shape `python -m build` produces, refuses the rest, and hands the bytes
# of an sdist that are not a member's body to the leak-shape scan as well,
# which reads headers, padding and extension records without having to
# understand them.
#
# An sdist must be one gzip member -- nothing after it, no header fields
# but the file name a build writes -- holding one tar stream that ends in
# its end marker and zero padding. A second stream after the first, or
# members after a header the reader gave up on, would otherwise never be
# listed at all.
#
# A wheel must be local records laid end to end from the first byte, then
# the central directory, then the end record, and nothing else: no archive
# or entry comment, no extra field, nothing before, between or after. Each
# entry's two records must agree, and its compressed bytes must end where
# they say and inflate to the length they say -- a reader that stops at
# the declared size never sees what was stored past it.
#
# A member must be a regular file or an empty directory, under a relative
# path of its own, with no extended header beyond the few a plain file
# needs:
#
#   - A symbolic or hard link, a device, a FIFO, a sparse file: unpacking
#     one is where the platforms part company. One tar creates a link;
#     another, where links need a privilege, copies the target in its
#     place or stops because the target does not exist; and unpacking a
#     wheel turns a link entry into an ordinary file holding the target's
#     path. Read from the member list the answer is the same everywhere.
#   - A name listed twice, or two names that differ only in letter case.
#     The later one overwrites the earlier -- for the second kind, on any
#     file system that ignores case -- so the earlier member is in the
#     archive, is not on disk, and is never scanned.
#   - An absolute path, a drive, or a path that climbs out with "..".
#   - A name with a NUL or a line break in it, which is cut short or split
#     by whatever reads it next. That is the name as the tar reader hands
#     it over: in a tar header a NUL ends the name, so whatever the field
#     holds after one is not part of it. Those bytes belong to the header,
#     and are scanned with everything else outside the members' bodies.
#
# Nothing is written until all of that has passed. Then every member is
# written with a create-only open, so two members cannot land on one file
# whatever the file system makes of their names, and the files on disk are
# compared with the names in the list. A member that did not arrive under
# its own name fails the audit, because the scans read the disk.
#
# Besides the unpacked files it leaves, for the caller to scan:
#   <raw>/    the sdist's gzip header, and its tar stream with the
#             members' bodies blanked out. There is no such file for a
#             wheel: once the layout above has passed, every byte of one
#             is a member's body, a member's name, or a fixed field too
#             short to hold anything.
#   <notes>/  every member name exactly as the archive spells it,
#             directories included, and the account names in tar headers
#
# Exit status: 0 unpacked, 3 refused for what the archive holds, anything
# else could not be read. A complaint names the member and never a link's
# target; the caller shows each line through show_safely.
cat > "$WORK/unpack.py" <<'PY'
import io
import os
import shutil
import stat
import struct
import sys
import tarfile
import zipfile
import zlib

kind, archive, destination, raw, notes = sys.argv[1:6]
# Names go out as the bytes they are, in what is printed and in the two
# lists written below: spelled as an escape, a byte that is not valid text
# ends in hex digits that run on into a token written after it, and the
# longer word that makes is neither found in a name nor kept out of a log.
sys.stderr.reconfigure(encoding="utf-8", errors="surrogateescape")

REFUSED = 3
NOT_A_FILE = "a member that is neither a file nor a directory"
# The extended-header records a tar writer needs for a plain file: a long
# or non-ASCII name, a large size, a precise time, an owner. Anything else
# is a place for free text that no reader shows.
PAX_KEYS = {
    "path", "linkpath", "size", "mtime", "atime", "ctime",
    "uid", "gid", "uname", "gname",
}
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
LOCAL_RECORD = struct.Struct("<4s5H3L2H")
END_RECORD = struct.Struct("<4s4H2LH")


def stop(status, lines):
    for line in lines:
        print(line, file=sys.stderr)
    sys.exit(status)


def keep(name, blob):
    with open(os.path.join(raw, name), "wb") as sink:
        sink.write(blob)


def tar_stream(blob):
    """Return the one tar stream in *blob*, a gzip file of the plain kind."""
    if blob[:3] != b"\x1f\x8b\x08":
        raise ValueError("not gzip")
    # Bit 3 is the original file name, which the tar writer always sets.
    # The comment and extra fields are places for text that no build fills.
    if blob[3] & ~0x08:
        stop(REFUSED, ["its gzip header carries fields a build does not write"])
    body = blob.index(b"\0", 10) + 1 if blob[3] & 0x08 else 10
    keep("sdist.gzip-header", blob[:body])
    inflater = zlib.decompressobj(wbits=31)
    stream = inflater.decompress(blob) + inflater.flush()
    if not inflater.eof:
        raise EOFError("the compressed stream is cut short")
    if inflater.unused_data:
        stop(REFUSED, ["bytes follow the one compressed stream an sdist is"])
    return stream


def tar_members(handle, outside):
    """Yield (name, what is wrong with its kind, is a file, how to read it).

    *outside* is the tar stream, and each file's body is blanked out of it
    as the file is listed: what is left is everything the scans of the
    unpacked files will not read.
    """
    owners = set()
    for member in handle.getmembers():
        owners.update((member.uname, member.gname))
        if member.sparse is not None:
            yield member.name, "a sparse file", False, None
        elif set(member.pax_headers) - PAX_KEYS:
            wrong = "under an extended header a build does not write"
            yield member.name, wrong, False, None
        elif member.type in (tarfile.REGTYPE, tarfile.AREGTYPE):
            outside[member.offset_data:member.offset_data + member.size] = bytes(
                member.size
            )
            yield member.name, None, True, lambda m=member: handle.extractfile(m)
        elif member.type == tarfile.DIRTYPE:
            wrong = "a directory that carries data" if member.size else None
            yield member.name, wrong, False, None
        else:
            yield member.name, TAR_KINDS.get(member.type, NOT_A_FILE), False, None
    with open(os.path.join(notes, "sdist.owners"), "w", encoding="utf-8",
              errors="surrogateescape", newline="\n") as sink:
        for owner in sorted(owners - {""}):
            # One line each, and nothing in it that the printing would
            # drop: an extended header can put any byte in such a name.
            for unprintable in "\r\n\0":
                owner = owner.replace(unprintable, "?")
            sink.write(owner + "\n")


def zip_layout(handle, blob):
    """Return what is wrong with where the wheel's bytes are, if anything."""
    if handle.comment:
        return ["the archive carries a comment"]
    problems = []
    position = 0
    entries = sorted(handle.infolist(), key=lambda info: info.header_offset)
    for info in entries:
        name = info.orig_filename
        if info.header_offset != position:
            return problems + [
                f"{name}: it does not start where the entry before it ends"
            ]
        (mark, _, flags, method, _, _, checksum, packed, size, name_length,
         extra_length) = LOCAL_RECORD.unpack_from(blob, position)
        body = position + LOCAL_RECORD.size + name_length + extra_length
        spelled = blob[position + LOCAL_RECORD.size:body - extra_length].decode(
            "utf-8" if flags & 0x800 else "cp437"
        )
        if (
            mark != b"PK\x03\x04" or flags & ~0x800 or flags != info.flag_bits
            or extra_length or info.extra or info.comment or spelled != name
            or method != info.compress_type
            or (checksum, packed, size)
            != (info.CRC, info.compress_size, info.file_size)
        ):
            problems.append(
                f"{name}: its two records disagree, or carry a comment, an "
                "extra field or a flag that a build does not write"
            )
        elif info.is_dir() and (packed or size):
            problems.append(f"{name}: a directory entry that carries data")
        elif method == zipfile.ZIP_STORED:
            if packed != size:
                problems.append(f"{name}: stored at a length it does not declare")
        elif method == zipfile.ZIP_DEFLATED:
            # Inflated to the stream's own end, not to the declared size:
            # the reader that unpacks stops at the size it was told.
            inflater = zlib.decompressobj(-15)
            plain = inflater.decompress(blob[body:body + packed]) + inflater.flush()
            if (not inflater.eof or inflater.unused_data or len(plain) != size
                    or zlib.crc32(plain) != checksum):
                problems.append(
                    f"{name}: its compressed bytes do not end where its record says"
                )
        else:
            problems.append(f"{name}: a compression a wheel build does not use")
        position = body + packed
    end = len(blob) - END_RECORD.size
    if end < position:
        return problems + ["the end record is missing or overlaps the entries"]
    mark, _, _, _, count, directory_size, directory, comment = END_RECORD.unpack_from(
        blob, end
    )
    if (mark != b"PK\x05\x06" or comment or count != len(entries)
            or directory != position or directory + directory_size != end):
        problems.append(
            "its directory does not start where the last entry ends, or "
            "something follows the end record"
        )
    return problems


def zip_members(handle):
    for info in handle.infolist():
        # The upper half of the external attributes is a Unix mode when
        # the archive was written on one, and that is where a link entry
        # says it is a link. Zero means no type was recorded.
        recorded = stat.S_IFMT(info.external_attr >> 16)
        name = info.orig_filename
        if info.is_dir():
            wrong = None if recorded in (0, stat.S_IFDIR) else NOT_A_FILE
            yield name, wrong, False, None
        elif recorded in (0, stat.S_IFREG):
            yield name, None, True, lambda i=info: handle.open(i)
        else:
            yield name, ZIP_KINDS.get(recorded, NOT_A_FILE), False, None


def unpack(members, problems=()):
    problems = list(problems)
    files = []
    exact = set()
    folded = set()
    spelled = []
    for name, wrong, is_file, reader in members:
        if "\0" in name or "\r" in name or "\n" in name:
            # Cut short, or split in two, by whatever reads it next. It
            # is not printed and not scanned as a name: refused instead.
            problems.append("a member whose name holds a NUL or a line break")
            continue
        if not name:
            # What the reader makes of a directory called "/".
            problems.append("a member with no name at all")
            continue
        # Both separators, on every platform: a backslash is a separator
        # to the file system this may be unpacked on next.
        plain = name.replace("\\", "/")
        parts = [part for part in plain.split("/") if part not in ("", ".")]
        key = "/".join(parts)
        # As the archive spells it, and as it will be unpacked if that is
        # not the same thing: both are names somebody will read.
        spelled.extend([name] if key in ("", name) else [name, key])
        if wrong:
            problems.append(f"{name}: {wrong}, not a plain file")
        if plain.startswith("/") or (
            parts and parts[0][1:2] == ":" and parts[0][0].isalpha()
        ):
            problems.append(f"{name}: an absolute path")
            continue
        if not parts:
            # The archive's own root, listed as a directory, is nothing
            # to unpack. A file there has no name to be written under.
            if is_file:
                problems.append(f"{name}: a file with no name")
            continue
        if ".." in parts:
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
    # Every name, directories included, for the caller's scan of names: a
    # directory is never written out as a file, so its name would
    # otherwise be published without being read.
    with open(os.path.join(notes, f"{kind}.names"), "w", encoding="utf-8",
              errors="surrogateescape", newline="\n") as sink:
        for name in spelled:
            sink.write(f"{kind}/{name}\n")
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
            f"what is on disk is not what the archive lists: {len(listed - arrived)} "
            f"member(s) did not arrive under their own names and "
            f"{len(arrived - listed)} file(s) are there unlisted"
        ])


try:
    for directory in (destination, raw, notes):
        os.makedirs(directory, exist_ok=True)
    with open(archive, "rb") as source:
        blob = source.read()
    if kind == "sdist":
        stream = tar_stream(blob)
        outside = bytearray(stream)
        with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as handle:
            members = list(tar_members(handle, outside))
            keep("sdist.tar-outside-members", outside)
            # The reader stops, without complaint, at the end marker, at
            # the first header it cannot make sense of, or where the
            # stream runs out. So the marker is asked for -- two blocks of
            # zeros where the reader stopped -- and without it nothing
            # says the archive is all there: cut off cleanly after a
            # member, it reads as a shorter archive. (Cut off part of the
            # way through a member, it is the reader that objects.) Then
            # all that may follow the marker is more zero padding.
            ending = []
            if len(stream) < handle.offset + 1024:
                ending.append(
                    "its tar stream has no end marker after its last member"
                )
            elif len(stream) % 512 or any(stream[handle.offset:]):
                ending.append(
                    "its tar stream does not end where its member list does: "
                    "something other than padding follows the last member read"
                )
            unpack(members, ending)
    else:
        with zipfile.ZipFile(io.BytesIO(blob)) as handle:
            unpack(zip_members(handle), zip_layout(handle, blob))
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
#
# If the check itself cannot be made, nothing is shown. There is no
# pipeline in here whose failure could go unnoticed and leave every line
# looking safe to print.
#
# NUL bytes are taken out first, because the loop that prints a line drops
# them: a token with a NUL in the middle of it is no match to the search,
# and is whole again by the time it is printed. What is searched has to be
# what is printed.
#
# The search writes the numbers of the lines to withhold, and a loop reads
# them back. A loop ends the same way whether its input has run out or
# could not be read, and a number it never heard is a line printed as it
# stands. So the reading is held to two things it did not produce itself:
# the search's own word on whether anything matched, and the length of the
# list it wrote. If they do not agree with what was read, nothing is shown.
show_safely() {
    local hits number line status found
    if ! tr -d '\0' > "$WORK/show.in"; then
        echo "     (not shown: these lines could not be checked for what they hold)"
        return 0
    fi
    [ -s "$WORK/show.in" ] || return 0
    grep -naE -- "$PAT_LEAK_SHAPES" "$WORK/show.in" > "$WORK/show.hit" 2> /dev/null
    status=$?
    if [ "$status" -gt 1 ] || [ ! -f "$WORK/show.hit" ]; then
        echo "     (not shown: these lines could not be checked for what they hold)"
        return 0
    fi
    hits=" "
    found=0
    while IFS=: read -r number line || [ -n "$number" ]; do
        hits="$hits$number "
        found=$((found + 1))
    done < "$WORK/show.hit"
    if { [ "$status" -eq 0 ] && [ "$found" -eq 0 ]; } \
        || ! line=$(wc -l < "$WORK/show.hit") || [ "$found" -ne "$line" ]; then
        echo "     (not shown: these lines could not be checked for what they hold)"
        return 0
    fi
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

# Sort the paths on stdin into the lists the scans read. The status says
# whether those lists exist: 0, or 4 when some file could not be read. On
# anything else the program died first, and the caller must not go on to
# scan lists that were never written -- a missing list reads as an empty
# one, and an empty list is a clean scan.
classify_paths() {
    local status
    "$PYTHON" "$WORK/classify.py" "$1" "$2" 2> "$WORK/classify.err"
    status=$?
    # Its complaints name files, so they are shown the same careful way.
    show_safely < "$WORK/classify.err" >&2
    return "$status"
}

# Count the entries of the NUL-delimited list file "$1" into LIST_LENGTH,
# without reading them: one NUL ends each. Two commands and no pipeline, so
# that neither can fail unseen.
list_length() {
    tr -cd '\0' < "$1" > "$WORK/list.ends" || return 1
    LIST_LENGTH=$(wc -c < "$WORK/list.ends") || return 1
}

# Fill LIST_PATHS from the NUL-delimited list file "$1", each path with
# "./" in front of it. grep reads an operand of "-" as standard input even
# after "--", so a tracked file of that name was never opened: grep read
# the empty stdin of a CI job instead and reported no match.
#
# It fails unless it read as many entries as the list has ends. The loop
# stops the same way at the end of the list as at a read that failed, and
# drops a last entry that has no end to it; either would be files that are
# never opened, in a run that says nothing about them. An entry with no
# end is therefore counted too, which makes one more than there are ends.
read_list() {
    LIST_PATHS=()
    [ -f "$1" ] || return 1
    while IFS= read -r -d '' entry || [ -n "$entry" ]; do
        LIST_PATHS+=("./$entry")
    done < "$1"
    list_length "$1" && [ "${#LIST_PATHS[@]}" -eq "$LIST_LENGTH" ]
}

# Reduce the matches in "$WORK/scan.out" to the ones the exception does
# not excuse, and name the file that holds them in SCAN_HITS. What the
# exception reads is filtered and counted here and goes no further.
# Args: <label> <allow-regex, or empty>
keep_unallowed() {
    local status
    SCAN_HITS="$WORK/scan.out"
    [ -n "$2" ] || return 0
    SCAN_HITS="$WORK/scan.hit"
    grep -vaE -- "$2" "$WORK/scan.out" > "$WORK/scan.hit" 2> "$WORK/scan.err"
    status=$?
    if [ "$status" -gt 1 ] || [ -s "$WORK/scan.err" ]; then
        : > "$WORK/scan.hit"
        fail "could not apply the exceptions for: $1"
    fi
}

# Grep helper over a classified list.
# Args: <root> <prose|text|bytes> <list-file> <label> <extended-regex> [<allow-regex>]
#
# "prose" is for the two patterns that look for ordinary English: the
# whole matching line is what the exception reads, because the exception
# is a marker somebody put on that line. "text" and "bytes" are for the
# leak shapes, and use -o so that each match is a record of its own and an
# exception can excuse that value alone. A finding in text is reported as
# file:line; in a file that carries a NUL byte, where a line means
# nothing, as the file.
scan_list() {
    local root="$1" shape="$2" list="$3" label="$4" pattern="$5" allow="${6:-}"
    local flags=-onHEa where='s/^[.]\/([^:]+:[0-9]+):.*$/\1/p'
    local total offset status hidden
    [ "$shape" != prose ] || flags=-nHEa
    [ "$shape" != bytes ] || where='s/^[.]\/([^:]+):.*$/\1/p'
    if ! read_list "$list"; then
        fail "could not read the list of files to scan for: $label"
        return 0
    fi
    total=${#LIST_PATHS[@]}
    [ "$total" -gt 0 ] || return 0
    # A hundred paths at a time. One grep over every path is simpler, but
    # an artifact carries a few hundred members and Windows refuses a
    # command line past about 32k characters -- and the entire point of
    # this function is that the scan actually runs. -H is why a batch of
    # one still prints the file name, so the exceptions see the same
    # shape of record however the batches fall.
    : > "$WORK/scan.out"
    offset=0
    while [ "$offset" -lt "$total" ]; do
        batch=("${LIST_PATHS[@]:offset:100}")
        (cd "$root" && grep "$flags" -- "$pattern" "${batch[@]}" < /dev/null) \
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
    [ -s "$SCAN_HITS" ] || return 0
    # The place only. A record that does not come apart as file:line
    # prints nothing rather than itself: the one way to get such a record
    # is a colon in the file name, and printing it whole would print the
    # text after it.
    sed -n -E "$where" "$SCAN_HITS" > "$WORK/scan.where"
    hidden=$(($(wc -l < "$SCAN_HITS") - $(wc -l < "$WORK/scan.where")))
    uniq "$WORK/scan.where" | show_safely >&2
    if [ "$hidden" -gt 0 ]; then
        echo "     (and $hidden more, in a file whose name cannot be told" \
            "apart from the text after it)" >&2
    fi
    fail "$label"
}

# The same patterns over the names themselves, or over link targets.
# Args: <list-file> <tracked|target|artifact> <label> <extended-regex> [<allow-regex>]
#
# A name that matches is the match, so it is not printed. It is given by
# where it is instead: for a tracked file its position in git's own
# listing, which anybody with the checkout can turn back into the name,
# and for an artifact member the archive it came out of.
scan_names() {
    local list="$1" kind="$2" label="$3" pattern="$4" allow="${5:-}"
    local status hit shown="" where
    if [ ! -f "$list" ]; then
        fail "could not read the list of names to scan for: $label"
        return 0
    fi
    [ -s "$list" ] || return 0
    grep -onaE -- "$pattern" "$list" > "$WORK/scan.out" 2> "$WORK/scan.err"
    status=$?
    if [ "$status" -gt 1 ] || [ -s "$WORK/scan.err" ]; then
        show_safely < "$WORK/scan.err" >&2
        fail "could not scan every name for: $label"
        return 0
    fi
    keep_unallowed "$label" "$allow"
    [ -s "$SCAN_HITS" ] || return 0
    while IFS= read -r hit; do
        hit=${hit%%:*}
        # One line for a name, however many times the pattern matched it.
        case "$shown" in *" $hit "*) continue ;; esac
        shown="$shown $hit "
        case "$kind" in
            tracked)
                echo "     tracked name $hit (not shown: the name is the match;" \
                    "see it with: git ls-files | sed -n '${hit}p')" >&2
                ;;
            target)
                echo "     the target of a tracked link (not shown: the target" \
                    "is the match)" >&2
                ;;
            *)
                where=$(sed -n "${hit}p" "$list")
                case "$where" in
                    sdist/*) where="the sdist" ;;
                    wheel/*) where="the wheel" ;;
                    *) where="an artifact" ;;
                esac
                echo "     a name inside $where (not shown: the name is the match)" >&2
                ;;
        esac
    done < "$SCAN_HITS"
    fail "$label"
}

# Fail if any name in the list matches a pattern that is about names
# alone. These are names that must not be there, not secrets, so they are
# printed -- through show_safely, like every other name.
# Args: <list-file> <extended-regex> <label>
refuse_names() {
    local status
    if [ ! -f "$1" ]; then
        fail "could not read the list of names to check for: $3"
        return 0
    fi
    [ -s "$1" ] || return 0
    grep -aE -- "$2" "$1" > "$WORK/names.hit" 2> "$WORK/scan.err"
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

# The three leak shapes over one list of files.
# Args: <root> <text|bytes> <list-file> <where, for labels>
scan_leaks() {
    scan_list "$1" "$2" "$3" "non-example Moodle hostname in $4" \
        "$PAT_MOODLE_HOST" "$ALLOW_EXAMPLE_HOST"
    scan_list "$1" "$2" "$3" "local absolute path in $4" \
        "$PAT_LOCAL_PATH" "$ALLOW_PLACEHOLDER_PATH"
    scan_list "$1" "$2" "$3" "credential-shaped string in $4" \
        "$PAT_PINNED_ACTION|$PAT_CREDENTIALS" "$ALLOW_HASHES"
}

# The full pattern set over one list of text files.
# Args: <root> <list-file> <where, for labels>
scan_full() {
    scan_list "$1" prose "$2" "non-public distribution language in $3" \
        "$PAT_PRIVATE_DIST"
    scan_list "$1" prose "$2" "closed licence language in $3" \
        "$PAT_CLOSED" "$ALLOW_MARKED"
    scan_leaks "$1" text "$2" "$3"
}

# The three leak shapes over one list of names. The hash exception is not
# offered: it is about what a lock file contains, not what a path is called.
# Args: <list-file> <tracked|target|artifact> <where, for labels>
scan_name_leaks() {
    scan_names "$1" "$2" "non-example Moodle hostname in $3" \
        "$PAT_MOODLE_HOST" "$ALLOW_EXAMPLE_HOST"
    scan_names "$1" "$2" "local absolute path in $3" \
        "$PAT_LOCAL_PATH" "$ALLOW_PLACEHOLDER_PATH"
    scan_names "$1" "$2" "credential-shaped string in $3" "$PAT_CREDENTIALS"
}

# Run every content scan over one classified set.
# Args: <list-prefix> <root> <where> <where, binary> <where, decoded>
scan_classified() {
    local prefix="$1" root="$2"
    scan_full "$root" "$prefix.text" "$3"

    # The leak shapes only, for opaque bytes: they are not prose. Twice
    # over -- as they are, and with every NUL byte taken out, which is how
    # wide text reads to a byte scan whatever else is wrong with it.
    if [ -s "$prefix.binary" ]; then
        echo "-- read as binary in $3 (leak shapes only):"
        tr '\0' '\n' < "$prefix.binary" | show_safely
    fi
    scan_leaks "$root" bytes "$prefix.binary" "$4"
    scan_leaks "$prefix.stripped.d" bytes "$prefix.stripped" \
        "$4, read without its NUL bytes"

    if [ -s "$prefix.wide" ]; then
        echo "-- decoded as wide text and scanned in $3:"
        show_safely < "$prefix.wide"
    fi
    scan_full "$prefix.decoded.d" "$prefix.decoded" "$5"
    scan_leaks "$prefix.decoded.d" text "$prefix.salvaged" "$5"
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
    "$PYTHON" - "$1" <<'PY'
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

# Unpack one archive into a directory of its own, or fail the audit. The
# archive is named by its kind, not its path: by now its file name has been
# checked, but a failure is no place to repeat a path all the same.
# Args: <sdist|wheel> <archive> <directory>
unpack_artifact() {
    local status
    "$PYTHON" "$WORK/unpack.py" "$1" "$2" "$3" "$WORK/raw" "$WORK/notes" \
        > /dev/null 2> "$WORK/unpack.err"
    status=$?
    show_safely < "$WORK/unpack.err" >&2
    if [ "$status" -eq 3 ]; then
        fail "the $1 holds what a distribution must not"
    elif [ "$status" -ne 0 ]; then
        # An extraction that fails must fail the audit. Left unchecked,
        # the content scans run over an empty directory and the run
        # reports "audit passed" having inspected nothing.
        fail "could not extract the $1"
    elif ! holds_files "$3"; then
        fail "the $1 unpacked to no files at all"
    fi
}

echo "== Scanning tracked files =="

if ! git ls-files -z > "$WORK/tracked.raw"; then
    fail "could not list the tracked files"
else
    classify_paths . "$WORK/tracked" < "$WORK/tracked.raw"
    classified=$?
    if [ "$classified" -ne 0 ]; then
        fail "could not read and list every tracked file"
    fi
    if [ "$classified" -eq 0 ] || [ "$classified" -eq 4 ]; then
        scan_classified "$WORK/tracked" . "tracked files" \
            "a tracked binary file" "a wide-encoded tracked file"
        # Names and link targets: a path is not prose, and the two prose
        # patterns would fire on an ordinary word in a filename.
        scan_name_leaks "$WORK/tracked.paths" tracked "a tracked name"
        scan_name_leaks "$WORK/tracked.targets" target "a tracked link target"

        # Tracked links are reported, not refused. A repository may
        # legitimately track one; what matters is that its target string
        # was scanned above rather than followed to some other file.
        if [ -s "$WORK/tracked.links" ]; then
            echo "-- tracked links, scanned as their target text and not followed:"
            show_safely < "$WORK/tracked.links"
        fi

        refuse_names "$WORK/tracked.paths" "$PRIVATE_FILE_NAMES" \
            "private/local file tracked in git"
    fi
fi

# ── Artifact scan ───────────────────────────────────────────────────
if [ "$ARTIFACT_MODE" != "none" ]; then
    artifacts_ready=1
    if [ "$ARTIFACT_MODE" = "build" ]; then
        echo "== Building artifacts =="
        rm -rf dist
        if ! "$PYTHON" -m build > /dev/null 2>&1; then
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
    # count, the digests, the extraction and the scans, while something
    # that uploads the directory may still take it. Symlinks are refused
    # for the same reason -- what is audited would not have to be what is
    # read at upload time.
    #
    # The two paths found here are the ones unpacked and scanned below. They
    # used to be found a second time, by a dist/*.tar.gz and a dist/*.whl
    # glob, and a glob does not match a name that starts with a dot: a
    # dot-named archive was counted here as the sdist, hashed into the
    # manifest, and then never opened, so the audit passed having read one
    # distribution and vouched for two. One enumeration cannot disagree
    # with itself, and a dot-named entry is refused rather than adopted.
    #
    # The listing goes to a file first so that its exit status is seen: a
    # listing that stopped half way is not a short directory.
    if [ "$artifacts_ready" -eq 1 ] \
        && ! find dist -mindepth 1 -maxdepth 1 -print0 > "$WORK/dist.raw"; then
        fail "could not list everything in dist/"
        artifacts_ready=0
    fi
    if [ "$artifacts_ready" -eq 1 ]; then
        sdist_count=0
        wheel_count=0
        other_count=0
        others=""
        sdist=""
        wheel=""
        # Every entry is counted as one thing or another, and the three
        # counts have to add up to the entries the listing holds: see
        # read_list for what a loop makes of a list it stopped reading.
        while IFS= read -r -d '' entry || [ -n "$entry" ]; do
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
        done < "$WORK/dist.raw"
        if ! list_length "$WORK/dist.raw" || [ "$LIST_LENGTH" \
            -ne "$((sdist_count + wheel_count + other_count))" ]; then
            fail "could not read the listing of dist/ to its end"
            artifacts_ready=0
        elif [ "$sdist_count" -ne 1 ] || [ "$wheel_count" -ne 1 ] \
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
    # The two file names are published as they are, and the digest listing
    # below prints them. They are checked before either happens.
    if [ "$artifacts_ready" -eq 1 ]; then
        printf '%s\n' "${sdist##*/}" "${wheel##*/}" > "$WORK/dist.names"
        grep -aE -- "$PAT_LEAK_SHAPES" "$WORK/dist.names" > /dev/null 2>&1
        if [ "$?" -ne 1 ]; then
            fail "a distribution's own file name holds one of the shapes being scanned for (not shown)"
            artifacts_ready=0
        fi
    fi
    if [ "$artifacts_ready" -eq 1 ]; then
        ARTIFACT_DIR="$WORK/artifacts"
        mkdir -p "$ARTIFACT_DIR" "$WORK/raw" "$WORK/notes"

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

        # A local build on Linux or macOS writes the builder's account and
        # group names into every tar header, and they are published with
        # the sdist. Shown rather than refused: the build that matters runs
        # as the CI runner's account, which identifies nobody, and failing
        # on it would fail every release.
        if [ -s "$WORK/notes/sdist.owners" ]; then
            echo "-- account names recorded in the sdist's tar headers, and published with it:"
            show_safely < "$WORK/notes/sdist.owners"
        fi

        # Everything that is not a directory, not just regular files:
        # `-type f` drops symbolic links and every other member kind on
        # the floor, and a member that is not scanned is the fail-open
        # this section exists to close.
        if ! (cd "$ARTIFACT_DIR" && find . ! -type d -print0) > "$WORK/artifact.raw"; then
            fail "could not enumerate the files unpacked from the artifacts"
        else
            classify_paths "$ARTIFACT_DIR" "$WORK/artifact" < "$WORK/artifact.raw"
            classified=$?
            if [ "$classified" -ne 0 ]; then
                fail "could not read and list every file unpacked from the artifacts"
            fi
            if [ "$classified" -eq 0 ] || [ "$classified" -eq 4 ]; then
                # A distribution should hold regular files and nothing
                # else. The unpacking refuses a link from the member list
                # before it writes anything; this asks the same question of
                # what is actually on disk.
                if [ -s "$WORK/artifact.links" ]; then
                    show_safely < "$WORK/artifact.links" >&2
                    fail "symbolic link inside built artifact, which is not a regular file"
                fi
                scan_classified "$WORK/artifact" "$ARTIFACT_DIR" "built artifact" \
                    "a binary file inside the built artifact" \
                    "a wide-encoded file inside the built artifact"
            fi
        fi

        # Names, from the archives' own lists rather than from the disk:
        # every member as its archive spells it, directories included.
        : > "$WORK/member.paths"
        for kind in sdist wheel; do
            if [ -f "$WORK/notes/$kind.names" ] \
                && ! cat "$WORK/notes/$kind.names" >> "$WORK/member.paths"; then
                fail "could not read the member names of the $kind"
            fi
        done
        scan_name_leaks "$WORK/member.paths" artifact \
            "a name inside the built artifact"
        refuse_names "$WORK/member.paths" "$PRIVATE_FILE_NAMES" \
            "private/local file shipped inside built artifact"
        # Shell scripts (like this audit) must not ship in artifacts.
        refuse_names "$WORK/member.paths" '[.]sh$' \
            "shell script shipped inside built artifact"

        # And the bytes of the sdist that are not a member's body: its
        # gzip header, and its tar stream with the bodies blanked out. The
        # bodies were read above, where a finding has a file and a line to
        # point at. This reads the rest -- header fields, padding,
        # extension records -- for the leak shapes, without needing to
        # know what each of them is.
        : > "$WORK/raw.list"
        for name in sdist.gzip-header sdist.tar-outside-members; do
            [ ! -f "$WORK/raw/$name" ] || printf '%s\0' "$name" >> "$WORK/raw.list"
        done
        scan_leaks "$WORK/raw" bytes "$WORK/raw.list" \
            "the sdist's bytes outside its members"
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
    # Asked a second time, now that there is certain to be a dist/ to
    # compare the path with. The default mode removes dist/ and builds it
    # afresh, and before that a directory that is not there has no
    # identity: another spelling of its name, on a volume that ignores
    # case, could not be told from some other directory.
    keep_manifest_out_of_dist "no manifest was written"
    if ! cp "$WORK/digests.txt" "$MANIFEST"; then
        echo "AUDIT FAIL: could not write the digest manifest to $MANIFEST" >&2
        exit 1
    fi
    echo "Digest manifest written to $MANIFEST"
fi
echo "Public release audit passed."
