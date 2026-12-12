# Changelog

All notable development milestones for Baldr (mcp-baldr) are recorded here,
organized by the build phase in which they landed. The project is
pre-1.0; versions will be tagged as the API stabilizes.

## Phase 10.1 — Operator guide, JSON-RPC console, input robustness

Docs: the two guides now have distinct jobs. `docs/ONBOARDING.md` is for
**running** Baldr; `docs/LEARNING.md` is for **understanding** it. They link
to each other instead of repeating each other.

- `docs/ONBOARDING.md` rewritten as an operator guide with 12 labs: smoke
  test, a reusable `check.jsonl` config check, reading config errors, startup
  failures and `enabled: false`, a remote HTTP server with auth headers, losing
  a remote server, stdio crash recovery, timeouts, logs (`jq` recipes and the
  messages worth alerting on), connecting an AI client (absolute paths), real
  third-party servers, and containers. The traffic-runner lab moved out to
  the Learning Guide. Every lab except the container one was run and its
  expected output copied from the run (Docker was not available)
- `docs/LEARNING.md` gained section 3, "Drive the gateway by hand (JSON-RPC
  console)": five exercises covering requests vs. notifications vs.
  responses, namespaced routing, protocol errors vs. tool errors, messages
  that get no reply, and replies matched by `id` rather than order. It uses
  the new `examples/console_config.yaml` (same tools as
  `gateway_config.yaml`, plus a slow server, with quiet logs). The traffic
  runner is now section 4
- Corrected docs that said header values are "redacted in `--learn` output".
  Headers are never printed at all; the README, ONBOARDING, and the
  `HttpServerConfig` docstring now say so, and that values remain plain text
  in the config file. Verified for `headers` and `env` at `DEBUG` log level;
  `args` *are* logged, so ONBOARDING warns against putting secrets there
- README: the Claude Desktop example now warns that relative server paths in
  the config fail when a client launches Baldr; new **Operator experience**
  roadmap item listing the gaps the labs exposed (`${VAR}` substitution, a
  `--check` flag, clean startup errors, HTTP reconnect, restart-budget reset,
  runtime status, container image limits)

Gateway fixes found while writing the console exercises:

- **A JSON array or scalar on stdin crashed the gateway**
  (`AttributeError: 'list' object has no attribute 'get'`). A JSON-RPC batch
  now gets `-32600 Batch requests are not supported` (MCP removed batching in
  2025-06-18), any other non-object gets `-32600 Message must be a JSON
  object`, and the gateway keeps serving
- **A response object pasted into stdin got an error reply**
  (`-32601 Method not found: `). JSON-RPC forbids replying to a response; such
  messages are now dropped with a `WARNING` log. A message with an `id` but no
  `method`, `result`, or `error` now gets `-32600 Request is missing
  'method'`
- **Every client request was traced twice under `--learn`.** This was a
  regression from Phase 9.3, which moved request handling into per-request
  tasks but left the old trace call in `_serve`. Requests are traced once
  again
- New regression test `test_non_object_and_stray_messages_do_not_crash`
  drives a real gateway subprocess through all of the above

Fixture fixes:

- `examples/mock_server.py`: `add`/`multiply` with non-integer arguments
  crashed the mock (`"two" + 3` raised `TypeError`, killing the subprocess),
  or returned nonsense (`"six" * 7` → `"sixsix…"`). They now return a tool
  error (`isError: true`) as their `inputSchema` implies
- `examples/slow_server.py`: `tools/call` returned an empty `{}` instead of a
  tool result; it now returns `done after <N>s`

## Phase 10 — Streamable HTTP: parity with stdio

HTTP downstreams now support the same capability surface as stdio ones.
`mcp_baldr/transports/http.py` was rebuilt on SDK primitives (verified against
the installed `mcp` 2.3.0), with no new dependencies:

- **Protocol negotiation**: after the legacy `initialize` handshake (which
  only negotiates up to `2025-11-25`), the transport sends `server/discover`.
  A downstream that answers is recorded at `2026-07-28` with its modern
  capabilities. One that doesn't stays on the legacy session and its classic
  paths. `docs/LEARNING.md`'s version-negotiation case study was rewritten to
  match
