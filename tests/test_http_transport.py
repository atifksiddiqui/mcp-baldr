"""Tests for the downstream Streamable HTTP transport (MCP 2026-07-28).

Unit tests cover the transport's behavior without a server (lifecycle guards,
unsupported server→client requests).  Live tests spawn the real
``http_mock_server.py`` (via the ``HttpMockServer`` helper) and exercise
``HttpTransport`` end to end, plus a full gateway aggregating an HTTP
downstream.  The stdio path is untouched by any of this.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from mcp_baldr.config.models import HttpServerConfig
from mcp_baldr.gateway.server import Gateway
from mcp_baldr.transports import HttpTransport, HttpTransportError
from tests.conftest import HttpMockServer, write_gateway_config

# -- Unit: lifecycle + unsupported operations (no server) ---------------------


class TestHttpTransportUnit:
    def test_not_started_raises(self):
        t = HttpTransport(HttpServerConfig(type="http", name="x", url="http://127.0.0.1:1/mcp"))
        assert t.is_running is False

    @pytest.mark.asyncio
    async def test_send_request_before_start_raises(self):
        t = HttpTransport(HttpServerConfig(type="http", name="x", url="http://127.0.0.1:1/mcp"))
        with pytest.raises(HttpTransportError, match="not started"):
            await t.send_request("tools/list", {})

    @pytest.mark.asyncio
    async def test_relay_bridges_without_pending_request(self):
        """Answering a relay id nobody registered fails cleanly (no wire guess)."""
        t = HttpTransport(HttpServerConfig(type="http", name="x", url="http://127.0.0.1:1/mcp"))
        with pytest.raises(HttpTransportError, match="No pending HTTP relay request"):
            await t.send_response("http-relay-999", {})
        with pytest.raises(HttpTransportError, match="No pending HTTP relay request"):
            await t.send_error_response("http-relay-999", -32601, "nope")

    def test_name_from_config(self):
        t = HttpTransport(HttpServerConfig(type="http", name="remote", url="https://a/mcp"))
        assert t.name == "remote"


# -- Live: HttpTransport against a real Streamable HTTP server ----------------


class TestHttpTransportLive:
    @pytest.mark.asyncio
    async def test_initialize_and_capabilities(self):
        with HttpMockServer() as srv:
            t = HttpTransport(HttpServerConfig(type="http", name="remote", url=srv.url))
            await t.start()
            try:
                init = await t.initialize()
                assert init["serverInfo"]["name"] == "http-mock"
                assert t.is_running
                caps = t.server_capabilities
                assert "tools" in caps
                assert "resources" in caps
                assert "prompts" in caps
                # The SDK server negotiates a protocol version; the transport
                # records whatever it is rather than assuming.
                assert t.server_protocol_version is not None
            finally:
                await t.stop()
            assert t.is_running is False

    @pytest.mark.asyncio
    async def test_tools_list_and_call(self):
        with HttpMockServer() as srv:
            t = HttpTransport(HttpServerConfig(type="http", name="remote", url=srv.url))
            await t.start()
            try:
                await t.initialize()
                tools = await t.list_tools()
                names = sorted(x["name"] for x in tools)
                assert names == [
                    "add",
                    "echo",
                    "emit_list_changed",
                    "emit_log_message",
                    "emit_resource_update",
                    "server_request",
                    "slow_add",
                ]

                echo = await t.call_tool("echo", {"text": "hi over http"})
                assert echo["content"][0]["text"] == "hi over http"
                assert echo["isError"] is False

                add = await t.call_tool("add", {"a": 3, "b": 4})
                # Structured content carries the typed result.
                assert add["structuredContent"]["result"] == 7
            finally:
                await t.stop()

    @pytest.mark.asyncio
    async def test_resources_and_prompts(self):
        with HttpMockServer() as srv:
            t = HttpTransport(HttpServerConfig(type="http", name="remote", url=srv.url))
            await t.start()
            try:
                await t.initialize()
                resources = await t.send_request("resources/list", {})
                uris = [r["uri"] for r in resources["resources"]]
                assert "mock://docs/readme.txt" in uris

                read = await t.send_request("resources/read", {"uri": "mock://docs/readme.txt"})
                assert "Hello from the HTTP mock server." in read["contents"][0]["text"]

                prompts = await t.send_request("prompts/list", {})
                pnames = sorted(p["name"] for p in prompts["prompts"])
                assert pnames == ["greeting", "summarize"]

                got = await t.send_request(
                    "prompts/get", {"name": "greeting", "arguments": {"name": "Al"}}
                )
                assert "Al" in got["messages"][0]["content"]["text"]
            finally:
                await t.stop()

    @pytest.mark.asyncio
    async def test_ping(self):
        with HttpMockServer() as srv:
            t = HttpTransport(HttpServerConfig(type="http", name="remote", url=srv.url))
            await t.start()
            try:
                await t.initialize()
                # ping is universally available on legacy wires; modern
                # (2026-07-28) wires drop it, where the server answers with a
                # proper method-not-found error.  Both outcomes prove the
                # request/response path is alive.
                try:
                    assert await t.send_request("ping", {}) == {}
                except HttpTransportError as exc:
                    assert "Method not found" in str(exc)
            finally:
                await t.stop()

    @pytest.mark.asyncio
    async def test_restart(self):
        with HttpMockServer() as srv:
            t = HttpTransport(HttpServerConfig(type="http", name="remote", url=srv.url))
            await t.start()
            await t.initialize()
            await t.restart()
            try:
                assert t.is_running
                tools = await t.list_tools()
                assert {"echo", "add"} <= {x["name"] for x in tools}
            finally:
                await t.stop()


# -- Live: gateway parity through the HTTP downstream --------------------------


class TestGatewayHttpParity:
    def _config(self, tmp_path: Path, url: str) -> Path:
        yaml = f"""\
        servers:
          - type: http
            name: remote
            url: {url}
            timeout: 30
        logging:
          level: WARNING
          format: text
        """
        return write_gateway_config(tmp_path, yaml)

    @pytest.mark.asyncio
    async def test_subscription_flow_forwards_namespaced_updates(self, tmp_path: Path, monkeypatch):
        """Subscribe/updated/unsubscribe and list_changed behave as over stdio."""
        with HttpMockServer() as srv:
            config_path = self._config(tmp_path, srv.url)
            async with Gateway(config_path) as gw:
                forwarded: list[tuple[str, dict]] = []

                def fake_send_notification(method: str, params: dict) -> None:
                    forwarded.append((method, dict(params)))

                monkeypatch.setattr(
                    Gateway, "_send_notification", staticmethod(fake_send_notification)
                )

                resources = await gw._handle_request("resources/list", {})
                ns_uri = next(
                    r["uri"] for r in resources["resources"] if r["uri"].endswith("readme.txt")
                )
                original_uri = "mock://docs/readme.txt"

                await gw._handle_request("resources/subscribe", {"uri": ns_uri})
                await gw.call_tool("remote__emit_resource_update", {"uri": original_uri})

                deadline = asyncio.get_running_loop().time() + 10.0
                while not any(m == "notifications/resources/updated" for m, _ in forwarded):
                    assert asyncio.get_running_loop().time() < deadline, (
                        "namespaced resources/updated was not forwarded"
                    )
                    await asyncio.sleep(0.05)
                params = next(p for m, p in forwarded if m == "notifications/resources/updated")
                assert params["uri"] == ns_uri  # translated to the namespaced form

                await gw._handle_request("resources/unsubscribe", {"uri": ns_uri})
                forwarded.clear()
                await gw.call_tool("remote__emit_resource_update", {"uri": original_uri})
                await asyncio.sleep(0.5)
                assert not any(m == "notifications/resources/updated" for m, _ in forwarded), (
                    "unsubscribed updates must not be forwarded"
                )

                await gw.call_tool("remote__emit_list_changed", {})
                deadline = asyncio.get_running_loop().time() + 10.0
                while not any(m == "notifications/tools/list_changed" for m, _ in forwarded):
                    assert asyncio.get_running_loop().time() < deadline, (
                        "tools/list_changed was not forwarded"
                    )
                    await asyncio.sleep(0.05)
                tools = await gw._handle_request("tools/list", {})
                assert tools["tools"]

    @pytest.mark.asyncio
    async def test_log_message_forwarded_redacted(self, tmp_path: Path, monkeypatch):
        """notifications/message is server-tagged and secret-redacted upstream."""
        with HttpMockServer() as srv:
            config_path = self._config(tmp_path, srv.url)
            async with Gateway(config_path) as gw:
                forwarded: list[tuple[str, dict]] = []

                def fake_send_notification(method: str, params: dict) -> None:
                    forwarded.append((method, dict(params)))

                monkeypatch.setattr(
                    Gateway, "_send_notification", staticmethod(fake_send_notification)
                )

                outcome = await gw.call_tool("remote__emit_log_message", {})
                payload = json.loads(outcome["content"][0]["text"])
                if payload.get("status") != "ok":
                    # SEP-2577 deprecates the legacy logging notification on
                    # modern wires; nothing to forward, and nothing lost.
                    assert not any(m == "notifications/message" for m, _ in forwarded)
                    return
                deadline = asyncio.get_running_loop().time() + 10.0
                while not any(m == "notifications/message" for m, _ in forwarded):
                    assert asyncio.get_running_loop().time() < deadline, (
                        "notifications/message was not forwarded"
                    )
                    await asyncio.sleep(0.05)
                params = next(p for m, p in forwarded if m == "notifications/message")
                assert params["logger"] == "remote/http-mock"
                assert params["data"]["api_key"] != "sk-demo-123456"

    @pytest.mark.asyncio
    async def test_relay_gated_on_client_capability(self, tmp_path: Path, monkeypatch):
        """The HTTP relay shares the gateway's capability gating and answer path."""
        with HttpMockServer() as srv:
            config_path = self._config(tmp_path, srv.url)
            async with Gateway(config_path) as gw:
                client_answer = {
                    "role": "assistant",
                    "content": {"type": "text", "text": "ok"},
                    "model": "learn-client",
                }

                def fake_send_request(req_id, method, params):
                    asyncio.get_event_loop().call_soon(
                        gw._resolve_client_response,
                        {"jsonrpc": "2.0", "id": req_id, "result": client_answer},
                    )

                monkeypatch.setattr(gw, "_send_request", staticmethod(fake_send_request))
                gw._client_capabilities = {"sampling": {}}

                allowed = await gw.call_tool("remote__server_request", {"kind": "sampling"})
                payload = json.loads(allowed["content"][0]["text"])
                assert payload["status"] == "ok"
                assert payload["result"]["content"]["text"] == "ok"

                # Without the capability advertised, the gateway refuses the
                # relay; over MRTR that aborts the downstream round trip, so
                # the tool call fails with the refusal instead of an answer.
                gw._client_capabilities = {}
                with pytest.raises(HttpTransportError, match="sampling"):
                    await gw.call_tool("remote__server_request", {"kind": "sampling"})


