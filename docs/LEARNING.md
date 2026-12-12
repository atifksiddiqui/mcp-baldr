# Baldr MCP Gateway — Learning Guide

Baldr is also a place to **learn the Model Context Protocol (MCP) by watching it work**. This guide covers three complementary tools for studying the protocol — a structured curriculum, a live traffic inspector, and a traffic generator — none of which disrupt the gateway's real stdio transport.

This guide is about **understanding** MCP and Baldr's internals. To **run** Baldr for a team (writing configs, handling failures, logs, connecting AI clients), use the [Onboarding Guide](ONBOARDING.md). For installation and the configuration reference, see the [README](../README.md).

## Four ways to learn with Baldr

| I want to… | Use | Command |
|------------|-----|---------|
| **Study** MCP concepts at my own pace (lessons, capability matrix) | Learning Lab + `learn.py` viewer (section 1) | `python scripts/learn.py lessons` |
| **Watch** the real protocol trace of a client talking to the gateway | stderr inspector, `--learn` (section 2) | `mcp-baldr <config> --learn 2>trace.log`, started by your client |
| **Type** requests myself and see what each one does | JSON-RPC console (section 3) | `mcp-baldr examples/console_config.yaml --learn` |
| **Generate** scripted traffic for a specific feature | Traffic runner (section 4) | `python scripts/learn_traffic_init.py --scenario <name>` |

A good path for a newcomer: read a couple of lessons, work through the console exercises, then run the traffic-runner scenarios for the features you care about.

One thing to know up front: `--learn` only produces output while something is *talking to* the gateway. A stdio gateway reads requests from the process that launched it. Run `mcp-baldr --learn` in a terminal and that process is you: type JSON-RPC requests and the trace appears (section 3). A separate script cannot attach to an already-running gateway; the traffic runner launches its own (section 4).

All three are strictly non-destructive to the protocol: every byte of educational output goes to **stderr**, so the gateway's `stdout` JSON-RPC stream stays a clean pipe that AI clients (Claude Desktop, Cursor, etc.) are never disturbed by.

---

## 1. The Learning Lab & `learn.py` viewer

Baldr ships a structured educational layer in the `mcp_baldr.learning` package. It serves lesson content as data (so any UI can render it) and, when the gateway is running with learning mode on, captures real protocol activity as sanitized, queryable events. Today it is consumed by the `scripts/learn.py` terminal viewer.

### Curriculum

The **MCP Fundamentals** module contains four lessons, each available at three depth levels (`beginner`, `intermediate`, `advanced`):

| Lesson id | Topic |
|-----------|-------|
| `fundamentals.what-is-mcp` | What MCP is and the client/server/host model |
| `fundamentals.json-rpc` | The JSON-RPC 2.0 message shapes MCP is built on |
| `fundamentals.initialization` | The `initialize` handshake and capability negotiation |
| `fundamentals.aggregation` | How Baldr namespaces and routes across many servers |

Each lesson cites **real source files** in this repo, so you can read the explanation and then jump straight to the code that implements it.

### Viewer commands

| Command | Purpose |
|---------|---------|
| `python scripts/learn.py lessons` | List all lessons (`✓` marks completed) |
| `python scripts/learn.py lesson <id> [--level L]` | Show one lesson at a chosen depth |
| `python scripts/learn.py capabilities` | Show the honest capability-support matrix |
| `python scripts/learn.py progress` | Show your learning progress |
| `python scripts/learn.py complete <id>` | Mark a lesson complete |

```bash
# e.g. read the aggregation lesson at full depth
python scripts/learn.py lesson fundamentals.aggregation --level advanced
```

Progress is stored at `~/.mcp_baldr_learning_progress.json`, completely separate from any gateway operational data.

### Honest capability labeling

The curriculum never overclaims. A method is labeled **implemented** only when the gateway truly serves it — `initialize`, `ping`, `tools/*`, `resources/*` (including subscribe/unsubscribe), `prompts/*`, `completion/complete`, and `logging/setLevel`.

Server→client requests (`sampling/createMessage`, `elicitation/create`, `roots/list`) are labeled **partial**: the gateway only *relays* them to the upstream client, gated on the client's advertised capability — it is a conduit, not a provider, and never auto-approves. Notifications are **partial** too: recognized ones are handled or forwarded, unrecognized ones are intentionally dropped rather than blindly relayed. Unknown methods default to **not implemented**.

---

