# Design notes

## Goal

A Codex-SDK-shaped programmatic interface to a personal muse.ai agent:
start/resume threads, run turns, stream events, and — the part muse-cli
cannot do — **steer a turn mid-flight** with a follow-up prompt, interrupt
it, and decide approvals while it runs. No frontend.

## What muse-cli gave us, and what had to change

muse-cli (MIT) reverse-engineered the gateway: cookie auth, Noise-XX
WebSocket, protobuf envelopes, a 457-method route table. That protocol
layer is reused (see NOTICE). Its client structure is not reusable for an
SDK:

- `Gateway` allows exactly one frame consumer at a time; a second reader
  corrupts the stateful Noise decrypt. `send` therefore polls
  `chat.history` with sequential unary calls and cannot send anything
  else meanwhile. Steering is impossible in that shape.
- Commands are one-shot processes; there is no turn object, no event
  stream, no handle to steer.

## Native Muse sign-in

Muse Desktop 6.31's decompiled `Muse.Auth.HatchAuthAPI` starts a temporary
Hatch session, sends a code with `/hatch/auth/send_otp`, and confirms it
with `/hatch/auth/confirm_otp`. The SDK implements this flow directly.
The terminal accepts email or phone sign-in codes and, when required,
second-factor codes. It also handles SMS second factors and account
selection. Account creation, passkeys, passwords, and web checkpoints
remain available through the browser sign-in path.

Successful sign-in returns Abra and FRL credentials. The SDK stores them
in its own profile and exchanges them for a fresh VM gateway token on each
connection. Windows profiles use current-user DPAPI protection; other
platforms restrict the profile file to the current user. Auto auth prefers
an SDK-owned native profile and does not inspect Muse Desktop's local
session. Browser cookie authentication remains available.

## Transport: multiplexing

One reader thread owns the socket and Noise state. Every request
registers its stream queue **before** sending, and the reader dispatches
inbound frames by `stream_id`. Unary calls, subscriptions and concurrent
sends coexist; frames for locally-closed streams are dropped. Chunked
Noise transport frames (>64 KiB replies) are reassembled per `chunk_id`
in the reader, as before.

Consequence: `turn.steer()`, `turn.interrupt()`,
`client.decide_approval()` and plain `call_json()` are all safe to call
from other threads while a turn watcher is polling and subscribed.

## Turn lifecycle

1. Read history baseline seq (fail before sending if unreadable — an old
   reply must never be counted as this turn's answer).
2. Open the turn's `chat.subscribe` stream (capabilities `delta_stream`,
   `chat_cancel`, scoped to the session) **before** sending, so live deltas
   are not missed. Native-authenticated gateways also open a global
   `chat.subscribe` with an empty body, matching Muse Desktop's NodeClient;
   it carries task status and `client.invoke` events. Both logical streams
   use the existing multiplexed gateway reader.
3. For native-authenticated gateways, register the SDK's active tool
   commands with `client.register_capabilities`, then send via
   `chat.stream` (`items`, `node_id`, capabilities list; one fallback
   retry with dict-shaped capabilities on a refused ack). The send stream
   carries only an echo; drain it in the background.
4. Watcher thread: drain live events, poll `chat.history` every
   `poll_interval`, poll sentinel approvals every
   `approval_poll_interval`.
5. Cookie-authenticated turns complete after a genuine reply landed after
   the last prompt/steer and the thread stayed quiet for `quiet_seconds`.
   Native-authenticated turns use `task.status` lifecycle events and wait
   for the active server task to finish; `task_id` is exposed on
   `TurnHandle`, `TurnResult`, and `agent.status` events.

History is the source of truth because live events have different shapes
and, per muse-cli's protocol notes, threaded replies may not arrive live
at all. Live `delta.text_append` is used only if it speaks before the
first history draft; the source then locks for the turn so concatenated
deltas never double-count. `delta.message_done` is a hint and a fallback
(synthesized completion if history never shows the reply), never the
primary signal. Commentary-only `message_done` (media preamble) is
ignored as a completion signal.

## Steering semantics

A steer is a follow-up `chat.stream` message in the same thread — the
same path as typing in the app mid-turn. Before sending, the watcher
state is re-armed:

- a fresh history baseline is read, so a reply that landed a moment ago
  cannot satisfy the steer;
- until the steer's own user-message echo is seen in history, no reply
  satisfies the turn (a pre-steer reply processed in the same poll batch
  must not count); the echo raises the baseline to its own seq;
- after that, the first genuine reply satisfies, and any further genuine
  reply inside the quiet window updates `final_response` (latest wins)
  and extends the window — covering the "pre-steer reply, then steered
  reply" sequence.

Desktop's decompiled `ChatTaskStatus` event carries `task_id`,
`session_id`, and a terminal status. The SDK tracks those IDs from the
session-scoped `chat.subscribe` stream and does not complete a Desktop
turn on a quiet window alone. The history baseline and the steer's user
message echo keep earlier transcript replies from satisfying the steer.
The native protocol exposes no separate steer endpoint: steering remains
a `chat.stream` message in the same session. Cookie-authenticated profiles
retain transcript-order plus quiet-window correlation because that client
does not expose task lifecycle IDs.

Steering a completed turn raises `TurnCompletedError`. The completion
check and `steer()` share a lock, so a steer either lands before the
terminal transition (and re-arms the watcher) or raises — never both
sends and completes.

## Interrupt

Muse Desktop's decompiled `NodeClient.OnStopped` calls `chat.cancel` with
an empty body for the main chat and `{"session_id": ...}` for a side chat.
The endpoint is session-scoped, not task-scoped. For native auth, when a
cancel request is accepted the SDK waits for a terminal task status; a
missing terminal status becomes a turn failure rather than a false claim
that the server stopped. Cookie-authenticated profiles keep the earlier
best-effort cancellation behavior.

## Approvals

Approvals are not chat events; they live on the sentinel service
(`egress.approvals` / `egress.approval.decide`). The watcher polls them
during a turn and emits `approval.requested` once per id, scoped to the
thread when the payload carries a session id. `on_approval` runs on its
own thread so a slow callback cannot stall the watcher; returning None
leaves the decision to a human. Sentinel failures never block the turn.

## Retries

Idempotent reads (history, lists) reconnect once with fresh tokens on a
lost connection. Sends are never auto-retried: a lost ack cannot
distinguish "not sent" from "sent, ack lost", and a duplicate prompt is
worse than an error. The one exception is a refused send ack (non-2xx),
which by definition was not accepted; that retries once with the other
capabilities shape.

## Tools and images

Cookie-authenticated profiles use prompt-emulated tools: definitions plus
a strict JSON output contract (`{"tool_calls": [{"name": ...,
"arguments": {...}}]}`) are sent with the prompt and parsed from the
reply. Parse failures and unknown names remain ordinary text. Executor
mode runs callbacks sequentially and feeds results into the next message;
without an executor, parsed calls are returned in `result.tool_calls`.

Native-authenticated profiles use Muse's native client protocol:
`client.register_capabilities` advertises each tool under
`capabilities.device_commands`, `client.invoke` carries the request ID,
command name and JSON arguments, and `client.invoke.result` returns the
tool result or error. Callable tools and `on_tool_call` execute in the SDK.
For external executors, `tool.call` includes the server invocation ID;
respond with `turn.submit_tool_result(call_id, result=...)` or
`turn.submit_tool_result(call_id, error=...)`. The JSONL server exposes the
same flow as `turn/tool_result`. Native command argument metadata supports
top-level string, integer, number, boolean, object and array types; nested
JSON schema detail is not sent in the registration. Tool and argument
names must be lowercase protocol identifiers. `tool_choice` requirements
are sent as prompt guidance because the native registration protocol has
no forced-choice field.

`max_tool_rounds` bounds the cookie prompt-emulation loop. Native auth
calls are individually correlated by `invoke_id` and are answered once;
the SDK does not retry a result after an ambiguous acknowledgement.

Images: `images=[path|bytes|url|data-uri|dict]` normalizes to bytes,
sends inline `{type:"image", mime_type, data_base64, filename}`
items -- the web client shape found in its JS chunks; the server
persists them under `workspace/user/files/` and history payloads gain
`[image:<mime> workspace/...]` text plus `metadata.attachments[]`. Presented
images come back as `presentation` events / message files and download
via `download_file`.

## JSONL app-server