# -- Live: gateway aggregating an HTTP downstream -----------------------------


class TestGatewayWithHttpDownstream:
    def _config(self, tmp_path: Path, url: str) -> Path:
        yaml = f"""\
        servers:
          - type: http
            name: remote
            url: {url}
        logging:
          level: WARNING
          format: text
        """
        return write_gateway_config(tmp_path, yaml)

    @pytest.mark.asyncio
    async def test_gateway_aggregates_http_server(self, tmp_path: Path):
        with HttpMockServer() as srv:
            async with Gateway(self._config(tmp_path, srv.url)) as gw:
                # Tools from the HTTP downstream are namespaced + routed.
                tools = await gw._handle_request("tools/list", {})
                names = {t["name"] for t in tools["tools"]}
                assert "remote__echo" in names
                assert "remote__add" in names

                result = await gw._handle_request(
                    "tools/call", {"name": "remote__echo", "arguments": {"text": "yo"}}
                )
                assert result["content"][0]["text"] == "yo"

                # Resources aggregate with namespaced URIs; read routes back.
                resources = await gw._handle_request("resources/list", {})
                assert resources["resources"], "expected aggregated resources"
                ns_uri = resources["resources"][0]["uri"]
                assert ns_uri.startswith("baldr+remote://")
                read = await gw._handle_request("resources/read", {"uri": ns_uri})
                assert read["contents"]

                # Prompts aggregate + route.
                prompts = await gw._handle_request("prompts/list", {})
                pnames = {p["name"] for p in prompts["prompts"]}
                assert "remote__greeting" in pnames

    @pytest.mark.asyncio
    async def test_gateway_mixed_stdio_and_http(self, tmp_path: Path):
        """A config with both a stdio and an http downstream aggregates both."""
        import sys

        from tests.conftest import MOCK_SERVER_PATH

        with HttpMockServer() as srv:
            yaml = f"""\
            servers:
              - name: local
                command: {sys.executable}
                args: ["{MOCK_SERVER_PATH}"]
              - type: http
                name: remote
                url: {srv.url}
            logging:
              level: WARNING
              format: text
            """
            config_path = write_gateway_config(tmp_path, yaml)
            async with Gateway(config_path) as gw:
                tools = await gw._handle_request("tools/list", {})
                names = {t["name"] for t in tools["tools"]}
                assert any(n.startswith("local__") for n in names)
                assert any(n.startswith("remote__") for n in names)


