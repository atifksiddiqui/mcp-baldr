#!/usr/bin/env python3
"""Educational traffic initiation utility.

Spawns its **own** MCP gateway subprocess, connects to it as a mock client,
and sends scripted traffic so you can watch the protocol at work.  The
gateway is always started with ``--learn``, and its inspector trace (the
boxed JSON-RPC traces) is forwarded to this script's **stderr**, interleaved
with the ``[LEARN]`` narration.  Redirect stderr to capture both::

    python scripts/learn_traffic_init.py 2>/tmp/trace.log

This script cannot attach to a gateway you already started yourself: a stdio
gateway only talks to whoever launched it.  If you want a trace of your own
gateway, launch it from your client (or pipe JSON-RPC into it) with
``mcp-baldr <config> --learn 2>trace.log``.

Scenarios (``--scenario``):

- ``basics`` (default): initialize, tools/list, one namespaced tool call.
- ``resources``: resources/list, reversible namespaced URIs, reading a text
  and a binary resource, resource templates.
- ``prompts``: prompts/list, prompts/get with arguments, completion for a
  prompt and a resource.
- ``errors``: the JSON-RPC errors the gateway returns for bad requests, and a
  tool-level error (``isError``) for contrast.
- ``subscriptions``: resources/subscribe (with downstream dedup),
  notifications/resources/updated translated back to namespaced URIs and
  forwarded only while subscribed, unsubscribe cleanup, list_changed
  refresh-and-forward, and redacted notifications/message forwarding.
- ``pagination``: walking tools/resources/prompts lists page by page with the
  gateway's opaque, stable cursors, plus the error a tampered cursor earns.
- ``relay``: server→client requests (sampling/createMessage, roots/list)
  relayed to the client only when it advertised the capability, and an
  honest refusal for one it did not (elicitation).

Config modes:

- **Auto (default):** builds a config on the fly.  For ``basics``, if
  ``BRAVE_API_KEY`` is set the live Brave Search server is added; otherwise
  only the local mock server is used.  The other scenarios use the
  capability-complete mock server (``examples/full_mock_server.py``); the
  ``errors`` scenario also adds the enhanced tool mock, and ``pagination``
  sets a small ``pagination.page_size`` so the aggregate splits into several
  pages.
- **Explicit config:** ``--config PATH`` runs the scenario against any gateway
  config.  Scenarios discover what the gateway exposes and skip steps it does
  not support.

Run::

    python scripts/learn_traffic_init.py                      # basics
    python scripts/learn_traffic_init.py --scenario resources
    python scripts/learn_traffic_init.py --scenario prompts
    python scripts/learn_traffic_init.py --scenario errors
    python scripts/learn_traffic_init.py --scenario subscriptions
    python scripts/learn_traffic_init.py --scenario pagination
    python scripts/learn_traffic_init.py --scenario relay
    BRAVE_API_KEY="your-key" python scripts/learn_traffic_init.py   # live search
    python scripts/learn_traffic_init.py --config enhanced_config.yaml
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from mcp_baldr.config import load_config
from mcp_baldr.protocol.pagination import InvalidCursorError, decode_cursor
from mcp_baldr.protocol.uri import NamespacedURIError, decode_namespaced_uri, encode_namespaced_uri
from mcp_baldr.transports.stdio import StdioTransportError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MOCK_SERVER = str(PROJECT_ROOT / "examples" / "mock_server.py")
FULL_MOCK_SERVER = str(PROJECT_ROOT / "examples" / "full_mock_server.py")

SCENARIOS = (
    "basics",
    "resources",
    "prompts",
    "errors",
    "subscriptions",
    "pagination",
    "relay",
)

# Pipe read limit: a tools/list trace or response line can exceed asyncio's
# 64 KiB default line limit.
_PIPE_LIMIT = 1024 * 1024

# Short pause after each response so the forwarded trace boxes (read by a
# background task) land before the next narration line.
_SETTLE_SECONDS = 0.15


# -- Stderr helpers ------------------------------------------------------------

_LEARN = "\033[36m[LEARN]\033[0m"
_DIM = "\033[2m"
_RESET = "\033[0m"
_YELLOW = "\033[33m"
_GREEN = "\033[32m"
_RED = "\033[31m"


def _log(msg: str) -> None:
    """Print a milestone line to stderr."""
    print(f"{_LEARN} {msg}", file=sys.stderr, flush=True)


def _log_block(lines: list[str]) -> None:
    """Print an indented block to stderr."""
    for line in lines:
        print(f"{_LEARN} {line}", file=sys.stderr, flush=True)


# -- Config generation ---------------------------------------------------------


def _yaml_str(value: str) -> str:
    """Quote *value* as a YAML scalar (JSON strings are valid YAML)."""
    return json.dumps(value)


def _server_block(name: str, script: str, env: dict[str, str] | None = None) -> list[str]:
    """YAML lines for one stdio server running a Python script."""
    lines = [
        f"  - name: {name}",
        f"    command: {_yaml_str(sys.executable)}",
        f"    args: [{_yaml_str(script)}]",
        "    enabled: true",
    ]
    if env:
        lines.append("    env:")
        lines.extend(f"      {key}: {_yaml_str(val)}" for key, val in env.items())
    return lines


def _build_config(online: bool, scenario: str = "basics") -> str:
    """Build a YAML config string for the gateway subprocess.

    Args:
        online: If True (``basics`` only), include the Brave search server.
        scenario: Scenario name; selects which mock servers are configured.
    """
    lines = ["servers:"]
    if scenario == "basics":
        lines.extend(_server_block("local", MOCK_SERVER))
        if online:
            api_key = os.environ.get("BRAVE_API_KEY", "")
            lines.extend(
                [
                    "  - name: search",
                    "    command: npx",
                    '    args: ["-y", "@modelcontextprotocol/server-brave-search"]',
                    "    env:",
                    f"      BRAVE_API_KEY: {_yaml_str(api_key)}",
                    "    enabled: true",
                ]
            )
    else:
        lines.extend(_server_block("full", FULL_MOCK_SERVER))
        if scenario == "errors":
            # The enhanced mock adds a tool that fails at the tool level
            # (isError: true), for contrast with protocol-level errors.
            lines.extend(_server_block("enhanced", MOCK_SERVER, {"MOCK_TOOLS": "enhanced"}))
        if scenario == "pagination":
            # A small page size splits the aggregate into several pages so
            # the cursor walk has something to walk.
            lines.extend(["pagination:", "  page_size: 2"])
    lines.extend(
        [
            "learning:",
            "  learning_mode: true",
            "  verbose_handshake: true",
            "logging:",
            "  level: WARNING",
            "  format: text",
        ]
    )
    return "\n".join(lines) + "\n"


def _write_temp_config(yaml_text: str) -> Path:
    """Write YAML to a temp file and return its path."""
    fd, path = tempfile.mkstemp(suffix=".yaml", prefix="mcpgw_learn_")
    with os.fdopen(fd, "w") as f:
        f.write(yaml_text)
    return Path(path)


# -- Gateway subprocess management ---------------------------------------------


async def _spawn_gateway(config_path: Path) -> asyncio.subprocess.Process:
    """Spawn the gateway as a subprocess with learning mode forced on."""
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "mcp_baldr.gateway.server",
        str(config_path),
        "--learn",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=_PIPE_LIMIT,
    )


async def _forward_stderr(proc: asyncio.subprocess.Process, buffer: list[str]) -> None:
    """Forward the gateway's stderr (its inspector trace) to our stderr.

    Draining the pipe continuously also prevents the gateway from blocking on
    a full stderr buffer.  Lines are kept in *buffer* so a startup failure can
    still be summarized.
    """
    if proc.stderr is None:
        return
    while True:
        line = await proc.stderr.readline()
        if not line:
            break
        text = line.decode("utf-8", errors="replace")
        buffer.append(text)
        sys.stderr.write(text)
        sys.stderr.flush()


async def _start_gateway(
    config_path: Path,
) -> tuple[asyncio.subprocess.Process, list[str], asyncio.Task[None]]:
    """Spawn the gateway and start forwarding its stderr."""
    proc = await _spawn_gateway(config_path)
    buffer: list[str] = []
    forwarder = asyncio.create_task(_forward_stderr(proc, buffer))
    return proc, buffer, forwarder


async def _collect_stderr(forwarder: asyncio.Task[None], buffer: list[str]) -> str:
    """Wait briefly for the forwarder to reach EOF and return captured stderr."""
    with contextlib.suppress(TimeoutError, asyncio.CancelledError):
        await asyncio.wait_for(forwarder, timeout=3.0)
    return "".join(buffer).strip()


async def _gateway_alive(proc: asyncio.subprocess.Process) -> bool:
    """Check if the gateway process is still running after startup."""
    await asyncio.sleep(2.0)
    return proc.returncode is None


# -- Educational output --------------------------------------------------------


def _print_offline_fallback(error_detail: str) -> None:
    """Print an educational block explaining why the search server failed."""
    _log(f"{_RED}Live search server failed to start{_RESET}")
    _log(f"{_DIM}Error detail: {error_detail[:200]}{_RESET}")
    _log("")
    _log("Falling back to offline mode (local mock server only).")
    _log("")
    _log(f"{_YELLOW}To enable the live search path:{_RESET}")
    _log_block(
        [
            "1. Install Node.js (includes npx):",
            "   https://nodejs.org/",
            "",
            "2. Obtain a Brave Search API key:",
            "   https://api.search.brave.com/",
            "",
            "3. Export the key in your environment:",
            '   export BRAVE_API_KEY="your-api-key-here"',
            "",
            "4. Re-run this script:",
            "   python scripts/learn_traffic_init.py",
        ]
    )


def _print_no_api_key_guide() -> None:
    """Print an educational block when BRAVE_API_KEY is not set."""
    _log(f"{_YELLOW}BRAVE_API_KEY not detected in environment{_RESET}")
    _log("Running in OFFLINE mode — only the local mock server will be used.")
    _log("")
    _log("To test the live search path:")
    _log_block(
        [
            "1. Obtain a Brave Search API key:",
            "   https://api.search.brave.com/",
            "",
            "2. Export it:",
            '   export BRAVE_API_KEY="your-api-key-here"',
            "",
            "3. Re-run:",
            "   python scripts/learn_traffic_init.py",
        ]
    )


def _show_content(content: list[dict]) -> None:
    """Narrate a tool result's content blocks."""
    for item in content:
        item_type = item.get("type")
        if item_type == "text":
            text = item.get("text", "")
            if len(text) > 200:
                text = text[:200] + "..."
            _log(f'  content[text]: "{text}"')
        elif item_type == "image":
            data = item.get("data", "")
            _log(f"  content[image]: {item.get('mimeType', 'image')} ({len(data)} base64 chars)")
        else:
            _log(f"  content[{item_type}]: {json.dumps(item)[:120]}")


