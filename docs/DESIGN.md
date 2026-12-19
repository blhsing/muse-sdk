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
2. Open `chat.subscribe` (capabilities `delta_stream`, `chat_cancel`,
   scoped to the session) **before** sending, so live deltas are not
   missed.
3. Send via `chat.stream` (`items`, `node_id`, capabilities list;
   one fallback retry with dict-shaped capabilities on a refused ack).
   The send stream carries only an echo; drain it in the background.
4. Watcher thread: drain live events, poll `chat.history` every
   `poll_interval`, poll sentinel approvals every
   `approval_poll_interval`.
5. Complete when a genuine reply landed after the last prompt/steer and
   the thread stayed quiet for `quiet_seconds`.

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

There is no server turn id, so this correlation is transcript-order plus
quiet window, not identity. If the steered reply produces no visible
activity for longer than `quiet_seconds` after the pre-steer reply, the
turn can complete early; raise `quiet_seconds` for long work. This is
the main known limit and is documented in the README.

Steering a completed turn raises `TurnCompletedError`. The completion
check and `steer()` share a lock, so a steer either lands before the
terminal transition (and re-arms the watcher) or raises — never both
sends and completes.

## Interrupt

`chat.cancel` with `{"session_id": ...}` (shape cross-checked against
muse-gateway, another MIT client; not yet verified live from this SDK).
For the main chat the primary session id is resolved from
`sessions.list` when possible. Interrupt ends the local turn as
`interrupted` regardless; a cancel failure is reported as
`interrupt_error` on the result/event.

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

No native client-side function calling exists on the gateway
(`client.invoke`/approvals are the agent's own tools), so `tools=` is a
prompt emulation, same family as `output_schema`: definitions plus a
strict single-JSON-object contract
(`{"tool_calls": [{"name": ..., "arguments": {...}}]}`, the same shape
CopilotManager's Muse provider uses). Parse failures and unknown tool
names degrade to a plain text answer -- never a guessed call. In
executor mode (`on_tool_call`, or callable tools executing themselves)
the watcher, on reaching the quiet deadline with a tool-call reply,
emits `tool.call`, runs the calls sequentially outside the turn lock
(steer/interrupt stay live; interrupt is checked between calls), emits
`tool.result`, sends the results as the next message in the same
thread with a fresh baseline, and keeps watching. Executor exceptions
become tool errors fed back to the model. `max_tool_rounds` (default
8) bounds the loop; exceeding it ends `tool_rounds_exceeded`. Without
an executor the turn completes with `result.tool_calls` populated.
Reliability is prompt-grade, not protocol-grade: the model can ignore
the contract, in which case you get text.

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
- The Windows default prefers Muse Desktop's native login when its
  protected token record exists. Explicit cookie settings and
  `MUSE_SDK_AUTH_METHOD=cookies` retain the cookie route. The Desktop
  flow is Windows-only and keeps decrypted tokens in memory.
- Named auth profiles can store either a Desktop token record or a
  browser cookie jar. When a Desktop profile's saved Abra session is
  rejected, the SDK uses its saved FRL credential to request a new Abra
  session. Muse Desktop sign-out revokes the current Abra session through
  `/hatch/logout`. Verified after signing out of Muse Desktop: the saved
  `work` profile renewed through FRL once and completed a live `status`
  request without a cookie file.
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
- Not yet verified: macOS/Linux install script, main-chat interrupt.
