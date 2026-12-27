"""The workflow files may use an expression context only where it exists.

GitHub checks a workflow file before it starts any job, and one of the
things it checks is where each ``${{ }}`` context is read. ``runner`` is the
trap: it describes the machine a job landed on, so it is not there until a
job has one. A step may read it, and so may the few job-level keys that are
worked out once the job is running -- its outputs, its environment's url,
the env of its container and services -- but a job-level ``env`` may not.
One that reads ``runner.temp`` looks entirely reasonable and makes the
whole file invalid: no job runs, and for the publishing workflow that means
no release can be made at all. The only way to find out used to be to push
a tag and watch nothing happen.

So the placement rules are checked here, from GitHub's own table of which
contexts each workflow key may read:

https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#context-availability

The project does not depend on a YAML parser and this does not add one.
The workflows are plain block-style YAML, and what is needed from them is
only which key each piece of text sits under, which indentation gives.

That is a narrow reading of YAML, and the check is only worth having if it
knows where the reading stops. So whatever it cannot follow is reported
rather than passed over: a key it has no rule for, an anchor or alias, a
flow collection that could be hiding a key or an expression, a quoted
scalar whose text is not what the file shows, a folded block whose lines
YAML joins into one, an expression that does not close where it can be
seen to. A workflow that grows such a construct has to be written
plainly, or bring its rule with it.
"""

from __future__ import annotations

import fnmatch
import hashlib
import importlib.metadata
import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import textwrap
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

# .github/ is not part of the sdist, and the suite has to stay runnable
# from an unpacked one.
pytestmark = pytest.mark.skipif(
    not WORKFLOWS.is_dir(),
    reason="the workflow files are not present (.github/ does not ship in the sdist)",
)

_SHARED = frozenset({"github", "inputs", "vars"})
_JOB = _SHARED | {"needs", "strategy", "matrix"}
_STEP = _JOB | {"job", "runner", "env", "secrets", "steps"}
_CONTEXTS = _STEP | {"jobs"}

# Which contexts a top-level key may read.
_WORKFLOW_KEYS = {
    ("run-name",): _SHARED,
    ("concurrency",): _SHARED,
    ("env",): _SHARED | {"secrets"},
    ("on", "workflow_call", "inputs"): _SHARED,
    ("on", "workflow_call", "outputs"): _SHARED | {"jobs"},
}

# Which contexts a key below jobs.<job_id> may read. The longest entry
# that prefixes a key's path decides, and "*" stands for one level of
# user-chosen name.
#
# The keys of a step are listed one by one, and that is the point of the
# list: the table gives no contexts to a step's uses, id or shell, so an
# expression under one of those has no rule and is reported.
_JOB_KEYS = {
    ("concurrency",): _JOB,
    ("container",): _JOB,
    ("container", "credentials"): _JOB | {"env", "secrets"},
    ("container", "env"): _JOB | {"job", "runner", "env", "secrets"},
    ("continue-on-error",): _JOB,
    ("defaults", "run"): _JOB | {"env"},
    ("env",): _JOB | {"secrets"},
    ("environment",): _JOB,
    ("environment", "url"): _JOB | {"job", "runner", "env", "steps"},
    ("if",): _SHARED | {"needs"},
    ("name",): _JOB,
    ("outputs",): _STEP,
    ("runs-on",): _JOB,
    ("secrets",): _JOB | {"secrets"},
    ("services",): _JOB,
    ("services", "*", "credentials"): _JOB | {"env", "secrets"},
    ("services", "*", "env"): _JOB | {"job", "runner", "env", "secrets"},
    ("steps", "continue-on-error"): _STEP,
    ("steps", "env"): _STEP,
    ("steps", "if"): _STEP - {"secrets"},
    ("steps", "name"): _STEP,
    ("steps", "run"): _STEP,
    ("steps", "timeout-minutes"): _STEP,
    ("steps", "with"): _STEP,
    ("steps", "working-directory"): _STEP,
    ("strategy",): _SHARED | {"needs"},
    ("timeout-minutes",): _JOB,
    ("with",): _JOB,
}

_STATUS_FUNCTIONS = frozenset({"always", "cancelled", "success", "failure"})
_FUNCTIONS = _STATUS_FUNCTIONS | {
    "contains", "startswith", "endswith", "format", "join", "tojson",
    "fromjson", "hashfiles",
}
_LITERALS = frozenset({"true", "false", "null", "nan", "infinity"})

# YAML allows space between a key and its colon, so "if : x" is an if.
_KEY = re.compile(r"""(?P<key>[A-Za-z0-9_.-]+|"[^"]*"|'[^']*')\s*:(?=\s|$)""")
_MERGE = re.compile(r"<<\s*:")
_BLOCK = re.compile(r"[|>][0-9+-]*\s*(#.*)?$")
_STRING = re.compile(r"'(?:[^']|'')*'")
_NAME = re.compile(r"(?<![\w.-])([A-Za-z_][\w-]*)(\s*\()?")

_HOLDS_MORE = (
    "a flow collection that holds a mapping or an expression, "
    "or runs past its line"
)
_NOT_APART = "a flow sequence whose items cannot be told apart"
# YAML joins the lines of a folded scalar into one; this reads every
# block as a literal one, line by line, which in a script is one command
# per line.
_FOLDED = "a folded block scalar (> rather than |)"


def _without_comment(value: str) -> str:
    """Drop a trailing ``# comment`` that is not inside a quoted string."""
    quote = ""
    for index, char in enumerate(value):
        if quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or value[index - 1].isspace()):
            return value[:index].rstrip()
    return value


def _left_open(value: str) -> int:
    """How many flow collections *value* opens and does not close."""
    depth, quote = 0, ""
    for char in value:
        if quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
    return depth


def _items(body: str) -> list[str] | None:
    """Split the inside of a one-line flow sequence at its commas.

    None if the brackets inside it do not pair up, which leaves no telling
    where one item ends.
    """
    items, depth, quote, start = [], 0, "", 0
    for index, char in enumerate(body):
        if quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth < 0:
                return None
        elif char == "," and not depth:
            items.append(body[start:index])
            start = index + 1
    items.append(body[start:])
    return [item.strip() for item in items if item.strip()]


def _flow_sequence(value: str) -> str:
    """Return why a one-line flow sequence cannot be read, if it cannot.

    What can be read is a list of words, each plain or quoted, and lists
    of the same inside it: ``[main]``, ``["3.10", "3.12"]``. An item of
    any other kind says something this reader would not see -- an alias
    stands for text written elsewhere, an escape spells text that is not
    on the page, and ``[if: x]`` is a step with a condition.
    """
    if "{" in value or _left_open(value):
        return _HOLDS_MORE
    items = _items(value[1:-1]) if value.endswith("]") else None
    if items is None:
        return _NOT_APART
    for item in items:
        unread = _as_written(item)[1]
        if not unread and not item.startswith(("[", '"', "'")):
            if ": " in item or item.endswith(":"):
                unread = _HOLDS_MORE
            elif '"' in item or "'" in item:
                # A quote part of the way through a plain word is one of
                # its letters, and the splitting above took it for the
                # start of a quoted word.
                unread = _NOT_APART
        if unread:
            return unread
    return ""


def _as_written(value: str) -> tuple[str, str]:
    """Return a one-line scalar as GitHub reads it, or why that is not known.

    The second item is empty when the first can be trusted. Otherwise it
    names a construct whose meaning is somewhere this reader does not
    look: an alias stands for text written elsewhere, a flow mapping has
    keys of its own, and an escape in a double-quoted scalar can spell an
    expression that is nowhere to be seen in the file.
    """
    if value.startswith(("&", "*", "!")) or _MERGE.match(value):
        return value, "an anchor, an alias or a tag"
    if value.startswith("["):
        return value, _flow_sequence(value)
    if value.startswith("{"):
        return value, _HOLDS_MORE
    if value.startswith("'"):
        body = value[1:-1]
        if len(value) < 2 or not value.endswith("'") or "'" in body.replace("''", ""):
            return value, "a quoted scalar that does not close on its line"
        return body.replace("''", "'"), ""
    if value.startswith('"'):
        body = value[1:-1]
        if len(value) < 2 or not value.endswith('"') or '"' in body:
            return value, "a quoted scalar that does not close on its line"
        if "\\" in body:
            return value, "a double-quoted scalar with an escape in it"
        return body, ""
    return value, ""


def _scalars(text: str):
    """Yield ``(path, line, text, unread)`` for each scalar in a workflow file.

    *path* is the keys the scalar sits under, outermost first, and *unread*
    is empty unless the scalar is one this cannot follow (see
    ``_as_written``). A block scalar is yielded whole, comments and all,
    because GitHub evaluates an expression wherever it appears in a script
    -- a shell comment included.
    """
    for node in _nodes(text):
        if node[2] is not None:
            yield node


def _nodes(text: str):
    """Yield every scalar as ``_scalars`` does, and every key as well.

    A key is yielded as ``(path, line, None, "")`` where it is written,
    whether or not anything is written under it: ``workflow_dispatch:``
    holds nothing, and is an event all the same.
    """
    stack: list[tuple[int, str]] = []
    block: tuple[int, tuple[str, ...], int, list[str], str] | None = None
    for number, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        indent = len(raw) - len(raw.lstrip(" "))
        if block is not None:
            if not stripped or indent > block[0]:
                block[3].append(stripped)
                continue
            yield block[1], block[2], "\n".join(block[3]), block[4]
            block = None
        if not stripped or stripped.startswith("#"):
            continue
        # "- " opens a sequence item, and whatever follows it is indented
        # by the dash as far as the keys beside it are concerned.
        while stripped == "-" or stripped.startswith("- "):
            rest = stripped[1:].lstrip(" ")
            indent += len(stripped) - len(rest)
            stripped = rest
        while stack and stack[-1][0] >= indent:
            stack.pop()
        match = _KEY.match(stripped)
        if match is None:
            # A sequence item or the continuation of a plain scalar: it
            # belongs to the key it is indented under.
            path = tuple(key for _, key in stack)
            yield (path, number, *_as_written(_without_comment(stripped)))
            continue
        key = match.group("key")
        stack.append((indent, key.strip("\"'")))
        path = tuple(key for _, key in stack)
        yield path, number, None, ""
        if key.startswith('"') and "\\" in key:
            # "\x69f" is an if, and nothing below would know it.
            yield path, number, key, "a double-quoted key with an escape in it"
        value = stripped[match.end():].strip()
        if _BLOCK.match(value):
            block = (indent, path, number, [], _FOLDED if value[0] == ">" else "")
        elif value:
            yield (path, number, *_as_written(_without_comment(value)))
    if block is not None:
        yield block[1], block[2], "\n".join(block[3]), block[4]


def _rule(path: tuple[str, ...]) -> tuple[frozenset[str] | None, str]:
    """Return the contexts *path* may read, and the key as GitHub names it."""
    if path[:1] == ("jobs",) and len(path) >= 3:
        table, below, shown = _JOB_KEYS, path[2:], "jobs.<job_id>."
    else:
        table, below, shown = _WORKFLOW_KEYS, path, ""
    best: tuple[str, ...] | None = None
    for candidate in table:
        if len(candidate) > len(below):
            continue
        if all(want in ("*", have) for want, have in zip(candidate, below)):
            if best is None or len(candidate) > len(best):
                best = candidate
    if best is None:
        return None, shown + ".".join(below)
    return table[best], shown + ".".join(best)


def _is_condition(path: tuple[str, ...]) -> bool:
    """Is *path* the ``if`` of a job or of a step?

    Those two are expressions whether or not they are wrapped in ``${{ }}``.
    Any other key that happens to be called ``if`` -- an input to an action,
    say -- is ordinary text.
    """
    return path[:1] == ("jobs",) and path[2:] in (("if",), ("steps", "if"))


def _expressions(path: tuple[str, ...], text: str) -> tuple[list[str], str]:
    """Return the expressions in one scalar, and why they cannot be read.

    An expression ends at the first ``}}`` that is not inside one of its
    own string literals, which is not always the first one on the page.
    """
    found = []
    start = text.find("${{")
    while start != -1:
        index, quoted = start + 3, False
        while index < len(text):
            if text[index] == "'":
                quoted = not quoted
            elif not quoted and text.startswith("}}", index):
                break
            index += 1
        else:
            return found, "an expression that does not close within its scalar"
        found.append(text[start + 3:index])
        start = text.find("${{", index + 2)
    if _is_condition(path):
        if not found:
            return [text], ""
        if len(found) > 1 or text.strip() != "${{" + found[0] + "}}":
            return found, "an if that is only partly inside ${{ }}"
    return found, ""


def lint(text: str) -> list[str]:
    """Return one line per expression that reads what its key cannot.

    And one per piece of the file that could not be read well enough to
    say.
    """
    problems = []
    for path, number, scalar, unread in _scalars(text):
        if unread:
            problems.append(f"line {number}: {unread}, which this check cannot read")
            continue
        expressions, unread = _expressions(path, scalar)
        if unread:
            problems.append(f"line {number}: {unread}, which this check cannot read")
        for expression in expressions:
            allowed, shown = _rule(path)
            if allowed is None:
                problems.append(
                    f"line {number}: no rule here for an expression under "
                    f"{shown!r}; add one from GitHub's context table"
                )
                continue
            in_step = path[:1] == ("jobs",) and path[2:3] == ("steps",)
            for match in _NAME.finditer(_STRING.sub("''", expression)):
                name = match.group(1).lower()
                if match.group(2):
                    if name not in _FUNCTIONS:
                        problems.append(
                            f"line {number}: {name}() is not a function "
                            "GitHub provides"
                        )
                    elif name in _STATUS_FUNCTIONS and not _is_condition(path):
                        problems.append(
                            f"line {number}: {name}() is only available in "
                            f"an if, not under {shown}"
                        )
                    elif name == "hashfiles" and not in_step:
                        problems.append(
                            f"line {number}: hashFiles() is only available "
                            f"inside a step, not under {shown}"
                        )
                elif name in _LITERALS:
                    continue
                elif name not in _CONTEXTS:
                    problems.append(
                        f"line {number}: {name!r} is not a context GitHub "
                        "provides"
                    )
                elif name not in allowed:
                    problems.append(
                        f"line {number}: the {name} context is not "
                        f"available under {shown}"
                    )
    return problems


def _workflow(job_body: str, top: str = "") -> str:
    """A minimal workflow with *job_body* as the body of its one job."""
    return (
        "name: Example\n"
        "on:\n"
        "  push:\n"
        "    branches: [main]\n"
        f"{top}"
        "jobs:\n"
        "  build:\n"
        f"{job_body}"
    )


