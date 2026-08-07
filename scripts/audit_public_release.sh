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
# one wheel, and nothing else, and both must extract. A leftover from an
# earlier version would otherwise be scanned here and uploaded by a `twine
# upload dist/*`; an archive that cannot be read would be scanned as an
# empty directory and reported as passing; and any other entry -- an archive
# in a third format, a directory, a hidden file -- is invisible to a check
# that counts only *.tar.gz and *.whl, while still being taken by anything
# that uploads the whole directory.

set -u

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
PAT_CREDENTIALS='\b[a-f0-9]{32,}\b|BEGIN (RSA|OPENSSH|EC|DSA) PRIVATE KEY|(api|access|auth)[_-]?token["'"'"']?[[:space:]]*[:=][[:space:]]*["'"'"']?[A-Za-z0-9]{8,}|password[[:space:]]*=[[:space:]]*[A-Za-z0-9]{6,}'
# Files where long hashes are expected and not credentials, plus GitHub
# Actions pinned by full commit SHA ("uses: owner/repo@<40-hex>").
HASH_FILE_ALLOW='(^|/)(uv[.]lock|poetry[.]lock|package-lock[.]json|.*[.]dist-info/RECORD)([:,]|$)|uses:[[:space:]]+[^[:space:]]+@[a-f0-9]{40}'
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

# Split a NUL-delimited list of paths -- read from stdin, relative to
# <root> -- into "<prefix>.text" and "<prefix>.binary", both NUL-delimited
# and holding paths that are usable from the current directory. Every file
# is read in full; a file that cannot be read is reported and makes this
# exit non-zero, so it fails the audit instead of dropping out of the scan.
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
entries = [entry for entry in sys.stdin.buffer.read().split(b"\0") if entry]
os.chdir(root)

text = []
binary = []
errors = []
for entry in entries:
    relative = os.fsdecode(entry)
    if relative.startswith("./"):
        relative = relative[2:]
    try:
        with open(relative, "rb") as handle:
            blob = handle.read()
    except OSError as error:
        errors.append(f"cannot read {relative}: {error}")
        continue
    usable = relative if root == "." else f"{root}/{relative}"
    (binary if b"\0" in blob else text).append(os.fsencode(usable))

for name, group in (("text", text), ("binary", binary)):
    with open(f"{prefix}.{name}", "wb") as handle:
        for path in group:
            handle.write(path + b"\0")

for message in errors:
    print(message, file=sys.stderr)
sys.exit(1 if errors else 0)
PY

classify_paths() {
    python "$WORK/classify.py" "$1" "$2"
}

# Fill LIST_PATHS from the NUL-delimited list file "$1".
read_list() {
    LIST_PATHS=()
    while IFS= read -r -d '' entry; do
        LIST_PATHS+=("$entry")
    done < "$1"
}

# Grep helper over a classified list.
# Args: <grep-flags> <list-file> <label> <extended-regex> [<allow-regex>]
scan_list() {
    grep_flags="$1"
    list="$2"
    label="$3"
    pattern="$4"
    allow="${5:-}"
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
        grep "$grep_flags" -- "$pattern" "${batch[@]}" \
            >> "$WORK/scan.out" 2> "$WORK/scan.err"
        status=$?
        # grep exits 0 on a match and 1 on none. Anything else, or
        # anything at all on its stderr, means some file was not scanned,
        # and a scan that did not happen must not read as a scan that
        # found nothing.
        if [ "$status" -gt 1 ] || [ -s "$WORK/scan.err" ]; then
            cat "$WORK/scan.err" >&2
            fail "could not scan every file for: $label"
            return 0
        fi
        offset=$((offset + 100))
    done
    matches=$(cat "$WORK/scan.out")
    if [ -n "$allow" ] && [ -n "$matches" ]; then
        matches=$(echo "$matches" | grep -vE -- "$allow" || true)
    fi
    if [ -n "$matches" ]; then
        echo "$matches" >&2
        fail "$label"
    fi
}

# Full pattern set, over the files that are text.
scan_text() { scan_list -nHEa "$@"; }
# Leak shapes only, over the files that carry a NUL byte. -o keeps the
# report to the match itself; printing the "line" a match sits on would
# spray the raw bytes around it through the log.
scan_bytes() { scan_list -oHEa "$@"; }

# Run every scan over one classified list pair. The name checks read the
# same lists as the content scans, so a single enumeration feeds both and
# a file that could not be read has already failed the audit by the time
# either of them runs.
# Args: <list-prefix> <where, for labels> <where, for the binary labels>
scan_classified() {
    prefix="$1"
    where="$2"
    where_binary="$3"
    scan_text "$prefix.text" "non-public distribution language in $where" \
        "$PAT_PRIVATE_DIST"
    scan_text "$prefix.text" "closed licence language in $where" \
        "$PAT_CLOSED" "$ALLOW_MARKED"
    scan_text "$prefix.text" "non-example Moodle hostname in $where" \
        "$PAT_MOODLE_HOST" "$ALLOW_EXAMPLE_HOST"
    scan_text "$prefix.text" "local absolute path in $where" \
        "$PAT_LOCAL_PATH" "$ALLOW_PLACEHOLDER_PATH"
    scan_text "$prefix.text" "credential-shaped string in $where" \
        "$PAT_CREDENTIALS" "$HASH_FILE_ALLOW"

    binary_names=$(tr '\0' '\n' < "$prefix.binary")
    if [ -n "$binary_names" ]; then
        echo "-- read as binary in $where (leak shapes only):"
        echo "$binary_names" | sed 's/^/     /'
    fi
    scan_bytes "$prefix.binary" "non-example Moodle hostname in $where_binary" \
        "$PAT_MOODLE_HOST" "$ALLOW_EXAMPLE_HOST"
    scan_bytes "$prefix.binary" "local absolute path in $where_binary" \
        "$PAT_LOCAL_PATH" "$ALLOW_PLACEHOLDER_PATH"
    scan_bytes "$prefix.binary" "credential-shaped string in $where_binary" \
        "$PAT_CREDENTIALS" "$HASH_FILE_ALLOW"
}