- **Server→client requests (sampling / elicitation / roots)**: the SDK session
  is built with sampling/elicitation/list-roots callbacks. Each callback
  bridges into the gateway's existing request callback under a synthetic
  `http-relay-N` id, and `send_response` / `send_error_response` (previously
  hard errors over HTTP) resolve the bridge. On 2026-07-28 wires the
  transport drives the Multi Round-Trip Request loop (SEP-2322) for
  `tools/call`, `prompts/get`, and `resources/read`: it fulfils embedded
  `InputRequiredResult.input_requests` through those callbacks and retries
  with `input_responses` and the echoed `request_state`. The gateway's
  capability gating is shared verbatim with stdio. A refused input aborts the
  round trip, so the call fails with the gateway's refusal rather than
  returning a fabricated answer
- **Change events**: on 2026-07-28 downstreams a `subscriptions/listen`
  stream (SEP-2575) carries tools/prompts/resources `list_changed` plus the
  subscribed resource URIs. Events are translated into the classic
  notifications the gateway already handles, and the SDK's duplicate tee of
  stamped frames is dropped. `resources/subscribe`/`unsubscribe` reopen the
  stream with the new filter and return only once the server acknowledges
  it, and `initialize` waits for the first ack, so events are live as soon as
  the call returns. Legacy downstreams use classic `resources/subscribe` and
  notifications
- **Log forwarding**: downstream `notifications/message` is surfaced through
  the notification callback, so the gateway redacts and server-tags it as
  with stdio. 2026-07-28 deprecates this notification (SEP-2577), so modern
  servers may legitimately not send it
- **Proactive health detection**: a background ping monitor runs, and two
  consecutive failures, or the SDK reporting a transport exception, fire the
  crash callback with `CONNECTION_LOST_CODE`. The gateway then unregisters the
  server's items and marks it unhealthy, exactly as for a crashed stdio
  subprocess. A JSON-RPC error answer (2026-07-28 drops `ping`) counts as
  alive
- **Per-request timeout override**: `send_request(timeout=...)` is plumbed
  into the SDK's per-request read timeout for `tools/call` (including every
  MRTR round) and enforced locally for the other calls. It was previously
  accepted but ignored
- **Bug fix — one dead remote server could cancel the gateway**: the SDK's
  `streamable_http_client` anyio task group cancels the task that entered it
  when the connection fails. `start()` used to enter it in the caller's task,
  so losing a remote server cancelled the gateway's own startup/serving
  task. The SDK contexts are now owned by a dedicated per-server session
  runner task. A failure stays confined there and becomes a connection-lost
  signal instead
- `examples/http_mock_server.py` gained affordance tools mirroring the stdio
  full mock: `server_request` (returns an `InputRequiredResult`, reads
  `ctx.input_responses` on retry), `emit_resource_update`,
  `emit_list_changed`, `emit_log_message`, and `slow_add`. It also serves
  `subscriptions/listen` through `MCPServer`'s in-memory bus
- Tests: `tests/test_http_transport.py` grew from 12 to 22 live tests,
  covering the MRTR relay round trip plus refusal, gateway-level relay
  capability gating, subscription gating, namespaced `resources/updated`
  forwarding, `list_changed`, log redaction, per-call timeout, proactive
  health (transport and gateway unregistering), and legacy-era fallback.
  `HttpMockServer.stop(kill=True)` simulates a remote that vanishes without a
  graceful shutdown
- Verified end to end with the real CLI (`mcp-baldr examples/http_config.yaml`
  driven by a pipe client advertising `sampling`): MRTR sampling relayed
  through a `gw-1` client request, a namespaced `resources/updated` and
  `tools/list_changed` forwarded, and stdio unaffected
- Docs: README capability note, an HTTP parity table, and a trimmed Roadmap
  entry; `docs/LEARNING.md` version-negotiation case study;
  `examples/http_config.yaml` header; `transports/base.py` docstring

Still not supported (README Roadmap): OAuth and other auth beyond static
headers, and servers that only speak the legacy HTTP+SSE transport. Known test gap: the
legacy-era test covers the `server/discover` fallback and request/response
traffic only. The legacy `resources/subscribe` path and legacy standalone
server→client requests have no live test, because the mock's `MCPServer`
registers no `resources/subscribe` handler and rejects `InputRequiredResult`
on legacy wires. Those branches call the SDK's documented legacy APIs but
are unverified against a live legacy server.

## Phase 9.3 — Traffic-init: subscriptions, pagination, relay scenarios