_STEPS = "    steps:\n      - run: echo hello\n"


class TestTheShippedWorkflows:
    @pytest.mark.parametrize(
        "name", sorted(path.name for path in WORKFLOWS.glob("*.y*ml")),
    )
    def test_every_context_is_read_where_it_exists(self, name):
        text = (WORKFLOWS / name).read_text(encoding="utf-8")

        assert lint(text) == []

    def test_there_are_expressions_to_check(self):
        """A check that found nothing to read would pass just the same."""
        seen = [
            (path, expression)
            for workflow in WORKFLOWS.glob("*.y*ml")
            for path, _, scalar, _ in _scalars(workflow.read_text(encoding="utf-8"))
            for expression in _expressions(path, scalar)[0]
        ]

        assert any(path[2:3] == ("steps",) for path, _ in seen)
        assert any(path[2:] == ("if",) for path, _ in seen)
        assert any(path[2:] == ("runs-on",) for path, _ in seen)


def _script(step: dict[tuple[str, ...], str]) -> list[str]:
    """Return the lines of one step's script that are commands, not comments."""
    return [
        line for line in step.get(("run",), "").splitlines()
        if line and not line.startswith("#")
    ]


class TestThePublishingWorkflow:
    def test_the_audited_digests_are_stored_before_the_project_runs(self):
        """The manifest says which bytes were cleared; it has to stay true.

        The build job goes on to install the project and run its tests,
        and all of that runs as the user who owns the manifest. So the
        manifest is stored as an artifact in the step straight after the
        audit, where nothing from the tree has run yet. What the job that
        publishes does with that stored copy is the next test.

        When the project does run, it runs on what uv.lock pins, as the
        jobs in ci.yml that gate a change do: the tests a release rests on
        are not to be run against whatever was resolved that morning.
        """
        text = (WORKFLOWS / "publish.yml").read_text(encoding="utf-8")
        build = [
            (path[3:], line, scalar)
            for path, line, scalar, _ in _scalars(text)
            if path[:3] == ("jobs", "build", "steps")
        ]
        audited = next(
            line for path, line, scalar in build
            if path == ("run",) and "audit_public_release.sh" in scalar
        )
        stored = next(
            line for path, line, scalar in build
            if path == ("with", "name") and scalar == "release-digests"
        )

        assert audited < stored
        between = [
            (path, scalar) for path, line, scalar in build
            if audited < line < stored and path in (("run",), ("uses",))
        ]
        assert len(between) == 1
        assert between[0][0] == ("uses",) and "upload-artifact" in between[0][1]

        steps = _jobs("publish.yml")["build"]
        kept = next(
            index for index, step in enumerate(steps)
            if step.get(("with", "name")) == "release-digests"
        )
        (uv,) = [
            index for index, step in enumerate(steps)
            if "astral-sh/setup-uv@" in step.get(("uses",), "")
        ]
        (tested,) = [
            index for index, step in enumerate(steps)
            if "pytest" in step.get(("run",), "")
        ]
        (python,) = [
            step[("with", "python-version")] for step in steps
            if "actions/setup-python@" in step.get(("uses",), "")
        ]
        assert kept < uv < tested
        # Installed from the lock and nothing else, and run as installed.
        assert _script(steps[tested]) == [
            "uv sync --locked --all-extras",
            "uv run --no-sync python -m pytest -q",
        ]
        assert not any(
            re.search(r"pip install\b.*(-e |\.\[)", line)
            for line in _commands("publish.yml", "build")
        )
        # On the interpreter installed for the job, and no other.
        assert steps[tested].get(("env", "UV_PYTHON")) == python
        assert steps[tested].get(("env", "UV_PYTHON_DOWNLOADS")) == "never"

    def test_nothing_is_published_until_it_matches_the_stored_digests(self):
        """Fetch both, compare them, and only then publish: in that order.

        Each half of this can be lost without the file looking wrong. A
        comparison that runs after the upload, one whose command has
        become a comment, and one that reads a manifest nothing fetched
        all leave a job that still has a step called "Verify". So the
        steps are read in the order they run, the names and paths of the
        two artifacts are followed from the job that stores them to the
        job that fetches them, and the command is looked for among the
        lines of the script that are commands.
        """
        text = (WORKFLOWS / "publish.yml").read_text(encoding="utf-8")
        jobs = _jobs("publish.yml")
        build, publish = jobs["build"], jobs["publish"]
        top = {path: scalar for path, _, scalar, _ in _scalars(text)}
        manifest = '"$RUNNER_TEMP/$DIGESTS_NAME"'

        # No step of the publishing job is optional or allowed to fail.
        for step in publish:
            assert ("if",) not in step and ("continue-on-error",) not in step

        # What the build job stores, and where it takes each from.
        assert any(
            step.get(("run",), "").endswith(f"--dist-only --manifest {manifest}")
            for step in build
        )
        stored = {
            step[("with", "name")]: step[("with", "path")]
            for step in build if "upload-artifact" in step.get(("uses",), "")
        }
        assert stored == {
            "release-digests": "${{ runner.temp }}/${{ env.DIGESTS_NAME }}",
            "release-distributions": "dist/",
        }

        # What the publishing job fetches, and where it puts each: the
        # manifest lands under the name the comparison reads it by.
        fetched = {
            step[("with", "name")]: (index, step[("with", "path")])
            for index, step in enumerate(publish)
            if "download-artifact" in step.get(("uses",), "")
        }
        assert {name: path for name, (_, path) in fetched.items()} == {
            "release-digests": "${{ runner.temp }}",
            "release-distributions": "dist/",
        }
        assert "/" not in top[("env", "DIGESTS_NAME")]

        compared = [
            index for index, step in enumerate(publish)
            if _script(step)[:2] == [f"digests={manifest}", 'sha256sum -c "$digests"']
        ]
        published = [
            index for index, step in enumerate(publish)
            if "gh-action-pypi-publish" in step.get(("uses",), "")
        ]
        assert len(compared) == 1 and len(published) == 1
        # The shell GitHub calls "bash" stops at the first command that
        # fails; one written out by hand need not.
        assert publish[compared[0]].get(("shell",), "bash") == "bash"
        assert max(index for index, _ in fetched.values()) < compared[0]
        # Publishing is the last thing the job does, straight after the
        # comparison, with nothing in between to change what was compared.
        assert published[0] == compared[0] + 1 == len(publish) - 1

    def test_only_a_tag_publishes_and_only_after_the_build(self):
        """The two conditions in this file, and what each one stands on.

        The publishing job waits for the build job, whose steps are the
        audit, the tests and the smoke test, and runs only for a tag. In
        the build job only the check that the tag names the package's
        version is conditional, on there being a tag to check; every other
        step runs, and fails the build if it fails.
        """
        around = _around_the_steps("publish.yml", "publish")
        build = _jobs("publish.yml")["build"]
        (conditional,) = [step for step in build if ("if",) in step]
        (built,) = [
            index for index, step in enumerate(build)
            if "python -m build" in _script(step)
        ]

        assert (("needs",), "build") in around
        assert [scalar for path, scalar in around if path == ("if",)] == [
            "github.ref_type == 'tag'",
        ]
        assert conditional[("if",)] == "github.ref_type == 'tag'"
        assert _script(conditional)[0] == 'tag_version="${GITHUB_REF_NAME#v}"'
        assert build.index(conditional) < built

    @pytest.mark.parametrize(
        ("tag", "passes"),
        [
            pytest.param("v{}", True, id="the-package-version"),
            pytest.param("v{}.1", False, id="a-version-that-starts-the-same"),
            pytest.param("v0.0.1", False, id="another-version"),
        ],
    )
    def test_the_tag_check_lets_through_only_the_package_version(
        self, bash, tmp_path, tag, passes,
    ):
        """The conditional step is run, on a tag that names the version
        pyproject.toml declares and on tags that do not.

        Read rather than run, all there is to see is that the step starts
        by taking the version out of the tag. It would start that way with
        the comparison after it gone, or with its failing exit gone, and
        every tag would then publish whatever version the files say.
        """
        tomllib = pytest.importorskip("tomllib")
        version = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]
        (step,) = [step for step in _jobs("publish.yml")["build"] if ("if",) in step]
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        shutil.copy(PYPROJECT, workspace / "pyproject.toml")

        result = _run_step(
            bash, step[("run",)], tmp_path, workspace,
            {"GITHUB_REF_NAME": tag.format(version)},
            python=f'exec "{Path(sys.executable).as_posix()}" "$@"\n',
        )

        assert (result.returncode == 0) is passes, result.stderr
        if not passes:
            assert f"does not match pyproject version {version}" in result.stderr

    @pytest.mark.parametrize("job", ["build", "publish"])
    @pytest.mark.parametrize(
        ("change", "passes"),
        [
            pytest.param(None, True, id="as-audited"),
            pytest.param("altered", False, id="a-file-altered"),
            pytest.param("gone", False, id="a-file-gone"),
            pytest.param("one-more", False, id="a-file-added"),
            pytest.param(".one-more", False, id="a-hidden-file-added"),
            pytest.param("folder", False, id="a-folder-added"),
        ],
    )
    def test_the_distributions_are_the_audited_files_and_no_others(
        self, bash, tmp_path, job, change, passes,
    ):
        """Both comparisons are run: digests first, then what dist/ holds.

        sha256sum -c checks only the files the manifest names, so a file
        that appeared in dist/ after the audit passes it, and would be
        uploaded and published with the rest. The count of what dist/
        holds, hidden entries included, is what stops it.
        """
        tools = subprocess.run(
            [bash, "-c", "command -v sha256sum && command -v find && command -v wc"],
            capture_output=True,
        )
        if tools.returncode:
            pytest.skip("this bash has no sha256sum, find or wc")
        (step,) = [
            step for step in _jobs("publish.yml")[job]
            if 'sha256sum -c "$digests"' in _script(step)
        ]
        workspace = tmp_path / "workspace"
        dist = workspace / "dist"
        dist.mkdir(parents=True)
        files = {"worsaga-0.0.0.tar.gz": b"sdist", "worsaga-0.0.0-py3-none-any.whl": b"wheel"}
        for name, body in files.items():
            (dist / name).write_bytes(body)
        runner = tmp_path / "runner"
        runner.mkdir()
        # As the audit writes it: sha256sum's own format, LF line endings.
        (runner / "dist-digests.txt").write_text(
            "".join(
                f"{hashlib.sha256(body).hexdigest()}  dist/{name}\n"
                for name, body in files.items()
            ),
            encoding="utf-8", newline="\n",
        )
        if change == "altered":
            (dist / "worsaga-0.0.0.tar.gz").write_bytes(b"something else")
        elif change == "gone":
            (dist / "worsaga-0.0.0.tar.gz").unlink()
        elif change == "folder":
            (dist / "more").mkdir()
        elif change is not None:
            (dist / change).write_bytes(b"not audited")

        result = _run_step(
            bash, step[("run",)], tmp_path, workspace,
            {"RUNNER_TEMP": runner.as_posix(), "DIGESTS_NAME": "dist-digests.txt"},
        )

        assert (result.returncode == 0) is passes, result.stderr


class TestMisplacedContexts:
    def test_the_runner_context_in_a_job_level_env_is_refused(self):
        """The mistake that made the publishing workflow unable to start."""
        text = _workflow(
            "    runs-on: ubuntu-latest\n"
            "    env:\n"
            "      # where the digests go\n"
            "      DIGESTS: ${{ runner.temp }}/dist-digests.txt\n"
            + _STEPS
        )

        assert lint(text) == [
            "line 10: the runner context is not available under "
            "jobs.<job_id>.env"
        ]

    @pytest.mark.parametrize(
        ("body", "top", "expected"),
        [
            pytest.param(
                "    runs-on: ubuntu-latest\n" + _STEPS,
                "env:\n  SCRATCH: ${{ runner.temp }}\n",
                "the runner context is not available under env",
                id="runner-in-workflow-env",
            ),
            pytest.param(
                "    runs-on: ${{ env.RUNNER_KIND }}\n" + _STEPS,
                "",
                "the env context is not available under jobs.<job_id>.runs-on",
                id="env-in-runs-on",
            ),
            pytest.param(
                "    if: matrix.os == 'ubuntu-latest'\n"
                "    runs-on: ubuntu-latest\n" + _STEPS,
                "",
                "the matrix context is not available under jobs.<job_id>.if",
                id="matrix-in-a-bare-job-if",
            ),
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    env:\n"
                "      OUTPUT: ${{ steps.build.outputs.path }}\n" + _STEPS,
                "",
                "the steps context is not available under jobs.<job_id>.env",
                id="steps-in-job-env",
            ),
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - if: secrets.TOKEN != ''\n"
                "        run: echo hello\n",
                "",
                "the secrets context is not available under "
                "jobs.<job_id>.steps.if",
                id="secrets-in-a-step-if",
            ),
            # A space before the colon, and it is an if all the same.
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - if : secrets.TOKEN != ''\n"
                "        run: echo hello\n",
                "",
                "the secrets context is not available under "
                "jobs.<job_id>.steps.if",
                id="secrets-in-a-step-if-spaced-from-its-colon",
            ),
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: |\n"
                "          echo one\n"
                "          # ${{ jobs.build.result }}\n",
                "",
                "the jobs context is not available under jobs.<job_id>.steps",
                id="jobs-in-a-script-comment",
            ),
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    environment:\n"
                "      name: ${{ runner.os }}\n" + _STEPS,
                "",
                "the runner context is not available under "
                "jobs.<job_id>.environment",
                id="runner-in-environment-name",
            ),
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: echo ${{ githb.ref }}\n",
                "",
                "'githb' is not a context GitHub provides",
                id="misspelt-context",
            ),
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    env:\n"
                "      KEY: ${{ hashFiles('uv.lock') }}\n" + _STEPS,
                "",
                "hashFiles() is only available inside a step",
                id="hashfiles-above-a-step",
            ),
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: echo ${{ success() }}\n",
                "",
                "success() is only available in an if",
                id="status-function-outside-an-if",
            ),
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    permissions:\n"
                "      contents: ${{ vars.ACCESS }}\n" + _STEPS,
                "",
                "no rule here for an expression under "
                "'jobs.<job_id>.permissions.contents'",
                id="a-key-with-no-rule",
            ),
            # The table gives a step's uses no contexts at all.
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - uses: example/action@${{ vars.REF }}\n",
                "",
                "no rule here for an expression under 'jobs.<job_id>.steps.uses'",
                id="expression-in-a-step-uses",
            ),
            # The first "}}" on the line is inside a string; the context
            # that matters comes after it.
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    env:\n"
                "      DIGESTS: ${{ format('}}{0}', runner.temp) }}\n" + _STEPS,
                "",
                "the runner context is not available under jobs.<job_id>.env",
                id="runner-after-a-closing-brace-in-a-string",
            ),
        ],
    )
    def test_a_context_read_where_it_does_not_exist_is_reported(
        self, body, top, expected,
    ):
        problems = lint(_workflow(body, top))

        assert len(problems) == 1, problems
        assert expected in problems[0]

    def test_the_same_contexts_are_accepted_where_they_do_exist(self):
        """The other side of every case above, so the check is not a blanket no."""
        text = _workflow(
            "    if: github.ref_type == 'tag' && needs.build.result == 'success'\n"
            "    runs-on: ${{ matrix.os }}\n"
            # Lists of words on one line, plain or quoted, are read as
            # they stand, and so is a key set apart from its colon.
            "    strategy:\n"
            "      matrix:\n"
            "        os: [ubuntu-latest, macos-latest]\n"
            "        spec: [\"mcp==1.28.*\", 'mcp>=1.28,<2', [nested, \"3.10\"], ]\n"
            "    timeout-minutes : 5\n"
            "    environment:\n"
            "      name: pypi\n"
            "      url: ${{ steps.publish.outputs.url }}\n"
            "    env:\n"
            "      TOKEN: ${{ secrets.TOKEN }}\n"
            "      REF: ${{ github.ref_name }}\n"
            "    steps:\n"
            "      - if: always() && runner.os == 'Linux'\n"
            "        env:\n"
            "          SCRATCH: ${{ runner.temp }}/out.txt\n"
            "        run: |\n"
            "          echo \"${{ runner.temp }}\" \"$RUNNER_TEMP\"\n"
            "          echo ${{ format('{0} runner.temp jobs', env.SCRATCH) }}\n"
            "      - uses: example/action@v1 # runner, unrelated\n"
            "        with:\n"
            "          path: ${{ runner.temp }}/${{ env.NAME }}\n"
            "          key: ${{ hashFiles('**/uv.lock') }}-${{ matrix['os'] }}\n"
            # An input that happens to be called "if" is text, not a
            # condition, and a quoted scalar doubles its quotes.
            "          if: runner is not a word that means anything here\n"
            "          note: '${{ format(''{0}'', runner.os) }}'\n",
            "env:\n  NAME: digests.txt\n  OWNER: ${{ github.repository_owner }}\n",
        )

        assert lint(text) == []


