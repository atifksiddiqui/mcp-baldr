"""HttpTransport: Streamable HTTP bridge for remote downstream MCP servers.

A pluggable alternative to :class:`~mcp_baldr.transports.stdio.StdioTransport`
that lets the gateway aggregate **remote** MCP servers reached over the MCP
``2026-07-28`` Streamable HTTP binding (a single MCP endpoint accepting
``POST``, with per-request JSON or SSE responses).

It is built on the official SDK client (:func:`mcp.client.streamable_http.
streamable_http_client` + :class:`mcp.client.session.ClientSession`), so the
wire-level details — required request-metadata headers, SSE framing, protocol
version negotiation — are handled by the SDK rather than reimplemented here.
No new top-level dependency is introduced: the HTTP stack ships transitively
with ``mcp``.

Parity with the stdio transport
--------------------------------

- **Request/response surface**: ``initialize``, ``tools/list``, ``tools/call``,
  ``resources/*``, ``prompts/*``, ``completion/complete``, ``logging/setLevel``,
  ``ping`` — dispatched to the SDK session's typed methods and converted back
  to plain MCP-wire dicts.
- **Per-call timeout override**: :meth:`send_request`'s ``timeout`` argument is
  honored — plumbed into the SDK session's per-request read timeout for
  ``tools/call``, and enforced locally for the remaining typed calls.  The
  server-level ``timeout`` remains the session/read default.
- **Server→client requests (sampling / elicitation / roots)**: the SDK session
  is constructed with sampling/elicitation/list-roots callbacks (so the client
  capability advertisement mirrors the stdio transport's).  A callback
  bridges into the gateway's request callback with a synthetic request id and
  awaits the gateway's answer; :meth:`send_response` /
  :meth:`send_error_response` resolve that pending bridge, so the gateway's
  capability-gated relay logic is shared verbatim with stdio.  This covers
  both wire eras: the legacy standalone requests and the 2026-07-28
  Multi Round-Trip Requests (MRTR, SEP-2322) embedded in tool results, which
  the SDK dispatches through the same callbacks.
- **Live change events**: on a modern (2026-07-28) downstream, the transport
  opens a ``subscriptions/listen`` stream (SEP-2575) covering tools/prompts/
  resources list-changed plus the resource URIs the gateway subscribed, and
  translates the typed events back into the classic wire notifications the
  gateway already handles (``notifications/tools/list_changed`` etc.).  A
  downstream on an earlier revision keeps the legacy path: typed
  ``resources/subscribe``/``unsubscribe`` requests plus classic change
  notifications surfaced through the session's message handler.
- **Log-message forwarding**: downstream ``notifications/message`` frames are
  surfaced through the notification callback (the gateway redacts and
  namespaces them upstream).
- **Proactive health detection**: a background monitor pings the remote
  server; two consecutive failures (or a transport-level stream exception
  delivered by the SDK) mark the connection lost and fire the crash callback
  with the synthetic :data:`CONNECTION_LOST_CODE`, so the gateway unregisters
  the server's items exactly as it does for a crashed stdio subprocess.

Deliberately **not** supported yet (tracked as roadmap items):

- Authentication beyond static per-request headers (e.g. OAuth flows).
- Backward compatibility with servers that only speak the legacy HTTP+SSE
  transport (pre-Streamable-HTTP revisions).

The stdio transport and the gateway's own stdio server loop are entirely
unaffected by this module.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import warnings
from typing import Any

import httpx2
from mcp import types
from mcp.client._input_required import run_input_required_driver
from mcp.client.session import ClientRequestContext, ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.client.subscriptions import (
    ListenNotSupportedError,
    SubscriptionLost,
    listen,
)
from mcp.shared.exceptions import MCPDeprecationWarning, MCPError
from mcp.shared.subscriptions import (
    LISTEN_STREAM_METHODS,
    PromptsListChanged,
    ResourcesListChanged,
    ResourceUpdated,
    ToolsListChanged,
)

from mcp_baldr.config.models import HttpServerConfig
from mcp_baldr.transports.base import (
    CrashCallback,
    DownstreamTransport,
    NotificationCallback,
    RequestCallback,
    TransportError,
)

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = types.LATEST_PROTOCOL_VERSION
CLIENT_INFO = types.Implementation(name="mcp-baldr", version="0.1.0")

#: Synthetic "returncode" reported to the crash callback when an HTTP session
#: is lost unexpectedly (there is no process exit code for a remote server).
CONNECTION_LOST_CODE = -1

#: Consecutive ping failures tolerated before the connection is marked lost.
_HEALTH_FAILURE_THRESHOLD = 2

#: How long a server→client relay bridge waits for the gateway's answer.  The
#: gateway's own relay timeout is 120s; never undercut it, but honor a larger
#: configured server timeout.
_RELAY_WAIT_FLOOR = 120.0

#: How result models are rendered back to plain MCP-wire dicts: alias keys
#: (``inputSchema`` not ``input_schema``), JSON-mode scalars, drop ``None``.
_DUMP_KW = {"by_alias": True, "mode": "json", "exclude_none": True}


def _wire_params(model: Any) -> dict[str, Any]:
    """Dump a typed SDK params/notification model to MCP-wire dict form."""
    return model.model_dump(**_DUMP_KW) if model is not None else {}


class HttpTransportError(TransportError):
    """Raised when the Streamable HTTP transport encounters an error."""


class HttpTransport(DownstreamTransport):
    """Drives a remote downstream MCP server over Streamable HTTP.

    Lifecycle mirrors :class:`StdioTransport`: :meth:`start` opens the HTTP
    session (installing the relay/notification callbacks), :meth:`initialize`
    performs the MCP handshake and starts the listen + health background
    tasks, requests are routed through :meth:`send_request` /
    :meth:`call_tool` / :meth:`list_tools`, and :meth:`stop` tears the
    session down, cancelling the background tasks and failing any pending
    relay bridges.
    """

    def __init__(self, config: HttpServerConfig, timeout: float | None = None):
        self.config = config
        self.timeout = timeout if timeout is not None else config.timeout
        self._session: ClientSession | None = None
        self._runner_task: asyncio.Task[None] | None = None
        self._stop_requested = asyncio.Event()
        self._initialized = False

        # Negotiated state (populated by initialize()).
        self._server_capabilities: dict[str, Any] = {}
        self._server_protocol_version: str | None = None
        self._server_info: dict[str, Any] = {}

        # Callbacks wired by the gateway before start().
        self._on_crash: CrashCallback | None = None
        self._on_notification: NotificationCallback | None = None
        self._on_request: RequestCallback | None = None

        # Server→client relay bridges: synthetic id -> future resolved by
        # send_response()/send_error_response().
        self._pending_relays: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._relay_seq = 0

        # subscriptions/listen state: whether the modern stream is usable, the
        # resource URIs the gateway has subscribed, and the background tasks.
        self._listen_supported: bool | None = None
        self._listen_uris: set[str] = set()
        self._listen_acked_uris: frozenset[str] = frozenset()
        self._listen_acked = asyncio.Event()
        self._listen_task: asyncio.Task[None] | None = None
        self._health_task: asyncio.Task[None] | None = None
        self._lost = False

        # Ping interval for the proactive health monitor.  Derived from the
        # configured timeout; tests may set a smaller value before start().
        self.health_interval: float = max(0.5, min(self.timeout / 3.0, 30.0))

    # -- Negotiated state -----------------------------------------------------

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def is_running(self) -> bool:
        return self._session is not None and not self._lost

    @property
    def server_capabilities(self) -> dict[str, Any]:
        return dict(self._server_capabilities)

    @property
    def server_protocol_version(self) -> str | None:
        return self._server_protocol_version

    @property
    def server_info(self) -> dict[str, Any]:
        return dict(self._server_info)

    # -- Callbacks ------------------------------------------------------------

    def set_crash_callback(self, callback: CrashCallback) -> None:
        """Register the callback fired when the connection is proactively
        detected as lost (health monitor or stream exception)."""
        self._on_crash = callback

    def set_notification_callback(self, callback: NotificationCallback) -> None:
        """Register the callback invoked for downstream-originated
        notifications: classic change/log frames and typed events translated
        from the ``subscriptions/listen`` stream."""
        self._on_notification = callback

    def set_request_callback(self, callback: RequestCallback) -> None:
        """Register the callback invoked for server→client requests
        (sampling/elicitation/roots), bridged from the SDK session's typed
        callbacks — legacy standalone requests and modern MRTR alike."""
        self._on_request = callback

    # -- Lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        """Open the Streamable HTTP session to the remote server.

        Builds an ``httpx`` client carrying the configured static headers and
        timeout, enters the SDK's ``streamable_http_client`` and
        ``ClientSession`` context managers (the session constructed with the
        relay/notification callbacks), and keeps them alive on an
        :class:`AsyncExitStack` until :meth:`stop`.
        """
        if self._session is not None:
            raise HttpTransportError(f"Transport '{self.name}' is already started")
        self._lost = False

        logger.info(
            "Opening Streamable HTTP session",
            extra={"server": self.name, "url": self.config.url},
        )

        # The SDK contexts are entered inside a dedicated runner task, never
        # the caller's task: the SDK's anyio task group cancels the task that
        # entered it when the connection fails, which would otherwise cancel
        # the gateway itself when one remote server dies.
        loop = asyncio.get_running_loop()
        ready: asyncio.Future[ClientSession] = loop.create_future()
        self._stop_requested = asyncio.Event()
        runner = asyncio.create_task(self._run_session(ready), name=f"http-session-{self.name}")
        self._runner_task = runner
        try:
            session = await asyncio.wait_for(asyncio.shield(ready), timeout=self.timeout + 5.0)
        except BaseException as exc:
            self._stop_requested.set()
            runner.cancel()
            with contextlib.suppress(BaseException):
                await runner
            self._runner_task = None
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise HttpTransportError(
                f"Failed to open HTTP session to '{self.name}' at {self.config.url}: {exc}"
            ) from exc

        self._session = session
        runner.add_done_callback(self._on_runner_done)
        logger.info("Opened Streamable HTTP session", extra={"server": self.name})

    async def _run_session(self, ready: asyncio.Future[ClientSession]) -> None:
        """Own the SDK client contexts for the session's whole lifetime.

        Enters ``streamable_http_client`` and ``ClientSession`` (with the
        relay/notification callbacks), hands the session back through
        *ready*, then parks until :meth:`stop` asks it to exit.  Any failure
        of the SDK's internal task group is confined to this task.
        """
        try:
            http_client = create_mcp_http_client(
                headers=dict(self.config.headers) or None,
                timeout=httpx2.Timeout(self.timeout),
            )
            async with streamable_http_client(self.config.url, http_client=http_client) as (
                read,
                write,
                *_,
            ):
                async with ClientSession(
                    read,
                    write,
                    read_timeout_seconds=self.timeout,
                    client_info=CLIENT_INFO,
                    sampling_callback=self._sdk_sampling,
                    elicitation_callback=self._sdk_elicitation,
                    list_roots_callback=self._sdk_list_roots,
                    logging_callback=self._sdk_logging,
                    message_handler=self._sdk_message,
                ) as session:
                    if not ready.done():
                        ready.set_result(session)
                    await self._stop_requested.wait()
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(exc if isinstance(exc, Exception) else RuntimeError(repr(exc)))
            if not isinstance(exc, (Exception, asyncio.CancelledError)):
                raise

    def _on_runner_done(self, task: asyncio.Task[None]) -> None:
        """The session runner exited: unexpected exits mean the connection died."""
        if self._stop_requested.is_set():
            return
        detail = "session runner exited"
        if not task.cancelled() and task.exception() is not None:
            detail = repr(task.exception())
        self._mark_connection_lost(reason=detail)

    async def stop(self) -> None:
        """Cancel background tasks, fail pending relay bridges, close the session."""
        for task in (self._listen_task, self._health_task):
            if task is not None:
                task.cancel()
        for task in (self._listen_task, self._health_task):
            if task is not None:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._listen_task = None
        self._health_task = None

        for fut in self._pending_relays.values():
            if not fut.done():
                fut.set_result({"error": {"code": -32603, "message": "HTTP transport stopped"}})
        self._pending_relays.clear()

        self._initialized = False
        self._session = None
        self._listen_supported = None
        self._listen_uris.clear()
        self._listen_acked = asyncio.Event()
        runner, self._runner_task = self._runner_task, None
        if runner is not None:
            self._stop_requested.set()
            try:
                await asyncio.wait_for(asyncio.shield(runner), timeout=10.0)
            except BaseException:
                runner.cancel()
                with contextlib.suppress(BaseException):
                    await runner
                logger.debug(
                    "HTTP session runner did not exit cleanly (ignored)",
                    extra={"server": self.name},
                )
        logger.info("Closed Streamable HTTP session", extra={"server": self.name})

    async def restart(self) -> None:
        """Close (if open), reopen, and re-perform the MCP handshake."""
        if self._session is not None:
            await self.stop()
        self._lost = False
        await self.start()
        await self.initialize()
        logger.info("Restarted Streamable HTTP session", extra={"server": self.name})

    async def initialize(self) -> dict[str, Any]:
        """Perform the MCP ``initialize`` handshake via the SDK session.

        After the handshake, the listen + health background tasks start (the
        listen task self-disables on downstreams that predate 2026-07-28).
        """
        session = self._require_session()
        if self._initialized:
            raise HttpTransportError(f"Server '{self.name}' is already initialized")

        try:
            result = await session.initialize()
        except Exception as exc:
            raise HttpTransportError(f"initialize failed for '{self.name}': {exc}") from exc

        data = result.model_dump(**_DUMP_KW)
        self._initialized = True
        self._server_capabilities = data.get("capabilities", {}) or {}
        self._server_protocol_version = data.get("protocolVersion")
        self._server_info = data.get("serverInfo", {}) or {}

        # Modern (2026-07-28) wires negotiate through the discovery request
        # rather than the legacy handshake; a downstream that predates it
        # keeps the legacy session (classic subscribe/notify paths).
        try:
            await session.discover()
        except Exception as exc:
            logger.debug(
                "Downstream did not complete server/discover; staying on the legacy wire",
                extra={"server": self.name, "error": str(exc)},
            )
        else:
            protocol = session.protocol_version
            caps = session.server_capabilities
            if protocol:
                self._server_protocol_version = protocol
            if caps is not None:
                try:
                    self._server_capabilities = caps.model_dump(**_DUMP_KW)
                except Exception:
                    pass

        logger.info(
            "Initialized MCP server (HTTP)",
            extra={
                "server": self.name,
                "serverInfo": self._server_info,
                "protocolVersion": self._server_protocol_version,
            },
        )

        self._listen_task = asyncio.create_task(
            self._listen_loop(), name=f"http-listen-{self.name}"
        )
        self._health_task = asyncio.create_task(
            self._health_loop(), name=f"http-health-{self.name}"
        )
        # Change events must be live once the handshake completes (as they
        # are over stdio), so wait — bounded — for the first listen ack or
        # for the legacy-era verdict.
        await self._wait_listen_era()
        return data

    # -- Server→client relay bridge -------------------------------------------

    async def _relay_to_gateway(
        self, method: str, params_model: Any, result_type: type[Any]
    ) -> Any:
        """Bridge one SDK server→client callback into the gateway's relay path.

        Registers a pending bridge under a synthetic request id, hands the
        wire-shaped params to the request callback, and returns the typed
        result (or :class:`types.ErrorData`) the SDK session sends downstream
        once :meth:`send_response` / :meth:`send_error_response` resolve it.
        """
        if self._on_request is None:
            return types.ErrorData(
                code=types.INVALID_REQUEST,
                message=f"Gateway has no request callback for '{self.name}'",
            )

        self._relay_seq += 1
        req_id = f"http-relay-{self._relay_seq}"
        params = _wire_params(params_model)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_relays[req_id] = future

        asyncio.create_task(self._dispatch_relay_request(req_id, method, params))

        wait = max(_RELAY_WAIT_FLOOR, self.timeout)
        try:
            outcome = await asyncio.wait_for(future, timeout=wait)
        except TimeoutError:
            return types.ErrorData(
                code=types.INTERNAL_ERROR,
                message=f"Gateway did not answer relayed '{method}' within {wait}s",
            )
        finally:
            self._pending_relays.pop(req_id, None)

        error = outcome.get("error")
        if error:
            return types.ErrorData(
                code=error.get("code", types.INTERNAL_ERROR),
                message=error.get("message", "relay error"),
            )
        try:
            return result_type.model_validate(outcome.get("result") or {})
        except Exception:
            logger.exception("Invalid relayed result for %r", method, extra={"server": self.name})
            return types.ErrorData(
                code=types.INTERNAL_ERROR,
                message=f"Relayed result for '{method}' failed validation",
            )

    async def _dispatch_relay_request(
        self, req_id: str, method: str, params: dict[str, Any]
    ) -> None:
        """Invoke the gateway's request callback; failures resolve as errors."""
        try:
            await self._on_request(self.name, req_id, method, params)  # type: ignore[misc]
        except Exception as exc:
            logger.exception(
                "Relay request callback failed",
                extra={"server": self.name, "method": method},
            )
            fut = self._pending_relays.get(req_id)
            if fut is not None and not fut.done():
                fut.set_result(
                    {"error": {"code": -32603, "message": f"relay callback failed: {exc}"}}
                )

    async def _sdk_sampling(self, context: Any, params: Any) -> Any:
        """SDK sampling callback → gateway relay bridge → typed result."""
        return await self._relay_to_gateway(
            "sampling/createMessage", params, types.CreateMessageResult
        )

    async def _sdk_elicitation(self, context: Any, params: Any) -> Any:
        """SDK elicitation callback → gateway relay bridge → typed result."""
        return await self._relay_to_gateway("elicitation/create", params, types.ElicitResult)

    async def _sdk_list_roots(self, context: Any) -> Any:
        """SDK roots callback → gateway relay bridge → typed result."""
        return await self._relay_to_gateway("roots/list", None, types.ListRootsResult)

    # -- Downstream notifications ---------------------------------------------

    async def _sdk_logging(self, params: Any) -> None:
        """SDK logging callback: surface notifications/message upstream."""
        await self._emit_notification("notifications/message", _wire_params(params))

    async def _sdk_message(self, message: Any) -> None:
        """SDK message handler: typed notifications (and stream exceptions).

        ``notifications/message`` is handled once, by the logging callback, so
        it is skipped here.  Transport-level ``Exception`` items mean the
        session dropped: mark the connection lost.
        """
        if isinstance(message, Exception):
            self._mark_connection_lost(reason=repr(message))
            return
        method = getattr(message, "method", None)
        if not isinstance(method, str) or method == "notifications/message":
            return
        if self._listen_supported and method in LISTEN_STREAM_METHODS:
            # The SDK tees stamped listen-stream frames to this handler as
            # well; the listen loop already translated them, so drop the tee
            # to avoid delivering every event twice.
            return
        params_model = getattr(message, "params", None)
        await self._emit_notification(method, _wire_params(params_model))

    async def _emit_notification(self, method: str, params: dict[str, Any]) -> None:
        """Forward one downstream notification to the gateway's callback."""
        if self._on_notification is None or self._session is None:
            return
        try:
            await self._on_notification(self.name, method, params)  # type: ignore[misc]
        except Exception:
            logger.exception(
                "Notification callback failed",
                extra={"server": self.name, "method": method},
            )

    # -- subscriptions/listen (SEP-2575) ----------------------------------------

    async def _listen_loop(self) -> None:
        """Keep a ``subscriptions/listen`` stream open and translate events.

        The stream covers all three list-changed events plus the resource URIs
        the gateway has subscribed; URI changes reopen the stream with the new
        filter.  Pre-2026-07-28 downstreams disable this loop (their change
        frames arrive as classic notifications through the message handler).
        """
        session = self._session
        if session is None:
            return
        while self._session is session and not self._lost:
            if self._listen_supported is False:
                return
            try:
                filter_uris = frozenset(self._listen_uris)
                async with listen(
                    session,
                    tools_list_changed=True,
                    prompts_list_changed=True,
                    resources_list_changed=True,
                    resource_subscriptions=sorted(filter_uris),
                ) as subscription:
                    # Entering returns once the server acknowledged the
                    # filter: from here on, events for these URIs flow.
                    self._listen_supported = True
                    self._listen_acked_uris = filter_uris
                    self._listen_acked.set()
                    async for event in subscription:
                        await self._deliver_listen_event(event)
            except ListenNotSupportedError:
                self._listen_supported = False
                self._listen_acked.set()  # unblock waiters; legacy path takes over
                logger.info(
                    "Downstream predates subscriptions/listen; using classic notifications",
                    extra={"server": self.name},
                )
                return
            except SubscriptionLost:
                logger.warning(
                    "subscriptions/listen stream lost; reopening",
                    extra={"server": self.name},
                )
                await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                raise
            except MCPError as exc:
                # Reopen raced a restart, or the server refused the filter;
                # back off rather than spinning.
                logger.warning(
                    "subscriptions/listen failed",
                    extra={"server": self.name, "error": str(exc)},
                )
                await asyncio.sleep(1.0)
            except Exception:
                logger.exception("Unexpected listen-loop error", extra={"server": self.name})
                await asyncio.sleep(1.0)

    async def _deliver_listen_event(self, event: Any) -> None:
        """Translate one typed listen event into the classic wire notification."""
        if isinstance(event, ToolsListChanged):
            await self._emit_notification("notifications/tools/list_changed", {})
        elif isinstance(event, PromptsListChanged):
            await self._emit_notification("notifications/prompts/list_changed", {})
        elif isinstance(event, ResourcesListChanged):
            await self._emit_notification("notifications/resources/list_changed", {})
        elif isinstance(event, ResourceUpdated):
            await self._emit_notification("notifications/resources/updated", {"uri": event.uri})

    async def _reopen_listen(self) -> None:
        """Restart the listen stream with the current URI filter and wait for
        the server's acknowledgment, so a subscribe/unsubscribe has taken
        effect when it returns (matching stdio's request/response semantics).
        """
        task = self._listen_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._listen_acked = asyncio.Event()
        self._listen_task = asyncio.create_task(
            self._listen_loop(), name=f"http-listen-{self.name}"
        )
        try:
            await asyncio.wait_for(self._listen_acked.wait(), timeout=self.timeout)
        except TimeoutError:
            raise HttpTransportError(
                f"subscriptions/listen on '{self.name}' was not acknowledged within {self.timeout}s"
            ) from None

    async def _wait_listen_era(self) -> None:
        """Wait until the first listen attempt decided the wire era."""
        if self._listen_supported is None:
            try:
                await asyncio.wait_for(self._listen_acked.wait(), timeout=self.timeout)
            except TimeoutError:
                pass

    async def _subscribe_uri(self, uri: str) -> dict[str, Any]:
        """Subscribe the gateway to *uri*, honoring the negotiated wire era."""
        session = self._require_session()
        await self._wait_listen_era()
        self._listen_uris.add(uri)
        if self._listen_supported is False:
            # Legacy downstream: send the classic request (deprecated only
            # on 2026-07-28 wires, which never take this branch).
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", MCPDeprecationWarning)
                await session.subscribe_resource(uri)
        else:
            await self._reopen_listen()
        return {}

    async def _unsubscribe_uri(self, uri: str) -> dict[str, Any]:
        """Unsubscribe the gateway from *uri*."""
        session = self._require_session()
        await self._wait_listen_era()
        self._listen_uris.discard(uri)
        if self._listen_supported is False:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", MCPDeprecationWarning)
                await session.unsubscribe_resource(uri)
        else:
            await self._reopen_listen()
        return {}

    # -- Proactive health ------------------------------------------------------

    async def _health_loop(self) -> None:
        """Ping the remote server; repeated failures fire the crash callback."""
        failures = 0
        while self._session is not None and not self._lost:
            await asyncio.sleep(self.health_interval)
            session = self._session
            if session is None or self._lost:
                return
            try:
                await asyncio.wait_for(session.send_ping(), timeout=self.timeout)
                failures = 0
            except asyncio.CancelledError:
                raise
            except MCPError:
                # A well-formed JSON-RPC error response still proves the
                # round trip is alive; modern wires drop `ping` outright
                # (health moved to tasks), so METHOD_NOT_FOUND is healthy.
                failures = 0
            except Exception as exc:
                failures += 1
                logger.warning(
                    "HTTP health ping failed",
                    extra={"server": self.name, "failures": failures, "error": str(exc)},
                )
                if failures >= _HEALTH_FAILURE_THRESHOLD:
                    self._mark_connection_lost(
                        reason=f"health ping failed {failures} time(s) consecutively"
                    )
                    return

    def _mark_connection_lost(self, reason: str) -> None:
        """Flag the session lost and fire the crash callback exactly once."""
        if self._lost:
            return
        self._lost = True
        logger.error(
            "HTTP connection lost",
            extra={"server": self.name, "reason": reason},
        )
        task = self._listen_task
        if task is not None and not task.done():
            task.cancel()
        callback = self._on_crash
        if callback is not None:
            asyncio.create_task(self._run_crash_callback(callback, reason))

    async def _run_crash_callback(self, callback: CrashCallback, reason: str) -> None:
        try:
            await callback(self.name, CONNECTION_LOST_CODE)
        except Exception:
            logger.exception("Crash callback failed", extra={"server": self.name, "reason": reason})

    # -- JSON-RPC send --------------------------------------------------------

    async def send_request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Dispatch a JSON-RPC request to the SDK session's typed method.

        The typed result is converted back to a plain MCP-wire dict so the
        gateway's registries and routing treat HTTP and stdio identically.
        A per-call ``timeout`` override is honored: it is plumbed into the
        SDK session's per-request read timeout for ``tools/call`` and
        enforced locally for the other typed calls; without an override the
        session read timeout configured at :meth:`start` applies.
        """
        session = self._require_session()
        params = params or {}
        try:
            if timeout is not None:
                return await asyncio.wait_for(
                    self._dispatch(session, method, params, timeout), timeout=timeout
                )
            return await self._dispatch(session, method, params, None)
        except HttpTransportError:
            raise
        except TimeoutError:
            raise HttpTransportError(
                f"Request '{method}' to '{self.name}' timed out after {timeout}s"
            ) from None
        except Exception as exc:
            raise HttpTransportError(f"Request '{method}' to '{self.name}' failed: {exc}") from exc

    async def _dispatch(
        self,
        session: ClientSession,
        method: str,
        params: dict[str, Any],
        timeout: float | None,
    ) -> dict[str, Any]:
        """Map a JSON-RPC method to the matching typed ``ClientSession`` call."""
        if method == "tools/list":
            return (await session.list_tools()).model_dump(**_DUMP_KW)
        if method == "tools/call":
            name, arguments = params["name"], params.get("arguments") or {}

            async def call(responses: Any, state: str | None) -> Any:
                return await session.call_tool(
                    name,
                    arguments,
                    read_timeout_seconds=timeout,
                    input_responses=responses,
                    request_state=state,
                    allow_input_required=True,
                )

            return (await self._drive_mrtr(session, call)).model_dump(**_DUMP_KW)
        if method == "resources/list":
            return (await session.list_resources()).model_dump(**_DUMP_KW)
        if method == "resources/templates/list":
            return (await session.list_resource_templates()).model_dump(**_DUMP_KW)
        if method == "resources/read":
            uri = params["uri"]

            async def read(responses: Any, state: str | None) -> Any:
                return await session.read_resource(
                    uri,
                    input_responses=responses,
                    request_state=state,
                    allow_input_required=True,
                )

            return (await self._drive_mrtr(session, read)).model_dump(**_DUMP_KW)
        if method == "resources/subscribe":
            return await self._subscribe_uri(params["uri"])
        if method == "resources/unsubscribe":
            return await self._unsubscribe_uri(params["uri"])
        if method == "prompts/list":
            return (await session.list_prompts()).model_dump(**_DUMP_KW)
        if method == "prompts/get":
            prompt_name, prompt_args = params["name"], params.get("arguments")

            async def get(responses: Any, state: str | None) -> Any:
                return await session.get_prompt(
                    prompt_name,
                    prompt_args,
                    input_responses=responses,
                    request_state=state,
                    allow_input_required=True,
                )

            return (await self._drive_mrtr(session, get)).model_dump(**_DUMP_KW)
        if method == "logging/setLevel":
            return (await session.set_logging_level(params["level"])).model_dump(**_DUMP_KW)
        if method == "completion/complete":
            return await self._complete(session, params)
        if method == "ping":
            return (await session.send_ping()).model_dump(**_DUMP_KW)
        raise HttpTransportError(f"HTTP transport does not support request method: {method}")

    async def _drive_mrtr(self, session: ClientSession, retry: Any) -> Any:
        """Resolve a 2026-07-28 Multi Round-Trip Request (SEP-2322).

        Calls *retry* (the original request) and, while the server answers
        with an ``InputRequiredResult``, fulfils each embedded input request
        through the session's callback table — the same sampling/elicitation/
        roots callbacks that bridge into the gateway's capability-gated relay
        — then retries with the collected ``input_responses`` and the echoed
        opaque ``request_state``.  A refused input (the gateway answered with
        an error) aborts the loop as an :class:`MCPError`.
        """
        first = await retry(None, None)
        if not isinstance(first, types.InputRequiredResult):
            return first

        async def dispatch(key: str, request: Any) -> Any:
            params = getattr(request, "params", None)
            ctx = ClientRequestContext(
                session=session,
                request_id=key,
                meta=getattr(params, "meta", None) if params is not None else None,
            )
            return await session.dispatch_input_request(ctx, request)

        return await run_input_required_driver(first, dispatch=dispatch, retry=retry)

    async def _complete(self, session: ClientSession, params: dict[str, Any]) -> dict[str, Any]:
        """Translate a raw ``completion/complete`` params dict to the typed call."""
        ref = params.get("ref") or {}
        ref_type = ref.get("type")
        if ref_type == "ref/prompt":
            typed_ref: Any = types.PromptReference(type="ref/prompt", name=ref.get("name", ""))
        elif ref_type == "ref/resource":
            typed_ref = types.ResourceTemplateReference(type="ref/resource", uri=ref.get("uri", ""))
        else:
            raise HttpTransportError(f"Unsupported completion ref type: {ref_type!r}")
        argument = params.get("argument") or {}
        context = params.get("context") or {}
        context_arguments = context.get("arguments") if isinstance(context, dict) else None
        res = await session.complete(typed_ref, argument, context_arguments)
        return res.model_dump(**_DUMP_KW)

    async def send_notification(self, method: str, params: dict[str, Any] | None = None) -> None:
        """Notifications toward the server are not used on this path.

        The gateway does not send client→server notifications to downstreams
        beyond the initialize handshake (which the SDK session performs
        internally), so this is a no-op logged for visibility.
        """
        logger.debug(
            "Ignoring outbound notification on HTTP transport",
            extra={"server": self.name, "method": method},
        )

    async def send_response(self, request_id: int | str, result: dict[str, Any]) -> None:
        """Answer a server→client request previously surfaced to the gateway.

        Resolves the pending relay bridge for *request_id* with *result*; the
        SDK session then carries the answer downstream — as a standalone
        response on legacy wires, or embedded in the tool result's MRTR flow
        on 2026-07-28.
        """
        future = self._pending_relays.get(str(request_id))
        if future is None or future.done():
            raise HttpTransportError(
                f"No pending HTTP relay request for id {request_id!r} on '{self.name}'"
            )
        future.set_result({"result": result})

    async def send_error_response(self, request_id: int | str, code: int, message: str) -> None:
        """Answer a relayed server→client request with an error."""
        future = self._pending_relays.get(str(request_id))
        if future is None or future.done():
            raise HttpTransportError(
                f"No pending HTTP relay request for id {request_id!r} on '{self.name}'"
            )
        future.set_result({"error": {"code": code, "message": message}})

    # -- Convenience MCP methods ----------------------------------------------

    async def list_tools(self) -> list[dict[str, Any]]:
        result = await self.send_request("tools/list", {})
        return result.get("tools", [])

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.send_request("tools/call", {"name": name, "arguments": arguments or {}})

    # -- Helpers --------------------------------------------------------------

    def _require_session(self) -> ClientSession:
        if self._session is None or self._lost:
            raise HttpTransportError(f"Transport '{self.name}' is not started")
        return self._session