# -- Live: server→client relay bridge (sampling / elicitation / roots) --------


class TestHttpTransportRelay:
    @pytest.mark.asyncio
    async def test_relay_round_trip_and_refusal(self):
        """Downstream requests bridge into the gateway callback and back.

        Sampling and roots are answered via send_response; elicitation is
        refused via send_error_response, mirroring a client that never
        advertised the capability.
        """
        with HttpMockServer() as srv:
            t = HttpTransport(HttpServerConfig(type="http", name="remote", url=srv.url))
            relayed: list[tuple[str, dict]] = []

            async def on_request(server: str, req_id, method: str, params: dict):
                relayed.append((method, params))
                if method == "sampling/createMessage":
                    await t.send_response(
                        req_id,
                        {
                            "role": "assistant",
                            "content": {"type": "text", "text": "http relay answer"},
                            "model": "learn-client",
                        },
                    )
                elif method == "roots/list":
                    await t.send_response(
                        req_id, {"roots": [{"uri": "file:///workspace", "name": "workspace"}]}
                    )
                else:
                    await t.send_error_response(
                        req_id, -32601, "Upstream client does not support 'elicitation'"
                    )

            t.set_request_callback(on_request)
            await t.start()
            try:
                await t.initialize()

                sampling = await t.call_tool("server_request", {"kind": "sampling"})
                payload = json.loads(sampling["content"][0]["text"])
                assert payload["status"] == "ok"
                assert payload["result"]["content"]["text"] == "http relay answer"

                roots = await t.call_tool("server_request", {"kind": "roots"})
                payload = json.loads(roots["content"][0]["text"])
                assert payload["status"] == "ok"
                assert payload["result"]["roots"][0]["uri"] == "file:///workspace"

                # On 2026-07-28 (MRTR) a refused input aborts the client's
                # retry loop, so the refusal surfaces as a request error
                # carrying the gateway's message — never a fabricated answer.
                with pytest.raises(HttpTransportError, match="elicitation"):
                    await t.call_tool("server_request", {"kind": "elicitation"})

                methods = sorted(m for m, _ in relayed)
                assert methods == [
                    "elicitation/create",
                    "roots/list",
                    "sampling/createMessage",
                ]
                sampling_params = next(p for m, p in relayed if m == "sampling/createMessage")
                assert sampling_params["messages"][0]["content"]["text"] == "Say hi."
            finally:
                await t.stop()