class TestWhatCannotBeRead:
    """This reads a narrow kind of YAML, and has to know when it has left it.

    Each of these is valid YAML that says something this reader would get
    wrong, or not see at all. Every one of them used to pass.
    """

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            # An alias stands for text written somewhere else.
            pytest.param(
                "    runs-on: ubuntu-latest\n    env: *shared\n" + _STEPS,
                "an anchor, an alias or a tag",
                id="alias",
            ),
            # A merge is an alias with a key in front, and the key may
            # stand apart from its colon.
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    env:\n"
                "      << : *shared\n" + _STEPS,
                "an anchor, an alias or a tag",
                id="merge-spaced-from-its-colon",
            ),
            # A list on one line is read only if it is a list of words.
            pytest.param(
                "    runs-on: [self-hosted, *label]\n" + _STEPS,
                "an anchor, an alias or a tag",
                id="alias-in-a-flow-sequence",
            ),
            pytest.param(
                "    runs-on: [&label linux, x64]\n" + _STEPS,
                "an anchor, an alias or a tag",
                id="anchor-in-a-flow-sequence",
            ),
            pytest.param(
                "    runs-on: [[!!str linux], x64]\n" + _STEPS,
                "an anchor, an alias or a tag",
                id="tag-in-a-nested-flow-sequence",
            ),
            pytest.param(
                '    runs-on: [self-hosted, "\\x24\\x7b\\x7b env.OS }}"]\n' + _STEPS,
                "a double-quoted scalar with an escape in it",
                id="escape-in-a-flow-sequence",
            ),
            # Two steps, each a mapping of one key, and the first has an
            # if.
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    steps: [if: secrets.TOKEN != '', run: echo hello]\n",
                "a flow collection that holds a mapping or an expression",
                id="steps-as-a-flow-sequence-of-pairs",
            ),
            # Each apostrophe is a letter of its word. Taken for a pair of
            # quotes, they would hide the commas and the alias between.
            pytest.param(
                "    runs-on: [don't, *label, won't]\n" + _STEPS,
                "a flow sequence whose items cannot be told apart",
                id="quote-inside-a-plain-item",
            ),
            # A step written on one line has its keys inside the braces,
            # and its if is a condition all the same.
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - {if: \"secrets.TOKEN != ''\", run: echo hello}\n",
                "a flow collection that holds a mapping or an expression",
                id="step-as-a-flow-mapping",
            ),
            # YAML turns the escape into a dollar sign, and GitHub then
            # sees an expression that is nowhere in the file.
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    env:\n"
                '      SCRATCH: "\\x24{{ runner.temp }}"\n' + _STEPS,
                "a double-quoted scalar with an escape in it",
                id="escape-that-spells-an-expression",
            ),
            # And the same trick spells a key: this one is an if.
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - \"\\x69f\": secrets.TOKEN != ''\n"
                "        run: echo hello\n",
                "a double-quoted key with an escape in it",
                id="escape-that-spells-a-key",
            ),
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    env:\n"
                "      SCRATCH: ${{\n"
                "        runner.temp }}\n" + _STEPS,
                "an expression that does not close within its scalar",
                id="expression-over-two-lines",
            ),
            # GitHub evaluates the whole of an if; only the part inside
            # the braces was being looked at.
            pytest.param(
                "    if: ${{ github.ref_type == 'tag' }} && matrix.os == 'x'\n"
                "    runs-on: ubuntu-latest\n" + _STEPS,
                "an if that is only partly inside ${{ }}",
                id="if-partly-wrapped",
            ),
            # YAML folds these into one command, which takes back --locked;
            # read line by line, they were two commands, each one allowed.
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: >-\n"
                "          uv sync --locked --all-extras\n"
                "          --no-locked\n",
                "a folded block scalar",
                id="folded-script-stripped",
            ),
            pytest.param(
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: > # one command\n"
                "          python -m pytest -q\n"
                "          || true\n",
                "a folded block scalar",
                id="folded-script",
            ),
        ],
    )
    def test_it_is_reported_and_not_passed_over(self, body, expected):
        problems = lint(_workflow(body))

        assert len(problems) == 1, problems
        assert expected in problems[0]
        assert problems[0].endswith("which this check cannot read")


def _starting(on: str) -> str:
    """A minimal workflow whose ``on`` is written as *on*."""
    return "name: Example\n" + on + "jobs:\n  build:\n    runs-on: ubuntu-latest\n" + _STEPS


class TestTheEventsAWorkflowStartsOn:
    """The events that would hand a fork's code a token that can write are
    refused by a test above, which is only as good as its reading of ``on``.
    Each of these says pull_request_target, and the reading this replaced
    found none of them."""

    @pytest.mark.parametrize(
        "on",
        [
            pytest.param('"on":\n  push:\n  "pull_request_target":\n', id="quoted-keys"),
            pytest.param(
                "on:\n    push:\n    pull_request_target:\n      types: [opened]\n",
                id="indented-by-four",
            ),
            pytest.param(
                "on:\n  push:\n    branches: [main]\n  pull_request_target :\n",
                id="spaced-from-its-colon",
            ),
            pytest.param("on : [push, 'pull_request_target']\n", id="a-flow-list"),
            pytest.param("on:\n  - push\n  - pull_request_target\n", id="a-block-list"),
            pytest.param("'on': pull_request_target\n", id="one-event"),
        ],
    )
    def test_an_event_is_found_however_on_is_written(self, on):
        assert "pull_request_target" in _triggers(_starting(on))

    @pytest.mark.parametrize(
        "on",
        [
            pytest.param("on: {push: {}, pull_request_target: {}}\n", id="a-flow-mapping"),
            pytest.param("? on\n: pull_request_target\n", id="a-complex-key"),
            pytest.param("on: &events [push]\n", id="an-anchor"),
            pytest.param('on: "\\x70ull_request_target"\n', id="an-escape"),
            pytest.param("on:\n  *events:\n", id="an-alias-for-a-key"),
        ],
    )
    def test_an_on_this_cannot_read_is_refused(self, on):
        with pytest.raises(ValueError):
            _triggers(_starting(on))


class TestWhatAnOutsiderWrites:
    """In a script, an expression is pasted in before the shell reads it."""

    @pytest.mark.parametrize(
        "expression",
        [
            "github.event.pull_request.title",
            "github.event.pull_request.head.ref",
            "github.event.head_commit.message",
            "github.event.commits[0].author.name",
            "github.head_ref",
            "github.ref_name",
            "github.ref",
            "github['ref_name']",
            "GitHub.Event.Comment.Body",
            "github['event']['issue']['body']",
            "github[format('{0}', 'event')]",
            "toJSON(github)",
            "env.TITLE",
            "format('{0}', github . event . review . body)",
        ],
    )
    def test_a_script_that_pastes_one_in_is_reported(self, expression):
        text = _workflow(
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: |\n"
            "          echo starting\n"
            f'          echo "${{{{ {expression} }}}}"\n'
        )

        # A script is reported at the line its key is on.
        assert _outsider_text(text) == [f"line 9: ${{{{ {expression} }}}}"]

    def test_what_the_run_itself_decides_is_not(self):
        """The other side, so that the check is not a blanket no: these are
        set by the workflow, the runner or GitHub, and a value an outsider
        chose reaches the script through env, as $NAME."""
        text = _workflow(
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - env:\n"
            "          TITLE: ${{ github.event.pull_request.title }}\n"
            "          REF: ${{ github.ref_name }}\n"
            "        run: |\n"
            '          echo "$TITLE" "$REF" ${{ matrix.os }} ${{ runner.temp }}\n'
            "          echo ${{ github.sha }} ${{ github.event_name }}\n"
            "          echo ${{ github.ref_type }} ${{ format('{0}', 'event') }}\n"
            "          echo ${{ github.repository }} ${{ github.run_id }}\n"
        )

        assert _outsider_text(text) == []


# ── What the workflows are relied on to do ───────────────────────────
#
# None of this can run a workflow. What it can do is ask of every workflow
# the things the existing ones already do, so that a new file cannot be
# added without them, and hold in place each line that something else
# rests on: the flag that makes a stale lock an error, the depth of the
# clone a history scan reads, the extras a smoke test installs. Where a
# step is a script, the script itself is run.

GITHUB = WORKFLOWS.parent
DEPENDABOT = GITHUB / "dependabot.yml"
PYPROJECT = GITHUB.parent / "pyproject.toml"
_ALL = sorted(path.name for path in WORKFLOWS.glob("*.y*ml"))

_PINNED = re.compile(r"uses: [\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d+(\.\d+){0,2}")

# For each uv command whose options decide what gets installed, or read:
# the options every use of it must be given, and all it may be given.
_UV_OPTIONS = {
    "sync": ({"--locked"}, {"--locked", "--all-extras", "--extra"}),
    "export": (
        {"--locked", "--all-extras"},
        {"--locked", "--all-extras", "--no-emit-project", "--no-hashes", "--output-file"},
    ),
    "audit": ({"--locked"}, {"--locked", "--preview-features", "--ignore-until-fixed"}),
    "run": ({"--no-sync"}, {"--no-sync"}),
}
# The ones among those that take the next word as their value.
_UV_VALUES = {"--extra", "--output-file", "--preview-features", "--ignore-until-fixed"}


def _uv_misuse(line: str) -> tuple[str, str]:
    """Return the uv command *line* runs, and what is wrong with how.

    The command is empty for a line that runs none of those above, and
    the second item is empty when nothing is wrong.
    """
    if not re.search(r"(?:^|\s)uv\s", line):
        return "", ""
    words = shlex.split(line)
    at = words.index("uv")
    if any(word.startswith("UV_") for word in words[:at]):
        return "", "a UV_ variable set for the command"
    command, rest = words[at + 1], words[at + 2:]
    # uv takes its options before the command as well as after it, and one
    # written there would be read by uv and by nothing below.
    if command.startswith("-"):
        return "", "an option before the command"
    if command not in _UV_OPTIONS:
        return "", ""
    options, index = set(), 0
    while index < len(rest) and rest[index].startswith("-"):
        option = rest[index].split("=", 1)[0]
        options.add(option)
        takes = option in _UV_VALUES and "=" not in rest[index]
        index += 2 if takes else 1
    required, allowed = _UV_OPTIONS[command]
    if not required <= options <= allowed:
        return command, f"options {sorted(options)}"
    # Nothing but options, except for the command uv runs.
    if command != "run" and index != len(rest):
        return command, "more than options after the command"
    return command, ""