`muse-sdk serve` exposes the same objects over stdin/stdout for other
languages (TypeScript/.NET examples in `examples/`). Requests are handled
on separate threads so a blocking `turn/wait` cannot delay `turn/steer`.
Clients must wait for the `turn/start` result before steering (they need
the `turn_id`). Event vocabulary is identical to the Python events.

## Verified live (2026-12-18, Windows, Chrome 159)

- `auth login --method chrome`: dedicated profile
  (`~/.config/muse-sdk/chrome-profile`, `--remote-debugging-port=9223`,
  `--remote-allow-origins=*`), cookies saved, live `status` verified.
  CDP notes: curl_cffi's WebSocket gets EOF from Chrome's CDP server;
  a hand-rolled client intermittently gets its handshake ignored,
  especially after many short-lived connections. The `websockets`
  sync client on one persistent connection is reliable; polling
  reconnect-per-check wedges the CDP server.
- Mid-turn steer: long counting turn steered at ~8s to
  "reply with exactly: STEER-OK"; final response was `STEER-OK`.
- Interrupt: 3000-word essay turn interrupted at ~10s; status
  `interrupted`, and history afterwards held only a short partial
  reply, so `chat.cancel {"session_id": ...}` stops it server-side.
- Installer: `irm .../install.ps1 | iex` from the GitHub repo
  installed via uv and verified `muse-sdk 0.1.0`.
- Muse Desktop 6.31 auth inspection and live verification: native
  credentials are stored in
  `LocalState/auth/muse.auth.tokens/<hex account>.bin`, protected with
  WinRT `DataProtectionProvider("LOCAL=user")`. `NCryptUnprotectSecret`
  opens the native record for the same Windows user. The saved Abra
  bearer token authorizes `GET https://hatch-api.meta.ai/hatch/fetch_vms?notary_token=true`,
  which returns the VM gateway token. The SDK connected to the VM and
  read `identity` with no Cookie header or cookie file. When the VM was
  suspended, the native `/hatch/vm/wake` endpoint accepted the bearer
  request and the same no-cookie gateway connection succeeded.
- Muse Desktop 6.31 subscription inspection: `FetchSubscriptionAsync`
  reads `GET https://hatch-api.meta.ai/hatch/subscription` and adds
  `?include=agreement` when requested. The subscription response contains
  the `usage` object shown in Desktop settings. `MuseClient.subscription()`
  and `MuseClient.quota_usage()` use the selected profile's bearer token;
  live quota reads have not yet been verified.
- Native sign-in now follows the decompiled Hatch flow and stores SDK-owned
  Abra/FRL credentials. The implementation is covered with a fake HTTP
  transport; live code entry has not yet been verified. Existing Desktop
  token profiles remain available only when explicitly selected, and auto
  auth no longer reads the Desktop token record.
- Named auth profiles can store direct Muse credentials, a browser cookie
  jar, or a legacy Desktop token record. Direct Muse credentials renew an
  Abra session from the saved FRL token when needed. A later read-only
  status check of the saved Desktop profile returned HTTP 401 during
  refresh, so that legacy path is not currently live-verified.
- Corporate network login verified on M50 (2026-12-18):
  facebook.com blocked, muse.ai reachable only via forward proxy.
  Bare muse.ai dead-ends in Meta's AYMH redirect cycle
  (facebook.com -> instagram.com -> auth.meta.com);
  `https://muse.ai/?aymh_complete=1` skips it to the email/phone
  login box. Dedicated Chrome now takes `--proxy-server` from
  `MUSE_SDK_PROXY`/`--proxy`. Login, status and a short turn all
  verified on M50 through the proxy + CA bundle.
- Tools + images live (2026-12-18, px13): callable `get_weather`
  executor loop completed in 1 round, final answer used the tool
  result code; no-executor mode returned the parsed call. A 64x64 red
  PNG sent via `images=[bytes]` was correctly identified as red.
- Not yet verified live: direct native sign-in with a real verification
  code, the macOS/Linux install script, and main-chat interrupt. Fake
  transport tests cover the direct auth request sequence; fake-gateway
  tests cover native task lifecycle and tool invocation. The legacy
  Desktop profile's latest read-only status check returned HTTP 401 while
  refreshing its saved session.