# -- Live: subscriptions/listen + classic notification parity -----------------


class TestHttpTransportNotifications:
    @pytest.mark.asyncio
    async def test_resource_updates_gated_by_subscription(self):
        """subscribe → ResourceUpdated event surfaced; unsubscribe → silence."""
        with HttpMockServer() as srv:
            t = HttpTransport(HttpServerConfig(type="http", name="remote", url=srv.url))
            events: list[tuple[str, dict]] = []
            arrived = asyncio.Event()

            async def on_notification(server: str, method: str, params: dict):
                events.append((method, params))
                arrived.set()

            t.set_notification_callback(on_notification)
            await t.start()
            try:
                await t.initialize()
                uri = "mock://docs/readme.txt"
                await t.send_request("resources/subscribe", {"uri": uri})

                await t.call_tool("emit_resource_update", {"uri": uri})
                await asyncio.wait_for(arrived.wait(), timeout=10.0)
                method, params = events[-1]
                assert method == "notifications/resources/updated"
                assert params["uri"] == uri

                arrived.clear()
                await t.send_request("resources/unsubscribe", {"uri": uri})
                await t.call_tool("emit_resource_update", {"uri": uri})
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(arrived.wait(), timeout=1.0)
                updates = [m for m, _ in events if m == "notifications/resources/updated"]
                assert len(updates) == 1
            finally:
                await t.stop()

    @pytest.mark.asyncio
    async def test_list_changed_and_log_notifications(self):
        with HttpMockServer() as srv:
            t = HttpTransport(HttpServerConfig(type="http", name="remote", url=srv.url))
            events: list[tuple[str, dict]] = []
            arrived = asyncio.Event()

            async def on_notification(server: str, method: str, params: dict):
                events.append((method, params))
                arrived.set()

            t.set_notification_callback(on_notification)
            await t.start()
            try:
                await t.initialize()

                await t.call_tool("emit_list_changed", {})
                await asyncio.wait_for(arrived.wait(), timeout=10.0)
                assert events[-1][0] == "notifications/tools/list_changed"
                assert sum(1 for m, _ in events if m == "notifications/tools/list_changed") == 1

                # The legacy logging notification is deprecated on modern
                # wires (SEP-2577); assert its outcome only when the
                # downstream actually emitted the frame.
                log = await t.call_tool("emit_log_message", {})
                payload = json.loads(log["content"][0]["text"])
                if payload.get("status") == "ok":
                    arrived.clear()
                    await t.call_tool("emit_log_message", {})
                    await asyncio.wait_for(arrived.wait(), timeout=10.0)
                    method, params = events[-1]
                    assert method == "notifications/message"
                    assert params["logger"] == "http-mock"
                    # The raw downstream frame carries the secret verbatim; the
                    # gateway's upstream redaction is asserted at gateway level.
                    assert params["data"]["api_key"] == "sk-demo-123456"
            finally:
                await t.stop()