def _read(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def _step_lines(text: str) -> list[int]:
    """The line each step of each job starts on."""
    lines: list[int] = []
    inside = None
    for number, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if stripped == "steps:":
            inside = indent
        elif inside is not None and indent <= inside:
            inside = None
        elif inside is not None and indent == inside + 2 and stripped[:2] == "- ":
            lines.append(number)
    return lines


def _jobs(name: str) -> dict[str, list[dict[tuple[str, ...], str]]]:
    """Each job's steps, in order, each as ``{keys below the step: text}``."""
    text = _read(name)
    starts = _step_lines(text)
    found: dict[str, dict[int, dict[tuple[str, ...], str]]] = {}
    for path, line, scalar, _ in _scalars(text):
        if path[:1] == ("jobs",) and path[2:3] == ("steps",):
            start = max(number for number in starts if number <= line)
            found.setdefault(path[1], {}).setdefault(start, {})[path[3:]] = scalar
    return {
        job: [steps[start] for start in sorted(steps)]
        for job, steps in found.items()
    }


def _around_the_steps(name: str, job: str) -> list[tuple[tuple[str, ...], str]]:
    """What a job says outside its steps: its name, env, matrix and so on."""
    return [
        (path[2:], scalar)
        for path, _, scalar, _ in _scalars(_read(name))
        if path[:2] == ("jobs", job) and path[2:3] != ("steps",)
    ]


def _commands(name: str, job: str) -> list[str]:
    """Every line of every script a job runs, without blanks and comments."""
    return [
        line
        for step in _jobs(name)[job]
        for line in step.get(("run",), "").splitlines()
        if line and not line.startswith("#")
    ]


def _triggers(text: str) -> set[str]:
    """The events a workflow starts on, however its ``on`` is written.

    ``on`` can name one event, list several, or map each to its filters,
    and its keys can be quoted, spaced from their colons and indented as
    the file likes: all of that is read the way the rest of the file is.
    What this cannot read -- a value under ``on`` that ``_as_written``
    gives up on, or a line at the top of the file that is not a key at
    all, such as YAML's ``? on`` -- raises instead of being passed over,
    because an event missed here is one nobody checked.
    """
    events: set[str] = set()
    for path, number, scalar, unread in _nodes(text):
        if path == ():
            raise ValueError(f"line {number}: {scalar!r} is not a key this can read")
        if path[0] != "on":
            continue
        if unread:
            raise ValueError(f"line {number}: {unread}, under on")
        if scalar is None:
            if len(path) == 2:
                events.add(path[1])
        elif path == ("on",):
            items = _items(scalar[1:-1]) if scalar.startswith("[") else [scalar]
            events.update(_as_written(item)[0] for item in items or [])
    return events


# A property written as an index, github['event'], read as github.event.
_INDEXED = re.compile(r"\[\s*'((?:[^']|'')*)'\s*\]")
_CONTEXT_READ = re.compile(
    r"(?<![\w.-])(github|env)\b\s*(\.\s*[\w-]+|\[)?", re.IGNORECASE,
)


def _outsider_text(text: str) -> list[str]:
    """Each expression in a step's script that reads what an outsider wrote.

    GitHub puts an expression's value into the script before the shell
    reads it, so a value with a quote and a command in it runs as that
    command. Under ``github.event`` is the whole of what started the run --
    a pull request's title, body and branch name, commit messages, author
    names -- most of it written by whoever opened the pull request;
    ``github.head_ref`` is that branch's name, and ``github.ref_name`` and
    ``github.ref`` are the name of whatever branch or tag was pushed, which
    is as free to hold shell syntax; and the whole ``github`` context, or
    one indexed by something computed, holds all of it. ``env``
    can hold any of those once a step has put it there. A script reads
    such values from the environment, as ``$NAME``, where the shell treats
    them as text; an expression that reads one inside a script is reported.
    """
    found = []
    for path, number, scalar, _ in _scalars(text):
        if path[:1] != ("jobs",) or path[2:] != ("steps", "run"):
            continue
        for expression in _expressions(path, scalar)[0]:
            plain = _INDEXED.sub(
                lambda index: "." + index.group(1).replace("''", "'"), expression,
            )
            for match in _CONTEXT_READ.finditer(_STRING.sub("''", plain)):
                context = match.group(1).lower()
                member = re.sub(r"[\s.]", "", match.group(2) or "").lower()
                if context == "env" or member in (
                    "", "[", "event", "head_ref", "ref_name", "ref",
                ):
                    found.append(f"line {number}: ${{{{{expression}}}}}")
                    break
    return found


def _optional_dependencies() -> str:
    """That table of pyproject.toml, as text: Python 3.10 has no TOML parser."""
    text = PYPROJECT.read_text(encoding="utf-8")
    return re.search(
        r"^\[project\.optional-dependencies\]\n(.*?)^\[", text, re.S | re.M,
    ).group(1)


class TestEveryWorkflowKeepsTheHouseRules:
    @pytest.mark.parametrize("name", _ALL)
    def test_every_action_is_pinned_to_a_commit_with_its_version_beside_it(
        self, name,
    ):
        """A tag can be moved to other code; a commit cannot be.

        The version in the comment is what a person reads and what
        Dependabot rewrites together with the commit, so it has to be
        there, on the same line.
        """
        text = _read(name)
        written = [
            line.strip().removeprefix("- ")
            for line in text.splitlines()
            if re.match(r"\s*(- )?uses:", line)
        ]
        read = [
            scalar for path, _, scalar, _ in _scalars(text) if path[-1:] == ("uses",)
        ]

        assert written
        # Every use the reader found is one of the lines just matched: a
        # `uses` spelled some way the pattern above cannot see would be
        # one nobody checked.
        assert len(read) == len(written)
        for line in written:
            assert _PINNED.fullmatch(line), line

    @pytest.mark.parametrize("name", _ALL)
    def test_the_token_starts_out_able_to_read_and_nothing_more(self, name):
        granted = {
            path[1:]: scalar
            for path, _, scalar, _ in _scalars(_read(name))
            if path[:1] == ("permissions",)
        }

        assert granted == {("contents",): "read"}

    def test_only_the_two_jobs_that_have_to_write_can(self):
        """Publishing mints an identity token; code scanning uploads results.

        Nothing else is given anything but read access, which is also what
        keeps a workflow from commenting, pushing, merging or releasing.
        """
        widened = {
            (name, path[1], path[3:], scalar)
            for name in _ALL
            for path, _, scalar, _ in _scalars(_read(name))
            if path[:1] == ("jobs",)
            and path[2:3] == ("permissions",)
            and scalar not in ("read", "none")
        }

        assert widened == {
            ("codeql.yml", "analyze", ("security-events",), "write"),
            ("publish.yml", "publish", ("id-token",), "write"),
        }

    @pytest.mark.parametrize("name", _ALL)
    def test_no_secret_is_read_but_the_token_github_provides(self, name):
        read = set()
        for path, _, scalar, _ in _scalars(_read(name)):
            # jobs.<job_id>.secrets hands secrets on to a called workflow.
            assert path[2:3] != ("secrets",)
            for expression in _expressions(path, scalar)[0]:
                read.update(
                    (match.group(1) or "every one of them").upper()
                    for match in re.finditer(
                        r"(?<![\w.-])secrets\b(?:\.([\w-]+))?",
                        _STRING.sub("''", expression),
                        re.IGNORECASE,
                    )
                )

        assert read <= {"GITHUB_TOKEN"}

    @pytest.mark.parametrize("name", _ALL)
    def test_it_starts_only_on_events_that_give_a_fork_no_write_access(
        self, name,
    ):
        """A pull request from a fork runs with a token that can only read.

        The events that would run a fork's code with more than that --
        pull_request_target, workflow_run -- are not used anywhere.
        """
        events = _triggers(_read(name))

        assert events
        assert events <= {"push", "pull_request", "schedule", "workflow_dispatch"}

    @pytest.mark.parametrize("name", _ALL)
    def test_no_script_reads_what_an_outsider_wrote(self, name):
        """A pull request's title, branch name or commit message is text
        its author chose, and in a script an expression is pasted in
        before the shell reads it. Such values reach a script through env."""
        assert _outsider_text(_read(name)) == []

    def test_nothing_that_guards_a_change_is_optional_or_allowed_to_fail(self):
        """A job or step with `if: false`, or `continue-on-error: true`, is
        still listed, and still green. So no job or step in these files has
        either, but three conditions. The audit of the newest releases does
        not run on a pull request, which does not change what upstream
        released (and the audit of the lock does run). And in publish.yml
        only a tag is published, and only a tag is checked against the
        package version, which on a dispatch against a branch there is no
        tag to check; which step that check is, is held above.

        Each one is counted: a second `if` in a job that already has one
        is a second condition.

        A step's shell is GitHub's own bash, or the platform's default:
        both stop at the first command that fails, and one written out by
        hand, such as `bash {0}`, need not.
        """
        guarded = sorted(
            (name, path)
            for name in _ALL
            for path, _, scalar, _ in _nodes(_read(name))
            # Each key once, where it is written, whatever follows it.
            if scalar is None
            and (
                _is_condition(path)
                or path[:1] == ("jobs",)
                and path[2:] in (("continue-on-error",), ("steps", "continue-on-error"))
            )
        )
        conditions = sorted(
            (name, path, scalar)
            for name in _ALL
            for path, _, scalar, _ in _scalars(_read(name))
            if _is_condition(path)
        )
        shells = {
            scalar
            for name in _ALL
            for path, _, scalar, _ in _scalars(_read(name))
            if path[-1:] == ("shell",)
        }

        assert guarded == [
            ("dependency-audit.yml", ("jobs", "latest", "if")),
            ("publish.yml", ("jobs", "build", "steps", "if")),
            ("publish.yml", ("jobs", "publish", "if")),
        ]
        assert conditions == [
            (
                "dependency-audit.yml", ("jobs", "latest", "if"),
                "github.event_name != 'pull_request'",
            ),
            ("publish.yml", ("jobs", "build", "steps", "if"), "github.ref_type == 'tag'"),
            ("publish.yml", ("jobs", "publish", "if"), "github.ref_type == 'tag'"),
        ]
        assert shells == {"bash"}
        assert not any(
            "defaults" in path for name in _ALL for path, *_ in _nodes(_read(name))
        )

    @pytest.mark.parametrize("name", _ALL)
    def test_a_checkout_does_not_leave_the_token_in_the_clone(self, name):
        """No job here pushes, so none needs git to stay signed in.

        The publishing workflow's build job least of all: it installs the
        project and runs the whole test suite in that clone.
        """
        checkouts = [
            step
            for steps in _jobs(name).values()
            for step in steps
            if "actions/checkout@" in step.get(("uses",), "")
        ]

        assert checkouts
        for step in checkouts:
            assert step.get(("with", "persist-credentials")) == "false"

    def test_the_workflows_this_rests_on_are_all_there(self):
        """Deleting one would leave every test about it with nothing to fail."""
        assert set(_ALL) >= {
            "ci.yml", "codeql.yml", "dependency-audit.yml",
            "dependency-review.yml", "publish.yml", "secret-scan.yml",
        }
        assert DEPENDABOT.is_file()


class TestWhatTheJobsInstall:
    def test_the_tests_run_on_what_the_lock_pins(self):
        commands = _commands("ci.yml", "test")
        installs = [
            line for line in commands if re.search(r"\buv sync\b|install", line)
        ]

        assert installs == ["uv sync --locked --all-extras"]
        # Installed first: run first, the tests would find nothing to test,
        # or test whatever the runner happened to have.
        assert commands.index(installs[0]) < commands.index(
            "uv run --no-sync python -m pytest -q"
        )

    def test_they_still_run_on_every_system_and_python_they_did(self):
        around = _around_the_steps("ci.yml", "test")
        matrix = " ".join(
            scalar for path, scalar in around if path[:2] == ("strategy", "matrix")
        )

        assert set(re.findall(r"\d\.\d+", matrix)) == {"3.10", "3.12", "3.14"}
        assert set(re.findall(r"\w+-latest", matrix)) == {
            "ubuntu-latest", "macos-latest", "windows-latest",
        }
        # uv would otherwise choose an interpreter for itself, and the
        # matrix would name one Python and test another.
        assert (("env", "UV_PYTHON"), "${{ matrix.python-version }}") in around
        assert (("env", "UV_PYTHON_DOWNLOADS"), "never") in around

    @pytest.mark.parametrize("name", _ALL)
    def test_a_lock_out_of_step_with_pyproject_is_an_error_not_a_reinstall(
        self, name,
    ):
        """--locked stops; --frozen installs the stale lock; neither rewrites.

        And `uv run` re-syncs before it runs, so without --no-sync it
        would put back whatever the step before it had arranged.

        uv lets a later option take back an earlier one -- --no-locked
        undoes --locked -- and reads the same switches from UV_LOCKED,
        UV_FROZEN and UV_NO_SYNC. So every option these commands are given
        is one on a short list, written after the command, the ones that
        matter are always there, and no UV_ variable is set but the two
        that choose the interpreter.
        """
        seen = set()
        for job in _jobs(name):
            for line in _commands(name, job):
                command, wrong = _uv_misuse(line)
                assert not wrong, (wrong, line)
                seen.add(command)

        assert set(re.findall(r"\bUV_[A-Z_]+", _read(name))) <= {
            "UV_PYTHON", "UV_PYTHON_DOWNLOADS",
        }
        if name in ("ci.yml", "dependency-audit.yml", "publish.yml"):
            assert seen - {""}

    @pytest.mark.parametrize(
        ("line", "wrong"),
        [
            ("uv --frozen sync --all-extras", "an option before the command"),
            ("uv --no-locked sync --locked --all-extras", "an option before the command"),
            ("uv -q run --no-sync python -m pytest -q", "an option before the command"),
            ("uv sync --locked --all-extras --no-locked", "options"),
            ("uv sync --all-extras", "options"),
            ("uv run python -m pytest -q", "options"),
            ("uv audit --locked --no-extra mcp", "options"),
            ("UV_FROZEN=1 uv sync --locked", "a UV_ variable"),
            ("uv sync --locked --extra dev ruff", "more than options"),
        ],
    )
    def test_a_uv_command_that_could_leave_the_lock_is_refused(self, line, wrong):
        assert wrong in _uv_misuse(line)[1]

    @pytest.mark.parametrize(
        ("line", "command"),
        [
            ("uv sync --locked --extra dev", "sync"),
            ("uv run --no-sync python -m ruff check src tests", "run"),
            ('uv pip install "${{ matrix.mcp-spec }}"', ""),
            ("python -m pip install -e .", ""),
        ],
    )
    def test_what_the_workflows_do_with_uv_is_not(self, line, command):
        assert _uv_misuse(line) == (command, "")

    def test_one_job_and_only_one_resolves_afresh(self):
        """pip, pointed at the project or at what was built from it.

        Held to the lock by --constraint, that is an install of known
        versions. Without it, it is whatever was released this morning,
        and exactly one job is meant to find that out.
        """
        afresh = {
            job
            for job in _jobs("ci.yml")
            for line in _commands("ci.yml", job)
            if re.search(r"(?<!uv )pip install\b.*(-e |\.\[|dist/)", line)
            and "--constraint" not in line
        }

        assert afresh == {"latest-dependencies"}
        named = dict(_around_the_steps("ci.yml", "latest-dependencies"))[("name",)]
        assert "Latest" in named and "not from uv.lock" in named

    def test_the_newest_versions_are_tried_with_every_extra(self):
        """An extra left out of that install is one whose newest releases
        are never tried: a keyring release that breaks Worsaga would reach
        everyone with [secure] and turn nothing here red. So the job asks
        for every extra pyproject.toml declares, and then runs the tests."""
        commands = _commands("ci.yml", "latest-dependencies")
        (install,) = [line for line in commands if re.search(r"pip install\b.*-e ", line)]
        (asked,) = re.findall(r'-e "\.\[([^\]]*)\]"$', install)
        declared = set(re.findall(r"^([\w-]+) = ", _optional_dependencies(), re.M))

        assert {"mcp", "secure", "yaml", "dev"} <= declared
        assert set(asked.split(",")) == declared
        assert commands.index(install) < commands.index("python -m pytest -q")

    def test_uv_is_one_version_everywhere_and_checked_when_it_is_fetched(self):
        setups = [
            step
            for name in _ALL
            for steps in _jobs(name).values()
            for step in steps
            if "astral-sh/setup-uv@" in step.get(("uses",), "")
        ]
        versions = {step.get(("with", "version"), "") for step in setups}

        assert len(setups) >= 4
        assert len(versions) == 1
        assert re.fullmatch(r"\d+\.\d+\.\d+", versions.pop())
        for step in setups:
            assert step.get(("with", "require-checksums")) == "true"

    @staticmethod
    def _uv_order(steps) -> tuple[int | None, int | None]:
        """The first step of a job that runs uv, and the first that installs it."""
        runs = [
            index for index, step in enumerate(steps)
            if any(re.search(r"\buv ", line) for line in _script(step))
        ]
        setups = [
            index for index, step in enumerate(steps)
            if "astral-sh/setup-uv@" in step.get(("uses",), "")
        ]
        return min(runs, default=None), min(setups, default=None)

    def test_every_job_that_runs_uv_installs_it_first(self):
        """In an earlier step than the first one that runs it.

        A setup step somewhere in the job is not enough: one that comes
        after the first uv command leaves that command to whatever uv the
        runner image happens to carry, at whatever version, or to none.
        """
        checked = set()
        for name in _ALL:
            for job, steps in _jobs(name).items():
                ran, installed = self._uv_order(steps)
                if ran is None:
                    continue
                checked.add((name, job))
                assert installed is not None and installed < ran, (name, job)

        # Not a check that found nothing to hold to it.
        assert {
            ("ci.yml", "test"), ("ci.yml", "package-smoke"), ("publish.yml", "build"),
        } <= checked

    def test_a_job_that_installs_uv_after_running_it_is_caught(self):
        steps = _jobs("ci.yml")["test"]
        ran, installed = self._uv_order(steps)
        assert installed is not None and installed < ran

        setup = steps[installed]
        ran, installed = self._uv_order(
            [step for step in steps if step is not setup] + [setup]
        )

        assert installed is not None and ran < installed

    def test_the_declared_mcp_floor_is_one_of_the_releases_held(self):
        """The floor is a promise in pyproject.toml that nothing else installs.

        And it is held as one release, the floor itself: a selection with
        room in it, such as 1.28.*, installs the newest release it allows,
        and a job that says the floor works would be running 1.28.1.
        """
        requirements = pytest.importorskip("packaging.requirements")
        utils = pytest.importorskip("packaging.utils")
        version = pytest.importorskip("packaging.version")
        (text,) = re.findall(
            r'^mcp = \["([^"]+)"\]$', _optional_dependencies(), re.M,
        )
        declared = requirements.Requirement(text)
        (floor,) = [
            spec.version for spec in declared.specifier if spec.operator == ">="
        ]
        around = dict(_around_the_steps("ci.yml", "mcp-compat"))
        held = around[("strategy", "matrix", "mcp-spec")]
        assert held.startswith("[") and held.endswith("]")
        selected = [
            requirements.Requirement(_as_written(item)[0])
            for item in _items(held[1:-1])
        ]
        commands = _commands("ci.yml", "mcp-compat")

        # Every selection is a release of mcp. Another package at the
        # floor's version would be installed beside the locked mcp, and
        # the check below would ask that package which version it is.
        assert selected and all(
            utils.canonicalize_name(requirement.name)
            == utils.canonicalize_name(declared.name)
            for requirement in selected
        ), held
        assert any(
            len(specs := list(requirement.specifier)) == 1
            and specs[0].operator == "=="
            and "*" not in specs[0].version
            and version.Version(specs[0].version) == version.Version(floor)
            for requirement in selected
        ), held
        # And the ends of both lines, which nothing else installs either:
        # the newest release of the first, and the first of the second.
        assert declared.specifier.contains("2.0.0")
        # As versions: "1.28" and "1.28.0" are one.
        assert {
            frozenset((spec.operator, version.Version(spec.version))
                      for spec in requirement.specifier)
            for requirement in selected
        } == {
            frozenset((operator, version.Version(number)) for operator, number in wanted)
            for wanted in (
                [("==", floor)], [(">=", floor), ("<", "2")], [("==", "2.0.0")],
            )
        }
        # On the oldest Python there is, in both places it is said.
        (oldest,) = re.findall(
            r'^requires-python = ">=([\d.]+)"$',
            (WORKFLOWS.parents[1] / "pyproject.toml").read_text(encoding="utf-8"), re.M,
        )
        assert around[("env", "UV_PYTHON")].strip('"') == oldest
        assert [
            step[("with", "python-version")].strip('"')
            for step in _jobs("ci.yml")["mcp-compat"]
            if ("with", "python-version") in step
        ] == [oldest]
        assert commands[:3] == [
            "uv sync --locked --all-extras",
            'uv pip install "${{ matrix.mcp-spec }}"',
            "uv pip check",
        ]
        # And the tests do not start until the environment has been
        # asked which mcp it holds, and the answer is the one selected.
        (check,) = [line for line in commands if "specifier.contains" in line]
        opening, closing = 'uv run --no-sync python -c "', '" "${{ matrix.mcp-spec }}"'
        assert check.startswith(opening) and check.endswith(closing)
        assert commands.index(check) < commands.index(
            "uv run --no-sync python -m pytest -q"
        )
        # The check is a line of Python, so it is run: against a package
        # this environment certainly holds, at the version it holds and
        # at one it does not. Nothing in it is anything the shell would
        # rewrite on the way, so what runs here is what runs there.
        code = check[len(opening):-len(closing)]
        assert not set(code) & set('"$`\\')
        held = importlib.metadata.version("pytest")
        for selected, accepted in ((f"pytest=={held}", True), ("pytest==0.0.1", False)):
            result = subprocess.run(
                [sys.executable, "-c", code, selected],
                capture_output=True, text=True,
            )
            assert (result.returncode == 0) is accepted, result.stderr
            assert result.stdout.strip() == f"pytest {held}"


class TestTheLintJob:
    def test_ruff_is_the_one_the_lock_pins(self):
        assert _commands("ci.yml", "lint") == [
            "uv sync --locked --extra dev",
            "uv run --no-sync python -m ruff check src tests",
        ]


def _find_bash() -> str | None:
    """A bash that can read this checkout at the path Python knows it by.

    On Windows the first ``bash`` on PATH is often WSL's, which cannot
    open a ``C:/`` path at all; the one that ships with Git can.
    """
    candidates = [shutil.which("bash")]
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(variable)
        if root:
            candidates.append(str(Path(root) / "Git" / "bin" / "bash.exe"))
    for candidate in candidates:
        if not candidate or not Path(candidate).exists():
            continue
        try:
            probe = subprocess.run(
                [candidate, "-c", 'test -d "$1"', "bash", WORKFLOWS.as_posix()],
                capture_output=True,
                timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.returncode == 0:
            return candidate
    return None


@pytest.fixture(scope="module")
def bash():
    found = _find_bash()
    if found is None or shutil.which("git") is None:
        pytest.skip("needs git, and a bash that can read this checkout")
    return found


def _run_step(bash, script, tmp_path, cwd, env, **stand_ins):
    """Run one step's script as a runner does, with stand-ins for commands.

    GitHub runs a ``shell: bash`` step as ``bash --noprofile --norc -eo
    pipefail``. The stand-ins are put ahead of the real commands from
    inside bash, because the bash found on Windows puts its own tools
    ahead of whatever PATH it was handed.
    """
    shims = tmp_path / "shims"
    shims.mkdir(exist_ok=True)
    for command, body in stand_ins.items():
        path = shims / command
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8", newline="\n")
        path.chmod(0o755)
    step = tmp_path / "step.sh"
    step.write_text(script + "\n", encoding="utf-8", newline="\n")
    return subprocess.run(
        [
            bash, "-c",
            'shims=$(cd "$1" && pwd) || exit 99; shift; '
            'PATH="$shims:$PATH" exec bash --noprofile --norc -eo pipefail "$@"',
            "bash", shims.as_posix(), step.as_posix(),
        ],
        cwd=cwd,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
    )


_GIT = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


class _Commits:
    """A repository written out commit by commit, through git fast-import."""

    def __init__(self) -> None:
        self.stream: list[str] = []
        self.count = 0

    def commit(
        self,
        ref: str,
        parent: int | None = None,
        merge: int | None = None,
        files: dict[str, str] | None = None,
        removed: tuple[str, ...] = (),
    ) -> int:
        """Add a commit to *ref*; return its mark.

        Unless *files* says what the commit writes, it writes a file of its
        own, so that every commit has a line in it to read. *removed* are
        files it deletes.
        """
        self.count += 1
        message = f"commit {self.count}"
        self.stream.extend([
            f"commit refs/heads/{ref}",
            f"mark :{self.count}",
            "committer A Student <student@example.invalid> "
            f"{1700000000 + self.count} +0000",
            f"data {len(message)}",
            message,
        ])
        if parent is not None:
            self.stream.append(f"from :{parent}")
        if merge is not None:
            self.stream.append(f"merge :{merge}")
        if files is None:
            files = {f"file-{self.count}.txt": f"line {self.count}\n"}
        for path, content in files.items():
            data = content.encode()
            self.stream.extend([f"M 644 inline {path}", f"data {len(data)}", content])
        self.stream.extend(f"D {path}" for path in removed)
        self.stream.append("")
        return self.count

    def write(self, repo: Path) -> dict[int, str]:
        """Make *repo* out of the commits; return each mark's commit id."""
        env = {**os.environ, **_GIT}
        marks = repo.parent / f"{repo.name}.marks"
        subprocess.run(
            ["git", "init", "--quiet", str(repo)],
            check=True, capture_output=True, env=env,
        )
        subprocess.run(
            ["git", "fast-import", "--quiet", f"--export-marks={marks}"],
            cwd=repo, check=True, capture_output=True, env=env,
            input="\n".join(self.stream).encode(),
        )
        return {
            int(mark.lstrip(":")): commit
            for mark, commit in (
                line.split() for line in marks.read_text().splitlines()
            )
        }


def _history(repo: Path) -> dict[str, list[str]]:
    """Make a repository with a long branch in it; return its commits.

    ``base`` is two commits on main. ``proposed`` is what a pull request
    from the branch would propose: forty commits on the branch itself,
    one of them a merge, and the two commits that merge brought in from a
    third branch. ``later`` is a commit main gained after the branch left
    it. Forty is the point -- a list of a pull request's commits arrives
    thirty to a page.
    """
    made = _Commits()
    first = made.commit("main")
    base = [first, made.commit("main", parent=first)]
    side = [made.commit("side", parent=base[-1])]
    side.append(made.commit("side", parent=side[-1]))
    topic = [made.commit("topic", parent=base[-1])]
    for number in range(39):
        topic.append(made.commit(
            "topic", parent=topic[-1], merge=side[-1] if number == 19 else None,
        ))
    later = [made.commit("main", parent=base[-1])]

    ids = made.write(repo)
    return {
        "base": [ids[mark] for mark in base],
        "proposed": [ids[mark] for mark in side + topic],
        "tip": [ids[topic[-1]]],
        "later": [ids[mark] for mark in later],
    }


def _conflict_resolved(repo: Path, added: str) -> dict[str, str]:
    """Make a repository whose merge adds a line that neither side had.

    Two branches change the same line of a file differently, and the merge
    that joins them settles it by writing *added* as well -- what a person
    resolving a conflict can do -- and the next commit takes that line out
    again. Returns the commit the branch left from and the branch's tip.
    """
    made = _Commits()
    base = made.commit("main", files={"notes.txt": "one\n"})
    side = made.commit("side", parent=base, files={"notes.txt": "side\n"})
    topic = made.commit("topic", parent=base, files={"notes.txt": "topic\n"})
    merged = made.commit(
        "topic", parent=topic, merge=side,
        files={"notes.txt": f"settled\n{added}\n"},
    )
    tip = made.commit("topic", parent=merged, files={"notes.txt": "settled\n"})
    ids = made.write(repo)
    return {"base": ids[base], "tip": ids[tip]}


def _some_with_nothing_to_read(repo: Path) -> dict[str, object]:
    """Make a branch where some commits add or change no line of text.

    The scanner counts a commit it read a patch of a file in, and a commit
    with none -- an empty one, one that only deletes a file, one that only
    adds a binary file, a merge that keeps its first parent's tree -- is
    not counted, however many of them git lists (gitleaks 8.30.1,
    detect/detect.go and sources/git.go). Taking a line out of a file
    that stays is a patch of it, and counts. Returns the two ends, and how
    many commits between them the scanner would say it read.
    """
    made = _Commits()
    base = made.commit("main", files={"notes.txt": "one\ntwo\n", "old.txt": "old\n"})
    read = [made.commit("topic", parent=base)]
    unread = [made.commit("topic", parent=read[-1], files={})]
    unread.append(made.commit("topic", parent=unread[-1], files={}, removed=("old.txt",)))
    unread.append(made.commit("topic", parent=unread[-1], files={"blob.bin": "\x00\x01\x02"}))
    read.append(made.commit("topic", parent=unread[-1], files={"notes.txt": "one\n"}))
    side = made.commit("side", parent=base)
    unread.append(made.commit("topic", parent=read[-1], merge=side, files={}))
    read.append(made.commit("topic", parent=unread[-1]))
    ids = made.write(repo)
    return {
        "base": ids[base], "tip": ids[read[-1]],
        "listed": len(read) + len(unread) + 1, "read": len(read) + 1,
    }


# Stands in for the scanner: it writes down what it was asked, and what it
# would have read. The scanner (gitleaks 8.30.1, sources/git.go) runs
# `git log -p -U0` followed by the options it was handed, split on spaces,
# and reads the added lines of that patch; the same command is run here,
# and which commits the same options list.
_SCANNER = (
    'for argument in "$@"; do\n'
    '  printf \'%s\\n\' "$argument" >> "$SEEN/arguments"\n'
    '  case "$argument" in\n'
    "    --log-opts=*) options=${argument#--log-opts=} ;;\n"
    '    --report-template=*) cp "${argument#--report-template=}" "$SEEN/template" ;;\n'
    '    --gitleaks-ignore-path=*) cp "${argument#--gitleaks-ignore-path=}" "$SEEN/known" ;;\n'
    "  esac\n"
    "done\n"
    'git log -p -U0 $options > "$SEEN/patches"\n'
    # --diff-merges asks for patches of its own accord; --no-patch, last,
    # leaves only the list.
    'git log --format=%H $options --no-patch > "$SEEN/commits"\n'
    # And it ends the way the scanner does: with the number of commits it
    # read -- every one listed, unless a test says otherwise or asks for
    # no number at all -- an error line if a test asks for one, and an
    # exit status.
    'if [ -z "${SILENT:-}" ]; then\n'
    '  echo "12:00AM INF ${READ:-$(wc -l < "$SEEN/commits")} commits scanned." >&2\n'
    "fi\n"
    'if [ -n "${COMPLAINT:-}" ]; then echo "12:00AM ERR $COMPLAINT" >&2; fi\n'
    'exit "${VERDICT:-0}"\n'
)


@pytest.mark.parametrize("name", _ALL)
def test_no_script_needs_a_newer_bash_than_macos_has(name):
    """macOS ships bash 3.2, and these scripts are run there too.

    Some in the macOS jobs, and the rest by this suite, which runs the
    steps themselves on whatever system it is on. Changing case inside an
    expansion, mapfile, associative arrays and the rest came with bash 4;
    Linux and Windows have it, so such a line fails on a Mac alone.
    """
    newer = re.compile(
        r"\$\{\w+(?:\[[^]]*\])?(?:\^\^?|,,?|@[A-Za-z])[^}]*\}"
        r"|\b(?:mapfile|readarray|coproc)\b|\b(?:declare|local|typeset)\s+-\w*[Anlu]"
        r"|\|&|&>>"
    )
    assert newer.search('commit="${commit,,}"') and newer.search("declare -A seen")
    assert not newer.search('"${1//0/}" "${counted:-an unknown, or no} number"')

    assert [
        line for job in _jobs(name) for line in _commands(name, job)
        if newer.search(line)
    ] == []


class TestTheSecretScan:
    NAME = "secret-scan.yml"

    def _step(self, marker: str) -> dict[tuple[str, ...], str]:
        (step,) = [
            step
            for step in _jobs(self.NAME)["secret-scan"]
            if marker in step.get(("run",), "")
        ]
        return step

    def test_every_push_to_any_branch_or_tag_and_every_pull_request(self):
        """A release is a tag, and a tag can point where main never went.

        So the workflow that scans starts on every push and every pull
        request, with no branch, tag or path filter on either: a filter
        is a push that is never scanned.
        """
        scanning = {
            name
            for name in _ALL
            for job in _jobs(name)
            for line in _commands(name, job)
            if line.startswith("gitleaks ")
        }
        assert scanning == {self.NAME}
        text = _read(self.NAME)

        assert _triggers(text) == {"push", "pull_request"}
        assert [
            path for path, _, _, _ in _scalars(text) if path[:1] == ("on",)
        ] == []

    def _scan(
        self, bash, tmp_path, repo, listed=None, **event,
    ) -> subprocess.CompletedProcess:
        """Run the scan step in *repo*; what the scanner saw is in ``seen``.

        *listed* takes the place of the findings the step has written down.
        """
        script = self._step("gitleaks git")[("run",)]
        if listed is not None:
            before, _, after = self._known(script)
            script = before + "".join(f"{entry}\n" for entry in listed) + after
        seen = tmp_path / "seen"
        seen.mkdir()
        runner = tmp_path / "runner"
        runner.mkdir()
        env = {
            "EVENT_NAME": "", "PR_BASE": "", "PR_HEAD": "",
            "PUSH_BEFORE": "", "PUSH_AFTER": "",
            **_GIT,
            "RUNNER_TEMP": runner.as_posix(),
            "SEEN": seen.as_posix(),
            **event,
        }
        return _run_step(
            bash, script, tmp_path, repo, env, gitleaks=_SCANNER,
        )

    @staticmethod
    def _known(script: str) -> tuple[str, list[str], str]:
        """The step's script around its list of known findings, and the list."""
        found = re.search(r"(?s)\A(.*<<'KNOWN'\n)(.*?)(KNOWN\n.*)\Z", script)
        assert found and script.count("KNOWN") == 2
        return found[1], found[2].splitlines(), found[3]

    def _scanned(self, bash, tmp_path, repo, **event) -> tuple[set[str], list[str]]:
        result = self._scan(bash, tmp_path, repo, **event)

        assert result.returncode == 0, result.stderr
        seen = tmp_path / "seen"
        return (
            set((seen / "commits").read_text().split()),
            (seen / "arguments").read_text().splitlines(),
        )

    def test_all_of_history_is_fetched(self):
        """The default clone is one commit deep, and a range of it is empty."""
        checkout = _jobs(self.NAME)["secret-scan"][0]

        assert "actions/checkout@" in checkout[("uses",)]
        assert checkout[("with", "fetch-depth")] == "0"

    def test_the_two_ends_of_the_range_are_the_ones_the_event_names(self):
        steps = _jobs(self.NAME)["secret-scan"]
        scan = self._step("gitleaks git")

        assert {path[1]: value for path, value in scan.items() if path[0] == "env"} == {
            "EVENT_NAME": "${{ github.event_name }}",
            "PR_BASE": "${{ github.event.pull_request.base.sha }}",
            "PR_HEAD": "${{ github.event.pull_request.head.sha }}",
            "PUSH_BEFORE": "${{ github.event.before }}",
            "PUSH_AFTER": "${{ github.sha }}",
        }
        # The checkout is the only action in the job: no action decides
        # what is scanned, and nothing asks the API for a list of commits.
        assert [("uses",) in step for step in steps] == [True, False, False, False]
        script = "\n".join(_commands(self.NAME, "secret-scan"))
        for narrowing in (
            "--first-parent", "--no-merges", "--max-count", "--since",
            "per_page", "api.github.com", "gh api", "GITHUB_TOKEN",
        ):
            assert narrowing not in script

    def test_every_commit_of_a_long_pull_request_is_scanned(self, bash, tmp_path):
        """All forty-two, the two that came in through a merge included."""
        commits = _history(tmp_path / "repo")

        scanned, arguments = self._scanned(
            bash, tmp_path, tmp_path / "repo",
            EVENT_NAME="pull_request",
            PR_BASE=commits["base"][-1],
            PR_HEAD=commits["tip"][0],
        )

        assert len(commits["proposed"]) == 42
        assert scanned == set(commits["proposed"])
        # The options reach git split at spaces, each one whole.
        (options,) = [
            argument.removeprefix("--log-opts=")
            for argument in arguments if argument.startswith("--log-opts=")
        ]
        assert options.split(" ") == [
            "--diff-merges=first-parent",
            f"{commits['base'][-1]}..{commits['tip'][0]}",
        ]

    def test_what_a_merge_itself_adds_is_read(self, bash, tmp_path):
        """git prints no patch for a merge commit unless it is asked to.

        So a line written while settling a conflict, and taken out again
        by the next commit, was in no patch the scanner read: the merge
        showed nothing and the next commit only a removal. Shown against
        its first parent, a merge's patch holds every line it adds there,
        and the commits on its other side are still listed and read.
        """
        added = "a line that only the merge commit adds"
        ends = _conflict_resolved(tmp_path / "repo", added)

        scanned, _ = self._scanned(
            bash, tmp_path, tmp_path / "repo",
            EVENT_NAME="pull_request", PR_BASE=ends["base"], PR_HEAD=ends["tip"],
        )

        patches = (tmp_path / "seen" / "patches").read_text()
        assert f"\n+{added}\n" in patches
        assert len(scanned) == 4

    @pytest.mark.parametrize(
        ("rules", "path"),
        [
            pytest.param({".gitattributes": "notes.txt -diff\n"}, "notes.txt", id="no-diff"),
            pytest.param(
                {"docs/.gitattributes": "* binary\n"}, "docs/notes.txt",
                id="binary-in-a-folder",
            ),
        ],
    )
    def test_the_change_cannot_mark_a_file_as_one_git_does_not_show(
        self, bash, tmp_path, rules, path,
    ):
        """git prints no patch of a file its attributes call binary.

        It takes those attributes from the .gitattributes files of the
        checkout, which on a pull request are the pull request's. One that
        marks a text file -diff or binary turns every patch of it into
        "Binary files ... differ", for the step's count and the scanner
        alike, and the two agree on reading nothing of it.
        """
        added = "a line in a file the change calls binary"
        made = _Commits()
        base = made.commit("main")
        tip = made.commit("topic", parent=base, files={**rules, path: f"{added}\n"})
        repo = tmp_path / "repo"
        ids = made.write(repo)
        env = {**os.environ, **_GIT}
        subprocess.run(
            ["git", "checkout", "--quiet", ids[tip]],
            cwd=repo, check=True, capture_output=True, env=env,
        )
        # The rule is in force in this checkout.
        marked = subprocess.run(
            ["git", "check-attr", "diff", "--", path],
            cwd=repo, check=True, capture_output=True, text=True, env=env,
        )
        assert marked.stdout.strip() == f"{path}: diff: unset"

        scanned, _ = self._scanned(
            bash, tmp_path, repo,
            EVENT_NAME="pull_request", PR_BASE=ids[base], PR_HEAD=ids[tip],
        )

        patches = (tmp_path / "seen" / "patches").read_text()
        assert f"\n+{added}\n" in patches
        assert "Binary files" not in patches
        assert scanned == {ids[tip]}

    def test_a_clone_cut_short_is_not_scanned(self, bash, tmp_path):
        """A shallow clone's history stops at the cut, and a range that
        reaches past it is quietly shorter than the one that was pushed."""
        commits = _history(tmp_path / "full")
        subprocess.run(
            [
                "git", "clone", "--quiet", "--depth", "3", "--branch", "topic",
                (tmp_path / "full").as_uri(), str(tmp_path / "repo"),
            ],
            check=True, capture_output=True, env={**os.environ, **_GIT},
        )

        result = self._scan(
            bash, tmp_path, tmp_path / "repo",
            EVENT_NAME="push",
            PUSH_BEFORE=commits["base"][-1],
            PUSH_AFTER=commits["tip"][0],
        )

        assert result.returncode != 0
        assert "shallow" in result.stderr
        assert not (tmp_path / "seen" / "arguments").exists()

    def test_a_history_git_cannot_read_stops_the_step_before_the_scan(
        self, bash, tmp_path,
    ):
        """The scanner logs git's failure and carries on.

        gitleaks 8.30.1 reads git's complaints as log lines and stops
        reading the patch, and git's exit status is only written at debug
        level (sources/git.go): a range git could not read ends in exit 0
        and "no leaks found". So the step runs the scanner's git command
        itself first, and stops on any failure or complaint.
        """
        repo = tmp_path / "repo"
        commits = _history(repo)
        env = {**os.environ, **_GIT}
        blob = subprocess.run(
            ["git", "rev-parse", f"{commits['tip'][0]}:file-10.txt"],
            cwd=repo, check=True, capture_output=True, text=True, env=env,
        ).stdout.strip()
        # One object of the range gone: the commits at both ends are still
        # there, so the range is still one the step accepts.
        # Git writes its objects read-only, which on Windows stops even
        # their deletion.
        objects = repo / ".git" / "objects"
        for pack in list((objects / "pack").glob("*.pack")):
            moved = tmp_path / pack.name
            pack.replace(moved)
            index = pack.with_suffix(".idx")
            index.chmod(0o644)
            index.unlink()
            subprocess.run(
                ["git", "unpack-objects", "-q"],
                cwd=repo, check=True, capture_output=True, env=env,
                input=moved.read_bytes(),
            )
        loose = objects / blob[:2] / blob[2:]
        loose.chmod(0o644)
        loose.unlink()

        result = self._scan(
            bash, tmp_path, repo,
            EVENT_NAME="push",
            PUSH_BEFORE=commits["base"][0],
            PUSH_AFTER=commits["tip"][0],
        )

        assert result.returncode != 0
        assert blob in result.stderr
        assert not (tmp_path / "seen" / "arguments").exists()

    @pytest.mark.parametrize(
        ("event", "passes"),
        [
            pytest.param({}, True, id="read-them-all"),
            pytest.param({"READ": "42"}, False, id="read-one-fewer"),
            pytest.param({"SILENT": "1"}, False, id="said-nothing"),
            pytest.param(
                {"COMPLAINT": "[git] fatal: unable to read 1234567"}, False,
                id="reported-an-error",
            ),
            pytest.param({"VERDICT": "1"}, False, id="found-something"),
        ],
    )
    def test_a_scan_passes_only_if_the_scanner_read_every_commit_and_found_nothing(
        self, bash, tmp_path, event, passes,
    ):
        """The scanner's word for how much it read is checked against git's.

        Forty-three commits, every one with a line to read, are pushed.
        """
        commits = _history(tmp_path / "repo")

        result = self._scan(
            bash, tmp_path, tmp_path / "repo",
            EVENT_NAME="push",
            PUSH_BEFORE=commits["base"][0],
            PUSH_AFTER=commits["tip"][0],
            **event,
        )

        assert (result.returncode == 0) is passes, result.stderr

    @pytest.mark.parametrize(("short", "passes"), [(0, True), (1, False)])
    def test_commits_with_no_line_to_read_are_not_held_against_the_scanner(
        self, bash, tmp_path, short, passes,
    ):
        """Git lists eight commits; the scanner reads four and says so."""
        ends = _some_with_nothing_to_read(tmp_path / "repo")

        result = self._scan(
            bash, tmp_path, tmp_path / "repo",
            EVENT_NAME="pull_request", PR_BASE=ends["base"], PR_HEAD=ends["tip"],
            READ=str(ends["read"] - short),
        )

        assert (ends["listed"], ends["read"]) == (8, 4)
        assert (result.returncode == 0) is passes, result.stderr

    def test_nothing_but_where_a_finding_is_reaches_the_public_log(
        self, bash, tmp_path,
    ):
        """The log of a public repository is public.

        --redact puts REDACTED in place of the secret a rule matched.
        --verbose prints each finding with up to twenty characters of the
        line on either side of the match, and a password written straight
        after a token is not what the rule matched, so it is printed as it
        stands. The scanner is run without it. (--no-color only keeps its
        log lines plain enough for the step to read.)
        """
        commits = _history(tmp_path / "repo")

        _, arguments = self._scanned(
            bash, tmp_path, tmp_path / "repo",
            EVENT_NAME="push",
            PUSH_BEFORE=commits["base"][0],
            PUSH_AFTER=commits["tip"][0],
        )

        assert [
            argument for argument in arguments
            if not argument.startswith((
                "--log-opts=", "--report-template=", "--gitleaks-ignore-path=",
            ))
        ] == [
            "git", "--redact", "--no-banner", "--no-color",
            "--ignore-gitleaks-allow",
            "--report-format=template", "--report-path=-",
            ".",
        ]
        # Which rule, and where: a failing scan has to say where to look,
        # and the report it prints names nothing else of a finding -- not
        # the secret, the line, the match, the commit message or author.
        template = (tmp_path / "seen" / "template").read_text()
        fields = set(re.findall(r"\{\{[^}]*?\.(\w+)", template))
        assert fields == {"RuleID", "Commit", "File", "StartLine"}
        assert template.count("{{") == template.count("}}") == 6
        assert "range ." in template and "{{ end }}" in template

    @pytest.mark.parametrize(
        "name", [".gitleaks.toml", ".gitleaksignore", ".gitleaks.yaml", ".gitleaks"],
    )
    def test_the_change_under_scan_cannot_bring_the_scanner_settings(
        self, bash, tmp_path, name,
    ):
        """What counts as a finding is the scanner's to say, not the change's.

        gitleaks reads its rules from .gitleaks.toml and the findings to
        pass over from .gitleaksignore, both at the top of the checkout it
        scans (cmd/root.go): a pull request could add either and clear
        itself. Neither has ever been part of this repository, so one
        there now is refused before the scan; and the scanner is told to
        disregard the gitleaks:allow comments a line can carry about
        itself (see the arguments held above).
        """
        steps = _jobs(self.NAME)["secret-scan"]
        (refusal,) = [
            index for index, step in enumerate(steps)
            if "-name '.gitleaks*'" in step.get(("run",), "")
        ]
        assert refusal < steps.index(self._step("gitleaks git"))
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        (checkout / "README.md").write_text("notes\n")

        clean = _run_step(bash, steps[refusal][("run",)], tmp_path, checkout, {})
        (checkout / name).write_text("# settings\n")
        brought = _run_step(bash, steps[refusal][("run",)], tmp_path, checkout, {})

        assert clean.returncode == 0, clean.stderr
        assert brought.returncode != 0
        assert name in brought.stderr

    def test_each_known_finding_is_one_line_of_one_commit_in_the_tests(self):
        """Nothing wider: no whole file, rule or commit is passed over.

        The commit id is in upper case because the release audit reads a
        long lower-case hex run in a tracked file as a leaked token.
        """
        _, listed, _ = self._known(self._step("gitleaks git")[("run",)])

        assert len(listed) == len(set(listed)) == 18
        for entry in listed:
            assert re.fullmatch(
                r"[0-9A-F]{40}:tests/test_\w+\.py:generic-api-key:[1-9]\d*", entry,
            ), entry

    @pytest.mark.parametrize(
        ("event", "excused"),
        [
            pytest.param({"PUSH_BEFORE": "0" * 40}, {"on-main"}, id="new-tag-or-branch"),
            pytest.param({}, set(), id="push-with-a-start"),
            pytest.param(
                {"EVENT_NAME": "pull_request"}, set(), id="pull-request",
            ),
        ],
    )
    def test_a_known_finding_is_passed_over_only_in_all_of_history_and_on_main(
        self, bash, tmp_path, event, excused,
    ):
        """A change must not be able to excuse what it brings.

        The list travels with the change, like the rest of the workflow.
        So it counts for nothing where the scan has a start, and where it
        has none an entry counts only for a commit main already has.
        """
        repo = tmp_path / "repo"
        commits = _history(repo)
        entries = {
            "on-main": f"{commits['base'][0].upper()}:tests/test_a.py:generic-api-key:3",
            "proposed": f"{commits['tip'][0].upper()}:tests/test_a.py:generic-api-key:3",
            "nowhere": f"{'A' * 40}:tests/test_a.py:generic-api-key:3",
        }
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/main", commits["base"][0]],
            cwd=repo, check=True, capture_output=True,
        )

        result = self._scan(
            bash, tmp_path, repo, listed=entries.values(), **{
                "EVENT_NAME": "push",
                "PUSH_BEFORE": commits["base"][0], "PUSH_AFTER": commits["tip"][0],
                "PR_BASE": commits["base"][0], "PR_HEAD": commits["tip"][0],
                **event,
            },
        )

        assert result.returncode == 0, result.stderr
        # Handed over as the scanner writes a finding: in lower case.
        assert (tmp_path / "seen" / "known").read_text().splitlines() == [
            f"{commits['base'][0]}:tests/test_a.py:generic-api-key:3"
            for name in entries if name in excused
        ]

    def test_with_no_main_to_ask_nothing_is_passed_over(self, bash, tmp_path):
        repo = tmp_path / "repo"
        commits = _history(repo)

        result = self._scan(
            bash, tmp_path, repo,
            listed=[f"{commits['base'][0].upper()}:tests/test_a.py:generic-api-key:3"],
            EVENT_NAME="push", PUSH_BEFORE="0" * 40, PUSH_AFTER=commits["tip"][0],
        )

        assert result.returncode == 0, result.stderr
        assert (tmp_path / "seen" / "known").read_text() == ""

    def test_every_commit_of_a_push_is_scanned(self, bash, tmp_path):
        commits = _history(tmp_path / "repo")

        scanned, _ = self._scanned(
            bash, tmp_path, tmp_path / "repo",
            EVENT_NAME="push",
            PUSH_BEFORE=commits["base"][0],
            PUSH_AFTER=commits["tip"][0],
        )

        assert scanned == {commits["base"][1], *commits["proposed"]}

    @pytest.mark.parametrize(
        "event",
        [
            # A new branch: the commit before it is the all-zero id.
            pytest.param(
                {"EVENT_NAME": "push", "PUSH_BEFORE": "0" * 40}, id="new-branch",
            ),
            # A forced push: the old tip is not in the clone any more.
            pytest.param(
                {"EVENT_NAME": "push", "PUSH_BEFORE": "1" * 40}, id="old-tip-gone",
            ),
            pytest.param({"EVENT_NAME": "push"}, id="no-start-named"),
            pytest.param({"EVENT_NAME": "pull_request"}, id="no-base-named"),
            pytest.param({"EVENT_NAME": "workflow_dispatch"}, id="no-range-at-all"),
        ],
    )
    def test_with_no_usable_start_everything_is_scanned(self, bash, tmp_path, event):
        """The fallback reads more than was asked for, never less."""
        commits = _history(tmp_path / "repo")
        ends = {"PUSH_AFTER": commits["tip"][0], "PR_HEAD": commits["tip"][0]}

        scanned, _ = self._scanned(
            bash, tmp_path, tmp_path / "repo", **{**ends, **event},
        )

        assert scanned == {
            *commits["base"], *commits["proposed"], *commits["later"],
        }

    def test_the_scanner_is_one_version_with_its_digest_written_down(self):
        install = self._step("sha256sum")
        script = install[("run",)]

        assert re.fullmatch(r"\d+\.\d+\.\d+", install[("env", "GITLEAKS_VERSION")])
        assert re.fullmatch(r"[0-9A-F]{64}", install[("env", "GITLEAKS_SHA256")])
        assert (
            "https://github.com/gitleaks/gitleaks/releases/download/"
            "v${GITLEAKS_VERSION}/${archive}"
        ) in script

    @pytest.mark.parametrize("tampered", [False, True], ids=["as-published", "altered"])
    def test_the_scanner_is_unpacked_only_if_its_digest_matches(
        self, bash, tmp_path, tampered,
    ):
        """An archive that is not the published one is never opened or run."""
        tools = subprocess.run(
            [bash, "-c", "command -v sha256sum && command -v tar"],
            capture_output=True,
        )
        if tools.returncode:
            pytest.skip("this bash has no sha256sum or no tar")

        def archive(body: bytes) -> bytes:
            packed = io.BytesIO()
            with tarfile.open(fileobj=packed, mode="w:gz") as tar:
                member = tarfile.TarInfo("gitleaks")
                member.size = len(body)
                member.mode = 0o755
                tar.addfile(member, io.BytesIO(body))
            return packed.getvalue()

        published = archive(b"#!/bin/sh\nexit 0\n")
        delivered = tmp_path / "delivered.tar.gz"
        delivered.write_bytes(
            archive(b"#!/bin/sh\necho altered\n") if tampered else published
        )
        runner = tmp_path / "runner"
        runner.mkdir()
        path_file = tmp_path / "github-path"

        result = _run_step(
            bash, self._step("sha256sum")[("run",)], tmp_path, tmp_path,
            {
                "RUNNER_TEMP": runner.as_posix(),
                "GITHUB_PATH": path_file.as_posix(),
                "GITLEAKS_VERSION": "0.0.0",
                "GITLEAKS_SHA256": hashlib.sha256(published).hexdigest().upper(),
                "DELIVERED": delivered.as_posix(),
            },
            curl=(
                'while [ "$#" -gt 0 ]; do\n'
                '  if [ "$1" = "--output" ]; then cp "$DELIVERED" "$2"; fi\n'
                "  shift\n"
                "done\n"
            ),
        )

        unpacked = runner / "gitleaks-bin" / "gitleaks"
        if tampered:
            assert result.returncode != 0
            assert not unpacked.exists()
            assert not path_file.exists()
        else:
            assert result.returncode == 0, result.stderr
            assert unpacked.is_file()
            assert path_file.read_text().strip().endswith("gitleaks-bin")


class TestThePackageSmoke:
    @pytest.mark.parametrize("artifact", ["dist/*.whl", "dist/*.tar.gz"])
    def test_the_artifact_is_tried_as_it_is_and_then_with_every_extra(
        self, artifact,
    ):
        """Plain first, the way most people install it, then with extras.

        The command line has to start with nothing optional installed, so
        it is run before any extra is. The MCP server is run after every
        extra a user can ask for is added: without [mcp] the server module
        is never imported at all, and a smoke test that passes has said
        nothing about it. The script that runs it refuses a module that
        did not come from the environment's own site-packages; PYTHONPATH
        is cleared so that it has no reason to.
        """
        (script,) = [
            step[("run",)]
            for step in _jobs("ci.yml")["package-smoke"]
            if artifact in step.get(("run",), "")
        ]
        lines = script.splitlines()
        installs = [line for line in lines if "pip install" in line]
        extras = set(re.findall(r"^([\w-]+) = ", _optional_dependencies(), re.M))
        shipped = ",".join(sorted(extras - {"dev"}))
        environment = installs[0].split("/python ")[0]

        assert lines[:2] == ["unset PYTHONPATH", f"python -m venv {environment.split('/')[0]}"]
        assert {"mcp", "yaml", "dev"} <= extras
        assert [line.removeprefix(f"{environment}/python -m pip install ") for line in installs] == [
            f'--constraint "$RUNNER_TEMP/constraints.txt" "$(ls {artifact})"',
            f'--constraint "$RUNNER_TEMP/constraints.txt" "$(ls {artifact})[{shipped}]"',
        ]
        plain, everything = (lines.index(line) for line in installs)
        assert plain == 2
        assert lines[plain + 1:everything] == [
            f"{environment}/worsaga --help",
            f"{environment}/python -m worsaga.cli --help",
            f"{environment}/worsaga config --json",
        ]
        assert lines[everything + 1:] == [
            f'{environment}/python -c "import yaml"',
            f"WORSAGA_DEMO=1 {environment}/python scripts/mcp_smoke.py",
        ]

    def _declared_check(self) -> str:
        """The Python the metadata check runs, indented as the file has it."""
        lines = _read("ci.yml").splitlines()
        start = lines.index("""            python - "$site" <<'EOF'""") + 1
        end = next(
            number for number in range(start, len(lines))
            if lines[number].strip() == "EOF"
        )
        return textwrap.dedent("\n".join(lines[start:end])) + "\n"

    def test_each_installed_package_is_held_to_what_pyproject_declares(self):
        """After both smokes, for both environments, and on its own word."""
        steps = _jobs("ci.yml")["package-smoke"]
        smokes = [
            index for index, step in enumerate(steps)
            if "scripts/mcp_smoke.py" in step.get(("run",), "")
        ]
        (check,) = [
            index for index, step in enumerate(steps)
            if "<<'EOF'" in step.get(("run",), "") and "site" in step[("run",)]
        ]
        script = _script(steps[check])

        assert len(smokes) == 2 and max(smokes) < check
        assert script[0] == "for environment in test-wheel test-sdist; do"
        assert {
            _script(steps[index])[1] for index in smokes
        } == {"python -m venv test-wheel", "python -m venv test-sdist"}
        assert "Provides-Extra" in self._declared_check()

    @pytest.mark.parametrize(
        "defective",
        [
            pytest.param(None, id="neither"),
            pytest.param("test-wheel", id="the-wheel"),
            pytest.param("test-sdist", id="the-sdist"),
        ],
    )
    def test_each_environment_is_asked_about_its_own_package(
        self, bash, tmp_path, defective,
    ):
        """The whole step is run, loop and all, on two environments.

        Each environment's python names its own site-packages, which holds
        its own metadata, and one of them may declare something else. A
        loop that asked the same environment twice would pass whichever
        one it left out.
        """
        lines = _read("ci.yml").splitlines()
        (number,) = [
            number for path, number, scalar, _ in _scalars(_read("ci.yml"))
            if path == ("jobs", "package-smoke", "steps", "run")
            and "<<'EOF'" in scalar
        ]
        indent = len(lines[number - 1]) - len(lines[number - 1].lstrip(" "))
        body = []
        for raw in lines[number:]:
            if raw.strip() and len(raw) - len(raw.lstrip(" ")) <= indent:
                break
            body.append(raw)
        # The block as YAML reads it, and the matrix value as GitHub puts
        # it in for a Linux runner.
        script = textwrap.dedent("\n".join(body)).strip("\n")
        assert script.count("${{ matrix.venv-bin }}") == 1
        script = script.replace("${{ matrix.venv-bin }}", "bin")

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        shutil.copy(PYPROJECT, workspace / "pyproject.toml")
        sites = {}
        for environment in ("test-wheel", "test-sdist"):
            sites[environment] = tmp_path / f"{environment}-site"
            self._metadata(
                sites[environment],
                "mcp-bound-lost" if environment == defective else None,
            )
            python = workspace / environment / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_text(
                f"#!/bin/sh\nprintf '%s' '{sites[environment].as_posix()}'\n",
                encoding="utf-8", newline="\n",
            )
            python.chmod(0o755)

        result = _run_step(
            bash, script, tmp_path, workspace, {},
            python=f'exec "{Path(sys.executable).as_posix()}" "$@"\n',
        )

        if defective is None:
            assert result.returncode == 0, result.stderr
            for site in sites.values():
                assert f"in {site.as_posix()} declares what" in result.stdout
        else:
            assert result.returncode != 0
            assert f"in {sites[defective].as_posix()} does not declare" in result.stderr

    @pytest.mark.parametrize(
        ("change", "passes"),
        [
            pytest.param(None, True, id="as-declared"),
            pytest.param("written-otherwise", True, id="the-same-written-otherwise"),
            pytest.param("pythons-with-trailing-zeros", True, id="the-same-pythons-to-more-places"),
            pytest.param("mcp-bound-lost", False, id="mcp-bound-lost"),
            pytest.param("mcp-extra-lost", False, id="mcp-extra-lost"),
            pytest.param("yaml-under-mcp", False, id="yaml-under-another-extra"),
            pytest.param("one-more", False, id="a-requirement-never-declared"),
            pytest.param("secure-not-provided", False, id="an-extra-not-provided"),
            pytest.param("mcp-from-3.12", False, id="mcp-only-from-python-3.12"),
            pytest.param("mcp-on-this-platform", False, id="mcp-only-on-this-platform"),
            pytest.param("python-3.12-and-later", False, id="the-package-only-on-3.12-and-later"),
            pytest.param("any-python", False, id="the-package-on-any-python"),
        ],
    )
    def test_an_artifact_that_declares_something_else_is_caught(
        self, tmp_path, change, passes,
    ):
        """The comparison is run, against installed metadata made to differ.

        Each one of these installs the right versions under the lock's
        constraints and passes every smoke above. A condition added to a
        requirement is caught whether or not it holds where the comparison
        runs: the one limited to this platform holds on every machine that
        runs this test, and users anywhere else would get no mcp with
        [mcp]. So is a change to the Pythons the package accepts, which
        the smoke's own 3.12 satisfies either way.
        """
        self._metadata(tmp_path / "site", change)

        result = subprocess.run(
            [sys.executable, "-", str(tmp_path / "site")],
            input=self._declared_check(), capture_output=True, text=True,
            cwd=PYPROJECT.parent,
        )

        assert (result.returncode == 0) is passes, result.stderr
        if not passes:
            assert "does not declare what pyproject.toml does" in result.stderr

    @staticmethod
    def _metadata(site: Path, change: str | None = None) -> None:
        """Write the metadata an install of the project leaves in *site*.

        Written the way the build writes it -- bounds reordered, each
        optional requirement marked with the extra it comes with -- and
        then, if *change* says so, made to differ from pyproject.toml.
        """
        tomllib = pytest.importorskip("tomllib")
        requirements = pytest.importorskip("packaging.requirements")
        specifiers = pytest.importorskip("packaging.specifiers")
        project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
        provided = list(project["optional-dependencies"])
        # A condition added to mcp's own, which the build would write after
        # the extra's.
        limited = {
            "mcp-from-3.12": 'python_version >= "3.12"',
            "mcp-on-this-platform": f'sys_platform == "{sys.platform}"',
        }
        requires = [str(requirements.Requirement(text)) for text in project["dependencies"]]
        for extra, texts in project["optional-dependencies"].items():
            for text in texts:
                requirement = requirements.Requirement(text)
                if change == "mcp-bound-lost" and requirement.name == "mcp":
                    requirement.specifier = specifiers.SpecifierSet(
                        ",".join(
                            str(spec) for spec in requirement.specifier
                            if spec.operator == ">="
                        )
                    )
                if change == "mcp-extra-lost" and requirement.name == "mcp":
                    requires.append(str(requirement))
                    continue
                if change == "yaml-under-mcp" and extra == "yaml":
                    extra = "mcp"
                condition = f'extra == "{extra}"'
                if change in limited and requirement.name == "mcp":
                    condition += f" and {limited[change]}"
                if change == "written-otherwise":
                    # Another spelling of the same name, bounds spaced out
                    # and in another order, the condition single-quoted.
                    specs = sorted((str(spec) for spec in requirement.specifier), reverse=True)
                    requires.append(
                        f"{requirement.name.upper()} {' , '.join(specs)} ; extra == '{extra}'"
                    )
                    continue
                requires.append(f"{requirement}; {condition}")
        if change == "one-more":
            requires.append("requests>=2")
        if change == "secure-not-provided":
            provided.remove("secure")
        pythons = [f"Requires-Python: {project['requires-python']}"]
        if change == "written-otherwise":
            # Spaced out, as a hand-written range might be.
            pythons = [f"Requires-Python: {project['requires-python'].replace('>=', '>= ')}"]
        elif change == "pythons-with-trailing-zeros":
            # Each bound to one more place, as a build backend may write
            # it: >=3.10 as >=3.10.0, the same Pythons in other words.
            longer = ",".join(
                f"{spec.operator}{spec.version}.0"
                for spec in specifiers.SpecifierSet(project["requires-python"])
            )
            assert longer != str(specifiers.SpecifierSet(project["requires-python"]))
            pythons = [f"Requires-Python: {longer}"]
        elif change == "python-3.12-and-later":
            pythons = ["Requires-Python: >=3.12"]
        elif change == "any-python":
            pythons = []
        info = site / f"{project['name']}-{project['version']}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(
            "\n".join([
                "Metadata-Version: 2.4",
                f"Name: {project['name']}",
                f"Version: {project['version']}",
                *pythons,
                *(f"Provides-Extra: {extra}" for extra in provided),
                *(f"Requires-Dist: {text}" for text in requires),
            ]) + "\n",
            encoding="utf-8",
        )

    def test_the_constraints_are_the_whole_lock_and_nothing_else(self):
        """Every package the lock holds, mcp and the other extras included.

        A constraint on a package the file leaves out is no constraint, and
        that package is resolved afresh; so the export is held whole, and
        an option that narrows it -- --no-extra mcp, --only-group,
        --no-emit-package -- is a different command.
        """
        (export,) = [
            line for line in _commands("ci.yml", "package-smoke") if "uv export" in line
        ]

        assert shlex.split(export) == [
            "uv", "export", "--locked", "--all-extras", "--no-emit-project",
            "--no-hashes", "--output-file", "$RUNNER_TEMP/constraints.txt",
        ]


