"""The MCP server seen from the other side, on either line of the SDK.

Worsaga's server runs on the SDK's 1.x line and on 2.x, and what a host
receives has to be the same. So the tests that ask as a host does go through
here, and read one set of names: the protocol's own (``isError``,
``structuredContent``), which 1.x uses for its attributes and 2.x writes
``is_error`` and ``structured_content``.
"""

from importlib.metadata import version
from types import SimpleNamespace

import anyio

#: Which line is installed: 1 or 2.
SDK_LINE = int(version("mcp").split(".")[0])

#: The protocol the 2.x line adds, which does without the handshake. Every
#: earlier one is what a host built on 1.x speaks.
MODERN = "2026-07-28"


def _named_as_the_protocol_does(answer):
    """*answer* with the attributes a call's result has on the wire."""
    if SDK_LINE == 1:
        return SimpleNamespace(
            isError=bool(answer.isError),
            structuredContent=answer.structuredContent,
            content=list(answer.content),
        )
    return SimpleNamespace(
        isError=bool(answer.is_error),
        structuredContent=answer.structured_content,
        content=list(answer.content),
    )


def call_through_a_client(server, name, arguments=None, *, protocol="legacy"):
    """Call one tool the way a host does: a real client session.

    Arguments are validated against the tool's schema and the answer
    comes back as a protocol result, so ``isError`` and the structured
    content are what a host would see. *server* is the module, because
    the capability tests reload it. *protocol* is for the 2.x line, which
    also speaks :data:`MODERN`.
    """
    async def _call():
        if SDK_LINE == 1:
            from mcp.shared.memory import create_connected_server_and_client_session

            async with create_connected_server_and_client_session(
                server.mcp._mcp_server,
            ) as session:
                return await session.call_tool(name, arguments or {})
        from mcp.client.client import Client

        async with Client(server.mcp, mode=protocol) as client:
            return await client.call_tool(name, arguments or {})

    return _named_as_the_protocol_does(anyio.run(_call))


def send_as_it_is(server, talk):
    """Run *talk* against *server*, message by message as they are on the wire.

    For what a client of the SDK would never send, or not say it had: *talk*
    is an ``async`` function, given ``send(dict)`` and ``receive() -> dict``
    after the handshake. The server is let go of when it returns.
    """
    from mcp.shared.memory import create_client_server_memory_streams
    from mcp.shared.message import SessionMessage

    if SDK_LINE == 1:
        from mcp.types import JSONRPCMessage

        low_level, read = server.mcp._mcp_server, JSONRPCMessage.model_validate
    else:
        from mcp.types import jsonrpc_message_adapter

        low_level = server.mcp._lowlevel_server
        read = jsonrpc_message_adapter.validate_python

    async def _session():
        async with create_client_server_memory_streams() as (ours, theirs):
            async def send(**message):
                await ours[1].send(SessionMessage(read({"jsonrpc": "2.0", **message})))

            async def receive():
                got = (await ours[0].receive()).message
                return got.model_dump(by_alias=True, mode="json", exclude_none=True)

            async with anyio.create_task_group() as group:
                group.start_soon(
                    low_level.run, *theirs, low_level.create_initialization_options(),
                )
                await send(id=0, method="initialize", params={
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                })
                await receive()
                await send(method="notifications/initialized")
                try:
                    return await talk(send, receive)
                finally:
                    group.cancel_scope.cancel()

    return anyio.run(_session)


def introduced(server):
    """Return the name and version *server* gives in a real handshake."""
    async def _handshake():
        if SDK_LINE == 2:
            from mcp.client.client import Client

            async with Client(server.mcp, mode="legacy") as client:
                return client.server_info
        from mcp.client.session import ClientSession
        from mcp.shared.memory import create_client_server_memory_streams

        low_level = server.mcp._mcp_server
        async with create_client_server_memory_streams() as (
            client_streams, server_streams,
        ):
            async with anyio.create_task_group() as group:
                group.start_soon(
                    lambda: low_level.run(
                        server_streams[0],
                        server_streams[1],
                        # What the stdio transport passes too.
                        low_level.create_initialization_options(),
                    )
                )
                async with ClientSession(
                    client_streams[0], client_streams[1],
                ) as session:
                    result = await session.initialize()
                group.cancel_scope.cancel()
        return result.serverInfo

    given = anyio.run(_handshake)
    return given.name, given.version


def hints(registered):
    """The annotations of a registered tool, by the protocol's names."""
    return SimpleNamespace(**registered.annotations.model_dump(by_alias=True))


def called_directly(server, name, arguments):
    """The content blocks *server* itself makes of a tool's result."""
    answer = anyio.run(server.call_tool, name, arguments)
    if SDK_LINE == 1:
        return list(answer[0] if isinstance(answer, tuple) else answer)
    return list(answer.content)