# -- Tool selection ------------------------------------------------------------


def _select_target_tool(tools: list[dict], online: bool) -> tuple[str | None, dict]:
    """Pick a tool to call and build suitable arguments for it.

    Works with any namespace (``local__``, ``search__``, ``enhanced__``, ...)
    by matching on the tool's local name after the ``__`` separator.  This
    keeps the utility consistent across basic and enhanced configs.

    Returns:
        A ``(namespaced_name, arguments)`` tuple, or ``(None, {})`` if no
        suitable tool is found.
    """
    # Example arguments keyed by the tool's local (un-namespaced) name.
    arg_templates: dict[str, dict] = {
        "echo": {"text": "hello from traffic init"},
        "add": {"a": 7, "b": 35},
        "greet": {"name": "Developer"},
        "multiply": {"a": 6, "b": 7},
        "simulate_visual_report": {"dataset_name": "quarterly-metrics"},
        "stateful_counter": {"increment": 1},
        "trigger_protocol_error": {"crash": True},
    }

    def local_name(ns_name: str) -> str:
        return ns_name.split("__", 1)[-1]

    # Prefer a live search tool when running online.
    if online:
        for t in tools:
            if "search" in local_name(t["name"]).lower():
                return t["name"], {"query": "Model Context Protocol Python"}

    # Otherwise pick the first tool with a known argument template.
    for t in tools:
        if local_name(t["name"]) in arg_templates:
            return t["name"], arg_templates[local_name(t["name"])]

    # Fall back to the first tool with empty arguments.
    if tools:
        return tools[0]["name"], {}

    return None, {}