# Every name the audit read, one per line, for the name-only checks.
list_names() {
    cat "$1.text" "$1.binary" | tr '\0' '\n'
}

# Print the sha256 of every file in a directory, in sha256sum's format, so
# the log names the exact bytes the audit read -- and so `sha256sum -c` can
# be pointed at the manifest later. Every file is listed rather than only
# the two expected shapes: the manifest is meant to be an inventory of the
# directory that is about to be uploaded, not of the parts of it the audit
# happened to like. Done in Python because the checksum command is spelled
# differently on Linux and macOS, and Python is already required here for
# the build and the wheel scan.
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

echo "== Scanning tracked files =="

if ! git ls-files -z > "$WORK/tracked.raw"; then
    fail "could not list the tracked files"
fi
if ! classify_paths . "$WORK/tracked" < "$WORK/tracked.raw"; then
    fail "could not read every tracked file"
fi

scan_classified "$WORK/tracked" "tracked files" "a tracked binary file"

bad_tracked=$(list_names "$WORK/tracked" | grep -E "$PRIVATE_FILE_NAMES" || true)
if [ -n "$bad_tracked" ]; then
    echo "$bad_tracked" >&2
    fail "private/local file tracked in git"
fi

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
    if [ "$artifacts_ready" -eq 1 ]; then
        sdist_count=0
        wheel_count=0
        other_count=0
        others=""
        while IFS= read -r -d '' entry; do
            if [ -f "$entry" ] && [ ! -L "$entry" ]; then
                case "${entry##*/}" in
                    *.tar.gz)
                        sdist_count=$((sdist_count + 1))
                        continue
                        ;;
                    *.whl)
                        wheel_count=$((wheel_count + 1))
                        continue
                        ;;
                esac
            fi
            other_count=$((other_count + 1))
            others="$others  $entry"$'\n'
        done < <(find dist -mindepth 1 -maxdepth 1 -print0)
        if [ "$sdist_count" -ne 1 ] || [ "$wheel_count" -ne 1 ] \
            || [ "$other_count" -ne 0 ]; then
            echo "dist/ holds $sdist_count sdist(s) and $wheel_count wheel(s)," \
                "and $other_count entr(ies) that are neither" >&2
            if [ -n "$others" ]; then
                printf '%s' "$others" >&2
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
        index=0
        for sdist in dist/*.tar.gz; do
            [ -e "$sdist" ] || continue
            index=$((index + 1))
            mkdir -p "$ARTIFACT_DIR/sdist-$index"
            # An extraction that fails must fail the audit. Left
            # unchecked, the content scans run over an empty directory and
            # the run reports "audit passed" having inspected nothing.
            if ! tar -xzf "$sdist" -C "$ARTIFACT_DIR/sdist-$index"; then
                fail "could not extract $sdist"
            fi
        done
        index=0
        for wheel in dist/*.whl; do
            [ -e "$wheel" ] || continue
            index=$((index + 1))
            mkdir -p "$ARTIFACT_DIR/wheel-$index"
            if ! python -m zipfile -e "$wheel" "$ARTIFACT_DIR/wheel-$index" > /dev/null; then
                fail "could not extract $wheel"
            fi
        done

        if ! (cd "$ARTIFACT_DIR" && find . -type f -print0) > "$WORK/artifact.raw"; then
            fail "could not enumerate the files unpacked from the artifacts"
        fi
        # Both archives extracted and produced nothing is the vacuous pass
        # this whole section exists to refuse.
        if [ ! -s "$WORK/artifact.raw" ]; then
            fail "the artifacts unpacked to no files at all"
        fi
        if ! classify_paths "$ARTIFACT_DIR" "$WORK/artifact" < "$WORK/artifact.raw"; then
            fail "could not read every file unpacked from the artifacts"
        fi

        bad_names=$(list_names "$WORK/artifact" | grep -E "$PRIVATE_FILE_NAMES" || true)
        if [ -n "$bad_names" ]; then
            echo "$bad_names" >&2
            fail "private/local file shipped inside built artifact"
        fi
        # Shell scripts (like this audit) must not ship in artifacts.
        shipped_scripts=$(list_names "$WORK/artifact" | grep -E '[.]sh$' || true)
        if [ -n "$shipped_scripts" ]; then
            echo "$shipped_scripts" >&2
            fail "shell script shipped inside built artifact"
        fi

        scan_classified "$WORK/artifact" "built artifact" \
            "a binary file inside the built artifact"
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