## 2. Live protocol inspection (`--learn`)

Run the gateway with `--learn` (or set `learning.learning_mode: true` in config) and it prints richly formatted, tree-like traces of every JSON-RPC message to **stderr** — handshakes, `tools/list` aggregation, namespace resolution, downstream communication, and errors — as they happen.

```bash
mcp-baldr gateway_config.yaml --learn
```

A trace only appears while a client is sending the gateway requests, so this command on its own just waits for input. See [Getting a trace of your own gateway](#getting-a-trace-of-your-own-gateway) below for three ways to supply that traffic.

### What a trace looks like

Here is a real excerpt (colors are shown only on a TTY; piping to a file yields plain text). This is the journey of a single `tools/call` for `mock_a__echo` — note how the gateway resolves the namespaced name, forwards the *original* name downstream, and relays the result back:

```
┌─ [AI CLIENT ──► GATEWAY]  tools/call  (id=3) ─────────────────────────
├───────────────────────────────────────────────────────────────────────
│ params:
│   name: "mock_a__echo"
│   arguments:
│     text: "hello from a trace"
└───────────────────────────────────────────────────────────────────────
┌─ [GATEWAY]  Namespace Resolution ─────────────────────────────────────
├───────────────────────────────────────────────────────────────────────
│ requested: 'mock_a__echo'
│   └─► server: 'mock_a'   tool: 'echo'
└───────────────────────────────────────────────────────────────────────
┌─ [GATEWAY ──► mock_a]  tools/call ────────────────────────────────────
├───────────────────────────────────────────────────────────────────────
│ name: "echo"
│ arguments:
│   text: "hello from a trace"
└───────────────────────────────────────────────────────────────────────
┌─ [mock_a ──► GATEWAY]  tools/call result ─────────────────────────────
├───────────────────────────────────────────────────────────────────────
│ content:
│   [0]:
│     type: "text"
│     text: "hello from a trace"
│ isError: false
└───────────────────────────────────────────────────────────────────────
┌─ [GATEWAY ──► AI CLIENT]  tools/call result  (id=3) ──────────────────
├───────────────────────────────────────────────────────────────────────
│ content:
│   [0]:
│     type: "text"
│     text: "hello from a trace"
│ isError: false
└───────────────────────────────────────────────────────────────────────
```

The direction label in each box header (`AI CLIENT ──► GATEWAY`, `GATEWAY ──► mock_a`, etc.) makes the four hops of the round trip explicit. Earlier in the same session you would also see `[GATEWAY READY]`, the `initialize` handshake, and the full `tools/list` aggregation.

### Real-world case study: version negotiation in action

When you inspect an `initialize` handshake with `--learn` — or run the HTTP test fixtures — you may notice an apparent mismatch between the version Baldr proposes and the version that comes back:

```
┌─ [GATEWAY ──► downstream]  initialize  ───────────────────────────────
│ protocolVersion: "2026-07-28"     ← Baldr proposes its latest
└───────────────────────────────────────────────────────────────────────
┌─ [downstream ──► GATEWAY]  initialize result  ────────────────────────
│ protocolVersion: "2025-11-25"     ← the server replies with its baseline
└───────────────────────────────────────────────────────────────────────
```

**Why this happens.** This is MCP version negotiation working as designed. The classic `initialize` handshake only negotiates the pre-2026 revisions, so a server answers it with its handshake baseline (`2025-11-25`) even when it also speaks `2026-07-28`. The 2026-07-28 revision negotiates through a separate `server/discover` request instead.

**What Baldr does about it.** For Streamable HTTP downstreams, Baldr sends `server/discover` right after the handshake. If the server answers, Baldr records `2026-07-28` (`transport.server_protocol_version`) and uses the modern features of that revision: `subscriptions/listen` streams for change events and Multi Round-Trip Requests for sampling/elicitation/roots. If the server does not support discovery, Baldr keeps the `2025-11-25` session and uses the classic paths (`resources/subscribe`, change notifications, standalone server→client requests). Stdio downstreams stay on the handshake version they negotiate.

The takeaway: version negotiation is **per-downstream and server-chosen**. Each server's negotiated version is captured independently in the capability registry, and Baldr adapts its wire behavior to it. Clients never see the difference: the gateway translates both eras into the same upstream messages.

### Configuration

```yaml
learning:
  learning_mode: true        # Enable protocol inspection (default: false)
  verbose_handshake: true    # Show detailed initialize breakdown (default: true)
```

Omit the `learning` block entirely and the gateway runs in raw, high-performance proxy mode with zero inspection overhead. The `--learn` flag force-enables inspection regardless of config, and works with any config including the enhanced tool set (`mcp-baldr enhanced_config.yaml --learn`).

### Getting a trace of your own gateway

`--learn` prints a trace only while a client is sending the gateway requests. Four ways to supply one:

**1. Type requests yourself.** See [section 3](#3-drive-the-gateway-by-hand-json-rpc-console).

**2. Pipe requests in.** No client needed. The gateway reads JSON-RPC from stdin, writes the trace to stderr, and exits when the input ends:

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2026-07-28","capabilities":{},"clientInfo":{"name":"demo","version":"1.0"}}}' \
  '{"jsonrpc":"2.0","method":"notifications/initialized","params":{}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' \
| mcp-baldr gateway_config.yaml --learn 2>trace.log

cat trace.log
```

**3. Let a host launch it** (Claude Desktop, Cursor, ...) and send stderr to a file. This assumes you have already connected the host to Baldr ([Onboarding Lab 10](ONBOARDING.md#lab-10-connect-an-ai-client)); here you only change that entry to add tracing. A host starts the command directly, with no shell, so a `2>` placed in `args` is not a redirect: it is handed to `mcp-baldr` as an argument, and the gateway exits with `unrecognized arguments`. Wrap the command in a shell instead (for example in `claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "baldr": {
      "command": "/bin/sh",
      "args": [
        "-c",
        "exec /path/to/mcp-baldr/.venv/bin/mcp-baldr /path/to/mcp-baldr/gateway_config.yaml --learn 2>/tmp/mcp-trace.log"
      ]
    }
  }
}
```

Then run `tail -f /tmp/mcp-trace.log` while you use the host to watch every request, response, routing decision, and error as it happens. (`exec` replaces the shell with the gateway so shutdown signals reach it. This wrapper assumes a POSIX shell; on Windows use an equivalent wrapper.)

**4. Use the traffic runner.** It launches its own gateway and sends scripted traffic; see [section 4](#4-generating-traffic-learn_traffic_initpy).

---

## 3. Drive the gateway by hand (JSON-RPC console)

When you run `mcp-baldr` in a terminal, your keyboard is its stdin, so you are the MCP client. You type one JSON-RPC message per line. Replies come back on stdout, and with `--learn` the trace of what the gateway did prints to stderr. Typing requests yourself is the fastest way to learn what each message shape does, because you can also type the wrong thing and see how the protocol reacts.

Start the gateway with the console config (same tools as `gateway_config.yaml`, plus a slow server, with routine logs turned down):

```bash
mcp-baldr examples/console_config.yaml --learn
```

Wait for the `[GATEWAY READY]` box. Then paste each line below and press **Enter**. Every exercise lists the reply you should see on stdout. Exit with **Ctrl+D** (end of input) or **Ctrl+C**.

> **Tip:** to replay a whole session without typing, put the lines in a file and run `mcp-baldr examples/console_config.yaml --learn < session.jsonl`. The gateway exits when the file ends.

### Exercise 1: The handshake

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2026-07-28","capabilities":{},"clientInfo":{"name":"console","version":"1.0"}}}
```