# -- Mock client ---------------------------------------------------------------


class _GatewayClient:
    """Minimal JSON-RPC client driving the gateway subprocess over its pipes.

    A background reader task continuously consumes the gateway's stdout so
    traffic can flow in both directions, not only while the client awaits a
    response:

    - responses to client requests resolve the matching pending future;
    - gateway→client requests (``sampling/createMessage`` etc.) are answered
      through installed :meth:`set_request_handler` handlers;
    - notifications (``notifications/*``) are narrated dimly, recorded, and
      can be awaited with :meth:`wait_notification`.
    """

    _READ_TIMEOUT = 30.0

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdin is not None
        assert proc.stdout is not None
        self._proc = proc
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict]] = {}
        self._request_handlers: dict[str, Any] = {}
        self.notifications: list[tuple[str, dict]] = []
        self._new_notification = asyncio.Event()
        self._reader_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Spawn the stdout reader task (idempotent)."""
        if self._reader_task is None:
            self._reader_task = asyncio.create_task(self._read_loop(), name="gw-client-reader")

    def set_request_handler(self, method: str, handler: Any) -> None:
        """Install the result handler answering a gateway→client *method*.

        The handler receives the request params and returns the result dict
        the client sends back, completing the relay round trip.
        """
        self._request_handlers[method] = handler

    async def _send(self, msg: dict) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write((json.dumps(msg) + "\n").encode())
        await self._proc.stdin.drain()

    async def _read_loop(self) -> None:
        assert self._proc.stdout is not None
        try:
            while True:
                try:
                    line = await asyncio.wait_for(
                        self._proc.stdout.readline(), timeout=self._READ_TIMEOUT
                    )
                except TimeoutError:
                    # Idle tick on a live gateway: keep draining.
                    continue
                if not line:
                    break
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    _log(f"  {_DIM}(gateway sent an unparseable line){_RESET}")
                    continue
                await self._dispatch(message)
        except Exception as exc:  # narrate instead of dying silently
            _log(f"  {_RED}(client stdout reader stopped: {exc!r}){_RESET}")
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(StdioTransportError("Gateway closed stdout"))

    async def _dispatch(self, message: dict) -> None:
        msg_id = message.get("id")
        method = message.get("method")

        if method is not None and msg_id is None:
            # Notification from the gateway.
            params = message.get("params") or {}
            self.notifications.append((method, params))
            self._new_notification.set()
            return

        if method is not None and msg_id is not None:
            # Gateway→client request: answer via an installed handler, if any.
            params = message.get("params") or {}
            _log(f"  {_DIM}(gateway request: {method} → answering){_RESET}")
            handler = self._request_handlers.get(method)
            if handler is None:
                _log(f"  {_YELLOW}(gateway request without a client handler: {method}){_RESET}")
                await self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {
                            "code": -32601,
                            "message": f"learn client: no handler for {method}",
                        },
                    }
                )
                return
            try:
                result = handler(params)
            except Exception as exc:  # defensive: never wedge the relay
                await self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {"code": -32603, "message": f"learn client handler error: {exc}"},
                    }
                )
                return
            await self._send({"jsonrpc": "2.0", "id": msg_id, "result": result})
            return

        # Response to a client request (ours, since gateway ids are "gw-*").
        fut = self._pending.get(msg_id)
        if fut is not None and not fut.done():
            fut.set_result(message)

    async def notify(self, method: str, params: dict | None = None) -> None:
        """Send a notification (no response expected)."""
        await self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    async def request(self, method: str, params: dict | None = None) -> dict:
        """Send a request and return the full JSON-RPC response (result or error)."""
        self._next_id += 1
        msg_id = self._next_id
        future: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = future
        try:
            await self._send(
                {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}}
            )
            try:
                response = await asyncio.wait_for(future, timeout=self._READ_TIMEOUT)
            except TimeoutError:
                # Distinguish slow real servers (network-bound tools/prompts,
                # cold npx/npm start) from a dead gateway in the narration.
                raise StdioTransportError(
                    "no response within 30s — the gateway or a downstream server "
                    "may be slow; consider raising `timeout` for that server in the "
                    "config"
                ) from None
        finally:
            self._pending.pop(msg_id, None)
        # Give the stderr forwarder a moment to flush this exchange's trace.
        await asyncio.sleep(_SETTLE_SECONDS)
        return response

    async def call(self, method: str, params: dict | None = None) -> dict:
        """Like :meth:`request` but return ``result`` and raise on a JSON-RPC error."""
        response = await self.request(method, params)
        if "error" in response:
            err = response["error"]
            raise StdioTransportError(f"Error (code={err.get('code')}): {err.get('message')}")
        return response["result"]

    def notification_count(self, method: str) -> int:
        """How many recorded notifications carry *method*."""
        return sum(1 for m, _ in self.notifications if m == method)

    async def wait_notification(
        self, method: str, params_contains: dict | None = None, timeout: float = 15.0
    ) -> dict:
        """Await a recorded notification matching *method* (and params superset).

        Raises:
            StdioTransportError: If no matching notification arrives within
                *timeout* seconds.
        """

        def _matches(params: dict) -> bool:
            if not params_contains:
                return True
            return all(params.get(k) == v for k, v in params_contains.items())

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            for m, params in self.notifications:
                if m == method and _matches(params):
                    return params
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise StdioTransportError(f"no '{method}' notification within {timeout}s")
            self._new_notification.clear()
            try:
                await asyncio.wait_for(self._new_notification.wait(), timeout=remaining)
            except TimeoutError:
                continue


async def _handshake(client: _GatewayClient, capabilities: dict | None = None) -> dict:
    """Run the MCP initialize handshake and narrate it.  Returns the result.

    *capabilities* lets a scenario advertise client-side capabilities
    (``sampling``/``elicitation``/``roots``) so server→client relaying can be
    exercised selectively.
    """
    client.start()
    advertised = capabilities if capabilities is not None else {}
    if advertised:
        keys = ", ".join(sorted(advertised))
        _log(f"  Client advertises capabilities: {keys}")
    _log("Step 1: MCP initialize handshake...")
    _log('  → Client sends initialize {"protocolVersion": "2026-07-28", ...}')
    init_result = await client.call(
        "initialize",
        {
            "protocolVersion": "2026-07-28",
            "capabilities": advertised,
            "clientInfo": {"name": "learn-traffic-init", "version": "0.1.0"},
        },
    )
    server_info = init_result.get("serverInfo", {})
    _log(f"  ← Gateway responds: {server_info.get('name')} v{server_info.get('version')}")
    _log(f"  Protocol version: {init_result.get('protocolVersion')}")
    caps = sorted((init_result.get("capabilities") or {}).keys())
    _log(f"  Capabilities the gateway advertises: {', '.join(caps) or '(none)'}")

    await client.notify("notifications/initialized")
    _log("  → Client sends notifications/initialized (handshake complete)")
    _log("")
    return init_result


# -- Scenarios -----------------------------------------------------------------


def _server_transports(config_path: Path) -> dict[str, str]:
    """Map each configured server name to its transport type (``stdio``/``http``).

    Used only to label narration correctly; an unreadable config yields an
    empty map and the narration falls back to transport-neutral wording.
    """
    try:
        return {s.name: s.type for s in load_config(config_path).servers}
    except Exception:
        return {}


def _hop_labels(transport: str | None) -> tuple[str, str, str]:
    """Narration for one downstream hop: (target, request leg, response leg)."""
    if transport == "http":
        return "remote HTTP server", "HTTP POST to its MCP endpoint", "HTTP response"
    if transport == "stdio":
        return "subprocess", "write to subprocess stdin", "read from subprocess stdout"
    return "downstream server", "forward to the downstream server", "downstream response"


async def _scenario_basics(
    client: _GatewayClient, online: bool, transports: dict[str, str] | None = None
) -> None:
    """initialize → tools/list → one namespaced tool call."""
    await _handshake(client)

    _log("Step 2: Discovering tools (tools/list)...")
    _log("  → Client sends tools/list")
    tools = (await client.call("tools/list")).get("tools", [])
    _log(f"  ← Gateway returns {len(tools)} tool(s):")
    for t in tools:
        _log(f"     {t['name']}: {t.get('description', '')}")
    _log("")

    target, args = _select_target_tool(tools, online)
    if target is None:
        _log(f"{_RED}No callable tool found in the discovered tool set{_RESET}")
        return
    _log(f"Step 3: Calling tool: {_GREEN}{target}{_RESET}")
    _log(f'  → Client sends tools/call (name: "{target}", arguments: {json.dumps(args)})')

    _log("  → Gateway resolves namespace:")
    parts = target.split("__", 1)
    server = parts[0] if len(parts) == 2 else None
    kind, request_leg, response_leg = _hop_labels((transports or {}).get(server or ""))
    if server is not None:
        _log(f'     "{target}" → server: "{server}", tool: "{parts[1]}"')
        _log(f'  → Gateway forwards tools/call to {kind} "{server}" ({request_leg})')

    result = await client.call("tools/call", {"name": target, "arguments": args})
    _log(f"  ← {kind[0].upper() + kind[1:]} responds with result ({response_leg})")
    _log("  ← Gateway returns result to client")
    _log("")

    _log("Step 4: Result received:")
    _show_content(result.get("content", []))
    _log(f"  isError: {result.get('isError', False)}")
    _log("")

    _log("=" * 60)
    _log("Packet journey complete:")
    _log_block(
        [
            "  Client (learn_traffic_init.py)",
            "    │",
            "    │  tools/call via stdin (JSON-RPC 2.0)",
            "    ▼",
            "  Gateway (mcp-baldr)",
            "    │  resolve namespace → identify server",
            f"    │  {request_leg}",
            "    ▼",
            f"  {kind[0].upper() + kind[1:]} ({server or 'unknown'})",
            "    │  execute tool",
            f"    │  return result ({response_leg})",
            "    ▼",
            "  Gateway → Client (result on stdout)",
        ]
    )
    _log("=" * 60)


async def _scenario_resources(client: _GatewayClient) -> None:
    """resources/list, reversible namespaced URIs, reads (text + binary), templates."""
    await _handshake(client)

    _log("Step 2: Discovering resources (resources/list)...")
    resources = (await client.call("resources/list")).get("resources", [])
    if not resources:
        _log(f"{_YELLOW}This gateway exposes no resources.{_RESET}")
        _log("Run without --config (auto mode), or use a config with a resources server.")
        return
    _log(f"  ← Gateway returns {len(resources)} resource(s):")
    for r in resources:
        _log(f"     {r['uri']}  [{r.get('mimeType', '?')}]")
    _log("")

    _log("Step 3: Namespaced URIs are reversible")
    sample = resources[0]["uri"]
    try:
        server, original = decode_namespaced_uri(sample)
        _log(f"  Gateway URI:  {sample}")
        _log(f'  Decodes to:   server "{server}", original URI "{original}"')
        _log("  The gateway forwards the ORIGINAL URI downstream, never the namespaced one.")
    except NamespacedURIError as exc:
        _log(f"  {_YELLOW}Could not decode {sample}: {exc}{_RESET}")
    _log("")

    _log("Step 4: Reading resources (resources/read)...")
    for r in resources[:3]:
        _log(f"  → Client sends resources/read {r['uri']}")
        read = await client.call("resources/read", {"uri": r["uri"]})
        for item in read.get("contents", []):
            if "text" in item:
                text = item["text"]
                shown = text if len(text) <= 120 else text[:120] + "..."
                _log(f'  ← text ({item.get("mimeType", "?")}): "{shown}"')
            elif "blob" in item:
                _log(
                    f"  ← binary ({item.get('mimeType', '?')}): "
                    f"{len(item['blob'])} base64 chars (carried as a base64 blob)"
                )
            else:
                _log(f"  ← {json.dumps(item)[:120]}")
    _log("")

    _log("Step 5: Resource templates (resources/templates/list)...")
    templates = (await client.call("resources/templates/list")).get("resourceTemplates", [])
    if templates:
        for t in templates:
            _log(f"     {t.get('uriTemplate')}  ({t.get('name', '')})")
    else:
        _log("  (no templates exposed)")
    _log("")
    _log("Resources scenario complete.")


async def _scenario_prompts(client: _GatewayClient) -> None:
    """prompts/list, prompts/get with arguments, completion for a prompt and resource."""
    init_result = await _handshake(client)
    caps = init_result.get("capabilities") or {}

    _log("Step 2: Discovering prompts (prompts/list)...")
    prompts = (await client.call("prompts/list")).get("prompts", [])
    if not prompts:
        _log(f"{_YELLOW}This gateway exposes no prompts.{_RESET}")
        _log("Run without --config (auto mode), or use a config with a prompts server.")
        return
    _log(f"  ← Gateway returns {len(prompts)} prompt(s):")
    for p in prompts:
        arg_names = ", ".join(
            f"{a['name']}{'*' if a.get('required') else ''}" for a in p.get("arguments", [])
        )
        _log(f"     {p['name']}({arg_names})  {p.get('description', '')}")
    _log("  (* = required argument)")
    _log("")

    pick = prompts[0]
    # Generic sample values; arguments that look like URLs get a valid URL because
    # real servers (e.g. fetch) validate their inputs.
    arguments = {
        a["name"]: ("https://example.com" if "url" in a["name"].lower() else "example")
        for a in pick.get("arguments", [])
        if a.get("required")
    }
    _log(f"Step 3: Getting a prompt: {_GREEN}{pick['name']}{_RESET}")
    _log(f"  → Client sends prompts/get (arguments: {json.dumps(arguments)})")
    try:
        got = await client.call("prompts/get", {"name": pick["name"], "arguments": arguments})
    except StdioTransportError as exc:
        # Real servers can reject the generic sample values; narrate it and carry on.
        _log(f"  ← {_YELLOW}the server rejected the sample arguments:{_RESET} {exc}")
    else:
        for message in got.get("messages", []):
            content = message.get("content", {})
            text = (
                content.get("text", json.dumps(content)) if isinstance(content, dict) else content
            )
            _log(f'  ← {message.get("role", "?")}: "{text}"')
    _log("")

    if "completions" not in caps:
        _log("Step 4: Skipped — the gateway does not advertise completions for this config.")
        return

    _log("Step 4: Argument completion (completion/complete)...")
    prompt_args = pick.get("arguments", [])
    if prompt_args:
        arg_name = prompt_args[0]["name"]
        _log(f'  → Complete argument "{arg_name}" of prompt {pick["name"]} (typed "Al")')
        comp = await client.call(
            "completion/complete",
            {
                "ref": {"type": "ref/prompt", "name": pick["name"]},
                "argument": {"name": arg_name, "value": "Al"},
            },
        )
        _log(f"  ← suggestions: {comp.get('completion', {}).get('values', [])}")

    if "resources" in caps:
        resources = (await client.call("resources/list")).get("resources", [])
        if resources:
            uri = resources[0]["uri"]
            _log(f'  → Complete against resource {uri} (typed "Q")')
            comp = await client.call(
                "completion/complete",
                {
                    "ref": {"type": "ref/resource", "uri": uri},
                    "argument": {"name": "name", "value": "Q"},
                },
            )
            _log(f"  ← suggestions: {comp.get('completion', {}).get('values', [])}")
    _log("")
    _log("Prompts scenario complete.")


_ERROR_NAMES = {
    -32700: "Parse error",
    -32600: "Invalid request",
    -32601: "Method not found",
    -32602: "Invalid params",
    -32603: "Internal error",
}


async def _probe(
    client: _GatewayClient, title: str, method: str, params: dict, explanation: str
) -> None:
    """Send one deliberately bad request and narrate the error it produces."""
    _log(f"  → {title}")
    response = await client.request(method, params)
    error = response.get("error")
    if error:
        code = error.get("code")
        name = _ERROR_NAMES.get(code, "error")
        _log(f"  ← JSON-RPC error {code} ({name}): {error.get('message')}")
    else:
        _log(f"  ← {_YELLOW}unexpected success:{_RESET} {json.dumps(response.get('result'))[:120]}")
    _log(f"     {_DIM}{explanation}{_RESET}")
    _log("")


async def _scenario_errors(client: _GatewayClient) -> None:
    """The errors the gateway returns for bad requests, plus a tool-level error."""
    await _handshake(client)

    _log("Step 2: Protocol errors — the request itself is wrong")
    _log("")
    await _probe(
        client,
        "Unknown method",
        "nonexistent/method",
        {},
        "No handler is registered for this method, so the gateway answers -32601.",
    )
    await _probe(
        client,
        "tools/call for a tool that does not exist",
        "tools/call",
        {"name": "nope__missing", "arguments": {}},
        "The name is not in the tool registry: invalid params, not a downstream failure.",
    )
    await _probe(
        client,
        "resources/read with a raw (non-namespaced) URI",
        "resources/read",
        {"uri": "mock://not-namespaced"},
        "Clients must use the gateway's namespaced URIs (baldr+<server>://...).",
    )
    await _probe(
        client,
        "resources/read with a well-formed URI nobody registered",
        "resources/read",
        {"uri": encode_namespaced_uri("full", "mock://does-not-exist")},
        "Decodes fine, but the resource is not in the registry, so it is never forwarded.",
    )
    await _probe(
        client,
        "tools/list with a tampered pagination cursor",
        "tools/list",
        {"cursor": "not-a-valid-cursor"},
        "Cursors are opaque and validated; a forged one is rejected, not guessed at.",
    )
    await _probe(
        client,
        "prompts/get with no name",
        "prompts/get",
        {},
        "Required parameters are validated at the gateway before any routing happens.",
    )

    _log("Step 3: Tool-level error — the request is fine, the tool fails")
    _log("")
    tools = (await client.call("tools/list")).get("tools", [])
    failing = next(
        (t["name"] for t in tools if t["name"].endswith("__trigger_protocol_error")), None
    )
    if failing is None:
        _log("  (no failing tool in this config; use auto mode to see this step)")
    else:
        _log(f"  → tools/call {failing}")
        result = await client.call("tools/call", {"name": failing, "arguments": {"crash": True}})
        _show_content(result.get("content", []))
        _log(f"  ← isError: {result.get('isError')}")
        _log(
            f"     {_DIM}This is a SUCCESSFUL JSON-RPC response whose result reports a tool "
            f"failure (isError: true).{_RESET}"
        )
        _log(
            f"     {_DIM}Contrast with the protocol errors above, which use the error field.{_RESET}"
        )
    _log("")
    _log("Errors scenario complete.")


def _find_tool(tools: list[dict], local_suffix: str) -> str | None:
    """Return the namespaced name of the first tool whose local name matches."""
    for t in tools:
        if t["name"].endswith(f"__{local_suffix}"):
            return t["name"]
    return None


async def _scenario_subscriptions(client: _GatewayClient) -> None:
    """subscribe → dedup → updated forwarding (namespaced) → unsubscribe →
    list_changed refresh → logging/message forwarding (redacted)."""
    init_result = await _handshake(client)
    caps = init_result.get("capabilities") or {}
    res_caps = caps.get("resources") or {}

    if "resources" not in caps or not res_caps.get("subscribe"):
        _log(
            f"{_YELLOW}Step 2 skipped — this gateway does not advertise resources with "
            f"subscriptions.{_RESET}"
        )
        _log("Run without --config (auto mode uses the capability-complete mock), or")
        _log("point --config at a config whose downstreams offer resources.subscribe.")
        return

    _log("Step 2: Discovering resources (resources/list)...")
    resources = (await client.call("resources/list")).get("resources", [])
    if not resources:
        _log(f"{_YELLOW}No resources to subscribe to in this config.{_RESET}")
        return
    target_uri = resources[0]["uri"]
    other_uri = resources[1]["uri"] if len(resources) > 1 else None
    _log(f"  ← {len(resources)} resource(s); subscribing to: {target_uri}")
    _log("")

    server_name, original_uri = decode_namespaced_uri(target_uri)
    _log("Step 3: Subscribing (resources/subscribe) — with deduplication")
    _log(f"  → Client subscribes to the namespaced URI {target_uri}")
    _log(f'  → Gateway decodes it to server "{server_name}", original URI "{original_uri}"')
    _log("     and forwards resources/subscribe with the ORIGINAL URI downstream.")
    await client.call("resources/subscribe", {"uri": target_uri})
    _log("  → Client subscribes a SECOND time to the same URI")
    await client.call("resources/subscribe", {"uri": target_uri})
    _log(
        f"     {_DIM}Both calls succeed, but only ONE downstream resources/subscribe "
        f"appears in the trace: the gateway deduplicates per (server, URI).{_RESET}"
    )
    _log("")

    tools = (await client.call("tools/list")).get("tools", [])
    emit_update = _find_tool(tools, "emit_resource_update")
    if emit_update is None:
        _log(
            f"{_YELLOW}Step 4 skipped — no update-affordance tool in this config "
            f"(auto mode provides one).{_RESET}"
        )
        return

    _log("Step 4: Downstream emits notifications/resources/updated")
    _log(f"  → tools/call {emit_update} with the ORIGINAL uri ({original_uri})")
    await client.call("tools/call", {"name": emit_update, "arguments": {"uri": original_uri}})
    params = await client.wait_notification(
        "notifications/resources/updated", params_contains={"uri": target_uri}
    )
    _log(f"  ← Gateway forwarded the notification with the TRANSLATED uri: {params['uri']}")
    _log(
        f"     {_DIM}The client only ever sees namespaced URIs; translation happens "
        f"inside the gateway.{_RESET}"
    )
    _log("")

    if other_uri is not None:
        _, other_original = decode_namespaced_uri(other_uri)
        updated_before = client.notification_count("notifications/resources/updated")
        _log("Step 5: An update for a resource the client is NOT subscribed to")
        _log(f"  → tools/call {emit_update} with uri {other_original} (never subscribed)")
        await client.call("tools/call", {"name": emit_update, "arguments": {"uri": other_original}})
        await asyncio.sleep(1.0)
        forwarded = client.notification_count("notifications/resources/updated") - updated_before
        _log(f"  ← forwarded: {forwarded} notification(s)")
        _log(
            f"     {_DIM}Zero is correct: updates are only forwarded for subscribed "
            f"URIs; the rest are dropped, not relayed blindly.{_RESET}"
        )
        _log("")

    _log("Step 6: Unsubscribing stops the forwarding (resources/unsubscribe)")
    _log(f"  → Client unsubscribes from {target_uri}")
    await client.call("resources/unsubscribe", {"uri": target_uri})
    await client.call("tools/call", {"name": emit_update, "arguments": {"uri": original_uri}})
    await asyncio.sleep(1.0)
    _log("  ← still nothing forwarded upstream — the subscription is gone")
    _log("")

    emit_changed = _find_tool(tools, "emit_list_changed")
    if emit_changed is None:
        _log(f"{_YELLOW}Step 7 skipped — no list-changed affordance tool in this config.{_RESET}")
    else:
        _log("Step 7: Downstream emits notifications/tools/list_changed")
        _log(f"  → tools/call {emit_changed}")
        await client.call("tools/call", {"name": emit_changed, "arguments": {}})
        await client.wait_notification("notifications/tools/list_changed")
        _log("  ← Gateway re-discovered that server's tools, refreshed its registries,")
        _log("     and forwarded notifications/tools/list_changed upstream so the")
        _log("     client knows to re-fetch its lists.")
        after = (await client.call("tools/list")).get("tools", [])
        _log(f"  ← a fresh tools/list still returns {len(after)} tool(s)")
        _log("")

    if "logging" in caps:
        _log("Step 8: Log-message forwarding (logging/setLevel → notifications/message)")
        _log('  → Client sends logging/setLevel {"level": "debug"}')
        await client.call("logging/setLevel", {"level": "debug"})
        params = await client.wait_notification("notifications/message")
        _log(
            f"  ← forwarded notification: logger={params.get('logger')!r}, "
            f"level={params.get('level')!r}"
        )
        _log(
            f"     {_DIM}The logger is prefixed with the originating server and the "
            f"data payload is redacted before it reaches the client.{_RESET}"
        )
        _log("")

    _log("Subscriptions scenario complete.")


async def _scenario_pagination(client: _GatewayClient) -> None:
    """Walking aggregated */list results page by page with opaque cursors."""
    await _handshake(client)

    _log("Step 2: How the gateway paginates")
    _log_block(
        [
            "  - downstream lists are fetched IN FULL at discovery time;",
            "  - the gateway paginates the aggregate itself, so a downstream's own",
            "    paging is irrelevant upstream;",
            "  - cursors are opaque, stable across membership changes (they record",
            "    the last id returned, not an offset), and tamper-evident.",
        ]
    )
    _log("")

    listings = (
        ("tools/list", "tools", "name", "tool names"),
        ("resources/list", "resources", "uri", "resource URIs"),
        ("prompts/list", "prompts", "name", "prompt names"),
    )
    for method, items_key, id_key, label in listings:
        _log(f"Step: walking {method} ({label})")
        params: dict | None = {}
        pages = 0
        ids: list[str] = []
        cursor_shown = False
        while True:
            result = await client.call(method, params)
            page = result.get(items_key, [])
            pages += 1
            ids.extend(str(it.get(id_key, "")) for it in page)
            if page:
                shown = ", ".join(str(it.get(id_key, "")) for it in page)
                _log(f"  page {pages}: {shown}")
            next_cursor = result.get("nextCursor")
            if next_cursor is None:
                break
            if not cursor_shown:
                cursor_shown = True
                _log(f"  nextCursor (opaque): {next_cursor[:32]}...")
                try:
                    after_id = decode_cursor(next_cursor)
                except InvalidCursorError:
                    after_id = "(undecodable)"
                _log(
                    f"     {_DIM}peeking inside it for learning only: 'after' = "
                    f"{after_id!r} — the next page starts strictly after this id{_RESET}"
                )
            params = {"cursor": next_cursor}
            if pages >= 20:  # defensive bound
                _log(f"  {_YELLOW}(stopping after 20 pages — runaway cursor?){_RESET}")
                break
        _log(f"  ← {pages} page(s), {len(ids)} item(s) total across pages")
        if pages == 1:
            _log(
                f"     {_DIM}One page: this aggregate fits within the page size "
                f"(page_size 2 in auto mode; lists with more items, like the tools "
                f"walk above, split across pages).{_RESET}"
            )
        _log("")

    _log("Step 3: A tampered cursor is rejected, not guessed at")
    _log("  → tools/list with cursor '@@@not-a-real-cursor@@@'")
    response = await client.request("tools/list", {"cursor": "@@@not-a-real-cursor@@@"})
    error = response.get("error")
    if error:
        _log(f"  ← JSON-RPC error {error.get('code')}: {error.get('message')}")
    else:
        _log(f"  ← {_YELLOW}unexpected success:{_RESET} {json.dumps(response.get('result'))[:120]}")
    _log(
        f"     {_DIM}Cursors are validated (base64url, versioned, well-shaped); a forged "
        f"one earns invalid params rather than a mis-paged result.{_RESET}"
    )
    _log("")
    _log("Pagination scenario complete.")


def _sampling_answer(params: dict) -> dict:
    return {
        "role": "assistant",
        "content": {"type": "text", "text": "relayed answer from the learn client"},
        "model": "learn-client",
    }


def _roots_answer(params: dict) -> dict:
    return {"roots": [{"uri": "file:///workspace", "name": "workspace"}]}


async def _scenario_relay(client: _GatewayClient) -> None:
    """server→client requests: relayed when advertised, refused when not."""
    capabilities = {"sampling": {}, "roots": {}}
    _log("This client advertises 'sampling' and 'roots' — but deliberately NOT")
    _log("'elicitation', so both relay outcomes can be watched in one session.")
    _log("")
    await _handshake(client, capabilities=capabilities)

    tools = (await client.call("tools/list")).get("tools", [])
    server_request = _find_tool(tools, "server_request")
    if server_request is None:
        _log(f"{_YELLOW}Step 2 skipped — no server-request affordance tool in this config.{_RESET}")
        _log("Run without --config (auto mode uses the capability-complete mock, whose")
        _log("server_request tool issues sampling/elicitation/roots requests). HTTP")
        _log("downstreams do not issue server→client requests yet, so a config whose")
        _log("servers are all `type: http` cannot exercise this relay.")
        return

    client.set_request_handler("sampling/createMessage", _sampling_answer)
    client.set_request_handler("roots/list", _roots_answer)
    prefix = server_request.split("__", 1)[0]

    async def _relay_step(kind: str, narration: list[str]) -> None:
        _log(f"Step: {kind} — relayed end to end")
        for line in narration:
            _log(f"  {line}")
        _log(f"  → tools/call {server_request} (kind: {kind})")
        result = await client.call(
            "tools/call", {"name": server_request, "arguments": {"kind": kind}}
        )
        _show_content(result.get("content", []))
        _log(
            f"     {_DIM}Round trip: downstream request → gateway checks the client's "
            f"advertised capability → gateway asks the client (a 'gw-*' id in the "
            f"trace) → client answers → gateway relays the answer downstream → the "
            f"tool returns it here as an ordinary result.{_RESET}"
        )
        _log("")

    await _relay_step(
        "sampling",
        [
            f"The downstream ({prefix}) issues sampling/createMessage.",
            "The client advertised 'sampling', so the gateway relays the request",
            "and answers with the handler installed above (a stub LLM answer).",
        ],
    )
    await _relay_step(
        "roots",
        [
            "The downstream issues roots/list.",
            "The client advertised 'roots', so the gateway relays it and the client",
            "returns one workspace root, which flows back downstream.",
        ],
    )

    _log("Step: elicitation — honestly refused")
    _log(f"  → tools/call {server_request} (kind: elicitation)")
    result = await client.call(
        "tools/call", {"name": server_request, "arguments": {"kind": "elicitation"}}
    )
    _show_content(result.get("content", []))
    _log(f"  ← isError: {result.get('isError')}")
    _log(
        f"     {_DIM}The client never advertised 'elicitation', so there is nobody to "
        f"answer: the gateway refuses the relay with a method-not-found error to the "
        f"downstream instead of fabricating or auto-approving an answer.{_RESET}"
    )
    _log("")
    _log("Relay scenario complete.")


# -- Main flow -----------------------------------------------------------------


async def main(config_path: Path | None = None, scenario: str = "basics") -> None:
    _log("=" * 60)
    _log(f"Traffic Initiation — scenario: {scenario}")
    _log("=" * 60)

    has_api_key = bool(os.environ.get("BRAVE_API_KEY"))
    # The live search server only applies to the basics scenario.
    online = has_api_key and scenario == "basics"
    if scenario == "basics":
        mode = "ONLINE" if has_api_key else "OFFLINE"
        _log(
            f"Mode: {_GREEN}{mode}{_RESET}"
            f"{' (BRAVE_API_KEY detected)' if has_api_key else ' (BRAVE_API_KEY not set)'}"
        )
    _log("The gateway runs with --learn; its protocol trace is forwarded to this stderr")
    _log("stream, so `2>file` captures both this narration and the trace boxes.")
    _log("")

    # Only print the no-key guide for auto mode; an explicit config is the
    # user's choice and doesn't need the Brave onboarding block.
    if scenario == "basics" and not has_api_key and config_path is None:
        _print_no_api_key_guide()
        _log("")

    # Build or use a config, then spawn the gateway.  ``owns_config`` is True
    # only for auto-generated temp files, so a user-supplied config is never
    # deleted during cleanup.
    owns_config = config_path is None
    if config_path is not None:
        _log(f"Using provided config: {config_path}")
    else:
        _log("Building gateway configuration...")
        config_path = _write_temp_config(_build_config(online=online, scenario=scenario))
        _log(f"  Config written to: {config_path.name}")

    _log("Spawning gateway subprocess (with --learn)...")
    proc, stderr_buf, forwarder = await _start_gateway(config_path)

    if not await _gateway_alive(proc):
        # Gateway crashed during startup.
        stderr_text = await _collect_stderr(forwarder, stderr_buf)

        # Auto mode with a live key: fall back to a generated offline config.
        if online and owns_config:
            _log("")
            _print_offline_fallback(stderr_text)
            _log("")
            _log("Retrying in OFFLINE mode...")
            config_path.unlink(missing_ok=True)
            online = False
            config_path = _write_temp_config(_build_config(online=False, scenario=scenario))
            proc, stderr_buf, forwarder = await _start_gateway(config_path)
            if not await _gateway_alive(proc):
                stderr_text = await _collect_stderr(forwarder, stderr_buf)
                _log(f"{_RED}Gateway failed to start even in offline mode{_RESET}")
                _log(f"{_DIM}{stderr_text[:500]}{_RESET}")
                config_path.unlink(missing_ok=True)
                return
        else:
            _log(f"{_RED}Gateway failed to start{_RESET}")
            _log(f"{_DIM}{stderr_text[:500]}{_RESET}")
            if not owns_config:
                _log("")
                _log(f"{_YELLOW}Check that the servers in your config can start:{_RESET}")
                _log_block(
                    [
                        f"  config: {config_path}",
                        "  - Are the command/args correct?",
                        "  - Are required env vars (API keys) set?",
                        "  - Is the executable (python3, npx, uvx) on PATH?",
                    ]
                )
            if owns_config:
                config_path.unlink(missing_ok=True)
            return

    _log(f"  Gateway process: PID {proc.pid}")
    _log("")

    try:
        client = _GatewayClient(proc)
        client.start()
        if scenario == "basics":
            await _scenario_basics(client, online or has_api_key, _server_transports(config_path))
        elif scenario == "resources":
            await _scenario_resources(client)
        elif scenario == "prompts":
            await _scenario_prompts(client)
        elif scenario == "errors":
            await _scenario_errors(client)
        elif scenario == "subscriptions":
            await _scenario_subscriptions(client)
        elif scenario == "pagination":
            await _scenario_pagination(client)
        elif scenario == "relay":
            await _scenario_relay(client)
    except StdioTransportError as exc:
        _log(f"{_RED}Transport error: {exc}{_RESET}")
    except Exception as exc:
        _log(f"{_RED}Unexpected error: {exc}{_RESET}")
        _log(f"{_DIM}This is an educational utility; errors are expected when{_RESET}")
        _log(f"{_DIM}external dependencies are missing.{_RESET}")
    finally:
        _log("")
        _log("Cleaning up...")
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        # Let the forwarder finish flushing the gateway's shutdown trace.
        await _collect_stderr(forwarder, stderr_buf)
        if owns_config:
            config_path.unlink(missing_ok=True)
        _log("Done.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=(
            "Educational traffic initiation utility for the MCP Gateway. "
            "Spawns its own gateway (with --learn), sends scripted traffic, and "
            "forwards the gateway's protocol trace to stderr."
        ),
    )
    parser.add_argument(
        "--scenario",
        choices=SCENARIOS,
        default="basics",
        help="Which traffic scenario to run (default: basics).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        metavar="PATH",
        help=(
            "Path to a gateway config YAML (e.g. gateway_config.yaml or "
            "enhanced_config.yaml). If omitted, a config is auto-generated "
            "for the chosen scenario."
        ),
    )
    cli_args = parser.parse_args()

    try:
        asyncio.run(main(config_path=cli_args.config, scenario=cli_args.scenario))
    except KeyboardInterrupt:
        _log("Interrupted.")
    except Exception as exc:
        _log(f"{_RED}Fatal error: {exc}{_RESET}")
        _log(f"{_DIM}This is an educational utility — check your environment and retry.{_RESET}")
