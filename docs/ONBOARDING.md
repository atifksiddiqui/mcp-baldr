# Baldr MCP Gateway (`mcp-baldr`): Operator Guide

- **Audience:** platform engineers and AI integrators who configure and run Baldr for a team.
- **Purpose:** explain how Baldr works, then walk through setting it up, checking it, handling failures, and connecting AI clients.
- **Protocol:** Baldr serves MCP `2026-07-28` to its client. Each downstream server negotiates its own version.

This guide is about **running** Baldr. To understand the protocol underneath (reading traces, typing JSON-RPC by hand, scripted feature demos), use the [Learning Guide](LEARNING.md). The full configuration reference is in the [README](../README.md#configuration).

---

## Part 1: How Baldr works

An AI client that talks to many MCP servers has to launch each local server, hold credentials for each remote one, and cope with tools from different servers that share a name. Baldr is a reverse proxy that takes over that work. The client sees one MCP server over stdio. Behind it, Baldr runs local stdio servers as subprocesses and connects to remote Streamable HTTP servers, then exposes their tools, resources, prompts, subscriptions, and server→client requests through one YAML config file.

What an operator needs to know:

- **Names.** Each server gets a unique `name` in the config. Its tools and prompts are exposed as `<server>__<name>` (for example `mock_a__echo`); resources get a `baldr+<server>://` URI. Choose server names your users will recognize, because they appear in every tool name.
- **Capabilities.** Baldr tells the client it supports resources, prompts, and so on only if at least one running server provides them.
- **Server→client requests.** A server may ask the client to generate an LLM message (sampling), ask the user a question (elicitation), or list workspace roots. Baldr passes these on only if the client said it supports them, and never answers on the client's behalf.
- **Failures.**
  - At startup, if any *enabled* server fails to start, the whole gateway exits. Disable servers you cannot run ([Lab 4](#lab-4-startup-failures-and-enabled-false)).
  - Stdio servers that crash can be restarted automatically ([Lab 7](#lab-7-crash-recovery-for-stdio-servers)).
  - HTTP servers that disappear are detected and removed, but not reconnected ([Lab 6](#lab-6-when-a-remote-server-goes-away)).
- **Channels.** Stdout carries only JSON-RPC to the client. Everything else (logs, `--learn` traces, errors) goes to stderr.

For the design reasoning behind these rules, see the lesson `python scripts/learn.py lesson fundamentals.aggregation`.

## Part 2: Configuration at a glance

Each entry under `servers:` has:

| Field | Applies to | Default | Meaning |
|-------|-----------|---------|---------|
| `name` | all | required | Unique; lowercase letters, digits, `_`; must start with a letter |
| `type` | all | `stdio` | `stdio` (local subprocess) or `http` (remote Streamable HTTP) |
| `enabled` | all | `true` | `false` skips the server at startup |
| `timeout` | all | `30` | Seconds to wait for each response |
| `command`, `args`, `env` | stdio | `command` required | How to launch the subprocess |
| `auto_restart`, `max_restarts` | stdio | `false`, `3` | Crash recovery |
| `url` | http | required | The server's MCP endpoint |
| `headers` | http | none | Static headers sent on every request, e.g. `Authorization: Bearer …` |

Top-level `logging.level` (`DEBUG`…`CRITICAL`, default `INFO`) and `logging.format` (`json` or `text`) control the logs ([Lab 9](#lab-9-logs-for-operations)). `pagination.page_size` (default 100) sets how many tools, resources, or prompts each list page returns.

Two current limits to plan around:

- **Secrets are stored in plain text in the config file**, and there is no `${VAR}` substitution yet. Restrict the file's permissions (`chmod 600`). Put secrets in `env` (stdio) or `headers` (http): those values are never written to logs or `--learn` traces. Never put them in `args`, because the startup log records each server's command and arguments.
- **Authentication is static headers only.** OAuth is not supported yet.

---

## Part 3: Labs

Run every lab from the repository root with the virtual environment activated. Labs 2, 3, and 5 create small files in the repository root (`check.jsonl`, `my_config.yaml`, `my_http.yaml`); delete them when you are done. Labs 2–9 use [jq](https://jqlang.org/) to read JSON output; without it, drop the `| jq …` part and read the raw lines.

**Getting started:** Lab 1–2 · **Configuring:** Lab 3–5 · **Handling failures:** Lab 6–8 · **Operating:** Lab 9–10 · **Going further:** Lab 11–12

### Lab 1: Install and run a smoke test

```bash
python3 -m venv .venv && source .venv/bin/activate   # Python 3.12+
pip install -e ".[dev]"
python scripts/quick_e2e.py
```

**Expect:** the script starts the mock server, completes the MCP handshake, calls `echo` and `add`, and ends with `[ALL CHECKS PASSED]`.

### Lab 2: Check a config before you connect a client

Save the three messages a client sends first, so you can replay them against any config:

```bash
cat > check.jsonl <<'EOF'
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2026-07-28","capabilities":{},"clientInfo":{"name":"check","version":"1.0"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
EOF

mcp-baldr gateway_config.yaml < check.jsonl 2>/dev/null | jq -r 'select(.id==2) | .result.tools[].name'
```

**Expect:**

```text
mock_a__add
mock_a__echo
mock_b__greet
mock_b__multiply
```

The gateway starts every server, answers, and exits when the input ends. Use this as your standard check after every config change: if the tool list is what you expect, the client will see the same list. An empty output means the gateway failed to start; rerun without `2>/dev/null` to see why ([Lab 4](#lab-4-startup-failures-and-enabled-false)).

To see what each of those messages means, and what happens when you send other ones, try the [JSON-RPC console](LEARNING.md#3-drive-the-gateway-by-hand-json-rpc-console).

### Lab 3: Read configuration errors

Copy the default config and break it on purpose:

```bash
cp gateway_config.yaml my_config.yaml
```

Make each change below in `my_config.yaml`, run `mcp-baldr my_config.yaml < check.jsonl`, read the error, then undo the change.

| Change | Error you get |
|--------|---------------|
| Rename `mock_a` to `Mock_A` | `Invalid server name 'Mock_A'. Must start with a lowercase letter and contain only lowercase letters, digits, and underscores.` |
| Rename `mock_b` to `mock_a` | `Duplicate server name(s): mock_a. Each server name must be unique.` |
| Misspell `command` as `comand` | `servers.0.stdio.command  Field required` plus `servers.0.stdio.comand  Extra inputs are not permitted` |
| Add a server with `type: http` and no `url` | `servers.N.http.url  Field required` |
| Rename `mock_b` to `off` | `servers.1.stdio.name  Input should be a valid string … input_value=False` |

**Expect:** each prints `error: Invalid configuration in my_config.yaml:` followed by the reasons, and exits with code `2` (check with `echo $?`). Nothing is started. The path in each message (`servers.0.stdio.command`) tells you which entry (`0` is the first) and which field is wrong. Unknown fields are rejected rather than ignored, so typos never pass silently.

The last row is a YAML trap, not a Baldr rule: YAML reads bare `on`, `off`, `yes`, and `no` as booleans. Quote such values to keep them strings: `name: "off"` is a valid name, and `env` values like `DEBUG: "no"` need the quotes too.

Passing a server script instead of a config (`mcp-baldr examples/mock_server.py`) gets the same treatment, plus a hint explaining the difference.

### Lab 4: Startup failures and `enabled: false`

A config can be valid and still fail when a server won't start. Add this entry to `my_config.yaml`:

```yaml
  - name: broken
    command: definitely-not-installed
```

```bash
mcp-baldr my_config.yaml < check.jsonl
```

**Expect:** `mock_a` and `mock_b` start, then the gateway exits with code `1` and a Python traceback. The cause is the last line:

```text
FileNotFoundError: [Errno 2] No such file or directory: 'definitely-not-installed'
```

Now change it to a command that exists but fails, for example `command: python3` with `args: [examples/no_such_server.py]`. The log then shows the server's own error output before the traceback:

```text
ERROR | mcp_baldr.transports.stdio | Subprocess crashed  {"server": "broken", "returncode": 2, "stderr_tail": ["python3: can't open file '…/examples/no_such_server.py': [Errno 2] No such file or directory"]}
```

`stderr_tail` is the last few lines the server printed. It is the first place to look when a server won't start (a missing package, a bad API key, a wrong path).

Finally, add `enabled: false` to the `broken` entry and rerun the Lab 2 check. The gateway starts and lists only the `mock_a` and `mock_b` tools. A disabled server is never launched, so its command doesn't even need to exist. One unstartable server stops the whole gateway, so `enabled: false` is how you keep a team config usable while one server is being fixed.

### Lab 5: Add a remote HTTP server with authentication

**Terminal 1** — start the example HTTP server:

```bash
python examples/http_mock_server.py --host 127.0.0.1 --port 9000
```

**Terminal 2** — create `my_http.yaml`:

```yaml
servers:
  - type: http
    name: remote
    url: http://127.0.0.1:9000/mcp
    headers:
      Authorization: "Bearer sk-lab-SECRET-0123456789"
logging:
  level: INFO
  format: json
```

Check it with Lab 2's command (`mcp-baldr my_http.yaml < check.jsonl …`). **Expect:** tools named `remote__add`, `remote__echo`, and so on. The example server ignores the header; a real server would reject requests without it.

Now confirm the token never reaches the logs or traces:

```bash
mcp-baldr my_http.yaml --learn < check.jsonl 2>trace.log >/dev/null
grep -c SECRET trace.log
```

**Expect:** `0`. The token is still in `my_http.yaml` in plain text, so protect that file instead (see [Part 2](#part-2-configuration-at-a-glance)).

Keep Terminal 1 running for Lab 6.

### Lab 6: When a remote server goes away

**Terminal 2** — start the gateway and leave it running. Its stdin is your terminal, so it stays up until you exit it:

```bash
mcp-baldr my_http.yaml 2>gateway.log
```

**Terminal 3** — watch for problems:

```bash
tail -f gateway.log | jq -r 'select(.level != "INFO" or (.message | test("ready|removing"))) | "\(.level) \(.message)"'
```

**Terminal 1** — stop the HTTP server with **Ctrl+C**.

**Expect,** within a few seconds:

```text
WARNING subscriptions/listen stream lost; reopening
ERROR HTTP connection lost
WARNING Server down, removing items from registries
```

From now on the gateway serves without `remote__*` tools. Paste `{"jsonrpc":"2.0","id":3,"method":"tools/list"}` into Terminal 2 to confirm the list is empty. Baldr detects a lost server three ways: the event stream drops (usually within seconds), a background ping fails twice in a row (pings run every `timeout / 3` seconds, 10 s by default), or a request to it fails.

Restart the HTTP server in Terminal 1. **Expect:** nothing changes. Baldr does not reconnect to HTTP servers yet. Exit the gateway (**Ctrl+D**) and start it again to bring `remote__*` back. Stop all three terminals when done.

### Lab 7: Crash recovery for stdio servers

Create a config with one restartable server. The extra argument `flaky-lab` is ignored by the mock; it only makes the process easy to find:

```yaml
servers:
  - name: flaky
    command: python3
    args: [examples/mock_server.py, flaky-lab]
    auto_restart: true
    max_restarts: 2
logging:
  level: INFO
  format: json
```

Start the gateway as in Lab 6 (`mcp-baldr <file> 2>gateway.log`) and watch it with the same `tail -f … | jq …` command. In another terminal, simulate three crashes, a few seconds apart:

```bash
pkill -f "mock_server.py flaky-lab"
```

**Expect:**

| Crash | Log |
|-------|-----|
| 1st | `Subprocess crashed` → `Attempting server restart` → `Server restarted successfully` |
| 2nd | the same, attempt 2 |
| 3rd | `Subprocess crashed` → `Server down, removing items from registries` |

After the restart limit is used up, the server's tools are removed and the rest of the gateway keeps running. The limit counts restarts since the gateway started, so a server that crashes occasionally will eventually stay down. Restart the gateway to reset the count.

### Lab 8: Timeouts

Each server's `timeout` bounds how long Baldr waits for each response. Create a config with the example slow server, which answers tool calls after 5 seconds:

```yaml
servers:
  - name: slow
    command: python3
    args: [examples/slow_server.py]
    env:
      MOCK_DELAY: "5"
    timeout: 2
logging:
  level: WARNING
  format: text
```

```bash
{ echo '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"slow__slow_tool","arguments":{}}}'; sleep 6; } \
  | mcp-baldr <file> 2>/dev/null
```

The `sleep` keeps the gateway's input open long enough for the slow call to finish.

**Expect:**

```json
{"jsonrpc": "2.0", "id": 2, "error": {"code": -32603, "message": "Request 'tools/call' (id=3) to server 'slow' timed out after 2.0s"}}
```

The `id=3` inside the message is the gateway's own id for its request to the server; your request is `id: 2`. Change `timeout` to `10` and rerun. **Expect:** `"text": "done after 5s"`.

Set `timeout` per server from how it actually behaves. Servers launched with `npx` can take a minute on first run while they download, and servers that call the network (like `fetch`) need more than the 30 s default when sites are slow. See `examples/real_servers_config.yaml` for working values.

### Lab 9: Logs for operations

Logs always go to stderr, never to stdout, so a client never sees them. Choose the format in the config:

```yaml
logging:
  level: INFO     # DEBUG | INFO | WARNING | ERROR | CRITICAL
  format: json    # json for log pipelines, text for reading in a terminal
```

With `format: json`, every line is one JSON object with `timestamp`, `level`, `logger`, `message`, and context fields such as `server`. Filter them with jq:

```bash
# Problems only
jq -c 'select(.level == "WARNING" or .level == "ERROR")' gateway.log

# Everything about one server
jq -c 'select(.server == "remote")' gateway.log
```

Messages worth alerting on:

| Message | Meaning |
|---------|---------|
| `Gateway ready` | Startup finished; lists servers and tool/resource/prompt counts |
| `Subprocess crashed` | A stdio server exited; `stderr_tail` holds its last output |
| `Attempting server restart` / `Server restarted successfully` | `auto_restart` at work |
| `Server down, removing items from registries` | A server's tools are gone until the gateway restarts |
| `HTTP connection lost` | A remote server stopped responding |
| `Ignoring response from client that matches no pending request` | The client sent an unexpected message; usually a client bug |

`--learn` traces also go to stderr, so in production leave `--learn` off and keep stderr for logs. When the client launches Baldr, redirect stderr to a file with a shell wrapper (see [Getting a trace of your own gateway](LEARNING.md#getting-a-trace-of-your-own-gateway), option 3, and drop `--learn`).

### Lab 10: Connect an AI client

1. Write a config for your team's servers. Check it with Lab 2.
2. **Use absolute paths** for every script or file the config points to. The client starts Baldr from its own working directory, so a relative path like `examples/mock_server.py` won't resolve. Started from `/tmp`, `gateway_config.yaml` fails with `python3: can't open file '/tmp/examples/mock_server.py'`.
3. Add one entry to the client's MCP configuration (for Claude Desktop, `claude_desktop_config.json`), with absolute paths here too:

   ```json
   {
     "mcpServers": {
       "team-gateway": {
         "command": "/path/to/mcp-baldr/.venv/bin/mcp-baldr",
         "args": ["/path/to/team_config.yaml"]
       }
     }
   }
   ```

4. Restart the client and confirm the tools appear as `<server>__<tool>`.

If they don't: run the exact `command` and `args` from step 3 in a terminal, from a different directory (`cd /tmp`), with `< check.jsonl`. That reproduces what the client sees, and startup errors print to stderr. To watch the client's real traffic, add tracing with the shell wrapper in [Getting a trace of your own gateway](LEARNING.md#getting-a-trace-of-your-own-gateway).

### Lab 11: Real third-party servers

`examples/real_servers_config.yaml` runs free servers that need no API key (`time`, `fetch`, `memory`) next to a mock. It exercises what Labs 4 and 8 cover against real software:

```bash
pip install -e ".[examples]"       # the time and fetch servers (Python)
mcp-baldr examples/real_servers_config.yaml < check.jsonl 2>/dev/null \
  | jq -r 'select(.id==2) | .result.tools[].name'
```

**Expect:** tools from `mock_a`, `time`, `fetch`, and `memory` (15 in total). `memory` needs Node.js and downloads its package on first run, which is why its entry has `timeout: 120`. If a server can't run on your machine, set `enabled: false` on it (Lab 4). Note `fetch` can download any public web page on behalf of the connected client.

### Lab 12: Run in a container

The repository's `Dockerfile` installs Baldr into `python:3.12-slim` and runs `mcp-baldr gateway_config.yaml` from `/app`, with `examples/` copied in.

```bash
docker build -t mcp-baldr .
docker run -i --rm mcp-baldr < check.jsonl          # the bundled gateway_config.yaml

# Your own config: mount it over the bundled one
docker run -i --rm -v "$PWD/team_config.yaml:/app/gateway_config.yaml:ro" mcp-baldr
```

`-i` keeps stdin open, which the gateway needs; without it the gateway sees end of input and exits immediately. To connect a client, use `docker` as the `command` and `["run", "-i", "--rm", …, "mcp-baldr"]` as the `args` in Lab 10.

Limits of the bundled image:

- It contains only Python and Baldr's dependencies: no Node.js, so `npx` servers won't start, and not the `[examples]` extras.
- Paths in a mounted config are resolved inside the container. Relative paths start from `/app`, and any server scripts must be mounted or built into the image.
- Remote HTTP servers work, as long as the container can reach them on the network.

---

## Next steps

- [Learning Guide](LEARNING.md): read traces, drive the gateway by hand, and run the feature scenarios (subscriptions, pagination, relays).
- [README](../README.md): configuration reference, capability table, and roadmap.
- [CHANGELOG](../CHANGELOG.md): what changed in each release phase.
