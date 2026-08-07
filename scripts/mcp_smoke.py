#!/usr/bin/env python3
"""Demo-profile smoke test for an *installed* Worsaga wheel's MCP server.

Run it with the interpreter of a clean virtual environment that has the
built wheel installed with its ``mcp`` extra::

    python -m venv smoke-env
    smoke-env/bin/python -m pip install "dist/worsaga-0.0.0-py3-none-any.whl[mcp]"
    smoke-env/bin/python scripts/mcp_smoke.py

The test suite imports the source tree, so it cannot answer the three
questions this asks of the artifact that is about to be published:

1. Does the installed wheel import the MCP server at all, and is the
   module that answered actually the installed one? The ``mcp``
   dependency is the one that can be right in the repository and wrong in
   the wheel — mcp 2.0 removed ``mcp.server.fastmcp``, which this server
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
3. Does a default-profile tool return real data? Demo mode answers from
   the built-in fake dataset, so this needs no credentials and no network.

Failures are loud and the exit status is non-zero. This script is a
release check; it is not part of the package.
"""

from __future__ import annotations

import os
import sys
import sysconfig
import traceback
from pathlib import Path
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
    print("MCP smoke passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
