#!/usr/bin/env python3
"""Streamable HTTP mock MCP server (MCP 2026-07-28), for honest HTTP tests.

The HTTP analogue of ``full_mock_server.py``: a real MCP server that speaks the
``2026-07-28`` Streamable HTTP binding (single ``POST`` MCP endpoint at
``/mcp``, per-request JSON or SSE responses) so :class:`HttpTransport` can be
exercised end to end against a genuine downstream rather than a stub.

It is built on the SDK's :class:`mcp.server.mcpserver.MCPServer` (the mcp 2.x
successor to FastMCP), which implements the wire-level transport, session, and
security handling.  By default the server binds to ``127.0.0.1`` per the
spec's localhost recommendation.

Capability surface (mirrors the stdio full mock where it makes sense):

- tools:     ``echo``, ``add``, ``slow_add``
- resources: ``mock://docs/readme.txt`` (text) + a ``mock://docs/{name}.txt``
             template
- prompts:   ``greeting``, ``summarize``
- completion for prompt/resource references
- subscriptions/listen (SEP-2575): ``MCPServer`` serves the stream with its
  in-memory subscription bus

Test affordances (invoked as tool calls, never automatic), so the transport's
subscription/notification/relay parity can be exercised against this server:

- ``emit_resource_update`` — publish a ``ResourceUpdated`` event to
  ``subscriptions/listen`` subscribers.
- ``emit_list_changed``    — publish a ``ToolsListChanged`` event.
- ``emit_log_message``    — send a ``notifications/message`` log frame (its
  payload deliberately carries a secret-shaped value so the gateway's
  upstream redaction can be observed).
- ``server_request``      — issue a server→client request
  (``sampling/createMessage``, ``elicitation/create``, or ``roots/list``) and
  await the relayed response (or error); the tool result reports the outcome.
- ``slow_add``            — sleeps briefly before answering, for per-call
  timeout-override tests.

Run directly::

    python examples/http_mock_server.py --host 127.0.0.1 --port 9000
    # endpoint: http://127.0.0.1:9000/mcp

This script is a *downstream server*, not a gateway config: passing it to
``mcp-baldr`` fails (the CLI expects a gateway YAML). To see the gateway
proxy it, start it as above, then run the gateway against
``examples/http_config.yaml`` (a mixed stdio + HTTP config whose `type: http`
entry points at ``http://127.0.0.1:9000/mcp``). Its tools then surface as
``http_mock__echo`` / ``http_mock__add``, its prompts as
``http_mock__greeting`` / ``http_mock__summarize``, and its resources under
``baldr+http_mock://`` URIs.

Environment:
    MOCK_SERVER_NAME  overrides the advertised server name (default "http-mock").
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import warnings

from mcp import types
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.shared.exceptions import MCPDeprecationWarning

# The legacy logging notification used by `emit_log_message` is deprecated on
# 2026-07-28 wires (SEP-2577); keep the SDK's deprecation chatter out of stderr.
warnings.filterwarnings("ignore", category=MCPDeprecationWarning)

SERVER_NAME = os.environ.get("MOCK_SERVER_NAME", "http-mock")

mcp = MCPServer(name=SERVER_NAME, version="0.1.0")


# -- Tools --------------------------------------------------------------------


@mcp.tool()
def echo(text: str) -> str:
    """Echo back the provided text."""
    return text


@mcp.tool()
def add(a: int, b: int) -> int:
    """Add two integers and return the sum."""
    return a + b


@mcp.tool()
async def slow_add(a: int, b: int) -> int:
    """Add two integers after a deliberate delay (timeout-override tests)."""
    await asyncio.sleep(0.3)
    return a + b


# -- Subscription / notification / relay affordances ---------------------------


@mcp.tool()
async def emit_resource_update(uri: str, ctx: Context) -> str:
    """Test affordance: publish a ResourceUpdated event for a URI."""
    await ctx.notify_resource_updated(uri)
    return f"emitted update for {uri}"


@mcp.tool()
async def emit_list_changed(ctx: Context) -> str:
    """Test affordance: publish a ToolsListChanged event."""
    await ctx.notify_tools_changed()
    return "emitted tools/list_changed"


@mcp.tool()
async def emit_log_message(ctx: Context) -> str:
    """Test affordance: send a notifications/message log frame.

    The payload includes a secret-shaped value so upstream redaction is
    observable through the gateway.  On modern (2026-07-28) wires the legacy
    logging notification is deprecated (SEP-2577); the tool reports the
    outcome rather than failing opaquely.
    """
    try:
        await ctx.log(
            "debug",
            {"note": "http-mock log frame", "api_key": "sk-demo-123456"},
            logger="http-mock",
        )
    except Exception as exc:
        return json.dumps({"status": "error", "error": {"message": str(exc)}})
    return json.dumps({"status": "ok"})


def _input_request(kind: str) -> types.InputRequest:
    """The embedded server→client request for *kind* (2026-07-28 MRTR form)."""
    if kind == "sampling":
        return types.CreateMessageRequest(
            params=types.CreateMessageRequestParams(
                messages=[
                    types.SamplingMessage(
                        role="user",
                        content=types.TextContent(type="text", text="Say hi."),
                    )
                ],
                max_tokens=16,
            )
        )
    if kind == "elicitation":
        return types.ElicitRequest(
            params=types.ElicitRequestFormParams(
                message="Please provide a value.",
                requested_schema={"type": "object", "properties": {"answer": {"type": "string"}}},
            )
        )
    if kind == "roots":
        return types.ListRootsRequest()
    raise ValueError(f"Unknown server-request kind: {kind}")


@mcp.tool()
async def server_request(kind: str, ctx: Context) -> str | types.InputRequiredResult:
    """Test affordance: ask the client for input and report the outcome.

    ``kind`` selects ``sampling`` (``sampling/createMessage``),
    ``elicitation`` (``elicitation/create``), or ``roots`` (``roots/list``).

    On 2026-07-28 wires server→client requests travel as Multi Round-Trip
    Requests (MRTR, SEP-2322): the first round returns an
    ``InputRequiredResult`` embedding the request; the client fulfils it and
    retries with ``input_responses``, which this tool reads and reports as a
    JSON string (``status: ok`` with the client's answer).  A client that
    refuses aborts its own retry loop, so the refusal surfaces client-side.
    """
    answers = ctx.input_responses or {}
    if kind in answers:
        answer = answers[kind]
        return json.dumps(
            {
                "status": "ok",
                "result": answer.model_dump(by_alias=True, mode="json", exclude_none=True),
            }
        )
    return types.InputRequiredResult(input_requests={kind: _input_request(kind)})


# -- Resources ----------------------------------------------------------------


@mcp.resource(
    "mock://docs/readme.txt",
    name="readme",
    title="Project Readme",
    description="A short text document.",
    mime_type="text/plain",
)
def readme() -> str:
    return "Hello from the HTTP mock server."


@mcp.resource(
    "mock://docs/{name}.txt",
    name="doc-by-name",
    title="Document by name",
    description="Fetch any mock document by name.",
    mime_type="text/plain",
)
def doc_by_name(name: str) -> str:
    return f"Synthetic document: {name}"


# -- Prompts ------------------------------------------------------------------


@mcp.prompt()
def greeting(name: str, formal: bool = False) -> str:
    """Produce a friendly greeting for a given name."""
    return f"Good day, {name}." if formal else f"Hey {name}!"


@mcp.prompt()
def summarize(text: str) -> str:
    """Summarize a block of text."""
    return f"Summarize: {text}"


# -- Entry point --------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description="Streamable HTTP mock MCP server.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1).")
    parser.add_argument("--port", type=int, default=9000, help="Bind port (default 9000).")
    args = parser.parse_args()

    # Serves the 2026-07-28 Streamable HTTP binding at /mcp, bound to localhost.
    mcp.run(transport="streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
