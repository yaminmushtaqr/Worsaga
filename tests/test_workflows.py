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
scalar whose text is not what the file shows, an expression that does not
close where it can be seen to. A workflow that grows such a construct has
to be written plainly, or bring its rule with it.
"""

from __future__ import annotations

import re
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

_KEY = re.compile(r"""(?P<key>[A-Za-z0-9_.-]+|"[^"]*"|'[^']*'):(?=\s|$)""")
_BLOCK = re.compile(r"[|>][0-9+-]*\s*(#.*)?$")
_STRING = re.compile(r"'(?:[^']|'')*'")
_NAME = re.compile(r"(?<![\w.-])([A-Za-z_][\w-]*)(\s*\()?")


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


def _as_written(value: str) -> tuple[str, str]:
    """Return a one-line scalar as GitHub reads it, or why that is not known.

    The second item is empty when the first can be trusted. Otherwise it
    names a construct whose meaning is somewhere this reader does not
    look: an alias stands for text written elsewhere, a flow mapping has
    keys of its own, and an escape in a double-quoted scalar can spell an
    expression that is nowhere to be seen in the file.
    """
    if value.startswith(("&", "*", "!", "<<:")):
        return value, "an anchor, an alias or a tag"
    if value.startswith(("[", "{")):
        if "{" in value or _left_open(value):
            return value, (
                "a flow collection that holds a mapping or an expression, "
                "or runs past its line"
            )
        return value, ""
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
    stack: list[tuple[int, str]] = []
    block: tuple[int, tuple[str, ...], int, list[str]] | None = None
    for number, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        indent = len(raw) - len(raw.lstrip(" "))
        if block is not None:
            if not stripped or indent > block[0]:
                block[3].append(stripped)
                continue
            yield block[1], block[2], "\n".join(block[3]), ""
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
        stack.append((indent, match.group("key").strip("\"'")))
        path = tuple(key for _, key in stack)
        value = stripped[match.end():].strip()
        if _BLOCK.match(value):
            block = (indent, path, number, [])
        elif value:
            yield (path, number, *_as_written(_without_comment(value)))
    if block is not None:
        yield block[1], block[2], "\n".join(block[3]), ""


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


class TestThePublishingWorkflow:
    def test_the_audited_digests_are_stored_before_the_project_runs(self):
        """The manifest says which bytes were cleared; it has to stay true.

        The build job goes on to install the project and run its tests,
        and all of that runs as the user who owns the manifest. So the
        manifest is stored as an artifact in the step straight after the
        audit, where nothing from the tree has run yet, and the job that
        publishes checks the distributions against that stored copy.
        """
        text = (WORKFLOWS / "publish.yml").read_text(encoding="utf-8")
        steps = {
            job: [
                (path[3:], line, scalar)
                for path, line, scalar, _ in _scalars(text)
                if path[:3] == ("jobs", job, "steps")
            ]
            for job in ("build", "publish")
        }
        audited = next(
            line for path, line, scalar in steps["build"]
            if path == ("run",) and "audit_public_release.sh" in scalar
        )
        stored = next(
            line for path, line, scalar in steps["build"]
            if path == ("with", "name") and scalar == "release-digests"
        )

        assert audited < stored
        between = [
            (path, scalar) for path, line, scalar in steps["build"]
            if audited < line < stored and path in (("run",), ("uses",))
        ]
        assert len(between) == 1
        assert between[0][0] == ("uses",) and "upload-artifact" in between[0][1]
        assert ("with", "name") in {
            path for path, _, scalar in steps["publish"] if scalar == "release-digests"
        }
        assert any(
            path == ("run",) and 'sha256sum -c "$digests"' in scalar
            for path, _, scalar in steps["publish"]
        )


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
        ],
    )
    def test_it_is_reported_and_not_passed_over(self, body, expected):
        problems = lint(_workflow(body))

        assert len(problems) == 1, problems
        assert expected in problems[0]
        assert problems[0].endswith("which this check cannot read")