class TestTheDependencyAudit:
    NAME = "dependency-audit.yml"

    def test_it_runs_every_week_by_hand_and_when_the_dependencies_change(self):
        """Not on every change: an old pin's new advisory is not about it."""
        text = _read(self.NAME)
        scalars = [(path, scalar) for path, _, scalar, _ in _scalars(text)]
        (cron,) = [scalar for path, scalar in scalars if path[-1:] == ("cron",)]
        minute, hour, day, month, weekday = cron.split()

        assert _triggers(text) == {
            "schedule", "workflow_dispatch", "push", "pull_request",
        }
        assert (day, month) == ("*", "*") and weekday.isdigit()
        assert minute.isdigit() and hour.isdigit()
        for event in ("push", "pull_request"):
            assert {
                scalar for path, scalar in scalars if path == ("on", event, "paths")
            } == {"pyproject.toml", "uv.lock", ".github/workflows/" + self.NAME}

    @pytest.mark.parametrize("job", ["locked", "latest"])
    def test_the_whole_lock_is_audited_and_a_finding_fails_the_job(self, job):
        """Every extra and group is audited unless a flag says otherwise."""
        commands = _commands(self.NAME, job)
        (audit,) = [line for line in commands if "uv audit" in line]

        assert audit.split()[:3] == ["uv", "audit", "--locked"]
        for narrowing in (
            "--no-extra", "--no-dev", "--no-group", "--no-default-groups",
            "--only-", "--python-platform", "--script",
        ):
            assert narrowing not in audit
        # The one exception that ends by itself, and no other.
        assert not re.search(r"--ignore(?!-until-fixed)", audit)
        assert "||" not in audit
        assert not any(
            "continue-on-error" in path
            for path, _ in _around_the_steps(self.NAME, job)
        )
        assert not any(
            ("continue-on-error",) in step for step in _jobs(self.NAME)[job]
        )

    def test_the_newest_versions_are_resolved_before_they_are_audited(self):
        commands = _commands(self.NAME, "latest")
        (audit,) = [line for line in commands if "uv audit" in line]

        assert commands.index("uv lock --upgrade") < commands.index(audit)
        assert "uv lock --upgrade" not in _commands(self.NAME, "locked")

    def test_the_lock_is_only_ever_rewritten_to_audit_what_is_newest(self):
        rewrites = {
            (name, job, line)
            for name in _ALL
            for job in _jobs(name)
            for line in _commands(name, job)
            if re.search(r"\buv (lock|add|remove)\b", line)
        }

        assert rewrites == {("dependency-audit.yml", "latest", "uv lock --upgrade")}