- **Gateway fix surfaced by the new `relay` scenario:** `_serve` handled
  client messages strictly sequentially, so while a slow request (e.g. a
  network-bound `tools/call`) was awaited, the stdin read loop stopped
  consuming input — the client's answer to a gateway→client relay request
  (`sampling/createMessage` etc.) sat unread, the relay future never
  resolved, and the downstream timed out. In practice this deadlocked every
  real-client sampling/elicitation/roots relay that overlapped any in-flight
  request; the integration tests never caught it because they simulated the
  client by monkeypatching `_send_request` instead of answering over stdio.
  Client requests are now handled in per-request asyncio tasks so the read
  loop keeps running (relay responses resolve immediately, notifications and
  further requests interleave; responses carry their own ids, so
  out-of-order completion is harmless), and `_serve` awaits in-flight
  handlers briefly at shutdown before cancelling them. Verified over real
  stdio with a standalone probe in both learning modes and via the `relay`
  scenario end to end
- `scripts/learn_traffic_init.py` gained three scenarios (auto mode uses the
  capability-complete mock; explicit configs run them with per-step skip
  narration when a capability is missing):
  - `subscriptions`: `resources/subscribe` twice against the same URI to show
    the gateway's per-(server, URI) downstream dedup (one downstream subscribe
    in the trace); a downstream `notifications/resources/updated` captured
    upstream with its URI translated back to the namespaced form; an update
    for an unsubscribed URI verified to be *dropped*, not forwarded;
    `resources/unsubscribe` followed by another update that stays silent;
    a downstream `notifications/tools/list_changed` awaited upstream after
    the gateway re-discovers and refreshes its registries; and
    `logging/setLevel` → a forwarded, server-tagged, redacted
    `notifications/message`
  - `pagination`: page-by-page walks of aggregated `tools/list`,
    `resources/list`, and `prompts/list` using the returned `nextCursor`
    chain, with the cursor's opaque surface shown and (for learning only)
    its decoded `after` id peeked at, plus the invalid-params JSON-RPC error
    earned by a tampered cursor. Auto mode sets `pagination.page_size: 2` so
    the aggregate splits into several pages; single-page explicit configs
    get a narrated explanation instead
  - `relay`: the script's client advertises `sampling` and `roots` (and
    deliberately not `elicitation`) in its `initialize`; downstream
    `sampling/createMessage` and `roots/list` requests are relayed to the
    client — which now really answers the gateway's `gw-*` requests — and the
    full round trip returns as the `server_request` tool result, while an
    `elicitation/create` relay is honestly refused with method-not-found
    because the capability was never advertised
- The script's mock client was rebuilt around a background stdout reader: it
  resolves responses to futures (unchanged request semantics), records and
  narrates gateway notifications, awaits specific notifications (used for
  `resources/updated`, `list_changed`, and `notifications/message`), and
  auto-answers gateway→client requests through installable handlers — so
  traffic now flows both directions, not only while a response is pending
- The handshake narration now also lists the client-advertised capabilities
  when a scenario passes any
- Docs kept in sync: `docs/LEARNING.md` (scenario table, pagination
  page-size note, deferred list) and the README Roadmap entry now list the
  three new scenarios as shipped, leaving `multi`, `all`, and the crash probe
  as the remaining ones. The roadmap also gained a new workstream (placed
  between downstream fault isolation and the traffic-init scenarios) for
  subprocess-level regression coverage of the relay round trip, request
  interleaving, and non-pipe stdin bridging

## Phase 9.2 — HTTP example: runnable config + clean config errors

- Fixed `mcp-baldr examples/http_mock_server.py` failing with a raw traceback:
  the script is a *downstream* Streamable HTTP MCP server, not a gateway
  config, but passing it to the CLI only surfaced an unhandled
  `ConfigError`. `main()` now reports config problems as a one-line
  `error: ...` (exit code 2), and adds a hint when the config path ends in
  `.py` explaining how to run a server script separately and point a gateway
  YAML at it; the loader also wraps unreadable files into `ConfigError`
- Added `examples/http_config.yaml` — the missing runnable HTTP example: a
  stdio mock plus a `type: http` entry targeting the HTTP mock's
  `http://127.0.0.1:9000/mcp` endpoint, with a header documenting the
  two-terminal flow (start the mock, then the gateway) and the resulting
  namespaced items (`http_mock__echo`, `http_mock__greeting`,
  `baldr+http_mock://` resource URIs). `examples/http_mock_server.py`'s
  docstring now documents that same flow
- `mcp_baldr.config` now re-exports `ConfigError`

## Phase 9.1 — Real-servers example: environment fixes

- Fixed `examples/real_servers_config.yaml` failing at gateway startup: the
  `time` and `fetch` entries launched `python3`, which resolved to the system
  interpreter that has no `mcp_server_time`/`mcp_server_fetch`, so the `time`
  subprocess died instantly (`No module named mcp_server_time`) and — since
  any enabled downstream failing to start aborts the gateway — the whole run
  failed. Both entries now launch `.venv/bin/python` (relative to the
  repository root, like the mock path), so they work without venv activation
