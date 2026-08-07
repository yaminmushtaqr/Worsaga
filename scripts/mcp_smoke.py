#!/usr/bin/env python3
"""Demo-profile smoke test for an *installed* Worsaga wheel's MCP server.

Run it with the interpreter of a clean virtual environment that has the
built wheel installed with its ``mcp`` extra::

    python -m venv smoke-env
    smoke-env/bin/python -m pip install "dist/worsaga-0.0.0-py3-none-any.whl[mcp]"
    smoke-env/bin/python scripts/mcp_smoke.py

The test suite imports the source tree, so it cannot answer the three
questions this asks of the artifact that is about to be published:

1. Does the installed wheel import the MCP server at all? The ``mcp``
   dependency is the one that can be right in the repository and wrong in
   the wheel — mcp 2.0 removed ``mcp.server.fastmcp``, which this server
   imports, so a mistaken range fails at start-up, in the client's hands,
   with nothing in the packaged tests reaching it first.
2. Does it advertise exactly the default capability profile? The expected
   list is derived from the installed package's own capability table
   rather than written down here, so adding a tool does not break this
   check while a gated tool appearing in the default profile does.
3. Does a default-profile tool return real data? Demo mode answers from
   the built-in fake dataset, so this needs no credentials and no network.

Failures are loud and the exit status is non-zero. This script is a
release check; it is not part of the package.
"""

from __future__ import annotations

import os
import sys
import traceback
from typing import NoReturn

# Set before the server is imported: the capability profile is resolved at
# import time, so an inherited value would quietly widen or narrow the
# profile under test.
os.environ.setdefault("WORSAGA_DEMO", "1")
os.environ.pop("WORSAGA_MCP_CAPABILITIES", None)


def fail(message: str) -> NoReturn:
    print(f"MCP smoke FAILED: {message}", file=sys.stderr)
    raise SystemExit(1)


def main() -> int:
    try:
        from importlib.metadata import version

        from worsaga import mcp_server
    except Exception:
        traceback.print_exc()
        fail("the installed distribution cannot import worsaga.mcp_server")

    print(f"python      {sys.version.split()[0]} ({sys.executable})")
    print(f"worsaga     {version('worsaga')}")
    print(f"mcp         {version('mcp')}")
    print(f"imported    {mcp_server.__file__}")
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
    print("MCP smoke passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
