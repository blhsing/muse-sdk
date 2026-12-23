# muse-sdk

Use Muse from your own code and manage multiple Muse accounts on one machine. Choose an account by name from Python, the command line, or the JSONL server.

To use your Muse account with Codex or Claude Code, see [muse-gateway](https://github.com/blhsing/muse-gateway). It uses muse-sdk to sign in and communicate with Muse.

## Why muse-sdk?

**Build Muse into a workflow you already run.** A CI job can send a failed build log to Muse, ask for a diagnosis as structured JSON, and attach the result to a ticket. When the next build finishes, your code can resume the same conversation with the new results. You decide what triggers the request and what happens to the answer.

**Keep several accounts signed in at once.** Sign in once per account and give each one a [named profile](#sign-in-and-profiles), such as `work` or `personal`. Each profile stores its own credentials. One program can open a client for each account without signing out, changing global settings, or running separate desktop sessions.

For example, a single script can check how much quota each account has used.

```python
from muse_sdk import MuseClient

for name in ("work", "personal"):
    with MuseClient(profile=name) as muse:
        print(name, muse.quota_usage())
```

The same pattern works for conversations. A service can choose a profile for each incoming job and save the profile name alongside the thread ID. When the job resumes, it can open the right account and pick up the discussion where it left off.

**Stay in control while Muse works.** Stream replies into your app, steer a running turn when new data arrives, or cancel it when the job ends. Register Python functions to let Muse query your systems and route approval requests to a person.

For a one-off question, start with `muse-sdk run`. For a Python workflow, use `MuseClient` or `AsyncMuseClient`. For an editor extension or a service written in another language, use `muse-sdk serve` and exchange JSON lines over standard input and output.

## Contents

- [Why muse-sdk?](#why-muse-sdk)
- [Quick start](#quick-start)
- [Features](#features)
- [Sign-in and profiles](#sign-in-and-profiles)
- [Command line](#command-line)
- [Threads and history](#threads-and-history)
- [Streaming and steering](#streaming-and-steering)
- [Tools](#tools)
- [Approvals](#approvals)
- [Images and files](#images-and-files)
- [Native web search and source links](#native-web-search-and-source-links)
- [Structured output](#structured-output)
- [Async Python](#async-python)
- [Status and quota](#status-and-quota)
- [JSONL server](#jsonl-server)
- [Configuration](#configuration)
- [Troubleshooting](#troubleshooting)
- [Development](#development)

## Quick start

Install with Python 3.10 or later and Git. Run these commands in the environment where you want to import the SDK.

```sh
python -m pip install "git+https://github.com/blhsing/muse-sdk.git"
muse-sdk auth login
muse-sdk status
```

Enter the email address or phone number for an existing Muse account. Include the country code for a phone number. Enter the verification code in the same terminal and follow any account selection or second factor prompts.

Save this as **hello.py** and run **python hello.py**.

```python
from muse_sdk import MuseClient

with MuseClient() as muse:
    thread = muse.start_thread(title="Trip planning")
    print("Save this thread ID for later", thread.id)
    result = thread.run("Suggest three rainy-day activities in Taipei.")
    print(result.status, result.final_response)
```

For a CLI-only installation, the installers set up uv and install the command in an isolated environment. Run **muse-sdk auth login** if the installer skips sign-in.

| Platform | Command |
| --- | --- |
| Windows PowerShell | `irm https://raw.githubusercontent.com/blhsing/muse-sdk/main/install.ps1 \| iex` |
| macOS or Linux | `curl -fsSL https://raw.githubusercontent.com/blhsing/muse-sdk/main/install.sh \| bash` |

## Features

| Task | What you can do |
| --- | --- |
| Manage accounts | Sign in directly, save multiple profiles, select a VM, check usage and subscription details |
| Organize conversations | Use the main chat, start or resume side chats, read history, rename, pin, archive or delete |
| Control a turn | Stream text, track task IDs, steer, interrupt, set timeouts and reply to a specific message |
| Extend Muse | Register Python functions, handle tool requests externally and review pending approvals |
| Work with data | Send images, download presented files and request JSON output |
| Integrate | Use synchronous Python, asyncio, the CLI, JSONL or direct gateway calls |

## Sign-in and profiles

Direct sign-in is the only supported method. Each profile has its own credentials, so you can work with multiple accounts on the same machine. No desktop app is required.

```sh
muse-sdk auth login --profile work
muse-sdk auth login --profile personal
muse-sdk auth profiles
muse-sdk auth status --profile work
muse-sdk quota --profile personal
```

Select an account with `MuseClient(profile="work")` or `--profile work`. Set `MUSE_SDK_PROFILE` to select it for a process. An explicit name takes priority. Without either, the SDK uses the default sign-in.

If a previous profile no longer appears in `muse-sdk auth profiles`, run `muse-sdk auth login --profile NAME` with the same name and verify the account again.

Sign-ins live under `~/.config/muse-sdk/`. Windows protects direct credentials with DPAPI. Other platforms restrict the credential file to its owner. Keep this directory private.

- `muse-sdk auth logout --name work` removes the named profile directory.
- `muse-sdk auth logout` removes the profile selected by `MUSE_SDK_PROFILE` or the default sign-in if unset.

## Command line

```sh
muse-sdk run "What did we decide last time?"
muse-sdk run --profile work --new --title "Planning" "Draft a project outline"
muse-sdk run --thread THREAD_ID --timeout 120 --json "Shorten the outline"
```

The first command continues the main chat. During a run, type another line and press Enter to steer. Ctrl+C requests cancellation. `--json` prints the result after the streamed text. For machine-readable events, use the [JSONL server](#jsonl-server).

| Command | Purpose |
| --- | --- |
| `auth login` | Sign in and verify access. Use `--proxy URL` for this login or `--no-verify` to skip the final status check |
| `auth status` | Show the login source and check connectivity. `--no-verify` checks local availability only |
| `auth profiles` | List saved profiles |
| `auth logout` | Remove local credentials |
| `status` | Print VM ID, session count, unread counts and identity |
| `quota` | Print account usage as JSON |
| `run` | Send a prompt and stream the response |
| `serve` | Start the JSONL server |

## Reasoning effort

```python
print(muse.reasoning.get())  # (root-agent effort, subagent effort)
result = thread.run("Analyze the results.", reasoning_effort="high")
muse.reasoning.set("medium")
```

Supported levels are low, medium, high, xhigh and max. The native setting is account-wide. Turns in the same process using the same VM may share the confirmed configuration. An effort change waits for incompatible active SDK turns to finish. Gateways deployed across processes need external coordination. Raw configuration calls and changes from other applications are outside this synchronization.

## Threads and history

The following Python snippets assume an open `MuseClient` named `muse`. Keep it open until your turns finish so they share one gateway connection.

```python
main = muse.main_thread()
thread = muse.start_thread(title="Research")
thread.run("Compare train and bus travel from Taipei to Taichung.")
saved_id = thread.id
thread = muse.resume_thread(saved_id)
for message in thread.history(limit=20):
    print(message.to_dict())
print(muse.list_threads(include_archived=True))
```

Side chats support `rename(title)`, `pin()`, `unpin()`, `archive()`, `unarchive()` and `delete()`. To reply to a particular message, pass `in_reply_to=message_id` to `run` or `turn`.

## Streaming and steering

`run()` waits for a result. `turn()` starts immediately and returns a handle.

```python
turn = thread.turn("Draft a two-day itinerary.", timeout=180)
steered = False
for event in turn.stream():
    if event.type == "message.delta":
        print(event.delta, end="", flush=True)
        if not steered and not turn.done:
            turn.steer("Keep the second day free after lunch.")
            steered = True
result = turn.wait()
print(result.status, result.task_id)
```

Steering sends a follow-up in the same thread. A turn can finish between checking `done` and calling `steer()`. Catch `TurnCompletedError` and start a new turn if the follow-up is still needed.

- Use `turn.interrupt()` to request cancellation for the chat. Check `turn.wait().status` for the outcome.
- `turn.task_id` becomes available when Muse reports a task. The SDK checks history for the reply and tracks task events for completion.
- `timeout` defaults to 1,800 seconds. `None` disables the deadline. A timeout can leave the server working.
- `poll_interval` controls history checks. `quiet_seconds` controls the quiet window where needed. `wait_for="first_reply"` requests early completion.

Events include `turn.started`, `message.user`, `message.delta`, `message.completed`, `turn.steer_sent`, `agent.status`, `presentation`, `approval.requested`, `tool.call` and `tool.result`. Terminal events are `turn.completed`, `turn.interrupted` and `turn.failed`. Pass `include_raw_events=True` for protocol details. Use `result.to_dict()` to serialize the result.

## Tools

Pass functions with type hints and docstrings. The SDK registers them with Muse, runs them locally and sends back their results.

```python
def stock_count(sku: str) -> int:
    """Return the available quantity for a product code."""
    return {"A12": 5, "B34": 0}.get(sku, 0)

result = thread.run("Can we ship four A12 units?", tools=[stock_count])
print(result.final_response)
```

For an external executor, describe the function and handle requests while the turn runs.

```python
tool = {
    "name": "stock_count",
    "description": "Look up inventory",
    "parameters": {
        "type": "object",
        "properties": {"sku": {"type": "string"}},
        "required": ["sku"],
    },
}
turn = thread.turn("How many A12 units are left?", tools=[tool])
for event in turn.stream():
    if event.type == "tool.call":
        count = stock_count(event.arguments["sku"])
        turn.submit_tool_result(event.call_id, result={"count": count})
print(turn.wait().final_response)
```

- Use `on_tool_call=lambda name, args: ...` to route calls through one executor. Report failures with `submit_tool_result(call_id, error="Inventory unavailable")`.
- Use lowercase names. Native registration carries top-level argument types only. Validate inputs inside each function.
- `tool_choice` accepts `auto`, `none`, `required` or a tool name. Required or named choices guide the agent.
- Registration applies to the whole connection. Finish a tool-enabled turn before starting another on that client.

## Approvals

Inspect the action and the choices supplied by the server. Return a decision from `on_approval` or return `None` to leave it pending.

```python
def review(event):
    print(event.summary, event.action, event.options)
    return input("Enter a listed decision or press Enter to defer: ").strip() or None

result = thread.run("Check the project website for updates.", on_approval=review)
```

Another thread can call `muse.approvals()` and `muse.decide_approval(approval_id, decision, revision=revision)` using the current request.

## Images and files

```python
result = thread.run("Compare these screenshots.", images=["before.png", "after.png"])
for message in result.messages:
    print(message.files)
```

Images can be paths, bytes, URLs or data URIs. Muse receives them inline and may save them to the workspace. Take a file reference from a message or `presentation` event. `muse.download_file(ref)` returns bytes. Add `dest="report.pdf"` to write a copy.

## Native web search and source links

```python
result = thread.run("Search the web for the latest uv release and cite the official release page.")
print(result.final_response)
for url in result.web_sources:
    print(url)
```

Muse decides when to search. `TurnResult.web_sources` collects distinct HTTP and HTTPS URLs from native `external_link` cards in presentation order. The same list appears in `result.to_dict()["web_sources"]`. Inline links remain in `final_response`, so the list can be empty even when the answer includes a URL. A link card alone does not confirm a search ran.

## Structured output

```python
schema = {
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
}
result = thread.run("Name the capital of Japan.", output_schema=schema)
print(result.structured_output)
```

The SDK prompts for JSON and checks basic types, required keys, enums and nested properties or items. Invalid output raises `StructuredOutputError`. Use separate turns for tools and structured output.

## Async Python

```python
import asyncio
from muse_sdk import AsyncMuseClient

async def main():
    async with AsyncMuseClient() as muse:
        thread = await muse.start_thread(title="Ideas")
        turn = await thread.turn("Suggest three names for a book club.")
        async for event in turn.stream():
            if event.type == "message.delta":
                print(event.delta, end="", flush=True)
        print((await turn.wait()).status)

asyncio.run(main())
```

Use `await thread.run(prompt)` for a single result. Await `turn.steer(prompt)` and `turn.interrupt()` to control an active turn.

## Status and quota

```python
print(muse.status())
print(muse.quota_usage())
plan = muse.subscription(include_agreement=True)
```

`status()` checks the VM and chat account. `quota_usage()` returns the `usage` field from the Muse subscription endpoint or `None` if absent. `subscription()` returns the full response and omits agreement details by default. All three have async equivalents.

## JSONL server

Run `muse-sdk serve --profile work` as a child process. Write one JSON object per line to stdin and read stdout continuously. These requests start a turn in the main chat.

```jsonl
{"id":1,"method":"initialize","params":{}}
{"id":2,"method":"turn/start","params":{"prompt":"Draft a short agenda."}}
```

Match responses by `id`. Notifications use `method: "event"` and carry `params.turn_id` and `params.event`. Use the returned `turn_id` for subsequent requests. It is local to the server process and distinct from Muse’s `task_id`.

| Methods | Parameters |
| --- | --- |
| `initialize`, `status`, `shutdown` | Empty object |
| `thread/main`, `thread/list` | List accepts `include_archived` |
| `thread/start`, `thread/resume` | Optional `title` for start, `thread_id` for resume |
| `thread/history` | `thread_id` and optional `limit` |
| `turn/start` | `prompt`, optional `thread_id` and options such as `tools` or `output_schema` |
| `turn/steer`, `turn/interrupt` | `turn_id` and a `prompt` when steering |
| `turn/tool_result` | `turn_id`, `call_id` and either `result` or `error` |
| `turn/wait` | `turn_id` and optional `timeout` |
| `approvals/list`, `approvals/decide` | For decisions send `approval_id`, `decision` and any `revision` or `scope` |
| `raw/call` | Gateway `method` and optional `path_params`, `query`, `body` or `timeout` |

Answer outstanding tools and approvals before a blocking `turn/wait`. Python can call [gateway routes](src/muse_sdk/routes.json) with `muse.call_json("goals.list")`.

## Configuration

| Environment variable | Purpose |
| --- | --- |
| `MUSE_SDK_PROFILE` | Named account for the process |
| `MUSE_VM_ID` | Choose a VM when your account has several |
| `MUSE_NODE_ID` | Override the SDK client identifier |
| `MUSE_SDK_PROXY` | Forward proxy for login and gateway connections |
| `MUSE_SDK_CA_BUNDLE` | Path to a trusted PEM certificate bundle |

Pass settings directly with `MuseClient(profile="work", proxy="http://proxy.example:8080")` or supply a `MuseConfig`.

## Troubleshooting

- **Login fails** — Check `muse-sdk auth status --no-verify`, then run `muse-sdk auth login` for the same profile. Complete any account setup or checkpoint at muse.ai first.
- **Connection fails behind a proxy** — Set `MUSE_SDK_PROXY` for the process and `MUSE_SDK_CA_BUNDLE` if your network uses a private CA.
- **A send times out** — Check `thread.history()` before sending again. A lost acknowledgement can mean the prompt already arrived. The SDK retries eligible reads once and avoids replaying ambiguous sends.
- **A tool turn stalls** — Make sure every `tool.call` receives one result or error, and check pending approvals.

## Development

From a checkout with uv installed, run the offline suite and inspect the CLI.

```sh
uv run python -m unittest discover -s tests -v
uv run muse-sdk --help
uv run muse-sdk run --help
```

See [design and verification notes](docs/DESIGN.md), [MIT license](LICENSE) and [muse-cli credits](NOTICE).