- Added an `examples` optional-dependency group
  (`pip install -e ".[examples]"`) installing `mcp-server-time` and
  `mcp-server-fetch`, and documented it in the README and the config header
- Fixed the gateway crashing with
  `ValueError: Pipe transport is for pipes/sockets only.` when stdin was
  anything other than a pipe or socket — a regular file
  (`mcp-baldr cfg < requests.jsonl`) or an interactive terminal. Such streams
  are now bridged into the asyncio stdin reader by a daemon thread, so the
  serving loop behaves exactly as it does for pipe-backed stdin (EOF ends it)
- Verified end to end from an unactivated environment: gateway startup
  reports ready with `mock_a`, `time`, `fetch`, `memory` (15 tools, 1
  resource, 1 prompt), a real `time__get_current_time` call, knowledge-graph
  `memory__create_entities`/`read_graph` calls, and the `prompts` traffic
  scenario against the same config

## Phase 9 — Learning Lab: Traffic Scenarios

- Fixed `scripts/learn_traffic_init.py` discarding the gateway's `--learn` trace:
  the spawned gateway's stderr pipe was never read, so only the script's own
  narration was visible. The trace is now forwarded to stderr (so
  `2>trace.log` captures both) and the pipe is drained continuously, which
  also removes a latent hang when the trace exceeded the pipe buffer
- The gateway is always started with `--learn`, so traffic-init works with
  configs that have no `learning` block
- `--scenario`: `basics` (default, unchanged flow), `resources`, `prompts`,
  `errors`. Non-basics scenarios use `full_mock_server.py`; `errors` adds the
  enhanced mock for a tool-level `isError` example. Steps a config can't
  support are skipped with an explanation
- `docs/LEARNING.md` corrected: a stdio gateway can't be attached to from
  another process; removed a Claude Desktop example that passed `2>` as a
  literal argument (the gateway exited with `unrecognized arguments`) in favor
  of a working `sh -c` wrapper; documented the scenarios

- `examples/real_servers_config.yaml`: real, key-less reference servers (`time`,
  `fetch`, `memory`) alongside a mock, each verified through the gateway
  (real timezone conversion, a real `example.com` fetch, a knowledge-graph
  resource). The `everything` reference server is included disabled because it
  needs Node.js 20+ (it crashes on Node 18)
- The `prompts` traffic scenario now sends a valid URL for URL-like arguments
  and narrates a rejected `prompts/get` instead of aborting, so it works
  against real servers that validate their inputs
- `scripts/learn_traffic_init.py`: a response taking longer than the client's
  30s read window is now narrated as a transport error explaining the likely
  cause (slow network-bound server / cold npx start) instead of an empty
  "Unexpected error", and the script still finishes cleanly
- `examples/real_servers_config.yaml`: the `fetch` entry raises its response
  timeout to 60s — its `tools/call`/`prompts/get` perform real HTTP and can
  outlast the 30s default

Deferred (tracked in the README Roadmap):

- Downstream fault isolation: one enabled downstream that fails to start
  currently aborts the whole gateway; a single response over ~64 KiB kills a
  server's reader permanently (a bug); the stderr buffer and notification
  tasks are unbounded. Planned work and open decisions are in the README
  Roadmap
- Scenarios: `multi` (stdio + HTTP side by side with version negotiation
  visible), `all`, and a downstream-crash probe for `errors`. The
  `subscriptions`, `pagination`, and `relay` scenarios have since shipped
  (see Phase 9.3)

## Phase 8 — Downstream Streamable HTTP Transport

Baldr can now aggregate **remote** MCP servers over the MCP 2026-07-28
Streamable HTTP binding, alongside local stdio subprocesses. The stdio path
and `--learn` educational mode are unchanged.

- `DownstreamTransport` interface extracted; `StdioTransport` implements it and
  the gateway now depends on the interface, not a concrete transport
- Config is a discriminated union on `type`: `stdio` (default, so existing
  configs are untouched) or `http` (`HttpServerConfig` with `url` + static
  `headers` for auth)
- `HttpTransport` built on the SDK's `mcp.client.streamable_http` +
  `ClientSession` (no new top-level dependency); proxies tools, resources,
  prompts, completion, logging, and ping
- The configured `timeout` is honored (HTTP client timeout + SDK session read
  timeout), so a slow/unreachable server fails fast instead of hanging