class TestCodeScanning:
    def test_the_python_source_and_the_workflows_are_both_analysed(self):
        around = dict(_around_the_steps("codeql.yml", "analyze"))
        steps = _jobs("codeql.yml")["analyze"]
        init, analyze = (
            [
                step for step in steps
                if f"codeql-action/{part}@" in step.get(("uses",), "")
            ]
            for part in ("init", "analyze")
        )

        assert around[("strategy", "matrix", "language")] == "[actions, python]"
        assert len(init) == len(analyze) == 1
        assert init[0][("with", "languages")] == "${{ matrix.language }}"
        assert steps.index(init[0]) < steps.index(analyze[0])
        # The two halves of one analysis have to be the same release.
        assert (
            init[0][("uses",)].split("@")[1] == analyze[0][("uses",)].split("@")[1]
        )

    def test_it_runs_on_pushes_pull_requests_and_a_schedule(self):
        assert _triggers(_read("codeql.yml")) == {"push", "pull_request", "schedule"}


class TestDependencyReview:
    def test_every_pull_request_is_reviewed_and_nothing_is_only_a_warning(self):
        text = _read("dependency-review.yml")
        (review,) = [
            step
            for step in _jobs("dependency-review.yml")["dependency-review"]
            if "actions/dependency-review-action@" in step.get(("uses",), "")
        ]
        scopes = {
            scope.strip() for scope in review[("with", "fail-on-scopes")].split(",")
        }

        assert _triggers(text) == {"pull_request"}
        assert review[("with", "fail-on-severity")] == "low"
        assert scopes == {"runtime", "development", "unknown"}
        assert review.get(("with", "warn-only"), "false") == "false"
        assert review.get(("with", "vulnerability-check"), "true") == "true"
        # Commenting needs write access, which this workflow does not have.
        assert review.get(("with", "comment-summary-in-pr"), "never") == "never"


