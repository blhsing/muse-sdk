# muse-sdk

Drive your personal [muse.ai](https://muse.ai) agent
programmatically — threads, turns, streaming events, **mid-turn
steering**, interrupts and approval handling. The Codex SDK shape, for
Muse. No frontend; this is a library plus a JSONL app-server so other
languages can drive it too.

Unofficial and independent. It speaks the muse.ai gateway protocol
directly (HTTPS auth, then an encrypted Noise-XX WebSocket to your
personal VM), building on the protocol work of
[muse-cli](https://github.com/nikships/muse-cli) (MIT, see `NOTICE`).
The gateway API is unversioned and can change without notice.

## Why not just muse-cli?

muse-cli is a terminal app; its `send` polls history for one reply and
exits. Its gateway keeps exactly one frame consumer at a time, so nothing
can be sent while a reply is being watched. This SDK rebuilds that layer:

- **Multiplexed transport** — one reader thread dispatches frames by
  stream id, so unary requests, the live event subscription and several
  sends share one connection safely. Steering, interrupting and deciding
  approvals from another thread while a turn streams just works.
- **Turns as objects** — `thread.turn(...)` returns a handle with
  `stream()`, `steer()`, `interrupt()` and `wait()`, instead of a
  one-shot command.
- **Typed events** — `message.delta`, `message.completed`,
  `presentation`, `approval.requested`, `turn.completed`, … with the
  same vocabulary in Python and in the JSONL protocol.

## Install

One command installs everything (uv if missing, then the SDK + CLI)
and walks you through login. You don't need Python first.

macOS / Linux / WSL:

```bash
curl -fsSL https://raw.githubusercontent.com/blhsing/muse-sdk/main/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/blhsing/muse-sdk/main/install.ps1 | iex
```

Set `MUSE_SDK_NO_LOGIN=1` first to install without logging in.
Already use Python tools? `uv tool install git+https://github.com/blhsing/muse-sdk.git`
(or `pipx install` / `pip install` the same URL). From a checkout:
`uv sync`, then `uv run muse-sdk ...`.

## Log in once

### Option 1: Direct Muse sign-in

```text
muse-sdk auth login --profile work
```

Enter your Muse account email or phone number in the terminal. Muse sends
a verification code; enter it at the prompt. Codes are hidden while you
type. The SDK saves this sign-in in its own profile; it does not read
Muse Desktop's local session, so you can save multiple accounts without
switching the Desktop account. Run the command again with another
profile name to save a second account. On Windows, the
credentials are protected for your Windows user; on macOS and Linux, the
profile file is restricted to your user. Without `--profile`, the command
saves the default sign-in used by `MuseClient()`.

### Option 2: Browser cookie sign-in (Windows, macOS, Linux, WSL)

Use a browser session when you prefer cookie authentication. On Windows
PowerShell:

```powershell
$env:MUSE_SDK_AUTH_METHOD = 'cookies'
muse-sdk auth login --method chrome --profile personal
```

On macOS, Linux or WSL:

```bash
MUSE_SDK_AUTH_METHOD=cookies muse-sdk auth login --method chrome --profile personal
```

The guided login opens a dedicated Chrome profile and waits for you to
sign in at muse.ai. Cookies are saved in the named SDK profile. Treat
these files like passwords. To use an existing Firefox sign-in, run
`muse-sdk auth login --method firefox --profile personal`. To reuse a
dedicated Chrome profile, add `--reuse`.

`muse-sdk auth export` also supports exporting an existing browser login
(`--browser firefox|agent-browser|cdp`, `--cdp-port`, `--profile-dir`).
Existing muse-cli cookie files remain supported.

### Check or select your sign-in

```bash
muse-sdk auth profiles                  # list named profiles and auth types
muse-sdk auth status --profile work    # live check a selected profile
muse-sdk status --profile work         # request with that profile
muse-sdk quota --profile work          # read account quota usage
muse-sdk run --profile work "Summarize my unread mail"
muse-sdk auth logout --name work       # remove a named profile
muse-sdk auth status                   # current default sign-in and live check
muse-sdk status                        # VM id, sessions, identity as JSON
```

Select a named profile per Python client with
`MuseClient(profile="work")`, or set `MUSE_SDK_PROFILE=work` for a
process. The `--profile` option selects a profile for CLI requests.
Profiles can use direct Muse, cookie, or legacy Muse Desktop
authentication. Direct Muse profiles are independent of the Desktop
session. Cookie profiles store a Netscape cookie file in that profile's
directory.

Without a selected profile, `MuseClient()` uses the default direct Muse
profile when one exists, then falls back to cookie authentication.
`MUSE_SDK_AUTH_METHOD=native`, `MUSE_SDK_AUTH_METHOD=desktop` (legacy),
or `MUSE_SDK_AUTH_METHOD=cookies` selects an authentication method for
the default login. Setting `MUSE_COOKIES`,
`MUSE_SDK_COOKIES_FILE`, or `MUSE_COOKIES_FILE` selects cookie
authentication by default. `MUSE_VM_ID` selects a specific VM when the
account has more than one.

Applications with their own authorized gateway credential provider can
also connect without a browser session file. Pass the provider to
`MuseClient(gateway_credentials=provider)`. It must return a mapping
with `vm_id`, `access_token`, and `hatch_token`. The SDK invokes it on
every connection or reconnect and keeps the returned credentials in
memory.

Environment overrides: `MUSE_SDK_AUTH_METHOD`, `MUSE_SDK_PROFILE`,
`MUSE_SDK_COOKIES_FILE`, `MUSE_COOKIES_FILE`,
`MUSE_COOKIES` (cookie string), `MUSE_VM_ID`, `MUSE_NODE_ID`,
`MUSE_SDK_PROXY` (explicit proxy for muse.ai and the gateway
WebSocket; overrides HTTP_PROXY/ALL_PROXY — needed on corporate
networks where only one proxy path reaches muse.ai),
`MUSE_SDK_CA_BUNDLE` (PEM bundle for TLS behind a MITM proxy),
`MUSE_SDK_CHROME` (Chrome executable for `auth login`).

### Quota usage

`MuseClient.quota_usage()` reads the usage object from Muse Desktop's
`GET /hatch/subscription` endpoint. `MuseClient.subscription()` returns
the complete subscription response; pass `include_agreement=True` to
request the agreement details too. The selected auth profile supplies
the account token, so named native, cookie, and legacy Desktop profiles
can be queried independently. The CLI prints just the usage object:

```bash
muse-sdk quota --profile work
```

## Python

```python
from muse_sdk import MuseClient

with MuseClient() as muse:
    print(muse.quota_usage())
    thread = muse.start_thread(title="release notes")
    result = thread.run("Summarize my unread mail")
    print(result.final_response)

    # Steer mid-flight:
    turn = thread.turn("Refactor the parser and run the tests")
    for event in turn.stream():
        if event.type == "message.delta":
            print(event.delta, end="", flush=True)
        if looks_wrong(event):
            turn.steer("Actually, keep the old API surface.")
    print(turn.wait().final_response)
```

Asyncio facade, same shape (`AsyncMuseClient`, `await thread.turn(...)`,
`async for event in turn.stream()`, `await turn.steer(...)`).

### Threads

```python
thread = muse.main_thread()              # the main chat
thread = muse.resume_thread(session_id)  # an existing side chat
thread = muse.start_thread(title="ci")   # new side chat
muse.list_threads()                      # ThreadInfo rows
thread.history(limit=40)                 # list[Message]
thread.rename("..."); thread.archive()   # session ops
```

### Turns and steering semantics

`thread.run(prompt, **options)` runs to completion and returns a
`TurnResult` (`final_response`, `messages`, `events`, `steers`,
`structured_output`). `thread.turn(...)` starts immediately and returns
the handle.

Steering sends a follow-up message into the same thread while the turn
is running — the same thing typing in the app mid-turn does. The agent
picks it up before its next model step where possible; running tools
finish first. With cookie authentication, a reply already being written
may land before the steered reply. The SDK waits for the steer's user
message echo, then a genuine reply and a quiet window (`quiet_seconds`,
default 2.5). Replies arriving inside that window update `final_response`
(latest wins) and extend it.

With native Muse authentication, `task.status` events provide a server
`task_id`. The handle exposes it as `turn.task_id`, the final result as
`result.task_id`, and status events as `event.task_id`. The SDK waits for
the task's terminal status instead of relying on quiet time alone. The
native protocol still uses `chat.stream` for steering; it has no separate
steer endpoint.

`turn.interrupt()` calls `chat.cancel` for the thread. Muse Desktop uses
an empty cancel body for the main chat and `{"session_id": ...}` for a
side chat; the SDK waits for a terminal task status before completing the
turn as interrupted.
The endpoint cancels the chat session, not an individual task. Steering
or interrupting a finished turn raises `TurnCompletedError` — start a
new turn on the thread instead; context carries over.

Options: `timeout` (s, default 1800, `None` = no limit),
`quiet_seconds`, `poll_interval` (history poll, default 1.0),
`wait_for="quiet" | "first_reply"`, `output_schema` (dict; the reply is
constrained to JSON and parsed/validated into
`result.structured_output`), `in_reply_to` (message id to quote),
`on_approval` (below), `include_raw_events`.

Prompt may also be a list of raw gateway items, e.g.
`[{"type": "text", "text": "..."}, {"type": "image", ...}]`.

### Tools (client-side function calling)

Tool calling depends on the authentication method. Cookie-authenticated
profiles use prompt emulation: definitions + a strict JSON output
contract go into the prompt, and a reply of exactly
`{"tool_calls": [{"name": ..., "arguments": {...}}]}` is parsed back
into calls. Native-authenticated profiles use Muse's native
`client.register_capabilities` / `client.invoke` /
`client.invoke.result` protocol.

```python
def get_weather(city: str) -> str:
    """Get the current weather for a city."""
    return lookup(city)

# Callable tools execute themselves; the SDK loops tool results back
# into the same thread until the final answer (max_tool_rounds=8).
result = thread.run("Weather in Taipei?", tools=[get_weather])

# Or dict tools (OpenAI shape or simplified) + your own executor:
result = thread.run("Weather in Taipei?",
                    tools=[{"name": "get_weather",
                            "parameters": {"type": "object",
                                           "properties": {"city": {"type": "string"}},
                                           "required": ["city"]}}],
                    on_tool_call=lambda name, args: lookup(args["city"]))

# Cookie auth: without an executor, parsed calls come back for you to run.
result = thread.run("Weather in Taipei?", tools=[{...}])
result.tool_calls  # [ToolCall(name='get_weather', arguments={...})]

# Native auth: handle a native invocation from the turn event stream.
turn = thread.turn("Weather in Taipei?", tools=[{...}])
for event in turn.stream():
    if event.type == "tool.call":
        turn.submit_tool_result(event.call_id,
                                result=lookup(event.arguments["city"]))
```

`tool_choice` is `"auto"` (default), `"none"`, `"required"`, or a tool
name. Native registration supports lowercase protocol identifiers and
top-level argument types `string`, `integer`, `number`, `boolean`, `object`
and `array`; nested JSON schema details are not sent. `tool_choice`
requirements are prompt guidance in native mode. Streaming turns emit
`tool.call` / `tool.result` events. Callable tools and async executors run
in the SDK; executor errors are returned to the agent. For external
executors, answer a Desktop `tool.call` using
`turn.submit_tool_result(call_id, result=...)` or `error=...`.
`max_tool_rounds` bounds the cookie-authenticated prompt loop.
The JSONL app-server accepts `turn/tool_result` with the `call_id` from
`tool.call`, so an external process can return native Desktop results.

### Images

```python
result = thread.run("What is in this picture?",
                    images=["photo.jpg", b"<png bytes>",
                            "https://example.com/x.png",
                            "data:image/png;base64,..."])
```

Images travel inline in the send items exactly like the web client;
the server persists them under `workspace/user/files/`. Assistant-presented images arrive
as `presentation` events / message `files`; fetch bytes with
`muse.download_file(ref, dest=...)`.

### Approvals

When the agent blocks on a human approval, the turn emits
`approval.requested`. Decide from any thread, or programmatically:

```python
def on_approval(ev):
    return "allow_once" if ev.action.startswith("Read") else None  # None = leave for a human

result = thread.run("...", on_approval=on_approval)
# or, from elsewhere while it runs:
muse.decide_approval(approval_id, "allow_once", revision=ev.revision)
```

Decision kinds come from the server (`ev.options`); relay those, don't
invent new ones.

### Escape hatch

```python
muse.call_json("goals.list")                 # any of the 457 gateway methods
muse.download_file("sandbox://workspace/report.pdf", dest="report.pdf")
```

## Other languages: JSONL app-server

```powershell
uv run muse-sdk serve
```

Newline-delimited JSON on stdin/stdout. Requests carry `id`; turn events
are pushed as notifications; `turn/steer` may be sent any time before the
terminal event (wait for the `turn/start` result first, so you have the
`turn_id`).

```jsonc
-> {"id":1,"method":"thread/start","params":{"title":"ci"}}
<- {"id":1,"result":{"thread_id":"..."}}
-> {"id":2,"method":"turn/start","params":{"thread_id":"...","prompt":"..."}}
<- {"id":2,"result":{"turn_id":"turn-1"}}
<- {"method":"event","params":{"turn_id":"turn-1","event":{"type":"message.delta","delta":"..."}}}
-> {"id":3,"method":"turn/steer","params":{"turn_id":"turn-1","prompt":"actually..."}}
<- {"id":3,"result":{"sent":true,"baseline_seq":123}}
<- {"method":"event","params":{"turn_id":"turn-1","event":{"type":"tool.call","call_id":"invoke-1","name":"get_weather","arguments":{"city":"Taipei"}}}}
-> {"id":4,"method":"turn/tool_result","params":{"turn_id":"turn-1","call_id":"invoke-1","result":{"forecast":"sunny"}}}
<- {"id":4,"result":{"submitted":true}}
<- {"method":"event","params":{"turn_id":"turn-1","event":{"type":"turn.completed","result":{...}}}}
```

Methods: `initialize`, `status`, `thread/start`, `thread/resume`,
`thread/main`, `thread/list`, `thread/history`, `turn/start`,
`turn/steer`, `turn/interrupt`, `turn/tool_result`, `turn/wait`, `approvals/list`,
`approvals/decide`, `raw/call`, `shutdown`. See `examples/steer.ts` and
`examples/Steer.cs` for working clients.

## CLI (smoke tests only)

```powershell
uv run muse-sdk run --new "Plan my week"   # stdin lines steer the turn live
uv run muse-sdk run --thread <id> "..." --json
```

## How completion is judged (and its limits)

History (`chat.history`) is the source of truth; the live
`chat.subscribe` delta stream only accelerates text streaming when it
speaks first (one source locks per turn, so deltas never double-count).
A baseline seq is read before every prompt/steer, proactive pushes
(self-referential `reply_to_message_id`) never satisfy a turn, and a
still-being-written reply (no `status`) is streamed as draft deltas but
never counted as finished. Native-authenticated turns also track
`task.status` by server `task_id` and wait for a terminal task status.

Known limits, honestly:

- Cookie-authenticated profiles still use transcript-order plus a quiet
  window to correlate a steer. Native-authenticated profiles use the
  server task lifecycle for completion, but `chat.cancel` remains scoped
  to a chat session because Muse's native protocol does not send a task ID to it.
- Native tools register only top-level argument types; nested
  schema constraints and forced `tool_choice` are not represented by the
  native capability protocol.
- Sends are never auto-retried (a lost ack cannot tell whether the
  message landed); idempotent reads reconnect and retry once.

## Development

```powershell
uv run python -m unittest discover -s tests -v   # no network; fake gateway
```

Layout: `transport.py` (multiplexed gateway), `client.py` (threads /
turns / steering), `events.py`, `auth.py` (login + token cache),
`server.py` (JSONL), `cli.py` (auth/status/serve/run), `browsers.py`
(cookie export), `routes.json` + `desc*.bin` (generated protocol data —
do not hand-edit). Design notes in `docs/DESIGN.md`.

## Corporate networks (facebook.com blocked)

muse-sdk's direct sign-in uses your Meta account email or phone and
prompts for the verification code in the terminal. It calls Muse's auth
API directly, so it does not need the muse.ai web redirect through
facebook.com. If you prefer browser cookie authentication, the dedicated
Chrome login opens `https://muse.ai/?aymh_complete=1` to skip that
redirect. If Muse's auth API or muse.ai is only reachable through a
forward proxy, set it once:

```powershell
$env:MUSE_SDK_PROXY = "http://proxy.example:8080"
# If the proxy MITMs TLS with a corporate CA:
$env:MUSE_SDK_CA_BUNDLE = "C:\path\to\ca-bundle.pem"  # certifi + corporate CA
muse-sdk auth login          # direct Muse sign-in uses the proxy
muse-sdk auth login --method chrome --profile personal
muse-sdk status --profile personal
```

Each person logs in with their own Meta account on their own machine.
Never share a saved cookie file or native auth profile; each can access
the account that signed in.