- `examples/http_mock_server.py` — a real Streamable HTTP mock server
  (`MCPServer`) for honest end-to-end tests
- HTTP transport unit + gateway-with-HTTP-downstream integration tests; mixed
  stdio+http aggregation verified

Deferred for the HTTP path (tracked in the README Roadmap), not regressions —
these exist and work on the stdio transport. All except OAuth and legacy
HTTP+SSE have since shipped (see Phase 10):

- Server→client requests (sampling / elicitation / roots), which 2026-07-28
  carries via Multi Round-Trip Requests (MRTR, SEP-2322) rather than standalone
  requests
- Live change notifications via a `subscriptions/listen` long-lived SSE stream
- Authentication beyond static headers (e.g. OAuth)
- Backward compatibility with the legacy HTTP+SSE transport and the
  2025-03-26…2025-11-25 Streamable HTTP revisions (session-id, standalone GET
  SSE, resumable streams)
- Proactive connection-health detection: a crashed/unreachable HTTP downstream
  is caught reactively on the next request, not auto-unregistered via a health
  monitor the way a crashed stdio subprocess is
- Per-request timeout override (the configured `timeout` applies session-wide;
  a per-call override is accepted but not yet plumbed through the SDK session)

Also on the roadmap: an **upstream** Streamable HTTP transport (AI clients
connecting to Baldr over HTTP; today Baldr's upstream interface is stdio only).

## Phase 7 — Full MCP Protocol Support

- Capability negotiation + honest upstream capability aggregate (`CapabilityRegistry`)
- Unified request router replacing the ad-hoc method ladder
- Resource aggregation with reversible, collision-safe namespaced URIs
- Prompt aggregation (`server__prompt` namespacing)
- Notifications + resource subscriptions (dedup, translation, crash cleanup)
- Completion routing (prompt-ref + resource-ref) and logging fan-out with redaction
- Server→client relaying (sampling/elicitation/roots), capability-gated, never auto-approved
- ping, progress/cancellation passthrough
- Opaque, stable cursor pagination across downstreams
- Full-protocol integration test + honest capability matrix in the Learning Lab

## Phase 6 — Live Endpoint Testing & Traffic Initiation

- `learning_network_config.yaml` with local mock + live Brave Search servers
- `learn_traffic_init.py` with auto-detection of `BRAVE_API_KEY`
- Offline fallback with educational text blocks (no stack traces)
- Packet journey visualization on stderr
- Graceful error handling for missing npx, invalid keys, or network failures

## Phase 5 — Educational Harness & Visual Inspection

- `ProtocolInspector` module with tree-formatted stderr traces
- `LearningConfig` with `learning_mode` and `verbose_handshake` fields
- `--learn` CLI flag to force-enable inspection from the command line
- Non-destructive: all output to stderr, stdout protocol stream untouched
- Global try/except wrapping for silent failure on unexpected errors

## Phase 4 — Testing & Example Sandbox

- Tests across config, transport, registry, multi-server, resiliency, edge cases
- Shared test fixtures in `conftest.py`
- Example client script demonstrating real gateway usage
- Dockerfile for containerized deployment
- GitHub Actions CI (lint + test on push/PR)
- Ruff linting and formatting
- `.gitignore`, `LICENSE`, example configs

## Phase 3 — Lifecycle Management & Resiliency

- Process monitoring: detect unexpected subprocess crashes, reject in-flight requests
- Auto-restart: configurable per server, with max restart limit and tool re-discovery
- Clean shutdown on SIGINT/SIGTERM using `asyncio.StreamReader` for clean stdin cancellation
- Configurable per-server request timeouts (with per-request override)
- Full test coverage for crash recovery, restart, signal handling, and timeouts

## Phase 2 — Multi-Server Registry & Namespace Router

- Extended registry to load multiple `stdio` servers from YAML config
- Namespace prefixing for tool schemas (`server__tool`)
- Automatic request routing back to the correct subprocess based on prefix
- Gateway acts as MCP server on stdin/stdout for AI clients
- Namespace collision handling (same tool name on different servers)
- Full test coverage for registry routing and multi-server integration

## Phase 1 — Subprocess Stdio Bridge & Config Loader

- Project structure with `gateway/`, `registry/`, `transports/`, `config/`, `tests/`
- `gateway_config.yaml` parser using Pydantic for validation
- `StdioTransport` adapter: spawn subprocess, proxy JSON-RPC, initialize handshake
- End-to-end tool discovery (`tools/list`) and execution (`tools/call`) with mock server
- Structured JSON logging for all requests and responses
- Unit and integration tests with pytest