class TestDependabot:
    def _updates(self) -> dict[str, list[tuple[tuple[str, ...], str]]]:
        """Each entry under ``updates``, by the ecosystem it is for."""
        entries: dict[str, list[tuple[tuple[str, ...], str]]] = {}
        current = None
        for path, _, scalar, _ in _scalars(DEPENDABOT.read_text(encoding="utf-8")):
            if path == ("updates", "package-ecosystem"):
                current = entries.setdefault(scalar, [])
            elif path[:1] == ("updates",):
                current.append((path[1:], scalar))
        return entries

    def test_the_file_is_one_this_reader_can_follow(self):
        """It is not a workflow, but it is YAML, and misread just as easily."""
        text = DEPENDABOT.read_text(encoding="utf-8")

        assert lint(text) == []
        assert [
            scalar for path, _, scalar, _ in _scalars(text) if path == ("version",)
        ] == ["2"]

    def test_the_lock_and_the_actions_are_updated_every_week(self):
        updates = self._updates()

        assert set(updates) == {"uv", "github-actions"}
        for entry in updates.values():
            assert (("directory",), "/") in entry
            assert (("schedule", "interval"), "weekly") in entry

    def test_the_declared_ranges_are_left_to_a_person(self):
        """A next major mcp is outside the range on purpose; only the lock is
        updated."""
        assert (("versioning-strategy",), "lockfile-only") in self._updates()["uv"]

    def test_every_package_in_the_lock_is_kept_current(self):
        """Not only the ones pyproject.toml names.

        Left to its default, Dependabot proposes updates to direct
        dependencies alone; uv is one of the ecosystems where it can be
        asked for the rest.
        """
        allowed = [
            (path, scalar) for path, scalar in self._updates()["uv"]
            if path[:1] == ("allow",)
        ]

        assert allowed == [(("allow", "dependency-type"), "all")]

    def _groups(self, ecosystem: str) -> dict[str, dict[str, list[str]]]:
        """Each group of *ecosystem*, in the order written, with its rules."""
        groups: dict[str, dict[str, list[str]]] = {}
        for path, scalar in self._updates()[ecosystem]:
            if path[:1] == ("groups",):
                groups.setdefault(path[1], {}).setdefault(path[2], []).append(scalar)
        return groups

    @pytest.mark.parametrize(
        ("ecosystem", "expected"),
        [
            pytest.param(
                "uv",
                {
                    "ruff": {"patterns": ["ruff"]},
                    "python": {
                        "patterns": ["*"], "exclude-patterns": ["ruff"],
                        "update-types": ["minor", "patch"],
                    },
                    "python-major": {
                        "patterns": ["*"], "exclude-patterns": ["ruff"],
                        "update-types": ["major"],
                    },
                },
                id="uv",
            ),
            pytest.param(
                "github-actions",
                {
                    "actions": {"patterns": ["*"], "update-types": ["minor", "patch"]},
                    "actions-major": {"patterns": ["*"], "update-types": ["major"]},
                },
                id="github-actions",
            ),
        ],
    )
    def test_each_update_lands_in_the_one_group_meant_for_it(
        self, ecosystem, expected,
    ):
        """Grouped, a week's updates are a few pull requests, not one each.

        The groups are held exactly, and then asked where updates go. A
        group without update-types takes every kind; a dependency matched
        by two groups would be offered in both, or only in whichever
        comes first, so no update may match two.
        """
        groups = self._groups(ecosystem)
        assert groups == expected
        assert list(groups) == list(expected)

        def matches(group: dict[str, list[str]], name: str, kind: str) -> bool:
            return (
                any(fnmatch.fnmatchcase(name, p) for p in group["patterns"])
                and not any(
                    fnmatch.fnmatchcase(name, p)
                    for p in group.get("exclude-patterns", [])
                )
                and kind in group.get("update-types", ["major", "minor", "patch"])
            )

        for name in ("ruff", "mcp", "pymupdf", "actions/checkout"):
            for kind in ("major", "minor", "patch"):
                landed = [group for group in groups if matches(groups[group], name, kind)]
                assert len(landed) == 1, (name, kind, landed)
                if ecosystem == "uv":
                    routine = "python" if kind != "major" else "python-major"
                    assert landed == ["ruff" if name == "ruff" else routine]

    @pytest.mark.parametrize("ecosystem", ["uv", "github-actions"])
    def test_a_release_is_given_a_week_to_be_withdrawn(self, ecosystem):
        """Seven days for every kind of update, and nothing shorter."""
        cooldown = [
            (path, scalar)
            for path, scalar in self._updates()[ecosystem]
            if path[:1] == ("cooldown",)
        ]

        assert cooldown == [(("cooldown", "default-days"), "7")]