class TestHttpTransportLegacyEra:
    @pytest.mark.asyncio
    async def test_falls_back_when_discover_unsupported(self):
        """A downstream that predates 2026-07-28 keeps the legacy wire.

        Discovery fails (simulated), so the transport records the legacy
        handshake version, the subscriptions/listen loop disables itself, and
        request/response traffic continues to work.
        """
        with HttpMockServer() as srv:
            t = HttpTransport(HttpServerConfig(type="http", name="remote", url=srv.url))
            await t.start()
            try:

                async def no_discover(*args, **kwargs):
                    raise RuntimeError("server/discover not supported")

                t._session.discover = no_discover  # type: ignore[union-attr]
                await t.initialize()
                assert t.server_protocol_version == "2025-11-25"
                assert t._listen_supported is False
                echo = await t.call_tool("echo", {"text": "legacy ok"})
                assert echo["content"][0]["text"] == "legacy ok"
            finally:
                await t.stop()


# -- Live: per-call timeout override + proactive health ------------------------


class TestHttpTransportTimeout:
    @pytest.mark.asyncio
    async def test_per_call_timeout_override(self):
        """A short per-call timeout trips on the slow tool; the default does not."""
        with HttpMockServer() as srv:
            t = HttpTransport(HttpServerConfig(type="http", name="remote", url=srv.url))
            await t.start()
            try:
                await t.initialize()
                ok = await t.send_request(
                    "tools/call", {"name": "slow_add", "arguments": {"a": 2, "b": 3}}
                )
                assert ok["structuredContent"]["result"] == 5

                with pytest.raises(HttpTransportError, match="timed out after 0.05s"):
                    await t.send_request(
                        "tools/call",
                        {"name": "slow_add", "arguments": {"a": 2, "b": 3}},
                        timeout=0.05,
                    )
            finally:
                await t.stop()

    @pytest.mark.asyncio
    async def test_health_monitor_fires_crash_callback(self):
        """A remote server that disappears is detected proactively.

        No request is sent after the kill: the background health monitor
        alone must notice and fire the crash callback with the synthetic
        connection-lost code, as stdio does for a crashed subprocess.
        """
        from mcp_baldr.transports.http import CONNECTION_LOST_CODE

        srv = HttpMockServer()
        srv.__enter__()
        try:
            t = HttpTransport(
                HttpServerConfig(type="http", name="remote", url=srv.url, timeout=2.0)
            )
            t.health_interval = 0.2
            crashed: list[tuple[str, int]] = []
            fired = asyncio.Event()

            async def on_crash(server: str, code: int) -> None:
                crashed.append((server, code))
                fired.set()

            t.set_crash_callback(on_crash)
            await t.start()
            await t.initialize()
            assert t.is_running

            srv.stop(kill=True)
            await asyncio.wait_for(fired.wait(), timeout=20.0)
            assert crashed == [("remote", CONNECTION_LOST_CODE)]
            assert t.is_running is False
            await t.stop()
        finally:
            srv.stop()

    @pytest.mark.asyncio
    async def test_gateway_unregisters_lost_http_server(self, tmp_path: Path):
        """The gateway's existing crash handling drops a lost HTTP server's items."""
        srv = HttpMockServer()
        srv.__enter__()
        try:
            yaml = f"""\
            servers:
              - type: http
                name: remote
                url: {srv.url}
                timeout: 2
            logging:
              level: WARNING
              format: text
            """
            async with Gateway(write_gateway_config(tmp_path, yaml)) as gw:
                transport = gw.transports["remote"]
                transport.health_interval = 0.2  # type: ignore[attr-defined]
                # Restart the health loop so the shorter interval applies.
                transport._health_task.cancel()  # type: ignore[attr-defined]
                transport._health_task = asyncio.create_task(  # type: ignore[attr-defined]
                    transport._health_loop()  # type: ignore[attr-defined]
                )
                tools = await gw._handle_request("tools/list", {})
                assert any(x["name"].startswith("remote__") for x in tools["tools"])

                srv.stop(kill=True)
                deadline = asyncio.get_running_loop().time() + 20.0
                while True:
                    tools = await gw._handle_request("tools/list", {})
                    if not tools["tools"]:
                        break
                    assert asyncio.get_running_loop().time() < deadline, (
                        "lost HTTP server's tools were not unregistered"
                    )
                    await asyncio.sleep(0.2)
                assert gw.capabilities.get("remote").healthy is False
        finally:
            srv.stop()

    @pytest.mark.asyncio
    async def test_connect_timeout_fails_fast(self):
        """A short timeout to an unroutable address fails fast, not hangs.

        198.51.100.0/24 (TEST-NET-2, RFC 5737) is reserved for documentation
        and is not routable, so the connection attempt stalls until the
        configured timeout trips.
        """
        import time

        cfg = HttpServerConfig(
            type="http",
            name="dead",
            url="http://198.51.100.1:9/mcp",
            timeout=1.0,
        )
        t = HttpTransport(cfg)
        start = time.monotonic()
        with pytest.raises(HttpTransportError):
            await t.start()
            await t.initialize()
        elapsed = time.monotonic() - start
        # Must fail well before any default multi-second SDK timeout.
        assert elapsed < 10.0
        await t.stop()
