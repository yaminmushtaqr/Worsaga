"""The workflow files may use an expression context only where it exists.

GitHub checks a workflow file before it starts any job, and one of the
things it checks is where each ``${{ }}`` context is read. ``runner`` is the
trap: it describes the machine a job landed on, so it exists inside a step
and nowhere above one. A job-level ``env`` that reads ``runner.temp`` looks
entirely reasonable and makes the whole file invalid -- no job runs, and
for the publishing workflow that means no release can be made at all. The
only way to find out used to be to push a tag and watch nothing happen.

So the placement rules are checked here, from GitHub's own table of which
contexts each workflow key may read:

https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#context-availability

The project does not depend on a YAML parser and this does not add one.
The workflows are plain block-style YAML, and what is needed from them is
only which key each piece of text sits under, which indentation gives. A
key this file has no rule for is reported rather than waved through, so a
workflow that grows a new construct has to bring its rule with it.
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
    ("steps",): _STEP,
    ("steps", "if"): _STEP - {"secrets"},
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
_EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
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


def _scalars(text: str):
    """Yield ``(path, line, text)`` for each scalar in a workflow file.

    *path* is the keys the scalar sits under, outermost first. A block
    scalar is yielded whole, comments and all, because GitHub evaluates an
    expression wherever it appears in a script -- a shell comment included.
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
            yield block[1], block[2], "\n".join(block[3])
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
            yield tuple(key for _, key in stack), number, _without_comment(stripped)
            continue
        stack.append((indent, match.group("key").strip("\"'")))
        path = tuple(key for _, key in stack)
        value = stripped[match.end():].strip()
        if _BLOCK.match(value):
            block = (indent, path, number, [])
        elif value:
            yield path, number, _without_comment(value)
    if block is not None:
        yield block[1], block[2], "\n".join(block[3])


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


def _expressions(path: tuple[str, ...], text: str) -> list[str]:
    """Return the expressions in one scalar.

    An ``if`` is an expression whether or not it is wrapped in ``${{ }}``,
    which is how the workflows here write theirs.
    """
    found = [match.group(1) for match in _EXPRESSION.finditer(text)]
    if path[-1:] == ("if",) and not found:
        found.append(text)
    return found


def lint(text: str) -> list[str]:
    """Return one line per expression that reads what its key cannot."""
    problems = []
    for path, number, scalar in _scalars(text):
        for expression in _expressions(path, scalar):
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
                    elif name in _STATUS_FUNCTIONS and path[-1:] != ("if",):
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
            for path, _, scalar in _scalars(workflow.read_text(encoding="utf-8"))
            for expression in _expressions(path, scalar)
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
                for path, line, scalar in _scalars(text)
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
            "          key: ${{ hashFiles('**/uv.lock') }}-${{ matrix['os'] }}\n",
            "env:\n  NAME: digests.txt\n  OWNER: ${{ github.repository_owner }}\n",
        )

        assert lint(text) == []
