#!/usr/bin/env python3
"""Demo-profile smoke test for an *installed* Worsaga wheel.

Run it with the interpreter of a clean virtual environment that has the
built wheel installed with its ``mcp`` extra::

    python -m venv smoke-env
    smoke-env/bin/python -m pip install "dist/worsaga-0.0.0-py3-none-any.whl[mcp]"
    smoke-env/bin/python scripts/mcp_smoke.py

The test suite imports the source tree, so it cannot answer the four
questions this asks of the artifact that is about to be published:

1. Does the installed wheel import the MCP server at all, and is the
   module that answered actually the installed one? The ``mcp``
   dependency is the one that can be right in the repository and wrong in
   the wheel — each major version of mcp has renamed what this server
   imports, so a mistaken range fails at start-up, in the client's hands,
   with nothing in the packaged tests reaching it first. The imported
   module's own file is then checked to be inside this environment's
   site-packages: an inherited ``PYTHONPATH`` pointing at a checkout
   would otherwise satisfy every question below out of the source tree,
   and the wheel would go out untested with this script reporting success.
2. Does it advertise exactly the default capability profile? The expected
   list is derived from the installed package's own capability table
   rather than written down here, so adding a tool does not break this
   check while a gated tool appearing in the default profile does. That
   derivation is only meaningful if the package gates anything at all, so
   an empty capability table is itself a failure rather than a profile
   that trivially matches.
3. Does the server a host starts actually serve? The ``worsaga-mcp``
   command this environment installed is started the way a host starts
   it, as a process of its own spoken to over its standard input and
   output, and it has to answer ``initialize`` as this version of
   Worsaga, list exactly the default profile, and answer one tool call
   with the same demo data the imported module gives. Importing the module
   exercises none of what a host meets first: the entry point, ``main()``,
   the transport, and whether anything but protocol reaches stdout.
4. Is what the ``worsaga`` command prints for ``--json`` JSON and nothing
   else, for commands that open a PDF? The library that reads one prints
   to stdout as well, and which version of it is installed is decided on
   the day of the installation: a newer one than the tests had once put a
   line in front of every such answer.

Demo mode answers from the built-in fake dataset, so none of this needs
credentials or the network. It is forced on rather than defaulted, and
every place Worsaga keeps anything — cache, search index, sync state,
downloads, credentials file — is pointed into a temporary folder that is
removed at the end, in this process and in the server it starts. Run by
hand on a machine that has a real Worsaga set up, the check cannot read or
write that setup's stores.

Failures are loud and the exit status is non-zero. This script is a
release check; it is not part of the package.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import sysconfig
import tempfile
import traceback
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any, NoReturn

#: Each variable that moves one of Worsaga's stores, and the name that
#: store is given inside the temporary folder.
STORES = {
    "WORSAGA_CACHE_PATH": "cache.db",
    "WORSAGA_INDEX_PATH": "search.db",
    "WORSAGA_STATE_DIR": "state",
    "WORSAGA_DOWNLOADS_DIR": "downloads",
    "WORSAGA_CREDS_PATH": "credentials.json",
}

#: Seconds the started server has to answer everything asked of it. A
#: cold runner spends a few of them importing; a server that has not
#: answered by then is not going to, and a check that waited for it would
#: hold the job until the platform's own limit, hours later.
SERVE_TIMEOUT = 120.0

#: The tool asked over the wire: in the default profile, answered from
#: the demo dataset, and with an answer the imported module can give too.
TOOL = "list_courses"


def fail(message: str) -> NoReturn:
    print(f"MCP smoke FAILED: {message}", file=sys.stderr)
    raise SystemExit(1)


def server_environment(root: Path) -> dict[str, str]:
    """Demo mode, and every store inside *root*."""
    return {
        "WORSAGA_DEMO": "1",
        **{name: str(root / leaf) for name, leaf in STORES.items()},
    }


def isolate(root: Path, environ: MutableMapping[str, str] = os.environ) -> None:
    """Put this process in demo mode, with its stores inside *root*.

    Done before the server is imported. Every value is replaced, not
    defaulted: an inherited ``WORSAGA_DEMO=0`` would have the imported
    module sign in with the real credentials, and an inherited store
    location is somebody's real store. The capability setting is dropped
    because the profile is resolved at import time, so an inherited value
    would quietly widen or narrow the profile under test.
    """
    environ.update(server_environment(root))
    environ.pop("WORSAGA_MCP_CAPABILITIES", None)


def installed_server(name: str = "worsaga-mcp") -> Path:
    """The command *name* the installer wrote into this environment.

    Looked for in this environment's own scripts directory and nowhere
    else. On PATH, or in the working directory where Windows also looks,
    it could belong to another installation, a user-wide one say, and that
    installation would be the one answering.
    """
    scripts = Path(sysconfig.get_path("scripts"))
    launcher = scripts / (f"{name}.exe" if os.name == "nt" else name)
    if not launcher.is_file():
        fail(
            f"{launcher.name} is not in this environment's scripts "
            f"directory ({scripts}); the package's entry point for the "
            f"{'MCP server' if name == 'worsaga-mcp' else 'command line'} "
            "was not installed"
        )
    return launcher


def has_a_page_of_text(answer: Any) -> bool:
    """Whether *answer* to ``extract`` holds what the demo's slides say.

    A page with nothing on it, and a warning that says why, is what a
    PDF gives where it cannot be read.
    """
    pages = answer.get("pages") if isinstance(answer, dict) else None
    return isinstance(pages, list) and "elastic" in " ".join(
        str(page.get("text", "")) for page in pages if isinstance(page, dict)
    )


def has_notes_from_a_file(answer: Any) -> bool:
    """Whether *answer* to ``summary`` is made from what was in the files.

    With none read it still has notes in it: advice for any week.
    """
    notes = answer.get("bullets") if isinstance(answer, dict) else None
    return (
        isinstance(notes, list) and answer.get("method") == "extractive"
        and bool(answer.get("file_count"))
        # From the slides: what the course page says of the week is no file.
        and "percentage change in quantity" in " ".join(
            note for note in notes if isinstance(note, str)
        )
    )


def check_json_answers(
    command: list[str], root: Path, *, timeout: float = SERVE_TIMEOUT,
) -> None:
    """Run *command* for answers read out of PDFs, and parse them.

    As a program of its own, with its stdout a pipe: that is how a script
    or an agent meets it, and in one process with other code what a
    library prints on import is printed long before.
    """
    environment = {
        name: value for name, value in os.environ.items() if name != "PYTHONPATH"
    }
    for asked, has_read in (
        (["extract", "ECON101", "--week", "3", "--index", "0"], has_a_page_of_text),
        (["summary", "ECON101", "--week", "3"], has_notes_from_a_file),
    ):
        done = subprocess.run(
            [*command, "--demo", "--json", *asked],
            env={**environment, **server_environment(root)}, cwd=str(root),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
            check=False,
        )
        try:
            answer = json.loads(done.stdout.decode("utf-8"))
        except ValueError:
            fail(
                f"'{' '.join(asked)}' with --json did not print JSON "
                f"(exit {done.returncode}): {done.stdout[:200]!r}"
            )
        if done.returncode or not has_read(answer):
            fail(f"'{' '.join(asked)}' read nothing (exit {done.returncode})")
    print("command line: --json answers read out of PDFs are JSON")


def field(answer: Any, name: str) -> Any:
    """Return what the protocol calls *name*, however this SDK spells it.

    ``serverInfo`` is an attribute of that name in the SDK's 1.x line, and
    ``server_info`` in 2.x.
    """
    spelt = re.sub(r"[A-Z]", lambda capital: f"_{capital.group().lower()}", name)
    return getattr(answer, spelt if hasattr(answer, spelt) else name)


def check_over_stdio(
    command: list[str],
    root: Path,
    *,
    version: str,
    tools: list[str],
    courses: list[dict[str, Any]],
    timeout: float = SERVE_TIMEOUT,
    errlog: Any = None,
) -> None:
    """Start *command* as a host does and check what it answers.

    The server has to complete ``initialize`` naming itself as Worsaga
    *version*, list exactly *tools*, and answer :data:`TOOL` with
    *courses*, all within *timeout* seconds. Its own stderr goes to
    *errlog*, this process's stderr unless given.

    A line on its stdout that is not protocol fails the check as well.
    One is enough to break a host's session, and the SDK's client would
    only log it and carry on, so it is collected here and counted.

    The server is given only the environment built from *root*, on top of
    the few variables the SDK hands every server it starts. So no
    ``PYTHONPATH`` reaches it that could put a checkout in the installed
    package's place, and no capability setting that could change the
    profile under test; and it starts in *root*, so nothing it writes
    relative to where it was started lands anywhere else.
    """
    import anyio
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    parameters = StdioServerParameters(
        command=command[0],
        args=command[1:],
        env=server_environment(root),
        cwd=str(root),
    )
    stray: list[Exception] = []
    problems: list[str] = []
    seen: dict[str, Any] = {}

    async def collect(message: Any) -> None:
        if isinstance(message, Exception):
            stray.append(message)

    async def exchange() -> None:
        async with stdio_client(parameters, errlog=errlog or sys.stderr) as (
            read, write,
        ):
            async with ClientSession(read, write, message_handler=collect) as session:
                # The limit is set in here, inside both contexts, so that
                # however the exchange ends, the session and the process
                # are still closed the ordinary way on the way out: its
                # stdin closed, and the process ended if it does not end
                # by itself.
                try:
                    with anyio.fail_after(timeout):
                        started = await session.initialize()
                        server = field(started, "serverInfo")
                        seen["server"] = (server.name, server.version)
                        listed = await session.list_tools()
                        seen["tools"] = sorted(tool.name for tool in listed.tools)
                        seen["answer"] = await session.call_tool(TOOL, {})
                except TimeoutError:
                    problems.append(
                        f"the server did not answer within {timeout:g} seconds"
                    )
                except Exception as exc:
                    problems.append(f"{type(exc).__name__}: {exc}")

    try:
        anyio.run(exchange)
    except Exception as exc:
        problems.append(f"{type(exc).__name__}: {exc}")

    shown = " ".join(command)
    if stray:
        fail(
            f"{shown} wrote to stdout what is not protocol: "
            + "; ".join(f"{type(exc).__name__}: {exc}" for exc in stray)
        )
    if problems:
        fail(f"{shown} did not serve over stdio: {'; '.join(problems)}")

    if seen["server"] != ("worsaga", version):
        fail(
            f"initialize answered as {seen['server']!r}, not as "
            f"('worsaga', {version!r}): the server that answered is another "
            "installation, or does not say which version it is"
        )
    if seen["tools"] != tools:
        fail(
            "the tools listed over stdio are not the declared default "
            f"profile; missing={sorted(set(tools) - set(seen['tools']))} "
            f"unexpected={sorted(set(seen['tools']) - set(tools))}"
        )
    answer = seen["answer"]
    if field(answer, "isError"):
        fail(f"{TOOL} answered over stdio with an error: {answer.content!r}")
    served = (field(answer, "structuredContent") or {}).get("result")
    # What the imported module returned, as JSON carries it.
    if served != json.loads(json.dumps(courses)):
        fail(
            f"{TOOL} over stdio did not return the demo data the imported "
            f"module does: {served!r}"
        )
    print(
        f"over stdio: initialize as worsaga {version}, {len(seen['tools'])} "
        f"tools listed, {TOOL} returned {len(served)} demo courses"
    )


def smoke(stores: Path) -> int:
    try:
        from importlib.metadata import version

        from worsaga import mcp_server
    except Exception:
        traceback.print_exc()
        fail("the installed distribution cannot import worsaga.mcp_server")

    paths = sysconfig.get_paths()
    # Both, because a platform can put them in different places; de-duped
    # because most do not.
    site_packages = list(
        dict.fromkeys(
            Path(paths[key]).resolve() for key in ("purelib", "platlib")
        )
    )
    imported = Path(mcp_server.__file__).resolve()

    print(f"python      {sys.version.split()[0]} ({sys.executable})")
    print(f"worsaga     {version('worsaga')}")
    print(f"mcp         {version('mcp')}")
    print(f"imported    {imported}")
    print(f"site        {site_packages[0]}")
    print(f"stores in   {stores}")

    # Printing where the import came from is not the same as checking it.
    # Everything below asks questions of "the installed wheel"; if the
    # answer came out of a source checkout on sys.path instead, every one
    # of those answers is about the wrong code and this script says the
    # release is fine.
    if not any(imported.is_relative_to(root) for root in site_packages):
        fail(
            f"worsaga.mcp_server was imported from {imported}, which is "
            "not inside this environment's site-packages "
            f"({', '.join(str(root) for root in site_packages)}); the "
            "installed wheel is not what is being tested"
        )

    print(mcp_server.profile_summary())

    gated = {
        name
        for names in mcp_server.MCP_CAPABILITIES.values()
        for name in names
    }
    expected = sorted(
        name for name in mcp_server.ALL_TOOLS if name not in gated
    )
    registered = sorted(mcp_server.registered_tool_names())

    # Both halves of the comparison come from the installed package, which
    # is what keeps this check from needing an edit every time a tool is
    # added. The cost is that it agrees with itself for free at the two
    # extremes, so both are refused: a package that gates nothing would
    # make the default profile "every tool" and match whatever registered,
    # and a package that gates everything would compare two empty lists.
    if not gated:
        fail("the installed package gates no tools; nothing would be compared")
    if not expected:
        fail("the installed package declares no default-profile tools")
    if registered != expected:
        fail(
            "the registered tools are not the declared default profile; "
            f"missing={sorted(set(expected) - set(registered))} "
            f"unexpected={sorted(set(registered) - set(expected))}"
        )
    leaked = sorted(gated.intersection(registered))
    if leaked:
        fail(f"capability-gated tools registered by default: {leaked}")

    print(
        f"default profile: {len(registered)} of "
        f"{len(mcp_server.ALL_TOOLS)} tools registered"
    )
    for name in registered:
        print(f"  - {name}")

    info = mcp_server.get_connection_info()
    if not isinstance(info, dict) or not info.get("demo_mode"):
        fail(f"demo mode is not active: get_connection_info() -> {info!r}")

    courses = mcp_server.list_courses()
    if not isinstance(courses, list) or not courses:
        fail(f"list_courses() returned nothing usable: {courses!r}")
    first = courses[0]
    if not isinstance(first, dict) or not {"id", "shortname"} <= set(first):
        fail(f"list_courses() returned an unexpected record: {first!r}")

    print(
        f"list_courses(): {len(courses)} demo courses, "
        f"first = {first['shortname']} (id {first['id']})"
    )

    launcher = installed_server()
    print(f"starting    {launcher}")
    check_over_stdio(
        [str(launcher)],
        stores,
        version=version("worsaga"),
        tools=expected,
        courses=courses,
    )
    check_json_answers([str(installed_server("worsaga"))], stores)
    print("MCP smoke passed.")
    return 0


def main() -> int:
    # Cleanup errors are ignored rather than allowed to turn a verdict
    # into a traceback: on Windows a file the ended server held a moment
    # ago can still refuse deletion.
    with tempfile.TemporaryDirectory(
        prefix="worsaga-smoke-", ignore_cleanup_errors=True,
    ) as folder:
        isolate(Path(folder))
        return smoke(Path(folder))


if __name__ == "__main__":
    raise SystemExit(main())