Reply:

```json
{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2026-07-28", "capabilities": {"tools": {}}, "serverInfo": {"name": "mcp-baldr", "version": "0.1.0"}}}
```

**What it teaches.** This is a *request*: it has an `id` and a `method`. The reply is a *response*: same `id`, and a `result` instead of a `method`. Look at `capabilities`. It lists only `tools`, because these mock servers provide only tools. Baldr advertises a capability only when a downstream server actually supports it. Restart with `examples/real_servers_config.yaml` and the same request also returns `resources` and `prompts`. `"capabilities": {}` in *your* request means this client offers nothing back (no sampling, elicitation, or roots), which matters in [section 4's `relay` scenario](#scenarios).

Now finish the handshake:

```json
{"jsonrpc":"2.0","method":"notifications/initialized"}
```

There is no reply, and that is correct. This message has no `id`, which makes it a *notification*: a one-way message the receiver must never answer. The trace shows it arriving as `(notification)`.

> Baldr is lenient here: it answers requests sent before `initialize`. Real clients must start with the handshake, and other servers may reject requests that come before it.

### Exercise 2: Namespaced tools

```json
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
```

The reply lists `mock_a__add`, `mock_a__echo`, `mock_b__greet`, `mock_b__multiply`, and `slow__slow_tool`. Each name is `<server>__<tool>`: two downstream servers both speak plain `add`/`multiply`, and the prefix keeps them apart.

```json
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"mock_b__multiply","arguments":{"a":6,"b":7}}}
```

Reply: `"result": {"content": [{"type": "text", "text": "42"}], "isError": false}`.

**What it teaches.** Read the trace for `id=3` from top to bottom. It shows the four hops of a routed call: your request reaches the gateway; **Namespace Resolution** maps `mock_b__multiply` to server `mock_b`, tool `multiply`; the gateway sends the *original* name `multiply` to `mock_b`; the result comes back to the gateway and then to you. The downstream server never sees the prefix.

### Exercise 3: Two kinds of failure

Call the tool without its prefix:

```json
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"multiply","arguments":{"a":6,"b":7}}}
```

Reply: `"error": {"code": -32602, "message": "Tool not found: multiply"}`.

Now call it correctly, but with a bad argument:

```json
{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"mock_b__multiply","arguments":{"a":"six","b":7}}}
```

Reply: `"result": {"content": [{"type": "text", "text": "multiply expects integer arguments 'a' and 'b'"}], "isError": true}`.

**What it teaches.** These fail at different layers:

- `id=4` is a **protocol error**. The request itself is wrong (no such tool), so the response has an `error` field and no `result`. Nothing reached a downstream server; the trace ends at the gateway.
- `id=5` is a **tool error**. The request is valid JSON-RPC and was routed to `mock_b`. The tool ran and reported its own failure inside a normal `result`, with `isError: true`. Clients (and LLMs) read tool errors as content they can react to.

Notice also that Baldr did not check the argument types itself. It passes arguments through unchanged; validating them against the tool's `inputSchema` is the downstream server's job.

### Exercise 4: Messages that get no reply, or an error with no id

Paste these one at a time:

```json
{"jsonrpc":"2.0","id":6,"method":"does/not/exist"}
```

Reply: `"error": {"code": -32601, "message": "Method not found: does/not/exist"}`.

```json
{"jsonrpc":"2.0","method":"tools/list"}
```

No reply. Without an `id` this is a notification, even though `tools/list` is normally a request. A receiver cannot answer a message it has no way to refer to.

```json
{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2026-07-28", "capabilities": {"tools": {}}, "serverInfo": {"name": "mcp-baldr", "version": "0.1.0"}}}
```

This is the gateway's own reply from Exercise 1, pasted back in. There is no reply on stdout, and stderr shows `Ignoring response from client that matches no pending request`. A message with a `result` (or `error`) and no `method` is a *response*. JSON-RPC forbids replying to a response, so the gateway drops it. The only responses Baldr expects from a client are answers to its own `gw-…` requests, the ones it sends when it relays sampling, elicitation, or roots (see the `relay` scenario).

```text
{this is not json
```

Reply: `"id": null, "error": {"code": -32700, "message": "Parse error"}`. The `id` is `null` because the gateway could not read one.

```json
[{"jsonrpc":"2.0","id":7,"method":"ping"}]
```

Reply: `"id": null, "error": {"code": -32600, "message": "Batch requests are not supported"}`. JSON-RPC 2.0 lets clients send several messages as one array (a batch), but MCP removed batching in its 2025-06-18 revision.

### Exercise 5: Ids, not order, connect replies to requests

```json
{"jsonrpc":"2.0","id":"req-a","method":"ping"}
```

Reply: `{"jsonrpc": "2.0", "id": "req-a", "result": {}}`. An `id` can be a string as well as a number; the reply echoes whatever you sent.

Now paste these two lines together (both at once, so the second arrives before the first is answered):

```json
{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"slow__slow_tool","arguments":{}}}
{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"mock_a__add","arguments":{"a":2,"b":3}}}
```

The reply for `id: 9` (`"5"`) arrives first. The reply for `id: 8` (`"done after 3s"`) arrives about 3 seconds later.

**What it teaches.** Baldr handles each request independently, so a slow server never holds up a fast one. Replies arrive in the order they *finish*, not the order they were sent. That is why every response carries the request's `id`: a client must match replies by `id`, never by position. Even quick calls can swap order; you may already have seen `id: 4` answered before `id: 3` in Exercise 3.

### Where to go next

- The same exercises work with `gateway_config.yaml`, minus the slow server.
- The traffic runner (section 4) automates longer flows you can't easily type by hand: subscriptions with live notifications, pagination cursors, and server→client relays.

---

## 4. Generating traffic (`learn_traffic_init.py`)

When you don't have a real client handy, the traffic-init utility acts as a mock client. It starts **its own** gateway subprocess (always with `--learn`), sends scripted traffic, and writes two things to stderr, interleaved: its own `[LEARN]` narration and the gateway's boxed protocol trace.

It cannot attach to a gateway you started separately, because a stdio gateway only talks to whatever launched it. Don't start anything beforehand; just run the script. Capture the narration and the trace together with a stderr redirect:

```bash
python scripts/learn_traffic_init.py 2>/tmp/trace.log
```

### Scenarios

Pick what to watch with `--scenario` (default: `basics`):

| `--scenario` | What it shows |
|--------------|---------------|
| `basics` (default) | The `initialize` handshake, `tools/list`, and one namespaced `tools/call`: the packet journey below |
| `resources` | `resources/list`, reversible `baldr+<server>://` URIs, reading a text and a binary resource, resource templates |
| `prompts` | `prompts/list`, `prompts/get` with arguments, argument completion for a prompt and for a resource |
| `errors` | The JSON-RPC errors the gateway returns for bad requests (`-32601`, `-32602`), plus a tool-level `isError` result for contrast |
| `subscriptions` | The full subscription lifecycle: `resources/subscribe` (with the gateway's per-(server, URI) dedup), `notifications/resources/updated` translated back to namespaced URIs and forwarded *only while subscribed*, a dropped update for an unsubscribed URI, `resources/unsubscribe` cleanup, `tools/list_changed` refresh-and-forward, and redacted `notifications/message` forwarding |
| `pagination` | Walking aggregated `tools/list`, `resources/list`, and `prompts/list` page by page with the gateway's opaque, stable cursors (a peek inside one for learning), plus the invalid-params error a tampered cursor earns |
| `relay` | Server→client relaying: `sampling/createMessage` and `roots/list` relayed to the client only because it advertised those capabilities, and `elicitation/create` honestly refused because it did not — the gateway never auto-approves |

```bash
python scripts/learn_traffic_init.py --scenario resources
python scripts/learn_traffic_init.py --scenario errors 2>/tmp/errors-trace.log
python scripts/learn_traffic_init.py --scenario subscriptions
python scripts/learn_traffic_init.py --scenario pagination
python scripts/learn_traffic_init.py --scenario relay
```

`basics` uses the simple tool mock (plus live Brave Search if a key is set, below). The other scenarios use the capability-complete mock (`examples/full_mock_server.py`), and `errors` adds the enhanced tool mock for the `isError` example. Auto mode for `pagination` also sets `pagination.page_size: 2` so the aggregate actually splits into several pages. A scenario that needs a capability the gateway doesn't have (for example `resources` against `gateway_config.yaml`) says so and stops instead of failing.

More scenarios (stdio and HTTP downstreams side by side, a run-everything mode, and a downstream-crash probe) are planned; see the Roadmap in the [README](../README.md).

### Packet journey

```
Client (learn_traffic_init.py)
  │  tools/call via stdin (JSON-RPC 2.0)
  ▼
Gateway (mcp-baldr)
  │  resolve namespace → identify server
  │  forward to subprocess stdin
  ▼
Downstream server (local or search)
  │  execute tool
  │  return result via stdout
  ▼
Gateway → Client (result on stdout)
```

### Offline mode (no API key)

```bash
python scripts/learn_traffic_init.py
```

Without `BRAVE_API_KEY`, the `basics` scenario targets the local mock server (`local__echo`) and explains how to obtain and configure a Brave Search API key for the live path.

### Online mode (with API key)

```bash
export BRAVE_API_KEY="your-api-key"
python scripts/learn_traffic_init.py
```

With the key detected, the script enables the live Brave Search server, calls `search__brave_web_search`, and maps the full journey through the external endpoint. If the live server fails to start (missing npx, invalid key, network error), it catches the error, explains it, and falls back to offline mode — no stack trace. The live search server applies to the `basics` scenario only.

### Against a specific config (`--config`)

Point the utility at any gateway config. The gateway is always started with `--learn`, so you get the trace even if the config has no `learning` block. With `basics` it discovers whatever tools the config exposes and calls one, regardless of namespace prefix; other scenarios skip steps the config can't support. The config is used as-is and never modified or deleted.

```bash
python scripts/learn_traffic_init.py --config gateway_config.yaml   # basic tool set
python scripts/learn_traffic_init.py --config enhanced_config.yaml  # enhanced tool set
```

The learning network config (`examples/learning_network_config.yaml`) defines a `local` namespace (offline mock) and a `search` namespace (live Brave Search, enabled automatically only when a key is present).

To watch the gateway handle genuine third-party servers instead of mocks, point the utility at `examples/real_servers_config.yaml` (see its header for prerequisites). Real servers validate their inputs and behave less predictably than the mocks, which makes the `errors` and `prompts` scenarios more interesting:

```bash
python scripts/learn_traffic_init.py --config examples/real_servers_config.yaml --scenario prompts
```

---

## Enhanced mock tools

The mock server (`examples/mock_server.py`) exposes an extended educational tool set via `MOCK_TOOLS=enhanced` (used by `enhanced_config.yaml`). Each tool demonstrates a key MCP concept:

| Tool | Demonstrates |
|------|--------------|
| `simulate_visual_report` | Multi-modal content arrays — a text block plus a base64 image block, showing how clients parse mixed media |
| `stateful_counter` | State persistence across independent `tools/call` invocations within a subprocess |
| `trigger_protocol_error` | A tool-level failure (`isError: true`) reported inside a successful response, as opposed to a JSON-RPC protocol error (compare [Exercise 3](#exercise-3-two-kinds-of-failure)) |

Explore them end to end:

```bash
python scripts/learn_traffic_init.py --config enhanced_config.yaml
```

---

## Under the hood

The Learning Lab is **loosely coupled** to the gateway: it is created only when learning mode is on, and the gateway behaves identically when it is off — a property covered by isolation tests in `tests/test_learning.py`.

### Components

| Module | Responsibility |
|--------|----------------|
| `learning/events.py` | `EducationalEvent` (immutable, sanitized) plus `CapabilityCategory` and `ProcessingStage` enums |
| `learning/redaction.py` | `redact()` / `redact_env()` — the security boundary that masks tokens, API keys, passwords, and secret-shaped values, and truncates large blobs |
| `learning/event_collector.py` | `EventCollector` — a bounded ring buffer that records, redacts, correlates (by request id), and filters events |
| `learning/progress.py` | `ProgressTracker` — JSON-backed lessons/exercises/quiz progress, kept separate from gateway operational data |
| `learning/lessons.py` / `learning/curriculum.py` | Lesson content as data, with depth levels, real source references, and the capability-support matrix |

### Live vs. simulated events

Every event carries an `is_simulated` flag. Events captured from a running gateway are always `is_simulated=False`; educational examples are `is_simulated=True`. The two are never conflated, and live events are produced only when the gateway runs with learning mode enabled.

### Sensitive-data redaction

All event metadata passes through `redact()` before storage. A tool call carrying an `api_key` argument is stored as:

```python
{"arguments": {"text": "hi", "api_key": "«redacted»"}}
```

Keys whose names look sensitive are masked; values that *look* like secrets (bearer tokens, key prefixes, long opaque strings) are masked even under innocuous keys; oversized strings are truncated to avoid leaking large payloads.

---

## What's included / not yet built

**Included and tested today:**

- Structured, sanitized event model with a live/simulated distinction
- Sensitive-data redaction (the security boundary)
- Bounded event collector with request/response correlation and filtering
- JSON-backed progress tracking
- MCP Fundamentals curriculum (4 lessons × 3 depth levels) with real source references
- Gateway wiring that captures real events, verified isolated when disabled
- The `learn.py` terminal viewer and the honest capability matrix
- Scenario-based traffic generation (`basics`, `resources`, `prompts`, `errors`, `subscriptions`, `pagination`, `relay`) with the gateway's trace forwarded
- Hand-driven JSON-RPC console exercises (section 3) with a dedicated config (`examples/console_config.yaml`)

**Not yet built (deferred):** the browser UI and interactive architecture diagram, exercises tracked by `learn.py` progress (the console exercises are self-checked against the documented replies), knowledge-check quizzes, the Transport/Security labs, and the remaining traffic scenarios (mixed stdio + HTTP, run-everything mode, downstream-crash probe). A web front-end is a separate project; this layer is designed so any UI can be built on the same event and curriculum data.
